"""The household app on its real server: what the web server (not a
handler) decides about a request, on the routes that depend on it."""

from __future__ import annotations

import asyncio
import os

import pytest
from wirehawk import WSMsgType

from socialhome.app_keys import shopping_service_key, ws_manager_key
from socialhome.hardening import SECURITY_HEADERS
from socialhome.routes import spa as spa_module
from tests.http_harness import mime
from tests.test_http_server import raw_exchange

from .conftest import _auth

_MIB = 1024 * 1024


# ─── A slash inside one segment ──────────────────────────────────────────


async def test_a_store_called_7_11_can_be_renamed_and_removed(client):
    """The SPA sends ``encodeURIComponent("7/11")``: one segment."""
    h = _auth(client._tok)
    r = await client.post("/api/shopping/stores", json={"name": "7/11"}, headers=h)
    assert r.status_code == 201
    r = await client.patch(
        "/api/shopping/stores/7%2F11", json={"name": "24/7"}, headers=h
    )
    assert r.status_code == 200
    names = [s.name for s in await client.app[shopping_service_key].list_stores()]
    assert "24/7" in names and "7/11" not in names
    assert (
        await client.delete("/api/shopping/stores/24%2F7", headers=h)
    ).status_code == 200
    names = [s.name for s in await client.app[shopping_service_key].list_stores()]
    assert "24/7" not in names


@pytest.mark.security
@pytest.mark.parametrize(
    "path",
    ["/api%2Fme", "/api/spaces%2Fsp-1", "/api/spaces/sp-1%2Fposts", "/api/admin%2Fx"],
)
async def test_an_encoded_slash_opens_no_side_door(client, path):
    """The path as sent names no such resource. Signed out it is 401 like
    any API path; signed in it is at most the SPA shell, never the data."""
    assert (await client.get(path)).status_code == 401
    r = await client.get(path, headers=_auth(client._tok))
    assert r.status_code in (200, 403, 404)
    if r.status_code == 200:
        assert mime(r) == "text/html"


# ─── A body that is no JSON ──────────────────────────────────────────────


async def test_an_optional_body_may_be_junk(client):
    """``request.json()`` raises ``HTTPBadRequest``; the views that take the
    body as optional treat junk as none instead of answering 400."""
    r = await client.post(
        "/api/public_spaces/sp-1/join-request",
        content=b"not json",
        headers=_auth(client._tok),
    )
    assert r.status_code == 422
    r = await client.post(
        "/api/public_spaces/blocked_instances/peer-1",
        content=b"not json",
        headers=_auth(client._tok),
    )
    assert r.status_code < 300


# ─── HEAD ────────────────────────────────────────────────────────────────


async def test_head_on_an_api_view_is_405(client):
    r = await client.head("/api/me", headers=_auth(client._tok))
    assert r.status_code == 405
    assert "GET" in r.headers["Allow"] and "HEAD" not in r.headers["Allow"]


# ─── Before the body, and past the server's ceiling ──────────────────────


@pytest.mark.security
async def test_the_signed_out_are_refused_before_their_body(client):
    got = await raw_exchange(
        client,
        b"POST /api/media/upload HTTP/1.1\r\nHost: h\r\n"
        b"Content-Type: multipart/form-data; boundary=b\r\n"
        b"Content-Length: 50000000\r\n\r\n",
        wait=1.0,
    )
    assert got.startswith(b"HTTP/1.1 401 ")


async def test_a_declared_oversize_json_body_is_refused_unread(client):
    got = await raw_exchange(
        client,
        b"POST /api/feed/posts HTTP/1.1\r\nHost: h\r\n"
        b"Authorization: Bearer " + client._tok.encode() + b"\r\n"
        b"Content-Type: application/json\r\nContent-Length: 2000000\r\n\r\n",
        wait=1.0,
    )
    assert got.startswith(b"HTTP/1.1 413 ")
    assert b'"payload_too_large"' in got


async def test_a_chunked_oversize_json_body_is_413(client):
    """No length declared (Home Assistant's ingress): the server's ceiling
    stops it, with the household's security headers on the answer."""

    async def gen():
        for _ in range(3):
            yield b" " * _MIB

    r = await client.post(
        "/api/feed/posts",
        content=gen(),
        headers={**_auth(client._tok), "Content-Type": "application/json"},
    )
    assert r.status_code == 413
    for name, value in SECURITY_HEADERS.items():
        assert r.headers[name] == value


@pytest.mark.parametrize("chunked", [False, True])
async def test_a_media_upload_past_the_ceiling_arrives_whole(client, chunked):
    """3 MiB through the multipart reader, with and without a length. The
    bytes are no media, so the processor's 4xx proves they were all read."""
    body = (
        b'--b\r\nContent-Disposition: form-data; name="file"; filename="x.bin"\r\n'
        b"Content-Type: application/octet-stream\r\n\r\n"
        + os.urandom(3 * _MIB)
        + b"\r\n--b--\r\n"
    )

    async def gen():
        for i in range(0, len(body), 65536):
            yield body[i : i + 65536]

    r = await client.post(
        "/api/media/upload",
        content=gen() if chunked else body,
        headers={
            **_auth(client._tok),
            "Content-Type": "multipart/form-data; boundary=b",
        },
    )
    assert r.status_code != 413
    assert r.status_code < 500
    assert mime(r) == "application/json"


async def test_a_broken_multipart_body_is_422_json(client):
    r = await client.post(
        "/api/me/picture",
        content=b"--b\r\nContent-Disposition: form-data; name=",
        headers={
            **_auth(client._tok),
            "Content-Type": "multipart/form-data; boundary=b",
        },
    )
    assert r.status_code == 422
    assert r.json()["error"]["code"]


# ─── The server's own errors ─────────────────────────────────────────────


@pytest.mark.security
async def test_a_malformed_request_gets_the_security_headers(client):
    got = await raw_exchange(
        client, b"GET / HTTP/1.1\r\nHost: h\r\nbroken\r\n\r\n", wait=1.0
    )
    assert got.startswith(b"HTTP/1.1 400 ")
    for name, value in SECURITY_HEADERS.items():
        assert f"{name}: {value}".lower().encode() in got.lower()


# ─── Files: ETag and Range ───────────────────────────────────────────────


@pytest.fixture
async def spa_client(tmp_path, make_client, monkeypatch):
    assets = tmp_path / "spa" / "assets"
    assets.mkdir(parents=True)
    (tmp_path / "spa" / "index.html").write_text('<base href="/" />')
    (assets / "app-1.js").write_text("0123456789")
    monkeypatch.setattr(spa_module, "DEFAULT_STATIC_DIR", tmp_path / "spa")
    return await make_client()


async def test_assets_answer_ranges_and_revalidation(spa_client):
    url = "/assets/app-1.js"
    r = await spa_client.get(url)
    assert (r.status_code, r.text) == (200, "0123456789")
    assert "javascript" in mime(r)
    etag = r.headers["ETag"]
    r = await spa_client.get(url, headers={"If-None-Match": etag})
    assert (r.status_code, r.content) == (304, b"")
    r = await spa_client.get(url, headers={"Range": "bytes=2-4"})
    assert (r.status_code, r.text) == (206, "234")
    assert r.headers["Content-Range"] == "bytes 2-4/10"
    r = await spa_client.get(url, headers={"Range": "bytes=50-"})
    assert r.status_code == 416
    r = await spa_client.head(url)
    assert (r.status_code, r.headers["Content-Length"]) == (200, "10")


@pytest.mark.parametrize("path", ["/", "/feed"])
async def test_head_on_the_spa_shell_is_405(spa_client, path):
    assert (await spa_client.head(path)).status_code == 405


@pytest.mark.security
@pytest.mark.parametrize(
    "path",
    [
        "/assets/..%2Findex.html",
        "/assets/%2e%2e/index.html",
        "/assets/..%5Cindex.html",
        "/assets/",
    ],
)
async def test_the_asset_mount_serves_nothing_else(spa_client, path):
    r = await spa_client.get(path)
    assert r.status_code in (401, 403, 404)


# ─── Shutdown ────────────────────────────────────────────────────────────


async def test_an_open_socket_is_told_the_server_goes_away(client):
    ws = await client.websocket(f"/api/ws?token={client._tok}")
    manager = client.app[ws_manager_key]
    async with asyncio.timeout(5):
        while not manager.connection_count():
            await asyncio.sleep(0.01)
    stopping = asyncio.create_task(client.server.close())
    async with asyncio.timeout(8):
        while (msg := await ws.receive()).type is WSMsgType.TEXT:
            pass
        await stopping
    assert msg.type is WSMsgType.CLOSE
    assert ws.close_code == 1001
    assert manager.connection_count() == 0
