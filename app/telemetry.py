"""OpenTelemetry setup. Exports to Application Insights when a connection string is set.

Spans follow the GenAI semantic conventions (invoke_agent / chat / execute_tool) and
add one `agent_hooks.<point>` span per interception with payload-free attributes.
"""

from __future__ import annotations

import logging

from opentelemetry import metrics, trace

from app.config import settings

log = logging.getLogger(__name__)
_configured = False


def setup_telemetry() -> None:
    global _configured
    if _configured:
        return
    _configured = True
    for noisy in ("azure.core.pipeline.policies.http_logging_policy", "azure.monitor.opentelemetry.exporter",
                  "azure.identity", "httpx"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    if settings.appinsights_connection_string:
        try:
            from azure.monitor.opentelemetry import configure_azure_monitor

            configure_azure_monitor(
                connection_string=settings.appinsights_connection_string,
                logger_name="agenthooks",
            )
            log.info("Azure Monitor OpenTelemetry configured")
            return
        except Exception as exc:  # pragma: no cover
            log.warning("Azure Monitor setup failed: %s", exc)
    from opentelemetry.sdk.metrics import MeterProvider
    from opentelemetry.sdk.trace import TracerProvider

    trace.set_tracer_provider(TracerProvider())
    metrics.set_meter_provider(MeterProvider())


tracer = trace.get_tracer("agenthooks")
meter = metrics.get_meter("agenthooks")

decisions_counter = meter.create_counter(
    "agent_hooks.decisions", description="Interception decisions by point/decision/tenant/agent"
)
latency_hist = meter.create_histogram("agent_hooks.latency", unit="ms", description="Policy evaluation latency")
runs_counter = meter.create_counter("agent_hooks.runs", description="Agent runs by tenant/agent/outcome")


def current_trace_id() -> str | None:
    ctx = trace.get_current_span().get_span_context()
    return format(ctx.trace_id, "032x") if ctx.is_valid else None
