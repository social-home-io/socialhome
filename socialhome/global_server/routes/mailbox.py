"""Anonymous GFS mailboxes — tickets, register + claim socket (GFS redesign PR 1).

* ``POST /gfs/mailbox/register`` — pin a mailbox key with proof of
  possession (:meth:`GfsMailboxService.register`). ``200 {"status":
  "registered", "mailbox_id"}`` for a new and an existing mailbox alike;
  ``400`` malformed / unknown ``sig_suite`` / stale ``ts`` / id not the
  key's hash, ``403`` bad signature, ``409`` replayed nonce or an id an
  instance holds, ``429`` per-address limits. A NEW mailbox also needs
  ``ticket_suite`` + ``ticket`` (one RFC 9577 token, base64url): ``400``
  unknown suite, ``403`` ``invalid_ticket`` / ``stale_ticket_key``, ``409``
  ``ticket_spent``.
* ``POST /gfs/mailbox/unregister`` — drop a mailbox, signed by its key
  (:meth:`GfsMailboxService.unregister`; redesign PR 2, the household left
  the space): ``{sig_suite, mailbox_id, gfs_instance_id, ts, nonce, sig}``.
  ``200 {"status": "unregistered"}`` for a deleted mailbox, an unknown one,
  a wrong signature and a replay alike (no oracle); ``400`` malformed /
  unknown ``sig_suite`` / stale ``ts``, ``403`` ``wrong_gfs``. A claim
  socket this node holds for a deleted mailbox is closed (``4410``).
* ``POST /gfs/mailbox/tickets`` — a registered household's signed request
  for blind-signed tickets (:meth:`MailboxTicketService.issue`): ``200
  {"suite", "issuer_key_id", "responses"}``; ``403`` unknown / unsigned /
  inactive, ``409`` ``stale_issuer_key``, ``429`` ``ticket_quota``.
* ``GET /gfs/mailbox/ws`` — the anonymous claim socket, separate from the
  identified ``/gfs/ws``. The server speaks first::

      → {"type": "mailbox_challenge", "challenge": "<b64url 32 B>",
         "gfs_instance_id": "<id>", "sig_suites": ["ed25519"]}
      ← {"type": "mailbox_claim", "mailbox_id": "<id>", "sig_suite": "ed25519",
         "sig": "<b64url>", "accepts": ["envelope_media", ...]}
      → {"type": "mailbox_claimed"}

  then queued and live frames for that ONE mailbox: ``{"type": "envelope",
  "sealed": {...}}`` text frames and, when ``accepts`` lists
  ``envelope_media``, binary ``\\x00SHR`` media frames unchanged. A second
  claim on the same socket is ignored (one mailbox per socket — a shared
  socket would link a household's spaces live). Unknown mailbox and wrong
  key close alike with ``4401 auth-failed`` after the same work; an unknown
  ``sig_suite`` with ``4401 unsupported-suite``; no claim within
  :data:`CLAIM_TIMEOUT_SECONDS` with ``4408``. A newer claim of the same
  mailbox replaces the older socket (``4409``). The server pings every
  30 s, inside Cloudflare's 100 s idle timeout.

No route logs the mailbox id: an application log line next to the
access log's address would tie the two together.
"""

from __future__ import annotations

import asyncio
import logging
import secrets

import nbjson
from wirehawk import web
from wirehawk.web import WebSocketConfig, WSMsgType

from ... import crypto
from ...domain.gfs_hello_accepts import (
    ACCEPTS_ENVELOPE_MEDIA,
    ACCEPTS_WS_BINARY1,
    parse_accepts,
)
from ...domain.gfs_mailbox import (
    FRAME_MAILBOX_CHALLENGE,
    FRAME_MAILBOX_CLAIM,
    FRAME_MAILBOX_CLAIMED,
    SUPPORTED_MAILBOX_SIG_SUITES,
    UnsupportedMailboxSigSuite,
    validate_mailbox_sig_suite,
)
from .. import app_keys as K
from ..mailboxes import MailboxRefused
from .base import GfsBaseView
from .ws import (
    WS_AUTH_FAILED_REASON,
    WS_CLOSE_AUTH_FAILED,
    WS_CLOSE_HELLO_TIMEOUT,
    WS_CLOSE_PROTOCOL_VIOLATION,
)

log = logging.getLogger(__name__)

#: How long the claim may take after the challenge went out.
CLAIM_TIMEOUT_SECONDS: float = 5.0
#: The largest frame a mailbox client sends (its claim).
CLAIM_MAX_MSG_BYTES: int = 4096
#: Largest registration body (a ticket is ~470 base64 characters).
REGISTER_MAX_BODY_BYTES: int = 2048
#: Close code of a claim socket whose mailbox was unregistered ("gone").
WS_CLOSE_MAILBOX_UNREGISTERED: int = 4410
#: Largest ticket request body (64 blinded requests of ~350 characters).
TICKETS_MAX_BODY_BYTES: int = 32 * 1024
#: Protocol-level ping interval — inside Cloudflare's 100 s WS idle timeout.
MAILBOX_WS_HEARTBEAT_S: float = 30.0
#: The claim socket: that ping (a dead peer dropped when its pong is half an
#: interval late, as aiohttp's ``heartbeat`` did) and the inbound frame cap.
MAILBOX_WS_CONFIG = WebSocketConfig(
    ping_interval=MAILBOX_WS_HEARTBEAT_S,
    ping_timeout=MAILBOX_WS_HEARTBEAT_S / 2,
    max_message_size=CLAIM_MAX_MSG_BYTES,
)
#: How often a held claim socket checks whether the UTC day changed (the
#: stamp itself is written at most once a day).
MAILBOX_CLAIM_REFRESH_S: float = 3600.0


async def _keep_claimed(svc, mailbox_id: str, ws: web.AsyncWebSocket, day: int) -> None:
    """Re-stamp ``last_claim_at`` once a day while *ws* stays open; a failed
    write is logged (without the id) and retried at the next tick."""
    while not ws.closed:
        await asyncio.sleep(MAILBOX_CLAIM_REFRESH_S)
        if ws.closed:
            return
        try:
            day = await svc.refresh_claim(mailbox_id, day)
        except Exception as exc:
            log.warning("gfs.mailbox.ws: claim refresh failed: %r", exc, exc_info=True)


class MailboxRegisterView(GfsBaseView):
    """``POST /gfs/mailbox/register``."""

    async def post(self) -> web.Response:
        svc = self.svc(K.gfs_mailbox_service_key)
        if not svc.enabled:
            raise web.HTTPNotFound()
        raw = await self.bounded_raw(REGISTER_MAX_BODY_BYTES)
        try:
            body = nbjson.loads(raw)
        except ValueError:
            return web.json_response({"error": "invalid_json"}, status=400)
        resolver = self.svc(K.gfs_client_ip_key)
        try:
            mailbox_id = await svc.register(
                body, client_bucket=resolver.bucket(self.request)
            )
        except MailboxRefused as exc:
            resp = web.json_response({"error": exc.error}, status=exc.status)
            if exc.status == 429:
                resp.headers["Retry-After"] = "3600"
            return resp
        return web.json_response({"status": "registered", "mailbox_id": mailbox_id})


class MailboxUnregisterView(GfsBaseView):
    """``POST /gfs/mailbox/unregister``."""

    async def post(self) -> web.Response:
        svc = self.svc(K.gfs_mailbox_service_key)
        if not svc.enabled:
            raise web.HTTPNotFound()
        raw = await self.bounded_raw(REGISTER_MAX_BODY_BYTES)
        try:
            body = nbjson.loads(raw)
        except ValueError:
            return web.json_response({"error": "invalid_json"}, status=400)
        try:
            deleted = await svc.unregister(body)
        except MailboxRefused as exc:
            return web.json_response({"error": exc.error}, status=exc.status)
        if deleted:
            await _close_claim_socket(
                self.svc(K.gfs_mailbox_ws_registry_key), body["mailbox_id"]
            )
        # The same answer whether anything was deleted (no oracle).
        return web.json_response({"status": "unregistered"})


async def _close_claim_socket(registry, mailbox_id: str) -> None:
    """Close the claim socket this node holds for an unregistered mailbox
    (its serve loop then unregisters it); never raises, never logs the id."""
    await registry.close_one(
        mailbox_id, code=WS_CLOSE_MAILBOX_UNREGISTERED, reason="unregistered"
    )


class MailboxWebSocketView(web.AsyncView):
    """``GET /gfs/mailbox/ws`` — the anonymous claim socket."""

    async def get(self) -> web.StreamResponse | None:
        app = self.request.app
        svc = app[K.gfs_mailbox_service_key]
        if not svc.enabled:
            raise web.HTTPNotFound()
        # Reserve the address's socket slot BEFORE the upgrade (an
        # unclaimed socket holds one for at most the claim timeout).
        slot = svc.acquire_socket(app[K.gfs_client_ip_key].bucket(self.request))
        if slot is None:
            resp = web.json_response({"error": "too_many_sockets"}, status=429)
            resp.headers["Retry-After"] = "60"
            return resp
        try:
            await self._serve(app, svc)
        finally:
            svc.release_socket(slot)
        return None

    async def _serve(self, app: web.Application, svc) -> None:
        ws = await self.request.websocket(config=MAILBOX_WS_CONFIG)
        claimed = await self._claim(ws, svc)
        if claimed is None:
            return
        mailbox_id, accepts = claimed
        registry = app[K.gfs_mailbox_ws_registry_key]
        # Stamped before the client hears "claimed", so the idle sweep can
        # never race a fresh claim.
        day = await svc.note_claimed(mailbox_id)
        await ws.send_json({"type": FRAME_MAILBOX_CLAIMED})
        await registry.register(
            mailbox_id,
            ws,
            binary=ACCEPTS_WS_BINARY1 in accepts,
            envelope_media=ACCEPTS_ENVELOPE_MEDIA in accepts,
        )
        keeper: asyncio.Task[None] | None = None
        try:
            # A socket held for weeks must not be swept while connected:
            # re-stamp the claim once a day while it stays open.
            keeper = asyncio.create_task(
                _keep_claimed(svc, mailbox_id, ws, day), name="gfs-mailbox-keep"
            )
            # Queued envelopes first (awaited, in order), then media in its
            # own background task — the relay's drain does both.
            await app[K.gfs_envelope_relay_key].drain(mailbox_id)
            async for _msg in ws:
                # Nothing is expected from the client after its claim: a
                # second claim is ignored (one mailbox per socket), pings
                # are handled by the server. The loop ends on CLOSE / ERROR.
                pass
        except asyncio.CancelledError:
            raise
        except Exception:
            log.warning("gfs.mailbox.ws: socket loop failed", exc_info=True)
        finally:
            if keeper is not None:
                keeper.cancel()
            await registry.unregister(mailbox_id, ws)
        return

    async def _claim(
        self, ws: web.AsyncWebSocket, svc
    ) -> tuple[str, tuple[str, ...]] | None:
        challenge = crypto.b64url_encode(secrets.token_bytes(32))
        await ws.send_json(
            {
                "type": FRAME_MAILBOX_CHALLENGE,
                "challenge": challenge,
                "gfs_instance_id": svc.gfs_instance_id,
                "sig_suites": sorted(SUPPORTED_MAILBOX_SIG_SUITES),
            }
        )
        try:
            msg = await ws.receive(timeout=CLAIM_TIMEOUT_SECONDS)
        except TimeoutError:
            await ws.close(code=WS_CLOSE_HELLO_TIMEOUT, reason="claim-timeout")
            return None
        if msg.type is not WSMsgType.TEXT:
            await ws.close(code=WS_CLOSE_PROTOCOL_VIOLATION, reason="claim-required")
            return None
        try:
            claim = nbjson.loads(msg.data or "")
        except nbjson.JSONDecodeError:
            await ws.close(code=WS_CLOSE_PROTOCOL_VIOLATION, reason="claim-not-json")
            return None
        if not isinstance(claim, dict) or claim.get("type") != FRAME_MAILBOX_CLAIM:
            await ws.close(code=WS_CLOSE_PROTOCOL_VIOLATION, reason="claim-required")
            return None
        try:
            validate_mailbox_sig_suite(claim.get("sig_suite"))
        except UnsupportedMailboxSigSuite:
            await ws.close(code=WS_CLOSE_AUTH_FAILED, reason="unsupported-suite")
            return None
        mailbox_id = await svc.verify_claim(claim, challenge)
        if mailbox_id is None:
            await ws.close(code=WS_CLOSE_AUTH_FAILED, reason=WS_AUTH_FAILED_REASON)
            return None
        return mailbox_id, parse_accepts(claim.get("accepts"))


class MailboxTicketsView(GfsBaseView):
    """``POST /gfs/mailbox/tickets`` — a registered household's daily batch
    of blind-signed registration tickets (:mod:`..mailbox_tickets`)."""

    async def post(self) -> web.Response:
        svc = self.svc(K.gfs_mailbox_tickets_key)
        if not svc.enabled:
            raise web.HTTPNotFound()
        raw = await self.bounded_raw(TICKETS_MAX_BODY_BYTES)
        try:
            body = nbjson.loads(raw)
        except ValueError:
            return web.json_response({"error": "invalid_json"}, status=400)
        try:
            result = await svc.issue(body)
        except MailboxRefused as exc:
            resp = web.json_response({"error": exc.error}, status=exc.status)
            if exc.status == 429:
                resp.headers["Retry-After"] = "3600"
            return resp
        return web.json_response(result)
