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
* :func:`segmented_path` — the path as routed, for a check that runs on every
  request: an encoded slash stays ``%2F`` inside its segment.
* :func:`drop_closed_exchange` and :data:`HANG_UP_LOG_FILTER` — a client that
  hung up is not an error.
"""

from __future__ import annotations

import logging
import re
import socket
from collections.abc import Awaitable, Callable, Mapping
from urllib.parse import unquote

from wirehawk import web
from wirehawk.exceptions import ConnectionClosedError

from .access_log import redacting_access_log_formatter
from .http_client import JSON_CODEC

Handler = Callable[[web.AsyncRequest], Awaitable[web.StreamResponse]]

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

#: No request is read ahead of the one being answered. wirehawk would run up
#: to 16 and keep every finished response, a file's descriptors or its bytes
#: included, for a client that reads none of them. Browsers never pipeline.
HTTP1_CONFIG = web.HTTP1Config(max_pipelined=1)


def _can_bind(address: str) -> bool:
    """Whether this machine has *address* (``::1`` is missing without IPv6)."""
    family = socket.AF_INET6 if ":" in address else socket.AF_INET
    try:
        with socket.socket(family, socket.SOCK_STREAM) as sock:
            sock.bind((address, 0))
    except OSError:
        return False
    return True


def listen_on(host: str, port: int) -> tuple[web.ListenConfig, ...]:
    """One listener per address *host* stands for.

    wirehawk binds only the first address of a name, so ``localhost`` would
    serve ``::1`` and refuse ``127.0.0.1``. An empty host is every interface:
    ``::``, which takes IPv4 too, or ``0.0.0.0`` without IPv6. A name that
    does not resolve is left for the bind to report. Resolves names, so it
    blocks: call it off the event loop.
    """
    if not host:
        return (
            web.ListenConfig(host="::" if _can_bind("::") else "0.0.0.0", port=port),
        )
    try:
        found = socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)
    except OSError:
        found = []
    addresses = dict.fromkeys(str(info[4][0]) for info in found)
    if len(addresses) > 1:
        usable = [a for a in addresses if _can_bind(a)]
        if usable:
            return tuple(web.ListenConfig(host=a, port=port) for a in usable)
    return (web.ListenConfig(host=host, port=port),)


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
    * ``host`` may be a name: one listener per address (:func:`listen_on`).
    * No pipelining (:data:`HTTP1_CONFIG`).
    * HTTP/2 is off: the ports are plain HTTP, where no browser speaks it,
      and Home Assistant, reverse proxies and paired households use
      HTTP/1.1 — it would only add attack surface.
    * ``error_headers``: the errors the server answers itself (400, 413,
      431) never pass ``on_response_prepare``.
    * The access log redacts secrets (:mod:`socialhome.access_log`).
    """
    return web.ServerConfig(
        listen=listen_on(host, port),
        limits=web.ServerLimits(
            max_body_size=max_body_size,
            inline_body_limit=0,
            max_header_size=MAX_HEADER_BYTES,
        ),
        timeouts=web.ServerTimeouts(
            body_read=BODY_READ_IDLE_TIMEOUT_S, write=WRITE_IDLE_TIMEOUT_S
        ),
        http1=HTTP1_CONFIG,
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


def _join_segments(raw_path: str, slash: str) -> str:
    """*raw_path* decoded, with *slash* in place of every encoded ``/``."""
    return slash.join(
        unquote(piece.encode("latin-1")) for piece in _ENCODED_SLASH.split(raw_path)
    )


def segmented_path(request: web.Request) -> str:
    """The decoded path, but with an encoded slash kept as ``%2F``: the
    segments the household routes on (:func:`match_encoded_slashes`).

    A check on ``request.path`` would see ``/api/apps/x%2Fbundle%2F`` as an
    app's bundle although it routes to the app named ``x/bundle/``.
    """
    if _ENCODED_SLASH.search(request.raw_path) is None:
        return request.path
    return _join_segments(request.raw_path, "%2F")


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
    if _ENCODED_SLASH.search(request.raw_path) is not None:
        path = _join_segments(request.raw_path, _SLASH_IN_SEGMENT)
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


class HangUpLogFilter(logging.Filter):
    """Drop the errors of a client that hung up from the ``wirehawk.web`` log.

    A file is sent after the middlewares returned, so a cancelled download
    never passes :func:`drop_closed_exchange`: wirehawk logs it as an ERROR
    with a traceback, which any client could cause at will.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        exc = record.exc_info[1] if record.exc_info else None
        return not (isinstance(exc, ConnectionClosedError) and client_hung_up(exc))


#: The one shared filter instance; ``Logger.addFilter`` is idempotent for it.
HANG_UP_LOG_FILTER = HangUpLogFilter()
