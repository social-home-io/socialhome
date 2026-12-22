"""What the wirehawk servers share, each on a real server."""

from __future__ import annotations

import asyncio
import logging
import socket
from urllib.parse import urlsplit

import pytest
from wirehawk import web
from wirehawk.client import AsyncClient
from wirehawk.exceptions import ConnectionClosedError
from wirehawk.testing import make_mocked_async_request

from socialhome.http_server import (
    BODY_READ_IDLE_TIMEOUT_S,
    JSON_CODEC,
    MAX_HEADER_BYTES,
    WRITE_IDLE_TIMEOUT_S,
    StrictMethodView,
    client_hung_up,
    drop_closed_exchange,
    has_encoded_separator,
    household_server_config,
    match_encoded_slashes,
    routed_path,
)

_ERROR_HEADERS = {"X-Frame-Options": "SAMEORIGIN", "X-Content-Type-Options": "nosniff"}


def _app(*middlewares, max_body_size: int = 4096) -> web.Application:
    return web.Application(
        config=household_server_config(
            max_body_size=max_body_size, error_headers=_ERROR_HEADERS
        ),
        middlewares=middlewares,
    )


async def raw_exchange(client, data: bytes, *, wait: float = 5.0) -> bytes:
    """Send *data* on a fresh connection and return what the server answers
    until it closes, or until *wait* passes."""
    url = urlsplit(client.url("/"))
    reader, writer = await asyncio.open_connection(url.hostname, url.port)
    got = bytearray()
    try:
        writer.write(data)
        await writer.drain()
        async with asyncio.timeout(wait):
            while chunk := await reader.read(65536):
                got += chunk
    except TimeoutError, ConnectionError:
        pass
    finally:
        writer.close()
    return bytes(got)


# ─── The config ──────────────────────────────────────────────────────────


def test_the_config_suits_slow_phones_and_paused_videos():
    config = household_server_config(max_body_size=1024, error_headers=_ERROR_HEADERS)
    assert config.limits.max_body_size == 1024
    assert config.limits.inline_body_limit == 0
    assert config.limits.max_header_size == MAX_HEADER_BYTES == 65536
    assert config.timeouts.body_read == BODY_READ_IDLE_TIMEOUT_S == 300
    assert config.timeouts.write == WRITE_IDLE_TIMEOUT_S == 86400
    assert not config.http2.enabled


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
        (
            b"POST / HTTP/1.1\r\nHost: h\r\nContent-Length: 5000\r\n\r\n" + b"a" * 5000,
            413,
        ),
    ],
)
async def test_the_servers_own_errors_carry_the_error_headers(
    app_client, request_bytes, status
):
    async def read(request):
        return web.Response(body=await request.read())

    app = _app()
    app.router.add_route("POST", "/", read)
    client = await app_client(app)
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


@pytest.mark.parametrize(
    ("raw_path", "found"),
    [
        ("/a%2Fb", True),
        ("/a%2fb", True),
        ("/a%5Cb", True),
        ("/a/b?next=%2Fc", False),
        ("/a%252Fb", False),
    ],
)
def test_has_encoded_separator(raw_path, found):
    assert has_encoded_separator(raw_path) is found


@pytest.fixture
async def slash_client(app_client):
    async def one(request):
        return web.Response(text=f"one:{request.match_info['name']}")

    async def two(request):
        return web.Response(text="two:{a}:{b}".format(**request.match_info))

    async def admin(request):
        return web.Response(text="admin")

    app = _app(match_encoded_slashes)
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


async def test_a_client_gone_mid_upload_is_quiet(app_client, caplog):
    seen: list[BaseException] = []

    async def read(request):
        try:
            await request.read()
        except BaseException as exc:
            seen.append(exc)
            raise
        return web.Response()

    app = _app(drop_closed_exchange)
    app.router.add_route("POST", "/", read)
    client = await app_client(app)
    caplog.set_level(logging.DEBUG)
    url = urlsplit(client.url("/"))
    _reader, writer = await asyncio.open_connection(url.hostname, url.port)
    writer.write(b"POST / HTTP/1.1\r\nHost: h\r\nContent-Length: 1000\r\n\r\nabc")
    await writer.drain()
    await asyncio.sleep(0.1)
    writer.close()
    async with asyncio.timeout(5):
        while not seen:
            await asyncio.sleep(0.01)
    await asyncio.sleep(0.05)
    assert isinstance(seen[0], ConnectionClosedError)
    assert client_hung_up(seen[0])
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR]


async def test_a_handler_outlives_its_client(app_client):
    """A write whose client hung up before the answer still completes."""
    started, finished = asyncio.Event(), asyncio.Event()

    async def slow_write(request):
        started.set()
        await asyncio.sleep(0.3)
        finished.set()
        return web.Response()

    app = _app(drop_closed_exchange)
    app.router.add_route("POST", "/", slow_write)
    client = await app_client(app)
    url = urlsplit(client.url("/"))
    _reader, writer = await asyncio.open_connection(url.hostname, url.port)
    writer.write(b"POST / HTTP/1.1\r\nHost: h\r\nContent-Length: 0\r\n\r\n")
    async with asyncio.timeout(5):
        await started.wait()
        writer.transport.abort()
        await finished.wait()


async def test_a_client_gone_mid_download_is_quiet(app_client, caplog):
    done = asyncio.Event()

    async def stream(request):
        resp = web.AsyncStreamResponse()
        await resp.prepare(request)
        try:
            while True:
                await resp.write(b"x" * 65536)
        finally:
            done.set()

    app = _app(drop_closed_exchange)
    app.router.add_route("GET", "/", stream)
    client = await app_client(app)
    caplog.set_level(logging.DEBUG)
    url = urlsplit(client.url("/"))
    reader, writer = await asyncio.open_connection(url.hostname, url.port)
    writer.write(b"GET / HTTP/1.1\r\nHost: h\r\n\r\n")
    await reader.read(1000)
    writer.transport.abort()
    async with asyncio.timeout(5):
        await done.wait()
    await asyncio.sleep(0.05)
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR]


async def test_a_peer_gone_from_an_outgoing_call_is_a_logged_500(app_client, caplog):
    """The same exception from a call the handler makes itself: the client
    is still there and gets its 500, the log its traceback."""

    async def hang_up(_reader, writer):
        writer.close()

    peer = await asyncio.start_server(hang_up, "127.0.0.1", 0, family=socket.AF_INET)
    port = peer.sockets[0].getsockname()[1]
    seen: list[BaseException] = []

    async def call_out(request):
        async with AsyncClient(trust_env=False) as outgoing:
            try:
                await outgoing.get(f"http://127.0.0.1:{port}/")
            except ConnectionClosedError as exc:
                seen.append(exc)
                raise
        return web.Response()

    app = _app(drop_closed_exchange)
    app.router.add_route("GET", "/", call_out)
    client = await app_client(app)
    try:
        r = await client.get("/")
    finally:
        peer.close()
    assert r.status_code == 500
    assert seen and not client_hung_up(seen[0])
    assert [r for r in caplog.records if r.levelno >= logging.ERROR]


def test_an_error_never_raised_is_no_hang_up():
    assert not client_hung_up(ConnectionClosedError("made, not raised"))
