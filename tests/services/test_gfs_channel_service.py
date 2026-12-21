"""Tests for the household side of opaque private-space channels (v_51).

Two (or three) households each run a real :class:`GfsChannelService`
against the REAL connection-server app (real SQLite, real aiohttp), so the
registrations, notices, passes, certs and publishes they sign are checked by
the code that checks them in production. Repositories are in-memory stubs.
"""

from __future__ import annotations

import logging
import os
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass, field, replace
from types import SimpleNamespace

import pytest
from aiohttp.test_utils import TestClient, TestServer

from socialhome.crypto import (
    derive_instance_id,
    ed25519_public_key,
    generate_identity_keypair,
)
from socialhome.domain.events import (
    PeerCapabilitiesAdvertised,
    PeerTransportChanged,
    SpaceFeaturesApplied,
    SpaceRemoteSeatLive,
)
from socialhome.domain.federation import (
    GfsConnection,
    InstanceSource,
)
from socialhome.domain.gfs_server import GfsServer
from socialhome.domain.space import JoinMode, Space, SpaceFeatures, SpaceType
from socialhome.domain.space_item_outbox import QueuedSpaceItem
from socialhome.domain.writer_cert import WriterEntitlement
from socialhome.gfs_channel import (
    channel_pk_of,
    derive_channel_epoch_offset,
    derive_channel_seed,
)
from socialhome.gfs_server_list_sig import sign_gfs_server_list
from socialhome.global_server import domain as gfs_domain
from socialhome.global_server.app_keys import (
    gfs_channel_repo_key,
    gfs_channel_ring_repo_key,
    gfs_channel_service_key,
    gfs_envelope_queue_repo_key,
    gfs_fan_out_key,
    gfs_fed_repo_key,
)
from socialhome.global_server.config import GfsConfig
from socialhome.global_server.domain import ClientInstance
from socialhome.global_server.server import create_gfs_app
from socialhome.http_client import new_client
from socialhome.infrastructure.event_bus import EventBus
from socialhome.infrastructure.key_manager import KeyManager, KeyManagerError
from socialhome.outbound_fetch import OutboundFetchRefused
from socialhome.services import gfs_channel_service as chan_mod
from socialhome.services.gfs_channel_service import GfsChannelService
from socialhome.services.gfs_server_targets import listing_target
from tests.http_fakes import FakeResponse, StreamFromVerbs

GFS_ID = "gfs-node-a"
#: The pinned key of the test connection (the owner's list names it).
_FIXTURE_KEY = "c1" * 32
SPACE_ID = "sp-private-7c1"
SPACE_NAME = "The Bakers"


class _Household:
    def __init__(self) -> None:
        self.seed = os.urandom(32)
        self.pk = ed25519_public_key(self.seed)
        self.instance_id = derive_instance_id(self.pk)


@dataclass
class _Spaces:
    spaces: dict[str, Space] = field(default_factory=dict)
    seeds: dict[str, bytes] = field(default_factory=dict)
    channels: dict[str, tuple[str, str]] = field(default_factory=dict)
    instances: dict[str, list[str]] = field(default_factory=dict)
    healed_at: dict[str, str] = field(default_factory=dict)
    #: Spaces where no person of ours holds a seat any more (removed).
    unseated: set[str] = field(default_factory=set)

    async def get(self, space_id):
        return self.spaces.get(space_id)

    async def list_local_member_user_ids(self, space_id):
        return [] if space_id in self.unseated else ["u-local"]

    async def list_members(self, space_id):
        if space_id in self.unseated:
            return []
        return [SimpleNamespace(user_id="u-local", role="member")]

    async def get_space_seed(self, space_id):
        return self.seeds.get(space_id)

    async def list_all(self):
        return list(self.spaces.values())

    async def list_member_instances(self, space_id):
        return list(self.instances.get(space_id, []))

    async def get_gfs_channel(self, space_id):
        return self.channels.get(space_id)

    async def set_gfs_channel(self, space_id, channel_id, channel_pk):
        if channel_id is None:
            self.channels.pop(space_id, None)
            return True
        self.channels[space_id] = (channel_id, channel_pk)
        return True

    async def spaces_for_gfs_channel(self, channel_id):
        return sorted(s for s, c in self.channels.items() if c[0] == channel_id)

    async def get_gfs_channel_healed_at(self, space_id):
        return self.healed_at.get(space_id)

    async def set_gfs_channel_healed_at(self, space_id, at):
        self.healed_at[space_id] = at


class _Keys:
    def __init__(self, epoch: int = 3) -> None:
        self.epoch = epoch
        self.grants: dict[tuple[str, int], str] = {}

    async def get_latest(self, space_id):
        return SimpleNamespace(epoch=self.epoch)

    async def set_gfs_channel(self, space_id, epoch, wrapped):
        if epoch > self.epoch:
            return False
        self.grants[(space_id, epoch)] = wrapped
        return True

    async def get_gfs_channel(self, space_id, epoch):
        return self.grants.get((space_id, epoch))

    async def latest_gfs_channel_before(self, space_id, epoch):
        older = [e for (sid, e) in self.grants if sid == space_id and e < epoch]
        if not older:
            return None
        return max(older), self.grants[(space_id, max(older))]


class _Crypto:
    def __init__(self, keys: _Keys) -> None:
        self.keys = keys

    async def get_current_epoch(self, space_id):
        return self.keys.epoch


class _Remote:
    def __init__(self) -> None:
        self.seats: set[tuple[str, str]] = set()

    async def list_for_instance(self, space_id, instance_id, *, include_tombstoned):
        return [object()] if (space_id, instance_id) in self.seats else []


class _FedRepo:
    def __init__(self) -> None:
        self.rows: dict[str, object] = {}

    async def get_instance(self, instance_id):
        return self.rows.get(instance_id)


class _Certs:
    def __init__(self) -> None:
        self.pks: dict[str, bytes] = {}
        self.scopes: dict[str, str | None] = {}
        #: What a cert may carry, where it differs from the entitlement (a
        #: follower household below v_96 is issued nothing).
        self.issuable: dict[str, str | None] = {}

    async def verified_instance_pk(self, instance_id, *, claimed=None):
        return self.pks.get(instance_id)

    async def entitlement_for_instance(self, space, instance_id):
        return WriterEntitlement(self.scopes.get(instance_id, "write"))

    async def issuable_entitlement(self, space, instance_id):
        if instance_id in self.issuable:
            return WriterEntitlement(self.issuable[instance_id])
        return await self.entitlement_for_instance(space, instance_id)


class _Federation:
    def __init__(self) -> None:
        self.versions: dict[str, int] = {}
        #: Mesh-only members' recorded mesh claims (no ``remote_instances``
        #: row, so ``peer_supports`` knows nothing about them).
        self.mesh: dict[str, int] = {}

    async def peer_supports(self, instance_id, *, min_version):
        return self.versions.get(instance_id, 90) >= min_version

    async def space_member_supports(self, instance_id, *, min_version):
        if instance_id in self.mesh:
            return self.mesh[instance_id] >= min_version
        return await self.peer_supports(instance_id, min_version=min_version)


class _Gfs:
    def __init__(self, session, *, capable: bool = True) -> None:
        self.session = session
        self.capable = capable
        #: Connection id → ids it was pinned under before a rebind.
        self.previous: dict[str, set[str]] = {}

    async def private_channels_supported(self, conn):
        return self.capable and conn.id not in getattr(self, "incapable", set())

    async def subscriber_seats_supported(self, conn):
        # v_96 — the second capability a GLOBAL space's channel needs.
        return getattr(self, "seats", True)

    async def channel_ring_supported(self, conn):
        # v_97 — the server keeps a ring per channel (real GFS: it does).
        return getattr(self, "ring", True)

    def known_instance_ids(self, conn):
        return frozenset({conn.gfs_instance_id, *self.previous.get(conn.id, ())})

    def addressee_key_for(self, conn):
        return None

    def forget_addressee_key(self, conn):
        self.forgotten = [*getattr(self, "forgotten", []), conn.id]

    async def refresh_if_stale(self, conn):
        return conn

    def client(self):
        return self.session

    def publish_client(self):
        return self.session

    async def server_targets(self, space_id):
        # No owner list known (an owner before v_57) unless a test sets one.
        return getattr(self, "targets", None)

    @asynccontextmanager
    async def anon_session(self, conn):
        if conn.registered:
            yield self.session
            return
        # A listing target: record what it is sent (its own session).
        yield _Recording(self.session, getattr(self, "sent", None))

    def capability_unknown(self, conn):
        return conn.id in getattr(self, "unknown", set())


class _Recording:
    """A session proxy that records each POST body (a listing target's)."""

    def __init__(self, session, sink: list | None) -> None:
        self._session = session
        self._sink = sink

    def post(self, url, *, json, **kw):
        if self._sink is not None:
            self._sink.append((url, json))
        return self._session.post(url, json=json, **kw)

    def stream(self, method, url, *, json=None, **kw):
        if self._sink is not None and method == "POST":
            self._sink.append((url, json))
        return self._session.stream(method, url, json=json, **kw)


class _Conns:
    def __init__(self, conn: GfsConnection) -> None:
        self.conn = conn
        #: Pending channel withdrawals (migration 0095).
        self.withdrawals: list[tuple[str, str, str]] = []
        #: Their wrapped signing seeds (migration 0147), by row.
        self.seeds: dict[tuple[str, str, str], bytes] = {}

    async def list_active(self):
        return [self.conn] if self.conn.status == "active" else []

    async def list_all(self):
        return [self.conn]

    async def get(self, gfs_id):
        return self.conn if gfs_id == self.conn.id else None

    async def list_channel_withdrawals(self, *, space_id=None, gfs_id=None):
        return [
            w
            for w in self.withdrawals
            if (space_id is None or w[0] == space_id)
            and (gfs_id is None or w[1] == gfs_id)
        ]

    async def delete_channel_withdrawal(self, space_id, gfs_id, channel_id):
        self.withdrawals.remove((space_id, gfs_id, channel_id))
        self.seeds.pop((space_id, gfs_id, channel_id), None)

    async def add_channel_withdrawals(
        self, space_id, channel_id, gfs_ids, *, channel_seed=None
    ):
        for gfs_id in gfs_ids:
            row = (space_id, gfs_id, channel_id)
            if row not in self.withdrawals:
                self.withdrawals.append(row)
            if channel_seed is not None:
                self.seeds[row] = channel_seed

    async def get_channel_withdrawal_seed(self, space_id, gfs_id, channel_id):
        if getattr(self, "unreadable", False):
            raise KeyManagerError("KEK decrypt failed")
        return self.seeds.get((space_id, gfs_id, channel_id))


class _Inbound:
    def __init__(self) -> None:
        self.items: list[tuple[str, int, str]] = []

    async def handle_channel_item(self, space_id, *, epoch, payload):
        self.items.append((space_id, epoch, payload))


class _SpaceService:
    def __init__(self) -> None:
        self.snapshots: list[tuple[str, str]] = []

    async def send_roster_snapshot(
        self, space_id, *, to_instance_id, credentials_only=False
    ):
        # Grants go credentials-only: never the whole roster again (v_96).
        assert credentials_only
        self.snapshots.append((space_id, to_instance_id))
        return True


def _space(owner: str, *, strict: bool = False, kind=SpaceType.PRIVATE) -> Space:
    return Space(
        id=SPACE_ID,
        name=SPACE_NAME,
        owner_instance_id=owner,
        owner_username="o",
        identity_public_key="",
        config_sequence=0,
        join_mode=JoinMode.INVITE_ONLY,
        space_type=kind,
        features=SpaceFeatures(private_gfs=True),
    )


class _Node:
    """One household: its stubs and its real channel service."""

    def __init__(self, h: _Household, session, conn: GfsConnection) -> None:
        self.h = h
        self.spaces = _Spaces()
        self.keys = _Keys()
        self.remote = _Remote()
        self.fed_repo = _FedRepo()
        self.certs = _Certs()
        self.federation = _Federation()
        self.gfs = _Gfs(session)
        self.inbound = _Inbound()
        self.space_service = _SpaceService()
        self.svc = GfsChannelService(
            gfs=self.gfs,  # type: ignore[arg-type]
            conn_repo=_Conns(conn),  # type: ignore[arg-type]
            space_repo=self.spaces,  # type: ignore[arg-type]
            space_key_repo=self.keys,  # type: ignore[arg-type]
            remote_member_repo=self.remote,  # type: ignore[arg-type]
            federation_repo=self.fed_repo,  # type: ignore[arg-type]
            space_crypto=_Crypto(self.keys),  # type: ignore[arg-type]
            writer_certs=self.certs,  # type: ignore[arg-type]
            own_instance_id=h.instance_id,
            own_identity_seed=h.seed,
            key_manager=KeyManager(os.urandom(32)),
        )
        self.svc.attach_federation(self.federation)  # type: ignore[arg-type]
        self.svc.attach_inbound(self.inbound)  # type: ignore[arg-type]
        self.svc.attach_space_service(self.space_service)
        self.svc_conn_id = conn.id


@pytest.fixture
async def env(tmp_dir, request):
    # ``indirect`` params override GFS config fields (instance_id + aliases).
    overrides = getattr(request, "param", None) or {}
    cfg = GfsConfig(
        host="127.0.0.1",
        port=0,
        base_url="http://gfs.test",
        data_dir=str(tmp_dir),
        instance_id=overrides.get("instance_id", GFS_ID),
        instance_id_aliases=overrides.get("instance_id_aliases", ()),
        cluster_enabled=False,
        cluster_node_id=GFS_ID,
        cluster_peers=(),
    )
    app = create_gfs_app(cfg)
    async with TestClient(TestServer(app)) as tc, new_client() as session:
        conn = GfsConnection(
            id="conn-1",
            gfs_instance_id=GFS_ID,
            display_name="GFS",
            public_key=_FIXTURE_KEY,
            inbox_url=str(tc.make_url("")).rstrip("/"),
            status="active",
            paired_at="2026-10-04T00:00:00+00:00",
        )
        owner_h, member_h, other_h = _Household(), _Household(), _Household()
        fed = app[gfs_fed_repo_key]
        for h in (owner_h, member_h, other_h):
            await fed.upsert_instance(
                ClientInstance(
                    instance_id=h.instance_id,
                    display_name="H",
                    public_key=h.pk.hex(),
                    status="active",
                )
            )
            await fed.mark_relay_seen(h.instance_id, at=2**31)
        space_seed = os.urandom(32)
        space = replace(
            _space(owner_h.instance_id),
            identity_public_key=ed25519_public_key(space_seed).hex(),
            # The owner chose this connection as the channel's server (a
            # missing list means "none", never "every server").
            gfs_servers=sign_gfs_server_list(
                space_id=SPACE_ID,
                servers=(
                    GfsServer(
                        gfs_instance_id=GFS_ID,
                        inbox_url=conn.inbox_url,
                        public_key=_FIXTURE_KEY,
                        gfs_key_suite="ed25519",
                        display_name="GFS",
                    ),
                ),
                issued_at=1,
                owner_seed=os.urandom(32),
            ),
        )
        owner = _Node(owner_h, session, conn)
        member = _Node(member_h, session, conn)
        other = _Node(other_h, session, conn)
        owner.spaces.spaces[SPACE_ID] = space
        owner.spaces.seeds[SPACE_ID] = space_seed
        owner.spaces.instances[SPACE_ID] = [member_h.instance_id, other_h.instance_id]
        # The member is link-joined (a space_session seat); the other one is
        # a paired member household.
        owner.fed_repo.rows[member_h.instance_id] = SimpleNamespace(
            source=InstanceSource.SPACE_SESSION
        )
        owner.fed_repo.rows[other_h.instance_id] = SimpleNamespace(
            source=InstanceSource.MANUAL
        )
        for h in (member_h, other_h):
            owner.remote.seats.add((SPACE_ID, h.instance_id))
            owner.certs.pks[h.instance_id] = h.pk
        for node in (member, other):
            node.spaces.spaces[SPACE_ID] = space
        yield SimpleNamespace(
            app=app,
            owner=owner,
            member=member,
            other=other,
            space=space,
            space_seed=space_seed,
        )


async def _queued(env, node: _Node) -> list:
    await env.app[gfs_fan_out_key].wait_idle()
    return await env.app[gfs_envelope_queue_repo_key].list_for(
        node.h.instance_id, now=0
    )


def _wire(env, channel_id: str, epoch: int = 3) -> int:
    return epoch + derive_channel_epoch_offset(env.space_seed, SPACE_ID, channel_id)


async def _channel_ready(env) -> str:
    assert await env.owner.svc.reconcile(SPACE_ID) == "created"
    assert await env.owner.svc.announce_epoch(SPACE_ID) == 1
    return env.owner.spaces.channels[SPACE_ID][0]


async def _hand_grants(env, *nodes: _Node) -> None:
    for node in nodes:
        grant = await env.owner.svc.grant_for_peer(SPACE_ID, node.h.instance_id)
        assert grant is not None
        assert await node.svc.accept_grant(SPACE_ID, grant)
        await node.svc.wait_idle()


# ── Which spaces get a channel ───────────────────────────────────────────


async def test_owner_creates_a_channel_the_gfs_cannot_link_to_the_space(env):
    channel_id = await _channel_ready(env)
    repo = env.app[gfs_channel_repo_key]
    row = await repo.get(channel_id)
    # The server holds the CHANNEL epoch (content epoch + secret offset),
    # never the space's content epoch.
    assert row is not None and row.epoch == _wire(env, channel_id) != 3
    expected = derive_channel_seed(env.space_seed, SPACE_ID, channel_id)
    assert row.channel_pk == channel_pk_of(expected)
    # Nothing the server holds names the space, its name or its key.
    blob = str(row)
    for leak in (SPACE_ID, SPACE_NAME, env.space.identity_public_key):
        assert leak not in blob
    assert SPACE_ID not in channel_id


@pytest.mark.parametrize(
    "case", ["public", "option_off", "no_remote_member", "not_owner", "no_gfs"]
)
async def test_no_channel_unless_eligible(env, case):
    owner = env.owner
    if case == "public":
        owner.spaces.spaces[SPACE_ID] = replace(env.space, space_type=SpaceType.PUBLIC)
    elif case == "option_off":
        # The owner never turned the connection server on for this private
        # space — a link-joined member alone no longer creates a channel.
        owner.spaces.spaces[SPACE_ID] = replace(env.space, features=SpaceFeatures())
    elif case == "no_remote_member":
        owner.remote.seats.clear()
    elif case == "not_owner":
        owner.spaces.spaces[SPACE_ID] = replace(env.space, owner_instance_id="other")
    else:
        owner.gfs.capable = False
    assert await owner.svc.reconcile(SPACE_ID) == "none"
    assert SPACE_ID not in owner.spaces.channels


async def test_a_seat_going_live_creates_and_distributes_the_channel(env):
    # The seat-live event fires before the joiner's space_instances row.
    env.owner.spaces.instances[SPACE_ID] = [env.other.h.instance_id]
    env.owner.space_service.snapshots.clear()
    bus = EventBus()
    env.owner.svc.wire(bus)
    await bus.publish(
        SpaceRemoteSeatLive(
            space_id=SPACE_ID, instance_id=env.member.h.instance_id, user_id="u"
        )
    )
    await env.owner.svc.wait_idle()
    assert SPACE_ID in env.owner.spaces.channels
    snaps = set(env.owner.space_service.snapshots)
    assert snaps == {
        (SPACE_ID, env.other.h.instance_id),
        (SPACE_ID, env.member.h.instance_id),  # the joiner, not yet listed
    }


async def test_a_seated_member_gets_its_grant_again(env):
    """The demo's ``gfs-private-channel`` (#1336 regression): the snapshot
    that carried a joiner's grant when its seat went live beat the joiner's
    own seat and its mailbox gate refused it. Once the household says it is
    seated (its card), the owner sends its grant again — only where there is
    one to send."""
    env.owner.space_service.snapshots.clear()
    # No channel yet: nothing to re-send.
    assert (
        await env.owner.svc.on_member_seated(SPACE_ID, env.member.h.instance_id)
        is False
    )
    assert env.owner.space_service.snapshots == []
    await _channel_ready(env)
    env.owner.space_service.snapshots.clear()
    assert (
        await env.owner.svc.on_member_seated(SPACE_ID, env.member.h.instance_id) is True
    )
    assert env.owner.space_service.snapshots == [(SPACE_ID, env.member.h.instance_id)]
    # Never to ourselves, nor to a household with no live seat.
    env.owner.space_service.snapshots.clear()
    assert (
        await env.owner.svc.on_member_seated(SPACE_ID, env.owner.h.instance_id) is False
    )
    env.owner.remote.seats.discard((SPACE_ID, env.member.h.instance_id))
    assert (
        await env.owner.svc.on_member_seated(SPACE_ID, env.member.h.instance_id)
        is False
    )
    assert env.owner.space_service.snapshots == []


async def test_a_member_never_re_sends_a_grant(env):
    """Only the owner hands out grants: on a member the hook does nothing."""
    await _channel_ready(env)
    assert (
        await env.member.svc.on_member_seated(SPACE_ID, env.other.h.instance_id)
        is False
    )


async def test_paired_members_alone_get_a_channel_when_the_option_is_on(env):
    """With ``private_gfs`` ON the channel is for every member household,
    not only link-joined ones: a space whose only remote member is paired
    gets one too."""
    env.owner.remote.seats.discard((SPACE_ID, env.member.h.instance_id))
    assert await env.owner.svc.reconcile(SPACE_ID) == "created"


async def test_the_channel_is_kept_then_retired_with_the_last_remote_member(env):
    channel_id = await _channel_ready(env)
    assert await env.owner.svc.reconcile(SPACE_ID) == "kept"
    assert env.owner.spaces.channels[SPACE_ID][0] == channel_id
    # The link-joined member leaves: the paired one keeps the channel.
    env.owner.remote.seats.discard((SPACE_ID, env.member.h.instance_id))
    assert await env.owner.svc.reconcile(SPACE_ID) == "kept"
    # The last remote member leaves too.
    env.owner.remote.seats.discard((SPACE_ID, env.other.h.instance_id))
    assert await env.owner.svc.reconcile(SPACE_ID) == "retired"
    assert SPACE_ID not in env.owner.spaces.channels
    assert await env.app[gfs_channel_repo_key].get(channel_id) is None


async def test_a_new_seed_starts_a_fresh_channel(env):
    first = await _channel_ready(env)
    new_seed = os.urandom(32)
    env.owner.spaces.seeds[SPACE_ID] = new_seed
    env.owner.spaces.spaces[SPACE_ID] = replace(
        env.space, identity_public_key=ed25519_public_key(new_seed).hex()
    )
    assert await env.owner.svc.reconcile(SPACE_ID) == "created"
    assert env.owner.spaces.channels[SPACE_ID][0] != first


async def test_turning_the_option_off_retires_the_channel(env):
    channel_id = await _channel_ready(env)
    env.owner.spaces.spaces[SPACE_ID] = replace(env.space, features=SpaceFeatures())
    assert await env.owner.svc.reconcile(SPACE_ID) == "retired"
    assert await env.app[gfs_channel_repo_key].get(channel_id) is None
    # And it is not re-created on the next GFS (re)connect.
    assert await env.owner.svc.heal("conn-1") == 0
    assert SPACE_ID not in env.owner.spaces.channels


async def test_enable_creates_announces_and_distributes(env):
    env.owner.space_service.snapshots.clear()
    assert await env.owner.svc.enable(SPACE_ID) == "created"
    channel_id = env.owner.spaces.channels[SPACE_ID][0]
    row = await env.app[gfs_channel_repo_key].get(channel_id)
    assert row is not None and row.epoch == _wire(env, channel_id)
    assert set(env.owner.space_service.snapshots) == {
        (SPACE_ID, env.member.h.instance_id),
        (SPACE_ID, env.other.h.instance_id),
    }
    # Off: nothing at all.
    env.owner.spaces.spaces[SPACE_ID] = replace(env.space, features=SpaceFeatures())
    assert await env.owner.svc.enable(SPACE_ID) == "retired"


async def test_rotation_hook_announces_and_reconciles(env):
    channel_id = await _channel_ready(env)
    env.owner.remote.seats.clear()
    await env.owner.svc.on_rotation(SPACE_ID)
    assert await env.app[gfs_channel_repo_key].get(channel_id) is None


# ── Grants ───────────────────────────────────────────────────────────────


async def test_no_grant_for_a_v50_peer_or_without_a_seat(env):
    await _channel_ready(env)
    env.owner.federation.versions[env.member.h.instance_id] = 50
    assert (
        await env.owner.svc.grant_for_peer(SPACE_ID, env.member.h.instance_id) is None
    )
    env.owner.federation.versions.pop(env.member.h.instance_id)
    env.owner.remote.seats.discard((SPACE_ID, env.member.h.instance_id))
    assert (
        await env.owner.svc.grant_for_peer(SPACE_ID, env.member.h.instance_id) is None
    )
    # Never to ourselves.
    assert await env.owner.svc.grant_for_peer(SPACE_ID, env.owner.h.instance_id) is None


async def test_a_mesh_only_member_at_v51_gets_its_grant(env):
    """A member household the owner reaches only over the mesh (no
    ``remote_instances`` row): judged by its mesh claim, it gets the full
    grant every member household gets with the option on (a pass and a
    cert), under the identity key it claimed."""
    await _channel_ready(env)
    other = env.other.h.instance_id
    env.owner.fed_repo.rows.pop(other)
    env.owner.federation.versions[other] = 0  # no row → peer_supports says no
    env.owner.federation.mesh[other] = 51
    grant = await env.owner.svc.grant_for_peer(SPACE_ID, other)
    assert grant is not None
    # A v_51 claim: a pass, but no channel writer key (that needs v_90).
    assert "channel_pass" in grant and "writer_key" not in grant
    assert "channel_cert" not in grant
    assert await env.other.svc.accept_grant(SPACE_ID, grant)


async def test_a_mesh_only_member_of_unknown_or_old_version_gets_no_grant(env):
    await _channel_ready(env)
    other = env.other.h.instance_id
    env.owner.fed_repo.rows.pop(other)
    env.owner.federation.versions[other] = 0
    assert await env.owner.svc.grant_for_peer(SPACE_ID, other) is None
    env.owner.federation.mesh[other] = 50
    assert await env.owner.svc.grant_for_peer(SPACE_ID, other) is None


async def test_a_reader_gets_a_pass_but_no_writer_key(env):
    await _channel_ready(env)
    env.owner.certs.scopes[env.member.h.instance_id] = None
    grant = await env.owner.svc.grant_for_peer(SPACE_ID, env.member.h.instance_id)
    assert grant is not None
    assert "channel_pass" in grant and "channel_cert" not in grant
    assert "writer_key" not in grant


async def test_a_follower_issued_no_cert_gets_no_channel_writer_key(env):
    """M2 (v_96): the channel writer key follows the cert's issuance rules —
    a follower household below v_96 is entitled to comment but issued no
    cert, so it reads (a pass) but gets no writer key."""
    await _channel_ready(env)
    env.owner.certs.scopes[env.member.h.instance_id] = "comment"
    env.owner.certs.issuable[env.member.h.instance_id] = None
    grant = await env.owner.svc.grant_for_peer(SPACE_ID, env.member.h.instance_id)
    assert grant is not None
    assert "channel_pass" in grant and "writer_key" not in grant


@pytest.mark.security
async def test_a_member_refuses_a_grant_not_bound_by_the_space_key(env):
    await _channel_ready(env)
    grant = await env.owner.svc.grant_for_peer(SPACE_ID, env.member.h.instance_id)
    assert grant is not None
    forged = {**grant, "gfs_ids": ["evil-gfs"]}
    assert not await env.member.svc.accept_grant(SPACE_ID, forged)
    # Someone else's grant.
    assert not await env.other.svc.accept_grant(SPACE_ID, grant)
    assert SPACE_ID not in env.other.spaces.channels


# ── Subscribe + publish ──────────────────────────────────────────────────


async def test_every_member_household_takes_a_seat_with_the_option_on(env):
    """The owner's opt-in: link-joined AND paired members get a pass and a
    seat, so every member household receives the others' items while the
    host is offline (the server learns those households, never the space).
    A paired reader gets a pass-only grant; the owner never a grant."""
    channel_id = await _channel_ready(env)
    await _hand_grants(env, env.member, env.other)
    repo = env.app[gfs_channel_repo_key]
    assert await repo.has_subscription(channel_id, env.member.h.instance_id)
    assert await repo.has_subscription(channel_id, env.other.h.instance_id)
    assert not await repo.has_subscription(channel_id, env.owner.h.instance_id)
    paired = await env.owner.svc.grant_for_peer(SPACE_ID, env.other.h.instance_id)
    assert "channel_pass" in paired and "writer_key" in paired
    assert "channel_cert" not in paired
    linked = await env.owner.svc.grant_for_peer(SPACE_ID, env.member.h.instance_id)
    assert "channel_pass" in linked
    env.owner.certs.scopes[env.other.h.instance_id] = None
    reader = await env.owner.svc.grant_for_peer(SPACE_ID, env.other.h.instance_id)
    assert "channel_pass" in reader and "writer_key" not in reader


async def test_a_paired_member_publishes_and_the_link_joined_one_receives(env):
    channel_id = await _channel_ready(env)
    await _hand_grants(env, env.member, env.other)
    # The owner holds no grant and takes no seat, but publishes into its own
    # channel (v_96, Q4) with a publish-only grant derived from its seed.
    assert [t.id for t in await env.owner.svc.plan(SPACE_ID)] == ["conn-1"]
    assert await env.owner.svc.current_grant(SPACE_ID) is None
    targets = await env.other.svc.plan(SPACE_ID)
    assert [t.id for t in targets] == ["conn-1"]
    accepted = await env.other.svc.publish_sealed(SPACE_ID, 3, "Y2lwaGVy", targets)
    assert len(accepted) == 1
    queued = await _queued(env, env.member)
    assert len(queued) == 1
    frame = queued[0].sealed
    # v_97 — the GFS adds the item's place in the channel's ring.
    assert {k: v for k, v in frame.items() if k not in ("seq", "ring_id")} == {
        "channel_id": channel_id,
        "event_type": "space_item",
        "epoch": _wire(env, channel_id),
        "payload": "Y2lwaGVy",
    }
    # No publisher is known, so its own seat gets the echo too (the
    # household drops it: the origin is inside the ciphertext).
    assert [q.sealed for q in await _queued(env, env.other)] == [frame]
    # The receiving household routes it to its space locally.
    await env.member.svc.handle_frame({"type": "relay", **frame})
    assert env.member.inbound.items == [(SPACE_ID, 3, "Y2lwaGVy")]
    # v_97 — the owner, which holds no grant, reads its own channel too
    # (with the grant it derives from its seed).
    await env.owner.svc.handle_frame({"type": "relay", **frame})
    assert env.owner.inbound.items == [(SPACE_ID, 3, "Y2lwaGVy")]
    # And the other way round: the paired member holds a seat now, so the
    # link-joined member's item reaches it live while the host is away.
    targets = await env.member.svc.plan(SPACE_ID)
    assert await env.member.svc.publish_sealed(SPACE_ID, 3, "b3RoZXI", targets)
    back = await _queued(env, env.other)
    # Its own earlier echo, then the link-joined member's item.
    assert [q.sealed["payload"] for q in back] == ["Y2lwaGVy", "b3RoZXI"]


async def test_member_publish_is_anonymous(env):
    strict = replace(env.space, features=SpaceFeatures(private_gfs=True))
    for node in (env.owner, env.member, env.other):
        node.spaces.spaces[SPACE_ID] = strict
    channel_id = await _channel_ready(env)
    await _hand_grants(env, env.member, env.other)
    row = await env.app[gfs_channel_repo_key].get(channel_id)
    assert row.writer_pk_for(_wire(env, channel_id)) is not None
    grant = await env.owner.svc.grant_for_peer(SPACE_ID, env.other.h.instance_id)
    # The writer key, never an identified channel cert.
    assert "writer_key" in grant and "channel_cert" not in grant
    targets = await env.other.svc.plan(SPACE_ID)
    accepted = await env.other.svc.publish_sealed(SPACE_ID, 3, "YW5vbg", targets)
    assert len(accepted) == 1
    assert len(await _queued(env, env.member)) == 1


@pytest.mark.security
async def test_a_member_without_a_writer_key_sends_nothing(env):
    """A member below v_90 is handed no channel writer key: nothing goes to
    any server — never an identified request — the host path carries it."""
    env.owner.federation.versions[env.member.h.instance_id] = 89
    channel_id = await _channel_ready(env)
    await _hand_grants(env, env.member)
    assert (await env.member.svc.current_grant(SPACE_ID)).writer_key is None
    assert await env.member.svc.plan(SPACE_ID) == []
    conn = (await env.member.svc._capable())[0]
    assert await env.member.svc.publish_sealed(SPACE_ID, 3, "eA", [conn]) == []
    assert await _queued(env, env.other) == []
    assert channel_id


@pytest.mark.security
async def test_another_spaces_owner_cannot_block_our_channel_by_its_id(env):
    """Cross-space claim: the owner of another space we belong to binds a
    grant for ITS space to OUR space's channel id. Our real grant still
    lands, and a frame on that id reaches our space (the content key and the
    signed space id decide)."""
    channel_id = await _channel_ready(env)
    env.member.spaces.channels["sp-other"] = (channel_id, "attacker-pk")
    grant = await env.owner.svc.grant_for_peer(SPACE_ID, env.member.h.instance_id)
    assert await env.member.svc.accept_grant(SPACE_ID, grant)
    assert env.member.spaces.channels[SPACE_ID][0] == channel_id
    await env.member.svc.wait_idle()
    frame = {
        "type": "relay",
        "channel_id": channel_id,
        "event_type": "space_item",
        "epoch": _wire(env, channel_id),
        "payload": "eA",
    }
    await env.member.svc.handle_frame(frame)
    # Only the candidate whose current grant names the channel is tried.
    assert env.member.inbound.items == [(SPACE_ID, 3, "eA")]


async def test_unknown_channel_frames_are_dropped(env):
    await env.member.svc.handle_frame(
        {
            "type": "relay",
            "channel_id": "a" * 32,
            "event_type": "space_item",
            "epoch": 3,
            "payload": "eA",
        }
    )
    await env.member.svc.handle_frame({"channel_id": "nope"})
    assert env.member.inbound.items == []


async def test_heal_reannounces_and_resubscribes(env):
    channel_id = await _channel_ready(env)
    await _hand_grants(env, env.member)
    repo = env.app[gfs_channel_repo_key]
    await env.member.svc._unsubscribe_all(channel_id, (GFS_ID,))
    assert not await repo.has_subscription(channel_id, env.member.h.instance_id)
    assert await env.member.svc.heal("conn-1") == 1
    assert await repo.has_subscription(channel_id, env.member.h.instance_id)
    assert await env.owner.svc.heal("conn-1") == 1


async def test_the_owner_takes_its_own_seat(env):
    """v_97 (owner sign-off 3): the owner reads its GFS space's channel like
    every member — a seat with a pass it issues from its seed."""
    channel_id = await _channel_ready(env)
    repo = env.app[gfs_channel_repo_key]
    owner_id = env.owner.h.instance_id
    assert await env.owner.svc.subscribe(SPACE_ID) == 1
    assert await repo.has_subscription(channel_id, owner_id)
    await env.owner.svc._unsubscribe_all(channel_id, (GFS_ID,))
    assert await env.owner.svc.heal("conn-1") == 1
    assert await repo.has_subscription(channel_id, owner_id)


async def test_a_seat_tells_the_ring_client_where_it_starts(env):
    """gfs-private-channel: the subscribe answer's ring head goes to the
    ring client, so the new seat's cursor starts at the moment it was
    taken — nothing posted after it is skipped."""
    channel_id = await _channel_ready(env)
    told: list[tuple[str, str, dict]] = []

    async def _seated(gfs_id, ch, answer):
        told.append((gfs_id, ch, answer))

    env.owner.svc.attach_seat_listener(_seated)
    assert await env.owner.svc.subscribe(SPACE_ID) == 1
    [(gfs_id, ch, answer)] = told
    assert (gfs_id, ch) == ("conn-1", channel_id)
    assert answer["head_seq"] == 0 and isinstance(answer["ring_id"], str)


@pytest.mark.security
@pytest.mark.parametrize("why", ["dissolved", "channel_off"])
async def test_the_owner_derives_no_seat_grant_once_its_channel_is_off(env, why):
    """Fable M3: the owner's seat grant comes from its seed — only while the
    space may use a channel and is not dissolved, so the v_83 responder
    answers no GFS ask for a space that is gone or off the GFS."""
    await _channel_ready(env)
    assert await env.owner.svc.seat_grant(SPACE_ID) is not None
    env.owner.spaces.spaces[SPACE_ID] = (
        replace(env.space, dissolved=True)
        if why == "dissolved"
        else replace(env.space, space_type=SpaceType.PUBLIC)
    )
    assert await env.owner.svc.seat_grant(SPACE_ID) is None


async def test_the_owner_is_seated_when_its_channel_opens(env):
    """No rotation needed: the owner's host reads its GFS space from the
    channel as soon as the channel is created, announced and handed out."""
    channel_id = await _channel_ready(env)
    await env.owner.svc.distribute(SPACE_ID)
    assert await env.app[gfs_channel_repo_key].has_subscription(
        channel_id, env.owner.h.instance_id
    )


async def test_ring_connections_name_the_channel_and_its_ring_servers(env):
    channel_id = await _channel_ready(env)
    await _hand_grants(env, env.member)
    found = await env.member.svc.ring_connections(SPACE_ID)
    assert found is not None and found[0] == channel_id
    assert [c.id for c in found[1]] == ["conn-1"]
    assert await env.member.svc.ring_connections("no-such-space") is None


# ── Rebind: the server moved to a new public id ─────────────────────────

#: The server's new shared id; every connection pinned the old ``GFS_ID``,
#: which the server keeps as an alias while households migrate.
_MOVED = {"instance_id": "gfs-new", "instance_id_aliases": (GFS_ID,)}


def _rebind(node: _Node, new_id: str = "gfs-new") -> None:
    """What the GFS connection service does for *node* on a rebind."""
    conns = node.svc._conn_repo
    node.gfs.previous.setdefault(conns.conn.id, set()).add(conns.conn.gfs_instance_id)
    conns.conn = replace(conns.conn, gfs_instance_id=new_id)


@pytest.mark.parametrize("env", [_MOVED], indirect=True)
async def test_a_grant_naming_the_old_id_still_matches_after_a_rebind(env):
    await _channel_ready(env)
    await _hand_grants(env, env.member, env.other)
    _rebind(env.other)
    targets = await env.other.svc.plan(SPACE_ID)
    assert [t.gfs_instance_id for t in targets] == ["gfs-new"]
    accepted = await env.other.svc.publish_sealed(SPACE_ID, 3, "Y2lwaGVy", targets)
    assert len(accepted) == 1
    assert len(await _queued(env, env.member)) == 1
    # Without the remembered old id (e.g. after a restart) the old grant no
    # longer names this server.
    env.other.gfs.previous.clear()
    assert await env.other.svc.plan(SPACE_ID) == []


@pytest.mark.parametrize("env", [_MOVED], indirect=True)
async def test_the_owner_reissues_grants_naming_the_new_id_after_a_rebind(env):
    await _channel_ready(env)
    env.owner.space_service.snapshots.clear()
    _rebind(env.owner)
    await env.owner.svc.on_gfs_rebound("conn-1")
    await env.owner.svc.wait_idle()
    assert set(env.owner.space_service.snapshots) == {
        (SPACE_ID, env.member.h.instance_id),
        (SPACE_ID, env.other.h.instance_id),
    }
    grant = await env.owner.svc.grant_for_peer(SPACE_ID, env.other.h.instance_id)
    assert grant is not None and "gfs-new" in grant["gfs_ids"]


async def test_a_rebind_of_an_unknown_connection_does_nothing(env):
    env.owner.space_service.snapshots.clear()
    await env.owner.svc.on_gfs_rebound("nope")
    await env.owner.svc.wait_idle()
    assert env.owner.space_service.snapshots == []


async def test_a_switch_to_a_new_channel_drops_the_old_seat(env):
    first = await _channel_ready(env)
    await _hand_grants(env, env.member)
    new_seed = os.urandom(32)
    space = replace(env.space, identity_public_key=ed25519_public_key(new_seed).hex())
    env.owner.spaces.seeds[SPACE_ID] = new_seed
    env.owner.spaces.spaces[SPACE_ID] = space
    env.member.spaces.spaces[SPACE_ID] = space
    assert await env.owner.svc.reconcile(SPACE_ID) == "created"
    await env.owner.svc.announce_epoch(SPACE_ID)
    await _hand_grants(env, env.member)
    second = env.member.spaces.channels[SPACE_ID][0]
    assert second != first
    repo = env.app[gfs_channel_repo_key]
    assert await repo.has_subscription(second, env.member.h.instance_id)
    assert not await repo.has_subscription(first, env.member.h.instance_id)


async def test_a_seat_on_an_existing_channel_sends_no_snapshot(env):
    """The joiner's redeem ACK carries its grant; a snapshot right behind
    it would only race the ACK (and land for a space it can't seat yet)."""
    await _channel_ready(env)
    bus = EventBus()
    env.owner.svc.wire(bus)
    await bus.publish(
        SpaceRemoteSeatLive(
            space_id=SPACE_ID, instance_id=env.other.h.instance_id, user_id="u2"
        )
    )
    await env.owner.svc.wait_idle()
    assert env.owner.space_service.snapshots == []


async def test_a_grant_without_a_key_row_does_not_switch_channels(env):
    first = await _channel_ready(env)
    await _hand_grants(env, env.member)
    grant = await env.owner.svc.grant_for_peer(
        SPACE_ID, env.member.h.instance_id, epoch=9
    )
    # A grant for an epoch we hold no key for yet: refused, channel kept.
    fake = {**grant, "channel_id": "f" * 32}
    assert not await env.member.svc.accept_grant(SPACE_ID, fake)
    assert not await env.member.svc.accept_grant(SPACE_ID, grant)
    assert env.member.spaces.channels[SPACE_ID][0] == first


@pytest.mark.security
async def test_the_owner_never_gets_or_takes_a_grant(env):
    """A delegated admin's rekey fans out to the owner too: it must carry no
    grant for it, and the owner refuses one — a seat would name it."""
    await _channel_ready(env)
    # Issued by a seed holder for the owner household: refused at issue.
    assert await env.owner.svc.grant_for_peer(SPACE_ID, env.owner.h.instance_id) is None
    # And should one arrive anyway (forged into a rekey by a delegated
    # admin), the owner refuses to hold it.
    grant = await env.owner.svc.grant_for_peer(SPACE_ID, env.member.h.instance_id)
    assert not await env.owner.svc.accept_grant(SPACE_ID, grant)


async def test_a_late_older_grant_never_moves_back_to_a_replaced_channel(env):
    first = await _channel_ready(env)
    await _hand_grants(env, env.member)
    old = await env.owner.svc.grant_for_peer(SPACE_ID, env.member.h.instance_id)
    # A fresh channel at a newer epoch.
    new_seed = os.urandom(32)
    space = replace(env.space, identity_public_key=ed25519_public_key(new_seed).hex())
    env.owner.spaces.seeds[SPACE_ID] = new_seed
    env.owner.spaces.spaces[SPACE_ID] = space
    env.member.spaces.spaces[SPACE_ID] = space
    env.owner.keys.epoch = env.member.keys.epoch = 4
    assert await env.owner.svc.reconcile(SPACE_ID) == "created"
    await _hand_grants(env, env.member)
    second = env.member.spaces.channels[SPACE_ID][0]
    assert second != first
    # The old grant (epoch 3, old pin) no longer even verifies; a late copy
    # of any older grant must not switch us back.
    assert old is not None
    assert not await env.member.svc.accept_grant(SPACE_ID, old)
    assert env.member.spaces.channels[SPACE_ID][0] == second


async def test_a_squatted_channel_id_is_replaced_by_a_fresh_one(env):
    """A member that learned the id pre-registers it where our registration
    had not landed: we never fight over it — a fresh channel."""
    first = await _channel_ready(env)
    # Simulate the squat on the same server: the id now pins another key.
    repo = env.app[gfs_channel_repo_key]
    await repo.delete(first)
    await repo.register(first, channel_suite="ed25519", channel_pk="squatter", now=1)
    assert await env.owner.svc.reconcile(SPACE_ID) == "created"
    assert env.owner.spaces.channels[SPACE_ID][0] != first


@pytest.mark.security
async def test_owner_replaces_a_channel_another_key_holder_moved_past_it(
    env, monkeypatch
):
    """C1: a seed holder (a delegated admin) steps the channel epoch past the
    owner's, locking the members' certs out. The owner's next notice (once
    it has been online past the grace) sees it and starts a fresh channel,
    re-granting its members."""
    monkeypatch.setattr(chan_mod, "HEAL_GRACE_S", 0.0)
    first = await _channel_ready(env)
    await _hand_grants(env, env.member)
    repo = env.app[gfs_channel_repo_key]
    # The other key holder's step lands directly in the server state.
    row = await repo.get(first)
    await repo.set_epoch(
        first, row.epoch + 2, expected=row.epoch, now=row.epoch_raised_at
    )
    env.owner.space_service.snapshots.clear()
    await env.owner.svc.announce_epoch(SPACE_ID)
    await env.owner.svc.wait_idle()
    second = env.owner.spaces.channels[SPACE_ID][0]
    assert second != first
    assert (await repo.get(second)).epoch == _wire(env, second)
    assert (SPACE_ID, env.member.h.instance_id) in env.owner.space_service.snapshots
    await _hand_grants(env, env.member)
    assert await repo.has_subscription(second, env.member.h.instance_id)


@pytest.mark.security
async def test_owner_replaces_a_channel_whose_writer_key_pin_is_not_its_own(
    env, monkeypatch
):
    monkeypatch.setattr(chan_mod, "HEAL_GRACE_S", 0.0)
    strict = replace(env.space, features=SpaceFeatures(private_gfs=True))
    env.owner.spaces.spaces[SPACE_ID] = strict
    assert await env.owner.svc.reconcile(SPACE_ID) == "created"
    first = env.owner.spaces.channels[SPACE_ID][0]
    repo = env.app[gfs_channel_repo_key]
    # Another key holder pinned a bogus writer key for the epoch first.
    await repo.set_epoch(first, _wire(env, first), expected=None, now=1)
    await repo.pin_writer_key(first, _wire(env, first), "bogus-writer-pk")
    await env.owner.svc.announce_epoch(SPACE_ID)
    await env.owner.svc.wait_idle()
    assert env.owner.spaces.channels[SPACE_ID][0] != first


def _lying_gfs(monkeypatch, answer) -> None:
    """Every notice answer replaced by ``answer`` (untrusted server output)."""
    real = GfsChannelService._post_reading

    async def lying(self, client, url, body, conn):
        outcome, _held = await real(self, client, url, body, conn)
        return outcome, answer

    monkeypatch.setattr(GfsChannelService, "_post_reading", lying)


@pytest.mark.security
async def test_a_lying_gfs_starts_at_most_one_fresh_channel_per_day(
    env, monkeypatch, caplog
):
    """H1: a server that always answers "ahead of you" cannot drive a storm
    of fresh channels — at most one per space per cooldown, persisted, so a
    restart does not reset it."""
    monkeypatch.setattr(chan_mod, "HEAL_GRACE_S", 0.0)
    first = await _channel_ready(env)
    _lying_gfs(monkeypatch, {"epoch": 2**61})
    svc = env.owner.svc
    seen = []
    for _ in range(6):
        await svc.announce_epoch(SPACE_ID)
        await svc.wait_idle()
        seen.append(env.owner.spaces.channels[SPACE_ID][0])
    assert len(set(seen) - {first}) == 1
    assert SPACE_ID in env.owner.spaces.healed_at
    assert "cooldown" in caplog.text
    # A restart keeps the cooldown: it lives on the space row.
    svc._healing.clear()
    await svc.announce_epoch(SPACE_ID)
    await svc.wait_idle()
    assert env.owner.spaces.channels[SPACE_ID][0] == seen[-1]
    # A day later one more replacement is allowed.
    later = chan_mod._utcnow() + chan_mod.timedelta(
        seconds=chan_mod.HEAL_COOLDOWN_S + 1
    )
    monkeypatch.setattr(chan_mod, "_utcnow", lambda: later)
    await svc.announce_epoch(SPACE_ID)
    await svc.wait_idle()
    third = env.owner.spaces.channels[SPACE_ID][0]
    assert third not in (first, seen[-1])


@pytest.mark.security
async def test_a_squat_inside_the_heal_cooldown_keeps_the_channel(env, monkeypatch):
    """The 409 path shares the per-space cooldown: a lying register answer
    cannot mint fresh channels either."""
    monkeypatch.setattr(chan_mod, "HEAL_GRACE_S", 0.0)
    first = await _channel_ready(env)
    repo = env.app[gfs_channel_repo_key]
    await repo.delete(first)
    await repo.register(first, channel_suite="ed25519", channel_pk="squatter", now=1)
    assert await env.owner.svc.reconcile(SPACE_ID) == "created"
    second = env.owner.spaces.channels[SPACE_ID][0]
    await repo.delete(second)
    await repo.register(second, channel_suite="ed25519", channel_pk="squatter", now=1)
    assert await env.owner.svc.reconcile(SPACE_ID) == "kept"
    assert env.owner.spaces.channels[SPACE_ID][0] == second


@pytest.mark.security
async def test_no_heal_after_a_delegated_rotation_while_the_owner_was_offline(
    env, monkeypatch
):
    """A delegated admin rotated (stepping the channel epoch) while the owner
    was offline. On reconnect the owner's own epoch is behind the server's
    until the rekey lands: that is catch-up, not a take-over — neither
    during the grace nor once it caught up."""
    clock = [1000.0]
    monkeypatch.setattr(chan_mod, "_monotonic", lambda: clock[0])
    first = await _channel_ready(env)
    await env.owner.svc.start()
    repo = env.app[gfs_channel_repo_key]
    row = await repo.get(first)
    # The delegated admin's notice for epoch 4 landed while we were away.
    await repo.set_epoch(
        first, _wire(env, first, 4), expected=row.epoch, now=row.epoch_raised_at
    )
    # Reconnect: the heal path re-announces our stale epoch 3.
    await env.owner.svc.heal(env.owner.svc_conn_id)
    await env.owner.svc.wait_idle()
    assert env.owner.spaces.channels[SPACE_ID][0] == first
    # The rekey lands, the grace passes; a stale queued notice for epoch 3
    # is still compared against the CURRENT epoch.
    env.owner.keys.epoch = 4
    clock[0] += chan_mod.HEAL_GRACE_S + 1
    conn = await env.owner.svc._conn_repo.get(env.owner.svc_conn_id)
    await env.owner.svc._post_notice(conn, SPACE_ID, {"channel_id": first, "epoch": 3})
    await env.owner.svc.announce_epoch(SPACE_ID)
    await env.owner.svc.wait_idle()
    assert env.owner.spaces.channels[SPACE_ID][0] == first
    assert env.owner.spaces.healed_at == {}
    await env.owner.svc.stop()


@pytest.mark.security
@pytest.mark.parametrize(
    "answer",
    [
        {},
        {"status": "ok"},
        {"epoch": None, "writer_pk": None},
        {"epoch": True},
        {"epoch": "9" * 30},
        {"epoch": 1.5e30},
        {"writer_pk": 5},
        {"writer_pk": ""},
    ],
)
async def test_malformed_notice_answers_never_heal(env, monkeypatch, answer):
    """A missing or malformed epoch / writer key in the server's answer is
    no information — never evidence of a take-over (strict space, where the
    writer key pin is compared)."""
    monkeypatch.setattr(chan_mod, "HEAL_GRACE_S", 0.0)
    strict = replace(env.space, features=SpaceFeatures(private_gfs=True))
    env.owner.spaces.spaces[SPACE_ID] = strict
    first = await _channel_ready(env)
    _lying_gfs(monkeypatch, answer)
    await env.owner.svc.announce_epoch(SPACE_ID)
    await env.owner.svc.wait_idle()
    assert env.owner.spaces.channels[SPACE_ID][0] == first
    assert env.owner.spaces.healed_at == {}


@pytest.mark.security
async def test_a_writer_key_pin_for_another_epoch_is_not_a_take_over(env, monkeypatch):
    monkeypatch.setattr(chan_mod, "HEAL_GRACE_S", 0.0)
    strict = replace(env.space, features=SpaceFeatures(private_gfs=True))
    env.owner.spaces.spaces[SPACE_ID] = strict
    first = await _channel_ready(env)
    _lying_gfs(monkeypatch, {"epoch": _wire(env, first) - 1, "writer_pk": "x" * 43})
    await env.owner.svc.announce_epoch(SPACE_ID)
    await env.owner.svc.wait_idle()
    assert env.owner.spaces.channels[SPACE_ID][0] == first


async def test_retire_unregisters_before_a_seed_swap(env):
    channel_id = await _channel_ready(env)
    assert await env.owner.svc.retire(SPACE_ID)
    assert SPACE_ID not in env.owner.spaces.channels
    assert await env.app[gfs_channel_repo_key].get(channel_id) is None
    assert not await env.owner.svc.retire(SPACE_ID)


class _Sched:
    def __init__(self) -> None:
        self.asked: list[tuple[str, str]] = []

    async def enqueue_sync_for_space(self, *, space_id, peer_instance_id):
        self.asked.append((space_id, peer_instance_id))


async def test_a_paired_member_catches_up_from_the_host_when_it_returns(
    env, monkeypatch
):
    """A member that holds no seat on a server it is connected to (its
    household is not connected to the channel's server, or an older
    owner's publish-only grant) gets the others' items from the host: when
    the host's DataChannel opens again, it asks for a catch-up sync."""
    monkeypatch.setattr(chan_mod, "HOST_RETURN_SYNC_DELAY_S", 0.0)
    await _channel_ready(env)
    await _hand_grants(env, env.member, env.other)
    # The paired member is not connected to the channel's server.
    env.other.gfs.capable = False
    for node in (env.other, env.member):
        node.spaces.spaces[SPACE_ID] = env.space
    sched_other, sched_member = _Sched(), _Sched()
    env.other.svc.attach_sync_scheduler(sched_other)
    env.member.svc.attach_sync_scheduler(sched_member)
    await env.other.svc.start()
    await env.member.svc.start()
    host = env.owner.h.instance_id
    for node in (env.other, env.member):
        await node.svc._on_peer_transport(
            PeerTransportChanged(instance_id=host, transport="rtc")
        )
        await node.svc._on_peer_transport(
            PeerTransportChanged(instance_id=host, transport="https")
        )
        await node.svc.wait_idle()
    assert sched_other.asked == [(SPACE_ID, host)]
    # The link-joined member holds a seat: it gets items live, no catch-up.
    assert sched_member.asked == []
    await env.other.svc.stop()
    await env.member.svc.stop()


async def test_a_host_restart_triggers_the_catch_up_once(env, monkeypatch):
    """A host that restarts re-advertises its capabilities to every peer —
    the reliable "it is back" edge (a DataChannel reopen is not always
    reported). Two signals in a row still ask once."""
    monkeypatch.setattr(chan_mod, "HOST_RETURN_SYNC_DELAY_S", 0.05)
    await _channel_ready(env)
    await _hand_grants(env, env.other)
    env.other.gfs.capable = False  # no seat it can use: catches up
    sched = _Sched()
    env.other.svc.attach_sync_scheduler(sched)
    await env.other.svc.start()
    bus = EventBus()
    env.other.svc.wire(bus)
    host = env.owner.h.instance_id
    await bus.publish(PeerCapabilitiesAdvertised(instance_id=host))
    await bus.publish(PeerTransportChanged(instance_id=host, transport="rtc"))
    await env.other.svc.wait_idle()
    assert sched.asked == [(SPACE_ID, host)]
    # Another household coming back asks nothing.
    await bus.publish(PeerCapabilitiesAdvertised(instance_id="someone-else"))
    await env.other.svc.wait_idle()
    assert sched.asked == [(SPACE_ID, host)]
    await env.other.svc.stop()


async def test_a_seated_paired_member_needs_no_catch_up(env, monkeypatch):
    """With the option on, a paired member connected to the channel's server
    holds a seat and got the others' items live — no catch-up sync."""
    monkeypatch.setattr(chan_mod, "HOST_RETURN_SYNC_DELAY_S", 0.0)
    await _channel_ready(env)
    await _hand_grants(env, env.other)
    sched = _Sched()
    env.other.svc.attach_sync_scheduler(sched)
    await env.other.svc.start()
    await env.other.svc._on_peer_advertised(
        PeerCapabilitiesAdvertised(instance_id=env.owner.h.instance_id)
    )
    await env.other.svc.wait_idle()
    assert sched.asked == []
    await env.other.svc.stop()


# ── Members drop stale seats; defence in depth on the stored option ──────


async def test_a_member_drops_its_seat_when_the_new_epoch_has_no_grant(env):
    channel_id = await _channel_ready(env)
    await _hand_grants(env, env.member)
    repo = env.app[gfs_channel_repo_key]
    assert await repo.has_subscription(channel_id, env.member.h.instance_id)
    # Still current and ON: kept.
    assert not await env.member.svc.drop_stale(SPACE_ID)
    # The next epoch arrives without a grant (removed from the channel).
    env.member.keys.epoch = 4
    assert await env.member.svc.drop_stale(SPACE_ID)
    await env.member.svc.wait_idle()
    assert not await repo.has_subscription(channel_id, env.member.h.instance_id)
    assert SPACE_ID not in env.member.spaces.channels
    assert not await env.member.svc.drop_stale(SPACE_ID)  # nothing left


async def test_a_member_follows_the_owners_option_from_config(env):
    channel_id = await _channel_ready(env)
    await _hand_grants(env, env.member)
    repo = env.app[gfs_channel_repo_key]
    # The owner's config turned private_gfs OFF (applied by the inbound
    # service before this second handler runs).
    env.member.spaces.spaces[SPACE_ID] = replace(env.space, features=SpaceFeatures())
    await env.member.svc._on_features_applied(SpaceFeaturesApplied(space_id=SPACE_ID))
    assert not await repo.has_subscription(channel_id, env.member.h.instance_id)
    assert SPACE_ID not in env.member.spaces.channels


async def test_the_config_handler_takes_the_seat_when_the_option_goes_on(env):
    channel_id = await _channel_ready(env)
    env.member.spaces.spaces[SPACE_ID] = replace(env.space, features=SpaceFeatures())
    await _hand_grants(env, env.member)
    repo = env.app[gfs_channel_repo_key]
    # The grant arrived before the config: no seat while the stored option is OFF.
    assert not await repo.has_subscription(channel_id, env.member.h.instance_id)
    env.member.spaces.spaces[SPACE_ID] = env.space
    await env.member.svc._on_features_applied(SpaceFeaturesApplied(space_id=SPACE_ID))
    await env.member.svc.wait_idle()
    assert await repo.has_subscription(channel_id, env.member.h.instance_id)
    # The owner itself and unknown payloads are ignored.
    await env.owner.svc._on_features_applied(SpaceFeaturesApplied(space_id=SPACE_ID))


def test_the_config_handler_follows_applied_features_on_the_bus():
    """The handler reacts to ``SpaceFeaturesApplied`` (the stored, validated
    config) — never registers itself on the federation's private registry."""
    bus = EventBus()
    svc = GfsChannelService.__new__(GfsChannelService)
    GfsChannelService.wire(svc, bus)
    assert svc._on_features_applied in bus._handlers[SpaceFeaturesApplied]
    fed = SimpleNamespace()
    GfsChannelService.attach_federation(svc, fed)  # type: ignore[arg-type]
    assert not hasattr(fed, "_event_registry")


@pytest.mark.security
async def test_a_member_never_uses_the_channel_while_the_stored_option_is_off(env):
    """Defence in depth: whatever grant a member holds, a private space whose
    stored ``private_gfs`` is OFF gets no seat and no publish."""
    await _channel_ready(env)
    await _hand_grants(env, env.other)
    off = replace(env.space, features=SpaceFeatures())
    env.other.spaces.spaces[SPACE_ID] = off
    assert await env.other.svc.plan(SPACE_ID) == []
    assert await env.other.svc.subscribe(SPACE_ID) == 0
    conn = (await env.other.svc._capable())[0]
    assert await env.other.svc.publish_sealed(SPACE_ID, 3, "eA", [conn]) == []
    outcome = await env.other.svc._post_item(
        conn, SPACE_ID, {"epoch": 3, "payload": "eA"}
    )
    assert outcome.kind == "permanent"
    assert await _queued(env, env.member) == []


async def test_a_grant_naming_an_unknown_id_refreshes_before_skipping(env):
    """L2: the owner's grant names the server's NEW id, this member has not
    rebound yet — its connection re-reads /gfs/info (debounced) and, once
    rebound, the server is used instead of skipped."""
    node = env.other
    calls: list[str] = []
    conns = node.svc._conn_repo

    async def refresh(conn):
        calls.append(conn.id)
        conns.conn = replace(conns.conn, gfs_instance_id="gfs-new")
        return conns.conn

    node.gfs.refresh_if_stale = refresh  # type: ignore[method-assign]
    got = await node.svc._capable_in(("gfs-new",))
    assert [c.gfs_instance_id for c in got] == ["gfs-new"]
    assert calls == ["conn-1"]

    async def no_move(conn):
        calls.append(conn.id)
        return conn

    node.gfs.refresh_if_stale = no_move  # type: ignore[method-assign]
    assert await node.svc._capable_in(("gfs-elsewhere",)) == []


async def test_a_refused_gfs_key_is_retried_once_without_it(env):
    """L1: a channel request whose ``gfs_key`` an older node refused (the
    post helper then forgets the key) runs once more, without it — and only
    once; a request that bound no key is never repeated."""
    svc, gfs = env.member.svc, env.member.gfs
    conn = svc._conn_repo.conn
    calls: list[str | None] = []
    key = ["ab" * 32]
    gfs.addressee_key_for = lambda c: key[0]  # type: ignore[method-assign]

    async def attempt() -> str:
        calls.append(key[0])
        key[0] = None  # the node refused it: forgotten for this connection
        return "done"

    assert await svc._keyed(conn, attempt) == "done"
    assert calls == ["ab" * 32, None]
    calls.clear()
    assert await svc._keyed(conn, attempt) == "done"
    assert calls == [None]


# ── v_57: the owner's chosen channel servers; anonymous sends to all ─────


_CONN_KEY = "c1" * 32
_OWNER_SEED = os.urandom(32)


def _server(gfs_instance_id: str, inbox_url: str, key: str) -> GfsServer:
    return GfsServer(
        gfs_instance_id=gfs_instance_id,
        inbox_url=inbox_url,
        public_key=key,
        gfs_key_suite="ed25519",
        display_name=gfs_instance_id,
    )


def _choose(env, node: _Node, *servers: GfsServer) -> None:
    """Store the owner's signed channel list on *node*'s copy of the space,
    and give *node*'s connection the key the list names for it."""
    conn = node.svc._conn_repo.conn
    node.svc._conn_repo.conn = replace(conn, public_key=_CONN_KEY)
    signed = sign_gfs_server_list(
        space_id=SPACE_ID, servers=servers, issued_at=1, owner_seed=_OWNER_SEED
    )
    space = node.spaces.spaces[SPACE_ID]
    node.spaces.spaces[SPACE_ID] = replace(space, gfs_servers=signed)


def _own(env, node: _Node) -> GfsServer:
    conn = node.svc._conn_repo.conn
    return _server(GFS_ID, conn.inbox_url, _CONN_KEY)


def _unconnected(env, node: _Node, gfs_instance_id: str = GFS_ID) -> GfsConnection:
    """A channel server on the owner's list that *node* never connected to
    (a listing target) — here the same test GFS under another key / id."""
    conn = node.svc._conn_repo.conn
    return listing_target(_server(gfs_instance_id, conn.inbox_url, "d2" * 32))


@pytest.mark.security
async def test_the_channel_is_registered_only_on_the_chosen_servers(env):
    _choose(env, env.owner, _server("gfs-elsewhere", "https://x.example", "e3" * 32))
    # Our only connection is not chosen: no channel, nothing sent to it.
    assert await env.owner.svc.reconcile(SPACE_ID) == "none"
    assert SPACE_ID not in env.owner.spaces.channels
    _choose(env, env.owner, _own(env, env.owner))
    assert await env.owner.svc.reconcile(SPACE_ID) == "created"
    channel_id = env.owner.spaces.channels[SPACE_ID][0]
    assert await env.app[gfs_channel_repo_key].get(channel_id) is not None


async def test_an_empty_choice_retires_the_channel(env):
    _choose(env, env.owner, _own(env, env.owner))
    channel_id = await _channel_ready(env)
    _choose(env, env.owner)
    assert await env.owner.svc.reconcile(SPACE_ID) == "retired"
    assert SPACE_ID not in env.owner.spaces.channels
    assert await env.app[gfs_channel_repo_key].get(channel_id) is None


async def test_a_blip_never_retires_a_chosen_channel(env):
    _choose(env, env.owner, _own(env, env.owner))
    channel_id = await _channel_ready(env)
    env.owner.gfs.capable = False
    assert await env.owner.svc.reconcile(SPACE_ID) == "none"
    assert env.owner.spaces.channels[SPACE_ID][0] == channel_id


async def test_servers_changed_withdraws_where_dropped(env):
    _choose(env, env.owner, _own(env, env.owner))
    channel_id = await _channel_ready(env)
    env.owner.space_service.snapshots.clear()
    # Unchanged choice: kept, announced, every member re-granted.
    assert await env.owner.svc.on_servers_changed(SPACE_ID) == set()
    assert len(env.owner.space_service.snapshots) == 2
    # The owner drops the server: the selection service recorded the
    # withdrawal (durably) before storing the list; it is sent first.
    _choose(env, env.owner, _server("gfs-elsewhere", "https://x.example", "e3" * 32))
    conns = env.owner.svc._conn_repo
    conns.withdrawals.append((SPACE_ID, "conn-1", channel_id))
    assert await env.owner.svc.on_servers_changed(SPACE_ID) == set()
    assert await env.app[gfs_channel_repo_key].get(channel_id) is None
    assert conns.withdrawals == []
    assert await env.owner.svc.grant_for_peer(SPACE_ID, env.other.h.instance_id) is None


async def test_servers_changed_reports_a_failed_registration(env, monkeypatch):
    _choose(env, env.owner, _own(env, env.owner))
    await _channel_ready(env)
    env.owner.svc._registered.clear()

    async def refuse(*_a, **_k):
        return None

    monkeypatch.setattr(GfsChannelService, "_post_status", refuse)
    assert await env.owner.svc.on_servers_changed(SPACE_ID) == {"conn-1"}


async def test_servers_changed_is_owner_only_and_never_raises(env):
    assert await env.member.svc.on_servers_changed(SPACE_ID) == set()
    assert await env.owner.svc.on_servers_changed("nope") == set()

    async def boom(_space_id):
        raise RuntimeError("x")

    env.owner.spaces.get = boom  # type: ignore[method-assign]
    assert await env.owner.svc.on_servers_changed(SPACE_ID) == set()


async def test_the_writer_key_goes_to_v90_members_only(env):
    """One mode (v_90): the channel writer key is pinned on every notice and
    handed to a v_90 writer; an older member gets no key (and, since there
    is no identified path any more, no cert either)."""
    env.owner.federation.versions[env.member.h.instance_id] = 89
    channel_id = await _channel_ready(env)
    row = await env.app[gfs_channel_repo_key].get(channel_id)
    assert row.writer_pk_for(_wire(env, channel_id)) is not None
    v90 = await env.owner.svc.grant_for_peer(SPACE_ID, env.other.h.instance_id)
    v89 = await env.owner.svc.grant_for_peer(SPACE_ID, env.member.h.instance_id)
    assert "writer_key" in v90 and "channel_cert" not in v90
    assert "writer_key" not in v89 and "channel_cert" not in v89


@pytest.mark.security
async def test_a_member_sends_anonymously_to_every_chosen_server(env):
    """A member connected to one channel server publishes to a second one it
    never connected to — anonymously: no instance id, no household
    signature, no cookie session; never the space id."""
    await _channel_ready(env)
    await _hand_grants(env, env.member, env.other)
    member_conn = env.other.svc._conn_repo.conn
    unconnected = _unconnected(env, env.other)
    env.other.gfs.targets = [member_conn, unconnected]
    env.other.gfs.sent = []
    targets = await env.other.svc.plan(SPACE_ID)
    assert [t.id for t in targets] == [member_conn.id, unconnected.id]
    accepted = await env.other.svc.publish_sealed(SPACE_ID, 3, "YW5vbg", targets)
    assert [c.id for c in accepted] == [member_conn.id, unconnected.id]
    assert len(env.other.gfs.sent) == 1
    url, body = env.other.gfs.sent[0]
    assert url.endswith("/gfs/channels/publish-anon")
    for field_name in ("instance_id", "signature", "channel_cert", "space_id"):
        assert field_name not in body
    assert env.other.h.instance_id not in str(body)
    assert SPACE_ID not in str(body)
    # The link-joined member receives both copies (the same item twice).
    assert len(await _queued(env, env.member)) == 2


@pytest.mark.security
async def test_a_server_the_grant_does_not_name_gets_nothing(env):
    await _channel_ready(env)
    await _hand_grants(env, env.other)
    stranger = _unconnected(env, env.other, gfs_instance_id="gfs-not-named")
    env.other.gfs.targets = [env.other.svc._conn_repo.conn, stranger]
    env.other.gfs.sent = []
    targets = await env.other.svc.plan(SPACE_ID)
    assert stranger.id not in {t.id for t in targets}
    await env.other.svc.publish_sealed(SPACE_ID, 3, "eA", [*targets, stranger])
    assert env.other.gfs.sent == []


async def test_an_unproven_channel_server_is_skipped(env):
    await _channel_ready(env)
    await _hand_grants(env, env.other)
    unconnected = _unconnected(env, env.other)
    env.other.gfs.targets = [env.other.svc._conn_repo.conn, unconnected]
    env.other.gfs.incapable = {unconnected.id}
    assert [t.id for t in await env.other.svc.plan(SPACE_ID)] == ["conn-1"]


@pytest.mark.security
async def test_retry_to_an_unconnected_server(env):
    await _channel_ready(env)
    await _hand_grants(env, env.other)
    unconnected = _unconnected(env, env.other)
    item = chan_mod.GfsPublish(
        space_id=SPACE_ID,
        event_type=chan_mod._KIND_ANON,
        payload={"epoch": 3, "payload": "eA"},
    )
    svc, gfs = env.other.svc, env.other.gfs
    # Off the owner's list: dropped.
    gfs.targets = [svc._conn_repo.conn]
    assert (await svc._retry_send(unconnected.id, item)).kind == "permanent"
    gfs.targets = [svc._conn_repo.conn, unconnected]
    # Capability unknown: wait; a "no": drop.
    gfs.incapable, gfs.unknown = {unconnected.id}, {unconnected.id}
    assert (await svc._retry_send(unconnected.id, item)).kind == "transient"
    gfs.unknown = set()
    assert (await svc._retry_send(unconnected.id, item)).kind == "permanent"
    gfs.incapable = set()
    assert (await svc._retry_send(unconnected.id, item)).kind == "delivered"
    # Never without a grant for the epoch.
    stale = replace(item, payload={"epoch": 1, "payload": "eA"})
    assert (await svc._retry_send(unconnected.id, stale)).kind == "permanent"


async def test_a_refused_listing_address_is_classified(env):
    await _channel_ready(env)
    await _hand_grants(env, env.other)
    unconnected = _unconnected(env, env.other)

    @asynccontextmanager
    async def refused(conn):
        raise OutboundFetchRefused("private")
        yield  # pragma: no cover

    env.other.gfs.anon_session = refused  # type: ignore[method-assign]
    outcome = await env.other.svc._post_item(
        unconnected, SPACE_ID, {"epoch": 3, "payload": "eA"}
    )
    assert outcome.kind == "permanent"


# ── v_57: a delegated admin's notices reach every chosen channel server ──


async def _delegated_admin(env) -> GfsConnection:
    """The member ``other`` is a delegated admin (holds the space seed) with
    a grant; returns a chosen channel server it never connected to."""
    await _channel_ready(env)
    await _hand_grants(env, env.other)
    env.other.spaces.seeds[SPACE_ID] = env.space_seed
    unconnected = _unconnected(env, env.other)
    env.other.gfs.targets = [env.other.svc._conn_repo.conn, unconnected]
    env.other.gfs.sent = []
    return unconnected


@pytest.mark.security
async def test_a_delegated_admins_notice_reaches_unconnected_channel_servers(env):
    unconnected = await _delegated_admin(env)
    assert await env.other.svc.announce_epoch(SPACE_ID) == 2
    assert len(env.other.gfs.sent) == 1
    url, body = env.other.gfs.sent[0]
    assert url.endswith("/gfs/channels/epoch")
    # Channel-key signed — nothing names the admin's household or the space.
    for field_name in ("instance_id", "signature", "space_id"):
        assert field_name not in body
    assert env.other.h.instance_id not in str(body)
    assert SPACE_ID not in str(body)
    # Only to servers the grant names.
    env.other.gfs.sent = []
    stranger = _unconnected(env, env.other, gfs_instance_id="gfs-not-named")
    env.other.gfs.targets = [env.other.svc._conn_repo.conn, stranger]
    assert await env.other.svc.announce_epoch(SPACE_ID) == 1
    assert env.other.gfs.sent == []
    assert unconnected.id


async def test_a_delegated_admin_announces_after_its_own_rotation(env):
    """Right after its own rotation a seed holder holds no grant for the
    new epoch yet (it renews its own after the notice), and still announces it — using the
    channel servers its newest grant names."""
    await _delegated_admin(env)
    env.other.keys.epoch = 4
    grant = await env.other.svc._delegate_grant(SPACE_ID)
    assert grant is not None and grant.epoch == 3
    space = env.other.spaces.spaces[SPACE_ID]
    assert await env.other.svc._channel_gfs_ids(space)
    # Both servers are told (the GFS answers 429 to a second epoch within a
    # minute; the retry queue lands it later).
    assert len(await env.other.svc._notice_targets(space)) == 2


async def test_the_owners_notice_stays_on_its_registered_servers(env):
    await _channel_ready(env)
    env.owner.gfs.targets = [
        env.owner.svc._conn_repo.conn,
        _unconnected(env, env.owner),
    ]
    env.owner.gfs.sent = []
    assert await env.owner.svc.announce_epoch(SPACE_ID) == 1
    assert env.owner.gfs.sent == []


async def test_a_delegated_admins_notice_retry_to_an_unconnected_server(env):
    unconnected = await _delegated_admin(env)
    item = chan_mod.GfsPublish(
        space_id=SPACE_ID,
        event_type=chan_mod._KIND_NOTICE,
        payload={"channel_id": env.other.spaces.channels[SPACE_ID][0], "epoch": 3},
    )
    svc, gfs = env.other.svc, env.other.gfs
    assert (await svc._retry_send(unconnected.id, item)).kind == "delivered"
    gfs.targets = [svc._conn_repo.conn]
    assert (await svc._retry_send(unconnected.id, item)).kind == "permanent"
    # The owner's notice never goes to a listing target.
    owner_unconnected = _unconnected(env, env.owner)
    env.owner.gfs.targets = [env.owner.svc._conn_repo.conn, owner_unconnected]
    assert (
        await env.owner.svc._retry_send(owner_unconnected.id, item)
    ).kind == "permanent"


async def test_a_refused_notice_address_is_classified(env):
    unconnected = await _delegated_admin(env)

    @asynccontextmanager
    async def refused(conn):
        raise OutboundFetchRefused("dns")
        yield  # pragma: no cover

    env.other.gfs.anon_session = refused  # type: ignore[method-assign]
    outcome = await env.other.svc._post_notice(
        unconnected,
        SPACE_ID,
        {"channel_id": env.other.spaces.channels[SPACE_ID][0], "epoch": 3},
    )
    assert outcome.kind == "transient"


async def test_a_pending_withdrawal_survives_a_restart(env):
    """Option off after a restart: no registration is in memory and the
    owner's list is already signed empty — the durable pending row still
    reaches the server, and is forgotten once it confirmed."""
    _choose(env, env.owner, _own(env, env.owner))
    channel_id = await _channel_ready(env)
    env.owner.svc._registered.clear()  # a restart forgets every confirmation
    _choose(env, env.owner)  # the list is signed empty
    conns = env.owner.svc._conn_repo
    conns.withdrawals.append((SPACE_ID, "conn-1", channel_id))
    repo = env.app[gfs_channel_repo_key]
    assert await env.owner.svc.withdraw_pending(space_id="nope") == 0
    assert await repo.get(channel_id) is not None
    assert await env.owner.svc.withdraw_pending(space_id=SPACE_ID) == 1
    assert await repo.get(channel_id) is None
    assert conns.withdrawals == []


async def test_a_pending_withdrawal_waits_for_its_server(env, monkeypatch):
    _choose(env, env.owner, _own(env, env.owner))
    channel_id = await _channel_ready(env)
    conns = env.owner.svc._conn_repo
    conns.withdrawals.append((SPACE_ID, "conn-1", channel_id))
    # Suspended: kept for the reconnect.
    conns.conn = replace(conns.conn, status="suspended")
    assert await env.owner.svc.withdraw_pending() == 0
    assert conns.withdrawals != []
    # Back, but the server does not answer: kept.
    conns.conn = replace(conns.conn, status="active")

    async def down(*_a, **_k):
        return chan_mod.PublishOutcome.transient()

    monkeypatch.setattr(GfsChannelService, "_post", down)
    assert await env.owner.svc.withdraw_pending(gfs_id="conn-1") == 0
    assert conns.withdrawals != []
    monkeypatch.undo()
    # The reconnect heal retries it (the owner had dropped this server).
    _choose(env, env.owner, _server("gfs-elsewhere", "https://x.example", "e3" * 32))
    await env.owner.svc.heal("conn-1")
    assert conns.withdrawals == []
    assert await env.app[gfs_channel_repo_key].get(channel_id) is None


async def test_a_withdrawal_that_can_never_be_signed_is_forgotten(env):
    conns = env.member.svc._conn_repo
    # A member (no seed) and an unknown space: nothing to sign with.
    conns.withdrawals.extend(
        [(SPACE_ID, "conn-1", "ab" * 16), ("gone", "conn-1", "cd" * 16)]
    )
    assert await env.member.svc.withdraw_pending() == 0
    assert conns.withdrawals == []


async def test_a_disconnecting_gfs_gets_the_unregister_in_the_background(env):
    _choose(env, env.owner, _own(env, env.owner))
    channel_id = await _channel_ready(env)
    conn = env.owner.svc._conn_repo.conn
    await env.owner.svc.on_gfs_disconnect(conn)
    # Nothing inline: the DELETE route never waits on the server — the
    # unregister is a background task still pending when the call returns.
    # (Reading the server's table here awaited I/O, which let that task run
    # first now and then: the old check was a race, not a guarantee.)
    pending = list(env.owner.svc._tasks)
    assert pending and not any(t.done() for t in pending)
    await env.owner.svc.wait_idle()
    assert await env.app[gfs_channel_repo_key].get(channel_id) is None


async def test_a_disconnect_of_a_gfs_no_list_names_sends_nothing(env):
    _choose(env, env.owner, _own(env, env.owner))
    await _channel_ready(env)
    other = replace(env.owner.svc._conn_repo.conn, id="conn-x", public_key="ee" * 32)
    env.owner.gfs.sent = []
    await env.owner.svc.on_gfs_disconnect(other)
    await env.owner.svc.wait_idle()
    assert env.owner.svc._tasks == set()


async def test_follow_later_runs_the_follow_up_in_the_background(env):
    _choose(env, env.owner, _own(env, env.owner))
    env.owner.space_service.snapshots.clear()
    env.owner.svc.follow_later(SPACE_ID)
    await env.owner.svc.wait_idle()
    assert SPACE_ID in env.owner.spaces.channels
    assert len(env.owner.space_service.snapshots) == 2


@pytest.mark.security
async def test_no_list_means_no_channel_server(env):
    """A missing owner list never means "every capable server"."""
    env.owner.spaces.spaces[SPACE_ID] = replace(
        env.owner.spaces.spaces[SPACE_ID], gfs_servers=None
    )
    assert await env.owner.svc.reconcile(SPACE_ID) == "none"
    assert SPACE_ID not in env.owner.spaces.channels


# ── Round 2: tier moves, capability settling, disconnect retries ─────────


@pytest.mark.security
@pytest.mark.parametrize("tier", [SpaceType.PUBLIC, SpaceType.HOUSEHOLD])
async def test_leaving_the_private_tier_retires_without_reading_the_new_list(env, tier):
    """PRIVATE → PUBLIC / HOUSEHOLD (no channel tier — a GLOBAL space keeps
    its channel since v_96): the channel comes down from the servers
    it lived on (pending rows + this process's registrations) and is
    forgotten — the new tier's list is never read as channel servers, so a
    GFS that never had the channel never hears its id."""
    _choose(env, env.owner, _own(env, env.owner))
    channel_id = await _channel_ready(env)
    # The new tier's list names a GFS the channel never lived on.
    env.owner.spaces.spaces[SPACE_ID] = replace(
        env.owner.spaces.spaces[SPACE_ID], space_type=tier
    )
    _choose(env, env.owner, _server("gfs-elsewhere", "https://x.example", "e3" * 32))
    env.owner.svc._registered.clear()  # nothing in memory either
    conns = env.owner.svc._conn_repo
    conns.withdrawals.append((SPACE_ID, "conn-1", channel_id))
    env.owner.gfs.targets = []
    assert await env.owner.svc.on_servers_changed(SPACE_ID) == set()
    assert SPACE_ID not in env.owner.spaces.channels
    assert conns.withdrawals == []
    assert await env.app[gfs_channel_repo_key].get(channel_id) is None


async def test_retire_of_a_non_channel_tier_space_ignores_its_list(env, monkeypatch):
    _choose(env, env.owner, _own(env, env.owner))
    channel_id = await _channel_ready(env)
    env.owner.svc._registered.clear()
    env.owner.spaces.spaces[SPACE_ID] = replace(
        env.owner.spaces.spaces[SPACE_ID], space_type=SpaceType.PUBLIC
    )
    asked: list[str] = []
    real = GfsChannelService._unregister_one

    async def spy(self, space_id, cid, conn):
        asked.append(conn.id)
        return await real(self, space_id, cid, conn)

    monkeypatch.setattr(GfsChannelService, "_unregister_one", spy)
    assert await env.owner.svc.retire(SPACE_ID) is True
    # The list still names conn-1, but a public space's list is no channel
    # list: nothing to unregister on beyond the (empty) registrations.
    assert asked == []
    assert env.owner.svc._conn_repo.withdrawals == []
    assert await env.app[gfs_channel_repo_key].get(channel_id) is not None


async def test_a_reconnect_reports_the_capability_it_read(env):
    seen: list[tuple[str, bool]] = []

    async def hook(conn, *, capable):
        seen.append((conn.id, capable))

    env.owner.svc.attach_capability_hook(hook)
    await env.owner.svc.heal("conn-1")
    assert seen == [("conn-1", True)]
    # Unknown (no answer): no verdict, nothing reported.
    env.owner.gfs.capable = False
    env.owner.gfs.unknown = {"conn-1"}
    await env.owner.svc.heal("conn-1")
    assert seen == [("conn-1", True)]
    # A verdict of "no": reported.
    env.owner.gfs.unknown = set()
    await env.owner.svc.heal("conn-1")
    assert seen == [("conn-1", True), ("conn-1", False)]


async def test_an_empty_choice_probes_no_server(env):
    calls: list[str] = []

    async def probe(conn):
        calls.append(conn.id)
        return True

    env.owner.gfs.private_channels_supported = probe  # type: ignore[method-assign]
    _choose(env, env.owner)
    assert await env.owner.svc._chosen_capable(env.owner.spaces.spaces[SPACE_ID]) == []
    assert calls == []


async def test_the_disconnect_unregister_retries_a_transient_failure(env, monkeypatch):
    _choose(env, env.owner, _own(env, env.owner))
    channel_id = await _channel_ready(env)
    monkeypatch.setattr(chan_mod, "DISCONNECT_RETRY_DELAY_S", 0.01)
    real = GfsChannelService._post
    answers = [chan_mod.PublishOutcome.transient()]

    async def flaky(self, client, url, body, conn):
        if url.endswith("/unregister") and answers:
            return answers.pop()
        return await real(self, client, url, body, conn)

    monkeypatch.setattr(GfsChannelService, "_post", flaky)
    await env.owner.svc.on_gfs_disconnect(env.owner.svc._conn_repo.conn)
    await env.owner.svc.wait_idle()
    assert answers == []
    assert await env.app[gfs_channel_repo_key].get(channel_id) is None


# ── D4: a retire a server missed survives the key rotation ───────────────


def _swap_authority_seed(node: _Node) -> None:
    """What an authority rotation does to the owner's row: a new seed and
    pin — the old channel key can no longer be derived."""
    kp = generate_identity_keypair()
    node.spaces.seeds[SPACE_ID] = kp.private_key
    node.spaces.spaces[SPACE_ID] = replace(
        node.spaces.spaces[SPACE_ID], identity_public_key=kp.public_key.hex()
    )


async def test_a_confirmed_retire_leaves_nothing_pending(env):
    await _channel_ready(env)
    assert await env.owner.svc.retire(SPACE_ID)
    assert env.owner.svc._conn_repo.withdrawals == []


async def test_a_retire_the_server_missed_is_retried_after_the_seed_changed(
    env, monkeypatch
):
    """The server was down when the rotation retired the channel. The
    withdrawal is recorded WITH the channel's signing seed before the space
    seed is swapped, so the unregister still lands afterwards — instead of
    the old channel living on for whoever holds the retired key."""
    _choose(env, env.owner, _own(env, env.owner))
    channel_id = await _channel_ready(env)
    conns = env.owner.svc._conn_repo
    repo = env.app[gfs_channel_repo_key]

    async def down(*_a, **_k):
        return chan_mod.PublishOutcome.transient()

    monkeypatch.setattr(GfsChannelService, "_post", down)
    assert await env.owner.svc.retire(SPACE_ID)
    assert SPACE_ID not in env.owner.spaces.channels
    assert conns.withdrawals == [(SPACE_ID, "conn-1", channel_id)]
    assert await repo.get(channel_id) is not None
    _swap_authority_seed(env.owner)
    # Still down: the row stays, whatever the seed is now.
    assert await env.owner.svc.withdraw_pending() == 0
    assert conns.withdrawals == [(SPACE_ID, "conn-1", channel_id)]
    monkeypatch.undo()
    # The server is back (its reconnect asks at once).
    assert await env.owner.svc.withdraw_pending(force=True) == 1
    assert await repo.get(channel_id) is None
    assert conns.withdrawals == []
    assert conns.seeds == {}


async def test_a_retire_keeps_an_earlier_pending_withdrawal_signable(env, monkeypatch):
    """A server the owner had already dropped still owes its unregister when
    the key rotates: the retire stamps that row with the channel seed too."""
    _choose(env, env.owner, _own(env, env.owner))
    channel_id = await _channel_ready(env)
    conns = env.owner.svc._conn_repo
    conns.withdrawals.append((SPACE_ID, "conn-1", channel_id))

    async def down(*_a, **_k):
        return chan_mod.PublishOutcome.transient()

    monkeypatch.setattr(GfsChannelService, "_post", down)
    _choose(env, env.owner)  # the owner's list no longer names the server
    assert await env.owner.svc.retire(SPACE_ID)
    assert conns.withdrawals == [(SPACE_ID, "conn-1", channel_id)]
    _swap_authority_seed(env.owner)
    monkeypatch.undo()
    assert await env.owner.svc.withdraw_pending(force=True) == 1
    assert await env.app[gfs_channel_repo_key].get(channel_id) is None


async def test_a_retire_with_an_unreachable_chosen_server_is_recorded(env):
    """The chosen server cannot even be probed right now (suspended): the
    retire still records what it owes."""
    _choose(env, env.owner, _own(env, env.owner))
    channel_id = await _channel_ready(env)
    conns = env.owner.svc._conn_repo
    conns.conn = replace(conns.conn, status="suspended")
    assert await env.owner.svc.retire(SPACE_ID)
    assert conns.withdrawals == [(SPACE_ID, "conn-1", channel_id)]
    _swap_authority_seed(env.owner)
    conns.conn = replace(conns.conn, status="active")
    assert await env.owner.svc.withdraw_pending() == 1
    assert conns.withdrawals == []


# ── The rotating admin's seat is renewed on the member path ──────────────


def _trace(monkeypatch, *nodes: _Node) -> dict[str, list[str]]:
    """What each node's channel service does about its seat, in order:
    every grant it accepts and every seat it takes (by content epoch)."""
    seen: dict[str, list[str]] = {n.h.instance_id: [] for n in nodes}
    by_svc = {id(n.svc): n.h.instance_id for n in nodes}
    real_accept = GfsChannelService.accept_grant
    real_subscribe = GfsChannelService.subscribe

    async def accept_spy(self, space_id, raw):
        if id(self) in by_svc:
            seen[by_svc[id(self)]].append(f"accept:{raw['epoch']}")
        return await real_accept(self, space_id, raw)

    async def subscribe_spy(self, space_id, **kw):
        if id(self) in by_svc:
            grant = await self.current_grant(space_id)
            seen[by_svc[id(self)]].append(
                f"subscribe:{grant.epoch if grant is not None else None}"
            )
        return await real_subscribe(self, space_id, **kw)

    monkeypatch.setattr(GfsChannelService, "accept_grant", accept_spy)
    monkeypatch.setattr(GfsChannelService, "subscribe", subscribe_spy)
    return seen


async def _admin_rotates(env, monkeypatch) -> tuple[str, dict[str, list[str]]]:
    """``other`` is a seated delegated admin, ``member`` a seated plain
    member. ``other`` rotates the content key to epoch 4 and its notice
    lands — the rekey has NOT gone out yet. Returns the channel id and the
    seat trace of both from here on."""
    monkeypatch.setattr(gfs_domain, "CHANNEL_EPOCH_STEP_INTERVAL_S", 0)
    await _delegated_admin(env)
    await _hand_grants(env, env.member)
    env.other.remote.seats.add((SPACE_ID, env.member.h.instance_id))
    env.other.certs.pks[env.member.h.instance_id] = env.member.h.pk
    trace = _trace(monkeypatch, env.other, env.member)
    env.other.keys.epoch = 4
    await env.other.svc.on_rotation(SPACE_ID)
    await env.other.svc.wait_idle()
    return env.other.spaces.channels[SPACE_ID][0], trace


async def _seats_on(env, channel_id: str, epoch: int) -> list[str]:
    """The households whose seat on the server carries a pass for *epoch*."""
    return sorted(
        await env.app[gfs_channel_repo_key].list_targets(
            channel_id, {_wire(env, channel_id, epoch)}
        )
    )


def _frame(env, channel_id: str, epoch: int) -> dict:
    return {
        "type": "relay",
        "channel_id": channel_id,
        "event_type": "space_item",
        "epoch": _wire(env, channel_id, epoch),
        "payload": "eA",
    }


@pytest.mark.security
async def test_the_rotating_admin_renews_its_seat_on_the_rekey_like_a_member(
    env, monkeypatch
):
    """A connection server must not tell the household that rotated the
    content key by WHEN its seat is renewed. Every member renews when the
    rekey reaches it (``accept_grant``); the rotating admin has no rekey to
    receive, so it used to renew at a moment of its own. It now takes its
    grant when its rekey went out — the same trigger — through the very
    same ``accept_grant``: nothing after its own notice, nothing on a
    frame, no path of its own."""
    channel_id, trace = await _admin_rotates(env, monkeypatch)
    admin, member = env.other.h.instance_id, env.member.h.instance_id
    # The server holds the new epoch and nobody sits on it: the rotating
    # admin did not renew after its own notice …
    assert (await env.app[gfs_channel_repo_key].get(channel_id)).epoch == _wire(
        env, channel_id, 4
    )
    assert await _seats_on(env, channel_id, 4) == []
    assert trace[admin] == []
    # … nor on an item that comes by while its rekey is still going out (a
    # member that already holds it posts). The item itself is not lost: it
    # is read with the grant the admin holds.
    await env.other.svc.handle_frame(_frame(env, channel_id, 4))
    await env.other.svc.wait_idle()
    assert trace[admin] == []
    assert env.other.inbound.items[-1] == (SPACE_ID, 4, "eA")
    # The rekey: the member applies its copy, the rotator the one it could
    # not send itself.
    env.member.keys.epoch = 4
    grant = await env.other.svc.grant_for_peer(SPACE_ID, member, epoch=4)
    assert await env.member.svc.accept_grant(SPACE_ID, grant)
    await env.member.svc.wait_idle()
    assert await env.other.svc.on_rekey_sent(SPACE_ID)
    await env.other.svc.wait_idle()
    # Same steps, same order, same code: accept the grant, take the seat.
    assert trace[admin] == trace[member] == ["accept:4", "subscribe:4"]
    assert await _seats_on(env, channel_id, 4) == sorted([admin, member])
    # Same shape as the grant the owner gave it before.
    before = await env.other.svc.own_grant(SPACE_ID, 3)
    now = await env.other.svc.current_grant(SPACE_ID)
    assert before is not None and now is not None and now.channel_pass is not None
    assert (now.channel_id, now.gfs_ids) == (before.channel_id, before.gfs_ids)
    assert (now.writer_key is None) == (before.writer_key is None)
    # Once: a second call renews nothing.
    assert not await env.other.svc.on_rekey_sent(SPACE_ID)
    assert trace[admin] == ["accept:4", "subscribe:4"]


@pytest.mark.security
async def test_a_rotating_admin_that_missed_it_renews_on_its_next_reconnect(
    env, monkeypatch
):
    """It stopped between its notice and its rekey: the seat is renewed
    when every household re-takes its seats — the next reconnect."""
    channel_id, trace = await _admin_rotates(env, monkeypatch)
    await env.other.svc.heal("conn-1")
    await env.other.svc.wait_idle()
    assert await _seats_on(env, channel_id, 4) == [env.other.h.instance_id]
    assert trace[env.other.h.instance_id][0] == "accept:4"


async def test_no_self_grant_for_the_owner_or_a_member_without_the_seed(env):
    channel_id = await _channel_ready(env)
    await _hand_grants(env, env.member)
    env.owner.keys.epoch = 4
    env.member.keys.epoch = 4
    for node in (env.owner, env.member):
        await node.svc.on_rotation(SPACE_ID)
        assert not await node.svc.on_rekey_sent(SPACE_ID)
        await node.svc.handle_frame(_frame(env, channel_id, 4))
        await node.svc.heal("conn-1")
    assert env.owner.keys.grants == {}
    assert await env.member.svc.current_grant(SPACE_ID) is None


async def test_a_seed_holder_that_was_never_seated_grants_itself_nothing(env):
    """It renews what it holds; it never takes a seat nobody gave it."""
    channel_id = await _channel_ready(env)
    env.other.spaces.seeds[SPACE_ID] = env.space_seed
    env.other.keys.epoch = 4
    await env.other.svc.on_rotation(SPACE_ID)
    assert not await env.other.svc.on_rekey_sent(SPACE_ID)
    await env.other.svc.handle_frame(_frame(env, channel_id, 4))
    await env.other.svc.heal("conn-1")
    assert env.other.keys.grants == {}


async def test_a_retire_records_a_suspended_server_a_restart_forgot(env):
    """Nothing in memory says the channel lives there (a restart), and the
    connection is suspended: the owner's list still names it, so the retire
    is recorded — or the gate on new seed shares would see nothing owed."""
    _choose(env, env.owner, _own(env, env.owner))
    channel_id = await _channel_ready(env)
    env.owner.svc._registered.clear()
    conns = env.owner.svc._conn_repo
    conns.conn = replace(conns.conn, status="suspended")
    assert await env.owner.svc.retire(SPACE_ID)
    assert conns.withdrawals == [(SPACE_ID, "conn-1", channel_id)]
    assert (SPACE_ID, "conn-1", channel_id) in conns.seeds


async def test_a_refused_retire_is_never_given_up_and_backs_off(env, monkeypatch):
    """A 403 (clock skew, a stale server key) is not a confirmation, and a
    channel that may still be open must keep blocking new seed shares: the
    row and its seed stay for good. Each failed attempt — refused or
    unreachable alike — doubles the wait before the next, so a server that
    never confirms costs a few requests a day; a reconnect asks at once."""
    clock = [1000.0]
    monkeypatch.setattr(chan_mod, "_monotonic", lambda: clock[0])
    _choose(env, env.owner, _own(env, env.owner))
    channel_id = await _channel_ready(env)
    conns = env.owner.svc._conn_repo
    repo = env.app[gfs_channel_repo_key]
    asked: list[float] = []
    outcome = [chan_mod.PublishOutcome.permanent()]

    async def answer(*_a, **_k):
        asked.append(clock[0])
        return outcome[0]

    monkeypatch.setattr(GfsChannelService, "_post", answer)
    assert await env.owner.svc.retire(SPACE_ID)
    row = (SPACE_ID, "conn-1", channel_id)
    assert conns.withdrawals == [row] and row in conns.seeds
    assert len(asked) == 1
    for _ in range(20):  # twenty retry passes inside the first wait
        assert await env.owner.svc.withdraw_pending() == 0
    assert len(asked) == 1
    clock[0] += chan_mod.RETIRE_RETRY_MIN_S
    outcome[0] = chan_mod.PublishOutcome.transient()
    assert await env.owner.svc.withdraw_pending() == 0
    assert len(asked) == 2
    clock[0] += chan_mod.RETIRE_RETRY_MIN_S  # the wait doubled
    assert await env.owner.svc.withdraw_pending() == 0
    assert len(asked) == 2
    clock[0] += 400 * 24 * 3600.0  # over a year later: still owed
    assert await env.owner.svc.withdraw_pending() == 0
    assert len(asked) == 3
    assert conns.withdrawals == [row] and row in conns.seeds
    # The reconnect heal does not wait.
    monkeypatch.undo()
    await env.owner.svc.heal("conn-1")
    assert await repo.get(channel_id) is None
    assert conns.withdrawals == []


async def test_a_seed_that_does_not_unwrap_keeps_the_row_owed(env, caplog):
    """The stored channel seed is unreadable (another KEK, a damaged row):
    the unregister cannot be signed, but the channel may still be open —
    the row stays, loudly, instead of being forgotten."""
    _choose(env, env.owner, _own(env, env.owner))
    channel_id = await _channel_ready(env)
    conns = env.owner.svc._conn_repo
    conns.conn = replace(conns.conn, status="suspended")
    assert await env.owner.svc.retire(SPACE_ID)
    _swap_authority_seed(env.owner)
    conns.conn = replace(conns.conn, status="active")
    conns.unreadable = True
    with caplog.at_level("WARNING"):
        assert await env.owner.svc.withdraw_pending() == 0
    assert conns.withdrawals == [(SPACE_ID, "conn-1", channel_id)]
    assert "cannot be read" in caplog.text


async def test_a_retire_records_no_seed_that_is_not_the_channels(env):
    """The stored channel key is not the one our seed derives (the seed
    changed under us): a derived seed would sign nothing there, so none is
    recorded."""
    _choose(env, env.owner, _own(env, env.owner))
    channel_id = await _channel_ready(env)
    conns = env.owner.svc._conn_repo
    env.owner.spaces.channels[SPACE_ID] = (channel_id, "00" * 32)
    assert await env.owner.svc.retire(SPACE_ID)
    assert conns.seeds == {}


# ── v_96: global spaces use the channel for members and followers ────────


def _go_global(env) -> None:
    """Turn the fixture space into a GLOBAL one (no ``private_gfs``: a
    global space's channel needs no option) on every household, and lift
    every household to v_96."""
    space = replace(env.space, space_type=SpaceType.GLOBAL, features=SpaceFeatures())
    env.space = space
    for node in (env.owner, env.member, env.other):
        node.spaces.spaces[SPACE_ID] = space
        node.federation.versions.update(
            {n.h.instance_id: 96 for n in (env.owner, env.member, env.other)}
        )


@pytest.mark.security
async def test_a_global_space_gets_a_channel_only_where_subscriber_seats_is_proved(
    env,
):
    _go_global(env)
    env.owner.gfs.seats = False
    assert await env.owner.svc.reconcile(SPACE_ID) == "none"
    assert SPACE_ID not in env.owner.spaces.channels
    env.owner.gfs.seats = True
    assert await env.owner.svc.reconcile(SPACE_ID) == "created"


async def test_a_global_space_needs_no_private_gfs_option(env):
    _go_global(env)
    assert not env.space.features.private_gfs
    assert await env.owner.svc.eligible(env.space)


@pytest.mark.security
async def test_a_global_space_leaving_the_tier_unregisters_its_channel(env):
    _go_global(env)
    channel_id = await _channel_ready(env)
    for node in (env.owner, env.member, env.other):
        node.spaces.spaces[SPACE_ID] = replace(env.space, space_type=SpaceType.PUBLIC)
    assert await env.owner.svc.on_servers_changed(SPACE_ID) == set()
    assert SPACE_ID not in env.owner.spaces.channels
    assert await env.app[gfs_channel_repo_key].get(channel_id) is None


@pytest.mark.security
async def test_global_grants_go_to_members_and_followers_alike(env):
    """A writer gets the pass and the channel writer key; a follower that
    may not comment or react (no cert) the pass only — per household (its
    pass is bound to its own key, Q2: no shared reader pass)."""
    _go_global(env)
    await _channel_ready(env)
    writer = await env.owner.svc.grant_for_peer(SPACE_ID, env.other.h.instance_id)
    assert "channel_pass" in writer and "writer_key" in writer
    env.owner.certs.scopes[env.member.h.instance_id] = None  # a plain follower
    follower = await env.owner.svc.grant_for_peer(SPACE_ID, env.member.h.instance_id)
    assert "channel_pass" in follower and "writer_key" not in follower
    # Not only link-joined households: a paired one is seated too.
    env.owner.fed_repo.rows[env.member.h.instance_id] = SimpleNamespace(
        source=InstanceSource.MANUAL
    )
    again = await env.owner.svc.grant_for_peer(SPACE_ID, env.member.h.instance_id)
    assert "channel_pass" in again


@pytest.mark.security
async def test_no_global_grant_below_v96(env):
    """An older household maps no channel frame to a global space: it gets
    no grant and keeps the federation path (the v_51 fallback)."""
    _go_global(env)
    await _channel_ready(env)
    env.owner.federation.versions[env.other.h.instance_id] = 95
    assert await env.owner.svc.grant_for_peer(SPACE_ID, env.other.h.instance_id) is None


@pytest.mark.security
async def test_a_global_item_reaches_every_seat_once_and_never_the_owner(env):
    _go_global(env)
    channel_id = await _channel_ready(env)
    env.owner.certs.scopes[env.member.h.instance_id] = None  # the follower
    await _hand_grants(env, env.member, env.other)
    repo = env.app[gfs_channel_repo_key]
    assert await repo.has_subscription(channel_id, env.member.h.instance_id)
    assert not await repo.has_subscription(channel_id, env.owner.h.instance_id)
    # The follower holds no writer key: it publishes nothing.
    assert await env.member.svc.plan(SPACE_ID) == []
    targets = await env.other.svc.plan(SPACE_ID)
    accepted = await env.other.svc.publish_sealed(SPACE_ID, 3, "Y2lwaGVy", targets)
    assert len(accepted) == 1
    queued = await _queued(env, env.member)
    assert len(queued) == 1
    await env.member.svc.handle_frame({"type": "relay", **queued[0].sealed})
    assert env.member.inbound.items == [(SPACE_ID, 3, "Y2lwaGVy")]
    assert await _queued(env, env.owner) == []


@pytest.mark.security
async def test_the_owner_publishes_into_its_own_global_channel(env):
    """Q4: the owner publishes its own items and the authority items into
    its channel, with a grant it derives from the seed — never stored.
    Since v_97 (owner sign-off 3) it also takes a seat with a pass it
    issues itself."""
    _go_global(env)
    await _channel_ready(env)
    await _hand_grants(env, env.member)
    assert await env.owner.svc.current_grant(SPACE_ID) is None
    assert await env.owner.svc.publish_current(SPACE_ID, 3, "b3duZXI") == 1
    queued = await _queued(env, env.member)
    assert [q.sealed["payload"] for q in queued] == ["b3duZXI"]
    assert await env.owner.svc.subscribe(SPACE_ID) == 1


async def test_a_member_drops_its_channel_when_the_space_leaves_global(env):
    _go_global(env)
    await _channel_ready(env)
    await _hand_grants(env, env.member)
    assert SPACE_ID in env.member.spaces.channels
    env.member.spaces.spaces[SPACE_ID] = replace(env.space, space_type=SpaceType.PUBLIC)
    bus = EventBus()
    env.member.svc.wire(bus)
    await bus.publish(SpaceFeaturesApplied(space_id=SPACE_ID))
    await env.member.svc.wait_idle()
    assert SPACE_ID not in env.member.spaces.channels


@pytest.mark.security
async def test_the_owner_still_publishes_after_a_restart_before_heal(env):
    """The owner's publish-only grant names the chosen capable servers when
    this process has not re-registered the channel yet — its items are not
    dropped in that window."""
    _go_global(env)
    await _channel_ready(env)
    await _hand_grants(env, env.member)
    env.owner.svc._registered.clear()  # a fresh process
    assert [t.id for t in await env.owner.svc.plan(SPACE_ID)] == ["conn-1"]
    assert await env.owner.svc.publish_current(SPACE_ID, 3, "cmVzdGFydA") == 1


@pytest.mark.security
async def test_the_owner_still_issues_grants_after_a_restart_before_heal(env):
    """P5 (v_96): an owner rekey right after a restart — before this process
    re-registered the channel (the GFS unreachable) — still issues each
    seat a grant naming the chosen capable servers, the same fallback the
    owner's publish-only grant takes; with none, a member or follower would
    drop its seat (``drop_stale``) and read nothing."""
    _go_global(env)
    await _channel_ready(env)
    before = await env.owner.svc.grant_for_peer(SPACE_ID, env.member.h.instance_id)
    assert before is not None
    env.owner.svc._registered.clear()  # a fresh process
    grant = await env.owner.svc.grant_for_peer(SPACE_ID, env.member.h.instance_id)
    assert grant is not None
    assert grant["gfs_ids"] == before["gfs_ids"]
    assert await env.member.svc.accept_grant(SPACE_ID, grant)


async def test_a_global_grant_takes_its_seat_once_the_config_says_global(env):
    """A grant that arrived before the tier change seats us when the
    config is applied (no wait for the next reconnect)."""
    _go_global(env)
    channel_id = await _channel_ready(env)
    await _hand_grants(env, env.member)
    repo = env.app[gfs_channel_repo_key]
    await repo.remove_subscriber(channel_id, env.member.h.instance_id)
    env.member.svc._seated.clear()  # the seat came with a grant, not taken yet
    bus = EventBus()
    env.member.svc.wire(bus)
    await bus.publish(SpaceFeaturesApplied(space_id=SPACE_ID))
    await env.member.svc.wait_idle()
    assert await repo.has_subscription(channel_id, env.member.h.instance_id)


@pytest.mark.security
async def test_a_global_config_change_does_not_resubscribe_a_seated_household(env):
    """Every applied config change of a global space reaches every follower
    household: one that already took its seat sends nothing."""
    _go_global(env)
    channel_id = await _channel_ready(env)
    await _hand_grants(env, env.member)
    repo = env.app[gfs_channel_repo_key]
    await repo.remove_subscriber(channel_id, env.member.h.instance_id)
    bus = EventBus()
    env.member.svc.wire(bus)
    await bus.publish(SpaceFeaturesApplied(space_id=SPACE_ID))
    await env.member.svc.wait_idle()
    assert not await repo.has_subscription(channel_id, env.member.h.instance_id)


async def test_a_waiting_space_does_not_hold_back_another_spaces_first_send(
    env, monkeypatch
):
    """A space's item waiting in the retry queue for a GFS (its epoch notice
    hit the one-epoch-a-minute bound) holds back only that space's later
    items there; another space's first send to the same GFS goes at once —
    a new channel's first epoch notice must not wait a minute behind it."""
    svc = env.other.svc
    conn = svc._conn_repo.conn
    sent: list[str] = []

    async def _send(_self, c, item):
        sent.append(item.space_id)
        return chan_mod.PublishOutcome.delivered()

    monkeypatch.setattr(type(svc), "_send", _send)

    def _item(space_id):
        return chan_mod.GfsPublish(
            space_id=space_id, event_type=chan_mod._KIND_NOTICE, payload={"epoch": 1}
        )

    assert svc._retry.enqueue(conn.id, _item("sp-waiting"))
    assert await svc._first_attempt(conn, _item("sp-new"))
    assert sent == ["sp-new"]
    # The waiting space's next item still queues behind its head.
    assert not await svc._first_attempt(conn, _item("sp-waiting"))
    assert sent == ["sp-new"]


async def test_a_subscribe_the_gfs_says_not_yet_to_is_retried_until_seated(
    env, monkeypatch
):
    """The owner rotated again while its notice waits out the step bound: a
    member's subscribe with the new pass gets 429 + Retry-After (not yet).
    It goes into the retry queue like a notice — never a 403 given up on —
    and takes the seat when retried; a replay whose grant moved on is
    dropped (the newer grant subscribes itself)."""
    await _channel_ready(env)
    await _hand_grants(env, env.other)
    svc = env.other.svc
    real = GfsChannelService._post
    answers = [chan_mod.PublishOutcome.transient(30.0)]

    async def not_yet(self, client, url, body, conn, **kw):
        if url.endswith("/subscribe") and answers:
            return answers.pop()
        return await real(self, client, url, body, conn, **kw)

    monkeypatch.setattr(GfsChannelService, "_post", not_yet)
    conn = (await svc._capable())[0]
    assert await svc.subscribe(SPACE_ID) == 0
    assert svc._retry.pending(conn.id, SPACE_ID)
    grant = await svc.current_grant(SPACE_ID)
    item = chan_mod.GfsPublish(
        space_id=SPACE_ID,
        event_type=chan_mod._KIND_SUBSCRIBE,
        payload={"channel_id": grant.channel_id, "epoch": grant.epoch},
    )
    # The retry (what the queue sends when due) takes the seat.
    assert (await svc._retry_send(conn.id, item)).kind == "delivered"
    assert (SPACE_ID, grant.channel_id, grant.epoch) in svc._seated
    # A replay for a grant that is no longer current has nothing left to
    # send: done (no refusal WARNING), and it seats nothing.
    svc._seated.clear()
    stale = replace(item, payload={"channel_id": grant.channel_id, "epoch": 1})
    assert (await svc._retry_send(conn.id, stale)).kind == "delivered"
    assert not svc._seated


async def test_a_household_removed_from_the_space_takes_no_seat(env, monkeypatch):
    """Removed at a rotation (no person of ours holds a seat any more), a
    household still holding its last grant must not keep asking the
    channel's servers for a seat (on every reconnect): no POST at all."""
    await _channel_ready(env)
    await _hand_grants(env, env.other)
    posts: list[str] = []
    real = GfsChannelService._post

    async def spy(self, client, url, body, conn, **kw):
        posts.append(url)
        return await real(self, client, url, body, conn, **kw)

    monkeypatch.setattr(GfsChannelService, "_post", spy)
    env.other.spaces.unseated.add(SPACE_ID)
    assert await env.other.svc.subscribe(SPACE_ID) == 0
    assert not [u for u in posts if u.endswith("/subscribe")]
    conn = (await env.other.svc._capable())[0]
    assert not env.other.svc._retry.pending(conn.id, SPACE_ID)


async def test_a_refusal_of_a_grant_superseded_meanwhile_is_done_not_a_warning(
    env, monkeypatch, caplog
):
    """The server refused the seat (its epoch closed) and by the answer our
    grant has moved on: nothing is wrong — the newer grant subscribes
    itself. Done, at INFO; the same refusal of a still-current grant stays
    a WARNING (a real fault)."""
    await _channel_ready(env)
    await _hand_grants(env, env.other)
    svc = env.other.svc
    conn = (await svc._capable())[0]
    grant = await svc.current_grant(SPACE_ID)
    item = {"channel_id": grant.channel_id, "epoch": grant.epoch}
    moved = replace(grant, epoch=grant.epoch + 1)

    async def refused(self, client, url, body, conn, **kw):
        return chan_mod.PublishOutcome.permanent()

    real_grant = GfsChannelService.current_grant
    calls = {"n": 0}

    async def grant_seq(self, space_id):
        calls["n"] += 1
        return grant if calls["n"] == 1 else moved

    monkeypatch.setattr(GfsChannelService, "_post", refused)
    monkeypatch.setattr(GfsChannelService, "current_grant", grant_seq)
    with caplog.at_level(logging.INFO):
        outcome = await svc._post_subscribe(conn, SPACE_ID, item)
    assert outcome.kind == "delivered"
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]
    # Still current at the answer: a permanent refusal, as before.
    monkeypatch.setattr(GfsChannelService, "current_grant", real_grant)
    caplog.clear()
    with caplog.at_level(logging.INFO):
        assert (await svc._post_subscribe(conn, SPACE_ID, item)).kind == "permanent"
    assert "refused our seat for space" in caplog.text
    assert [r for r in caplog.records if r.levelno == logging.WARNING]


async def test_a_fresh_channel_is_announced_at_once_not_behind_the_old_ones_notice(
    env,
):
    """The owner's notice for the OLD channel waits in the retry queue (the
    GFS answered 429: one epoch a minute); then the authority rotates and a
    fresh channel starts. Its FIRST notice (no step bound) must land at
    once — not a minute behind the stale one (forever if the owner goes
    away: the queue is in memory), or its first notice comes from a later
    rotation, closing every pass of the epoch the grants carry. The stale
    notice resolves with nothing sent (its channel was replaced)."""
    old = await _channel_ready(env)
    svc = env.owner.svc
    conn = (await svc._capable())[0]
    stale = chan_mod.GfsPublish(
        space_id=SPACE_ID,
        event_type=chan_mod._KIND_NOTICE,
        payload={"channel_id": old, "epoch": 2},
    )
    assert svc._retry.enqueue(conn.id, stale, retry_after_s=60.0)
    assert await svc.reconcile(SPACE_ID, fresh=True) == "created"
    fresh = env.owner.spaces.channels[SPACE_ID][0]
    assert fresh != old
    await svc.announce_epoch(SPACE_ID)  # queued behind the stale one
    env.owner.gfs.sent = []
    await svc._retry._run_due()  # due NOW (expedited), not in a minute
    row = await env.app[gfs_channel_repo_key].get(fresh)
    assert row is not None and row.epoch == _wire(env, fresh)
    assert not svc._retry.pending(conn.id, SPACE_ID)


async def test_a_notice_of_a_replaced_channel_sends_nothing(env):
    old = await _channel_ready(env)
    svc = env.owner.svc
    conn = (await svc._capable())[0]
    assert await svc.reconcile(SPACE_ID, fresh=True) == "created"
    stale = chan_mod.GfsPublish(
        space_id=SPACE_ID,
        event_type=chan_mod._KIND_NOTICE,
        payload={"channel_id": old, "epoch": 2},
    )
    env.owner.gfs.sent = []
    assert (await svc._retry_send(conn.id, stale)).kind == "delivered"
    assert env.owner.gfs.sent == []


# ── v_97: one attempt for the durable item queue ─────────────────────────


def _queued_row(gfs_id: str, *, epoch: int = 3, payload: str = "cXVldWVk"):
    return QueuedSpaceItem(
        item_id="i1",
        gfs_id=gfs_id,
        space_id=SPACE_ID,
        epoch=epoch,
        ring_class="durable",
        event_type="space_chat_message_created",
        author_user_id="anna",
        payload=payload,
        next_attempt_at="",
        created_at="",
    )


async def test_the_durable_queue_delivers_one_attempt_through_the_channel(env):
    await _channel_ready(env)
    await _hand_grants(env, env.member, env.other)
    assert await env.other.svc.planned_gfs_ids(SPACE_ID) == ["conn-1"]
    outcome = await env.other.svc.deliver_item(_queued_row("conn-1"))
    assert outcome.kind == "delivered"
    # In the channel's ring — never queued per offline seat (M6: a ring
    # household fetches it, a v_96 one gets the publisher's legacy event).
    assert await _queued(env, env.member) == []
    channel_id = env.owner.spaces.channels[SPACE_ID][0]
    [item] = await env.app[gfs_channel_ring_repo_key].fetch(
        channel_id, after_seq=0, max_items=10, max_bytes=1 << 20
    )
    assert item.payload == "cXVldWVk"


async def test_the_durable_queue_hears_gone_for_a_server_that_no_longer_serves(env):
    await _channel_ready(env)
    await _hand_grants(env, env.other)
    assert (
        await env.other.svc.deliver_item(_queued_row("no-such-conn"))
    ).kind == "gone"
    # A space with no channel here any more: gone too (and no plan).
    env.other.spaces.spaces.pop(SPACE_ID)
    assert (await env.other.svc.deliver_item(_queued_row("conn-1"))).kind == "gone"
    assert await env.other.svc.planned_gfs_ids(SPACE_ID) is None


async def test_the_durable_queue_hears_gone_for_an_unnamed_listing_target(env):
    await _channel_ready(env)
    await _hand_grants(env, env.other)
    stranger = _unconnected(env, env.other, gfs_instance_id="gfs-not-named")
    env.other.gfs.targets = [env.other.svc._conn_repo.conn, stranger]
    assert (await env.other.svc.deliver_item(_queued_row(stranger.id))).kind == "gone"


async def test_the_durable_queue_hears_stale_without_a_grant_for_the_epoch(env):
    await _channel_ready(env)
    await _hand_grants(env, env.other)
    outcome = await env.other.svc.deliver_item(_queued_row("conn-1", epoch=99))
    assert outcome.kind == "stale"


async def test_the_durable_queue_waits_for_a_connection_not_active(env):
    await _channel_ready(env)
    await _hand_grants(env, env.other)
    conn = env.other.svc._conn_repo.conn
    env.other.svc._conn_repo.conn = replace(conn, status="pending")
    assert (await env.other.svc.deliver_item(_queued_row("conn-1"))).kind == "transient"


@pytest.mark.security
async def test_the_durable_queue_waits_while_the_capability_is_unknown(env):
    """A restart while the GFS is down: a cold capability cache is no
    verdict — the item waits, never dropped as "gone"."""
    await _channel_ready(env)
    await _hand_grants(env, env.other)
    conn = env.other.svc._conn_repo.conn
    env.other.gfs.incapable = {conn.id}
    env.other.gfs.unknown = {conn.id}
    assert (await env.other.svc.deliver_item(_queued_row(conn.id))).kind == "transient"
    env.other.gfs.unknown = set()
    assert (await env.other.svc.deliver_item(_queued_row(conn.id))).kind == "gone"


# ── F6: an item at an epoch the GFS has not keyed yet waits, never fails ──


class _Outbox:
    """The item queue's side of the hold: which GFSs were made due."""

    def __init__(self) -> None:
        self.expedited: list[tuple[str, str | None]] = []

    async def expedite(self, gfs_id: str, *, space_id: str | None = None) -> None:
        self.expedited.append((gfs_id, space_id))


def _gfs_clock(env, seconds: int) -> None:
    """Move the GFS's clock *seconds* ahead (its one-epoch-a-minute step)."""
    base = time.time()
    env.app[gfs_channel_service_key]._clock = lambda: base + seconds


async def _rotate_while_the_notice_waits(env, epoch: int = 4) -> GfsConnection:
    """The owner rotates to *epoch* a moment after the channel's notice for
    the previous one: the GFS answers the new notice 429 (one epoch a
    minute), so it waits in the owner's retry queue while every member
    already holds its grant for the new epoch."""
    await _channel_ready(env)
    for node in (env.owner, env.other):
        node.keys.epoch = epoch
    assert await env.owner.svc.announce_epoch(SPACE_ID) == 0
    conn = (await env.owner.svc._capable())[0]
    assert env.owner.svc._retry.pending(conn.id, SPACE_ID)
    await _hand_grants(env, env.other)
    return conn


async def test_f6_a_members_item_right_after_a_rotation_is_taken(env):
    """F6 (the GFS demo, 2 of 2 runs): right after a rotation, items at the
    new epoch reached the GFS while the owner's notice for it waited out
    the one-epoch-a-minute step (429); nothing was pinned for that epoch,
    the GFS refused them for good and 25 items were "unsent". The 429'd
    notice is verified, so the GFS now pins the next epoch's writer key at
    once: the member's item is taken, and the notice itself still lands
    from the retry queue."""
    conn = await _rotate_while_the_notice_waits(env)
    outcome = await env.other.svc.deliver_item(_queued_row("conn-1", epoch=4))
    assert outcome.kind == "delivered"
    # The notice's retry lands a minute later (the GFS step bound).
    _gfs_clock(env, 61)
    env.owner.svc._retry.expedite(SPACE_ID)
    await env.owner.svc._retry._run_due()
    assert not env.owner.svc._retry.pending(conn.id, SPACE_ID)
    channel_id = env.owner.spaces.channels[SPACE_ID][0]
    row = await env.app[gfs_channel_repo_key].get(channel_id)
    assert row.epoch == _wire(env, channel_id, 4)


async def test_f6_the_queue_holds_a_spaces_items_while_its_notice_waits(env):
    """The seed holder's own items wait behind its space's pending notice on
    that GFS — the hold every other publish respects — without a POST; when
    that space's retries drain, the item queue is told to go at once."""
    conn = await _rotate_while_the_notice_waits(env)
    svc = env.owner.svc
    outbox = _Outbox()
    svc.attach_item_outbox(outbox)
    posts: list[str] = []
    real = GfsChannelService._post

    async def spy(self, client, url, body, conn, **kw):
        posts.append(url)
        return await real(self, client, url, body, conn, **kw)

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(GfsChannelService, "_post", spy)
        outcome = await svc.deliver_item(_queued_row(conn.id, epoch=4))
    assert outcome.kind == "transient"
    assert posts == []
    _gfs_clock(env, 61)
    svc._retry.expedite(SPACE_ID)
    await svc._retry._run_due()
    # Only that space's rows on that GFS: another space keeps its wait.
    assert outbox.expedited == [(conn.id, SPACE_ID)]
    assert (await svc.deliver_item(_queued_row(conn.id, epoch=4))).kind == "delivered"


@pytest.mark.security
async def test_f6_a_refusal_at_an_epoch_the_channel_passed_stays_final(env):
    """Only "not yet" waits: an item at an epoch the channel moved past
    (its writer key no longer pinned) is refused for good — its author is
    told, never retried in a loop."""
    channel_id = await _channel_ready(env)
    await _hand_grants(env, env.other)
    repo = env.app[gfs_channel_repo_key]
    for step, epoch in ((61, 4), (122, 5)):
        _gfs_clock(env, step)
        env.owner.keys.epoch = epoch
        assert await env.owner.svc.announce_epoch(SPACE_ID) == 1
    row = await repo.get(channel_id)
    assert row.epoch == _wire(env, channel_id, 5)
    outcome = await env.other.svc.deliver_item(_queued_row("conn-1", epoch=3))
    assert outcome.kind == "permanent"


class _FragmentClient(StreamFromVerbs):
    """A delivered POST whose JSON answer arrives in network fragments."""

    def __init__(self, parts: list[bytes]) -> None:
        self._parts = parts

    def post(self, *_a, **_kw) -> _FragmentedAnswer:
        return _FragmentedAnswer(self._parts)


class _FragmentedAnswer(FakeResponse):
    def __init__(self, parts: list[bytes]) -> None:
        super().__init__(200, content=b"".join(parts))
        self._parts = list(parts)

    async def iter_bytes(self):
        for part in self._parts:
            yield part


def _conn() -> GfsConnection:
    return GfsConnection(
        id="conn-1",
        gfs_instance_id=GFS_ID,
        display_name="GFS",
        public_key=_FIXTURE_KEY,
        inbox_url="http://gfs.test",
        status="active",
        paired_at="2026-10-04T00:00:00+00:00",
    )


async def test_a_seat_answer_in_fragments_is_read_to_its_end(env):
    """Round-4 I4: the subscribe answer (the ring head that seeds a new
    seat's cursor) split over several network fragments is still read
    whole — not parsed from the first fragment and dropped."""
    body = b'{"head_seq": 7, "ring_id": "rrrrrrrrrrrrrrrrrrrrrr"}'
    answer: list[dict] = []
    outcome = await env.owner.svc._post(
        _FragmentClient([body[:5], body[5:17], body[17:]]),  # type: ignore[arg-type]
        "http://gfs.test/gfs/channel/subscribe",
        {},
        _conn(),
        answer=answer,
    )
    assert outcome.kind == "delivered"
    assert answer == [{"head_seq": 7, "ring_id": "r" * 22}]


async def test_a_seat_answer_past_the_cap_is_dropped(env):
    body = b'{"head_seq": 7, "pad": "' + b"x" * 5000 + b'"}'
    answer: list[dict] = []
    outcome = await env.owner.svc._post(
        _FragmentClient([body[:3000], body[3000:]]),  # type: ignore[arg-type]
        "http://gfs.test/gfs/channel/subscribe",
        {},
        _conn(),
        answer=answer,
    )
    assert outcome.kind == "delivered"
    assert answer == []
