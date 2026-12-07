"""Tests for the optional OpenTelemetry/Jaeger tracing wiring."""

import pytest
from fastapi import FastAPI

from apartments_service import tracing


def test_tracing_dependencies_are_installed() -> None:
    assert tracing.OTEL_AVAILABLE is True


def test_tracing_is_off_without_a_collector_endpoint(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("OTEL_EXPORTER_OTLP_ENDPOINT", raising=False)
    monkeypatch.delenv("OTEL_SDK_DISABLED", raising=False)
    assert tracing.tracing_enabled() is False


def test_tracing_can_be_switched_off_explicitly(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "http://jaeger:4318")
    monkeypatch.setenv("OTEL_SDK_DISABLED", "true")
    assert tracing.tracing_enabled() is False


def test_tracing_is_on_when_an_endpoint_is_configured(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "http://jaeger:4318")
    monkeypatch.delenv("OTEL_SDK_DISABLED", raising=False)
    assert tracing.tracing_enabled() is True


def test_provider_reports_the_service_name(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "http://jaeger:4318")
    monkeypatch.delenv("OTEL_SERVICE_NAME", raising=False)

    provider = tracing.build_provider("bookings-service")
    try:
        assert provider.resource.attributes["service.name"] == "bookings-service"
    finally:
        provider.shutdown()


def test_provider_honours_the_service_name_override(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "http://jaeger:4318")
    monkeypatch.setenv("OTEL_SERVICE_NAME", "custom-name")

    provider = tracing.build_provider("bookings-service")
    try:
        assert provider.resource.attributes["service.name"] == "custom-name"
    finally:
        provider.shutdown()


def test_setup_is_a_noop_when_tracing_is_disabled(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("OTEL_EXPORTER_OTLP_ENDPOINT", raising=False)
    monkeypatch.setattr(tracing, "_configured", False)

    tracing.setup_tracing(FastAPI(), "bookings-service")

    assert tracing._configured is False


def test_setup_never_breaks_the_app_when_instrumentation_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "http://jaeger:4318")
    monkeypatch.setattr(tracing, "_configured", False)

    def explode(service: str) -> None:
        raise RuntimeError("collector misconfigured")

    monkeypatch.setattr(tracing, "build_provider", explode)

    tracing.setup_tracing(FastAPI(), "bookings-service")

    assert tracing._configured is False


def test_setup_instruments_the_app_and_engine_only_once(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "http://jaeger:4318")
    monkeypatch.setattr(tracing, "_configured", False)

    calls: dict[str, object] = {}
    monkeypatch.setattr(tracing, "build_provider", lambda service: "provider")
    monkeypatch.setattr(tracing.trace, "set_tracer_provider", lambda provider: calls.setdefault("provider", provider))
    monkeypatch.setattr(
        tracing.FastAPIInstrumentor,
        "instrument_app",
        staticmethod(lambda app, **kwargs: calls.setdefault("fastapi", (app, kwargs))),
    )
    monkeypatch.setattr(
        tracing.SQLAlchemyInstrumentor,
        "instrument",
        lambda self, **kwargs: calls.setdefault("sqlalchemy", kwargs),
    )

    app = FastAPI()
    engine = object()

    tracing.setup_tracing(app, "bookings-service", engine)
    tracing.setup_tracing(app, "bookings-service", engine)

    assert calls["provider"] == "provider"
    assert calls["fastapi"][0] is app  # type: ignore[index]
    assert calls["sqlalchemy"] == {"engine": engine}
    assert tracing._configured is True
