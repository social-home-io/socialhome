"""Inbound coverage for authority-signed space roster gossip (v_23).

``SPACE_MEMBER_JOINED`` / ``SPACE_MEMBER_LEFT`` peer-replicate one roster
mutation to every member household so every household's roster converges.
The handler is SECURITY-SENSITIVE: trust is in the SIGNATURE (the space's
Ed25519 seed), not the sender — any seed-holder may emit, and the space
public key is the trust root. It must fail closed:

* unknown space locally → drop;
* signature absent / forged / signed by the wrong key → drop;
* unknown suite → drop;
* a stale (lower member_version) event → ignored by the version guard, so a
  removed member is never resurrected.

A verified JOINED applies (upserts) the member; a verified LEFT tombstones
them. The merge is idempotent + order-insensitive (the repo's version
guard), so out-of-order delivery converges deterministically.
"""

from __future__ import annotations

import asyncio
import dataclasses
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

from socialhome.crypto import generate_space_keypair
from socialhome.domain.events import SpaceAdminAuthorityRevoked
from socialhome.domain.federation import FederationEventType
from socialhome.domain.space import (
    JoinMode,
    Space,
    SpaceFeatures,
    SpaceType,
)
from socialhome.federation import private_invite_handler as handler_module
from socialhome.federation.private_invite_handler import PrivateSpaceInviteHandler
from socialhome.federation.space_authorship import SpaceAuthorship
from socialhome.repositories.space_remote_member_repo import (
    SqliteSpaceRemoteMemberRepo,
)
from socialhome.repositories.space_repo import SqliteSpaceRepo
from socialhome.services.space_authority_pin import AuthorityCertOutcome
from socialhome.services.space_crypto_service import (
    sign_authority_event,
    strip_authority_sig_fields,
)
from socialhome.services.space_service import roster_snapshot_parts

OWNER = "owner-instance"
RELAY = "some-relay-instance"
SPACE_ID = "sp-roster"
MEMBER_INSTANCE = "peer-x"
MEMBER_USER = "ru1"
#: Our own person seated in the space (a ``users`` row here).
LOCAL_USER = "u-local"


def _event(event_type, payload: dict, *, from_instance: str = OWNER):
    return SimpleNamespace(
        event_type=event_type,
        payload=payload,
        from_instance=from_instance,
        space_id=SPACE_ID,
    )


def _signed_payload(
    event_type,
    *,
    seed: bytes,
    member_version: int,
    role: str = "member",
    user_id: str = MEMBER_USER,
    instance_id: str = MEMBER_INSTANCE,
):
    """Build a roster-gossip payload signed with ``seed``."""
    bare = {
        "space_id": SPACE_ID,
        "user_id": user_id,
        "instance_id": instance_id,
        "display_name": "R",
        "user_pk": None,
        "role": role,
        "member_version": member_version,
        "roster_version": member_version,
    }
    signed = sign_authority_event(
        event_type=event_type.value,
        space_id=SPACE_ID,
        payload=strip_authority_sig_fields(bare),
        space_seed=seed,
    )
    return {**bare, **signed}


async def _make_handler(tmp_dir):
    """Handler over a real space repo + remote-member repo, seeded with a
    local copy of the space whose ``identity_public_key`` matches a known
    space keypair. Returns ``(handler, space_repo, remote_members, db, seed)``.
    """
    from socialhome.db.database import AsyncDatabase
    from socialhome.infrastructure.key_manager import KeyManager

    kp = generate_space_keypair()
    db = AsyncDatabase(tmp_dir / "roster.db", batch_timeout_ms=10)
    await db.startup()
    space_repo = SqliteSpaceRepo(db, key_manager=KeyManager(b"\x07" * 32))
    await space_repo.save(
        Space(
            id=SPACE_ID,
            name="S",
            owner_instance_id=OWNER,
            owner_username="anna",
            identity_public_key=kp.public_key.hex(),
            config_sequence=0,
            features=SpaceFeatures(),
            space_type=SpaceType.PRIVATE,
            join_mode=JoinMode.INVITE_ONLY,
        )
    )
    # One person of ours sits in the space: we are a member household of it.
    await db.enqueue(
        "INSERT INTO users(username, user_id, display_name) VALUES(?, ?, ?)",
        ("me", LOCAL_USER, "Me"),
    )
    await db.enqueue(
        "INSERT INTO space_members(space_id, user_id, role) VALUES(?, ?, 'member')",
        (SPACE_ID, LOCAL_USER),
    )
    remote_members = SqliteSpaceRemoteMemberRepo(db)
    h = PrivateSpaceInviteHandler(
        bus=AsyncMock(),
        space_repo=space_repo,
        remote_member_repo=remote_members,
    )
    return h, space_repo, remote_members, db, kp.private_key


# ── Happy paths ──────────────────────────────────────────────────────────


async def test_verified_joined_applies_member(tmp_dir):
    """A JOINED signed by the space seed seats the member in the roster."""
    h, _sr, rm, db, seed = await _make_handler(tmp_dir)
    try:
        await h._on_space_member_joined(
            _event(
                FederationEventType.SPACE_MEMBER_JOINED,
                _signed_payload(
                    FederationEventType.SPACE_MEMBER_JOINED,
                    seed=seed,
                    member_version=1,
                ),
            )
        )
        got = await rm.get(SPACE_ID, MEMBER_INSTANCE, MEMBER_USER)
        assert got is not None
        assert got.member_version == 1
        assert got.tombstoned is False
    finally:
        await db.shutdown()


async def test_verified_left_tombstones_member(tmp_dir):
    """A LEFT signed by the space seed tombstones the member."""
    h, _sr, rm, db, seed = await _make_handler(tmp_dir)
    try:
        await h._on_space_member_joined(
            _event(
                FederationEventType.SPACE_MEMBER_JOINED,
                _signed_payload(
                    FederationEventType.SPACE_MEMBER_JOINED,
                    seed=seed,
                    member_version=1,
                ),
            )
        )
        await h._on_space_member_left(
            _event(
                FederationEventType.SPACE_MEMBER_LEFT,
                _signed_payload(
                    FederationEventType.SPACE_MEMBER_LEFT,
                    seed=seed,
                    member_version=2,
                ),
            )
        )
        # Live read sees them as gone; the tombstone persists.
        assert await rm.get(SPACE_ID, MEMBER_INSTANCE, MEMBER_USER) is None
        ghost = await rm.get_including_tombstones(
            SPACE_ID, MEMBER_INSTANCE, MEMBER_USER
        )
        assert ghost is not None and ghost.tombstoned is True
    finally:
        await db.shutdown()


async def test_relayed_event_trusted_by_signature_not_sender(tmp_dir):
    """The event is trusted by its SIGNATURE, not from_instance — a JOINED
    relayed by a non-owner household but signed with the space seed applies."""
    h, _sr, rm, db, seed = await _make_handler(tmp_dir)
    try:
        await h._on_space_member_joined(
            _event(
                FederationEventType.SPACE_MEMBER_JOINED,
                _signed_payload(
                    FederationEventType.SPACE_MEMBER_JOINED,
                    seed=seed,
                    member_version=1,
                ),
                from_instance=RELAY,  # NOT the owner
            )
        )
        assert await rm.get(SPACE_ID, MEMBER_INSTANCE, MEMBER_USER) is not None
    finally:
        await db.shutdown()


# ── Security drops ─────────────────────────────────────────────────────────


async def test_wrong_key_signature_dropped(tmp_dir):
    """SECURITY: an event signed with a key OTHER than the space seed is
    dropped — the roster is unchanged."""
    h, _sr, rm, db, _seed = await _make_handler(tmp_dir)
    try:
        wrong = generate_space_keypair().private_key
        await h._on_space_member_joined(
            _event(
                FederationEventType.SPACE_MEMBER_JOINED,
                _signed_payload(
                    FederationEventType.SPACE_MEMBER_JOINED,
                    seed=wrong,
                    member_version=1,
                ),
            )
        )
        assert (
            await rm.get_including_tombstones(SPACE_ID, MEMBER_INSTANCE, MEMBER_USER)
            is None
        )
    finally:
        await db.shutdown()


async def test_missing_signature_dropped(tmp_dir):
    """An event with no authority_sig is dropped."""
    h, _sr, rm, db, _seed = await _make_handler(tmp_dir)
    try:
        payload = {
            "space_id": SPACE_ID,
            "user_id": MEMBER_USER,
            "instance_id": MEMBER_INSTANCE,
            "role": "member",
            "member_version": 1,
            "roster_version": 1,
        }
        await h._on_space_member_joined(
            _event(FederationEventType.SPACE_MEMBER_JOINED, payload)
        )
        assert (
            await rm.get_including_tombstones(SPACE_ID, MEMBER_INSTANCE, MEMBER_USER)
            is None
        )
    finally:
        await db.shutdown()


async def test_unknown_suite_dropped(tmp_dir):
    """An unrecognised authority_sig_suite is dropped (crypto-suite rule —
    no default fallback)."""
    h, _sr, rm, db, seed = await _make_handler(tmp_dir)
    try:
        payload = _signed_payload(
            FederationEventType.SPACE_MEMBER_JOINED, seed=seed, member_version=1
        )
        payload["authority_sig_suite"] = "rsa-2048"
        await h._on_space_member_joined(
            _event(FederationEventType.SPACE_MEMBER_JOINED, payload)
        )
        assert (
            await rm.get_including_tombstones(SPACE_ID, MEMBER_INSTANCE, MEMBER_USER)
            is None
        )
    finally:
        await db.shutdown()


async def test_unknown_space_dropped(tmp_dir):
    """A gossip for a space we hold no local copy of is dropped."""
    h, _sr, rm, db, seed = await _make_handler(tmp_dir)
    try:
        payload = _signed_payload(
            FederationEventType.SPACE_MEMBER_JOINED, seed=seed, member_version=1
        )
        ev = _event(FederationEventType.SPACE_MEMBER_JOINED, payload)
        # Point both the envelope + payload at an unknown space.
        ev.space_id = "no-such-space"
        ev.payload["space_id"] = "no-such-space"
        await h._on_space_member_joined(ev)
        # The real space's roster stays empty.
        assert await rm.list_for_space(SPACE_ID) == []
    finally:
        await db.shutdown()


# ── Convergence ──────────────────────────────────────────────────────────


async def test_stale_joined_does_not_resurrect_removed_member(tmp_dir):
    """SECURITY/convergence: a removed (tombstoned) member is NOT resurrected
    by a replayed lower-version JOINED."""
    h, _sr, rm, db, seed = await _make_handler(tmp_dir)
    try:
        # Seat (v1), remove (v2).
        await h._on_space_member_joined(
            _event(
                FederationEventType.SPACE_MEMBER_JOINED,
                _signed_payload(
                    FederationEventType.SPACE_MEMBER_JOINED, seed=seed, member_version=1
                ),
            )
        )
        await h._on_space_member_left(
            _event(
                FederationEventType.SPACE_MEMBER_LEFT,
                _signed_payload(
                    FederationEventType.SPACE_MEMBER_LEFT, seed=seed, member_version=2
                ),
            )
        )
        # A stale JOINED at v1 arrives late — must be ignored.
        await h._on_space_member_joined(
            _event(
                FederationEventType.SPACE_MEMBER_JOINED,
                _signed_payload(
                    FederationEventType.SPACE_MEMBER_JOINED, seed=seed, member_version=1
                ),
            )
        )
        assert await rm.get(SPACE_ID, MEMBER_INSTANCE, MEMBER_USER) is None
    finally:
        await db.shutdown()


async def test_out_of_order_left_then_stale_joined_converges_removed(tmp_dir):
    """Delivery order LEFT(v2) → JOINED(v1) converges to removed — the
    version guard + removal-wins-tie make the merge order-insensitive."""
    h, _sr, rm, db, seed = await _make_handler(tmp_dir)
    try:
        # LEFT (v2) arrives first — applies as a fresh tombstone.
        await h._on_space_member_left(
            _event(
                FederationEventType.SPACE_MEMBER_LEFT,
                _signed_payload(
                    FederationEventType.SPACE_MEMBER_LEFT, seed=seed, member_version=2
                ),
            )
        )
        # Then a stale JOINED (v1) — must NOT resurrect.
        await h._on_space_member_joined(
            _event(
                FederationEventType.SPACE_MEMBER_JOINED,
                _signed_payload(
                    FederationEventType.SPACE_MEMBER_JOINED, seed=seed, member_version=1
                ),
            )
        )
        assert await rm.get(SPACE_ID, MEMBER_INSTANCE, MEMBER_USER) is None
    finally:
        await db.shutdown()


# ── Unsigned-injection regression (no legacy mutation path) ─────────────────


async def _wire_both_handlers(tmp_dir):
    """Build BOTH the authority gossip handler AND the legacy inbound service
    over the SAME real repos, registered on ONE real EventDispatchRegistry —
    exactly the production wiring (the registry fires every handler bound to an
    event type). Returns ``(registry, remote_members, db, own_instance)``.
    """
    from socialhome.federation.event_dispatch_registry import EventDispatchRegistry
    from socialhome.services.federation_inbound_service import (
        FederationInboundService,
    )

    h, space_repo, remote_members, db, _seed = await _make_handler(tmp_dir)
    inbound = FederationInboundService(
        bus=AsyncMock(),
        conversation_repo=AsyncMock(),
        space_post_repo=AsyncMock(),
        space_repo=space_repo,
        user_repo=AsyncMock(),
        space_remote_member_repo=remote_members,
    )
    own_instance = "this-household"
    registry = EventDispatchRegistry()
    # ``attach_to`` stashes the federation service (read for ``own_instance_id``
    # in the legacy handler), so the SAME object must carry both the registry
    # and the instance id.
    fed = SimpleNamespace(_event_registry=registry, own_instance_id=own_instance)
    inbound.attach_to(fed)
    h.attach_to(fed)
    return registry, space_repo, remote_members, db, own_instance


def _full_event(event_type, payload: dict, *, from_instance: str = RELAY):
    from socialhome.domain.federation import FederationEvent

    return FederationEvent(
        msg_id="m1",
        event_type=event_type,
        from_instance=from_instance,
        to_instance="this-household",
        timestamp="2026-06-10T00:00:00+00:00",
        payload=payload,
        space_id=SPACE_ID,
    )


async def test_unsigned_joined_seats_nobody_through_any_handler(tmp_dir):
    """SECURITY: an UNSIGNED ``SPACE_MEMBER_JOINED`` (no ``authority_sig``)
    from a confirmed peer must NOT seat any roster member through ANY handler.

    Regression for the dormant legacy ``_on_space_member_joined`` in
    FederationInboundService: it only ``return``ed when ``authority_sig`` was
    PRESENT, so an unsigned event slipped its guard and called ``add`` with no
    authority verification — letting any confirmed peer forge a roster entry.
    Dispatch through the real registry (both handlers fire); the roster must be
    unchanged.
    """
    registry, space_repo, rm, db, _own = await _wire_both_handlers(tmp_dir)
    try:
        payload = {
            "space_id": SPACE_ID,
            "user_id": MEMBER_USER,
            "instance_id": MEMBER_INSTANCE,
            "display_name": "Forged",
            "role": "member",
            "member_version": 1,
            "roster_version": 1,
        }
        await registry.dispatch(
            _full_event(FederationEventType.SPACE_MEMBER_JOINED, payload)
        )
        assert (
            await rm.get_including_tombstones(SPACE_ID, MEMBER_INSTANCE, MEMBER_USER)
            is None
        )
        assert await rm.list_for_space(SPACE_ID) == []
        # No local member seated either.
        assert await space_repo.get_member(SPACE_ID, MEMBER_USER) is None
    finally:
        await db.shutdown()


async def test_unsigned_left_evicts_nobody_through_any_handler(tmp_dir):
    """SECURITY: an UNSIGNED ``SPACE_MEMBER_LEFT`` must NOT evict/tombstone a
    seated member through ANY handler. Seat a member via the verified path,
    then dispatch an unsigned LEFT — the member must remain.
    """
    registry, _space_repo, rm, db, _own = await _wire_both_handlers(tmp_dir)
    try:
        # Seat a real member directly so there is something to (illegitimately)
        # try to evict.
        await rm.apply_member_event(
            space_id=SPACE_ID,
            user_id=MEMBER_USER,
            instance_id=MEMBER_INSTANCE,
            display_name="R",
            user_pk=None,
            role="member",
            member_version=1,
            tombstoned=False,
        )
        payload = {
            "space_id": SPACE_ID,
            "user_id": MEMBER_USER,
            "instance_id": MEMBER_INSTANCE,
            "role": "member",
            "member_version": 2,
            "roster_version": 2,
        }
        await registry.dispatch(
            _full_event(FederationEventType.SPACE_MEMBER_LEFT, payload)
        )
        still = await rm.get(SPACE_ID, MEMBER_INSTANCE, MEMBER_USER)
        assert still is not None
        assert still.tombstoned is False
    finally:
        await db.shutdown()


# ── Registration ───────────────────────────────────────────────────────────


async def test_handlers_registered(tmp_dir):
    """attach_to wires the gossip handlers for both event types."""
    h, _sr, _rm, db, _seed = await _make_handler(tmp_dir)
    try:
        registered: dict = {}

        class _Reg:
            def register(self, et, fn):
                registered.setdefault(et, []).append(fn)

        fed = SimpleNamespace(_event_registry=_Reg())
        h.attach_to(fed)
        assert (
            h._on_space_member_joined
            in registered[FederationEventType.SPACE_MEMBER_JOINED]
        )
        assert (
            h._on_space_member_left in registered[FederationEventType.SPACE_MEMBER_LEFT]
        )
    finally:
        await db.shutdown()


# ── v_32 roster snapshot ──────────────────────────────────────────────


def _snapshot(entries, *, from_instance=OWNER):
    return _event(
        FederationEventType.SPACE_ROSTER_SNAPSHOT,
        {"space_id": SPACE_ID, "entries": entries},
        from_instance=from_instance,
    )


def _entry(event_type, payload):
    return {"event_type": event_type.value, "payload": payload}


async def test_a_roster_snapshot_seats_every_signed_entry(tmp_dir):
    """An empty mirror (a household that joined before roster gossip, or
    missed it) is filled by one snapshot — and learns the removals too."""
    h, _spaces, remote, db, seed = await _make_handler(tmp_dir)
    j = FederationEventType.SPACE_MEMBER_JOINED
    left = FederationEventType.SPACE_MEMBER_LEFT
    await h._on_space_roster_snapshot(
        _snapshot(
            [
                _entry(j, _signed_payload(j, seed=seed, member_version=4)),
                _entry(
                    left,
                    _signed_payload(
                        left,
                        seed=seed,
                        member_version=6,
                        user_id="gone",
                        instance_id="p-g",
                    ),
                ),
            ]
        )
    )
    assert await remote.get(SPACE_ID, MEMBER_INSTANCE, MEMBER_USER) is not None
    gone = await remote.get_including_tombstones(SPACE_ID, "p-g", "gone")
    assert gone is not None and gone.tombstoned
    await db.shutdown()


class _NotingSpaceService:
    def __init__(self) -> None:
        self.applied: list[tuple[str, str, int]] = []

    def note_roster_snapshot_applied(self, space_id, host, version) -> None:
        self.applied.append((space_id, host, version))


def _versioned_snapshot(entries, *, version, from_instance=OWNER):
    return _event(
        FederationEventType.SPACE_ROSTER_SNAPSHOT,
        {"space_id": SPACE_ID, "entries": entries, "roster_version": version},
        from_instance=from_instance,
    )


async def test_a_fully_applied_host_snapshot_is_noted_for_the_echo(tmp_dir):
    """The version is echoed back on our next BEGIN to the host, which then
    stops resending a roster we hold."""
    h, _spaces, _remote, db, seed = await _make_handler(tmp_dir)
    noted = _NotingSpaceService()
    h.attach_space_service(noted)
    j = FederationEventType.SPACE_MEMBER_JOINED
    await h._on_space_roster_snapshot(
        _versioned_snapshot(
            [_entry(j, _signed_payload(j, seed=seed, member_version=4))], version=9
        )
    )
    assert noted.applied == [(SPACE_ID, OWNER, 9)]
    await db.shutdown()


class _Replays:
    """Records the pushes the handler asks for; ``gate`` holds them."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str, str]] = []
        self.gate: asyncio.Event | None = None

    async def push_own_rows_to(self, *, space_id, instance_id, since) -> int:
        if self.gate is not None:
            await self.gate.wait()
        self.calls.append((space_id, instance_id, since))
        return 1


async def test_a_household_the_hosts_snapshot_adds_gets_our_recent_rows(tmp_dir):
    """Regression (demo ``space-report``): a household seated from a stale
    invitation roster (the host alone) posted before the host's snapshot
    landed, so the members the snapshot names got the post only at their
    next §25.6 catch-up. Applying the host's snapshot now replays our rows
    of the last 30 minutes to each household it added — once, only those,
    and never on a snapshot from anyone but the host."""
    h, spaces, _remote, db, seed = await _make_handler(tmp_dir)
    replays = _Replays()
    h.attach_space_resume(replays)
    j = FederationEventType.SPACE_MEMBER_JOINED
    joined = _entry(j, _signed_payload(j, seed=seed, member_version=4))
    assert MEMBER_INSTANCE not in await spaces.list_member_instances(SPACE_ID)
    # Not the host's: merged (trust is the space key) but no push.
    await h._on_space_roster_snapshot(_snapshot([joined], from_instance="p-other"))
    await h.drain_pushes()
    assert replays.calls == []
    await spaces.remove_space_instance(SPACE_ID, MEMBER_INSTANCE)
    before = datetime.now(UTC)
    await h._on_space_roster_snapshot(_snapshot([joined]))
    await h.drain_pushes()
    assert [(s, i) for s, i, _ in replays.calls] == [(SPACE_ID, MEMBER_INSTANCE)]
    since = datetime.fromisoformat(replays.calls[0][2])
    assert timedelta(minutes=29) < before - since < timedelta(minutes=31)
    # Nothing added the second time: nothing pushed.
    await h._on_space_roster_snapshot(_snapshot([joined]))
    await h.drain_pushes()
    assert len(replays.calls) == 1
    await db.shutdown()


async def test_a_push_never_holds_up_the_snapshot_and_is_capped(tmp_dir, monkeypatch):
    """The push runs in the background: the snapshot's own bookkeeping (the
    roster version noted for the echo) never waits for it. One snapshot
    pushes to at most ``MAX_GAINED_PUSHES`` households."""
    monkeypatch.setattr(handler_module, "MAX_GAINED_PUSHES", 1)
    h, _spaces, _remote, db, seed = await _make_handler(tmp_dir)
    noted = _NotingSpaceService()
    h.attach_space_service(noted)
    replays = _Replays()
    replays.gate = asyncio.Event()
    h.attach_space_resume(replays)
    j = FederationEventType.SPACE_MEMBER_JOINED
    await h._on_space_roster_snapshot(
        _versioned_snapshot(
            [
                _entry(j, _signed_payload(j, seed=seed, member_version=4)),
                _entry(
                    j,
                    _signed_payload(
                        j, seed=seed, member_version=5, instance_id="peer-y"
                    ),
                ),
            ],
            version=9,
        )
    )
    assert noted.applied == [(SPACE_ID, OWNER, 9)]
    assert replays.calls == []
    replays.gate.set()
    await h.drain_pushes()
    assert len(replays.calls) == 1
    await db.shutdown()


async def test_stop_ends_the_pushes_under_way(tmp_dir):
    """App cleanup cancels a push still waiting, before the database goes."""
    h, _spaces, _remote, db, seed = await _make_handler(tmp_dir)
    replays = _Replays()
    replays.gate = asyncio.Event()
    h.attach_space_resume(replays)
    j = FederationEventType.SPACE_MEMBER_JOINED
    await h._on_space_roster_snapshot(
        _snapshot([_entry(j, _signed_payload(j, seed=seed, member_version=4))])
    )
    assert h._pushes
    await h.stop()
    assert not h._pushes and replays.calls == []
    await h.stop()  # nothing under way: a no-op
    await db.shutdown()


async def test_a_snapshot_with_a_refused_entry_or_not_from_the_host_is_not_noted(
    tmp_dir,
):
    """Anything less than a whole verified snapshot from the host leaves no
    echo, so the host keeps healing us."""
    h, _spaces, _remote, db, seed = await _make_handler(tmp_dir)
    noted = _NotingSpaceService()
    h.attach_space_service(noted)
    j = FederationEventType.SPACE_MEMBER_JOINED
    forged = _signed_payload(j, seed=b"\x01" * 32, member_version=3, user_id="u-f")
    good = _signed_payload(j, seed=seed, member_version=4)
    await h._on_space_roster_snapshot(
        _versioned_snapshot([_entry(j, good), _entry(j, forged)], version=9)
    )
    await h._on_space_roster_snapshot(
        _versioned_snapshot([_entry(j, good)], version=9, from_instance="p-other")
    )
    await h._on_space_roster_snapshot(
        _versioned_snapshot([_entry(j, good)], version="9")
    )
    assert noted.applied == []
    await db.shutdown()


async def test_a_roster_snapshot_skips_forged_foreign_and_unknown_entries(tmp_dir):
    h, _spaces, remote, db, seed = await _make_handler(tmp_dir)
    j = FederationEventType.SPACE_MEMBER_JOINED
    forged = _signed_payload(j, seed=b"\x01" * 32, member_version=3, user_id="u-f")
    other_space = dict(
        _signed_payload(j, seed=seed, member_version=3, user_id="u-o"),
        space_id="sp-else",
    )
    await h._on_space_roster_snapshot(
        _snapshot(
            [
                _entry(j, forged),
                _entry(j, other_space),
                {"event_type": "space_member_banned", "payload": {}},
                "not-a-dict",
                _entry(j, _signed_payload(j, seed=seed, member_version=3)),
            ]
        )
    )
    rows = await remote.list_for_space(SPACE_ID)
    assert [r.user_id for r in rows] == [MEMBER_USER]
    await db.shutdown()


async def test_a_roster_snapshot_is_verified_off_the_event_loop(tmp_dir, monkeypatch):
    """Up to thousands of signature checks per snapshot run in a worker
    thread, not on the event loop."""
    import threading

    from socialhome.federation import private_invite_handler as handler_mod

    real_verify = handler_mod.verify_authority_event
    threads: list[int] = []

    def _spy(**kwargs):
        threads.append(threading.get_ident())
        return real_verify(**kwargs)

    monkeypatch.setattr(handler_mod, "verify_authority_event", _spy)
    h, _spaces, remote, db, seed = await _make_handler(tmp_dir)
    j = FederationEventType.SPACE_MEMBER_JOINED
    await h._on_space_roster_snapshot(
        _snapshot(
            [
                _entry(j, _signed_payload(j, seed=seed, member_version=3)),
                _entry(
                    j,
                    _signed_payload(
                        j, seed=seed, member_version=3, user_id="u2", instance_id="p2"
                    ),
                ),
            ]
        )
    )
    assert len(threads) == 2
    assert threading.get_ident() not in threads
    assert len(await remote.list_for_space(SPACE_ID)) == 2
    await db.shutdown()


async def test_a_roster_snapshot_for_an_unknown_space_is_dropped(tmp_dir, caplog):
    h, _spaces, remote, db, seed = await _make_handler(tmp_dir)
    j = FederationEventType.SPACE_MEMBER_JOINED
    payload = dict(_signed_payload(j, seed=seed, member_version=3), space_id="sp-nope")
    event = _event(
        FederationEventType.SPACE_ROSTER_SNAPSHOT,
        {"space_id": "sp-nope", "entries": [_entry(j, payload)]},
    )
    event.space_id = "sp-nope"
    await h._on_space_roster_snapshot(event)
    assert "unknown space sp-nope" in caplog.text
    assert await remote.list_for_space("sp-nope") == []
    await db.shutdown()


async def test_a_roster_snapshot_drops_unsigned_and_unknown_suite_entries(
    tmp_dir, caplog
):
    h, _spaces, remote, db, seed = await _make_handler(tmp_dir)
    j = FederationEventType.SPACE_MEMBER_JOINED
    unsigned = {
        k: v
        for k, v in _signed_payload(
            j, seed=seed, member_version=3, user_id="u-n"
        ).items()
        if k != "authority_sig"
    }
    odd_suite = dict(
        _signed_payload(j, seed=seed, member_version=3, user_id="u-s"),
        authority_sig_suite="rot13",
    )
    await h._on_space_roster_snapshot(
        _snapshot([_entry(j, unsigned), _entry(j, odd_suite)])
    )
    assert "missing authority signature" in caplog.text
    assert "unknown authority_sig_suite" in caplog.text
    assert await remote.list_for_space(SPACE_ID) == []
    await db.shutdown()


async def test_a_roster_snapshot_never_regresses_a_newer_seat(tmp_dir):
    h, _spaces, remote, db, seed = await _make_handler(tmp_dir)
    j = FederationEventType.SPACE_MEMBER_JOINED
    left = FederationEventType.SPACE_MEMBER_LEFT
    await h._on_space_member_left(
        _event(left, _signed_payload(left, seed=seed, member_version=9))
    )
    await h._on_space_roster_snapshot(
        _snapshot([_entry(j, _signed_payload(j, seed=seed, member_version=5))])
    )
    assert await remote.get(SPACE_ID, MEMBER_INSTANCE, MEMBER_USER) is None
    await db.shutdown()


async def test_a_malformed_roster_snapshot_is_ignored(tmp_dir):
    h, _spaces, remote, db, _seed = await _make_handler(tmp_dir)
    await h._on_space_roster_snapshot(
        _event(FederationEventType.SPACE_ROSTER_SNAPSHOT, {"entries": "x"})
    )
    assert await remote.list_for_space(SPACE_ID) == []
    await db.shutdown()


async def test_an_applied_seat_announces_itself(tmp_dir):
    """A seat learned from gossip releases the writes held for it."""
    from socialhome.domain.events import SpaceRemoteSeatLive

    h, _spaces, _remote, db, seed = await _make_handler(tmp_dir)
    j = FederationEventType.SPACE_MEMBER_JOINED
    await h._on_space_member_joined(
        _event(j, _signed_payload(j, seed=seed, member_version=2))
    )
    live = [
        (e.space_id, e.instance_id, e.user_id)
        for e in (c.args[0] for c in h._bus.publish.await_args_list)
        if isinstance(e, SpaceRemoteSeatLive)
    ]
    assert live == [(SPACE_ID, MEMBER_INSTANCE, MEMBER_USER)]
    await db.shutdown()


# ── v_44: on the HOST, gossip never raises a seat; a lost admin seat is news ──


async def _hosted_handler(tmp_dir):
    """Same as ``_make_handler`` but this household HOSTS the space, and
    the bus is a recorder."""
    h, space_repo, rm, db, seed = await _make_handler(tmp_dir)
    h._own_instance_id = OWNER  # we are the host
    published: list = []

    async def _publish(evt):
        published.append(evt)

    h._bus = SimpleNamespace(publish=_publish)
    return h, space_repo, rm, db, seed, published


async def _gossip(h, seed, *, tombstoned=False, **kw):
    et = (
        FederationEventType.SPACE_MEMBER_LEFT
        if tombstoned
        else FederationEventType.SPACE_MEMBER_JOINED
    )
    payload = _signed_payload(et, seed=seed, **kw)
    if tombstoned:
        await h._on_space_member_left(_event(et, payload, from_instance=RELAY))
    else:
        await h._on_space_member_joined(_event(et, payload, from_instance=RELAY))


async def test_host_ignores_gossip_that_raises_a_seat_to_admin(tmp_dir):
    """SECURITY (v_44): a demoted household still holding the old seed
    signs ``JOINED role=admin`` for its own seat. On the host that would
    re-seat it as admin and hand it the next signing seed. Pinned."""
    h, _sr, rm, db, seed, _pub = await _hosted_handler(tmp_dir)
    try:
        await rm.add(
            space_id=SPACE_ID,
            instance_id=MEMBER_INSTANCE,
            user_id=MEMBER_USER,
            user_pk=None,
            display_name="R",
            role="member",
        )
        await _gossip(h, seed, member_version=50, role="admin")
        got = await rm.get(SPACE_ID, MEMBER_INSTANCE, MEMBER_USER)
        assert got.role == "member"
    finally:
        await db.shutdown()


async def test_host_never_seats_an_invented_admin(tmp_dir):
    """A seat the host never made cannot arrive as admin or moderator: the
    raise is refused outright, so no row is seated at all."""
    h, _sr, rm, db, seed, _pub = await _hosted_handler(tmp_dir)
    try:
        await _gossip(h, seed, member_version=3, role="moderator", user_id="ghost")
        assert (
            await rm.get_including_tombstones(SPACE_ID, MEMBER_INSTANCE, "ghost")
            is None
        )
        # A plain member seat from a seed holder still lands.
        await _gossip(h, seed, member_version=4, role="member", user_id="ghost")
        assert (await rm.get(SPACE_ID, MEMBER_INSTANCE, "ghost")).role == "member"
    finally:
        await db.shutdown()


async def test_member_household_still_mirrors_the_hosts_role(tmp_dir):
    """Only the host pins: a member household mirrors the role the
    authority signed (that is how a promotion reaches it)."""
    h, _sr, rm, db, seed = await _make_handler(tmp_dir)
    h._own_instance_id = "a-member-household"
    try:
        await _gossip(h, seed, member_version=2, role="admin")
        assert (await rm.get(SPACE_ID, MEMBER_INSTANCE, MEMBER_USER)).role == "admin"
    finally:
        await db.shutdown()


async def test_host_publishes_revocation_when_an_admin_seat_is_tombstoned(tmp_dir):
    """A delegated admin removed another admin while the owner was offline:
    the host learns from the LEFT gossip and must rotate."""
    h, _sr, rm, db, seed, published = await _hosted_handler(tmp_dir)
    try:
        await rm.add(
            space_id=SPACE_ID,
            instance_id=MEMBER_INSTANCE,
            user_id=MEMBER_USER,
            user_pk=None,
            display_name="R",
            role="admin",
        )
        await _gossip(h, seed, tombstoned=True, member_version=9, role="admin")
        revoked = [e for e in published if isinstance(e, SpaceAdminAuthorityRevoked)]
        assert revoked == [
            SpaceAdminAuthorityRevoked(
                space_id=SPACE_ID,
                instance_id=MEMBER_INSTANCE,
                occurred_at=revoked[0].occurred_at,
            )
        ]
        # v_77: the ended seat is announced too (the game tables follow).
        assert [type(e).__name__ for e in published] == [
            "SpaceRemoteSeatEnded",
            "SpaceAdminAuthorityRevoked",
        ]
    finally:
        await db.shutdown()


async def test_host_publishes_revocation_when_gossip_lowers_an_admin(tmp_dir):
    """Lowering is allowed (it only takes privilege away) — and it ends an
    admin seat, so it is a revocation."""
    h, _sr, rm, db, seed, published = await _hosted_handler(tmp_dir)
    try:
        await rm.add(
            space_id=SPACE_ID,
            instance_id=MEMBER_INSTANCE,
            user_id=MEMBER_USER,
            user_pk=None,
            display_name="R",
            role="admin",
        )
        await _gossip(h, seed, member_version=9, role="member")
        assert (await rm.get(SPACE_ID, MEMBER_INSTANCE, MEMBER_USER)).role == "member"
        assert [type(e) for e in published if not hasattr(e, "user_id")] == [
            SpaceAdminAuthorityRevoked
        ]
    finally:
        await db.shutdown()


async def test_no_revocation_for_a_non_admin_seat_or_a_mirror(tmp_dir):
    h, _sr, rm, db, seed, published = await _hosted_handler(tmp_dir)
    try:
        await rm.add(
            space_id=SPACE_ID,
            instance_id=MEMBER_INSTANCE,
            user_id=MEMBER_USER,
            user_pk=None,
            display_name="R",
            role="member",
        )
        await _gossip(h, seed, tombstoned=True, member_version=9)
        assert not [e for e in published if isinstance(e, SpaceAdminAuthorityRevoked)]
    finally:
        await db.shutdown()


async def test_the_hosts_snapshot_names_its_owner_seat(tmp_dir):
    """Migration 0070: the host ships its owner as ``owner``; the stub
    records that seat (and still mirrors it as a plain ``member`` row)."""
    h, spaces, remote, db, seed = await _make_handler(tmp_dir)
    j = FederationEventType.SPACE_MEMBER_JOINED
    owner_entry = _signed_payload(
        j,
        seed=seed,
        member_version=2,
        role="owner",
        user_id="u-anna",
        instance_id=OWNER,
    )
    await h._on_space_roster_snapshot(_snapshot([_entry(j, owner_entry)]))
    assert await spaces.get_owner_user_id(SPACE_ID) == "u-anna"
    seat = await remote.get(SPACE_ID, OWNER, "u-anna")
    assert seat is not None and seat.role == "member"
    await db.shutdown()


async def test_only_the_host_can_name_the_owner_seat(tmp_dir):
    """A validly signed snapshot relayed by another household (any seed
    holder can sign) names no owner — only the host's own does."""
    h, spaces, _remote, db, seed = await _make_handler(tmp_dir)
    j = FederationEventType.SPACE_MEMBER_JOINED
    forged_owner = _signed_payload(
        j,
        seed=seed,
        member_version=2,
        role="owner",
        user_id="u-mallory",
        instance_id=OWNER,
    )
    await h._on_space_roster_snapshot(
        _snapshot([_entry(j, forged_owner)], from_instance=RELAY)
    )
    # An "owner" on a household that isn't the host names nobody either.
    elsewhere = _signed_payload(
        j, seed=seed, member_version=3, role="owner", user_id="u-x", instance_id="p-x"
    )
    await h._on_space_roster_snapshot(_snapshot([_entry(j, elsewhere)]))
    assert await spaces.get_owner_user_id(SPACE_ID) is None
    await db.shutdown()


# ── A roster in parts: complete only when every part was applied ─────────


def _thousand_seats(seed: bytes) -> list[dict]:
    j = FederationEventType.SPACE_MEMBER_JOINED
    return [
        _entry(
            j,
            _signed_payload(
                j,
                seed=seed,
                member_version=n + 1,
                user_id=f"u-{n:04d}",
                instance_id=f"p-{n % 300}",
            ),
        )
        for n in range(1000)
    ]


def _part_events(payloads: list[dict]) -> list:
    return [
        _event(FederationEventType.SPACE_ROSTER_SNAPSHOT, payload, from_instance=OWNER)
        for payload in payloads
    ]


async def _seated(remote) -> int:
    rows = await remote._db.fetchall(
        "SELECT COUNT(*) AS n FROM space_remote_members WHERE space_id=?"
        " AND user_id LIKE 'u-%'",
        (SPACE_ID,),
    )
    return int(rows[0]["n"])


async def test_a_roster_in_parts_is_complete_once_every_part_was_applied(tmp_dir):
    """A 1000-seat roster as the host sends it — parts a household behind a
    GFS can take — through the real handler: every seat lands, and the
    version is noted for the echo once, when the last missing part arrived
    (whatever the order)."""
    h, _spaces, remote, db, seed = await _make_handler(tmp_dir)
    noted = _NotingSpaceService()
    h.attach_space_service(noted)
    payloads = roster_snapshot_parts(
        SPACE_ID, _thousand_seats(seed), roster_version=1000
    )
    assert len(payloads) > 3
    events = _part_events(payloads)
    for event in [events[-1], *events[:-1]]:  # the last part first
        assert noted.applied == []
        await h._on_space_roster_snapshot(event)
    assert noted.applied == [(SPACE_ID, OWNER, 1000)]
    assert await _seated(remote) == 1000
    await db.shutdown()


async def test_a_roster_with_a_lost_part_is_not_noted_complete(tmp_dir):
    """A part the relay accepted and then dropped: the household must not
    echo the version — the host would stop resending, and a removal in the
    lost part would never arrive."""
    h, _spaces, remote, db, seed = await _make_handler(tmp_dir)
    noted = _NotingSpaceService()
    h.attach_space_service(noted)
    payloads = roster_snapshot_parts(
        SPACE_ID, _thousand_seats(seed), roster_version=1000
    )
    events = _part_events(payloads)
    for event in [*events[:1], *events[2:]]:  # part 1 never arrives
        await h._on_space_roster_snapshot(event)
    assert noted.applied == []
    assert 0 < await _seated(remote) < 1000
    # The host's next send (a new snapshot id) heals it.
    again = roster_snapshot_parts(SPACE_ID, _thousand_seats(seed), roster_version=1000)
    for event in _part_events(again):
        await h._on_space_roster_snapshot(event)
    assert noted.applied == [(SPACE_ID, OWNER, 1000)]
    assert await _seated(remote) == 1000
    await db.shutdown()


async def test_a_roster_in_parts_after_a_missed_rotation(tmp_dir, monkeypatch):
    """The household missed an authority rotation: only a part that carries
    the host's cert lets it re-pin and verify. With the cert on the last
    part alone the earlier parts are refused — and then the version must
    not be noted; with the cert on every part (as the host sends them) all
    of it is applied and noted."""
    h, spaces, remote, db, _old_seed = await _make_handler(tmp_dir)
    noted = _NotingSpaceService()
    h.attach_space_service(noted)
    rotated = generate_space_keypair()

    async def _repin(space_repo, space, cert, *, own_instance_id):
        assert cert == {"cert": "for-the-new-key"}
        await space_repo.set_space_pubkey(space.id, rotated.public_key.hex())
        return AuthorityCertOutcome.APPLIED

    monkeypatch.setattr(handler_module, "apply_authority_cert", _repin)
    entries = _thousand_seats(rotated.private_key)
    payloads = roster_snapshot_parts(
        SPACE_ID,
        entries,
        roster_version=1000,
        authority_cert={"cert": "for-the-new-key"},
    )
    assert all(p["authority_cert"] == {"cert": "for-the-new-key"} for p in payloads)
    # The cert on the last part only: parts before it cannot be verified.
    stripped = [
        {k: v for k, v in p.items() if k != "authority_cert"} for p in payloads[:-1]
    ] + [payloads[-1]]
    for event in _part_events(stripped):
        await h._on_space_roster_snapshot(event)
    assert noted.applied == []
    assert await _seated(remote) < 1000
    # As the host sends them (a fresh send): every part re-pins or verifies.
    await spaces.set_space_pubkey(SPACE_ID, "00" * 32)
    fresh = roster_snapshot_parts(
        SPACE_ID,
        entries,
        roster_version=1000,
        authority_cert={"cert": "for-the-new-key"},
    )
    for event in _part_events(fresh):
        await h._on_space_roster_snapshot(event)
    assert noted.applied == [(SPACE_ID, OWNER, 1000)]
    assert await _seated(remote) == 1000
    await db.shutdown()


async def test_a_part_naming_a_part_out_of_range_never_completes_a_roster(tmp_dir):
    h, _spaces, _remote, db, seed = await _make_handler(tmp_dir)
    noted = _NotingSpaceService()
    h.attach_space_service(noted)
    j = FederationEventType.SPACE_MEMBER_JOINED
    entry = _entry(j, _signed_payload(j, seed=seed, member_version=4))
    for bad in (
        {"snapshot_id": "s1", "part": 5, "parts": 2},
        {"snapshot_id": "s1", "part": -1, "parts": 2},
        {"snapshot_id": "s1", "part": 0, "parts": 10**9},
        {"snapshot_id": "", "part": 0, "parts": 2},
        {"snapshot_id": "s1", "part": True, "parts": 2},
        {"snapshot_id": "s1", "part": 0, "parts": 2},  # one of two only
    ):
        await h._on_space_roster_snapshot(
            _event(
                FederationEventType.SPACE_ROSTER_SNAPSHOT,
                {"space_id": SPACE_ID, "entries": [entry], "roster_version": 9, **bad},
                from_instance=OWNER,
            )
        )
    assert noted.applied == []
    await db.shutdown()


# ── Round 5: a host snapshot never infers a removal from absence ─────────


async def _r5_handler(tmp_dir):
    h, spaces, remote, db, seed = await _make_handler(tmp_dir)
    h._own_instance_id = "me-instance"
    return h, spaces, remote, db, seed


async def _r5_mirror(remote, instance_id, user_id, version, *, tombstoned=False):
    await remote.apply_member_event(
        space_id=SPACE_ID,
        user_id=user_id,
        instance_id=instance_id,
        display_name=user_id,
        user_pk=None,
        role="member",
        member_version=version,
        tombstoned=tombstoned,
    )


def _r5_snapshot(entries, *, version, **extra):
    """A host snapshot — with the round-4 ``authoritative`` flag a host of
    that build sent, which must mean nothing now."""
    return _event(
        FederationEventType.SPACE_ROSTER_SNAPSHOT,
        {
            "space_id": SPACE_ID,
            "entries": entries,
            "roster_version": version,
            "authoritative": True,
            **extra,
        },
        from_instance=OWNER,
    )


async def _r5_live(remote) -> set[tuple[str, str]]:
    return {(r.instance_id, r.user_id) for r in await remote.list_for_space(SPACE_ID)}


async def test_rev_stale_snapshot_does_not_resurrect_a_leaver(tmp_dir):
    """Reviewer repro (round 4): a newer snapshot carries the leaver's
    tombstone (v=15); a delayed OLDER snapshot (v=12, built before the
    leave, held by a GFS) names the seat live — it must not come back."""
    h, _spaces, remote, db, seed = await _r5_handler(tmp_dir)
    j = FederationEventType.SPACE_MEMBER_JOINED
    left = FederationEventType.SPACE_MEMBER_LEFT
    await _r5_mirror(remote, "p-l", "x-leaver", 10)
    owner_new = _signed_payload(
        j, seed=seed, member_version=20, user_id="x-owner", instance_id=OWNER
    )
    gone = _signed_payload(
        left, seed=seed, member_version=15, user_id="x-leaver", instance_id="p-l"
    )
    await h._on_space_roster_snapshot(
        _r5_snapshot([_entry(j, owner_new), _entry(left, gone)], version=20)
    )
    assert ("p-l", "x-leaver") not in await _r5_live(remote)
    owner_old = _signed_payload(
        j, seed=seed, member_version=12, user_id="x-owner", instance_id=OWNER
    )
    leaver_old = _signed_payload(
        j, seed=seed, member_version=12, user_id="x-leaver", instance_id="p-l"
    )
    await h._on_space_roster_snapshot(
        _r5_snapshot([_entry(j, owner_old), _entry(j, leaver_old)], version=12)
    )
    assert ("p-l", "x-leaver") not in await _r5_live(remote)
    await db.shutdown()


async def test_rev_an_equal_version_live_entry_does_not_undo_a_left(tmp_dir):
    """Reviewer repro (round 4): a delegated admin's LEFT at v=7 applied;
    the host, not told yet, names the seat live at v=7 — the kick stays."""
    h, _spaces, remote, db, seed = await _r5_handler(tmp_dir)
    j = FederationEventType.SPACE_MEMBER_JOINED
    await _r5_mirror(remote, "p-k", "x-kicked", 7, tombstoned=True)
    owner = _signed_payload(
        j, seed=seed, member_version=9, user_id="x-owner", instance_id=OWNER
    )
    k = _signed_payload(
        j, seed=seed, member_version=7, user_id="x-kicked", instance_id="p-k"
    )
    await h._on_space_roster_snapshot(
        _r5_snapshot([_entry(j, owner), _entry(j, k)], version=9)
    )
    assert ("p-k", "x-kicked") not in await _r5_live(remote)
    await db.shutdown()


async def test_a_seat_the_host_has_not_heard_of_stays_seated(tmp_dir):
    """BLOCKER (round 4): a delegated admin seats X while the owner is
    offline; the owner's snapshot (its BEGIN raced the admin's gossip) does
    not name X — X stays seated, with no seat-ended effects, and its posts
    are accepted."""
    h, _spaces, remote, db, seed = await _r5_handler(tmp_dir)
    j = FederationEventType.SPACE_MEMBER_JOINED
    await _r5_mirror(remote, "p-x", "x-by-admin", 5)
    owner = _signed_payload(
        j, seed=seed, member_version=9, user_id="x-owner", instance_id=OWNER
    )
    await h._on_space_roster_snapshot(_r5_snapshot([_entry(j, owner)], version=9))
    assert ("p-x", "x-by-admin") in await _r5_live(remote)
    # No seat-ended effect: the member directory keeps X's card (it clears a
    # card only on SpaceRemoteSeatEnded) and the household stays a target.
    ended = [
        c.args[0]
        for c in h._bus.publish.await_args_list
        if type(c.args[0]).__name__ == "SpaceRemoteSeatEnded"
    ]
    assert ended == []
    # X's posts are still accepted (§24.11 authorship over the same mirror).
    users = AsyncMock()
    users.get_by_user_id = AsyncMock(return_value=None)
    authorship = SpaceAuthorship(
        space_repo=_spaces, remote_member_repo=remote, user_repo=users
    )
    post = _event(FederationEventType.SPACE_POST_CREATED, {}, from_instance="p-x")
    assert await authorship.may_author(post, SPACE_ID, "x-by-admin")
    await db.shutdown()


async def test_a_tombstone_in_the_snapshot_removes_a_seat_the_member_missed(
    tmp_dir,
):
    """The host's own tombstone, carried with its version and signature,
    removes a seat whose LEFT gossip the member never got."""
    h, _spaces, remote, db, seed = await _r5_handler(tmp_dir)
    j = FederationEventType.SPACE_MEMBER_JOINED
    left = FederationEventType.SPACE_MEMBER_LEFT
    await _r5_mirror(remote, "p-m", "x-missed", 4)
    owner = _signed_payload(
        j, seed=seed, member_version=9, user_id="x-owner", instance_id=OWNER
    )
    gone = _signed_payload(
        left, seed=seed, member_version=8, user_id="x-missed", instance_id="p-m"
    )
    await h._on_space_roster_snapshot(
        _r5_snapshot([_entry(j, owner), _entry(left, gone)], version=9)
    )
    assert ("p-m", "x-missed") not in await _r5_live(remote)
    await db.shutdown()


async def test_rev_the_reviewers_stale_snapshot_sequence_flaps_nothing(tmp_dir):
    """Reviewer repro, exactly (round 4): S_new (v=20) does not name a
    host-local seat at v=10, then a delayed S_old (v=12) names it. SF3: a
    complete host snapshot speaks for the host's OWN seats, so S_new ends
    the seat — at v=20, so S_old (v=12) cannot bring it back: no flap, one
    seat-ended effect."""
    h, _spaces, remote, db, seed = await _r5_handler(tmp_dir)
    j = FederationEventType.SPACE_MEMBER_JOINED
    await _r5_mirror(remote, OWNER, "x-leaver", 10)
    owner_new = _signed_payload(
        j, seed=seed, member_version=20, user_id="x-owner", instance_id=OWNER
    )
    await h._on_space_roster_snapshot(_r5_snapshot([_entry(j, owner_new)], version=20))
    assert (OWNER, "x-leaver") not in await _r5_live(remote)
    owner_old = _signed_payload(
        j, seed=seed, member_version=12, user_id="x-owner", instance_id=OWNER
    )
    leaver_old = _signed_payload(
        j, seed=seed, member_version=12, user_id="x-leaver", instance_id=OWNER
    )
    await h._on_space_roster_snapshot(
        _r5_snapshot([_entry(j, owner_old), _entry(j, leaver_old)], version=12)
    )
    assert (OWNER, "x-leaver") not in await _r5_live(remote)
    gone = await remote.get_including_tombstones(SPACE_ID, OWNER, "x-leaver")
    assert gone.tombstoned and gone.member_version == 20
    ended = [
        c.args[0]
        for c in h._bus.publish.await_args_list
        if type(c.args[0]).__name__ == "SpaceRemoteSeatEnded"
    ]
    assert [(e.instance_id, e.user_id) for e in ended] == [(OWNER, "x-leaver")]
    await db.shutdown()


# ── SF3: a complete host snapshot speaks for the host's own seats ────────


async def test_a_host_local_departure_the_member_missed_is_healed(tmp_dir):
    """SF3 (round 5 review): the host's own people are seated only by the
    host — no delegated admin can seat a user of the owner's household — so
    a complete, verified host snapshot is authoritative for seats of the
    HOST'S instance: one it does not name (a departure or ban whose LEFT
    gossip the member missed) is ended at the snapshot's version. A host
    seat newer than the snapshot stays; every other household's seat is
    untouched (the round-4 blocker cannot return)."""
    h, _spaces, remote, db, seed = await _r5_handler(tmp_dir)
    j = FederationEventType.SPACE_MEMBER_JOINED
    await _r5_mirror(remote, OWNER, "x-gone", 5)
    await _r5_mirror(remote, OWNER, "x-newer", 12)
    await _r5_mirror(remote, "p-admin-seated", "x-by-admin", 5)
    owner = _signed_payload(
        j, seed=seed, member_version=10, user_id="x-owner", instance_id=OWNER
    )
    await h._on_space_roster_snapshot(_r5_snapshot([_entry(j, owner)], version=10))
    live = await _r5_live(remote)
    assert (OWNER, "x-gone") not in live
    assert {
        (OWNER, "x-owner"),
        (OWNER, "x-newer"),
        ("p-admin-seated", "x-by-admin"),
    } <= live
    gone = await remote.get_including_tombstones(SPACE_ID, OWNER, "x-gone")
    assert gone.tombstoned and gone.member_version == 10
    await db.shutdown()


async def test_only_a_whole_verified_host_snapshot_ends_a_host_seat(tmp_dir):
    """Not from the host, a refused entry, or a part still missing: no host
    seat is ended."""
    h, _spaces, remote, db, seed = await _r5_handler(tmp_dir)
    j = FederationEventType.SPACE_MEMBER_JOINED
    await _r5_mirror(remote, OWNER, "x-gone", 5)
    owner = _entry(
        j,
        _signed_payload(
            j, seed=seed, member_version=10, user_id="x-owner", instance_id=OWNER
        ),
    )
    forged = _entry(
        j, _signed_payload(j, seed=b"\x01" * 32, member_version=3, user_id="x-f")
    )
    not_host = _r5_snapshot([owner], version=10)
    not_host.from_instance = "p-other"
    for event in (
        not_host,
        _r5_snapshot([owner, forged], version=10),
        _r5_snapshot([owner], version=10, snapshot_id="s1", part=0, parts=2),
    ):
        await h._on_space_roster_snapshot(event)
        assert (OWNER, "x-gone") in await _r5_live(remote)
    await db.shutdown()


async def test_a_host_snapshot_in_parts_ends_a_host_seat_once_complete(tmp_dir):
    """The host seats named across every part count."""
    h, _spaces, remote, db, seed = await _r5_handler(tmp_dir)
    await _r5_mirror(remote, OWNER, "x-gone", 5)
    entries = _thousand_seats(seed)
    j = FederationEventType.SPACE_MEMBER_JOINED
    entries.append(
        _entry(
            j,
            _signed_payload(
                j, seed=seed, member_version=900, user_id="u-host", instance_id=OWNER
            ),
        )
    )
    events = _part_events(roster_snapshot_parts(SPACE_ID, entries, roster_version=1000))
    for event in events:
        assert (OWNER, "x-gone") in await _r5_live(remote)
        await h._on_space_roster_snapshot(event)
    live = await _r5_live(remote)
    assert (OWNER, "x-gone") not in live and (OWNER, "u-host") in live
    await db.shutdown()


# ── A removal the host has not seen is re-stated to it ─────────────────
#
# A delegated admin removed a seat while the owner was unreachable and the
# LEFT gossip never arrived there. The owner's next snapshot still names the
# seat live; the seed-holding receiver answers with that one removal.

ME = "me-instance"
KICKED = "p-kicked"
KICKED_USER = "x-kicked"


class _Outbox:
    """Records single-recipient sends; a broadcast is recorded apart."""

    def __init__(self, *, fail: bool = False) -> None:
        self.sent: list[tuple[str, object, dict, str | None]] = []
        self.broadcast_to_space_members = AsyncMock()
        self.fail = fail

    async def send_with_mesh_fallback(
        self, *, to_instance_id, event_type, payload, space_id=None
    ):
        if self.fail:
            raise RuntimeError("transport down")
        self.sent.append((to_instance_id, event_type, payload, space_id))
        return SimpleNamespace(ok=True, error=None)


async def _restating_handler(tmp_dir, *, delegated=True, hold_seed=True, fail=False):
    """A member household of a delegated-admin space that holds the seed."""
    h, spaces, remote, db, seed = await _r5_handler(tmp_dir)
    if delegated:
        space = await spaces.get(SPACE_ID)
        await spaces.save(
            dataclasses.replace(
                space, features=SpaceFeatures(delegated_admin_authority=True)
            )
        )
    if hold_seed:
        await spaces.set_space_seed(SPACE_ID, seed)
    h._federation = _Outbox(fail=fail)
    return h, spaces, remote, db, seed


async def _kicked_tombstone(remote, version=7, *, instance_id=KICKED, user=KICKED_USER):
    await remote.apply_member_event(
        space_id=SPACE_ID,
        user_id=user,
        instance_id=instance_id,
        display_name="Kim",
        user_pk="aa" * 32,
        role="admin",
        member_version=version,
        tombstoned=True,
    )


def _host_names_live(seed, version=7, *, instance_id=KICKED, user=KICKED_USER):
    j = FederationEventType.SPACE_MEMBER_JOINED
    return _entry(
        j,
        _signed_payload(
            j,
            seed=seed,
            member_version=version,
            role="admin",
            user_id=user,
            instance_id=instance_id,
        ),
    )


async def test_a_removal_the_host_names_live_is_restated_to_the_host_only(tmp_dir):
    h, spaces, remote, db, seed = await _restating_handler(tmp_dir)
    await _kicked_tombstone(remote, 7)
    await h._on_space_roster_snapshot(
        _r5_snapshot([_host_names_live(seed, 7)], version=9)
    )
    out = h._federation
    assert len(out.sent) == 1
    to, event_type, payload, space_id = out.sent[0]
    assert to == OWNER
    assert event_type is FederationEventType.SPACE_MEMBER_LEFT
    assert space_id == SPACE_ID
    assert payload["member_version"] == 7
    assert (payload["instance_id"], payload["user_id"]) == (KICKED, KICKED_USER)
    assert (payload["role"], payload["display_name"]) == ("admin", "Kim")
    assert payload["user_pk"] == "aa" * 32
    space = await spaces.get(SPACE_ID)
    assert (
        handler_module._check_roster_sig(
            FederationEventType.SPACE_MEMBER_LEFT.value,
            SPACE_ID,
            payload,
            space.identity_public_key,
        )
        is None
    )
    out.broadcast_to_space_members.assert_not_called()
    # Nothing local moved: same tombstone, same version, no new sequence.
    row = await remote.get_including_tombstones(SPACE_ID, KICKED, KICKED_USER)
    assert row.tombstoned and row.member_version == 7
    assert space.roster_sequence == 0
    await db.shutdown()


async def test_a_lower_version_live_entry_is_restated_at_the_tombstones_version(
    tmp_dir,
):
    h, _spaces, remote, db, seed = await _restating_handler(tmp_dir)
    await _kicked_tombstone(remote, 7)
    await h._on_space_roster_snapshot(
        _r5_snapshot([_host_names_live(seed, 3)], version=9)
    )
    assert [p["member_version"] for _to, _et, p, _s in h._federation.sent] == [7]
    await db.shutdown()


async def test_no_restatement_without_the_seed_of_the_pinned_key(tmp_dir):
    h, spaces, remote, db, seed = await _restating_handler(tmp_dir, hold_seed=False)
    await _kicked_tombstone(remote, 7)
    snap = _r5_snapshot([_host_names_live(seed, 7)], version=9)
    await h._on_space_roster_snapshot(snap)
    assert h._federation.sent == []
    # A seed of another key (a stale one) signs nothing the host would take.
    await spaces.set_space_seed(SPACE_ID, generate_space_keypair().private_key)
    await h._on_space_roster_snapshot(snap)
    assert h._federation.sent == []
    await db.shutdown()


async def test_no_restatement_while_delegation_is_off(tmp_dir):
    h, _spaces, remote, db, seed = await _restating_handler(tmp_dir, delegated=False)
    await _kicked_tombstone(remote, 7)
    await h._on_space_roster_snapshot(
        _r5_snapshot([_host_names_live(seed, 7)], version=9)
    )
    assert h._federation.sent == []
    await db.shutdown()


async def test_no_restatement_for_a_snapshot_that_is_not_the_hosts(tmp_dir):
    h, _spaces, remote, db, seed = await _restating_handler(tmp_dir)
    await _kicked_tombstone(remote, 7)
    await h._on_space_roster_snapshot(
        _snapshot([_host_names_live(seed, 7)], from_instance=RELAY)
    )
    assert h._federation.sent == []
    await db.shutdown()


async def test_no_restatement_on_the_host_itself(tmp_dir):
    h, _spaces, remote, db, seed = await _restating_handler(tmp_dir)
    h._own_instance_id = OWNER
    await _kicked_tombstone(remote, 7)
    await h._on_space_roster_snapshot(
        _r5_snapshot([_host_names_live(seed, 7)], version=9)
    )
    assert h._federation.sent == []
    await db.shutdown()


async def test_a_newer_live_entry_applies_and_is_not_restated(tmp_dir):
    h, _spaces, remote, db, seed = await _restating_handler(tmp_dir)
    await _kicked_tombstone(remote, 7)
    await h._on_space_roster_snapshot(
        _r5_snapshot([_host_names_live(seed, 8)], version=9)
    )
    assert h._federation.sent == []
    assert (KICKED, KICKED_USER) in await _r5_live(remote)
    await db.shutdown()


async def test_no_restatement_for_the_hosts_or_our_own_seats(tmp_dir):
    h, _spaces, remote, db, seed = await _restating_handler(tmp_dir)
    await _kicked_tombstone(remote, 7, instance_id=OWNER, user="x-owner2")
    await _kicked_tombstone(remote, 7, instance_id=ME, user="x-mine")
    await h._on_space_roster_snapshot(
        _r5_snapshot(
            [
                _host_names_live(seed, 7, instance_id=OWNER, user="x-owner2"),
                _host_names_live(seed, 7, instance_id=ME, user="x-mine"),
            ],
            version=9,
        )
    )
    assert h._federation.sent == []
    await db.shutdown()


async def test_no_restatement_of_a_removal_written_under_an_older_key(tmp_dir):
    """A tombstone from before the last rotation may be a revoked seed
    holder's: it is never signed again with the current key."""
    h, _spaces, remote, db, seed = await _restating_handler(tmp_dir)
    await _kicked_tombstone(remote, 7)
    await db.enqueue(
        "UPDATE spaces SET authority_key_epoch = 1 WHERE id = ?", (SPACE_ID,)
    )
    await h._on_space_roster_snapshot(
        _r5_snapshot([_host_names_live(seed, 7)], version=9)
    )
    assert h._federation.sent == []
    await db.shutdown()


async def test_the_same_removal_is_restated_once_per_interval(tmp_dir, monkeypatch):
    h, _spaces, remote, db, seed = await _restating_handler(tmp_dir)
    await _kicked_tombstone(remote, 7)
    clock = [1000.0]
    monkeypatch.setattr(handler_module, "_monotonic", lambda: clock[0])
    snap = _r5_snapshot([_host_names_live(seed, 7)], version=9)
    await h._on_space_roster_snapshot(snap)
    clock[0] += handler_module.ROSTER_REMOVAL_RESTATE_INTERVAL_S - 1
    await h._on_space_roster_snapshot(snap)
    assert len(h._federation.sent) == 1
    clock[0] += 2
    await h._on_space_roster_snapshot(snap)
    assert len(h._federation.sent) == 2
    await db.shutdown()


async def test_restatements_are_capped_per_snapshot(tmp_dir):
    h, _spaces, remote, db, seed = await _restating_handler(tmp_dir)
    cap = handler_module.ROSTER_REMOVAL_RESTATE_MAX
    assert cap == 16
    entries = []
    for i in range(cap + 4):
        await _kicked_tombstone(remote, 7, user=f"x-{i}")
        entries.append(_host_names_live(seed, 7, user=f"x-{i}"))
    await h._on_space_roster_snapshot(_r5_snapshot(entries, version=9))
    assert len(h._federation.sent) == cap
    # The rest go with the next snapshot — none of them twice.
    await h._on_space_roster_snapshot(_r5_snapshot(entries, version=9))
    assert len(h._federation.sent) == cap + 4
    assert len({p["user_id"] for _to, _et, p, _s in h._federation.sent}) == cap + 4
    await db.shutdown()


async def test_a_failing_restatement_never_breaks_the_snapshot(tmp_dir, caplog):
    h, _spaces, remote, db, seed = await _restating_handler(tmp_dir, fail=True)
    h._space_service = _NotingSpaceService()
    await _kicked_tombstone(remote, 7)
    j = FederationEventType.SPACE_MEMBER_JOINED
    other = _signed_payload(
        j, seed=seed, member_version=4, user_id="x-new", instance_id="p-new"
    )
    with caplog.at_level("WARNING"):
        await h._on_space_roster_snapshot(
            _r5_snapshot([_host_names_live(seed, 7), _entry(j, other)], version=9)
        )
    assert ("p-new", "x-new") in await _r5_live(remote)
    assert (KICKED, KICKED_USER) not in await _r5_live(remote)
    assert h._space_service.applied == [(SPACE_ID, OWNER, 9)]
    assert "re-stating the removal" in caplog.text
    # A send that failed is tried again with the next snapshot.
    h._federation.fail = False
    await h._on_space_roster_snapshot(
        _r5_snapshot([_host_names_live(seed, 7)], version=9)
    )
    assert len(h._federation.sent) == 1
    await db.shutdown()


async def test_the_host_takes_a_restated_removal_and_revokes_the_admin(tmp_dir):
    """Host side, unchanged: the re-stated LEFT at the version the host
    itself holds wins the tie as a removal and the admin seat is revoked."""
    h, _sr, rm, db, seed, published = await _hosted_handler(tmp_dir)
    try:
        await rm.apply_member_event(
            space_id=SPACE_ID,
            user_id=MEMBER_USER,
            instance_id=MEMBER_INSTANCE,
            display_name="R",
            user_pk=None,
            role="admin",
            member_version=7,
            tombstoned=False,
        )
        await _gossip(h, seed, tombstoned=True, member_version=7, role="admin")
        row = await rm.get_including_tombstones(SPACE_ID, MEMBER_INSTANCE, MEMBER_USER)
        assert row.tombstoned
        assert [
            e.instance_id
            for e in published
            if isinstance(e, SpaceAdminAuthorityRevoked)
        ] == [MEMBER_INSTANCE]
    finally:
        await db.shutdown()


# ── A removed household cannot gossip itself back in ─────────────────


async def _seat_then_kick(h, seed, *, role="admin"):
    await _gossip(h, seed, member_version=5, role=role)
    await _gossip(h, seed, tombstoned=True, member_version=6, role=role)


async def _joined_from(h, seed, sender, *, version=50, role="member", **kw):
    et = FederationEventType.SPACE_MEMBER_JOINED
    await h._on_space_member_joined(
        _event(
            et,
            _signed_payload(et, seed=seed, member_version=version, role=role, **kw),
            from_instance=sender,
        )
    )


async def test_a_removed_household_cannot_reseat_itself_on_a_member(tmp_dir, caplog):
    h, _sr, rm, db, seed = await _r5_handler(tmp_dir)
    try:
        await _seat_then_kick(h, seed)
        with caplog.at_level("WARNING"):
            await _joined_from(h, seed, MEMBER_INSTANCE)
        row = await rm.get_including_tombstones(SPACE_ID, MEMBER_INSTANCE, MEMBER_USER)
        assert row.tombstoned and row.member_version == 6
        assert "a removed household cannot re-seat itself" in caplog.text
    finally:
        await db.shutdown()


async def test_a_removed_household_cannot_reseat_itself_on_the_host(tmp_dir):
    h, _sr, rm, db, seed, published = await _hosted_handler(tmp_dir)
    try:
        await _seat_then_kick(h, seed, role="member")
        published.clear()
        await _joined_from(h, seed, MEMBER_INSTANCE)
        row = await rm.get_including_tombstones(SPACE_ID, MEMBER_INSTANCE, MEMBER_USER)
        assert row.tombstoned and row.member_version == 6
        assert published == []
    finally:
        await db.shutdown()


async def test_the_host_or_another_household_still_reseats_a_removed_seat(tmp_dir):
    for sender in (OWNER, RELAY):
        (tmp_dir / sender).mkdir()
        h, _sr, rm, db, seed = await _r5_handler(tmp_dir / sender)
        try:
            await _seat_then_kick(h, seed)
            await _joined_from(h, seed, sender)
            row = await rm.get(SPACE_ID, MEMBER_INSTANCE, MEMBER_USER)
            assert row is not None and row.member_version == 50
        finally:
            await db.shutdown()


async def test_the_hosts_snapshot_still_reseats_a_removed_seat(tmp_dir):
    """A snapshot is the host's statement, whoever the entry seats."""
    h, _sr, rm, db, seed = await _r5_handler(tmp_dir)
    try:
        await _seat_then_kick(h, seed)
        j = FederationEventType.SPACE_MEMBER_JOINED
        await h._on_space_roster_snapshot(
            _r5_snapshot(
                [_entry(j, _signed_payload(j, seed=seed, member_version=50))],
                version=50,
            )
        )
        assert await rm.get(SPACE_ID, MEMBER_INSTANCE, MEMBER_USER) is not None
    finally:
        await db.shutdown()


async def test_an_admin_household_reseats_its_own_person_who_left(tmp_dir):
    """A household that still holds a live admin seat here is a seed
    holder by right: it seats its own people, one who left included."""
    h, _sr, rm, db, seed = await _r5_handler(tmp_dir)
    try:
        await _gossip(h, seed, member_version=4, role="admin", user_id="ru-admin")
        await _seat_then_kick(h, seed, role="member")
        await _joined_from(h, seed, MEMBER_INSTANCE)
        assert await rm.get(SPACE_ID, MEMBER_INSTANCE, MEMBER_USER) is not None
    finally:
        await db.shutdown()


async def test_the_host_reseats_its_own_person_who_left(tmp_dir):
    h, _sr, rm, db, seed = await _r5_handler(tmp_dir)
    try:
        await _gossip(h, seed, member_version=5, instance_id=OWNER, user_id="x-o2")
        await _gossip(
            h,
            seed,
            tombstoned=True,
            member_version=6,
            instance_id=OWNER,
            user_id="x-o2",
        )
        await _joined_from(h, seed, OWNER, instance_id=OWNER, user_id="x-o2")
        assert await rm.get(SPACE_ID, OWNER, "x-o2") is not None
    finally:
        await db.shutdown()


async def test_a_self_joined_for_a_seat_never_removed_is_taken_as_before(tmp_dir):
    h, _sr, rm, db, seed = await _r5_handler(tmp_dir)
    try:
        await _joined_from(h, seed, MEMBER_INSTANCE, version=3)
        await _joined_from(h, seed, MEMBER_INSTANCE, version=4, role="admin")
        row = await rm.get(SPACE_ID, MEMBER_INSTANCE, MEMBER_USER)
        assert row.member_version == 4 and row.role == "admin"
    finally:
        await db.shutdown()


async def test_a_removed_household_cannot_seat_a_fresh_person_either(tmp_dir, caplog):
    """The kicked household, still holding the seed, signs a JOINED for a
    user id nobody removed: there is no tombstone for THAT seat, but the
    household was removed here and holds no admin seat — it seats nobody."""
    h, _sr, rm, db, seed = await _r5_handler(tmp_dir)
    try:
        await _seat_then_kick(h, seed)
        with caplog.at_level("WARNING"):
            await _joined_from(h, seed, MEMBER_INSTANCE, user_id="uid-fresh")
        assert (
            await rm.get_including_tombstones(SPACE_ID, MEMBER_INSTANCE, "uid-fresh")
            is None
        )
        assert "a removed household cannot re-seat itself" in caplog.text
    finally:
        await db.shutdown()


async def test_a_removed_household_cannot_seat_another_household(tmp_dir, caplog):
    """The kicked household, still holding the seed, signs a JOINED that
    seats a SECOND household it controls and sends it itself: a household
    we hold a removal for, with no admin seat, seats nobody at all. The
    same entry from a household in good standing still lands."""
    h, _sr, rm, db, seed = await _r5_handler(tmp_dir)
    try:
        await _seat_then_kick(h, seed)
        with caplog.at_level("WARNING"):
            await _joined_from(
                h, seed, MEMBER_INSTANCE, instance_id="peer-second", user_id="uid-2"
            )
        assert (
            await rm.get_including_tombstones(SPACE_ID, "peer-second", "uid-2") is None
        )
        assert "a removed household seats nobody" in caplog.text
        await _joined_from(h, seed, OWNER, instance_id="peer-second", user_id="uid-2")
        assert await rm.get(SPACE_ID, "peer-second", "uid-2") is not None
    finally:
        await db.shutdown()


async def test_a_stale_joined_never_makes_a_removed_household_a_target(tmp_dir):
    """SECURITY: a JOINED at or below a removal we hold is refused by the
    version guard — and must not put the removed household back into
    ``space_instances`` either, or every later fan-out (posts, rekeys)
    reaches it again. A repeat of a live seat's JOINED still restores a
    missing row."""
    h, spaces, remote, db, seed = await _make_handler(tmp_dir)
    j, left = (
        FederationEventType.SPACE_MEMBER_JOINED,
        FederationEventType.SPACE_MEMBER_LEFT,
    )
    await h._on_space_member_joined(
        _event(j, _signed_payload(j, seed=seed, member_version=4))
    )
    assert MEMBER_INSTANCE in await spaces.list_member_instances(SPACE_ID)
    # The equal-version repeat restores a row that went missing.
    await spaces.remove_space_instance(SPACE_ID, MEMBER_INSTANCE)
    await h._on_space_member_joined(
        _event(j, _signed_payload(j, seed=seed, member_version=4))
    )
    assert MEMBER_INSTANCE in await spaces.list_member_instances(SPACE_ID)
    await h._on_space_member_left(
        _event(left, _signed_payload(left, seed=seed, member_version=6))
    )
    assert MEMBER_INSTANCE not in await spaces.list_member_instances(SPACE_ID)
    stale = _entry(j, _signed_payload(j, seed=seed, member_version=4))
    await h._on_space_roster_snapshot(_snapshot([stale]))
    await h._on_space_member_joined(
        _event(j, _signed_payload(j, seed=seed, member_version=4))
    )
    seats = await remote.list_for_instance(
        SPACE_ID, MEMBER_INSTANCE, include_tombstoned=True
    )
    assert [s.tombstoned for s in seats] == [True]
    assert MEMBER_INSTANCE not in await spaces.list_member_instances(SPACE_ID)
    await db.shutdown()


# ── A new member household learns our version now, not at the sweep ──


def _nudges(h) -> list[str]:
    """The households the handler nudges the mesh announcement pass for."""
    calls: list[str] = []
    h.attach_member_household_added(calls.append)
    return calls


async def test_a_household_new_to_every_space_here_nudges_the_announcement(
    tmp_dir,
):
    """Roster gossip naming a household that holds no ``space_instances``
    row here at all — a co-member we may reach only over the mesh — nudges
    the scheduler's mesh announcement pass once its row exists, so it takes
    our claim (and a v_98 direct link) now rather than after the next
    30-minute sweep. A repeat of the seat, or another seat of the same
    household, nudges nothing."""
    h, spaces, _remote, db, seed = await _make_handler(tmp_dir)
    calls = _nudges(h)
    j = FederationEventType.SPACE_MEMBER_JOINED
    payload = _signed_payload(j, seed=seed, member_version=1)
    await h._on_space_member_joined(_event(j, payload))
    assert calls == [MEMBER_INSTANCE]
    assert MEMBER_INSTANCE in await spaces.list_member_instances(SPACE_ID)
    await h._on_space_member_joined(_event(j, payload))
    await h._on_space_member_joined(
        _event(j, _signed_payload(j, seed=seed, member_version=2, user_id="ru2"))
    )
    assert calls == [MEMBER_INSTANCE]
    await db.shutdown()


async def test_the_hosts_snapshot_nudges_for_a_household_its_join_seat_left_rowless(
    tmp_dir,
):
    """On the joiner the invitation's roster seats the other members without
    a ``space_instances`` row; the host's snapshot then makes the row for an
    equal-version seat (no seat goes live, no ``SpaceRemoteSeatLive``). That
    is when the household can take our claim, so the pass is nudged then."""
    h, _spaces, remote, db, seed = await _make_handler(tmp_dir)
    calls = _nudges(h)
    await remote.add(
        space_id=SPACE_ID,
        instance_id=MEMBER_INSTANCE,
        user_id=MEMBER_USER,
        user_pk=None,
        display_name="R",
        role="member",
    )
    j = FederationEventType.SPACE_MEMBER_JOINED
    await h._on_space_roster_snapshot(
        _snapshot([_entry(j, _signed_payload(j, seed=seed, member_version=1))])
    )
    assert calls == [MEMBER_INSTANCE]
    await db.shutdown()


async def test_no_nudge_for_a_household_already_in_another_space_or_a_tombstone(
    tmp_dir,
):
    """A household already a member household of another space here has
    had its chance at our claim; a removal makes no row at all."""
    h, spaces, _remote, db, seed = await _make_handler(tmp_dir)
    calls = _nudges(h)
    left = FederationEventType.SPACE_MEMBER_LEFT
    await h._on_space_member_left(
        _event(
            left,
            _signed_payload(left, seed=seed, member_version=3, instance_id="p-gone"),
        )
    )
    await spaces.add_space_instance("sp-other", MEMBER_INSTANCE)
    j = FederationEventType.SPACE_MEMBER_JOINED
    await h._on_space_member_joined(
        _event(j, _signed_payload(j, seed=seed, member_version=1))
    )
    assert calls == []
    await db.shutdown()


async def test_no_nudge_for_a_paired_household(tmp_dir):
    """A household we hold a confirmed row for gets our version from the
    confirmed-peer fan-out: its first member row runs no announcement pass
    (a pass reads every member household — never for nothing)."""
    h, _spaces, _remote, db, seed = await _make_handler(tmp_dir)
    calls = _nudges(h)
    h._federation = SimpleNamespace(
        is_confirmed_peer=AsyncMock(side_effect=lambda iid: iid == MEMBER_INSTANCE)
    )
    j = FederationEventType.SPACE_MEMBER_JOINED
    await h._on_space_member_joined(
        _event(j, _signed_payload(j, seed=seed, member_version=1))
    )
    assert calls == []
    await h._on_space_member_joined(
        _event(
            j,
            _signed_payload(
                j, seed=seed, member_version=1, user_id="u2", instance_id="mesh-x"
            ),
        )
    )
    assert calls == ["mesh-x"]
    await db.shutdown()


async def test_a_space_we_left_makes_no_rows_until_we_rejoin_it(tmp_dir):
    """While none of our people sits in the space (we left it,
    ``SpaceService.release_unjoined_space`` dropped its rows), a late or
    replayed roster entry makes no row and nudges nothing — the row would
    pin the household's seat and hide the rejoin's first row. Back in the
    space, the host's snapshot makes the row anew and nudges for it (the
    scheduler then tells it again, ``test_scheduler``): the version is
    re-learned without a restart."""
    h, spaces, _remote, db, seed = await _make_handler(tmp_dir)
    calls = _nudges(h)
    j = FederationEventType.SPACE_MEMBER_JOINED
    entry = _entry(j, _signed_payload(j, seed=seed, member_version=1))
    await h._on_space_roster_snapshot(_snapshot([entry]))
    assert calls == [MEMBER_INSTANCE]
    # Our last person leaves; the release drops the space's rows.
    await spaces.delete_member(SPACE_ID, LOCAL_USER)
    await spaces.remove_space_instance(SPACE_ID, MEMBER_INSTANCE)
    await h._on_space_roster_snapshot(_snapshot([entry]))
    assert calls == [MEMBER_INSTANCE]
    assert await spaces.list_member_instances(SPACE_ID) == []
    # We rejoin.
    await db.enqueue(
        "INSERT INTO space_members(space_id, user_id, role) VALUES(?, ?, 'member')",
        (SPACE_ID, LOCAL_USER),
    )
    await h._on_space_roster_snapshot(_snapshot([entry]))
    assert calls == [MEMBER_INSTANCE, MEMBER_INSTANCE]
    assert MEMBER_INSTANCE in await spaces.list_member_instances(SPACE_ID)
    await db.shutdown()
