"""OpenTelemetry setup. Exports to Application Insights when a connection string is set.

The app exports FastAPI server spans, outgoing HTTP dependencies (W3C trace context is injected into
the Playground's calls to APIM) and records from the `agenthooks` logger. Policy decisions are
recorded by APIM, not by this app. GenAI content recording is disabled in the deployment, so spans
carry metadata only.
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
