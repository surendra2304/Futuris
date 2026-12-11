"""Measured daily series for universe targets, from Futuris's own stored data.

TASK-FUT-012: a universe target whose spec names a ``series_provider`` is
forecast from a daily series read out of data Futuris itself persisted --
the IntelX notices it consumed through Memora and the forecasts it has
produced for the fleet. Those are measured numbers (EvidenceClass.LIVE),
not telemetry invented by a generator and not caller-supplied estimates.

Providers return a contiguous, zero-filled daily series over the most
recent *complete* UTC days (today is excluded: a partial day would read as
a demand collapse every morning). A day with no stored rows is a measured
zero, so gaps are filled, never interpolated.

Bucketing is done in Python after a plain ``select`` of the timestamp (and
payload, where a filter needs it). That is portable across Oracle and the
SQLite test engines and the tables are small (advisory notice copies and
forecast rows); if either table grows by orders of magnitude, replace the
fetch with a dialect GROUP BY behind this same interface.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from datetime import date, datetime, timedelta, timezone
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from futuris.connectors.base import Observation
from futuris.core.intelx_categories import INTELX_NEWS_CATEGORIES
from futuris.storage.models import ForecastModel, IntelXNoticeModel

UTC = timezone.utc

#: A provider reads a stored table and returns (day, value) points.
SeriesProvider = Callable[..., Awaitable[list[tuple[date, float]]]]


def bucket_daily_counts(
    timestamps: list[datetime], *, days: int, now: datetime
) -> list[tuple[date, float]]:
    """Zero-filled daily counts over the ``days`` complete UTC days ending yesterday."""
    end = now.astimezone(UTC).date() - timedelta(days=1)
    start = end - timedelta(days=days - 1)
    counts: dict[date, float] = {start + timedelta(days=i): 0.0 for i in range(days)}
    for ts in timestamps:
        if ts is None:
            continue
        # SQLite test engines hand back naive datetimes; the codebase stores
        # UTC by convention, so a naive value is read as UTC, never local.
        day = ts.astimezone(UTC).date() if ts.tzinfo is not None else ts.date()
        if day in counts:
            counts[day] += 1.0
    return sorted(counts.items())


def bucket_observed_daily_counts(
    timestamps: list[datetime],
    *,
    days: int,
    now: datetime,
    observed_since: list[datetime] | None = None,
) -> list[tuple[date, float]]:
    """Zero-fill only complete days after collection first became observable.

    A stored timestamp proves intake happened on its calendar day, but not
    that collection was already running on earlier dates. Excluding the first
    observed day avoids feeding pre-intake zeros to the forecasting model.
    ``observed_since`` can be broader than ``timestamps`` for filtered series:
    a missing category is a measured zero after global intake begins.
    """
    observations = [
        ts for ts in (observed_since if observed_since is not None else timestamps) if ts
    ]
    if not observations:
        return []

    def utc_day(ts: datetime) -> date:
        return ts.astimezone(UTC).date() if ts.tzinfo is not None else ts.date()

    first_complete_day = min(utc_day(ts) for ts in observations) + timedelta(days=1)
    last_complete_day = now.astimezone(UTC).date() - timedelta(days=1)
    if first_complete_day > last_complete_day:
        return []

    observed_days = (last_complete_day - first_complete_day).days + 1
    return bucket_daily_counts(timestamps, days=min(days, observed_days), now=now)


def notice_domain(payload: Any) -> str | None:
    """Domain of an IntelX notice payload, mirroring the feed consumer's rule.

    TASK-INT-014 envelopes carry the domain at ``relevance.domain``; the
    top-level ``domain`` key is accepted for older stored shapes.
    """
    if not isinstance(payload, dict):
        return None
    relevance = payload.get("relevance")
    if isinstance(relevance, dict) and relevance.get("domain"):
        return str(relevance["domain"])
    if payload.get("domain"):
        return str(payload["domain"])
    return None


def notice_topics(payload: Any) -> list[str]:
    """Topic tags of an IntelX notice payload (empty when untagged)."""
    if not isinstance(payload, dict):
        return []
    topics = payload.get("topics")
    if isinstance(topics, list):
        return [str(t) for t in topics if t]
    return []


def notice_category(payload: Any) -> str | None:
    """News category assigned by IntelX, distinct from the event type/domain."""
    if not isinstance(payload, dict):
        return None
    relevance = payload.get("relevance")
    if isinstance(relevance, dict) and relevance.get("category"):
        return str(relevance["category"])
    if payload.get("category"):
        return str(payload["category"])
    return None


async def intelx_notice_series(
    session: AsyncSession,
    *,
    days: int,
    now: datetime,
    domain: str | None = None,
    category: str | None = None,
    require_topics: bool = False,
) -> list[tuple[date, float]]:
    """Daily counts of stored IntelX notices, optionally filtered by domain/category.

    ``require_topics`` counts only topic-tagged notices -- the trend
    feedstock VyralX's loop consumes; an untagged notice is a finding, but
    it is not a trend signal.
    """
    rows = (
        await session.execute(
            select(IntelXNoticeModel.received_at, IntelXNoticeModel.payload)
        )
    ).all()
    stamps: list[datetime] = []
    for received_at, payload in rows:
        if domain is not None and notice_domain(payload) != domain:
            continue
        if category is not None and notice_category(payload) != category:
            continue
        if require_topics and not notice_topics(payload):
            continue
        stamps.append(received_at)
    all_stamps = [received_at for received_at, _ in rows if received_at is not None]
    return bucket_observed_daily_counts(
        stamps, days=days, now=now, observed_since=all_stamps
    )


async def intelx_topic_notice_observations(
    session: AsyncSession,
    *,
    start: datetime,
    end: datetime,
    target: str,
) -> list[Observation]:
    """Return one measured unit observation per durable, topic-tagged IntelX event."""
    rows = (
        await session.execute(
            select(
                IntelXNoticeModel.event_id,
                IntelXNoticeModel.received_at,
                IntelXNoticeModel.payload,
            )
            .where(IntelXNoticeModel.received_at > start)
            .where(IntelXNoticeModel.received_at <= end)
            .order_by(IntelXNoticeModel.received_at)
        )
    ).all()
    observations: list[Observation] = []
    for event_id, received_at, payload in rows:
        if not notice_topics(payload):
            continue
        observed_at = received_at
        if observed_at.tzinfo is None:
            observed_at = observed_at.replace(tzinfo=UTC)
        else:
            observed_at = observed_at.astimezone(UTC)
        observations.append(
            Observation(
                observed_at=observed_at,
                source="stored_series:intelx_topic_notices",
                series_id=target,
                value=1.0,
                unit="events/day",
                tags={"event_id": str(event_id)},
            )
        )
    return observations


async def intelx_category_notice_series(
    session: AsyncSession,
    *,
    category: str,
    days: int,
    now: datetime,
) -> list[tuple[date, float]]:
    """Forecast category volume only over Futuris's observed collection window.

    Zero-fill is meaningful only after IntelX intake has begun. Starting a
    category series before the first durable notice would turn uncollected
    history into false zero-volume observations and make a one-day deployment
    look like a 28-day training set.
    """
    rows = (
        await session.execute(
            select(IntelXNoticeModel.received_at, IntelXNoticeModel.payload)
        )
    ).all()
    all_stamps = [ts for ts, _ in rows if ts is not None]
    category_stamps = [
        ts
        for ts, payload in rows
        if ts is not None and notice_category(payload) == category
    ]
    return bucket_observed_daily_counts(
        category_stamps, days=days, now=now, observed_since=all_stamps
    )


async def forecast_request_series(
    session: AsyncSession, *, days: int, now: datetime
) -> list[tuple[date, float]]:
    """Daily counts of forecasts Futuris has produced (fleet demand)."""
    rows = (await session.execute(select(ForecastModel.created_at))).all()
    timestamps = [row[0] for row in rows if row[0] is not None]
    return bucket_observed_daily_counts(timestamps, days=days, now=now)


async def _intelx_notices(
    session: AsyncSession, *, days: int, now: datetime
) -> list[tuple[date, float]]:
    return await intelx_notice_series(session, days=days, now=now)


async def _intelx_topic_notices(
    session: AsyncSession, *, days: int, now: datetime
) -> list[tuple[date, float]]:
    return await intelx_notice_series(session, days=days, now=now, require_topics=True)


def _intelx_category_provider(category: str) -> SeriesProvider:
    async def provider(session: AsyncSession, *, days: int, now: datetime):
        return await intelx_category_notice_series(
            session,
            days=days,
            now=now,
            category=category,
        )

    return provider


#: Provider registry, keyed by the name a DomainTargetSpec carries.
SERIES_PROVIDERS: dict[str, SeriesProvider] = {
    "intelx_notices": _intelx_notices,
    "intelx_topic_notices": _intelx_topic_notices,
    "forecast_requests": forecast_request_series,
    **{
        f"intelx_category_{category}": _intelx_category_provider(category)
        for category in INTELX_NEWS_CATEGORIES
    },
}


def get_series_provider(name: str) -> SeriesProvider:
    """Resolve a provider by name; ``KeyError`` names the unknown provider."""
    return SERIES_PROVIDERS[name]
