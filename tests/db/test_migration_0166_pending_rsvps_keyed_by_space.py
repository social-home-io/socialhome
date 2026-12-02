"""Migration 0166 — the federated RSVP buffer (``pending_federated_rsvps``)
is keyed by space as well: a row buffered under one space no longer holds
the ``(event, person, date)`` key against another space's answer until gc
(Fable F6, #1469). Rows keep every value; a legacy row with no space (never
flushed, only aged out) is dropped."""

from __future__ import annotations

import sqlite3

import pytest

from tests.db.connections import connect
from tests.migration_chain import apply_through

_VERSION = 166

OCC = "2099-06-10T18:00:00+00:00"


def _fresh(tmp_path) -> sqlite3.Connection:
    c = connect(tmp_path / "t.db", isolation_level=None)
    c.row_factory = sqlite3.Row
    c.execute("PRAGMA foreign_keys=ON")
    c.execute(
        "CREATE TABLE IF NOT EXISTS schema_version ("
        " version INTEGER PRIMARY KEY, description TEXT,"
        " applied_at TEXT NOT NULL DEFAULT (datetime('now')))"
    )
    return c


def _buffer(c, space_id: str | None, status: str = "going") -> None:
    c.execute(
        "INSERT INTO pending_federated_rsvps("
        " event_id, user_id, occurrence_at, status, updated_at, space_id,"
        " received_at) VALUES('ev', 'u-b', ?, ?, '2099-01-01T10:00:00+00:00', ?,"
        " '2099-01-01 10:00:01')",
        (OCC, status, space_id),
    )


def _rows(c) -> list[tuple]:
    return [
        tuple(r)
        for r in c.execute(
            "SELECT event_id, user_id, occurrence_at, status, updated_at,"
            " received_at, space_id FROM pending_federated_rsvps"
            " ORDER BY space_id"
        )
    ]


def test_one_key_waits_under_each_space(tmp_path):
    c = _fresh(tmp_path)
    apply_through(c, _VERSION)
    _buffer(c, "sp-a", "declined")
    _buffer(c, "sp-b", "going")
    assert [(r[3], r[6]) for r in _rows(c)] == [
        ("declined", "sp-a"),
        ("going", "sp-b"),
    ]
    # Still one row per key within a space.
    with pytest.raises(sqlite3.IntegrityError):
        _buffer(c, "sp-b", "maybe")
    # And a row always names its space.
    with pytest.raises(sqlite3.IntegrityError):
        _buffer(c, None)


def test_before_0166_another_space_held_the_key(tmp_path):
    """The bug, pinned on the previous schema."""
    c = _fresh(tmp_path)
    apply_through(c, _VERSION - 1)
    _buffer(c, "sp-a")
    with pytest.raises(sqlite3.IntegrityError):
        _buffer(c, "sp-b")


def test_rows_keep_every_value_and_legacy_rows_go(tmp_path):
    c = _fresh(tmp_path)
    apply_through(c, _VERSION - 1)
    _buffer(c, "sp-a", "removed")
    c.execute(
        "INSERT INTO pending_federated_rsvps("
        " event_id, user_id, occurrence_at, status, updated_at)"
        " VALUES('ev-old', 'u-c', ?, 'going', '')",
        (OCC,),
    )
    apply_through(c, _VERSION)
    assert _rows(c) == [
        (
            "ev",
            "u-b",
            OCC,
            "removed",
            "2099-01-01T10:00:00+00:00",
            "2099-01-01 10:00:01",
            "sp-a",
        )
    ]
