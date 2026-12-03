"""Migration 0161 — a one-off space event's RSVPs and reminders are keyed
to its start, wherever the start moves: the rows an earlier move orphaned
are re-keyed, and a move (on any household, by any writer) carries them
along. A recurring series' per-occurrence answers are left where they
are."""

from __future__ import annotations

import sqlite3

from tests.db.connections import connect
from tests.migration_chain import apply_through

_VERSION = 161

OLD = "2099-06-10T18:00:00+00:00"
NEW = "2099-06-11T19:00:00+00:00"
OLDER = "2099-06-09T18:00:00+00:00"
PAST = "2020-01-01T10:00:00+00:00"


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


def _event(c, eid: str, start: str, rrule: str | None = None) -> None:
    c.execute(
        "INSERT INTO space_calendar_events(id, space_id, summary, start_dt,"
        " end_dt, rrule, capacity, created_by) VALUES(?, 'sp', 'Workshop', ?, ?,"
        " ?, 2, 'u-b')",
        (eid, start, start, rrule),
    )


def _rsvp(c, eid: str, uid: str, occ: str, status: str, at: str) -> None:
    c.execute(
        "INSERT INTO space_calendar_rsvps(event_id, user_id, occurrence_at,"
        " status, updated_at) VALUES(?, ?, ?, ?, ?)",
        (eid, uid, occ, status, at),
    )


def _reminder(c, eid: str, uid: str, occ: str, minutes: int, sent=None) -> None:
    c.execute(
        "INSERT INTO space_calendar_rsvp_reminders(event_id, user_id,"
        " occurrence_at, minutes_before, fire_at, sent_at) VALUES(?, ?, ?, ?, ?, ?)",
        (eid, uid, occ, minutes, occ, sent),
    )


def _rsvps(c, eid: str) -> list[tuple[str, str, str]]:
    return [
        tuple(r)
        for r in c.execute(
            "SELECT user_id, occurrence_at, status FROM space_calendar_rsvps"
            " WHERE event_id=? ORDER BY user_id, occurrence_at",
            (eid,),
        )
    ]


def _reminders(c, eid: str) -> list[tuple]:
    return [
        tuple(r)
        for r in c.execute(
            "SELECT user_id, occurrence_at, minutes_before, fire_at, sent_at"
            " FROM space_calendar_rsvp_reminders WHERE event_id=?"
            " ORDER BY user_id, minutes_before",
            (eid,),
        )
    ]


def test_rsvps_an_earlier_move_orphaned_are_rekeyed_to_the_start(tmp_path):
    c = _fresh(tmp_path)
    apply_through(c, _VERSION - 1)
    _event(c, "ev-moved", NEW)  # moved OLD → NEW before the fix
    _rsvp(c, "ev-moved", "u-b", OLD, "going", "2099-01-01 10:00:00")
    _rsvp(c, "ev-moved", "u-c", OLD, "waitlist", "2099-01-01 10:00:01")
    # Answered again after the move: the row at the start is the answer.
    _rsvp(c, "ev-moved", "u-d", OLD, "going", "2099-01-02 10:00:00")
    _rsvp(c, "ev-moved", "u-d", NEW, "maybe", "2099-01-01 10:00:00")
    # Orphaned by two moves: the newest answer is kept.
    _rsvp(c, "ev-moved", "u-e", OLDER, "going", "2099-01-01 10:00:00")
    _rsvp(c, "ev-moved", "u-e", OLD, "declined", "2099-01-01 11:00:00")
    _reminder(c, "ev-moved", "u-b", OLD, 30)
    # A weekly series: every answer names its own occurrence — untouched.
    _event(c, "ev-series", OLD, "FREQ=WEEKLY")
    _rsvp(c, "ev-series", "u-b", OLD, "going", "2099-01-01 10:00:00")
    _rsvp(c, "ev-series", "u-b", OLDER, "maybe", "2099-01-01 10:00:00")

    apply_through(c, _VERSION)

    assert _rsvps(c, "ev-moved") == [
        ("u-b", NEW, "going"),
        ("u-c", NEW, "waitlist"),
        # Nothing is deleted: a stray row stays as unseen as it was.
        ("u-d", OLD, "going"),
        ("u-d", NEW, "maybe"),
        ("u-e", OLDER, "going"),
        ("u-e", NEW, "declined"),
    ]
    assert _reminders(c, "ev-moved") == [
        ("u-b", NEW, 30, "2099-06-11T18:30:00+00:00", None)
    ]
    assert _rsvps(c, "ev-series") == [
        ("u-b", OLDER, "maybe"),
        ("u-b", OLD, "going"),
    ]


def test_a_move_carries_the_one_off_events_rsvps_and_reminders(tmp_path):
    c = _fresh(tmp_path)
    apply_through(c, _VERSION)
    _event(c, "ev", OLD)
    for uid, status in (("u-b", "going"), ("u-c", "going"), ("u-d", "waitlist")):
        _rsvp(c, "ev", uid, OLD, status, "2099-01-01 10:00:00")
    _rsvp(c, "ev", "u-e", OLD, "requested", "2099-01-01 10:00:00")
    _reminder(c, "ev", "u-b", OLD, 60, sent="2099-06-10T17:00:00+00:00")
    _reminder(c, "ev", "u-c", OLD, 0)

    c.execute("UPDATE space_calendar_events SET start_dt=?, end_dt=?", (NEW, NEW))

    assert _rsvps(c, "ev") == [
        ("u-b", NEW, "going"),
        ("u-c", NEW, "going"),
        ("u-d", NEW, "waitlist"),
        ("u-e", NEW, "requested"),
    ]
    # Each reminder fires before the new start; one already sent for the
    # old time is armed again.
    assert _reminders(c, "ev") == [
        ("u-b", NEW, 60, "2099-06-11T18:00:00+00:00", None),
        ("u-c", NEW, 0, "2099-06-11T19:00:00+00:00", None),
    ]


def test_a_reminder_of_an_event_moved_into_the_past_never_fires(tmp_path):
    c = _fresh(tmp_path)
    apply_through(c, _VERSION)
    _event(c, "ev", OLD)
    _reminder(c, "ev", "u-b", OLD, 30)
    c.execute("UPDATE space_calendar_events SET start_dt=?, end_dt=?", (PAST, PAST))
    (row,) = _reminders(c, "ev")
    assert row[:4] == ("u-b", PAST, 30, "2020-01-01T09:30:00+00:00")
    assert row[4] is not None  # closed, not fired late


def test_a_series_move_leaves_its_per_occurrence_answers(tmp_path):
    c = _fresh(tmp_path)
    apply_through(c, _VERSION)
    _event(c, "ev", OLD, "FREQ=WEEKLY")
    _rsvp(c, "ev", "u-b", OLD, "going", "2099-01-01 10:00:00")
    c.execute("UPDATE space_calendar_events SET start_dt=?, end_dt=?", (NEW, NEW))
    assert _rsvps(c, "ev") == [("u-b", OLD, "going")]


def test_dropping_and_restoring_a_series_rule_loses_no_answer(tmp_path):
    """Any writer may edit an event: an edit that drops a series' rule (and
    one that puts it back) must not fold or delete its per-date answers."""
    c = _fresh(tmp_path)
    apply_through(c, _VERSION)
    _event(c, "ev", OLD, "FREQ=WEEKLY")
    _rsvp(c, "ev", "u-b", OLD, "going", "2099-01-01 10:00:00")
    _rsvp(c, "ev", "u-b", NEW, "declined", "2099-01-02 10:00:00")
    _rsvp(c, "ev", "u-c", NEW, "maybe", "2099-01-01 10:00:00")
    before = _rsvps(c, "ev")
    c.execute("UPDATE space_calendar_events SET rrule=NULL")
    c.execute("UPDATE space_calendar_events SET start_dt=start_dt")
    c.execute("UPDATE space_calendar_events SET rrule='FREQ=WEEKLY'")
    assert _rsvps(c, "ev") == before


def test_a_move_re_keys_only_what_was_under_the_old_start(tmp_path):
    c = _fresh(tmp_path)
    apply_through(c, _VERSION)
    _event(c, "ev", OLD)
    _rsvp(c, "ev", "u-b", OLD, "going", "2099-01-01 10:00:00")
    _rsvp(c, "ev", "u-c", OLDER, "maybe", "2099-01-01 10:00:00")  # a stray
    # A stray under the new date (a dropped series rule's answer for it):
    # the live answer under the old start wins (security review G-1).
    _rsvp(c, "ev", "u-d", OLD, "going", "2099-01-01 10:00:00")
    _rsvp(c, "ev", "u-d", NEW, "declined", "2099-01-02 09:00:00")
    _reminder(c, "ev", "u-d", OLD, 15)
    _reminder(c, "ev", "u-d", NEW, 15, sent="2099-01-01T00:00:00+00:00")
    c.execute("UPDATE space_calendar_events SET start_dt=?, end_dt=?", (NEW, NEW))
    assert _rsvps(c, "ev") == [
        ("u-b", NEW, "going"),
        ("u-c", OLDER, "maybe"),
        ("u-d", NEW, "going"),
    ]
    assert _reminders(c, "ev") == [("u-d", NEW, 15, "2099-06-11T18:45:00+00:00", None)]


def test_a_move_out_of_sqlites_date_range_still_saves(tmp_path):
    """A start Python and the 0100 bound check accept but SQLite's date
    functions cannot read must not fail the event's save."""
    c = _fresh(tmp_path)
    apply_through(c, _VERSION)
    _event(c, "ev", OLD)
    _reminder(c, "ev", "u-b", OLD, 30)
    far = "9999-12-31T23:00:00-12:00"
    c.execute("UPDATE space_calendar_events SET start_dt=?, end_dt=?", (far, far))
    (row,) = _reminders(c, "ev")
    assert row[:4] == ("u-b", far, 30, OLD)  # its time kept …
    assert row[4] is not None  # … and closed: it never fires


def test_an_edit_that_keeps_the_start_touches_no_rsvp(tmp_path):
    c = _fresh(tmp_path)
    apply_through(c, _VERSION)
    _event(c, "ev", OLD)
    _rsvp(c, "ev", "u-b", OLD, "going", "2099-01-01 10:00:00")
    seq = c.execute("SELECT sync_seq FROM space_calendar_events").fetchone()[0]
    c.execute("UPDATE space_calendar_events SET start_dt=start_dt")
    assert _rsvps(c, "ev") == [("u-b", OLD, "going")]
    assert c.execute("SELECT sync_seq FROM space_calendar_events").fetchone()[0] == seq


def test_a_tombstoned_events_stub_takes_no_rsvp(tmp_path):
    c = _fresh(tmp_path)
    apply_through(c, _VERSION)
    _event(c, "ev", OLD)
    _rsvp(c, "ev", "u-b", OLD, "going", "2099-01-01 10:00:00")
    c.execute(
        "UPDATE space_calendar_events SET deleted_at=datetime('now'),"
        " start_dt='', end_dt=''"
    )
    assert _rsvps(c, "ev") == []
