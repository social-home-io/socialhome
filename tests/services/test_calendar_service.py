"""Tests for socialhome.services.calendar_service."""

from __future__ import annotations

import sqlite3
import uuid
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from socialhome.crypto import derive_instance_id, generate_identity_keypair
from socialhome.db.database import AsyncDatabase
from socialhome.domain.calendar import (
    CalendarEvent,
    CalendarEventCreate,
    CalendarRSVP,
    RsvpPastError,
    RSVPStatus,
    RsvpWrite,
)
from socialhome.domain.errors import (
    InvalidMediaRefError,
    InviteAnswerNeedsGuardianError,
    InviteAnswerRefusedError,
    InviteNeedsGuardianError,
    NotFoundError,
)
from socialhome.domain.events import (
    CalendarEventCreated,
    CalendarEventDeleted,
    CalendarEventUpdated,
    CalendarInviteAnswersChanged,
)
from socialhome.domain.federation import FederationEventType
from socialhome.domain.space import (
    ContentAction,
    ContentQueuedForReview,
    ModerationStatus,
    ModerationTargetGoneError,
)
from socialhome.federation.owner_bound_id import (
    SPACE_CALENDAR_EVENT_KIND,
    SPACE_POST_KIND,
    OwnerBinding,
    check_owner_bound_id,
)
from socialhome.infrastructure.event_bus import EventBus
from socialhome.repositories.calendar_repo import (
    SqliteCalendarRepo,
    SqliteSpaceCalendarRepo,
)
from socialhome.repositories.media_reference_repo import SqliteMediaReferenceRepo
from socialhome.repositories.space_repo import SqliteSpaceRepo
from socialhome.repositories.user_repo import SqliteUserRepo
from socialhome.services import calendar_service as calendar_service_module
from socialhome.services.calendar_service import (
    CalendarModerationHandler,
    CalendarService,
)
from socialhome.services.media_ref_guard import MediaRefGuard
from socialhome.services.moderation_release import release_scope
from socialhome.services.space_moderation_service import SpaceModerationService
from tests.space_media_items import expected_urls

# Event seeds are anchored in the near future so the service's
# past-occurrence RSVP lock (``cannot RSVP to an occurrence that has
# already ended``) never trips once the wall clock advances — a fixed
# calendar literal silently rots into the past and flakes the suite on
# that date. Each test runs against its own isolated env, so a single
# shared anchor is safe; within-test offsets stay relative to it.
_SEED = (datetime.now(UTC) + timedelta(days=30)).replace(
    hour=9, minute=0, second=0, microsecond=0
)


@pytest.fixture
async def env(tmp_dir):
    """Env with calendar repos and service over a real SQLite database."""
    kp = generate_identity_keypair()
    iid = derive_instance_id(kp.public_key)
    db = AsyncDatabase(tmp_dir / "test.db", batch_timeout_ms=10)
    await db.startup()
    await db.enqueue(
        "INSERT INTO instance_identity(instance_id, identity_private_key,"
        " identity_public_key, routing_secret) VALUES(?,?,?,?)",
        (iid, kp.private_key.hex(), kp.public_key.hex(), "aa" * 32),
    )

    class Env:
        pass

    e = Env()
    e.db = db
    e.iid = iid
    e.cal_repo = SqliteCalendarRepo(db)
    e.space_cal_repo = SqliteSpaceCalendarRepo(db)
    e.cal_svc = CalendarService(e.cal_repo)
    yield e
    await db.shutdown()


async def test_get_event_or_series_resolves_an_occurrence_id_to_its_series(env):
    """The id a range read gives a later occurrence of a series names the
    series; a one-off event's ``@`` id, a malformed suffix and an unknown
    id are not found."""
    await env.db.enqueue(
        "INSERT INTO users(username, user_id, display_name) VALUES(?,?,?)",
        ("anna", "uid-anna", "Anna"),
    )
    cal = await env.cal_svc.create_calendar(name="Home", owner_username="anna")
    start = datetime(2027, 3, 1, 18, tzinfo=UTC)
    series = await env.cal_svc.create_event(
        calendar_id=cal.id,
        summary="Training",
        start=start.isoformat(),
        end=(start + timedelta(hours=1)).isoformat(),
        created_by="uid-anna",
        rrule="FREQ=WEEKLY",
    )
    one_off = await env.cal_svc.create_event(
        calendar_id=cal.id,
        summary="Once",
        start=start.isoformat(),
        end=(start + timedelta(hours=1)).isoformat(),
        created_by="uid-anna",
    )
    later = (start + timedelta(weeks=1)).isoformat()
    assert (await env.cal_svc.get_event_or_series(one_off.id)).id == one_off.id
    assert (await env.cal_svc.get_event_or_series(f"{series.id}@{later}")).id == (
        series.id
    )
    for missing in (
        f"{one_off.id}@{later}",
        f"{series.id}@not-a-date",
        f"{series.id}@2027-03-08T18:00:00",  # no offset: no instant
        "nope",
    ):
        with pytest.raises(NotFoundError):
            await env.cal_svc.get_event_or_series(missing)


async def test_personal_calendar_crud(env):
    """Create calendar, add event, query by range, delete."""
    await env.db.enqueue(
        "INSERT INTO users(username, user_id, display_name) VALUES(?,?,?)",
        ("anna", "uid-anna", "Anna"),
    )
    cal = await env.cal_svc.create_calendar(
        name="Personal", owner_username="anna", color="#FF0000"
    )
    assert cal.name == "Personal"

    now = datetime.now(UTC)
    event = await env.cal_svc.create_event(
        calendar_id=cal.id,
        summary="Lunch",
        start=now.isoformat(),
        end=(now + timedelta(hours=1)).isoformat(),
        created_by="uid-anna",
    )
    assert event.summary == "Lunch"

    events = await env.cal_svc.list_events_in_range(
        cal.id,
        start=(now - timedelta(minutes=30)).isoformat(),
        end=(now + timedelta(hours=2)).isoformat(),
    )
    assert len(events) == 1

    no_events = await env.cal_svc.list_events_in_range(
        cal.id,
        start=(now - timedelta(hours=3)).isoformat(),
        end=(now - timedelta(hours=2)).isoformat(),
    )
    assert len(no_events) == 0

    await env.cal_svc.delete_event(event.id)
    with pytest.raises(KeyError):
        await env.cal_svc.get_event(event.id)

    await env.cal_svc.delete_calendar(cal.id)
    with pytest.raises(KeyError):
        await env.cal_svc.get_calendar(cal.id)


async def test_space_calendar_with_rsvps(env):
    """Space calendar event with RSVP going/decline/remove flow."""
    now = datetime.now(UTC)

    kp = generate_identity_keypair()
    await env.db.enqueue(
        "INSERT INTO users(username, user_id, display_name) VALUES(?,?,?)",
        ("owner1", "uid-owner1", "Owner"),
    )
    await env.db.enqueue(
        """INSERT INTO spaces(
            id, name, owner_instance_id, owner_username, identity_public_key,
            config_sequence, space_type, join_mode
        ) VALUES(?,?,?,?,?,0,'private','invite_only')""",
        ("space-1", "TestSpace", env.iid, "owner1", kp.public_key.hex()),
    )

    event = CalendarEvent(
        id=uuid.uuid4().hex,
        calendar_id="space-1",
        summary="Team meeting",
        start=now,
        end=now + timedelta(hours=1),
        created_by="u1",
    )
    await env.space_cal_repo.save_event(event, space_id="space-1")

    rsvp_going = CalendarRSVP(
        event_id=event.id,
        user_id="u1",
        status=RSVPStatus.GOING,
        updated_at=now.isoformat(),
        occurrence_at=now.isoformat(),
    )
    await env.space_cal_repo.upsert_rsvp(rsvp_going, space_id="space-1")
    rsvps = await env.space_cal_repo.list_rsvps(event.id)
    assert len(rsvps) == 1
    assert rsvps[0].status == RSVPStatus.GOING

    rsvp_declined = CalendarRSVP(
        event_id=event.id,
        user_id="u1",
        status=RSVPStatus.DECLINED,
        updated_at=now.isoformat(),
        occurrence_at=now.isoformat(),
    )
    await env.space_cal_repo.upsert_rsvp(rsvp_declined, space_id="space-1")
    rsvps2 = await env.space_cal_repo.list_rsvps(event.id)
    assert rsvps2[0].status == RSVPStatus.DECLINED

    await env.space_cal_repo.remove_rsvp(
        event.id,
        "u1",
        occurrence_at=now.isoformat(),
        space_id="space-1",
    )
    rsvps3 = await env.space_cal_repo.list_rsvps(event.id)
    assert len(rsvps3) == 0


async def test_list_events_in_range(env):
    """list_events_in_range returns events within the given time window."""
    await env.db.enqueue(
        "INSERT INTO users(username,user_id,display_name) VALUES(?,?,?)",
        ("anna", "u1", "A"),
    )
    cal = await env.cal_svc.create_calendar(
        name="W", owner_username="anna", color="#00F"
    )
    now = datetime.now(UTC)
    await env.cal_svc.create_event(
        calendar_id=cal.id,
        summary="E",
        start=now.isoformat(),
        end=(now + timedelta(hours=1)).isoformat(),
        created_by="u1",
    )
    events = await env.cal_svc.list_events_in_range(
        cal.id,
        start=(now - timedelta(hours=1)).isoformat(),
        end=(now + timedelta(hours=2)).isoformat(),
    )
    assert len(events) >= 1


async def test_create_calendar_empty_name_rejected(env):
    """Empty calendar name raises ValueError."""
    with pytest.raises(ValueError, match="empty"):
        await env.cal_svc.create_calendar(name="  ", owner_username="x")


async def test_create_calendar_cycles_default_palette(env):
    """Successive default-coloured calendars walk the SH palette so each
    new household member gets a visually distinct chip on the first
    overlay-on moment."""
    for username in ("anna", "bo", "cleo"):
        await env.db.enqueue(
            "INSERT INTO users(username, user_id, display_name) VALUES(?,?,?)",
            (username, f"uid-{username}", username.title()),
        )
    a = await env.cal_svc.create_calendar(name="Anna", owner_username="anna")
    b = await env.cal_svc.create_calendar(name="Bo", owner_username="bo")
    c = await env.cal_svc.create_calendar(name="Cleo", owner_username="cleo")
    # All three picks are distinct hues from the documented palette.
    assert a.color != b.color
    assert b.color != c.color
    assert a.color != c.color
    # First slot is terracotta (--sh-primary), second moss (--sh-success).
    assert a.color == "#D2542A"
    assert b.color == "#1F4438"


async def test_create_calendar_explicit_color_wins(env):
    """An explicit color from the caller skips the palette cycle."""
    await env.db.enqueue(
        "INSERT INTO users(username, user_id, display_name) VALUES(?,?,?)",
        ("anna", "uid-anna", "Anna"),
    )
    cal = await env.cal_svc.create_calendar(
        name="Custom",
        owner_username="anna",
        color="#123456",
    )
    assert cal.color == "#123456"


async def test_get_nonexistent_calendar(env):
    """Getting a nonexistent calendar raises KeyError."""
    with pytest.raises(KeyError):
        await env.cal_svc.get_calendar("nonexistent")


async def test_delete_nonexistent_calendar(env):
    """Deleting a nonexistent calendar raises KeyError."""
    with pytest.raises(KeyError):
        await env.cal_svc.delete_calendar("nonexistent")


# ── Personal-calendar invite scope (§23.60) ─────────────────────────────────


@pytest.fixture
async def federated_cal_env(env):
    """Add federation + user repos to ``env`` so ``CalendarService``
    can validate / route attendees. Wires a fake federation service
    that records outbound calls."""
    from socialhome.repositories.federation_repo import SqliteFederationRepo
    from socialhome.repositories.user_repo import SqliteUserRepo

    env.fed_repo = SqliteFederationRepo(env.db)
    env.user_repo = SqliteUserRepo(env.db)

    sent: list[tuple] = []

    class FakeFederation:
        async def send_event(self, *, to_instance_id, event_type, payload):
            sent.append((to_instance_id, event_type, dict(payload)))

            class _R:
                ok = True
                status_code = 200

            return _R()

    env.fed = FakeFederation()
    env.sent = sent
    env.cal_svc.attach_federation(
        env.fed,
        federation_repo=env.fed_repo,
        user_repo=env.user_repo,
    )
    # Calendar owner — local household member.
    await env.db.enqueue(
        "INSERT INTO users(username, user_id, display_name) VALUES(?,?,?)",
        ("anna", "uid-anna", "Anna"),
    )
    return env


async def _seed_paired(db, *, instance_id, display_name="Smith Home"):
    await db.enqueue(
        """
        INSERT INTO remote_instances(
            id, display_name, remote_identity_pk,
            key_self_to_remote, key_remote_to_self,
            remote_inbox_url, local_inbox_id, status, source
        ) VALUES(?,?,?,?,?,?,?,?,?)
        """,
        (
            instance_id,
            display_name,
            "ab" * 32,
            "00",
            "00",
            f"https://{instance_id}.example/inbox/x",
            instance_id + "_local",
            "confirmed",
            "manual",
        ),
    )


async def _seed_remote(db, *, instance_id, user_id, username, display_name):
    await db.enqueue(
        "INSERT INTO remote_users(user_id, instance_id, remote_username,"
        " display_name) VALUES(?,?,?,?)",
        (user_id, instance_id, username, display_name),
    )


async def test_create_event_rejects_local_attendee(federated_cal_env):
    """Inviting a local household member is the wrong shape — should
    write to their calendar directly. Returns ValueError → 422."""
    e = federated_cal_env
    cal = await e.cal_svc.create_calendar(name="Anna", owner_username="anna")
    await e.db.enqueue(
        "INSERT INTO users(username, user_id, display_name) VALUES(?,?,?)",
        ("lina", "uid-lina-local", "Lina"),
    )
    now = datetime.now(UTC)
    with pytest.raises(ValueError, match="household member"):
        await e.cal_svc.create_event(
            calendar_id=cal.id,
            summary="Lunch",
            start=now.isoformat(),
            end=(now + timedelta(hours=1)).isoformat(),
            created_by="uid-anna",
            attendees=["uid-lina-local"],
        )


async def test_create_event_rejects_unknown_user(federated_cal_env):
    """user_id that resolves to neither a local nor a remote row is
    rejected — peer drift from a stale invite list shouldn't quietly
    drop the event."""
    e = federated_cal_env
    cal = await e.cal_svc.create_calendar(name="Anna", owner_username="anna")
    now = datetime.now(UTC)
    with pytest.raises(ValueError, match="unknown attendee"):
        await e.cal_svc.create_event(
            calendar_id=cal.id,
            summary="Lunch",
            start=now.isoformat(),
            end=(now + timedelta(hours=1)).isoformat(),
            created_by="uid-anna",
            attendees=["uid-stranger"],
        )


async def test_create_event_accepts_paired_remote_attendee(federated_cal_env):
    """Confirmed paired-instance user → event saves AND outbound
    envelope is emitted to that user's home instance."""
    e = federated_cal_env
    cal = await e.cal_svc.create_calendar(name="Anna", owner_username="anna")
    await _seed_paired(e.db, instance_id="i_smith")
    await _seed_remote(
        e.db,
        instance_id="i_smith",
        user_id="u-bob",
        username="bob",
        display_name="Bob",
    )
    now = datetime.now(UTC)
    ev = await e.cal_svc.create_event(
        calendar_id=cal.id,
        summary="BBQ",
        start=now.isoformat(),
        end=(now + timedelta(hours=2)).isoformat(),
        created_by="uid-anna",
        attendees=["u-bob"],
    )
    assert ev.attendees == ("u-bob",)
    # One envelope to one peer — payload includes attendee_user_ids.
    assert len(e.sent) == 1
    inst_id, evt_type, payload = e.sent[0]
    assert inst_id == "i_smith"
    assert "PERSONAL_CALENDAR_EVENT_CREATED" in str(evt_type).upper()
    assert payload["summary"] == "BBQ"
    assert payload["attendee_user_ids"] == ["u-bob"]


async def test_import_event_update_keeps_app_only_fields(federated_cal_env):
    """An ICS file carries no attendees / cover / RSVP toggle, so a
    re-import updating an existing row must keep the ones the household
    set in the app — and keep federating the update to the invitee."""
    e = federated_cal_env
    cal = await e.cal_svc.create_calendar(name="Anna", owner_username="anna")
    await _seed_paired(e.db, instance_id="i_smith")
    await _seed_remote(
        e.db,
        instance_id="i_smith",
        user_id="u-bob",
        username="bob",
        display_name="Bob",
    )
    now = datetime.now(UTC)
    key = uuid.uuid4().hex
    imported, _ = await e.cal_svc.import_event(
        calendar_id=cal.id,
        created_by="uid-anna",
        event=CalendarEventCreate(
            summary="BBQ",
            start=now,
            end=now + timedelta(hours=2),
            client_event_uuid=key,
        ),
    )
    await e.cal_svc.update_event(
        imported.id,
        attendees=["u-bob"],
        rsvp_enabled=True,
        cover_url="/api/media/cover.webp",
        actor_user_id=imported.created_by,
    )
    e.sent.clear()

    again, created = await e.cal_svc.import_event(
        calendar_id=cal.id,
        created_by="uid-anna",
        event=CalendarEventCreate(
            summary="BBQ (moved)",
            start=now + timedelta(hours=1),
            end=now + timedelta(hours=3),
            client_event_uuid=key,
        ),
    )
    assert created is False
    assert again.id == imported.id
    assert again.summary == "BBQ (moved)"
    assert again.attendees == ("u-bob",)
    assert again.rsvp_enabled is True
    assert again.cover_url == "/api/media/cover.webp"
    assert len(e.sent) == 1
    inst_id, evt_type, payload = e.sent[0]
    assert inst_id == "i_smith"
    assert "PERSONAL_CALENDAR_EVENT_UPDATED" in str(evt_type).upper()
    assert payload["attendee_user_ids"] == ["u-bob"]


async def test_create_event_groups_envelopes_per_instance(federated_cal_env):
    """Two attendees on the same peer get one envelope; two attendees
    on different peers get two."""
    e = federated_cal_env
    cal = await e.cal_svc.create_calendar(name="Anna", owner_username="anna")
    await _seed_paired(e.db, instance_id="i_a", display_name="A Home")
    await _seed_paired(e.db, instance_id="i_b", display_name="B Home")
    await _seed_remote(
        e.db,
        instance_id="i_a",
        user_id="u-a1",
        username="a1",
        display_name="A1",
    )
    await _seed_remote(
        e.db,
        instance_id="i_a",
        user_id="u-a2",
        username="a2",
        display_name="A2",
    )
    await _seed_remote(
        e.db,
        instance_id="i_b",
        user_id="u-b1",
        username="b1",
        display_name="B1",
    )
    now = datetime.now(UTC)
    await e.cal_svc.create_event(
        calendar_id=cal.id,
        summary="Mixer",
        start=now.isoformat(),
        end=(now + timedelta(hours=1)).isoformat(),
        created_by="uid-anna",
        attendees=["u-a1", "u-a2", "u-b1"],
    )
    by_instance = {row[0]: row[2] for row in e.sent}
    assert set(by_instance) == {"i_a", "i_b"}
    assert by_instance["i_a"]["attendee_user_ids"] == ["u-a1", "u-a2"]
    assert by_instance["i_b"]["attendee_user_ids"] == ["u-b1"]


async def test_create_event_no_attendees_no_envelope(federated_cal_env):
    """Pure-local event (no attendees) doesn't federate — even with
    federation wired."""
    e = federated_cal_env
    cal = await e.cal_svc.create_calendar(name="Anna", owner_username="anna")
    now = datetime.now(UTC)
    await e.cal_svc.create_event(
        calendar_id=cal.id,
        summary="Solo",
        start=now.isoformat(),
        end=(now + timedelta(hours=1)).isoformat(),
        created_by="uid-anna",
    )
    assert e.sent == []


async def _seed_remote_invite(env, *, organiser_instance: str = "i_org"):
    """Seed a row that mimics what PersonalCalendarInboundHandlers
    would write on receipt of a cross-household invite — gives
    set_rsvp / clear_rsvp something to operate on."""
    cal = await env.cal_svc.create_calendar(name="Anna", owner_username="anna")
    now = datetime.now(UTC)
    invite = CalendarEvent(
        id="ri_anna_invite",
        calendar_id=cal.id,
        summary="Garden party",
        start=now,
        end=now + timedelta(hours=2),
        created_by="u-bob-remote",
        attendees=("uid-anna",),
        rsvp_enabled=True,
        origin="remote_invite",
        remote_event_id="org-evt-1",
        remote_instance_id=organiser_instance,
    )
    await env.cal_repo.save_event(invite)
    return invite


async def _seed_lina(env) -> None:
    """A second household member: not Anna, so not the invitee."""
    await env.db.enqueue(
        "INSERT INTO users(username, user_id, display_name) VALUES(?,?,?)",
        ("lina", "uid-lina", "Lina"),
    )


async def test_only_the_invitee_answers_an_invite(federated_cal_env):
    """Household trust lets Lina read Anna's calendar, never answer Anna's
    invite: the answer goes to the organiser in the answerer's name, so
    only the person the invite is for (on their own calendar) may give it
    — refused with 403, nothing stored, nothing sent."""
    e = federated_cal_env
    invite = await _seed_remote_invite(e)
    await _seed_lina(e)
    e.sent.clear()
    with pytest.raises(InviteAnswerRefusedError) as exc:
        await e.cal_svc.set_rsvp(
            event_id=invite.id, user_id="uid-lina", status="accepted"
        )
    assert exc.value.status == 403
    with pytest.raises(InviteAnswerRefusedError):
        await e.cal_svc.clear_rsvp(event_id=invite.id, user_id="uid-lina")
    assert await e.cal_repo.list_rsvps(invite.id) == []
    assert e.sent == []


async def test_an_invitee_answers_only_on_their_own_copy(federated_cal_env):
    """Lina is invited too, but this row is Anna's copy (on Anna's
    calendar): Lina answers on her own copy, never on Anna's."""
    e = federated_cal_env
    invite = await _seed_remote_invite(e)
    await _seed_lina(e)
    await e.cal_repo.save_event(replace(invite, attendees=("uid-anna", "uid-lina")))
    with pytest.raises(InviteAnswerRefusedError):
        await e.cal_svc.set_rsvp(
            event_id=invite.id, user_id="uid-lina", status="declined"
        )
    assert await e.cal_repo.list_rsvps(invite.id) == []


async def test_an_invite_that_asks_no_answers_takes_none(federated_cal_env):
    """The organiser turned answers off (``rsvp_enabled`` false): nothing
    to answer, nothing stored or sent."""
    e = federated_cal_env
    invite = await _seed_remote_invite(e)
    await e.cal_repo.save_event(replace(invite, rsvp_enabled=False))
    e.sent.clear()
    with pytest.raises(InviteAnswerRefusedError):
        await e.cal_svc.set_rsvp(
            event_id=invite.id, user_id="uid-anna", status="accepted"
        )
    assert await e.cal_repo.list_rsvps(invite.id) == []
    assert e.sent == []


async def test_set_rsvp_writes_row_and_publishes_back(federated_cal_env):
    """Accepting a cross-household invite stores an RSVP row AND fires
    PERSONAL_CALENDAR_RSVP_UPDATED back to the organiser."""
    e = federated_cal_env
    invite = await _seed_remote_invite(e)
    await e.cal_svc.set_rsvp(
        event_id=invite.id,
        user_id="uid-anna",
        status="accepted",
    )
    rsvps = await e.cal_repo.list_rsvps(invite.id)
    assert len(rsvps) == 1
    assert rsvps[0].status == "accepted"
    assert rsvps[0].user_id == "uid-anna"
    # Outbound went to the organiser instance with the organiser's
    # event_id (the remote one), not our local row id.
    assert any(
        row[0] == "i_org"
        and "PERSONAL_CALENDAR_RSVP_UPDATED" in str(row[1]).upper()
        and row[2]["event_id"] == "org-evt-1"
        and row[2]["status"] == "accepted"
        for row in e.sent
    )


async def test_an_answer_or_withdrawal_tells_open_views_only_on_a_change(
    federated_cal_env,
):
    """Storing or withdrawing an answer publishes one
    :class:`CalendarInviteAnswersChanged` (event + calendar id, no names,
    no statuses) so an open view refetches; withdrawing nothing doesn't."""
    e = federated_cal_env
    e.cal_svc._bus = EventBus()
    seen: list[CalendarInviteAnswersChanged] = []

    async def _seen(ev: CalendarInviteAnswersChanged) -> None:
        seen.append(ev)

    e.cal_svc._bus.subscribe(CalendarInviteAnswersChanged, _seen)
    invite = await _seed_remote_invite(e)
    await e.cal_svc.clear_rsvp(event_id=invite.id, user_id="uid-anna")
    assert seen == []
    await e.cal_svc.set_rsvp(event_id=invite.id, user_id="uid-anna", status="accepted")
    await e.cal_svc.clear_rsvp(event_id=invite.id, user_id="uid-anna")
    assert [(x.event_id, x.calendar_id) for x in seen] == [
        (invite.id, invite.calendar_id),
        (invite.id, invite.calendar_id),
    ]


async def test_set_rsvp_rejects_invalid_status(federated_cal_env):
    e = federated_cal_env
    invite = await _seed_remote_invite(e)
    with pytest.raises(ValueError, match="RSVP status"):
        await e.cal_svc.set_rsvp(
            event_id=invite.id,
            user_id="uid-anna",
            status="going",  # space-RSVP word, not a personal-RSVP one
        )


async def test_set_rsvp_rejects_local_event(federated_cal_env):
    """Local-authored events have no organiser to reply to — RSVP is
    meaningless and the service rejects it."""
    e = federated_cal_env
    cal = await e.cal_svc.create_calendar(name="Anna", owner_username="anna")
    now = datetime.now(UTC)
    ev = await e.cal_svc.create_event(
        calendar_id=cal.id,
        summary="Local",
        start=now.isoformat(),
        end=(now + timedelta(hours=1)).isoformat(),
        created_by="uid-anna",
    )
    with pytest.raises(ValueError, match="inbound invites"):
        await e.cal_svc.set_rsvp(
            event_id=ev.id,
            user_id="uid-anna",
            status="accepted",
        )


async def test_set_rsvp_unknown_event_raises(federated_cal_env):
    e = federated_cal_env
    with pytest.raises(KeyError):
        await e.cal_svc.set_rsvp(
            event_id="nope",
            user_id="uid-anna",
            status="accepted",
        )


async def test_clear_rsvp_removes_row_and_publishes_delete(federated_cal_env):
    e = federated_cal_env
    invite = await _seed_remote_invite(e)
    await e.cal_svc.set_rsvp(
        event_id=invite.id,
        user_id="uid-anna",
        status="accepted",
    )
    e.sent.clear()
    await e.cal_svc.clear_rsvp(event_id=invite.id, user_id="uid-anna")
    rsvps = await e.cal_repo.list_rsvps(invite.id)
    assert rsvps == []
    assert any(
        "PERSONAL_CALENDAR_RSVP_DELETED" in str(row[1]).upper()
        and "status" not in row[2]
        for row in e.sent
    )


async def test_an_invite_answer_follows_the_organisers_move(federated_cal_env):
    """0162: the organiser moved the one-off event (the mirror took the
    update): the answer moves with it, an answer after the move replaces
    it, and withdrawing after the move clears it — one answer, never two."""
    e = federated_cal_env
    invite = await _seed_remote_invite(e)
    await e.cal_svc.set_rsvp(event_id=invite.id, user_id="uid-anna", status="accepted")
    moved = invite.start + timedelta(days=1)
    await e.cal_repo.save_event(
        replace(invite, start=moved, end=moved + timedelta(hours=2))
    )
    rsvps = await e.cal_repo.list_rsvps(invite.id)
    assert [(r.occurrence_at, r.status) for r in rsvps] == [
        (moved.isoformat(), "accepted")
    ]

    e.sent.clear()
    await e.cal_svc.set_rsvp(event_id=invite.id, user_id="uid-anna", status="declined")
    rsvps = await e.cal_repo.list_rsvps(invite.id)
    assert [(r.occurrence_at, r.status) for r in rsvps] == [
        (moved.isoformat(), "declined")
    ]
    assert [row[2]["occurrence_at"] for row in e.sent] == [moved.isoformat()]

    await e.cal_svc.clear_rsvp(event_id=invite.id, user_id="uid-anna")
    assert await e.cal_repo.list_rsvps(invite.id) == []


async def test_clear_rsvp_unknown_event_is_noop(federated_cal_env):
    """Clearing on a vanished event is a no-op — keeps the SPA's
    "delete what's there" flow simple even if the user double-fires."""
    e = federated_cal_env
    e.sent.clear()
    await e.cal_svc.clear_rsvp(event_id="ghost", user_id="uid-anna")
    assert e.sent == []


async def test_clear_rsvp_rejects_local_event(federated_cal_env):
    e = federated_cal_env
    cal = await e.cal_svc.create_calendar(name="Anna", owner_username="anna")
    now = datetime.now(UTC)
    ev = await e.cal_svc.create_event(
        calendar_id=cal.id,
        summary="Local",
        start=now.isoformat(),
        end=(now + timedelta(hours=1)).isoformat(),
        created_by="uid-anna",
    )
    with pytest.raises(ValueError, match="inbound invites"):
        await e.cal_svc.clear_rsvp(event_id=ev.id, user_id="uid-anna")


async def test_update_event_with_attendees_revalidates(federated_cal_env):
    """Re-validation runs on update too — adding a local user via PATCH
    is rejected with the same 422 as POST."""
    e = federated_cal_env
    cal = await e.cal_svc.create_calendar(name="Anna", owner_username="anna")
    now = datetime.now(UTC)
    ev = await e.cal_svc.create_event(
        calendar_id=cal.id,
        summary="Picnic",
        start=now.isoformat(),
        end=(now + timedelta(hours=1)).isoformat(),
        created_by="uid-anna",
    )
    await e.db.enqueue(
        "INSERT INTO users(username, user_id, display_name) VALUES(?,?,?)",
        ("lina", "uid-lina-local", "Lina"),
    )
    with pytest.raises(ValueError, match="household member"):
        await e.cal_svc.update_event(
            ev.id,
            attendees=["uid-lina-local"],
            actor_user_id=ev.created_by,
        )


async def test_update_event_without_attendees_keeps_existing(federated_cal_env):
    """PATCH that doesn't carry attendees keeps them as-is — and
    federation outbound goes back to those existing attendees."""
    e = federated_cal_env
    cal = await e.cal_svc.create_calendar(name="Anna", owner_username="anna")
    await _seed_paired(e.db, instance_id="i_smith")
    await _seed_remote(
        e.db,
        instance_id="i_smith",
        user_id="u-bob",
        username="bob",
        display_name="Bob",
    )
    now = datetime.now(UTC)
    ev = await e.cal_svc.create_event(
        calendar_id=cal.id,
        summary="Picnic",
        start=now.isoformat(),
        end=(now + timedelta(hours=1)).isoformat(),
        created_by="uid-anna",
        attendees=["u-bob"],
    )
    e.sent.clear()
    await e.cal_svc.update_event(
        ev.id, summary="Picnic — moved to 4pm", actor_user_id=ev.created_by
    )
    # Update envelope went to the same paired instance.
    assert any(
        row[0] == "i_smith" and "PERSONAL_CALENDAR_EVENT_UPDATED" in str(row[1]).upper()
        for row in e.sent
    )


async def test_update_event_promotes_legacy_to_group(federated_cal_env):
    """A legacy event with no ``client_event_uuid`` can be stamped with
    one via ``update_event`` so all copies share the group id (#327)."""
    e = federated_cal_env
    cal = await e.cal_svc.create_calendar(name="Anna", owner_username="anna")
    now = datetime.now(UTC)
    ev = await e.cal_svc.create_event(
        calendar_id=cal.id,
        summary="Picnic",
        start=now.isoformat(),
        end=(now + timedelta(hours=1)).isoformat(),
        created_by="uid-anna",
    )
    assert ev.client_event_uuid is None
    grp = uuid.uuid4().hex
    await e.cal_svc.update_event(
        ev.id, client_event_uuid=grp, actor_user_id=ev.created_by
    )
    saved = await e.cal_svc.get_event(ev.id)
    assert saved.client_event_uuid == grp


async def test_update_event_does_not_clear_existing_group(federated_cal_env):
    """Passing no ``client_event_uuid`` (None) must NOT clear an event's
    existing group id — None means "no change", never "clear"."""
    e = federated_cal_env
    cal = await e.cal_svc.create_calendar(name="Anna", owner_username="anna")
    now = datetime.now(UTC)
    grp = uuid.uuid4().hex
    ev = await e.cal_svc.create_event(
        calendar_id=cal.id,
        summary="Picnic",
        start=now.isoformat(),
        end=(now + timedelta(hours=1)).isoformat(),
        created_by="uid-anna",
        client_event_uuid=grp,
    )
    assert ev.client_event_uuid == grp
    # Update an unrelated field without passing client_event_uuid.
    await e.cal_svc.update_event(
        ev.id, summary="Picnic — renamed", actor_user_id=ev.created_by
    )
    saved = await e.cal_svc.get_event(ev.id)
    assert saved.summary == "Picnic — renamed"
    assert saved.client_event_uuid == grp
    # A malformed uuid (cleans to None) is also a no-op — never a clear.
    await e.cal_svc.update_event(
        ev.id, client_event_uuid="not a uuid!!", actor_user_id=ev.created_by
    )
    saved2 = await e.cal_svc.get_event(ev.id)
    assert saved2.client_event_uuid == grp


async def test_attendee_on_unconfirmed_instance_rejected(federated_cal_env):
    """A remote user whose home instance exists but is in
    pending_sent (not confirmed) is rejected at create time."""
    e = federated_cal_env
    cal = await e.cal_svc.create_calendar(name="Anna", owner_username="anna")
    # Seed an instance with non-confirmed status + a remote user.
    await e.db.enqueue(
        """
        INSERT INTO remote_instances(
            id, display_name, remote_identity_pk,
            key_self_to_remote, key_remote_to_self,
            remote_inbox_url, local_inbox_id, status, source
        ) VALUES(?,?,?,?,?,?,?,?,?)
        """,
        (
            "i_pending",
            "Pending Home",
            "ab" * 32,
            "00",
            "00",
            "https://i_pending.example/inbox/x",
            "i_pending_local",
            "pending_sent",
            "manual",
        ),
    )
    await e.db.enqueue(
        "INSERT INTO remote_users(user_id, instance_id, remote_username,"
        " display_name) VALUES(?,?,?,?)",
        ("u-pending", "i_pending", "p", "Pending"),
    )
    now = datetime.now(UTC)
    with pytest.raises(ValueError, match="confirmed paired"):
        await e.cal_svc.create_event(
            calendar_id=cal.id,
            summary="No-go",
            start=now.isoformat(),
            end=(now + timedelta(hours=1)).isoformat(),
            created_by="uid-anna",
            attendees=["u-pending"],
        )


async def test_publish_federation_event_swallows_outbound_error(federated_cal_env):
    """If send_event raises (e.g. transient peer outage), create_event
    still succeeds — the outbox retry loop is responsible for
    redelivery."""
    e = federated_cal_env
    cal = await e.cal_svc.create_calendar(name="Anna", owner_username="anna")
    await _seed_paired(e.db, instance_id="i_smith")
    await _seed_remote(
        e.db,
        instance_id="i_smith",
        user_id="u-bob",
        username="bob",
        display_name="Bob",
    )

    # Swap in a federation that raises.
    class _Boom:
        async def send_event(self, **kw):
            raise RuntimeError("peer down")

    e.cal_svc._federation = _Boom()
    now = datetime.now(UTC)
    ev = await e.cal_svc.create_event(
        calendar_id=cal.id,
        summary="Resilient",
        start=now.isoformat(),
        end=(now + timedelta(hours=1)).isoformat(),
        created_by="uid-anna",
        attendees=["u-bob"],
    )
    # Event saved despite the outbound boom.
    assert (await e.cal_repo.get_event(ev.id)) is not None


async def test_remote_invite_event_does_not_re_federate(federated_cal_env):
    """Saving a remote_invite row through update_event mustn't bounce
    the envelope back to the organiser — the bridge would loop. The
    `_publish_federation_event` helper short-circuits on origin."""
    e = federated_cal_env
    cal = await e.cal_svc.create_calendar(name="Anna", owner_username="anna")
    invite = await _seed_remote_invite(e)
    e.sent.clear()
    # The invite row already has origin='remote_invite'; PATCHing its
    # summary does NOT emit a PERSONAL_CALENDAR_EVENT_UPDATED envelope.
    # (The model is: organiser owns the event; recipient can RSVP, not
    # edit. But the service doesn't enforce edit-blocking — the route
    # would, in production. Here we just verify no envelope is sent.)
    await e.cal_svc.update_event(
        invite.id, summary="Renamed locally", actor_user_id=invite.created_by
    )
    assert not any(
        "PERSONAL_CALENDAR_EVENT_UPDATED" in str(row[1]).upper() for row in e.sent
    )
    # Sanity: cal still resolves.
    assert (await e.cal_svc.get_calendar(cal.id)) is not None


async def test_set_rsvp_outbound_swallows_error(federated_cal_env):
    """Like create — RSVP outbound failure doesn't block the local
    upsert.  (Federation outbox retries; UI shouldn't error.)"""
    e = federated_cal_env
    invite = await _seed_remote_invite(e)

    class _Boom:
        async def send_event(self, **kw):
            raise RuntimeError("peer down")

    e.cal_svc._federation = _Boom()
    await e.cal_svc.set_rsvp(
        event_id=invite.id,
        user_id="uid-anna",
        status="accepted",
    )
    # RSVP row exists despite the boom.
    rsvps = await e.cal_repo.list_rsvps(invite.id)
    assert len(rsvps) == 1


async def test_publish_rsvp_skips_when_remote_pointers_missing(federated_cal_env):
    """If for some reason a row has origin='remote_invite' but the
    remote_event_id / remote_instance_id columns are NULL (legacy
    data), the RSVP outbound silently skips instead of raising."""
    e = federated_cal_env
    cal = await e.cal_svc.create_calendar(name="Anna", owner_username="anna")
    now = datetime.now(UTC)
    # Invite WITHOUT remote pointers — exercises the guard.
    bad = CalendarEvent(
        id="ri_legacy",
        calendar_id=cal.id,
        summary="Legacy",
        start=now,
        end=now + timedelta(hours=1),
        created_by="u-stranger",
        attendees=("uid-anna",),
        rsvp_enabled=True,
        origin="remote_invite",
    )
    await e.cal_repo.save_event(bad)
    e.sent.clear()
    await e.cal_svc.set_rsvp(
        event_id="ri_legacy",
        user_id="uid-anna",
        status="declined",
    )
    # Local row exists; no envelope sent.
    assert len(await e.cal_repo.list_rsvps("ri_legacy")) == 1
    assert e.sent == []


async def test_delete_event_with_attendees_fans_envelope(federated_cal_env):
    """Deleting an event with cross-household attendees emits
    PERSONAL_CALENDAR_EVENT_DELETED to each attendee's instance."""
    e = federated_cal_env
    cal = await e.cal_svc.create_calendar(name="Anna", owner_username="anna")
    await _seed_paired(e.db, instance_id="i_smith")
    await _seed_remote(
        e.db,
        instance_id="i_smith",
        user_id="u-bob",
        username="bob",
        display_name="Bob",
    )
    now = datetime.now(UTC)
    ev = await e.cal_svc.create_event(
        calendar_id=cal.id,
        summary="Cancelled",
        start=now.isoformat(),
        end=(now + timedelta(hours=1)).isoformat(),
        created_by="uid-anna",
        attendees=["u-bob"],
    )
    e.sent.clear()
    await e.cal_svc.delete_event(ev.id)
    assert any(
        row[0] == "i_smith" and "PERSONAL_CALENDAR_EVENT_DELETED" in str(row[1]).upper()
        for row in e.sent
    )


# ── SpaceCalendarService — per-occurrence + federation (Phase A) ────────────


@pytest.fixture
async def space_cal_env(env):
    """env + a SpaceCalendarService with a seeded space."""
    from socialhome.services.calendar_service import SpaceCalendarService

    await env.db.enqueue(
        "INSERT INTO users(username, user_id, display_name) VALUES(?,?,?)",
        ("alice", "uid-alice", "Alice"),
    )
    kp = generate_identity_keypair()
    await env.db.enqueue(
        """INSERT INTO spaces(
            id, name, owner_instance_id, owner_username, identity_public_key,
            config_sequence, space_type, join_mode
        ) VALUES(?,?,?,?,?,0,'private','invite_only')""",
        ("sp-cal", "TestSpace", env.iid, "alice", kp.public_key.hex()),
    )
    from socialhome.infrastructure.event_bus import EventBus

    env.bus = EventBus()
    env.space_cal_svc = SpaceCalendarService(env.space_cal_repo, env.bus)
    env.space_cal_svc.attach_space_repo(SqliteSpaceRepo(env.db))
    yield env


async def test_rsvp_non_recurring_defaults_occurrence_to_event_start(space_cal_env):
    """RSVP without occurrence_at on a non-recurring event → uses event.start."""
    env = space_cal_env
    # Future-relative (not a hardcoded date) — rsvp() rejects an occurrence
    # that has already ended, so a fixed past start makes this a time-bomb.
    now = (datetime.now(UTC) + timedelta(days=1)).replace(microsecond=0)
    event = await env.space_cal_svc.create_event(
        space_id="sp-cal",
        summary="Birthday",
        start=now.isoformat(),
        end=(now + timedelta(hours=2)).isoformat(),
        created_by="uid-alice",
    )
    await env.space_cal_svc.rsvp(
        event_id=event.id,
        user_id="uid-alice",
        status=RSVPStatus.GOING,
    )
    rsvps = await env.space_cal_svc.list_rsvps(event.id)
    assert len(rsvps) == 1
    # occurrence_at should equal the event's start
    assert rsvps[0].occurrence_at == now.isoformat()


async def test_a_space_event_id_commits_to_its_creator(space_cal_env):
    """v_36: a space event federates, so its id is owner-bound to its
    creator in its space — no other household can announce it first."""
    env = space_cal_env
    start = datetime.now(UTC) + timedelta(days=1)
    event = await env.space_cal_svc.create_event(
        space_id="sp-cal",
        summary="Party",
        start=start.isoformat(),
        end=(start + timedelta(hours=1)).isoformat(),
        created_by="uid-alice",
    )
    for owner, expected in (
        ("uid-alice", OwnerBinding.VALID),
        ("uid-bob", OwnerBinding.MISMATCH),
    ):
        assert (
            check_owner_bound_id(
                SPACE_CALENDAR_EVENT_KIND,
                event.id,
                space_id="sp-cal",
                owner_user_id=owner,
            )
            is expected
        )


async def test_rsvp_recurring_requires_occurrence_at(space_cal_env):
    """RSVP without occurrence_at on a recurring event → ValueError."""
    env = space_cal_env
    seed = _SEED
    event = await env.space_cal_svc.create_event(
        space_id="sp-cal",
        summary="Weekly standup",
        start=seed.isoformat(),
        end=(seed + timedelta(minutes=30)).isoformat(),
        created_by="uid-alice",
        rrule="FREQ=WEEKLY;COUNT=4",
    )
    with pytest.raises(ValueError, match="occurrence_at"):
        await env.space_cal_svc.rsvp(
            event_id=event.id,
            user_id="uid-alice",
            status=RSVPStatus.GOING,
        )


async def test_rsvp_recurring_rejects_invalid_occurrence(space_cal_env):
    """RSVP with occurrence_at that doesn't match the rrule → ValueError."""
    env = space_cal_env
    seed = _SEED
    event = await env.space_cal_svc.create_event(
        space_id="sp-cal",
        summary="Weekly standup",
        start=seed.isoformat(),
        end=(seed + timedelta(minutes=30)).isoformat(),
        created_by="uid-alice",
        rrule="FREQ=WEEKLY;COUNT=4",
    )
    bad_occ = seed + timedelta(days=1)  # one day off the weekly cadence
    with pytest.raises(ValueError, match="not a valid occurrence"):
        await env.space_cal_svc.rsvp(
            event_id=event.id,
            user_id="uid-alice",
            status=RSVPStatus.GOING,
            occurrence_at=bad_occ,
        )


async def test_rsvp_recurring_separate_occurrences(space_cal_env):
    """RSVPs on two different occurrences yield two distinct rows."""
    env = space_cal_env
    seed = _SEED
    event = await env.space_cal_svc.create_event(
        space_id="sp-cal",
        summary="Weekly standup",
        start=seed.isoformat(),
        end=(seed + timedelta(minutes=30)).isoformat(),
        created_by="uid-alice",
        rrule="FREQ=WEEKLY;COUNT=4",
    )
    occ1 = seed
    occ2 = seed + timedelta(weeks=1)
    await env.space_cal_svc.rsvp(
        event_id=event.id,
        user_id="uid-alice",
        status=RSVPStatus.GOING,
        occurrence_at=occ1,
    )
    await env.space_cal_svc.rsvp(
        event_id=event.id,
        user_id="uid-alice",
        status=RSVPStatus.DECLINED,
        occurrence_at=occ2,
    )
    by_occ1 = await env.space_cal_svc.list_rsvps(event.id, occurrence_at=occ1)
    by_occ2 = await env.space_cal_svc.list_rsvps(event.id, occurrence_at=occ2)
    assert len(by_occ1) == 1 and by_occ1[0].status == RSVPStatus.GOING
    assert len(by_occ2) == 1 and by_occ2[0].status == RSVPStatus.DECLINED


async def test_rsvp_status_must_be_user_settable(space_cal_env):
    """User-driven RSVP can't set host-controlled statuses (requested/waitlist)."""
    env = space_cal_env
    now = _SEED
    event = await env.space_cal_svc.create_event(
        space_id="sp-cal",
        summary="Birthday",
        start=now.isoformat(),
        end=now.isoformat(),
        created_by="uid-alice",
    )
    with pytest.raises(ValueError, match="must be one of"):
        await env.space_cal_svc.rsvp(
            event_id=event.id,
            user_id="uid-alice",
            status=RSVPStatus.WAITLIST,
        )


# ── Phase C: capacity + request-to-join + waitlist ─────────────────────────


async def test_create_event_auto_rsvps_creator_as_going(space_cal_env):
    env = space_cal_env
    now = _SEED
    event = await env.space_cal_svc.create_event(
        space_id="sp-cal",
        summary="Birthday party",
        start=now.isoformat(),
        end=now.isoformat(),
        created_by="uid-alice",
    )
    rsvps = await env.space_cal_svc.list_rsvps(event.id)
    assert len(rsvps) == 1
    assert rsvps[0].user_id == "uid-alice"
    assert rsvps[0].status == RSVPStatus.GOING


async def test_create_event_auto_rsvp_reaches_member_households(space_cal_env):
    """The creator's implicit "going" federates like any RSVP. It used to
    stay on the creating household, so every other member household showed
    one fewer going — and counted a capped event's free seats wrong — until
    a §25.6 sync (federation demo ``calendar-changes``)."""
    env = space_cal_env
    calls: list[tuple] = []

    class _FakeFed:
        async def broadcast_to_space_members(self, space_id, event_type, payload):
            calls.append((space_id, event_type, payload))

    env.space_cal_svc.attach_federation(_FakeFed())
    start = datetime.now(UTC) + timedelta(days=1)
    event = await env.space_cal_svc.create_event(
        space_id="sp-cal",
        summary="Capped party",
        start=start.isoformat(),
        end=start.isoformat(),
        created_by="uid-alice",
        capacity=2,
    )
    kinds = [c[1] for c in calls]
    created = kinds.index(FederationEventType.SPACE_CALENDAR_EVENT_CREATED)
    rsvp = kinds.index(FederationEventType.SPACE_RSVP_UPDATED)
    assert created < rsvp  # the event first, so receivers rarely buffer it
    payload = calls[rsvp][2]
    assert calls[rsvp][0] == "sp-cal"
    assert payload["space_id"] == "sp-cal"
    assert payload["event_id"] == event.id
    assert payload["user_id"] == "uid-alice"
    assert payload["status"] == RSVPStatus.GOING
    assert payload["occurrence_at"] == start.isoformat()
    (held,) = await env.space_cal_svc.list_rsvps(event.id)
    assert payload["updated_at"] == held.updated_at


async def test_capped_event_member_rsvp_becomes_requested(space_cal_env):
    env = space_cal_env
    await env.db.enqueue(
        "INSERT INTO users(username, user_id, display_name) VALUES(?,?,?)",
        ("bob", "uid-bob", "Bob"),
    )
    now = _SEED
    event = await env.space_cal_svc.create_event(
        space_id="sp-cal",
        summary="Capped event",
        start=now.isoformat(),
        end=now.isoformat(),
        created_by="uid-alice",
        capacity=5,
    )
    await env.space_cal_svc.rsvp(
        event_id=event.id,
        user_id="uid-bob",
        status=RSVPStatus.GOING,
    )
    rsvps = await env.space_cal_svc.list_rsvps(event.id)
    bob = next(r for r in rsvps if r.user_id == "uid-bob")
    assert bob.status == RSVPStatus.REQUESTED


async def test_creator_skips_approval_even_when_capped(space_cal_env):
    env = space_cal_env
    now = _SEED
    event = await env.space_cal_svc.create_event(
        space_id="sp-cal",
        summary="Capped event",
        start=now.isoformat(),
        end=now.isoformat(),
        created_by="uid-alice",
        capacity=2,
    )
    # Creator's auto-RSVP from create_event lands as GOING.
    rsvps = await env.space_cal_svc.list_rsvps(event.id)
    alice = next(r for r in rsvps if r.user_id == "uid-alice")
    assert alice.status == RSVPStatus.GOING


async def test_approve_promotes_requested_to_going(space_cal_env):
    env = space_cal_env
    await env.db.enqueue(
        "INSERT INTO users(username, user_id, display_name) VALUES(?,?,?)",
        ("bob", "uid-bob", "Bob"),
    )
    now = _SEED
    event = await env.space_cal_svc.create_event(
        space_id="sp-cal",
        summary="Capped event",
        start=now.isoformat(),
        end=now.isoformat(),
        created_by="uid-alice",
        capacity=5,
    )
    await env.space_cal_svc.rsvp(
        event_id=event.id,
        user_id="uid-bob",
        status=RSVPStatus.GOING,
    )
    new_status = await env.space_cal_svc.approve_rsvp(
        event_id=event.id,
        user_id="uid-bob",
    )
    assert new_status == RSVPStatus.GOING
    rsvps = await env.space_cal_svc.list_rsvps(event.id)
    bob = next(r for r in rsvps if r.user_id == "uid-bob")
    assert bob.status == RSVPStatus.GOING


async def test_an_approval_wins_over_a_request_stamped_by_a_clock_ahead(
    space_cal_env,
):
    """A request from a household whose clock runs ahead of ours (within the
    ±300 s skew the pipeline admits) is stamped after our "now". The
    approval is stamped no earlier than the request it settles — so it is
    stored here and every household holding the request takes it — and the
    same stamp rides to the federation."""
    env = space_cal_env
    await env.db.enqueue(
        "INSERT INTO users(username, user_id, display_name) VALUES(?,?,?)",
        ("bob", "uid-bob", "Bob"),
    )
    now = _SEED
    event = await env.space_cal_svc.create_event(
        space_id="sp-cal",
        summary="Capped event",
        start=now.isoformat(),
        end=now.isoformat(),
        created_by="uid-alice",
        capacity=5,
    )
    ahead = (datetime.now(UTC) + timedelta(seconds=120)).isoformat()
    assert await env.space_cal_repo.upsert_rsvp(
        CalendarRSVP(
            event_id=event.id,
            user_id="uid-bob",
            status=RSVPStatus.REQUESTED,
            updated_at=ahead,
            occurrence_at=now.isoformat(),
        ),
        space_id="sp-cal",
    )
    sent: list[dict] = []

    class _FakeFed:
        async def broadcast_to_space_members(self, space_id, event_type, payload):
            sent.append(payload)

    env.space_cal_svc.attach_federation(_FakeFed())
    assert (
        await env.space_cal_svc.approve_rsvp(event_id=event.id, user_id="uid-bob")
        == RSVPStatus.GOING
    )
    (bob,) = [
        r
        for r in await env.space_cal_svc.list_rsvps(event.id)
        if r.user_id == "uid-bob"
    ]
    assert bob.status == RSVPStatus.GOING
    assert datetime.fromisoformat(bob.updated_at) > datetime.fromisoformat(ahead)
    assert [m["updated_at"] for m in sent] == [bob.updated_at]
    # The request re-delivered late (as a third household may get it after
    # the approval) never takes the approval back: strictly older.
    assert (
        await env.space_cal_repo.upsert_rsvp(
            CalendarRSVP(
                event_id=event.id,
                user_id="uid-bob",
                status=RSVPStatus.REQUESTED,
                updated_at=ahead,
                occurrence_at=now.isoformat(),
            ),
            space_id="sp-cal",
        )
        is RsvpWrite.STALE
    )


async def test_an_rsvp_whose_event_goes_mid_request_is_not_found(space_cal_env):
    """The event went between the read and the write (REFUSED): the answer
    is 404, not a silent success, and nothing is sent or announced."""
    env = space_cal_env
    start = datetime.now(UTC) + timedelta(days=1)
    event = await env.space_cal_svc.create_event(
        space_id="sp-cal",
        summary="Gone soon",
        start=start.isoformat(),
        end=(start + timedelta(hours=1)).isoformat(),
        created_by="uid-alice",
    )
    sent: list[dict] = []

    class _FakeFed:
        async def broadcast_to_space_members(self, space_id, event_type, payload):
            sent.append(payload)

    env.space_cal_svc.attach_federation(_FakeFed())

    async def refused(rsvp, *, space_id):
        return RsvpWrite.REFUSED

    env.space_cal_repo.upsert_rsvp = refused
    with pytest.raises(NotFoundError):
        await env.space_cal_svc.rsvp(
            event_id=event.id, user_id="uid-alice", status=RSVPStatus.MAYBE
        )
    assert sent == []


async def _bobs_request(env):
    await env.db.enqueue(
        "INSERT INTO users(username, user_id, display_name) VALUES(?,?,?)",
        ("bob", "uid-bob", "Bob"),
    )
    start = (datetime.now(UTC) + timedelta(days=1)).replace(microsecond=0)
    event = await env.space_cal_svc.create_event(
        space_id="sp-cal",
        summary="Capped",
        start=start.isoformat(),
        end=start.isoformat(),
        created_by="uid-alice",
        capacity=5,
    )
    await env.space_cal_svc.rsvp(
        event_id=event.id, user_id="uid-bob", status=RSVPStatus.GOING
    )
    return event, start.isoformat()


@pytest.mark.parametrize("settle", ["approve", "deny"])
async def test_a_settle_never_overwrites_an_answer_landing_after_its_check(
    space_cal_env, monkeypatch, settle
):
    """Fable R1: the organiser's approve / deny read Bob's request once to
    check it and again to stamp the write. Bob's own newer answer landing
    between the two was overwritten (approve) or deleted (deny). One read
    now: the write is stamped just after the request it checked, so Bob's
    newer answer stays and the settle is refused (404)."""
    env = space_cal_env
    event, occ = await _bobs_request(env)
    newer = (datetime.now(UTC) + timedelta(seconds=1)).isoformat()
    read = env.space_cal_repo.list_rsvps
    landed = False

    async def answer_lands_after_the_read(event_id, *, occurrence_at=None):
        nonlocal landed
        rows = await read(event_id, occurrence_at=occurrence_at)
        if not landed:
            landed = True
            await env.space_cal_repo.upsert_rsvp(
                CalendarRSVP(
                    event_id=event.id,
                    user_id="uid-bob",
                    status=RSVPStatus.MAYBE,
                    updated_at=newer,
                    occurrence_at=occ,
                ),
                space_id="sp-cal",
            )
        return rows

    env.space_cal_repo.list_rsvps = answer_lands_after_the_read
    with pytest.raises(NotFoundError):
        if settle == "approve":
            await env.space_cal_svc.approve_rsvp(event_id=event.id, user_id="uid-bob")
        else:
            await env.space_cal_svc.deny_rsvp(event_id=event.id, user_id="uid-bob")
    env.space_cal_repo.list_rsvps = read
    (bob,) = [r for r in await read(event.id) if r.user_id == "uid-bob"]
    assert bob.status == RSVPStatus.MAYBE


async def test_approve_lands_on_waitlist_when_full(space_cal_env):
    env = space_cal_env
    for u in ("bob", "carol"):
        await env.db.enqueue(
            "INSERT INTO users(username, user_id, display_name) VALUES(?,?,?)",
            (u, f"uid-{u}", u.title()),
        )
    now = _SEED
    event = await env.space_cal_svc.create_event(
        space_id="sp-cal",
        summary="Tiny event",
        start=now.isoformat(),
        end=now.isoformat(),
        created_by="uid-alice",
        capacity=1,
    )
    # Capacity is 1, alice already takes the seat.
    await env.space_cal_svc.rsvp(
        event_id=event.id,
        user_id="uid-bob",
        status=RSVPStatus.GOING,
    )
    bob_status = await env.space_cal_svc.approve_rsvp(
        event_id=event.id,
        user_id="uid-bob",
    )
    assert bob_status == RSVPStatus.WAITLIST


async def test_decline_promotes_waitlist(space_cal_env):
    env = space_cal_env
    for u in ("bob", "carol"):
        await env.db.enqueue(
            "INSERT INTO users(username, user_id, display_name) VALUES(?,?,?)",
            (u, f"uid-{u}", u.title()),
        )
    now = _SEED
    event = await env.space_cal_svc.create_event(
        space_id="sp-cal",
        summary="Limited",
        start=now.isoformat(),
        end=now.isoformat(),
        created_by="uid-alice",
        capacity=1,
    )
    # bob requests, gets waitlisted on approval.
    await env.space_cal_svc.rsvp(
        event_id=event.id,
        user_id="uid-bob",
        status=RSVPStatus.GOING,
    )
    await env.space_cal_svc.approve_rsvp(event_id=event.id, user_id="uid-bob")
    # alice declines (gives up her seat) — bob should auto-promote.
    await env.space_cal_svc.rsvp(
        event_id=event.id,
        user_id="uid-alice",
        status=RSVPStatus.DECLINED,
    )
    rsvps = await env.space_cal_svc.list_rsvps(event.id)
    bob = next(r for r in rsvps if r.user_id == "uid-bob")
    assert bob.status == RSVPStatus.GOING


async def test_deny_removes_request(space_cal_env):
    env = space_cal_env
    await env.db.enqueue(
        "INSERT INTO users(username, user_id, display_name) VALUES(?,?,?)",
        ("bob", "uid-bob", "Bob"),
    )
    now = _SEED
    event = await env.space_cal_svc.create_event(
        space_id="sp-cal",
        summary="Capped",
        start=now.isoformat(),
        end=now.isoformat(),
        created_by="uid-alice",
        capacity=10,
    )
    await env.space_cal_svc.rsvp(
        event_id=event.id,
        user_id="uid-bob",
        status=RSVPStatus.GOING,
    )
    await env.space_cal_svc.deny_rsvp(event_id=event.id, user_id="uid-bob")
    rsvps = await env.space_cal_svc.list_rsvps(event.id)
    bobs = [r for r in rsvps if r.user_id == "uid-bob"]
    assert bobs == []


async def test_list_pending_only_returns_requested(space_cal_env):
    env = space_cal_env
    await env.db.enqueue(
        "INSERT INTO users(username, user_id, display_name) VALUES(?,?,?)",
        ("bob", "uid-bob", "Bob"),
    )
    now = _SEED
    event = await env.space_cal_svc.create_event(
        space_id="sp-cal",
        summary="Capped",
        start=now.isoformat(),
        end=now.isoformat(),
        created_by="uid-alice",
        capacity=2,
    )
    await env.space_cal_svc.rsvp(
        event_id=event.id,
        user_id="uid-bob",
        status=RSVPStatus.GOING,
    )
    pending = await env.space_cal_svc.list_pending(event.id)
    assert len(pending) == 1
    assert pending[0].user_id == "uid-bob"
    assert pending[0].status == RSVPStatus.REQUESTED


async def test_capacity_raise_promotes_waitlist(space_cal_env):
    env = space_cal_env
    for u in ("bob", "carol"):
        await env.db.enqueue(
            "INSERT INTO users(username, user_id, display_name) VALUES(?,?,?)",
            (u, f"uid-{u}", u.title()),
        )
    now = _SEED
    event = await env.space_cal_svc.create_event(
        space_id="sp-cal",
        summary="Capped",
        start=now.isoformat(),
        end=now.isoformat(),
        created_by="uid-alice",
        capacity=1,
    )
    await env.space_cal_svc.rsvp(
        event_id=event.id,
        user_id="uid-bob",
        status=RSVPStatus.GOING,
    )
    await env.space_cal_svc.approve_rsvp(event_id=event.id, user_id="uid-bob")
    # bob is waitlisted (alice has the only seat).
    rsvps = await env.space_cal_svc.list_rsvps(event.id)
    assert any(
        r.user_id == "uid-bob" and r.status == RSVPStatus.WAITLIST for r in rsvps
    )
    # Raise capacity — bob should promote.
    await env.space_cal_svc.update_event(
        event.id, actor_user_id="u-test", space_id=event.calendar_id, capacity=2
    )
    rsvps2 = await env.space_cal_svc.list_rsvps(event.id)
    bob = next(r for r in rsvps2 if r.user_id == "uid-bob")
    assert bob.status == RSVPStatus.GOING


async def test_moving_a_capped_event_keeps_its_going_list_and_waitlist(
    space_cal_env,
):
    """Moving a one-off event used to leave every answer under the old
    start: the going list emptied, the next "going" got a seat already
    taken and a freed seat promoted nobody (federation demo
    ``calendar-changes``). The answers, the count and the reminders now
    follow the start (migration 0161)."""
    env = space_cal_env
    for u in ("bob", "carol", "dave"):
        await env.db.enqueue(
            "INSERT INTO users(username, user_id, display_name) VALUES(?,?,?)",
            (u, f"uid-{u}", u.title()),
        )
    event = await env.space_cal_svc.create_event(
        space_id="sp-cal",
        summary="Workshop",
        start=_SEED.isoformat(),
        end=(_SEED + timedelta(hours=2)).isoformat(),
        created_by="uid-alice",
        capacity=2,
    )
    for uid in ("uid-bob", "uid-carol"):
        await env.space_cal_svc.rsvp(
            event_id=event.id, user_id=uid, status=RSVPStatus.GOING
        )
        await env.space_cal_svc.approve_rsvp(event_id=event.id, user_id=uid)
    await env.space_cal_svc.add_reminder(
        event_id=event.id, user_id="uid-bob", minutes_before=30
    )

    moved = await env.space_cal_svc.update_event(
        event.id,
        actor_user_id="uid-alice",
        space_id="sp-cal",
        start=(_SEED + timedelta(days=1)).isoformat(),
        end=(_SEED + timedelta(days=1, hours=2)).isoformat(),
    )

    async def answers() -> dict[str, str]:
        rows = await env.space_cal_svc.list_rsvps(event.id, occurrence_at=moved.start)
        return {r.user_id: r.status for r in rows}

    assert await answers() == {
        "uid-alice": RSVPStatus.GOING,
        "uid-bob": RSVPStatus.GOING,
        "uid-carol": RSVPStatus.WAITLIST,
    }
    # Still full: a new request is waitlisted on approval …
    await env.space_cal_svc.rsvp(
        event_id=event.id, user_id="uid-dave", status=RSVPStatus.GOING
    )
    assert (
        await env.space_cal_svc.approve_rsvp(event_id=event.id, user_id="uid-dave")
        == RSVPStatus.WAITLIST
    )
    # … and a freed seat promotes the first in line.
    await env.space_cal_svc.rsvp(
        event_id=event.id, user_id="uid-bob", status=RSVPStatus.DECLINED
    )
    assert await answers() == {
        "uid-alice": RSVPStatus.GOING,
        "uid-bob": RSVPStatus.DECLINED,
        "uid-carol": RSVPStatus.GOING,
        "uid-dave": RSVPStatus.WAITLIST,
    }
    (reminder,) = await env.space_cal_svc.list_reminders(
        event_id=event.id, user_id="uid-bob"
    )
    assert reminder.occurrence_at == moved.start.isoformat()
    assert datetime.fromisoformat(reminder.fire_at) == moved.start - timedelta(
        minutes=30
    )


async def test_uncapped_event_keeps_old_behaviour(space_cal_env):
    """No capacity → "going" is direct, no approval flow."""
    env = space_cal_env
    await env.db.enqueue(
        "INSERT INTO users(username, user_id, display_name) VALUES(?,?,?)",
        ("bob", "uid-bob", "Bob"),
    )
    now = _SEED
    event = await env.space_cal_svc.create_event(
        space_id="sp-cal",
        summary="Open event",
        start=now.isoformat(),
        end=now.isoformat(),
        created_by="uid-alice",
    )
    await env.space_cal_svc.rsvp(
        event_id=event.id,
        user_id="uid-bob",
        status=RSVPStatus.GOING,
    )
    rsvps = await env.space_cal_svc.list_rsvps(event.id)
    bob = next(r for r in rsvps if r.user_id == "uid-bob")
    assert bob.status == RSVPStatus.GOING


async def test_rsvp_to_ended_event_rejected(space_cal_env):
    """Phase E: RSVPs to occurrences whose window is fully in the past
    are rejected at the service layer."""
    env = space_cal_env
    past = datetime.now(UTC) - timedelta(days=1)
    event = await env.space_cal_svc.create_event(
        space_id="sp-cal",
        summary="Past event",
        start=past.isoformat(),
        end=(past + timedelta(hours=1)).isoformat(),
        created_by="uid-alice",
    )
    await env.db.enqueue(
        "INSERT INTO users(username, user_id, display_name) VALUES(?,?,?)",
        ("bob", "uid-bob", "Bob"),
    )
    with pytest.raises(RsvpPastError, match="already ended"):
        await env.space_cal_svc.rsvp(
            event_id=event.id,
            user_id="uid-bob",
            status=RSVPStatus.GOING,
        )


async def test_rsvp_during_event_window_allowed(space_cal_env):
    """While an event is happening (started but not ended), RSVPs go through."""
    env = space_cal_env
    now = datetime.now(UTC)
    # Event that started 30 min ago and lasts 2 h.
    started = now - timedelta(minutes=30)
    event = await env.space_cal_svc.create_event(
        space_id="sp-cal",
        summary="Currently happening",
        start=started.isoformat(),
        end=(now + timedelta(hours=1, minutes=30)).isoformat(),
        created_by="uid-alice",
    )
    await env.db.enqueue(
        "INSERT INTO users(username, user_id, display_name) VALUES(?,?,?)",
        ("bob", "uid-bob", "Bob"),
    )
    # Should NOT raise.
    await env.space_cal_svc.rsvp(
        event_id=event.id,
        user_id="uid-bob",
        status=RSVPStatus.GOING,
    )


async def test_negative_capacity_rejected(space_cal_env):
    env = space_cal_env
    now = _SEED
    with pytest.raises(ValueError, match="capacity"):
        await env.space_cal_svc.create_event(
            space_id="sp-cal",
            summary="Bad",
            start=now.isoformat(),
            end=now.isoformat(),
            created_by="uid-alice",
            capacity=-1,
        )


async def test_member_left_cleans_up_rsvps(space_cal_env):
    """Phase E: SpaceMemberLeft subscriber drops the user's RSVPs in the space."""
    from socialhome.domain.events import SpaceMemberLeft

    env = space_cal_env
    env.space_cal_svc.wire()
    await env.db.enqueue(
        "INSERT INTO users(username, user_id, display_name) VALUES(?,?,?)",
        ("bob", "uid-bob", "Bob"),
    )
    future = datetime.now(UTC) + timedelta(days=10)
    event = await env.space_cal_svc.create_event(
        space_id="sp-cal",
        summary="Anniversary",
        start=future.isoformat(),
        end=(future + timedelta(hours=1)).isoformat(),
        created_by="uid-alice",
    )
    await env.space_cal_svc.rsvp(
        event_id=event.id,
        user_id="uid-bob",
        status=RSVPStatus.GOING,
    )
    rsvps_before = await env.space_cal_svc.list_rsvps(event.id)
    assert any(r.user_id == "uid-bob" for r in rsvps_before)
    # Bob leaves the space.
    await env.bus.publish(SpaceMemberLeft(space_id="sp-cal", user_id="uid-bob"))
    rsvps_after = await env.space_cal_svc.list_rsvps(event.id)
    assert not any(r.user_id == "uid-bob" for r in rsvps_after)
    # Alice (the creator) is still RSVPed.
    assert any(r.user_id == "uid-alice" for r in rsvps_after)


async def test_rsvp_publishes_federation_event(space_cal_env):
    """rsvp() calls broadcast_to_space_members on the federation service."""
    env = space_cal_env

    class _FakeFed:
        def __init__(self):
            self.calls: list[tuple] = []

        async def broadcast_to_space_members(self, space_id, event_type, payload):
            self.calls.append((space_id, event_type, payload))

    fed = _FakeFed()
    env.space_cal_svc.attach_federation(fed)
    # Future-relative so the RSVP isn't rejected by the past-occurrence
    # lock — a fixed calendar date silently rots into the past and flakes
    # once the wall clock catches up to it (hit on 2026-06-01).
    now = datetime.now(UTC) + timedelta(days=1)
    event = await env.space_cal_svc.create_event(
        space_id="sp-cal",
        summary="Anniversary",
        start=now.isoformat(),
        end=now.isoformat(),
        created_by="uid-alice",
    )
    await env.space_cal_svc.rsvp(
        event_id=event.id,
        user_id="uid-alice",
        status=RSVPStatus.GOING,
    )
    # remove_rsvp also fires
    await env.space_cal_svc.remove_rsvp(
        event_id=event.id,
        user_id="uid-alice",
    )
    rsvp_calls = [c for c in fed.calls if c[1].value.startswith("space_rsvp")]
    # The creator's auto "going" at create, the explicit RSVP, the removal.
    assert len(rsvp_calls) == 3
    assert rsvp_calls[0][0] == "sp-cal"
    for call in rsvp_calls[:2]:
        assert call[1].value == "space_rsvp_updated"
        assert call[2]["status"] == RSVPStatus.GOING
        assert call[2]["occurrence_at"] == now.isoformat()
        assert call[2]["user_id"] == "uid-alice"
    assert rsvp_calls[2][1].value == "space_rsvp_deleted"
    assert "status" not in rsvp_calls[2][2]
    # The space rides the PAYLOAD too. A mesh-relayed envelope carries no
    # plaintext routing ``space_id`` (a relay must not learn which space
    # is being served), and an RSVP names only its parent event — so
    # without this copy the receiver's §24.11 space-writer gate cannot
    # attribute the write to a space at all.
    assert all(c[2]["space_id"] == "sp-cal" for c in rsvp_calls)


class _FakeMediaSync:
    """Records what the calendar hands the member media outbox."""

    def __init__(self):
        self.calls: list[dict] = []

    async def enqueue_for_blob(self, **kwargs):
        self.calls.append(kwargs)


class _NullFed:
    own_instance_id = "self-instance"

    async def broadcast_to_space_members(self, *a, **k):
        return None


async def _with_cover_shipping(env) -> _FakeMediaSync:
    """Wire federation + the media outbox, and seat two other member
    households (plus our own row, which never gets a copy)."""
    for iid in ("self-instance", "peer-b", "peer-c"):
        await env.db.enqueue(
            "INSERT INTO space_instances(space_id, instance_id) VALUES(?, ?)",
            ("sp-cal", iid),
        )
    env.space_cal_svc.attach_federation(_NullFed())
    sync = _FakeMediaSync()
    env.space_cal_svc.attach_media_sync(sync)
    return sync


async def test_a_new_events_cover_goes_to_every_member_household(space_cal_env):
    """The cover file itself reaches the other member households — not
    only its ``api/media/…`` reference, which 404s without the bytes."""
    env = space_cal_env
    sync = await _with_cover_shipping(env)
    event = await env.space_cal_svc.create_event(
        space_id="sp-cal",
        summary="Picnic",
        start=_SEED.isoformat(),
        end=(_SEED + timedelta(hours=1)).isoformat(),
        created_by="uid-alice",
        cover_url="api/media/cover.webp",
    )
    assert len(sync.calls) == 1
    call = sync.calls[0]
    assert call["space_id"] == "sp-cal"
    assert call["correlation_id"] == event.id
    assert call["media_urls"] == ["api/media/cover.webp"]
    assert sorted(call["target_instance_ids"]) == ["peer-b", "peer-c"]


async def test_an_event_without_a_cover_ships_no_file(space_cal_env):
    env = space_cal_env
    sync = await _with_cover_shipping(env)
    await env.space_cal_svc.create_event(
        space_id="sp-cal",
        summary="Picnic",
        start=_SEED.isoformat(),
        end=(_SEED + timedelta(hours=1)).isoformat(),
        created_by="uid-alice",
    )
    assert sync.calls == []


async def test_only_a_changed_cover_ships_again(space_cal_env):
    """An edit that keeps the cover sends no bytes (delta-only); a new
    cover goes out once."""
    env = space_cal_env
    sync = await _with_cover_shipping(env)
    event = await env.space_cal_svc.create_event(
        space_id="sp-cal",
        summary="Picnic",
        start=_SEED.isoformat(),
        end=(_SEED + timedelta(hours=1)).isoformat(),
        created_by="uid-alice",
        cover_url="api/media/cover.webp",
    )
    sync.calls.clear()
    await env.space_cal_svc.update_event(
        event.id, space_id="sp-cal", actor_user_id="uid-alice", summary="Picnic!"
    )
    assert sync.calls == []
    await env.space_cal_svc.update_event(
        event.id,
        space_id="sp-cal",
        actor_user_id="uid-alice",
        cover_url="api/media/new-cover.webp",
    )
    assert [c["media_urls"] for c in sync.calls] == [["api/media/new-cover.webp"]]


async def test_create_event_publishes_federation_event(space_cal_env):
    """create_event broadcasts SPACE_CALENDAR_EVENT_CREATED with full payload.

    Regression guard for the outbound-publisher gap that left calendar
    events stuck on the host instance — Beta would create the event but
    Alpha / Carol's RSVP attempts would 404 because the event row never
    federated.
    """
    env = space_cal_env

    class _FakeFed:
        def __init__(self):
            self.calls: list[tuple] = []

        async def broadcast_to_space_members(self, space_id, event_type, payload):
            self.calls.append((space_id, event_type, payload))

    fed = _FakeFed()
    env.space_cal_svc.attach_federation(fed)
    now = _SEED
    event = await env.space_cal_svc.create_event(
        space_id="sp-cal",
        summary="Anniversary",
        description="our 5th",
        start=now.isoformat(),
        end=(now + timedelta(hours=2)).isoformat(),
        created_by="uid-alice",
        cover_url="api/media/cover.webp",
        location="Pier 39",
        capacity=12,
    )
    created_calls = [
        c for c in fed.calls if c[1].value == "space_calendar_event_created"
    ]
    assert len(created_calls) == 1
    space_id, _evt_type, payload = created_calls[0]
    assert space_id == "sp-cal"
    assert payload["event_id"] == event.id
    assert payload["calendar_id"] == "sp-cal"
    assert payload["summary"] == "Anniversary"
    assert payload["description"] == "our 5th"
    assert payload["start"] == now.isoformat()
    assert payload["end"] == (now + timedelta(hours=2)).isoformat()
    assert payload["created_by"] == "uid-alice"
    assert payload["cover_url"] == "api/media/cover.webp"
    assert payload["location"] == "Pier 39"
    # The per-occurrence cap reaches members too: they enforce it on RSVPs.
    assert payload["capacity"] == 12
    # See the RSVP test above: the payload carries the space so a
    # mesh-relayed envelope stays attributable.
    assert payload["space_id"] == "sp-cal"
    # Stored event surfaces the field through the read path too.
    assert event.location == "Pier 39"


async def test_update_event_clears_location_on_explicit_none(space_cal_env):
    env = space_cal_env
    now = _SEED
    event = await env.space_cal_svc.create_event(
        space_id="sp-cal",
        summary="Drinks",
        start=now.isoformat(),
        end=(now + timedelta(hours=1)).isoformat(),
        created_by="uid-alice",
        location="Hotel bar",
    )
    assert event.location == "Hotel bar"
    updated = await env.space_cal_svc.update_event(
        event.id, actor_user_id="u-test", space_id=event.calendar_id, location=None
    )
    assert updated.location is None


async def test_update_event_publishes_federation_event(space_cal_env):
    """update_event broadcasts SPACE_CALENDAR_EVENT_UPDATED."""
    env = space_cal_env

    class _FakeFed:
        def __init__(self):
            self.calls: list[tuple] = []

        async def broadcast_to_space_members(self, space_id, event_type, payload):
            self.calls.append((space_id, event_type, payload))

    fed = _FakeFed()
    env.space_cal_svc.attach_federation(fed)
    now = _SEED
    event = await env.space_cal_svc.create_event(
        space_id="sp-cal",
        summary="Old",
        start=now.isoformat(),
        end=now.isoformat(),
        created_by="uid-alice",
    )
    await env.space_cal_svc.update_event(
        event.id,
        actor_user_id="u-test",
        space_id=event.calendar_id,
        summary="New summary",
    )
    updated_calls = [
        c for c in fed.calls if c[1].value == "space_calendar_event_updated"
    ]
    assert len(updated_calls) == 1
    assert updated_calls[0][2]["summary"] == "New summary"


async def test_delete_event_publishes_federation_event(space_cal_env):
    """delete_event broadcasts SPACE_CALENDAR_EVENT_DELETED."""
    env = space_cal_env

    class _FakeFed:
        def __init__(self):
            self.calls: list[tuple] = []

        async def broadcast_to_space_members(self, space_id, event_type, payload):
            self.calls.append((space_id, event_type, payload))

    fed = _FakeFed()
    env.space_cal_svc.attach_federation(fed)
    now = _SEED
    event = await env.space_cal_svc.create_event(
        space_id="sp-cal",
        summary="Bye",
        start=now.isoformat(),
        end=now.isoformat(),
        created_by="uid-alice",
    )
    await env.space_cal_svc.delete_event(
        event.id, actor_user_id="u-test", space_id=event.calendar_id
    )
    deleted_calls = [
        c for c in fed.calls if c[1].value == "space_calendar_event_deleted"
    ]
    assert len(deleted_calls) == 1
    assert deleted_calls[0][0] == "sp-cal"
    assert deleted_calls[0][2]["event_id"] == event.id


async def test_create_event_empty_summary(env):
    """Empty event summary raises ValueError."""
    await env.db.enqueue(
        "INSERT OR IGNORE INTO users(username,user_id,display_name) VALUES(?,?,?)",
        ("bob", "u2", "B"),
    )
    cal = await env.cal_svc.create_calendar(name="C", owner_username="bob")
    now = datetime.now(UTC)
    with pytest.raises(ValueError, match="empty"):
        await env.cal_svc.create_event(
            calendar_id=cal.id,
            summary="  ",
            start=now.isoformat(),
            end=(now + timedelta(hours=1)).isoformat(),
            created_by="u2",
        )


async def test_create_event_nonexistent_calendar(env):
    """Creating an event in a nonexistent calendar raises KeyError."""
    now = datetime.now(UTC)
    with pytest.raises(KeyError):
        await env.cal_svc.create_event(
            calendar_id="nonexistent",
            summary="X",
            start=now.isoformat(),
            end=(now + timedelta(hours=1)).isoformat(),
            created_by="u1",
        )


async def test_create_event_end_before_start(env):
    """Event with end < start raises ValueError."""
    await env.db.enqueue(
        "INSERT OR IGNORE INTO users(username,user_id,display_name) VALUES(?,?,?)",
        ("carl", "u3", "C"),
    )
    cal = await env.cal_svc.create_calendar(name="C", owner_username="carl")
    now = datetime.now(UTC)
    with pytest.raises(ValueError, match="before start"):
        await env.cal_svc.create_event(
            calendar_id=cal.id,
            summary="Bad",
            start=(now + timedelta(hours=2)).isoformat(),
            end=now.isoformat(),
            created_by="u3",
        )


async def test_create_event_invalid_datetime(env):
    """Invalid datetime string raises ValueError."""
    await env.db.enqueue(
        "INSERT OR IGNORE INTO users(username,user_id,display_name) VALUES(?,?,?)",
        ("dan", "u4", "D"),
    )
    cal = await env.cal_svc.create_calendar(name="C", owner_username="dan")
    with pytest.raises(ValueError, match="invalid datetime"):
        await env.cal_svc.create_event(
            calendar_id=cal.id,
            summary="X",
            start="not-a-date",
            end="also-not",
            created_by="u4",
        )


async def test_get_nonexistent_event(env):
    """Getting a nonexistent event raises KeyError."""
    with pytest.raises(KeyError):
        await env.cal_svc.get_event("nonexistent")


async def test_delete_nonexistent_event(env):
    """Deleting a nonexistent event raises KeyError."""
    with pytest.raises(KeyError):
        await env.cal_svc.delete_event("nonexistent")


async def test_list_calendars(env):
    """list_calendars returns calendars for the given user."""
    await env.db.enqueue(
        "INSERT OR IGNORE INTO users(username,user_id,display_name) VALUES(?,?,?)",
        ("eve", "u5", "E"),
    )
    await env.cal_svc.create_calendar(name="C1", owner_username="eve")
    cals = await env.cal_svc.list_calendars("eve")
    assert len(cals) >= 1


async def test_space_calendar_service_list(env):
    """SpaceCalendarService.list_events_in_range works."""
    from socialhome.services.calendar_service import SpaceCalendarService

    svc = SpaceCalendarService(env.space_cal_repo)
    svc.attach_space_repo(SqliteSpaceRepo(env.db))
    # Need a space
    kp2 = generate_identity_keypair()
    await env.db.enqueue(
        "INSERT OR IGNORE INTO users(username,user_id,display_name) VALUES(?,?,?)",
        ("spown", "uid-sp", "SP"),
    )
    sid = uuid.uuid4().hex
    await env.db.enqueue(
        """INSERT INTO spaces(id, name, owner_instance_id, owner_username,
           identity_public_key, config_sequence, space_type, join_mode)
           VALUES(?,?,?,?,?,0,'private','invite_only')""",
        (sid, "SpCal", env.iid, "spown", kp2.public_key.hex()),
    )
    now = datetime.now(UTC)
    events = await svc.list_events_in_range(
        sid,
        start=(now - timedelta(hours=1)).isoformat(),
        end=(now + timedelta(hours=1)).isoformat(),
    )
    assert isinstance(events, list)


# ─── CalendarService publishes domain events (B1) ─────────────────────


async def _seed_user(db, username="owner"):
    await db.enqueue(
        "INSERT OR IGNORE INTO users(username, user_id, display_name) VALUES(?,?,?)",
        (username, f"uid-{username}", username),
    )


async def test_create_event_publishes_calendar_event_created(env):
    """CalendarService.create_event publishes CalendarEventCreated on the bus."""
    from socialhome.domain.events import CalendarEventCreated

    class _RecordingBus:
        def __init__(self):
            self.events = []

        def subscribe(self, *a, **kw):
            pass

        async def publish(self, event):
            self.events.append(event)

    await _seed_user(env.db)
    bus = _RecordingBus()
    svc = CalendarService(env.cal_repo, bus=bus)
    cal = await svc.create_calendar(name="Test", owner_username="owner")
    now = datetime.now(UTC)
    await svc.create_event(
        calendar_id=cal.id,
        summary="Dinner",
        start=now.isoformat(),
        end=(now + timedelta(hours=1)).isoformat(),
        created_by="uid-owner",
    )
    assert any(isinstance(e, CalendarEventCreated) for e in bus.events)


async def test_delete_event_publishes_calendar_event_deleted(env):
    """CalendarService.delete_event publishes CalendarEventDeleted on the bus."""
    from socialhome.domain.events import CalendarEventDeleted

    class _RecordingBus:
        def __init__(self):
            self.events = []

        def subscribe(self, *a, **kw):
            pass

        async def publish(self, event):
            self.events.append(event)

    await _seed_user(env.db, "deleter")
    bus = _RecordingBus()
    svc = CalendarService(env.cal_repo, bus=bus)
    cal = await svc.create_calendar(name="Del", owner_username="deleter")
    now = datetime.now(UTC)
    event = await svc.create_event(
        calendar_id=cal.id,
        summary="To delete",
        start=now.isoformat(),
        end=(now + timedelta(hours=1)).isoformat(),
        created_by="uid-deleter",
    )
    await svc.delete_event(event.id)
    assert any(isinstance(e, CalendarEventDeleted) for e in bus.events)


# ── Default-calendar seeding ────────────────────────────────────────────


async def test_seed_default_calendar_creates_row_when_missing(env):
    """First call seeds a 'Calendar' row owned by the user."""
    await _seed_user(env.db, "alice")
    cal = await env.cal_svc.seed_default_calendar_for("alice")
    assert cal.owner_username == "alice"
    assert cal.name == "Calendar"
    rows = await env.cal_repo.list_calendars_for_user("alice")
    assert [c.id for c in rows] == [cal.id]


async def test_seed_default_calendar_is_idempotent(env):
    """Second call returns the existing row without creating a duplicate."""
    await _seed_user(env.db, "bob")
    first = await env.cal_svc.seed_default_calendar_for("bob")
    second = await env.cal_svc.seed_default_calendar_for("bob")
    assert first.id == second.id
    rows = await env.cal_repo.list_calendars_for_user("bob")
    assert len(rows) == 1


async def test_seed_default_calendar_returns_existing_named_differently(env):
    """A user who already has a calendar named 'Work' keeps that one —
    we never silently add a second 'Calendar' row alongside it."""
    await _seed_user(env.db, "carol")
    work = await env.cal_svc.create_calendar(
        name="Work",
        owner_username="carol",
        color="#123456",
    )
    seeded = await env.cal_svc.seed_default_calendar_for("carol")
    assert seeded.id == work.id
    assert seeded.name == "Work"
    rows = await env.cal_repo.list_calendars_for_user("carol")
    assert len(rows) == 1


async def test_seed_default_calendar_bypasses_household_features_gate(env):
    """Seeding must work even when calendar feature is currently disabled —
    the row needs to exist so it's there when the household later turns
    the feature on."""

    class _DisabledHouseholdFeatures:
        async def require_enabled(self, feature: str) -> None:
            raise PermissionError(f"{feature} disabled")

    await _seed_user(env.db, "dana")
    env.cal_svc.attach_household_features(_DisabledHouseholdFeatures())
    cal = await env.cal_svc.seed_default_calendar_for("dana")
    assert cal.owner_username == "dana"


async def test_backfill_default_calendars_only_creates_missing(env):
    """Backfill skips users that already have a calendar; counts new rows."""
    await _seed_user(env.db, "eve")
    await _seed_user(env.db, "frank")
    await _seed_user(env.db, "gina")
    # Eve already has a calendar; Frank + Gina don't.
    await env.cal_svc.create_calendar(name="Mine", owner_username="eve")
    created = await env.cal_svc.backfill_default_calendars(["eve", "frank", "gina"])
    assert created == 2
    assert len(await env.cal_repo.list_calendars_for_user("eve")) == 1
    assert len(await env.cal_repo.list_calendars_for_user("frank")) == 1
    assert len(await env.cal_repo.list_calendars_for_user("gina")) == 1
    # Re-run is a no-op.
    again = await env.cal_svc.backfill_default_calendars(["eve", "frank", "gina"])
    assert again == 0


async def test_wire_subscribes_to_user_provisioned(env):
    """``wire()`` registers a UserProvisioned handler that seeds on publish."""
    from socialhome.domain.events import UserProvisioned
    from socialhome.infrastructure.event_bus import EventBus

    bus = EventBus()
    svc = CalendarService(env.cal_repo, bus=bus)
    svc.wire()
    assert bus.handler_count(UserProvisioned) == 1

    await _seed_user(env.db, "harry")
    await bus.publish(
        UserProvisioned(user_id="uid-harry", username="harry", is_admin=False),
    )
    rows = await env.cal_repo.list_calendars_for_user("harry")
    assert len(rows) == 1
    assert rows[0].name == "Calendar"


async def test_wire_is_noop_without_bus(env):
    """A bus-less service is constructed in unit tests that don't exercise
    the seeding path; ``wire()`` must not crash on it."""
    svc = CalendarService(env.cal_repo, bus=None)
    svc.wire()  # no exception


# ── client_event_uuid (issue #327) ─────────────────────────────────────


async def test_create_event_persists_client_event_uuid(env):
    """The composer's mint-once UUID lands on the row + round-trips through
    the dict shape on read."""
    await env.db.enqueue(
        "INSERT OR IGNORE INTO users(username,user_id,display_name) VALUES(?,?,?)",
        ("uli", "u-uli", "Uli"),
    )
    cal = await env.cal_svc.create_calendar(name="C", owner_username="uli")
    now = datetime.now(UTC)
    ev = await env.cal_svc.create_event(
        calendar_id=cal.id,
        summary="UUID test",
        start=now.isoformat(),
        end=(now + timedelta(hours=1)).isoformat(),
        created_by="u-uli",
        client_event_uuid="abcdef0123456789abcdef0123456789",
    )
    assert ev.client_event_uuid == "abcdef0123456789abcdef0123456789"
    got = await env.cal_repo.get_event(ev.id)
    assert got is not None
    assert got.client_event_uuid == "abcdef0123456789abcdef0123456789"


async def test_create_event_normalises_uuid_with_dashes(env):
    """Canonical 8-4-4-4-12 dashed form is accepted + lowercased."""
    await env.db.enqueue(
        "INSERT OR IGNORE INTO users(username,user_id,display_name) VALUES(?,?,?)",
        ("vera", "u-vera", "Vera"),
    )
    cal = await env.cal_svc.create_calendar(name="C", owner_username="vera")
    now = datetime.now(UTC)
    ev = await env.cal_svc.create_event(
        calendar_id=cal.id,
        summary="dashed",
        start=now.isoformat(),
        end=(now + timedelta(hours=1)).isoformat(),
        created_by="u-vera",
        client_event_uuid="ABCDEF01-2345-6789-ABCD-EF0123456789",
    )
    assert ev.client_event_uuid == "abcdef01-2345-6789-abcd-ef0123456789"


async def test_create_event_rejects_malformed_uuid(env):
    """Garbage / overlong inputs collapse to ``None`` — the SPA's
    content-key fallback covers them and a malicious client can't pump
    arbitrary bytes into the column."""
    await env.db.enqueue(
        "INSERT OR IGNORE INTO users(username,user_id,display_name) VALUES(?,?,?)",
        ("walt", "u-walt", "Walt"),
    )
    cal = await env.cal_svc.create_calendar(name="C", owner_username="walt")
    now = datetime.now(UTC)
    for bad in (
        "",
        "not-a-uuid-yo",
        "g" * 32,  # right length, wrong charset
        "abcdef0123456789abcdef012345678",  # 31 chars
        "abcdef0123456789abcdef01234567890",  # 33 chars
        "x" * 200,
    ):
        ev = await env.cal_svc.create_event(
            calendar_id=cal.id,
            summary=f"bad-{bad[:4]}",
            start=now.isoformat(),
            end=(now + timedelta(hours=1)).isoformat(),
            created_by="u-walt",
            client_event_uuid=bad,
        )
        assert ev.client_event_uuid is None, bad


async def test_create_event_default_is_none(env):
    """No ``client_event_uuid`` parameter → row has ``NULL``."""
    await env.db.enqueue(
        "INSERT OR IGNORE INTO users(username,user_id,display_name) VALUES(?,?,?)",
        ("xena", "u-xena", "Xena"),
    )
    cal = await env.cal_svc.create_calendar(name="C", owner_username="xena")
    now = datetime.now(UTC)
    ev = await env.cal_svc.create_event(
        calendar_id=cal.id,
        summary="no uuid",
        start=now.isoformat(),
        end=(now + timedelta(hours=1)).isoformat(),
        created_by="u-xena",
    )
    assert ev.client_event_uuid is None


# ── Server-authoritative fan-out copies (#660 follow-up) ───────────────────


class _CopyRecordingBus:
    """Bus stub that records every published domain event."""

    def __init__(self):
        self.events = []

    def subscribe(self, *a, **kw):
        pass

    async def publish(self, event):
        self.events.append(event)


async def test_list_event_copies_batches_distinct_uuids(env):
    """``list_event_copies`` asks the repo ONCE for the distinct set of
    non-None ``client_event_uuid``s — never one call per event."""
    calls: list[list[str]] = []
    real = env.cal_repo.list_copies_for_client_event_uuids

    async def _spy(uuids):
        calls.append(list(uuids))
        return await real(uuids)

    env.cal_repo.list_copies_for_client_event_uuids = _spy  # type: ignore[method-assign]

    await _seed_user(env.db, "copyowner")
    cal = await env.cal_svc.create_calendar(name="C", owner_username="copyowner")
    now = datetime.now(UTC)
    grp = uuid.uuid4().hex
    ev = await env.cal_svc.create_event(
        calendar_id=cal.id,
        summary="Shared",
        start=now.isoformat(),
        end=(now + timedelta(hours=1)).isoformat(),
        created_by="uid-copyowner",
        client_event_uuid=grp,
    )
    plain = await env.cal_svc.create_event(
        calendar_id=cal.id,
        summary="Solo",
        start=now.isoformat(),
        end=(now + timedelta(hours=1)).isoformat(),
        created_by="uid-copyowner",
    )

    groups = await env.cal_svc.list_event_copies([ev, ev, plain])
    assert calls == [[grp]], calls
    assert set(groups) == {grp}
    assert [c.event_id for c in groups[grp]] == [ev.id]
    assert groups[grp][0].owner_username == "copyowner"
    assert isinstance(groups[grp], tuple)


async def test_list_event_copies_empty_input_skips_repo(env):
    """No events / no uuids → ``{}`` without touching the repo."""
    calls: list[list[str]] = []

    async def _spy(uuids):
        calls.append(list(uuids))
        return {}

    env.cal_repo.list_copies_for_client_event_uuids = _spy  # type: ignore[method-assign]

    await _seed_user(env.db, "emptyowner")
    cal = await env.cal_svc.create_calendar(name="C", owner_username="emptyowner")
    now = datetime.now(UTC)
    plain = await env.cal_svc.create_event(
        calendar_id=cal.id,
        summary="Solo",
        start=now.isoformat(),
        end=(now + timedelta(hours=1)).isoformat(),
        created_by="uid-emptyowner",
    )
    assert await env.cal_svc.list_event_copies([]) == {}
    assert await env.cal_svc.list_event_copies([plain]) == {}
    assert calls == []


async def test_create_event_twice_with_same_uuid_updates_in_place(env):
    """REGRESSION: a repeated POST of the same shared event (same
    ``(calendar_id, client_event_uuid)``) resolves to an UPDATE of the
    existing row instead of minting a duplicate copy."""
    await _seed_user(env.db, "dup")
    bus = _CopyRecordingBus()
    svc = CalendarService(env.cal_repo, bus=bus)
    cal = await svc.create_calendar(name="C", owner_username="dup")
    now = datetime.now(UTC)
    grp = uuid.uuid4().hex
    first = await svc.create_event(
        calendar_id=cal.id,
        summary="Picnic",
        start=now.isoformat(),
        end=(now + timedelta(hours=1)).isoformat(),
        created_by="uid-dup",
        client_event_uuid=grp,
    )
    bus.events.clear()
    second = await svc.create_event(
        calendar_id=cal.id,
        summary="Picnic — moved",
        start=(now + timedelta(hours=2)).isoformat(),
        end=(now + timedelta(hours=3)).isoformat(),
        created_by="uid-someone-else",
        client_event_uuid=grp,
        description="bring plates",
        location="The park",
    )

    assert second.id == first.id
    assert second.created_by == first.created_by == "uid-dup"
    assert second.summary == "Picnic — moved"
    assert second.description == "bring plates"
    assert second.location == "The park"
    assert second.client_event_uuid == grp

    rows = await env.db.fetchall(
        "SELECT id FROM calendar_events WHERE client_event_uuid=?", (grp,)
    )
    assert len(rows) == 1

    assert any(isinstance(e, CalendarEventUpdated) for e in bus.events)
    assert not any(isinstance(e, CalendarEventCreated) for e in bus.events)


async def test_create_event_resolve_to_update_federates_updated(federated_cal_env):
    """The resolve-to-update path federates
    ``PERSONAL_CALENDAR_EVENT_UPDATED``, not ``_CREATED``."""
    e = federated_cal_env
    cal = await e.cal_svc.create_calendar(name="Anna", owner_username="anna")
    await _seed_paired(e.db, instance_id="i_smith")
    await _seed_remote(
        e.db,
        instance_id="i_smith",
        user_id="u-bob",
        username="bob",
        display_name="Bob",
    )
    now = datetime.now(UTC)
    grp = uuid.uuid4().hex
    await e.cal_svc.create_event(
        calendar_id=cal.id,
        summary="Picnic",
        start=now.isoformat(),
        end=(now + timedelta(hours=1)).isoformat(),
        created_by="uid-anna",
        attendees=["u-bob"],
        client_event_uuid=grp,
    )
    e.sent.clear()
    await e.cal_svc.create_event(
        calendar_id=cal.id,
        summary="Picnic — moved",
        start=now.isoformat(),
        end=(now + timedelta(hours=1)).isoformat(),
        created_by="uid-anna",
        attendees=["u-bob"],
        client_event_uuid=grp,
    )
    kinds = [str(row[1]).upper() for row in e.sent]
    assert any("PERSONAL_CALENDAR_EVENT_UPDATED" in k for k in kinds), kinds
    assert not any("PERSONAL_CALENDAR_EVENT_CREATED" in k for k in kinds), kinds


async def test_create_event_resolve_to_update_applies_resolved_tz(federated_cal_env):
    """The second create re-resolves the create-time tz chain (explicit →
    users.tz → household → UTC) rather than silently keeping the old tz."""
    env = federated_cal_env
    await env.db.enqueue(
        "UPDATE users SET tz=? WHERE username=?", ("Europe/Berlin", "anna")
    )
    cal = await env.cal_svc.create_calendar(name="C", owner_username="anna")
    now = datetime.now(UTC)
    grp = uuid.uuid4().hex
    first = await env.cal_svc.create_event(
        calendar_id=cal.id,
        summary="A",
        start=now.isoformat(),
        end=(now + timedelta(hours=1)).isoformat(),
        created_by="uid-anna",
        client_event_uuid=grp,
        tz="America/New_York",
    )
    assert first.tz == "America/New_York"
    # No explicit tz on the retry → the chain resolves to the owner's tz,
    # not "keep whatever the row had".
    second = await env.cal_svc.create_event(
        calendar_id=cal.id,
        summary="A",
        start=now.isoformat(),
        end=(now + timedelta(hours=1)).isoformat(),
        created_by="uid-anna",
        client_event_uuid=grp,
    )
    assert second.id == first.id
    assert second.tz == "Europe/Berlin"


async def test_create_event_different_uuid_still_creates_second_row(env):
    """A different ``client_event_uuid`` (or none at all) keeps the
    legacy insert behaviour."""
    await _seed_user(env.db, "multi")
    cal = await env.cal_svc.create_calendar(name="C", owner_username="multi")
    now = datetime.now(UTC)
    a = await env.cal_svc.create_event(
        calendar_id=cal.id,
        summary="A",
        start=now.isoformat(),
        end=(now + timedelta(hours=1)).isoformat(),
        created_by="uid-multi",
        client_event_uuid=uuid.uuid4().hex,
    )
    b = await env.cal_svc.create_event(
        calendar_id=cal.id,
        summary="B",
        start=now.isoformat(),
        end=(now + timedelta(hours=1)).isoformat(),
        created_by="uid-multi",
        client_event_uuid=uuid.uuid4().hex,
    )
    c = await env.cal_svc.create_event(
        calendar_id=cal.id,
        summary="C",
        start=now.isoformat(),
        end=(now + timedelta(hours=1)).isoformat(),
        created_by="uid-multi",
    )
    d = await env.cal_svc.create_event(
        calendar_id=cal.id,
        summary="D",
        start=now.isoformat(),
        end=(now + timedelta(hours=1)).isoformat(),
        created_by="uid-multi",
    )
    assert len({a.id, b.id, c.id, d.id}) == 4


async def test_import_event_reports_created_then_updated(env):
    """``import_event`` creates on first sight of a key and updates the
    same row (file wins: cleared fields clear) on the next one."""
    await _seed_user(env.db, "imp")
    cal = await env.cal_svc.create_calendar(name="C", owner_username="imp")
    now = datetime.now(UTC)
    key = uuid.uuid4().hex
    first_in = CalendarEventCreate(
        summary="Dentist",
        start=now,
        end=now + timedelta(hours=1),
        description="bring card",
        client_event_uuid=key,
    )
    first, created = await env.cal_svc.import_event(
        calendar_id=cal.id, created_by="uid-imp", event=first_in
    )
    assert created is True
    assert first.client_event_uuid == key

    second, created = await env.cal_svc.import_event(
        calendar_id=cal.id,
        created_by="uid-imp",
        event=CalendarEventCreate(
            summary="Dentist (moved)",
            start=now + timedelta(days=1),
            end=now + timedelta(days=1, hours=1),
            client_event_uuid=key,
        ),
    )
    assert created is False
    assert second.id == first.id
    assert second.summary == "Dentist (moved)"
    assert second.description is None


async def test_import_event_without_key_always_creates(env):
    await _seed_user(env.db, "imp2")
    cal = await env.cal_svc.create_calendar(name="C", owner_username="imp2")
    now = datetime.now(UTC)
    ev = CalendarEventCreate(summary="X", start=now, end=now + timedelta(hours=1))
    a, ca = await env.cal_svc.import_event(
        calendar_id=cal.id, created_by="uid-imp2", event=ev
    )
    b, cb = await env.cal_svc.import_event(
        calendar_id=cal.id, created_by="uid-imp2", event=ev
    )
    assert (ca, cb) == (True, True)
    assert a.id != b.id


async def test_import_event_race_reports_updated(env):
    """The concurrent-insert retry path of an import counts as an update."""
    await _seed_user(env.db, "imprace")
    cal = await env.cal_svc.create_calendar(name="C", owner_username="imprace")
    now = datetime.now(UTC)
    ev = CalendarEventCreate(
        summary="Race",
        start=now,
        end=now + timedelta(hours=1),
        client_event_uuid=uuid.uuid4().hex,
    )
    first, _ = await env.cal_svc.import_event(
        calendar_id=cal.id, created_by="uid-imprace", event=ev
    )
    real_find = env.cal_repo.find_by_client_event_uuid
    calls = {"n": 0}

    async def _racy_find(calendar_id, client_event_uuid):
        calls["n"] += 1
        if calls["n"] == 1:
            return None
        return await real_find(calendar_id, client_event_uuid)

    env.cal_repo.find_by_client_event_uuid = _racy_find  # type: ignore[method-assign]
    second, created = await env.cal_svc.import_event(
        calendar_id=cal.id, created_by="uid-imprace", event=ev
    )
    assert created is False
    assert second.id == first.id


async def test_create_event_integrity_error_retries_as_update(env):
    """A racing double-submit that trips ``ux_calendar_events_fanout``
    between the lookup and the INSERT surfaces as an update, not a 500."""
    await _seed_user(env.db, "racer")
    cal = await env.cal_svc.create_calendar(name="C", owner_username="racer")
    now = datetime.now(UTC)
    grp = uuid.uuid4().hex
    first = await env.cal_svc.create_event(
        calendar_id=cal.id,
        summary="First",
        start=now.isoformat(),
        end=(now + timedelta(hours=1)).isoformat(),
        created_by="uid-racer",
        client_event_uuid=grp,
    )

    real_find = env.cal_repo.find_by_client_event_uuid
    state = {"first": True}

    async def _racy_find(calendar_id, client_event_uuid):
        # Simulate the concurrent writer landing *after* our lookup:
        # the pre-insert probe sees nothing, the INSERT then collides.
        if state["first"]:
            state["first"] = False
            return None
        return await real_find(calendar_id, client_event_uuid)

    env.cal_repo.find_by_client_event_uuid = _racy_find  # type: ignore[method-assign]

    real_save = env.cal_repo.save_event
    saves = {"n": 0}

    async def _colliding_save(event):
        saves["n"] += 1
        if saves["n"] == 1:
            raise sqlite3.IntegrityError(
                "UNIQUE constraint failed: index 'ux_calendar_events_fanout'"
            )
        return await real_save(event)

    env.cal_repo.save_event = _colliding_save  # type: ignore[method-assign]

    second = await env.cal_svc.create_event(
        calendar_id=cal.id,
        summary="Retried",
        start=now.isoformat(),
        end=(now + timedelta(hours=1)).isoformat(),
        created_by="uid-racer",
        client_event_uuid=grp,
    )
    assert second.id == first.id
    assert second.summary == "Retried"


async def test_update_event_rejects_uuid_already_used_on_calendar(env):
    """Stamping a ``client_event_uuid`` that another local row on the SAME
    calendar already occupies violates ``ux_calendar_events_fanout``.

    Two indistinguishable copies of one shared event on one calendar is a
    client error, so it surfaces as ``ValueError`` (→ 422), never a raw
    ``sqlite3.IntegrityError`` (→ 500).
    """
    await _seed_user(env.db, "clash")
    cal = await env.cal_svc.create_calendar(name="C", owner_username="clash")
    now = datetime.now(UTC)
    grp = uuid.uuid4().hex
    taken = await env.cal_svc.create_event(
        calendar_id=cal.id,
        summary="Taken",
        start=now.isoformat(),
        end=(now + timedelta(hours=1)).isoformat(),
        created_by="uid-clash",
        client_event_uuid=grp,
    )
    legacy = await env.cal_svc.create_event(
        calendar_id=cal.id,
        summary="Legacy",
        start=now.isoformat(),
        end=(now + timedelta(hours=1)).isoformat(),
        created_by="uid-clash",
    )
    with pytest.raises(ValueError):
        await env.cal_svc.update_event(
            legacy.id, client_event_uuid=grp, actor_user_id=legacy.created_by
        )
    # Neither row moved.
    assert (await env.cal_svc.get_event(legacy.id)).client_event_uuid is None
    assert (await env.cal_svc.get_event(taken.id)).client_event_uuid == grp


async def test_update_event_keeps_own_uuid_without_clashing(env):
    """Re-stamping an event with the uuid it already has is a no-op, not
    a self-collision against ``ux_calendar_events_fanout``."""
    await _seed_user(env.db, "selfsame")
    cal = await env.cal_svc.create_calendar(name="C", owner_username="selfsame")
    now = datetime.now(UTC)
    grp = uuid.uuid4().hex
    ev = await env.cal_svc.create_event(
        calendar_id=cal.id,
        summary="Mine",
        start=now.isoformat(),
        end=(now + timedelta(hours=1)).isoformat(),
        created_by="uid-selfsame",
        client_event_uuid=grp,
    )
    updated = await env.cal_svc.update_event(
        ev.id,
        summary="Mine, edited",
        client_event_uuid=grp,
        actor_user_id=ev.created_by,
    )
    assert updated.client_event_uuid == grp
    assert updated.summary == "Mine, edited"


async def test_update_event_reraises_unrelated_integrity_error(env):
    """Only ``ux_calendar_events_fanout`` maps to a 422.

    ``update_event`` relabels an ``IntegrityError`` as a ``ValueError``
    so a fan-out uuid collision surfaces as a 422 instead of a 500.
    That relabelling is index-specific: a future CHECK or FK violation
    on the same statement is a genuine server-side fault and must reach
    the caller unchanged, not be blamed on the client's uuid.
    """
    await _seed_user(env.db, "otherint")
    cal = await env.cal_svc.create_calendar(name="C", owner_username="otherint")
    now = datetime.now(UTC)
    ev = await env.cal_svc.create_event(
        calendar_id=cal.id,
        summary="Mine",
        start=now.isoformat(),
        end=(now + timedelta(hours=1)).isoformat(),
        created_by="uid-otherint",
    )

    async def _other_violation(event):
        raise sqlite3.IntegrityError(
            "CHECK constraint failed: ck_calendar_events_origin"
        )

    env.cal_repo.save_event = _other_violation  # type: ignore[method-assign]

    with pytest.raises(sqlite3.IntegrityError):
        await env.cal_svc.update_event(
            ev.id, summary="Edited", actor_user_id=ev.created_by
        )


# ─── ADMIN_ONLY space calendar (§4.3 feature access levels) ─────────────


async def _admin_only_calendar(env, *, posts_admin_only: bool = False):
    """``cal-ao``: owner / admin / moderator / member; one event made while
    the calendar was OPEN, then ``calendar_access`` flips to ADMIN_ONLY."""
    from socialhome.repositories.space_repo import SqliteSpaceRepo
    from socialhome.services.calendar_service import SpaceCalendarService

    await env.db.enqueue(
        """INSERT INTO spaces(id, name, owner_instance_id, owner_username,
           identity_public_key, config_sequence, space_type, join_mode)
           VALUES(?,?,?,?,?,0,'private','invite_only')""",
        ("cal-ao", "AO", env.iid, "o", generate_identity_keypair().public_key.hex()),
    )
    for uid, role in (
        ("u-owner", "owner"),
        ("u-admin", "admin"),
        ("u-mod", "moderator"),
        ("u-member", "member"),
    ):
        await env.db.enqueue(
            "INSERT INTO space_members(space_id, user_id, role) VALUES(?,?,?)",
            ("cal-ao", uid, role),
        )
    svc = SpaceCalendarService(env.space_cal_repo)
    svc.attach_space_repo(SqliteSpaceRepo(env.db))
    now = datetime.now(UTC)
    ev = await svc.create_event(
        space_id="cal-ao",
        summary="Picnic",
        start=now.isoformat(),
        end=(now + timedelta(hours=1)).isoformat(),
        created_by="u-member",
    )
    await env.db.enqueue(
        "UPDATE spaces SET calendar_access='admin_only'"
        + (", posts_access='admin_only'" if posts_admin_only else "")
        + " WHERE id='cal-ao'"
    )
    return svc, ev, now


@pytest.mark.parametrize("actor", ["u-member", "u-mod"])
@pytest.mark.parametrize("op", ["create", "update", "delete"])
async def test_admin_only_calendar_refuses_members_and_moderators(env, actor, op):
    from socialhome.domain.space import AccessAdminOnlyError

    svc, ev, now = await _admin_only_calendar(env)
    writes = {
        "create": lambda: svc.create_event(
            space_id="cal-ao",
            summary="Mine",
            start=now.isoformat(),
            end=(now + timedelta(hours=1)).isoformat(),
            created_by=actor,
        ),
        "update": lambda: svc.update_event(
            ev.id, space_id="cal-ao", actor_user_id=actor, summary="Changed"
        ),
        "delete": lambda: svc.delete_event(
            ev.id, space_id="cal-ao", actor_user_id=actor
        ),
    }
    with pytest.raises(AccessAdminOnlyError):
        await writes[op]()
    held = await env.space_cal_repo.get_event(ev.id)
    assert held is not None and held[1].summary == "Picnic"
    rows = await env.space_cal_repo.list_events_in_range(
        "cal-ao",
        start=now - timedelta(days=1),
        end=now + timedelta(days=1),
    )
    assert [e.id for e in rows] == [ev.id]


@pytest.mark.parametrize("actor", ["u-owner", "u-admin"])
async def test_admin_only_calendar_lets_admins_write(env, actor):
    svc, ev, now = await _admin_only_calendar(env)
    mine = await svc.create_event(
        space_id="cal-ao",
        summary="Admin's",
        start=now.isoformat(),
        end=(now + timedelta(hours=1)).isoformat(),
        created_by=actor,
    )
    up = await svc.update_event(
        ev.id, space_id="cal-ao", actor_user_id=actor, summary="Renamed"
    )
    assert up.summary == "Renamed"
    await svc.delete_event(mine.id, space_id="cal-ao", actor_user_id=actor)
    assert await env.space_cal_repo.get_event(mine.id) is None


async def test_admin_only_calendar_still_takes_rsvps(env):
    """RSVPs are never gated by the calendar level."""
    svc, ev, _now = await _admin_only_calendar(env)
    await svc.rsvp(
        event_id=ev.id,
        user_id="u-mod",
        status="going",
        occurrence_at=ev.start.isoformat(),
    )


async def test_a_member_cannot_announce_into_admin_only_posts(env):
    """``announce_in_feed`` mirrors the event as a post: with ``posts`` at
    ADMIN_ONLY a member's announcement is dropped at the source, while an
    admin's is kept."""
    svc, _ev, now = await _admin_only_calendar(env, posts_admin_only=True)
    await env.db.enqueue("UPDATE spaces SET calendar_access='open' WHERE id='cal-ao'")
    member_ev = await svc.create_event(
        space_id="cal-ao",
        summary="Member's",
        start=now.isoformat(),
        end=(now + timedelta(hours=1)).isoformat(),
        created_by="u-member",
        announce_in_feed=True,
    )
    assert member_ev.announce_in_feed is False
    admin_ev = await svc.create_event(
        space_id="cal-ao",
        summary="Admin's",
        start=now.isoformat(),
        end=(now + timedelta(hours=1)).isoformat(),
        created_by="u-admin",
        announce_in_feed=True,
    )
    assert admin_ev.announce_in_feed is True


async def test_calendar_writes_federate_their_actor(space_cal_env):
    """v_42: the actor rides inside every event create / update / delete
    payload so receivers check it against the space's ``calendar`` level."""
    env = space_cal_env

    class _FakeFed:
        def __init__(self):
            self.calls: list[tuple] = []

        async def broadcast_to_space_members(self, space_id, event_type, payload):
            self.calls.append((space_id, event_type, payload))

    fed = _FakeFed()
    env.space_cal_svc.attach_federation(fed)
    now = _SEED
    event = await env.space_cal_svc.create_event(
        space_id="sp-cal",
        summary="E",
        start=now.isoformat(),
        end=(now + timedelta(hours=1)).isoformat(),
        created_by="uid-alice",
    )
    await env.space_cal_svc.update_event(
        event.id, space_id="sp-cal", actor_user_id="uid-editor", summary="F"
    )
    await env.space_cal_svc.delete_event(
        event.id, space_id="sp-cal", actor_user_id="uid-deleter"
    )
    by_type = {
        c[1].value: c[2].get("actor_user_id")
        for c in fed.calls
        if c[1].value.startswith("space_calendar_event_")
    }
    assert by_type == {
        "space_calendar_event_created": "uid-alice",
        "space_calendar_event_updated": "uid-editor",
        "space_calendar_event_deleted": "uid-deleter",
    }


async def test_a_member_cannot_announce_past_a_moderated_posts_queue(env):
    """The mirrored card would skip the posts review queue, so under
    MODERATED a member's announcement is dropped too; a moderator's stays."""
    svc, _ev, now = await _admin_only_calendar(env)
    await env.db.enqueue(
        "UPDATE spaces SET calendar_access='open', posts_access='moderated'"
        " WHERE id='cal-ao'"
    )
    member_ev = await svc.create_event(
        space_id="cal-ao",
        summary="M",
        start=now.isoformat(),
        end=(now + timedelta(hours=1)).isoformat(),
        created_by="u-member",
        announce_in_feed=True,
    )
    mod_ev = await svc.create_event(
        space_id="cal-ao",
        summary="Mo",
        start=now.isoformat(),
        end=(now + timedelta(hours=1)).isoformat(),
        created_by="u-mod",
        announce_in_feed=True,
    )
    assert (member_ev.announce_in_feed, mod_ev.announce_in_feed) == (False, True)


async def test_announce_refusal_names_the_posts_level(env):
    """Why an announcement would be dropped: the posts level that keeps
    the creator from posting straight away — or None when nothing does."""
    svc, _ev, _now = await _admin_only_calendar(env, posts_admin_only=True)
    assert await svc.announce_refusal("cal-ao", "u-member") == "admin_only"
    assert await svc.announce_refusal("cal-ao", "u-admin") is None
    await env.db.enqueue("UPDATE spaces SET posts_access='moderated' WHERE id='cal-ao'")
    assert await svc.announce_refusal("cal-ao", "u-member") == "moderated"
    assert await svc.announce_refusal("cal-ao", "u-mod") is None
    await env.db.enqueue("UPDATE spaces SET posts_access='open' WHERE id='cal-ao'")
    assert await svc.announce_refusal("cal-ao", "u-member") is None


# ─── MODERATED space calendar (§4.3 review queue) ───────────────────────


async def _moderated_calendar(env):
    """``cal-ao`` hosted here with ``calendar_access`` MODERATED and the
    queue wired."""
    svc, ev, now = await _admin_only_calendar(env)
    await env.db.enqueue(
        "UPDATE spaces SET calendar_access='moderated', feature_calendar=1"
        " WHERE id='cal-ao'"
    )
    mod = SpaceModerationService(
        SqliteSpaceRepo(env.db),
        user_repo=SqliteUserRepo(env.db),
        own_instance_id=env.iid,
    )
    svc.attach_moderation(mod)
    handler = CalendarModerationHandler(svc)
    for action in (ContentAction.CREATE, ContentAction.EDIT, ContentAction.DELETE):
        mod.register("calendar", action, handler)
    return svc, mod, ev, now


async def _range(env, now):
    return await env.space_cal_repo.list_events_in_range(
        "cal-ao", start=now - timedelta(days=1), end=now + timedelta(days=1)
    )


async def test_moderated_member_event_create_queues_then_approves(env):
    svc, mod, ev, now = await _moderated_calendar(env)
    other = await svc.create_event(
        space_id="cal-ao",
        summary="Own",
        start=now.isoformat(),
        end=(now + timedelta(hours=1)).isoformat(),
        created_by="u-mod",
    )
    with pytest.raises(ContentQueuedForReview) as exc:
        await svc.create_event(
            space_id="cal-ao",
            summary="Pending",
            start=now.isoformat(),
            end=(now + timedelta(hours=1)).isoformat(),
            created_by="u-member",
        )
    assert {e.id for e in await _range(env, now)} == {ev.id, other.id}
    item = exc.value.item
    await mod.approve("cal-ao", item.id, actor_user_id="u-mod")
    held = await env.space_cal_repo.get_event(item.payload["target_id"])
    assert held is not None
    assert (held[1].summary, held[1].created_by) == ("Pending", "u-member")


async def test_moderated_others_event_edit_and_delete_queue(env):
    svc, mod, ev, now = await _moderated_calendar(env)
    theirs = await svc.create_event(
        space_id="cal-ao",
        summary="Owner's",
        start=now.isoformat(),
        end=(now + timedelta(hours=1)).isoformat(),
        created_by="u-owner",
        description="keep",
    )
    with pytest.raises(ContentQueuedForReview) as e:
        await svc.update_event(
            theirs.id, space_id="cal-ao", actor_user_id="u-member", summary="Changed"
        )
    described = await mod.describe(e.value.item, with_current=True)
    assert described["snapshot"] == {"summary": "Owner's"}
    assert described["preview"] == {"summary": "Changed"}
    assert (await env.space_cal_repo.get_event(theirs.id))[1].summary == "Owner's"
    await mod.approve("cal-ao", e.value.item.id, actor_user_id="u-mod")
    got = (await env.space_cal_repo.get_event(theirs.id))[1]
    assert (got.summary, got.description) == ("Changed", "keep")
    # The member's own event (made while OPEN) is theirs to edit.
    own = await svc.update_event(
        ev.id, space_id="cal-ao", actor_user_id="u-member", summary="Mine"
    )
    assert own.summary == "Mine"
    with pytest.raises(ContentQueuedForReview) as d:
        await svc.delete_event(theirs.id, space_id="cal-ao", actor_user_id="u-member")
    assert (await mod.describe(d.value.item))["preview"]["summary"] == "Changed"
    await mod.approve("cal-ao", d.value.item.id, actor_user_id="u-mod")
    assert await env.space_cal_repo.get_event(theirs.id) is None


async def test_a_reviewed_events_cover_is_released_with_the_real_guard(env):
    """Regression: with the media guard wired (as ``app.py`` does), the
    release re-checks the cover for the submitter after the approve has
    claimed the item — and the held item, the only row naming the file,
    no longer counted as theirs. Create and edit both release."""
    svc, mod, _ev, now = await _moderated_calendar(env)
    svc.attach_media_guard(MediaRefGuard(SqliteMediaReferenceRepo(env.db)))
    # A local submitter: one of this household's people (a ``users`` row).
    await env.db.enqueue(
        "INSERT INTO users(username, user_id, display_name) VALUES(?, ?, ?)",
        ("mia", "u-member", "Mia"),
    )
    with pytest.raises(ContentQueuedForReview) as exc:
        await svc.create_event(
            space_id="cal-ao",
            summary="Picnic",
            start=now.isoformat(),
            end=(now + timedelta(hours=1)).isoformat(),
            created_by="u-member",
            cover_url="api/media/held-cover.webp",
        )
    await mod.approve("cal-ao", exc.value.item.id, actor_user_id="u-mod")
    held = await env.space_cal_repo.get_event(exc.value.item.payload["target_id"])
    assert held is not None
    assert held[1].cover_url == "api/media/held-cover.webp"
    theirs = await svc.create_event(
        space_id="cal-ao",
        summary="Owner's",
        start=now.isoformat(),
        end=(now + timedelta(hours=1)).isoformat(),
        created_by="u-owner",
    )
    with pytest.raises(ContentQueuedForReview) as edit:
        await svc.update_event(
            theirs.id,
            space_id="cal-ao",
            actor_user_id="u-member",
            cover_url="api/media/new-cover.webp",
        )
    await mod.approve("cal-ao", edit.value.item.id, actor_user_id="u-mod")
    got = (await env.space_cal_repo.get_event(theirs.id))[1]
    assert got.cover_url == "api/media/new-cover.webp"


async def test_moderated_event_edit_of_deleted_event_410(env):
    svc, mod, _ev, now = await _moderated_calendar(env)
    theirs = await svc.create_event(
        space_id="cal-ao",
        summary="Owner's",
        start=now.isoformat(),
        end=(now + timedelta(hours=1)).isoformat(),
        created_by="u-owner",
    )
    with pytest.raises(ContentQueuedForReview) as e:
        await svc.update_event(
            theirs.id, space_id="cal-ao", actor_user_id="u-member", summary="x"
        )
    await svc.delete_event(theirs.id, space_id="cal-ao", actor_user_id="u-owner")
    with pytest.raises(ModerationTargetGoneError):
        await mod.approve("cal-ao", e.value.item.id, actor_user_id="u-mod")
    assert (await mod.get_item("cal-ao", e.value.item.id)).status is (
        ModerationStatus.EXPIRED
    )


async def test_moderated_event_create_reject_persists_nothing(env):
    svc, mod, ev, now = await _moderated_calendar(env)
    with pytest.raises(ContentQueuedForReview) as exc:
        await svc.create_event(
            space_id="cal-ao",
            summary="No",
            start=now.isoformat(),
            end=(now + timedelta(hours=1)).isoformat(),
            created_by="u-member",
        )
    await mod.reject("cal-ao", exc.value.item.id, actor_user_id="u-mod", reason="dup")
    assert [e.id for e in await _range(env, now)] == [ev.id]


async def test_announce_under_moderated_posts_queues_the_card(env):
    """The event saves; its feed card waits in the posts queue."""

    class _Recorder:
        def __init__(self) -> None:
            self.calls: list[dict] = []

        async def submit(self, space, **kw):
            self.calls.append(kw)

    svc, _ev, now = await _admin_only_calendar(env)
    await env.db.enqueue(
        "UPDATE spaces SET calendar_access='open', posts_access='moderated'"
        " WHERE id='cal-ao'"
    )
    rec = _Recorder()
    svc.attach_moderation(rec)
    saved = await svc.create_event(
        space_id="cal-ao",
        summary="Party",
        start=now.isoformat(),
        end=(now + timedelta(hours=1)).isoformat(),
        created_by="u-member",
        announce_in_feed=True,
    )
    assert saved.announce_in_feed is False
    assert await env.space_cal_repo.get_event(saved.id) is not None
    [call] = rec.calls
    assert call["feature"] == "posts" and call["action"] is ContentAction.CREATE
    assert call["submitted_by"] == "u-member"
    assert call["payload"]["type"] == "event"
    assert call["payload"]["linked_event_id"] == saved.id
    # The card's post id is owner-bound to the event's creator (v_36).
    assert (
        check_owner_bound_id(
            SPACE_POST_KIND,
            call["payload"]["target_id"],
            space_id="cal-ao",
            owner_user_id="u-member",
        )
        is OwnerBinding.VALID
    )


async def test_moderated_event_create_landed_then_federation_failed_stays_approved(
    env, monkeypatch
):
    """Adversarial review I2(d): the event was saved, then a later step
    (federation / announce) raised — the item stays APPROVED, not pending."""
    svc, mod, _ev, now = await _moderated_calendar(env)
    with pytest.raises(ContentQueuedForReview) as exc:
        await svc.create_event(
            space_id="cal-ao",
            summary="Saved anyway",
            start=now.isoformat(),
            end=(now + timedelta(hours=1)).isoformat(),
            created_by="u-member",
        )

    async def boom(self, **kw):
        raise RuntimeError("outbox down")

    monkeypatch.setattr(
        calendar_service_module.SpaceCalendarService,
        "_publish_federation_event_saved",
        boom,
    )
    result = await mod.approve("cal-ao", exc.value.item.id, actor_user_id="u-mod")
    assert result.complete is False
    assert await env.space_cal_repo.get_event(exc.value.item.payload["target_id"])
    assert (await mod.get_item("cal-ao", exc.value.item.id)).status is (
        ModerationStatus.APPROVED
    )


class _RecordingFed:
    def __init__(self):
        self.calls: list[tuple] = []
        #: ``(legacy_payload, legacy_below)`` per call.
        self.legacy: list[tuple] = []

    async def broadcast_to_space_members(
        self, space_id, event_type, payload, *, legacy_payload=None, legacy_below=None
    ):
        self.calls.append((space_id, event_type, payload))
        self.legacy.append((legacy_payload, legacy_below))


async def test_a_released_event_sends_its_cap_only_to_v56(space_cal_env):
    """A release is checked field by field and fails closed: the cap goes to
    a v_56 household, an older one gets the release without the field."""
    env = space_cal_env
    fed = _RecordingFed()
    env.space_cal_svc.attach_federation(fed)
    with release_scope(item_id="item-cap", approved_by="uid-mod"):
        await env.space_cal_svc.create_event(
            space_id="sp-cal",
            summary="Workshop",
            start=_SEED.isoformat(),
            end=(_SEED + timedelta(hours=1)).isoformat(),
            created_by="uid-alice",
            capacity=10,
        )
    (_sp, _type, payload), (legacy, below) = fed.calls[0], fed.legacy[0]
    assert payload["capacity"] == 10 and "moderation" in payload
    assert "capacity" not in legacy and legacy["moderation"] == payload["moderation"]
    assert below == 56
    # Released on the creator's own household: their "going" goes out too.
    assert any(
        c[1] is FederationEventType.SPACE_RSVP_UPDATED
        and c[2]["user_id"] == "uid-alice"
        for c in fed.calls
    )
    # Outside a release: one payload for everybody, cap included.
    await env.space_cal_svc.create_event(
        space_id="sp-cal",
        summary="Open",
        start=_SEED.isoformat(),
        end=(_SEED + timedelta(hours=1)).isoformat(),
        created_by="uid-alice",
        capacity=3,
    )
    # (The creator's "going" follows the event as its own SPACE_RSVP_UPDATED.)
    last = max(
        i
        for i, c in enumerate(fed.calls)
        if c[1] is FederationEventType.SPACE_CALENDAR_EVENT_CREATED
    )
    assert fed.calls[last][2]["capacity"] == 3 and fed.legacy[last] == (None, None)


async def test_a_released_event_carries_the_approval_block(space_cal_env):
    """v_43: an event written by a moderation release names the release
    inside the sealed payload — create, update and delete."""
    env = space_cal_env
    fed = _RecordingFed()
    env.space_cal_svc.attach_federation(fed)
    start = datetime.now(UTC) + timedelta(days=1)
    with release_scope("item-9", "uid-alice"):
        event = await env.space_cal_svc.create_event(
            space_id="sp-cal",
            summary="Reviewed",
            start=start.isoformat(),
            end=(start + timedelta(hours=1)).isoformat(),
            created_by="uid-alice",
            approved_by="uid-alice",
        )
        await env.space_cal_svc.update_event(
            event.id,
            actor_user_id="uid-alice",
            space_id="sp-cal",
            summary="Reviewed 2",
            approved_by="uid-alice",
        )
        await env.space_cal_svc.delete_event(
            event.id,
            actor_user_id="uid-alice",
            space_id="sp-cal",
            approved_by="uid-alice",
        )
    writes = [c for c in fed.calls if "rsvp" not in c[1].value]
    assert [c[1].value for c in writes] == [
        "space_calendar_event_created",
        "space_calendar_event_updated",
        "space_calendar_event_deleted",
    ]
    block = {"item_id": "item-9", "approved_by": "uid-alice"}
    assert all(c[2].get("moderation") == block for c in writes)


async def test_an_event_released_for_a_remote_creator_rsvps_nobody(space_cal_env):
    """An approver household releasing a REMOTE member's event cannot speak
    for them: no automatic "going" RSVP is recorded or federated for the
    creator here (their own household never could accept it)."""
    env = space_cal_env
    fed = _RecordingFed()
    env.space_cal_svc.attach_federation(fed)
    start = datetime.now(UTC) + timedelta(days=1)
    with release_scope("item-9", "uid-alice"):
        event = await env.space_cal_svc.create_event(
            space_id="sp-cal",
            summary="Theirs",
            start=start.isoformat(),
            end=(start + timedelta(hours=1)).isoformat(),
            created_by="u-remote",
            approved_by="uid-alice",
        )
    assert await env.space_cal_svc.list_rsvps(event.id) == []
    assert not [c for c in fed.calls if "rsvp" in c[1].value]


async def test_can_edit_events_hints_each_row_by_ownership(env):
    """``can_edit_events``: one hint per event, in order — under ADMIN_ONLY
    only the owner / admins, under MODERATED every writer (a change to
    somebody else's event queues), never a subscriber; empty in → empty
    out."""
    svc, ev, now = await _admin_only_calendar(env)
    await env.db.enqueue("UPDATE spaces SET calendar_access='open' WHERE id='cal-ao'")
    admins = await svc.create_event(
        space_id="cal-ao",
        summary="Admin's",
        start=now.isoformat(),
        end=(now + timedelta(hours=1)).isoformat(),
        created_by="u-admin",
    )
    await env.db.enqueue(
        "UPDATE spaces SET calendar_access='admin_only' WHERE id='cal-ao'"
    )
    events = [ev, admins]
    assert await svc.can_edit_events("cal-ao", "u-member", events) == [False, False]
    assert await svc.can_edit_events("cal-ao", "u-mod", events) == [False, False]
    assert await svc.can_edit_events("cal-ao", "u-admin", events) == [True, True]
    assert await svc.can_edit_event("cal-ao", "u-owner", ev) is True
    await env.db.enqueue(
        "UPDATE spaces SET calendar_access='moderated' WHERE id='cal-ao'"
    )
    assert await svc.can_edit_events("cal-ao", "u-member", events) == [True, True]
    await env.db.enqueue(
        "UPDATE space_members SET role='subscriber' WHERE user_id='u-member'"
    )
    assert await svc.can_edit_events("cal-ao", "u-member", events) == [False, False]
    assert await svc.can_edit_events("cal-ao", "u-admin", []) == []


# ── Local media only (docs/principles.md "No third-party fetches") ───────


async def test_event_cover_must_be_local_media(env):
    """An event cover is an ``<img>`` source for every viewer and receivers
    drop a remote one — create and edit refuse it (422)."""
    await env.db.enqueue(
        "INSERT INTO users(username, user_id, display_name) VALUES(?,?,?)",
        ("anna", "uid-anna", "Anna"),
    )
    cal = await env.cal_svc.create_calendar(name="Personal", owner_username="anna")
    now = datetime.now(UTC)
    with pytest.raises(InvalidMediaRefError) as ei:
        await env.cal_svc.create_event(
            calendar_id=cal.id,
            summary="Lunch",
            start=now.isoformat(),
            end=(now + timedelta(hours=1)).isoformat(),
            created_by="uid-anna",
            cover_url="https://cdn.example/cover.jpg",
        )
    assert ei.value.detail.startswith("cover_url ")
    ev = await env.cal_svc.create_event(
        calendar_id=cal.id,
        summary="Lunch",
        start=now.isoformat(),
        end=(now + timedelta(hours=1)).isoformat(),
        created_by="uid-anna",
        cover_url="/api/media/c.webp?exp=1&sig=x",
    )
    assert ev.cover_url == "/api/media/c.webp"
    with pytest.raises(InvalidMediaRefError):
        await env.cal_svc.update_event(
            ev.id, cover_url="//evil.example/c.jpg", actor_user_id=ev.created_by
        )
    # Clearing stays allowed.
    cleared = await env.cal_svc.update_event(
        ev.id, cover_url=None, actor_user_id=ev.created_by
    )
    assert cleared.cover_url is None


_LEGACY_COVER = "https://cdn.example/old-cover.jpg"


async def _personal_event_with_legacy_cover(env):
    """A personal event whose stored cover predates the local-only rule."""
    await env.db.enqueue(
        "INSERT INTO users(username, user_id, display_name) VALUES(?,?,?)",
        ("anna", "uid-anna", "Anna"),
    )
    cal = await env.cal_svc.create_calendar(name="Personal", owner_username="anna")
    now = datetime.now(UTC)
    ev = await env.cal_svc.create_event(
        calendar_id=cal.id,
        summary="Lunch",
        start=now.isoformat(),
        end=(now + timedelta(hours=1)).isoformat(),
        created_by="uid-anna",
    )
    await env.db.enqueue(
        "UPDATE calendar_events SET cover_url=? WHERE id=?", (_LEGACY_COVER, ev.id)
    )
    return ev


@pytest.mark.parametrize(
    ("cover_kw", "want_cover"),
    [
        ({}, _LEGACY_COVER),
        ({"cover_url": _LEGACY_COVER}, _LEGACY_COVER),
        ({"cover_url": None}, None),
    ],
)
async def test_event_with_legacy_external_cover_stays_editable(
    env, cover_kw, want_cover
):
    """An event stored with an external cover before the rule can still be
    edited: omitting the cover, echoing the stored value back (an older
    client) or clearing it all succeed — only a *new* non-local cover is
    refused."""
    ev = await _personal_event_with_legacy_cover(env)
    up = await env.cal_svc.update_event(
        ev.id, summary="Brunch", **cover_kw, actor_user_id=ev.created_by
    )
    assert up.summary == "Brunch"
    assert up.cover_url == want_cover
    with pytest.raises(InvalidMediaRefError):
        await env.cal_svc.update_event(
            ev.id, cover_url="https://other.example/x.jpg", actor_user_id=ev.created_by
        )


@pytest.mark.parametrize(
    ("cover_kw", "want_cover"),
    [
        ({}, _LEGACY_COVER),
        ({"cover_url": _LEGACY_COVER}, _LEGACY_COVER),
        ({"cover_url": None}, None),
    ],
)
async def test_space_event_with_legacy_external_cover_stays_editable(
    space_cal_env, cover_kw, want_cover
):
    env = space_cal_env
    now = _SEED
    ev = await env.space_cal_svc.create_event(
        space_id="sp-cal",
        summary="Drinks",
        start=now.isoformat(),
        end=(now + timedelta(hours=1)).isoformat(),
        created_by="uid-alice",
    )
    await env.db.enqueue(
        "UPDATE space_calendar_events SET cover_url=? WHERE id=?",
        (_LEGACY_COVER, ev.id),
    )
    up = await env.space_cal_svc.update_event(
        ev.id,
        actor_user_id="u-test",
        space_id=ev.calendar_id,
        summary="Dinner",
        **cover_kw,
    )
    assert up.summary == "Dinner"
    assert up.cover_url == want_cover
    with pytest.raises(InvalidMediaRefError):
        await env.space_cal_svc.update_event(
            ev.id,
            actor_user_id="u-test",
            space_id=ev.calendar_id,
            cover_url="//other.example/x.jpg",
        )


@pytest.mark.parametrize("bad", [True, False, 1.5, "3", -1])
async def test_a_capacity_must_be_a_non_negative_integer(space_cal_env, bad):
    """``capacity: true`` (a bool is an int to Python) or a string would
    reach the database and the wire as something the moderation rule and
    the receiving households read differently — refused at the service."""
    env = space_cal_env
    with pytest.raises(ValueError):
        await env.space_cal_svc.create_event(
            space_id="sp-cal",
            summary="X",
            start=_SEED.isoformat(),
            end=(_SEED + timedelta(hours=1)).isoformat(),
            created_by="uid-alice",
            capacity=bad,
        )


def test_a_reviewed_edits_capacity_is_normalised_like_update_event():
    """The queue keeps an edit as the host will apply it: ``clear_capacity``
    wins over a cap (as ``update_event``), a ``null`` cap is no change, and a
    cap that is not a non-negative integer is refused."""
    handler = CalendarModerationHandler(None)  # type: ignore[arg-type]

    def _patch(raw: dict) -> dict:
        return handler.validate(
            None,  # type: ignore[arg-type]
            {"entity": "event", "target_id": "ev-1", "patch": raw},
        )["patch"]

    assert _patch({"capacity": 5, "clear_capacity": True}) == {"clear_capacity": True}
    assert _patch({"capacity": None, "summary": "S"}) == {"summary": "S"}
    assert _patch({"capacity": 0}) == {"capacity": 0}
    assert _patch({"clear_capacity": False, "summary": "S"}) == {"summary": "S"}
    for bad in ({"capacity": True}, {"capacity": "4"}, {"capacity": -2}):
        with pytest.raises(ValueError):
            _patch(bad)
    with pytest.raises(ValueError):
        _patch({"capacity": None})  # nothing left to change
    with pytest.raises(ValueError):
        handler.validate(
            None,  # type: ignore[arg-type]
            {"entity": "event", "target_id": "ev-1", "summary": "S", "capacity": True},
        )


# ─── All-day events created without a tz name the day they were sent with ──


async def test_all_day_without_tz_keeps_the_day_its_offset_names(federated_cal_env):
    """A household on UTC (no tz chosen yet) gets an all-day "20–23 Oct"
    from a client in +02:00 with no ``tz``. Reading the instants put it
    on 19–23 Oct — a day early. The day as written is the day stored."""
    env = federated_cal_env
    cal = await env.cal_svc.create_calendar(name="Family", owner_username="anna")
    ev = await env.cal_svc.create_event(
        calendar_id=cal.id,
        summary="Trip",
        start="2026-10-20T00:00:00+02:00",
        end="2026-10-23T23:59:00+02:00",
        created_by="uid-anna",
        all_day=True,
    )
    assert ev.tz == "UTC"
    assert ev.start == datetime(2026, 10, 20, tzinfo=UTC)
    assert ev.end == datetime(2026, 10, 24, tzinfo=UTC)


async def test_all_day_without_tz_is_anchored_to_the_resolved_zone(federated_cal_env):
    env = federated_cal_env
    await env.db.enqueue("UPDATE users SET tz='Europe/Zurich' WHERE username='anna'")
    cal = await env.cal_svc.create_calendar(name="Family", owner_username="anna")
    ev = await env.cal_svc.create_event(
        calendar_id=cal.id,
        summary="Day off",
        start="2026-10-29T00:00:00",
        end="2026-10-29T23:59:59",
        created_by="uid-anna",
        all_day=True,
    )
    assert ev.tz == "Europe/Zurich"
    # 29 Oct in Zurich — not 29 Oct 01:00 → 30 Oct 00:59 (two days).
    assert ev.start == datetime(2026, 10, 28, 23, 0, tzinfo=UTC)
    assert ev.end == datetime(2026, 10, 29, 23, 0, tzinfo=UTC)
    # A PATCH without a tz follows the same rule in the event's own zone.
    moved = await env.cal_svc.update_event(
        ev.id,
        start="2026-10-30T00:00:00+00:00",
        end="2026-10-30T23:59:00+00:00",
        actor_user_id=ev.created_by,
    )
    assert moved.start == datetime(2026, 10, 29, 23, 0, tzinfo=UTC)
    assert moved.end == datetime(2026, 10, 30, 23, 0, tzinfo=UTC)


async def test_all_day_with_an_explicit_tz_and_timed_events_are_unchanged(
    federated_cal_env,
):
    """The SPA's shape — UTC instants of local 00:00 / 23:59 plus ``tz`` —
    and every timed event keep the instants they were sent with."""
    env = federated_cal_env
    cal = await env.cal_svc.create_calendar(name="Family", owner_username="anna")
    spa = await env.cal_svc.create_event(
        calendar_id=cal.id,
        summary="1 May",
        start="2026-04-30T22:00:00.000Z",
        end="2026-05-01T21:59:00.000Z",
        created_by="uid-anna",
        all_day=True,
        tz="Europe/Zurich",
    )
    assert spa.start == datetime(2026, 4, 30, 22, 0, tzinfo=UTC)
    assert spa.end == datetime(2026, 5, 1, 21, 59, tzinfo=UTC)
    timed = await env.cal_svc.create_event(
        calendar_id=cal.id,
        summary="Dinner",
        start="2026-10-20T19:00:00+02:00",
        end="2026-10-20T21:00:00+02:00",
        created_by="uid-anna",
    )
    assert timed.start == datetime(2026, 10, 20, 17, 0, tzinfo=UTC)


async def test_space_all_day_without_tz_names_the_day_sent(space_cal_env):
    """The schedule-poll bridge sends an all-day slot as UTC midnight →
    23:59 with no tz; in a Zurich space that read as two days."""
    env = space_cal_env
    await env.db.enqueue("UPDATE spaces SET tz='Europe/Zurich' WHERE id='sp-cal'")
    ev = await env.space_cal_svc.create_event(
        space_id="sp-cal",
        summary="Picked slot",
        start="2026-10-20T00:00:00+00:00",
        end="2026-10-20T23:59:00+00:00",
        created_by="uid-alice",
        all_day=True,
    )
    assert ev.tz == "Europe/Zurich"
    assert ev.start == datetime(2026, 10, 19, 22, 0, tzinfo=UTC)
    assert ev.end == datetime(2026, 10, 20, 22, 0, tzinfo=UTC)


# ─── Event moved / cancelled: who hears of it (live finding #3) ─────────


async def _event_with_answers(env):
    """A space event created by alice with an answer of every kind."""
    now = (datetime.now(UTC) + timedelta(days=2)).replace(microsecond=0)
    event = await env.space_cal_svc.create_event(
        space_id="sp-cal",
        summary="Flea market",
        start=now.isoformat(),
        end=(now + timedelta(hours=2)).isoformat(),
        created_by="uid-alice",
    )
    for uid, status in (
        ("uid-alice", RSVPStatus.GOING),
        ("uid-going", RSVPStatus.GOING),
        ("uid-maybe", RSVPStatus.MAYBE),
        ("uid-wait", RSVPStatus.WAITLIST),
        ("uid-no", RSVPStatus.DECLINED),
    ):
        await env.space_cal_repo.upsert_rsvp(
            CalendarRSVP(
                event_id=event.id,
                user_id=uid,
                status=status,
                updated_at=now.isoformat(),
                occurrence_at=event.start.isoformat(),
            ),
            space_id="sp-cal",
        )
    seen: list = []

    async def _capture(evt):
        seen.append(evt)

    env.bus.subscribe(CalendarEventUpdated, _capture)
    env.bus.subscribe(CalendarEventDeleted, _capture)
    return event, now, seen


async def test_delete_event_names_its_actor_and_everyone_still_coming(space_cal_env):
    """Regression: the cancel cohort left out ``maybe`` and named no actor,
    so the person who cancelled was told of their own change."""
    env = space_cal_env
    event, _now, seen = await _event_with_answers(env)
    await env.space_cal_svc.delete_event(
        event.id, actor_user_id="uid-alice", space_id="sp-cal"
    )
    (deleted,) = [e for e in seen if isinstance(e, CalendarEventDeleted)]
    assert deleted.actor_user_id == "uid-alice"
    assert deleted.summary == "Flea market"
    assert set(deleted.notify_user_ids) == {
        "uid-alice",
        "uid-going",
        "uid-maybe",
        "uid-wait",
    }


async def test_update_event_names_its_actor_and_material_changes(space_cal_env):
    env = space_cal_env
    event, now, seen = await _event_with_answers(env)
    later = now + timedelta(hours=3)
    await env.space_cal_svc.update_event(
        event.id,
        actor_user_id="uid-alice",
        space_id="sp-cal",
        start=later.isoformat(),
        end=(later + timedelta(hours=1)).isoformat(),
        description="bring cash",
    )
    (updated,) = [e for e in seen if isinstance(e, CalendarEventUpdated)]
    assert updated.actor_user_id == "uid-alice"
    assert updated.material_changes == ("start", "end")


# ── v_80 — a cover for members who read the space through a GFS ─────────


class _CoverPlan:
    def wire(self):
        return {
            "cover.webp": {"blob_id": "d" * 64, "suite": "s", "epoch": 0, "size": 9}
        }


class _CoverMediaGfs:
    def __init__(self, readers=("peer-e",)):
        self.readers = set(readers)
        self.planned: list = []
        self.items: list = []
        self.uploaded: list = []

    async def plan(self, space_id, urls, *, item_id, followers, author_user_id=""):
        self.planned.append((space_id, list(urls), followers))
        self.items.append(item_id)
        return _CoverPlan()

    async def is_relay_reader(self, iid):
        return iid in self.readers

    async def upload(self, plan, *, author_user_id=""):
        self.uploaded.append(plan)


class _PerPeerFed:
    _own_instance_id = "self-instance"

    def __init__(self):
        self.calls: list = []

    async def broadcast_to_space_members(self, space_id, event_type, payload, **kw):
        self.calls.append((event_type, payload, kw))


async def test_a_new_cover_carries_media_refs_for_every_household(space_cal_env):
    env = space_cal_env
    fed = _PerPeerFed()
    env.space_cal_svc.attach_federation(fed)
    media = _CoverMediaGfs()
    env.space_cal_svc.attach_media_gfs(media)
    created_event = await env.space_cal_svc.create_event(
        space_id="sp-cal",
        summary="Picnic",
        start=_SEED.isoformat(),
        end=(_SEED + timedelta(hours=1)).isoformat(),
        created_by="uid-alice",
        cover_url="api/media/cover.webp",
    )
    assert media.planned == [("sp-cal", ["api/media/cover.webp"], False)]
    assert media.items == [created_event.id]  # sealed for the event itself
    created = [c for c in fed.calls if c[0].value == "space_calendar_event_created"]
    _evt, payload, kw = created[0]
    # v_97 — every household of the GFS space reads the cover from the GFS
    # cache: the descriptor rides the one shared payload.
    assert payload["media_refs"] == _CoverPlan().wire()
    assert "per_peer" not in kw
    assert len(media.uploaded) == 1


async def test_a_released_cover_reaches_every_kind_of_member_household(env):
    """A reviewed event's cover, once approved (with the real media guard),
    goes the way any new cover goes: the bytes to every other member
    household (paired or mesh-reached — ``space_instances``), and the GFS
    descriptor to a member that joined by link and reads through the GFS."""
    svc, mod, _ev, now = await _moderated_calendar(env)
    svc.attach_media_guard(MediaRefGuard(SqliteMediaReferenceRepo(env.db)))
    # A local submitter: one of this household's people (a ``users`` row).
    await env.db.enqueue(
        "INSERT INTO users(username, user_id, display_name) VALUES(?, ?, ?)",
        ("mia", "u-member", "Mia"),
    )
    for iid in ("self-instance", "peer-b", "peer-c"):
        await env.db.enqueue(
            "INSERT INTO space_instances(space_id, instance_id) VALUES(?, ?)",
            ("cal-ao", iid),
        )
    fed = _PerPeerFed()
    fed.own_instance_id = "self-instance"  # type: ignore[attr-defined]
    svc.attach_federation(fed)
    sync = _FakeMediaSync()
    svc.attach_media_sync(sync)
    media = _CoverMediaGfs()
    svc.attach_media_gfs(media)
    with pytest.raises(ContentQueuedForReview) as exc:
        await svc.create_event(
            space_id="cal-ao",
            summary="Picnic",
            start=now.isoformat(),
            end=(now + timedelta(hours=1)).isoformat(),
            created_by="u-member",
            cover_url="api/media/cover.webp",
        )
    assert sync.calls == [] and media.planned == []  # nothing before approval
    await mod.approve("cal-ao", exc.value.item.id, actor_user_id="u-mod")
    target = exc.value.item.payload["target_id"]
    (call,) = sync.calls
    assert call["correlation_id"] == target
    assert call["media_urls"] == ["api/media/cover.webp"]
    assert sorted(call["target_instance_ids"]) == ["peer-b", "peer-c"]
    assert media.planned == [("cal-ao", ["api/media/cover.webp"], False)]
    created = [c for c in fed.calls if c[0].value == "space_calendar_event_created"]
    _evt, payload, _kw = created[0]
    assert payload["cover_url"] == "api/media/cover.webp"
    assert payload["media_refs"] == _CoverPlan().wire()


async def test_an_unchanged_cover_plans_nothing_on_edit(space_cal_env):
    env = space_cal_env
    fed = _PerPeerFed()
    env.space_cal_svc.attach_federation(fed)
    media = _CoverMediaGfs()
    env.space_cal_svc.attach_media_gfs(media)
    event = await env.space_cal_svc.create_event(
        space_id="sp-cal",
        summary="Picnic",
        start=_SEED.isoformat(),
        end=(_SEED + timedelta(hours=1)).isoformat(),
        created_by="uid-alice",
        cover_url="api/media/cover.webp",
    )
    media.planned.clear()
    await env.space_cal_svc.update_event(
        event.id, space_id="sp-cal", actor_user_id="uid-alice", summary="Picnic!"
    )
    assert media.planned == []
    await env.space_cal_svc.update_event(
        event.id,
        space_id="sp-cal",
        actor_user_id="uid-alice",
        cover_url="api/media/new-cover.webp",
    )
    assert media.planned == [("sp-cal", ["api/media/new-cover.webp"], False)]


# ─── Registry tripwire: every registered field ships ─────────────────────


async def test_an_events_every_registered_field_ships(space_cal_env):
    env = space_cal_env
    sync = await _with_cover_shipping(env)
    urls = expected_urls("calendar", stored_only=True)
    await env.space_cal_svc.create_event(
        space_id="sp-cal",
        summary="Picnic",
        start=_SEED.isoformat(),
        end=(_SEED + timedelta(hours=1)).isoformat(),
        created_by="uid-alice",
        cover_url=urls[0],
    )
    assert [c["media_urls"] for c in sync.calls] == [urls]


class _CopyGuard:
    """Review H3e — a media guard that lets every file be named and gives
    ``shared.webp`` a copy of its own (``own-shared.webp``) for the space,
    recording what each write asked for."""

    def __init__(self) -> None:
        self.asked: list[tuple[str, list]] = []

    async def require_openable(self, refs, *, user_id, field="media_url"):
        return None

    async def space_copies(self, refs, *, space_id):
        self.asked.append((space_id, [r for r in refs if r]))

        def rename(value):
            if value and "shared.webp" in value:
                return value.replace("shared.webp", "own-shared.webp")
            return value

        return rename


async def test_an_edited_cover_named_elsewhere_gets_a_copy_of_its_own(env):
    """Review H3e — a space event's EDITED cover goes through the same
    copy as a created one: a file another place names too becomes the
    space's own (only the GFS cache may carry it, under the space key)."""
    svc, ev, _now = await _admin_only_calendar(env)
    guard = _CopyGuard()
    svc.attach_media_guard(guard)  # type: ignore[arg-type]
    updated = await svc.update_event(
        ev.id,
        space_id="cal-ao",
        actor_user_id="u-owner",
        cover_url="api/media/shared.webp",
    )
    assert updated.cover_url == "api/media/own-shared.webp"
    assert guard.asked[-1] == ("cal-ao", ["api/media/shared.webp"])


async def test_an_ended_invite_takes_no_answer_change(federated_cal_env):
    """As on a space event (``RSVP_PAST``): once a one-off invite has
    ended, its answer is history — neither given nor withdrawn, and
    nothing goes to the organiser."""
    e = federated_cal_env
    invite = await _seed_remote_invite(e)
    await e.cal_svc.set_rsvp(event_id=invite.id, user_id="uid-anna", status="accepted")
    past = datetime.now(UTC) - timedelta(days=2)
    await e.cal_repo.save_event(
        replace(invite, start=past, end=past + timedelta(hours=2))
    )
    e.sent.clear()
    with pytest.raises(RsvpPastError):
        await e.cal_svc.set_rsvp(
            event_id=invite.id, user_id="uid-anna", status="declined"
        )
    with pytest.raises(RsvpPastError):
        await e.cal_svc.clear_rsvp(event_id=invite.id, user_id="uid-anna")
    assert [r.status for r in await e.cal_repo.list_rsvps(invite.id)] == ["accepted"]
    assert e.sent == []


async def test_a_guardian_block_keeps_an_invitee_from_answering(federated_cal_env):
    """§CP.F2: a guardian block separates Anna from the organiser, so her
    answer — a message to him — is refused like a DM would be; nothing is
    stored or sent."""
    e = federated_cal_env
    invite = await _seed_remote_invite(e)

    class _Guardian:
        def register_gate(self, _gate) -> None:
            pass

        async def is_guardian_blocked(self, a: str, b: str) -> bool:
            return {a, b} == {"uid-anna", "u-bob-remote"}

    e.cal_svc.attach_child_protection(_Guardian())
    e.sent.clear()
    with pytest.raises(InviteAnswerRefusedError):
        await e.cal_svc.set_rsvp(
            event_id=invite.id, user_id="uid-anna", status="accepted"
        )
    assert await e.cal_repo.list_rsvps(invite.id) == []
    assert e.sent == []


class _Protection:
    """A child-protection stand-in: ``protected`` users, the households
    each may message (the DM rule, §CP.F3), and guardian blocks."""

    def __init__(
        self,
        *,
        protected: set[str],
        may_message: set[tuple[str, str]] = frozenset(),  # type: ignore[assignment]
        blocks: set[frozenset[str]] = frozenset(),  # type: ignore[assignment]
    ) -> None:
        self.protected = protected
        self.may_message = may_message
        self.blocks = blocks
        self.asked: list[tuple[str, str | None]] = []

    def register_gate(self, _gate) -> None:
        pass

    async def is_protected(self, user_id: str) -> bool:
        return user_id in self.protected

    async def is_dm_allowed(self, *, sender_user_id, target_instance_id) -> bool:
        self.asked.append((sender_user_id, target_instance_id))
        return (
            sender_user_id not in self.protected
            or not target_instance_id
            or (sender_user_id, target_instance_id) in self.may_message
        )

    async def is_guardian_blocked(self, a: str, b: str) -> bool:
        return frozenset({a, b}) in self.blocks

    async def is_restricted(self, _user_id, _capability) -> bool:
        return False

    async def require_unrestricted(self, _user_id, _capability) -> None:
        return None

    async def guardian_blocks_household(self, _user_id, _instance_id) -> bool:
        return False

    async def guardian_block_counterparts(self, _user_id) -> frozenset[str]:
        return frozenset()


async def test_a_protected_invitee_answers_only_a_household_it_may_message(
    federated_cal_env,
):
    """Owner 2026-12-01: one rule decides whether a protected account may
    send to a household — the DM rule (§CP.F3). An invite answer is a
    message to the organiser's household, so it asks the same helper: a
    household it may not message refuses the answer AND its withdrawal
    (403 ``INVITE_ANSWER_NEEDS_GUARDIAN``); nothing is stored or sent."""
    e = federated_cal_env
    invite = await _seed_remote_invite(e, organiser_instance="i_relay")
    await e.cal_svc.set_rsvp(event_id=invite.id, user_id="uid-anna", status="accepted")
    cp = _Protection(protected={"uid-anna"})
    e.cal_svc.attach_child_protection(cp)
    e.sent.clear()
    with pytest.raises(InviteAnswerNeedsGuardianError) as exc:
        await e.cal_svc.answer_invite(
            event_id=invite.id, user_id="uid-anna", answer="declined"
        )
    assert exc.value.status == 403
    assert exc.value.code == "INVITE_ANSWER_NEEDS_GUARDIAN"
    with pytest.raises(InviteAnswerNeedsGuardianError):
        await e.cal_svc.withdraw_invite_answer(event_id=invite.id, user_id="uid-anna")
    assert [r.status for r in await e.cal_repo.list_rsvps(invite.id)] == ["accepted"]
    assert e.sent == []
    # The household the answer goes to is the one asked about.
    assert ("uid-anna", "i_relay") in cp.asked

    # Once the household is one she may message, she answers as before.
    cp.may_message = {("uid-anna", "i_relay")}
    await e.cal_svc.answer_invite(
        event_id=invite.id, user_id="uid-anna", answer="declined"
    )
    assert [r.status for r in await e.cal_repo.list_rsvps(invite.id)] == ["declined"]
    assert [s[0] for s in e.sent] == ["i_relay"]


async def test_an_adult_answers_any_household_the_dm_rule_is_for_protected_only(
    federated_cal_env,
):
    e = federated_cal_env
    invite = await _seed_remote_invite(e, organiser_instance="i_relay")
    e.cal_svc.attach_child_protection(_Protection(protected=set()))
    await e.cal_svc.answer_invite(
        event_id=invite.id, user_id="uid-anna", answer="going"
    )
    assert [r.status for r in await e.cal_repo.list_rsvps(invite.id)] == ["accepted"]


async def test_invite_answer_refusal_names_why_the_buttons_are_off(federated_cal_env):
    """The SPA reads whether the viewer may answer (``can_answer``) from
    the same check the answer runs — never its own copy of the rule."""
    e = federated_cal_env
    invite = await _seed_remote_invite(e, organiser_instance="i_relay")
    await _seed_lina(e)
    cp = _Protection(protected={"uid-anna"})
    e.cal_svc.attach_child_protection(cp)
    assert (
        await e.cal_svc.invite_answer_refusal(invite.id, "uid-anna")
        == "INVITE_ANSWER_NEEDS_GUARDIAN"
    )
    # Someone who isn't the invitee: refused as before, the protection of
    # another member never shows.
    assert (
        await e.cal_svc.invite_answer_refusal(invite.id, "uid-lina")
        == "INVITE_ANSWER_REFUSED"
    )
    cp.may_message = {("uid-anna", "i_relay")}
    assert await e.cal_svc.invite_answer_refusal(invite.id, "uid-anna") is None


async def test_a_guardian_block_removes_the_blocked_organisers_invites(
    federated_cal_env,
):
    """§CP.F2: a block set after an invite landed takes the invite off the
    protected account's calendar (the existing guardian-block hook).
    Other organisers' invites, and another member's copy, stay; an
    unprotected account keeps everything."""
    e = federated_cal_env
    invite = await _seed_remote_invite(e)  # organised by u-bob-remote
    other = replace(
        invite, id="ri_other", created_by="u-cat-remote", remote_event_id="org-2"
    )
    await e.cal_repo.save_event(other)
    await _seed_lina(e)
    lina_cal = await e.cal_svc.create_calendar(name="Lina", owner_username="lina")
    lina_copy = replace(
        invite, id="ri_lina", calendar_id=lina_cal.id, attendees=("uid-lina",)
    )
    await e.cal_repo.save_event(lina_copy)

    e.cal_svc.attach_child_protection(_Protection(protected=set()))
    await e.cal_svc.on_guardian_block("uid-anna", "u-bob-remote")
    assert await e.cal_repo.get_event(invite.id) is not None

    e.cal_svc.attach_child_protection(_Protection(protected={"uid-anna"}))
    e.sent.clear()
    await e.cal_svc.on_guardian_block("uid-anna", "u-bob-remote")
    assert await e.cal_repo.get_event(invite.id) is None
    assert await e.cal_repo.get_event(other.id) is not None
    assert await e.cal_repo.get_event(lina_copy.id) is not None
    # Nothing goes to the blocked organiser's household.
    assert e.sent == []


async def _invite_bob(e, *, attendees=("u-bob-remote",)):
    cal = await e.cal_svc.create_calendar(name="Anna", owner_username="anna")
    start = datetime.now(UTC) + timedelta(days=2)
    return await e.cal_svc.create_event(
        calendar_id=cal.id,
        summary="Sleepover",
        start=start.isoformat(),
        end=(start + timedelta(hours=9)).isoformat(),
        created_by="uid-anna",
        attendees=list(attendees),
        rsvp_enabled=True,
    )


async def test_a_protected_organiser_invites_only_whom_the_rule_allows(
    federated_cal_env,
):
    """Fable review H1: the invite itself is a send — a protected organiser
    invites nobody of a household it may not message, nor someone a
    guardian blocked (403 ``INVITE_NEEDS_GUARDIAN``); nothing is sent."""
    e = federated_cal_env
    await _seed_paired(e.db, instance_id="i_org")
    await _seed_remote(
        e.db,
        instance_id="i_org",
        user_id="u-bob-remote",
        username="bob",
        display_name="Bob",
    )
    cp = _Protection(protected={"uid-anna"})
    e.cal_svc.attach_child_protection(cp)
    e.sent.clear()
    with pytest.raises(InviteNeedsGuardianError) as exc:
        await _invite_bob(e)
    assert exc.value.status == 403
    assert e.sent == []

    cp.may_message = {("uid-anna", "i_org")}
    cp.blocks = {frozenset({"uid-anna", "u-bob-remote"})}
    with pytest.raises(InviteNeedsGuardianError):
        await _invite_bob(e)
    assert e.sent == []

    cp.blocks = set()
    await _invite_bob(e)
    assert [s[0] for s in e.sent] == ["i_org"]


async def test_a_stored_event_reaches_only_whom_the_rule_still_allows(
    federated_cal_env,
):
    """An event stored before its organiser was protected: an edit goes
    (by another, unprotected member) to nobody the rule now refuses; its
    deletion still goes out."""
    e = federated_cal_env
    await _seed_paired(e.db, instance_id="i_org")
    await _seed_remote(
        e.db,
        instance_id="i_org",
        user_id="u-bob-remote",
        username="bob",
        display_name="Bob",
    )
    event = await _invite_bob(e)
    e.cal_svc.attach_child_protection(_Protection(protected={"uid-anna"}))
    e.sent.clear()
    await _seed_lina(e)
    await e.cal_svc.update_event(event.id, summary="Changed", actor_user_id="uid-lina")
    assert e.sent == []
    await e.cal_svc.delete_event(event.id)
    assert [s[1] for s in e.sent] == [
        FederationEventType.PERSONAL_CALENDAR_EVENT_DELETED
    ]


async def test_an_adult_invites_nobody_from_a_protected_accounts_calendar(
    federated_cal_env,
):
    """Review C2: an event on Anna's calendar carries her name and her
    calendar's — so an invite from it goes only where the rule lets *her*
    reach, whoever wrote it. Lina (an adult) adding Bob to an event on
    protected Anna's calendar is refused (403); on Lina's own calendar she
    invites him as before."""
    e = federated_cal_env
    await _seed_paired(e.db, instance_id="i_org")
    await _seed_remote(
        e.db,
        instance_id="i_org",
        user_id="u-bob-remote",
        username="bob",
        display_name="Bob",
    )
    await _seed_lina(e)
    e.cal_svc.attach_child_protection(_Protection(protected={"uid-anna"}))
    anna_cal = await e.cal_svc.create_calendar(name="Anna", owner_username="anna")
    start = datetime.now(UTC) + timedelta(days=2)
    when = {
        "start": start.isoformat(),
        "end": (start + timedelta(hours=2)).isoformat(),
    }
    e.sent.clear()
    with pytest.raises(InviteNeedsGuardianError):
        await e.cal_svc.create_event(
            calendar_id=anna_cal.id,
            summary="Swim",
            created_by="uid-lina",
            attendees=["u-bob-remote"],
            **when,
        )
    assert e.sent == []
    lina_cal = await e.cal_svc.create_calendar(name="Lina", owner_username="lina")
    await e.cal_svc.create_event(
        calendar_id=lina_cal.id,
        summary="Swim",
        created_by="uid-lina",
        attendees=["u-bob-remote"],
        **when,
    )
    assert [s[0] for s in e.sent] == ["i_org"]


async def test_a_stored_event_on_a_protected_calendar_reaches_nobody_refused(
    federated_cal_env,
):
    """Review C2: Lina's event on Anna's calendar from before Anna was
    protected — an edit no longer goes to a household Anna may not reach
    (it would name her and her calendar); its deletion still goes."""
    e = federated_cal_env
    await _seed_paired(e.db, instance_id="i_org")
    await _seed_remote(
        e.db,
        instance_id="i_org",
        user_id="u-bob-remote",
        username="bob",
        display_name="Bob",
    )
    await _seed_lina(e)
    anna_cal = await e.cal_svc.create_calendar(name="Anna", owner_username="anna")
    start = datetime.now(UTC) + timedelta(days=2)
    event = await e.cal_svc.create_event(
        calendar_id=anna_cal.id,
        summary="Swim",
        start=start.isoformat(),
        end=(start + timedelta(hours=2)).isoformat(),
        created_by="uid-lina",
        attendees=["u-bob-remote"],
    )
    e.cal_svc.attach_child_protection(_Protection(protected={"uid-anna"}))
    e.sent.clear()
    await e.cal_svc.update_event(event.id, summary="Moved", actor_user_id="uid-lina")
    assert e.sent == []
    await e.cal_svc.delete_event(event.id)
    assert [s[1] for s in e.sent] == [
        FederationEventType.PERSONAL_CALENDAR_EVENT_DELETED
    ]


async def test_a_protected_member_cannot_send_through_anothers_event(
    federated_cal_env,
):
    """Fable review N1: household trust lets Lina edit Anna's event, but
    the edit goes to its attendees in Anna's name — Lina is sending too.
    A protected editor is refused (403) before anything is stored or sent;
    Anna herself still edits."""
    e = federated_cal_env
    await _seed_paired(e.db, instance_id="i_org")
    await _seed_remote(
        e.db,
        instance_id="i_org",
        user_id="u-bob-remote",
        username="bob",
        display_name="Bob",
    )
    await _seed_lina(e)
    event = await _invite_bob(e)
    e.cal_svc.attach_child_protection(_Protection(protected={"uid-lina"}))
    e.sent.clear()
    with pytest.raises(InviteNeedsGuardianError):
        await e.cal_svc.update_event(
            event.id, summary="call me 555", actor_user_id="uid-lina"
        )
    assert e.sent == []
    assert (await e.cal_repo.get_event(event.id)).summary == "Sleepover"
    await e.cal_svc.update_event(event.id, summary="Moved", actor_user_id="uid-anna")
    assert [s[0] for s in e.sent] == ["i_org"]


async def test_a_deletion_carries_no_content(federated_cal_env):
    """Fable review N2: a deletion goes to every attendee, so it carries
    the id only — never the event's text."""
    e = federated_cal_env
    await _seed_paired(e.db, instance_id="i_org")
    await _seed_remote(
        e.db,
        instance_id="i_org",
        user_id="u-bob-remote",
        username="bob",
        display_name="Bob",
    )
    event = await _invite_bob(e)
    e.sent.clear()
    await e.cal_svc.delete_event(event.id)
    ((_to, event_type, payload),) = e.sent
    assert event_type is FederationEventType.PERSONAL_CALENDAR_EVENT_DELETED
    assert payload == {"event_id": event.id, "attendee_user_ids": ["u-bob-remote"]}


async def test_turning_protection_on_removes_invites_of_people_already_blocked(
    federated_cal_env,
):
    """Fable review M1: a block set while the account was unprotected
    starts counting when protection comes on — that organiser's invites
    leave the calendar then."""
    e = federated_cal_env
    invite = await _seed_remote_invite(e)  # organised by u-bob-remote

    class _Blocked(_Protection):
        async def guardian_block_counterparts(self, user_id) -> frozenset[str]:
            return frozenset({"u-bob-remote"}) if user_id == "uid-anna" else frozenset()

    e.cal_svc.attach_child_protection(_Blocked(protected={"uid-anna"}))
    await e.cal_svc.on_account_protected("uid-anna")
    assert await e.cal_repo.get_event(invite.id) is None


async def _anna_organises_for_bob(e) -> CalendarEvent:
    """Anna's own event inviting u-bob-remote, who answered it, and
    u-cat-remote, who answered too — as the inbound handler stores them."""
    cal = await e.cal_svc.create_calendar(name="Anna", owner_username="anna")
    now = datetime.now(UTC) + timedelta(days=2)
    event = CalendarEvent(
        id="anna-party",
        calendar_id=cal.id,
        summary="Birthday",
        start=now,
        end=now + timedelta(hours=2),
        created_by="uid-anna",
        attendees=("u-bob-remote", "u-cat-remote"),
        rsvp_enabled=True,
    )
    await e.cal_repo.save_event(event)
    for uid in ("u-bob-remote", "u-cat-remote"):
        await e.cal_repo.upsert_rsvp(
            CalendarRSVP(
                event_id=event.id,
                user_id=uid,
                status="accepted",
                updated_at=now.isoformat(),
                occurrence_at=now.isoformat(),
            )
        )
    return event


async def test_a_guardian_block_removes_the_blocked_persons_answers(
    federated_cal_env,
):
    """§CP.F2, the organiser side (Fable L3 in #1465): when the protected
    account organised the event, the answers the now-blocked person stored
    on it leave too. Other people's answers stay, nothing is sent, an open
    view is told (ids only); an unprotected account keeps everything."""
    e = federated_cal_env
    e.cal_svc._bus = EventBus()
    seen: list[CalendarInviteAnswersChanged] = []

    async def _seen(ev: CalendarInviteAnswersChanged) -> None:
        seen.append(ev)

    e.cal_svc._bus.subscribe(CalendarInviteAnswersChanged, _seen)
    event = await _anna_organises_for_bob(e)

    e.cal_svc.attach_child_protection(_Protection(protected=set()))
    await e.cal_svc.on_guardian_block("uid-anna", "u-bob-remote")
    assert len(await e.cal_repo.list_rsvps(event.id)) == 2
    assert seen == []

    e.cal_svc.attach_child_protection(_Protection(protected={"uid-anna"}))
    e.sent.clear()
    await e.cal_svc.on_guardian_block("uid-anna", "u-bob-remote")
    assert [r.user_id for r in await e.cal_repo.list_rsvps(event.id)] == [
        "u-cat-remote"
    ]
    assert [(x.event_id, x.calendar_id) for x in seen] == [
        (event.id, event.calendar_id)
    ]
    # The blocked household is never told.
    assert e.sent == []
    # The event itself stays.
    assert await e.cal_repo.get_event(event.id) is not None


async def test_turning_protection_on_removes_answers_of_people_already_blocked(
    federated_cal_env,
):
    """A block set while the account was unprotected counts from when
    protection comes on — the blocked person's answers on her events
    leave then too."""
    e = federated_cal_env
    event = await _anna_organises_for_bob(e)

    class _Blocked(_Protection):
        async def guardian_block_counterparts(self, user_id) -> frozenset[str]:
            return frozenset({"u-bob-remote"}) if user_id == "uid-anna" else frozenset()

    e.cal_svc.attach_child_protection(_Blocked(protected={"uid-anna"}))
    e.sent.clear()
    await e.cal_svc.on_account_protected("uid-anna")
    assert [r.user_id for r in await e.cal_repo.list_rsvps(event.id)] == [
        "u-cat-remote"
    ]
    assert e.sent == []


@pytest.mark.parametrize("hook", ["guardian_block", "account_protected"])
async def test_a_failing_invite_drop_still_drops_the_answers(
    federated_cal_env, monkeypatch, hook
):
    """The two §CP.F2 drops are independent: when taking the blocked
    person's invites off fails, their answers still leave — and the hook
    still raises, so the protection gate runner logs it and the admin is
    told to retry (each drop is idempotent)."""
    e = federated_cal_env
    event = await _anna_organises_for_bob(e)

    class _Blocked(_Protection):
        async def guardian_block_counterparts(self, user_id) -> frozenset[str]:
            return frozenset({"u-bob-remote"}) if user_id == "uid-anna" else frozenset()

    e.cal_svc.attach_child_protection(_Blocked(protected={"uid-anna"}))

    async def _boom(**_kw):
        raise RuntimeError("invites unreadable")

    monkeypatch.setattr(e.cal_repo, "list_invites_from", _boom)
    with pytest.raises(RuntimeError, match="invites unreadable"):
        if hook == "guardian_block":
            await e.cal_svc.on_guardian_block("uid-anna", "u-bob-remote")
        else:
            await e.cal_svc.on_account_protected("uid-anna")
    assert [r.user_id for r in await e.cal_repo.list_rsvps(event.id)] == [
        "u-cat-remote"
    ]


async def test_space_event_answers_are_not_under_the_dm_rule(space_cal_env):
    """Owner 2026-12-01: a protected account sits in a space only through
    a path its guardian controls, so a space event's RSVP is not asked
    the DM rule — it answers even where it may message no household."""
    env = space_cal_env
    cp = _Protection(protected={"uid-alice"})
    env.space_cal_svc.attach_child_protection(cp)
    start = (datetime.now(UTC) + timedelta(days=1)).replace(microsecond=0)
    event = await env.space_cal_svc.create_event(
        space_id="sp-cal",
        summary="Picnic",
        start=start.isoformat(),
        end=(start + timedelta(hours=2)).isoformat(),
        created_by="uid-alice",
    )
    await env.space_cal_svc.rsvp(
        event_id=event.id, user_id="uid-alice", status=RSVPStatus.GOING
    )
    assert [r.status for r in await env.space_cal_repo.list_rsvps(event.id)] == [
        RSVPStatus.GOING
    ]
    assert cp.asked == []


async def test_invite_answers_speak_the_apps_words(federated_cal_env):
    """The app answers going / maybe / declined; the invite stores and
    sends accepted / tentative / declined; reads come back in the app's
    words. Any other word is refused before anything is stored."""
    e = federated_cal_env
    invite = await _seed_remote_invite(e)
    with pytest.raises(ValueError, match="going, maybe or declined"):
        await e.cal_svc.answer_invite(
            event_id=invite.id, user_id="uid-anna", answer="accepted"
        )
    await e.cal_svc.answer_invite(
        event_id=invite.id, user_id="uid-anna", answer="maybe"
    )
    assert [r.status for r in await e.cal_repo.list_rsvps(invite.id)] == ["tentative"]
    assert [r.status for r in await e.cal_svc.invite_answers(invite.id)] == ["maybe"]
    await e.cal_svc.withdraw_invite_answer(event_id=invite.id, user_id="uid-anna")
    assert await e.cal_svc.invite_answers(invite.id) == []
    with pytest.raises(KeyError):
        await e.cal_svc.withdraw_invite_answer(event_id="ghost", user_id="uid-anna")
    with pytest.raises(KeyError):
        await e.cal_svc.invite_answers("ghost")


async def test_an_edit_always_names_its_editor(federated_cal_env):
    """#1465 follow-up: the edit of a personal event goes to its attendees'
    households, so the protected-editor check must always run — the editor
    is required, and no caller can skip the check by leaving it out."""
    e = federated_cal_env
    await _seed_paired(e.db, instance_id="i_org")
    await _seed_remote(
        e.db,
        instance_id="i_org",
        user_id="u-bob-remote",
        username="bob",
        display_name="Bob",
    )
    event = await _invite_bob(e)
    with pytest.raises(TypeError, match="actor_user_id"):
        await e.cal_svc.update_event(event.id, summary="Changed")  # type: ignore[call-arg]
    assert (await e.cal_repo.get_event(event.id)).summary == "Sleepover"


async def test_a_space_event_delete_frees_its_cover_and_descriptor_row(
    space_cal_env, tmp_dir
):
    """A space event delete frees the cover the event showed — its GFS
    reader copy and that copy's ``space_media_refs`` row — right away, not
    at the next orphan sweep."""
    from socialhome.services.calendar_service import SpaceCalendarService

    env = space_cal_env
    media_dir = tmp_dir / "media"
    media_dir.mkdir(parents=True, exist_ok=True)
    svc = SpaceCalendarService(
        env.space_cal_repo,
        env.bus,
        media_dir=media_dir,
        media_refs=SqliteMediaReferenceRepo(env.db),
    )
    svc.attach_space_repo(SqliteSpaceRepo(env.db))
    start = datetime.now(UTC) + timedelta(days=1)
    event = await svc.create_event(
        space_id="sp-cal",
        summary="Party",
        start=start.isoformat(),
        end=(start + timedelta(hours=1)).isoformat(),
        created_by="uid-alice",
    )
    copy = "sg-" + "f6" * 20 + ".webp"
    (media_dir / copy).write_bytes(b"x")
    await env.db.enqueue(
        "UPDATE space_calendar_events SET cover_url=? WHERE id=?",
        (f"api/media/{copy}", event.id),
    )
    await env.db.enqueue(
        "INSERT INTO space_media_refs(local_name, filename, space_id, blob_id,"
        " suite, epoch, size, scope, addr_suite, item_id, origin) VALUES(?,"
        " 'f.webp', ?, ?, 'aesgcm-256-pad-det', 1, 10, 'space', 'sm1', ?, 'o')",
        (copy, "sp-cal", "b" * 64, event.id),
    )
    await svc.delete_event(event.id, actor_user_id="uid-alice", space_id="sp-cal")
    assert await env.db.fetchall("SELECT local_name FROM space_media_refs") == []
    assert not (media_dir / copy).exists()
