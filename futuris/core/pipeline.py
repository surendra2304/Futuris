"""Modular typed forecasting intelligence pipeline with per-stage timing and structured logging."""

import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
UTC = timezone.utc  # 3.11+ name: datetime.UTC is timezone.utc
from typing import Protocol, TypeVar

from mesh.heavy_task import HeavyTaskCoordinator, HeavyTaskLease, coordinator_from_environment
from uuid import uuid4

import pandas as pd

from futuris.connectors.base import BaseConnector, Observation
from futuris.connectors.factory import build_target_aware_connector
from futuris.connectors.provenance import DataProvenance, resolve_provenance
from futuris.core.decision import (
    ActionSuggestion,
    DecisionImplication,
    DecisionSupport,
    decision_support,
)
from futuris.core.enums import ForecastStatus, SignalClass
from futuris.core.schemas import EvidenceRef, Forecast
from futuris.evaluation.confidence import ConfidenceAssessor, confidence_assessor
from futuris.evidence.snapshots import EvidenceSnapshotter
from futuris.features.contextualize import ContextLayer
from futuris.features.drivers import DriverAnalyzer
from futuris.features.normalize import Normalizer, TrustedSignalSet
from futuris.infra.cpu import (
    cpu_saturated,
    run_cpu,
    run_cpu_process,
    run_cpu_process_cancellable,
)
from futuris.infra.logging import get_logger
from futuris.models.base import ModelPrediction
from futuris.models.fit_cost import final_fit_within_budget, resolve_fit_memory_budget
from futuris.models.registry import model_registry
from futuris.models.routing import ModelRouter, SeriesMetadata
from futuris.models.selection import select_best_adapter

logger = get_logger("futuris.pipeline")

InType = TypeVar("InType")
OutType = TypeVar("OutType")


class PipelineStage(Protocol[InType, OutType]):
    """Individual typed processing stage in the forecasting intelligence pipeline."""

    name: str

    async def execute(self, stage_input: InType) -> OutType:
        """Execute stage transformation."""
        ...


@dataclass
class IngestionInput:
    target: str
    start_time: datetime
    end_time: datetime


@dataclass
class NormalizationInput:
    observations: list[Observation]


@dataclass
class ContextualizationInput:
    signal_set: TrustedSignalSet
    as_of: datetime


@dataclass
class ModelingInput:
    features_df: pd.DataFrame
    signal_set: TrustedSignalSet
    target: str
    as_of: datetime
    horizon: timedelta
    capacity_threshold: float
    model_budget_seconds: float | None = None
    # TASK-FUT-017: pre-fit memory cap for this forecast's fits (MB).
    # None resolves to FUTURIS_FIT_MEMORY_BUDGET_MB inside selection.
    memory_budget_mb: float | None = None


@dataclass
class ModelingOutput:
    prediction: ModelPrediction
    model_version: str
    best_score: float
    features_df: pd.DataFrame
    signal_set: TrustedSignalSet
    evidence_ref: EvidenceRef
    horizon: timedelta
    as_of: datetime
    target: str
    selection_metadata: dict[str, object] = field(default_factory=dict)
    provenance: DataProvenance | None = None


@dataclass
class PipelineResult:
    forecast: Forecast
    implications: DecisionImplication
    recommendations: list[ActionSuggestion]
    stage_durations_ms: dict[str, float]


class IngestionStage:
    name = "ingestion"

    def __init__(self, connector: BaseConnector | None = None) -> None:
        # TASK-REL-018: the default is the CONFIGURED telemetry source
        # (FUTURIS_TELEMETRY_SOURCE via the connector factory -- the same
        # source the unattended scheduler uses), not a hardcoded synthetic
        # generator. A missing source uses deterministic synthetic data only
        # outside production; production returns no rows and leaves the target
        # unavailable. The target-aware wrapper still routes supported market
        # and FRED targets to their dedicated measured providers.
        self.connector = connector or build_target_aware_connector()

    async def execute(self, inp: IngestionInput) -> list[Observation]:
        return await self.connector.fetch_for_target(
            inp.target, inp.start_time, inp.end_time
        )


class NormalizationStage:
    name = "normalization"

    def __init__(self, normalizer: Normalizer | None = None) -> None:
        self.normalizer = normalizer or Normalizer()

    async def execute(self, inp: NormalizationInput) -> TrustedSignalSet:
        return self.normalizer.normalize(inp.observations)


class ContextualizationStage:
    name = "contextualization"

    def __init__(
        self,
        context_layer: ContextLayer | None = None,
        snapshotter: EvidenceSnapshotter | None = None,
    ) -> None:
        self.context_layer = context_layer or ContextLayer()
        self.snapshotter = snapshotter or EvidenceSnapshotter()

    async def execute(
        self,
        inp: ContextualizationInput,
        provenance: DataProvenance | None = None,
    ) -> tuple[pd.DataFrame, EvidenceRef]:
        df = self.context_layer.build_feature_table(inp.signal_set, as_of=inp.as_of)
        if provenance is None:
            # No caller-resolved provenance (stage composed standalone): fail
            # closed to the synthetic label rather than claiming measurement.
            provenance = resolve_provenance(None, [])
        ev_ref = self.snapshotter.freeze_snapshot(
            signal_set=inp.signal_set,
            as_of=inp.as_of,
            forecast_id=uuid4(),
            source_id=provenance.source_id,
            signal_class=SignalClass.TELEMETRY,
            evidence_class=provenance.evidence_class,
        )
        return df, ev_ref


class ModelingStage:
    name = "modeling"

    def __init__(
        self,
        router: ModelRouter | None = None,
        heavy_task_coordinator: HeavyTaskCoordinator | None = None,
    ) -> None:
        self.router = router or ModelRouter()
        self.heavy_task_coordinator = (
            heavy_task_coordinator
            if heavy_task_coordinator is not None
            else coordinator_from_environment()
        )

    async def execute(self, inp: ModelingInput, evidence_ref: EvidenceRef) -> ModelingOutput:
        """Fit models under the cross-service heavy-task lease when configured."""
        coordinator = self.heavy_task_coordinator
        if coordinator is None:
            return await self._execute_uncoordinated(inp, evidence_ref)

        async def fit_with_lease(lease: HeavyTaskLease) -> ModelingOutput:
            lease.ensure_valid()
            if type(self.router) is not ModelRouter:
                # A custom router may execute non-cooperative native/thread code
                # that cannot be stopped after lease loss. Refuse to claim
                # distributed exclusivity rather than leave an orphaned worker.
                raise RuntimeError(
                    "distributed lease-protected modeling requires the default "
                    "ModelRouter or a dedicated cancellable worker adapter"
                )
            result = await run_cpu_process_cancellable(
                "modeling",
                _fit_modeling_in_worker,
                inp,
                evidence_ref,
                cpu_saturated(),
                _exclusive=True,
            )
            lease.ensure_valid()
            return result

        return await coordinator.run(
            task_id="futuris:model-fit",
            owner="futuris",
            operation=fit_with_lease,
            wait_timeout=None,
        )

    async def _execute_uncoordinated(self, inp: ModelingInput, evidence_ref: EvidenceRef) -> ModelingOutput:
        """Fit and predict off the event loop, inside the shared CPU gate.

        The whole body is CPU-bound array work; keeping it on the loop measured
        at a full 8.7s event-loop freeze and 4x wall-clock amplification for 4
        concurrent requests.
        """
        saturated = cpu_saturated()
        if type(self.router) is ModelRouter:
            return await run_cpu_process(
                "modeling",
                _fit_modeling_in_worker,
                inp,
                evidence_ref,
                saturated,
                _exclusive=not saturated,
            )
        return await run_cpu(
            "modeling",
            self._fit_and_predict,
            inp,
            evidence_ref,
            _exclusive=not saturated,
            cpu_saturated=saturated,
        )

    def _fit_and_predict(
        self,
        inp: ModelingInput,
        evidence_ref: EvidenceRef,
        *,
        cpu_saturated: bool = False,
    ) -> ModelingOutput:
        features_df = inp.features_df
        step_minutes = inp.signal_set.grid_step_minutes
        horizon_steps = max(1, int(inp.horizon.total_seconds() // (step_minutes * 60)))

        metadata = SeriesMetadata(
            history_points=len(features_df),
            frequency_minutes=step_minutes,
            has_weekly_seasonality=len(features_df) >= 2016,
        )
        candidates = self.router.select_candidates(
            metadata, horizon_steps, inp.signal_set.quality_report
        )

        y_series = features_df["value"]
        x_df = features_df.drop(columns=["value"])

        val_steps = min(horizon_steps, max(12, len(y_series) // 5))
        y_train = y_series.iloc[:-val_steps]
        x_train = x_df.iloc[:-val_steps]
        y_val = y_series.iloc[-val_steps:].to_numpy()

        selection = select_best_adapter(
            candidates,
            x_train=x_train,
            y_train=y_train,
            y_val=y_val,
            as_of=inp.as_of,
            val_steps=val_steps,
            step_minutes=step_minutes,
            budget_seconds=inp.model_budget_seconds,
            cpu_saturated=cpu_saturated,
            memory_budget_mb=inp.memory_budget_mb,
        )
        best_adapter = selection.adapter
        best_score = selection.score
        is_fallback = selection.is_fallback

        # TASK-FUT-017: the winner's full-data refit is a second fit, on
        # more rows than the backtest train split -- check its estimate
        # against the same budget before starting it. When it does not
        # fit, refit the naive baseline instead (its incremental memory
        # over the already-loaded frame is about one series copy) and
        # say so in the metadata and the model version: a capped
        # forecast must never look like the winner's forecast.
        fit_budget_mb = resolve_fit_memory_budget(inp.memory_budget_mb)
        final_fit_capped = False
        final_fit_estimate_mb: float | None = None
        within_budget, final_fit_estimate_mb = final_fit_within_budget(
            best_adapter.name,
            len(y_series),
            x_df.shape[1],
            fit_budget_mb,
            n_exog=x_df.shape[1],
        )
        if not within_budget:
            final_fit_capped = True
            logger.warning(
                "modeling_final_fit_cost_capped",
                adapter=best_adapter.name,
                estimate_mb=final_fit_estimate_mb,
                budget_mb=fit_budget_mb,
                fallback_adapter="naive",
            )
            best_adapter = model_registry.get_adapter("naive")
            best_score = selection.score  # backtest score stays the winner's
        best_adapter.fit(x_df, y_series, as_of=inp.as_of)
        final_prediction = best_adapter.predict(
            horizon=horizon_steps,
            capacity_threshold=inp.capacity_threshold,
            probability_method="empirical",
        )

        model_version_str = model_registry.get_version_string(best_adapter)
        if is_fallback:
            model_version_str = f"{model_version_str}:fallback_after_candidate_failures"
        if final_fit_capped:
            model_version_str = f"{model_version_str}:final_fit_cost_capped"

        selection_metadata = selection.metadata()
        # TASK-FUT-017: the final-refit cap decision rides with the
        # selection metadata into Forecast.model_metadata.
        selection_metadata["final_fit_estimate_mb"] = final_fit_estimate_mb
        selection_metadata["final_fit_cost_capped"] = final_fit_capped
        if final_fit_capped:
            selection_metadata["final_fit_fallback_adapter"] = "naive"
        return ModelingOutput(
            prediction=final_prediction,
            model_version=model_version_str,
            best_score=best_score if best_score != float("inf") else 0.0,
            features_df=features_df,
            signal_set=inp.signal_set,
            evidence_ref=evidence_ref,
            horizon=inp.horizon,
            as_of=inp.as_of,
            target=inp.target,
            selection_metadata=selection_metadata,
        )


class CalibrationDecisionStage:
    name = "calibration_and_decision"

    def __init__(
        self,
        assessor: ConfidenceAssessor | None = None,
        driver_analyzer: DriverAnalyzer | None = None,
        decision_tool: DecisionSupport | None = None,
    ) -> None:
        self.assessor = assessor or confidence_assessor
        self.driver_analyzer = driver_analyzer or DriverAnalyzer()
        self.decision_tool = decision_tool or decision_support

    async def execute(
        self, inp: ModelingOutput
    ) -> tuple[Forecast, DecisionImplication, list[ActionSuggestion]]:
        conf_res = self.assessor.evaluate(
            # No resolved outcomes are visible at this stage; claiming any would
            # inflate the reported confidence.
            historical_resolved_count=0,
            backtest_sample_size=len(inp.features_df),
            long_run_mae=inp.best_score,
            recent_30d_mae=inp.best_score,
            quality_report=inp.signal_set.quality_report,
        )

        drivers = self.driver_analyzer.analyze_drivers(
            features_df=inp.features_df,
            target_column="value",
            evidence_id=inp.evidence_ref.evidence_id,
        )
        # TASK-FUT-002: no fallback driver. When the analyzer finds no
        # driver in the features, the forecast carries none -- the previous
        # behaviour invented a "diurnal_traffic_cycle" driver at a fixed
        # 0.85 strength and presented it as measured analysis.

        # TASK-FUT-002: the model's exceedance probability is carried
        # through exactly as produced. When the model produced none, the
        # distribution omits the key instead of substituting 0.5.
        prob = inp.prediction.exceedance_probability
        pred_val = inp.prediction.central_estimate
        r_lower = inp.prediction.range_lower
        r_upper = inp.prediction.range_upper

        pred_dist = {
            "p10": r_lower,
            "p25": round(r_lower + 0.25 * (r_upper - r_lower), 2),
            "p50": pred_val,
            "p75": round(r_lower + 0.75 * (r_upper - r_lower), 2),
            "p90": r_upper,
        }
        if prob is not None:
            pred_dist["exceedance_probability"] = prob
        intervals_data = [
            {"step": i + 1, "lower": inter.lower, "central": inter.central, "upper": inter.upper}
            for i, inter in enumerate(inp.prediction.intervals[:10])
        ]
        # Only the forecast's own implied Brier score can be computed here:
        # ECE and empirical coverage require resolved outcomes, which this
        # pipeline run has none of. The calibration analyzer adds real scores
        # once outcomes exist. TASK-FUT-002: with no exceedance probability
        # there is nothing to derive even the implied score from, so the key
        # is omitted rather than computed from a substituted 0.5.
        cal_metrics: dict[str, float | int | bool | str] = {
            "n_resolved_outcomes": 0,
            "calibration_status": "uncalibrated",
        }
        if prob is not None:
            cal_metrics["brier_score"] = round(prob * (1.0 - prob), 4)
        mod_meta = {
            "model_version": inp.model_version,
            "best_validation_score": round(inp.best_score, 4),
            "family": inp.model_version.split(":")[0],
            "prediction_is_not_authorization": True,
            **inp.selection_metadata,
        }
        if inp.provenance is not None:
            # TASK-REL-018: the payload names the connector that fed the
            # forecast and whether its data was synthetic, in machine- and
            # human-readable form.
            mod_meta["data_connector"] = inp.provenance.connector
            mod_meta["data_synthetic"] = inp.provenance.synthetic
            mod_meta["data_sources"] = inp.provenance.source_id
        if not drivers:
            mod_meta["driver_analysis"] = "no_driver_found_in_features"

        forecast = Forecast(
            forecast_id=uuid4(),
            target=inp.target,
            as_of=inp.as_of,
            horizon=inp.horizon,
            expires_at=inp.as_of + inp.horizon,
            prediction=inp.prediction.central_estimate,
            range_lower=inp.prediction.range_lower,
            range_upper=inp.prediction.range_upper,
            probability=inp.prediction.exceedance_probability,
            confidence=conf_res.level,
            drivers=drivers,
            evidence=[inp.evidence_ref],
            model_version=inp.model_version,
            # TASK-FUT-002: no hardcoded assumption. Nothing in this stage
            # measures regime stability, so the forecast asserts none.
            assumptions=[],
            review_at=inp.as_of + (inp.horizon / 4),
            status=ForecastStatus.ACTIVE,
            predictive_distribution=pred_dist,
            intervals=intervals_data,
            calibration_metrics=cal_metrics,
            model_metadata=mod_meta,
            prediction_is_not_authorization=True,
            executable_commands=[],
            evidence_class=inp.evidence_ref.evidence_class,
            evidence_source=(
                inp.provenance.describe()
                if inp.provenance is not None
                else inp.evidence_ref.source
            ),
        )

        implications = self.decision_tool.implications(forecast)
        recommendations = self.decision_tool.recommendations(forecast)

        return forecast, implications, recommendations


class ForecastingPipeline:
    """End-to-end typed pipeline linking all stages."""

    def __init__(
        self,
        ingestion: IngestionStage | None = None,
        normalization: NormalizationStage | None = None,
        contextualization: ContextualizationStage | None = None,
        modeling: ModelingStage | None = None,
        calibration_decision: CalibrationDecisionStage | None = None,
    ) -> None:
        self.ingestion = ingestion or IngestionStage()
        self.normalization = normalization or NormalizationStage()
        self.contextualization = contextualization or ContextualizationStage()
        self.modeling = modeling or ModelingStage()
        self.calibration_decision = calibration_decision or CalibrationDecisionStage()

    async def run(
        self,
        target: str,
        as_of: datetime,
        horizon: timedelta = timedelta(hours=24),
        lookback_days: int = 14,
        capacity_threshold: float = 4000.0,
        model_budget_seconds: float | None = None,
    ) -> PipelineResult:
        """Run all pipeline stages sequentially with structured stage durations.

        ``model_budget_seconds`` bounds the candidate backtest. Cancelling a
        request cannot stop a worker thread mid-fit, so callers with a deadline
        (universe refresh, scheduler) must pass the remaining time instead.
        """
        durations: dict[str, float] = {}
        as_of = as_of.replace(tzinfo=UTC) if as_of.tzinfo is None else as_of.astimezone(UTC)
        start_time = as_of - timedelta(days=lookback_days)

        # 1. Ingestion
        t0 = time.perf_counter()
        raw = await self.ingestion.execute(
            IngestionInput(target=target, start_time=start_time, end_time=as_of)
        )
        durations["ingestion"] = round((time.perf_counter() - t0) * 1000, 2)

        # TASK-REL-018: provenance is derived from the connector that
        # actually fed this run and the sources its observations carry --
        # never from a hardcoded label or a caller-supplied string.
        provenance = resolve_provenance(self.ingestion.connector, raw)

        # 2. Normalization
        t0 = time.perf_counter()
        signal_set = await self.normalization.execute(NormalizationInput(observations=raw))
        durations["normalization"] = round((time.perf_counter() - t0) * 1000, 2)

        # 3. Contextualization & Snapshotting
        t0 = time.perf_counter()
        features_df, ev_ref = await self.contextualization.execute(
            ContextualizationInput(signal_set=signal_set, as_of=as_of),
            provenance=provenance,
        )
        durations["contextualization"] = round((time.perf_counter() - t0) * 1000, 2)

        # 4. Modeling
        t0 = time.perf_counter()
        modeling_out = await self.modeling.execute(
            ModelingInput(
                features_df=features_df,
                signal_set=signal_set,
                target=target,
                as_of=as_of,
                horizon=horizon,
                capacity_threshold=capacity_threshold,
                model_budget_seconds=model_budget_seconds,
            ),
            evidence_ref=ev_ref,
        )
        modeling_out.provenance = provenance
        durations["modeling"] = round((time.perf_counter() - t0) * 1000, 2)

        # 5. Calibration & Decision
        t0 = time.perf_counter()
        forecast, implications, recs = await self.calibration_decision.execute(modeling_out)
        durations["calibration_and_decision"] = round((time.perf_counter() - t0) * 1000, 2)

        return PipelineResult(
            forecast=forecast,
            implications=implications,
            recommendations=recs,
            stage_durations_ms=durations,
        )



def _fit_modeling_in_worker(
    inp: ModelingInput,
    evidence_ref: EvidenceRef,
    cpu_saturated: bool,
) -> ModelingOutput:
    """Spawn-safe process entrypoint for default model selection and fitting."""
    return ModelingStage()._fit_and_predict(
        inp,
        evidence_ref,
        cpu_saturated=cpu_saturated,
    )
