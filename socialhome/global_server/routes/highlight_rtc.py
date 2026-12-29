"""Public-viewer WebRTC signalling for the public-highlight flow.

These endpoints are anonymous on purpose — a non-Social-Home browser
can hit them without any Ed25519 key. Authentication is the share
token: the offer body must carry an ``(instance_id, highlight_id, token)``
triple that resolves to a live publication via
:class:`HighlightPublicationRegistry`.

The offer is stored in the same :class:`GfsRtcSession` table used by
SH↔SH sync (so the SDP plumbing stays shared) and is *also* pushed to
the author's SH over the existing GFS↔SH WebSocket as a
``highlight_signal`` frame. The author's SH replies with an SDP answer
via the signed :class:`HighlightRtcAnswerView`; the browser polls
:class:`HighlightRtcSessionView` until the answer + ICE list arrive.

**In a cluster** (spec §24.10) a session lives in the memory of the node
that took the offer (or the relay GET), and nowhere else. Its id names that
node (:mod:`..node_route`), so the load balancer routes every later request
of the session there — no shared session state, no media byte crossing
nodes. The author's household may hold its socket on another node: the
pushes to it go through :class:`..cluster_relay.ClusterRelayFanOut`, which
forwards them once to the other nodes when this one has no socket for the
author. A request naming a session this node does not hold answers 404 (the
viewer then falls back to the relay; see ``docs/protocol/highlights_public.md``).
"""

from __future__ import annotations

import asyncio
import logging
import re
import secrets

from wirehawk import web

from ...webrtc_ice import make_turn_credential
from .. import app_keys as K
from ..cluster_relay import HIGHLIGHT_SIGNAL_FRAME_TYPE
from ..public_unavailable import unavailable_response
from .base import GfsBaseView
from .rtc import _rtc_authenticate, authenticate_relay_stream

log = logging.getLogger(__name__)

#: How long the guest's relay GET waits for the author SH to start
#: streaming before giving up with the uniform 503. Matches the viewer's
#: WebRTC poll budget so the fallback doesn't hang far longer than the
#: primary. Only this branch waits: every other failure answers the same 503
#: at once (no latency floor — see :mod:`..public_unavailable`).
RELAY_AUTHOR_CONNECT_TIMEOUT_SECONDS: float = 30.0

#: Author body is read in chunks this size and piped straight to the
#: guest — independent of the framing chunk size (pure byte passthrough).
RELAY_READ_CHUNK_BYTES: int = 64 * 1024

#: Body cap for an SDP offer / answer: a browser's or household's session
#: description with its candidates is a few KiB; 64 KiB leaves headroom.
SDP_BODY_MAX_BYTES: int = 64 * 1024


#: A viewer key is a base64url raw P-256 point (65 bytes → 87 chars).
_VIEWER_KEY_RE = re.compile(r"[A-Za-z0-9_-]{86,88}")


def _viewer_key(value: object) -> str | None:
    """The viewer's ephemeral public key, passed to the author verbatim when
    it has the right shape — never stored, never logged."""
    if isinstance(value, str) and _VIEWER_KEY_RE.fullmatch(value):
        return value
    return None


async def _token_matches(
    view: GfsBaseView, instance_id: str, highlight_id: str, token: str
) -> bool:
    """True iff ``token`` resolves to a live publication of exactly
    ``(instance_id, highlight_id)``.

    ``False`` folds unknown / revoked / expired tokens, an unpublished
    highlight and a URL mixing a valid token with another id into one
    answer the callers map to the uniform reply (:func:`_refuse`). Whether
    the author's household is connected is decided by delivering the signal
    to it (:func:`_signal_author`), which maps "no node holds its socket" to
    the same uniform reply after the same cluster round.
    """
    registry = view.svc(K.gfs_highlight_pub_service_key)
    resolved = await registry.resolve_token(token)
    return (
        resolved is not None
        and resolved.publication.instance_id == instance_id
        and resolved.publication.highlight_id == highlight_id
    )


async def _refuse(view: GfsBaseView) -> web.Response:
    """The uniform reply for a link that does not resolve, sent after the
    same cluster round a delivery to an author connected nowhere waits for
    (:meth:`..cluster_relay.ClusterRelayFanOut.wait_like_undelivered`) — so
    in a cluster too, never-valid, revoked and offline take the same time."""
    await view.svc(K.gfs_cluster_fan_out_key).wait_like_undelivered()
    return unavailable_response()


async def _signal_author(view: GfsBaseView, instance_id: str, fields: dict) -> bool:
    """Push a ``highlight_signal`` to the author's household and say whether
    a socket took it — the one on this node, or (in a cluster) one another
    node holds (:meth:`..cluster_relay.ClusterRelayFanOut.deliver_to_household`)."""
    fan_out = view.svc(K.gfs_cluster_fan_out_key)
    return await fan_out.deliver_to_household(
        instance_id, {"type": HIGHLIGHT_SIGNAL_FRAME_TYPE, **fields}
    )


def _not_here(view: GfsBaseView, scoped_id: str) -> web.Response:
    """The 404 for a session or relay this node does not hold — logged (once
    a minute) when its id names another node, i.e. the balancer did not
    route by it (:class:`..node_route.MisrouteWarning`)."""
    view.svc(K.gfs_misroute_key).check(scoped_id)
    return web.json_response({"error": "not_found"}, status=404)


# ─── Public viewer surface (anonymous) ───────────────────────────────────


class HighlightRtcOfferView(GfsBaseView):
    """``POST /gfs/highlight_rtc/offer`` — viewer initiates signalling.

    Body: ``{instance_id, highlight_id, token, sdp}``. No signature — the
    token + the URL-segment match against ``gfs_highlight_tokens`` is the
    auth path. We push a ``highlight_signal`` frame to the author's WS so
    its :class:`HighlightSignalingHandler` knows to answer.
    """

    async def post(self) -> web.Response:
        body = await self.body_or_400(SDP_BODY_MAX_BYTES)
        instance_id = str(body.get("instance_id") or "")
        highlight_id = str(body.get("highlight_id") or "")
        token = str(body.get("token") or "")
        sdp = str(body.get("sdp") or "")
        if not (instance_id and highlight_id and token and sdp):
            return web.json_response(
                {"error": "missing_fields"},
                status=422,
            )
        if not await _token_matches(self, instance_id, highlight_id, token):
            return await _refuse(self)

        rtc = self.svc(K.gfs_rtc_key)
        session_id = await rtc.offer(instance_id, sdp, client=self.client_bucket())
        if session_id is None:
            return unavailable_response()
        # Push the signalling offer to the author's WS so its
        # ``HighlightSignalingHandler`` can spin up an answerer peer. No
        # socket on any node → the author is offline: no session, the
        # uniform reply.
        delivered = await _signal_author(
            self,
            instance_id,
            {
                "kind": "offer",
                "session_id": session_id,
                "highlight_id": highlight_id,
                "token": token,
                "sdp": sdp,
                # The viewer's ephemeral key: the author seals who shared
                # the highlight to it (opaque to us; shape-checked only).
                "vk": _viewer_key(body.get("vk")),
            },
        )
        if not delivered:
            rtc.drop(session_id)
            return unavailable_response()
        return web.json_response({"session_id": session_id}, status=201)


class HighlightRtcSessionView(GfsBaseView):
    """``GET /gfs/highlight_rtc/session/{session_id}`` — viewer polls for answer."""

    async def get(self) -> web.Response:
        session_id = self.match("session_id")
        rtc = self.svc(K.gfs_rtc_key)
        session = rtc.get_session(session_id)
        if session is None:
            return _not_here(self, session_id)
        return web.json_response(
            {
                "session_id": session.session_id,
                "answer_sdp": session.answer_sdp,
                "ice_candidates": session.ice_candidates,
            }
        )


class HighlightRtcViewerIceView(GfsBaseView):
    """``POST /gfs/highlight_rtc/ice/viewer`` — viewer pushes an ICE candidate."""

    async def post(self) -> web.Response:
        body = await self.body_or_400()
        session_id = str(body.get("session_id") or "")
        candidate = body.get("candidate") or {}
        if not session_id or not isinstance(candidate, dict):
            return web.json_response({"error": "invalid"}, status=422)
        rtc = self.svc(K.gfs_rtc_key)
        session = rtc.get_session(session_id)
        if session is None:
            return _not_here(self, session_id)
        # Not stored: the viewer polls the AUTHOR's candidates. Counted, so
        # one session cannot make us push without bound.
        if not rtc.count_viewer_ice(session_id):
            return web.json_response({"error": "too_many_candidates"}, status=429)
        # Forward to the author so the answerer peer learns the remote ICE
        # list as it streams in — via the cluster when its socket is on
        # another node (fire-and-forget, like the push it replaces).
        await self.svc(K.gfs_cluster_fan_out_key).push_to_household(
            session.initiator_id,
            {
                "type": HIGHLIGHT_SIGNAL_FRAME_TYPE,
                "kind": "ice",
                "session_id": session_id,
                "candidate": candidate,
            },
        )
        return web.json_response({"status": "ok"})


# ─── GFS-relay fallback (anon guest GET ⇄ signed author stream) ───────────


class HighlightRelayStreamView(GfsBaseView):
    """``GET /gfs/highlight_rtc/relay/{instance_id}/{highlight_id}`` — anon.

    Fallback for when the guest can't open a direct WebRTC DataChannel.
    Auth is the same share ``token`` (query param) the offer flow uses.
    We register a transient relay channel, push a ``relay_offer`` to the
    author over the WS, wait for the author to start streaming, then pipe
    the author's framed bytes straight to this chunked response. The GFS
    stores nothing — it is a pure passthrough for already-public content.
    """

    async def get(self) -> web.StreamResponse:
        instance_id = self.match("instance_id")
        highlight_id = self.match("highlight_id")
        token = self.request.query.get("token", "")
        if not token:
            return web.json_response({"error": "missing_token"}, status=422)

        if not await _token_matches(self, instance_id, highlight_id, token):
            return await _refuse(self)

        bridge = self.svc(K.gfs_relay_bridge_key)
        relay_id = bridge.create(
            target_instance_id=instance_id,
            scope=highlight_id,
            client=self.client_bucket(),
        )
        if relay_id is None:
            return unavailable_response()
        channel = bridge.get(relay_id)
        assert channel is not None  # just created

        # The relay id names THIS node, so the author's upload is routed to
        # the node holding this GET — the bytes never cross nodes.
        delivered = await _signal_author(
            self,
            instance_id,
            {
                "kind": "relay_offer",
                "relay_id": relay_id,
                "highlight_id": highlight_id,
                "token": token,
                "vk": _viewer_key(self.request.query.get("vk")),
            },
        )
        if not delivered:
            bridge.close(relay_id)
            return unavailable_response()

        # Hold the request until the author actually starts streaming, so a
        # stalled author yields a clean 503 rather than an empty 200 body.
        try:
            await asyncio.wait_for(
                channel.connected.wait(),
                timeout=RELAY_AUTHOR_CONNECT_TIMEOUT_SECONDS,
            )
        except TimeoutError:
            bridge.close(relay_id)
            return unavailable_response()

        resp = web.AsyncStreamResponse(
            status=200,
            headers={
                "Content-Type": "application/octet-stream",
                "Cache-Control": "no-store",
            },
        )
        await resp.prepare(self.request)
        try:
            async for chunk in bridge.consume(relay_id):
                await resp.write(chunk)
        finally:
            bridge.close(relay_id)
        await resp.write_eof()
        return resp


class HighlightRelayUploadView(GfsBaseView):
    """``POST /gfs/highlight_rtc/relay-stream/{relay_id}`` — author streams.

    Signed via the header-based :func:`authenticate_relay_stream`; the
    request body is the raw framed byte stream. We feed it chunk-by-chunk
    into the bridge channel the guest GET is draining. Authority guard:
    the relay's target instance must equal the authenticated signer.
    """

    async def post(self) -> web.Response:
        result = await authenticate_relay_stream(self)
        if isinstance(result, web.Response):
            return result
        instance_id = result
        relay_id = self.match("relay_id")
        bridge = self.svc(K.gfs_relay_bridge_key)
        channel = bridge.get(relay_id)
        if channel is None:
            return _not_here(self, relay_id)
        if channel.target_instance_id != instance_id:
            return web.json_response({"error": "forbidden"}, status=403)
        if not bridge.claim(relay_id):
            # A second upload (a duplicated relay_offer) would interleave
            # its bytes into the guest's stream.
            return web.json_response({"error": "already_streaming"}, status=409)
        # A live passthrough with no byte cap of its own (it is paced by the
        # guest reading it, and ends when that guest leaves): exempt from
        # the server's 1 MiB body cap and its limit on a body's total time.
        self.request.set_max_body_size(0)
        self.request.set_body_total_timeout(None)
        try:
            async for chunk in self.request.content.iter_chunked(
                RELAY_READ_CHUNK_BYTES
            ):
                if not await bridge.feed(relay_id, chunk):
                    # Guest hung up — stop reading the upload early.
                    break
        finally:
            await bridge.finish(relay_id)
        return web.json_response({"status": "ok"})


# ─── Author surface (signed) ─────────────────────────────────────────────


class HighlightRtcAnswerView(GfsBaseView):
    """``POST /gfs/highlight_rtc/answer`` — author returns the SDP answer.

    Body: ``{instance_id, session_id, sdp, signature}`` — signed with
    the author SH's Ed25519 key, verified by the shared
    :func:`_rtc_authenticate` middleware.
    """

    async def post(self) -> web.Response:
        result = await _rtc_authenticate(self, max_bytes=SDP_BODY_MAX_BYTES)
        if isinstance(result, web.Response):
            return result
        body, instance_id = result
        session_id = str(body.get("session_id") or "")
        sdp = str(body.get("sdp") or "")
        if not session_id or not sdp:
            return web.json_response({"error": "missing_fields"}, status=422)
        rtc = self.svc(K.gfs_rtc_key)
        session = rtc.get_session(session_id)
        if session is None:
            return _not_here(self, session_id)
        # Authority guard: only the instance the offer was pushed to
        # may answer this session.
        if session.initiator_id != instance_id:
            return web.json_response({"error": "forbidden"}, status=403)
        await rtc.answer(session_id, sdp)
        return web.json_response({"status": "ok"})


class HighlightRtcAuthorIceView(GfsBaseView):
    """``POST /gfs/highlight_rtc/ice/author`` — author pushes an ICE candidate
    back to the GFS so the viewer's poll picks it up."""

    async def post(self) -> web.Response:
        result = await _rtc_authenticate(self)
        if isinstance(result, web.Response):
            return result
        body, instance_id = result
        session_id = str(body.get("session_id") or "")
        candidate = body.get("candidate") or {}
        if not session_id or not isinstance(candidate, dict):
            return web.json_response({"error": "invalid"}, status=422)
        rtc = self.svc(K.gfs_rtc_key)
        session = rtc.get_session(session_id)
        if session is None:
            return _not_here(self, session_id)
        if session.initiator_id != instance_id:
            return web.json_response({"error": "forbidden"}, status=403)
        if not await rtc.ice_candidate(session_id, candidate):
            return web.json_response({"error": "too_many_candidates"}, status=429)
        return web.json_response({"status": "ok"})


# ─── ICE servers helper ─────────────────────────────────────────────────


class HighlightIceServersView(GfsBaseView):
    """``GET /gfs/highlights/ice-servers`` — STUN/TURN for the anonymous viewer.

    The viewer fetches this right before it builds its one
    ``RTCPeerConnection``. STUN comes from ``[webrtc] stun_urls``. TURN is
    offered only when the operator set BOTH ``turn_url`` and ``turn_secret``,
    and then with a credential minted for this one answer (TURN REST API,
    coturn ``use-auth-secret``): ``username = "<expiry>:<random id>"``,
    ``credential = base64(HMAC-SHA1(turn_secret, username))``, valid for
    ``turn_ttl_seconds``. The secret never leaves the server, the random id
    links no two answers, and a scraped credential dies at its expiry — the
    page is CORS-readable from the pinned viewer's origin
    (``..viewer_cors``), so a static credential here would be an open
    relay for anyone. ``ttl`` (seconds) tells the viewer how long the TURN
    entry stays usable: it fetches a fresh one for each connection.
    Per-IP rate-limited (:func:`..public.build_ice_servers_rate_limit`) and
    never cached (``Cache-Control: no-store``).
    """

    async def get(self) -> web.Response:
        config = self.svc(K.gfs_config_key)
        servers: list[dict] = [
            {"urls": [url]} for url in config.stun_urls if url.strip()
        ]
        body: dict = {"servers": servers}
        if config.turn_url.strip() and config.turn_secret:
            username, credential = make_turn_credential(
                config.turn_secret,
                f"gfs-viewer-{secrets.token_hex(8)}",
                ttl_seconds=config.turn_ttl_seconds,
            )
            servers.append(
                {
                    "urls": [config.turn_url.strip()],
                    "username": username,
                    "credential": credential,
                }
            )
            body["ttl"] = config.turn_ttl_seconds
        response = web.json_response(body)
        response.headers["Cache-Control"] = "no-store"
        return response
