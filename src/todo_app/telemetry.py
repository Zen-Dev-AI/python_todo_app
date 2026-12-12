"""OpenTelemetry: traces, metrics and logs, exported over OTLP/HTTP.

Everything here is a no-op unless ``TODO_OTEL_ENABLED=true``, so tests and
local runs need no collector. Instrumentation libraries add spans for us:

- FastAPI: one server span per request (method, route, status).
- SQLAlchemy: one span per SQL statement.
- httpx: one client span per GitHub request.
- Celery: a producer span when a job is published and a consumer span when a
  worker runs it, linked by trace context carried in the message headers. That
  is what makes one trace go from upload, through Redis, to the worker.
"""

import logging
import os
from typing import TYPE_CHECKING, Protocol

from todo_app.config import Settings
from todo_app.logs import FlattenStructlogRecords

if TYPE_CHECKING:
    from fastapi import FastAPI
    from sqlalchemy.ext.asyncio import AsyncEngine

_enabled = False
_log_handler: logging.Handler | None = None


class _Provider(Protocol):
    def shutdown(self) -> object: ...


_providers: list[_Provider] = []


def setup(settings: Settings, *, service_name: str) -> None:
    """Install tracer, meter and logger providers. Call once per process."""
    global _enabled, _log_handler  # noqa: PLW0603 (process-wide, like the SDK itself)
    if not settings.otel_enabled or _enabled:
        return

    # The stable HTTP metric names (http_server_request_duration_seconds,
    # labelled by http_route) that the dashboard uses. Instrumentations read
    # this when they are first used, so it is set before any of them load.
    os.environ.setdefault("OTEL_SEMCONV_STABILITY_OPT_IN", "http")

    # Imported lazily: none of this loads unless telemetry is on.
    from opentelemetry import metrics, trace  # noqa: PLC0415
    from opentelemetry._logs import set_logger_provider  # noqa: PLC0415
    from opentelemetry.exporter.otlp.proto.http.log_exporter import (  # noqa: PLC0415
        OTLPLogExporter,
    )
    from opentelemetry.exporter.otlp.proto.http.metric_exporter import (  # noqa: PLC0415
        OTLPMetricExporter,
    )
    from opentelemetry.exporter.otlp.proto.http.trace_exporter import (  # noqa: PLC0415
        OTLPSpanExporter,
    )
    from opentelemetry.instrumentation.httpx import HTTPXClientInstrumentor  # noqa: PLC0415
    from opentelemetry.instrumentation.logging.handler import LoggingHandler  # noqa: PLC0415
    from opentelemetry.sdk.logs import LoggerProvider  # noqa: PLC0415
    from opentelemetry.sdk.logs.export import BatchLogRecordProcessor  # noqa: PLC0415
    from opentelemetry.sdk.metrics import MeterProvider  # noqa: PLC0415
    from opentelemetry.sdk.metrics.export import PeriodicExportingMetricReader  # noqa: PLC0415
    from opentelemetry.sdk.resources import Resource  # noqa: PLC0415
    from opentelemetry.sdk.trace import TracerProvider  # noqa: PLC0415
    from opentelemetry.sdk.trace.export import BatchSpanProcessor  # noqa: PLC0415
    from opentelemetry.sdk.trace.sampling import (  # noqa: PLC0415
        ParentBased,
        TraceIdRatioBased,
    )

    base = settings.otel_endpoint.rstrip("/")
    resource = Resource.create(
        {"service.name": service_name, "deployment.environment.name": settings.env}
    )

    # ParentBased: a worker keeps a span exactly when the API kept the trace,
    # so sampled traces stay whole across services.
    sampler = ParentBased(TraceIdRatioBased(settings.otel_trace_sample_ratio))
    tracer_provider = TracerProvider(resource=resource, sampler=sampler)
    tracer_provider.add_span_processor(
        BatchSpanProcessor(OTLPSpanExporter(endpoint=f"{base}/v1/traces"))
    )
    trace.set_tracer_provider(tracer_provider)

    meter_provider = MeterProvider(
        resource=resource,
        metric_readers=[
            PeriodicExportingMetricReader(
                OTLPMetricExporter(endpoint=f"{base}/v1/metrics"),
                export_interval_millis=10_000,
            )
        ],
    )
    metrics.set_meter_provider(meter_provider)

    logger_provider = LoggerProvider(resource=resource)
    logger_provider.add_log_record_processor(
        BatchLogRecordProcessor(OTLPLogExporter(endpoint=f"{base}/v1/logs"))
    )
    set_logger_provider(logger_provider)
    _log_handler = LoggingHandler(level=logging.INFO, logger_provider=logger_provider)
    _log_handler.addFilter(FlattenStructlogRecords())

    HTTPXClientInstrumentor().instrument()
    _providers.extend([tracer_provider, meter_provider, logger_provider])
    _enabled = True


def log_handlers() -> list[logging.Handler]:
    """Extra logging handlers: ship log records to the collector too."""
    return [_log_handler] if _log_handler else []


def instrument_app(app: FastAPI) -> None:
    if not _enabled:
        return
    from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor  # noqa: PLC0415

    FastAPIInstrumentor.instrument_app(app, excluded_urls="healthz,readyz")


def instrument_engine(engine: AsyncEngine) -> None:
    if not _enabled:
        return
    from opentelemetry.instrumentation.sqlalchemy import SQLAlchemyInstrumentor  # noqa: PLC0415

    SQLAlchemyInstrumentor().instrument(engine=engine.sync_engine)


def instrument_celery() -> None:
    if not _enabled:
        return
    from opentelemetry.instrumentation.celery import CeleryInstrumentor  # noqa: PLC0415

    instrumentor = CeleryInstrumentor()
    if not instrumentor.is_instrumented_by_opentelemetry:
        instrumentor.instrument()


def shutdown() -> None:
    """Flush buffered spans, metrics and logs (call before a process exits)."""
    for provider in _providers:
        provider.shutdown()
