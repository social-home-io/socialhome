"""Tests for the dashboard app: session guard, CSRF, headers."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

import socialhome.i18n as i18n_pkg
from socialhome.dashboard.app import (
    DASHBOARD_CSP_DIRECTIVES,
    build_dashboard_app,
    build_dashboard_csp,
    host_allowed,
)
from socialhome.dashboard.auth import COOKIE_NAME, RENEW_AFTER_S, DashboardAuth
from socialhome.dashboard.render import DashboardRenderer
from socialhome.i18n import Catalog
from socialhome.services.dashboard_display_service import DashboardDisplayService
from tests.http_harness import raw_exchange

from .conftest import PASSWORD, default_theme
from .factories import FakeDashboardService

RENDERER = DashboardRenderer(
    Catalog.from_directory(Path(i18n_pkg.__file__).parent / "messages")
)


async def _name() -> str:
    return "Home"


async def _tz() -> str:
    return "UTC"


@pytest.fixture
def auth(settings_service, clock) -> DashboardAuth:
    return DashboardAuth(settings_service, clock=clock)


@pytest.fixture
async def client(app_client, settings_service, auth):
    await settings_service.set_password(actor_is_admin=True, password=PASSWORD)
    app = build_dashboard_app(
        settings_service=settings_service,
        auth=auth,
        displays=DashboardDisplayService(settings_service, auth),
        renderer=RENDERER,
        household_name=_name,
        household_tz=_tz,
        household_theme=default_theme,
        snapshots=FakeDashboardService(),
    )
    return await app_client(app, cookie_jar=False)


def _origin(client) -> str:
    return client.server.base_url


def _browser(client, page: str = "/login") -> dict[str, str]:
    """What a browser sends on a form POST from our own page, given our
    ``Referrer-Policy: same-origin``: the real origin + the full referer."""
    return {"Origin": _origin(client), "Referer": f"{_origin(client)}{page}"}


async def _cookie(auth: DashboardAuth, keep: bool = True) -> dict[str, str]:
    return {"Cookie": f"{COOKIE_NAME}={await auth.issue(keep)}"}


# ─── Session guard ───────────────────────────────────────────────────────


async def test_unauthenticated_get_redirects_to_login(client):
    resp = await client.get("/", follow_redirects=False)
    assert resp.status_code == 302
    assert resp.headers["Location"] == "/login?next=%2F"


async def test_unauthenticated_unknown_path_redirects(client):
    resp = await client.get("/people/x?a=1", follow_redirects=False)
    assert resp.status_code == 302
    assert resp.headers["Location"] == "/login?next=%2Fpeople%2Fx%3Fa%3D1"


async def test_unauthenticated_fragment_is_401(client):
    resp = await client.get("/fragment/x", follow_redirects=False)
    assert resp.status_code == 401


async def test_unauthenticated_post_is_401(client):
    resp = await client.post(
        "/anything", headers=_browser(client), follow_redirects=False
    )
    assert resp.status_code == 401


async def test_unauthenticated_head_is_401(client):
    """HEAD isn't a page view: no login redirect (and views answer only GET)."""
    resp = await client.head("/", follow_redirects=False)
    assert resp.status_code == 401


async def test_ingress_headers_are_not_honoured(client):
    resp = await client.get(
        "/",
        headers={"X-Hass-Source": "core.ingress", "X-Remote-User-Name": "admin"},
        follow_redirects=False,
    )
    assert resp.status_code == 302
    assert resp.headers["Location"].startswith("/login")


async def test_authenticated_get_passes_and_touches(client, auth, clock):
    resp = await client.get("/", headers=await _cookie(auth), follow_redirects=False)
    assert resp.status_code == 200
    assert auth.last_seen_at == clock.now
    assert "Set-Cookie" not in resp.headers


async def test_epoch_bump_signs_tablet_out(client, auth, settings_service):
    headers = await _cookie(auth)
    await settings_service.revoke_sessions(actor_is_admin=True)
    resp = await client.get("/", headers=headers, follow_redirects=False)
    assert resp.status_code == 302
    assert resp.headers["Location"] == "/login?next=%2F"


async def test_old_cookie_is_renewed(client, auth, clock):
    headers = await _cookie(auth, keep=True)
    clock.advance(RENEW_AFTER_S + 1)
    resp = await client.get("/", headers=headers, follow_redirects=False)
    assert resp.status_code == 200
    morsel = resp.cookies[COOKIE_NAME]
    claims = await auth.verify(morsel.value)
    assert claims is not None
    assert claims.issued_at == int(clock.now)
    assert claims.keep is True
    assert morsel.max_age == 365 * 86400


async def test_renewed_cookie_secure_behind_https_address(
    client, auth, clock, settings_service
):
    await settings_service.update(
        actor_is_admin=True, patch={"address": "https://dash.example.lan"}
    )
    headers = await _cookie(auth, keep=True)
    clock.advance(RENEW_AFTER_S + 1)
    resp = await client.get(
        "/", headers={**headers, "Host": "dash.example.lan"}, follow_redirects=False
    )
    assert resp.status_code == 200
    assert resp.cookies[COOKIE_NAME].secure is True


async def test_not_found_person_page_never_renews(client, auth, clock):
    """Only a page that actually rendered renews: a 404 for an unknown or
    hidden person sets no cookie."""
    headers = await _cookie(auth, keep=True)
    clock.advance(RENEW_AFTER_S + 1)
    resp = await client.get("/p/nobody", headers=headers, follow_redirects=False)
    assert resp.status_code == 404
    assert COOKIE_NAME not in resp.cookies


async def test_fresh_cookie_not_renewed(client, auth, clock):
    headers = await _cookie(auth, keep=True)
    clock.advance(RENEW_AFTER_S)
    resp = await client.get("/", headers=headers, follow_redirects=False)
    assert COOKIE_NAME not in resp.cookies


async def test_public_paths(client):
    resp = await client.get("/healthz")
    assert resp.status_code == 200
    assert resp.text == "ok"
    resp = await client.get("/static/dashboard.css")
    assert resp.status_code == 200
    assert "text/css" in resp.headers["Content-Type"]
    resp = await client.get("/login", follow_redirects=False)
    assert resp.status_code == 200


@pytest.mark.parametrize(
    "path", ["/static/%2e%2e/app.py", "/static/..%2fapp.py", "/static/%2e%2e%2fauth.py"]
)
async def test_static_traversal_refused(client, path):
    # On a raw connection: a client removes a ``%2e%2e`` dot segment before
    # sending, so the traversal would never reach the server.
    answer = await raw_exchange(
        client,
        f"GET {path} HTTP/1.1\r\nHost: {client.server.host}:{client.server.port}"
        "\r\nConnection: close\r\n\r\n".encode(),
    )
    assert int(answer.split(b" ", 2)[1]) in (403, 404)
    assert b"build_dashboard_app" not in answer


# ─── CSRF ────────────────────────────────────────────────────────────────


async def test_post_with_foreign_origin_is_403(client):
    resp = await client.post(
        "/login",
        data={"password": PASSWORD},
        headers={"Origin": "https://evil.example"},
        follow_redirects=False,
    )
    assert resp.status_code == 403
    assert "Set-Cookie" not in resp.headers


async def test_post_with_opaque_null_origin_is_403(client):
    """``Origin: null`` is what a browser sends for a cross-site POST from a
    ``no-referrer`` / sandboxed page — never for our own forms, whose
    ``Referrer-Policy: same-origin`` keeps the real origin."""
    resp = await client.post(
        "/login",
        data={"password": PASSWORD},
        headers={"Origin": "null"},
        follow_redirects=False,
    )
    assert resp.status_code == 403


async def test_post_without_origin_or_referer_is_403(client):
    resp = await client.post(
        "/login", data={"password": PASSWORD}, follow_redirects=False
    )
    assert resp.status_code == 403


async def test_browser_form_post_passes(client):
    resp = await client.post(
        "/login",
        data={"password": PASSWORD},
        headers=_browser(client),
        follow_redirects=False,
    )
    assert resp.status_code == 303


async def test_post_with_same_origin_referer_only_passes(client):
    resp = await client.post(
        "/login",
        data={"password": PASSWORD},
        headers={"Referer": f"{_origin(client)}/login"},
        follow_redirects=False,
    )
    assert resp.status_code == 303


async def test_post_with_foreign_referer_is_403(client):
    resp = await client.post(
        "/login",
        data={"password": PASSWORD},
        headers={"Referer": "https://evil.example/login"},
        follow_redirects=False,
    )
    assert resp.status_code == 403


async def test_post_with_malformed_origin_is_403(client):
    resp = await client.post(
        "/login",
        data={"password": PASSWORD},
        headers={"Origin": "http://[::1"},
        follow_redirects=False,
    )
    assert resp.status_code == 403


# ─── Headers ─────────────────────────────────────────────────────────────


def test_csp_directives_exact():
    assert build_dashboard_csp() == (
        "default-src 'self'; script-src 'self'; style-src 'self'; "
        "img-src 'self' data:; connect-src 'self'; font-src 'self'; "
        "object-src 'none'; base-uri 'none'; form-action 'self'; "
        "frame-ancestors 'none'"
    )
    flat = " ".join(src for srcs in DASHBOARD_CSP_DIRECTIVES.values() for src in srcs)
    assert "unsafe-inline" not in flat
    assert "unsafe-eval" not in flat
    assert "http" not in flat


def test_csp_admits_inline_style_hashes():
    csp = build_dashboard_csp(["a{}", "a{}"])
    assert csp.count("'sha256-") == 1
    assert "style-src 'self' 'sha256-" in csp


async def test_security_headers_on_html(client, auth):
    for resp in (
        await client.get("/login"),
        await client.get("/", headers=await _cookie(auth)),
    ):
        # A board page admits its one inline <style> by hash; nothing else.
        styles = re.findall(r"<style>(.*?)</style>", resp.text, re.DOTALL)
        assert resp.headers["Content-Security-Policy"] == build_dashboard_csp(styles)
        assert resp.headers["Cache-Control"] == "no-store"
        assert resp.headers["Referrer-Policy"] == "same-origin"
        assert resp.headers["X-Frame-Options"] == "DENY"
        assert resp.headers["Permissions-Policy"] == (
            "camera=(), microphone=(), geolocation=(), screen-wake-lock=(self)"
        )
        assert resp.headers["X-Content-Type-Options"] == "nosniff"
        assert resp.headers["Content-Type"].startswith("text/html")


async def test_redirects_carry_headers(client):
    resp = await client.get("/", follow_redirects=False)
    assert resp.headers["Content-Security-Policy"] == build_dashboard_csp()
    assert resp.headers["Referrer-Policy"] == "same-origin"


async def test_static_is_revalidated_by_etag(client):
    resp = await client.get("/static/dashboard.css")
    assert resp.headers["Cache-Control"] == "no-cache"
    etag = resp.headers["ETag"]
    assert etag == RENDERER.static_asset("dashboard.css").etag
    again = await client.get("/static/dashboard.css", headers={"If-None-Match": etag})
    assert again.status_code == 304
    assert again.content == b""
    stale = await client.get(
        "/static/dashboard.css", headers={"If-None-Match": '"other"'}
    )
    assert stale.status_code == 200


async def test_static_unknown_is_404(client):
    assert (await client.get("/static/nope.css")).status_code == 404
    assert (await client.get("/static/")).status_code == 404


async def test_oversized_body_is_413(client):
    resp = await client.post(
        "/login",
        data={"password": "x" * 40_000},
        headers=_browser(client),
        follow_redirects=False,
    )
    assert resp.status_code == 413


async def test_the_servers_own_errors_carry_the_page_headers(client):
    """A malformed request never reaches the app, its answer still has what
    every other dashboard error has."""
    got = await raw_exchange(
        client, b"GET / HTTP/1.1\r\nHost: localhost\r\nbroken\r\n\r\n", wait=1.0
    )
    assert got.startswith(b"HTTP/1.1 400 ")
    head = got.partition(b"\r\n\r\n")[0].decode().lower()
    assert "x-frame-options: deny" in head
    assert "x-content-type-options: nosniff" in head
    assert "cache-control: no-store" in head
    assert f"content-security-policy: {build_dashboard_csp()}".lower() in head


async def test_redirects_are_not_cacheable(client):
    resp = await client.get("/", follow_redirects=False)
    assert resp.headers["Cache-Control"] == "no-store"


# ─── Host allow-list (DNS rebinding) ─────────────────────────────────────


ALLOWED_HOSTS = [
    "127.0.0.1",
    "192.168.1.20:8100",
    "[::1]:8100",
    "[fe80::1]",
    "localhost",
    "localhost:8100",
    "homeassistant",
    "homeassistant:8100",
    "HomeAssistant.Local",
    "homeassistant.local:8100",
    "tablet.lan",
    "nas.home",
    "box.internal",
    "house.home.arpa",
    "house.home.arpa.",
    "my_nas.local",
]


@pytest.mark.parametrize("host", ALLOWED_HOSTS)
def test_host_allowed(host):
    assert host_allowed(host, frozenset()) is True


REFUSED_HOSTS = [
    "",
    "evil.com",
    "evil.com:8100",
    "local.evil.com",
    "evilhome.arpa",
    "evil.local.com",
    "[::1",
    "[nonsense]",
    "[::1]x",
    "[::1]:port",
    "[fe80::1%eth0]",
    "host:port",
    "a:b:c",
    ":8100",
    "evil.com.",
    # Arbitrary single-label names are no longer accepted …
    "intranet",
    "router:8100",
    # … which also refuses the decimal / hex single-label IPv4 forms.
    "2130706433",
    "0x7f000001",
]


@pytest.mark.parametrize("host", REFUSED_HOSTS)
def test_host_refused(host):
    assert host_allowed(host, frozenset()) is False


def test_host_local_machine_names():
    local = frozenset({"nas-box"})
    assert host_allowed("nas-box:8100", local) is True
    assert host_allowed("NAS-BOX", local) is True
    assert host_allowed("other-box", local) is False


def test_host_extra_allowed():
    extra = frozenset({"dash.example.com"})
    assert host_allowed("dash.example.com:8100", extra) is True
    assert host_allowed("DASH.example.com", extra) is True
    assert host_allowed("other.example.com", extra) is False


async def test_foreign_host_is_421(client):
    resp = await client.get(
        "/login", headers={"Host": "evil.com"}, follow_redirects=False
    )
    assert resp.status_code == 421
    assert resp.headers["Content-Type"].startswith("text/plain")
    resp = await client.post(
        "/login",
        data={"password": PASSWORD},
        headers={
            "Host": "evil.com",
            "Origin": "http://evil.com",
            "Referer": "http://evil.com/login",
        },
        follow_redirects=False,
    )
    assert resp.status_code == 421
    assert "Set-Cookie" not in resp.headers


@pytest.mark.parametrize("host", ["homeassistant.local:8100", "[::1]:8100", "10.0.0.5"])
async def test_local_hosts_are_served(client, host):
    resp = await client.get("/login", headers={"Host": host}, follow_redirects=False)
    assert resp.status_code == 200


async def test_static_head(client):
    resp = await client.head("/static/dashboard.css")
    assert resp.status_code == 200
    assert resp.headers["ETag"] == RENDERER.static_asset("dashboard.css").etag
    assert resp.headers["Content-Type"].startswith("text/css")
    assert resp.content == b""
    assert (await client.head("/static/nope.css")).status_code == 404


def _hosts_client(app_client, settings_service, auth, *hosts: str):
    app = build_dashboard_app(
        settings_service=settings_service,
        auth=auth,
        displays=DashboardDisplayService(settings_service, auth),
        renderer=RENDERER,
        household_name=_name,
        household_tz=_tz,
        household_theme=default_theme,
        snapshots=FakeDashboardService(),
        hosts=hosts,
    )
    return app_client(app, cookie_jar=False)


async def test_named_hosts(app_client, settings_service, auth):
    client = await _hosts_client(
        app_client, settings_service, auth, "Kitchen-Pi", "Dash.Example.com."
    )
    for host in ("kitchen-pi:8100", "homeassistant:8100", "dash.example.com:8100"):
        ok = await client.get("/healthz", headers={"Host": host})
        assert ok.status_code == 200, host
    for host in ("intranet", "other.example.com"):
        bad = await client.get("/healthz", headers={"Host": host})
        assert bad.status_code == 421, host


async def test_an_unusable_machine_name_does_not_stop_the_dashboard(
    app_client, settings_service, auth, caplog
):
    """``socket.gethostname()`` may be anything; no browser sends such a host."""
    client = await _hosts_client(app_client, settings_service, auth, "my box", "ok-box")
    assert "'my box' is not a usable host name" in caplog.text
    ok = await client.get("/healthz", headers={"Host": "ok-box"})
    assert ok.status_code == 200


@pytest.mark.parametrize("host", [*ALLOWED_HOSTS, *REFUSED_HOSTS])
async def test_the_admin_page_predicts_what_the_server_does(client, host):
    """:func:`host_allowed` (``url_host_allowed`` in the API) and the server's
    own check agree."""
    answer = await raw_exchange(
        client,
        f"GET /healthz HTTP/1.1\r\nHost: {host}\r\nConnection: close\r\n\r\n".encode(),
    )
    status = int(answer.split(b" ", 2)[1])
    assert status in ((200,) if host_allowed(host, frozenset()) else (400, 421))
