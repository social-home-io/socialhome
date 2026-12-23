"""Tests for :class:`SpaceRoutedHandler` (§D2 PR 2 / v_6 mesh).

Covers:

* Send-then-relay-then-unwrap: an envelope shipped along [a, b, c]
  emerges as a synthesised :class:`FederationEvent` at c, with
  ``from_instance == a`` and ``routed_path == [a, b, c]``. The
  relay sees only the sealed ciphertext, never the plaintext.
* Reply leg: target ships an ACK via :meth:`send_routed_reply`; the
  origin unseals it and dispatches the inner event.
* Loop prevention: a relay drops an envelope whose ``route_id`` it
  has already seen.
* Cycle detection: an envelope whose forward path contains self
  beyond ``position+1`` is dropped.
* Wrong-next-hop: an envelope where ``path[position+1] != self`` is
  dropped (defensive).
* Missing target_eph_priv at unwrap → log + drop.
* Unknown direction → log + drop.
* send_routed validation: empty path / wrong origin raises.
* Defensive drops: missing route_id / path / position / non-dict
  sealed all dropped silently.
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
import logging
import os
import time
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from cryptography.exceptions import InvalidTag

from socialhome.crypto import (
    Ed25519Keypair,
    b64url_encode,
    derive_instance_id,
    generate_identity_keypair,
)
from socialhome.domain.federation import (
    DELIVERY_ERROR_DROPPED,
    DELIVERY_ERROR_QUEUED,
    DELIVERY_ERROR_RELAY_THROTTLED,
    DELIVERY_ERROR_RELAY_TOO_LARGE,
    DeliveryResult,
    FederationEvent,
    FederationEventType,
    InstanceSource,
    PairingStatus,
)
from socialhome.domain.federation_capabilities import FederationCapability
from socialhome.domain.federation_retention import (
    BACKOFF_SECONDS,
    EVICT_FIRST_KEY_PREFIXES,
    RELAYED_ROUTE_KEY_PREFIX,
)
from socialhome.domain.media_chunking import ADVERTISED_MAX_MESSAGE_BYTES
from socialhome.domain.relay_media_frame import RELAY_MEDIA_MAX_PLAINTEXT_BYTES
from socialhome.federation import routed_crypto
from socialhome.federation import routed_envelope as routed_envelope_mod
from socialhome.federation.encoder import FederationEncoder
from socialhome.federation.inbound_validator import RELAY_TIMESTAMP_SKEW_SECONDS
from socialhome.federation.relay_event_body import EVENT_BODY_SUITE_JSON
from socialhome.federation.route_discovery import (
    ROUTE_CACHE_TTL_S,
    RouteDiscoveryService,
)
from socialhome.federation.routed_envelope import (
    _DEFAULT_EPH_TTL_S,
    _DEFERRED_RETRANSMIT_DELAY_S,
    _MAX_PENDING_ROUTED,
    _MAX_RETAINED_INNER_BYTES,
    _MAX_ROUTED_PATH_LEN,
    _PENDING_ROUTED_TTL_S,
    _SEEN_NACKS_TTL_S,
    SpaceRoutedHandler,
    _PendingRouted,
)
from socialhome.routes.federation import INBOX_MAX_BODY_BYTES

# ── Test doubles ──────────────────────────────────────────────────────


@dataclass
class _FakeInstance:
    id: str
    status: PairingStatus = PairingStatus.CONFIRMED
    proto_version: int = 6
    source: InstanceSource = InstanceSource.MANUAL


class _FakeFederationRepo:
    def __init__(self, instances: dict[str, _FakeInstance] | None = None) -> None:
        self._instances = instances or {}

    async def get_instance(self, instance_id: str) -> _FakeInstance | None:
        return self._instances.get(instance_id)


class _LinkedFederationService:
    """In-memory link between nodes — ``send_event`` ships straight
    into the destination node's :class:`SpaceRoutedHandler`.
    """

    def __init__(
        self,
        *,
        own_instance_id: str,
        identity: Ed25519Keypair | None = None,
    ) -> None:
        self._own_instance_id = own_instance_id
        self.identity = identity or generate_identity_keypair()
        self.sent: list[dict[str, Any]] = []
        self.peers: dict[str, SpaceRoutedHandler] = {}
        #: ``instance_id → proto_version`` consulted by ``peer_supports``;
        #: unknown peers read as ``default_peer_version`` (current wire).
        self.peer_versions: dict[str, int] = {}
        self.default_peer_version: int = FederationCapability.MIN_FOR_ROUTE_STALE_NACK
        #: §24.11 post-decrypt gates the routed handler runs on a
        #: synthesised inner event before dispatch. Empty = allow all.
        self.gate_steps: list = []
        #: ``instance_id -> Ed25519 identity pk`` this node has pinned on
        #: its ``remote_instances`` rows, read by
        #: :meth:`peer_identity_public_key` when the routed unwrap
        #: authenticates a claimed origin.
        self.identity_pks: dict[str, bytes] = {}
        #: The spaces this household holds a row for (a seat of ours) —
        #: read by :meth:`holds_space`.
        self.held_spaces: set[str] = set()

    async def holds_space(self, space_id: str) -> bool:
        return space_id in self.held_spaces

    async def peer_identity_public_key(self, instance_id: str) -> bytes | None:
        return self.identity_pks.get(instance_id)

    def space_write_gates(self, *, hold_for_seat: bool = True) -> list:
        # A recording stand-in: the real composition is pinned by
        # tests/protocol/test_space_item_equivalence.py.
        self.hold_for_seat = hold_for_seat
        return self.post_decrypt_gate_steps(include_ban_check=True)

    def post_decrypt_gate_steps(self, *, include_ban_check: bool = False) -> list:
        return list(self.gate_steps)

    @property
    def own_instance_id(self) -> str:
        return self._own_instance_id

    @property
    def own_identity_seed(self) -> bytes:
        return self.identity.private_key

    @property
    def own_identity_pk(self) -> bytes:
        return self.identity.public_key

    async def peer_supports(self, instance_id: str, *, min_version: int) -> bool:
        version = self.peer_versions.get(instance_id, self.default_peer_version)
        return version >= min_version

    async def space_member_supports(
        self, instance_id: str, *, min_version: int
    ) -> bool:
        return await self.peer_supports(instance_id, min_version=min_version)

    async def claim_routed(self, origin: str, route_id: str) -> bool:
        claimed = self.__dict__.setdefault("claimed", set())
        if (origin, route_id) in claimed:
            return False
        claimed.add((origin, route_id))
        return True

    async def send_event(
        self,
        *,
        to_instance_id: str,
        event_type: FederationEventType,
        payload: dict,
        space_id: str | None = None,
        outbox_key: str | None = None,
        row_key: str | None = None,
        queue: bool = True,
    ) -> Any:
        self.sent.append(
            {
                "to": to_instance_id,
                "event_type": event_type,
                "payload": payload,
                "outbox_key": outbox_key,
                "row_key": row_key,
                "queue": queue,
            }
        )
        dest = self.peers.get(to_instance_id)
        if dest is None or event_type not in (
            FederationEventType.SPACE_ROUTED,
            FederationEventType.SPACE_ROUTE_STALE,
        ):
            # An unwired peer means "don't deliver in this test", not
            # "delivery failed": the transport accepted the envelope.
            # Tests that want ``ok=False`` patch ``send_event`` directly.
            return DeliveryResult(ok=True, instance_id=to_instance_id)
        ev = FederationEvent(
            msg_id=f"m-{len(self.sent)}",
            event_type=event_type,
            from_instance=self._own_instance_id,
            to_instance=to_instance_id,
            timestamp="2026-05-22T00:00:00Z",
            payload=payload,
        )

        # Fire-and-forget to mirror real transport.
        async def _deliver() -> None:
            if event_type is FederationEventType.SPACE_ROUTE_STALE:
                await dest._on_route_stale(ev)
            else:
                await dest._on_routed(ev)

        asyncio.create_task(_deliver())
        return DeliveryResult(ok=True, instance_id=to_instance_id)


@dataclass
class _Node:
    instance_id: str
    fed: _LinkedFederationService
    repo: _FakeFederationRepo
    handler: SpaceRoutedHandler
    dispatched: list[FederationEvent]
    #: ``target_eph_pk_b64 → target_eph_priv_b64`` — populated by the
    #: test driver when the test mints an ephemeral *for* this node;
    #: the handler's ``target_eph_lookup`` reads it on unwrap.
    target_eph_store: dict[str, str]


def _build_chain(
    node_ids: list[str],
    *,
    identities: dict[str, Ed25519Keypair] | None = None,
) -> dict[str, _Node]:
    """Build a chain of nodes wired against each other.

    Each node's :class:`SpaceRoutedHandler` ships to other nodes'
    handlers via ``_LinkedFederationService``. The handler's
    ``target_eph_lookup`` reads from each node's ``target_eph_store``
    — the test mints an ephemeral for the target node and seeds the
    pub → priv mapping before shipping ``send_routed``.
    """
    nodes: dict[str, _Node] = {}
    for node_id in node_ids:
        dispatched: list[FederationEvent] = []
        target_eph_store: dict[str, str] = {}

        async def _dispatcher(
            ev: FederationEvent,
            captured: list[FederationEvent] = dispatched,
        ) -> None:
            captured.append(ev)

        def _lookup(pub: str, store: dict[str, str] = target_eph_store) -> str | None:
            return store.get(pub)

        fed = _LinkedFederationService(
            own_instance_id=node_id,
            identity=(identities or {}).get(node_id),
        )
        repo = _FakeFederationRepo()
        handler = SpaceRoutedHandler(
            federation_service=fed,  # type: ignore[arg-type]
            federation_repo=repo,  # type: ignore[arg-type]
            event_dispatcher=_dispatcher,
            target_eph_lookup=_lookup,
        )
        nodes[node_id] = _Node(
            instance_id=node_id,
            fed=fed,
            repo=repo,
            handler=handler,
            dispatched=dispatched,
            target_eph_store=target_eph_store,
        )
    # Wire peers.
    for node_id, node in nodes.items():
        for other_id, other in nodes.items():
            if other_id == node_id:
                continue
            node.fed.peers[other_id] = other.handler
            node.repo._instances[other_id] = _FakeInstance(id=other_id)
            node.fed.identity_pks[other_id] = other.fed.identity.public_key
    return nodes


def _build_identity_chain(n: int) -> list[_Node]:
    """Like :func:`_build_chain` but every node's instance id is
    *derived* from a freshly minted Ed25519 identity — the shape the
    ``SPACE_ROUTE_STALE`` relay check ``derive_instance_id(pk) ==
    path[-1]`` needs. Returned in path order (origin first)."""
    identities = [generate_identity_keypair() for _ in range(n)]
    ids = [derive_instance_id(kp.public_key) for kp in identities]
    nodes = _build_chain(ids, identities=dict(zip(ids, identities, strict=True)))
    return [nodes[i] for i in ids]


def _mint_target_eph(node: _Node) -> str:
    """Mint a fresh ephemeral keypair for ``node`` (as if its
    :class:`RouteDiscoveryService` had answered a FIND_ROUTE) and
    seed the priv into its target_eph_store. Returns the pub b64."""
    priv, pub = routed_crypto.generate_ephemeral_keypair()
    node.target_eph_store[pub] = priv
    return pub


# ── Tests ─────────────────────────────────────────────────────────────


#: An invite token long enough that it can't turn up by chance inside the
#: sealed blob's random base64 ciphertext. A 3-letter token ("tkn") did,
#: now and then, which made the no-plaintext-leak check flaky.
_PROBE_TOKEN = "invite-token-probe-not-in-ciphertext"


async def test_send_relay_unwrap_dispatches_with_origin_attribution():
    """A SPACE_ROUTED envelope shipped from a along [a, b, c] is
    relayed by b (without seeing plaintext) and unwrapped at c — c's
    dispatcher sees the inner event with ``from_instance == 'a'``
    (the origin), ``routed_path == [a, b, c]``, and
    ``routed_route_id`` set so the reply leg can correlate.
    """
    nodes = _build_chain(["a", "b", "c"])
    target_eph_pk = _mint_target_eph(nodes["c"])
    inner_payload = {"redeem_nonce": "n1", "invite_token": _PROBE_TOKEN}
    route_id = await nodes["a"].handler.send_routed(
        path=["a", "b", "c"],
        target_eph_pk_b64=target_eph_pk,
        inner_event_type=FederationEventType.SPACE_INVITE_TOKEN_REDEEM,
        inner_payload=inner_payload,
    )
    assert route_id
    # Yield to the asyncio loop so the chained deliveries fire.
    for _ in range(8):
        await asyncio.sleep(0)
    # a shipped to b
    a_to_b = [s for s in nodes["a"].fed.sent if s["to"] == "b"]
    assert len(a_to_b) == 1
    # The relay never sees plaintext: the on-wire ``sealed`` blob
    # bears no resemblance to the original payload.
    a_payload = a_to_b[0]["payload"]
    assert "sealed" in a_payload
    assert "inner_payload" not in a_payload  # no plaintext leak
    sealed_json = json.dumps(a_payload["sealed"], sort_keys=True)
    assert "redeem_nonce" not in sealed_json
    assert _PROBE_TOKEN not in sealed_json
    # b shipped to c (position bumped from 0 to 1), propagating the
    # sealed blob unchanged.
    fwds_from_b = [s for s in nodes["b"].fed.sent if s["to"] == "c"]
    assert len(fwds_from_b) == 1
    assert fwds_from_b[0]["payload"]["position"] == 1
    assert fwds_from_b[0]["payload"]["direction"] == "forward"
    assert fwds_from_b[0]["payload"]["sealed"] == a_payload["sealed"]
    # c dispatched the inner event with origin attribution.
    assert len(nodes["c"].dispatched) == 1
    inner = nodes["c"].dispatched[0]
    assert inner.event_type is FederationEventType.SPACE_INVITE_TOKEN_REDEEM
    assert inner.from_instance == "a"
    assert inner.to_instance == "c"
    assert inner.payload == inner_payload
    assert inner.routed_path == ["a", "b", "c"]
    assert inner.routed_route_id == route_id


async def test_reply_leg_seals_back_to_origin():
    """After the forward leg lands at the target, the target ships a
    reply via :meth:`send_routed_reply` — the origin unseals it and
    dispatches the inner ACK event. The relay still only sees
    ciphertext."""
    nodes = _build_chain(["a", "b", "c"])
    target_eph_pk = _mint_target_eph(nodes["c"])
    await nodes["a"].handler.send_routed(
        path=["a", "b", "c"],
        target_eph_pk_b64=target_eph_pk,
        inner_event_type=FederationEventType.SPACE_INVITE_TOKEN_REDEEM,
        inner_payload={"redeem_nonce": "n1", "invite_token": _PROBE_TOKEN},
    )
    for _ in range(8):
        await asyncio.sleep(0)
    forward = nodes["c"].dispatched[0]
    route_id = forward.routed_route_id
    assert route_id is not None
    # Target ships the ACK back via send_routed_reply.
    ack_payload = {"redeem_nonce": "n1", "space_id": "sp-1", "role": "member"}
    await nodes["c"].handler.send_routed_reply(
        origin="a",
        route_id=route_id,
        inner_event_type=FederationEventType.SPACE_INVITE_TOKEN_REDEEM_ACK,
        inner_payload=ack_payload,
    )
    for _ in range(8):
        await asyncio.sleep(0)
    # c shipped a SPACE_ROUTED to b with direction=reply.
    c_to_b = [
        s
        for s in nodes["c"].fed.sent
        if s["to"] == "b" and s["event_type"] is FederationEventType.SPACE_ROUTED
    ]
    assert len(c_to_b) == 1
    assert c_to_b[0]["payload"]["direction"] == "reply"
    assert c_to_b[0]["payload"]["path"] == ["c", "b", "a"]
    # Sealed blob doesn't leak the ack plaintext.
    sealed_json = json.dumps(c_to_b[0]["payload"]["sealed"], sort_keys=True)
    assert "sp-1" not in sealed_json
    assert "member" not in sealed_json
    # a dispatched the unsealed ACK.
    ack_events = [
        e
        for e in nodes["a"].dispatched
        if e.event_type is FederationEventType.SPACE_INVITE_TOKEN_REDEEM_ACK
    ]
    assert len(ack_events) == 1
    assert ack_events[0].payload == ack_payload
    assert ack_events[0].from_instance == "c"
    assert ack_events[0].routed_path == ["c", "b", "a"]


async def test_a_relay_reusing_a_route_id_cannot_redirect_the_targets_reply():
    """Reply-state hijack: relay b saw a's route id X on the way to c, then
    sends its own origin-authenticated SPACE_ROUTED to c under X (once X has
    left c's in-memory loop guard — a flood of unique route ids evicts it).
    c's reply to a's request must still be sealed to a's key and walk back
    to a, not to b: reply state is per (origin, route_id) and written only
    once a leg passed every gate."""
    nodes = _build_chain(["a", "b", "c"])
    await nodes["a"].handler.send_routed(
        path=["a", "b", "c"],
        target_eph_pk_b64=_mint_target_eph(nodes["c"]),
        inner_event_type=FederationEventType.SPACE_INVITE_TOKEN_REDEEM,
        inner_payload={"redeem_nonce": "n1", "invite_token": _PROBE_TOKEN},
    )
    await _settle()
    route_id = nodes["c"].dispatched[0].routed_route_id
    assert route_id is not None
    # A flood of unique route ids evicts X from c's capped loop guard.
    nodes["c"].handler._seen_routes.pop(route_id)
    with patch(
        "socialhome.federation.routed_envelope.secrets.token_hex",
        return_value=route_id,
    ):
        await nodes["b"].handler.send_routed(
            path=["b", "c"],
            target_eph_pk_b64=_mint_target_eph(nodes["c"]),
            inner_event_type=FederationEventType.SPACE_INVITE_TOKEN_REDEEM,
            inner_payload={"redeem_nonce": "n2", "invite_token": _PROBE_TOKEN},
        )
    await _settle()
    assert [e.from_instance for e in nodes["c"].dispatched] == ["a", "b"]
    nodes["c"].fed.sent.clear()
    ack_payload = {"redeem_nonce": "n1", "space_id": "sp-1", "role": "member"}
    await nodes["c"].handler.send_routed_reply(
        origin="a",
        route_id=route_id,
        inner_event_type=FederationEventType.SPACE_INVITE_TOKEN_REDEEM_ACK,
        inner_payload=ack_payload,
    )
    await _settle()
    replies = _routed_sends(nodes["c"])
    assert [r["payload"]["path"] for r in replies] == [["c", "b", "a"]]
    acks = [
        e
        for e in nodes["a"].dispatched
        if e.event_type is FederationEventType.SPACE_INVITE_TOKEN_REDEEM_ACK
    ]
    assert [e.payload for e in acks] == [ack_payload]


async def test_reply_state_is_kept_only_for_a_leg_that_passed_its_gates():
    """A forward leg the post-decrypt gates refuse leaves no reply state
    (it was written before the gates — a refused leg could still overwrite
    another's)."""
    nodes = _build_chain(["a", "b", "c"])

    async def _refuse(ctx):
        ctx.early_response = {"status": "ok", "dropped": "refused"}

    nodes["c"].fed.gate_steps = [_refuse]
    await nodes["a"].handler.send_routed(
        path=["a", "b", "c"],
        target_eph_pk_b64=_mint_target_eph(nodes["c"]),
        inner_event_type=FederationEventType.SPACE_INVITE_TOKEN_REDEEM,
        inner_payload={"redeem_nonce": "n1", "invite_token": _PROBE_TOKEN},
    )
    await _settle()
    assert nodes["c"].dispatched == []
    assert nodes["c"].handler._reply_eph_state == {}


async def test_send_routed_reply_without_state_raises():
    """A reply for an unknown route_id (never received a forward leg
    or state expired) raises :class:`LookupError`."""
    nodes = _build_chain(["a"])
    with pytest.raises(LookupError):
        await nodes["a"].handler.send_routed_reply(
            origin="x",
            route_id="never-seen",
            inner_event_type=FederationEventType.SPACE_INVITE_TOKEN_REDEEM_ACK,
            inner_payload={},
        )


async def test_loop_detection_drops_duplicate_route_id():
    """A relay that has already seen ``route_id`` drops the inbound."""
    nodes = _build_chain(["a", "b"])
    handler_b = nodes["b"].handler
    handler_b._seen_routes["rid-dupe"] = float("inf")
    nodes["b"].fed.sent.clear()
    ev = FederationEvent(
        msg_id="m-dupe",
        event_type=FederationEventType.SPACE_ROUTED,
        from_instance="a",
        to_instance="b",
        timestamp="2026-05-22T00:00:00Z",
        payload={
            "route_id": "rid-dupe",
            "path": ["a", "b", "x"],
            "position": 0,
            "direction": "forward",
            "inner_event_type": "space_invite_token_redeem",
            "sealed": {"kem_suite": "x25519", "ciphertext": "x"},
        },
    )
    await handler_b._on_routed(ev)
    assert nodes["b"].fed.sent == []
    assert nodes["b"].dispatched == []


async def test_cycle_detection_drops_self_in_forward_path():
    """An envelope whose forward portion of ``path`` (after
    ``position+1``) contains self → drop. Discovery should never
    produce this, but defensively the relay catches it."""
    nodes = _build_chain(["a", "b", "c"])
    handler_b = nodes["b"].handler
    nodes["b"].fed.sent.clear()
    ev = FederationEvent(
        msg_id="m-cycle",
        event_type=FederationEventType.SPACE_ROUTED,
        from_instance="a",
        to_instance="b",
        timestamp="2026-05-22T00:00:00Z",
        payload={
            "route_id": "rid-cycle",
            "path": ["a", "b", "c", "b"],  # b reappears after position+1
            "position": 0,
            "direction": "forward",
            "inner_event_type": "space_invite_token_redeem",
            "sealed": {"kem_suite": "x25519", "ciphertext": "x"},
        },
    )
    await handler_b._on_routed(ev)
    assert nodes["b"].fed.sent == []


async def test_wrong_next_hop_is_dropped():
    """An envelope where ``path[position+1] != self`` is dropped —
    we're not actually the next hop, so forwarding would be incorrect.
    """
    nodes = _build_chain(["a", "b", "c"])
    handler_b = nodes["b"].handler
    nodes["b"].fed.sent.clear()
    ev = FederationEvent(
        msg_id="m-wrong",
        event_type=FederationEventType.SPACE_ROUTED,
        from_instance="a",
        to_instance="b",
        timestamp="2026-05-22T00:00:00Z",
        payload={
            # path[position+1] should be 'b' to reach us; we put 'x'.
            "route_id": "rid-wrong",
            "path": ["a", "x", "c"],
            "position": 0,
            "direction": "forward",
            "inner_event_type": "space_invite_token_redeem",
            "sealed": {"kem_suite": "x25519", "ciphertext": "x"},
        },
    )
    await handler_b._on_routed(ev)
    assert nodes["b"].fed.sent == []
    assert nodes["b"].dispatched == []


async def test_overlong_path_is_dropped():
    """A SPACE_ROUTED ``path`` longer than the hard cap is dropped before
    forwarding — a relay trusts the path it's handed, so an over-long chain
    (beyond what discovery can produce) must not be re-fanned."""
    nodes = _build_chain(["a", "b", "c"])
    handler_b = nodes["b"].handler
    nodes["b"].fed.sent.clear()
    nodes["b"].dispatched.clear()
    # 9 distinct nodes > _MAX_ROUTED_PATH_LEN (8); we're at position 0.
    long_path = ["a", "b"] + [f"n{i}" for i in range(7)]
    ev = FederationEvent(
        msg_id="m-long",
        event_type=FederationEventType.SPACE_ROUTED,
        from_instance="a",
        to_instance="b",
        timestamp="2026-05-22T00:00:00Z",
        payload={
            "route_id": "rid-long",
            "path": long_path,
            "position": 0,
            "direction": "forward",
            "inner_event_type": "space_invite_token_redeem",
            "sealed": {"kem_suite": "x25519", "ciphertext": "x"},
        },
    )
    await handler_b._on_routed(ev)
    assert nodes["b"].fed.sent == []
    assert nodes["b"].dispatched == []


async def test_path_position_sender_mismatch_is_dropped():
    """The previous hop named at ``path[position]`` must be the authenticated
    sender; a mismatch (mis-route / off-path replay) is dropped, not forwarded.
    """
    nodes = _build_chain(["a", "b", "c"])
    handler_b = nodes["b"].handler
    nodes["b"].fed.sent.clear()
    nodes["b"].dispatched.clear()
    ev = FederationEvent(
        msg_id="m-mismatch",
        event_type=FederationEventType.SPACE_ROUTED,
        from_instance="z",  # NOT path[position]=='a'
        to_instance="b",
        timestamp="2026-05-22T00:00:00Z",
        payload={
            "route_id": "rid-mismatch",
            "path": ["a", "b", "c"],
            "position": 0,
            "direction": "forward",
            "inner_event_type": "space_invite_token_redeem",
            "sealed": {"kem_suite": "x25519", "ciphertext": "x"},
        },
    )
    await handler_b._on_routed(ev)
    assert nodes["b"].fed.sent == []
    assert nodes["b"].dispatched == []


async def test_send_routed_rejects_short_path():
    """`send_routed` raises on a one-element path — not a route."""
    nodes = _build_chain(["a"])
    pub = _mint_target_eph(nodes["a"])
    with pytest.raises(ValueError, match="at least origin and target"):
        await nodes["a"].handler.send_routed(
            path=["a"],
            target_eph_pk_b64=pub,
            inner_event_type=FederationEventType.SPACE_INVITE_TOKEN_REDEEM,
            inner_payload={},
        )


async def test_send_routed_rejects_path_with_wrong_origin():
    """`send_routed` raises when ``path[0]`` is not our own instance."""
    nodes = _build_chain(["a", "b"])
    pub = _mint_target_eph(nodes["b"])
    with pytest.raises(ValueError, match="path\\[0\\]"):
        await nodes["a"].handler.send_routed(
            path=["x", "b"],
            target_eph_pk_b64=pub,
            inner_event_type=FederationEventType.SPACE_INVITE_TOKEN_REDEEM,
            inner_payload={},
        )


async def test_missing_route_id_is_dropped():
    """Envelope lacking ``route_id`` is dropped silently."""
    nodes = _build_chain(["b"])
    handler_b = nodes["b"].handler
    ev = FederationEvent(
        msg_id="m-no-rid",
        event_type=FederationEventType.SPACE_ROUTED,
        from_instance="a",
        to_instance="b",
        timestamp="2026-05-22T00:00:00Z",
        payload={
            "path": ["a", "b"],
            "position": 0,
            "direction": "forward",
            "inner_event_type": "space_invite_token_redeem",
            "sealed": {"ciphertext": "x"},
        },
    )
    await handler_b._on_routed(ev)
    assert nodes["b"].dispatched == []


async def test_missing_path_is_dropped():
    """Envelope lacking ``path`` is dropped silently."""
    nodes = _build_chain(["b"])
    handler_b = nodes["b"].handler
    ev = FederationEvent(
        msg_id="m-no-path",
        event_type=FederationEventType.SPACE_ROUTED,
        from_instance="a",
        to_instance="b",
        timestamp="2026-05-22T00:00:00Z",
        payload={
            "route_id": "r1",
            "position": 0,
            "direction": "forward",
            "inner_event_type": "space_invite_token_redeem",
            "sealed": {"ciphertext": "x"},
        },
    )
    await handler_b._on_routed(ev)
    assert nodes["b"].dispatched == []


async def test_non_dict_sealed_is_dropped():
    """Envelope with a non-dict ``sealed`` blob is dropped."""
    nodes = _build_chain(["a", "b"])
    handler_b = nodes["b"].handler
    ev = FederationEvent(
        msg_id="m-bad-sealed",
        event_type=FederationEventType.SPACE_ROUTED,
        from_instance="a",
        to_instance="b",
        timestamp="2026-05-22T00:00:00Z",
        payload={
            "route_id": "r1",
            "path": ["a", "b"],
            "position": 0,
            "direction": "forward",
            "inner_event_type": "space_invite_token_redeem",
            "sealed": "not a dict",
        },
    )
    await handler_b._on_routed(ev)
    assert nodes["b"].dispatched == []


async def test_unknown_inner_event_type_is_dropped():
    """An envelope wrapping an unknown event_type is dropped — we
    can't synthesise a :class:`FederationEvent` for a value not in
    the enum.
    """
    nodes = _build_chain(["a", "b"])
    handler_b = nodes["b"].handler
    ev = FederationEvent(
        msg_id="m-unknown",
        event_type=FederationEventType.SPACE_ROUTED,
        from_instance="a",
        to_instance="b",
        timestamp="2026-05-22T00:00:00Z",
        payload={
            "route_id": "r1",
            "path": ["a", "b"],
            "position": 0,
            "direction": "forward",
            "inner_event_type": "future_event_we_dont_know",
            "sealed": {"ciphertext": "x"},
        },
    )
    await handler_b._on_routed(ev)
    assert nodes["b"].dispatched == []


async def test_unknown_direction_is_dropped():
    """An envelope with ``direction`` outside the {forward, reply}
    set is dropped — a future direction must arrive in a build that
    understands it, never on a build that would just guess."""
    nodes = _build_chain(["a", "b"])
    handler_b = nodes["b"].handler
    ev = FederationEvent(
        msg_id="m-bad-dir",
        event_type=FederationEventType.SPACE_ROUTED,
        from_instance="a",
        to_instance="b",
        timestamp="2026-05-22T00:00:00Z",
        payload={
            "route_id": "r-bad-dir",
            "path": ["a", "b"],
            "position": 0,
            "direction": "sideways",
            "inner_event_type": "space_invite_token_redeem",
            "sealed": {"ciphertext": "x"},
        },
    )
    await handler_b._on_routed(ev)
    assert nodes["b"].dispatched == []


async def test_missing_target_eph_priv_at_unwrap_drops():
    """When the inbound forward leg lands on the target but no cached
    target ephemeral priv matches ``sealed.target_eph_pk`` (expired /
    unknown), the unwrap step drops + logs rather than crashing."""
    nodes = _build_chain(["a", "b"])
    # NOTE: we deliberately do NOT seed nodes["b"].target_eph_store
    # — the lookup returns None and the unwrap should drop.
    bogus_pub = _mint_target_eph(nodes["a"])  # b's store stays empty
    # Use the real seal machinery so JSON parse + unseal logic flows
    # through, but with the wrong target so the lookup fails first.
    inner_payload_json = '{"x":1}'
    o_priv, o_pub = routed_crypto.generate_ephemeral_keypair()
    sealed = routed_crypto.seal_inner_payload(
        inner_payload_json=inner_payload_json,
        origin_eph_priv_b64=o_priv,
        origin_eph_pub_b64=o_pub,
        target_eph_pub_b64=bogus_pub,
        route_id="r-missing",
        inner_event_type="space_invite_token_redeem",
    )
    ev = FederationEvent(
        msg_id="m-miss",
        event_type=FederationEventType.SPACE_ROUTED,
        from_instance="a",
        to_instance="b",
        timestamp="2026-05-22T00:00:00Z",
        payload={
            "route_id": "r-missing",
            "path": ["a", "b"],
            "position": 0,
            "direction": "forward",
            "inner_event_type": "space_invite_token_redeem",
            "sealed": sealed,
        },
    )
    await nodes["b"].handler._on_routed(ev)
    assert nodes["b"].dispatched == []


async def test_attach_to_registers_handler():
    """`attach_to` registers the SPACE_ROUTED and SPACE_ROUTE_STALE handlers."""

    class _FakeRegistry:
        def __init__(self) -> None:
            self.bindings: dict[FederationEventType, list] = {}

        def register(self, et, handler):
            self.bindings.setdefault(et, []).append(handler)

    class _FakeFedSvc:
        def __init__(self) -> None:
            self._event_registry = _FakeRegistry()

        @property
        def own_instance_id(self) -> str:
            return "me"

    fed_svc = _FakeFedSvc()
    repo = _FakeFederationRepo()

    async def _noop(ev: FederationEvent) -> None:
        pass

    handler = SpaceRoutedHandler(
        federation_service=fed_svc,  # type: ignore[arg-type]
        federation_repo=repo,  # type: ignore[arg-type]
        event_dispatcher=_noop,
        target_eph_lookup=lambda _p: None,
    )
    handler.attach_to(fed_svc)  # type: ignore[arg-type]
    assert FederationEventType.SPACE_ROUTED in fed_svc._event_registry.bindings
    assert FederationEventType.SPACE_ROUTE_STALE in fed_svc._event_registry.bindings
    assert fed_svc._event_registry.bindings[FederationEventType.SPACE_ROUTE_STALE] == [
        handler._on_route_stale
    ]


async def test_two_hop_direct_unwrap_at_target():
    """The minimal mesh case: a → b with path=[a, b], position=0.
    b is the target (next_index == len(path)-1), so b unwraps
    immediately rather than forwarding."""
    nodes = _build_chain(["a", "b"])
    target_eph_pk = _mint_target_eph(nodes["b"])
    inner_payload = {"x": 1}
    await nodes["a"].handler.send_routed(
        path=["a", "b"],
        target_eph_pk_b64=target_eph_pk,
        inner_event_type=FederationEventType.SPACE_INVITE_TOKEN_REDEEM_ACK,
        inner_payload=inner_payload,
    )
    for _ in range(4):
        await asyncio.sleep(0)
    assert len(nodes["b"].dispatched) == 1
    inner = nodes["b"].dispatched[0]
    assert inner.event_type is (FederationEventType.SPACE_INVITE_TOKEN_REDEEM_ACK)
    assert inner.from_instance == "a"
    assert inner.routed_path == ["a", "b"]
    assert inner.payload == inner_payload
    # b did not forward; it only dispatched.
    assert all(
        s["event_type"] is not FederationEventType.SPACE_ROUTED
        for s in nodes["b"].fed.sent
    )


@pytest.mark.parametrize("queue_first_leg", [True, False])
async def test_the_first_leg_is_queued_only_when_asked(queue_first_leg):
    """``queue_first_leg=False`` (``send_with_mesh_fallback``) reaches the
    first hop's ``send_event`` as ``queue=False``: a hop that is down keeps
    no copy. Every other sender keeps today's queued first leg."""
    nodes = _build_chain(["a", "b"])
    await nodes["a"].handler.send_routed(
        path=["a", "b"],
        target_eph_pk_b64=_mint_target_eph(nodes["b"]),
        inner_event_type=FederationEventType.SPACE_INVITE_TOKEN_REDEEM_ACK,
        inner_payload={"x": 1},
        queue_first_leg=queue_first_leg,
    )
    assert [s["queue"] for s in nodes["a"].fed.sent] == [queue_first_leg]


async def test_a_first_leg_dropped_unqueued_keeps_no_pending_record(monkeypatch):
    """A first leg the hop did not take and that was not queued never left:
    no nack can come for it, so it keeps no pending record (nor the origin
    ephemeral) for the 270 s window — the caller's re-route goes out under a
    new route_id."""
    nodes = _build_chain(["a", "b"])
    handler = nodes["a"].handler

    async def _dropped(**kwargs):
        return SimpleNamespace(
            ok=False, instance_id=kwargs["to_instance_id"], error="dropped"
        )

    monkeypatch.setattr(nodes["a"].fed, "send_event", _dropped)
    leg: list = []
    route_id = await handler.send_routed(
        path=["a", "b"],
        target_eph_pk_b64=_mint_target_eph(nodes["b"]),
        inner_event_type=FederationEventType.SPACE_INVITE_TOKEN_REDEEM_ACK,
        inner_payload={"x": 1},
        first_leg=leg,
        queue_first_leg=False,
    )
    assert leg and leg[0].ok is False
    assert route_id not in handler._pending_routed
    assert route_id not in handler._origin_eph_state


# ── Additional edge-case coverage ─────────────────────────────────────


def _make_envelope(
    *,
    route_id: str = "0123abcd" * 4,
    path: list[str] | None = None,
    position: Any = 0,
    direction: str = "forward",
    inner_event_type: str = "space_invite_token_redeem",
    sealed: Any = None,
    from_instance: str = "a",
    to_instance: str = "b",
) -> FederationEvent:
    payload: dict[str, Any] = {
        "route_id": route_id,
        "path": list(path) if path is not None else ["a", "b"],
        "position": position,
        "direction": direction,
        "inner_event_type": inner_event_type,
        "sealed": sealed
        if sealed is not None
        else {"kem_suite": "x25519", "ciphertext": "x"},
    }
    return FederationEvent(
        msg_id="m-ec",
        event_type=FederationEventType.SPACE_ROUTED,
        from_instance=from_instance,
        to_instance=to_instance,
        timestamp="2026-05-22T00:00:00Z",
        payload=payload,
    )


async def test_send_routed_reply_raises_on_degenerate_reply_path():
    """A cached reply-state with a single-element path can never ship
    (no next hop) — :meth:`send_routed_reply` raises LookupError."""
    nodes = _build_chain(["a"])
    handler = nodes["a"].handler
    # Seed a degenerate reply-state with reply_path of length 1.
    priv, pub = routed_crypto.generate_ephemeral_keypair()
    _opriv, opub = routed_crypto.generate_ephemeral_keypair()
    handler._reply_eph_state[("x", "rid-degen")] = (
        priv,
        pub,
        opub,
        ["a"],
        float("inf"),
        None,
    )
    with pytest.raises(LookupError, match="reply_path too short"):
        await handler.send_routed_reply(
            origin="x",
            route_id="rid-degen",
            inner_event_type=FederationEventType.SPACE_INVITE_TOKEN_REDEEM_ACK,
            inner_payload={},
        )


async def test_missing_position_is_dropped():
    """Envelope lacking ``position`` entirely is dropped."""
    nodes = _build_chain(["a", "b"])
    handler_b = nodes["b"].handler
    ev = FederationEvent(
        msg_id="m-no-pos",
        event_type=FederationEventType.SPACE_ROUTED,
        from_instance="a",
        to_instance="b",
        timestamp="2026-05-22T00:00:00Z",
        payload={
            "route_id": "r1",
            "path": ["a", "b"],
            "direction": "forward",
            "inner_event_type": "space_invite_token_redeem",
            "sealed": {"ciphertext": "x"},
        },
    )
    await handler_b._on_routed(ev)
    assert nodes["b"].dispatched == []
    assert nodes["b"].fed.sent == []


async def test_non_int_position_is_dropped():
    """Envelope whose ``position`` is a non-numeric string is dropped."""
    nodes = _build_chain(["a", "b"])
    handler_b = nodes["b"].handler
    ev = _make_envelope(position="not-an-int", path=["a", "b"])
    await handler_b._on_routed(ev)
    assert nodes["b"].dispatched == []
    assert nodes["b"].fed.sent == []


async def test_position_out_of_range_is_dropped():
    """``position`` beyond the end of the path → drop."""
    nodes = _build_chain(["a", "b"])
    handler_b = nodes["b"].handler
    ev = _make_envelope(position=99, path=["a", "b"])
    await handler_b._on_routed(ev)
    assert nodes["b"].dispatched == []
    assert nodes["b"].fed.sent == []


async def test_negative_position_is_dropped():
    """Negative ``position`` → drop."""
    nodes = _build_chain(["a", "b"])
    handler_b = nodes["b"].handler
    ev = _make_envelope(position=-1, path=["a", "b"])
    await handler_b._on_routed(ev)
    assert nodes["b"].dispatched == []


async def test_from_instance_disagreeing_with_path_position_is_dropped(
    caplog,
):
    """The path[position] vs from_instance mismatch is an anti-spoof drop:
    the previous hop named in the path must be the authenticated sender, or
    the envelope is mis-routed / replayed off-path and must not be forwarded.
    """
    nodes = _build_chain(["a", "b", "c"])
    handler_b = nodes["b"].handler
    nodes["b"].fed.sent.clear()
    nodes["b"].dispatched.clear()
    # path[0] = "z" but from_instance = "a" → mismatch → drop.
    ev = FederationEvent(
        msg_id="m-mismatch",
        event_type=FederationEventType.SPACE_ROUTED,
        from_instance="a",
        to_instance="b",
        timestamp="2026-05-22T00:00:00Z",
        payload={
            "route_id": "rid-mismatch",
            "path": ["z", "b", "c"],
            "position": 0,
            "direction": "forward",
            "inner_event_type": "space_invite_token_redeem",
            "sealed": {"kem_suite": "x25519", "ciphertext": "x"},
        },
    )
    with caplog.at_level(
        logging.WARNING, logger="socialhome.federation.routed_envelope"
    ):
        await handler_b._on_routed(ev)
    # Dropped: not forwarded, not dispatched, and the mismatch warned.
    assert nodes["b"].fed.sent == []
    assert nodes["b"].dispatched == []
    assert any(
        "from_instance=" in rec.message and "dropping" in rec.message
        for rec in caplog.records
    )


async def test_forward_send_event_failure_is_logged(caplog):
    """When the federation send_event raises on the forward hop, the
    handler swallows it with a warning rather than propagating."""
    nodes = _build_chain(["a", "b", "c"])
    handler_b = nodes["b"].handler

    async def _boom(**kwargs):
        raise RuntimeError("transport down")

    nodes["b"].fed.send_event = _boom  # type: ignore[method-assign]
    ev = _make_envelope(
        route_id="7269642d6677642d6661696c",
        path=["a", "b", "c", "d"],  # we are b at idx 1; forward to c.
        position=0,
    )
    with caplog.at_level(
        logging.WARNING, logger="socialhome.federation.routed_envelope"
    ):
        await handler_b._on_routed(ev)
        await _settle()
    assert any("forward to c failed" in r.message for r in caplog.records)


async def test_forward_unwrap_missing_target_eph_pk_drops(caplog):
    """Forward-leg unwrap where the sealed blob has no ``target_eph_pk``
    is dropped with a warning — we can't even look up the priv."""
    nodes = _build_chain(["a", "b"])
    handler_b = nodes["b"].handler
    ev = _make_envelope(
        route_id="rid-no-target-pub",
        path=["a", "b"],
        position=0,
        sealed={"kem_suite": "x25519", "ciphertext": "x"},  # no target_eph_pk
    )
    with caplog.at_level(
        logging.WARNING, logger="socialhome.federation.routed_envelope"
    ):
        await handler_b._on_routed(ev)
    assert nodes["b"].dispatched == []
    assert any("missing target_eph_pk" in r.message for r in caplog.records)


async def test_forward_unwrap_garbage_ciphertext_drops(caplog):
    """Forward-leg unwrap where AES-GCM decrypt fails on garbage
    ciphertext is dropped with a warning."""
    nodes = _build_chain(["a", "b"])
    pub = _mint_target_eph(nodes["b"])
    # Build a sealed blob that satisfies the wire shape but has a
    # tampered ciphertext that won't AES-decrypt.
    sealed = {
        "kem_suite": "x25519",
        "origin_eph_pk": pub,  # any valid b64-style pub works for KEM derive
        "target_eph_pk": pub,
        "nonce": "AAAAAAAAAAAAAAAA",
        "ciphertext": "AAAAAAAAAAAAAAAAAAAAAA",
    }
    ev = _make_envelope(
        route_id="rid-bad-ct",
        path=["a", "b"],
        position=0,
        sealed=sealed,
    )
    with caplog.at_level(
        logging.WARNING, logger="socialhome.federation.routed_envelope"
    ):
        await nodes["b"].handler._on_routed(ev)
    assert nodes["b"].dispatched == []
    assert any("forward unseal failed" in r.message for r in caplog.records)


async def test_forward_unwrap_non_json_drops(caplog):
    """Forward-leg unseal that returns non-JSON triggers the JSON-parse
    error branch."""
    nodes = _build_chain(["a", "b"])
    pub = _mint_target_eph(nodes["b"])
    sealed = {
        "kem_suite": "x25519",
        "origin_eph_pk": pub,
        "target_eph_pk": pub,
        "nonce": "AAAAAAAAAAAAAAAA",
        "ciphertext": "AAAAAAAAAAAAAAAAAAAAAA",
    }
    ev = _make_envelope(
        route_id="rid-non-json",
        path=["a", "b"],
        position=0,
        sealed=sealed,
    )
    with (
        patch.object(
            routed_crypto, "unseal_inner_body", return_value=("json", b"not json")
        ),
        caplog.at_level(
            logging.WARNING, logger="socialhome.federation.routed_envelope"
        ),
    ):
        await nodes["b"].handler._on_routed(ev)
    assert nodes["b"].dispatched == []
    assert any("JSON parse failed" in r.message for r in caplog.records)


async def test_forward_unwrap_non_dict_json_drops(caplog):
    """Forward-leg unseal that returns valid JSON but not a dict (e.g.
    a list) is dropped."""
    nodes = _build_chain(["a", "b"])
    pub = _mint_target_eph(nodes["b"])
    sealed = {
        "kem_suite": "x25519",
        "origin_eph_pk": pub,
        "target_eph_pk": pub,
        "nonce": "AAAAAAAAAAAAAAAA",
        "ciphertext": "AAAAAAAAAAAAAAAAAAAAAA",
    }
    ev = _make_envelope(
        route_id="rid-non-dict",
        path=["a", "b"],
        position=0,
        sealed=sealed,
    )
    with (
        patch.object(routed_crypto, "unseal_inner_body", return_value=("json", b"[]")),
        caplog.at_level(
            logging.WARNING, logger="socialhome.federation.routed_envelope"
        ),
    ):
        await nodes["b"].handler._on_routed(ev)
    assert nodes["b"].dispatched == []
    assert any("decoded inner_payload is not a" in r.message for r in caplog.records)


async def test_reply_unwrap_without_origin_state_drops(caplog):
    """Reply-leg unwrap with no cached origin_eph_state for the
    route_id → drop + warn (expired or unsolicited reply)."""
    nodes = _build_chain(["a", "b"])
    handler_a = nodes["a"].handler
    # a is the origin (path[0]=a, path[-1]=b would be a normal forward;
    # for a reply leg the path is reversed: [b, a]). We are 'a' at
    # next_index=1.
    sealed = {
        "kem_suite": "x25519",
        "origin_eph_pk": "doesnt-matter",
        "target_eph_pk": "also-doesnt-matter",
        "nonce": "AAAAAAAAAAAAAAAA",
        "ciphertext": "AAAAAAAAAAAAAAAAAAAAAA",
    }
    ev = FederationEvent(
        msg_id="m-no-origin-state",
        event_type=FederationEventType.SPACE_ROUTED,
        from_instance="b",
        to_instance="a",
        timestamp="2026-05-22T00:00:00Z",
        payload={
            "route_id": "rid-unsolicited",
            "path": ["b", "a"],
            "position": 0,
            "direction": "reply",
            "inner_event_type": "space_invite_token_redeem_ack",
            "sealed": sealed,
        },
    )
    with caplog.at_level(
        logging.WARNING, logger="socialhome.federation.routed_envelope"
    ):
        await handler_a._on_routed(ev)
    assert nodes["a"].dispatched == []
    assert any("no cached origin_eph_priv" in r.message for r in caplog.records)


async def test_reply_unwrap_garbage_ciphertext_drops(caplog):
    """Reply-leg unseal that fails AES-GCM tag check → drop + warn."""
    nodes = _build_chain(["a", "b"])
    handler_a = nodes["a"].handler
    # Seed origin_eph_state so the cache lookup hits, but with a priv
    # that won't decrypt the bogus ciphertext.
    priv, pub = routed_crypto.generate_ephemeral_keypair()
    handler_a._origin_eph_state["rid-reply-bad"] = (priv, pub, float("inf"))
    sealed = {
        "kem_suite": "x25519",
        "origin_eph_pk": pub,
        "target_eph_pk": pub,
        "nonce": "AAAAAAAAAAAAAAAA",
        "ciphertext": "AAAAAAAAAAAAAAAAAAAAAA",
    }
    ev = FederationEvent(
        msg_id="m-reply-bad",
        event_type=FederationEventType.SPACE_ROUTED,
        from_instance="b",
        to_instance="a",
        timestamp="2026-05-22T00:00:00Z",
        payload={
            "route_id": "rid-reply-bad",
            "path": ["b", "a"],
            "position": 0,
            "direction": "reply",
            "inner_event_type": "space_invite_token_redeem_ack",
            "sealed": sealed,
        },
    )
    with caplog.at_level(
        logging.WARNING, logger="socialhome.federation.routed_envelope"
    ):
        await handler_a._on_routed(ev)
    assert nodes["a"].dispatched == []
    assert any("reply unseal failed" in r.message for r in caplog.records)


async def test_reply_unwrap_non_json_drops(caplog):
    """Reply-leg unseal that returns non-JSON → JSON-parse drop."""
    nodes = _build_chain(["a", "b"])
    handler_a = nodes["a"].handler
    priv, pub = routed_crypto.generate_ephemeral_keypair()
    handler_a._origin_eph_state["rid-reply-nojson"] = (priv, pub, float("inf"))
    sealed = {
        "kem_suite": "x25519",
        "origin_eph_pk": pub,
        "target_eph_pk": pub,
        "nonce": "AAAAAAAAAAAAAAAA",
        "ciphertext": "AAAAAAAAAAAAAAAAAAAAAA",
    }
    ev = FederationEvent(
        msg_id="m-reply-nojson",
        event_type=FederationEventType.SPACE_ROUTED,
        from_instance="b",
        to_instance="a",
        timestamp="2026-05-22T00:00:00Z",
        payload={
            "route_id": "rid-reply-nojson",
            "path": ["b", "a"],
            "position": 0,
            "direction": "reply",
            "inner_event_type": "space_invite_token_redeem_ack",
            "sealed": sealed,
        },
    )
    with (
        patch.object(routed_crypto, "unseal_reply_payload", return_value="not json"),
        caplog.at_level(
            logging.WARNING, logger="socialhome.federation.routed_envelope"
        ),
    ):
        await handler_a._on_routed(ev)
    assert nodes["a"].dispatched == []
    assert any(
        "reply inner_payload JSON parse failed" in r.message for r in caplog.records
    )


async def test_reply_unwrap_non_dict_json_drops(caplog):
    """Reply-leg unseal that returns valid JSON but a list → drop."""
    nodes = _build_chain(["a", "b"])
    handler_a = nodes["a"].handler
    priv, pub = routed_crypto.generate_ephemeral_keypair()
    handler_a._origin_eph_state["rid-reply-list"] = (priv, pub, float("inf"))
    sealed = {
        "kem_suite": "x25519",
        "origin_eph_pk": pub,
        "target_eph_pk": pub,
        "nonce": "AAAAAAAAAAAAAAAA",
        "ciphertext": "AAAAAAAAAAAAAAAAAAAAAA",
    }
    ev = FederationEvent(
        msg_id="m-reply-list",
        event_type=FederationEventType.SPACE_ROUTED,
        from_instance="b",
        to_instance="a",
        timestamp="2026-05-22T00:00:00Z",
        payload={
            "route_id": "rid-reply-list",
            "path": ["b", "a"],
            "position": 0,
            "direction": "reply",
            "inner_event_type": "space_invite_token_redeem_ack",
            "sealed": sealed,
        },
    )
    with (
        patch.object(routed_crypto, "unseal_reply_payload", return_value="[]"),
        caplog.at_level(
            logging.WARNING, logger="socialhome.federation.routed_envelope"
        ),
    ):
        await handler_a._on_routed(ev)
    assert nodes["a"].dispatched == []
    assert any("reply inner_payload is not a dict" in r.message for r in caplog.records)


# ── SPACE_ROUTE_STALE (route-stale nack) ─────────────────────────────

_RS_LOGGER = "socialhome.federation.routed_envelope"


def _seal_for_dead_target(route_id: str, dead_pub: str) -> dict:
    """Seal a forward-leg blob under ``dead_pub`` — a target ephemeral
    whose private half no node holds (the post-restart shape)."""
    o_priv, o_pub = routed_crypto.generate_ephemeral_keypair()
    return routed_crypto.seal_inner_payload(
        inner_payload_json='{"x":1}',
        origin_eph_priv_b64=o_priv,
        origin_eph_pub_b64=o_pub,
        target_eph_pub_b64=dead_pub,
        route_id=route_id,
        inner_event_type="space_invite_token_redeem",
    )


def _routed_at_target(
    *, path: list[str], route_id: str, sealed: dict
) -> FederationEvent:
    """A forward-leg envelope as it lands on ``path[-1]`` from ``path[-2]``."""
    return FederationEvent(
        msg_id="m-at-target",
        event_type=FederationEventType.SPACE_ROUTED,
        from_instance=path[-2],
        to_instance=path[-1],
        timestamp="2026-05-22T00:00:00Z",
        payload={
            "route_id": route_id,
            "path": list(path),
            "position": len(path) - 2,
            "direction": "forward",
            "inner_event_type": "space_invite_token_redeem",
            "sealed": sealed,
        },
    )


def _signed_nack(
    *,
    target: _Node,
    path: list[str],
    route_id: str,
    stale_pub: str,
    position: int | None = None,
    signer_seed: bytes | None = None,
    target_identity_pk: str | None = None,
) -> dict[str, Any]:
    """A ``SPACE_ROUTE_STALE`` payload as the target emits it (``position``
    defaults to ``len(path)-1``). ``signer_seed`` / ``target_identity_pk``
    let a test forge the signature or carry a foreign identity pk."""
    return {
        "route_id": route_id,
        "path": list(path),
        "position": len(path) - 1 if position is None else position,
        "target_identity_pk": target_identity_pk
        if target_identity_pk is not None
        else target.fed.own_identity_pk.hex(),
        "stale_eph_pk": stale_pub,
        "sig": routed_crypto.sign_route_stale(
            seed=signer_seed
            if signer_seed is not None
            else target.fed.own_identity_seed,
            route_id=route_id,
            stale_eph_pk_b64=stale_pub,
        ),
        "sig_suite": routed_crypto.ROUTE_STALE_SIG_SUITE_ED25519,
    }


def _nack_event(
    payload: dict[str, Any], *, from_instance: str, to_instance: str
) -> FederationEvent:
    return FederationEvent(
        msg_id="m-nack",
        event_type=FederationEventType.SPACE_ROUTE_STALE,
        from_instance=from_instance,
        to_instance=to_instance,
        timestamp="2026-05-22T00:00:00Z",
        payload=payload,
    )


def _stale_sends(node: _Node) -> list[dict[str, Any]]:
    return [
        s
        for s in node.fed.sent
        if s["event_type"] is FederationEventType.SPACE_ROUTE_STALE
    ]


async def test_missing_target_eph_priv_nacks_previous_hop(caplog):
    """The target has no private half for ``sealed.target_eph_pk`` (it
    restarted) and the previous hop speaks v_28 → exactly one signed
    ``SPACE_ROUTE_STALE`` goes back to ``path[-2]``; nothing is
    dispatched; the drop is logged at INFO (a handled condition), not
    WARNING."""
    a, b, c = _build_identity_chain(3)
    path = [a.instance_id, b.instance_id, c.instance_id]
    # c's target_eph_store stays empty → lookup returns None.
    _dead_priv, dead_pub = routed_crypto.generate_ephemeral_keypair()
    route_id = "48407fbeacfb6b4d5f7ec93622df91e1"
    ev = _routed_at_target(
        path=path, route_id=route_id, sealed=_seal_for_dead_target(route_id, dead_pub)
    )
    # Isolate the emitter: don't let b relay the nack onward here.
    c.fed.peers.clear()
    with caplog.at_level(logging.DEBUG, logger=_RS_LOGGER):
        await c.handler._on_routed(ev)

    assert c.dispatched == []
    nacks = _stale_sends(c)
    assert len(nacks) == 1
    assert nacks[0]["to"] == b.instance_id
    payload = nacks[0]["payload"]
    assert set(payload) == {
        "route_id",
        "path",
        "position",
        "target_identity_pk",
        "stale_eph_pk",
        "sig",
        "sig_suite",
    }
    assert payload["route_id"] == route_id
    assert payload["path"] == path
    assert payload["position"] == len(path) - 1
    assert payload["stale_eph_pk"] == dead_pub
    assert payload["target_identity_pk"] == c.fed.own_identity_pk.hex()
    assert payload["sig_suite"] == routed_crypto.ROUTE_STALE_SIG_SUITE_ED25519
    assert routed_crypto.verify_route_stale(
        identity_pk=bytes.fromhex(payload["target_identity_pk"]),
        route_id=payload["route_id"],
        stale_eph_pk_b64=payload["stale_eph_pk"],
        sig_b64=payload["sig"],
        sig_suite=payload["sig_suite"],
    )
    # No content leaks into the nack — routing/validation fields only.
    assert "sealed" not in payload
    assert "inner_event_type" not in payload
    route_recs = [r for r in caplog.records if route_id[:8] in r.message]
    # ``nacked to`` is the needle the federation-demo harness greps on the
    # target (``admin-promote-kick``) — a rewording must fail here first.
    assert any(
        r.levelno == logging.INFO and "nacked to" in r.message for r in route_recs
    )
    assert not any(r.levelno >= logging.WARNING for r in route_recs)


async def test_missing_target_eph_priv_pre_v28_prev_hop_drops_without_nack(
    caplog,
):
    """Previous hop is pre-v_28 → today's behaviour exactly: WARNING
    drop, no ``SPACE_ROUTE_STALE`` sent."""
    a, b, c = _build_identity_chain(3)
    path = [a.instance_id, b.instance_id, c.instance_id]
    c.fed.peer_versions[b.instance_id] = (
        FederationCapability.MIN_FOR_ROUTE_STALE_NACK - 1
    )
    _dead_priv, dead_pub = routed_crypto.generate_ephemeral_keypair()
    route_id = "c96de0561974e9506d0c2848968e5e8b"
    ev = _routed_at_target(
        path=path, route_id=route_id, sealed=_seal_for_dead_target(route_id, dead_pub)
    )
    with caplog.at_level(logging.DEBUG, logger=_RS_LOGGER):
        await c.handler._on_routed(ev)
    assert c.dispatched == []
    assert _stale_sends(c) == []
    assert any(
        r.levelno == logging.WARNING
        and "no cached target_eph_priv" in r.message
        and "dropping" in r.message
        for r in caplog.records
    )
    assert any(
        r.levelno == logging.DEBUG and "pre-v_28" in r.message for r in caplog.records
    )


async def test_missing_target_eph_priv_nack_send_failure_is_logged(caplog):
    """A failing ``send_event`` while emitting the nack is fail-soft:
    WARNING + return, never a raise into the dispatcher."""
    a, b, c = _build_identity_chain(3)
    path = [a.instance_id, b.instance_id, c.instance_id]
    _dead_priv, dead_pub = routed_crypto.generate_ephemeral_keypair()
    route_id = "1200396eef7047135771dd4aac273bd1"
    ev = _routed_at_target(
        path=path, route_id=route_id, sealed=_seal_for_dead_target(route_id, dead_pub)
    )

    async def _boom(**_kw: Any) -> None:
        raise RuntimeError("transport down")

    with (
        patch.object(c.fed, "send_event", _boom),
        caplog.at_level(logging.DEBUG, logger=_RS_LOGGER),
    ):
        await c.handler._on_routed(ev)
    assert c.dispatched == []
    assert any(
        r.levelno == logging.WARNING and "nack" in r.message and "failed" in r.message
        for r in caplog.records
    )


async def test_route_stale_end_to_end_reaches_origin_stub(caplog):
    """Target emits → relay forwards → origin stub. One nack per hop,
    positions 2 then 1, no fan-out, nothing raised."""
    a, b, c = _build_identity_chain(3)
    path = [a.instance_id, b.instance_id, c.instance_id]
    _dead_priv, dead_pub = routed_crypto.generate_ephemeral_keypair()
    route_id = "88c71ed87d2e7c51bbd20baac0f69fe7"
    ev = _routed_at_target(
        path=path, route_id=route_id, sealed=_seal_for_dead_target(route_id, dead_pub)
    )
    with caplog.at_level(logging.DEBUG, logger=_RS_LOGGER):
        await c.handler._on_routed(ev)
        for _ in range(8):
            await asyncio.sleep(0)
    c_nacks = _stale_sends(c)
    b_nacks = _stale_sends(b)
    assert [n["to"] for n in c_nacks] == [b.instance_id]
    assert [n["to"] for n in b_nacks] == [a.instance_id]
    assert c_nacks[0]["payload"]["position"] == 2
    assert b_nacks[0]["payload"]["position"] == 1
    assert _stale_sends(a) == []
    # The origin never sent this route_id (the envelope was crafted at the
    # target), so the origin branch drops it as "not ours" — at DEBUG.
    assert any(
        "no pending routed send" in r.message and route_id[:8] in r.message
        for r in caplog.records
    )
    assert not any(r.levelno >= logging.WARNING for r in caplog.records)


async def test_route_stale_relay_forwards_toward_origin():
    """Relay at index 1 of a 3-hop path receives a valid nack with
    ``position=2`` from ``path[2]`` → forwards to ``path[0]`` with
    ``position=1``, every other field verbatim."""
    a, b, c = _build_identity_chain(3)
    path = [a.instance_id, b.instance_id, c.instance_id]
    _dead_priv, dead_pub = routed_crypto.generate_ephemeral_keypair()
    nack = _signed_nack(
        target=c,
        path=path,
        route_id="5e22749ece9812a18fe4ebe3f78862ed",
        stale_pub=dead_pub,
    )
    b.fed.peers.clear()  # don't deliver onward; inspect b's send only
    await b.handler._on_route_stale(
        _nack_event(nack, from_instance=c.instance_id, to_instance=b.instance_id)
    )
    await _settle()
    fwd = _stale_sends(b)
    assert len(fwd) == 1
    assert fwd[0]["to"] == a.instance_id
    assert fwd[0]["payload"] == {**nack, "position": 1}
    assert b.dispatched == []


async def test_route_stale_relay_drops_overlong_path(caplog):
    a, b, c = _build_identity_chain(3)
    long_path = (
        [a.instance_id, b.instance_id]
        + [f"n{i}" for i in range(_MAX_ROUTED_PATH_LEN - 2)]
        + [c.instance_id]
    )
    assert len(long_path) > _MAX_ROUTED_PATH_LEN
    nack = _signed_nack(
        target=c,
        path=long_path,
        route_id="7edbe1d7c39c2a40ad4553796ff6f904",
        stale_pub="p",
    )
    # Make the position arithmetic otherwise valid for b at index 1.
    nack["position"] = 2
    with caplog.at_level(logging.DEBUG, logger=_RS_LOGGER):
        await b.handler._on_route_stale(
            _nack_event(nack, from_instance=long_path[2], to_instance=b.instance_id)
        )
    assert _stale_sends(b) == []
    assert any(
        r.levelno == logging.WARNING and "path too long" in r.message
        for r in caplog.records
    )


@pytest.mark.parametrize("bad_position", [0, 3, 99, -1, "two", None])
async def test_route_stale_relay_drops_out_of_range_position(bad_position):
    a, b, c = _build_identity_chain(3)
    path = [a.instance_id, b.instance_id, c.instance_id]
    nack = _signed_nack(
        target=c, path=path, route_id="3d5dd0c820aa36032748cb01791e2205", stale_pub="p"
    )
    nack["position"] = bad_position
    await b.handler._on_route_stale(
        _nack_event(nack, from_instance=c.instance_id, to_instance=b.instance_id)
    )
    assert _stale_sends(b) == []


@pytest.mark.parametrize(
    "missing",
    ["route_id", "path", "sig", "sig_suite", "target_identity_pk", "stale_eph_pk"],
)
async def test_route_stale_relay_drops_missing_field(missing):
    a, b, c = _build_identity_chain(3)
    path = [a.instance_id, b.instance_id, c.instance_id]
    nack = _signed_nack(
        target=c, path=path, route_id="ef0d54a8c3849c6ca82bd3b458c52c59", stale_pub="p"
    )
    del nack[missing]
    await b.handler._on_route_stale(
        _nack_event(nack, from_instance=c.instance_id, to_instance=b.instance_id)
    )
    assert _stale_sends(b) == []


async def test_route_stale_relay_drops_non_list_path():
    a, b, c = _build_identity_chain(3)
    path = [a.instance_id, b.instance_id, c.instance_id]
    nack = _signed_nack(
        target=c, path=path, route_id="294d43c7441e40c64fbfe3a596b110dc", stale_pub="p"
    )
    nack["path"] = "not-a-list"
    await b.handler._on_route_stale(
        _nack_event(nack, from_instance=c.instance_id, to_instance=b.instance_id)
    )
    assert _stale_sends(b) == []


async def test_route_stale_relay_drops_sender_not_at_position(caplog):
    """``path[position]`` must be the authenticated sender (mis-route/spoof)."""
    a, b, c = _build_identity_chain(3)
    path = [a.instance_id, b.instance_id, c.instance_id]
    nack = _signed_nack(
        target=c, path=path, route_id="fa80ac08cd6198824fa066bf75a3ed4b", stale_pub="p"
    )
    with caplog.at_level(logging.DEBUG, logger=_RS_LOGGER):
        await b.handler._on_route_stale(
            _nack_event(nack, from_instance="zzz", to_instance=b.instance_id)
        )
    assert _stale_sends(b) == []
    assert any(
        r.levelno == logging.WARNING and "mis-route/spoof" in r.message
        for r in caplog.records
    )


async def test_route_stale_relay_drops_wrong_next_hop(caplog):
    """``path[position-1]`` must be us — otherwise we're not on this leg."""
    a, b, c = _build_identity_chain(3)
    path = [a.instance_id, "someone-else", c.instance_id]
    nack = _signed_nack(
        target=c, path=path, route_id="03f8a23e1e081777369fc1a254363ae3", stale_pub="p"
    )
    with caplog.at_level(logging.DEBUG, logger=_RS_LOGGER):
        await b.handler._on_route_stale(
            _nack_event(nack, from_instance=c.instance_id, to_instance=b.instance_id)
        )
    assert _stale_sends(b) == []
    assert any(
        r.levelno == logging.WARNING and "wrong-next-hop" in r.message
        for r in caplog.records
    )


async def test_route_stale_relay_drops_identity_pk_not_deriving_to_target(caplog):
    """A ``target_identity_pk`` that doesn't derive to ``path[-1]`` can't be
    a genuine nack for this route — shed at the relay (WARNING)."""
    a, b, c = _build_identity_chain(3)
    path = [a.instance_id, b.instance_id, c.instance_id]
    other = generate_identity_keypair()
    nack = _signed_nack(
        target=c,
        path=path,
        route_id="f88ed8a58796499fc8a91502162c032c",
        stale_pub="p",
        target_identity_pk=other.public_key.hex(),
    )
    with caplog.at_level(logging.DEBUG, logger=_RS_LOGGER):
        await b.handler._on_route_stale(
            _nack_event(nack, from_instance=c.instance_id, to_instance=b.instance_id)
        )
    assert _stale_sends(b) == []
    assert any(
        r.levelno == logging.WARNING and "target_identity_pk" in r.message
        for r in caplog.records
    )


@pytest.mark.parametrize("bad_pk", ["zz", "abcd", "0" * 63, "0" * 66, ""])
async def test_route_stale_relay_drops_malformed_identity_pk(bad_pk):
    """Bad hex / wrong length → ``ValueError`` from decode/derive is caught → drop."""
    a, b, c = _build_identity_chain(3)
    path = [a.instance_id, b.instance_id, c.instance_id]
    nack = _signed_nack(
        target=c,
        path=path,
        route_id="43684013727e9b14137bad6fc26da561",
        stale_pub="p",
        target_identity_pk=bad_pk,
    )
    await b.handler._on_route_stale(
        _nack_event(nack, from_instance=c.instance_id, to_instance=b.instance_id)
    )
    assert _stale_sends(b) == []


async def test_route_stale_relay_stops_at_pre_v28_next_hop(caplog):
    """Next hop toward the origin is pre-v_28 → the nack ends here
    (debug, no send) — behaviour degrades to today's for that peer."""
    a, b, c = _build_identity_chain(3)
    path = [a.instance_id, b.instance_id, c.instance_id]
    b.fed.peer_versions[a.instance_id] = (
        FederationCapability.MIN_FOR_ROUTE_STALE_NACK - 1
    )
    nack = _signed_nack(
        target=c, path=path, route_id="07dc9f570d2d2081ced80e1f847932c3", stale_pub="p"
    )
    with caplog.at_level(logging.DEBUG, logger=_RS_LOGGER):
        await b.handler._on_route_stale(
            _nack_event(nack, from_instance=c.instance_id, to_instance=b.instance_id)
        )
    assert _stale_sends(b) == []
    assert any(
        r.levelno == logging.DEBUG and "pre-v_28" in r.message for r in caplog.records
    )
    assert not any(r.levelno >= logging.WARNING for r in caplog.records)


async def test_route_stale_relay_never_forwards_to_a_seat(caplog):
    """The hop toward the origin is a ``space_session`` seat of the relay:
    the nack ends at the relay. A seat is never a mesh origin (it sends
    host hops only, sealed to a static key) and ``SPACE_ROUTE_STALE`` is
    not in its vocabulary — so nothing ever sends one to a seat."""
    a, b, c = _build_identity_chain(3)
    path = [a.instance_id, b.instance_id, c.instance_id]
    b.repo._instances[a.instance_id] = _FakeInstance(
        id=a.instance_id, source=InstanceSource.SPACE_SESSION
    )
    nack = _signed_nack(
        target=c, path=path, route_id="2af201c240a56666f4c886dab66d1714", stale_pub="p"
    )
    with caplog.at_level(logging.DEBUG, logger=_RS_LOGGER):
        await b.handler._on_route_stale(
            _nack_event(nack, from_instance=c.instance_id, to_instance=b.instance_id)
        )
    assert _stale_sends(b) == []
    assert not any(r.levelno >= logging.WARNING for r in caplog.records)


async def test_route_stale_duplicate_is_forwarded_once():
    """Same ``route_id`` delivered twice → forwarded exactly once (dedup)."""
    a, b, c = _build_identity_chain(3)
    path = [a.instance_id, b.instance_id, c.instance_id]
    nack = _signed_nack(
        target=c, path=path, route_id="51985ebd2df2384d33602f3ba117ca00", stale_pub="p"
    )
    b.fed.peers.clear()
    ev = _nack_event(nack, from_instance=c.instance_id, to_instance=b.instance_id)
    await b.handler._on_route_stale(ev)
    await _settle()
    await b.handler._on_route_stale(ev)
    await _settle()
    assert len(_stale_sends(b)) == 1


async def test_route_stale_forged_structural_reject_does_not_poison_dedup():
    """A nack that fails the structural checks must NOT consume the
    ``route_id`` dedup slot — the genuine nack arriving afterwards still
    forwards."""
    a, b, c = _build_identity_chain(3)
    path = [a.instance_id, b.instance_id, c.instance_id]
    nack = _signed_nack(
        target=c, path=path, route_id="d52d4ecf9f9876cd16bd0fba3afa7d7d", stale_pub="p"
    )
    b.fed.peers.clear()
    # Off-path sender → mis-route/spoof drop.
    await b.handler._on_route_stale(
        _nack_event(nack, from_instance="zzz", to_instance=b.instance_id)
    )
    await _settle()
    assert _stale_sends(b) == []
    await b.handler._on_route_stale(
        _nack_event(nack, from_instance=c.instance_id, to_instance=b.instance_id)
    )
    await _settle()
    assert len(_stale_sends(b)) == 1


async def test_route_stale_relay_forward_failure_is_logged(caplog):
    a, b, c = _build_identity_chain(3)
    path = [a.instance_id, b.instance_id, c.instance_id]
    nack = _signed_nack(
        target=c, path=path, route_id="4bce00c96c9431c0552ad2cde9f4b44f", stale_pub="p"
    )

    async def _boom(**_kw: Any) -> None:
        raise RuntimeError("transport down")

    with (
        patch.object(b.fed, "send_event", _boom),
        caplog.at_level(logging.DEBUG, logger=_RS_LOGGER),
    ):
        await b.handler._on_route_stale(
            _nack_event(nack, from_instance=c.instance_id, to_instance=b.instance_id)
        )
        await _settle()
    assert any(
        r.levelno == logging.WARNING
        and "SPACE_ROUTE_STALE" in r.message
        and "failed" in r.message
        for r in caplog.records
    )


async def test_route_stale_at_origin_invokes_origin_branch_and_does_not_forward(
    caplog,
):
    """``position - 1 == 0`` → we are the origin: the origin branch is
    invoked with the parsed fields and nothing is forwarded."""
    a, b, c = _build_identity_chain(3)
    path = [a.instance_id, b.instance_id, c.instance_id]
    _dead_priv, dead_pub = routed_crypto.generate_ephemeral_keypair()
    nack = _signed_nack(
        target=c,
        path=path,
        route_id="a559ce84c18cf984adc99b80c7bbe775",
        stale_pub=dead_pub,
        position=1,
    )
    ev = _nack_event(nack, from_instance=b.instance_id, to_instance=a.instance_id)
    stub = AsyncMock()
    with patch.object(SpaceRoutedHandler, "_on_route_stale_at_origin", stub):
        await a.handler._on_route_stale(ev)
    assert a.fed.sent == []
    stub.assert_awaited_once()
    kw = stub.await_args.kwargs
    assert kw["event"] is ev
    assert kw["route_id"] == "a559ce84c18cf984adc99b80c7bbe775"
    assert kw["path"] == path
    assert kw["target_identity_pk"] == c.fed.own_identity_pk.hex()
    assert kw["stale_eph_pk"] == dead_pub
    assert kw["sig"] == nack["sig"]
    assert kw["sig_suite"] == routed_crypto.ROUTE_STALE_SIG_SUITE_ED25519
    # The unpatched branch on a route_id we never sent: debug log, no
    # send, no raise.
    with caplog.at_level(logging.DEBUG, logger=_RS_LOGGER):
        await a.handler._on_route_stale(
            _nack_event(
                {**nack, "route_id": "262e881e50c4ab30d404723da0f00c20"},
                from_instance=b.instance_id,
                to_instance=a.instance_id,
            )
        )
    assert a.fed.sent == []
    assert any(
        "no pending routed send" in r.message
        and "262e881e50c4ab30d404723da0f00c20"[:8] in r.message
        for r in caplog.records
    )


# ── SPACE_ROUTE_STALE at the origin (T3: verify → invalidate → retransmit) ──


class _FakeRouteService:
    """Recording stand-in for the three ``RouteDiscoveryService`` calls the
    origin branch makes: ``invalidate_if_eph``, ``discover_route`` and the
    pure ``cached_target_identity_pk`` read.

    ``live_eph`` models what the real cache currently points at: ``None``
    (default) means "whatever eph the nack names" so ``invalidate_if_eph``
    drops and records; set it to a different pub to model a route that was
    already rebuilt under a fresh key (``invalidate_if_eph`` → False)."""

    def __init__(self, *, discovery: tuple[list[str], str] | None = None) -> None:
        self.discovery = discovery
        self.invalidated: list[str] = []
        self.invalidate_eph_calls: list[tuple[str, str]] = []
        self.discover_calls: list[str] = []
        self.pins: dict[str, str] = {}
        self.live_eph: str | None = None
        #: What ``cooldown_remaining`` reports — the negative-cooldown
        #: seconds left for every target (the real service arms 30 s
        #: after a failed flood).
        self.cooldown: float = 0.0

    def cooldown_remaining(self, target_instance_id: str) -> float:
        return self.cooldown

    async def invalidate_if_eph(
        self, target_instance_id: str, *, target_eph_pk: str
    ) -> bool:
        self.invalidate_eph_calls.append((target_instance_id, target_eph_pk))
        if self.live_eph is not None and self.live_eph != target_eph_pk:
            return False
        self.invalidated.append(target_instance_id)
        return True

    async def discover_route(
        self, target_instance_id: str
    ) -> tuple[list[str], str] | None:
        self.discover_calls.append(target_instance_id)
        return self.discovery

    def cached_target_identity_pk(self, target_instance_id: str) -> str | None:
        return self.pins.get(target_instance_id)


def _routed_sends(node: _Node) -> list[dict[str, Any]]:
    return [
        s for s in node.fed.sent if s["event_type"] is FederationEventType.SPACE_ROUTED
    ]


def _caching_flood(
    rs: RouteDiscoveryService,
    *,
    path: list[str],
    fresh_pub: str,
    identity_pk: str,
    delay_s: float = 0.0,
) -> AsyncMock:
    """A ``_flood_discover`` stand-in that behaves like the real one: it
    populates the route cache through ``_cache_route`` (so the next
    ``discover_route`` is a cache hit) and returns ``(path, fresh_pub)``.
    A mock that only returns the tuple leaves the cache empty and makes
    every subsequent nack look like a cache miss — hiding re-flood bugs."""

    async def _flood(*, target_instance_id: str, now: float, self_id: str) -> Any:
        if delay_s:
            await asyncio.sleep(delay_s)
        rs._cache_route(
            target_instance_id=target_instance_id,
            path=list(path),
            target_eph_pk=fresh_pub,
            target_identity_pk=identity_pk,
            anchored_at=now,
        )
        return list(path), fresh_pub

    return AsyncMock(side_effect=_flood)


async def _settle(rounds: int = 40) -> None:
    for _ in range(rounds):
        await asyncio.sleep(0)


def _origin_with_route_service(
    *, discovery: tuple[list[str], str] | None = None
) -> tuple[_Node, _Node, _Node, _FakeRouteService]:
    """A 3-node identity chain whose origin holds a recording route service
    pinning the target's identity pk (what ``send_with_mesh_fallback`` reads
    from ``cached_target_identity_pk`` right after discovery)."""
    a, b, c = _build_identity_chain(3)
    rs = _FakeRouteService(discovery=discovery)
    rs.pins[c.instance_id] = c.fed.own_identity_pk.hex()
    a.handler.attach_route_service(rs)  # type: ignore[arg-type]
    return a, b, c, rs


async def _send_under_dead_key(
    a: _Node,
    path: list[str],
    *,
    payload: dict[str, Any] | None = None,
    pin: str | None = None,
    inner_event_type: FederationEventType = FederationEventType.SPACE_POST_CREATED,
) -> tuple[str, str, dict[str, Any]]:
    """``send_routed`` along ``path`` under a target ephemeral nobody holds
    the private half for. Returns ``(route_id, dead_pub, payload)``."""
    _dead_priv, dead_pub = routed_crypto.generate_ephemeral_keypair()
    payload = payload if payload is not None else {"post_id": "p1", "n": 1}
    route_id = await a.handler.send_routed(
        path=path,
        target_eph_pk_b64=dead_pub,
        inner_event_type=inner_event_type,
        inner_payload=payload,
        target_identity_pk=pin if pin is not None else "",
    )
    return route_id, dead_pub, payload


def _origin_nack(
    *,
    target: _Node,
    path: list[str],
    route_id: str,
    stale_pub: str,
    **overrides: Any,
) -> dict[str, Any]:
    """A nack as it lands on the origin from ``path[1]`` (``position=1``)."""
    return (
        _signed_nack(
            target=target, path=path, route_id=route_id, stale_pub=stale_pub, position=1
        )
        | overrides
    )


async def _deliver_to_origin(a: _Node, nack: dict[str, Any]) -> None:
    await a.handler._on_route_stale(
        _nack_event(nack, from_instance=nack["path"][1], to_instance=a.instance_id)
    )


_RETRANSMIT_MSG = "invalidated, rediscovered, retransmitted"
#: The variant-agnostic needle the federation-demo harness greps on the
#: origin (``admin-promote-kick``): it must match both the ``invalidated``
#: and the ``already rebuilt`` success lines, deferred or not.
_HARNESS_RECOVERED_MSG = "rediscovered, retransmitted"
_DEFERRED_SUFFIX = "(deferred attempt)"


async def test_route_stale_at_origin_verifies_invalidates_and_retransmits_once(
    caplog,
):
    """End to end: origin seals under a stale target key → target nacks →
    relay forwards → origin verifies against the pk it pinned at discovery,
    invalidates, rediscovers, and re-ships the SAME inner event once. The
    retransmit (sealed under the fresh key) unwraps at the target."""
    a, b, c, rs = _origin_with_route_service()
    path = [a.instance_id, b.instance_id, c.instance_id]
    fresh_pub = _mint_target_eph(c)
    rs.discovery = (list(path), fresh_pub)
    with caplog.at_level(logging.DEBUG, logger=_RS_LOGGER):
        route_id, _dead, payload = await _send_under_dead_key(
            a, path, pin=c.fed.own_identity_pk.hex()
        )
        await _settle()
    assert rs.invalidated == [c.instance_id]
    assert rs.discover_calls == [c.instance_id]
    routed = _routed_sends(a)
    assert len(routed) == 2, "expected the original + exactly one retransmit"
    new_route_id = routed[1]["payload"]["route_id"]
    assert new_route_id != route_id
    assert routed[1]["payload"]["inner_event_type"] == "space_post_created"
    assert routed[1]["payload"]["path"] == path
    assert routed[1]["payload"]["sealed"]["target_eph_pk"] == fresh_pub
    # The retransmit carried the identical inner event to the target.
    assert [e.event_type for e in c.dispatched] == [
        FederationEventType.SPACE_POST_CREATED
    ]
    assert c.dispatched[0].payload == payload
    assert c.dispatched[0].from_instance == a.instance_id
    assert c.dispatched[0].routed_route_id == new_route_id
    # Bookkeeping: the nacked entry is gone, the retry is marked as such.
    assert route_id not in a.handler._pending_routed
    retry = a.handler._pending_routed[new_route_id]
    assert retry.is_retry is True
    # The retransmit keeps nothing: a nack for it gives up.
    assert retry.inner_payload_json is None
    assert retry.target_identity_pk == c.fed.own_identity_pk.hex()
    assert retry.target_eph_pk == fresh_pub
    assert rs.invalidate_eph_calls == [(c.instance_id, _dead)]
    infos = [r for r in caplog.records if r.levelno == logging.INFO]
    assert any(
        _RETRANSMIT_MSG in r.message
        and route_id[:8] in r.message
        and new_route_id[:8] in r.message
        and c.instance_id in r.message
        and "space_post_created" in r.message
        for r in infos
    )
    assert not any(r.levelno >= logging.WARNING for r in caplog.records)


async def test_route_stale_at_origin_unknown_route_id_is_dropped(caplog):
    """A nack for a route_id we never sent: no invalidate, no rediscover."""
    a, b, c, rs = _origin_with_route_service()
    path = [a.instance_id, b.instance_id, c.instance_id]
    _dead_priv, dead_pub = routed_crypto.generate_ephemeral_keypair()
    with caplog.at_level(logging.DEBUG, logger=_RS_LOGGER):
        await _deliver_to_origin(
            a, _origin_nack(target=c, path=path, route_id="0e" * 16, stale_pub=dead_pub)
        )
    assert rs.invalidated == []
    assert rs.discover_calls == []
    assert a.fed.sent == []
    assert any(
        r.levelno == logging.DEBUG and "no pending routed send" in r.message
        for r in caplog.records
    )
    assert not any(r.levelno >= logging.WARNING for r in caplog.records)


async def test_route_stale_at_origin_expired_pending_is_dropped():
    a, b, c, rs = _origin_with_route_service()
    path = [a.instance_id, b.instance_id, c.instance_id]
    a.fed.peers.clear()
    route_id, dead_pub, _ = await _send_under_dead_key(
        a, path, pin=c.fed.own_identity_pk.hex()
    )
    a.handler._pending_routed[route_id] = dataclasses.replace(
        a.handler._pending_routed[route_id], expires_at=time.monotonic() - 1.0
    )
    await _deliver_to_origin(
        a, _origin_nack(target=c, path=path, route_id=route_id, stale_pub=dead_pub)
    )
    assert rs.invalidated == []
    assert rs.discover_calls == []


async def test_route_stale_at_origin_target_mismatch_is_dropped(caplog):
    """Our route_id, but the nack names a different (self-consistent)
    target at ``path[-1]`` — dropped before any key material is touched."""
    nodes = _build_identity_chain(4)
    a, b, c, d = nodes
    rs = _FakeRouteService()
    rs.pins[c.instance_id] = c.fed.own_identity_pk.hex()
    a.handler.attach_route_service(rs)  # type: ignore[arg-type]
    a.fed.peers.clear()
    path = [a.instance_id, b.instance_id, c.instance_id]
    route_id, dead_pub, _ = await _send_under_dead_key(
        a, path, pin=c.fed.own_identity_pk.hex()
    )
    # Signed by d, carrying d's pk, path ending at d: passes every relay
    # structural check, but we sent this route_id to c.
    other_path = [a.instance_id, b.instance_id, d.instance_id]
    with (
        patch.object(routed_crypto, "verify_route_stale") as verify,
        caplog.at_level(logging.DEBUG, logger=_RS_LOGGER),
    ):
        await _deliver_to_origin(
            a,
            _origin_nack(
                target=d, path=other_path, route_id=route_id, stale_pub=dead_pub
            ),
        )
    verify.assert_not_called()
    assert rs.invalidated == []
    assert route_id in a.handler._pending_routed
    assert any("different target" in r.message for r in caplog.records)
    assert not any(r.levelno >= logging.WARNING for r in caplog.records)


async def test_route_stale_at_origin_pinned_pk_mismatch_drops_before_signature(
    caplog,
):
    """The pk we pinned at discovery is the authority. A nack whose
    ``target_identity_pk`` differs from the pin is dropped BEFORE the
    signature is even checked (simulated by pinning a foreign key)."""
    a, b, c, rs = _origin_with_route_service()
    path = [a.instance_id, b.instance_id, c.instance_id]
    a.fed.peers.clear()
    foreign = generate_identity_keypair()
    route_id, dead_pub, _ = await _send_under_dead_key(
        a, path, pin=foreign.public_key.hex()
    )
    genuine = _origin_nack(target=c, path=path, route_id=route_id, stale_pub=dead_pub)
    with (
        patch.object(routed_crypto, "verify_route_stale") as verify,
        caplog.at_level(logging.DEBUG, logger=_RS_LOGGER),
    ):
        await _deliver_to_origin(a, genuine)
    verify.assert_not_called()
    assert rs.invalidated == []
    assert rs.discover_calls == []
    assert route_id in a.handler._pending_routed
    assert any("pinned" in r.message for r in caplog.records)
    assert not any(r.levelno >= logging.WARNING for r in caplog.records)


async def test_route_stale_at_origin_empty_pin_falls_back_to_derive_binding(caplog):
    """A legacy caller that passed no pin: the nack is still bound to the
    target by ``derive_instance_id`` and the signature — an empty pin is
    never acceptance on its own (a forged signature is still rejected)."""
    a, b, c, rs = _origin_with_route_service()
    path = [a.instance_id, b.instance_id, c.instance_id]
    a.fed.peers.clear()
    route_id, dead_pub, _ = await _send_under_dead_key(a, path, pin=None)
    attacker = generate_identity_keypair()
    forged = _origin_nack(
        target=c,
        path=path,
        route_id=route_id,
        stale_pub=dead_pub,
        sig=routed_crypto.sign_route_stale(
            seed=attacker.private_key, route_id=route_id, stale_eph_pk_b64=dead_pub
        ),
    )
    with caplog.at_level(logging.DEBUG, logger=_RS_LOGGER):
        await _deliver_to_origin(a, forged)
    assert rs.invalidated == []
    assert route_id in a.handler._pending_routed
    # Genuine nack (delivered directly: the hop-level dedup already burned
    # this route_id) is accepted, with the missing pin noted at DEBUG.
    genuine = _origin_nack(target=c, path=path, route_id=route_id, stale_pub=dead_pub)
    with caplog.at_level(logging.DEBUG, logger=_RS_LOGGER):
        await a.handler._on_route_stale_at_origin(
            event=_nack_event(
                genuine, from_instance=b.instance_id, to_instance=a.instance_id
            ),
            route_id=route_id,
            path=path,
            target_identity_pk=genuine["target_identity_pk"],
            stale_eph_pk=dead_pub,
            sig=genuine["sig"],
            sig_suite=genuine["sig_suite"],
        )
    assert rs.invalidated == [c.instance_id]
    assert any(
        r.levelno == logging.DEBUG and "pin" in r.message and "unavailable" in r.message
        for r in caplog.records
    )


async def test_route_stale_at_origin_forged_signature_is_dropped(caplog):
    """Attacker key, target's pk carried verbatim (passes relay checks and
    the pin check) → signature fails → no invalidate, pending kept."""
    a, b, c, rs = _origin_with_route_service()
    path = [a.instance_id, b.instance_id, c.instance_id]
    a.fed.peers.clear()
    route_id, dead_pub, _ = await _send_under_dead_key(
        a, path, pin=c.fed.own_identity_pk.hex()
    )
    attacker = generate_identity_keypair()
    forged = _origin_nack(
        target=c,
        path=path,
        route_id=route_id,
        stale_pub=dead_pub,
        sig=routed_crypto.sign_route_stale(
            seed=attacker.private_key, route_id=route_id, stale_eph_pk_b64=dead_pub
        ),
    )
    with caplog.at_level(logging.DEBUG, logger=_RS_LOGGER):
        await _deliver_to_origin(a, forged)
    assert rs.invalidated == []
    assert rs.discover_calls == []
    assert route_id in a.handler._pending_routed
    assert any(
        r.levelno == logging.INFO and "signature" in r.message for r in caplog.records
    )
    assert not any(r.levelno >= logging.WARNING for r in caplog.records)


async def test_route_stale_at_origin_unknown_sig_suite_is_dropped(caplog):
    """``UnsupportedRouteStaleSuite`` is raised inside and swallowed — no
    default-algorithm fallback, no invalidate."""
    a, b, c, rs = _origin_with_route_service()
    path = [a.instance_id, b.instance_id, c.instance_id]
    a.fed.peers.clear()
    route_id, dead_pub, _ = await _send_under_dead_key(
        a, path, pin=c.fed.own_identity_pk.hex()
    )
    nack = _origin_nack(
        target=c,
        path=path,
        route_id=route_id,
        stale_pub=dead_pub,
        sig_suite="ed25519+mldsa65",
    )
    with caplog.at_level(logging.DEBUG, logger=_RS_LOGGER):
        await _deliver_to_origin(a, nack)
    assert rs.invalidated == []
    assert route_id in a.handler._pending_routed
    assert any("sig_suite" in r.message for r in caplog.records)
    assert not any(r.levelno >= logging.WARNING for r in caplog.records)


async def test_route_stale_at_origin_malformed_identity_hex_is_dropped():
    """Defence in depth below the relay's hex check: a bad pk at the origin
    branch itself is a drop, not a raise."""
    a, b, c, rs = _origin_with_route_service()
    path = [a.instance_id, b.instance_id, c.instance_id]
    a.fed.peers.clear()
    route_id, dead_pub, _ = await _send_under_dead_key(a, path, pin=None)
    nack = _origin_nack(target=c, path=path, route_id=route_id, stale_pub=dead_pub)
    await a.handler._on_route_stale_at_origin(
        event=_nack_event(nack, from_instance=b.instance_id, to_instance=a.instance_id),
        route_id=route_id,
        path=path,
        target_identity_pk="zz",
        stale_eph_pk=dead_pub,
        sig=nack["sig"],
        sig_suite=nack["sig_suite"],
    )
    assert rs.invalidated == []
    assert route_id in a.handler._pending_routed


async def test_route_stale_at_origin_replay_is_a_noop():
    """The pending entry is popped on the first valid nack — a replayed copy
    (bypassing the hop-level dedup) finds nothing: one invalidate, one
    rediscover, one retransmit."""
    a, b, c, rs = _origin_with_route_service()
    path = [a.instance_id, b.instance_id, c.instance_id]
    a.fed.peers.clear()
    rs.discovery = (list(path), _mint_target_eph(c))
    route_id, dead_pub, _ = await _send_under_dead_key(
        a, path, pin=c.fed.own_identity_pk.hex()
    )
    nack = _origin_nack(target=c, path=path, route_id=route_id, stale_pub=dead_pub)
    kwargs = {
        "event": _nack_event(
            nack, from_instance=b.instance_id, to_instance=a.instance_id
        ),
        "route_id": route_id,
        "path": path,
        "target_identity_pk": nack["target_identity_pk"],
        "stale_eph_pk": dead_pub,
        "sig": nack["sig"],
        "sig_suite": nack["sig_suite"],
    }
    await a.handler._on_route_stale_at_origin(**kwargs)
    await a.handler._on_route_stale_at_origin(**kwargs)
    assert rs.invalidated == [c.instance_id]
    assert rs.discover_calls == [c.instance_id]
    assert len(_routed_sends(a)) == 2  # original + one retransmit
    assert route_id not in a.handler._pending_routed


async def test_route_stale_at_origin_nacked_retry_gives_up(caplog):
    """Rediscovery hands back another dead key → the retransmit is nacked
    too → invalidated again but no third send (≤ 2 attempts per original)."""
    a, b, c, rs = _origin_with_route_service()
    path = [a.instance_id, b.instance_id, c.instance_id]
    _dead2_priv, dead2_pub = routed_crypto.generate_ephemeral_keypair()
    rs.discovery = (list(path), dead2_pub)
    with caplog.at_level(logging.DEBUG, logger=_RS_LOGGER):
        _route_id, _dead, _ = await _send_under_dead_key(
            a, path, pin=c.fed.own_identity_pk.hex()
        )
        await _settle()
    routed = _routed_sends(a)
    assert len(routed) == 2
    new_route_id = routed[1]["payload"]["route_id"]
    assert rs.invalidated == [c.instance_id, c.instance_id]
    assert rs.discover_calls == [c.instance_id]
    assert new_route_id not in a.handler._pending_routed
    assert c.dispatched == []
    assert any(
        r.levelno == logging.INFO
        and "giving up" in r.message
        and new_route_id[:8] in r.message
        for r in caplog.records
    )
    assert not any(r.levelno >= logging.WARNING for r in caplog.records)


async def test_route_stale_at_origin_large_inner_is_retransmitted(caplog):
    """A space event whose inner is over ``_MAX_RETAINED_INNER_BYTES`` (a
    long page, a space cover) is kept like a small one and retransmitted
    once when the target nacks it. Before this the mesh kept only its head:
    the page a host sent while a mesh-only member was restarting was lost on
    that member, logged at INFO on the sender and nowhere else."""
    a, b, c, rs = _origin_with_route_service()
    path = [a.instance_id, b.instance_id, c.instance_id]
    fresh_pub = _mint_target_eph(c)
    rs.discovery = (list(path), fresh_pub)
    big = {"id": "page-1", "content": "x" * (4 * _MAX_RETAINED_INNER_BYTES)}
    with caplog.at_level(logging.DEBUG, logger=_RS_LOGGER):
        route_id, _dead, _ = await _send_under_dead_key(
            a,
            path,
            payload=big,
            pin=c.fed.own_identity_pk.hex(),
            inner_event_type=FederationEventType.SPACE_PAGE_CREATED,
        )
        await _settle()
    assert rs.invalidated == [c.instance_id]
    routed = _routed_sends(a)
    assert len(routed) == 2, "expected the original + exactly one retransmit"
    assert routed[1]["payload"]["sealed"]["target_eph_pk"] == fresh_pub
    assert [(e.event_type, e.payload) for e in c.dispatched] == [
        (FederationEventType.SPACE_PAGE_CREATED, big)
    ]
    assert route_id not in a.handler._pending_routed
    assert any(_RETRANSMIT_MSG in r.message for r in caplog.records)
    assert not any("oversized" in r.message for r in caplog.records)
    assert not any(r.levelno >= logging.WARNING for r in caplog.records)


async def test_one_relay_frame_of_space_item_fits_one_routed_hop():
    """A live space event of one GFS relay frame of plaintext still fits ONE
    hop's envelope (the HTTPS inbox body and the data channel message, 1 MiB
    each) after the route's seal and the hop's own encryption (base64
    twice), hybrid signatures included. And it is kept for the retransmit.
    (A §25.6 sync chunk is not this shape: its record is base64'd once more
    inside the chunk.)"""
    a, b, c = _build_identity_chain(3)
    path = [a.instance_id, b.instance_id, c.instance_id]
    a.fed.peers.clear()
    inner = {"c": "x" * (RELAY_MEDIA_MAX_PLAINTEXT_BYTES - 8)}
    assert len(json.dumps(inner, separators=(",", ":"))) == (
        RELAY_MEDIA_MAX_PLAINTEXT_BYTES
    )
    route_id, _dead, _ = await _send_under_dead_key(
        a, path, payload=inner, inner_event_type=FederationEventType.SPACE_PAGE_UPDATED
    )
    assert a.handler._pending_routed[route_id].inner_payload_json is not None
    routed = _routed_sends(a)[0]["payload"]
    routed["sealed"]["origin_sig"] = "A" * 4500  # a hybrid origin signature
    encoder = FederationEncoder(b"\x01" * 32)
    envelope = {
        "msg_id": "0" * 36,
        "event_type": "space_routed",
        "from_instance": a.instance_id,
        "to_instance": b.instance_id,
        "timestamp": "2026-11-15T00:00:00.000000+00:00",
        "encrypted_payload": encoder.encrypt_payload(
            json.dumps(routed, separators=(",", ":")), b"\x02" * 32
        ),
        "space_id": "s" * 32,
        "proto_version": 1,
        "sig_suite": "ed25519+mldsa65",
        "signatures": {"ed25519": "A" * 88, "mldsa65": "A" * 4500},
    }
    wire = len(json.dumps(envelope, separators=(",", ":")))
    assert wire <= INBOX_MAX_BODY_BYTES
    assert wire <= ADVERTISED_MAX_MESSAGE_BYTES


async def test_send_routed_keeps_large_inners_within_one_byte_budget(caplog):
    """Large inners are kept while their total stays under
    ``_MAX_RETAINED_LARGE_BYTES``. A new one that would pass it demotes the
    OLDEST kept ones to head-only until it fits — the newest send is the one
    worth retransmitting (a page autosaves every couple of seconds, each
    save the whole page). A demoted record's nack still invalidates the
    route, nothing is retransmitted, and the sender says so at WARNING.
    Small inners never count."""
    a, b, c, rs = _origin_with_route_service()
    path = [a.instance_id, b.instance_id, c.instance_id]
    a.fed.peers.clear()
    rs.discovery = (list(path), _mint_target_eph(c))
    pin = c.fed.own_identity_pk.hex()
    big = {"id": "page-1", "content": "x" * (2 * _MAX_RETAINED_INNER_BYTES)}
    size = len(json.dumps(big, separators=(",", ":"), sort_keys=True))
    h = a.handler
    with patch.object(routed_envelope_mod, "_MAX_RETAINED_LARGE_BYTES", 2 * size):
        oldest, dead_oldest, _ = await _send_under_dead_key(
            a, path, payload=big, pin=pin
        )
        second = (await _send_under_dead_key(a, path, payload=big, pin=pin))[0]
        small = (await _send_under_dead_key(a, path, pin=pin))[0]
        newest = (await _send_under_dead_key(a, path, payload=big, pin=pin))[0]
        assert h._pending_routed[oldest].inner_payload_json is None
        assert h._pending_routed[oldest].inner_head == {"id": "page-1"}
        assert h._pending_routed[second].inner_payload_json is not None
        assert h._pending_routed[newest].inner_payload_json is not None
        assert h._pending_routed[small].inner_payload_json is not None
        assert h._retained_large_bytes() == 2 * size
        # A kept one whose nack found no route waits on its one deferred
        # attempt: out of the table, still counted — and never demoted, so
        # with the budget at one inner a new send cannot be kept at all.
        rs.discovery = None
        dead_second = h._pending_routed[second].target_eph_pk
        await _deliver_to_origin(
            a, _origin_nack(target=c, path=path, route_id=second, stale_pub=dead_second)
        )
        assert second not in h._pending_routed
        assert h._held_large_bytes == {second: size}
        assert h._retained_large_bytes() == 2 * size
        with patch.object(routed_envelope_mod, "_MAX_RETAINED_LARGE_BYTES", size):
            refused = (await _send_under_dead_key(a, path, payload=big, pin=pin))[0]
        assert h._pending_routed[refused].inner_payload_json is None
        # ... and a send that cannot be kept demotes nothing.
        assert h._pending_routed[newest].inner_payload_json is not None
        # Once that attempt is over its share is free again.
        await h.stop()
        assert h._held_large_bytes == {}
        again = (await _send_under_dead_key(a, path, payload=big, pin=pin))[0]
        assert h._pending_routed[again].inner_payload_json is not None
        rs.discovery = (list(path), _mint_target_eph(c))
    sends = len(_routed_sends(a))
    with caplog.at_level(logging.DEBUG, logger=_RS_LOGGER):
        await _deliver_to_origin(
            a,
            _origin_nack(target=c, path=path, route_id=oldest, stale_pub=dead_oldest),
        )
    assert len(_routed_sends(a)) == sends
    assert any(
        r.levelno == logging.WARNING
        and "not retransmitted" in r.message
        and "space_post_created" in r.message
        and "newer sends" in r.message
        for r in caplog.records
    )


async def test_send_routed_counts_a_large_inner_in_bytes_not_characters():
    """Non-ASCII text is kept as UTF-8 and counted at that size: 20,000
    emoji are 20,000 characters (a small inner by count) but 80,000 bytes
    (a large one)."""
    a, b, c, _rs = _origin_with_route_service()
    path = [a.instance_id, b.instance_id, c.instance_id]
    a.fed.peers.clear()
    emoji = {"id": "p", "content": "\U0001f600" * 20_000}
    assert len(emoji["content"]) < _MAX_RETAINED_INNER_BYTES
    wire = json.dumps(emoji, separators=(",", ":"), sort_keys=True, ensure_ascii=False)
    assert len(wire.encode()) > _MAX_RETAINED_INNER_BYTES
    route_id = (await _send_under_dead_key(a, path, payload=emoji))[0]
    assert a.handler._pending_routed[route_id].inner_payload_json == wire.encode()
    assert a.handler._retained_large_bytes() == len(wire.encode())


async def test_large_retransmits_run_one_at_a_time_and_stay_counted():
    """Each retransmit of a large inner holds several copies of it while it
    is sealed and encrypted. Two nacks landing together retransmit one after
    the other, and the bytes of both stay in the large-inner budget until
    each is sent (before, the nack popped the record and its bytes went
    uncounted while it was retransmitted)."""
    a, b, c, rs = _origin_with_route_service()
    path = [a.instance_id, b.instance_id, c.instance_id]
    a.fed.peers.clear()
    pin = c.fed.own_identity_pk.hex()
    big = {"id": "page-1", "content": "x" * (2 * _MAX_RETAINED_INNER_BYTES)}
    size = len(json.dumps(big, separators=(",", ":"), sort_keys=True))
    sent = [await _send_under_dead_key(a, path, payload=big, pin=pin) for _ in "12"]
    rs.discovery = (list(path), _mint_target_eph(c))
    real_send = a.fed.send_event
    release = asyncio.Event()
    active = 0
    most = 0
    counted: list[int] = []

    async def _slow_send(**kw: Any) -> Any:
        nonlocal active, most
        active += 1
        most = max(most, active)
        counted.append(a.handler._retained_large_bytes())
        await release.wait()
        active -= 1
        return await real_send(**kw)

    a.fed.send_event = _slow_send  # type: ignore[method-assign]
    nacks = [
        asyncio.create_task(
            _deliver_to_origin(
                a, _origin_nack(target=c, path=path, route_id=r, stale_pub=dead)
            )
        )
        for r, dead, _ in sent
    ]
    await _settle()
    assert active == 1
    assert counted == [2 * size]
    release.set()
    await asyncio.gather(*nacks)
    assert most == 1
    assert len(counted) == 2
    assert len(_routed_sends(a)) == 4  # two originals, two retransmits
    assert a.handler._held_large_bytes == {}
    assert a.handler._retained_large_bytes() == 0


async def test_send_routed_that_raises_keeps_no_record():
    """``send_with_mesh_fallback`` retries a ``send_routed`` that raised
    under a new route_id; the first one's record (and a large inner in it)
    must not stay behind for the whole pending window."""
    a, b, c, _rs = _origin_with_route_service()
    path = [a.instance_id, b.instance_id, c.instance_id]

    async def _boom(**_kw: Any) -> Any:
        raise ConnectionError("first hop gone")

    a.fed.send_event = _boom  # type: ignore[method-assign]
    big = {"id": "page-1", "content": "x" * (2 * _MAX_RETAINED_INNER_BYTES)}
    with pytest.raises(ConnectionError):
        await _send_under_dead_key(a, path, payload=big)
    assert a.handler._pending_routed == {}
    assert a.handler._origin_eph_state == {}
    assert a.handler._retained_large_bytes() == 0


async def test_send_routed_with_retain_false_keeps_no_record():
    """A send that can never be nacked (a host hop, sealed to a static key)
    keeps nothing for a retransmit."""
    a, b, c, _rs = _origin_with_route_service()
    path = [a.instance_id, b.instance_id, c.instance_id]
    a.fed.peers.clear()
    await a.handler.send_routed(
        path=path,
        target_eph_pk_b64=_mint_target_eph(c),
        inner_event_type=FederationEventType.SPACE_PAGE_UPDATED,
        inner_payload={"content": "x" * (2 * _MAX_RETAINED_INNER_BYTES)},
        retain=False,
    )
    assert len(_routed_sends(a)) == 1
    assert a.handler._pending_routed == {}


async def test_route_stale_at_origin_oversized_inner_is_reported_lost(caplog):
    """The mesh keeps no copy of an oversized inner (a media chunk), and a
    relay that took it already answered "ok" — the sender's outbox row is
    done. A verified nack hands the inner's head (its small scalar fields,
    never the bulk) to whoever sends that event type, so the file is queued
    again: before this a picture a member posted while the host was down
    was lost when the restarted host nacked its chunks."""
    a, b, c, rs = _origin_with_route_service()
    path = [a.instance_id, b.instance_id, c.instance_id]
    rs.discovery = (list(path), _mint_target_eph(c))
    lost: list[tuple[str, dict]] = []

    async def _lost(target: str, head: dict) -> None:
        lost.append((target, head))

    a.handler.attach_lost_inner_listener(FederationEventType.SPACE_MEDIA_BLOB, _lost)
    chunk = {
        "blob_id": "img.webp",
        "space_id": "sp-1",
        "chunk_index": 1,
        "final": False,
        "bytes_b64": "x" * (_MAX_RETAINED_INNER_BYTES + 1),
        "nested": {"k": "v"},
    }
    await _send_under_dead_key(
        a,
        path,
        payload=chunk,
        pin=c.fed.own_identity_pk.hex(),
        inner_event_type=FederationEventType.SPACE_MEDIA_BLOB,
    )
    await _settle()
    assert lost == [
        (
            c.instance_id,
            {
                "blob_id": "img.webp",
                "space_id": "sp-1",
                "chunk_index": 1,
                "final": False,
            },
        )
    ]
    assert rs.invalidated == [c.instance_id]
    assert len(_routed_sends(a)) == 1  # the mesh itself retransmits nothing


async def test_route_stale_at_origin_a_failing_lost_listener_is_contained(caplog):
    a, b, c, rs = _origin_with_route_service()
    path = [a.instance_id, b.instance_id, c.instance_id]
    rs.discovery = (list(path), _mint_target_eph(c))

    async def _boom(target: str, head: dict) -> None:
        raise RuntimeError("outbox down")

    a.handler.attach_lost_inner_listener(FederationEventType.SPACE_MEDIA_BLOB, _boom)
    with caplog.at_level(logging.WARNING, logger=_RS_LOGGER):
        route_id, _dead, _ = await _send_under_dead_key(
            a,
            path,
            payload={"blob_id": "i.webp", "b": "x" * (_MAX_RETAINED_INNER_BYTES + 1)},
            pin=c.fed.own_identity_pk.hex(),
            inner_event_type=FederationEventType.SPACE_MEDIA_BLOB,
        )
        await _settle()
    assert rs.invalidated == [c.instance_id]
    assert route_id not in a.handler._pending_routed
    assert not a.handler._deferred_retransmits
    assert any("lost-inner listener" in r.message for r in caplog.records)


async def test_route_stale_at_origin_small_inner_is_retained_intact():
    a, b, c, _rs = _origin_with_route_service()
    path = [a.instance_id, b.instance_id, c.instance_id]
    a.fed.peers.clear()
    payload = {"k": "v", "n": [1, 2, 3]}
    route_id, _dead, _ = await _send_under_dead_key(
        a, path, payload=payload, pin=c.fed.own_identity_pk.hex()
    )
    pending = a.handler._pending_routed[route_id]
    # The retained form IS the measured wire bytes — compact, sorted JSON.
    assert (
        pending.inner_payload_json
        == json.dumps(payload, separators=(",", ":"), sort_keys=True).encode()
    )
    assert json.loads(pending.inner_payload_json) == payload
    assert pending.target_eph_pk == _dead
    assert pending.inner_event_type is FederationEventType.SPACE_POST_CREATED
    assert pending.is_retry is False
    assert pending.expires_at > time.monotonic()


async def test_route_stale_at_origin_nack_storm_collapses_into_one_flood():
    """Amplification bound: 20 valid nacks for 20 route_ids to one target,
    concurrently → a REAL ``discover_route`` single-flights them into one
    ``_flood_discover``; retransmits are one per original (20), never more."""
    a, b, c = _build_identity_chain(3)
    path = [a.instance_id, b.instance_id, c.instance_id]
    a.fed.peers.clear()
    rs = RouteDiscoveryService(
        federation_service=a.fed,  # type: ignore[arg-type]
        federation_repo=a.repo,  # type: ignore[arg-type]
    )
    a.handler.attach_route_service(rs)
    fresh_pub = _mint_target_eph(c)
    flood = _caching_flood(
        rs,
        path=path,
        fresh_pub=fresh_pub,
        identity_pk=c.fed.own_identity_pk.hex(),
        delay_s=0.01,
    )
    sent: list[tuple[str, str]] = []
    for i in range(20):
        route_id, dead_pub, _ = await _send_under_dead_key(
            a,
            path,
            payload={"post_id": f"p{i}"},
            pin=c.fed.own_identity_pk.hex(),
        )
        sent.append((route_id, dead_pub))
    assert len(_routed_sends(a)) == 20

    async def _nack(route_id: str, dead_pub: str) -> None:
        nack = _origin_nack(target=c, path=path, route_id=route_id, stale_pub=dead_pub)
        await a.handler._on_route_stale_at_origin(
            event=_nack_event(
                nack, from_instance=b.instance_id, to_instance=a.instance_id
            ),
            route_id=route_id,
            path=path,
            target_identity_pk=nack["target_identity_pk"],
            stale_eph_pk=dead_pub,
            sig=nack["sig"],
            sig_suite=nack["sig_suite"],
        )

    with patch.object(RouteDiscoveryService, "_flood_discover", flood):
        await asyncio.gather(*(_nack(r, d) for r, d in sent))
    assert flood.await_count == 1, "nack storm was not collapsed into one flood"
    routed = _routed_sends(a)
    assert len(routed) == 40  # 20 originals + exactly one retransmit each
    retransmitted = sorted(
        json.loads(
            routed_crypto.unseal_inner_payload(
                sealed=s["payload"]["sealed"],
                target_eph_priv_b64=c.target_eph_store[fresh_pub],
                route_id=s["payload"]["route_id"],
                inner_event_type=s["payload"]["inner_event_type"],
            )
        )["post_id"]
        for s in routed[20:]
    )
    assert retransmitted == sorted(f"p{i}" for i in range(20))
    assert all(
        a.handler._pending_routed[s["payload"]["route_id"]].is_retry
        for s in routed[20:]
    )


_DEFER_MSG = "no route on rediscovery; deferring one retransmit of"
_GIVE_UP_MSG = "giving up"


def _short_deferral() -> Any:
    """Shrink the deferred-retransmit wait so a test can await the task
    without a real multi-second sleep."""
    return patch.object(routed_envelope_mod, "_DEFERRED_RETRANSMIT_DELAY_S", 0.05)


async def _await_deferred(a: _Node, route_id: str) -> None:
    task = a.handler._deferred_retransmits[route_id]
    await task
    await _settle()


def _cancel_deferred(*nodes: _Node) -> None:
    for node in nodes:
        for task in list(node.handler._deferred_retransmits.values()):
            task.cancel()


async def test_route_stale_at_origin_no_route_on_rediscovery_defers_one_retransmit(
    caplog,
):
    """GAP 1 — rediscovery came back empty (the target is still booting).
    The origin must NOT give up: it keeps the retransmit intent alive once
    more, schedules a single bounded re-attempt, and says so at INFO. The
    pending record stays popped — a replayed nack finds nothing."""
    a, b, c, rs = _origin_with_route_service(discovery=None)
    path = [a.instance_id, b.instance_id, c.instance_id]
    with caplog.at_level(logging.DEBUG, logger=_RS_LOGGER):
        route_id, _dead, _ = await _send_under_dead_key(
            a, path, pin=c.fed.own_identity_pk.hex()
        )
        await _settle()
    try:
        assert rs.invalidated == [c.instance_id]
        assert rs.discover_calls == [c.instance_id]
        assert len(_routed_sends(a)) == 1
        assert route_id not in a.handler._pending_routed
        assert route_id in a.handler._deferred_retransmits
        assert not a.handler._deferred_retransmits[route_id].done()
        infos = [r for r in caplog.records if r.levelno == logging.INFO]
        assert any(
            _DEFER_MSG in r.message
            and route_id[:8] in r.message
            and "space_post_created" in r.message
            and f"by {_DEFERRED_RETRANSMIT_DELAY_S:.1f}s" in r.message
            for r in infos
        )
        assert not any(_GIVE_UP_MSG in r.message for r in infos)
        assert not any(r.levelno >= logging.WARNING for r in caplog.records)
    finally:
        _cancel_deferred(a)


async def test_deferred_retransmit_waits_out_the_negative_cooldown():
    """The re-attempt is scheduled past the discovery service's negative
    cooldown (else ``discover_route`` would return ``None`` without even
    probing) plus the fixed margin — never before."""
    a, b, c, rs = _origin_with_route_service(discovery=None)
    path = [a.instance_id, b.instance_id, c.instance_id]
    rs.cooldown = 12.5
    route_id, _dead, _ = await _send_under_dead_key(
        a, path, pin=c.fed.own_identity_pk.hex()
    )
    await _settle()
    try:
        assert a.handler._deferred_retransmit_delay_s(
            c.instance_id,
            rs,  # type: ignore[arg-type]
        ) == (12.5 + _DEFERRED_RETRANSMIT_DELAY_S)
        rs.cooldown = 0.0
        assert a.handler._deferred_retransmit_delay_s(
            c.instance_id,
            rs,  # type: ignore[arg-type]
        ) == (_DEFERRED_RETRANSMIT_DELAY_S)
        assert route_id in a.handler._deferred_retransmits
    finally:
        _cancel_deferred(a)


async def test_deferred_retransmit_uses_a_late_route_found_with_zero_floods(caplog):
    """GAP 1 regression, on the REAL discovery service: the rediscovery
    flood finds nothing (target mid-boot), the target's late ROUTE_FOUND is
    cached afterwards (the ``_origin_requests`` rescue path), and the
    deferred attempt retransmits the identical inner as ``is_retry`` over
    that cached route — one flood in total, none for the re-attempt."""
    a, b, c = _build_identity_chain(3)
    path = [a.instance_id, b.instance_id, c.instance_id]
    rs = RouteDiscoveryService(
        federation_service=a.fed,  # type: ignore[arg-type]
        federation_repo=a.repo,  # type: ignore[arg-type]
    )
    a.handler.attach_route_service(rs)
    flood = AsyncMock(return_value=None)
    with (
        patch.object(RouteDiscoveryService, "_flood_discover", flood),
        # The real service arms a 30 s negative cooldown after an empty
        # flood; zero it so the deferred wait is the fixed margin alone.
        patch("socialhome.federation.route_discovery.ROUTE_NEGATIVE_COOLDOWN_S", 0.0),
        _short_deferral(),
        caplog.at_level(logging.DEBUG, logger=_RS_LOGGER),
    ):
        # The origin's cache holds the route it sealed under (the key the
        # target has since lost) — as in the field, so the nack invalidates.
        _dead_priv, dead_pub = routed_crypto.generate_ephemeral_keypair()
        rs._cache_route(
            target_instance_id=c.instance_id,
            path=list(path),
            target_eph_pk=dead_pub,
            target_identity_pk=c.fed.own_identity_pk.hex(),
            anchored_at=time.monotonic(),
        )
        payload = {"post_id": "p1", "n": 1}
        route_id = await a.handler.send_routed(
            path=path,
            target_eph_pk_b64=dead_pub,
            inner_event_type=FederationEventType.SPACE_POST_CREATED,
            inner_payload=payload,
            target_identity_pk=c.fed.own_identity_pk.hex(),
        )
        await _settle()
        assert flood.await_count == 1
        assert rs.cached_target_identity_pk(c.instance_id) is None, "invalidated"
        assert len(_routed_sends(a)) == 1
        assert route_id in a.handler._deferred_retransmits
        # Late ROUTE_FOUND lands while the deferral is pending.
        fresh_pub = _mint_target_eph(c)
        rs._cache_route(
            target_instance_id=c.instance_id,
            path=list(path),
            target_eph_pk=fresh_pub,
            target_identity_pk=c.fed.own_identity_pk.hex(),
            anchored_at=time.monotonic(),
        )
        await _await_deferred(a, route_id)
    assert flood.await_count == 1, "the deferred attempt must be a cache hit"
    routed = _routed_sends(a)
    assert len(routed) == 2, "expected the original + exactly one retransmit"
    new_route_id = routed[1]["payload"]["route_id"]
    assert new_route_id != route_id
    assert routed[1]["payload"]["path"] == path
    assert routed[1]["payload"]["sealed"]["target_eph_pk"] == fresh_pub
    assert [e.payload for e in c.dispatched] == [payload]
    assert c.dispatched[0].routed_route_id == new_route_id
    retry = a.handler._pending_routed[new_route_id]
    assert retry.is_retry is True
    # The retransmit keeps nothing: a nack for it gives up.
    assert retry.inner_payload_json is None
    assert retry.target_identity_pk == c.fed.own_identity_pk.hex()
    assert a.handler._deferred_retransmits == {}
    infos = [r for r in caplog.records if r.levelno == logging.INFO]
    assert any(_DEFER_MSG in r.message and route_id[:8] in r.message for r in infos)
    # Pin the exact substrings the demo harness greps: the variant-agnostic
    # success core plus the deferred-attempt suffix.
    assert any(
        _RETRANSMIT_MSG in r.message
        and _HARNESS_RECOVERED_MSG in r.message
        and r.message.endswith(_DEFERRED_SUFFIX)
        and route_id[:8] in r.message
        and new_route_id[:8] in r.message
        for r in infos
    )
    assert not any(r.levelno >= logging.WARNING for r in caplog.records)


async def test_deferred_retransmit_that_finds_no_route_gives_up_for_good(caplog):
    """The deferred attempt is the LAST one: no route on the second look →
    INFO giving up, nothing sent, no third attempt scheduled."""
    a, b, c, rs = _origin_with_route_service(discovery=None)
    path = [a.instance_id, b.instance_id, c.instance_id]
    with _short_deferral(), caplog.at_level(logging.DEBUG, logger=_RS_LOGGER):
        route_id, _dead, _ = await _send_under_dead_key(
            a, path, pin=c.fed.own_identity_pk.hex()
        )
        await _settle()
        await _await_deferred(a, route_id)
    assert rs.discover_calls == [c.instance_id, c.instance_id]
    assert len(_routed_sends(a)) == 1
    assert a.handler._deferred_retransmits == {}
    assert route_id not in a.handler._pending_routed
    infos = [r for r in caplog.records if r.levelno == logging.INFO]
    # ``still no route`` / ``on the deferred attempt; giving up`` are what
    # the demo harness tells the operator to grep for.
    assert any(
        _GIVE_UP_MSG in r.message
        and "still no route to" in r.message
        and "on the deferred attempt; giving up" in r.message
        and route_id[:8] in r.message
        and "space_post_created" in r.message
        for r in infos
    )
    assert not any(r.levelno >= logging.WARNING for r in caplog.records)


async def test_nack_for_the_deferred_retransmit_does_not_retransmit_again(caplog):
    """The deferred retransmit is ``is_retry``: when IT is nacked too the
    origin invalidates and stops — no third send, no second deferral."""
    a, b, c, rs = _origin_with_route_service(discovery=None)
    path = [a.instance_id, b.instance_id, c.instance_id]
    with _short_deferral(), caplog.at_level(logging.DEBUG, logger=_RS_LOGGER):
        route_id, _dead, _ = await _send_under_dead_key(
            a, path, pin=c.fed.own_identity_pk.hex()
        )
        await _settle()
        # A route appears — but under a key the target does not hold either,
        # so the deferred retransmit gets nacked as well.
        _priv2, dead_pub_2 = routed_crypto.generate_ephemeral_keypair()
        rs.discovery = (list(path), dead_pub_2)
        await _await_deferred(a, route_id)
        await _settle()
    routed = _routed_sends(a)
    assert len(routed) == 2, "original + the one deferred retransmit, nothing more"
    retry_route_id = routed[1]["payload"]["route_id"]
    assert rs.discover_calls == [c.instance_id, c.instance_id]
    assert rs.invalidate_eph_calls[-1] == (c.instance_id, dead_pub_2)
    assert retry_route_id not in a.handler._pending_routed
    assert a.handler._deferred_retransmits == {}
    assert c.dispatched == []
    infos = [r for r in caplog.records if r.levelno == logging.INFO]
    assert any(
        "retry also nacked" in r.message and retry_route_id[:8] in r.message
        for r in infos
    )
    assert not any(r.levelno >= logging.WARNING for r in caplog.records)


async def test_deferred_retransmit_is_scheduled_at_most_once_per_route_id():
    """Guard: entering the deferral path twice for one original route_id
    keeps the first task and schedules nothing new."""
    a, b, c, rs = _origin_with_route_service(discovery=None)
    path = [a.instance_id, b.instance_id, c.instance_id]
    a.fed.peers.clear()
    route_id, _dead, _ = await _send_under_dead_key(
        a, path, pin=c.fed.own_identity_pk.hex()
    )
    pending = a.handler._pending_routed.pop(route_id)
    try:
        a.handler._schedule_deferred_retransmit(
            route_id=route_id,
            pending=pending,
            route_service=rs,  # type: ignore[arg-type]
            state="invalidated",
            reason="no route on rediscovery",
        )
        first = a.handler._deferred_retransmits[route_id]
        a.handler._schedule_deferred_retransmit(
            route_id=route_id,
            pending=pending,
            route_service=rs,  # type: ignore[arg-type]
            state="invalidated",
            reason="no route on rediscovery",
        )
        assert list(a.handler._deferred_retransmits) == [route_id]
        assert a.handler._deferred_retransmits[route_id] is first
        assert not first.done()
    finally:
        _cancel_deferred(a)


# ── stop(): app-cleanup lifecycle for the deferred tasks ───────────────────


async def _two_pending_deferrals(
    a: _Node, b: _Node, c: _Node
) -> tuple[list[str], list[asyncio.Task[None]]]:
    """Two sends under dead keys, both nacked into an empty rediscovery →
    two live deferred tasks (one per route_id)."""
    path = [a.instance_id, b.instance_id, c.instance_id]
    pin = c.fed.own_identity_pk.hex()
    r1, _d1, _ = await _send_under_dead_key(a, path, pin=pin)
    r2, _d2, _ = await _send_under_dead_key(
        a, path, payload={"post_id": "p2", "n": 2}, pin=pin
    )
    await _settle()
    assert set(a.handler._deferred_retransmits) == {r1, r2}
    tasks = [a.handler._deferred_retransmits[r] for r in (r1, r2)]
    assert not any(t.done() for t in tasks)
    return [r1, r2], tasks


async def test_stop_cancels_every_pending_deferred_retransmit(caplog):
    """App cleanup awaits ``stop()``: both parked tasks are cancelled and
    awaited (they end ``cancelled()``, not as WARNING-logged failures), the
    slot map is empty afterwards and nothing was retransmitted."""
    a, b, c, _rs = _origin_with_route_service(discovery=None)
    with caplog.at_level(logging.DEBUG, logger=_RS_LOGGER):
        _ids, tasks = await _two_pending_deferrals(a, b, c)
        await a.handler.stop()
    assert all(t.done() and t.cancelled() for t in tasks)
    assert a.handler._deferred_retransmits == {}
    assert len(_routed_sends(a)) == 2, "only the two originals, no retransmit"
    assert not any(r.levelno >= logging.WARNING for r in caplog.records)
    assert any(
        r.levelno == logging.DEBUG and "cancelled 2" in r.message
        for r in caplog.records
    )


async def test_stop_twice_is_a_noop():
    """A second ``stop()`` after the first drained everything is a no-op."""
    a, b, c, _rs = _origin_with_route_service(discovery=None)
    _ids, tasks = await _two_pending_deferrals(a, b, c)
    await a.handler.stop()
    await a.handler.stop()
    assert a.handler._deferred_retransmits == {}
    assert all(t.cancelled() for t in tasks)


async def test_stop_with_nothing_pending_is_a_noop(caplog):
    a, _b, _c, _rs = _origin_with_route_service(discovery=None)
    with caplog.at_level(logging.DEBUG, logger=_RS_LOGGER):
        await a.handler.stop()
    assert a.handler._deferred_retransmits == {}
    assert not any("cancelled" in r.message for r in caplog.records)


async def test_stop_leaves_an_already_completed_deferral_alone():
    """A deferred task that ran to completion before ``stop()`` is neither
    cancelled nor re-run; ``stop()`` only touches live tasks."""
    a, b, c, rs = _origin_with_route_service(discovery=None)
    path = [a.instance_id, b.instance_id, c.instance_id]
    with _short_deferral():
        route_id, _dead, _ = await _send_under_dead_key(
            a, path, pin=c.fed.own_identity_pk.hex()
        )
        await _settle()
        task = a.handler._deferred_retransmits[route_id]
        await _await_deferred(a, route_id)
    assert task.done() and not task.cancelled()
    discover_calls_before = list(rs.discover_calls)
    await a.handler.stop()
    assert task.done() and not task.cancelled()
    assert rs.discover_calls == discover_calls_before
    assert a.handler._deferred_retransmits == {}


async def test_run_deferred_retransmit_lets_cancellation_through(caplog):
    """Cancelling a parked deferred task must surface as ``CancelledError``
    to whoever awaits it — the fail-soft ``except`` in the task body must
    not swallow it (else ``stop()`` would await a task that quietly runs
    its retransmit anyway) and must not log it as a WARNING failure."""
    a, b, c, rs = _origin_with_route_service(discovery=None)
    path = [a.instance_id, b.instance_id, c.instance_id]
    with caplog.at_level(logging.DEBUG, logger=_RS_LOGGER):
        route_id, _dead, _ = await _send_under_dead_key(
            a, path, pin=c.fed.own_identity_pk.hex()
        )
        await _settle()
        task = a.handler._deferred_retransmits[route_id]
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        await _settle()
    assert task.cancelled()
    # The done-callback popped its own slot; no second discovery ran.
    assert route_id not in a.handler._deferred_retransmits
    assert rs.discover_calls == [c.instance_id]
    assert len(_routed_sends(a)) == 1
    assert not any(r.levelno >= logging.WARNING for r in caplog.records)


async def test_deferred_retransmit_failure_is_a_warning_not_a_crash(caplog):
    """A transport failure inside the deferred task is logged (with the
    traceback) and the task ends cleanly — never an unhandled exception."""
    a, b, c, rs = _origin_with_route_service(discovery=None)
    path = [a.instance_id, b.instance_id, c.instance_id]
    with _short_deferral(), caplog.at_level(logging.DEBUG, logger=_RS_LOGGER):
        route_id, _dead, _ = await _send_under_dead_key(
            a, path, pin=c.fed.own_identity_pk.hex()
        )
        await _settle()
        rs.discovery = (list(path), _mint_target_eph(c))

        async def _boom(**_kw: Any) -> None:
            raise RuntimeError("transport down")

        with patch.object(a.fed, "send_event", _boom):
            await _await_deferred(a, route_id)
    assert a.handler._deferred_retransmits == {}
    assert any(
        r.levelno == logging.WARNING
        and "deferred retransmit" in r.message
        and route_id[:8] in r.message
        and r.exc_info is not None
        for r in caplog.records
    )


# ── GAP 2: the pending window is the route-cache window, not the eph TTL ──


def test_pending_routed_ttl_tracks_the_route_cache_ttl():
    """The origin can be sealing under a stale key for as long as its
    route cache lives — so that is how long it must remember what it sent.
    The nack dedup window must cover the whole pending window."""
    assert _PENDING_ROUTED_TTL_S == ROUTE_CACHE_TTL_S
    assert _PENDING_ROUTED_TTL_S > _DEFAULT_EPH_TTL_S
    assert _SEEN_NACKS_TTL_S >= _PENDING_ROUTED_TTL_S


async def test_route_stale_at_origin_honours_a_nack_long_after_the_eph_window(
    caplog,
):
    """A target down for ~100 s has the relay's durable outbox redeliver
    the stale-sealed envelope well past the 60 s eph TTL; its nack must
    still find the pending record (inside the route-cache window) — while
    the origin's own ephemeral state keeps its 60 s TTL."""
    a, b, c, rs = _origin_with_route_service()
    path = [a.instance_id, b.instance_id, c.instance_id]
    a.fed.peers.clear()
    fresh_pub = _mint_target_eph(c)
    rs.discovery = (list(path), fresh_pub)
    t0 = time.monotonic()
    route_id, dead_pub, _ = await _send_under_dead_key(
        a, path, pin=c.fed.own_identity_pk.hex()
    )
    pending = a.handler._pending_routed[route_id]
    assert pending.expires_at == pytest.approx(t0 + _PENDING_ROUTED_TTL_S, abs=0.5)
    assert a.handler._origin_eph_state[route_id][2] == pytest.approx(
        t0 + _DEFAULT_EPH_TTL_S, abs=0.5
    )
    late = 100.0
    assert _DEFAULT_EPH_TTL_S < late < _PENDING_ROUTED_TTL_S
    nack = _origin_nack(target=c, path=path, route_id=route_id, stale_pub=dead_pub)
    with (
        patch.object(
            routed_envelope_mod, "time", SimpleNamespace(monotonic=lambda: t0 + late)
        ),
        caplog.at_level(logging.DEBUG, logger=_RS_LOGGER),
    ):
        await _deliver_to_origin(a, nack)
    assert rs.invalidated == [c.instance_id]
    assert len(_routed_sends(a)) == 2
    assert a.handler._seen_nacks[route_id] == pytest.approx(
        t0 + late + _SEEN_NACKS_TTL_S, abs=0.5
    )
    assert not any(r.levelno >= logging.WARNING for r in caplog.records)


async def test_route_stale_at_origin_nack_after_the_pending_window_is_dropped(
    caplog,
):
    a, b, c, rs = _origin_with_route_service()
    path = [a.instance_id, b.instance_id, c.instance_id]
    a.fed.peers.clear()
    rs.discovery = (list(path), _mint_target_eph(c))
    t0 = time.monotonic()
    route_id, dead_pub, _ = await _send_under_dead_key(
        a, path, pin=c.fed.own_identity_pk.hex()
    )
    nack = _origin_nack(target=c, path=path, route_id=route_id, stale_pub=dead_pub)
    with (
        patch.object(
            routed_envelope_mod,
            "time",
            SimpleNamespace(monotonic=lambda: t0 + _PENDING_ROUTED_TTL_S + 1.0),
        ),
        caplog.at_level(logging.DEBUG, logger=_RS_LOGGER),
    ):
        await _deliver_to_origin(a, nack)
    assert rs.invalidated == []
    assert rs.discover_calls == []
    assert len(_routed_sends(a)) == 1
    assert a.handler._deferred_retransmits == {}
    assert any(
        r.levelno == logging.DEBUG and "no pending routed send" in r.message
        for r in caplog.records
    )


async def test_route_stale_at_origin_without_route_service_logs_and_returns(caplog):
    """Verified nack but ``attach_route_service`` never ran: the pending
    entry is consumed, nothing is invalidated or re-sent, nothing raises."""
    a, b, c = _build_identity_chain(3)
    path = [a.instance_id, b.instance_id, c.instance_id]
    with caplog.at_level(logging.DEBUG, logger=_RS_LOGGER):
        route_id, _dead, _ = await _send_under_dead_key(
            a, path, pin=c.fed.own_identity_pk.hex()
        )
        await _settle()
    assert len(_routed_sends(a)) == 1
    assert route_id not in a.handler._pending_routed
    assert any(
        r.levelno == logging.INFO and "no route service" in r.message
        for r in caplog.records
    )
    assert not any(r.levelno >= logging.WARNING for r in caplog.records)


async def test_route_stale_at_origin_retransmit_failure_is_a_warning(caplog):
    """A transport failure on the retransmit is the ONE warning-worthy
    outcome — logged with the traceback, never raised into the dispatcher."""
    a, b, c, rs = _origin_with_route_service()
    path = [a.instance_id, b.instance_id, c.instance_id]
    a.fed.peers.clear()
    rs.discovery = (list(path), _mint_target_eph(c))
    route_id, dead_pub, _ = await _send_under_dead_key(
        a, path, pin=c.fed.own_identity_pk.hex()
    )

    async def _boom(**_kw: Any) -> None:
        raise RuntimeError("transport down")

    nack = _origin_nack(target=c, path=path, route_id=route_id, stale_pub=dead_pub)
    with (
        patch.object(a.fed, "send_event", _boom),
        caplog.at_level(logging.DEBUG, logger=_RS_LOGGER),
    ):
        await _deliver_to_origin(a, nack)
    try:
        assert rs.invalidated == [c.instance_id]
        assert any(
            r.levelno == logging.WARNING
            and "retransmit" in r.message
            and r.exc_info is not None
            for r in caplog.records
        )
        # A transient failure earns the same single deferred attempt as an
        # empty rediscovery — the intent is not dropped on the floor.
        assert route_id in a.handler._deferred_retransmits
        assert any(
            r.levelno == logging.INFO
            and "rediscover/retransmit failed; deferring one retransmit of" in r.message
            and route_id[:8] in r.message
            for r in caplog.records
        )
    finally:
        _cancel_deferred(a)


def test_pending_routed_is_pruned_by_expiry_and_capped():
    a, *_ = _build_identity_chain(1)
    h = a.handler
    now = time.monotonic()

    def _entry(expires_at: float):
        return dataclasses.replace(_pending_template(), expires_at=expires_at)

    h._pending_routed["old"] = _entry(now - 1.0)
    for i in range(_MAX_PENDING_ROUTED + 5):
        h._pending_routed[f"r{i}"] = _entry(now + 10.0 + i)
    h._prune_expired(now)
    assert "old" not in h._pending_routed
    assert len(h._pending_routed) == _MAX_PENDING_ROUTED
    # Oldest-by-expiry evicted first: the 5 lowest indices are gone.
    assert "r0" not in h._pending_routed and "r4" not in h._pending_routed
    assert f"r{_MAX_PENDING_ROUTED + 4}" in h._pending_routed


def _pending_template() -> _PendingRouted:
    return _PendingRouted(
        target_instance_id="t",
        target_identity_pk="",
        target_eph_pk="",
        inner_event_type=FederationEventType.SPACE_POST_CREATED,
        inner_payload_json=b"{}",
        is_retry=False,
        expires_at=0.0,
    )


async def test_route_stale_at_origin_empty_pin_rejects_pk_deriving_elsewhere(caplog):
    """Empty pin + a pk that derives to a different instance than the one we
    sent to (direct call: the relay step would normally shed this via
    ``path[-1]``) — the fallback derive binding is against OUR record."""
    a, b, c, rs = _origin_with_route_service()
    path = [a.instance_id, b.instance_id, c.instance_id]
    a.fed.peers.clear()
    route_id, dead_pub, _ = await _send_under_dead_key(a, path, pin=None)
    other = generate_identity_keypair()
    nack = _origin_nack(target=c, path=path, route_id=route_id, stale_pub=dead_pub)
    with caplog.at_level(logging.DEBUG, logger=_RS_LOGGER):
        await a.handler._on_route_stale_at_origin(
            event=_nack_event(
                nack, from_instance=b.instance_id, to_instance=a.instance_id
            ),
            route_id=route_id,
            path=path,
            target_identity_pk=other.public_key.hex(),
            stale_eph_pk=dead_pub,
            sig=nack["sig"],
            sig_suite=nack["sig_suite"],
        )
    assert rs.invalidated == []
    assert route_id in a.handler._pending_routed
    assert any("not our target" in r.message for r in caplog.records)


async def test_route_stale_at_origin_matching_but_malformed_pin_is_dropped(caplog):
    """Defensive: a pin that matches the carried pk but is not valid hex
    cannot be verified — ``ValueError`` from decode is a drop, not a raise."""
    a, b, c, rs = _origin_with_route_service()
    path = [a.instance_id, b.instance_id, c.instance_id]
    a.fed.peers.clear()
    route_id, dead_pub, _ = await _send_under_dead_key(a, path, pin="zz")
    nack = _origin_nack(target=c, path=path, route_id=route_id, stale_pub=dead_pub)
    with caplog.at_level(logging.DEBUG, logger=_RS_LOGGER):
        await a.handler._on_route_stale_at_origin(
            event=_nack_event(
                nack, from_instance=b.instance_id, to_instance=a.instance_id
            ),
            route_id=route_id,
            path=path,
            target_identity_pk="zz",
            stale_eph_pk=dead_pub,
            sig=nack["sig"],
            sig_suite=nack["sig_suite"],
        )
    assert rs.invalidated == []
    assert route_id in a.handler._pending_routed
    assert any("malformed target_identity_pk" in r.message for r in caplog.records)


# ── Adversarial-review regressions: eph binding, growth-path prune, ─────
# ── retained wire bytes, delivery-result logging ────────────────────────


async def test_route_stale_at_origin_eph_not_sealed_under_is_dropped(caplog):
    """Signing-oracle shape (I-1): an on-path relay swaps
    ``sealed.target_eph_pk`` for garbage P', the target (holding no priv for
    P') genuinely signs a nack over ``(route_id, P')``. The origin must
    refuse it BEFORE the signature check — it never sealed under P' for this
    route_id — so a live route is not torn down, nothing is rediscovered or
    retransmitted, and the pending record survives for the real nack."""
    a, b, c, rs = _origin_with_route_service()
    path = [a.instance_id, b.instance_id, c.instance_id]
    rs.discovery = (list(path), _mint_target_eph(c))
    a.fed.peers.clear()  # hand-craft the nack; nothing is delivered
    live_pub = _mint_target_eph(c)
    route_id = await a.handler.send_routed(
        path=path,
        target_eph_pk_b64=live_pub,
        inner_event_type=FederationEventType.SPACE_POST_CREATED,
        inner_payload={"post_id": "p1"},
        target_identity_pk=c.fed.own_identity_pk.hex(),
    )
    _p, unrelated_pub = routed_crypto.generate_ephemeral_keypair()
    nack = _origin_nack(target=c, path=path, route_id=route_id, stale_pub=unrelated_pub)
    # Genuinely signed by the target over the substituted key…
    assert routed_crypto.verify_route_stale(
        identity_pk=c.fed.own_identity_pk,
        route_id=route_id,
        stale_eph_pk_b64=unrelated_pub,
        sig_b64=nack["sig"],
        sig_suite=nack["sig_suite"],
    )
    with caplog.at_level(logging.DEBUG, logger=_RS_LOGGER):
        await _deliver_to_origin(a, nack)
    # …and still worthless to the relay.
    assert rs.invalidated == []
    assert rs.invalidate_eph_calls == []
    assert rs.discover_calls == []
    assert len(_routed_sends(a)) == 1
    assert route_id in a.handler._pending_routed
    assert any(
        r.levelno == logging.DEBUG
        and route_id[:8] in r.message
        and "never sealed under" in r.message
        for r in caplog.records
    )
    assert not any(r.levelno >= logging.INFO for r in caplog.records)


async def test_route_stale_at_origin_late_nack_after_rebuild_retransmits_without_invalidating(
    caplog,
):
    """The route was already rebuilt under a fresh key (a sibling nack got
    there first). A late genuine nack for the OLD key must not evict the
    fresh route — ``invalidate_if_eph`` says no — but the lost envelope is
    still retransmitted over the (cache-hit) fresh route."""
    a, b, c, rs = _origin_with_route_service()
    path = [a.instance_id, b.instance_id, c.instance_id]
    fresh_pub = _mint_target_eph(c)
    rs.discovery = (list(path), fresh_pub)
    rs.live_eph = fresh_pub  # cache already points at the fresh key
    with caplog.at_level(logging.DEBUG, logger=_RS_LOGGER):
        route_id, dead_pub, payload = await _send_under_dead_key(
            a, path, pin=c.fed.own_identity_pk.hex()
        )
        await _settle()
    assert rs.invalidate_eph_calls == [(c.instance_id, dead_pub)]
    assert rs.invalidated == []
    assert rs.discover_calls == [c.instance_id]
    routed = _routed_sends(a)
    assert len(routed) == 2
    assert routed[1]["payload"]["sealed"]["target_eph_pk"] == fresh_pub
    assert [e.payload for e in c.dispatched] == [payload]
    assert route_id not in a.handler._pending_routed
    infos = [r for r in caplog.records if r.levelno == logging.INFO]
    assert any(
        "already rebuilt" in r.message and route_id[:8] in r.message for r in infos
    )
    assert not any(_RETRANSMIT_MSG in r.message for r in infos)
    assert not any(r.levelno >= logging.WARNING for r in caplog.records)


async def test_route_stale_at_origin_sequential_nacks_flood_once():
    """Five envelopes sealed under P_old; the target restarts (its eph
    state wiped); the five genuine nacks arrive one AFTER another. Nack 1
    floods and caches P_new; nacks 2..5 must find the fresh route still
    cached (their stale key is not what the cache points at) → exactly one
    flood, five retransmits, every retransmit sealed under P_new."""
    a, b, c = _build_identity_chain(3)
    path = [a.instance_id, b.instance_id, c.instance_id]
    a.fed.peers.clear()
    rs = RouteDiscoveryService(
        federation_service=a.fed,  # type: ignore[arg-type]
        federation_repo=a.repo,  # type: ignore[arg-type]
    )
    a.handler.attach_route_service(rs)
    _old_priv, old_pub = routed_crypto.generate_ephemeral_keypair()
    sent: list[str] = []
    for i in range(5):
        sent.append(
            await a.handler.send_routed(
                path=path,
                target_eph_pk_b64=old_pub,
                inner_event_type=FederationEventType.SPACE_POST_CREATED,
                inner_payload={"post_id": f"p{i}"},
                target_identity_pk=c.fed.own_identity_pk.hex(),
            )
        )
    # Target restarts: fresh eph, old private half gone.
    c.target_eph_store.clear()
    fresh_pub = _mint_target_eph(c)
    flood = _caching_flood(
        rs, path=path, fresh_pub=fresh_pub, identity_pk=c.fed.own_identity_pk.hex()
    )
    with patch.object(RouteDiscoveryService, "_flood_discover", flood):
        for route_id in sent:
            await _deliver_to_origin(
                a,
                _origin_nack(target=c, path=path, route_id=route_id, stale_pub=old_pub),
            )
            assert rs.cached_target_identity_pk(c.instance_id) is not None, (
                "a later nack evicted the freshly rebuilt route"
            )
    assert flood.await_count == 1, f"{flood.await_count} floods for 5 sequential nacks"
    routed = _routed_sends(a)
    assert len(routed) == 10  # 5 originals + exactly one retransmit each
    assert all(s["payload"]["sealed"]["target_eph_pk"] == fresh_pub for s in routed[5:])
    retransmitted = sorted(
        json.loads(
            routed_crypto.unseal_inner_payload(
                sealed=s["payload"]["sealed"],
                target_eph_priv_b64=c.target_eph_store[fresh_pub],
                route_id=s["payload"]["route_id"],
                inner_event_type=s["payload"]["inner_event_type"],
            )
        )["post_id"]
        for s in routed[5:]
    )
    assert retransmitted == [f"p{i}" for i in range(5)]
    assert all(route_id not in a.handler._pending_routed for route_id in sent)


async def test_send_routed_prunes_pending_on_the_growth_path():
    """M-1: a household sending many routed events to a down target with no
    inbound routed traffic must not grow ``_pending_routed`` unbounded —
    ``send_routed`` itself reaps expired entries and enforces the cap. The
    prune runs BEFORE the new record is inserted (so the send in flight is
    never the entry evicted), hence at rest the dict holds at most the cap
    plus that one live send."""
    a, b, c = _build_identity_chain(3)
    path = [a.instance_id, b.instance_id, c.instance_id]
    a.fed.peers.clear()
    h = a.handler
    now = time.monotonic()
    h._pending_routed["expired"] = dataclasses.replace(
        _pending_template(), expires_at=now - 1.0
    )
    for i in range(_MAX_PENDING_ROUTED + 5):
        h._pending_routed[f"r{i}"] = dataclasses.replace(
            _pending_template(), expires_at=now + 10.0 + i
        )
    new_ids: list[str] = []
    for _ in range(3):
        new_ids.append((await _send_under_dead_key(a, path))[0])
        assert len(h._pending_routed) <= _MAX_PENDING_ROUTED + 1
    assert "expired" not in h._pending_routed
    # The live sends (latest expiry) survive; the oldest seeded ones went.
    assert all(rid in h._pending_routed for rid in new_ids)
    assert "r0" not in h._pending_routed


async def test_send_routed_retains_the_measured_wire_bytes_not_the_callers_dict():
    """M-2: mutating a nested structure in the caller's dict after
    ``send_routed`` must not change what a nack retransmits — the retained
    form is the exact compact JSON that was measured and sealed."""
    a, b, c, rs = _origin_with_route_service()
    path = [a.instance_id, b.instance_id, c.instance_id]
    fresh_pub = _mint_target_eph(c)
    rs.discovery = (list(path), fresh_pub)
    a.fed.peers.clear()
    payload: dict[str, Any] = {"post_id": "p1", "tags": ["a"], "meta": {"n": 1}}
    original = json.loads(json.dumps(payload))
    route_id, dead_pub, _ = await _send_under_dead_key(
        a, path, payload=payload, pin=c.fed.own_identity_pk.hex()
    )
    payload["tags"].append("x" * _MAX_RETAINED_INNER_BYTES)  # would exceed the cap
    payload["meta"]["n"] = 2
    await _deliver_to_origin(
        a, _origin_nack(target=c, path=path, route_id=route_id, stale_pub=dead_pub)
    )
    routed = _routed_sends(a)
    assert len(routed) == 2
    carried = json.loads(
        routed_crypto.unseal_inner_payload(
            sealed=routed[1]["payload"]["sealed"],
            target_eph_priv_b64=c.target_eph_store[fresh_pub],
            route_id=routed[1]["payload"]["route_id"],
            inner_event_type=routed[1]["payload"]["inner_event_type"],
        )
    )
    assert carried == original


async def test_missing_target_eph_priv_nack_not_delivered_is_a_warning(caplog):
    """N-1: ``send_event`` reports failure via ``DeliveryResult(ok=False)``
    rather than raising. A nack that never left is the pre-v_28 silent
    drop — WARNING, and no "nacked to" success INFO."""
    a, b, c = _build_identity_chain(3)
    path = [a.instance_id, b.instance_id, c.instance_id]
    _dead_priv, dead_pub = routed_crypto.generate_ephemeral_keypair()
    route_id = "r-stale-notok"
    ev = _routed_at_target(
        path=path, route_id=route_id, sealed=_seal_for_dead_target(route_id, dead_pub)
    )
    failed = AsyncMock(
        return_value=DeliveryResult(
            instance_id=b.instance_id, ok=False, error="unreachable"
        )
    )
    with (
        patch.object(c.fed, "send_event", failed),
        caplog.at_level(logging.DEBUG, logger=_RS_LOGGER),
    ):
        await c.handler._on_routed(ev)
    assert failed.await_count == 1
    route_recs = [r for r in caplog.records if route_id[:8] in r.message]
    assert any(
        r.levelno == logging.WARNING
        and "SPACE_ROUTE_STALE" in r.message
        and "not delivered" in r.message
        and b.instance_id in r.message
        for r in route_recs
    )
    assert not any(
        r.levelno == logging.INFO and "nacked to" in r.message for r in route_recs
    )


async def test_route_stale_relay_forward_not_delivered_is_a_warning(caplog):
    """N-1 (relay leg): a forward the transport rejected with ``ok=False``
    is logged at WARNING, not swallowed."""
    a, b, c = _build_identity_chain(3)
    path = [a.instance_id, b.instance_id, c.instance_id]
    nack = _signed_nack(target=c, path=path, route_id="0f" * 16, stale_pub="p")
    failed = AsyncMock(
        return_value=DeliveryResult(
            instance_id=a.instance_id, ok=False, error="unreachable"
        )
    )
    with (
        patch.object(b.fed, "send_event", failed),
        caplog.at_level(logging.DEBUG, logger=_RS_LOGGER),
    ):
        await b.handler._on_route_stale(
            _nack_event(nack, from_instance=c.instance_id, to_instance=b.instance_id)
        )
        await _settle()
    assert failed.await_count == 1
    assert any(
        r.levelno == logging.WARNING
        and "SPACE_ROUTE_STALE" in r.message
        and "not delivered" in r.message
        and a.instance_id in r.message
        for r in caplog.records
    )


async def test_route_stale_at_origin_survives_a_raising_invalidate(caplog):
    """``invalidate_if_eph`` raising inside the origin's ``try`` must land in
    the fail-soft ``except`` branch — a WARNING with the traceback and one
    deferred retransmit — never an ``UnboundLocalError`` because ``state``
    was first bound *after* that await. Regression for the final review's
    M-1: the docstring promises "never raises" and this is the one path
    where that used to be untrue."""
    a, b, c, rs = _origin_with_route_service(discovery=None)
    path = [a.instance_id, b.instance_id, c.instance_id]

    async def _boom(*_a: Any, **_kw: Any) -> bool:
        raise RuntimeError("route service down")

    rs.invalidate_if_eph = _boom  # type: ignore[method-assign]
    try:
        with _short_deferral(), caplog.at_level(logging.DEBUG, logger=_RS_LOGGER):
            route_id, _dead, _ = await _send_under_dead_key(
                a, path, pin=c.fed.own_identity_pk.hex()
            )
            await _settle()
        # The except branch ran (no UnboundLocalError), logged with traceback,
        # and still scheduled the single deferred attempt.
        assert any(
            r.levelno == logging.WARNING
            and route_id[:8] in r.message
            and r.exc_info is not None
            for r in caplog.records
        ), [r.message for r in caplog.records if r.levelno >= logging.WARNING]
        assert route_id in a.handler._deferred_retransmits
        assert route_id not in a.handler._pending_routed  # popped before the await
    finally:
        for task in list(a.handler._deferred_retransmits.values()):
            task.cancel()


# ── Post-decrypt gates on the routed inner event (the mesh bypass) ─────


async def test_routed_inner_event_runs_the_post_decrypt_gates():
    """A ``SPACE_ROUTED`` unwrap must not be a way around §24.11.

    The inner event is synthesised here and handed straight to the
    dispatcher — it never passes through ``InboundPipeline``, so before
    this it reached the handlers with no ban check and no space-writer
    check. A §D2 direct-paired Follower household is mesh-capable, which
    made this the cheapest way for it to write into a space it may only
    read.
    """
    nodes = _build_chain(["a", "b"])
    target_eph_pk = _mint_target_eph(nodes["b"])
    seen: list[FederationEvent] = []

    async def _refuse(ctx):
        seen.append(ctx.event)
        ctx.early_response = {"status": "ok", "dropped": "subscriber-write"}

    nodes["b"].fed.gate_steps = [_refuse]
    await nodes["a"].handler.send_routed(
        path=["a", "b"],
        target_eph_pk_b64=target_eph_pk,
        inner_event_type=FederationEventType.SPACE_POST_CREATED,
        inner_payload={"space_id": "sp-1", "author": "u-follower"},
    )
    for _ in range(4):
        await asyncio.sleep(0)
    # The gate saw the INNER event, and nothing was dispatched.
    assert [e.event_type for e in seen] == [FederationEventType.SPACE_POST_CREATED]
    assert seen[0].from_instance == "a"
    assert nodes["b"].dispatched == []


async def test_routed_inner_event_dispatches_when_the_gates_pass():
    nodes = _build_chain(["a", "b"])
    target_eph_pk = _mint_target_eph(nodes["b"])

    async def _pass(ctx):
        return None

    nodes["b"].fed.gate_steps = [_pass]
    await nodes["a"].handler.send_routed(
        path=["a", "b"],
        target_eph_pk_b64=target_eph_pk,
        inner_event_type=FederationEventType.SPACE_POST_CREATED,
        inner_payload={"space_id": "sp-1"},
    )
    for _ in range(4):
        await asyncio.sleep(0)
    assert len(nodes["b"].dispatched) == 1


async def test_routed_gate_sees_the_space_id_from_the_inner_payload():
    """The routing ``space_id`` is deliberately absent from a routed
    envelope (a relay must not learn which space), so the gate's envelope
    view is rebuilt from the inner payload — otherwise the ban check
    would silently no-op on every mesh-delivered space event."""
    nodes = _build_chain(["a", "b"])
    target_eph_pk = _mint_target_eph(nodes["b"])
    envelopes: list[dict] = []

    async def _capture(ctx):
        envelopes.append(dict(ctx.envelope))

    nodes["b"].fed.gate_steps = [_capture]
    await nodes["a"].handler.send_routed(
        path=["a", "b"],
        target_eph_pk_b64=target_eph_pk,
        inner_event_type=FederationEventType.SPACE_POST_CREATED,
        inner_payload={"space_id": "sp-77"},
    )
    for _ in range(4):
        await asyncio.sleep(0)
    assert envelopes == [{"space_id": "sp-77", "from_instance": "a"}]


# ── Origin authentication (#692, v_31) ────────────────────────────────


def _seal_as(
    *,
    target_eph_pk: str,
    route_id: str,
    inner_event_type: FederationEventType,
    inner_payload: dict,
) -> dict:
    """Seal ``inner_payload`` to ``target_eph_pk`` the way *any* peer
    that learned the target's ephemeral pub can — no origin signature.
    This is the attacker's capability in #692."""
    priv, pub = routed_crypto.generate_ephemeral_keypair()
    return routed_crypto.seal_inner_payload(
        inner_payload_json=json.dumps(
            inner_payload, separators=(",", ":"), sort_keys=True
        ),
        origin_eph_priv_b64=priv,
        origin_eph_pub_b64=pub,
        target_eph_pub_b64=target_eph_pk,
        route_id=route_id,
        inner_event_type=inner_event_type.value,
    )


async def test_forged_path0_from_a_current_peer_is_dropped(caplog):
    """#692: a mesh peer f that probed v for a route can seal a perfectly
    decryptable inner payload and claim ``path[0] == h`` — a household v
    trusts. Both hop checks pass, so the only thing standing between the
    forgery and the dispatcher is the origin signature."""
    nodes = _build_chain(["h", "f", "v"])
    nodes["v"].fed.peer_versions["h"] = (
        FederationCapability.MIN_FOR_ROUTED_ORIGIN_SIGNATURE
    )
    target_eph_pk = _mint_target_eph(nodes["v"])
    sealed = _seal_as(
        target_eph_pk=target_eph_pk,
        route_id="rid-forged",
        inner_event_type=FederationEventType.SPACE_POST_CREATED,
        inner_payload={"space_id": "sp-1", "body": "forged"},
    )
    ev = _make_envelope(
        route_id="rid-forged",
        path=["h", "f", "v"],
        position=1,
        from_instance="f",
        to_instance="v",
        inner_event_type=FederationEventType.SPACE_POST_CREATED.value,
        sealed=sealed,
    )
    with caplog.at_level(logging.WARNING):
        await nodes["v"].handler._on_routed(ev)
    assert nodes["v"].dispatched == []
    assert "origin" in caplog.text.lower()


async def test_genuine_origin_is_dispatched_with_signature():
    """The honest path still lands: ``send_routed`` signs the sealed
    material with the origin's identity key and the target verifies it
    against the key it already pinned for that household."""
    nodes = _build_chain(["h", "f", "v"])
    nodes["v"].fed.peer_versions["h"] = (
        FederationCapability.MIN_FOR_ROUTED_ORIGIN_SIGNATURE
    )
    target_eph_pk = _mint_target_eph(nodes["v"])
    await nodes["h"].handler.send_routed(
        path=["h", "f", "v"],
        target_eph_pk_b64=target_eph_pk,
        inner_event_type=FederationEventType.SPACE_POST_CREATED,
        inner_payload={"space_id": "sp-1", "body": "genuine"},
    )
    for _ in range(8):
        await asyncio.sleep(0)
    assert len(nodes["v"].dispatched) == 1
    assert nodes["v"].dispatched[0].from_instance == "h"
    # The signature rides inside the sealed blob's sibling fields and is
    # relayed untouched.
    wire = next(s for s in nodes["h"].fed.sent if s["to"] == "f")["payload"]
    assert wire["sealed"]["origin_sig_suite"] == (
        routed_crypto.ROUTED_ORIGIN_SIG_SUITE_ED25519
    )
    assert wire["sealed"]["origin_identity_pk"] == (
        nodes["h"].fed.identity.public_key.hex()
    )


async def test_unsigned_inner_from_a_legacy_origin_is_accepted(caplog):
    """A sub-v_31 household ships no signature. Refusing it would cut the
    mesh off mid-upgrade, so the target accepts and says so at INFO — the
    window is visible in the logs and closes as peers upgrade."""
    nodes = _build_chain(["h", "f", "v"])
    nodes["v"].fed.peer_versions["h"] = (
        FederationCapability.MIN_FOR_ROUTED_ORIGIN_SIGNATURE - 1
    )
    target_eph_pk = _mint_target_eph(nodes["v"])
    sealed = _seal_as(
        target_eph_pk=target_eph_pk,
        route_id="372051a08e0e1e76d3dcbadc49413059",
        inner_event_type=FederationEventType.SPACE_POST_CREATED,
        inner_payload={"space_id": "sp-1"},
    )
    ev = _make_envelope(
        route_id="372051a08e0e1e76d3dcbadc49413059",
        path=["h", "f", "v"],
        position=1,
        from_instance="f",
        to_instance="v",
        inner_event_type=FederationEventType.SPACE_POST_CREATED.value,
        sealed=sealed,
    )
    with caplog.at_level(logging.INFO):
        await nodes["v"].handler._on_routed(ev)
    assert len(nodes["v"].dispatched) == 1
    assert nodes["v"].dispatched[0].from_instance == "h"
    assert "pre-v_31" in caplog.text


async def test_unsigned_inner_from_an_unknown_origin_is_dropped(caplog):
    """No ``remote_instances`` row for the claimed origin means no version
    to reason about and no key to check — an unsigned envelope naming it
    is exactly the #692 forgery, so it is refused rather than guessed at."""
    nodes = _build_chain(["f", "v"])
    target_eph_pk = _mint_target_eph(nodes["v"])
    sealed = _seal_as(
        target_eph_pk=target_eph_pk,
        route_id="7acf8f0230b0411c501647223ea227e0",
        inner_event_type=FederationEventType.SPACE_POST_CREATED,
        inner_payload={"space_id": "sp-1"},
    )
    ev = _make_envelope(
        route_id="7acf8f0230b0411c501647223ea227e0",
        path=["ghost", "f", "v"],
        position=1,
        from_instance="f",
        to_instance="v",
        inner_event_type=FederationEventType.SPACE_POST_CREATED.value,
        sealed=sealed,
    )
    with caplog.at_level(logging.WARNING):
        await nodes["v"].handler._on_routed(ev)
    assert nodes["v"].dispatched == []
    assert "unknown origin" in caplog.text


async def test_signed_inner_from_an_unpaired_origin_verifies_by_derivation():
    """A mesh origin the target has never paired with has no pinned key —
    but ``instance_id`` IS the fingerprint of the identity key (§4.1.2),
    so the shipped pk authenticates itself against ``path[0]``."""
    origin, relay, target = _build_identity_chain(3)
    # The target has never heard of the origin.
    target.fed.identity_pks.pop(origin.instance_id, None)
    target.repo._instances.pop(origin.instance_id, None)
    target_eph_pk = _mint_target_eph(target)
    await origin.handler.send_routed(
        path=[origin.instance_id, relay.instance_id, target.instance_id],
        target_eph_pk_b64=target_eph_pk,
        inner_event_type=FederationEventType.SPACE_POST_CREATED,
        inner_payload={"space_id": "sp-1"},
    )
    for _ in range(8):
        await asyncio.sleep(0)
    assert len(target.dispatched) == 1
    assert target.dispatched[0].from_instance == origin.instance_id


async def test_shipped_identity_pk_not_matching_path0_is_dropped(caplog):
    """The attacker's own — perfectly valid — identity key does not
    derive to the household it claims to be, so the derivation binding
    catches it even with a signature that verifies under that key."""
    origin, relay, target = _build_identity_chain(3)
    target.fed.identity_pks.pop(origin.instance_id, None)
    target.repo._instances.pop(origin.instance_id, None)
    target_eph_pk = _mint_target_eph(target)
    path = [origin.instance_id, relay.instance_id, target.instance_id]
    route_id = "rid-wrong-pk"
    sealed = _seal_as(
        target_eph_pk=target_eph_pk,
        route_id=route_id,
        inner_event_type=FederationEventType.SPACE_POST_CREATED,
        inner_payload={"space_id": "sp-1"},
    )
    # Signed with the RELAY's identity while claiming to be the origin.
    sealed["origin_identity_pk"] = relay.fed.identity.public_key.hex()
    sealed["origin_sig_suite"] = routed_crypto.ROUTED_ORIGIN_SIG_SUITE_ED25519
    sealed["origin_sig"] = routed_crypto.sign_routed_origin(
        seed=relay.fed.identity.private_key,
        route_id=route_id,
        direction="forward",
        path=path,
        inner_event_type=FederationEventType.SPACE_POST_CREATED.value,
        sealed=sealed,
    )
    ev = _make_envelope(
        route_id=route_id,
        path=path,
        position=1,
        from_instance=relay.instance_id,
        to_instance=target.instance_id,
        inner_event_type=FederationEventType.SPACE_POST_CREATED.value,
        sealed=sealed,
    )
    with caplog.at_level(logging.WARNING):
        await target.handler._on_routed(ev)
    assert target.dispatched == []
    assert "does not derive" in caplog.text


async def test_tampered_ciphertext_under_a_replayed_signature_is_dropped(caplog):
    """The signature covers the sealed material, so swapping in a
    relay-minted ciphertext while keeping the genuine signature fails the
    verify — a relay cannot substitute content under a real origin."""
    nodes = _build_chain(["h", "f", "v"])
    target_eph_pk = _mint_target_eph(nodes["v"])
    await nodes["h"].handler.send_routed(
        path=["h", "f", "v"],
        target_eph_pk_b64=target_eph_pk,
        inner_event_type=FederationEventType.SPACE_POST_CREATED,
        inner_payload={"space_id": "sp-1", "body": "genuine"},
    )
    for _ in range(8):
        await asyncio.sleep(0)
    genuine = next(s for s in nodes["h"].fed.sent if s["to"] == "f")["payload"]
    nodes["v"].dispatched.clear()
    swapped = _seal_as(
        target_eph_pk=target_eph_pk,
        route_id="rid-swap",
        inner_event_type=FederationEventType.SPACE_POST_CREATED,
        inner_payload={"space_id": "sp-1", "body": "swapped"},
    )
    swapped["origin_identity_pk"] = genuine["sealed"]["origin_identity_pk"]
    swapped["origin_sig_suite"] = genuine["sealed"]["origin_sig_suite"]
    swapped["origin_sig"] = genuine["sealed"]["origin_sig"]
    ev = _make_envelope(
        route_id="rid-swap",
        path=["h", "f", "v"],
        position=1,
        from_instance="f",
        to_instance="v",
        inner_event_type=FederationEventType.SPACE_POST_CREATED.value,
        sealed=swapped,
    )
    with caplog.at_level(logging.WARNING):
        await nodes["v"].handler._on_routed(ev)
    assert nodes["v"].dispatched == []
    assert "does not verify" in caplog.text


async def test_unknown_origin_sig_suite_is_dropped(caplog):
    """Unknown suite → refuse. Never fall back to a default algorithm."""
    nodes = _build_chain(["h", "f", "v"])
    target_eph_pk = _mint_target_eph(nodes["v"])
    sealed = _seal_as(
        target_eph_pk=target_eph_pk,
        route_id="rid-suite",
        inner_event_type=FederationEventType.SPACE_POST_CREATED,
        inner_payload={"space_id": "sp-1"},
    )
    sealed["origin_identity_pk"] = nodes["h"].fed.identity.public_key.hex()
    sealed["origin_sig_suite"] = "dilithium9000"
    sealed["origin_sig"] = "AAAA"
    ev = _make_envelope(
        route_id="rid-suite",
        path=["h", "f", "v"],
        position=1,
        from_instance="f",
        to_instance="v",
        inner_event_type=FederationEventType.SPACE_POST_CREATED.value,
        sealed=sealed,
    )
    with caplog.at_level(logging.INFO):
        await nodes["v"].handler._on_routed(ev)
    assert nodes["v"].dispatched == []
    assert "unsupported origin sig_suite" in caplog.text


async def test_reply_leg_forged_origin_is_dropped(caplog):
    """The reply leg is the same hole mirrored: ``path[0]`` of the reverse
    path names the replying household. A relay that kept the route_id
    cannot forge that household's signature."""
    nodes = _build_chain(["a", "b", "c"])
    nodes["a"].fed.peer_versions["c"] = (
        FederationCapability.MIN_FOR_ROUTED_ORIGIN_SIGNATURE
    )
    target_eph_pk = _mint_target_eph(nodes["c"])
    await nodes["a"].handler.send_routed(
        path=["a", "b", "c"],
        target_eph_pk_b64=target_eph_pk,
        inner_event_type=FederationEventType.SPACE_INVITE_TOKEN_REDEEM,
        inner_payload={"redeem_nonce": "n1"},
    )
    for _ in range(8):
        await asyncio.sleep(0)
    route_id = nodes["c"].dispatched[0].routed_route_id
    origin_eph_pub = next(s for s in nodes["a"].fed.sent if s["to"] == "b")["payload"][
        "sealed"
    ]["origin_eph_pk"]
    # b forges a reply: it holds no target→origin key, but it can mint a
    # fresh ephemeral and seal under the origin's advertised pub.
    forged_priv, forged_pub = routed_crypto.generate_ephemeral_keypair()
    sealed = routed_crypto.seal_reply_payload(
        inner_payload_json=json.dumps({"ok": False}, separators=(",", ":")),
        target_eph_priv_b64=forged_priv,
        target_eph_pub_b64=forged_pub,
        origin_eph_pub_b64=origin_eph_pub,
        route_id=route_id,
        inner_event_type=FederationEventType.SPACE_INVITE_TOKEN_REDEEM_ACK.value,
    )
    ev = _make_envelope(
        route_id=route_id,
        path=["c", "b", "a"],
        position=1,
        from_instance="b",
        to_instance="a",
        direction="reply",
        inner_event_type=(FederationEventType.SPACE_INVITE_TOKEN_REDEEM_ACK.value),
        sealed=sealed,
    )
    nodes["a"].dispatched.clear()
    with caplog.at_level(logging.WARNING):
        await nodes["a"].handler._on_routed(ev)
    assert nodes["a"].dispatched == []


async def test_reply_leg_genuine_origin_is_dispatched():
    """The genuine reply leg still round-trips with the signature on."""
    nodes = _build_chain(["a", "b", "c"])
    nodes["a"].fed.peer_versions["c"] = (
        FederationCapability.MIN_FOR_ROUTED_ORIGIN_SIGNATURE
    )
    target_eph_pk = _mint_target_eph(nodes["c"])
    await nodes["a"].handler.send_routed(
        path=["a", "b", "c"],
        target_eph_pk_b64=target_eph_pk,
        inner_event_type=FederationEventType.SPACE_INVITE_TOKEN_REDEEM,
        inner_payload={"redeem_nonce": "n1"},
    )
    for _ in range(8):
        await asyncio.sleep(0)
    route_id = nodes["c"].dispatched[0].routed_route_id
    await nodes["c"].handler.send_routed_reply(
        origin="a",
        route_id=route_id,
        inner_event_type=FederationEventType.SPACE_INVITE_TOKEN_REDEEM_ACK,
        inner_payload={"ok": True},
    )
    for _ in range(8):
        await asyncio.sleep(0)
    assert len(nodes["a"].dispatched) == 1
    assert nodes["a"].dispatched[0].from_instance == "c"
    assert nodes["a"].dispatched[0].payload == {"ok": True}


# ── A sync chunk too large for a JSON hop is sealed raw ──────────────────


def _sync_chunk_payload(record_bytes: int) -> dict:
    """A ``SPACE_SYNC_CHUNK`` payload the way the provider sends it: one
    record of *record_bytes* JSON, AES-GCM-sized ciphertext, base64url in a
    signed chunk envelope (a hybrid signature set), serialised as a string."""
    record = {"id": "page-1", "content": ""}
    record["content"] = "x" * (record_bytes - len(json.dumps(record)))
    plaintext = json.dumps({"records": [record], "chunk_index": 3}).encode()
    envelope = {
        "sync_id": "s" * 32,
        "resource": "pages",
        "space_id": "sp-1",
        "epoch": 7,
        "seq_start": 0,
        "seq_end": 1,
        "is_last": False,
        "encrypted_payload": b64url_encode(os.urandom(12))
        + ":"
        + b64url_encode(os.urandom(len(plaintext) + 16)),
        "signatures": {"ed25519": "s" * 86, "mldsa65": "p" * 4412},
    }
    return {
        "sync_id": "s" * 32,
        "chunk": json.dumps(envelope, separators=(",", ":")),
    }


async def _send_chunk(record_bytes: int, *, raw_body_ok: bool) -> tuple:
    a, b, c = _build_identity_chain(3)
    path = [a.instance_id, b.instance_id, c.instance_id]
    payload = _sync_chunk_payload(record_bytes)
    await a.handler.send_routed(
        path=path,
        target_eph_pk_b64=_mint_target_eph(c),
        inner_event_type=FederationEventType.SPACE_SYNC_CHUNK,
        inner_payload=payload,
        raw_body_ok=raw_body_ok,
    )
    await _settle()
    return a, c, payload


async def test_a_sync_chunk_too_large_for_a_json_hop_is_sealed_raw_and_arrives_whole():
    """Its record's ciphertext is already base64url text in the chunk; the
    route's seal and the hop's encryption would base64 it twice more. Sealed
    raw (the relay frame's ``sync-chunk-raw-v1`` layout), the target rebuilds
    the identical payload, so the chunk's own signature still verifies."""
    a, c, payload = await _send_chunk(500_000, raw_body_ok=True)
    sealed = _routed_sends(a)[0]["payload"]["sealed"]
    assert sealed["event_body_suite"] == "sync-chunk-raw-v1"
    [got] = c.dispatched
    assert got.event_type is FederationEventType.SPACE_SYNC_CHUNK
    assert got.payload == payload


async def test_a_sync_chunk_that_fits_a_json_hop_stays_json():
    a, c, payload = await _send_chunk(100_000, raw_body_ok=True)
    assert "event_body_suite" not in _routed_sends(a)[0]["payload"]["sealed"]
    assert [e.payload for e in c.dispatched] == [payload]


async def test_a_requester_that_reads_no_raw_body_gets_json():
    """``raw_body_ok`` is False for a requester below v_87 (a released
    build): it never sees the raw shape, whatever the size."""
    a, _c, _payload = await _send_chunk(500_000, raw_body_ok=False)
    assert "event_body_suite" not in _routed_sends(a)[0]["payload"]["sealed"]


async def test_only_a_sync_chunk_is_sealed_raw():
    a, b, c = _build_identity_chain(3)
    path = [a.instance_id, b.instance_id, c.instance_id]
    page = {"id": "p", "content": "x" * 590_000}
    await a.handler.send_routed(
        path=path,
        target_eph_pk_b64=_mint_target_eph(c),
        inner_event_type=FederationEventType.SPACE_PAGE_UPDATED,
        inner_payload=page,
        raw_body_ok=True,
    )
    await _settle()
    assert "event_body_suite" not in _routed_sends(a)[0]["payload"]["sealed"]
    assert [e.payload for e in c.dispatched] == [page]


async def test_a_nacked_raw_chunk_is_retransmitted_raw():
    """The retransmit seals the kept JSON again under the same rule."""
    a, b, c, rs = _origin_with_route_service()
    path = [a.instance_id, b.instance_id, c.instance_id]
    rs.discovery = (list(path), _mint_target_eph(c))
    payload = _sync_chunk_payload(500_000)
    _dead_priv, dead = routed_crypto.generate_ephemeral_keypair()
    await a.handler.send_routed(
        path=path,
        target_eph_pk_b64=dead,
        inner_event_type=FederationEventType.SPACE_SYNC_CHUNK,
        inner_payload=payload,
        target_identity_pk=c.fed.own_identity_pk.hex(),
        raw_body_ok=True,
    )
    await _settle()
    routed = _routed_sends(a)
    assert len(routed) == 2
    assert all(
        r["payload"]["sealed"]["event_body_suite"] == "sync-chunk-raw-v1"
        for r in routed
    )
    assert [e.payload for e in c.dispatched] == [payload]


async def test_a_sealed_body_of_an_unknown_suite_is_dropped_not_nacked(caplog):
    a, b, c = _build_identity_chain(3)
    path = [a.instance_id, b.instance_id, c.instance_id]
    real_send = a.fed.send_event

    async def _rename(**kw: Any) -> Any:
        kw["payload"]["sealed"]["event_body_suite"] = "zip-v9"
        return await real_send(**kw)

    a.fed.send_event = _rename  # type: ignore[method-assign]
    with caplog.at_level(logging.INFO, logger=_RS_LOGGER):
        await a.handler.send_routed(
            path=path,
            target_eph_pk_b64=_mint_target_eph(c),
            inner_event_type=FederationEventType.SPACE_SYNC_CHUNK,
            inner_payload=_sync_chunk_payload(500_000),
            raw_body_ok=True,
        )
        await _settle()
    assert c.dispatched == []
    assert not [
        s
        for s in c.fed.sent
        if s["event_type"] is FederationEventType.SPACE_ROUTE_STALE
    ]
    assert any("unknown event_body_suite" in r.getMessage() for r in caplog.records)


async def test_a_large_send_that_raises_demotes_nothing():
    """A new large send makes room by demoting the oldest kept record; if
    its first hop then raises, that record is kept again — nothing is lost
    for a send that never left (found in review)."""
    a, b, c, _rs = _origin_with_route_service()
    path = [a.instance_id, b.instance_id, c.instance_id]
    a.fed.peers.clear()
    big = {"id": "page-1", "content": "x" * (2 * _MAX_RETAINED_INNER_BYTES)}
    size = len(json.dumps(big, separators=(",", ":"), sort_keys=True))
    with patch.object(routed_envelope_mod, "_MAX_RETAINED_LARGE_BYTES", 2 * size):
        kept = [(await _send_under_dead_key(a, path, payload=big))[0] for _ in "12"]

        async def _boom(**_kw: Any) -> Any:
            raise ConnectionError("first hop gone")

        a.fed.send_event = _boom  # type: ignore[method-assign]
        with pytest.raises(ConnectionError):
            await _send_under_dead_key(a, path, payload=big)
    assert all(a.handler._pending_routed[r].inner_payload_json for r in kept)
    assert a.handler._retained_large_bytes() == 2 * size


# ── v_98: one-hop SPACE_ROUTED over a direct link without a row ──────


def test_is_one_hop_takes_only_origin_then_target_at_position_zero():
    hop = {"path": ["a", "c"], "position": 0}
    assert routed_envelope_mod.is_one_hop(hop, origin="a", target="c")
    assert not routed_envelope_mod.is_one_hop(hop, origin="c", target="a")
    assert not routed_envelope_mod.is_one_hop(
        {"path": ["a", "b", "c"], "position": 0}, origin="a", target="b"
    )
    assert not routed_envelope_mod.is_one_hop(
        {"path": ["a", "c"], "position": 1}, origin="a", target="c"
    )
    assert not routed_envelope_mod.is_one_hop(
        {"path": ["a", "a"], "position": 0}, origin="a", target="a"
    )
    assert not routed_envelope_mod.is_one_hop(None, origin="a", target="c")


def _rowless_pair() -> dict[str, _Node]:
    """Two member households that hold no row for each other: neither has
    pinned the other's key, so the origin is proven by the key it ships."""
    nodes = _build_identity_chain(2)
    a, c = nodes
    for n in nodes:
        n.repo._instances.clear()
        n.fed.identity_pks.clear()
    return {"a": a, "c": c}


async def _one_hop_frame_from(a: _Node, c: _Node, inner: dict) -> dict:
    await a.handler.send_routed(
        path=[a.instance_id, c.instance_id],
        target_eph_pk_b64=_mint_target_eph(c),
        inner_event_type=FederationEventType.SPACE_MEDIA_WANTED,
        inner_payload=inner,
    )
    sent = a.fed.sent[-1]
    assert sent["to"] == c.instance_id
    return routed_envelope_mod.one_hop_frame(
        from_instance=a.instance_id,
        to_instance=c.instance_id,
        payload=sent["payload"],
        space_id=None,
    )


async def test_a_one_hop_frame_on_a_rowless_link_unwraps_as_from_its_origin():
    """The link of a household we hold no row for carries the same sealed,
    origin-signed envelope as the mesh: it is unwrapped exactly as one a
    relay hands us, attributed to the origin, routed_path [origin, us]."""
    n = _fresh_pair()
    a, c = n["a"], n["c"]
    frame = await _one_hop_frame_from(a, c, {"space_id": "sp", "names": ["x"]})
    assert await c.handler.receive_direct(a.instance_id, frame)
    assert len(c.dispatched) == 1
    ev = c.dispatched[0]
    assert ev.from_instance == a.instance_id
    assert ev.event_type is FederationEventType.SPACE_MEDIA_WANTED
    assert ev.routed_path == [a.instance_id, c.instance_id]
    assert ev.payload["names"] == ["x"]


@pytest.mark.parametrize(
    "mutate",
    [
        lambda f, a, c: f.update(event_type="dm_message"),
        lambda f, a, c: f.update(from_instance="someone-else"),
        lambda f, a, c: f.update(to_instance="someone-else"),
        lambda f, a, c: f["payload"].update(path=[a, "relay", c]),
        lambda f, a, c: f["payload"].update(position=1),
        lambda f, a, c: f.update(payload="not a dict"),
    ],
    ids=[
        "other type",
        "other sender",
        "other target",
        "longer path",
        "not first leg",
        "no payload",
    ],
)
async def test_a_rowless_link_takes_nothing_but_a_one_hop_routed_frame(mutate):
    n = _fresh_pair()
    a, c = n["a"], n["c"]
    frame = await _one_hop_frame_from(a, c, {"space_id": "sp"})
    mutate(frame, a.instance_id, c.instance_id)
    assert not await c.handler.receive_direct(a.instance_id, frame)
    assert c.dispatched == []
    assert not await c.handler.receive_direct(a.instance_id, None)


async def test_a_link_never_vouches_for_another_origin():
    """A frame on another household's link naming a as its sender is
    dropped: the link proves only who is at its other end."""
    n = _fresh_pair()
    a, c = n["a"], n["c"]
    frame = await _one_hop_frame_from(a, c, {"space_id": "sp"})
    assert not await c.handler.receive_direct("b-link", frame)
    assert c.dispatched == []


async def test_a_forged_origin_signature_on_a_rowless_link_is_dropped():
    """With path and link agreeing, the origin signature must still verify
    under a key that derives to the origin."""
    n = _fresh_pair()
    a, c = n["a"], n["c"]
    frame = await _one_hop_frame_from(a, c, {"space_id": "sp"})
    frame["payload"]["sealed"]["origin_sig"] = "A" * 86
    await c.handler.receive_direct(a.instance_id, frame)
    assert c.dispatched == []


# ── v_98: the replay fix — sent_at bound into the seal, route ids kept ──


def _fresh_pair() -> dict[str, _Node]:
    """A rowless pair at v_98: each seals a sent_at for the other."""
    n = _rowless_pair()
    for node in n.values():
        node.fed.default_peer_version = FederationCapability.MIN_FOR_ROUTED_SENT_AT
    return n


async def test_a_v98_target_gets_a_sent_at_bound_into_the_seal():
    n = _fresh_pair()
    a, c = n["a"], n["c"]
    frame = await _one_hop_frame_from(a, c, {"space_id": "sp"})
    sent_at = frame["payload"]["sealed"]["sent_at"]
    assert abs(int(sent_at) - time.time()) < 5
    assert await c.handler.receive_direct(a.instance_id, frame)
    assert len(c.dispatched) == 1


async def test_an_older_target_gets_no_sent_at():
    """Below v_98 the AAD it computes knows no sent_at: none is sent."""
    n = _rowless_pair()
    a, c = n["a"], n["c"]
    frame = await _one_hop_frame_from(a, c, {"space_id": "sp"})
    assert "sent_at" not in frame["payload"]["sealed"]


async def test_a_changed_or_stripped_sent_at_fails_the_tag():
    n = _fresh_pair()
    a, c = n["a"], n["c"]
    for change in ("strip", "shift"):
        frame = await _one_hop_frame_from(a, c, {"space_id": "sp"})
        sealed = frame["payload"]["sealed"]
        if change == "strip":
            del sealed["sent_at"]
            # Over the mesh (no direct requirement) the tag decides.
            await c.handler._on_routed(
                FederationEvent(
                    msg_id="m",
                    event_type=FederationEventType.SPACE_ROUTED,
                    from_instance=a.instance_id,
                    to_instance=c.instance_id,
                    timestamp="",
                    payload=frame["payload"],
                )
            )
        else:
            sealed["sent_at"] = str(int(sealed["sent_at"]) + 1)
            await c.handler.receive_direct(a.instance_id, frame)
    assert c.dispatched == []


async def test_a_stale_sent_at_is_refused(monkeypatch):
    """An envelope kept and replayed past ±300 s is dropped even though its
    seal and origin signature still verify."""
    n = _fresh_pair()
    a, c = n["a"], n["c"]
    real = time.time
    monkeypatch.setattr(
        routed_envelope_mod.time,
        "time",
        lambda: real() - routed_envelope_mod.TIMESTAMP_SKEW_SECONDS - 5,
    )
    frame = await _one_hop_frame_from(a, c, {"space_id": "sp"})
    monkeypatch.setattr(routed_envelope_mod.time, "time", real)
    assert await c.handler.receive_direct(a.instance_id, frame)
    assert c.dispatched == []


async def test_a_direct_link_requires_a_sent_at():
    """A rowless link's far end is at v_98 (the gate): an envelope without a
    sent_at on it is not its own — dropped."""
    n = _rowless_pair()  # sealed without sent_at
    a, c = n["a"], n["c"]
    frame = await _one_hop_frame_from(a, c, {"space_id": "sp"})
    await c.handler.receive_direct(a.instance_id, frame)
    assert c.dispatched == []


async def test_a_forward_leg_is_taken_once_even_past_the_relay_dedup(monkeypatch):
    """The relay-side dedup forgets a route id after 60 s; the target claims
    the ones it took in the durable replay cache, so a replay is dropped."""
    n = _fresh_pair()
    a, c = n["a"], n["c"]
    frame = await _one_hop_frame_from(a, c, {"space_id": "sp"})
    assert await c.handler.receive_direct(a.instance_id, frame)
    c.handler._seen_routes.clear()  # the 60 s relay dedup ran out
    assert await c.handler.receive_direct(a.instance_id, frame)
    assert len(c.dispatched) == 1


async def test_a_reply_leg_carries_and_checks_a_sent_at(monkeypatch):
    n = _fresh_pair()
    a, c = n["a"], n["c"]
    frame = await _one_hop_frame_from(a, c, {"space_id": "sp"})
    assert await c.handler.receive_direct(a.instance_id, frame)
    route_id = frame["payload"]["route_id"]
    await c.handler.send_routed_reply(
        origin=a.instance_id,
        route_id=route_id,
        inner_event_type=FederationEventType.SPACE_MEDIA_WANTED,
        inner_payload={"space_id": "sp", "ok": True},
    )
    reply = c.fed.sent[-1]
    assert "sent_at" in reply["payload"]["sealed"]
    back = routed_envelope_mod.one_hop_frame(
        from_instance=c.instance_id,
        to_instance=a.instance_id,
        payload=reply["payload"],
        space_id=None,
    )
    assert await a.handler.receive_direct(c.instance_id, back)
    assert [e.payload.get("ok") for e in a.dispatched] == [True]


# ── Fable review round 1 (steps 1 + 2) ──────────────────────────────


async def test_i1_a_host_hop_sealed_to_our_static_key_takes_the_relay_window():
    """A host hop's last leg may wait in a GFS queue for a day: its
    sent_at is judged by the relay window, an ephemeral seal by ±300 s."""
    n = _fresh_pair()
    c = n["c"]
    hour_old = {"sent_at": str(int(time.time()) - 3600)}
    origin = n["a"].instance_id
    assert await c.handler._fresh(
        hour_old, origin=origin, route_id="r", direct=False, static=True
    )
    assert not await c.handler._fresh(
        hour_old, origin=origin, route_id="r", direct=False, static=False
    )
    day_old = {"sent_at": str(int(time.time()) - 2 * 86400)}
    assert not await c.handler._fresh(
        day_old, origin=origin, route_id="r", direct=False, static=True
    )


async def test_i2_a_static_seal_without_sent_at_from_a_v98_origin_is_refused():
    n = _fresh_pair()
    c = n["c"]
    origin = n["a"].instance_id
    assert not await c.handler._fresh(
        {}, origin=origin, route_id="r", direct=False, static=True
    )
    c.fed.default_peer_version = FederationCapability.MIN_FOR_ROUTED_SENT_AT - 1
    # An origin below v_98 seals none: its legacy window.
    assert await c.handler._fresh(
        {}, origin=origin, route_id="r", direct=False, static=True
    )
    assert not await c.handler._fresh(
        {}, origin=origin, route_id="r", direct=True, static=False
    )


async def test_i3_a_replay_is_claimed_only_after_the_gates_passed():
    """A forward leg the post-decrypt gates refuse is never recorded, so a
    flood of refused envelopes can't push anything out of the cache."""
    n = _fresh_pair()
    a, c = n["a"], n["c"]

    async def refuse(ctx):
        raise ValueError("gated")

    c.fed.gate_steps = [refuse]
    frame = await _one_hop_frame_from(a, c, {"space_id": "sp"})
    await c.handler.receive_direct(a.instance_id, frame)
    assert c.dispatched == [] and not c.fed.__dict__.get("claimed")


def test_only_a_minted_route_id_is_claimed_durably():
    """Round 2 M2: a route id of another shape is never stored for a day."""
    assert routed_envelope_mod._is_route_id("ab" * 16)
    assert not routed_envelope_mod._is_route_id("x" * 4000)
    assert not routed_envelope_mod._is_route_id("")
    assert not routed_envelope_mod._is_route_id("é" * 8)
    # Claimed as ``routed:<origin>:<route_id>``: never a separator.
    assert not routed_envelope_mod._is_route_id("ab" * 8 + ":" + "cd" * 8)
    assert not routed_envelope_mod._is_route_id("AB" * 16)


# ── F5: a relay answers before its forward is taken ─────────────────────


class _InboxLikeFederationService(_LinkedFederationService):
    """``send_event`` the way an HTTPS-inbox POST behaves: it answers only
    once the receiver's handler returned, and each household has ONE
    outbound connection (a full connection pool), held for the whole POST."""

    def __init__(self, *, own_instance_id: str) -> None:
        super().__init__(own_instance_id=own_instance_id)
        self.pool = asyncio.Semaphore(1)

    async def send_event(
        self,
        *,
        to_instance_id: str,
        event_type: FederationEventType,
        payload: dict,
        space_id: str | None = None,
        outbox_key: str | None = None,
        row_key: str | None = None,
        queue: bool = True,
    ) -> Any:
        self.sent.append({"to": to_instance_id, "payload": payload})
        async with self.pool:
            await asyncio.sleep(0.01)  # the network
            dest = self.peers.get(to_instance_id)
            if dest is not None:
                await dest._on_routed(
                    FederationEvent(
                        msg_id=f"m-{len(self.sent)}",
                        event_type=event_type,
                        from_instance=self._own_instance_id,
                        to_instance=to_instance_id,
                        timestamp="2026-05-22T00:00:00Z",
                        payload=payload,
                    )
                )
        return DeliveryResult(ok=True, instance_id=to_instance_id)


async def test_two_relays_forwarding_toward_each_other_do_not_wait_on_each_other():
    """F5 (demo run 2): a's inbox handler awaited its forward to d while d's
    awaited its forward back through a — every household's handler waited on
    another's, until the senders' 10 s timeouts. Here b relays a→d traffic
    to c and c relays d→a traffic to b, each holding its one connection for
    the POST: with the forward awaited inside the handler both relays wait
    for each other forever."""
    feds = {n: _InboxLikeFederationService(own_instance_id=n) for n in "bc"}
    handlers = {
        n: SpaceRoutedHandler(
            federation_service=feds[n],  # type: ignore[arg-type]
            federation_repo=_FakeFederationRepo(),  # type: ignore[arg-type]
            event_dispatcher=AsyncMock(),
            target_eph_lookup=lambda _pub: None,
        )
        for n in "bc"
    }
    feds["b"].peers["c"] = handlers["c"]
    feds["c"].peers["b"] = handlers["b"]
    # b's own POST to c is under way and holds b's one connection …
    to_d = _make_envelope(
        route_id="7269642d746f2d64", path=["a", "b", "c", "d"], position=0
    )
    # … while c relays a d→a envelope to b, holding c's.
    to_a = _make_envelope(
        route_id="7269642d746f2d61",
        path=["d", "c", "b", "a"],
        position=0,
        from_instance="d",
        to_instance="c",
    )
    await asyncio.wait_for(
        asyncio.gather(handlers["b"]._on_routed(to_d), handlers["c"]._on_routed(to_a)),
        timeout=2.0,
    )
    for _ in range(50):
        if {"d", "a"} <= {s["to"] for f in feds.values() for s in f.sent}:
            break
        await asyncio.sleep(0.01)
    assert {s["to"] for s in feds["c"].sent} == {"d", "b"}
    assert {s["to"] for s in feds["b"].sent} == {"c", "a"}
    for h in handlers.values():
        await h.stop()


async def test_a_relay_handler_returns_before_its_forward_is_taken():
    nodes = _build_chain(["a", "b", "c"])
    gate = asyncio.Event()
    sent: list[dict] = []

    async def _slow(**kwargs):
        sent.append(kwargs)
        await gate.wait()
        return SimpleNamespace(
            ok=True, instance_id=kwargs["to_instance_id"], error=None
        )

    nodes["b"].fed.send_event = _slow  # type: ignore[method-assign]
    ev = _make_envelope(
        route_id="7269642d736c6f77", path=["a", "b", "c", "d"], position=0
    )
    await asyncio.wait_for(nodes["b"].handler._on_routed(ev), timeout=1.0)
    await _settle()
    assert [s["to_instance_id"] for s in sent] == ["c"]
    gate.set()
    await nodes["b"].handler.stop()


async def test_forwards_to_one_next_hop_leave_in_the_order_they_came():
    """Off the request path, but in order: the second forward to c goes out
    only once the first one is done."""
    nodes = _build_chain(["a", "b", "c"])
    first_gate = asyncio.Event()
    order: list[str] = []

    async def _send(**kwargs):
        rid = kwargs["payload"]["route_id"]
        order.append(f"start {rid}")
        if rid == "7269642d31":
            await first_gate.wait()
        order.append(f"done {rid}")
        return SimpleNamespace(
            ok=True, instance_id=kwargs["to_instance_id"], error=None
        )

    nodes["b"].fed.send_event = _send  # type: ignore[method-assign]
    for rid in ("7269642d31", "7269642d32"):
        await asyncio.wait_for(
            nodes["b"].handler._on_routed(
                _make_envelope(route_id=rid, path=["a", "b", "c", "d"], position=0)
            ),
            timeout=1.0,
        )
    await _settle()
    assert order == ["start 7269642d31"]
    first_gate.set()
    await _settle()
    assert order == [
        "start 7269642d31",
        "done 7269642d31",
        "start 7269642d32",
        "done 7269642d32",
    ]
    await nodes["b"].handler.stop()


def _recording_queue(node: _Node) -> list[dict]:
    """Give *node*'s fake a ``queue_relayed`` (the outbox) that records."""
    queued: list[dict] = []

    async def _queue_relayed(to_instance_id, **kwargs):
        queued.append({"to_instance_id": to_instance_id, **kwargs})
        return True

    node.fed.queue_relayed = _queue_relayed  # type: ignore[attr-defined]
    return queued


def _gated_send(node: _Node, gate: asyncio.Event, *, only: str | None = None):
    sent: list[str] = []

    async def _send(**kwargs):
        if only is None or kwargs["to_instance_id"] == only:
            sent.append(kwargs["payload"]["route_id"])
            await gate.wait()
        return SimpleNamespace(
            ok=True, instance_id=kwargs["to_instance_id"], error=None
        )

    node.fed.send_event = _send  # type: ignore[method-assign]
    return sent


async def _relay(handler: SpaceRoutedHandler, rid: str, hop: str = "c") -> None:
    await asyncio.wait_for(
        handler._on_routed(
            _make_envelope(route_id=rid, path=["a", "b", hop, "d"], position=0)
        ),
        timeout=1.0,
    )


async def test_past_the_per_hop_budget_a_leg_goes_to_the_outbox(monkeypatch):
    """Bounded (Fable I1): past ``_MAX_QUEUED_FORWARDS_PER_HOP`` nothing more
    is held in memory for that hop — the leg is queued in the outbox, and
    the handler still answers at once."""
    monkeypatch.setattr(routed_envelope_mod, "_MAX_QUEUED_FORWARDS_PER_HOP", 2)
    nodes = _build_chain(["a", "b", "c"])
    gate = asyncio.Event()
    sent = _gated_send(nodes["b"], gate)
    queued = _recording_queue(nodes["b"])
    handler = nodes["b"].handler
    for i in range(10):
        await _relay(handler, f"7269642d3{i}")
    await _settle()
    assert len(handler._forwards) == 2
    assert [q["payload"]["route_id"] for q in queued] == [
        f"7269642d3{i}" for i in range(2, 10)
    ]
    assert all(q["to_instance_id"] == "c" for q in queued)
    assert all(q["event_type"] is FederationEventType.SPACE_ROUTED for q in queued)
    gate.set()
    await _settle()
    assert sent == ["7269642d30", "7269642d31"]
    assert handler._forward_load == {} and handler._forward_bytes == [0]
    await handler.stop()


async def test_a_stuck_next_hop_does_not_spill_legs_to_another_hop(monkeypatch):
    monkeypatch.setattr(routed_envelope_mod, "_MAX_QUEUED_FORWARDS_PER_HOP", 1)
    nodes = _build_chain(["a", "b", "c", "x"])
    gate = asyncio.Event()
    _gated_send(nodes["b"], gate, only="x")
    queued = _recording_queue(nodes["b"])
    handler = nodes["b"].handler
    await _relay(handler, "7269642d7831", hop="x")
    await _relay(handler, "7269642d7832", hop="x")
    await _relay(handler, "7269642d63", hop="c")
    await _settle()
    assert [q["payload"]["route_id"] for q in queued] == ["7269642d7832"]
    gate.set()
    await handler.stop()


async def test_past_the_byte_budget_a_leg_goes_to_the_outbox(monkeypatch):
    monkeypatch.setattr(routed_envelope_mod, "_MAX_QUEUED_FORWARD_BYTES", 1)
    nodes = _build_chain(["a", "b", "c"])
    gate = asyncio.Event()
    sent = _gated_send(nodes["b"], gate)
    queued = _recording_queue(nodes["b"])
    await _relay(nodes["b"].handler, "7269642d626967")
    await _settle()
    assert sent == [] and [q["payload"]["route_id"] for q in queued] == [
        "7269642d626967"
    ]
    assert nodes["b"].handler._forwards == {}
    gate.set()


async def test_stop_hands_the_forwards_still_waiting_to_the_outbox(monkeypatch):
    """Fable I2: each leg was answered to its sender already, so a stop
    never just cancels it — what did not go out in the grace is queued."""
    monkeypatch.setattr(routed_envelope_mod, "_FORWARD_STOP_GRACE_S", 0.05)
    nodes = _build_chain(["a", "b", "c"])
    _gated_send(nodes["b"], asyncio.Event())  # never answers
    queued = _recording_queue(nodes["b"])
    handler = nodes["b"].handler
    await _relay(handler, "7269642d31")
    await _relay(handler, "7269642d32")
    await _settle()
    await asyncio.wait_for(handler.stop(), timeout=5.0)
    # In the order they came (Fable N2), whatever order the waits end in.
    assert [q["payload"]["route_id"] for q in queued] == ["7269642d31", "7269642d32"]
    assert handler._forwards == {} and handler._forward_bytes == [0]


async def test_after_stop_a_leg_goes_to_the_outbox():
    nodes = _build_chain(["a", "b", "c"])
    sent = _gated_send(nodes["b"], asyncio.Event())
    queued = _recording_queue(nodes["b"])
    handler = nodes["b"].handler
    await handler.stop()
    await _relay(handler, "7269642d6c617465")
    assert sent == [] and [q["payload"]["route_id"] for q in queued] == [
        "7269642d6c617465"
    ]
    assert handler._forwards == {}


async def test_a_leg_the_outbox_cannot_take_is_a_warning(monkeypatch, caplog):
    monkeypatch.setattr(routed_envelope_mod, "_MAX_QUEUED_FORWARD_BYTES", 1)
    nodes = _build_chain(["a", "b", "c"])

    async def _no_row(to_instance_id, **kwargs):
        return False

    nodes["b"].fed.queue_relayed = _no_row  # type: ignore[attr-defined]
    with caplog.at_level(
        logging.WARNING, logger="socialhome.federation.routed_envelope"
    ):
        await _relay(nodes["b"].handler, "7269642d676f6e65")
    assert any("not queued" in r.message for r in caplog.records)


# ── A first leg that was only queued keeps its record for the queue's life ──


async def _send_with_first_leg(
    a: _Node, path: list[str], result: DeliveryResult
) -> tuple[str, str, float]:
    """``send_routed`` under a dead key whose first leg answers *result*
    (the transport double is restored for the retransmit). Returns
    ``(route_id, dead_pub, t0)``."""
    calls: list[dict[str, Any]] = []

    async def _first_leg(**kw: Any) -> DeliveryResult:
        calls.append(kw)
        a.fed.sent.append(
            {
                "to": kw["to_instance_id"],
                "event_type": kw["event_type"],
                "payload": kw["payload"],
                "queue": kw.get("queue", True),
            }
        )
        return result

    t0 = time.monotonic()
    with patch.object(a.fed, "send_event", _first_leg):
        route_id, dead_pub, _ = await _send_under_dead_key(
            a, path, pin=path_pin(a, path)
        )
    assert len(calls) == 1
    return route_id, dead_pub, t0


def path_pin(a: _Node, path: list[str]) -> str:
    rs = a.handler._route_service
    assert isinstance(rs, _FakeRouteService)
    return rs.pins[path[-1]]


_QUEUED_FIRST_LEGS = [
    pytest.param(
        DeliveryResult(instance_id="b", ok=True, via="gfs_relay"), id="gfs_relay_202"
    ),
    pytest.param(
        DeliveryResult(
            instance_id="b",
            ok=False,
            status_code=429,
            error=DELIVERY_ERROR_RELAY_THROTTLED,
            via="gfs_relay",
        ),
        id="relay_throttled",
    ),
    pytest.param(
        DeliveryResult(
            instance_id="b",
            ok=False,
            status_code=429,
            error=DELIVERY_ERROR_QUEUED,
        ),
        id="inbox_429_queued",
    ),
    pytest.param(
        DeliveryResult(
            instance_id="b",
            ok=False,
            status_code=503,
            error=DELIVERY_ERROR_QUEUED,
        ),
        id="queued_in_outbox",
    ),
]


@pytest.mark.parametrize("first_leg", _QUEUED_FIRST_LEGS)
async def test_queued_first_leg_keeps_its_record_for_the_queue_lifetime(
    first_leg: DeliveryResult, caplog
):
    """A first leg that was only queued (at the GFS, or in our outbox) can
    reach the target hours later, after its ephemeral expired. The target's
    nack must still find the record: it lives as long as the queue, and the
    nack at t0+1h invalidates the route and retransmits once."""
    a, b, c, rs = _origin_with_route_service()
    path = [a.instance_id, b.instance_id, c.instance_id]
    a.fed.peers.clear()
    rs.discovery = (list(path), _mint_target_eph(c))
    route_id, dead_pub, t0 = await _send_with_first_leg(a, path, first_leg)
    pending = a.handler._pending_routed[route_id]
    assert pending.expires_at == pytest.approx(
        t0 + routed_envelope_mod._QUEUED_PENDING_ROUTED_TTL_S, abs=0.5
    )
    late = 3600.0
    assert late > _PENDING_ROUTED_TTL_S
    nack = _origin_nack(target=c, path=path, route_id=route_id, stale_pub=dead_pub)
    with (
        patch.object(routed_envelope_mod.time, "monotonic", lambda: t0 + late),
        caplog.at_level(logging.DEBUG, logger=_RS_LOGGER),
    ):
        await _deliver_to_origin(a, nack)
    assert rs.invalidated == [c.instance_id]
    assert len(_routed_sends(a)) == 2, "the original + one retransmit"
    assert route_id not in a.handler._pending_routed
    assert not any(r.levelno >= logging.WARNING for r in caplog.records)


async def test_live_first_leg_keeps_the_normal_pending_window():
    """A first leg delivered live (no queue anywhere) keeps the route-cache
    window — and a nack an hour later is dropped as before."""
    a, b, c, rs = _origin_with_route_service()
    path = [a.instance_id, b.instance_id, c.instance_id]
    a.fed.peers.clear()
    rs.discovery = (list(path), _mint_target_eph(c))
    live = DeliveryResult(instance_id=b.instance_id, ok=True, via="https")
    route_id, dead_pub, t0 = await _send_with_first_leg(a, path, live)
    pending = a.handler._pending_routed[route_id]
    assert pending.expires_at == pytest.approx(t0 + _PENDING_ROUTED_TTL_S, abs=0.5)
    nack = _origin_nack(target=c, path=path, route_id=route_id, stale_pub=dead_pub)
    with patch.object(routed_envelope_mod.time, "monotonic", lambda: t0 + 3600.0):
        await _deliver_to_origin(a, nack)
    assert rs.invalidated == []
    assert len(_routed_sends(a)) == 1


def test_queued_pending_window_covers_the_relay_queue_and_the_outbox_ladder():
    """The extended window covers the GFS queue (and its skew) and our own
    outbox's whole retry ladder; the nack dedup outlives every record."""
    queued = routed_envelope_mod._QUEUED_PENDING_ROUTED_TTL_S
    assert queued == RELAY_TIMESTAMP_SKEW_SECONDS
    assert queued >= sum(BACKOFF_SECONDS)
    assert _SEEN_NACKS_TTL_S >= queued


# ── A down hop further along the route: the relay's hop_down nack ──────


def _forward_answers(
    relay: _Node, down_hop: str, result: DeliveryResult | None
) -> None:
    """Make *relay*'s forwards to *down_hop* answer *result* (``None`` =
    raise); every other send goes through the linked double as before."""
    original = relay.fed.send_event

    async def _send(**kw: Any) -> Any:
        if (
            kw["to_instance_id"] == down_hop
            and kw["event_type"] is FederationEventType.SPACE_ROUTED
        ):
            relay.fed.sent.append(
                {
                    "to": kw["to_instance_id"],
                    "event_type": kw["event_type"],
                    "payload": kw["payload"],
                    "queue": kw.get("queue", True),
                }
            )
            if result is None:
                raise RuntimeError("transport down")
            return result
        return await original(**kw)

    relay.fed.send_event = _send  # type: ignore[method-assign]


def _hop_down_nack(
    *, path: list[str], route_id: str, stale_pub: str, position: int = 1
) -> dict[str, Any]:
    return {
        "route_id": route_id,
        "path": list(path),
        "position": position,
        "reason": "hop_down",
        "stale_eph_pk": stale_pub,
    }


def _dropped(to: str, error: str = DELIVERY_ERROR_DROPPED) -> DeliveryResult:
    return DeliveryResult(instance_id=to, ok=False, error=error)


async def test_origin_flags_its_forward_for_hop_nacks_and_a_host_hop_does_not():
    """A send that keeps a record flags its forward ``hop_nack``; one that
    keeps none (``retain=False``, a host hop) does not — a hop nack could
    change nothing there, and its forward keeps today's queued delivery."""
    a, b, c = _build_identity_chain(3)
    path = [a.instance_id, b.instance_id, c.instance_id]
    a.fed.peers.clear()
    await a.handler.send_routed(
        path=path,
        target_eph_pk_b64=_mint_target_eph(c),
        inner_event_type=FederationEventType.SPACE_POST_CREATED,
        inner_payload={"post_id": "p1"},
    )
    await a.handler.send_routed(
        path=path,
        target_eph_pk_b64=_mint_target_eph(c),
        inner_event_type=FederationEventType.SPACE_POST_CREATED,
        inner_payload={"post_id": "p2"},
        retain=False,
    )
    first, second = _routed_sends(a)
    assert first["payload"]["hop_nack"] is True
    assert "hop_nack" not in second["payload"]


@pytest.mark.parametrize(
    "result",
    [
        pytest.param(_dropped("c", "unknown_instance"), id="unknown_instance"),
        pytest.param(
            DeliveryResult(
                instance_id="c",
                ok=False,
                error=DELIVERY_ERROR_RELAY_TOO_LARGE,
                via="gfs_relay",
            ),
            id="relay_too_large",
        ),
        pytest.param(None, id="raised"),
    ],
)
async def test_flagged_forward_to_a_down_hop_nacks_the_previous_hop(
    result: DeliveryResult | None, caplog
):
    """A forward that can never be delivered and was not queued (no such
    household, a frame the relay can never carry, a send that raised) is
    hop-nacked back; the forward itself still asks for the outbox like any
    other (``queue=True``)."""
    a, b, c = _build_identity_chain(3)
    path = [a.instance_id, b.instance_id, c.instance_id]
    _forward_answers(b, c.instance_id, result)
    a.fed.peers.pop(b.instance_id)  # deliver a's leg to b by hand
    eph = _mint_target_eph(c)
    route_id = await a.handler.send_routed(
        path=path,
        target_eph_pk_b64=eph,
        inner_event_type=FederationEventType.SPACE_POST_CREATED,
        inner_payload={"post_id": "p1"},
    )
    leg = _routed_sends(a)[0]["payload"]
    a.fed.peers[b.instance_id] = b.handler
    b.fed.peers.pop(a.instance_id)  # observe b's nack, don't deliver it
    with caplog.at_level(logging.INFO, logger=_RS_LOGGER):
        await b.handler._on_routed(
            FederationEvent(
                msg_id="m-1",
                event_type=FederationEventType.SPACE_ROUTED,
                from_instance=a.instance_id,
                to_instance=b.instance_id,
                timestamp="2026-05-22T00:00:00Z",
                payload=leg,
            )
        )
        await _settle()
    forward = _routed_sends(b)
    assert len(forward) == 1
    assert forward[0]["queue"] is True
    assert forward[0]["payload"]["hop_nack"] is True
    why = "raised" if result is None else str(result.error)
    assert any(
        r.levelno == logging.INFO
        and "hop_down" in r.message
        and route_id[:8] in r.message
        and c.instance_id in r.message
        and why in r.message
        for r in caplog.records
    )
    nacks = _stale_sends(b)
    assert len(nacks) == 1
    assert nacks[0]["to"] == a.instance_id
    # A nack carries no space content — route repair only: evict-first.
    assert nacks[0]["row_key"].startswith(RELAYED_ROUTE_KEY_PREFIX)
    assert nacks[0]["payload"] == {
        "route_id": route_id,
        "path": path,
        "position": 1,
        "reason": "hop_down",
        "stale_eph_pk": eph,
    }


async def _relay_leg(
    a: _Node,
    b: _Node,
    c: _Node,
    *,
    drop_flag: bool = False,
    space_id: str | None = None,
) -> tuple[str, dict[str, Any]]:
    """a sends along [a, b, c]; the leg is handed to b by hand (with the
    flag stripped, as an older origin or relay sends it, when asked)."""
    path = [a.instance_id, b.instance_id, c.instance_id]
    a.fed.peers.pop(b.instance_id)
    route_id = await a.handler.send_routed(
        path=path,
        target_eph_pk_b64=_mint_target_eph(c),
        inner_event_type=FederationEventType.SPACE_POST_CREATED,
        inner_payload={"post_id": "p1"},
    )
    leg = dict(_routed_sends(a)[0]["payload"])
    if drop_flag:
        leg.pop("hop_nack")
    b.fed.peers.pop(a.instance_id)
    await b.handler._on_routed(
        FederationEvent(
            msg_id="m-1",
            event_type=FederationEventType.SPACE_ROUTED,
            from_instance=a.instance_id,
            to_instance=b.instance_id,
            timestamp="2026-05-22T00:00:00Z",
            payload=leg,
            space_id=space_id,
        )
    )
    await _settle()
    return route_id, leg


async def test_a_transit_leg_carries_its_own_evict_first_row_key():
    """A leg a relay passes on for a space it holds no seat in (pure
    transit) is queued (on a failed live send, or past the relay's budget)
    under a row key of its own under :data:`RELAYED_ROUTE_KEY_PREFIX`: the
    per-peer outbox cap then evicts it before any row of our own. One key
    per leg — the same on the live send and the outbox — and never shared
    by two legs (a key is latest-only per peer, so a shared one would drop
    the other leg). It labels the row only: the live send claims no
    latest-only state (``outbox_key`` stays unset)."""
    a, b, c = _build_identity_chain(3)
    await _relay_leg(a, b, c, space_id="sp-other")
    (first,) = _routed_sends(b)
    key = first["row_key"]
    assert first["outbox_key"] is None
    assert key.startswith(RELAYED_ROUTE_KEY_PREFIX)
    assert key.startswith(EVICT_FIRST_KEY_PREFIXES)
    a2, b2, c2 = _build_identity_chain(3)
    await _relay_leg(a2, b2, c2, space_id="sp-other")
    assert _routed_sends(b2)[0]["row_key"] not in (None, key)


async def test_a_member_relaying_its_own_spaces_leg_labels_nothing():
    """Members are equal on any path: a leg of a space this relay holds a
    seat in carries content of a member of it, so it keeps the ordinary
    row (no evict-first key) — never evicted before our own rows."""
    a, b, c = _build_identity_chain(3)
    b.fed.held_spaces.add("sp-ours")
    await _relay_leg(a, b, c, space_id="sp-ours")
    (first,) = _routed_sends(b)
    assert first["row_key"] is None


async def test_a_mesh_leg_naming_no_space_labels_nothing():
    """A mesh leg carries no plaintext ``space_id`` (encryption-first: the
    relay cannot tell whose space it is), so the relay cannot prove it is
    pure transit: fail toward the ordinary row."""
    a, b, c = _build_identity_chain(3)
    await _relay_leg(a, b, c)
    (first,) = _routed_sends(b)
    assert first["row_key"] is None


async def test_a_queued_transit_leg_keeps_its_row_key(monkeypatch):
    monkeypatch.setattr(routed_envelope_mod, "_MAX_QUEUED_FORWARD_BYTES", 1)
    a, b, c = _build_identity_chain(3)
    queued = _recording_queue(b)
    await _relay_leg(a, b, c, space_id="sp-other")
    (row,) = queued
    assert row["row_key"].startswith(RELAYED_ROUTE_KEY_PREFIX)


async def test_a_queued_member_leg_has_no_row_key(monkeypatch):
    monkeypatch.setattr(routed_envelope_mod, "_MAX_QUEUED_FORWARD_BYTES", 1)
    a, b, c = _build_identity_chain(3)
    b.fed.held_spaces.add("sp-ours")
    queued = _recording_queue(b)
    await _relay_leg(a, b, c, space_id="sp-ours")
    (row,) = queued
    assert row["row_key"] is None


async def test_unflagged_forward_is_queued_and_never_hop_nacked():
    """An envelope without the flag (an older origin, or an older relay
    behind us stripped it) keeps today's delivery: queued, no nack."""
    a, b, c = _build_identity_chain(3)
    _forward_answers(b, c.instance_id, _dropped("c", DELIVERY_ERROR_QUEUED))
    await _relay_leg(a, b, c, drop_flag=True)
    forward = _routed_sends(b)
    assert [f["queue"] for f in forward] == [True]
    assert "hop_nack" not in forward[0]["payload"]
    assert _stale_sends(b) == []


@pytest.mark.parametrize(
    "result",
    [
        pytest.param(
            DeliveryResult(
                instance_id="c",
                ok=False,
                status_code=429,
                error=DELIVERY_ERROR_QUEUED,
            ),
            id="inbox_429",
        ),
        pytest.param(
            DeliveryResult(
                instance_id="c",
                ok=False,
                status_code=429,
                error=DELIVERY_ERROR_RELAY_THROTTLED,
                via="gfs_relay",
            ),
            id="relay_throttled",
        ),
        pytest.param(
            DeliveryResult(
                instance_id="c", ok=False, status_code=503, error=DELIVERY_ERROR_QUEUED
            ),
            id="queued_in_outbox",
        ),
        pytest.param(
            DeliveryResult(instance_id="c", ok=True, via="gfs_relay"), id="gfs_202"
        ),
        pytest.param(
            DeliveryResult(instance_id="c", ok=True, via="https"), id="delivered"
        ),
    ],
)
async def test_flagged_forward_back_pressure_or_delivery_sends_no_nack(
    result: DeliveryResult,
):
    """Back-pressure, a failure our outbox took, a GFS 202, a delivery: no
    nack — the outbox heals a queued leg, as before."""
    a, b, c = _build_identity_chain(3)
    _forward_answers(b, c.instance_id, result)
    await _relay_leg(a, b, c)
    assert [f["queue"] for f in _routed_sends(b)] == [True]
    assert _stale_sends(b) == []


async def test_hop_down_at_origin_invalidates_and_retransmits_once(caplog):
    a, b, c, rs = _origin_with_route_service()
    path = [a.instance_id, b.instance_id, c.instance_id]
    a.fed.peers.clear()
    rs.discovery = (list(path), _mint_target_eph(c))
    route_id, eph, _ = await _send_under_dead_key(
        a, path, pin=c.fed.own_identity_pk.hex()
    )
    nack = _hop_down_nack(path=path, route_id=route_id, stale_pub=eph)
    with caplog.at_level(logging.DEBUG, logger=_RS_LOGGER):
        await _deliver_to_origin(a, nack)
        # A replay of the same nack changes nothing.
        await _deliver_to_origin(a, nack)
    assert any(
        "hop_down" in r.message and "rediscovered, retransmitted" in r.message
        for r in caplog.records
    )
    assert rs.invalidate_eph_calls == [(c.instance_id, eph)]
    assert len(_routed_sends(a)) == 2, "the original + one retransmit"
    assert route_id not in a.handler._pending_routed
    assert not any(r.levelno >= logging.WARNING for r in caplog.records)


async def test_hop_down_at_origin_mismatches_are_ignored():
    """Only a nack naming exactly our send — its route_id, the key we sealed
    under and the very path we sent along — touches the route."""
    a, b, c, d = _build_identity_chain(4)
    rs = _FakeRouteService(discovery=None)
    a.handler.attach_route_service(rs)  # type: ignore[arg-type]
    a.fed.peers.clear()
    path = [a.instance_id, b.instance_id, c.instance_id, d.instance_id]
    route_id, eph, _ = await _send_under_dead_key(a, path)
    _other_priv, other_pub = routed_crypto.generate_ephemeral_keypair()
    for nack in (
        _hop_down_nack(path=path, route_id=route_id, stale_pub=other_pub),
        _hop_down_nack(path=path, route_id="f" * 32, stale_pub=eph),
        _hop_down_nack(
            path=[a.instance_id, b.instance_id, d.instance_id],
            route_id=route_id,
            stale_pub=eph,
        ),
    ):
        # Each mismatch alone; a fresh dedup slot each time.
        a.handler._seen_nacks.clear()
        await _deliver_to_origin(a, nack)
    assert rs.invalidate_eph_calls == []
    assert rs.discover_calls == []
    assert route_id in a.handler._pending_routed
    assert len(_routed_sends(a)) == 1


@pytest.mark.parametrize("reason", ["bogus", "", 1, None])
async def test_nack_with_an_unknown_reason_is_rejected(reason: object):
    """``reason`` absent → the target's signed nack; ``"hop_down"`` → a
    relay's; anything else is dropped (no fallback) — even when the rest
    is a perfectly signed stale nack."""
    a, b, c, rs = _origin_with_route_service()
    path = [a.instance_id, b.instance_id, c.instance_id]
    a.fed.peers.clear()
    rs.discovery = (list(path), _mint_target_eph(c))
    route_id, dead_pub, _ = await _send_under_dead_key(
        a, path, pin=c.fed.own_identity_pk.hex()
    )
    nack = _origin_nack(target=c, path=path, route_id=route_id, stale_pub=dead_pub)
    nack["reason"] = reason
    await _deliver_to_origin(a, nack)
    assert rs.invalidate_eph_calls == []
    assert route_id in a.handler._pending_routed
    # Nor does a relay pass it on.
    b.fed.peers.clear()
    relay_nack = _signed_nack(
        target=c, path=path, route_id=route_id, stale_pub=dead_pub
    ) | {"reason": reason}
    await b.handler._on_route_stale(
        _nack_event(relay_nack, from_instance=c.instance_id, to_instance=b.instance_id)
    )
    await _settle()
    assert _stale_sends(b) == []


async def test_relay_walks_a_hop_down_nack_back_without_a_signature():
    a, b, c, d = _build_identity_chain(4)
    path = [a.instance_id, b.instance_id, c.instance_id, d.instance_id]
    b.fed.peers.clear()
    nack = _hop_down_nack(path=path, route_id="e" * 32, stale_pub="x" * 43, position=2)
    await b.handler._on_route_stale(
        _nack_event(nack, from_instance=c.instance_id, to_instance=b.instance_id)
    )
    await _settle()
    sent = _stale_sends(b)
    assert len(sent) == 1
    assert sent[0]["to"] == a.instance_id
    assert sent[0]["payload"] == nack | {"position": 1}


async def test_a_down_hop_mid_route_makes_the_origin_reroute():
    """End to end over four households: c cannot reach d (unpaired since),
    so c nacks hop_down; b walks it back; a invalidates and re-sends the
    same item over a fresh route [a, b, d] — d gets it once."""
    a, b, c, d = _build_identity_chain(4)
    rs = _FakeRouteService()
    a.handler.attach_route_service(rs)  # type: ignore[arg-type]
    _forward_answers(c, d.instance_id, _dropped("d", "unknown_instance"))
    rs.discovery = ([a.instance_id, b.instance_id, d.instance_id], _mint_target_eph(d))
    route_id = await a.handler.send_routed(
        path=[a.instance_id, b.instance_id, c.instance_id, d.instance_id],
        target_eph_pk_b64=_mint_target_eph(d),
        inner_event_type=FederationEventType.SPACE_POST_CREATED,
        inner_payload={"post_id": "p1"},
    )
    await _settle(80)
    assert [n["payload"]["reason"] for n in _stale_sends(c)] == ["hop_down"]
    assert len(_stale_sends(b)) == 1
    assert rs.discover_calls == [d.instance_id]
    assert route_id not in a.handler._pending_routed
    assert len(d.dispatched) == 1
    assert d.dispatched[0].payload == {"post_id": "p1"}
    assert d.dispatched[0].routed_path == [a.instance_id, b.instance_id, d.instance_id]


@pytest.mark.parametrize("queued", [True, False])
async def test_flagged_leg_past_the_budget_nacks_only_when_the_outbox_refuses(
    monkeypatch, queued: bool
):
    """Past the relay's in-memory budget a flagged leg goes to the outbox:
    back-pressure, no nack. Only when the outbox cannot take it (no such
    household) is the previous hop told."""
    monkeypatch.setattr(routed_envelope_mod, "_MAX_QUEUED_FORWARD_BYTES", 1)
    a, b, c = _build_identity_chain(3)
    rows: list[tuple[str, FederationEventType, dict[str, Any]]] = []

    async def _queue_relayed(
        to_instance_id: str,
        *,
        event_type: FederationEventType,
        payload: dict,
        **kw: Any,
    ) -> bool:
        rows.append((to_instance_id, event_type, payload))
        return queued

    b.fed.queue_relayed = _queue_relayed  # type: ignore[attr-defined]
    await _relay_leg(a, b, c)
    assert _routed_sends(b) == []
    assert rows[0][:2] == (c.instance_id, FederationEventType.SPACE_ROUTED)
    if queued:
        assert len(rows) == 1
    else:
        # Still over budget: the nack itself goes the outbox's way too.
        assert [(r[0], r[1], r[2]["reason"]) for r in rows[1:]] == [
            (a.instance_id, FederationEventType.SPACE_ROUTE_STALE, "hop_down")
        ]


# ── Review round: duplicates, the queued-window cap, nack slots ────────


def _four_with_route_service() -> tuple[_Node, _Node, _Node, _Node, _FakeRouteService]:
    a, b, c, d = _build_identity_chain(4)
    rs = _FakeRouteService()
    rs.pins[d.instance_id] = d.fed.own_identity_pk.hex()
    a.handler.attach_route_service(rs)  # type: ignore[arg-type]
    return a, b, c, d, rs


async def test_a_hop_down_after_the_hop_took_it_does_not_dispatch_twice():
    """Fable E1: c passed the envelope on to d (d dispatched it), and then
    a hop_down nack still reached a (an on-path relay lying, or a forward
    that timed out after d took it). a retransmits — the retry names the
    route it repeats inside its seal, and d, which took that route, drops
    it: the item is dispatched once, not twice. (d at v_99: an older target
    gets no ``retry_of``.)"""
    a, b, c, d, rs = _four_with_route_service()
    a.fed.peer_versions[d.instance_id] = FederationCapability.MIN_FOR_ROUTED_RETRY_BOUND
    path = [a.instance_id, b.instance_id, c.instance_id, d.instance_id]
    eph = _mint_target_eph(d)
    rs.discovery = ([a.instance_id, b.instance_id, d.instance_id], eph)
    route_id = await a.handler.send_routed(
        path=path,
        target_eph_pk_b64=eph,
        inner_event_type=FederationEventType.SPACE_POST_CREATED,
        inner_payload={"post_id": "p1"},
        target_identity_pk=d.fed.own_identity_pk.hex(),
    )
    await _settle(80)
    assert len(d.dispatched) == 1
    await b.handler._on_route_stale(
        _nack_event(
            _hop_down_nack(path=path, route_id=route_id, stale_pub=eph, position=2),
            from_instance=c.instance_id,
            to_instance=b.instance_id,
        )
    )
    await _settle(80)
    assert len(_routed_sends(a)) == 2, "the retransmit went out"
    assert len(d.dispatched) == 1


async def test_a_late_original_after_its_retransmit_is_not_dispatched_again():
    """The other order: the retransmit reaches d first, the original copy
    (held up on c) later. d claimed both route ids with the retransmit, so
    the original is dropped. (d at v_99, as above.)"""
    a, b, c, d, rs = _four_with_route_service()
    a.fed.peer_versions[d.instance_id] = FederationCapability.MIN_FOR_ROUTED_RETRY_BOUND
    path = [a.instance_id, b.instance_id, c.instance_id, d.instance_id]
    eph = _mint_target_eph(d)
    rs.discovery = ([a.instance_id, b.instance_id, d.instance_id], eph)
    held: list[dict[str, Any]] = []
    original = c.fed.send_event

    async def _hold(**kw: Any) -> Any:
        if kw["to_instance_id"] == d.instance_id:
            held.append(kw["payload"])
            return DeliveryResult(instance_id=d.instance_id, ok=True, via="https")
        return await original(**kw)

    c.fed.send_event = _hold  # type: ignore[method-assign]
    route_id = await a.handler.send_routed(
        path=path,
        target_eph_pk_b64=eph,
        inner_event_type=FederationEventType.SPACE_POST_CREATED,
        inner_payload={"post_id": "p1"},
        target_identity_pk=d.fed.own_identity_pk.hex(),
    )
    await _settle(80)
    assert len(held) == 1 and d.dispatched == []
    await b.handler._on_route_stale(
        _nack_event(
            _hop_down_nack(path=path, route_id=route_id, stale_pub=eph, position=2),
            from_instance=c.instance_id,
            to_instance=b.instance_id,
        )
    )
    await _settle(80)
    assert len(d.dispatched) == 1
    await d.handler._on_routed(
        FederationEvent(
            msg_id="m-late",
            event_type=FederationEventType.SPACE_ROUTED,
            from_instance=c.instance_id,
            to_instance=d.instance_id,
            timestamp="2026-05-22T00:00:00Z",
            payload=held[0],
        )
    )
    await _settle()
    assert len(d.dispatched) == 1


async def test_the_queued_window_has_a_cap_so_live_records_survive(monkeypatch):
    """Fable I3: records held for a day must not crowd out the live ones.
    Past ``_MAX_QUEUED_PENDING_ROUTED`` a queued send keeps the normal
    window; with the cap full, a live send's record survives the pending
    cap and its nack is honoured."""
    monkeypatch.setattr(routed_envelope_mod, "_MAX_QUEUED_PENDING_ROUTED", 2)
    monkeypatch.setattr(routed_envelope_mod, "_MAX_PENDING_ROUTED", 4)
    a, b, c, rs = _origin_with_route_service()
    path = [a.instance_id, b.instance_id, c.instance_id]
    a.fed.peers.clear()
    rs.discovery = (list(path), _mint_target_eph(c))
    queued = DeliveryResult(instance_id=b.instance_id, ok=True, via="gfs_relay")
    ids = [(await _send_with_first_leg(a, path, queued))[0] for _ in range(3)]
    windows = [a.handler._pending_routed[r].expires_at for r in ids]
    assert windows[2] < windows[0], "the third queued send keeps the normal window"
    live = DeliveryResult(instance_id=b.instance_id, ok=True, via="https")
    route_id, dead_pub, _t0 = await _send_with_first_leg(a, path, live)
    # The next send prunes to the cap: the live record must be kept.
    await _send_with_first_leg(a, path, live)
    assert route_id in a.handler._pending_routed
    await _deliver_to_origin(
        a, _origin_nack(target=c, path=path, route_id=route_id, stale_pub=dead_pub)
    )
    assert rs.invalidated == [c.instance_id]


async def test_a_large_queued_inner_keeps_the_normal_window():
    """Only the always-kept class (≤ 64 KiB) gets the queued window."""
    a, b, c, _rs = _origin_with_route_service()
    path = [a.instance_id, b.instance_id, c.instance_id]
    a.fed.peers.clear()
    queued = DeliveryResult(instance_id=b.instance_id, ok=True, via="gfs_relay")

    async def _first_leg(**kw: Any) -> DeliveryResult:
        return queued

    t0 = time.monotonic()
    with patch.object(a.fed, "send_event", _first_leg):
        route_id, _dead, _ = await _send_under_dead_key(
            a,
            path,
            payload={"post_id": "p1", "body": "x" * (_MAX_RETAINED_INNER_BYTES + 1)},
        )
    assert a.handler._pending_routed[route_id].expires_at == pytest.approx(
        t0 + _PENDING_ROUTED_TTL_S, abs=0.5
    )


async def test_a_relay_too_large_first_leg_is_not_read_as_queued():
    """A GFS-relay refusal (too large: never sent, never queued) carries
    ``via="gfs_relay"`` with ``ok=False`` — not a 202, so no queued window."""
    a, b, c, _rs = _origin_with_route_service()
    path = [a.instance_id, b.instance_id, c.instance_id]
    a.fed.peers.clear()
    refused = DeliveryResult(
        instance_id=b.instance_id,
        ok=False,
        error=DELIVERY_ERROR_RELAY_TOO_LARGE,
        via="gfs_relay",
    )
    route_id, _dead, t0 = await _send_with_first_leg(a, path, refused)
    assert a.handler._pending_routed[route_id].expires_at == pytest.approx(
        t0 + _PENDING_ROUTED_TTL_S, abs=0.5
    )


async def test_a_bad_nack_at_the_origin_does_not_burn_the_slot_for_the_real_one():
    """Fable M2: a forged stale nack, or a hop_down naming another key, must
    not take the origin's dedup slot — the genuine nack after it is
    honoured."""
    a, b, c, rs = _origin_with_route_service()
    path = [a.instance_id, b.instance_id, c.instance_id]
    a.fed.peers.clear()
    rs.discovery = (list(path), _mint_target_eph(c))
    route_id, dead_pub, _ = await _send_under_dead_key(
        a, path, pin=c.fed.own_identity_pk.hex()
    )
    forged = _origin_nack(
        target=c,
        path=path,
        route_id=route_id,
        stale_pub=dead_pub,
        sig=routed_crypto.sign_route_stale(
            seed=generate_identity_keypair().private_key,
            route_id=route_id,
            stale_eph_pk_b64=dead_pub,
        ),
    )
    _p, other_pub = routed_crypto.generate_ephemeral_keypair()
    await _deliver_to_origin(a, forged)
    await _deliver_to_origin(
        a, _hop_down_nack(path=path, route_id=route_id, stale_pub=other_pub)
    )
    assert rs.invalidated == []
    await _deliver_to_origin(
        a, _origin_nack(target=c, path=path, route_id=route_id, stale_pub=dead_pub)
    )
    assert rs.invalidated == [c.instance_id]
    assert len(_routed_sends(a)) == 2


@pytest.mark.parametrize("route_id", ["x" * 65, "bad\nid", "ab" * 4 + ":" + "cd" * 4])
async def test_a_nack_with_an_implausible_route_id_takes_no_slot(route_id: str):
    """Fable M3: a route id ``send_routed`` could never have minted is
    dropped before any dedup slot is taken."""
    a, b, c, d = _build_identity_chain(4)
    path = [a.instance_id, b.instance_id, c.instance_id, d.instance_id]
    b.fed.peers.clear()
    await b.handler._on_route_stale(
        _nack_event(
            _hop_down_nack(path=path, route_id=route_id, stale_pub="k", position=2),
            from_instance=c.instance_id,
            to_instance=b.instance_id,
        )
    )
    await _settle()
    assert route_id not in b.handler._seen_nacks
    assert _stale_sends(b) == []


async def _one_hop_retry(
    retry_of: str,
    *,
    target_version: int | None = FederationCapability.MIN_FOR_ROUTED_RETRY_BOUND,
) -> tuple[_Node, dict[str, Any], str]:
    """a sends a retransmit naming *retry_of* straight to c ([a, c]); the
    leg is captured (not delivered). Returns ``(c, leg, route_id)``.
    *target_version*: the version a holds for c (default v_99, the only
    version that gets ``retry_of``; ``None`` = unknown, the fake's
    default)."""
    a, _b, c = _build_identity_chain(3)
    a.fed.peers.clear()
    if target_version is not None:
        a.fed.peer_versions[c.instance_id] = target_version
    route_id = await a.handler.send_routed(
        path=[a.instance_id, c.instance_id],
        target_eph_pk_b64=_mint_target_eph(c),
        inner_event_type=FederationEventType.SPACE_POST_CREATED,
        inner_payload={"post_id": "p1"},
        is_retry=True,
        retry_of=retry_of,
    )
    return c, _routed_sends(a)[0]["payload"], route_id


async def _deliver_leg(c: _Node, leg: dict[str, Any]) -> None:
    await c.handler._on_routed(
        FederationEvent(
            msg_id="m-leg",
            event_type=FederationEventType.SPACE_ROUTED,
            from_instance=leg["path"][0],
            to_instance=c.instance_id,
            timestamp="2026-05-22T00:00:00Z",
            payload=leg,
        )
    )


async def test_a_tampered_retry_of_is_dropped_and_claims_nothing():
    c, leg, _route_id = await _one_hop_retry("a" * 32)
    sealed = dict(leg["sealed"])
    retry = sealed[routed_crypto.ROUTED_RETRY_OF_FIELD]
    sealed[routed_crypto.ROUTED_RETRY_OF_FIELD] = retry[:-2] + (
        "AA" if not retry.endswith("AA") else "BB"
    )
    await _deliver_leg(c, leg | {"sealed": sealed})
    assert c.dispatched == []
    assert not c.fed.__dict__.get("claimed")


async def test_an_implausible_retry_of_is_dropped_before_any_claim():
    """A ``retry_of`` ``send_routed`` could never have minted (too long) is
    dropped before the envelope's own route id is claimed."""
    c, leg, _route_id = await _one_hop_retry("x" * 65)
    await _deliver_leg(c, leg)
    assert c.dispatched == []
    assert not c.fed.__dict__.get("claimed")


# ── v_99: retry_of bound into the body's AAD; claims per origin ────────


def _strip_retry_of(leg: dict[str, Any]) -> dict[str, Any]:
    sealed = {
        k: v
        for k, v in leg["sealed"].items()
        if k != routed_crypto.ROUTED_RETRY_OF_FIELD
    }
    return leg | {"sealed": sealed}


async def test_v99_a_relay_that_strips_retry_of_gets_no_second_dispatch():
    """A relay on both the original and the retransmit path drops the
    retransmit's ``retry_of`` box: at a v_99 target the body was sealed with
    it bound into its AAD, so it no longer opens — nothing dispatched,
    nothing claimed (before v_99 the target took the item a second time)."""
    c, leg, _route_id = await _one_hop_retry(
        "a" * 32, target_version=FederationCapability.MIN_FOR_ROUTED_RETRY_BOUND
    )
    await _deliver_leg(c, _strip_retry_of(leg))
    await _settle()
    assert c.dispatched == []
    assert not c.fed.__dict__.get("claimed")


async def test_v99_a_bound_retransmit_is_taken_and_claimed_under_its_origin():
    c, leg, route_id = await _one_hop_retry(
        "a" * 32, target_version=FederationCapability.MIN_FOR_ROUTED_RETRY_BOUND
    )
    origin = leg["path"][0]
    await _deliver_leg(c, leg)
    await _settle()
    assert len(c.dispatched) == 1
    assert c.fed.__dict__["claimed"] == {(origin, route_id), (origin, "a" * 32)}


@pytest.mark.parametrize(
    "version",
    [FederationCapability.MIN_FOR_ROUTED_RETRY_BOUND - 1, None],
    ids=["v98", "unknown"],
)
async def test_a_target_below_v99_or_of_unknown_version_gets_no_retry_of(
    version: int | None,
):
    """``retry_of`` (#1467) never shipped in a release, so an older target
    never relied on it: it gets no box at all, and the body opens under the
    AAD it knows. (A relay on both paths can still have it take an item
    twice — as in every release so far.)"""
    c, leg, route_id = await _one_hop_retry("a" * 32, target_version=version)
    sealed = leg["sealed"]
    assert routed_crypto.ROUTED_RETRY_OF_FIELD not in sealed
    _suite, body = routed_crypto.unseal_inner_body(
        sealed=sealed,
        target_eph_priv_b64=c.target_eph_store[sealed["target_eph_pk"]],
        route_id=route_id,
        inner_event_type=FederationEventType.SPACE_POST_CREATED.value,
    )
    assert json.loads(body) == {"post_id": "p1"}


async def test_a_v99_target_gets_retry_of_bound_into_the_body():
    c, leg, route_id = await _one_hop_retry("a" * 32)
    sealed = leg["sealed"]
    assert routed_crypto.ROUTED_RETRY_OF_FIELD in sealed
    with pytest.raises(InvalidTag):
        routed_crypto.unseal_inner_body(
            sealed=sealed,
            target_eph_priv_b64=c.target_eph_store[sealed["target_eph_pk"]],
            route_id=route_id,
            inner_event_type=FederationEventType.SPACE_POST_CREATED.value,
        )


async def test_a_retry_of_box_grafted_beside_an_unbound_body_is_dropped():
    """No unbound fallback: a box next to a body sealed without it (built
    here with the origin's own ephemeral key) does not open — nothing
    dispatched, nothing claimed."""
    a, _b, c = _build_identity_chain(3)
    a.fed.peers.clear()
    a.fed.peer_versions[c.instance_id] = FederationCapability.MIN_FOR_ROUTED_RETRY_BOUND
    target_pk = _mint_target_eph(c)
    route_id = await a.handler.send_routed(
        path=[a.instance_id, c.instance_id],
        target_eph_pk_b64=target_pk,
        inner_event_type=FederationEventType.SPACE_POST_CREATED,
        inner_payload={"post_id": "p1"},
    )
    leg = _routed_sends(a)[0]["payload"]
    origin_priv, origin_pub, _exp = a.handler._origin_eph_state[route_id]
    box = routed_crypto.seal_inner_body(
        body=b"{}",
        body_suite=EVENT_BODY_SUITE_JSON,
        origin_eph_priv_b64=origin_priv,
        origin_eph_pub_b64=origin_pub,
        target_eph_pub_b64=target_pk,
        route_id=route_id,
        inner_event_type=FederationEventType.SPACE_POST_CREATED.value,
        retry_of="a" * 32,
    )[routed_crypto.ROUTED_RETRY_OF_FIELD]
    grafted = leg | {
        "sealed": leg["sealed"] | {routed_crypto.ROUTED_RETRY_OF_FIELD: box}
    }
    await _deliver_leg(c, grafted)
    await _settle()
    assert c.dispatched == []
    assert not c.fed.__dict__.get("claimed")


async def test_v99_a_route_id_claimed_by_another_origin_does_not_suppress_it():
    """A household that saw a route id as a relay sends its own SPACE_ROUTED
    under it first: the claim is per origin, so the real route is taken."""
    c, leg, route_id = await _one_hop_retry(
        "a" * 32, target_version=FederationCapability.MIN_FOR_ROUTED_RETRY_BOUND
    )
    assert await c.fed.claim_routed("someone-else", route_id)
    assert await c.fed.claim_routed("someone-else", "a" * 32)
    await _deliver_leg(c, leg)
    await _settle()
    assert len(c.dispatched) == 1


async def test_an_unknown_kem_suite_is_logged_as_a_refused_blob(monkeypatch, caplog):
    """An unknown ``kem_suite`` refuses the whole sealed blob (the box's key
    comes from the body's KEM): the log says so, not "retry_of does not
    open"."""
    c, leg, _route_id = await _one_hop_retry("a" * 32)

    def _unknown(**_kw: Any) -> str | None:
        raise routed_crypto.UnsupportedKemSuite("unknown kem_suite: 'rot13'")

    monkeypatch.setattr(routed_crypto, "unseal_retry_of", _unknown)
    with caplog.at_level(logging.WARNING):
        await _deliver_leg(c, leg)
    assert c.dispatched == []
    assert "sealed blob refused" in caplog.text
    assert "retry_of does not open" not in caplog.text


async def test_a_junk_reply_does_not_burn_the_origins_reply_state():
    """Hardening M4: an on-path household that knows the route id sends a
    reply that does not open (signed by itself, so it passes the origin
    check). The origin's one-shot reply state survives it, and the target's
    genuine reply is still taken."""
    nodes = _build_chain(["a", "b", "c"])
    await nodes["a"].handler.send_routed(
        path=["a", "b", "c"],
        target_eph_pk_b64=_mint_target_eph(nodes["c"]),
        inner_event_type=FederationEventType.SPACE_INVITE_TOKEN_REDEEM,
        inner_payload={"redeem_nonce": "n1"},
    )
    await _settle()
    route_id = nodes["c"].dispatched[0].routed_route_id
    assert route_id is not None
    _priv, junk_pub = routed_crypto.generate_ephemeral_keypair()
    junk_sealed = {
        "kem_suite": "x25519",
        "origin_eph_pk": junk_pub,
        "target_eph_pk": junk_pub,
        "nonce": "AAAAAAAAAAAAAAAA",
        "ciphertext": "AAAAAAAAAAAAAAAAAAAAAA",
    }
    inner_type = FederationEventType.SPACE_INVITE_TOKEN_REDEEM_ACK.value
    nodes["b"].handler._attach_origin_auth(
        sealed=junk_sealed,
        route_id=route_id,
        direction="reply",
        path=["b", "a"],
        inner_event_type=inner_type,
    )
    await nodes["a"].handler._on_routed(
        FederationEvent(
            msg_id="m-junk-reply",
            event_type=FederationEventType.SPACE_ROUTED,
            from_instance="b",
            to_instance="a",
            timestamp="2026-05-22T00:00:00Z",
            payload={
                "route_id": route_id,
                "path": ["b", "a"],
                "position": 0,
                "direction": "reply",
                "inner_event_type": inner_type,
                "sealed": junk_sealed,
            },
        )
    )
    assert route_id in nodes["a"].handler._origin_eph_state
    await nodes["c"].handler.send_routed_reply(
        origin="a",
        route_id=route_id,
        inner_event_type=FederationEventType.SPACE_INVITE_TOKEN_REDEEM_ACK,
        inner_payload={"redeem_nonce": "n1"},
    )
    await _settle()
    acks = [
        e
        for e in nodes["a"].dispatched
        if e.event_type is FederationEventType.SPACE_INVITE_TOKEN_REDEEM_ACK
    ]
    assert [e.payload for e in acks] == [{"redeem_nonce": "n1"}]
    # Taken once: the state went with the reply that opened.
    assert route_id not in nodes["a"].handler._origin_eph_state


async def test_v99_two_retransmits_of_one_route_dispatch_once_at_the_target():
    """Hardening M5: the immediate retransmit after a nack and the deferred
    one both name the same original (``retry_of``) under new route ids; the
    target dispatches the item at most once."""
    a, _b, c = _build_identity_chain(3)
    a.fed.peers.clear()
    a.fed.peer_versions[c.instance_id] = FederationCapability.MIN_FOR_ROUTED_RETRY_BOUND
    original = "e" * 32
    for _attempt in ("immediate", "deferred"):
        await a.handler.send_routed(
            path=[a.instance_id, c.instance_id],
            target_eph_pk_b64=_mint_target_eph(c),
            inner_event_type=FederationEventType.SPACE_POST_CREATED,
            inner_payload={"post_id": "p1"},
            is_retry=True,
            retry_of=original,
        )
    first, second = (s["payload"] for s in _routed_sends(a))
    assert first["route_id"] != second["route_id"]
    await _deliver_leg(c, first)
    await _deliver_leg(c, second)
    await _settle()
    assert len(c.dispatched) == 1
    assert (a.instance_id, original) in c.fed.__dict__["claimed"]


# ── v_99: a relay's queued leg keeps the origin's record (hop_queued) ──

_QUEUED_RELAY_LEGS = [
    pytest.param(
        DeliveryResult(
            instance_id="c", ok=False, status_code=429, error=DELIVERY_ERROR_QUEUED
        ),
        id="inbox_429",
    ),
    pytest.param(
        DeliveryResult(
            instance_id="c",
            ok=False,
            status_code=429,
            error=DELIVERY_ERROR_RELAY_THROTTLED,
            via="gfs_relay",
        ),
        id="relay_throttled",
    ),
    pytest.param(
        DeliveryResult(
            instance_id="c", ok=False, status_code=503, error=DELIVERY_ERROR_QUEUED
        ),
        id="queued_in_outbox",
    ),
    pytest.param(
        DeliveryResult(instance_id="c", ok=True, via="gfs_relay"), id="gfs_202"
    ),
]


def _at_version(version: int, *nodes: _Node) -> None:
    """Every node holds every other at *version*."""
    for node in nodes:
        for other in nodes:
            if other is not node:
                node.fed.peer_versions[other.instance_id] = version


def _at_v99(*nodes: _Node) -> None:
    _at_version(FederationCapability.MIN_FOR_ROUTE_QUEUED_NACK, *nodes)


def _hop_queued_nack(
    *, path: list[str], route_id: str, stale_pub: str, position: int = 1
) -> dict[str, Any]:
    return _hop_down_nack(
        path=path, route_id=route_id, stale_pub=stale_pub, position=position
    ) | {"reason": "hop_queued"}


@pytest.mark.parametrize("leg_result", _QUEUED_RELAY_LEGS)
async def test_v99_a_relays_queued_leg_keeps_the_origins_record_for_a_late_nack(
    leg_result: DeliveryResult, caplog
):
    """Item 2: b's own leg to c is only queued, so it may land after c's key
    expired. b walks ``hop_queued`` back; a keeps its record for the queue's
    life without consuming it, invalidating or retransmitting — and c's
    signed stale nack an hour later still re-routes and retransmits once
    (before: the record was gone after 270 s and the nack dropped at DEBUG)."""
    a, b, c, rs = _origin_with_route_service()
    _at_v99(a, b, c)
    path = [a.instance_id, b.instance_id, c.instance_id]
    _forward_answers(b, c.instance_id, leg_result)
    t0 = time.monotonic()
    with caplog.at_level(logging.INFO, logger=_RS_LOGGER):
        route_id, dead_pub, _ = await _send_under_dead_key(
            a, path, pin=c.fed.own_identity_pk.hex()
        )
        await _settle(80)
    nacks = _stale_sends(b)
    assert [n["payload"] for n in nacks] == [
        _hop_queued_nack(path=path, route_id=route_id, stale_pub=dead_pub)
    ]
    assert nacks[0]["to"] == a.instance_id
    pending = a.handler._pending_routed[route_id]
    assert pending.queued_window
    assert pending.expires_at == pytest.approx(
        t0 + routed_envelope_mod._QUEUED_PENDING_ROUTED_TTL_S, abs=1.0
    )
    assert rs.invalidate_eph_calls == []
    assert rs.discover_calls == []
    assert len(_routed_sends(a)) == 1
    assert any("hop_queued" in r.message for r in caplog.records)
    # c's late signed stale nack (sealed key long gone) is still honoured.
    a.fed.peers.clear()
    rs.discovery = (list(path), _mint_target_eph(c))
    late = 3600.0
    assert late > _PENDING_ROUTED_TTL_S
    with patch.object(routed_envelope_mod.time, "monotonic", lambda: t0 + late):
        await _deliver_to_origin(
            a, _origin_nack(target=c, path=path, route_id=route_id, stale_pub=dead_pub)
        )
    assert rs.invalidated == [c.instance_id]
    assert len(_routed_sends(a)) == 2, "the original + one retransmit"
    assert route_id not in a.handler._pending_routed


async def test_without_hop_queued_a_late_nack_after_a_queued_relay_leg_is_lost():
    """The control: b's previous hop is below v_99, so b sends no
    ``hop_queued`` and a's record keeps the route-cache window — c's late
    nack finds nothing (healed only by §25.6 sync, as before v_99)."""
    a, b, c, rs = _origin_with_route_service()
    _at_v99(a, b, c)
    b.fed.peer_versions[a.instance_id] = (
        FederationCapability.MIN_FOR_ROUTE_QUEUED_NACK - 1
    )
    path = [a.instance_id, b.instance_id, c.instance_id]
    _forward_answers(b, c.instance_id, _dropped("c", DELIVERY_ERROR_QUEUED))
    t0 = time.monotonic()
    route_id, dead_pub, _ = await _send_under_dead_key(
        a, path, pin=c.fed.own_identity_pk.hex()
    )
    await _settle(80)
    assert _stale_sends(b) == []
    assert not a.handler._pending_routed[route_id].queued_window
    with patch.object(
        routed_envelope_mod.time, "monotonic", lambda: t0 + _PENDING_ROUTED_TTL_S + 1
    ):
        await _deliver_to_origin(
            a, _origin_nack(target=c, path=path, route_id=route_id, stale_pub=dead_pub)
        )
    assert rs.invalidated == []
    assert len(_routed_sends(a)) == 1


async def test_v99_an_unflagged_queued_leg_sends_no_hop_queued():
    """No ``hop_nack`` flag (an older origin, or an older relay behind us
    dropped it): no hop nack of either kind."""
    a, b, c = _build_identity_chain(3)
    _at_v99(a, b, c)
    _forward_answers(b, c.instance_id, _dropped("c", DELIVERY_ERROR_QUEUED))
    await _relay_leg(a, b, c, drop_flag=True)
    assert _stale_sends(b) == []


@pytest.mark.parametrize(
    ("leg_result", "reasons"),
    [
        pytest.param(
            DeliveryResult(instance_id="c", ok=True, via="https"), [], id="delivered"
        ),
        pytest.param(
            _dropped("c", "unknown_instance"), ["hop_down"], id="undeliverable"
        ),
        pytest.param(None, ["hop_down"], id="raised"),
    ],
)
async def test_v99_a_delivered_or_undeliverable_leg_sends_no_hop_queued(
    leg_result: DeliveryResult | None, reasons: list[str]
):
    a, b, c = _build_identity_chain(3)
    _at_v99(a, b, c)
    _forward_answers(b, c.instance_id, leg_result)
    await _relay_leg(a, b, c)
    assert [n["payload"]["reason"] for n in _stale_sends(b)] == reasons


async def test_v99_a_leg_the_outbox_took_past_the_budget_sends_hop_queued(
    monkeypatch,
):
    """Past the relay's in-memory budget the outbox takes the leg: queued,
    so the origin is told ``hop_queued`` (the nack itself queued too)."""
    monkeypatch.setattr(routed_envelope_mod, "_MAX_QUEUED_FORWARD_BYTES", 1)
    a, b, c = _build_identity_chain(3)
    _at_v99(a, b, c)
    rows: list[tuple[str, FederationEventType, dict[str, Any]]] = []

    async def _queue_relayed(
        to_instance_id: str,
        *,
        event_type: FederationEventType,
        payload: dict,
        **kw: Any,
    ) -> bool:
        rows.append((to_instance_id, event_type, payload))
        return True

    b.fed.queue_relayed = _queue_relayed  # type: ignore[attr-defined]
    await _relay_leg(a, b, c)
    assert [(r[0], r[1], r[2].get("reason")) for r in rows] == [
        (c.instance_id, FederationEventType.SPACE_ROUTED, None),
        (a.instance_id, FederationEventType.SPACE_ROUTE_STALE, "hop_queued"),
    ]


async def test_v99_hop_queued_goes_once_per_route_from_a_relay():
    a, b, c = _build_identity_chain(3)
    _at_v99(a, b, c)
    nack = routed_envelope_mod._HopNack(
        previous_hop=a.instance_id,
        route_id="ab" * 16,
        path=(a.instance_id, b.instance_id, c.instance_id),
        position=1,
        stale_eph_pk="k",
    )
    b.fed.peers.clear()
    for _ in range(2):
        await b.handler._send_hop_nack(
            nack, c.instance_id, "queued", reason="hop_queued"
        )
    await _settle()
    assert len(_stale_sends(b)) == 1


async def test_v99_a_relay_walks_hop_queued_back_only_to_a_v99_hop(caplog):
    a, b, c, d = _build_identity_chain(4)
    path = [a.instance_id, b.instance_id, c.instance_id, d.instance_id]
    nack = _hop_queued_nack(
        path=path, route_id="e" * 32, stale_pub="x" * 43, position=2
    )
    for version, walked in (
        (FederationCapability.MIN_FOR_ROUTE_QUEUED_NACK - 1, 0),
        (FederationCapability.MIN_FOR_ROUTE_QUEUED_NACK, 1),
    ):
        b.fed.sent.clear()
        b.handler._seen_nacks.clear()
        b.fed.peers.clear()
        b.fed.peer_versions[a.instance_id] = version
        with caplog.at_level(logging.INFO, logger=_RS_LOGGER):
            await b.handler._on_route_stale(
                _nack_event(
                    nack, from_instance=c.instance_id, to_instance=b.instance_id
                )
            )
        await _settle()
        sent = _stale_sends(b)
        assert len(sent) == walked
        if not walked:
            assert any(
                r.levelno == logging.INFO and "pre-v_99" in r.message
                for r in caplog.records
            ), "the end of a hop_queued walk-back is visible at INFO"
    assert sent[0]["to"] == a.instance_id
    assert sent[0]["payload"] == nack | {"position": 1}


async def test_v99_a_walked_hop_queued_does_not_suppress_the_later_stale_nack():
    """A relay that walked ``hop_queued`` back still walks the target's
    signed stale nack for the same route (separate dedup slots)."""
    a, b, c, d = _build_identity_chain(4)
    _at_v99(a, b, c, d)
    path = [a.instance_id, b.instance_id, c.instance_id, d.instance_id]
    b.fed.peers.clear()
    route_id = "e" * 32
    for nack in (
        _hop_queued_nack(path=path, route_id=route_id, stale_pub="k", position=2),
        _signed_nack(target=d, path=path, route_id=route_id, stale_pub="k", position=2),
    ):
        await b.handler._on_route_stale(
            _nack_event(nack, from_instance=c.instance_id, to_instance=b.instance_id)
        )
    await _settle()
    assert [s["payload"].get("reason") for s in _stale_sends(b)] == [
        "hop_queued",
        None,
    ]


async def test_v99_hop_queued_at_origin_mismatches_and_forgeries_are_ignored():
    """Only a ``hop_queued`` from ``path[1]`` naming exactly our send — its
    route id, the key we sealed under and the very path — keeps the record
    longer; and it never touches the route."""
    a, b, c, d = _build_identity_chain(4)
    _at_v99(a, b, c, d)
    rs = _FakeRouteService(discovery=None)
    a.handler.attach_route_service(rs)  # type: ignore[arg-type]
    a.fed.peers.clear()
    path = [a.instance_id, b.instance_id, c.instance_id, d.instance_id]
    route_id, eph, _ = await _send_under_dead_key(a, path)
    _other_priv, other_pub = routed_crypto.generate_ephemeral_keypair()
    for nack in (
        _hop_queued_nack(path=path, route_id=route_id, stale_pub=other_pub),
        _hop_queued_nack(path=path, route_id="f" * 32, stale_pub=eph),
        _hop_queued_nack(
            path=[a.instance_id, b.instance_id, d.instance_id],
            route_id=route_id,
            stale_pub=eph,
        ),
    ):
        await _deliver_to_origin(a, nack)
    # Forged by a household not at path[1] (d is on the path, not next to a).
    await a.handler._on_route_stale(
        _nack_event(
            _hop_queued_nack(path=path, route_id=route_id, stale_pub=eph),
            from_instance=d.instance_id,
            to_instance=a.instance_id,
        )
    )
    assert not a.handler._pending_routed[route_id].queued_window
    assert rs.invalidate_eph_calls == []
    assert rs.discover_calls == []
    assert len(_routed_sends(a)) == 1
    # The genuine one is still taken after all of that.
    await _deliver_to_origin(
        a, _hop_queued_nack(path=path, route_id=route_id, stale_pub=eph)
    )
    assert a.handler._pending_routed[route_id].queued_window
    assert rs.invalidate_eph_calls == []


async def test_v99_a_second_hop_queued_changes_nothing():
    a, b, c = _build_identity_chain(3)
    _at_v99(a, b, c)
    a.fed.peers.clear()
    path = [a.instance_id, b.instance_id, c.instance_id]
    route_id, eph, _ = await _send_under_dead_key(a, path)
    nack = _hop_queued_nack(path=path, route_id=route_id, stale_pub=eph)
    await _deliver_to_origin(a, nack)
    first = a.handler._pending_routed[route_id]
    assert first.queued_window
    t1 = time.monotonic() + 600.0
    with patch.object(routed_envelope_mod.time, "monotonic", lambda: t1):
        await _deliver_to_origin(a, nack)
    assert a.handler._pending_routed[route_id] == first


async def test_v99_hop_queued_obeys_the_queued_window_cap_and_size_rule(monkeypatch):
    """The same size rule as our own queued first leg, and a budget of its
    own: past ``_MAX_RELAY_QUEUED_PENDING_ROUTED`` held records, or for a
    large inner, the record keeps the normal window."""
    a, b, c = _build_identity_chain(3)
    _at_v99(a, b, c)
    a.fed.peers.clear()
    path = [a.instance_id, b.instance_id, c.instance_id]
    small_id, small_eph, _ = await _send_under_dead_key(a, path)
    big_id, big_eph, _ = await _send_under_dead_key(
        a,
        path,
        payload={"post_id": "p2", "body": "x" * (_MAX_RETAINED_INNER_BYTES + 1)},
    )
    await _deliver_to_origin(
        a, _hop_queued_nack(path=path, route_id=big_id, stale_pub=big_eph)
    )
    assert not a.handler._pending_routed[big_id].queued_window
    monkeypatch.setattr(routed_envelope_mod, "_MAX_RELAY_QUEUED_PENDING_ROUTED", 0)
    await _deliver_to_origin(
        a, _hop_queued_nack(path=path, route_id=small_id, stale_pub=small_eph)
    )
    pending = a.handler._pending_routed[small_id]
    assert not pending.queued_window
    assert pending.expires_at <= time.monotonic() + _PENDING_ROUTED_TTL_S


# ── v_99 hop_queued review fixes (Fable I1/I2, M1–M3) ──────────────────


def _leg_from(sender: _Node, to: _Node, leg: dict[str, Any]) -> FederationEvent:
    return FederationEvent(
        msg_id="m-leg",
        event_type=FederationEventType.SPACE_ROUTED,
        from_instance=sender.instance_id,
        to_instance=to.instance_id,
        timestamp="2026-05-22T00:00:00Z",
        payload=leg,
    )


async def test_v99_a_lying_hop_queued_and_a_replayed_leg_dispatch_once_at_a_v99_target():
    """Fable I1: b delivered a's item to c, then lies ``hop_queued`` so a
    keeps its record a day, and replays the original leg after c's key
    expired. c's genuine signed stale nack makes a retransmit — bound to
    the original (``retry_of``), so c, at v_99, drops it as a duplicate."""
    a, b, c, rs = _origin_with_route_service()
    _at_v99(a, b, c)
    for node in (a, b, c):
        node.fed.peers.clear()
    path = [a.instance_id, b.instance_id, c.instance_id]
    eph = _mint_target_eph(c)
    t0 = time.monotonic()
    route_id = await a.handler.send_routed(
        path=path,
        target_eph_pk_b64=eph,
        inner_event_type=FederationEventType.SPACE_POST_CREATED,
        inner_payload={"post_id": "p1"},
        target_identity_pk=c.fed.own_identity_pk.hex(),
    )
    relayed = dict(_routed_sends(a)[0]["payload"]) | {"position": 1}
    await c.handler._on_routed(_leg_from(b, c, relayed))
    await _settle()
    assert len(c.dispatched) == 1
    # The lie: c's leg was delivered live, b says it was queued.
    await _deliver_to_origin(
        a, _hop_queued_nack(path=path, route_id=route_id, stale_pub=eph)
    )
    assert a.handler._pending_routed[route_id].queued_window
    # The replay, after c's key (and its loop-guard slot) expired.
    c.target_eph_store.clear()
    c.handler._seen_routes.clear()
    await c.handler._on_routed(_leg_from(b, c, relayed))
    await _settle()
    [to_b] = _stale_sends(c)
    await b.handler._on_route_stale(
        _nack_event(
            to_b["payload"], from_instance=c.instance_id, to_instance=b.instance_id
        )
    )
    await _settle()
    [to_a] = _stale_sends(b)
    rs.discovery = ([a.instance_id, c.instance_id], _mint_target_eph(c))
    with patch.object(routed_envelope_mod.time, "monotonic", lambda: t0 + 3600.0):
        await _deliver_to_origin(a, to_a["payload"])
    sends = _routed_sends(a)
    assert len(sends) == 2, "the original + one retransmit"
    await _deliver_leg(c, sends[1]["payload"])
    await _settle()
    assert len(c.dispatched) == 1, "the retransmit is dropped as a duplicate"


async def test_v99_hop_queued_does_not_extend_for_a_pre_v99_target():
    """Fable I1: a target below v_99 gets no bound ``retry_of``, so it could
    take a relay-timed retransmit a second time — a relay's ``hop_queued``
    keeps no record for it."""
    a, b, c = _build_identity_chain(3)
    _at_v99(a, b, c)
    a.fed.peer_versions[c.instance_id] = (
        FederationCapability.MIN_FOR_ROUTED_RETRY_BOUND - 1
    )
    a.fed.peers.clear()
    path = [a.instance_id, b.instance_id, c.instance_id]
    route_id, eph, _ = await _send_under_dead_key(a, path)
    await _deliver_to_origin(
        a, _hop_queued_nack(path=path, route_id=route_id, stale_pub=eph)
    )
    pending = a.handler._pending_routed[route_id]
    assert not pending.queued_window
    assert pending.expires_at <= time.monotonic() + _PENDING_ROUTED_TTL_S


async def test_v99_a_relay_cannot_crowd_out_the_origins_own_queued_first_legs(
    monkeypatch, caplog
):
    """Fable I2: relay-claimed windows have their own budget, per first hop
    and overall, apart from the origin's own queued first legs."""
    monkeypatch.setattr(routed_envelope_mod, "_MAX_QUEUED_PENDING_ROUTED", 1)
    monkeypatch.setattr(routed_envelope_mod, "_MAX_RELAY_QUEUED_PER_FIRST_HOP", 2)
    monkeypatch.setattr(routed_envelope_mod, "_MAX_RELAY_QUEUED_PENDING_ROUTED", 3)
    a, b, c, d = _build_identity_chain(4)
    _at_v99(a, b, c, d)
    rs = _FakeRouteService()
    rs.pins[c.instance_id] = c.fed.own_identity_pk.hex()
    a.handler.attach_route_service(rs)  # type: ignore[arg-type]
    a.fed.peers.clear()
    via_b = [a.instance_id, b.instance_id, c.instance_id]
    via_d = [a.instance_id, d.instance_id, c.instance_id]

    async def _claimed(path: list[str], n: int) -> list[bool]:
        held = []
        for _ in range(n):
            route_id, eph, _ = await _send_under_dead_key(a, path)
            await _deliver_to_origin(
                a, _hop_queued_nack(path=path, route_id=route_id, stale_pub=eph)
            )
            held.append(a.handler._pending_routed[route_id].queued_window)
        return held

    with caplog.at_level(logging.INFO, logger=_RS_LOGGER):
        assert await _claimed(via_b, 3) == [True, True, False], "per first hop"
        assert await _claimed(via_d, 2) == [True, False], "overall"
    assert any(
        r.levelno == logging.INFO
        and "hop_queued" in r.message
        and "budget" in r.message
        for r in caplog.records
    )
    # The origin's own queued first leg still gets its window.
    queued = DeliveryResult(instance_id=b.instance_id, ok=True, via="gfs_relay")
    route_id, _dead, _t0 = await _send_with_first_leg(a, via_b, queued)
    assert a.handler._pending_routed[route_id].queued_window


async def test_v99_a_retransmits_record_is_never_extended():
    """Fable M1: a retransmit keeps no payload and a nack for it gives up —
    neither a relay's ``hop_queued`` nor its own queued first leg extends
    its record."""
    a, b, c = _build_identity_chain(3)
    _at_v99(a, b, c)
    a.fed.peers.clear()
    path = [a.instance_id, b.instance_id, c.instance_id]
    eph = _mint_target_eph(c)
    route_id = await a.handler.send_routed(
        path=path,
        target_eph_pk_b64=eph,
        inner_event_type=FederationEventType.SPACE_POST_CREATED,
        inner_payload={"post_id": "p1"},
        is_retry=True,
        retry_of="a" * 32,
    )
    await _deliver_to_origin(
        a, _hop_queued_nack(path=path, route_id=route_id, stale_pub=eph)
    )
    assert not a.handler._pending_routed[route_id].queued_window

    async def _queued(**kw: Any) -> DeliveryResult:
        return DeliveryResult(instance_id=b.instance_id, ok=True, via="gfs_relay")

    with patch.object(a.fed, "send_event", _queued):
        retry_id = await a.handler.send_routed(
            path=path,
            target_eph_pk_b64=_mint_target_eph(c),
            inner_event_type=FederationEventType.SPACE_POST_CREATED,
            inner_payload={"post_id": "p2"},
            is_retry=True,
            retry_of="b" * 32,
        )
    assert not a.handler._pending_routed[retry_id].queued_window


async def test_v99_a_refused_hop_queued_does_not_take_the_relays_slot():
    """Fable M2: the dedup slot is taken only once the nack may go."""
    a, b, c = _build_identity_chain(3)
    _at_v99(a, b, c)
    b.fed.peer_versions[a.instance_id] = (
        FederationCapability.MIN_FOR_ROUTE_QUEUED_NACK - 1
    )
    b.fed.peers.clear()
    nack = routed_envelope_mod._HopNack(
        previous_hop=a.instance_id,
        route_id="ab" * 16,
        path=(a.instance_id, b.instance_id, c.instance_id),
        position=1,
        stale_eph_pk="k",
    )
    await b.handler._send_hop_nack(nack, c.instance_id, "queued", reason="hop_queued")
    assert _stale_sends(b) == []
    b.fed.peer_versions[a.instance_id] = FederationCapability.MIN_FOR_ROUTE_QUEUED_NACK
    await b.handler._send_hop_nack(nack, c.instance_id, "queued", reason="hop_queued")
    await _settle()
    assert len(_stale_sends(b)) == 1


async def test_v99_hop_queued_is_never_sent_toward_a_seat():
    a, b, c = _build_identity_chain(3)
    _at_v99(a, b, c)
    b.repo._instances[a.instance_id] = _FakeInstance(
        id=a.instance_id, source=InstanceSource.SPACE_SESSION
    )
    b.fed.peers.clear()
    nack = routed_envelope_mod._HopNack(
        previous_hop=a.instance_id,
        route_id="cd" * 16,
        path=(a.instance_id, b.instance_id, c.instance_id),
        position=1,
        stale_eph_pk="k",
    )
    await b.handler._send_hop_nack(nack, c.instance_id, "queued", reason="hop_queued")
    await _settle()
    assert _stale_sends(b) == []


async def test_v99_a_leg_held_past_the_origins_window_sends_no_hop_queued():
    """A leg that waited in memory longer than the origin's record lives
    (a hanging hop): its ``hop_queued`` would find nothing — not sent."""
    a, b, c = _build_identity_chain(3)
    _at_v99(a, b, c)
    b.fed.peers.clear()
    nack = routed_envelope_mod._HopNack(
        previous_hop=a.instance_id,
        route_id="ef" * 16,
        path=(a.instance_id, b.instance_id, c.instance_id),
        position=1,
        stale_eph_pk="k",
        received_at=time.monotonic() - _PENDING_ROUTED_TTL_S - 1,
    )
    await b.handler._send_hop_nack(nack, c.instance_id, "queued", reason="hop_queued")
    await _settle()
    assert _stale_sends(b) == []


@pytest.mark.parametrize("bad_id", ["Z" * 32, "ab:cd", "AB" * 16])
async def test_v99_a_relay_drops_a_non_hex_route_id_before_forwarding(bad_id: str):
    """Fable M3: a relay forwards only a route id ``send_routed`` could
    have minted (lowercase hex)."""
    a, b, c = _build_identity_chain(3)
    _at_v99(a, b, c)
    path = [a.instance_id, b.instance_id, c.instance_id]
    a.fed.peers.clear()
    b.fed.peers.clear()
    await a.handler.send_routed(
        path=path,
        target_eph_pk_b64=_mint_target_eph(c),
        inner_event_type=FederationEventType.SPACE_POST_CREATED,
        inner_payload={"post_id": "p1"},
    )
    leg = dict(_routed_sends(a)[0]["payload"]) | {"route_id": bad_id}
    await b.handler._on_routed(_leg_from(a, b, leg))
    await _settle()
    assert _routed_sends(b) == []
