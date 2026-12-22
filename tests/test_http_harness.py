"""The test client in :mod:`tests.http_harness` and the ``app_client`` fixture."""

from __future__ import annotations

from wirehawk import web

from socialhome.app_keys import startup_announcer_key
from tests.http_harness import AsyncTestClient, AsyncTestServer, mime


async def _upload(request: web.AsyncRequest) -> web.Response:
    """What arrived: the framing headers and the body."""
    return web.json_response(
        {
            "chunked": request.headers.get("Transfer-Encoding") == "chunked",
            "length": request.headers.get("Content-Length"),
            "body": (await request.read()).decode(),
        }
    )


def _app() -> web.Application:
    app = web.Application()
    app.router.add_route("POST", "/upload", _upload)
    return app


async def test_the_client_never_uses_a_proxy_from_the_environment(app_client):
    assert (await app_client(_app())).config.trust_env is False


async def test_app_client_passes_client_options_through(app_client):
    client = await app_client(_app(), cookie_jar=False)
    assert client.config.cookie_jar is False


async def test_server_outlives_a_client_that_did_not_start_it():
    async with AsyncTestServer(_app()) as server:
        for _ in range(2):
            async with AsyncTestClient(server) as client:
                assert (await client.post("/upload")).status_code == 200
            assert server.started
    assert not server.started


async def test_app_client_waits_for_startup_announcer(app_client):
    class _Announcer:
        waited = False

        async def wait(self) -> None:
            _Announcer.waited = True

    app = _app()
    app[startup_announcer_key] = _Announcer()  # type: ignore[assignment]
    await app_client(app)
    assert _Announcer.waited


async def test_an_async_iterable_body_goes_out_chunked(app_client):
    """A streamed upload: no Content-Length, chunked framing, every chunk
    arrives (what the over-cap upload tests rely on)."""
    client = await app_client(_app())

    async def gen():
        yield b'{"a":'
        yield b" 1}"

    resp = await client.post(
        "/upload", content=gen(), headers={"Content-Type": "application/json"}
    )
    assert resp.status_code == 200
    assert mime(resp) == "application/json"
    assert resp.json() == {"chunked": True, "length": None, "body": '{"a": 1}'}
