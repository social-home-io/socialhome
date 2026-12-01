"""Release-blocker protocol tests: a protected account's DMs follow the DM
rule (§CP.F3).

Marked ``@pytest.mark.security``.

One real application — Kiki's household, Kiki (10) a protected account and
Mum her guardian — paired with Anna's household either by QR or through the
§11 trust relay (``relay_via`` the introducer). #1465 made the one rule
(``ChildProtectionService.is_dm_allowed``) refuse trust-relay households,
and ``docs/api.md`` says DMs ask it — but the DM paths never did: a
protected account could start a DM or a group with, and send to, anyone on
a paired household. Now a protected account starts a DM, starts or grows a
group, or sends a message only where every other household in it is one
the rule lets it message; otherwise ``403 DM_NEEDS_GUARDIAN`` and nothing
is stored or sent. A group someone else makes may not seat a protected
account beside such a household (``403 DM_GROUP_NOT_ALLOWED``). Adults are
unaffected.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from types import MappingProxyType, SimpleNamespace
from typing import Any

import pytest

from socialhome.app import create_app
from socialhome.app_keys import (
    call_signaling_service_key,
    child_protection_service_key,
    db_key,
    dm_history_receiver_key,
    dm_service_key,
    federation_inbound_service_key,
    typing_service_key,
)
from socialhome.config import Config
from socialhome.domain.errors import DmNeedsGuardianError
from socialhome.domain.federation import FederationEvent, FederationEventType
from socialhome.domain.federation_capabilities import OURS
from socialhome.federation.owner_bound_id import (
    GROUP_CONVERSATION_KIND,
    mint_owner_bound_id,
)
from socialhome.services.dm_service import RecipientBlockedError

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

    async def send_event(self, *, to_instance_id, event_type, payload, **_kw):
        self.sent.append((to_instance_id, event_type))

    async def peer_supports(self, _instance_id, *, min_version) -> bool:
        return True


@dataclass
class Household:
    app: Any
    db: Any
    sent: list

    @property
    def dm(self):
        return self.app[dm_service_key]

    async def messages(self) -> int:
        row = await self.db.fetchone("SELECT COUNT(*) AS n FROM conversation_messages")
        return int(row["n"])


async def _household(aiohttp_client, tmp_dir, *, relay_via: str | None) -> Household:
    app = create_app(_config(tmp_dir, "kid"))
    await aiohttp_client(app)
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
    return Household(app=app, db=db, sent=outbound.sent)


async def _protect_kiki(h: Household) -> None:
    cp = h.app[child_protection_service_key]
    await cp.enable_protection(
        minor_username="kiki", declared_age=10, actor_user_id="u-mum"
    )


@pytest.fixture
async def trust_relay(aiohttp_client, tmp_dir):
    return await _household(aiohttp_client, tmp_dir, relay_via=INTRODUCER)


@pytest.fixture
async def direct(aiohttp_client, tmp_dir):
    return await _household(aiohttp_client, tmp_dir, relay_via=None)


async def test_a_protected_account_starts_no_dm_with_a_trust_relay_household(
    trust_relay,
):
    h = trust_relay
    await _protect_kiki(h)
    with pytest.raises(DmNeedsGuardianError):
        await h.dm.create_dm(creator_username="kiki", other_user_id="u-anna")
    rows = await h.db.fetchall("SELECT id FROM conversations", ())
    assert rows == []


async def test_a_protected_account_messages_a_household_paired_directly(direct):
    h = direct
    await _protect_kiki(h)
    conv = await h.dm.create_dm(creator_username="kiki", other_user_id="u-anna")
    await h.dm.send_message(conv.id, sender_username="kiki", content="hi")
    assert [to for to, _ in h.sent] == [ORG]


async def test_an_adult_messages_a_trust_relay_household(trust_relay):
    h = trust_relay
    await _protect_kiki(h)
    conv = await h.dm.create_dm(creator_username="mum", other_user_id="u-anna")
    await h.dm.send_message(conv.id, sender_username="mum", content="hi")
    assert [to for to, _ in h.sent] == [ORG]


async def test_a_dm_from_before_protection_takes_no_new_message(trust_relay):
    """A DM started before protection was turned on stays readable, but the
    protected account sends nothing more into it."""
    h = trust_relay
    conv = await h.dm.create_dm(creator_username="kiki", other_user_id="u-anna")
    await _protect_kiki(h)
    with pytest.raises(DmNeedsGuardianError):
        await h.dm.send_message(conv.id, sender_username="kiki", content="hi")
    assert await h.messages() == 0
    assert h.sent == []


async def test_a_protected_account_starts_no_group_with_a_trust_relay_household(
    trust_relay,
):
    h = trust_relay
    await _protect_kiki(h)
    with pytest.raises(DmNeedsGuardianError):
        await h.dm.create_group_dm(
            creator_username="kiki",
            member_usernames=["dad"],
            member_user_ids=["u-anna"],
        )
    assert h.sent == []


async def test_nobody_seats_a_protected_account_beside_a_trust_relay_household(
    trust_relay,
):
    """Mum's group would carry Kiki's name and messages to a household the
    rule keeps Kiki from: refused, as a guardian block refuses a group."""
    h = trust_relay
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


async def test_protection_steps_the_account_out_of_such_a_group(trust_relay):
    """Turning protection on steps the account out of every group seating a
    household the rule keeps it from (as a guardian block does); a group
    with only its own household stays."""
    h = trust_relay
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


async def test_a_group_seat_that_escaped_takes_no_new_message(trust_relay):
    h = trust_relay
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
    trust_relay,
):
    """A group's authority can't seat a protected account of ours beside a
    household the rule keeps it from — itself included."""
    h = trust_relay
    await _protect_kiki(h)
    groups = h.dm.groups
    event = SimpleNamespace(from_instance=ORG, msg_id="m", event_type="x")
    assert await groups._seatable_here(event, "g", ["kiki", "dad"], set()) == (
        ["dad"],
        ["u-kiki"],
    )
    direct = SimpleNamespace(from_instance="peer-direct", msg_id="m", event_type="x")
    assert await groups._seatable_here(direct, "g", ["kiki"], {ORG}) == ([], ["u-kiki"])


async def test_a_household_refused_later_is_hidden_from_the_reader(trust_relay):
    """Fable round 4: a household can become refused while the account
    sits in a group with it (unpaired, then re-introduced by the trust
    relay). Whatever the group still stores from it, the protected reader
    isn't shown — the read path asks the rule itself."""
    h = trust_relay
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
    trust_relay,
):
    """Review: an edit goes out as a new message, a reaction and a group
    name carry words too — each is a send under the same rule."""
    h = trust_relay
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


async def test_no_call_or_typing_reaches_a_refused_household(trust_relay):
    h = trust_relay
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


async def test_a_refused_household_rings_no_protected_account(trust_relay):
    """One rule holds on the way in too: no call offer from a household
    the protected account may not message rings it."""
    h = trust_relay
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
    trust_relay,
):
    """A message from a household the protected account may not message
    doesn't land — a 1:1 (or one not here yet) is refused outright; a group
    leaves the protected account out and still reaches the others."""
    h = trust_relay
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


async def test_a_direct_household_still_reaches_a_protected_account(direct):
    h = direct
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
    trust_relay,
):
    """Answering Anna's mesh leg, or joining the call late, would open a
    leg to her household: refused. Answering Mum (at home) is fine."""
    h = trust_relay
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


async def test_a_protected_account_adds_nobody_of_a_refused_household(trust_relay):
    h = trust_relay
    group = await h.dm.create_group_dm(
        creator_username="kiki", member_usernames=["mum", "dad"]
    )
    await _protect_kiki(h)
    with pytest.raises(DmNeedsGuardianError):
        await h.dm.add_group_members(
            group.id, actor_username="kiki", user_ids=["u-anna"]
        )


async def test_dm_history_from_a_refused_household_does_not_land(trust_relay):
    """The history catch-up is no way round the inbound rule: a 1:1's
    messages from a refused household are refused; a group's are kept for
    the others. Keyed on the sender's own household."""
    h = trust_relay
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


async def test_a_group_message_relayed_by_a_direct_household_is_keyed_on_its_sender(
    trust_relay,
):
    """A group's authority relays other households' members: the rule asks
    the sender's own household, not the relaying one."""
    h = trust_relay
    await _protect_kiki(h)
    group = await h.dm.create_group_dm(
        creator_username="mum", member_usernames=["dad"], member_user_ids=["u-anna"]
    )
    await _seat_kiki(h, group.id)
    # A household paired by QR relays it.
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


async def test_a_refused_seat_is_declined_to_the_authority_every_time(trust_relay):
    """A roster from a refused authority seats Mum but not Kiki, and tells
    the authority Kiki isn't there — on the first roster of a new group,
    and again on the next one (a lost leave is repeated)."""
    h = trust_relay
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
