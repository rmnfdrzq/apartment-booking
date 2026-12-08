"""Event contract loading, validation and envelope construction.

Both services validate every event against the JSON Schemas in
``contracts/events`` before publishing and before applying it.
"""

from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path
from typing import Any, Mapping, Optional
from uuid import uuid4

from jsonschema import Draft202012Validator, FormatChecker

PRODUCER = "apartments-service"
SCHEMA_VERSION = 1
BOOKING_EVENT_TYPES = ("booking.created", "booking.updated", "booking.cancelled")
APARTMENT_EVENT_TYPES = ("apartment.deleted",)
ALL_EVENT_TYPES = BOOKING_EVENT_TYPES + APARTMENT_EVENT_TYPES

_PAYLOAD_SCHEMAS = {
    "booking.created": "booking-event.schema.json",
    "booking.updated": "booking-event.schema.json",
    "booking.cancelled": "booking-event.schema.json",
    "apartment.deleted": "apartment-event.schema.json",
}


class EventValidationError(ValueError):
    """An event does not match the published JSON Schema contract."""


def contracts_dir() -> Path:
    """Locate ``contracts/events`` locally, in tests, and inside the container."""
    override = os.getenv("EVENT_SCHEMAS_DIR")
    if override:
        return Path(override)
    here = Path(__file__).resolve()
    for parent in here.parents:
        candidate = parent / "contracts" / "events"
        if candidate.is_dir():
            return candidate
    raise RuntimeError("contracts/events directory not found; set EVENT_SCHEMAS_DIR")


@lru_cache
def _validators() -> tuple[Draft202012Validator, dict[str, Draft202012Validator]]:
    directory = contracts_dir()
    checker = FormatChecker()
    envelope = json.loads((directory / "envelope.schema.json").read_text())
    payloads = {
        event_type: Draft202012Validator(
            json.loads((directory / filename).read_text()), format_checker=checker
        )
        for event_type, filename in _PAYLOAD_SCHEMAS.items()
    }
    return (
        Draft202012Validator(envelope, format_checker=checker),
        payloads,
    )


def validate_event(event: Mapping[str, Any]) -> None:
    """Raise EventValidationError unless the envelope and its payload are valid."""
    envelope_validator, payload_validators = _validators()
    errors = sorted(envelope_validator.iter_errors(event), key=lambda error: list(error.path))
    if errors:
        raise EventValidationError(f"invalid envelope: {errors[0].message}")

    payload_errors = sorted(
        payload_validators[str(event["event_type"])].iter_errors(event["data"]),
        key=lambda error: list(error.path),
    )
    if payload_errors:
        raise EventValidationError(f"invalid payload: {payload_errors[0].message}")


def current_traceparent() -> Optional[str]:
    """Return the active W3C traceparent when tracing is enabled."""
    try:
        from opentelemetry import trace

        span_context = trace.get_current_span().get_span_context()
        if not span_context.is_valid:
            return None
        return f"00-{format(span_context.trace_id, '032x')}-{format(span_context.span_id, '016x')}-01"
    except Exception:  # pragma: no cover - tracing is optional
        return None


def build_event(
    event_type: str,
    aggregate_id: str,
    aggregate_version: int,
    data: Mapping[str, Any],
    *,
    event_id: Optional[str] = None,
    correlation_id: Optional[str] = None,
) -> dict[str, Any]:
    """Build and validate an event envelope ready for the outbox."""
    traceparent = current_traceparent()
    event = {
        "event_id": event_id or str(uuid4()),
        "event_type": event_type,
        "schema_version": SCHEMA_VERSION,
        "occurred_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        "aggregate_id": aggregate_id,
        "aggregate_version": aggregate_version,
        "producer": PRODUCER,
        "correlation_id": correlation_id or traceparent,
        "traceparent": traceparent,
        "data": dict(data),
    }
    validate_event(event)
    return event
