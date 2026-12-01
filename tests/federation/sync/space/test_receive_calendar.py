"""``receive_calendar``: calendar events, RSVPs and schedule polls by §25.6 sync."""

from __future__ import annotations

import logging
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from socialhome.crypto import generate_identity_keypair
from socialhome.domain.calendar import CalendarEvent
from socialhome.domain.events import (
    CalendarEventCreated,
    CalendarEventUpdated,
    SpaceRsvpChanged,
)
from socialhome.federation.encoder import FederationEncoder
from socialhome.federation.sync.space.receive_calendar import (
    _calendar_from_record,
    _older,
)
from socialhome.federation.sync.space.receiver import SpaceSyncReceiver
from socialhome.services.calendar_feed_bridge import CalendarFeedBridge
from socialhome.services.space_rsvp_mirror_bridge import SpaceRsvpMirrorBridge
from tests.federation.sync.space.receiver_fakes import (
    _CalendarRepoStub,
    _FakeCrypto,
    _FakeFedRepo,
    _FakeRepos,
    _GalleryRepoStub,
    _PageRepoStub,
    _PostRepoStub,
    _send,
    _SpaceRepoStub,
    _StickyRepoStub,
    _TaskRepoStub,
)
from tests.federation.sync.space.test_sync_coverage import (
    ANNA,
    BOB,
    HOST,
    SPACE,
    T0,
    _event,
    _stream,
    homes,
)

__all__ = ["homes"]


async def test_calendar(setup):
    r, c, kp = setup
    await _send(
        r,
        kp,
        "calendar",
        [
            {
                "id": "e-1",
                "calendar_id": "cal-1",
                "summary": "meeting",
                "start": "2026-04-18T10:00:00+00:00",
                "end": "2026-04-18T11:00:00+00:00",
                "created_by": "u-1",
            },
        ],
    )
    assert len(c.calendar) == 1
    _, event = c.calendar[0]
    assert event.id == "e-1"


def _calendar_record(event_id: str, **over) -> dict:
    return {
        "id": event_id,
        "calendar_id": "sp-1",
        "summary": "meeting",
        "start": "2026-04-18T10:00:00+00:00",
        "end": "2026-04-18T11:00:00+00:00",
        "created_by": "u-1",
        **over,
    }


async def test_an_over_limit_calendar_record_is_skipped_and_the_stream_goes_on(
    setup, small_limits, caplog
):
    """The one receiver rule, on the §25.6 stream: a record over the limit
    (measured whole — here by its location and attendees, which the old
    text sum skipped) and larger than our copy is not stored, with a
    WARNING; the records after it in the same chunk still land, so the
    stream is not stalled and its watermark moves on."""
    r, c, kp = setup
    caplog.set_level(logging.WARNING)
    await _send(
        r,
        kp,
        "calendar",
        [
            _calendar_record(
                "e-big",
                location="L" * 400,
                attendees=[f"{n:032d}" for n in range(40)],
            ),
            _calendar_record("e-ok", description="fine"),
        ],
    )
    assert [e.id for _, e in c.calendar] == ["e-ok"]
    assert "e-big" in caplog.text and "not stored" in caplog.text


async def test_an_invalid_calendar_record_is_skipped(setup, caplog):
    r, c, kp = setup
    caplog.set_level(logging.WARNING)
    await _send(
        r,
        kp,
        "calendar",
        [
            _calendar_record("e-rule", rrule="FREQ=DAILY;" + "X" * 600),
            _calendar_record("e-crlf", rrule="FREQ=DAILY\r\nURL:https://e.example"),
            # Saved before the checks: stays deliverable, cleaned.
            _calendar_record(
                "e-old", attendees=["", "u-1", "u-1", 5], rrule="FREQ=HOURLY"
            ),
        ],
    )
    [(_, event)] = c.calendar
    assert (event.id, event.attendees, event.rrule) == (
        "e-old",
        ("u-1",),
        "FREQ=HOURLY",
    )
    assert "e-rule" in caplog.text and "e-crlf" in caplog.text


async def test_a_calendar_event_held_over_the_limit_syncs_no_larger(
    setup, small_limits
):
    """An event stored before the limit keeps arriving by sync as long as it
    does not grow."""
    r, c, kp = setup
    held = _calendar_from_record(
        _calendar_record("e-old", description="o" * 3000), provider="peer-a"
    )
    r._space_calendar_repo.held["e-old"] = ("sp-1", held)
    await _send(r, kp, "calendar", [_calendar_record("e-old", description="p" * 3000)])
    await _send(r, kp, "calendar", [_calendar_record("e-old", description="p" * 3001)])
    assert [e.description for _, e in c.calendar] == ["p" * 3000]


class _FakePollRepo:
    def __init__(self) -> None:
        self.created: list[dict] = []

    async def create_schedule_poll_in_space(
        self,
        *,
        space_id,
        post_id,
        title,
        deadline,
        slots,
    ):
        self.created.append(
            {
                "post_id": post_id,
                "title": title,
                "deadline": deadline,
                "slots": list(slots),
            },
        )
        return True


@pytest.fixture
def setup_with_poll_repo(bus, peer):
    peer_inst, peer_kp = peer
    collector = _FakeRepos()
    poll = _FakePollRepo()
    self_kp = generate_identity_keypair()
    r = SpaceSyncReceiver(
        bus=bus,
        encoder=FederationEncoder(self_kp.private_key),
        crypto=_FakeCrypto(),
        federation_repo=_FakeFedRepo(peer_inst),
        space_repo=_SpaceRepoStub(collector),
        space_post_repo=_PostRepoStub(collector),
        space_task_repo=_TaskRepoStub(collector),
        page_repo=_PageRepoStub(collector),
        sticky_repo=_StickyRepoStub(collector),
        space_calendar_repo=_CalendarRepoStub(collector),
        gallery_repo=_GalleryRepoStub(collector),
        poll_repo=poll,
    )
    return r, poll, peer_kp


async def test_schedules_persists_meta_and_slots(setup_with_poll_repo):
    """F5: schedule chunked sync routes through poll_repo.create_schedule_poll."""
    r, poll, kp = setup_with_poll_repo
    await _send(
        r,
        kp,
        "schedules",
        [
            {
                "post_id": "p-sched",
                "title": "Picnic?",
                "deadline": "2026-08-01",
                "slots": [
                    {
                        "id": "s1",
                        "slot_date": "2026-07-01",
                        "start_time": "14:00",
                        "end_time": "16:00",
                        "position": 0,
                    },
                ],
            },
        ],
    )
    assert len(poll.created) == 1
    rec = poll.created[0]
    assert rec["post_id"] == "p-sched"
    assert rec["title"] == "Picnic?"
    assert rec["slots"][0]["id"] == "s1"


async def test_schedules_malformed_record_dropped(setup_with_poll_repo):
    r, poll, kp = setup_with_poll_repo
    await _send(
        r,
        kp,
        "schedules",
        [
            {"post_id": "bad"},  # missing title + slots
            {"title": "no-post-id"},  # missing post_id
            {  # missing slots
                "post_id": "p-ok",
                "title": "OK",
                "slots": [],
            },
        ],
    )
    assert poll.created == []


async def test_schedules_skipped_when_no_poll_repo_wired(bus, peer):
    peer_inst, peer_kp = peer
    collector = _FakeRepos()
    self_kp = generate_identity_keypair()
    r = SpaceSyncReceiver(
        bus=bus,
        encoder=FederationEncoder(self_kp.private_key),
        crypto=_FakeCrypto(),
        federation_repo=_FakeFedRepo(peer_inst),
        space_repo=_SpaceRepoStub(collector),
        space_post_repo=_PostRepoStub(collector),
        space_task_repo=_TaskRepoStub(collector),
        page_repo=_PageRepoStub(collector),
        sticky_repo=_StickyRepoStub(collector),
        space_calendar_repo=_CalendarRepoStub(collector),
        gallery_repo=_GalleryRepoStub(collector),
        # poll_repo deliberately omitted
    )
    # Must not raise; receiver branch silently logs + returns.
    await _send(
        r,
        peer_kp,
        "schedules",
        [
            {
                "post_id": "p-sched",
                "title": "Picnic?",
                "slots": [{"id": "s1", "slot_date": "2026-07-01"}],
            },
        ],
    )


async def test_a_held_event_still_takes_the_hosts_rsvps_when_its_record_is_skipped(
    setup, small_limits, monkeypatch
):
    """RSVPs are not part of the event's measured size: a host record the
    rule skips (it would grow our copy past the limit) still refreshes the
    RSVPs of the event we hold."""
    r, c, kp = setup
    held = _calendar_from_record(
        _calendar_record("e-old", description="o" * 3000), provider="peer-a"
    )
    r._space_calendar_repo.held["e-old"] = ("sp-1", held)
    taken: list = []

    async def _is_host(self, space_id, provider):
        return True

    async def _persist_rsvps(self, event, record, space_id):
        taken.append((event.id, record["rsvps"]))

    monkeypatch.setattr(SpaceSyncReceiver, "_is_host", _is_host)
    monkeypatch.setattr(SpaceSyncReceiver, "_persist_rsvps", _persist_rsvps)
    rsvps = [{"user_id": "u-2", "occurrence_at": "x", "status": "going"}]
    await _send(
        r,
        kp,
        "calendar",
        [_calendar_record("e-old", description="p" * 3001, rsvps=rsvps)],
    )
    assert c.calendar == []
    assert taken == [("e-old", rsvps)]


def test_older_orders_answers_by_their_stamp():
    early = datetime(2026, 11, 1, tzinfo=UTC)
    late = datetime(2026, 11, 2, tzinfo=UTC)
    assert _older(early, late)
    assert not _older(late, early)
    assert not _older(late, late)
    assert _older(None, late)  # an unstamped answer loses to a stamped one
    assert not _older(late, None)
    assert not _older(None, None)


# ── A move learned only by sync reaches what a live update reaches ───────


async def _member_going_with_a_mirror(member) -> list:
    """BOB (the member household's person) is going, so his personal
    calendar holds a copy of the event; ``updates`` collects the
    ``CalendarEventUpdated`` the member's bus publishes."""
    await member.db.enqueue(
        "INSERT INTO calendars(id, name, owner_username) VALUES('cal-bob','Bob',?)",
        (BOB,),
    )
    bus = member.receiver._bus
    SpaceRsvpMirrorBridge(
        bus=bus,
        calendar_repo=member.repos.calendar,
        space_calendar_repo=member.repos.space_cal,
        user_repo=member.repos.user,
    ).wire()
    await bus.publish(
        SpaceRsvpChanged(
            event_id="ev-1",
            space_id=SPACE,
            user_id=BOB,
            occurrence_at=(T0 + timedelta(days=3)).isoformat(),
            status="going",
        )
    )
    updates: list = []

    async def _seen(evt: CalendarEventUpdated) -> None:
        updates.append(evt)

    bus.subscribe(CalendarEventUpdated, _seen)
    return updates


async def _bobs_copy(member):
    copies = await member.repos.calendar.list_mirrors_of("ev-1")
    assert len(copies) == 1
    return copies[0]


async def test_a_move_learned_by_sync_moves_the_personal_copies(homes):
    """The live update was missed and the move arrives only by §25.6 sync:
    Bob's personal-calendar copy of the event moves too, and the people
    coming hear of it, as on the live path (one ``CalendarEventUpdated``
    with the material changes)."""
    host, member = homes
    await _event(host)
    await _stream(host, member)
    updates = await _member_going_with_a_mirror(member)
    assert (await _bobs_copy(member)).start == T0 + timedelta(days=3)

    moved = T0 + timedelta(days=5)
    held = (await host.repos.space_cal.get_event("ev-1"))[1]
    await host.repos.space_cal.save_event(
        replace(held, start=moved, end=moved + timedelta(hours=2)), space_id=SPACE
    )
    await _stream(host, member)

    copy = await _bobs_copy(member)
    assert (copy.start, copy.end) == (moved, moved + timedelta(hours=2))
    assert [(u.event.id, u.material_changes) for u in updates] == [
        ("ev-1", ("start", "end"))
    ]


async def test_a_sync_that_changes_nothing_publishes_nothing(homes):
    """Every full stream carries every event: an event the stream leaves as
    it was is no update — no notification, no feed or copy rewrite."""
    host, member = homes
    await _event(host)
    await _stream(host, member)
    updates = await _member_going_with_a_mirror(member)

    await _stream(host, member)

    assert updates == []


async def test_an_event_first_learned_by_sync_is_no_update(homes):
    """An event this household did not hold yet is new here, not edited:
    no ``CalendarEventUpdated``."""
    host, member = homes
    updates: list = []

    async def _seen(evt: CalendarEventUpdated) -> None:
        updates.append(evt)

    member.receiver._bus.subscribe(CalendarEventUpdated, _seen)
    await _event(host)
    await _stream(host, member)
    assert updates == []


async def test_a_cosmetic_change_by_sync_refreshes_but_tells_nobody(homes):
    """A description edit learned by sync refreshes what shows the event
    (one update) with no material change, so nobody gets a bell."""
    host, member = homes
    await _event(host)
    await _stream(host, member)
    updates = await _member_going_with_a_mirror(member)
    held = (await host.repos.space_cal.get_event("ev-1"))[1]
    await host.repos.space_cal.save_event(
        replace(held, description="Bring a blanket"), space_id=SPACE
    )
    await _stream(host, member)
    assert [(u.event.description, u.material_changes) for u in updates] == [
        ("Bring a blanket", ())
    ]
    assert (await _bobs_copy(member)).description == "Bring a blanket"


# ── An event first learned by sync gets this household's feed card ──────


def _with_cards(member) -> list[CalendarEventCreated]:
    """The member household's real feed bridge, plus the
    ``CalendarEventCreated`` its bus publishes."""
    bus = member.receiver._bus
    created: list[CalendarEventCreated] = []

    async def _seen(evt: CalendarEventCreated) -> None:
        created.append(evt)

    bus.subscribe(CalendarEventCreated, _seen)
    CalendarFeedBridge(
        bus=bus,
        post_repo=member.repos.space_post,
        calendar_repo=member.repos.space_cal,
        space_repo=member.repos.space,
        remote_member_repo=member.repos.space_remote_member,
    ).wire()
    return created


def _announced(
    event_id: str = "ev-new", *, days: float = 3, rrule: str | None = None
) -> CalendarEvent:
    start = datetime.now(UTC) + timedelta(days=days)
    return CalendarEvent(
        id=event_id,
        calendar_id=SPACE,
        summary="Picnic",
        start=start,
        end=start + timedelta(hours=2),
        created_by=ANNA,
        announce_in_feed=True,
        rrule=rrule,
    )


async def _cards(member, event_id: str = "ev-new") -> int:
    found = await member.repos.space_post.get_by_linked_event_id(event_id)
    return 0 if found is None else 1


async def test_an_event_first_learned_by_sync_gets_one_feed_card(homes):
    """Members are equal on every path: an upcoming event this household
    learns only by §25.6 sync gets the same feed card the live
    ``SPACE_CALENDAR_EVENT_CREATED`` gives it — one ``CalendarEventCreated``
    marked ``synced`` (no bell, no HA event)."""
    host, member = homes
    created = _with_cards(member)
    await host.repos.space_cal.save_event(_announced(), space_id=SPACE)
    await _stream(host, member)
    assert [(e.event.id, e.synced) for e in created] == [("ev-new", True)]
    assert await _cards(member) == 1


async def test_a_second_sync_of_the_same_event_publishes_no_second_card(homes):
    host, member = homes
    created = _with_cards(member)
    await host.repos.space_cal.save_event(_announced(), space_id=SPACE)
    await _stream(host, member)
    await _stream(host, member)
    assert len(created) == 1
    assert await _cards(member) == 1


async def test_an_event_learned_live_then_by_sync_has_one_card(homes):
    """The live create landed first (stored + announced); the full stream
    that follows finds the event held — no second create, one card."""
    host, member = homes
    created = _with_cards(member)
    event = _announced()
    await host.repos.space_cal.save_event(event, space_id=SPACE)
    await member.repos.space_cal.save_event(event, space_id=SPACE)
    await member.receiver._bus.publish(CalendarEventCreated(event=event))
    await _stream(host, member)
    assert [e.synced for e in created] == [False]
    assert await _cards(member) == 1


async def test_an_event_learned_by_sync_then_live_has_one_card(homes):
    """The sync came first; the live create arriving after it finds the
    card (the bridge's ``linked_event_id`` guard)."""
    host, member = homes
    created = _with_cards(member)
    event = _announced()
    await host.repos.space_cal.save_event(event, space_id=SPACE)
    await _stream(host, member)
    await member.receiver._bus.publish(CalendarEventCreated(event=event))
    assert [e.synced for e in created] == [True, False]
    assert await _cards(member) == 1


async def test_an_ended_one_off_event_learned_by_sync_gets_no_card(homes):
    """A joiner catching up on a past one-off event gets it in the
    calendar, not as a new card in the feed."""
    host, member = homes
    created = _with_cards(member)
    await host.repos.space_cal.save_event(_announced(days=-3), space_id=SPACE)
    await _stream(host, member)
    assert await member.repos.space_cal.get_event("ev-new") is not None
    assert created == []
    assert await _cards(member) == 0


async def test_an_event_under_way_learned_by_sync_still_gets_a_card(homes):
    """Only an event whose END is past is skipped: one that began a
    quarter of an hour ago and runs on gets its card."""
    host, member = homes
    created = _with_cards(member)
    await host.repos.space_cal.save_event(_announced(days=-1 / 96), space_id=SPACE)
    await _stream(host, member)
    assert [e.synced for e in created] == [True]
    assert await _cards(member) == 1


async def test_a_series_learned_by_sync_gets_a_card_however_long_ago_it_began(
    homes,
):
    """A series always counts as upcoming."""
    host, member = homes
    created = _with_cards(member)
    await host.repos.space_cal.save_event(
        _announced(days=-30, rrule="FREQ=WEEKLY"), space_id=SPACE
    )
    await _stream(host, member)
    assert [e.event.rrule for e in created] == ["FREQ=WEEKLY"]
    assert await _cards(member) == 1


async def test_an_occurrence_record_is_never_announced(homes):
    """An older provider's per-occurrence record (``<series>@<its start>``)
    is no row: never stored, never announced, no card."""
    _host, member = homes
    created = _with_cards(member)
    start = (datetime.now(UTC) + timedelta(days=3)).isoformat()
    occurrence = f"ev-series@{start}"
    await member.receiver._apply(
        "calendar",
        SPACE,
        [
            {
                "id": occurrence,
                "calendar_id": SPACE,
                "summary": "Picnic",
                "start": start,
                "end": start,
                "created_by": ANNA,
                "announce_in_feed": True,
            }
        ],
        provider=HOST,
    )
    assert await member.repos.space_cal.get_event(occurrence) is None
    assert created == []
    assert await _cards(member, occurrence) == 0
