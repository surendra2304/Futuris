"""FRIDAY Universe domain registry defining targets, units, thresholds, and mitigations."""

from dataclasses import dataclass
from futuris.core.intelx_categories import INTELX_NEWS_CATEGORIES

try:
    from enum import StrEnum
except ImportError:  # Python < 3.11: behaviour-identical fallback
    from enum import Enum as _StrEnumBase

    class StrEnum(str, _StrEnumBase):
        """Stand-in for enum.StrEnum (3.11+) on older interpreters."""

        __str__ = str.__str__
        __format__ = str.__format__

        @staticmethod
        def _generate_next_value_(name, start, count, last_values):
            return name.lower()


class UniverseDomain(StrEnum):
    FRIDAY = "friday"
    SENTINEL = "sentinel"
    CORTEX = "cortex"
    FORGE = "forge"
    MEMORA = "memora"
    INFERENCE = "inference"
    INTELX = "intelx"
    STRATEX = "stratex"
    INFRA = "infra"
    VYRALX = "vyralx"


class RiskLevel(StrEnum):
    NOMINAL = "NOMINAL"
    ELEVATED = "ELEVATED"
    HIGH = "HIGH"
    CRITICAL = "CRITICAL"


@dataclass(frozen=True)
class DomainTargetSpec:
    target: str
    name: str
    domain: UniverseDomain
    unit: str
    description: str
    high_risk_threshold: float
    critical_risk_threshold: float
    is_lower_better: bool = True  # True if higher values indicate higher risk
    default_model: str = "ensemble:universe_calibrated@v1"
    mitigation_action: str = ""
    interpretation_template: str = ""
    # True only for targets the local demand-forecasting pipeline actually
    # measures (a capacity/throughput series in rpm). Every other target has no
    # configured telemetry source in this deployment, so the honest answer for
    # it -- without caller-supplied context -- is "insufficient data", never a
    # demand number relabelled as a failure rate or a health index.
    pipeline_target: bool = False
    # Name of a measured-series provider in
    # ``futuris.core.series_providers.SERIES_PROVIDERS``, or None. A target
    # with a provider is forecast from a daily series read out of Futuris's
    # own stored data (TASK-FUT-012) -- measured numbers, labelled LIVE --
    # instead of refusing. A provider that cannot produce enough points
    # still lands in "insufficient data" with the reason recorded.
    series_provider: str | None = None


# Full registry of supported targets across all 9 FRIDAY Universe pillars
UNIVERSE_TARGETS: dict[str, DomainTargetSpec] = {
    # 1. FRIDAY Core
    "friday:orchestration:system_health_24h": DomainTargetSpec(
        target="friday:orchestration:system_health_24h",
        name="Global System Health Index",
        domain=UniverseDomain.FRIDAY,
        unit="idx",
        description="Composite health and availability score across all FRIDAY microservices "
            "(0-100).",
        high_risk_threshold=70.0,
        critical_risk_threshold=50.0,
        is_lower_better=False,
        mitigation_action="Notify root supervisor and initialize automated node rebalancing.",
        interpretation_template="Global ecosystem health projected at {prediction:.1f} idx over "
            "next 24h.",
    ),
    "friday:eventbus:message_backlog_24h": DomainTargetSpec(
        target="friday:eventbus:message_backlog_24h",
        name="Event Bus Congestion Risk",
        domain=UniverseDomain.FRIDAY,
        unit="%",
        description="Probability of cross-agent event bus or webhook queues exceeding buffer "
            "capacity.",
        high_risk_threshold=0.40,
        critical_risk_threshold=0.70,
        mitigation_action="Throttle non-critical telemetry emissions and scale worker concurrency.",
        interpretation_template="{probability:.1f}% risk of inter-agent queue backlog breach.",
    ),
    # 2. Sentinel (Security & Governance)
    "sentinel:security:threat_anomaly_risk_24h": DomainTargetSpec(
        target="sentinel:security:threat_anomaly_risk_24h",
        name="Threat & Intrusion Anomaly Risk",
        domain=UniverseDomain.SENTINEL,
        unit="%",
        description="Calibrated likelihood of unauthorized access attempts or suspicious "
            "behavioral anomalies.",
        high_risk_threshold=0.30,
        critical_risk_threshold=0.60,
        mitigation_action="Enable strict Zero-Trust MFA validation and increase audit log "
            "sampling to 100%.",
        interpretation_template="{probability:.1f}% probability of elevated security anomaly "
            "activity.",
    ),
    "sentinel:ratelimit:api_saturation_risk_24h": DomainTargetSpec(
        target="sentinel:ratelimit:api_saturation_risk_24h",
        name="API Rate-Limit Saturation Risk",
        domain=UniverseDomain.SENTINEL,
        unit="%",
        description="Likelihood of public or gateway endpoints experiencing HTTP 429 quota "
            "exhaustion.",
        high_risk_threshold=0.35,
        critical_risk_threshold=0.65,
        mitigation_action="Enforce dynamic rate-limiting tiers and prioritize internal agent RPCs.",
        interpretation_template="{probability:.1f}% probability of hitting external or public API "
            "rate limits.",
    ),
    # 3. Cortex (Cognitive Reasoning & Subagents)
    "cortex:execution:sla_breach_probability_24h": DomainTargetSpec(
        target="cortex:execution:sla_breach_probability_24h",
        name="Cognitive Task SLA Breach Risk",
        domain=UniverseDomain.CORTEX,
        unit="%",
        description="Probability that complex multi-step reasoning goals breach execution timeout "
            "budgets.",
        high_risk_threshold=0.25,
        critical_risk_threshold=0.50,
        mitigation_action="Decompose complex subgoals and assign speculative parallel reasoning "
            "paths.",
        interpretation_template="{probability:.1f}% probability of cognitive task deadline "
            "overrun.",
    ),
    "cortex:subagent:concurrency_thrashing_risk_24h": DomainTargetSpec(
        target="cortex:subagent:concurrency_thrashing_risk_24h",
        name="Subagent Concurrency Thrashing Risk",
        domain=UniverseDomain.CORTEX,
        unit="%",
        description="Probability of circular subagent dependencies or context window saturation.",
        high_risk_threshold=0.30,
        critical_risk_threshold=0.55,
        mitigation_action="Prune conversation context and enforce maximum subagent recursion "
            "depth.",
        interpretation_template="{probability:.1f}% risk of subagent deadlock or context "
            "thrashing.",
    ),
    # 4. Forge (CI/CD, Build & Deployment)
    "forge:ci_cd:pipeline_failure_risk_24h": DomainTargetSpec(
        target="forge:ci_cd:pipeline_failure_risk_24h",
        name="CI/CD Build Pipeline Failure Risk",
        domain=UniverseDomain.FORGE,
        unit="%",
        description="Predictive failure rate on pending pull requests and automated integration "
            "test runs.",
        high_risk_threshold=0.20,
        critical_risk_threshold=0.45,
        mitigation_action="Trigger isolated pre-flight dry runs and run dependency audit sweep.",
        interpretation_template="{probability:.1f}% chance of test suite or Docker build failure.",
    ),
    "forge:deployment:regression_risk_24h": DomainTargetSpec(
        target="forge:deployment:regression_risk_24h",
        name="Production Release Rollback Risk",
        domain=UniverseDomain.FORGE,
        unit="%",
        description="Probability of runtime exceptions requiring automated canary rollback "
            "post-deployment.",
        high_risk_threshold=0.15,
        critical_risk_threshold=0.35,
        mitigation_action="Enforce canary release with 10% traffic routing and synthetic sanity "
            "checks.",
        interpretation_template="{probability:.1f}% probability of post-deployment regression.",
    ),
    # 5. Memora (Memory & Knowledge Systems)
    "memora:storage:capacity_exhaustion_days": DomainTargetSpec(
        target="memora:storage:capacity_exhaustion_days",
        name="Memory Storage Exhaustion Horizon",
        domain=UniverseDomain.MEMORA,
        unit="days",
        description="Estimated remaining days until persistent vector/relational storage hits 90% "
            "capacity.",
        high_risk_threshold=14.0,
        critical_risk_threshold=5.0,
        is_lower_better=False,
        mitigation_action="Trigger vector index vacuuming, archive cold episodic memory, and "
            "expand disk volume.",
        interpretation_template="Estimated {prediction:.1f} days of memory storage capacity "
            "remaining.",
    ),
    "memora:vector_index:retrieval_latency_spike_24h": DomainTargetSpec(
        target="memora:vector_index:retrieval_latency_spike_24h",
        name="Vector Retrieval Latency Spike Risk",
        domain=UniverseDomain.MEMORA,
        unit="%",
        description="Probability of similarity search queries breaching 200ms latency threshold.",
        high_risk_threshold=0.30,
        critical_risk_threshold=0.60,
        mitigation_action="Rebuild HNSW / IVF vector indexes and warm query cache.",
        interpretation_template="{probability:.1f}% probability of vector similarity search "
            "latency degradation.",
    ),
    # 6. Inference Gateway (LLM Compute & GPU Resources)
    "inference:gpu:vram_oom_probability_24h": DomainTargetSpec(
        target="inference:gpu:vram_oom_probability_24h",
        name="GPU VRAM Out-of-Memory Risk",
        domain=UniverseDomain.INFERENCE,
        unit="%",
        description="Probability of GPU VRAM exhaustion during concurrent multi-token generation.",
        high_risk_threshold=0.20,
        critical_risk_threshold=0.45,
        mitigation_action="Reduce max KV-cache allocation, enable PagedAttention, and fallback to "
            "quantized models.",
        interpretation_template="{probability:.1f}% likelihood of GPU out-of-memory under peak "
            "reasoning loads.",
    ),
    "inference:queue:token_starvation_risk_24h": DomainTargetSpec(
        target="inference:queue:token_starvation_risk_24h",
        name="Compute Queue Starvation Risk",
        domain=UniverseDomain.INFERENCE,
        unit="%",
        description="Probability of inference requests queueing longer than 5 seconds for "
            "available worker slots.",
        high_risk_threshold=0.30,
        critical_risk_threshold=0.60,
        mitigation_action="Spin up auxiliary inference replicas and enable request batching.",
        interpretation_template="{probability:.1f}% chance of token generation queue starvation.",
    ),
    # 7. IntelX (Autonomous Deep Intelligence)
    "intelx:research:topic_velocity_surge_24h": DomainTargetSpec(
        target="intelx:research:topic_velocity_surge_24h",
        name="Breaking Topic Emergence Velocity",
        domain=UniverseDomain.INTELX,
        unit="idx",
        description="Surge velocity index of novel exogenous market or technical research topics.",
        high_risk_threshold=1.8,
        critical_risk_threshold=2.5,
        mitigation_action="Allocate background scraping threads and trigger rapid synthesis "
            "pipelines.",
        interpretation_template="Research topic emergence velocity projected at {prediction:.2f} "
            "idx.",
    ),
    "intelx:source:rate_limit_depletion_24h": DomainTargetSpec(
        target="intelx:source:rate_limit_depletion_24h",
        name="Research Source API Depletion Risk",
        domain=UniverseDomain.INTELX,
        unit="%",
        description="Risk of depleting daily rate limits on financial news, SEC EDGAR, or web "
            "search APIs.",
        high_risk_threshold=0.35,
        critical_risk_threshold=0.65,
        mitigation_action="Switch to cached research extracts and throttle non-priority web "
            "scrapers.",
        interpretation_template="{probability:.1f}% risk of exhausting external research API "
            "quotas.",
    ),
    # 8. Stratex (Algorithmic Trading Execution)
    "market:crypto:BTCUSDT:volatility_24h": DomainTargetSpec(
        target="market:crypto:BTCUSDT:volatility_24h",
        name="BTC/USDT 24h Volatility Index",
        domain=UniverseDomain.STRATEX,
        unit="%",
        description="Calibrated expected price volatility percentage for BTC/USDT over next 24 "
            "hours.",
        high_risk_threshold=3.5,
        critical_risk_threshold=6.0,
        mitigation_action="Widen stop-loss thresholds by 1.5x and reduce futures leverage to 3x.",
        interpretation_template="Expected BTC volatility {prediction:.1f}% with "
            "{probability:.1f}% chance of volatility spike.",
    ),
    "market:crypto:ETHUSDT:volatility_24h": DomainTargetSpec(
        target="market:crypto:ETHUSDT:volatility_24h",
        name="ETH/USDT 24h Volatility Index",
        domain=UniverseDomain.STRATEX,
        unit="%",
        description="Calibrated expected price volatility percentage for ETH/USDT over next 24 "
            "hours.",
        high_risk_threshold=4.5,
        critical_risk_threshold=7.5,
        mitigation_action="Reduce altcoin exposure and rebalance portfolio toward spot collateral.",
        interpretation_template="Expected ETH volatility {prediction:.1f}% with "
            "{probability:.1f}% chance of volatility spike.",
    ),
    "market:crypto:portfolio:drawdown_risk_24h": DomainTargetSpec(
        target="market:crypto:portfolio:drawdown_risk_24h",
        name="Portfolio Maximum Drawdown Risk",
        domain=UniverseDomain.STRATEX,
        unit="%",
        description="Probability that aggregate Stratex trading portfolio experiences >5% "
            "drawdown over 24h.",
        high_risk_threshold=0.20,
        critical_risk_threshold=0.40,
        mitigation_action="Activate hedge positions on BTC/USDT perpetual contracts and pause "
            "automated entries.",
        interpretation_template="{probability:.1f}% probability of trading portfolio drawdown "
            "exceeding 5%.",
    ),
    # 8a. Free, public FRED macroeconomic series. These targets forecast the
    # observed level of each series; the target names describe the decision
    # horizon and context, while units remain native to FRED.
    "macro:DGS10:yield_shift_30d": DomainTargetSpec(
        target="macro:DGS10:yield_shift_30d",
        name="10-Year Treasury Yield",
        domain=UniverseDomain.STRATEX,
        unit="percent",
        description=(
            "Forecast of the observed 10-year Treasury constant-maturity yield level over 30 days."
        ),
        high_risk_threshold=5.0,
        critical_risk_threshold=6.0,
        is_lower_better=False,
        interpretation_template=(
            "10-year Treasury yield projected at {prediction:.2f}% over 30 days."
        ),
    ),
    "macro:T10Y2Y:curve_inversion_30d": DomainTargetSpec(
        target="macro:T10Y2Y:curve_inversion_30d",
        name="10-Year / 2-Year Treasury Spread",
        domain=UniverseDomain.STRATEX,
        unit="percentage_points",
        description=(
            "Forecast of the observed 10-year minus 2-year Treasury spread over 30 days; "
            "negative values indicate inversion."
        ),
        high_risk_threshold=0.0,
        critical_risk_threshold=-1.0,
        is_lower_better=False,
        interpretation_template=(
            "10Y–2Y Treasury spread projected at {prediction:.2f} percentage points over 30 days."
        ),
    ),
    "macro:UNRATE:unemployment_drift_90d": DomainTargetSpec(
        target="macro:UNRATE:unemployment_drift_90d",
        name="US Unemployment Rate",
        domain=UniverseDomain.STRATEX,
        unit="percent",
        description="Forecast of the observed monthly US unemployment rate level over 90 days.",
        high_risk_threshold=6.0,
        critical_risk_threshold=8.0,
        is_lower_better=False,
        interpretation_template="US unemployment rate projected at {prediction:.1f}% over 90 days.",
    ),
    # 9. Operational Infrastructure
    "service:checkout:capacity_exceedance_24h": DomainTargetSpec(
        target="service:checkout:capacity_exceedance_24h",
        name="Checkout Service Capacity Exceedance",
        domain=UniverseDomain.INFRA,
        unit="rpm",
        description="Projected peak transaction throughput in requests per minute against 4000 "
            "rpm envelope.",
        high_risk_threshold=3600.0,
        critical_risk_threshold=4000.0,
        mitigation_action="Trigger horizontal pod autoscaling and activate edge checkout caching.",
        interpretation_template="Projected demand at {prediction:.0f} rpm ({probability:.1f}% "
            "risk of capacity exceedance).",
        pipeline_target=True,
    ),
    # 10. VyralX (Autonomous Video Production) and measured-volume targets.
    # These forecasts use daily series stored by Futuris rather than refusing
    # when there is no separate telemetry connector.
    "vyralx:trends:topic_volume_24h": DomainTargetSpec(
        target="vyralx:trends:topic_volume_24h",
        name="VyralX Topic-Trend Feedstock Volume",
        domain=UniverseDomain.VYRALX,
        unit="events/day",
        description="Daily volume of topic-tagged IntelX findings -- the trend "
            "feedstock VyralX's production loop consumes when it picks topics.",
        high_risk_threshold=25.0,
        critical_risk_threshold=50.0,
        mitigation_action="Review which topics drive the surge before VyralX "
            "commits production capacity to them.",
        interpretation_template="Topic-tagged trend feedstock projected at "
            "{prediction:.0f} events/day.",
        series_provider="intelx_topic_notices",
    ),
    "intelx:research:finding_volume_24h": DomainTargetSpec(
        target="intelx:research:finding_volume_24h",
        name="IntelX Finding Volume",
        domain=UniverseDomain.INTELX,
        unit="events/day",
        description="Daily volume of IntelX findings persisted by Futuris from "
            "the Memora event feed (all domains).",
        high_risk_threshold=40.0,
        critical_risk_threshold=80.0,
        mitigation_action="Triage the finding surge and prioritise synthesis "
            "of the highest-relevance domains.",
        interpretation_template="IntelX finding volume projected at "
            "{prediction:.0f} events/day.",
        series_provider="intelx_notices",
    ),
    **{
        f"intelx:signals:{category}_volume_24h": DomainTargetSpec(
            target=f"intelx:signals:{category}_volume_24h",
            name=f"{category.replace('_', ' ').title()} News Signal Volume",
            domain=UniverseDomain.INTELX,
            unit="events/day",
            description=(
                f"Forecasted daily volume of sourced IntelX notices in the "
                f"{category.replace('_', ' ')} category. This measures signal "
                "activity, not the probability or severity of an outcome."
            ),
            high_risk_threshold=25.0,
            critical_risk_threshold=50.0,
            mitigation_action=(
                "Review the cited source-backed notices and allocate research "
                "attention to this category."
            ),
            interpretation_template=(
                f"IntelX {category.replace('_', ' ')} signals projected at "
                "{prediction:.0f} events/day."
            ),
            series_provider=f"intelx_category_{category}",
        )
        for category in INTELX_NEWS_CATEGORIES
    },
    "friday:fleet:forecast_demand_24h": DomainTargetSpec(
        target="friday:fleet:forecast_demand_24h",
        name="Fleet Forecast Demand Volume",
        domain=UniverseDomain.FRIDAY,
        unit="forecasts/day",
        description="Daily count of forecasts Futuris has produced for the "
            "fleet -- the Universe's own demand for prediction.",
        high_risk_threshold=200.0,
        critical_risk_threshold=400.0,
        mitigation_action="Review refresh pacing and per-target budgets if "
            "demand outgrows the fleet's compute envelope.",
        interpretation_template="Fleet forecast demand projected at "
            "{prediction:.0f} forecasts/day.",
        series_provider="forecast_requests",
    ),
}


def register_target(spec: DomainTargetSpec, *, replace: bool = False) -> DomainTargetSpec:
    """Register a target at runtime (TASK-FUT-012: the registry is open).

    The static registry above stays the reviewed baseline; this is the
    supported way for a deployment (or a test) to add a target without
    editing this module. Refusing a duplicate unless ``replace=True`` keeps
    an accidental re-registration from silently swapping the spec a target's
    history was forecast against.
    """
    if spec.target in UNIVERSE_TARGETS and not replace:
        raise ValueError(
            f"universe target already registered: {spec.target!r} "
            "(pass replace=True to override)"
        )
    UNIVERSE_TARGETS[spec.target] = spec
    return spec


def get_target_spec(target: str, *, strict: bool = False) -> DomainTargetSpec:
    """Retrieve the spec for a target.

    With ``strict=True`` only registered targets resolve; anything else raises
    ``KeyError``. The universe prediction surface is strict: a typo'd target
    must be a 422, not a fabricated spec that gets a demand-model number
    relabelled under the typo's name. The prefix-deduction fallback below
    remains available (``strict=False``) for internal callers that only need a
    display shape.
    """
    if target in UNIVERSE_TARGETS:
        return UNIVERSE_TARGETS[target]
    if strict:
        raise KeyError(target)

    # Dynamically deduce domain from prefix
    lower = target.lower()
    domain = UniverseDomain.INFRA
    unit = "idx"
    if lower.startswith("sentinel"):
        domain = UniverseDomain.SENTINEL
        unit = "%"
    elif lower.startswith("cortex"):
        domain = UniverseDomain.CORTEX
        unit = "%"
    elif lower.startswith("forge"):
        domain = UniverseDomain.FORGE
        unit = "%"
    elif lower.startswith("memora"):
        domain = UniverseDomain.MEMORA
        unit = "days" if "exhaustion" in lower or "days" in lower else "ms"
    elif lower.startswith("inference"):
        domain = UniverseDomain.INFERENCE
        unit = "%"
    elif lower.startswith("intelx"):
        domain = UniverseDomain.INTELX
        unit = "idx"
    elif (
        lower.startswith("market")
        or lower.startswith("stratex")
        or any(c in lower for c in ["btc", "eth", "sol"])
    ):
        domain = UniverseDomain.STRATEX
        unit = "%"
    elif lower.startswith("friday"):
        domain = UniverseDomain.FRIDAY
        unit = "%"
    elif lower.startswith("vyralx"):
        domain = UniverseDomain.VYRALX
        unit = "idx"
    elif "capacity" in lower or "rpm" in lower or "throughput" in lower:
        domain = UniverseDomain.INFRA
        unit = "rpm"

    return DomainTargetSpec(
        target=target,
        name=target.replace(":", " ").replace("_", " ").title(),
        domain=domain,
        unit=unit,
        description=f"Automated forecast target for {target}",
        high_risk_threshold=0.35,
        critical_risk_threshold=0.65,
        mitigation_action="Review telemetry drivers and verify operational safety thresholds.",
        interpretation_template="Projected value: {prediction:.2f} {unit}.",
    )


def evaluate_risk_level(
    spec: DomainTargetSpec, prediction: float, probability: float | None = None
) -> RiskLevel:
    """Classify risk level as NOMINAL, ELEVATED, HIGH, or CRITICAL."""
    # Use probability if provided and target unit is %
    metric = probability if (probability is not None and spec.unit == "%") else prediction
    # Percent-scale targets carry thresholds on the 0-1 probability scale, but
    # a caller-supplied point estimate arrives on the 0-100 percent scale (the
    # pipeline path never produces one for non-capacity targets any more).
    # Comparing 42.0 against a 0.60 threshold without normalising classified
    # every such target CRITICAL.
    if spec.unit == "%" and probability is None and metric > 1.0:
        metric = metric / 100.0

    if spec.is_lower_better:
        if metric >= spec.critical_risk_threshold:
            return RiskLevel.CRITICAL
        if metric >= spec.high_risk_threshold:
            return RiskLevel.HIGH
        if metric >= spec.high_risk_threshold * 0.6:
            return RiskLevel.ELEVATED
        return RiskLevel.NOMINAL
    # Inverted: lower metric means higher risk (e.g. days remaining or health score)
    if metric <= spec.critical_risk_threshold:
        return RiskLevel.CRITICAL
    if metric <= spec.high_risk_threshold:
        return RiskLevel.HIGH
    if metric <= spec.high_risk_threshold * 1.3:
        return RiskLevel.ELEVATED
    return RiskLevel.NOMINAL
