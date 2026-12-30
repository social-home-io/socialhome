"""CORS on the anonymous public-highlight viewer routes, and nowhere else.

The pinned viewer is a static page on another origin (no GFS serves it),
so its requests to the GFS are cross-origin. Exactly the anonymous,
token-gated viewer routes answer them: ``Access-Control-Allow-Origin: *``
with no credentials, and the ``OPTIONS`` preflight of the JSON POSTs.
"""

from __future__ import annotations

import pytest
from wirehawk import web

from socialhome.global_server import public as gfs_public
from socialhome.global_server.config import GfsConfig
from socialhome.global_server.server import create_gfs_app
from socialhome.global_server.viewer_cors import cross_site_config
from tests.http_harness import AsyncTestClient

ORIGIN = "https://social-home-io.github.io"

#: The anonymous viewer routes, all of them.
VIEWER_ROUTES = {
    "/gfs/highlights/ice-servers",
    "/gfs/highlight_rtc/offer",
    "/gfs/highlight_rtc/session/{session_id}",
    "/gfs/highlight_rtc/ice/viewer",
    "/gfs/highlight_rtc/relay/{instance_id}/{highlight_id}",
    # The public pages the viewer renders.
    "/gfs/pages/spaces/{space_id}",
    "/gfs/pages/invite",
    "/gfs/pages/people/{user_id}",
}
#: Those another site's page may POST to.
VIEWER_POSTS = {
    "/gfs/highlight_rtc/offer",
    "/gfs/highlight_rtc/ice/viewer",
    "/gfs/pages/invite",
}


@pytest.fixture
async def client(tmp_dir):
    app = create_gfs_app(
        GfsConfig(
            host="127.0.0.1",
            port=0,
            base_url="http://gfs.test",
            data_dir=str(tmp_dir),
            instance_id="gfs-test",
        )
    )
    async with AsyncTestClient(app) as tc:
        tc._app = app
        yield tc


def _assert_cors(resp) -> None:
    assert resp.headers.get("Access-Control-Allow-Origin") == "*"
    # Anonymous: never credentials, never an echoed origin.
    assert "Access-Control-Allow-Credentials" not in resp.headers


def _assert_no_cors(resp) -> None:
    assert not any(h.lower().startswith("access-control-") for h in resp.headers)


async def test_ice_servers_answers_any_origin(client):
    resp = await client.get("/gfs/highlights/ice-servers", headers={"Origin": ORIGIN})
    assert resp.status_code == 200
    _assert_cors(resp)


@pytest.mark.parametrize(
    "path",
    ["/gfs/highlight_rtc/offer", "/gfs/highlight_rtc/ice/viewer"],
)
async def test_preflight_for_the_json_posts(client, path):
    resp = await client.options(
        path,
        headers={
            "Origin": ORIGIN,
            "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": "content-type",
        },
    )
    assert resp.status_code == 204
    _assert_cors(resp)
    assert resp.headers["Access-Control-Allow-Methods"] == "POST"
    assert resp.headers["Access-Control-Allow-Headers"] == "content-type"
    assert resp.headers["Access-Control-Max-Age"] == "600"


@pytest.mark.parametrize(
    ("path", "method", "header"),
    [
        ("/gfs/highlight_rtc/offer", "PUT", "content-type"),
        ("/gfs/pages/spaces/sp-1", "POST", "content-type"),
        ("/gfs/highlight_rtc/offer", "POST", "authorization"),
    ],
)
async def test_a_preflight_for_more_is_refused(client, path, method, header):
    resp = await client.options(
        path,
        headers={
            "Origin": ORIGIN,
            "Access-Control-Request-Method": method,
            "Access-Control-Request-Headers": header,
        },
    )
    assert resp.status_code == 403


async def test_uniform_unavailable_is_readable_cross_origin(client):
    """A refused offer (unknown token) still answers the viewer: the
    uniform 503 carries the header, so the page can say "not available"."""
    resp = await client.post(
        "/gfs/highlight_rtc/offer",
        json={
            "instance_id": "inst",
            "highlight_id": "s-1",
            "token": "nope",
            "sdp": "v=0",
            "vk": "x",
        },
        headers={"Origin": ORIGIN},
    )
    assert resp.status_code == 503
    _assert_cors(resp)


async def test_relay_and_session_carry_the_header(client):
    relay = await client.get(
        "/gfs/highlight_rtc/relay/inst/s-1?token=nope", headers={"Origin": ORIGIN}
    )
    assert relay.status_code == 503
    _assert_cors(relay)
    session = await client.get(
        "/gfs/highlight_rtc/session/unknown", headers={"Origin": ORIGIN}
    )
    assert session.status_code == 404
    _assert_cors(session)
    ice = await client.post(
        "/gfs/highlight_rtc/ice/viewer",
        json={"session_id": "unknown", "candidate": {}},
        headers={"Origin": ORIGIN},
    )
    assert ice.status_code == 404
    _assert_cors(ice)


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("POST", "/gfs/highlight_rtc/answer"),
        ("POST", "/gfs/highlight_rtc/ice/author"),
        ("POST", "/gfs/highlight_rtc/relay-stream/r-1"),
        ("POST", "/gfs/highlights/s-1/publish"),
        ("POST", "/gfs/highlight_tokens/t/revoke"),
        ("GET", "/highlight/inst/s-1/tok"),
        ("GET", "/gfs/info"),
        ("GET", "/"),
        ("GET", "/admin"),
    ],
)
async def test_no_cors_anywhere_else(client, method, path):
    resp = await client.request(method, path, headers={"Origin": ORIGIN})
    _assert_no_cors(resp)
    preflight = await client.options(
        path,
        headers={"Origin": ORIGIN, "Access-Control-Request-Method": "POST"},
    )
    assert preflight.status_code != 204
    _assert_no_cors(preflight)


async def test_rate_limit_still_applies_and_is_readable(client):
    """CORS adds no way around the per-IP cap on the WS-amplifying offer;
    the 429 is readable cross-origin, so the page can say "too many"."""
    statuses = []
    for _ in range(gfs_public.PUBLIC_RTC_MAX_PER_MINUTE + 1):
        resp = await client.post(
            "/gfs/highlight_rtc/offer",
            json={"instance_id": "i", "highlight_id": "h", "token": "t", "sdp": "v"},
            headers={"Origin": ORIGIN},
        )
        statuses.append(resp.status_code)
        _assert_cors(resp)
    assert statuses[-1] == 429


async def test_the_viewer_can_read_retry_after_on_a_busy_page(client):
    """The page JSON's 429 exposes ``Retry-After`` cross-origin, so the
    viewer can say "try again in N seconds" instead of guessing."""
    for _ in range(gfs_public.LISTING_MAX_PER_MINUTE):
        await client.get("/gfs/pages/spaces/nope", headers={"Origin": ORIGIN})
    resp = await client.get("/gfs/pages/spaces/nope", headers={"Origin": ORIGIN})
    assert resp.status_code == 429
    _assert_cors(resp)
    assert resp.headers["Access-Control-Expose-Headers"] == "retry-after"
    assert 1 <= int(resp.headers["Retry-After"]) <= 60


async def test_only_the_viewer_routes_are_open_to_other_sites(client):
    """The server's own report of every route: a new one is closed unless it
    is added here too."""
    routes = client._app.protection_report().routes
    assert {r.path for r in routes if r.cors is not None} == VIEWER_ROUTES
    assert {
        r.path for r in routes if r.cross_site is not web.CrossSite.CHECK
    } == VIEWER_POSTS


@pytest.mark.parametrize(
    "headers",
    [
        {"Origin": "https://evil.example", "Sec-Fetch-Site": "cross-site"},
        # A sibling subdomain gets the SameSite cookie.
        {"Origin": "https://blog.gfs.test", "Sec-Fetch-Site": "same-site"},
        {"Origin": "null"},
    ],
)
async def test_another_sites_page_cannot_change_anything(client, headers):
    for path in ("/admin/login", "/admin/logout", "/admin/api/policies", "/nope"):
        resp = await client.post(path, json={}, headers=headers)
        assert resp.status_code == 403, path


async def test_the_gfs_own_pages_and_households_pass(client):
    for headers in (
        {},  # a household, a cluster peer
        {"Origin": "http://gfs.test"},  # base_url, behind a proxy
        {"Origin": "https://x.example", "Sec-Fetch-Site": "same-origin"},
    ):
        resp = await client.post(
            "/admin/login", json={"password": "wrong"}, headers=headers
        )
        assert resp.status_code != 403


@pytest.mark.parametrize(
    ("base_url", "trusted"),
    [
        ("https://GFS.example:443/", ("https://gfs.example",)),
        ("http://gfs.example:8765/x", ("http://gfs.example:8765",)),
        ("", ()),
        ("gfs.example", ()),
        ("ftp://gfs.example", ()),
    ],
)
def test_cross_site_config_trusts_the_base_url(base_url, trusted):
    config = cross_site_config(GfsConfig(base_url=base_url))
    assert config.trusted_origins == trusted
