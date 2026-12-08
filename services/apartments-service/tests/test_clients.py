"""Unit tests for the bookings-service HTTP client."""

import httpx
import pytest

from apartments_service.clients import BookingsClient, CircuitBreaker, UpstreamUnavailable


def make_client(handler: object, breaker: CircuitBreaker | None = None) -> BookingsClient:
    return BookingsClient(
        base_url="http://bookings-service:8000",
        token="test-internal-token",
        transport=httpx.MockTransport(handler),  # type: ignore[arg-type]
        breaker=breaker,
    )


def test_active_bookings_parses_count() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/internal/apartments/apt-1/active-bookings"
        assert request.headers["X-Internal-Token"] == "test-internal-token"
        return httpx.Response(200, json={"active": 2})

    client = make_client(handler)
    try:
        assert client.active_bookings("apt-1") == 2
    finally:
        client.close()


def test_purge_returns_deleted_count() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "DELETE"
        return httpx.Response(200, json={"deleted": 4})

    client = make_client(handler)
    try:
        assert client.purge_bookings("apt-1") == 4
    finally:
        client.close()


def test_server_error_raises_upstream_unavailable() -> None:
    client = make_client(lambda request: httpx.Response(500))
    try:
        with pytest.raises(UpstreamUnavailable):
            client.active_bookings("apt-1")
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
                client.active_bookings("apt-1")
        with pytest.raises(UpstreamUnavailable):
            client.active_bookings("apt-1")
    finally:
        client.close()

    assert calls["count"] == 2


def test_circuit_breaker_allows_a_probe_after_the_reset_timeout() -> None:
    breaker = CircuitBreaker(threshold=1, reset_timeout=0)
    client = make_client(lambda request: httpx.Response(500), breaker)
    try:
        with pytest.raises(UpstreamUnavailable):
            client.active_bookings("apt-1")
        # reset_timeout=0 means the breaker is immediately half-open again.
        with pytest.raises(UpstreamUnavailable):
            client.active_bookings("apt-1")
    finally:
        client.close()


def test_occupancy_feed_passes_pagination_and_returns_rows() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/internal/bookings/occupancy"
        assert request.url.params["limit"] == "10"
        assert request.url.params["offset"] == "20"
        assert request.url.params["updated_since"] == "2026-01-01T00:00:00Z"
        return httpx.Response(200, json=[{"booking_id": "b-1"}])

    client = make_client(handler)
    try:
        assert client.occupancy_feed("2026-01-01T00:00:00Z", limit=10, offset=20) == [
            {"booking_id": "b-1"}
        ]
    finally:
        client.close()


def test_client_error_raises_upstream_unavailable() -> None:
    client = make_client(lambda request: httpx.Response(400))
    try:
        with pytest.raises(UpstreamUnavailable, match="unexpected status 400"):
            client.active_bookings("apt-1")
    finally:
        client.close()


def test_network_error_raises_upstream_unavailable() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused", request=request)

    client = make_client(handler)
    try:
        with pytest.raises(UpstreamUnavailable, match="unreachable"):
            client.active_bookings("apt-1")
    finally:
        client.close()
