"""Tests for socialhome.route_limits, on a server of their own: which route has
which limit is in ``tests/routes/test_route_protection.py``."""

from __future__ import annotations

import pytest
from wirehawk import web

from socialhome.auth import SIGNED_URL_PRINCIPAL, AuthContext, build_auth_config
from socialhome.rate_limiter import ingress_client_key
from socialhome.route_limits import RouteLimits


class _HeaderStrategy:
    """Whoever ``X-User`` names."""

    async def authenticate(self, request: web.AsyncRequest) -> AuthContext | None:
        user = request.headers.get("X-User")
        if user is None:
            return None
        return AuthContext(user, user, is_admin=False, auth_method="test")


async def _refuse_all(_request, _ctx, _permissions) -> bool:
    return False


async def _ok(_request: web.AsyncRequest) -> web.Response:
    return web.Response(text="ok")


def _app(limits: RouteLimits) -> web.Application:
    app = web.Application(
        auth=build_auth_config(_HeaderStrategy(), _refuse_all),
        rate_limit=limits.default,
    )
    app.add_route(
        "GET", "/api/users/{id}/picture", _ok, rate_limit=limits.user_pictures
    )
    app.add_route("GET", "/api/map/tiles", _ok, rate_limit=limits.map_tiles)
    app.add_route("POST", "/api/tokens", _ok, rate_limit=limits.api_tokens)
    app.add_route(
        "GET", "/api/closed", _ok, rate_limit=limits.api_tokens, permissions={"no"}
    )
    for path in ("/api/feed", "/api/feed/posts/{id}", "/api/tasks"):
        app.add_route("GET", path, _ok)
    return app


@pytest.fixture
async def make_client(app_client):
    async def make(limits: RouteLimits | None = None):
        return await app_client(_app(limits or RouteLimits()))

    return make


async def _statuses(client, times: int, path: str, **headers: str) -> set[int]:
    method = "POST" if path == "/api/tokens" else "GET"
    named = {k.replace("_", "-"): v for k, v in headers.items()}
    return {
        (await client.request(method, path, headers=named)).status_code
        for _ in range(times)
    }


async def test_a_limit_counts_each_person_alone(make_client):
    client = await make_client()
    assert await _statuses(client, 10, "/api/tokens", X_User="u1") == {200}
    assert await _statuses(client, 1, "/api/tokens", X_User="u1") == {429}
    assert await _statuses(client, 1, "/api/tokens", X_User="u2") == {200}


async def test_a_refusal_says_when_to_come_back(make_client):
    client = await make_client()
    await _statuses(client, 10, "/api/tokens", X_User="u1")
    refused = await client.post("/api/tokens", headers={"X-User": "u1"})
    assert refused.status_code == 429
    error = refused.json()["error"]
    assert error["code"] == "RATE_LIMITED"
    assert 0 < error["retry_after"] <= 60
    assert refused.headers["Retry-After"] == str(error["retry_after"])


async def test_the_default_counts_per_api_area(make_client):
    """Every route under ``/api/feed`` shares one budget; it doesn't touch
    ``/api/tasks``."""
    client = await make_client()
    assert await _statuses(client, 30, "/api/feed", X_User="u1") == {200}
    assert await _statuses(client, 30, "/api/feed/posts/p1", X_User="u1") == {200}
    assert await _statuses(client, 1, "/api/feed/posts/p2", X_User="u1") == {429}
    assert await _statuses(client, 1, "/api/tasks", X_User="u1") == {200}


async def test_signed_media_counts_per_client(make_client):
    """Regression (F2): signed picture URLs authenticate as one constant
    principal, so every browser in the household shared a single budget."""
    client = await make_client(RouteLimits(client_key=lambda r: r.headers["X-Client"]))
    path = "/api/users/u1/picture"
    signed = {"X_User": SIGNED_URL_PRINCIPAL}
    assert await _statuses(client, 600, path, X_Client="a", **signed) == {200}
    assert await _statuses(client, 1, path, X_Client="a", **signed) == {429}
    assert await _statuses(client, 1, path, X_Client="b", **signed) == {200}
    # A signed-in person counts alone, whatever the client.
    assert await _statuses(client, 1, path, X_Client="a", X_User="u1") == {200}


async def test_behind_ingress_a_client_is_the_ha_user(make_client):
    """Every browser has the Supervisor's address there."""
    client = await make_client(RouteLimits(client_key=ingress_client_key))
    path = "/api/users/u1/picture"
    signed = {"X_User": SIGNED_URL_PRINCIPAL, "X_Hass_Source": "core.ingress"}
    a, b = {"X_Remote_User_Id": "ha-a"}, {"X_Remote_User_Id": "ha-b"}
    assert await _statuses(client, 600, path, **signed, **a) == {200}
    assert await _statuses(client, 1, path, **signed, **a) == {429}
    assert await _statuses(client, 1, path, **signed, **b) == {200}


async def test_elsewhere_the_ha_user_header_names_nobody(make_client):
    """Outside ingress nothing strips ``X-Remote-User-*``: a client must not
    pick its own budget by sending one."""
    client = await make_client()
    path = "/api/users/u1/picture"
    signed = {"X_User": SIGNED_URL_PRINCIPAL, "X_Hass_Source": "core.ingress"}
    for i in range(600):
        got = await _statuses(client, 1, path, X_Remote_User_Id=f"x{i}", **signed)
        assert got == {200}
    assert await _statuses(client, 1, path, X_Remote_User_Id="new", **signed) == {429}


async def test_what_the_permissions_refuse_counts(make_client):
    client = await make_client()
    assert await _statuses(client, 10, "/api/closed", X_User="u1") == {403}
    assert await _statuses(client, 1, "/api/closed", X_User="u1") == {429}


async def test_a_signed_out_request_counts_for_nobody(make_client):
    client = await make_client()
    assert await _statuses(client, 30, "/api/tokens") == {401}


async def test_applications_do_not_share_counts(make_client):
    first, second = await make_client(), await make_client()
    await _statuses(first, 10, "/api/tokens", X_User="u1")
    assert await _statuses(second, 1, "/api/tokens", X_User="u1") == {200}
