"""The GFS's outermost request middleware: no encoded path separators.

wirehawk routes ``%2F`` as part of its segment, so ``/admin%2Flogin`` reaches
no other route. But a parameter may then hold a ``/``, and whatever reads the
raw or the decoded path instead of the route (a proxy rule, a log redaction,
a path prefix test) sees other segments than the router. No household or
viewer builds a GFS path with an encoded ``/`` or ``\\`` (ids are hex, tokens
url-safe), so a raw path carrying ``%2F`` or ``%5C`` in any case is answered
404 before anything else runs. The query string is not checked.
"""

from __future__ import annotations

from wirehawk import web

from ..http_server import Handler, has_encoded_separator


async def request_guard(
    request: web.AsyncRequest, handler: Handler
) -> web.StreamResponse:
    """Refuse encoded separators with 404."""
    if has_encoded_separator(request.raw_path):
        raise web.HTTPNotFound()
    return await handler(request)
