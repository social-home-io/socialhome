"""Federation service — outbound delivery and inbound validation (§11–§13, §24.11).

This module owns two responsibilities:

A) **Outbound**: encrypt, sign, and POST federation events to paired peer
   instances using the per-pair directional session keys.

B) **Inbound**: run the §24.11 validation pipeline on received inbox
   bodies, then dispatch validated events to the in-process EventBus.

Pairing helpers (``initiate_pairing``, ``accept_pairing``,
``confirm_pairing``) drive the §11 QR-code handshake to establish the
shared session keys and ``RemoteInstance`` row.
"""

from __future__ import annotations

import asyncio
import base64
import copy
import functools
import hashlib
import hmac
import logging
import os
import time
import uuid
from collections import deque
from collections.abc import (
    AsyncIterator,
    Awaitable,
    Callable,
    Collection,
    Coroutine,
    Iterable,
)
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Protocol

import aiohttp
import nbjson as _nbjson

if TYPE_CHECKING:
    from .host_hop import HostHop
    from .pending_seat_buffer import PendingSeatBuffer
    from .route_discovery import RouteDiscoveryService
    from .routed_envelope import SpaceRoutedHandler
    from .transport import FederationTransport

from ..crypto import (
    REPLAY_CACHE_WINDOW,
    ReplayCache,
    b64url_encode,
    derive_instance_id,
)
from ..db import AsyncDatabase
from ..domain.events import (
    ConnectionReachable,
    ConnectionUnreachable,
    LocalHomeLocationUpdated,
    PairingAborted,
    PairingConfirmed,
    PairingIntroRelayReceived,
    PeerHomeChanged,
    PeerProtoVersionRaised,
    PeerUnpaired,
    SpaceConfigChanged,
    SpaceRemoteSeatLive,
    SpaceSyncComplete,
    SpaceSyncDeferred,
)
from ..domain.federation import (
    DELIVERY_ERROR_DROPPED,
    DELIVERY_ERROR_HOST_HOP,
    DELIVERY_ERROR_MESH_DEFER_FULL,
    DELIVERY_ERROR_MESH_DEFERRED,
    DELIVERY_ERROR_NO_DIRECT_LINK,
    DELIVERY_ERROR_NO_ROUTE,
    DELIVERY_ERROR_QUEUED,
    DELIVERY_ERROR_RELAY_CHUNK_RESIZE,
    DELIVERY_ERROR_RELAY_THROTTLED,
    DELIVERY_ERROR_RELAY_TOO_LARGE,
    DELIVERY_ERROR_RELAYED_ROW_DROPPED,
    DELIVERY_ERROR_ROUTE_COOLDOWN,
    DELIVERY_ERROR_ROUTED_SEND_FAILED,
    DELIVERY_ERROR_SUPERSEDED,
    MULTI_EVENT_TYPES,
    PAIRING_REACH_URL,
    PENDING_KIND_APPROVAL,
    BroadcastResult,
    DeliveryResult,
    FederationEvent,
    FederationEventType,
    InstanceSource,
    PairingStatus,
    RemoteInstance,
    is_paired,
    pending_kind,
)
from ..domain.federation_capabilities import OURS as OUR_PROTO_VERSION
from ..domain.federation_capabilities import FederationCapability
from ..domain.federation_retention import (
    BEST_EFFORT,
    moment_delete_key,
    supersede_key,
)
from ..domain.file_hashes import FILES_FIELD, FILES_SUITE_FIELD
from ..domain.home_location import coarse_home_for_peer_or_none
from ..domain.media_chunking import (
    HTTPS_CHUNK_BYTES,
    RELAY_JSON_CHUNK_BYTES,
    fits_channel,
    media_chunk_bytes,
    relay_json_chunk_bytes,
    routed_media_chunk_bytes,
)
from ..domain.media_validator import validate_inbound_media_meta
from ..domain.outbox import (
    DeliveryOutcome,
    OutboxEntry,
    OutboxPayload,
    RelayedRowDropped,
    RetryAfter,
)
from ..domain.relay_media_frame import relay_event_payload_limit
from ..domain.space import WRITER_ROLES, parse_have_seq
from ..domain.space_item import ITEM_SPECS, LEGACY_TWIN_FIELD, SealedItem
from ..infrastructure.event_bus import EventBus
from ..infrastructure.key_manager import KeyManager
from ..peer_http import post_to_peer
from ..rate_limiter import RateLimiter
from ..repositories.federation_repo import AbstractFederationRepo
from ..repositories.outbox_repo import AbstractOutboxRepo
from ..sync_page import parse_bucket_request, parse_fetch_request, parse_page_ref
from ..task_drain import wait_tasks_done
from ..webrtc_ice import warn_if_no_turn, warn_if_turn_unusable
from .app_framing import (
    APP_AEAD_SUITE_AESGCM_256,
    SUPPORTED_APP_AEAD_SUITES,
    UnsupportedAppAeadSuite,
)
from .encoder import FederationEncoder
from .event_dispatch_registry import EventDispatchRegistry
from .gfs_relay_transport import (
    RELAY_STATUS_THROTTLED,
    RELAY_STATUS_TOO_LARGE,
    MailboxTarget,
    multi_caps_key,
    normalize_gfs_base,
    relay_envelope_fits,
)
from .host_equivalence import acting_hosts, serves_as_host
from .host_hop import hop_may_carry
from .inbound_retry import InboundRetry
from .inbound_turn import yield_inbound_turn
from .inbound_validator import (
    RESERVED_REPLAY_PREFIXES,
    ROUTED_REPLAY_PREFIX,
    TRANSPORT_GFS_RELAY,
    InboundContext,
    InboundPipeline,
    InboundStep,
    _InboxInstance,
    make_ban_check,
    make_check_deprovisioned_author,
    make_check_event_types,
    make_check_instance_rate,
    make_check_mailbox_sender,
    make_check_multi_recipient,
    make_check_peer_class,
    make_check_relay_opt_in,
    make_check_replay,
    make_check_space_archived,
    make_check_space_writer,
    make_check_staged_half,
    make_check_timestamp,
    make_check_unpairing,
    make_claim_item_twin,
    make_confirm_relay_approval,
    make_decrypt_and_parse,
    make_idempotency_check,
    make_lookup_instance,
    make_lookup_instance_by_id,
    make_parse_json,
    make_persist_replay,
    make_verify_signature,
    run_post_decrypt_gates,
)
from .invite_bootstrap import RELAY_THROTTLE_COOLDOWN_S
from .media_envelope import (
    FRAME_BINDING_FIELDS,
    MEDIA_HTTPS_EVENT_TYPES,
    RELAY_EVENT_FRAME_MIN_PAYLOAD_BYTES,
    RELAY_FRAME_EVENT_TYPES,
    build_media_envelope,
)
from .media_framing import (
    MEDIA_FRAME_SUITE_V1,
    SUPPORTED_MEDIA_AEAD_SUITES,
    SUPPORTED_MEDIA_FRAME_SUITES,
    MediaFramingError,
    UnsupportedMediaAeadSuite,
    UnsupportedMediaFrameSuite,
    decode_body,
)
from .media_https_backoff import MediaHttpsBackoff, MediaPostResult
from .mesh_member_claim import (
    MESH_CLAIM_IDENTITY_PK_FIELD,
    MESH_CLAIM_VERSION_FIELD,
    parse_mesh_member_claim,
)
from .multi_recipient import (
    build_multi_envelope,
    new_mr_key,
    seal_multi,
    wrap_mr_key,
)
from .pairing_coordinator import PairingCoordinator
from .pairing_gfs_reach import PairingGfsReach
from .peer_pairing_client import PeerPairingClient
from .pending_pairing import PendingPairings
from .pq_signer import PqSigner
from .relay_event_body import (
    EVENT_BODY_SUITE_FIELD,
    pack_event_body,
    unpack_event_body,
)
from .relay_pacer import RelayPacer
from .reply_keys import (
    REPLY_KEY_FIELD,
    AnswerKey,
    ReplyKeys,
    UnsupportedReplyKeySuite,
    transient_row,
)
from .routed_envelope import is_one_hop, one_hop_frame
from .web_address import (
    WEB_ADDRESS_FIELD,
    WEB_RECEIPT_FIELD,
    WebAddresses,
    canonical_web_address,
    check_web_address,
    check_web_receipt,
    web_receipt,
)


def _dumps(obj: dict) -> str:
    """Compact UTF-8 JSON — the wire format for every federation envelope."""
    return _nbjson.dumps(obj).decode("utf-8")


def _group_key(obj: dict) -> bytes:
    """A payload's content, key order aside — what one multi frame's
    recipients must share (v_90). Grouping only; the bytes sent stay
    :func:`_dumps`."""
    return _nbjson.dumps(obj, option=_nbjson.OPT_SORT_KEYS)


def _multi_group_key(
    target: MailboxTarget, content: bytes | str
) -> tuple[str, bytes | str]:
    """The one grouping key of a multi frame (v_91): the recipient's GFS
    (normalized) and the content every recipient shares — the payload's
    :func:`_group_key` bytes in a broadcast, its stored payload id in the
    outbox."""
    return normalize_gfs_base(target.gfs_url), content


def _loads(s: str | bytes) -> dict:
    return _nbjson.loads(s)


def _digest_matches(expected: object, actual: str) -> bool:
    """Constant-time check of a peer-supplied b64url digest against ours.

    Anything but a non-empty string is a mismatch, and the comparison is on
    UTF-8 bytes: ``hmac.compare_digest`` raises ``TypeError`` on a
    non-ASCII ``str``, which would surface as a 500 instead of a refusal.
    """
    return (
        isinstance(expected, str)
        and bool(expected)
        and hmac.compare_digest(expected.encode("utf-8"), actual.encode("ascii"))
    )


def _answer_disproves(answer: MediaPostResult, session_key: bytes, msg_id: str) -> bool:
    """Whether a PROVEN web address's media *answer* no longer proves it is
    the household's inbox: a 2xx without a valid ``web_receipt`` (I3), or a
    4xx other than 429 (round-4 M2 — what an endpoint that is no inbox
    answers). Media goes only to an address its probe proved (round 6), so
    429, a 5xx or nothing is a busy or down inbox: backed off."""
    status = answer.status_code
    if answer.ok:
        return not check_web_receipt(session_key, msg_id, answer.receipt)
    return status is not None and 400 <= status < 500 and status != 429


log = logging.getLogger(__name__)

#: How often :meth:`FederationService.open_direct_link` looks whether the
#: link came up.
DIRECT_LINK_POLL_S: float = 0.2
#: A direct exchange's relay chunk the GFS throttled (429) is tried again
#: this often, within the chunk's wait (I4). The GFS counts its media
#: budget over a sliding minute, so room comes back in seconds.
RELAY_THROTTLE_RETRY_S: float = 3.0
#: v_97 — direct links with seats kept at once (either side opened them).
MAX_SEAT_LINKS: int = 8
#: An HTTPS-inbox request whose validation + handlers take longer than this
#: is logged at WARNING with its event type and the time each half took
#: (F5). Half the sender's 10 s POST timeout: past it the sender is close to
#: giving up and retrying an envelope we are still working on.
INBOX_SLOW_WARN_S: float = 5.0

#: A writer seat's role values (a household holding none only follows).
_WRITER_ROLE_VALUES: frozenset[str] = frozenset(r.value for r in WRITER_ROLES)

#: ``begin_mesh_catchup_sync`` failures that are a window, not a fault: no
#: route yet, and the route-discovery negative cooldown after one. The
#: scheduler retries both (they never count against its attempt cap).
_MESH_CATCHUP_TRANSIENT: frozenset[str] = frozenset(
    {DELIVERY_ERROR_NO_ROUTE, DELIVERY_ERROR_ROUTE_COOLDOWN}
)

#: How long after a pairing is torn down a send to that household still
#: counts as one that was in flight (a queued sync BEGIN, a handler already
#: past its lookup) rather than a send to a household we never knew.
UNPAIR_SEND_RACE_S: float = 300.0

#: ``SPACE_SYNC_DIRECT_FAILED`` reasons a provider refuses a BEGIN with before
#: any session exists (S-6 / S-8): no free slot now, or the hourly budget is
#: spent. The BEGIN was never served — ``SpaceSyncDeferred`` with the reason;
#: the scheduler asks again after a capacity refusal and takes any of them
#: as the host's answer (v_92 trigger 10).
_BEGIN_REFUSALS = frozenset({"too_many_sessions", "node_capacity", "rate_limited"})

#: ``SPACE_SYNC_DIRECT_FAILED`` reason a requester answers an OFFER for a sync
#: it holds no request for (asked before a restart, or given up) — it ends
#: the provider's session, which would otherwise hold one of the requester's
#: session slots until the provider's 30-min reaper.
SYNC_NOT_REQUESTED = "not_requested"

#: Maximum allowed clock skew for inbound envelopes (§24.11 §5).
_TIMESTAMP_SKEW_SECONDS = 300

#: Pairing QR token lifetime.
_PAIRING_TTL_SECONDS = 300

#: Length of the SAS verification code (digits).
_SAS_DIGITS = 6

#: Margin after a mesh member's negative route cooldown lifts before a
#: deferred re-send of a space broadcast to it. A ``route_cooldown`` attempt
#: never reached the wire (no probe at all), and a ``no_route`` probe armed
#: that same cooldown, so a re-send waits it out plus this margin, then
#: probes afresh. Same value and reasoning as the routed handler's
#: ``_DEFERRED_RETRANSMIT_DELAY_S``.
MESH_DEFERRED_SEND_MARGIN_S: float = 5.0

#: The mesh misses a broadcast defers and retries instead of losing. All
#: three are "the mesh cannot reach this member right now", which a later
#: probe can change: the anti-flood window, a flood that found nothing, a
#: found route whose relay then failed twice. Anything else (``not_confirmed``
#: — no mesh wired) is not fixed by waiting and stays a terminal miss.
DEFERRABLE_MESH_ERRORS: frozenset[str] = frozenset(
    {
        DELIVERY_ERROR_ROUTE_COOLDOWN,
        DELIVERY_ERROR_NO_ROUTE,
        DELIVERY_ERROR_ROUTED_SEND_FAILED,
    }
)

#: Retry budget and backoff for a mesh target's deferred queue: entry *n* is
#: the minimum wait before re-send *n + 1* of the queue's head, and the
#: length is how many re-sends it gets before the queue gives up. A re-send
#: also never fires inside the target's negative route cooldown (it would
#: not probe), so the real wait is ``max(floor, cooldown) + margin`` —
#: roughly 35 s, 65 s, 125 s, 245 s after a ``no_route`` (about 8 minutes in
#: all). A route learned for the target (:meth:`FederationService.
#: on_route_learned`) cuts the current wait short. Progress resets the
#: count, so the budget is per outage, not per queue.
MESH_DEFERRED_RETRY_BACKOFF_S: tuple[float, ...] = (0.0, 60.0, 120.0, 240.0)

#: Ceiling on mesh targets with a deferred-send queue at once. There is one
#: task per target (a FIFO drained in order), so this also bounds tasks.
MAX_DEFERRED_MESH_TARGETS: int = 256

#: At most this many households without a row of ours are tried over the
#: mesh (each a possible ``SPACE_FIND_ROUTE`` flood, up to ~4 s) in ONE
#: space broadcast; the rest go to their deferred queue (P10, H1). A
#: household with no row AND no mesh claim in a space another household
#: hosts is not tried at all (:data:`DELIVERY_ERROR_HOST_HOP`).
MAX_MESH_DISCOVERIES_PER_BROADCAST: int = 32

#: Ceiling on queued broadcasts per target. Each lives at most the retry
#: budget (:data:`MESH_DEFERRED_RETRY_BACKOFF_S`, ~8 minutes) plus the sends
#: ahead of it. Past either cap the miss is reported as terminal (logged
#: once per target), so a busy space plus a dead route cannot grow memory
#: without bound.
MAX_DEFERRED_MESH_SENDS_PER_TARGET: int = 64

#: Byte budget across every deferred mesh queue (serialized payload size).
#: The item caps above bound COUNT; this bounds MEMORY, so a busy space of
#: large payloads (covers, media metadata) plus dead routes cannot pin tens
#: of megabytes. Past it a broadcast is a terminal miss, logged once per
#: target at WARNING.
MAX_DEFERRED_MESH_BYTES: int = 16 * 1024 * 1024

#: A single payload larger than this is never deferred (WARNING): bulky
#: content has its own recovery (§25.6 sync, media re-fetch) and one such
#: item should not eat the shared budget.
MAX_DEFERRED_MESH_PAYLOAD_BYTES: int = 256 * 1024

#: The moderation queue's per-row outbox check (``still_wanted``), resolved
#: per pass — ``None`` until the moderation service is wired.
StillWantedOf = Callable[[], Callable[[OutboxEntry], Awaitable[bool]] | None]

#: How long a throttled v_91 multi upload waits when the GFS's ``429`` named
#: no ``Retry-After``: the GFS's per-address, per-node upload and recipient
#: budgets are a minute wide, and it answers ``Retry-After: 60`` itself.
#: Coming back sooner only earns another 429. (A named one is capped by the
#: outbox at :data:`~socialhome.infrastructure.outbox_processor.MAX_RETRY_AFTER_S`.)
MULTI_THROTTLE_RETRY_S: float = 60.0

#: After this many TRANSIENT failures of a v_91 multi upload (counted by its
#: rows' ``attempts``), its payload is ungrouped and the rows go per row —
#: with the host-hop fallback a multi upload lacks — so a NEVER_DROP multi
#: row can never hold its seats' later content (the outbox ordering gate)
#: on the ceiling backoff.
MULTI_MAX_TRANSIENT: int = 3

#: Broadcast events whose own effect takes the recipient out of
#: ``space_instances`` right after the broadcast: ``dissolve_space`` purges
#: every row once its ``SPACE_DISSOLVED`` fan-out returns, and a leave whose
#: ``SPACE_MEMBER_LEFT`` gossip retires the household's last seat drops it
#: too. A deferred re-send of one of these is delivered to the target as it
#: was at broadcast time instead of re-reading membership — the re-read
#: would find the target gone and silently lose the very event that tells
#: it so. Only these two: the other removals do not ride
#: ``broadcast_to_space_members`` to the household they remove
#: (``SPACE_REMOTE_MEMBER_REMOVED`` is a direct send BEFORE the seat and the
#: row go; bans are not broadcast this way at all). They carry
#: lifecycle / roster state, never space content, and a household that was
#: instance-BANNED meanwhile is still skipped (see :meth:`_deferred_send_one`).
#: Every other event re-reads membership.
DEFERRED_SEND_SNAPSHOT_EVENTS: frozenset[FederationEventType] = frozenset(
    {
        FederationEventType.SPACE_DISSOLVED,
        FederationEventType.SPACE_MEMBER_LEFT,
    }
)


def _deferred_payload_size(payload: dict) -> int:
    """Serialized size of a broadcast payload, for the deferral byte budget."""
    return len(_nbjson.dumps(payload, default=str))


#: Events that are file traffic themselves: they never mark their space
#: for the missing-file check (:meth:`FederationService.attach_space_applied`).
_FILE_TRAFFIC: frozenset[FederationEventType] = frozenset(
    {
        FederationEventType.SPACE_MEDIA_BLOB,
        FederationEventType.SPACE_MEDIA_WANTED,
    }
)


def _known_event_type(value: object) -> str:
    """*value* when it names a :class:`FederationEventType`, else ``"?"`` —
    a string off an envelope that may never have verified goes into a log
    line only when it is one of ours."""
    if isinstance(value, FederationEventType):
        return value.value
    if isinstance(value, str) and value in FederationEventType._value2member_map_:
        return value
    return "?"


def _warn_if_slow_inbox(
    ctx: InboundContext, started: float, validated: float | None
) -> None:
    """F5: one WARNING for an HTTPS-inbox request slower than
    :data:`INBOX_SLOW_WARN_S` — its event type (a routed envelope's inner
    type too, the routing field a relay reads anyway), its sender and how
    long validation and the handlers took. Never content, never the inbox
    id."""
    took = time.monotonic() - started
    if took < INBOX_SLOW_WARN_S:
        return
    event = ctx.event
    event_type = _known_event_type(
        event.event_type if event is not None else ctx.envelope.get("event_type")
    )
    if (
        event is not None
        and event.event_type is FederationEventType.SPACE_ROUTED
        and isinstance(event.payload, dict)
    ):
        event_type += "/" + _known_event_type(event.payload.get("inner_event_type"))
    sender = getattr(ctx.instance, "from_instance", None) or "?"
    if validated is None:
        split = "refused or failed in validation"
    else:
        split = (
            f"validation {validated - started:.1f} s, "
            f"handlers {time.monotonic() - validated:.1f} s"
        )
    log.warning(
        "federation inbox: slow inbox request %s from %s took %.1f s (%s)",
        event_type,
        sender,
        took,
        split,
    )


class _HostSeen(Protocol):
    def heard_from(self, space_id: str, instance_id: str) -> None: ...


@dataclass(slots=True, frozen=True)
class _DeferredMeshSend:
    """One broadcast waiting in a mesh target's deferred FIFO. Process-local
    queue item, never persisted or sent."""

    space_id: str
    event_type: FederationEventType
    #: A private deep copy taken when queued — the caller's dict may change.
    payload: dict
    #: Deliver without re-reading membership (:data:`DEFERRED_SEND_SNAPSHOT_EVENTS`).
    snapshot: bool
    #: Serialized payload size, charged to :data:`MAX_DEFERRED_MESH_BYTES`.
    size: int


class _SeatTurn:
    """One ``space_session`` seat's turn for live multi-type sends: the lock
    and how many sends hold or wait on it (the entry goes when none do)."""

    __slots__ = ("lock", "users")

    def __init__(self) -> None:
        self.lock = asyncio.Lock()
        self.users = 0


def _outbox_payload_ad(
    payload_id: str, event_type: FederationEventType, space_id: str | None
) -> bytes:
    """KEK associated data of a stored outbox payload (migration 0145): its
    id, event type and space, so its ciphertext unwraps only as the row it
    was stored as."""
    return (
        f"sh-outbox-payload:v1\n{payload_id}\n{event_type.value}\n{space_id or ''}"
    ).encode()


#: Seals a person's change as one item:
#: ``(space_id, event_type, payload, *, whole_space) -> SealedItem | None``.
ItemSealer = Callable[..., Awaitable["SealedItem | None"]]


def sends_as_item(event_type: FederationEventType, *, per_peer: object = None) -> bool:
    """v_97 — whether a space broadcast goes as ONE space item: a change of
    :data:`~socialhome.domain.space_item.ITEM_SPECS` — space content only;
    control (bans, roles, dissolve, config, roster, keys) is never there and
    stays on the per-household guaranteed path — that is the same for every
    recipient. A per-peer payload is targeted (one
    household's own cert, …) and stays the event it is."""
    return per_peer is None and event_type.value in ITEM_SPECS


class FederationService:
    """Core federation handler — outbound delivery and inbound dispatch.

    All constructor parameters are injected; the service has no I/O of its
    own beyond the HTTP client it uses to POST to peer inbox URLs.

    Parameters
    ----------
    db:
        The application database (used for replay cache persistence).
    federation_repo:
        Abstracts ``remote_instances``, replay cache, and pairing rows.
    outbox_repo:
        Abstracts ``federation_outbox`` for reliable at-least-once delivery.
    key_manager:
        KEK-based encrypt/decrypt for session keys at rest.
    bus:
        In-process domain event bus.
    own_instance_id:
        This instance's stable identifier (derived from ``own_identity_pk``).
    own_identity_seed:
        32-byte Ed25519 private key seed for signing outbound envelopes.
    own_identity_pk:
        32-byte Ed25519 public key corresponding to ``own_identity_seed``.
    http_client:
        Optional aiohttp ``ClientSession``-compatible object. When ``None``
        the service creates a session on first use. Injectable for testing.
    """

    __slots__ = (
        "_app_fed",
        "_archived_write_listeners",
        "_bus",
        "_call_signaling",
        "_db",
        "_deferred_mesh_bytes",
        "_deferred_mesh_cap_logged",
        "_deferred_mesh_queues",
        "_deferred_mesh_tasks",
        "_deferred_mesh_wake",
        "_direct_link_gate",
        "_dm_routing_service",
        "_encoder",
        "_event_registry",
        "_federation_repo",
        "_host_contact",
        "_host_hop",
        "_http_client",
        "_ice_servers",
        "_idempotency_cache",
        "_inbound_limiter",
        "_inbound_pipeline",
        "_inbound_retry",
        "_item_sealer",
        "_key_manager",
        "_last_mesh_begin_at",
        "_mailbox_sender_check",
        "_media_https_backoff",
        "_media_https_inbound_pipeline",
        "_media_relay_inbound_pipeline",
        "_mesh_cap_offsets",
        "_mesh_claim_answer",
        "_mesh_claim_answer_tasks",
        "_moment_looks",
        "_online_status_service",
        "_outbox_payload_key",
        "_outbox_repo",
        "_outbox_space_changed",
        "_outbox_still_wanted",
        "_outbox_wake",
        "_own_identity_pk",
        "_own_identity_seed",
        "_own_instance_id",
        "_own_pq_pk",
        "_own_pq_seed",
        "_pairing",
        "_pending_pairings",
        "_pending_seat_buffer",
        "_presence_service",
        "_relay_accepted_at",
        "_relay_pacer",
        "_replay_cache",
        "_reply_keys",
        "_route_service",
        "_routed_handler",
        "_rtc_inbound_pipeline",
        "_seat_links",
        "_seat_send_locks",
        "_sig_suite",
        "_space_applied",
        "_space_remote_member_repo",
        "_space_repo",
        "_space_sync_receiver",
        "_space_sync_service",
        "_state_send_seq",
        "_state_sends",
        "_stopping",
        "_sync_begin_admitted",
        "_sync_manager",
        "_sync_stream_tasks",
        "_transport",
        "_typing_service",
        "_unpaired_at",
        "_user_repo",
        "_web_addresses",
        "_web_base",
    )

    def __init__(
        self,
        db: AsyncDatabase,
        federation_repo: AbstractFederationRepo,
        outbox_repo: AbstractOutboxRepo,
        key_manager: KeyManager,
        bus: EventBus,
        own_instance_id: str,
        own_identity_seed: bytes,
        own_identity_pk: bytes,
        http_client=None,
        sync_manager=None,
        call_signaling=None,
        ice_servers: list[dict] | None = None,
        own_pq_seed: bytes | None = None,
        own_pq_pk: bytes | None = None,
        sig_suite: str = "ed25519",
    ) -> None:
        self._db = db
        self._federation_repo = federation_repo
        self._outbox_repo = outbox_repo
        #: Migration 0145 — keys the HMAC that names a stored outbox payload,
        #: so the failed recipients of one send share one row while the id
        #: says nothing about the content. Never persisted: after a restart
        #: the same content simply gets a new row.
        self._outbox_payload_key = os.urandom(32)
        self._key_manager = key_manager
        self._bus = bus
        self._own_instance_id = own_instance_id
        self._own_identity_seed = own_identity_seed
        self._own_identity_pk = own_identity_pk
        self._own_pq_seed = own_pq_seed
        self._own_pq_pk = own_pq_pk
        self._sig_suite = sig_suite
        self._http_client = http_client
        self._replay_cache = ReplayCache(window=REPLAY_CACHE_WINDOW)
        self._sync_manager = sync_manager
        self._call_signaling = call_signaling
        self._ice_servers = ice_servers or []
        self._idempotency_cache = None
        #: v_92 — told of every dispatched space event's sender
        #: (:meth:`attach_host_contact`).
        self._host_contact: _HostSeen | None = None
        self._typing_service = None
        self._dm_routing_service = None
        self._transport = None
        self._presence_service = None
        self._online_status_service = None
        self._space_sync_service = None
        self._space_sync_receiver = None
        # Set via :meth:`attach_user_repo` after construction. Enables
        # the receiver-side deprovisioned-author filter (§24.11 step 11).
        # When unset, the filter step is omitted from the pipeline — a
        # legacy boot path / unit-test fixture without a user repo still
        # functions, just without the visibility backstop.
        self._user_repo = None
        # Set via :meth:`attach_space_write_gate`. Enables the §24.11
        # space-writer step, which refuses a write from a household we
        # seated as a read-only Follower.
        self._space_repo = None
        self._space_remote_member_repo = None
        #: v_97 — may a household met through a GFS hold a link with us.
        self._direct_link_gate: Callable[[str], Awaitable[bool]] | None = None
        #: v_97 — direct links with seats, either side opened: household
        #: → monotonic time last used (Fable A3/A4).
        self._seat_links: dict[str, float] = {}
        #: Web addresses seats announced for themselves in a request
        #: (owner 2026-11-28, decision C) — in memory, guarded.
        self._web_addresses = WebAddresses()
        #: v_98 — per-request reply keys of direct answers to / from a
        #: member household we hold no row for (:mod:`.reply_keys`).
        self._reply_keys = ReplyKeys(key_manager)
        #: I4 — the relay leg of direct exchanges, paced to the GFS budget.
        self._relay_pacer = RelayPacer()
        #: This household's own federation inbox base (the platform's
        #: ``get_federation_base``) — what a request to a seat announces.
        self._web_base: Callable[[], Awaitable[str | None]] | None = None
        self._pending_seat_buffer: PendingSeatBuffer | None = None
        #: Hear writes the archived-space gate refused (v_48 pages answer a
        #: member's proposal ``refused/archived``).
        self._archived_write_listeners: list = []
        # §D2 PR2 mesh-routing primitives — set via :meth:`attach_mesh`.
        # When wired, :meth:`send_with_mesh_fallback` discovers a path
        # through the federation graph and ships SPACE_ROUTED when a
        # peer isn't directly CONFIRMED. Without them, the helper just
        # surfaces a failed DeliveryResult for non-CONFIRMED peers.
        self._route_service: RouteDiscoveryService | None = None
        #: requester instance_id → monotonic time of its last mesh
        #: SPACE_SYNC_BEGIN. Bounds how far back a cached route has to
        #: reach before we treat it as pre-restart junk (#648).
        self._last_mesh_begin_at: dict[str, float] = {}
        #: peer instance_id → UTC time (``"YYYY-MM-DD HH:MM:SS"``, the
        #: ``last_reachable_at`` column shape) the connection-server relay
        #: last ACCEPTED an envelope for it. In memory only: local operator
        #: diagnostics, never persisted, never sent anywhere. Bounded by
        #: the number of paired peers.
        self._relay_accepted_at: dict[str, str] = {}
        #: v_96 decision C — peer instance_id → how far its people look for
        #: moments (``moment_look_hops``, 1–5), as it last advertised in
        #: ``INSTANCE_CAPABILITIES_UPDATED``. In memory only: re-learned
        #: after our restart through the startup capabilities resync
        #: (:func:`~socialhome.services.capability_resync
        #: .request_capability_resync`); forgotten on unpair
        #: (:meth:`note_unpaired`). Bounded by the number of paired peers.
        #: Each value is ``(look now, farthest look said since our start)``
        #: — a delete follows the farthest (adversarial review F1).
        self._moment_looks: dict[str, tuple[int, int]] = {}
        #: (peer instance_id, supersede key) → ticket of the newest
        #: :meth:`send_event` of that latest-only state still in flight.
        #: Only the newest send's outcome touches the outbox (an older one
        #: finishing late must neither drop the newer queued row nor queue
        #: itself over a newer delivered one). An entry is removed when its
        #: send finishes; bounded by peers × keys in flight.
        self._state_sends: dict[tuple[str, str], int] = {}
        self._state_send_seq = 0
        #: peer instance_id → monotonic time we last saw it unpaired (either
        #: side tore the pairing down). Sends already in flight then race
        #: the row's removal; see :meth:`send_event`. Pruned past
        #: :data:`UNPAIR_SEND_RACE_S`, so bounded by recent unpairs.
        self._unpaired_at: dict[str, float] = {}
        self._routed_handler: SpaceRoutedHandler | None = None
        #: v_89 — the host as the one hop toward a directory seat we cannot
        #: reach directly; and the member directory's check of a sender on
        #: our GFS mailbox (``make_check_mailbox_sender``). Unwired → no host
        #: hop, and every mailbox frame with a space is refused.
        self._host_hop: HostHop | None = None
        self._mailbox_sender_check: Callable[[str, str], Awaitable[bool]] | None = None
        #: v_91 — ``OutboxProcessor.wake``: a queued multi payload goes up
        #: on a pass now, not at the next poll (:meth:`attach_outbox_wake`).
        self._outbox_wake: Callable[[], None] | None = None
        #: v_91 — one turn per ``space_session`` seat with a live multi-type
        #: send under way (:meth:`_seat_turn`); empty when none is.
        self._seat_send_locks: dict[str, _SeatTurn] = {}
        self._outbox_still_wanted: StillWantedOf | None = None
        #: Told the space of every payload queued for it — the sync
        #: status's "N waiting to send" (:meth:`attach_outbox_wake`).
        self._outbox_space_changed: Callable[[str], None] | None = None
        # Social Home Apps federation bridge — set via :meth:`attach_apps`.
        # When unset, inbound APP_SESSION / APP_MESSAGE events are silently
        # dropped (no app bridge wired on this instance).
        self._app_fed = None
        #: Per mesh target: the FIFO of broadcasts the mesh could not deliver
        #: yet — route cooldown or no route (see :meth:`_defer_mesh_send`).
        #: A target present here is "pending": every later broadcast to it
        #: queues behind, so delivery
        #: order is kept. One drain task per target (strong ref here — an
        #: unreferenced task can be GC'd mid-flight); it removes both entries
        #: when its queue is empty. :meth:`stop` cancels the rest.
        self._deferred_mesh_queues: dict[str, deque[_DeferredMeshSend]] = {}
        #: Where the next broadcast's mesh-discovery window starts among its
        #: row-less targets (P10, H1) — moves on so none is always capped.
        self._mesh_cap_offsets: dict[str, int] = {}
        #: See :meth:`attach_mesh_claim_answer`.
        self._mesh_claim_answer: Callable[[str], Awaitable[bool]] | None = None
        #: Answers on their way (:meth:`_spawn_mesh_claim_answer`).
        self._mesh_claim_answer_tasks: set[asyncio.Task[None]] = set()
        #: See :meth:`attach_space_applied`.
        self._space_applied: Callable[[str], None] | None = None
        #: v_97 — seals a person's space change as one space item.
        self._item_sealer: ItemSealer | None = None
        #: See :meth:`attach_sync_begin_admitted`.
        self._sync_begin_admitted: (
            Callable[[FederationEvent], Awaitable[None]] | None
        ) = None
        self._deferred_mesh_tasks: dict[str, asyncio.Task[None]] = {}
        #: Per pending target: set to cut its drain task's wait short when a
        #: route to it is learned (:meth:`on_route_learned`).
        self._deferred_mesh_wake: dict[str, asyncio.Event] = {}
        #: Bytes held by every deferred queue (:data:`MAX_DEFERRED_MESH_BYTES`).
        self._deferred_mesh_bytes = 0
        #: Targets whose cap overflow was already logged (reset on drain).
        self._deferred_mesh_cap_logged: set[str] = set()
        #: Set by :meth:`stop`; no new deferred work is armed after it.
        self._stopping = False
        #: The §25.6 streams this household serves (an initial / periodic
        #: stream, a REQUEST_MORE slice): owned here, so :meth:`stop` ends
        #: them before app cleanup closes the database they read (F8).
        self._sync_stream_tasks: set[asyncio.Task[None]] = set()
        # Envelope crypto delegate (encrypt/decrypt/sign/verify). Keeps the
        # AES-256-GCM + Ed25519 surface unit-testable in isolation. When
        # the hybrid suite is configured the PQ signer is attached so
        # outbound envelopes carry both signatures.
        pq_signer = PqSigner(own_pq_seed) if own_pq_seed else None
        self._encoder = FederationEncoder(
            own_identity_seed,
            pq_signer=pq_signer,
            sig_suite=sig_suite,
        )
        # §11 QR-code pairing handshake delegate. The peer-pairing
        # client (plaintext Ed25519-signed bootstrap transport) is
        # attached right after construction — circular-free.
        #: Where a pairing handshake keeps its pending half: the row, or
        #: beside a space seat. ONE instance for the QR handshake, the
        #: trust relay, the cancel path and the inbound pipeline.
        self._pending_pairings = PendingPairings(federation_repo)
        self._pairing = PairingCoordinator(
            federation_repo,
            key_manager,
            own_identity_pk,
            own_pq_pk=own_pq_pk,
            own_sig_suite=sig_suite,
            bus=bus,
            pending_pairings=self._pending_pairings,
        )
        self._pairing.attach_peer_pairing_client(
            PeerPairingClient(
                own_identity_seed=own_identity_seed,
                client_factory=self._get_http_client,
            ),
        )
        # §24.11 inbound validation pipeline (middleware chain).
        self._inbound_pipeline = None  # lazy-built on first use
        # Step 4a's per-household budgets (``make_check_instance_rate``):
        # one in-memory window per verified sender, shared by every pipeline.
        self._inbound_limiter = RateLimiter()
        self._media_https_inbound_pipeline = None  # lazy-built on first frame
        # Per-peer memory of the binary HTTPS media leg: a peer whose inbox
        # keeps refusing binary bodies gets JSON only for a while.
        self._media_https_backoff = MediaHttpsBackoff()
        self._rtc_inbound_pipeline = None  # lazy-built on first RTC frame
        self._media_relay_inbound_pipeline = None  # lazy, v_87 relay frames
        # Event dispatch registry for federation event handlers.
        # Handlers register themselves via attach_* methods.
        # A handler that failed on a locked database is run once more, in
        # place: the replay id is stored before dispatch, so the sender
        # cannot re-deliver.
        self._inbound_retry = InboundRetry(gate=self._retry_allowed)
        self._event_registry = EventDispatchRegistry(retry=self._inbound_retry)
        self._register_default_handlers()
        # Subscribe to domain events that trigger outbound federation.
        self._bus.subscribe(
            LocalHomeLocationUpdated,
            self._on_local_home_location_updated,
        )
        # A member coming back online drains its deferred mesh queue now.
        self._bus.subscribe(ConnectionReachable, self._on_connection_reachable)
        # A sync stream we requested landed: free both sides' session.
        self._bus.subscribe(SpaceSyncComplete, self._on_space_sync_landed)
        # A pairing torn down: sends already queued for it are expected to
        # find no row (``send_event`` logs them at INFO, not WARNING).
        self._bus.subscribe(PeerUnpaired, self._on_peer_unpaired)

    async def _on_peer_unpaired(self, event: PeerUnpaired) -> None:
        self.note_unpaired(event.instance_id)

    def note_unpaired(self, instance_id: str) -> None:
        """Remember that the pairing with *instance_id* just ended.

        For :data:`UNPAIR_SEND_RACE_S` afterwards, a send of ours that
        finds no row (``send_event``) and a frame of theirs that finds no
        row (the DataChannel pipeline's lookup) are the expected tail of
        the unpair, not an unknown household. Called by
        :meth:`~socialhome.services.peer_unpair_service.PeerUnpairService.purge`
        BEFORE the row goes — a frame the DataChannel delivers between the
        delete and the :class:`PeerUnpaired` event must already count —
        and again from that event. Also forgets how far its people look for
        moments (a re-paired household says it again).
        """
        self._moment_looks.pop(instance_id, None)
        now = time.monotonic()
        self._unpaired_at = {
            iid: at
            for iid, at in self._unpaired_at.items()
            if now - at < UNPAIR_SEND_RACE_S
        }
        self._unpaired_at[instance_id] = now

    async def close_rtc_peer(self, instance_id: str) -> None:
        """The pairing with *instance_id* ended: close its WebRTC
        PeerConnection (see :meth:`FederationTransport.close_peer`), so no
        ICE/DTLS association lingers between ex-peers. No-op without a
        transport or a connection."""
        if self._transport is not None:
            await self._transport.close_peer(instance_id)

    def _unpaired_recently(self, instance_id: str) -> bool:
        at = self._unpaired_at.get(instance_id)
        return at is not None and time.monotonic() - at < UNPAIR_SEND_RACE_S

    def _build_inbound_pipeline(self):
        """Lazily construct the §24.11 validation middleware chain.

        Must be called after ``attach_idempotency_cache`` since the
        pipeline references it. Built on first inbound envelope rather
        than in ``__init__`` so all optional wiring is in place.
        """
        return InboundPipeline(
            self._common_pipeline_steps(
                lookup_step=make_lookup_instance(
                    repo=self._federation_repo,
                    lookup_fn=self._lookup_inbox,
                    fallback=self._reply_key_instance,
                ),
            )
        )

    async def _lookup_inbox(
        self, repo: AbstractFederationRepo, inbox_id: str
    ) -> _InboxInstance | None:
        """Who an envelope on *inbox_id* is from: the household whose row
        holds that inbox id — or, first, one we hold a space seat for and
        are pairing with. That pending half is kept beside the seat with
        an inbox id of its own (:meth:`PendingPairings.keyed_for_inbox`),
        and what it may be sent is narrow (:func:`make_check_staged_half`):
        an approval takes the requester's first envelope under the
        approved keys, which confirms the pair
        (:func:`make_confirm_relay_approval` — fail closed for it). Only
        an approval is ever resolved (a trust-relay approval, or a pairing
        code our admin entered); the by-id pipelines find the same half
        through ``staged_for``."""
        half = self._pending_pairings.keyed_for_inbox(inbox_id)
        if half is not None:
            return _InboxInstance(half, staged=True)
        return await _lookup_by_inbox_id(repo, inbox_id)

    def _reply_key_instance(self, ctx: InboundContext) -> _InboxInstance | None:
        """v_98 — an inbox id we hold no row for: the transient row of a
        direct answer under the reply key of a request we made with that
        inbox id (:meth:`~.reply_keys.ReplyKeys.instance_for`)."""
        inst = self._reply_keys.instance_for(ctx.inbox_id or "", ctx.envelope)
        return _InboxInstance(inst) if inst is not None else None

    def _reply_key_frame_instance(self, ctx: InboundContext) -> _InboxInstance | None:
        """v_98 — a frame on a link to a household we hold no row for: the
        transient row of the request it names (``reply_to``), when that
        request was made to that household."""
        if ctx.transport or ctx.multi_frame:
            # Only a frame on a live link (Fable round 2 I2): never the GFS
            # relay, a mailbox or a multi frame — a reply key is never for
            # them.
            return None
        inbox = self._reply_keys.inbox_for_frame(ctx.instance_id or "", ctx.envelope)
        if inbox is None:
            return None
        inst = self._reply_keys.instance_for(inbox, ctx.envelope)
        return _InboxInstance(inst) if inst is not None else None

    def _build_media_https_pipeline(self):
        """The §24.11 inbox pipeline for a binary media body on the inbox.

        Exactly the JSON inbox chain (lookup by ``inbox_id``) with one gate
        added straight after the parse: the envelope must be a media chunk
        (:data:`~socialhome.federation.media_envelope.MEDIA_HTTPS_EVENT_TYPES`),
        so the binary route never opens a second door for the rest of the
        vocabulary. Composed from the shared step list — never a copy.
        """
        steps = self._common_pipeline_steps(
            lookup_step=make_lookup_instance(
                repo=self._federation_repo,
                lookup_fn=_lookup_by_inbox_id,
                fallback=self._reply_key_instance,
            ),
        )
        steps.insert(1, make_check_event_types(MEDIA_HTTPS_EVENT_TYPES))
        return InboundPipeline(steps)

    def _build_media_relay_pipeline(self):
        """The §24.11 pipeline for a media body that came through the GFS
        relay (v_87): the DataChannel chain (lookup by the sender's
        instance id) with an event-type gate straight after the parse — a
        relay frame is a media chunk or an event of the vocabulary a
        household behind a GFS may send at all
        (:data:`~socialhome.federation.media_envelope.RELAY_FRAME_EVENT_TYPES`),
        nothing else — and, straight after the payload decrypt, the step
        that makes a framed event's bytes its payload
        (:meth:`_open_framed_event`), so every later step (idempotency,
        ban, replay persist, deprovisioned author, archived space, space
        writer) judges the real payload exactly as for a JSON envelope.
        Composed from the shared step list, never a copy."""
        steps = self._common_pipeline_steps(
            lookup_step=make_lookup_instance_by_id(
                repo=self._federation_repo,
                unpaired_recently=self._unpaired_recently,
            ),
            after_decrypt=self._open_framed_event,
        )
        steps.insert(1, make_check_event_types(RELAY_FRAME_EVENT_TYPES))
        return InboundPipeline(steps)

    async def _open_framed_event(self, ctx: InboundContext) -> None:
        """Relay media pipeline step (v_87): for an event that is not a
        media chunk, the frame's bytes ARE its payload. Opens them (suites,
        AEAD, the signed ``chunk_sha256``) and replaces the event's payload
        with the JSON object inside; the signed metadata held only the
        binding fields. A media chunk is left to :meth:`_finish_media_frame`.
        Raises :class:`ValueError` on any refusal."""
        event = ctx.event
        if event is None or event.event_type in MEDIA_HTTPS_EVENT_TYPES:
            return
        if getattr(ctx.instance, "source", None) is not InstanceSource.SPACE_SESSION:
            # Only a household behind a GFS is ever sent an event this way,
            # so only one may send it: a paired peer on the relay opt-in
            # has its inbox for large events.
            raise ValueError("framed event from a household that is not behind a GFS")
        meta = event.payload if isinstance(event.payload, dict) else None
        if meta is None or not set(meta) <= FRAME_BINDING_FIELDS | {
            EVENT_BODY_SUITE_FIELD
        }:
            # Nothing rides next to the bytes: one place for the payload.
            raise ValueError("framed event metadata carries more than the binding")
        raw = self._open_frame_bytes(
            ctx, ctx.frame_payload, wire_frame_suite=ctx.frame_suite
        )
        if len(raw) < RELAY_EVENT_FRAME_MIN_PAYLOAD_BYTES:
            # A frame is for what no JSON envelope carries — never a second
            # lane (with the media leg's budgets) for ordinary events.
            raise ValueError("framed event is small enough for a JSON envelope")
        # How the bytes carry the payload: named, required, never guessed.
        payload = unpack_event_body(
            meta.get(EVENT_BODY_SUITE_FIELD), raw, event_type=event.event_type
        )
        ctx.event = replace(event, payload=payload)

    def _build_rtc_inbound_pipeline(self):
        """Build the §24.11 pipeline variant for WebRTC DataChannel frames.

        Identical to the HTTPS inbox variant except the instance lookup uses
        ``instance_id`` (already known from the peer connection) instead
        of ``inbox_id``.
        """
        return InboundPipeline(
            self._common_pipeline_steps(
                lookup_step=make_lookup_instance_by_id(
                    repo=self._federation_repo,
                    unpaired_recently=self._unpaired_recently,
                    fallback=self._reply_key_frame_instance,
                    # The relay, a mailbox and a DataChannel know the sender
                    # by its id: an approved pairing kept beside its seat
                    # is found there too (GFS-reach pairings have no inbox).
                    staged_for=self._pending_pairings.keyed_for,
                ),
            )
        )

    def _common_pipeline_steps(self, *, lookup_step, after_decrypt=None):
        """Return the shared step list for both inbox and RTC pipelines.
        ``after_decrypt``: one extra step run straight after the payload
        decrypt, before every step that judges the payload (the relay media
        pipeline opens a framed event's bytes there)."""
        opened = [after_decrypt] if after_decrypt is not None else []
        steps = [
            make_parse_json(loads=_loads),
            # v_91: ``to_instance = "*"`` only inside a multi-recipient
            # frame, that frame only for the space whose key opened it and
            # only when its signed audience lists us.
            make_check_multi_recipient(own_instance_id=self._own_instance_id),
            lookup_step,
            # v_89: a frame on our GFS mailbox (or relayed from a directory
            # seat) is taken only from a sender whose member card we hold
            # for its space. No-op elsewhere.
            make_check_mailbox_sender(lambda: self._mailbox_sender_check),
            # A pending pairing kept beside a space seat: its keys open
            # only what its kind allows (an approval's first envelope, a
            # pairing code's abort). No-op for every row.
            make_check_staged_half(),
            # §D2b peer-class gate: a household seated from an invite link
            # may only speak the space vocabulary. Straight after the
            # lookup (the first step that knows WHO the sender is) and
            # before any crypto, so an off-vocabulary envelope costs a
            # set lookup.
            make_check_peer_class(may_abort=self._pending_pairings.has_code_half),
            # Relay opt-in gate: a paired peer reaches us over the GFS
            # relay only when we opted into the relay with it. Also before
            # any crypto.
            make_check_relay_opt_in(),
            make_check_timestamp(),
            make_verify_signature(encoder=self._encoder),
            # Unpair tombstone gate: a peer we unpaired while it was offline
            # still has a row (so the outbox can deliver our UNPAIR), but no
            # trust. After the signature check so only the genuine peer can
            # pull our queued UNPAIR forward.
            make_check_unpairing(on_refused=self._on_tombstone_contact),
            make_check_replay(replay_cache=self._replay_cache),
            # Per-household budget (step 5a): after the signature (a forged
            # envelope never spends a real household's budget) and after the
            # replay check (a captured genuine envelope pushed again is refused
            # as a replay, never charged to its sender). A refusal takes the id
            # back out of the replay cache, so the 429'd / held envelope is
            # taken when it comes back with the same msg_id.
            make_check_instance_rate(
                limiter=self._inbound_limiter,
                media_event_types=MEDIA_HTTPS_EVENT_TYPES,
            ),
            make_decrypt_and_parse(
                key_manager=self._key_manager,
                encoder=self._encoder,
                loads=_loads,
            ),
            *opened,
            # An approved trust-relay pair confirms on the requester's first
            # envelope that verified AND decrypted — proof it completed the
            # pairing on its side. Before dispatch, so the handler already
            # sees a confirmed peer.
            make_confirm_relay_approval(
                on_contact=self._on_relay_approval_contact,
                on_cancel=self._on_staged_approval_cancelled,
            ),
            make_idempotency_check(
                cache_holder=lambda: self._idempotency_cache,
            ),
            make_ban_check(federation_repo=self._federation_repo),
            make_persist_replay(federation_repo=self._federation_repo),
        ]
        # The post-decrypt gates (deprovisioned author, read-only
        # Follower) run LAST so the replay-id is recorded regardless — if
        # we dropped an event before that, a later retry would still get
        # a 200 OK (early-response) and the sender would stop
        # redelivering.
        steps.extend(self.post_decrypt_gate_steps())
        return steps

    @property
    def inbound_limiter(self) -> RateLimiter:
        """The per-household inbound budgets (§24.11 step 5a)."""
        return self._inbound_limiter

    @property
    def pending_pairings(self) -> PendingPairings:
        """Where this household's pending pairing halves live."""
        return self._pending_pairings

    async def _on_staged_approval_cancelled(
        self, instance_id: str, inbox_id: str
    ) -> None:
        """The household we wait for (our approval kept beside its space
        seat) sent a ``PAIRING_ABORT`` / ``UNPAIR`` under that approval's
        keys: the half of exactly that handshake (*inbox_id*) and its
        sessions go; the seat stays."""
        if await self._pending_pairings.cancel(instance_id, inbox_id=inbox_id):
            log.info("pairing: %s cancelled the pairing we approved", instance_id)
            await self._bus.publish(
                PairingAborted(instance_id=instance_id, reason="cancelled")
            )

    async def _on_relay_approval_contact(
        self, instance_id: str, inbox_id: str = ""
    ) -> bool:
        """The household whose introduction our admin approved just sent its
        first authenticated envelope — confirm the pair (§11 simple
        pairing). Atomic and only while our half is still an approval
        (:func:`~socialhome.domain.federation.pending_kind`) — in the row,
        or beside the household's space seat, which the confirmed pair then
        replaces: a cancel that committed first leaves nothing to confirm.
        Returns whether the pair is confirmed now — also when another
        envelope of the requester's got here first (it sends several at
        once when its side confirms): the pair is announced once, and
        every one of those envelopes goes on."""
        inst = await self._pending_pairings.get(instance_id)
        if (
            inst is not None
            and pending_kind(inst) == PENDING_KIND_APPROVAL
            # The half the envelope was read under — not another
            # handshake's that took its place meanwhile.
            and inbox_id in ("", inst.local_inbox_id)
        ):
            confirmed = replace(inst, status=PairingStatus.CONFIRMED)
            if await self._pending_pairings.promote(confirmed):
                log.info("pairing: %s confirmed the approved pairing", instance_id)
                await self._bus.publish(PairingConfirmed(instance_id=instance_id))
                await self._pairing.probe_routes(confirmed)
                return True
        return is_paired(await self._federation_repo.get_instance(instance_id))

    async def drop_queued(
        self,
        instance_id: str,
        event_types: frozenset[FederationEventType],
    ) -> int:
        """Drop the not-yet-delivered envelopes of *event_types* queued for
        ``instance_id``; return how many. The caller re-sends the current
        state — a queued envelope was sealed under the rules of its time
        (a guardian block, §CP.F2, may have come since)."""
        return await self._outbox_repo.delete_pending_of_types(instance_id, event_types)

    async def has_queued_for(self, instance_id: str) -> bool:
        """Whether any envelope for ``instance_id`` is still pending in the
        outbox (one pinned on the ceiling backoff included) — a seat that
        carries one must not be purged, or the envelope goes with it. The
        capabilities announce every start queues for every seat is left
        out: it says nothing a seat that ends needs, and counting it kept a
        stale seat alive for good."""
        return (
            await self._outbox_repo.count_pending_for(
                instance_id,
                except_types=frozenset(
                    {FederationEventType.INSTANCE_CAPABILITIES_UPDATED.value}
                ),
            )
            > 0
        )

    async def drop_queued_with_key_prefix(self, instance_id: str, prefix: str) -> int:
        """Drop the not-yet-delivered envelopes for ``instance_id`` whose
        outbox key starts with *prefix*; return how many. A highlight's
        removal drops the frames still queued for it (they would land after
        the removal and bring it back)."""
        return await self._outbox_repo.drop_pending_with_key_prefix(instance_id, prefix)

    def _state_key(
        self, event_type: FederationEventType, space_id: str | None, payload: dict
    ) -> str | None:
        """The latest-only key of a send (:func:`supersede_key`, else a
        moment delete's :func:`moment_delete_key`), ``None`` for an ordinary
        event."""
        return supersede_key(
            event_type, space_id=space_id, payload=payload
        ) or moment_delete_key(
            event_type, payload, own_instance_id=self._own_instance_id
        )

    @staticmethod
    def _relayed_row_dropped(
        instance_id: str, event_type: FederationEventType
    ) -> DeliveryResult:
        """v_96 (D): the outbox dropped a relayed moment row rather than
        evict one of our own events — by design, so DEBUG."""
        log.debug(
            "outbox full, relayed row dropped: %s for %s", event_type.value, instance_id
        )
        return DeliveryResult(
            instance_id=instance_id,
            ok=False,
            error=DELIVERY_ERROR_RELAYED_ROW_DROPPED,
        )

    def _claim_state_send(self, instance_id: str, state_key: str | None) -> int | None:
        """Mark this send as the newest one of a latest-only state to
        ``instance_id``; return its ticket (``None`` for ordinary events)."""
        if state_key is None:
            return None
        self._state_send_seq += 1
        self._state_sends[(instance_id, state_key)] = self._state_send_seq
        return self._state_send_seq

    def _settle_state_send(
        self, instance_id: str, state_key: str | None, ticket: int | None
    ) -> bool:
        """Finish a send; ``True`` when it may touch the outbox — an
        ordinary event, or still the newest send of its state."""
        if state_key is None:
            return True
        key = (instance_id, state_key)
        if self._state_sends.get(key) != ticket:
            return False
        del self._state_sends[key]
        return True

    async def _settle_delivered_state(
        self, instance_id: str, state_key: str | None, ticket: int | None
    ) -> None:
        """A state was delivered: the older one still queued for the peer
        would land after it and roll it back — drop it. Not when a newer
        send of the same state is already under way (its row is newer)."""
        if state_key is None:
            return
        if self._settle_state_send(instance_id, state_key, ticket):
            await self._outbox_repo.drop_superseded(instance_id, state_key)

    async def _on_tombstone_contact(self, instance_id: str) -> bool:
        """An unpair tombstone just proved it is online — send our queued
        ``UNPAIR`` on the next outbox tick rather than after its backoff.
        Returns whether it was parked (``False`` = already due)."""
        return await self._outbox_repo.expedite(
            instance_id,
            FederationEventType.UNPAIR,
        )

    def post_decrypt_gate_steps(
        self, *, include_ban_check: bool = False, hold_for_seat: bool = True
    ) -> list:
        """The gates that judge a DECRYPTED event, in pipeline order.

        Split out because the mesh path needs exactly these and nothing
        else: a ``SPACE_ROUTED`` envelope is validated as a routing
        envelope, and its inner event is then synthesised and dispatched
        by :class:`SpaceRoutedHandler` without passing through
        :class:`InboundPipeline` at all. Running the composed steps there
        (:func:`run_post_decrypt_gates`) rather than a second copy of the
        logic is what keeps the two paths honest: a step added here is
        enforced on both.

        ``include_ban_check`` is the one difference between the two
        callers. The pipeline runs the ban check earlier (step 9, before
        the replay-id is persisted) and does not want it twice; the mesh
        path needs it here, because the envelope the pipeline judged was
        the RELAY's — nothing has yet checked whether the ORIGIN household
        is banned from the space.

        ``hold_for_seat=False`` makes the writer gate refuse a write with
        no seat instead of holding it in the seat buffer — for a handler's
        second try (:class:`InboundRetry`), whose event was dispatched once
        already.
        """
        steps: list = []
        if include_ban_check:
            steps.append(make_ban_check(federation_repo=self._federation_repo))
        # Receiver-side deprovisioned-author backstop. Its own docstring
        # names mesh envelopes as its reason to exist, so it belongs to
        # the SHARED gates rather than to the pipeline alone — a
        # ``SPACE_ROUTED`` unwrap used to skip it entirely. ``user_repo``
        # is threaded in via :meth:`attach_user_repo`; if it's unset the
        # step is skipped so legacy fixtures still build a working
        # pipeline.
        if self._user_repo is not None:
            steps.append(
                make_check_deprovisioned_author(user_repo=self._user_repo),
            )
        if self._space_repo is not None:
            # Before the writer gate: a write into an archived space is
            # refused outright, never held for a seat.
            steps.append(
                make_check_space_archived(
                    space_repo=self._space_repo,
                    on_refused=self._notify_archived_write,
                )
            )
        if self._space_repo is not None and self._space_remote_member_repo is not None:
            steps.append(
                make_check_space_writer(
                    space_repo=self._space_repo,
                    remote_member_repo=self._space_remote_member_repo,
                    pending=self._pending_seat_buffer if hold_for_seat else None,
                ),
            )
        # v_97 (M10) — an item's legacy twin in the 14-day window: on every
        # door (the pipeline, a SPACE_ROUTED unwrap, a held event's replay),
        # LAST — claimed only once every gate passed, so a twin held for a
        # seat (or refused) never makes its item a "copy".
        steps.append(make_claim_item_twin(note_replay_id=self.note_replay_id))
        return steps

    def space_write_gates(self, *, hold_for_seat: bool = True) -> list[InboundStep]:
        """The gates every space write that skipped the §24.11 pipeline
        runs before its handler — ban (the ORIGIN's), deprovisioned author,
        archived space, writer seat (hold-for-seat) — composed from the
        pipeline's own steps (:meth:`post_decrypt_gate_steps` with the ban
        check). One list for every such door: a held event's replay, the
        inner event of a ``SPACE_ROUTED`` unwrap and (v_97) a space item
        from the channel or ``SPACE_ITEM`` (:meth:`dispatch_space_item`)."""
        return self.post_decrypt_gate_steps(
            include_ban_check=True, hold_for_seat=hold_for_seat
        )

    async def dispatch_space_item(self, event: FederationEvent) -> bool:
        """v_97 — apply a verified space item as the event it replaces.

        ``event`` was built by
        :class:`~socialhome.federation.space_item_dispatch.SpaceItemDispatch`
        from an item whose origin the author signature proved;
        ``from_instance`` is that origin. It runs
        :meth:`space_write_gates` and then the very registry handler a
        federation envelope of that type reaches, so an item can do no more
        than the legacy event from the same household. Returns whether it
        was dispatched (``False``: a gate refused or held it)."""
        ctx = InboundContext(
            envelope={"space_id": event.space_id, "from_instance": event.from_instance},
            event=event,
        )
        if not await run_post_decrypt_gates(ctx, steps=self.space_write_gates()):
            log.info(
                "space_item: %s from %s in space %s held or refused by the gates (%s)",
                event.event_type.value,
                event.from_instance,
                event.space_id,
                ctx.early_response,
            )
            return False
        await self._dispatch_event(event)
        return True

    def add_archived_write_listener(self, listener) -> None:
        """Call ``listener(event, space)`` for every write the archived-space
        gate refuses."""
        self._archived_write_listeners.append(listener)

    async def _notify_archived_write(self, event, space) -> None:
        for listener in list(self._archived_write_listeners):
            await listener(event, space)

    # ─── Wiring helpers ──────────────────────────────────────────────────

    def record_sync_request(
        self,
        *,
        sync_id: str,
        space_id: str,
        provider_instance_id: str,
        sync_mode: str = "initial",
        have_seq: int | None = None,
        roster_digest: dict | None = None,
        page_ref: dict | None = None,
        buckets: list[int] | None = None,
        fetch_have: str | None = None,
    ) -> None:
        """Note a ``SPACE_SYNC_BEGIN`` we are sending (§25.6).

        Thin delegation so callers that hold the federation service (the
        :class:`SpaceSyncScheduler`) do not need the manager. No-op when
        the sync machinery isn't wired, like every other sync entry point
        here — the OFFER would be refused in that case anyway.
        """
        if self._sync_manager is None:
            return
        self._sync_manager.record_sync_request(
            sync_id=sync_id,
            space_id=space_id,
            provider_instance_id=provider_instance_id,
            sync_mode=sync_mode,
            have_seq=have_seq,
            roster_digest=roster_digest,
            page_ref=page_ref,
            buckets=buckets,
            fetch_have=fetch_have,
        )

    def attach_sync_manager(self, sync_manager) -> None:
        """Attach a :class:`SyncSessionManager` after construction.

        Also wires the manager's outbound-ICE emitter so each
        ``SyncRtcSession``'s locally-gathered ICE candidates are
        trickled to the peer via :class:`FederationEventType.SPACE_SYNC_ICE`.
        Without this hook, sync RTC handshakes could only succeed when
        the host candidates inlined in the SDP were reachable
        (same-LAN); cross-NAT sessions hit the 15 s connectivity
        timeout.
        """
        self._sync_manager = sync_manager
        sync_manager._on_local_ice = self._send_outbound_sync_ice

    async def _send_outbound_sync_ice(
        self,
        sync_id: str,
        candidate: str,
        sdp_mid: str,
    ) -> None:
        """Forward a locally-gathered ICE candidate to the peer.

        Looks up the session by ``sync_id`` to figure out who the
        peer is (provider sends to requester, requester to provider).
        Skips when the session has gone away (close raced the
        callback). All inputs are already validated by libdatachannel
        before the candidate enters the iterator.
        """
        if self._sync_manager is None:
            return
        record = self._sync_manager.get_session(sync_id)
        if record is None:
            return
        # Provider sends to the requester; requester sends to the
        # provider. ``provider_instance_id`` is empty on a
        # requester-side record that was opened by ``apply_offer``
        # before a peer was known; in that case the offer's
        # ``from_instance`` was the provider — but the only way the
        # session got into _sessions on the requester side is via
        # ``apply_offer`` which doesn't record the provider id. The
        # easier path: drop the outbound when the target is unknown
        # — the inline candidates in the SDP still carry the host
        # set, and the peer will trickle their own to us regardless.
        if record.rtc is None or record.rtc.role is None:
            return
        if record.rtc.role == "provider":
            target = record.requester_instance_id
        else:
            target = record.provider_instance_id
        if not target:
            return
        await self.send_event(
            to_instance_id=target,
            event_type=FederationEventType.SPACE_SYNC_ICE,
            payload={
                "sync_id": sync_id,
                "candidate": candidate,
                "sdp_mid": sdp_mid,
            },
            space_id=record.space_id,
        )

    def attach_user_repo(self, user_repo) -> None:
        """Attach an :class:`AbstractUserRepo` after construction.

        Enables the §24.11 receiver-side deprovisioned-author filter —
        envelopes whose author user is marked ``deprovisioned_at`` in
        ``remote_users`` are dropped before dispatch. The check runs
        last in the pipeline so the replay-id is still persisted (the
        sender's outbox sees the 200 OK and stops redelivering).
        """
        self._user_repo = user_repo

    def attach_space_write_gate(self, space_repo, space_remote_member_repo) -> None:
        """Attach the repos the §24.11 space-writer step reads.

        Enables ``make_check_space_writer``: a household seated as a
        ``subscriber`` (it redeemed a Follower invite link) receives the
        space's content stream but has every space-content write refused
        here, before dispatch — the seat THIS household holds for the
        signed ``from_instance`` is the authority, never the sending
        household's own view of its member's role. Enforced on every
        receiving household, host or member, because space content fans
        out peer-to-peer from the originating household. Unset repos skip
        the step so legacy fixtures still build a working pipeline.
        """
        self._space_repo = space_repo
        self._space_remote_member_repo = space_remote_member_repo

    def attach_pending_seat_buffer(self, buffer: PendingSeatBuffer) -> None:
        """Hold space writes whose seat has not reached the roster mirror.

        The §24.11 follower gate and the authorship rule both judge a write
        against ``space_remote_members``; a write that beat the roster
        gossip naming its household or its author is held in ``buffer``
        instead of dropped, and replayed — through the same post-decrypt
        gates, then the handlers — when :class:`SpaceRemoteSeatLive`
        reports the seat.
        """
        self._pending_seat_buffer = buffer
        self._bus.subscribe(SpaceRemoteSeatLive, self._on_remote_seat_live)

    async def _on_remote_seat_live(self, event: SpaceRemoteSeatLive) -> None:
        buffer = self._pending_seat_buffer
        if buffer is None:
            return
        for held in buffer.release(
            space_id=event.space_id,
            instance_id=event.instance_id,
            user_id=event.user_id,
        ):
            await self.replay_held(held, reason=f"the seat landed in {event.space_id}")

    async def _retry_allowed(self, held: FederationEvent) -> bool:
        """The gate of a second try (:class:`InboundRetry`): the sender must
        still be a peer — a household unpaired meanwhile gets nothing applied
        (its own ``UNPAIR`` may come from the tombstone; a mesh-routed
        event's origin never was a peer) — and the post-decrypt gates must
        still pass. Refuse, never hold for a seat: a hold would later replay
        the event to the handlers that already ran."""
        if (
            held.routed_path is None
            and await self._federation_repo.get_instance(
                held.from_instance,
                include_unpairing=held.event_type is FederationEventType.UNPAIR,
            )
            is None
        ):
            return False
        return await self._held_event_allowed(held, hold_for_seat=False)

    async def _held_event_allowed(
        self, held: FederationEvent, *, hold_for_seat: bool = True
    ) -> bool:
        """Whether an event held since it was verified (a seat wait, a
        handler's second try) still passes the post-decrypt gates — ban
        check included — with the state as it is now."""
        payload = held.payload if isinstance(held.payload, dict) else {}
        ctx = InboundContext(
            envelope={
                "space_id": held.space_id or payload.get("space_id") or None,
                "from_instance": held.from_instance,
            },
            event=held,
        )
        return await run_post_decrypt_gates(
            ctx, steps=self.space_write_gates(hold_for_seat=hold_for_seat)
        )

    async def replay_held(self, held: FederationEvent, *, reason: str) -> None:
        """Re-run a held inbound event through the post-decrypt gates, then
        dispatch it — the decision is taken again with the awaited state in
        place (a write that still doesn't qualify is refused then)."""
        if not await self._held_event_allowed(held):
            return
        log.info(
            "replaying held %s from %s now that %s",
            held.event_type,
            held.from_instance,
            reason,
        )
        await self._event_registry.dispatch(held)

    def attach_host_contact(self, contact: _HostSeen) -> None:
        """Wire the v_92 host contact
        (:class:`~socialhome.federation.sync.space.host_contact.HostContact`):
        every verified event dispatched here tells it who sent it for which
        space, so a silent host that speaks again — any event, not only a
        sync answer — stops the helper fallback at once."""
        self._host_contact = contact

    def attach_space_applied(self, applied: Callable[[str], None]) -> None:
        """Wire ``applied(space_id)``
        (:meth:`~socialhome.services.space_media_wanted.SpaceMediaWanted
        .applied`): called after every verified event of a space was
        handled here — a live row, a sync or resume chunk, a helper's
        catch-up — so the files of the rows it stored that never arrived
        are asked for without waiting for a view. O(1) per event."""
        self._space_applied = applied

    def attach_sync_begin_admitted(
        self, admitted: Callable[[FederationEvent], Awaitable[None]]
    ) -> None:
        """Wire ``admitted(event)`` (``SpaceService.on_sync_begin_roster``):
        called for a ``SPACE_SYNC_BEGIN`` only once the S-6 / S-8 admission
        let it in — never for one refused (rate limited, too many sessions,
        not a member) — so whatever it answers costs at most what an
        admitted BEGIN may. Fail-soft."""
        self._sync_begin_admitted = admitted

    def attach_mesh_claim_answer(
        self, answer: Callable[[str], Awaitable[bool]]
    ) -> None:
        """``answer(instance_id)`` tells a member household we reach only
        over the mesh our own version
        (``CapabilitiesOutbound.announce_over_mesh``). Run by
        :meth:`record_mesh_member_claim` whenever such a household's claimed
        version rises: it holds no row for us either, so until it has OUR
        claim its version-gated space broadcasts skip us."""
        self._mesh_claim_answer = answer

    def attach_idempotency_cache(self, cache) -> None:
        """Attach an :class:`IdempotencyCache` for inbound dedup."""
        self._idempotency_cache = cache

    def attach_typing_service(self, typing_service) -> None:
        """Attach a :class:`TypingService` for DM_USER_TYPING dispatch."""
        self._typing_service = typing_service
        self._event_registry.register(
            FederationEventType.DM_USER_TYPING,
            self._handle_dm_user_typing,
        )

    def attach_dm_routing(self, dm_routing_service) -> None:
        """Attach a :class:`DmRoutingService` for DM_RELAY dispatch."""
        self._dm_routing_service = dm_routing_service
        self._event_registry.register(
            FederationEventType.DM_RELAY,
            self._handle_dm_relay,
        )

    @property
    def transport(self) -> FederationTransport | None:
        """The attached :class:`FederationTransport` facade, or ``None``.

        Read by the outbox redelivery, which reaches the relay tier
        through :meth:`FederationTransport.send_via_gfs_relay` — the one
        relay selection point — instead of growing a second copy of it.
        """
        return self._transport

    def attach_transport(self, transport) -> None:
        """Attach a :class:`FederationTransport` facade.

        Once attached, :meth:`send_event` prefers its WebRTC
        DataChannel and falls back to HTTPS inbox only if the channel is
        unavailable.
        """
        self._transport = transport
        for event_type in (
            FederationEventType.FEDERATION_RTC_OFFER,
            FederationEventType.FEDERATION_RTC_ANSWER,
            FederationEventType.FEDERATION_RTC_ICE,
        ):
            self._event_registry.register(event_type, self._handle_transport_event)

    def attach_presence_service(self, presence_service) -> None:
        """Attach :class:`PresenceService` so ``PRESENCE_UPDATED`` lands."""
        self._presence_service = presence_service
        self._event_registry.register(
            FederationEventType.PRESENCE_UPDATED,
            self._handle_presence_updated,
        )

    def attach_online_status_service(self, online_status_service) -> None:
        """Attach :class:`OnlineStatusService` so cross-instance USER_ONLINE
        / USER_IDLE / USER_OFFLINE events land in the remote-state cache."""
        self._online_status_service = online_status_service
        for event_type in (
            FederationEventType.USER_ONLINE,
            FederationEventType.USER_IDLE,
            FederationEventType.USER_OFFLINE,
        ):
            self._event_registry.register(
                event_type,
                self._handle_user_online_changed,
            )

    def attach_space_sync(self, *, service, receiver) -> None:
        """Attach :class:`SpaceSyncService` + :class:`SpaceSyncReceiver`
        so direct-peer chunk streaming works when a DataChannel opens."""
        self._space_sync_service = service
        self._space_sync_receiver = receiver

    def attach_mesh(
        self,
        *,
        route_service: RouteDiscoveryService,
        routed_handler: SpaceRoutedHandler,
    ) -> None:
        """Wire the §D2-PR2 federation-mesh routing pair.

        Once attached, :meth:`send_with_mesh_fallback` falls back to
        SPACE_ROUTED multi-hop delivery when a peer is not directly
        CONFIRMED. Without it, the helper surfaces a failed
        :class:`DeliveryResult` for unconfirmed peers so the caller
        can decide whether to fail-hard or skip.
        """
        self._route_service = route_service
        self._routed_handler = routed_handler
        # The handler needs the discovery service to honour a verified
        # SPACE_ROUTE_STALE nack (invalidate + rediscover); this is the one
        # place that holds both halves.
        routed_handler.attach_route_service(route_service)
        # A learned route drains that member's deferred queue at once
        # instead of after its backoff.
        route_service.add_route_learned_listener(self.on_route_learned)

    def attach_member_mesh(
        self,
        *,
        host_hop: HostHop,
        mailbox_sender_check: Callable[[str, str], Awaitable[bool]],
    ) -> None:
        """Wire the v_89 member mesh: the host hop
        (:meth:`send_with_mesh_fallback` toward a directory seat with no
        usable mailbox) and the check of a sender on our GFS mailbox."""
        self._host_hop = host_hop
        self._mailbox_sender_check = mailbox_sender_check

    def attach_outbox_wake(
        self,
        wake: Callable[[], None],
        *,
        still_wanted: StillWantedOf | None = None,
        space_changed: Callable[[str], None] | None = None,
    ) -> None:
        """Wire ``OutboxProcessor.wake`` — the outbox is the only multi
        sender (v_91), and a broadcast that queued a multi payload wakes it.
        *still_wanted* resolves the moderation queue's per-row check (or
        ``None`` until it is wired): :meth:`outbox_multi_groups` keeps a row
        it refuses out of every group (it goes single and is dropped).
        *space_changed* is told the space of every payload queued for one
        (the sync status's "N waiting to send"); it must not block."""
        self._outbox_wake = wake
        self._outbox_still_wanted = still_wanted
        self._outbox_space_changed = space_changed

    def _queued_for_space(self, space_id: str | None) -> None:
        """A payload of *space_id* was queued (the outbox, or a deferred
        mesh send queued or released): tell the sync status. Never
        raises."""
        if self._outbox_space_changed is None or not space_id:
            return
        try:
            self._outbox_space_changed(space_id)
        except Exception:
            log.exception("outbox: space %s change hook failed", space_id)

    def attach_call_signaling(self, call_signaling) -> None:
        """Attach a :class:`CallSignalingService` after construction."""
        self._call_signaling = call_signaling
        for event_type in (
            FederationEventType.CALL_OFFER,
            FederationEventType.CALL_ANSWER,
            FederationEventType.CALL_DECLINE,
            FederationEventType.CALL_BUSY,
            FederationEventType.CALL_HANGUP,
            FederationEventType.CALL_END,
            FederationEventType.CALL_ICE,
            FederationEventType.CALL_ICE_CANDIDATE,
            FederationEventType.CALL_QUALITY,
        ):
            self._event_registry.register(event_type, self._handle_call_signal)

    def attach_apps(self, app_fed) -> None:
        """Attach an :class:`AppFederationService` after construction.

        Once wired, inbound ``APP_SESSION`` and ``APP_MESSAGE`` events
        are forwarded to ``app_fed.on_inbound_event``. Also registers the
        binary-channel handler used by the ``fed-app-v1`` DataChannel when
        the transport is a v_17+ peer.
        """
        self._app_fed = app_fed
        for event_type in (
            FederationEventType.APP_SESSION,
            FederationEventType.APP_MESSAGE,
        ):
            self._event_registry.register(event_type, self._handle_app_inbound_event)

    async def _handle_app_inbound_event(self, event: FederationEvent) -> None:
        """Delegate an inbound APP_SESSION / APP_MESSAGE event to the app bridge."""
        if self._app_fed is None:
            return
        await self._app_fed.on_inbound_event(event)

    async def _app_inbound_handler(
        self,
        instance_id: str,
        header_bytes: bytes,
        payload_bytes: bytes,
    ) -> None:
        """Binary-channel inbound for ``fed-app-v1`` frames.

        Called by the transport when a complete ``FRAME_TYPE_APP_MSG``
        frame arrives on the ``fed-app-v1`` DataChannel.  Mirrors
        :meth:`handle_inbound_media_frame`:

        1. Run the full §24.11 pipeline on the header (origin auth via
           Ed25519, replay, timestamp, ban, decrypt metadata).
        2. Validate ``app_aead_suite`` against the supported set — no
           default fallback (CLAUDE.md crypto-suite rule).
        3. Decrypt the app payload under the directional receive key.
        4. Extract ``app_id``, ``session_id`` and the optional per-user
           ``to_user`` / ``from_user`` from the validated envelope metadata.
        5. Hand ``(instance_id, app_id, session_id, decoded_payload)`` plus
           the routing to :meth:`AppFederationService.on_inbound_message`.

        Raises :class:`ValueError` (or
        :class:`~socialhome.federation.app_framing.UnsupportedAppAeadSuite`)
        on any validation failure so the transport logs + drops the frame.
        """
        if self._app_fed is None:
            return
        ctx = await self.validate_inbound_rtc(instance_id, header_bytes)
        if ctx.early_response is not None:
            return
        event = ctx.event
        if event is None:  # pragma: no cover
            return
        meta = event.payload if isinstance(event.payload, dict) else {}
        suite = meta.get("app_aead_suite")
        if suite not in SUPPORTED_APP_AEAD_SUITES:
            raise UnsupportedAppAeadSuite(
                f"unknown app_aead_suite: {suite!r}",
            )
        # Decrypt the app payload using the directional receive key.
        session_key = self._key_manager.decrypt(ctx.instance.key_remote_to_self)
        try:
            raw = self._encoder.decrypt_bytes(payload_bytes, session_key)
        except Exception as exc:
            raise ValueError(f"Failed to decrypt app payload: {exc}") from exc
        # Verify payload integrity: sha256(plaintext) must match the hash inside
        # the signed+encrypted metadata — same constant-time check as the media
        # handler's chunk_sha256, preventing payload-splice attacks by a relay.
        actual_sha = b64url_encode(hashlib.sha256(raw).digest())
        if not _digest_matches(meta.get("payload_sha256"), actual_sha):
            log.warning(
                "app frame payload_sha256 mismatch from %s — dropping",
                instance_id,
            )
            return
        try:
            decoded_payload = _loads(raw)
        except Exception as exc:
            raise ValueError(f"Failed to parse app payload JSON: {exc}") from exc
        app_id = meta.get("app_id")
        session_id = meta.get("session_id")
        if not app_id or not session_id:
            raise ValueError(
                f"app frame missing app_id or session_id: {meta!r}",
            )
        to_user = meta.get("to_user")
        from_user = meta.get("from_user")
        await self._app_fed.on_inbound_message(
            instance_id,
            app_id,
            session_id,
            decoded_payload,
            to_user=to_user if isinstance(to_user, str) and to_user else None,
            from_user=from_user if isinstance(from_user, str) and from_user else None,
            turn=meta.get("turn") is True,
        )

    def set_ice_servers(self, servers: list[dict]) -> None:
        """Update the WebRTC ICE-server config served to peers.

        Propagates the new list to the attached transport so future
        DataChannel handshakes pick it up. Already-connected peers are
        left alone — their DataChannel works, and renegotiating it buys
        nothing. Peers that never managed to connect are retired and
        rebuilt on their next send, so a late-arriving TURN list (the
        haos case, where the Cloudflare credentials land after the boot
        outbox drain has already built those peers STUN-only) does reach
        them.

        Re-runs the TURN diagnostics on the incoming list. The boot-time
        checks in ``create_app`` only ever saw the config-derived list, so a
        replacement arriving later (today: the HA Core pull) could drop TURN
        entirely, or bring one with no credentials, and nothing said a word —
        which is what made that class of misconfiguration invisible.
        """
        self._ice_servers = list(servers or [])
        warn_if_no_turn(self._ice_servers)
        warn_if_turn_unusable(self._ice_servers)
        if self._transport is not None and hasattr(self._transport, "set_ice_servers"):
            self._transport.set_ice_servers(self._ice_servers)

    def mark_ice_primed(self) -> None:
        """Release the transport's first-handshake ICE gate.

        The transport holds its first offerer handshake for a short window
        so a platform that supplies ICE servers asynchronously (the HA pull
        of ``web_rtc/ice_servers``) gets its TURN credentials in before the
        boot-time outbox drain builds STUN-only peers that can never relay.

        :meth:`set_ice_servers` already releases the gate on every push, so
        this exists for the platforms that will never push one — standalone,
        and an HA deployment whose first fetch came back empty or failed.
        Without the explicit call those deployments pay the full prime
        timeout on their first outbound send, waiting for a list that is
        never coming.
        """
        if self._transport is not None and hasattr(self._transport, "mark_ice_primed"):
            self._transport.mark_ice_primed()

    @property
    def own_instance_id(self) -> str:
        return self._own_instance_id

    def note_relay_accepted(self, instance_id: str) -> None:
        """Record that the connection-server relay accepted an envelope.

        Acceptance is NOT delivery (see :attr:`DeliveryResult.via`), so
        this never touches reachability — it only lets the operator see
        "handed to the connection server at T" beside "last connected".
        """
        self._relay_accepted_at[instance_id] = datetime.now(UTC).strftime(
            "%Y-%m-%d %H:%M:%S"
        )

    def last_relay_accepted_at(self, instance_id: str) -> str | None:
        """UTC time the relay last accepted an envelope for this peer, or
        ``None`` since this process started. Compare with
        ``last_reachable_at`` via :func:`~socialhome.domain.federation.is_relay_only`.
        """
        return self._relay_accepted_at.get(instance_id)

    def _media_channel_limit(self, instance_id: str) -> int | None:
        return (
            self._transport.media_max_message_size(instance_id)
            if self._transport is not None
            else None
        )

    def media_chunk_bytes(self, instance_id: str, *, file_size_bytes: int) -> int:
        """How big one media chunk of a ``file_size_bytes`` file to
        *instance_id* may be: what its open media channel negotiated, else
        what the HTTPS inbox takes (:mod:`socialhome.domain.media_chunking`).
        A channel below the floor gets the inbox size, which
        :meth:`send_media_chunk` then routes over HTTPS."""
        return media_chunk_bytes(
            self._media_channel_limit(instance_id), file_size_bytes=file_size_bytes
        )

    async def mesh_media_chunk_bytes(
        self, instance_id: str, *, file_size_bytes: int
    ) -> int:
        """:meth:`media_chunk_bytes` for a chunk sent with
        ``send_media_chunk(..., mesh_fallback=True)``.

        A target that is not a CONFIRMED direct peer is reached through
        :meth:`send_with_mesh_fallback` as ``SPACE_ROUTED`` — the chunk
        sealed and base64'ed once more inside the envelope (~2.4x), under
        the first hop's inbox cap. Such a target gets the routed size
        (:func:`~socialhome.domain.media_chunking.routed_media_chunk_bytes`);
        a CONFIRMED peer keeps the direct size. Same status check as
        :meth:`send_with_mesh_fallback`, so the size matches the path."""
        instance = await self._federation_repo.get_instance(instance_id)
        if instance is None or instance.status is not PairingStatus.CONFIRMED:
            return routed_media_chunk_bytes(file_size_bytes=file_size_bytes)
        if instance.source is InstanceSource.SPACE_SESSION:
            # A relay seat: full 512 KiB chunks when they go as binary relay
            # frames (v_87), else chunks the JSON relay can carry.
            if await self.relay_media_ok(instance):
                return HTTPS_CHUNK_BYTES
            return relay_json_chunk_bytes(file_size_bytes=file_size_bytes)
        return self.media_chunk_bytes(instance_id, file_size_bytes=file_size_bytes)

    async def relay_media_ok(self, instance: RemoteInstance) -> bool:
        """Whether a media chunk to *instance* — a household seated from an
        invite link — can go as a binary relay frame (v_87): the peer is at
        :data:`FederationCapability.MIN_FOR_RELAY_MEDIA` and its relay
        (``relay_via``) proved ``envelope_media`` under a valid signature.
        Otherwise it gets JSON chunks of
        :data:`~socialhome.domain.media_chunking.RELAY_JSON_CHUNK_BYTES`."""
        return (
            self._transport is not None
            and instance.source is InstanceSource.SPACE_SESSION
            and await self.peer_supports(
                instance.id, min_version=FederationCapability.MIN_FOR_RELAY_MEDIA
            )
            and await self._transport.relay_media_ready(instance)
        )

    def set_peer_moment_look_hops(self, instance_id: str, look: int) -> None:
        """Keep how far *instance_id*'s people look for moments (v_96,
        decision C) — validated by the caller (an integer 1–5) — and the
        farthest it has said since our start."""
        _, high = self._moment_looks.get(instance_id, (look, look))
        self._moment_looks[instance_id] = (look, max(high, look))

    def peer_moment_look_hops(self, instance_id: str) -> int | None:
        """How far *instance_id*'s people look for moments, or ``None`` when
        it has not said since our start (older, or not heard from yet) — a
        relay then sends it no hop-4–5 copy."""
        looks = self._moment_looks.get(instance_id)
        return None if looks is None else looks[0]

    def peer_moment_look_high(self, instance_id: str) -> int | None:
        """The farthest *instance_id*'s people said they look since our
        start, or ``None`` when not heard. A hop-4–5 delete follows it: a
        household that looked that far may still hold the moment (a follower
        there reads it whatever its ``max_hops``) after its look fell."""
        looks = self._moment_looks.get(instance_id)
        return None if looks is None else looks[1]

    async def peer_supports(self, instance_id: str, *, min_version: int) -> bool:
        """``True`` iff the named peer's advertised ``proto_version`` is
        at least ``min_version``.

        Used by outbound senders to gate optional fields on what the
        receiving peer actually understands — see
        :mod:`socialhome.domain.federation_capabilities` for the
        per-version thresholds. An unknown peer (not yet in
        ``remote_instances``) returns ``False``; a peer that hasn't
        sent its ``INSTANCE_CAPABILITIES_UPDATED`` envelope yet reads
        as ``proto_version=1`` (the most conservative wire), so any
        gate above v1 will return ``False`` until the announcement
        arrives. The conservative default is "feature not supported"
        so the sender omits the optional field.

        Fail-soft: if the repo lookup raises we return ``False`` —
        sending the legacy shape is always safer than crashing the
        outbound path mid-fan-out.
        """
        if not instance_id or min_version <= 0:
            return False
        try:
            peer = await self._federation_repo.get_instance(instance_id)
        except Exception:  # pragma: no cover — defensive
            log.debug(
                "FederationService.peer_supports: fail-soft error ignored",
                exc_info=True,
            )
            return False
        if peer is None:
            return False
        return peer.proto_version >= min_version

    async def peer_identity_public_key(self, instance_id: str) -> bytes | None:
        """Return a known peer's pinned Ed25519 identity public key as bytes.

        Decodes the hex ``remote_identity_pk`` stored on the peer's
        ``remote_instances`` row — the same key the §24.11 inbound pipeline
        verified the envelope signature against. Inbound handlers use it to
        re-verify a *detached* credential (e.g. a relayed/cached per-user
        identity binding) against its issuing instance.

        Fail-soft: an unknown / unpaired peer, an empty id, or a malformed
        stored key all yield ``None`` (never a raise) so a caller can degrade
        rather than crash the inbound path.
        """
        if not instance_id:
            return None
        try:
            peer = await self._federation_repo.get_instance(instance_id)
        except Exception:  # pragma: no cover — defensive
            log.debug(
                "FederationService.peer_identity_public_key: fail-soft error ignored",
                exc_info=True,
            )
            return None
        if peer is None:
            return None
        try:
            return bytes.fromhex(peer.remote_identity_pk)
        except ValueError:  # pragma: no cover — pinned key is always valid hex
            return None

    # ── Mesh-only space members (migration 0078) ───────────────────────

    async def space_member_supports(
        self, instance_id: str, *, min_version: int
    ) -> bool:
        """:meth:`peer_supports` for a space member household, which may be
        mesh-only.

        A household we hold a ``remote_instances`` row for is judged by that
        row alone (exactly :meth:`peer_supports`). One we hold no row for —
        a member reached only over the mesh — by the version claim it made
        over the mesh (:meth:`record_mesh_member_claim`), kept on its
        ``space_instances`` rows. No row and no claim → ``False`` (fail
        closed: the per-household credentials gated on this stay withheld).

        Deliberately a separate method: :meth:`peer_supports` keeps meaning
        "a paired household's advertised version" for every other gate.
        """
        if min_version <= 0:
            return False
        return await self.space_member_version(instance_id) >= min_version

    async def gfs_reached_followers(
        self, space_id: str, instance_ids: Collection[str]
    ) -> frozenset[str]:
        """The households of *instance_ids* only the HOST reaches (v_96): a
        follower household (no writer seat) whose one row here is a
        space-session seat (it came through a GFS). A delegated admin may
        hold no row or card for one (no mailbox, or the owner's directory
        has not reached it), so the owner passes the admin's rekey on to
        exactly these (``SpaceService.relay_admin_rekey_to_followers``)
        — an extra copy only the host can send. A
        household holding a writer seat, a paired one, one we hold no row
        for and ourselves are never in it."""
        if self._space_remote_member_repo is None:
            return frozenset()

        async def _session_seated(iid: str) -> bool:
            peer = await self._federation_repo.get_instance(iid)
            return peer is not None and peer.source is InstanceSource.SPACE_SESSION

        return await self._followers_where(space_id, instance_ids, _session_seated)

    async def _followers_where(
        self,
        space_id: str,
        instance_ids: Collection[str],
        candidate: Callable[[str], Awaitable[bool]],
    ) -> frozenset[str]:
        """The households of *instance_ids* — never ourselves — that
        ``candidate`` accepts and that hold no writer seat in ``space_id``
        (followers only). The writer set is read once, only when a candidate
        needs it. The loop behind :meth:`gfs_reached_followers`."""
        assert self._space_remote_member_repo is not None
        writers: frozenset[str] | None = None
        out: set[str] = set()
        for iid in instance_ids:
            if iid == self._own_instance_id or not await candidate(iid):
                continue
            if writers is None:
                writers = frozenset(
                    await self._space_remote_member_repo.list_instances_with_roles(
                        space_id, _WRITER_ROLE_VALUES
                    )
                )
            if iid not in writers:
                out.add(iid)
        return frozenset(out)

    async def space_member_version(self, instance_id: str) -> int:
        """The protocol version of a space member household, which may be
        mesh-only: its ``remote_instances`` row's, else the version claim it
        made over the mesh, else ``0`` (unknown — fail closed). The judge
        behind :meth:`space_member_supports`; a §25.6 session shape records
        it so a household that upgrades gets one full stream."""
        if not instance_id:
            return 0
        try:
            peer = await self._federation_repo.get_instance(instance_id)
        except Exception:  # pragma: no cover — defensive
            log.debug(
                "FederationService.space_member_version: fail-soft error ignored",
                exc_info=True,
            )
            return 0
        if peer is not None:
            return int(peer.proto_version)
        try:
            claim = await self._federation_repo.get_space_member_version(instance_id)
        except Exception:  # pragma: no cover — defensive
            log.debug(
                "FederationService.space_member_version: fail-soft error ignored",
                exc_info=True,
            )
            return 0
        return int(claim[0]) if claim is not None else 0

    async def mesh_member_identity_pk(self, instance_id: str) -> bytes | None:
        """The identity key a mesh-only member household claimed, or
        ``None``. Only for a household we hold no ``remote_instances`` row
        for (a paired one's key is the pinned one —
        :meth:`peer_identity_public_key`), and re-checked on read: the key
        must derive to ``instance_id`` (§4.1.2)."""
        if not instance_id:
            return None
        try:
            if await self._federation_repo.get_instance(instance_id) is not None:
                return None
            claim = await self._federation_repo.get_space_member_version(instance_id)
        except Exception:  # pragma: no cover — defensive
            log.debug(
                "FederationService.mesh_member_identity_pk: fail-soft error ignored",
                exc_info=True,
            )
            return None
        if claim is None or not claim[1]:
            return None
        try:
            pk = bytes.fromhex(claim[1])
            if derive_instance_id(pk) != instance_id:
                return None
        except ValueError:
            return None
        return pk

    async def record_mesh_member_claim(
        self, event: FederationEvent, *, notify: bool = True
    ) -> bool:
        """Record the version + identity-key claim a mesh-only member
        household made in ``event`` (:mod:`~socialhome.federation
        .mesh_member_claim`). ``True`` when recorded.

        Accepted only when all of these hold — anything else is ignored:

        * the event was unwrapped from ``SPACE_ROUTED`` (``routed_path``):
          the routed handler verified the v_31 origin signature over the
          sealed ciphertext before dispatch, so the payload was written by
          ``from_instance`` and no relay could read or alter it. (With no
          row for the origin, the unsigned legacy window never applies.)
        * we hold NO ``remote_instances`` row for the household — a paired
          one's version comes from its own direct advertisement;
        * the claimed key derives to ``from_instance``;
        * the household already holds a ``space_instances`` row here (a
          claim never creates membership).

        The version is a high-water mark. When it rises (and ``notify``),
        the existing :class:`PeerProtoVersionRaised` catch-up runs, so the
        host re-sends its roster snapshot — carrying the household's writer
        cert, writer key and channel grant — right away. A caller about to
        send that snapshot itself (an accept seats and snapshots) passes
        ``notify=False``.

        Rising also answers the household with OUR claim
        (:meth:`attach_mesh_claim_answer`), whatever ``notify`` says.
        """
        origin = event.from_instance
        if event.routed_path is None or not origin or origin == self._own_instance_id:
            return False
        try:
            if await self._federation_repo.get_instance(origin) is not None:
                return False
        except Exception:  # pragma: no cover — defensive
            log.debug(
                "FederationService.record_mesh_member_claim: fail-soft error ignored",
                exc_info=True,
            )
            return False
        payload = event.payload if isinstance(event.payload, dict) else {}
        claim = parse_mesh_member_claim(payload, instance_id=origin)
        if claim is None:
            if (
                MESH_CLAIM_VERSION_FIELD in payload
                or MESH_CLAIM_IDENTITY_PK_FIELD in payload
            ):
                log.warning(
                    "mesh member claim from %s refused: malformed, or its key "
                    "does not derive to the sender",
                    origin,
                )
            return False
        previous = await self._federation_repo.record_space_member_version(
            origin, claim.proto_version, claim.identity_pk.hex()
        )
        if previous is None:
            log.info(
                "mesh member claim from %s ignored: not a member household of "
                "any space here",
                origin,
            )
            return False
        if claim.proto_version > previous:
            log.info(
                "mesh member %s: proto_version %d -> %d (mesh claim)",
                origin,
                previous,
                claim.proto_version,
            )
            if notify:
                await self._bus.publish(
                    PeerProtoVersionRaised(
                        instance_id=origin,
                        old_version=previous,
                        new_version=claim.proto_version,
                    )
                )
            # The claimant holds no row for us either: answer with our own
            # claim, or its version-gated space broadcasts keep skipping us
            # (a reaction, a bazaar listing). Only on a rise, so two
            # households answering each other stop after one exchange.
            self._spawn_mesh_claim_answer(origin)
        elif claim.proto_version < previous:
            log.warning(
                "mesh member %s: claimed proto_version %d below its high-water "
                "mark %d — kept at %d",
                origin,
                claim.proto_version,
                previous,
                previous,
            )
        return True

    def _spawn_sync_stream(
        self, stream: Callable[[], Coroutine[Any, Any, None]], *, name: str
    ) -> None:
        """Run one §25.6 stream we serve as a tracked task: it outlives the
        handler that started it (a stream takes minutes), and :meth:`stop`
        cancels and awaits it before the database closes. None starts once
        stopping — the requester asks again after our restart."""
        if self._stopping:
            return
        task: asyncio.Task[None] = asyncio.create_task(stream(), name=name)
        self._sync_stream_tasks.add(task)
        task.add_done_callback(self._sync_stream_tasks.discard)

    def _spawn_mesh_claim_answer(self, instance_id: str) -> None:
        """Answer *instance_id*'s claim in a tracked task: the answer is a
        send over the mesh and must not hold up the inbound event that
        carried the claim. :meth:`stop` ends the ones still on their way."""
        if self._mesh_claim_answer is None or self._stopping:
            return
        task = asyncio.create_task(
            self._answer_mesh_claim(instance_id), name="mesh-claim-answer"
        )
        self._mesh_claim_answer_tasks.add(task)
        task.add_done_callback(self._mesh_claim_answer_tasks.discard)

    async def drain_mesh_claim_answers(self) -> None:
        """Wait until every answer started so far is done (tests)."""
        await wait_tasks_done(lambda: self._mesh_claim_answer_tasks)

    async def _answer_mesh_claim(self, instance_id: str) -> None:
        """Tell *instance_id* our version over the mesh. Never raises: a
        failed answer is retried by the scheduler's mesh sweep."""
        if self._mesh_claim_answer is None:
            return
        try:
            await self._mesh_claim_answer(instance_id)
        except Exception:
            log.warning(
                "mesh member %s: answering its version claim failed",
                instance_id,
                exc_info=True,
            )

    async def is_space_session_peer(self, instance_id: str) -> bool:
        """``True`` iff ``instance_id`` is a household seated from an invite
        link (``InstanceSource.SPACE_SESSION``) — relay-only, no direct-sync
        signalling either way."""
        try:
            peer = await self._federation_repo.get_instance(instance_id)
        except Exception:  # pragma: no cover — defensive
            log.debug(
                "FederationService.is_space_session_peer: fail-soft error ignored",
                exc_info=True,
            )
            return False
        return peer is not None and peer.source is InstanceSource.SPACE_SESSION

    async def is_confirmed_peer(self, instance_id: str) -> bool:
        """``True`` iff ``instance_id`` is a CONFIRMED peer we've paired with.

        Reads the peer's ``remote_instances.status`` and checks it equals
        :data:`PairingStatus.CONFIRMED`. An unknown / unpaired / pending /
        unpairing peer reads as not-confirmed. Used by inbound handlers to
        refuse to serve sensitive replies to a peer we haven't actually
        confirmed (the §24.11 pipeline authenticates the *sender*, not that
        we trust them — a peer mid-pairing or merely known is still gated).

        Fail-soft: an empty id or a repo error yields ``False`` (treat as
        not-confirmed) so a caller can drop the request rather than crash.
        """
        if not instance_id:
            return False
        try:
            peer = await self._federation_repo.get_instance(instance_id)
        except Exception:  # pragma: no cover — defensive
            log.debug(
                "FederationService.is_confirmed_peer: fail-soft error ignored",
                exc_info=True,
            )
            return False
        if peer is None:
            return False
        return peer.status is PairingStatus.CONFIRMED

    @property
    def own_identity_seed(self) -> bytes:
        return self._own_identity_seed

    @property
    def own_identity_pk(self) -> bytes:
        return self._own_identity_pk

    # ─── Lifecycle ────────────────────────────────────────────────────────

    async def claim_routed(self, origin: str, route_id: str) -> bool:
        """v_98, the replay fix — whether the forward leg *route_id* (random,
        origin-signed) from *origin* (the authenticated ``path[0]``) is new
        to us: claimed through :meth:`note_replay_id` in its reserved
        namespace (an envelope ``msg_id`` there is refused at parse), durable
        over a restart for the relay window. ``True`` the first time only.

        v_99: keyed per origin (``routed:<origin>:<route_id>``), so a
        household that learned a route id as a relay cannot pre-claim it
        with a SPACE_ROUTED of its own."""
        # TRIPWIRE (v_99): a route taken before the upgrade restart sits
        # under the legacy key ``routed:<route_id>`` — honoured read-only
        # (never written again, or a pre-claim would return); it blocks a
        # route id and a retransmit's retry_of alike. Drop this read 25 h
        # (REPLAY_CACHE_WINDOW) after v_99 ships, with its tests
        # test_v99_a_legacy_claim_is_honoured_read_only and
        # test_v99_a_legacy_claim_also_blocks_a_retransmit_naming_it
        # (tests/federation/test_federation_service_handlers.py).
        if self._replay_cache.contains(f"{ROUTED_REPLAY_PREFIX}{route_id}"):
            return False
        return not await self.note_replay_id(
            f"{ROUTED_REPLAY_PREFIX}{origin}:{route_id}"
        )

    async def warm_replay_cache(self) -> None:
        """Load recent replay-cache entries from the DB into memory.

        Call this once at startup so the in-memory cache is populated before
        any inbound requests are handled.
        """
        entries = await self._federation_repo.load_replay_cache(
            within_hours=int(REPLAY_CACHE_WINDOW.total_seconds() // 3600),
        )
        self._replay_cache.load(entries)

    async def note_replay_id(self, msg_id: str) -> bool:
        """Check-and-insert one id against the shared replay cache.

        Returns ``True`` if this id was already seen inside the window
        (i.e. the caller is looking at a replay and must drop it), and
        records it otherwise. Backed by the same
        :class:`~socialhome.crypto.ReplayCache` and the same durable
        ``federation_replay_cache`` table the §24.11 pipeline uses, so a
        restart cannot re-open a window — see
        :func:`~socialhome.federation.inbound_validator.make_check_replay`
        and ``make_persist_replay``.

        Callers outside the pipeline namespace their ids (e.g.
        ``"invite-bootstrap:<nonce>"``) so they can never collide with
        an envelope ``msg_id``.
        """
        if not msg_id.startswith(RESERVED_REPLAY_PREFIXES):
            # An envelope id can never collide with one of these (refused
            # at parse); any other key could.
            raise ValueError("replay id outside the reserved namespaces")
        if self._replay_cache.seen(msg_id, now=datetime.now(UTC)):
            return True
        await self._federation_repo.insert_replay_id(msg_id)
        return False

    # ─── HTTP client helper ───────────────────────────────────────────────

    def attach_session(self, session: aiohttp.ClientSession) -> None:
        """Provide the shared aiohttp session after construction.

        Called from ``app._on_startup`` once the app-wide session has
        been created. Tests may inject a session via the ``http_client``
        constructor kwarg instead.
        """
        if self._http_client is None:
            self._http_client = session

    async def _get_http_client(self):
        """Return the wired aiohttp session.

        Retained as a callable so the ``FederationTransport`` inbox
        strategy can defer client resolution to delivery time.
        """
        if self._http_client is None:
            raise RuntimeError(
                "FederationService used before attach_session — "
                "no aiohttp client wired",
            )
        return self._http_client

    # ─── Outbound ─────────────────────────────────────────────────────────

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
    ) -> DeliveryResult:
        """Encrypt, sign, and deliver a federation event to a peer.

        ``outbox_key`` makes the send latest-only per (peer, key) like the
        state events of :func:`supersede_key` — for a sender whose key can't
        be read off the payload (v_67: a routed reaction's reactor is sealed
        inside it). Local only, never on the wire.

        ``row_key`` only labels the outbox row a failed send leaves (a relay
        leg's :func:`~socialhome.domain.federation_retention.relayed_route_key`,
        evicted first at the per-peer cap) — no latest-only state: nothing
        is claimed for the live send and nothing superseded when it lands.
        Ignored when the send has a state key of its own.

        ``queue=False`` — a failed send is not put in the outbox: it is
        reported :data:`DELIVERY_ERROR_DROPPED` and the caller retries on its
        own terms (the first leg of a mesh route sealed to a short-lived key,
        :meth:`send_with_mesh_fallback`). Back-pressure (a 429 / relay
        throttle) still queues as ever: the peer is up and takes it shortly.
        So does a seat with rows queued before it (``_must_queue_behind``) —
        never a mesh hop (seats are no mesh nodes).

        Steps (§24.11 §1-§8):

        1. Look up ``RemoteInstance`` by ``to_instance_id``.
        2. Decrypt ``key_self_to_remote`` via ``KeyManager``.
        3. Encrypt the payload JSON with AES-256-GCM.
        4. Build ``FederationEnvelope``.
        5. Sign the serialised envelope with ``own_identity_seed``.
        6. POST to ``remote_inbox_url``.
        7. On success: ``mark_reachable``, return ``DeliveryResult(ok=True)``.
        8. On failure: ``mark_unreachable``, enqueue to outbox, return
           ``DeliveryResult(ok=False)``.
        """
        instance = await self._federation_repo.get_instance(to_instance_id)
        if instance is None and is_one_hop(
            payload if event_type is FederationEventType.SPACE_ROUTED else None,
            origin=self._own_instance_id,
            target=to_instance_id,
        ):
            return await self._send_one_hop(to_instance_id, payload, space_id)
        if instance is None:
            # A household being unpaired (its tombstone holds our queued
            # UNPAIR) or just unpaired (either side tore it down) is not
            # "unknown": a send already in flight racing that deliberate act
            # is expected, and nothing but the UNPAIR may reach it. A truly
            # unknown id stays a WARNING — a caller sending to a household
            # it never had a direct path to.
            unpaired = self._unpaired_recently(to_instance_id) or (
                await self._federation_repo.get_instance(
                    to_instance_id, include_unpairing=True
                )
                is not None
            )
            log.log(
                logging.INFO if unpaired else logging.WARNING,
                "send_event: %s %s — %s not sent",
                "unpaired" if unpaired else "unknown instance",
                to_instance_id,
                event_type.value,
            )
            return DeliveryResult(
                instance_id=to_instance_id,
                ok=False,
                error="unknown_instance",
            )
        async with self._seat_turn(instance, event_type):
            return await self._send_live(
                instance,
                event_type=event_type,
                payload=payload,
                space_id=space_id,
                outbox_key=outbox_key,
                row_key=row_key,
                queue=queue,
            )

    async def _holds_row(self, instance_id: str) -> bool:
        """Whether we hold any ``remote_instances`` row for *instance_id* —
        a pairing, a seat, or a tombstone being unpaired. ``False``: a
        member household reached only over the mesh (v_98), the one case
        the direct-link-without-a-row paths serve."""
        return (
            await self._federation_repo.get_instance(
                instance_id, include_unpairing=True
            )
            is not None
        )

    async def _send_one_hop(
        self, to_instance_id: str, payload: dict, space_id: str | None
    ) -> DeliveryResult:
        """v_98 — a one-hop ``SPACE_ROUTED`` envelope to a member household
        we hold no row for, over our direct link to it (the only carrier a
        rowless household has besides the mesh). Never queued: the caller
        (:meth:`send_with_mesh_fallback`) takes the mesh route instead."""
        if (
            self._transport is not None
            and not await self._holds_row(to_instance_id)
            and await self._transport.send_frame(
                to_instance_id,
                one_hop_frame(
                    from_instance=self._own_instance_id,
                    to_instance=to_instance_id,
                    payload=payload,
                    space_id=space_id,
                ),
            )
        ):
            self.touch_seat_link(to_instance_id)
            return DeliveryResult(instance_id=to_instance_id, ok=True, via="rtc")
        return DeliveryResult(
            instance_id=to_instance_id, ok=False, error=DELIVERY_ERROR_NO_DIRECT_LINK
        )

    async def send_link_signal(
        self, to_instance_id: str, event_type: FederationEventType, payload: dict
    ) -> DeliveryResult:
        """One RTC signal (offer / answer / ICE) of a direct link: a
        household we hold a row for gets it as any event; one we hold none
        for (v_98, a member reached only over the mesh) as a routed inner —
        sealed to it and origin-signed, which is what authenticates the
        SDP's DTLS fingerprints end to end."""
        if not await self._holds_row(to_instance_id):
            # Sent from inside the handler of the signal before it (an
            # ANSWER to an OFFER) that reached us over a neighbour's
            # DataChannel — and the route this may have to discover is
            # answered on that same channel. What is left of that handler
            # is this send and its handshake's own bookkeeping, so it hands
            # the channel's turn back (:mod:`.inbound_turn`). Any link signal
            # sent from a handler's own task yields (an OFFER of a handshake
            # restart too): keep ``open_direct_link`` out of inbound
            # handlers' own tasks.
            yield_inbound_turn()
            return await self.send_with_mesh_fallback(
                to_instance_id=to_instance_id,
                event_type=event_type,
                payload=payload,
            )
        return await self.send_event(
            to_instance_id=to_instance_id, event_type=event_type, payload=payload
        )

    async def _send_live(
        self,
        instance: RemoteInstance,
        *,
        event_type: FederationEventType,
        payload: dict,
        space_id: str | None,
        outbox_key: str | None,
        row_key: str | None = None,
        queue: bool = True,
    ) -> DeliveryResult:
        """:meth:`send_event` past the lookup: live, or queued on failure
        (or behind a seat's pending row). ``queue`` / ``row_key``: see
        :meth:`send_event`."""
        to_instance_id = instance.id
        # §4.4.7 latest-only state (online status, a pin on a space map):
        # at most one queued row per person (and space) for this peer.
        # A moment's delete is keyed by who signed it, so the outbox can cap
        # how many it keeps 30 days per relayed origin (adversarial review F2).
        state_key = outbox_key or self._state_key(event_type, space_id, payload)
        if await self._must_queue_behind(instance, event_type):
            return await self._queue_behind(
                to_instance_id,
                event_type=event_type,
                payload=payload,
                space_id=space_id,
                state_key=state_key,
                row_key=row_key,
            )

        envelope_dict = self._seal_envelope(
            instance,
            event_type=event_type,
            payload=payload,
            space_id=space_id,
        )
        if envelope_dict is None:
            return DeliveryResult(
                instance_id=to_instance_id,
                ok=False,
                error="key_decrypt_error",
            )
        msg_id = envelope_dict["msg_id"]
        state_ticket = self._claim_state_send(to_instance_id, state_key)

        # Dispatch the envelope. When a FederationTransport facade is
        # attached, it decides between WebRTC DataChannel (§24.12.5
        # primary) and HTTPS inbox (fallback). Without the facade we
        # run the legacy inline HTTPS-inbox path — still used by federation-
        # level tests that don't construct the facade.
        # Previous reachability state — used to fire ConnectionReachable
        # on the unreachable → reachable transition only (no noise on every
        # successful send).
        was_unreachable = instance.unreachable_since is not None

        status_code: int | None = None
        transport_error: str | None = None
        if self._transport is not None:
            # v_87 — too large for a JSON envelope on the GFS relay: one
            # binary relay frame instead. ``None``: the ordinary send.
            result = await self.relay_event_frame(
                instance,
                envelope_dict,
                event_type=event_type,
                payload_json=lambda: _dumps(payload),
                space_id=space_id,
            )
            if result is None:
                result = await self._transport.send(
                    instance=instance,
                    envelope_dict=envelope_dict,
                )
            if result.ok:
                # Reachability is only provable by DELIVERY. The
                # connection-server relay answers a uniform 202 to every
                # well-formed envelope — offline recipient, unknown
                # recipient, recipient that is not even a client of that
                # server — because any other answer would be a presence
                # oracle. Marking the peer reachable on that 202 turned
                # the SPA's dot green for a household that had not
                # received a byte, and fired ConnectionReachable
                # (which wakes resyncs) on nothing at all. A relay
                # ``ok`` is an ACCEPTANCE; leave the reachability state
                # exactly as it was and let a real inbound envelope from
                # that household be what proves it is there.
                if result.via == "gfs_relay":
                    self.note_relay_accepted(to_instance_id)
                else:
                    await self._federation_repo.mark_reachable(to_instance_id)
                    if was_unreachable:
                        await self._bus.publish(
                            ConnectionReachable(instance_id=to_instance_id),
                        )
                await self._settle_delivered_state(
                    to_instance_id, state_key, state_ticket
                )
                return DeliveryResult(
                    instance_id=to_instance_id,
                    ok=True,
                    status_code=result.status_code,
                    # Carries the relay's "accepted", not "delivered" —
                    # see :class:`DeliveryResult.via`.
                    via=result.via,
                )
            status_code = result.status_code
            transport_error = result.error
        else:
            try:
                client = await self._get_http_client()
                async with post_to_peer(
                    client,
                    instance.remote_inbox_url,
                    json=envelope_dict,
                    timeout=_aiohttp_timeout(10),
                ) as resp:
                    status_code = resp.status
                    if 200 <= status_code < 300:
                        await self._federation_repo.mark_reachable(to_instance_id)
                        if was_unreachable:
                            await self._bus.publish(
                                ConnectionReachable(instance_id=to_instance_id),
                            )
                        await self._settle_delivered_state(
                            to_instance_id, state_key, state_ticket
                        )
                        return DeliveryResult(
                            instance_id=to_instance_id,
                            ok=True,
                            status_code=status_code,
                        )
                    log.warning(
                        "send_event: peer %s returned HTTP %d",
                        to_instance_id,
                        status_code,
                    )
            except Exception as exc:
                log.warning(
                    "send_event: transport error to %s: %s",
                    to_instance_id,
                    exc,
                    exc_info=True,
                )
                status_code = None

        if transport_error == DELIVERY_ERROR_RELAY_TOO_LARGE:
            # Deterministic refusal: the frame is bigger than the relay's
            # body cap and will be on every future attempt too. Neither
            # marking the peer unreachable (it is our frame that is
            # wrong, not their household) nor queueing it (five retries
            # to re-derive the same arithmetic) is honest — the relay
            # transport already logged the WARNING naming the peer, the
            # event type and the size.
            self._settle_state_send(to_instance_id, state_key, state_ticket)
            return DeliveryResult(
                instance_id=to_instance_id,
                ok=False,
                status_code=status_code if isinstance(status_code, int) else None,
                error=DELIVERY_ERROR_RELAY_TOO_LARGE,
                via="gfs_relay",
            )

        if event_type in BEST_EFFORT:
            # N2: a trickled ICE candidate — dropped, never queued, never
            # marks the household unreachable.
            self._settle_state_send(to_instance_id, state_key, state_ticket)
            return DeliveryResult(
                instance_id=to_instance_id,
                ok=False,
                status_code=status_code if isinstance(status_code, int) else None,
                error=DELIVERY_ERROR_DROPPED,
            )
        # Delivery failed — mark and enqueue for retry.
        if transport_error != DELIVERY_ERROR_RELAY_THROTTLED and status_code != 429:
            # A 429 — from the relay or from the peer's own inbox — is
            # back-pressure on US, not evidence about the peer: whoever
            # answered is up and the blob is fine. Flipping the household
            # to unreachable on it (and firing ConnectionUnreachable at the
            # SPA) would paint a red dot for a household that is perfectly
            # fine, on a busy minute. The envelope is still queued below.
            await self._federation_repo.mark_unreachable(to_instance_id)
            if not was_unreachable:
                # reachable → unreachable edge only (mirrors the reachable
                # publish above) so the SPA flips the dot red live.
                await self._bus.publish(
                    ConnectionUnreachable(instance_id=to_instance_id),
                )
        if not queue and not (
            transport_error == DELIVERY_ERROR_RELAY_THROTTLED or status_code == 429
        ):
            # The caller retries on its own terms (a mesh route's first leg:
            # a copy queued here would outlive the key it is sealed to, and
            # land after the sends the caller re-routed meanwhile).
            self._settle_state_send(to_instance_id, state_key, state_ticket)
            return DeliveryResult(
                instance_id=to_instance_id,
                ok=False,
                status_code=status_code if isinstance(status_code, int) else None,
                error=DELIVERY_ERROR_DROPPED,
            )
        if not self._settle_state_send(to_instance_id, state_key, state_ticket):
            # A newer send of this same state is under way: it delivers or
            # queues the current state — this older one, queued, would only
            # land after it and roll the peer back.
            return DeliveryResult(
                instance_id=to_instance_id,
                ok=False,
                status_code=status_code if isinstance(status_code, int) else None,
                error=DELIVERY_ERROR_SUPERSEDED,
            )
        # Migration 0145: the payload is stored ONCE (KEK-wrapped) for every
        # recipient this send fails to reach; the row only references it and
        # is sealed for this peer when it is sent.
        try:
            queued = await self._outbox_repo.enqueue(
                instance_id=to_instance_id,
                event_type=event_type,
                payload_json="",
                msg_id=msg_id,
                supersede_key=state_key or row_key,
                payload_ref=self._outbox_payload(event_type, space_id, payload),
            )
        except RelayedRowDropped:
            return self._relayed_row_dropped(to_instance_id, event_type)
        if queued is None:
            # The pairing ended while this send was in flight (an unpair
            # purged the peer between our lookup and here) — nothing was
            # queued, so do not report it as queued.
            return DeliveryResult(
                instance_id=to_instance_id,
                ok=False,
                status_code=status_code if isinstance(status_code, int) else None,
                error="unknown_instance",
            )
        self._queued_for_space(space_id)
        if transport_error == DELIVERY_ERROR_RELAY_THROTTLED:
            # Queued like any other failure — a throttle must never cost
            # an event — but reported as the waitable window it is, so a
            # caller with its own retry loop (the space-sync provider)
            # sleeps and re-ships instead of abandoning the stream.
            return DeliveryResult(
                instance_id=to_instance_id,
                ok=False,
                status_code=status_code if isinstance(status_code, int) else None,
                error=DELIVERY_ERROR_RELAY_THROTTLED,
                via="gfs_relay",
                retry_after_s=RELAY_THROTTLE_COOLDOWN_S,
            )
        return DeliveryResult(
            instance_id=to_instance_id,
            ok=False,
            status_code=status_code if isinstance(status_code, int) else None,
            error=DELIVERY_ERROR_QUEUED,
        )

    @asynccontextmanager
    async def _seat_turn(
        self, instance: RemoteInstance, event_type: FederationEventType
    ) -> AsyncIterator[None]:
        """Serialise live :data:`MULTI_EVENT_TYPES` sends to one
        ``space_session`` seat around "check pending row → live send →
        queue on failure": a send that starts while another is still in
        flight (a slow GFS) waits for it, then finds its queued row and
        queues behind it — never overtakes it. Every other send passes."""
        if (
            event_type not in MULTI_EVENT_TYPES
            or instance.source is not InstanceSource.SPACE_SESSION
        ):
            yield
            return
        turn = self._seat_send_locks.get(instance.id)
        if turn is None:
            turn = self._seat_send_locks[instance.id] = _SeatTurn()
        turn.users += 1
        try:
            async with turn.lock:
                yield
        finally:
            turn.users -= 1
            if turn.users == 0:
                del self._seat_send_locks[instance.id]

    async def _must_queue_behind(
        self, instance: RemoteInstance, event_type: FederationEventType
    ) -> bool:
        """The live half of the outbox ordering gate
        (:meth:`~socialhome.repositories.outbox_repo.SqliteOutboxRepo.list_due`):
        a :data:`MULTI_EVENT_TYPES` event to a ``space_session`` seat that
        still has any pending, unexpired outbox row would overtake it. One
        indexed read, only for such an event to a seat."""
        return (
            event_type in MULTI_EVENT_TYPES
            and instance.source is InstanceSource.SPACE_SESSION
            and await self._outbox_repo.has_pending_row(instance.id)
        )

    async def queue_relayed(
        self,
        to_instance_id: str,
        *,
        event_type: FederationEventType,
        payload: dict,
        space_id: str | None,
        row_key: str | None,
    ) -> bool:
        """Hand a relay's forward (F5: past its in-memory budget, or left
        at stop) to the outbox as a payload-ref row — sealed only when it
        goes, like a failed live send, so a large leg to a GFS-seated hop
        still leaves as a binary frame and a session-key change meanwhile
        costs nothing. ``row_key`` is the leg's own
        :func:`~socialhome.domain.federation_retention.relayed_route_key`
        (the one its live send's failure queues under, so a leg queued
        both ways keeps one row): the per-peer cap evicts it before any
        row of our own. ``None`` for a leg that is not pure transit — the
        ordinary row. ``False`` when the hop holds no (live) row or the
        outbox refused the row."""
        if await self._federation_repo.get_instance(to_instance_id) is None:
            return False
        try:
            row_id = await self._outbox_repo.enqueue(
                instance_id=to_instance_id,
                event_type=event_type,
                payload_json="",
                supersede_key=row_key,
                payload_ref=self._outbox_payload(event_type, space_id, payload),
            )
        except RelayedRowDropped:
            return False
        if row_id is None:
            return False
        if self._outbox_wake is not None:
            self._outbox_wake()
        return True

    async def _queue_behind(
        self,
        to_instance_id: str,
        *,
        event_type: FederationEventType,
        payload: dict,
        space_id: str | None,
        state_key: str | None,
        row_key: str | None = None,
    ) -> DeliveryResult:
        """Queue a live send :meth:`_must_queue_behind` holds to the outbox,
        due now: the outbox's ordering gate hands it out only once every
        older row of the seat is gone. ``row_key``: see :meth:`send_event`."""
        self._settle_state_send(
            to_instance_id,
            state_key,
            self._claim_state_send(to_instance_id, state_key),
        )
        try:
            row_id = await self._outbox_repo.enqueue(
                instance_id=to_instance_id,
                event_type=event_type,
                payload_json="",
                supersede_key=state_key or row_key,
                payload_ref=self._outbox_payload(event_type, space_id, payload),
            )
        except RelayedRowDropped:
            return self._relayed_row_dropped(to_instance_id, event_type)
        if row_id is None:
            return DeliveryResult(
                instance_id=to_instance_id, ok=False, error="unknown_instance"
            )
        self._queued_for_space(space_id)
        log.info(
            "fed send: %s for %s queued behind its pending outbox row(s)",
            event_type.value,
            to_instance_id,
        )
        if self._outbox_wake is not None:
            self._outbox_wake()
        return DeliveryResult(
            instance_id=to_instance_id,
            ok=False,
            error=DELIVERY_ERROR_QUEUED,
            via="gfs_relay",
            held_in_order=True,
        )

    async def relay_event_frames_ok(
        self,
        instance: RemoteInstance,
        *,
        event_type: FederationEventType | None = None,
        space_id: str | None = None,
    ) -> bool:
        """Whether an event too large for a JSON relay envelope can go to
        *instance* — a household reached only through a GFS — as one binary
        relay frame (v_87): the peer is at
        :data:`FederationCapability.MIN_FOR_RELAY_MEDIA` and the GFS
        that reaches it (its mailbox's, else its ``relay_via``) proved
        ``envelope_media``. Otherwise the large event is refused at the
        sender, as before v_87."""
        return (
            self._transport is not None
            and instance.source is InstanceSource.SPACE_SESSION
            and instance.status is PairingStatus.CONFIRMED
            and await self.peer_supports(
                instance.id,
                min_version=FederationCapability.MIN_FOR_RELAY_MEDIA,
            )
            and await self._transport.relay_frame_ready(
                instance,
                event_type=event_type.value if event_type is not None else "",
                space_id=space_id,
            )
        )

    async def large_event_reaches(
        self, instance_id: str, *, space_id: str | None = None
    ) -> bool:
        """Whether a space event too large for a JSON relay envelope can
        reach *instance_id* at all — for a local action to check BEFORE it
        stores anything, so a large item that could never leave is refused
        instead of shown as delivered. Only a household reached solely
        through a GFS can fail this (:meth:`relay_event_frames_ok`); every
        other path carries large events as ever."""
        instance = await self._federation_repo.get_instance(instance_id)
        if instance is None or instance.source is not InstanceSource.SPACE_SESSION:
            return True
        return await self.relay_event_frames_ok(instance, space_id=space_id)

    async def relay_event_frame(
        self,
        instance: RemoteInstance,
        envelope_dict: dict,
        *,
        event_type: FederationEventType,
        payload_json: Callable[[], str],
        space_id: str | None,
    ):
        """v_87 — the ONE rule for a large event toward a household behind
        a GFS: when *envelope_dict* (the sealed JSON envelope of this send)
        does not fit a JSON envelope on the relay and *instance* is reached
        only through a GFS, the event goes as one binary relay frame — the
        v_87 frame, the same event type, signature scheme, session-key
        encryption and ``msg_id``; ``payload_json()`` (read only once the
        rule applies) as the frame's bytes.

        Returns the transport's result (``ok`` = the relay accepted it;
        ``relay_too_large`` when not even a frame can carry it — refused
        here, logged, never sent), or ``None`` when the rule does not apply
        and the caller sends the JSON envelope: it fits, the peer is not
        behind a GFS, or the peer / its GFS takes no event frames (the JSON
        relay leg then refuses the envelope with its WARNING, as before
        v_87). Used by the live send and the outbox alike."""
        if (
            self._transport is None
            or instance.source is not InstanceSource.SPACE_SESSION
            or relay_envelope_fits(envelope_dict)
            or not await self.relay_event_frames_ok(
                instance, event_type=event_type, space_id=space_id
            )
        ):
            return None
        try:
            session_key = self._key_manager.decrypt(instance.key_self_to_remote)
        except Exception:
            log.warning(
                "send_event: failed to decrypt session key for %s",
                instance.id,
                exc_info=True,
            )
            return None
        # A sync chunk rides with its record's ciphertext raw and may fill
        # the frame, and so may a routed wrapper (its sealed inner raw);
        # anything else must also fit the sync chunk that heals a lost frame
        # (one bound, derived).
        body_suite, raw_payload = pack_event_body(event_type, payload_json())
        limit = relay_event_payload_limit(event_type)
        if len(raw_payload) > limit:
            log.warning(
                "send_event: a %d-byte %r payload for %s does not fit — a "
                "household behind a GFS takes at most %d bytes of it (one "
                "binary relay frame, and the sync chunk that re-delivers "
                "it); refused, not sent",
                len(raw_payload),
                event_type.value,
                instance.id,
                limit,
            )
            return DeliveryResult(
                instance_id=instance.id,
                ok=False,
                status_code=RELAY_STATUS_TOO_LARGE,
                error=DELIVERY_ERROR_RELAY_TOO_LARGE,
                via="gfs_relay",
            )
        header, sealed = build_media_envelope(
            encoder=self._encoder,
            session_key=session_key,
            from_instance=self._own_instance_id,
            to_instance=instance.id,
            sig_suite=instance.sig_suite or self._encoder.sig_suite,
            event_type=event_type,
            # The signed metadata holds only what binds the bytes and
            # names how they carry the payload.
            payload={EVENT_BODY_SUITE_FIELD: body_suite},
            raw_chunk=raw_payload,
            space_id=space_id,
            msg_id=envelope_dict["msg_id"],
        )
        return await self._transport.send_event_frame(
            instance=instance, header_dict=header, payload_bytes=sealed
        )

    async def send_event_once(
        self,
        *,
        instance: RemoteInstance,
        event_type: FederationEventType,
        payload: dict,
    ) -> DeliveryResult:
        """One attempt to deliver an event to *instance* — a row the caller
        holds, which need no longer be in the repository.

        For the pairing cancel's ``PAIRING_ABORT``: the half-pair is removed
        first (so a cancel that loses a race to a confirm has sent nothing),
        and the abort is then sealed with the keys of the captured row and
        POSTed to its inbox. Unlike :meth:`send_event` there is no outbox
        fallback, no RTC handshake and no reachability bookkeeping — there is
        no row left to retry for or to mark. A peer with no inbox URL is not
        reached at all.
        """
        if not instance.remote_inbox_url:
            return DeliveryResult(
                instance_id=instance.id, ok=False, error="no_inbox_url"
            )
        envelope_dict = self._seal_envelope(
            instance,
            event_type=event_type,
            payload=payload,
            space_id=None,
        )
        if envelope_dict is None:
            return DeliveryResult(
                instance_id=instance.id, ok=False, error="key_decrypt_error"
            )
        try:
            client = await self._get_http_client()
            async with post_to_peer(
                client,
                instance.remote_inbox_url,
                json=envelope_dict,
                timeout=_aiohttp_timeout(10),
            ) as resp:
                status_code = resp.status
        except Exception as exc:
            log.warning(
                "send_event_once: transport error to %s: %s",
                instance.id,
                exc,
                exc_info=True,
            )
            return DeliveryResult(
                instance_id=instance.id, ok=False, error="transport_error"
            )
        return DeliveryResult(
            instance_id=instance.id,
            ok=200 <= status_code < 300,
            status_code=status_code,
        )

    async def send_event_via_gfs(
        self,
        *,
        to_instance_id: str,
        event_type: FederationEventType,
        payload: dict,
        gfs_url: str,
    ) -> DeliveryResult:
        """Seal one event exactly like :meth:`send_event` and hand it to ONE
        named connection server's relay (``gfs_url``, the base URL of one of
        our own ``gfs_connections``).

        The narrow path shared-GFS route discovery needs: a probe must cross
        exactly the server it tests. Best-effort by design — no outbox
        enqueue (a probe re-sent hours later through another path would
        prove nothing), no reachability change either way (a relay ``202``
        is acceptance, not delivery; a refusal says nothing about the peer),
        and no :meth:`note_relay_accepted` (a uniform ``202`` per probe
        would flip a direct peer to "relay only").
        """
        instance = await self._federation_repo.get_instance(to_instance_id)
        if instance is None:
            return DeliveryResult(
                instance_id=to_instance_id,
                ok=False,
                error="unknown_instance",
            )
        if self._transport is None:
            return DeliveryResult(
                instance_id=to_instance_id,
                ok=False,
                error="gfs_relay_unavailable",
                via="gfs_relay",
            )
        envelope_dict = self._seal_envelope(
            instance,
            event_type=event_type,
            payload=payload,
            space_id=None,
        )
        if envelope_dict is None:
            return DeliveryResult(
                instance_id=to_instance_id,
                ok=False,
                error="key_decrypt_error",
            )
        result = await self._transport.send_via_gfs_url(
            instance=instance,
            envelope_dict=envelope_dict,
            gfs_url=gfs_url,
        )
        # No ``note_relay_accepted``: every GFS answers 202 to every probe
        # (uniform, by design), so recording it would mark a healthy direct
        # peer "relay only" after each discovery round. Probes are not
        # traffic the operator needs to see.
        return DeliveryResult(
            instance_id=to_instance_id,
            ok=result.ok,
            status_code=result.status_code,
            error=result.error,
            via="gfs_relay",
        )

    def _seal_envelope(
        self,
        instance: RemoteInstance,
        *,
        event_type: FederationEventType,
        payload: dict,
        space_id: str | None,
        msg_id: str | None = None,
    ) -> dict | None:
        """Encrypt ``payload`` for *instance* and sign the envelope.

        ``msg_id`` defaults to a fresh one; an outbox row sealed for its
        peer passes its own id, so the receiver's replay cache keys on the
        row across every attempt.

        Returns the signed envelope dict, or ``None`` when the stored
        session key cannot be unwrapped (logged; nothing can be sealed).
        """
        return self._seal_payload_json(
            instance,
            event_type=event_type,
            payload_json=_dumps(payload),
            space_id=space_id,
            msg_id=msg_id,
        )

    def _seal_payload_json(
        self,
        instance: RemoteInstance,
        *,
        event_type: FederationEventType,
        payload_json: str,
        space_id: str | None,
        msg_id: str | None,
    ) -> dict | None:
        """:meth:`_seal_envelope` over payload bytes already serialised."""
        # Decrypt the directional session key (stored KEK-encrypted).
        try:
            session_key = self._key_manager.decrypt(instance.key_self_to_remote)
        except Exception as exc:
            # §Audit #12: don't surface the underlying crypto exception
            # text at error level — that leaks detail useful to a key-
            # tampering attacker and the operator can see the full
            # traceback at debug. Fixed-string warn is enough.
            log.warning(
                "send_event: failed to decrypt session key for %s",
                instance.id,
                exc_info=True,
            )
            log.debug(
                "send_event: key decrypt error detail for %s: %s",
                instance.id,
                exc,
            )
            return None

        # Encrypt the payload.
        encrypted_payload = self._encrypt_payload(payload_json, session_key)

        # Build the envelope. The per-peer sig_suite (negotiated at
        # pairing time) decides which algorithms sign this envelope.
        effective_suite = instance.sig_suite or self._encoder.sig_suite
        envelope_dict: dict = {
            "msg_id": msg_id or str(uuid.uuid4()),
            "event_type": event_type.value,
            "from_instance": self._own_instance_id,
            "to_instance": instance.id,
            "timestamp": datetime.now(UTC).isoformat(),
            "encrypted_payload": encrypted_payload,
            "space_id": space_id,
            "proto_version": 1,
            "sig_suite": effective_suite,
        }
        # Signatures cover everything except the ``signatures`` field itself.
        envelope_bytes = _dumps(envelope_dict).encode("utf-8")
        envelope_dict["signatures"] = self._encoder.sign_envelope_all(
            envelope_bytes,
            suite=effective_suite,
        )
        return envelope_dict

    def _outbox_payload(
        self,
        event_type: FederationEventType,
        space_id: str | None,
        payload: dict,
        *,
        msg_id: str | None = None,
    ) -> OutboxPayload:
        """The stored form of *payload* for the outbox (migration 0145).

        ``id`` is an HMAC over (event type, space, payload bytes) under the
        per-process :attr:`_outbox_payload_key`, so every failed recipient
        of one broadcast references ONE row; the payload is wrapped under the
        local KEK with that id as associated data, so the database never
        holds it in the clear and a row's ciphertext cannot be swapped into
        another (:func:`_outbox_payload_ad` binds the event type and space
        too, so a row edited to another event or space does not unwrap).

        With a ``msg_id`` it is a broadcast's multi payload (v_91): a random
        id — one broadcast, one row, never shared with another — and the
        ``msg_id`` every envelope built from it carries."""
        payload_json = _dumps(payload)
        if msg_id is None:
            mac = hmac.new(self._outbox_payload_key, digestmod=hashlib.sha256)
            for part in (event_type.value, space_id or "", payload_json):
                mac.update(part.encode("utf-8"))
                mac.update(b"\x00")
            payload_id = mac.hexdigest()
        else:
            payload_id = uuid.uuid4().hex
        return OutboxPayload(
            id=payload_id,
            event_type=event_type,
            space_id=space_id,
            msg_id=msg_id,
            payload_enc=self._key_manager.encrypt(
                payload_json.encode("utf-8"),
                associated_data=_outbox_payload_ad(payload_id, event_type, space_id),
            ),
        )

    async def _outbox_payload_json(self, payload_id: str) -> tuple[OutboxPayload, str]:
        """The stored payload *payload_id* and its unwrapped JSON.

        Raises :class:`ValueError` when the row is gone or does not unwrap —
        a condition retrying cannot fix."""
        stored = await self._outbox_repo.get_payload(payload_id)
        if stored is None:
            raise ValueError(f"outbox payload {payload_id} is gone")
        return stored, self._unwrap_outbox_payload(stored)

    def _unwrap_outbox_payload(self, stored: OutboxPayload) -> str:
        """*stored*'s payload JSON, unwrapped from the local KEK. Raises
        :class:`ValueError` when it does not unwrap."""
        try:
            raw = self._key_manager.decrypt(
                stored.payload_enc,
                associated_data=_outbox_payload_ad(
                    stored.id, stored.event_type, stored.space_id
                ),
            )
        except Exception as exc:
            raise ValueError(f"outbox payload {stored.id} does not unwrap") from exc
        return raw.decode("utf-8")

    async def undelivered_space_items(
        self, space_id: str, event_type: FederationEventType
    ) -> list[str]:
        """The ids of the *event_type* items of *space_id* this household
        broadcast that NO member household has yet — "Not sent yet" on a
        post (the sync status). Newest first.

        The audience is the one :meth:`broadcast_to_space_members` sends to
        (``list_member_instance_ids`` minus us). An item is undelivered
        only while EVERY household of it still waits for it: a row in our
        outbox (``pending_targets_for_space``; a delivered row is gone, a
        mailbox upload to the GFS delivers the multi payload's rows
        together) or a deferred mesh send. A household that took it at
        once has no row, so the item is sent. With no other member
        household there is nobody to send to: nothing is undelivered. The
        stored payload is unwrapped (local KEK) for the item's ``id``.

        Known gaps (``docs/protocol/sync.md``): a terminal mesh failure (no
        outbox, no deferral) leaves nothing waiting, so the item reads
        sent; a household that joined after the broadcast holds no row yet
        is in the audience, so the item reads sent; on a
        host, members' content it forwards shares the newest-payloads
        window (``pending_targets_for_space``)."""
        audience = {
            iid
            for iid in await self._federation_repo.list_member_instance_ids(space_id)
            if iid and iid != self._own_instance_id
        }
        if not audience:
            return []
        waiting: dict[str, set[str]] = {}
        for stored, households in await self._outbox_repo.pending_targets_for_space(
            space_id, event_type
        ):
            try:
                item_id = _nbjson.loads(self._unwrap_outbox_payload(stored)).get("id")
            except ValueError, AttributeError:
                continue
            if isinstance(item_id, str) and item_id:
                waiting.setdefault(item_id, set()).update(households)
        for iid, queue in self._deferred_mesh_queues.items():
            for deferred in queue:
                item_id = deferred.payload.get("id")
                if (
                    deferred.space_id == space_id
                    and deferred.event_type is event_type
                    and isinstance(item_id, str)
                    and item_id
                ):
                    waiting.setdefault(item_id, set()).add(iid)
        return [item for item, held in waiting.items() if audience <= held]

    async def seal_outbox_entry(
        self, entry: OutboxEntry, instance: RemoteInstance
    ) -> str:
        """Seal a ref row (migration 0145) for its one peer: the stored
        payload, encrypted under *instance*'s session key, in an envelope
        with a fresh timestamp + signature and as ``msg_id`` the multi
        payload's (v_91 — so it and the multi frame are one message to the
        receiver's replay cache), else the row's id.

        Raises :class:`ValueError` when the payload is gone, does not unwrap
        or the session key cannot be unwrapped — the outbox drops the row
        (PERMANENT), as for an undecodable stored envelope."""
        if entry.payload_id is None:
            raise ValueError(f"outbox entry {entry.id} references no payload")
        stored, payload_json = await self._outbox_payload_json(entry.payload_id)
        envelope = self._seal_payload_json(
            instance,
            event_type=entry.event_type,
            payload_json=payload_json,
            space_id=stored.space_id,
            msg_id=stored.msg_id or entry.id,
        )
        if envelope is None:
            raise ValueError(f"no session key to seal {entry.id} for {instance.id}")
        return _dumps(envelope)

    async def relay_outbox_frame(
        self, entry: OutboxEntry, instance: RemoteInstance, envelope_dict: dict
    ):
        """:meth:`relay_event_frame` for an outbox row sealed for
        *instance* as *envelope_dict* (v_87): a row that references a
        stored payload and is too large for a JSON relay envelope goes as
        one binary relay frame under the same ``msg_id``. ``None`` → the
        caller sends the JSON envelope."""
        if (
            entry.payload_id is None
            or instance.source is not InstanceSource.SPACE_SESSION
            or relay_envelope_fits(envelope_dict)
        ):
            return None
        stored, payload_json = await self._outbox_payload_json(entry.payload_id)
        return await self.relay_event_frame(
            instance,
            envelope_dict,
            event_type=entry.event_type,
            payload_json=lambda: payload_json,
            space_id=stored.space_id,
        )

    async def host_hop_outbox_entry(
        self, entry: OutboxEntry, instance: RemoteInstance
    ) -> DeliveryOutcome | None:
        """Hand a queued ref row for a member seated from the host's
        directory to the space's host (:class:`HostHop`) once no mailbox of
        it is in reach — the GFS its card names left the space's signed list
        between the enqueue and this retry, or stopped proving mailboxes
        (v_91 to listed GFSs). The live path does the same in
        :meth:`send_with_mesh_fallback`.

        ``None`` when the host hop does not apply (no hop wired, a link seat
        with its own ``relay_via``, a sealed row with no stored payload, a
        payload with no space) — the caller keeps its own outcome.
        SUCCESS once a hop took it, or holds it in our outbox for the host;
        TRANSIENT otherwise. Raises :class:`ValueError` for a stored payload
        that is gone or does not unwrap."""
        if (
            self._host_hop is None
            or entry.payload_id is None
            or instance.source is not InstanceSource.SPACE_SESSION
            or instance.relay_via
            # A row the host would refuse as a hop's inner event (a relayed
            # route leg, say) must not count as delivered through it.
            or not hop_may_carry(entry.event_type)
        ):
            return None
        stored, payload_json = await self._outbox_payload_json(entry.payload_id)
        if not stored.space_id:
            return None
        log.info(
            "outbox: no mailbox of %s in reach for %s — through the host",
            instance.id,
            stored.event_type.value,
        )
        result = await self._host_hop.send(
            to_instance_id=instance.id,
            event_type=stored.event_type,
            payload=_loads(payload_json),
            space_id=stored.space_id,
        )
        if result.ok or result.error == DELIVERY_ERROR_QUEUED:
            return DeliveryOutcome.SUCCESS
        return DeliveryOutcome.TRANSIENT

    async def queue_event(
        self,
        *,
        to_instance_id: str,
        event_type: FederationEventType,
        payload: dict,
        expires_at: str | None = None,
    ) -> str | None:
        """Seal an event for *to_instance_id* and hand it to the outbox only.

        No delivery attempt is made here — the outbox processor sends it on
        its next tick and retries with backoff. Unlike :meth:`send_event`
        this also reaches an unpair tombstone
        (:data:`PairingStatus.UNPAIRING`): queueing our ``UNPAIR`` for a
        peer we could not tell in time is the one thing a tombstone is
        for. ``expires_at`` bounds how long the outbox keeps trying
        (``None`` = the event type's retention default).

        Returns the queued ``msg_id``, or ``None`` when there is no such
        row or its session key cannot be unwrapped.
        """
        instance = await self._federation_repo.get_instance(
            to_instance_id,
            include_unpairing=True,
        )
        if instance is None:
            return None
        envelope_dict = self._seal_envelope(
            instance,
            event_type=event_type,
            payload=payload,
            space_id=None,
        )
        if envelope_dict is None:
            return None
        return await self._outbox_repo.enqueue(
            instance_id=to_instance_id,
            event_type=event_type,
            payload_json=_dumps(envelope_dict),
            msg_id=envelope_dict["msg_id"],
            expires_at=expires_at,
        )

    def resign_for_redelivery(self, payload_json: str) -> str:
        """Refresh a queued envelope's timestamp + signature for redelivery.

        The outbox stores the full signed envelope from the original
        :meth:`send_event` call. Re-POSTing it verbatim fails the
        receiver's ±300s skew check once the entry is older than 5 min,
        which would silently drop NEVER_DROP events (bans / key
        revocations / SPACE_DISSOLVED) to any peer offline longer than
        that. We rebuild the canonical envelope (verifier field order)
        with a fresh timestamp and re-sign; ``msg_id`` / ``sig_suite`` /
        ``encrypted_payload`` are preserved so replay-dedup and
        decryption are unaffected.

        The timestamp check runs *before* the replay-cache step on the
        receiver, so a previously skew-rejected envelope was never
        recorded in the replay cache — a re-signed one carrying the same
        ``msg_id`` verifies cleanly and still dedupes a genuinely-
        already-delivered event.

        The field order MUST match
        :func:`~socialhome.federation.inbound_validator.make_verify_signature`'s
        ``envelope_for_verify`` exactly — we rebuild from the parsed
        fields rather than trusting the stored JSON's key order.
        """
        data = _loads(payload_json)
        suite = data.get("sig_suite") or self._encoder.sig_suite
        envelope_dict = {
            "msg_id": data["msg_id"],
            "event_type": data["event_type"],
            "from_instance": data["from_instance"],
            "to_instance": data["to_instance"],
            "timestamp": datetime.now(UTC).isoformat(),
            "encrypted_payload": data["encrypted_payload"],
            "space_id": data.get("space_id"),
            "proto_version": data.get("proto_version", 1),
            "sig_suite": suite,
        }
        envelope_bytes = _dumps(envelope_dict).encode("utf-8")
        envelope_dict["signatures"] = self._encoder.sign_envelope_all(
            envelope_bytes, suite=suite
        )
        return _dumps(envelope_dict)

    async def send_with_mesh_fallback(
        self,
        *,
        to_instance_id: str,
        event_type: FederationEventType,
        payload: dict,
        space_id: str | None = None,
        routed_raw_body: bool = False,
    ) -> DeliveryResult:
        """Deliver to ``to_instance_id`` direct when CONFIRMED, else via mesh.

        ``routed_raw_body`` — the target reads a raw sealed body (the caller
        knows its version, e.g. a §25.6 requester at v_87): a mesh route
        may then seal a sync chunk with its ciphertext raw
        (:meth:`SpaceRoutedHandler.send_routed`).

        Behaviour:

        * Peer is :data:`PairingStatus.CONFIRMED`: delegate to
          :meth:`send_event`. Same shape and side effects as a normal
          outbound.
        * Peer row is missing or non-CONFIRMED AND a mesh pair is attached
          via :meth:`attach_mesh`: discover a path via
          :class:`RouteDiscoveryService` and ship SPACE_ROUTED via
          :class:`SpaceRoutedHandler`. Returns ``DeliveryResult(ok=True)``
          on success; ``error="no_route"`` if discovery found nothing.
        * Peer non-CONFIRMED and mesh not attached: returns
          ``DeliveryResult(ok=False, error="not_confirmed")`` — the caller
          decides whether to surface this as a hard error.

        Does NOT raise on transport failure — callers branch on
        ``result.ok``.
        """
        instance = await self._federation_repo.get_instance(to_instance_id)
        if instance is not None and instance.status is PairingStatus.CONFIRMED:
            if (
                instance.source is InstanceSource.SPACE_SESSION
                and not instance.relay_via
                and space_id
                and self._host_hop is not None
                and (
                    self._transport is None
                    or not await self._transport.mailbox_reachable(instance, space_id)
                )
            ):
                # v_89 — a member seated from the host's directory that we
                # cannot reach at its GFS mailbox (no connection to that GFS,
                # or it has none): the space's host is the one hop. Never
                # past a row it still has queued: the same rule as a live
                # send (:meth:`_must_queue_behind`), in the seat's turn.
                log.info(
                    "member mesh: no mailbox of %s we reach for %s — through the host",
                    to_instance_id,
                    event_type.value,
                )
                async with self._seat_turn(instance, event_type):
                    if await self._must_queue_behind(instance, event_type):
                        return await self._queue_behind(
                            to_instance_id,
                            event_type=event_type,
                            payload=payload,
                            space_id=space_id,
                            state_key=self._state_key(event_type, space_id, payload),
                        )
                    return await self._host_hop.send(
                        to_instance_id=to_instance_id,
                        event_type=event_type,
                        payload=payload,
                        space_id=space_id,
                    )
            result = await self.send_event(
                to_instance_id=to_instance_id,
                event_type=event_type,
                payload=payload,
                space_id=space_id,
            )
            if (
                result.error == DELIVERY_ERROR_RELAY_TOO_LARGE
                and instance.source is InstanceSource.SPACE_SESSION
                and not instance.relay_via
                and space_id
                and self._host_hop is not None
            ):
                # Too large for a JSON frame and no binary frame route to
                # its mailbox (a GFS we know only from the space's signed
                # list carries no media frames from us): the host's leg
                # sends it as a frame (``relay_frame_leg``).
                log.info(
                    "member mesh: %s for %s too large for its mailbox — "
                    "through the host",
                    event_type.value,
                    to_instance_id,
                )
                return await self._host_hop.send(
                    to_instance_id=to_instance_id,
                    event_type=event_type,
                    payload=payload,
                    space_id=space_id,
                )
            return result
        if self._route_service is None or self._routed_handler is None:
            return DeliveryResult(
                instance_id=to_instance_id,
                ok=False,
                error="not_confirmed",
            )
        # A live negative cooldown means ``discover_route`` will return
        # ``None`` immediately WITHOUT probing (anti-flood). Report that as a
        # distinct, waitable reason instead of the generic "no_route" — a
        # caller in a per-chunk loop otherwise spends its entire failure
        # budget in milliseconds on a window that is about to lift, and
        # abandons a stream the route would have carried seconds later.
        cooldown_s = self._route_service.cooldown_remaining(to_instance_id)
        if cooldown_s > 0.0:
            return DeliveryResult(
                instance_id=to_instance_id,
                ok=False,
                error=DELIVERY_ERROR_ROUTE_COOLDOWN,
                retry_after_s=cooldown_s,
            )
        discovery = await self._route_service.discover_route(to_instance_id)
        if discovery is None:
            return DeliveryResult(
                instance_id=to_instance_id,
                ok=False,
                error=DELIVERY_ERROR_NO_ROUTE,
            )
        path, target_eph_pk = discovery
        if len(path) < 2:
            return DeliveryResult(
                instance_id=to_instance_id,
                ok=False,
                error=DELIVERY_ERROR_NO_ROUTE,
            )
        # The pk discovery just verified for this target rides along so a
        # SPACE_ROUTE_STALE nack is checked against the key WE pinned.
        pinned_pk = self._route_service.cached_target_identity_pk(to_instance_id) or ""
        if (
            instance is None
            and self._transport is not None
            and self._transport.is_ready(to_instance_id)
        ):
            # v_98 — a direct link to this member household is up: the same
            # sealed, origin-signed envelope goes over it as a one-hop route
            # (sealed to the key the discovery handed us). Should the link
            # not take it, the discovered mesh path still does.
            leg: list[DeliveryResult] = []
            try:
                await self._routed_handler.send_routed(
                    path=[self._own_instance_id, to_instance_id],
                    target_eph_pk_b64=target_eph_pk,
                    inner_event_type=event_type,
                    inner_payload=payload,
                    target_identity_pk=pinned_pk,
                    raw_body_ok=routed_raw_body,
                    first_leg=leg,
                )
            except Exception:
                log.info(
                    "direct link to %s: one-hop send failed — the mesh route",
                    to_instance_id,
                    exc_info=True,
                )
            if leg and leg[0].ok:
                return DeliveryResult(instance_id=to_instance_id, ok=True, via="rtc")
        failure = await self._ship_routed(
            path=path,
            target_eph_pk=target_eph_pk,
            event_type=event_type,
            payload=payload,
            target_identity_pk=pinned_pk,
            raw_body_ok=routed_raw_body,
        )
        if failure is None:
            return DeliveryResult(instance_id=to_instance_id, ok=True)
        # The cached path is the prime suspect — a relay that has since gone
        # away (its first leg was not taken), or a route whose next hop no
        # longer accepts us. ``discover_route`` is cache-first, so a bare
        # retry would re-use the same dead chain: drop it first — only while
        # the cache still holds THIS route (a concurrent send may have
        # rebuilt it; that one stays, and an armed cooldown is not lifted) —
        # then try once against a freshly-probed path (a down hop cannot
        # answer the probe).
        log.info(
            "send_with_mesh_fallback: routed send to %s not taken (%s);"
            " dropping the cached route and retrying once",
            to_instance_id,
            failure,
        )
        await self._route_service.invalidate_if_eph(
            to_instance_id, target_eph_pk=target_eph_pk
        )
        retry = await self._route_service.discover_route(to_instance_id)
        if retry is None or len(retry[0]) < 2:
            return DeliveryResult(
                instance_id=to_instance_id,
                ok=False,
                error=DELIVERY_ERROR_NO_ROUTE,
            )
        retry_path, retry_eph = retry
        # Deliberately NOT a recursive call back into this helper: one forced
        # re-discovery, one retry, then give up. A recursive retry would let a
        # persistently-broken target amplify a single send into an unbounded
        # probe storm.
        retry_failure = await self._ship_routed(
            path=retry_path,
            target_eph_pk=retry_eph,
            event_type=event_type,
            payload=payload,
            target_identity_pk=(
                self._route_service.cached_target_identity_pk(to_instance_id) or ""
            ),
            raw_body_ok=routed_raw_body,
        )
        if retry_failure is not None:
            log.warning(
                "send_with_mesh_fallback: routed retry to %s failed too (%s)",
                to_instance_id,
                retry_failure,
            )
            return DeliveryResult(
                instance_id=to_instance_id,
                ok=False,
                error=DELIVERY_ERROR_ROUTED_SEND_FAILED,
            )
        return DeliveryResult(instance_id=to_instance_id, ok=True)

    async def _ship_routed(
        self,
        *,
        path: list[str],
        target_eph_pk: str,
        event_type: FederationEventType,
        payload: dict,
        target_identity_pk: str,
        raw_body_ok: bool,
    ) -> str | None:
        """One routed send of :meth:`send_with_mesh_fallback` over *path*:
        ``None`` when its first hop took it, else why not. Back-pressure (a
        429 / relay throttle) counts as taken — the hop is up and the queued
        envelope goes shortly, as ever; any other miss is not queued
        (``queue_first_leg=False``) and is the route's fault."""
        assert self._routed_handler is not None
        leg: list[DeliveryResult] = []
        try:
            await self._routed_handler.send_routed(
                path=path,
                target_eph_pk_b64=target_eph_pk,
                inner_event_type=event_type,
                inner_payload=payload,
                target_identity_pk=target_identity_pk,
                raw_body_ok=raw_body_ok,
                first_leg=leg,
                queue_first_leg=False,
            )
        except Exception as exc:
            log.warning("routed send to %s raised", path[-1], exc_info=True)
            return f"{type(exc).__name__}: {exc}"
        if not leg or leg[0].ok:
            return None
        result = leg[0]
        if result.error == DELIVERY_ERROR_RELAY_THROTTLED or result.status_code == 429:
            return None
        return f"first hop {path[1]}: {result.error}"

    async def begin_mesh_catchup_sync(
        self,
        *,
        space_id: str,
        host_instance_id: str,
        extra_payload: dict | None = None,
        sync_mode: str = "initial",
        dir_seq: int | None = None,
        have_seq: int | None = None,
        mod_held: dict | None = None,
        roster_digest: dict | None = None,
        page_ref: dict | None = None,
        buckets: list[int] | None = None,
        have: str | None = None,
    ) -> bool:
        """Initiate a §25.6 catch-up sync FROM a mesh-only host.

        ``extra_payload`` is the v_46 ``authority_epoch_echo`` for the
        host, carried on the BEGIN under that key when given. ``dir_seq``
        (v_89) is the member directory version we hold, echoed so a host
        that is ahead answers with one snapshot; ``sync_mode="incremental"``
        (with its ``have_seq``) is the periodic BEGIN after catch-up that
        carries it. ``mod_held`` is the moderation queue echo of a
        household that reviews the space (the items it holds, by state),
        carried by that same incremental BEGIN. ``roster_digest`` is the
        digest of our roster mirror for the space (only toward its host):
        the host repairs it only on a mismatch, as for a paired member.

        For a space whose host is NOT a confirmed direct peer (we joined over a
        relay), the normal SpaceSyncScheduler never triggers (it only syncs with
        CONFIRMED peers). This kicks the pull-sync explicitly: register a
        requester-side HTTPS receive session (so the routed SPACE_SYNC_CHUNK
        replies aren't dropped), then send SPACE_SYNC_BEGIN(prefer_direct=False)
        to the host via mesh fallback. No-op for a confirmed host (the scheduler
        already covers it) or when the sync machinery isn't wired. Fail-soft.

        Returns ``True`` only when the BEGIN actually left the building.
        ``False`` marks a *transient* failure — above all ``no_route``, which
        is what a freshly-rebooted household gets while the mesh is still
        warming up — so the caller can retry in seconds rather than writing
        the space off until the next 30-minute tick (#648).
        """
        try:
            if self._sync_manager is None:
                return False
            if await self.is_confirmed_peer(host_instance_id):
                # Not a failure: the confirmed-peer sweep owns this host, so
                # the caller should stop asking about it.
                return True
            if self._sync_manager.syncing_from(
                space_id, self._own_instance_id, host_instance_id
            ):
                # Not a failure either: our sync of the space from that host
                # is running, and a new BEGIN would make the host replace it.
                log.debug(
                    "mesh catch-up of %s from %s skipped: a sync of it is running",
                    space_id,
                    host_instance_id,
                )
                return True
            sync_id = uuid.uuid4().hex
            self._sync_manager.record_sync_request(
                sync_id=sync_id,
                space_id=space_id,
                provider_instance_id=host_instance_id,
                sync_mode=sync_mode,
                have_seq=have_seq,
                roster_digest=roster_digest,
                page_ref=page_ref,
                buckets=buckets,
                fetch_have=have,
            )
            self._sync_manager.register_requester_https_session(
                sync_id=sync_id,
                space_id=space_id,
                requester_instance_id=self._own_instance_id,
                provider_instance_id=host_instance_id,
            )
            payload: dict = {
                "sync_id": sync_id,
                "space_id": space_id,
                "sync_mode": sync_mode,
                "prefer_direct": False,
            }
            if extra_payload is not None:
                payload["authority_epoch_echo"] = extra_payload
            if dir_seq is not None:
                payload["dir_seq"] = dir_seq
            if have_seq is not None:
                payload["have_seq"] = have_seq
            if mod_held is not None:
                payload["mod_held"] = mod_held
            if roster_digest is not None:
                payload["roster_digest"] = roster_digest
            if page_ref is not None:
                # v_95: the sync page we hold (the caller gated it) …
                payload["page"] = page_ref
            if buckets:
                # … and the bucket listings the stream should end with.
                payload["buckets"] = list(buckets)
                if have is not None:
                    # Phase 3: a verified fetch from a member household.
                    payload["rows"] = True
                    payload["have"] = have
            result = await self.send_with_mesh_fallback(
                to_instance_id=host_instance_id,
                event_type=FederationEventType.SPACE_SYNC_BEGIN,
                payload=payload,
                space_id=space_id,
            )
            if not result.ok:
                # No route yet (a mesh still warming after a reboot, or the
                # host offline) and the negative cooldown after one are the
                # transient failures this method reports as ``False`` — the
                # scheduler retries them, uncapped. Logged at INFO: a
                # WARNING per retry tick said nothing a later success or
                # the next failure would not. Anything else stays loud.
                log.log(
                    logging.INFO
                    if result.error in _MESH_CATCHUP_TRANSIENT
                    else logging.WARNING,
                    "mesh catch-up sync to host %s for space %s failed: %s",
                    host_instance_id,
                    space_id,
                    result.error,
                )
                # Don't leak a dangling receive-session for a sync that never
                # left the building.
                self._sync_manager.close_session(sync_id)
                return False
            return True
        except Exception as exc:  # fail-soft — must not break invite-accept
            log.warning(
                "begin_mesh_catchup_sync for space %s host %s errored: %s",
                space_id,
                host_instance_id,
                exc,
                exc_info=True,
            )
            return False

    async def send_media_chunk(
        self,
        *,
        to_instance_id: str,
        event_type: FederationEventType,
        payload: dict,
        raw_chunk: bytes,
        space_id: str | None = None,
        mesh_fallback: bool = False,
    ) -> DeliveryResult:
        """Ship one media chunk as binary when the peer can take it.

        Three legs, tried in order; a leg that doesn't land falls through
        to the next, so the chunk always delivers:

        1. **The ``fed-media-v1`` DataChannel** iff the peer is a CONFIRMED
           direct peer advertising
           :data:`FederationCapability.MIN_FOR_MEDIA_CHANNEL`, its media
           channel is open and the chunk fits that channel's negotiated
           message size.
        2. **A binary body on the HTTPS inbox** (v_81) iff the peer is a
           CONFIRMED direct peer with an inbox URL (not a household seated
           from an invite link) advertising
           :data:`FederationCapability.MIN_FOR_MEDIA_HTTPS`, and the chunk
           is at most :data:`~socialhome.domain.media_chunking.HTTPS_CHUNK_BYTES`.
        3. **The JSON chunk** — :meth:`send_event` for DM, or
           :meth:`send_with_mesh_fallback` when ``mesh_fallback`` is set (so
           a mesh-only space member still receives the bytes via
           ``SPACE_ROUTED``). Adds the base64 ``bytes_b64`` field: the wire
           shape every older peer understands.

        Legs 1 and 2 carry the same frame
        (:mod:`~socialhome.federation.media_envelope`): a signed envelope
        whose encrypted metadata binds ``chunk_sha256``, plus the
        AES-256-GCM-sealed chunk as raw bytes — no base64.

        ``payload`` is the chunk metadata dict **without** the bytes.
        """
        instance = await self._federation_repo.get_instance(to_instance_id)
        if (
            self._transport is not None
            and instance is not None
            and instance.status is PairingStatus.CONFIRMED
        ):
            result = await self._send_media_direct(
                self._transport,
                instance=instance,
                event_type=event_type,
                payload=payload,
                raw_chunk=raw_chunk,
                space_id=space_id,
            )
            if result is not None:
                return result
        elif (
            instance is None
            and self._transport is not None
            and (rowless := await self._answer_instance(to_instance_id)) is not None
        ):
            # v_98 — a member household we hold no row for that asked us
            # for this file with a reply key: the link or its web address
            # first, the mesh route (below) only when neither takes it.
            result = await self._send_media_direct(
                self._transport,
                instance=rowless[0],
                event_type=event_type,
                payload=payload,
                raw_chunk=raw_chunk,
                space_id=space_id,
                answer=rowless[1],
            )
            if result is not None and result.ok:
                return result

        if (
            instance is not None
            and instance.source is InstanceSource.SPACE_SESSION
            and len(raw_chunk) > RELAY_JSON_CHUNK_BYTES
        ):
            # Cut for a binary relay frame, but the relay path no longer
            # carries them: never a JSON envelope the relay 413s for good.
            # The outbox retries and re-cuts the file at the size the path
            # takes now (:meth:`mesh_media_chunk_bytes`).
            log.info(
                "send_media_chunk: %d-byte chunk for %s no longer fits its relay "
                "path — the transfer is re-cut on its next attempt",
                len(raw_chunk),
                to_instance_id,
            )
            return DeliveryResult(
                instance_id=to_instance_id,
                ok=False,
                error=DELIVERY_ERROR_RELAY_CHUNK_RESIZE,
                via="gfs_relay",
            )
        json_payload = {
            **payload,
            "bytes_b64": base64.b64encode(raw_chunk).decode("ascii"),
        }
        if mesh_fallback:
            return await self.send_with_mesh_fallback(
                to_instance_id=to_instance_id,
                event_type=event_type,
                payload=json_payload,
                space_id=space_id,
            )
        return await self.send_event(
            to_instance_id=to_instance_id,
            event_type=event_type,
            payload=json_payload,
            space_id=space_id,
        )

    async def send_media_direct(
        self,
        *,
        to_instance_id: str,
        event_type: FederationEventType,
        payload: dict,
        raw_chunk: bytes,
        space_id: str | None = None,
        timeout_s: float,
        relay_wait_s: float | None = None,
    ) -> str | None:
        """Ship one media chunk of a DIRECT exchange as binary, in the owner's
        order (2026-11-28, decision B): (1) the direct WebRTC link's
        ``fed-media-v1`` channel — waiting up to *timeout_s* for room in its
        send buffer; (2) the other household's own web address over HTTPS
        (v_81) — a paired one's inbox URL, or the address a seat announced
        (decision C); (3) the GFS relay as one binary frame (v_87). Never a
        JSON chunk. The leg that took it (``"rtc"``, ``"https"``,
        ``"gfs_relay"``), or ``None`` when none did (the caller stops); a
        chunk of at most :data:`HTTPS_CHUNK_BYTES` has every leg open.

        The relay leg (I4) is paced to the GFS's media byte budget
        (:class:`~socialhome.federation.relay_pacer.RelayPacer`) and a 429
        is waited out in :data:`RELAY_THROTTLE_RETRY_S` steps — both within
        *relay_wait_s*; a chunk that cannot go within it is not sent.
        ``None``: unpaced, a 429 answered at once."""
        transport = self._transport
        if transport is None:
            return None
        instance = await self._federation_repo.get_instance(to_instance_id)
        answer: AnswerKey | None = None
        if instance is None:
            # v_98 — a member household we hold no row for: under the reply
            # key its request carried, on the same legs.
            rowless = await self._answer_instance(to_instance_id)
            if rowless is None:
                return None
            instance, answer = rowless
        elif instance.status is not PairingStatus.CONFIRMED:
            return None
        if transport.is_media_ready(to_instance_id):
            # A full buffer drains within the wait, or the chunk goes on to
            # the next leg (the channel send itself refuses over the mark).
            await transport.wait_media_room(to_instance_id, timeout_s=timeout_s)
        result = await self._send_media_direct(
            transport,
            instance=instance,
            event_type=event_type,
            payload=payload,
            raw_chunk=raw_chunk,
            space_id=space_id,
            relay_wait_s=relay_wait_s,
            answer=answer,
        )
        if result is None or not result.ok:
            return None
        self.touch_seat_link(to_instance_id)
        return result.via or "rtc"

    def touch_seat_link(self, instance_id: str) -> None:
        """A seat's link was used now (N4): a link carrying a transfer is
        never reaped as idle mid-file. Only a link already tracked."""
        if instance_id in self._seat_links:
            self._seat_links.pop(instance_id, None)
            self._seat_links[instance_id] = time.monotonic()

    # ── Web addresses of households met through a GFS (decision C) ──

    def attach_web_base(self, get_base: Callable[[], Awaitable[str | None]]) -> None:
        """This household's federation inbox base (the platform adapter's
        ``get_federation_base``)."""
        self._web_base = get_base

    async def direct_request_fields(self, holder: str, *, dial_s: float = 0.0) -> dict:
        """What a direct file request to *holder* carries beyond the ask
        (owner 2026-11-29, one path, two key sources): to a household we
        hold a row for, our web address when it is a seat (decision C); to
        a member household we hold NO row for and that is at v_98 (by its
        mesh claim), a fresh reply key (``reply_key``) its answer is sealed
        under, and our web address for that request (``<base>/<inbox>``).
        ``{}`` when there is nothing to add. Never raises."""
        try:
            row = await self._federation_repo.get_instance(
                holder, include_unpairing=True
            )
            if row is not None:
                address = await self.own_web_address(holder)
                return {WEB_ADDRESS_FIELD: address} if address else {}
            if not await self.space_member_supports(
                holder, min_version=FederationCapability.MIN_FOR_MESH_DIRECT
            ):
                return {}
            field = self._reply_keys.mint(holder)
            if field is None:
                log.info("direct request to %s: reply keys full — none", holder)
                return {}
            if dial_s > 0:
                # Dialled first (bounded), so the request and its answer may
                # take a direct link; none is no reason not to ask.
                await self.open_direct_link(holder, timeout_s=dial_s)
            out: dict = {REPLY_KEY_FIELD: field}
            address = await self._web_address_for_inbox(field["inbox"])
            if address:
                out[WEB_ADDRESS_FIELD] = address
            return out
        except Exception:
            log.info("direct request fields for %s: none", holder, exc_info=True)
            return {}

    async def _web_address_for_inbox(self, inbox_id: str) -> str | None:
        """Our web address for *inbox_id* when it is a public https one
        (:func:`~socialhome.federation.web_address.check_web_address`)."""
        if self._web_base is None:
            return None
        base = await self._web_base()
        if not base:
            return None
        try:
            return check_web_address(
                canonical_web_address(f"{base.rstrip('/')}/{inbox_id}")
            )
        except ValueError:
            return None  # a LAN / http address: nothing is announced

    async def note_reply_key(self, requester: str, field: object) -> bool:
        """Keep the reply key a member household we hold no row for sent in
        a direct request that came from it (routed, origin-signed): its
        answer is sealed under it (:meth:`send_media_direct`). A household
        we hold a row for answers under its pair key — its field is
        ignored. Never raises."""
        if field is None:
            return False
        try:
            if await self._holds_row(requester):
                return False
            return self._reply_keys.note(requester, field) is not None
        except UnsupportedReplyKeySuite as exc:
            log.info("reply key of %s refused: %s", requester, exc)
        except Exception:
            log.info("reply key of %s not kept", requester, exc_info=True)
        return False

    async def _answer_instance(
        self, requester: str
    ) -> tuple[RemoteInstance, AnswerKey] | None:
        """v_98 — the transient row a direct answer to *requester* (a
        member household we hold no row for) is sealed and sent under: its
        reply key as the session key, our side of the request. ``None``
        without a live reply key."""
        if await self._holds_row(requester):
            return None
        answer = self._reply_keys.answer_key(requester)
        if answer is None:
            return None
        return (
            transient_row(
                instance_id=requester,
                wrapped_key=self._key_manager.encrypt(answer.key),
                inbox=answer.inbox,
                identity_pk_hex="",
                sig_suite=self._encoder.sig_suite,
            ),
            answer,
        )

    async def own_web_address(self, instance_id: str) -> str | None:
        """The web address this household announces to *instance_id* in a
        direct request — only to a household seated with us through a GFS
        (a paired one holds our inbox URL already), only an https one that
        passes :func:`~socialhome.federation.web_address.check_web_address`
        (a household on a LAN address announces nothing). Never raises."""
        if self._web_base is None:
            return None
        try:
            inst = await self._confirmed_seat(instance_id)
            if inst is None or not inst.local_inbox_id:
                return None
            base = await self._web_base()
            if not base:
                return None
            return check_web_address(
                canonical_web_address(f"{base.rstrip('/')}/{inst.local_inbox_id}")
            )
        except ValueError:
            return None  # a LAN / http address: nothing is announced
        except Exception:
            log.info("own web address for %s: none", instance_id, exc_info=True)
            return None

    async def note_web_address(self, instance_id: str, url: object) -> bool:
        """Keep the web address *instance_id* announced for ITSELF in a
        request that passed the §24.11 pipeline as coming from it — only
        for a confirmed seat (a paired household's address is its row's
        inbox URL). Guarded (:class:`~socialhome.federation.web_address
        .WebAddresses`). Never raises."""
        if url is None:
            return False
        try:
            inst = await self._confirmed_seat(instance_id)
            if (
                inst is None
                and self._reply_keys.answer_key(instance_id) is not None
                and not await self._holds_row(instance_id)
            ):
                # v_98 — a member household we hold no row for that sent a
                # reply key with this request (:meth:`note_reply_key`).
                return self._web_addresses.note(instance_id, url)
        except Exception:
            log.info("web address of %s not kept", instance_id, exc_info=True)
            return False
        return inst is not None and self._web_addresses.note(instance_id, url)

    async def _confirmed_seat(self, instance_id: str) -> RemoteInstance | None:
        """*instance_id*'s row when it is a confirmed household met through
        a GFS — the only kind with no inbox URL of its own, so the only one
        a web address is exchanged with (decision C: a seat reason)."""
        inst = await self._federation_repo.get_instance(instance_id)
        if (
            inst is None
            or inst.status is not PairingStatus.CONFIRMED
            or inst.source is not InstanceSource.SPACE_SESSION
        ):
            return None
        return inst

    async def _send_media_direct(
        self,
        transport: FederationTransport,
        *,
        instance: RemoteInstance,
        event_type: FederationEventType,
        payload: dict,
        raw_chunk: bytes,
        space_id: str | None,
        relay_wait_s: float | None = None,
        answer: AnswerKey | None = None,
    ) -> DeliveryResult | None:
        """Legs 1 and 2 of :meth:`send_media_chunk` for a CONFIRMED peer (or,
        v_98, the transient row of a reply key — ``answer``):
        the media channel, then the binary inbox body. ``None`` when
        neither applies or lands (the caller sends the JSON chunk).

        ``answer`` (v_98): *instance* is the transient row of a member
        household we hold no row for (:meth:`_answer_instance`) — the same
        legs and frame under its reply key, the answer naming the request
        (:meth:`~.reply_keys.ReplyKeys.routing_fields`); never the GFS
        relay (it has none) and never an inbox URL (it has none)."""
        extra = (
            self._reply_keys.routing_fields(answer, self._own_identity_pk)
            if answer is not None
            else None
        )
        if (
            transport.is_media_ready(instance.id)
            # A chunk sized for the inbox (the channel is below the floor,
            # see ``media_chunking``) is never tried as a frame it can't
            # carry — it goes straight over HTTPS.
            and fits_channel(len(raw_chunk), self._media_channel_limit(instance.id))
            and (
                # A reply key comes only from a household at v_98.
                answer is not None
                or await self.peer_supports(
                    instance.id,
                    min_version=FederationCapability.MIN_FOR_MEDIA_CHANNEL,
                )
            )
        ):
            result = await self._send_media_binary(
                transport,
                instance=instance,
                event_type=event_type,
                payload=payload,
                raw_chunk=raw_chunk,
                space_id=space_id,
                via_https=False,
                extra_header=extra,
            )
            if result is not None:
                return result
            # Binary send didn't land (channel raced closed / over HWM) —
            # try the HTTPS leg so the chunk still goes as binary.
        # Only a seat's announcement is ever kept (:meth:`note_web_address`)
        # — and used only while the household is still one (M3: one that
        # paired since takes its pairing's inbox URL below).
        announced = (
            self._web_addresses.get(instance.id)
            if instance.source is InstanceSource.SPACE_SESSION
            else None
        )
        if (
            # Owner 2026-11-28 (decisions B/C): a household met through a
            # GFS that announced its own web address gets the binary HTTPS
            # body there BEFORE the relay — guarded (``web_address``).
            announced
            and self._media_https_backoff.allows(instance.id)
            and len(raw_chunk) <= HTTPS_CHUNK_BYTES
            and (
                answer is not None
                or await self.peer_supports(
                    instance.id,
                    min_version=FederationCapability.MIN_FOR_MEDIA_HTTPS,
                )
            )
            # Round 6: no media byte before the address proved the
            # household — one small probe, shared by every chunk meanwhile.
            and await self._web_addresses.ensure_proven(
                instance.id,
                announced,
                lambda: self._probe_web_address(
                    transport, instance, announced, extra_header=extra
                ),
            )
        ):
            result = await self._send_media_binary(
                transport,
                instance=instance,
                event_type=event_type,
                payload=payload,
                raw_chunk=raw_chunk,
                space_id=space_id,
                via_https=True,
                web_address=announced,
                extra_header=extra,
            )
            if result is not None:
                return result
        if answer is not None:
            return None  # no relay, no inbox URL: the mesh route (caller)
        if (
            instance.source is InstanceSource.SPACE_SESSION
            and len(raw_chunk) <= HTTPS_CHUNK_BYTES
            and await self.relay_media_ok(instance)
        ):
            # v_87 — one binary frame through the GFS relay. Its outcome is
            # final: a chunk sized for the frame cannot fall back to a JSON
            # envelope on the relay (413), so a failure goes back to the
            # outbox, which retries (a 429 is marked waitable).
            if relay_wait_s is not None:
                # A direct exchange (I4): paced, a 429 waited out.
                return await self._send_media_relay_paced(
                    transport,
                    instance=instance,
                    event_type=event_type,
                    payload=payload,
                    raw_chunk=raw_chunk,
                    space_id=space_id,
                    wait_s=relay_wait_s,
                )
            return await self._send_media_relay(
                transport,
                instance=instance,
                event_type=event_type,
                payload=payload,
                raw_chunk=raw_chunk,
                space_id=space_id,
            )
        if (
            # Defence in depth: a seat has no inbox address on its row (the
            # redeem stores ``""`` and ``URL_UPDATED`` from a seat is
            # ignored) — only the guarded address it announced (above).
            instance.source is not InstanceSource.SPACE_SESSION
            and instance.remote_inbox_url
            # A peer already known to be away gets the JSON leg straight
            # away (relay / outbox) — never two timed-out POSTs per chunk.
            and instance.unreachable_since is None
            # …nor a wasted POST per chunk to an inbox that keeps refusing
            # binary bodies (proxy, bug, the shared bucket behind HA's relay).
            and self._media_https_backoff.allows(instance.id)
            and len(raw_chunk) <= HTTPS_CHUNK_BYTES
            and await self.peer_supports(
                instance.id,
                min_version=FederationCapability.MIN_FOR_MEDIA_HTTPS,
            )
        ):
            # ``None`` when the POST didn't land (peer away, 429, refused):
            # the JSON leg then queues the chunk in the outbox.
            return await self._send_media_binary(
                transport,
                instance=instance,
                event_type=event_type,
                payload=payload,
                raw_chunk=raw_chunk,
                space_id=space_id,
                via_https=True,
            )
        return None

    async def _send_media_relay_paced(
        self,
        transport: FederationTransport,
        *,
        instance: RemoteInstance,
        event_type: FederationEventType,
        payload: dict,
        raw_chunk: bytes,
        space_id: str | None,
        wait_s: float,
    ) -> DeliveryResult:
        """:meth:`_send_media_relay` for a direct exchange (Fable round 3,
        I4): the chunk's bytes are reserved on the relay pacer first (a
        chunk that would wait past *wait_s* is not sent), and a 429 — other
        relay traffic shares the GFS's budget — is retried every
        :data:`RELAY_THROTTLE_RETRY_S` until *wait_s* is spent. The bytes
        are reserved once per chunk (round-4 M7): a retry sends the same
        bytes, so it must not push every later chunk further back."""
        deadline = time.monotonic() + max(wait_s, 0.0)
        delay = self._relay_pacer.reserve(len(raw_chunk), max_wait_s=max(wait_s, 0.0))
        if delay is None:
            return DeliveryResult(
                instance_id=instance.id,
                ok=False,
                status_code=RELAY_STATUS_THROTTLED,
                error=DELIVERY_ERROR_RELAY_THROTTLED,
                via="gfs_relay",
            )
        if delay > 0:
            await asyncio.sleep(delay)
        while True:
            result = await self._send_media_relay(
                transport,
                instance=instance,
                event_type=event_type,
                payload=payload,
                raw_chunk=raw_chunk,
                space_id=space_id,
            )
            left = deadline - time.monotonic()
            if result.ok or result.error != DELIVERY_ERROR_RELAY_THROTTLED or left <= 0:
                return result
            await asyncio.sleep(min(RELAY_THROTTLE_RETRY_S, left))

    async def _send_media_relay(
        self,
        transport: FederationTransport,
        *,
        instance: RemoteInstance,
        event_type: FederationEventType,
        payload: dict,
        raw_chunk: bytes,
        space_id: str | None,
    ) -> DeliveryResult:
        """Build + sign the media envelope (the inbox frame of
        :meth:`_send_media_binary`) and hand it to the GFS relay as one
        sealed binary frame (v_87). ``ok`` means the relay ACCEPTED it (its
        uniform ``202``), as for every relayed envelope."""
        try:
            session_key = self._key_manager.decrypt(instance.key_self_to_remote)
        except Exception:
            log.warning(
                "send_media_chunk: failed to decrypt session key for %s",
                instance.id,
                exc_info=True,
            )
            return DeliveryResult(
                instance_id=instance.id, ok=False, error="session_key", via="gfs_relay"
            )
        header, sealed = build_media_envelope(
            encoder=self._encoder,
            session_key=session_key,
            from_instance=self._own_instance_id,
            to_instance=instance.id,
            sig_suite=instance.sig_suite or self._encoder.sig_suite,
            event_type=event_type,
            payload=payload,
            raw_chunk=raw_chunk,
            space_id=space_id,
        )
        ok, status = await transport.send_media_relay(
            instance=instance, header_dict=header, payload_bytes=sealed
        )
        if ok:
            self.note_relay_accepted(instance.id)
            return DeliveryResult(instance_id=instance.id, ok=True, via="gfs_relay")
        error = "relay_media_failed"
        if status == RELAY_STATUS_THROTTLED:
            error = DELIVERY_ERROR_RELAY_THROTTLED
        elif status == RELAY_STATUS_TOO_LARGE:
            error = DELIVERY_ERROR_RELAY_TOO_LARGE
        return DeliveryResult(
            instance_id=instance.id,
            ok=False,
            status_code=status,
            error=error,
            via="gfs_relay",
        )

    async def _probe_web_address(
        self,
        transport: FederationTransport,
        instance: RemoteInstance,
        address: str,
        *,
        extra_header: dict | None = None,
    ) -> bool | None:
        """Whether *address* proves it is *instance*'s inbox (round 6): POST
        it one ordinary sealed ``INSTANCE_CAPABILITIES_UPDATED`` envelope
        (our version only: ~0.5 KiB, ~1.5 KiB on the wire) and require the JSON inbox's answer to
        carry a valid ``web_receipt`` over its ``msg_id`` — which only the
        household holding our pair key can make; ``None`` when nothing could
        be sealed (nothing was sent, so the address is not judged). The
        policy (single flight, timeout, refusals, caps) is
        :meth:`~socialhome.federation.web_address.WebAddresses.ensure_proven`.

        The receiver takes it as any capabilities announcement: it records
        our version and raises ``PeerCapabilitiesAdvertised`` (a users
        snapshot if changed, a channel catch-up where we host one of its
        spaces) — at most 4 times an hour per household. (The session key
        is unwrapped here for the receipt check; ``_seal_envelope`` unwraps
        its own copy.)"""
        try:
            session_key = self._key_manager.decrypt(instance.key_self_to_remote)
        except Exception:
            log.warning(
                "web address probe: failed to decrypt session key for %s",
                instance.id,
                exc_info=True,
            )
            return None
        envelope = self._seal_envelope(
            instance,
            event_type=FederationEventType.INSTANCE_CAPABILITIES_UPDATED,
            payload={"proto_version": OUR_PROTO_VERSION},
            space_id=None,
        )
        if envelope is None:
            return None
        if extra_header:
            # v_98 — under a reply key: which request (unsigned routing).
            envelope = {**envelope, **extra_header}
        answer = await transport.send_web_probe(
            instance=instance, envelope_dict=envelope, web_address=address
        )
        return answer.ok and check_web_receipt(
            session_key, str(envelope["msg_id"]), answer.receipt
        )

    async def _send_media_binary(
        self,
        transport: FederationTransport,
        *,
        instance: RemoteInstance,
        event_type: FederationEventType,
        payload: dict,
        raw_chunk: bytes,
        space_id: str | None,
        via_https: bool,
        web_address: str | None = None,
        extra_header: dict | None = None,
    ) -> DeliveryResult | None:
        """Build + sign the media envelope and ship it as one binary frame,
        on the media channel or (``via_https``) to the peer's inbox URL.

        Returns :class:`DeliveryResult` on success, ``None`` when the send
        didn't land (the caller tries the next leg). The envelope is
        :func:`~socialhome.federation.media_envelope.build_media_envelope`
        — the field set and canonical order of :meth:`send_event`, so the
        receiver's §24.11 pipeline verifies it unchanged.
        """
        try:
            session_key = self._key_manager.decrypt(instance.key_self_to_remote)
        except Exception:
            log.warning(
                "send_media_chunk: failed to decrypt session key for %s",
                instance.id,
                exc_info=True,
            )
            return None
        header, sealed = build_media_envelope(
            encoder=self._encoder,
            session_key=session_key,
            from_instance=self._own_instance_id,
            to_instance=instance.id,
            sig_suite=instance.sig_suite or self._encoder.sig_suite,
            event_type=event_type,
            payload=payload,
            raw_chunk=raw_chunk,
            space_id=space_id,
        )
        if extra_header:
            # v_98 — under a reply key: which request (unsigned routing).
            header = {**header, **extra_header}
        if via_https:
            answer = await transport.send_media_https(
                instance=instance,
                header_dict=header,
                payload_bytes=sealed,
                web_address=web_address,
            )
            if web_address is not None and _answer_disproves(
                answer, session_key, str(header.get("msg_id", ""))
            ):
                # I3: a 2xx proves nothing — only the inbox holding our
                # pair key answers with a receipt; a 4xx (round-4 M2: what
                # most endpoints that are no inbox answer) proves nothing
                # either. The address proved itself before (round 6), so
                # it changed hands: never POSTed there again; the relay
                # takes this chunk.
                log.warning(
                    "web address of %s answered without proving the "
                    "household — refused, its media takes the relay",
                    instance.id,
                )
                self._web_addresses.refuse(instance.id, web_address)
                return None
            if web_address is not None and answer.ok:
                self._web_addresses.prove(instance.id, web_address)
            self._media_https_backoff.record(instance.id, answer)
            sent = answer.ok
        else:
            sent = await transport.send_media(
                instance=instance, header_dict=header, payload_bytes=sealed
            )
        if not sent:
            return None
        # Same reachability edge as :meth:`send_event`: a chunk can be the
        # first thing that reaches a household that was away.
        await self._federation_repo.mark_reachable(instance.id)
        if instance.unreachable_since is not None:
            await self._bus.publish(ConnectionReachable(instance_id=instance.id))
        return DeliveryResult(
            instance_id=instance.id,
            ok=True,
            status_code=None,
            via="https" if via_https else "rtc",
        )

    async def send_app_message(
        self,
        *,
        to_instance_id: str,
        app_id: str,
        session_id: str,
        payload: dict,
        to_user: str | None = None,
        from_user: str | None = None,
        turn: bool = False,
    ) -> DeliveryResult:
        """Ship one app message, preferring the binary ``fed-app-v1`` channel.

        The binary channel is used iff **all** hold: the transport is
        attached, the peer is CONFIRMED, ``fed-app-v1`` is currently open
        (``is_app_ready``), and the peer advertises
        :data:`FederationCapability.MIN_FOR_APP_CHANNEL`. Otherwise falls
        back to the JSON event path: :meth:`send_event` with
        ``event_type=APP_MESSAGE`` and the payload nested inside the
        encrypted envelope — encryption-first invariant maintained on both
        paths.

        ``payload`` is the app-specific data dict (chess move, whiteboard
        delta, game-state patch, …). It MUST NOT appear in plaintext in any
        envelope field; both paths place it inside the AES-256-GCM-sealed
        layer.

        ``to_user`` / ``from_user`` are *routing* fields (a local username on
        each side, never a name/PII) that let the receiver deliver the message
        to the addressed person, and tell the app who sent it, instead of
        fanning out to every local user. Both paths carry them inside the
        sealed, signed layer: the JSON ``APP_MESSAGE`` payload, or the binary
        frame's envelope metadata (beside ``app_id`` / ``session_id``; the
        frame layout is unchanged). A receiver that predates them on the
        binary path reads the metadata with ``.get`` and ignores them — it
        keeps the household fan-out it always did, so no capability gate is
        needed beyond the caller's v_18 gate on supplying them at all.
        APP_SESSION (the challenge/invite that drives notifications) is always
        JSON and IS per-user routed by the caller.

        ``turn`` (the app says the move hands the other player the turn)
        rides the same sealed place as ``to_user`` — ``"turn": true``,
        left out otherwise. A receiver that predates it ignores it (both
        paths read with ``.get``), so no capability gate.
        """
        instance = await self._federation_repo.get_instance(to_instance_id)
        if (
            self._transport is not None
            and instance is not None
            and instance.status is PairingStatus.CONFIRMED
            and self._transport.is_app_ready(to_instance_id)
            and await self.peer_supports(
                to_instance_id,
                min_version=FederationCapability.MIN_FOR_APP_CHANNEL,
            )
        ):
            result = await self._send_app_binary(
                instance=instance,
                app_id=app_id,
                session_id=session_id,
                payload=payload,
                to_user=to_user,
                from_user=from_user,
                turn=turn,
            )
            if result is not None:
                return result
            # Binary send didn't land — fall through to the JSON path.

        event_payload: dict = {
            "app_id": app_id,
            "session_id": session_id,
            "data": payload,
        }
        # Per-user routing fields (usernames only), sealed with the payload.
        if to_user is not None:
            event_payload["to_user"] = to_user
        if from_user is not None:
            event_payload["from_user"] = from_user
        if turn:
            event_payload["turn"] = True
        return await self.send_event(
            to_instance_id=to_instance_id,
            event_type=FederationEventType.APP_MESSAGE,
            payload=event_payload,
        )

    async def _send_app_binary(
        self,
        *,
        instance: RemoteInstance,
        app_id: str,
        session_id: str,
        payload: dict,
        to_user: str | None = None,
        from_user: str | None = None,
        turn: bool = False,
    ) -> DeliveryResult | None:
        """Build + sign the app envelope and ship it as a binary frame.

        Returns :class:`DeliveryResult` on success, ``None`` when the
        binary send didn't land (caller falls back to JSON). Mirrors
        :meth:`_send_media_binary` — same envelope construction, same
        ``_dumps`` + suite-aware signing, same §24.11 guarantees. The
        ``payload`` dict is AES-256-GCM-sealed as the binary payload;
        ``app_id`` / ``session_id`` / ``app_aead_suite`` travel inside
        the signed+encrypted metadata so no plaintext application data
        ever appears in the envelope.
        """
        if self._transport is None:  # pragma: no cover — caller gates on transport
            return None
        try:
            session_key = self._key_manager.decrypt(instance.key_self_to_remote)
        except Exception:
            log.warning(
                "send_app_message: failed to decrypt session key for %s",
                instance.id,
                exc_info=True,
            )
            return None
        # Serialize the plaintext payload before encrypting so we can hash it.
        payload_plaintext = _dumps(payload).encode("utf-8")
        payload_sha256 = b64url_encode(hashlib.sha256(payload_plaintext).digest())
        metadata = {
            "app_id": app_id,
            "session_id": session_id,
            "app_aead_suite": APP_AEAD_SUITE_AESGCM_256,
            # Integrity binding: ties the binary payload to the signed envelope.
            # Mirror of _send_media_binary's chunk_sha256 — prevents a relay from
            # splicing payload_2 under header_1 (signature covers the hash).
            "payload_sha256": payload_sha256,
        }
        # Per-user routing (v_18+ callers), sealed + signed with the rest.
        if to_user is not None:
            metadata["to_user"] = to_user
        if from_user is not None:
            metadata["from_user"] = from_user
        if turn:
            metadata["turn"] = True
        encrypted_payload = self._encrypt_payload(_dumps(metadata), session_key)
        msg_id = str(uuid.uuid4())
        timestamp = datetime.now(UTC).isoformat()
        effective_suite = instance.sig_suite or self._encoder.sig_suite
        envelope_dict: dict = {
            "msg_id": msg_id,
            "event_type": FederationEventType.APP_MESSAGE.value,
            "from_instance": self._own_instance_id,
            "to_instance": instance.id,
            "timestamp": timestamp,
            "encrypted_payload": encrypted_payload,
            "space_id": None,
            # Envelope wire-shape version (not the peer capability proto_version).
            "proto_version": 1,
            "sig_suite": effective_suite,
        }
        envelope_bytes = _dumps(envelope_dict).encode("utf-8")
        envelope_dict["signatures"] = self._encoder.sign_envelope_all(
            envelope_bytes,
            suite=effective_suite,
        )
        # Seal the app payload as binary (not inside the JSON envelope).
        payload_bytes = self._encoder.encrypt_bytes(payload_plaintext, session_key)
        sent = await self._transport.send_app(
            instance=instance,
            header_dict=envelope_dict,
            payload_bytes=payload_bytes,
        )
        if not sent:
            return None
        await self._federation_repo.mark_reachable(instance.id)
        return DeliveryResult(instance_id=instance.id, ok=True, status_code=None)

    async def broadcast_to_peers(
        self,
        *,
        event_type: FederationEventType,
        payload: dict,
        instance_ids: list[str] | None = None,
        space_id: str | None = None,
    ) -> BroadcastResult:
        """Send to multiple peers (direct-only).

        If ``instance_ids`` is ``None``, sends to every **social** peer —
        the same selection every targeted fan-out reads
        (:meth:`AbstractFederationRepo.list_social_instances`, as in
        :class:`~socialhome.services.peer_outbound.ConfirmedPeerBroadcaster`):
        CONFIRMED, not a ``space_session`` (invite-link) household, and
        never our own row. A bare CONFIRMED list would hand a directory /
        capability broadcast to a household we only share a space with.
        Mesh fallback is deliberately NOT used here — capability /
        directory broadcasts target direct peers by construction.
        Space-content fanout uses :meth:`broadcast_to_space_members`
        which honours mesh routing per-peer.
        """
        if instance_ids is None:
            instances = await self._federation_repo.list_social_instances()
            instance_ids = [
                inst.id
                for inst in instances
                if inst.id and inst.id != self._own_instance_id
            ]

        results: list[DeliveryResult] = []
        for iid in instance_ids:
            result = await self.send_event(
                to_instance_id=iid,
                event_type=event_type,
                payload=payload,
                space_id=space_id,
            )
            results.append(result)

        succeeded = sum(1 for r in results if r.ok)
        return BroadcastResult(
            attempted=len(results),
            succeeded=succeeded,
            failed=len(results) - succeeded,
            results=tuple(results),
        )

    def attach_item_sealer(self, sealer: ItemSealer) -> None:
        """v_97 — seals a person's space change as ONE space item
        (``GfsMemberPublishService.seal_event_item``)."""
        self._item_sealer = sealer

    async def _broadcast_as_item(
        self,
        space_id: str,
        event_type: FederationEventType,
        payload: dict,
        *,
        min_proto_version: int | None,
        legacy_payload: dict | None,
        legacy_below: int | None,
        only_instances: Collection[str] | None = None,
        whole_space: bool = True,
    ) -> BroadcastResult | None:
        """v_97 (``docs/protocol/space-items.md``) — a person's change as
        ONE sealed space item (the same bytes for every recipient):

        * a **mesh space**: to its v_97 member households in the audience as
          ``SPACE_ITEM`` (one multi upload per GFS), the legacy event to
          the older ones;
        * a **GFS space** (the sealer stored it in the durable channel
          queue, or told its author it could not — only for the whole
          space: a narrowed audience never goes where every seat reads):
          the legacy event to the members below v_97 only (and, in the
          14-day window after the space became a GFS space here, to
          everyone).

        ``None`` when the legacy event is the path (a mesh space's
        latest-only state, a type that is no item, …): the caller sends it
        to the whole audience."""
        assert self._item_sealer is not None
        members = [
            iid
            for iid in await self._federation_repo.list_member_instance_ids(space_id)
            if iid != self._own_instance_id
        ]
        audience = (
            members
            if only_instances is None
            else [iid for iid in members if iid in only_instances]
        )
        # No fallback here (owner 2026-11-27): a GFS space's content waits
        # in the sealer's durable queue, and a failure there is shown to its
        # author — never sent as the legacy event to every household. The
        # sealer handles its own errors (it never raises).
        sealed = await self._item_sealer(
            space_id, event_type, payload, whole_space=whole_space
        )
        if sealed is None:
            return None
        items_to: list[str] = []
        legacy_to: list[str] = []
        #: v_97 members that get the legacy event only for the 14-day
        #: window: it names the item, so they apply one of the two (M10).
        twins_to: list[str] = []
        for iid in audience:
            v97 = await self.space_member_supports(
                iid, min_version=FederationCapability.MIN_FOR_SPACE_ITEMS
            )
            if not v97:
                legacy_to.append(iid)
            elif sealed.via_channel and sealed.legacy_window:
                (twins_to if sealed.item_id else legacy_to).append(iid)
            elif not sealed.via_channel:
                items_to.append(iid)
        parts: list[BroadcastResult] = []
        if items_to:
            parts.append(
                await self.broadcast_to_space_members(
                    space_id,
                    FederationEventType.SPACE_ITEM,
                    sealed.wire(),
                    only_instances=items_to,
                    as_item=False,
                )
            )
        for iid, note in sealed.notes:
            # v_97 — a mentioned household hears at once (≤ 20 per item).
            if await self.space_member_supports(
                iid, min_version=FederationCapability.MIN_FOR_SPACE_ITEMS
            ):
                parts.append(
                    await self.broadcast_to_space_members(
                        space_id,
                        FederationEventType.SPACE_MENTION_NOTE,
                        note,
                        only_instances=[iid],
                        as_item=False,
                    )
                )
        if legacy_to:
            parts.append(
                await self.broadcast_to_space_members(
                    space_id,
                    event_type,
                    payload,
                    min_proto_version=min_proto_version,
                    legacy_payload=legacy_payload,
                    legacy_below=legacy_below,
                    only_instances=legacy_to,
                    as_item=False,
                )
            )
        if twins_to:
            parts.append(
                await self.broadcast_to_space_members(
                    space_id,
                    event_type,
                    {**payload, LEGACY_TWIN_FIELD: sealed.item_id},
                    min_proto_version=min_proto_version,
                    only_instances=twins_to,
                    as_item=False,
                )
            )
        results = tuple(r for part in parts for r in part.results)
        succeeded = sum(1 for r in results if r.ok)
        return BroadcastResult(
            attempted=len(results),
            succeeded=succeeded,
            failed=len(results) - succeeded,
            results=results,
        )

    async def broadcast_to_space_members(
        self,
        space_id: str,
        event_type: FederationEventType,
        payload: dict,
        *,
        min_proto_version: int | None = None,
        legacy_payload: dict | None = None,
        legacy_below: int | None = None,
        per_peer: Callable[[str, dict], Awaitable[dict]] | None = None,
        only_instances: Collection[str] | None = None,
        whole_space: bool | None = None,
        as_item: bool = True,
    ) -> BroadcastResult:
        """Fan out to every member household of ``space_id``.

        v_97 — a change of ``ITEM_SPECS`` goes as one space item
        (:meth:`_broadcast_as_item`) unless ``as_item`` is ``False`` (the
        item split's own sends). ``whole_space``: the caller's
        ``only_instances`` is the whole space's audience, narrowed only by
        version or seat (so a GFS space's channel — read by every seat — is
        the right place); ``None`` reads it from ``only_instances is None``.
        A targeted send (one household, a subset by role) never says so.

        ``only_instances``, when given, narrows the fan-out to the member
        households it names (still minus bans, still per-peer mesh-routed):
        a household outside it is skipped silently, as if it were not a
        member. Every space read audience is every seated household (P10);
        callers narrow it for a targeted send. It never ADDS a target: a household that
        is not a member of ``space_id`` gets nothing whatever it lists.

        ``per_peer``, when given, is awaited with ``(instance_id, payload)``
        for each target AFTER the legacy variant is picked and
        returns the copy that target receives. For content meant for ONE
        household only — its own v_49 writer cert — so nothing addressed to
        one member ever rides another member's envelope. It must return a
        new dict, never mutate the one it is given.

        ``legacy_payload`` + ``legacy_below``, when both given, send
        ``legacy_payload`` INSTEAD of ``payload`` to a member household whose
        space version is below ``legacy_below`` (:meth:`space_member_supports`
        — its paired row, else the version a mesh-only member claimed; none
        known reads as unsupported, the conservative default). For a
        field an older receiver would mis-handle rather than ignore: the v_41
        ``moderator`` role ships as ``member`` to a v_40 household, which
        drops roles it does not know. Only for payloads that are not signed
        as a whole (the per-peer envelope signature still covers whichever
        variant a peer gets). Every member household gets the same payload
        however it is reached — a caller shipping bulky bytes (a space
        cover) bounds them so they fit the tightest path (the GFS relay).

        Each per-peer ship goes through :meth:`send_with_mesh_fallback`
        so a member whose household is *not* a direct CONFIRMED peer
        (admin-initiated private invite accepted via mesh, post-pairing
        churn, transient unpair) still receives the envelope via
        SPACE_ROUTED when the mesh is wired. Mesh-only members are
        looked up via :meth:`AbstractFederationRepo.list_member_instance_ids`
        — that path skips the ``remote_instances.status = CONFIRMED``
        filter so an unconfirmed-but-reachable member still appears
        in the broadcast set; the per-peer ``send_with_mesh_fallback``
        decides direct vs mesh based on the actual pairing state at
        send time.

        When ``min_proto_version`` is set, member households whose space
        version (:meth:`space_member_version`: the paired row's
        ``proto_version``, else a mesh-only member's mesh claim) is below
        the threshold are skipped silently —
        the outbox never queues, the receiver never sees an unknown
        event_type. Use this for best-effort additions where older
        peers should simply not get the new payload (vs forward-secrecy
        events that MUST always ship and degrade noisily on older
        peers).
        """
        if (
            as_item
            and self._item_sealer is not None
            and sends_as_item(event_type, per_peer=per_peer)
        ):
            split = await self._broadcast_as_item(
                space_id,
                event_type,
                payload,
                min_proto_version=min_proto_version,
                legacy_payload=legacy_payload,
                legacy_below=legacy_below,
                only_instances=only_instances,
                whole_space=(
                    whole_space if whole_space is not None else only_instances is None
                ),
            )
            if split is not None:
                return split
        instance_ids = await self._federation_repo.list_member_instance_ids(
            space_id,
        )
        results: list[DeliveryResult] = []
        #: ``(instance_id, final payload)`` per target, in member order.
        planned: list[tuple[str, dict]] = []
        for iid in instance_ids:
            if iid == self._own_instance_id:
                # ``create_space`` puts the host's OWN row in ``space_instances``,
                # so the query returns the sender itself; sending to self has no
                # ``remote_instances`` row → mesh branch → a wasted
                # ``discover_route(self)`` flood + a false ``no_route`` failure
                # (and a negative cooldown keyed on self) on EVERY broadcast.
                # Skip at the loop — the repo's contract stays "all member
                # households" — and keep self out of attempted/failed/results.
                continue
            if only_instances is not None and iid not in only_instances:
                # Not in the caller's audience — skip, like a non-member.
                continue
            if min_proto_version is not None and not await self.space_member_supports(
                iid,
                min_version=min_proto_version,
            ):
                # Below threshold — silently skip. Best-effort path. Judged by
                # the member's space version: its paired row, else — for a
                # mesh-only member household — the version it claimed over
                # the mesh (``peer_supports`` alone skipped every mesh-only
                # member, so a gated event never reached it). Unknown → skip.
                continue
            peer_payload = payload
            if (
                legacy_payload is not None
                and legacy_below is not None
                # A space member household, possibly mesh-only: judged by its
                # space version (its paired row, else its mesh claim).
                and not await self.space_member_supports(iid, min_version=legacy_below)
            ):
                peer_payload = legacy_payload
            if FILES_FIELD in peer_payload and not await self.space_member_supports(
                iid, min_version=FederationCapability.MIN_FOR_CONTENT_FILE_HASHES
            ):
                # v_85 — the files' hash map only to a household that reads
                # it: an older one's moderation release check refuses a key
                # it does not classify.
                peer_payload = {
                    k: v
                    for k, v in peer_payload.items()
                    if k not in (FILES_FIELD, FILES_SUITE_FIELD)
                }
            if per_peer is not None:
                peer_payload = await per_peer(iid, peer_payload)
            planned.append((iid, peer_payload))
        # v_91 — the mailbox seats behind one GFS whose bytes are the same go
        # to the outbox as ONE multi payload, which uploads it once. The
        # audience is exactly these planned targets (the current member set,
        # narrowed by ``only_instances``): the body key is wrapped to each
        # one's mailbox and nobody else's. Everyone else goes per recipient
        # below, in the original order.
        queued = await self._queue_multi_groups(space_id, event_type, planned)
        # P10 (H1, role-neutral — a member and a follower alike): the
        # households we hold a row for go first; a household with no row of
        # ours is a mesh discovery (up to ~4 s each, one after another), so
        # it goes last, at most MAX_MESH_DISCOVERIES_PER_BROADCAST of them
        # (the rest wait in their deferred queue) — and none at all when it
        # never claimed a version over the mesh either and another household
        # hosts the space (it holds the seat and serves the catch-up; the
        # host itself is never skipped, and a host tries everyone).
        # Trade-off: what no catch-up carries (live location) reaches such
        # a household only from the host's people.
        hosts: frozenset[str] | None = None
        direct: list[tuple[str, dict]] = []
        rowless: list[tuple[str, dict]] = []
        for iid, peer_payload in planned:
            if iid in queued:
                results.append(queued[iid])
                continue
            if iid in self._deferred_mesh_queues or await self._has_row(iid):
                direct.append((iid, peer_payload))
                continue
            if not await self._claimed_over_mesh(iid):
                if hosts is None:
                    hosts = await self._hosts_elsewhere(space_id)
                # Never the host itself: it is the one everyone relies on.
                if hosts and iid not in hosts:
                    results.append(
                        DeliveryResult(
                            instance_id=iid, ok=False, error=DELIVERY_ERROR_HOST_HOP
                        )
                    )
                    continue
            rowless.append((iid, peer_payload))
        # The cap's window starts somewhere else on each broadcast, so no
        # household is always past it.
        if len(rowless) > MAX_MESH_DISCOVERIES_PER_BROADCAST:
            # Per space, so another space's broadcasts never pin it.
            offset = self._mesh_cap_offsets.get(space_id, 0)
            start = offset % len(rowless)
            self._mesh_cap_offsets[space_id] = (
                start + MAX_MESH_DISCOVERIES_PER_BROADCAST
            )
            rowless = rowless[start:] + rowless[:start]
        capped = {
            iid
            for iid, _p in rowless[MAX_MESH_DISCOVERIES_PER_BROADCAST:]
            if iid not in self._deferred_mesh_queues
        }
        for iid, peer_payload in direct + rowless:
            if iid in capped:
                results.append(
                    self._defer_mesh_send(
                        DeliveryResult(
                            instance_id=iid,
                            ok=False,
                            error=DELIVERY_ERROR_MESH_DEFER_FULL,
                        ),
                        space_id=space_id,
                        event_type=event_type,
                        payload=peer_payload,
                    )
                )
                continue
            if iid in self._deferred_mesh_queues:
                # A deferred send to this target is still pending: queue
                # behind it rather than overtake it, so the target sees
                # events in the order they were broadcast. (Two broadcasts
                # racing each other — both past this check, interleaved at
                # the send's ``await`` — have no defined relative order to
                # keep: a cooldown result joins the existing queue in
                # ``_defer_mesh_send``, and a send that got through is
                # already on the wire and cannot be pulled back.)
                results.append(
                    self._enqueue_deferred_mesh_send(
                        iid,
                        space_id=space_id,
                        event_type=event_type,
                        payload=peer_payload,
                    )
                )
                continue
            result = await self.send_with_mesh_fallback(
                to_instance_id=iid,
                event_type=event_type,
                payload=peer_payload,
                space_id=space_id,
            )
            if not result.ok and result.error in DEFERRABLE_MESH_ERRORS:
                # The mesh could not reach this member right now (cooldown,
                # no route, or a failed relay) and the mesh path has no
                # outbox, so without a retry this member never gets the
                # event. Queue it for a bounded, backed-off re-send.
                result = self._defer_mesh_send(
                    result,
                    space_id=space_id,
                    event_type=event_type,
                    payload=peer_payload,
                )
            results.append(result)
        succeeded = sum(1 for r in results if r.ok)
        broadcast = BroadcastResult(
            attempted=len(results),
            succeeded=succeeded,
            failed=len(results) - succeeded,
            results=tuple(results),
        )
        terminal = broadcast.terminal_failures
        if terminal:
            # Two kinds of ``ok=False`` come back from the per-peer send, and
            # only one is a loss:
            #
            # * Direct path (CONFIRMED peer → :meth:`send_event`): the failed
            #   envelope is enqueued to the durable ``federation_outbox``
            #   BEFORE the result is returned, tagged
            #   :data:`DELIVERY_ERROR_QUEUED`. The outbox redelivers when the
            #   peer is back, so the event self-heals — a household that is
            #   briefly unreachable (e.g. the pair-settle window) is NOT
            #   "not reached". Those are deliberately excluded here; warning
            #   for them was false and noisy.
            # * Mesh path (``no_route`` / ``unknown_instance`` /
            #   ``not_confirmed`` / ``routed_send_failed``): there is NO
            #   outbox, so a failed target is a permanent, invisible loss,
            #   and for a mesh-only member that is the ONLY delivery attempt
            #   the event ever gets. (:data:`DEFERRABLE_MESH_ERRORS` are the
            #   exception: a bounded, backed-off re-send is armed above and
            #   reported as :data:`DELIVERY_ERROR_MESH_DEFERRED`, which is
            #   not terminal; they stay here only when the deferral cap is
            #   full.) A durable outbox for space gossip is a larger design
            #   change; until then a WARNING naming the space, the event and
            #   each such peer is the minimum bar, so the loss is
            #   diagnosable rather than silent.
            log.warning(
                "broadcast_to_space_members: space=%s event=%s did not reach "
                "%d/%d member household(s): %s",
                space_id,
                event_type.value,
                len(terminal),
                len(results),
                ", ".join(f"{r.instance_id}={r.error}" for r in terminal),
            )
        return broadcast

    async def _hosts_elsewhere(self, space_id: str) -> frozenset[str]:
        """The households acting as ``space_id``'s host HERE when that is
        not us (P10, H1): they hold every seat's row and serve its catch-up,
        so a household we have no path for is theirs to reach. Empty when we
        host it (we must try everyone), it is unknown, or a lookup failed —
        fail open: the mesh is tried."""
        if self._space_repo is None:
            return frozenset()
        try:
            space = await self._space_repo.get(space_id)
            if space is None:
                return frozenset()
            hosts = frozenset(
                h
                for h in await acting_hosts(
                    self._space_repo,
                    self._space_remote_member_repo,
                    space,
                    own_instance_id=self._own_instance_id,
                )
                if h
            )
        except Exception:
            log.debug("space %s: host lookup failed", space_id, exc_info=True)
            return frozenset()
        if self._own_instance_id in hosts or await serves_as_host(
            self._space_repo, space, own_instance_id=self._own_instance_id
        ):
            # We host it (the owner, or a delegated admin serving as host):
            # nobody else reaches the households we have no path for.
            return frozenset()
        return hosts

    async def holds_space(self, space_id: str) -> bool:
        """Does this household hold a row for ``space_id`` (a seat in it:
        host, member or follower)? Decides whether a route leg we pass on
        is pure transit (``SpaceRoutedHandler._pure_transit``). Fails
        toward ``True`` (no space store wired, a lookup that raised): the
        leg then keeps the ordinary outbox row."""
        if self._space_repo is None:
            return True
        try:
            return await self._space_repo.get(space_id) is not None
        except Exception:
            log.debug("space %s: holds lookup failed", space_id, exc_info=True)
            return True

    async def reaches_host_directly(self, space_id: str) -> bool:
        """Does THIS household reach ``space_id``'s host other than through
        a GFS — a paired row, or a version it claimed over the mesh — or
        host it itself? The media fetch path is decided by this (P10:
        by path, never by role): ``False`` (only a channel or relay seat)
        → the v_83 GFS on-demand fetch; ``True`` → ``SPACE_MEDIA_WANTED``
        to the host. Fail soft to ``False`` (the GFS path needs nothing of
        the host)."""
        try:
            hosts = await self._hosts_elsewhere(space_id)
            if not hosts:
                space = (
                    await self._space_repo.get(space_id)
                    if self._space_repo is not None
                    else None
                )
                return space is not None  # we host it (or serve as host)
            for host in hosts:
                row = await self._federation_repo.get_instance(host)
                if row is not None and row.source is not InstanceSource.SPACE_SESSION:
                    return True
                claim = await self._federation_repo.get_space_member_version(host)
                if claim is not None and claim[0] > 0:
                    return True
        except Exception:
            log.debug("host path lookup failed for %s", space_id, exc_info=True)
        return False

    async def _has_row(self, instance_id: str) -> bool:
        """We hold a ``remote_instances`` row for it (fail-soft: yes)."""
        try:
            return await self._federation_repo.get_instance(instance_id) is not None
        except Exception:
            log.debug("row lookup failed for %s", instance_id, exc_info=True)
            return True

    async def _claimed_over_mesh(self, instance_id: str) -> bool:
        """It claimed a space version over the mesh (fail-soft: yes)."""
        try:
            claim = await self._federation_repo.get_space_member_version(instance_id)
        except Exception:
            log.debug("claim lookup failed for %s", instance_id, exc_info=True)
            return True
        return claim is not None and claim[0] > 0

    async def _queue_multi_groups(
        self,
        space_id: str,
        event_type: FederationEventType,
        planned: list[tuple[str, dict]],
    ) -> dict[str, DeliveryResult]:
        """v_91 — hand the outbox, the only multi sender, every group of two
        or more targets one multi frame may carry: ONE multi payload (random
        id, uuid4 ``msg_id``) and one ref row each, in one transaction; then
        wake it. Returns those targets' results — :data:`DELIVERY_ERROR_QUEUED`,
        self-healing like a failed :meth:`send_event`. Everyone else goes per
        recipient.

        A target is eligible per :meth:`_multi_target`; groups are keyed by
        :func:`_multi_group_key` on its GFS and the payload's content (key
        order aside), so nothing addressed to one member (a ``per_peer``
        copy) rides another's frame.

        Cost: one ``list_instances_in_space`` read per broadcast with ≥ 2
        targets of a multi event type; one mailbox lookup per
        ``space_session`` seat among them and one capability probe per GFS.
        Never raises."""
        done: dict[str, DeliveryResult] = {}
        if (
            event_type not in MULTI_EVENT_TYPES
            or self._transport is None
            or len(planned) < 2
        ):
            return done
        try:
            seats = {
                row.id: row
                for row in await self._federation_repo.list_instances_in_space(space_id)
                if row.source is InstanceSource.SPACE_SESSION
            }
            caps: dict[str, int] = {}
            groups: dict[tuple[str, bytes | str], tuple[dict, list[str]]] = {}
            for iid, peer_payload in planned:
                row = seats.get(iid) if len(seats) >= 2 else None
                target = (
                    None
                    if row is None
                    else await self._multi_target(row, event_type, space_id, caps)
                )
                if target is not None:
                    key = _multi_group_key(target, _group_key(peer_payload))
                    groups.setdefault(key, (peer_payload, []))[1].append(iid)
            ready = [g for g in groups.values() if len(g[1]) >= 2]
            for payload, recipients in ready:
                done.update(
                    await self._queue_multi_payload(
                        space_id, event_type, payload, recipients
                    )
                )
        except Exception as exc:  # noqa: BLE001 — never raises; per recipient
            log.warning(
                "broadcast: space=%s multi queueing failed (%s) — per recipient",
                space_id,
                type(exc).__name__,
            )
        return done

    async def _queue_multi_payload(
        self,
        space_id: str,
        event_type: FederationEventType,
        payload: dict,
        recipients: list[str],
    ) -> dict[str, DeliveryResult]:
        """One multi payload and its ref rows for *recipients*, then wake the
        outbox. A latest-only state supersedes each recipient's older row."""
        state_key = self._state_key(event_type, space_id, payload)
        for iid in recipients:
            # The newest send of this state: an older one still in flight
            # must not drop the row below when it lands.
            self._settle_state_send(
                iid, state_key, self._claim_state_send(iid, state_key)
            )
        written = await self._outbox_repo.enqueue_refs(
            instance_ids=recipients,
            event_type=event_type,
            supersede_key=state_key,
            payload_ref=self._outbox_payload(
                event_type, space_id, payload, msg_id=str(uuid.uuid4())
            ),
        )
        if written:
            self._queued_for_space(space_id)
        if written and self._outbox_wake is not None:
            self._outbox_wake()
        return {
            iid: DeliveryResult(
                instance_id=iid,
                ok=False,
                # Not written: the pairing ended meanwhile.
                error=DELIVERY_ERROR_QUEUED if iid in written else "unknown_instance",
                via="gfs_relay",
            )
            for iid in recipients
        }

    async def _multi_target(
        self,
        row: RemoteInstance,
        event_type: FederationEventType,
        space_id: str,
        caps: dict[str, int],
    ) -> MailboxTarget | None:
        """*row*'s GFS mailbox for *space_id* when a multi frame may carry
        *event_type* to it (v_90) — the one eligibility rule of the broadcast
        and the outbox: an event a receiver takes in a multi frame
        (:data:`MULTI_EVENT_TYPES`), a household with no deferred mesh queue,
        a confirmed ``space_session`` seat whose mailbox (its card: v_89+,
        so every household holding one opens a multi frame) sits on a GFS of
        ours that proved ``envelope_multi``. *caps*
        caches each GFS's capability for the pass. ``None`` → per recipient."""
        assert self._transport is not None
        if (
            event_type not in MULTI_EVENT_TYPES
            or row.id in self._deferred_mesh_queues
            or row.status is not PairingStatus.CONFIRMED
            or row.source is not InstanceSource.SPACE_SESSION
        ):
            return None
        return await self._transport.multi_mailbox_target(row, space_id, caps=caps)

    async def outbox_multi_groups(
        self, entries: list[OutboxEntry]
    ) -> list[list[OutboxEntry]]:
        """:class:`~socialhome.infrastructure.outbox_processor.OutboxMulti` —
        the due outbox rows that go up as ONE multi upload each.

        Only rows of a multi payload (its ``msg_id`` set — never a failed
        send's payload) whose peer passes :meth:`_multi_target`. Grouped by :func:`_multi_group_key` (GFS +
        stored payload), every recipient at most once per group, chunked at
        the GFS's ``max_recipients``; groups of one are left out (they go per
        recipient). Each peer row is read once and each GFS probed once per
        pass. A row the moderation queue no longer wants (``still_wanted``,
        :meth:`attach_outbox_wake`) is left out — it goes single, and the
        delivery callback drops it. A row whose upload already failed
        :data:`MULTI_MAX_TRANSIENT` times (its ``attempts`` — a timeout and a
        raised send count too) ungroups its payload for good
        (``ungroup_payload``): its rows go per row from now on, with the
        host-hop fallback, so a NEVER_DROP multi row cannot hold its seats'
        later content (the outbox ordering gate) on the ceiling backoff."""
        if self._transport is None:
            return []
        still_wanted = (
            self._outbox_still_wanted() if self._outbox_still_wanted else None
        )
        rows: dict[str, RemoteInstance | None] = {}
        caps: dict[str, int] = {}
        buckets: dict[tuple[str, bytes | str], list[list[OutboxEntry]]] = {}
        ungrouped: set[str] = set()
        for entry in entries:
            space_id = entry.space_id
            if entry.msg_id is None or entry.payload_id is None or space_id is None:
                continue
            if entry.payload_id in ungrouped:
                continue
            if entry.attempts >= MULTI_MAX_TRANSIENT:
                ungrouped.add(entry.payload_id)
                await self._outbox_repo.ungroup_payload(entry.payload_id)
                continue
            if entry.instance_id not in rows:
                rows[entry.instance_id] = await self._federation_repo.get_instance(
                    entry.instance_id
                )
            row = rows[entry.instance_id]
            target = (
                None
                if row is None
                else await self._multi_target(row, entry.event_type, space_id, caps)
            )
            if target is None or (
                still_wanted is not None and not await still_wanted(entry)
            ):
                continue
            cap = max(caps.get(multi_caps_key(target), 1), 1)
            chunks = buckets.setdefault(_multi_group_key(target, entry.payload_id), [])
            for chunk in chunks:
                if len(chunk) < cap and all(
                    e.instance_id != entry.instance_id for e in chunk
                ):
                    chunk.append(entry)
                    break
            else:
                chunks.append([entry])
        return [
            c
            for chunks in buckets.values()
            for c in chunks
            if len(c) >= 2 and c[0].payload_id not in ungrouped
        ]

    async def deliver_outbox_multi(
        self, group: list[OutboxEntry]
    ) -> tuple[DeliveryOutcome | RetryAfter, list[OutboxEntry]] | None:
        """:class:`~socialhome.infrastructure.outbox_processor.OutboxMulti` —
        ONE multi upload of *group*'s stored payload, under its ``msg_id``;
        returns the outcome and the rows it applies to.

        A row whose peer is no longer a multi target (removed, no mailbox,
        an older peer) is left out — handed back to go per row — and the
        rest still go up while two or more remain.

        SUCCESS on the relay's acceptance (recorded per household as such,
        never as reachability). A fresh body key *K* per attempt seals the
        body once and is wrapped to each target mailbox's ``kem_pk``. A
        throttled upload waits the GFS's ``Retry-After``
        (:data:`MULTI_THROTTLE_RETRY_S` when it named none); a timeout, a
        ``5xx`` or a transport error is TRANSIENT — the group is retried as
        it is. A payload that is gone or does not unwrap is PERMANENT.
        ``None`` (nothing went up; every row is handed back to go on its own,
        under the same ``msg_id``) when fewer than two targets remain, or
        the GFS refused the upload with any other ``4xx``, or no frame can
        be built (over the top size bucket). The last two mark the payload
        so it is never grouped again (``ungroup_payload``) — the same frame
        would only be refused again."""
        assert self._transport is not None
        first = group[0]
        space_id = first.space_id
        if first.payload_id is None or space_id is None:
            return None
        try:
            stored, payload_json = await self._outbox_payload_json(first.payload_id)
        except ValueError:
            log.warning(
                "outbox: multi payload %s unusable — dropping", first.payload_id
            )
            return DeliveryOutcome.PERMANENT, group
        caps: dict[str, int] = {}
        sent: list[OutboxEntry] = []
        targets: list[MailboxTarget] = []
        for entry in group:
            row = await self._federation_repo.get_instance(entry.instance_id)
            target = (
                None
                if row is None
                else await self._multi_target(row, stored.event_type, space_id, caps)
            )
            if target is not None:
                sent.append(entry)
                targets.append(target)
        if stored.msg_id is None or len(sent) < 2:
            return None
        recipients = [e.instance_id for e in sent]
        key = new_mr_key()
        try:
            body = seal_multi(
                build_multi_envelope(
                    encoder=self._encoder,
                    own_instance_id=self._own_instance_id,
                    event_type=stored.event_type.value,
                    payload_json=payload_json,
                    space_id=space_id,
                    recipients=recipients,
                    msg_id=stored.msg_id,
                ),
                key=key,
            )
            to = [(t, wrap_mr_key(key, t.kem_pk)) for t in targets]
        except ValueError as exc:
            log.info(
                "outbox: multi frame for space=%s goes per row (%s)", space_id, exc
            )
            await self._outbox_repo.ungroup_payload(stored.id)
            return None
        ok, status, retry_after_s = await self._transport.send_multi_mailbox(
            to=to, body=body
        )
        if ok:
            for iid in recipients:
                self.note_relay_accepted(iid)
            return DeliveryOutcome.SUCCESS, sent
        # Instance-level context only — never a mailbox id.
        log.info(
            "outbox: multi upload for %d household(s) of space=%s not taken "
            "(status=%s)",
            len(sent),
            space_id,
            status,
        )
        if status == RELAY_STATUS_THROTTLED:
            return RetryAfter(
                seconds=MULTI_THROTTLE_RETRY_S
                if retry_after_s is None
                else retry_after_s
            ), sent
        if status is not None and 400 <= status < 500:
            # Refused for good (a malformed or oversize upload): the same
            # frame would be refused again — each row goes on its own, and
            # the payload is never grouped again.
            await self._outbox_repo.ungroup_payload(stored.id)
            return None
        return DeliveryOutcome.TRANSIENT, sent

    def _defer_mesh_send(
        self,
        result: DeliveryResult,
        *,
        space_id: str,
        event_type: FederationEventType,
        payload: dict,
    ) -> DeliveryResult:
        """Start a deferred FIFO for a member the mesh could not reach.

        ``result`` is the :data:`DEFERRABLE_MESH_ERRORS` miss. Arms the
        target's single drain task (:meth:`_drain_deferred_mesh_sends`) to
        wake after :meth:`_mesh_retry_delay_s` — the cooldown plus
        :data:`MESH_DEFERRED_SEND_MARGIN_S` — with this broadcast first in
        line. Returns the result to report for that member: a
        :data:`DELIVERY_ERROR_MESH_DEFERRED` result when queued, else
        ``result`` unchanged (stopping, or the target ceiling is full — the
        miss is terminal and the broadcast's WARNING names it).
        """
        target = result.instance_id
        if self._stopping:
            return result
        if target in self._deferred_mesh_queues:
            # A concurrent broadcast to the same target opened the queue
            # while this one awaited its send: join it, never replace it
            # (replacing orphaned the first queue's items and its task).
            return self._enqueue_deferred_mesh_send(
                target, space_id=space_id, event_type=event_type, payload=payload
            )
        if len(self._deferred_mesh_queues) >= MAX_DEFERRED_MESH_TARGETS:
            self._log_deferred_cap(target, "the deferred-target ceiling is full")
            return result
        if self._deferral_refused(
            target, space_id, event_type, _deferred_payload_size(payload)
        ):
            return DeliveryResult(
                instance_id=target, ok=False, error=DELIVERY_ERROR_MESH_DEFER_FULL
            )
        delay_s = self._mesh_retry_delay_s(result, retries_done=0)
        queue: deque[_DeferredMeshSend] = deque()
        wake = asyncio.Event()
        self._deferred_mesh_queues[target] = queue
        self._deferred_mesh_wake[target] = wake
        queued = self._enqueue_deferred_mesh_send(
            target, space_id=space_id, event_type=event_type, payload=payload
        )
        task = asyncio.create_task(
            self._drain_deferred_mesh_sends(target, queue, delay_s=delay_s, wake=wake),
            name=f"fed-mesh-deferred-send[{target}]",
        )
        self._deferred_mesh_tasks[target] = task
        # A capped send (P10 H1) is routine at scale: DEBUG, not one INFO
        # line per household per broadcast.
        log.log(
            logging.DEBUG
            if result.error == DELIVERY_ERROR_MESH_DEFER_FULL
            else logging.INFO,
            "broadcast_to_space_members: space=%s event=%s — mesh cannot"
            " reach %s yet (%s); re-sending in %.1fs",
            space_id,
            event_type.value,
            target,
            result.error,
            delay_s,
        )
        return replace(queued, retry_after_s=delay_s)

    def _enqueue_deferred_mesh_send(
        self,
        target: str,
        *,
        space_id: str,
        event_type: FederationEventType,
        payload: dict,
    ) -> DeliveryResult:
        """Append a broadcast to ``target``'s pending FIFO (which must exist)."""
        queue = self._deferred_mesh_queues[target]
        refused = DeliveryResult(
            instance_id=target, ok=False, error=DELIVERY_ERROR_MESH_DEFER_FULL
        )
        if self._stopping:
            return refused
        if len(queue) >= MAX_DEFERRED_MESH_SENDS_PER_TARGET:
            self._log_deferred_cap(target, "its deferred queue is full")
            return refused
        size = _deferred_payload_size(payload)
        if self._deferral_refused(target, space_id, event_type, size):
            return refused
        queue.append(
            _DeferredMeshSend(
                space_id=space_id,
                event_type=event_type,
                payload=copy.deepcopy(payload),
                snapshot=event_type in DEFERRED_SEND_SNAPSHOT_EVENTS,
                size=size,
            )
        )
        self._deferred_mesh_bytes += size
        self._queued_for_space(space_id)
        return DeliveryResult(
            instance_id=target, ok=False, error=DELIVERY_ERROR_MESH_DEFERRED
        )

    def _deferral_refused(
        self,
        target: str,
        space_id: str,
        event_type: FederationEventType,
        size: int,
    ) -> bool:
        """``True`` (and a WARNING) when a ``size``-byte payload cannot be
        deferred: larger than :data:`MAX_DEFERRED_MESH_PAYLOAD_BYTES`, or past
        the shared :data:`MAX_DEFERRED_MESH_BYTES` budget."""
        if size > MAX_DEFERRED_MESH_PAYLOAD_BYTES:
            log.warning(
                "broadcast_to_space_members: space=%s event=%s — payload of %d"
                " bytes to %s is too large to defer (cap %d); not retried",
                space_id,
                event_type.value,
                size,
                target,
                MAX_DEFERRED_MESH_PAYLOAD_BYTES,
            )
            return True
        if self._deferred_mesh_bytes + size > MAX_DEFERRED_MESH_BYTES:
            self._log_deferred_cap(
                target,
                f"the deferred byte budget ({MAX_DEFERRED_MESH_BYTES} bytes) is full",
            )
            return True
        return False

    def _release_deferred(self, items: Iterable[_DeferredMeshSend]) -> None:
        for item in items:
            self._deferred_mesh_bytes = max(0, self._deferred_mesh_bytes - item.size)
            # Sent or dropped: the sync status's "Not sent yet" may move.
            self._queued_for_space(item.space_id)

    def _log_deferred_cap(self, target: str, why: str) -> None:
        if target in self._deferred_mesh_cap_logged:
            return
        self._deferred_mesh_cap_logged.add(target)
        log.warning(
            "broadcast_to_space_members: not deferring more sends to %s —"
            " %s; further broadcasts to it are lost until it drains",
            target,
            why,
        )

    def _mesh_retry_delay_s(self, miss: DeliveryResult, *, retries_done: int) -> float:
        """Wait before re-send ``retries_done + 1`` after the mesh ``miss``.

        Never inside the target's negative route cooldown (a re-send there
        would not even probe): the larger of the backoff floor for this
        re-send, the cooldown ``miss`` reported, and the cooldown the route
        service holds now — plus :data:`MESH_DEFERRED_SEND_MARGIN_S`.
        """
        floor = MESH_DEFERRED_RETRY_BACKOFF_S[
            min(retries_done, len(MESH_DEFERRED_RETRY_BACKOFF_S) - 1)
        ]
        cooldown = 0.0
        if self._route_service is not None:
            cooldown = self._route_service.cooldown_remaining(miss.instance_id)
        wait = max(floor, miss.retry_after_s or 0.0, cooldown, 0.0)
        return wait + MESH_DEFERRED_SEND_MARGIN_S

    def on_route_learned(self, target: str) -> None:
        """A route to ``target`` was just cached: drain its deferred queue now.

        Registered with :meth:`RouteDiscoveryService.add_route_learned_listener`
        by :meth:`attach_mesh`. Synchronous and cheap — it only wakes the
        target's drain task, if one is waiting.
        """
        self._wake_deferred_mesh_send(target)

    async def _on_connection_reachable(self, event: ConnectionReachable) -> None:
        """A peer answered again after being unreachable: if broadcasts to
        it are deferred, re-send them now rather than after the backoff
        (:meth:`send_with_mesh_fallback` takes the direct path for it)."""
        self._wake_deferred_mesh_send(event.instance_id)

    def _wake_deferred_mesh_send(self, target: str) -> None:
        wake = self._deferred_mesh_wake.get(target)
        if wake is not None:
            wake.set()

    async def _drain_deferred_mesh_sends(
        self,
        target: str,
        queue: deque[_DeferredMeshSend],
        *,
        delay_s: float,
        wake: asyncio.Event,
    ) -> None:
        """The one drain task for ``target``: wait, then send its FIFO in order.

        ``queue`` (and ``wake``) are handed in, not looked up, so this task
        only ever drains the queue it was created for. Each pass sends from
        the head: a delivered (or deliberately dropped) item is popped and
        the next one goes; a :data:`DEFERRABLE_MESH_ERRORS` miss keeps the
        head where it is — nothing overtakes it — and backs off
        (:meth:`_mesh_retry_delay_s`). ``wake`` (a route to ``target`` was
        learned, or ``target`` became reachable again) cuts a wait short. After
        ``len(MESH_DEFERRED_RETRY_BACKOFF_S)`` re-sends in a row miss, the
        whole queue is given up with one WARNING naming each event and its
        space. A non-snapshot item re-reads membership before every attempt
        (space content goes to members only). Never raises out of the task
        except ``CancelledError`` from :meth:`stop`.
        """
        retries_done = 0
        try:
            while True:
                try:
                    await asyncio.wait_for(wake.wait(), timeout=delay_s)
                except TimeoutError:
                    pass
                miss: DeliveryResult | None = None
                while queue:
                    miss = await self._deferred_send_one(target, queue[0])
                    if miss is not None:
                        break
                    self._release_deferred((queue.popleft(),))
                    retries_done = 0  # progress: a fresh budget for the rest
                # Cleared AFTER the pass, not before: the pass's own sends
                # re-discover the route, and a route they cache fires
                # ``on_route_learned`` for this very target. Honouring that
                # wake would skip the backoff and turn the budget into a
                # flood per tick. A wake that arrives while we wait is kept.
                wake.clear()
                if not queue:
                    return
                assert miss is not None
                retries_done += 1
                if retries_done >= len(MESH_DEFERRED_RETRY_BACKOFF_S):
                    log.warning(
                        "broadcast_to_space_members: giving up on %d deferred"
                        " send(s) to %s after %d re-sends — the mesh still"
                        " cannot reach it (%s): %s",
                        len(queue),
                        target,
                        retries_done,
                        miss.error,
                        ", ".join(f"{q.event_type.value}@{q.space_id}" for q in queue),
                    )
                    self._release_deferred(queue)
                    queue.clear()
                    return
                delay_s = self._mesh_retry_delay_s(miss, retries_done=retries_done)
                log.info(
                    "broadcast_to_space_members: %d deferred send(s) to %s"
                    " still blocked (%s); re-send %d/%d in %.1fs",
                    len(queue),
                    target,
                    miss.error,
                    retries_done + 1,
                    len(MESH_DEFERRED_RETRY_BACKOFF_S),
                    delay_s,
                )
        finally:
            # No ``await`` between the empty check above and this: a
            # broadcast cannot slip an item into a queue we are discarding.
            # Only the task that owns the slot clears it — never a stale one.
            if self._deferred_mesh_tasks.get(target) is asyncio.current_task():
                self._release_deferred(queue)
                self._deferred_mesh_queues.pop(target, None)
                self._deferred_mesh_tasks.pop(target, None)
                self._deferred_mesh_wake.pop(target, None)
                self._deferred_mesh_cap_logged.discard(target)

    async def _deferred_send_one(
        self, target: str, item: _DeferredMeshSend
    ) -> DeliveryResult | None:
        """Send one deferred item.

        Returns the miss when the mesh still cannot reach ``target``
        (:data:`DEFERRABLE_MESH_ERRORS` — keep the item, back off), else
        ``None``: delivered, handed to the outbox, deliberately dropped
        (no longer a member / banned), or lost to a failure a retry cannot
        fix (logged).
        """
        try:
            if item.snapshot:
                # Delivered as of broadcast time — but never to a household
                # banned from the space since.
                if await self._federation_repo.is_instance_banned_from_space(
                    item.space_id, target
                ):
                    log.warning(
                        "broadcast_to_space_members: space=%s event=%s — %s"
                        " was banned meanwhile; dropping the deferred re-send",
                        item.space_id,
                        item.event_type.value,
                        target,
                    )
                    return None
            else:
                # ``list_member_instance_ids`` already excludes bans.
                members = await self._federation_repo.list_member_instance_ids(
                    item.space_id
                )
                if target not in members:
                    log.warning(
                        "broadcast_to_space_members: space=%s event=%s — %s is"
                        " no longer a member; dropping the deferred re-send",
                        item.space_id,
                        item.event_type.value,
                        target,
                    )
                    return None
            result = await self.send_with_mesh_fallback(
                to_instance_id=target,
                event_type=item.event_type,
                payload=item.payload,
                space_id=item.space_id,
            )
        except Exception:
            log.warning(
                "broadcast_to_space_members: space=%s event=%s — deferred"
                " re-send to %s failed",
                item.space_id,
                item.event_type.value,
                target,
                exc_info=True,
            )
            return None
        # QUEUED: the member became a direct peer meanwhile and the durable
        # outbox owns it now — not a loss.
        if result.ok or result.error == DELIVERY_ERROR_QUEUED:
            return None
        if result.error in DEFERRABLE_MESH_ERRORS:
            return result
        log.warning(
            "broadcast_to_space_members: space=%s event=%s did not reach"
            " member household %s on the deferred re-send: %s",
            item.space_id,
            item.event_type.value,
            target,
            result.error,
        )
        return None

    async def stop(self) -> None:
        """Refuse new deferred sends and sync streams, cancel the pending
        ones, close every sync session, and wait for them all.

        Idempotent. Like ``SpaceRoutedHandler.stop`` this is cancel-and-gather
        over ad-hoc, self-removing tasks — there is no loop to drain. App
        cleanup awaits it before the routed handler and the transport stop,
        since a deferred send rides both, and before the database closes,
        which the §25.6 streams we serve and the chunk drains of the ones we
        receive both use (F8).
        """
        self._stopping = True
        # An inbound event waiting for its second try gets it now.
        await self._inbound_retry.stop()
        tasks = [
            t
            for t in (
                *self._deferred_mesh_tasks.values(),
                *self._mesh_claim_answer_tasks,
                # The §25.6 streams we serve read the database app cleanup
                # closes right after (F8): ended here, mid-stream — the
                # requester's next BEGIN re-streams what it missed.
                *self._sync_stream_tasks,
            )
            if not t.done()
        ]
        for task in tasks:
            task.cancel()
        if self._sync_manager is not None:
            # Requester-side drains apply chunks to the database too: every
            # sync session closes (its RTC handle with it, a clean EOF for
            # the peer) and its drain is awaited with the rest (F8).
            tasks.extend(self._sync_manager.close_all())
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._deferred_mesh_queues.clear()
        self._deferred_mesh_tasks.clear()
        self._deferred_mesh_wake.clear()
        self._deferred_mesh_bytes = 0
        self._deferred_mesh_cap_logged.clear()

    # ─── Inbound ──────────────────────────────────────────────────────────

    async def handle_inbound_envelope(
        self,
        inbox_id: str,
        raw_body: bytes,
    ) -> dict:
        """§24.11 validation pipeline for an inbound federation inbox.

        Delegates to :class:`InboundPipeline` — a composable middleware
        chain where each step (JSON parse → instance lookup → timestamp
        check → signature verify → replay check → decrypt → idempotency
        → ban check → persist replay) is an independently-testable
        async callable. See ``federation/inbound_validator.py``.

        Returns ``{"status": "ok"}`` on success.
        Raises ``ValueError`` on any validation failure (caller returns 400/403).
        """
        if self._inbound_pipeline is None:
            self._inbound_pipeline = self._build_inbound_pipeline()

        pipeline: InboundPipeline = self._inbound_pipeline  # type: ignore[assignment]
        ctx = InboundContext(raw_body=raw_body, inbox_id=inbox_id)
        started = time.monotonic()
        validated: float | None = None
        try:
            result = await pipeline.run(ctx)
            validated = time.monotonic()

            # Early-response means a step (e.g. idempotency) short-circuited
            # — always after the signature check and the decrypt (``drop``).
            if ctx.early_response is None and ctx.event is not None:
                # Dispatch the validated event.
                await self._dispatch_event(ctx.event)
        finally:
            _warn_if_slow_inbox(ctx, started, validated)

        if (
            # Only once the payload opened under the pair key (the decrypt
            # step builds ``ctx.event``) — whatever drops a step may add.
            ctx.event is not None
            and getattr(ctx.instance, "source", None) is InstanceSource.SPACE_SESSION
        ):
            # A household met through a GFS proves the web address it
            # announced with one small envelope before any media goes
            # there — the same receipt a media body gets, for every
            # validated envelope whatever the gates after decrypt decided
            # (a dropped one must answer like a dispatched one).
            return {**result, **self._web_receipt_for(ctx)}
        return result

    async def validate_inbound_rtc(
        self,
        instance_id: str,
        raw_body: bytes,
        *,
        transport: str = "",
        multi: bool = False,
    ) -> InboundContext:
        """Run the §24.11 RTC validation pipeline WITHOUT dispatching.

        Resolves the sender by ``instance_id`` (already known from the
        peer connection) instead of ``inbox_id``, runs the full
        validation chain (parse → lookup → timestamp → sig verify →
        replay → decrypt → idempotency → ban → persist replay →
        deprovisioned-author), and returns the populated
        :class:`InboundContext`. ``ctx.event`` is the validated event
        (or ``None`` if a step set ``ctx.early_response``).

        Shared by :meth:`handle_inbound_rtc` (which then dispatches) and
        :meth:`handle_inbound_media_frame` (which attaches the decrypted
        chunk bytes before dispatch). Keeping the chain identical means
        the binary media path inherits replay, ban, and idempotency
        protection unchanged.
        """
        if self._rtc_inbound_pipeline is None:
            self._rtc_inbound_pipeline = self._build_rtc_inbound_pipeline()
        pipeline: InboundPipeline = self._rtc_inbound_pipeline  # type: ignore[assignment]
        ctx = InboundContext(
            raw_body=raw_body,
            instance_id=instance_id,
            transport=transport,
        )
        ctx.multi_frame = multi
        await pipeline.run(ctx)
        return ctx

    async def handle_inbound_rtc(
        self,
        instance_id: str,
        raw_body: bytes,
        *,
        transport: str = "",
        multi: bool = False,
    ) -> dict:
        """§24.11 validation pipeline for a WebRTC DataChannel frame.

        Same pipeline as :meth:`handle_inbound_envelope` but resolves
        the sender by ``instance_id`` (already known from the peer
        connection) instead of ``inbox_id``.

        ``transport`` names the carrier when it is not a live wire —
        :data:`~socialhome.federation.inbound_validator.TRANSPORT_GFS_RELAY`
        for an envelope the connection server queued and replayed later,
        which widens the timestamp step's skew budget accordingly.

        ``multi`` (v_91) marks a multi-recipient frame our mailbox opened
        (its wrap under our mailbox key, then the body): the pipeline then
        requires our tag in the ``"*:"`` audience and a named space, and
        takes the payload as-is (the body seal covered it). Only the mailbox
        leg sets it.
        """
        if not transport:
            if self._routed_handler is not None and not await self._holds_row(
                instance_id
            ):
                # v_98 — the link of a member household we hold no row for
                # carries one-hop SPACE_ROUTED envelopes only, judged as one
                # a relay hands us (never the §24.11 chain: there is no row
                # to verify or open it against).
                try:
                    frame = _loads(raw_body)
                except ValueError:
                    frame = None
                if await self._routed_handler.receive_direct(instance_id, frame):
                    self.touch_seat_link(instance_id)
                elif self._transport is not None:
                    # Not a frame such a link carries — the far end holds a
                    # row for us we don't hold for it (or sends junk):
                    # closed, so both take their usual carriers (Fable
                    # M1 / M3). Opened again on demand.
                    await self._transport.close_peer(instance_id)
                return {"status": "ok"}
            # A live frame on a seat's link keeps it from the idle close
            # (N4), as a media frame does.
            self.touch_seat_link(instance_id)
        ctx = await self.validate_inbound_rtc(
            instance_id,
            raw_body,
            transport=transport,
            multi=multi,
        )

        if ctx.early_response is not None:
            return ctx.early_response

        if ctx.event is not None:
            await self._dispatch_event(ctx.event)

        return {"status": "ok"}

    async def handle_inbound_media_frame(
        self,
        instance_id: str,
        header_bytes: bytes,
        payload_bytes: bytes,
    ) -> dict:
        """Validate + decrypt one binary media frame, then dispatch.

        Inbound entry point for the ``fed-media-v1`` channel. The frame
        header is a signed federation envelope carrying the chunk
        metadata as its (encrypted) payload; ``payload_bytes`` is the
        AES-256-GCM-encrypted chunk bound to that envelope by a
        ``chunk_sha256`` field inside the signed+encrypted metadata.

        Flow:

        1. Run the full §24.11 pipeline on the header (origin auth via
           Ed25519, replay, timestamp, ban, decrypt metadata). Honour
           ``ctx.early_response`` (idempotency / deprovisioned-author)
           exactly like dispatch would — skip assembly on a short-circuit.
        2. Validate ``media_frame_suite`` (absent from a v_14..v_80
           sender: v1) and ``media_aead_suite`` against their supported
           sets — no default fallback (CLAUDE.md crypto-suite rule).
        3. Decrypt the chunk under the directional receive key.
        4. Verify ``sha256(plaintext) == chunk_sha256`` (constant-time).
           Because the hash lives inside the signature-covered encrypted
           metadata, this binds the binary payload to the signed
           envelope: tamper the bytes → hash mismatch; tamper the hash →
           GCM tag / signature failure.
        5. Attach the raw bytes to the event and dispatch through the
           SAME registry the JSON media events use — no new dispatch
           surface; the handlers prefer ``event.media_bytes`` over the
           base64 ``bytes_b64``.

        Raises :class:`ValueError` (or
        :class:`~socialhome.federation.media_framing.UnsupportedMediaAeadSuite`)
        on any validation failure so the transport logs + drops the frame.
        """
        # Inbound use keeps a seat's link from the idle close (A4) and
        # moves it to the end of the LRU (final review M4).
        self.touch_seat_link(instance_id)
        ctx = await self.validate_inbound_rtc(instance_id, header_bytes)
        return await self._finish_media_frame(ctx, payload_bytes, wire_frame_suite=None)

    async def handle_inbound_media_https(self, inbox_id: str, body: bytes) -> dict:
        """Validate + decrypt one binary media body POSTed to the inbox
        ``/federation/inbox/{inbox_id}`` (proto v_81), then dispatch.

        The body is the magic, a frame-suite byte and exactly one
        ``fed-media-v1`` frame
        (:func:`~socialhome.federation.media_framing.decode_body`): the
        signed envelope header, then the sealed chunk. The header runs the
        JSON inbox's §24.11 chain (:meth:`_build_media_https_pipeline` —
        the same steps plus a media-only event-type gate); the chunk then
        takes the same tail as a channel frame (:meth:`_finish_media_frame`),
        with the signed ``media_frame_suite`` required and equal to the
        suite byte — a new surface has no sender that predates it.

        Raises :class:`ValueError` on any refusal (the route maps it to a
        generic status).
        """
        try:
            wire_suite, frame = decode_body(body)
        except MediaFramingError as exc:
            raise ValueError(f"Invalid media frame: {exc}") from exc
        if self._media_https_inbound_pipeline is None:
            self._media_https_inbound_pipeline = self._build_media_https_pipeline()
        pipeline: InboundPipeline = self._media_https_inbound_pipeline  # type: ignore[assignment]
        ctx = InboundContext(raw_body=frame.header, inbox_id=inbox_id)
        await pipeline.run(ctx)
        # The pipeline has persisted this msg_id in the replay cache BEFORE
        # the chunk is checked against ``chunk_sha256`` below, so a body
        # whose chunk then fails burns its msg_id. That is acceptable: the
        # sender's fallback for a refused body is a NEW envelope (the JSON
        # chunk, fresh msg_id), whose part lands under the same transfer key
        # and index (a re-send overwrites its part, the assembled file is
        # write-once), so nothing legitimate is lost or applied twice.
        result = await self._finish_media_frame(
            ctx, frame.payload, wire_frame_suite=wire_suite
        )
        return {**result, **self._web_receipt_for(ctx)}

    def _web_receipt_for(self, ctx: InboundContext) -> dict:
        """I3: the answer's proof that this inbox holds the pair's key —
        a MAC over the validated envelope's ``msg_id`` under the session
        key it was sealed with (:func:`~socialhome.federation.web_address
        .web_receipt`). The same for every validated body, whatever the
        gates after decrypt decided. ``{}`` when it can't be made."""
        msg_id = ctx.envelope.get("msg_id") if isinstance(ctx.envelope, dict) else None
        if ctx.instance is None or not isinstance(msg_id, str):
            return {}
        try:
            key = self._key_manager.decrypt(ctx.instance.key_remote_to_self)
        except Exception:
            log.warning(
                "web receipt for %s not made: session key unreadable",
                getattr(ctx.instance, "from_instance", None)
                or getattr(ctx.instance, "id", "?"),
                exc_info=True,
            )
            return {}
        return {WEB_RECEIPT_FIELD: web_receipt(key, msg_id)}

    async def handle_inbound_media_relay(
        self,
        media_body: bytes,
        *,
        transport: str = TRANSPORT_GFS_RELAY,
    ) -> dict:
        """Validate + decrypt one binary media body that the GFS relay
        delivered (v_87), then dispatch — a media chunk, or a space
        event too large for a JSON relay envelope, whose payload the
        pipeline opens from the frame's bytes (:meth:`_open_framed_event`).

        *media_body* is the inbox media body (``\\x00SHM``, the suite byte,
        one ``fed-media-v1`` frame) the caller opened from a ``\\x00SHR``
        frame sealed to our key-wrap key. The sender's ``from_instance`` is
        read from the signed header only to LOOK UP its row (as for a relayed
        JSON envelope); the pipeline then requires that row's key to have
        signed these exact bytes. The header runs
        :meth:`_build_media_relay_pipeline` with
        ``transport = TRANSPORT_GFS_RELAY`` (peer-class and relay-opt-in gates,
        the relay's timestamp window, signature, replay, decrypt, idempotency,
        ban), then the shared tail :meth:`_finish_media_frame` with the body's
        suite byte bound to the signed ``media_frame_suite`` — exactly the
        inbox's checks. Raises :class:`ValueError` on any refusal.
        """
        try:
            wire_suite, frame = decode_body(media_body)
        except MediaFramingError as exc:
            raise ValueError(f"Invalid media frame: {exc}") from exc
        try:
            claimed = _loads(frame.header).get("from_instance")
        except Exception as exc:
            raise ValueError("Invalid media frame header") from exc
        if not isinstance(claimed, str) or not claimed:
            raise ValueError("relayed media frame names no sender")
        if self._media_relay_inbound_pipeline is None:
            self._media_relay_inbound_pipeline = self._build_media_relay_pipeline()
        pipeline: InboundPipeline = self._media_relay_inbound_pipeline  # type: ignore[assignment]
        ctx = InboundContext(
            raw_body=frame.header,
            instance_id=claimed,
            transport=transport,
            frame_payload=frame.payload,
            frame_suite=wire_suite,
        )
        await pipeline.run(ctx)
        if (
            ctx.early_response is None
            and ctx.event is not None
            and ctx.event.event_type not in MEDIA_HTTPS_EVENT_TYPES
        ):
            # v_87 — a framed event: the pipeline opened its bytes into its
            # payload and ran every gate on it; dispatched like any event.
            await self._dispatch_event(ctx.event)
            return {"status": "ok"}
        return await self._finish_media_frame(
            ctx, frame.payload, wire_frame_suite=wire_suite
        )

    async def _finish_media_frame(
        self,
        ctx: InboundContext,
        payload_bytes: bytes,
        *,
        wire_frame_suite: str | None,
    ) -> dict:
        """The tail both binary media transports share, after the §24.11
        pipeline validated the header: honour an early response, check the
        frame and AEAD suites, decrypt the chunk, verify its
        ``chunk_sha256`` binding and dispatch it with ``media_bytes``.

        ``wire_frame_suite`` is the suite an HTTPS body named in its suite
        byte: the signed ``media_frame_suite`` is then required and must
        equal it (the byte is not signed — this binds it). On the channel
        (``None``) a frame without the field comes from a v_14..v_80 sender
        and is :data:`~socialhome.federation.media_framing.MEDIA_FRAME_SUITE_V1`.
        """
        if ctx.early_response is not None:
            return ctx.early_response
        event = ctx.event
        if (
            event is None
        ):  # pragma: no cover — pipeline always sets event or early_response
            return {"status": "ok"}
        raw = self._open_frame_bytes(
            ctx, payload_bytes, wire_frame_suite=wire_frame_suite
        )
        await self._dispatch_event(replace(event, media_bytes=raw))
        return {"status": "ok"}

    def _open_frame_bytes(
        self,
        ctx: InboundContext,
        payload_bytes: bytes,
        *,
        wire_frame_suite: str | None,
    ) -> bytes:
        """The plaintext bytes of a binary frame whose header the §24.11
        pipeline validated and decrypted: frame and AEAD suites checked,
        the bytes decrypted under the directional session key and matched
        against the signed ``chunk_sha256``. Raises on any mismatch."""
        event = ctx.event
        meta = (
            event.payload
            if event is not None and isinstance(event.payload, dict)
            else {}
        )
        frame_suite = meta.get("media_frame_suite")
        if frame_suite is None and wire_frame_suite is None:
            frame_suite = MEDIA_FRAME_SUITE_V1
        if frame_suite not in SUPPORTED_MEDIA_FRAME_SUITES:
            raise UnsupportedMediaFrameSuite(
                f"unknown media_frame_suite: {frame_suite!r}",
            )
        if wire_frame_suite is not None and frame_suite != wire_frame_suite:
            raise UnsupportedMediaFrameSuite(
                f"media_frame_suite {frame_suite!r} does not match the body's "
                f"{wire_frame_suite!r}",
            )
        suite = meta.get("media_aead_suite")
        if suite not in SUPPORTED_MEDIA_AEAD_SUITES:
            raise UnsupportedMediaAeadSuite(
                f"unknown media_aead_suite: {suite!r}",
            )
        # The pipeline already decrypted the metadata payload with this
        # same directional key, so it is known-good here — no second
        # try/except needed.
        session_key = self._key_manager.decrypt(ctx.instance.key_remote_to_self)
        try:
            raw = self._encoder.decrypt_bytes(payload_bytes, session_key)
        except Exception as exc:
            raise ValueError(f"Failed to decrypt media chunk: {exc}") from exc
        actual = b64url_encode(hashlib.sha256(raw).digest())
        if not _digest_matches(meta.get("chunk_sha256"), actual):
            raise ValueError("media chunk sha256 mismatch")
        return raw

    async def _dispatch_event(self, event: FederationEvent) -> None:
        """Route a validated inbound event to registered handlers.

        Handlers register themselves via attach_* methods on the event dispatcher.
        This eliminates if/elif chains and None checks — each handler is only
        invoked if it was registered.
        """
        log.debug(
            "federation event from=%s type=%s space=%s",
            event.from_instance,
            event.event_type,
            event.space_id,
        )

        if self._host_contact is not None and event.space_id:
            # In memory, O(1) — clears a silent host only (v_92).
            self._host_contact.heard_from(event.space_id, event.from_instance)
        await self._event_registry.dispatch(event)
        if (
            self._space_applied is not None
            and event.space_id
            and event.event_type not in _FILE_TRAFFIC
        ):
            # After the handlers: the row this event carried is stored.
            try:
                self._space_applied(event.space_id)
            except Exception:
                log.warning(
                    "marking space %s for its file check failed",
                    event.space_id,
                    exc_info=True,
                )

    def _register_default_handlers(self) -> None:
        """Register built-in event handlers available in all configurations.

        Optional services register additional handlers via attach_* methods.
        """
        # Space config — always active
        self._event_registry.register(
            FederationEventType.SPACE_CONFIG_CHANGED,
            self._handle_space_config_changed,
        )

        # Pairing intro relay — always active
        self._event_registry.register(
            FederationEventType.PAIRING_INTRO_RELAY,
            self._handle_pairing_intro_relay,
        )

        # Direct DataChannel sync handlers — always active
        self._event_registry.register(
            FederationEventType.SPACE_SYNC_BEGIN,
            self._handle_space_sync_begin,
        )
        self._event_registry.register(
            FederationEventType.SPACE_SYNC_OFFER,
            self._handle_space_sync_offer,
        )
        self._event_registry.register(
            FederationEventType.SPACE_SYNC_ANSWER,
            self._handle_space_sync_answer,
        )
        self._event_registry.register(
            FederationEventType.SPACE_SYNC_ICE,
            self._handle_space_sync_ice,
        )
        self._event_registry.register(
            FederationEventType.SPACE_SYNC_DIRECT_READY,
            self._handle_space_sync_direct_ready,
        )
        self._event_registry.register(
            FederationEventType.SPACE_SYNC_DIRECT_FAILED,
            self._handle_space_sync_direct_failed,
        )
        self._event_registry.register(
            FederationEventType.SPACE_SYNC_REQUEST_MORE,
            self._handle_space_sync_request_more,
        )
        self._event_registry.register(
            FederationEventType.SPACE_SYNC_CHUNK,
            self._handle_space_sync_chunk,
        )
        self._event_registry.register(
            FederationEventType.SPACE_SYNC_COMPLETE,
            self._handle_space_sync_complete,
        )
        self._event_registry.register(
            FederationEventType.INSTANCE_SYNC_STATUS,
            self._handle_instance_sync_status,
        )

        # Peer home-location update — always active
        self._event_registry.register(
            FederationEventType.LOCAL_HOME_LOCATION_CHANGED,
            self._on_local_home_location_changed,
        )

        # Inbound media validation — strip non-conforming file_meta from
        # post payloads so the text is kept but invalid media is dropped.
        for _evt in (
            FederationEventType.SPACE_POST_CREATED,
            FederationEventType.SPACE_POST_UPDATED,
        ):
            self._event_registry.register(_evt, self._validate_inbound_media)

    # ─── Event handler dispatch (registry pattern) ───────────────────────────

    async def _handle_space_config_changed(self, event: FederationEvent) -> None:
        if event.space_id:
            await self._bus.publish(
                SpaceConfigChanged(
                    space_id=event.space_id,
                    event_type=event.event_type.value,
                    payload=event.payload,
                    sequence=int(event.payload.get("sequence", 0)),
                )
            )

    async def _validate_inbound_media(self, event: FederationEvent) -> None:
        """Validate ``file_meta`` in SPACE_POST_CREATED / SPACE_POST_UPDATED.

        On failure the ``file_meta`` key is stripped from the payload so
        downstream handlers still receive the post text. A warning is logged
        so operators can spot non-conforming peers.
        """
        file_meta = event.payload.get("file_meta")
        if file_meta is None:
            return
        try:
            validate_inbound_media_meta(file_meta)
        except ValueError as exc:
            log.warning(
                "Stripping invalid file_meta from %s (from=%s): %s",
                event.event_type,
                event.from_instance,
                exc,
            )
            event.payload.pop("file_meta", None)

    async def _on_local_home_location_changed(self, event: FederationEvent) -> None:
        """Inbound LOCAL_HOME_LOCATION_CHANGED: update peer row + publish PeerHomeChanged."""
        if "latitude" not in event.payload or "longitude" not in event.payload:
            log.warning(
                "LOCAL_HOME_LOCATION_CHANGED from %s missing latitude/longitude",
                event.from_instance,
            )
            return
        lat_raw = event.payload["latitude"]
        lon_raw = event.payload["longitude"]
        # Both-null = revoke signal: peer asks us to clear our copy.
        if lat_raw is None and lon_raw is None:
            latitude: float | None = None
            longitude: float | None = None
        elif lat_raw is None or lon_raw is None:
            log.warning(
                "LOCAL_HOME_LOCATION_CHANGED from %s has asymmetric nulls; ignored",
                event.from_instance,
            )
            return
        else:
            # Kept only as the ~3 km cell centre — an older peer still
            # sends its 4 dp home.
            coarse = coarse_home_for_peer_or_none(lat_raw, lon_raw)
            if coarse is None:
                log.warning(
                    "LOCAL_HOME_LOCATION_CHANGED from %s has invalid coordinates",
                    event.from_instance,
                )
                return
            latitude, longitude = coarse
        await self._federation_repo.update_instance_home(
            event.from_instance,
            latitude=latitude,
            longitude=longitude,
        )
        await self._bus.publish(
            PeerHomeChanged(
                instance_id=event.from_instance,
                latitude=latitude,
                longitude=longitude,
            ),
        )

    # ─── Domain-event subscribers (outbound fan-out) ─────────────────────────

    async def _on_local_home_location_updated(
        self,
        event: LocalHomeLocationUpdated,
    ) -> None:
        """Fan out LOCAL_HOME_LOCATION_CHANGED to every **social** peer at
        proto_version >= 5 that has share_home enabled — the home as the
        ~3 km cell centre (``coarse_home_for_peer``), never the 4 dp one.

        ``list_social_instances`` and not ``list_instances`` — the raw
        list includes ``space_session`` rows, i.e. households we met
        through an invite link. Our home GPS coordinates are not part of
        "you joined my space"; sending them there would hand a stranger
        the family's street. (``share_home`` also defaults False on those
        rows, so this is belt and braces — deliberately, because the
        default is a one-line edit away from flipping back.)
        """
        peers = await self._federation_repo.list_social_instances()
        # Only the ~3 km cell centre leaves the household, never the 4 dp
        # home; no (or no usable) home is the both-null revoke.
        coarse = coarse_home_for_peer_or_none(event.latitude, event.longitude)
        payload = {
            "latitude": coarse[0] if coarse else None,
            "longitude": coarse[1] if coarse else None,
        }
        for peer in peers:
            if not peer.share_home:
                continue
            if not await self.peer_supports(
                peer.id,
                min_version=FederationCapability.MIN_FOR_HOME_LOCATION_BROADCAST,
            ):
                continue
            # Serial fanout: send_event does inline HTTP I/O; gather() would
            # parallelise at the cost of more complex error handling — acceptable
            # for the typical 1-3 peer count of a home instance.
            await self.send_event(
                to_instance_id=peer.id,
                event_type=FederationEventType.LOCAL_HOME_LOCATION_CHANGED,
                payload=payload,
            )

    async def _handle_pairing_intro_relay(self, event: FederationEvent) -> None:
        """§11.9 friend-of-friend introduction request."""
        target = str(event.payload.get("target_instance_id") or "")
        message = str(event.payload.get("message") or "")[:500]
        log.info(
            "PAIRING_INTRO_RELAY: %s wants to introduce %s (via us)",
            event.from_instance,
            target,
        )
        await self._bus.publish(
            PairingIntroRelayReceived(
                from_instance=event.from_instance,
                target_instance_id=target,
                message=message,
            )
        )

    async def _handle_dm_relay(self, event: FederationEvent) -> None:
        if self._dm_routing_service is not None:
            outcome = await self._dm_routing_service.handle_inbound_relay(event)
            log.debug(
                "DM_RELAY %s from %s → %s",
                event.payload.get("message_id"),
                event.from_instance,
                outcome,
            )

    async def _handle_dm_user_typing(self, event: FederationEvent) -> None:
        if self._typing_service is not None:
            await self._typing_service.handle_remote_typing(event)

    async def _handle_presence_updated(self, event: FederationEvent) -> None:
        if self._presence_service is not None:
            await self._presence_service.apply_remote(
                from_instance=event.from_instance,
                payload=event.payload,
            )
        else:
            log.debug(
                "PRESENCE_UPDATED from %s dropped — no service attached",
                event.from_instance,
            )

    async def _handle_user_online_changed(self, event: FederationEvent) -> None:
        if self._online_status_service is None:
            log.debug(
                "%s from %s dropped — no online-status service attached",
                event.event_type.value,
                event.from_instance,
            )
            return
        await self._online_status_service.apply_remote(
            from_instance=event.from_instance,
            event_type=event.event_type,
            payload=event.payload,
        )

    def attach_direct_link_gate(self, gate: Callable[[str], Awaitable[bool]]) -> None:
        """v_97 (owner 2026-11-28) — ``gate(instance_id)``: whether a
        household met through a GFS may hold a direct link with us (it is
        seated with us in a shared space). Without it no such link opens."""
        self._direct_link_gate = gate

    async def open_direct_link(self, instance_id: str, *, timeout_s: float) -> bool:
        """Whether a direct media link to *instance_id* is up — opened now
        if needed and allowed (a confirmed peer; one met through a GFS only
        at v_97 and through the gate; v_98 — a member household we hold no
        row for at v_98 by its mesh claim, through the same gate, signalled
        as routed inners), waiting at most *timeout_s*. Never raises."""
        transport = self._transport
        if transport is None:
            return False
        try:
            if transport.is_media_ready(instance_id):
                return True
            inst = await self._federation_repo.get_instance(
                instance_id, include_unpairing=True
            )
            if inst is None:
                # v_98 — a member household we hold no row for: gated like
                # a seat, signalled as routed inners over the mesh.
                seat = True
                how = "signalled over the mesh"
            elif inst.status is not PairingStatus.CONFIRMED:
                return False
            else:
                # A household met through a GFS: its link is gated, signalled
                # through the GFS relay, capped and reaped (transport reason).
                seat = inst.source is InstanceSource.SPACE_SESSION
                how = "signalled through the GFS relay" if seat else "paired household"
            if seat and not await self._may_link_seat(instance_id, inst):
                return False
            log.info("direct link to %s: dialling (%s)", instance_id, how)
            await transport.open_link(instance_id)
            if not transport.has_peer(instance_id):
                return False  # suppressed after a failure: nothing to wait on
            if seat:
                # Tracked from the dial (final review M3): a link that comes
                # up after the wait is still capped and reaped.
                await self._use_seat_link(instance_id)
            deadline = time.monotonic() + timeout_s
            while time.monotonic() < deadline:
                if transport.is_media_ready(instance_id):
                    if seat:
                        await self._use_seat_link(instance_id)
                    return True
                await asyncio.sleep(DIRECT_LINK_POLL_S)
        except Exception:
            log.warning("direct link to %s not opened", instance_id, exc_info=True)
        return False

    async def _use_seat_link(self, instance_id: str) -> None:
        """A seat's link was used now; past :data:`MAX_SEAT_LINKS` the least
        recently used one is closed (either side opened it)."""
        self._seat_links.pop(instance_id, None)
        self._seat_links[instance_id] = time.monotonic()
        while len(self._seat_links) > MAX_SEAT_LINKS:
            oldest = next(iter(self._seat_links))
            self._seat_links.pop(oldest, None)
            await self.close_seat_link(oldest)

    async def reap_seat_links(self, *, idle_s: float) -> int:
        """Close every seat link idle past *idle_s*, and every one whose
        household is no longer seated with us (left, removed, banned —
        the gate read again). Returns how many were closed."""
        closed = 0
        now = time.monotonic()
        for instance_id, used in list(self._seat_links.items()):
            keep = now - used < idle_s
            if keep:
                try:
                    keep = await self._may_link_seat(instance_id)
                except Exception:
                    log.debug("seat link %s: gate not read", instance_id, exc_info=True)
                    keep = False
            if keep:
                continue
            self._seat_links.pop(instance_id, None)
            await self.close_seat_link(instance_id)
            closed += 1
        return closed

    async def close_seat_link(self, instance_id: str) -> None:
        """Close the direct link to a household met through a GFS, or one we
        hold no row for (v_98) — one opened for a file, now idle. A paired
        household's link is left."""
        if self._transport is None:
            return
        inst = await self._federation_repo.get_instance(
            instance_id, include_unpairing=True
        )
        if inst is None or inst.source is InstanceSource.SPACE_SESSION:
            await self._transport.close_peer(instance_id)

    async def _may_link_seat(
        self, instance_id: str, row: RemoteInstance | None | object = ...
    ) -> bool:
        """A household met through a GFS: at v_97, and seated with us in a
        shared space (the gate). One we hold no row for (v_98, a member we
        reach only over the mesh): at v_98 by its mesh claim, and the same
        gate — the one condition for a direct link however we met."""
        gate = self._direct_link_gate
        if gate is None:
            return False
        if row is ...:
            # Read here only when the caller holds no row read of its own.
            row = await self._federation_repo.get_instance(
                instance_id, include_unpairing=True
            )
        if row is None:
            supported = await self.space_member_supports(
                instance_id, min_version=FederationCapability.MIN_FOR_MESH_DIRECT
            )
        else:
            supported = await self.peer_supports(
                instance_id,
                min_version=FederationCapability.MIN_FOR_DIRECT_SEAT_LINK,
            )
        return supported and await gate(instance_id)

    async def _handle_transport_event(self, event: FederationEvent) -> None:
        """Dispatch P2P federation RTC events to the transport. From a
        household met through a GFS only while it may hold a link with us
        (v_97, :meth:`_may_link_seat`)."""
        if self._transport is None:
            return
        inst = await self._federation_repo.get_instance(
            event.from_instance, include_unpairing=True
        )
        if inst is None:
            # v_98 — a member household we hold no row for: only its routed
            # inner (origin-signed, sealed to us) and only through the gate a
            # seat passes (v_98 by its mesh claim, seated with us). Fable A2
            # still holds: a stranger never mints a peer.
            if getattr(event, "routed_path", None) is None or not (
                await self._may_link_seat(event.from_instance, None)
            ):
                log.info(
                    "fed RTC %s from %s refused: no row and not a member "
                    "seated with us",
                    event.event_type.value,
                    event.from_instance,
                )
                return
            if event.event_type is not FederationEventType.FEDERATION_RTC_ANSWER:
                # An OFFER or a candidate may mint a peer (Fable M2): counted.
                await self._use_seat_link(event.from_instance)
        elif inst.status is not PairingStatus.CONFIRMED:
            # Fable A2: a link only with a household we hold a confirmed
            # row for (or none at all, above).
            log.info(
                "fed RTC %s from %s refused: no confirmed row",
                event.event_type.value,
                event.from_instance,
            )
            return
        elif inst.source is InstanceSource.SPACE_SESSION and not (
            await self._may_link_seat(event.from_instance)
        ):
            log.info(
                "fed RTC %s from seat %s refused: no shared seated space",
                event.event_type.value,
                event.from_instance,
            )
            return
        if (
            inst is not None
            and inst.source is InstanceSource.SPACE_SESSION
            # An OFFER or a candidate may mint a peer (Fable M2).
            and event.event_type is not FederationEventType.FEDERATION_RTC_ANSWER
        ):
            # Counted (cap, idle close, removal) on the answering side too.
            await self._use_seat_link(event.from_instance)
        match event.event_type:
            case FederationEventType.FEDERATION_RTC_OFFER:
                await self._transport.on_rtc_offer(
                    from_instance=event.from_instance,
                    payload=event.payload,
                )
            case FederationEventType.FEDERATION_RTC_ANSWER:
                await self._transport.on_rtc_answer(
                    from_instance=event.from_instance,
                    payload=event.payload,
                )
            case FederationEventType.FEDERATION_RTC_ICE:
                await self._transport.on_rtc_ice(
                    from_instance=event.from_instance,
                    payload=event.payload,
                )

    async def _handle_call_signal(self, event: FederationEvent) -> None:
        if self._call_signaling is not None:
            await self._call_signaling.handle_federated_signal(event)

    def close_sync_session(self, sync_id: str) -> None:
        """Tear down an in-memory sync session by id. No-op if unknown.

        Public so the provider can drop a stream it has abandoned. Leaving
        the session open costs the *requester* one of its
        ``MAX_ACTIVE_SESSIONS_PER_INSTANCE`` slots for the full stale-session
        TTL (30 min) — and since a mesh requester recovers by re-issuing
        BEGIN, a leaked session blocks the exact retry that would fix it
        (#648).
        """
        if self._sync_manager is not None:
            self._sync_manager.close_session(sync_id)

    async def _handle_space_sync_complete(self, event: FederationEvent) -> None:
        """The requester got our whole stream (its sentinel landed): free
        the session — only for the household the stream went to.

        A completion marked ``clean: true`` — the requester applied every
        chunk the sentinel counted — also advances that household's §25.6
        incremental watermark to the session's snapshot
        (:meth:`SpaceSyncService.confirm_complete`, a no-op unless every
        chunk shipped), so the next periodic session streams only what
        changed since. ``clean`` false or missing: the watermark stays and
        the next session re-streams what the household did not store."""
        if self._sync_manager is None:
            return
        sync_id = str(event.payload.get("sync_id") or "")
        session = self._sync_manager.get_session(sync_id)
        if session is None or session.requester_instance_id != event.from_instance:
            return
        if self._space_sync_service is not None and event.payload.get("clean") is True:
            await self._space_sync_service.confirm_complete(session)
        self._sync_manager.close_session(sync_id)

    async def _on_space_sync_landed(self, event: SpaceSyncComplete) -> None:
        """The end-of-stream sentinel of a sync we requested landed.

        Free our own session and tell the provider
        (``SPACE_SYNC_COMPLETE``), which frees its slot. Without this a
        provider held every finished stream's session until the 30-minute
        stale reaper — and it serves at most
        ``MAX_ACTIVE_SESSIONS_PER_INSTANCE`` per household, so a household
        that restarted (or joined several spaces) could not be served
        again for half an hour. Older providers already close on this
        event; no capability gate."""
        if self._sync_manager is None or not event.sync_id:
            return
        session = self._sync_manager.get_session(event.sync_id)
        if session is not None and session.provider_instance_id != event.from_instance:
            # Only the session's own provider may end it: a peer that learned
            # a sync id we hold with another provider must not cut it short.
            log.warning(
                "space sync: sentinel for %s from %s, not its provider %s — ignored",
                event.sync_id,
                event.from_instance,
                session.provider_instance_id,
            )
            return
        if session is not None:
            # The stream ended; the channel closing after this is its normal
            # end, not a cut (``_on_sync_stream_cut``).
            session.sentinel_landed = True
        if await self._reached_over_mesh_only(event.from_instance):
            # A relay-mode stream from a household reached only over the
            # mesh: its sentinel is handled on a neighbour's DataChannel,
            # and the route this may have to rediscover answers on that
            # channel. What is left here is this send and the deferred
            # close of our own session; the subscribers after this one
            # only book the finished stream (the scheduler's slot, the
            # status row) — nothing a later frame reads in order. So the
            # turn is handed back (:mod:`.inbound_turn`).
            yield_inbound_turn()
        try:
            await self.send_with_mesh_fallback(
                to_instance_id=event.from_instance,
                event_type=FederationEventType.SPACE_SYNC_COMPLETE,
                payload={
                    "sync_id": event.sync_id,
                    "space_id": event.space_id,
                    # Whether every chunk applied here — only then may the
                    # provider advance our incremental-sync watermark.
                    "clean": bool(event.clean),
                },
                space_id=event.space_id,
            )
        except Exception as exc:  # pragma: no cover — defensive
            log.warning(
                "SPACE_SYNC_COMPLETE to %s for %s failed: %s",
                event.from_instance,
                event.space_id,
                exc,
                exc_info=True,
            )
        # In DataChannel mode this runs inside the session's own chunk-drain
        # task, which ``close_session`` cancels: defer the close to the next
        # loop iteration so this delivery returns first. The cancel lands at
        # the drain's next await — fine while later subscribers of this event
        # do nothing that must finish in that task (the scheduler's slot
        # bookkeeping; the status service records in a task of its own).
        asyncio.get_running_loop().call_soon(
            self._sync_manager.close_session, event.sync_id
        )

    async def _handle_space_sync_begin(self, event) -> None:
        """Provider receives SPACE_SYNC_BEGIN — admit + create session.

        S-6 / S-8 admission is delegated to :class:`SyncSessionManager`.
        On rejection we send the canonical
        ``SPACE_SYNC_DIRECT_FAILED`` reply via the relay so the
        requester can fall back.
        """
        # Stopping (F8): no new sync session is made once stop() closed them.
        if self._sync_manager is None or self._stopping:
            return
        payload = event.payload
        sync_id = payload.get("sync_id") or ""
        space_id = event.space_id or payload.get("space_id") or ""
        if not sync_id or not space_id:
            return
        want_rows, have = parse_fetch_request(payload)
        decision = await self._sync_manager.begin_session(
            sync_id=sync_id,
            space_id=space_id,
            requester_instance_id=event.from_instance,
            provider_instance_id=self._own_instance_id,
            sync_mode=str(payload.get("sync_mode", "initial")),
            ice_servers=self._ice_servers,
            # §25.6 (migration 0087): the requester's echo of the last
            # stream it applied cleanly. Absent / malformed → a full stream.
            have_seq=parse_have_seq(payload.get("have_seq")),
            # v_95: the sync page the requester holds (absent / malformed →
            # it gets our newest page, if we hold one).
            page_ref=parse_page_ref(payload.get("page")),
            # v_95: the buckets whose listings the stream ends with.
            buckets=parse_bucket_request(payload.get("buckets")),
            # Phase 3: a verified fetch also wants those buckets' rows, minus
            # those its ``have`` hint names (a malformed hint: listings only).
            want_rows=want_rows,
            have=have,
        )
        if not decision.accepted and decision.next_event is not None:
            if (
                decision.next_event is FederationEventType.SPACE_SYNC_REJECTED
                and not await self.peer_supports(
                    event.from_instance,
                    min_version=FederationCapability.MIN_FOR_SPACE_SYNC_REJECTED,
                )
            ):
                # Sub-v_20 peer has no SPACE_SYNC_REJECTED handler — fall back
                # to the S-1 silent drop (the member still reconciles via the
                # normal SPACE_DISSOLVED broadcast / outbox).
                return
            if (
                decision.next_event is FederationEventType.SPACE_SYNC_DIRECT_FAILED
                and await self.is_space_session_peer(event.from_instance)
                and not await self._session_peer_hears_refusal(
                    event.from_instance, space_id, decision.next_payload
                )
            ):
                # A household seated from an invite link negotiates no
                # direct connection (§D2b), so the only DIRECT_FAILED it
                # takes is a capacity refusal of its BEGIN (v_96) — the
                # "ask again shortly" answer. Anything else, or an older
                # household, would bounce off its peer-class step: it asks
                # again on its next sync.
                log.info(
                    "sync %s: BEGIN from invite-link household %s refused (%s) — "
                    "no DIRECT_FAILED sent; it asks again later",
                    sync_id,
                    event.from_instance,
                    (decision.next_payload or {}).get("reason") or "refused",
                )
                return
            # A mesh-only requester is not a CONFIRMED peer, so a bare
            # ``send_event`` here is silence — and silence is exactly what
            # makes a requester retry into the rate limit forever. Route
            # every rejection (``not_a_member``, ``rate_limited``,
            # ``too_many_sessions``, ``node_capacity``) through the mesh
            # fallback so it lands either way. It keeps the DataChannel
            # turn (no ``yield_inbound_turn``): other handlers of
            # SPACE_SYNC_BEGIN run after this one in the same dispatch, and
            # a refusal (``rate_limited`` comes before the seat check) can
            # be had by any household, which must not spend the channel's
            # yield budget (Fable review).
            await self.send_with_mesh_fallback(
                to_instance_id=event.from_instance,
                event_type=decision.next_event,
                payload=decision.next_payload or {},
                space_id=space_id,
            )
            return
        if decision.accepted and self._sync_begin_admitted is not None:
            try:
                await self._sync_begin_admitted(event)
            except Exception:
                log.exception("sync %s: admitted-BEGIN hook failed", sync_id)

        # A requester reachable only via the mesh (not a CONFIRMED direct
        # peer) cannot complete the WebRTC handshake — ICE can't traverse a
        # relay — so force HTTPS/event-chunk mode regardless of what
        # prefer_direct says. The RTC offer below would otherwise go out over
        # direct send_event and never reach a mesh-only peer. The same holds
        # for a household seated from an invite link (``space_session``): the
        # pair has no address for each other by design, and its direct-sync
        # signalling (SPACE_SYNC_OFFER / _ICE) is refused by the peer-class
        # step on the other side — so it gets relay mode too.
        requester_is_mesh = not await self.is_confirmed_peer(
            event.from_instance
        ) or await self.is_space_session_peer(event.from_instance)

        if decision.accepted and (
            requester_is_mesh or not bool(payload.get("prefer_direct"))
        ):
            # Relay-mode sync (Part C). ``prefer_direct=False`` arrives
            # either because the requester hit a 15 s ICE timeout and
            # called ``trigger_relay_sync``, or because they know
            # WebRTC won't work for them (carrier-grade NAT, no STUN
            # reachable, …). Stream chunks straight over signed
            # ``SPACE_SYNC_CHUNK`` federation events — the provider
            # doesn't bother with an SDP offer / answer dance.
            if requester_is_mesh and self._route_service is not None:
                # #648 — every chunk of this stream is sealed under the
                # ``target_eph_pk`` our route cache holds for the requester,
                # but the matching private half only ever lived in *their*
                # RAM. If they restarted (or the cached entry is near the end
                # of its window) that pub is already dead and every chunk is
                # silently dropped on arrival, losing the metadata for good —
                # the media path self-heals via its durable outbox, the
                # one-shot metadata stream does not.
                #
                # A BEGIN is proof the requester is alive *now*, so drop the
                # cached route: the first chunk's ``discover_route`` then
                # probes afresh and the whole stream is sealed under a
                # full-TTL key minted by the requester's current process.
                # Bounded by the host's own 5/h ``check_sync_begin_rate``.
                #
                # Only routes minted before this requester's PREVIOUS begin
                # are suspect. Invalidating unconditionally would discard a
                # route we re-discovered for that previous begin — including
                # one warmed by a ROUTE_FOUND that arrived just after the
                # discovery window closed — and re-probe straight back into
                # the same timeout, so a retrying requester could never make
                # progress.
                cutoff = self._last_mesh_begin_at.get(
                    event.from_instance,
                    time.monotonic(),
                )
                await self._route_service.invalidate_if_older_than(
                    event.from_instance,
                    cutoff=cutoff,
                )
                self._last_mesh_begin_at[event.from_instance] = time.monotonic()
            record = self._sync_manager.get_session(sync_id)
            if record is not None:
                record.transport_mode = "https"
                if record.rtc is not None:
                    # No RTC needed for HTTPS-mode delivery; tear it
                    # down so the PeerConnection doesn't sit around
                    # for the 15 s ICE timeout that would never fire.
                    record.rtc.close()
                    record.rtc = None
                if self._space_sync_service is not None:
                    self._spawn_sync_stream(
                        functools.partial(
                            self._space_sync_service.stream_initial, record
                        ),
                        name=f"space-sync-https-initial-{sync_id}",
                    )
            return

        if (
            decision.accepted
            and not requester_is_mesh
            and bool(payload.get("prefer_direct"))
        ):
            record = self._sync_manager.get_session(sync_id)
            if (
                record is not None
                and payload.get("quiet_relay") is True
                and self._space_sync_service is not None
                and await self._space_sync_service.is_quiet(record)
            ):
                # #2(d): nothing changed since the stream this household
                # confirmed — the session is its sentinel alone. One
                # ``SPACE_SYNC_CHUNK`` over the relay instead of an OFFER,
                # an ANSWER, ICE both ways, a DTLS handshake and
                # DIRECT_READY. Only for a requester that said it takes it
                # (``quiet_relay``): its chunk handler opens the session.
                log.debug(
                    "sync %s: nothing to stream — sentinel over the relay", sync_id
                )
                record.transport_mode = "https"
                if record.rtc is not None:
                    record.rtc.close()
                    record.rtc = None
                self._spawn_sync_stream(
                    functools.partial(self._space_sync_service.stream_initial, record),
                    name=f"space-sync-quiet-{sync_id}",
                )
                return
            # Build SDP offer, send SPACE_SYNC_OFFER back over relay.
            if record is not None and record.rtc is not None:
                sdp_offer = await record.rtc.create_offer()
                # The OFFER, ANSWER and every ICE candidate ride the signed
                # household-to-household path — the GFS is never asked for
                # a signaling node, so it learns nothing about this sync.
                offer_payload: dict = {
                    "sync_id": sync_id,
                    "sdp_offer": sdp_offer,
                    "ice_servers": self._ice_servers,
                }
                await self.send_event(
                    to_instance_id=event.from_instance,
                    event_type=FederationEventType.SPACE_SYNC_OFFER,
                    payload=offer_payload,
                    space_id=space_id,
                )

    async def _handle_space_sync_offer(self, event) -> None:
        """Requester receives SPACE_SYNC_OFFER — generate + send answer.

        After dispatching the answer this also spawns the DataChannel
        readiness watcher (Part A) that emits
        ``SPACE_SYNC_DIRECT_READY`` once the channel opens (so the
        provider can begin streaming) or ``SPACE_SYNC_DIRECT_FAILED``
        on a 15 s ICE timeout (so the existing relay-fallback hook
        re-issues the BEGIN with ``prefer_direct=False``). Before this
        fix the channel-open watcher set a local ``_ready`` event that
        nothing waited on — the happy path produced no useful state.
        """
        # Stopping (F8): no new sync session is made once stop() closed them.
        if self._sync_manager is None or self._stopping:
            return
        payload = event.payload
        sync_id = payload.get("sync_id") or ""
        sdp_offer = payload.get("sdp_offer") or ""
        space_id = event.space_id or ""
        if not sync_id or not sdp_offer:
            return
        # An OFFER is an ANSWER: it only exists because we sent
        # ``SPACE_SYNC_BEGIN``. Accepting one for a ``sync_id`` we never
        # issued hands the sender a requester session — and everything
        # downstream (the chunk origin pin, the space pin) hangs off that
        # session, so the whole §25.6 receive path inherits whatever it
        # says. Refuse it — at WARNING, except shortly after this household
        # started: then it is most likely a legitimate provider answering a
        # BEGIN we sent before a restart (it queued the OFFER while we were
        # down and redelivers it now), whose pending request died with that
        # process.
        pending = self._sync_manager.pending_sync_request(sync_id)
        if pending is None:
            if self._sync_manager.restarted_recently():
                log.info(
                    "sync %s: SPACE_SYNC_OFFER from %s for a sync this process "
                    "never issued (an answer to one asked before a restart?) "
                    "— dropping",
                    sync_id,
                    event.from_instance,
                )
            else:
                log.warning(
                    "sync %s: unsolicited SPACE_SYNC_OFFER from %s — we never "
                    "requested this sync; dropping",
                    sync_id,
                    event.from_instance,
                )
            await self._release_unanswered_offer(sync_id, event.from_instance, space_id)
            return
        if pending.provider_instance_id != event.from_instance:
            log.warning(
                "sync %s: SPACE_SYNC_OFFER from %s but we asked %s — dropping",
                sync_id,
                event.from_instance,
                pending.provider_instance_id,
            )
            return
        # The session's space is the one WE asked about, never the one the
        # OFFER claims.
        space_id = pending.space_id or space_id
        # The OFFER/ANSWER/ICE dance is direct-path only: ICE can't traverse
        # a relay, and the host never offers a mesh-only requester (it forces
        # HTTPS mode in ``_handle_space_sync_begin``). An OFFER from a
        # provider we hold no CONFIRMED row for therefore has no answer we
        # could deliver — a plain ``send_event`` would be an un-queued
        # ``unknown_instance`` drop. Skip the whole handshake at debug.
        if not await self.is_confirmed_peer(event.from_instance):
            log.debug(
                "sync %s: SPACE_SYNC_OFFER from mesh-only provider %s — "
                "direct path unavailable, ignoring offer",
                sync_id,
                event.from_instance,
            )
            return
        try:
            sdp_answer = await self._sync_manager.apply_offer(
                sync_id=sync_id,
                sdp_offer=sdp_offer,
                requester_instance_id=self._own_instance_id,
                provider_instance_id=event.from_instance,
                space_id=space_id,
                ice_servers=payload.get("ice_servers"),
                # What our BEGIN asked for — a relay retry re-sends it, so a
                # periodic sync behind a NAT stays incremental.
                sync_mode=pending.sync_mode,
                have_seq=pending.have_seq,
                roster_digest=pending.roster_digest,
                page_ref=pending.page_ref,
                buckets=pending.buckets,
                fetch_have=pending.fetch_have,
            )
        except ConnectionError:
            # Closed while the offer was applied (reaped, superseded):
            # nothing to answer for.
            log.debug("sync %s: sync session closed during handshake", sync_id)
            return
        await self.send_event(
            to_instance_id=event.from_instance,
            event_type=FederationEventType.SPACE_SYNC_ANSWER,
            payload={"sync_id": sync_id, "sdp_answer": sdp_answer},
            space_id=space_id,
        )
        if self._stopping:
            # stop() ran while this handler waited (it closed every session
            # then): this one would be owned by nobody (F8).
            self._sync_manager.close_session(sync_id)
            return
        record = self._sync_manager.get_session(sync_id)
        if record is not None and record.rtc is not None:
            record.rtc_watcher = asyncio.create_task(
                self._watch_requester_rtc(record, event.from_instance),
                name=f"space-sync-watch-{sync_id}",
            )

    async def _release_unanswered_offer(
        self, sync_id: str, provider_instance_id: str, space_id: str
    ) -> None:
        """Tell a provider we will not answer its ``SPACE_SYNC_OFFER``.

        Its session for us is held from the BEGIN on — one of the
        :data:`~.sync_manager.MAX_ACTIVE_SESSIONS_PER_INSTANCE` it allows
        our household — and without an answer only its 30-min reaper frees
        it. BEGINs we queued while it was down, redelivered by our outbox
        after we restarted, are answered with OFFERs no process of ours can
        take, and three of those refused our next BEGINs (a rejoin's sync)
        ``too_many_sessions`` for that long. The
        ``SPACE_SYNC_DIRECT_FAILED`` the ICE watcher sends on a timeout ends
        the session on the provider (a party to it), on every version.
        Only to a paired household (an OFFER never comes over the mesh) and
        never from the outbox: the session lives in the provider's memory,
        so a late answer means nothing. Never while we still hold a session
        under that id (a duplicate OFFER after its request aged out): that
        stream is ours and stays."""
        if self._sync_manager is not None and self._sync_manager.has_session(sync_id):
            return
        if not await self.is_confirmed_peer(provider_instance_id):
            return
        try:
            await self.send_event(
                to_instance_id=provider_instance_id,
                event_type=FederationEventType.SPACE_SYNC_DIRECT_FAILED,
                payload={"sync_id": sync_id, "reason": SYNC_NOT_REQUESTED},
                space_id=space_id,
                queue=False,
            )
        except Exception:
            log.exception("sync %s: failed to release the provider's session", sync_id)

    async def _watch_requester_rtc(
        self,
        record,
        provider_instance_id: str,
    ) -> None:
        """Requester-side: wait for the DataChannel to open, emit
        DIRECT_READY/FAILED, and drain incoming chunks into the
        receiver.

        Owned by :meth:`_handle_space_sync_offer`. Cancelled when the
        session is closed.
        """
        rtc_session = record.rtc
        if rtc_session is None:
            return
        try:
            ready = await rtc_session.wait_ready()
        except Exception:
            log.exception(
                "sync %s: wait_ready raised",
                record.sync_id,
            )
            ready = False
        if not ready:
            log.info(
                "sync %s: DataChannel not ready in 15 s — sending DIRECT_FAILED",
                record.sync_id,
            )
            # The provider must hear this to release its half of the
            # session (its RTC handle). A mesh-only
            # provider is not a CONFIRMED peer, so route through the mesh
            # fallback — it short-circuits to ``send_event`` for a paired
            # peer, so the direct path is unchanged.
            try:
                await self.send_with_mesh_fallback(
                    to_instance_id=provider_instance_id,
                    event_type=FederationEventType.SPACE_SYNC_DIRECT_FAILED,
                    payload={
                        "sync_id": record.sync_id,
                        "reason": "ice_timeout",
                    },
                    space_id=record.space_id,
                )
            except Exception:
                log.exception(
                    "sync %s: failed to send DIRECT_FAILED",
                    record.sync_id,
                )
            # Locally drive the relay retry — the requester owns the
            # BEGIN dispatch direction. Provider only gates the retry
            # on its v_13 capability (older providers can't accept
            # ``prefer_direct=False``); the manager-level guard
            # (Tier 3 abort) still applies inside
            # ``trigger_relay_sync``.
            if self._sync_manager is None:
                return
            await self._maybe_trigger_relay_retry(
                record.sync_id,
                provider_instance_id,
            )
            return
        # Channel open — tell the provider and start consuming chunks.
        # DIRECT_READY only exists on the direct path (an open DataChannel);
        # a mesh-only provider never sent the OFFER that could open one, so
        # rather than plain-send into ``unknown_instance``, skip at debug.
        if not await self.is_confirmed_peer(provider_instance_id):
            log.debug(
                "sync %s: DataChannel ready but provider %s is mesh-only — "
                "not sending DIRECT_READY",
                record.sync_id,
                provider_instance_id,
            )
            return
        try:
            await self.send_event(
                to_instance_id=provider_instance_id,
                event_type=FederationEventType.SPACE_SYNC_DIRECT_READY,
                payload={"sync_id": record.sync_id},
                space_id=record.space_id,
            )
        except Exception:
            log.exception(
                "sync %s: failed to send DIRECT_READY",
                record.sync_id,
            )
            return
        if self._space_sync_receiver is None:
            return
        while True:
            try:
                raw = await rtc_session.recv_chunk()
            except ConnectionError:
                # Channel closed — the normal end of a stream, or the
                # provider went away mid-stream (a restart).
                await self._on_sync_stream_cut(record, provider_instance_id)
                return
            except Exception:
                log.exception(
                    "sync %s: recv_chunk raised",
                    record.sync_id,
                )
                await self._on_sync_stream_cut(record, provider_instance_id)
                return
            # Progress: a long stream is not reaped while chunks flow.
            record.touch()
            try:
                await self._space_sync_receiver.on_chunk(
                    raw,
                    from_instance=provider_instance_id,
                    expected_space_id=record.space_id,
                )
            except Exception:
                log.exception(
                    "sync %s: receiver.on_chunk raised",
                    record.sync_id,
                )

    async def _on_sync_stream_cut(self, record, provider_instance_id: str) -> None:
        """Requester side: the DataChannel of ``record`` stopped delivering.

        After the sentinel that is the normal end of the stream (its
        session is already closing). Before it, the provider went away
        mid-stream — a restart, a crash, a dropped link — and nothing of
        the stream is confirmed: no watermark moved on the provider, no
        applied snapshot here. Until now the session was simply left to the
        stale reaper and the space to the next periodic tick (30 minutes),
        so a household whose first sync of a space was cut held none of what
        had not arrived yet — an album, so a photo shared into it later was
        refused here. Close the session and ask again through the deferred
        retry (``SpaceSyncDeferred``, ``reason="interrupted"``) in the mode
        it was asked for: bounded and growing (the scheduler's
        ``DEFERRED_SYNC_RETRY_S`` × attempt, at most
        ``MAX_DEFERRED_SYNC_RETRIES`` until the space completes)."""
        if record.sentinel_landed or self._sync_manager is None or self._stopping:
            # Stopping: stop() closes the session; nothing is asked again.
            return
        if self._sync_manager.get_session(record.sync_id) is not record:
            # Closed already (reaped, ended) — not this drain's to report.
            return
        log.info(
            "sync %s: the stream of space %s from %s broke off before its "
            "end — asking again",
            record.sync_id,
            record.space_id,
            provider_instance_id,
        )
        # This drain is the session's watcher: detach it so closing the
        # session does not cancel the task running this very method.
        record.rtc_watcher = None
        self._sync_manager.close_session(record.sync_id)
        self._sync_manager.forget_sync_request(record.sync_id)
        await self._bus.publish(
            SpaceSyncDeferred(
                space_id=record.space_id,
                provider_instance_id=provider_instance_id,
                sync_mode=record.sync_mode,
                sync_id=record.sync_id,
                reason="interrupted",
            )
        )

    async def _handle_space_sync_answer(self, event) -> None:
        """Provider receives SPACE_SYNC_ANSWER — applies S-14 origin guard."""
        if self._sync_manager is None:
            return
        payload = event.payload
        sync_id = payload.get("sync_id") or ""
        sdp_answer = payload.get("sdp_answer") or ""
        if not sync_id or not sdp_answer:
            return
        try:
            await self._sync_manager.apply_answer(
                sync_id=sync_id,
                sdp_answer=sdp_answer,
                from_instance=event.from_instance,
            )
        except ConnectionError:
            # Closed while the answer was applied (the requester gave up,
            # the reaper ran): the stream simply doesn't start.
            log.debug("sync %s: sync session closed during handshake", sync_id)

    async def _handle_space_sync_ice(self, event) -> None:
        """Either side: trickle an ICE candidate through with S-7 validation."""
        if self._sync_manager is None:
            return
        payload = event.payload
        sync_id = payload.get("sync_id") or ""
        candidate = payload.get("candidate") or ""
        if not sync_id or not candidate:
            return
        # ``sdp_mid`` is optional — peers prior to the outbound-trickle
        # work omitted it and the manager defaulted to "0". Forward
        # whatever the sender chose; the manager / RTC session
        # consume the same default if missing.
        sdp_mid = str(payload.get("sdp_mid") or "0")
        await self._sync_manager.apply_ice(
            sync_id=sync_id,
            candidate=candidate,
            sdp_mid=sdp_mid,
        )

    async def _handle_space_sync_direct_ready(self, event) -> None:
        """DataChannel open → provider starts streaming content (§25.6)."""
        log.debug(
            "SPACE_SYNC_DIRECT_READY from %s sync_id=%s",
            event.from_instance,
            event.payload.get("sync_id"),
        )
        if self._sync_manager is None or self._space_sync_service is None:
            return
        sync_id = str(event.payload.get("sync_id") or "")
        if not sync_id:
            return
        session = self._sync_manager.get_session(sync_id)
        if session is None:
            return
        # Only the provider streams — the peer sending READY must be the
        # requester recorded at begin_session time.
        if session.requester_instance_id != event.from_instance:
            return
        self._spawn_sync_stream(
            functools.partial(self._space_sync_service.stream_initial, session),
            name=f"space-sync-initial-{sync_id}",
        )

    async def _reached_over_mesh_only(self, instance_id: str) -> bool:
        """``True`` when we hold no row for *instance_id* — a send to it
        rides the mesh and may rediscover a route, so a DataChannel handler
        about to make it hands its turn back (:mod:`.inbound_turn`). A
        failed read answers ``False``: the handler keeps its turn and its
        send still goes out."""
        try:
            return not await self._holds_row(instance_id)
        except Exception:
            log.warning("reading the row of %s failed", instance_id, exc_info=True)
            return False

    async def _session_peer_hears_refusal(
        self, instance_id: str, space_id: str, payload: dict | None
    ) -> bool:
        """An invite-link household takes a BEGIN's capacity refusal
        (:data:`_BEGIN_REFUSALS`) from v_96 on — the requester turns it into
        :class:`SpaceSyncDeferred` and asks again shortly instead of waiting
        for its next periodic sync. At most one answer per (household,
        space) per ``SESSION_REFUSAL_ANSWER_GAP_S``: anyone holding an
        invite link must not turn a spent BEGIN budget into a relayed answer
        per BEGIN."""
        return (
            (payload or {}).get("reason") in _BEGIN_REFUSALS
            and await self.peer_supports(
                instance_id,
                min_version=FederationCapability.MIN_FOR_SESSION_SYNC_REFUSAL,
            )
            and self._sync_manager is not None
            and self._sync_manager.may_answer_session_refusal(instance_id, space_id)
        )

    async def _handle_space_sync_direct_failed(self, event) -> None:
        """Direct path failed — fall back to relay sync (S-15).

        The originating direction of DIRECT_FAILED determines who
        owns the retry. If the local instance is the **requester** for
        this sync_id (the typical case: provider was rate-limited and
        sent DIRECT_FAILED back), this side calls
        :meth:`trigger_relay_sync` and re-issues the BEGIN with
        ``prefer_direct=False``. If the local instance is the
        **provider** (Part A path: requester's 15 s ICE watcher
        observed the timeout and emitted DIRECT_FAILED so we'd
        release our session), we MUST NOT re-issue
        the BEGIN — the requester drives the retry from their side
        and a bounced BEGIN here would land back at the requester
        as a federation event they don't expect.
        """
        # Stopping (F8): no new sync session is made once stop() closed them.
        if self._sync_manager is None or self._stopping:
            return
        sync_id = event.payload.get("sync_id") or ""
        if not sync_id:
            return
        # An invite-link pair negotiates no direct connection (§D2b): from
        # such a household only a capacity refusal of a BEGIN we sent means
        # anything (v_96); nothing else may close a session or start a relay.
        session_peer = await self.is_space_session_peer(event.from_instance)
        session = self._sync_manager.get_session(sync_id)
        if session is not None and event.from_instance not in (
            session.requester_instance_id,
            session.provider_instance_id,
        ):
            # Only a party to the session may end it or turn it into a relay
            # sync — however the event reached us (a host hop included).
            log.info(
                "space sync %s: DIRECT_FAILED from %s, no party to it — ignored",
                sync_id,
                event.from_instance,
            )
            return
        if session_peer and (
            session is not None or event.payload.get("reason") not in _BEGIN_REFUSALS
        ):
            return
        if session is not None and (
            session.provider_instance_id == self._own_instance_id
        ):
            # Provider-side cleanup only — close the session, drop
            # the RTC handle. The requester will mint a fresh BEGIN
            # against us with ``prefer_direct=False``.
            self._sync_manager.close_session(sync_id)
            return
        if event.payload.get("reason") in _BEGIN_REFUSALS:
            # The provider refused a BEGIN we sent (S-6 / S-8: it caps
            # concurrent syncs per household, and BEGINs per hour). No
            # session was made there, so there is nothing to relay — the
            # sync is simply owed. A household that restarts and asks one
            # host for more spaces than the cap used to lose the rest until
            # the 30-minute tick. A mesh requester holds a receive session
            # registered before its BEGIN went out: it is closed here too —
            # a relay retry would only be refused again at once, with no
            # back-off, for as long as the host stays full.
            request = self._sync_manager.pending_sync_request(sync_id)
            if (
                request is not None
                and request.provider_instance_id == event.from_instance
            ):
                if session is not None:
                    self._sync_manager.close_session(sync_id)
                self._sync_manager.forget_sync_request(sync_id)
                log.info(
                    "space sync %s from %s deferred (%s) — asking again",
                    request.space_id,
                    event.from_instance,
                    event.payload.get("reason"),
                )
                await self._bus.publish(
                    SpaceSyncDeferred(
                        space_id=request.space_id,
                        provider_instance_id=event.from_instance,
                        sync_mode=request.sync_mode,
                        sync_id=sync_id,
                        reason=str(event.payload.get("reason")),
                    )
                )
                return
        if session_peer:
            return
        decision = await self._sync_manager.trigger_relay_sync(sync_id)
        if decision.next_event is not None:
            # The relay BEGIN is the protocol step a mesh-relayed session
            # needs most: a mesh-only requester has no row for its provider,
            # so a plain ``send_event`` here is an un-queued drop. The
            # fallback short-circuits to ``send_event`` for a CONFIRMED peer.
            if await self._reached_over_mesh_only(event.from_instance):
                # ``trigger_relay_sync`` moved the session to relay mode
                # already; the BEGIN is all that is left, so the DataChannel
                # turn is handed back before the send may rediscover a
                # route answered on that channel (:mod:`.inbound_turn`).
                yield_inbound_turn()
            await self.send_with_mesh_fallback(
                to_instance_id=event.from_instance,
                event_type=decision.next_event,
                payload=decision.next_payload or {},
                space_id=event.space_id,
            )

    async def _maybe_trigger_relay_retry(
        self,
        sync_id: str,
        provider_instance_id: str,
    ) -> None:
        """Requester-side: turn an ICE timeout into a fresh BEGIN with
        ``prefer_direct=False``, gated on the provider supporting v_13+.

        Sub-v_13 providers don't know how to handle the relay branch
        of ``_handle_space_sync_begin``; sending the retry would leave
        the requester waiting on a session the provider will never
        start streaming. Skip the retry there and log loud — the
        operator-visible diagnosis is "WebRTC isn't reaching this peer
        AND they're too old for the HTTPS rescue; upgrade or fix
        TURN".
        """
        if self._sync_manager is None:
            return
        supports = await self.peer_supports(
            provider_instance_id,
            min_version=FederationCapability.MIN_FOR_SYNC_HTTPS_FALLBACK,
        )
        if not supports:
            if await self._federation_repo.get_instance(provider_instance_id) is None:
                # Unpaired while the handshake ran: there is no version to
                # judge, and no direct session to rescue. The mesh catch-up
                # owns a mesh-only member's sync from here.
                log.info(
                    "sync %s: provider %s is no longer paired — dropping the "
                    "direct session",
                    sync_id,
                    provider_instance_id,
                )
            else:
                log.warning(
                    "sync %s: provider %s does not advertise v_%d — HTTPS "
                    "fallback unavailable, sync will not complete",
                    sync_id,
                    provider_instance_id,
                    FederationCapability.MIN_FOR_SYNC_HTTPS_FALLBACK,
                )
            self._sync_manager.close_session(sync_id)
            return
        decision = await self._sync_manager.trigger_relay_sync(sync_id)
        if decision.next_event is None:
            return
        # Same reasoning as ``_handle_space_sync_direct_failed``: the
        # re-BEGIN must reach a mesh-only provider too, and the fallback is
        # a no-op wrapper for a CONFIRMED one.
        try:
            await self.send_with_mesh_fallback(
                to_instance_id=provider_instance_id,
                event_type=decision.next_event,
                payload=decision.next_payload or {},
                space_id=(decision.next_payload or {}).get("space_id") or "",
            )
        except Exception:
            log.exception(
                "sync %s: failed to send relay-fallback BEGIN",
                sync_id,
            )

    def _open_quiet_relay_session(self, sync_id: str, from_instance: str):
        """#2(d): the provider answered our direct ``SPACE_SYNC_BEGIN``
        over the relay (it had nothing to stream, so no OFFER minted a
        session). Open the HTTPS receive session — only for a sync id we
        issued, and only for the very household we asked
        (:meth:`SyncSessionManager.pending_sync_request`)."""
        assert self._sync_manager is not None
        request = self._sync_manager.pending_sync_request(sync_id)
        if request is None or request.provider_instance_id != from_instance:
            return None
        self._sync_manager.register_requester_https_session(
            sync_id=sync_id,
            space_id=request.space_id,
            requester_instance_id=self._own_instance_id,
            provider_instance_id=from_instance,
            sync_mode=request.sync_mode,
        )
        return self._sync_manager.get_session(sync_id)

    async def _handle_space_sync_chunk(self, event) -> None:
        """Inbound ``SPACE_SYNC_CHUNK`` — HTTPS-fallback chunk delivery.

        WebRTC is the primary transport (``_send`` → ``rtc.send_chunk``
        when the session has an open DataChannel). When the channel
        never opens — carrier-grade NAT, no reachable STUN, hostile
        firewall — the provider streams chunks over signed federation
        events instead. This handler validates the from_instance
        matches the session's provider and forwards the inner chunk
        body to the receiver, which runs the same signature +
        decryption pipeline RTC frames go through.

        The chunk payload itself is already a fully signed envelope
        produced by the encoder — we don't strip / re-wrap anything
        here. The HTTPS hop just ferries opaque bytes the way the
        DataChannel does.
        """
        if self._sync_manager is None or self._space_sync_receiver is None:
            return
        payload = event.payload or {}
        sync_id = str(payload.get("sync_id") or "")
        raw = payload.get("chunk")
        if not sync_id or not raw:
            return
        record = self._sync_manager.get_session(sync_id)
        if record is None:
            record = self._open_quiet_relay_session(sync_id, event.from_instance)
        if record is None:
            log.info(
                "SPACE_SYNC_CHUNK for unknown sync_id=%s from %s — dropped",
                sync_id,
                event.from_instance,
            )
            return
        # The provider on the originating side IS the from_instance for
        # an HTTPS-mode session.
        #
        # An EMPTY ``provider_instance_id`` is a refusal, not a skip. The
        # old ``if record.provider_instance_id and ...`` shape meant an
        # unpinned session accepted chunks from everybody — and the
        # requester session ``apply_offer`` minted was exactly that. Every
        # session now records who may stream into it (the sibling
        # ``SPACE_SYNC_REQUEST_MORE`` pin has always read this way).
        if record.provider_instance_id != event.from_instance:
            log.warning(
                "SPACE_SYNC_CHUNK sync_id=%s from %s != expected provider %r",
                sync_id,
                event.from_instance,
                record.provider_instance_id,
            )
            return
        # Progress: a long stream is not reaped while chunks flow.
        self._sync_manager.touch_session(sync_id)
        try:
            await self._space_sync_receiver.on_chunk(
                raw,
                from_instance=event.from_instance,
                expected_space_id=record.space_id,
            )
        except Exception:
            log.exception(
                "sync %s: HTTPS receiver.on_chunk raised",
                sync_id,
            )

    async def _handle_space_sync_request_more(self, event) -> None:
        """Requester asks for an older slice (S-12 bounds check)."""
        if self._sync_manager is None:
            return
        cleaned = await self._sync_manager.clamp_request_more(event.payload)
        if cleaned is None:
            return
        log.debug(
            "SPACE_SYNC_REQUEST_MORE from %s: %s",
            event.from_instance,
            cleaned,
        )
        if self._space_sync_service is None:
            return
        sync_id = str(cleaned.get("sync_id") or event.payload.get("sync_id") or "")
        if not sync_id:
            return
        session = self._sync_manager.get_session(sync_id)
        if session is None:
            return
        if getattr(session, "requester_instance_id", "") != event.from_instance:
            # A session belongs to ONE household. ``sync_id`` is the only
            # thing addressing it, so without this any peer that learns
            # (or guesses) one could ask us to re-stream a space's
            # history — and the provider ships to
            # ``session.requester_instance_id``, never to the asker, so
            # neither end would see anything odd. Same pin the sibling
            # SPACE_SYNC_CHUNK handler has always had.
            log.warning(
                "SPACE_SYNC_REQUEST_MORE sync_id=%s from %s != session "
                "requester %s — ignoring",
                sync_id,
                event.from_instance,
                getattr(session, "requester_instance_id", ""),
            )
            return
        self._spawn_sync_stream(
            functools.partial(
                self._space_sync_service.stream_request_more, session, cleaned
            ),
            name=f"space-sync-more-{sync_id}",
        )

    async def _handle_instance_sync_status(self, event) -> None:
        """Peer reports its known spaces — S-17 origin + cap guard."""
        if self._sync_manager is None:
            return
        spaces = await self._sync_manager.validate_instance_sync_status(
            from_instance=event.from_instance,
            payload=event.payload,
        )
        log.debug(
            "INSTANCE_SYNC_STATUS from %s: accepted %d spaces",
            event.from_instance,
            len(spaces),
        )

    # ─── Pairing ──────────────────────────────────────────────────────────
    # The §11 QR-code pairing flow is implemented in
    # :class:`PairingCoordinator`. The three methods below are thin
    # delegations so the public surface of FederationService is unchanged.

    def attach_pairing_gfs_reach(self, reach: PairingGfsReach) -> None:
        """Enable pairing codes with a ``url_gfs`` / ``gfs`` reach."""
        self._pairing.attach_gfs_reach(reach)

    async def initiate_pairing(
        self,
        inbox_base_url: str | None,
        *,
        reach: str = PAIRING_REACH_URL,
        gfs_id: str | None = None,
        share_home: bool = False,
    ) -> dict:
        """Delegates to :class:`PairingCoordinator`.

        ``inbox_base_url`` is the external scheme+host+path prefix peers
        will POST to. The coordinator appends a freshly-minted
        ``own_local_inbox_id`` before baking the URL into the QR.
        ``reach`` / ``gfs_id`` pick the code's GFS reach (see
        :mod:`~socialhome.federation.pairing_gfs_reach`). ``share_home``
        is the per-pair home-sharing choice (fails closed).
        """
        return await self._pairing.initiate(
            inbox_base_url,
            reach=reach,
            gfs_id=gfs_id,
            share_home=share_home,
        )

    async def accept_pairing(
        self,
        qr_payload: dict,
        own_inbox_base_url: str | None = None,
        *,
        share_home: bool = False,
    ) -> dict:
        """Delegates to :class:`PairingCoordinator`."""
        return await self._pairing.accept(
            qr_payload, own_inbox_base_url, share_home=share_home
        )

    async def confirm_pairing(
        self,
        token: str,
        verification_code: str,
    ) -> RemoteInstance:
        """Delegates to :class:`PairingCoordinator`."""
        return await self._pairing.confirm(token, verification_code)

    async def handle_peer_accept(
        self,
        body: dict,
        *,
        expected_local_inbox_id: str | None = None,
        relayed_via: str | None = None,
    ) -> dict:
        """Delegates to :class:`PairingCoordinator.handle_peer_accept`."""
        return await self._pairing.handle_peer_accept(
            body,
            expected_local_inbox_id=expected_local_inbox_id,
            relayed_via=relayed_via,
        )

    async def handle_peer_confirm(
        self,
        body: dict,
        *,
        expected_local_inbox_id: str | None = None,
        relayed_via: str | None = None,
    ) -> dict:
        """Delegates to :class:`PairingCoordinator.handle_peer_confirm`."""
        return await self._pairing.handle_peer_confirm(
            body,
            expected_local_inbox_id=expected_local_inbox_id,
            relayed_via=relayed_via,
        )

    # ─── Encryption helpers ───────────────────────────────────────────────

    def _encrypt_payload(self, payload_json: str, session_key: bytes) -> str:
        """Delegates to :class:`FederationEncoder`."""
        return self._encoder.encrypt_payload(payload_json, session_key)

    def _decrypt_payload(self, encrypted: str, session_key: bytes) -> str:
        """Delegates to :class:`FederationEncoder`."""
        return self._encoder.decrypt_payload(encrypted, session_key)

    def _sign_envelope(self, envelope_bytes: bytes) -> str:
        """Delegates to :class:`FederationEncoder`."""
        return self._encoder.sign_envelope(envelope_bytes)

    def _verify_signature(
        self,
        envelope_bytes: bytes,
        signature: str,
        public_key: bytes,
    ) -> bool:
        """Delegates to :class:`FederationEncoder`."""
        return self._encoder.verify_signature(
            envelope_bytes,
            signature,
            public_key,
        )


# ─── Internal helpers ─────────────────────────────────────────────────────


def _require_fields(data: dict, *fields: str) -> None:
    """Raise ``ValueError`` if any of ``fields`` are missing from ``data``."""
    missing = [f for f in fields if f not in data]
    if missing:
        raise ValueError(f"Missing required fields: {missing}")


async def _lookup_by_inbox_id(
    repo: AbstractFederationRepo,
    inbox_id: str,
) -> _InboxInstance | None:
    """Find a ``RemoteInstance`` by its ``local_inbox_id``.

    Includes unpair tombstones: the pipeline's unpairing gate must see one
    to refuse it (or to accept its ``UNPAIR``).
    """
    inst = await repo.get_instance_by_local_inbox_id(
        inbox_id,
        include_unpairing=True,
    )
    return _InboxInstance(inst) if inst is not None else None


def _aiohttp_timeout(seconds: float):
    """Return an ``aiohttp.ClientTimeout``."""
    return aiohttp.ClientTimeout(total=seconds)
