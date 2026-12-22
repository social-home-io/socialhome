"""Base view class for GFS routes.

Mirrors the pattern of :class:`socialhome.routes.base.BaseView` but
without the core-auth plumbing — GFS routes authenticate via the
admin-cookie middleware (``/admin/api/*``) or via Ed25519 signatures
on the wire body (``/gfs/*`` and ``/cluster/*``). Either way, the view
itself stays thin: just service access, match-info, body parsing, and
a JSON response helper.
"""

from __future__ import annotations

import logging
from typing import Any

import nbjson
from wirehawk import web

from ...domain.errors import PayloadTooLargeError
from ...hardening import read_body_capped
from .. import app_keys as K

log = logging.getLogger(__name__)

#: Body cap for the small signed JSON bodies the wire routes take
#: (:meth:`GfsBaseView.body_or_400`): an id, a key, a token, a short text.
#: They are read before the signature or token is checked, so an
#: unauthenticated caller must not get the server-wide 1 MiB per stream.
SIGNED_JSON_MAX_BYTES: int = 16 * 1024


class GfsBaseView(web.AsyncView):
    """Shared base for every GFS route view.

    Subclasses define ``async def get/post/patch/delete/put(self)``
    methods. wirehawk dispatches by HTTP method automatically.

    ``HEAD`` answers 405 unless the view defines ``head``: wirehawk would
    serve it with ``get``, and a ``get`` here may do real work for nothing
    (a highlight relay or on-demand media fetch makes the author upload).
    """

    async def dispatch(self) -> web.StreamResponse | None:
        if self.request.method == "HEAD" and "HEAD" not in self.allowed_methods:
            raise web.HTTPMethodNotAllowed(
                "HEAD", self.allowed_methods | self.request.match_info.allowed
            )
        return await super().dispatch()

    def svc(self, key: web.AppKey) -> Any:
        """Fetch a service / repo from the app container by typed key."""
        return self.request.app[key]

    def match(self, name: str) -> str:
        """Shortcut for ``self.request.match_info[name]``."""
        return self.request.match_info[name]

    async def body(self) -> dict:
        """Parse JSON request body; returns ``{}`` on invalid body.

        Admin mutation routes tolerate a missing / malformed body so a
        subsequent service call can raise with a specific domain error.
        Public wire routes should check fields explicitly.
        """
        try:
            parsed = await self.request.json()
        except ValueError, web.HTTPBadRequest:
            # wirehawk answers an unparsable (or empty) body with its own
            # 400; a too-large one (413) still propagates.
            return {}
        return parsed if isinstance(parsed, dict) else {}

    async def body_or_400(self, max_bytes: int = SIGNED_JSON_MAX_BYTES) -> dict:
        """Parse a JSON object body or raise 400; 413 past *max_bytes*.

        Used by the public wire endpoints: a body that is not valid JSON or
        not an object is the caller's error, never a 500.
        """
        return await self.bounded_json(max_bytes)

    async def bounded_raw(self, max_bytes: int) -> bytes:
        """Read the raw body, refusing anything over *max_bytes* with 413.

        Bounded BEFORE it is buffered: a declared ``Content-Length`` over the
        cap is refused outright, and the read itself is capped so a chunked
        body (which declares no length at all) cannot exceed it either.
        The request's body cap becomes *max_bytes* first (the server-wide
        1 MiB, ``gfs_server_config``, bounds streamed reads too), so a route
        can take a larger (or smaller) body than the default without
        widening every other route; the server enforces it natively as well.
        Delegates to :func:`socialhome.hardening.read_body_capped`. GFS
        views map no ``CodedError``, so the refusal is re-raised as the
        framework's own 413.
        """
        self.request.set_max_body_size(max_bytes)
        try:
            return await read_body_capped(self.request, max_bytes)
        except PayloadTooLargeError as exc:
            declared = self.request.content_length
            raise web.HTTPRequestEntityTooLarge(
                max_size=max_bytes,
                actual_size=declared if declared is not None else max_bytes + 1,
            ) from exc

    async def bounded_json(self, max_bytes: int) -> dict:
        """:meth:`bounded_raw` + parse as a JSON object (400 otherwise)."""
        raw = await self.bounded_raw(max_bytes)
        try:
            parsed = nbjson.loads(raw)
        except ValueError as exc:
            raise web.HTTPBadRequest(reason=f"Invalid JSON body: {exc}") from exc
        if not isinstance(parsed, dict):
            raise web.HTTPBadRequest(reason="Invalid JSON body: expected an object")
        return parsed

    def client_ip(self) -> str:
        """Resolve the caller's address under the trusted-proxy policy.

        Delegates to the server's single
        :class:`~socialhome.global_server.public.ClientIpResolver`, which
        believes ``X-Forwarded-For`` only when the TCP peer is itself a
        trusted proxy. Admin views write this straight into the audit log's
        ``admin_ip``, so a local re-parse of the header would let any caller
        forge the trail.
        """
        return self.svc(K.gfs_client_ip_key)(self.request)

    def client_bucket(self) -> str:
        """The caller's rate-limit key: :meth:`client_ip` with an IPv6
        client collapsed to its /64
        (:meth:`~socialhome.global_server.public.ClientIpResolver.bucket`).

        Every per-client throttle a handler applies keys on this — never on
        :meth:`client_ip`, which is the exact address for the audit trail.
        """
        return self.svc(K.gfs_client_ip_key).bucket(self.request)
