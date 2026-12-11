"""Connector factory: the telemetry source the unattended scheduler reads from.

The source is a configuration decision (``FUTURIS_TELEMETRY_SOURCE``):
NEXUS or VyralX when explicitly configured. The synthetic generator remains
available for nonproduction demo work; production receives an empty
synthetic connector until a real general telemetry source is configured.
``MarketTargetConnector`` independently routes supported market and FRED
targets to their measured providers.
"""

from __future__ import annotations

from futuris.connectors.base import BaseConnector
from futuris.infra.config import settings
from futuris.upgrade.safe_config import is_production_environment


def build_scheduler_connector() -> BaseConnector:
    """Build the connector for the unattended scheduler from configuration."""
    if settings.FUTURIS_TELEMETRY_SOURCE == "nexus":
        from futuris.connectors.nexus import NexusConnector

        return NexusConnector(base_url=settings.NEXUS_URL, api_key=settings.NEXUS_API_KEY)
    if settings.FUTURIS_TELEMETRY_SOURCE == "vyralx":
        from futuris.connectors.vyralx import VyralXConnector

        return VyralXConnector(base_url=settings.VYRALX_URL, api_key=settings.VYRALX_API_KEY)
    from futuris.connectors.synthetic_telemetry import (
        ProductionSyntheticTelemetryDisabledConnector,
        SyntheticTelemetryConnector,
    )

    if is_production_environment(settings.APP_ENV):
        return ProductionSyntheticTelemetryDisabledConnector(seed=42)

    return SyntheticTelemetryConnector(seed=42)


def build_target_aware_connector() -> BaseConnector:
    """Build the configured connector with real market-target routing."""
    from futuris.connectors.market_target import MarketTargetConnector

    return MarketTargetConnector(build_scheduler_connector())
