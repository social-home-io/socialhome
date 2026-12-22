"""What the wirehawk servers of Social Home share: the household app, the
wall dashboard and the GFS.

* :data:`JSON_CODEC` and :func:`household_server_config` — the server
  settings (the GFS builds its own from its TOML, on the same codec).
* :class:`StrictMethodView` — the base of every class-based view: ``HEAD``
  answers 405 unless the view defines ``head``.
* :func:`routed_path` — the matched route of a request, for a check that
  must hold in every spelling of a path.
* :func:`has_encoded_separator` and :func:`match_encoded_slashes` — a ``/``
  inside one path segment (``%2F``). The GFS refuses it
  (:mod:`socialhome.global_server.request_guard`), the household has names
  that may hold one and matches it as part of its segment.
* :func:`drop_closed_exchange` — a client that hung up is not an error.
"""

from __future__ import annotations

import re
from collections.abc import Awaitable, Callable, Mapping
from urllib.parse import unquote

import nbjson
from wirehawk import web
from wirehawk.exceptions import ConnectionClosedError
from wirehawk.json import JSONCodec

from .access_log import redacting_access_log_formatter

Handler = Callable[[web.AsyncRequest], Awaitable[web.StreamResponse]]

#: The JSON of every request and response body: nbjson, with non-``str``
#: keys allowed (an ``int`` bucket in a stats dict), as the stdlib did.
JSON_CODEC = JSONCodec(option=nbjson.OPT_NON_STR_KEYS)

#: How long a client may take no byte of a response before it is dropped. A
#: day, not wirehawk's 60 s: a paused ``<video>`` stops reading once its
#: buffer is full, and ``/api/media`` serves no ranges, so a connection cut
#: under it could not be resumed.
WRITE_IDLE_TIMEOUT_S = 24 * 3600.0
#: How long an upload may stall between two bytes: a phone that slept or
#: changed networks mid-video gets five minutes, not wirehawk's 60 s.
BODY_READ_IDLE_TIMEOUT_S = 300.0
#: All request headers together. Behind Home Assistant's ingress a request
#: carries the cookies of the whole HA origin; aiohttp capped each header at
#: 8 KiB but not their sum, wirehawk caps the sum (16 KiB by default).
MAX_HEADER_BYTES = 64 * 1024


def household_server_config(
    *,
    max_body_size: int,
    error_headers: Mapping[str, str],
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
    * HTTP/2 is off: the ports are plain HTTP, where no browser speaks it,
      and Home Assistant, reverse proxies and paired households use
      HTTP/1.1 — it would only add attack surface.
    * ``error_headers``: the errors the server answers itself (400, 413,
      431) never pass ``on_response_prepare``.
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
            body_read=BODY_READ_IDLE_TIMEOUT_S, write=WRITE_IDLE_TIMEOUT_S
        ),
        http2=web.HTTP2Config(enabled=False),
        json=JSON_CODEC,
        access_log=web.AccessLogConfig(
            enabled=True, formatter=redacting_access_log_formatter
        ),
        error_headers=dict(error_headers),
    )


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


# ─── Paths ───────────────────────────────────────────────────────────────

#: A ``{name:regex}`` route parameter (the regex may hold one ``{m,n}``).
_ROUTE_PARAM_RE = re.compile(
    r"\{([A-Za-z_][A-Za-z0-9_]*):[^{}]*(?:\{[^{}]*\}[^{}]*)*\}"
)

#: ``%2F`` (``/``) or ``%5C`` (``\\``), any case.
_ENCODED_SEPARATOR = re.compile(r"%(?:2f|5c)", re.IGNORECASE)

_ENCODED_SLASH = re.compile("%2f", re.IGNORECASE)

#: Stands for an encoded ``/`` while a path is matched. A lone surrogate:
#: percent-decoding never yields one, so no request can carry it itself.
_SLASH_IN_SEGMENT = "\ud800"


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


def has_encoded_separator(raw_path: str) -> bool:
    """Whether the path part of *raw_path* (before ``?``) encodes ``/`` or ``\\``."""
    return _ENCODED_SEPARATOR.search(raw_path.partition("?")[0]) is not None


async def match_encoded_slashes(
    request: web.AsyncRequest, handler: Handler
) -> web.StreamResponse:
    """Middleware: match a path with ``%2F`` as sent, not decoded.

    A store called ``7/11`` is ``/api/shopping/stores/7%2F11``: one segment
    whose value holds a slash. wirehawk routes the decoded path, where it is
    two, so such a request is matched again here with the encoded slash kept
    inside its segment. Must be the outermost middleware that reads
    ``match_info``.
    """
    pieces = _ENCODED_SLASH.split(request.raw_path)
    if len(pieces) > 1:
        path = _SLASH_IN_SEGMENT.join(unquote(p.encode("latin-1")) for p in pieces)
        match = request.app.router.resolve(request.method, path)
        request.match_info = web.MatchInfo(
            match.route,
            {k: v.replace(_SLASH_IN_SEGMENT, "/") for k, v in match.params.items()},
            match.allowed,
        )
    return await handler(request)


# ─── A client that went away ─────────────────────────────────────────────


def client_hung_up(exc: ConnectionClosedError) -> bool:
    """Whether *exc* is the end of the client's own connection.

    wirehawk raises the same exception for a request body that broke off, a
    response nobody reads any more and an outgoing call of the handler's
    whose peer closed. Only where it was raised tells them apart: the first
    two come out of the server's own code (``wirehawk.web``).
    """
    tb = exc.__traceback__
    if tb is None:
        return False
    while tb.tb_next is not None:
        tb = tb.tb_next
    module = tb.tb_frame.f_globals.get("__name__", "")
    return module.startswith("wirehawk.web.")


async def drop_closed_exchange(
    request: web.AsyncRequest, handler: Handler
) -> web.StreamResponse:
    """Middleware: a request whose client hung up ends quietly.

    The exchange is aborted, so the server logs it at DEBUG instead of as an
    ERROR with a traceback; nothing could be sent anyway. A closed
    connection of an outgoing call stays the error it is.
    """
    try:
        return await handler(request)
    except ConnectionClosedError as exc:
        if client_hung_up(exc):
            request.abort()
        raise
