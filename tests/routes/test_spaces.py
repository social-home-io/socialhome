"""Tests for space routes — /api/spaces/* endpoints."""

from __future__ import annotations

import io
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, patch

import aiohttp
import pytest
from aiohttp.test_utils import TestClient, TestServer
from PIL import Image

from socialhome.app import create_app
from socialhome.app_keys import db_key as _db_key
from socialhome.app_keys import (
    gfs_connection_service_key,
    notification_delivery_key,
    space_repo_key,
    space_service_key,
)
from socialhome.auth import sha256_token_hash
from socialhome.config import Config
from socialhome.crypto import derive_user_id
from socialhome.csp import MEDIA_CSP
from socialhome.domain.federation import GfsConnection
from socialhome.domain.space import (
    HostTooOldError,
    SpaceFeatureAccess,
    SpaceFeatures,
)
from socialhome.repositories.gfs_connection_repo import SqliteGfsConnectionRepo
from socialhome.routes.spaces import _features_from_body
from socialhome.services.gfs_connection_service import GfsConnectionService
from socialhome.services.space_service import SpaceService

#: The space icon "Home Assistant" as the SPA stores it in ``emoji``
#: (client/src/features/spaces/spaceGlyph.ts ``HA_SPACE_SYMBOL``).
HA_SPACE_SYMBOL = "\U0001f3e0\ufe0e"


def _auth(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


async def _seat_local_member(client, sid: str, user_token: str, user_uid: str) -> None:
    """Test helper: admin invites + the invitee accepts in one shot.

    The HTTP surface for adding a member now requires the invitee's
    consent (Pascal: "if I invite local member to space — they should
    receive a join request like all others"), so most existing tests
    that wanted bob seated immediately need to drive both legs. This
    helper keeps each test focused on its own assertion rather than
    re-stating the invite + accept dance every time.
    """
    r = await client.post(
        f"/api/spaces/{sid}/members",
        json={"user_id": user_uid},
        headers=_auth(client._admin_token),
    )
    body = await r.json()
    assert r.status == 202, f"invite failed: {body!r}"
    invitation_id = body["invitation_id"]
    r2 = await client.post(
        f"/api/local_invites/{invitation_id}/accept",
        json={},
        headers=_auth(user_token),
    )
    assert r2.status == 200, f"accept failed: {await r2.text()!r}"


@pytest.fixture
async def client(tmp_dir):
    """App client with admin (pascal) and regular user (bob)."""
    cfg = Config(
        data_dir=str(tmp_dir),
        db_path=str(tmp_dir / "test.db"),
        media_path=str(tmp_dir / "media"),
        mode="standalone",
        log_level="WARNING",
        db_write_batch_timeout_ms=10,
    )
    app = create_app(cfg)
    async with TestClient(TestServer(app)) as tc:
        db = app[_db_key]
        _row = await db.fetchone(
            "SELECT identity_public_key FROM instance_identity WHERE id='self'"
        )
        _pk = bytes.fromhex(_row["identity_public_key"])

        class _KP:
            public_key = _pk

        kp = _KP()
        uid = derive_user_id(kp.public_key, "pascal")
        await db.enqueue(
            "INSERT INTO users(username, user_id, display_name, is_admin) VALUES(?,?,?,1)",
            ("pascal", uid, "Pascal"),
        )
        raw_token = "test-token-raw"
        await db.enqueue(
            "INSERT INTO api_tokens(token_id, user_id, label, token_hash) VALUES(?,?,?,?)",
            ("tid-1", uid, "test", sha256_token_hash(raw_token)),
        )
        uid2 = derive_user_id(kp.public_key, "bob")
        await db.enqueue(
            "INSERT INTO users(username, user_id, display_name, is_admin) VALUES(?,?,?,0)",
            ("bob", uid2, "Bob"),
        )
        await db.enqueue(
            "INSERT INTO api_tokens(token_id, user_id, label, token_hash) VALUES(?,?,?,?)",
            ("tid-2", uid2, "test", sha256_token_hash("bob-token-raw")),
        )
        tc._admin_token = raw_token
        tc._admin_uid = uid
        tc._bob_token = "bob-token-raw"
        tc._bob_uid = uid2
        yield tc


async def test_create_space(client):
    """POST /api/spaces creates a space and returns 201."""
    resp = await client.post(
        "/api/spaces",
        json={"name": "Family", "emoji": "🏠"},
        headers=_auth(client._admin_token),
    )
    assert resp.status == 201
    body = await resp.json()
    assert body["name"] == "Family"
    assert "id" in body


async def test_created_space_has_feed_chat_and_calendar_only(client):
    """Owner decision 3: an API-created space starts with feed + chat +
    calendar; an owner turns the rest on with a features PATCH."""
    h = _auth(client._admin_token)
    r = await client.post("/api/spaces", json={"name": "Book club"}, headers=h)
    sid = (await r.json())["id"]
    feats = (await (await client.get(f"/api/spaces/{sid}", headers=h)).json())[
        "features"
    ]
    assert (feats["chat"], feats["calendar"]) == (True, True)
    off = ("todo", "pages", "gallery", "stickies", "bazaar", "location", "timetable")
    assert [feats[k] for k in off] == [False] * len(off)
    r = await client.patch(
        f"/api/spaces/{sid}",
        json={"features": {"todo": True, "gallery": True}},
        headers=h,
    )
    assert r.status == 200, await r.text()
    feats = (await (await client.get(f"/api/spaces/{sid}", headers=h)).json())[
        "features"
    ]
    assert (feats["todo"], feats["gallery"], feats["pages"], feats["chat"]) == (
        True,
        True,
        False,
        True,
    )


async def test_get_space(client):
    """GET /api/spaces/{id} returns the space details."""
    r = await client.post(
        "/api/spaces",
        json={"name": "GetMe"},
        headers=_auth(client._admin_token),
    )
    sid = (await r.json())["id"]
    resp = await client.get(
        f"/api/spaces/{sid}",
        headers=_auth(client._admin_token),
    )
    assert resp.status == 200
    body = await resp.json()
    assert body["name"] == "GetMe"


async def test_create_public_space_without_location(client):
    """A public space can be created without a location pin (201)."""
    resp = await client.post(
        "/api/spaces",
        json={"name": "No pin", "space_type": "public"},
        headers=_auth(client._admin_token),
    )
    assert resp.status == 201


async def test_create_space_with_category_and_min_age(client):
    """POST accepts ``category`` + ``min_age`` for a discoverable tier.

    GET /api/spaces/{id} does not expose ``min_age``, so the age gate is
    verified via the child-protection age-gate endpoint.
    """
    resp = await client.post(
        "/api/spaces",
        json={
            "name": "Gamers",
            "space_type": "global",
            "category": "gaming",
            "min_age": 13,
        },
        headers=_auth(client._admin_token),
    )
    assert resp.status == 201
    sid = (await resp.json())["id"]
    detail = await (
        await client.get(f"/api/spaces/{sid}", headers=_auth(client._admin_token))
    ).json()
    assert detail["category"] == "gaming"
    gate = await (
        await client.get(
            f"/api/cp/spaces/{sid}/age-gate", headers=_auth(client._admin_token)
        )
    ).json()
    assert gate["min_age"] == 13


async def test_patch_space_category(client):
    """PATCH /api/spaces/{id} accepts ``category`` and GET reflects it."""
    r = await client.post(
        "/api/spaces",
        json={"name": "Tunes", "space_type": "public"},
        headers=_auth(client._admin_token),
    )
    sid = (await r.json())["id"]
    resp = await client.patch(
        f"/api/spaces/{sid}",
        json={"category": "music_arts"},
        headers=_auth(client._admin_token),
    )
    assert resp.status == 200
    detail = await (
        await client.get(f"/api/spaces/{sid}", headers=_auth(client._admin_token))
    ).json()
    assert detail["category"] == "music_arts"


async def test_update_space(client):
    """PATCH /api/spaces/{id} updates the space name."""
    r = await client.post(
        "/api/spaces",
        json={"name": "Old Name"},
        headers=_auth(client._admin_token),
    )
    sid = (await r.json())["id"]
    resp = await client.patch(
        f"/api/spaces/{sid}",
        json={"name": "New Name"},
        headers=_auth(client._admin_token),
    )
    assert resp.status == 200
    assert (await resp.json())["name"] == "New Name"


async def test_patch_sets_retention_days(client):
    """PATCH /api/spaces/{id} accepts retention_days and persists it."""
    r = await client.post(
        "/api/spaces",
        json={"name": "RetentionSpace"},
        headers=_auth(client._admin_token),
    )
    sid = (await r.json())["id"]
    resp = await client.patch(
        f"/api/spaces/{sid}",
        json={"retention_days": 30},
        headers=_auth(client._admin_token),
    )
    assert resp.status == 200
    got = await client.get(
        f"/api/spaces/{sid}",
        headers=_auth(client._admin_token),
    )
    body = await got.json()
    assert body["retention_days"] == 30


async def test_patch_retention_days_zero_clears(client):
    """PATCH retention_days=0 clears the setting (coerced to null)."""
    r = await client.post(
        "/api/spaces",
        json={"name": "RetClear"},
        headers=_auth(client._admin_token),
    )
    sid = (await r.json())["id"]
    await client.patch(
        f"/api/spaces/{sid}",
        json={"retention_days": 14},
        headers=_auth(client._admin_token),
    )
    resp = await client.patch(
        f"/api/spaces/{sid}",
        json={"retention_days": 0},
        headers=_auth(client._admin_token),
    )
    assert resp.status == 200
    got = await client.get(
        f"/api/spaces/{sid}",
        headers=_auth(client._admin_token),
    )
    assert (await got.json())["retention_days"] is None


async def test_patch_sets_retention_exempt_types(client):
    """PATCH retention_exempt_types is persisted and echoed on GET."""
    r = await client.post(
        "/api/spaces",
        json={"name": "ExemptSpace"},
        headers=_auth(client._admin_token),
    )
    sid = (await r.json())["id"]
    resp = await client.patch(
        f"/api/spaces/{sid}",
        json={"retention_exempt_types": ["poll", "event"]},
        headers=_auth(client._admin_token),
    )
    assert resp.status == 200
    got = await client.get(
        f"/api/spaces/{sid}",
        headers=_auth(client._admin_token),
    )
    body = await got.json()
    assert body["retention_exempt_types"] == ["event", "poll"]


async def test_patch_rejects_a_malformed_retention_exempt_type(client):
    """A value that can't be a post type's name is a 422, and nothing is
    stored. (A well-formed unknown name is kept — delete less.)"""
    r = await client.post(
        "/api/spaces",
        json={"name": "ExemptSpace"},
        headers=_auth(client._admin_token),
    )
    sid = (await r.json())["id"]
    resp = await client.patch(
        f"/api/spaces/{sid}",
        json={"retention_exempt_types": ["poll", "Not A Type!"]},
        headers=_auth(client._admin_token),
    )
    assert resp.status == 422
    got = await client.get(
        f"/api/spaces/{sid}",
        headers=_auth(client._admin_token),
    )
    assert (await got.json())["retention_exempt_types"] == []


async def test_get_includes_retention_fields(client):
    """Fresh spaces report null retention_days + empty exempt list."""
    r = await client.post(
        "/api/spaces",
        json={"name": "FreshSpace"},
        headers=_auth(client._admin_token),
    )
    sid = (await r.json())["id"]
    got = await client.get(
        f"/api/spaces/{sid}",
        headers=_auth(client._admin_token),
    )
    body = await got.json()
    assert body["retention_days"] is None
    assert body["retention_exempt_types"] == []


async def test_patch_sets_delegated_admin_authority(client):
    """PATCH features.delegated_admin_authority=true persists and is echoed
    back on GET.

    Regression: the toggle round-tripped 200 OK but _features_from_body
    dropped the key, so the owner-offline delegation opt-in never flipped and
    the whole epic was unreachable via the real API.
    """
    r = await client.post(
        "/api/spaces",
        json={"name": "DelegSpace"},
        headers=_auth(client._admin_token),
    )
    sid = (await r.json())["id"]
    # Fresh space defaults the flag OFF.
    got0 = await client.get(
        f"/api/spaces/{sid}",
        headers=_auth(client._admin_token),
    )
    assert (await got0.json())["features"]["delegated_admin_authority"] is False

    resp = await client.patch(
        f"/api/spaces/{sid}",
        json={"features": {"delegated_admin_authority": True}},
        headers=_auth(client._admin_token),
    )
    assert resp.status == 200
    got = await client.get(
        f"/api/spaces/{sid}",
        headers=_auth(client._admin_token),
    )
    body = await got.json()
    assert body["features"]["delegated_admin_authority"] is True


async def _promote_bob_to_admin(client, sid: str) -> None:
    """Seat bob on *sid* and promote him to space ADMIN (not owner)."""
    await _seat_local_member(client, sid, client._bob_token, client._bob_uid)
    r = await client.patch(
        f"/api/spaces/{sid}/members/{client._bob_uid}",
        json={"role": "admin"},
        headers=_auth(client._admin_token),
    )
    assert r.status == 200, await r.text()


async def test_partial_features_patch_leaves_allow_subscribers_alone(client):
    """F3: a PATCH body carrying only SOME feature keys must merge onto the
    space's current features, not onto the class defaults.

    Before the fix, ``{"features": {"bazaar": false}}`` silently turned
    ``allow_subscribers`` back OFF — withdrawing the space's public readability
    (and purging its connection-server seats) on an edit that never mentioned it.
    """
    r = await client.post(
        "/api/spaces",
        json={"name": "Partial", "space_type": "global"},
        headers=_auth(client._admin_token),
    )
    sid = (await r.json())["id"]
    r = await client.patch(
        f"/api/spaces/{sid}",
        json={"features": {"allow_subscribers": True}},
        headers=_auth(client._admin_token),
    )
    assert r.status == 200, await r.text()

    r = await client.patch(
        f"/api/spaces/{sid}",
        json={"features": {"bazaar": False}},
        headers=_auth(client._admin_token),
    )
    assert r.status == 200, await r.text()
    body = await (
        await client.get(f"/api/spaces/{sid}", headers=_auth(client._admin_token))
    ).json()
    assert body["features"]["allow_subscribers"] is True
    assert body["features"]["bazaar"] is False


async def test_partial_features_patch_by_an_admin_is_not_an_owner_gate(client):
    """F3: a non-owner ADMIN editing an unrelated feature must not trip the
    owner-only ``allow_subscribers`` gate — before the fix the missing key read
    as the class default, so the gate saw a change the admin never made."""
    r = await client.post(
        "/api/spaces",
        json={"name": "AdminPartial", "space_type": "global"},
        headers=_auth(client._admin_token),
    )
    sid = (await r.json())["id"]
    r = await client.patch(
        f"/api/spaces/{sid}",
        json={"features": {"allow_subscribers": True}},
        headers=_auth(client._admin_token),
    )
    assert r.status == 200, await r.text()
    await _promote_bob_to_admin(client, sid)

    r = await client.patch(
        f"/api/spaces/{sid}",
        json={"features": {"bazaar": False}},
        headers=_auth(client._bob_token),
    )
    assert r.status == 200, await r.text()
    body = await (
        await client.get(f"/api/spaces/{sid}", headers=_auth(client._admin_token))
    ).json()
    assert body["features"]["allow_subscribers"] is True
    assert body["features"]["bazaar"] is False


async def test_explicit_allow_subscribers_false_still_turns_it_off_for_the_owner(
    client,
):
    """F3: merging onto the current features must not make the flag
    un-clearable — an EXPLICIT ``false`` from the owner still withdraws
    readability."""
    r = await client.post(
        "/api/spaces",
        json={"name": "OwnerOff", "space_type": "global"},
        headers=_auth(client._admin_token),
    )
    sid = (await r.json())["id"]
    r = await client.patch(
        f"/api/spaces/{sid}",
        json={"features": {"allow_subscribers": True}},
        headers=_auth(client._admin_token),
    )
    assert r.status == 200, await r.text()
    r = await client.patch(
        f"/api/spaces/{sid}",
        json={"features": {"allow_subscribers": False}},
        headers=_auth(client._admin_token),
    )
    assert r.status == 200, await r.text()
    body = await (
        await client.get(f"/api/spaces/{sid}", headers=_auth(client._admin_token))
    ).json()
    assert body["features"]["allow_subscribers"] is False


async def test_explicit_allow_subscribers_change_by_an_admin_is_still_forbidden(client):
    """F3: the owner-only gate still bites when the admin actually asks for the
    change — the merge narrows the gate to real edits, it does not remove it."""
    r = await client.post(
        "/api/spaces",
        json={"name": "AdminOff", "space_type": "global"},
        headers=_auth(client._admin_token),
    )
    sid = (await r.json())["id"]
    r = await client.patch(
        f"/api/spaces/{sid}",
        json={"features": {"allow_subscribers": True}},
        headers=_auth(client._admin_token),
    )
    assert r.status == 200, await r.text()
    await _promote_bob_to_admin(client, sid)

    r = await client.patch(
        f"/api/spaces/{sid}",
        json={"features": {"allow_subscribers": False}},
        headers=_auth(client._bob_token),
    )
    assert r.status == 403, await r.text()
    body = await (
        await client.get(f"/api/spaces/{sid}", headers=_auth(client._admin_token))
    ).json()
    assert body["features"]["allow_subscribers"] is True


# ── v_90: there is no GFS publish mode ───────────────────────────────────


async def test_the_space_has_no_gfs_publish_mode_and_ignores_one(client):
    """One mode, always anonymous: the features carry no publish mode, and a
    PATCH still naming one (an older SPA) changes nothing."""
    r = await client.post(
        "/api/spaces",
        json={"name": "OneMode", "space_type": "global"},
        headers=_auth(client._admin_token),
    )
    sid = (await r.json())["id"]
    body = await (
        await client.get(f"/api/spaces/{sid}", headers=_auth(client._admin_token))
    ).json()
    assert "gfs_publish_mode" not in body["features"]
    r = await client.patch(
        f"/api/spaces/{sid}",
        json={"features": {"gfs_publish_mode": "strict"}},
        headers=_auth(client._admin_token),
    )
    assert r.status == 200, await r.text()
    body = await (
        await client.get(f"/api/spaces/{sid}", headers=_auth(client._admin_token))
    ).json()
    assert "gfs_publish_mode" not in body["features"]


# ── private_gfs (owner-only) + invite link type ──────────────────────────


async def _private_space(client, name: str) -> str:
    r = await client.post(
        "/api/spaces",
        json={"name": name, "space_type": "private"},
        headers=_auth(client._admin_token),
    )
    return (await r.json())["id"]


async def _features(client, sid: str) -> dict:
    r = await client.get(f"/api/spaces/{sid}", headers=_auth(client._admin_token))
    return (await r.json())["features"]


async def test_private_gfs_defaults_off_and_the_owner_turns_it_on(client):
    sid = await _private_space(client, "PrivGfs")
    assert (await _features(client, sid))["private_gfs"] is False
    r = await client.patch(
        f"/api/spaces/{sid}",
        json={"features": {"private_gfs": True}},
        headers=_auth(client._admin_token),
    )
    assert r.status == 200, await r.text()
    assert (await _features(client, sid))["private_gfs"] is True


async def test_private_gfs_change_by_an_admin_is_forbidden(client):
    sid = await _private_space(client, "PrivGfsAdmin")
    await _promote_bob_to_admin(client, sid)
    r = await client.patch(
        f"/api/spaces/{sid}",
        json={"features": {"private_gfs": True}},
        headers=_auth(client._bob_token),
    )
    assert r.status == 403, await r.text()
    assert (await _features(client, sid))["private_gfs"] is False


async def test_a_non_boolean_private_gfs_is_a_422(client):
    sid = await _private_space(client, "PrivGfsBad")
    r = await client.patch(
        f"/api/spaces/{sid}",
        json={"features": {"private_gfs": "false"}},
        headers=_auth(client._admin_token),
    )
    assert r.status == 422, await r.text()
    assert (await _features(client, sid))["private_gfs"] is False


async def test_turning_private_gfs_off_with_link_joined_members_is_a_409(client):
    sid = await _private_space(client, "PrivGfsStranded")
    r = await client.patch(
        f"/api/spaces/{sid}",
        json={"features": {"private_gfs": True}},
        headers=_auth(client._admin_token),
    )
    assert r.status == 200, await r.text()
    db = client.app[_db_key]
    await db.enqueue(
        "INSERT INTO remote_instances(id, display_name, remote_identity_pk,"
        " key_self_to_remote, key_remote_to_self, remote_inbox_url,"
        " local_inbox_id, source) VALUES('link-hh', 'Erin home', 'pk', 'k1',"
        " 'k2', '', 'inbox-link-hh', 'space_session')"
    )
    await db.enqueue(
        "INSERT INTO space_remote_members(space_id, instance_id, user_id,"
        " display_name) VALUES(?, 'link-hh', 'u-erin', 'Erin')",
        (sid,),
    )
    r = await client.patch(
        f"/api/spaces/{sid}",
        json={"features": {"private_gfs": False}},
        headers=_auth(client._admin_token),
    )
    assert r.status == 409, await r.text()
    body = await r.json()
    assert body["error"]["code"] == "PRIVATE_GFS_LINK_MEMBERS"
    assert body["error"]["households"] == [
        {
            "instance_id": "link-hh",
            "display_name": "Erin home",
            "members": [{"user_id": "u-erin", "display_name": "Erin"}],
        }
    ]
    assert (await _features(client, sid))["private_gfs"] is True


async def test_a_global_space_with_gfs_only_households_cannot_become_public(client):
    """v_97 — a public space has no GFS path: households that reach a
    global space only through a GFS would be stranded."""
    r = await client.post(
        "/api/spaces",
        json={"name": "GlobalGfs", "space_type": "global"},
        headers=_auth(client._admin_token),
    )
    sid = (await r.json())["id"]
    db = client.app[_db_key]
    await db.enqueue(
        "INSERT INTO remote_instances(id, display_name, remote_identity_pk,"
        " key_self_to_remote, key_remote_to_self, remote_inbox_url,"
        " local_inbox_id, source) VALUES('gfs-hh', 'Finn home', 'pk', 'k1',"
        " 'k2', '', 'inbox-gfs-hh', 'space_session')"
    )
    await db.enqueue(
        "INSERT INTO space_remote_members(space_id, instance_id, user_id,"
        " display_name) VALUES(?, 'gfs-hh', 'u-finn', 'Finn')",
        (sid,),
    )
    # A tier change is proposed (multi-admin approval); the owner alone
    # enacts it at once — and is refused.
    r = await client.post(
        f"/api/spaces/{sid}/proposals",
        json={"action": "set_public_tier", "space_type": "public"},
        headers=_auth(client._admin_token),
    )
    assert r.status == 409, await r.text()
    body = await r.json()
    assert body["error"]["code"] == "GLOBAL_GFS_MEMBERS"
    assert body["error"]["households"][0]["instance_id"] == "gfs-hh"
    r = await client.get(f"/api/spaces/{sid}", headers=_auth(client._admin_token))
    assert (await r.json())["space_type"] == "global"


async def test_invite_link_type_on_a_private_space(client):
    sid = await _private_space(client, "PrivLinks")
    # Off: the default is internal, and a gfs link is a 409.
    r = await client.post(
        f"/api/spaces/{sid}/invite-tokens",
        json={},
        headers=_auth(client._admin_token),
    )
    assert r.status == 201, await r.text()
    assert (await r.json())["via"] == "internal"
    r = await client.post(
        f"/api/spaces/{sid}/invite-tokens",
        json={"via": "gfs"},
        headers=_auth(client._admin_token),
    )
    assert r.status == 409, await r.text()
    assert (await r.json())["error"]["code"] == "PRIVATE_GFS_OFF"
    # On: the default is gfs; internal stays available.
    await client.patch(
        f"/api/spaces/{sid}",
        json={"features": {"private_gfs": True}},
        headers=_auth(client._admin_token),
    )
    r = await client.post(
        f"/api/spaces/{sid}/invite-tokens",
        json={},
        headers=_auth(client._admin_token),
    )
    assert (await r.json())["via"] == "gfs"
    r = await client.post(
        f"/api/spaces/{sid}/invite-tokens",
        json={"via": "internal"},
        headers=_auth(client._admin_token),
    )
    assert (await r.json())["via"] == "internal"
    r = await client.get(
        f"/api/spaces/{sid}/invite-tokens", headers=_auth(client._admin_token)
    )
    vias = sorted(t["via"] for t in (await r.json())["tokens"])
    assert vias == ["gfs", "internal", "internal"]


@pytest.mark.parametrize(
    "body",
    [{"via": "relay"}, {"via": 1}, {"via": "internal", "publish_to_gfs": "g1"}],
)
async def test_a_bad_invite_link_type_is_a_422(client, body):
    sid = await _private_space(client, "PrivLinksBad")
    r = await client.post(
        f"/api/spaces/{sid}/invite-tokens",
        json=body,
        headers=_auth(client._admin_token),
    )
    assert r.status == 422, await r.text()


async def test_the_space_detail_says_whether_a_private_channel_is_in_use(client):
    """v_51 — the SPA shows the publish-mode choice on a private space only
    once it reaches link-joined members over an opaque channel."""
    from socialhome.app_keys import space_repo_key

    r = await client.post(
        "/api/spaces",
        json={"name": "Private link space", "space_type": "private"},
        headers=_auth(client._admin_token),
    )
    sid = (await r.json())["id"]
    body = await (
        await client.get(f"/api/spaces/{sid}", headers=_auth(client._admin_token))
    ).json()
    assert body["gfs_private_channel"] is False
    await client.app[space_repo_key].set_gfs_channel(sid, "e" * 32, "pk")
    body = await (
        await client.get(f"/api/spaces/{sid}", headers=_auth(client._admin_token))
    ).json()
    assert body["gfs_private_channel"] is True


def test_features_from_body_merges_onto_supplied_defaults():
    """Unit: with ``defaults`` given, an absent key takes the CURRENT space's
    value; a present key still wins (including an explicit ``False``)."""
    current = SpaceFeatures(allow_subscribers=True, bazaar=True, location=True)
    merged = _features_from_body({"bazaar": False}, defaults=current)
    assert merged.allow_subscribers is True
    assert merged.location is True
    assert merged.bazaar is False
    off = _features_from_body({"allow_subscribers": False}, defaults=current)
    assert off.allow_subscribers is False


def test_features_from_body_carries_delegated_admin_authority():
    """Unit: _features_from_body rehydrates delegated_admin_authority from the
    PATCH body (True when set, False when omitted)."""
    assert (
        _features_from_body(
            {"delegated_admin_authority": True}
        ).delegated_admin_authority
        is True
    )
    assert _features_from_body({}).delegated_admin_authority is False


def test_features_from_body_roundtrips_every_wire_field():
    """CI guard for the route parser: a full features wire dict (every field
    non-default) rehydrates with no field dropped.

    The SPA always PATCHes the full features dict, so this is the contract
    the parser must uphold — fails the moment ``_features_from_body`` drops a
    field from the wire shape.
    """
    f = SpaceFeatures(
        calendar=False,
        todo=False,
        location=True,
        location_mode="zone_only",
        stickies=False,
        pages=False,
        gallery=False,
        bazaar=False,
        posts_access=SpaceFeatureAccess.MODERATED,
        pages_access=SpaceFeatureAccess.ADMIN_ONLY,
        stickies_access=SpaceFeatureAccess.MODERATED,
        calendar_access=SpaceFeatureAccess.ADMIN_ONLY,
        tasks_access=SpaceFeatureAccess.MODERATED,
        allow_subscriber_comment=True,
        allow_subscriber_react=True,
        delegated_admin_authority=True,
        allowed_post_types=("image", "text"),
    )
    parsed = _features_from_body(f.to_wire_dict())
    for field_name in f.to_wire_dict():
        assert getattr(parsed, field_name) == getattr(f, field_name), (
            f"_features_from_body dropped feature field {field_name!r}"
        )
    assert parsed == f


async def test_create_space_accepts_retention_days(client):
    """POST /api/spaces with retention_days stores it."""
    r = await client.post(
        "/api/spaces",
        json={"name": "BornWithRetention", "retention_days": 7},
        headers=_auth(client._admin_token),
    )
    assert r.status == 201
    sid = (await r.json())["id"]
    got = await client.get(
        f"/api/spaces/{sid}",
        headers=_auth(client._admin_token),
    )
    assert (await got.json())["retention_days"] == 7


async def test_dissolve_space(client):
    """DELETE /api/spaces/{id} dissolves the space."""
    r = await client.post(
        "/api/spaces",
        json={"name": "Temp"},
        headers=_auth(client._admin_token),
    )
    sid = (await r.json())["id"]
    resp = await client.delete(
        f"/api/spaces/{sid}",
        headers=_auth(client._admin_token),
    )
    assert resp.status == 200


async def test_archive_and_unarchive_space(client):
    """POST /api/spaces/{id}/archive makes a space read-only (and visible
    via GET with archived=true); DELETE unarchives it."""
    r = await client.post(
        "/api/spaces", json={"name": "Arch"}, headers=_auth(client._admin_token)
    )
    sid = (await r.json())["id"]

    resp = await client.post(
        f"/api/spaces/{sid}/archive", headers=_auth(client._admin_token)
    )
    assert resp.status == 200
    assert (await resp.json())["archived"] is True

    # GET reflects the archived flag; the space is still readable.
    got = await client.get(f"/api/spaces/{sid}", headers=_auth(client._admin_token))
    assert got.status == 200
    assert (await got.json())["archived"] is True

    # Writing to the feed is rejected while archived.
    post = await client.post(
        f"/api/spaces/{sid}/posts",
        json={"type": "text", "content": "nope"},
        headers=_auth(client._admin_token),
    )
    assert post.status == 403

    # Unarchive restores read-write.
    resp = await client.delete(
        f"/api/spaces/{sid}/archive", headers=_auth(client._admin_token)
    )
    assert resp.status == 200
    assert (await resp.json())["archived"] is False
    post = await client.post(
        f"/api/spaces/{sid}/posts",
        json={"type": "text", "content": "ok"},
        headers=_auth(client._admin_token),
    )
    assert post.status in (200, 201)


async def test_space_serialisation_exposes_archived_reason(client):
    """The space detail + list responses surface ``archived_reason`` so the
    SPA can distinguish a normal reversible admin archive (``null``) from a
    remote-terminated read-only archive (``'dissolved'`` / ``'removed'``)."""
    from socialhome.app_keys import space_repo_key

    r = await client.post(
        "/api/spaces", json={"name": "Reasoned"}, headers=_auth(client._admin_token)
    )
    sid = (await r.json())["id"]

    # A normal active space reports archived_reason=None.
    got = await client.get(f"/api/spaces/{sid}", headers=_auth(client._admin_token))
    body = await got.json()
    assert "archived_reason" in body
    assert body["archived_reason"] is None

    lst = await client.get("/api/spaces", headers=_auth(client._admin_token))
    rows = await lst.json()
    row = next(s for s in rows if s["id"] == sid)
    assert "archived_reason" in row
    assert row["archived_reason"] is None

    # Archive it read-only with a 'dissolved' reason, as the inbound
    # SPACE_DISSOLVED handler does on a member's copy.
    repo = client.app[space_repo_key]
    await repo.set_archived(sid, True, reason="dissolved")

    got = await client.get(f"/api/spaces/{sid}", headers=_auth(client._admin_token))
    body = await got.json()
    assert body["archived"] is True
    assert body["archived_reason"] == "dissolved"

    lst = await client.get("/api/spaces", headers=_auth(client._admin_token))
    rows = await lst.json()
    row = next(s for s in rows if s["id"] == sid)
    assert row["archived_reason"] == "dissolved"


async def test_invite_and_accept_local_member(client):
    """``POST /api/spaces/{id}/members`` now creates a pending
    invitation; the invitee accepts via
    ``POST /api/local_invites/{id}/accept`` before they're seated.

    Pascal: "if I invite local member to space — they should receive
    a join request like all others". Before this change the admin's
    POST seated the user immediately; now the user-side acceptance is
    required for parity with the §D1b cross-household flow.
    """
    r = await client.post(
        "/api/spaces",
        json={"name": "InviteSpace"},
        headers=_auth(client._admin_token),
    )
    sid = (await r.json())["id"]
    # Admin invites bob — response is 202 + pending invitation id.
    r2 = await client.post(
        f"/api/spaces/{sid}/members",
        json={"user_id": client._bob_uid},
        headers=_auth(client._admin_token),
    )
    assert r2.status == 202
    body = await r2.json()
    assert body["status"] == "pending"
    invitation_id = body["invitation_id"]
    # Member list still shows only the admin (owner); bob isn't
    # seated yet.
    resp = await client.get(
        f"/api/spaces/{sid}/members",
        headers=_auth(client._admin_token),
    )
    members = await resp.json()
    assert len(members) == 1
    # Bob's inbox surfaces the pending invite.
    r3 = await client.get(
        "/api/local_invites",
        headers=_auth(client._bob_token),
    )
    invites = await r3.json()
    assert any(i["invitation_id"] == invitation_id for i in invites)
    # Bob accepts.
    r4 = await client.post(
        f"/api/local_invites/{invitation_id}/accept",
        json={},
        headers=_auth(client._bob_token),
    )
    assert r4.status == 200
    # Now the member list contains both.
    resp = await client.get(
        f"/api/spaces/{sid}/members",
        headers=_auth(client._admin_token),
    )
    members = await resp.json()
    assert len(members) == 2
    user_ids = {m["user_id"] for m in members}
    assert client._bob_uid in user_ids
    # Online-status + location-share fields still ride on every row.
    for member in members:
        assert "is_online" in member
        assert "is_idle" in member
        assert "last_seen_at" in member
        assert "location_share_enabled" in member
        assert isinstance(member["location_share_enabled"], bool)


async def test_decline_local_invite(client):
    """Bob can decline — no seat, invite marked declined."""
    r = await client.post(
        "/api/spaces",
        json={"name": "DeclineSpace"},
        headers=_auth(client._admin_token),
    )
    sid = (await r.json())["id"]
    r2 = await client.post(
        f"/api/spaces/{sid}/members",
        json={"user_id": client._bob_uid},
        headers=_auth(client._admin_token),
    )
    invitation_id = (await r2.json())["invitation_id"]
    r3 = await client.post(
        f"/api/local_invites/{invitation_id}/decline",
        json={},
        headers=_auth(client._bob_token),
    )
    assert r3.status == 204
    # Bob's pending list is empty.
    r4 = await client.get(
        "/api/local_invites",
        headers=_auth(client._bob_token),
    )
    invites = await r4.json()
    assert not any(i["invitation_id"] == invitation_id for i in invites)


async def test_local_invite_accept_rejects_other_user(client):
    """An invite for bob cannot be accepted by the admin (or anyone
    else). Defence-in-depth — the route only surfaces a user's own
    invites, but a hostile API call shouldn't seat the wrong user."""
    r = await client.post(
        "/api/spaces",
        json={"name": "GuardSpace"},
        headers=_auth(client._admin_token),
    )
    sid = (await r.json())["id"]
    r2 = await client.post(
        f"/api/spaces/{sid}/members",
        json={"user_id": client._bob_uid},
        headers=_auth(client._admin_token),
    )
    invitation_id = (await r2.json())["invitation_id"]
    # Admin tries to "accept on bob's behalf" — refuse.
    r3 = await client.post(
        f"/api/local_invites/{invitation_id}/accept",
        json={},
        headers=_auth(client._admin_token),
    )
    assert r3.status == 403


async def test_list_members_includes_federated_remote_members(client):
    """§D1b — a peer who joined via the cross-household invite flow is
    seated in ``space_remote_members`` on the inviter's instance, not
    ``space_members``. ``GET /api/spaces/{id}/members`` must surface
    both so the inviter actually sees the person they just invited.
    """
    app = client.app
    db = app[_db_key]
    r = await client.post(
        "/api/spaces",
        json={"name": "RemoteRoster"},
        headers=_auth(client._admin_token),
    )
    sid = (await r.json())["id"]
    # Drop in a remote_members row directly — the inbound federation
    # event handler that normally writes this is exercised in its own
    # tests; here we want to assert the route surface, not the inbound
    # pipeline.
    await db.enqueue(
        "INSERT INTO space_remote_members"
        "(space_id, instance_id, user_id, user_pk, display_name)"
        " VALUES(?,?,?,?,?)",
        (
            sid,
            "peer-instance-id",
            "uid-friend-of-pascal",
            "fake-public-key",
            "Anna (other household)",
        ),
    )
    resp = await client.get(
        f"/api/spaces/{sid}/members",
        headers=_auth(client._admin_token),
    )
    members = await resp.json()
    # 1 local (admin/owner) + 1 remote (the federated friend) = 2.
    assert len(members) == 2
    remote_rows = [m for m in members if m.get("instance_id")]
    assert len(remote_rows) == 1
    remote = remote_rows[0]
    assert remote["user_id"] == "uid-friend-of-pascal"
    assert remote["display_name"] == "Anna (other household)"
    assert remote["instance_id"] == "peer-instance-id"
    # Remote members can't be promoted; role pinned to member.
    assert remote["role"] == "member"
    # No local picture / presence / location-share to surface.
    assert remote["picture_url"] is None
    assert remote["is_online"] is False
    assert remote["location_share_enabled"] is False


async def test_space_members_names_every_admin_household(client):
    """What the owner is shown before turning "Let admins act for me" on
    comes from this list: every other household with an admin seat is a
    row with ``role: "admin"`` and its household ID (``instance_id``); the
    owner's own household carries none, and a removed admin is not listed.
    """
    db = client.app[_db_key]
    r = await client.post(
        "/api/spaces",
        json={"name": "ActForMe"},
        headers=_auth(client._admin_token),
    )
    sid = (await r.json())["id"]
    for instance_id, user_id, role, tombstoned in (
        ("peer-one", "uid-a1", "admin", 0),
        ("peer-one", "uid-a2", "admin", 0),
        ("peer-two", "uid-b1", "admin", 0),
        ("peer-two", "uid-b2", "member", 0),
        ("peer-gone", "uid-c1", "admin", 1),
    ):
        await db.enqueue(
            "INSERT INTO space_remote_members"
            "(space_id, instance_id, user_id, display_name, role, tombstoned)"
            " VALUES(?,?,?,?,?,?)",
            (sid, instance_id, user_id, user_id, role, tombstoned),
        )
    resp = await client.get(
        f"/api/spaces/{sid}/members", headers=_auth(client._admin_token)
    )
    assert resp.status == 200, await resp.text()
    members = await resp.json()
    admins = sorted(
        (m["instance_id"], m["user_id"])
        for m in members
        if m["role"] == "admin" and m.get("instance_id")
    )
    assert admins == [
        ("peer-one", "uid-a1"),
        ("peer-one", "uid-a2"),
        ("peer-two", "uid-b1"),
    ]
    own = [m for m in members if not m.get("instance_id")]
    assert [m["role"] for m in own] == ["owner"]


async def test_remote_member_display_name_prefers_fresh_users_table_row(client):
    """When the remote user renames themselves on their household, the
    USER_UPDATED federation event updates ``remote_users.display_name``
    on every paired peer. The members endpoint must prefer that fresh
    value over the §D1b accept-time snapshot in
    ``space_remote_members.display_name`` — otherwise the rendered
    roster freezes at the invite-accept name and a rename only
    propagates through a kick + re-invite cycle."""
    app = client.app
    db = app[_db_key]
    r = await client.post(
        "/api/spaces",
        json={"name": "RenameBackfill"},
        headers=_auth(client._admin_token),
    )
    sid = (await r.json())["id"]
    # Seed BOTH: the §D1b accept-time snapshot AND a newer entry in
    # remote_users (as USERS_SYNC / USER_UPDATED would populate).
    # remote_users.instance_id FKs to remote_instances; seed the peer
    # row first so the insert doesn't trip the constraint.
    await db.enqueue(
        "INSERT INTO remote_instances"
        "(id, display_name, remote_identity_pk, key_self_to_remote,"
        " key_remote_to_self, remote_inbox_url, local_inbox_id, status,"
        " source) VALUES(?,?,?,?,?,?,?,?,?)",
        (
            "peer-instance-id",
            "Peer",
            "00" * 32,
            "k1",
            "k2",
            "https://peer/wh",
            "wh-peer",
            "confirmed",
            "manual",
        ),
    )
    await db.enqueue(
        "INSERT INTO space_remote_members"
        "(space_id, instance_id, user_id, user_pk, display_name)"
        " VALUES(?,?,?,?,?)",
        (
            sid,
            "peer-instance-id",
            "uid-jacqueline",
            "fake-public-key",
            "Jacqueline (accept-time name)",
        ),
    )
    await db.enqueue(
        "INSERT INTO remote_users"
        "(user_id, instance_id, remote_username, display_name,"
        " synced_at, deprovisioned_at)"
        " VALUES(?,?,?,?, datetime('now'), NULL)",
        (
            "uid-jacqueline",
            "peer-instance-id",
            "jacqueline",
            "Jacqueline Williams",  # renamed since the invite
        ),
    )

    resp = await client.get(
        f"/api/spaces/{sid}/members",
        headers=_auth(client._admin_token),
    )
    members = await resp.json()
    remote = next(m for m in members if m.get("instance_id"))
    # The roster surfaces the fresh name, not the stale snapshot.
    assert remote["display_name"] == "Jacqueline Williams"


async def _seed_remote_member_with_picture(db, sid: str, picture_hash: str) -> None:
    # Pair-instance + remote_user row carrying the synced picture hash.
    await db.enqueue(
        "INSERT INTO remote_instances"
        "(id, display_name, remote_identity_pk, key_self_to_remote,"
        " key_remote_to_self, remote_inbox_url, local_inbox_id, status,"
        " source) VALUES(?,?,?,?,?,?,?,?,?)",
        (
            "peer-instance-id",
            "Peer",
            "00" * 32,
            "k1",
            "k2",
            "https://peer/wh",
            "wh-peer",
            "confirmed",
            "manual",
        ),
    )
    await db.enqueue(
        "INSERT INTO space_remote_members"
        "(space_id, instance_id, user_id, user_pk, display_name)"
        " VALUES(?,?,?,?,?)",
        (sid, "peer-instance-id", "uid-bob", "pk", "Bob"),
    )
    await db.enqueue(
        "INSERT INTO remote_users"
        "(user_id, instance_id, remote_username, display_name,"
        " picture_hash, synced_at, deprovisioned_at)"
        " VALUES(?,?,?,?,?, datetime('now'), NULL)",
        ("uid-bob", "peer-instance-id", "bob", "Bob", picture_hash),
    )


async def test_remote_member_surfaces_picture_url_when_users_sync_delivered_bytes(
    client,
):
    """``USERS_SYNC`` fans the remote user's WebP avatar bytes onto every
    paired peer; they land in the shared ``user_profile_pictures`` table
    keyed by ``user_id`` and the ``remote_users`` row picks up
    ``picture_hash``. The space member list MUST surface the resulting
    ``api/users/{user_id}/picture?v=<hash>`` URL so the SPA shows
    cross-household members with their actual avatar instead of just
    initials. Pascal's report was "all members have no profile
    pictures" — root cause was the route hardcoding ``picture_url:
    None`` on the remote row even when the bytes had arrived."""
    app = client.app
    db = app[_db_key]
    r = await client.post(
        "/api/spaces",
        json={"name": "RemoteAvatar"},
        headers=_auth(client._admin_token),
    )
    sid = (await r.json())["id"]
    await _seed_remote_member_with_picture(db, sid, "deadbeefdeadbeef")

    resp = await client.get(
        f"/api/spaces/{sid}/members",
        headers=_auth(client._admin_token),
    )
    members = await resp.json()
    remote = next(m for m in members if m.get("instance_id"))
    assert remote["picture_hash"] == "deadbeefdeadbeef"
    assert remote["picture_url"] is not None
    assert "api/users/uid-bob/picture" in remote["picture_url"]
    assert "v=deadbeef" in remote["picture_url"]


async def test_remote_member_picture_hash_is_url_encoded(client):
    """``picture_hash`` arrives over federation: a ``&`` in it must not
    smuggle an extra query parameter into the member's picture URL."""
    db = client.app[_db_key]
    r = await client.post(
        "/api/spaces",
        json={"name": "RemoteAvatarHash"},
        headers=_auth(client._admin_token),
    )
    sid = (await r.json())["id"]
    # Migration 0098's trigger refuses such a hash; drop it to model a
    # writer that slips past — the URL builder must still encode it.
    await db.enqueue("DROP TRIGGER remote_users_picture_hash_insert_check")
    await _seed_remote_member_with_picture(db, sid, "ab&sig=evil")
    resp = await client.get(
        f"/api/spaces/{sid}/members",
        headers=_auth(client._admin_token),
    )
    remote = next(m for m in await resp.json() if m.get("instance_id"))
    assert "v=ab%26sig%3Devil" in remote["picture_url"]
    assert remote["picture_url"].count("sig=") == 1


async def test_remote_member_surfaces_personal_alias(client):
    """``personal_aliases`` keys on (viewer, target_user_id) and the
    ``alias_service`` already accepts remote ``user_id``s. The roster
    route must include remote members in the bulk alias resolve and
    pass the value through to the rendered row — without this, the
    nickname Pascal sets via the friends list never surfaces in the
    space-member list."""
    app = client.app
    db = app[_db_key]
    r = await client.post(
        "/api/spaces",
        json={"name": "RemoteAlias"},
        headers=_auth(client._admin_token),
    )
    sid = (await r.json())["id"]
    await db.enqueue(
        "INSERT INTO remote_instances"
        "(id, display_name, remote_identity_pk, key_self_to_remote,"
        " key_remote_to_self, remote_inbox_url, local_inbox_id, status,"
        " source) VALUES(?,?,?,?,?,?,?,?,?)",
        (
            "peer-instance-id",
            "Peer",
            "00" * 32,
            "k1",
            "k2",
            "https://peer/wh",
            "wh-peer",
            "confirmed",
            "manual",
        ),
    )
    await db.enqueue(
        "INSERT INTO space_remote_members"
        "(space_id, instance_id, user_id, user_pk, display_name)"
        " VALUES(?,?,?,?,?)",
        (sid, "peer-instance-id", "uid-bob", "pk", "Bob"),
    )
    await db.enqueue(
        "INSERT INTO remote_users"
        "(user_id, instance_id, remote_username, display_name,"
        " synced_at, deprovisioned_at)"
        " VALUES(?,?,?,?, datetime('now'), NULL)",
        ("uid-bob", "peer-instance-id", "bob", "Bob"),
    )
    # Seed the alias as if the admin set it via PUT /api/aliases/users.
    await db.enqueue(
        "INSERT INTO user_aliases (viewer_user_id, target_user_id, alias)"
        " VALUES (?, ?, ?)",
        (client._admin_uid, "uid-bob", "Bob the Carpenter"),
    )

    resp = await client.get(
        f"/api/spaces/{sid}/members",
        headers=_auth(client._admin_token),
    )
    members = await resp.json()
    remote = next(m for m in members if m.get("instance_id"))
    assert remote["personal_alias"] == "Bob the Carpenter"


async def test_remote_member_falls_back_to_snapshot_when_users_table_missing(client):
    """When ``remote_users`` has no row for the user (the §D1b accept
    landed before USERS_SYNC, or the household never paired), the
    route falls back to the ``space_remote_members.display_name``
    snapshot rather than the raw ``user_id``."""
    app = client.app
    db = app[_db_key]
    r = await client.post(
        "/api/spaces",
        json={"name": "FallbackSnapshot"},
        headers=_auth(client._admin_token),
    )
    sid = (await r.json())["id"]
    await db.enqueue(
        "INSERT INTO space_remote_members"
        "(space_id, instance_id, user_id, display_name)"
        " VALUES(?,?,?,?)",
        (sid, "peer-x", "uid-no-remote-row", "Snapshot Name"),
    )
    # Deliberately NO remote_users row.
    resp = await client.get(
        f"/api/spaces/{sid}/members",
        headers=_auth(client._admin_token),
    )
    members = await resp.json()
    remote = next(m for m in members if m.get("instance_id"))
    assert remote["display_name"] == "Snapshot Name"


async def test_member_location_share_enabled_round_trips(client):
    """§23.8.8 — PATCHing /location-sharing flips the bit, and the
    next GET /members must surface that flip. Regression for the
    "map tab reset itself but notification settings still showed
    enabled" UX bug."""
    r = await client.post(
        "/api/spaces",
        json={"name": "LocShareRoundtrip"},
        headers=_auth(client._admin_token),
    )
    sid = (await r.json())["id"]
    # Admin's own member row — flip the opt-in.
    patch = await client.patch(
        f"/api/spaces/{sid}/members/me/location-sharing",
        json={"enabled": True},
        headers=_auth(client._admin_token),
    )
    assert patch.status == 200
    # Read it back via the list endpoint the SPA uses on cold load.
    resp = await client.get(
        f"/api/spaces/{sid}/members",
        headers=_auth(client._admin_token),
    )
    members = await resp.json()
    me = next(m for m in members if m["user_id"] == client._admin_uid)
    assert me["location_share_enabled"] is True


async def test_remove_member(client):
    """DELETE /api/spaces/{id}/members/{user_id} removes the member."""
    r = await client.post(
        "/api/spaces",
        json={"name": "RemoveMember"},
        headers=_auth(client._admin_token),
    )
    sid = (await r.json())["id"]
    await _seat_local_member(client, sid, client._bob_token, client._bob_uid)
    resp = await client.delete(
        f"/api/spaces/{sid}/members/{client._bob_uid}",
        headers=_auth(client._admin_token),
    )
    assert resp.status == 200


async def test_ban_member(client):
    """POST /api/spaces/{id}/ban bans a user from the space."""
    r = await client.post(
        "/api/spaces",
        json={"name": "BanSpace"},
        headers=_auth(client._admin_token),
    )
    sid = (await r.json())["id"]
    await _seat_local_member(client, sid, client._bob_token, client._bob_uid)
    resp = await client.post(
        f"/api/spaces/{sid}/ban",
        json={"user_id": client._bob_uid, "reason": "spam"},
        headers=_auth(client._admin_token),
    )
    assert resp.status == 200


async def test_create_invite_token(client):
    """POST /api/spaces/{id}/invite-tokens creates an invite token."""
    r = await client.post(
        "/api/spaces",
        json={"name": "InviteSpace"},
        headers=_auth(client._admin_token),
    )
    sid = (await r.json())["id"]
    resp = await client.post(
        f"/api/spaces/{sid}/invite-tokens",
        json={"uses": 1},
        headers=_auth(client._admin_token),
    )
    assert resp.status == 201
    body = await resp.json()
    assert "token" in body


async def test_create_invite_token_rejects_bad_ttl(client):
    """``ttl_seconds`` bounds the link's life; garbage is a 422, not a
    silently-immortal token."""
    r = await client.post(
        "/api/spaces",
        json={"name": "TtlSpace"},
        headers=_auth(client._admin_token),
    )
    sid = (await r.json())["id"]
    for bad in ("soon", -1):
        resp = await client.post(
            f"/api/spaces/{sid}/invite-tokens",
            json={"uses": 1, "ttl_seconds": bad},
            headers=_auth(client._admin_token),
        )
        assert resp.status == 422


async def test_create_invite_token_with_ttl_expires(client):
    """A token minted with a 1-second TTL is dead on arrival a moment
    later — proof the value reaches the DB row, not just the API."""
    import asyncio

    r = await client.post(
        "/api/spaces",
        json={"name": "TtlSpace2"},
        headers=_auth(client._admin_token),
    )
    sid = (await r.json())["id"]
    r2 = await client.post(
        f"/api/spaces/{sid}/invite-tokens",
        json={"uses": 1, "ttl_seconds": 1},
        headers=_auth(client._admin_token),
    )
    token = (await r2.json())["token"]
    await asyncio.sleep(1.5)
    resp = await client.post(
        "/api/spaces/join",
        json={"token": token},
        headers=_auth(client._bob_token),
    )
    assert resp.status >= 400


async def test_join_via_invite_token(client):
    """POST /api/spaces/join with a valid token adds the user as member."""
    r = await client.post(
        "/api/spaces",
        json={"name": "JoinSpace"},
        headers=_auth(client._admin_token),
    )
    sid = (await r.json())["id"]
    r2 = await client.post(
        f"/api/spaces/{sid}/invite-tokens",
        json={"uses": 1},
        headers=_auth(client._admin_token),
    )
    token = (await r2.json())["token"]
    resp = await client.post(
        "/api/spaces/join",
        json={"token": token},
        headers=_auth(client._bob_token),
    )
    assert resp.status == 200
    assert (await resp.json())["role"] == "member"


async def test_a_moderator_invite_link_mints_and_seats_a_moderator(client):
    """``role: "moderator"`` mints a link (owner or admin) whose redeem
    seats a moderator — no pending elevation."""
    r = await client.post(
        "/api/spaces",
        json={"name": "ModLinks"},
        headers=_auth(client._admin_token),
    )
    sid = (await r.json())["id"]
    r2 = await client.post(
        f"/api/spaces/{sid}/invite-tokens",
        json={"role": "moderator"},
        headers=_auth(client._admin_token),
    )
    assert r2.status == 201, await r2.text()
    link = await r2.json()
    assert link["role"] == "moderator"
    resp = await client.post(
        "/api/spaces/join",
        json={"token": link["token"]},
        headers=_auth(client._bob_token),
    )
    assert resp.status == 200, await resp.text()
    body = await resp.json()
    assert body["role"] == "moderator"
    assert "pending_role" not in body


async def test_a_member_household_mint_forwards_to_the_host(client):
    """On a stub the mint is forwarded to the host (v_52). A host this
    household cannot gate as v_52 is a 409 ``HOST_TOO_OLD`` naming the
    feature — never a link minted into our own table."""
    r = await client.post(
        "/api/spaces",
        json={"name": "ForwardedLinks"},
        headers=_auth(client._admin_token),
    )
    sid = (await r.json())["id"]
    ok = await client.post(
        f"/api/spaces/{sid}/invite-tokens",
        json={"role": "moderator"},
        headers=_auth(client._admin_token),
    )
    assert ok.status == 201, await ok.text()
    db = client.app[_db_key]
    await db.enqueue(
        "UPDATE spaces SET owner_instance_id='some-other-household' WHERE id=?",
        (sid,),
    )
    before = await db.fetchall(
        "SELECT token FROM space_invite_tokens WHERE space_id=?", (sid,)
    )
    resp = await client.post(
        f"/api/spaces/{sid}/invite-tokens",
        json={"role": "moderator"},
        headers=_auth(client._admin_token),
    )
    assert resp.status == 409, await resp.text()
    err = (await resp.json())["error"]
    assert err["code"] == "HOST_TOO_OLD"
    assert err["feature"] == "invite_link"
    after = await db.fetchall(
        "SELECT token FROM space_invite_tokens WHERE space_id=?", (sid,)
    )
    assert len(after) == len(before)
    # List and revoke forward the same way — and are refused the same way.
    listed = await client.get(
        f"/api/spaces/{sid}/invite-tokens", headers=_auth(client._admin_token)
    )
    assert listed.status == 409, await listed.text()
    assert (await listed.json())["error"]["feature"] == "invite_link"
    revoked = await client.delete(
        f"/api/spaces/{sid}/invite-tokens/{before[0]['token']}",
        headers=_auth(client._admin_token),
    )
    assert revoked.status == 409, await revoked.text()
    still = await db.fetchall(
        "SELECT token FROM space_invite_tokens WHERE space_id=?", (sid,)
    )
    assert len(still) == len(before)


@pytest.mark.parametrize("role", ["overlord", "owner", ["admin"], 1])
async def test_an_unknown_invite_role_is_a_422_naming_the_seats(client, role):
    r = await client.post(
        "/api/spaces",
        json={"name": "BadRole"},
        headers=_auth(client._admin_token),
    )
    sid = (await r.json())["id"]
    resp = await client.post(
        f"/api/spaces/{sid}/invite-tokens",
        json={"role": role},
        headers=_auth(client._admin_token),
    )
    assert resp.status == 422
    assert "moderator" in (await resp.json())["error"]["detail"]


async def test_join_forwards_issuer_instance_id_to_service(client, monkeypatch):
    """POST /api/spaces/join with a foreign ``issuer_instance_id`` forwards
    the field to ``space_service.redeem_invite_token`` and surfaces the
    service's ``{space_id, role}`` response on success."""
    from socialhome.services.space_service import SpaceService

    captured: dict = {}

    async def _fake_redeem(
        self,
        token,
        *,
        user_id,
        issuer_instance_id=None,
        bootstrap=None,
        share_location=False,
    ):
        captured["token"] = token
        captured["user_id"] = user_id
        captured["issuer_instance_id"] = issuer_instance_id
        return {"space_id": "sp-remote", "role": "member"}

    monkeypatch.setattr(SpaceService, "redeem_invite_token", _fake_redeem)
    resp = await client.post(
        "/api/spaces/join",
        json={"token": "tkn", "issuer_instance_id": "issuer-abc"},
        headers=_auth(client._bob_token),
    )
    assert resp.status == 200
    body = await resp.json()
    assert body == {"space_id": "sp-remote", "role": "member"}
    assert captured["issuer_instance_id"] == "issuer-abc"
    assert captured["token"] == "tkn"
    assert captured["user_id"] == client._bob_uid


async def test_join_remote_redeem_denied_maps_to_422(client, monkeypatch):
    """A ``SpacePermissionError`` from the cross-instance path (token
    denied / expired / issuer unpaired) maps to 422 with ``REDEEM_DENIED``
    so the SPA can render the issuer's reason verbatim."""
    from socialhome.domain.space import SpacePermissionError
    from socialhome.services.space_service import SpaceService

    async def _fake_redeem(
        self,
        token,
        *,
        user_id,
        issuer_instance_id=None,
        bootstrap=None,
        share_location=False,
    ):
        raise SpacePermissionError(
            "invite token invalid, expired, or exhausted",
        )

    monkeypatch.setattr(SpaceService, "redeem_invite_token", _fake_redeem)
    resp = await client.post(
        "/api/spaces/join",
        json={"token": "tkn", "issuer_instance_id": "issuer-abc"},
        headers=_auth(client._bob_token),
    )
    assert resp.status == 422
    body = await resp.json()
    assert body["error"]["code"] == "REDEEM_DENIED"
    assert "expired" in body["error"]["detail"]


async def test_join_remote_redeem_timeout_maps_to_504(client, monkeypatch):
    """A ``TimeoutError`` (issuer didn't ACK / DENY in time) maps to 504."""
    from socialhome.services.space_service import SpaceService

    async def _fake_redeem(
        self,
        token,
        *,
        user_id,
        issuer_instance_id=None,
        bootstrap=None,
        share_location=False,
    ):
        raise TimeoutError("issuer did not respond")

    monkeypatch.setattr(SpaceService, "redeem_invite_token", _fake_redeem)
    resp = await client.post(
        "/api/spaces/join",
        json={"token": "tkn", "issuer_instance_id": "issuer-abc"},
        headers=_auth(client._bob_token),
    )
    assert resp.status == 504
    body = await resp.json()
    assert body["error"]["code"] == "ISSUER_TIMEOUT"


async def test_join_local_ban_still_maps_to_403(client, monkeypatch):
    """A local-only join attempt where the user is banned keeps the
    existing 403 ``FORBIDDEN`` mapping — the 422 remap only applies to
    cross-instance redeems."""
    from socialhome.domain.space import SpacePermissionError
    from socialhome.services.space_service import SpaceService

    async def _fake_redeem(
        self,
        token,
        *,
        user_id,
        issuer_instance_id=None,
        bootstrap=None,
        share_location=False,
    ):
        raise SpacePermissionError("banned from this space", banned=True)

    monkeypatch.setattr(SpaceService, "redeem_invite_token", _fake_redeem)
    resp = await client.post(
        "/api/spaces/join",
        json={"token": "tkn"},  # no issuer_instance_id → local path
        headers=_auth(client._bob_token),
    )
    assert resp.status == 403


async def test_create_space_post(client):
    """POST /api/spaces/{id}/posts creates a post in the space."""
    r = await client.post(
        "/api/spaces",
        json={"name": "PostSpace"},
        headers=_auth(client._admin_token),
    )
    sid = (await r.json())["id"]
    resp = await client.post(
        f"/api/spaces/{sid}/posts",
        json={"type": "text", "content": "space hello"},
        headers=_auth(client._admin_token),
    )
    assert resp.status == 201


async def test_get_space_feed(client):
    """GET /api/spaces/{id}/feed returns the space feed."""
    r = await client.post(
        "/api/spaces",
        json={"name": "FeedSpace"},
        headers=_auth(client._admin_token),
    )
    sid = (await r.json())["id"]
    await client.post(
        f"/api/spaces/{sid}/posts",
        json={"type": "text", "content": "feed post"},
        headers=_auth(client._admin_token),
    )
    resp = await client.get(
        f"/api/spaces/{sid}/feed",
        headers=_auth(client._admin_token),
    )
    assert resp.status == 200
    feed = await resp.json()
    assert len(feed) == 1


async def _space_with_video_post(client) -> tuple[str, str, str]:
    """Create a space + a video post + a matching transcode row.

    Returns ``(space_id, post_id, output_fn)``. Stops the scheduler so
    the row stays put while the test inspects readiness.
    """
    from socialhome.app_keys import (
        media_transcode_repo_key,
        media_transcode_service_key,
    )

    await client.app[media_transcode_service_key].stop()
    r = await client.post(
        "/api/spaces",
        json={"name": "ClipSpace"},
        headers=_auth(client._admin_token),
    )
    sid = (await r.json())["id"]
    fn = "spcvid00000000000000000000000.webm"
    r = await client.post(
        f"/api/spaces/{sid}/posts",
        json={"type": "video", "media_url": f"api/media/{fn}"},
        headers=_auth(client._admin_token),
    )
    assert r.status == 201, await r.text()
    post_id = (await r.json())["id"]
    await client.app[media_transcode_repo_key].enqueue(
        output_filename=fn,
        source_path="/tmp/src.bin",
        thumbnail_filename="thumb.webp",
        owner_user_id=client._admin_uid,
    )
    return sid, post_id, fn


async def _space_feed(client, sid: str) -> list[dict]:
    r = await client.get(f"/api/spaces/{sid}/feed", headers=_auth(client._admin_token))
    assert r.status == 200
    return await r.json()


async def test_space_feed_video_media_status_processing(client):
    from socialhome.app_keys import media_transcode_repo_key

    sid, post_id, fn = await _space_with_video_post(client)
    await client.app[media_transcode_repo_key].mark_processing(fn)
    p = next(x for x in await _space_feed(client, sid) if x["id"] == post_id)
    assert p["type"] == "video"
    assert p["media_status"] == "processing"


async def test_space_feed_video_media_status_ready_after_complete(client):
    from socialhome.app_keys import media_transcode_repo_key

    sid, post_id, fn = await _space_with_video_post(client)
    await client.app[media_transcode_repo_key].complete(fn)
    p = next(x for x in await _space_feed(client, sid) if x["id"] == post_id)
    assert p["media_status"] == "ready"


async def test_space_feed_video_media_status_failed(client):
    from socialhome.app_keys import media_transcode_repo_key

    sid, post_id, fn = await _space_with_video_post(client)
    await client.app[media_transcode_repo_key].mark_failed(fn, "boom")
    p = next(x for x in await _space_feed(client, sid) if x["id"] == post_id)
    assert p["media_status"] == "failed"


async def test_space_feed_text_post_has_no_processing_status(client):
    sid, _post_id, _fn = await _space_with_video_post(client)
    r = await client.post(
        f"/api/spaces/{sid}/posts",
        json={"type": "text", "content": "words"},
        headers=_auth(client._admin_token),
    )
    text_id = (await r.json())["id"]
    p = next(x for x in await _space_feed(client, sid) if x["id"] == text_id)
    assert p.get("media_status") != "processing"


async def test_space_feed_video_post_has_signed_poster(client):
    sid, post_id, _fn = await _space_with_video_post(client)
    p = next(x for x in await _space_feed(client, sid) if x["id"] == post_id)
    poster = p["media_thumbnail_url"]
    base = poster.split("?", 1)[0]
    assert base == "api/media/spcvid00000000000000000000000.webp"
    media_base = p["media_url"].split("?", 1)[0]
    assert base[: -len(".webp")] == media_base[: -len(".webm")]
    assert "exp=" in poster and "sig=" in poster


async def test_space_feed_text_post_has_no_poster(client):
    sid, _post_id, _fn = await _space_with_video_post(client)
    r = await client.post(
        f"/api/spaces/{sid}/posts",
        json={"type": "text", "content": "words"},
        headers=_auth(client._admin_token),
    )
    text_id = (await r.json())["id"]
    p = next(x for x in await _space_feed(client, sid) if x["id"] == text_id)
    assert "media_thumbnail_url" not in p


async def test_create_space_empty_name_422(client):
    """POST /api/spaces with an empty name returns 422."""
    resp = await client.post(
        "/api/spaces",
        json={"name": ""},
        headers=_auth(client._admin_token),
    )
    assert resp.status == 422


async def test_get_nonexistent_space_403(client):
    """GET /api/spaces/{id} for an unknown id is the same 403 a space the
    caller has no seat in answers — no existence oracle."""
    resp = await client.get(
        "/api/spaces/no-such-space-id",
        headers=_auth(client._admin_token),
    )
    assert resp.status == 403


async def test_non_owner_cannot_dissolve_403(client):
    """DELETE /api/spaces/{id} by a non-owner returns 403."""
    r = await client.post(
        "/api/spaces",
        json={"name": "OwnerOnly"},
        headers=_auth(client._admin_token),
    )
    sid = (await r.json())["id"]
    resp = await client.delete(
        f"/api/spaces/{sid}",
        headers=_auth(client._bob_token),
    )
    assert resp.status == 403


# ─── New admin wiring: list / role / leave-me / ownership / join-requests / reactions ──


async def test_list_spaces_returns_empty_when_no_memberships(client):
    r = await client.get("/api/spaces", headers=_auth(client._bob_token))
    assert r.status == 200
    assert await r.json() == []


async def test_list_spaces_returns_members_spaces(client):
    r = await client.post(
        "/api/spaces",
        json={"name": "Crew"},
        headers=_auth(client._admin_token),
    )
    sid = (await r.json())["id"]
    r = await client.get("/api/spaces", headers=_auth(client._admin_token))
    assert r.status == 200
    rows = await r.json()
    assert any(row["id"] == sid for row in rows)


async def test_leave_via_members_me(client):
    r = await client.post(
        "/api/spaces",
        json={"name": "LeaveMe"},
        headers=_auth(client._admin_token),
    )
    sid = (await r.json())["id"]
    await _seat_local_member(client, sid, client._bob_token, client._bob_uid)
    r = await client.delete(
        f"/api/spaces/{sid}/members/me",
        headers=_auth(client._bob_token),
    )
    assert r.status == 200


async def test_set_role_owner_promotes_admin(client):
    r = await client.post(
        "/api/spaces",
        json={"name": "Promote"},
        headers=_auth(client._admin_token),
    )
    sid = (await r.json())["id"]
    await _seat_local_member(client, sid, client._bob_token, client._bob_uid)
    r = await client.patch(
        f"/api/spaces/{sid}/members/{client._bob_uid}",
        json={"role": "admin"},
        headers=_auth(client._admin_token),
    )
    assert r.status == 200
    assert (await r.json())["role"] == "admin"


async def test_set_role_non_owner_forbidden(client):
    r = await client.post(
        "/api/spaces",
        json={"name": "RoleGuard"},
        headers=_auth(client._admin_token),
    )
    sid = (await r.json())["id"]
    await _seat_local_member(client, sid, client._bob_token, client._bob_uid)
    r = await client.patch(
        f"/api/spaces/{sid}/members/{client._admin_uid}",
        json={"role": "admin"},
        headers=_auth(client._bob_token),
    )
    assert r.status == 403


async def test_set_role_invalid_value_422(client):
    r = await client.post(
        "/api/spaces",
        json={"name": "BadRole"},
        headers=_auth(client._admin_token),
    )
    sid = (await r.json())["id"]
    await _seat_local_member(client, sid, client._bob_token, client._bob_uid)
    r = await client.patch(
        f"/api/spaces/{sid}/members/{client._bob_uid}",
        json={"role": "overlord"},
        headers=_auth(client._admin_token),
    )
    assert r.status == 422


async def test_ownership_transfer_owner_only(client):
    r = await client.post(
        "/api/spaces",
        json={"name": "Transfer"},
        headers=_auth(client._admin_token),
    )
    sid = (await r.json())["id"]
    await _seat_local_member(client, sid, client._bob_token, client._bob_uid)
    r = await client.post(
        f"/api/spaces/{sid}/ownership",
        json={"to_user_id": client._bob_uid},
        headers=_auth(client._admin_token),
    )
    assert r.status == 200
    body = await r.json()
    assert body["new_owner_user_id"] == client._bob_uid


async def test_ownership_transfer_requires_to_user_id(client):
    r = await client.post(
        "/api/spaces",
        json={"name": "TransferBad"},
        headers=_auth(client._admin_token),
    )
    sid = (await r.json())["id"]
    r = await client.post(
        f"/api/spaces/{sid}/ownership",
        json={},
        headers=_auth(client._admin_token),
    )
    assert r.status == 422


async def _roles(client, sid: str) -> dict[str, str]:
    r = await client.get(
        f"/api/spaces/{sid}/members", headers=_auth(client._admin_token)
    )
    return {m["user_id"]: m["role"] for m in await r.json()}


async def _owned_space(client, name: str) -> str:
    r = await client.post(
        "/api/spaces",
        json={"name": name},
        headers=_auth(client._admin_token),
    )
    return (await r.json())["id"]


async def test_ownership_transfer_moves_owner_and_demotes_to_admin(client):
    sid = await _owned_space(client, "Handover")
    await _seat_local_member(client, sid, client._bob_token, client._bob_uid)
    r = await client.post(
        f"/api/spaces/{sid}/ownership",
        json={"to_user_id": client._bob_uid},
        headers=_auth(client._admin_token),
    )
    assert r.status == 200
    roles = await _roles(client, sid)
    assert roles[client._bob_uid] == "owner"
    assert roles[client._admin_uid] == "admin"


async def test_ownership_transfer_by_non_owner_member_is_403(client):
    sid = await _owned_space(client, "NotYours")
    await _seat_local_member(client, sid, client._bob_token, client._bob_uid)
    r = await client.post(
        f"/api/spaces/{sid}/ownership",
        json={"to_user_id": client._bob_uid},
        headers=_auth(client._bob_token),
    )
    assert r.status == 403
    assert (await _roles(client, sid))[client._admin_uid] == "owner"


async def test_ownership_transfer_by_follower_is_403(client):
    sid = await _create_subscribable_space(client, name="Followed")
    r = await client.post(
        f"/api/spaces/{sid}/subscribe", headers=_auth(client._bob_token)
    )
    assert r.status == 200
    r = await client.post(
        f"/api/spaces/{sid}/ownership",
        json={"to_user_id": client._bob_uid},
        headers=_auth(client._bob_token),
    )
    assert r.status == 403


async def test_ownership_transfer_to_follower_is_refused(client):
    sid = await _create_subscribable_space(client, name="FollowerOwner")
    r = await client.post(
        f"/api/spaces/{sid}/subscribe", headers=_auth(client._bob_token)
    )
    assert r.status == 200
    r = await client.post(
        f"/api/spaces/{sid}/ownership",
        json={"to_user_id": client._bob_uid},
        headers=_auth(client._admin_token),
    )
    assert r.status == 422
    assert (await r.json())["error"]["code"] == "OWNER_IS_FOLLOWER"


async def test_ownership_transfer_to_self_is_refused(client):
    sid = await _owned_space(client, "Mine")
    r = await client.post(
        f"/api/spaces/{sid}/ownership",
        json={"to_user_id": client._admin_uid},
        headers=_auth(client._admin_token),
    )
    assert r.status == 422
    assert (await r.json())["error"]["code"] == "OWNER_IS_SELF"


async def test_ownership_transfer_to_another_household_is_refused(client):
    """The space authority key stays with the hosting household, so a
    member seated from another household can't be made owner."""
    sid = await _owned_space(client, "CrossHousehold")
    await client.app[_db_key].enqueue(
        "INSERT INTO space_remote_members"
        "(space_id, instance_id, user_id, user_pk, display_name)"
        " VALUES(?,?,?,?,?)",
        (sid, "peer-instance-id", "uid-remote-rita", "fake-pk", "Rita"),
    )
    r = await client.post(
        f"/api/spaces/{sid}/ownership",
        json={"to_user_id": "uid-remote-rita"},
        headers=_auth(client._admin_token),
    )
    assert r.status == 422
    assert (await r.json())["error"]["code"] == "OWNER_NOT_LOCAL"
    assert (await _roles(client, sid))[client._admin_uid] == "owner"


async def _deactivate(client, username: str) -> None:
    await client.app[_db_key].enqueue(
        "UPDATE users SET state='inactive' WHERE username=?", (username,)
    )


async def test_admin_lists_whether_the_owner_is_still_here(client):
    sid = await _owned_space(client, "Listed")
    r = await client.get("/api/admin/spaces", headers=_auth(client._admin_token))
    row = next(x for x in await r.json() if x["id"] == sid)
    assert row["owner_active"] is True
    assert row["hosted_here"] is True


async def test_admin_reassign_refused_while_owner_active(client):
    """pascal is both household admin and owner: while active, he hands
    the space over himself; the admin path says so."""
    sid = await _owned_space(client, "Active")
    await _seat_local_member(client, sid, client._bob_token, client._bob_uid)
    r = await client.post(
        f"/api/admin/spaces/{sid}/ownership",
        json={"to_user_id": client._bob_uid},
        headers=_auth(client._admin_token),
    )
    assert r.status == 409
    assert (await r.json())["error"]["code"] == "OWNER_ACTIVE"


async def test_admin_reassign_is_household_admin_only(client):
    sid = await _owned_space(client, "AdminOnly")
    await _seat_local_member(client, sid, client._bob_token, client._bob_uid)
    for method in ("get", "post"):
        r = await getattr(client, method)(
            f"/api/admin/spaces/{sid}/ownership",
            json={"to_user_id": client._bob_uid} if method == "post" else None,
            headers=_auth(client._bob_token),
        )
        assert r.status == 403


async def test_admin_reassigns_a_space_whose_owner_left(client):
    """The owner (bob) left the household; pascal, a household admin who
    is not in the space, hands it to a remaining member."""
    db = client.app[_db_key]
    r = await client.post(
        "/api/spaces", json={"name": "Orphan"}, headers=_auth(client._bob_token)
    )
    sid = (await r.json())["id"]
    # carol, a third local user, is a member.
    carol_uid = "carol-uid-0001"
    await db.enqueue(
        "INSERT INTO users(username, user_id, display_name, is_admin) VALUES(?,?,?,0)",
        ("carol", carol_uid, "Carol"),
    )
    await db.enqueue(
        "INSERT INTO space_members(space_id, user_id, role) VALUES(?,?,'member')",
        (sid, carol_uid),
    )
    await _deactivate(client, "bob")
    r = await client.get(
        f"/api/admin/spaces/{sid}/ownership", headers=_auth(client._admin_token)
    )
    assert r.status == 200
    body = await r.json()
    assert body["owner_active"] is False
    assert [c["user_id"] for c in body["candidates"]] == [carol_uid]
    r = await client.post(
        f"/api/admin/spaces/{sid}/ownership",
        json={"to_user_id": carol_uid},
        headers=_auth(client._admin_token),
    )
    assert r.status == 200
    rows = await db.fetchall(
        "SELECT user_id, role FROM space_members WHERE space_id=?", (sid,)
    )
    roles = {row["user_id"]: row["role"] for row in rows}
    assert roles[carol_uid] == "owner"
    assert roles[client._bob_uid] == "member"


async def test_admin_reassign_requires_to_user_id(client):
    sid = await _owned_space(client, "NoTarget")
    r = await client.post(
        f"/api/admin/spaces/{sid}/ownership",
        json={},
        headers=_auth(client._admin_token),
    )
    assert r.status == 422


async def test_join_request_lifecycle(client):
    r = await client.post(
        "/api/spaces",
        json={"name": "OpenJoin", "join_mode": "request", "space_type": "public"},
        headers=_auth(client._admin_token),
    )
    sid = (await r.json())["id"]
    r = await client.post(
        f"/api/spaces/{sid}/join-requests",
        json={"message": "please"},
        headers=_auth(client._bob_token),
    )
    assert r.status == 201
    request_id = (await r.json())["request_id"]
    r = await client.get(
        f"/api/spaces/{sid}/join-requests",
        headers=_auth(client._admin_token),
    )
    assert r.status == 200
    assert len(await r.json()) == 1
    r = await client.post(
        f"/api/spaces/{sid}/join-requests/{request_id}/approve",
        headers=_auth(client._admin_token),
    )
    assert r.status == 200
    r = await client.get(
        f"/api/spaces/{sid}/members",
        headers=_auth(client._admin_token),
    )
    assert any(m["user_id"] == client._bob_uid for m in await r.json())


async def test_join_request_deny_closes_flow(client):
    r = await client.post(
        "/api/spaces",
        json={"name": "DenyMe", "join_mode": "request", "space_type": "public"},
        headers=_auth(client._admin_token),
    )
    sid = (await r.json())["id"]
    r = await client.post(
        f"/api/spaces/{sid}/join-requests",
        json={},
        headers=_auth(client._bob_token),
    )
    request_id = (await r.json())["request_id"]
    r = await client.post(
        f"/api/spaces/{sid}/join-requests/{request_id}/deny",
        headers=_auth(client._admin_token),
    )
    assert r.status == 200
    assert (await r.json())["status"] == "denied"


async def test_join_request_unknown_action_422(client):
    r = await client.post(
        "/api/spaces",
        json={"name": "Bad", "join_mode": "request", "space_type": "public"},
        headers=_auth(client._admin_token),
    )
    sid = (await r.json())["id"]
    r = await client.post(
        f"/api/spaces/{sid}/join-requests",
        json={},
        headers=_auth(client._bob_token),
    )
    request_id = (await r.json())["request_id"]
    r = await client.post(
        f"/api/spaces/{sid}/join-requests/{request_id}/smite",
        headers=_auth(client._admin_token),
    )
    assert r.status == 422


async def test_join_requests_list_requires_admin(client):
    r = await client.post(
        "/api/spaces",
        json={"name": "Guarded"},
        headers=_auth(client._admin_token),
    )
    sid = (await r.json())["id"]
    r = await client.get(
        f"/api/spaces/{sid}/join-requests",
        headers=_auth(client._bob_token),
    )
    assert r.status == 403


async def test_space_post_reaction_add_and_remove(client):
    r = await client.post(
        "/api/spaces",
        json={"name": "Reacts"},
        headers=_auth(client._admin_token),
    )
    sid = (await r.json())["id"]
    r = await client.post(
        f"/api/spaces/{sid}/posts",
        json={"type": "text", "content": "Hi"},
        headers=_auth(client._admin_token),
    )
    pid = (await r.json())["id"]
    r = await client.post(
        f"/api/spaces/{sid}/posts/{pid}/reactions",
        json={"emoji": "👍"},
        headers=_auth(client._admin_token),
    )
    assert r.status == 201
    from urllib.parse import quote

    r = await client.delete(
        f"/api/spaces/{sid}/posts/{pid}/reactions/{quote('👍')}",
        headers=_auth(client._admin_token),
    )
    assert r.status == 200


async def test_space_post_comment_happy_path(client):
    r = await client.post(
        "/api/spaces",
        json={"name": "Chatty"},
        headers=_auth(client._admin_token),
    )
    sid = (await r.json())["id"]
    r = await client.post(
        f"/api/spaces/{sid}/posts",
        json={"type": "text", "content": "Topic"},
        headers=_auth(client._admin_token),
    )
    pid = (await r.json())["id"]
    r = await client.post(
        f"/api/spaces/{sid}/posts/{pid}/comments",
        json={"content": "Nice!"},
        headers=_auth(client._admin_token),
    )
    assert r.status == 201
    assert (await r.json())["content"] == "Nice!"


async def test_space_post_comment_empty_content_422(client):
    r = await client.post(
        "/api/spaces",
        json={"name": "EmptyComment"},
        headers=_auth(client._admin_token),
    )
    sid = (await r.json())["id"]
    r = await client.post(
        f"/api/spaces/{sid}/posts",
        json={"type": "text", "content": "Topic"},
        headers=_auth(client._admin_token),
    )
    pid = (await r.json())["id"]
    r = await client.post(
        f"/api/spaces/{sid}/posts/{pid}/comments",
        json={"content": ""},
        headers=_auth(client._admin_token),
    )
    assert r.status == 422


# ─── About markdown + cover image ───────────────────────────────────────

# Tiny valid PNG so the ImageProcessor validates magic bytes and Pillow
# can decode it into a WebP. 1×1 pixel fully transparent.
_TINY_PNG = bytes.fromhex(
    "89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c4"
    "890000000a49444154789c63000100000500010d0a2db40000000049454e44ae"
    "426082"
)


async def test_space_about_markdown_roundtrips(client):
    r = await client.post(
        "/api/spaces",
        json={"name": "WithAbout"},
        headers=_auth(client._admin_token),
    )
    sid = (await r.json())["id"]
    patch = await client.patch(
        f"/api/spaces/{sid}",
        json={"about_markdown": "## Welcome\n\n**bold** text."},
        headers=_auth(client._admin_token),
    )
    assert patch.status == 200
    get = await client.get(
        f"/api/spaces/{sid}",
        headers=_auth(client._admin_token),
    )
    body = await get.json()
    assert body["about_markdown"] == "## Welcome\n\n**bold** text."


async def test_space_cover_upload_and_fetch(client, tmp_path):
    r = await client.post(
        "/api/spaces",
        json={"name": "WithCover"},
        headers=_auth(client._admin_token),
    )
    sid = (await r.json())["id"]

    # Upload via multipart.
    form = aiohttp.FormData()
    form.add_field(
        "file",
        _TINY_PNG,
        filename="x.png",
        content_type="image/png",
    )
    up = await client.post(
        f"/api/spaces/{sid}/cover",
        data=form,
        headers=_auth(client._admin_token),
    )
    assert up.status == 200
    body = await up.json()
    assert body["cover_hash"]
    assert body["cover_url"].startswith(f"api/spaces/{sid}/cover?v=")

    # GET streams WebP bytes.
    fetch = await client.get(
        f"/api/spaces/{sid}/cover",
        headers=_auth(client._admin_token),
    )
    assert fetch.status == 200
    assert fetch.headers["Content-Type"] == "image/webp"
    assert fetch.headers["Content-Security-Policy"] == MEDIA_CSP
    payload = await fetch.read()
    assert payload[:4] == b"RIFF"  # WebP magic

    # GET space detail shows cover_url.
    detail = await client.get(
        f"/api/spaces/{sid}",
        headers=_auth(client._admin_token),
    )
    dbody = await detail.json()
    assert dbody["cover_hash"] == body["cover_hash"]
    # Both responses sign the URL fresh (different ``exp`` values), so
    # compare canonical paths + cache-buster, not the full string.
    upload_canonical = body["cover_url"].split("&exp=", 1)[0]
    detail_canonical = dbody["cover_url"].split("&exp=", 1)[0]
    assert upload_canonical == detail_canonical
    assert "sig=" in dbody["cover_url"]

    # DELETE clears it.
    rm = await client.delete(
        f"/api/spaces/{sid}/cover",
        headers=_auth(client._admin_token),
    )
    assert rm.status == 204
    fetch2 = await client.get(
        f"/api/spaces/{sid}/cover",
        headers=_auth(client._admin_token),
    )
    assert fetch2.status == 404


async def test_space_icon_upload_fetch_and_clear(client):
    r = await client.post(
        "/api/spaces",
        json={"name": "WithIcon"},
        headers=_auth(client._admin_token),
    )
    sid = (await r.json())["id"]
    form = aiohttp.FormData()
    form.add_field("file", _TINY_PNG, filename="x.png", content_type="image/png")
    up = await client.post(
        f"/api/spaces/{sid}/icon", data=form, headers=_auth(client._admin_token)
    )
    assert up.status == 200
    body = await up.json()
    assert body["icon_hash"]
    assert body["icon_url"].startswith(f"api/spaces/{sid}/icon?v=")

    fetch = await client.get(
        f"/api/spaces/{sid}/icon", headers=_auth(client._admin_token)
    )
    assert fetch.status == 200
    assert fetch.headers["Content-Type"] == "image/webp"
    assert fetch.headers["Content-Security-Policy"] == MEDIA_CSP
    assert (await fetch.read())[:4] == b"RIFF"

    detail = await client.get(f"/api/spaces/{sid}", headers=_auth(client._admin_token))
    dbody = await detail.json()
    assert dbody["icon_hash"] == body["icon_hash"]
    assert "sig=" in dbody["icon_url"]
    # Ingress-safe: relative to <base href>, so under the HA ingress
    # prefix the picture resolves inside it (a leading "/" escaped it).
    assert dbody["icon_url"].startswith(f"api/spaces/{sid}/icon?v=")
    signed = await client.get("/" + dbody["icon_url"])
    assert signed.status == 200

    rm = await client.delete(
        f"/api/spaces/{sid}/icon", headers=_auth(client._admin_token)
    )
    assert rm.status == 204
    assert (
        await client.get(f"/api/spaces/{sid}/icon", headers=_auth(client._admin_token))
    ).status == 404


async def test_space_icon_webp_upload_is_reencoded_to_a_256px_webp(client):
    """A WebP picked as the space's own picture uploads like any other
    image: re-encoded to a square WebP of at most 256 px and shown."""
    r = await client.post(
        "/api/spaces",
        json={"name": "WebpIcon"},
        headers=_auth(client._admin_token),
    )
    sid = (await r.json())["id"]
    buf = io.BytesIO()
    Image.new("RGB", (640, 400), (3, 169, 244)).save(buf, format="WEBP")
    form = aiohttp.FormData()
    form.add_field(
        "file", buf.getvalue(), filename="ha.webp", content_type="image/webp"
    )
    up = await client.post(
        f"/api/spaces/{sid}/icon", data=form, headers=_auth(client._admin_token)
    )
    assert up.status == 200
    assert (await up.json())["icon_url"].startswith(f"api/spaces/{sid}/icon?v=")

    fetch = await client.get(
        f"/api/spaces/{sid}/icon", headers=_auth(client._admin_token)
    )
    assert fetch.status == 200
    assert fetch.headers["Content-Type"] == "image/webp"
    with Image.open(io.BytesIO(await fetch.read())) as img:
        assert img.format == "WEBP"
        assert max(img.size) <= 256


async def test_space_emoji_keeps_the_home_assistant_symbol_unchanged(client):
    """The Home Assistant symbol (house + VS15) is stored and returned
    byte for byte on create and PATCH — the SPA tells it from a picked
    house by the selector, so nothing on the way may strip it."""
    r = await client.post(
        "/api/spaces",
        json={"name": "Smart home", "emoji": HA_SPACE_SYMBOL},
        headers=_auth(client._admin_token),
    )
    assert r.status == 201, await r.text()
    sid = (await r.json())["id"]
    detail = await client.get(f"/api/spaces/{sid}", headers=_auth(client._admin_token))
    assert (await detail.json())["emoji"] == "\U0001f3e0\ufe0e"

    p = await client.patch(
        f"/api/spaces/{sid}", json={"emoji": "🥕"}, headers=_auth(client._admin_token)
    )
    assert p.status == 200
    p = await client.patch(
        f"/api/spaces/{sid}",
        json={"emoji": HA_SPACE_SYMBOL},
        headers=_auth(client._admin_token),
    )
    assert p.status == 200
    rows = await (
        await client.get("/api/spaces", headers=_auth(client._admin_token))
    ).json()
    assert next(s for s in rows if s["id"] == sid)["emoji"] == HA_SPACE_SYMBOL


async def test_space_cover_non_admin_forbidden(client):
    r = await client.post(
        "/api/spaces",
        json={"name": "LockedCover"},
        headers=_auth(client._admin_token),
    )
    sid = (await r.json())["id"]
    # Add bob as a plain member.
    await _seat_local_member(client, sid, client._bob_token, client._bob_uid)
    form = aiohttp.FormData()
    form.add_field(
        "file",
        _TINY_PNG,
        filename="x.png",
        content_type="image/png",
    )
    r2 = await client.post(
        f"/api/spaces/{sid}/cover",
        data=form,
        headers=_auth(client._bob_token),
    )
    assert r2.status == 403


# ── Subscriptions (read-only membership) ─────────────────────────────────


async def _create_subscribable_space(client, name: str = "Global") -> str:
    """Create a space subscribers are allowed to join — ``global`` has no
    lat/lon requirement so it's the cleanest fixture for these tests.

    Readability is an explicit owner opt-in that defaults OFF, so the space
    is PATCHed to turn ``allow_subscribers`` on; without it
    ``POST /api/spaces/{id}/subscribe`` is refused.
    """
    r = await client.post(
        "/api/spaces",
        json={"name": name, "space_type": "global"},
        headers=_auth(client._admin_token),
    )
    assert r.status == 201, await r.text()
    sid = (await r.json())["id"]
    r = await client.patch(
        f"/api/spaces/{sid}",
        json={"features": {"allow_subscribers": True}},
        headers=_auth(client._admin_token),
    )
    assert r.status == 200, await r.text()
    return sid


async def test_subscribe_refused_when_the_space_takes_no_followers(client):
    """A freshly created global space has ``allow_subscribers`` OFF, so its
    content is relayed nowhere and no content key is sealed to a follower —
    a subscribe would seat someone who receives nothing forever."""
    r = await client.post(
        "/api/spaces",
        json={"name": "Quiet Global", "space_type": "global"},
        headers=_auth(client._admin_token),
    )
    assert r.status == 201
    sid = (await r.json())["id"]
    r = await client.post(
        f"/api/spaces/{sid}/subscribe",
        headers=_auth(client._bob_token),
    )
    assert r.status == 403
    assert "does not allow subscribers" in (await r.text())


async def test_subscribe_allowed_once_the_owner_opts_in(client):
    """…and the same space accepts a subscriber the moment the owner flips
    the switch — no join-mode change involved."""
    sid = await _create_subscribable_space(client, name="Opened Up")
    r = await client.post(
        f"/api/spaces/{sid}/subscribe",
        headers=_auth(client._bob_token),
    )
    assert r.status == 200
    assert (await r.json())["subscribed"] is True


async def test_subscribe_and_unsubscribe_space(client):
    sid = await _create_subscribable_space(client)

    r = await client.post(
        f"/api/spaces/{sid}/subscribe",
        headers=_auth(client._bob_token),
    )
    assert r.status == 200
    # A space hosted here seats at once — nothing waits on a host.
    assert await r.json() == {"subscribed": True, "pending": False}

    r = await client.get("/api/me/subscriptions", headers=_auth(client._bob_token))
    assert r.status == 200
    body = await r.json()
    assert [row["space_id"] for row in body["subscriptions"]] == [sid]

    r = await client.delete(
        f"/api/spaces/{sid}/subscribe",
        headers=_auth(client._bob_token),
    )
    assert r.status == 200
    assert await r.json() == {"subscribed": False, "pending": False}

    r = await client.get("/api/me/subscriptions", headers=_auth(client._bob_token))
    assert (await r.json())["subscriptions"] == []


@pytest.mark.parametrize(
    "body,share_location",
    [
        (None, False),
        ({"share_location": True}, True),
        ({"share_location": "yes"}, False),
    ],
)
async def test_following_a_space_hosted_elsewhere_answers_pending(
    client, body, share_location
):
    """v_96 — a follow of a space hosted elsewhere is a request its host
    approves on its own: ``pending`` until the seat is redeemed. Only a
    literal ``share_location: true`` sends the home (~1 km)."""
    follow = AsyncMock(return_value={"subscribed": False, "pending": True})
    with patch.object(SpaceService, "follow_space", follow):
        r = await client.post(
            "/api/spaces/sp-elsewhere/subscribe",
            headers=_auth(client._bob_token),
            **({"json": body} if body is not None else {}),
        )
    assert r.status == 200, await r.text()
    assert await r.json() == {"subscribed": False, "pending": True}
    assert follow.await_args.args[1:] == ("sp-elsewhere",)
    assert follow.await_args.kwargs == {"share_location": share_location}


async def test_following_a_space_of_a_host_below_v96_is_409(client):
    follow = AsyncMock(side_effect=HostTooOldError("host", feature="follow"))
    with patch.object(SpaceService, "follow_space", follow):
        r = await client.post(
            "/api/spaces/sp-elsewhere/subscribe",
            headers=_auth(client._bob_token),
        )
    assert r.status == 409
    body = await r.json()
    assert body["error"]["code"] == "HOST_TOO_OLD"
    assert body["error"]["feature"] == "follow"


async def test_subscribe_is_idempotent(client):
    sid = await _create_subscribable_space(client)
    for _ in range(3):
        r = await client.post(
            f"/api/spaces/{sid}/subscribe",
            headers=_auth(client._bob_token),
        )
        assert r.status == 200
    subs = await (
        await client.get("/api/me/subscriptions", headers=_auth(client._bob_token))
    ).json()
    assert len(subs["subscriptions"]) == 1


async def test_subscriptions_scoped_per_user(client):
    sid = await _create_subscribable_space(client)
    await client.post(
        f"/api/spaces/{sid}/subscribe",
        headers=_auth(client._bob_token),
    )
    # admin owns the space but isn't a subscriber of it.
    r = await client.get("/api/me/subscriptions", headers=_auth(client._admin_token))
    assert (await r.json())["subscriptions"] == []


async def test_subscribe_private_space_rejected(client):
    """Private spaces cannot be subscribed to — to a caller with no seat
    one answers like an unknown id: 404, no existence oracle."""
    r = await client.post(
        "/api/spaces",
        json={"name": "Priv", "space_type": "private"},
        headers=_auth(client._admin_token),
    )
    sid = (await r.json())["id"]
    r = await client.post(
        f"/api/spaces/{sid}/subscribe",
        headers=_auth(client._bob_token),
    )
    assert r.status == 404


async def test_subscriber_cannot_post_in_space(client):
    """Subscriber hitting the post-create route gets 403 — integration
    proof that the service-level read-only gate surfaces correctly."""
    sid = await _create_subscribable_space(client)
    await client.post(
        f"/api/spaces/{sid}/subscribe",
        headers=_auth(client._bob_token),
    )
    r = await client.post(
        f"/api/spaces/{sid}/posts",
        json={"type": "text", "content": "should block"},
        headers=_auth(client._bob_token),
    )
    assert r.status == 403


async def test_subscribe_requires_auth(client):
    r = await client.post("/api/spaces/any/subscribe")
    assert r.status == 401
    r2 = await client.get("/api/me/subscriptions")
    assert r2.status == 401


# ─── GET /api/me/join-requests (Fix A — pending survives reload) ──────────


async def test_my_join_requests_requires_auth(client):
    r = await client.get("/api/me/join-requests")
    assert r.status == 401


async def test_my_join_requests_lists_only_own_pending(client):
    """A user's own pending join-requests surface; approved rows and
    other users' rows don't."""
    from socialhome.app_keys import space_repo_key
    from socialhome.domain.space import (
        JoinMode,
        Space,
        SpaceFeatures,
        SpaceType,
    )
    from socialhome.repositories.space_repo import SqliteSpaceRepo

    repo: SqliteSpaceRepo = client.app[space_repo_key]

    async def _space(sid: str) -> None:
        await repo.save(
            Space(
                id=sid,
                name=sid,
                owner_instance_id="inst-x",
                owner_username="pascal",
                identity_public_key="aabb" * 16,
                config_sequence=0,
                features=SpaceFeatures(),
                space_type=SpaceType.PUBLIC,
                join_mode=JoinMode.REQUEST,
            )
        )

    for sid in ("sp-pend-1", "sp-pend-2", "sp-done", "sp-admin"):
        await _space(sid)

    # Bob has two pending requests + one approved (excluded).
    await repo.save_join_request("sp-pend-1", client._bob_uid)
    await repo.save_join_request("sp-pend-2", client._bob_uid)
    rid = await repo.save_join_request("sp-done", client._bob_uid)
    await repo.update_join_request_status(rid, "approved")
    # Admin has a pending request → must not leak into bob's list.
    await repo.save_join_request("sp-admin", client._admin_uid)

    r = await client.get("/api/me/join-requests", headers=_auth(client._bob_token))
    assert r.status == 200
    body = await r.json()
    assert set(body["pending_space_ids"]) == {"sp-pend-1", "sp-pend-2"}
    assert "sp-done" not in body["pending_space_ids"]
    assert "sp-admin" not in body["pending_space_ids"]


async def test_my_join_requests_leave_out_another_households(client):
    """A request is keyed by (household, user id). Another household
    asking to join a space hosted here — or holding a pending admin
    request — under bob's user id is not bob's request: his space cards
    show no "Request pending". His own outgoing request (it names the
    host) does show."""
    repo = client.app[space_repo_key]
    admin = _auth(client._admin_token)
    r = await client.post("/api/spaces", json={"name": "Hosted"}, headers=admin)
    hosted = (await r.json())["id"]
    r = await client.post("/api/spaces", json={"name": "Elevated"}, headers=admin)
    elevated = (await r.json())["id"]
    await repo.save_join_request(
        hosted, client._bob_uid, remote_applicant_instance_id="peer-far"
    )
    await repo.save_join_request(
        elevated,
        client._bob_uid,
        remote_applicant_instance_id="peer-far",
        requested_role="admin",
    )
    await repo.save_join_request(
        "a-space-elsewhere", client._bob_uid, remote_applicant_instance_id="host-far"
    )

    r = await client.get("/api/me/join-requests", headers=_auth(client._bob_token))
    assert r.status == 200
    assert (await r.json())["pending_space_ids"] == ["a-space-elsewhere"]


async def test_my_join_requests_empty(client):
    r = await client.get("/api/me/join-requests", headers=_auth(client._bob_token))
    assert r.status == 200
    body = await r.json()
    assert body["pending_space_ids"] == []
    assert body["busy_space_ids"] == []


async def test_my_join_requests_say_which_hosts_were_busy(client):
    """A GFS request the host answered "busy" ends (``expired``) and shows
    in ``busy_space_ids`` — until bob asks again (pending wins). Another
    user's busy answer and a host's own copy never show."""
    repo = client.app[space_repo_key]

    async def _busy(space_id: str, user_id: str, *, side: str = "applicant") -> str:
        rid = await repo.save_join_request(
            space_id,
            user_id,
            remote_applicant_instance_id="host-far",
            gfs_relay=f'{{"side": "{side}", "busy": true}}',
        )
        await repo.answer_join_request(rid, "expired")
        return rid

    await _busy("sp-busy", client._bob_uid)
    await _busy("sp-asked-again", client._bob_uid)
    await repo.save_join_request(
        "sp-asked-again", client._bob_uid, remote_applicant_instance_id="host-far"
    )
    await _busy("sp-host-copy", client._bob_uid, side="host")
    await _busy("sp-admins", client._admin_uid)
    # Expired without a busy answer: nothing to say.
    quiet = await repo.save_join_request(
        "sp-quiet",
        client._bob_uid,
        remote_applicant_instance_id="host-far",
        gfs_relay='{"side": "applicant"}',
    )
    await repo.answer_join_request(quiet, "expired")

    r = await client.get("/api/me/join-requests", headers=_auth(client._bob_token))
    assert r.status == 200
    body = await r.json()
    assert body["busy_space_ids"] == ["sp-busy"]
    assert body["pending_space_ids"] == ["sp-asked-again"]


# ── Invite-token TTL ───────────────────────────────────────────────────────


async def _invite_space(client) -> str:
    r = await client.post(
        "/api/spaces",
        json={"name": "TtlSpace"},
        headers=_auth(client._admin_token),
    )
    return (await r.json())["id"]


async def _token_expiry(client, token: str) -> str | None:
    row = await client.app[_db_key].fetchone(
        "SELECT expires_at FROM space_invite_tokens WHERE token=?", (token,)
    )
    return row["expires_at"]


async def test_invite_token_gets_default_ttl(client):
    """An invite token minted with no ``ttl_seconds`` expires by default."""
    sid = await _invite_space(client)
    resp = await client.post(
        f"/api/spaces/{sid}/invite-tokens",
        json={"uses": 1},
        headers=_auth(client._admin_token),
    )
    assert resp.status == 201
    raw = await _token_expiry(client, (await resp.json())["token"])
    assert raw is not None
    delta = datetime.fromisoformat(raw) - datetime.now(UTC)
    assert timedelta(days=6) < delta <= timedelta(days=7)


async def test_invite_token_honours_ttl_seconds(client):
    """An explicit ``ttl_seconds`` is anchored on the server clock."""
    sid = await _invite_space(client)
    resp = await client.post(
        f"/api/spaces/{sid}/invite-tokens",
        json={"ttl_seconds": 60},
        headers=_auth(client._admin_token),
    )
    assert resp.status == 201
    raw = await _token_expiry(client, (await resp.json())["token"])
    delta = datetime.fromisoformat(raw) - datetime.now(UTC)
    assert timedelta(seconds=0) < delta <= timedelta(seconds=60)


async def test_invite_token_explicit_null_ttl_never_expires(client):
    """``ttl_seconds: null`` keeps the historical uses-only behaviour."""
    sid = await _invite_space(client)
    resp = await client.post(
        f"/api/spaces/{sid}/invite-tokens",
        json={"uses": 3, "ttl_seconds": None},
        headers=_auth(client._admin_token),
    )
    assert resp.status == 201
    assert await _token_expiry(client, (await resp.json())["token"]) is None


@pytest.mark.parametrize("bad", [-1, "soon", [5], 0.5, 1.0, True, False, "60"])
async def test_invite_token_rejects_bad_ttl(client, bad):
    """A negative or non-integer ``ttl_seconds`` is a 422.

    ``0`` is deliberately absent: the SPA's expiry picker sends it for
    "Never", so the route maps it onto the service's ``None`` — see
    :func:`test_ttl_seconds_zero_means_never_expires`.

    ``int()`` accepted every one of the odd values here and quietly
    changed what the caller asked for: ``0.5`` became ``0``, i.e. a link
    that never expires; ``True`` became one second; ``"60"`` worked by
    accident and taught clients a shape the API does not promise. An
    expiry is a number the owner picked — a value that is not a JSON
    integer is a client bug worth reporting, not one worth guessing at.
    """
    sid = await _invite_space(client)
    resp = await client.post(
        f"/api/spaces/{sid}/invite-tokens",
        json={"ttl_seconds": bad},
        headers=_auth(client._admin_token),
    )
    assert resp.status == 422


async def test_expired_invite_token_cannot_be_redeemed(client):
    """End-to-end: a token whose TTL has passed is refused at join time."""
    sid = await _invite_space(client)
    resp = await client.post(
        f"/api/spaces/{sid}/invite-tokens",
        json={"ttl_seconds": 300},
        headers=_auth(client._admin_token),
    )
    token = (await resp.json())["token"]
    # Pinned to the start of the current UTC day: expired for certain, and
    # on the same calendar date as SQLite's ``datetime('now')`` — the only
    # window where the old raw TEXT compare went wrong.
    expired = f"{datetime.now(UTC).date().isoformat()}T00:00:00.000001+00:00"
    await client.app[_db_key].enqueue(
        "UPDATE space_invite_tokens SET expires_at=? WHERE token=?",
        (expired, token),
    )
    join = await client.post(
        "/api/spaces/join",
        json={"token": token},
        headers=_auth(client._bob_token),
    )
    assert join.status >= 400


async def test_list_spaces_includes_features_block(client):
    """``GET /api/spaces`` ships the same ``features`` dict as the detail.

    The space browser reads ``features.allow_subscribers`` off the list row
    to decide whether a local public space wears the 🔒 "Content is private"
    chip. When the list withheld the block the chip lied on every local
    space, and the SPA papered over it with a per-space detail fetch.
    """
    r = await client.post(
        "/api/spaces",
        json={"name": "Readable", "space_type": "public"},
        headers=_auth(client._admin_token),
    )
    open_sid = (await r.json())["id"]
    r = await client.post(
        "/api/spaces",
        json={"name": "Closed", "space_type": "public"},
        headers=_auth(client._admin_token),
    )
    closed_sid = (await r.json())["id"]
    # Owner opts one of the two into followers; the other keeps the default.
    r = await client.patch(
        f"/api/spaces/{open_sid}",
        json={"features": {"allow_subscribers": True}},
        headers=_auth(client._admin_token),
    )
    assert r.status == 200, await r.text()

    r = await client.get("/api/spaces", headers=_auth(client._admin_token))
    assert r.status == 200
    rows = {row["id"]: row for row in await r.json()}
    assert rows[open_sid]["features"]["allow_subscribers"] is True
    assert rows[closed_sid]["features"]["allow_subscribers"] is False
    # …and the block is the full detail shape, not a one-key special case.
    r = await client.get(f"/api/spaces/{open_sid}", headers=_auth(client._admin_token))
    assert rows[open_sid]["features"] == (await r.json())["features"]


async def test_join_builds_a_bootstrap_hint_from_an_invite_link(client, monkeypatch):
    """§D2b — a code minted for a stranger carries the issuer's public keys
    and the connection server that served it; the view turns those into the
    hint the service falls back to when no pairing and no mesh route
    reaches the issuer."""
    from socialhome.services.space_service import SpaceService

    captured: dict = {}

    async def _fake_redeem(
        self,
        token,
        *,
        user_id,
        issuer_instance_id=None,
        bootstrap=None,
        share_location=False,
    ):
        captured["bootstrap"] = bootstrap
        return {"space_id": "sp-remote", "role": "member"}

    monkeypatch.setattr(SpaceService, "redeem_invite_token", _fake_redeem)
    resp = await client.post(
        "/api/spaces/join",
        json={
            "token": "tkn",
            "space_id": "sp-remote",
            "issuer_instance_id": "issuer-abc",
            "issuer_identity_pk": "aa" * 32,
            "issuer_keywrap_pk": "bb" * 32,
            "issuer_keywrap_sig": "c2ln",
            "issuer_proto_version": 29,
            "expires_at": "2026-12-01T00:00:00+00:00",
            "gfs": "https://relay.example.org",
        },
        headers=_auth(client._bob_token),
    )
    assert resp.status == 200
    hint = captured["bootstrap"]
    assert hint is not None
    assert hint.instance_id == "issuer-abc"
    assert hint.invite_token == "tkn"
    assert hint.space_id == "sp-remote"
    assert hint.identity_pk == "aa" * 32
    assert hint.keywrap_pk == "bb" * 32
    assert hint.keywrap_sig == "c2ln"
    assert hint.proto_version == 29
    assert hint.expires_at == "2026-12-01T00:00:00+00:00"
    assert hint.gfs_url == "https://relay.example.org"


async def test_join_without_the_key_block_sends_no_hint(client, monkeypatch):
    """An older code (or one missing any of the three key fields) redeems
    over the direct / mesh paths exactly as before — there is nothing to
    seal to, so no hint is built."""
    from socialhome.services.space_service import SpaceService

    captured: dict = {}

    async def _fake_redeem(
        self,
        token,
        *,
        user_id,
        issuer_instance_id=None,
        bootstrap=None,
        share_location=False,
    ):
        captured["bootstrap"] = bootstrap
        return {"space_id": "sp-remote", "role": "member"}

    monkeypatch.setattr(SpaceService, "redeem_invite_token", _fake_redeem)
    resp = await client.post(
        "/api/spaces/join",
        json={
            "token": "tkn",
            "issuer_instance_id": "issuer-abc",
            # key-wrap signature missing → not enough to seal safely
            "issuer_identity_pk": "aa" * 32,
            "issuer_keywrap_pk": "bb" * 32,
        },
        headers=_auth(client._bob_token),
    )
    assert resp.status == 200
    assert captured["bootstrap"] is None


async def test_join_relay_unavailable_maps_to_422(client, monkeypatch):
    """No connection server can carry the sealed blob → the user reads the
    reason, not a ten-second timeout."""
    from socialhome.services.gfs_envelope_sender import EnvelopeRelayUnavailable
    from socialhome.services.space_service import SpaceService

    async def _fake_redeem(
        self,
        token,
        *,
        user_id,
        issuer_instance_id=None,
        bootstrap=None,
        share_location=False,
    ):
        raise EnvelopeRelayUnavailable(
            "this GFS can't pass on invites yet",
        )

    monkeypatch.setattr(SpaceService, "redeem_invite_token", _fake_redeem)
    resp = await client.post(
        "/api/spaces/join",
        json={"token": "tkn", "issuer_instance_id": "issuer-abc"},
        headers=_auth(client._bob_token),
    )
    assert resp.status == 422
    body = await resp.json()
    assert body["error"]["code"] == "REDEEM_DENIED"
    assert "can't pass on invites yet" in body["error"]["detail"]


# ── Invite links: role, list, revoke ──────────────────────────────────


async def _a_space(client, name: str) -> str:
    r = await client.post(
        "/api/spaces",
        json={"name": name},
        headers=_auth(client._admin_token),
    )
    return (await r.json())["id"]


async def test_mint_invite_link_returns_the_full_shape(client):
    """201 carries everything the SPA renders: the seat, the counters,
    and the ``socialhome://invite#…`` code."""
    import base64
    import json

    r = await client.post(
        "/api/spaces",
        json={"name": "LinkShape", "space_type": "public"},
        headers=_auth(client._admin_token),
    )
    sid = (await r.json())["id"]
    resp = await client.post(
        f"/api/spaces/{sid}/invite-tokens",
        json={"role": "subscriber", "uses": 3},
        headers=_auth(client._admin_token),
    )
    assert resp.status == 201
    body = await resp.json()
    assert body["role"] == "subscriber"
    assert body["via"] == "gfs"
    assert body["uses_remaining"] == 3
    assert body["gfs"] is None
    assert body["created_by"] and body["created_at"] and body["expires_at"]
    blob = body["code"].split("#", 1)[1]
    decoded = json.loads(base64.urlsafe_b64decode(blob + "=" * (-len(blob) % 4)))
    assert decoded["token"] == body["token"]
    # The bootstrap block carries this household's REAL published
    # identity triple — the same one /gfs/info serves — so a stranger
    # can seal a redeem to us off a pasted code.
    db = client.app[_db_key]
    row = await db.fetchone(
        "SELECT identity_public_key, keywrap_public_key, keywrap_sig "
        "FROM instance_identity WHERE id='self'"
    )
    assert decoded["issuer_identity_pk"] == row["identity_public_key"]
    assert decoded["issuer_keywrap_pk"] == row["keywrap_public_key"]
    assert decoded["issuer_keywrap_sig"] == row["keywrap_sig"]


async def test_mint_invite_link_defaults_to_member(client):
    sid = await _a_space(client, "LinkDefault")
    resp = await client.post(
        f"/api/spaces/{sid}/invite-tokens",
        json={},
        headers=_auth(client._admin_token),
    )
    assert resp.status == 201
    assert (await resp.json())["role"] == "member"


async def test_mint_invite_link_rejects_owner_and_unknown_roles(client):
    sid = await _a_space(client, "LinkBadRole")
    for bad in ("owner", "superuser"):
        resp = await client.post(
            f"/api/spaces/{sid}/invite-tokens",
            json={"role": bad},
            headers=_auth(client._admin_token),
        )
        assert resp.status == 422, bad


async def test_list_invite_links_is_admin_only(client):
    sid = await _a_space(client, "LinkList")
    await _seat_local_member(client, sid, client._bob_token, client._bob_uid)
    r = await client.post(
        f"/api/spaces/{sid}/invite-tokens",
        json={},
        headers=_auth(client._admin_token),
    )
    token = (await r.json())["token"]
    listed = await client.get(
        f"/api/spaces/{sid}/invite-tokens",
        headers=_auth(client._admin_token),
    )
    assert listed.status == 200
    assert [t["token"] for t in (await listed.json())["tokens"]] == [token]
    # A plain member cannot read the space's bearer credentials.
    denied = await client.get(
        f"/api/spaces/{sid}/invite-tokens",
        headers=_auth(client._bob_token),
    )
    assert denied.status == 403


async def test_revoke_invite_link_is_204_and_idempotent(client):
    sid = await _a_space(client, "LinkRevoke")
    r = await client.post(
        f"/api/spaces/{sid}/invite-tokens",
        json={},
        headers=_auth(client._admin_token),
    )
    token = (await r.json())["token"]
    first = await client.delete(
        f"/api/spaces/{sid}/invite-tokens/{token}",
        headers=_auth(client._admin_token),
    )
    assert first.status == 204
    second = await client.delete(
        f"/api/spaces/{sid}/invite-tokens/{token}",
        headers=_auth(client._admin_token),
    )
    assert second.status == 204
    listed = await client.get(
        f"/api/spaces/{sid}/invite-tokens",
        headers=_auth(client._admin_token),
    )
    assert (await listed.json())["tokens"] == []


async def test_a_revoked_link_no_longer_joins(client):
    sid = await _a_space(client, "LinkDead")
    r = await client.post(
        f"/api/spaces/{sid}/invite-tokens",
        json={},
        headers=_auth(client._admin_token),
    )
    token = (await r.json())["token"]
    await client.delete(
        f"/api/spaces/{sid}/invite-tokens/{token}",
        headers=_auth(client._admin_token),
    )
    joined = await client.post(
        "/api/spaces/join",
        json={"token": token},
        headers=_auth(client._bob_token),
    )
    assert joined.status == 404


async def test_revoke_invite_link_is_admin_only(client):
    sid = await _a_space(client, "LinkRevokeAuth")
    await _seat_local_member(client, sid, client._bob_token, client._bob_uid)
    r = await client.post(
        f"/api/spaces/{sid}/invite-tokens",
        json={},
        headers=_auth(client._admin_token),
    )
    token = (await r.json())["token"]
    denied = await client.delete(
        f"/api/spaces/{sid}/invite-tokens/{token}",
        headers=_auth(client._bob_token),
    )
    assert denied.status == 403


async def test_mint_invite_link_rejects_an_unknown_connection_server(client):
    sid = await _a_space(client, "LinkNoGfs")
    resp = await client.post(
        f"/api/spaces/{sid}/invite-tokens",
        json={"publish_to_gfs": "gfs-nope"},
        headers=_auth(client._admin_token),
    )
    assert resp.status == 422
    listed = await client.get(
        f"/api/spaces/{sid}/invite-tokens",
        headers=_auth(client._admin_token),
    )
    assert (await listed.json())["tokens"] == []


async def test_mint_invite_link_reports_the_minted_total(client):
    """ "3 of 10 left" needs the total: ``uses_remaining`` is decremented
    in place, so it cannot be derived after the first redeem."""
    sid = await _a_space(client, "LinkCounts")
    r = await client.post(
        f"/api/spaces/{sid}/invite-tokens",
        json={"uses": 10},
        headers=_auth(client._admin_token),
    )
    body = await r.json()
    assert body["uses"] == 10
    assert body["uses_remaining"] == 10
    token = body["token"]
    joined = await client.post(
        "/api/spaces/join",
        json={"token": token},
        headers=_auth(client._bob_token),
    )
    assert joined.status == 200
    listed = await client.get(
        f"/api/spaces/{sid}/invite-tokens",
        headers=_auth(client._admin_token),
    )
    row = (await listed.json())["tokens"][0]
    assert row["uses"] == 10
    assert row["uses_remaining"] == 9


async def test_ttl_seconds_zero_means_never_expires(client):
    """The SPA sends ``0`` for "Never"; omitting the field takes the
    server default instead."""
    sid = await _a_space(client, "LinkTtl")
    never = await client.post(
        f"/api/spaces/{sid}/invite-tokens",
        json={"ttl_seconds": 0},
        headers=_auth(client._admin_token),
    )
    assert (await never.json())["expires_at"] is None
    default = await client.post(
        f"/api/spaces/{sid}/invite-tokens",
        json={},
        headers=_auth(client._admin_token),
    )
    assert (await default.json())["expires_at"] is not None


# ─── GET /api/invite-links/{token}/code ──────────────────────────────────


async def test_invite_link_code_is_public_and_returns_the_full_code(client):
    """The ``/join`` landing page's "wrong instance" fallback needs a code
    the RECEIVING household can actually bootstrap a redeem with — which
    means the issuer's keys and the connection-server URL, none of which
    the page can mint on its own. No Authorization header: the token is
    the credential, and whoever holds it can already redeem the link."""
    sid = await _invite_space(client)
    minted = await client.post(
        f"/api/spaces/{sid}/invite-tokens",
        json={"uses": 1},
        headers=_auth(client._admin_token),
    )
    token = (await minted.json())["token"]

    resp = await client.get(f"/api/invite-links/{token}/code")

    assert resp.status == 200
    body = await resp.json()
    assert body["code"].startswith("socialhome://invite#")
    # It is the same code the admin list hands out — one builder, so the
    # paste path and the /join path cannot drift.
    listed = await client.get(
        f"/api/spaces/{sid}/invite-tokens",
        headers=_auth(client._admin_token),
    )
    rows = (await listed.json())["tokens"]
    assert body["code"] == next(r for r in rows if r["token"] == token)["code"]


async def test_invite_link_code_404s_for_an_unknown_token(client):
    """A token that was never ours and one that has expired must be
    indistinguishable — otherwise this is a probe for which links a
    household has issued."""
    resp = await client.get("/api/invite-links/deadbeef" + "0" * 24 + "/code")
    assert resp.status == 404


async def test_invite_link_code_404s_once_the_link_is_revoked(client):
    sid = await _invite_space(client)
    minted = await client.post(
        f"/api/spaces/{sid}/invite-tokens",
        json={"uses": 1},
        headers=_auth(client._admin_token),
    )
    token = (await minted.json())["token"]
    assert (await client.get(f"/api/invite-links/{token}/code")).status == 200

    revoked = await client.delete(
        f"/api/spaces/{sid}/invite-tokens/{token}",
        headers=_auth(client._admin_token),
    )
    assert revoked.status in (200, 204)

    assert (await client.get(f"/api/invite-links/{token}/code")).status == 404


async def test_invite_link_code_404s_once_the_link_has_expired(client):
    import asyncio

    sid = await _invite_space(client)
    minted = await client.post(
        f"/api/spaces/{sid}/invite-tokens",
        json={"uses": 1, "ttl_seconds": 1},
        headers=_auth(client._admin_token),
    )
    token = (await minted.json())["token"]
    await asyncio.sleep(1.2)

    assert (await client.get(f"/api/invite-links/{token}/code")).status == 404


async def test_invite_link_code_is_rate_limited_per_ip(client):
    """An anonymous endpoint gets a budget. Not brute-force protection —
    a uuid4 token is not guessable — just ordinary shedding."""
    from socialhome.routes.spaces import INVITE_CODE_RATE_LIMIT

    # A room of phones behind one address opening one projected link.
    assert INVITE_CODE_RATE_LIMIT == 120
    sid = await _invite_space(client)
    minted = await client.post(
        f"/api/spaces/{sid}/invite-tokens",
        json={"uses": 1},
        headers=_auth(client._admin_token),
    )
    token = (await minted.json())["token"]

    statuses = [
        (await client.get(f"/api/invite-links/{token}/code")).status
        for _ in range(INVITE_CODE_RATE_LIMIT + 1)
    ]

    assert statuses[:INVITE_CODE_RATE_LIMIT] == [200] * INVITE_CODE_RATE_LIMIT
    assert statuses[-1] == 429


# ─── Publishing an invite link: the upstream's words stay upstream ───────


@pytest.mark.parametrize(
    "status,expected",
    [
        (403, "owner key"),
        (429, "too many requests"),
        (500, "couldn't publish the link right now"),
        (None, "couldn't publish the link right now"),
    ],
)
async def test_publish_failure_is_a_sentence_not_an_upstream_dump(
    client,
    caplog,
    status,
    expected,
):
    """The SPA was showing people this, verbatim, in a toast:

        GFS rejected invite (HTTP 403): {"error": "not the owner of this space"}

    Three problems. It is not a sentence anybody can act on; it leaks the
    upstream's error vocabulary into our UI, so a wording change over
    there changes what our users read; and it says nothing about what to
    DO. ``security.error_response`` says as much in its own docstring —
    "Pass a fixed string literal — never ``str(exc)`` directly". Map it
    per status class here, and keep the raw text where it is useful: the
    log.
    """
    import logging

    from socialhome.app_keys import space_service_key
    from socialhome.services.gfs_connection_service import GfsConnectionError

    sid = await _invite_space(client)
    svc = client.server.app[space_service_key]

    raw = 'GFS rejected invite (HTTP 403): {"error": "not the owner of this space"}'

    async def _boom(*a, **kw):
        raise GfsConnectionError(raw, status=status)

    from unittest.mock import patch

    with (
        patch.object(type(svc), "create_invite_link", side_effect=_boom),
        caplog.at_level(logging.WARNING),
    ):
        resp = await client.post(
            f"/api/spaces/{sid}/invite-tokens",
            json={"uses": 1, "publish_to_gfs": "gfs-1"},
            headers=_auth(client._admin_token),
        )

    assert resp.status == 422
    body = await resp.json()
    assert body["error"]["code"] == "GFS_PUBLISH_FAILED"
    message = body["error"]["detail"]
    assert expected in message
    # Not one word of the upstream's own text reaches the user…
    assert "HTTP 403" not in message
    assert "not the owner of this space" not in message
    # …but an operator can still find it.
    assert any(raw in r.getMessage() for r in caplog.records)


async def _bob_content_bells(client) -> list[dict]:
    # Rows are written by the delivery worker, after the request returns.
    await client.app[notification_delivery_key].drain()
    r = await client.get("/api/notifications", headers=_auth(client._bob_token))
    assert r.status == 200
    return [
        n
        for n in await r.json()
        if n["type"] in {"space_mention", "space_post_created", "space_comment_added"}
    ]


async def test_mentions_level_end_to_end_via_routes(client):
    """The 'Only @mentions' level delivers: a plain post stays silent, a
    post and a comment that @-mention bob each land one mention bell, and
    the members API hands the composer the token that resolves to him."""
    admin = _auth(client._admin_token)
    r = await client.post("/api/spaces", json={"name": "Fam"}, headers=admin)
    sid = (await r.json())["id"]
    await _seat_local_member(client, sid, client._bob_token, client._bob_uid)
    r = await client.put(
        f"/api/spaces/{sid}/notif-prefs",
        json={"level": "mentions"},
        headers=_auth(client._bob_token),
    )
    assert r.status == 200

    r = await client.get(f"/api/spaces/{sid}/members", headers=admin)
    tokens = {m["user_id"]: m["mention"] for m in await r.json()}
    assert tokens == {client._admin_uid: "pascal", client._bob_uid: "bob"}

    r = await client.post(
        f"/api/spaces/{sid}/posts",
        json={"type": "text", "content": "hi"},
        headers=admin,
    )
    assert r.status == 201
    assert await _bob_content_bells(client) == []

    r = await client.post(
        f"/api/spaces/{sid}/posts",
        json={"type": "text", "content": f"dinner @{tokens[client._bob_uid]}?"},
        headers=admin,
    )
    assert r.status == 201
    pid = (await r.json())["id"]
    bells = await _bob_content_bells(client)
    assert [(n["type"], n["title"]) for n in bells] == [
        ("space_mention", "Pascal mentioned you in Fam")
    ]

    r = await client.post(
        f"/api/spaces/{sid}/posts/{pid}/comments",
        json={"content": "@bob bring dessert"},
        headers=admin,
    )
    assert r.status == 201
    bells = await _bob_content_bells(client)
    assert [n["type"] for n in bells] == ["space_mention", "space_mention"]
    assert "comment" in bells[0]["title"]


async def test_members_mention_tokens_disambiguate_remote_and_label_household(
    client,
):
    """A remote ``bob`` next to the local ``bob``: each row carries a
    distinct qualified ``mention`` token that resolves back to exactly that
    member, and the remote row names its household for the picker."""
    db = client.app[_db_key]
    admin = _auth(client._admin_token)
    r = await client.post("/api/spaces", json={"name": "Mix"}, headers=admin)
    sid = (await r.json())["id"]
    await _seat_local_member(client, sid, client._bob_token, client._bob_uid)
    await db.enqueue(
        "INSERT INTO remote_instances(id, display_name, remote_identity_pk,"
        " key_self_to_remote, key_remote_to_self, remote_inbox_url,"
        " local_inbox_id, status, source) VALUES('peer-m', 'The Smiths', ?,"
        " 'k1', 'k2', 'https://peer-m/wh', 'wh-peer-m', 'confirmed', 'manual')",
        ("00" * 32,),
    )
    await db.enqueue(
        "INSERT INTO remote_users(user_id, instance_id, remote_username,"
        " display_name) VALUES('rbob9876543', 'peer-m', 'bob', 'Bob Smith')",
        (),
    )
    await db.enqueue(
        "INSERT INTO space_remote_members(space_id, instance_id, user_id,"
        " display_name) VALUES(?,?,?,?)",
        (sid, "peer-m", "rbob9876543", "Bob Smith"),
    )
    r = await client.get(f"/api/spaces/{sid}/members", headers=admin)
    rows = {m["user_id"]: m for m in await r.json()}
    local_tok = rows[client._bob_uid]["mention"]
    remote_tok = rows["rbob9876543"]["mention"]
    assert local_tok.startswith("bob@") and remote_tok == "bob@rbob98"
    assert rows["rbob9876543"]["household_name"] == "The Smiths"
    assert rows[client._bob_uid].get("household_name") is None

    space_svc = client.app[space_service_key]
    for uid, tok in ((client._bob_uid, local_tok), ("rbob9876543", remote_tok)):
        got = await space_svc._mentions().resolve(sid, f"@{tok} hi", author_id=None)
        assert [m.user_id for m in got] == [uid]
    # The bare, ambiguous token reaches nobody.
    assert await space_svc._mentions().resolve(sid, "@bob hi", author_id=None) == ()


async def test_allow_here_mention_toggle_and_here_end_to_end(client):
    """Owner/admin flips ``allow_here_mention`` via PATCH (a member gets
    403); with it on, the owner's @here pages a mentions-level member with
    one ``space_here`` bell, and a member's @here pages nobody."""
    admin = _auth(client._admin_token)
    bob = _auth(client._bob_token)
    r = await client.post("/api/spaces", json={"name": "Fam"}, headers=admin)
    sid = (await r.json())["id"]
    await _seat_local_member(client, sid, client._bob_token, client._bob_uid)
    r = await client.get(f"/api/spaces/{sid}", headers=bob)
    assert (await r.json())["allow_here_mention"] is False

    r = await client.patch(
        f"/api/spaces/{sid}", json={"allow_here_mention": True}, headers=bob
    )
    assert r.status == 403
    r = await client.patch(
        f"/api/spaces/{sid}", json={"allow_here_mention": True}, headers=admin
    )
    assert r.status == 200
    r = await client.get(f"/api/spaces/{sid}", headers=bob)
    assert (await r.json())["allow_here_mention"] is True
    # A non-bool value is ignored, not coerced.
    r = await client.patch(
        f"/api/spaces/{sid}", json={"allow_here_mention": "no"}, headers=admin
    )
    assert r.status == 200
    r = await client.get(f"/api/spaces/{sid}", headers=admin)
    assert (await r.json())["allow_here_mention"] is True

    r = await client.put(
        f"/api/spaces/{sid}/notif-prefs", json={"level": "mentions"}, headers=bob
    )
    assert r.status == 200
    r = await client.post(
        f"/api/spaces/{sid}/posts",
        json={"type": "text", "content": "@here dinner!"},
        headers=admin,
    )
    assert r.status == 201
    # Rows are written by the delivery worker, after the request returns.
    await client.app[notification_delivery_key].drain()
    notes = await (await client.get("/api/notifications", headers=bob)).json()
    bells = [
        (n["type"], n["title"])
        for n in notes
        if n["type"] in {"space_here", "space_post_created", "space_mention"}
    ]
    assert bells == [("space_here", "Pascal notified everyone in Fam")]

    # Bob (plain member) cannot page the admin.
    r = await client.put(
        f"/api/spaces/{sid}/notif-prefs", json={"level": "mentions"}, headers=admin
    )
    assert r.status == 200
    r = await client.post(
        f"/api/spaces/{sid}/posts",
        json={"type": "text", "content": "@here me too"},
        headers=bob,
    )
    assert r.status == 201
    await client.app[notification_delivery_key].drain()
    notes = await (await client.get("/api/notifications", headers=admin)).json()
    assert [
        n["type"]
        for n in notes
        if n["type"] in {"space_here", "space_post_created", "space_mention"}
    ] == []


# ── Space chat (GET /api/spaces/{id}/chat + /api/conversations/{id}/…) ───


async def _space_chat(client, sid: str, token: str) -> tuple[int, dict]:
    r = await client.get(f"/api/spaces/{sid}/chat", headers=_auth(token))
    return r.status, await r.json()


async def _chat_space(client, name: str = "Choir") -> str:
    r = await client.post(
        "/api/spaces", json={"name": name}, headers=_auth(client._admin_token)
    )
    assert r.status == 201, await r.text()
    return (await r.json())["id"]


async def test_space_chat_requires_auth(client):
    sid = await _chat_space(client)
    r = await client.get(f"/api/spaces/{sid}/chat")
    assert r.status == 401


async def test_space_members_talk_in_the_space_chat(client):
    sid = await _chat_space(client)
    await _seat_local_member(client, sid, client._bob_token, client._bob_uid)
    status, mine = await _space_chat(client, sid, client._admin_token)
    assert status == 200
    assert mine["enabled"] is True and mine["conversation_id"]
    assert mine["unread"] == 0 and mine["notif_level"] == "mentions"
    assert mine["muted_until"] is None and mine["last_read_at"]
    cid = mine["conversation_id"]
    status, bobs = await _space_chat(client, sid, client._bob_token)
    assert bobs["conversation_id"] == cid
    r = await client.post(
        f"/api/conversations/{cid}/messages",
        json={"content": "rehearsal at 7"},
        headers=_auth(client._bob_token),
    )
    assert r.status == 201, await r.text()
    mid = (await r.json())["id"]
    # A new seat hears only @-mentions, so its badge counts none of this…
    assert (await _space_chat(client, sid, client._admin_token))[1]["unread"] == 0
    # …and at "all" it counts every unread message.
    r = await client.put(
        f"/api/conversations/{cid}/notif-prefs",
        json={"level": "all"},
        headers=_auth(client._admin_token),
    )
    assert r.status == 200, await r.text()
    assert (await _space_chat(client, sid, client._admin_token))[1]["unread"] == 1
    r = await client.get(
        f"/api/conversations/{cid}/messages", headers=_auth(client._admin_token)
    )
    assert [m["content"] for m in await r.json()] == ["rehearsal at 7"]
    # Text only for now.
    r = await client.post(
        f"/api/conversations/{cid}/messages",
        json={"content": "x", "type": "image", "media_url": "api/media/a.webp"},
        headers=_auth(client._bob_token),
    )
    assert r.status == 422
    # Kept out of the DM inbox.
    r = await client.get("/api/conversations", headers=_auth(client._bob_token))
    assert cid not in {c["id"] for c in await r.json()}
    # The owner moderates: deletes bob's message; bob cannot delete hers.
    r = await client.post(
        f"/api/conversations/{cid}/messages",
        json={"content": "mine"},
        headers=_auth(client._admin_token),
    )
    owner_mid = (await r.json())["id"]
    r = await client.delete(
        f"/api/conversations/{cid}/messages/{owner_mid}",
        headers=_auth(client._bob_token),
    )
    assert r.status == 403
    r = await client.delete(
        f"/api/conversations/{cid}/messages/{mid}",
        headers=_auth(client._admin_token),
    )
    assert r.status == 200


async def test_space_chat_is_refused_to_non_members_and_unknown_spaces(client):
    """No seat → the space seat gate's 403 (an unknown id the same); the
    household admin passes the gate and an unknown id is the chat's 404."""
    sid = await _chat_space(client)
    status, _ = await _space_chat(client, sid, client._bob_token)
    assert status == 403
    status, _ = await _space_chat(client, "sp-nope", client._bob_token)
    assert status == 403
    status, _ = await _space_chat(client, "sp-nope", client._admin_token)
    assert status == 404
    cid = (await _space_chat(client, sid, client._admin_token))[1]["conversation_id"]
    r = await client.post(
        f"/api/conversations/{cid}/messages",
        json={"content": "let me in"},
        headers=_auth(client._bob_token),
    )
    assert r.status == 403


async def test_a_follower_reads_the_space_chat_but_never_posts(client):
    """P10 (owner 2026-11-26): a follower reads the chat like a member;
    ``can_post`` is False and a send is refused."""
    sid = await _create_subscribable_space(client, "Broadcast")
    r = await client.post(
        f"/api/spaces/{sid}/subscribe", headers=_auth(client._bob_token)
    )
    assert r.status in (200, 201), await r.text()
    cid = (await _space_chat(client, sid, client._admin_token))[1]["conversation_id"]
    await _say(client, cid, client._admin_token, "hello followers")
    status, follower = await _space_chat(client, sid, client._bob_token)
    assert status == 200
    assert follower["enabled"] is True and follower["can_post"] is False
    assert follower["conversation_id"] == cid
    r = await client.get(
        f"/api/conversations/{cid}/messages", headers=_auth(client._bob_token)
    )
    assert r.status == 200, await r.text()
    assert "hello followers" in await r.text()
    r = await client.post(
        f"/api/conversations/{cid}/messages",
        json={"content": "hi"},
        headers=_auth(client._bob_token),
    )
    assert r.status == 403


async def test_a_space_admin_turns_the_chat_off_and_on(client):
    sid = await _chat_space(client)
    assert (await _features(client, sid))["chat"] is True
    cid = (await _space_chat(client, sid, client._admin_token))[1]["conversation_id"]
    await _promote_bob_to_admin(client, sid)
    r = await client.patch(
        f"/api/spaces/{sid}",
        json={"features": {"chat": False}},
        headers=_auth(client._bob_token),
    )
    assert r.status == 200, await r.text()
    assert (await _features(client, sid))["chat"] is False
    status, off = await _space_chat(client, sid, client._admin_token)
    assert status == 200 and off["enabled"] is False
    r = await client.post(
        f"/api/conversations/{cid}/messages",
        json={"content": "hi"},
        headers=_auth(client._admin_token),
    )
    assert r.status == 403
    assert (await r.json())["error"]["code"] == "FEATURE_DISABLED"
    r = await client.patch(
        f"/api/spaces/{sid}",
        json={"features": {"chat": True}},
        headers=_auth(client._bob_token),
    )
    assert r.status == 200
    status, on = await _space_chat(client, sid, client._admin_token)
    assert on["enabled"] is True and on["conversation_id"] == cid


async def test_space_chat_roster_names_seats_on_other_households(client):
    """The chat keeps no remote seats: its roster (names + @-tokens for the
    composer) folds in the space's seats on other households — a follower's
    too (P10: it reads the chat and may be mentioned)."""
    sid = await _chat_space(client)
    db = client.app[_db_key]
    await db.enqueue(
        "INSERT INTO remote_instances"
        "(id, display_name, remote_identity_pk, key_self_to_remote,"
        " key_remote_to_self, remote_inbox_url, local_inbox_id, status,"
        " source) VALUES(?,?,?,?,?,?,?,?,?)",
        (
            "peer-b",
            "Peer B",
            "00" * 32,
            "k1",
            "k2",
            "https://b/wh",
            "wh-b",
            "confirmed",
            "manual",
        ),
    )
    for uid, name, role in (
        ("uid-jack", "Jack", "member"),
        ("uid-fan", "Fan", "subscriber"),
    ):
        await db.enqueue(
            "INSERT INTO space_remote_members"
            "(space_id, instance_id, user_id, user_pk, display_name, role)"
            " VALUES(?,?,?,?,?,?)",
            (sid, "peer-b", uid, "pk", name, role),
        )
    await db.enqueue(
        "INSERT INTO remote_users"
        "(user_id, instance_id, remote_username, display_name,"
        " synced_at, deprovisioned_at)"
        " VALUES(?,?,?,?, datetime('now'), NULL)",
        ("uid-jack", "peer-b", "jack", "Jack Remote"),
    )
    cid = (await _space_chat(client, sid, client._admin_token))[1]["conversation_id"]
    r = await client.get(
        f"/api/conversations/{cid}/members", headers=_auth(client._admin_token)
    )
    assert r.status == 200, await r.text()
    rows = {m["user_id"]: m for m in await r.json()}
    assert "uid-fan" in rows
    jack = rows["uid-jack"]
    assert jack["display_name"] == "Jack Remote"
    assert jack["instance_id"] == "peer-b"
    assert jack["household_name"] == "Peer B"
    assert jack["mention"] == "jack"


# ── Rate limits on /api/spaces ─────────────────────────────────────────────


async def test_opening_many_spaces_in_a_minute_is_not_rate_limited(client):
    """Opening one space costs ~10 ``/api/spaces/...`` requests; under the
    60/min default the ~6th space opened in a minute got 429 (the chat
    summary among them). Reads now share a 600/min bucket."""
    sid = await _chat_space(client)
    headers = _auth(client._admin_token)
    statuses = [
        (await client.get(f"/api/spaces/{sid}", headers=headers)).status
        for _ in range(70)
    ]
    assert statuses.count(200) == 70


async def test_space_writes_keep_their_tight_limits(client):
    """The loose read bucket doesn't loosen create or ban: create (same path
    as the list) has its own method rule, ban its 5/min glob."""
    headers = _auth(client._admin_token)
    created = [
        (
            await client.post("/api/spaces", json={"name": f"S{i}"}, headers=headers)
        ).status
        for i in range(21)
    ]
    assert created[:20] == [201] * 20
    assert created[20] == 429
    # Listing still works: a read isn't the create bucket.
    assert (await client.get("/api/spaces", headers=headers)).status == 200
    bans = [
        (
            await client.post(
                "/api/spaces/sp-x/ban", json={"user_id": "nobody"}, headers=headers
            )
        ).status
        for _ in range(6)
    ]
    assert 429 not in bans[:5]
    assert bans[5] == 429


async def test_space_chat_roster_is_refused_to_non_members(client):
    """The roster names people on other households: only the space's
    seats read it — a non-member gets 403, a follower reads it (P10)."""
    sid = await _create_subscribable_space(client, "Broadcast roster")
    cid = (await _space_chat(client, sid, client._admin_token))[1]["conversation_id"]
    path = f"/api/conversations/{cid}/members"
    r = await client.get(path, headers=_auth(client._bob_token))
    assert r.status == 403
    r = await client.post(
        f"/api/spaces/{sid}/subscribe", headers=_auth(client._bob_token)
    )
    assert r.status in (200, 201), await r.text()
    r = await client.get(path, headers=_auth(client._bob_token))
    assert r.status == 200
    r = await client.get(path, headers=_auth(client._admin_token))
    assert r.status == 200


# ── Space chat unread for the spaces list (GET /api/spaces/chat-unread) ──


async def _chat_unread(client, token: str) -> dict:
    r = await client.get("/api/spaces/chat-unread", headers=_auth(token))
    assert r.status == 200, await r.text()
    return (await r.json())["spaces"]


async def _say(client, cid: str, token: str, content: str) -> str:
    r = await client.post(
        f"/api/conversations/{cid}/messages",
        json={"content": content},
        headers=_auth(token),
    )
    assert r.status == 201, await r.text()
    return (await r.json())["id"]


async def test_space_chat_unread_requires_auth(client):
    r = await client.get("/api/spaces/chat-unread")
    assert r.status == 401


async def test_space_chat_unread_counts_per_space_by_level_and_mute(client):
    choir = await _chat_space(client, "Choir")
    band = await _chat_space(client, "Band")
    for sid in (choir, band):
        await _seat_local_member(client, sid, client._bob_token, client._bob_uid)
    # A chat nobody opened yet has no seat: absent, not "0".
    assert await _chat_unread(client, client._bob_token) == {}
    choir_cid = (await _space_chat(client, choir, client._bob_token))[1][
        "conversation_id"
    ]
    band_cid = (await _space_chat(client, band, client._bob_token))[1][
        "conversation_id"
    ]
    await _say(client, choir_cid, client._admin_token, "rehearsal moved")
    await _say(client, choir_cid, client._admin_token, "@bob can you open up?")
    await _say(client, band_cid, client._admin_token, "gig on friday")
    got = await _chat_unread(client, client._bob_token)
    # Space chats start at "Only @mentions": only the mention counts.
    assert got == {
        choir: {"unread": 1, "notif_level": "mentions", "muted_until": None},
        band: {"unread": 0, "notif_level": "mentions", "muted_until": None},
    }
    # The sender's own messages never count for her.
    assert (await _chat_unread(client, client._admin_token))[choir]["unread"] == 0
    r = await client.put(
        f"/api/conversations/{band_cid}/notif-prefs",
        json={"level": "all"},
        headers=_auth(client._bob_token),
    )
    assert r.status == 200
    assert (await _chat_unread(client, client._bob_token))[band]["unread"] == 1
    # Muted: the dot goes, the mute is reported.
    r = await client.put(
        f"/api/conversations/{choir_cid}/mute",
        json={"duration": "forever"},
        headers=_auth(client._bob_token),
    )
    assert r.status == 200, await r.text()
    choir_row = (await _chat_unread(client, client._bob_token))[choir]
    assert choir_row["unread"] == 0 and choir_row["muted_until"]
    # Reading the chat clears it — receipts on or off.
    r = await client.post(
        f"/api/conversations/{band_cid}/read",
        json={"receipt": False},
        headers=_auth(client._bob_token),
    )
    assert r.status == 200
    assert (await _chat_unread(client, client._bob_token))[band]["unread"] == 0


async def test_space_chat_unread_leaves_out_chat_off_not_followers(client):
    sid = await _chat_space(client)
    await _seat_local_member(client, sid, client._bob_token, client._bob_uid)
    cid = (await _space_chat(client, sid, client._bob_token))[1]["conversation_id"]
    await _say(client, cid, client._admin_token, "@bob hi")
    assert (await _chat_unread(client, client._bob_token))[sid]["unread"] == 1
    r = await client.patch(
        f"/api/spaces/{sid}",
        json={"features": {"chat": False}},
        headers=_auth(client._admin_token),
    )
    assert r.status == 200, await r.text()
    assert await _chat_unread(client, client._bob_token) == {}

    broadcast = await _create_subscribable_space(client, "Broadcast")
    r = await client.post(
        f"/api/spaces/{broadcast}/subscribe", headers=_auth(client._bob_token)
    )
    assert r.status in (200, 201), await r.text()
    await _space_chat(client, broadcast, client._admin_token)
    # P10: a follower reads the chat, so its unread counts like a member's.
    await _space_chat(client, broadcast, client._bob_token)
    assert broadcast in await _chat_unread(client, client._bob_token)


async def test_archived_space_chat_reads_and_deletes_but_refuses_writes(client):
    """The SPA's read-only chat mirrors this: an archived space's chat
    still reads, marks read and deletes, but refuses posts, edits and
    reactions."""
    sid = await _chat_space(client)
    cid = (await _space_chat(client, sid, client._admin_token))[1]["conversation_id"]
    mid = await _say(client, cid, client._admin_token, "before")
    admin = _auth(client._admin_token)
    r = await client.post(f"/api/spaces/{sid}/archive", headers=admin)
    assert r.status == 200, await r.text()
    r = await client.post(
        f"/api/conversations/{cid}/messages", json={"content": "x"}, headers=admin
    )
    assert r.status == 403
    r = await client.patch(
        f"/api/conversations/{cid}/messages/{mid}",
        json={"content": "edited"},
        headers=admin,
    )
    assert r.status == 403
    r = await client.put(
        f"/api/conversations/{cid}/messages/{mid}/reactions/%F0%9F%91%8D",
        headers=admin,
    )
    assert r.status == 403
    r = await client.get(f"/api/conversations/{cid}/messages", headers=admin)
    assert r.status == 200
    r = await client.post(f"/api/conversations/{cid}/read", headers=admin)
    assert r.status == 200
    r = await client.delete(f"/api/conversations/{cid}/messages/{mid}", headers=admin)
    assert r.status == 200


# ── Global spaces: listed on the GFSs the owner picks ─────────────────────


class _GfsResp:
    def __init__(self, status: int = 200) -> None:
        self.status = status

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def json(self):
        return {"status": "active"}


class _GfsSession:
    def __init__(self) -> None:
        self.urls: list[str] = []

    def post(self, url, **kw):
        self.urls.append(url)
        return _GfsResp()

    def get(self, url, **kw):
        self.urls.append(url)
        return _GfsResp()


async def _connect_gfs(client, *gfs_ids: str) -> _GfsSession:
    repo = SqliteGfsConnectionRepo(client.app[_db_key])
    for gfs_id in gfs_ids:
        await repo.save(
            GfsConnection(
                id=gfs_id,
                gfs_instance_id=f"inst-{gfs_id}",
                display_name=f"GFS {gfs_id}",
                public_key=(gfs_id.encode().hex() * 32)[:64],
                inbox_url=f"https://{gfs_id}.example",
                status="active",
                paired_at="2026-10-01T00:00:00+00:00",
            )
        )
    session = _GfsSession()
    client.app[gfs_connection_service_key]._http_client = session
    return session


async def test_create_global_space_lists_on_the_chosen_gfs(client):
    session = await _connect_gfs(client, "g1", "g2")
    r = await client.post(
        "/api/spaces",
        json={"name": "Chess", "space_type": "global", "gfs_ids": ["g1"]},
        headers=_auth(client._admin_token),
    )
    assert r.status == 201
    sid = (await r.json())["id"]
    assert [u for u in session.urls if "/publish" in u] == [
        f"https://g1.example/gfs/spaces/{sid}/publish"
    ]
    body = await (
        await client.get(f"/api/spaces/{sid}", headers=_auth(client._admin_token))
    ).json()
    assert body["gfs_servers"] == [
        {"display_name": "GFS g1", "inbox_url": "https://g1.example", "connected": True}
    ]
    assert body["gfs_unlisted"] is False


async def test_create_global_space_needs_a_gfs_choice(client):
    session = await _connect_gfs(client, "g1")
    r = await client.post(
        "/api/spaces",
        json={"name": "Chess", "space_type": "global"},
        headers=_auth(client._admin_token),
    )
    assert r.status == 422
    assert (await r.json())["error"]["code"] == "GFS_SELECTION_REQUIRED"
    r = await client.post(
        "/api/spaces",
        json={"name": "Chess", "space_type": "global", "gfs_ids": ["nope"]},
        headers=_auth(client._admin_token),
    )
    assert r.status == 422
    body = await r.json()
    assert body["error"]["code"] == "GFS_SELECTION_INVALID"
    assert body["error"]["params"] == {"reason": "unknown"}
    assert session.urls == []
    spaces = await (
        await client.get("/api/spaces", headers=_auth(client._admin_token))
    ).json()
    assert spaces == []


@pytest.mark.security
async def test_create_public_space_with_gfs_ids_is_refused(client):
    session = await _connect_gfs(client, "g1")
    r = await client.post(
        "/api/spaces",
        json={"name": "Club", "space_type": "public", "gfs_ids": ["g1"]},
        headers=_auth(client._admin_token),
    )
    assert r.status == 422
    assert (await r.json())["error"]["params"] == {"reason": "not_global"}
    assert session.urls == []


async def test_get_space_flags_global_not_listed(client):
    """With no GFS connected a global space is created listed nowhere; GET
    says so. Any other tier carries no list."""
    r = await client.post(
        "/api/spaces",
        json={"name": "Lonely", "space_type": "global"},
        headers=_auth(client._admin_token),
    )
    sid = (await r.json())["id"]
    body = await (
        await client.get(f"/api/spaces/{sid}", headers=_auth(client._admin_token))
    ).json()
    assert body["gfs_servers"] == []
    assert body["gfs_unlisted"] is True
    r = await client.post(
        "/api/spaces",
        json={"name": "Club", "space_type": "public"},
        headers=_auth(client._admin_token),
    )
    sid = (await r.json())["id"]
    body = await (
        await client.get(f"/api/spaces/{sid}", headers=_auth(client._admin_token))
    ).json()
    assert body["gfs_servers"] is None
    assert body["gfs_unlisted"] is False


async def test_tier_proposal_into_global_lists_on_the_chosen_gfs(client):
    session = await _connect_gfs(client, "g1", "g2")
    r = await client.post(
        "/api/spaces",
        json={"name": "Club", "space_type": "public"},
        headers=_auth(client._admin_token),
    )
    sid = (await r.json())["id"]
    r = await client.post(
        f"/api/spaces/{sid}/proposals",
        json={"action": "set_public_tier", "space_type": "global", "gfs_ids": ["g2"]},
        headers=_auth(client._admin_token),
    )
    assert r.status == 200
    assert (await r.json())["proposal"]["status"] == "executed"
    assert [u for u in session.urls if "/publish" in u] == [
        f"https://g2.example/gfs/spaces/{sid}/publish"
    ]
    body = await (
        await client.get(f"/api/spaces/{sid}", headers=_auth(client._admin_token))
    ).json()
    assert body["space_type"] == "global"
    assert [s["inbox_url"] for s in body["gfs_servers"]] == ["https://g2.example"]


async def test_tier_proposal_with_an_unknown_gfs_is_refused(client):
    await _connect_gfs(client, "g1")
    r = await client.post(
        "/api/spaces",
        json={"name": "Club", "space_type": "public"},
        headers=_auth(client._admin_token),
    )
    sid = (await r.json())["id"]
    r = await client.post(
        f"/api/spaces/{sid}/proposals",
        json={
            "action": "set_public_tier",
            "space_type": "global",
            "gfs_ids": ["nope"],
        },
        headers=_auth(client._admin_token),
    )
    assert r.status == 422
    assert (await r.json())["error"]["code"] == "GFS_SELECTION_INVALID"


@pytest.mark.security
async def test_get_space_hides_the_gfs_list_from_non_members(client):
    """Which GFSs list a space is the members' business: a local user who
    is not a member sees only the global space's landing fields — no
    GFS list."""
    await _connect_gfs(client, "g1")
    r = await client.post(
        "/api/spaces",
        json={"name": "Chess", "space_type": "global", "gfs_ids": ["g1"]},
        headers=_auth(client._admin_token),
    )
    sid = (await r.json())["id"]
    body = await (
        await client.get(f"/api/spaces/{sid}", headers=_auth(client._bob_token))
    ).json()
    assert body["id"] == sid
    assert "gfs_servers" not in body
    assert "gfs_unlisted" not in body


async def test_local_invites_carry_the_space_landing_fields(client):
    """The pending-invite banner showed the raw space id ("502481f7…
    from Tobi") because ``GET /api/local_invites`` carried no name. The
    invitee now gets the landing fields of the space they are invited to
    — name, emoji, description, signed icon URL, member count — plus the
    inviter's display name."""
    r = await client.post(
        "/api/spaces",
        json={
            "name": "Board game night",
            "emoji": "🎲",
            "description": "Fridays at Tobi's",
        },
        headers=_auth(client._admin_token),
    )
    sid = (await r.json())["id"]
    form = aiohttp.FormData()
    form.add_field("file", _TINY_PNG, filename="x.png", content_type="image/png")
    up = await client.post(
        f"/api/spaces/{sid}/icon", data=form, headers=_auth(client._admin_token)
    )
    assert up.status == 200
    r2 = await client.post(
        f"/api/spaces/{sid}/members",
        json={"user_id": client._bob_uid},
        headers=_auth(client._admin_token),
    )
    invitation_id = (await r2.json())["invitation_id"]

    r3 = await client.get("/api/local_invites", headers=_auth(client._bob_token))
    assert r3.status == 200
    (inv,) = [i for i in await r3.json() if i["invitation_id"] == invitation_id]
    assert inv["space_id"] == sid
    assert inv["space_name"] == "Board game night"
    assert inv["space_emoji"] == "🎲"
    assert inv["space_description"] == "Fridays at Tobi's"
    assert inv["member_count"] == 1
    assert inv["invited_by_display_name"] == "Pascal"
    assert inv["space_icon_url"].startswith(f"api/spaces/{sid}/icon?v=")
    assert "sig=" in inv["space_icon_url"]
    # The signed icon URL is fetchable by the invitee (not yet a member).
    icon = await client.get("/" + inv["space_icon_url"])
    assert icon.status == 200
    # Nothing beyond the landing fields: no roster, no config.
    assert set(inv) == {
        "invitation_id",
        "space_id",
        "invited_by",
        "invited_by_display_name",
        "expires_at",
        "created_at",
        "space_name",
        "space_emoji",
        "space_description",
        "space_icon_url",
        "member_count",
    }

    # Only the invitee sees it — the inviting admin's own inbox is empty.
    r4 = await client.get("/api/local_invites", headers=_auth(client._admin_token))
    assert all(i["invitation_id"] != invitation_id for i in await r4.json())


async def test_local_invites_without_icon_has_null_icon_url(client):
    r = await client.post(
        "/api/spaces",
        json={"name": "Plain"},
        headers=_auth(client._admin_token),
    )
    sid = (await r.json())["id"]
    await client.post(
        f"/api/spaces/{sid}/members",
        json={"user_id": client._bob_uid},
        headers=_auth(client._admin_token),
    )
    r2 = await client.get("/api/local_invites", headers=_auth(client._bob_token))
    (inv,) = [i for i in await r2.json() if i["space_id"] == sid]
    assert inv["space_name"] == "Plain"
    assert inv["space_icon_url"] is None
    assert inv["space_emoji"] is None


async def test_the_space_detail_says_whether_we_stand_in_for_the_host(client):
    """The SPA's GFS notice marks a missing GFS as needed only for a
    household that can act for the space's host: hosted elsewhere, the
    owner lets admins act for them, and we hold the space's signing seed."""
    r = await client.post(
        "/api/spaces",
        json={"name": "Stand-in space"},
        headers=_auth(client._admin_token),
    )
    sid = (await r.json())["id"]

    async def stands_in() -> bool:
        resp = await client.get(
            f"/api/spaces/{sid}", headers=_auth(client._admin_token)
        )
        assert resp.status == 200, await resp.text()
        return (await resp.json())["stands_in_for_host"]

    # Our own space: we ARE the host.
    assert await stands_in() is False
    resp = await client.patch(
        f"/api/spaces/{sid}",
        json={"features": {"delegated_admin_authority": True}},
        headers=_auth(client._admin_token),
    )
    assert resp.status == 200, await resp.text()
    repo = client.app[space_repo_key]
    if await repo.get_space_seed(sid) is None:
        await repo.set_space_seed(sid, b"\x07" * 32)
    assert await stands_in() is False
    await client.app[_db_key].enqueue(
        "UPDATE spaces SET owner_instance_id='some-other-household' WHERE id=?",
        (sid,),
    )
    # Hosted elsewhere, delegation on, seed held: we stand in.
    assert await stands_in() is True
    # Without the seed we only forward.
    await repo.clear_space_seed(sid)
    assert await stands_in() is False


async def test_the_space_detail_says_when_the_household_must_connect_a_gfs(
    client, monkeypatch
):
    """v_97 — the Connect prompt: a GFS space hosted elsewhere while this
    household holds no ``channel_ring`` connection to one of its GFSs."""
    r = await client.post(
        "/api/spaces",
        json={"name": "Switching space", "space_type": "private"},
        headers=_auth(client._admin_token),
    )
    sid = (await r.json())["id"]

    async def needed() -> bool:
        resp = await client.get(
            f"/api/spaces/{sid}", headers=_auth(client._admin_token)
        )
        assert resp.status == 200, await resp.text()
        return (await resp.json())["gfs_connect_needed"]

    async def no_ring(self, only=None):
        return False

    monkeypatch.setattr(GfsConnectionService, "ring_connected", no_ring)
    # Our own space: its people are on the host.
    assert await needed() is False
    await client.app[_db_key].enqueue(
        "UPDATE spaces SET owner_instance_id='some-other-household' WHERE id=?",
        (sid,),
    )
    # A mesh space hosted elsewhere: nothing to connect.
    assert await needed() is False
    await client.app[_db_key].enqueue(
        "UPDATE spaces SET space_type='global' WHERE id=?", (sid,)
    )
    assert await needed() is True

    async def ring(self, only=None):
        return True

    monkeypatch.setattr(GfsConnectionService, "ring_connected", ring)
    assert await needed() is False
