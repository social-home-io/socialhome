"""Authentication + request-context helpers (§platform/adapter).

The platform abstraction layer (§19895+) decides *how* a request is
authenticated — HA mode trusts the ingress headers; standalone mode
validates a session cookie or API token. This module provides:

* :class:`AuthContext` — the typed object representing the current user
  of a request (local or via API token).
* :func:`build_auth_config` — the server's check in front of every route
  that isn't public: it attaches an ``AuthContext`` to the request or
  answers ``401``. The concrete authentication strategy is injected so unit
  tests can wire in a fake.
* :func:`current_user` — small convenience used by handlers to fetch the
  attached context without reaching into the request mapping.

The check never reads from the DB directly. It calls the
:class:`AuthStrategy` it was built with; concrete strategies live
next to the platform adapters.
"""

from __future__ import annotations

import hashlib
import logging
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Protocol, runtime_checkable

from wirehawk import web

from .app_keys import media_signer_key
from .http_server import segmented_path
from .security import error_response

if TYPE_CHECKING:
    from .domain.user import User
    from .media_signer import MediaUrlSigner


log = logging.getLogger(__name__)


@dataclass(slots=True, frozen=True)
class AuthContext:
    """The authenticated principal for a request.

    Always derived from a :class:`~socialhome.domain.user.User` on this
    instance. Federation envelopes are NOT represented here — they go
    through the federation service, which has its own validation pipeline.
    """

    user_id: str
    username: str
    is_admin: bool

    #: How the request was authenticated. Mostly for telemetry / logs.
    auth_method: str  # "session" | "api_token" | "ha_ingress" | "standalone"

    #: Free-form metadata carried through from the strategy (e.g. the
    #: specific token id used). Always present, possibly empty.
    metadata: dict = None  # type: ignore[assignment]

    @classmethod
    def from_user(
        cls,
        user: User,
        *,
        auth_method: str,
        metadata: dict | None = None,
    ) -> AuthContext:
        return cls(
            user_id=user.user_id,
            username=user.username,
            # A protected account is not an admin (migration 0167 keeps a new
            # row from being both; a legacy one gets no admin rights here).
            is_admin=user.is_admin and not user.child_protection_enabled,
            auth_method=auth_method,
            metadata=metadata or {},
        )


#: Where the check puts the request's :class:`AuthContext`.
USER_KEY: web.RequestKey[AuthContext] = web.RequestKey("user", AuthContext)


@runtime_checkable
class AuthStrategy(Protocol):
    """Strategy interface for authenticating an inbound HTTP request.

    Implementations return an :class:`AuthContext` for authenticated
    requests and ``None`` for unauthenticated ones. They must never raise
    on a bad token / missing header — ``None`` becomes a ``401``.
    """

    async def authenticate(self, request: web.AsyncRequest) -> AuthContext | None: ...


def sha256_token_hash(raw_token: str) -> str:
    """SHA-256 the raw token bytes — the hash form stored in ``api_tokens``."""
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


# ─── Ending running requests with their sign-in ──────────────────────────
#
# A revoked token refuses the next request, but a WebSocket, a stream or a
# download under way would go on. The strategies file each request in the
# app's ``web.ActiveRequests`` under the credential it came with, BEFORE they
# look the credential up, so a revocation between the two misses nothing;
# ``UserService`` closes these keys after it revoked the credential.


def token_request_key(token_hash: str) -> tuple[str, str]:
    """The :class:`web.ActiveRequests` key of a bearer token's requests."""
    return ("token", token_hash)


def ingress_request_key(username: str) -> tuple[str, str]:
    """The :class:`web.ActiveRequests` key of a Home Assistant person's
    ingress requests (only Home Assistant renames that person)."""
    return ("ingress", username)


#: The ``authorize`` of a :class:`web.AuthConfig`.
Authorize = Callable[[web.AsyncRequest, "AuthContext", frozenset[str]], Awaitable[bool]]


def json_refusal(
    error: type[web.HTTPException], code: str, detail: str
) -> web.HTTPException:
    """``error`` with the body of :func:`~.security.error_response`."""
    response = error_response(error.status, code, detail)
    return error(body=bytes(response.body or b""), content_type="application/json")


def _unauthorized(_request: web.AsyncRequest) -> list[str]:
    # Without a ``WWW-Authenticate``: the SPA shows its own sign-in.
    raise json_refusal(web.HTTPUnauthorized, "UNAUTHORIZED", "Authentication required.")


def build_auth_config(
    strategy: AuthStrategy, authorize: Authorize
) -> web.AuthConfig[AuthContext]:
    """Who may call the household API: every route that isn't registered as
    public (:func:`socialhome.routes.setup_routes`) needs a person whom
    ``strategy`` recognises, else it answers 401.

    The person is at ``request[USER_KEY]``; handlers read it with
    :func:`current_user`. ``authorize`` checks the permissions of a route
    (:func:`socialhome.routes.space_seat_gate.authorize`).
    """
    return web.AuthConfig(
        principal=USER_KEY,
        verify=strategy.authenticate,
        authorize=authorize,
        challenges=_unauthorized,
    )


def current_user(request: web.AsyncRequest) -> AuthContext:
    """Return the :class:`AuthContext` of the request.

    Raises :class:`RuntimeError` on a public route, where nobody is asked to
    sign in.
    """
    ctx = request.get(USER_KEY)
    if ctx is None:
        raise RuntimeError(
            "no signed-in person on this request — is this route public?"
        )
    return ctx


def require_admin(request: web.AsyncRequest) -> AuthContext:
    """Return the context, raising ``web.HTTPForbidden`` if not admin."""
    ctx = current_user(request)
    if not ctx.is_admin:
        raise web.HTTPForbidden(reason="admin required")
    return ctx


# ─── Concrete strategies ─────────────────────────────────────────────────


class BearerTokenStrategy:
    """Authenticate via ``Authorization: Bearer <raw_token>``.

    The raw token is SHA-256 hashed and looked up in ``api_tokens`` via
    the :class:`AbstractUserRepo`. Tokens that are revoked or expired
    return ``None`` from the repo's ``get_user_by_token_hash``.
    """

    __slots__ = ("_active", "_user_repo")

    def __init__(self, user_repo, active: web.ActiveRequests | None = None) -> None:
        self._user_repo = user_repo
        self._active = active

    async def authenticate(self, request: web.AsyncRequest) -> AuthContext | None:
        header = request.headers.get("Authorization", "")
        if not header.startswith("Bearer "):
            # Also accept ``?token=`` for WebSocket upgrades — the ws.ts
            # client uses a query-string token since the browser
            # WebSocket API can't set custom headers.
            token = request.query.get("token")
            if not token:
                return None
        else:
            token = header[len("Bearer ") :].strip()
        if not token:
            return None

        token_hash = sha256_token_hash(token)
        if self._active is not None:
            self._active.add(request, token_request_key(token_hash))
        user = await self._user_repo.get_user_by_token_hash(token_hash)
        if user is None or not user.is_active():
            # A deprovisioned person's tokens stop working with them (and are
            # revoked: bringing them back is a fresh sign-in).
            return None
        return AuthContext.from_user(user, auth_method="api_token")


class HaIngressStrategy:
    """Authenticate via HA's Ingress headers (``X-Remote-User-Name``).

    The HA Supervisor sits in front of us as a reverse proxy and
    validates the ingress session token *before* forwarding the
    request to our container. By the time bytes reach this handler
    Supervisor has already authenticated the user — we trust the
    ``X-Remote-User-Name`` header it stamps in. Supervisor sets it
    from authenticated session state and explicitly **strips** any
    client-supplied ``X-Remote-User-*`` header on the inbound path
    (see ``supervisor/api/ingress.py``), so the value cannot be
    spoofed by the browser. This matches the convention every other
    HA add-on follows (node-red, vscode, file-editor, ESPHome…).

    The threat model is "Supervisor proxied this request" — if an
    operator misconfigures the add-on so its internal port is reachable
    bypassing Supervisor, ``X-Remote-User-Name`` becomes spoofable, but
    the same is true for every HA add-on. Closing that hole is a
    Supervisor-level concern, not an add-on-level concern.
    """

    __slots__ = ("_active", "_user_repo")

    def __init__(self, user_repo, active: web.ActiveRequests | None = None) -> None:
        self._user_repo = user_repo
        self._active = active

    async def authenticate(self, request: web.AsyncRequest) -> AuthContext | None:
        # Only trust ``X-Remote-User-Name`` when HA Core's ingress
        # proxy is in the path. ``X-Hass-Source: core.ingress`` is set
        # by direct assignment in ``homeassistant/components/hassio/
        # ingress.py``, overwriting any client-supplied value, so its
        # presence proves the request went through Core's authentication.
        if request.headers.get("X-Hass-Source") != "core.ingress":
            return None
        username = request.headers.get("X-Remote-User-Name")
        if not username:
            return None
        if self._active is not None:
            self._active.add(request, ingress_request_key(username))
        user = await self._user_repo.get(username)
        if user is None or not user.is_active():
            return None
        return AuthContext.from_user(user, auth_method="ha_ingress")


class ChainedStrategy:
    """Try each strategy in order — first one to return a context wins."""

    __slots__ = ("_strategies",)

    def __init__(self, *strategies: AuthStrategy) -> None:
        self._strategies = strategies

    async def authenticate(self, request: web.AsyncRequest) -> AuthContext | None:
        for s in self._strategies:
            ctx = await s.authenticate(request)
            if ctx is not None:
                return ctx
        return None


# Sentinel user_id stamped onto :class:`AuthContext` instances minted by
# :class:`SignedMediaStrategy`. The signed URL is a capability, not a user
# session — anything that downstream tries to query users by
# ``user_id == "__signed_url__"`` should miss the user table cleanly. Routes
# that serve signed media (the GET handlers under ``/api/media``,
# ``/api/users/{id}/picture``, ``/api/spaces/{id}/members/{user_id}/picture``)
# only call ``self.user`` for the auth check and never read ``user_id``.
SIGNED_URL_PRINCIPAL: str = "__signed_url__"

# Path families that can be reached via a signed URL. The pattern matches
# the canonical resource path only — query string is ignored. Any path that
# matches AND carries valid ``?exp=&sig=`` query params is authorised by
# :class:`SignedMediaStrategy`.
#
# Every media pattern below is a *per-resource* capability: the signature
# covers the full path, so a leaked URL exposes exactly one file.
# ``/api/map/tiles`` is deliberately broader — its coordinates live in the
# query string, which the HMAC does not cover, so one signature authorises
# every tile. That is the only workable shape (Leaflet substitutes
# ``{z}/{x}/{y}`` client-side and can never request a per-tile signature)
# and it is safe: the capability is "fetch public map tiles through this
# instance", which exposes no user data whatsoever.
_SIGNED_PATH_PATTERNS: tuple[str, ...] = (
    r"^/api/media/[^/]+$",
    r"^/api/users/[^/]+/picture$",
    r"^/api/spaces/[^/]+/members/[^/]+/picture$",
    r"^/api/spaces/[^/]+/authors/[^/]+/picture$",
    r"^/api/spaces/[^/]+/cover$",
    r"^/api/spaces/[^/]+/icon$",
    r"^/api/gfs/[^/]+/moments/users/[^/]+/picture$",
    r"^/api/map/tiles$",
)


class SignedMediaStrategy:
    """Authenticate browser-loaded media via short-lived ``?exp=&sig=``.

    Reads the :class:`MediaUrlSigner` from ``request.app[media_signer_key]``
    so the strategy can be instantiated at app-build time even though the
    signer itself is created later in ``_on_startup`` (it depends on the
    instance identity seed). If the signer isn't ready yet, this strategy
    declines and the chain falls back to bearer auth.
    """

    __slots__ = ("_compiled_patterns",)

    def __init__(self) -> None:
        self._compiled_patterns = tuple(re.compile(p) for p in _SIGNED_PATH_PATTERNS)

    async def authenticate(self, request: web.AsyncRequest) -> AuthContext | None:
        # A media path in both readings of an encoded slash: ``/api/spaces/x%2Fcover`` routes to the space
        # named ``x/cover``, so the signature of the cover of ``x`` must not
        # open it.
        if not all(
            any(p.match(path) for p in self._compiled_patterns)
            for path in (request.path, segmented_path(request))
        ):
            return None
        signer: MediaUrlSigner | None = request.app.state.get(media_signer_key)
        if signer is None:
            return None
        exp = request.query.get("exp", "")
        sig = request.query.get("sig", "")
        if not exp or not sig:
            return None
        if not signer.verify(request.path, exp, sig):
            return None
        return AuthContext(
            user_id=SIGNED_URL_PRINCIPAL,
            username=SIGNED_URL_PRINCIPAL,
            is_admin=False,
            auth_method="signed_url",
            metadata={},
        )
