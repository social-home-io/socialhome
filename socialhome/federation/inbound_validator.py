"""Inbound federation validation pipeline (§24.11) — middleware chain.

The §24.11 pipeline validates every inbound federation inbox before the
payload reaches business logic. Each step is a standalone async callable
(a *middleware*) that receives the validation context and either passes
or raises ``ValueError`` to reject.

Steps (in order):

1. **JSON parse** — ``raw_body`` → envelope dict.
2. **Instance lookup** — ``local_inbox_id`` → ``RemoteInstance``.
2b. **Peer class** — a ``space_session`` sender may only use the space
    vocabulary (``SPACE_SESSION_ALLOWED_EVENT_TYPES``).
3. **Timestamp skew** — ``abs(now - envelope.timestamp) ≤ 300s`` (wider
   for a relay-carried envelope, see ``RELAY_TIMESTAMP_SKEW_SECONDS``).
4. **Signature verify** — Ed25519 with the remote's identity_pk.
5a. **Per-household budget** — the verified sender's envelopes per minute
    (HTTPS inbox and GFS relay legs; a DataChannel frame is never charged),
    after the replay check (a replayed envelope never spends it); refused
    with :class:`InboundRateLimitedError` → ``429`` + ``Retry-After``, its
    id taken back out of the replay cache.
4b. **Unpair tombstone** — an ``unpairing`` sender may send ``UNPAIR``
    only; anything else is refused as an unknown instance.
5. **Replay check** — ``msg_id`` already seen → reject.
6. **Decrypt payload** — AES-256-GCM using ``key_remote_to_self``.
7. **Parse inner** — decrypted bytes → ``FederationEvent``.
7b. **Approved relay pair** — the first envelope that verified and
    decrypted from a household our admin approved through a trust relay
    (a keyed ``pending_sent`` row) confirms that pairing before dispatch.
8. **Idempotency** — optional ``idempotency_key`` de-dup.
9. **Ban check** — space-scoped events from banned instances → drop.
10. **Persist replay** — insert ``msg_id`` into the replay table.

The middleware shape matches :class:`InboundStep`: a coroutine that
takes :class:`InboundContext` and returns ``None``; a step that is done
with the envelope calls :func:`drop`, which short-circuits the chain with
:data:`ACCEPTED_RESPONSE` — the same body a dispatched envelope gets, so a
drop never tells the sender why (no space-existence / archive / ban
oracle). Raising ``ValueError`` means "reject the envelope" and is reserved
for transport-level failures (bad JSON, unknown inbox, skew, signature,
replay, decrypt) that reveal nothing about a space.

Benefits of the decomposition:

* **Isolated testing** — each step has a dedicated unit-test without
  needing a fully-wired ``FederationService``.
* **Extension** — new steps (e.g. quota enforcement, sealed-sender
  unseal) are added by appending to the chain, not by editing a
  200-line monolith.
* **Reuse** — the same chain validates both HTTPS-inbox and
  DataChannel-delivered envelopes.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import nbjson

from ..domain.errors import WrongTypeError
from ..domain.federation import (
    ARCHIVED_ALLOWED_REMOVAL_TYPES,
    MULTI_EVENT_TYPES,
    PENDING_KIND_APPROVAL,
    SPACE_SESSION_ALLOWED_EVENT_TYPES,
    SPACE_WRITE_EVENT_TYPES,
    FederationEvent,
    FederationEventType,
    InstanceSource,
    PairingStatus,
    RemoteInstance,
    is_space_seat,
    pending_kind,
)
from ..domain.pairing_events import (
    CONFIRMS_PAIRING_EVENT_TYPES,
    ENDS_PAIRING_EVENT_TYPES,
)
from ..domain.space import WRITER_ROLES, SpaceRole
from ..domain.space_item import (
    ITEM_REPLAY_PREFIX,
    ITEM_SPECS,
    LEGACY_TWIN_FIELD,
    item_replay_key,
    valid_item_id,
)
from .host_equivalence import acts_as_host
from .multi_recipient import (
    MULTI_TO_INSTANCE,
    multi_audience_includes,
)
from .space_scope import archive_refusal

if TYPE_CHECKING:
    from ..rate_limiter import RateLimiter
    from ..repositories.space_repo import AbstractSpaceRepo

log = logging.getLogger(__name__)

#: Maximum allowed clock skew for inbound envelopes (§24.11 §5).
TIMESTAMP_SKEW_SECONDS = 300

#: Transport label for an envelope the connection-server relay carried
#: (:class:`socialhome.federation.gfs_relay_transport.GfsRelayTransport`).
#: Set on :attr:`InboundContext.transport` by the relay dispatch seam.
TRANSPORT_GFS_RELAY = "gfs_relay"

#: Transport label for an envelope that arrived on OUR GFS mailbox (v_89,
#: one per GFS, shared by our spaces). The same relay, addressed to an
#: anonymous mailbox instead of our instance id: it gets the relay's
#: timestamp window and gates, plus :func:`make_check_mailbox_sender`.
TRANSPORT_GFS_MAILBOX = "gfs_mailbox"

#: Every transport that is the GFS relay (queued, so up to a day old).
RELAY_TRANSPORTS: frozenset[str] = frozenset(
    {TRANSPORT_GFS_RELAY, TRANSPORT_GFS_MAILBOX}
)

#: How long the relay may hold an undelivered envelope. Mirrors
#: :data:`socialhome.global_server.envelope_relay.ENVELOPE_QUEUE_TTL_SECONDS`
#: — duplicated rather than imported because the household half must not
#: depend on the server package, and pinned equal by
#: ``tests/federation/test_inbound_validator.py``.
RELAY_QUEUE_TTL_SECONDS = 24 * 60 * 60

#: Skew budget for a relay-carried envelope.
#:
#: The relay answers ``202`` the moment it accepts a blob, and that
#: acceptance IS the delivery contract: an offline household gets the
#: bytes on its next hello, up to :data:`RELAY_QUEUE_TTL_SECONDS` later.
#: Judging those bytes against the ±300 s live-wire window means every
#: envelope queued for a sleeping household is rejected on arrival — the
#: sender saw a ``202`` and never used the outbox, so the event is simply
#: gone. The window therefore has to cover the queue's own TTL plus the
#: ordinary clock-skew allowance.
#:
#: Widening a timestamp window only costs what the replay defence cannot
#: cover, so the two are pinned together: the durable
#: ``federation_replay_cache`` retention
#: (:data:`socialhome.crypto.REPLAY_CACHE_WINDOW`, pruned by
#: :class:`~socialhome.infrastructure.replay_cache_scheduler
#: .ReplayCachePruneScheduler`) is ≥ this value, so a captured relay
#: envelope replayed anywhere inside the window still hits a remembered
#: ``msg_id``. ``tests/federation/test_inbound_validator.py`` asserts the
#: inequality so nobody can shrink the retention without noticing.
RELAY_TIMESTAMP_SKEW_SECONDS = RELAY_QUEUE_TTL_SECONDS + TIMESTAMP_SKEW_SECONDS


#: Per-household inbound budget (step 5a): envelopes per
#: :data:`INSTANCE_INBOUND_WINDOW_S` one VERIFIED household may deliver to us
#: over the HTTPS inbox and the GFS relay legs together. 600 / min (10 / s)
#: is far above a household's steady traffic and drains a restart's backlog
#: (capability update, sync requests, an outbox of a few hundred) inside a
#: minute; past it the sender is told to wait, never dropped.
#:
#: Counted only once the signature proved who sent the envelope — never on
#: the unauthenticated ``from_instance`` or the inbox id, so a stranger can't
#: spend a real household's budget by naming it — and only once the replay
#: check let it through, so a captured genuine envelope pushed again (a space
#: member re-wrapping a multi frame, a GFS re-pushing a stored one) can't
#: either. A refusal takes the id back out of the replay cache, so the
#: refused envelope is taken when it comes back.
INSTANCE_INBOUND_LIMIT = 600
#: Media chunks (``SPACE_MEDIA_BLOB`` / ``DM_MEDIA_BLOB``) have their own
#: per-household budget, so a video never starves a household's envelopes:
#: 600 chunks of ≤ 512 KiB is ~300 MiB a minute, a 200 MiB video (400
#: chunks) in one window.
INSTANCE_MEDIA_INBOUND_LIMIT = 600
INSTANCE_INBOUND_WINDOW_S = 60


def instance_bucket(instance_id: str, *, media: bool) -> str:
    """The limiter key of *instance_id*'s per-household budget (step 5a)."""
    return f"{'fed-instance-media' if media else 'fed-instance'}:{instance_id}"


class InboundRateLimitedError(ValueError):
    """A verified household went over its per-household budget (step 5a).

    A ``ValueError`` so every caller that refuses on one still refuses, but
    never a final one: the inbox answers ``429`` with ``Retry-After`` (the
    sender's outbox waits and redelivers the same ``msg_id``), and the GFS
    relay legs hold the frame and run it again once the budget frees
    (:class:`~socialhome.services.gfs_relay_inbound.GfsRelayInbound`) —
    the GFS already handed it over. ``bucket`` names the budget, so a
    holder can skip every frame waiting on the same one.
    """

    def __init__(self, message: str, *, bucket: str, retry_after_s: int) -> None:
        super().__init__(message)
        self.bucket = bucket
        self.retry_after_s = retry_after_s


class LoggedRefusal(ValueError):
    """A refusal the pipeline step that raised it has already logged (at
    INFO or DEBUG, naming what it may). Every transport (the inbox route,
    the DataChannel, the GFS WebSocket) drops it quietly — a handled drop,
    never a WARNING with a traceback per frame."""


class NoMemberCardError(LoggedRefusal):
    """A frame on our GFS mailbox (or the directory-seat relay) from a
    sender whose member card we do not hold for the envelope's space
    (:func:`make_check_mailbox_sender`). Expected around a seating: a member
    that just learned our card can send before the host's directory brings
    us its card — the item reaches us again through the §25.6 catch-up."""


class UnpairedPeerRefusedError(LoggedRefusal):
    """An envelope from a household we are unpairing or just unpaired.

    Raised by :func:`make_check_unpairing` (an unpair tombstone) and by
    :func:`make_lookup_instance_by_id` (a DataChannel frame from a peer
    whose row was purged moments ago, sealed before it learned).

    Its text is exactly the ``No instance found`` a stranger gets, so the
    wire answer (404 ``unknown_inbox``) cannot tell the two apart. The type
    is for OUR log only: the step already logged the refusal, so the inbox
    route and the DataChannel must not log each of the ex-peer's envelopes
    again at WARNING.
    """


class ReplayDetectedError(ValueError):
    """An envelope whose ``msg_id`` the replay cache already holds.

    Raised by :func:`make_check_replay`, which runs after the signature
    step: the sender is a paired household whose key signed this envelope,
    and we have seen that envelope before — a retry of a delivery whose
    answer it never got (its POST timed out while we were still working on
    it), or the DataChannel → HTTPS failover's second copy. Nothing is
    applied twice. The type lets the inbox route answer it as "already
    held" (:mod:`socialhome.federation.inbox_reply`) instead of as a
    refusal; its text still starts ``Replay detected`` for every caller
    that reads the message.
    """


# ─── Validation context ─────────────────────────────────────────────────


@dataclass
class InboundContext:
    """Mutable bag of state threaded through the pipeline.

    Steps populate fields; later steps read them. By the time the chain
    finishes without error, ``event`` is a validated ``FederationEvent``
    ready for dispatch.
    """

    #: Raw bytes received from the transport.
    raw_body: bytes = b""

    #: Inbox identifier from the URL path (HTTPS inbox transport).
    inbox_id: str = ""

    #: Instance identifier (WebRTC transport — already known from the
    #: DataChannel connection). When set, the lookup step uses this
    #: instead of ``inbox_id``.
    instance_id: str = ""

    #: Parsed envelope dict (populated by ``parse_json``).
    envelope: dict = field(default_factory=dict)

    #: Resolved RemoteInstance wrapper (populated by ``lookup_instance``).
    instance: Any = None

    #: The sender's approved pairing kept BESIDE its space seat, when the
    #: lookup resolved the seat row by the sender's id (relay, mailbox,
    #: DataChannel) and such a half exists. The envelope is the seat's
    #: unless it turns out to be the pairing's — an event a seat may not
    #: send, or a payload that opens only under the pairing's keys
    #: (:func:`_take_staged`).
    staged_alt: Any = None

    #: Fully validated FederationEvent (populated by ``decrypt_and_parse``).
    event: FederationEvent | None = None

    #: Short-circuit response (set by idempotency or other steps that
    #: want to return early without dispatching). Always set through
    #: :func:`drop`, so it is always :data:`ACCEPTED_RESPONSE`.
    early_response: dict | None = None

    #: Takes this envelope's id back out of the replay cache. Set by the
    #: replay step, cleared once the id is persisted; the pipeline calls it
    #: when a step in between fails with an internal error.
    replay_undo: Callable[[], None] | None = None

    #: Why a step dropped the event (see :func:`drop`). Server-side only —
    #: it is logged and read by tests, never put on the wire.
    drop_reason: str | None = None

    #: Which transport delivered these bytes. Empty for a live wire (RTC
    #: DataChannel, HTTPS inbox); :data:`TRANSPORT_GFS_RELAY` when the
    #: connection-server relay carried them, which is the one case where
    #: the bytes may legitimately be up to a day old.
    transport: str = ""

    #: v_91 — a multi-recipient frame our mailbox opened (its wrap under our
    #: mailbox key, then the body; set by the mailbox leg, never by a wire
    #: field). Its payload is taken as-is — the body seal covered it — and
    #: an unencrypted payload is refused everywhere else; see
    #: :func:`make_check_multi_recipient`.
    multi_frame: bool = False

    #: A binary relay frame's sealed bytes and the frame suite its body
    #: named (set by the relay media leg, never by a wire field). For a
    #: framed event (v_87) the relay pipeline opens them into the event's
    #: payload straight after the header's decrypt, so every later step
    #: judges the real payload.
    frame_payload: bytes = b""
    frame_suite: str | None = None


#: Middleware shape: async callable that takes context + raises or returns.
InboundStep = Callable[[InboundContext], Awaitable[None]]


#: Server-side drop reasons (:attr:`InboundContext.drop_reason`).
DROP_DEDUPED = "deduped"
DROP_BANNED = "banned-from-space"
DROP_DEPROVISIONED_AUTHOR = "deprovisioned-author"
DROP_SUBSCRIBER_WRITE = "subscriber-write"
DROP_HELD_AWAITING_SEAT = "awaiting-seat"
DROP_ARCHIVED_SPACE = "archived-space"
DROP_PAIRING_CANCELLED = "pairing-cancelled"

#: The one body every accepted envelope gets — dispatched OR dropped by a
#: gate. A distinct body per drop reason (``archived-space``,
#: ``subscriber-write``, ``awaiting-seat``, ``deduped``…) and a ``403`` for a
#: ban were an oracle: any signed sender, member or not, could learn that a
#: space exists, is hosted here, is archived, or has banned it, just by
#: reading the answer. Every drop is ``ok`` because the sender is done with
#: the envelope either way (its outbox must stop redelivering). The reason
#: stays server-side in :attr:`InboundContext.drop_reason` and the step's
#: log line.
ACCEPTED_RESPONSE: dict = {"status": "ok"}


def drop(ctx: InboundContext, reason: str) -> None:
    """Short-circuit ``ctx``: stop the chain, answer :data:`ACCEPTED_RESPONSE`.

    ``reason`` is recorded on the context for logging and tests only.
    """
    ctx.drop_reason = reason
    ctx.early_response = dict(ACCEPTED_RESPONSE)


class _InboxInstance:
    """Thin wrapper that exposes ``RemoteInstance`` fields needed by the
    inbound pipeline while also providing a ``from_instance`` attribute
    for cross-checking the ``from_instance`` field in the envelope."""

    __slots__ = ("_inst", "_staged")

    def __init__(self, inst: RemoteInstance, *, staged: bool = False) -> None:
        self._inst = inst
        self._staged = staged

    @property
    def staged(self) -> bool:
        """Whether this is a pending pairing kept BESIDE the household's
        space seat (:class:`~socialhome.federation.pending_pairing
        .PendingPairings`) instead of in its row. The row still says
        "confirmed seat", so what may arrive under the half's keys is held
        to :func:`make_check_staged_half`, and an approval's envelope goes
        on only once it has confirmed the pairing
        (:func:`make_confirm_relay_approval`)."""
        return self._staged

    @property
    def local_inbox_id(self) -> str:
        """Our inbox id of this row / half — what names the handshake an
        envelope was read under (:func:`make_confirm_relay_approval`)."""
        return self._inst.local_inbox_id

    @property
    def pending_kind(self) -> str | None:
        """Which handshake a pending half is (``code`` / ``request`` /
        ``approval``) — read by :func:`make_check_staged_half`."""
        return pending_kind(self._inst)

    @property
    def from_instance(self) -> str:
        return self._inst.id

    @property
    def remote_identity_pk(self) -> str:
        return self._inst.remote_identity_pk

    @property
    def relay_via(self) -> str | None:
        """The seat's relay — empty for a member seated from a host's
        directory (v_89, ``make_check_relay_opt_in``)."""
        return self._inst.relay_via

    @property
    def remote_pq_identity_pk(self) -> str | None:
        return self._inst.remote_pq_identity_pk

    @property
    def sig_suite(self) -> str:
        return self._inst.sig_suite

    @property
    def key_remote_to_self(self) -> str:
        return self._inst.key_remote_to_self

    @property
    def source(self) -> InstanceSource:
        """How the row came to exist — read by the peer-class gate."""
        return self._inst.source

    @property
    def status(self) -> PairingStatus:
        """Pairing status — read by the unpair-tombstone gate."""
        return self._inst.status

    @property
    def gfs_relay(self) -> bool:
        """Our relay opt-in for this peer — read by the relay gate."""
        return self._inst.gfs_relay


# ─── Individual steps ────────────────────────────────────────────────────


#: The replay-cache namespaces of ids claimed OUTSIDE the envelope pipeline
#: (:meth:`FederationService.note_replay_id`): an item's ``(origin, id)``, a
#: GFS join request's nonce, an invite bootstrap's nonce. The cache is keyed
#: by the raw string, so an envelope ``msg_id`` in one of them is refused —
#: otherwise any signed sender could claim another household's item (or its
#: legacy twin) at a receiver before it arrives.
#: v_98 — a routed forward leg's route id, claimed once at its target
#: (``SpaceRoutedHandler``, the replay fix).
ROUTED_REPLAY_PREFIX: str = "routed:"

RESERVED_REPLAY_PREFIXES: tuple[str, ...] = (
    ITEM_REPLAY_PREFIX,
    "gfs-join:",
    "invite-bootstrap:",
    ROUTED_REPLAY_PREFIX,
)


def make_parse_json(*, loads) -> InboundStep:
    """Step 1: parse raw bytes → envelope dict."""

    async def parse_json(ctx: InboundContext) -> None:
        try:
            ctx.envelope = loads(ctx.raw_body)
        except Exception as exc:
            raise ValueError(f"Invalid JSON body: {exc}") from exc

        required = (
            "msg_id",
            "event_type",
            "from_instance",
            "to_instance",
            "timestamp",
            "encrypted_payload",
            "sig_suite",
            "signatures",
        )
        missing = [f for f in required if f not in ctx.envelope]
        if missing:
            raise ValueError(f"Missing required fields: {missing}")
        # §24.11 #17: type-check required string fields. Without this a
        # peer could send e.g. ``"from_instance": ["a", "b"]`` and downstream
        # code would happily plumb the list value into ban-check / replay
        # cache keys.
        for str_field in (
            "msg_id",
            "event_type",
            "from_instance",
            "to_instance",
            "timestamp",
            "encrypted_payload",
            "sig_suite",
        ):
            if not isinstance(ctx.envelope[str_field], str):
                raise WrongTypeError(f"{str_field} must be a string")
        if not isinstance(ctx.envelope["signatures"], dict):
            raise WrongTypeError("signatures must be a dict keyed by algorithm")
        if ctx.envelope["msg_id"].startswith(RESERVED_REPLAY_PREFIXES):
            raise ValueError("msg_id in a reserved replay namespace")

        # Validate event_type early — reject unknown types before burning
        # CPU on instance lookup / crypto. Matches original §24.11 order.
        try:
            FederationEventType(ctx.envelope["event_type"])
        except ValueError as exc:
            raise ValueError(
                f"Unknown event_type: {ctx.envelope['event_type']!r}"
            ) from exc

    return parse_json


def make_check_event_types(allowed: frozenset[FederationEventType]) -> InboundStep:
    """Step 1b (a transport that carries one kind of event): refuse any
    ``event_type`` outside *allowed* — before the lookup and any crypto.

    A binary media body on the inbox (proto v_81) carries media chunks
    only; a signed envelope of any other type belongs in a JSON body and
    is refused here, so the binary shape never becomes a second door for
    the whole event vocabulary.
    """

    async def check_event_types(ctx: InboundContext) -> None:
        event_type = FederationEventType(ctx.envelope["event_type"])
        if event_type not in allowed:
            raise ValueError(f"Event type not allowed here: {event_type.value!r}")

    return check_event_types


#: A lookup's last resort (v_98): the transient row of a direct answer
#: under a reply key we made (:meth:`~socialhome.federation.reply_keys
#: .ReplyKeys.instance_for`), read off the parsed envelope. ``None``: none.
ReplyKeyFallback = Callable[[InboundContext], Any]


def make_lookup_instance(
    *, repo, lookup_fn, fallback: ReplyKeyFallback | None = None
) -> InboundStep:
    """Step 2 (inbox): resolve RemoteInstance by inbox_id — or, with no row
    for it and a *fallback* wired (v_98), the transient row of a direct
    answer under a reply key we made for that inbox id."""

    async def lookup_instance(ctx: InboundContext) -> None:
        instance = await lookup_fn(repo, ctx.inbox_id)
        if instance is None and fallback is not None:
            instance = fallback(ctx)
        if instance is None:
            raise ValueError(f"No instance found for inbox_id={ctx.inbox_id!r}")
        # Provisional row written by ``AutoPairCoordinator.request_via``
        # before the ack from C arrives: the inbox_id is real but the
        # ``remote_identity_pk`` / session keys haven't been filled in
        # yet. If C's first envelope races ahead of the relay ack,
        # downstream signature verification reads an empty pk and 403s.
        # Treat the row as not-yet-ready so the response surfaces as
        # 404 ``No instance found`` — the outbox retries 404 (see
        # ``_redeliver_envelope``), the ack lands on us in the meantime,
        # the next retry decodes cleanly.
        if not instance.remote_identity_pk:
            raise ValueError(
                f"No instance found for inbox_id={ctx.inbox_id!r}",
            )
        ctx.instance = instance

    return lookup_instance


def make_lookup_instance_by_id(
    *,
    repo,
    unpaired_recently: Callable[[str], bool] | None = None,
    staged_for: Callable[[str], RemoteInstance | None] | None = None,
    fallback: ReplyKeyFallback | None = None,
) -> InboundStep:
    """Step 2 (WebRTC): resolve RemoteInstance by instance_id.

    *fallback* (v_98): with no row at all, the transient row of a direct
    answer under a reply key we made (a frame on a link to a household we
    hold no row for).

    When the envelope arrives over a DataChannel the sender's
    ``instance_id`` is already known from the peer connection. This
    step fetches the full ``RemoteInstance`` row so later steps (sig
    verify, decrypt) have the keys they need.

    ``unpaired_recently`` names the households whose pairing ended moments
    ago. Their frames still in flight were sealed before they learned of
    the unpair (our ``UNPAIR`` and their DataChannel traffic travel
    independently, so nothing orders the two); they are refused with
    :class:`UnpairedPeerRefusedError` — the same ``No instance found`` a
    stranger gets, logged quietly instead of at WARNING. The window is
    bounded by the callback (:data:`~socialhome.federation
    .federation_service.UNPAIR_SEND_RACE_S`), so an ex-peer that keeps
    talking after it is loud again.
    """

    async def lookup_instance_by_id(ctx: InboundContext) -> None:
        # Tombstones included: :func:`make_check_unpairing` refuses them.
        instance = await repo.get_instance(ctx.instance_id, include_unpairing=True)
        if instance is None and fallback is not None:
            transient = fallback(ctx)
            if transient is not None:
                ctx.instance = transient
                return
        if instance is None:
            ref = f"No instance found for instance_id={ctx.instance_id!r}"
            if unpaired_recently is not None and unpaired_recently(ctx.instance_id):
                log.info(
                    "inbound: dropping %r from %s — unpaired moments ago, "
                    "sent before it learned",
                    ctx.envelope.get("event_type"),
                    ctx.instance_id,
                )
                raise UnpairedPeerRefusedError(ref)
            raise ValueError(ref)
        # See :func:`make_lookup_instance` — a provisional row (created
        # at ``request_via`` time, before the relay ack lands) has an
        # empty ``remote_identity_pk`` and would 403 at sig verify.
        # Mirror the 404 path so the outbox retry layer picks up.
        if not instance.remote_identity_pk:
            raise ValueError(
                f"No instance found for instance_id={ctx.instance_id!r}",
            )
        # Wrap in the same shape the HTTPS inbox lookup returns so the
        # remaining pipeline steps (sig verify, decrypt) work unchanged.
        ctx.instance = _InboxInstance(instance)
        if staged_for is not None and is_space_seat(instance):
            # ``staged_for`` (``PendingPairings.keyed_for``): the approved
            # pairing waiting beside this seat, if any. Its household has
            # one id and, here, two sets of keys.
            half = staged_for(instance.id)
            if half is not None:
                ctx.staged_alt = _InboxInstance(half, staged=True)

    return lookup_instance_by_id


def make_check_timestamp() -> InboundStep:
    """Step 3: reject when clock skew exceeds the transport's threshold.

    ±300 s on a live wire. A relay-carried envelope
    (:data:`TRANSPORT_GFS_RELAY`) gets
    :data:`RELAY_TIMESTAMP_SKEW_SECONDS` instead — see that constant for
    why, and for the replay-retention invariant that pays for it.
    """

    async def check_timestamp(ctx: InboundContext) -> None:
        timestamp_str = ctx.envelope["timestamp"]
        try:
            envelope_ts = datetime.fromisoformat(
                timestamp_str,
            )
        except ValueError as exc:
            raise ValueError(f"Unparseable timestamp: {timestamp_str!r}") from exc
        max_skew = (
            RELAY_TIMESTAMP_SKEW_SECONDS
            if ctx.transport in RELAY_TRANSPORTS
            else TIMESTAMP_SKEW_SECONDS
        )
        skew = abs((datetime.now(UTC) - envelope_ts).total_seconds())
        if skew > max_skew:
            raise ValueError(f"Timestamp skew too large: {skew:.1f}s (max {max_skew}s)")

    return check_timestamp


def _take_staged(ctx: InboundContext) -> None:
    """The envelope is the approved pairing's, not the seat's: go on with
    the half kept beside the seat (:attr:`InboundContext.staged_alt`).

    Over the GFS relay that pairing must itself be a relay pairing (its
    code had a GFS reach, so OUR half holds the opt-in) — the rule
    :func:`make_check_relay_opt_in` applies to a paired peer's row."""
    half = ctx.staged_alt
    ctx.staged_alt = None
    if (
        ctx.transport in RELAY_TRANSPORTS
        and getattr(half, "gfs_relay", False) is not True
    ):
        log.info(
            "inbound: refusing a relayed %r under the keys of a pending "
            "pairing without a GFS reach",
            ctx.envelope.get("event_type"),
        )
        raise ValueError("GFS relay is not enabled for this peer")
    ctx.instance = half


def make_check_peer_class(
    *,
    may_abort: Callable[[str], bool] | None = None,
) -> InboundStep:
    """Step 2b: hold a space-scoped peer to the space vocabulary (§D2b).

    Runs straight after the instance lookup — the first point at which
    the sender's *class* is known — and before any crypto, so an
    off-vocabulary envelope costs a set lookup.

    A row whose
    :data:`~socialhome.domain.federation.InstanceSource.SPACE_SESSION`
    source says "we met through an invite link" may exchange the space's
    own federation events and nothing else; anything outside
    :data:`~socialhome.domain.federation.SPACE_SESSION_ALLOWED_EVENT_TYPES`
    is rejected with the pipeline's ordinary ``ValueError``.

    Note this is *independent* of the ban step, which only fires when the
    envelope carries a ``space_id`` — most of the traffic this gate
    refuses (DMs, presence, calls, the user roster) carries none and
    would sail past every other check in the chain.
    """

    async def check_peer_class(ctx: InboundContext) -> None:
        source = getattr(ctx.instance, "source", None)
        if source is not InstanceSource.SPACE_SESSION:
            return
        raw_type = ctx.envelope["event_type"]
        # ``parse_json`` already proved this is a known member.
        event_type = FederationEventType(raw_type)
        if event_type in SPACE_SESSION_ALLOWED_EVENT_TYPES:
            return
        sender = getattr(ctx.instance, "from_instance", "")
        if (
            event_type is FederationEventType.PAIRING_ABORT
            and may_abort is not None
            and may_abort(sender)
        ):
            # The one pairing event a seat may send, and only while a
            # pairing code's half is kept beside it
            # (``PendingPairings.has_code_half``): the household cancelled
            # the handshake. It travels as the seat's own traffic so it
            # arrives however the two reach each other; its handler
            # cancels only the half of the code it names.
            return
        if ctx.staged_alt is not None:
            # Not something a seat sends: it can only be the approved
            # pairing's (the signature and the pairing's keys decide).
            _take_staged(ctx)
            return
        # INFO, not WARNING: an older peer that still sends a type we now
        # refuse is a normal, expected rejection, and this surface is
        # reachable by anyone holding an invite link. Type + sender only
        # — never the payload, which is the sender's to keep.
        log.info(
            "inbound: refusing %r from space-scoped instance %s — not "
            "permitted for a household seated from an invite link",
            raw_type,
            getattr(ctx.instance, "from_instance", ""),
        )
        raise ValueError(
            f"Event type {raw_type!r} is not permitted from a space-scoped peer",
        )

    return check_peer_class


def make_check_staged_half() -> InboundStep:
    """Step 2b': a pending pairing kept beside a space seat is read under
    its keys only when it is an **approval**
    (:func:`~socialhome.domain.federation.pending_kind`).

    The household's row is still its seat — "confirmed" to every handler —
    so the half's keys must not open the door a row's ``pending_*`` status
    keeps shut. An approval is a pairing our people approved that waits
    for the other household's first envelope under the new keys (a
    trust-relay approval; a pairing code after our admin entered it): that
    envelope confirms the pair before dispatch, or is refused
    (:func:`make_confirm_relay_approval`). A pairing code nobody verified
    and our own keyless request open nothing.

    Refused like an unknown inbox. Runs straight after the lookup, before
    any crypto. A no-op for every row.
    """

    async def check_staged_half(ctx: InboundContext) -> None:
        inst = ctx.instance
        if getattr(inst, "staged", False) is not True:
            return
        if getattr(inst, "pending_kind", None) == PENDING_KIND_APPROVAL:
            return
        log.info(
            "inbound: refusing %r under the keys of an unconfirmed pairing",
            ctx.envelope.get("event_type"),
        )
        raise ValueError(f"No instance found for inbox_id={ctx.inbox_id!r}")

    return check_staged_half


def make_check_relay_opt_in() -> InboundStep:
    """Step 2c: a paired peer may reach us over the GFS relay only if WE
    opted into the relay with it.

    An envelope that the connection-server relay carried
    (:data:`TRANSPORT_GFS_RELAY`) from any peer other than a
    :data:`~socialhome.domain.federation.InstanceSource.SPACE_SESSION` one
    whose ``gfs_relay`` opt-in is off is refused (fail closed): the relay fallback is a
    per-pair decision of this household, and a peer must not be able to
    move the pair onto a connection server on its own. A row without the
    attribute counts as not opted in (fail closed).

    A household seated from an invite link
    (:data:`~socialhome.domain.federation.InstanceSource.SPACE_SESSION`)
    is relay-only by construction and is left to
    :func:`make_check_peer_class` (and, for a seat made from a host's member
    directory, :func:`make_check_mailbox_sender`). Live wires (RTC, HTTPS inbox) are not
    touched. Runs straight after the lookup, before any crypto.
    """

    async def check_relay_opt_in(ctx: InboundContext) -> None:
        if ctx.transport not in RELAY_TRANSPORTS:
            return
        # Fail closed: only a link-joined row (relay-only by construction)
        # is exempt; every other source — today ``manual``, tomorrow
        # whatever is added — needs the explicit opt-in.
        if getattr(ctx.instance, "source", None) is InstanceSource.SPACE_SESSION:
            return
        if getattr(ctx.instance, "gfs_relay", False) is True:
            return
        # Type + sender only — never the payload.
        log.info(
            "inbound: refusing a relayed %r from %s — the GFS relay is not "
            "enabled for this paired household",
            ctx.envelope.get("event_type"),
            getattr(ctx.instance, "from_instance", ""),
        )
        raise ValueError("GFS relay is not enabled for this peer")

    return check_relay_opt_in


def make_check_multi_recipient(*, own_instance_id: str) -> InboundStep:
    """Step 1b (v_91): hold ``to_instance = "*…"`` to multi-recipient frames.

    A multi-recipient envelope is addressed to the member households its
    sender listed (``"*:" + tags``, :func:`~socialhome.federation
    .multi_recipient.multi_audience_includes`) inside a body sealed under
    a key wrapped to their mailboxes, its payload as-is, so:

    * outside a multi frame (every RTC, HTTPS and ordinary relay frame) any
      ``to_instance`` starting with ``"*"`` is refused — the star must not
      ride a path that never opened a wrap;
    * in one (:attr:`InboundContext.multi_frame`, set by the mailbox leg
      after the wrap and body opened), the
      frame must have come over our mailbox, carry an event type of
      :data:`~socialhome.domain.federation.MULTI_EVENT_TYPES`, list OUR tag
      in its signed audience (a recipient cannot re-push a captured frame
      to a household the sender left out) and name its space (the payload's
      own ``space_id`` must match it, :func:`make_decrypt_and_parse`).

    Straight after the JSON parse: field compares and one hash, before any
    lookup.
    """

    async def check_multi_recipient(ctx: InboundContext) -> None:
        to_instance = ctx.envelope.get("to_instance")
        star = isinstance(to_instance, str) and to_instance.startswith(
            MULTI_TO_INSTANCE
        )
        if not ctx.multi_frame:
            if star:
                raise ValueError(
                    "a multi-recipient envelope outside a multi-recipient frame"
                )
            return
        if ctx.transport != TRANSPORT_GFS_MAILBOX:
            raise ValueError("a multi-recipient frame rides a mailbox only")
        try:
            event_type = FederationEventType(ctx.envelope.get("event_type"))
        except ValueError:
            raise ValueError(
                "a multi-recipient frame of an unknown event type"
            ) from None
        if event_type not in MULTI_EVENT_TYPES:
            raise ValueError(
                f"{event_type.value!r} never rides a multi-recipient frame"
            )
        if not multi_audience_includes(to_instance, own_instance_id):
            # Type only — never the tags or a mailbox.
            log.info(
                "inbound: refusing a %r multi-recipient envelope not addressed "
                "to this household",
                event_type.value,
            )
            raise ValueError("multi-recipient envelope not addressed to us")
        space_id = ctx.envelope.get("space_id")
        if not isinstance(space_id, str) or not space_id:
            raise ValueError("multi-recipient envelope names no space")

    return check_multi_recipient


def make_check_mailbox_sender(
    allowed: Callable[[], Callable[[str, str], Awaitable[bool]] | None],
) -> InboundStep:
    """Step 2a (v_89): a frame that arrived on our GFS mailbox
    (:data:`TRANSPORT_GFS_MAILBOX`) — or on the instance-addressed relay from
    a household seated from a host's directory — is taken only from a sender
    whose verified member card we hold for the envelope's space.

    Our ONE mailbox serves every space we reach through that GFS, and every
    writer member of those spaces may send to it — so the address alone
    authorizes nothing. ``allowed()`` returns the member directory's check
    ``(sender, space_id) -> bool``: we are in the space and hold the
    sender's card for it (the host's from the ACK, a member's from the
    host's directory, a joiner's from its redeem). Runs straight after the
    instance lookup (``from_instance`` and ``space_id`` are signed routing
    fields — the signature step later proves the sender wrote them), before
    any crypto. A space-less ``SPACE_*`` envelope never rides a mailbox (senders
    send those instance-addressed); a space-less other event (the
    capabilities exchange) goes on to the ordinary seat checks. Fails
    closed: no check wired → refused."""

    async def check_mailbox_sender(ctx: InboundContext) -> None:
        on_mailbox = ctx.transport == TRANSPORT_GFS_MAILBOX
        # A household seated from a host's directory (a ``space_session``
        # row with no relay of its own) is held to the same card check on
        # the instance-addressed relay — it must not skip the gate by
        # addressing our instance id instead of our mailbox.
        directory_seat = (
            ctx.transport == TRANSPORT_GFS_RELAY
            and getattr(ctx.instance, "source", None) is InstanceSource.SPACE_SESSION
            and not getattr(ctx.instance, "relay_via", None)
        )
        if not on_mailbox and not directory_seat:
            return
        space_id = ctx.envelope.get("space_id")
        if space_id in (None, ""):
            if not on_mailbox:
                return  # space-less: the seat vocabulary judges it
            if str(ctx.envelope.get("event_type") or "").startswith("space_"):
                log.info(
                    "inbound: refusing a space-less %r envelope on a mailbox",
                    ctx.envelope.get("event_type"),
                )
                raise ValueError("a space event on a mailbox must name its space")
            return
        sender = ctx.envelope.get("from_instance")
        check = allowed()
        if (
            check is None
            or not isinstance(sender, str)
            or not isinstance(space_id, str)
            or not await check(sender, space_id)
        ):
            # Type only — never the space id or the mailbox.
            log.info(
                "inbound: refusing a %r envelope on a mailbox from a sender "
                "with no card for its space",
                ctx.envelope.get("event_type"),
            )
            raise NoMemberCardError("no member card of this sender for this space")

    return check_mailbox_sender


def make_check_unpairing(
    *,
    on_refused: Callable[[str], Awaitable[bool]] | None = None,
) -> InboundStep:
    """Step 4b: an unpair tombstone may send us ``UNPAIR`` and nothing else.

    A :data:`~socialhome.domain.federation.PairingStatus.UNPAIRING` row is a
    household we unpaired while it was offline. The row survives only so the
    outbox can still deliver our ``UNPAIR``; the peer does not know yet and
    keeps talking to us as if paired. None of that may land: every envelope
    except its own ``UNPAIR`` (which ends the tombstone) is refused with the
    exact error a household we never knew gets — ``No instance found`` →
    404 — so the peer's outbox treats us the same as after the purge.

    Runs after :func:`make_verify_signature`, so ``on_refused`` (pull our
    queued ``UNPAIR`` forward: the peer has just proven it is online) fires
    only for the genuine peer, never for a stranger replaying the inbox id.
    It returns whether the ``UNPAIR`` was actually pulled forward; only that
    refusal logs at INFO. Every repeat until our next failed attempt parks
    the row again logs at DEBUG, so an ex-peer that keeps sending cannot
    turn each envelope into an INFO line (nor, see
    :meth:`~socialhome.repositories.outbox_repo.SqliteOutboxRepo.expedite`,
    into a DB write).
    """

    async def check_unpairing(ctx: InboundContext) -> None:
        if getattr(ctx.instance, "status", None) is not PairingStatus.UNPAIRING:
            return
        if ctx.envelope["event_type"] == FederationEventType.UNPAIR.value:
            return
        sender = getattr(ctx.instance, "from_instance", "")
        expedited = False
        if on_refused is not None and sender:
            try:
                expedited = await on_refused(sender)
            except Exception:
                log.warning(
                    "inbound: could not expedite the UNPAIR to %s",
                    sender,
                    exc_info=True,
                )
        log.log(
            logging.INFO if expedited else logging.DEBUG,
            "inbound: refusing %r from %s — unpaired, UNPAIR still pending%s",
            ctx.envelope["event_type"],
            sender,
            " (sending it now)" if expedited else "",
        )
        ref = ctx.inbox_id or ctx.instance_id
        raise UnpairedPeerRefusedError(f"No instance found for {ref!r}")

    return check_unpairing


def _known_event_type(raw: object) -> FederationEventType | None:
    try:
        return FederationEventType(raw)
    except ValueError:
        return None


def make_confirm_relay_approval(
    *,
    on_contact: Callable[[str, str], Awaitable[object]],
    on_cancel: Callable[[str, str], Awaitable[object]] | None = None,
) -> InboundStep:
    """Step 6b: an approved trust-relay pair confirms on the requester's
    first authenticated envelope.

    When our admin approves a household's introduction (§11 simple
    pairing), the row is stored ``pending_sent`` with the keys derived for
    it — not confirmed: the requester may have cancelled meanwhile, and a
    one-sided confirmed row would be a pairing it never agreed to. The
    requester confirms on its side when our ack reaches it, and from then
    on it talks to us; the first envelope of its that passes the signature
    check AND decrypts under the session key (so after
    :func:`make_decrypt_and_parse`) proves it holds the DH secret its
    introducer vouched for — it completed the pairing. ``on_contact``
    confirms the row then, before the event is dispatched.

    Only a keyed ``pending_sent`` row is such an approval
    (:func:`~socialhome.domain.federation.pending_kind`); a pairing-code
    half-pair (``pending_received``) is confirmed only by this household's
    own verification step, never by anything the pending peer sends.
    ``on_contact`` returns whether the pair is confirmed now.

    An approval in the row is fail-soft: a promotion error is logged and
    the envelope proceeds (the row says ``pending_sent`` to every handler).
    An approval kept beside a space seat (``ctx.instance.staged``) fails
    CLOSED: the row for that household is still its seat, so every handler
    would take the sender for a confirmed household — unless the pair IS
    confirmed (by this envelope, or by another of the requester's that got
    here first), the envelope is refused with the answer an unknown inbox
    gets. That refusal is final for this envelope (its id is in the replay
    cache by now): it happens only when our admin withdrew the approval,
    or it expired, between the lookup and this step.
    """

    async def confirm_relay_approval(ctx: InboundContext) -> None:
        inst = ctx.instance
        if getattr(inst, "status", None) is not PairingStatus.PENDING_SENT:
            return
        if not getattr(inst, "remote_identity_pk", ""):
            return
        sender = getattr(inst, "from_instance", "")
        # The handshake this envelope was verified and decrypted under.
        inbox_id = str(getattr(inst, "local_inbox_id", "") or "")
        staged = getattr(inst, "staged", False) is True
        event_type = _known_event_type(ctx.envelope.get("event_type"))
        if event_type in ENDS_PAIRING_EVENT_TYPES:
            # The peer cancelled (or unpaired): never a confirmation. A
            # row approval is left to the event's handler, which drops the
            # pending row. A half beside a seat has no row of its own —
            # the handlers would act on the SEAT — so it is cancelled here
            # (exactly the half these keys belong to) and the envelope is
            # answered without a dispatch.
            if staged:
                if on_cancel is not None:
                    await on_cancel(sender, inbox_id)
                drop(ctx, DROP_PAIRING_CANCELLED)
            return
        confirmed: object = False
        try:
            # Fail closed: only an event the peer sends once ITS side is
            # confirmed proves that (``domain.pairing_events``). A
            # handshake message, or a type nobody classified, confirms
            # nothing.
            if event_type in CONFIRMS_PAIRING_EVENT_TYPES:
                confirmed = await on_contact(sender, inbox_id)
        except Exception:
            log.warning(
                "inbound: could not confirm the approved pairing with %s",
                sender,
                exc_info=True,
            )
        if staged and confirmed is not True:
            log.info(
                "inbound: refusing %r from %s — its approved pairing did not confirm",
                ctx.envelope.get("event_type"),
                sender,
            )
            raise ValueError(f"No instance found for inbox_id={ctx.inbox_id!r}")

    return confirm_relay_approval


def make_verify_signature(*, encoder) -> InboundStep:
    """Step 4: suite-aware signature verification.

    Reads ``sig_suite`` + the ``signatures`` map from the envelope.
    Every algorithm named in the suite must have a matching entry in
    the map and the matching public key on
    :class:`RemoteInstance`. Verification is AND across every
    algorithm — a hybrid envelope whose PQ signature fails is rejected
    even if the classical signature would pass.
    """

    async def verify_signature(ctx: InboundContext) -> None:
        data = ctx.envelope
        # §24.11 #1 / #14: bind ``from_instance`` to the verified signer.
        # Without this, peer A whose Ed25519 key signs the envelope can
        # claim ``from_instance: B`` and downstream the ban check, replay
        # cache, and event dispatch would consume the unauthenticated
        # claim. We compare *before* signature verification so peers that
        # mis-route an envelope get a clean rejection without burning
        # crypto cycles.
        signer_id = ctx.instance.from_instance
        claimed_from = data["from_instance"]
        if claimed_from != signer_id:
            raise ValueError("Invalid envelope signature")
        # Reconstruct the signed bytes (envelope without the signatures map).
        # CANONICAL FIELD ORDER — must stay byte-identical to the order in
        # FederationService.send_event and resign_for_redelivery (the signer
        # side), or signatures fail to verify. Changing a field here means
        # changing it there too.
        envelope_for_verify = {
            "msg_id": data["msg_id"],
            "event_type": data["event_type"],
            "from_instance": data["from_instance"],
            "to_instance": data["to_instance"],
            "timestamp": data["timestamp"],
            "encrypted_payload": data["encrypted_payload"],
            "space_id": data.get("space_id"),
            "proto_version": data.get("proto_version", 1),
            "sig_suite": data["sig_suite"],
        }
        envelope_bytes = nbjson.dumps(envelope_for_verify)

        def _verifies(instance: Any) -> bool:
            pq_hex = getattr(instance, "remote_pq_identity_pk", None)
            return bool(
                encoder.verify_signatures_all(
                    envelope_bytes,
                    suite=data["sig_suite"],
                    signatures=data["signatures"],
                    ed_public_key=bytes.fromhex(instance.remote_identity_pk),
                    pq_public_key=bytes.fromhex(pq_hex) if pq_hex else None,
                )
            )

        if _verifies(ctx.instance):
            return
        if ctx.staged_alt is not None and _verifies(ctx.staged_alt):
            # Not under the seat row's keys (a seat holds no post-quantum
            # key), but under those of the approved pairing beside it: a
            # hybrid-suite pairing's envelope on a transport that knows
            # the sender only by its id.
            _take_staged(ctx)
            return
        raise ValueError("Invalid envelope signature")

    return verify_signature


def make_check_instance_rate(
    *,
    limiter: RateLimiter | None,
    media_event_types: frozenset[FederationEventType],
) -> InboundStep:
    """Step 4a: the verified sender's per-household budget.

    Runs after :func:`make_verify_signature` (which bound ``from_instance``
    to the key that signed) and straight after :func:`make_check_replay` (a
    replay is refused there, never charged). A refusal calls
    ``ctx.replay_undo`` — nothing about the envelope is kept, so its
    redelivery with the same ``msg_id`` is taken. One bucket per household for envelopes
    (:data:`INSTANCE_INBOUND_LIMIT`) and one for media chunks
    (:data:`INSTANCE_MEDIA_INBOUND_LIMIT`), whatever inbox or GFS carried
    them — each envelope runs this chain once, so it is counted once.

    Charged only where a refusal is redelivered: the HTTPS inbox
    (``ctx.inbox_id``; ``429`` + ``Retry-After``, the outbox waits) and the
    GFS relay legs (:data:`RELAY_TRANSPORTS`; the frame is held and run
    again). A DataChannel frame is neither charged nor refused: the channel
    has no redelivery (a refusal would lose the frame), and it is read one
    frame at a time, so a peer can't outrun our processing on it anyway.
    No limiter wired → no budget.
    """
    media_values = frozenset(t.value for t in media_event_types)

    async def check_instance_rate(ctx: InboundContext) -> None:
        if limiter is None:
            return
        if not ctx.inbox_id and ctx.transport not in RELAY_TRANSPORTS:
            return
        sender = str(ctx.envelope.get("from_instance") or "")
        media = ctx.envelope.get("event_type") in media_values
        limit = INSTANCE_MEDIA_INBOUND_LIMIT if media else INSTANCE_INBOUND_LIMIT
        bucket = instance_bucket(sender, media=media)
        if limiter.is_allowed(bucket, limit=limit, window_s=INSTANCE_INBOUND_WINDOW_S):
            return
        if ctx.replay_undo is not None:
            ctx.replay_undo()
            ctx.replay_undo = None
        raise InboundRateLimitedError(
            f"Rate limited: {sender!r} over its inbound budget",
            bucket=bucket,
            retry_after_s=limiter.retry_after_s(
                bucket, window_s=INSTANCE_INBOUND_WINDOW_S
            )
            or 1,
        )

    return check_instance_rate


def make_check_replay(*, replay_cache) -> InboundStep:
    """Step 5: replay cache check (after sig verify to prevent DoS)."""

    async def check_replay(ctx: InboundContext) -> None:
        msg_id = ctx.envelope["msg_id"]
        from_instance = str(ctx.envelope.get("from_instance") or "")
        if replay_cache.seen(
            msg_id,
            from_instance=from_instance,
            now=datetime.now(UTC),
        ):
            raise ReplayDetectedError(
                f"Replay detected: msg_id={msg_id!r} from={from_instance!r}",
            )
        ctx.replay_undo = lambda: replay_cache.forget(msg_id)

    return check_replay


def make_decrypt_and_parse(*, key_manager, encoder, loads) -> InboundStep:
    """Steps 6+7: decrypt payload + parse inner JSON → FederationEvent."""

    def _open_payload(instance: Any, encrypted_payload: Any) -> str:
        try:
            session_key = key_manager.decrypt(instance.key_remote_to_self)
        except Exception as exc:
            raise ValueError(f"Failed to decrypt session key: {exc}") from exc
        try:
            return encoder.decrypt_payload(encrypted_payload, session_key)
        except Exception as exc:
            raise ValueError(f"Failed to decrypt payload: {exc}") from exc

    async def decrypt_and_parse(ctx: InboundContext) -> None:
        data = ctx.envelope
        if ctx.multi_frame:
            # v_91: one body for every recipient, sealed whole under the
            # body key its wrap delivered — the payload inside is as-is.
            decrypted_json = data["encrypted_payload"]
            if not isinstance(decrypted_json, str):
                raise ValueError("multi-recipient payload is not a JSON string")
        else:
            try:
                decrypted_json = _open_payload(ctx.instance, data["encrypted_payload"])
            except ValueError:
                if ctx.staged_alt is None:
                    raise
                # Not the seat's keys. The sender is seated AND we approved
                # a pairing with it: this is its first word under the
                # pairing's keys, on a transport that knows it only by its
                # id — or it is nothing we can read.
                half = ctx.staged_alt
                decrypted_json = _open_payload(half, data["encrypted_payload"])
                _take_staged(ctx)

        try:
            inner = loads(decrypted_json)
        except Exception as exc:
            raise ValueError(f"Decrypted payload is not valid JSON: {exc}") from exc

        if (
            ctx.multi_frame
            and isinstance(inner, dict)
            and "space_id" in inner
            and inner["space_id"] != data.get("space_id")
        ):
            # v_91: the payload must name the space the signed envelope
            # names — a payload pointing elsewhere is refused before any
            # handler reads it. Never the space ids in the log.
            raise ValueError("multi-recipient payload names another space")

        ctx.event = FederationEvent(
            msg_id=data["msg_id"],
            event_type=FederationEventType(data["event_type"]),
            from_instance=data["from_instance"],
            to_instance=data["to_instance"],
            timestamp=data["timestamp"],
            payload=inner,
            space_id=data.get("space_id"),
            epoch=data.get("epoch"),
        )

    return decrypt_and_parse


def make_idempotency_check(*, cache_holder) -> InboundStep:
    """Step 8: optional idempotency_key de-dup.

    ``cache_holder`` is a callable returning the ``IdempotencyCache``
    or ``None`` (lazily resolved because it's attached after startup).
    """

    async def idempotency_check(ctx: InboundContext) -> None:
        cache = cache_holder()
        if cache is None or ctx.event is None:
            return
        inner = ctx.event.payload
        ik = inner.get("idempotency_key") if isinstance(inner, dict) else None
        if not isinstance(ik, str) or not ik:
            return
        key = (ctx.event.event_type.value, ctx.event.from_instance, ik)
        if not cache.check_and_mark(key):
            log.debug(
                "inbound: dropped idempotent duplicate event_type=%s key=%s",
                ctx.event.event_type.value,
                ik,
            )
            drop(ctx, DROP_DEDUPED)

    return idempotency_check


def make_claim_item_twin(*, note_replay_id) -> InboundStep:
    """v_97 (M10) — the legacy event a v_97 member gets in the 14-day window
    beside a GFS space's item names the item (:data:`LEGACY_TWIN_FIELD`):
    claim that item's replay key, so whichever of the two comes second is a
    copy (dropped as deduped). The origin is the envelope's proven sender,
    so nobody can claim another household's item. The field is stripped
    whatever it holds: no handler ever sees it."""

    async def claim_item_twin(ctx: InboundContext) -> None:
        event = ctx.event
        if event is None or not isinstance(event.payload, dict):
            return
        if LEGACY_TWIN_FIELD not in event.payload:
            return
        item_id = valid_item_id(event.payload.pop(LEGACY_TWIN_FIELD))
        if item_id is None or event.event_type.value not in ITEM_SPECS:
            return
        if await note_replay_id(item_replay_key(event.from_instance, item_id)):
            log.debug(
                "inbound: %s from %s — its item came first; dropped",
                event.event_type.value,
                event.from_instance,
            )
            drop(ctx, DROP_DEDUPED)

    return claim_item_twin


def make_ban_check(*, federation_repo) -> InboundStep:
    """Step 9: drop space-scoped events from banned instances.

    The drop answers :data:`ACCEPTED_RESPONSE` like every other gate — a
    distinct ``403`` told a sender holding a valid signature that the space
    exists here and has banned it. The reason is logged at WARNING.

    Judges every space the event could be applied to: the routing
    ``space_id`` and — once decrypted — the payload copy, which content
    handlers accept as the fallback when the routing field is absent
    (``federation/space_scope.py``). Checking only the routing field would
    let a banned household drop it and name the space in the payload.
    """

    async def ban_check(ctx: InboundContext) -> None:
        spaces: list[str] = []
        routing = ctx.envelope.get("space_id")
        if routing:
            spaces.append(str(routing))
        payload = ctx.event.payload if ctx.event is not None else None
        if isinstance(payload, dict) and payload.get("space_id"):
            inner = str(payload["space_id"])
            if inner not in spaces:
                spaces.append(inner)
        if not spaces:
            return
        from_instance = ctx.envelope["from_instance"]
        for space_id in spaces:
            if await federation_repo.is_instance_banned_from_space(
                space_id,
                from_instance,
            ):
                log.warning(
                    "inbound: dropped %s from %s — banned from space %s",
                    ctx.envelope.get("event_type"),
                    from_instance,
                    space_id,
                )
                drop(ctx, DROP_BANNED)
                return

    return ban_check


def make_persist_replay(*, federation_repo) -> InboundStep:
    """Step 10: insert msg_id into replay table."""

    async def persist_replay(ctx: InboundContext) -> None:
        await federation_repo.insert_replay_id(ctx.envelope["msg_id"])
        ctx.replay_undo = None

    return persist_replay


#: Per-event-type author field. The receiver-side deprovisioned-author
#: filter reads this to find the originating user inside the decrypted
#: payload and drop the envelope when that user has been marked
#: ``deprovisioned_at`` in ``remote_users`` (i.e. an admin on the
#: sender's side hid them via the per-pair user-visibility toggle and
#: a ``USER_REMOVED`` already landed here).
#:
#: Sender-side gates suppress most direct-delivery envelopes before
#: they leave the source — this map is the receiver-side backstop for
#: envelopes that arrive via mesh relay (``MomentFederationOutbound``
#: relay, up to ``MOMENT_MAX_HOPS`` bounded by the signed reach) where
#: the relaying instance has no visibility into
#: the originator's per-pair hide policy.
_AUTHOR_FIELD_FOR_INBOUND: dict[str, str] = {
    # NB: ``user_updated`` is deliberately NOT in this map. It is the
    # *un-hide signal* — the sender re-publishing a profile clears
    # ``deprovisioned_at`` on our side via ``upsert_remote``. Filtering
    # it would lock the user in the deprovisioned state forever and
    # break the visibility-toggle round-trip.
    "user_status_updated": "user_id",
    "user_online": "user_id",
    "user_idle": "user_id",
    "user_offline": "user_id",
    "dm_message": "sender_user_id",
    "dm_message_deleted": "sender_user_id",
    "dm_message_reaction": "reactor_user_id",
    "dm_media_blob": "sender_user_id",
    "dm_user_typing": "user_id",
    "highlight_created": "author_user_id",
    "highlight_frame_appended": "author_user_id",
    "highlight_deleted": "author_user_id",
    "highlight_frame_deleted": "author_user_id",
    "highlight_frame_viewed": "viewer_user_id",
    "highlight_frame_reacted": "reactor_user_id",
    "highlight_frame_reaction_removed": "reactor_user_id",
    "moment_created": "author_user_id",
    "moment_deleted": "author_user_id",
    "moment_reacted": "reactor_user_id",
    "moment_reaction_removed": "reactor_user_id",
}


def make_check_deprovisioned_author(*, user_repo) -> InboundStep:
    """Step 11: drop user-scoped events whose author is locally deprovisioned.

    Receiver-side enforcement of the per-pair user-visibility toggle.
    When an admin on the sender's side hides a local user from us,
    ``USER_REMOVED`` fires → we mark them as ``deprovisioned_at`` in
    ``remote_users``. Subsequent user-scoped envelopes from that user
    — whether sent directly OR relayed through a third household whose
    relay logic can't see the sender's hide policy — get dropped here
    before the dispatch handler sees them.

    Skips events that are space-scoped, routing-only, or whose author
    field isn't in :data:`_AUTHOR_FIELD_FOR_INBOUND`. Skips when the
    user has no row in ``remote_users`` (a stranger / new contact —
    handled by the upsert path on ``USER_UPDATED``) or has a row
    without ``deprovisioned_at`` set (still active).
    """

    async def check_deprovisioned_author(ctx: InboundContext) -> None:
        event = ctx.event
        if event is None:
            return
        author_field = _AUTHOR_FIELD_FOR_INBOUND.get(event.event_type.value)
        if author_field is None:
            return
        payload = event.payload if isinstance(event.payload, dict) else None
        if payload is None:
            return
        author_user_id = str(payload.get(author_field) or "")
        if not author_user_id:
            return
        try:
            user = await user_repo.get_remote(author_user_id)
        except Exception as exc:  # pragma: no cover — defensive
            # Fail-soft: a transient infra error in the visibility
            # lookup must not block legitimate inbound traffic. Log
            # and pass through.
            log.debug(
                "inbound: deprovisioned-author lookup failed for %s: %s",
                author_user_id,
                exc,
                exc_info=True,
            )
            return
        deprovisioned_at = getattr(user, "deprovisioned_at", None) if user else None
        if deprovisioned_at is not None:
            log.debug(
                "inbound: dropped %s from deprovisioned remote user %s",
                event.event_type.value,
                author_user_id,
            )
            drop(ctx, DROP_DEPROVISIONED_AUTHOR)

    return check_deprovisioned_author


#: The seats that may WRITE space content. A household holding at least
#: one live seat with one of these roles in a space is a writer there;
#: everything else it holds (``subscriber`` seats, tombstoned seats) does
#: not add up to write authority. ``owner`` is absent on purpose — the
#: ``space_remote_members.role`` CHECK has never admitted it (ownership is
#: local-only), so a row carrying it is a row that cannot exist. Derived
#: from :data:`WRITER_ROLES` so a ``moderator`` seat (v_41) writes too.
_WRITER_ROLES: frozenset[str] = frozenset(
    r.value for r in WRITER_ROLES if r is not SpaceRole.OWNER
)


def make_check_space_archived(
    *,
    space_repo: AbstractSpaceRepo,
    on_refused: Callable[[FederationEvent, Any], Awaitable[None]] | None = None,
) -> InboundStep:
    """Step 12a: refuse a space-content write into a locally archived space.

    An archived space is read-only on this household — the REST layer
    refuses new content (``SpaceService._require_writable_space``,
    ``SpaceTaskService.require_writer``, ``StickyService.require_writer``)
    — and a federated write is the same write arriving by another door.
    Without this step a peer's post, comment, task, sticky, page, calendar
    event, vote, listing, zone or media blob still landed in the snapshot.

    One step, not one check per handler: it fires on the whole
    :data:`~socialhome.domain.federation.SPACE_WRITE_EVENT_TYPES`
    vocabulary, ``*_UPDATED`` included, **except removals**
    (:data:`~socialhome.domain.federation.ARCHIVED_ALLOWED_REMOVAL_TYPES`):
    an author may still delete their own post in an archived space here,
    so a peer's delete must land too or the row outlives its deletion on
    every other copy. The handler's authorship check still decides whether
    that sender may remove that row. And because it is a
    post-decrypt gate it runs on every inbound door those gates guard: the
    §24.11 pipeline, the inner event of a ``SPACE_ROUTED`` unwrap, a held
    write replayed when its seat lands, and the §25.6 resume replay (which
    re-sends live events). The decision itself is
    :func:`~socialhome.federation.space_scope.archive_refusal`, shared with
    the §25.6 sync receiver.

    Everything that is NOT a content write still applies to an archived
    space — the roster, bans, config (including the ``SPACE_CONFIG_CHANGED``
    that unarchives it), dissolve / removal, content-key epochs, sync
    machinery and reports — because none of it is in the write vocabulary.

    ``on_refused`` (when wired) hears every refused write with the space —
    the page sequencer answers a member's page proposal ``refused/archived``
    so the member stops waiting for it (v_48).

    Runs BEFORE :func:`make_check_space_writer` so a write into an archived
    space is refused rather than held for a seat. A space we don't hold is
    passed on (the handlers decide); a lookup that RAISES passes at WARNING,
    like the writer step's seat lookup — refusing would acknowledge the
    envelope and lose a legitimate write to a transient DB error.
    """

    async def check_space_archived(ctx: InboundContext) -> None:
        event = ctx.event
        if event is None or event.event_type not in SPACE_WRITE_EVENT_TYPES:
            return
        if event.event_type in ARCHIVED_ALLOWED_REMOVAL_TYPES:
            return  # removals always propagate; the handler judges the row
        payload = event.payload if isinstance(event.payload, dict) else {}
        space_id = str(event.space_id or payload.get("space_id") or "")
        if not space_id:
            return  # the writer step refuses an unattributable write
        try:
            space = await space_repo.get(space_id)
        except Exception as exc:
            log.warning(
                "inbound: archived-space lookup failed for %s: %s",
                space_id,
                exc,
                exc_info=True,
            )
            return
        reason = archive_refusal(space, event.from_instance)
        if reason is None:
            return
        log.info(
            "inbound: refused %s in space %s from %s — the space is %s here "
            "(read-only)",
            event.event_type.value,
            space_id,
            event.from_instance,
            reason,
        )
        drop(ctx, DROP_ARCHIVED_SPACE)
        if on_refused is not None:
            try:
                await on_refused(event, space)
            except Exception as exc:  # pragma: no cover — defensive
                log.warning(
                    "inbound: archived-write listener failed: %s", exc, exc_info=True
                )

    return check_space_archived


def make_check_space_writer(
    *,
    space_repo,
    remote_member_repo,
    pending=None,
) -> InboundStep:
    """Step 12: refuse a space-content write from a reader household.

    A ``subscriber`` seat in ``space_remote_members`` (migration 0054) is
    the on-disk fact that a household redeemed a **Follower** invite link.
    Such a household is a full participant on the transport — it sits in
    ``space_instances``, so ``broadcast_to_space_members`` delivers the
    content stream and the epoch content key reaches it — and it must not
    be able to write back. It holds everything needed to produce a
    perfectly well-formed, correctly-signed
    :data:`~socialhome.domain.federation.FederationEventType
    .SPACE_POST_CREATED`; its own household's local gate
    (``_assert_writable_member``) is its own copy of the rule, and a
    patched household simply does not run it.

    The shape of the check:

    * **Household-level, on the signed ``from_instance``.** Never on a
      payload author field: the sender writes those, so an author-keyed
      gate is bypassed by naming somebody else (or nobody).
    * **On every receiving household, not only the host.** Space content
      fans out peer-to-peer from the ORIGINATING household
      (:meth:`FederationService.broadcast_to_space_members`), so a member
      household receives a follower's writes directly — and the follower
      learns every member household's instance id from the roster snapshot
      in its own redeem ACK. A host-only gate is a gate with a documented
      way around it.
    * **Over the whole write vocabulary**
      (:data:`~socialhome.domain.federation.SPACE_WRITE_EVENT_TYPES`),
      ``*_UPDATED`` / ``*_DELETED`` included: editing and deleting other
      people's rows is a write, and the ~30 non-post content types are
      persisted by handlers with no membership check of their own.
    * **Also on the mesh.** The same two post-decrypt gates run on the
      inner event of a ``SPACE_ROUTED`` envelope after the unwrap
      (:func:`run_post_decrypt_gates`), which does not pass through this
      pipeline.

    The decision, given the seats that household holds in that space
    (:meth:`AbstractSpaceRemoteMemberRepo.list_for_instance`, **tombstones
    included**):

    * **the space's host → pass.** The host is the roster authority, and
      a member stub written before roster mirroring may hold no row for
      it at all; its content is still bound per author downstream.
    * **≥1 row and at least one LIVE ``member`` / ``admin`` seat → pass.**
      A mixed household may write, because a real member of it may.
    * **no row at all → hold** (with a ``pending`` buffer; refuse without,
      or when it is full) — see below.
    * **otherwise → refuse.** Only-``subscriber`` seats, or only tombstoned
      ones.

    "No row at all" used to pass unchecked, as a roster-convergence
    leniency: a household seated on the host before the roster gossip
    reached us has no row here yet. It no longer passes — every content
    handler now binds the users a payload names to a live seat of the
    SENDING household (:mod:`socialhome.federation.space_authorship`), and
    what the leniency still let through was the write surface with no
    author to bind (``SPACE_MEDIA_BLOB`` bytes). The convergence case is
    kept alive instead: with a ``pending`` buffer wired
    (:class:`~socialhome.federation.pending_seat_buffer.PendingSeatBuffer`),
    such a write is HELD — answered ``status: ok, held`` — and replayed
    through these same gates when a seat for that household lands
    (``FederationService._on_remote_seat_live``); the host's roster
    snapshot (v_32) makes sure that seat does land. A full buffer, or media
    bytes, is a refusal. Tombstones are still read, so a household we
    KICKED is refused, never held.

    The exceptions (:data:`_SUBSCRIBER_OPT_INS`) are
    ``SPACE_COMMENT_CREATED`` — and the author's own
    ``SPACE_COMMENT_UPDATED`` and ``SPACE_COMMENT_DELETED`` (owner
    2026-11-28, replacing F6) — when the space has
    ``allow_subscriber_comment`` on, and (v_93) ``SPACE_POST_REACTION``
    when it has ``allow_subscriber_react`` on — each only when the payload's acting
    user names a LIVE ``subscriber`` seat of that same household: the user
    is bound to a real row, so a flag cannot be used to smuggle the spoof
    back in. They are the same admin opt-ins that decide what a LOCAL
    subscriber may do, and neither covers the other's event.

    An **unresolvable ``space_id``** (neither the routing field nor the
    payload names one) is refused. Every writer we ship sets the routing
    ``space_id`` — ``broadcast_to_space_members`` passes it per peer, the
    §25.6 resume replay passes it on every ``send_event`` — and the
    payload carries its own copy for the mesh path, where the routing
    field is deliberately absent so a relay cannot learn which space. An
    envelope with neither is a sender that removed it, and passing it
    would hand a follower every handler that keys on a bare row id (a
    comment, an RSVP, a calendar delete) with no space to check against.

    Fail-soft applies to **one** thing: a seat lookup that RAISES (a
    transient DB error) passes, at WARNING, the way
    :func:`make_check_deprovisioned_author` does — the seat is durable, so
    the next envelope is gated again. A lookup that *returns* nothing is
    never treated as an error, and a features lookup that raises leaves
    the refusal standing (the opt-in is an exception to a "no", so an
    unreadable flag is a "no").
    """

    async def check_space_writer(ctx: InboundContext) -> None:
        event = ctx.event
        if event is None or event.event_type not in SPACE_WRITE_EVENT_TYPES:
            return
        payload = event.payload if isinstance(event.payload, dict) else {}
        space_id = str(event.space_id or payload.get("space_id") or "")
        if not space_id:
            log.warning(
                "inbound: refused %s from %s — no space_id on the envelope or "
                "in the payload, so the write cannot be attributed to a space",
                event.event_type.value,
                event.from_instance,
            )
            drop(ctx, DROP_SUBSCRIBER_WRITE)
            return
        try:
            seats = await remote_member_repo.list_for_instance(
                space_id,
                event.from_instance,
                include_tombstoned=True,
            )
        except Exception as exc:
            log.warning(
                "inbound: space-writer seat lookup failed for %s in %s: %s",
                event.from_instance,
                space_id,
                exc,
                exc_info=True,
            )
            return
        live = [s for s in seats if not s.tombstoned]
        if any(s.role in _WRITER_ROLES for s in live):
            return
        if await _sender_hosts_space(
            space_repo, space_id, event.from_instance, seat_repo=remote_member_repo
        ):
            return
        # No row at all for this household: it may simply have joined
        # before the roster gossip seating it reached us. Hold the write
        # (bounded, expiring) and replay it through these same gates
        # when the seat lands — ``FederationService._on_remote_seat_live``.
        if (
            not seats
            and pending is not None
            and pending.hold(event, space_id=space_id, instance_id=event.from_instance)
        ):
            log.info(
                "inbound: holding %s in space %s from %s — no seat for that "
                "household has reached us yet",
                event.event_type.value,
                space_id,
                event.from_instance,
            )
            drop(ctx, DROP_HELD_AWAITING_SEAT)
            return
        opt_in = _SUBSCRIBER_OPT_INS.get(event.event_type)
        if opt_in is not None and await _subscriber_opt_in_allowed(
            space_repo=space_repo,
            space_id=space_id,
            live_seats=live,
            author_user_id=str(payload.get(opt_in[0]) or ""),
            flag=opt_in[1],
        ):
            return
        log.warning(
            "inbound: refused %s in space %s from %s — that household holds "
            "no writer seat here (%d live, %d tombstoned)",
            event.event_type.value,
            space_id,
            event.from_instance,
            len(live),
            len(seats) - len(live),
        )
        drop(ctx, DROP_SUBSCRIBER_WRITE)

    return check_space_writer


async def _sender_hosts_space(
    space_repo, space_id: str, sender: str, *, seat_repo=None
) -> bool:
    """``True`` when ``sender`` hosts ``space_id`` here — its owner, or the
    delegated admin household that invited us while delegation is on
    (:mod:`socialhome.federation.host_equivalence`).

    An unreadable space row is a "no": this is an exception to a refusal.
    """
    try:
        space = await space_repo.get(space_id)
        return await acts_as_host(space_repo, seat_repo, space, sender)
    except Exception as exc:
        log.warning(
            "inbound: space-writer host lookup failed for %s: %s",
            space_id,
            exc,
            exc_info=True,
        )
        return False


#: The opt-ins out of the Follower refusal: event type → (the payload field
#: naming the acting user, the ``SpaceFeatures`` flag that admits a
#: follower, or ``None`` for no flag). The same admin toggles that decide
#: what a LOCAL follower may do.
_SUBSCRIBER_OPT_INS: dict[FederationEventType, tuple[str, str | None]] = {
    FederationEventType.SPACE_COMMENT_CREATED: ("author", "allow_subscriber_comment"),
    #: A follower's edit of its own comment follows the same switch (the
    #: handler checks the comment is the sending household's own).
    FederationEventType.SPACE_COMMENT_UPDATED: ("author", "allow_subscriber_comment"),
    #: Owner 2026-11-28 (replacing F6): a follower's delete of its own
    #: comment follows the comment switch too — with comments off for
    #: followers they can't remove one either. The handler deletes only a
    #: comment that author wrote.
    FederationEventType.SPACE_COMMENT_DELETED: ("author", "allow_subscriber_comment"),
    #: v_93 — a follower's reaction on a space post.
    FederationEventType.SPACE_POST_REACTION: ("user_id", "allow_subscriber_react"),
}


async def _subscriber_opt_in_allowed(
    *,
    space_repo,
    space_id: str,
    live_seats: list,
    author_user_id: str,
    flag: str | None,
) -> bool:
    """An opt-in out of the Follower refusal — see the step's docstring.

    Both halves are required: the space's ``flag`` (``allow_subscriber_
    comment`` / ``allow_subscriber_react``), and an acting user bound to a
    LIVE ``subscriber`` seat of the sending household. Without the binding
    the flag would re-open the author-spoof hole the gate exists to close.
    ``flag`` ``None`` (the author's own comment delete) needs the seat only.
    """
    if not author_user_id:
        return False
    if not any(
        s.user_id == author_user_id and s.role == SpaceRole.SUBSCRIBER.value
        for s in live_seats
    ):
        return False
    if flag is None:
        return True
    try:
        space = await space_repo.get(space_id)
    except Exception as exc:
        # The opt-in is an exception to a refusal, so an unreadable flag
        # leaves the refusal in place (the inverse of the seat lookup,
        # where failing soft keeps legitimate content flowing).
        log.warning(
            "inbound: space-writer features lookup failed for %s: %s",
            space_id,
            exc,
            exc_info=True,
        )
        return False
    return bool(space is not None and getattr(space.features, flag, False) is True)


async def run_post_decrypt_gates(
    ctx: InboundContext,
    *,
    steps: list[InboundStep],
) -> bool:
    """Run the post-decrypt gates on an event that skipped the pipeline.

    A ``SPACE_ROUTED`` envelope is validated as a *routing* envelope, then
    unwrapped by :class:`~socialhome.federation.routed_envelope
    .SpaceRoutedHandler`, which synthesises the inner
    :class:`FederationEvent` and dispatches it directly. That inner event
    never passes through :class:`InboundPipeline`, so without this seam it
    is dispatched with no ban check and no space-writer check — a mesh
    bypass for exactly the households those two steps exist to stop (a
    §D2 direct-paired Follower is mesh-capable).

    Composing the real steps rather than re-implementing them is the
    point: the mesh path and the pipeline enforce the same rule by
    construction, so a future step added to the set is enforced on both.

    Returns ``True`` when the event may be dispatched, ``False`` when a
    gate refused it (``early_response`` set, or a step raised
    ``ValueError``).
    """
    for step in steps:
        try:
            await step(ctx)
        except ValueError as exc:
            log.warning("routed inner event refused: %s", exc)
            return False
        if ctx.early_response is not None:
            return False
    return True


# ─── Pipeline runner ─────────────────────────────────────────────────────


class InboundPipeline:
    """Compose :class:`InboundStep` callables into a linear pipeline.

    The runner calls each step in order. If any step raises
    ``ValueError`` the pipeline aborts immediately (the caller converts
    the error into an HTTP 400/403). If a step sets
    ``ctx.early_response`` the remaining steps are skipped.

    An **internal error** (anything but ``ValueError``) between the replay
    step and the step that persists the id takes the id back out of the
    replay cache: the sender is answered 5xx and retries the same
    ``msg_id``, and that retry must be taken — not refused as a replay of
    an envelope that was never applied (it used to be dropped by the
    sender as permanently rejected). A refusal (``ValueError``) keeps the
    id: it is final for that envelope.
    """

    __slots__ = ("_steps",)

    def __init__(self, steps: list[InboundStep]) -> None:
        self._steps = list(steps)

    async def run(self, ctx: InboundContext) -> dict:
        """Execute every step. Returns ``{"status": "ok"}`` or the
        early-response dict set by a step."""
        try:
            for step in self._steps:
                await step(ctx)
                if ctx.early_response is not None:
                    return ctx.early_response
        except ValueError:
            raise
        except BaseException:
            if ctx.replay_undo is not None:
                ctx.replay_undo()
                ctx.replay_undo = None
            raise
        return {"status": "ok"}
