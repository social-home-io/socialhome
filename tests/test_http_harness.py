"""The wirehawk-shaped test client in :mod:`tests.http_harness`."""

from __future__ import annotations

import pytest
from aiohttp import web
from wirehawk import WSMsgType
from wirehawk.exceptions import ProtocolError

from socialhome.app_keys import startup_announcer_key
from tests.app_overrides import ProductionLikeTestServer
from tests.http_harness import AsyncTestClient, AsyncTestServer, post_streamed, serve


async def _json(request: web.Request) -> web.Response:
    resp = web.json_response(
        {"q": request.query.get("q"), "h": request.headers.get("X-Probe")}
    )
    resp.headers.add("X-Multi", "one")
    resp.headers.add("X-Multi", "two")
    resp.set_cookie("sid", "abc", httponly=True, secure=True)
    return resp


async def _echo(request: web.Request) -> web.Response:
    body = await request.read()
    return web.Response(
        body=body, content_type=request.content_type or "application/octet-stream"
    )


async def _form(request: web.Request) -> web.Response:
    form = await request.post()
    upload = form["file"]
    assert isinstance(upload, web.FileField)
    return web.json_response(
        {
            "field": form["field"],
            "filename": upload.filename,
            "bytes": upload.file.read().decode(),
        }
    )


async def _redirect(request: web.Request) -> web.Response:
    raise web.HTTPFound("/json")


async def _text(request: web.Request) -> web.Response:
    return web.Response(text="héllo")


async def _ws(request: web.Request) -> web.WebSocketResponse:
    if request.query.get("deny"):
        raise web.HTTPUnauthorized()
    ws = web.WebSocketResponse()
    await ws.prepare(request)
    async for msg in ws:
        if msg.type is web.WSMsgType.TEXT and msg.data == "bye":
            await ws.close(code=4001, message=b"done")
        elif msg.type is web.WSMsgType.TEXT:
            await ws.send_json({"echo": msg.data})
        else:
            await ws.send_bytes(msg.data[::-1])
    return ws


def _app() -> web.Application:
    app = web.Application()
    app.router.add_get("/json", _json)
    app.router.add_post("/echo", _echo)
    app.router.add_post("/form", _form)
    app.router.add_get("/redirect", _redirect)
    app.router.add_get("/text", _text)
    app.router.add_get("/ws", _ws)
    return app


async def test_response_status_json_and_headers(app_client):
    client = await app_client(_app())
    resp = await client.get("/json", params={"q": "x"}, headers={"X-Probe": "p"})
    assert resp.status_code == 200
    assert resp.json() == {"q": "x", "h": "p"}
    assert resp.headers["content-type"].startswith("application/json")
    assert resp.headers.get("CONTENT-TYPE") == resp.headers["Content-Type"]
    assert resp.headers.get_all("x-multi") == ["one", "two"]


async def test_text_content_and_reason(app_client):
    client = await app_client(_app())
    resp = await client.get("/text")
    assert resp.text == "héllo"
    assert resp.content == "héllo".encode()
    assert resp.reason_phrase == "OK"


async def test_request_bodies(app_client):
    client = await app_client(_app())
    raw = await client.post(
        "/echo", content=b"\x00\x01", headers={"Content-Type": "application/x-raw"}
    )
    assert raw.content == b"\x00\x01"
    sent = await client.post("/echo", json={"a": 1})
    assert sent.json() == {"a": 1}
    form = await client.post(
        "/form",
        data={"field": "v"},
        files={"file": ("a.txt", b"payload", "text/plain")},
    )
    assert form.json() == {"field": "v", "filename": "a.txt", "bytes": "payload"}


async def test_response_cookies(app_client):
    client = await app_client(_app())
    resp = await client.get("/json")
    morsel = resp.cookies["sid"]
    assert morsel.value == "abc"
    assert morsel["httponly"] is True
    assert morsel["secure"] is True
    assert "other" not in resp.cookies


async def test_redirects_follow_by_default_and_can_be_turned_off(app_client):
    client = await app_client(_app())
    followed = await client.get("/redirect")
    assert followed.status_code == 200
    stopped = await client.get("/redirect", follow_redirects=False)
    assert stopped.status_code == 302
    assert stopped.headers["Location"] == "/json"
    never = await app_client(_app(), follow_redirects=False)
    assert (await never.get("/redirect")).status_code == 302


async def test_websocket_round_trip(app_client):
    client = await app_client(_app())
    ws = await client.websocket("/ws")
    await ws.send_text("hi")
    assert await ws.receive_json(timeout=5) == {"echo": "hi"}
    await ws.send_bytes(b"abc")
    msg = await ws.receive(timeout=5)
    assert msg.type is WSMsgType.BINARY
    assert msg.data == b"cba"
    await ws.send_json("x")
    assert await ws.receive_json(timeout=5) == {"echo": '"x"'}
    await ws.send_text("bye")
    msg = await ws.receive(timeout=5)
    assert msg.type is WSMsgType.CLOSE
    assert ws.closed
    assert ws.close_code == 4001


async def test_websocket_async_iteration(app_client):
    client = await app_client(_app())
    ws = await client.websocket("/ws")
    await ws.send_text("one")
    seen = []
    async for msg in ws:
        seen.append(msg.json())
        await ws.close()
    assert seen == [{"echo": "one"}]
    assert ws.closed


async def test_websocket_refused_handshake(app_client):
    client = await app_client(_app())
    with pytest.raises(ProtocolError, match="401"):
        await client.websocket("/ws?deny=1")


async def test_serve_and_server_urls():
    app = _app()
    async with serve(app) as client:
        assert client.app is app
        assert client.server.app is app
        assert client.url("/json") == f"{client.server.base_url}/json"
        assert client.server.url("json").endswith(f":{client.server.port}/json")
        assert (await client.get(client.url("/json"))).status_code == 200
    assert not client.server.started


async def test_server_outlives_a_client_that_did_not_start_it():
    async with AsyncTestServer(_app()) as server:
        async with AsyncTestClient(server) as client:
            assert (await client.get("/text")).status_code == 200
        assert server.started
        async with AsyncTestClient(server) as again:
            assert (await again.get("/text")).status_code == 200
    assert not server.started


async def test_cookie_jar_off(app_client):
    client = await app_client(_app(), cookie_jar=False)
    assert client.config.cookie_jar is False


async def test_adopts_an_aiohttp_test_server(app_client):
    app = _app()
    client = await app_client(ProductionLikeTestServer(app))
    assert client.app is app
    assert (await client.get("/text")).text == "héllo"


async def test_app_client_waits_for_startup_announcer(app_client):
    class _Announcer:
        waited = False

        async def wait(self) -> None:
            _Announcer.waited = True

    app = _app()
    app[startup_announcer_key] = _Announcer()  # type: ignore[assignment]
    await app_client(app)
    assert _Announcer.waited


async def test_post_streamed_sends_a_chunked_body(app_client):
    client = await app_client(_app())

    async def gen():
        yield b'{"a":'
        yield b" 1}"

    resp = await post_streamed(
        client, "/echo", gen(), headers={"Content-Type": "application/json"}
    )
    assert resp.status_code == 200
    assert resp.json() == {"a": 1}
    assert resp.text == '{"a": 1}'
    assert resp.headers["content-type"].startswith("application/json")
