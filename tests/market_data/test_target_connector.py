"""Target-aware market observations preserve metric meaning and provenance."""

import math
from datetime import UTC, datetime, timedelta

import pytest

from futuris.connectors.base import BaseConnector, Observation
from futuris.connectors.market_target import (
    MarketTargetConnector,
    _fetch_fred_series,
    _market_target,
)
from futuris.connectors.provenance import resolve_provenance
from futuris.core.enums import EvidenceClass
from futuris.core.pipeline import IngestionInput, IngestionStage
from futuris.features.normalize import Normalizer
from futuris.market_data.models import MarketDataResult, OHLCVBar

START = datetime(2026, 1, 1, tzinfo=UTC)
END = START + timedelta(days=8)


class _Fallback(BaseConnector):
    def __init__(self):
        self.calls = []

    async def fetch(self, start, end):
        self.calls.append((start, end))
        return [Observation(
            observed_at=start, source="telemetry:synthetic", series_id="fallback",
            value=1.0, unit="count",
        )]


class _Backbone:
    def __init__(self, status="ok", count=8):
        self.status = status
        self.count = count
        self.calls = []

    async def get_ohlcv(self, symbol, start, end, interval="1d"):
        self.calls.append((symbol, start, end, interval))
        bars = []
        for index in range(self.count):
            at = START + timedelta(days=index)
            price = 100.0 * (1.01 ** index)
            bars.append(OHLCVBar(
                symbol=symbol, provider_symbol="BTC-USD", timestamp=at,
                open=price, high=price, low=price, close=price, volume=1,
                provider="yahoo_chart", source="market_data:yahoo_chart:BTC-USD",
            ))
        return MarketDataResult(
            status=self.status, symbol=symbol, interval=interval,
            provider="yahoo_chart" if self.status == "ok" else None,
            source="market_data:yahoo_chart:BTC-USD" if self.status == "ok" else None,
            bars=bars if self.status == "ok" else [], fetched_at=END,
        )


@pytest.mark.parametrize(("target", "route"), [
    ("trading:BTCUSDT:price_variance_24h", ("BTCUSDT", "variance")),
    ("market:crypto:ETHUSDT:volatility_24h", ("ETHUSDT", "volatility")),
    ("macro:SPY:return_exceedance_24h", ("SPY", "return")),
    ("macro:UNRATE:unemployment_drift_90d", None),
])
def test_market_target_routing_is_explicit(target, route):
    assert _market_target(target) == route


async def test_fred_series_parses_real_observations_and_skips_missing_values(monkeypatch):
    class _Response:
        text = "observation_date,DGS10\n2026-01-01,4.25\n2026-01-02,.\n2026-01-05,4.30\n"

        def raise_for_status(self):
            return None

    class _Client:
        def __init__(self, **kwargs):
            self.kwargs = kwargs

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def get(self, url, *, params):
            assert url.endswith("/fredgraph.csv")
            assert params["id"] == "DGS10"
            return _Response()

    monkeypatch.setattr("futuris.connectors.market_target.httpx.AsyncClient", _Client)
    observations = await _fetch_fred_series(
        "macro:DGS10:yield_shift_30d", "DGS10", "percent", start=START, end=END
    )
    assert [observation.value for observation in observations] == [4.25, 4.30]
    assert all(observation.source == "fred:DGS10" for observation in observations)
    assert all(observation.unit == "percent" for observation in observations)


async def test_fred_targets_use_fred_observations_with_live_provenance(monkeypatch):
    fallback = _Fallback()

    async def _observations(target, series_id, unit, *, start, end):
        return [
            Observation(
                observed_at=start + timedelta(days=offset),
                source=f"fred:{series_id}",
                series_id=target,
                value=4.0 + offset / 100,
                unit=unit,
            )
            for offset in range(4)
        ]

    monkeypatch.setattr(
        "futuris.connectors.market_target._fetch_fred_series", _observations
    )
    connector = MarketTargetConnector(fallback)
    observations = await connector.fetch_for_target(
        "macro:DGS10:yield_shift_30d", START, END
    )
    assert not fallback.calls
    assert len(observations) == 4
    assert resolve_provenance(connector, observations).evidence_class is EvidenceClass.LIVE


@pytest.mark.parametrize(("target", "expected"), [
    ("trading:BTCUSDT:price_variance_24h", "variance"),
    ("market:crypto:BTCUSDT:volatility_24h", "volatility"),
    ("macro:SPY:return_exceedance_24h", "return"),
])
async def test_market_target_uses_real_bars_and_derives_requested_metric(target, expected):
    fallback, backbone = _Fallback(), _Backbone()
    connector = MarketTargetConnector(fallback, backbone=backbone)
    observations = await connector.fetch_for_target(target, START, END)

    assert not fallback.calls
    assert backbone.calls[0][0] in target
    assert len(observations) == 7
    assert all(item.series_id == target for item in observations)
    assert all(item.source.startswith("market_data:yahoo_chart:") for item in observations)
    assert resolve_provenance(connector, observations).evidence_class is EvidenceClass.LIVE
    first_return = math.log(1.01) * 100.0
    if expected == "variance":
        assert observations[0].value == pytest.approx(first_return**2)
        assert observations[0].unit == "percent_squared"
    elif expected == "volatility":
        assert observations[0].value == pytest.approx(abs(first_return))
        assert observations[0].unit == "percent"
    else:
        assert observations[0].value == pytest.approx(first_return)
        assert observations[0].unit == "percent"


async def test_unavailable_or_too_short_market_data_fails_closed():
    fallback = _Fallback()
    connector = MarketTargetConnector(fallback, backbone=_Backbone(status="unavailable"))
    observations = await connector.fetch_for_target(
        "trading:BTCUSDT:price_variance_24h", START, END
    )
    assert observations == []
    assert not fallback.calls

    fallback = _Fallback()
    connector = MarketTargetConnector(fallback, backbone=_Backbone(count=3))
    observations = await connector.fetch_for_target("trading:BTCUSDT:price_variance_24h", START, END)
    assert observations == []
    assert not fallback.calls


async def test_unavailable_fred_target_fails_closed(monkeypatch):
    fallback = _Fallback()

    async def _no_live_data(*args, **kwargs):
        return []

    monkeypatch.setattr(
        "futuris.connectors.market_target._fetch_fred_series", _no_live_data
    )
    connector = MarketTargetConnector(fallback)
    observations = await connector.fetch_for_target(
        "macro:DGS10:yield_shift_30d", START, END
    )
    assert observations == []
    assert not fallback.calls


async def test_non_market_targets_delegate_and_ingestion_passes_target():
    fallback = _Fallback()
    stage = IngestionStage(connector=MarketTargetConnector(fallback, backbone=_Backbone()))
    result = await stage.execute(IngestionInput(
        target="service:checkout:capacity_exceedance_24h", start_time=START, end_time=END
    ))
    assert result[0].series_id == "fallback"
    assert len(fallback.calls) == 1


async def test_daily_market_observations_keep_native_grid_without_fabricated_zeros():
    connector = MarketTargetConnector(_Fallback(), backbone=_Backbone())
    observations = await connector.fetch_for_target(
        "trading:BTCUSDT:price_variance_24h", START, END
    )
    signal_set = Normalizer().normalize(observations)
    assert signal_set.grid_step_minutes == 1440
    assert len(signal_set.values) == len(observations)
    assert all(value > 0 for value in signal_set.values)
    assert signal_set.quality_report.coverage_percentage == 100.0


def test_daily_signed_market_returns_preserve_losses_and_business_sessions():
    session_dates = [
        datetime(2026, 1, 2, tzinfo=UTC),  # Friday
        datetime(2026, 1, 5, tzinfo=UTC),  # Monday
        datetime(2026, 1, 6, tzinfo=UTC),  # Tuesday
    ]
    observations = [
        Observation(
            observed_at=at,
            source="market_data:yahoo_chart:SPY",
            series_id="macro:SPY:return_exceedance_24h",
            value=value,
            unit="percent",
            tags={"interval": "1d", "market_calendar": "business"},
        )
        for at, value in zip(session_dates, [-1.25, 0.5, -0.2], strict=True)
    ]

    signal_set = Normalizer().normalize(observations)
    assert signal_set.grid_step_minutes == 1440
    assert signal_set.values == [-1.25, 0.5, -0.2]
    assert signal_set.quality_report.coverage_percentage == 100.0


def test_daily_continuous_market_gap_stays_missing_and_is_reported():
    observations = [
        Observation(
            observed_at=START + timedelta(days=offset),
            source="market_data:yahoo_chart:BTC-USD",
            series_id="trading:BTCUSDT:price_variance_24h",
            value=1.0,
            unit="percent_squared",
            tags={"interval": "1d", "market_calendar": "continuous"},
        )
        for offset in (0, 1, 3)
    ]

    signal_set = Normalizer().normalize(observations)
    assert signal_set.grid_step_minutes == 1440
    assert signal_set.values == [1.0, 1.0, 1.0]
    assert signal_set.quality_report.long_gaps_count == 1
    assert signal_set.quality_report.coverage_percentage == 75.0
