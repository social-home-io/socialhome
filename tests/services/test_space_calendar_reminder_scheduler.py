"""Tests for :class:`SpaceCalendarReminderScheduler` (Phase D)."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta

import pytest

from socialhome.crypto import derive_instance_id, generate_identity_keypair
from socialhome.db.database import AsyncDatabase
from socialhome.domain.calendar import (
    MAX_REMINDER_MINUTES,
    MAX_REMINDERS_PER_OCCURRENCE,
)
from socialhome.domain.events import EventReminderDue
from socialhome.infrastructure.event_bus import EventBus
from socialhome.repositories.calendar_repo import SqliteSpaceCalendarRepo
from socialhome.repositories.space_repo import SqliteSpaceRepo
from socialhome.services.calendar_service import SpaceCalendarService
from socialhome.services.space_calendar_reminder_scheduler import (
    SpaceCalendarReminderScheduler,
)


@pytest.fixture
async def env(tmp_dir):
    kp = generate_identity_keypair()
    iid = derive_instance_id(kp.public_key)
    db = AsyncDatabase(tmp_dir / "test.db", batch_timeout_ms=10)
    await db.startup()
    await db.enqueue(
        "INSERT INTO instance_identity(instance_id, identity_private_key,"
        " identity_public_key, routing_secret) VALUES(?,?,?,?)",
        (iid, kp.private_key.hex(), kp.public_key.hex(), "aa" * 32),
    )
    await db.enqueue(
        "INSERT INTO users(username, user_id, display_name) VALUES(?,?,?)",
        ("alice", "uid-alice", "Alice"),
    )
    await db.enqueue(
        """INSERT INTO spaces(
            id, name, owner_instance_id, owner_username, identity_public_key,
            config_sequence, space_type, join_mode
        ) VALUES(?,?,?,?,?,0,'private','invite_only')""",
        ("sp-rem", "Reminder space", iid, "alice", kp.public_key.hex()),
    )
    bus = EventBus()
    repo = SqliteSpaceCalendarRepo(db)
    svc = SpaceCalendarService(repo, bus)
    svc.attach_space_repo(SqliteSpaceRepo(db))
    sched = SpaceCalendarReminderScheduler(
        calendar_repo=repo,
        bus=bus,
    )

    class E:
        pass

    e = E()
    e.db = db
    e.bus = bus
    e.repo = repo
    e.svc = svc
    e.sched = sched
    yield e
    await db.shutdown()


async def test_add_reminder_persists(env):
    now = datetime(2030, 6, 1, 18, 0, tzinfo=UTC)
    event = await env.svc.create_event(
        space_id="sp-rem",
        summary="Concert",
        start=now.isoformat(),
        end=(now + timedelta(hours=2)).isoformat(),
        created_by="uid-alice",
    )
    reminder = await env.svc.add_reminder(
        event_id=event.id,
        user_id="uid-alice",
        minutes_before=60,
    )
    assert reminder.minutes_before == 60
    rems = await env.svc.list_reminders(
        event_id=event.id,
        user_id="uid-alice",
    )
    assert len(rems) == 1


async def test_remove_reminder_clears(env):
    now = datetime(2030, 6, 1, tzinfo=UTC)
    event = await env.svc.create_event(
        space_id="sp-rem",
        summary="Concert",
        start=now.isoformat(),
        end=now.isoformat(),
        created_by="uid-alice",
    )
    await env.svc.add_reminder(
        event_id=event.id,
        user_id="uid-alice",
        minutes_before=60,
    )
    await env.svc.remove_reminder(
        event_id=event.id,
        user_id="uid-alice",
        minutes_before=60,
    )
    rems = await env.svc.list_reminders(
        event_id=event.id,
        user_id="uid-alice",
    )
    assert rems == []


async def test_negative_minutes_rejected(env):
    now = datetime(2030, 7, 1, tzinfo=UTC)
    event = await env.svc.create_event(
        space_id="sp-rem",
        summary="Trip",
        start=now.isoformat(),
        end=now.isoformat(),
        created_by="uid-alice",
    )
    with pytest.raises(ValueError, match="minutes_before"):
        await env.svc.add_reminder(
            event_id=event.id,
            user_id="uid-alice",
            minutes_before=-1,
        )


async def test_minutes_before_is_at_most_a_year(env):
    now = datetime(2030, 7, 1, tzinfo=UTC)
    event = await env.svc.create_event(
        space_id="sp-rem",
        summary="Trip",
        start=now.isoformat(),
        end=now.isoformat(),
        created_by="uid-alice",
    )
    for bad in (MAX_REMINDER_MINUTES + 1, 10**20):
        with pytest.raises(ValueError, match="minutes_before"):
            await env.svc.add_reminder(
                event_id=event.id, user_id="uid-alice", minutes_before=bad
            )
    ok = await env.svc.add_reminder(
        event_id=event.id, user_id="uid-alice", minutes_before=MAX_REMINDER_MINUTES
    )
    assert ok.minutes_before == MAX_REMINDER_MINUTES
    # Removing an offset no reminder can have is a no-op.
    await env.svc.remove_reminder(
        event_id=event.id, user_id="uid-alice", minutes_before=10**20
    )
    assert (
        len(await env.svc.list_reminders(event_id=event.id, user_id="uid-alice")) == 1
    )


async def test_reminders_per_occurrence_are_capped(env):
    now = datetime(2030, 7, 2, tzinfo=UTC)
    event = await env.svc.create_event(
        space_id="sp-rem",
        summary="Trip",
        start=now.isoformat(),
        end=now.isoformat(),
        created_by="uid-alice",
    )
    for m in range(MAX_REMINDERS_PER_OCCURRENCE):
        await env.svc.add_reminder(
            event_id=event.id, user_id="uid-alice", minutes_before=m
        )
    with pytest.raises(ValueError, match="reminders"):
        await env.svc.add_reminder(
            event_id=event.id, user_id="uid-alice", minutes_before=999
        )
    # A held offset is still updated.
    await env.svc.add_reminder(event_id=event.id, user_id="uid-alice", minutes_before=3)
    rems = await env.svc.list_reminders(event_id=event.id, user_id="uid-alice")
    assert sorted(r.minutes_before for r in rems) == list(
        range(MAX_REMINDERS_PER_OCCURRENCE)
    )


async def test_scheduler_fires_due_reminder(env):
    """A reminder whose fire_at is in the past triggers EventReminderDue."""
    past = datetime.now(UTC) - timedelta(minutes=5)
    event = await env.svc.create_event(
        space_id="sp-rem",
        summary="Already started",
        start=past.isoformat(),
        end=(past + timedelta(minutes=30)).isoformat(),
        created_by="uid-alice",
    )
    # Add a reminder for "10 min before" — fire_at = past-10 min, which
    # is well in the past so it's due immediately.
    await env.svc.add_reminder(
        event_id=event.id,
        user_id="uid-alice",
        minutes_before=10,
    )
    received: list[EventReminderDue] = []

    async def _capture(evt):
        received.append(evt)

    env.bus.subscribe(EventReminderDue, _capture)
    fired = await env.sched.tick_once()
    assert fired == 1
    assert len(received) == 1
    assert received[0].user_id == "uid-alice"
    assert received[0].summary == "Already started"


async def test_scheduler_skips_already_sent(env):
    """A reminder marked sent doesn't fire again."""
    past = datetime.now(UTC) - timedelta(minutes=5)
    event = await env.svc.create_event(
        space_id="sp-rem",
        summary="Started",
        start=past.isoformat(),
        end=past.isoformat(),
        created_by="uid-alice",
    )
    await env.svc.add_reminder(
        event_id=event.id,
        user_id="uid-alice",
        minutes_before=10,
    )
    await env.sched.tick_once()
    received: list = []
    env.bus.subscribe(EventReminderDue, lambda e: received.append(e))
    # Second tick — nothing due.
    fired = await env.sched.tick_once()
    assert fired == 0
    assert received == []


async def test_scheduler_skips_future_reminder(env):
    """A reminder whose fire_at is in the future is left alone."""
    future = datetime.now(UTC) + timedelta(hours=2)
    event = await env.svc.create_event(
        space_id="sp-rem",
        summary="Later",
        start=future.isoformat(),
        end=future.isoformat(),
        created_by="uid-alice",
    )
    await env.svc.add_reminder(
        event_id=event.id,
        user_id="uid-alice",
        minutes_before=30,
    )
    fired = await env.sched.tick_once()
    assert fired == 0


async def _buffer_row(env, user_id: str, received_at: str) -> None:
    """A buffered answer for an event that never arrived, received at
    ``received_at`` (SQLite ``datetime('now')`` shape)."""
    await env.db.enqueue(
        "INSERT INTO pending_federated_rsvps(event_id, user_id, occurrence_at,"
        " status, updated_at, space_id, received_at) VALUES(?,?,?,?,?,?,?)",
        (
            "ev-never",
            user_id,
            "2030-06-01T18:00:00+00:00",
            "going",
            "2030-05-01T00:00:00+00:00",
            "sp-rem",
            received_at,
        ),
    )


async def _buffered_users(env) -> list[str]:
    rows = await env.db.fetchall(
        "SELECT user_id FROM pending_federated_rsvps ORDER BY user_id", ()
    )
    return [r["user_id"] for r in rows]


async def test_buffer_clean_up_drops_answers_a_week_old(env):
    """An answer buffered for an event that never arrives is dropped after a
    week — and one received later the same day as the cut-off stays (the
    cut-off is compared in the column's own ``YYYY-MM-DD HH:MM:SS`` shape)."""
    now = datetime(2030, 6, 8, 12, 0, tzinfo=UTC)
    await _buffer_row(env, "uid-old", "2030-06-01 11:00:00")  # 7 d 1 h
    await _buffer_row(env, "uid-new", "2030-06-01 13:00:00")  # 6 d 23 h
    assert await env.sched.gc_buffer_if_due(now=now) == 1
    assert await _buffered_users(env) == ["uid-new"]


async def test_buffer_clean_up_runs_at_most_once_an_hour(env):
    now = datetime(2030, 6, 8, 12, 0, tzinfo=UTC)
    assert await env.sched.gc_buffer_if_due(now=now) == 0
    await _buffer_row(env, "uid-old", "2030-05-01 00:00:00")
    # Within the hour: not run again.
    assert await env.sched.gc_buffer_if_due(now=now + timedelta(minutes=59)) == 0
    assert await _buffered_users(env) == ["uid-old"]
    assert await env.sched.gc_buffer_if_due(now=now + timedelta(hours=1)) == 1
    assert await _buffered_users(env) == []


async def test_a_failing_buffer_clean_up_does_not_stop_reminders():
    """The loop runs the clean-up after each tick; when it raises, the loop
    logs it and keeps ticking reminders."""

    class Repo:
        def __init__(self) -> None:
            self.ticks = 0
            self.gc_calls = 0

        async def list_due_reminders(self, **_kw):
            self.ticks += 1
            return []

        async def gc_pending_rsvps(self, **_kw) -> int:
            self.gc_calls += 1
            raise RuntimeError("disk gone")

    repo = Repo()
    sched = SpaceCalendarReminderScheduler(
        calendar_repo=repo,  # type: ignore[arg-type]
        bus=EventBus(),
        interval_seconds=0,
        gc_every=timedelta(0),
    )
    await sched.start()
    for _ in range(200):
        if repo.ticks >= 3:
            break
        await asyncio.sleep(0.01)
    await sched.stop()
    assert repo.ticks >= 3
    assert repo.gc_calls >= 2
