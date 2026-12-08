"""Typed HTTP client for the private bookings-service API."""

from functools import lru_cache
import threading
import time
from collections.abc import Iterator
from typing import Any, Dict, List, Optional

import httpx
from opentelemetry import propagate

from apartments_service.config import get_settings


class UpstreamUnavailable(Exception):
    """The dependency could not answer; callers must fail closed with 503."""


class CircuitBreaker:
    """Small consecutive-failure breaker for one upstream."""

    def __init__(self, threshold: int = 5, reset_timeout: float = 30.0) -> None:
        self.threshold = threshold
        self.reset_timeout = reset_timeout
        self._failures = 0
        self._opened_at: Optional[float] = None
        self._lock = threading.Lock()

    def allow_request(self) -> bool:
        with self._lock:
            if self._opened_at is None:
                return True
            if time.monotonic() - self._opened_at >= self.reset_timeout:
                # Half-open: allow one probe.
                self._opened_at = None
                self._failures = 0
                return True
            return False

    def record_success(self) -> None:
        with self._lock:
            self._failures = 0
            self._opened_at = None

    def record_failure(self) -> None:
        with self._lock:
            self._failures += 1
            if self._failures >= self.threshold:
                self._opened_at = time.monotonic()


# One breaker per process: a fresh breaker per request would never accumulate
# enough failures to open.
_DEFAULT_BREAKER = CircuitBreaker()


class BookingsClient:
    """Client for active-booking checks, purge, and the occupancy feed."""

    def __init__(
        self,
        base_url: str,
        token: str,
        timeout: float = 5.0,
        transport: Optional[httpx.BaseTransport] = None,
        breaker: Optional[CircuitBreaker] = None,
    ) -> None:
        self._client = httpx.Client(
            base_url=base_url.rstrip("/"),
            timeout=timeout,
            transport=transport,
            headers={"X-Internal-Token": token, "Accept": "application/json"},
        )
        self._breaker = breaker or _DEFAULT_BREAKER

    def close(self) -> None:
        self._client.close()

    def _request(self, method: str, path: str, **kwargs: Any) -> httpx.Response:
        if not self._breaker.allow_request():
            raise UpstreamUnavailable("bookings-service circuit breaker is open")
        
        # Inject trace context into outgoing request headers
        if "headers" in kwargs:
            propagate.inject(kwargs["headers"])
        else:
            headers = {}
            propagate.inject(headers)
            kwargs["headers"] = headers

        try:
            response = self._client.request(method, path, **kwargs)
        except httpx.HTTPError as exc:
            self._breaker.record_failure()
            raise UpstreamUnavailable(f"bookings-service unreachable: {exc}") from exc

        if response.status_code >= 500:
            self._breaker.record_failure()
            raise UpstreamUnavailable(f"bookings-service returned {response.status_code}")
        if response.status_code >= 400:
            self._breaker.record_failure()
            raise UpstreamUnavailable(
                f"bookings-service returned unexpected status {response.status_code}"
            )

        self._breaker.record_success()
        return response

    def active_bookings(self, apartment_id: str, as_of: Optional[str] = None) -> int:
        params = {"as_of": as_of} if as_of else None
        response = self._request(
            "GET", f"/internal/apartments/{apartment_id}/active-bookings", params=params
        )
        response.raise_for_status()
        return int(response.json()["active"])

    def purge_bookings(self, apartment_id: str, as_of: Optional[str] = None) -> int:
        params = {"as_of": as_of} if as_of else None
        response = self._request(
            "DELETE", f"/internal/apartments/{apartment_id}/bookings", params=params
        )
        response.raise_for_status()
        return int(response.json()["deleted"])

    def occupancy_feed(
        self,
        updated_since: Optional[str] = None,
        limit: int = 500,
        offset: int = 0,
    ) -> List[Dict[str, Any]]:
        params: Dict[str, Any] = {"limit": limit, "offset": offset}
        if updated_since:
            params["updated_since"] = updated_since
        response = self._request("GET", "/internal/bookings/occupancy", params=params)
        response.raise_for_status()
        return list(response.json())


@lru_cache(maxsize=1)
def _shared_client() -> BookingsClient:
    """Process-wide client so connections and the circuit breaker are reused."""
    settings = get_settings()
    return BookingsClient(
        base_url=settings.bookings_service_url,
        token=settings.internal_api_token,
        timeout=settings.internal_timeout_seconds,
    )


def get_bookings_client() -> Iterator[BookingsClient]:
    """FastAPI dependency returning the shared client."""
    yield _shared_client()


def close_shared_client() -> None:
    """Close the shared HTTP pool at application shutdown."""
    if _shared_client.cache_info().currsize:
        _shared_client().close()
        _shared_client.cache_clear()
