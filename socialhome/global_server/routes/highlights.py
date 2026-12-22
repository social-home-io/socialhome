"""GFS public-highlight routes (§highlights_public).

Two surfaces:

* **Signed wire endpoints** under ``/gfs/highlights/*`` and
  ``/gfs/highlight_tokens/*`` — used by author SH instances to publish,
  mint additional tokens, revoke single tokens, and unpublish. All
  bodies are Ed25519-signed and reuse the existing
  :func:`_rtc_authenticate` middleware in :mod:`global_server.routes.rtc`.
* **Public landing page** ``GET /highlight/{instance_id}/{highlight_id}/{token}`` —
  served as plain HTML to anyone with the URL. Always the same viewer
  shell (no state lookup), so the page is not an author-presence oracle;
  the viewer's offer call is where state is consulted.

The author's instance is the only entity that holds highlight bytes; this
GFS only relays SDP/ICE later.
"""

from __future__ import annotations

import logging

from wirehawk import web

from .. import app_keys as K
from ..html_page import html_response
from ..safe_embed import script_json
from .base import GfsBaseView
from .rtc import _rtc_authenticate

log = logging.getLogger(__name__)


# ─── Signed wire endpoints (author SH → GFS) ─────────────────────────────


class HighlightPublishView(GfsBaseView):
    """``POST /gfs/highlights/{highlight_id}/publish``.

    Records a fresh publication and mints the first share token.
    """

    async def post(self) -> web.Response:
        result = await _rtc_authenticate(self)
        if isinstance(result, web.Response):
            return result
        body, instance_id = result
        highlight_id = self.match("highlight_id")
        if str(body.get("highlight_id") or "") != highlight_id:
            return web.json_response(
                {"error": "highlight_id_mismatch"},
                status=422,
            )
        try:
            expires_at = int(body.get("expires_at") or 0)
        except TypeError, ValueError:
            return web.json_response({"error": "invalid_expires_at"}, status=422)
        if expires_at <= 0:
            return web.json_response({"error": "invalid_expires_at"}, status=422)
        label_raw = body.get("label")
        label = str(label_raw) if label_raw else None

        registry = self.svc(K.gfs_highlight_pub_service_key)
        # ``_rtc_authenticate`` already verified the Ed25519 signature
        # over the canonical body. PR2 will additionally cache the raw
        # signature for offline audit; for PR1 we record an empty
        # string and rely on the live-verification path to gate writes.
        token, url = await registry.record_publish(
            highlight_id=highlight_id,
            instance_id=instance_id,
            expires_at=expires_at,
            publish_signature="",
            label=label,
        )
        return web.json_response(
            {"token": token.token, "url": url, "label": token.label},
            status=201,
        )


class HighlightTokenMintView(GfsBaseView):
    """``POST /gfs/highlights/{highlight_id}/tokens`` — mint another share token
    under an existing publication."""

    async def post(self) -> web.Response:
        result = await _rtc_authenticate(self)
        if isinstance(result, web.Response):
            return result
        body, instance_id = result
        highlight_id = self.match("highlight_id")
        label_raw = body.get("label")
        label = str(label_raw) if label_raw else None

        registry = self.svc(K.gfs_highlight_pub_service_key)
        try:
            token, url = await registry.mint_token(
                highlight_id=highlight_id,
                instance_id=instance_id,
                label=label,
            )
        except LookupError:
            return web.json_response(
                {"error": "publication_not_found"},
                status=404,
            )
        return web.json_response(
            {"token": token.token, "url": url, "label": token.label},
            status=201,
        )


class HighlightTokenRevokeView(GfsBaseView):
    """``POST /gfs/highlight_tokens/{token}/revoke``."""

    async def post(self) -> web.Response:
        result = await _rtc_authenticate(self)
        if isinstance(result, web.Response):
            return result
        _body, instance_id = result
        token = self.match("token")
        registry = self.svc(K.gfs_highlight_pub_service_key)
        revoked = await registry.revoke_token(token, instance_id)
        if not revoked:
            return web.json_response({"error": "not_found"}, status=404)
        return web.json_response({"status": "ok"})


class HighlightUnpublishView(GfsBaseView):
    """``POST /gfs/highlights/{highlight_id}/unpublish`` — drop the publication
    row + every token under it (CASCADE)."""

    async def post(self) -> web.Response:
        result = await _rtc_authenticate(self)
        if isinstance(result, web.Response):
            return result
        _body, instance_id = result
        highlight_id = self.match("highlight_id")
        registry = self.svc(K.gfs_highlight_pub_service_key)
        removed = await registry.remove_publish(highlight_id, instance_id)
        if not removed:
            return web.json_response({"error": "not_found"}, status=404)
        return web.json_response({"status": "ok"})


# ─── Public landing page ─────────────────────────────────────────────────


class HighlightPublicLandingView(GfsBaseView):
    """``GET /highlight/{instance_id}/{highlight_id}/{token}`` — public viewer.

    Always serves the same viewer shell, whatever the state behind the
    URL: no token lookup, no author-presence check. The GFS must not be a
    presence (or token-validity) oracle, so a live, revoked, expired,
    never-issued or offline-author link all render identically; the
    viewer's ``POST /gfs/highlight_rtc/offer`` is the one place state is
    consulted, and it answers every non-success state with the uniform
    ``503`` (:mod:`..public_unavailable`) the viewer shows as "This isn't
    available right now."
    """

    async def get(self) -> web.Response:
        instance_id = self.match("instance_id")
        highlight_id = self.match("highlight_id")
        token = self.match("token")

        # Boot payload — the bootstrap JS reads this <script id="boot">
        # tag for the (instance_id, highlight_id, token) triple it needs to
        # POST /gfs/highlight_rtc/offer. Keeping the values inline lets the
        # JS bundle stay zero-state — no URL parsing on the client side.
        # ``script_json`` (not bare ``json.dumps``) so an instance_id /
        # highlight_id containing ``</script>`` can't break out of the
        # inline <script> block — stored XSS on this anonymous page.
        boot = script_json(
            {"instanceId": instance_id, "highlightId": highlight_id, "token": token}
        )
        body = (
            "<!doctype html><html lang='en'><head>"
            "<meta charset='utf-8'>"
            # ``<base href>`` anchors the relative ``static/...`` script src
            # below to the GFS root rather than the deep
            # ``/highlight/<inst>/<hl>/<token>`` document URL. A future
            # path-prefixed deployment rewrites this to the prefix.
            "<base href='/'>"
            "<meta name='viewport' content='width=device-width,initial-scale=1'>"
            "<title>Highlight</title>"
            "<meta property='og:title' content='A highlight shared with you'>"
            "<meta property='og:type' content='website'>"
            f"<style>{_VIEWER_CSS}</style>"
            "</head><body>"
            "<div id='root'></div>"
            f"<script id='boot' type='application/json'>{boot}</script>"
            "<script type='module' src='static/highlight_public_viewer.js'></script>"
            "</body></html>"
        )
        resp = html_response(body, inline_styles=[_VIEWER_CSS])
        # The URL and the boot JSON carry the share token — a bearer
        # credential — so neither a shared nor a browser cache may keep it.
        resp.headers["Cache-Control"] = "no-store"
        return resp


# ─── Internal helpers ────────────────────────────────────────────────────


#: The viewer page's inline ``<style>`` — admitted by its sha256 in the
#: public-page CSP (``html_page.html_response``).
_VIEWER_CSS = (
    # The colour emoji alias, for emoji only: before the generic family
    # (on Linux it resolves to DejaVu, which draws 😂 😮 😢 as outlines),
    # and limited to emoji code points so Noto Color Emoji never draws
    # digits, "#" or spaces. ``local()`` fetches nothing.
    "@font-face{font-family:'SH Color Emoji';src:local('Apple Color Emoji'),"
    "local('Segoe UI Emoji'),local('Noto Color Emoji');unicode-range:"
    "U+200D,U+20E3,U+2194-2199,U+21A9-21AA,U+231A-231B,U+2328,"
    "U+23CF,U+23E9-23F3,U+23F8-23FA,U+24C2,U+25AA-25AB,U+25B6,"
    "U+25C0,U+25FB-25FE,U+2600-27BF,U+2934-2935,U+2B05-2B07,"
    "U+2B1B-2B1C,U+2B50,U+2B55,U+3030,U+303D,U+3297,U+3299,U+FE0F,"
    "U+1F000-1FAFF,U+E0020-E007F"
    ";font-display:swap;}"
    "html,body{margin:0;padding:0;background:#111;color:#eee;"
    "font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,"
    "'SH Color Emoji',system-ui,sans-serif;height:100%;}"
    "#root{height:100vh;display:flex;}"
    ".highlight-viewer{display:flex;flex-direction:column;width:100%;"
    "max-width:560px;margin:0 auto;}"
    # Who shared it (sealed author_profile frame): picture, name, bio.
    ".highlight-author{display:flex;align-items:center;gap:12px;"
    "padding:12px 12px 0;}"
    ".highlight-author-pic{width:48px;height:48px;border-radius:50%;"
    "flex:none;object-fit:cover;background:#333;}"
    ".highlight-author-initials{display:flex;align-items:center;"
    "justify-content:center;font-weight:600;color:#ddd;}"
    ".highlight-author-text{min-width:0;}"
    ".highlight-author-name{margin:0;font-weight:600;overflow-wrap:anywhere;}"
    ".highlight-author-bio{margin:2px 0 0;color:#bbb;font-size:.9em;"
    "line-height:1.4;overflow-wrap:anywhere;}"
    ".progress{display:flex;gap:4px;padding:12px;}"
    ".progress .seg{flex:1;height:3px;background:rgba(255,255,255,.2);border-radius:2px;"
    "position:relative;overflow:hidden;}"
    ".progress .seg.done{background:rgba(255,255,255,.6);}"
    ".progress .seg.active{background:#fff;}"
    ".stage{flex:1;min-height:0;display:flex;align-items:center;justify-content:center;"
    "padding:0 12px;position:relative;}"
    ".stage img,.stage video{max-width:100%;max-height:100%;border-radius:8px;}"
    ".caption{position:absolute;bottom:24px;padding:8px 14px;"
    "background:rgba(0,0,0,.5);border-radius:8px;max-width:80%;}"
    ".highlight-error,.highlight-end{padding:24px;text-align:center;width:100%;"
    "align-self:center;}"
    ".highlight-error p{margin:0 0 16px;}"
    ".viewer-retry{min-height:44px;padding:10px 22px;border-radius:999px;"
    "border:1px solid #fff;background:#fff;color:#111;"
    "font:inherit;font-weight:600;cursor:pointer;}"
    ".viewer-retry:hover{background:#ddd;border-color:#ddd;}"
    ".viewer-retry:focus-visible{outline:2px solid #fff;outline-offset:2px;}"
    ".status{color:#aaa;font-size:.9em;text-align:center;}"
    # How the stream arrives: direct from the home, or through this server.
    ".highlight-transport{margin:8px 12px 12px;color:#aaa;font-size:.8em;"
    "text-align:center;}"
    # The stream closed before its end: what came plays, plus this note.
    ".highlight-incomplete{display:flex;flex-wrap:wrap;align-items:center;"
    "justify-content:center;gap:8px 12px;margin:12px;padding:8px 12px;"
    "border-radius:8px;background:rgba(255,255,255,.08);color:#ddd;"
    "font-size:.9em;text-align:center;}"
    ".highlight-incomplete p{margin:0;}"
    ".highlight-end>p{margin:0;}"
    ".moment-text{margin:12px;white-space:pre-wrap;overflow-wrap:anywhere;line-height:1.5;}"
    # A state's first line ("This isn't available right now") and the
    # "Trying again in 30 s" note under Try again.
    ".viewer-title{font-weight:600;font-size:1.15em;}"
    ".viewer-note{color:#aaa;font-size:.85em;}"
    ".highlight-error .viewer-note{margin:12px 0 0;}"
    # The control bar under the stage: previous, pause / play, next, mute
    # (every button >= 44 px; ``viewer_playback.tsx``).
    ".viewer-controls{display:flex;align-items:center;"
    "justify-content:center;gap:12px;padding:12px 12px 0;}"
    ".viewer-ctl{display:inline-flex;align-items:center;"
    "justify-content:center;width:48px;height:48px;padding:0;"
    "border-radius:50%;border:1px solid rgba(255,255,255,.35);"
    "background:rgba(255,255,255,.08);color:#fff;cursor:pointer;}"
    ".viewer-ctl:hover{border-color:#fff;}"
    ".viewer-ctl-main{width:56px;height:56px;background:#fff;"
    "border-color:#fff;color:#111;}"
    ".viewer-ctl:focus-visible,.viewer-link:focus-visible{outline:2px solid #fff;"
    "outline-offset:3px;}"
    "[dir=rtl] .viewer-flip{transform:scaleX(-1);}"
    # The current segment fills over the frame, paused with the player;
    # under prefers-reduced-motion it just lights up.
    ".progress .seg.active.filling{background:rgba(255,255,255,.2);}"
    ".seg-fill{position:absolute;inset:0;background:#fff;"
    "transform-origin:left center;"
    "animation:viewer-fill linear forwards;}"
    "[dir=rtl] .seg-fill{transform-origin:right center;}"
    "@keyframes viewer-fill{from{transform:scaleX(0);}to{transform:scaleX(1);}}"
    "@media (prefers-reduced-motion:reduce){.seg-fill{animation:none;}}"
    # "Direct connection · What's this?" and what it means, when opened.
    ".highlight-transport-row{display:flex;flex-wrap:wrap;"
    "align-items:center;justify-content:center;gap:0 6px;"
    "margin:4px 12px 8px;color:#aaa;font-size:.8em;}"
    ".highlight-transport-row .highlight-transport{margin:0;}"
    ".viewer-link{min-height:44px;padding:0 4px;border:0;"
    "background:none;color:#eee;font:inherit;text-decoration:underline;"
    "text-underline-offset:2px;cursor:pointer;}"
    ".highlight-transport-info{margin:0 16px 12px;color:#ccc;font-size:.85em;"
    "text-align:center;line-height:1.45;}"
)
