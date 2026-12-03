"""Tests for SqliteCalendarRepo and SqliteSpaceCalendarRepo."""

from __future__ import annotations

import sqlite3
from dataclasses import replace
from datetime import UTC, datetime, timedelta, timezone

import pytest

from socialhome.domain.calendar import (
    MAX_REMINDERS_PER_OCCURRENCE,
    Calendar,
    CalendarEvent,
    CalendarRSVP,
    EventReminder,
    RSVPStatus,
    RsvpWrite,
    series_answer_key,
)
from socialhome.repositories.calendar_repo import (
    _MAX_BUFFERED_PER_PERSON,
    SqliteCalendarRepo,
    SqliteSpaceCalendarRepo,
    _chunks,
)


@pytest.fixture
async def env(tmp_dir):
    """Env with calendar repos over a real SQLite database."""
    from socialhome.crypto import derive_instance_id, generate_identity_keypair
    from socialhome.db.database import AsyncDatabase

    kp = generate_identity_keypair()
    iid = derive_instance_id(kp.public_key)
    db = AsyncDatabase(tmp_dir / "test.db", batch_timeout_ms=10)
    await db.startup()
    await db.enqueue(
        "INSERT INTO instance_identity(instance_id, identity_private_key,"
        " identity_public_key, routing_secret) VALUES(?,?,?,?)",
        (iid, kp.private_key.hex(), kp.public_key.hex(), "aa" * 32),
    )
    # Seed a user for FK constraints on calendar owner
    await db.enqueue(
        "INSERT INTO users(username, user_id, display_name) VALUES(?,?,?)",
        ("alice", "uid-alice", "Alice"),
    )

    class E:
        pass

    e = E()
    e.db = db
    e.cal_repo = SqliteCalendarRepo(db)
    e.space_cal_repo = SqliteSpaceCalendarRepo(db)
    yield e
    await db.shutdown()


# ── Personal calendars ──────────────────────────────────────────────────────


async def test_list_invites_from_names_one_organisers_invites_on_ones_calendars(env):
    """Only inbound invites, only that organiser's, only on that person's
    calendars — what a guardian block takes off a protected calendar."""
    await env.db.enqueue(
        "INSERT INTO users(username, user_id, display_name) VALUES(?,?,?)",
        ("bea", "uid-bea", "Bea"),
    )
    for cal_id, owner in (("c-a1", "alice"), ("c-a2", "alice"), ("c-b", "bea")):
        await env.cal_repo.save_calendar(
            Calendar(id=cal_id, name=cal_id, color="#fff", owner_username=owner)
        )
    start = datetime(2099, 1, 1, 10, tzinfo=UTC)
    base = CalendarEvent(
        id="x",
        calendar_id="c-a1",
        summary="Tea",
        start=start,
        end=start + timedelta(hours=1),
        created_by="u-rex",
        origin="remote_invite",
        remote_event_id="r1",
        remote_instance_id="peer-x",
    )
    for event in (
        replace(base, id="ri-1"),
        replace(base, id="ri-2", calendar_id="c-a2", remote_event_id="r2"),
        replace(base, id="ri-other", created_by="u-cat", remote_event_id="r3"),
        replace(base, id="ri-bea", calendar_id="c-b", remote_event_id="r4"),
        replace(base, id="own", origin="local", remote_event_id=None),
    ):
        await env.cal_repo.save_event(event)
    found = await env.cal_repo.list_invites_from(
        owner_username="alice", organiser_user_id="u-rex"
    )
    assert sorted(e.id for e in found) == ["ri-1", "ri-2"]
    assert (
        await env.cal_repo.list_invites_from(
            owner_username="alice", organiser_user_id="u-nobody"
        )
        == []
    )


async def test_list_events_answered_by_names_ones_own_events_with_their_answer(env):
    """Only events the organiser made here (never another household's
    invite copy), only those the answerer answered — what a guardian block
    clears on a protected organiser's events."""
    await env.cal_repo.save_calendar(
        Calendar(id="c-a", name="A", color="#fff", owner_username="alice")
    )
    start = datetime(2099, 1, 1, 10, tzinfo=UTC)
    base = CalendarEvent(
        id="x",
        calendar_id="c-a",
        summary="Tea",
        start=start,
        end=start + timedelta(hours=1),
        created_by="uid-kid",
        attendees=("u-rex",),
        rsvp_enabled=True,
    )
    for event in (
        replace(base, id="own-1"),
        replace(base, id="own-2"),
        replace(base, id="own-unanswered"),
        replace(base, id="other-organiser", created_by="uid-mum"),
        replace(
            base,
            id="ri-copy",
            origin="remote_invite",
            remote_event_id="r1",
            remote_instance_id="peer-x",
        ),
    ):
        await env.cal_repo.save_event(event)
    for event_id, user_id in (
        ("own-1", "u-rex"),
        ("own-2", "u-rex"),
        ("own-2", "u-cat"),
        ("own-unanswered", "u-cat"),
        ("other-organiser", "u-rex"),
        ("ri-copy", "u-rex"),
    ):
        await env.cal_repo.upsert_rsvp(
            CalendarRSVP(
                event_id=event_id,
                user_id=user_id,
                status="accepted",
                updated_at="2099-01-01T00:00:00+00:00",
                occurrence_at=start.isoformat(),
            )
        )
    found = await env.cal_repo.list_events_answered_by(
        organiser_user_id="uid-kid", answerer_user_id="u-rex"
    )
    assert sorted(e.id for e in found) == ["own-1", "own-2"]
    assert (
        await env.cal_repo.list_events_answered_by(
            organiser_user_id="uid-kid", answerer_user_id="u-nobody"
        )
        == []
    )


async def test_save_and_get_calendar(env):
    """save_calendar persists a calendar; get_calendar retrieves it."""
    cal = Calendar(id="cal-1", name="Personal", color="#fff", owner_username="alice")
    saved = await env.cal_repo.save_calendar(cal)
    assert saved.id == "cal-1"
    fetched = await env.cal_repo.get_calendar("cal-1")
    assert fetched is not None
    assert fetched.name == "Personal"


async def test_get_calendar_missing(env):
    """get_calendar returns None for an unknown id."""
    result = await env.cal_repo.get_calendar("no-such-cal")
    assert result is None


async def test_list_calendars_for_user(env):
    """list_calendars_for_user returns all calendars owned by the user."""
    cal1 = Calendar(id="c1", name="A", color="#aaa", owner_username="alice")
    cal2 = Calendar(id="c2", name="B", color="#bbb", owner_username="alice")
    await env.cal_repo.save_calendar(cal1)
    await env.cal_repo.save_calendar(cal2)
    result = await env.cal_repo.list_calendars_for_user("alice")
    assert len(result) == 2


async def test_save_calendar_upserts(env):
    """save_calendar with the same id updates the existing record."""
    cal = Calendar(id="cal-up", name="Old Name", color="#000", owner_username="alice")
    await env.cal_repo.save_calendar(cal)
    updated = Calendar(
        id="cal-up", name="New Name", color="#fff", owner_username="alice"
    )
    await env.cal_repo.save_calendar(updated)
    fetched = await env.cal_repo.get_calendar("cal-up")
    assert fetched.name == "New Name"


async def test_delete_calendar(env):
    """delete_calendar removes the calendar."""
    cal = Calendar(id="cal-del", name="Gone", color="#000", owner_username="alice")
    await env.cal_repo.save_calendar(cal)
    await env.cal_repo.delete_calendar("cal-del")
    assert await env.cal_repo.get_calendar("cal-del") is None


# ── Personal calendar events ────────────────────────────────────────────────


async def test_save_and_get_event(env):
    """save_event persists an event; get_event retrieves it."""
    cal = Calendar(id="cal-ev", name="Events", color="#fff", owner_username="alice")
    await env.cal_repo.save_calendar(cal)
    now = datetime(2025, 6, 1, 10, 0, tzinfo=UTC)
    end = datetime(2025, 6, 1, 11, 0, tzinfo=UTC)
    evt = CalendarEvent(
        id="ev-1",
        calendar_id="cal-ev",
        summary="Standup",
        start=now,
        end=end,
        created_by="uid-alice",
    )
    await env.cal_repo.save_event(evt)
    fetched = await env.cal_repo.get_event("ev-1")
    assert fetched is not None
    assert fetched.summary == "Standup"


async def test_get_event_missing(env):
    """get_event returns None for an unknown event id."""
    assert await env.cal_repo.get_event("nope") is None


async def test_list_events_in_range(env):
    """list_events_in_range returns events that overlap the time window."""
    cal = Calendar(id="cal-r", name="R", color="#fff", owner_username="alice")
    await env.cal_repo.save_calendar(cal)
    start1 = datetime(2025, 6, 1, 8, 0, tzinfo=UTC)
    end1 = datetime(2025, 6, 1, 9, 0, tzinfo=UTC)
    start2 = datetime(2025, 6, 2, 8, 0, tzinfo=UTC)
    end2 = datetime(2025, 6, 2, 9, 0, tzinfo=UTC)
    evt1 = CalendarEvent(
        id="ev-r1",
        calendar_id="cal-r",
        summary="E1",
        start=start1,
        end=end1,
        created_by="uid-alice",
    )
    evt2 = CalendarEvent(
        id="ev-r2",
        calendar_id="cal-r",
        summary="E2",
        start=start2,
        end=end2,
        created_by="uid-alice",
    )
    await env.cal_repo.save_event(evt1)
    await env.cal_repo.save_event(evt2)
    window_start = datetime(2025, 6, 1, 0, 0, tzinfo=UTC)
    window_end = datetime(2025, 6, 1, 23, 59, tzinfo=UTC)
    results = await env.cal_repo.list_events_in_range(
        "cal-r", start=window_start, end=window_end
    )
    assert len(results) == 1
    assert results[0].summary == "E1"


async def test_delete_event(env):
    """delete_event removes the event from the database."""
    cal = Calendar(id="cal-de", name="X", color="#fff", owner_username="alice")
    await env.cal_repo.save_calendar(cal)
    now = datetime(2025, 6, 1, tzinfo=UTC)
    evt = CalendarEvent(
        id="ev-del",
        calendar_id="cal-de",
        summary="Bye",
        start=now,
        end=now,
        created_by="uid-alice",
    )
    await env.cal_repo.save_event(evt)
    await env.cal_repo.delete_event("ev-del")
    assert await env.cal_repo.get_event("ev-del") is None


# ── Space calendar events ───────────────────────────────────────────────────


async def _seed_space(env, space_id: str = "sp-1") -> str:
    """Insert a minimal space row for FK constraints."""
    await env.db.enqueue(
        """INSERT INTO spaces(id, name, owner_instance_id, owner_username, identity_public_key)
           VALUES(?,?,?,?,?)""",
        (space_id, "TestSpace", "inst-x", "alice", "aabb" * 16),
    )
    return space_id


async def test_space_cal_save_and_get(env):
    """save_event on space calendar persists; get_event retrieves (space_id, event)."""
    sid = await _seed_space(env)
    now = datetime(2025, 7, 1, tzinfo=UTC)
    end = datetime(2025, 7, 1, 1, tzinfo=UTC)
    evt = CalendarEvent(
        id="sp-ev-1",
        calendar_id=sid,
        summary="Space Event",
        start=now,
        end=end,
        created_by="uid-alice",
    )
    await env.space_cal_repo.save_event(evt, space_id=sid)
    result = await env.space_cal_repo.get_event("sp-ev-1")
    assert result is not None
    returned_sid, returned_evt = result
    assert returned_sid == sid
    assert returned_evt.summary == "Space Event"


async def test_space_cal_list_events_in_range(env):
    """list_events_in_range for space calendar filters by time window."""
    sid = await _seed_space(env, "sp-2")
    s1 = datetime(2025, 8, 1, tzinfo=UTC)
    e1 = datetime(2025, 8, 1, 1, tzinfo=UTC)
    s2 = datetime(2025, 8, 10, tzinfo=UTC)
    e2 = datetime(2025, 8, 10, 1, tzinfo=UTC)
    ev1 = CalendarEvent(
        id="sp-ev-a",
        calendar_id=sid,
        summary="A",
        start=s1,
        end=e1,
        created_by="uid-alice",
    )
    ev2 = CalendarEvent(
        id="sp-ev-b",
        calendar_id=sid,
        summary="B",
        start=s2,
        end=e2,
        created_by="uid-alice",
    )
    await env.space_cal_repo.save_event(ev1, space_id=sid)
    await env.space_cal_repo.save_event(ev2, space_id=sid)
    ws = datetime(2025, 8, 1, tzinfo=UTC)
    we = datetime(2025, 8, 5, tzinfo=UTC)
    results = await env.space_cal_repo.list_events_in_range(sid, start=ws, end=we)
    assert len(results) == 1
    assert results[0].summary == "A"


async def test_space_cal_rsvp_upsert_and_list(env):
    """upsert_rsvp stores an RSVP; list_rsvps retrieves it."""
    sid = await _seed_space(env, "sp-3")
    now = datetime(2025, 9, 1, tzinfo=UTC)
    end = datetime(2025, 9, 1, 1, tzinfo=UTC)
    evt = CalendarEvent(
        id="sp-ev-r",
        calendar_id=sid,
        summary="Party",
        start=now,
        end=end,
        created_by="uid-alice",
    )
    await env.space_cal_repo.save_event(evt, space_id=sid)
    rsvp = CalendarRSVP(
        event_id="sp-ev-r",
        user_id="uid-alice",
        status=RSVPStatus.GOING,
        updated_at="2025-09-01T00:00:00",
        occurrence_at=now.isoformat(),
    )
    await env.space_cal_repo.upsert_rsvp(rsvp, space_id=sid)
    rsvps = await env.space_cal_repo.list_rsvps("sp-ev-r")
    assert len(rsvps) == 1
    assert rsvps[0].status == RSVPStatus.GOING
    assert rsvps[0].occurrence_at == now.isoformat()


async def test_space_cal_rsvp_upsert_update(env):
    """upsert_rsvp with the same (event_id, user_id) updates the status."""
    sid = await _seed_space(env, "sp-4")
    now = datetime(2025, 9, 1, tzinfo=UTC)
    evt = CalendarEvent(
        id="sp-ev-u",
        calendar_id=sid,
        summary="Party2",
        start=now,
        end=now,
        created_by="uid-alice",
    )
    await env.space_cal_repo.save_event(evt, space_id=sid)
    rsvp1 = CalendarRSVP(
        event_id="sp-ev-u",
        user_id="uid-alice",
        status=RSVPStatus.GOING,
        updated_at="2025-09-01T00:00:00",
        occurrence_at=now.isoformat(),
    )
    rsvp2 = CalendarRSVP(
        event_id="sp-ev-u",
        user_id="uid-alice",
        status=RSVPStatus.MAYBE,
        updated_at="2025-09-02T00:00:00",
        occurrence_at=now.isoformat(),
    )
    await env.space_cal_repo.upsert_rsvp(rsvp1, space_id=sid)
    await env.space_cal_repo.upsert_rsvp(rsvp2, space_id=sid)
    rsvps = await env.space_cal_repo.list_rsvps("sp-ev-u")
    assert len(rsvps) == 1
    assert rsvps[0].status == RSVPStatus.MAYBE


async def test_space_cal_rsvp_invalid_status_raises(env):
    """upsert_rsvp raises ValueError for an invalid status string."""
    sid = await _seed_space(env, "sp-bad-status")
    rsvp = CalendarRSVP(
        event_id="x",
        user_id="u",
        status="maybe-not",
        updated_at="now",
        occurrence_at="2025-09-01T00:00:00",
    )
    with pytest.raises(ValueError, match="invalid RSVP status"):
        await env.space_cal_repo.upsert_rsvp(rsvp, space_id=sid)


async def test_recurring_event_expands_into_window(env):
    """A DAILY rrule yields one virtual event per day in the window."""
    cal = Calendar(id="cal-rr", name="Recurring", color="#fff", owner_username="alice")
    await env.cal_repo.save_calendar(cal)
    seed = CalendarEvent(
        id="ev-daily",
        calendar_id="cal-rr",
        summary="Daily standup",
        start=datetime(2026, 4, 6, 9, 0, tzinfo=UTC),
        end=datetime(2026, 4, 6, 9, 30, tzinfo=UTC),
        created_by="uid-alice",
        rrule="FREQ=DAILY;COUNT=5",
    )
    await env.cal_repo.save_event(seed)
    events = await env.cal_repo.list_events_in_range(
        "cal-rr",
        start=datetime(2026, 4, 6, 0, 0, tzinfo=UTC),
        end=datetime(2026, 4, 11, 0, 0, tzinfo=UTC),
    )
    # COUNT=5 → 5 occurrences in window.
    assert len(events) == 5
    days = sorted({e.start.day for e in events})
    assert days == [6, 7, 8, 9, 10]
    # Seed round-trip preserves rrule.
    persisted = await env.cal_repo.get_event("ev-daily")
    assert persisted is not None
    assert persisted.rrule == "FREQ=DAILY;COUNT=5"


async def test_non_recurring_event_still_works(env):
    cal = Calendar(id="cal-nr", name="One-off", color="#fff", owner_username="alice")
    await env.cal_repo.save_calendar(cal)
    seed = CalendarEvent(
        id="ev-once",
        calendar_id="cal-nr",
        summary="Dentist",
        start=datetime(2026, 4, 6, 9, 0, tzinfo=UTC),
        end=datetime(2026, 4, 6, 9, 30, tzinfo=UTC),
        created_by="uid-alice",
    )
    await env.cal_repo.save_event(seed)
    events = await env.cal_repo.list_events_in_range(
        "cal-nr",
        start=datetime(2026, 4, 1, 0, 0, tzinfo=UTC),
        end=datetime(2026, 5, 1, 0, 0, tzinfo=UTC),
    )
    assert len(events) == 1
    assert events[0].id == "ev-once"
    assert events[0].rrule is None


async def test_space_cal_rsvp_remove(env):
    """remove_rsvp deletes the RSVP record."""
    sid = await _seed_space(env, "sp-5")
    now = datetime(2025, 9, 1, tzinfo=UTC)
    evt = CalendarEvent(
        id="sp-ev-rm",
        calendar_id=sid,
        summary="Test",
        start=now,
        end=now,
        created_by="uid-alice",
    )
    await env.space_cal_repo.save_event(evt, space_id=sid)
    rsvp = CalendarRSVP(
        event_id="sp-ev-rm",
        user_id="uid-alice",
        status=RSVPStatus.GOING,
        updated_at="2025-09-01T00:00:00",
        occurrence_at=now.isoformat(),
    )
    await env.space_cal_repo.upsert_rsvp(rsvp, space_id=sid)
    await env.space_cal_repo.remove_rsvp(
        "sp-ev-rm",
        "uid-alice",
        occurrence_at=now.isoformat(),
        space_id=sid,
    )
    rsvps = await env.space_cal_repo.list_rsvps("sp-ev-rm")
    assert rsvps == []


# ── Per-occurrence RSVPs (Phase A) ───────────────────────────────────────────


async def test_rsvp_per_occurrence_distinct_rows(env):
    """A recurring event keeps RSVPs per (user, occurrence)."""
    sid = await _seed_space(env, "sp-occ")
    seed = datetime(2026, 5, 4, 9, 0, tzinfo=UTC)
    evt = CalendarEvent(
        id="sp-ev-occ",
        calendar_id=sid,
        summary="Weekly standup",
        start=seed,
        end=seed,
        created_by="uid-alice",
        rrule="FREQ=WEEKLY;COUNT=3",
    )
    await env.space_cal_repo.save_event(evt, space_id=sid)
    occ1 = seed.isoformat()
    occ2 = (datetime(2026, 5, 11, 9, 0, tzinfo=UTC)).isoformat()
    await env.space_cal_repo.upsert_rsvp(
        CalendarRSVP(
            event_id="sp-ev-occ",
            user_id="uid-alice",
            status=RSVPStatus.GOING,
            updated_at="2026-05-01T00:00:00",
            occurrence_at=occ1,
        ),
        space_id=sid,
    )
    await env.space_cal_repo.upsert_rsvp(
        CalendarRSVP(
            event_id="sp-ev-occ",
            user_id="uid-alice",
            status=RSVPStatus.DECLINED,
            updated_at="2026-05-08T00:00:00",
            occurrence_at=occ2,
        ),
        space_id=sid,
    )
    all_rsvps = await env.space_cal_repo.list_rsvps("sp-ev-occ")
    assert len(all_rsvps) == 2
    week1_only = await env.space_cal_repo.list_rsvps(
        "sp-ev-occ",
        occurrence_at=occ1,
    )
    assert len(week1_only) == 1
    assert week1_only[0].status == RSVPStatus.GOING
    week2_only = await env.space_cal_repo.list_rsvps(
        "sp-ev-occ",
        occurrence_at=occ2,
    )
    assert len(week2_only) == 1
    assert week2_only[0].status == RSVPStatus.DECLINED


async def test_rsvp_buffer_holds_orphan_rsvps(env):
    """RSVP that arrives before its event is buffered until the event lands."""
    occ_iso = "2026-06-01T18:00:00+00:00"
    sid = await _seed_space(env, "sp-future")
    await env.space_cal_repo.buffer_pending_rsvp(
        event_id="ev-future",
        user_id="uid-bob",
        occurrence_at=occ_iso,
        status=RSVPStatus.GOING,
        updated_at="2026-05-20T00:00:00",
        space_id=sid,
    )
    # No event yet → no live RSVP rows.
    assert await env.space_cal_repo.list_rsvps("ev-future") == []
    # Event arrives — flush picks up the buffered RSVP.
    seed = datetime(2026, 6, 1, 18, 0, tzinfo=UTC)
    evt = CalendarEvent(
        id="ev-future",
        calendar_id=sid,
        summary="Game night",
        start=seed,
        end=seed,
        created_by="uid-alice",
    )
    await env.space_cal_repo.save_event(evt, space_id=sid)
    applied = await env.space_cal_repo.flush_pending_rsvps("ev-future", space_id=sid)
    assert len(applied) == 1
    assert applied[0].user_id == "uid-bob"
    rsvps = await env.space_cal_repo.list_rsvps("ev-future")
    assert len(rsvps) == 1
    assert rsvps[0].status == RSVPStatus.GOING
    # Buffer is drained.
    re_flush = await env.space_cal_repo.flush_pending_rsvps("ev-future", space_id=sid)
    assert re_flush == []


async def test_rsvp_buffer_removed_status_drops_live_row(env):
    """If a 'removed' RSVP buffers, then the event arrives, the live row stays gone."""
    sid = await _seed_space(env, "sp-rm-buf")
    seed = datetime(2026, 6, 5, tzinfo=UTC)
    occ_iso = seed.isoformat()
    # Event exists locally, RSVP exists.
    evt = CalendarEvent(
        id="ev-rm",
        calendar_id=sid,
        summary="Dinner",
        start=seed,
        end=seed,
        created_by="uid-alice",
    )
    await env.space_cal_repo.save_event(evt, space_id=sid)
    await env.space_cal_repo.upsert_rsvp(
        CalendarRSVP(
            event_id="ev-rm",
            user_id="uid-bob",
            status=RSVPStatus.GOING,
            updated_at="2026-05-30T00:00:00",
            occurrence_at=occ_iso,
        ),
        space_id=sid,
    )
    # A buffered 'removed' arrives — flush should delete the live row.
    await env.space_cal_repo.buffer_pending_rsvp(
        event_id="ev-rm",
        user_id="uid-bob",
        occurrence_at=occ_iso,
        status="removed",
        updated_at="2026-06-01T00:00:00",
        space_id=sid,
    )
    await env.space_cal_repo.flush_pending_rsvps("ev-rm", space_id=sid)
    assert await env.space_cal_repo.list_rsvps("ev-rm") == []


async def test_upsert_reminder_caps_keys_per_person_and_occurrence(env):
    """A new offset beyond the cap is refused (``False``); a held one is
    updated; another person or occurrence has its own room."""

    def rem(minutes: int, *, user: str = "uid-alice", occ: str = "o1") -> EventReminder:
        return EventReminder(
            event_id="ev-cap",
            user_id=user,
            occurrence_at=occ,
            minutes_before=minutes,
            fire_at="2030-01-01T00:00:00+00:00",
        )

    for m in range(MAX_REMINDERS_PER_OCCURRENCE):
        assert await env.space_cal_repo.upsert_reminder(rem(m)) is True
    assert await env.space_cal_repo.upsert_reminder(rem(500)) is False
    assert await env.space_cal_repo.upsert_reminder(rem(2)) is True
    assert await env.space_cal_repo.upsert_reminder(rem(500, user="uid-bob")) is True
    assert await env.space_cal_repo.upsert_reminder(rem(500, occ="o2")) is True
    held = await env.space_cal_repo.list_reminders(
        event_id="ev-cap", user_id="uid-alice", occurrence_at="o1"
    )
    assert len(held) == MAX_REMINDERS_PER_OCCURRENCE


async def test_rsvp_buffer_gc_drops_old_rows(env):
    """gc_pending_rsvps purges rows received before the cut-off — compared
    in the column's own ``datetime('now')`` shape, so a row received later
    on the cut-off's day stays (an ISO ``T…+00:00`` cut-off string would
    sort every same-day ``YYYY-MM-DD HH:MM:SS`` row before it)."""
    for user_id, received_at in (
        ("uid-old", "2026-11-24 11:59:59"),
        ("uid-new", "2026-11-24 12:00:01"),
    ):
        await env.db.enqueue(
            """
            INSERT INTO pending_federated_rsvps(
                event_id, user_id, occurrence_at, status, updated_at,
                received_at, space_id
            ) VALUES(?,?,?,?,?,?,?)
            """,
            (
                "ev-old",
                user_id,
                "2026-12-01T00:00:00+00:00",
                "going",
                "2026-11-24T00:00:00+00:00",
                received_at,
                "sp-1",
            ),
        )
    n = await env.space_cal_repo.gc_pending_rsvps(
        received_before=datetime(
            2026, 11, 24, 13, 0, tzinfo=timezone(timedelta(hours=1))
        ),
    )
    assert n == 1
    rows = await env.db.fetchall("SELECT user_id FROM pending_federated_rsvps", ())
    assert [r["user_id"] for r in rows] == ["uid-new"]


# ── Personal-calendar RSVPs + remote-invite columns (§23.60) ───────────────


async def test_personal_calendar_rsvp_upsert_and_list(env):
    """Sqlite path for upsert_rsvp + list_rsvps. Mirrors the
    space_calendar_rsvps shape but on the personal table."""
    cal = Calendar(id="c1", name="Anna", color="#abc", owner_username="alice")
    await env.cal_repo.save_calendar(cal)
    now = datetime.now(UTC)
    ev = CalendarEvent(
        id="evt-1",
        calendar_id="c1",
        summary="Garden party",
        start=now,
        end=now,
        created_by="uid-alice",
    )
    await env.cal_repo.save_event(ev)
    await env.cal_repo.upsert_rsvp(
        CalendarRSVP(
            event_id="evt-1",
            user_id="u-bob",
            status="accepted",
            updated_at=now.isoformat(),
            occurrence_at=now.isoformat(),
        )
    )
    rsvps = await env.cal_repo.list_rsvps("evt-1")
    assert len(rsvps) == 1
    assert rsvps[0].status == "accepted"
    # Per-occurrence query also works.
    by_occ = await env.cal_repo.list_rsvps("evt-1", occurrence_at=now.isoformat())
    assert len(by_occ) == 1
    # Re-upsert with a new status overwrites in place.
    await env.cal_repo.upsert_rsvp(
        CalendarRSVP(
            event_id="evt-1",
            user_id="u-bob",
            status="declined",
            updated_at=now.isoformat(),
            occurrence_at=now.isoformat(),
        )
    )
    rsvps = await env.cal_repo.list_rsvps("evt-1")
    assert len(rsvps) == 1
    assert rsvps[0].status == "declined"


async def test_personal_calendar_rsvp_remove(env):
    cal = Calendar(id="c1", name="Anna", color="#abc", owner_username="alice")
    await env.cal_repo.save_calendar(cal)
    now = datetime.now(UTC)
    ev = CalendarEvent(
        id="evt-1",
        calendar_id="c1",
        summary="P",
        start=now,
        end=now,
        created_by="uid-alice",
    )
    await env.cal_repo.save_event(ev)
    await env.cal_repo.upsert_rsvp(
        CalendarRSVP(
            event_id="evt-1",
            user_id="u-bob",
            status="accepted",
            updated_at=now.isoformat(),
            occurrence_at=now.isoformat(),
        )
    )
    # Remove with explicit occurrence_at.
    await env.cal_repo.remove_rsvp(
        "evt-1",
        "u-bob",
        occurrence_at=now.isoformat(),
    )
    assert await env.cal_repo.list_rsvps("evt-1") == []
    # Re-add then remove without occurrence_at — the "all rows for this
    # (event, user)" path.
    await env.cal_repo.upsert_rsvp(
        CalendarRSVP(
            event_id="evt-1",
            user_id="u-bob",
            status="accepted",
            updated_at=now.isoformat(),
            occurrence_at=now.isoformat(),
        )
    )
    await env.cal_repo.remove_rsvp("evt-1", "u-bob")
    assert await env.cal_repo.list_rsvps("evt-1") == []


async def test_personal_calendar_rsvp_writes_say_whether_anything_changed(env):
    """The organiser's open view is told only when an answer really
    changed: a re-delivered answer (same status, same stamp) and a
    withdrawal of nothing report ``False``."""
    await env.cal_repo.save_calendar(
        Calendar(id="c1", name="Anna", color="#abc", owner_username="alice")
    )
    now = datetime.now(UTC)
    await env.cal_repo.save_event(
        CalendarEvent(
            id="evt-1",
            calendar_id="c1",
            summary="P",
            start=now,
            end=now,
            created_by="uid-alice",
        )
    )

    def answer(status: str, stamp: str) -> CalendarRSVP:
        return CalendarRSVP(
            event_id="evt-1",
            user_id="u-bob",
            status=status,
            updated_at=stamp,
            occurrence_at=now.isoformat(),
        )

    assert await env.cal_repo.upsert_rsvp(answer("accepted", "2026-11-01T00:00:00"))
    assert not await env.cal_repo.upsert_rsvp(answer("accepted", "2026-11-01T00:00:00"))
    assert await env.cal_repo.upsert_rsvp(answer("declined", "2026-11-01T00:00:00"))
    assert await env.cal_repo.remove_rsvp("evt-1", "u-bob")
    assert not await env.cal_repo.remove_rsvp("evt-1", "u-bob")
    # No row for an event this household doesn't hold.
    assert not await env.cal_repo.upsert_rsvp(
        replace(answer("accepted", "2026-11-01T00:00:00"), event_id="ghost")
    )


async def test_personal_calendar_rsvp_upsert_rejects_empty_occurrence(env):
    """Service guarantees a non-empty occurrence_at — repo enforces
    so a buggy caller can't sneak past the PK constraint."""
    with pytest.raises(ValueError, match="occurrence_at"):
        await env.cal_repo.upsert_rsvp(
            CalendarRSVP(
                event_id="evt-1",
                user_id="u-bob",
                status="accepted",
                updated_at="2026-01-01T00:00:00",
                occurrence_at="",
            )
        )


# ── A one-off personal event's answers follow its start (0162) ─────────────

_P_OLD = datetime(2099, 6, 10, 18, tzinfo=UTC)
_P_NEW = datetime(2099, 6, 11, 19, tzinfo=UTC)


async def _personal_event(env, *, rrule: str | None = None) -> CalendarEvent:
    await env.cal_repo.save_calendar(
        Calendar(id="c1", name="Anna", color="#abc", owner_username="alice")
    )
    ev = CalendarEvent(
        id="evt-1",
        calendar_id="c1",
        summary="Dinner",
        start=_P_OLD,
        end=_P_OLD,
        created_by="uid-alice",
        rrule=rrule,
        rsvp_enabled=True,
    )
    await env.cal_repo.save_event(ev)
    return ev


async def _answer(env, status: str, occurrence_at: datetime, at: str) -> None:
    await env.cal_repo.upsert_rsvp(
        CalendarRSVP(
            event_id="evt-1",
            user_id="u-bob",
            status=status,
            updated_at=at,
            occurrence_at=occurrence_at.isoformat(),
        )
    )


async def test_personal_rsvp_follows_a_moved_one_off_event(env):
    ev = await _personal_event(env)
    await _answer(env, "accepted", _P_OLD, "2026-11-01T10:00:00+00:00")

    await env.cal_repo.save_event(replace(ev, start=_P_NEW, end=_P_NEW))

    rsvps = await env.cal_repo.list_rsvps("evt-1")
    assert [(r.occurrence_at, r.status) for r in rsvps] == [
        (_P_NEW.isoformat(), "accepted")
    ]
    by_new = await env.cal_repo.list_rsvps("evt-1", occurrence_at=_P_NEW.isoformat())
    assert [r.status for r in by_new] == ["accepted"]


async def test_personal_rsvp_after_a_move_is_one_answer_not_two(env):
    """The answer given after the move replaces the one given before it."""
    ev = await _personal_event(env)
    await _answer(env, "accepted", _P_OLD, "2026-11-01T10:00:00+00:00")
    await env.cal_repo.save_event(replace(ev, start=_P_NEW, end=_P_NEW))

    await _answer(env, "declined", _P_NEW, "2026-11-02T10:00:00+00:00")

    rsvps = await env.cal_repo.list_rsvps("evt-1")
    assert [(r.occurrence_at, r.status) for r in rsvps] == [
        (_P_NEW.isoformat(), "declined")
    ]


async def test_late_personal_answers_land_on_the_moved_start(env):
    """An answer (or its withdrawal) sent before the move and delivered
    after it names the old start: it lands on the moved start."""
    ev = await _personal_event(env)
    await env.cal_repo.save_event(replace(ev, start=_P_NEW, end=_P_NEW))

    await _answer(env, "accepted", _P_OLD, "2026-11-01T10:00:00+00:00")
    by_old = await env.cal_repo.list_rsvps("evt-1", occurrence_at=_P_OLD.isoformat())
    assert [(r.occurrence_at, r.status) for r in by_old] == [
        (_P_NEW.isoformat(), "accepted")
    ]

    await env.cal_repo.remove_rsvp("evt-1", "u-bob", occurrence_at=_P_OLD.isoformat())
    assert await env.cal_repo.list_rsvps("evt-1") == []


async def test_a_stray_personal_row_is_no_answer_to_a_one_off_event(env):
    """A row under another date (an older move, a dropped series rule) is
    not an answer to the one-off event."""
    await _personal_event(env)
    await env.db.enqueue(
        "INSERT INTO calendar_event_rsvps(event_id, user_id, occurrence_at,"
        " status, updated_at) VALUES('evt-1', 'u-carl', ?, 'accepted', ?)",
        (_P_NEW.isoformat(), "2099-01-01T10:00:00+00:00"),
    )
    assert await env.cal_repo.list_rsvps("evt-1") == []


async def test_a_personal_series_invite_holds_one_answer_per_person(env):
    """An invite takes one answer per person, a series included: under the
    series' start, the latest replacing the earlier, whatever date the
    answer named; a withdrawal naming any date clears it."""
    await _personal_event(env, rrule="FREQ=WEEKLY")
    week2 = _P_OLD + timedelta(weeks=1)
    await _answer(env, "accepted", _P_OLD, "2026-11-01T10:00:00+00:00")
    await _answer(env, "declined", week2, "2026-11-01T11:00:00+00:00")

    rsvps = await env.cal_repo.list_rsvps("evt-1")
    assert [(r.occurrence_at, r.status) for r in rsvps] == [
        (_P_OLD.isoformat(), "declined"),
    ]
    await env.cal_repo.remove_rsvp("evt-1", "u-bob", occurrence_at=week2.isoformat())
    assert await env.cal_repo.list_rsvps("evt-1") == []


async def test_get_event_by_remote_finds_remote_invite(env):
    """Sqlite path for get_event_by_remote — used by
    PersonalCalendarInboundHandlers to dedupe re-delivered envelopes.
    Also covers the round-trip of the new origin / remote_event_id /
    remote_instance_id columns through save_event."""
    cal = Calendar(id="c1", name="Anna", color="#abc", owner_username="alice")
    await env.cal_repo.save_calendar(cal)
    now = datetime.now(UTC)
    invite = CalendarEvent(
        id="ri_local",
        calendar_id="c1",
        summary="Cross-household party",
        start=now,
        end=now,
        created_by="u-bob-remote",
        origin="remote_invite",
        remote_event_id="org-evt-1",
        remote_instance_id="i_org",
    )
    await env.cal_repo.save_event(invite)
    found = await env.cal_repo.get_event_by_remote(
        remote_instance_id="i_org",
        remote_event_id="org-evt-1",
    )
    assert found is not None
    assert found.id == "ri_local"
    assert found.origin == "remote_invite"
    assert found.remote_event_id == "org-evt-1"
    assert found.remote_instance_id == "i_org"
    # Miss returns None.
    miss = await env.cal_repo.get_event_by_remote(
        remote_instance_id="i_other",
        remote_event_id="ghost",
    )
    assert miss is None


async def test_save_event_origin_defaults_to_local(env):
    """Round-trip of a default-origin event still surfaces
    origin='local' (the schema default) without the caller setting it."""
    cal = Calendar(id="c1", name="Anna", color="#abc", owner_username="alice")
    await env.cal_repo.save_calendar(cal)
    now = datetime.now(UTC)
    ev = CalendarEvent(
        id="evt-default",
        calendar_id="c1",
        summary="Local",
        start=now,
        end=now,
        created_by="uid-alice",
    )
    await env.cal_repo.save_event(ev)
    fetched = await env.cal_repo.get_event("evt-default")
    assert fetched is not None
    assert fetched.origin == "local"
    assert fetched.remote_event_id is None
    assert fetched.remote_instance_id is None


# ── §Audit #3 — feed tokens stored as SHA-256 hash ───────────────────────


async def test_feed_token_persisted_as_hash_not_plaintext(env):
    """The raw token returned to the user MUST NOT appear in storage —
    only its SHA-256 hash. Lookup hashes the inbound query string token
    before matching, so the round-trip works without leaking the secret."""
    from socialhome.auth import sha256_token_hash

    sid = await _seed_space(env, "sp-feed")
    raw_token = "user-visible-token-12345"

    await env.space_cal_repo.upsert_feed_token(
        user_id="uid-alice",
        space_id=sid,
        token=raw_token,
    )

    # Direct DB read — the column should hold the hash, not the raw token.
    row = await env.db.fetchone(
        "SELECT token_hash FROM space_calendar_feed_tokens WHERE user_id=? AND space_id=?",
        ("uid-alice", sid),
    )
    stored = row["token_hash"] if row else None
    assert stored == sha256_token_hash(raw_token)
    assert stored != raw_token

    # And lookup with the raw token still resolves the row.
    resolved = await env.space_cal_repo.get_user_for_feed_token(raw_token)
    assert resolved == ("uid-alice", sid)

    # A bogus token does not resolve.
    bogus = await env.space_cal_repo.get_user_for_feed_token("not-a-token")
    assert bogus is None


async def test_feed_token_revoked_lookup_returns_none(env):
    """Once revoked, the token no longer resolves even if the raw value
    was reused (the route returns 401)."""
    sid = await _seed_space(env, "sp-feed-rev")
    raw = "another-token"
    await env.space_cal_repo.upsert_feed_token(
        user_id="uid-alice",
        space_id=sid,
        token=raw,
    )
    await env.space_cal_repo.revoke_feed_token(
        user_id="uid-alice",
        space_id=sid,
    )
    assert await env.space_cal_repo.get_user_for_feed_token(raw) is None


# ── Shared-event copies (client_event_uuid fan-out) ─────────────────────────


async def _seed_user(env, username: str) -> None:
    await env.db.enqueue(
        "INSERT INTO users(username, user_id, display_name) VALUES(?,?,?)",
        (username, f"uid-{username}", username.title()),
    )


async def _seed_calendar(
    env,
    cal_id: str,
    owner: str,
    calendar_type: str = "personal",
) -> None:
    await env.cal_repo.save_calendar(
        Calendar(
            id=cal_id,
            name=cal_id,
            color="#abc",
            owner_username=owner,
            calendar_type=calendar_type,
        )
    )


async def _insert_event(
    env,
    *,
    event_id: str,
    calendar_id: str,
    client_event_uuid: str | None,
    origin: str = "local",
    mirrored_from: str | None = None,
    created_at: str = "2025-01-01 10:00:00",
) -> None:
    """Insert a raw calendar_events row.

    Raw SQL because ``CalendarEvent`` cannot express an explicit
    ``created_at`` (``save_event`` always stamps ``datetime('now')``).
    """
    await env.db.enqueue(
        """
        INSERT INTO calendar_events(
            id, calendar_id, summary, start_dt, end_dt, mirrored_from,
            origin, created_by, client_event_uuid, created_at, updated_at
        ) VALUES(?,?,?,?,?,?,?,?,?,?,?)
        """,
        (
            event_id,
            calendar_id,
            f"Summary {event_id}",
            "2025-06-01T10:00:00+00:00",
            "2025-06-01T11:00:00+00:00",
            mirrored_from,
            origin,
            "uid-alice",
            client_event_uuid,
            created_at,
            created_at,
        ),
    )


async def test_list_copies_groups_siblings_by_uuid(env):
    """Sibling rows across calendars come back grouped by uuid."""
    await _seed_user(env, "bob")
    await _seed_calendar(env, "cal-alice", "alice")
    await _seed_calendar(env, "cal-bob", "bob")
    await _insert_event(
        env, event_id="e1", calendar_id="cal-alice", client_event_uuid="u1"
    )
    await _insert_event(
        env, event_id="e2", calendar_id="cal-bob", client_event_uuid="u1"
    )
    await _insert_event(
        env, event_id="e3", calendar_id="cal-alice", client_event_uuid="u2"
    )

    out = await env.cal_repo.list_copies_for_client_event_uuids(["u1", "u2"])

    assert set(out) == {"u1", "u2"}
    assert [(c.event_id, c.calendar_id, c.owner_username) for c in out["u1"]] == [
        ("e1", "cal-alice", "alice"),
        ("e2", "cal-bob", "bob"),
    ]
    assert [c.event_id for c in out["u2"]] == ["e3"]


async def test_list_copies_excludes_remote_invite_rows(env):
    """Inbound peer rows share the peer's uuid but are not ours to touch."""
    await _seed_calendar(env, "cal-alice", "alice")
    await _insert_event(
        env, event_id="local-1", calendar_id="cal-alice", client_event_uuid="u1"
    )
    await _insert_event(
        env,
        event_id="remote-1",
        calendar_id="cal-alice",
        client_event_uuid="u1",
        origin="remote_invite",
    )

    out = await env.cal_repo.list_copies_for_client_event_uuids(["u1"])

    assert [c.event_id for c in out["u1"]] == ["local-1"]


async def test_list_copies_excludes_mirrored_rows(env):
    """A mirror of another event is not a fan-out sibling."""
    await _seed_user(env, "bob")
    await _seed_calendar(env, "cal-alice", "alice")
    await _seed_calendar(env, "cal-bob", "bob")
    await _insert_event(
        env, event_id="src", calendar_id="cal-alice", client_event_uuid="u1"
    )
    await _insert_event(
        env,
        event_id="mirror",
        calendar_id="cal-bob",
        client_event_uuid="u1",
        mirrored_from="src",
    )

    out = await env.cal_repo.list_copies_for_client_event_uuids(["u1"])

    assert [c.event_id for c in out["u1"]] == ["src"]


async def test_list_copies_excludes_space_calendars(env):
    """Rows on a space-type calendar are out of scope."""
    await _seed_calendar(env, "cal-alice", "alice")
    await _seed_calendar(env, "cal-space", "alice", calendar_type="space")
    await _insert_event(
        env, event_id="p1", calendar_id="cal-alice", client_event_uuid="u1"
    )
    await _insert_event(
        env, event_id="s1", calendar_id="cal-space", client_event_uuid="u1"
    )

    out = await env.cal_repo.list_copies_for_client_event_uuids(["u1"])

    assert [c.event_id for c in out["u1"]] == ["p1"]


async def test_list_copies_orders_copies_by_created_at_then_id(env):
    """Copies for one uuid come back in ``created_at, id`` order.

    ``ux_calendar_events_fanout`` (migration 0047) means there is at
    most one local copy per calendar, so the reachable shape is one row
    per calendar; the ordering makes the fan-out's result deterministic
    across them. ``id`` values are seeded in reverse alphabetical order
    of their ``created_at`` so an accidental ``ORDER BY id`` would fail
    this test.
    """
    await _seed_user(env, "bob")
    await _seed_user(env, "carol")
    await _seed_calendar(env, "cal-alice", "alice")
    await _seed_calendar(env, "cal-bob", "bob")
    await _seed_calendar(env, "cal-carol", "carol")
    await _insert_event(
        env,
        event_id="zzz-oldest",
        calendar_id="cal-alice",
        client_event_uuid="u1",
        created_at="2025-01-01 08:00:00",
    )
    await _insert_event(
        env,
        event_id="mmm-middle",
        calendar_id="cal-bob",
        client_event_uuid="u1",
        created_at="2025-01-01 09:00:00",
    )
    await _insert_event(
        env,
        event_id="aaa-newest",
        calendar_id="cal-carol",
        client_event_uuid="u1",
        created_at="2025-01-01 10:00:00",
    )

    out = await env.cal_repo.list_copies_for_client_event_uuids(["u1"])

    assert [c.event_id for c in out["u1"]] == [
        "zzz-oldest",
        "mmm-middle",
        "aaa-newest",
    ]
    assert [c.owner_username for c in out["u1"]] == ["alice", "bob", "carol"]


async def test_list_copies_unknown_uuid_absent(env):
    """An unknown uuid simply has no key in the result."""
    await _seed_calendar(env, "cal-alice", "alice")
    await _insert_event(
        env, event_id="e1", calendar_id="cal-alice", client_event_uuid="u1"
    )

    out = await env.cal_repo.list_copies_for_client_event_uuids(["u1", "nope"])

    assert "nope" not in out
    assert list(out) == ["u1"]


async def test_list_copies_empty_input_touches_no_db(env, monkeypatch):
    """Empty / blank input short-circuits before any query."""
    calls: list[str] = []
    original = env.db.fetchall

    async def counting(sql, params=()):
        calls.append(sql)
        return await original(sql, params)

    monkeypatch.setattr(env.db, "fetchall", counting)

    assert await env.cal_repo.list_copies_for_client_event_uuids([]) == {}
    assert await env.cal_repo.list_copies_for_client_event_uuids(["", "  "]) == {}
    assert calls == []


async def test_list_copies_chunks_large_uuid_lists(env, monkeypatch):
    """1200 uuids issue three chunked statements and merge results."""
    await _seed_calendar(env, "cal-alice", "alice")
    uuids = [f"u{i}" for i in range(1200)]
    await _insert_event(
        env, event_id="first", calendar_id="cal-alice", client_event_uuid="u0"
    )
    await _insert_event(
        env, event_id="last", calendar_id="cal-alice", client_event_uuid="u1199"
    )

    calls: list[str] = []
    original = env.db.fetchall

    async def counting(sql, params=()):
        calls.append(sql)
        return await original(sql, params)

    monkeypatch.setattr(env.db, "fetchall", counting)

    out = await env.cal_repo.list_copies_for_client_event_uuids(uuids)

    assert len(calls) == 3
    assert [c.event_id for c in out["u0"]] == ["first"]
    assert [c.event_id for c in out["u1199"]] == ["last"]


async def test_find_by_client_event_uuid_finds_the_local_copy(env):
    """The single local row on that calendar is returned.

    ``ux_calendar_events_fanout`` (migration 0047) guarantees at most
    one such row, so this is the whole reachable contract.
    """
    await _seed_user(env, "bob")
    await _seed_calendar(env, "cal-alice", "alice")
    await _seed_calendar(env, "cal-bob", "bob")
    await _insert_event(
        env, event_id="on-alice", calendar_id="cal-alice", client_event_uuid="u1"
    )
    await _insert_event(
        env, event_id="on-bob", calendar_id="cal-bob", client_event_uuid="u1"
    )

    found = await env.cal_repo.find_by_client_event_uuid("cal-alice", "u1")

    assert found is not None
    assert found.id == "on-alice"
    assert found.calendar_id == "cal-alice"


async def test_find_by_client_event_uuid_scoped_to_calendar(env):
    """A sibling on another calendar is not returned."""
    await _seed_user(env, "bob")
    await _seed_calendar(env, "cal-alice", "alice")
    await _seed_calendar(env, "cal-bob", "bob")
    await _insert_event(
        env, event_id="e1", calendar_id="cal-alice", client_event_uuid="u1"
    )

    assert await env.cal_repo.find_by_client_event_uuid("cal-bob", "u1") is None


async def test_find_by_client_event_uuid_ignores_remote_invite(env):
    """A remote_invite row never answers the lookup."""
    await _seed_calendar(env, "cal-alice", "alice")
    await _insert_event(
        env,
        event_id="remote-1",
        calendar_id="cal-alice",
        client_event_uuid="u1",
        origin="remote_invite",
    )

    assert await env.cal_repo.find_by_client_event_uuid("cal-alice", "u1") is None


async def test_find_by_client_event_uuid_ignores_mirrored_rows(env):
    """A space-calendar mirror is not a fan-out copy.

    ``SpaceRsvpMirrorBridge`` writes the personal mirror of a space
    event with ``origin='local'`` + ``mirrored_from=<source id>``, and
    ``CalendarService.update_event`` can PATCH a ``client_event_uuid``
    onto it. The reader, the ``ux_calendar_events_fanout`` index and
    migration 0047's de-dup scope all carry ``mirrored_from IS NULL``
    and must agree — otherwise the migration deletes a row no caller
    ever claimed.
    """
    await _seed_calendar(env, "cal-alice", "alice")
    await _insert_event(
        env,
        event_id="mirror-1",
        calendar_id="cal-alice",
        client_event_uuid="u1",
        mirrored_from="space-event-1",
    )

    assert await env.cal_repo.find_by_client_event_uuid("cal-alice", "u1") is None


async def test_list_copies_strips_whitespace_around_uuids(env):
    """A padded uuid must match — the filter strips, so the bind must too."""
    await _seed_calendar(env, "cal-alice", "alice")
    await _insert_event(
        env, event_id="e1", calendar_id="cal-alice", client_event_uuid="u1"
    )

    out = await env.cal_repo.list_copies_for_client_event_uuids([" u1 "])

    assert [c.event_id for c in out["u1"]] == ["e1"]


async def test_list_copies_dedupes_repeated_uuids(env, monkeypatch):
    """The same uuid twice binds once and yields one copy list."""
    await _seed_calendar(env, "cal-alice", "alice")
    await _insert_event(
        env, event_id="e1", calendar_id="cal-alice", client_event_uuid="u1"
    )

    bound: list[tuple] = []
    original = env.db.fetchall

    async def recording(sql, params=()):
        bound.append(tuple(params))
        return await original(sql, params)

    monkeypatch.setattr(env.db, "fetchall", recording)

    out = await env.cal_repo.list_copies_for_client_event_uuids(["u1", " u1 ", "u1"])

    assert bound == [("u1",)]
    assert [c.event_id for c in out["u1"]] == ["e1"]


@pytest.mark.parametrize(
    ("count", "expected"),
    [
        (0, []),
        (1, [1]),
        (499, [499]),
        (500, [500]),
        (501, [500, 1]),
        (1001, [500, 500, 1]),
    ],
)
def test_chunks_respects_the_host_parameter_ceiling(count, expected):
    """500 uuids is one statement; 501 is two — SQLite caps host params."""
    items = [f"u{i}" for i in range(count)]

    assert [len(c) for c in _chunks(items)] == expected


# ─── §24.11 cross-space scoping ──────────────────────────────


@pytest.fixture
async def two_space_calendars(env):
    """An event (+ one RSVP) in space A and in space B."""
    for sid, eid in (("cs-a", "cev-a"), ("cs-b", "cev-b")):
        await _seed_space(env, sid)
        start = datetime(2026, 7, 1, tzinfo=UTC)
        assert await env.space_cal_repo.save_event(
            CalendarEvent(
                id=eid,
                calendar_id=sid,
                summary=f"summary-{sid}",
                start=start,
                end=start,
                created_by="uid-alice",
            ),
            space_id=sid,
        )
        assert await env.space_cal_repo.upsert_rsvp(
            CalendarRSVP(
                event_id=eid,
                user_id="uid-bob",
                status=RSVPStatus.GOING,
                updated_at="2026-06-01T00:00:00",
                occurrence_at=start.isoformat(),
            ),
            space_id=sid,
        )
    return env


async def _event_row(env, event_id):
    row = await env.db.fetchone(
        "SELECT * FROM space_calendar_events WHERE id=?", (event_id,)
    )
    return dict(row) if row is not None else None


async def test_space_event_save_refuses_cross_space_id(two_space_calendars):
    """Re-saving space B's event id under space A leaves B's row untouched."""
    env = two_space_calendars
    before = await _event_row(env, "cev-b")
    start = datetime(2026, 8, 1, tzinfo=UTC)
    assert (
        await env.space_cal_repo.save_event(
            CalendarEvent(
                id="cev-b",
                calendar_id="cs-a",
                summary="stolen",
                start=start,
                end=start,
                created_by="uid-attacker",
            ),
            space_id="cs-a",
        )
        is False
    )
    assert await _event_row(env, "cev-b") == before


async def test_space_event_delete_refuses_cross_space_id(two_space_calendars):
    """A delete routed as space A cannot remove space B's event."""
    env = two_space_calendars
    assert await env.space_cal_repo.delete_event("cev-b", space_id="cs-a") is False
    assert await env.space_cal_repo.get_event("cev-b") is not None
    assert await env.space_cal_repo.delete_event("cev-b", space_id="cs-b") is True
    assert await env.space_cal_repo.get_event("cev-b") is None


async def test_rsvp_upsert_resolves_the_parent_event_in_space(two_space_calendars):
    """An RSVP for space B's event cannot be written under space A."""
    env = two_space_calendars
    occ = datetime(2026, 7, 1, tzinfo=UTC).isoformat()
    assert (
        await env.space_cal_repo.upsert_rsvp(
            CalendarRSVP(
                event_id="cev-b",
                user_id="uid-attacker",
                status=RSVPStatus.GOING,
                updated_at="2026-06-02T00:00:00",
                occurrence_at=occ,
            ),
            space_id="cs-a",
        )
        is RsvpWrite.REFUSED
    )
    rows = await env.space_cal_repo.list_rsvps("cev-b")
    assert [r.user_id for r in rows] == ["uid-bob"]


async def test_rsvp_remove_resolves_the_parent_event_in_space(two_space_calendars):
    """An RSVP removal routed as space A cannot clear space B's RSVP."""
    env = two_space_calendars
    occ = datetime(2026, 7, 1, tzinfo=UTC).isoformat()
    assert (
        await env.space_cal_repo.remove_rsvp(
            "cev-b", "uid-bob", occurrence_at=occ, space_id="cs-a"
        )
        is False
    )
    assert len(await env.space_cal_repo.list_rsvps("cev-b")) == 1
    assert (
        await env.space_cal_repo.remove_rsvp(
            "cev-b", "uid-bob", occurrence_at=occ, space_id="cs-b"
        )
        is True
    )
    assert await env.space_cal_repo.list_rsvps("cev-b") == []


async def test_pending_rsvp_buffer_only_flushes_its_own_space(two_space_calendars):
    """A buffered RSVP is never laundered into another space's event."""
    env = two_space_calendars
    occ = datetime(2026, 9, 1, tzinfo=UTC).isoformat()
    # Buffered while gated on space A, naming an id that later lands in B.
    await env.space_cal_repo.buffer_pending_rsvp(
        event_id="cev-late",
        user_id="uid-attacker",
        occurrence_at=occ,
        status=RSVPStatus.GOING,
        updated_at="2026-08-01T00:00:00",
        space_id="cs-a",
    )
    start = datetime(2026, 9, 1, tzinfo=UTC)
    assert await env.space_cal_repo.save_event(
        CalendarEvent(
            id="cev-late",
            calendar_id="cs-b",
            summary="later",
            start=start,
            end=start,
            created_by="uid-alice",
        ),
        space_id="cs-b",
    )
    assert (
        await env.space_cal_repo.flush_pending_rsvps("cev-late", space_id="cs-b") == []
    )
    assert await env.space_cal_repo.list_rsvps("cev-late") == []


async def test_pending_rsvp_of_another_space_is_not_overwritten(two_space_calendars):
    """A sender gated for A cannot rewrite (and so strand) B's buffered RSVP."""
    env = two_space_calendars
    occ = datetime(2026, 9, 1, tzinfo=UTC).isoformat()
    for status, space in ((RSVPStatus.GOING, "cs-b"), (RSVPStatus.DECLINED, "cs-a")):
        await env.space_cal_repo.buffer_pending_rsvp(
            event_id="cev-late",
            user_id="uid-bob",
            occurrence_at=occ,
            status=status,
            updated_at="2026-08-01T00:00:00",
            space_id=space,
        )
    start = datetime(2026, 9, 1, tzinfo=UTC)
    assert await env.space_cal_repo.save_event(
        CalendarEvent(
            id="cev-late",
            calendar_id="cs-b",
            summary="later",
            start=start,
            end=start,
            created_by="uid-alice",
        ),
        space_id="cs-b",
    )
    flushed = await env.space_cal_repo.flush_pending_rsvps("cev-late", space_id="cs-b")
    assert [r.status for r in flushed] == [RSVPStatus.GOING]


async def test_a_row_buffered_under_another_space_never_blocks_this_one(
    two_space_calendars,
):
    """Fable F6 (#1469): the buffer was keyed without the space, so a row
    buffered first under another space (by a household gated there — say
    that space's host relaying for the same person) held the key and this
    space's answer was dropped until gc. Keyed by space now, each space's
    row waits on its own and the event's own space flushes its own."""
    env = two_space_calendars
    occ = datetime(2026, 9, 1, tzinfo=UTC).isoformat()
    for status, space in ((RSVPStatus.DECLINED, "cs-a"), (RSVPStatus.GOING, "cs-b")):
        await env.space_cal_repo.buffer_pending_rsvp(
            event_id="cev-late",
            user_id="uid-bob",
            occurrence_at=occ,
            status=status,
            updated_at="2026-08-01T00:00:00",
            space_id=space,
        )
    start = datetime(2026, 9, 1, tzinfo=UTC)
    assert await env.space_cal_repo.save_event(
        CalendarEvent(
            id="cev-late",
            calendar_id="cs-b",
            summary="later",
            start=start,
            end=start,
            created_by="uid-alice",
        ),
        space_id="cs-b",
    )
    flushed = await env.space_cal_repo.flush_pending_rsvps("cev-late", space_id="cs-b")
    assert [r.status for r in flushed] == [RSVPStatus.GOING]
    # The other space's row stays for gc; it is never applied here.
    rows = await env.db.fetchall(
        "SELECT space_id, status FROM pending_federated_rsvps WHERE event_id=?",
        ("cev-late",),
    )
    assert [(r["space_id"], r["status"]) for r in rows] == [("cs-a", "declined")]


async def test_another_spaces_rows_never_use_up_this_spaces_buffer(
    two_space_calendars,
):
    """The per-person bound counts one space's rows: a household gated on
    another space cannot fill a person's buffer for an event and so refuse
    the answers this space buffers for them."""
    env = two_space_calendars
    for day in range(1, 17):  # _MAX_BUFFERED_PER_PERSON rows, space A
        await env.space_cal_repo.buffer_pending_rsvp(
            event_id="cev-late",
            user_id="uid-bob",
            occurrence_at=datetime(2026, 9, day, tzinfo=UTC).isoformat(),
            status=RSVPStatus.GOING,
            updated_at="2026-08-01T00:00:00",
            space_id="cs-a",
        )
    await env.space_cal_repo.buffer_pending_rsvp(
        event_id="cev-late",
        user_id="uid-bob",
        occurrence_at=datetime(2026, 9, 20, tzinfo=UTC).isoformat(),
        status=RSVPStatus.MAYBE,
        updated_at="2026-08-01T00:00:00",
        space_id="cs-b",
    )
    held = await env.db.fetchval(
        "SELECT COUNT(*) FROM pending_federated_rsvps WHERE space_id='cs-b'"
    )
    assert held == 1


# ─── Tombstones (migration 0085, §25.6 ``calendar_deleted``) ─────────


def _ev(eid: str, sid: str, *, summary: str = "back") -> CalendarEvent:
    start = datetime(2026, 7, 1, tzinfo=UTC)
    return CalendarEvent(
        id=eid,
        calendar_id=sid,
        summary=summary,
        start=start,
        end=start,
        created_by="uid-alice",
    )


async def test_a_space_event_delete_keeps_a_content_free_tombstone(
    two_space_calendars,
):
    env = two_space_calendars
    repo = env.space_cal_repo
    assert await repo.delete_event("cev-a", space_id="cs-a", deleted_by="uid-bob")
    row = await _event_row(env, "cev-a")
    assert row is not None and row["deleted_at"] and row["deleted_by"] == "uid-bob"
    assert row["summary"] == "" and row["description"] is None
    assert row["location"] is None and row["cover_url"] is None
    # The RSVPs went with it (the 0085 trigger).
    assert await repo.list_rsvps("cev-a") == []
    # Every read treats it as gone …
    assert await repo.get_event("cev-a") is None
    wide = (
        datetime(2000, 1, 1, tzinfo=UTC),
        datetime(2100, 1, 1, tzinfo=UTC),
    )
    assert await repo.list_events_in_range("cs-a", start=wide[0], end=wide[1]) == []
    assert await repo.list_events_since("cs-a", "1970-01-01 00:00:00") == []
    assert await repo.is_event_deleted("cev-a", space_id="cs-a")
    assert not await repo.is_event_deleted("cev-a", space_id="cs-b")
    # … nothing deletes it twice, nothing brings it back, no RSVP lands.
    assert not await repo.delete_event("cev-a", space_id="cs-a")
    assert not await repo.save_event(_ev("cev-a", "cs-a"), space_id="cs-a")
    assert (await _event_row(env, "cev-a"))["summary"] == ""
    assert not await repo.upsert_rsvp(
        CalendarRSVP(
            event_id="cev-a",
            user_id="uid-bob",
            status=RSVPStatus.GOING,
            updated_at="2026-06-02T00:00:00",
            occurrence_at=datetime(2026, 7, 1, tzinfo=UTC).isoformat(),
        ),
        space_id="cs-a",
    )


async def test_calendar_tombstones_page_per_space_and_stubs_are_insert_only(
    two_space_calendars,
):
    env = two_space_calendars
    repo = env.space_cal_repo
    await repo.delete_event("cev-a", space_id="cs-a", deleted_by="uid-alice")
    page, cursor = await repo.list_event_tombstones_page("cs-a", limit=5)
    assert [t.id for t in page] == ["cev-a"] and cursor is None
    assert (page[0].owner, page[0].deleted_by) == ("uid-alice", "uid-alice")
    assert await repo.list_event_tombstones_page("cs-b") == ([], None)
    assert await repo.tombstone_event(
        "cev-new", space_id="cs-a", created_by="uid-alice", deleted_by="uid-bob"
    )
    assert await repo.is_event_deleted("cev-new", space_id="cs-a")
    # A held id (live, another space) is never touched.
    assert not await repo.tombstone_event("cev-b", space_id="cs-a", created_by="x")
    assert (await _event_row(env, "cev-b"))["deleted_at"] is None
    for i in range(3):
        await repo.tombstone_event(f"cev-p{i}", space_id="cs-b", created_by="u")
    first, nxt = await repo.list_event_tombstones_page("cs-b", limit=2)
    assert [t.id for t in first] == ["cev-p0", "cev-p1"] and nxt is not None
    rest, end = await repo.list_event_tombstones_page("cs-b", cursor=nxt, limit=2)
    assert [t.id for t in rest] == ["cev-p2"] and end is None


async def test_space_calendar_reads_since_a_stamp(two_space_calendars):
    """§25.6 incremental: only the events / tombstones stamped after the
    mark; an RSVP is not part of the event record and stamps nothing."""
    env = two_space_calendars
    repo = env.space_cal_repo
    row = await env.db.fetchone("SELECT seq FROM sync_seq_counter WHERE id=1")
    mark = int(row["seq"])
    assert await repo.list_events_sync_page("cs-a", since=mark) == ([], None)
    await env.db.enqueue(
        "UPDATE space_calendar_events SET summary='moved' WHERE id='cev-a'"
    )
    changed, _ = await repo.list_events_sync_page("cs-a", since=mark)
    assert [e.id for e in changed] == ["cev-a"]
    assert await repo.list_event_tombstones_page("cs-b", since=mark) == ([], None)
    await repo.delete_event("cev-b", space_id="cs-b", deleted_by="uid-alice")
    page, _ = await repo.list_event_tombstones_page("cs-b", since=mark)
    assert [t.id for t in page] == ["cev-b"]
    # Without ``since`` every live event of the space.
    every, _ = await repo.list_events_sync_page("cs-a")
    assert [e.id for e in every] == ["cev-a"]
    assert await repo.list_events_sync_page("cs-b") == ([], None)


async def test_space_calendar_sync_page_is_every_stored_event_unexpanded(
    two_space_calendars,
):
    """§25.6: the rows as stored — a series once, with its rule, whatever
    its age; keyset-paged on the row id."""
    env = two_space_calendars
    repo = env.space_cal_repo
    ancient = datetime(1990, 3, 1, tzinfo=UTC)
    assert await repo.save_event(
        CalendarEvent(
            id="cev-series",
            calendar_id="cs-a",
            summary="weekly",
            start=ancient,
            end=ancient,
            created_by="uid-alice",
            rrule="FREQ=WEEKLY",
        ),
        space_id="cs-a",
    )
    far = datetime(2090, 1, 1, tzinfo=UTC)
    assert await repo.save_event(
        CalendarEvent(
            id="cev-far",
            calendar_id="cs-a",
            summary="far",
            start=far,
            end=far,
            created_by="uid-alice",
        ),
        space_id="cs-a",
    )
    first, nxt = await repo.list_events_sync_page("cs-a", limit=2)
    assert [e.id for e in first] == ["cev-a", "cev-series"] and nxt is not None
    assert first[1].rrule == "FREQ=WEEKLY" and first[1].start == ancient
    rest, end = await repo.list_events_sync_page("cs-a", cursor=nxt, limit=2)
    assert [e.id for e in rest] == ["cev-far"] and end is None


async def test_db_refuses_an_offsetless_bound(env):
    """Migration 0100's triggers: a date-only / offset-less bound written
    past the repo (raw SQL, a regression) aborts instead of landing next
    to tz-aware rows — one such row used to 500 the whole calendar."""
    sid = await _seed_space(env, "sp-guard")
    start = datetime(2026, 10, 20, 9, tzinfo=UTC)
    await env.space_cal_repo.save_event(
        CalendarEvent(
            id="ev-guard",
            calendar_id=sid,
            summary="g",
            start=start,
            end=start,
            created_by="uid-alice",
        ),
        space_id=sid,
    )
    with pytest.raises(sqlite3.IntegrityError, match="tz-aware"):
        await env.db.enqueue(
            "UPDATE space_calendar_events SET start_dt='2026-10-20' WHERE id='ev-guard'"
        )
    got = await env.space_cal_repo.get_event("ev-guard")
    assert got is not None and got[1].start == start


async def test_save_event_stores_offsetless_datetime_as_utc(env):
    """A naive datetime reaching the repo (a federation payload that
    omitted the offset) lands in the column's UTC ``+00:00`` shape, so
    the column never holds mixed shapes going forward."""
    sid = await _seed_space(env, "sp-naive-write")
    await env.space_cal_repo.save_event(
        CalendarEvent(
            id="ev-w",
            calendar_id=sid,
            summary="w",
            start=datetime(2026, 10, 20, 8),
            end=datetime(2026, 10, 20, 9),
            created_by="uid-alice",
        ),
        space_id=sid,
    )
    row = await env.db.fetchone(
        "SELECT start_dt, end_dt FROM space_calendar_events WHERE id='ev-w'"
    )
    assert row["start_dt"] == "2026-10-20T08:00:00+00:00"
    assert row["end_dt"] == "2026-10-20T09:00:00+00:00"


async def test_list_events_since_compares_naive_and_iso_as_times(two_space_calendars):
    """A same-day row stamped naive (``datetime('now')``) is newer than a
    tz-aware ISO ``since`` a minute earlier: compared as times, not raw
    TEXT (where " " sorts below "T" and the row was skipped) — a resume
    may send exactly such a ``since``."""
    env = two_space_calendars
    await env.db.enqueue(
        "UPDATE space_calendar_events SET updated_at='2026-11-08 10:00:00'"
        " WHERE id='cev-a'"
    )
    got = await env.space_cal_repo.list_events_since(
        "cs-a", "2026-11-08T09:59:00+00:00"
    )
    assert [e.id for e in got] == ["cev-a"]
    assert (
        await env.space_cal_repo.list_events_since("cs-a", "2026-11-08T10:01:00+00:00")
        == []
    )


# ─── A one-off event's answers follow its start (migration 0161) ─────────


async def _move(env, event_id: str, space_id: str, start: datetime) -> None:
    got = await env.space_cal_repo.get_event(event_id)
    assert got is not None
    ev = got[1]
    assert await env.space_cal_repo.save_event(
        CalendarEvent(
            id=ev.id,
            calendar_id=ev.calendar_id,
            summary=ev.summary,
            start=start,
            end=start,
            created_by=ev.created_by,
            rrule=ev.rrule,
        ),
        space_id=space_id,
    )


async def test_moving_a_one_off_event_carries_its_rsvps(two_space_calendars):
    env = two_space_calendars
    moved = datetime(2026, 7, 2, 18, tzinfo=UTC)
    await _move(env, "cev-a", "cs-a", moved)
    rows = await env.space_cal_repo.list_rsvps("cev-a", occurrence_at=moved.isoformat())
    assert [(r.user_id, r.status) for r in rows] == [("uid-bob", RSVPStatus.GOING)]
    # Space B's event did not move and keeps its own key.
    (b,) = await env.space_cal_repo.list_rsvps("cev-b")
    assert b.occurrence_at == datetime(2026, 7, 1, tzinfo=UTC).isoformat()


async def test_an_answer_sent_before_a_move_lands_on_the_moved_start(
    two_space_calendars,
):
    """An RSVP delivered after the move but naming the old start (sent
    before it, a slow route, a buffered arrival) is the answer to the one
    occurrence there is: upsert, remove and a keyed read all resolve it."""
    env = two_space_calendars
    old = datetime(2026, 7, 1, tzinfo=UTC).isoformat()
    moved = datetime(2026, 7, 2, 18, tzinfo=UTC)
    await _move(env, "cev-a", "cs-a", moved)
    assert await env.space_cal_repo.upsert_rsvp(
        CalendarRSVP(
            event_id="cev-a",
            user_id="uid-carol",
            status=RSVPStatus.WAITLIST,
            updated_at="2026-06-02T00:00:00",
            occurrence_at=old,
        ),
        space_id="cs-a",
    )
    assert {
        (r.user_id, r.occurrence_at, r.status)
        for r in await env.space_cal_repo.list_rsvps("cev-a")
    } == {
        ("uid-bob", moved.isoformat(), RSVPStatus.GOING),
        ("uid-carol", moved.isoformat(), RSVPStatus.WAITLIST),
    }
    stale = await env.space_cal_repo.list_rsvps("cev-a", occurrence_at=old)
    assert {r.user_id for r in stale} == {"uid-bob", "uid-carol"}
    assert await env.space_cal_repo.remove_rsvp(
        "cev-a", "uid-bob", occurrence_at=old, space_id="cs-a"
    )
    assert [r.user_id for r in await env.space_cal_repo.list_rsvps("cev-a")] == [
        "uid-carol"
    ]


async def test_a_stray_row_is_no_answer_to_a_one_off_event(two_space_calendars):
    env = two_space_calendars
    await env.db.enqueue(
        "INSERT INTO space_calendar_rsvps(event_id, user_id, occurrence_at,"
        " status) VALUES('cev-a', 'uid-carol', '2026-06-30T00:00:00+00:00', 'going')"
    )
    assert [r.user_id for r in await env.space_cal_repo.list_rsvps("cev-a")] == [
        "uid-bob"
    ]


async def test_buffered_answers_under_two_starts_flush_newest_last(
    two_space_calendars,
):
    """Two buffered answers of one person, named under two starts of a
    one-off event, resolve to its one occurrence: the newer one wins."""
    env = two_space_calendars
    start = datetime(2026, 9, 2, tzinfo=UTC)
    # The key order (the table's) is the opposite of the answer order.
    for occ, status, at in (
        (start.isoformat(), "going", "2026-08-01T00:00:00"),
        (
            datetime(2026, 9, 1, tzinfo=UTC).isoformat(),
            "removed",
            "2026-08-02T00:00:00",
        ),
    ):
        await env.space_cal_repo.buffer_pending_rsvp(
            event_id="cev-buf",
            user_id="uid-carol",
            occurrence_at=occ,
            status=status,
            updated_at=at,
            space_id="cs-a",
        )
    assert await env.space_cal_repo.save_event(
        CalendarEvent(
            id="cev-buf",
            calendar_id="cs-a",
            summary="buffered",
            start=start,
            end=start,
            created_by="uid-alice",
        ),
        space_id="cs-a",
    )
    await env.space_cal_repo.flush_pending_rsvps("cev-buf", space_id="cs-a")
    assert await env.space_cal_repo.list_rsvps("cev-buf") == []


async def test_buffered_stamp_past_the_utc_range_is_stamped_on_arrival(
    two_space_calendars,
):
    """A stamp that names an instant before year 1 in UTC
    (``0001-01-01T00:00:00+01:00``) overflows ``astimezone``: the answer
    is still buffered — stamped with its arrival, as for a stamp naming no
    instant — and the flush orders and applies it without raising."""
    env = two_space_calendars
    start = datetime(2026, 9, 3, tzinfo=UTC)
    await env.space_cal_repo.buffer_pending_rsvp(
        event_id="cev-ovf",
        user_id="uid-dave",
        occurrence_at=start.isoformat(),
        status="going",
        updated_at="0001-01-01T00:00:00+01:00",
        space_id="cs-a",
    )
    await env.space_cal_repo.buffer_pending_rsvp(
        event_id="cev-ovf",
        user_id="uid-erin",
        occurrence_at=start.isoformat(),
        status="maybe",
        updated_at="2026-08-01T00:00:00+00:00",
        space_id="cs-a",
    )
    row = await env.db.fetchone(
        "SELECT updated_at FROM pending_federated_rsvps WHERE user_id='uid-dave'"
    )
    assert row is not None
    assert datetime.fromisoformat(row["updated_at"]) > datetime(2026, 12, 1, tzinfo=UTC)
    assert await env.space_cal_repo.save_event(
        CalendarEvent(
            id="cev-ovf",
            calendar_id="cs-a",
            summary="overflow",
            start=start,
            end=start,
            created_by="uid-alice",
        ),
        space_id="cs-a",
    )
    flushed = await env.space_cal_repo.flush_pending_rsvps("cev-ovf", space_id="cs-a")
    assert sorted((r.user_id, r.status) for r in flushed) == [
        ("uid-dave", "going"),
        ("uid-erin", "maybe"),
    ]


async def test_a_series_answer_keeps_its_own_occurrence(env):
    await _seed_space(env, "cs-s")
    start = datetime(2026, 7, 1, 18, tzinfo=UTC)
    second = datetime(2026, 7, 8, 18, tzinfo=UTC).isoformat()
    assert await env.space_cal_repo.save_event(
        CalendarEvent(
            id="cev-s",
            calendar_id="cs-s",
            summary="weekly",
            start=start,
            end=start,
            created_by="uid-alice",
            rrule="FREQ=WEEKLY",
        ),
        space_id="cs-s",
    )
    assert await env.space_cal_repo.upsert_rsvp(
        CalendarRSVP(
            event_id="cev-s",
            user_id="uid-bob",
            status=RSVPStatus.GOING,
            updated_at="2026-06-02T00:00:00",
            occurrence_at=second,
        ),
        space_id="cs-s",
    )
    (row,) = await env.space_cal_repo.list_rsvps("cev-s", occurrence_at=second)
    assert row.occurrence_at == second
    assert (
        await env.space_cal_repo.list_rsvps("cev-s", occurrence_at=start.isoformat())
        == []
    )


# ── A series takes answers for its own dates only (M2) ───────────────────


async def test_a_space_series_answer_for_a_made_up_date_is_not_stored(env):
    """Every writer goes through ``upsert_rsvp``: an answer is stored only
    under a date of the series, spelt as the range read spells it; anything
    else is refused (``False``)."""
    await _seed_space(env, "m2-s")
    start = datetime(2099, 7, 1, 18, tzinfo=UTC)
    await env.space_cal_repo.save_event(
        CalendarEvent(
            id="m2-ev",
            calendar_id="m2-s",
            summary="weekly",
            start=start,
            end=start + timedelta(hours=1),
            created_by="uid-alice",
            rrule="FREQ=WEEKLY",
        ),
        space_id="m2-s",
    )

    def answer(occ: str) -> CalendarRSVP:
        return CalendarRSVP(
            event_id="m2-ev",
            user_id="uid-bob",
            status=RSVPStatus.GOING,
            updated_at="2099-06-01T00:00:00+00:00",
            occurrence_at=occ,
        )

    for bad in ((start + timedelta(days=2)).isoformat(), "2099-07-08", "x" * 100):
        assert not await env.space_cal_repo.upsert_rsvp(answer(bad), space_id="m2-s")
    week2 = start + timedelta(weeks=1)
    plus2 = timezone(timedelta(hours=2))
    # Another spelling of a real date is not that date's key: refused, so
    # one date has one row (the app always sends the range read's key).
    assert not await env.space_cal_repo.upsert_rsvp(
        answer(week2.astimezone(plus2).isoformat()), space_id="m2-s"
    )
    assert await env.space_cal_repo.upsert_rsvp(
        answer(week2.isoformat()), space_id="m2-s"
    )
    rows = await env.space_cal_repo.list_rsvps("m2-ev")
    assert [r.occurrence_at for r in rows] == [week2.isoformat()]
    assert await env.space_cal_repo.remove_rsvp(
        "m2-ev", "uid-bob", occurrence_at=week2.isoformat(), space_id="m2-s"
    )
    assert await env.space_cal_repo.list_rsvps("m2-ev") == []


async def test_a_buffered_answer_is_checked_when_its_series_arrives(env):
    """Late and out of order: an answer that arrived before its event waits
    in the buffer and is checked against the series when the series lands —
    a real date is kept, a made-up one dropped."""
    await _seed_space(env, "m2-b")
    start = datetime(2099, 7, 1, 18, tzinfo=UTC)
    for user_id, occ in (
        ("uid-bob", (start + timedelta(weeks=2)).isoformat()),
        ("uid-carl", (start + timedelta(days=3)).isoformat()),
    ):
        await env.space_cal_repo.buffer_pending_rsvp(
            event_id="m2-late",
            user_id=user_id,
            occurrence_at=occ,
            status=RSVPStatus.GOING,
            updated_at="2099-06-01T00:00:00+00:00",
            space_id="m2-b",
        )
    await env.space_cal_repo.save_event(
        CalendarEvent(
            id="m2-late",
            calendar_id="m2-b",
            summary="weekly",
            start=start,
            end=start + timedelta(hours=1),
            created_by="uid-alice",
            rrule="FREQ=WEEKLY",
        ),
        space_id="m2-b",
    )
    await env.space_cal_repo.flush_pending_rsvps("m2-late", space_id="m2-b")
    rows = await env.space_cal_repo.list_rsvps("m2-late")
    assert [(r.user_id, r.occurrence_at) for r in rows] == [
        ("uid-bob", (start + timedelta(weeks=2)).isoformat())
    ]


async def test_the_buffer_holds_a_bounded_number_per_person(env):
    """At most a handful of buffered answers per person and event: a
    household cannot grow the buffer, or each flush's work, without bound.
    A key already held still takes a newer answer."""
    base = datetime(2099, 7, 1, 18, tzinfo=UTC)
    for i in range(_MAX_BUFFERED_PER_PERSON + 10):
        await env.space_cal_repo.buffer_pending_rsvp(
            event_id="cap-ev",
            user_id="uid-bob",
            occurrence_at=(base + timedelta(weeks=i)).isoformat(),
            status=RSVPStatus.GOING,
            updated_at="2099-06-01T00:00:00+00:00",
            space_id="cap-s",
        )
    await env.space_cal_repo.buffer_pending_rsvp(
        event_id="cap-ev",
        user_id="uid-bob",
        occurrence_at=base.isoformat(),
        status="removed",
        updated_at="2099-06-02T00:00:00+00:00",
        space_id="cap-s",
    )
    rows = await env.db.fetchall(
        "SELECT occurrence_at, status FROM pending_federated_rsvps"
        " WHERE event_id='cap-ev' ORDER BY occurrence_at",
        (),
    )
    assert len(rows) == _MAX_BUFFERED_PER_PERSON
    assert (rows[0]["occurrence_at"], rows[0]["status"]) == (
        base.isoformat(),
        "removed",
    )


async def test_a_refused_buffered_answer_waits_a_day_at_most(env):
    """An answer the series still refuses stays for the next flush — for a
    day after it arrived, then it is dropped."""
    await _seed_space(env, "age-s")
    start = datetime(2099, 7, 1, 18, tzinfo=UTC)
    await env.space_cal_repo.save_event(
        CalendarEvent(
            id="age-ev",
            calendar_id="age-s",
            summary="weekly",
            start=start,
            end=start + timedelta(hours=1),
            created_by="uid-alice",
            rrule="FREQ=WEEKLY;COUNT=2",
        ),
        space_id="age-s",
    )
    for user_id in ("uid-bob", "uid-carl"):
        await env.space_cal_repo.buffer_pending_rsvp(
            event_id="age-ev",
            user_id=user_id,
            occurrence_at=(start + timedelta(weeks=3)).isoformat(),
            status=RSVPStatus.GOING,
            updated_at="2099-06-01T00:00:00+00:00",
            space_id="age-s",
        )
    await env.db.enqueue(
        "UPDATE pending_federated_rsvps SET received_at='2000-01-01 00:00:00'"
        " WHERE user_id='uid-carl'",
        (),
    )
    await env.space_cal_repo.flush_pending_rsvps("age-ev", space_id="age-s")
    rows = await env.db.fetchall(
        "SELECT user_id FROM pending_federated_rsvps WHERE event_id='age-ev'", ()
    )
    assert [r["user_id"] for r in rows] == ["uid-bob"]


async def test_the_buffer_takes_no_date_longer_than_any_instant(env):
    """Whatever path buffers it (an event not here yet, a date not in the
    series yet), an ``occurrence_at`` longer than any ISO instant is no
    date and is not buffered."""
    for occ in ("x" * 100_000, "2099-07-01T18:00:00+00:00"):
        await env.space_cal_repo.buffer_pending_rsvp(
            event_id="len-ev",
            user_id="uid-bob",
            occurrence_at=occ,
            status=RSVPStatus.GOING,
            updated_at="2099-06-01T00:00:00+00:00",
            space_id="len-s",
        )
    rows = await env.db.fetchall(
        "SELECT occurrence_at FROM pending_federated_rsvps WHERE event_id='len-ev'",
        (),
    )
    assert [r["occurrence_at"] for r in rows] == ["2099-07-01T18:00:00+00:00"]


# ── The buffer keys one instant once; the flush keeps the newer answer ─────

_PLUS2 = timezone(timedelta(hours=2))


async def _buffer(env, occ: str, status: str, stamp: str, *, event_id: str) -> None:
    await env.space_cal_repo.buffer_pending_rsvp(
        event_id=event_id,
        user_id="uid-bob",
        occurrence_at=occ,
        status=status,
        updated_at=stamp,
        space_id="key-s",
    )


async def _buffered(env, event_id: str) -> list[tuple[str, str]]:
    rows = await env.db.fetchall(
        "SELECT occurrence_at, status FROM pending_federated_rsvps"
        " WHERE event_id=? ORDER BY occurrence_at",
        (event_id,),
    )
    return [(r["occurrence_at"], r["status"]) for r in rows]


async def _weekly(
    env, event_id: str, start: datetime, *, tz: str = "UTC"
) -> CalendarEvent:
    await _seed_space(env, "key-s")
    await env.space_cal_repo.save_event(
        CalendarEvent(
            id=event_id,
            calendar_id="key-s",
            summary="weekly",
            start=start,
            end=start + timedelta(hours=1),
            created_by="uid-alice",
            rrule="FREQ=WEEKLY",
            tz=tz,
        ),
        space_id="key-s",
    )
    held = await env.space_cal_repo.get_event(event_id)
    assert held is not None
    return held[1]


async def test_a_withdrawal_spelt_otherwise_clears_the_buffered_answer(env):
    """One instant is one buffer key: a withdrawal spelt with milliseconds or
    in another offset clears (drop) or replaces (buffered ``removed``) the
    answer it withdraws."""
    week2 = datetime(2099, 7, 8, 18, tzinfo=UTC)
    await _buffer(
        env,
        "2099-07-08T18:00:00.000+00:00",
        RSVPStatus.GOING,
        "2026-11-01T00:00:00+00:00",
        event_id="key-a",
    )
    await env.space_cal_repo.drop_pending_rsvp(
        event_id="key-a",
        user_id="uid-bob",
        occurrence_at=week2.astimezone(_PLUS2).isoformat(),
        space_id="key-s",
        updated_at="2026-11-01T00:00:01+00:00",
    )
    assert await _buffered(env, "key-a") == []

    await _buffer(
        env,
        "2099-07-08T18:00:00.000+00:00",
        RSVPStatus.GOING,
        "2026-11-01T00:00:00+00:00",
        event_id="key-b",
    )
    await _buffer(
        env,
        week2.astimezone(_PLUS2).isoformat(),
        "removed",
        "2026-11-02T00:00:00+00:00",
        event_id="key-b",
    )
    assert [status for _occ, status in await _buffered(env, "key-b")] == ["removed"]
    # A string that names no instant is kept as it is (the flush refuses it).
    await _buffer(env, "soon", RSVPStatus.GOING, "", event_id="key-c")
    assert await _buffered(env, "key-c") == [("soon", RSVPStatus.GOING)]


async def test_a_buffered_answer_lands_under_the_series_own_spelling(env):
    """However the buffered answer spelt its date, the flush stores it under
    the series' own spelling of that date (``series_answer_key``)."""
    start = datetime(2099, 7, 1, 18, tzinfo=UTC)
    series = await _weekly(env, "key-d", start, tz="Europe/Berlin")
    week2 = start + timedelta(weeks=1)
    own = series_answer_key(series, week2.isoformat())
    spelt = week2.astimezone(_PLUS2).isoformat(timespec="milliseconds")
    assert own is not None and spelt != own
    await _buffer(
        env,
        spelt,
        RSVPStatus.GOING,
        "2026-11-01T00:00:00+00:00",
        event_id="key-d",
    )
    await env.space_cal_repo.flush_pending_rsvps("key-d", space_id="key-s")
    rows = await env.space_cal_repo.list_rsvps("key-d")
    assert [(r.user_id, r.occurrence_at) for r in rows] == [("uid-bob", own)]
    assert await _buffered(env, "key-d") == []


async def test_the_flush_never_overwrites_a_newer_stored_answer(env):
    """Sync stored a newer answer before the flush: the older buffered
    answer (or withdrawal) is dropped, not applied. A newer one still wins;
    a buffered stamp that is missing or unparsable counts as the row's
    arrival — newer than the stored answer here."""
    start = datetime(2099, 7, 1, 18, tzinfo=UTC)
    await _weekly(env, "key-e", start)
    dates = [(start + timedelta(weeks=i)).isoformat() for i in range(5)]
    for occ in dates:
        assert await env.space_cal_repo.upsert_rsvp(
            CalendarRSVP(
                event_id="key-e",
                user_id="uid-bob",
                status=RSVPStatus.GOING,
                updated_at="2026-11-10T12:00:00+00:00",
                occurrence_at=occ,
            ),
            space_id="key-s",
        )
    buffered = [
        (dates[0], RSVPStatus.DECLINED, "2026-11-09T12:00:00+00:00"),  # older
        (dates[1], "removed", "2026-11-10T13:00:00+02:00"),  # older instant
        (dates[2], RSVPStatus.DECLINED, ""),  # unstamped
        (dates[3], RSVPStatus.DECLINED, "not a time"),  # unparsable
        (dates[4], RSVPStatus.MAYBE, "2026-11-10 12:00:01"),  # newer, naive UTC
    ]
    for occ, status, stamp in buffered:
        await _buffer(env, occ, status, stamp, event_id="key-e")
    await env.space_cal_repo.flush_pending_rsvps("key-e", space_id="key-s")
    rows = await env.space_cal_repo.list_rsvps("key-e")
    assert [(r.occurrence_at, r.status) for r in rows] == [
        (dates[0], RSVPStatus.GOING),
        (dates[1], RSVPStatus.GOING),
        (dates[2], RSVPStatus.DECLINED),
        (dates[3], RSVPStatus.DECLINED),
        (dates[4], RSVPStatus.MAYBE),
    ]
    assert await _buffered(env, "key-e") == []


async def test_a_newer_buffered_withdrawal_still_clears_a_stored_answer(env):
    """The stamp guard keeps a newer buffered withdrawal working, also on a
    one-off event (whose key is its start, however the buffer spelt it)."""
    await _seed_space(env, "key-s")
    start = datetime(2099, 7, 1, 18, tzinfo=UTC)
    await env.space_cal_repo.save_event(
        CalendarEvent(
            id="key-f",
            calendar_id="key-s",
            summary="once",
            start=start,
            end=start + timedelta(hours=1),
            created_by="uid-alice",
        ),
        space_id="key-s",
    )
    await env.space_cal_repo.upsert_rsvp(
        CalendarRSVP(
            event_id="key-f",
            user_id="uid-bob",
            status=RSVPStatus.GOING,
            updated_at="2026-11-10 12:00:00",
            occurrence_at=start.isoformat(),
        ),
        space_id="key-s",
    )
    await _buffer(
        env,
        start.astimezone(_PLUS2).isoformat(),
        "removed",
        "2026-11-10T12:00:01+00:00",
        event_id="key-f",
    )
    await env.space_cal_repo.flush_pending_rsvps("key-f", space_id="key-s")
    assert await env.space_cal_repo.list_rsvps("key-f") == []


async def test_the_flush_stamp_guard_edges(env):
    """Equal stamps let the buffered answer apply; a stored stamp past the
    clock-skew limit counts as none, so the buffered answer applies; and a
    live withdrawal also clears a row buffered under its raw spelling before
    keys were instants."""
    start = datetime(2099, 7, 1, 18, tzinfo=UTC)
    await _weekly(env, "key-g", start)
    dates = [(start + timedelta(weeks=i)).isoformat() for i in range(2)]
    far_future = (datetime.now(UTC) + timedelta(days=30)).isoformat()
    assert await env.space_cal_repo.upsert_rsvp(
        CalendarRSVP(
            event_id="key-g",
            user_id="uid-bob",
            status=RSVPStatus.GOING,
            updated_at="2026-11-10T12:00:00+00:00",
            occurrence_at=dates[0],
        ),
        space_id="key-s",
    )
    # A stamp past the limit is never written now (stamped on arrival);
    # one stored before that is read as none.
    await env.db.enqueue(
        "INSERT INTO space_calendar_rsvps(event_id, user_id, occurrence_at,"
        " status, updated_at) VALUES(?,?,?,?,?)",
        ("key-g", "uid-bob", dates[1], RSVPStatus.GOING, far_future),
    )
    await _buffer(
        env, dates[0], RSVPStatus.MAYBE, "2026-11-10 12:00:00", event_id="key-g"
    )
    await _buffer(
        env, dates[1], RSVPStatus.DECLINED, "2026-11-01T00:00:00Z", event_id="key-g"
    )
    await env.space_cal_repo.flush_pending_rsvps("key-g", space_id="key-s")
    rows = await env.space_cal_repo.list_rsvps("key-g")
    assert [(r.occurrence_at, r.status) for r in rows] == [
        (dates[0], RSVPStatus.MAYBE),
        (dates[1], RSVPStatus.DECLINED),
    ]

    # A row buffered before keys were instants, under its raw spelling.
    raw = "2099-07-08T20:00:00+02:00"
    await env.db.enqueue(
        "INSERT INTO pending_federated_rsvps(event_id, user_id, occurrence_at,"
        " status, updated_at, space_id) VALUES(?,?,?,?,?,?)",
        ("key-h", "uid-bob", raw, RSVPStatus.GOING, "", "key-s"),
    )
    await env.space_cal_repo.drop_pending_rsvp(
        event_id="key-h",
        user_id="uid-bob",
        occurrence_at=raw,
        space_id="key-s",
        updated_at="2026-11-01T00:00:00+00:00",
    )
    assert await _buffered(env, "key-h") == []


async def test_a_buffered_stamp_is_stored_as_one_utc_instant(env):
    """The buffer keeps a stamp as a UTC instant, never the sender's
    spelling: no unbounded string (a 200 KB stamp was buffered as sent),
    and one sort order for the flush. A stamp naming no instant is kept
    as its arrival."""
    for event_id, stamp in (
        ("stamp-a", "2026-11-20T14:00:00+02:00"),
        ("stamp-b", "2026-11-20 12:00:00"),
        ("stamp-c", "2026-11-20T12:00:00+00:00" + "x" * 200_000),
        ("stamp-d", ""),
    ):
        await _buffer(
            env, "2099-07-01T18:00:00+00:00", "going", stamp, event_id=event_id
        )
    rows = await env.db.fetchall(
        "SELECT event_id, updated_at FROM pending_federated_rsvps"
        " WHERE event_id LIKE 'stamp-%' ORDER BY event_id",
        (),
    )
    got = [(r["event_id"], r["updated_at"]) for r in rows]
    assert got[:2] == [
        ("stamp-a", "2026-11-20T12:00:00+00:00"),
        ("stamp-b", "2026-11-20T12:00:00+00:00"),
    ]
    for _event_id, stamp in got[2:]:
        arrived = datetime.fromisoformat(stamp)
        assert arrived.utcoffset() == timedelta(0)
        assert arrived > datetime(2026, 12, 1, tzinfo=UTC)


async def test_an_older_answer_never_outlives_a_newer_withdrawal_spelt_otherwise(env):
    """A one-off event moved: ``going`` (12:00Z, spelt ``14:00+02:00``)
    waited under the old start, ``removed`` (13:00Z) under the new one.
    Both are the event's one answer; the flush applies them oldest instant
    first, so the withdrawal wins — sorting the raw strings applied
    ``going`` last and resurrected it."""
    await _seed_space(env, "key-s")
    old_start = datetime(2099, 7, 1, 18, tzinfo=UTC)
    new_start = old_start + timedelta(days=1)
    await _buffer(
        env,
        old_start.isoformat(),
        RSVPStatus.GOING,
        "2026-11-20T14:00:00+02:00",
        event_id="key-m",
    )
    await _buffer(
        env,
        new_start.isoformat(),
        "removed",
        "2026-11-20T13:00:00+00:00",
        event_id="key-m",
    )
    await env.space_cal_repo.save_event(
        CalendarEvent(
            id="key-m",
            calendar_id="key-s",
            summary="moved once",
            start=new_start,
            end=new_start + timedelta(hours=1),
            created_by="uid-alice",
        ),
        space_id="key-s",
    )
    await env.space_cal_repo.flush_pending_rsvps("key-m", space_id="key-s")
    assert await env.space_cal_repo.list_rsvps("key-m") == []
    assert await _buffered(env, "key-m") == []


async def test_a_deprovisioned_persons_feed_token_stops_resolving(env):
    """Fable 4: a calendar feed link outlived its owner's deprovision."""
    sid = await _seed_space(env, "sp-feed-gone")
    await env.space_cal_repo.upsert_feed_token(
        user_id="uid-alice", space_id=sid, token="feed-gone"
    )
    await env.db.enqueue(
        "UPDATE users SET state='inactive', deleted_at='2026-12-01' WHERE user_id='uid-alice'"
    )
    assert await env.space_cal_repo.get_user_for_feed_token("feed-gone") is None


# ── One last-writer-wins rule on every answer write (live, buffer, flush) ──


async def _one_off(env, event_id: str, start: datetime) -> None:
    await _seed_space(env, "lww-s")
    assert await env.space_cal_repo.save_event(
        CalendarEvent(
            id=event_id,
            calendar_id="lww-s",
            summary="once",
            start=start,
            end=start + timedelta(hours=1),
            created_by="uid-alice",
        ),
        space_id="lww-s",
    )


def _lww_answer(
    event_id: str, status: str, stamp: str | None, occ: str
) -> CalendarRSVP:
    return CalendarRSVP(
        event_id=event_id,
        user_id="uid-bob",
        status=status,
        updated_at=stamp,  # type: ignore[arg-type]
        occurrence_at=occ,
    )


async def test_a_delayed_older_space_answer_never_overwrites_a_newer_one(env):
    """Answers apply by their sender's stamp, not by arrival: an older one
    that arrives late is STALE and changes nothing; an equal one applies."""
    start = datetime(2099, 7, 1, 18, tzinfo=UTC)
    await _one_off(env, "lww-1", start)
    occ = start.isoformat()
    repo = env.space_cal_repo
    newer = "2026-11-10T12:00:00+00:00"
    assert (
        await repo.upsert_rsvp(
            _lww_answer("lww-1", "going", newer, occ), space_id="lww-s"
        )
        is RsvpWrite.STORED
    )
    for stamp in ("2026-11-10T11:59:59+00:00", "2026-11-10T13:59:59+02:00"):
        got = await repo.upsert_rsvp(
            _lww_answer("lww-1", "declined", stamp, occ), space_id="lww-s"
        )
        assert got is RsvpWrite.STALE, stamp
        assert not got
    assert [r.status for r in await repo.list_rsvps("lww-1")] == ["going"]
    # Equal stamps apply; the stored stamp is one UTC instant.
    assert await repo.upsert_rsvp(
        _lww_answer("lww-1", "maybe", "2026-11-10 12:00:00", occ), space_id="lww-s"
    )
    (row,) = await repo.list_rsvps("lww-1")
    assert (row.status, row.updated_at) == ("maybe", newer)
    # A withdrawal is an answer too: an older one removes nothing.
    assert not await repo.remove_rsvp(
        "lww-1",
        "uid-bob",
        occurrence_at=occ,
        space_id="lww-s",
        updated_at="2026-11-10T11:00:00+00:00",
    )
    assert [r.status for r in await repo.list_rsvps("lww-1")] == ["maybe"]
    assert await repo.remove_rsvp(
        "lww-1",
        "uid-bob",
        occurrence_at=occ,
        space_id="lww-s",
        updated_at="2026-11-10T12:00:01+00:00",
    )
    assert await repo.list_rsvps("lww-1") == []
    # Refused by the event (another space, no such event) is REFUSED.
    assert (
        await repo.upsert_rsvp(
            _lww_answer("lww-1", "going", newer, occ), space_id="other"
        )
        is RsvpWrite.REFUSED
    )


async def test_an_answer_without_a_usable_stamp_counts_as_its_arrival(env):
    """A stamp naming no instant — missing, unreadable, or more than the
    ±300 s skew limit ahead — is the answer's arrival here: stored so, and
    compared so (it overrides an answer stamped before it arrived, and an
    answer stamped after it overrides it)."""
    start = datetime(2099, 7, 1, 18, tzinfo=UTC)
    await _one_off(env, "lww-2", start)
    repo = env.space_cal_repo
    occ = start.isoformat()
    before = datetime.now(UTC)
    ahead = (before + timedelta(seconds=301)).isoformat()
    assert await repo.upsert_rsvp(
        _lww_answer("lww-2", "going", "2026-11-10T12:00:00+00:00", occ),
        space_id="lww-s",
    )
    for status, stamp in (("maybe", "not a time"), ("declined", ""), ("going", ahead)):
        assert await repo.upsert_rsvp(
            _lww_answer("lww-2", status, stamp, occ), space_id="lww-s"
        )
        (row,) = await repo.list_rsvps("lww-2")
        assert row.status == status
        arrived = datetime.fromisoformat(row.updated_at)
        assert before <= arrived <= datetime.now(UTC)
    after = (datetime.now(UTC) + timedelta(seconds=1)).isoformat()
    assert await repo.upsert_rsvp(
        _lww_answer("lww-2", "maybe", after, occ), space_id="lww-s"
    )


async def test_a_delayed_older_invite_answer_never_overwrites_a_newer_one(env):
    """The personal-invite answers take the same rule."""
    await env.cal_repo.save_calendar(
        Calendar(id="c1", name="Anna", color="#abc", owner_username="alice")
    )
    now = datetime.now(UTC)
    await env.cal_repo.save_event(
        CalendarEvent(
            id="evt-1",
            calendar_id="c1",
            summary="P",
            start=now,
            end=now,
            created_by="uid-alice",
        )
    )
    occ = now.isoformat()
    repo = env.cal_repo
    assert await repo.upsert_rsvp(
        _lww_answer("evt-1", "accepted", "2026-11-10T12:00:00+00:00", occ)
    )
    assert not await repo.upsert_rsvp(
        _lww_answer("evt-1", "declined", "2026-11-10T11:00:00+00:00", occ)
    )
    assert [r.status for r in await repo.list_rsvps("evt-1")] == ["accepted"]
    assert not await repo.remove_rsvp(
        "evt-1", "uid-bob", updated_at="2026-11-10T11:00:00+00:00"
    )
    assert [r.status for r in await repo.list_rsvps("evt-1")] == ["accepted"]
    assert await repo.remove_rsvp(
        "evt-1", "uid-bob", updated_at="2026-11-10T12:00:01+00:00"
    )
    assert await repo.list_rsvps("evt-1") == []


async def test_a_delayed_older_buffered_answer_never_overwrites_a_newer_one(env):
    """The buffer upsert takes the rule too: within one key, an older
    answer arriving after a newer one is not kept."""
    start = datetime(2099, 7, 1, 18, tzinfo=UTC)
    await _seed_space(env, "key-s")
    await _buffer(
        env, start.isoformat(), "going", "2026-11-10T12:00:00+00:00", event_id="lww-3"
    )
    await _buffer(
        env, start.isoformat(), "removed", "2026-11-10T11:00:00+00:00", event_id="lww-3"
    )
    assert await _buffered(env, "lww-3") == [(start.isoformat(), "going")]
    await _buffer(
        env, start.isoformat(), "maybe", "2026-11-10T12:00:00+00:00", event_id="lww-3"
    )
    assert await _buffered(env, "lww-3") == [(start.isoformat(), "maybe")]
    # No usable stamp: its arrival, newer than every stamp above.
    await _buffer(env, start.isoformat(), "declined", "", event_id="lww-3")
    assert await _buffered(env, "lww-3") == [(start.isoformat(), "declined")]


async def test_a_live_answer_drops_only_older_buffered_rows(env):
    """What waits in the buffer under a key goes when a live answer or
    withdrawal for it is not older; a newer buffered one stays for its
    flush."""
    start = datetime(2099, 7, 1, 18, tzinfo=UTC)
    await _seed_space(env, "key-s")
    await _buffer(
        env, start.isoformat(), "going", "2026-11-10T12:00:00+00:00", event_id="lww-4"
    )
    await env.space_cal_repo.drop_pending_rsvp(
        event_id="lww-4",
        user_id="uid-bob",
        occurrence_at=start.isoformat(),
        space_id="key-s",
        updated_at="2026-11-10T11:00:00+00:00",
    )
    assert await _buffered(env, "lww-4") == [(start.isoformat(), "going")]
    await env.space_cal_repo.drop_pending_rsvp(
        event_id="lww-4",
        user_id="uid-bob",
        occurrence_at=start.isoformat(),
        space_id="key-s",
        updated_at="2026-11-10T14:00:00+02:00",
    )
    assert await _buffered(env, "lww-4") == []


async def test_a_live_answer_landing_mid_flush_is_never_overwritten(env):
    """5a: the flush read the buffer, then a newer live answer landed before
    the flush wrote its older buffered one. The stamp is checked inside the
    write's own transaction, so the newer live answer stays and the
    buffered row goes."""
    start = datetime(2099, 7, 1, 18, tzinfo=UTC)
    await _one_off(env, "lww-5", start)
    occ = start.isoformat()
    repo = env.space_cal_repo
    await repo.buffer_pending_rsvp(
        event_id="lww-5",
        user_id="uid-bob",
        occurrence_at=occ,
        status="declined",
        updated_at="2026-11-10T11:00:00+00:00",
        space_id="lww-s",
    )
    read = repo.get_event
    calls = 0

    async def live_answer_lands(event_id):
        # The flush's second read (inside upsert_rsvp, before its write):
        # the live answer lands now.
        nonlocal calls
        calls += 1
        if calls == 2:
            assert await read_and_write()
        return await read(event_id)

    async def read_and_write():
        repo.get_event = read
        try:
            return await repo.upsert_rsvp(
                _lww_answer("lww-5", "going", "2026-11-10T12:00:00+00:00", occ),
                space_id="lww-s",
            )
        finally:
            repo.get_event = live_answer_lands

    repo.get_event = live_answer_lands
    try:
        assert await repo.flush_pending_rsvps("lww-5", space_id="lww-s") == []
    finally:
        repo.get_event = read
    assert [r.status for r in await repo.list_rsvps("lww-5")] == ["going"]
    assert await _buffered(env, "lww-5") == []
