"""Migration 0162 — a one-off personal event's invite answers are keyed to
its start, wherever the start moves: the answers an earlier move orphaned
are re-keyed, and a move (the organiser's edit, or the invitee's mirror
taking the organiser's update) carries them along. A recurring series'
per-occurrence answers are left where they are. Same rules as 0161 for
space events."""

from __future__ import annotations

import sqlite3

from tests.db.connections import connect
from tests.migration_chain import apply_through

_VERSION = 162

OLD = "2099-06-10T18:00:00+00:00"
NEW = "2099-06-11T19:00:00+00:00"
OLDER = "2099-06-09T18:00:00+00:00"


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


def _calendar(c) -> None:
    c.execute(
        "INSERT INTO users(username, user_id, display_name)"
        " VALUES('anna', 'u-a', 'Anna')"
    )
    c.execute(
        "INSERT INTO calendars(id, name, owner_username) VALUES('cal', 'A', 'anna')"
    )


def _event(c, eid: str, start: str, rrule: str | None = None) -> None:
    c.execute(
        "INSERT INTO calendar_events(id, calendar_id, summary, start_dt, end_dt,"
        " rrule, rsvp_enabled, created_by) VALUES(?, 'cal', 'Dinner', ?, ?, ?, 1,"
        " 'u-a')",
        (eid, start, start, rrule),
    )


def _rsvp(c, eid: str, uid: str, occ: str, status: str, at: str) -> None:
    c.execute(
        "INSERT INTO calendar_event_rsvps(event_id, user_id, occurrence_at,"
        " status, updated_at) VALUES(?, ?, ?, ?, ?)",
        (eid, uid, occ, status, at),
    )


def _rsvps(c, eid: str) -> list[tuple[str, str, str]]:
    return [
        tuple(r)
        for r in c.execute(
            "SELECT user_id, occurrence_at, status FROM calendar_event_rsvps"
            " WHERE event_id=? ORDER BY user_id, occurrence_at",
            (eid,),
        )
    ]


def test_answers_an_earlier_move_orphaned_are_rekeyed_to_the_start(tmp_path):
    c = _fresh(tmp_path)
    apply_through(c, _VERSION - 1)
    _calendar(c)
    _event(c, "ev-moved", NEW)  # moved OLD → NEW before the fix
    _rsvp(c, "ev-moved", "u-b", OLD, "accepted", "2099-01-01 10:00:00")
    # Answered again after the move: the row at the start is the answer.
    _rsvp(c, "ev-moved", "u-c", OLD, "accepted", "2099-01-02 10:00:00")
    _rsvp(c, "ev-moved", "u-c", NEW, "declined", "2099-01-01 10:00:00")
    # Orphaned by two moves: the newest answer is kept.
    _rsvp(c, "ev-moved", "u-d", OLDER, "accepted", "2099-01-01 10:00:00")
    _rsvp(c, "ev-moved", "u-d", OLD, "declined", "2099-01-01 11:00:00")
    # A weekly series: every answer names its own occurrence — untouched.
    _event(c, "ev-series", OLD, "FREQ=WEEKLY")
    _rsvp(c, "ev-series", "u-b", OLD, "accepted", "2099-01-01 10:00:00")
    _rsvp(c, "ev-series", "u-b", OLDER, "tentative", "2099-01-01 10:00:00")

    apply_through(c, _VERSION)

    assert _rsvps(c, "ev-moved") == [
        ("u-b", NEW, "accepted"),
        # Nothing is deleted: a stray row stays as unseen as it was.
        ("u-c", OLD, "accepted"),
        ("u-c", NEW, "declined"),
        ("u-d", OLDER, "accepted"),
        ("u-d", NEW, "declined"),
    ]
    assert _rsvps(c, "ev-series") == [
        ("u-b", OLDER, "tentative"),
        ("u-b", OLD, "accepted"),
    ]


def test_a_move_carries_the_one_off_events_answers(tmp_path):
    c = _fresh(tmp_path)
    apply_through(c, _VERSION)
    _calendar(c)
    _event(c, "ev", OLD)
    _rsvp(c, "ev", "u-b", OLD, "accepted", "2099-01-01 10:00:00")
    _rsvp(c, "ev", "u-c", OLD, "tentative", "2099-01-01 10:00:00")

    c.execute("UPDATE calendar_events SET start_dt=?, end_dt=?", (NEW, NEW))

    assert _rsvps(c, "ev") == [
        ("u-b", NEW, "accepted"),
        ("u-c", NEW, "tentative"),
    ]


def test_the_live_answer_wins_over_a_stray_under_the_new_date(tmp_path):
    c = _fresh(tmp_path)
    apply_through(c, _VERSION)
    _calendar(c)
    _event(c, "ev", OLD)
    _rsvp(c, "ev", "u-b", OLD, "declined", "2099-01-01 10:00:00")
    _rsvp(c, "ev", "u-b", NEW, "accepted", "2099-01-02 10:00:00")  # stray

    c.execute("UPDATE calendar_events SET start_dt=? WHERE id='ev'", (NEW,))

    assert _rsvps(c, "ev") == [("u-b", NEW, "declined")]


def test_an_upsert_through_save_event_carries_the_answers(tmp_path):
    """The repo's ``save_event`` is an upsert (``ON CONFLICT DO UPDATE``):
    the trigger fires on its update arm too."""
    c = _fresh(tmp_path)
    apply_through(c, _VERSION)
    _calendar(c)
    _event(c, "ev", OLD)
    _rsvp(c, "ev", "u-b", OLD, "accepted", "2099-01-01 10:00:00")

    c.execute(
        "INSERT INTO calendar_events(id, calendar_id, summary, start_dt, end_dt,"
        " created_by) VALUES('ev', 'cal', 'Dinner', ?, ?, 'u-a')"
        " ON CONFLICT(id) DO UPDATE SET start_dt=excluded.start_dt,"
        " end_dt=excluded.end_dt",
        (NEW, NEW),
    )

    assert _rsvps(c, "ev") == [("u-b", NEW, "accepted")]


def test_a_series_move_and_a_rule_change_leave_the_answers(tmp_path):
    c = _fresh(tmp_path)
    apply_through(c, _VERSION)
    _calendar(c)
    _event(c, "ev", OLD, "FREQ=WEEKLY")
    _rsvp(c, "ev", "u-b", OLD, "accepted", "2099-01-01 10:00:00")
    _rsvp(c, "ev", "u-b", OLDER, "declined", "2099-01-01 10:00:00")

    # The whole series moves: answers name dates of their own.
    c.execute("UPDATE calendar_events SET start_dt=? WHERE id='ev'", (NEW,))
    assert _rsvps(c, "ev") == [
        ("u-b", OLDER, "declined"),
        ("u-b", OLD, "accepted"),
    ]
    # The rule dropped while the start moves back: nothing is folded.
    c.execute("UPDATE calendar_events SET start_dt=?, rrule=NULL WHERE id='ev'", (OLD,))
    assert _rsvps(c, "ev") == [
        ("u-b", OLDER, "declined"),
        ("u-b", OLD, "accepted"),
    ]


def test_an_edit_that_keeps_the_start_touches_nothing(tmp_path):
    c = _fresh(tmp_path)
    apply_through(c, _VERSION)
    _calendar(c)
    _event(c, "ev", OLD)
    _rsvp(c, "ev", "u-b", OLDER, "accepted", "2099-01-01 10:00:00")  # stray

    c.execute("UPDATE calendar_events SET summary='Lunch', start_dt=? ", (OLD,))

    assert _rsvps(c, "ev") == [("u-b", OLDER, "accepted")]
