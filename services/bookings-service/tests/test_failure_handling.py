"""Failure paths: database contention and dependency errors map to HTTP codes."""

import sqlite3
from unittest.mock import Mock

import pytest
from fastapi import HTTPException
from sqlalchemy.exc import IntegrityError, OperationalError

from bookings_service.clients import ApartmentNotFound, UpstreamUnavailable
from bookings_service.services import booking_service


def operational_error(message: str) -> OperationalError:
    return OperationalError("COMMIT", {}, sqlite3.OperationalError(message))


def integrity_error() -> IntegrityError:
    return IntegrityError("INSERT", {}, sqlite3.IntegrityError("constraint failed"))


def test_begin_immediate_maps_a_locked_database_to_503() -> None:
    db = Mock()
    db.execute.side_effect = operational_error("database is locked")

    with pytest.raises(HTTPException) as raised:
        booking_service._begin_immediate(db)

    assert raised.value.status_code == 503
    assert raised.value.headers == {"Retry-After": "1"}
    db.rollback.assert_called_once()


def test_begin_immediate_reraises_unrelated_operational_errors() -> None:
    db = Mock()
    db.execute.side_effect = operational_error("disk I/O error")

    with pytest.raises(OperationalError):
        booking_service._begin_immediate(db)


def test_commit_maps_a_busy_database_to_503() -> None:
    db = Mock()
    db.commit.side_effect = operational_error("database is busy")

    with pytest.raises(HTTPException) as raised:
        booking_service._commit_booking(db, None, "apt-1")

    assert raised.value.status_code == 503
    db.rollback.assert_called_once()


def test_commit_without_a_client_reports_a_constraint_conflict() -> None:
    db = Mock()
    db.commit.side_effect = integrity_error()

    with pytest.raises(HTTPException) as raised:
        booking_service._commit_booking(db, None, "apt-1")

    assert raised.value.status_code == 409


def test_commit_rechecks_the_apartment_and_reports_404() -> None:
    db = Mock()
    db.commit.side_effect = integrity_error()
    client = Mock()
    client.get_quote.side_effect = ApartmentNotFound("apt-1")

    with pytest.raises(HTTPException) as raised:
        booking_service._commit_booking(db, client, "apt-1")

    assert raised.value.status_code == 404


def test_commit_tolerates_an_unavailable_recheck_and_returns_409() -> None:
    db = Mock()
    db.commit.side_effect = integrity_error()
    client = Mock()
    client.get_quote.side_effect = UpstreamUnavailable("down")

    with pytest.raises(HTTPException) as raised:
        booking_service._commit_booking(db, client, "apt-1")

    assert raised.value.status_code == 409
