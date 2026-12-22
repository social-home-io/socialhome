"""SH-side persistent WebSocket client for one paired GFS (spec §24.12).

The GFS is publicly reachable, so an SH instance opens a long-lived
``wss://`` connection to it for receiving relay events the GFS pushes.
SH→GFS calls (listing, channel requests, report, appeal) keep using the
existing REST endpoints in :class:`GfsConnectionService` — request /
response semantics fit those calls and a WS RPC envelope would only add
``request_id`` bookkeeping.

Lifecycle:

* :meth:`start` spawns the connect-and-listen loop in a background task.
* :meth:`stop` signals the loop to exit and awaits it (≤5 s).
* The loop reconnects with exponential backoff
  ``[1, 2, 4, 8, 30]`` seconds (clamped to the last value).
* On each connect: sends the signed hello frame
  ``{type:"hello", instance_id, ts, sig}``; thereafter dispatches every
  inbound ``{type:"relay", ...}`` frame to the injected ``on_relay``
  callable.

Heartbeat is WebSocket-protocol-level (``WebSocketConfig(ping_interval=30,
ping_timeout=15)``, aiohttp's old ``heartbeat=30``). After
the hello the SH sends only the v_97 channel-ring frames (``channel_watch``
/ ``channel_fetch``, :meth:`GfsWebSocketClient.send_frame`) to a GFS that
proved ``channel_ring``; the ring's answers and the position of every relay
item go to ``on_ring`` (:mod:`socialhome.services.channel_ring_client`).
"""

from __future__ import annotations

import asyncio
import logging
import math
import time
from collections.abc import Awaitable, Callable
from typing import cast

import nbjson
from wirehawk import (
    ConnectError,
    ConnectionClosedError,
    TimeoutException,
    TLSError,
    WebSocketConfig,
    WebSocketError,
    WebSocketHandshakeError,
    WirehawkError,
    WSMsgType,
)
from wirehawk.client import AsyncClient, AsyncWebSocket

from ..crypto import b64url_encode, sign_ed25519
from ..domain.gfs_channel import (
    CHANNEL_FETCH_DONE_FRAME,
    CHANNEL_GAP_FRAME,
    CHANNEL_HEADS_FRAME,
)
from ..domain.gfs_hello_accepts import OUR_HELLO_ACCEPTS
from ..domain.gfs_space_media_on_demand import SPACE_MEDIA_REQUEST_FRAME
from ..domain.relay_media_frame import is_relay_media_body
from ..domain.ws_binary_frame import InvalidBinaryFrame, decode_binary_frame
from ..federation.inbound_validator import LoggedRefusal

log = logging.getLogger(__name__)

#: Errors that mean "the GFS is down, unreachable or dropped the socket"
#: (aiohttp's ``ClientConnectionError`` family, plus a WebSocket the peer
#: or an oversize frame closed): logged as one line, no traceback.
_GFS_UNREACHABLE: tuple[type[BaseException], ...] = (
    ConnectError,
    ConnectionClosedError,
    TimeoutException,
    TLSError,
    WebSocketError,
    OSError,
    TimeoutError,
)

#: aiohttp's ``heartbeat=30``: a ping every 30 s, and a peer whose pong
#: has not come 15 s later is dead.
_PING_INTERVAL_S: float = 30.0
_PING_TIMEOUT_S: float = _PING_INTERVAL_S / 2

#: The in-process frame type a binary relay media frame (v_87) is handed to
#: the envelope handler under. Never on a wire: the GFS sends the raw bytes.
ENVELOPE_MEDIA_FRAME: str = "envelope_media"

#: Seconds between two "refused media frames" WARNINGs (each reports how
#: many were refused since the last one). A refused media frame is an
#: expected outcome — replayed, tampered, over a budget — never a traceback.
MEDIA_REFUSED_WARN_INTERVAL_S: float = 60.0


RECONNECT_DELAYS: tuple[float, ...] = (1.0, 2.0, 4.0, 8.0, 30.0)

#: v_97 — the in-process key ``on_ring`` reads on a relay item: whether
#: ``on_relay`` took it (``False``: dropped over a budget, or it raised).
#: Never on a wire.
RING_TAKEN_FIELD: str = "_taken"

#: v_97 — the in-process frame ``on_ring`` gets when a session (re)opens:
#: the GFS forgot this socket's watches. Never on a wire.
RING_CONNECTED_FRAME: str = "ring_connected"

#: v_97 — the channel ring's answers to this household (heads pings, the end
#: of a fetch page, a gap), handed to ``on_ring``.
RING_ANSWER_FRAMES: frozenset[str] = frozenset(
    {CHANNEL_HEADS_FRAME, CHANNEL_FETCH_DONE_FRAME, CHANNEL_GAP_FRAME}
)

# WebSocket close codes the GFS uses to reject a hello (see
# ``global_server/routes/ws.py``): auth failure / hello timeout / protocol
# violation. A close with one of these codes means re-pairing or a config
# fix is required — the loop must back off, not reset its retry counter.
_AUTH_CLOSE_CODES: frozenset[int] = frozenset({4401, 4408, 4400})


def _sanitize_close_reason(reason: str | None) -> str | None:
    """Sanitize a GFS-controlled WebSocket close reason before use.

    The reason flows into logs (``last_auth_error``) and is later rendered in
    the SPA, so a malicious/compromised GFS could embed newlines or control
    characters (log-injection — forged log lines) or an overlong string. Strip
    non-printable chars (incl. newlines) and cap the length.
    """
    if not reason:
        return None
    cleaned = "".join(ch for ch in reason if ch.isprintable())
    cleaned = cleaned.strip()
    return cleaned[:80] or None


def _to_ws_url(http_url: str) -> str:
    """Convert ``http(s)://host`` to the matching ``ws(s)://host/gfs/ws``."""
    base = http_url.rstrip("/")
    if base.startswith("https://"):
        return "wss://" + base[len("https://") :] + "/gfs/ws"
    if base.startswith("http://"):
        return "ws://" + base[len("http://") :] + "/gfs/ws"
    return base + "/gfs/ws"


class GfsWebSocketClient:
    """One persistent SH→GFS WebSocket connection.

    ``on_relay`` is invoked once per inbound ``relay`` frame; it must not
    raise — exceptions are caught and logged so a single bad frame cannot
    tear the loop down.
    """

    __slots__ = (
        "_connected_event",
        "_gfs_url",
        "_instance_id",
        "_media_refused",
        "_media_warned_at",
        "_on_connected",
        "_on_envelope",
        "_on_follow_changed",
        "_on_highlight_signal",
        "_on_moment_public",
        "_on_relay",
        "_on_ring",
        "_on_space_media_request",
        "_reconnect_delays",
        "_session_factory",
        "_signing_key",
        "_stop",
        "_task",
        "_ws",
        "last_auth_error",
    )

    def __init__(
        self,
        *,
        gfs_url: str,
        instance_id: str,
        signing_key: bytes,
        session_factory: Callable[[], AsyncClient],
        on_relay: Callable[[dict], Awaitable[bool | None]],
        on_highlight_signal: Callable[[dict], Awaitable[None]] | None = None,
        on_moment_public: Callable[[dict], Awaitable[None]] | None = None,
        on_follow_changed: Callable[[dict], Awaitable[None]] | None = None,
        on_envelope: Callable[[dict], Awaitable[None]] | None = None,
        on_connected: Callable[[], Awaitable[None]] | None = None,
        on_space_media_request: Callable[[dict], Awaitable[None]] | None = None,
        on_ring: Callable[[dict], Awaitable[None]] | None = None,
        reconnect_delays: tuple[float, ...] = RECONNECT_DELAYS,
    ) -> None:
        self._gfs_url = gfs_url
        self._instance_id = instance_id
        self._signing_key = signing_key
        self._session_factory = session_factory
        self._on_relay = on_relay
        self._on_highlight_signal = on_highlight_signal
        self._on_moment_public = on_moment_public
        self._on_follow_changed = on_follow_changed
        self._on_envelope = on_envelope
        self._on_connected = on_connected
        #: v_87 — media frames refused since the last WARNING, and when it was.
        self._media_refused = 0
        self._media_warned_at = -math.inf
        #: v_83 — a GFS asks this household for a space blob a reader missed.
        self._on_space_media_request = on_space_media_request
        #: v_97 — the channel ring's answers and the ring position of every
        #: relay item (after ``on_relay`` handled it).
        self._on_ring = on_ring
        self._reconnect_delays = reconnect_delays
        self._stop = asyncio.Event()
        self._task: asyncio.Task | None = None
        self._connected_event = asyncio.Event()
        # The WebSocket of the live session, if any. ``stop()`` closes it so
        # the receive loop wakes up at once — without this, a connected
        # client sat in ``ws.receive()`` (which never looks at ``_stop``)
        # until ``stop()``'s 5 s wait ran out and it cancelled the task.
        self._ws: AsyncWebSocket | None = None
        # Last GFS-supplied reason for an auth-related close (e.g.
        # "auth-failed"; GFS builds before the oracle fix sent the split
        # "unknown-instance" / "bad-signature"). ``None`` while the link is
        # healthy; set on a 4401/4408/4400 close so the supervisor/UI can
        # surface "re-pair may be required" instead of a silent reconnect
        # hammer. Cleared once a session is confirmed live.
        self.last_auth_error: str | None = None

    def attach_ring_handler(self, handler: Callable[[dict], Awaitable[None]]) -> None:
        """Late-bound — the v_97 channel-ring client."""
        self._on_ring = handler

    def attach_highlight_signal_handler(
        self,
        handler: Callable[[dict], Awaitable[None]],
    ) -> None:
        """Late-bound wiring for the §highlights_public answerer.

        The :class:`HighlightSignalingHandler` is constructed after the WS
        client (it depends on the federation signing key + an
        HTTP client that come online during ``app._on_startup``);
        this lets startup attach the handler without re-creating the
        client.
        """
        self._on_highlight_signal = handler

    def attach_space_media_request_handler(
        self, handler: Callable[[dict], Awaitable[None]]
    ) -> None:
        """Late-bound — the v_83 holder side (``space_media_request``)."""
        self._on_space_media_request = handler

    def attach_moment_public_handler(
        self,
        handler: Callable[[dict], Awaitable[None]],
    ) -> None:
        """Late-bound wiring for the §Momentum-public inbound handler.

        Receives ``incoming_public_moment`` and
        ``incoming_public_moment_delete`` frames pushed by the GFS
        broker, ``moment_key`` (v_62 — a followed author's sealed
        moment content key), ``moment_delete_certs`` (v_66) and
        ``moment_reaction`` (v_68 — a follower's sealed reaction to a local
        author's public moment). The handler verifies the envelope's
        signature, opens it, and persists the moment locally with
        ``received_via='gfs'``.
        """
        self._on_moment_public = handler

    def attach_follow_changed_handler(
        self,
        handler: Callable[[dict], Awaitable[None]],
    ) -> None:
        """Receive the author-side public-moment notices from the GFS:
        ``follow_changed`` (someone followed or unfollowed a local author)
        and ``moment_key_request`` (v_62 — a follower household needs the
        author's moment key). The author's household answers both by
        sealing its key to the follower."""
        self._on_follow_changed = handler

    def attach_envelope_handler(
        self,
        handler: Callable[[dict], Awaitable[None]],
    ) -> None:
        """Late-bound wiring for the §D2b invite-bootstrap inbound leg.

        The GFS pushes an ``envelope`` frame when another household sealed a
        blob addressed to this one — an invite redeem from a stranger, or the
        issuer's sealed reply. The frame carries only ``{type, sealed}``: the
        relay knows the recipient and nothing else, and everything the
        handler needs (who sent it, which space, which token) is inside the
        ciphertext. The :class:`~socialhome.federation.invite_token_redeem
        .SpaceInviteTokenRedeemCoordinator` is wired after the WS client, so
        this lets startup attach it without re-creating the client.
        """
        self._on_envelope = handler

    # ─── Lifecycle ────────────────────────────────────────────────────────

    async def start(self) -> None:
        """Start the background connect-and-listen loop. Idempotent."""
        if self._task is not None and not self._task.done():
            return
        self._stop.clear()
        self._connected_event.clear()
        self._task = asyncio.create_task(
            self._loop(),
            name=f"gfs-ws-client[{self._instance_id}->{self._gfs_url}]",
        )

    async def stop(self) -> None:
        """Stop the loop and wait for it to exit."""
        self._stop.set()
        ws = self._ws
        if ws is not None and not ws.closed:
            # Wake the receive loop: a close yields a CLOSED message, the
            # loop sees ``_stop`` and returns cleanly instead of being
            # cancelled mid-frame after the timeout below.
            await ws.close()
        if self._task is not None:
            try:
                await asyncio.wait_for(self._task, timeout=5.0)
            except TimeoutError, asyncio.CancelledError:
                self._task.cancel()
            self._task = None

    async def send_frame(self, frame: dict) -> bool:
        """Send one application frame on the live session (v_97: a
        channel-ring ``channel_watch`` / ``channel_fetch``). ``False`` when
        there is no live session or the send failed — the caller retries on
        the next connect."""
        ws = self._ws
        if ws is None or ws.closed:
            return False
        try:
            await ws.send_text(nbjson.dumps(frame).decode())
        except (ConnectionError, RuntimeError, WirehawkError) as exc:
            log.info("gfs.ws.client: send to %s failed: %s", self._gfs_url, exc)
            return False
        return True

    @property
    def connected(self) -> bool:
        """``True`` while a WebSocket is currently open."""
        return self._connected_event.is_set()

    def is_alive(self) -> bool:
        """``True`` while the connect-and-listen loop task is running.

        Distinct from :attr:`connected` — ``connected`` means a WebSocket is
        currently open, whereas ``is_alive`` means the background loop task
        itself is still running (it may be between reconnect attempts with no
        socket open). The supervisor uses this to detect a loop that died
        (uncaught error / cancellation) and restart the client.
        """
        return self._task is not None and not self._task.done()

    # ─── Internals ────────────────────────────────────────────────────────

    async def _loop(self) -> None:
        attempt = 0
        ws_url = _to_ws_url(self._gfs_url)
        while not self._stop.is_set():
            try:
                await self._run_once(ws_url)
                # Clean disconnect from the server side counts as a retry —
                # we want to come back up.
                attempt = 0
            except _GfsWsAuthFailure as exc:
                # Persist the reason for the supervisor/UI, then fall through
                # WITHOUT resetting ``attempt`` so the backoff keeps widening
                # — an always-rejecting GFS must not be hammered.
                self.last_auth_error = exc.reason or f"code={exc.code}"
                log.warning(
                    "gfs.ws.client: auth rejected by %s — %s (re-pair may be "
                    "required); backing off",
                    self._gfs_url,
                    self.last_auth_error,
                )
            except WebSocketHandshakeError as exc:
                # The GFS answered and refused the upgrade: not "down" but
                # a proxy or a setup to fix, so it keeps its traceback.
                log.info(
                    "gfs.ws.client: connection to %s failed: refused with HTTP %s",
                    self._gfs_url,
                    exc.status_code,
                    exc_info=True,
                )
            except _GFS_UNREACHABLE as exc:
                # A GFS that is down or unreachable is an expected state —
                # one line, no traceback (the loop retries with backoff).
                log.info(
                    "gfs.ws.client: connection to %s failed: %s: %s",
                    self._gfs_url,
                    type(exc).__name__,
                    exc,
                )
            except Exception as exc:
                log.info(
                    "gfs.ws.client: connection to %s failed: %s",
                    self._gfs_url,
                    exc,
                    exc_info=True,
                )

            if self._stop.is_set():
                return
            delay = self._reconnect_delays[
                min(attempt, len(self._reconnect_delays) - 1)
            ]
            attempt += 1
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=delay)
                return  # _stop fired — exit loop
            except TimeoutError:
                continue

    async def _run_once(self, ws_url: str) -> None:
        """One connect-attempt cycle. Returns on clean disconnect; raises on error."""
        session = self._session_factory()
        ws = await session.websocket(
            ws_url,
            config=WebSocketConfig(
                ping_interval=_PING_INTERVAL_S,
                ping_timeout=_PING_TIMEOUT_S,
                max_message_size=4 * 1024 * 1024,
            ),
        )
        async with ws:
            self._ws = ws
            await ws.send_json(self._build_hello())
            self._connected_event.set()
            # v_97 — before any frame of this session: the watches go again.
            await self._ring({"type": RING_CONNECTED_FRAME})
            if self._on_connected is not None:
                try:
                    await self._on_connected()
                except Exception as exc:  # defensive — never tear the loop down
                    log.warning(
                        "gfs.ws.client: on_connected handler raised for %s: %s",
                        self._gfs_url,
                        exc,
                        exc_info=True,
                    )
            # Explicit ``receive()`` loop (not ``async for``): a
            # server-initiated close ends ``async for`` WITHOUT yielding a
            # CLOSE message, so the auth-close code was never observed and the
            # loop reconnected at the floor delay forever. ``receive()`` yields
            # the CLOSE/CLOSING/CLOSED frame whose ``.reason`` carries the GFS's
            # reason string and whose ``ws.close_code`` is the auth code.
            try:
                auth_window_open = self.last_auth_error is not None
                while not self._stop.is_set():
                    if auth_window_open:
                        # The GFS rejects a bad hello within milliseconds. If
                        # nothing (frame OR close) arrives within the grace
                        # window, the hello was accepted — clear the stale
                        # reason. This avoids depending on the GFS proactively
                        # sending a frame (it may stay quiet on a healthy link).
                        try:
                            msg = await ws.receive(timeout=0.5)
                        except TimeoutError:
                            self.last_auth_error = None
                            auth_window_open = False
                            continue
                    else:
                        msg = await ws.receive()
                    if msg.type == WSMsgType.TEXT:
                        # A real frame proves the GFS accepted the hello — the
                        # auth window is closed, so clear any stale reason.
                        self.last_auth_error = None
                        auth_window_open = False
                        await self._on_text(cast(str, msg.data))
                    elif msg.type == WSMsgType.BINARY:
                        self.last_auth_error = None
                        auth_window_open = False
                        await self._on_binary(cast(bytes, msg.data))
                    elif msg.type in (
                        WSMsgType.CLOSE,
                        WSMsgType.CLOSING,
                        WSMsgType.CLOSED,
                    ):
                        code = ws.close_code
                        if code in _AUTH_CLOSE_CODES:
                            reason = _sanitize_close_reason(
                                msg.reason if isinstance(msg.reason, str) else None
                            )
                            raise _GfsWsAuthFailure(code, reason)
                        # Clean / normal close → let the caller reset backoff
                        # and reconnect promptly.
                        self.last_auth_error = None
                        break
                    elif msg.type == WSMsgType.ERROR:
                        log.warning(
                            "gfs.ws.client: socket error on %s: %s",
                            self._gfs_url,
                            ws.exception(),
                        )
                        break
            finally:
                self._ws = None
                self._connected_event.clear()

    async def _on_text(self, raw: str) -> None:
        try:
            frame = nbjson.loads(raw)
        except nbjson.JSONDecodeError:
            log.warning(
                "gfs.ws.client: ignoring malformed JSON frame from %s",
                self._gfs_url,
            )
            return
        if not isinstance(frame, dict):
            return
        await self._on_frame(frame, size=len(raw), kind="chars")

    async def _on_binary(self, data: bytes) -> None:
        """A ``ws_binary1`` frame: the ciphertext string is rebuilt exactly
        (:func:`decode_binary_frame`) BEFORE anything verifies a signature
        over it, then the frame is dispatched like a text one. A malformed
        frame is dropped with one line, never a traceback.

        A binary relay media frame (v_87, ``\\x00SHR`` — its first byte is
        ``0``, a ``ws_binary1`` frame's is its version ``1``) goes to the
        envelope handler as ``{type: "envelope_media", body}``, in process
        only, so it rides the same per-connection wiring as a sealed
        envelope (:meth:`GfsRelayInbound.handle_frame`)."""
        if is_relay_media_body(data):
            await self._on_frame(
                {"type": ENVELOPE_MEDIA_FRAME, "body": bytes(data)},
                size=len(data),
                kind="bytes",
            )
            return
        try:
            frame = decode_binary_frame(data)
        except InvalidBinaryFrame as exc:
            log.warning(
                "gfs.ws.client: ignoring malformed binary frame from %s: %s",
                self._gfs_url,
                exc,
            )
            return
        await self._on_frame(frame, size=len(data), kind="bytes")

    def _note_media_refused(self, exc: Exception) -> None:
        """Count a refused relay media frame; WARN at most once a minute,
        with the count and the last reason, never a traceback."""
        self._media_refused += 1
        now = time.monotonic()
        if now - self._media_warned_at < MEDIA_REFUSED_WARN_INTERVAL_S:
            return
        log.warning(
            "gfs.ws.client: %d relayed media frame(s) refused from %s in the "
            "last minute (last: %s)",
            self._media_refused,
            self._gfs_url,
            exc,
        )
        self._media_refused = 0
        self._media_warned_at = now

    async def _on_frame(self, frame: dict, *, size: int, kind: str) -> None:
        frame_type = frame.get("type")
        # Received frame size, for measuring what each GFS frame costs a
        # follower (the GFS counts the same per kind in its admin overview).
        log.debug(
            "gfs.ws.client: frame type=%r event=%r %s=%d from %s",
            frame_type,
            frame.get("event_type"),
            kind,
            size,
            self._gfs_url,
        )
        if frame_type == "highlight_signal":
            if self._on_highlight_signal is None:
                log.debug(
                    "gfs.ws.client: dropping highlight_signal — no handler attached on %s",
                    self._gfs_url,
                )
                return
            try:
                await self._on_highlight_signal(frame)
            except Exception as exc:  # defensive
                log.warning(
                    "gfs.ws.client: on_highlight_signal handler raised for %s: %s",
                    self._gfs_url,
                    exc,
                    exc_info=True,
                )
            return
        if frame_type in (
            "incoming_public_moment",
            "incoming_public_moment_delete",
            "moment_key",
            "moment_delete_certs",
            # v_68 — a follower's sealed reaction to a local author.
            "moment_reaction",
            # v_69 — an author's encrypted reaction totals.
            "incoming_public_moment_counts",
        ):
            if self._on_moment_public is None:
                log.debug(
                    "gfs.ws.client: dropping %s — no handler attached on %s",
                    frame_type,
                    self._gfs_url,
                )
                return
            try:
                await self._on_moment_public(frame)
            except Exception as exc:  # defensive
                log.warning(
                    "gfs.ws.client: on_moment_public handler raised for %s: %s",
                    self._gfs_url,
                    exc,
                    exc_info=True,
                )
            return
        if frame_type in ("follow_changed", "moment_key_request"):
            if self._on_follow_changed is None:
                return
            try:
                await self._on_follow_changed(frame)
            except Exception as exc:  # defensive
                log.warning(
                    "gfs.ws.client: on_follow_changed handler raised for %s: %s",
                    self._gfs_url,
                    exc,
                    exc_info=True,
                )
            return
        if frame_type in ("envelope", ENVELOPE_MEDIA_FRAME):
            if self._on_envelope is None:
                # WARNING, not DEBUG: the relay DELETED its queue row to
                # hand us this frame, so dropping it here loses the
                # envelope for good — an invite redeem that never
                # completes, or a space event that silently never
                # arrives. A missing handler is a wiring bug on this
                # household, and it has to be visible in an ordinary log.
                log.warning(
                    "gfs.ws.client: dropping a relayed envelope from %s — no "
                    "handler is attached, so this frame is lost (the "
                    "connection server has already dequeued it)",
                    self._gfs_url,
                )
                return
            try:
                await self._on_envelope(frame)
            except ValueError as exc:
                if frame_type != ENVELOPE_MEDIA_FRAME and isinstance(
                    exc, LoggedRefusal
                ):
                    # A refusal its pipeline step already logged — e.g. a
                    # household we dropped moments ago that sealed this
                    # before it learned, or a sender whose member card has
                    # not reached us yet around a seating. A handled drop,
                    # not a WARNING with a traceback — the inbox route and
                    # the DataChannel treat it the same.
                    log.debug(
                        "gfs.ws.client: envelope via %s refused: %s",
                        self._gfs_url,
                        exc,
                    )
                    return
                if frame_type != ENVELOPE_MEDIA_FRAME:
                    log.warning(
                        "gfs.ws.client: on_envelope handler raised for %s: %s",
                        self._gfs_url,
                        exc,
                        exc_info=True,
                    )
                    return
                self._note_media_refused(exc)
            except Exception as exc:  # defensive
                # The message names the rejection ("replay detected",
                # "signature verification failed"), never the blob.
                log.warning(
                    "gfs.ws.client: on_envelope handler raised for %s: %s",
                    self._gfs_url,
                    exc,
                    exc_info=True,
                )
            return
        if frame_type == SPACE_MEDIA_REQUEST_FRAME:
            # v_83 — the GFS asks for a space blob a reader missed.
            if self._on_space_media_request is None:
                return
            try:
                await self._on_space_media_request(frame)
            except Exception as exc:  # defensive
                log.warning(
                    "gfs.ws.client: space media request handler raised for %s: %s",
                    self._gfs_url,
                    exc,
                    exc_info=True,
                )
            return
        if frame_type == "server_info_updated":
            # The GFS renamed itself. Re-run the same refresh the reconnect
            # path uses (re-fetch GET /gfs/info → update display_name) so we
            # pull the authoritative name rather than trusting the frame.
            if self._on_connected is not None:
                try:
                    await self._on_connected()
                except Exception as exc:  # defensive — never tear the loop down
                    log.warning(
                        "gfs.ws.client: on_connected handler raised for %s: %s",
                        self._gfs_url,
                        exc,
                        exc_info=True,
                    )
            return
        if frame_type in RING_ANSWER_FRAMES:
            await self._ring(frame)
            return
        if frame_type != "relay":
            log.debug(
                "gfs.ws.client: ignoring non-relay frame type=%r",
                frame_type,
            )
            return
        try:
            taken = await self._on_relay(frame)
        except Exception as exc:  # defensive
            log.warning(
                "gfs.ws.client: on_relay handler raised for %s: %s",
                self._gfs_url,
                exc,
                exc_info=True,
            )
            taken = False
        if "seq" in frame:
            # v_97 — after the item was handled: its place in the ring, with
            # whether it was taken (a dropped item keeps the cursor before it).
            await self._ring({**frame, RING_TAKEN_FIELD: taken is not False})

    async def _ring(self, frame: dict) -> None:
        if self._on_ring is None:
            return
        try:
            await self._on_ring(frame)
        except Exception as exc:  # defensive
            log.warning(
                "gfs.ws.client: on_ring handler raised for %s: %s",
                self._gfs_url,
                exc,
                exc_info=True,
            )

    def _build_hello(self) -> dict:
        ts = int(time.time())
        message = f"{self._instance_id}|{ts}".encode()
        sig = sign_ed25519(self._signing_key, message)
        return {
            "type": "hello",
            "instance_id": self._instance_id,
            "ts": ts,
            "sig": b64url_encode(sig),
            # An unsigned hint. ``space_key_pull`` (#5b) still tells a GFS
            # running the legacy seat code to skip its reconnect key-repair
            # pass — since v_96 there is nothing to repair (the household
            # holds no space-keyed seat; keys arrive by federation).
            # ``ws_binary1``: push frames carrying a ciphertext may come as
            # binary frames on this connection (``_on_binary``).
            "accepts": list(OUR_HELLO_ACCEPTS),
        }


class _GfsWsAuthFailure(Exception):
    """Raised when the GFS closes the connection with an auth-related code.

    Carries the close ``code`` (one of :data:`_AUTH_CLOSE_CODES`) and the
    GFS-supplied ``reason`` string (e.g. ``"auth-failed"``, or the older
    ``"unknown-instance"`` / ``"bad-signature"``) so the loop can surface it
    on ``last_auth_error``.
    """

    def __init__(self, code: int | None, reason: str | None) -> None:
        self.code = code
        self.reason = reason
        super().__init__(f"server-closed code={code} reason={reason!r}")
