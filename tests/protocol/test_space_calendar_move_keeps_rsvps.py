"""Regression (federation demo ``calendar-changes``, F4): a one-off space
event moved in ANOTHER household keeps its going list, waitlist and seat
count on this household.

RSVPs are keyed per occurrence (``occurrence_at``); a one-off event's key
is its start. The inbound ``SPACE_CALENDAR_EVENT_UPDATED`` used to rewrite
the start and leave every answer under the old one — the going list read
empty and a capped event counted its seats from zero. Nothing new rides
the wire: the household derives the re-key from the update it already
gets (migration 0161), and an answer sent before the move but delivered
after it lands on the moved start. Marked ``security``: the late answer
still passes the live authorship rule (only the organiser's household may
settle somebody else's request), judged against the moved row.

Real application registry, real SQLite.
"""

from __future__ import annotations

import pytest

from socialhome.app import create_app
from socialhome.app_keys import db_key
from socialhome.domain.federation import FederationEventType

from .test_space_content_authorship import (
    _CAL,
    _NOW,
    _OCC,
    _SEED,
    AUTHOR,
    HOST,
    OTHER,
    SP,
    STRANGER,
    _config,
    _deliver,
)

pytestmark = pytest.mark.security

FET = FederationEventType
EV = "ev-moved"
ACTOR = "u-a"  # AUTHOR household's member: created EV, organises it
MOVED = "2026-06-11T19:00:00+00:00"
MOVED_END = "2026-06-11T20:00:00+00:00"

#: Before the move: capacity 2, both seats taken, two in line.
ANSWERS = {
    ACTOR: "going",
    "u-going": "going",
    "u-wait": "waitlist",
    "u-o": "requested",  # OTHER household's member, asking for a seat
}


@pytest.fixture
async def env(aiohttp_client, tmp_dir):
    app = create_app(_config(tmp_dir))
    await aiohttp_client(app)
    db = app[db_key]
    for sql, params in _SEED:
        await db.enqueue(sql, params)
    for inst in (HOST, AUTHOR, OTHER):
        await db.enqueue(
            "INSERT OR IGNORE INTO remote_instances(id, display_name,"
            " remote_identity_pk, key_self_to_remote, key_remote_to_self,"
            " remote_inbox_url, local_inbox_id, status, source, proto_version)"
            " VALUES(?, ?, ?, '00', '00', ?, ?, 'confirmed', 'manual', 42)",
            (inst, inst, "ab" * 32, f"https://{inst}/inbox/x", f"{inst}_local"),
        )
    await db.enqueue(
        "INSERT INTO space_calendar_events(id, space_id, summary, start_dt, end_dt,"
        " capacity, created_by) VALUES(?, ?, 'Workshop', ?, ?, 2, ?)",
        (EV, SP, _OCC, _CAL["end"], ACTOR),
    )
    for uid, status in ANSWERS.items():
        await db.enqueue(
            # Stamped before every answer the tests deliver (``_NOW``):
            # answers apply by stamp (last writer wins), not by arrival.
            "INSERT INTO space_calendar_rsvps(event_id, user_id, occurrence_at,"
            " status, updated_at) VALUES(?, ?, ?, ?, '2026-05-01 00:00:00')",
            (EV, uid, _OCC, status),
        )
    return app, db


async def _answers(db) -> dict[str, tuple[str, str]]:
    rows = await db.fetchall(
        "SELECT user_id, occurrence_at, status FROM space_calendar_rsvps"
        " WHERE event_id=?",
        (EV,),
    )
    return {r["user_id"]: (r["occurrence_at"], r["status"]) for r in rows}


def _move() -> dict:
    return {
        "id": EV,
        "summary": "Workshop",
        "created_by": ACTOR,
        "actor_user_id": ACTOR,
        "capacity": 2,
        **_CAL,
        "start": MOVED,
        "end": MOVED_END,
    }


def _rsvp(user_id: str, status: str) -> dict:
    # Sent before the move reached its sender: it names the old start.
    return {
        "event_id": EV,
        "user_id": user_id,
        "status": status,
        "occurrence_at": _OCC,
        "updated_at": _NOW,
    }


async def test_a_remote_move_keeps_the_going_list_and_the_waitlist(env):
    app, db = env
    await _deliver(app, FET.SPACE_CALENDAR_EVENT_UPDATED, _move(), sender=AUTHOR)
    assert await _answers(db) == {u: (MOVED, s) for u, s in ANSWERS.items()}


async def test_an_answer_sent_before_the_move_lands_on_the_moved_event(env):
    app, db = env
    await _deliver(app, FET.SPACE_CALENDAR_EVENT_UPDATED, _move(), sender=AUTHOR)
    # The organiser's household settles u-o's request (full: waitlist),
    # judged against the moved row …
    await _deliver(app, FET.SPACE_RSVP_UPDATED, _rsvp("u-o", "waitlist"), sender=AUTHOR)
    got = await _answers(db)
    assert got["u-o"] == (MOVED, "waitlist")
    assert {u for u, (_occ, s) in got.items() if s == "going"} == {ACTOR, "u-going"}
    # … and u-o's own household answers for u-o: one row, at the start.
    await _deliver(app, FET.SPACE_RSVP_UPDATED, _rsvp("u-o", "declined"), sender=OTHER)
    got = await _answers(db)
    assert got["u-o"] == (MOVED, "declined")
    assert {occ for occ, _s in got.values()} == {MOVED}


async def test_a_late_answer_for_somebody_else_is_still_refused(env):
    """Keying the late answer to the moved start does not widen who may
    send it: a household that is neither the member's nor the organiser's
    cannot seat somebody from the waitlist of a full event."""
    app, db = env
    await _deliver(app, FET.SPACE_CALENDAR_EVENT_UPDATED, _move(), sender=AUTHOR)
    for sender in (STRANGER, OTHER):
        await _deliver(
            app, FET.SPACE_RSVP_UPDATED, _rsvp("u-wait", "going"), sender=sender
        )
    assert (await _answers(db))["u-wait"] == (MOVED, "waitlist")


# ── A series takes answers for its own dates (M2) ────────────────────────

SERIES = "ev-weekly"
WEEK3 = "2026-06-24T18:00:00+00:00"  # added by the COUNT=2 → COUNT=4 edit


async def _series_answers(db) -> list[tuple[str, str]]:
    rows = await db.fetchall(
        "SELECT user_id, occurrence_at FROM space_calendar_rsvps WHERE event_id=?"
        " ORDER BY user_id, occurrence_at",
        (SERIES,),
    )
    return [(r["user_id"], r["occurrence_at"]) for r in rows]


def _series_rsvp(occurrence_at: str) -> dict:
    return {
        "event_id": SERIES,
        "user_id": "u-o",
        "status": "going",
        "occurrence_at": occurrence_at,
        "updated_at": _NOW,
    }


async def test_a_series_answer_waits_for_the_rule_edit_that_adds_its_date(env):
    """Out of order: u-o answers a date the organiser's rule edit just added,
    and the answer overtakes the edit. It is not stored yet (no such date
    here) but waits in the buffer, and lands when the edit arrives. A date
    the series never has is never stored, whoever sends it."""
    app, db = env
    await db.enqueue(
        "INSERT INTO space_calendar_events(id, space_id, summary, start_dt, end_dt,"
        " rrule, created_by) VALUES(?, ?, 'Choir', ?, ?, 'FREQ=WEEKLY;COUNT=2', ?)",
        (SERIES, SP, _OCC, _CAL["end"], ACTOR),
    )
    for occ in (WEEK3, "2026-06-12T18:00:00+00:00", "9999-12-31T23:59:59+00:00"):
        await _deliver(app, FET.SPACE_RSVP_UPDATED, _series_rsvp(occ), sender=OTHER)
    assert await _series_answers(db) == []

    await _deliver(
        app,
        FET.SPACE_CALENDAR_EVENT_UPDATED,
        {
            "id": SERIES,
            "summary": "Choir",
            "created_by": ACTOR,
            "actor_user_id": ACTOR,
            **_CAL,
            "rrule": "FREQ=WEEKLY;COUNT=4",
        },
        sender=AUTHOR,
    )
    assert await _series_answers(db) == [("u-o", WEEK3)]


async def test_a_withdrawal_overtaking_the_rule_edit_keeps_the_answer_out(env):
    """u-o answers a newly added date, then withdraws, and both overtake the
    rule edit: the withdrawal takes the buffered answer's place, so the
    edit lands no answer u-o took back."""
    app, db = env
    await db.enqueue(
        "INSERT INTO space_calendar_events(id, space_id, summary, start_dt, end_dt,"
        " rrule, created_by) VALUES(?, ?, 'Choir', ?, ?, 'FREQ=WEEKLY;COUNT=2', ?)",
        (SERIES, SP, _OCC, _CAL["end"], ACTOR),
    )
    await _deliver(app, FET.SPACE_RSVP_UPDATED, _series_rsvp(WEEK3), sender=OTHER)
    await _deliver(
        app,
        FET.SPACE_RSVP_DELETED,
        {
            "event_id": SERIES,
            "user_id": "u-o",
            "occurrence_at": WEEK3,
            "updated_at": "2026-06-01T11:00:00+00:00",
        },
        sender=OTHER,
    )
    await _deliver(
        app,
        FET.SPACE_CALENDAR_EVENT_UPDATED,
        {
            "id": SERIES,
            "summary": "Choir",
            "created_by": ACTOR,
            "actor_user_id": ACTOR,
            **_CAL,
            "rrule": "FREQ=WEEKLY;COUNT=4",
        },
        sender=AUTHOR,
    )
    assert await _series_answers(db) == []


async def test_a_withdrawal_that_found_nothing_never_undoes_a_later_answer(env):
    """A withdrawal that finds no answer (a double tap, a second device)
    leaves nothing behind: the answer u-o gives after it stays through the
    next update of the event, on a one-off event and on a series date."""
    app, db = env
    await db.enqueue(
        "INSERT INTO space_calendar_events(id, space_id, summary, start_dt, end_dt,"
        " rrule, created_by) VALUES(?, ?, 'Choir', ?, ?, 'FREQ=WEEKLY;COUNT=4', ?)",
        (SERIES, SP, _OCC, _CAL["end"], ACTOR),
    )
    for event_id, occ in ((EV, _OCC), (SERIES, WEEK3)):
        await _deliver(
            app,
            FET.SPACE_RSVP_DELETED,
            {
                "event_id": event_id,
                "user_id": "u-o",
                "occurrence_at": occ,
                "updated_at": "2026-06-01T09:00:00+00:00",
            },
            sender=OTHER,
        )
        await _deliver(
            app,
            FET.SPACE_RSVP_UPDATED,
            {
                "event_id": event_id,
                "user_id": "u-o",
                "status": "declined",
                "occurrence_at": occ,
                "updated_at": "2026-06-01T10:00:00+00:00",
            },
            sender=OTHER,
        )
    await _deliver(
        app,
        FET.SPACE_CALENDAR_EVENT_UPDATED,
        {**_move(), "start": _OCC, "end": _CAL["end"], "summary": "Workshop 2"},
        sender=AUTHOR,
    )
    await _deliver(
        app,
        FET.SPACE_CALENDAR_EVENT_UPDATED,
        {
            "id": SERIES,
            "summary": "Choir, renamed",
            "created_by": ACTOR,
            "actor_user_id": ACTOR,
            **_CAL,
            "rrule": "FREQ=WEEKLY;COUNT=4",
        },
        sender=AUTHOR,
    )
    assert (await _answers(db))["u-o"] == (_OCC, "declined")
    assert await _series_answers(db) == [("u-o", WEEK3)]
