"""What the wirehawk servers share, each on a real server."""

from __future__ import annotations

import asyncio
import logging
import os
import socket
from dataclasses import replace
from urllib.parse import urlsplit

import pytest
from wirehawk import web
from wirehawk.exceptions import BindError, ConnectionClosedError
from wirehawk.testing import make_mocked_async_request

from socialhome.http_server import (
    BODY_TOTAL_TIMEOUT_S,
    JSON_CODEC,
    MAX_HEADER_BYTES,
    PAUSED_WRITE_TIMEOUT_S,
    Answer,
    StrictMethodView,
    household_server_config,
    keep_while_paused,
    routed_path,
    segmented_path,
)
from tests.http_harness import raw_exchange

_SECURITY_HEADERS = web.SecurityHeadersConfig(frame_options=web.FrameOptions.SAMEORIGIN)


def _app(*middlewares, max_body_size: int = 4096) -> web.Application:
    return web.Application(
        config=household_server_config(
            max_body_size=max_body_size, security_headers=_SECURITY_HEADERS
        ),
        middlewares=middlewares,
    )


# ─── The config ──────────────────────────────────────────────────────────


def test_the_config():
    config = household_server_config(
        max_body_size=1024, security_headers=_SECURITY_HEADERS
    )
    assert config.limits.max_body_size == 1024
    assert config.limits.inline_body_limit == 0
    assert config.limits.max_header_size == MAX_HEADER_BYTES == 65536
    assert (config.timeouts.body_read, config.timeouts.write) == (60, 60)
    assert config.timeouts.body_total == BODY_TOTAL_TIMEOUT_S == 300
    # Twice (app + dashboard) within the 10 s a container gets to stop.
    assert config.timeouts.shutdown_grace * 2 < 10
    assert not config.http2.enabled


@pytest.mark.parametrize("host", ["", "::", "0.0.0.0", "localhost", "127.0.0.1"])
async def test_a_host_that_covers_ipv4_serves_it(host):
    """``localhost`` must not lose 127.0.0.1 behind ``::1``, and every
    interface is IPv4 too. (``::`` needs a machine with IPv6.)"""
    if host == "::" and not socket.has_dualstack_ipv6():
        pytest.skip("no IPv6 here")
    config = household_server_config(
        max_body_size=1024, security_headers=_SECURITY_HEADERS, host=host
    )
    server = web.AsyncServer(web.Application(), config)
    await server.start()
    try:
        port = server.addresses[0].port
        _reader, writer = await asyncio.open_connection("127.0.0.1", port)
        writer.close()
    finally:
        await server.stop()


async def test_a_host_name_nobody_knows_fails_the_start():
    config = household_server_config(
        max_body_size=1024, security_headers=_SECURITY_HEADERS, host="nowhere.invalid"
    )
    with pytest.raises(BindError, match="nowhere.invalid"):
        await web.AsyncServer(web.Application(), config).start()


async def test_unread_pipelined_files_hold_no_descriptors(app_client, tmp_path):
    """Regression: 16 pipelined file requests of a client that reads nothing
    kept 16 files open, for up to a day."""
    big = tmp_path / "big.bin"
    big.write_bytes(b"x" * (32 * 1024 * 1024))
    served = asyncio.Event()

    async def send(request):
        served.set()
        return web.FileResponse(big)

    app = _app()
    app.router.add_route("GET", "/f", send)
    client = await app_client(app)
    url = urlsplit(client.url("/"))

    def big_open() -> int:
        links = []
        for fd in os.listdir("/proc/self/fd"):
            try:
                links.append(os.readlink(f"/proc/self/fd/{fd}"))
            except FileNotFoundError:
                pass
        return links.count(str(big))

    _reader, writer = await asyncio.open_connection(url.hostname, url.port, limit=1024)
    try:
        writer.write(b"GET /f HTTP/1.1\r\nHost: h\r\n\r\n" * 16)
        async with asyncio.timeout(5):
            await served.wait()
        await asyncio.sleep(0.5)
        # The response being sent and at most the next one ready behind it,
        # each with up to two descriptors.
        assert 1 <= big_open() <= 4
    finally:
        writer.transport.abort()


def test_json_allows_int_keys_and_writes_utf8():
    assert JSON_CODEC.dumps({1: "ü"}) in ('{"1":"ü"}', '{"1":"ü"}'.encode())


async def test_a_middleware_answers_before_the_body_arrives(app_client):
    """Auth, rate limits and size limits decide on the headers: the answer
    comes while the client has not sent one byte of its body."""

    async def refuse(request, handler):
        return web.json_response({"error": "nope"}, status=401)

    async def handler(request):
        raise AssertionError("never reached")

    app = _app(refuse)
    app.router.add_route("POST", "/", handler)
    client = await app_client(app)
    got = await raw_exchange(
        client,
        b"POST / HTTP/1.1\r\nHost: h\r\nContent-Length: 1000\r\n\r\n",
        wait=1.0,
    )
    assert got.startswith(b"HTTP/1.1 401 ")


@pytest.mark.parametrize(
    ("request_bytes", "status"),
    [
        (b"GET / HTTP/1.1\r\nHost: h\r\nbroken\r\n\r\n", 400),
        (
            b"GET / HTTP/1.1\r\nHost: h\r\nX-Big: "
            + b"a" * (MAX_HEADER_BYTES + 1024)
            + b"\r\n\r\n",
            431,
        ),
    ],
)
async def test_the_servers_own_errors_carry_the_error_headers(
    app_client, request_bytes, status
):
    client = await app_client(_app())
    got = await raw_exchange(client, request_bytes, wait=1.0)
    assert got.startswith(b"HTTP/1.1 %d " % status)
    head = got.partition(b"\r\n\r\n")[0].lower()
    assert b"x-frame-options: sameorigin" in head
    assert b"x-content-type-options: nosniff" in head


async def test_a_home_assistant_sized_cookie_header_passes(app_client):
    """Behind ingress every cookie of the HA origin comes along."""

    async def ok(request):
        return web.Response(text=str(len(request.headers["Cookie"])))

    app = _app()
    app.router.add_route("GET", "/", ok)
    client = await app_client(app)
    cookie = "; ".join(f"c{i}=" + "v" * 4000 for i in range(7))
    r = await client.get("/", headers={"Cookie": cookie})
    assert r.status_code == 200
    assert int(r.text) == len(cookie)


async def test_plain_http2_is_not_spoken(app_client):
    """No h2c upgrade and no prior knowledge."""

    async def ok(request):
        return web.Response(text="ok")

    app = _app()
    app.router.add_route("GET", "/", ok)
    client = await app_client(app)
    got = await raw_exchange(
        client, b"PRI * HTTP/2.0\r\n\r\nSM\r\n\r\n" + b"\0" * 9, wait=1.0
    )
    assert not got or got.startswith(b"HTTP/1.1 ")
    got = await raw_exchange(
        client,
        b"GET / HTTP/1.1\r\nHost: h\r\nConnection: Upgrade, HTTP2-Settings, close\r\n"
        b"Upgrade: h2c\r\nHTTP2-Settings: AAMAAABkAAQAAP__\r\n\r\n",
        wait=1.0,
    )
    assert got.startswith(b"HTTP/1.1 200 ")


# ─── StrictMethodView ────────────────────────────────────────────────────


class _GetOnly(StrictMethodView):
    async def get(self):
        return web.Response(text="got")


class _WithHead(_GetOnly):
    async def head(self):
        return web.Response(headers={"X-Head": "own"})


async def test_head_is_405_unless_the_view_defines_it(app_client):
    app = _app()
    app.router.add_view("/get", _GetOnly)
    app.router.add_view("/head", _WithHead)
    client = await app_client(app)
    r = await client.head("/get")
    assert r.status_code == 405
    assert r.headers["Allow"] == "GET"
    r = await client.head("/head")
    assert (r.status_code, r.headers["X-Head"]) == (200, "own")
    r = await client.post("/get")
    assert r.status_code == 405
    assert (await client.get("/get")).text == "got"


# ─── Paths ───────────────────────────────────────────────────────────────


async def test_routed_path_is_the_pattern_without_its_regex(app_client):
    async def show(request):
        return web.Response(text=routed_path(request) or "")

    app = _app()
    app.router.add_route("GET", "/media/{blob_id:[0-9a-f]{4,8}}/raw", show)
    client = await app_client(app)
    assert (await client.get("/media/abcdef/raw")).text == "/media/{blob_id}/raw"


def test_routed_path_of_an_unmatched_request_is_none():
    assert routed_path(make_mocked_async_request("GET", "/x")) is None


@pytest.fixture
async def slash_client(app_client):
    async def one(request):
        return web.Response(text=f"one:{request.match_info['name']}")

    async def two(request):
        return web.Response(text="two:{a}:{b}".format(**request.match_info))

    async def admin(request):
        return web.Response(text="admin")

    app = _app()
    app.router.add_route("GET", "/stores/{name}", one)
    app.router.add_route("GET", "/stores/{a}/{b}", two)
    app.router.add_route("GET", "/admin/login", admin)
    return await app_client(app)


@pytest.mark.parametrize(
    ("path", "status", "text"),
    [
        ("/stores/7%2F11", 200, "one:7/11"),
        ("/stores/7%2f11", 200, "one:7/11"),
        ("/stores/%C3%BC%2F%C3%A4", 200, "one:ü/ä"),
        ("/stores/7/11", 200, "two:7:11"),
        ("/stores/a%2Fb/c", 200, "two:a/b:c"),
        ("/stores/a%252Fb", 200, "one:a%2Fb"),
        ("/stores/a%5Cb", 200, "one:a\\b"),
        # An encoded slash separates nothing: no second way to a route.
        ("/admin%2Flogin", 404, None),
        ("/stores%2F7", 404, None),
        ("/admin/login?next=%2Fa", 200, "admin"),
    ],
)
async def test_an_encoded_slash_stays_in_its_segment(slash_client, path, status, text):
    r = await slash_client.get(path)
    assert r.status_code == status
    if text is not None:
        assert r.text == text


async def test_a_wrong_method_on_an_encoded_slash_is_405(slash_client):
    r = await slash_client.post("/stores/7%2F11")
    assert r.status_code == 405
    assert "GET" in r.headers["Allow"]


# ─── A client that went away ─────────────────────────────────────────────


def _errors(caplog) -> list[logging.LogRecord]:
    return [r for r in caplog.records if r.levelno >= logging.ERROR]


async def _open(client) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
    url = urlsplit(client.url("/"))
    return await asyncio.open_connection(url.hostname, url.port)


async def test_a_handler_outlives_its_client(app_client):
    """A write whose client hung up before the answer still completes."""
    started, finished = asyncio.Event(), asyncio.Event()

    async def slow_write(request):
        started.set()
        await asyncio.sleep(0.3)
        finished.set()
        return web.Response()

    app = _app()
    app.router.add_route("POST", "/", slow_write)
    client = await app_client(app)
    _reader, writer = await _open(client)
    writer.write(b"POST / HTTP/1.1\r\nHost: h\r\nContent-Length: 0\r\n\r\n")
    async with asyncio.timeout(5):
        await started.wait()
        writer.transport.abort()
        await finished.wait()


async def test_a_cancelled_file_download_is_quiet(app_client, tmp_path, caplog):
    big = tmp_path / "big.bin"
    big.write_bytes(b"x" * (32 * 1024 * 1024))

    async def send(request):
        return web.FileResponse(big)

    app = _app()
    app.router.add_route("GET", "/f", send)
    client = await app_client(app)
    for _ in range(3):
        reader, writer = await _open(client)
        writer.write(b"GET /f HTTP/1.1\r\nHost: h\r\n\r\n" * 4)
        await reader.read(1000)
        writer.transport.abort()
    await asyncio.sleep(0.5)
    assert not _errors(caplog)


async def test_a_streamed_response_its_client_left_is_quiet(app_client, caplog):
    left = asyncio.Event()

    async def stream(request):
        resp = web.AsyncStreamResponse()
        await resp.prepare(request)
        try:
            while True:
                await resp.write(b"x" * 65536)
        except ConnectionClosedError:
            left.set()
            raise

    app = _app()
    app.router.add_route("GET", "/s", stream)
    client = await app_client(app)
    reader, writer = await _open(client)
    writer.write(b"GET /s HTTP/1.1\r\nHost: h\r\n\r\n")
    await reader.read(1000)
    writer.transport.abort()
    async with asyncio.timeout(5):
        await left.wait()
    await asyncio.sleep(0.2)
    assert not _errors(caplog)


# ─── Timeouts ────────────────────────────────────────────────────────────


async def test_only_a_pausable_response_outlasts_the_write_timeout(app_client):
    """The client reads nothing for longer than the server's write timeout:
    only the response that expects a pause is still there afterwards."""
    size = 32 * 1024 * 1024
    ended: dict[str, bool] = {}
    done = asyncio.Event()

    async def stream(request):
        name = request.match_info["name"]
        resp = web.AsyncStreamResponse(headers={"Content-Length": str(size)})
        if name == "paused":
            keep_while_paused(resp)
            assert resp.write_timeout == PAUSED_WRITE_TIMEOUT_S == 86400
        await resp.prepare(request)
        try:
            for _ in range(size // 65536):
                await resp.write(b"x" * 65536)
        except ConnectionClosedError:
            ended[name] = False
            raise
        ended[name] = True
        done.set()
        return resp

    app = _app()
    app.config = replace(app.config, timeouts=web.ServerTimeouts(write=0.3))
    app.router.add_route("GET", "/{name}", stream)
    client = await app_client(app)
    for name in ("plain", "paused"):
        url = urlsplit(client.url("/"))
        reader, writer = await asyncio.open_connection(url.hostname, url.port)
        writer.write(f"GET /{name} HTTP/1.1\r\nHost: h\r\n\r\n".encode())
        await asyncio.sleep(1.0)
        got = 0
        try:
            async with asyncio.timeout(10):
                while got < size and (chunk := await reader.read(1 << 20)):
                    got += len(chunk)
        except ConnectionError:
            pass
        writer.close()
        assert (got >= size) is (name == "paused")
    async with asyncio.timeout(5):
        await done.wait()
    assert ended == {"plain": False, "paused": True}


@pytest.mark.parametrize(
    ("raw_path", "path"),
    [
        ("/api/me", "/api/me"),
        ("/api/a%20b", "/api/a b"),
        ("/api/apps/x%2fbundle%2F", "/api/apps/x%2Fbundle%2F"),
        ("/api/stores/7%2F11%20%C3%BC", "/api/stores/7%2F11 ü"),
    ],
)
def test_segmented_path_keeps_an_encoded_slash_in_its_segment(raw_path, path):
    assert segmented_path(make_mocked_async_request("GET", raw_path)) == path


async def test_an_answer_is_sent_as_it_is(app_client):
    """Whatever the check wants to say: also a 200 page, a 423, headers."""

    async def handler(request: web.AsyncRequest) -> web.Response:
        raise Answer(
            web.Response(
                status=int(request.match_info["status"]),
                text="<p>locked</p>",
                content_type="text/html",
                headers={"X-Locked": "1"},
            )
        )

    app = web.Application()
    app.add_route("GET", "/{status}", handler)
    client = await app_client(app)
    for status in (200, 423, 429):
        got = await client.get(f"/{status}")
        assert (got.status_code, got.text) == (status, "<p>locked</p>")
        assert got.headers["Content-Type"].startswith("text/html")
        assert got.headers["X-Locked"] == "1"


def test_an_answer_does_not_lose_a_cookie_silently():
    response = web.Response()
    response.set_cookie("a", "b")
    with pytest.raises(ValueError, match="cookies"):
        Answer(response)
