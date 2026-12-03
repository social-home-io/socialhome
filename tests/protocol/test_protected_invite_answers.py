"""Release-blocker protocol tests: a protected account's personal-calendar
invites follow the DM rule.

Marked ``@pytest.mark.security``.

Two real applications — the organiser's household (Anna) and the
invitee's (Kiki, a protected account) — with every
``PERSONAL_CALENDAR_*`` envelope one sends handed to the other's real
inbound handlers. Owner decision 2026-12-01:

    One rule decides whether a protected account may send to a household
    — the DM rule (§CP.F3). An invite and an invite answer are such sends,
    so they ask the same rule; an invite from a household the account may
    not message, or from an organiser a guardian blocked (§CP.F2), does not
    land on its calendar; and the organiser's household stores no answer
    the rule refuses. Nothing is sent back on a refusal — the organiser's
    household never learns who is protected.

Owner rule 2026-12-02 for the DM rule itself: "Protected accounts can get
DMs from connected households that are allowed to see them." A confirmed
pair Kiki is visible to (``peer_user_visibility``) is allowed, whether it
was paired by QR or introduced by the §11 trust relay; one she is hidden
from is refused. The fixtures: ``refused`` (QR pair, Kiki hidden) and
``allowed`` (trust-relay pair, Kiki visible).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from types import MappingProxyType
from typing import Any

import pytest

from socialhome.app import create_app
from socialhome.app_keys import (
    calendar_service_key,
    child_protection_service_key,
    db_key,
    federation_service_key,
)
from socialhome.config import Config
from socialhome.domain.errors import (
    InviteAnswerNeedsGuardianError,
    InviteNeedsGuardianError,
)
from socialhome.domain.federation import FederationEvent, FederationEventType

pytestmark = pytest.mark.security

FET = FederationEventType

ORG = "peer-org"  # Anna's household, as Kiki's household knows it
KID = "peer-kid"  # Kiki's household, as Anna's household knows it
INTRODUCER = "peer-intro"  # the household whose trust relay introduced them
START = datetime(2099, 6, 10, 18, 0, tzinfo=UTC)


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


async def _seed_peer(
    db, instance_id: str, user_id: str, *, relay_via: str | None = None
) -> None:
    """A confirmed pair — by QR (``relay_via`` None), or introduced by the
    §11 trust relay (``relay_via`` the introducer, as
    ``AutoPairCoordinator`` stores it)."""
    await db.enqueue(
        "INSERT INTO remote_instances(id, display_name, remote_identity_pk,"
        " key_self_to_remote, key_remote_to_self, remote_inbox_url,"
        " local_inbox_id, status, source, relay_via)"
        " VALUES(?,?,?,?,?,?,?,?,?,?)",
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
            relay_via,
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

    @property
    def cp(self):
        return self.app[child_protection_service_key]

    async def receive(
        self, event_type: FederationEventType, payload: dict, *, sender: str
    ) -> None:
        handlers = self.app[federation_service_key]._event_registry.handlers_for(
            event_type
        )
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

    async def invites(self) -> list[str]:
        rows = await self.db.fetchall(
            "SELECT id FROM calendar_events WHERE origin='remote_invite'", ()
        )
        return [r["id"] for r in rows]

    async def rsvps(self) -> list[tuple[str, str]]:
        rows = await self.db.fetchall(
            "SELECT user_id, status FROM calendar_event_rsvps ORDER BY user_id", ()
        )
        return [(r["user_id"], r["status"]) for r in rows]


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


async def _households(
    aiohttp_client, tmp_dir, *, relay_via: str | None, kiki_hidden: bool
):
    """Anna's household and Kiki's. Kiki (10) is protected; Mum is the
    household admin and her guardian. ``relay_via``: how Kiki's household
    paired with Anna's; ``kiki_hidden``: whether Kiki's admin hid her from
    Anna's household."""
    anna = await _household(aiohttp_client, tmp_dir, "org")
    kiki = await _household(aiohttp_client, tmp_dir, "kid")
    await anna.db.enqueue(
        "INSERT INTO users(username, user_id, display_name) VALUES(?,?,?)",
        ("anna", "u-anna", "Anna"),
    )
    await _seed_peer(anna.db, KID, "u-kiki")
    for username, user_id, admin in (("mum", "u-mum", 1), ("kiki", "u-kiki", 0)):
        await kiki.db.enqueue(
            "INSERT INTO users(username, user_id, display_name, is_admin)"
            " VALUES(?,?,?,?)",
            (username, user_id, username.title(), admin),
        )
    await _seed_peer(kiki.db, ORG, "u-anna", relay_via=relay_via)
    if kiki_hidden:
        await _hide_kiki(kiki)
    await anna.cal.create_calendar(name="Anna", owner_username="anna")
    await kiki.cal.create_calendar(name="Kiki", owner_username="kiki")
    await _protect_kiki(kiki, allow=not kiki_hidden)
    await kiki.cp.add_guardian(
        minor_user_id="u-kiki", guardian_user_id="u-mum", actor_user_id="u-mum"
    )
    return anna, kiki


async def _protect_kiki(kiki: Household, *, allow: bool) -> None:
    """Protection on; with *allow* her admin then allows her on Anna's
    household — a protected account is hidden until then (owner
    2026-12-02), and protection turning on drops the allows she had as an
    adult (review A2)."""
    await kiki.cp.enable_protection(
        minor_username="kiki", declared_age=10, actor_user_id="u-mum"
    )
    if allow:
        await kiki.db.enqueue(
            "INSERT OR REPLACE INTO peer_user_visibility(instance_id, user_id,"
            " visible) VALUES(?, 'u-kiki', 1)",
            (ORG,),
        )


async def _hide_kiki(kiki: Household) -> None:
    """Kiki's admin hides her from Anna's household (the per-pair switch)."""
    await kiki.db.enqueue(
        "INSERT OR REPLACE INTO peer_user_visibility(instance_id, user_id, visible)"
        " VALUES(?, 'u-kiki', 0)"
        " ON CONFLICT(instance_id, user_id) DO UPDATE SET visible=0",
        (ORG,),
    )


@pytest.fixture
async def refused(aiohttp_client, tmp_dir):
    """Paired by QR, but Kiki is hidden from Anna's household."""
    return await _households(aiohttp_client, tmp_dir, relay_via=None, kiki_hidden=True)


@pytest.fixture
async def allowed(aiohttp_client, tmp_dir):
    """Introduced by the §11 trust relay, and Kiki is visible to it."""
    return await _households(
        aiohttp_client, tmp_dir, relay_via=INTRODUCER, kiki_hidden=False
    )


async def _deliver(src: Household, dst: Household, *, sender: str) -> None:
    """Hand every envelope ``src`` sent to ``dst``'s inbound handlers."""
    batch, src.sent[:] = list(src.sent), []
    for _to, event_type, payload in batch:
        await dst.receive(event_type, payload, sender=sender)


async def _invite(anna: Household, kiki: Household) -> str:
    """Anna invites Kiki and the envelope reaches Kiki's household."""
    cal = (await anna.cal.list_calendars("anna"))[0]
    event = await anna.cal.create_event(
        calendar_id=cal.id,
        summary="Birthday party",
        start=START.isoformat(),
        end=(START + timedelta(hours=2)).isoformat(),
        created_by="u-anna",
        attendees=["u-kiki"],
        rsvp_enabled=True,
    )
    await _deliver(anna, kiki, sender=ORG)
    return event.id


async def _held_copy(anna: Household, kiki: Household) -> str:
    """A copy Kiki's household held from before she was protected."""
    allowed = await kiki.db.fetchone(
        "SELECT 1 FROM peer_user_visibility WHERE user_id='u-kiki' AND visible=1",
        (),
    )
    await kiki.cp.disable_protection(minor_username="kiki", actor_user_id="u-mum")
    await _invite(anna, kiki)
    await _protect_kiki(kiki, allow=allowed is not None)
    (copy_id,) = await kiki.invites()
    return copy_id


async def test_an_invite_from_a_household_she_is_hidden_from_never_lands(refused):
    anna, kiki = refused
    await _invite(anna, kiki)
    assert await kiki.invites() == []
    # Nothing goes back: Anna's household learns nothing of Kiki.
    assert kiki.sent == []


async def test_a_protected_invitee_cannot_answer_a_household_she_is_hidden_from(
    refused,
):
    """Her copy from before protection stays, but neither an answer nor a
    withdrawal goes to a household the DM rule keeps her from; the SPA's
    buttons read the same refusal."""
    anna, kiki = refused
    copy_id = await _held_copy(anna, kiki)
    for call in (
        kiki.cal.answer_invite(event_id=copy_id, user_id="u-kiki", answer="going"),
        kiki.cal.withdraw_invite_answer(event_id=copy_id, user_id="u-kiki"),
    ):
        with pytest.raises(InviteAnswerNeedsGuardianError):
            await call
    assert kiki.sent == []
    assert await kiki.rsvps() == []
    assert (
        await kiki.cal.invite_answer_refusal(copy_id, "u-kiki")
        == "INVITE_ANSWER_NEEDS_GUARDIAN"
    )
    # A household admin can't answer in her name either.
    assert (
        await kiki.cal.invite_answer_refusal(copy_id, "u-mum")
        == "INVITE_ANSWER_REFUSED"
    )


async def test_a_trust_relay_household_that_may_see_her_works_both_ways(allowed):
    """Owner 2026-12-02: the trust relay is no reason to refuse — Anna's
    household may see Kiki, so the invite lands and her answer goes back."""
    anna, kiki = allowed
    await _invite(anna, kiki)
    (copy_id,) = await kiki.invites()
    assert await kiki.cal.invite_answer_refusal(copy_id, "u-kiki") is None
    await kiki.cal.answer_invite(event_id=copy_id, user_id="u-kiki", answer="going")
    await _deliver(kiki, anna, sender=KID)
    assert await anna.rsvps() == [("u-kiki", "accepted")]


async def test_a_guardian_block_removes_and_keeps_out_the_organisers_invites(
    allowed,
):
    """§CP.F2: the block takes the held invite off Kiki's calendar (the
    guardian-block hook), the next one never lands, and nothing tells
    Anna's household."""
    anna, kiki = allowed
    await _invite(anna, kiki)
    assert len(await kiki.invites()) == 1
    await kiki.cp.block_user_for_minor(
        minor_user_id="u-kiki", blocked_user_id="u-anna", guardian_user_id="u-mum"
    )
    assert await kiki.invites() == []
    await _invite(anna, kiki)
    assert await kiki.invites() == []
    assert kiki.sent == []


async def test_a_protected_organiser_stores_no_answer_from_a_household_she_is_hidden_from(
    allowed,
):
    """The organiser's side asks the same rule: Kiki organises; while she
    is visible to Anna's (trust-relay) household its answer is stored, once
    her admin hides her from it the next answer is not."""
    _anna, kiki = allowed
    cal = (await kiki.cal.list_calendars("kiki"))[0]
    await kiki.db.enqueue(
        "INSERT INTO calendar_events(id, calendar_id, summary, start_dt, end_dt,"
        " created_by, attendees_json, rsvp_enabled, tz)"
        " VALUES('ev-kiki', ?, 'Sleepover', ?, ?, 'u-kiki', '[\"u-anna\"]', 1,"
        " 'UTC')",
        (cal.id, START.isoformat(), (START + timedelta(hours=9)).isoformat()),
    )
    answer = {
        "event_id": "ev-kiki",
        "user_id": "u-anna",
        "status": "accepted",
        "occurrence_at": START.isoformat(),
        "updated_at": datetime.now(UTC).isoformat(),
    }
    await kiki.receive(FET.PERSONAL_CALENDAR_RSVP_UPDATED, answer, sender=ORG)
    assert await kiki.rsvps() == [("u-anna", "accepted")]

    await _hide_kiki(kiki)
    declined = {
        **answer,
        "status": "declined",
        "updated_at": datetime.now(UTC).isoformat(),
    }
    await kiki.receive(FET.PERSONAL_CALENDAR_RSVP_UPDATED, declined, sender=ORG)
    assert await kiki.rsvps() == [("u-anna", "accepted")]


async def test_a_protected_organiser_cannot_invite_a_household_she_is_hidden_from(
    refused,
):
    """Fable review H1: the invite is itself a send. Kiki can't invite
    Anna, whose household she is hidden from: 403, nothing sent, nothing
    lands at Anna's."""
    anna, kiki = refused
    cal = (await kiki.cal.list_calendars("kiki"))[0]
    with pytest.raises(InviteNeedsGuardianError):
        await kiki.cal.create_event(
            calendar_id=cal.id,
            summary="call me at 555",
            start=START.isoformat(),
            end=(START + timedelta(hours=1)).isoformat(),
            created_by="u-kiki",
            attendees=["u-anna"],
            rsvp_enabled=True,
        )
    assert kiki.sent == []
    await _deliver(kiki, anna, sender=KID)
    assert await anna.invites() == []


async def test_a_held_copy_takes_no_new_content_from_a_household_she_is_hidden_from(
    refused,
):
    """Fable review M2: a copy held from before protection is no channel —
    Anna's next change to it removes it from Kiki's calendar."""
    anna, kiki = refused
    await _held_copy(anna, kiki)
    (event_id,) = [
        r["id"]
        for r in await anna.db.fetchall(
            "SELECT id FROM calendar_events WHERE origin='local'", ()
        )
    ]
    await anna.cal.update_event(
        event_id, summary="Meet me alone", actor_user_id="u-anna"
    )
    await _deliver(anna, kiki, sender=ORG)
    assert await kiki.invites() == []
    assert kiki.sent == []
