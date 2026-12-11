"""Universe forecast generation and refresh pacing.

Domain logic for the FRIDAY Universe predictive matrix: how a forecast for a
target is derived, and how a refresh across every target is paced. The API router
owns only the request/response shape and delegates here.
"""

import asyncio
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
UTC = timezone.utc  # 3.11+ name: datetime.UTC is timezone.utc
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy.ext.asyncio import AsyncSession

from futuris.core.enums import (
    ConfidenceLevel,
    EvidenceClass,
    ForecastStatus,
    SignalClass,
    SourceTrust,
)
from futuris.core.hashing import content_hash_of
from futuris.core.schemas import Driver, EvidenceRef, Forecast
from futuris.core.series_providers import SeriesProvider, get_series_provider
from futuris.core.universe_domains import UNIVERSE_TARGETS, DomainTargetSpec, get_target_spec
from futuris.connectors.intelx_context import IntelXResearchReport
from futuris.infra.logging import get_logger
from futuris.models.registry import model_registry
from futuris.models.selection import select_best_adapter
from futuris.storage.repositories import ForecastRepository

logger = get_logger("futuris.core.universe_forecasting")

# Refreshing every target performs an outbound IntelX context call, and those calls
# are serial: each one can burn its full client timeout when IntelX is down. The
# first version of this loop had no bound, which turned one dead peer into a 61s
# request. The budget is owned here so the pacing rule lives with the work it
# paces rather than in whichever route happens to call it.
REFRESH_BUDGET_SECONDS = 15.0

#: Slack added to a target's deadline so the timer never cancels an in-flight
#: database write.
WRITE_GRACE_SECONDS = 2.0

#: TASK-FUT-012 series-provider path: how much stored history a daily series
#: is built from, and the minimum below which a fit would be numerology.
PROVIDER_SERIES_DAYS = 28
MIN_PROVIDER_POINTS = 10
#: One forecast step on a daily series is the 24h horizon.
PROVIDER_STEP_MINUTES = 1440
#: Candidates for short daily series. seasonal_naive's registry default
#: season (288 steps) is a 5-minute-grid artefact and meaningless at a daily
#: step; the heavy candidates cost ~4.5s each for no proven gain on series
#: this short. Naive and drift are honest baselines a surge must beat.
PROVIDER_CANDIDATES = ["naive", "drift"]


async def generate_universe_forecast(
    target: str,
    context: dict[str, Any] | None = None,
    session: AsyncSession | None = None,
    skip_intelx: bool = False,
    model_budget_seconds: float | None = None,
    selector: Any | None = None,
    series_fetcher: SeriesProvider | None = None,
) -> Forecast:
    """Produce a forecast for any FRIDAY Universe target.

    There are exactly three honest ways to obtain a number here, and each is
    labelled with the provenance the client renders:

    * the caller supplies the estimate (``context.point_estimate`` /
      ``context.current_value`` / ``context.probability``) -- the number is
      echoed back and marked ``synthetic`` with the caller named as the source;
    * nobody supplies one and the target is a pipeline target (a capacity
      series this deployment actually measures) -- the forecasting pipeline
      computes a number and the forecast is marked ``synthetic`` with the
      generator named as the source.
    * nobody supplies one and the target names a series provider
      (TASK-FUT-012) -- a daily series is read from Futuris's own stored
      data, fitted through the same model-selection machinery as the
      pipeline, and the forecast is marked ``live`` with the provider named
      as the source. ``selector`` / ``series_fetcher`` are injectable so
      tests can exercise this path without a statsforecast backend or a
      database; production callers leave both unset.

    Every other target has no telemetry source in this deployment, so without
    caller context the forecast is returned in ``insufficient_data`` status
    with the reason recorded -- never a demand number relabelled as a failure
    rate, and never a placeholder value standing in for a forecast.
    """
    try:
        # Strict: an unregistered target is refused before any outbound lookup or
        # write. Resolving it permissively would forecast against a spec invented
        # from the target's name (the public route already validates; this guards
        # every other caller).
        spec = get_target_spec(target, strict=True)
    except KeyError as exc:
        raise ValueError(f"not a registered universe target: {target!r}") from exc
    now = datetime.now(UTC)
    ctx = dict(context or {})

    # Category-volume targets already read the durable IntelX notices that
    # provide their evidence. A second remote context request adds latency but
    # no independent signal, and can consume the shared refresh budget.
    uses_local_intelx_category_series = bool(
        spec.series_provider
        and spec.series_provider.startswith("intelx_category_")
    )
    intelx_reports = (
        await _fetch_intelx_context(target, now)
        if not skip_intelx and not uses_local_intelx_category_series
        else []
    )

    supplied = _caller_supplied_values(ctx)
    if supplied.must_emit:
        forecast = _forecast_from_caller_context(spec, supplied, ctx, now, intelx_reports)
    elif spec.pipeline_target:
        forecast = await _forecast_from_pipeline(
            spec, target, now, intelx_reports, model_budget_seconds=model_budget_seconds
        )
    elif spec.series_provider:
        forecast = await _forecast_from_series_provider(
            spec,
            now,
            intelx_reports,
            session=session,
            selector=selector,
            series_fetcher=series_fetcher,
            model_budget_seconds=model_budget_seconds,
        )
    else:
        forecast = _insufficient_data_forecast(
            spec,
            now,
            error=RuntimeError(
                f"target '{target}' has no configured telemetry pipeline in this "
                "deployment; supply context.point_estimate/current_value/probability "
                "or register a telemetry connector for it"
            ),
            intelx_reports=intelx_reports,
        )

    _apply_intelx_context(forecast, intelx_reports)

    if session is not None:
        repo = ForecastRepository(session)
        await repo.create(forecast)
        await session.commit()

    return forecast


@dataclass
class _CallerValues:
    """Values the caller explicitly supplied, if any."""

    point: float | None = None
    probability: float | None = None
    range_lower: float | None = None
    range_upper: float | None = None

    @property
    def must_emit(self) -> bool:
        return self.point is not None or self.probability is not None


def _caller_supplied_values(ctx: dict[str, Any]) -> _CallerValues:
    point = ctx.get("point_estimate", ctx.get("current_value"))
    lower = ctx.get("range_lower")
    upper = ctx.get("range_upper")
    return _CallerValues(
        point=float(point) if point is not None else None,
        probability=float(ctx["probability"]) if ctx.get("probability") is not None else None,
        range_lower=float(lower) if lower is not None else None,
        range_upper=float(upper) if upper is not None else None,
    )


async def _fetch_intelx_context(target: str, as_of: datetime) -> list[IntelXResearchReport]:
    """Fetch live IntelX research context, tolerating an unreachable peer."""
    from futuris.infra.research_context import fetch_research_reports

    return await fetch_research_reports(target, as_of)


def _apply_intelx_context(forecast: Forecast, reports: list[IntelXResearchReport]) -> None:
    """Attach sourced IntelX signals and conservatively widen forecast ranges.

    Sentiment is explanatory until Futuris has resolved outcomes with which to
    calibrate its effect on the central estimate. IntelX's explicit volatility
    factor can widen, but never narrow, the current forecast interval.
    """
    forecast.model_metadata = {
        **forecast.model_metadata,
        "intelx_context_included": bool(reports),
        "intelx_report_count": len(reports),
    }
    if not reports or forecast.status != ForecastStatus.ACTIVE:
        return

    evidence: list[EvidenceRef] = []
    drivers: list[Driver] = []
    valid_sentiments: list[float] = []
    volatility_multiplier = 1.0
    for report in reports:
        content = {
            "report_id": str(report.report_id),
            "asset_or_sector": report.asset_or_sector,
            "published_at": report.published_at.isoformat(),
            "summary": report.summary,
            "sentiment_score": report.sentiment_score,
            "volatility_impact_factor": report.volatility_impact_factor,
            "key_findings": report.key_findings,
            "tags": report.tags,
        }
        evidence_id = uuid4()
        evidence.append(
            EvidenceRef(
                evidence_id=evidence_id,
                source="intelx_research",
                source_trust=SourceTrust.MEDIUM,
                signal_class=SignalClass.EXTERNAL,
                as_of=report.published_at,
                snapshot_path=f"inline://intelx/reports/{report.report_id}.json",
                content_hash=content_hash_of(content),
                evidence_class=EvidenceClass.LIVE,
            )
        )
        sentiment = float(report.sentiment_score)
        valid_sentiments.append(sentiment)
        direction = "positive" if sentiment > 0 else "negative" if sentiment < 0 else "neutral"
        drivers.append(
            Driver(
                name=f"intelx:{report.asset_or_sector}: {report.summary[:120]}",
                direction=direction,
                strength=min(1.0, abs(sentiment)),
                leading_or_lagging="leading",
                evidence_refs=[evidence_id],
            )
        )
        volatility_multiplier = max(
            volatility_multiplier, float(report.volatility_impact_factor)
        )

    forecast.evidence.extend(evidence)
    forecast.drivers.extend(drivers)
    if volatility_multiplier > 1.0:
        forecast.range_lower = forecast.prediction - (
            forecast.prediction - forecast.range_lower
        ) * volatility_multiplier
        forecast.range_upper = forecast.prediction + (
            forecast.range_upper - forecast.prediction
        ) * volatility_multiplier
        forecast.assumptions.append(
            "IntelX-reported volatility impact widened the forecast range; "
            "the central estimate was not sentiment-adjusted because that effect "
            "has not been calibrated against resolved outcomes"
        )
    forecast.model_metadata = {
        **forecast.model_metadata,
        "intelx_sentiment_mean": sum(valid_sentiments) / len(valid_sentiments),
        "intelx_range_volatility_multiplier": volatility_multiplier,
        "intelx_central_estimate_adjusted": False,
    }


def _context_drivers(ctx: dict[str, Any], evidence_id: UUID) -> list[Driver]:
    """Drivers named after the context keys the caller actually supplied."""
    ignored = {"point_estimate", "current_value", "probability", "range_lower", "range_upper"}
    drivers: list[Driver] = []
    for key, value in ctx.items():
        if key in ignored or isinstance(value, dict | list):
            continue
        drivers.append(
            Driver(
                name=f"context.{key}={value}",
                direction="neutral",
                strength=0.5,
                leading_or_lagging="leading",
                evidence_refs=[evidence_id],
            )
        )
    return drivers


def _forecast_from_caller_context(
    spec: DomainTargetSpec,
    supplied: _CallerValues,
    ctx: dict[str, Any],
    now: datetime,
    intelx_reports: list[IntelXResearchReport],
) -> Forecast:
    """Echo caller-supplied estimates, labelled for exactly what they are."""
    point = supplied.point if supplied.point is not None else (supplied.probability or 0.0) * 100.0
    probability = supplied.probability
    assumptions = ["caller_supplied_context"]

    lower, upper = supplied.range_lower, supplied.range_upper
    if lower is None or upper is None:
        # No interval was supplied. The +/-10% band below is a stated policy,
        # recorded in `assumptions`, not a measured uncertainty.
        half_span = abs(point) * 0.10 or 1.0
        lower = point - half_span if lower is None else lower
        upper = point + half_span if upper is None else upper
        assumptions.append("range_derived_as_+/-10%_of_caller_estimate")

    evidence_id = uuid4()
    evidence = EvidenceRef(
        evidence_id=evidence_id,
        source="caller_context",
        source_trust=SourceTrust.MEDIUM,
        signal_class=SignalClass.HUMAN_INPUT,
        as_of=now,
        snapshot_path=f"inline://universe/{spec.target}/caller-context.json",
        content_hash=content_hash_of(
            {"target": spec.target, "as_of": now.isoformat(), "context": ctx}
        ),
        evidence_class=EvidenceClass.SYNTHETIC,
    )

    drivers = _context_drivers(ctx, evidence_id)
    return Forecast(
        forecast_id=uuid4(),
        target=spec.target,
        as_of=now,
        horizon=timedelta(hours=24),
        expires_at=now + timedelta(hours=24),
        review_at=now + timedelta(hours=6),
        prediction=point,
        range_lower=lower,
        range_upper=upper,
        probability=probability,
        confidence=ConfidenceLevel.LOW,
        drivers=drivers,
        evidence=[evidence],
        assumptions=assumptions,
        model_version=spec.default_model,
        status=ForecastStatus.ACTIVE,
        evidence_class=EvidenceClass.SYNTHETIC,
        evidence_source="caller_supplied_context",
        model_metadata={
            "source": "caller_supplied_context",
            "caller_supplied_fields": sorted(
                k for k in ctx if k in {"point_estimate", "current_value", "probability"}
            ),
            "calibration_notes": (
                "No resolved outcomes back this target; confidence is reported LOW "
                "because calibration quality is unmeasured, not because the estimate "
                "is likely wrong."
            ),
            "intelx_context_included": bool(intelx_reports),
            "prediction_is_not_authorization": True,
        },
    )


async def _forecast_from_pipeline(
    spec: DomainTargetSpec,
    target: str,
    now: datetime,
    intelx_reports: list[IntelXResearchReport],
    model_budget_seconds: float | None = None,
) -> Forecast:
    """Compute the forecast from configured telemetry, or refuse honestly."""
    from futuris.core.pipeline import ForecastingPipeline

    try:
        pipeline = ForecastingPipeline()
        result = await pipeline.run(
            target=target,
            as_of=now,
            horizon=timedelta(hours=24),
            lookback_days=14,
            capacity_threshold=spec.high_risk_threshold,
            model_budget_seconds=model_budget_seconds,
        )
    except Exception as exc:
        logger.warning("universe_forecast_insufficient_data", target=target, error=str(exc))
        return _insufficient_data_forecast(spec, now, error=exc, intelx_reports=intelx_reports)

    forecast = result.forecast
    # ForecastingPipeline derives these fields from the connector and the
    # observations it actually consumed. Preserve that provenance here: a
    # blanket synthetic label hid valid live inputs (for example FRED) and
    # described configured remote sources as generated data.
    if forecast.evidence_class == EvidenceClass.SYNTHETIC:
        forecast.assumptions = [
            *forecast.assumptions,
            "inputs include synthetic or generated data; this forecast is not a live measurement",
        ]
    forecast.model_metadata = {
        **forecast.model_metadata,
        "intelx_context_included": bool(intelx_reports),
        "stage_durations_ms": result.stage_durations_ms,
    }
    return forecast


async def _forecast_from_series_provider(
    spec: DomainTargetSpec,
    now: datetime,
    intelx_reports: list[IntelXResearchReport],
    *,
    session: AsyncSession | None,
    selector: Any | None,
    series_fetcher: SeriesProvider | None,
    model_budget_seconds: float | None = None,
) -> Forecast:
    """Fit a forecast on a measured daily series from Futuris's stored data.

    Refusal is preserved end-to-end: an unreadable provider, a series
    shorter than ``MIN_PROVIDER_POINTS``, or an unavailable statsforecast
    backend (``StatsForecastUnavailableError`` from the selector -- the
    state of every deployment before the py3.12 flip) all land in
    ``insufficient_data`` with the reason recorded, exactly like the
    pipeline path.
    """
    try:
        if series_fetcher is not None:
            series = await series_fetcher(session, days=PROVIDER_SERIES_DAYS, now=now)
        elif session is None:
            raise RuntimeError(
                f"target '{spec.target}' reads its series from stored data "
                "but no database session was supplied"
            )
        else:
            provider = get_series_provider(spec.series_provider or "")
            series = await provider(session, days=PROVIDER_SERIES_DAYS, now=now)
    except Exception as exc:
        logger.warning("universe_forecast_series_unavailable", target=spec.target, error=str(exc))
        return _insufficient_data_forecast(spec, now, error=exc, intelx_reports=intelx_reports)

    if len(series) < MIN_PROVIDER_POINTS:
        return _insufficient_data_forecast(
            spec,
            now,
            error=RuntimeError(
                f"stored series for target '{spec.target}' has {len(series)} daily "
                f"points; {MIN_PROVIDER_POINTS} required before a fit is honest"
            ),
            intelx_reports=intelx_reports,
        )

    if all(float(v) == 0.0 for _, v in series):
        # TASK-FUT-013: the providers zero-fill missing days, so a window in
        # which the underlying store recorded NOTHING arrives as a full-length
        # all-zero series and would otherwise fit into an ACTIVE forecast of
        # 0.0 labelled LIVE -- an absent intake (e.g. the Memora event consumer
        # never ran, or the IntelX feed was never enabled) presented as a
        # measured zero volume. A measured series and an unmeasured one are
        # indistinguishable inside the values alone, so the honest answer for
        # a window with zero observed events is insufficient_data, exactly as
        # for a short series. The target recovers on its own as soon as one
        # event lands in the window.
        return _insufficient_data_forecast(
            spec,
            now,
            error=RuntimeError(
                f"stored series for target '{spec.target}' contains no observed "
                f"events in the {len(series)}-day window (every daily value is "
                "0); refusing to present an unmeasured intake as a measured "
                "zero-volume forecast"
            ),
            intelx_reports=intelx_reports,
        )

    try:
        import pandas as pd

        index = pd.DatetimeIndex(
            [datetime(d.year, d.month, d.day, tzinfo=UTC) for d, _ in series]
        )
        values = pd.Series([float(v) for _, v in series], index=index, dtype=float)
        features = pd.DataFrame(index=index)
        val_steps = min(7, max(2, len(series) // 5))
        select = selector if selector is not None else select_best_adapter
        outcome = select(
            PROVIDER_CANDIDATES,
            x_train=features.iloc[:-val_steps],
            y_train=values.iloc[:-val_steps],
            y_val=values.iloc[-val_steps:].to_numpy(),
            as_of=now,
            val_steps=val_steps,
            step_minutes=PROVIDER_STEP_MINUTES,
            budget_seconds=model_budget_seconds,
        )
        adapter = outcome.adapter
        adapter.fit(features, values, as_of=now)
        prediction = adapter.predict(
            horizon=1,
            capacity_threshold=spec.high_risk_threshold,
            probability_method="empirical",
        )
    except Exception as exc:
        logger.warning("universe_forecast_series_fit_failed", target=spec.target, error=str(exc))
        return _insufficient_data_forecast(spec, now, error=exc, intelx_reports=intelx_reports)

    point = (
        float(prediction.point_forecast[0])
        if prediction.point_forecast
        else float(prediction.central_estimate)
    )
    lower, upper = float(prediction.range_lower), float(prediction.range_upper)
    if lower > upper:
        lower, upper = upper, lower
    try:
        model_version = model_registry.get_version_string(adapter)
    except Exception:
        model_version = f"{adapter.name}@series-provider"
    if getattr(outcome, "is_fallback", False):
        model_version = f"{model_version}:fallback_after_candidate_failures"

    evidence_id = uuid4()
    evidence = EvidenceRef(
        evidence_id=evidence_id,
        source=f"stored_series:{spec.series_provider}",
        source_trust=SourceTrust.HIGH,
        signal_class=SignalClass.TELEMETRY,
        as_of=now,
        snapshot_path=f"inline://universe/{spec.target}/stored-series.json",
        content_hash=content_hash_of(
            {
                "target": spec.target,
                "provider": spec.series_provider,
                "points": [(d.isoformat(), v) for d, v in series],
            }
        ),
        evidence_class=EvidenceClass.LIVE,
    )
    drivers = [
        Driver(
            name=f"stored_series:{spec.series_provider} last={series[-1][1]:.0f} {spec.unit}",
            direction="neutral",
            strength=0.5,
            leading_or_lagging="leading",
            evidence_refs=[evidence_id],
        )
    ]
    return Forecast(
        forecast_id=uuid4(),
        target=spec.target,
        as_of=now,
        horizon=timedelta(hours=24),
        expires_at=now + timedelta(hours=24),
        review_at=now + timedelta(hours=6),
        prediction=point,
        range_lower=lower,
        range_upper=upper,
        probability=prediction.exceedance_probability,
        confidence=ConfidenceLevel.LOW,
        drivers=drivers,
        evidence=[evidence],
        assumptions=[
            f"fitted on Futuris's own stored daily series (provider "
            f"'{spec.series_provider}', {len(series)} points); no resolved "
            "outcomes back this target yet"
        ],
        model_version=model_version,
        status=ForecastStatus.ACTIVE,
        evidence_class=EvidenceClass.LIVE,
        evidence_source=f"stored_series:{spec.series_provider}",
        model_metadata={
            "source": "stored_series_provider",
            "provider": spec.series_provider,
            "series_points": len(series),
            "series_start": series[0][0].isoformat(),
            "series_end": series[-1][0].isoformat(),
            "series_last_value": series[-1][1],
            **outcome.metadata(),
            "calibration_notes": (
                "No resolved outcomes back this target; confidence is reported LOW "
                "because calibration quality is unmeasured, not because the estimate "
                "is likely wrong."
            ),
            "intelx_context_included": bool(intelx_reports),
            "prediction_is_not_authorization": True,
        },
    )


def _insufficient_data_forecast(
    spec: DomainTargetSpec,
    now: datetime,
    *,
    error: Exception,
    intelx_reports: list[IntelXResearchReport] | None = None,
) -> Forecast:
    """Return a forecast that states it has no numbers, instead of inventing them."""
    reason = f"{type(error).__name__}: {error}"
    return Forecast(
        forecast_id=uuid4(),
        target=spec.target,
        as_of=now,
        horizon=timedelta(hours=24),
        expires_at=now + timedelta(hours=24),
        review_at=now + timedelta(hours=6),
        prediction=0.0,
        range_lower=0.0,
        range_upper=0.0,
        probability=None,
        confidence=ConfidenceLevel.INSUFFICIENT_DATA,
        drivers=[],
        evidence=[],
        assumptions=[f"INSUFFICIENT_DATA: {reason}"],
        model_version="none",
        status=ForecastStatus.INSUFFICIENT_DATA,
        evidence_class=EvidenceClass.SYNTHETIC,
        evidence_source=None,
        model_metadata={
            "blocked_reason": "insufficient_data_detected",
            "error": reason,
            "intelx_context_included": bool(intelx_reports),
            "intelx_report_count": len(intelx_reports or []),
            "prediction_is_not_authorization": True,
        },
        calibration_metrics={"error": "insufficient_data", "detail": reason},
    )


async def _paced_pass(
    session: AsyncSession,
    targets: list[str],
    budget_seconds: float,
    sink: dict[str, Any] | None = None,
) -> int:
    """Generate a forecast for each target in order, within ``budget_seconds``.

    Sequential rather than concurrent because each forecast persists through the
    caller's session. ``sink``, when given, collects the forecasts by target.
    Returns how many were generated; a target that exhausts the budget stops the
    pass, so the caller waits a bounded time instead of one client timeout each.
    """
    started = time.monotonic()
    generated = 0

    for target in targets:
        remaining = budget_seconds - (time.monotonic() - started)
        if remaining <= 0:
            logger.info(
                "refresh_budget_exhausted",
                generated=generated,
                pending=len(targets) - generated,
            )
            break
        try:
            # The compute is already bounded by ``model_budget_seconds``; the
            # grace period exists so the timer does not cancel the tiny write
            # that follows a fit. Cancelling a flush invalidates the connection
            # and leaves the session unusable, which is far worse than finishing
            # a fraction of a second late.
            forecast = await asyncio.wait_for(
                generate_universe_forecast(
                    target, session=session, model_budget_seconds=max(0.1, remaining - 0.25)
                ),
                timeout=remaining + WRITE_GRACE_SECONDS,
            )
        except TimeoutError:
            logger.warning(
                "refresh_target_timed_out",
                target=target,
                budget_seconds=budget_seconds,
            )
            await _recover_session(session)
            break
        if sink is not None:
            sink[target] = forecast
        generated += 1

    return generated


async def _recover_session(session: AsyncSession) -> None:
    """Clear the pending-rollback state a cancelled write leaves behind.

    ``asyncio.wait_for`` can cancel a target in the middle of its INSERT, after
    which the session refuses all further use. That used to turn a bounded
    refresh into a 500 on the matrix pass. Only the cancelled target's write is
    lost: every completed target was committed by
    :func:`generate_universe_forecast`.
    """
    if getattr(session, "is_active", True):
        return
    try:
        await session.rollback()
        logger.info("refresh_session_recovered_from_cancelled_write")
    except Exception as exc:
        logger.warning("refresh_session_recovery_failed", error=str(exc))


def _spec_has_data_path(spec: DomainTargetSpec) -> bool:
    """True when a target can produce a number without caller context.

    Only pipeline targets and TASK-FUT-012 series-provider targets have a
    data path in this deployment; every other target can only ever answer
    ``insufficient_data`` without caller-supplied context.
    """
    return bool(spec.pipeline_target or spec.series_provider)


def _prioritized(targets: list[str]) -> list[str]:
    """Order a refresh pass so data-path targets are attempted first.

    TASK-FUT-013: the registry lists the three series-provider targets
    last, and a paced pass stops when its budget runs out -- with a slow
    IntelX peer each earlier target can burn its full research timeout,
    so the only targets that can produce a real (LIVE) forecast were the
    ones the budget never reached. Targets without a data path keep
    their registry order behind them; they can only refuse, so letting
    them go last costs nothing.
    """
    return sorted(
        targets,
        key=lambda t: 0 if _spec_has_data_path(UNIVERSE_TARGETS[t]) else 1,
    )


async def refresh_all_within_budget(
    session: AsyncSession,
    *,
    budget_seconds: float = REFRESH_BUDGET_SECONDS,
) -> int:
    """Regenerate the forecast for every universe target, within the budget."""
    return await _paced_pass(session, _prioritized(list(UNIVERSE_TARGETS)), budget_seconds)


async def refresh_missing_within_budget(
    session: AsyncSession,
    present: dict[str, Any],
    *,
    budget_seconds: float = REFRESH_BUDGET_SECONDS,
) -> int:
    """Backfill universe targets that have no active forecast yet.

    ``present`` is updated in place so a caller can assemble the matrix from it.

    TASK-FUT-013: a data-path target whose latest stored forecast is an
    ``insufficient_data`` refusal counts as missing too. Before this, a
    refusal written while the statsforecast backend was absent (every
    deployment before the py3.12 flip) satisfied the matrix forever: the
    target was never retried, so the flip alone could not produce its
    first real forecast through this path. Targets without a data path
    keep the old rule -- retrying them on every read would spend the
    budget re-refusing targets that can only answer with caller context.
    """
    missing = [
        target
        for target, spec in UNIVERSE_TARGETS.items()
        if present.get(target) is None
        or (
            _spec_has_data_path(spec)
            and getattr(present[target], "status", None) == ForecastStatus.INSUFFICIENT_DATA
        )
    ]
    return await _paced_pass(session, _prioritized(missing), budget_seconds, sink=present)
