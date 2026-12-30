"""What protects the routes of the household API: who may call each one, and
how often (:func:`socialhome.routes.setup_routes`)."""

from __future__ import annotations

import re

import pytest
from wirehawk import web

from socialhome.auth import USER_KEY
from socialhome.routes.space_seat_gate import SPACE_SEAT

pytestmark = pytest.mark.security

#: Every route nobody has to sign in for. Adding one is a decision: it needs a
#: check of its own, or nothing to protect.
PUBLIC = {
    "/healthz",
    "/api/auth/token",
    "/api/auth/redeem-password-reset",
    # First boot; each handler refuses once the household is set up.
    "/api/instance/config",
    "/api/setup/standalone",
    "/api/setup/ha/persons",
    "/api/setup/ha/owner",
    "/api/setup/haos/complete",
    "/api/setup/recovery/restore",
    # The envelope is signed.
    "/federation/inbox/{inbox_id}",
    # A token of its own: the bot's, the link's, the calendar feed's.
    "/api/bot-bridge/spaces/{id}",
    "/api/invite-links/{token}/code",
    "/api/spaces/{id}/calendar/export.ics",
    # A signed URL or a cookie for this path.
    "/api/apps/{app_id}/bundle/{tail:.*}",
}

_SPA = {"/", "/manifest.json", "/sw.js", "/favicon.svg", "/assets/{tail}"}


def _routes(client) -> tuple[web.RouteProtection, ...]:
    return client.app.protection_report().routes


def _limit(client, method: str, path: str) -> web.RateLimit:
    """The one limit of a method: its own route's, else the view's."""
    found = {r.method: r for r in _routes(client) if r.path == path}
    (limit,) = (found.get(method) or found["*"]).rate_limits
    return limit


def _sample(path: str) -> str:
    """A URL for a route pattern."""
    path = path.replace("{weekday:[0-6]}", "1")
    return re.sub(r"\{[^{}]*(?:\{[^{}]*\}[^{}]*)*\}", "x1", path)


async def test_the_public_routes(client):
    public = {
        r.path for r in _routes(client) if r.auth_policy is not web.AuthPolicy.REQUIRED
    }
    spa = {p for p in public if p in _SPA or p.startswith("/{tail:")}
    assert public - spa == PUBLIC


async def test_every_other_route_asks_for_a_person(client):
    for r in _routes(client):
        if r.auth_policy is web.AuthPolicy.REQUIRED:
            assert r.auth is not None and r.auth.principal is USER_KEY, r.path
            assert r.rate_limits, r.path


async def test_every_route_of_a_space_asks_for_a_seat(client):
    """Registered outside the ``spaces`` table, a route would tell anybody
    whether a space exists."""
    below = re.compile(r"/api/spaces/\{(id|space_id)\}(/|$)")
    checked = 0
    for r in _routes(client):
        if below.match(r.path) and r.path not in PUBLIC:
            assert r.permissions == (SPACE_SEAT,), r.path
            checked += 1
        else:
            assert not r.permissions, r.path
    assert checked > 100


async def test_signed_out_every_protected_route_answers_401(client):
    methods = ("GET", "POST", "PUT", "PATCH", "DELETE")
    for r in _routes(client):
        if r.auth_policy is not web.AuthPolicy.REQUIRED:
            continue
        for method in methods if r.method == "*" else (r.method,):
            got = await client.request(method, _sample(r.path))
            assert got.status_code == 401, (method, r.path)
            assert got.json()["error"]["code"] == "UNAUTHORIZED"
            assert "WWW-Authenticate" not in got.headers


@pytest.mark.parametrize(
    "path", ["/api/apps/x%2Fbundle%2Fy/store", "/api/spaces/x%2Fcalendar%2Fexport.ics"]
)
async def test_an_encoded_slash_does_not_make_a_path_public(client, path):
    """An app named ``x/bundle/y`` is no bundle."""
    assert (await client.get(path)).status_code == 401


async def test_an_unknown_api_path_is_a_404(client):
    """Not the SPA's page, signed in or not."""
    assert (await client.get("/api/nothing-here")).status_code == 404


@pytest.mark.parametrize(
    ("path", "limit"),
    [
        ("/api/media/{filename}", 600),
        ("/api/users/{user_id}/picture", 600),
        ("/api/spaces/{id}/members/{user_id}/picture", 600),
        ("/api/spaces/{id}/authors/{user_id}/picture", 600),
        ("/api/spaces/{id}/cover", 600),
        ("/api/spaces/{id}/icon", 600),
        # An upstream fetch each: one budget for the household.
        ("/api/gfs/{gfs_id}/moments/users/{user_id}/picture", 300),
        ("/api/map/tiles", 1200),
    ],
)
async def test_browser_loaded_pictures_have_budgets_of_their_own(client, path, limit):
    """Signed ``<img>`` fetches shared one 60/min budget per path family."""
    got = _limit(client, "GET", path)
    assert (got.limit, got.window) == (limit, 60)
    sharing = [r.path for r in _routes(client) if got in r.rate_limits]
    assert sharing == [path]


async def test_pairing_handshakes_and_inboxes_do_not_starve_each_other(client):
    """Pairing a room of households is ~3 calls each, and the inbox lists
    refetch on WS events."""
    handshake = _limit(client, "POST", "/api/pairing/initiate")
    assert (handshake.limit, handshake.window) == (30, 60)
    for step in ("accept", "confirm", "auto-pair-requests/{request_id}/approve"):
        assert _limit(client, "POST", f"/api/pairing/{step}") is handshake
    inbox = _limit(client, "GET", "/api/pairing/auto-pair-requests")
    assert _limit(client, "GET", "/api/pairing/relay-requests") is inbox
    connections = _limit(client, "GET", "/api/pairing/connections")
    assert len({id(handshake), id(inbox), id(connections)}) == 3


async def test_trickle_ice_does_not_use_up_a_call(client):
    """Regression (live group call): 300/min of ICE candidates used up the
    10/min that starting a call is checked against."""
    call = _limit(client, "POST", "/api/calls")
    assert call.limit == 10
    for step, limit in (("ice", 300), ("answer", 60), ("join", 30), ("quality", 30)):
        got = _limit(client, "POST", f"/api/calls/{{call_id}}/{step}")
        assert got.limit == limit
        assert got is not call


async def test_reading_is_looser_than_writing(client):
    """The same path, another budget: a page of cards or an opened space reads
    a lot, creating stays tight."""
    default = _limit(client, "GET", "/api/feed")
    for path, read, write in (
        ("/api/bazaar", 300, 60),
        ("/api/bazaar/{id}/bids", 300, 60),
        ("/api/spaces", 600, 20),
        ("/api/spaces/{id}/join-requests", 600, 20),
        ("/api/spaces/{id}/invite-tokens", 600, 30),
    ):
        assert _limit(client, "GET", path).limit == read, path
        assert _limit(client, "POST", path).limit == write, path
    assert _limit(client, "POST", "/api/bazaar/{id}/offers") is default
    assert _limit(client, "GET", "/api/me/corner").limit == 120
    assert _limit(client, "PATCH", "/api/me") is default
    assert _limit(client, "POST", "/api/feed/posts").limit == 30
    assert _limit(client, "GET", "/api/feed/posts/{id}/comments") is default
    audience = _limit(client, "PATCH", "/api/highlights/{id}/audience")
    assert (audience.limit, audience.window) == (6, 3600)


@pytest.mark.parametrize(
    ("method", "path", "limit"),
    [
        ("POST", "/api/spaces/{id}/ban", 5),
        ("POST", "/api/spaces/join", 20),
        ("POST", "/api/spaces/invite-link", 10),
        ("POST", "/api/spaces/{id}/remote-invites", 30),
        ("POST", "/api/spaces/{id}/subscribe", 20),
        ("POST", "/api/me/tokens", 10),
        ("POST", "/api/link-preview", 30),
        ("POST", "/api/presence/location", 300),
        ("POST", "/api/gallery/share", 10),
        ("POST", "/api/gallery/albums/{album_id}/items", 300),
        ("GET", "/api/gallery/albums", 600),
        ("POST", "/api/apps/{app_id}/messages", 300),
        ("GET", "/api/apps/{app_id}/store", 300),
        ("PUT", "/api/apps/{app_id}/store/{key}", 300),
        ("GET", "/api/conversations", 600),
        ("POST", "/api/calls/{call_id}/hangup", 30),
        ("GET", "/api/calls/ice-servers", 30),
    ],
)
async def test_the_other_limits(client, method, path, limit):
    got = _limit(client, method, path)
    assert (got.limit, got.window) == (limit, 60)
