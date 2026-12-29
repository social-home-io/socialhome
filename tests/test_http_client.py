"""Tests for :mod:`socialhome.http_client` — the one outbound-client factory."""

from __future__ import annotations

import pytest
from wirehawk import WirehawkError, web
from wirehawk.client import RedirectZones
from wirehawk.testing import MockRouter

from socialhome.http_client import (
    DEFAULT_TIMEOUT,
    JSON_CODEC,
    UnexpectedContentType,
    UnsafeUrlError,
    declared_length,
    new_client,
    parse_dialled_url,
    read_capped,
    response_json,
    total_timeout,
)
from tests.http_fakes import FakeResponse
from tests.http_harness import AsyncTestServer

URL = "https://peer.example/api/thing"


def test_new_client_pins_the_defaults() -> None:
    client = new_client()
    assert client.config.trust_env is False
    assert client.config.timeout == DEFAULT_TIMEOUT
    assert client.config.json is JSON_CODEC


def test_new_client_takes_overrides() -> None:
    client = new_client(trust_env=True, cookie_jar=False, timeout=total_timeout(5))
    assert client.config.trust_env is True
    assert client.config.cookie_jar is False
    assert client.config.timeout.total == 5


def test_default_timeout_matches_the_old_session_budget() -> None:
    assert DEFAULT_TIMEOUT.total == 300.0
    assert DEFAULT_TIMEOUT.connect == 30.0
    assert DEFAULT_TIMEOUT.read is None


def test_total_timeout_is_one_deadline() -> None:
    t = total_timeout(12)
    assert t.total == 12
    assert (t.connect, t.read, t.write, t.pool) == (None, None, None, None)


async def test_json_bodies_use_nbjson_with_non_str_keys(
    wirehawk_mock: MockRouter,
) -> None:
    route = wirehawk_mock.add("POST", URL, status=204)
    async with new_client() as client:
        await client.post(URL, json={1: "a", "b": [1, 2]})
    assert route.calls[0].request.content == b'{"1":"a","b":[1,2]}'


async def test_response_json_parses_a_json_answer(wirehawk_mock: MockRouter) -> None:
    wirehawk_mock.add(
        "GET",
        URL,
        content=b'{"ok": true}',
        headers={"Content-Type": "application/problem+json; charset=utf-8"},
    )
    async with new_client() as client:
        resp = await client.get(URL)
    assert response_json(resp) == {"ok": True}


async def test_response_json_refuses_a_non_json_type(
    wirehawk_mock: MockRouter,
) -> None:
    wirehawk_mock.add(
        "GET", URL, status=502, content=b"<html>", headers={"Content-Type": "text/html"}
    )
    async with new_client() as client:
        resp = await client.get(URL)
    with pytest.raises(UnexpectedContentType) as info:
        response_json(resp)
    assert isinstance(info.value, WirehawkError)
    assert info.value.status == 502
    assert info.value.content_type == "text/html"


async def test_response_json_without_type_check_parses_anyway(
    wirehawk_mock: MockRouter,
) -> None:
    wirehawk_mock.add(
        "GET", URL, content=b"[1]", headers={"Content-Type": "text/plain"}
    )
    async with new_client() as client:
        resp = await client.get(URL)
    assert response_json(resp, check_type=False) == [1]


async def test_response_json_reads_an_empty_body_as_none(
    wirehawk_mock: MockRouter,
) -> None:
    wirehawk_mock.add("GET", URL, headers={"Content-Type": "application/json"})
    async with new_client() as client:
        resp = await client.get(URL)
    assert response_json(resp) is None


async def test_response_json_raises_value_error_on_garbage(
    wirehawk_mock: MockRouter,
) -> None:
    wirehawk_mock.add(
        "GET", URL, content=b"{nope", headers={"Content-Type": "application/json"}
    )
    async with new_client() as client:
        resp = await client.get(URL)
    with pytest.raises(ValueError):
        response_json(resp)


# ── parse_dialled_url: the one parser a guard checks and the client dials ──


@pytest.mark.parametrize(
    "url",
    [
        "http://\\/example.com:22/",
        "http:/\\example.com:22/",
        "http://\\\\example.com/",
        "http://example.com\\@evil.example/",
        "http://\\/user:pw@example.com:6379/",
        "https://example.com/a\\b",
    ],
)
def test_a_backslash_before_the_query_is_refused(url: str) -> None:
    """``urlsplit`` reads a backslash as host text, the client's WHATWG
    parser as ``/``: ``http://\\/example.com:22/`` is host ``\\`` port 80
    to one and ``example.com:22`` to the other. Never accepted."""
    with pytest.raises(UnsafeUrlError) as info:
        parse_dialled_url(url)
    assert info.value.reason == "malformed"


@pytest.mark.parametrize(
    "url",
    [
        "https://user@example.com/",
        "https://user:pw@example.com/",
        "https://:pw@example.com/",
        "https://@example.com/",
        "http://example.com@127.0.0.1:8080/",
    ],
)
def test_user_info_is_refused_even_when_empty(url: str) -> None:
    with pytest.raises(UnsafeUrlError) as info:
        parse_dialled_url(url)
    assert info.value.reason == "userinfo"


@pytest.mark.parametrize(
    ("url", "reason"),
    [
        ("ftp://example.com/", "scheme"),
        ("//example.com/", "scheme"),
        ("javascript:alert(1)", "scheme"),
        ("http:example.com/", "no_host"),
        ("http:/example.com/", "no_host"),
        ("http:///example.com/", "no_host"),
        ("http://:8080/", "no_host"),
        ("http://example.com:99999/", "port"),
        ("http://example.com:8x/", "port"),
        ("http://[::1/", "malformed"),
        ("http://exa mple.com/", "malformed"),
        ("http://example.com/\r\n", "malformed"),
        # One spelling per host and port: nothing another parser could read
        # as another destination.
        ("http://127.1/", "malformed"),
        ("http://0x7f.0.0.1/", "malformed"),
        ("http://2130706433/", "malformed"),
        ("http://a%40b/", "malformed"),
        ("http://\u2460.example/", "malformed"),
        ("http://example.com:080/", "port"),
        ("ws://example.com/", "scheme"),
    ],
)
def test_shape_refusals(url: str, reason: str) -> None:
    with pytest.raises(UnsafeUrlError) as info:
        parse_dialled_url(url)
    assert info.value.reason == reason
    assert isinstance(info.value, ValueError)


@pytest.mark.parametrize(
    ("url", "host", "port"),
    [
        ("HTTPS://Example.COM:443/x?y=1#z", "example.com", 443),
        ("http://example.com/", "example.com", 80),
        ("http://example.com:8123/", "example.com", 8123),
        ("https://m\u00fcnchen.de/\u00e4", "xn--mnchen-3ya.de", 443),
        ("https://example.com/?q=a\\b", "example.com", 443),
        ("http://[::1]:9/", "::1", 9),
    ],
)
def test_host_and_port_are_the_ones_the_client_dials(
    url: str, host: str, port: int
) -> None:
    parsed = parse_dialled_url(url)
    assert (parsed.host, parsed.effective_port) == (host, port)


# ── read_capped / declared_length: the one capped body read ──


class _ChunkStream:
    """A response body that arrives in fixed chunks; counts the pulls."""

    def __init__(self, chunks: list[bytes]) -> None:
        self.chunks = list(chunks)
        self.reads = 0

    def __aiter__(self) -> _ChunkStream:
        return self

    async def __anext__(self) -> bytes:
        self.reads += 1
        if not self.chunks:
            raise StopAsyncIteration
        return self.chunks.pop(0)


@pytest.mark.parametrize(
    ("chunks", "max_bytes", "body", "cut", "reads"),
    [
        # Marker split exactly across two chunks; the third is never read.
        ([b"aa</he", b"ad>bb", b"cc"], 100, b"aa</head>", True, 2),
        # Marker split one byte from the start of the next chunk.
        ([b"aa<", b"/HEAD>bb"], 100, b"aa</HEAD>", True, 2),
        # Marker is the last bytes of the stream.
        ([b"aa", b"</head>"], 100, b"aa</head>", True, 2),
        # Marker ends past the cap: the cap cut wins.
        ([b"aaaaaa", b"</head>"], 8, b"aaaaaa</", True, 2),
        # No marker at all: the whole (short) body.
        ([b"aa", b"bb"], 100, b"aabb", False, 3),
    ],
)
async def test_read_capped_stop_after(chunks, max_bytes, body, cut, reads) -> None:
    stream = _ChunkStream(chunks)
    got, was_cut = await read_capped(stream, max_bytes, stop_after=b"</head>")
    assert (got, was_cut, stream.reads) == (body, cut, reads)


@pytest.mark.parametrize(
    ("chunks", "max_bytes", "body", "cut", "reads"),
    [
        # Under the cap: everything, read to the end.
        ([b"ab", b"cd"], 10, b"abcd", False, 3),
        # Exactly the cap is not over it.
        ([b"ab", b"cd"], 4, b"abcd", False, 3),
        # Over: the first max_bytes, and nothing pulled after the chunk
        # that crossed the cap.
        ([b"ab", b"cdef", b"gh"], 3, b"abc", True, 2),
        ([b"abcdef"], 0, b"", True, 1),
        # Empty chunks count for nothing.
        ([b"", b"ab", b""], 2, b"ab", False, 4),
        ([], 5, b"", False, 1),
    ],
)
async def test_read_capped_stops_at_the_chunk_that_crosses_the_cap(
    chunks, max_bytes, body, cut, reads
) -> None:
    stream = _ChunkStream(chunks)
    assert await read_capped(stream, max_bytes) == (body, cut)
    assert stream.reads == reads


@pytest.mark.parametrize(
    ("headers", "expected"),
    [({"content-length": "42"}, 42), ({}, None), ({"Content-Length": "x"}, None)],
)
def test_declared_length(headers, expected) -> None:
    assert declared_length(FakeResponse(headers=headers)) == expected


async def test_a_redirect_leads_no_further_inside() -> None:
    """The guard is on for every client; a local address the caller asked for
    itself is fine, and so is a redirect that stays there."""
    hits: list[str] = []

    async def hit(request: web.AsyncRequest) -> web.Response:
        hits.append(request.path)
        return web.Response(text="ok")

    async def away(request: web.AsyncRequest) -> web.Response:
        return web.Response(status=302, headers={"Location": "/hit"})

    app = web.Application()
    app.add_route("GET", "/hit", hit)
    app.add_route("GET", "/away", away)
    async with AsyncTestServer(app) as server, new_client() as client:
        base = f"http://{server.host}:{server.port}"
        resp = await client.get(f"{base}/away", follow_redirects=True)
        assert (resp.status_code, hits) == (200, ["/hit"])
    assert client.config.redirects.zones is RedirectZones.NO_MORE_PRIVATE


async def test_not_following_redirects_still_works(wirehawk_mock: MockRouter) -> None:
    wirehawk_mock.add("GET", URL, status=302, headers={"Location": "http://127.0.0.1/"})
    async with new_client(follow_redirects=False) as client:
        assert (await client.get(URL)).status_code == 302
    async with new_client() as client:
        assert (await client.get(URL, follow_redirects=False)).status_code == 302
