"""The GFS's outermost request middleware.

Two things every request goes through before any other middleware:

* **No encoded path separators.** The router matches the *decoded* path, so
  ``/admin%2Flogin`` would reach ``/admin/login`` while every check that
  reads the raw path (a proxy rule, a log redaction, a path prefix test)
  sees one segment. No household or viewer builds a GFS path with an
  encoded ``/`` or ``\\`` (ids are hex, tokens url-safe), so a raw path
  carrying ``%2F`` or ``%5C`` in any case is answered 404 before anything
  else runs. The query string is not checked.
* **A client gone mid-request is not an error.** A body read or write to a
  client that hung up raises
  :class:`~wirehawk.exceptions.ConnectionClosedError`; the exchange is
  dropped (``request.abort()``) so the server logs it at DEBUG, not as an
  ERROR with a traceback.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable

from wirehawk import web
from wirehawk.exceptions import ConnectionClosedError

from ..http_server import has_encoded_separator


async def request_guard(
    request: web.AsyncRequest,
    handler: Callable[[web.AsyncRequest], Awaitable[web.StreamResponse | None]],
) -> web.StreamResponse | None:
    """Refuse encoded separators with 404; drop a closed exchange quietly."""
    if has_encoded_separator(request.raw_path):
        raise web.HTTPNotFound()
    try:
        return await handler(request)
    except ConnectionClosedError:
        # Aborted, the error is logged at DEBUG by the server
        # (``aborted_failure``); nothing can be sent to the client anyway.
        request.abort()
        raise
