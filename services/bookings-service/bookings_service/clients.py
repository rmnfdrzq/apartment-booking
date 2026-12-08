"""Typed HTTP client for the private apartments-service API."""

from functools import lru_cache
import threading
import time
from collections.abc import Iterator
from typing import Any, Dict, Optional

import httpx
from opentelemetry import propagate

from bookings_service.config import get_settings


class UpstreamUnavailable(Exception):
    """The dependency could not answer; callers must fail closed with 503."""


class ApartmentNotFound(Exception):
    """The authoritative service says the apartment does not exist."""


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


class ApartmentsClient:
    """Client for the authoritative apartment quote."""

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

    def get_quote(self, apartment_id: str) -> Dict[str, Any]:
        if not self._breaker.allow_request():
            raise UpstreamUnavailable("apartments-service circuit breaker is open")
        
        headers = {"Accept": "application/json"}
        propagate.inject(headers)

        try:
            response = self._client.get(f"/internal/apartments/{apartment_id}/quote", headers=headers)
        except httpx.HTTPError as exc:
            self._breaker.record_failure()
            raise UpstreamUnavailable(f"apartments-service unreachable: {exc}") from exc

        if response.status_code == 404:
            self._breaker.record_success()
            raise ApartmentNotFound(apartment_id)
        if response.status_code >= 500 or response.status_code == 401:
            self._breaker.record_failure()
            raise UpstreamUnavailable(f"apartments-service returned {response.status_code}")
        if response.status_code != 200:
            self._breaker.record_failure()
            raise UpstreamUnavailable(f"unexpected apartments-service status {response.status_code}")

        self._breaker.record_success()
        return dict(response.json())


@lru_cache(maxsize=1)
def _shared_client() -> ApartmentsClient:
    """Process-wide client so connections and the circuit breaker are reused."""
    settings = get_settings()
    return ApartmentsClient(
        base_url=settings.apartments_service_url,
        token=settings.internal_api_token,
        timeout=settings.internal_timeout_seconds,
    )


def get_apartments_client() -> Iterator[ApartmentsClient]:
    """FastAPI dependency returning the shared client."""
    yield _shared_client()


def close_shared_client() -> None:
    """Close the shared HTTP pool at application shutdown."""
    if _shared_client.cache_info().currsize:
        _shared_client().close()
        _shared_client.cache_clear()
