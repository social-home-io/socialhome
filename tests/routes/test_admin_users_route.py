"""Tests for POST /api/admin/users (standalone admin user creation)."""

from __future__ import annotations

from socialhome.app_keys import platform_adapter_key
from socialhome.platform.adapter import Capability
from tests.household_admins import add_spare_admin


def _auth(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


class _HaLikeAdapter:
    """Stand-in adapter that declares ``HA_PERSON_DIRECTORY`` so the
    ``/api/admin/users`` gate fires its 405 branch. The view returns
    before touching any other adapter attribute, so the rest of the
    Provider surface isn't needed.
    """

    capabilities = frozenset({Capability.HA_PERSON_DIRECTORY, Capability.PASSWORD_AUTH})


async def test_create_user_happy_path(client):
    r = await client.post(
        "/api/admin/users",
        headers=_auth(client._tok),
        json={"username": "alice", "password": "hunter22"},
    )
    assert r.status == 201, await r.text()
    body = await r.json()
    assert body["username"] == "alice"
    assert body["is_admin"] is False
    db = client._db
    pu = await db.fetchone(
        "SELECT * FROM platform_users WHERE username='alice'",
    )
    assert pu is not None
    user = await db.fetchone("SELECT * FROM users WHERE username='alice'")
    assert user is not None and user["is_admin"] == 0


async def test_create_user_with_is_admin_flag(client):
    r = await client.post(
        "/api/admin/users",
        headers=_auth(client._tok),
        json={"username": "alice", "password": "hunter22", "is_admin": True},
    )
    assert r.status == 201
    user = await client._db.fetchone(
        "SELECT * FROM users WHERE username='alice'",
    )
    assert user["is_admin"] == 1


async def test_create_user_login_round_trip(client):
    """The created user can sign in via /api/auth/token immediately."""
    await client.post(
        "/api/admin/users",
        headers=_auth(client._tok),
        json={"username": "alice", "password": "hunter22"},
    )
    r = await client.post(
        "/api/auth/token",
        json={"username": "alice", "password": "hunter22"},
    )
    assert r.status == 200, await r.text()
    body = await r.json()
    assert isinstance(body["token"], str) and len(body["token"]) > 20


async def test_create_user_duplicate_returns_409(client):
    await client.post(
        "/api/admin/users",
        headers=_auth(client._tok),
        json={"username": "alice", "password": "hunter22"},
    )
    r = await client.post(
        "/api/admin/users",
        headers=_auth(client._tok),
        json={"username": "alice", "password": "different"},
    )
    assert r.status == 409
    assert (await r.json())["error"]["code"] == "USERNAME_TAKEN"


async def test_create_user_short_password_422(client):
    r = await client.post(
        "/api/admin/users",
        headers=_auth(client._tok),
        json={"username": "alice", "password": "short"},
    )
    assert r.status == 422


async def test_create_user_missing_fields_422(client):
    r = await client.post(
        "/api/admin/users",
        headers=_auth(client._tok),
        json={"username": "alice"},
    )
    assert r.status == 422


async def test_create_user_non_admin_403(client):
    # Demote the test admin to a regular user.
    await add_spare_admin(client._db)
    await client._db.enqueue(
        "UPDATE users SET is_admin=0 WHERE username='admin'",
    )
    r = await client.post(
        "/api/admin/users",
        headers=_auth(client._tok),
        json={"username": "alice", "password": "hunter22"},
    )
    assert r.status == 403


async def test_create_user_405_when_directory_is_ha_person_registry(make_client):
    """Adapters that declare ``HA_PERSON_DIRECTORY`` route provisioning
    through ``/api/admin/ha-users/.../provision`` instead of this
    endpoint, so the view should refuse with 405 ``WRONG_MODE``.
    """
    client = await make_client({platform_adapter_key: _HaLikeAdapter()})
    r = await client.post(
        "/api/admin/users",
        headers=_auth(client._tok),
        json={"username": "alice", "password": "hunter22"},
    )
    assert r.status == 405
    assert (await r.json())["error"]["code"] == "WRONG_MODE"
