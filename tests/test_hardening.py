"""Tests for hardening middleware (§25.7)."""

from __future__ import annotations

import asyncio
import logging
import re
from dataclasses import replace

import pytest
from wirehawk import web

from socialhome.domain.errors import PayloadTooLargeError
from socialhome.hardening import (
    DEFAULT_JSON_MAX_BYTES,
    DEFAULT_MEDIA_MAX_BYTES,
    SECURITY_HEADERS,
    build_body_size_middleware,
    build_cors_deny_middleware,
    expect_upload,
    iter_part_chunks,
    open_multipart,
    read_body_capped,
    read_part_capped,
)
from socialhome.http_server import household_server_config

# pytest-homeassistant-custom-component (a transitive dev dep when this
# repo's venv is shared with the ha-integration repo) installs a
# socket-blocking guard. The server test client needs a real port; CI
# doesn't install that plugin, so this fixture is a no-op there.
try:
    import pytest_socket  # noqa: F401

    @pytest.fixture(autouse=True)
    def _enable_sockets(socket_enabled):
        """Re-enable sockets if the HA pytest plugin disabled them."""

except ImportError:  # pragma: no cover - CI path
    pass


# ─── Body-size middleware ────────────────────────────────────────────────


@pytest.fixture
async def body_client(app_client):
    """Tiny app with the body-size middleware + an echo handler."""

    async def echo(request: web.AsyncRequest) -> web.Response:
        return web.Response(text="ok")

    app = web.Application(
        middlewares=[
            build_body_size_middleware(json_max_bytes=1024, media_max_bytes=8192),
        ]
    )
    app.router.add_route("POST", "/", echo)
    return await app_client(app)


def test_default_caps_match_spec():
    assert DEFAULT_JSON_MAX_BYTES == 1 * 1024 * 1024
    assert DEFAULT_MEDIA_MAX_BYTES == 200 * 1024 * 1024


async def test_body_size_under_cap_passes(body_client):
    r = await body_client.post(
        "/",
        content=b'{"x":"y"}',
        headers={"Content-Type": "application/json"},
    )
    assert r.status_code == 200


async def test_body_size_json_over_cap_413(body_client):
    big = b'{"x":"' + (b"y" * 2000) + b'"}'
    r = await body_client.post(
        "/",
        content=big,
        headers={"Content-Type": "application/json"},
    )
    assert r.status_code == 413


async def test_body_size_media_separate_cap(body_client):
    """Media uses the larger cap; 5 KiB octet-stream is fine."""
    r = await body_client.post(
        "/",
        content=b"x" * 5000,
        headers={"Content-Type": "application/octet-stream"},
    )
    assert r.status_code == 200


async def test_bad_content_length_classified_as_400():
    """Defensive — exercises the int-parse branch directly.

    A client sends a valid Content-Length, so the test client can't
    trigger this path. Call the middleware
    handler directly with a mocked request.
    """
    from wirehawk.testing import make_mocked_async_request

    mw = build_body_size_middleware(json_max_bytes=1024, media_max_bytes=1024)

    async def _h(_):
        return web.Response()

    req = make_mocked_async_request("POST", "/", headers={"Content-Length": "abc"})
    resp = await mw(req, _h)
    assert resp.status == 400


async def test_body_size_no_content_length_passes(body_client):
    """Chunked / no length → middleware lets it through (the server caps it)."""
    r = await body_client.post("/")
    assert r.status_code == 200


async def test_large_upload_route_has_its_own_declared_cap():
    """A named upload route (a household gallery video) may declare more
    than the generic media cap — up to its own; any other route may not."""
    from wirehawk.testing import make_mocked_async_request

    mw = build_body_size_middleware(
        json_max_bytes=1024,
        media_max_bytes=1024,
        large_uploads=(("POST", re.compile(r"/api/gallery/albums/[^/]+/items"), 4096),),
    )

    async def _h(_):
        return web.Response()

    def req(method: str, path: str, length: int):
        return make_mocked_async_request(
            method,
            path,
            headers={"Content-Length": str(length), "Content-Type": "video/mp4"},
        )

    assert (
        await mw(req("POST", "/api/gallery/albums/a1/items", 3000), _h)
    ).status == 200
    assert (
        await mw(req("POST", "/api/gallery/albums/a1/items", 5000), _h)
    ).status == 413
    # Another route, another method, a longer path: the generic cap.
    assert (await mw(req("POST", "/api/media/upload", 3000), _h)).status == 413
    assert (
        await mw(req("PUT", "/api/gallery/albums/a1/items", 3000), _h)
    ).status == 413
    assert (
        await mw(req("POST", "/api/gallery/albums/a1/items/x", 3000), _h)
    ).status == 413


# ─── Capped streaming readers ────────────────────────────────────────────
#
# ``read_body_capped`` / ``read_part_capped`` stream the request instead
# of calling ``request.read()`` / ``BodyPartReader.read()``, so a route's
# own cap — not the server's 1 MiB ceiling — decides what it accepts.

#: The household's ceiling on any body read.
_ONE_MIB = household_server_config(
    max_body_size=DEFAULT_JSON_MAX_BYTES, security_headers=SECURITY_HEADERS
)


@pytest.fixture
async def capped_client(app_client):
    """The household's 1 MiB ceiling + handlers that stream through the
    helpers with a 10 MiB cap of their own."""

    cap = 10 * 1024 * 1024

    async def raw(request: web.AsyncRequest) -> web.Response:
        try:
            data = await read_body_capped(request, cap)
        except PayloadTooLargeError as exc:
            return web.json_response({"max_mb": exc.params["max_mb"]}, status=413)
        return web.json_response({"n": len(data), "sha": data[:4].hex()})

    async def part(request: web.AsyncRequest) -> web.Response:
        reader = await open_multipart(request, cap)
        field = await reader.next()
        assert field is not None
        try:
            data = await read_part_capped(field, cap)
        except PayloadTooLargeError as exc:
            return web.json_response({"max_mb": exc.params["max_mb"]}, status=413)
        return web.json_response({"n": len(data), "sha": data[:4].hex()})

    app = web.Application(config=_ONE_MIB)
    app.router.add_route("POST", "/raw", raw)
    app.router.add_route("POST", "/part", part)
    return await app_client(app)


@pytest.fixture
async def tiny_cap_client(app_client):
    """Same handlers with a 4 KiB cap so the over-cap branches are cheap."""

    cap = 4096

    async def raw(request: web.AsyncRequest) -> web.Response:
        if request.headers.get("X-Expect-Chunked"):
            # The chunked test proves the no-Content-Length shape.
            assert request.content_length is None
        try:
            data = await read_body_capped(request, cap)
        except PayloadTooLargeError as exc:
            return web.json_response({"max_mb": exc.params["max_mb"]}, status=413)
        return web.Response(text=str(len(data)))

    async def part(request: web.AsyncRequest) -> web.Response:
        reader = await open_multipart(request, cap)
        field = await reader.next()
        assert field is not None
        try:
            data = await read_part_capped(field, cap)
        except PayloadTooLargeError as exc:
            return web.json_response({"max_mb": exc.params["max_mb"]}, status=413)
        return web.Response(text=str(len(data)))

    app = web.Application(config=_ONE_MIB)
    app.router.add_route("POST", "/raw", raw)
    app.router.add_route("POST", "/part", part)
    return await app_client(app)


def _form(data: bytes) -> dict[str, tuple[str, bytes, str]]:
    return {"file": ("f.bin", data, "application/octet-stream")}


async def test_read_body_capped_under_cap_returns_exact_bytes(tiny_cap_client):
    body = bytes(range(256)) * 8  # 2 KiB
    r = await tiny_cap_client.post("/raw", content=body)
    assert r.status_code == 200
    assert r.text == str(len(body))


async def test_read_body_capped_refuses_declared_content_length_over_cap(
    tiny_cap_client,
):
    body = b"x" * 5000
    r = await tiny_cap_client.post("/raw", content=body)
    assert r.status_code == 413
    assert r.json() == {"max_mb": 1}


async def test_read_body_capped_refuses_chunked_body_over_cap(tiny_cap_client):
    """No ``Content-Length`` (what HA ingress forwards) — the cap is
    enforced while streaming, not from a header the request lacks."""

    async def gen():
        for _ in range(10):
            yield b"y" * 1000

    r = await tiny_cap_client.post(
        "/raw", content=gen(), headers={"X-Expect-Chunked": "1"}
    )
    assert r.status_code == 413
    assert r.json() == {"max_mb": 1}


async def test_a_flood_past_the_ceiling_still_gets_the_routes_answer(
    tiny_cap_client,
):
    """A cap far below the server's ceiling, a sender far above both: the
    route's own 413 answers, not the server's plain one."""

    async def gen():
        for _ in range(8):
            yield b"y" * (512 * 1024)

    for _ in range(10):
        r = await tiny_cap_client.post("/raw", content=gen())
        assert r.status_code == 413
        assert r.json() == {"max_mb": 1}


async def test_read_part_capped_under_cap_returns_bytes(tiny_cap_client):
    body = b"z" * 3000
    r = await tiny_cap_client.post("/part", files=_form(body))
    assert r.status_code == 200
    assert r.text == str(len(body))


async def test_read_part_capped_refuses_part_over_cap(tiny_cap_client):
    r = await tiny_cap_client.post("/part", files=_form(b"z" * 5000))
    assert r.status_code == 413
    assert r.json() == {"max_mb": 1}


async def test_read_part_capped_reads_past_the_server_ceiling(
    capped_client,
):
    """A 3 MiB part under the route's own 10 MiB cap is accepted by an app
    whose every other read stops at 1 MiB."""
    body = b"\x01\x02\x03\x04" + b"m" * (3 * 1024 * 1024)
    assert len(body) > DEFAULT_JSON_MAX_BYTES
    r = await capped_client.post("/part", files=_form(body))
    assert r.status_code == 200
    assert r.json() == {"n": len(body), "sha": "01020304"}


async def test_read_body_capped_reads_past_the_server_ceiling(
    capped_client,
):
    """The same for a raw 3 MiB body."""
    body = b"\x0a\x0b\x0c\x0d" + b"r" * (3 * 1024 * 1024)
    assert len(body) > DEFAULT_JSON_MAX_BYTES
    r = await capped_client.post("/raw", content=body)
    assert r.status_code == 200
    assert r.json() == {"n": len(body), "sha": "0a0b0c0d"}


async def test_only_an_upload_may_stall_for_five_minutes(app_client):
    """What anyone may send (a federation envelope, a GFS body) keeps the
    server's timeout, though it goes through a capped reader too."""

    async def capped(request: web.AsyncRequest) -> web.Response:
        await read_body_capped(request, 4096)
        return web.json_response(request.body_read_timeout)

    async def upload(request: web.AsyncRequest) -> web.Response:
        expect_upload(request, 4096)
        return web.json_response(request.body_read_timeout)

    async def form(request: web.AsyncRequest) -> web.Response:
        await open_multipart(request, 4096)
        return web.json_response(request.body_read_timeout)

    app = web.Application(config=_ONE_MIB)
    for path, handler in (("/capped", capped), ("/upload", upload), ("/form", form)):
        app.router.add_route("POST", path, handler)
    client = await app_client(app)
    assert (await client.post("/capped", content=b"x")).json() == 60
    assert (await client.post("/upload", content=b"x")).json() == 300
    assert (await client.post("/form", files=_form(b"x"))).json() == 300


async def test_only_an_upload_may_take_as_long_as_it_takes(app_client):
    """A trickled body never stalls: the server's total ends it, unless the
    route said it takes an upload."""

    async def capped(request: web.AsyncRequest) -> web.Response:
        return web.json_response(len(await read_body_capped(request, 4096)))

    async def upload(request: web.AsyncRequest) -> web.Response:
        expect_upload(request, 4096)
        return web.json_response(len(await read_body_capped(request, 4096)))

    async def trickle():
        for _ in range(8):
            yield b"x"
            await asyncio.sleep(0.1)

    app = web.Application(
        config=replace(_ONE_MIB, timeouts=web.ServerTimeouts(body_total=0.3))
    )
    app.router.add_route("POST", "/capped", capped)
    app.router.add_route("POST", "/upload", upload)
    client = await app_client(app)
    assert (await client.post("/capped", content=trickle())).status_code == 408
    assert (await client.post("/upload", content=trickle())).json() == 8


# ─── CORS-deny middleware ────────────────────────────────────────────────


@pytest.fixture
async def cors_client(app_client):
    async def echo(request: web.AsyncRequest) -> web.Response:
        return web.Response(text="ok")

    app = web.Application(
        middlewares=[
            build_cors_deny_middleware(
                allowed_origins=("https://allowed.example",),
            ),
        ]
    )
    app.router.add_route("GET", "/", echo)
    app.router.add_route("POST", "/", echo)
    app.router.add_route("OPTIONS", "/", echo)
    return await app_client(app)


async def test_no_origin_passes(cors_client):
    """Same-origin / native-client requests carry no Origin and pass through."""
    r = await cors_client.get("/")
    assert r.status_code == 200


async def test_unallowed_origin_403(cors_client):
    r = await cors_client.get("/", headers={"Origin": "https://evil.example"})
    assert r.status_code == 403


async def test_allowed_origin_passes_with_acao(cors_client):
    r = await cors_client.get(
        "/",
        headers={"Origin": "https://allowed.example"},
    )
    assert r.status_code == 200
    assert r.headers["Access-Control-Allow-Origin"] == "https://allowed.example"
    assert r.headers["Access-Control-Allow-Credentials"] == "true"


async def test_an_allowed_origin_can_read_a_raised_refusal(app_client):
    """The server's 401 and 403 are raised: without the headers the browser
    hides them, and the app can't tell that its session has ended."""

    async def refuse(_request: web.AsyncRequest) -> web.Response:
        raise web.HTTPUnauthorized

    app = web.Application(
        middlewares=[
            build_cors_deny_middleware(allowed_origins=("https://allowed.example",))
        ]
    )
    app.add_route("GET", "/", refuse)
    client = await app_client(app)
    r = await client.get("/", headers={"Origin": "https://allowed.example"})
    assert r.status_code == 401
    assert r.headers["Access-Control-Allow-Origin"] == "https://allowed.example"
    assert r.headers["Access-Control-Allow-Credentials"] == "true"
    r = await client.get("/")
    assert "Access-Control-Allow-Origin" not in r.headers


async def test_a_websocket_from_an_allowed_origin_ends_cleanly(app_client, caplog):
    """A WebSocket handler returns ``None``: there is no response to annotate."""

    async def socket(request):
        ws = await request.websocket()
        await ws.close()

    app = web.Application(
        middlewares=[
            build_cors_deny_middleware(allowed_origins=("https://allowed.example",))
        ]
    )
    app.router.add_route("GET", "/ws", socket)
    client = await app_client(app)
    ws = await client.websocket("/ws", headers={"Origin": "https://allowed.example"})
    async for _ in ws:
        pass
    await asyncio.sleep(0.05)
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR]


async def test_preflight_returns_204_with_headers(cors_client):
    r = await cors_client.options(
        "/",
        headers={
            "Origin": "https://allowed.example",
            "Access-Control-Request-Method": "POST",
        },
    )
    assert r.status_code == 204
    assert r.headers["Access-Control-Allow-Origin"] == "https://allowed.example"
    assert "POST" in r.headers["Access-Control-Allow-Methods"]


async def test_unallowed_preflight_403(cors_client):
    r = await cors_client.options(
        "/",
        headers={
            "Origin": "https://evil.example",
            "Access-Control-Request-Method": "POST",
        },
    )
    assert r.status_code == 403


async def test_default_deny_all_when_allowlist_empty(app_client):
    async def echo(request: web.AsyncRequest) -> web.Response:
        return web.Response(text="ok")

    app = web.Application(
        middlewares=[
            build_cors_deny_middleware(allowed_origins=()),
        ]
    )
    app.router.add_route("GET", "/", echo)
    tc = await app_client(app)
    # No Origin: pass.
    assert (await tc.get("/")).status_code == 200
    # Any cross-origin: deny.
    r = await tc.get("/", headers={"Origin": "https://anything.example"})
    assert r.status_code == 403


# ─── Same-origin allow path (the haos / ha-prod / standalone-prod case) ──


async def test_same_origin_post_passes_without_allowlist(app_client):
    """Modern browsers send Origin on every same-origin POST. The
    middleware must let that through without an env-var allowlist —
    otherwise haos production (SPA at HA-host serving the API at
    HA-host) and every other "served by the backend" path 403s every
    mutation. Same-origin is detected by comparing the Origin's
    netloc to the request's Host."""

    async def echo(request: web.AsyncRequest) -> web.Response:
        return web.Response(text="ok")

    app = web.Application(
        middlewares=[build_cors_deny_middleware(allowed_origins=())],
    )
    app.router.add_route("POST", "/", echo)
    tc = await app_client(app)
    # The TestClient hits 127.0.0.1:<port>, so synthesise a matching
    # Origin to mimic what a same-origin browser fetch would send.
    host = f"{tc.server.host}:{tc.server.port}"
    r = await tc.post("/", headers={"Origin": f"http://{host}"})
    assert r.status_code == 200


async def test_x_forwarded_host_drives_same_origin_detection(app_client):
    """Behind HA Ingress / a reverse proxy, the request's Host header
    is often the proxy's internal name while the browser's Origin
    matches the public hostname forwarded as X-Forwarded-Host."""

    async def echo(request: web.AsyncRequest) -> web.Response:
        return web.Response(text="ok")

    app = web.Application(
        middlewares=[build_cors_deny_middleware(allowed_origins=())],
    )
    app.router.add_route("POST", "/", echo)
    tc = await app_client(app)
    r = await tc.post(
        "/",
        headers={
            "Origin": "https://ha.example",
            "X-Forwarded-Host": "ha.example",
        },
    )
    assert r.status_code == 200


async def test_same_origin_match_is_case_insensitive(app_client):
    async def echo(request: web.AsyncRequest) -> web.Response:
        return web.Response(text="ok")

    app = web.Application(
        middlewares=[build_cors_deny_middleware(allowed_origins=())],
    )
    app.router.add_route("POST", "/", echo)
    tc = await app_client(app)
    r = await tc.post(
        "/",
        headers={
            "Origin": "https://HA.Example",
            "X-Forwarded-Host": "ha.example",
        },
    )
    assert r.status_code == 200


async def test_genuine_cross_origin_still_denied_when_origin_host_differs(
    app_client,
):
    async def echo(request: web.AsyncRequest) -> web.Response:
        return web.Response(text="ok")

    app = web.Application(
        middlewares=[build_cors_deny_middleware(allowed_origins=())],
    )
    app.router.add_route("POST", "/", echo)
    tc = await app_client(app)
    # Attacker's Origin doesn't match Host or X-Forwarded-Host.
    r = await tc.post(
        "/",
        headers={
            "Origin": "https://evil.example",
            "X-Forwarded-Host": "ha.example",
        },
    )
    assert r.status_code == 403


# ─── Security-headers middleware ─────────────────────────────────────────


async def test_permissions_policy_allows_same_origin_camera_and_microphone(
    app_client,
):
    """Calls, voice notes, STT and the QR scanner all call getUserMedia
    from the same-origin SPA — ``camera=()`` / ``microphone=()`` made the
    browser reject every one of them with NotAllowedError. Same-origin is
    allowed; cross-origin embeds stay denied."""

    async def echo(request: web.AsyncRequest) -> web.Response:
        return web.Response(text="ok")

    app = web.Application(config=web.ServerConfig(security_headers=SECURITY_HEADERS))
    app.router.add_route("GET", "/", echo)
    tc = await app_client(app)
    r = await tc.get("/")
    policy = {
        part.split("=", 1)[0].strip(): part.split("=", 1)[1].strip()
        for part in r.headers["Permissions-Policy"].split(",")
    }
    assert policy["camera"] == "(self)"
    assert policy["microphone"] == "(self)"
    assert policy["geolocation"] == "(self)"
    # Same-origin framing only — see the next test.
    assert r.headers["X-Frame-Options"] == "SAMEORIGIN"


async def test_security_headers_let_the_ha_ingress_panel_frame_the_spa(app_client):
    """Under ``haos`` HA's add-on ingress panel renders the SPA as a
    same-origin ``<iframe src="/api/hassio_ingress/<token>/">``. ``DENY``
    made the browser refuse to display that frame at all; ``SAMEORIGIN``
    allows it while still refusing every other origin."""

    async def echo(request: web.AsyncRequest) -> web.Response:
        return web.Response(text="ok")

    app = web.Application(config=web.ServerConfig(security_headers=SECURITY_HEADERS))
    app.router.add_route("GET", "/", echo)
    tc = await app_client(app)
    r = await tc.get("/")
    assert r.headers["X-Frame-Options"] != "DENY"
    assert r.headers["X-Frame-Options"] == "SAMEORIGIN"


async def test_security_headers_reach_streamed_responses(app_client):
    """A handler that ``prepare()``s its own ``StreamResponse`` (media,
    app bundles) sends its headers before any middleware sees the
    response again — the hardening headers must be added at prepare
    time, not after the handler returns."""

    async def stream(request: web.AsyncRequest) -> web.StreamResponse:
        resp = web.AsyncStreamResponse(headers={"X-Frame-Options": "DENY"})
        await resp.prepare(request)
        await resp.write(b"chunk")
        await resp.write_eof()
        return resp

    app = web.Application(config=web.ServerConfig(security_headers=SECURITY_HEADERS))
    app.router.add_route("GET", "/", stream)
    tc = await app_client(app)
    r = await tc.get("/")
    assert r.headers["X-Content-Type-Options"] == "nosniff"
    assert r.headers["Referrer-Policy"] == "strict-origin-when-cross-origin"
    assert "Permissions-Policy" in r.headers
    # A header the handler set explicitly wins.
    assert r.headers["X-Frame-Options"] == "DENY"


async def test_iter_part_chunks_hands_out_the_whole_part(app_client):
    """A part is handed out chunk by chunk — past the server's
    1 MiB ceiling — for a caller that writes it to disk."""
    got: list[int] = []

    async def handler(request: web.AsyncRequest) -> web.Response:
        reader = await open_multipart(request, 10 * 1024 * 1024)
        field = await reader.next()
        total = 0
        async for chunk in iter_part_chunks(field):
            got.append(len(chunk))
            total += len(chunk)
        return web.Response(text=str(total))

    app = web.Application(config=_ONE_MIB)
    app.router.add_route("POST", "/", handler)
    client = await app_client(app)
    form = {"file": ("v.mp4", b"v" * (3 * 1024 * 1024 + 7))}
    r = await client.post("/", files=form)
    assert r.status_code == 200
    assert int(r.text) == 3 * 1024 * 1024 + 7
    assert len(got) >= 3


async def test_read_body_capped_counts_an_already_read_prefix(app_client):
    """The federation inbox peeks a few bytes before it picks the cap; they
    lead the result and count toward the cap."""

    async def raw(request: web.AsyncRequest) -> web.Response:
        head = await request.content.readexactly(4)
        try:
            data = await read_body_capped(request, 10, prefix=head)
        except PayloadTooLargeError:
            return web.Response(status=413)
        return web.Response(body=data)

    app = web.Application(config=_ONE_MIB)
    app.router.add_route("POST", "/raw", raw)
    client = await app_client(app)

    async def gen(body: bytes):
        yield body

    r = await client.post("/raw", content=gen(b"abcdefghij"))
    assert r.status_code == 200
    assert r.content == b"abcdefghij"
    r = await client.post("/raw", content=gen(b"abcdefghijk"))
    assert r.status_code == 413
