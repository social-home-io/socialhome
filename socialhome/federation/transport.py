"""Federation delivery transport (§24.12, §4.2.3) — aiolibdatachannel edition.

The :class:`FederationTransport` facade is the single delivery seam for
outbound federation events. It keeps one :class:`_RtcPeer` per paired
peer and switches between two transports at send time:

* **WebRTC DataChannel** — primary transport. Once the DTLS + SRTP
  negotiation completes the channel stays open for the lifetime of the
  peering; routine envelopes go over it with zero HTTP overhead.
* **HTTPS inbox** — fallback transport and bootstrap path. Used (a)
  before the DataChannel is established (the signed SDP offer/answer
  and ICE candidates ride on top of it), (b) whenever the channel is
  closed / failing, and (c) to reach peers behind a strictly-blocked
  UDP path.

The channel payload is identical to the HTTPS inbox payload: the caller
still builds the AES-256-GCM-encrypted + Ed25519-signed
:class:`FederationEnvelope` the same way. Only delivery differs.

Security invariants:

* **S-14 (answer-origin)** — an inbound
  ``FEDERATION_RTC_ANSWER`` must come from the peer we sent the offer
  to. :class:`_RtcPeer` tracks the expected responder and rejects
  mismatched answers with a warning log.
* **Sender signature** — RTC frames are plain UTF-8 JSON of the same
  envelope dict the HTTPS inbox transport would have POSTed. The Ed25519
  signature inside the envelope proves origin; DTLS protects the
  DataChannel against an on-path MITM but the envelope signature is
  what the receiving :class:`FederationService` actually checks.
"""

from __future__ import annotations

import asyncio
import functools
import logging
import random
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any

import aiolibdatachannel as rtc
import nbjson
from wirehawk import WirehawkError

from ..domain.events import PeerTransportChanged
from ..domain.federation import (
    DELIVERY_ERROR_RELAY_THROTTLED,
    DELIVERY_ERROR_RELAY_TOO_LARGE,
    DeliveryResult,
    FederationEventType,
    InstanceSource,
    RemoteInstance,
)
from ..exception_text import describe_exception
from ..http_client import total_timeout
from ..peer_http import post_to_peer
from ..services.gfs_http import read_body_capped
from ..webrtc_ice import rtc_configuration
from . import app_framing, inbound_turn, media_framing

# Runtime import of two ints only — the relay transport class itself stays
# behind TYPE_CHECKING, and this module is not imported by that one, so
# there is no cycle to route around.
from .gfs_relay_transport import (
    RELAY_STATUS_THROTTLED,
    RELAY_STATUS_TOO_LARGE,
    multi_caps_key,
)
from .inbound_validator import LoggedRefusal
from .inbox_reply import inbox_holds_envelope
from .media_envelope import (
    MEDIA_HTTPS_CONTENT_TYPE,
    encode_media_body,
)
from .media_https_backoff import MediaPostResult
from .web_address import (
    WEB_ADDRESS_TIMEOUT_S,
    WEB_RECEIPT_FIELD,
    WebAddressSession,
    check_web_address,
)

if TYPE_CHECKING:
    from ..infrastructure.event_bus import EventBus
    from .gfs_relay_transport import GfsRelayTransport, MailboxTarget

log = logging.getLogger(__name__)


# ─── Config ─────────────────────────────────────────────────────────────────

#: DataChannel label for federation-wide event traffic. Distinct from
#: ``sync-v1`` (§4.2.3) so sync + routine federation can coexist.
CHANNEL_LABEL: str = "fed-v1"

#: Maximum time we will wait for the DataChannel to finish negotiating
#: before giving up and falling back to HTTPS inbox.
RTC_READY_TIMEOUT_S: float = 10.0

#: Keep-alive interval once the channel is open. Matches the TS
#: client's 30 s cadence (spec §24.12.5).
PING_INTERVAL_S: float = 30.0

#: High-water mark for a DataChannel's send buffer. When
#: ``dc.buffered_amount`` exceeds this, we drop the frame and let the
#: caller fall back to HTTPS inbox instead of unbounded SCTP queuing.
#: 1 MiB is well above a single envelope (~10 KB) but far under the
#: default libdatachannel message size ceiling.
#:
#: This gate IS the backpressure: every ``DataChannel.send`` in
#: :class:`_RtcPeer` writes at once (``wait_for_drain=False``) and never
#: awaits the library's drain event. That event is cleared whenever bytes are
#: still buffered after a send and set again only when the buffer crosses the
#: low threshold (half the HWM) from above — which a buffer of small frames
#: never does — so a waiting send hangs forever, and with it whatever awaited
#: it (an HTTP request broadcasting a space event right after a restart did).
SEND_HWM_BYTES: int = 1 << 20

#: How often :meth:`_RtcPeer.wait_media_room` looks at the media channel's
#: send buffer (polled, never the drain event — see :data:`SEND_HWM_BYTES`).
MEDIA_ROOM_POLL_S: float = 0.05

#: How long :meth:`FederationTransport.close_peer` lets a DataChannel's
#: send buffer drain before it closes the PeerConnection. The frame left in
#: it when a pairing ends is our own ``UNPAIR``; closing at once could drop
#: it. Bounded, because an ex-peer that went away never drains it.
RTC_CLOSE_FLUSH_TIMEOUT_S: float = 2.0

#: What an HTTPS-inbox POST raises when the PEER is the problem — refused,
#: reset, DNS, TLS, timed out. Logged as one line with no traceback: an
#: offline household is ordinary operation, retried by the outbox.
#: (``WirehawkError`` covers the connect / TLS / protocol / timeout family;
#: ``OSError`` and ``TimeoutError`` the bare socket-level shapes.)
_PEER_UNREACHABLE_ERRORS: tuple[type[BaseException], ...] = (
    WirehawkError,
    OSError,
    TimeoutError,
)


# ─── HTTPS inbox transport ─────────────────────────────────────────────────────


class HttpsInboxTransport:
    """HTTPS POST transport — always available, used as fallback.

    Thin wrapper around an HTTP client (wirehawk ``AsyncClient``). Keeping it a class
    (rather than a bare function) lets tests swap it out without
    patching module-level state.
    """

    __slots__ = ("_client", "_client_factory", "_timeout_s")

    def __init__(
        self,
        client_factory: Callable[[], Awaitable[Any]],
        *,
        timeout_s: float = 10.0,
    ) -> None:
        self._client_factory = client_factory
        self._client: Any | None = None
        self._timeout_s = timeout_s

    async def _client_once(self) -> Any:
        if self._client is None:
            self._client = await self._client_factory()
        return self._client

    async def send(
        self,
        *,
        instance: RemoteInstance,
        envelope_dict: dict,
    ) -> tuple[bool, int | None]:
        """POST the envelope to the remote inbox URL.

        Returns ``(ok, status_code)``. ``ok`` is true iff the peer
        returned 2xx — or answered that it already holds this envelope
        (:func:`~socialhome.federation.inbox_reply.inbox_holds_envelope`:
        a copy that went out on the DataChannel just before it closed and
        this failover's copy of the same ``msg_id``). Any network-level
        error returns ``(False, None)`` so the caller can record a failure
        and enqueue for retry.
        """
        ok, status, _retry_after, _receipt = await self._post(
            instance, held_is_ok=True, json=envelope_dict
        )
        return ok, status

    async def send_media(
        self,
        *,
        instance: RemoteInstance,
        body: bytes,
        want_receipt: bool = False,
    ) -> MediaPostResult:
        """POST one binary media body (proto v_81) to the peer's inbox URL —
        the same URL as :meth:`send`, whatever sits in front of it (Home
        Assistant's inbox relay forwards the bytes as they are). Raw bytes,
        no JSON, no base64; the receiver recognises the body by its magic.
        Never raises; the status (``None`` without an answer) and a 429's
        ``Retry-After`` feed the sender's per-peer backoff. *want_receipt*:
        read the 2xx answer's ``web_receipt`` (an announced web address,
        I3)."""
        ok, status, retry_after, receipt = await self._post(
            instance,
            want_receipt=want_receipt,
            content=body,
            headers={"Content-Type": MEDIA_HTTPS_CONTENT_TYPE},
        )
        return MediaPostResult(
            ok=ok,
            status_code=status,
            retry_after_s=_retry_after_s(retry_after) if status == 429 else None,
            receipt=receipt,
        )

    async def send_probe(
        self, *, instance: RemoteInstance, envelope_dict: dict
    ) -> MediaPostResult:
        """POST one JSON envelope and read the 2xx answer's ``web_receipt``
        (round 6: the probe that proves an announced web address before any
        media goes there). Never raises; ``ok`` only on a 2xx — never on the
        "already held" answer, which carries no receipt."""
        ok, status, _retry_after, receipt = await self._post(
            instance, want_receipt=True, json=envelope_dict
        )
        return MediaPostResult(ok=ok, status_code=status, receipt=receipt)

    async def _post(
        self,
        instance: RemoteInstance,
        *,
        held_is_ok: bool = False,
        want_receipt: bool = False,
        **kwargs: Any,
    ) -> tuple[bool, int | None, str | None, object]:
        """``(ok, status, Retry-After header, receipt)``; ``(False, None,
        None, None)`` on any error. *held_is_ok*: the peer's "I already
        hold this envelope" answer counts as ``ok`` (JSON envelopes only — a
        media body whose chunk was refused has burnt its ``msg_id`` without
        being held). *want_receipt*: the 2xx answer's ``web_receipt``
        (at most :data:`_RECEIPT_ANSWER_MAX_BYTES` read), else ``None``."""
        try:
            client = await self._client_once()
            async with post_to_peer(
                client,
                instance.remote_inbox_url,
                timeout=total_timeout(self._timeout_s),
                **kwargs,
            ) as resp:
                status = resp.status_code
                retry_after = resp.headers.get("Retry-After") if status == 429 else None
                ok = 200 <= status < 300 or (
                    held_is_ok and await inbox_holds_envelope(resp)
                )
                receipt = None
                if want_receipt and 200 <= status < 300:
                    receipt = _answer_receipt(
                        await read_body_capped(
                            resp,
                            url=instance.id,
                            limit=_RECEIPT_ANSWER_MAX_BYTES,
                        )
                    )
                return ok, status, retry_after, receipt
        except _PEER_UNREACHABLE_ERRORS as exc:
            # The peer is down, unreachable or slow — ordinary operation
            # for a household that is offline: the caller marks it
            # unreachable and the outbox retries on its backoff ladder.
            # One line naming the peer and the cause says everything; the
            # traceback (two chained ~25-frame client stacks) said nothing
            # more, once per attempt, for as long as the peer stayed away.
            # ``describe_exception``, not ``exc``: the common failures here
            # (connection resets, bare timeouts) may render as an empty
            # string.
            log.warning(
                "HTTPS-inbox send to %s failed: %s",
                instance.id,
                describe_exception(exc),
            )
            return False, None, None, None
        except Exception as exc:
            # Anything else is a fault on OUR side (a bad envelope, a
            # client-factory bug) — keep the traceback for it.
            log.warning(
                "HTTPS-inbox send to %s failed: %s",
                instance.id,
                describe_exception(exc),
                exc_info=True,
            )
            return False, None, None, None


#: The most of an inbox's 2xx answer read for its receipt (I3).
_RECEIPT_ANSWER_MAX_BYTES: int = 4096


def _answer_receipt(body: bytes | None) -> object:
    """The ``web_receipt`` of an inbox's JSON answer (read to its end, at
    most :data:`_RECEIPT_ANSWER_MAX_BYTES`: ``None`` past it), or ``None``."""
    if body is None:
        return None
    try:
        answer = nbjson.loads(body)
    except nbjson.JSONDecodeError:
        return None
    return answer.get(WEB_RECEIPT_FIELD) if isinstance(answer, dict) else None


def _retry_after_s(value: str | None) -> float | None:
    """A ``Retry-After`` in delta-seconds (what our inbox sends), or
    ``None`` when it is missing or not a non-negative number."""
    try:
        seconds = float(value) if value else None
    except ValueError:
        return None
    return seconds if seconds is not None and seconds >= 0 else None


# ─── RTC peer ──────────────────────────────────────────────────────────────

# The frame format on the DataChannel is the same envelope dict the
# HTTPS inbox transport would have POSTed — serialised as UTF-8 JSON with
# nbjson for consistency with the HTTPS-inbox path.
_InboundCallback = Callable[[dict], Awaitable[None]]

# Inbound binary media frames carry the signed envelope header bytes
# (verbatim, for §24.11 re-validation) and the encrypted chunk payload
# bytes, alongside the already-known sender ``instance_id``. The handler
# returns a status dict (like the other inbound entry points); the drain
# loop discards it, so the return type is intentionally ``Any``.
_MediaInboundCallback = Callable[[str, bytes, bytes], Awaitable[Any]]

# Inbound binary app frames on ``fed-app-v1`` follow the same signature
# as the media callback — ``(instance_id, header_bytes, payload_bytes)``.
# The payload is an AES-256-GCM-sealed app message; the header is the
# signed federation envelope verbatim so the §24.11 pipeline can
# re-validate the exact signed bytes.
_AppInboundCallback = Callable[[str, bytes, bytes], Awaitable[Any]]


#: Kept under its old name for callers and tests; the builder lives in
#: :func:`socialhome.webrtc_ice.rtc_configuration`.
_build_rtc_config = rtc_configuration


def _ice_fingerprint(ice_servers: list[dict]) -> frozenset[tuple]:
    """Content fingerprint of an ICE-server list, ignoring ordering.

    Compares only the fields that affect connectivity — ``urls``,
    ``username``, ``credential``. Two lists with the same fingerprint
    produce the same :func:`_build_rtc_config`, so a re-push of an
    equal list must not churn peers (HA re-delivers a byte-identical
    list on every daily credential refresh).
    """
    entries: set[tuple] = set()
    for srv in ice_servers or []:
        url_field = srv.get("urls")
        raw_urls = url_field if isinstance(url_field, list) else [url_field]
        urls = tuple(sorted(str(u) for u in raw_urls if u))
        entries.add(
            (
                urls,
                srv.get("username") or None,
                srv.get("credential") or None,
            ),
        )
    return frozenset(entries)


#: Graduated backoff between RTC handshake rebuild attempts for a peer
#: whose previous PeerConnection entered FAILED. The n-th consecutive
#: failure suppresses the rebuild for
#: ``min(BASE * FACTOR ** (n - 1), MAX)`` seconds, scaled by a jitter
#: factor drawn from ``[1 - JITTER, 1 + JITTER]`` so a household with
#: many simultaneously-failed peers doesn't retry them in lockstep:
#: 60 s → 4 m → 16 m → 64 m → 4.3 h → 6 h (capped).
#:
#: **The 60 s base is a hard anti-hammer floor — do not flatten it.**
#: The outbox polls every 5 s, so without suppression EVERY queued
#: envelope to an unreachable peer rebuilds the handshake and re-fails
#: (one stuck 54-envelope backlog produced ~4,400 STUN bindings). The
#: floor bounds a failing peer to at most one handshake per minute even
#: at full outbox cadence — a 12x reduction on the 5 s poll — and a peer
#: that is genuinely unreachable reaches the 6 h ceiling after ~1.5 h of
#: compounding, settling at ≤ 4 attempts/day. That is a few more attempts
#: per day than the flat 24 h rule this replaced, at a cost of one
#: bounded handshake each; what it buys is that a TRANSIENT failure
#: recovers in a minute instead of costing a full day of HTTPS-only
#: federation — the outage this exists to fix.
#:
#: The count is reset by a successful channel open
#: (:meth:`FederationTransport._on_peer_open`) and by any push of an
#: ICE-server list via :meth:`FederationTransport.set_ice_servers` —
#: changed or not — which also clears all current suppressions: the
#: operator's "I changed something, try again" signal.
RTC_RETRY_BACKOFF_BASE_S: float = 60.0
RTC_RETRY_BACKOFF_FACTOR: float = 4.0
RTC_RETRY_BACKOFF_MAX_S: float = 6 * 60 * 60.0
RTC_RETRY_JITTER: float = 0.2


#: How long an ICE candidate may sit in the buffer before being dropped.
#: A trickled candidate can outrun the matching OFFER/ANSWER on independent
#: HTTPS inbox round-trips (separate sockets, separate retry timers), and a
#: stale outbox at the sender can stretch that gap to tens of seconds. The
#: timeout has to cover that — dropping the candidate is unrecoverable,
#: while parking it costs a few KiB of memory until the handshake either
#: completes or the peer is torn down. Tuned for the HA-add-on relay path
#: where SDP can cross continents and queue behind retries.
ICE_BUFFER_TIMEOUT_S: float = 30.0


#: How many times one :class:`_RtcPeer` may restart its handshake after
#: discovering that the remote description landed on a PeerConnection
#: whose trickled candidates had already been dropped. The restart is
#: the recovery for a peer whose ANSWER outran the candidate buffer; the
#: bound is what stops a *persistently* late peer (a permanently
#: congested outbox) from looping offer→drop→offer forever. Once it is
#: exhausted we leave the PeerConnection alone so it reaches FAILED and
#: ``_evict_peer``'s suppression backoff takes over.
MAX_HANDSHAKE_RESTARTS: int = 2


#: How long the FIRST outbound handshake waits for the ICE-server list
#: to be primed before giving up and building the PeerConnection with
#: whatever is on hand. Under haos the list arrives asynchronously from
#: HA Core (Cloudflare TURN credentials via ``HaIceServerSync``) some
#: time after boot, while the outbox drain wants to send immediately;
#: waiting briefly here means those peers are built WITH TURN instead of
#: STUN-only and then retired and rebuilt a generation later — one
#: offer/answer round-trip saved per backlogged peer, and one fewer
#: window in which a retire can race an in-flight OFFER. The bound must
#: be finite: a platform that never primes (standalone never pushes a
#: list at all) or an HA Core that never answers must not stall
#: federation indefinitely.
ICE_PRIME_TIMEOUT_S: float = 15.0


#: How many early candidates of one peer may wait for their OFFER / ANSWER
#: at once (:meth:`FederationTransport.on_rtc_ice`). They wait off the
#: request that carried them, so nothing else slows a peer that keeps
#: sending them. A handshake trickles a handful (host, server-reflexive
#: and relay candidates per interface); past this the candidate is dropped.
MAX_PARKED_ICE_CANDIDATES: int = 64


class _RtcPeer:
    """One DataChannel session for one paired peer."""

    __slots__ = (
        "_app_buf",
        "_app_channel",
        "_app_inbound",
        "_app_open",
        "_bus",
        "_channel",
        "_closed",
        "_dropped_candidates",
        "_expected_answer_from",
        "_failed",
        "_ice_provider",
        "_ignoring_offer",
        "_inbound",
        "_is_offerer",
        "_loop",
        "_making_offer",
        "_media_buf",
        "_media_channel",
        "_media_inbound",
        "_media_open",
        "_on_failed",
        "_on_open",
        "_open",
        "_pc",
        "_polite",
        "_published_open",
        "_remote_description_applied",
        "_restarts",
        "_send_hwm",
        "_signaling",
        "_starved_awaiting_offer",
        "_teardown_task",
        "ice_generation",
        "instance_id",
        "parked_candidates",
    )

    def __init__(
        self,
        *,
        instance_id: str,
        ice_provider: Callable[[], list[dict]] | None = None,
        ice_generation: int = 0,
        signaling: Callable[[FederationEventType, dict], Awaitable[bool | None]],
        inbound: _InboundCallback,
        send_hwm: int = SEND_HWM_BYTES,
        bus: EventBus | None = None,
        polite: bool = False,
        on_failed: Callable[[str, _RtcPeer], Awaitable[None]] | None = None,
        on_open: Callable[[str], Awaitable[None]] | None = None,
        media_inbound: _MediaInboundCallback | None = None,
        app_inbound: _AppInboundCallback | None = None,
    ) -> None:
        self.instance_id = instance_id
        self._ice_provider: Callable[[], list[dict]] = ice_provider or (list)
        #: The transport's ``_ice_generation`` at the moment this peer
        #: was built. Compared against the transport's current value in
        #: :meth:`needs_rehandshake` so a peer whose PeerConnection was
        #: constructed under a stale ICE-server list (no TURN yet) gets
        #: rebuilt instead of staying STUN-only forever.
        self.ice_generation = ice_generation
        self._signaling = signaling
        self._inbound = inbound
        self._pc: Any | None = None
        self._channel: Any | None = None
        self._open = asyncio.Event()
        self._closed = False
        #: The PeerConnection reached FAILED: :meth:`FederationTransport._evict_peer`
        #: is on its way to drop this peer with a backoff, so it is not
        #: :attr:`is_spent` (a rebuild must not jump that backoff).
        self._failed = False
        # Second DataChannel — ``fed-media-v1`` — carries bulk media as
        # binary frames (no base64) so it doesn't head-of-line-block the
        # latency-sensitive control traffic on ``fed-v1``. Both channels
        # ride the same PeerConnection (independent SCTP streams), so no
        # extra ICE/DTLS/TURN handshake. ``_media_buf`` reassembles
        # frames that a peer split/coalesced across SCTP messages.
        self._media_inbound = media_inbound
        self._media_channel: Any | None = None
        self._media_open = asyncio.Event()
        self._media_buf = bytearray()
        # Third DataChannel — ``fed-app-v1`` — carries small app-to-app
        # messages (chess moves, whiteboard ops, custom mini-app payloads)
        # as binary frames. Mirrors the media channel: created in the same
        # offer so no extra ICE/DTLS/TURN handshake is needed. ``_app_buf``
        # reassembles frames split/coalesced across SCTP messages.
        self._app_inbound = app_inbound
        self._app_channel: Any | None = None
        self._app_open = asyncio.Event()
        self._app_buf = bytearray()
        self._loop: asyncio.AbstractEventLoop | None = None
        # Notified when the PC transitions to ``RTCState.FAILED`` so the
        # parent transport can evict this peer from its registry and
        # let the next ``send()`` build a fresh handshake instead of
        # silently falling back to HTTPS forever.
        self._on_failed = on_failed
        # Mirror of ``on_failed`` for the success edge: invoked once per
        # channel-open edge so the parent transport can forget this
        # peer's accumulated failure backoff. See
        # :meth:`_publish_open_if_needed`'s call site in
        # :meth:`_drain_channel`.
        self._on_open = on_open
        # Strong ref so a teardown publish from ``close()`` doesn't get
        # GC'd before it runs (CPython's loop holds tasks via a weakref
        # set in some implementations).
        self._teardown_task: asyncio.Task | None = None
        # S-14: on the offerer side we lock the answer origin to the
        # peer we invited. Mismatches are rejected with a warning.
        self._expected_answer_from: str | None = None
        self._send_hwm = send_hwm
        # WebRTC requires every ``addRemoteCandidate`` call to land
        # *after* ``setRemoteDescription`` — applying earlier throws
        # ``rtcAddRemoteCandidate: runtime failure``. Trickle ICE
        # routinely violates this on the wire because the offerer
        # flushes candidates the moment the offer is sent, and the
        # receiver may see ``FEDERATION_RTC_ICE`` envelopes before (or
        # mid-construction of) the matching ``FEDERATION_RTC_OFFER``.
        # The event is set by :meth:`accept_offer` and
        # :meth:`apply_answer` once the remote description is in;
        # :meth:`add_ice_candidate` waits on it.
        self._remote_description_applied = asyncio.Event()
        self._bus = bus
        self._published_open = False
        # Perfect-negotiation role: polite peer defers to an incoming
        # OFFER by rolling back its own pending offer; impolite peer
        # ignores an incoming OFFER when one is already in flight.
        # Determined lexicographically: own_instance_id > peer_id.
        self._polite = polite
        # Set True between ``start_offer`` initiation and either the
        # successful ``apply_answer`` call or a polite rollback.
        self._making_offer: bool = False
        #: Which side of the handshake we are on. Only the offerer may
        #: re-offer in :meth:`_restart_handshake` — an answerer that
        #: re-offered would manufacture the very glare perfect
        #: negotiation exists to resolve.
        self._is_offerer: bool = False
        #: Trickled candidates thrown away in :meth:`add_ice_candidate`
        #: because the remote description never arrived inside
        #: :data:`ICE_BUFFER_TIMEOUT_S`. Scoped to the CURRENT
        #: negotiation: zeroed by :meth:`start_offer` and
        #: :meth:`accept_offer` as they build (or adopt) a
        #: PeerConnection, and by :meth:`apply_answer` once the remote
        #: description lands. Non-zero when a remote description finally
        #: arrives means that connection holds too few remote candidates
        #: to pass ICE, which is what triggers
        #: :meth:`_restart_handshake` — but it says nothing about any
        #: LATER connection, so it must never drive
        #: :meth:`needs_rehandshake` (that is
        #: :attr:`_starved_awaiting_offer`'s job).
        self._dropped_candidates: int = 0
        #: True while we are sitting without a usable PeerConnection
        #: waiting for the remote to (re-)offer: either
        #: :meth:`_restart_handshake` tore our starved answerer PC down,
        #: or candidates were dropped before any PeerConnection existed
        #: at all (the stub peer :meth:`FederationTransport.on_rtc_ice`
        #: creates for candidates that overtook the OFFER). Cleared the
        #: moment we build a PeerConnection in :meth:`start_offer` or
        #: :meth:`accept_offer`. This — not the drop count — is what
        #: makes :meth:`needs_rehandshake` true, so a peer that is
        #: negotiating normally is never retired out from under itself.
        self._starved_awaiting_offer: bool = False
        #: Handshake restarts already spent, bounded by
        #: :data:`MAX_HANDSHAKE_RESTARTS`.
        self._restarts: int = 0
        #: True from the moment we (impolite) ignore the remote's OFFER
        #: because our own is still unanswered, until the ANSWER to ours
        #: arrives. The remote trickled candidates for the OFFER it is
        #: about to roll back, and a candidate names no negotiation: they
        #: park in :meth:`add_ice_candidate` like any other. When one of
        #: them times out there while this is set, it is not a loss on
        #: OUR connection — counting it made the ANSWER restart (close) a
        #: connection that had every candidate it needed.
        self._ignoring_offer: bool = False
        #: Candidates of this peer that :meth:`FederationTransport.on_rtc_ice`
        #: has waiting on tasks of their own, bounded by
        #: :data:`MAX_PARKED_ICE_CANDIDATES`. Kept by the transport.
        self.parked_candidates: int = 0

    # ─── Transport change publication ─────────────────────────────────────

    async def _publish_open_if_needed(self) -> None:
        """Publish ``PeerTransportChanged(transport='rtc')`` exactly once
        per channel-open edge. Called from ``_drain_channel`` when the
        DataChannel transitions to OPEN.
        """
        if self._published_open or self._bus is None:
            return
        self._published_open = True
        await self._bus.publish(
            PeerTransportChanged(
                instance_id=self.instance_id,
                transport="rtc",
            ),
        )

    # ─── Lifecycle ────────────────────────────────────────────────────────

    async def start_offer(self) -> None:
        """Initiate the SDP offer/answer handshake (offerer role)."""
        self._making_offer = True
        self._is_offerer = True
        self._expected_answer_from = self.instance_id
        self._loop = asyncio.get_running_loop()
        pc = rtc.PeerConnection(_build_rtc_config(self._ice_provider()))
        self._pc = pc
        # A fresh OFFER starts a clean negotiation: any candidates dropped
        # so far belonged to the PeerConnection we are replacing, so they
        # must not re-trigger recovery against this one — and we are no
        # longer waiting on anybody else's offer, we are making one.
        self._dropped_candidates = 0
        self._starved_awaiting_offer = False
        self._channel = await pc.create_data_channel(CHANNEL_LABEL)
        # Ask aiolibdatachannel to notify us once the buffered amount
        # drops below half the HWM — lets future refactors await
        # backpressure instead of polling. For now we just read
        # ``buffered_amount`` directly in ``send()``.
        self._channel.set_buffered_amount_low_threshold(self._send_hwm // 2)
        # Second channel for binary media, created up-front (not lazily)
        # so it negotiates as part of this single offer — adding a
        # channel after the PC is established would force a renegotiation
        # the perfect-negotiation glare logic isn't tuned for. One idle
        # channel on a peering that never sends media is cheap.
        self._media_channel = await pc.create_data_channel(
            media_framing.CHANNEL_LABEL,
        )
        self._media_channel.set_buffered_amount_low_threshold(self._send_hwm // 2)
        # Third channel for binary app messages, created up-front (not lazily)
        # so it negotiates as part of this single offer — adding a channel
        # after the PC is established would force a renegotiation the
        # perfect-negotiation glare logic isn't tuned for. One idle channel
        # on a peering that never sends app messages is cheap.
        self._app_channel = await pc.create_data_channel(
            app_framing.CHANNEL_LABEL,
        )
        self._app_channel.set_buffered_amount_low_threshold(self._send_hwm // 2)
        # Tasks bound to the pc: auto-cancelled on pc.close().
        pc.spawn_task(self._drain_channel(self._channel))
        pc.spawn_task(self._drain_media_channel(self._media_channel))
        pc.spawn_task(self._drain_app_channel(self._app_channel))
        pc.spawn_task(self._drain_events())

        local = await pc.set_local_description("offer")
        if self._superseded(pc, "own OFFER"):
            return
        if not await self._signal_or_abort(
            pc,
            FederationEventType.FEDERATION_RTC_OFFER,
            {"sdp": local.sdp, "sdp_type": local.type},
        ):
            return
        if self._superseded(pc, "own OFFER"):
            return
        # Only now: start forwarding trickled ICE candidates. ``_drain_ice``
        # and the OFFER/ANSWER signaling are independent HTTPS posts to the
        # peer's inbox; if the drain task starts before the OFFER is queued,
        # a candidate POST can outrun the OFFER POST on the wire and the
        # receiver drops the candidate at the §24.12.5 buffer timeout.
        # Gathering keeps producing candidates inside libdatachannel's queue
        # until we start consuming, so deferral is lossless.
        pc.spawn_task(self._drain_ice())

    async def _signal_or_abort(
        self, pc: rtc.PeerConnection, event_type: FederationEventType, payload: dict
    ) -> bool:
        """Send our OFFER / ANSWER; ``False`` — the handshake aborted — when
        it did not go through live (Fable round 3, I7). Those signals are
        best effort, never queued: one that arrived later than its trickled
        candidates (dropped meanwhile) would build a link with none. The
        peer is evicted like a FAILED one (the rebuild backoff applies), so
        the next send dials again — unless a newer handshake replaced *pc*
        meanwhile: there is nothing of ours to close then, and closing
        would tear the replacement down."""
        delivered = await self._signaling(event_type, payload)
        if delivered is not False:
            return True
        if self._superseded(pc, f"own {event_type.value}"):
            return False
        log.info(
            "fed RTC peer %s: our %s did not go through — handshake aborted, "
            "the next send dials again",
            self.instance_id,
            event_type.value,
        )
        if self._on_failed is not None:
            await self._on_failed(self.instance_id, self)
        else:
            self.close()
        return False

    async def accept_offer(self, *, sdp: str, from_instance: str) -> None:
        """Receive an SDP offer (answerer role) and reply with an answer.

        Implements perfect-negotiation glare resolution: if we are
        already making an offer (or the PC is not in stable state),
        the impolite peer ignores this incoming OFFER and the polite
        peer rolls back its own offer before accepting.
        """
        # The signaling state comes back as ``aiolibdatachannel.SignalingState``
        # which is an ``IntEnum`` — comparing it against the string
        # ``"stable"`` always returns ``True`` (IntEnum vs str), so before
        # this fix every legitimate handshake was treated as a glare
        # collision. Compare against the enum value directly. See also
        # :meth:`apply_answer` below.
        collision = self._making_offer or (
            self._pc is not None
            and self._pc.signaling_state != rtc.SignalingState.STABLE
        )
        if collision and not self._polite:
            log.info(
                "RTC glare: impolite side ignoring incoming OFFER from %s "
                "(making_offer=%s, signaling_state=%s)",
                from_instance,
                self._making_offer,
                self._pc.signaling_state if self._pc else None,
            )
            # Only while the ANSWER to our own offer is outstanding
            # (``apply_answer`` clears ``_expected_answer_from`` before it
            # awaits, ``_making_offer`` only after): an OFFER that lands
            # during that await must not leave the flag set for good.
            if self._making_offer and self._expected_answer_from is not None:
                self._ignoring_offer = True
            return
        if collision and self._polite:
            log.info(
                "RTC glare: polite side rolling back our OFFER to accept %s's",
                from_instance,
            )
            await self._close_pc()
            self._making_offer = False
        elif self._pc is not None:
            # No glare, yet a PeerConnection exists: the remote started a
            # NEW session (it restarted, or rebuilt its side) while our old
            # link to it may still look open — its death not seen yet.
            # Close the old one now: the ANSWER must not go into its dead
            # channel, and its channels' late "closed" must never mark the
            # new link down (federation-demo ``gfs-direct-pieces``).
            log.info(
                "fed RTC peer %s: a new OFFER replaces the existing connection",
                from_instance,
            )
            await self._close_pc()

        self._ignoring_offer = False
        self._expected_answer_from = None  # answerer, no outstanding offer
        # Set only once the incoming OFFER is actually accepted: the
        # impolite side returns above with its own offer still pending,
        # and it is still the offerer.
        self._is_offerer = False
        self._loop = asyncio.get_running_loop()
        pc = rtc.PeerConnection(_build_rtc_config(self._ice_provider()))
        self._pc = pc

        pc.spawn_task(self._drain_incoming_channel())
        pc.spawn_task(self._drain_events())

        await pc.set_remote_description(sdp, "offer")
        if self._superseded(pc, "OFFER"):
            return
        # Release any ICE candidates that arrived before the offer (or
        # during the construction of the PC). They'll have been parked
        # in :meth:`add_ice_candidate` waiting on this event.
        self._remote_description_applied.set()
        # Candidates dropped while we waited for THIS offer starve THIS
        # PeerConnection, so the count is what decides the recovery
        # below — but it is charged to the connection we just built, and
        # zeroing it here is what stops one transient drop from tearing
        # down every SUBSEQUENT clean offer too. Same reset
        # :meth:`start_offer` does as it builds its PC; before it
        # existed, ``_dropped_candidates`` was a permanent property of
        # the peer object and a single late candidate poisoned the next
        # ``MAX_HANDSHAKE_RESTARTS`` handshakes.
        starved = self._dropped_candidates
        self._dropped_candidates = 0
        self._starved_awaiting_offer = False
        local = await pc.set_local_description("answer")
        if self._superseded(pc, "OFFER"):
            return
        if not await self._signal_or_abort(
            pc,
            FederationEventType.FEDERATION_RTC_ANSWER,
            {"sdp": local.sdp, "sdp_type": local.type},
        ):
            return
        if self._superseded(pc, "OFFER"):
            return
        # Only now: start forwarding trickled ICE candidates — see the
        # matching comment in :meth:`start_offer` for the wire-ordering
        # rationale. The original code spawned this task before
        # ``set_local_description("answer")``, which let a candidate POST
        # race the ANSWER POST and arrive at the offerer first; the
        # offerer then dropped the candidate at the buffer timeout
        # because its remote description hadn't been applied yet.
        pc.spawn_task(self._drain_ice())
        # Same recovery trigger as :meth:`apply_answer`: the remote
        # description has landed on a PC that already lost candidates.
        # Deliberately at the END of the method rather than immediately
        # after ``_remote_description_applied.set()`` — ``_close_pc()``
        # nulls ``self._pc``, and the ANSWER still has to be built and
        # signalled from it first (the offerer needs the ANSWER to learn
        # the handshake reached us at all).
        if starved:
            await self._restart_handshake(starved)

    async def apply_answer(self, *, sdp: str, from_instance: str) -> bool:
        """Apply the peer's SDP answer to our pending offer.

        Returns ``True`` when accepted. Rejects (returns ``False``) if
        ``from_instance`` doesn't match the peer we sent the offer to —
        S-14 answer-origin guard. Also ignores late answers that arrive
        after a polite-side rollback (signaling_state will no longer be
        ``have-local-offer``).
        """
        if (
            self._expected_answer_from is not None
            and from_instance != self._expected_answer_from
        ):
            log.warning(
                "RTC answer for %s rejected — came from %s",
                self._expected_answer_from,
                from_instance,
            )
            return False
        # Perfect-negotiation guard: if we rolled back our offer (polite
        # side) the PC is either None or no longer in have-local-offer
        # state — silently drop this stale ANSWER.  ``signaling_state``
        # is ``IntEnum``; comparing against the string ``"have-local-offer"``
        # was always True (IntEnum vs str), so prior to this fix every
        # legitimate answer was rejected and the offerer's handshake
        # never completed → silent HTTPS fallback.
        if (
            self._pc is None
            or self._pc.signaling_state != rtc.SignalingState.HAVE_LOCAL_OFFER
        ):
            log.info(
                "RTC answer from %s ignored — pc is %s",
                from_instance,
                self._pc.signaling_state if self._pc else "absent",
            )
            return False
        self._expected_answer_from = None
        # The ANSWER ends an OFFER we ignored: the remote rolled it back
        # to answer ours.
        self._ignoring_offer = False
        await self._pc.set_remote_description(sdp, "answer")
        # Offerer side: flush any ICE candidates the answerer
        # trickled before we applied their SDP answer. Same
        # rationale as :meth:`accept_offer`.
        self._remote_description_applied.set()
        self._making_offer = False
        # Same PeerConnection-scoped accounting as :meth:`accept_offer`:
        # the drops belong to the connection this ANSWER just completed.
        starved = self._dropped_candidates
        self._dropped_candidates = 0
        # The handshake completed — but if candidates were thrown away
        # while we waited for this ANSWER, this PeerConnection holds too
        # few remote candidates to ever pass ICE. Re-offer now instead of
        # waiting out the connectivity timer, a FAILED state and the
        # eviction backoff.
        if starved:
            await self._restart_handshake(starved)
        return True

    async def _restart_handshake(self, dropped: int) -> None:
        """Rebuild the handshake after candidates were dropped.

        *dropped* is the number of candidates charged to the connection
        the caller just completed — read before the caller zeroed the
        counter, since the count is scoped to that connection and no
        longer describes the one we are about to build.

        Called from :meth:`apply_answer` / :meth:`accept_offer` once the
        remote description lands on a PeerConnection that already threw
        candidates away. Those two run on inbound-signalling coroutines
        (``on_rtc_answer`` / ``on_rtc_offer``), never on a task spawned
        via ``pc.spawn_task`` — so the ``_close_pc()`` below, which
        cancels every spawned task of the PC it closes, cannot cancel the
        coroutine calling it. Do NOT move this trigger into
        :meth:`_drain_events` or :meth:`_drain_ice`: both ARE spawned
        tasks, and there the call would cancel itself mid-recovery (the
        reason :meth:`_drain_events` schedules its eviction callback on a
        separate task).

        Only the offerer re-offers. An answerer tears its starved
        PeerConnection down and lets the offerer drive the next
        handshake, so the restart can never manufacture glare —
        :meth:`accept_offer`'s ``_polite`` logic stays the sole glare
        arbiter. The answerer raises ``_starved_awaiting_offer`` as it
        tears down: that keeps :meth:`needs_rehandshake` true, so if the
        remote never re-offers (an older peer still suppressing rebuilds
        for a flat 24 h, or a current one deep into its graduated
        backoff) our own next ``send()`` rebuilds us as the offerer
        instead of stranding the peer on HTTPS. Both :meth:`start_offer`
        and :meth:`accept_offer` clear the flag as they build a
        PeerConnection, so whichever side re-offers first ends the wait
        and the two paths cannot ping-pong.

        The flag is deliberately NOT the drop count. The count belongs
        to one PeerConnection; reusing it as the rebuild signal made a
        single transient drop tear down the next
        ``MAX_HANDSHAKE_RESTARTS`` PeerConnections — each one answered
        and then immediately closed while the offerer believed the
        handshake had landed — and left ``needs_rehandshake`` true
        forever afterwards, so ``send()`` retired a healthy,
        still-negotiating peer on the next outbox poll.
        """
        if self._closed:
            return
        if not self._is_offerer:
            if self._restarts >= MAX_HANDSHAKE_RESTARTS:
                log.warning(
                    "fed RTC peer %s: starved answerer PC, but already tore "
                    "down %d time(s) — leaving it so the retry backoff applies",
                    self.instance_id,
                    self._restarts,
                )
                return
            self._restarts += 1
            log.info(
                "fed RTC peer %s: tearing down starved answerer PC "
                "(%d ICE candidate(s) dropped, teardown %d/%d) — awaiting a "
                "fresh OFFER",
                self.instance_id,
                dropped,
                self._restarts,
                MAX_HANDSHAKE_RESTARTS,
            )
            await self._close_pc()
            # We now have no PeerConnection and are waiting on the
            # offerer. If that OFFER never comes, this is what makes our
            # own next ``send()`` rebuild us as the offerer.
            self._starved_awaiting_offer = True
            return
        if self._restarts >= MAX_HANDSHAKE_RESTARTS:
            log.warning(
                "fed RTC peer %s: %d ICE candidate(s) dropped but the "
                "handshake already restarted %d time(s) — letting the "
                "PeerConnection fail so the retry backoff applies",
                self.instance_id,
                dropped,
                self._restarts,
            )
            return
        self._restarts += 1
        log.info(
            "fed RTC peer %s: restarting handshake (%d ICE candidate(s) "
            "dropped before the remote description landed, restart %d/%d)",
            self.instance_id,
            dropped,
            self._restarts,
            MAX_HANDSHAKE_RESTARTS,
        )
        # Closes the old PC (and its spawned drains) BEFORE ``start_offer``
        # installs the new one, so the ``self._pc is not pc`` guards in
        # :meth:`_drain_events` / :meth:`_drain_ice` see a mismatch: a
        # dying PC's FAILED event cannot flip ``_closed`` on the peer and
        # its last candidates cannot leak onto the new connection.
        # ``_close_pc`` also swaps in a fresh
        # ``_remote_description_applied`` event, so candidates trickled
        # against the new offer park correctly.
        await self._close_pc()
        self._making_offer = False
        # ``start_offer`` zeroes ``_dropped_candidates`` and clears
        # ``_starved_awaiting_offer`` as it builds the replacement
        # PeerConnection.
        await self.start_offer()

    async def add_ice_candidate(self, *, candidate: str, sdp_mid: str) -> None:
        """Apply a trickled ICE candidate, buffering until the remote
        description is in.

        WebRTC requires every ``addRemoteCandidate`` call to land after
        ``setRemoteDescription``; aiolibdatachannel surfaces a
        violation as ``rtcAddRemoteCandidate: runtime failure (-2)``
        and the candidate is silently lost — which then strands ICE
        with no remote candidates, the connectivity timer expires, and
        the PeerConnection transitions to ``failed``.

        We sidestep the race by gating every candidate on
        :attr:`_remote_description_applied`. The event is set by
        :meth:`accept_offer` (answerer) and :meth:`apply_answer`
        (offerer); until then the candidate parks here. If the
        handshake never lands within :data:`ICE_BUFFER_TIMEOUT_S` we
        drop the candidate rather than pinning memory forever.

        A drop is counted against our connection (and later restarts the
        handshake) — except while we are ignoring the remote's glare
        OFFER (:attr:`_ignoring_offer`): by arrival order that candidate
        belongs to the ignored OFFER. The price: a candidate of the
        remote's ANSWER that overtakes that ANSWER by more than the
        timeout during glare is lost uncounted, and such a connection is
        left to connect on what it has or to fail into its backoff.
        """
        if not candidate or self._closed:
            return
        if not self._remote_description_applied.is_set():
            try:
                await asyncio.wait_for(
                    self._remote_description_applied.wait(),
                    timeout=ICE_BUFFER_TIMEOUT_S,
                )
            except TimeoutError:
                if self._ignoring_offer:
                    # Glare: the remote offered while our own OFFER was
                    # still on its way, we ignored its OFFER, and this is
                    # (by arrival order) a candidate of that OFFER. It is
                    # not ours to lose, so it is not counted — a count
                    # here made the ANSWER to our offer tear down the
                    # connection it had just completed, mid-handshake
                    # (libdatachannel then logs "DTLS alert: unknown CA",
                    # "certificate verify failed", "Attempted to assign
                    # DataChannels without ICE transport").
                    log.debug(
                        "fed RTC: ICE candidate for %s timed out while its "
                        "OFFER is ignored (glare) — not charged to our offer",
                        self.instance_id,
                    )
                    return
                log.warning(
                    "fed RTC: ICE candidate for %s dropped — remote "
                    "description not applied within %.0fs",
                    self.instance_id,
                    ICE_BUFFER_TIMEOUT_S,
                )
                # Account for the loss, but do NOT recover from here:
                # the OFFER/ANSWER may still be legitimately in flight
                # and restarting mid-flight would thrash. Recovery runs
                # when the description actually lands
                # (:meth:`_restart_handshake`).
                self._dropped_candidates += 1
                if self._pc is None:
                    # No PeerConnection at all — this is the stub peer
                    # ``on_rtc_ice`` creates for candidates that
                    # overtook the OFFER. The drop cannot be charged to
                    # a connection, and if the OFFER never lands nothing
                    # else would ever rebuild us: ``send()`` sees ``peer
                    # is not None`` and skips the rebuild forever, a
                    # permanent HTTPS-only black hole for that peer.
                    self._starved_awaiting_offer = True
                return
        if self._pc is None or self._closed:
            # Peer closed between event set and resume — race, drop.
            return
        try:
            await self._pc.add_remote_candidate(candidate, sdp_mid)
        except rtc.RTCError as exc:
            # Native layer can still reject a malformed or late
            # candidate — log at debug rather than letting the
            # exception bubble through the event dispatcher.
            log.debug(
                "fed RTC: add_remote_candidate failed for %s: %s",
                self.instance_id,
                exc,
            )

    # ─── Internal drain loops ─────────────────────────────────────────────

    async def _drain_events(self) -> None:
        """Log every PC state transition and trigger auto-recovery on
        ``RTCState.FAILED``.

        The library exposes a unified async iterator (`pc.events()`)
        that fires for every connection / ICE / signaling / gathering
        transition. Before this loop, the only visible signal at the
        federation layer was ``channel open`` / ``channel closed`` —
        an operator looking at a stuck handshake had no way to tell
        whether ICE never gathered, DTLS failed, the answer was
        rejected, or the peer just dropped. Now every transition is
        a log line tagged with the instance.

        When the connection enters ``FAILED`` we evict ourselves from
        the parent transport via ``_on_failed`` so the next ``send()``
        builds a fresh handshake instead of returning False forever.
        """
        pc = self._pc
        if pc is None:
            return
        try:
            async for ev in pc.events():
                if isinstance(ev, rtc.StateChangeEvent):
                    log.info(
                        "fed RTC peer %s: connection_state=%s",
                        self.instance_id,
                        ev.state.name,
                    )
                    if ev.state in (rtc.RTCState.FAILED, rtc.RTCState.CLOSED):
                        # Stale event for a PC we've already rolled
                        # back away from — leave the rebuilt
                        # connection alone. Without this guard the
                        # polite-rollback path can flip
                        # ``self._closed = True`` on the **reused**
                        # ``_RtcPeer``, so the freshly-handshaked
                        # DataChannel reports ``is_ready=False``
                        # forever and federation silently falls
                        # back to HTTPS for the life of the session.
                        if self._pc is not pc:
                            continue
                        self._closed = True
                        self._open.clear()
                        if ev.state == rtc.RTCState.FAILED:
                            self._failed = True
                        if (
                            ev.state == rtc.RTCState.FAILED
                            and self._on_failed is not None
                        ):
                            # Schedule the eviction as a separate
                            # task so we don't await it inline —
                            # the callback calls ``peer.close()``
                            # which closes ``self._pc`` which
                            # cancels the very ``_drain_events``
                            # task we're in the middle of.
                            # Decoupling avoids the self-cancel
                            # (and any cleanup logic future
                            # contributors might add below this
                            # branch).
                            assert self._loop is not None
                            evict_cb = self._on_failed
                            instance_id = self.instance_id

                            async def _evict_async(
                                cb: Callable[[str, _RtcPeer], Awaitable[None]],
                                iid: str,
                            ) -> None:
                                try:
                                    await cb(iid, self)
                                except Exception as exc:  # noqa: BLE001
                                    log.warning(
                                        "fed RTC on_failed handler raised for %s: %s",
                                        iid,
                                        exc,
                                    )

                            self._loop.create_task(
                                _evict_async(evict_cb, instance_id),
                                name=f"fed-rtc-evict[{instance_id}]",
                            )
                elif isinstance(ev, rtc.IceStateChangeEvent):
                    log.info(
                        "fed RTC peer %s: ice_state=%s",
                        self.instance_id,
                        ev.state.name,
                    )
                elif isinstance(ev, rtc.SignalingStateChangeEvent):
                    log.debug(
                        "fed RTC peer %s: signaling_state=%s",
                        self.instance_id,
                        ev.state.name,
                    )
                elif isinstance(ev, rtc.GatheringStateChangeEvent):
                    log.debug(
                        "fed RTC peer %s: gathering_state=%s",
                        self.instance_id,
                        ev.state.name,
                    )
                # LocalDescription / LocalCandidate / DataChannel events
                # are consumed by their specialised iterators
                # (``ice_candidates``, ``incoming_data_channels``,
                # ``set_local_description``); skip them here so we don't
                # double-log.
        except asyncio.CancelledError:
            raise
        except (rtc.RTCError, rtc.ConnectionClosedError) as exc:
            log.debug("fed RTC events drain to %s ended: %s", self.instance_id, exc)

    async def _drain_ice(self) -> None:
        """Pump local ICE candidates out to the peer over signalling.

        **Race guard**: ``pc`` is captured at task entry. The polite-
        rollback path in :meth:`accept_offer` calls
        :meth:`_close_pc` which both closes the old PC AND swaps
        ``self._pc`` to a freshly-built one. Without the
        ``self._pc is pc`` check below, the OLD-PC's ``_drain_ice``
        (still alive in the brief window between ``pc.close()`` and
        task cancellation) can read one more candidate from the
        dying PC and ship it via ``_signaling`` to the peer. That
        candidate refers to a socket about to close — worse, the
        peer might successfully pair-check against it, briefly
        flipping ICE state to ``CONNECTED`` only to lose it again on
        DTLS. From an operator log that's exactly the
        "ICE state to connected → DTLS handshake failed" pattern.
        """
        pc = self._pc
        assert pc is not None  # spawned from start_offer/accept_offer
        try:
            async for cand in pc.ice_candidates():
                if self._pc is not pc:
                    return
                await self._signaling(
                    FederationEventType.FEDERATION_RTC_ICE,
                    {"candidate": cand.candidate, "sdp_mid": cand.mid},
                )
        except asyncio.CancelledError:
            raise
        except (rtc.RTCError, rtc.ConnectionClosedError) as exc:
            log.debug("fed RTC ICE drain to %s ended: %s", self.instance_id, exc)

    async def _drain_incoming_channel(self) -> None:
        """Answerer path: latch the provider's DataChannels as they arrive.

        Three channels ride this one PeerConnection — ``fed-v1`` (control
        + routine JSON), ``fed-media-v1`` (binary media), and ``fed-app-v1``
        (binary app messages). We must keep iterating until all have arrived;
        returning after the first would strand the remaining channels and
        silently force their traffic onto the JSON fallback forever. Unknown
        labels are ignored. The iterator ends naturally when the PC closes.
        """
        pc = self._pc
        assert pc is not None  # spawned from accept_offer
        try:
            async for ch in pc.incoming_data_channels():
                if ch.label == CHANNEL_LABEL:
                    self._channel = ch
                    ch.set_buffered_amount_low_threshold(self._send_hwm // 2)
                    pc.spawn_task(self._drain_channel(ch))
                elif ch.label == media_framing.CHANNEL_LABEL:
                    self._media_channel = ch
                    ch.set_buffered_amount_low_threshold(self._send_hwm // 2)
                    pc.spawn_task(self._drain_media_channel(ch))
                elif ch.label == app_framing.CHANNEL_LABEL:
                    self._app_channel = ch
                    ch.set_buffered_amount_low_threshold(self._send_hwm // 2)
                    pc.spawn_task(self._drain_app_channel(ch))
                else:
                    log.debug(
                        "fed RTC peer %s: ignoring incoming channel %r",
                        self.instance_id,
                        ch.label,
                    )
        except asyncio.CancelledError:
            raise
        except (rtc.RTCError, rtc.ConnectionClosedError) as exc:
            log.debug("fed RTC incoming-channel wait ended: %s", exc)

    async def _drain_channel(self, channel) -> None:
        """Consume inbound frames on a DataChannel and mark open/closed."""
        try:
            await channel.wait_open()
        except (rtc.RTCError, rtc.ConnectionClosedError) as exc:
            log.warning(
                "fed RTC channel never opened to %s: %s",
                self.instance_id,
                exc,
            )
            return
        log.info("fed RTC channel open to %s", self.instance_id)
        self._open.set()
        await self._publish_open_if_needed()
        if self._on_open is not None:
            # Same edge as the transport-changed publish above — the
            # channel just reached OPEN — so the retry backoff is reset
            # exactly when (and as often as) the peer proves reachable.
            # Awaited inline because the handler only mutates the
            # transport's bookkeeping dicts: unlike ``_on_failed`` it
            # never closes the PeerConnection, so it cannot cancel this
            # pc-spawned task from under itself.
            try:
                await self._on_open(self.instance_id)
            except Exception as exc:  # noqa: BLE001 — never kill the channel
                log.warning(
                    "fed RTC on_open handler raised for %s: %s",
                    self.instance_id,
                    exc,
                )
        try:
            async for msg in channel:
                try:
                    data = nbjson.loads(
                        msg if isinstance(msg, (bytes, str)) else bytes(msg)
                    )
                except Exception as exc:  # noqa: BLE001 — nbjson raises nbjson.JSONDecodeError + anything
                    log.warning(
                        "fed RTC malformed frame from %s: %s",
                        self.instance_id,
                        exc,
                    )
                    continue
                # The transport's callback runs the handler as its own
                # tracked task and waits for its turn, not for the task — see
                # :meth:`FederationTransport._inbound_factory` and
                # :mod:`.inbound_turn`.
                await self._inbound(data)
        except asyncio.CancelledError:
            raise
        except rtc.ConnectionClosedError:
            pass
        except rtc.RTCError as exc:
            log.debug("fed RTC recv loop to %s ended: %s", self.instance_id, exc)
        log.info("fed RTC channel closed to %s", self.instance_id)
        self._open.clear()
        self._closed = True

    async def _drain_media_channel(self, channel) -> None:
        """Consume inbound binary media frames on ``fed-media-v1``.

        Mirrors :meth:`_drain_channel` but the wire is length-prefixed
        binary (:mod:`media_framing`), not JSON. SCTP preserves message
        boundaries so one ``send`` is normally one whole frame; the
        running ``_media_buf`` nonetheless tolerates a peer that
        coalesced/split frames across messages. Each ``MEDIA_CHUNK``
        frame's header (the signed envelope) + payload (encrypted chunk)
        is handed to ``_media_inbound`` for §24.11 re-validation —
        nothing is trusted here on the strength of the channel alone.
        """
        try:
            await channel.wait_open()
        except (rtc.RTCError, rtc.ConnectionClosedError) as exc:
            log.warning(
                "fed RTC media channel never opened to %s: %s",
                self.instance_id,
                exc,
            )
            return
        log.info("fed RTC media channel open to %s", self.instance_id)
        self._media_open.set()
        try:
            async for msg in channel:
                if isinstance(msg, str):
                    # A string on the binary media channel is a protocol
                    # violation; coerce so framing rejects it cleanly.
                    raw = msg.encode("utf-8")
                elif isinstance(msg, (bytes, bytearray)):
                    raw = bytes(msg)
                else:
                    raw = bytes(msg)
                self._media_buf.extend(raw)
                try:
                    frames, leftover = media_framing.iter_complete_frames(
                        bytes(self._media_buf),
                    )
                except media_framing.MediaFramingError as exc:
                    log.warning(
                        "fed RTC media frame from %s malformed (%s) — resetting buffer",
                        self.instance_id,
                        exc,
                    )
                    self._media_buf.clear()
                    continue
                self._media_buf = bytearray(leftover)
                for frame in frames:
                    if frame.frame_type != media_framing.FRAME_TYPE_MEDIA_CHUNK:
                        # Forward-compat: a newer peer may ship frame
                        # types we don't know yet — skip, don't error.
                        log.debug(
                            "fed RTC media: skipping unknown frame_type=%d from %s",
                            frame.frame_type,
                            self.instance_id,
                        )
                        continue
                    if self._media_inbound is not None:
                        try:
                            await self._media_inbound(
                                self.instance_id,
                                frame.header,
                                frame.payload,
                            )
                        except Exception as exc:  # noqa: BLE001 — one bad frame must not kill the channel
                            log.warning(
                                "fed RTC media frame dropped from %s: %s",
                                self.instance_id,
                                exc,
                            )
                            continue
        except asyncio.CancelledError:
            raise
        except rtc.ConnectionClosedError:
            pass
        except rtc.RTCError as exc:
            log.debug("fed RTC media recv loop to %s ended: %s", self.instance_id, exc)
        log.info("fed RTC media channel closed to %s", self.instance_id)
        self._media_open.clear()

    async def _drain_app_channel(self, channel) -> None:
        """Consume inbound binary app frames on ``fed-app-v1``.

        Mirrors :meth:`_drain_media_channel` but the wire carries app-to-app
        messages (:mod:`app_framing`). SCTP preserves message boundaries so
        one ``send`` is normally one whole frame; the running ``_app_buf``
        nonetheless tolerates a peer that coalesced/split frames across
        messages. Each ``APP_MSG`` frame's header (the signed envelope) +
        payload (encrypted app message) is handed to ``_app_inbound`` for
        §24.11 re-validation — nothing is trusted here on the strength of
        the channel alone.
        """
        try:
            await channel.wait_open()
        except (rtc.RTCError, rtc.ConnectionClosedError) as exc:
            log.warning(
                "fed RTC app channel never opened to %s: %s",
                self.instance_id,
                exc,
            )
            return
        log.info("fed RTC app channel open to %s", self.instance_id)
        self._app_open.set()
        try:
            async for msg in channel:
                if isinstance(msg, str):
                    # A string on the binary app channel is a protocol
                    # violation; coerce so framing rejects it cleanly.
                    raw = msg.encode("utf-8")
                elif isinstance(msg, (bytes, bytearray)):
                    raw = bytes(msg)
                else:
                    raw = bytes(msg)
                self._app_buf.extend(raw)
                try:
                    frames, leftover = app_framing.iter_complete_frames(
                        bytes(self._app_buf),
                    )
                except app_framing.AppFramingError as exc:
                    log.warning(
                        "fed RTC app frame from %s malformed (%s) — resetting buffer",
                        self.instance_id,
                        exc,
                    )
                    self._app_buf.clear()
                    continue
                self._app_buf = bytearray(leftover)
                for frame in frames:
                    if frame.frame_type != app_framing.FRAME_TYPE_APP_MSG:
                        # Forward-compat: a newer peer may ship frame
                        # types we don't know yet — skip, don't error.
                        log.debug(
                            "fed RTC app: skipping unknown frame_type=%d from %s",
                            frame.frame_type,
                            self.instance_id,
                        )
                        continue
                    if self._app_inbound is not None:
                        try:
                            await self._app_inbound(
                                self.instance_id,
                                frame.header,
                                frame.payload,
                            )
                        except Exception as exc:  # noqa: BLE001 — one bad frame must not kill the channel
                            log.warning(
                                "fed RTC app frame dropped from %s: %s",
                                self.instance_id,
                                exc,
                            )
                            continue
        except asyncio.CancelledError:
            raise
        except rtc.ConnectionClosedError:
            pass
        except rtc.RTCError as exc:
            log.debug("fed RTC app recv loop to %s ended: %s", self.instance_id, exc)
        log.info("fed RTC app channel closed to %s", self.instance_id)
        self._app_open.clear()

    # ─── Sending ──────────────────────────────────────────────────────────

    @property
    def awaits_remote_description(self) -> bool:
        """Whether a candidate handed to :meth:`add_ice_candidate` now
        would park (up to :data:`ICE_BUFFER_TIMEOUT_S`) instead of being
        applied."""
        return not self._remote_description_applied.is_set()

    @property
    def is_ready(self) -> bool:
        """Whether the DataChannel is currently open."""
        return self._open.is_set() and not self._closed

    def needs_rehandshake(self, current_generation: int) -> bool:
        """Whether this peer should be torn down and rebuilt.

        True when the peer has not managed to open its DataChannel and
        at least one rebuild trigger applies. Today there are two:

        * its PeerConnection was built under a stale ICE-server list
          (``ice_generation`` behind the transport's), meaning it may be
          stuck STUN-only while a TURN relay is now available;
        * it is sitting without a usable PeerConnection waiting for the
          remote to (re-)offer (:attr:`_starved_awaiting_offer`) —
          either :meth:`_restart_handshake` tore our starved answerer PC
          down, or candidates were dropped before any PeerConnection
          existed. The latter rescues the stub peer ``on_rtc_ice``
          creates for candidates that overtook the OFFER: if the OFFER
          never lands, the stub has no PeerConnection at all, yet
          ``send()`` sees ``peer is not None`` and would skip the
          rebuild forever — a permanent HTTPS-only black hole for that
          peer.

        Deliberately NOT the raw drop count: that is scoped to one
        PeerConnection and stays set on a connection that is negotiating
        perfectly well, so reading it here retired healthy peers every
        outbox poll.

        A peer that is already open is never rebuilt: it works, and
        renegotiating a live DataChannel buys nothing.

        A peer that :attr:`is_spent` is always rebuilt: nothing else
        would ever remove it, and it can never carry a frame again.
        """
        if self.is_spent:
            return True
        return (
            not self.is_ready
            and not self._closed
            and (
                self.ice_generation < current_generation or self._starved_awaiting_offer
            )
        )

    @property
    def is_spent(self) -> bool:
        """Closed for good with no eviction coming.

        ``_closed`` is set when the PeerConnection reaches CLOSED and when
        :meth:`_drain_channel`'s recv loop ends because the other side
        closed the channel — for instance its pairing with us ended and
        it closed the connection. Only FAILED evicts the peer, so such a
        peer used to stay in the registry for the life of the process:
        never ready, never rebuilt, every send on HTTPS — and a re-pair
        could not bring the DataChannel back. Whoever finds a spent peer
        replaces it.
        """
        return self._closed and not self._failed

    async def flush(self, timeout: float) -> None:
        """Wait until the DataChannel's send buffer is empty, the channel
        is gone, or *timeout* seconds have passed."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        while (
            self._channel is not None
            and not self._closed
            and self._channel.buffered_amount > 0
            and loop.time() < deadline
        ):
            await asyncio.sleep(0.05)

    async def wait_media_room(self, timeout_s: float) -> bool:
        """Wait until the media channel's send buffer is under half the
        HWM — room for a frame :meth:`send_media` will take. ``False`` when
        the channel is not open (or closes) or *timeout_s* passes first.
        Polled, like :meth:`flush`: the library's drain event is not
        reliable for small frames (:data:`SEND_HWM_BYTES`). Used by a sender
        that must stay on the link (v_97, a piece of a big file)."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout_s
        while self.is_media_ready and self._media_channel is not None:
            if self._media_channel.buffered_amount < self._send_hwm // 2:
                return True
            if loop.time() >= deadline:
                return False
            await asyncio.sleep(MEDIA_ROOM_POLL_S)
        return False

    @property
    def is_media_ready(self) -> bool:
        """Whether the binary media DataChannel is currently open."""
        return (
            self._media_open.is_set()
            and self._media_channel is not None
            and not self._closed
        )

    @property
    def is_app_ready(self) -> bool:
        """Whether the binary app DataChannel is currently open."""
        return (
            self._app_open.is_set()
            and self._app_channel is not None
            and not self._closed
        )

    async def send(self, envelope_dict: dict) -> bool:
        """Push a JSON frame over the DataChannel.

        Returns ``True`` on success, ``False`` if the channel isn't
        currently open or the send buffer is over the HWM (caller
        should fall back to HTTPS inbox). Dropping under backpressure is
        preferable to unbounded SCTP queueing. The write never waits for
        the buffer to drain (see :data:`SEND_HWM_BYTES`).
        """
        if not self.is_ready or self._channel is None:
            return False
        buffered = self._channel.buffered_amount
        if buffered >= self._send_hwm:
            log.warning(
                "fed RTC peer %s: buffered %d ≥ HWM %d — dropping frame",
                self.instance_id,
                buffered,
                self._send_hwm,
            )
            return False
        data = nbjson.dumps(envelope_dict)
        limit = getattr(self._channel, "max_message_size", None)
        if isinstance(limit, int) and 0 < limit < len(data):
            # A large event (a long page) is more than one DataChannel
            # message takes: the HTTPS inbox carries it. Not an error, and
            # never handed to the channel to fail there.
            log.debug(
                "fed RTC peer %s: %d-byte frame over the channel's %d-byte "
                "message limit — using the HTTPS inbox",
                self.instance_id,
                len(data),
                limit,
            )
            return False
        try:
            await self._channel.send(data, wait_for_drain=False)
            return True
        except (rtc.RTCError, rtc.ConnectionClosedError) as exc:
            log.warning("fed RTC send to %s failed: %s", self.instance_id, exc)
            return False

    async def send_media(self, header: bytes, payload: bytes) -> bool:
        """Push one binary media frame over ``fed-media-v1``.

        ``header`` is the signed federation envelope JSON (bytes,
        verbatim so the receiver re-validates the exact signed bytes);
        ``payload`` is the AES-256-GCM-encrypted chunk. Returns ``True``
        on success, ``False`` when the channel isn't open, the send
        buffer is over the HWM, or the SCTP layer rejects the frame —
        the caller then falls back to the JSON media path.
        """
        if not self.is_media_ready or self._media_channel is None:
            return False
        buffered = self._media_channel.buffered_amount
        if buffered >= self._send_hwm:
            log.warning(
                "fed RTC media peer %s: buffered %d ≥ HWM %d — dropping frame",
                self.instance_id,
                buffered,
                self._send_hwm,
            )
            return False
        try:
            frame = media_framing.encode(header, payload)
        except media_framing.MediaFramingError as exc:
            log.warning(
                "fed RTC media frame encode failed for %s: %s",
                self.instance_id,
                exc,
            )
            return False
        try:
            await self._media_channel.send(frame, wait_for_drain=False)
            return True
        except (rtc.RTCError, rtc.ConnectionClosedError) as exc:
            log.warning("fed RTC media send to %s failed: %s", self.instance_id, exc)
            return False

    async def send_app(self, header: bytes, payload: bytes) -> bool:
        """Push one binary app frame over ``fed-app-v1``.

        ``header`` is the signed federation envelope JSON (bytes,
        verbatim so the receiver re-validates the exact signed bytes);
        ``payload`` is the AES-256-GCM-sealed app message. Returns ``True``
        on success, ``False`` when the channel isn't open, the send
        buffer is over the HWM, or the SCTP layer rejects the frame —
        the caller then falls back to the JSON app path.
        """
        if not self.is_app_ready or self._app_channel is None:
            return False
        buffered = self._app_channel.buffered_amount
        if buffered >= self._send_hwm:
            log.warning(
                "fed RTC app peer %s: buffered %d ≥ HWM %d — dropping frame",
                self.instance_id,
                buffered,
                self._send_hwm,
            )
            return False
        try:
            frame = app_framing.encode(header, payload)
        except app_framing.AppFramingError as exc:
            log.warning(
                "fed RTC app frame encode failed for %s: %s",
                self.instance_id,
                exc,
            )
            return False
        try:
            await self._app_channel.send(frame, wait_for_drain=False)
            return True
        except (rtc.RTCError, rtc.ConnectionClosedError) as exc:
            log.warning("fed RTC app send to %s failed: %s", self.instance_id, exc)
            return False

    def _superseded(self, pc: Any, step: str) -> bool:
        """Whether *pc* stopped being this peer's PeerConnection while the
        handshake awaited (SDP, signalling).

        :meth:`close` (unpair, retire, a spent peer replaced by
        :meth:`FederationTransport._answering_peer` when the remote
        re-offers), a polite rollback or a starved-answerer teardown can
        each run during those awaits. The handshake on *pc* is then dead —
        a newer one, if any, owns the peer — so the caller stops instead of
        touching ``self._pc`` (``None`` or a different connection)."""
        if self._pc is pc:
            return False
        log.debug(
            "fed RTC peer %s: %s handling stopped — its PeerConnection was "
            "closed or replaced meanwhile",
            self.instance_id,
            step,
        )
        return True

    async def _close_pc(self) -> None:
        """Close and discard the current PeerConnection, resetting negotiation state.

        Idempotent: safe to call when ``_pc`` is already ``None``.
        Used by the polite-side rollback path in perfect negotiation to
        tear down our pending offer so we can accept the peer's instead.
        """
        if self._pc is not None:
            try:
                self._pc.close()
            except rtc.RTCError:
                pass
            self._pc = None
        self._channel = None
        self._open.clear()
        self._media_channel = None
        self._media_open.clear()
        self._media_buf.clear()
        self._app_channel = None
        self._app_open.clear()
        self._app_buf.clear()
        # N8: the link this PC carried is gone — say so, so the next open
        # (the replacing PC's) is announced again.
        self._announce_down()
        # Wake any coroutines parked in ``add_ice_candidate`` on the OLD
        # event before swapping in a fresh one. Without this they sit on
        # the old (never-set) event until the 30-second buffer timeout
        # fires — re-creating exactly the dropped-candidate symptom
        # PR #371 fixed. Once they wake, they either find ``_pc is None``
        # and return, or hit the new PC's ``add_remote_candidate`` and
        # get harmlessly rejected by the existing ``RTCError`` guard.
        self._remote_description_applied.set()
        self._remote_description_applied = asyncio.Event()

    def close(self, *, announce: bool = True) -> None:
        """Close the underlying connection and mark the peer closed.

        ``pc.close()`` tears down the PeerConnection; aiolibdatachannel
        auto-cancels any tasks registered via ``pc.spawn_task`` so we
        don't need to track them ourselves.

        If the DataChannel had previously been open, schedules a
        ``PeerTransportChanged(transport='https')`` publication via the
        running event loop so listeners know the peer has fallen back to
        HTTPS inbox. No event is emitted if the channel never opened —
        the transport never flipped away from HTTPS in the first place —
        nor with ``announce=False``: a newer peer for the same household
        already owns its transport state.
        """
        self._closed = True
        self._open.clear()
        # Wake any ICE candidates parked in
        # :meth:`add_ice_candidate` so they unblock immediately and
        # see ``_closed`` instead of waiting out the 10 s timeout.
        self._remote_description_applied.set()
        if self._pc is not None:
            try:
                self._pc.close()
            except rtc.RTCError:
                pass
        self._pc = None
        self._channel = None
        self._media_channel = None
        self._media_open.clear()
        self._media_buf.clear()
        self._app_channel = None
        self._app_open.clear()
        self._app_buf.clear()
        if announce:
            self._announce_down()

    def _announce_down(self) -> None:
        """Publish ``PeerTransportChanged(transport='https')`` once after an
        announced open (``close`` and ``_close_pc``)."""
        if self._published_open and self._bus is not None and self._loop is not None:
            self._published_open = False
            # Stash the task on the instance so asyncio doesn't garbage-
            # collect it before the publish coro runs. ``create_task``
            # only holds a weak ref via the loop's task set, so a
            # never-awaited handle can be reclaimed mid-flight and the
            # publish silently drops.
            self._teardown_task = self._loop.create_task(
                self._bus.publish(
                    PeerTransportChanged(
                        instance_id=self.instance_id,
                        transport="https",
                    ),
                ),
                name=f"fed-rtc-teardown[{self.instance_id}]",
            )


# ─── Facade ────────────────────────────────────────────────────────────────


#: A peer with no HTTPS inbox URL, no open DataChannel and no usable relay
#: route (it did not opt into the relay, or no route is confirmed yet).
#: Named rather than POSTed at the empty string, so the operator reads
#: "no way to reach this household" instead of an HTTP failure.
TRANSPORT_ERROR_NO_ROUTE = "no_route"

#: Event types whose sender treats ``ok`` as "the peer has it" and acts on
#: it. These skip the DataChannel: a DataChannel send succeeds as soon as
#: the frame is in OUR SCTP buffer, so a peer that died a moment ago (its
#: close not yet seen here) swallows the frame and the send still reports
#: success. The HTTPS inbox answers 2xx only after the peer's §24.11
#: pipeline took the envelope — a receipt. ``UNPAIR``: on ``ok`` the
#: unpair forgets the peer instead of keeping a tombstone with the
#: ``UNPAIR`` queued, so a false ``ok`` means the peer never learns.
NEEDS_RECEIPT_EVENT_TYPES: frozenset[str] = frozenset(
    {FederationEventType.UNPAIR.value},
)

#: Events that never ride the peer's DataChannel even when it is open: the
#: ones that need the peer's receipt, and the RTC signalling — a link's
#: OFFER / ANSWER / ICE never travel over that link, which a household that
#: just restarted no longer reads (its channel still looks open here and
#: swallows the frame, so the new handshake never completes).
OFF_CHANNEL_EVENT_TYPES: frozenset[str] = NEEDS_RECEIPT_EVENT_TYPES | frozenset(
    {
        FederationEventType.FEDERATION_RTC_OFFER.value,
        FederationEventType.FEDERATION_RTC_ANSWER.value,
        FederationEventType.FEDERATION_RTC_ICE.value,
    }
)

#: :meth:`FederationTransport.send_via_gfs_relay` asked to relay to a paired
#: peer we never opted into the relay with (``RemoteInstance.gfs_relay``).
TRANSPORT_ERROR_GFS_RELAY_NOT_ENABLED = "gfs_relay_not_enabled"
#: v_89 — a directory seat (no ``relay_via``) with no usable GFS mailbox.
TRANSPORT_ERROR_NO_MAILBOX = "no_mailbox"


def _space_event_without_space(envelope_dict: dict) -> bool:
    """A ``SPACE_*`` envelope with no routing ``space_id`` (a redeem reply,
    a teardown): it never rides a mailbox — the receiver refuses one there —
    so it goes instance-addressed."""
    return not envelope_dict.get("space_id") and str(
        envelope_dict.get("event_type") or ""
    ).startswith("space_")


def https_failure_is_relayable(status: int | None) -> bool:
    """Whether an HTTPS-inbox failure may fall back to the relay.

    Only when the peer was NOT reached: a network error / timeout
    (``None``), a 5xx from whatever answers in front of it, or a 408 (the
    request did not arrive whole). Any other 4xx is a
    deliberate answer from the peer's own pipeline (replay, ban, unknown
    inbox, throttle) — the relay would hand the identical envelope to the
    identical pipeline and earn the identical refusal.
    """
    return status is None or status == 408 or status >= 500


def _relay_failure_reason(status: int | None) -> str:
    """Name a relay failure so the caller can decide whether to retry.

    Three outcomes hide behind one ``ok=False`` and they want opposite
    handling, so the status the relay tier reported is classified once,
    here, instead of at every call site:

    * :data:`~.gfs_relay_transport.RELAY_STATUS_THROTTLED` — waitable.
      Sleep the window out and send the SAME frame again.
    * :data:`~.gfs_relay_transport.RELAY_STATUS_TOO_LARGE` — permanent.
      The frame does not fit and never will; retrying burns the outbox
      budget to re-derive the same arithmetic.
    * anything else — the ordinary transient failure (relay unreachable,
      malformed seal, no connection server), which keeps retrying.
    """
    if status == RELAY_STATUS_THROTTLED:
        return DELIVERY_ERROR_RELAY_THROTTLED
    if status == RELAY_STATUS_TOO_LARGE:
        return DELIVERY_ERROR_RELAY_TOO_LARGE
    return "gfs_relay_failed"


@dataclass(slots=True, frozen=True)
class _TransportSendResult:
    """What :meth:`FederationTransport.send` returns to the caller."""

    ok: bool
    via: str  # "rtc" | "https" | "gfs_relay"
    status_code: int | None = None
    error: str | None = None


class FederationTransport:
    """Route outbound federation envelopes over RTC when possible.

    Wiring: construct with the instance's own id, a HTTPS inbox transport,
    and a callback used to dispatch the three ``FEDERATION_RTC_*``
    signalling events through :class:`FederationService.send_event`
    (which is the same signed HTTPS-inbox path used for everything else).
    """

    __slots__ = (
        "_app_inbound_handler",
        "_bus",
        "_closing",
        "_gfs_relay",
        "_gfs_routes",
        "_https_inbox",
        "_ice_generation",
        "_ice_prime_timeout_s",
        "_ice_primed",
        "_ice_servers",
        "_inbound_handler",
        "_inbound_tasks",
        "_last_replace_at",
        "_last_retire_at",
        "_last_spent_rebuild_at",
        "_lock",
        "_mailbox_targets",
        "_media_inbound_handler",
        "_own_instance_id",
        "_peers",
        "_relay_rr",
        "_rtc_enabled",
        "_rtc_failure_count",
        "_rtc_jitter",
        "_rtc_retry_backoff_base_s",
        "_rtc_retry_backoff_max_s",
        "_rtc_suppressed_until",
        "_signaling_send",
        "_web_inbox",
        "_web_session",
    )

    def __init__(
        self,
        *,
        own_instance_id: str,
        https_inbox: HttpsInboxTransport,
        gfs_relay: GfsRelayTransport | None = None,
        gfs_routes: Callable[[str], Awaitable[list[str]]] | None = None,
        mailbox_targets: Callable[[str, str | None], Awaitable[MailboxTarget | None]]
        | None = None,
        signaling_send: Callable[
            [str, FederationEventType, dict], Awaitable[DeliveryResult]
        ],
        ice_servers: list[dict] | None = None,
        inbound_handler: Callable[[str, bytes], Awaitable[dict]] | None = None,
        media_inbound_handler: _MediaInboundCallback | None = None,
        app_inbound_handler: _AppInboundCallback | None = None,
        bus: EventBus | None = None,
        rtc_retry_backoff_base_s: float = RTC_RETRY_BACKOFF_BASE_S,
        rtc_retry_backoff_max_s: float = RTC_RETRY_BACKOFF_MAX_S,
        ice_prime_timeout_s: float = ICE_PRIME_TIMEOUT_S,
        rng: Callable[[], float] | None = None,
        rtc_enabled: bool = True,
    ) -> None:
        self._own_instance_id = own_instance_id
        self._https_inbox = https_inbox
        #: ``[federation] webrtc`` (owner 2026-11-28, decision D). ``False``
        #: — an operator behind a network that blocks WebRTC, or the
        #: federation demo's fallback steps: never dial, never answer an
        #: OFFER, never park an ICE candidate. Every envelope and media
        #: chunk then goes over the HTTPS inbox or the GFS relay.
        self._rtc_enabled = rtc_enabled
        #: Owner 2026-11-28 (decision C): POSTs to a web address a household
        #: met through a GFS announced go through their own client, whose
        #: resolver refuses any non-public address at every connection.
        self._web_session = WebAddressSession()
        self._web_inbox = HttpsInboxTransport(
            self._web_session.get, timeout_s=WEB_ADDRESS_TIMEOUT_S
        )
        #: instance → monotonic time an OFFER last replaced its open link
        #: (N1): at most one per rebuild floor.
        self._last_replace_at: dict[str, float] = {}
        #: Third transport tier — the connection-server envelope relay,
        #: the ONLY way to reach a household seated from an invite link
        #: (:data:`InstanceSource.SPACE_SESSION`): that pair deliberately
        #: never exchanged an address, so there is nothing for RTC to
        #: signal towards and nothing for the HTTPS inbox to POST to. Also
        #: the last-resort fallback for a paired peer that opted in
        #: (``RemoteInstance.gfs_relay``), over its confirmed routes.
        #: ``None`` in tests and in builds with no connection server.
        self._gfs_relay = gfs_relay
        #: ``instance_id`` → the connection-server base URLs of that paired
        #: peer's confirmed relay routes (our own active connections only).
        #: Read per send, so a route confirmed or expired a moment ago is
        #: honoured at once. ``None`` disables the relay fallback for
        #: paired peers (tests, builds with no connection server).
        self._gfs_routes = gfs_routes
        #: v_89 — ``(instance_id, space_id | None)`` → the household's GFS
        #: mailbox as its member card for that space names it, or ``None``. Asked per relay send to a ``space_session`` seat; a
        #: target is used only when our connection to its GFS proved
        #: ``envelope_mailbox`` (:meth:`_mailbox_target`). ``None`` → every
        #: relay send stays instance-addressed (tests, older wiring).
        self._mailbox_targets = mailbox_targets
        #: ``instance_id`` → next route index for the round-robin over
        #: that peer's routes. In memory only: a restart starts at the
        #: first route again, which is harmless.
        self._relay_rr: dict[str, int] = {}
        self._signaling_send = signaling_send
        self._ice_servers = ice_servers or []
        self._peers: dict[str, _RtcPeer] = {}
        self._lock = asyncio.Lock()
        # Callback for inbound DataChannel frames → §24.11 pipeline.
        # Signature: ``async (instance_id, raw_body) -> dict``.
        # Attached by FederationService after construction.
        self._inbound_handler = inbound_handler
        # Callback for inbound binary media frames on ``fed-media-v1`` →
        # §24.11 pipeline + per-chunk decrypt. Signature:
        # ``async (instance_id, header_bytes, payload_bytes) -> None``.
        self._media_inbound_handler = media_inbound_handler
        # Callback for inbound binary app frames on ``fed-app-v1`` →
        # §24.11 pipeline + app-message decrypt. Signature:
        # ``async (instance_id, header_bytes, payload_bytes) -> None``.
        self._app_inbound_handler = app_inbound_handler
        self._bus = bus
        #: ``instance_id`` → monotonic-time UNTIL we'll attempt
        #: another RTC handshake to that peer. Set when a peer's
        #: PeerConnection transitions to FAILED (e.g. ICE pair-checks
        #: never succeed — typical real-world failure when neither
        #: side has TURN and they're both behind symmetric NAT).
        #: Without this, every ``send()`` would rebuild the handshake
        #: immediately after the failed one was evicted, hammering
        #: the failing path on every outbound envelope. The window
        #: grows geometrically with the peer's consecutive-failure
        #: count — see :data:`RTC_RETRY_BACKOFF_BASE_S` — so a
        #: transient failure costs a minute while a peer that is
        #: genuinely unreachable settles at the 6 h ceiling.
        self._rtc_suppressed_until: dict[str, float] = {}
        #: ``instance_id`` → consecutive FAILED PeerConnections, the
        #: exponent driving the backoff above. Cleared on a successful
        #: channel open (:meth:`_on_peer_open`) and on any ICE-server
        #: push (:meth:`set_ice_servers`).
        self._rtc_failure_count: dict[str, int] = {}
        self._rtc_retry_backoff_base_s = rtc_retry_backoff_base_s
        self._rtc_retry_backoff_max_s = rtc_retry_backoff_max_s
        # ``rng`` is injectable for deterministic tests, mirroring
        # ``OutboxProcessor``. Default uses ``random.random`` — uniform
        # in [0, 1).
        self._rtc_jitter = rng or random.random
        #: Bumped by :meth:`set_ice_servers` whenever the effective
        #: ICE-server list actually changes. Every ``_RtcPeer`` records
        #: the value it was built under, so peers stuck on an older list
        #: are identifiable (and rebuildable) after the fact.
        self._ice_generation = 0
        #: Released by :meth:`mark_ice_primed` once the platform has
        #: pushed (or declined to push) an ICE-server list. The first
        #: outbound handshake waits on it — see
        #: :data:`ICE_PRIME_TIMEOUT_S`.
        self._ice_primed = asyncio.Event()
        self._ice_prime_timeout_s = ice_prime_timeout_s
        #: ``instance_id`` → monotonic time of its last retirement, the
        #: rate FLOOR for :meth:`send`'s retire-and-rebuild — see
        #: :meth:`_retire_rate_limited`. Pruned by :meth:`_on_peer_open`.
        self._last_retire_at: dict[str, float] = {}
        #: ``instance_id`` → monotonic time a spent peer was last replaced
        #: for an inbound OFFER / ICE (:meth:`_answering_peer`). Same
        #: floor as :attr:`_last_retire_at`, but NOT pruned on open: the
        #: loop it caps (open → remote closes → re-OFFER) opens every time.
        self._last_spent_rebuild_at: dict[str, float] = {}
        #: Inbound DataChannel handlers in flight. They run as their own
        #: tasks and the receive loop waits for their turn, not for them
        #: (:meth:`_inbound_factory`, :mod:`.inbound_turn`), so this set is
        #: what holds them and lets :meth:`close_all` cancel and await them.
        #: Also the candidates :meth:`on_rtc_ice` parked off its caller.
        self._inbound_tasks: set[asyncio.Task] = set()
        #: Set once by :meth:`close_all`. Checked by
        #: :meth:`_ensure_handshake` so a ``send()`` parked on the
        #: ICE-primed gate across ``on_cleanup`` cannot resume after
        #: shutdown and build a PeerConnection nobody will ever close.
        self._closing = False

    def _current_ice_servers(self) -> list[dict]:
        """Current ICE-server list, read at PeerConnection-construction
        time rather than snapshotted when the peer was created — so a
        peer built before ``set_ice_servers`` lands still gets TURN.
        """
        return self._ice_servers

    def set_ice_servers(self, servers: list[dict]) -> None:
        """Update the ICE-server list used for peer handshakes.

        Already-connected peers are left alone — their DataChannel is
        open, so it works and renegotiating it buys nothing. Peers that
        have NOT managed to connect are retired and rebuilt on their
        next :meth:`send`, which is what makes a late-arriving TURN list
        reach them: under haos the Cloudflare credentials land after
        ``HaIceServerSync`` has run, which can be well after the boot
        outbox drain already built those peers STUN-only. Before this,
        such a peer never connected for the lifetime of the process.

        EVERY call — changed list or not — clears all current
        ``_rtc_suppressed_until`` entries AND every peer's accumulated
        ``_rtc_failure_count``. Pushing an ICE-server list is the
        operator's "I changed something, try again" signal (e.g. they
        just deployed a TURN server), and it is the only lever in the
        codebase that clears a suppression early. Clearing the window
        without clearing the count would half-honour that signal: the
        next attempt would fire immediately but, if it failed, land
        straight back on a 6 h backoff instead of the 60 s base — the
        operator's fix would get one shot, then a six-hour silence.
        Gating either clear on a content change would mean a peer
        suppressed after a FAILED PC stays suppressed whenever HA
        returns byte-identical credentials — which is the common case,
        since ``HaIceServerSync`` re-applies the same list on its 24 h
        poll.

        Only the generation bump and the list store are gated on a real
        content change: HA re-pushes an equal-content list on every
        refresh, and bumping the generation for that would retire every
        unconnected peer on a timer for no benefit. Equality is on
        content (urls / username / credential), so a reordered or
        freshly-constructed but equal list still counts as unchanged.
        """
        # Any push — changed or not — means the list is now as good as
        # it is going to get, so release the first-handshake gate before
        # the unchanged-list early return below.
        self.mark_ice_primed()
        incoming = list(servers or [])
        if self._rtc_suppressed_until:
            log.info(
                "fed RTC: clearing %d suppressed peer(s) after ICE-server "
                "list push — next send will retry the handshake",
                len(self._rtc_suppressed_until),
            )
            self._rtc_suppressed_until.clear()
        self._rtc_failure_count.clear()
        if _ice_fingerprint(incoming) == _ice_fingerprint(self._ice_servers):
            log.debug(
                "fed RTC: ICE-server list unchanged (%d entr(ies)) — "
                "keeping generation %d",
                len(incoming),
                self._ice_generation,
            )
            return
        self._ice_servers = incoming
        self._ice_generation += 1
        log.info(
            "fed RTC: ICE-server list updated (%d entr(ies)); generation "
            "is now %d — unconnected peers rebuild on their next send",
            len(incoming),
            self._ice_generation,
        )

    def mark_ice_primed(self) -> None:
        """Release the first-handshake ICE gate.

        Idempotent and safe to call before or after any handshake:
        setting an already-set :class:`asyncio.Event` is a no-op and the
        event is never cleared again. Called by :meth:`set_ice_servers`
        on every push, and directly by a platform that knows no list is
        coming (so it need not pay :data:`ICE_PRIME_TIMEOUT_S`).
        """
        self._ice_primed.set()

    # ─── Outbound ─────────────────────────────────────────────────────────

    async def send(
        self,
        *,
        instance: RemoteInstance,
        envelope_dict: dict,
    ) -> _TransportSendResult:
        """Deliver ``envelope_dict`` to *instance* over the best tier.

        * A household seated from an invite link rides the relay only
          (:meth:`send_via_gfs_relay`).
        * Every other peer: RTC DataChannel first, then the HTTPS inbox,
          then — only for a peer we opted into the relay with
          (``RemoteInstance.gfs_relay``) and only when the inbox was not
          reached or there is no inbox URL — the connection-server relay
          over its confirmed routes.
        * An event in :data:`OFF_CHANNEL_EVENT_TYPES` skips the
          DataChannel even when it is open: one that needs a receipt (its
          ``ok`` must be the peer's, not our own buffer's), and the RTC
          signalling, which never rides the link it sets up.

        The envelope is unchanged across transports — the signature and
        AES-256-GCM payload are already baked in.
        """
        if instance.source is InstanceSource.SPACE_SESSION:
            # Owner 2026-11-28: households met through a GFS may hold a
            # direct link, opened on demand (:meth:`open_link`) — used while
            # it is up; never dialled from here, the relay stays the path.
            peer = self._peers.get(instance.id)
            if (
                peer is not None
                and peer.is_ready
                and envelope_dict.get("event_type") not in OFF_CHANNEL_EVENT_TYPES
            ):
                try:
                    if await peer.send(envelope_dict):
                        return _TransportSendResult(ok=True, via="rtc")
                except Exception:
                    log.debug(
                        "fed RTC send to seat %s failed — the GFS relay",
                        instance.id,
                        exc_info=True,
                    )
            return await self.send_via_gfs_relay(
                instance=instance,
                envelope_dict=envelope_dict,
            )

        peer = self._peers.get(instance.id)
        if (
            peer is not None
            and peer.is_ready
            and envelope_dict.get("event_type") not in OFF_CHANNEL_EVENT_TYPES
        ):
            try:
                sent = await peer.send(envelope_dict)
            except Exception as exc:
                log.warning(
                    "fed RTC send to %s raised (%s) — falling back to HTTPS inbox",
                    instance.id,
                    exc,
                    exc_info=True,
                )
                sent = False
            if sent:
                return _TransportSendResult(ok=True, via="rtc")
            log.debug(
                "fed RTC send to %s not ready — falling back to HTTPS inbox",
                instance.id,
            )

        # A peer whose PeerConnection was built under a stale ICE-server
        # list (typically before the TURN credentials landed) is retired
        # here so the ``peer is None`` branch below rebuilds it and the
        # fresh PeerConnection picks up TURN. Deliberately lazy rather
        # than eager from :meth:`set_ice_servers`: that method is sync
        # (called from ``FederationService.set_ice_servers`` and admin
        # routes), so spawning a rebuild task there would need a
        # strong-ref slot. Doing it here reuses the one existing rebuild
        # seam, and the outbox's 5 s poll fires it within seconds for
        # exactly the peers that have traffic. The rebuilt peer carries
        # the current generation, so the predicate is immediately false
        # — no rebuild loop.
        #
        # Accepted residual risk: retiring a peer with an OFFER already
        # in flight means the remote's ANSWER to that *previous* offer
        # can land after the replacement peer has sent its own offer.
        # The per-peer guards (``_expected_answer_from``, the
        # HAVE_LOCAL_OFFER signaling-state check) cannot tell two
        # successive offers from the same side apart, so the replacement
        # may apply the stale answer, go STABLE, reject the real answer
        # and end in FAILED. Distinguishing them needs a handshake nonce
        # on the wire — a protocol change requiring a ``proto_version``
        # bump. Accepted because the post-failure suppression is now
        # graduated from 60 s rather than flat at 24 h, so the FIRST
        # poisoned rebuild costs a minute, not a day.
        if peer is not None and peer.needs_rehandshake(self._ice_generation):
            if self._retire_rate_limited(instance.id):
                # Floor hit: leave the peer exactly where it is and fall
                # through to HTTPS. Deliberately NOT a suppression —
                # nothing failed, we simply decline to mint another
                # PeerConnection this soon.
                log.debug(
                    "fed RTC peer %s wants a rebuild but was retired less "
                    "than %.0f s ago — using the HTTPS inbox this time",
                    instance.id,
                    self._rtc_retry_backoff_base_s,
                )
            else:
                await self._retire_peer(instance.id, peer)
                peer = None

        # Kick off (or re-kick) the handshake lazily on first use.
        # The ``_rtc_suppressed_until`` gate skips the rebuild for the
        # peer's current graduated backoff window after a FAILED PC — see
        # :meth:`_evict_peer`. Without it, every outbound envelope
        # rebuilds the handshake and re-fails, hammering the failing
        # path indefinitely.
        #
        # Also for a peer with no inbox URL: its OFFER travels through
        # ``send_event`` like any envelope, so with a relay route it rides
        # the connection server and a DataChannel can still come up.
        if peer is None and not self._rtc_suppressed(instance.id):
            await self._ensure_handshake(instance.id)

        if not instance.remote_inbox_url:
            # Nothing to POST to — never a POST at the empty string. The
            # relay is the only remaining tier, and only with our opt-in.
            if instance.gfs_relay:
                relayed = await self._send_over_routes(instance, envelope_dict)
                if relayed is not None:
                    return relayed
            log.info(
                "fed send to %s: no DataChannel, no inbox URL and no relay "
                "route — queued until one exists",
                instance.id,
            )
            return _TransportSendResult(
                ok=False,
                via="https",
                error=TRANSPORT_ERROR_NO_ROUTE,
            )

        ok, status = await self._https_inbox.send(
            instance=instance,
            envelope_dict=envelope_dict,
        )
        if not ok and instance.gfs_relay and https_failure_is_relayable(status):
            # Last-resort tier for a paired peer that opted in: the inbox
            # did not answer, so try our confirmed relay routes before
            # queueing the envelope for the outbox. Only an ACCEPTANCE is
            # returned: a relay failure here (too large, throttled, down)
            # must not replace the HTTPS outcome — the inbox may come back,
            # so the caller still marks the peer unreachable and queues the
            # envelope for retry exactly as without the relay tier.
            # Too-large is permanent only where the relay is the sole tier.
            relayed = await self._send_over_routes(instance, envelope_dict)
            if relayed is not None and relayed.ok:
                return relayed
        return _TransportSendResult(
            ok=ok,
            via="https",
            status_code=status,
            error=None if ok else "https_inbox_failed",
        )

    async def send_via_gfs_relay(
        self,
        *,
        instance: RemoteInstance,
        envelope_dict: dict,
    ) -> _TransportSendResult:
        """Deliver ``envelope_dict`` through the connection-server relay only.

        The one relay selection point, shared by :meth:`send` and the
        outbox redelivery:

        * a household seated from an invite link
          (:data:`InstanceSource.SPACE_SESSION`) goes to the server that
          introduced the pair (``relay_via``) — its only transport;
        * a paired peer goes round-robin over its confirmed routes, and
          only when we opted into the relay with it
          (``RemoteInstance.gfs_relay``).

        Never raises; ``via`` is always ``"gfs_relay"``.
        """
        if instance.source is InstanceSource.SPACE_SESSION:
            # A household seated from an invite link has no address AT
            # ALL, by design (§D2b): ``remote_inbox_url`` is empty and no
            # RTC signalling can reach it, because signalling itself
            # travels over the peer relationship this pair does not have.
            # It rides the connection-server relay or it goes nowhere —
            # never a fall-through to an HTTPS POST at the empty string.
            if self._gfs_relay is None:
                log.warning(
                    "fed send to %s needs the connection-server relay, "
                    "which is not wired on this host",
                    instance.id,
                )
                return _TransportSendResult(
                    ok=False,
                    via="gfs_relay",
                    error="gfs_relay_unavailable",
                )
            target = (
                None
                if _space_event_without_space(envelope_dict)
                else await self._mailbox_target(
                    instance, envelope_dict.get("space_id"), media=False
                )
            )
            if target is not None:
                # v_89 — addressed to the household's GFS mailbox: the GFS
                # sees the mailbox id, never ``instance.id``.
                ok, status = await self._gfs_relay.send_mailbox(
                    instance=instance, target=target, envelope_dict=envelope_dict
                )
                return _TransportSendResult(
                    ok=ok,
                    via="gfs_relay",
                    status_code=status,
                    error=None if ok else _relay_failure_reason(status),
                )
            if not instance.relay_via:
                # A member seated from the host's directory (v_89) and no
                # mailbox to reach it at: never the instance-addressed relay
                # (it would show the GFS two households that never met
                # there) — the caller goes through the host instead.
                return _TransportSendResult(
                    ok=False, via="gfs_relay", error=TRANSPORT_ERROR_NO_MAILBOX
                )
            ok, status = await self._gfs_relay.send(
                instance=instance,
                envelope_dict=envelope_dict,
            )
            return _TransportSendResult(
                ok=ok,
                via="gfs_relay",
                status_code=status,
                error=None if ok else _relay_failure_reason(status),
            )
        if not instance.gfs_relay:
            return _TransportSendResult(
                ok=False,
                via="gfs_relay",
                error=TRANSPORT_ERROR_GFS_RELAY_NOT_ENABLED,
            )
        relayed = await self._send_over_routes(instance, envelope_dict)
        if relayed is not None:
            return relayed
        return _TransportSendResult(
            ok=False,
            via="gfs_relay",
            error=TRANSPORT_ERROR_NO_ROUTE,
        )

    async def mailbox_reachable(
        self, instance: RemoteInstance, space_id: str | None
    ) -> bool:
        """Whether an envelope of *space_id* to *instance* would go to its
        GFS mailbox (v_89) — the host-hop decision for a directory seat."""
        return await self._mailbox_target(instance, space_id, media=False) is not None

    # ── v_91: one upload for many mailboxes ──────────────────────────────

    async def multi_mailbox_target(
        self,
        instance: RemoteInstance,
        space_id: str,
        *,
        caps: dict[str, int] | None = None,
    ) -> MailboxTarget | None:
        """*instance*'s GFS mailbox for *space_id* when a multi-recipient
        upload can reach it (v_90): a :data:`InstanceSource.SPACE_SESSION`
        seat whose mailbox sits on a GFS that proved ``envelope_mailbox`` and
        ``envelope_multi`` — a GFS of ours, or one on *space_id*'s
        owner-signed list (v_91 to listed GFSs). ``None`` → the caller sends
        to it per recipient. *caps*, when given, caches
        :meth:`multi_capacity` by :func:`multi_caps_key` (GFS + space) across
        the calls of one pass (one broadcast, one outbox drain), so each GFS
        is probed once per space. Never raises."""
        if instance.source is not InstanceSource.SPACE_SESSION:
            return None
        target = await self._mailbox_target(instance, space_id, media=False)
        if target is None:
            return None
        key = multi_caps_key(target)
        cap = caps.get(key) if caps is not None else None
        if cap is None:
            cap = await self.multi_capacity(target.gfs_url, space_id=target.space_id)
            if caps is not None:
                caps[key] = cap
        return target if cap >= 1 else None

    async def multi_capacity(self, gfs_url: str, *, space_id: str | None = None) -> int:
        """Most mailbox ids one upload to the GFS at *gfs_url* may name;
        ``0`` when neither a connection of ours there nor the entry for it on
        *space_id*'s signed list proved ``envelope_multi``."""
        if self._gfs_relay is None:
            return 0
        return await self._gfs_relay.multi_capacity(gfs_url, space_id=space_id)

    async def send_multi_mailbox(
        self, *, to: list[tuple[MailboxTarget, dict]], body: dict
    ) -> tuple[bool, int | None, float | None]:
        """Hand ONE multi-recipient frame — *body* plus one key wrap per
        target in *to* (all on one GFS) — to the relay: ``(ok, status,
        retry_after_s)``. Same never-raise contract as the relay's
        ``send``."""
        if self._gfs_relay is None:
            return False, None, None
        return await self._gfs_relay.send_multi_mailbox(to=to, body=body)

    async def send_via_gfs_url(
        self,
        *,
        instance: RemoteInstance,
        envelope_dict: dict,
        gfs_url: str,
    ) -> _TransportSendResult:
        """Deliver ``envelope_dict`` to a paired peer through ONE named
        connection server — no route lookup, no round-robin, no fallback.

        Only for shared-GFS route discovery
        (:mod:`socialhome.services.gfs_route_discovery_service`): a probe
        must travel through exactly the server it tests, and its ack back
        through exactly the server the probe arrived on. ``gfs_url`` is the
        base URL of one of THIS household's own connections; the relay
        sender refuses any other. The same opt-in rule as every relayed
        send: a paired peer we did not opt into the relay with gets
        nothing, and a link-joined household never takes this path.

        Never raises; ``via`` is always ``"gfs_relay"``.
        """
        if instance.source is InstanceSource.SPACE_SESSION or not instance.gfs_relay:
            return _TransportSendResult(
                ok=False,
                via="gfs_relay",
                error=TRANSPORT_ERROR_GFS_RELAY_NOT_ENABLED,
            )
        if self._gfs_relay is None or not gfs_url:
            return _TransportSendResult(
                ok=False,
                via="gfs_relay",
                error="gfs_relay_unavailable",
            )
        ok, status = await self._gfs_relay.send(
            instance=instance,
            envelope_dict=envelope_dict,
            gfs_url=gfs_url,
        )
        return _TransportSendResult(
            ok=ok,
            via="gfs_relay",
            status_code=status,
            error=None if ok else _relay_failure_reason(status),
        )

    async def _send_over_routes(
        self,
        instance: RemoteInstance,
        envelope_dict: dict,
    ) -> _TransportSendResult | None:
        """Round-robin one envelope over a paired peer's relay routes.

        ``None`` when there is nothing to try (no relay tier, no resolver,
        no confirmed route) so the caller keeps its own failure. Otherwise
        each route is tried at most once, starting at the peer's rotating
        index, and the first acceptance wins:

        * :data:`RELAY_STATUS_TOO_LARGE` stops at once — the frame is over
          the body cap on every server, so another route is a wasted seal;
        * :data:`RELAY_STATUS_THROTTLED` moves on (the window is per
          server), and is what the caller sees if no later route accepts,
          so the send stays *waitable* rather than failed;
        * anything else moves on and ends as a plain transient failure.
        """
        if self._gfs_relay is None or self._gfs_routes is None:
            return None
        try:
            urls = await self._gfs_routes(instance.id)
        except Exception:
            log.warning(
                "fed relay: could not resolve relay routes for %s",
                instance.id,
                exc_info=True,
            )
            return None
        if not urls:
            return None
        start = self._relay_rr.get(instance.id, 0) % len(urls)
        self._relay_rr[instance.id] = (start + 1) % len(urls)
        throttled = False
        for offset in range(len(urls)):
            url = urls[(start + offset) % len(urls)]
            ok, status = await self._gfs_relay.send(
                instance=instance,
                envelope_dict=envelope_dict,
                gfs_url=url,
            )
            if ok:
                return _TransportSendResult(
                    ok=True, via="gfs_relay", status_code=status
                )
            if status == RELAY_STATUS_TOO_LARGE:
                return _TransportSendResult(
                    ok=False,
                    via="gfs_relay",
                    status_code=status,
                    error=_relay_failure_reason(status),
                )
            throttled = throttled or status == RELAY_STATUS_THROTTLED
        status = RELAY_STATUS_THROTTLED if throttled else None
        return _TransportSendResult(
            ok=False,
            via="gfs_relay",
            status_code=status,
            error=_relay_failure_reason(status),
        )

    async def send_media(
        self,
        *,
        instance: RemoteInstance,
        header_dict: dict,
        payload_bytes: bytes,
    ) -> bool:
        """Deliver one binary media frame over ``fed-media-v1``.

        ``header_dict`` is the signed federation envelope (serialised to
        JSON verbatim so the receiver re-validates the exact signed
        bytes); ``payload_bytes`` is the AES-256-GCM-encrypted chunk.

        Returns ``True`` only when the media channel was open and the
        frame was queued. Returns ``False`` for every other case (no
        peer, channel not yet negotiated, over HWM, send error) — the
        caller (:meth:`FederationService.send_media_chunk`) then falls
        back to the JSON media path, which also kicks the RTC handshake
        for next time. This method never initiates the handshake itself:
        media is opportunistic over an already-open channel.
        """
        peer = self._peers.get(instance.id)
        if peer is None or not peer.is_media_ready:
            return False
        try:
            return await peer.send_media(nbjson.dumps(header_dict), payload_bytes)
        except Exception as exc:  # noqa: BLE001 — defensive: any RTC error → fallback
            log.warning(
                "fed RTC media send to %s raised (%s) — falling back to JSON",
                instance.id,
                exc,
            )
            return False

    async def send_media_https(
        self,
        *,
        instance: RemoteInstance,
        header_dict: dict,
        payload_bytes: bytes,
        web_address: str | None = None,
    ) -> MediaPostResult:
        """Deliver one binary media body to the peer's inbox URL over HTTPS
        (proto v_81) — the frame :meth:`send_media` puts on the channel (the
        signed header JSON verbatim + the sealed chunk) behind the body
        magic and suite byte.

        ``ok`` only on a 2xx. Anything else (peer away, 429, refused) is not
        ok and :meth:`FederationService.send_media_chunk` sends the JSON
        chunk instead, which the outbox redelivers; the status feeds its
        per-peer backoff. A body over the receiver's cap is never sent and
        reads as the 413 it would get.

        Like :meth:`send`, a peer with no PeerConnection gets the lazy
        handshake kicked (within its backoff), so media-only traffic still
        brings up ``fed-media-v1`` for the next chunks.

        *web_address* (decision C): the address a household met through a
        GFS announced for itself — checked again here and POSTed through
        the guarded client (public addresses only, at every connection);
        no handshake is kicked for it (a seat's link is opened only through
        its gate, ``FederationService.open_direct_link``)."""
        body = encode_media_body(header_dict, payload_bytes)
        if len(body) > media_framing.HTTPS_MEDIA_MAX_BODY_BYTES:
            return MediaPostResult(ok=False, status_code=413)
        if web_address is not None:
            try:
                check_web_address(web_address)
            except ValueError:
                return MediaPostResult(ok=False, status_code=None)
            return await self._web_inbox.send_media(
                instance=replace(instance, remote_inbox_url=web_address),
                body=body,
                want_receipt=True,
            )
        if self._peers.get(instance.id) is None and not self._rtc_suppressed(
            instance.id
        ):
            await self._ensure_handshake(instance.id)
        return await self._https_inbox.send_media(instance=instance, body=body)

    async def send_web_probe(
        self,
        *,
        instance: RemoteInstance,
        envelope_dict: dict,
        web_address: str,
    ) -> MediaPostResult:
        """POST the probe envelope that proves *web_address* (round 6) —
        checked again here and through the guarded client, like
        :meth:`send_media_https`; no handshake is kicked."""
        try:
            check_web_address(web_address)
        except ValueError:
            return MediaPostResult(ok=False, status_code=None)
        return await self._web_inbox.send_probe(
            instance=replace(instance, remote_inbox_url=web_address),
            envelope_dict=envelope_dict,
        )

    async def relay_media_ready(self, instance: RemoteInstance) -> bool:
        """Whether a binary media frame can reach *instance* through its GFS
        relay (v_87): a relay tier is wired and the row's ``relay_via``
        server proved ``envelope_media``. The peer's version is the
        caller's check."""
        if self._gfs_relay is None:
            return False
        return await self._gfs_relay.media_ready(instance)

    async def send_media_relay(
        self,
        *,
        instance: RemoteInstance,
        header_dict: dict,
        payload_bytes: bytes,
    ) -> tuple[bool, int | None]:
        """Deliver one binary media body through the GFS relay (v_87): the
        exact body :meth:`send_media_https` POSTs to an inbox, sealed to the
        peer and handed to its relay as a ``\\x00SHR`` frame. Never raises;
        the status follows :meth:`GfsRelayTransport.send`."""
        if self._gfs_relay is None:
            return False, None
        media_body = encode_media_body(header_dict, payload_bytes)
        if (
            instance.source is InstanceSource.SPACE_SESSION
            # As for a JSON envelope: a space event that names no space
            # never rides a mailbox (the receiver refuses one there).
            and not _space_event_without_space(header_dict)
        ):
            target = await self._mailbox_target(
                instance, header_dict.get("space_id"), media=True
            )
            if target is not None:
                return await self._gfs_relay.send_media_mailbox(
                    instance=instance, target=target, media_body=media_body
                )
        return await self._gfs_relay.send_media(
            instance=instance,
            media_body=media_body,
        )

    async def relay_frame_ready(
        self, instance: RemoteInstance, *, event_type: str, space_id: str | None
    ) -> bool:
        """Whether an *event_type* event of *space_id* too large for a JSON
        relay envelope can go to *instance* as one binary relay frame
        (v_87): a household reached only through a GFS, whose mailbox sits
        on a GFS of ours that proved ``envelope_media`` — or, with no
        mailbox for it, whose own relay (``relay_via``) did. The same
        choice :meth:`send_media_relay` makes. The peer's version is the
        caller's check. Never raises."""
        if (
            self._gfs_relay is None
            or instance.source is not InstanceSource.SPACE_SESSION
        ):
            return False
        routing = {"event_type": event_type, "space_id": space_id}
        if (
            not _space_event_without_space(routing)
            and await self._mailbox_target(instance, space_id, media=True) is not None
        ):
            return True
        return await self._gfs_relay.media_ready(instance)

    async def send_event_frame(
        self,
        *,
        instance: RemoteInstance,
        header_dict: dict,
        payload_bytes: bytes,
    ) -> _TransportSendResult:
        """Deliver one event as a binary relay frame (v_87): the frame of
        :meth:`send_media_relay`, its bytes the event's sealed payload.
        The result reads like :meth:`send_via_gfs_relay`'s — ``ok`` is the
        relay's acceptance; too large is permanent, throttled waitable."""
        ok, status = await self.send_media_relay(
            instance=instance, header_dict=header_dict, payload_bytes=payload_bytes
        )
        return _TransportSendResult(
            ok=ok,
            via="gfs_relay",
            status_code=status,
            error=None if ok else _relay_failure_reason(status),
        )

    async def _mailbox_target(
        self, instance: RemoteInstance, space_id: object, *, media: bool
    ) -> MailboxTarget | None:
        """The mailbox an envelope of *space_id* (``None`` = space-less: any
        shared space's) goes to for *instance* (v_89), or ``None`` — no
        resolver, no card with a mailbox, or a GFS of ours that did not
        prove ``envelope_mailbox`` (and ``envelope_media`` for *media*).
        ``None`` means the instance-addressed relay for a seat with a
        ``relay_via``, nothing for a directory seat. Never raises."""
        if self._mailbox_targets is None or self._gfs_relay is None:
            return None
        space = space_id if isinstance(space_id, str) and space_id else None
        try:
            target = await self._mailbox_targets(instance.id, space)
        except Exception:
            log.warning("fed send: mailbox lookup failed", exc_info=True)
            return None
        if target is None:
            return None
        if not await self._gfs_relay.mailbox_ready(target, media=media):
            return None
        return target

    async def open_link(self, instance_id: str) -> None:
        """Start a direct link to *instance_id* now (owner 2026-11-28: on
        demand, also to a household met through a GFS — its signalling then
        travels sealed through the GFS relay like any of its events — and,
        v_98, to a member household we hold no row for, signalled as routed
        inners over the mesh). A link already there, or one suppressed after
        a failure, is left alone; whether it comes up is
        :meth:`is_media_ready`. Keyed by the household's id alone: the
        registry never reads a row."""
        if self._rtc_suppressed(instance_id):
            return
        peer = self._peers.get(instance_id)
        if peer is not None:
            # Fable A5: a link the other side closed is dialled again
            # (at most once per backoff floor), never waited on.
            if not peer.is_spent or self._within_floor(
                self._last_spent_rebuild_at, instance_id
            ):
                return
            self._last_spent_rebuild_at[instance_id] = time.monotonic()
            async with self._lock:
                if self._peers.get(instance_id) is peer:
                    del self._peers[instance_id]
            peer.close()
        await self._ensure_handshake(instance_id)

    async def send_frame(self, instance_id: str, envelope_dict: dict) -> bool:
        """Push one JSON frame to *instance_id* over its open DataChannel,
        without a row (v_98: a one-hop ``SPACE_ROUTED`` envelope to a member
        household we hold no row for — the caller builds it). ``False``
        when no link is open or the frame did not go."""
        peer = self._peers.get(instance_id)
        if peer is None or not peer.is_ready:
            return False
        return await peer.send(envelope_dict)

    def has_peer(self, instance_id: str) -> bool:
        """Whether a PeerConnection to *instance_id* exists (up or coming)."""
        return instance_id in self._peers

    def is_media_ready(self, instance_id: str) -> bool:
        peer = self._peers.get(instance_id)
        return peer is not None and peer.is_media_ready

    async def wait_media_room(self, instance_id: str, *, timeout_s: float) -> bool:
        """Whether *instance_id*'s open media channel has room for a frame
        within *timeout_s* (:meth:`_RtcPeer.wait_media_room`); ``False``
        without one."""
        peer = self._peers.get(instance_id)
        if peer is None:
            return False
        return await peer.wait_media_room(timeout_s)

    def media_max_message_size(self, instance_id: str) -> int | None:
        """The negotiated message limit of *instance_id*'s open media
        channel — the smaller of both households' ``a=max-message-size``
        — or ``None`` when no media channel is open. Media chunks are sized
        to it (:mod:`socialhome.domain.media_chunking`)."""
        peer = self._peers.get(instance_id)
        if peer is None or not peer.is_media_ready or peer._media_channel is None:
            return None
        size = getattr(peer._media_channel, "max_message_size", None)
        return size if isinstance(size, int) and size > 0 else None

    async def send_app(
        self,
        *,
        instance: RemoteInstance,
        header_dict: dict,
        payload_bytes: bytes,
    ) -> bool:
        """Deliver one binary app frame over ``fed-app-v1``.

        ``header_dict`` is the signed federation envelope (serialised to
        JSON verbatim so the receiver re-validates the exact signed
        bytes); ``payload_bytes`` is the AES-256-GCM-sealed app message.

        Returns ``True`` only when the app channel was open and the
        frame was queued. Returns ``False`` for every other case (no
        peer, channel not yet negotiated, over HWM, send error) — the
        caller then falls back to the JSON app path. This method never
        initiates the handshake itself: app delivery is opportunistic
        over an already-open channel.
        """
        peer = self._peers.get(instance.id)
        if peer is None or not peer.is_app_ready:
            return False
        try:
            return await peer.send_app(nbjson.dumps(header_dict), payload_bytes)
        except Exception as exc:  # noqa: BLE001 — defensive: any RTC error → fallback
            log.warning(
                "fed RTC app send to %s raised (%s) — falling back to JSON",
                instance.id,
                exc,
            )
            return False

    def is_app_ready(self, instance_id: str) -> bool:
        peer = self._peers.get(instance_id)
        return peer is not None and peer.is_app_ready

    async def _ensure_handshake(self, instance_id: str) -> None:
        """Build a peer and start the offerer-side handshake.

        Gated on the ICE-server list being primed: see
        :data:`ICE_PRIME_TIMEOUT_S` for why the first offer waits, and
        why the wait is bounded.

        The wait is deliberately OUTSIDE ``self._lock`` — holding the
        registry lock for the whole timeout would block
        :meth:`on_rtc_offer`, :meth:`on_rtc_ice` and
        :meth:`_retire_peer` for every OTHER peer, turning a
        boot-ordering optimisation into a transport-wide stall.
        """
        if not self._ice_primed.is_set():
            try:
                await asyncio.wait_for(
                    self._ice_primed.wait(),
                    self._ice_prime_timeout_s,
                )
            except TimeoutError:
                # Latch: set the event so only the FIRST peer ever pays
                # the wait. A platform that never primes costs the bound
                # once per process, not once per peer. Safe only because
                # the ICE-generation / retire mechanism still carries a
                # later list to every peer that has not connected yet.
                log.warning(
                    "fed RTC: no ICE-server list after %.0fs — handshaking "
                    "with the current list and latching the gate open; a "
                    "later push still rebuilds unconnected peers via the "
                    "ICE generation bump",
                    self._ice_prime_timeout_s,
                )
                self._ice_primed.set()
        async with self._lock:
            # The gate above is awaited OUTSIDE the lock, so a
            # ``close_all()`` during ``on_cleanup`` can land while we are
            # parked on it. Resuming afterwards would insert a peer into
            # the dict ``close_all`` already drained, build a
            # PeerConnection and POST an OFFER during shutdown — and
            # nothing would ever close it.
            if self._closing:
                log.debug(
                    "fed RTC: transport closing — dropping the handshake "
                    "for %s instead of resurrecting it",
                    instance_id,
                )
                return
            if instance_id in self._peers:
                return
            peer = _RtcPeer(
                instance_id=instance_id,
                ice_provider=self._current_ice_servers,
                ice_generation=self._ice_generation,
                signaling=self._signaling_factory(instance_id),
                inbound=self._inbound_factory(instance_id),
                bus=self._bus,
                polite=self._own_instance_id > instance_id,
                on_failed=self._evict_peer,
                on_open=self._on_peer_open,
                media_inbound=self._media_inbound_handler,
                app_inbound=self._app_inbound_handler,
            )
            self._peers[instance_id] = peer
        # Release lock before the network call — the signalling round
        # trip should not block peer-registry lookups on other tasks.
        try:
            await peer.start_offer()
        except Exception as exc:
            log.warning(
                "fed RTC handshake start failed for %s: %s",
                instance_id,
                exc,
                exc_info=True,
            )
        # The lock is released across that await, so ``close_all()`` may
        # have run meanwhile. It closes whatever it finds in ``_peers``,
        # so this is belt-and-braces — but it is what makes leaking a
        # PeerConnection past shutdown impossible rather than merely
        # unlikely.
        if self._closing:
            async with self._lock:
                if self._peers.get(instance_id) is peer:
                    del self._peers[instance_id]
            peer.close()

    def _signaling_factory(
        self,
        instance_id: str,
    ) -> Callable[[FederationEventType, dict], Awaitable[bool]]:
        async def _signal(et: FederationEventType, payload: dict) -> bool:
            result = await self._signaling_send(instance_id, et, payload)
            return bool(getattr(result, "ok", True))

        return _signal

    def _inbound_factory(self, instance_id: str) -> _InboundCallback:
        #: This channel's handlers running on past their turn
        #: (:mod:`.inbound_turn`), at most ``MAX_YIELDED_INBOUND``.
        yielded: set[asyncio.Task] = set()

        async def _on_inbound(envelope: dict) -> None:
            # The handler runs as its own task, and the receive loop waits
            # for its TURN, not for the task: the turn ends when the
            # handler does, or earlier when it hands the turn back to wait
            # on the mesh (:func:`.inbound_turn.yield_inbound_turn`) — so a
            # reply on this channel is not stuck behind the handler waiting
            # for it. Closing the PeerConnection cancels the receive loop,
            # never the handler: the frame that closes it is typically the
            # peer's UNPAIR, whose handler ends the pairing
            # (:meth:`close_peer`) and must still run to the end. Tracked,
            # so no handler outlives :meth:`close_all` (on_cleanup, before
            # the database closes). Frames not yet read are dropped.
            turn = asyncio.Event()
            task = asyncio.create_task(
                _handle(envelope, turn), name=f"fed-rtc-inbound[{instance_id}]"
            )
            self._inbound_tasks.add(task)
            task.add_done_callback(self._inbound_tasks.discard)
            try:
                await turn.wait()
            except asyncio.CancelledError:
                # The receive loop is going away; the handler runs on and
                # nobody awaits it any more — its error is logged.
                task.add_done_callback(_log_unread)
                raise
            # ``_handle`` sets the turn as the last step of its ``finally``,
            # with no await after it: a handler that ended is already done
            # here, so ``done()`` tells "ended" from "yielded".
            if task.done():
                # Ended within its turn: errors reach the receive loop as
                # before.
                task.result()
                return
            if len(yielded) >= inbound_turn.MAX_YIELDED_INBOUND:
                # Enough of this channel's handlers already wait on the
                # mesh: this one keeps the channel to its end.
                try:
                    await asyncio.shield(task)
                except asyncio.CancelledError:
                    task.add_done_callback(_log_unread)
                    raise
                return
            yielded.add(task)
            task.add_done_callback(yielded.discard)
            task.add_done_callback(_log_unread)

        def _log_unread(task: asyncio.Task) -> None:
            if not task.cancelled() and task.exception() is not None:
                log.warning(
                    "fed RTC inbound from %s failed after its turn: %r",
                    instance_id,
                    task.exception(),
                    exc_info=task.exception(),
                )

        async def _handle(envelope: dict, turn: asyncio.Event) -> None:
            token = inbound_turn.hold_turn(turn)
            try:
                await _dispatch(envelope)
            finally:
                inbound_turn.release_turn(token)
                turn.set()

        async def _dispatch(envelope: dict) -> None:
            log.debug(
                "fed RTC frame received from %s (msg_id=%s, type=%s)",
                instance_id,
                envelope.get("msg_id"),
                envelope.get("event_type"),
            )
            # Feed inbound DataChannel frames through the same §24.11
            # validation pipeline the HTTPS-inbox path uses — but with the
            # instance resolved by instance_id (already known from the
            # peer connection) instead of inbox_id.
            if self._inbound_handler is not None:
                raw = nbjson.dumps(envelope)
                try:
                    await self._inbound_handler(instance_id, raw)
                except ValueError as exc:
                    # A frame from a peer we are unpairing or just unpaired
                    # was already logged by the pipeline step (see
                    # ``make_check_unpairing`` / ``make_lookup_instance_by_id``).
                    log.log(
                        logging.DEBUG
                        if isinstance(exc, LoggedRefusal)
                        else logging.WARNING,
                        "fed RTC inbound rejected from %s: %s",
                        instance_id,
                        exc,
                    )

        return _on_inbound

    # ─── Inbound signalling ──────────────────────────────────────────────

    async def on_rtc_offer(
        self,
        *,
        from_instance: str,
        payload: dict,
    ) -> None:
        """Handle a ``FEDERATION_RTC_OFFER`` from a paired peer.

        N1: an OFFER on a link that is OPEN replaces it (the other side
        restarted and dials again) at most once per rebuild floor — a
        stale OFFER still queued, a reordered glare OFFER or a flood can
        never keep tearing a live link down. An OFFER without an SDP is
        dropped first, so it never spends the floor (M7)."""
        sdp = str(payload.get("sdp") or "")
        if not sdp:
            return
        live = self._peers.get(from_instance)
        if live is not None and live.is_ready and not live.is_spent:
            if self._within_floor(self._last_replace_at, from_instance):
                log.info(
                    "fed RTC peer %s: an OFFER on a live link within %.0f s of "
                    "the last replacement — ignored",
                    from_instance,
                    self._rtc_retry_backoff_base_s,
                )
                return
            self._last_replace_at[from_instance] = time.monotonic()
        peer = await self._answering_peer(from_instance)
        if peer is None:
            return
        await peer.accept_offer(sdp=sdp, from_instance=from_instance)

    async def on_rtc_answer(
        self,
        *,
        from_instance: str,
        payload: dict,
    ) -> None:
        """Handle a ``FEDERATION_RTC_ANSWER`` (S-14 origin-guarded)."""
        peer = self._peers.get(from_instance)
        if peer is None:
            log.warning(
                "RTC answer from %s ignored — no pending peer",
                from_instance,
            )
            return
        sdp = str(payload.get("sdp") or "")
        if not sdp:
            return
        await peer.apply_answer(sdp=sdp, from_instance=from_instance)

    async def on_rtc_ice(
        self,
        *,
        from_instance: str,
        payload: dict,
    ) -> None:
        """Handle a trickled ``FEDERATION_RTC_ICE`` candidate.

        Creates a buffering :class:`_RtcPeer` stub if no peer exists
        yet for ``from_instance`` so an ICE envelope that overtook the
        ``FEDERATION_RTC_OFFER`` doesn't end up silently dropped (which
        previously stranded ICE with no remote candidates, expiring
        the connectivity timer and failing the DataChannel). The stub
        peer just queues candidates inside
        :meth:`_RtcPeer.add_ice_candidate`; ``on_rtc_offer`` reuses the
        same dict slot, builds the PeerConnection, and once
        ``set_remote_description`` lands the buffered candidates flush
        in :meth:`_RtcPeer.add_ice_candidate`. The §24.11 pipeline has
        already authenticated the sender by signature, so the stub
        peer can't be a DoS vector against unpaired instance_ids.

        Returns once the candidate is applied — or, when it has to wait
        for its description, as soon as it is parked (at most
        :data:`MAX_PARKED_ICE_CANDIDATES` per peer).
        """
        if self._closing:
            return
        peer = await self._answering_peer(from_instance)
        if peer is None:
            return
        if (
            peer.awaits_remote_description
            and peer.parked_candidates >= MAX_PARKED_ICE_CANDIDATES
        ):
            log.warning(
                "fed RTC: ICE candidate for %s dropped — %d already wait for "
                "its OFFER / ANSWER",
                from_instance,
                peer.parked_candidates,
            )
            return
        applying = peer.add_ice_candidate(
            candidate=str(payload.get("candidate") or ""),
            sdp_mid=str(payload.get("sdp_mid") or "0"),
        )
        if not peer.awaits_remote_description:
            await applying
            return
        # The candidate has to wait for its OFFER / ANSWER. It waits on a
        # task of its own, never on the caller: the caller is the inbox
        # request (or the DataChannel receive loop) that carried it, and
        # holding that for up to ``ICE_BUFFER_TIMEOUT_S`` blocks the very
        # description it waits for. The sender's POST times out after
        # 10 s, its outbox stalls our rows for the pass, and an OFFER
        # queued behind its candidates (the outbox orders by a jittered
        # retry time, not by send order) arrives 30 s late — just after
        # the candidates were dropped. That, not slow signalling, is what
        # made handshakes after an outage lose candidates and restart.
        task = asyncio.create_task(applying, name=f"fed-rtc-ice[{from_instance}]")
        self._inbound_tasks.add(task)
        peer.parked_candidates += 1
        task.add_done_callback(functools.partial(self._parked_candidate_done, peer))

    def _parked_candidate_done(self, peer: _RtcPeer, task: asyncio.Task) -> None:
        self._inbound_tasks.discard(task)
        peer.parked_candidates -= 1
        if not task.cancelled() and task.exception() is not None:
            log.warning("fed RTC: a parked ICE candidate failed: %r", task.exception())

    async def _answering_peer(self, from_instance: str) -> _RtcPeer | None:
        """The peer an inbound OFFER / ICE candidate from *from_instance*
        lands on: the registered one, or a fresh one when there is none or
        the registered one :attr:`~_RtcPeer.is_spent` (the remote closed it
        — e.g. after an unpair — and is now dialling again).

        Replacing a spent peer is capped at one per
        :attr:`_rtc_retry_backoff_base_s` (the :meth:`_retire_rate_limited`
        floor), so a remote that keeps opening, closing and re-offering
        cannot make us mint a PeerConnection per OFFER. Inside the floor
        this returns ``None`` and the caller drops the signal; the remote
        dials again later. With WebRTC off (``[federation] webrtc``) every
        signal is dropped."""
        if not self._rtc_enabled:
            return None
        async with self._lock:
            peer = self._peers.get(from_instance)
            if peer is not None and not peer.is_spent:
                return peer
            if peer is not None:
                if self._within_floor(self._last_spent_rebuild_at, from_instance):
                    log.debug(
                        "fed RTC peer %s re-dialled within %.0f s of its last "
                        "rebuild — dropping the signal",
                        from_instance,
                        self._rtc_retry_backoff_base_s,
                    )
                    return None
                self._last_spent_rebuild_at[from_instance] = time.monotonic()
                peer.close()
            peer = _RtcPeer(
                instance_id=from_instance,
                ice_provider=self._current_ice_servers,
                ice_generation=self._ice_generation,
                signaling=self._signaling_factory(from_instance),
                inbound=self._inbound_factory(from_instance),
                bus=self._bus,
                polite=self._own_instance_id > from_instance,
                on_failed=self._evict_peer,
                on_open=self._on_peer_open,
                media_inbound=self._media_inbound_handler,
                app_inbound=self._app_inbound_handler,
            )
            self._peers[from_instance] = peer
            return peer

    async def _evict_peer(self, instance_id: str, peer: _RtcPeer) -> None:
        """Drop a ``_RtcPeer`` after its underlying PC entered FAILED.

        Without this hook a failed PC stayed in ``_peers`` forever and
        every subsequent ``send()`` short-circuited to HTTPS fallback
        without trying to rebuild the channel. Removing the entry lets
        the next outbound envelope retry — but ALSO records a
        suppression timestamp so the rebuild is throttled. Otherwise
        every outbound envelope to a peer behind symmetric NAT would
        rebuild the handshake and re-fail, hammering the failing path
        on every send (the outbox polls every 5 s).

        The window grows geometrically with the peer's consecutive
        failure count — :data:`RTC_RETRY_BACKOFF_BASE_S` upwards, jittered
        and capped at :data:`RTC_RETRY_BACKOFF_MAX_S` — so a transient
        failure self-heals in about a minute while a genuinely
        unreachable peer costs at most a handful of attempts per day.
        The count is reset by :meth:`_on_peer_open` and by
        :meth:`set_ice_servers`.

        Identity-scoped like :meth:`_retire_peer`: it acts only while the
        registry still holds *peer*, the object whose PeerConnection
        failed. An old peer can fail after it left the registry — still
        draining its ``UNPAIR`` in :meth:`close_peer` while a re-pair
        registered a fresh one — and must not evict or suppress that new
        peer. Whoever removed it closes it.

        Bound to ``_RtcPeer(on_failed=...)`` at instantiation.
        """
        async with self._lock:
            if self._peers.get(instance_id) is not peer:
                return
            del self._peers[instance_id]
        failures = self._rtc_failure_count.get(instance_id, 0) + 1
        self._rtc_failure_count[instance_id] = failures
        delay = self._retry_delay(failures)
        self._rtc_suppressed_until[instance_id] = time.monotonic() + delay
        log.info(
            "fed RTC peer %s evicted after FAILED state (failure #%d); "
            "suppressing rebuild for ~%.0f s (push fresh ICE servers to "
            "override)",
            instance_id,
            failures,
            delay,
        )
        try:
            peer.close()
        except Exception as exc:  # noqa: BLE001 — defensive on shutdown path
            log.debug("fed RTC peer %s close after evict: %s", instance_id, exc)

    def _retry_delay(self, failures: int) -> float:
        """Jittered suppression window for the *failures*-th consecutive
        FAILED PeerConnection (1-based).

        ``BASE * FACTOR ** (failures - 1)``, clamped at
        :data:`RTC_RETRY_BACKOFF_MAX_S`, then scaled by a factor drawn
        uniformly from ``[1 - RTC_RETRY_JITTER, 1 + RTC_RETRY_JITTER]``
        so a household whose peers all failed together does not retry
        them in lockstep. The jitter source is injectable (``rng``) so
        tests are deterministic.
        """
        exponent = max(failures, 1) - 1
        nominal = min(
            self._rtc_retry_backoff_base_s * (RTC_RETRY_BACKOFF_FACTOR**exponent),
            self._rtc_retry_backoff_max_s,
        )
        # Convert the ``[0, 1)`` sample into ``[-1, 1]`` then scale by
        # RTC_RETRY_JITTER — same shape as ``OutboxProcessor._backoff``.
        signed = (self._rtc_jitter() * 2.0) - 1.0
        return max(0.0, nominal * (1.0 + signed * RTC_RETRY_JITTER))

    async def _on_peer_open(self, instance_id: str) -> None:
        """Forget *instance_id*'s failure history — its channel opened.

        Bound to ``_RtcPeer(on_open=...)``, fired on the exactly-once
        channel-open edge. A peer that eventually connects must start
        its NEXT failure from the 60 s base rather than from whatever
        ceiling its past failures had climbed to; otherwise one bad
        afternoon permanently pins a now-healthy peer at a 6 h backoff.

        Deliberately dict-mutation only — no ``close()``, no ``cancel()``,
        no lock. It is awaited inline from :meth:`_RtcPeer._drain_channel`,
        a pc-spawned task, so anything that tore the PeerConnection down
        would cancel its own caller, and taking ``self._lock`` here could
        deadlock against a :meth:`send` / :meth:`_ensure_handshake` that
        holds it while the handshake completes.
        """
        self._rtc_failure_count.pop(instance_id, None)
        self._rtc_suppressed_until.pop(instance_id, None)
        # A peer that connected carries no retire history worth keeping:
        # leaving the stamp would rate-limit its next genuine retirement
        # against a timestamp from a different era.
        self._last_retire_at.pop(instance_id, None)

    def _retire_rate_limited(self, instance_id: str) -> bool:
        """Whether *instance_id* was retired too recently to retire again.

        A rate FLOOR, not a backoff: it stamps nothing, suppresses
        nothing, and never inflates the failure exponent — a skipped
        retire just leaves the peer in place and lets the envelope go
        out over the HTTPS inbox.

        It exists because :meth:`_retire_peer` deliberately records no
        suppression (retirement is our decision, not evidence the peer
        is unreachable), and ``peer.close()`` on that path pre-empts the
        FAILED → :meth:`_evict_peer` route that would otherwise stamp
        one. A paired peer that trickles ICE candidates while its ANSWER
        never lands — a congested outbox, or a hostile-but-authenticated
        peer — therefore flips ``needs_rehandshake`` roughly every
        :data:`ICE_BUFFER_TIMEOUT_S`, and every ``send()`` in between
        would mint a fresh PeerConnection (ICE gathering plus a TURN
        allocation) and POST a new OFFER, indefinitely. The outbox polls
        every 5 s, so nothing else throttles it.

        :data:`RTC_RETRY_BACKOFF_BASE_S` is the floor: the real case (an
        ICE-server list finally landing, which bumps the generation
        once) still rebuilds immediately, while the pathological loop is
        capped at one rebuild per minute.
        """
        return self._within_floor(self._last_retire_at, instance_id)

    def _within_floor(self, stamps: dict[str, float], instance_id: str) -> bool:
        """Whether *instance_id*'s stamp in *stamps* is younger than the
        rebuild floor (:attr:`_rtc_retry_backoff_base_s`)."""
        last = stamps.get(instance_id)
        if last is None:
            return False
        return (time.monotonic() - last) < self._rtc_retry_backoff_base_s

    async def _retire_peer(self, instance_id: str, peer: _RtcPeer) -> None:
        """Drop *peer* — the exact object the caller decided to rebuild.

        Deliberately distinct from :meth:`_evict_peer`, which reacts to
        the peer's PeerConnection entering FAILED. Retirement is OUR
        decision (the ICE-server list moved on under a peer that never
        connected), not evidence that the peer is unreachable — so it
        must NOT stamp ``_rtc_suppressed_until`` and must NOT touch any
        failure counter. Doing either would block the very rebuild this
        retirement exists to trigger — and, worse, inflate the exponent
        so a later genuine failure starts hours deep — re-creating the
        outage where a haos peer stayed STUN-only forever.

        Identity-scoped on purpose: we pop only while the mapping still
        holds *this* object. Two concurrent :meth:`send` calls to the
        same instance (a live send overlapping an outbox redelivery)
        both capture peer P1 and both see ``needs_rehandshake`` — there
        is no await between the ``_peers.get()`` and the check, so the
        second caller cannot observe the first's decision. Caller A
        retires P1, ``_ensure_handshake`` inserts P2, then releases the
        lock to await ``start_offer()``. If caller B then popped by id
        it would close P2 mid-handshake (``close()`` nulls ``_pc``
        under A's running offer), producing handshake churn and a
        suppressed FAILED PC — the exact outage this code exists to
        fix. A mismatch means somebody already rebuilt it, so we return
        without closing anything.
        """
        async with self._lock:
            if self._peers.get(instance_id) is not peer:
                return
            del self._peers[instance_id]
        # Stamped only on a retirement that actually happened, so the
        # floor in :meth:`_retire_rate_limited` measures rebuilds rather
        # than attempts.
        self._last_retire_at[instance_id] = time.monotonic()
        log.info(
            "fed RTC peer %s retired for rebuild under ICE generation %d",
            instance_id,
            self._ice_generation,
        )
        try:
            peer.close()
        except Exception as exc:  # noqa: BLE001 — defensive on teardown path
            log.debug("fed RTC peer %s close after retire: %s", instance_id, exc)

    @property
    def rtc_enabled(self) -> bool:
        """Whether direct WebRTC links are on (``[federation] webrtc``)."""
        return self._rtc_enabled

    def _rtc_suppressed(self, instance_id: str) -> bool:
        """Whether the RTC rebuild for ``instance_id`` is currently
        suppressed after a FAILED PC — always, with WebRTC off. Side
        effect: prunes the entry from the dict once its TTL has elapsed so
        the next call runs the normal handshake path. Operator can clear
        suppressions in bulk via any :meth:`set_ice_servers` push,
        whether or not the list content actually changed.
        """
        if not self._rtc_enabled:
            return True
        until = self._rtc_suppressed_until.get(instance_id)
        if until is None:
            return False
        if time.monotonic() >= until:
            self._rtc_suppressed_until.pop(instance_id, None)
            return False
        return True

    # ─── Inspection + shutdown ───────────────────────────────────────────

    def is_ready(self, instance_id: str) -> bool:
        peer = self._peers.get(instance_id)
        return peer is not None and peer.is_ready

    def peer_count(self) -> int:
        return len(self._peers)

    async def close_peer(self, instance_id: str) -> None:
        """The pairing with *instance_id* ended: close its PeerConnection.

        The peer leaves the registry at once, so no send picks it up again
        and a later re-pair dials a fresh connection. The close itself
        waits (up to :data:`RTC_CLOSE_FLUSH_TIMEOUT_S`) for the
        DataChannel's send buffer to drain, so an ``UNPAIR`` the channel
        accepted a moment ago still leaves. Safe to call from the peer's
        own receive task (an inbound ``UNPAIR``): see
        :meth:`_RtcPeer._drain_channel`. A second call finds no peer.
        """
        async with self._lock:
            peer = self._peers.pop(instance_id, None)
        if peer is None:
            return
        self._last_spent_rebuild_at.pop(instance_id, None)
        await peer.flush(RTC_CLOSE_FLUSH_TIMEOUT_S)
        log.info("fed RTC peer %s closed: pairing ended", instance_id)
        # A re-pair during the flush may already have a new peer up and
        # announced as ``rtc``: this old one must not announce ``https``.
        peer.close(announce=instance_id not in self._peers)

    async def close_all(self) -> None:
        """Close every peer and latch the transport shut.

        The latch is one-way: this runs on ``on_cleanup``, and a
        ``send()`` parked on the ICE-primed gate must not be able to
        rebuild a peer behind it — see :meth:`_ensure_handshake`.

        Nothing is announced (``announce=False``): the household is going
        down, its WebSockets are already closed, and the database closes
        right after this returns — a ``PeerTransportChanged`` published
        from here ran its subscribers against the closed database.
        """
        self._closing = True
        for peer in list(self._peers.values()):
            peer.close(announce=False)
        self._peers.clear()
        await self._web_session.close()
        tasks = list(self._inbound_tasks)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
