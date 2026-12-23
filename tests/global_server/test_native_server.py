"""What the GFS's server answers itself, and what it logs on an error."""

from __future__ import annotations

import asyncio
import logging
from urllib.parse import urlsplit

import pytest
from wirehawk.client import AsyncClient
from wirehawk.exceptions import ConnectionClosedError

from socialhome.global_server import public
from socialhome.global_server.config import GfsConfig, HttpServerConfig
from socialhome.global_server.routes.highlights import (
    HighlightPublicLandingView,
    HighlightTokenRevokeView,
)
from socialhome.global_server.routes.invites import SpaceInviteTokenView
from socialhome.global_server.routes.relay import HealthzView
from socialhome.global_server.server import create_gfs_app
from tests.http_harness import AsyncTestClient


@pytest.fixture
async def client(tmp_dir):
    app = create_gfs_app(
        GfsConfig(
            host="127.0.0.1",
            port=0,
            base_url="http://gfs.test",
            data_dir=str(tmp_dir),
            instance_id="gfs-test",
            public_viewer_base_url="",
        )
    )
    async with AsyncTestClient(app) as tc:
        yield tc


@pytest.mark.parametrize(
    ("method", "raw_path"),
    [
        ("POST", "/admin%2Flogin"),
        ("POST", "/cluster%2Fsync"),
        ("GET", "/join%2FTOKEN"),
        ("GET", "/gfs%5cinfo"),
        ("POST", "/gfs/highlight_tokens%2FTOK%2Frevoke"),
        # Other spellings of routes that exist.
        ("GET", "//healthz"),
        ("GET", "/%2e/healthz"),
        ("GET", "/gfs/%2E%2e/healthz"),
    ],
)
async def test_an_ambiguous_path_is_404_with_security_headers(client, method, raw_path):
    """The server answers before anything reads the path, with the usual
    security headers."""
    reader, writer = await _connect(client)
    # By hand: a client may clean up the path.
    writer.write(
        f"{method} {raw_path} HTTP/1.1\r\nHost: gfs.test\r\n"
        "Content-Length: 0\r\nConnection: close\r\n\r\n".encode()
    )
    raw = await asyncio.wait_for(reader.read(), 5)
    writer.close()
    head = raw.partition(b"\r\n\r\n")[0].decode().lower()
    assert head.startswith("http/1.1 404 ")
    assert "x-content-type-options: nosniff" in head
    assert "x-frame-options: " in head


@pytest.mark.parametrize(
    "raw_path", ["/healthz?next=%2Fadmin", "/healthz?next=//x/../y", "/%68ealthz"]
)
async def test_an_unambiguous_path_is_served(client, raw_path):
    resp = await client.get(raw_path)
    assert resp.status_code == 200


async def test_a_peer_gone_from_an_outgoing_call_is_a_logged_500(
    client, monkeypatch, caplog
):
    """``ConnectionClosedError`` from a call the handler makes itself (a
    cluster sibling, a household) is a failure like any other: the client
    is still there and gets its 500, the log the traceback."""

    async def hang_up(_reader, writer):
        writer.close()

    peer = await asyncio.start_server(hang_up, "127.0.0.1", 0)
    port = peer.sockets[0].getsockname()[1]

    async def call_out(self):
        async with AsyncClient(trust_env=False) as outgoing:
            with pytest.raises(ConnectionClosedError) as caught:
                await outgoing.get(f"http://127.0.0.1:{port}/")
            raise caught.value

    monkeypatch.setattr(HealthzView, "get", call_out)
    try:
        resp = await client.get("/healthz")
    finally:
        peer.close()
    assert resp.status_code == 500
    assert [r for r in caplog.records if r.levelno >= logging.ERROR]


async def _connect(client) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
    url = urlsplit(client.url("/"))
    return await asyncio.open_connection(url.hostname, url.port)


async def _send_half(
    client, path: str, mime_type: str
) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
    reader, writer = await _connect(client)
    writer.write(
        f"POST {path} HTTP/1.1\r\nHost: gfs.test\r\n"
        f"Content-Type: {mime_type}\r\nContent-Length: 500\r\n\r\n{{".encode()
    )
    await writer.drain()
    return reader, writer


_HALF_BODIES = [
    ("/gfs/highlight_tokens/TOKdrop/revoke", "application/json"),
    ("/admin/login", "application/json"),
    ("/cluster/sync", "application/json"),
]


@pytest.mark.parametrize(("path", "mime_type"), _HALF_BODIES)
async def test_a_client_gone_mid_body_writes_no_error(client, caplog, path, mime_type):
    """A body read the client abandons is dropped quietly (no ERROR, no
    traceback), and the token in its path is in no log line."""
    caplog.set_level(logging.DEBUG)
    _reader, writer = await _send_half(client, path, mime_type)
    await asyncio.sleep(0.2)
    writer.close()
    await asyncio.sleep(0.3)
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert "TOKdrop" not in caplog.text


@pytest.mark.parametrize(("path", "mime_type"), _HALF_BODIES)
async def test_a_body_that_stops_arriving_is_a_408(tmp_dir, caplog, path, mime_type):
    """The client is told, with no traceback anyone could fill the log with."""
    config = GfsConfig(
        host="127.0.0.1",
        port=0,
        base_url="http://gfs.test",
        data_dir=str(tmp_dir),
        instance_id="gfs-test",
        public_viewer_base_url="",
        http=HttpServerConfig(body_read_timeout=0.3),
    )
    async with AsyncTestClient(create_gfs_app(config)) as client:
        caplog.set_level(logging.INFO, logger="wirehawk.access")
        reader, writer = await _send_half(client, path, mime_type)
        answer = await asyncio.wait_for(reader.read(), 5)
        writer.close()
    assert answer.startswith(b"HTTP/1.1 408 ")
    (line,) = [r.getMessage() for r in caplog.records if r.name == "wirehawk.access"]
    assert " 408 " in line
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR]


async def test_the_error_log_never_names_a_token(client, monkeypatch, caplog):
    """wirehawk logs the route and a traceback when a handler raises; the
    exception's text may quote the path. On every token route family — in any spelling the
    router accepts — neither the line nor the traceback carries the token."""

    def boom(token_source):
        async def handler(*args, **kwargs):
            raise RuntimeError(f"failed on {token_source(args)}")

        return handler

    monkeypatch.setattr(
        public, "load_invite_page", boom(lambda args: f"/join/{args[1]}")
    )
    for view, method in (
        (HighlightPublicLandingView, "get"),
        (HighlightTokenRevokeView, "post"),
        (SpaceInviteTokenView, "delete"),
    ):
        monkeypatch.setattr(view, method, boom(lambda args: args[0].request.raw_path))
    caplog.set_level(logging.DEBUG)
    requests = [
        ("GET", "/join/TOKa1"),
        ("GET", "/%6aoin/TOKa2"),
        ("GET", "/highlight/inst/hl/TOKb1"),
        ("GET", "/h%69ghlight/inst/hl/TOKb2"),
        ("POST", "/gfs/highlight_tokens/TOKc1/revoke"),
        ("POST", "/gfs/highlight%5Ftokens/TOKc2/revoke"),
        ("DELETE", "/gfs/spaces/sp/invite/TOKd1"),
        ("DELETE", "/gfs/%73paces/sp/invite/TOKd2"),
    ]
    for method, path in requests:
        resp = await client.request(method, path, content=b"{}")
        assert resp.status_code == 500, path
    errors = [r for r in caplog.records if r.name == "wirehawk.web"]
    assert len(errors) == len(requests)
    assert all(r.exc_text for r in errors)
    text = caplog.text
    for _method, path in requests:
        token = path.rsplit("/", 2)[-2 if path.endswith("revoke") else -1]
        assert token not in text, token
    assert "/join/***" in text
