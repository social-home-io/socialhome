"""``GfsBaseView`` across every route: HEAD, JSON bodies and body caps."""

from __future__ import annotations

import re

import pytest

from socialhome.global_server.admin import hash_password
from socialhome.global_server.app_keys import gfs_admin_repo_key
from socialhome.global_server.config import GfsConfig
from socialhome.global_server.routes.base import SIGNED_JSON_MAX_BYTES, GfsBaseView
from socialhome.global_server.routes.highlight_rtc import SDP_BODY_MAX_BYTES
from socialhome.global_server.server import create_gfs_app
from tests.http_harness import AsyncTestClient

_BODY_METHODS = ("POST", "PUT", "PATCH", "DELETE")


@pytest.fixture
async def client(tmp_dir):
    """A GFS with the admin logged in, so the admin API is reached too."""
    app = create_gfs_app(
        GfsConfig(
            host="127.0.0.1",
            port=0,
            base_url="http://gfs.test",
            data_dir=str(tmp_dir),
            instance_id="gfs-test",
        )
    )
    async with AsyncTestClient(app) as tc:
        await app[gfs_admin_repo_key].set_config(
            "admin_password_hash", hash_password("admin-pw")
        )
        login = await tc.post("/admin/login", json={"password": "admin-pw"})
        assert login.status_code == 200
        tc._app = app
        yield tc


def _path(template: str) -> str:
    """A concrete path for a route template: ``{name}`` → ``x``, and
    ``{name:regex}`` → a value the regex takes."""
    out, i = [], 0
    while i < len(template):
        if template[i] != "{":
            out.append(template[i])
            i += 1
            continue
        depth, j = 1, i + 1
        while depth:
            depth += {"{": 1, "}": -1}.get(template[j], 0)
            j += 1
        _name, _, pattern = template[i + 1 : j - 1].partition(":")
        candidates = ("x", "0" * 64, "0" * 32, "1")
        out.append(next(c for c in candidates if re.fullmatch(pattern or ".+", c)))
        i = j
    return "".join(out)


def _view_routes(app):
    return [
        route
        for route in app.router
        if isinstance(route.handler, type) and not route.prefix
    ]


def test_every_view_is_a_gfs_base_view(client):
    """HEAD, body parsing and caps live in the base view: no route skips it."""
    others = [
        route.path
        for route in _view_routes(client._app)
        if not issubclass(route.handler, GfsBaseView)
    ]
    assert others == []


async def test_head_is_405_on_every_view_without_a_head_handler(client):
    """wirehawk would serve HEAD with ``get``; on a relay or on-demand media
    URL that makes the author upload for nothing."""
    checked = 0
    for route in _view_routes(client._app):
        allowed = route.handler.allowed_methods
        if "GET" not in allowed or "HEAD" in allowed:
            continue
        resp = await client.request("HEAD", _path(route.path))
        assert resp.status_code == 405, route.path
        assert "GET" in resp.headers["Allow"], route.path
        checked += 1
    assert checked > 20


@pytest.mark.parametrize("path", ["/", "/healthz"])
async def test_head_on_plain_get_routes(client, path):
    """Function GET routes keep HEAD (as they always had); a view still 405s."""
    resp = await client.request("HEAD", path)
    assert resp.status_code == (200 if path == "/" else 405)


@pytest.mark.parametrize("body", [b"[]", b'"x"', b"3", b"null"])
async def test_a_json_body_that_is_no_object_is_never_a_500(client, body):
    """Every route taking a body answers a non-object JSON body with a 4xx."""
    targets = []
    for route in client._app.router:
        if route.prefix:
            continue
        if isinstance(route.handler, type):
            methods = [m for m in _BODY_METHODS if m in route.handler.allowed_methods]
        else:
            methods = [route.method] if route.method in _BODY_METHODS else []
        targets += [(m, _path(route.path)) for m in methods]
    # Logging out ends the admin session the admin API needs: last.
    targets.sort(key=lambda t: t[1] == "/admin/logout")
    assert len(targets) > 40
    for method, path in targets:
        resp = await client.request(
            method,
            path,
            content=body,
            headers={"Content-Type": "application/json"},
        )
        assert resp.status_code < 500, (method, path, resp.status_code)


async def test_highlight_token_revoke_with_a_list_body_is_400(client):
    resp = await client.post("/gfs/highlight_tokens/tok/revoke", json=[])
    assert resp.status_code == 400


@pytest.mark.parametrize(
    ("path", "cap"),
    [
        ("/gfs/register", SIGNED_JSON_MAX_BYTES),
        ("/gfs/appeal", SIGNED_JSON_MAX_BYTES),
        ("/gfs/highlights/hl/publish", SIGNED_JSON_MAX_BYTES),
        ("/gfs/highlight_rtc/offer", SDP_BODY_MAX_BYTES),
        ("/gfs/highlight_rtc/answer", SDP_BODY_MAX_BYTES),
    ],
)
async def test_small_unauthenticated_bodies_are_capped(client, path, cap):
    """A signed or token-gated JSON body is read before it is verified: it
    gets a cap that fits it, not the server-wide 1 MiB."""
    resp = await client.post(path, json={"pad": "x" * cap})
    assert resp.status_code == 413
    resp = await client.post(path, json={"pad": "x" * (cap - 1024)})
    assert resp.status_code != 413
