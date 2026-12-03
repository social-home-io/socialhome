"""Unit tests for :class:`SpaceSyncScheduler`."""

from __future__ import annotations

import asyncio
import dataclasses
import json
import logging
import time
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from socialhome.domain.events import (
    PairingConfirmed,
    SpaceAuthorityEchoDue,
    SpaceInviterReproofDue,
    SpaceMemberJoined,
    SpaceSyncComplete,
    SpaceSyncDeferred,
)
from socialhome.domain.federation import (
    FederationEventType,
    InstanceSource,
    PairingStatus,
)
from socialhome.domain.space import (
    JoinMode,
    Space,
    SpaceFeatures,
    SpaceMember,
    SpaceRole,
    SpaceType,
)
from socialhome.federation.sync.space import scheduler as scheduler_mod
from socialhome.federation.sync.space.host_contact import HostContact
from socialhome.federation.sync.space.scheduler import (
    MAX_MESH_CATCHUP_ATTEMPTS,
    STALE_SESSION_TTL_SECONDS,
    SpaceSyncScheduler,
)
from socialhome.infrastructure.event_bus import EventBus
from socialhome.infrastructure.reconnect_queue import ReconnectSyncQueue
from socialhome.repositories.space_remote_member_repo import (
    SqliteSpaceRemoteMemberRepo,
)
from socialhome.repositories.space_repo import SqliteSpaceRepo


class _FakeFederation:
    def __init__(self, *, confirmed: set[str] | None = None):
        #: Instance ids seated from an invite link (relay-only).
        self.space_session: set[str] = set()
        self.sent: list[dict] = []
        #: Instance ids ``is_confirmed_peer`` answers True for. Anything
        #: else is treated as reachable only over the mesh.
        self.confirmed: set[str] = confirmed if confirmed is not None else set()
        #: (space_id, host_instance_id) for each mesh catch-up BEGIN.
        self.mesh_catchups: list[tuple[str, str]] = []
        #: What ``begin_mesh_catchup_sync`` reports. False models the
        #: ``no_route`` a freshly-booted household gets.
        self.catchup_ships: bool = True
        #: (sync_id, space_id, provider) recorded before each BEGIN.
        self.requests: list[tuple] = []
        #: The ``extra_payload`` (v_46 authority echo) of each catch-up.
        self.mesh_extras: list[dict | None] = []
        #: Further BEGIN fields per mesh BEGIN (``sync_mode``, ``dir_seq``).
        self.mesh_fields: list[dict] = []
        #: Households below v_92 (``space_member_supports``); others at it.
        self.older: set[str] = set()
        self.version_asks: list[tuple[str, int]] = []
        #: The ``roster_digest`` recorded with each request (relay retry).
        self.request_digests: list[dict | None] = []
        #: The v_95 ``page`` recorded with each request (relay retry).
        self.request_pages: list[dict | None] = []
        self.request_buckets: list[list[int] | None] = []
        self.request_haves: list[str | None] = []

    async def space_member_supports(self, instance_id, *, min_version):
        self.version_asks.append((instance_id, min_version))
        return instance_id not in self.older

    def record_sync_request(
        self,
        *,
        sync_id,
        space_id,
        provider_instance_id,
        sync_mode="initial",
        have_seq=None,
        roster_digest=None,
        page_ref=None,
        buckets=None,
        fetch_have=None,
    ):
        """A requester notes the sync_id it is about to ask for, so the
        provider's SPACE_SYNC_OFFER can be recognised as an answer."""
        self.requests.append(
            (sync_id, space_id, provider_instance_id, sync_mode, have_seq)
        )
        self.request_digests.append(roster_digest)
        self.request_pages.append(page_ref)
        self.request_buckets.append(buckets)
        self.request_haves.append(fetch_have)

    async def is_confirmed_peer(self, instance_id: str) -> bool:
        return instance_id in self.confirmed

    async def is_space_session_peer(self, instance_id: str) -> bool:
        return instance_id in self.space_session

    async def begin_mesh_catchup_sync(
        self, *, space_id, host_instance_id, extra_payload=None, **fields
    ):
        self.mesh_catchups.append((space_id, host_instance_id))
        self.mesh_extras.append(extra_payload)
        self.mesh_fields.append(fields)
        # Mirrors the real return contract: True = the BEGIN shipped, False =
        # a transient failure (``no_route`` on a still-warming mesh).
        return self.catchup_ships

    async def send_event(self, *, to_instance_id, event_type, payload, space_id=None):
        self.sent.append(
            {
                "to": to_instance_id,
                "type": event_type,
                "payload": payload,
                "space_id": space_id,
            }
        )
        return SimpleNamespace(ok=True)


class _FakeFedRepo:
    def __init__(self, instances):
        self._instances = instances
        #: Ids whose row is gone (unpaired + purged) — ``get_instance``
        #: answers ``None`` for them; any other id reads as a known peer.
        self.gone: set[str] = set()

    async def get_instance(self, instance_id):
        if instance_id in self.gone:
            return None
        return SimpleNamespace(id=instance_id, status=PairingStatus.CONFIRMED)

    async def list_social_instances(self):
        return await self.list_instances(status="confirmed")

    async def list_instances(self, *, source=None, status=None):
        return self._instances


class _FakeSpaceRepo:
    def __init__(self, *, spaces_by_type, members_by_space, local_roles=None):
        self._spaces = spaces_by_type
        self._members = members_by_space
        #: ``space_id -> [role, …]`` of OUR local seats. A space not listed
        #: has one local ``member`` seat (the ordinary joined space).
        self.local_roles: dict[str, list[str]] = dict(local_roles or {})
        #: ``space_id -> [role, …]`` of the HOST's people the members sync
        #: mirrored into our ``space_members`` (no local ``users`` row).
        self.mirrored_roles: dict[str, list[str]] = {}

    async def list_by_type(self, space_type):
        return self._spaces.get(space_type, [])

    async def get(self, space_id):
        for spaces in self._spaces.values():
            for space in spaces:
                if space.id == space_id:
                    return space
        return None

    async def list_member_instances(self, space_id):
        return self._members.get(space_id, [])

    async def list_members(self, space_id):
        roles = self.local_roles.get(space_id, [SpaceRole.MEMBER.value])
        return [
            SimpleNamespace(space_id=space_id, user_id=f"u{i}", role=r)
            for i, r in enumerate(roles)
        ] + [
            SimpleNamespace(space_id=space_id, user_id=f"host-u{i}", role=r)
            for i, r in enumerate(self.mirrored_roles.get(space_id, []))
        ]

    async def list_local_member_user_ids(self, space_id):
        roles = self.local_roles.get(space_id, [SpaceRole.MEMBER.value])
        return [f"u{i}" for i in range(len(roles))]


def _space(space_id: str, *, owner_instance_id: str = "self") -> Space:
    return Space(
        id=space_id,
        name=space_id,
        owner_instance_id=owner_instance_id,
        owner_username="admin",
        identity_public_key="aa" * 32,
        config_sequence=0,
        features=SpaceFeatures(),
        space_type=SpaceType.HOUSEHOLD,
        join_mode=JoinMode.INVITE_ONLY,
    )


def _peer(
    instance_id: str,
    *,
    source: InstanceSource = InstanceSource.MANUAL,
    relay_via: str | None = None,
) -> SimpleNamespace:
    return SimpleNamespace(
        id=instance_id,
        status=PairingStatus.CONFIRMED,
        source=source,
        relay_via=relay_via,
    )


@pytest.fixture
def bus():
    return EventBus()


@pytest.fixture
def queue():
    return ReconnectSyncQueue(concurrency=2)


@pytest.fixture
def sync_manager():
    mgr = MagicMock()
    mgr.reap_stale = MagicMock(return_value=0)
    #: No sync of ours is running unless a test says so.
    mgr.syncing_from = MagicMock(return_value=False)
    return mgr


async def test_on_pairing_confirmed_enqueues_for_shared_spaces(
    bus, queue, sync_manager
):
    fed = _FakeFederation()
    spaces = {SpaceType.HOUSEHOLD: [_space("sp-1"), _space("sp-2")]}
    # The new peer is only a member of sp-1.
    members = {"sp-1": ["peer-a"], "sp-2": ["other-peer"]}
    sched = SpaceSyncScheduler(
        bus=bus,
        federation=fed,
        federation_repo=_FakeFedRepo([_peer("peer-a")]),
        space_repo=_FakeSpaceRepo(
            spaces_by_type=spaces,
            members_by_space=members,
        ),
        queue=queue,
        own_instance_id="self",
        sync_manager=sync_manager,
    )
    sched.wire()
    await queue.start()
    try:
        await bus.publish(PairingConfirmed(instance_id="peer-a"))
        # Let the worker drain.
        await asyncio.sleep(0.1)
    finally:
        await queue.stop()
    # Expect one SPACE_SYNC_BEGIN sent for sp-1 to peer-a (not sp-2).
    beg = [s for s in fed.sent if s["type"] == FederationEventType.SPACE_SYNC_BEGIN]
    assert len(beg) == 1
    assert beg[0]["to"] == "peer-a"
    assert beg[0]["space_id"] == "sp-1"


async def test_on_pairing_confirmed_ignores_self(bus, queue, sync_manager):
    fed = _FakeFederation()
    sched = SpaceSyncScheduler(
        bus=bus,
        federation=fed,
        federation_repo=_FakeFedRepo([]),
        space_repo=_FakeSpaceRepo(
            spaces_by_type={SpaceType.HOUSEHOLD: [_space("sp-1")]},
            members_by_space={"sp-1": ["self"]},
        ),
        queue=queue,
        own_instance_id="self",
        sync_manager=sync_manager,
    )
    sched.wire()
    await queue.start()
    try:
        await bus.publish(PairingConfirmed(instance_id="self"))
        await asyncio.sleep(0.05)
    finally:
        await queue.stop()
    assert fed.sent == []


async def test_enqueue_sync_for_space_sends_begin(bus, queue, sync_manager):
    fed = _FakeFederation()
    sched = SpaceSyncScheduler(
        bus=bus,
        federation=fed,
        federation_repo=_FakeFedRepo([]),
        space_repo=_FakeSpaceRepo(
            spaces_by_type={},
            members_by_space={},
        ),
        queue=queue,
        own_instance_id="self",
        sync_manager=sync_manager,
    )
    await queue.start()
    try:
        await sched.enqueue_sync_for_space(
            space_id="sp-1",
            peer_instance_id="peer-a",
        )
        await asyncio.sleep(0.05)
    finally:
        await queue.stop()
    assert len(fed.sent) == 1
    assert fed.sent[0]["type"] == FederationEventType.SPACE_SYNC_BEGIN
    assert fed.sent[0]["payload"]["space_id"] == "sp-1"
    assert fed.sent[0]["payload"]["sync_mode"] == "initial"
    assert fed.sent[0]["payload"]["prefer_direct"] is True
    # #2(d): we take a quiet stream over the relay, without WebRTC.
    assert fed.sent[0]["payload"]["quiet_relay"] is True


async def test_queued_begin_for_a_peer_unpaired_meanwhile_is_skipped(
    bus, queue, sync_manager
):
    """The queue runs a task after it was enqueued. A household unpaired
    (row purged) in between gets no BEGIN — ``send_event`` could only drop
    it as an unknown instance at WARNING (federation demo, unpair-offline)
    — and no pending request is recorded for it."""
    fed = _FakeFederation()
    fed_repo = _FakeFedRepo([])
    fed_repo.gone.add("peer-a")
    sched = SpaceSyncScheduler(
        bus=bus,
        federation=fed,
        federation_repo=fed_repo,
        space_repo=_FakeSpaceRepo(spaces_by_type={}, members_by_space={}),
        queue=queue,
        own_instance_id="self",
        sync_manager=sync_manager,
    )
    await queue.start()
    try:
        await sched.enqueue_sync_for_space(space_id="sp-1", peer_instance_id="peer-a")
        await asyncio.sleep(0.05)
    finally:
        await queue.stop()
    assert fed.sent == []
    assert fed.requests == []


class _Applied:
    """``AbstractSpaceSyncWatermarkRepo.applied_seq`` stand-in."""

    def __init__(self, seqs: dict[tuple[str, str], int], *, fail: bool = False):
        self._seqs = seqs
        self._fail = fail

    async def applied_seq(self, space_id: str, instance_id: str) -> int | None:
        if self._fail:
            raise RuntimeError("database is locked")
        return self._seqs.get((space_id, instance_id))


def _echo_scheduler(bus, queue, sync_manager, applied) -> SpaceSyncScheduler:
    return SpaceSyncScheduler(
        bus=bus,
        federation=_FakeFederation(),
        federation_repo=_FakeFedRepo([]),
        space_repo=_FakeSpaceRepo(spaces_by_type={}, members_by_space={}),
        queue=queue,
        own_instance_id="self",
        sync_manager=sync_manager,
        applied_seqs=applied,
    )


async def test_a_periodic_begin_echoes_the_last_cleanly_applied_snapshot(
    bus, queue, sync_manager
):
    """§25.6 (migration 0087): the provider streams since
    ``min(watermark, have_seq)``, so a rolled-back requester heals."""
    sched = _echo_scheduler(
        bus, queue, sync_manager, _Applied({("sp-1", "peer-a"): 41})
    )
    await queue.start()
    try:
        await sched.enqueue_sync_for_space(
            space_id="sp-1", peer_instance_id="peer-a", sync_mode="incremental"
        )
        await sched.enqueue_sync_for_space(
            space_id="sp-1", peer_instance_id="peer-b", sync_mode="incremental"
        )
        await asyncio.sleep(0.05)
        # The first round to peer-a is over (a BEGIN of a space never goes
        # out while one of it to that provider is still in flight).
        sched._inflight.clear()
        await sched.enqueue_sync_for_space(space_id="sp-1", peer_instance_id="peer-a")
        await asyncio.sleep(0.05)
    finally:
        await queue.stop()
    # What each BEGIN asked for is noted with the request (the relay retry
    # re-sends it).
    assert {(r[2], r[3], r[4]) for r in sched._federation.requests} == {
        ("peer-a", "incremental", 41),
        ("peer-b", "incremental", None),
        ("peer-a", "initial", None),
    }
    sent = [(m["to"], m["payload"]) for m in sched._federation.sent]
    by_mode = {(to, p["sync_mode"]): p for to, p in sent}
    assert by_mode[("peer-a", "incremental")]["have_seq"] == 41
    # Nothing applied from peer-b yet: no echo, so it streams in full.
    assert "have_seq" not in by_mode[("peer-b", "incremental")]
    # A full session asks for everything anyway.
    assert "have_seq" not in by_mode[("peer-a", "initial")]


async def test_begin_fields_without_a_store_or_on_failure_carry_no_echo(
    bus, queue, sync_manager
):
    for applied in (None, _Applied({}, fail=True)):
        sched = _echo_scheduler(bus, queue, sync_manager, applied)
        assert (
            await sched.begin_fields(
                space_id="sp-1", peer_instance_id="peer-a", sync_mode="incremental"
            )
            == {}
        )


async def test_a_link_joined_provider_is_asked_for_relay_mode(bus, queue, sync_manager):
    """A household seated from an invite link is relay-only: asking it for
    a direct sync would make it send SPACE_SYNC_OFFER, which our own
    peer-class step refuses from a space-scoped peer."""
    fed = _FakeFederation()
    fed.space_session = {"link-peer"}
    sched = SpaceSyncScheduler(
        bus=bus,
        federation=fed,
        federation_repo=_FakeFedRepo([]),
        space_repo=_FakeSpaceRepo(spaces_by_type={}, members_by_space={}),
        queue=queue,
        own_instance_id="self",
        sync_manager=sync_manager,
    )
    await queue.start()
    try:
        await sched.enqueue_sync_for_space(
            space_id="sp-1", peer_instance_id="link-peer"
        )
        await asyncio.sleep(0.05)
    finally:
        await queue.stop()
    assert fed.sent[0]["payload"]["prefer_direct"] is False


async def test_periodic_tick_enqueues_for_every_confirmed_peer(
    bus, queue, sync_manager
):
    fed = _FakeFederation()
    # Two confirmed peers, one shared space.
    spaces = {SpaceType.HOUSEHOLD: [_space("sp-1")]}
    members = {"sp-1": ["peer-a", "peer-b"]}
    sched = SpaceSyncScheduler(
        bus=bus,
        federation=fed,
        federation_repo=_FakeFedRepo([_peer("peer-a"), _peer("peer-b")]),
        space_repo=_FakeSpaceRepo(
            spaces_by_type=spaces,
            members_by_space=members,
        ),
        queue=queue,
        own_instance_id="self",
        sync_manager=sync_manager,
    )
    await queue.start()
    try:
        await sched._tick_once()
        await asyncio.sleep(0.05)
    finally:
        await queue.stop()
    # One SPACE_SYNC_BEGIN per peer.
    beg = [s for s in fed.sent if s["type"] == FederationEventType.SPACE_SYNC_BEGIN]
    assert {s["to"] for s in beg} == {"peer-a", "peer-b"}
    # The periodic re-sync is ``incremental``: the provider re-streams the
    # rows but does not re-ship every media blob every 30 minutes.
    assert {s["payload"]["sync_mode"] for s in beg} == {"incremental"}


async def test_the_tick_heals_a_gfs_seat_but_never_syncs_a_directory_seat(
    bus, queue, sync_manager
):
    """v_89. A frame to a household's GFS mailbox can be lost (the GFS
    queue's tail-drop or TTL while it was offline, a mailbox the GFS forgot):
    the 30-min incremental §25.6 sync between the host and its GFS-reached
    member (a ``space_session`` seat WITH a relay) restores it. A member
    seated from the host's directory (no relay of its own) gets live
    fan-out only — syncing every member with every GFS-reached member would
    be N² streams through the GFS every tick."""
    fed = _FakeFederation()
    spaces = {SpaceType.HOUSEHOLD: [_space("sp-1")]}
    members = {"sp-1": ["joiner", "directory-member"]}
    sched = SpaceSyncScheduler(
        bus=bus,
        federation=fed,
        federation_repo=_FakeFedRepo(
            [
                _peer(
                    "joiner",
                    source=InstanceSource.SPACE_SESSION,
                    relay_via="https://gfs.example",
                ),
                _peer("directory-member", source=InstanceSource.SPACE_SESSION),
            ]
        ),
        space_repo=_FakeSpaceRepo(spaces_by_type=spaces, members_by_space=members),
        queue=queue,
        own_instance_id="self",
        sync_manager=sync_manager,
    )
    await queue.start()
    try:
        await sched._tick_once()
        await asyncio.sleep(0.05)
    finally:
        await queue.stop()
    beg = [s for s in fed.sent if s["type"] == FederationEventType.SPACE_SYNC_BEGIN]
    assert [(s["to"], s["payload"]["sync_mode"]) for s in beg] == [
        ("joiner", "incremental")
    ]


async def test_a_begin_echoes_the_member_directory_version(bus, queue, sync_manager):
    """v_89 review round 2: the periodic BEGIN to a space's host carries the
    ``dir_seq`` of the member directory we hold, so a host that is ahead
    repairs a lost delta with one snapshot."""
    fed = _FakeFederation()
    sched = SpaceSyncScheduler(
        bus=bus,
        federation=fed,
        federation_repo=_FakeFedRepo([_peer("host")]),
        space_repo=_FakeSpaceRepo(
            spaces_by_type={SpaceType.HOUSEHOLD: [_space("sp-1")]},
            members_by_space={"sp-1": ["host"]},
        ),
        queue=queue,
        own_instance_id="self",
        sync_manager=sync_manager,
    )
    asked: list[tuple[str, str]] = []

    async def echo(space_id, peer):
        asked.append((space_id, peer))
        return 7

    sched.attach_directory_echo(echo)
    await queue.start()
    try:
        await sched._tick_once()
        await asyncio.sleep(0.05)
    finally:
        await queue.stop()
    (begin,) = [
        s for s in fed.sent if s["type"] == FederationEventType.SPACE_SYNC_BEGIN
    ]
    assert begin["payload"]["dir_seq"] == 7
    assert asked == [("sp-1", "host")]


async def test_start_stop_idempotent(bus, queue, sync_manager):
    sched = SpaceSyncScheduler(
        bus=bus,
        federation=_FakeFederation(),
        federation_repo=_FakeFedRepo([]),
        space_repo=_FakeSpaceRepo(spaces_by_type={}, members_by_space={}),
        queue=queue,
        own_instance_id="self",
        sync_manager=sync_manager,
    )
    await sched.start()
    await sched.start()  # second call is a no-op
    await sched.stop()
    await sched.stop()  # second call is a no-op


async def test_tick_reaps_stale_sync_sessions(bus, queue, sync_manager):
    """The periodic tick drives the sync-session TTL reaper backstop."""
    sched = SpaceSyncScheduler(
        bus=bus,
        federation=_FakeFederation(),
        federation_repo=_FakeFedRepo([]),
        space_repo=_FakeSpaceRepo(spaces_by_type={}, members_by_space={}),
        queue=queue,
        own_instance_id="self",
        sync_manager=sync_manager,
    )
    await sched._tick_once()
    sync_manager.reap_stale.assert_called_once_with(STALE_SESSION_TTL_SECONDS)


async def test_tick_survives_reaper_exception(bus, queue, sync_manager):
    """A reaper error never kills the tick — the sync enqueue work still runs."""
    sync_manager.reap_stale.side_effect = RuntimeError("boom")
    fed = _FakeFederation()
    spaces = {SpaceType.HOUSEHOLD: [_space("sp-1")]}
    members = {"sp-1": ["peer-a"]}
    sched = SpaceSyncScheduler(
        bus=bus,
        federation=fed,
        federation_repo=_FakeFedRepo([_peer("peer-a")]),
        space_repo=_FakeSpaceRepo(
            spaces_by_type=spaces,
            members_by_space=members,
        ),
        queue=queue,
        own_instance_id="self",
        sync_manager=sync_manager,
    )
    await queue.start()
    try:
        await sched._tick_once()
        await asyncio.sleep(0.05)
    finally:
        await queue.stop()
    beg = [s for s in fed.sent if s["type"] == FederationEventType.SPACE_SYNC_BEGIN]
    assert {s["to"] for s in beg} == {"peer-a"}


# ── #648: mesh-only hosts get a catch-up BEGIN ───────────────────────


def _mesh_sched(bus, queue, sync_manager, fed, spaces):
    return SpaceSyncScheduler(
        bus=bus,
        federation=fed,
        federation_repo=_FakeFedRepo([]),
        space_repo=_FakeSpaceRepo(
            spaces_by_type={SpaceType.PRIVATE: spaces},
            members_by_space={},
        ),
        queue=queue,
        own_instance_id="self",
        sync_manager=sync_manager,
    )


async def test_tick_begins_catchup_for_mesh_only_host(bus, queue, sync_manager):
    """A space hosted by a non-confirmed peer gets a catch-up BEGIN.

    Triggers 1 and 2 both walk CONFIRMED peers, so neither ever fires for
    a mesh-only host — which is why a restarted requester stayed empty
    forever (#648). ``Space.owner_instance_id`` is the host, so the
    predicate is exact rather than a heuristic.
    """
    fed = _FakeFederation(confirmed=set())
    sched = _mesh_sched(
        bus,
        queue,
        sync_manager,
        fed,
        [_space("sp-mesh", owner_instance_id="host-x")],
    )

    await sched._tick_once()

    assert fed.mesh_catchups == [("sp-mesh", "host-x")]
    # Must NOT go out via the confirmed-peer path, which ships a bare
    # send_event with no requester-side receive session.
    assert fed.sent == []


async def test_a_mesh_only_host_hears_our_directory_version_after_catch_up(
    bus, queue, sync_manager
):
    """v_89 review round 3: a removal delta lost to a member that reaches
    the host only over the mesh is repaired the same way as for a paired
    member — the catch-up BEGIN echoes our ``dir_seq``, and once catch-up is
    complete the periodic tick still sends a small incremental BEGIN with
    it (only for a space whose directory we hold), so a host that is ahead
    answers with one snapshot."""
    fed = _FakeFederation(confirmed=set())
    sched = _mesh_sched(
        bus,
        queue,
        sync_manager,
        fed,
        [
            _space("sp-mesh", owner_instance_id="host-x"),
            _space("sp-plain", owner_instance_id="host-x"),
        ],
    )

    async def echo(space_id, peer):
        return 41 if space_id == "sp-mesh" else None

    sched.attach_directory_echo(echo)
    await sched._tick_once()
    by_space = dict(zip([c[0] for c in fed.mesh_catchups], fed.mesh_fields))
    assert by_space["sp-mesh"]["dir_seq"] == 41
    assert by_space["sp-plain"].get("dir_seq") is None
    # Catch-up complete for both: each periodic tick sends both the small
    # incremental BEGIN (a paired host's trigger 2), the one with a
    # directory echoing its version.
    sched._mesh_catchup_done.update({("sp-mesh", "host-x"), ("sp-plain", "host-x")})
    fed.mesh_catchups.clear()
    fed.mesh_fields.clear()
    await sched._tick_once()
    assert fed.mesh_catchups == [("sp-mesh", "host-x"), ("sp-plain", "host-x")]
    assert fed.mesh_fields == [
        {
            "dir_seq": 41,
            "sync_mode": "incremental",
            "have_seq": None,
            "mod_held": None,
            "roster_digest": None,
            "page_ref": None,
            "buckets": None,
            "have": None,
        },
        {
            "dir_seq": None,
            "sync_mode": "incremental",
            "have_seq": None,
            "mod_held": None,
            "roster_digest": None,
            "page_ref": None,
            "buckets": None,
            "have": None,
        },
    ]
    # The startup sweep sends it only for the directory echo.
    fed.mesh_catchups.clear()
    await sched._tick_mesh_catchup()
    assert fed.mesh_catchups == [("sp-mesh", "host-x")]


async def test_tick_skips_confirmed_host(bus, queue, sync_manager):
    """A confirmed host is already covered by the periodic sweep."""
    fed = _FakeFederation(confirmed={"host-x"})
    sched = _mesh_sched(
        bus,
        queue,
        sync_manager,
        fed,
        [_space("sp-direct", owner_instance_id="host-x")],
    )

    await sched._tick_once()

    assert fed.mesh_catchups == []


async def test_tick_skips_our_own_space(bus, queue, sync_manager):
    """We are the host — there is nobody to catch up from."""
    fed = _FakeFederation(confirmed=set())
    sched = _mesh_sched(
        bus,
        queue,
        sync_manager,
        fed,
        [_space("sp-own", owner_instance_id="self")],
    )

    await sched._tick_once()

    assert fed.mesh_catchups == []


async def test_completion_sentinel_stops_the_retries(bus, queue, sync_manager):
    """The end-of-stream sentinel is the watermark — not a content check.

    ``stream_initial`` emits ``__complete__`` unconditionally, even for a
    space with zero rows, so a legitimately empty space completes on the
    first attempt and never re-BEGINs. Using "has no posts" as the signal
    would loop on it forever.
    """
    fed = _FakeFederation(confirmed=set())
    sched = _mesh_sched(
        bus,
        queue,
        sync_manager,
        fed,
        [_space("sp-mesh", owner_instance_id="host-x")],
    )
    sched.wire()

    await sched._tick_once()
    assert fed.mesh_catchups == [("sp-mesh", "host-x")]

    # The receiver publishes this when the sentinel chunk lands.
    await bus.publish(
        SpaceSyncComplete(space_id="sp-mesh", from_instance="host-x"),
    )

    await sched._tick_once()
    # No second FULL catch-up — only the periodic incremental BEGIN.
    assert fed.mesh_catchups == [("sp-mesh", "host-x")] * 2
    assert "sync_mode" not in fed.mesh_fields[0]
    assert fed.mesh_fields[1]["sync_mode"] == "incremental", "re-BEGAN in full"


async def test_mesh_catchup_attempts_are_capped(bus, queue, sync_manager):
    """An unreachable host can't burn the 5/h BEGIN budget forever."""
    fed = _FakeFederation(confirmed=set())
    sched = _mesh_sched(
        bus,
        queue,
        sync_manager,
        fed,
        [_space("sp-mesh", owner_instance_id="host-x")],
    )

    for _ in range(MAX_MESH_CATCHUP_ATTEMPTS + 3):
        await sched._tick_once()

    modes = [f.get("sync_mode") for f in fed.mesh_fields]
    # The FULL catch-up stops at the cap; past it each tick sends only the
    # small incremental BEGIN (at most 2/h, under the host's 5/h).
    assert modes == [None] * MAX_MESH_CATCHUP_ATTEMPTS + ["incremental"] * 3
    # The startup sweep sends nothing past the cap.
    await sched._tick_mesh_catchup()
    assert len(fed.mesh_fields) == MAX_MESH_CATCHUP_ATTEMPTS + 3


async def test_mesh_catchup_failure_does_not_kill_the_tick(bus, queue, sync_manager):
    """A raising ``begin_mesh_catchup_sync`` must not skip ``reap_stale``."""
    fed = _FakeFederation(confirmed=set())

    async def _boom(*, space_id, host_instance_id):
        raise RuntimeError("mesh down")

    fed.begin_mesh_catchup_sync = _boom  # type: ignore[assignment]
    sched = _mesh_sched(
        bus,
        queue,
        sync_manager,
        fed,
        [_space("sp-mesh", owner_instance_id="host-x")],
    )

    await sched._tick_once()

    sync_manager.reap_stale.assert_called_once_with(STALE_SESSION_TTL_SECONDS)


async def test_transient_no_route_does_not_consume_the_attempt_cap(
    bus, queue, sync_manager
):
    """A BEGIN that never reached the host must not burn an attempt.

    A household that has just rebooted can't route anywhere yet, so the
    first sweep gets ``no_route``. Counting that against the 3-attempt cap
    (and then waiting for the 30-minute tick) is what still left a
    restarted mesh member empty even with the trigger in place — the host
    never saw the BEGIN, so its 5/h budget was never touched either.
    """
    fed = _FakeFederation(confirmed=set())
    fed.catchup_ships = False
    sched = _mesh_sched(
        bus,
        queue,
        sync_manager,
        fed,
        [_space("sp-mesh", owner_instance_id="host-x")],
    )

    for _ in range(5):
        pending = await sched._tick_mesh_catchup()
        assert pending == 1, "an undelivered BEGIN should stay pending"

    # Retried every pass, cap untouched.
    assert len(fed.mesh_catchups) == 5

    # Once the mesh warms up the BEGIN ships and now it counts against the
    # cap — but the pair stays pending until the sentinel lands, because a
    # delivered BEGIN only means the host STARTED streaming.
    fed.catchup_ships = True
    assert await sched._tick_mesh_catchup() == 1
    assert sched._mesh_catchup_attempts[("sp-mesh", "host-x")] == 1

    sched.wire()
    await bus.publish(SpaceSyncComplete(space_id="sp-mesh", from_instance="host-x"))
    assert await sched._tick_mesh_catchup() == 0


async def test_startup_sweep_retries_until_the_begin_ships(bus, queue, sync_manager):
    """The startup sweep keeps trying across its backoff schedule.

    Pinned because the failure it fixes is invisible in a unit test that
    only calls the tick once: the sweep fired 45 s after boot, got
    ``no_route`` while the transports were still coming up, and gave up.
    """
    fed = _FakeFederation(confirmed=set())
    fed.catchup_ships = False
    sched = _mesh_sched(
        bus,
        queue,
        sync_manager,
        fed,
        [_space("sp-mesh", owner_instance_id="host-x")],
    )

    # Collapse the schedule so the test doesn't actually wait minutes.
    with (
        patch.object(scheduler_mod, "STARTUP_MESH_CATCHUP_DELAY_SECONDS", 0.01),
        patch.object(
            scheduler_mod, "STARTUP_MESH_CATCHUP_RETRY_DELAYS_S", (0.01, 0.01)
        ),
    ):
        await sched._startup_mesh_catchup()

    # Initial pass + both retries.
    assert len(fed.mesh_catchups) == 3


async def test_startup_sweep_stops_once_the_sentinel_lands(bus, queue, sync_manager):
    """The sweep stops on the sentinel, not on a successful send.

    A shipped BEGIN only means the host began streaming — it can still
    abandon the stream (e.g. it cannot re-discover a route back to a
    just-rebooted requester). So "done" must be the sentinel, and a pair
    that never completes keeps being retried until the cap.
    """
    fed = _FakeFederation(confirmed=set())
    sched = _mesh_sched(
        bus,
        queue,
        sync_manager,
        fed,
        [_space("sp-mesh", owner_instance_id="host-x")],
    )
    sched.wire()

    # Sentinel already recorded → the sweep has nothing to do at all.
    await bus.publish(SpaceSyncComplete(space_id="sp-mesh", from_instance="host-x"))
    with (
        patch.object(scheduler_mod, "STARTUP_MESH_CATCHUP_DELAY_SECONDS", 0.01),
        patch.object(
            scheduler_mod, "STARTUP_MESH_CATCHUP_RETRY_DELAYS_S", (0.01, 0.01)
        ),
    ):
        await sched._startup_mesh_catchup()

    assert fed.mesh_catchups == []


async def test_startup_sweep_retries_a_shipped_but_incomplete_sync(
    bus, queue, sync_manager
):
    """A BEGIN that shipped but never completed is retried, up to the cap.

    This is the case that kept `sync-https-fallback` red: the host got the
    BEGIN, invalidated its cached route to the rebooted requester (as it
    must), then couldn't re-discover one because the requester→host
    direction comes up first — so it abandoned the stream and nothing
    retried until the next 30-minute tick.
    """
    fed = _FakeFederation(confirmed=set())  # ships fine, never completes
    sched = _mesh_sched(
        bus,
        queue,
        sync_manager,
        fed,
        [_space("sp-mesh", owner_instance_id="host-x")],
    )

    with (
        patch.object(scheduler_mod, "STARTUP_MESH_CATCHUP_DELAY_SECONDS", 0.01),
        patch.object(
            scheduler_mod,
            "STARTUP_MESH_CATCHUP_RETRY_DELAYS_S",
            (0.01, 0.01, 0.01, 0.01),
        ),
    ):
        await sched._startup_mesh_catchup()

    # Retried, and bounded by the delivered-BEGIN cap rather than running
    # for every pass in the schedule.
    assert len(fed.mesh_catchups) == MAX_MESH_CATCHUP_ATTEMPTS


def test_the_scheduler_runs_no_roster_timer():
    """Blocker 1: the host never sends a roster snapshot on its own timer —
    a member household's BEGIN asks for the repair (its roster digest), so
    a household that never syncs (a follower-only household of a global
    space) gets nothing periodic."""
    assert not hasattr(SpaceSyncScheduler, "attach_roster_refresh")


def _echo_sched(bus, queue, sync_manager, fed, *, spaces=None, members=None):
    sched = SpaceSyncScheduler(
        bus=bus,
        federation=fed,
        federation_repo=_FakeFedRepo([_peer("owner-o")]),
        space_repo=_FakeSpaceRepo(
            spaces_by_type=spaces or {}, members_by_space=members or {}
        ),
        queue=queue,
        sync_manager=sync_manager,
        own_instance_id="self",
    )
    calls: list[tuple[str, str]] = []

    async def _echo(space_id, to):
        calls.append((space_id, to))
        return {"key_epoch": 7} if to == "owner-o" else None

    sched.attach_authority_echo(_echo)
    sched.wire()
    return sched, calls


async def test_begin_to_the_owner_carries_the_authority_echo(bus, queue, sync_manager):
    fed = _FakeFederation(confirmed={"owner-o"})
    sched, calls = _echo_sched(bus, queue, sync_manager, fed)
    await queue.start()
    try:
        await sched.enqueue_sync_for_space(space_id="sp-1", peer_instance_id="owner-o")
        await sched.enqueue_sync_for_space(space_id="sp-1", peer_instance_id="peer-b")
        for _ in range(50):
            if len(fed.sent) == 2:
                break
            await asyncio.sleep(0.01)
    finally:
        await queue.stop()
    by_to = {m["to"]: m["payload"] for m in fed.sent}
    assert by_to["owner-o"]["authority_epoch_echo"] == {"key_epoch": 7}
    assert "authority_epoch_echo" not in by_to["peer-b"]
    assert ("sp-1", "owner-o") in calls


async def test_begin_carries_the_roster_echo_its_builder_returns(
    bus, queue, sync_manager
):
    """The host stops resending a roster we hold once our BEGIN echoes it;
    a builder failure never costs the BEGIN."""
    fed = _FakeFederation(confirmed={"owner-o"})
    sched, _ = _echo_sched(bus, queue, sync_manager, fed)

    async def _roster_echo(space_id, to):
        if space_id == "sp-boom":
            raise RuntimeError("boom")
        return {"roster_version": 9, "cert_epoch": None} if to == "owner-o" else None

    sched.attach_roster_echo(_roster_echo)
    await queue.start()
    try:
        for space_id, to in (
            ("sp-1", "owner-o"),
            ("sp-1", "peer-b"),
            ("sp-boom", "owner-o"),
        ):
            await sched.enqueue_sync_for_space(space_id=space_id, peer_instance_id=to)
        for _ in range(50):
            if len(fed.sent) == 3:
                break
            await asyncio.sleep(0.01)
    finally:
        await queue.stop()
    by_key = {(m["payload"]["space_id"], m["to"]): m["payload"] for m in fed.sent}
    assert by_key[("sp-1", "owner-o")]["roster_echo"] == {
        "roster_version": 9,
        "cert_epoch": None,
    }
    assert "roster_echo" not in by_key[("sp-1", "peer-b")]
    assert "roster_echo" not in by_key[("sp-boom", "owner-o")]


async def test_begin_carries_the_roster_digest_its_builder_returns(
    bus, queue, sync_manager
):
    """The host repairs our roster mirror only when its digest differs from
    the one our BEGIN carries; the digest is also recorded with the request
    so a relay re-BEGIN after an ICE timeout carries it too. A builder
    failure never costs the BEGIN."""
    fed = _FakeFederation(confirmed={"owner-o"})
    sched, _ = _echo_sched(bus, queue, sync_manager, fed)
    digest = {"suite": "rd1-sha256", "digest": "a" * 64, "cert_epoch": None}

    async def _roster_digest(space_id, to):
        if space_id == "sp-boom":
            raise RuntimeError("boom")
        return digest if to == "owner-o" else None

    sched.attach_roster_digest(_roster_digest)
    await queue.start()
    try:
        for space_id, to in (
            ("sp-1", "owner-o"),
            ("sp-1", "peer-b"),
            ("sp-boom", "owner-o"),
        ):
            await sched.enqueue_sync_for_space(space_id=space_id, peer_instance_id=to)
        for _ in range(50):
            if len(fed.sent) == 3:
                break
            await asyncio.sleep(0.01)
    finally:
        await queue.stop()
    by_key = {(m["payload"]["space_id"], m["to"]): m["payload"] for m in fed.sent}
    assert by_key[("sp-1", "owner-o")]["roster_digest"] == digest
    assert "roster_digest" not in by_key[("sp-1", "peer-b")]
    assert "roster_digest" not in by_key[("sp-boom", "owner-o")]
    assert digest in fed.request_digests


async def test_a_mesh_begin_carries_the_roster_digest(bus, queue, sync_manager):
    """Should-fix 4: a member reaching its host only over the mesh is
    repaired by the same rule — the catch-up BEGIN and the periodic
    incremental one both carry the digest."""
    fed = _FakeFederation(confirmed=set())
    sched = _mesh_sched(
        bus, queue, sync_manager, fed, [_space("sp-mesh", owner_instance_id="host-x")]
    )
    digest = {"suite": "rd1-sha256", "digest": "b" * 64, "cert_epoch": 3}

    async def _roster_digest(space_id, to):
        return digest if to == "host-x" else None

    sched.attach_roster_digest(_roster_digest)
    await sched._tick_once()
    assert fed.mesh_fields[-1]["roster_digest"] == digest
    sched._mesh_catchup_done.add(("sp-mesh", "host-x"))
    fed.mesh_fields.clear()
    await sched._tick_once()
    assert fed.mesh_fields[-1]["sync_mode"] == "incremental"
    assert fed.mesh_fields[-1]["roster_digest"] == digest


async def test_echo_builder_failure_never_blocks_the_begin(bus, queue, sync_manager):
    fed = _FakeFederation(confirmed={"owner-o"})
    sched, _ = _echo_sched(bus, queue, sync_manager, fed)

    async def _boom(space_id, to):
        raise RuntimeError("boom")

    sched.attach_authority_echo(_boom)
    await queue.start()
    try:
        await sched.enqueue_sync_for_space(space_id="sp-1", peer_instance_id="owner-o")
        for _ in range(50):
            if fed.sent:
                break
            await asyncio.sleep(0.01)
    finally:
        await queue.stop()
    assert fed.sent and "authority_epoch_echo" not in fed.sent[0]["payload"]


async def test_mesh_catchup_carries_the_echo(bus, queue, sync_manager):
    fed = _FakeFederation()
    spaces = {SpaceType.HOUSEHOLD: [_space("sp-m", owner_instance_id="owner-o")]}
    sched, _ = _echo_sched(bus, queue, sync_manager, fed, spaces=spaces)
    await sched._tick_mesh_catchup()
    assert fed.mesh_catchups == [("sp-m", "owner-o")]
    assert fed.mesh_extras == [{"key_epoch": 7}]


async def test_echo_due_reaches_a_confirmed_owner_now(bus, queue, sync_manager):
    fed = _FakeFederation(confirmed={"owner-o"})
    _echo_sched(bus, queue, sync_manager, fed)
    await queue.start()
    try:
        await bus.publish(
            SpaceAuthorityEchoDue(space_id="sp-1", owner_instance_id="owner-o")
        )
        for _ in range(50):
            if fed.sent:
                break
            await asyncio.sleep(0.01)
    finally:
        await queue.stop()
    assert fed.sent[0]["to"] == "owner-o"
    assert fed.sent[0]["type"] is FederationEventType.SPACE_SYNC_BEGIN
    assert fed.sent[0]["payload"]["authority_epoch_echo"] == {"key_epoch": 7}


async def test_echo_due_reaches_a_mesh_only_owner_over_the_mesh(
    bus, queue, sync_manager
):
    fed = _FakeFederation()
    _echo_sched(bus, queue, sync_manager, fed)
    await bus.publish(
        SpaceAuthorityEchoDue(space_id="sp-1", owner_instance_id="owner-o")
    )
    assert fed.mesh_catchups == [("sp-1", "owner-o")]
    assert fed.mesh_extras == [{"key_epoch": 7}]


async def test_the_echo_due_mesh_begin_carries_the_roster_digest(
    bus, queue, sync_manager
):
    """S1: every member BEGIN to the host carries the digest — a v_81+
    BEGIN without one asks for no repair, so this path must not drop it."""
    fed = _FakeFederation()
    sched, _ = _echo_sched(bus, queue, sync_manager, fed)
    digest = {"suite": "rd1-sha256", "digest": "e" * 64, "cert_epoch": None}

    async def _roster_digest(space_id, to):
        return digest if to == "owner-o" else None

    sched.attach_roster_digest(_roster_digest)
    await bus.publish(
        SpaceAuthorityEchoDue(space_id="sp-1", owner_instance_id="owner-o")
    )
    assert fed.mesh_fields[-1]["roster_digest"] == digest


async def test_echo_due_for_our_own_space_is_ignored(bus, queue, sync_manager):
    fed = _FakeFederation()
    _echo_sched(bus, queue, sync_manager, fed)
    await bus.publish(SpaceAuthorityEchoDue(space_id="sp-1", owner_instance_id="self"))
    assert fed.mesh_catchups == [] and fed.sent == []


async def test_no_echo_builder_means_no_echo(bus, queue, sync_manager):
    fed = _FakeFederation()
    spaces = {SpaceType.HOUSEHOLD: [_space("sp-m", owner_instance_id="owner-o")]}
    sched = SpaceSyncScheduler(
        bus=bus,
        federation=fed,
        federation_repo=_FakeFedRepo([]),
        space_repo=_FakeSpaceRepo(spaces_by_type=spaces, members_by_space={}),
        queue=queue,
        sync_manager=sync_manager,
        own_instance_id="self",
    )
    await sched._tick_mesh_catchup()
    assert fed.mesh_extras == [None]


# ─── A provider at capacity: ask again (restart catch-up) ────────────


def _plain_sched(bus, queue, sync_manager, fed):
    return SpaceSyncScheduler(
        bus=bus,
        federation=fed,
        federation_repo=_FakeFedRepo([]),
        space_repo=_FakeSpaceRepo(spaces_by_type={}, members_by_space={}),
        queue=queue,
        own_instance_id="self",
        sync_manager=sync_manager,
    )


async def test_a_deferred_sync_is_asked_again(bus, queue, sync_manager, monkeypatch):
    monkeypatch.setattr(scheduler_mod, "DEFERRED_SYNC_RETRY_S", 0.01)
    fed = _FakeFederation(confirmed={"host"})
    sched = _plain_sched(bus, queue, sync_manager, fed)
    sched.wire()
    await queue.start()
    try:
        await bus.publish(SpaceSyncDeferred(space_id="sp", provider_instance_id="host"))
        for _ in range(100):
            if fed.sent:
                break
            await asyncio.sleep(0.01)
    finally:
        await sched.stop()
        await queue.stop()
    (begin,) = fed.sent
    assert begin["type"] is FederationEventType.SPACE_SYNC_BEGIN
    assert (begin["to"], begin["payload"]["space_id"]) == ("host", "sp")


async def test_deferred_retries_are_capped_and_reset_on_completion(
    bus, queue, sync_manager, monkeypatch
):
    monkeypatch.setattr(scheduler_mod, "DEFERRED_SYNC_RETRY_S", 0.0)
    fed = _FakeFederation(confirmed={"host"})
    sched = _plain_sched(bus, queue, sync_manager, fed)
    sched.wire()
    await queue.start()
    try:
        for _ in range(scheduler_mod.MAX_DEFERRED_SYNC_RETRIES + 3):
            await bus.publish(
                SpaceSyncDeferred(space_id="sp", provider_instance_id="host")
            )
            await asyncio.sleep(0.02)
        assert len(fed.sent) == scheduler_mod.MAX_DEFERRED_SYNC_RETRIES
        await bus.publish(SpaceSyncComplete(space_id="sp", from_instance="host"))
        await bus.publish(SpaceSyncDeferred(space_id="sp", provider_instance_id="host"))
        await asyncio.sleep(0.05)
        assert len(fed.sent) == scheduler_mod.MAX_DEFERRED_SYNC_RETRIES + 1
    finally:
        await sched.stop()
        await queue.stop()


async def test_a_deferred_sync_keeps_its_mode(bus, queue, sync_manager, monkeypatch):
    """A refused periodic BEGIN is asked again as a periodic one — not as
    an ``"initial"`` full stream that re-ships every media blob."""
    monkeypatch.setattr(scheduler_mod, "DEFERRED_SYNC_RETRY_S", 0.01)
    fed = _FakeFederation(confirmed={"host"})
    sched = _plain_sched(bus, queue, sync_manager, fed)
    sched.wire()
    await queue.start()
    try:
        await bus.publish(
            SpaceSyncDeferred(
                space_id="sp",
                provider_instance_id="host",
                sync_mode="incremental",
                sync_id="s1",
            )
        )
        for _ in range(100):
            if fed.sent:
                break
            await asyncio.sleep(0.01)
    finally:
        await sched.stop()
        await queue.stop()
    (begin,) = fed.sent
    assert begin["payload"]["sync_mode"] == "incremental"


def _many_spaces_sched(bus, queue, sync_manager, fed, n: int):
    spaces = {SpaceType.HOUSEHOLD: [_space(f"sp-{i}") for i in range(n)]}
    members = {f"sp-{i}": ["host"] for i in range(n)}
    return SpaceSyncScheduler(
        bus=bus,
        federation=fed,
        federation_repo=_FakeFedRepo([_peer("host")]),
        space_repo=_FakeSpaceRepo(spaces_by_type=spaces, members_by_space=members),
        queue=queue,
        own_instance_id="self",
        sync_manager=sync_manager,
    )


async def _settle(n: int = 30) -> None:
    for _ in range(n):
        await asyncio.sleep(0.01)


def _begins(fed) -> list[dict]:
    return [s for s in fed.sent if s["type"] == FederationEventType.SPACE_SYNC_BEGIN]


async def test_periodic_tick_asks_one_provider_for_at_most_its_capacity(
    bus, queue, sync_manager
):
    """8 shared spaces with one host: the tick used to fire 8 BEGINs at
    once; the host serves 3 and refuses 5, and each refusal came back as
    a full re-sync with media. Now 3 go out and the rest wait for a slot."""
    fed = _FakeFederation(confirmed={"host"})
    sched = _many_spaces_sched(bus, queue, sync_manager, fed, 8)
    sched.wire()
    await queue.start()
    try:
        await sched._tick_once()
        await _settle()
        first = _begins(fed)
        assert len(first) == scheduler_mod.MAX_ACTIVE_SESSIONS_PER_INSTANCE == 3
        # One session ends → the next space is asked for, still periodic.
        done = first[0]["payload"]
        await bus.publish(
            SpaceSyncComplete(
                space_id=done["space_id"], from_instance="host", sync_id=done["sync_id"]
            )
        )
        await _settle()
        after = _begins(fed)
        assert len(after) == 4
        assert after[-1]["payload"]["sync_mode"] == "incremental"
        assert len({b["payload"]["space_id"] for b in after}) == 4
    finally:
        await sched.stop()
        await queue.stop()


async def test_every_shared_space_is_asked_for_once_slots_free(
    bus, queue, sync_manager
):
    fed = _FakeFederation(confirmed={"host"})
    sched = _many_spaces_sched(bus, queue, sync_manager, fed, 8)
    sched.wire()
    await queue.start()
    try:
        await sched._tick_once()
        for _ in range(10):
            await _settle(5)
            for b in _begins(fed):
                p = b["payload"]
                await bus.publish(
                    SpaceSyncComplete(
                        space_id=p["space_id"],
                        from_instance="host",
                        sync_id=p["sync_id"],
                    )
                )
        await _settle()
    finally:
        await sched.stop()
        await queue.stop()
    spaces = [b["payload"]["space_id"] for b in _begins(fed)]
    assert sorted(spaces) == sorted(f"sp-{i}" for i in range(8))


async def test_a_slot_that_never_completes_is_reclaimed(bus, queue, sync_manager):
    """A session whose end never reaches us must not wedge the provider:
    after the in-flight TTL the waiting spaces are asked for anyway (a
    still-busy host answers ``too_many_sessions`` and the deferral retries)."""
    # No wall-clock race: the TTL is far away while the first three go
    # out (it used to be 50 ms — the same as the settle window, so a slow
    # runner reclaimed slots before the first assertion). The slots are
    # then aged past it by hand, and the drain the timer runs is run.
    fed = _FakeFederation(confirmed={"host"})
    sched = _many_spaces_sched(bus, queue, sync_manager, fed, 5)
    sched.wire()
    await queue.start()
    try:
        await sched._tick_once()
        await _settle(5)
        assert len(_begins(fed)) == 3
        # A timer is armed to reclaim them.
        assert not sched._drain_timers["host"].done()
        held = sched._inflight["host"]
        for sync_id, (space_id, _at) in list(held.items()):
            held[sync_id] = (
                space_id,
                scheduler_mod.time.monotonic() - scheduler_mod.INFLIGHT_BEGIN_TTL_S - 1,
            )
        await sched._drain_parked("host")
        await _settle(5)
        assert len(_begins(fed)) == 5
    finally:
        await sched.stop()
        await queue.stop()


async def test_sync_now_during_a_running_stream_never_cuts_it_off(
    bus, queue, sync_manager
):
    """Re-review: the provider replaces our earlier session of a space with
    a new BEGIN's, so a BEGIN while one is in flight — or while its stream
    still runs after the in-flight slot aged out (a long full stream) —
    would cut the running stream off. It is skipped instead; once the
    stream is over the space is asked for again."""
    fed = _FakeFederation(confirmed={"host"})
    sched = _many_spaces_sched(bus, queue, sync_manager, fed, 2)
    sched.wire()
    await queue.start()
    try:
        await sched._tick_once()
        await _settle(5)
        first = [b["payload"] for b in _begins(fed)]
        assert sorted(b["space_id"] for b in first) == ["sp-0", "sp-1"]
        # Sync now of sp-0 while its BEGIN is in flight: not sent.
        await sched.enqueue_sync_for_space(space_id="sp-0", peer_instance_id="host")
        await _settle(5)
        assert len(_begins(fed)) == 2
        # The in-flight slot aged out, but the stream is still arriving.
        held = sched._inflight["host"]
        for sync_id, (space_id, _at) in list(held.items()):
            held[sync_id] = (
                space_id,
                scheduler_mod.time.monotonic() - scheduler_mod.INFLIGHT_BEGIN_TTL_S - 1,
            )
        sync_manager.syncing_from.side_effect = lambda space, _own, _p: space == "sp-0"
        await sched.enqueue_sync_for_space(space_id="sp-0", peer_instance_id="host")
        await _settle(5)
        assert len(_begins(fed)) == 2
        # The stream ended: the next ask goes out.
        sync_manager.syncing_from.side_effect = None
        sync_manager.syncing_from.return_value = False
        await sched.enqueue_sync_for_space(space_id="sp-0", peer_instance_id="host")
        await _settle(5)
        assert [b["payload"]["space_id"] for b in _begins(fed)].count("sp-0") == 2
    finally:
        await sched.stop()
        await queue.stop()


async def test_a_waiting_space_is_asked_for_once_with_the_strongest_mode(
    bus, queue, sync_manager
):
    """Two ticks while the host is busy queue the same space once; a
    "Sync now" (``initial``) for it wins over the periodic ask."""
    fed = _FakeFederation(confirmed={"host"})
    sched = _many_spaces_sched(bus, queue, sync_manager, fed, 4)
    sched.wire()
    await queue.start()
    try:
        await sched._tick_once()
        await _settle(5)
        await sched._tick_once()
        await sched.enqueue_sync_for_space(space_id="sp-3", peer_instance_id="host")
        await _settle(5)
        begins = _begins(fed)
        assert len(begins) == 3
        p = begins[0]["payload"]
        await bus.publish(
            SpaceSyncComplete(
                space_id=p["space_id"], from_instance="host", sync_id=p["sync_id"]
            )
        )
        await _settle()
        begins = _begins(fed)
        waiting = [b["payload"] for b in begins[3:]]
        assert [(w["space_id"], w["sync_mode"]) for w in waiting] == [
            ("sp-3", "initial")
        ]
    finally:
        await sched.stop()
        await queue.stop()


async def test_a_deferral_frees_the_slot_for_its_own_retry(
    bus, queue, sync_manager, monkeypatch
):
    """A refused BEGIN held no session at the host: its slot is free for
    its own retry — but a refusal never pulls the next waiting space in
    (the host just said it is full; that would only be refused too)."""
    monkeypatch.setattr(scheduler_mod, "DEFERRED_SYNC_RETRY_S", 0.01)
    fed = _FakeFederation(confirmed={"host"})
    sched = _many_spaces_sched(bus, queue, sync_manager, fed, 4)
    sched.wire()
    await queue.start()
    try:
        await sched._tick_once()
        await _settle(5)
        p = _begins(fed)[0]["payload"]
        await bus.publish(
            SpaceSyncDeferred(
                space_id=p["space_id"],
                provider_instance_id="host",
                sync_mode="incremental",
                sync_id=p["sync_id"],
            )
        )
        await _settle()
        begins = _begins(fed)
        assert len(begins) == 4
        assert begins[-1]["payload"]["space_id"] == p["space_id"]
        assert begins[-1]["payload"]["sync_mode"] == "incremental"
    finally:
        await sched.stop()
        await queue.stop()


async def test_a_deferred_sync_waits_on_stop(bus, queue, sync_manager, monkeypatch):
    monkeypatch.setattr(scheduler_mod, "DEFERRED_SYNC_RETRY_S", 60.0)
    fed = _FakeFederation(confirmed={"host"})
    sched = _plain_sched(bus, queue, sync_manager, fed)
    sched.wire()
    await bus.publish(SpaceSyncDeferred(space_id="sp", provider_instance_id="host"))
    await asyncio.wait_for(sched.stop(), timeout=2.0)
    assert fed.sent == []


# ── Mesh-only host version announcement (migration 0078) ──────────────────


async def test_tick_announces_our_version_once_to_each_mesh_only_host(
    bus, queue, sync_manager
):
    """A host we reach only over the mesh holds no row for us, so it can
    gate nothing on our version. The sweep hands each such host (once per
    process, retried until delivered) to the attached announcer; confirmed
    hosts and our own spaces are skipped."""
    fed = _FakeFederation(confirmed={"host-paired"})
    sched = _mesh_sched(
        bus,
        queue,
        sync_manager,
        fed,
        [
            _space("sp-1", owner_instance_id="host-x"),
            _space("sp-2", owner_instance_id="host-x"),
            _space("sp-3", owner_instance_id="host-paired"),
            _space("sp-4", owner_instance_id="self"),
        ],
    )
    announced: list[str] = []
    outcome = {"ok": False}

    async def _announce(host: str) -> bool:
        announced.append(host)
        return outcome["ok"]

    sched.attach_mesh_announce(_announce)
    assert await sched._tick_mesh_announce() == 1
    assert announced == ["host-x"]
    # Not delivered → retried on the next tick; delivered → never again.
    outcome["ok"] = True
    await sched._tick_once()
    assert announced == ["host-x", "host-x"]
    await sched._tick_once()
    assert await sched._tick_mesh_announce() == 0
    assert announced == ["host-x", "host-x"]


async def test_tick_announces_our_version_to_mesh_only_member_households(
    bus, queue, sync_manager
):
    """A member household we are not paired with holds no row for us either,
    so its version-gated space broadcasts skip us until it has our claim: a
    mesh-only member's reaction never reached the host. The host announces
    to its mesh-only member households, a member to its mesh-only
    co-members — never to a paired household, never to itself."""
    fed = _FakeFederation(confirmed={"paired"})
    sched = _mesh_sched(
        bus,
        queue,
        sync_manager,
        fed,
        [
            _space("sp-ours", owner_instance_id="self"),
            _space("sp-joined", owner_instance_id="host-x"),
        ],
    )
    sched._space_repo._members.update(
        {
            "sp-ours": ["self", "paired", "mesh-member"],
            "sp-joined": ["host-x", "self", "mesh-co-member"],
        }
    )
    announced: list[str] = []

    async def _announce(instance_id: str) -> bool:
        announced.append(instance_id)
        return True

    sched.attach_mesh_announce(_announce)
    assert await sched._tick_mesh_announce() == 0
    assert announced == ["host-x", "mesh-co-member", "mesh-member"]
    assert await sched._tick_mesh_announce() == 0
    assert len(announced) == 3


async def test_a_nudge_announces_to_a_household_that_joined_mid_run(
    bus, queue, sync_manager
):
    """A household that joins after the startup sweep took our claim only
    at the next 30-minute sweep, so a v_98 direct link to it stayed refused
    meanwhile. A nudge (a seat gave it its first member row here) runs the
    same sequential pass now — only the new household is told, households
    told before are not told again. Nudges while a pass runs coalesce into
    one more pass; after ``stop`` a nudge does nothing."""
    fed = _FakeFederation()
    sched = _mesh_sched(
        bus, queue, sync_manager, fed, [_space("sp-ours", owner_instance_id="self")]
    )
    sched._space_repo._members.update({"sp-ours": ["self", "old"]})
    announced: list[str] = []
    gate, entered = asyncio.Event(), asyncio.Event()
    gate.set()

    async def _announce(instance_id: str) -> bool:
        entered.set()
        await gate.wait()
        announced.append(instance_id)
        return True

    async def _drain() -> None:
        if sched._mesh_announce_task is not None:
            await sched._mesh_announce_task

    sched.attach_mesh_announce(_announce)
    await sched._tick_mesh_announce()
    assert announced == ["old"]

    sched._space_repo._members["sp-ours"].append("new-1")
    gate.clear()
    entered.clear()
    sched.nudge_mesh_announce("new-1")
    await asyncio.wait_for(entered.wait(), timeout=1.0)
    # A pass is under way (held at the gate): more nudges coalesce.
    sched._space_repo._members["sp-ours"].append("new-2")
    sched.nudge_mesh_announce("new-2")
    sched.nudge_mesh_announce("new-2")
    gate.set()
    await _drain()
    assert announced == ["old", "new-1", "new-2"]

    await sched.stop()
    sched._space_repo._members["sp-ours"].append("new-3")
    sched.nudge_mesh_announce("new-3")
    await _drain()
    assert announced == ["old", "new-1", "new-2"]


async def test_a_nudge_tells_a_household_told_before_it_left_every_space_here(
    bus, queue, sync_manager
):
    """A nudge names a household that just got its FIRST member row here.
    If we told it our version earlier this run, it has since shared no space
    with us — it dropped our rows (and our version) when one of us left —
    so that telling no longer holds: it is told again, without a restart."""
    fed = _FakeFederation()
    sched = _mesh_sched(
        bus, queue, sync_manager, fed, [_space("sp-ours", owner_instance_id="self")]
    )
    sched._space_repo._members.update({"sp-ours": ["self", "back"]})
    announced: list[str] = []

    async def _announce(instance_id: str) -> bool:
        announced.append(instance_id)
        return True

    sched.attach_mesh_announce(_announce)
    await sched._tick_mesh_announce()
    assert announced == ["back"]
    sched.nudge_mesh_announce("back")
    assert sched._mesh_announce_task is not None
    await sched._mesh_announce_task
    assert announced == ["back", "back"]


async def test_the_sweeps_skip_a_space_none_of_our_people_is_in(
    bus, queue, sync_manager
):
    """A space hosted elsewhere that our last person left (or that ended
    for us) is no space of ours: no confirmed peer is asked for it — not on
    the tick, not on a pairing — whatever rows were left behind. A space we
    host is always ours."""
    fed = _FakeFederation(confirmed={"peer-a"})
    left = _space("sp-left", owner_instance_id="peer-a")
    ended = dataclasses.replace(
        _space("sp-ended", owner_instance_id="peer-a"),
        archived=True,
        archived_reason="dissolved",
    )
    repo = _FakeSpaceRepo(
        spaces_by_type={
            SpaceType.HOUSEHOLD: [_space("sp-ours"), left, ended],
        },
        members_by_space={
            "sp-ours": ["self", "peer-a"],
            "sp-left": ["peer-a"],
            "sp-ended": ["peer-a"],
        },
        local_roles={"sp-left": []},
    )
    sched = SpaceSyncScheduler(
        bus=bus,
        federation=fed,
        federation_repo=_FakeFedRepo([_peer("peer-a")]),
        space_repo=repo,
        queue=queue,
        own_instance_id="self",
        sync_manager=sync_manager,
    )
    sched.wire()
    await queue.start()
    try:
        await sched._tick_sweeps()
        await bus.publish(PairingConfirmed(instance_id="peer-a"))
        await _settle()
    finally:
        await queue.stop()
    assert {b["space_id"] for b in _begins(fed)} == {"sp-ours"}


async def test_a_nudged_pass_leaves_a_failed_household_to_the_tick(
    bus, queue, sync_manager
):
    """A household no route reached stays on the tick's slow-down: frequent
    joins (each a nudge) never probe it more often — a nudged pass tries
    only households never tried yet."""
    fed = _FakeFederation()
    sched = _mesh_sched(
        bus, queue, sync_manager, fed, [_space("sp-ours", owner_instance_id="self")]
    )
    sched._space_repo._members.update({"sp-ours": ["self", "away"]})
    tried: list[str] = []

    async def _announce(instance_id: str) -> bool:
        tried.append(instance_id)
        return instance_id != "away"

    sched.attach_mesh_announce(_announce)
    await sched._tick_mesh_announce()
    assert tried == ["away"]
    sched._space_repo._members["sp-ours"].append("new")
    sched.nudge_mesh_announce("new")
    assert sched._mesh_announce_task is not None
    await sched._mesh_announce_task
    assert tried == ["away", "new"]
    assert sched._mesh_announce_failed == {"away": 1}


async def test_stop_waits_for_a_nudged_pass(bus, queue, sync_manager):
    """``stop`` ends a nudged pass still on its way (one announcement in
    flight is let finish; no further household is told)."""
    fed = _FakeFederation()
    sched = _mesh_sched(
        bus, queue, sync_manager, fed, [_space("sp-ours", owner_instance_id="self")]
    )
    sched._space_repo._members.update({"sp-ours": ["self", "a1", "a2"]})
    started, release = asyncio.Event(), asyncio.Event()
    announced: list[str] = []

    async def _announce(instance_id: str) -> bool:
        started.set()
        await release.wait()
        announced.append(instance_id)
        return True

    sched.attach_mesh_announce(_announce)
    sched.nudge_mesh_announce("a1")
    await asyncio.wait_for(started.wait(), timeout=1.0)
    stopping = asyncio.create_task(sched.stop())
    await asyncio.sleep(0)
    release.set()
    await asyncio.wait_for(stopping, timeout=2.0)
    assert announced == ["a1"]


async def test_mesh_announce_tries_every_seated_household_follower_or_not(
    bus, queue, sync_manager
):
    """P10 (owner 2026-11-27): no follower-specific rule — a follower
    household that came through a GFS is announced to like a member in the
    same position (the old v_96 channel skip is gone)."""
    fed = _FakeFederation(confirmed=set())
    sched = _mesh_sched(
        bus,
        queue,
        sync_manager,
        fed,
        [
            _space("sp-global", owner_instance_id="self"),
            _space("sp-joined", owner_instance_id="host-x"),
        ],
    )
    sched._space_repo._members.update(
        {
            "sp-global": ["self", "mesh-member", "gfs-follower", "both"],
            "sp-joined": ["host-x", "self", "both"],
        }
    )
    announced: list[str] = []

    async def _announce(instance_id: str) -> bool:
        announced.append(instance_id)
        return False

    sched.attach_mesh_announce(_announce)
    for _ in range(scheduler_mod.MAX_MESH_ANNOUNCE_ATTEMPTS + 10):
        await sched._tick_mesh_announce()
    assert {"gfs-follower", "mesh-member", "both", "host-x"} <= set(announced)


async def test_a_household_no_route_reaches_is_announced_to_ever_more_rarely(
    bus, queue, sync_manager, caplog
):
    """A member household with no row and no mesh route (gone, or never
    reachable) was probed, and logged at INFO, on every 30-minute tick for
    the life of the process. After :data:`MAX_MESH_ANNOUNCE_ATTEMPTS` failed
    attempts it no longer counts as pending (the startup retries end) and
    is tried again only every :data:`MESH_ANNOUNCE_SLOW_EVERY` sweeps — it
    is not given up: it may come online, and it needs our version."""
    fed = _FakeFederation(confirmed=set())
    sched = _mesh_sched(
        bus, queue, sync_manager, fed, [_space("sp-1", owner_instance_id="host-x")]
    )
    announced: list[str] = []
    outcome = {"ok": False}

    async def _announce(host: str) -> bool:
        announced.append(host)
        return outcome["ok"]

    sched.attach_mesh_announce(_announce)
    cap = scheduler_mod.MAX_MESH_ANNOUNCE_ATTEMPTS
    slow = scheduler_mod.MESH_ANNOUNCE_SLOW_EVERY
    with caplog.at_level("INFO", logger=scheduler_mod.__name__):
        for _ in range(cap):
            assert await sched._tick_mesh_announce() == 1
        assert len(announced) == cap
        assert caplog.text.count("no route to host-x") == 1
        for _ in range(slow - 1):
            assert await sched._tick_mesh_announce() == 0
        assert len(announced) == cap
        assert await sched._tick_mesh_announce() == 0
        assert len(announced) == cap + 1
        assert caplog.text.count("no route to host-x") == 1
    # It comes online: the next slow attempt delivers, and that is the end.
    outcome["ok"] = True
    for _ in range(slow):
        await sched._tick_mesh_announce()
    assert len(announced) == cap + 2
    for _ in range(2 * slow):
        assert await sched._tick_mesh_announce() == 0
    assert len(announced) == cap + 2


async def test_mesh_announce_failure_does_not_kill_the_tick(bus, queue, sync_manager):
    fed = _FakeFederation(confirmed=set())
    sched = _mesh_sched(
        bus, queue, sync_manager, fed, [_space("sp-1", owner_instance_id="host-x")]
    )

    async def _boom(host: str) -> bool:
        raise RuntimeError("mesh down")

    sched.attach_mesh_announce(_boom)
    assert await sched._tick_mesh_announce() == 1
    await sched._tick_once()
    sync_manager.reap_stale.assert_called_once_with(STALE_SESSION_TTL_SECONDS)


async def test_startup_sweep_retries_an_undelivered_announcement(
    bus, queue, sync_manager
):
    fed = _FakeFederation(confirmed=set())
    sched = _mesh_sched(
        bus, queue, sync_manager, fed, [_space("sp-1", owner_instance_id="host-x")]
    )
    sched.wire()
    # Catch-up already complete: only the announcement keeps the sweep alive.
    await bus.publish(SpaceSyncComplete(space_id="sp-1", from_instance="host-x"))
    calls: list[str] = []

    async def _announce(host: str) -> bool:
        calls.append(host)
        return len(calls) >= 2

    sched.attach_mesh_announce(_announce)
    with (
        patch.object(scheduler_mod, "STARTUP_MESH_CATCHUP_DELAY_SECONDS", 0.01),
        patch.object(
            scheduler_mod, "STARTUP_MESH_CATCHUP_RETRY_DELAYS_S", (0.01, 0.01, 0.01)
        ),
    ):
        await sched._startup_mesh_catchup()
    assert calls == ["host-x", "host-x"]


# ── v_96: a follower syncs like a member; a bare mirror stays quiet ───────


@pytest.mark.parametrize(
    "mirrored",
    [
        [],  # a bare GFS mirror / directory stub, no seat at all
        # Only the host's people, left mirrored by an earlier members sync
        # in ``space_members``: none of them is a seat of ours.
        [SpaceRole.OWNER.value, SpaceRole.MEMBER.value],
    ],
)
async def test_a_seatless_space_host_gets_no_announce_and_no_catchup(
    bus, queue, sync_manager, mirrored
):
    """A space none of our people holds a seat in (a bare mirror) never
    makes us route-discover its host, announce our version to it or ask it
    for a catch-up."""
    fed = _FakeFederation(confirmed=set())
    sched = _mesh_sched(
        bus,
        queue,
        sync_manager,
        fed,
        [_space("sp-followed", owner_instance_id="host-f")],
    )
    sched._space_repo.local_roles["sp-followed"] = []
    sched._space_repo.mirrored_roles["sp-followed"] = mirrored
    sched._space_repo._members["sp-followed"] = ["host-f", "member-f"]
    announced: list[str] = []

    async def _announce(host: str) -> bool:
        announced.append(host)
        return True

    sched.attach_mesh_announce(_announce)
    await sched._tick_once()
    assert await sched._tick_mesh_catchup() == 0
    assert await sched._tick_mesh_announce() == 0
    assert announced == []
    assert fed.mesh_catchups == []


async def test_a_follow_only_space_host_gets_announce_and_catchup_like_a_member(
    bus, queue, sync_manager
):
    """v_96: a follower is a member with the read-only role on every path —
    a space we only follow BEGINs its host exactly as a member's does (the
    provider serves the follower subset)."""
    fed = _FakeFederation(confirmed=set())
    sched = _mesh_sched(
        bus,
        queue,
        sync_manager,
        fed,
        [_space("sp-followed", owner_instance_id="host-f")],
    )
    sched._space_repo.local_roles["sp-followed"] = [SpaceRole.SUBSCRIBER.value]
    announced: list[str] = []

    async def _announce(host: str) -> bool:
        announced.append(host)
        return True

    sched.attach_mesh_announce(_announce)
    await sched._tick_once()
    assert announced == ["host-f"]
    assert fed.mesh_catchups == [("sp-followed", "host-f")]


async def test_a_member_space_host_still_gets_announce_and_catchup(
    bus, queue, sync_manager
):
    """A household holding a real seat (here alongside a follower seat of
    another local user) keeps both sweeps."""
    fed = _FakeFederation(confirmed=set())
    sched = _mesh_sched(
        bus,
        queue,
        sync_manager,
        fed,
        [_space("sp-member", owner_instance_id="host-m")],
    )
    sched._space_repo.local_roles["sp-member"] = [
        SpaceRole.SUBSCRIBER.value,
        SpaceRole.MEMBER.value,
    ]
    announced: list[str] = []

    async def _announce(host: str) -> bool:
        announced.append(host)
        return True

    sched.attach_mesh_announce(_announce)
    await sched._tick_once()
    assert announced == ["host-m"]
    assert fed.mesh_catchups == [("sp-member", "host-m")]


# ── Migration 0093: the trusted inviting admin is a mesh target too ───────


@pytest.mark.parametrize("delegation", [True, False])
async def test_mesh_catchup_also_asks_the_trusted_inviting_admin(db, delegation):
    """A household a delegated admin invited may be unknown to the owner (or
    the owner offline): the catch-up also goes to the inviting admin while it
    is host-equivalent here — never once delegation is off. The authority
    echo stays the owner's."""
    spaces = SqliteSpaceRepo(db)
    seats = SqliteSpaceRemoteMemberRepo(db)
    await db.enqueue(
        "INSERT INTO users(username, user_id, display_name) VALUES('joe','u-joe','J')"
    )
    await spaces.save(
        Space(
            id="sp-inv",
            name="S",
            owner_instance_id="owner-hh",
            owner_username="o",
            identity_public_key="aa" * 32,
            config_sequence=1,
            features=SpaceFeatures(delegated_admin_authority=delegation),
            space_type=SpaceType.PRIVATE,
            join_mode=JoinMode.INVITE_ONLY,
        )
    )
    await spaces.save_member(
        SpaceMember(space_id="sp-inv", user_id="u-joe", role="member", joined_at="t")
    )
    await seats.add(
        space_id="sp-inv",
        instance_id="admin-hh",
        user_id="u-admin",
        user_pk=None,
        display_name="A",
        role=SpaceRole.ADMIN.value,
    )
    await spaces.set_invited_by("sp-inv", "admin-hh", 0)
    now_ms = int(datetime.now(UTC).timestamp() * 1000)
    await spaces.set_owner_statement(
        "sp-inv",
        json.dumps(
            {"authority_pk": "aa" * 32, "authority_key_epoch": 0, "issued_at": now_ms}
        ),
    )
    fed = MagicMock()
    fed.is_confirmed_peer = AsyncMock(return_value=False)
    fed.begin_mesh_catchup_sync = AsyncMock(return_value=True)
    sched = SpaceSyncScheduler(
        bus=EventBus(),
        federation=fed,
        federation_repo=MagicMock(),
        space_repo=spaces,
        queue=MagicMock(),
        own_instance_id="self",
        sync_manager=MagicMock(),
        seat_repo=seats,
    )
    await sched._tick_mesh_catchup()
    calls = {
        c.kwargs["host_instance_id"]: c.kwargs.get("extra_payload")
        for c in fed.begin_mesh_catchup_sync.await_args_list
    }
    expected = {"owner-hh", "admin-hh"} if delegation else {"owner-hh"}
    assert set(calls) == expected
    if delegation:
        assert calls["admin-hh"] is None


# ─── Joined a paired household's space: ask now (trigger 9) ──────────


def _join_sched(bus, queue, sync_manager, fed, *, owner="host", applied=None):
    return SpaceSyncScheduler(
        bus=bus,
        federation=fed,
        federation_repo=_FakeFedRepo([]),
        space_repo=_FakeSpaceRepo(
            spaces_by_type={
                SpaceType.HOUSEHOLD: [_space("sp", owner_instance_id=owner)]
            },
            members_by_space={"sp": [owner]},
        ),
        queue=queue,
        own_instance_id="self",
        sync_manager=sync_manager,
        applied_seqs=applied,
    )


async def _answered(bus, queue, *, space_id="sp"):
    """A local person took a seat in ``space_id`` — by an accepted invite, a
    redeemed invite link or an approved join request: every path publishes
    the one :class:`SpaceMemberJoined`."""
    await queue.start()
    try:
        await bus.publish(SpaceMemberJoined(space_id=space_id, user_id="oma"))
        await _settle()
    finally:
        await queue.stop()


async def test_joining_a_paired_hosts_space_asks_for_it_now(bus, queue, sync_manager):
    """A new member household used to hold an empty space (no albums, so a
    photo shared into one was refused) until its next periodic tick."""
    fed = _FakeFederation(confirmed={"host"})
    sched = _join_sched(bus, queue, sync_manager, fed, applied=_Applied({}))
    sched.wire()
    await _answered(bus, queue)
    (begin,) = _begins(fed)
    assert (begin["to"], begin["payload"]["space_id"]) == ("host", "sp")
    assert begin["payload"]["sync_mode"] == "initial"
    assert fed.mesh_catchups == []


async def test_several_people_joining_at_once_ask_once(bus, queue, sync_manager):
    """A burst of seats in one space (a family redeeming one link) before any
    stream applied: one BEGIN to the host, not one per person."""
    fed = _FakeFederation(confirmed={"host"})
    sched = _join_sched(bus, queue, sync_manager, fed, applied=_Applied({}))
    sched.wire()
    await queue.start()
    try:
        for user in ("oma", "opa", "kind"):
            await bus.publish(SpaceMemberJoined(space_id="sp", user_id=user))
        await _settle()
    finally:
        await queue.stop()
    assert len(_begins(fed)) == 1


async def test_joining_asks_nothing_once_a_stream_applied_cleanly(
    bus, queue, sync_manager
):
    """A second person of a household already in the space: its copy is
    current, the periodic tick keeps it so."""
    fed = _FakeFederation(confirmed={"host"})
    sched = _join_sched(
        bus, queue, sync_manager, fed, applied=_Applied({("sp", "host"): 7})
    )
    sched.wire()
    await _answered(bus, queue)
    assert _begins(fed) == []


@pytest.mark.parametrize(
    ("owner", "confirmed", "space_id"),
    [
        ("self", {"host"}, "sp"),  # our own space
        ("host", set(), "sp"),  # mesh-only host: the accept's own catch-up
        ("host", {"host"}, "unknown"),  # no such space here
    ],
)
async def test_joining_asks_nothing_when_there_is_no_paired_host(
    bus, queue, sync_manager, owner, confirmed, space_id
):
    fed = _FakeFederation(confirmed=confirmed)
    sched = _join_sched(bus, queue, sync_manager, fed, owner=owner)
    sched.wire()
    await _answered(bus, queue, space_id=space_id)
    assert _begins(fed) == []
    assert fed.mesh_catchups == []


async def test_joining_survives_a_failing_lookup(bus, queue, sync_manager, caplog):
    fed = _FakeFederation(confirmed={"host"})
    sched = _join_sched(bus, queue, sync_manager, fed, applied=_Applied({}, fail=True))
    sched.wire()
    await _answered(bus, queue)
    assert _begins(fed) == []
    assert "could not be asked for" in caplog.text


async def test_an_interrupted_stream_is_asked_again_in_its_mode(
    bus, queue, sync_manager, monkeypatch
):
    """The DataChannel closed before the sentinel (the host restarted): the
    deferred retry asks again, as the cut stream was asked for."""
    monkeypatch.setattr(scheduler_mod, "DEFERRED_SYNC_RETRY_S", 0.01)
    fed = _FakeFederation(confirmed={"host"})
    sched = _plain_sched(bus, queue, sync_manager, fed)
    sched.wire()
    await queue.start()
    try:
        await bus.publish(
            SpaceSyncDeferred(
                space_id="sp",
                provider_instance_id="host",
                sync_mode="initial",
                sync_id="cut",
                reason="interrupted",
            )
        )
        for _ in range(100):
            if fed.sent:
                break
            await asyncio.sleep(0.01)
    finally:
        await sched.stop()
        await queue.stop()
    (begin,) = fed.sent
    assert (begin["to"], begin["payload"]["sync_mode"]) == ("host", "initial")


# ─── v_92: trusted helpers while the host is offline ─────────────────────


class _HelperSpaceRepo(_FakeSpaceRepo):
    async def get_invited_by(self, space_id):
        return None


class _Seats:
    """``list_instances_with_roles`` over a fixed roster mirror."""

    def __init__(self, helpers: list[str]) -> None:
        self.helpers = helpers
        self.asked: list[tuple[str, frozenset[str]]] = []

    async def list_instances_with_roles(self, space_id, roles):
        self.asked.append((space_id, frozenset(roles)))
        return list(self.helpers)


class _Resume:
    def __init__(self) -> None:
        self.requests: list[dict] = []
        self.fail = False
        #: whether the send was refused (``False``, nothing raised).
        self.refuse = False
        #: the ``upto`` row marks each newest-row lookup was made with.
        self.asked_upto: list[tuple[int, int] | None] = []

    async def send_request(self, *, space_id, instance_id, since) -> bool:
        self.requests.append(
            {"space_id": space_id, "instance_id": instance_id, "since": since}
        )
        if self.fail:
            raise RuntimeError("no route")
        return not self.refuse


def _helper_sched(
    bus,
    queue,
    sync_manager,
    *,
    helpers: list[str],
    owner: str = "host",
    authority: bool = False,
    own_instance_id: str = "self",
    space_type: SpaceType = SpaceType.PRIVATE,
    newest: dict[str, str | list[tuple[int, str]]] | None = None,
    marks: tuple[int, int] | None = None,
):

    held = newest if newest is not None else {}

    fed = _FakeFederation(confirmed={"host"})
    sched = SpaceSyncScheduler(
        bus=bus,
        federation=fed,
        federation_repo=_FakeFedRepo([_peer("host")]),
        space_repo=_HelperSpaceRepo(
            spaces_by_type={space_type: [_space("sp-1", owner_instance_id=owner)]},
            members_by_space={"sp-1": ["host"]},
        ),
        queue=queue,
        own_instance_id=own_instance_id,
        sync_manager=sync_manager,
        seat_repo=_Seats(helpers),
    )
    contact = HostContact()
    resume = _Resume()

    async def _authority(space_id: str) -> bool:
        return authority

    async def _newest(
        space_id: str, instance_id: str, *, upto: tuple[int, int] | None = None
    ) -> str | None:
        """Like ``newest_from_household``: *rows* are ``(rowid, created_at)``
        (or one ``created_at`` stored before boot); a row stored after the
        boot marks *upto* never counts, whatever its stamp."""
        resume.asked_upto.append(upto)
        rows = held.get(instance_id)
        if rows is None:
            return None
        listed = [(1, rows)] if isinstance(rows, str) else rows
        kept = [at for rowid, at in listed if upto is None or rowid <= upto[0]]
        return max(kept) if kept else None

    sched.attach_helpers(
        host_contact=contact,
        resume=resume,
        roster_authority=_authority,
        newest_from=_newest,
    )
    # The app sets the boot marks at startup.
    sched.set_row_marks(marks if marks is not None else (10**9, 10**9))
    return sched, contact, resume


async def _round(sched, *, later: bool = True) -> None:
    """One periodic tick with its queued BEGINs actually sent (the queue
    drains on stop). Ticks are 30 min apart: an unanswered BEGIN of the
    last one is past its in-flight TTL by the next (without that, a BEGIN
    of the space still in flight is skipped, never sent over it).
    ``later=False``: the slots a test set up are live now."""
    for held in sched._inflight.values() if later else ():
        for sync_id, (space_id, at) in list(held.items()):
            held[sync_id] = (space_id, at - scheduler_mod.INFLIGHT_BEGIN_TTL_S - 1)
    await sched._queue.start()
    await sched._tick_once()
    await sched._queue.stop()


async def _wait_checks(sched) -> None:
    await asyncio.gather(*list(sched._helper_checks.values()))


@pytest.fixture
def quick_answer_wait(monkeypatch):
    monkeypatch.setattr(scheduler_mod, "HOST_ANSWER_WAIT_S", 0.01)


async def test_a_silent_host_sends_one_helper_the_bounded_resume(
    bus, queue, sync_manager, quick_answer_wait
):
    """The tick asks the host first (its BEGIN); no answer within
    HOST_ANSWER_WAIT_S → ONE trusted helper (never us, never the host) gets
    SPACE_SYNC_RESUME since 30 days ago (nothing heard yet)."""
    sched, _contact, resume = _helper_sched(
        bus, queue, sync_manager, helpers=["self", "host", "mod-b", "admin-a"]
    )
    await _round(sched)
    await _wait_checks(sched)
    [request] = resume.requests
    assert request["space_id"] == "sp-1"
    assert request["instance_id"] == "admin-a"
    floor = datetime.now(UTC) - timedelta(days=30)
    assert abs(datetime.fromisoformat(request["since"]) - floor) < timedelta(minutes=1)
    assert sched._seat_repo.asked == [
        ("sp-1", frozenset({SpaceRole.ADMIN.value, SpaceRole.MODERATOR.value}))
    ]


async def test_a_global_spaces_member_syncs_and_falls_back_to_a_helper(
    bus, queue, sync_manager, quick_answer_wait
):
    """A GLOBAL space is a space like any other for its members (a household
    seated from an invite link included): the tick asks its host, and a
    silent host sends one helper the resume."""
    sched, _contact, resume = _helper_sched(
        bus, queue, sync_manager, helpers=["mod-d"], space_type=SpaceType.GLOBAL
    )
    await _round(sched)
    await _wait_checks(sched)
    assert [s["to"] for s in sched._federation.sent] == ["host"]
    assert [r["instance_id"] for r in resume.requests] == ["mod-d"]


async def test_a_followed_global_space_begins_its_host_like_a_member(
    bus, queue, sync_manager, quick_answer_wait
):
    """v_96: a GLOBAL space we only follow BEGINs its host like a member's;
    a silent host sends a helper the resume, which the helper answers only
    for a writer household (``member_gate``) — the follower subset comes
    from the roster authority."""
    sched, _contact, resume = _helper_sched(
        bus, queue, sync_manager, helpers=["mod-d"], space_type=SpaceType.GLOBAL
    )
    sched._space_repo.local_roles["sp-1"] = [SpaceRole.SUBSCRIBER.value]
    await _round(sched)
    await _wait_checks(sched)
    assert [s["to"] for s in sched._federation.sent] == ["host"]
    assert [r["instance_id"] for r in resume.requests] == ["mod-d"]


async def test_a_host_that_answered_gets_no_fallback(
    bus, queue, sync_manager, monkeypatch
):
    monkeypatch.setattr(scheduler_mod, "HOST_ANSWER_WAIT_S", 0.05)
    sched, contact, resume = _helper_sched(
        bus, queue, sync_manager, helpers=["admin-a"]
    )
    await _round(sched)
    contact.heard("sp-1")  # the receiver saw the host's sentinel
    await _wait_checks(sched)
    assert resume.requests == []


async def test_the_resume_asks_since_the_host_was_last_heard(
    bus, queue, sync_manager, quick_answer_wait
):
    sched, contact, resume = _helper_sched(
        bus, queue, sync_manager, helpers=["admin-a"]
    )
    contact.heard("sp-1")  # heard once, before this round's BEGIN
    last = contact.last_heard_iso("sp-1")
    await _round(sched)
    await _wait_checks(sched)
    assert [r["since"] for r in resume.requests] == [last]


async def test_each_helper_is_asked_from_its_own_peoples_newest_row(
    bus, queue, sync_manager, quick_answer_wait
):
    """A helper replays only its own people's rows, so its resume starts at
    the newest row this household holds from ITS people (minus the fixed
    overlap) — read from the database, never from an ask to another
    helper. Rotating A → B asks B from B's own point. The rows are dated
    relative to now: a fixed date falls behind the ``RESUME_MAX_AGE_S``
    floor as the calendar moves on."""
    newest_a = (datetime.now(UTC) - timedelta(hours=3)).replace(microsecond=0)
    newest_b = (datetime.now(UTC) - timedelta(days=5)).replace(microsecond=0)
    sched, _contact, resume = _helper_sched(
        bus,
        queue,
        sync_manager,
        helpers=["mod-b", "admin-a"],
        own_instance_id="member-a",  # starts on admin-a
        newest={
            "admin-a": newest_a.strftime("%Y-%m-%d %H:%M:%S"),
            "mod-b": newest_b.strftime("%Y-%m-%d %H:%M:%S"),
        },
    )
    for _ in range(2):
        await _round(sched)
        await _wait_checks(sched)
    overlap = timedelta(seconds=scheduler_mod.HELPER_OVERLAP_S)
    assert [
        (r["instance_id"], datetime.fromisoformat(r["since"])) for r in resume.requests
    ] == [
        ("admin-a", newest_a - overlap),
        ("mod-b", newest_b - overlap),
    ]
    assert scheduler_mod.HELPER_OVERLAP_S == 5 * 60


async def test_a_restart_starts_from_the_rows_held_not_30_days_back(
    bus, queue, sync_manager, quick_answer_wait
):
    """A fresh HostContact (a restart: nothing heard, nothing asked) still
    starts at the helper's newest row held here."""
    recent = (datetime.now(UTC) - timedelta(hours=3)).strftime("%Y-%m-%d %H:%M:%S")
    sched, _contact, resume = _helper_sched(
        bus, queue, sync_manager, helpers=["admin-a"], newest={"admin-a": recent}
    )
    await _round(sched)
    await _wait_checks(sched)
    [request] = resume.requests
    since = datetime.fromisoformat(request["since"])
    assert since == datetime.fromisoformat(recent).replace(tzinfo=UTC) - timedelta(
        seconds=scheduler_mod.HELPER_OVERLAP_S
    )


async def test_a_row_older_than_30_days_is_clamped_to_the_floor(
    bus, queue, sync_manager, quick_answer_wait
):
    sched, _contact, resume = _helper_sched(
        bus,
        queue,
        sync_manager,
        helpers=["admin-a"],
        newest={"admin-a": "2020-01-01 00:00:00"},
    )
    await _round(sched)
    await _wait_checks(sched)
    floor = datetime.now(UTC) - timedelta(days=30)
    since = datetime.fromisoformat(resume.requests[0]["since"])
    assert abs(since - floor) < timedelta(minutes=1)


async def test_only_rows_stored_before_boot_count_whatever_their_stamp(
    bus, queue, sync_manager, quick_answer_wait
):
    """The boot marks (MAX(rowid) taken in ``start()``) decide which rows
    count — not their ``created_at``: a gap row that arrives after the
    restart with an OLDER stamp than the newest pre-boot row, or a live
    post, must not move ``since`` past rows still missing."""
    pre_boot = (datetime.now(UTC) - timedelta(days=2)).strftime("%Y-%m-%d %H:%M:%S")
    late_gap = (datetime.now(UTC) - timedelta(days=1)).strftime("%Y-%m-%d %H:%M:%S")
    live = datetime.now(UTC).strftime("%Y-%m-%d %H:%M:%S")
    sched, _contact, resume = _helper_sched(
        bus,
        queue,
        sync_manager,
        helpers=["admin-a"],
        newest={"admin-a": [(5, pre_boot), (9, late_gap), (10, live)]},
        marks=(7, 7),
    )
    await _round(sched)
    await _wait_checks(sched)
    [request] = resume.requests
    assert resume.asked_upto == [(7, 7)]
    assert datetime.fromisoformat(request["since"]) == datetime.fromisoformat(
        pre_boot
    ).replace(tzinfo=UTC) - timedelta(seconds=scheduler_mod.HELPER_OVERLAP_S)


async def test_a_silent_hosts_second_round_asks_only_since_the_first(
    bus, queue, sync_manager, quick_answer_wait
):
    """Delta per round: while the host stays silent, the next ask to the
    same helper starts at the previous SUCCESSFUL ask minus the overlap —
    not again at the database point (no 500-rows-per-resource replay every
    30 minutes)."""
    sched, _contact, resume = _helper_sched(
        bus,
        queue,
        sync_manager,
        helpers=["admin-a"],
        newest={"admin-a": "2026-01-01 00:00:00"},
    )
    await _round(sched)
    await _wait_checks(sched)
    first_at = datetime.now(UTC)
    await _round(sched)
    await _wait_checks(sched)
    first, second = (datetime.fromisoformat(r["since"]) for r in resume.requests)
    overlap = timedelta(seconds=scheduler_mod.HELPER_OVERLAP_S)
    assert second > first
    assert abs(second - (first_at - overlap)) < timedelta(seconds=5)


async def test_a_refused_or_failed_ask_does_not_move_the_next_since(
    bus, queue, sync_manager, quick_answer_wait
):
    """Only a successful send counts as asked: a refused (``False``) or
    failed send leaves the next round at the database point."""
    recent = (datetime.now(UTC) - timedelta(days=1)).strftime("%Y-%m-%d %H:%M:%S")
    for how in ("refuse", "fail"):
        sched, _contact, resume = _helper_sched(
            bus,
            queue,
            sync_manager,
            helpers=["admin-a"],
            newest={"admin-a": recent},
        )
        setattr(resume, how, True)
        await _round(sched)
        await _wait_checks(sched)
        setattr(resume, how, False)
        await _round(sched)
        await _wait_checks(sched)
        first, second = (r["since"] for r in resume.requests)
        assert first == second, how


def test_since_never_lies_in_the_future():
    """A helper whose clock runs ahead cannot push ``since`` past now."""
    ahead = (datetime.now(UTC) + timedelta(days=2)).strftime("%Y-%m-%d %H:%M:%S")
    since = datetime.fromisoformat(scheduler_mod._resume_since(None, ahead, None))
    assert since <= datetime.now(UTC)


async def test_an_unanswered_round_marks_the_host_silent(
    bus, queue, sync_manager, quick_answer_wait
):
    """The scheduler's notion of a silent host is what SPACE_MEDIA_WANTED
    reads before it asks a helper; the host's next answer — or any verified
    event from the household it waited on — clears it; a helper's does not."""
    sched, contact, _resume = _helper_sched(
        bus, queue, sync_manager, helpers=["admin-a"]
    )
    assert not contact.is_silent("sp-1")
    await _round(sched)
    await _wait_checks(sched)
    assert contact.is_silent("sp-1")
    contact.heard("sp-1")
    assert not contact.is_silent("sp-1")
    await _round(sched)
    await _wait_checks(sched)
    assert contact.is_silent("sp-1")
    contact.heard_from("sp-1", "admin-a")
    assert contact.is_silent("sp-1")
    contact.heard_from("sp-1", "host")
    assert not contact.is_silent("sp-1")


async def test_a_host_heard_after_the_helper_ask_moves_since_forward(
    bus, queue, sync_manager, quick_answer_wait
):
    """``since`` = the newest of: the host's last answer, the helper's
    people's newest row here minus the overlap, 30 days ago."""
    sched, contact, resume = _helper_sched(
        bus,
        queue,
        sync_manager,
        helpers=["admin-a"],
        newest={"admin-a": "2026-01-01 00:00:00"},
    )
    await _round(sched)
    await _wait_checks(sched)
    contact.heard("sp-1")  # the host came back once, then went silent again
    last = contact.last_heard_iso("sp-1")
    await _round(sched)
    await _wait_checks(sched)
    assert resume.requests[-1]["since"] == last


async def test_the_helper_rotates_one_step_per_round(
    bus, queue, sync_manager, quick_answer_wait
):
    sched, _contact, resume = _helper_sched(
        bus, queue, sync_manager, helpers=["mod-b", "admin-a"]
    )
    for _ in range(3):
        await _round(sched)
        await _wait_checks(sched)
    assert [r["instance_id"] for r in resume.requests] == [
        "admin-a",
        "mod-b",
        "admin-a",
    ]


async def test_no_helper_means_nothing_is_sent(
    bus, queue, sync_manager, quick_answer_wait, caplog
):

    sched, _contact, resume = _helper_sched(
        bus, queue, sync_manager, helpers=["self", "host"]
    )
    with caplog.at_level(logging.INFO, logger=scheduler_mod.__name__):
        await _round(sched)
        await _wait_checks(sched)
    assert resume.requests == []
    assert sum("no trusted helper" in r.getMessage() for r in caplog.records) == 1


@pytest.mark.parametrize(("owner", "authority"), [("self", False), ("host", True)])
async def test_a_host_equivalent_household_never_falls_back(
    bus, queue, sync_manager, quick_answer_wait, owner, authority
):
    """We host the space, or hold its roster authority (a seed-holding
    delegated admin): nobody to fall back from."""
    sched, contact, resume = _helper_sched(
        bus,
        queue,
        sync_manager,
        helpers=["admin-a"],
        owner=owner,
        authority=authority,
    )
    await _round(sched)
    await _wait_checks(sched)
    assert resume.requests == []
    assert not contact.is_silent("sp-1")
    assert sched._helper_checks == {}


async def test_a_roster_authority_household_records_its_silent_host(
    bus, queue, sync_manager, quick_answer_wait
):
    """Holding the roster authority means no helper fallback — but the
    owner going silent is still what the member reads ("host offline"):
    the silence check runs for every space we hold a member seat in."""
    sched, contact, resume = _helper_sched(
        bus, queue, sync_manager, helpers=["admin-a"], authority=True
    )
    status = _Unreachable()
    sched.attach_status(status)
    await _round(sched)
    await _wait_checks(sched)
    assert status.calls == [("sp-1", frozenset({"host"}))]
    assert resume.requests == []
    assert not contact.is_silent("sp-1")


async def test_a_space_hosted_here_records_no_silent_host(
    bus, queue, sync_manager, quick_answer_wait
):
    sched, _contact, _resume = _helper_sched(
        bus, queue, sync_manager, helpers=["admin-a"], owner="self"
    )
    status = _Unreachable()
    sched.attach_status(status)
    await _round(sched)
    await _wait_checks(sched)
    assert status.calls == []


async def test_a_caught_up_mesh_only_host_is_asked_every_tick_and_waited_for(
    bus, queue, sync_manager, quick_answer_wait
):
    """Every member is equal: a mesh-only host whose catch-up completed
    still gets the small incremental BEGIN each tick (as a paired host
    does), so its silence sends one helper the resume."""
    sched, _contact, resume = _helper_sched(
        bus, queue, sync_manager, helpers=["admin-a"]
    )
    sched._federation.confirmed = set()
    sched._federation_repo = _FakeFedRepo([])
    sched._mesh_catchup_done.add(("sp-1", "host"))
    await _round(sched)
    await _wait_checks(sched)
    assert sched._federation.mesh_catchups == [("sp-1", "host")]
    assert sched._federation.mesh_fields[0]["sync_mode"] == "incremental"
    assert [r["instance_id"] for r in resume.requests] == ["admin-a"]


async def test_a_capped_mesh_only_host_still_gets_the_incremental_begin(
    bus, queue, sync_manager, quick_answer_wait
):
    """The attempt cap is for the FULL catch-up only: past it the host gets
    the incremental BEGIN each tick, and its silence reaches a helper."""
    sched, _contact, resume = _helper_sched(
        bus, queue, sync_manager, helpers=["admin-a"]
    )
    sched._federation.confirmed = set()
    sched._federation_repo = _FakeFedRepo([])
    sched._mesh_catchup_attempts[("sp-1", "host")] = MAX_MESH_CATCHUP_ATTEMPTS
    await _round(sched)
    await _wait_checks(sched)
    assert sched._federation.mesh_fields == [
        {
            "sync_mode": "incremental",
            "dir_seq": None,
            "have_seq": None,
            "mod_held": None,
            "roster_digest": None,
            "page_ref": None,
            "buckets": None,
            "have": None,
        }
    ]
    assert sched._mesh_catchup_attempts[("sp-1", "host")] == MAX_MESH_CATCHUP_ATTEMPTS
    assert [r["instance_id"] for r in resume.requests] == ["admin-a"]


async def test_a_mesh_host_with_no_route_still_reaches_a_helper(
    bus, queue, sync_manager, quick_answer_wait
):
    """A BEGIN that found no route is never answered: the helper is asked."""
    sched, _contact, resume = _helper_sched(
        bus, queue, sync_manager, helpers=["admin-a"]
    )
    sched._federation.confirmed = set()
    sched._federation_repo = _FakeFedRepo([])
    sched._federation.catchup_ships = False
    sched._mesh_catchup_done.add(("sp-1", "host"))
    await _round(sched)
    await _wait_checks(sched)
    assert [r["instance_id"] for r in resume.requests] == ["admin-a"]


async def test_a_helper_below_v92_is_never_asked_for_a_resume(
    bus, queue, sync_manager, quick_answer_wait, caplog
):
    """A helper below v_92 would replay everyone's rows: only v_92 helpers
    (``space_member_supports``) are picked; none → wait for the host."""

    sched, _contact, resume = _helper_sched(
        bus, queue, sync_manager, helpers=["admin-a", "mod-b"]
    )
    sched._federation.older = {"admin-a"}
    await _round(sched)
    await _wait_checks(sched)
    assert [r["instance_id"] for r in resume.requests] == ["mod-b"]
    assert (
        "admin-a",
        scheduler_mod.FederationCapability.MIN_FOR_SPACE_MEDIA_WANTED,
    ) in sched._federation.version_asks
    sched._federation.older = {"admin-a", "mod-b"}
    with caplog.at_level(logging.INFO, logger=scheduler_mod.__name__):
        await _round(sched)
        await _wait_checks(sched)
    assert len(resume.requests) == 1
    assert any("no trusted helper" in r.getMessage() for r in caplog.records)


async def test_a_mesh_only_hosts_catch_up_begin_is_waited_for(
    bus, queue, sync_manager, quick_answer_wait
):
    sched, _contact, resume = _helper_sched(
        bus, queue, sync_manager, helpers=["admin-a"]
    )
    sched._federation.confirmed = set()
    sched._federation_repo = _FakeFedRepo([])
    await _round(sched)
    await _wait_checks(sched)
    assert sched._federation.mesh_catchups == [("sp-1", "host")]
    assert [r["instance_id"] for r in resume.requests] == ["admin-a"]


async def test_stop_ends_a_pending_check_without_a_fallback(
    bus, queue, sync_manager, monkeypatch
):
    monkeypatch.setattr(scheduler_mod, "HOST_ANSWER_WAIT_S", 30.0)
    sched, _contact, resume = _helper_sched(
        bus, queue, sync_manager, helpers=["admin-a"]
    )
    await _round(sched)
    assert len(sched._helper_checks) == 1
    await sched.stop()
    assert sched._helper_checks == {}
    assert resume.requests == []


async def test_one_check_per_space_at_a_time(bus, queue, sync_manager, monkeypatch):
    monkeypatch.setattr(scheduler_mod, "HOST_ANSWER_WAIT_S", 0.05)
    sched, _contact, resume = _helper_sched(
        bus, queue, sync_manager, helpers=["admin-a"]
    )
    await _round(sched)
    await _round(sched)
    assert len(sched._helper_checks) == 1
    await _wait_checks(sched)
    assert len(resume.requests) == 1


async def test_a_hosts_capacity_deferral_counts_as_its_answer(bus, queue, sync_manager):
    sched, contact, _resume = _helper_sched(
        bus, queue, sync_manager, helpers=["admin-a"]
    )
    t0 = contact.now()
    await sched._on_sync_deferred(
        SpaceSyncDeferred(
            space_id="sp-1",
            provider_instance_id="admin-a",
            sync_mode="incremental",
            sync_id="s-1",
        )
    )
    assert not contact.heard_since("sp-1", t0)
    await sched._on_sync_deferred(
        SpaceSyncDeferred(
            space_id="sp-1",
            provider_instance_id="host",
            sync_mode="incremental",
            sync_id="s-2",
        )
    )
    assert contact.heard_since("sp-1", t0)
    await sched.stop()


@pytest.mark.parametrize(
    ("reason", "answer", "retried"),
    [
        ("too_many_sessions", True, True),
        ("node_capacity", True, True),
        ("rate_limited", True, False),
        ("interrupted", False, True),
    ],
)
async def test_any_refusal_from_the_host_is_its_answer(
    bus, queue, sync_manager, reason, answer, retried
):
    """Every signed refusal of our BEGIN by the host (no free slot, the
    hourly budget spent) shows it is online — no helper. A stream cut
    noticed on our side (``interrupted``) is not an answer. Only a
    capacity refusal (or a cut) is asked again shortly: a rate-limited
    BEGIN would only be refused again, so it waits for the next tick."""
    sched, contact, _resume = _helper_sched(
        bus, queue, sync_manager, helpers=["admin-a"]
    )
    t0 = contact.now()
    await sched._on_sync_deferred(
        SpaceSyncDeferred(
            space_id="sp-1",
            provider_instance_id="host",
            sync_mode="incremental",
            sync_id="s-1",
            reason=reason,
        )
    )
    assert contact.heard_since("sp-1", t0) is answer
    assert bool(sched._deferred_tasks) is retried
    await sched.stop()


async def test_households_start_on_different_helpers(
    bus, sync_manager, quick_answer_wait
):
    """Every member of a silent space sorts the same helper list; a stable
    per-household offset (sha256 of our id + the space) spreads them over
    the helpers instead of sending all of them to the first one."""
    picks = []
    for own in ("member-a", "member-b"):
        sched, _contact, resume = _helper_sched(
            bus,
            ReconnectSyncQueue(concurrency=2),
            sync_manager,
            helpers=["admin-a", "mod-b"],
            own_instance_id=own,
        )
        await _round(sched)
        await _wait_checks(sched)
        picks.append(resume.requests[0]["instance_id"])
    assert picks == ["admin-a", "mod-b"]
    # The offset is stable, and the household still rotates from there.
    sched, _contact, resume = _helper_sched(
        bus,
        ReconnectSyncQueue(concurrency=2),
        sync_manager,
        helpers=["admin-a", "mod-b"],
        own_instance_id="member-b",
    )
    for _ in range(3):
        await _round(sched)
        await _wait_checks(sched)
    assert [r["instance_id"] for r in resume.requests] == [
        "mod-b",
        "admin-a",
        "mod-b",
    ]


async def test_the_wait_starts_when_the_begin_goes_out_not_when_queued(
    bus, queue, sync_manager, quick_answer_wait
):
    """The tick only queues the host's BEGIN; nothing waits for an answer
    until the queue actually sends it."""
    sched, _contact, resume = _helper_sched(
        bus, queue, sync_manager, helpers=["admin-a"]
    )
    await sched._tick_once()  # queue not running: the BEGIN is not sent
    await asyncio.sleep(0.05)
    assert sched._helper_checks == {}
    assert resume.requests == []
    await queue.start()
    await queue.stop()  # now it goes out — and the wait starts
    assert sched._federation.sent
    await _wait_checks(sched)
    assert [r["instance_id"] for r in resume.requests] == ["admin-a"]


async def test_a_parked_begin_causes_no_fallback(
    bus, queue, sync_manager, quick_answer_wait
):
    """All our slots at the host are held: the BEGIN waits for one and is
    not sent — no answer is due, so no helper is asked."""
    sched, _contact, resume = _helper_sched(
        bus, queue, sync_manager, helpers=["admin-a"]
    )
    sched._inflight["host"] = {
        f"held-{i}": ("sp-other", time.monotonic())
        for i in range(scheduler_mod.MAX_ACTIVE_SESSIONS_PER_INSTANCE)
    }
    await _round(sched, later=False)
    await _wait_checks(sched)
    assert sched._federation.sent == []
    assert sched._helper_checks == {}
    assert resume.requests == []
    await sched.stop()


async def test_a_skipped_begin_causes_no_fallback(
    bus, queue, sync_manager, quick_answer_wait
):
    """The host's row is gone when the queue runs the BEGIN: it is skipped,
    never sent — no fallback."""
    sched, _contact, resume = _helper_sched(
        bus, queue, sync_manager, helpers=["admin-a"]
    )
    sched._federation_repo.gone.add("host")
    await _round(sched)
    await _wait_checks(sched)
    assert sched._federation.sent == []
    assert resume.requests == []


async def test_a_silent_host_starts_the_verified_member_fetch(
    bus, queue, sync_manager, quick_answer_wait
):
    """Sync pages Phase 3: the round that finds the hosts silent also tells
    the page service — even without boot marks (the fetch is verified, it
    needs no resume start); a host that answers starts nothing."""
    silent: list[str] = []
    sched, contact, _resume = _helper_sched(bus, queue, sync_manager, helpers=[])
    sched._row_marks = None
    sched.attach_host_silent(silent.append)
    await _round(sched)
    await _wait_checks(sched)
    assert silent == ["sp-1"] and contact.is_silent("sp-1")


async def test_a_host_that_answers_starts_no_member_fetch(
    bus, queue, sync_manager, monkeypatch
):
    monkeypatch.setattr(scheduler_mod, "HOST_ANSWER_WAIT_S", 0.3)
    silent: list[str] = []
    sched, contact, _resume = _helper_sched(bus, queue, sync_manager, helpers=[])
    sched.attach_host_silent(silent.append)
    await _round(sched)
    contact.heard("sp-1")  # the host's sentinel lands within the wait
    await _wait_checks(sched)
    assert silent == []


async def test_no_helper_is_asked_when_the_boot_marks_could_not_be_read(
    bus, queue, sync_manager, quick_answer_wait
):
    """Without the boot cut a helper resume could start past rows still
    missing: no marks (the startup read failed, so none were set) → no
    helper ask at all."""
    sched, _contact, resume = _helper_sched(
        bus, queue, sync_manager, helpers=["admin-a"]
    )
    sched._row_marks = None  # never set: the startup read failed
    await _round(sched)
    await _wait_checks(sched)
    assert resume.requests == []


# ── Moderation queue echo (catch-up for reviewer households) ────────────


def _mod_sched(bus, queue, sync_manager, *, confirmed: bool):
    fed = _FakeFederation(confirmed={"host"} if confirmed else set())
    space = _space("sp-1", owner_instance_id="host")
    repo = _FakeSpaceRepo(
        spaces_by_type={SpaceType.PRIVATE: [space]},
        members_by_space={"sp-1": ["host"]},
    )
    sched = SpaceSyncScheduler(
        bus=bus,
        federation=fed,
        federation_repo=_FakeFedRepo([_peer("host")] if confirmed else []),
        space_repo=repo,
        queue=queue,
        own_instance_id="self",
        sync_manager=sync_manager,
    )
    asked: list[tuple[str, str]] = []

    async def echo(space_id, peer):
        asked.append((space_id, peer))
        return {"p": ["i-1", "i-2"]}

    sched.attach_moderation_echo(echo)
    return sched, fed, repo, asked


async def test_a_begin_echoes_the_pending_moderation_items(bus, queue, sync_manager):
    """A reviewer household's BEGIN to the space's host carries the ids of
    the pending items it holds (``mod_pending``); ``sync_with_host`` sends
    that BEGIN at once (a household that just started reviewing)."""
    sched, fed, repo, asked = _mod_sched(bus, queue, sync_manager, confirmed=True)
    repo.get = AsyncMock(return_value=_space("sp-1", owner_instance_id="host"))
    await queue.start()
    try:
        await sched.sync_with_host("sp-1")
        await asyncio.sleep(0.05)
    finally:
        await queue.stop()
    (begin,) = [
        s for s in fed.sent if s["type"] == FederationEventType.SPACE_SYNC_BEGIN
    ]
    assert begin["to"] == "host"
    assert begin["payload"]["mod_held"] == {"p": ["i-1", "i-2"]}
    assert begin["payload"]["sync_mode"] == "incremental"
    assert asked == [("sp-1", "host")]


async def test_a_mesh_only_host_gets_the_moderation_echo_too(bus, queue, sync_manager):
    """Every member is equal: a host reached over the mesh or a GFS relay
    gets the same echo on the incremental BEGIN."""
    sched, fed, repo, _asked = _mod_sched(bus, queue, sync_manager, confirmed=False)
    repo.get = AsyncMock(return_value=_space("sp-1", owner_instance_id="host"))
    await sched.sync_with_host("sp-1")
    assert fed.mesh_catchups == [("sp-1", "host")]
    assert fed.mesh_fields[0]["mod_held"] == {"p": ["i-1", "i-2"]}
    assert fed.mesh_fields[0]["sync_mode"] == "incremental"


async def test_sync_with_host_is_a_no_op_without_a_remote_host(
    bus, queue, sync_manager
):
    sched, fed, repo, _asked = _mod_sched(bus, queue, sync_manager, confirmed=False)
    repo.get = AsyncMock(return_value=None)
    await sched.sync_with_host("sp-gone")
    ours = _space("sp-1")
    repo.get = AsyncMock(return_value=ours)
    await sched.sync_with_host("sp-1")
    assert fed.mesh_catchups == [] and fed.sent == []


async def test_a_failing_moderation_echo_never_blocks_the_begin(
    bus, queue, sync_manager
):
    sched, _fed, _repo, _asked = _mod_sched(bus, queue, sync_manager, confirmed=True)

    async def boom(space_id, peer):
        raise RuntimeError("db gone")

    sched.attach_moderation_echo(boom)
    assert await sched._moderation_echo_for("sp-1", "host") is None


async def test_a_caught_up_gfs_only_owner_gets_the_authority_echo_every_tick(
    bus, queue, sync_manager, quick_answer_wait
):
    """An admin reached only through a GFS reports a lost seed share
    (``seed_held: false``) on every periodic BEGIN to the owner, as a
    paired admin does — not once per process on the full catch-up only."""
    sched, _contact, _resume = _helper_sched(
        bus, queue, sync_manager, helpers=["admin-a"]
    )
    sched._federation.confirmed = set()
    sched._federation_repo = _FakeFedRepo([])
    sched._mesh_catchup_done.add(("sp-1", "host"))

    async def _echo(space_id, to):
        return {"key_epoch": 0, "seed_held": False} if to == "host" else None

    sched.attach_authority_echo(_echo)
    await _round(sched)
    await _wait_checks(sched)
    assert sched._federation.mesh_fields[0]["sync_mode"] == "incremental"
    assert sched._federation.mesh_extras == [{"key_epoch": 0, "seed_held": False}]


# ── A rotation: the inviting admin is asked for its fresh proof ───────────


async def test_an_inviter_reproof_begins_with_a_paired_inviter(
    bus, queue, sync_manager
):
    """``SpaceInviterReproofDue``: the incremental §25.6 BEGIN goes to the
    admin household that invited us now — its sentinel carries the inviter
    proof for the rotated key."""
    sched, fed, _repo, _asked = _mod_sched(bus, queue, sync_manager, confirmed=True)
    fed.confirmed.add("admin-b")
    sched._federation_repo = _FakeFedRepo([_peer("host"), _peer("admin-b")])
    sched.wire()
    await queue.start()
    try:
        await bus.publish(
            SpaceInviterReproofDue(space_id="sp-1", inviter_instance_id="admin-b")
        )
        await asyncio.sleep(0.05)
    finally:
        await queue.stop()
    (begin,) = [
        s for s in fed.sent if s["type"] == FederationEventType.SPACE_SYNC_BEGIN
    ]
    assert begin["to"] == "admin-b"
    assert begin["payload"]["sync_mode"] == "incremental"


async def test_an_inviter_reproof_reaches_a_mesh_only_inviter(bus, queue, sync_manager):
    sched, fed, _repo, _asked = _mod_sched(bus, queue, sync_manager, confirmed=False)
    await sched._on_inviter_reproof_due(
        SpaceInviterReproofDue(space_id="sp-1", inviter_instance_id="admin-b")
    )
    assert fed.mesh_catchups == [("sp-1", "admin-b")]
    assert fed.mesh_fields[0]["sync_mode"] == "incremental"


async def test_an_inviter_reproof_for_a_gone_space_or_ourselves_is_a_no_op(
    bus, queue, sync_manager
):
    sched, fed, repo, _asked = _mod_sched(bus, queue, sync_manager, confirmed=False)
    for inviter in ("self", "host", ""):  # us, the owner (always host), nobody
        await sched._on_inviter_reproof_due(
            SpaceInviterReproofDue(space_id="sp-1", inviter_instance_id=inviter)
        )
    repo.get = AsyncMock(return_value=None)
    await sched._on_inviter_reproof_due(
        SpaceInviterReproofDue(space_id="sp-gone", inviter_instance_id="admin-b")
    )
    assert fed.mesh_catchups == [] and fed.sent == []


# ── Sync status (migration 0150) ──────────────────────────────────────────


class _Unreachable:
    def __init__(self) -> None:
        self.calls: list[tuple[str, frozenset[str]]] = []
        self.fail = False

    async def host_unreachable(self, space_id, hosts) -> None:
        self.calls.append((space_id, frozenset(hosts)))
        if self.fail:
            raise RuntimeError("db down")


async def test_an_unanswered_round_records_the_hosts_unreachable(
    bus, queue, sync_manager, quick_answer_wait
):
    sched, _contact, _resume = _helper_sched(
        bus, queue, sync_manager, helpers=["admin-a"]
    )
    status = _Unreachable()
    sched.attach_status(status)
    await _round(sched)
    await _wait_checks(sched)
    assert status.calls == [("sp-1", frozenset({"host"}))]


async def test_an_answered_round_records_nothing_unreachable(
    bus, queue, sync_manager, monkeypatch
):
    """The answer's own outcome is the receiver's to record."""
    monkeypatch.setattr(scheduler_mod, "HOST_ANSWER_WAIT_S", 0.3)
    sched, contact, _resume = _helper_sched(
        bus, queue, sync_manager, helpers=["admin-a"]
    )
    status = _Unreachable()
    sched.attach_status(status)
    await _round(sched)
    contact.heard("sp-1")
    await _wait_checks(sched)
    assert status.calls == []


async def test_a_failing_status_write_never_costs_the_helper(
    bus, queue, sync_manager, quick_answer_wait
):
    sched, _contact, resume = _helper_sched(
        bus, queue, sync_manager, helpers=["admin-a"]
    )
    status = _Unreachable()
    status.fail = True
    sched.attach_status(status)
    await _round(sched)
    await _wait_checks(sched)
    assert [r["instance_id"] for r in resume.requests] == ["admin-a"]


async def test_sync_now_asks_only_the_paired_host_never_a_co_member(
    bus, queue, sync_manager
):
    """Sync now of a space hosted elsewhere asks the households acting as
    its host — never a paired co-member: 3 Sync now next to 2 periodic
    rounds would spend that household's whole 5 BEGINs / h for us."""
    fed = _FakeFederation(confirmed={"host", "peer-b"})
    sched = SpaceSyncScheduler(
        bus=bus,
        federation=fed,
        federation_repo=_FakeFedRepo([_peer("host"), _peer("peer-b")]),
        space_repo=_FakeSpaceRepo(
            spaces_by_type={
                SpaceType.PRIVATE: [_space("sp-1", owner_instance_id="host")]
            },
            members_by_space={"sp-1": ["host", "peer-b"]},
        ),
        queue=queue,
        own_instance_id="self",
        sync_manager=sync_manager,
    )
    await queue.start()
    try:
        targets = await sched.sync_now("sp-1")
        await asyncio.sleep(0.1)
    finally:
        await queue.stop()
    assert targets == ["host"]
    begins = [s for s in fed.sent if s["type"] == FederationEventType.SPACE_SYNC_BEGIN]
    assert [(b["to"], b["payload"]["sync_mode"]) for b in begins] == [
        ("host", "incremental")
    ]
    assert fed.mesh_catchups == []


async def test_sync_now_reaches_a_host_only_over_the_mesh(bus, queue, sync_manager):
    fed = _FakeFederation(confirmed=set())
    sched = SpaceSyncScheduler(
        bus=bus,
        federation=fed,
        federation_repo=_FakeFedRepo([]),
        space_repo=_FakeSpaceRepo(
            spaces_by_type={
                SpaceType.PRIVATE: [_space("sp-1", owner_instance_id="host")]
            },
            members_by_space={"sp-1": ["host"]},
        ),
        queue=queue,
        own_instance_id="self",
        sync_manager=sync_manager,
    )
    assert await sched.sync_now("sp-1") == ["host"]
    assert fed.mesh_catchups == [("sp-1", "host")]
    assert fed.mesh_fields[0]["sync_mode"] == "incremental"
    assert fed.sent == []


async def test_sync_now_for_a_space_hosted_here_asks_its_paired_members(
    bus, queue, sync_manager
):
    fed = _FakeFederation(confirmed={"peer-b"})
    sched = SpaceSyncScheduler(
        bus=bus,
        federation=fed,
        federation_repo=_FakeFedRepo([_peer("peer-b")]),
        space_repo=_FakeSpaceRepo(
            spaces_by_type={SpaceType.PRIVATE: [_space("sp-1")]},
            members_by_space={"sp-1": ["self", "peer-b", "mesh-only"]},
        ),
        queue=queue,
        own_instance_id="self",
        sync_manager=sync_manager,
    )
    assert await sched.sync_now("sp-1") == ["peer-b"]
    assert fed.mesh_catchups == []


def _sync_now_sched(bus, queue, sync_manager, fed, roles):
    repo = _FakeSpaceRepo(
        spaces_by_type={SpaceType.PUBLIC: [_space("sp-1", owner_instance_id="host")]},
        members_by_space={"sp-1": ["host"]},
        local_roles={"sp-1": roles},
    )
    return SpaceSyncScheduler(
        bus=bus,
        federation=fed,
        federation_repo=_FakeFedRepo([_peer("host")]),
        space_repo=repo,
        queue=queue,
        own_instance_id="self",
        sync_manager=sync_manager,
    )


async def test_sync_now_for_an_unknown_or_seatless_space_asks_nobody(
    bus, queue, sync_manager
):
    fed = _FakeFederation(confirmed={"host"})
    sched = _sync_now_sched(bus, queue, sync_manager, fed, [])
    assert await sched.sync_now("nope") == []
    assert await sched.sync_now("sp-1") == []


async def test_sync_now_for_a_followed_space_asks_its_host_like_a_member(
    bus, queue, sync_manager
):
    """v_96: a follower's Sync now BEGINs the host exactly as a member's."""
    fed = _FakeFederation(confirmed={"host"})
    sched = _sync_now_sched(bus, queue, sync_manager, fed, [SpaceRole.SUBSCRIBER.value])
    assert await sched.sync_now("sp-1") == ["host"]


async def test_begin_carries_our_sync_page_only_to_a_v95_provider(
    bus, queue, sync_manager
):
    """v_95: the BEGIN names the sync page we hold (``page``) so the
    provider sends its page only when newer — only to a provider at
    ``MIN_FOR_SYNC_PAGES``, recorded with the request for the relay retry.
    A failing reference never costs the BEGIN."""
    fed = _FakeFederation(confirmed={"owner-o", "peer-b"})
    fed.older = {"peer-b"}
    sched, _ = _echo_sched(bus, queue, sync_manager, fed)
    ref = {"signer": "owner-o", "epoch": 1, "seq": 9, "issued_at": 5, "root": "r"}

    async def _ref_for(space_id, to=None):
        if space_id == "sp-boom":
            raise RuntimeError("boom")
        return ref

    def _buckets_for(space_id, to, page_ref):
        # The ask is for the page the BEGIN names (the one we hold).
        assert page_ref == ref
        return [7] if (space_id, to) == ("sp-1", "owner-o") else None

    sched.attach_sync_pages(_ref_for, _buckets_for)
    await queue.start()
    try:
        for space_id, to in (
            ("sp-1", "owner-o"),
            ("sp-1", "peer-b"),
            ("sp-boom", "owner-o"),
        ):
            await sched.enqueue_sync_for_space(space_id=space_id, peer_instance_id=to)
        for _ in range(50):
            if len(fed.sent) == 3:
                break
            await asyncio.sleep(0.01)
    finally:
        await queue.stop()
    by_key = {(m["payload"]["space_id"], m["to"]): m["payload"] for m in fed.sent}
    assert by_key[("sp-1", "owner-o")]["page"] == ref
    # v_95: the round asks the listings the last compare left unexplained
    # (no BEGIN of its own) — only of the household they are asked of.
    assert by_key[("sp-1", "owner-o")]["buckets"] == [7]
    assert [7] in fed.request_buckets
    assert "page" not in by_key[("sp-1", "peer-b")]
    assert "buckets" not in by_key[("sp-1", "peer-b")]
    assert "page" not in by_key[("sp-boom", "owner-o")]
    assert ref in fed.request_pages
    assert (
        "owner-o",
        scheduler_mod.FederationCapability.MIN_FOR_SYNC_PAGES,
    ) in fed.version_asks


async def test_a_mesh_begin_carries_our_sync_page(bus, queue, sync_manager):
    fed = _FakeFederation(confirmed=set())
    sched = _mesh_sched(
        bus, queue, sync_manager, fed, [_space("sp-mesh", owner_instance_id="host-x")]
    )
    ref = {"signer": "host-x", "epoch": 1, "seq": 9, "issued_at": 5, "root": "r"}

    async def _ref_for(space_id, to=None):
        return ref

    sched.attach_sync_pages(_ref_for, lambda space_id, to, page_ref: [3])
    await sched._tick_once()
    assert fed.mesh_fields[-1]["page_ref"] == ref
    assert fed.mesh_fields[-1]["buckets"] == [3]
    sched._mesh_catchup_done.add(("sp-mesh", "host-x"))
    fed.mesh_fields.clear()
    await sched._tick_once()
    assert fed.mesh_fields[-1]["sync_mode"] == "incremental"
    assert fed.mesh_fields[-1]["page_ref"] == ref


async def test_a_verified_fetch_rides_an_ordinary_begin_to_that_member(
    bus, queue, sync_manager
):
    """Sync pages Phase 3: ``sync_with`` sends the member the same
    incremental BEGIN a tick would; when the page service's buckets are a
    fetch from that member, the BEGIN also asks for the rows (``rows: true``
    + ``have``), recorded for a relay retry. Over the mesh too."""
    fed = _FakeFederation(confirmed={"member-m"})
    sched = SpaceSyncScheduler(
        bus=bus,
        federation=fed,
        federation_repo=_FakeFedRepo([_peer("member-m")]),
        space_repo=_FakeSpaceRepo(
            spaces_by_type={
                SpaceType.PRIVATE: [_space("sp-1", owner_instance_id="owner-o")]
            },
            members_by_space={},
        ),
        queue=queue,
        sync_manager=sync_manager,
        own_instance_id="self",
    )
    ref = {"signer": "owner-o", "epoch": 1, "seq": 9, "issued_at": 5, "root": "r"}

    async def _ref_for(space_id, to=None):
        return ref

    def _have_for(space_id, to, page_ref):
        return "AAAAAAAAAAA" if to in ("member-m", "member-x") else None

    sched.attach_sync_pages(_ref_for, lambda s, to, p: [7], _have_for)
    await queue.start()
    try:
        await sched.sync_with("sp-1", "member-m")
        for _ in range(50):
            if fed.sent:
                break
            await asyncio.sleep(0.01)
    finally:
        await queue.stop()
    (sent,) = fed.sent
    assert sent["to"] == "member-m"
    payload = sent["payload"]
    assert payload["sync_mode"] == "incremental"
    assert (payload["buckets"], payload["rows"], payload["have"]) == (
        [7],
        True,
        "AAAAAAAAAAA",
    )
    assert "AAAAAAAAAAA" in fed.request_haves
    await sched.sync_with("sp-1", "member-x")  # reached only over the mesh
    assert fed.mesh_catchups[-1] == ("sp-1", "member-x")
    assert fed.mesh_fields[-1]["have"] == "AAAAAAAAAAA"
    await sched.sync_with("sp-1", sched._own_instance_id)  # never ourselves
    assert len(fed.mesh_catchups) == 1


async def test_every_tick_gives_the_owner_its_catch_up_round(bus, queue, sync_manager):
    """Final review I3: no host above the owner ever goes silent, so the
    owner's catch-up from members (a newer page its delegated admin sealed
    while it was away) would get one round only. Every tick tells the page
    service about each space we own; a space hosted elsewhere only through
    its host's silence."""
    fed = _FakeFederation(confirmed=set())
    sched = _mesh_sched(
        bus,
        queue,
        sync_manager,
        fed,
        [_space("sp-mine"), _space("sp-theirs", owner_instance_id="host-x")],
    )
    rounds: list[str] = []
    sched.attach_host_silent(rounds.append)
    await sched._tick_once()
    assert rounds == ["sp-mine"]


async def test_every_tick_pushes_the_sync_pages_that_waited(bus, queue, sync_manager):
    """Sync pages push: a page sealed within the hour after its space's last
    push waits for the hour mark; every tick asks the page service to push
    those now due (no scheduler of its own). A failing push never costs the
    tick."""
    fed = _FakeFederation(confirmed=set())
    sched = _mesh_sched(bus, queue, sync_manager, fed, [_space("sp-mine")])
    calls: list[int] = []

    async def push_due() -> None:
        calls.append(1)
        raise RuntimeError("boom")

    sched.attach_page_push(push_due)
    await sched._tick_once()
    await sched._tick_once()
    assert calls == [1, 1]


async def test_a_deferred_sync_from_a_mesh_only_host_is_asked_again_over_the_mesh(
    bus, queue, sync_manager, monkeypatch
):
    """Fable review I4: a host reached only over the mesh refused our BEGIN
    (too many sessions). Its retry went through ``enqueue_sync_for_space``,
    which drops a household without a row, so a mesh member waited for the
    periodic tick while a paired one was asked again in seconds. The retry
    rides the mesh catch-up, and the refused BEGIN does not count against
    the catch-up's attempt cap (it was never served)."""
    monkeypatch.setattr(scheduler_mod, "DEFERRED_SYNC_RETRY_S", 0.01)
    fed = _FakeFederation()  # "host" has no row: mesh only
    spaces = {SpaceType.HOUSEHOLD: [_space("sp", owner_instance_id="host")]}
    sched = SpaceSyncScheduler(
        bus=bus,
        federation=fed,
        federation_repo=_FakeFedRepo([]),
        space_repo=_FakeSpaceRepo(spaces_by_type=spaces, members_by_space={}),
        queue=queue,
        sync_manager=sync_manager,
        own_instance_id="self",
    )
    sched.wire()
    await queue.start()
    try:
        await sched._tick_mesh_catchup()
        assert fed.mesh_catchups == [("sp", "host")]
        assert sched._mesh_catchup_attempts[("sp", "host")] == 1
        await bus.publish(
            SpaceSyncDeferred(
                space_id="sp", provider_instance_id="host", reason="too_many_sessions"
            )
        )
        assert sched._mesh_catchup_attempts.get(("sp", "host"), 0) == 0
        for _ in range(100):
            if len(fed.mesh_catchups) > 1:
                break
            await asyncio.sleep(0.01)
    finally:
        await sched.stop()
        await queue.stop()
    assert fed.mesh_catchups == [("sp", "host"), ("sp", "host")]
    assert fed.sent == []  # never a bare send to a household without a row


async def test_an_incremental_refusal_takes_no_attempt_back(bus, queue, sync_manager):
    """Fable round 3 I1: only a full catch-up BEGIN counts against the
    mesh attempt cap, so only its refusal is taken back."""
    fed = _FakeFederation()
    sched = _plain_sched(bus, queue, sync_manager, fed)
    sched.wire()
    sched._mesh_catchup_attempts[("sp", "host")] = 3
    try:
        await bus.publish(
            SpaceSyncDeferred(
                space_id="sp",
                provider_instance_id="host",
                reason="too_many_sessions",
                sync_mode="incremental",
            )
        )
        assert sched._mesh_catchup_attempts[("sp", "host")] == 3
    finally:
        await sched.stop()


async def test_a_deferred_mesh_retry_skips_a_household_no_longer_its_host(
    bus, queue, sync_manager, monkeypatch
):
    """Fable round 3 M1: after the wait the retry goes only to a household
    that still serves a space we still hold — never to one that left the
    space's hosts in between."""
    monkeypatch.setattr(scheduler_mod, "DEFERRED_SYNC_RETRY_S", 0.01)
    fed = _FakeFederation()
    spaces = {SpaceType.HOUSEHOLD: [_space("sp", owner_instance_id="host")]}
    sched = SpaceSyncScheduler(
        bus=bus,
        federation=fed,
        federation_repo=_FakeFedRepo([]),
        space_repo=_FakeSpaceRepo(spaces_by_type=spaces, members_by_space={}),
        queue=queue,
        sync_manager=sync_manager,
        own_instance_id="self",
    )
    sched.wire()
    await queue.start()
    try:
        await bus.publish(
            SpaceSyncDeferred(
                space_id="sp", provider_instance_id="stranger", reason="node_capacity"
            )
        )
        await asyncio.sleep(0.1)
    finally:
        await sched.stop()
        await queue.stop()
    assert fed.mesh_catchups == [] and fed.sent == []
