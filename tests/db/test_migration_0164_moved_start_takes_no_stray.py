"""Migration 0164 — when a one-off event moves, a row left under the date
it moves onto (a stray: an older move's or a dropped series rule's answer
for that date) never becomes anybody's answer. Under 0161 / 0162 it was
dropped only for a person who also had a live answer to carry over; a
person with none kept the stray, and it became their answer (review M1).
Both triggers, space and personal, take the same rule here so they can't
drift."""

from __future__ import annotations

import sqlite3

from tests.db import test_migration_0161_space_event_rsvps_follow_start as space
from tests.db import test_migration_0162_calendar_invite_rsvps_follow_start as personal
from tests.migration_chain import apply_through

_VERSION = 164

OLD = space.OLD
NEW = space.NEW
OLDER = space.OLDER


def _moved_space(c: sqlite3.Connection) -> None:
    space._event(c, "ev", OLD)
    space._rsvp(c, "ev", "u-b", OLD, "going", "2099-01-01 10:00:00")
    # u-c answered nothing; a stray of theirs sits on the date it moves to.
    space._rsvp(c, "ev", "u-c", NEW, "going", "2099-01-02 10:00:00")
    space._reminder(c, "ev", "u-c", NEW, 15)
    # u-d: a live answer and a stray under the new date (0161's G-1 case).
    space._rsvp(c, "ev", "u-d", OLD, "maybe", "2099-01-01 10:00:00")
    space._rsvp(c, "ev", "u-d", NEW, "declined", "2099-01-02 09:00:00")
    # A stray under another date stays as unseen as it was.
    space._rsvp(c, "ev", "u-e", OLDER, "going", "2099-01-01 10:00:00")
    c.execute("UPDATE space_calendar_events SET start_dt=?, end_dt=?", (NEW, NEW))


def test_a_stray_under_the_new_date_is_no_space_answer(tmp_path):
    c = space._fresh(tmp_path)
    apply_through(c, _VERSION)
    _moved_space(c)
    assert space._rsvps(c, "ev") == [
        ("u-b", NEW, "going"),
        ("u-d", NEW, "maybe"),
        ("u-e", OLDER, "going"),
    ]
    assert space._reminders(c, "ev") == []


def test_before_0164_the_stray_became_the_answer(tmp_path):
    """The bug, pinned on the previous schema."""
    c = space._fresh(tmp_path)
    apply_through(c, _VERSION - 1)
    _moved_space(c)
    assert ("u-c", NEW, "going") in space._rsvps(c, "ev")


def test_a_stray_under_the_new_date_is_no_invite_answer(tmp_path):
    c = personal._fresh(tmp_path)
    apply_through(c, _VERSION)
    personal._calendar(c)
    personal._event(c, "ev", OLD)
    personal._rsvp(c, "ev", "u-b", OLD, "accepted", "2099-01-01 10:00:00")
    personal._rsvp(c, "ev", "u-c", NEW, "accepted", "2099-01-02 10:00:00")
    personal._rsvp(c, "ev", "u-d", OLD, "tentative", "2099-01-01 10:00:00")
    personal._rsvp(c, "ev", "u-d", NEW, "declined", "2099-01-02 09:00:00")
    c.execute("UPDATE calendar_events SET start_dt=?, end_dt=?", (NEW, NEW))
    assert personal._rsvps(c, "ev") == [
        ("u-b", NEW, "accepted"),
        ("u-d", NEW, "tentative"),
    ]


def test_a_series_and_an_unmoved_edit_keep_every_row(tmp_path):
    """Only a one-off move clears the date it moves onto: a series keeps
    its per-date answers, and an edit that keeps the start touches none."""
    c = space._fresh(tmp_path)
    apply_through(c, _VERSION)
    space._event(c, "ev-series", OLD, "FREQ=DAILY")
    space._rsvp(c, "ev-series", "u-b", NEW, "going", "2099-01-01 10:00:00")
    c.execute(
        "UPDATE space_calendar_events SET start_dt=? WHERE id='ev-series'", (OLDER,)
    )
    assert space._rsvps(c, "ev-series") == [("u-b", NEW, "going")]
    space._event(c, "ev", OLD)
    space._rsvp(c, "ev", "u-b", NEW, "going", "2099-01-01 10:00:00")
    c.execute("UPDATE space_calendar_events SET summary='x' WHERE id='ev'")
    assert space._rsvps(c, "ev") == [("u-b", NEW, "going")]
