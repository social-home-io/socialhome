"""The household dashboard's application.

Served on its own port (:class:`~socialhome.dashboard.server.DashboardServer`)
for a wall tablet. It shares nothing with the main app's request
pipeline: no main-app sign-in, no bearer tokens and **no** HA ingress
headers — on this port ``X-Hass-Source`` / ``X-Remote-User-Name`` come
straight from the network and are spoofable. The only credential is the
signed session cookie (:mod:`socialhome.dashboard.auth`) — except under
``/api/display/v1/``, the wall-panel API, where the only credential is
a paired panel's bearer token (:mod:`socialhome.dashboard.display_api`);
the two never cross: each group of routes has its own
:class:`web.AuthConfig`, and the server asks only that one.

The server itself refuses a foreign ``Host`` (DNS rebinding,
:func:`allowed_hosts`). Middleware order: body-size cap → same-origin check
on ``POST`` (not for the panel API, which has no cookie authority). The
sign-in follows, for every route not registered as public; with the lock
below it is the *session guard* other modules speak of.

A privacy-locked session (``SessionClaims.locked``) reaches only
``/lock`` and ``/unlock``. Every other non-public route has the permission
:data:`~.keys.UNLOCKED`, and :func:`_authorize` answers in its place — the lock screen for a page view, a marker for a
``/fragment/…`` (:data:`~.views.LOCKED_FRAGMENT`), ``423`` for anything
else (``/avatar/…``, ``/tiles/…``, writes) — so no view can leak a
person, nor a map tile the area the wall was looking at.
"""

from __future__ import annotations

import ipaddress
import logging
import re
from collections.abc import Iterable
from dataclasses import replace
from urllib.parse import quote, urlsplit

from wirehawk import web

from ..hardening import (
    build_body_size_middleware,
)
from ..http_server import Answer, household_server_config
from ..services.dashboard_display_service import DashboardDisplayService
from ..services.dashboard_settings_service import DashboardSettingsService
from .auth import (
    COOKIE_NAME,
    REVOKED_LOCKED,
    REVOKED_SIGNED_OUT,
    DashboardAuth,
    SessionClaims,
    StaleSessionError,
)
from .avatars import AvatarImages
from .display_api import (
    is_display_api,
    register_display_routes,
)
from .emoji import EmojiImages
from .keys import (
    AUTH_KEY,
    AVATARS_KEY,
    CLAIMS_KEY,
    DISPLAYS_KEY,
    EMOJI_KEY,
    HOUSEHOLD_NAME_KEY,
    HOUSEHOLD_THEME_KEY,
    HOUSEHOLD_TZ_KEY,
    MAP_PICTURES_KEY,
    PHOTO_PICTURES_KEY,
    PHOTOS_KEY,
    RENDERER_KEY,
    SETTINGS_KEY,
    SNAPSHOTS_KEY,
    TILES_KEY,
    UNLOCKED,
    DashboardPhotos,
    DashboardSnapshots,
    DashboardTiles,
    HouseholdNameFn,
    HouseholdThemeFn,
    HouseholdTzFn,
)
from .map_png import MapPictures
from .photo_png import PhotoPictures
from .policy import DASHBOARD_CSP_DIRECTIVES, build_dashboard_csp
from .render import DashboardRenderer
from .views import (
    LOCKED_FRAGMENT,
    LOCKED_HEADER,
    register_routes,
    render_lock_screen,
    set_session_cookie,
)

log = logging.getLogger(__name__)

__all__ = [
    "DASHBOARD_CSP_DIRECTIVES",
    "DEFAULT_LOCAL_HOSTNAMES",
    "MAX_BODY_BYTES",
    "SESSION_AUTH",
    "allowed_hosts",
    "build_dashboard_app",
    "build_dashboard_csp",
    "host_allowed",
    "normalise_host",
]

#: Single-label names always accepted in ``Host`` (the HA OS default).
DEFAULT_LOCAL_HOSTNAMES = frozenset({"homeassistant"})

#: Home-network name suffixes always accepted in ``Host``.
LOCAL_HOST_SUFFIXES = (".local", ".lan", ".home", ".internal", ".home.arpa")

#: The dashboard only ever receives a login form.
MAX_BODY_BYTES = 16 * 1024

_STATIC_PREFIX = "/static/"
_FRAGMENT_PREFIX = "/fragment/"
_AVATAR_PREFIX = "/avatar/"
_TILES_PREFIX = "/tiles/"
_PHOTO_PREFIX = "/photo/"
#: Loaded by ``<img>`` / page JS: a locked tablet gets 423, not the page.
_ASSET_PREFIXES = (_AVATAR_PREFIX, _TILES_PREFIX, _PHOTO_PREFIX)
_DEFAULT_CSP = build_dashboard_csp()

#: On every response, the errors the server answers itself included. A page
#: that needs another CSP sets its own.
_SECURITY_HEADERS = web.SecurityHeadersConfig(
    frame_options=web.FrameOptions.DENY,
    # Not ``no-referrer``: under it browsers send ``Origin: null`` on our
    # own form POSTs, which the same-origin check must refuse. Nothing
    # leaves the origin either way — the dashboard links nowhere else.
    referrer_policy=web.ReferrerPolicy.SAME_ORIGIN,
    # Wake lock keeps the wall tablet's screen on (dashboard.js).
    permissions_policy=(
        "camera=(), microphone=(), geolocation=(), screen-wake-lock=(self)"
    ),
    content_security_policy=_DEFAULT_CSP,
    extra={"X-XSS-Protection": "0"},
)


async def _no_store(request: web.Request, response: web.StreamResponse) -> None:
    if request.path.startswith(_STATIC_PREFIX):
        return
    if (
        (request.path.startswith(_ASSET_PREFIXES) or is_display_api(request.path))
        and response.status in (200, 304)
        and "Cache-Control" in response.headers
    ):
        # A shown person's picture or a map tile (``private, no-cache``),
        # or a panel API answer revalidated by ``ETag``: the view set it.
        return
    # Pages, redirects (which may carry Set-Cookie) and errors are
    # per-session — never cache them; only static files and avatars may be.
    response.headers["Cache-Control"] = "no-store"


def normalise_host(name: str) -> str:
    """A host name as the allow-list compares it (lower-case, no root dot)."""
    return name.strip().lower().rstrip(".")


def host_allowed(host: str, extra: frozenset[str]) -> bool:
    """Will the dashboard answer a request whose ``Host`` is ``host``? The
    server decides (:func:`allowed_hosts`); this tells the admin beforehand.

    The port is ignored. Accepted: IP literals (IPv6 bracketed),
    ``localhost``, home-network suffixes (:data:`LOCAL_HOST_SUFFIXES`) and
    the names in ``extra`` (already normalised: the machine's own
    hostnames, ``homeassistant`` and any admin-set address). Other
    single-label names are refused — that includes the decimal / hex
    IPv4 spellings (``2130706433``). Everything else is refused, so a public DNS
    name rebound to the tablet's LAN address can't reach the dashboard
    with the victim browser's cookie.
    """
    text = host.strip().lower()
    if text.startswith("[") and "%" not in text:  # browsers send no zone
        end = text.find("]")
        rest = text[end + 1 :]
        if end == -1 or (rest and re.fullmatch(r":\d{1,5}", rest) is None):
            return False
        try:
            ipaddress.IPv6Address(text[1:end])
        except ValueError:
            return False
        return True
    name, sep, port = text.rpartition(":")
    if not sep:
        name = text
    elif not port.isdigit() or ":" in name:
        return False
    name = name.rstrip(".")
    if not name:
        return False
    if name == "localhost" or name in DEFAULT_LOCAL_HOSTNAMES or name in extra:
        return True
    try:
        ipaddress.ip_address(name)
    except ValueError:
        pass
    else:
        return True
    return name.endswith(LOCAL_HOST_SUFFIXES)


def allowed_hosts(names: Iterable[str]) -> tuple[str | web.HostGroup, ...]:
    """``ServerConfig(allowed_hosts=...)`` of the dashboard: what
    :func:`host_allowed` accepts with ``names`` as its ``extra``.

    A name no browser could send (a machine called ``my box``) is left out, so
    it can't keep the dashboard from starting.
    """
    usable = []
    for name in sorted({normalise_host(n) for n in names}):
        try:
            web.ServerConfig(allowed_hosts=[name])
        except ValueError:
            log.warning("household dashboard: %r is not a usable host name", name)
        else:
            usable.append(name)
    return (
        web.HostGroup.IP_ADDRESSES,
        "localhost",
        *sorted(DEFAULT_LOCAL_HOSTNAMES),
        *(f"*{suffix}" for suffix in LOCAL_HOST_SUFFIXES),
        *usable,
    )


def _same_origin(request: web.AsyncRequest) -> bool:
    """``Origin`` (else ``Referer``) names this very host.

    Only the ``Host`` header is compared — never ``X-Forwarded-Host``,
    which a client could set.
    """
    source = request.headers.get("Origin") or request.headers.get("Referer")
    if not source:
        return False
    try:
        netloc = urlsplit(source).netloc
    except ValueError:
        return False
    return bool(netloc) and netloc.lower() == request.host.lower()


async def _csrf_middleware(request: web.AsyncRequest, handler) -> web.StreamResponse:
    # The panel API never reads the cookie (bearer token only), so a
    # cross-site request has no ambient credential to ride on there.
    if (
        request.method == "POST"
        and not is_display_api(request.path)
        and not _same_origin(request)
    ):
        log.info("household dashboard: refused cross-origin POST to %s", request.path)
        return web.Response(status=403, text="Forbidden")
    return await handler(request)


async def _verify_session(request: web.AsyncRequest) -> SessionClaims | None:
    """The session of the tablet's cookie."""
    auth = request.app[AUTH_KEY]
    claims = await auth.verify(request.cookies.get(COOKIE_NAME))
    if claims is None:
        return None
    auth.touch()
    if claims.locked and not (await request.app[SETTINGS_KEY].get()).pin_set:
        # The PIN was removed: nothing could unlock this tablet any more.
        claims = replace(claims, locked=False)
    return claims


async def _authorize(
    request: web.AsyncRequest, claims: SessionClaims, permissions: frozenset[str]
) -> bool:
    """:data:`~.keys.UNLOCKED` for a tablet that isn't privacy-locked; a locked
    one gets :func:`_locked_response` instead of the route."""
    if permissions != {UNLOCKED}:
        return False  # a permission nobody checks opens nothing
    if claims.locked:
        raise Answer(await _locked_response(request))
    return True


def _ask_to_sign_in(request: web.AsyncRequest) -> list[str]:
    # Only a page view (GET) is sent to the login form; HEAD, POST and
    # ``/fragment/`` requests (fetched by page JS) get a plain 401.
    if request.method == "GET" and not request.path.startswith(
        (_FRAGMENT_PREFIX, _TILES_PREFIX)
    ):
        raise web.HTTPFound("/login?next=" + quote(request.path_qs, safe=""))
    raise web.HTTPUnauthorized(text="Unauthorized")


#: The tablets' sign-in: the session cookie.
SESSION_AUTH = web.AuthConfig(
    principal=CLAIMS_KEY,
    verify=_verify_session,
    authorize=_authorize,
    challenges=_ask_to_sign_in,
)


async def _renew_session(request: web.Request, response: web.StreamResponse) -> None:
    """A new cookie for a tablet in use, with the page it loads."""
    claims = request.get(CLAIMS_KEY)
    if claims is None or not _may_renew(request, response):
        return
    auth = request.app[AUTH_KEY]
    if not auth.needs_renewal(claims):
        return
    # Re-checked now, not at the sign-in: a ``/lock`` (or a PIN sign-out)
    # may have revoked this cookie while the request was in flight.
    reason = auth.revocation(claims)
    if reason == REVOKED_SIGNED_OUT:
        return
    try:
        renewed = await auth.issue(
            claims.keep,
            locked=claims.locked or reason == REVOKED_LOCKED,
            # Same session: same revocation entry, same PIN bucket.
            session_id=claims.session_id,
            continuing=claims,
        )
    except StaleSessionError:
        # The cookie key was replaced while this was in flight: the session
        # is signed out — nothing to renew.
        return
    await set_session_cookie(response, request, renewed, keep=claims.keep)


#: The page routes whose loads renew the cookie (an allow-list): Home,
#: its Messages, Notes and Map tabs, a person page.
_RENEWING_PATH = re.compile(r"/(?:p/[^/]+|messages|notes|map)?")


def _may_renew(request: web.Request, response: web.StreamResponse) -> bool:
    """Only a ``200`` page load (``GET`` / ``HEAD`` of ``/``,
    ``/messages``, ``/notes``, ``/map`` or ``/p/{id}``) renews the cookie
    — an allow-list by path and status. Never a ``/fragment/`` fetch, an
    avatar, a map tile, a static file or a form ``POST``: such a response can land
    after a ``/lock`` (sent with the pre-lock cookie) and must not
    overwrite the locked cookie. Never a non-``200`` answer: an unlocked
    tablet's 404 (an unknown or hidden person, a tab that is off) or a
    tab's 303 (at night; Map also with nobody located). And never over a
    cookie the view set itself.

    A *locked* tablet is answered with the lock screen, a
    ``200`` on any of these paths (even ``/p/<unknown>`` or a tab that is
    off) — so it does renew, into a cookie that is still locked
    (:func:`_renew_session` re-issues ``locked``). Harmless: it only
    keeps the locked session alive."""
    return (
        request.method in ("GET", "HEAD")
        and response.status == 200
        and _RENEWING_PATH.fullmatch(request.path) is not None
        and COOKIE_NAME not in response.cookies
    )


async def _locked_response(request: web.AsyncRequest) -> web.Response:
    """What a privacy-locked tablet gets instead of any content route."""
    if request.path.startswith(_FRAGMENT_PREFIX):
        return web.Response(
            text=LOCKED_FRAGMENT,
            content_type="text/html",
            charset="utf-8",
            headers={LOCKED_HEADER: "1"},
        )
    if request.method in ("GET", "HEAD") and not request.path.startswith(
        _ASSET_PREFIXES
    ):
        # 200, not a redirect: a reload keeps showing the lock screen.
        return await render_lock_screen(request)
    return web.Response(status=423, text="Locked")


def build_dashboard_app(
    *,
    settings_service: DashboardSettingsService,
    auth: DashboardAuth,
    displays: DashboardDisplayService,
    renderer: DashboardRenderer,
    household_name: HouseholdNameFn,
    household_tz: HouseholdTzFn,
    household_theme: HouseholdThemeFn,
    snapshots: DashboardSnapshots,
    tiles: DashboardTiles | None = None,
    photos: DashboardPhotos | None = None,
    hosts: Iterable[str] = (),
) -> web.Application:
    """A fresh dashboard application (one per :meth:`DashboardServer.start`).

    ``hosts`` are the names it answers to besides the home-network ones
    (:func:`allowed_hosts`): this machine's own and that of the admin-set
    address.

    Its ``config`` holds the server settings but the address, which
    :class:`~.server.DashboardServer` decides.

    Does no filesystem work — ``renderer`` (templates + static files) is
    built once by the caller at wiring time — so it is safe to call from
    the server's async start path.
    """
    app = web.Application(
        config=household_server_config(
            max_body_size=MAX_BODY_BYTES,
            security_headers=_SECURITY_HEADERS,
            error_headers={"Cache-Control": "no-store"},
            allowed_hosts=allowed_hosts(hosts),
        ),
        middlewares=[
            build_body_size_middleware(
                json_max_bytes=MAX_BODY_BYTES, media_max_bytes=MAX_BODY_BYTES
            ),
            _csrf_middleware,
        ],
        auth=SESSION_AUTH,
    )
    app[SETTINGS_KEY] = settings_service
    app[AUTH_KEY] = auth
    app[DISPLAYS_KEY] = displays
    app[RENDERER_KEY] = renderer
    app[HOUSEHOLD_NAME_KEY] = household_name
    app[HOUSEHOLD_TZ_KEY] = household_tz
    app[HOUSEHOLD_THEME_KEY] = household_theme
    app[SNAPSHOTS_KEY] = snapshots
    app[AVATARS_KEY] = AvatarImages()
    app[EMOJI_KEY] = EmojiImages()
    if tiles is not None:
        app[TILES_KEY] = tiles
        app[MAP_PICTURES_KEY] = MapPictures(
            tiles=tiles,
            emoji=app[EMOJI_KEY],
            avatars=app[AVATARS_KEY],
            pictures=snapshots.avatar,
        )
    if photos is not None:
        app[PHOTOS_KEY] = photos
        app[PHOTO_PICTURES_KEY] = PhotoPictures()
    app.on_response_prepare.append(_no_store)
    app.on_response_prepare.append(_renew_session)
    register_routes(app)
    register_display_routes(app)
    return app
