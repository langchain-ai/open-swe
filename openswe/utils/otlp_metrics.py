import logging
from collections.abc import Mapping
from typing import TYPE_CHECKING, ClassVar

if TYPE_CHECKING:
    from langgraph_api.metrics_otlp import MetricDef

logger = logging.getLogger(__name__)


class OtlpMetrics:
    """Best-effort metrics via the Agent Server's Datadog exporter."""

    _definitions: ClassVar[dict[str, MetricDef]] = {}

    @classmethod
    def record_latencies(
        cls, seconds: Mapping[str, float], *, attributes: Mapping[str, str]
    ) -> None:
        """Record durations in seconds; the reporter exports milliseconds."""
        try:
            from langgraph_api.metrics_otlp import (
                METRIC_TIER_INFO,
                def_latency,
                get_otlp_metrics_reporter,
            )

            reporter = get_otlp_metrics_reporter()
            for name, value in seconds.items():
                metric = cls._definitions.get(name)
                if metric is None:
                    metric = cls._definitions[name] = def_latency(name, METRIC_TIER_INFO)
                reporter.record_latency(metric, value, attributes=dict(attributes))
        except Exception:
            logger.warning(
                "Failed to record latency histograms",
                extra={"metrics": list(seconds)},
                exc_info=True,
            )

    @classmethod
    def count(cls, name: str, *, attributes: Mapping[str, str]) -> None:
        """Add one to the named counter."""
        try:
            from langgraph_api.metrics_otlp import (
                METRIC_TIER_INFO,
                def_counter,
                get_otlp_metrics_reporter,
            )

            metric = cls._definitions.get(name)
            if metric is None:
                metric = cls._definitions[name] = def_counter(name, METRIC_TIER_INFO)
            get_otlp_metrics_reporter().inc_counter(metric, attributes=dict(attributes))
        except Exception:
            logger.warning("Failed to increment counter", extra={"metric": name}, exc_info=True)
