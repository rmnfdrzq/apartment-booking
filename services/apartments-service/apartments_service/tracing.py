"""Optional OpenTelemetry tracing exported to Jaeger over OTLP/HTTP.

Tracing is disabled unless ``OTEL_EXPORTER_OTLP_ENDPOINT`` is set, so unit tests,
plain ``uvicorn app.main:app`` runs and CI never need a collector. Docker Compose
sets the variable for both backend services and starts a Jaeger container.

Spans produced per request:

* one HTTP server span per request (method, route, status code) from FastAPI,
* one SQL span per query (statement, table) from SQLAlchemy.

The gateway is a plain nginx proxy, so the HTTP span starts in whichever service
answered the request. Because every API call is handled by exactly one service,
that still yields a complete server-side trace for the request.
"""

import logging
import os
from typing import Any

logger = logging.getLogger("uvicorn.error")

try:
    from opentelemetry import trace
    from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
    from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor
    from opentelemetry.instrumentation.sqlalchemy import SQLAlchemyInstrumentor
    from opentelemetry.sdk.resources import Resource
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import BatchSpanProcessor
    from opentelemetry.sdk.trace.sampling import ParentBased, TraceIdRatioBased

    try:
        from opentelemetry.instrumentation.httpx import HTTPXClientInstrumentor
    except ImportError:  # optional extra; manual traceparent injection still works
        HTTPXClientInstrumentor = None  # type: ignore[assignment,misc]

    OTEL_AVAILABLE = True
except ImportError:  # tracing dependencies are optional
    OTEL_AVAILABLE = False

# One provider per process: instrumenting the same engine twice duplicates spans.
_configured = False


def tracing_enabled() -> bool:
    """Return True when tracing dependencies exist and a collector endpoint is configured."""
    if os.getenv("OTEL_SDK_DISABLED", "").strip().lower() in {"1", "true", "yes"}:
        return False
    return OTEL_AVAILABLE and bool(os.getenv("OTEL_EXPORTER_OTLP_ENDPOINT", "").strip())


def build_provider(service: str) -> "TracerProvider":
    """Create a tracer provider exporting batched spans to the configured OTLP endpoint.

    ``OTEL_SERVICE_NAME`` overrides the service name reported to Jaeger;
    ``OTEL_TRACES_SAMPLE_RATIO`` (0.0–1.0) controls head-based sampling.
    """
    provider = TracerProvider(
        resource=Resource.create(
            {
                "service.name": os.getenv("OTEL_SERVICE_NAME", service),
                "service.version": os.getenv("OTEL_SERVICE_VERSION", "1.0.0"),
            }
        ),
        sampler=ParentBased(TraceIdRatioBased(float(os.getenv("OTEL_TRACES_SAMPLE_RATIO", "1.0")))),
    )

    endpoint = os.getenv("OTEL_EXPORTER_OTLP_ENDPOINT", "").strip().rstrip("/")
    traces_endpoint = endpoint if endpoint.endswith("/v1/traces") else f"{endpoint}/v1/traces"
    provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter(endpoint=traces_endpoint)))
    return provider


def setup_tracing(app: Any, service: str, engine: Any = None) -> None:
    """Instrument a FastAPI app (and its SQLAlchemy engine) and export spans to Jaeger.

    A no-op when tracing is disabled or already configured in this process.
    """
    global _configured

    if _configured or not tracing_enabled():
        return

    try:
        provider = build_provider(service)
        trace.set_tracer_provider(provider)

        # /health is polled by Docker every 10 s and would drown real traces.
        FastAPIInstrumentor.instrument_app(app, excluded_urls="/health")
        if engine is not None:
            SQLAlchemyInstrumentor().instrument(engine=engine)
        if HTTPXClientInstrumentor is not None:
            # Creates a client span and injects traceparent on every outbound
            # call, so one trace spans gateway -> service -> service.
            HTTPXClientInstrumentor().instrument()
    except Exception:  # observability must never keep the API from starting
        logger.exception("OpenTelemetry setup failed for %s; continuing without tracing", service)
        return

    _configured = True
    logger.info(
        "OpenTelemetry tracing enabled for %s -> %s",
        service,
        os.getenv("OTEL_EXPORTER_OTLP_ENDPOINT"),
    )
