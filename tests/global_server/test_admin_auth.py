"""Tests for the GFS admin auth flow (login / session / brute-force)."""

from __future__ import annotations

import asyncio
import re
import threading
from dataclasses import replace
from urllib.parse import urlsplit

import pytest
from wirehawk import web

from socialhome.global_server import admin as admin_mod
from socialhome.global_server.admin import (
    ADMIN_AUTH,
    BRUTE_FORCE_MAX_ATTEMPTS,
    LOGIN_MAX_BODY_BYTES,
    SESSION_COOKIE,
    hash_password,
    verify_password,
)
from socialhome.global_server.app_keys import gfs_admin_repo_key
from socialhome.global_server.config import GfsConfig
from socialhome.global_server.server import create_gfs_app
from tests.http_harness import AsyncTestClient


def _test_config(tmp_dir):
    return GfsConfig(
        host="127.0.0.1",
        port=0,
        base_url="http://gfs.test",
        data_dir=str(tmp_dir),
        instance_id="gfs-test",
    )


@pytest.fixture
async def client(tmp_dir):
    app = create_gfs_app(_test_config(tmp_dir))
    async with AsyncTestClient(app) as tc:
        # Seed the admin password via the already-wired admin repo —
        # equivalent to `socialhome-global-server --set-password`.
        await app[gfs_admin_repo_key].set_config(
            "admin_password_hash",
            hash_password("test-pw-123"),
        )
        yield tc


async def test_hash_and_verify_password_roundtrip():
    h = hash_password("hello-world")
    assert verify_password("hello-world", h) is True
    assert verify_password("wrong", h) is False
    assert verify_password("", h) is False


async def test_login_without_password_set_returns_503(tmp_dir):
    app = create_gfs_app(_test_config(tmp_dir))
    async with AsyncTestClient(app) as tc:
        resp = await tc.post("/admin/login", json={"password": "x"})
        assert resp.status_code == 503


async def test_login_success_sets_session_cookie(client):
    resp = await client.post("/admin/login", json={"password": "test-pw-123"})
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "ok"
    assert SESSION_COOKIE in resp.cookies


async def test_login_wrong_password_returns_401(client):
    resp = await client.post("/admin/login", json={"password": "nope"})
    assert resp.status_code == 401


async def test_brute_force_lockout(client):
    for _ in range(BRUTE_FORCE_MAX_ATTEMPTS):
        await client.post("/admin/login", json={"password": "nope"})
    # Sixth attempt → 429.
    resp = await client.post("/admin/login", json={"password": "nope"})
    assert resp.status_code == 429
    assert "Retry-After" in resp.headers


async def test_brute_force_lockout_survives_a_rotating_forwarded_for(tmp_dir):
    """An internet-facing GFS (no trusted proxies) must not hand an attacker a
    fresh throttle bucket per request just because they rotate a header they
    control — that would make the 5-attempt lockout unlimited."""
    app = create_gfs_app(replace(_test_config(tmp_dir), trusted_proxies=()))
    async with AsyncTestClient(app) as tc:
        await app[gfs_admin_repo_key].set_config(
            "admin_password_hash",
            hash_password("test-pw-123"),
        )
        statuses = []
        for i in range(BRUTE_FORCE_MAX_ATTEMPTS + 1):
            resp = await tc.post(
                "/admin/login",
                json={"password": "nope"},
                headers={"X-Forwarded-For": f"203.0.113.{i}"},
            )
            statuses.append(resp.status_code)
        assert statuses[:BRUTE_FORCE_MAX_ATTEMPTS] == [401] * BRUTE_FORCE_MAX_ATTEMPTS
        assert statuses[-1] == 429


async def test_brute_force_buckets_per_client_behind_a_trusted_proxy(client):
    """The loopback TestServer peer is trusted by default, so each distinct
    LAST entry is its own bucket — a real reverse-proxy deployment still locks
    out one attacker without locking out everyone behind the proxy."""
    for _ in range(BRUTE_FORCE_MAX_ATTEMPTS):
        resp = await client.post(
            "/admin/login",
            json={"password": "nope"},
            headers={"X-Forwarded-For": "198.51.100.7"},
        )
        assert resp.status_code == 401
    resp = await client.post(
        "/admin/login",
        json={"password": "nope"},
        headers={"X-Forwarded-For": "198.51.100.7"},
    )
    assert resp.status_code == 429
    # A client-supplied prefix does not buy a fresh bucket — the proxy's
    # appended last entry is what counts.
    resp = await client.post(
        "/admin/login",
        json={"password": "nope"},
        headers={"X-Forwarded-For": "1.1.1.1, 198.51.100.7"},
    )
    assert resp.status_code == 429
    # A different client behind the same proxy is unaffected.
    resp = await client.post(
        "/admin/login",
        json={"password": "nope"},
        headers={"X-Forwarded-For": "198.51.100.8"},
    )
    assert resp.status_code == 401


async def test_admin_api_requires_cookie(client):
    resp = await client.get("/admin/api/overview")
    assert resp.status_code == 401


@pytest.mark.security
async def test_every_admin_api_route_asks_for_the_session(client):
    """The routes registered outside the ``admin`` table are the login and
    the page that holds its form."""
    routes = [
        r
        for r in client.app.protection_report().routes
        if r.path.startswith(("/admin", "/cluster/admin"))
    ]
    assert {r.path for r in routes if r.auth is not ADMIN_AUTH} == {
        "/admin",
        "/admin/login",
        "/admin/logout",
        "/admin/static/{tail}",
    }
    checked = 0
    for r in routes:
        if r.auth is not ADMIN_AUTH:
            continue
        assert r.auth_policy is web.AuthPolicy.REQUIRED, r.path
        path = re.sub(r"\{[^{}]*\}", "x1", r.path)
        for method in ("GET", "POST", "PUT", "PATCH", "DELETE"):
            for cookie in (None, f"{SESSION_COOKIE}=made-up"):
                headers = {} if cookie is None else {"Cookie": cookie}
                resp = await client.request(method, path, headers=headers)
                assert resp.status_code == 401, (method, r.path)
                assert resp.json() == {"error": "unauthorized"}
                assert "WWW-Authenticate" not in resp.headers
        checked += 1
    assert checked > 10


@pytest.mark.security
async def test_an_expired_session_is_refused_and_forgotten(client):
    repo = client.app[gfs_admin_repo_key]
    await repo.create_session("old", expires_at=1)
    resp = await client.get(
        "/admin/api/overview", headers={"Cookie": f"{SESSION_COOKIE}=old"}
    )
    assert resp.status_code == 401
    assert await repo.get_session("old") is None


async def test_admin_api_accessible_after_login(client):
    ok = await client.post("/admin/login", json={"password": "test-pw-123"})
    assert ok.status_code == 200
    resp = await client.get("/admin/api/overview")
    assert resp.status_code == 200
    body = resp.json()
    assert "clients" in body
    assert "spaces" in body


async def test_logout_clears_cookie(client):
    await client.post("/admin/login", json={"password": "test-pw-123"})
    resp = await client.post("/admin/logout")
    assert resp.status_code == 200
    # Subsequent API call fails — cookie cleared.
    resp = await client.get("/admin/api/overview")
    assert resp.status_code == 401


# ── The login body: capped, and not read at all once locked out ─────────


async def test_login_body_over_4_kib_is_413(client):
    """``{"password": ...}`` needs no more than 4 KiB; a bigger body is
    refused before it is buffered."""
    resp = await client.post(
        "/admin/login", json={"password": "x" * LOGIN_MAX_BODY_BYTES}
    )
    assert resp.status_code == 413
    resp = await client.post("/admin/login", json={"password": "x" * 3000})
    assert resp.status_code == 401


async def test_a_locked_out_client_gets_429_before_sending_its_body(client):
    """The throttle is checked before the body is read: a request that
    announces a body and never sends it is still answered 429 at once."""
    for _ in range(BRUTE_FORCE_MAX_ATTEMPTS):
        resp = await client.post("/admin/login", json={"password": "nope"})
        assert resp.status_code == 401
    url = urlsplit(client.url("/"))
    reader, writer = await asyncio.open_connection(url.hostname, url.port)
    try:
        writer.write(
            b"POST /admin/login HTTP/1.1\r\nHost: gfs.test\r\n"
            b"Content-Type: application/json\r\nContent-Length: 1000\r\n\r\n"
        )
        await writer.drain()
        status_line = await asyncio.wait_for(reader.readline(), timeout=5)
    finally:
        writer.close()
    assert status_line.split()[1] == b"429"


async def test_parallel_guesses_do_not_get_past_the_lockout(client):
    """Guesses sent at once count one after the other, so no more passwords
    are checked than when they come in turn."""
    answers = await asyncio.gather(
        *(
            client.post("/admin/login", json={"password": f"guess-{i}"})
            for i in range(BRUTE_FORCE_MAX_ATTEMPTS * 4)
        )
    )
    statuses = [r.status_code for r in answers]
    assert statuses.count(401) == BRUTE_FORCE_MAX_ATTEMPTS
    assert statuses.count(429) == BRUTE_FORCE_MAX_ATTEMPTS * 3


async def test_right_passwords_do_not_use_up_attempts(client):
    for _ in range(BRUTE_FORCE_MAX_ATTEMPTS + 1):
        resp = await client.post("/admin/login", json={"password": "test-pw-123"})
        assert resp.status_code == 200


async def test_a_right_password_gives_back_only_its_own_attempt(client):
    for _ in range(BRUTE_FORCE_MAX_ATTEMPTS - 1):
        await client.post("/admin/login", json={"password": "nope"})
    for password, status in (("test-pw-123", 200), ("nope", 401), ("nope", 429)):
        resp = await client.post("/admin/login", json={"password": password})
        assert resp.status_code == status


async def test_the_server_answers_while_a_password_is_checked(client, monkeypatch):
    checking, done = threading.Event(), threading.Event()

    def slow(_password: str, _stored: str) -> bool:
        checking.set()
        return done.wait(10) and False

    monkeypatch.setattr(admin_mod, "verify_password", slow)
    login = asyncio.create_task(client.post("/admin/login", json={"password": "x"}))
    try:
        assert await asyncio.to_thread(checking.wait, 5)
        resp = await asyncio.wait_for(client.get("/healthz"), timeout=5)
        assert resp.status_code == 200
        assert not login.done()
    finally:
        done.set()
    assert (await login).status_code == 401
