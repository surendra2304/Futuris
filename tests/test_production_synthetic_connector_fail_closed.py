from datetime import UTC, datetime, timedelta

import pytest

from futuris.connectors.factory import build_scheduler_connector, build_target_aware_connector
from futuris.connectors.market_target import MarketTargetConnector
from futuris.connectors.synthetic_telemetry import (
    ProductionSyntheticTelemetryDisabledConnector,
    SyntheticTelemetryConnector,
)
from futuris.connectors.provenance import resolve_provenance
from futuris.infra.config import settings


@pytest.mark.asyncio
async def test_production_scheduler_does_not_generate_default_synthetic_data(monkeypatch):
    monkeypatch.setattr(settings, "APP_ENV", "production")
    monkeypatch.setattr(settings, "FUTURIS_TELEMETRY_SOURCE", "synthetic")
    connector = build_scheduler_connector()

    assert isinstance(connector, ProductionSyntheticTelemetryDisabledConnector)
    assert await connector.fetch(
        datetime.now(UTC) - timedelta(hours=1), datetime.now(UTC)
    ) == []
    assert connector.generate_series(
        datetime.now(UTC) - timedelta(hours=1), datetime.now(UTC)
    ) == []
    assert resolve_provenance(connector, []).synthetic is True

    target_aware = build_target_aware_connector()
    assert isinstance(target_aware, MarketTargetConnector)
    assert isinstance(target_aware.fallback, ProductionSyntheticTelemetryDisabledConnector)
    assert await target_aware.fetch_for_target(
        "service:checkout:capacity_exceedance_24h",
        datetime.now(UTC) - timedelta(days=1),
        datetime.now(UTC),
    ) == []


@pytest.mark.asyncio
async def test_nonproduction_scheduler_keeps_explicit_synthetic_demo_source(monkeypatch):
    monkeypatch.setattr(settings, "APP_ENV", "dev")
    monkeypatch.setattr(settings, "FUTURIS_TELEMETRY_SOURCE", "synthetic")
    connector = build_scheduler_connector()

    assert type(connector) is SyntheticTelemetryConnector
    rows = await connector.fetch(
        datetime.now(UTC) - timedelta(minutes=10), datetime.now(UTC)
    )
    assert rows
    assert all(row.source == "telemetry:synthetic" for row in rows)
