"""GFS WebSocket registry — one open ``wss://`` per paired SH instance.

Spec §24.12. Each paired Social Home household keeps a persistent
WebSocket against ``GET /gfs/ws``; the registry maps ``instance_id`` to
the live :class:`wirehawk.web.AsyncWebSocket` so the relay can push
channel items, envelopes and moment frames to it without an HTTP callback.

Single-connection-per-instance: when a new connection arrives for an
``instance_id`` that already has one open, the old socket is evicted with
WebSocket close code ``4409`` so the new connection takes over cleanly
(typical case: the household process restarted faster than the existing
socket's TCP keepalive could detect).

Send semantics: :meth:`send` returns ``True`` when delivery to the live
socket succeeded and ``False`` if no socket is registered or the send
failed; the caller (fan-out) then queues the frame or treats the household
as unreachable. A socket whose push fails is evicted AND closed
(:data:`EVICT_SEND_FAILED_CODE`), so a single broken peer cannot block
fan-out and the household reconnects and drains what was queued meanwhile.
Evicting without closing left a socket that still looked open to the
household but got nothing more — it had no reason to reconnect. A
cancelled push is the caller's cancellation, not a peer fault: it
propagates and the socket stays registered (the server queues a frame whole
and writes it whole). Otherwise :meth:`send` never RAISES — a frame that cannot even be
serialised also returns ``False`` (the socket is left registered, since
the fault is in the payload, not the peer). The fan-out gathers every
delivery, so an escaping exception would turn one bad frame into a 500 on
the whole relay request.

A send that does not complete within :data:`WS_SEND_TIMEOUT_S` also returns
``False``: a peer that stops reading leaves its transport paused, and
``send_text`` would otherwise block the caller — an envelope accept, a queue
drain, a fan-out worker — until the ~45 s heartbeat noticed. The stalled
socket is evicted and closed in the background, so the household reconnects
and drains whatever was queued meanwhile. (The frame may already sit in the
socket's write buffer and still arrive; receivers drop the duplicate — see
:mod:`.envelope_relay`.)
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

import nbjson
from wirehawk import WirehawkError, web

from ..domain.gfs_channel import MAX_WATCHED_CHANNELS, RING_CLASS_FIELD
from ..domain.gfs_space_media_on_demand import SPACE_MEDIA_REQUEST_FRAME
from ..domain.ws_binary_frame import encode_binary_frame
from .fanout_stats import FanoutStats, frame_kind

log = logging.getLogger(__name__)


#: Fan-out stats label for a binary relay media push (v_87).
ENVELOPE_MEDIA_FRAME_KIND: str = "envelope_media"

_EVICT_REPLACED_CODE = 4409  # private-use range; "Replaced by newer connection"

#: Close code for a socket evicted because a push failed or stalled (RFC
#: 6455 1013, "try again later") — the household simply reconnects, and its
#: queue drains after the new hello / claim.
EVICT_SEND_FAILED_CODE = 1013

#: Longest one frame push may take before the socket counts as stalled.
#: A healthy household drains a frame well within this even on a slow
#: downlink (the largest relayed frame, ~320 KiB, takes ~2.6 s at 1 Mbit/s);
#: 10 s leaves that margin and still ends a stalled push long before the
#: heartbeat would. Starvation of OTHER recipients is bounded by the
#: per-recipient in-flight cap, not by this timeout.
WS_SEND_TIMEOUT_S: float = 10.0

#: v_87 — the budget for ONE binary relay media push (≤ 528 KiB). Past it
#: the media push is dropped (the frame stays queued and is retried) but the
#: socket is NOT evicted: a slow uplink must not lose the household its
#: control link over a picture. A socket that is really dead still fails its
#: next control push (:data:`WS_SEND_TIMEOUT_S`) and is evicted there.
WS_MEDIA_SEND_TIMEOUT_S: float = 30.0

#: v_87 — a media push goes only onto a socket with at most this many bytes
#: of pushes still unsent (handed to the socket, not yet written): past it
#: the push is skipped (the row stays queued), so control frames never queue
#: behind media. A dropped (timed out) media push still counts until the
#: socket wrote it, which is why the check comes first. On a very slow link
#: (< ~1 Mbit/s) one frame can still delay the next control frame by several
#: seconds, and the 30 s ping may then close the socket for a missed pong;
#: the household reconnects and the queued rows drain again — media never
#: makes that worse than one frame.
WS_MEDIA_MAX_BUFFERED_BYTES: int = 1024 * 1024


def _dumps(payload: Any) -> bytes:
    """The JSON of every pushed frame (text frames and binary headers)."""
    return nbjson.dumps(payload, default=str, option=nbjson.OPT_PASSTHROUGH_DATETIME)


class GfsWebSocketRegistry:
    """Per-instance registry of live GFS-side WebSocket sessions."""

    __slots__ = (
        "_binary",
        "_by_instance",
        "_closing",
        "_envelope_media",
        "_lock",
        "_log_ids",
        "_media_serve",
        "_ring",
        "_unsent",
        "_watching",
        "fanout_stats",
    )

    def __init__(self, *, log_ids: bool = True) -> None:
        self._by_instance: dict[str, web.AsyncWebSocket] = {}
        #: ``False`` for the anonymous mailbox sockets: no log line names the
        #: id a socket serves (a line next to an access-log entry would tie
        #: the mailbox to the client address).
        self._log_ids = log_ids
        #: The instances whose CURRENT socket asked for binary frames
        #: (``ws_binary1`` in its hello) — per connection, so a re-register
        #: without the label drops it.
        self._binary: set[str] = set()
        #: The instances whose CURRENT socket answers ``space_media_request``
        #: (``space_media_serve`` in its hello, v_83).
        self._media_serve: set[str] = set()
        #: The instances whose CURRENT socket opens binary relay media
        #: frames (``envelope_media`` in its hello, v_87).
        self._envelope_media: set[str] = set()
        #: v_97 — the instances whose CURRENT socket reads the channel ring
        #: (``channel_ring`` in its hello), and the channels each watches.
        self._ring: set[str] = set()
        self._watching: dict[str, set[str]] = {}
        #: What this node pushed, by frame kind and size class (admin
        #: overview) — counted only for frames that reached a socket.
        self.fanout_stats = FanoutStats()
        self._lock = asyncio.Lock()
        #: Background closes of stalled sockets, awaited by ``close_all``.
        self._closing: set[asyncio.Task[None]] = set()
        #: Bytes of the pushes each socket has not written yet — a timed-out
        #: push included: the server still writes it (v_87 media back-off).
        self._unsent: dict[web.AsyncWebSocket, int] = {}

    # ─── Lifecycle ────────────────────────────────────────────────────────

    async def register(
        self,
        instance_id: str,
        ws: web.AsyncWebSocket,
        *,
        binary: bool = False,
        media_serve: bool = False,
        envelope_media: bool = False,
        ring: bool = False,
    ) -> None:
        """Register *ws* for *instance_id*, evicting any prior socket.
        ``binary``: this socket reads ``ws_binary1`` frames.
        ``media_serve``: it answers ``space_media_request`` (v_83).
        ``envelope_media``: it opens binary relay media frames (v_87).
        ``ring``: it reads the channel ring (v_97) — it starts watching
        nothing."""
        async with self._lock:
            previous = self._by_instance.get(instance_id)
            self._by_instance[instance_id] = ws
            self._watching.pop(instance_id, None)
            for labels, on in (
                (self._binary, binary),
                (self._media_serve, media_serve),
                (self._envelope_media, envelope_media),
                (self._ring, ring),
            ):
                if on:
                    labels.add(instance_id)
                else:
                    labels.discard(instance_id)
        if previous is not None and previous is not ws and not previous.closed:
            try:
                await previous.close(code=_EVICT_REPLACED_CODE, reason="replaced")
            except Exception as exc:  # defensive — never block new registration
                log.debug(
                    "ws.evict failed instance=%s: %s",
                    self._who(instance_id),
                    exc,
                    exc_info=True,
                )
        log.info(
            "gfs.ws.register: instance=%s total=%d binary=%s",
            self._who(instance_id),
            self.connection_count(),
            binary,
        )

    async def unregister(
        self,
        instance_id: str,
        ws: web.AsyncWebSocket,
    ) -> None:
        """Drop *ws* if it is the currently-tracked socket for *instance_id*."""
        await self._forget(instance_id, ws)
        log.info(
            "gfs.ws.unregister: instance=%s total=%d",
            self._who(instance_id),
            self.connection_count(),
        )

    async def close_one(self, instance_id: str, *, code: int, reason: str) -> bool:
        """Drop and close the socket tracked for *instance_id*, if any.
        Returns whether one was closed. Never raises."""
        async with self._lock:
            ws = self._by_instance.get(instance_id)
        if ws is None:
            return False
        await self.unregister(instance_id, ws)
        if ws.closed:
            return False
        try:
            await ws.close(code=code, reason=reason)
        except (ConnectionError, RuntimeError, WirehawkError) as exc:
            log.debug("gfs.ws: closing one socket failed: %r", exc)
            return False
        return True

    async def close_all(self) -> None:
        """Close every tracked socket — called from the GFS cleanup hook."""
        async with self._lock:
            sockets = list(self._by_instance.values())
            self._by_instance.clear()
            self._binary.clear()
            self._media_serve.clear()
            self._envelope_media.clear()
            self._ring.clear()
            self._watching.clear()
        for ws in sockets:
            if ws.closed:
                continue
            try:
                await ws.close(code=1001, reason="server-shutdown")
            except Exception as exc:
                log.debug(
                    "gfs.ws.close_all: socket close failed: %s", exc, exc_info=True
                )
        if self._closing:
            await asyncio.gather(*self._closing, return_exceptions=True)

    def _who(self, instance_id: str) -> str:
        """*instance_id* as log lines may show it."""
        return instance_id if self._log_ids else "<mailbox>"

    # ─── Inspection ───────────────────────────────────────────────────────

    def connection_count(self) -> int:
        return len(self._by_instance)

    def is_connected(self, instance_id: str) -> bool:
        ws = self._by_instance.get(instance_id)
        return ws is not None and not ws.closed

    def connected_instances(self) -> set[str]:
        return set(self._by_instance.keys())

    def takes(self, instance_id: str, frame_type: object) -> bool:
        """Whether *instance_id*'s socket is here and takes a frame of
        *frame_type*: a label-gated type (``space_media_request``) only
        when its hello listed the label."""
        if not self.is_connected(instance_id):
            return False
        if frame_type == SPACE_MEDIA_REQUEST_FRAME:
            return instance_id in self._media_serve
        return True

    # ─── v_97: the channel ring ───────────────────────────────────────────

    def ring_instances(self) -> list[str]:
        """The instances whose current socket here reads the ring."""
        return [i for i in self._ring if i in self._by_instance]

    def is_current(self, instance_id: str, ws: web.AsyncWebSocket) -> bool:
        """Whether *ws* is still *instance_id*'s registered socket."""
        return self._by_instance.get(instance_id) is ws

    def is_ring(self, instance_id: str) -> bool:
        return instance_id in self._ring

    def set_watching(
        self,
        instance_id: str,
        *,
        add: list[str] | tuple[str, ...],
        remove: tuple[str, ...],
    ) -> None:
        """Change what a ring socket watches (the caller checked the seats
        of ``add``); bounded by ``MAX_WATCHED_CHANNELS``."""
        if instance_id not in self._ring:
            return
        watched = self._watching.setdefault(instance_id, set())
        watched.difference_update(remove)
        for channel_id in add:
            if len(watched) >= MAX_WATCHED_CHANNELS:
                break
            watched.add(channel_id)

    def watching(self, instance_id: str) -> frozenset[str]:
        return frozenset(self._watching.get(instance_id, ()))

    def skips_live(self, instance_id: str, payload: dict[str, Any]) -> bool:
        """Whether *payload* — a channel item — is not pushed to
        *instance_id*'s ring socket because it does not watch the channel
        (the ring holds it). A fan-out checks this BEFORE scheduling a push,
        so a 10 000-seat channel costs a set lookup per non-watching seat,
        not a coroutine (v_97)."""
        return self._ring_skips(instance_id, payload)

    def _ring_skips(self, instance_id: str, payload: dict[str, Any]) -> bool:
        """A channel item a socket does not take live:

        * a ring socket that does not watch the channel — the ring holds it
          for the household's next fetch;
        * a v_96 socket (no ``channel_ring`` in its hello) and an item a
          v_97 household published (``ring_class`` on the frame): that
          household sends a v_96 member household the legacy event as well,
          and the v_96 household could only drop the v2 item (M6)."""
        if instance_id not in self._by_instance or payload.get("type") != "relay":
            return False
        if instance_id not in self._ring:
            return RING_CLASS_FIELD in payload
        channel_id = payload.get("channel_id")
        if not isinstance(channel_id, str):
            return False
        if "seq" not in payload or "ring_id" not in payload:
            # Not from a ring (an older node in a mixed cluster, a channel
            # that vanished mid-append): nothing to fetch it from later.
            return False
        return channel_id not in self._watching.get(instance_id, ())

    # ─── Push ─────────────────────────────────────────────────────────────

    async def send(self, instance_id: str, payload: dict[str, Any]) -> bool:
        """:meth:`send_direct`, except that a channel item a ring socket
        does not watch is not pushed — and reported delivered (``True``):
        the ring holds it, so no caller queues an offline copy for it."""
        if self._ring_skips(instance_id, payload):
            return True
        return await self.send_direct(instance_id, payload)

    async def send_direct(self, instance_id: str, payload: dict[str, Any]) -> bool:
        """Push a JSON frame to *instance_id* — as a ``ws_binary1`` binary
        frame when that socket asked for one and the frame carries a listed
        ciphertext (:mod:`socialhome.domain.ws_binary_frame`), else as text.

        Returns ``True`` on successful send, ``False`` when no socket is
        registered or the send failed (in which case the dead socket is
        evicted and closed, and the caller queues the frame or treats the
        household as unreachable). A cancellation of the caller propagates.
        """
        ws = self._by_instance.get(instance_id)
        if ws is None or ws.closed:
            return False
        if not self.takes(instance_id, payload.get("type")):
            # A label-gated frame to a socket that never listed the label:
            # undelivered, so the caller tries another household.
            return False
        binary = self._binary_frame(instance_id, payload)
        if binary is not None:
            return await self._push(instance_id, ws, binary, payload)
        try:
            # Inside the guard on purpose: an unencodable frame used to escape
            # ``send`` as a TypeError, past the fan-out gather, and out of
            # the relay handler as a 500. A frame we cannot
            # serialise is simply undeliverable — report it like any other
            # failed push.
            raw = _dumps(payload)
            msg = raw.decode()
        except TypeError as exc:
            # The socket is healthy — this is a payload bug, so do NOT evict it.
            log.warning(
                "gfs.ws.send: unserialisable frame for instance=%s: %s",
                self._who(instance_id),
                exc,
            )
            return False
        return await self._push(instance_id, ws, msg, payload, size=len(raw))

    def takes_media(self, instance_id: str) -> bool:
        """Whether *instance_id*'s socket is here and opens binary relay
        media frames (``envelope_media`` in its hello)."""
        return self.is_connected(instance_id) and instance_id in self._envelope_media

    async def send_media(self, instance_id: str, body: bytes) -> bool:
        """Push one binary relay media body (v_87) to *instance_id* as a
        BINARY message, unchanged — only to a socket that listed
        ``envelope_media``. Same contract as :meth:`send`: ``False`` when
        there is no such socket, it is backed up, or the push failed (the
        socket is then evicted and closed) or stalled (only dropped, see
        :data:`WS_MEDIA_SEND_TIMEOUT_S`); never raises, except a
        cancellation of the caller."""
        ws = self._by_instance.get(instance_id)
        if ws is None or ws.closed or instance_id not in self._envelope_media:
            return False
        if self._unsent.get(ws, 0) > WS_MEDIA_MAX_BUFFERED_BYTES:
            log.debug(
                "gfs.ws.send_media: %s is backed up — media deferred",
                self._who(instance_id),
            )
            return False
        return await self._push(
            instance_id,
            ws,
            body,
            {"type": ENVELOPE_MEDIA_FRAME_KIND},
            timeout_s=WS_MEDIA_SEND_TIMEOUT_S,
            evict_on_stall=False,
        )

    def _binary_frame(self, instance_id: str, payload: dict[str, Any]) -> bytes | None:
        """The binary form of *payload* for this socket, or ``None`` (text)."""
        if instance_id not in self._binary:
            return None
        try:
            return encode_binary_frame(payload, dumps=_dumps)
        except TypeError:
            # Unencodable: the text path reports it (and keeps the socket).
            return None

    async def _push(
        self,
        instance_id: str,
        ws: web.AsyncWebSocket,
        frame: str | bytes,
        payload: dict[str, Any],
        *,
        size: int | None = None,
        timeout_s: float | None = None,
        evict_on_stall: bool = True,
    ) -> bool:
        """Send one frame (``str``: text, ``bytes``: binary) under the stall
        timeout; count it, or evict AND close a dead / stalled socket so the
        household reconnects (a stalled media push, ``evict_on_stall=False``,
        is only dropped). A cancellation is the caller's: it propagates and
        leaves the socket registered. *size* is the frame's byte count
        (``len(frame)`` by default)."""
        if size is None:
            size = len(frame)
        try:
            sending = self._send_counted(ws, frame, size)
            async with asyncio.timeout(
                WS_SEND_TIMEOUT_S if timeout_s is None else timeout_s
            ):
                # Shielded: the server writes a handed-over frame whatever
                # happens to this caller, so its bytes count as unsent until
                # the send itself completes.
                await asyncio.shield(sending)
            self.fanout_stats.record(frame_kind(payload), size)
            return True
        except TimeoutError:
            if not evict_on_stall:
                log.debug(
                    "gfs.ws.send_media stalled instance=%s — dropped, socket kept",
                    self._who(instance_id),
                )
                return False
            log.debug(
                "gfs.ws.send stalled instance=%s — evicting", self._who(instance_id)
            )
            await self._evict(instance_id, ws, "send-timeout")
            return False
        except Exception as exc:
            log.debug(
                "gfs.ws.send failed instance=%s — evicting: %s",
                self._who(instance_id),
                exc,
                exc_info=True,
            )
            await self._evict(instance_id, ws, "send-failed")
            return False

    def _send_counted(
        self, ws: web.AsyncWebSocket, frame: str | bytes, size: int
    ) -> asyncio.Future[None]:
        """Hand *frame* to *ws*, its *size* counted in :attr:`_unsent` until
        the socket wrote it (or failed)."""
        send = ws.send_text(frame) if isinstance(frame, str) else ws.send_bytes(frame)
        task = asyncio.ensure_future(send)
        self._unsent[ws] = self._unsent.get(ws, 0) + size

        def _sent(done: asyncio.Future[None]) -> None:
            left = self._unsent.get(ws, 0) - size
            if left > 0:
                self._unsent[ws] = left
            else:
                self._unsent.pop(ws, None)
            if not done.cancelled():
                done.exception()  # retrieved: a failure is handled by _push

        task.add_done_callback(_sent)
        return task

    async def broadcast(self, payload: dict[str, Any]) -> int:
        """Send *payload* to every connected client socket.

        Returns the number delivered. Iterates a snapshot of instance ids
        so eviction during send (a dead socket dropped by :meth:`send`)
        can't mutate the dict mid-iteration.
        """
        delivered = 0
        for instance_id in list(self._by_instance.keys()):
            if await self.send(instance_id, payload):
                delivered += 1
        return delivered

    async def _evict(
        self, instance_id: str, ws: web.AsyncWebSocket, reason: str
    ) -> None:
        """Drop *ws* from the registry and close it in the background
        (:data:`EVICT_SEND_FAILED_CODE`), so the household reconnects and
        drains its queue. The close is scheduled first: whatever happens to
        this caller, the socket never stays open but unregistered."""
        task = asyncio.get_running_loop().create_task(
            self._close_evicted(instance_id, ws, reason),
            name="gfs-ws-close-evicted",
        )
        self._closing.add(task)
        task.add_done_callback(self._closing.discard)
        await self._forget(instance_id, ws)

    async def _close_evicted(
        self, instance_id: str, ws: web.AsyncWebSocket, reason: str
    ) -> None:
        """Close an evicted socket; never raises.

        Bounded too: after a stall the close frame queues behind the same
        paused transport, so a close that does not finish in time drops the
        connection outright — exactly what a stalled peer needs."""
        try:
            async with asyncio.timeout(WS_SEND_TIMEOUT_S):
                await ws.close(code=EVICT_SEND_FAILED_CODE, reason=reason)
        except TimeoutError:
            ws.abort()
        except Exception as exc:
            log.debug(
                "gfs.ws: closing evicted socket %s failed: %s",
                self._who(instance_id),
                exc,
                exc_info=True,
            )

    async def _forget(self, instance_id: str, ws: web.AsyncWebSocket) -> None:
        """Drop *ws* and its labels if it is *instance_id*'s current socket."""
        async with self._lock:
            if self._by_instance.get(instance_id) is ws:
                self._by_instance.pop(instance_id, None)
                self._binary.discard(instance_id)
                self._media_serve.discard(instance_id)
                self._envelope_media.discard(instance_id)
                self._ring.discard(instance_id)
                self._watching.pop(instance_id, None)
