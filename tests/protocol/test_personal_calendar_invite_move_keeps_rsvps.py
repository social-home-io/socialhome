"""Release-blocker protocol tests: a moved personal-calendar invite keeps its
answers on both households (migration 0162).

Marked ``@pytest.mark.security``.

Two real applications — the organiser's household (Anna) and the invitee's
(Bob) — with every ``PERSONAL_CALENDAR_*`` envelope one sends handed to the
other's real inbound handlers. Answers to a one-off event are keyed to its
start. Before 0162 a move left them under the old start: Bob's answer after
the move became a second answer on both sides, and his withdrawal after the
move left the old "accepted" standing at Anna's.

    The organiser's household and the invitee's hold one answer per person,
    under the moved start, whichever side moves first and whatever start a
    late answer names — and who may answer is unchanged.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from types import MappingProxyType
from typing import Any

import pytest

from socialhome.app import create_app
from socialhome.app_keys import calendar_service_key, db_key, federation_service_key
from socialhome.config import Config
from socialhome.domain.federation import FederationEvent, FederationEventType

pytestmark = pytest.mark.security

FET = FederationEventType

ORG = "peer-org"  # Anna's household, as Bob's household knows it
INV = "peer-inv"  # Bob's household, as Anna's household knows it
OTHER = "peer-other"  # a paired household never invited
START = datetime(2099, 6, 10, 18, 0, tzinfo=UTC)
MOVED = datetime(2099, 6, 11, 19, 0, tzinfo=UTC)


def _config(tmp_dir, name: str) -> Config:
    return Config(
        data_dir=str(tmp_dir / name),
        db_path=str(tmp_dir / f"{name}.db"),
        media_path=str(tmp_dir / name / "media"),
        apps_path=str(tmp_dir / name / "apps"),
        mode="standalone",
        log_level="ERROR",
        db_write_batch_timeout_ms=10,
        platform_options=MappingProxyType(
            {"standalone": MappingProxyType({"external_url": "https://test.example"})},
        ),
    )


async def _seed_peer(db, instance_id: str, user_id: str) -> None:
    await db.enqueue(
        "INSERT INTO remote_instances(id, display_name, remote_identity_pk,"
        " key_self_to_remote, key_remote_to_self, remote_inbox_url,"
        " local_inbox_id, status, source) VALUES(?,?,?,?,?,?,?,?,?)",
        (
            instance_id,
            instance_id,
            "00" * 32,
            "k1",
            "k2",
            f"https://{instance_id}/wh",
            f"wh-{instance_id}",
            "confirmed",
            "manual",
        ),
    )
    await db.enqueue(
        "INSERT INTO remote_users(user_id, instance_id, remote_username,"
        " display_name) VALUES(?,?,?,?)",
        (user_id, instance_id, user_id, user_id),
    )


@dataclass
class Household:
    app: Any
    db: Any
    #: Envelopes this household sent: ``(to_instance_id, type, payload)``.
    sent: list[tuple[str, FederationEventType, dict]]

    @property
    def cal(self):
        return self.app[calendar_service_key]

    async def receive(
        self, event_type: FederationEventType, payload: dict, *, sender: str
    ) -> None:
        registry = self.app[federation_service_key]._event_registry
        handlers = registry.handlers_for(event_type)
        assert handlers
        for handler in handlers:
            await handler(
                FederationEvent(
                    msg_id="m",
                    event_type=event_type,
                    from_instance=sender,
                    to_instance="us",
                    timestamp=datetime.now(UTC).isoformat(),
                    payload=payload,
                )
            )

    async def rsvps(self) -> list[tuple[str, str, str]]:
        rows = await self.db.fetchall(
            "SELECT user_id, occurrence_at, status FROM calendar_event_rsvps"
            " ORDER BY user_id, occurrence_at",
            (),
        )
        return [tuple(r) for r in rows]


class _Outbound:
    """The calendar service's federation boundary: records each send."""

    def __init__(self) -> None:
        self.sent: list[tuple[str, FederationEventType, dict]] = []

    async def send_event(self, *, to_instance_id, event_type, payload, **_kw):
        self.sent.append((to_instance_id, event_type, payload))


async def _household(aiohttp_client, tmp_dir, name: str) -> Household:
    app = create_app(_config(tmp_dir, name))
    await aiohttp_client(app)
    outbound = _Outbound()
    app[calendar_service_key]._federation = outbound
    return Household(app=app, db=app[db_key], sent=outbound.sent)


@pytest.fixture
async def pair(aiohttp_client, tmp_dir):
    anna = await _household(aiohttp_client, tmp_dir, "org")
    bob = await _household(aiohttp_client, tmp_dir, "inv")
    await anna.db.enqueue(
        "INSERT INTO users(username, user_id, display_name) VALUES(?,?,?)",
        ("anna", "u-anna", "Anna"),
    )
    await _seed_peer(anna.db, INV, "u-bob")
    await _seed_peer(anna.db, OTHER, "u-dora")
    await bob.db.enqueue(
        "INSERT INTO users(username, user_id, display_name) VALUES(?,?,?)",
        ("bob", "u-bob", "Bob"),
    )
    await _seed_peer(bob.db, ORG, "u-anna")
    await anna.cal.create_calendar(name="Anna", owner_username="anna")
    await bob.cal.create_calendar(name="Bob", owner_username="bob")
    return anna, bob


async def _deliver(src: Household, dst: Household, *, sender: str) -> None:
    """Hand every envelope ``src`` sent to ``dst``'s inbound handlers."""
    batch, src.sent[:] = list(src.sent), []
    for _to, event_type, payload in batch:
        await dst.receive(event_type, payload, sender=sender)


async def _invite(anna: Household, bob: Household) -> tuple[str, str]:
    """Anna invites Bob; Bob's household mirrors it. ``(anna_id, bob_id)``."""
    cal = (await anna.cal.list_calendars("anna"))[0]
    event = await anna.cal.create_event(
        calendar_id=cal.id,
        summary="Picnic",
        start=START.isoformat(),
        end=(START + timedelta(hours=2)).isoformat(),
        created_by="u-anna",
        attendees=["u-bob"],
        rsvp_enabled=True,
    )
    await _deliver(anna, bob, sender=ORG)
    rows = await bob.db.fetchall(
        "SELECT id FROM calendar_events WHERE origin='remote_invite'", ()
    )
    assert len(rows) == 1
    return event.id, rows[0]["id"]


async def _move(anna: Household, event_id: str) -> None:
    await anna.cal.update_event(
        event_id,
        start=MOVED.isoformat(),
        end=(MOVED + timedelta(hours=2)).isoformat(),
        actor_user_id="u-anna",
    )


async def test_an_answer_after_the_move_is_one_answer_on_both_households(pair):
    anna, bob = pair
    anna_id, bob_id = await _invite(anna, bob)
    await bob.cal.set_rsvp(event_id=bob_id, user_id="u-bob", status="accepted")
    await _deliver(bob, anna, sender=INV)
    assert await anna.rsvps() == [("u-bob", START.isoformat(), "accepted")]

    await _move(anna, anna_id)
    await _deliver(anna, bob, sender=ORG)
    # Both households carry the answer along to the moved start.
    assert await anna.rsvps() == [("u-bob", MOVED.isoformat(), "accepted")]
    assert await bob.rsvps() == [("u-bob", MOVED.isoformat(), "accepted")]

    await bob.cal.set_rsvp(event_id=bob_id, user_id="u-bob", status="declined")
    await _deliver(bob, anna, sender=INV)
    assert await anna.rsvps() == [("u-bob", MOVED.isoformat(), "declined")]
    assert await bob.rsvps() == [("u-bob", MOVED.isoformat(), "declined")]

    # Withdrawing after the move clears the answer on both sides.
    await bob.cal.clear_rsvp(event_id=bob_id, user_id="u-bob")
    await _deliver(bob, anna, sender=INV)
    assert await anna.rsvps() == []
    assert await bob.rsvps() == []


async def test_an_answer_sent_before_the_move_lands_on_the_moved_start(pair):
    """Bob answers while his household still holds the old start; the
    organiser has already moved the event when the answer arrives."""
    anna, bob = pair
    anna_id, bob_id = await _invite(anna, bob)
    await bob.cal.set_rsvp(event_id=bob_id, user_id="u-bob", status="accepted")
    await _move(anna, anna_id)  # crosses Bob's answer on the wire
    await _deliver(bob, anna, sender=INV)
    assert await anna.rsvps() == [("u-bob", MOVED.isoformat(), "accepted")]

    await _deliver(anna, bob, sender=ORG)
    await bob.cal.clear_rsvp(event_id=bob_id, user_id="u-bob")
    await _deliver(bob, anna, sender=INV)
    assert await anna.rsvps() == []


async def test_a_withdrawal_sent_before_the_move_clears_the_moved_answer(pair):
    """Bob withdraws while his household still holds the old start: the
    ``PERSONAL_CALENDAR_RSVP_DELETED`` names the old start and arrives
    after the organiser moved the event."""
    anna, bob = pair
    anna_id, bob_id = await _invite(anna, bob)
    await bob.cal.set_rsvp(event_id=bob_id, user_id="u-bob", status="accepted")
    await _deliver(bob, anna, sender=INV)
    await _move(anna, anna_id)
    await bob.cal.clear_rsvp(event_id=bob_id, user_id="u-bob")
    assert [p["occurrence_at"] for _to, _t, p in bob.sent] == [START.isoformat()]
    await _deliver(bob, anna, sender=INV)
    assert await anna.rsvps() == []


async def test_after_a_move_a_late_answer_for_someone_else_is_still_refused(pair):
    anna, bob = pair
    anna_id, _bob_id = await _invite(anna, bob)
    await _move(anna, anna_id)
    before = await anna.rsvps()
    for sender, user_id in ((INV, "u-anna"), (OTHER, "u-bob"), (INV, "u-dora")):
        await anna.receive(
            FET.PERSONAL_CALENDAR_RSVP_UPDATED,
            {
                "event_id": anna_id,
                "user_id": user_id,
                "status": "accepted",
                "occurrence_at": START.isoformat(),
            },
            sender=sender,
        )
    assert await anna.rsvps() == before
