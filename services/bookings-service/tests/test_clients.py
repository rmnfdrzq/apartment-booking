"""Unit tests for the apartments-service HTTP client."""

import httpx
import pytest

from bookings_service.clients import (
    ApartmentNotFound,
    ApartmentsClient,
    CircuitBreaker,
    UpstreamUnavailable,
)


def make_client(handler: object, breaker: CircuitBreaker | None = None) -> ApartmentsClient:
    return ApartmentsClient(
        base_url="http://apartments-service:8000",
        token="test-internal-token",
        transport=httpx.MockTransport(handler),  # type: ignore[arg-type]
        breaker=breaker,
    )


def test_quote_returns_authoritative_fields() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/internal/apartments/apt-1/quote"
        assert request.headers["X-Internal-Token"] == "test-internal-token"
        return httpx.Response(
            200,
            json={
                "apartment_id": "apt-1",
                "price_per_night": 99.0,
                "max_guests": 2,
                "status": "ACTIVE",
            },
        )

    client = make_client(handler)
    try:
        quote = client.get_quote("apt-1")
        assert quote["price_per_night"] == 99.0
    finally:
        client.close()


def test_quote_404_raises_apartment_not_found() -> None:
    client = make_client(lambda request: httpx.Response(404))
    try:
        with pytest.raises(ApartmentNotFound):
            client.get_quote("missing")
    finally:
        client.close()


def test_server_error_raises_upstream_unavailable() -> None:
    client = make_client(lambda request: httpx.Response(500))
    try:
        with pytest.raises(UpstreamUnavailable):
            client.get_quote("apt-1")
    finally:
        client.close()


def test_circuit_breaker_opens_after_repeated_failures() -> None:
    breaker = CircuitBreaker(threshold=2, reset_timeout=60)
    calls = {"count": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["count"] += 1
        return httpx.Response(500)

    client = make_client(handler, breaker)
    try:
        for _ in range(2):
            with pytest.raises(UpstreamUnavailable):
                client.get_quote("apt-1")
        with pytest.raises(UpstreamUnavailable):
            client.get_quote("apt-1")
    finally:
        client.close()

    assert calls["count"] == 2


def test_shared_client_is_reused_and_closed() -> None:
    from bookings_service import clients

    clients.close_shared_client()
    shared = clients._shared_client()  # noqa: SLF001 - cache identity is the point

    assert clients._shared_client() is shared  # noqa: SLF001
    assert next(clients.get_apartments_client()) is shared

    clients.close_shared_client()
    assert clients._shared_client.cache_info().currsize == 0  # noqa: SLF001
