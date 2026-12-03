"""Release-blocker protocol tests: a protected account's DMs follow the DM
rule (§CP.F3).

Marked ``@pytest.mark.security``.

One real application — Kiki's household, Kiki (10) a protected account and
Mum her guardian — paired with Anna's household. Owner rule 2026-12-02:

    Protected accounts can get DMs from connected households that are
    allowed to see them.

So the one rule (``ChildProtectionService.is_dm_allowed``) asks whether
Anna's household is a confirmed pair and whether Kiki is visible to it
(``peer_user_visibility``, the admin's per-pair switch); how the pair came
about — by QR or through the §11 trust relay — no longer matters. The
fixtures: ``refused`` is a household paired by QR that Kiki is hidden from;
``allowed`` is one the trust relay introduced that may see her. A protected
account starts a DM, starts or grows a group, or sends a message only where
every other household in it is one the rule lets it message; otherwise
``403 DM_NEEDS_GUARDIAN`` and nothing is stored or sent. A group someone
else makes may not seat a protected account beside such a household
(``403 DM_GROUP_NOT_ALLOWED``). A household that becomes refused later —
unpaired, or the admin hides the child from it — steps her out of every
group seating it. Adults are unaffected.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from types import MappingProxyType, SimpleNamespace
from typing import Any

import pytest

from socialhome.app import create_app
from socialhome.app_keys import (
    bazaar_thread_service_key,
    call_signaling_service_key,
    child_protection_service_key,
    db_key,
    dm_history_receiver_key,
    dm_service_key,
    event_bus_key,
    federation_inbound_service_key,
    federation_service_key,
    notification_service_key,
    peer_unpair_service_key,
    private_invite_handler_key,
    space_invite_handlers_key,
    typing_service_key,
    user_repo_key,
    users_sync_outbound_key,
)
from socialhome.auth import sha256_token_hash
from socialhome.config import Config
from socialhome.db import AsyncDatabase
from socialhome.domain.errors import DmNeedsGuardianError
from socialhome.domain.events import RemoteSpaceInviteReceived
from socialhome.domain.federation import FederationEvent, FederationEventType
from socialhome.domain.federation_capabilities import OURS
from socialhome.federation.owner_bound_id import (
    GROUP_CONVERSATION_KIND,
    mint_owner_bound_id,
)
from socialhome.infrastructure.event_bus import EventBus
from socialhome.repositories.cp_repo import SqliteCpRepo
from socialhome.repositories.peer_user_visibility_repo import (
    SqlitePeerUserVisibilityRepo,
)
from socialhome.repositories.user_repo import SqliteUserRepo
from socialhome.services.child_protection_service import ChildProtectionService
from socialhome.services.dm_service import RecipientBlockedError
from tests.db.connections import connect
from tests.migration_chain import apply_through

pytestmark = pytest.mark.security

ORG = "peer-org"  # Anna's household
INTRODUCER = "peer-intro"  # the household whose trust relay introduced it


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


class _Outbound:
    """The DM service's federation boundary: records each send."""

    own_instance_id = "us"

    def __init__(self) -> None:
        self.sent: list[tuple[str, Any]] = []
        self.payloads: list[tuple[str, Any, dict]] = []

    async def send_event(self, *, to_instance_id, event_type, payload, **_kw):
        self.sent.append((to_instance_id, event_type))
        self.payloads.append((to_instance_id, event_type, payload))

    async def peer_supports(self, _instance_id, *, min_version) -> bool:
        return True


@dataclass
class Household:
    app: Any
    db: Any
    sent: list
    client: Any
    payloads: list
    #: The admin allowed Kiki on Anna's household.
    kiki_allowed: bool = False
    #: Nobody set Kiki's switch: the pair stands for one made after she
    #: was protected (existing pairs keep what they see, owner 2026-12-03).
    kiki_unset: bool = False

    @property
    def dm(self):
        return self.app[dm_service_key]

    async def messages(self) -> int:
        row = await self.db.fetchone("SELECT COUNT(*) AS n FROM conversation_messages")
        return int(row["n"])


async def _household(
    aiohttp_client,
    tmp_dir,
    monkeypatch,
    *,
    relay_via: str | None,
    kiki_hidden: bool | None,
) -> Household:
    """Kiki's household paired with Anna's — by QR (``relay_via`` None) or
    by the §11 trust relay (``relay_via`` the introducer) — with Kiki
    hidden from it or not (the admin's per-pair visibility)."""
    app = create_app(_config(tmp_dir, "kid"))
    client = await aiohttp_client(app)
    db = app[db_key]
    outbound = _Outbound()
    dm = app[dm_service_key]
    dm._federation = outbound
    dm._groups._federation = outbound
    app[call_signaling_service_key]._federation = outbound
    app[typing_service_key]._federation = outbound
    for username, user_id, admin in (
        ("mum", "u-mum", 1),
        ("kiki", "u-kiki", 0),
        ("dad", "u-dad", 0),
    ):
        await db.enqueue(
            "INSERT INTO users(username, user_id, display_name, is_admin)"
            " VALUES(?,?,?,?)",
            (username, user_id, username.title(), admin),
        )
        await db.enqueue(
            "INSERT INTO api_tokens(token_id, user_id, label, token_hash)"
            " VALUES(?,?,?,?)",
            (f"t-{username}", user_id, "web", sha256_token_hash(f"{username}-tok")),
        )
    await db.enqueue(
        "INSERT INTO remote_instances(id, display_name, remote_identity_pk,"
        " key_self_to_remote, key_remote_to_self, remote_inbox_url,"
        " local_inbox_id, status, source, relay_via, proto_version)"
        " VALUES(?,?,?,?,?,?,?,?,?,?,?)",
        (
            ORG,
            ORG,
            "00" * 32,
            "k1",
            "k2",
            f"https://{ORG}/wh",
            f"wh-{ORG}",
            "confirmed",
            "manual",
            relay_via,
            OURS,
        ),
    )
    for user_id in ("u-anna", "u-ben"):
        await db.enqueue(
            "INSERT INTO remote_users(user_id, instance_id, remote_username,"
            " display_name) VALUES(?,?,?,?)",
            (user_id, ORG, user_id, user_id),
        )
    if kiki_hidden is not None:
        # The admin's switch for Kiki on this pair: hidden, or allowed. No
        # row (``None``): the default — hidden while she is protected
        # (owner 2026-12-02), visible for an adult.
        await db.enqueue(
            "INSERT OR REPLACE INTO peer_user_visibility(instance_id, user_id, visible)"
            " VALUES(?, 'u-kiki', ?)",
            (ORG, 0 if kiki_hidden else 1),
        )

    async def _record(self, *, to_instance_id, event_type, payload, **_kw):
        outbound.sent.append((to_instance_id, event_type))
        outbound.payloads.append((to_instance_id, event_type, payload))

    # The admin's visible-users switch and the unpair talk to the peer
    # through the federation service; only what is handed to it matters.
    monkeypatch.setattr(type(app[federation_service_key]), "send_event", _record)
    return Household(
        app=app,
        db=db,
        sent=outbound.sent,
        client=client,
        payloads=outbound.payloads,
        kiki_allowed=kiki_hidden is False,
        kiki_unset=kiki_hidden is None,
    )


async def _protect_kiki(h: Household) -> None:
    cp = h.app[child_protection_service_key]
    await cp.enable_protection(
        minor_username="kiki", declared_age=10, actor_user_id="u-mum"
    )
    if h.kiki_unset:
        # Protecting her allowed her on every pair confirmed then (existing
        # pairs keep what they see); a pair made after that has no switch.
        await h.db.enqueue(
            "DELETE FROM peer_user_visibility WHERE instance_id=? AND user_id='u-kiki'",
            (ORG,),
        )


@pytest.fixture
async def refused(aiohttp_client, tmp_dir, monkeypatch):
    """Paired by QR, but Kiki is hidden from Anna's household."""
    return await _household(
        aiohttp_client, tmp_dir, monkeypatch, relay_via=None, kiki_hidden=True
    )


@pytest.fixture
async def fresh(aiohttp_client, tmp_dir, monkeypatch):
    """A new pair: nobody set Kiki's switch for Anna's household yet."""
    return await _household(
        aiohttp_client, tmp_dir, monkeypatch, relay_via=None, kiki_hidden=None
    )


@pytest.fixture
async def allowed(aiohttp_client, tmp_dir, monkeypatch):
    """Introduced by the §11 trust relay, and the admin allowed Kiki there
    (a protected account is hidden until then)."""
    return await _household(
        aiohttp_client, tmp_dir, monkeypatch, relay_via=INTRODUCER, kiki_hidden=False
    )


async def test_a_paired_household_the_child_is_hidden_from_is_refused(refused):
    h = refused
    await _protect_kiki(h)
    with pytest.raises(DmNeedsGuardianError):
        await h.dm.create_dm(creator_username="kiki", other_user_id="u-anna")
    assert DmNeedsGuardianError().detail == (
        "This household can't see you. A grown-up decides who can."
    )


async def test_a_trust_relay_household_that_may_see_the_child_is_allowed(allowed):
    """Owner 2026-12-02: the trust relay is no reason to refuse — the
    household may see Kiki, so it may message her and she it."""
    h = allowed
    await _protect_kiki(h)
    h.sent.clear()  # protection's own USER_REMOVED (before the re-allow)
    conv = await h.dm.create_dm(creator_username="kiki", other_user_id="u-anna")
    await h.dm.send_message(conv.id, sender_username="kiki", content="hi")
    assert [to for to, _ in h.sent] == [ORG]
    inbound = h.app[federation_inbound_service_key]
    assert await inbound._guardian_withheld(conv.id, "u-anna", (), ORG) == frozenset()


async def test_a_protected_account_starts_no_dm_with_a_household_she_is_hidden_from(
    refused,
):
    h = refused
    await _protect_kiki(h)
    with pytest.raises(DmNeedsGuardianError):
        await h.dm.create_dm(creator_username="kiki", other_user_id="u-anna")
    rows = await h.db.fetchall("SELECT id FROM conversations", ())
    assert rows == []


async def test_a_protected_account_messages_a_household_that_may_see_her(allowed):
    h = allowed
    await _protect_kiki(h)
    h.sent.clear()  # protection's own USER_REMOVED (before the re-allow)
    conv = await h.dm.create_dm(creator_username="kiki", other_user_id="u-anna")
    await h.dm.send_message(conv.id, sender_username="kiki", content="hi")
    assert [to for to, _ in h.sent] == [ORG]


async def test_an_adult_messages_a_household_the_child_is_hidden_from(refused):
    h = refused
    await _protect_kiki(h)
    conv = await h.dm.create_dm(creator_username="mum", other_user_id="u-anna")
    await h.dm.send_message(conv.id, sender_username="mum", content="hi")
    assert [to for to, _ in h.sent] == [ORG]


async def test_a_dm_from_before_protection_takes_no_new_message(refused):
    """A DM started before protection was turned on stays readable, but the
    protected account sends nothing more into it."""
    h = refused
    conv = await h.dm.create_dm(creator_username="kiki", other_user_id="u-anna")
    await _protect_kiki(h)
    with pytest.raises(DmNeedsGuardianError):
        await h.dm.send_message(conv.id, sender_username="kiki", content="hi")
    assert await h.messages() == 0
    assert h.sent == []


async def test_a_protected_account_starts_no_group_with_a_refused_household(
    refused,
):
    h = refused
    await _protect_kiki(h)
    with pytest.raises(DmNeedsGuardianError):
        await h.dm.create_group_dm(
            creator_username="kiki",
            member_usernames=["dad"],
            member_user_ids=["u-anna"],
        )
    assert h.sent == []


async def test_nobody_seats_a_protected_account_beside_a_refused_household(
    refused,
):
    """Mum's group would carry Kiki's name and messages to a household the
    rule keeps Kiki from: refused, as a guardian block refuses a group."""
    h = refused
    await _protect_kiki(h)
    with pytest.raises(RecipientBlockedError) as exc:
        await h.dm.create_group_dm(
            creator_username="mum",
            member_usernames=["kiki"],
            member_user_ids=["u-anna"],
        )
    assert exc.value.code == "DM_GROUP_NOT_ALLOWED"
    group = await h.dm.create_group_dm(
        creator_username="mum", member_usernames=["dad"], member_user_ids=["u-anna"]
    )
    with pytest.raises(RecipientBlockedError):
        await h.dm.add_group_members(group.id, actor_username="mum", usernames=["kiki"])


async def _seat_kiki(h: Household, conversation_id: str) -> None:
    """Kiki seated in a group behind every gate's back (a seat no step-out
    reached): the per-send checks still hold."""
    await h.db.enqueue(
        "INSERT INTO conversation_members(conversation_id, username) VALUES(?, 'kiki')",
        (conversation_id,),
    )


async def test_protection_steps_the_account_out_of_such_a_group(refused):
    """Turning protection on steps the account out of every group seating a
    household the rule keeps it from (as a guardian block does); a group
    with only its own household stays."""
    h = refused
    mixed = await h.dm.create_group_dm(
        creator_username="mum", member_usernames=["kiki"], member_user_ids=["u-anna"]
    )
    home = await h.dm.create_group_dm(
        creator_username="mum", member_usernames=["kiki", "dad"]
    )
    await _protect_kiki(h)
    groups = {c.id for c in await h.dm._convos.list_for_user("kiki")}
    assert mixed.id not in groups
    assert home.id in groups


async def test_a_group_seat_that_escaped_takes_no_new_message(refused):
    h = refused
    await _protect_kiki(h)
    group = await h.dm.create_group_dm(
        creator_username="mum", member_usernames=["dad"], member_user_ids=["u-anna"]
    )
    await _seat_kiki(h, group.id)
    h.sent.clear()
    with pytest.raises(DmNeedsGuardianError):
        await h.dm.send_message(group.id, sender_username="kiki", content="hi")
    assert h.sent == []
    # The others still talk.
    await h.dm.send_message(group.id, sender_username="mum", content="hi")
    assert [to for to, _ in h.sent] == [ORG]


async def test_no_roster_seats_a_protected_account_beside_a_refused_household(
    refused,
):
    """A group's authority can't seat a protected account of ours beside a
    household the rule keeps it from — itself included."""
    h = refused
    await _protect_kiki(h)
    groups = h.dm.groups
    event = SimpleNamespace(from_instance=ORG, msg_id="m", event_type="x")
    assert await groups._seatable_here(event, "g", ["kiki", "dad"], set()) == (
        ["dad"],
        ["u-kiki"],
    )
    direct = SimpleNamespace(from_instance="peer-direct", msg_id="m", event_type="x")
    assert await groups._seatable_here(direct, "g", ["kiki"], {ORG}) == ([], ["u-kiki"])


async def test_a_household_refused_later_is_hidden_from_the_reader(refused):
    """Fable round 4: a household can become refused while the account
    sits in a group with it (a seat no step-out reached). Whatever the group still stores from it, the protected reader
    isn't shown — the read path asks the rule itself."""
    h = refused
    await _protect_kiki(h)
    group = await h.dm.create_group_dm(
        creator_username="mum", member_usernames=["dad"], member_user_ids=["u-anna"]
    )
    await _seat_kiki(h, group.id)
    await h.dm.send_message(group.id, sender_username="mum", content="from mum")
    await h.db.enqueue(
        "INSERT INTO conversation_messages(id, conversation_id, sender_user_id,"
        " content, type) VALUES('m-anna', ?, 'u-anna', 'from anna', 'text')",
        (group.id,),
    )
    seen = [
        m.content for m in await h.dm.list_messages(group.id, reader_username="kiki")
    ]
    assert "from anna" not in seen
    assert "from mum" in seen
    others = [
        m.content for m in await h.dm.list_messages(group.id, reader_username="dad")
    ]
    assert "from anna" in others
    # Nor the reactions on such a message.
    await h.dm.add_reaction("m-anna", username="mum", emoji="👍")
    assert await h.dm.list_reactions("m-anna", username="kiki") == []
    assert await h.dm.list_reactions("m-anna", username="dad") != []


async def _old_dm(h: Household):
    """Kiki's DM with Anna from before protection, with one message of
    hers in it."""
    conv = await h.dm.create_dm(creator_username="kiki", other_user_id="u-anna")
    msg = await h.dm.send_message(conv.id, sender_username="kiki", content="hi")
    await _protect_kiki(h)
    h.sent.clear()
    return conv, msg


async def test_no_edit_reaction_or_group_name_reaches_a_refused_household(
    refused,
):
    """Review: an edit goes out as a new message, a reaction and a group
    name carry words too — each is a send under the same rule."""
    h = refused
    _conv, msg = await _old_dm(h)
    with pytest.raises(DmNeedsGuardianError):
        await h.dm.edit_message(
            msg.id, editor_username="kiki", new_content="call me after school"
        )
    with pytest.raises(DmNeedsGuardianError):
        await h.dm.add_reaction(msg.id, username="kiki", emoji="call me 555")
    with pytest.raises(DmNeedsGuardianError):
        await h.dm.remove_reaction(msg.id, username="kiki", emoji="call me 555")
    group = await h.dm.create_group_dm(
        creator_username="mum", member_usernames=["dad"], member_user_ids=["u-anna"]
    )
    await h.db.enqueue(
        "INSERT INTO conversation_members(conversation_id, username) VALUES(?, 'kiki')",
        (group.id,),
    )
    h.sent.clear()
    with pytest.raises(DmNeedsGuardianError):
        await h.dm.rename_group(group.id, actor_username="kiki", name="secret club")
    assert h.sent == []
    stored = await h.db.fetchone(
        "SELECT content FROM conversation_messages WHERE id=?", (msg.id,)
    )
    assert stored["content"] == "hi"


async def test_no_call_or_typing_reaches_a_refused_household(refused):
    h = refused
    conv, _msg = await _old_dm(h)
    calls = h.app[call_signaling_service_key]
    with pytest.raises(DmNeedsGuardianError):
        await calls.initiate_call(
            caller_user_id="u-kiki",
            conversation_id=conv.id,
            call_type="audio",
            sdp_offer="v=0",
        )
    await h.app[typing_service_key].user_started_typing(
        conversation_id=conv.id, sender_user_id="u-kiki", sender_username="kiki"
    )
    assert h.sent == []


async def test_a_refused_household_rings_no_protected_account(refused):
    """One rule holds on the way in too: no call offer from a household
    the protected account may not message rings it."""
    h = refused
    conv, _msg = await _old_dm(h)
    calls = h.app[call_signaling_service_key]
    reason = await calls._reject_inbound_offer(
        from_instance=ORG,
        caller_user_id="u-anna",
        callee_user_id="u-kiki",
        conversation_id=conv.id,
        call_type="audio",
    )
    assert reason == "dm rule"


async def test_a_refused_household_sends_a_protected_account_no_message(
    refused,
):
    """A message from a household the protected account may not message
    doesn't land — a 1:1 (or one not here yet) is refused outright; a group
    leaves the protected account out and still reaches the others."""
    h = refused
    conv, _msg = await _old_dm(h)
    inbound = h.app[federation_inbound_service_key]
    assert await inbound._guardian_withheld(conv.id, "u-anna", (), ORG) is None
    assert (
        await inbound._guardian_withheld("new-conv", "u-anna", ("u-kiki",), ORG) is None
    )
    group = await h.dm.create_group_dm(
        creator_username="mum", member_usernames=["dad"], member_user_ids=["u-anna"]
    )
    await h.db.enqueue(
        "INSERT INTO conversation_members(conversation_id, username) VALUES(?, 'kiki')",
        (group.id,),
    )
    assert await inbound._guardian_withheld(group.id, "u-anna", (), ORG) == {"u-kiki"}


async def test_an_allowed_household_still_reaches_a_protected_account(allowed):
    h = allowed
    conv = await h.dm.create_dm(creator_username="kiki", other_user_id="u-anna")
    await _protect_kiki(h)
    inbound = h.app[federation_inbound_service_key]
    assert await inbound._guardian_withheld(conv.id, "u-anna", (), ORG) == frozenset()


async def _old_group_call(h: Household):
    """Mum's group with Kiki, Dad and Anna from before protection, and a
    call Mum rings in it."""
    await _protect_kiki(h)
    group = await h.dm.create_group_dm(
        creator_username="mum",
        member_usernames=["dad"],
        member_user_ids=["u-anna"],
    )
    await _seat_kiki(h, group.id)
    calls = h.app[call_signaling_service_key]
    started = await calls.initiate_call(
        caller_user_id="u-mum",
        conversation_id=group.id,
        call_type="audio",
        sdp_offer="v=0",
    )
    h.sent.clear()
    return group, calls, started["call_id"]


async def test_a_protected_account_opens_no_call_leg_to_a_refused_household(
    refused,
):
    """Answering Anna's mesh leg, or joining the call late, would open a
    leg to her household: refused. Answering Mum (at home) is fine."""
    h = refused
    _group, calls, call_id = await _old_group_call(h)
    with pytest.raises(DmNeedsGuardianError):
        await calls.answer_call(
            call_id=call_id,
            answerer_user_id="u-kiki",
            sdp_answer="v=0",
            to_user_id="u-anna",
        )
    with pytest.raises(DmNeedsGuardianError):
        await calls.join_call(
            call_id=call_id, joiner_user_id="u-kiki", sdp_offers={"u-anna": "v=0"}
        )
    # Nor do its ICE candidates go there.
    await calls.add_ice_candidate(
        call_id=call_id, from_user_id="u-kiki", candidate={"candidate": "call me"}
    )
    assert h.sent == []
    await calls.answer_call(
        call_id=call_id, answerer_user_id="u-kiki", sdp_answer="v=0"
    )


async def test_a_protected_account_adds_nobody_of_a_refused_household(refused):
    h = refused
    group = await h.dm.create_group_dm(
        creator_username="kiki", member_usernames=["mum", "dad"]
    )
    await _protect_kiki(h)
    with pytest.raises(DmNeedsGuardianError):
        await h.dm.add_group_members(
            group.id, actor_username="kiki", user_ids=["u-anna"]
        )


async def test_dm_history_from_a_refused_household_does_not_land(refused):
    """The history catch-up is no way round the inbound rule: a 1:1's
    messages from a refused household are refused; a group's are kept for
    the others. Keyed on the sender's own household."""
    h = refused
    conv, _msg = await _old_dm(h)
    receiver = h.app[dm_history_receiver_key]
    assert await receiver._guardian_blocked_here(conv.id, "u-anna") is True
    # One of our own people is never held back.
    assert await receiver._guardian_blocked_here(conv.id, "u-dad") is False
    # A sender we know no home for is judged by the household that sent it.
    assert await receiver._guardian_blocked_here(conv.id, "u-ghost", ORG) is True
    group = await h.dm.create_group_dm(
        creator_username="mum", member_usernames=["dad"], member_user_ids=["u-anna"]
    )
    await h.db.enqueue(
        "INSERT INTO conversation_members(conversation_id, username) VALUES(?, 'kiki')",
        (group.id,),
    )
    assert await receiver._guardian_blocked_here(group.id, "u-anna") is False


async def test_a_group_message_relayed_by_an_allowed_household_is_keyed_on_its_sender(
    refused,
):
    """A group's authority relays other households' members: the rule asks
    the sender's own household, not the relaying one (an allowed one)."""
    h = refused
    await _protect_kiki(h)
    group = await h.dm.create_group_dm(
        creator_username="mum", member_usernames=["dad"], member_user_ids=["u-anna"]
    )
    await _seat_kiki(h, group.id)
    # A household that may see Kiki relays it.
    await h.db.enqueue(
        "INSERT INTO remote_instances(id, display_name, remote_identity_pk,"
        " key_self_to_remote, key_remote_to_self, remote_inbox_url,"
        " local_inbox_id, status, source) VALUES('peer-direct', 'D', ?, 'k1',"
        " 'k2', 'https://d/wh', 'wh-d', 'confirmed', 'manual')",
        ("00" * 32,),
    )
    inbound = h.app[federation_inbound_service_key]
    assert await inbound._guardian_withheld(group.id, "u-anna", (), "peer-direct") == {
        "u-kiki"
    }


def _roster_from_org(h: Household, conv_id: str, version: int) -> FederationEvent:
    own = h.dm.groups._own_instance_id
    return FederationEvent(
        msg_id=f"r-{version}",
        event_type=FederationEventType.DM_GROUP_ROSTER,
        from_instance=ORG,
        to_instance=own,
        timestamp=datetime.now(UTC).isoformat(),
        payload={
            "conversation_id": conv_id,
            "version": version,
            "name": "grp",
            "members": [
                {"user_id": "u-mum", "instance_id": own, "username": "mum"},
                {"user_id": "u-kiki", "instance_id": own, "username": "kiki"},
                {"user_id": "u-anna", "instance_id": ORG, "username": "u-anna"},
            ],
        },
    )


async def test_a_refused_seat_is_declined_to_the_authority_every_time(refused):
    """A roster from a refused authority seats Mum but not Kiki, and tells
    the authority Kiki isn't there — on the first roster of a new group,
    and again on the next one (a lost leave is repeated)."""
    h = refused
    await _protect_kiki(h)
    conv_id = mint_owner_bound_id(
        GROUP_CONVERSATION_KIND, space_id="", owner_user_id=ORG
    )
    for version in (1, 2):
        h.sent.clear()
        await h.dm.groups._on_roster(_roster_from_org(h, conv_id, version))
        assert (ORG, FederationEventType.DM_GROUP_LEAVE) in h.sent
    seated = {m.username for m in await h.dm._convos.list_members(conv_id)}
    assert seated == {"mum"}


# ─── A household becomes refused later (§CP.F3) ─────────────────────────


async def _mixed_and_home_groups(h: Household):
    """Mum's group with Kiki, Dad and Anna, and one with only her own
    household — both from before anything changed."""
    await _protect_kiki(h)
    mixed = await h.dm.create_group_dm(
        creator_username="mum",
        member_usernames=["kiki", "dad"],
        member_user_ids=["u-anna"],
    )
    home = await h.dm.create_group_dm(
        creator_username="mum", member_usernames=["kiki", "dad"]
    )
    return mixed, home


async def _groups_of(h: Household, username: str) -> set[str]:
    return {c.id for c in await h.dm._convos.list_for_user(username)}


async def _set_visible(h: Household, user_id: str, visible: bool) -> None:
    resp = await h.client.patch(
        f"/api/pairing/connections/{ORG}/visible-users",
        json={"updates": [{"user_id": user_id, "visible": visible}]},
        headers={"Authorization": "Bearer mum-tok"},
    )
    assert resp.status == 200, await resp.text()


async def test_hiding_the_child_from_a_household_steps_her_out_of_its_groups(
    allowed,
):
    """The admin hides Kiki from Anna's household: the rule now refuses it,
    so Kiki steps out of every group seating it (as when protection is
    turned on). A group of her own household stays."""
    h = allowed
    mixed, home = await _mixed_and_home_groups(h)
    assert mixed.id in await _groups_of(h, "kiki")
    await _set_visible(h, "u-kiki", False)
    groups = await _groups_of(h, "kiki")
    assert mixed.id not in groups
    assert home.id in groups
    with pytest.raises(DmNeedsGuardianError):
        await h.dm.create_dm(creator_username="kiki", other_user_id="u-anna")


async def test_hiding_an_adult_steps_nobody_out(allowed):
    h = allowed
    mixed, _home = await _mixed_and_home_groups(h)
    await _set_visible(h, "u-dad", False)
    assert mixed.id in await _groups_of(h, "dad")
    assert mixed.id in await _groups_of(h, "kiki")


async def test_an_unpair_steps_the_child_out_of_a_group_we_own_with_that_household(
    allowed,
):
    """The pairing ends: Mum's group (this household is its authority)
    still seats Anna, so Kiki steps out of it. Mum and Dad, adults, stay."""
    h = allowed
    mixed, home = await _mixed_and_home_groups(h)
    await h.app[peer_unpair_service_key].forget(ORG)
    kiki = await _groups_of(h, "kiki")
    assert mixed.id not in kiki
    assert home.id in kiki
    assert mixed.id in await _groups_of(h, "dad")
    assert mixed.id in await _groups_of(h, "mum")


async def test_one_hide_steps_the_child_out_once_and_a_resent_hide_again(
    allowed, monkeypatch
):
    """A PATCH naming the child twice runs the step-out once; re-sending
    the hide runs it again (the step-out is idempotent, so that is the
    admin's retry — and it heals a seat that escaped earlier)."""
    h = allowed
    await _protect_kiki(h)
    calls: list[str] = []

    async def _spy(self, user_id):
        calls.append(user_id)

    monkeypatch.setattr(type(h.dm), "on_households_refused", _spy)
    resp = await h.client.patch(
        f"/api/pairing/connections/{ORG}/visible-users",
        json={
            "updates": [
                {"user_id": "u-kiki", "visible": False},
                {"user_id": "u-kiki", "visible": False},
            ]
        },
        headers={"Authorization": "Bearer mum-tok"},
    )
    assert resp.status == 200, await resp.text()
    assert calls == ["u-kiki"]
    await _set_visible(h, "u-kiki", False)
    assert calls == ["u-kiki", "u-kiki"]


async def test_a_failed_step_out_is_reported_and_a_resent_hide_retries_it(
    allowed, monkeypatch
):
    """Fable F1: a group the child could not leave makes the hide answer
    422 (the hide itself stands); sending it again retries the step-out."""
    h = allowed
    mixed, _home = await _mixed_and_home_groups(h)
    real_leave = type(h.dm).leave
    boom = {"on": True}

    async def _leave(self, conversation_id, *, username):
        if boom["on"]:
            raise RuntimeError("transient failure")
        return await real_leave(self, conversation_id, username=username)

    monkeypatch.setattr(type(h.dm), "leave", _leave)
    resp = await h.client.patch(
        f"/api/pairing/connections/{ORG}/visible-users",
        json={"updates": [{"user_id": "u-kiki", "visible": False}]},
        headers={"Authorization": "Bearer mum-tok"},
    )
    assert resp.status == 422, await resp.text()
    assert "Try again" in (await resp.json())["error"]["detail"]
    assert mixed.id in await _groups_of(h, "kiki")
    # The hide itself was written.
    assert not await h.app[child_protection_service_key].is_dm_allowed(
        sender_user_id="u-kiki", target_instance_id=ORG
    )
    boom["on"] = False
    await _set_visible(h, "u-kiki", False)
    assert mixed.id not in await _groups_of(h, "kiki")


async def test_hiding_the_child_ends_her_call_with_that_household(allowed):
    """Fable F5: a live call with a household that becomes refused ends
    for the protected account."""
    h = allowed
    await _protect_kiki(h)
    conv = await h.dm.create_dm(creator_username="kiki", other_user_id="u-anna")
    calls = h.app[call_signaling_service_key]
    started = await calls.initiate_call(
        caller_user_id="u-kiki",
        conversation_id=conv.id,
        call_type="audio",
        sdp_offer="v=0",
    )
    assert calls.get_call(started["call_id"]) is not None
    await _set_visible(h, "u-kiki", False)
    assert calls.get_call(started["call_id"]) is None


async def test_protecting_the_child_ends_her_call_with_a_household_that_hid_her(
    refused,
):
    """An admin hid Kiki from Anna's household while she was an adult; once
    she is protected that household is refused, so her live call with it
    ends, as a hide ends it — the one refusal path runs for every gate."""
    h = refused
    conv = await h.dm.create_dm(creator_username="kiki", other_user_id="u-anna")
    calls = h.app[call_signaling_service_key]
    started = await calls.initiate_call(
        caller_user_id="u-kiki",
        conversation_id=conv.id,
        call_type="audio",
        sdp_offer="v=0",
    )
    await h.app[child_protection_service_key].enable_protection(
        minor_username="kiki", declared_age=10, actor_user_id="u-mum"
    )
    assert calls.get_call(started["call_id"]) is None


async def test_an_adults_call_is_not_ended(allowed):
    h = allowed
    await _protect_kiki(h)
    conv = await h.dm.create_dm(creator_username="mum", other_user_id="u-anna")
    calls = h.app[call_signaling_service_key]
    started = await calls.initiate_call(
        caller_user_id="u-mum",
        conversation_id=conv.id,
        call_type="audio",
        sdp_offer="v=0",
    )
    await h.app[call_signaling_service_key].on_households_refused("u-mum")
    assert calls.get_call(started["call_id"]) is not None


async def test_a_dropped_roster_entry_still_counts_its_household(allowed):
    """Fable F7: a roster entry ``_seats_from`` drops (here: a person
    claimed on a household they are not homed on) still names a household
    — the protected account is not seated beside it (fail closed)."""
    h = allowed
    await _protect_kiki(h)
    own = h.dm.groups._own_instance_id
    conv_id = mint_owner_bound_id(
        GROUP_CONVERSATION_KIND, space_id="", owner_user_id=ORG
    )
    event = FederationEvent(
        msg_id="r-x",
        event_type=FederationEventType.DM_GROUP_ROSTER,
        from_instance=ORG,
        to_instance=own,
        timestamp=datetime.now(UTC).isoformat(),
        payload={
            "conversation_id": conv_id,
            "version": 1,
            "name": "grp",
            "members": [
                {"user_id": "u-mum", "instance_id": own, "username": "mum"},
                {"user_id": "u-kiki", "instance_id": own, "username": "kiki"},
                {"user_id": "u-anna", "instance_id": "peer-unknown", "username": "a"},
            ],
        },
    )
    await h.dm.groups._on_roster(event)
    seated = {m.username for m in await h.dm._convos.list_members(conv_id)}
    assert seated == {"mum"}


def _typing_from_anna(conv_id: str) -> FederationEvent:
    return FederationEvent(
        msg_id=f"t-{conv_id}",
        event_type=FederationEventType.DM_USER_TYPING,
        from_instance=ORG,
        to_instance="us",
        timestamp=datetime.now(UTC).isoformat(),
        payload={"conversation_id": conv_id, "sender_user_id": "u-anna"},
    )


class _TypingSockets:
    """The typing service's WebSocket boundary: records who is told."""

    def __init__(self) -> None:
        self.told: list[str] = []

    async def broadcast_to_users(self, user_ids, _frame) -> int:
        self.told.extend(user_ids)
        return len(list(user_ids))


async def test_typing_from_a_refused_household_reaches_no_protected_account(
    refused,
):
    """One rule on the way in: "is typing" from a household the protected
    account may not message isn't shown to her, in an old 1:1 or in a
    group seat no step-out reached — the adults still see it."""
    h = refused
    conv, _msg = await _old_dm(h)
    group = await h.dm.create_group_dm(
        creator_username="mum", member_usernames=["dad"], member_user_ids=["u-anna"]
    )
    await _seat_kiki(h, group.id)
    typing = h.app[typing_service_key]
    sockets = _TypingSockets()
    typing._ws = sockets
    await typing.handle_remote_typing(_typing_from_anna(conv.id))
    assert sockets.told == []
    await typing.handle_remote_typing(_typing_from_anna(group.id))
    assert sorted(sockets.told) == ["u-dad", "u-mum"]


async def test_typing_from_an_allowed_household_reaches_a_protected_account(
    allowed,
):
    h = allowed
    conv, _msg = await _old_dm(h)
    typing = h.app[typing_service_key]
    sockets = _TypingSockets()
    typing._ws = sockets
    await typing.handle_remote_typing(_typing_from_anna(conv.id))
    assert sockets.told == ["u-kiki"]


async def _get(h: Household, path: str, username: str):
    """GET *path* as *username*. Protection revokes the fixture's token (an
    API token, not a sign-in), so it stands in for her sign-in session."""
    await h.db.enqueue(
        "UPDATE api_tokens SET revoked_at=NULL WHERE token_id=?", (f"t-{username}",)
    )
    resp = await h.client.get(path, headers={"Authorization": f"Bearer {username}-tok"})
    assert resp.status == 200, await resp.text()
    return await resp.json()


async def test_no_unread_count_counts_what_the_protected_reader_is_not_shown(
    refused,
):
    """A message stored before the household became refused is hidden from
    the protected reader (the read path asks the rule) — so no unread count
    she sees counts it: the conversation row, the per-conversation count
    and the corner's total all agree with the message list. An adult in the
    same group still counts it."""
    h = refused
    conv, _msg = await _old_dm(h)
    group = await h.dm.create_group_dm(
        creator_username="mum", member_usernames=["dad"], member_user_ids=["u-anna"]
    )
    await _seat_kiki(h, group.id)
    for msg_id, conv_id in (("m-a1", conv.id), ("m-a2", group.id)):
        await h.db.enqueue(
            "INSERT INTO conversation_messages(id, conversation_id, sender_user_id,"
            " content, type) VALUES(?, ?, 'u-anna', 'from anna', 'text')",
            (msg_id, conv_id),
        )
    for conv_id in (conv.id, group.id):
        shown = await h.dm.list_messages(conv_id, reader_username="kiki")
        assert all(m.sender_user_id != "u-anna" for m in shown)
        assert await _get(h, f"/api/conversations/{conv_id}/unread", "kiki") == {
            "unread": 0
        }
        row = await _get(h, f"/api/conversations/{conv_id}", "kiki")
        assert row["unread"] == 0
    rows = await _get(h, "/api/conversations", "kiki")
    assert [r["unread"] for r in rows] == [0, 0]
    corner = await _get(h, "/api/me/corner", "kiki")
    assert corner["unread_conversations"] == 0
    # The adults beside her still count Anna's message.
    assert await _get(h, f"/api/conversations/{group.id}/unread", "dad") == {
        "unread": 1
    }
    assert (await _get(h, "/api/me/corner", "dad"))["unread_conversations"] == 1


async def test_a_thread_says_whether_the_reader_may_send_into_it(refused):
    """A 1:1 from before protection stays listed: its row says the account
    can't send into it (``DM_NEEDS_GUARDIAN``, the refusal a send gets), so
    the composer can say so before the first try. An adult may send."""
    h = refused
    conv, _msg = await _old_dm(h)
    group = await h.dm.create_group_dm(
        creator_username="mum", member_usernames=["dad"], member_user_ids=["u-anna"]
    )
    row = await _get(h, f"/api/conversations/{conv.id}", "kiki")
    assert (row["can_send"], row["send_refused"]) == (False, "DM_NEEDS_GUARDIAN")
    rows = await _get(h, "/api/conversations", "kiki")
    assert [(r["can_send"], r["send_refused"]) for r in rows] == [
        (False, "DM_NEEDS_GUARDIAN")
    ]
    with pytest.raises(DmNeedsGuardianError):
        await h.dm.send_message(conv.id, sender_username="kiki", content="hi")
    adult = await _get(h, f"/api/conversations/{group.id}", "mum")
    assert (adult["can_send"], adult["send_refused"]) == (True, None)


async def test_a_thread_with_a_household_that_may_see_her_takes_her_messages(
    allowed,
):
    h = allowed
    conv, _msg = await _old_dm(h)
    row = await _get(h, f"/api/conversations/{conv.id}", "kiki")
    assert (row["can_send"], row["send_refused"]) == (True, None)


def _verdicts(friends: dict) -> dict[str, tuple[bool, str | None]]:
    rows = list(friends["instance"]["members"])
    for household in friends["households"]:
        rows.extend(household["members"])
    return {r["user_id"]: (r["can_message"], r["message_refused"]) for r in rows}


async def test_the_dm_picker_says_whom_the_protected_account_may_message(refused):
    """``/api/friends`` (the new-chat picker) marks the people of a household
    the DM rule refuses the account with the refusal a send would get; her
    own household and everyone for an adult stay open."""
    h = refused
    await _protect_kiki(h)
    kiki = _verdicts(await _get(h, "/api/friends", "kiki"))
    refused_row = (False, "DM_NEEDS_GUARDIAN")
    assert kiki["u-anna"] == kiki["u-ben"] == refused_row
    assert kiki["u-mum"] == (True, None)
    person = await _get(h, "/api/friends/u-anna", "kiki")
    assert (person["can_message"], person["message_refused"]) == refused_row
    mum = _verdicts(await _get(h, "/api/friends", "mum"))
    assert set(mum.values()) == {(True, None)}


async def test_the_dm_picker_opens_a_household_that_may_see_her(allowed):
    h = allowed
    await _protect_kiki(h)
    kiki = _verdicts(await _get(h, "/api/friends", "kiki"))
    assert kiki["u-anna"] == (True, None)


# ─── Review: the rest of what a protected reader sees ───────────────────


async def _anna_wrote(h: Household, conv_id: str, msg_id: str) -> None:
    """A message from Anna stored in *conv_id*, and the bell it rang for
    Kiki (as the inbound path would)."""
    await h.db.enqueue(
        "INSERT INTO conversation_messages(id, conversation_id, sender_user_id,"
        " content, type) VALUES(?, ?, 'u-anna', 'from anna', 'text')",
        (msg_id, conv_id),
    )
    await h.db.enqueue(
        "INSERT INTO notifications(id, user_id, type, title, link_url)"
        " VALUES(?, 'u-kiki', 'dm_message', 'Anna', ?)",
        (f"n-{msg_id}", f"/dms/{conv_id}"),
    )


async def _reseat_kiki(h: Household, conversation_id: str) -> None:
    """Kiki's seat back after a step-out (a seat no step-out reached)."""
    await h.db.enqueue(
        "INSERT INTO conversation_members(conversation_id, username)"
        " VALUES(?, 'kiki') ON CONFLICT(conversation_id, username)"
        " DO UPDATE SET deleted_at=NULL",
        (conversation_id,),
    )


async def _bell(h: Household, username: str) -> int:
    return (await _get(h, "/api/notifications/unread-count", username))["unread"]


async def test_hiding_the_child_clears_the_bell_of_what_she_no_longer_sees(
    allowed,
):
    """Anna's message rang Kiki's bell; once the admin hides Kiki from
    Anna's household she is never shown it — so it no longer rings. A bell
    over something she still sees stays."""
    h = allowed
    conv, _msg = await _old_dm(h)
    home = await h.dm.create_group_dm(
        creator_username="mum", member_usernames=["kiki", "dad"]
    )
    await _anna_wrote(h, conv.id, "m-b1")
    await h.dm.send_message(home.id, sender_username="dad", content="dinner")
    assert await _bell(h, "kiki") == 2
    await _set_visible(h, "u-kiki", False)
    assert await _bell(h, "kiki") == 1


async def test_turning_protection_on_clears_the_bell_of_a_refused_household(
    refused,
):
    h = refused
    conv = await h.dm.create_dm(creator_username="kiki", other_user_id="u-anna")
    await _anna_wrote(h, conv.id, "m-b2")
    assert await _bell(h, "kiki") == 1
    await _protect_kiki(h)
    assert await _bell(h, "kiki") == 0


async def test_a_group_with_a_guardian_blocked_person_says_she_cant_send(allowed):
    """Review: a send also refuses a protected account in a group seating
    someone her guardian blocked (§CP.F2) — the row says so too."""
    h = allowed
    await _protect_kiki(h)
    group = await h.dm.create_group_dm(
        creator_username="mum", member_usernames=["kiki", "dad"]
    )
    cp = h.app[child_protection_service_key]
    await cp.add_guardian(
        minor_user_id="u-kiki", guardian_user_id="u-mum", actor_user_id="u-mum"
    )
    await cp.block_user_for_minor(
        minor_user_id="u-kiki", blocked_user_id="u-dad", guardian_user_id="u-mum"
    )
    await _reseat_kiki(h, group.id)  # a seat the block's step-out missed
    with pytest.raises(RecipientBlockedError) as exc:
        await h.dm.send_message(group.id, sender_username="kiki", content="hi")
    row = await _get(h, f"/api/conversations/{group.id}", "kiki")
    assert (row["can_send"], row["send_refused"]) == (False, exc.value.code)
    # Dad isn't told anything (no personal block shows for an adult).
    adult = await _get(h, f"/api/conversations/{group.id}", "dad")
    assert (adult["can_send"], adult["send_refused"]) == (True, None)


async def test_a_group_whose_refused_household_is_only_its_authority(refused):
    """A group another household keeps (its authority) reaches that
    household even when it seats nobody of it: refused for her."""
    h = refused
    conv_id = mint_owner_bound_id(
        GROUP_CONVERSATION_KIND, space_id="", owner_user_id=ORG
    )
    await h.db.enqueue(
        "INSERT INTO conversations(id, type, name) VALUES(?, 'group_dm', 'grp')",
        (conv_id,),
    )
    for username in ("mum", "kiki"):
        await h.db.enqueue(
            "INSERT INTO conversation_members(conversation_id, username) VALUES(?, ?)",
            (conv_id, username),
        )
    await _protect_kiki(h)
    await _reseat_kiki(h, conv_id)  # a seat protection's step-out missed
    assert await h.dm._convos.list_remote_members(conv_id) == []
    row = await _get(h, f"/api/conversations/{conv_id}", "kiki")
    assert (row["can_send"], row["send_refused"]) == (False, "DM_NEEDS_GUARDIAN")


async def test_a_bazaar_thread_row_counts_only_what_she_is_shown(refused, monkeypatch):
    h = refused
    conv, _msg = await _old_dm(h)
    await _anna_wrote(h, conv.id, "m-b3")
    threads = h.app[bazaar_thread_service_key]

    async def _list_threads(self, post_id, *, username):
        info = SimpleNamespace(other_user_id="u-anna", writable=True, closes_at=None)
        return [(conv, info)]

    monkeypatch.setattr(type(threads), "list_threads", _list_threads)
    rows = await _get(h, "/api/bazaar/p1/threads", "kiki")
    assert [r["unread"] for r in rows] == [0]
    # The stored message is there — only her count leaves it out.
    assert await h.dm._convos.count_unread(conv.id, "kiki") == 1


async def test_a_hidden_message_does_not_hush_the_next_alert(refused):
    """The burst check (one alert per burst) compares with the message
    before: one she is never shown is not it — Dad's first message in an
    hour still alerts her though Anna's hidden one came a minute ago."""
    h = refused
    await _protect_kiki(h)
    group = await h.dm.create_group_dm(
        creator_username="mum", member_usernames=["dad"], member_user_ids=["u-anna"]
    )
    await _reseat_kiki(h, group.id)
    now = datetime.now(UTC)
    for msg_id, sender, ago in (
        ("m-old", "u-dad", 3600),
        ("m-anna", "u-anna", 60),
        ("m-new", "u-dad", 0),
    ):
        await h.db.enqueue(
            "INSERT INTO conversation_messages(id, conversation_id, sender_user_id,"
            " content, type, created_at) VALUES(?, ?, ?, 'x', 'text', ?)",
            (msg_id, group.id, sender, (now - timedelta(seconds=ago)).isoformat()),
        )
    notif = h.app[notification_service_key]
    kiki = await h.app[user_repo_key].get("kiki")
    event = SimpleNamespace(conversation_id=group.id, message_id="m-new")
    assert await notif._chat_alerts(event, kiki) is True


# ─── Owner 2026-12-02: a protected account is hidden until allowed ──────


def _profile_users(h: Household, event_type) -> list[str]:
    """Whose profile went to Anna's household in *event_type* envelopes."""
    out: list[str] = []
    for to, etype, payload in h.payloads:
        if to != ORG or etype != event_type:
            continue
        if etype == FederationEventType.USERS_SYNC:
            out.extend(u["user_id"] for u in payload["users"])
        else:
            out.append(payload["user_id"])
    return out


async def test_a_new_pair_sees_no_protected_account_until_allowed(fresh):
    """No switch set for this pair: an adult is visible, a protected
    account is hidden — refused by the DM rule, left out of the roster
    snapshot, and reported hidden to the admin's toggle."""
    h = fresh
    await _protect_kiki(h)
    with pytest.raises(DmNeedsGuardianError):
        await h.dm.create_dm(creator_username="kiki", other_user_id="u-anna")
    await h.app[users_sync_outbound_key].send_snapshot(ORG)
    roster = _profile_users(h, FederationEventType.USERS_SYNC)
    assert "u-mum" in roster and "u-kiki" not in roster
    resp = await h.client.get(
        f"/api/pairing/connections/{ORG}/visible-users",
        headers={"Authorization": "Bearer mum-tok"},
    )
    users = {u["user_id"]: u["visible"] for u in (await resp.json())["users"]}
    assert users["u-kiki"] is False and users["u-mum"] is True


async def test_allowing_the_child_lets_her_message_and_sends_her_profile(fresh):
    h = fresh
    await _protect_kiki(h)
    h.payloads.clear()
    await _set_visible(h, "u-kiki", True)
    assert "u-kiki" in _profile_users(h, FederationEventType.USER_UPDATED)
    row = await h.db.fetchone(
        "SELECT visible FROM peer_user_visibility WHERE user_id='u-kiki'", ()
    )
    assert row["visible"] == 1
    await h.dm.create_dm(creator_username="kiki", other_user_id="u-anna")


async def test_turning_protection_on_keeps_her_where_the_household_saw_her(fresh):
    """Existing pairs keep what they see (owner 2026-12-03): Anna's
    household saw Kiki as an adult (no switch); protecting her writes the
    allow there, so nothing is removed and she may still message it. Off
    again: her profile goes there as before."""
    h = fresh
    h.payloads.clear()
    await h.app[child_protection_service_key].enable_protection(
        minor_username="kiki", declared_age=10, actor_user_id="u-mum"
    )
    assert "u-kiki" not in _profile_users(h, FederationEventType.USER_REMOVED)
    row = await h.db.fetchone(
        "SELECT visible FROM peer_user_visibility WHERE user_id='u-kiki'", ()
    )
    assert row["visible"] == 1
    await h.dm.create_dm(creator_username="kiki", other_user_id="u-anna")
    h.payloads.clear()
    await h.app[child_protection_service_key].disable_protection(
        minor_username="kiki", actor_user_id="u-mum"
    )
    assert "u-kiki" not in _profile_users(h, FederationEventType.USER_REMOVED)


async def test_an_adults_allow_survives_protection(allowed):
    """An allow an admin gave Kiki as an adult stays when she is protected:
    nothing is removed and she may message Anna's household."""
    h = allowed
    h.payloads.clear()
    await h.app[child_protection_service_key].enable_protection(
        minor_username="kiki", declared_age=10, actor_user_id="u-mum"
    )
    assert "u-kiki" not in _profile_users(h, FederationEventType.USER_REMOVED)
    await h.dm.create_dm(creator_username="kiki", other_user_id="u-anna")


async def test_a_hide_set_while_she_was_an_adult_survives_protection(refused):
    h = refused
    await h.app[child_protection_service_key].enable_protection(
        minor_username="kiki", declared_age=10, actor_user_id="u-mum"
    )
    row = await h.db.fetchone(
        "SELECT visible FROM peer_user_visibility WHERE user_id='u-kiki'", ()
    )
    assert row["visible"] == 0
    with pytest.raises(DmNeedsGuardianError):
        await h.dm.create_dm(creator_username="kiki", other_user_id="u-anna")


# ─── Review C1: a space invite to her follows the same rule ─────────────


def _invite_to_kiki(event_type: FederationEventType) -> FederationEvent:
    return FederationEvent(
        msg_id=f"inv-{event_type.value}",
        event_type=event_type,
        from_instance=ORG,
        to_instance="us",
        timestamp=datetime.now(UTC).isoformat(),
        payload={
            "space_id": "sp-anna",
            "invite_token": "tok-1",
            "invitee_user_id": "u-kiki",
            "inviter_user_id": "u-anna",
        },
    )


async def _invitations_for_kiki(h: Household) -> int:
    row = await h.db.fetchone(
        "SELECT COUNT(*) AS n FROM space_invitations"
        " WHERE invited_user_id='u-kiki' OR remote_user_id='u-kiki'",
        (),
    )
    return int(row["n"])


async def _deliver_invites(h: Household) -> None:
    await h.app[private_invite_handler_key]._on_invite(
        _invite_to_kiki(FederationEventType.SPACE_PRIVATE_INVITE)
    )
    await h.app[space_invite_handlers_key]._on_invite(
        _invite_to_kiki(FederationEventType.SPACE_INVITE)
    )


async def test_a_refused_household_invites_a_protected_account_nowhere(refused):
    """An invite is something personal passing between two people: a
    household she may not exchange with (``_may_exchange``) gets nothing
    stored for her — dropped silently, as a DM would be."""
    h = refused
    await _protect_kiki(h)
    await _deliver_invites(h)
    assert await _invitations_for_kiki(h) == 0


async def test_an_allowed_household_invites_a_protected_account(allowed):
    h = allowed
    await _protect_kiki(h)
    await _deliver_invites(h)
    assert await _invitations_for_kiki(h) == 2


async def _relayed_invite_lands_nothing(h: Household) -> None:
    await _protect_kiki(h)
    seen: list[RemoteSpaceInviteReceived] = []

    async def _grab(evt: RemoteSpaceInviteReceived) -> None:
        seen.append(evt)

    h.app[event_bus_key].subscribe(RemoteSpaceInviteReceived, _grab)
    await h.app[space_invite_handlers_key]._on_invite_via(
        _invite_to_kiki(FederationEventType.SPACE_INVITE_VIA)
    )
    assert await _invitations_for_kiki(h) == 0
    assert seen == []


async def test_a_relayed_invite_reaches_no_protected_account(refused):
    """Final review B1: a ``SPACE_INVITE_VIA`` came through an intermediary
    and names no household we know. The DM rule reads an unknown household
    as refused for a protected account (fail closed) — never as one of our
    own: no invitation is stored for her and nothing is announced."""
    await _relayed_invite_lands_nothing(refused)


async def test_a_relayed_invite_is_refused_even_beside_an_allowed_pair(allowed):
    """The relay hides which household sent it, so even a pair that may
    see her does not make a relayed invite land."""
    await _relayed_invite_lands_nothing(allowed)


async def test_a_relayed_invite_still_reaches_an_adult(refused):
    h = refused
    await _protect_kiki(h)
    event = _invite_to_kiki(FederationEventType.SPACE_INVITE_VIA)
    event.payload["invitee_user_id"] = "u-dad"
    await h.app[space_invite_handlers_key]._on_invite_via(event)
    row = await h.db.fetchone(
        "SELECT COUNT(*) AS n FROM space_invitations WHERE invited_user_id='u-dad'",
        (),
    )
    assert int(row["n"]) == 1


async def test_unpairing_ends_the_childs_call_with_that_household(allowed):
    """Final review S1: the unpair purges that household's people before it
    tells the gates, so a participant's home is no longer known when the
    call gate asks. A participant of no known household counts as refused
    (fail closed): the call ends."""
    h = allowed
    await _protect_kiki(h)
    conv = await h.dm.create_dm(creator_username="kiki", other_user_id="u-anna")
    calls = h.app[call_signaling_service_key]
    started = await calls.initiate_call(
        caller_user_id="u-kiki",
        conversation_id=conv.id,
        call_type="audio",
        sdp_offer="v=0",
    )
    assert calls.get_call(started["call_id"]) is not None
    await h.app[peer_unpair_service_key].forget(ORG)
    assert calls.get_call(started["call_id"]) is None


# ── Existing pairs keep what they see (owner 2026-12-03) ────────────────


def _peer_row(c, iid: str) -> None:
    c.execute(
        "INSERT INTO remote_instances(id, display_name, remote_identity_pk,"
        " key_self_to_remote, key_remote_to_self, remote_inbox_url,"
        " local_inbox_id, status, source)"
        " VALUES(?, 'P', 'aa', 'k', 'k', 'https://x', ?, 'confirmed', 'manual')",
        (iid, f"wh-{iid}"),
    )


async def test_an_existing_pair_keeps_seeing_and_messaging_the_child_across_the_update(
    tmp_path,
):
    """Hidden-until-allowed is for households paired after the update. A
    child protected before it, on a pair confirmed before it, stays visible
    there and may still message it; a household paired after the update
    starts without her until an admin allows her."""
    path = tmp_path / "upgrade.db"
    c = connect(path, isolation_level=None)
    c.execute("PRAGMA foreign_keys=ON")
    c.execute(
        "CREATE TABLE IF NOT EXISTS schema_version ("
        " version INTEGER PRIMARY KEY, description TEXT,"
        " applied_at TEXT NOT NULL DEFAULT (datetime('now')))"
    )
    apply_through(c, 166)
    c.execute(
        "INSERT INTO users(username, user_id, display_name,"
        " child_protection_enabled, is_minor, declared_age)"
        " VALUES('kiki', 'u-kiki', 'Kiki', 1, 1, 10)"
    )
    _peer_row(c, "grandma")
    c.close()

    db = AsyncDatabase(path, batch_timeout_ms=10)
    await db.startup()  # the update: migration 0167 runs here
    try:
        cp = ChildProtectionService(SqliteCpRepo(db), SqliteUserRepo(db), EventBus())
        visibility = SqlitePeerUserVisibilityRepo(db)
        assert "u-kiki" not in await visibility.hidden_user_ids_for_peer("grandma")
        assert await cp.is_dm_allowed(
            sender_user_id="u-kiki", target_instance_id="grandma"
        )
        await db.enqueue(
            "INSERT INTO remote_instances(id, display_name, remote_identity_pk,"
            " key_self_to_remote, key_remote_to_self, remote_inbox_url,"
            " local_inbox_id, status, source)"
            " VALUES('newpeer', 'P', 'aa', 'k', 'k', 'https://x', 'wh-new',"
            " 'confirmed', 'manual')"
        )
        assert "u-kiki" in await visibility.hidden_user_ids_for_peer("newpeer")
        assert not await cp.is_dm_allowed(
            sender_user_id="u-kiki", target_instance_id="newpeer"
        )
    finally:
        await db.shutdown()
