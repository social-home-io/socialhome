"""The GFS's outermost request middleware.

Two things every request goes through before any other middleware:

* **No encoded path separators.** The router matches the *decoded* path, so
  ``/admin%2Flogin`` would reach ``/admin/login`` while every check that
  reads the raw path (a proxy rule, a log redaction, a path prefix test)
  sees one segment. No household or viewer builds a GFS path with an
  encoded ``/`` or ``\\`` (ids are hex, tokens url-safe), so a raw path
  carrying ``%2F`` or ``%5C`` in any case is answered 404 before anything
  else runs. The query string is not checked.
* **A client gone mid-request is not an error**
  (:func:`~socialhome.http_server.drop_closed_exchange`): it is logged at
  DEBUG. A connection that closed under an outgoing call of the handler's (a
  cluster sibling, a household) stays a logged 500.
"""

from __future__ import annotations

from wirehawk import web

from ..http_server import Handler, drop_closed_exchange, has_encoded_separator


async def request_guard(
    request: web.AsyncRequest, handler: Handler
) -> web.StreamResponse:
    """Refuse encoded separators with 404; drop a closed exchange quietly."""
    if has_encoded_separator(request.raw_path):
        raise web.HTTPNotFound()
    return await drop_closed_exchange(request, handler)
