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
from types import MappingProxyType
from typing import Any

import pytest

from socialhome.app import create_app
from socialhome.app_keys import (
    child_protection_service_key,
    db_key,
    dm_service_key,
)
from socialhome.config import Config
from socialhome.domain.errors import DmNeedsGuardianError
from socialhome.domain.federation_capabilities import OURS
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


async def test_a_group_from_before_protection_takes_no_new_message(trust_relay):
    h = trust_relay
    group = await h.dm.create_group_dm(
        creator_username="mum", member_usernames=["kiki"], member_user_ids=["u-anna"]
    )
    await _protect_kiki(h)
    h.sent.clear()
    with pytest.raises(DmNeedsGuardianError):
        await h.dm.send_message(group.id, sender_username="kiki", content="hi")
    assert h.sent == []
    # The others still talk.
    await h.dm.send_message(group.id, sender_username="mum", content="hi")
    assert [to for to, _ in h.sent] == [ORG]
