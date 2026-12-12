"""WebSocketManager — fan-out of in-process events to connected clients (§5.3).

The frontend opens a single WebSocket against ``/api/ws`` with its
bearer token. The manager keeps a per-user set of connections and
exposes:

* :meth:`broadcast_to_user` — fan to all of one user's sockets
  (e.g. their own browser + mobile + desktop tabs).
* :meth:`broadcast_to_users` — fan to a set of users
  (e.g. all members of a space when a post lands).
* :meth:`broadcast_all` — fan to every connected session
  (rare — used by admin maintenance broadcasts).

The manager has no knowledge of *which* events to send — that is the
job of :class:`socialhome.services.realtime_service.RealtimeService`,
which subscribes to domain events on the bus and translates them into
JSON frames the frontend understands.

Closing semantics: connections are tracked weakly — when a client
closes, the WS handler removes itself via :meth:`unregister`. Stale
sockets that fail to send are dropped on the next attempt rather than
raising, so a single dead client cannot block the rest of the fan-out.
"""

from __future__ import annotations

import asyncio
import logging
from collections import defaultdict
from typing import Any

import nbjson
from aiohttp import WSCloseCode, web

from ..security import sanitise_for_api

log = logging.getLogger(__name__)


class WebSocketManager:
    """Per-user registry of live WebSocket sessions."""

    __slots__ = ("_active_conv", "_by_user", "_lock")

    def __init__(self) -> None:
        # ``set`` so duplicate registrations are idempotent.
        self._by_user: dict[str, set[web.WebSocketResponse]] = defaultdict(set)
        # Per-session "I have this DM thread open right now" marker. The
        # SPA emits ``{type: 'dm.active', data: {conversation_id}}`` on
        # mount of a DM thread and ``conversation_id=null`` on unmount /
        # tab blur. ``NotificationService.on_dm_message_created`` reads
        # this to skip the bell row + device push when the receiver is
        # actively watching the thread — the message itself still
        # renders via the regular DM broadcast, but the notification
        # noise that the user would have to clear manually is gone.
        self._active_conv: dict[web.WebSocketResponse, str | None] = {}
        self._lock = asyncio.Lock()

    # ─── Lifecycle ────────────────────────────────────────────────────────

    async def register(self, user_id: str, ws: web.WebSocketResponse) -> None:
        async with self._lock:
            self._by_user[user_id].add(ws)
            self._active_conv.setdefault(ws, None)
        log.debug("ws.register: user=%s total=%d", user_id, self.connection_count())

    async def unregister(self, user_id: str, ws: web.WebSocketResponse) -> None:
        async with self._lock:
            sessions = self._by_user.get(user_id)
            if sessions is not None:
                sessions.discard(ws)
                if not sessions:
                    self._by_user.pop(user_id, None)
            self._active_conv.pop(ws, None)
        log.debug("ws.unregister: user=%s total=%d", user_id, self.connection_count())

    # ─── Inspection ───────────────────────────────────────────────────────

    def connection_count(self) -> int:
        return sum(len(s) for s in self._by_user.values())

    def session_count_for_user(self, user_id: str) -> int:
        return len(self._by_user.get(user_id, set()))

    def connected_users(self) -> set[str]:
        return set(self._by_user.keys())

    # ─── Active-conversation tracking ─────────────────────────────────────

    async def set_active_conversation(
        self,
        user_id: str,
        ws: web.WebSocketResponse,
        conversation_id: str | None,
    ) -> None:
        """Mark *ws* as actively viewing *conversation_id* (or clear).

        The session must already be registered; otherwise this is a
        no-op (a stale ``dm.active`` frame from a tab whose registration
        already tore down).
        """
        async with self._lock:
            if ws not in self._active_conv:
                return
            self._active_conv[ws] = conversation_id

    def is_user_active_in_conversation(
        self,
        user_id: str,
        conversation_id: str,
    ) -> bool:
        """Return True if *user_id* has any session focused on
        *conversation_id*. Driven by the SPA's ``dm.active`` frame.

        Multi-tab semantics: if **any** of the user's tabs has the
        thread open, the user counts as "viewing" — so a DM that
        arrives while one tab is on the thread and another is on the
        feed won't fire a notification on either tab. That matches
        what users expect ("I'm in the conversation, don't ping me")
        and avoids the fiddly "which tab has focus" question that
        ``Document.hasFocus`` doesn't answer reliably across browsers.
        """
        sessions = self._by_user.get(user_id)
        if not sessions:
            return False
        return any(self._active_conv.get(ws) == conversation_id for ws in sessions)

    # ─── Fan-out ──────────────────────────────────────────────────────────

    async def broadcast_to_user(self, user_id: str, payload: dict[str, Any]) -> int:
        """Send a JSON frame to every connection for *user_id*.

        Returns the number of sockets that successfully received the
        message. Failed sockets are dropped from the registry so they
        don't block subsequent fan-outs.
        """
        sessions = list(self._by_user.get(user_id, set()))
        if not sessions:
            return 0
        return await self._send_many(user_id, sessions, payload)

    async def broadcast_to_users(
        self,
        user_ids: list[str] | set[str],
        payload: dict[str, Any],
    ) -> int:
        """Fan a frame to many users in parallel."""
        if not user_ids:
            return 0
        results = await asyncio.gather(
            *(self.broadcast_to_user(uid, payload) for uid in user_ids),
            return_exceptions=True,
        )
        return sum(r for r in results if isinstance(r, int))

    async def broadcast_all(self, payload: dict[str, Any]) -> int:
        """Send to every connected session (admin-broadcast)."""
        return await self.broadcast_to_users(list(self._by_user.keys()), payload)

    # ─── Shutdown ─────────────────────────────────────────────────────────

    async def close_all(self, *, timeout: float = 5.0) -> None:
        """Close every registered WebSocket with a GOING_AWAY frame.

        Wired into the app's ``on_shutdown`` hook. aiohttp doesn't
        cancel pending request handlers on shutdown — without this,
        each handler sits in ``async for msg in ws`` forever and the
        process hangs on Ctrl-C until every browser tab is closed by
        hand. Sending the close frame unblocks the iterator, the
        handler's ``finally`` runs (which calls
        :meth:`unregister`), and the task exits.

        Bounded by ``timeout`` so a misbehaving client can't extend
        shutdown indefinitely.
        """
        async with self._lock:
            sockets = [ws for sessions in self._by_user.values() for ws in sessions]
        if not sockets:
            return
        log.info("ws.close_all: closing %d sockets", len(sockets))
        await _close_sockets(
            sockets, WSCloseCode.GOING_AWAY, b"server shutting down", timeout
        )

    async def close_user(self, user_id: str, *, timeout: float = 5.0) -> int:
        """Close every live session of *user_id* — a deprovisioned person's
        open tab must not keep receiving frames after their token stopped
        signing in. The handlers' ``finally`` unregisters them. Returns how
        many sockets were closed."""
        async with self._lock:
            sockets = list(self._by_user.get(user_id, set()))
        if sockets:
            await _close_sockets(
                sockets, WSCloseCode.POLICY_VIOLATION, b"signed out", timeout
            )
        return len(sockets)

    # ─── Internal ─────────────────────────────────────────────────────────

    async def _send_many(
        self,
        user_id: str,
        sessions: list[web.WebSocketResponse],
        payload: dict[str, Any],
    ) -> int:
        msg = nbjson.dumps(
            sanitise_for_api(payload),
            default=str,
            option=nbjson.OPT_PASSTHROUGH_DATETIME,
        ).decode()
        delivered = 0
        dead: list[web.WebSocketResponse] = []
        for ws in sessions:
            if ws.closed:
                dead.append(ws)
                continue
            try:
                await ws.send_str(msg)
                delivered += 1
            except ConnectionResetError, RuntimeError, asyncio.CancelledError:
                dead.append(ws)
            except Exception as exc:  # defensive
                log.debug("ws send failed user=%s: %s", user_id, exc, exc_info=True)
                dead.append(ws)
        if dead:
            async with self._lock:
                live = self._by_user.get(user_id, set())
                for ws in dead:
                    live.discard(ws)
                if not live:
                    self._by_user.pop(user_id, None)
        return delivered


async def _close_sockets(
    sockets: list[web.WebSocketResponse],
    code: WSCloseCode,
    message: bytes,
    timeout: float,
) -> None:
    """Close *sockets* with *code*, bounded by *timeout*; never raises."""

    async def _close(ws: web.WebSocketResponse) -> None:
        try:
            await ws.close(code=code, message=message)
        except Exception as exc:  # defensive — closing should not raise
            log.debug("ws close failed: %s", exc, exc_info=True)

    try:
        await asyncio.wait_for(
            asyncio.gather(*(_close(ws) for ws in sockets), return_exceptions=True),
            timeout=timeout,
        )
    except TimeoutError:
        log.warning("ws: %.1fs timeout — some sockets did not close cleanly", timeout)
