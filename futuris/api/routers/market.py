"""Market forecasting: real market data, IntelX context and Memora persistence."""

import asyncio
from datetime import datetime, timedelta, timezone
UTC = timezone.utc  # 3.11+ name: datetime.UTC is timezone.utc
from typing import Annotated, Any
from uuid import uuid4

from fastapi import APIRouter, Body, Depends, HTTPException, Query, status
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from futuris.api.deps import get_db_session, get_forecast_repo
from futuris.api.errors import FuturisAPIError
from futuris.connectors.intelx_context import IntelXContextInjector, IntelXResearchReport
from futuris.market_data.service import MarketDataBackbone
from futuris.core.enums import (
    ConfidenceLevel,
    EvidenceClass,
    ForecastStatus,
    SignalClass,
    SourceTrust,
)
from futuris.core.hashing import content_hash_of
from futuris.core.schemas import Driver, EvidenceRef, Forecast
from futuris.ecosystem.adapters import ecosystem_adapter
from futuris.evaluation.calibration import CalibrationAnalyzer
from futuris.features.calendar_context import (
    CalendarFeed,
    build_calendar_context,
    format_headline,
)
from futuris.features.event_context import build_event_context, headline_event
from futuris.infra.audit import AuditLogger
from futuris.infra.auth import AllowAnonymousHeavyRead, AllowAnonymousRead, RequireAnalyst
from futuris.infra.config import settings
from futuris.infra.logging import get_logger
from futuris.integrations.memora_forecast_publisher import (
    MemoraForecastPublishError,
    publish_forecast_advisory,
)
from futuris.presentation.uncertainty import forecast_presentation
from futuris.storage.db import safe_rollback
from futuris.storage.repositories import ForecastRepository, OutcomeRepository

logger = get_logger("futuris.api.market")

router = APIRouter(tags=["Market and Stratex Forecasting"])


class MarketForecastRequest(BaseModel):
    """Payload sent by Stratex FuturisMarketClient or ecosystem trading orchestrators."""

    symbol: str = Field(
        default="BTCUSDT", description="Trading asset symbol (e.g. BTCUSDT, ETHUSDT)"
    )
    horizons: list[str] = Field(default_factory=lambda: ["24h"], description="Forecast horizons")
    include_intelx: bool = Field(default=True, description="Enrich with IntelX exogenous research")
    include_calendar: bool = Field(
        default=True,
        description="Enrich with the economic-calendar feed (TASK-FUT-030)",
    )
    include_inference: bool = Field(
        default=True, description="Ground with multi-agent Inference Gateway"
    )


class VolatilityForecastPayload(BaseModel):
    probability: float = Field(..., description="Probability of elevated volatility spike")
    confidence: float = Field(..., description="Meta-confidence score")
    horizon_hours: int = Field(default=24, description="Horizon in hours")
    range_pct: list[float] = Field(
        default_factory=lambda: [-3.0, 3.0], description="Expected price volatility range %"
    )
    expected_volatility: float = Field(
        default=0.035, description="Annualized or daily standard deviation estimate"
    )
    drivers: list[str] = Field(default_factory=list, description="Primary causal drivers")


class DrawdownRiskPayload(BaseModel):
    probability: float = Field(
        ..., description="Probability of exceeding maximum allowable drawdown threshold"
    )
    threshold_pct: float = Field(default=0.05, description="Drawdown trigger threshold (5%)")
    horizon_hours: int = Field(default=24, description="Horizon in hours")
    risk_level: str = Field(default="LOW", description="LOW | MEDIUM | HIGH | CRITICAL")


class RegimeOutlookPayload(BaseModel):
    current: str = Field(
        ...,
        description="Current detected market regime: TRENDING_BULL | TRENDING_BEAR | RANGING | "
            "HIGH_VOLATILITY",
    )
    # TASK-FUT-002: no regime history is measured by this path, so no
    # transition probability is reported. It previously carried an
    # arbitrary transform of the volatility probability (vol_prob * 0.6
    # clamped to [0.15, 0.45]) dressed as a measured likelihood.
    transition_probability: float | None = Field(
        default=None, description="Likelihood of regime shift over horizon (not measured)"
    )
    transition_probability_status: str = Field(
        default="not_measured",
        description="Why transition_probability is absent: no regime transition history is tracked",
    )
    predicted_direction: str = Field(..., description="UPWARD | DOWNWARD | SIDEWAYS | VOLATILE")
    rationale: str = Field(
        ...,
        description="Explanatory synthesis of quantitative telemetry and IntelX exogenous context",
    )


class MarketEventPayload(BaseModel):
    """One real-world event classified from an IntelX research report
    (TASK-IG-FUT-02). The title is the report's own text, cited by id."""

    title: str
    category: str
    source: str = "intelx"
    source_report_id: str
    published_at: str


class EventContextPayload(BaseModel):
    """Event context block. Status is one of available / none_reported /
    source_unavailable / not_requested -- stated, never filled in."""

    status: str = "not_requested"
    events: list[MarketEventPayload] = Field(default_factory=list)


class CalendarEventPayload(BaseModel):
    """One high-impact event from the economic-calendar feed (TASK-FUT-030).
    The event is the feed's own record, cited verbatim -- never paraphrased
    or invented."""

    date: str
    time: str = ""
    name: str
    kind: str  # "macro" | "earnings"
    impact: str  # "high" | "medium" | "low"
    country: str = ""
    symbol: str = ""
    forecast: str = ""
    previous: str = ""
    actual: str = ""


class CalendarContextPayload(BaseModel):
    """Calendar context block. Status is one of available / none_upcoming /
    source_unavailable / not_requested -- stated, never filled in."""

    status: str = "not_requested"
    events: list[CalendarEventPayload] = Field(default_factory=list)
    headline: CalendarEventPayload | None = None
    store_path: str | None = None
    store_mtime: str | None = None
    last_refresh_ok: bool | None = None
    refresh_attempted: bool = False


class MarketForecastResponse(BaseModel):
    status: str = "OK"
    symbol: str
    volatility_forecast: VolatilityForecastPayload
    drawdown_risk: DrawdownRiskPayload
    regime_outlook: RegimeOutlookPayload
    intelx_context_included: bool
    inference_grounded: bool
    forecast_id: str
    timestamp: str
    memora_event_id: str | None = None
    evidence_class: EvidenceClass = EvidenceClass.SYNTHETIC
    evidence_source: str | None = None
    # TASK-FUT-002: the confidence in VolatilityForecastPayload is either
    # derived from resolved market outcomes (status "measured", derivation
    # stated) or the declared 0.0 uncalibrated sentinel -- never a fixed
    # plausible-looking constant.
    confidence_status: str = "uncalibrated"
    confidence_derivation: str | None = None
    # TASK-IG-FUT-02: geopolitical/event context classified from the
    # IntelX reports behind this forecast, each event cited to its
    # source report. Explanatory only -- it moves no number above.
    event_context: EventContextPayload = Field(
        default_factory=lambda: EventContextPayload(status="not_requested")
    )
    # TASK-FUT-030: economic-calendar context from the IG2-STR-11 feed
    # (Stratex/research/economic_calendar.py), each event cited to the
    # feed's own record. Explanatory only -- it moves no number above.
    calendar_context: CalendarContextPayload = Field(
        default_factory=lambda: CalendarContextPayload(status="not_requested")
    )
    # TASK-FUT-008: plain-language presentation — horizon in words, the
    # method named as the deterministic telemetry rule it is, and the
    # range_pct stated as a rule bound rather than a statistical interval.
    presentation: dict[str, Any] = Field(default_factory=dict)


class MarketAccuracyResponse(BaseModel):
    total_evaluated: int
    accuracy_pct: float
    brier_score: float
    status: str
    recent_records: list[dict[str, Any]] = []
    evidence_class: EvidenceClass | None = None
    sample_note: str | None = None


async def _market_confidence(
    forecast_repo: ForecastRepository | None,
) -> tuple[float, str, str]:
    """Meta-confidence for a market forecast, derived or declared absent.

    Returns ``(score, status, derivation)``. The score is ``1 - ECE`` over
    the resolved market forecasts stored in this database when such pairs
    exist; otherwise it is the declared uncalibrated sentinel ``0.0`` with
    the reason stated. TASK-FUT-002 replaces the previous fixed formula
    (base 0.84, floor 0.65, minus an IntelX penalty), which produced a
    confident-looking number from no measurement at all.
    """
    if forecast_repo is None:
        return (
            0.0,
            "uncalibrated",
            "no forecast store attached, so no resolved market outcomes "
            "were available to calibrate against",
        )
    try:
        pairs = await OutcomeRepository(forecast_repo.session).list_resolved_with_forecasts(
            target_prefix="market:"
        )
    except Exception as exc:
        logger.warning("market_calibration_lookup_failed", error=type(exc).__name__)
        return (
            0.0,
            "uncalibrated",
            "resolved market outcomes could not be read, so no calibration was measured",
        )
    usable = [
        (forecast, outcome)
        for forecast, outcome in pairs
        if forecast.probability is not None and outcome.event_occurred is not None
    ]
    if not usable:
        return (
            0.0,
            "uncalibrated",
            "no resolved market forecasts with probabilities yet, so no "
            "calibration has been measured",
        )
    ece = CalibrationAnalyzer().compute_expected_calibration_error(
        [float(forecast.probability) for forecast, _ in usable],
        [bool(outcome.event_occurred) for _, outcome in usable],
    )
    return (
        round(1.0 - ece, 4),
        "measured",
        f"1 - ECE over {len(usable)} resolved market forecasts (ECE={ece})",
    )


# TASK-FUT-030: default for _generate_market_prediction's calendar_feed --
# build the real IG2-STR-11 feed lazily. An explicit None means the feed is
# unavailable (source_unavailable); a passed feed object is used as-is (tests).
_CALENDAR_AUTO: Any = object()


async def _generate_market_prediction(
    symbol: str,
    horizon_hours: int = 24,
    include_intelx: bool = True,
    include_calendar: bool = True,
    include_inference: bool = True,
    forecast_repo: ForecastRepository | None = None,
    intelx_catalyst: tuple[str, str] | None = None,
    actor_label: str = "system",
    # TASK-FUT-030: injectable calendar feed for tests. The default
    # (_CALENDAR_AUTO) builds the real feed lazily; an explicit None
    # means "feed unavailable" and yields source_unavailable.
    calendar_feed: Any = _CALENDAR_AUTO,
) -> MarketForecastResponse:
    """Combine Stratex telemetry, IntelX research and Inference into a market forecast."""
    clean_sym = symbol.upper().strip() if symbol else "BTCUSDT"
    now = datetime.now(UTC)
    forecast_id = uuid4()

    # 1. Ingest IntelX Exogenous Market Intelligence
    intelx_reports = []
    exogenous_adj = {
        "sentiment_multiplier": 1.0,
        "volatility_multiplier": 1.0,
        "confidence_penalty": 0.0,
    }
    top_findings = []
    intelx_fetch_failed = False
    if include_intelx:
        intelx_client = IntelXContextInjector(
            base_url=settings.INTELX_URL,
            api_key=settings.INTELX_API_KEY,
        )
        try:
            intelx_reports = await intelx_client.fetch_recent_research(
                asset_or_sector=clean_sym,
                lookback_days=7,
                as_of=now,
            )
        except Exception as exc:
            intelx_fetch_failed = True
            logger.warning("intelx_market_query_failed", symbol=clean_sym, error=type(exc).__name__)
        try:
            intelx_reports.extend(
                await intelx_client.fetch_durable_notice_context(
                    asset_or_sector=clean_sym,
                    lookback_days=7,
                    as_of=now,
                )
            )
        except Exception as exc:
            logger.warning(
                "intelx_notice_inbox_unavailable", symbol=clean_sym, error=type(exc).__name__
            )
        if intelx_reports:
            intelx_reports.sort(key=lambda report: report.published_at, reverse=True)
            exogenous_adj = intelx_client.compute_exogenous_adjustments(intelx_reports)
            top_findings = intelx_reports[0].key_findings
            logger.info(
                "intelx_market_context_acquired",
                symbol=clean_sym,
                sentiment=intelx_reports[0].sentiment_score,
                findings_count=len(top_findings),
            )
    if intelx_catalyst:
        catalyst_id, catalyst_summary = intelx_catalyst
        from uuid import NAMESPACE_URL, uuid5

        intelx_reports.append(
            IntelXResearchReport(
                report_id=uuid5(NAMESPACE_URL, catalyst_id),
                asset_or_sector=clean_sym,
                published_at=now,
                summary=catalyst_summary,
                sentiment_score=0.0,
                volatility_impact_factor=1.0,
                key_findings=[catalyst_summary],
                tags=["intelx", "webhook_catalyst"],
            )
        )
        top_findings = [catalyst_summary]

    # TASK-IG-FUT-02: classify the reports behind this forecast into
    # cited market events (geopolitical conflict, sanctions/trade,
    # energy supply, monetary policy, regulatory) so the outlook can
    # explain event-driven moves. Explanatory only: no forecast number
    # reads this block, and an unreachable IntelX is reported as
    # source_unavailable rather than backfilled.
    event_context_model = build_event_context(
        intelx_reports,
        requested=include_intelx,
        source_failed=intelx_fetch_failed,
    )
    event_context = EventContextPayload(
        status=event_context_model.status,
        events=[
            MarketEventPayload(
                title=event.title,
                category=event.category,
                source=event.source,
                source_report_id=event.source_report_id,
                published_at=event.published_at.isoformat(),
            )
            for event in event_context_model.events
        ],
    )

    # TASK-FUT-030: economic-calendar context from the IG2-STR-11 feed
    # (Stratex/research/economic_calendar.py). The feed is consumed
    # directly -- its own module, classification and store -- so the
    # outlook can name the macro release / earnings date it opens on.
    # Explanatory only: no forecast number reads this block, and an
    # unreadable feed is reported as source_unavailable rather than
    # backfilled.
    feed_obj: CalendarFeed | None = None
    if calendar_feed is _CALENDAR_AUTO:
        try:
            feed_obj = CalendarFeed(
                module_path=settings.ECON_CALENDAR_MODULE_PATH,
                store_path=settings.ECON_CALENDAR_STORE_PATH,
                refresh_max_age_hours=settings.ECON_CALENDAR_REFRESH_MAX_AGE_HOURS,
            )
        except (FileNotFoundError, ImportError) as exc:
            logger.warning(
                "econ_calendar_feed_unavailable", error=type(exc).__name__
            )
            feed_obj = None
    elif calendar_feed is not None:
        feed_obj = calendar_feed
    if include_calendar and feed_obj is not None:
        # The refresh is synchronous (Nasdaq calls via requests); keep
        # it off the event loop. It only runs when the store is stale
        # (missing or older than the configured max age).
        await asyncio.to_thread(feed_obj.refresh_if_stale)
    calendar_context_model = build_calendar_context(
        feed_obj, requested=include_calendar
    )
    calendar_context = CalendarContextPayload(
        status=calendar_context_model.status,
        events=[
            CalendarEventPayload(**event.model_dump())
            for event in calendar_context_model.events
        ],
        headline=(
            CalendarEventPayload(**calendar_context_model.headline.model_dump())
            if calendar_context_model.headline is not None
            else None
        ),
        store_path=calendar_context_model.store_path,
        store_mtime=calendar_context_model.store_mtime,
        last_refresh_ok=calendar_context_model.last_refresh_ok,
        refresh_attempted=calendar_context_model.refresh_attempted,
    )

    # 2. Ingest real market OHLCV. MarketDataBackbone records the provider
    # and has no synthetic fallback; an unavailable or stale feed fails closed.
    market_data = None
    try:
        market_data = await MarketDataBackbone.from_settings().get_ohlcv(
            clean_sym,
            start=now - timedelta(days=14),
            end=now,
            interval="1h",
        )
    except Exception as exc:
        logger.warning("market_data_unavailable", error=type(exc).__name__)
    bars = sorted(
        market_data.bars if market_data and market_data.status == "ok" else [],
        key=lambda bar: bar.timestamp,
    )
    # Need 24 hourly returns for a daily realized-vol estimate and a week of
    # closes to measure the observed peak-to-current drawdown.
    closes = [float(bar.close) for bar in bars if float(bar.close) > 0]
    fresh = bool(bars and (now - bars[-1].timestamp).total_seconds() <= 3 * 3600)
    if len(closes) < 169 or not fresh:
        raise HTTPException(
            status_code=503,
            detail="Fresh market OHLCV history is required; no placeholder forecast was generated.",
        )
    import math

    returns = [math.log(closes[i] / closes[i - 1]) for i in range(1, len(closes))]
    daily_returns = returns[-24:]
    daily_mean = sum(daily_returns) / len(daily_returns)
    daily_std = math.sqrt(
        sum((value - daily_mean) ** 2 for value in daily_returns)
        / (len(daily_returns) - 1)
    )
    volatility_metric = daily_std * math.sqrt(365)
    peak = max(closes[-168:])
    drawdown_metric = max(0.0, (peak - closes[-1]) / peak * 100.0)
    equity_val: float | None = None
    telemetry_evidence = {
        "symbol": clean_sym,
        "as_of": now.isoformat(),
        "provider": market_data.provider,
        "source": market_data.source,
        "interval": market_data.interval,
        "bar_count": len(bars),
        "first_bar_at": bars[0].timestamp.isoformat(),
        "last_bar_at": bars[-1].timestamp.isoformat(),
        "recent_24h_log_return_std_annualized": volatility_metric,
        "observed_7d_peak_drawdown_pct": drawdown_metric,
        "bars": [bar.model_dump(mode="json") for bar in bars],
    }
    # 3. Compute Volatility Forecast
    sentiment = float(exogenous_adj.get("sentiment_multiplier", 1.0))
    vol_mult = float(exogenous_adj.get("volatility_multiplier", 1.0))
    base_prob = min(0.92, max(0.12, (volatility_metric * 0.70) * vol_mult))
    vol_prob = round(base_prob, 3)
    # TASK-FUT-002: confidence is derived from resolved market outcomes or
    # declared uncalibrated (see _market_confidence) -- not a fixed base.
    confidence_score, confidence_status, confidence_derivation = await _market_confidence(
        forecast_repo
    )

    lower_pct = round(-2.5 * vol_mult, 2)
    upper_pct = round((3.5 if sentiment >= 1.0 else 1.8) * vol_mult, 2)

    # TASK-FUT-002: drivers name only inputs that actually fed the
    # computation. The equity level is context (it sits in the evidence
    # hash below), not a driver; and when IntelX returned no findings there
    # is no IntelX driver -- the previous code appended a filler
    # "intelx:market_liquidity_baseline" in exactly that case.
    drivers_list = [f"market_annualized_volatility:{volatility_metric:.2f}"]
    # Strength carried into the persisted forecast, per driver: for the
    # volatility driver it is the computed spike probability itself; for
    # the IntelX driver it is the magnitude of the exogenous adjustment
    # the research actually applied.
    driver_strengths: dict[str, float] = {drivers_list[0]: vol_prob}
    if top_findings:
        drivers_list.append(f"intelx:{top_findings[0][:40]}")
        driver_strengths[drivers_list[1]] = round(
            min(1.0, max(abs(sentiment - 1.0), abs(vol_mult - 1.0))), 2
        )

    # 4. Compute Drawdown Risk
    base_dd_prob = min(
        0.85, max(0.08, (drawdown_metric / 15.0) * (1.2 if sentiment < 0.9 else 0.85))
    )
    dd_prob = round(base_dd_prob, 3)
    dd_level = "HIGH" if dd_prob > 0.40 else ("MEDIUM" if dd_prob > 0.20 else "LOW")

    # 5. Determine Regime Outlook
    if sentiment > 1.10 and vol_prob < 0.50:
        regime = "TRENDING_BULL"
        predicted_dir = "UPWARD"
        rationale = (
            "IntelX market signals indicate strong spot accumulation and favorable "
            f"liquidity for {clean_sym}."
        )
    elif sentiment < 0.90 or dd_prob > 0.35:
        regime = "TRENDING_BEAR"
        predicted_dir = "DOWNWARD"
        rationale = (
            f"Elevated drawdown pressure ({dd_prob * 100:.1f}%) and conservative market "
            "sentiment require defensive posture."
        )
    elif vol_prob > 0.55:
        regime = "HIGH_VOLATILITY"
        predicted_dir = "VOLATILE"
        rationale = (
            f"IntelX volatility multiplier ({vol_mult:.2f}x) flags expanding price "
            f"distribution for {clean_sym}."
        )
    else:
        regime = "RANGING"
        predicted_dir = "SIDEWAYS"
        rationale = f"{clean_sym} trading in consolidated regime with bounded drawdown risk."

    if top_findings:
        rationale += f" Catalyst: {top_findings[0]}"

    # TASK-IG-FUT-02: when a real-world event sits behind this outlook,
    # the rationale says so -- the event's own reported text, its
    # category, and its source, so a war-driven move reads as one.
    headline = headline_event(event_context_model.events)
    if headline is not None:
        rationale += (
            f" Event context [{headline.category}]: {headline.title} "
            f"(IntelX, {headline.published_at.date().isoformat()})."
        )

    # TASK-FUT-030: when a high-impact calendar release sits inside the
    # outlook window, the rationale names it -- the feed's own record,
    # its kind/impact, and its date, so a CPI/FOMC-driven move reads as one.
    if calendar_context_model.headline is not None:
        rationale += " " + format_headline(calendar_context_model.headline)

    # 6. Qualitative Grounding with Multi-Agent Inference Gateway
    inference_grounded = False
    if include_inference:
        try:
            inf_enhancement = await ecosystem_adapter.enhance_forecast_with_inference(
                metric_name=f"market:crypto:{clean_sym}:volatility_{horizon_hours}h",
                point_estimate=volatility_metric,
                range_lower=lower_pct,
                range_upper=upper_pct,
                # TASK-FUT-008: record the deterministic market-data rule honestly;
                # no statsforecast or GARCH model runs on this path.
                # The label sent to Inference names the actual deterministic method.
                model_used="heuristic:market_volatility_rule@v1",
                probability=vol_prob,
                contextual_factors=[
                    rationale,
                    *([f"Stratex equity: ${equity_val:.2f}"] if equity_val is not None else []),
                ],
                target_context={"domain": "cryptocurrency_trading", "symbol": clean_sym},
            )
            if inf_enhancement and "consensus" in inf_enhancement:
                consensus_summary = inf_enhancement["consensus"].get("summary", "")[:100]
                rationale += f" [Inference Consensus: {consensus_summary}]"
                inference_grounded = True
        except Exception as exc:
            logger.debug("inference_enhancement_skipped", error=str(exc))

    # 7. Persist to Futuris Database if repository provided
    persisted_forecast: Forecast | None = None
    if forecast_repo:
        try:
            conf_enum = (
                ConfidenceLevel.HIGH
                if confidence_score >= 0.85
                else (ConfidenceLevel.MEDIUM if confidence_score >= 0.70 else ConfidenceLevel.LOW)
            )
            ev_id = uuid4()
            evidence_item = EvidenceRef(
                evidence_id=ev_id,
                source=market_data.source or f"market_data:{market_data.provider}",
                source_trust=SourceTrust.HIGH,
                signal_class=SignalClass.TELEMETRY,
                as_of=now,
                snapshot_path=f"inline://market/{clean_sym}/{market_data.provider}-ohlcv.json",
                content_hash=content_hash_of(telemetry_evidence),
                evidence_class=EvidenceClass.LIVE,
            )
            db_forecast = Forecast(
                forecast_id=forecast_id,
                target=f"market:crypto:{clean_sym}:volatility_{horizon_hours}h",
                as_of=now,
                horizon=timedelta(hours=horizon_hours),
                expires_at=now + timedelta(hours=horizon_hours),
                review_at=now + (timedelta(hours=horizon_hours) / 4),
                prediction=volatility_metric,
                range_lower=lower_pct,
                range_upper=upper_pct,
                probability=vol_prob,
                confidence=conf_enum,
                drivers=[
                    Driver(
                        name=d[:32],
                        direction="positive" if sentiment >= 1.0 else "negative",
                        strength=driver_strengths.get(d, 0.0),
                        leading_or_lagging="leading",
                        evidence_refs=[ev_id],
                    )
                    for d in drivers_list[:3]
                ],
                evidence=[evidence_item],
                assumptions=[rationale],
                # TASK-TRUST-001 honest attribution: this forecast is a
                # deterministic rule over LIVE market data (the 503 gate
                # above guarantees fresh inputs), NOT a statsforecast run. The
                # previous label claimed "statsforecast:...@v2" for numbers
                # computed by a hand-rolled formula.
                model_version="heuristic:market_volatility_rule@v1",
                status=ForecastStatus.ACTIVE,
                evidence_class=EvidenceClass.LIVE,
                evidence_source="market_data_backbone",
            )
            await forecast_repo.create(db_forecast)
            await AuditLogger(forecast_repo.session).log_mutation(
                actor_label=actor_label,
                action="create_market_forecast",
                entity="forecast",
                entity_id=str(db_forecast.forecast_id),
                payload={
                    "target": db_forecast.target,
                    "symbol": clean_sym,
                    "evidence_class": db_forecast.evidence_class.value,
                },
            )
            persisted_forecast = db_forecast
            logger.info("market_forecast_persisted", forecast_id=str(forecast_id), symbol=clean_sym)
        except Exception as exc:
            # Do not degrade into a success response: a forecast that could not
            # be written has no provenance, and reporting it as a normal
            # advisory would fabricate a persisted record that does not exist
            # (this path used to return 200 with ``forecast_id: null`` while the
            # request-scoped session was left in "pending rollback" state, which
            # then aborted the connection during teardown).
            logger.warning("market_forecast_persistence_failed", error=str(exc))
            await safe_rollback(forecast_repo.session)
            raise FuturisAPIError(
                code="storage_write_failed",
                message=(
                    "Market forecast could not be persisted, so no advisory was produced. "
                    "Stratex telemetry was fetched but the storage write failed."
                ),
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                details={"entity": "forecast", "error": type(exc).__name__},
            ) from exc

    # 8. Publish only a persisted, evidence-backed forecast. Predictions are advisory and
    # must never grant Stratex or another recipient authority to place a trade.
    memora_event_id = None
    if persisted_forecast is not None:
        try:
            memora_event_id = await publish_forecast_advisory(
                persisted_forecast,
                confidence_score,
            )
        except (MemoraForecastPublishError, ValueError) as exc:
            logger.warning(
                "memora_market_event_publish_failed",
                forecast_id=str(forecast_id),
                error=str(exc)
                if isinstance(exc, MemoraForecastPublishError)
                else type(exc).__name__,
            )

    # 9. Outbound Notify to Stratex
    try:
        await ecosystem_adapter.dispatch_market_forecast_to_stratex(
            symbol=clean_sym,
            forecast_payload={
                "symbol": clean_sym,
                "volatility_probability": vol_prob,
                "regime": regime,
                "predicted_direction": predicted_dir,
                "drawdown_risk": dd_level,
                "forecast_id": str(forecast_id),
            },
        )
    except Exception as exc:
        logger.debug("stratex_outbound_dispatch_skipped", error=str(exc))

    return MarketForecastResponse(
        status="OK",
        symbol=clean_sym,
        volatility_forecast=VolatilityForecastPayload(
            probability=vol_prob,
            confidence=confidence_score,
            horizon_hours=horizon_hours,
            range_pct=[lower_pct, upper_pct],
            expected_volatility=round(volatility_metric, 4),
            drivers=drivers_list,
        ),
        drawdown_risk=DrawdownRiskPayload(
            probability=dd_prob,
            threshold_pct=0.05,
            horizon_hours=horizon_hours,
            risk_level=dd_level,
        ),
        regime_outlook=RegimeOutlookPayload(
            current=regime,
            # Not measured by this path; see the payload model.
            transition_probability=None,
            predicted_direction=predicted_dir,
            rationale=rationale,
        ),
        intelx_context_included=bool(intelx_reports),
        event_context=event_context,
        calendar_context=calendar_context,
        inference_grounded=inference_grounded,
        forecast_id=str(persisted_forecast.forecast_id if persisted_forecast else forecast_id),
        timestamp=now.isoformat(),
        memora_event_id=memora_event_id,
        confidence_status=confidence_status,
        confidence_derivation=confidence_derivation,
        # TASK-FUT-008: presentation — interval_level_pct=None because
        # range_pct is a deterministic rule bound, not a prediction interval.
        presentation=forecast_presentation(
            target=f"market:crypto:{clean_sym}:volatility_{horizon_hours}h",
            horizon=timedelta(hours=horizon_hours),
            prediction=float(volatility_metric),
            range_lower=float(lower_pct),
            range_upper=float(upper_pct),
            probability=vol_prob,
            model_version="heuristic:market_volatility_rule@v1",
            evidence_class=(
                persisted_forecast.evidence_class
                if persisted_forecast
                else EvidenceClass.LIVE
            ),
            statsforecast_available=False,
            interval_level_pct=None,
            calibration_status_override=(
                "measured" if confidence_status == "measured" else "unmeasured"
            ),
            calibration_clause_override=(
                f"Calibration has been measured: {confidence_derivation}."
                if confidence_status == "measured"
                else f"Calibration is unmeasured — {confidence_derivation}."
            ),
        ),
        evidence_class=(
            persisted_forecast.evidence_class if persisted_forecast else EvidenceClass.LIVE
        ),
        evidence_source=(
            persisted_forecast.evidence_source
            if persisted_forecast
            else "market_data_backbone"
        ),
    )


@router.post(
    "/forecast",
    response_model=MarketForecastResponse,
    summary="Generate Stratex-Compatible Market Volatility Forecast",
)
async def post_market_forecast(
    user: RequireAnalyst,
    req: MarketForecastRequest | None = Body(None),
    symbol: str | None = Query(None),
    forecast_repo: ForecastRepository = Depends(get_forecast_repo),
) -> MarketForecastResponse:
    """Serve a market forecast request from Stratex or ecosystem bots."""
    target_symbol = (req.symbol if req and req.symbol else None) or symbol or "BTCUSDT"
    return await _generate_market_prediction(
        symbol=target_symbol,
        horizon_hours=24,
        include_intelx=req.include_intelx if req else True,
        include_calendar=req.include_calendar if req else True,
        include_inference=req.include_inference if req else True,
        forecast_repo=forecast_repo,
        actor_label=user.label,
    )


@router.get(
    "/forecast",
    response_model=MarketForecastResponse,
    summary="Query Latest Market Volatility Forecast for Asset",
)
async def get_market_forecast(
    user: AllowAnonymousHeavyRead,
    symbol: str = Query("BTCUSDT"),
    forecast_repo: ForecastRepository = Depends(get_forecast_repo),
) -> MarketForecastResponse:
    """Compute a fresh calibrated prediction for the specified crypto symbol.

    This is the query-string twin of the POST route: it runs the same pipeline
    (live Stratex telemetry required, no placeholder values) and persists the
    resulting forecast.  It deliberately does *not* serve the last stored row:
    the persisted forecast body holds the numbers but not the advisory payload
    (volatility/drawdown/regime breakdown) that this response model promises, so
    re-serving a stored row would mean inventing that payload.
    """
    _ = user
    return await _generate_market_prediction(
        symbol=symbol,
        horizon_hours=24,
        include_intelx=True,
        include_calendar=True,
        include_inference=True,
        forecast_repo=forecast_repo,
        actor_label="anonymous_read",
    )


@router.get(
    "/accuracy",
    response_model=MarketAccuracyResponse,
    summary="Query Historical Accuracy Metrics for Market Forecasts",
)
async def get_market_accuracy(
    user: AllowAnonymousRead,
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> MarketAccuracyResponse:
    """Empirical accuracy of resolved market forecasts, computed from stored outcomes.

    Returns ``status="insufficient_data"`` with zero counts when no market
    forecast has been resolved yet. Nothing here is estimated or assumed: every
    number is derived from the outcome rows in this database, and the sample
    size is reported alongside so a client can see how thin the evidence is.
    """
    _ = user
    pairs = await OutcomeRepository(session).list_resolved_with_forecasts(target_prefix="market:")

    total = len(pairs)
    if total == 0:
        return MarketAccuracyResponse(
            total_evaluated=0,
            accuracy_pct=0.0,
            brier_score=0.0,
            status="insufficient_data",
            evidence_class=None,
            sample_note="no resolved market forecasts yet",
        )

    contained = 0
    brier_terms: list[float] = []
    recent_records: list[dict[str, Any]] = []
    for forecast, outcome in pairs:
        within_range = forecast.range_lower <= outcome.observed_value <= forecast.range_upper
        contained += int(within_range)
        if forecast.probability is not None:
            observed = 1.0 if outcome.event_occurred else 0.0
            brier_terms.append((forecast.probability - observed) ** 2)
        recent_records.append(
            {
                "symbol": forecast.target.split(":")[2]
                if ":" in forecast.target
                else forecast.target,
                "prediction_correct": within_range,
                "metric": "volatility_range_contained",
                "resolved_at": outcome.resolved_at.isoformat(),
            }
        )

    brier = round(sum(brier_terms) / len(brier_terms), 4) if brier_terms else 0.0
    return MarketAccuracyResponse(
        total_evaluated=total,
        accuracy_pct=round((contained / total) * 100.0, 2),
        brier_score=brier,
        status="ACTIVE",
        evidence_class=EvidenceClass.DERIVED,
        sample_note=f"{len(brier_terms)} of {total} resolved forecasts carried a probability",
        recent_records=recent_records[-20:],
    )
