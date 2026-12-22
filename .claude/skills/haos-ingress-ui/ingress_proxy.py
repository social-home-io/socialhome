"""Home Assistant ingress look-alike reverse proxy (test-only).

A browser reaches a Home Assistant App's panel through two hops; this
proxy collapses both into one process:

1. **HA Core** — ``homeassistant/components/hassio/ingress.py``
   (core ``dev`` @ 5dacceaa), view ``/api/hassio_ingress/{token}/{path}``.
   ``_init_header`` copies the browser's headers minus
   ``INIT_HEADERS_FILTER`` (Content-Length/-Encoding, Transfer-Encoding,
   Accept-Encoding, Sec-WebSocket-*), then sets
   ``X-Hass-Source: core.ingress``,
   ``X-Ingress-Path: /api/hassio_ingress/<token>``, and
   ``X-Forwarded-For`` (appended), ``X-Forwarded-Host`` (kept if set,
   else the request host), ``X-Forwarded-Proto``. WebSockets are
   forwarded (``_handle_websocket``).
2. **Supervisor** — ``supervisor/api/ingress.py`` (supervisor ``main``
   @ 143aa6e6) ``_init_header``: resolves the ingress session's HA user
   and stamps ``X-Remote-User-Id`` / ``X-Remote-User-Name`` /
   ``X-Remote-User-Display-Name`` (the latter two only when the user has
   a username / name), drops any client-supplied ``X-Remote-User-*`` and
   ``X-Supervisor-Token`` / ``X-Hassio-Key``, appends the connecting
   peer to ``X-Forwarded-For``, and proxies to
   ``http://<app ip>:<ingress_port>/<path>`` (query string kept).

Not emulated: the Supervisor's ``ingress_session`` cookie (the browser
is signed in as whichever user ``/_proxy/user`` selected) and Core's
response compression.

Every request is logged. Anything the browser sends **outside** the
ingress prefix is a VIOLATION — the SPA escaped its ``<base href>`` —
and is answered 404, which is what HA Core would serve for an unknown
path under its own frontend.

Control endpoints (not part of HA):

* ``GET /_proxy/user?name=<username>|none`` — who the "Supervisor" signs
  in; ``none`` sends no ``X-Remote-User-*`` (the 401 → IngressAuthFailed
  path).
* ``GET /_proxy/log`` / ``GET /_proxy/reset`` — the request log.
* ``GET /frame`` / ``GET /frame/<tail>`` — an HA-like App panel page
  that embeds the panel in an iframe the way the HA frontend mounts an
  ingress panel, and posts the route tail into it the way HA does
  (``home-assistant/properties``; see :func:`_frame_page`).

Usage: ``python ingress_proxy.py --port N --backend URL --token T
--users-url URL``
"""

from __future__ import annotations

import argparse
import asyncio
import logging

from wirehawk import WebSocketConfig, WebSocketHandshakeError, WSMsgType
from wirehawk.client import AsyncClient, Timeout
from wirehawk.web import (
    AppKey,
    Application,
    AsyncRequest,
    AsyncStreamResponse,
    HTTPNotFound,
    Response,
    ServerConfig,
    ServerLimits,
    json_response,
    run_app,
)
from wirehawk.websocket import AsyncWebSocket

log = logging.getLogger("ingress_proxy")

#: Never forwarded upstream (Core's INIT_HEADERS_FILTER + hop-by-hop +
#: everything the Supervisor overwrites or strips).
_DROP_UPSTREAM = frozenset(
    h.lower()
    for h in (
        "Content-Length",
        "Content-Encoding",
        "Transfer-Encoding",
        "Accept-Encoding",
        "Sec-WebSocket-Extensions",
        "Sec-WebSocket-Protocol",
        "Sec-WebSocket-Version",
        "Sec-WebSocket-Key",
        "Connection",
        "Upgrade",
        "Keep-Alive",
        "Host",
        "X-Hass-Source",
        "X-Ingress-Path",
        "X-Remote-User-Id",
        "X-Remote-User-Name",
        "X-Remote-User-Display-Name",
        "X-Supervisor-Token",
        "X-Hassio-Key",
    )
)
#: Never copied back to the browser (Core's RESPONSE_HEADERS_FILTER +
#: hop-by-hop; the client decodes the body, so an encoded one's length is
#: no longer true — see :func:`handler`).
_DROP_DOWNSTREAM = frozenset(
    (
        "transfer-encoding",
        "content-length",
        "content-encoding",
        "connection",
        "keep-alive",
    )
)

#: The proxy adds no pings of its own: only what the two ends send.
_WS_CONFIG = WebSocketConfig(ping_interval=None)

STATE_KEY: AppKey[dict] = AppKey("state", dict)
CLIENT_KEY: AppKey[AsyncClient] = AppKey("client", AsyncClient)


def _new_client() -> AsyncClient:
    """What a proxy hop needs: no redirects followed, no cookies kept, no
    proxy from the environment."""
    return AsyncClient(
        follow_redirects=False,
        cookie_jar=False,
        trust_env=False,
        timeout=Timeout(connect=30.0, read=None, write=None, pool=None, total=300.0),
    )


def upstream_headers(request: AsyncRequest, state: dict) -> dict[str, str]:
    headers = {
        k: v for k, v in request.headers.items() if k.lower() not in _DROP_UPSTREAM
    }
    # HA Core hop.
    headers["X-Hass-Source"] = "core.ingress"
    headers["X-Ingress-Path"] = state["prefix"]
    peer = request.remote_address.host
    xff = request.headers.get("X-Forwarded-For")
    headers["X-Forwarded-For"] = f"{xff}, {peer}" if xff else peer
    headers["X-Forwarded-Host"] = request.headers.get("X-Forwarded-Host", request.host)
    headers["X-Forwarded-Proto"] = request.headers.get(
        "X-Forwarded-Proto", request.scheme
    )
    # Supervisor hop: appends Core's address (same host here).
    headers["X-Forwarded-For"] = f"{headers['X-Forwarded-For']}, 127.0.0.1"
    user = state["users"].get(state["user"])
    if user is not None:
        headers["X-Remote-User-Id"] = user["id"]
        if user.get("username") is not None:
            headers["X-Remote-User-Name"] = user["username"]
        if user.get("name") is not None:
            headers["X-Remote-User-Display-Name"] = user["name"]
    return headers


def _frame_page(prefix: str) -> str:
    """HA's App panel, as far as the SPA can tell.

    Mirrors home-assistant/frontend ``src/panels/app/ha-panel-app.ts`` @
    53dc14f4: the iframe ``src`` is always the ingress root (L146) — never
    the route tail — and an iframe that posts
    ``home-assistant/subscribe-properties`` gets
    ``home-assistant/properties`` at once (L431-441), again on every route
    change (L74-83) and on resize (L456-460), with ``route = {prefix:
    "/<panel>", path: <location.pathname after it>}`` (L462-496 +
    ``src/common/url/route.ts`` ``computeRouteTail``; the query string is
    not part of HA's ``Route``). ``/frame`` stands in for ``/<app slug>``.
    ``window.haNavigate(path)`` is HA's own ``navigate()`` (history push +
    route change), e.g. a Companion tap while the panel is open.
    """
    return f"""<!doctype html>
<html><head><meta charset="utf-8"><title>Home Assistant</title>
<link rel="icon" href="data:,"></head>
<body style="margin:0;display:flex;height:100vh">
<nav style="width:56px;background:#03a9f4"></nav>
<iframe id="app" title="Social Home" src="{prefix}/" style="flex:1;border:0"></iframe>
<script>
(() => {{
  const PANEL = "/frame";
  const iframe = document.getElementById("app");
  let subscribed = false;
  window.haPropertiesSent = 0;
  const route = () => ({{ prefix: PANEL, path: location.pathname.slice(PANEL.length) }});
  const send = () => {{
    if (!subscribed || !iframe.contentWindow) return;
    window.haPropertiesSent += 1;
    iframe.contentWindow.postMessage(
      {{ type: "home-assistant/properties", narrow: false, route: route(),
         safeAreaInsets: {{ top: "", right: "", bottom: "", left: "" }} }},
      "*"
    );
  }};
  window.addEventListener("message", (ev) => {{
    if (ev.source !== iframe.contentWindow) return;
    const {{ type }} = ev.data || {{}};
    if (type === "home-assistant/subscribe-properties") {{ subscribed = true; send(); }}
    if (type === "home-assistant/unsubscribe-properties") subscribed = false;
  }});
  window.addEventListener("resize", send);
  window.addEventListener("popstate", send);
  window.haNavigate = (path) => {{ history.pushState(null, "", path); send(); }};
  window.haResend = send;
}})();
</script>
</body></html>"""


async def control(request: AsyncRequest) -> Response:
    state = request.app[STATE_KEY]
    match request.path:
        case "/_proxy/user":
            name = request.query.get("name", "alice")
            if name != "none" and name not in state["users"]:
                return json_response({"error": f"unknown user {name}"}, status=400)
            state["user"] = name
            return json_response({"user": name})
        case "/_proxy/log":
            return json_response(state["log"])
        case "/_proxy/reset":
            state["log"].clear()
            return json_response({"ok": True})
        case p if p == "/frame" or p.startswith("/frame/"):
            return Response(content_type="text/html", text=_frame_page(state["prefix"]))
    raise HTTPNotFound


async def _pipe_ws(src: AsyncWebSocket, dst: AsyncWebSocket) -> None:
    """Forward *src*'s messages to *dst*, then end *dst* the way *src* ended."""
    async for msg in src:
        if msg.type == WSMsgType.TEXT:
            await dst.send_text(msg.data)
        elif msg.type == WSMsgType.BINARY:
            await dst.send_bytes(msg.data)
    match src.close_code:
        case None | 1006:  # the connection dropped, no close frame
            dst.abort()
        case 1005:  # a close frame without a code
            await dst.close()
        case code:
            await dst.close(code=code, reason=src.close_reason or "")


async def _proxy_ws(
    request: AsyncRequest, url: str, headers: dict[str, str], entry: dict
) -> Response | None:
    # Upstream first, then accept the browser: when the browser sees
    # ``open`` the backend socket already exists, so a check that
    # waits for ``open`` never races the backend's registration. (HA
    # Core accepts the browser first; the order isn't observable to
    # the SPA beyond that timing.)
    try:
        backend = await request.app[CLIENT_KEY].websocket(
            url.replace("http", "ws", 1), headers=headers, config=_WS_CONFIG
        )
    except WebSocketHandshakeError as exc:
        entry["status"] = status = exc.status_code or 502
        return Response(status=status, text=str(exc))
    async with backend:
        browser = await request.websocket(config=_WS_CONFIG)
        entry["status"] = 101
        await asyncio.gather(
            _pipe_ws(browser, backend),
            _pipe_ws(backend, browser),
            return_exceptions=True,
        )
    return None


async def handler(request: AsyncRequest) -> Response | AsyncStreamResponse | None:
    if (
        request.path.startswith("/_proxy/")
        or request.path == "/frame"
        or request.path.startswith("/frame/")
    ):
        return await control(request)
    state = request.app[STATE_KEY]
    prefix = state["prefix"]
    is_ws = request.headers.get("Upgrade", "").lower() == "websocket"
    entry: dict = {"method": request.method, "path": request.path_qs, "ws": is_ws}
    state["log"].append(entry)
    # The path as the browser sent it: percent-escapes reach the backend
    # untouched.
    path = request.raw_path
    if not (path == prefix or path.startswith(prefix + "/")):
        entry["violation"] = True
        entry["status"] = 404
        log.warning(
            "VIOLATION: %s %s outside %s", request.method, request.path_qs, prefix
        )
        return Response(status=404, text="404: Not Found (outside the ingress prefix)")
    url = state["backend"] + (path[len(prefix) :] or "/")
    if request.query_string:
        url += "?" + request.query_string
    headers = upstream_headers(request, state)
    if is_ws:
        return await _proxy_ws(request, url, headers, entry)
    body = None
    if request.can_read_body:
        body = request.content.iter_any()
        if request.content_length is not None:
            headers["Content-Length"] = str(request.content_length)
    async with request.app[CLIENT_KEY].stream(
        request.method, url, headers=headers, content=body
    ) as upstream:
        entry["status"] = upstream.status_code
        response = AsyncStreamResponse(
            status=upstream.status_code,
            headers=[
                (k, v)
                for k, v in upstream.headers.multi_items()
                if k.lower() not in _DROP_DOWNSTREAM
            ],
        )
        length = upstream.headers.get("Content-Length")
        if length is not None and "Content-Encoding" not in upstream.headers:
            response.headers["Content-Length"] = length
        await response.prepare(request)
        async for chunk in upstream.iter_bytes():
            await response.write(chunk)
        await response.write_eof()
        return response


async def _load_users(users_url: str) -> dict[str, dict]:
    async with _new_client() as client:
        rows = (await client.get(users_url)).raise_for_status().json()
    return {u["username"]: u for u in rows if u.get("username")}


def build_app(backend: str, token: str, users: dict[str, dict]) -> Application:
    app = Application(
        config=ServerConfig(limits=ServerLimits(max_body_size=64 * 1024 * 1024))
    )
    app[STATE_KEY] = {
        "prefix": f"/api/hassio_ingress/{token}",
        "backend": backend.rstrip("/"),
        "user": "alice",
        "users": users,
        "log": [],
    }

    async def on_startup(app: Application) -> None:
        app[CLIENT_KEY] = _new_client()

    async def on_cleanup(app: Application) -> None:
        await app[CLIENT_KEY].close()

    app.on_startup.append(on_startup)
    app.on_cleanup.append(on_cleanup)
    app.add_route("*", "/{tail:.*}", handler)
    return app


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--backend", required=True)
    parser.add_argument("--token", required=True)
    parser.add_argument("--users-url", required=True)
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO)
    users = asyncio.run(_load_users(args.users_url))
    log.info("ingress proxy on %d", args.port)
    run_app(
        build_app(args.backend, args.token, users), host="127.0.0.1", port=args.port
    )


if __name__ == "__main__":
    main()
