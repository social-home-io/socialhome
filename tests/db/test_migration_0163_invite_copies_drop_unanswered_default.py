"""Migration 0163 — an invitee's copy of a personal-calendar invite holds
only answers the invitee gave. Until now the inbound handler stored a
``tentative`` in the invitee's name on receipt; no product path could set
an answer, so every answer on a ``remote_invite`` copy is that default and
is dropped. The organiser's answers (on its own ``local`` event) stay."""

from __future__ import annotations

import sqlite3

from tests.db.connections import connect
from tests.migration_chain import apply_through

_VERSION = 163

START = "2099-06-10T18:00:00+00:00"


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


def _event(c, eid: str, origin: str) -> None:
    c.execute(
        "INSERT INTO calendar_events(id, calendar_id, summary, start_dt, end_dt,"
        " rsvp_enabled, created_by, origin) VALUES(?, 'cal', 'Dinner', ?, ?, 1,"
        " 'u-org', ?)",
        (eid, START, START, origin),
    )


def _rsvp(c, eid: str, uid: str, status: str) -> None:
    c.execute(
        "INSERT INTO calendar_event_rsvps(event_id, user_id, occurrence_at,"
        " status, updated_at) VALUES(?, ?, ?, ?, '2099-01-01 10:00:00')",
        (eid, uid, START, status),
    )


def _rows(c) -> list[tuple[str, str, str]]:
    return [
        tuple(r)
        for r in c.execute(
            "SELECT event_id, user_id, status FROM calendar_event_rsvps"
            " ORDER BY event_id, user_id"
        )
    ]


def test_the_default_on_an_invitee_copy_is_dropped(tmp_path):
    c = _fresh(tmp_path)
    apply_through(c, _VERSION - 1)
    c.execute(
        "INSERT INTO users(username, user_id, display_name)"
        " VALUES('anna', 'u-a', 'Anna')"
    )
    c.execute(
        "INSERT INTO calendars(id, name, owner_username) VALUES('cal', 'A', 'anna')"
    )
    # The invitee's copy: the receipt default in Anna's name.
    _event(c, "ri-copy", "remote_invite")
    _rsvp(c, "ri-copy", "u-a", "tentative")
    # The organiser's own event: its invitees' answers are real.
    _event(c, "ev-own", "local")
    _rsvp(c, "ev-own", "u-b", "tentative")
    _rsvp(c, "ev-own", "u-c", "accepted")

    apply_through(c, _VERSION)

    assert _rows(c) == [
        ("ev-own", "u-b", "tentative"),
        ("ev-own", "u-c", "accepted"),
    ]
