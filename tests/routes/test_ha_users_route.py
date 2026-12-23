"""Tests for /api/admin/ha-users + provision/deprovision admin routes."""

from __future__ import annotations

from dataclasses import replace

import pytest

from socialhome.app import create_app
from socialhome.app_keys import (
    config_key,
    platform_adapter_key,
)
from socialhome.app_keys import (
    db_key as _db_key,
)
from socialhome.auth import sha256_token_hash
from socialhome.config import Config
from socialhome.crypto import derive_user_id
from socialhome.platform.adapter import ExternalUser
from tests.app_overrides import override_app_on_startup
from tests.http_harness import AsyncTestClient


def _auth(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


class _FakeHaAdapter:
    """Minimal stub exposing the HA-specific interface the route needs."""

    def __init__(self, users):
        self._users = {u.username: u for u in users}
        self.passwords: dict[str, str] = {}

    async def list_external_users(self):
        return list(self._users.values())

    async def get_external_user(self, username):
        return self._users.get(username)

    async def set_local_password(
        self,
        username: str,
        password: str,
        *,
        display_name: str | None = None,
        is_admin: bool = False,
    ) -> None:
        self.passwords[username] = password


@pytest.fixture
async def make_client(tmp_dir):
    """Client factory. ``ha_users`` starts the app with a fake HA adapter
    exposing those users and ``config.mode`` flipped to ``mode`` so the
    route's mode gate opens — swapped in during startup, since a started
    app is frozen."""
    clients: list[AsyncTestClient] = []

    async def _make(ha_users=None, *, mode: str = "ha") -> AsyncTestClient:
        cfg = Config(
            data_dir=str(tmp_dir),
            db_path=str(tmp_dir / "test.db"),
            media_path=str(tmp_dir / "media"),
            mode="standalone",
            log_level="WARNING",
            db_write_batch_timeout_ms=10,
        )
        app = create_app(cfg)
        if ha_users is not None:
            override_app_on_startup(
                app,
                lambda started: {
                    platform_adapter_key: _FakeHaAdapter(ha_users),
                    config_key: replace(started[config_key], mode=mode),
                },
            )
        tc = AsyncTestClient(app)
        clients.append(tc)  # before start(): a failed start still closes
        await tc.start()
        return await _seed(app, tc)

    yield _make
    for tc in clients:
        await tc.close()


@pytest.fixture
async def client(make_client):
    return await make_client()


async def _seed(app, tc: AsyncTestClient) -> AsyncTestClient:
    db = app[_db_key]
    row = await db.fetchone(
        "SELECT identity_public_key FROM instance_identity WHERE id='self'",
    )
    pk = bytes.fromhex(row["identity_public_key"])

    class _KP:
        public_key = pk

    admin_uid = derive_user_id(_KP.public_key, "pascal")
    bob_uid = derive_user_id(_KP.public_key, "bob")
    await db.enqueue(
        "INSERT INTO users(username, user_id, display_name, is_admin,"
        " source) VALUES(?,?,?,1,'ha')",
        ("pascal", admin_uid, "Pascal"),
    )
    await db.enqueue(
        "INSERT INTO users(username, user_id, display_name, is_admin) VALUES(?,?,?,0)",
        ("bob", bob_uid, "Bob"),
    )
    await db.enqueue(
        "INSERT INTO api_tokens(token_id, user_id, label, token_hash) VALUES(?,?,?,?)",
        ("tid-admin", admin_uid, "t", sha256_token_hash("admin-token")),
    )
    await db.enqueue(
        "INSERT INTO api_tokens(token_id, user_id, label, token_hash) VALUES(?,?,?,?)",
        ("tid-bob", bob_uid, "t", sha256_token_hash("bob-token")),
    )
    tc._admin_token = "admin-token"
    tc._bob_token = "bob-token"
    return tc


# ── Happy-path tests ─────────────────────────────────────────────────


async def test_list_ha_users_includes_synced_flag(make_client):
    client = await make_client(
        [
            ExternalUser("pascal", "Pascal", None, is_admin=True),
            ExternalUser("kid", "Little Pascal", None, is_admin=False),
        ]
    )
    resp = await client.get(
        "/api/admin/ha-users",
        headers=_auth(client._admin_token),
    )
    assert resp.status_code == 200
    body = resp.json()
    # Two HA users returned, pascal is already provisioned (source=ha), kid isn't.
    by_name = {u["username"]: u for u in body}
    assert by_name["pascal"]["synced"] is True
    assert by_name["kid"]["synced"] is False


async def test_provision_ha_user_creates_row(make_client):
    client = await make_client(
        [
            ExternalUser("kid", "Little Pascal", None, is_admin=False),
        ]
    )
    resp = await client.post(
        "/api/admin/ha-users/kid/provision",
        headers=_auth(client._admin_token),
        json={"password": "kid-secret-pw"},
    )
    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert body["username"] == "kid"
    assert body["synced"] is True
    # The adapter's set_local_password was called — kid can now log
    # in via /api/auth/token.
    adapter = client.server.app[platform_adapter_key]
    assert adapter.passwords["kid"] == "kid-secret-pw"
    # List again — kid is now synced.
    listing = (
        await client.get(
            "/api/admin/ha-users",
            headers=_auth(client._admin_token),
        )
    ).json()
    kid = next(u for u in listing if u["username"] == "kid")
    assert kid["synced"] is True


async def test_provision_ha_user_requires_password_in_ha_mode(make_client):
    client = await make_client(
        [ExternalUser("kid", "Little Pascal", None, is_admin=False)]
    )
    resp = await client.post(
        "/api/admin/ha-users/kid/provision",
        headers=_auth(client._admin_token),
    )
    assert resp.status_code == 422


async def test_provision_ha_user_rejects_password_in_haos_mode(make_client):
    client = await make_client(
        [ExternalUser("kid", "Little Pascal", None, is_admin=False)], mode="haos"
    )
    resp = await client.post(
        "/api/admin/ha-users/kid/provision",
        headers=_auth(client._admin_token),
        json={"password": "should-not-be-allowed"},
    )
    assert resp.status_code == 422


async def test_provision_ha_user_in_haos_mode_no_password(make_client):
    """haos: provisioning with no password works; ingress is the auth path."""
    client = await make_client(
        [ExternalUser("kid", "Little Pascal", None, is_admin=False)], mode="haos"
    )
    resp = await client.post(
        "/api/admin/ha-users/kid/provision",
        headers=_auth(client._admin_token),
    )
    assert resp.status_code == 201, resp.text
    adapter = client.server.app[platform_adapter_key]
    # No set_local_password call — Ingress signs the user in.
    assert "kid" not in adapter.passwords


async def test_provision_unknown_ha_user_404(make_client):
    client = await make_client([])
    resp = await client.post(
        "/api/admin/ha-users/ghost/provision",
        headers=_auth(client._admin_token),
        json={"password": "anything"},
    )
    assert resp.status_code == 404


async def test_deprovision_ha_user(make_client):
    client = await make_client(
        [
            ExternalUser("kid", "Little Pascal", None, is_admin=False),
        ]
    )
    await client.post(
        "/api/admin/ha-users/kid/provision",
        headers=_auth(client._admin_token),
        json={"password": "kid-pw"},
    )
    resp = await client.delete(
        "/api/admin/ha-users/kid/provision",
        headers=_auth(client._admin_token),
    )
    assert resp.status_code == 200
    # Re-listing: kid is back to synced=False.
    listing = (
        await client.get(
            "/api/admin/ha-users",
            headers=_auth(client._admin_token),
        )
    ).json()
    kid = next(u for u in listing if u["username"] == "kid")
    assert kid["synced"] is False


async def test_forbidden_for_non_admin(make_client):
    client = await make_client(
        [
            ExternalUser("kid", "Little Pascal", None, is_admin=False),
        ]
    )
    resp = await client.get(
        "/api/admin/ha-users",
        headers=_auth(client._bob_token),
    )
    assert resp.status_code == 403


async def test_501_in_standalone_mode(client):
    # The default adapter in the standalone fixture has no
    # list_external_users — the route should 501 out.
    resp = await client.get(
        "/api/admin/ha-users",
        headers=_auth(client._admin_token),
    )
    assert resp.status_code == 501


async def test_deprovision_unknown_user_is_a_404_that_echoes_nothing(make_client):
    """The 404 carries the fixed detail, never the username back."""
    client = await make_client([])
    resp = await client.delete(
        "/api/admin/ha-users/ghost/provision",
        headers=_auth(client._admin_token),
    )
    assert resp.status_code == 404
    assert resp.json()["error"] == {
        "code": "NOT_FOUND",
        "detail": "Resource not found.",
    }


async def test_the_last_usable_admin_cannot_be_deprovisioned_409(make_client):
    """Fable 3: deprovisioning (effective at once) the household's last
    usable admin locked everyone out of the admin pages."""
    client = await make_client([])
    db = client.server.app[_db_key]
    await db.enqueue(
        "UPDATE users SET is_admin=0 WHERE is_admin=1 AND username <> 'pascal'"
    )
    resp = await client.delete(
        "/api/admin/ha-users/pascal/provision",
        headers=_auth(client._admin_token),
    )
    assert resp.status_code == 409
    assert resp.json()["error"]["code"] == "LAST_ADMIN"
    row = await db.fetchone("SELECT state FROM users WHERE username='pascal'")
    assert row["state"] == "active"


@pytest.mark.parametrize("body", ["[]", '"secret"', "null", "{"])
async def test_a_provision_body_that_is_no_object_reads_as_none(make_client, body):
    """Regression: a list or a string was a 500, broken JSON was not."""
    client = await make_client(
        [ExternalUser("kid", "Little Pascal", None, is_admin=False)]
    )
    resp = await client.post(
        "/api/admin/ha-users/kid/provision",
        content=body,
        headers=_auth(client._admin_token),
    )
    assert resp.status_code == 422, resp.text  # ha mode asks for a password
    assert client.server.app[platform_adapter_key].passwords == {}
