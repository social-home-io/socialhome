"""What the wirehawk servers of Social Home share: the household app, the
wall dashboard and the GFS.

* :data:`JSON_CODEC` and :func:`household_server_config` — the server
  settings (the GFS builds its own from its TOML, on the same codec).
* :class:`StrictMethodView` — the base of every class-based view: ``HEAD``
  answers 405 unless the view defines ``head``.
* :func:`routed_path` — the matched route of a request, for a check that
  must hold in every spelling of a path.
* :func:`segmented_path` — the path as routed, for a check that runs on every
  request: an encoded slash stays ``%2F`` inside its segment. A parameter may
  hold one (a store called ``7/11``); the GFS refuses it (``strict_paths``).
* :func:`keep_while_paused` — a response a browser may stop reading for hours.
"""

from __future__ import annotations

import re
from collections.abc import Awaitable, Callable, Collection, Mapping
from urllib.parse import unquote

from wirehawk import web

from .access_log import redacting_access_log_formatter
from .http_client import JSON_CODEC

Handler = Callable[[web.AsyncRequest], Awaitable[web.StreamResponse]]

#: How long the client of a :func:`keep_while_paused` response may take no
#: byte of it. Every other response has the server's 60 s.
PAUSED_WRITE_TIMEOUT_S = 24 * 3600.0
#: All request headers together. Behind Home Assistant's ingress a request
#: carries the cookies of the whole HA origin; wirehawk's default for all of
#: them is 16 KiB.
MAX_HEADER_BYTES = 64 * 1024


#: What requests in flight get when the server stops. Home Assistant and
#: Docker kill a container 10 s after asking it to stop, and the wall
#: dashboard's server stops after the app's: both graces and the closing of
#: the database have to fit.
SHUTDOWN_GRACE_S = 4.0


#: How long a request body may take in all, counted from the handler's first
#: read: without it a client that sends a byte a minute holds its handler for
#: good. 1 MiB in five minutes is 3.5 KB/s. A route whose body is bigger, or
#: live, lifts it (``request.set_body_total_timeout(None)``) and has a bound
#: of its own.
BODY_TOTAL_TIMEOUT_S = 300.0


def household_server_config(
    *,
    max_body_size: int,
    security_headers: web.SecurityHeadersConfig,
    error_headers: Mapping[str, str] | None = None,
    allowed_hosts: Collection[str | web.HostGroup] | None = None,
    host: str = "127.0.0.1",
    port: int = 0,
) -> web.ServerConfig:
    """The server settings of the household app and of the wall dashboard.

    * ``max_body_size`` caps every body read, whole or streamed. A route
      that takes more raises it on its request, through the capped readers
      of :mod:`socialhome.hardening`.
    * ``inline_body_limit`` 0: a request reaches the middlewares on its
      headers, so authorization, rate limits and size limits run before a
      byte of its body is read.
    * ``host`` is an address, a name (every address it resolves to) or empty
      (every interface, IPv6 and IPv4).
    * Stopping waits :data:`SHUTDOWN_GRACE_S` for requests in flight.
    * A body has :data:`BODY_TOTAL_TIMEOUT_S` to arrive.
    * The other timeouts are wirehawk's: 60 s without a byte, either way. What may
      stall longer says so itself: a response a browser may pause
      (:func:`keep_while_paused`), an upload
      (:func:`socialhome.hardening.expect_upload`).
    * HTTP/2 is off: the ports are plain HTTP, where no browser speaks it,
      and Home Assistant, reverse proxies and paired households use
      HTTP/1.1 — it would only add attack surface.
    * ``security_headers`` go on every response. ``error_headers``: more for
      the errors the server answers itself (400, 413, 421, 431), which never
      pass ``on_response_prepare``.
    * ``allowed_hosts``: a request for any other ``Host`` gets a 421 before
      the application sees it (``None``: every host is served).
    * The access log redacts secrets (:mod:`socialhome.access_log`).
    """
    return web.ServerConfig(
        listen=(web.ListenConfig(host=host, port=port),),
        limits=web.ServerLimits(
            max_body_size=max_body_size,
            inline_body_limit=0,
            max_header_size=MAX_HEADER_BYTES,
        ),
        timeouts=web.ServerTimeouts(
            body_total=BODY_TOTAL_TIMEOUT_S, shutdown_grace=SHUTDOWN_GRACE_S
        ),
        http2=web.HTTP2Config(enabled=False),
        json=JSON_CODEC,
        access_log=web.AccessLogConfig(
            enabled=True, formatter=redacting_access_log_formatter
        ),
        security_headers=security_headers,
        error_headers=dict(error_headers or {}),
        allowed_hosts=allowed_hosts,
    )


def keep_while_paused(response: web.StreamResponse) -> None:
    """Let the client of *response* stop reading for up to a day
    (:data:`PAUSED_WRITE_TIMEOUT_S`). Before the response is prepared.

    For media and big downloads: a paused ``<video>`` or download stops
    reading once its buffer is full. A connection cut under it could be resumed
    only where the response answers ranges (``web.FileResponse``) and the
    client asks for one. Only for a signed-in person's or a signed URL's
    request: it holds the file and the connection for that long.
    """
    response.write_timeout = PAUSED_WRITE_TIMEOUT_S


class StrictMethodView(web.AsyncView):
    """A view that serves the methods it defines, and no other.

    wirehawk answers ``HEAD`` with ``get``. A ``get`` may do real work for
    nothing (relay a file, spend a budget), so a view that wants ``HEAD``
    defines ``head``; the others answer 405.
    """

    async def dispatch(self) -> web.StreamResponse | None:
        if self.request.method == "HEAD" and "HEAD" not in self.allowed_methods:
            raise web.HTTPMethodNotAllowed(
                "HEAD", self.allowed_methods | self.request.match_info.allowed
            )
        return await super().dispatch()


class Answer(web.HTTPException):
    """``response`` as the outcome of a check that answers by raising (the
    ``authorize`` and ``challenges`` of a :class:`web.AuthConfig`).

    An exception carries no cookies: set them in a response hook."""

    def __init__(self, response: web.Response) -> None:
        if response.cookies:
            raise ValueError("an Answer can't set cookies")
        self.status = response.status  # type: ignore[misc]
        super().__init__(body=bytes(response.body or b""), headers=response.headers)


# ─── Paths ───────────────────────────────────────────────────────────────

#: A ``{name:regex}`` route parameter (the regex may hold one ``{m,n}``).
_ROUTE_PARAM_RE = re.compile(
    r"\{([A-Za-z_][A-Za-z0-9_]*):[^{}]*(?:\{[^{}]*\}[^{}]*)*\}"
)

_ENCODED_SLASH = re.compile("%2f", re.IGNORECASE)


def routed_path(request: web.Request) -> str | None:
    """The route *request* resolved to, its parameters without their
    patterns (``/gfs/media/{blob_id}``), or ``None`` when no route matched.

    A check that must catch every spelling of a path (an encoded slash, a
    doubled one) matches on this, never on the raw path.
    """
    route = request.match_info.route
    if route is None:
        return None
    return _ROUTE_PARAM_RE.sub(r"{\1}", route.path)


def segmented_path(request: web.Request) -> str:
    """The decoded path, but with an encoded slash kept as ``%2F``: the
    segments a request is routed on.

    A check on ``request.path`` would see ``/api/apps/x%2Fbundle%2F`` as an
    app's bundle although it routes to the app named ``x/bundle/``.
    """
    if _ENCODED_SLASH.search(request.raw_path) is None:
        return request.path
    return "%2F".join(
        unquote(piece.encode("latin-1"))
        for piece in _ENCODED_SLASH.split(request.raw_path)
    )
