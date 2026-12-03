"""Migration 0166 — the federated RSVP buffer (``pending_federated_rsvps``)
is keyed by space as well: a row buffered under one space no longer holds
the ``(event, person, date)`` key against another space's answer until gc
(Fable F6, #1469). Rows keep every value; a legacy row with no space (never
flushed, only aged out) is dropped."""

from __future__ import annotations

import sqlite3

import pytest

from socialhome.db.migrations import MIGRATIONS_DIR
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


def _script() -> str:
    return (MIGRATIONS_DIR / "0166_pending_rsvps_keyed_by_space.sql").read_text(
        encoding="utf-8"
    )


def test_a_run_that_fails_midway_leaves_the_old_table(tmp_path):
    """The rebuild runs in one transaction: a failure after the copy
    (here: the rename target already taken) rolls back to the old table,
    with every row, and no half-built table is left behind."""
    c = _fresh(tmp_path)
    apply_through(c, _VERSION - 1)
    _buffer(c, "sp-a")
    c.execute("CREATE TABLE blocker(x)")
    broken = _script().replace(
        "RENAME TO pending_federated_rsvps;", "RENAME TO blocker;"
    )
    with pytest.raises(sqlite3.OperationalError):
        c.executescript(broken)
    if c.in_transaction:
        c.execute("ROLLBACK")
    tables = {r[0] for r in c.execute("SELECT name FROM sqlite_master")}
    assert "pending_federated_rsvps_0166" not in tables
    assert [r[6] for r in _rows(c)] == ["sp-a"]


def test_a_second_run_after_an_unrecorded_one_succeeds(tmp_path):
    """Killed after its commit but before ``schema_version`` recorded it,
    the migration runs again on the next start — and succeeds."""
    c = _fresh(tmp_path)
    apply_through(c, _VERSION - 1)
    _buffer(c, "sp-a")
    c.executescript(_script())
    apply_through(c, _VERSION)
    assert [r[6] for r in _rows(c)] == ["sp-a"]


def test_an_unstamped_row_takes_its_arrival_as_its_stamp(tmp_path):
    """A row buffered unstamped (``''``) before this change keeps its
    place in the one stamp order: its arrival (``received_at``) as a UTC
    instant, as a new unstamped answer is stamped (``answer_stamp``) — not
    the flush time, which would let it overwrite a newer stored answer."""
    c = _fresh(tmp_path)
    apply_through(c, _VERSION - 1)
    c.execute(
        "INSERT INTO pending_federated_rsvps(event_id, user_id, occurrence_at,"
        " status, updated_at, space_id, received_at)"
        " VALUES('ev', 'u-b', ?, 'going', '', 'sp-a', '2099-01-01 10:00:01')",
        (OCC,),
    )
    apply_through(c, _VERSION)
    assert [r[4] for r in _rows(c)] == ["2099-01-01T10:00:01+00:00"]
