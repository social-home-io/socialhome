"""How often one client may call each route of the GFS
(:class:`socialhome.global_server.route_limits.GfsRouteLimits`)."""

from __future__ import annotations

import pytest
from wirehawk import web

from socialhome.domain.gfs_channel import CHANNEL_ROUTES
from socialhome.global_server import public
from socialhome.global_server.cluster import ClusterService
from socialhome.global_server.config import GfsConfig
from socialhome.global_server.route_limits import GfsRouteLimits
from socialhome.global_server.server import create_gfs_app
from tests.http_harness import AsyncTestClient

pytestmark = pytest.mark.security

#: Requests a minute per client on every limited route, as ``docs/api.md`` has
#: them. Routes in one group share one count.
_BLOB = "/gfs/media/{blob_id:[0-9a-f]{64}}"
BUDGETS: list[tuple[int, set[tuple[str, str]]]] = [
    (
        120,
        {
            ("GET", "/"),
            ("GET", "/spaces/{slug}"),
            ("GET", "/join/{gfs_token}"),
            ("*", "/highlight/{instance_id}/{highlight_id}/{token}"),
        },
    ),
    (
        120,
        {
            ("*", "/gfs/pages/spaces/{space_id}"),
            ("*", "/gfs/pages/spaces/{space_id}/image"),
            ("*", "/gfs/pages/invite"),
            ("*", "/gfs/pages/people/{user_id}"),
        },
    ),
    (
        20,
        {
            ("*", "/gfs/highlight_rtc/offer"),
            ("*", "/gfs/highlight_rtc/relay/{instance_id}/{highlight_id}"),
        },
    ),
    (30, {("*", "/gfs/highlights/ice-servers")}),
    (5, {("*", "/gfs/signup-token")}),
    (10, {("*", "/gfs/register")}),
    (20, {("*", "/gfs/proof")}),
    (600, {("*", "/gfs/envelope")}),
    (60, {("*", "/gfs/envelope/multi")}),
    (30, {("*", "/gfs/mailbox/register")}),
    (30, {("*", "/gfs/mailbox/unregister")}),
    (120, {("*", "/gfs/mailbox/ws")}),
    (30, {("*", "/gfs/mailbox/tickets")}),
    (600, {("*", route) for route in CHANNEL_ROUTES}),
    (120, {("PUT", _BLOB), ("*", _BLOB + "/delete")}),
    (60, {("*", _BLOB + "/wanted")}),
]

#: Counted per node; the others split the budget over the live nodes.
PER_NODE = {
    "/gfs/signup-token",
    "/gfs/register",
    "/gfs/proof",
    "/gfs/envelope",
    "/gfs/envelope/multi",
}


def _app(tmp_dir) -> web.Application:
    return create_gfs_app(
        GfsConfig(
            host="127.0.0.1",
            port=0,
            base_url="http://gfs.test",
            data_dir=str(tmp_dir),
            instance_id="gfs-test",
        )
    )


@pytest.fixture
async def client(tmp_dir):
    async with AsyncTestClient(_app(tmp_dir)) as tc:
        yield tc


def _allowed(limit: web.RateLimit) -> int:
    return limit.limit() if callable(limit.limit) else limit.limit


def test_every_budget_and_who_shares_it(tmp_dir):
    groups: dict[int, set[tuple[str, str]]] = {}
    limits: dict[int, web.RateLimit] = {}
    for r in _app(tmp_dir).protection_report().routes:
        if not r.rate_limits:
            continue
        first = r.rate_limits[0]
        assert first.key is web.RateLimitKey.CLIENT, r.path
        assert first.window == 60, r.path
        assert len(r.rate_limits) == (2 if r.path == "/gfs/signup-token" else 1)
        limits[id(first)] = first
        groups.setdefault(id(first), set()).add((r.method, r.path))
    found = [(_allowed(limits[i]), routes) for i, routes in groups.items()]

    def order(group):
        return sorted(group[1])

    assert sorted(found, key=order) == sorted(BUDGETS, key=order)


def test_the_public_budgets_are_split_over_the_live_nodes(tmp_dir, monkeypatch):
    nodes = 1
    monkeypatch.setattr(ClusterService, "live_node_count", lambda _self: nodes)
    limited = [r for r in _app(tmp_dir).protection_report().routes if r.rate_limits]
    alone = [_allowed(r.rate_limits[0]) for r in limited]
    nodes = 4
    for r, whole in zip(limited, alone, strict=True):
        share = whole if r.path in PER_NODE else public.node_share(whole, 4)
        assert _allowed(r.rate_limits[0]) == share, r.path


def test_each_application_counts_for_itself():
    one, other = GfsRouteLimits(lambda: 1), GfsRouteLimits(lambda: 1)
    assert one.pages is not other.pages


async def test_the_public_get_of_a_blob_is_not_limited(client):
    """A CDN serves most of those, from a few addresses."""
    url = f"/gfs/media/{'a' * 64}"
    writes = [(await client.put(url)).status_code for _ in range(121)]
    assert 429 not in writes[:120] and writes[120] == 429
    assert (await client.post(url + "/delete")).status_code == 429
    assert (await client.get(url)).status_code == 404


async def test_a_refusal_is_json_with_the_wait(client):
    for _ in range(10):
        assert (await client.post("/gfs/register", json={})).status_code == 400
    resp = await client.post("/gfs/register", json={})
    assert resp.status_code == 429
    assert resp.json() == {"error": "rate_limited"}
    assert resp.headers["Retry-After"] == "60"
    assert resp.headers["Cache-Control"] == "no-store"


async def test_the_pages_answer_a_page_and_no_spelling_escapes(client):
    """One count for the public pages, whatever the path looks like."""
    paths = ("/", "/join/x", "/spaces/x", "/highlight/i/h/t")
    for n in range(120):
        resp = await client.get(paths[n % len(paths)])
        assert resp.status_code != 429
    for path in (*paths, "/join/%78"):
        resp = await client.get(path)
        assert resp.status_code == 429, path
        assert resp.headers["Content-Type"].startswith("text/html")
        assert 1 <= int(resp.headers["Retry-After"]) <= 60
    # An encoded slash is part of a name, and no page's name has one.
    assert (await client.get("/join/a%2Fb")).status_code == 404
    # The viewer's page JSON has a window of its own.
    assert (await client.get("/gfs/pages/spaces/x")).status_code == 404
