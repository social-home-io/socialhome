"""The household app on its real server: what the web server (not a
handler) decides about a request, on the routes that depend on it."""

from __future__ import annotations

import asyncio
import logging
import os
from dataclasses import replace
from typing import Any
from urllib.parse import urlsplit

import pytest
from wirehawk import Timeout, WSMsgType
from wirehawk.client import AsyncClient
from wirehawk.exceptions import ConnectionClosedError, ReadTimeout

from socialhome.app_keys import shopping_service_key, ws_manager_key
from socialhome.hardening import SECURITY_HEADERS
from socialhome.http_server import household_server_config
from socialhome.routes import spa as spa_module
from socialhome.routes.users import MeView
from tests.http_harness import mime, raw_exchange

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
    assert r.json()["error"]["code"] == "PAYLOAD_TOO_LARGE"
    for name, value in SECURITY_HEADERS.items():
        assert r.headers[name] == value


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("POST", "/api/public_spaces/sp-1/join-request"),
        ("POST", "/api/public_spaces/blocked_instances/peer-1"),
        ("POST", "/api/conversations/c-1/read"),
        ("POST", "/api/calendars/c-1/import_ics"),
    ],
)
async def test_an_optional_or_raw_body_is_not_exempt_from_the_cap(client, method, path):
    """Junk counts as no body there; too much of it does not."""

    async def gen():
        for _ in range(3):
            yield b" " * _MIB

    r = await client.request(method, path, content=gen(), headers=_auth(client._tok))
    assert r.status_code == 413, path
    assert r.json()["error"]["code"] == "PAYLOAD_TOO_LARGE"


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


# ─── A client that hangs up or stops sending ─────────────────────────────


def _errors(caplog) -> list[logging.LogRecord]:
    return [r for r in caplog.records if r.levelno >= logging.ERROR]


_FORM = "multipart/form-data; boundary=b"
_PART = (
    b'--b\r\nContent-Disposition: form-data; name="file"; filename="x.bin"\r\n'
    b"Content-Type: application/octet-stream\r\n\r\nabc"
)
_HALF_BODIES = [
    ("POST", "/api/feed/posts", "application/json", b"{"),
    ("POST", "/api/public_spaces/sp-1/join-request", "application/json", b"{"),
    ("POST", "/api/media/upload", _FORM, _PART),
    ("POST", "/api/gallery/albums/ALBUM/items", _FORM, _PART),
    ("POST", "/api/me/picture", _FORM, _PART),
    ("POST", "/api/backup/import", "application/gzip", b"abc"),
    ("POST", "/federation/inbox/nobody", "application/json", b"{"),
    # Past the first bytes, which the inbox reads on their own.
    ("POST", "/federation/inbox/nobody", "application/json", b'{"a": "b'),
]


async def _send_half(
    client, method, path, mime_type, half
) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
    url = urlsplit(client.url("/"))
    reader, writer = await asyncio.open_connection(url.hostname, url.port)
    writer.write(
        f"{method} {path} HTTP/1.1\r\nHost: h\r\n"
        f"Authorization: Bearer {client._tok}\r\n"
        f"Content-Type: {mime_type}\r\nContent-Length: 5000\r\n\r\n".encode()
        + half
    )
    await writer.drain()
    return reader, writer


class _Watched:
    """A client whose access log is watched: ``statuses`` holds one entry per
    finished request, ``None`` for one its client abandoned."""

    def __init__(self) -> None:
        self.client: Any = None
        self.album = ""
        self.statuses: list[int | None] = []
        self.finished = asyncio.Event()

    def note(self, _request, response, _duration) -> None:
        self.statuses.append(response and response.status)
        self.finished.set()


async def _watch(make_client, monkeypatch, caplog, *, body_read: float) -> _Watched:
    """A household server that waits *body_read* for a body, uploads too."""
    watched = _Watched()

    def config(**kw):
        made = household_server_config(**kw)
        return replace(
            made,
            timeouts=replace(made.timeouts, body_read=body_read),
            access_log=replace(made.access_log, formatter=watched.note),
        )

    monkeypatch.setattr("socialhome.app.household_server_config", config)
    monkeypatch.setattr("socialhome.hardening.UPLOAD_READ_TIMEOUT_S", body_read)
    client = watched.client = await make_client()
    caplog.set_level(logging.INFO, "wirehawk.access")  # the app mutes it
    r = await client.post(
        "/api/gallery/albums", json={"name": "A"}, headers=_auth(client._tok)
    )
    watched.album = r.json()["id"]
    async with asyncio.timeout(5):
        await watched.finished.wait()
    watched.statuses.clear()
    watched.finished.clear()
    return watched


@pytest.mark.parametrize(("method", "path", "mime_type", "half"), _HALF_BODIES)
async def test_a_client_gone_mid_body_writes_no_error(
    make_client, monkeypatch, caplog, method, path, mime_type, half
):
    watched = await _watch(make_client, monkeypatch, caplog, body_read=30)
    path = path.replace("ALBUM", watched.album)
    _reader, writer = await _send_half(watched.client, method, path, mime_type, half)
    await asyncio.sleep(0.3)
    assert not watched.statuses, "answered without waiting for the body"
    writer.transport.abort()
    async with asyncio.timeout(5):
        await watched.finished.wait()
    # The inbox charges a body cut off to its sender's budget, as a bad one.
    assert watched.statuses == [400 if path.startswith("/federation") else None]
    assert not _errors(caplog)


@pytest.mark.parametrize(("method", "path", "mime_type", "half"), _HALF_BODIES)
async def test_a_body_that_stops_arriving_is_no_server_error(
    make_client, monkeypatch, caplog, method, path, mime_type, half
):
    """The client gets a 408, the log no traceback. The federation inbox says 503: a sender drops
    an envelope for good on a 4xx, and sends it again on a 5xx."""
    watched = await _watch(make_client, monkeypatch, caplog, body_read=0.3)
    path = path.replace("ALBUM", watched.album)
    reader, writer = await _send_half(watched.client, method, path, mime_type, half)
    try:
        async with asyncio.timeout(5):
            answer = await reader.read()
            await watched.finished.wait()
    finally:
        writer.close()
    status = 503 if path.startswith("/federation") else 408
    assert answer.startswith(f"HTTP/1.1 {status} ".encode())
    assert watched.statuses == [status]
    assert not _errors(caplog)


@pytest.mark.parametrize("failure", [ConnectionClosedError, ReadTimeout])
async def test_a_call_the_handler_makes_that_fails_is_a_logged_500(
    client, monkeypatch, caplog, failure
):
    """The same exceptions as for a client that hangs up or stops sending, for
    a peer's: the client is still there and is told."""

    async def hang_up(_reader, writer):
        if failure is ReadTimeout:
            await asyncio.sleep(1)
        writer.close()

    peer = await asyncio.start_server(hang_up, "127.0.0.1", 0)
    port = peer.sockets[0].getsockname()[1]

    async def call_out(self):
        timeout = Timeout(connect=5, read=0.2, write=5, pool=5)
        async with AsyncClient(trust_env=False, timeout=timeout) as outgoing:
            await outgoing.get(f"http://127.0.0.1:{port}/")

    monkeypatch.setattr(MeView, "get", call_out)
    try:
        r = await client.get("/api/me", headers=_auth(client._tok))
    finally:
        peer.close()
    assert r.status_code == 500
    (record,) = _errors(caplog)
    assert record.exc_info[0] is failure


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
    (tmp_path / "spa" / "private.txt").write_text("private")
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
        "/assets/..%2Fprivate.txt",
        "/assets%2F..%2Fprivate.txt",
        "/assets/%2e%2e/private.txt",
        "/assets/..%5Cprivate.txt",
        "/assets/",
    ],
)
async def test_the_asset_mount_serves_nothing_else(spa_client, path):
    """At most the SPA shell, as for any path no route knows."""
    r = await spa_client.get(path)
    assert "private" not in r.text
    assert r.status_code in (401, 403, 404) or mime(r) == "text/html"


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
