"""Opaque channels (v_51 private spaces, v_96 global ones too) — the
connection server side.

A private space whose members include households seated through an invite
link gets member publishing through a channel this server knows only by a
random 128-bit id and a channel public key. **This server never learns the
space**: no space id, no name, no space authority key, no owner household —
the channel key is HKDF-derived from the space seed on the households, so it
cannot be linked to the space key (see :mod:`socialhome.gfs_channel`). Wire
codecs: :mod:`socialhome.domain.gfs_channel`; rationale and residuals:
``docs/protocol/discovery.md`` ("Private spaces: opaque channels").

Requests and their checks — every refusal a uniform ``403`` at the route,
the reason at DEBUG, never logged with anything but the channel id:

* **register** (anonymous, ``POST /gfs/channels/register``) — addressed to
  this server, ``ts`` ±300 s, per-address limit, then proof of possession
  (``channel_sig`` under the key being registered). A new id pins the key
  (trust on first use); the same key refreshes; another key is a ``409``
  — there is no re-pin (a household starts a fresh channel instead). New
  registrations stop at :data:`MAX_CHANNELS` live rows (``503``); a channel
  that never got a notice or a seat is swept after
  :data:`~.domain.CHANNEL_UNUSED_TTL_SECONDS`, a used one after 30 idle
  days. ``nonce`` only makes each signature unique: replays inside the
  ``ts`` window are harmless no-ops, so it is not cached.
* **epoch notice** (anonymous, channel-key-signed) — ONE tier, because
  telling an owner from a delegated admin would mean learning who owns the
  channel: the first notice after registration sets any epoch up to
  :data:`MAX_FIRST_CHANNEL_EPOCH`; later the epoch rises by at most one per
  :data:`~.domain.CHANNEL_EPOCH_STEP_INTERVAL_S` since the last raise (a
  faster rotation gets ``429`` + ``Retry-After`` and lands on the retry).
  Optionally carries the channel writer key pin for that epoch (first pin
  per epoch wins).
* **unregister** (anonymous, channel-key-signed) — drops the channel and
  every seat.
* **subscribe** (household-signed, identified by its registered key)
  — must present a :class:`~socialhome.domain.gfs_channel.ChannelPass` the
  channel key issued to THIS household (its registered identity key) for an
  open epoch — households issue passes only to link-joined members, so only
  they take seats; the seat remembers that epoch, and a seat whose pass epoch is
  no longer open receives nothing. So the seats are exactly the member
  households, and a household removed at a rotation drops out after the
  grace.
* **publish-anon** (no identity — the only channel publish since v_90) —
  signed with the channel writer key pinned for that epoch;
  per-(channel, address), per-channel and per-writer-key limits, each
  cluster-wide (every node admits its :func:`~.public.node_share` over the
  live nodes); exact replays refused. The real item type is inside the
  ciphertext; receivers enforce the real scope.

Fan-out runs on the background workers (:mod:`.fan_out_workers`) and the
offline relay queue: ``{type: "relay", channel_id, event_type: "space_item", epoch,
payload}`` to every open seat (the publisher drops its own echo).
"""

from __future__ import annotations

import logging
import time
from collections import OrderedDict
from collections.abc import Callable
from datetime import datetime
from typing import TYPE_CHECKING

from ..domain.gfs_channel import (
    CHANNEL_ROUTES,
    MEMBER_PUBLISH_MAX_PAYLOAD_CHARS,
    ChannelEpochNotice,
    ChannelPublishAnonRequest,
    ChannelRegisterRequest,
    ChannelSubscribeRequest,
    ChannelUnregisterRequest,
    ChannelUnsubscribeRequest,
    UnsupportedChannelSuite,
)
from ..domain.writer_key import UnsupportedWriterKeySuite
from ..gfs_channel import (
    InvalidChannelSignature,
    channel_pk_bytes,
    verify_channel_pass,
    verify_channel_writer_key_cert,
    verify_notice,
    verify_publish_anon,
    verify_register,
    verify_signature,
    verify_unregister,
)
from ..writer_key import verify_writer_sig
from .addressee import GfsAddressee
from .cluster_relay import AUDIENCE_CHANNEL
from .domain import GfsChannel
from .envelope_relay import ENVELOPE_QUEUE_TTL_SECONDS
from .federation import SeenPayloadCache
from .public import (
    ClientIpResolver,
    SlidingWindowCounter,
    build_window_limiter,
    node_share,
)

if TYPE_CHECKING:
    from .channel_ring import GfsChannelRing
    from .fan_out_workers import GfsFanOutWorkers
    from .federation import GfsFederationService
    from .repositories import AbstractGfsChannelRepo

log = logging.getLogger(__name__)

#: How far an anonymous statement's ``ts`` may be from this server's clock.
CHANNEL_TS_SKEW_S: int = 300

#: NEW channel registrations per client address per minute. A household
#: registers a channel once per channel space (and again only on an
#: authority rotation), so this is far above honest use while bounding how
#: many rows one address can create. A refresh of a known channel (an
#: owner re-registering all of its channels on a reconnect) spends none.
CHANNEL_REGISTER_MAX_PER_MINUTE_PER_IP: int = 10

#: Channel seats one registered household may hold. Far above what a family
#: joins or follows; it bounds how many fan-out targets — and queued items —
#: one registration can stand for.
MAX_CHANNEL_SUBSCRIPTIONS_PER_INSTANCE: int = 500

#: Accepted publishes per CHANNEL per minute, across every writer — bounds
#: the fan-out work (and queue writes) one channel can cause. v_97: sized
#: for an ACTIVE 10 000-seat space (owner 2026-11-27) — 20 items a second;
#: the push goes only to watching sockets, so the work per item is the
#: watchers, not the seats (``docs/protocol/space-items.md`` › Limits).
CHANNEL_PUBLISH_MAX_PER_MINUTE: int = 1_200

#: Accepted publishes per channel WRITER KEY (one epoch) per minute. The key
#: is shared by every writer of the epoch, so this bounds the channel as a
#: whole, not any one household.
CHANNEL_PUBLISH_MAX_PER_MINUTE_PER_WRITER_KEY: int = 1_200

#: Per-IP/minute cap on every ``/gfs/channels/*`` route, applied BEFORE any
#: signature work.
CHANNEL_ROUTE_MAX_PER_MINUTE_PER_IP: int = 600


#: Highest epoch a channel's FIRST notice may set. Channel epochs carry a
#: secret 40-bit offset (they are not wall-clock bound like a space owner's),
#: so the bound only keeps ``epoch + 1`` arithmetic far from overflow.
MAX_FIRST_CHANNEL_EPOCH: int = 2**62


#: Accepted anonymous publishes per (channel, client address) per minute,
#: cluster-wide. The writer key is shared by every writer of an epoch and
#: the publish names nobody, so the address is the only thing that tells one
#: key holder apart from the others: an eighth of the channel's
#: :data:`CHANNEL_PUBLISH_MAX_PER_MINUTE` — 240 of 1 200 — so one holder
#: needs FIVE addresses (IPv6 counted per /64) to spend the whole channel
#: budget. Honest use stays below it: four people of one household chatting
#: at their sender budget (1 a second each) sustained; a burst past it gets
#: ``429`` and the household's durable item queue lands it.
CHANNEL_ANON_MAX_PER_MINUTE_PER_ADDRESS: int = CHANNEL_PUBLISH_MAX_PER_MINUTE // 5

#: v_97 (owner Q5 B) — the per-address limit never drops below this per
#: node, so a cluster of many nodes never squeezes a busy household's chat
#: (4 nodes: ``node_share(240, 4)`` = 60 = the floor).
CHANNEL_ANON_PER_NODE_FLOOR: int = 60

#: v_97 — payload bytes one channel may publish per minute (cluster-wide,
#: each node its share): the 256 MiB ring then spans at least an hour, four
#: heads intervals, so no writer can roll it past a household between two
#: pings. 1 200 chat items of ~2.8 KiB are ~3.3 MiB.
CHANNEL_PUBLISH_MAX_BYTES_PER_MINUTE: int = 4 * 1024 * 1024

#: v_97 — payload bytes one client address may publish per channel per
#: minute: a quarter of the channel's, so one household uploading large
#: items can't spend the byte budget everyone shares (240 chat items are
#: ~0.7 MiB; a 64 KiB post is ~87 KiB of ciphertext — 12 a minute).
CHANNEL_ANON_MAX_BYTES_PER_MINUTE_PER_ADDRESS: int = (
    CHANNEL_PUBLISH_MAX_BYTES_PER_MINUTE // 4
)

#: v_97 — while a channel still has seats that do NOT read the ring (a
#: v_96 household during the rollout: every item is pushed to it live, or
#: queued while it is offline), the v_96 caps hold — 120 items and 1 MiB a
#: minute — so a channel of 10 000 such seats is never driven at the ring
#: sizing (1 200 items a minute would be 12 million pushed or queued frames).
CHANNEL_PUBLISH_MAX_PER_MINUTE_LEGACY: int = 120
CHANNEL_PUBLISH_MAX_BYTES_PER_MINUTE_LEGACY: int = 1024 * 1024

#: v_97 — how long one channel's resolved seats are reused by the fan-out
#: (seconds): at 20 items a second a 10 000-seat channel would otherwise
#: read 10 000 rows twice per item. A seat taken or dropped on this node
#: refreshes at once; one changed on another node shows within this.
FAN_OUT_TARGETS_TTL_S: float = 5.0
#: Channels whose seats are kept resolved at once (least recent dropped).
FAN_OUT_TARGETS_MAX: int = 1024


class ByteBudget:
    """Bytes per key per sliding minute, in this process (each node allows
    its :func:`~.public.node_share`, never less than *floor*). Bounded keys
    (oldest dropped)."""

    __slots__ = ("_floor", "_limit", "_max_keys", "_used")

    def __init__(self, limit: int, *, floor: int = 0, max_keys: int = 10_000) -> None:
        self._limit = limit
        self._floor = floor
        self._max_keys = max_keys
        self._used: dict[str, list[tuple[float, int]]] = {}

    def allow(
        self, key: str, size: int, nodes: int, *, now: float | None = None
    ) -> bool:
        at = time.monotonic() if now is None else now
        hits = [h for h in self._used.get(key, []) if at - h[0] < 60.0]
        limit = max(node_share(self._limit, nodes), self._floor)
        if hits and sum(n for _, n in hits) + size > limit:
            self._used[key] = hits
            return False
        hits.append((at, size))
        self._used.pop(key, None)
        self._used[key] = hits
        while len(self._used) > self._max_keys:
            self._used.pop(next(iter(self._used)))
        return True


#: Live channel rows this server keeps at most — anonymous registration's
#: server-wide bound (with the per-address limit and the unused-row TTL).
MAX_CHANNELS: int = 100_000


class ChannelRateLimited(Exception):
    """The client address, the writer key or the channel as a whole exceeded
    its per-minute budget (``429``)."""


class ChannelBusy(Exception):
    """The background fan-out is stopped or full, or the server-wide channel
    cap is reached (``503``)."""


class ChannelPinned(Exception):
    """The channel id is pinned to another key — ``409``. There is no re-pin."""


#: The least ``Retry-After`` for a pass whose epoch is not open YET.
SUBSCRIBE_NOT_YET_RETRY_S: int = 5


class ChannelEpochTooSoon(Exception):
    """Not yet — ``429``, ``retry_after_s`` says when to try again: the
    notice's epoch is ahead by more than the time-bounded allowance, or a
    pass / writer key names an epoch ahead of the channel whose notice has
    not landed (nothing is pinned for it yet)."""

    def __init__(self, retry_after_s: int) -> None:
        super().__init__(retry_after_s)
        self.retry_after_s = retry_after_s


class GfsChannelService:
    """Register, pin, step and relay opaque channels (see module docstring)."""

    __slots__ = (
        "_addressee",
        "_anon_ip_bytes",
        "_anon_ip_limiter",
        "_anon_seen",
        "_byte_budget",
        "_changed_at",
        "_channel_limiter",
        "_channels",
        "_clock",
        "_fan_out",
        "_federation",
        "_legacy_bytes",
        "_legacy_limiter",
        "_max_channels",
        "_nodes",
        "_register_limiter",
        "_ring",
        "_seat_changes",
        "_targets",
        "_writer_key_limiter",
    )

    def __init__(
        self,
        *,
        federation: GfsFederationService,
        channel_repo: AbstractGfsChannelRepo,
        fan_out: GfsFanOutWorkers,
        gfs_instance_id: str,
        addressee: GfsAddressee | None = None,
        clock: Callable[[], float] = time.time,
        register_limiter: SlidingWindowCounter | None = None,
        max_channels: int = MAX_CHANNELS,
        nodes: Callable[[], int] | None = None,
    ) -> None:
        self._federation = federation
        self._channels = channel_repo
        self._fan_out = fan_out
        #: This server's public id + its transitional aliases (see
        #: :mod:`.addressee`).
        self._addressee = addressee or GfsAddressee(gfs_instance_id)
        self._clock = clock
        self._max_channels = max_channels
        #: The cluster's live node count (``ClusterService.live_node_count``):
        #: each node admits its share of every publish limit, so the limits
        #: hold for the whole cluster behind the round-robin balancer.
        self._nodes = nodes
        self._register_limiter = register_limiter or SlidingWindowCounter(
            CHANNEL_REGISTER_MAX_PER_MINUTE_PER_IP
        )
        self._channel_limiter = SlidingWindowCounter(CHANNEL_PUBLISH_MAX_PER_MINUTE)
        self._writer_key_limiter = SlidingWindowCounter(
            CHANNEL_PUBLISH_MAX_PER_MINUTE_PER_WRITER_KEY
        )
        self._anon_ip_limiter = SlidingWindowCounter(
            CHANNEL_ANON_MAX_PER_MINUTE_PER_ADDRESS
        )
        self._anon_seen = SeenPayloadCache(ttl_s=float(2 * CHANNEL_TS_SKEW_S))
        #: v_97 — the channel rings; ``None`` keeps the v_96 behaviour.
        self._ring: GfsChannelRing | None = None
        # Each node admits at least one largest item a minute per key (a
        # page up to the size every space allows), whatever its share.
        self._byte_budget = ByteBudget(
            CHANNEL_PUBLISH_MAX_BYTES_PER_MINUTE, floor=MEMBER_PUBLISH_MAX_PAYLOAD_CHARS
        )
        self._anon_ip_bytes = ByteBudget(
            CHANNEL_ANON_MAX_BYTES_PER_MINUTE_PER_ADDRESS,
            floor=MEMBER_PUBLISH_MAX_PAYLOAD_CHARS,
        )
        #: v_97 — the v_96 caps of a channel that still has non-ring seats.
        self._legacy_limiter = SlidingWindowCounter(
            CHANNEL_PUBLISH_MAX_PER_MINUTE_LEGACY
        )
        self._legacy_bytes = ByteBudget(
            CHANNEL_PUBLISH_MAX_BYTES_PER_MINUTE_LEGACY,
            floor=MEMBER_PUBLISH_MAX_PAYLOAD_CHARS,
        )
        #: channel id → (valid until, seats, recently-seen seats).
        self._targets: OrderedDict[str, tuple[float, list[str], set[str]]] = (
            OrderedDict()
        )
        #: A seat change bumps :attr:`_seat_changes`; each channel keeps the
        #: number of its last change, so a refill that started before it is
        #: never stored (it read the seats as they were).
        self._seat_changes = 0
        self._changed_at: OrderedDict[str, int] = OrderedDict()

    def _seats_changed(self, channel_id: str) -> None:
        """A seat of *channel_id* was taken or dropped on this node: the
        cached seats go, and a refill already reading them is not kept."""
        self._targets.pop(channel_id, None)
        self._seat_changes += 1
        self._changed_at[channel_id] = self._seat_changes
        self._changed_at.move_to_end(channel_id)
        while len(self._changed_at) > FAN_OUT_TARGETS_MAX:
            self._changed_at.popitem(last=False)

    def _cached_seat(self, channel_id: str, instance_id: str) -> bool:
        """Whether the cached seats of *channel_id* already name
        *instance_id* (a re-subscribe that changes nothing the fan-out
        reads)."""
        hit = self._targets.get(channel_id)
        return hit is not None and instance_id in hit[1]

    def attach_ring(self, ring: GfsChannelRing) -> None:
        """Wire the v_97 channel ring (capability ``channel_ring``)."""
        self._ring = ring

    # ── Shared checks ────────────────────────────────────────────────────

    def _now(self) -> int:
        return int(self._clock())

    def _node_count(self) -> int:
        return self._nodes() if self._nodes is not None else 1

    def _allow(
        self, counter: SlidingWindowCounter, key: str, *, floor: int = 1
    ) -> bool:
        """One hit on *counter* under this node's share of its limit.

        The counters live in this process; behind the round-robin balancer a
        channel's publishes spread over every node, so a per-node limit of L
        would let an N-node cluster admit N × L (480 items a minute into one
        channel on four nodes — 4.8 million queued or pushed frames a minute
        at 10 000 seats). Each node admitting ``ceil(L / N)`` keeps the
        cluster at about L; a balancer that pins a client to one node makes
        it stricter, never looser (:func:`~.public.node_share`)."""
        nodes = self._nodes() if self._nodes is not None else 1
        # The floor never above half this node's share of the channel's
        # own budget: on a big cluster one address cannot spend it all.
        floor = min(floor, max(1, node_share(self._channel_limiter.limit, nodes) // 2))
        share = max(floor, node_share(counter.limit, nodes))
        return counter.allow(key, limit=min(share, counter.limit))

    def _addressed(self, gfs_instance_id: str, gfs_key: str | None = None) -> None:
        if not self._addressee.accepts(gfs_instance_id, gfs_key):
            raise PermissionError("request is addressed to another server")

    def _fresh(self, ts: str) -> int:
        try:
            parsed = datetime.fromisoformat(ts)
        except (TypeError, ValueError) as exc:
            raise PermissionError("bad ts") from exc
        if parsed.tzinfo is None:
            raise PermissionError("naive ts")
        at = parsed.timestamp()
        if abs(at - self._clock()) > CHANNEL_TS_SKEW_S:
            raise PermissionError("stale ts")
        return int(at)

    async def _channel(self, channel_id: str) -> GfsChannel:
        ch = await self._channels.get(channel_id)
        if ch is None:
            raise PermissionError("unknown channel")
        return ch

    @staticmethod
    def _pinned(ch: GfsChannel) -> bytes:
        try:
            return channel_pk_bytes(ch.channel_pk)
        except InvalidChannelSignature as exc:
            raise PermissionError("pinned channel key unusable") from exc

    def _writer_pk(self, ch: GfsChannel, epoch: int) -> bytes:
        """The channel writer key pinned for *epoch* (an unusable pin raises
        :class:`InvalidChannelSignature`). None pinned for an epoch AHEAD of
        the channel's (a rotation whose notice still waits out the
        one-epoch-a-minute step, or the channel's first notice): not yet —
        :class:`ChannelEpochTooSoon` with when that notice may land, the
        "not yet" a pass ahead gets, so the writer's queue retries the item
        instead of telling its author it is unsent (F6). One the channel
        passed: :class:`PermissionError`."""
        pinned = ch.writer_pk_for(epoch)
        if pinned is None:
            if ch.epoch is None or epoch > ch.epoch:
                wait = (
                    0 if ch.epoch is None else ch.step_allowance(epoch, now=self._now())
                )
                raise ChannelEpochTooSoon(max(SUBSCRIBE_NOT_YET_RETRY_S, wait))
            raise PermissionError("no writer key pinned for this epoch")
        return channel_pk_bytes(pinned)

    # ── Checks shared with the space media cache ─────────────────────────

    async def require_channel_in_use(self, channel_id: str) -> None:
        """:class:`PermissionError` unless *channel_id* is registered here AND
        in use: at least one active member household holds a seat whose pass
        is for an open epoch (the seats a publish fans out to — nothing new
        is recorded). One seat is enough: the owner household never
        subscribes to its own channel (third review A4). A channel's blobs
        count against their UPLOADER's address bucket for the cache's
        fairness (fourth review G1), never a seated member."""
        ch = await self._channel(channel_id)
        if not await self._channels.list_targets(
            channel_id, ch.open_epochs(now=self._now())
        ):
            raise PermissionError("channel not in use")

    async def verify_channel_key(
        self, channel_id: str, *, prefix: bytes, body: dict, signature: str, suite: str
    ) -> None:
        """*signature* over ``prefix + canonical(body)`` verifies under the
        channel key pinned at registration — what registration, notices and
        unregister prove. :class:`PermissionError` otherwise."""
        ch = await self._channel(channel_id)
        try:
            verify_signature(
                prefix=prefix,
                body=body,
                signature=signature,
                public_key=self._pinned(ch),
                suite=suite,
            )
        except (InvalidChannelSignature, UnsupportedChannelSuite) as exc:
            raise PermissionError(f"channel signature refused: {exc}") from exc

    async def verify_writer_key(
        self,
        channel_id: str,
        *,
        epoch: int,
        message: bytes,
        writer_sig: str,
        suite: str,
    ) -> None:
        """Channel writer check: *writer_sig* (suite checked, never
        defaulted) signs *message* under the channel writer key pinned for
        *epoch*, and *epoch* is open. :class:`PermissionError` otherwise."""
        ch = await self._channel(channel_id)
        try:
            ok = verify_writer_sig(
                writer_pk=self._writer_pk(ch, epoch),
                message=message,
                writer_sig=writer_sig,
                suite=suite,
            )
        except (InvalidChannelSignature, UnsupportedWriterKeySuite, ValueError) as exc:
            raise PermissionError(f"writer signature refused: {exc}") from exc
        if not ok:
            raise PermissionError("writer signature does not verify")
        if not ch.admits(epoch, now=self._now()):
            raise PermissionError("writer key epoch is not open here")

    # ── Registration ─────────────────────────────────────────────────────

    async def register(self, req: ChannelRegisterRequest, *, client_ip: str) -> str:
        """Register / refresh (module docstring). Returns ``"registered"`` or
        ``"refreshed"``. Raises :class:`PermissionError`,
        :class:`ChannelPinned`, :class:`ChannelRateLimited` or
        :class:`ChannelBusy` (the server-wide cap)."""
        self._addressed(req.gfs_instance_id, req.gfs_key)
        self._fresh(req.ts)
        existing = await self._channels.get(req.channel_id)
        # Only a NEW channel spends the per-address register budget (it
        # bounds new rows), still before any signature work. A refresh of a
        # known one — an owner re-registering every channel it runs on a
        # reconnect, many at once — is no new row; it is bounded by the
        # per-address limit on every channel route (which also bounds the
        # one indexed read an unknown-id flood now costs before its 429).
        if existing is None and not self._allow(self._register_limiter, client_ip):
            raise ChannelRateLimited()
        try:
            verify_register(req)
        except (InvalidChannelSignature, UnsupportedChannelSuite) as exc:
            raise PermissionError(f"registration refused: {exc}") from exc
        now = self._now()
        if existing is None:
            if await self._channels.count() >= self._max_channels:
                log.warning(
                    "gfs.channel: %d channels live — refusing new registrations",
                    self._max_channels,
                )
                raise ChannelBusy()
            if await self._channels.register(
                req.channel_id,
                channel_suite=req.channel_suite,
                channel_pk=req.channel_pk,
                now=now,
            ):
                log.info("gfs.channel: registered channel=%s", req.channel_id)
                return "registered"
            existing = await self._channel(req.channel_id)
        if existing.channel_pk == req.channel_pk:
            await self._channels.touch(req.channel_id, now=now)
            return "refreshed"
        # No re-pin, ever: the household starts a fresh channel instead.
        raise ChannelPinned()

    async def unregister(self, req: ChannelUnregisterRequest) -> None:
        """Drop the channel (and its seats) on a channel-key-signed request.
        An unknown channel is a no-op success (idempotent)."""
        self._addressed(req.gfs_instance_id, req.gfs_key)
        self._fresh(req.ts)
        ch = await self._channels.get(req.channel_id)
        if ch is None:
            return
        try:
            verify_unregister(req, channel_pk=self._pinned(ch))
        except (InvalidChannelSignature, UnsupportedChannelSuite) as exc:
            raise PermissionError(f"unregister refused: {exc}") from exc
        await self._channels.delete(req.channel_id)
        log.info("gfs.channel: unregistered channel=%s", req.channel_id)

    # ── Epoch notice ─────────────────────────────────────────────────────

    async def note_epoch(self, notice: ChannelEpochNotice) -> dict:
        """Apply a channel-key-signed epoch notice (module docstring). Returns
        what this server now holds — ``{"epoch", "writer_pk"}`` (the pin for
        the notice's epoch) — so the channel key holder can tell when
        another key holder moved the channel past it. Raises
        :class:`PermissionError` or :class:`ChannelEpochTooSoon`."""
        self._addressed(notice.gfs_instance_id, notice.gfs_key)
        self._fresh(notice.ts)
        ch = await self._channel(notice.channel_id)
        pinned = self._pinned(ch)
        try:
            verify_notice(notice, channel_pk=pinned)
            writer_pk = (
                verify_channel_writer_key_cert(
                    notice.writer_key_cert,
                    channel_pk=pinned,
                    channel_id=notice.channel_id,
                    epoch=notice.epoch,
                )
                if notice.writer_key_cert is not None
                else None
            )
        except (
            InvalidChannelSignature,
            UnsupportedChannelSuite,
            UnsupportedWriterKeySuite,
        ) as exc:
            raise PermissionError(f"notice refused: {exc}") from exc
        now = self._now()
        if ch.epoch is None and notice.epoch > MAX_FIRST_CHANNEL_EPOCH:
            raise PermissionError("epoch is implausibly far ahead")
        wait = ch.step_allowance(notice.epoch, now=now)
        if wait > 0:
            raise ChannelEpochTooSoon(wait)
        if wait == 0:
            # Compare-and-set against what the allowance was computed on; a
            # racing notice that moved it first makes this a no-op.
            await self._channels.set_epoch(
                notice.channel_id, notice.epoch, expected=ch.epoch, now=now
            )
        state = await self._channels.get(notice.channel_id)
        if (
            writer_pk is not None
            and notice.writer_key_cert is not None
            and state is not None
            and state.epoch == notice.epoch
        ):
            await self._channels.pin_writer_key(
                notice.channel_id, notice.epoch, notice.writer_key_cert.writer_pk
            )
            state = await self._channels.get(notice.channel_id)
        await self._channels.touch(notice.channel_id, now=now)
        return {
            "epoch": state.epoch if state is not None else None,
            "writer_pk": state.writer_pk_for(notice.epoch) if state else None,
        }

    # ── Seats ────────────────────────────────────────────────────────────

    async def subscribe(self, req: ChannelSubscribeRequest) -> dict:
        """Seat a member household that proves membership with its pass.
        Returns the ring head the seat starts at (v_97 ``channel_ring``:
        ``head_seq`` / ``ring_id``; ``{}`` without a ring)."""
        inst = await self._federation.verify_signed_request(
            req.instance_id, req.signing_payload(), signature=req.signature
        )
        if inst.status != "active":
            raise PermissionError("instance is not active")
        self._addressed(req.gfs_instance_id, req.gfs_key)
        ch = await self._channels.get(req.channel_id)
        if ch is None:
            # A registered household's seat for a channel not registered
            # here: its grant can beat the owner's register (or follow a
            # retirement): not yet — it retries, and drops the retry once
            # its grant moves on.
            raise ChannelEpochTooSoon(SUBSCRIBE_NOT_YET_RETRY_S)
        try:
            verify_channel_pass(
                req.channel_pass,
                channel_pk=self._pinned(ch),
                channel_id=req.channel_id,
                instance_pk=bytes.fromhex(inst.public_key),
            )
        except (InvalidChannelSignature, UnsupportedChannelSuite, ValueError) as exc:
            raise PermissionError(f"pass refused: {exc}") from exc
        now = self._now()
        epoch = req.channel_pass.epoch
        if epoch not in ch.open_epochs(now=now):
            if ch.epoch is None or epoch > ch.epoch + 1:
                # A valid pass AHEAD of the open epochs (the owner rotated
                # again while its notice waits out the step bound, or the
                # channel's first notice has not landed): not yet — 429 with
                # when to retry, never a refusal the member gives up on.
                # Open once the owner's notice for THIS epoch lands (the
                # owner announces the newest epoch only).
                wait = 0 if ch.epoch is None else ch.step_allowance(epoch, now=now)
                raise ChannelEpochTooSoon(max(SUBSCRIBE_NOT_YET_RETRY_S, wait))
            raise PermissionError("pass epoch is not open here")
        held = await self._channels.has_subscription(req.channel_id, inst.instance_id)
        if (
            not held
            and await self._channels.count_subscriptions(inst.instance_id)
            >= MAX_CHANNEL_SUBSCRIPTIONS_PER_INSTANCE
        ):
            raise PermissionError("too many channel subscriptions")
        await self._channels.add_subscriber(
            req.channel_id,
            inst.instance_id,
            pass_epoch=req.channel_pass.epoch,
            now=now,
        )
        if not (held and self._cached_seat(req.channel_id, inst.instance_id)):
            # A re-subscribe the cached seats already name changes nothing
            # the fan-out reads: it never forces a refill (a seat can't
            # defeat the cache by re-subscribing; an epoch move shows
            # within the TTL, inside the epoch's grace anyway).
            self._seats_changed(req.channel_id)
        if self._ring is None:
            return {}
        return await self._ring.seat_head(req.channel_id)

    async def unsubscribe(self, req: ChannelUnsubscribeRequest) -> None:
        await self._federation.verify_signed_request(
            req.instance_id, req.signing_payload(), signature=req.signature
        )
        self._addressed(req.gfs_instance_id, req.gfs_key)
        await self._channels.remove_subscriber(req.channel_id, req.instance_id)
        self._seats_changed(req.channel_id)

    # ── Publish ──────────────────────────────────────────────────────────

    async def audience_targets(self, channel_id: str) -> list[str]:
        """The seats a forwarded channel item reaches (the cluster audience
        resolver, :mod:`.cluster_relay`): the same open-epoch seats as a
        local fan-out."""
        return (await self._seats(channel_id))[0]

    async def _seats(self, channel_id: str) -> tuple[list[str], set[str]]:
        """The channel's open-epoch seats and the ones that may get an
        offline copy, reused for :data:`FAN_OUT_TARGETS_TTL_S`."""
        now = float(self._clock())
        hit = self._targets.get(channel_id)
        if hit is not None and hit[0] > now:
            self._targets.move_to_end(channel_id)
            return hit[1], hit[2]
        started = self._seat_changes
        ch = await self._channels.get(channel_id)
        if ch is None:
            self._targets.pop(channel_id, None)
            return [], set()
        epochs = ch.open_epochs(now=self._now())
        targets = await self._channels.list_targets(channel_id, epochs)
        # v_97 — a household that reads the ring gets no offline copy
        # (it pulls).
        recent = await self._channels.list_recently_seen(
            channel_id,
            epochs,
            within_s=ENVELOPE_QUEUE_TTL_SECONDS,
            include_ring=self._ring is None,
        )
        if self._changed_at.get(channel_id, -1) > started:
            # A seat changed while we read: use what we read this once, but
            # never keep it — the next item reads the seats afresh.
            return targets, recent
        self._targets[channel_id] = (now + FAN_OUT_TARGETS_TTL_S, targets, recent)
        self._targets.move_to_end(channel_id)
        while len(self._targets) > FAN_OUT_TARGETS_MAX:
            self._targets.popitem(last=False)
        return targets, recent

    def _resolver(self, channel_id: str):
        async def _resolve() -> tuple[list[str], set[str]]:
            return await self._seats(channel_id)

        return _resolve

    def _submit(self, channel_id: str, publisher_id: str, frame: dict) -> None:
        if not self._fan_out.submit(
            f"ch:{channel_id}",
            publisher_id=publisher_id,
            frame=frame,
            resolve=self._resolver(channel_id),
            audience=(AUDIENCE_CHANNEL, channel_id),
        ):
            raise ChannelBusy()

    async def publish_anon(
        self, req: ChannelPublishAnonRequest, *, client_ip: str
    ) -> None:
        """Anonymous publish (the only channel publish). Raises
        :class:`PermissionError`, :class:`ChannelEpochTooSoon` (an epoch
        not keyed here yet), :class:`ChannelRateLimited` or
        :class:`ChannelBusy`."""
        self._addressed(req.gfs_instance_id, req.gfs_key)
        self._fresh(req.ts)
        ch = await self._channel(req.channel_id)
        try:
            verify_publish_anon(req, writer_pk=self._writer_pk(ch, req.epoch))
        except (
            InvalidChannelSignature,
            UnsupportedChannelSuite,
            UnsupportedWriterKeySuite,
        ) as exc:
            raise PermissionError(f"writer signature refused: {exc}") from exc
        now = self._now()
        if not ch.admits(req.epoch, now=now):
            raise PermissionError("writer key epoch is not open here")
        # Whether the channel still has non-ring seats (the v_96 caps) —
        # read (cached) before the replay check, so nothing awaits between
        # that check and its record below.
        _seats, legacy = await self._seats(req.channel_id)
        digest = SeenPayloadCache.digest(req.to_wire())
        if self._anon_seen.seen(digest):
            raise PermissionError("replayed request")
        if not self._fan_out.has_room(f"ch:{req.channel_id}"):
            # Refused before the append and before any budget is spent: no
            # item stored that never goes out, nothing charged for a 503.
            raise ChannelBusy()
        # The address's own budgets first, so a request it is refused never
        # spends what every writer of the channel shares.
        address = f"{req.channel_id}\x00{client_ip}"
        if not self._allow(
            self._anon_ip_limiter, address, floor=CHANNEL_ANON_PER_NODE_FLOOR
        ):
            raise ChannelRateLimited()
        if not self._anon_ip_bytes.allow(address, len(req.payload), self._node_count()):
            raise ChannelRateLimited()
        # The v_96 caps guard the per-seat push and queue of a frame
        # without a ring class; a ring publish is never pushed to or queued
        # for a v_96 seat, so one such seat never slows it (final review I2).
        if (
            legacy
            and req.ring_class is None
            and not (
                self._allow(self._legacy_limiter, req.channel_id)
                and self._legacy_bytes.allow(
                    req.channel_id, len(req.payload), self._node_count()
                )
            )
        ):
            raise ChannelRateLimited()
        if not self._allow(self._channel_limiter, req.channel_id):
            raise ChannelRateLimited()
        if not self._allow(
            self._writer_key_limiter, f"{req.channel_id}\x00{req.epoch}"
        ):
            raise ChannelRateLimited()
        if not self._byte_budget.allow(
            req.channel_id, len(req.payload), self._node_count()
        ):
            # The ring must span several heads intervals: one writer
            # uploading large items must not roll it for everyone.
            raise ChannelRateLimited()
        # Recorded after the synchronous refusals (a refused request may be
        # sent again) and before the ring append awaits, so two copies of
        # one request on this node can never both be stored.
        self._anon_seen.record(digest)
        # v_97 — into the channel's ring first: the frame carries its place
        # (``seq`` / ``ring_id``). Without a ring the v_96 frame.
        frame = (
            await self._ring.append(req)
            if self._ring is not None
            else req.fan_out_frame()
        )
        # No publisher to exclude: its own echo is dropped by the household.
        # Room was checked before the append; a ``503`` here (the backlog
        # filled meanwhile) leaves the item in the ring unpushed — receivers
        # fetch it, and a retry's copy is dropped by its item id.
        self._submit(req.channel_id, "", frame)
        await self._channels.touch(req.channel_id, now=now)


def _is_channel_path(path: str) -> bool:
    return path in CHANNEL_ROUTES


def build_channel_rate_limit(
    resolver: ClientIpResolver, *, nodes: Callable[[], int] | None = None
):
    """Per-IP limiter on every ``/gfs/channels/*`` route, shedding a flood
    before any signature work. With *nodes* (the cluster's live node count)
    it is cluster-wide: each node allows its :func:`~.public.node_share`."""
    return build_window_limiter(
        resolver, CHANNEL_ROUTE_MAX_PER_MINUTE_PER_IP, _is_channel_path, nodes=nodes
    )
