"""Source-routed envelope handler for federation mesh forwarding (§D2 PR 2).

:data:`FederationEventType.SPACE_ROUTED` wraps an arbitrary inner
event_type + payload and threads it through a pre-computed
source-route. The path is computed once at the origin via
:class:`RouteDiscoveryService`; every hop reads ``path[position+1]``
to find its next hop, bumps ``position``, and re-ships. When the
hop where ``position+1 == len(path)-1 and path[-1] == self`` lands
the envelope, it unwraps the inner event and dispatches it through
the same registry the federation service uses for direct events —
tagged with ``origin_instance_id = path[0]`` so the inner handler
sees the *real* source, not the relay it arrived from.

This is one envelope for every mesh use case: invite-redeem (PR 1
gets it transparently in PR 2), space content fanout to non-paired
households, future event types — none of them need their own
``_ROUTED`` variant.

End-to-end encryption (§D2 PR 2): every inner payload is
AES-256-GCM-sealed with a per-route, ephemeral X25519+HKDF key
derived between origin and target — relays only ever see the
``sealed`` blob and the routing fields (``route_id``, ``path``,
``position``, ``direction``, ``inner_event_type``). The forward
leg's ephemeral keypairs are cached briefly so the reply leg
(direction="reply") can reuse them to seal the ACK back to the
origin without a second discovery. See
:mod:`socialhome.federation.routed_crypto` for the wire shape and
threat model.

Cycle / loop guards:

* ``route_id`` nonce dedup keyed on the envelope (TTL
  ``seen_ttl_s``). A relay that already saw a route_id drops the
  envelope silently — keeps a misconfigured path from ping-ponging.
* If ``self`` appears in ``path[position+1:]`` (forward leg has us
  again), the envelope is dropped: relaying it would re-enter a
  cycle the discovery should have caught.

ACK / response routing: when an inner handler runs
``send_routed_reply`` with the ``route_id`` it received (carried on
:attr:`FederationEvent.routed_route_id`), the response travels back
through the reverse of the original path with ``direction="reply"``
and the seal uses the target→origin key.

Route-stale nack (:data:`FederationEventType.SPACE_ROUTE_STALE`):
the target's ephemeral private half lives only in RAM, so after a
restart every envelope sealed under the old pub is undecryptable —
while origins keep sealing under it for the rest of their route-cache
window, believing delivery succeeded. When the forward-leg unwrap
finds no private half, the target signs ``(route_id, stale_eph_pk)``
with its identity key and ships the nack to the previous hop; each
relay walks it back one hop (``position`` names the hop that SENT the
nack, mirroring ``SPACE_ROUTED``) until it reaches ``path[0]``.
Relays are opaque forwarders — structural checks only, no signature
verification; the origin is the enforcement point. Gated per hop on
:data:`FederationCapability.MIN_FOR_ROUTE_STALE_NACK` so a pre-v_28
peer sees exactly today's silent drop. Payload is routing/validation
fields only — no content, per the encryption-first rule.

At the origin (:meth:`SpaceRoutedHandler._on_route_stale_at_origin`)
every ``send_routed`` leaves a :class:`_PendingRouted` record (target,
the identity pk pinned at discovery, the eph we sealed under, the inner
event's wire bytes) for the route-cache window
(:data:`_PENDING_ROUTED_TTL_S` — NOT the shorter ephemeral TTL; see the
constant — or, when the first leg was only queued, or a relay further on
says its own leg was (``hop_queued``, v_99),
:data:`_QUEUED_PENDING_ROUTED_TTL_S`). A nack is honoured only if
it names a route_id we sent, ends at that record's target, carries the
pinned identity pk, names exactly the eph we sealed under for that
route_id, and verifies under the pinned key. The eph binding is what
keeps a relay from using the target as a signing oracle: swapping the
envelope's ``target_eph_pk`` for garbage makes the target sign a
perfectly genuine nack over a key we never used — inert here. The route
is then invalidated only if the cache still points at the nacked key
(:meth:`RouteDiscoveryService.invalidate_if_eph`; a sibling nack may
already have rebuilt it), rediscovered (cache-first), and the inner
event retransmitted exactly once (a nacked retry gives up). If that
rediscovery finds nothing — the nack's own trigger is "the target just
rebooted", so its late ROUTE_FOUND routinely misses the flood window — the
origin keeps the intent alive for ONE deferred re-attempt
(:data:`_DEFERRED_RETRANSMIT_DELAY_S`), cache-first again so a late answer
cached meanwhile costs zero floods; a second miss is terminal.
"""

from __future__ import annotations

import asyncio
import functools
import logging
import re
import secrets
import time
from collections.abc import Awaitable, Callable
from contextlib import nullcontext
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import TYPE_CHECKING

import nbjson

from ..crypto import derive_instance_id
from ..domain.errors import WrongTypeError
from ..domain.federation import (
    DELIVERY_ERROR_DROPPED,
    DELIVERY_ERROR_QUEUED,
    DELIVERY_ERROR_RELAY_THROTTLED,
    DELIVERY_ERROR_RELAY_TOO_LARGE,
    DELIVERY_ERROR_RELAYED_ROW_DROPPED,
    DeliveryResult,
    FederationEvent,
    FederationEventType,
    InstanceSource,
)
from ..domain.federation_capabilities import FederationCapability
from ..domain.federation_retention import relayed_route_key
from ..domain.media_chunking import ADVERTISED_MAX_MESSAGE_BYTES
from ..domain.relay_media_frame import relay_event_payload_limit
from ..hardening import DEFAULT_JSON_MAX_BYTES
from . import routed_crypto
from .inbound_validator import (
    RELAY_TIMESTAMP_SKEW_SECONDS,
    TIMESTAMP_SKEW_SECONDS,
    InboundContext,
    make_check_peer_class,
    run_post_decrypt_gates,
)
from .relay_event_body import (
    EVENT_BODY_SUITE_JSON,
    UnsupportedEventBodySuite,
    pack_event_body,
    unpack_event_body,
)
from .route_discovery import ROUTE_CACHE_TTL_S, cap_by_expiry

if TYPE_CHECKING:
    from ..repositories.federation_repo import AbstractFederationRepo
    from .federation_service import FederationService
    from .host_hop import HostHop
    from .route_discovery import RouteDiscoveryService

log = logging.getLogger(__name__)

#: Re-dispatch callback signature. The handler accepts a synthesised
#: :class:`FederationEvent` whose ``from_instance`` is the *origin*
#: of the routed envelope (``path[0]``) and ``routed_path`` carries
#: the full source-route — so the inner handler can decide whether
#: to ship a response directly or via SPACE_ROUTED with the
#: reverse path.
EventDispatcher = Callable[[FederationEvent], Awaitable[None]]

#: Lookup for the target-side ephemeral private half corresponding
#: to a given ephemeral public — supplied by
#: :class:`RouteDiscoveryService.lookup_target_eph_priv`. Wired in as
#: a callable rather than the service itself so the handler doesn't
#: import the discovery class (and so tests can pass a tiny lambda).
TargetEphLookup = Callable[[str], str | None]

#: TTL on the origin-side / target-side ephemeral caches kept by the
#: routed handler. Long enough for the ACK to flow back (the redeem
#: timeout is ~10 s) but short enough that a forgotten route_id
#: doesn't accumulate state. Matches ``_seen_routes``.
_DEFAULT_EPH_TTL_S: float = 60.0

#: TTL on the origin's ``_pending_routed`` records — how long it remembers
#: WHAT it sent so a ``SPACE_ROUTE_STALE`` nack can still be honoured. A
#: different lifetime from :data:`_DEFAULT_EPH_TTL_S`, which bounds the
#: origin's own ephemeral private half (needed only to decrypt the ACK). A
#: stale-sealed envelope can reach the target far later than any ACK window:
#: the relay hop's ``send_event`` to a down target lands in its durable
#: outbox, whose ladder is 5/10/20/40 s ±30 %, so a target down past
#: ~35–75 s has the redelivered envelope nacked onto a record that a 60 s
#: window had already expired — silently ignored, today's stale-route
#: behaviour back. The right window is the one during which the origin
#: could still be sealing under a stale key: its route-cache TTL. Imported,
#: never retyped, so the two move together — the same way
#: ``ROUTE_CACHE_TTL_S`` is itself derived from the target eph TTL.
_PENDING_ROUTED_TTL_S: float = ROUTE_CACHE_TTL_S

#: The pending window of a send whose first leg was only QUEUED, not
#: delivered live: the GFS relay's ``202`` (accepted — the blob may wait at
#: the GFS up to a day and nobody is told when it lands, see
#: ``DeliveryResult.via``), a relay throttle or a 429, or any failure our
#: outbox took the envelope for (it queues on 429 even for
#: ``send_event(queue=False)``). Such a copy can reach the target hours
#: later, long after the ephemeral it was sealed under expired; the target's
#: nack must still find the record, or the item is lost without a word. The
#: GFS queue's skew window (:data:`RELAY_TIMESTAMP_SKEW_SECONDS`, a day plus
#: the live skew) is the longest such a copy can still be accepted anywhere,
#: and it also covers our own outbox's retry ladder (``BACKOFF_SECONDS``,
#: ~9.7 h before a row fails). Only an inner of the always-kept class
#: (≤ :data:`_MAX_RETAINED_INNER_BYTES`) gets it, and only while fewer than
#: :data:`_MAX_QUEUED_PENDING_ROUTED` records hold it — past that a queued
#: send keeps the normal window, so records held for a day never crowd the
#: live ones out of :data:`_MAX_PENDING_ROUTED` nor pin the large budget.
_QUEUED_PENDING_ROUTED_TTL_S: float = float(RELAY_TIMESTAMP_SKEW_SECONDS)

#: Records holding the queued window at once for OUR OWN queued first legs
#: (each ≤ 64 KiB of inner, so ≤ 16 MiB together — the large-inner budget's
#: size). Well under :data:`_MAX_PENDING_ROUTED`, so live sends keep their
#: room. A relay's ``hop_queued`` never counts here (its own budget, below),
#: so no relay can switch the late-nack heal off for our own queued legs.
_MAX_QUEUED_PENDING_ROUTED: int = 256

#: Records a relay's ``hop_queued`` (v_99) may hold in the queued window
#: through one first hop (``path[1]``, the §24.11-authenticated household
#: every such nack reaches us from) — so one neighbour (or a liar behind
#: it) cannot take the whole relay budget from the routes through others.
_MAX_RELAY_QUEUED_PER_FIRST_HOP: int = 64

#: Records relay-claimed (``hop_queued``) queued windows hold at once,
#: across every first hop — apart from :data:`_MAX_QUEUED_PENDING_ROUTED`.
#: Both together stay well under :data:`_MAX_PENDING_ROUTED` (≤ 512 records
#: of ≤ 64 KiB held for a day).
_MAX_RELAY_QUEUED_PENDING_ROUTED: int = 256

#: TTL on ``_seen_nacks`` (per-hop nack dedup). Kept ≥ the longest pending
#: window (a queued first leg's) so the two stay coherent: a replay after
#: the record was popped is a no-op anyway, but a dedup slot expiring while
#: its record still lived would let a replayed nack reach the origin branch
#: a second time. Capped by count like every other dict here.
_SEEN_NACKS_TTL_S: float = _QUEUED_PENDING_ROUTED_TTL_S

#: ``SPACE_ROUTE_STALE`` ``reason`` of a relay's nack: the next hop of a
#: flagged (``hop_nack``) envelope could not take it. Unsigned — the relay
#: holds no key the origin knows to sign with; see
#: :meth:`SpaceRoutedHandler._send_hop_nack` for why that is safe. A nack
#: without ``reason`` is the target's signed stale-key nack; any other value
#: is rejected (no fallback).
ROUTE_STALE_REASON_HOP_DOWN: str = "hop_down"

#: ``SPACE_ROUTE_STALE`` ``reason`` of a relay's nack (v_99,
#: :attr:`FederationCapability.MIN_FOR_ROUTE_QUEUED_NACK`): the relay's own
#: leg of a flagged envelope was only QUEUED (:func:`_leg_queued`, or its
#: outbox took it past the in-memory budget), so it may reach the target
#: after the key it was sealed under expired. The origin keeps its record
#: for the queue's life (:data:`_QUEUED_PENDING_ROUTED_TTL_S`) so the
#: target's late signed nack is still honoured. It changes nothing else:
#: no invalidation, no retransmit. Unsigned, like ``hop_down``; sent only
#: to a hop at v_99 and walked back only through such hops.
ROUTE_STALE_REASON_HOP_QUEUED: str = "hop_queued"

#: Every ``reason`` a relay's nack may carry; anything else is rejected.
_HOP_NACK_REASONS: frozenset[str] = frozenset(
    {ROUTE_STALE_REASON_HOP_DOWN, ROUTE_STALE_REASON_HOP_QUEUED}
)

#: Margin before the ONE deferred retransmit after a nack's rediscovery
#: found no route. The nack's trigger scenario is "the target just
#: rebooted": the rediscovery flood (2 s window, 4 s hard cap) races the
#: target's boot, and its late ROUTE_FOUND is cached by the discovery
#: service only after the window closed — the message would be lost though
#: a fresh route now exists. The deferred attempt runs
#: ``cooldown_remaining(target)`` (the negative cooldown a failed flood arms;
#: ``discover_route`` inside it returns ``None`` without probing) plus this
#: margin later, cache-first: a late ROUTE_FOUND that landed meanwhile is
#: used with zero floods, else exactly one more flood. Jitter-free on
#: purpose — a single attempt per route_id has nothing to de-synchronise.
_DEFERRED_RETRANSMIT_DELAY_S: float = 5.0

#: Relay forwards (a ``SPACE_ROUTED`` leg or a ``SPACE_ROUTE_STALE`` nack
#: passed on toward the next hop) waiting at once off the request path
#: (F5). A relay used to await its forward inside the handler of the leg
#: that brought it — an HTTPS-inbox POST answers only once its handler
#: returns — so two households relaying toward each other each held a POST
#: open on the other's handler: every inbox involved stalled until the
#: senders' 10 s timeouts. The forward now runs as its own task, in order
#: per next hop, held in memory up to this many per next hop,
#: :data:`_MAX_QUEUED_FORWARD_BYTES_PER_HOP` per next hop and
#: :data:`_MAX_QUEUED_FORWARD_BYTES` over all. A leg past a budget goes to the
#: relay's durable outbox instead (sent with its back-off, never dropped), so
#: the handler never waits and a dead hop holds no more than its share.
_MAX_QUEUED_FORWARDS_PER_HOP: int = 64

#: Bytes of forwards queued toward one next hop at once (see above). A leg
#: is at most one hop's 1 MiB.
_MAX_QUEUED_FORWARD_BYTES_PER_HOP: int = 4 * 1024 * 1024

#: Bytes of forwards queued at once, over every next hop — the relay's
#: memory bound (a household runs on a Raspberry Pi; cf.
#: :data:`_MAX_RETAINED_LARGE_BYTES`).
_MAX_QUEUED_FORWARD_BYTES: int = 16 * 1024 * 1024

#: How long :meth:`SpaceRoutedHandler.stop` lets the forwards still waiting
#: finish (each send is bounded by the transport's own timeout) before it
#: hands the rest to the outbox — each was answered to its sender already.
_FORWARD_STOP_GRACE_S: float = 2.0

#: Hard ceiling on the number of hops in a SPACE_ROUTED ``path``. Route
#: discovery (``route_discovery.RouteDiscoveryService``) produces paths of at
#: most ``max_hops`` (default 3) intermediate hops + the target, i.e. ≤ 4
#: nodes. We accept a generous margin but reject anything longer: a relay
#: trusts the (confirmed-peer-signed) ``path`` it receives, so without a cap a
#: misbehaving confirmed peer could submit an arbitrarily long distinct-node
#: path and have each hop forward it once. The cycle guard + per-hop §24.11
#: gate already bound this, but a length cap closes the amplification tail.
_MAX_ROUTED_PATH_LEN: int = 8

#: Inner payloads (compact JSON, bytes) up to this size are always kept for
#: a possible ``SPACE_ROUTE_STALE`` retransmit; a larger one is a "large"
#: inner, kept under :data:`_MAX_RETAINED_LARGE_BYTES`.
_MAX_RETAINED_INNER_BYTES: int = 64 * 1024

#: Bytes of large inners (each over :data:`_MAX_RETAINED_INNER_BYTES`: a long
#: page, a space cover, a sync chunk with one big record) the origin keeps at
#: once for a retransmit: some 32 of the largest space item (~0.5 MB) inside
#: one pending window (270 s) — a household runs on a Raspberry Pi next to
#: Home Assistant. A new large send that would pass it demotes the OLDEST
#: kept large records to head-only until it fits: the newest send is the
#: one worth retransmitting (a page autosaves every couple of seconds, each
#: save the whole page, so an older one is superseded anyway). A demoted
#: record's nack still invalidates the route; nothing is retransmitted
#: (WARNING on the sender) and the member gets the item with its next §25.6
#: sync. The budget counts every large inner this household holds for a
#: retransmit: the records in the table, the ones whose nack is being
#: handled and the ones waiting on their one deferred attempt (those last
#: two are never demoted; if they alone fill it, the new send is not kept).
#:
#: Never kept, whatever the budget: an inner whose event type has a
#: lost-inner listener (a media chunk). Its sender holds the bytes on disk,
#: so keeping them here would only duplicate them in RAM; the nack hands the
#: inner's small head to the listener, which queues the file again
#: (``SpaceMediaSyncService.on_mesh_chunk_lost``). The media outbox does not
#: retry on its own: its row is done once the first hop took the chunk.
_MAX_RETAINED_LARGE_BYTES: int = 16 * 1024 * 1024

#: The most one hop carries: the HTTPS inbox body and the data channel
#: message (each 1 MiB). A routed envelope is checked against it before it
#: is sent (:func:`_fits_one_hop`).
_HOP_MAX_BYTES: int = min(DEFAULT_JSON_MAX_BYTES, ADVERTISED_MAX_MESSAGE_BYTES)

#: What a hop's envelope adds around its encrypted payload, at its largest:
#: ``msg_id``, event type, both instance ids, timestamp, routing space id,
#: version, suite and a hybrid (Ed25519 + ML-DSA-65) signature set — about
#: 5 KB measured — with room for the route origin's own signature to turn
#: hybrid too (+4.4 KB; Ed25519 only today). ``tests/federation/
#: test_mesh_item_limits.py`` checks it against the real envelope builder.
_HOP_ENVELOPE_ALLOWANCE_BYTES: int = 12 * 1024


def is_one_hop(payload: object, *, origin: str, target: str) -> bool:
    """Whether a ``SPACE_ROUTED`` *payload* is a one-hop route
    ``[origin, target]`` at its first leg — the only shape a direct link to
    a household we hold no row for carries (v_98), on either leg (a reply
    leg's path is the forward one reversed, so it starts at its sender
    too)."""
    if not isinstance(payload, dict):
        return False
    path = payload.get("path")
    return (
        isinstance(path, list)
        and len(path) == 2
        and path[0] == origin
        and path[1] == target
        and payload.get("position") == 0
        and origin != target
    )


def one_hop_frame(
    *, from_instance: str, to_instance: str, payload: dict, space_id: str | None
) -> dict:
    """The JSON frame a one-hop ``SPACE_ROUTED`` envelope travels as on a
    direct link to a household we hold no row for (v_98). Not sealed or
    signed as a frame: the link is the authenticated carrier (its DTLS
    fingerprints rode origin-signed, sealed signalling) and the payload is
    the routed envelope itself — sealed end to end to the target and signed
    by its origin, judged by :meth:`SpaceRoutedHandler.receive_direct`
    exactly as one a relay hands us."""
    return {
        "event_type": FederationEventType.SPACE_ROUTED.value,
        "msg_id": secrets.token_hex(16),
        "from_instance": from_instance,
        "to_instance": to_instance,
        "timestamp": datetime.now(UTC).isoformat(),
        "space_id": space_id,
        "payload": payload,
    }


def _leg_queued(result: DeliveryResult) -> bool:
    """Whether a leg was QUEUED rather than delivered live — accepted by the
    GFS relay (its ``202`` says nothing about delivery), or parked in our
    outbox (a throttle, a 429, any queued failure). Such a copy may land
    long after the target's ephemeral expired
    (:data:`_QUEUED_PENDING_ROUTED_TTL_S`). A GFS-relay refusal (``ok``
    false, e.g. too large) was never sent nor queued."""
    if result.ok:
        return result.via == "gfs_relay"
    return result.status_code == 429 or result.error in (
        DELIVERY_ERROR_QUEUED,
        DELIVERY_ERROR_RELAY_THROTTLED,
    )


#: ``send_event`` (with ``queue=True``) answers these when a leg was neither
#: delivered nor queued and never will be: no such household (unpaired
#: since), a frame the relay can never carry, a key we cannot open, a best-
#: effort drop, or a full outbox that would not take a relayed row. A relay
#: hop-nacks a flagged leg on exactly these (and on a send that raised);
#: everything else — delivered, a GFS ``202``, back-pressure, a failure the
#: outbox took — is healed by the outbox as before, with no ``hop_down``
#: nack (a queued one tells the origin ``hop_queued`` from v_99).
#: ``dropped`` is defensive: ``send_event`` with ``queue=True`` answers it
#: only for best-effort event types, never for ``SPACE_ROUTED``.
_UNDELIVERABLE_ERRORS: frozenset[str] = frozenset(
    {
        "unknown_instance",
        "key_decrypt_error",
        DELIVERY_ERROR_RELAY_TOO_LARGE,
        DELIVERY_ERROR_DROPPED,
        DELIVERY_ERROR_RELAYED_ROW_DROPPED,
    }
)


def _identity_derives_to(route_id: str, identity_pk_hex: str, target: str) -> bool:
    """Whether a nack's carried identity pk is the one *target* is derived
    from (§4.1.2); bad hex / wrong length is a no. Logs the drop."""
    try:
        derived = derive_instance_id(bytes.fromhex(identity_pk_hex))
    except ValueError:
        log.warning(
            "SPACE_ROUTE_STALE route_id=%s: malformed target_identity_pk; dropping",
            route_id[:8],
        )
        return False
    if derived != target:
        log.warning(
            "SPACE_ROUTE_STALE route_id=%s: target_identity_pk derives to %s,"
            " not path[-1]=%s; dropping",
            route_id[:8],
            derived,
            target,
        )
        return False
    return True


#: The only shape a route id takes: ``send_routed`` mints 32 lowercase hex
#: (``secrets.token_hex(16)``), the one place route ids are minted. Room up
#: to 64 for a longer id later; never ``:`` or any other separator, since a
#: route id is claimed under ``routed:<origin>:<route_id>``.
_ROUTE_ID_RE = re.compile(r"[0-9a-f]{1,64}")


def _is_route_id(route_id: str) -> bool:
    """A route id short and plain enough to claim durably (Fable round 2
    M2: never an arbitrary string kept for a day): lowercase hex only."""
    return _ROUTE_ID_RE.fullmatch(route_id) is not None


def _queued_nack_slot(route_id: str) -> str:
    """The ``_seen_nacks`` slot of a ``hop_queued`` nack for *route_id* —
    apart from the route id's own slot (a stale or ``hop_down`` nack), so a
    ``hop_queued`` never suppresses the nack that follows it. A route id is
    hex only (:func:`_is_route_id`), so the two never collide."""
    return f"{route_id}:{ROUTE_STALE_REASON_HOP_QUEUED}"


def _b64_len(n: int) -> int:
    """Characters of *n* bytes as unpadded base64url."""
    return -(-n * 4 // 3)


#: Room for the route origin's signature to turn hybrid (Ed25519 only
#: today; an ML-DSA-65 signature is 4,412 base64url characters).
_ORIGIN_SIG_ROOM_BYTES: int = 4608


def _fits_one_hop(routed_payload_json_bytes: int) -> bool:
    """Whether a ``SPACE_ROUTED`` payload of that many JSON bytes fits one
    hop's envelope whatever signs it: AES-GCM-encrypted (nonce + 16-byte
    tag) and base64url'd as ``nonce:ciphertext`` by the hop, plus
    :data:`_HOP_ENVELOPE_ALLOWANCE_BYTES`."""
    encrypted = _b64_len(12) + 1 + _b64_len(routed_payload_json_bytes + 16)
    return encrypted + _HOP_ENVELOPE_ALLOWANCE_BYTES <= _HOP_MAX_BYTES


def _fits_as_json(routed_payload: dict, *, relay_frame_leg: bool) -> bool:
    """Whether *routed_payload* (its inner sealed as JSON) fits every leg of
    its route: one mesh hop, and — on a host hop, whose leg to the seat is a
    GFS relay frame — that frame too, measured as the frame would carry it
    (``space-routed-raw-v1``) with room for a hybrid origin signature."""
    routed_json = nbjson.dumps(routed_payload)
    if not _fits_one_hop(len(routed_json)):
        return False
    if not relay_frame_leg:
        return True
    _suite, framed = pack_event_body(
        FederationEventType.SPACE_ROUTED, routed_json.decode()
    )
    limit = relay_event_payload_limit(FederationEventType.SPACE_ROUTED)
    return len(framed) + _ORIGIN_SIG_ROOM_BYTES <= limit


#: Longest string value kept in the head of a large inner that is not kept
#: (:attr:`_PendingRouted.inner_head`): ids and names pass, the bulk
#: (a chunk's base64 bytes) does not.
_MAX_HEAD_VALUE_CHARS: int = 256

#: Told ``(target_instance_id, head)`` when a verified nack names a
#: large inner of its event type (:meth:`SpaceRoutedHandler
#: .attach_lost_inner_listener`).
LostInnerListener = Callable[[str, dict], Awaitable[None]]

#: Ceiling on ``_pending_routed`` entries. A small inner is bounded by
#: ``_MAX_RETAINED_INNER_BYTES`` and the large ones together by
#: ``_MAX_RETAINED_LARGE_BYTES``, so this caps the retained-inner memory at
#: ~144 MiB worst case (2000 × ≤ 64 KiB + 16 MiB — those bounds and the cap
#: are what bound memory; the :data:`_PENDING_ROUTED_TTL_S` window only sets
#: how long an entry lives) while comfortably covering the sends a household
#: makes inside one pending window (270 s). Eviction is oldest-expiry-first
#: via :func:`cap_by_expiry`, same as every other dict in this handler — so
#: a queued send's record (:data:`_QUEUED_PENDING_ROUTED_TTL_S`), whose
#: copy may still be on its way, outlasts the ordinary ones under the cap.
_MAX_PENDING_ROUTED: int = 2000


@dataclass(slots=True, frozen=True)
class _PendingRouted:
    """Handler-local DTO — what the origin retains per ``send_routed`` so a
    verified ``SPACE_ROUTE_STALE`` nack can invalidate + retransmit.

    Lives here (not in ``domain/``) for the same reason
    ``route_discovery._CachedRoute`` does: it is in-RAM bookkeeping that
    never leaves :class:`SpaceRoutedHandler` — no wire shape, no row shape,
    no consumer outside this module.
    """

    #: ``path[-1]`` of the send; a nack must end at this instance.
    target_instance_id: str
    #: Hex identity pk pinned at discovery (``""`` when the caller had
    #: none) — the key a nack's ``target_identity_pk`` must equal.
    target_identity_pk: str
    #: The target ephemeral X25519 pub (b64url) this send was sealed
    #: under — the ONLY ``stale_eph_pk`` a nack for this route_id may
    #: name. Binds the nack to our envelope, not to whatever key an
    #: on-path relay substituted into it.
    target_eph_pk: str
    inner_event_type: FederationEventType
    #: The exact compact-JSON wire bytes that were measured and sealed
    #: (``nbjson.loads`` at retransmit), or ``None`` when nothing is kept:
    #: the retransmit itself (its nack gives up), a media chunk, or a large
    #: inner that did not stay inside :data:`_MAX_RETAINED_LARGE_BYTES`
    #: (invalidate-only, no retransmit). The serialized bytes, not the caller's dict: a shallow
    #: copy would share nested structures the caller may mutate after the
    #: send — and bytes cost what the budget counts (a ``str`` with one
    #: emoji takes four times its UTF-8 size).
    inner_payload_json: bytes | None
    #: True when this send IS the one retransmit — a nack for it gives up.
    is_retry: bool
    expires_at: float
    #: Only with ``inner_payload_json=None``: the large inner's small
    #: top-level scalar fields (ids, names, sequencing — never the bulk),
    #: handed to the event type's lost-inner listener on a verified nack.
    inner_head: dict[str, str | int | float | bool] | None = None
    #: The send may seal its inner as a raw body (:meth:`SpaceRoutedHandler
    #: .send_routed` ``raw_body_ok``); the retransmit decides the same way.
    raw_body_ok: bool = False
    #: The path the send went along — a relay's ``hop_down`` nack must name
    #: exactly this one (an off-path household cannot invalidate our route).
    path: tuple[str, ...] = ()
    #: Holds the queued window (:data:`_QUEUED_PENDING_ROUTED_TTL_S`) —
    #: counted against :data:`_MAX_QUEUED_PENDING_ROUTED`, or, with
    #: ``relay_queued``, against the relay budget.
    queued_window: bool = False
    #: The queued window was claimed by a relay's ``hop_queued`` (v_99), not
    #: our own queued first leg: counted against
    #: :data:`_MAX_RELAY_QUEUED_PER_FIRST_HOP` /
    #: :data:`_MAX_RELAY_QUEUED_PENDING_ROUTED`.
    relay_queued: bool = False
    #: Bytes of the inner as sent: only an inner of the always-kept class
    #: (≤ :data:`_MAX_RETAINED_INNER_BYTES`) gets the queued window.
    inner_size: int = 0


def _inner_head(payload: dict) -> dict[str, str | int | float | bool]:
    """The small top-level scalar fields of a large inner *payload*."""
    return {
        str(k): v
        for k, v in payload.items()
        if isinstance(v, (int, float, bool))
        or (isinstance(v, str) and len(v) <= _MAX_HEAD_VALUE_CHARS)
    }


@dataclass(slots=True, frozen=True)
class _HopNack:
    """What a relay needs to tell the previous hop that its forward of a
    flagged (``hop_nack``) envelope could not be passed on
    (``SPACE_ROUTE_STALE`` with ``reason="hop_down"``), or was only queued
    (``reason="hop_queued"``, v_99). Process-local."""

    #: The §24.11-authenticated hop the envelope came from (``path[position]``).
    previous_hop: str
    route_id: str
    path: tuple[str, ...]
    #: Our own index in ``path`` — the hop that SENDS the nack.
    position: int
    #: The key the envelope was sealed under — the sealed blob's plaintext
    #: ``target_eph_pk``. For ``hop_down`` it is not stale at all: it only
    #: binds the nack to the origin's send (its record keeps that key).
    stale_eph_pk: str
    #: ``time.monotonic()`` when the envelope reached us: a ``hop_queued``
    #: for a leg that waited longer than the origin's record lives
    #: (:data:`_PENDING_ROUTED_TTL_S`) would find nothing — not sent.
    received_at: float | None = None


@dataclass(slots=True, frozen=True)
class _RelayLeg:
    """One leg a relay passes on (F5). Process-local, never persisted as
    such (past its budget it goes to the outbox as a payload-ref row,
    sealed for the next hop when it goes — ``queue_relayed``)."""

    next_hop: str
    event_type: FederationEventType
    payload: dict
    space_id: str | None
    label: str
    report_undelivered: bool
    size: int
    #: The leg's own outbox row key (:func:`relayed_route_key`), for the row
    #: a failed live send or the stop / over-budget path queues alike (so
    #: the leg keeps one row): a leg we pass on as pure transit is evicted
    #: before our own rows under the per-peer cap, and — unique per leg —
    #: never replaces another leg's row. It labels the row only: no
    #: latest-only state is claimed for the live send. ``None`` (the
    #: ordinary row) for a leg that may carry a member's content of a space
    #: we hold a seat in (:meth:`SpaceRoutedHandler._pure_transit`).
    row_key: str | None
    #: Set for a flagged envelope (``hop_nack``): when the next hop can
    #: never take it (:data:`_UNDELIVERABLE_ERRORS`, a send that raised, the
    #: outbox refusing it), the previous hop is told ``hop_down``; when the
    #: leg is only queued (:func:`_leg_queued`, or the outbox took it), it
    #: is told ``hop_queued`` (v_99). ``None``: no nack, ever.
    hop_nack: _HopNack | None = None


class SpaceRoutedHandler:
    """Wraps + unwraps :data:`FederationEventType.SPACE_ROUTED`."""

    __slots__ = (
        "_deferred_retransmits",
        "_dispatcher",
        "_eph_ttl_s",
        "_federation",
        "_federation_repo",
        "_forward_bytes",
        "_forward_load",
        "_forward_tail",
        "_forwards",
        "_forwards_stopped",
        "_held_large_bytes",
        "_host_hop",
        "_large_retransmit_lock",
        "_lost_inner_listeners",
        "_origin_eph_state",
        "_pending_routed",
        "_reply_eph_state",
        "_route_service",
        "_seen_nacks",
        "_seen_routes",
        "_seen_ttl_s",
        "_target_eph_lookup",
    )

    def __init__(
        self,
        *,
        federation_service: FederationService,
        federation_repo: AbstractFederationRepo,
        event_dispatcher: EventDispatcher,
        target_eph_lookup: TargetEphLookup,
        seen_ttl_s: float = 60.0,
        eph_ttl_s: float = _DEFAULT_EPH_TTL_S,
    ) -> None:
        self._federation = federation_service
        self._federation_repo = federation_repo
        self._dispatcher = event_dispatcher
        self._target_eph_lookup = target_eph_lookup
        #: v_89 — the space host as the one hop toward a carded member
        #: (:mod:`socialhome.federation.host_hop`). ``None`` → no
        #: ``SPACE_ROUTED`` is relayed from or to a ``space_session`` seat.
        self._host_hop: HostHop | None = None
        self._seen_ttl_s = seen_ttl_s
        self._eph_ttl_s = eph_ttl_s
        #: ``route_id`` → wall-clock expiry. Stops a misbehaving
        #: chain from cycling forever even if the discovery layer
        #: produced an invalid path.
        self._seen_routes: dict[str, float] = {}
        #: ``route_id`` → wall-clock expiry for SPACE_ROUTE_STALE nacks
        #: we already forwarded / consumed. A nack visits each hop of
        #: a path at most once; a replay is a no-op. TTL
        #: :data:`_SEEN_NACKS_TTL_S` (≥ the pending window), same cap as
        #: ``_seen_routes``.
        self._seen_nacks: dict[str, float] = {}
        #: Origin-side: ``route_id`` →
        #: ``(origin_eph_priv_b64, origin_eph_pub_b64, expires_at)``.
        #: Set on ``send_routed``; consumed on the matching
        #: reply-leg unwrap so the origin can decrypt the ACK.
        self._origin_eph_state: dict[str, tuple[str, str, float]] = {}
        #: Target-side: ``(origin, route_id)`` →
        #: ``(target_eph_priv_b64, target_eph_pub_b64,
        #:   origin_eph_pub_b64, reply_path, expires_at)``.
        #: Set on forward-leg unwrap once every gate and claim passed;
        #: consumed by ``send_routed_reply`` so the target can seal the ACK
        #: back to the origin without a second discovery probe. Keyed by the
        #: authenticated origin (``path[0]``) as well, so another household
        #: reusing the route id cannot redirect the reply.
        #: The last item is the forward leg's routing ``space_id`` (v_89 host
        #: hop), carried on the reply leg too.
        self._reply_eph_state: dict[
            tuple[str, str], tuple[str, str, str, list[str], float, str | None]
        ] = {}
        #: Origin-side: ``route_id`` → what we need to honour a
        #: ``SPACE_ROUTE_STALE`` nack for that send. TTL
        #: :data:`_PENDING_ROUTED_TTL_S` (the route-cache window, not the
        #: eph TTL — see the constant) and capped at
        #: :data:`_MAX_PENDING_ROUTED`.
        self._pending_routed: dict[str, _PendingRouted] = {}
        #: Origin-side: original ``route_id`` → the task running its ONE
        #: deferred retransmit (after a nack's rediscovery found no route).
        #: The task object is both the strong ref (an unreferenced task can
        #: be GC'd mid-flight) and the guard — a route_id present here never
        #: gets a second deferral; it pops itself on completion. Bounded by
        #: construction: each entry is a popped ``_pending_routed`` record
        #: (a small inner or a large one that was inside its budget, at most
        #: the pending cap of them alive) living
        #: ``cooldown + _DEFERRED_RETRANSMIT_DELAY_S`` (≤ ~35 s) longer.
        self._deferred_retransmits: dict[str, asyncio.Task[None]] = {}
        #: Large inners that left the table but are still held for their
        #: retransmit (``route_id`` → bytes): a nack being handled, or a
        #: deferred task waiting. They count toward the large-inner budget
        #: and are never demoted.
        self._held_large_bytes: dict[str, int] = {}
        #: One large retransmit at a time: sealing and encrypting one holds
        #: several copies of the inner (JSON, ciphertext, base64 twice).
        self._large_retransmit_lock = asyncio.Lock()
        #: Set by :meth:`attach_route_service` (called from
        #: ``FederationService.attach_mesh``). ``None`` → a verified nack
        #: is consumed but nothing is invalidated or retransmitted.
        self._route_service: RouteDiscoveryService | None = None
        #: See :meth:`attach_lost_inner_listener`.
        self._lost_inner_listeners: dict[FederationEventType, LostInnerListener] = {}
        #: F5 — the relay forwards still to go (:meth:`_relay_onward`), and
        #: per next hop the last one queued, which the next one waits for.
        self._forwards: dict[asyncio.Task[None], _RelayLeg] = {}
        self._forward_tail: dict[str, asyncio.Task[None]] = {}
        #: Per next hop ``(forwards, bytes)`` held; and the bytes over all of
        #: them (a one-item list, mutable from the done callbacks).
        self._forward_load: dict[str, tuple[int, int]] = {}
        self._forward_bytes: list[int] = [0]
        #: Set by :meth:`stop`: a later leg goes to the outbox.
        self._forwards_stopped = asyncio.Event()

    # ── Attach ─────────────────────────────────────────────────────────

    def attach_host_hop(self, host_hop: HostHop) -> None:
        """Wire the v_89 host hop (both directions: we send through it, and
        we relay / unwrap its three-hop shape)."""
        self._host_hop = host_hop
        host_hop.attach_routed(self)

    def attach_lost_inner_listener(
        self, event_type: FederationEventType, listener: LostInnerListener
    ) -> None:
        """*event_type*'s sender keeps its own copy of what it sends (a
        media chunk: the file is on disk), so a large inner of that type is
        never kept here: ``listener(target_instance_id, head)`` is told when
        a verified ``SPACE_ROUTE_STALE`` nack names one. The first hop had
        taken the envelope, so its sender counted it as delivered; only the
        sender can send it again (the media outbox queues the file again).
        Every other event type needs no listener — its large inners are
        kept and retransmitted like small ones."""
        self._lost_inner_listeners[event_type] = listener

    def attach_route_service(self, route_service: RouteDiscoveryService) -> None:
        """Give the handler the discovery service so a verified
        ``SPACE_ROUTE_STALE`` nack can invalidate + rediscover the route."""
        self._route_service = route_service

    # ── Lifecycle ──────────────────────────────────────────────────────

    async def stop(self) -> None:
        """Cancel every pending deferred retransmit and wait for the tasks
        to finish. Idempotent: a second call, or one with nothing pending,
        is a no-op.

        There is no long-running loop to drain here — only the ad-hoc,
        self-popping tasks :meth:`_schedule_deferred_retransmit` arms — so
        this is a plain cancel-and-gather rather than the
        ``_stop: asyncio.Event`` lifecycle scheduler loops follow (template:
        ``infrastructure/replay_cache_scheduler.py``). App cleanup awaits it
        before closing the transport a waking task would otherwise try to
        send through. Relay forwards still waiting get
        :data:`_FORWARD_STOP_GRACE_S` to finish first.
        """
        await self._stop_forwards()
        tasks = [t for t in self._deferred_retransmits.values() if not t.done()]
        if not tasks:
            self._deferred_retransmits.clear()
            self._held_large_bytes.clear()
            return
        for task in tasks:
            task.cancel()
        # ``_run_deferred_retransmit`` lets CancelledError through (its
        # fail-soft ``except Exception`` never sees a BaseException), so
        # every task here settles as cancelled and gather returns promptly.
        await asyncio.gather(*tasks, return_exceptions=True)
        self._deferred_retransmits.clear()
        self._held_large_bytes.clear()
        log.debug(
            "SPACE_ROUTED: cancelled %d pending deferred retransmit(s) on stop",
            len(tasks),
        )

    async def _stop_forwards(self) -> None:
        """Let the relay forwards still waiting finish for a moment; any not
        done by then goes to the outbox — its sender was answered already,
        so it must not be lost. A leg arriving later goes there directly."""
        self._forwards_stopped.set()
        pending = [t for t in self._forwards if not t.done()]
        if pending:
            _done, late = await asyncio.wait(pending, timeout=_FORWARD_STOP_GRACE_S)
            # In the order they came (``late`` is a set). A cancelled send
            # the hop had already taken goes again under a new msg_id:
            # harmless, a forward leg is taken once per route_id
            # (``_seen_routes``) and a reply leg's key is one-shot.
            legs = [leg for t, leg in self._forwards.items() if t in late]
            for task in late:
                task.cancel()
            if late:
                await asyncio.gather(*late, return_exceptions=True)
            for leg in legs:
                await self._queue_leg(leg)
            if legs:
                log.info(
                    "SPACE_ROUTED: %d relay forward(s) handed to the outbox on stop",
                    len(legs),
                )
        self._forwards.clear()
        self._forward_tail.clear()
        self._forward_load.clear()
        self._forward_bytes[0] = 0

    # ── Relay forwards (F5) ────────────────────────────────────────────

    async def _relay_onward(
        self,
        *,
        next_hop: str,
        event_type: FederationEventType,
        payload: dict,
        space_id: str | None,
        label: str,
        report_undelivered: bool,
        hop_nack: _HopNack | None = None,
    ) -> None:
        """Pass a leg on to *next_hop* off the request path: the handler of
        the leg that brought it returns at once, so its sender's POST is
        answered without waiting on the next household's handler. In order
        per next hop while it fits the in-memory budget; past it (or once
        stopping) the leg goes to the durable outbox."""
        leg = _RelayLeg(
            next_hop=next_hop,
            event_type=event_type,
            payload=payload,
            space_id=space_id,
            label=label,
            report_undelivered=report_undelivered,
            size=len(nbjson.dumps(payload)),
            row_key=(
                relayed_route_key(secrets.token_hex(16))
                if await self._pure_transit(event_type, space_id)
                else None
            ),
            hop_nack=hop_nack,
        )
        load = self._forward_load.get(next_hop, (0, 0))
        if (
            self._forwards_stopped.is_set()
            or load[0] + 1 > _MAX_QUEUED_FORWARDS_PER_HOP
            or load[1] + leg.size > _MAX_QUEUED_FORWARD_BYTES_PER_HOP
            or self._forward_bytes[0] + leg.size > _MAX_QUEUED_FORWARD_BYTES
        ):
            await self._queue_leg(leg)
            return
        previous = self._forward_tail.get(next_hop)
        task = asyncio.create_task(
            self._send_onward(previous, leg), name="fed-routed-forward"
        )
        self._forwards[task] = leg
        self._forward_load[next_hop] = (load[0] + 1, load[1] + leg.size)
        self._forward_bytes[0] += leg.size
        self._forward_tail[next_hop] = task
        task.add_done_callback(self._forward_done)

    async def _pure_transit(
        self, event_type: FederationEventType, space_id: str | None
    ) -> bool:
        """Whether a leg we pass on provably carries nothing of a space we
        hold a seat in — only then is its outbox row evicted before ours
        (members are equal on any path: a member's content relayed by the
        host, or by another member on the mesh, is never shed first).

        * ``SPACE_ROUTE_STALE`` — route repair only, no space content, and
          useless once its origin's pending window is over: yes.
        * ``SPACE_ROUTED`` naming a ``space_id`` (the v_89 host hop and its
          reply) — yes only when we hold no row for that space.
        * ``SPACE_ROUTED`` naming none (a mesh leg: encryption-first keeps
          its space from relays) — we cannot tell, so no.

        Fails toward no: an unlabelled row is the ordinary one."""
        if event_type is FederationEventType.SPACE_ROUTE_STALE:
            return True
        if not space_id:
            return False
        return not await self._federation.holds_space(space_id)

    def _forward_done(self, task: asyncio.Task[None]) -> None:
        leg = self._forwards.pop(task, None)
        if leg is None:
            return  # stop() has reset the books already
        self._forward_bytes[0] -= leg.size
        count, size = self._forward_load.get(leg.next_hop, (0, 0))
        if count <= 1:
            self._forward_load.pop(leg.next_hop, None)
        else:
            self._forward_load[leg.next_hop] = (count - 1, size - leg.size)
        if self._forward_tail.get(leg.next_hop) is task:
            del self._forward_tail[leg.next_hop]

    async def _send_onward(
        self, previous: asyncio.Task[None] | None, leg: _RelayLeg
    ) -> None:
        if previous is not None:
            # Its outcome is its own; we only keep the order.
            await asyncio.wait({previous})
        try:
            result = await self._federation.send_event(
                to_instance_id=leg.next_hop,
                event_type=leg.event_type,
                payload=leg.payload,
                space_id=leg.space_id,
                row_key=leg.row_key,
            )
        except Exception:
            log.warning(
                "%s: forward to %s failed", leg.label, leg.next_hop, exc_info=True
            )
            if leg.hop_nack is not None:
                await self._send_hop_nack(leg.hop_nack, leg.next_hop, "send raised")
            return
        if (
            leg.hop_nack is not None
            and not result.ok
            and result.error in _UNDELIVERABLE_ERRORS
        ):
            # Never delivered, never queued: tell the previous hop so the
            # origin re-routes. A queued leg (back-pressure, a transient
            # failure, a GFS 202) is healed by the outbox — no hop_down
            # (from v_99 a hop_queued, below).
            await self._send_hop_nack(leg.hop_nack, leg.next_hop, str(result.error))
            return
        if leg.hop_nack is not None and _leg_queued(result):
            # Queued, not delivered (back-pressure, a failure the outbox
            # took, a GFS 202): the outbox heals it, but the copy may land
            # after the target's key expired — tell the origin to keep its
            # record for the queue's life, so the target's nack still counts.
            await self._send_hop_nack(
                leg.hop_nack,
                leg.next_hop,
                str(result.error or result.via),
                reason=ROUTE_STALE_REASON_HOP_QUEUED,
            )
        if leg.report_undelivered and not result.ok:
            log.warning(
                "%s: forward to %s not delivered (%s)",
                leg.label,
                leg.next_hop,
                result.error or "delivery failed",
            )

    async def _queue_leg(self, leg: _RelayLeg) -> None:
        """Hand *leg* to the outbox, which sends it with its back-off."""
        try:
            queued = await self._federation.queue_relayed(
                leg.next_hop,
                event_type=leg.event_type,
                payload=leg.payload,
                space_id=leg.space_id,
                row_key=leg.row_key,
            )
        except Exception:
            log.warning(
                "%s: queueing the forward to %s failed",
                leg.label,
                leg.next_hop,
                exc_info=True,
            )
            return
        if not queued:
            log.warning(
                "%s: forward to %s not queued (no such household, or refused)",
                leg.label,
                leg.next_hop,
            )
            if leg.hop_nack is not None:
                await self._send_hop_nack(leg.hop_nack, leg.next_hop, "not queued")
        elif leg.hop_nack is not None:
            await self._send_hop_nack(
                leg.hop_nack,
                leg.next_hop,
                "outbox",
                reason=ROUTE_STALE_REASON_HOP_QUEUED,
            )

    async def _send_hop_nack(
        self,
        nack: _HopNack,
        next_hop: str,
        why: str,
        *,
        reason: str = ROUTE_STALE_REASON_HOP_DOWN,
    ) -> None:
        """Tell the previous hop about our leg of a flagged envelope to
        *next_hop*: ``SPACE_ROUTE_STALE`` with ``reason="hop_down"`` (it can
        never take it) or ``reason="hop_queued"`` (v_99: only queued, may
        land late), walked back to the origin like the target's nack
        (through :meth:`_relay_onward`, in order with the other legs to that
        hop). A ``hop_queued`` goes at most once per route id from this
        household (its own dedup slot, apart from the one a stale or
        ``hop_down`` nack takes, so it never suppresses those).

        Why an unsigned nack is acceptable: only a household ON the path
        can start one — each hop accepts it only from the §24.11-
        authenticated ``path[position]``, and the origin only for a live
        record whose path, target and sealed-under key it names exactly.
        Such a household could already drop the envelope; what a
        ``hop_down`` adds is a retransmit, so a lying relay (or a forward
        that failed after the hop took it) could cause a second copy — the
        retransmit names the route it repeats inside its seal (``retry_of``)
        and the target takes only one of the two. The effect is bounded to
        one route invalidation and one retransmit per route_id (the record
        is consumed; a retry's nack gives up). A lying ``hop_queued`` keeps
        the origin's record (≤ 64 KiB, under the relay budget —
        :data:`_MAX_RELAY_QUEUED_PER_FIRST_HOP` — never the origin's own
        :data:`_MAX_QUEUED_PENDING_ROUTED`) longer, which also lets the liar
        time the one retransmit within that window (replay the original
        after the target's key expired, eliciting its genuine nack): the
        origin extends only for a target at v_99, whose bound ``retry_of``
        and 25 h claim drop that copy as a duplicate (Fable I1). Routing
        fields only (encryption-first): no content, no signature. Never
        raises."""
        previous = nack.previous_hop
        queued = reason == ROUTE_STALE_REASON_HOP_QUEUED
        slot = _queued_nack_slot(nack.route_id)
        if queued:
            if slot in self._seen_nacks:
                return
            if (
                nack.received_at is not None
                and time.monotonic() - nack.received_at > _PENDING_ROUTED_TTL_S
            ):
                # Held in memory past the origin's normal window (a hanging
                # hop): the record it would extend is gone already.
                log.info(
                    "SPACE_ROUTED route_id=%s: leg to %s queued after waiting"
                    " past the origin's window; no hop_queued nack",
                    nack.route_id[:8],
                    next_hop,
                )
                return
        what = f"leg to {next_hop} queued" if queued else f"next hop {next_hop} down"
        if (refused := await self._refuses_nack(previous, reason)) is not None:
            log.info(
                "SPACE_ROUTED route_id=%s: %s (%s); %s is %s, no %s nack",
                nack.route_id[:8],
                what,
                why,
                previous,
                refused,
                reason,
            )
            return
        if queued:
            # Only once it may go (Fable M2): a refused one takes no slot.
            if slot in self._seen_nacks:
                return
            self._seen_nacks[slot] = time.monotonic() + _SEEN_NACKS_TTL_S
        log.info(
            "SPACE_ROUTED route_id=%s: %s (%s); %s nack to %s",
            nack.route_id[:8],
            what,
            why,
            reason,
            previous,
        )
        await self._relay_onward(
            next_hop=previous,
            event_type=FederationEventType.SPACE_ROUTE_STALE,
            payload={
                "route_id": nack.route_id,
                "path": list(nack.path),
                "position": nack.position,
                "reason": reason,
                "stale_eph_pk": nack.stale_eph_pk,
            },
            space_id=None,
            label=f"SPACE_ROUTE_STALE route_id={nack.route_id[:8]}",
            report_undelivered=True,
        )

    async def _refuses_nack(self, hop: str, reason: str | None = None) -> str | None:
        """Why *hop* is NOT sent a ``SPACE_ROUTE_STALE`` (``None``: it is):
        never a ``space_session`` seat (not its vocabulary; it never repairs
        a route), only from v_28 (an older hop would not parse it), and a
        ``hop_queued`` only from v_99 (an older hop drops the reason)."""
        if await self._touches_seat(hop, None):
            return "a seat"
        if not await self._federation.peer_supports(
            hop, min_version=FederationCapability.MIN_FOR_ROUTE_STALE_NACK
        ):
            return "pre-v_28"
        if (
            reason == ROUTE_STALE_REASON_HOP_QUEUED
            and not await self._federation.peer_supports(
                hop, min_version=FederationCapability.MIN_FOR_ROUTE_QUEUED_NACK
            )
        ):
            return "pre-v_99"
        return None

    def attach_to(self, federation_service: FederationService) -> None:
        registry = federation_service._event_registry
        registry.register(
            FederationEventType.SPACE_ROUTED,
            self._on_routed,
        )
        registry.register(
            FederationEventType.SPACE_ROUTE_STALE,
            self._on_route_stale,
        )

    # ── Public API ─────────────────────────────────────────────────────

    async def receive_direct(self, link_id: str, frame: object) -> bool:
        """v_98 — a frame on a direct link to *link_id*, a household we hold
        no row for. Only a one-hop ``SPACE_ROUTED`` envelope from it to us
        (:func:`one_hop_frame`) is taken, and then exactly as one a relay
        hands us (:meth:`_on_routed`: origin signature, the seal to our key,
        the post-decrypt gates) — the link never vouches for more than
        "this came from *link_id*". Whether the frame was taken."""
        own = self._federation.own_instance_id
        if (
            not isinstance(frame, dict)
            or frame.get("event_type") != FederationEventType.SPACE_ROUTED.value
            or frame.get("from_instance") != link_id
            or frame.get("to_instance") != own
            or not is_one_hop(frame.get("payload"), origin=link_id, target=own)
        ):
            log.info(
                "direct link %s: a frame that is not a one-hop SPACE_ROUTED "
                "from it to us — dropped",
                link_id,
            )
            return False
        space_id = frame.get("space_id")
        await self._on_routed(
            FederationEvent(
                msg_id=str(frame.get("msg_id") or ""),
                event_type=FederationEventType.SPACE_ROUTED,
                from_instance=link_id,
                to_instance=own,
                timestamp=str(frame.get("timestamp") or ""),
                payload=frame["payload"],
                space_id=space_id if isinstance(space_id, str) and space_id else None,
            ),
            direct=True,
        )
        return True

    async def send_routed(
        self,
        *,
        path: list[str],
        target_eph_pk_b64: str,
        inner_event_type: FederationEventType,
        inner_payload: dict,
        target_identity_pk: str = "",
        is_retry: bool = False,
        space_id: str | None = None,
        first_leg: list[DeliveryResult] | None = None,
        retain: bool = True,
        raw_body_ok: bool = False,
        relay_frame_leg: bool = False,
        queue_first_leg: bool = True,
        retry_of: str | None = None,
    ) -> str:
        """Ship ``inner_event_type`` along ``path`` (origin → … → target).

        ``first_leg``, when given, receives the first leg's delivery result
        (the host hop reports honestly whether its hop took the envelope).

        ``path[0]`` MUST equal the local instance id; ``path[-1]`` is
        the ultimate target. ``target_eph_pk_b64`` is the target's
        ephemeral X25519 public key — obtained from
        :meth:`RouteDiscoveryService.discover_route` — under which the
        inner payload is sealed.

        ``target_identity_pk`` is the hex identity pk the discovery
        service pinned for ``path[-1]``
        (:meth:`RouteDiscoveryService.cached_target_identity_pk`); a
        ``SPACE_ROUTE_STALE`` nack for this send must carry exactly that
        key. ``""`` (legacy callers) falls back to the ``derive_instance_id``
        binding alone. ``is_retry`` marks the single retransmit the origin
        makes after a nack, so a nack for the retransmit gives up instead
        of looping. ``space_id`` (v_89 host hop) rides as the envelope's
        routing field on every leg: the host checks the route against that
        space, and a target reached through its GFS mailbox takes the frame
        only for a space it is in. ``retain=False`` keeps no record for a
        ``SPACE_ROUTE_STALE`` nack: a send that can never be nacked (a host
        hop, sealed to the target's static key-wrap key).

        A send that raises leaves nothing behind (the caller's retry goes
        out under a new route_id).

        ``raw_body_ok`` — the target reads a raw sealed body (a requester at
        v_87 or later; the caller knows its version). A body that is already
        ciphertext — a §25.6 sync chunk, whose record is base64url text in
        the chunk — is then sealed in its raw layout (``sync-chunk-raw-v1``,
        :mod:`socialhome.federation.relay_event_body`) whenever its JSON
        envelope would not fit one hop, so the route does not base64 that
        ciphertext twice more. Decided on the actual encoded size of this
        envelope plus the largest header a hop adds, so nothing that would
        not fit as JSON is sent as JSON. ``relay_frame_leg`` (a host hop):
        a leg of the route is a GFS relay frame, which must fit too.

        ``queue_first_leg=False`` — a first hop that does not take the
        envelope does not keep it in our outbox (``send_event(queue=False)``):
        the caller re-routes instead (:meth:`FederationService
        .send_with_mesh_fallback`), and a queued copy, sealed to a key the
        target drops within minutes, would only land late — after the sends
        re-routed meanwhile.

        ``retry_of`` — this send repeats the route with that id (the one
        retransmit after a nack): named inside the seal and bound into the
        body's AAD, so the target takes only one of the two copies. Only to
        a target at v_99 (:meth:`_retry_bound_for`); an older or
        unknown-version target gets none.

        Returns the generated ``route_id`` so the caller can correlate
        the eventual reply (the reply arrives via the dispatcher with
        :attr:`FederationEvent.routed_route_id` set to this value).
        """
        if len(path) < 2:
            raise ValueError(
                "SpaceRoutedHandler.send_routed: path must contain at"
                " least origin and target",
            )
        self_id = self._federation.own_instance_id
        if path[0] != self_id:
            raise ValueError(
                "SpaceRoutedHandler.send_routed: path[0] must equal own instance id",
            )
        now = time.monotonic()
        # Growth path: a household sending many routed events to a down
        # target with no inbound routed traffic never hits the inbound
        # prunes, so reap + cap here too or ``_pending_routed`` grows
        # unbounded.
        self._prune_eph_state(now)
        route_id = secrets.token_hex(16)
        # Mint origin ephemeral, seal the inner payload, stash priv
        # for the reply leg.
        origin_priv_b64, origin_pub_b64 = routed_crypto.generate_ephemeral_keypair()
        inner_bytes = nbjson.dumps(inner_payload, option=nbjson.OPT_SORT_KEYS)
        sent_at = await self._sent_at_for(path[-1])
        if retry_of is not None and not await self._retry_bound_for(path[-1]):
            # v_99 only: a target below it never had #1467's dedupe in a
            # release, so it gets no box (and no bound AAD it cannot open).
            retry_of = None
        routed_payload = self._sealed_forward(
            route_id=route_id,
            path=path,
            inner_event_type=inner_event_type,
            body=inner_bytes,
            body_suite=EVENT_BODY_SUITE_JSON,
            origin_keys=(origin_priv_b64, origin_pub_b64),
            target_eph_pk_b64=target_eph_pk_b64,
            sent_at=sent_at,
            hop_nack=retain,
            retry_of=retry_of,
        )
        if raw_body_ok and not _fits_as_json(
            routed_payload, relay_frame_leg=relay_frame_leg
        ):
            suite, raw = pack_event_body(inner_event_type, inner_bytes.decode())
            if suite != EVENT_BODY_SUITE_JSON:
                routed_payload = self._sealed_forward(
                    route_id=route_id,
                    path=path,
                    inner_event_type=inner_event_type,
                    body=raw,
                    body_suite=suite,
                    origin_keys=(origin_priv_b64, origin_pub_b64),
                    target_eph_pk_b64=target_eph_pk_b64,
                    sent_at=sent_at,
                    hop_nack=retain,
                    retry_of=retry_of,
                )
        self._origin_eph_state[route_id] = (
            origin_priv_b64,
            origin_pub_b64,
            now + self._eph_ttl_s,
        )
        demoted: dict[str, bytes] = {}
        if retain:
            demoted = self._record_pending(
                route_id=route_id,
                path=path,
                target_identity_pk=target_identity_pk,
                target_eph_pk_b64=target_eph_pk_b64,
                inner_event_type=inner_event_type,
                inner_payload=inner_payload,
                inner_bytes=inner_bytes,
                is_retry=is_retry,
                now=now,
                raw_body_ok=raw_body_ok,
            )
        # Origin-side dedup: if this same route_id loops back to us
        # (shouldn't happen with a valid path, but defensive), drop.
        self._seen_routes[route_id] = now + self._seen_ttl_s
        try:
            result = await self._federation.send_event(
                to_instance_id=path[1],
                event_type=FederationEventType.SPACE_ROUTED,
                payload=routed_payload,
                space_id=space_id,
                queue=queue_first_leg,
            )
        except BaseException:
            self._forget_unsent(route_id, demoted)
            raise
        if not queue_first_leg and result.error == DELIVERY_ERROR_DROPPED:
            # Never left and never will (not queued): nothing to nack.
            self._forget_unsent(route_id, demoted)
        elif _leg_queued(result):
            # Queued, not delivered: the copy may reach the target hours
            # from now, sealed to a key it dropped meanwhile — keep the
            # record for the queue's life so that nack is still honoured.
            # (A relay further on whose own leg is queued says so with a
            # ``hop_queued`` nack, v_99 — the same extension.)
            self._extend_pending(route_id, now + _QUEUED_PENDING_ROUTED_TTL_S)
        if first_leg is not None:
            first_leg.append(result)
        return route_id

    def _extend_pending(
        self, route_id: str, expires_at: float, *, relay_claimed: bool = False
    ) -> bool:
        """Keep *route_id*'s pending record (if one was retained) until
        *expires_at* — only for an inner of the always-kept class
        (≤ :data:`_MAX_RETAINED_INNER_BYTES`) that a nack would retransmit
        (never the retransmit itself: no payload, its nack gives up), once
        (a record already holding the queued window is not pushed further),
        and while its budget has room; past that it keeps the normal one.
        Our own queued first leg counts against
        :data:`_MAX_QUEUED_PENDING_ROUTED`; a relay's ``hop_queued``
        (*relay_claimed*) against its own budget —
        :data:`_MAX_RELAY_QUEUED_PER_FIRST_HOP` per ``path[1]`` and
        :data:`_MAX_RELAY_QUEUED_PENDING_ROUTED` overall — so a relay never
        crowds out our own. Returns whether it was extended."""
        record = self._pending_routed.get(route_id)
        if (
            record is None
            or record.is_retry
            or record.inner_payload_json is None
            or record.queued_window
            or record.inner_size > _MAX_RETAINED_INNER_BYTES
            or record.expires_at >= expires_at
        ):
            return False
        if relay_claimed:
            first_hop = record.path[1:2]
            relay_held = [p for p in self._pending_routed.values() if p.relay_queued]
            via_hop = sum(1 for p in relay_held if p.path[1:2] == first_hop)
            if (
                via_hop >= _MAX_RELAY_QUEUED_PER_FIRST_HOP
                or len(relay_held) >= _MAX_RELAY_QUEUED_PENDING_ROUTED
            ):
                log.info(
                    "SPACE_ROUTE_STALE hop_queued route_id=%s: relay budget"
                    " full (%d via %s, %d in all); record keeps the normal"
                    " window",
                    route_id[:8],
                    via_hop,
                    first_hop[0] if first_hop else "?",
                    len(relay_held),
                )
                return False
        else:
            held = sum(
                1
                for p in self._pending_routed.values()
                if p.queued_window and not p.relay_queued
            )
            if held >= _MAX_QUEUED_PENDING_ROUTED:
                log.debug(
                    "SPACE_ROUTED route_id=%s: %d queued sends already held for"
                    " the queue's life; this one keeps the normal window",
                    route_id[:8],
                    held,
                )
                return False
        self._pending_routed[route_id] = replace(
            record,
            expires_at=expires_at,
            queued_window=True,
            relay_queued=relay_claimed,
        )
        return True

    def _forget_unsent(self, route_id: str, demoted: dict[str, bytes]) -> None:
        """A send that never left: the caller's retry goes out under a new
        route_id, so nothing of this one may linger for the pending window —
        and what made room for it is kept again."""
        self._pending_routed.pop(route_id, None)
        self._origin_eph_state.pop(route_id, None)
        for rid, kept in demoted.items():
            if (p := self._pending_routed.get(rid)) is not None:
                self._pending_routed[rid] = replace(p, inner_payload_json=kept)

    def _sealed_forward(
        self,
        *,
        route_id: str,
        path: list[str],
        inner_event_type: FederationEventType,
        body: bytes,
        body_suite: str,
        origin_keys: tuple[str, str],
        target_eph_pk_b64: str,
        sent_at: int | None,
        hop_nack: bool,
        retry_of: str | None = None,
    ) -> dict:
        """The forward ``SPACE_ROUTED`` payload: *body* sealed for the target
        under *body_suite* (with *sent_at* bound in, v_98; *retry_of* too,
        v_99), with the origin's signature over the routing claim and the
        sealed material."""
        sealed = routed_crypto.seal_inner_body(
            body=body,
            body_suite=body_suite,
            origin_eph_priv_b64=origin_keys[0],
            origin_eph_pub_b64=origin_keys[1],
            target_eph_pub_b64=target_eph_pk_b64,
            route_id=route_id,
            inner_event_type=inner_event_type.value,
            sent_at=sent_at,
            retry_of=retry_of,
        )
        self._attach_origin_auth(
            sealed=sealed,
            route_id=route_id,
            direction="forward",
            path=path,
            inner_event_type=inner_event_type.value,
        )
        payload = {
            "route_id": route_id,
            "path": list(path),
            "position": 0,
            "direction": "forward",
            "inner_event_type": inner_event_type.value,
            "sealed": sealed,
        }
        if hop_nack:
            # Plaintext routing flag: "relays, tell me if a hop further on
            # is down" (``SPACE_ROUTE_STALE`` reason ``hop_down``) "or if
            # your leg was only queued" (``hop_queued``, v_99). An older
            # relay rebuilds the forward field by field and drops it, so a
            # relay that still sees it knows every hop behind it walks such
            # a nack back. Only a send that keeps a record sets it — without
            # one a nack could change nothing (a host hop).
            payload["hop_nack"] = True
        return payload

    def _record_pending(
        self,
        *,
        route_id: str,
        path: list[str],
        target_identity_pk: str,
        target_eph_pk_b64: str,
        inner_event_type: FederationEventType,
        inner_payload: dict,
        inner_bytes: bytes,
        is_retry: bool,
        now: float,
        raw_body_ok: bool,
    ) -> dict[str, bytes]:
        """Retain what a ``SPACE_ROUTE_STALE`` nack needs: the compact JSON
        already built for the seal (the same bytes that go on the wire —
        exact, and immune to the caller mutating its dict afterwards). The
        retransmit itself keeps nothing: a nack for it gives up before any
        payload is read. A large inner whose sender keeps its own copy gets
        an invalidate-only record; any other large one is kept, the oldest
        large records giving way to it under the budget. Returns the records
        demoted for it (``route_id`` → their inner), so a send that fails
        can keep them again."""
        retained: bytes | None = inner_bytes
        head: dict[str, str | int | float | bool] | None = None
        demoted: dict[str, bytes] = {}
        size = len(inner_bytes)
        if is_retry:
            retained = None
        elif size > _MAX_RETAINED_INNER_BYTES:
            head = _inner_head(inner_payload)
            room = (
                None
                if inner_event_type in self._lost_inner_listeners
                else self._make_room_for_large(size)
            )
            if room is None:
                retained = None
            else:
                demoted = room
        self._pending_routed[route_id] = _PendingRouted(
            target_instance_id=path[-1],
            target_identity_pk=target_identity_pk,
            target_eph_pk=target_eph_pk_b64,
            inner_event_type=inner_event_type,
            inner_payload_json=retained,
            is_retry=is_retry,
            expires_at=now + _PENDING_ROUTED_TTL_S,
            inner_head=head,
            raw_body_ok=raw_body_ok,
            path=tuple(path),
            inner_size=size,
        )
        return demoted

    def _make_room_for_large(self, size: int) -> dict[str, bytes] | None:
        """Demote the oldest kept large records to head-only until *size*
        more bytes fit :data:`_MAX_RETAINED_LARGE_BYTES`; returns what was
        demoted (``route_id`` → its inner). ``None`` when they cannot make
        room (the held ones alone fill it) — nothing is demoted then."""
        over = self._retained_large_bytes() + size - _MAX_RETAINED_LARGE_BYTES
        if over <= 0:
            return {}
        kept = sorted(
            (p.expires_at, route_id, len(p.inner_payload_json))
            for route_id, p in self._pending_routed.items()
            if p.inner_payload_json is not None
            and len(p.inner_payload_json) > _MAX_RETAINED_INNER_BYTES
        )
        if sum(n for _, _, n in kept) < over:
            return None
        demoted: dict[str, bytes] = {}
        for _expires, route_id, n in kept:
            if over <= 0:
                break
            record = self._pending_routed[route_id]
            demoted[route_id] = record.inner_payload_json or b""
            self._pending_routed[route_id] = replace(record, inner_payload_json=None)
            over -= n
            log.info(
                "SPACE_ROUTED route_id=%s: a newer large send takes its place"
                " in the large-inner budget; not kept for a retransmit",
                route_id[:8],
            )
        return demoted

    def _retained_large_bytes(self) -> int:
        """Bytes of the large inners kept right now: in ``_pending_routed``
        and held for a retransmit (:attr:`_held_large_bytes`). The table's share is summed on
        demand (only a large send asks; ≤ 2000 ``len`` calls) rather than
        counted, so no path that drops a record can let it drift."""
        return sum(self._held_large_bytes.values()) + sum(
            size
            for p in self._pending_routed.values()
            if p.inner_payload_json is not None
            and (size := len(p.inner_payload_json)) > _MAX_RETAINED_INNER_BYTES
        )

    async def send_routed_reply(
        self,
        *,
        origin: str,
        route_id: str,
        inner_event_type: FederationEventType,
        inner_payload: dict,
    ) -> None:
        """Ship a reply for an inbound forward-leg envelope.

        Looks up the cached target-side ephemeral state by ``(origin,
        route_id)`` — *origin* is the forward leg's authenticated
        ``path[0]``, the synthesised event's ``from_instance`` — (populated
        when the forward leg unwrapped at us),
        seals ``inner_payload`` under the target→origin directional
        key, and ships SPACE_ROUTED back along the reverse of the
        forward path with ``direction="reply"``.

        Raises :class:`LookupError` if no reply state exists for
        ``(origin, route_id)`` (missing entirely or expired).
        """
        now = time.monotonic()
        self._prune_eph_state(now)
        entry = self._reply_eph_state.pop((origin, route_id), None)
        if entry is None:
            raise LookupError(
                f"SpaceRoutedHandler.send_routed_reply: no reply state for"
                f" route_id={route_id[:8]} (expired or never received)",
            )
        target_priv_b64, target_pub_b64, origin_pub_b64, reply_path, _exp, space_id = (
            entry
        )
        inner_payload_json = nbjson.dumps(
            inner_payload, option=nbjson.OPT_SORT_KEYS
        ).decode()
        sealed = routed_crypto.seal_reply_payload(
            inner_payload_json=inner_payload_json,
            target_eph_priv_b64=target_priv_b64,
            target_eph_pub_b64=target_pub_b64,
            origin_eph_pub_b64=origin_pub_b64,
            route_id=route_id,
            inner_event_type=inner_event_type.value,
            sent_at=await self._sent_at_for(reply_path[-1] if reply_path else ""),
        )
        self._attach_origin_auth(
            sealed=sealed,
            route_id=route_id,
            direction="reply",
            path=reply_path,
            inner_event_type=inner_event_type.value,
        )
        # Mark the reply route_id as seen so a re-entrance is dropped.
        self._seen_routes[route_id] = now + self._seen_ttl_s
        if len(reply_path) < 2:
            # Defensive: a one-element reverse path (origin == target)
            # would mean we never had to leave the box. Shouldn't
            # happen — the forward leg requires len(path) >= 2.
            raise LookupError(
                f"SpaceRoutedHandler.send_routed_reply: reply_path too short"
                f" for route_id={route_id[:8]}",
            )
        await self._federation.send_event(
            to_instance_id=reply_path[1],
            event_type=FederationEventType.SPACE_ROUTED,
            payload={
                "route_id": route_id,
                "path": list(reply_path),
                "position": 0,
                "direction": "reply",
                "inner_event_type": inner_event_type.value,
                "sealed": sealed,
            },
            space_id=space_id,
        )

    async def _sent_at_for(self, target: str) -> int | None:
        """When we seal for *target* now (unix seconds), bound into the
        seal (v_98, the replay fix) — only for a target at v_98 (by its row
        or its mesh claim): an older one would fail the tag of an AAD it
        does not know. ``None`` otherwise."""
        try:
            fresh = await self._federation.space_member_supports(
                target, min_version=FederationCapability.MIN_FOR_ROUTED_SENT_AT
            )
        except Exception:
            log.debug("SPACE_ROUTED: %s's version not read", target, exc_info=True)
            fresh = False
        return int(time.time()) if fresh else None

    async def _retry_bound_for(self, target: str) -> bool:
        """Whether a retransmit names its ``retry_of`` to *target* (v_99,
        always bound into the body's AAD): only a target at v_99 (by its row
        or its mesh claim) — an older one would fail the tag of an AAD it
        does not know, and one of unknown version (no row, no claim) is
        treated as older. Fail-soft ``False``."""
        try:
            return await self._federation.space_member_supports(
                target,
                min_version=FederationCapability.MIN_FOR_ROUTED_RETRY_BOUND,
            )
        except Exception:
            log.debug("SPACE_ROUTED: %s's version not read", target, exc_info=True)
            return False

    async def _fresh(
        self,
        sealed: dict,
        *,
        origin: str,
        route_id: str,
        direct: bool,
        static: bool = False,
    ) -> bool:
        """Whether an unwrapped leg's ``sent_at`` (bound into its tag) is
        within the §24.11 window of now: :data:`TIMESTAMP_SKEW_SECONDS` for a
        leg sealed to an ephemeral key (it opens only while that lives), the
        relay window (:data:`RELAY_TIMESTAMP_SKEW_SECONDS`) for a host hop
        sealed to our static key — its last leg may wait in a GFS queue for
        a day, as any relayed envelope. One with none is an origin below
        v_98 (its legacy window), taken unless it came over a direct link
        (*direct*: its far end is at v_98 by the gate) or it is sealed to
        our static key by an origin at v_98 (Fable I2: such an envelope
        would otherwise be replayable for ever)."""
        try:
            sent_at = routed_crypto.sealed_sent_at(sealed)
        except ValueError:
            return False  # the tag already failed on it; never reached
        if sent_at is None:
            require = direct or (
                static
                and await self._federation.space_member_supports(
                    origin, min_version=FederationCapability.MIN_FOR_ROUTED_SENT_AT
                )
            )
            if require:
                # WARNING (final review I3): on a static-key host hop this
                # is an origin that does not know we are at v_98 yet (our
                # new card has not reached it) — visible, never silent.
                log.warning(
                    "SPACE_ROUTED route_id=%s from %s: no sent_at where one is"
                    " due; dropping",
                    route_id[:8],
                    origin,
                )
            return not require
        window = RELAY_TIMESTAMP_SKEW_SECONDS if static else TIMESTAMP_SKEW_SECONDS
        if abs(time.time() - sent_at) > window:
            log.warning(
                "SPACE_ROUTED route_id=%s: sent_at %ds off our clock; dropping"
                " (stale or replayed)",
                route_id[:8],
                int(time.time() - sent_at),
            )
            return False
        return True

    async def _touches_seat(self, sender: str, forward_to: str | None) -> bool:
        """Whether the sender, or the hop we would forward to, is a
        ``space_session`` seat of ours."""
        for inst in (sender, forward_to):
            if not inst:
                continue
            row = await self._federation_repo.get_instance(inst)
            if row is not None and row.source is InstanceSource.SPACE_SESSION:
                return True
        return False

    # ── Inbound handler ────────────────────────────────────────────────

    async def _on_routed(self, event: FederationEvent, *, direct: bool = False) -> None:
        """Forward or unwrap a routed envelope.

        Defensive validation first (path well-formed, position
        sane), then loop / cycle dedup, then either:

        * Unwrap if ``self == path[position+1]`` and that's the last
          element → unseal inner payload + dispatch with origin attribution.
        * Forward to ``path[position+1]`` otherwise — propagating the
          encrypted ``sealed`` blob untouched (relays never decrypt).
        """
        p = event.payload
        route_id = str(p.get("route_id") or "")
        path_raw = p.get("path")
        path = [str(h) for h in path_raw] if isinstance(path_raw, list) else []
        position_raw = p.get("position")
        if position_raw is None:
            return
        try:
            position = int(position_raw)
        except TypeError, ValueError:
            return
        inner_type_raw = str(p.get("inner_event_type") or "")
        sealed_raw = p.get("sealed")
        # Default direction to "forward" for forward-compat; new
        # senders always set it explicitly.
        direction = str(p.get("direction") or "forward")
        if not route_id or not path:
            log.debug("SPACE_ROUTED: missing route_id/path; dropping")
            return
        if len(path) > _MAX_ROUTED_PATH_LEN:
            # A relay trusts the path it's handed; cap its length so a
            # misbehaving confirmed peer can't submit an over-long chain.
            log.warning(
                "SPACE_ROUTED route_id=%s: path too long (%d > %d); dropping",
                route_id[:8],
                len(path),
                _MAX_ROUTED_PATH_LEN,
            )
            return
        if not isinstance(sealed_raw, dict):
            log.debug(
                "SPACE_ROUTED route_id=%s: missing/non-dict sealed blob; dropping",
                route_id[:8],
            )
            return
        if direction not in ("forward", "reply"):
            log.warning(
                "SPACE_ROUTED route_id=%s: unknown direction=%r; dropping",
                route_id[:8],
                direction,
            )
            return
        if position < 0 or position + 1 >= len(path):
            # Position points past the end of the path — the envelope
            # was already at the target or is malformed.
            log.debug(
                "SPACE_ROUTED: position=%s out of range for path_len=%s",
                position,
                len(path),
            )
            return

        try:
            inner_type = FederationEventType(inner_type_raw)
        except ValueError:
            log.warning(
                "SPACE_ROUTED: unknown inner_event_type=%r from %s; dropping",
                inner_type_raw,
                event.from_instance,
            )
            return

        now = time.monotonic()
        self._prune_expired(now)

        # Loop guard. Applied to the forward leg only — the reply
        # leg's "dedup" is the one-shot ``_origin_eph_state.pop`` on
        # unwrap (any second reply for the same route_id finds no
        # cached priv and is dropped there). Without this carve-out,
        # the origin's own ``send_routed`` entry in ``_seen_routes``
        # would block the reply that's threading back to it.
        if direction == "forward":
            if route_id in self._seen_routes:
                return
            self._seen_routes[route_id] = now + self._seen_ttl_s

        self_id = self._federation.own_instance_id
        next_index = position + 1
        next_hop = path[next_index]
        # Anti-spoof: the previous hop named at ``path[position]`` must be
        # the (§24.11-authenticated) sender. A mismatch means the envelope
        # was mis-routed or someone is replaying it off-path — drop rather
        # than forward. (The seal binds content to the target, so a
        # mismatched relay still couldn't read it; this just stops a stray
        # envelope from being re-fanned down the chain.)
        if path[position] != event.from_instance:
            log.warning(
                "SPACE_ROUTED route_id=%s: path[%d]=%s != from_instance=%s; "
                "dropping (mis-route/spoof)",
                route_id[:8],
                position,
                path[position],
                event.from_instance,
            )
            return
        # Cycle: do we appear in the forward path? (Beyond
        # position+1 — being position+1 is the legitimate "we are
        # the next hop" case.)
        if self_id in path[next_index + 1 :]:
            log.warning(
                "SPACE_ROUTED route_id=%s: cycle — self appears later in path",
                route_id[:8],
            )
            return
        # Defensive: SPACE_ROUTED that arrives at us but path[next]
        # is not us → we're not actually the next hop. Drop instead
        # of forwarding to keep a stray envelope from being re-fanned.
        if next_hop != self_id:
            log.warning(
                "SPACE_ROUTED route_id=%s: wrong-next-hop (path[%s]=%s, self=%s)",
                route_id[:8],
                next_index,
                next_hop,
                self_id,
            )
            return

        # v_89 — a ``space_session`` seat is never a mesh node: a routed
        # envelope it sent us, or one we would forward to it, is taken only
        # in the host-hop shape (``[member, host, member]`` of the routing
        # space, cards held — :meth:`HostHop.allows`).
        last = next_index == len(path) - 1
        if await self._touches_seat(
            event.from_instance, None if last else path[next_index + 1]
        ) and (
            self._host_hop is None
            or not await self._host_hop.allows(
                space_id=event.space_id, path=path, inner_type=inner_type
            )
        ):
            log.info(
                "SPACE_ROUTED route_id=%s: a seat's routed envelope is not the "
                "host-hop shape; dropping",
                route_id[:8],
            )
            return

        # We are at ``next_index``. If that's the last element, unwrap.
        if last:
            await self._unwrap_and_dispatch(
                event=event,
                route_id=route_id,
                path=path,
                direction=direction,
                inner_type=inner_type,
                inner_type_raw=inner_type_raw,
                sealed=sealed_raw,
                now=now,
                direct=direct,
            )
            return

        # Otherwise: forward to path[next_index + 1] with position
        # bumped. Relays propagate the sealed blob untouched — only
        # the endpoint that holds the matching ephemeral private half
        # can read the inner payload. Only a route id ``send_routed`` could
        # have minted goes on (Fable M3): nacks and claims key on it.
        if not _is_route_id(route_id):
            log.info("SPACE_ROUTED: implausible route id; dropping the forward")
            return
        forward_to = path[next_index + 1]
        forward = {
            "route_id": route_id,
            "path": list(path),
            "position": next_index,
            "direction": direction,
            "inner_event_type": inner_type_raw,
            "sealed": sealed_raw,
        }
        hop_nack: _HopNack | None = None
        stale_eph_pk = sealed_raw.get("target_eph_pk")
        if (
            direction == "forward"
            and p.get("hop_nack") is True
            and isinstance(stale_eph_pk, str)
            and stale_eph_pk
        ):
            # Every hop behind us understands a hop nack (an older one
            # would have dropped the flag): keep it, and tell the previous
            # hop if the next one cannot take the envelope.
            forward["hop_nack"] = True
            hop_nack = _HopNack(
                previous_hop=event.from_instance,
                route_id=route_id,
                path=tuple(path),
                position=next_index,
                stale_eph_pk=stale_eph_pk,
                received_at=now,
            )
        await self._relay_onward(
            next_hop=forward_to,
            event_type=FederationEventType.SPACE_ROUTED,
            payload=forward,
            space_id=event.space_id,
            label="SPACE_ROUTED",
            report_undelivered=False,
            hop_nack=hop_nack,
        )

    # ── Internal: unwrap + dispatch ────────────────────────────────────

    async def _unwrap_and_dispatch(
        self,
        *,
        event: FederationEvent,
        route_id: str,
        path: list[str],
        direction: str,
        inner_type: FederationEventType,
        inner_type_raw: str,
        sealed: dict,
        now: float,
        direct: bool = False,
    ) -> None:
        """Decrypt the sealed inner payload and re-dispatch it.

        ``direct`` (v_98): it came over a direct link to a household we hold
        no row for, whose far end is at v_98 — a ``sent_at`` is required.

        Forward-leg unwrap (direction="forward"): we are the target.
        Look up our target-side ephemeral priv via the discovery
        service, decrypt the origin→target ciphertext, stash the
        reply state so the inner handler can ship via
        :meth:`send_routed_reply`, and dispatch the synthesised event.

        Reply-leg unwrap (direction="reply"): we are the origin.
        Look up our origin-side ephemeral priv keyed on ``route_id``,
        decrypt the target→origin ciphertext (different key + ack
        AAD) and dispatch.
        """
        self_id = self._federation.own_instance_id
        # #692: ``path[0]`` is relay-supplied and becomes the inner
        # event's ``from_instance`` — the very field the §24.11
        # post-decrypt gates judge. Prove it before anything else runs,
        # including the stale-eph nack (which would otherwise make us a
        # signing oracle for an envelope we never accepted) and the
        # one-shot origin-ephemeral pop on the reply leg.
        if not await self._origin_authenticated(
            origin=path[0],
            route_id=route_id,
            direction=direction,
            path=path,
            inner_type_raw=inner_type_raw,
            sealed=sealed,
        ):
            return
        if direction == "forward":
            target_pub = str(sealed.get("target_eph_pk") or "")
            if not target_pub:
                log.warning(
                    "SPACE_ROUTED route_id=%s: forward sealed missing target_eph_pk",
                    route_id[:8],
                )
                return
            target_priv = self._target_eph_lookup(target_pub)
            static = False
            if (
                target_priv is None
                and self._host_hop is not None
                and await self._host_hop.allows(
                    space_id=event.space_id, path=path, inner_type=inner_type
                )
            ):
                # v_89 host hop: sealed to our static key-wrap key (the key
                # our card names), not to a discovered ephemeral.
                target_priv = self._host_hop.static_target_priv(target_pub)
                static = target_priv is not None
            if (
                target_priv is None
                and self._host_hop is not None
                and self._host_hop.static_target_priv(target_pub) is not None
            ):
                # Sealed to our long-term key-wrap key — a host hop, which
                # never uses a discovered ephemeral — that we did not take
                # (no card for its origin yet, or not the host-hop shape).
                # Nothing on the route is stale, so no SPACE_ROUTE_STALE:
                # its origin is a seat that never rediscovers a route.
                log.info(
                    "SPACE_ROUTED route_id=%s: a host hop to our key-wrap key"
                    " we do not take; dropping",
                    route_id[:8],
                )
                return
            if target_priv is None:
                await self._nack_stale_target_eph(
                    event=event,
                    route_id=route_id,
                    path=path,
                    target_pub=target_pub,
                )
                return
            try:
                # v_99: opened first — a bound body opens only with it.
                retry_of = routed_crypto.unseal_retry_of(
                    sealed=sealed, target_eph_priv_b64=target_priv, route_id=route_id
                )
            except routed_crypto.UnsupportedKemSuite as exc:
                # Its key comes from the body's KEM: an unknown suite refuses
                # the whole sealed blob, not just its retry_of.
                log.warning(
                    "SPACE_ROUTED route_id=%s: sealed blob refused (%s); dropping",
                    route_id[:8],
                    exc,
                )
                return
            except ValueError:
                log.warning(
                    "SPACE_ROUTED route_id=%s: retry_of does not open; dropping",
                    route_id[:8],
                )
                return
            try:
                body_suite, body = routed_crypto.unseal_inner_body(
                    sealed=sealed,
                    target_eph_priv_b64=target_priv,
                    route_id=route_id,
                    inner_event_type=inner_type_raw,
                    retry_of=retry_of,
                )
            except UnsupportedEventBodySuite as exc:
                # A body laid out in a way this build does not read: never
                # guessed, never nacked (nothing on the route is stale).
                log.info(
                    "SPACE_ROUTED route_id=%s: %s; dropping",
                    route_id[:8],
                    exc,
                )
                return
            except Exception:
                log.warning(
                    "SPACE_ROUTED route_id=%s: forward unseal failed; dropping",
                    route_id[:8],
                    exc_info=True,
                )
                return
            try:
                inner_payload = unpack_event_body(
                    body_suite, body, event_type=inner_type
                )
            except WrongTypeError:
                log.warning(
                    "SPACE_ROUTED route_id=%s: decoded inner_payload is not a"
                    " dict; dropping",
                    route_id[:8],
                )
                return
            except ValueError:
                log.warning(
                    "SPACE_ROUTED route_id=%s: inner_payload JSON parse failed"
                    " (%s body)",
                    route_id[:8],
                    body_suite,
                )
                return
            if not await self._fresh(
                sealed,
                origin=path[0],
                route_id=route_id,
                direct=direct,
                static=static,
            ):
                return
            inner_space = inner_payload.get("space_id")
            if event.space_id and inner_space and inner_space != event.space_id:
                # v_89 — the routing space_id is not under the origin's
                # signature (a host hop re-signs the outer leg): a payload
                # naming another space than the route is dropped.
                log.warning(
                    "SPACE_ROUTED route_id=%s: the inner payload names another "
                    "space than the route; dropping",
                    route_id[:8],
                )
                return
            origin = path[0]
            synth = FederationEvent(
                msg_id=event.msg_id,
                event_type=inner_type,
                from_instance=origin,
                to_instance=self_id,
                timestamp=event.timestamp,
                payload=inner_payload,
                space_id=event.space_id,
                epoch=event.epoch,
                routed_path=list(path),
                routed_route_id=route_id,
            )
            if await self._inner_event_allowed(synth):
                # v_98, the replay fix: a forward leg is taken once, in the
                # durable §24.11 replay cache (25 h, kept over a restart) —
                # recorded only once its gates passed (Fable I3).
                if retry_of is not None and not _is_route_id(retry_of):
                    log.warning(
                        "SPACE_ROUTED route_id=%s: implausible retry_of; dropping",
                        route_id[:8],
                    )
                    return
                # v_99: claimed under the authenticated origin (path[0]), so
                # a household that saw the route id as a relay cannot
                # pre-claim it with a route of its own.
                if not _is_route_id(
                    route_id
                ) or not await self._federation.claim_routed(origin, route_id):
                    log.warning(
                        "SPACE_ROUTED route_id=%s: already taken; dropping (replay)",
                        route_id[:8],
                    )
                    return
                if retry_of is not None and not await self._federation.claim_routed(
                    origin, retry_of
                ):
                    # The retransmit of a route we already took (its first
                    # copy arrived after all), or the late first copy's
                    # twin claimed it above: one of the two only.
                    log.info(
                        "SPACE_ROUTED route_id=%s: repeats route_id=%s, already"
                        " taken; dropping the second copy",
                        route_id[:8],
                        retry_of[:8],
                    )
                    return
                # Reply state — sealed["origin_eph_pk"] is the key the reply
                # is sealed to. Written only now, once every gate and claim
                # passed, and keyed by the authenticated origin too: a relay
                # that learned the route id cannot overwrite it with a leg of
                # its own and so redirect our reply to its key and path.
                self._reply_eph_state[(origin, route_id)] = (
                    target_priv,
                    target_pub,
                    str(sealed.get("origin_eph_pk") or ""),
                    list(reversed(path)),
                    now + self._eph_ttl_s,
                    event.space_id,
                )
                await self._dispatcher(synth)
            return

        # direction == "reply" — we are the origin. The one-shot state is
        # popped only once the reply opens under it: an on-path household
        # that knows the route id cannot burn it with a junk reply.
        entry = self._origin_eph_state.get(route_id)
        if entry is None:
            log.warning(
                "SPACE_ROUTED route_id=%s: no cached origin_eph_priv"
                " (expired or unsolicited reply); dropping",
                route_id[:8],
            )
            return
        origin_priv, _origin_pub, _exp = entry
        try:
            inner_payload_json = routed_crypto.unseal_reply_payload(
                sealed=sealed,
                origin_eph_priv_b64=origin_priv,
                route_id=route_id,
                inner_event_type=inner_type_raw,
            )
        except Exception:
            log.warning(
                "SPACE_ROUTED route_id=%s: reply unseal failed; dropping",
                route_id[:8],
                exc_info=True,
            )
            return
        self._origin_eph_state.pop(route_id, None)
        try:
            inner_payload = nbjson.loads(inner_payload_json)
        except ValueError, TypeError:
            log.warning(
                "SPACE_ROUTED route_id=%s: reply inner_payload JSON parse failed",
                route_id[:8],
            )
            return
        if not isinstance(inner_payload, dict):
            log.warning(
                "SPACE_ROUTED route_id=%s: reply inner_payload is not a dict",
                route_id[:8],
            )
            return
        if not await self._fresh(
            sealed, origin=path[0], route_id=route_id, direct=direct
        ):
            return
        origin = path[0]
        synth = FederationEvent(
            msg_id=event.msg_id,
            event_type=inner_type,
            from_instance=origin,
            to_instance=self_id,
            timestamp=event.timestamp,
            payload=inner_payload,
            space_id=event.space_id,
            epoch=event.epoch,
            # The reply is the terminal leg of the round-trip — no
            # need to set routed_route_id, no further reply expected.
            routed_path=list(path),
        )
        if await self._inner_event_allowed(synth):
            await self._dispatcher(synth)

    def _attach_origin_auth(
        self,
        *,
        sealed: dict[str, str],
        route_id: str,
        direction: str,
        path: list[str],
        inner_event_type: str,
    ) -> None:
        """Stamp the v_31 origin-authentication fields onto ``sealed``.

        We are ``path[0]`` of the leg being sent, so we sign the routing
        claim + the sealed material with our Ed25519 identity key and
        ship the matching pub alongside. Mutates ``sealed`` in place —
        the three fields are siblings of the KEM fields, not part of the
        AEAD, which is what makes them wire-additive: a pre-v_31
        endpoint reads the sealed blob by name and never sees them.

        Always attached, never gated on the target's ``proto_version``:
        the whole point of the mesh is reaching a household we have no
        ``remote_instances`` row for, so there is frequently no version
        to gate on, and a missing signature is exactly what the receiver
        must be able to call out.
        """
        sealed["origin_identity_pk"] = self._federation.own_identity_pk.hex()
        sealed["origin_sig_suite"] = routed_crypto.ROUTED_ORIGIN_SIG_SUITE_ED25519
        sealed["origin_sig"] = routed_crypto.sign_routed_origin(
            seed=self._federation.own_identity_seed,
            route_id=route_id,
            direction=direction,
            path=path,
            inner_event_type=inner_event_type,
            sealed=sealed,
        )

    async def _origin_authenticated(
        self,
        *,
        origin: str,
        route_id: str,
        direction: str,
        path: list[str],
        inner_type_raw: str,
        sealed: dict,
    ) -> bool:
        """Is ``path[0]`` really the household that authored this leg?

        The hop checks in :meth:`_on_routed` bind only the previous and
        the next hop. ``path[0]`` travels inside a payload the previous
        hop wrote, and the unwrap turns it into the inner event's
        ``from_instance`` — so before v_31 any mesh peer that had probed
        us for a route could seal a decryptable payload, claim to be a
        member household, and walk past the ban check and the Follower
        write gate that judge exactly that field (#692).

        The proof reuses keys the receiver already has, per the
        "no new key when an existing one proves it" rule:

        * a pinned ``remote_instances.remote_identity_pk`` when we have
          a row for the claimed origin (paired, or seated from an invite
          link), which is the same key the §24.11 pipeline verifies that
          household's direct envelopes against; otherwise
        * the shipped ``origin_identity_pk``, self-authenticating
          because an ``instance_id`` **is** the SHA-256 fingerprint of
          the identity key (§4.1.2) — the same
          :func:`~socialhome.crypto.derive_instance_id` binding the
          ROUTE_FOUND and ROUTE_STALE checks use. A mesh origin we have
          never paired with has no row, so without this fallback the fix
          would sever exactly the households the mesh exists for.

        Unsigned (pre-v_31) envelopes are the migration window and it is
        deliberately narrow: accepted only from a claimed origin we hold
        a row for whose advertised ``proto_version`` is below
        :data:`FederationCapability.MIN_FOR_ROUTED_ORIGIN_SIGNATURE`,
        logged at INFO so the window is countable in the logs and closes
        on its own as peers upgrade. No row → no version and no key →
        refuse, because that is indistinguishable from the forgery.
        """
        sig = str(sealed.get("origin_sig") or "")
        pinned = await self._federation.peer_identity_public_key(origin)
        if not sig:
            if pinned is None:
                log.warning(
                    "SPACE_ROUTED route_id=%s: unsigned inner event from unknown"
                    " origin %s (no peer row); dropping",
                    route_id[:8],
                    origin,
                )
                return False
            if await self._federation.peer_supports(
                origin,
                min_version=FederationCapability.MIN_FOR_ROUTED_ORIGIN_SIGNATURE,
            ):
                log.warning(
                    "SPACE_ROUTED route_id=%s: origin %s advertises v_%d+ but the"
                    " inner event carries no origin signature; dropping (forged"
                    " path[0]?)",
                    route_id[:8],
                    origin,
                    FederationCapability.MIN_FOR_ROUTED_ORIGIN_SIGNATURE,
                )
                return False
            log.info(
                "SPACE_ROUTED route_id=%s: accepting unsigned inner event from"
                " pre-v_31 origin %s (legacy window — closes when it upgrades)",
                route_id[:8],
                origin,
            )
            return True
        shipped: bytes | None = None
        shipped_hex = str(sealed.get("origin_identity_pk") or "")
        if shipped_hex:
            try:
                shipped = bytes.fromhex(shipped_hex)
            except ValueError:
                log.warning(
                    "SPACE_ROUTED route_id=%s: malformed origin_identity_pk; dropping",
                    route_id[:8],
                )
                return False
        if pinned is None and shipped is None:
            log.warning(
                "SPACE_ROUTED route_id=%s: signed inner event from unknown origin"
                " %s carries no origin_identity_pk; dropping",
                route_id[:8],
                origin,
            )
            return False
        if pinned is not None and shipped is not None and shipped != pinned:
            log.warning(
                "SPACE_ROUTED route_id=%s: origin_identity_pk does not match the"
                " key pinned for %s; dropping",
                route_id[:8],
                origin,
            )
            return False
        if pinned is None:
            assert shipped is not None  # narrowed by the guard above
            try:
                derived = derive_instance_id(shipped)
            except ValueError:
                log.warning(
                    "SPACE_ROUTED route_id=%s: origin_identity_pk is not a 32-byte"
                    " Ed25519 key; dropping",
                    route_id[:8],
                )
                return False
            if derived != origin:
                log.warning(
                    "SPACE_ROUTED route_id=%s: origin_identity_pk does not derive"
                    " to path[0]=%s (got %s); dropping",
                    route_id[:8],
                    origin,
                    derived,
                )
                return False
        identity_pk = pinned if pinned is not None else shipped
        assert identity_pk is not None  # one of the two is always set here
        try:
            verified = routed_crypto.verify_routed_origin(
                identity_pk=identity_pk,
                route_id=route_id,
                direction=direction,
                path=path,
                inner_event_type=inner_type_raw,
                sealed=sealed,
                sig_b64=sig,
                sig_suite=str(sealed.get("origin_sig_suite") or ""),
            )
        except routed_crypto.UnsupportedRoutedOriginSuite:
            log.info(
                "SPACE_ROUTED route_id=%s: unsupported origin sig_suite=%r;"
                " dropping (no fallback)",
                route_id[:8],
                sealed.get("origin_sig_suite"),
            )
            return False
        if not verified:
            log.warning(
                "SPACE_ROUTED route_id=%s: origin signature does not verify under"
                " the identity of path[0]=%s; dropping (forged origin)",
                route_id[:8],
                origin,
            )
            return False
        return True

    async def _inner_event_allowed(self, synth: FederationEvent) -> bool:
        """Run the §24.11 post-decrypt gates on a synthesised inner event.

        The unwrap is the one place a fully-formed
        :class:`FederationEvent` reaches a dispatch handler without having
        travelled through :class:`InboundPipeline`: the pipeline judged
        the OUTER ``SPACE_ROUTED`` envelope, which is a routing envelope
        from the previous relay hop. Nothing had yet asked whether the
        ORIGIN household is banned from the space, or whether it holds a
        seat there that may write — so the mesh was a way around both
        gates, and a §D2 direct-paired Follower household is mesh-capable.

        The steps are the pipeline's own
        (:meth:`FederationService.post_decrypt_gate_steps`), composed
        rather than re-implemented, so the two paths cannot drift.

        The context is rebuilt for the inner event: the ban check reads
        ``envelope["space_id"]``, and a routed envelope deliberately
        carries none in plaintext (a relay must not learn which space is
        being served), so the space is taken from the inner event —
        routing field first, then the payload's own copy.
        """
        # v_89 — the origin's own class: a household we hold only as a
        # ``space_session`` seat keeps the seat vocabulary whatever route
        # its envelope took (a paired mesh route has no seat hop to check).
        origin_row = await self._federation_repo.get_instance(synth.from_instance)
        try:
            await make_check_peer_class()(
                InboundContext(
                    envelope={"event_type": synth.event_type.value},
                    instance=origin_row,
                )
            )
        except ValueError:
            return False
        payload = synth.payload if isinstance(synth.payload, dict) else {}
        ctx = InboundContext(
            envelope={
                "space_id": (synth.space_id or payload.get("space_id") or None),
                "from_instance": synth.from_instance,
            },
            event=synth,
        )
        return await run_post_decrypt_gates(
            ctx,
            steps=self._federation.space_write_gates(),
        )

    # ── Route-stale nack (SPACE_ROUTE_STALE) ───────────────────────────

    async def _nack_stale_target_eph(
        self,
        *,
        event: FederationEvent,
        route_id: str,
        path: list[str],
        target_pub: str,
    ) -> None:
        """Target-side: we hold no private half for ``target_pub`` (we
        restarted, or the origin's route cache outlived our key). Tell
        the previous hop so the nack can walk back to the origin — or,
        if that hop predates v_28, drop exactly as before.

        The destination is ``event.from_instance`` — never recomputed
        from ``path``: :meth:`_on_routed` already enforced
        ``path[position] == event.from_instance`` before calling the
        unwrap, so the two agree, and the §24.11-authenticated sender
        is the value we trust.
        """
        prev_hop = event.from_instance
        if await self._touches_seat(prev_hop, None):
            # Never to a ``space_session`` seat: not its vocabulary, and
            # nothing it relays is sealed to an ephemeral (host hops only).
            log.info(
                "SPACE_ROUTED route_id=%s: no target_eph_priv for pub=%s;"
                " the previous hop is a seat — dropping without a nack",
                route_id[:8],
                target_pub[:8],
            )
            return
        if not await self._federation.peer_supports(
            prev_hop, min_version=FederationCapability.MIN_FOR_ROUTE_STALE_NACK
        ):
            log.warning(
                "SPACE_ROUTED route_id=%s: no cached target_eph_priv"
                " for pub=%s (expired or unknown); dropping",
                route_id[:8],
                target_pub[:8],
            )
            log.debug(
                "SPACE_ROUTED route_id=%s: previous hop %s is pre-v_28;"
                " no SPACE_ROUTE_STALE nack sent",
                route_id[:8],
                prev_hop,
            )
            return
        payload = {
            "route_id": route_id,
            "path": list(path),
            # Mirrors SPACE_ROUTED: ``position`` names the hop that SENT
            # this nack hop — the target sits at the end of the path.
            "position": len(path) - 1,
            "target_identity_pk": self._federation.own_identity_pk.hex(),
            "stale_eph_pk": target_pub,
            "sig": routed_crypto.sign_route_stale(
                seed=self._federation.own_identity_seed,
                route_id=route_id,
                stale_eph_pk_b64=target_pub,
            ),
            "sig_suite": routed_crypto.ROUTE_STALE_SIG_SUITE_ED25519,
        }
        try:
            result = await self._federation.send_event(
                to_instance_id=prev_hop,
                event_type=FederationEventType.SPACE_ROUTE_STALE,
                payload=payload,
            )
        except Exception:
            log.warning(
                "SPACE_ROUTED route_id=%s: SPACE_ROUTE_STALE nack to %s failed",
                route_id[:8],
                prev_hop,
                exc_info=True,
            )
            return
        if not result.ok:
            # ``send_event`` reports delivery failure as ``ok=False``, not
            # an exception. A nack that never left IS the pre-v_28 silent
            # drop — worth seeing.
            log.warning(
                "SPACE_ROUTED route_id=%s: SPACE_ROUTE_STALE nack to %s not"
                " delivered (%s)",
                route_id[:8],
                prev_hop,
                result.error or "delivery failed",
            )
            return
        # A handled condition — INFO, not WARNING: the demo harness's log
        # audit treats unexpected WARNINGs as failures, and the nack IS
        # the recovery path here.
        log.info(
            "SPACE_ROUTED route_id=%s: no cached target_eph_priv for pub=%s"
            " (expired or unknown); nacked to %s",
            route_id[:8],
            target_pub[:8],
            prev_hop,
        )

    async def _on_route_stale(self, event: FederationEvent) -> None:
        """Walk a ``SPACE_ROUTE_STALE`` nack one hop back toward the origin.

        ``position`` names the hop that SENT this nack hop, so a relay
        at index ``i`` receives ``position == i + 1`` and forwards to
        ``path[i - 1]`` with ``position = i``. When ``position - 1 == 0``
        we are the origin and hand off to
        :meth:`_on_route_stale_at_origin`.

        Structural validation mirrors :meth:`_on_routed`. Relays do NOT
        verify the Ed25519 signature: verifying needs nothing a relay
        has that the origin lacks (the identity pk travels in the
        payload and is pinned by ``derive_instance_id`` against
        ``path[-1]``), the same bytes reach the origin either way, and
        a relay that verified would be deciding for the origin which
        nacks it gets to see. The origin (T3) is the enforcement point.
        A relay's nack (``reason`` :data:`ROUTE_STALE_REASON_HOP_DOWN`, or
        :data:`ROUTE_STALE_REASON_HOP_QUEUED` from v_99) carries no
        signature and no identity pk, so those checks are skipped for it;
        every structural walk-back check below applies the same. A
        ``hop_queued`` takes its own dedup slot (:func:`_queued_nack_slot`)
        and goes on only to a hop at v_99. A nack without ``reason`` is the
        target's signed one; any other ``reason`` is dropped.

        Fail-soft throughout — a nack never raises into the dispatcher.
        """
        p = event.payload
        route_id_raw = p.get("route_id")
        path_raw = p.get("path")
        position_raw = p.get("position")
        sig = p.get("sig")
        sig_suite = p.get("sig_suite")
        target_identity_pk = p.get("target_identity_pk")
        stale_eph_pk = p.get("stale_eph_pk")
        reason: str | None = None
        if "reason" in p:
            raw_reason = p.get("reason")
            if isinstance(raw_reason, str) and raw_reason in _HOP_NACK_REASONS:
                reason = raw_reason
        if "reason" in p and reason is None:
            log.info(
                "SPACE_ROUTE_STALE from %s: unknown reason %r; dropping (no fallback)",
                event.from_instance,
                p.get("reason"),
            )
            return
        if (
            not isinstance(route_id_raw, str)
            or not _is_route_id(route_id_raw)
            or not isinstance(path_raw, list)
            or not path_raw
            or not all(isinstance(h, str) for h in path_raw)
            or isinstance(position_raw, bool)
            or not isinstance(position_raw, int)
            or not isinstance(stale_eph_pk, str)
            or not stale_eph_pk
            or (
                reason is None
                and (
                    not isinstance(sig, str)
                    or not isinstance(sig_suite, str)
                    or not isinstance(target_identity_pk, str)
                )
            )
        ):
            log.debug(
                "SPACE_ROUTE_STALE: malformed payload from %s; dropping",
                event.from_instance,
            )
            return
        route_id: str = route_id_raw
        path: list[str] = list(path_raw)
        position: int = position_raw
        if len(path) > _MAX_ROUTED_PATH_LEN:
            log.warning(
                "SPACE_ROUTE_STALE route_id=%s: path too long (%d > %d); dropping",
                route_id[:8],
                len(path),
                _MAX_ROUTED_PATH_LEN,
            )
            return
        if not 1 <= position < len(path):
            log.debug(
                "SPACE_ROUTE_STALE route_id=%s: position=%s out of range for"
                " path_len=%s; dropping",
                route_id[:8],
                position,
                len(path),
            )
            return
        # Anti-spoof: the hop named at ``path[position]`` must be the
        # §24.11-authenticated sender.
        if path[position] != event.from_instance:
            log.warning(
                "SPACE_ROUTE_STALE route_id=%s: path[%d]=%s != from_instance=%s;"
                " dropping (mis-route/spoof)",
                route_id[:8],
                position,
                path[position],
                event.from_instance,
            )
            return
        self_id = self._federation.own_instance_id
        if path[position - 1] != self_id:
            log.warning(
                "SPACE_ROUTE_STALE route_id=%s: wrong-next-hop (path[%d]=%s, self=%s)",
                route_id[:8],
                position - 1,
                path[position - 1],
                self_id,
            )
            return
        # Cheap early-shed, no key material needed: the carried identity
        # pk must be the one ``path[-1]`` is derived from, or this cannot
        # be a nack for this route. (A relay's nack carries none: the
        # origin binds it to its record instead.)
        if reason is None and not _identity_derives_to(
            route_id, str(target_identity_pk), path[-1]
        ):
            return
        # At the origin the slot is taken only once the nack matched our
        # record (:meth:`_consume_nacked`): a bad nack from the first hop
        # never burns it for the genuine one (Fable M2).
        now = time.monotonic()
        self._prune_expired(now)
        if position - 1 == 0:
            if route_id in self._seen_nacks:
                log.debug(
                    "SPACE_ROUTE_STALE route_id=%s: already acted on; ignoring",
                    route_id[:8],
                )
                return
            if reason is not None:
                await self._on_hop_nack_at_origin(
                    event=event,
                    route_id=route_id,
                    path=path,
                    stale_eph_pk=stale_eph_pk,
                    reason=reason,
                )
                return
            await self._on_route_stale_at_origin(
                event=event,
                route_id=route_id,
                path=path,
                target_identity_pk=str(target_identity_pk),
                stale_eph_pk=stale_eph_pk,
                sig=str(sig),
                sig_suite=str(sig_suite),
            )
            return
        # Relays: dedup AFTER every structural check, on purpose. Everything
        # above is a deterministic reject of input the legitimate
        # previous hop would never send, so no genuine nack is lost by
        # checking it first — and only that authenticated previous hop
        # (``path[position] == from_instance``, ``path[position-1] ==
        # self``) can reach this line. Dedup-first would let any peer
        # that learned the route_id (a relay further down the path,
        # say, which is also paired with us) burn the slot with a
        # malformed nack and suppress the real one that follows.
        slot = (
            _queued_nack_slot(route_id)
            if reason == ROUTE_STALE_REASON_HOP_QUEUED
            else route_id
        )
        if slot in self._seen_nacks:
            log.debug(
                "SPACE_ROUTE_STALE route_id=%s: already forwarded; ignoring duplicate",
                route_id[:8],
            )
            return
        self._seen_nacks[slot] = now + _SEEN_NACKS_TTL_S

        next_hop = path[position - 2]
        if (refused := await self._refuses_nack(next_hop, reason)) is not None:
            # A seat is never a mesh origin (host hops only, nothing to
            # repair) and a pre-v_28 hop cannot parse it: the nack ends
            # here — for that leg, the behaviour before v_28.
            log.log(
                logging.INFO if refused in ("a seat", "pre-v_99") else logging.DEBUG,
                "SPACE_ROUTE_STALE route_id=%s: next hop %s is %s; nack ends here",
                route_id[:8],
                next_hop,
                refused,
            )
            return
        onward: dict[str, object] = {
            "route_id": route_id,
            "path": list(path),
            "position": position - 1,
            "stale_eph_pk": stale_eph_pk,
        }
        if reason is not None:
            onward["reason"] = reason
        else:
            onward |= {
                "target_identity_pk": target_identity_pk,
                "sig": sig,
                "sig_suite": sig_suite,
            }
        await self._relay_onward(
            next_hop=next_hop,
            event_type=FederationEventType.SPACE_ROUTE_STALE,
            payload=onward,
            space_id=None,
            label=f"SPACE_ROUTE_STALE route_id={route_id[:8]}",
            report_undelivered=True,
        )

    async def _on_route_stale_at_origin(
        self,
        *,
        event: FederationEvent,
        route_id: str,
        path: list[str],
        target_identity_pk: str,
        stale_eph_pk: str,
        sig: str,
        sig_suite: str,
    ) -> None:
        """Origin-side handling of a ``SPACE_ROUTE_STALE`` nack — the
        enforcement point.

        :meth:`_on_route_stale` has already checked the structural
        invariants (path cap, position, ``path[position] == sender``,
        ``path[0] == self``, ``derive_instance_id(pk) == path[-1]``,
        no slot taken yet for ``route_id``). This method does the
        origin-only work, in order, each step a fail-closed drop; the dedup
        slot is taken only when it passes (:meth:`_consume_nacked`):

        1. ``route_id`` names a live :class:`_PendingRouted` — bounds
           replay to the pending window (:data:`_PENDING_ROUTED_TTL_S`);
           a nack for a send we never made is a no-op.
        2. ``path[-1]`` is that record's target.
        3. ``target_identity_pk`` equals the pk *we* pinned at discovery
           (second, independent binding — the relay check only proved
           the carried pk derives to ``path[-1]``). An empty pin (legacy
           caller) falls back to re-deriving against the record's target.
        4. ``stale_eph_pk`` is exactly the eph *we* sealed this route_id
           under. Checked before the signature so a relay that swapped
           the envelope's ``target_eph_pk`` cannot turn the target into a
           signing oracle: the target only ever produces a useful
           signature over ``(route_id, P_real)`` when it genuinely lacks
           P_real's private half — the sole legitimate case.
        5. The Ed25519 signature verifies; an unknown ``sig_suite`` is a
           hard reject, never a fallback.
        6. Pop the record — one nack per envelope.
        7. Invalidate the cached route only if it still points at the
           nacked key (:meth:`RouteDiscoveryService.invalidate_if_eph`).
           N envelopes sealed under one dead key nack back one by one;
           the first rebuilds the route, the rest must not evict it.
        8. Retransmit the retained inner once (never for a nacked retry,
           never for an inner that was not kept, never without a fresh
           route).
           ``discover_route`` is cache-first, so a late nack after the
           rebuild retransmits over the fresh route with zero floods.
        9. No route on rediscovery (or the retransmit raised) → NOT
           terminal yet: :meth:`_schedule_deferred_retransmit` keeps the
           intent alive for one bounded re-attempt. The pending record
           stays popped, so a replayed nack still finds nothing; the
           deferral table is a strong-ref + once-only guard, never an
           acceptance path.

        Drops of expected attacker / replay input log at DEBUG or INFO;
        WARNING is reserved for a send failure. Never raises.
        """
        now = time.monotonic()
        pending = self._pending_routed.get(route_id)
        if pending is None or pending.expires_at <= now:
            log.debug(
                "SPACE_ROUTE_STALE route_id=%s from %s: no pending routed send for"
                " this route_id (not ours / too old); ignoring",
                route_id[:8],
                event.from_instance,
            )
            return
        target = pending.target_instance_id
        if path[-1] != target:
            log.debug(
                "SPACE_ROUTE_STALE route_id=%s: names a different target"
                " (path[-1]=%s, we sent to %s); ignoring",
                route_id[:8],
                path[-1],
                target,
            )
            return
        if pending.target_identity_pk:
            if target_identity_pk != pending.target_identity_pk:
                log.debug(
                    "SPACE_ROUTE_STALE route_id=%s: target_identity_pk differs from"
                    " the key pinned at discovery for %s; ignoring",
                    route_id[:8],
                    target,
                )
                return
        else:
            # No pin available for this send (a caller predating the
            # pin): the derive binding to OUR recorded target is the
            # only key binding left — re-check it here rather than lean
            # on the relay step alone. Never acceptance on its own; the
            # signature check below still has to pass.
            log.debug(
                "SPACE_ROUTE_STALE route_id=%s: identity pin unavailable for"
                " this send; relying on derive_instance_id + signature",
                route_id[:8],
            )
            try:
                derived = derive_instance_id(bytes.fromhex(target_identity_pk))
            except ValueError:
                log.debug(
                    "SPACE_ROUTE_STALE route_id=%s: malformed target_identity_pk;"
                    " ignoring",
                    route_id[:8],
                )
                return
            if derived != target:
                log.debug(
                    "SPACE_ROUTE_STALE route_id=%s: target_identity_pk derives to"
                    " %s, not our target %s; ignoring",
                    route_id[:8],
                    derived,
                    target,
                )
                return
        if stale_eph_pk != pending.target_eph_pk:
            log.debug(
                "SPACE_ROUTE_STALE route_id=%s: nack names an eph we never sealed"
                " under for this route_id; ignoring",
                route_id[:8],
            )
            return
        try:
            verified = routed_crypto.verify_route_stale(
                identity_pk=bytes.fromhex(target_identity_pk),
                route_id=route_id,
                stale_eph_pk_b64=stale_eph_pk,
                sig_b64=sig,
                sig_suite=sig_suite,
            )
        except routed_crypto.UnsupportedRouteStaleSuite:
            log.info(
                "SPACE_ROUTE_STALE route_id=%s: unsupported sig_suite=%r;"
                " ignoring (no fallback)",
                route_id[:8],
                sig_suite,
            )
            return
        except ValueError:
            log.debug(
                "SPACE_ROUTE_STALE route_id=%s: malformed target_identity_pk; ignoring",
                route_id[:8],
            )
            return
        if not verified:
            log.info(
                "SPACE_ROUTE_STALE route_id=%s: signature does not verify under the"
                " target identity for %s; ignoring",
                route_id[:8],
                target,
            )
            return
        await self._consume_nacked(route_id, pending, stale_eph_pk, kind="stale")

    async def _on_hop_nack_at_origin(
        self,
        *,
        event: FederationEvent,
        route_id: str,
        path: list[str],
        stale_eph_pk: str,
        reason: str,
    ) -> None:
        """Origin-side handling of a relay's nack. There is no signature to
        verify (see :meth:`_send_hop_nack`); it is honoured only for a live
        pending record whose target, sealed-under key AND whole path it
        names — so only a household on that very path can have started it.
        ``stale_eph_pk`` here means "the key the envelope was sealed under"
        (nothing is stale; it binds the nack to our send).

        * ``hop_down`` — a hop further along could not take our envelope:
          handled exactly like a verified stale nack
          (:meth:`_act_on_verified_nack`).
        * ``hop_queued`` (v_99) — a relay's leg was only queued: the record
          is kept for the queue's life (:meth:`_extend_pending`, under the
          relay budget, apart from our own queued first legs) so the
          target's late signed nack is still honoured — only for a target at
          v_99 (:meth:`_retry_bound_for`: the retransmit's bound
          ``retry_of`` drops a relay-timed duplicate). Nothing else: the record is not
          consumed, the route not invalidated, nothing retransmitted. A
          second one for the route changes nothing.

        Never raises."""
        now = time.monotonic()
        pending = self._pending_routed.get(route_id)
        if pending is None or pending.expires_at <= now:
            log.debug(
                "SPACE_ROUTE_STALE %s route_id=%s from %s: no pending"
                " routed send for this route_id; ignoring",
                reason,
                route_id[:8],
                event.from_instance,
            )
            return
        if (
            path[-1] != pending.target_instance_id
            or stale_eph_pk != pending.target_eph_pk
            or tuple(path) != pending.path
        ):
            log.debug(
                "SPACE_ROUTE_STALE %s route_id=%s: names another route,"
                " target or key than we sent; ignoring",
                reason,
                route_id[:8],
            )
            return
        if reason == ROUTE_STALE_REASON_HOP_QUEUED:
            # Fable I1: a lying relay could replay the original after the
            # target's key expired, eliciting its genuine nack, and so time
            # our one retransmit. Only a v_99 target gets a bound
            # ``retry_of`` whose 25 h claim drops that copy as a duplicate.
            if not await self._retry_bound_for(pending.target_instance_id):
                log.info(
                    "SPACE_ROUTE_STALE hop_queued route_id=%s: %s is below"
                    " v_99 (no bound retry_of); record keeps the normal window",
                    route_id[:8],
                    pending.target_instance_id,
                )
                return
            if self._extend_pending(
                route_id, now + _QUEUED_PENDING_ROUTED_TTL_S, relay_claimed=True
            ):
                log.info(
                    "SPACE_ROUTE_STALE hop_queued route_id=%s: a relay's leg to"
                    " %s was queued; record kept for the queue's life",
                    route_id[:8],
                    pending.target_instance_id,
                )
            return
        await self._consume_nacked(route_id, pending, stale_eph_pk, kind=reason)

    async def _consume_nacked(
        self, route_id: str, pending: _PendingRouted, stale_eph_pk: str, *, kind: str
    ) -> None:
        """A nack checked against *pending* (*kind*: ``stale`` or
        ``hop_down``): take the dedup slot, consume the record and act."""
        # One nack per envelope: consume the record before any await so a
        # concurrent duplicate finds nothing.
        self._seen_nacks[route_id] = time.monotonic() + _SEEN_NACKS_TTL_S
        self._pending_routed.pop(route_id, None)
        # A kept large inner stays counted in the budget while its nack is
        # handled (and while a deferred attempt holds it).
        kept = pending.inner_payload_json
        if kept is not None and len(kept) > _MAX_RETAINED_INNER_BYTES:
            self._held_large_bytes[route_id] = len(kept)
        try:
            await self._act_on_verified_nack(
                route_id=route_id, pending=pending, stale_eph_pk=stale_eph_pk, kind=kind
            )
        finally:
            if route_id not in self._deferred_retransmits:
                self._held_large_bytes.pop(route_id, None)

    async def _act_on_verified_nack(
        self,
        *,
        route_id: str,
        pending: _PendingRouted,
        stale_eph_pk: str,
        kind: str = "stale",
    ) -> None:
        """Invalidate, rediscover and retransmit for a verified nack whose
        record was already consumed (steps 6–9 of :meth:`_on_route_stale`).
        Never raises."""
        target = pending.target_instance_id
        route_service = self._route_service
        if route_service is None:
            log.info(
                "SPACE_ROUTE_STALE route_id=%s: verified for %s but no route"
                " service attached; route not invalidated",
                route_id[:8],
                target,
            )
            return
        # ``state`` feeds both the success line and the ``except`` branch's
        # deferral below. Bind it before the ``try`` so a raising
        # ``invalidate_if_eph`` (a bad double, a future refactor) cannot turn
        # the fail-soft branch into an UnboundLocalError.
        state = "invalidated"
        try:
            # Conditional: only a cache entry still pointing at the nacked
            # key is stale. A sibling nack may already have rebuilt the
            # route under a fresh key — evicting THAT would re-flood once
            # per lost envelope instead of once per restart.
            dropped = await route_service.invalidate_if_eph(
                target, target_eph_pk=stale_eph_pk
            )
            state = "invalidated" if dropped else "already rebuilt"
            if pending.is_retry:
                log.info(
                    "SPACE_ROUTE_STALE route_id=%s: route to %s %s; retry"
                    " also nacked, giving up on %s",
                    route_id[:8],
                    target,
                    state,
                    pending.inner_event_type.value,
                )
                return
            if pending.inner_payload_json is None:
                listener = self._lost_inner_listeners.get(pending.inner_event_type)
                # With a listener the sender sends it again (INFO). Without
                # one, newer large sends took the large-inner budget: this
                # household cannot send it again, and says so.
                log.log(
                    logging.INFO if listener is not None else logging.WARNING,
                    "SPACE_ROUTE_STALE route_id=%s: route to %s %s;"
                    " large inner %s not retransmitted (%s)",
                    route_id[:8],
                    target,
                    state,
                    pending.inner_event_type.value,
                    "its sender is told"
                    if listener is not None
                    else "not kept: newer sends took the large-inner budget",
                )
                if listener is not None:
                    await self._report_lost_inner(listener, pending)
                return
            # ``discover_route`` is cache-first (a late nack after the
            # rebuild costs zero floods), single-flights per target and
            # honours the negative cooldown, so a burst of nacks for one
            # target costs at most one flood.
            discovery = await route_service.discover_route(target)
            if discovery is None or len(discovery[0]) < 2:
                # The target may simply not be up yet (its late
                # ROUTE_FOUND gets cached after the flood window) — keep
                # the intent alive for one deferred, cache-first attempt.
                self._schedule_deferred_retransmit(
                    route_id=route_id,
                    pending=pending,
                    route_service=route_service,
                    state=state,
                    reason=f"{kind} nack, no route on rediscovery",
                )
                return
            new_route_id = await self._retransmit_pending(
                pending=pending,
                inner_payload_json=pending.inner_payload_json,
                discovery=discovery,
                route_service=route_service,
                retry_of=route_id,
            )
        except Exception:
            log.warning(
                "SPACE_ROUTE_STALE route_id=%s: rediscover/retransmit to %s failed",
                route_id[:8],
                target,
                exc_info=True,
            )
            # A transient transport / discovery failure gets the same one
            # deferred attempt as an empty rediscovery; fail-soft either way.
            self._schedule_deferred_retransmit(
                route_id=route_id,
                pending=pending,
                route_service=route_service,
                state=state,
                reason=f"{kind} nack, rediscover/retransmit failed",
            )
            return
        log.info(
            "SPACE_ROUTE_STALE route_id=%s: route to %s %s, rediscovered,"
            " retransmitted %s as route_id=%s (%s nack)",
            route_id[:8],
            target,
            state,
            pending.inner_event_type.value,
            new_route_id[:8],
            kind,
        )

    async def _report_lost_inner(
        self, listener: LostInnerListener, pending: _PendingRouted
    ) -> None:
        """Hand a nacked large inner's head to *listener*. Never raises."""
        try:
            await listener(pending.target_instance_id, dict(pending.inner_head or {}))
        except Exception:
            log.warning(
                "SPACE_ROUTE_STALE: the lost-inner listener for %s to %s failed",
                pending.inner_event_type.value,
                pending.target_instance_id,
                exc_info=True,
            )

    # ── Deferred retransmit (GAP 1: rediscovery raced the target's boot) ─

    async def _retransmit_pending(
        self,
        *,
        pending: _PendingRouted,
        inner_payload_json: bytes,
        discovery: tuple[list[str], str],
        route_service: RouteDiscoveryService,
        retry_of: str,
    ) -> str:
        """Re-ship ``pending``'s inner event over ``discovery`` as the
        single ``is_retry`` retransmit of route *retry_of*; returns the new
        route_id. Shared by the immediate and the deferred path so both
        seal the identical retained wire bytes under the identity pk the
        cache pins now."""
        new_path, new_eph = discovery
        target = pending.target_instance_id
        # A large one holds several copies while it is sealed and encrypted:
        # one at a time, so a burst of nacks never multiplies that.
        large = len(inner_payload_json) > _MAX_RETAINED_INNER_BYTES
        async with self._large_retransmit_lock if large else nullcontext():
            return await self.send_routed(
                path=new_path,
                target_eph_pk_b64=new_eph,
                inner_event_type=pending.inner_event_type,
                inner_payload=nbjson.loads(inner_payload_json),
                target_identity_pk=route_service.cached_target_identity_pk(target)
                or "",
                is_retry=True,
                raw_body_ok=pending.raw_body_ok,
                retry_of=retry_of,
            )

    @staticmethod
    def _deferred_retransmit_delay_s(
        target: str, route_service: RouteDiscoveryService
    ) -> float:
        """Seconds until the deferred attempt may plausibly find a route:
        whatever is left of ``route_service``'s negative cooldown for
        ``target`` (inside it ``discover_route`` answers ``None`` without
        probing) plus :data:`_DEFERRED_RETRANSMIT_DELAY_S`."""
        cooldown = max(route_service.cooldown_remaining(target), 0.0)
        return cooldown + _DEFERRED_RETRANSMIT_DELAY_S

    def _schedule_deferred_retransmit(
        self,
        *,
        route_id: str,
        pending: _PendingRouted,
        route_service: RouteDiscoveryService,
        state: str,
        reason: str,
    ) -> None:
        """Arm the ONE deferred retransmit for ``route_id`` (the original
        send's id). Idempotent per route_id: a second call while the first
        task is alive is a no-op. Only reached after the nack verified and
        the pending record was popped — never an acceptance path."""
        target = pending.target_instance_id
        if route_id in self._deferred_retransmits:
            log.debug(
                "SPACE_ROUTE_STALE route_id=%s: deferred retransmit already"
                " scheduled; not scheduling another",
                route_id[:8],
            )
            return
        if pending.inner_payload_json is None:
            # Callers filter inners that were not kept before reaching here; keep
            # the invariant local so the task never has to re-check.
            return
        delay_s = self._deferred_retransmit_delay_s(target, route_service)
        task = asyncio.create_task(
            self._run_deferred_retransmit(
                route_id=route_id,
                pending=pending,
                inner_payload_json=pending.inner_payload_json,
                route_service=route_service,
                state=state,
                delay_s=delay_s,
            )
        )
        self._deferred_retransmits[route_id] = task
        task.add_done_callback(functools.partial(self._discard_deferred, route_id))
        log.info(
            "SPACE_ROUTE_STALE route_id=%s: route to %s %s; %s; deferring one"
            " retransmit of %s by %.1fs",
            route_id[:8],
            target,
            state,
            reason,
            pending.inner_event_type.value,
            delay_s,
        )

    def _discard_deferred(self, route_id: str, _task: asyncio.Task[None]) -> None:
        """Done-callback: drop the finished task's strong ref + guard slot."""
        self._deferred_retransmits.pop(route_id, None)
        self._held_large_bytes.pop(route_id, None)

    async def _run_deferred_retransmit(
        self,
        *,
        route_id: str,
        pending: _PendingRouted,
        inner_payload_json: bytes,
        route_service: RouteDiscoveryService,
        state: str,
        delay_s: float,
    ) -> None:
        """Body of the deferred task: wait, rediscover (cache-first — a
        late ROUTE_FOUND cached meanwhile costs zero floods), retransmit
        once. A miss or a failure here is terminal; the retransmit itself
        is ``is_retry`` so a nack for it never comes back through here.
        Never raises out of the task — except ``CancelledError`` from
        :meth:`stop`, which the fail-soft ``except Exception`` below must
        keep letting through so the shutdown gather settles."""
        target = pending.target_instance_id
        try:
            await asyncio.sleep(delay_s)
            discovery = await route_service.discover_route(target)
            if discovery is None or len(discovery[0]) < 2:
                log.info(
                    "SPACE_ROUTE_STALE route_id=%s: still no route to %s on the"
                    " deferred attempt; giving up on %s",
                    route_id[:8],
                    target,
                    pending.inner_event_type.value,
                )
                return
            new_route_id = await self._retransmit_pending(
                pending=pending,
                inner_payload_json=inner_payload_json,
                discovery=discovery,
                route_service=route_service,
                retry_of=route_id,
            )
        except Exception:
            log.warning(
                "SPACE_ROUTE_STALE route_id=%s: deferred retransmit to %s failed;"
                " giving up on %s",
                route_id[:8],
                target,
                pending.inner_event_type.value,
                exc_info=True,
            )
            return
        log.info(
            "SPACE_ROUTE_STALE route_id=%s: route to %s %s, rediscovered,"
            " retransmitted %s as route_id=%s (deferred attempt)",
            route_id[:8],
            target,
            state,
            pending.inner_event_type.value,
            new_route_id[:8],
        )

    # ── Helpers ────────────────────────────────────────────────────────

    def _prune_expired(self, now: float) -> None:
        if self._seen_routes:
            self._seen_routes = cap_by_expiry(
                {k: v for k, v in self._seen_routes.items() if v > now},
                key=lambda kv: kv[1],
            )
        if self._seen_nacks:
            self._seen_nacks = cap_by_expiry(
                {k: v for k, v in self._seen_nacks.items() if v > now},
                key=lambda kv: kv[1],
            )
        self._prune_eph_state(now)

    def _prune_eph_state(self, now: float) -> None:
        # Same defense-in-depth cap as the discovery service: TTL
        # prune handles steady-state, ``cap_by_expiry`` is the
        # ceiling against an attacker pumping unique route_ids faster
        # than the TTL window.
        if self._origin_eph_state:
            self._origin_eph_state = cap_by_expiry(
                {k: v for k, v in self._origin_eph_state.items() if v[2] > now},
                key=lambda kv: kv[1][2],
            )
        if self._reply_eph_state:
            self._reply_eph_state = cap_by_expiry(
                {k: v for k, v in self._reply_eph_state.items() if v[4] > now},
                key=lambda kv: kv[1][4],
            )
        if self._pending_routed:
            self._pending_routed = cap_by_expiry(
                {k: v for k, v in self._pending_routed.items() if v.expires_at > now},
                key=lambda kv: kv[1].expires_at,
                cap=_MAX_PENDING_ROUTED,
            )
