"""The hand-rolled wirehawk stand-ins behave like the real response."""

from __future__ import annotations

from aiohttp import web
from wirehawk import Headers

from tests.http_fakes import FakeResponse, via_test_client
from tests.http_harness import AsyncTestClient


def test_headers_are_case_insensitive_like_a_real_response() -> None:
    resp = FakeResponse(200, content=b"x", headers={"content-type": "text/plain"})
    assert isinstance(resp.headers, Headers)
    assert resp.headers.get("Content-Type") == "text/plain"
    assert resp.headers["CONTENT-TYPE"] == "text/plain"


def test_a_json_body_sets_its_type_unless_given() -> None:
    assert FakeResponse(json={}).headers["content-type"] == "application/json"
    given = FakeResponse(json={}, headers={"content-type": "application/x+json"})
    assert given.headers["Content-Type"] == "application/x+json"


async def test_via_test_client_is_awaitable_and_a_context_manager() -> None:
    async def echo(request: web.Request) -> web.Response:
        return web.json_response(await request.json())

    app = web.Application()
    app.router.add_post("/echo", echo)
    async with AsyncTestClient(app) as tc:
        resp = await via_test_client(tc.post("/echo", json={"n": 1}))
        assert resp.status_code == 200 and resp.json() == {"n": 1}
        async with via_test_client(tc.post("/echo", json={"n": 2})) as streamed:
            assert streamed.json() == {"n": 2}
