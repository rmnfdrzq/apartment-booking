"""Freeze the public API contract before the backend is split into services.

Any intentional API change must update this test together with ``docs/openapi.json``.
"""

import json
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SPEC = ROOT / "docs" / "openapi.json"

EXPECTED_OPERATIONS = {
    "/apartments": {"get", "post"},
    "/apartments/search": {"get"},
    "/apartments/{apartment_id}": {"delete", "get", "put"},
    "/bookings": {"get", "post"},
    "/bookings/{booking_id}": {"get", "put"},
    "/bookings/{booking_id}/cancel": {"post"},
    "/health": {"get"},
}


def test_public_contract_is_frozen() -> None:
    spec = json.loads(SPEC.read_text())
    actual = {path: set(operations) for path, operations in spec["paths"].items()}
    assert actual == EXPECTED_OPERATIONS


def test_public_contract_has_no_internal_paths() -> None:
    spec = json.loads(SPEC.read_text())
    assert not [path for path in spec["paths"] if path.startswith("/internal")]
