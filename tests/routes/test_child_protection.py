"""HTTP tests for /api/cp/* (child protection)."""

from __future__ import annotations

import pytest

from socialhome import app_keys as K
from socialhome.auth import sha256_token_hash
from socialhome.services.child_protection_service import GuardianRequiredError

from .conftest import _auth
from .test_space_read_gate import _add_user, _seat
from .test_space_read_gate import _seed_space as _seed_rg_space


async def _seed_minor(client, *, username: str = "lila", uid: str = "lila-id"):
    db = client._db
    await db.enqueue(
        "INSERT INTO users(username, user_id, display_name, is_admin) VALUES(?,?,?,0)",
        (username, uid, username.title()),
    )


async def _seed_space(client, *, sid: str = "sp-1"):
    await client._db.enqueue(
        "INSERT INTO spaces(id, name, owner_instance_id, owner_username,"
        " identity_public_key) VALUES(?, 'X', 'inst', 'admin', ?)",
        (sid, "ab" * 32),
    )


# ─── Auth ────────────────────────────────────────────────────────────────


async def test_update_protection_unauth_401(client):
    r = await client.post(
        "/api/cp/users/lila/protection",
        json={"enabled": True, "declared_age": 12},
    )
    assert r.status_code == 401


async def test_get_age_gate_unauth_401(client):
    r = await client.get("/api/cp/spaces/sp-1/age-gate")
    assert r.status_code == 401


# ─── Protection toggle ──────────────────────────────────────────────────


async def test_enable_protection_admin_204(client):
    await _seed_minor(client)
    r = await client.post(
        "/api/cp/users/lila/protection",
        json={"enabled": True, "declared_age": 12},
        headers=_auth(client._tok),
    )
    assert r.status_code == 204


async def test_enable_protection_missing_age_422(client):
    await _seed_minor(client)
    r = await client.post(
        "/api/cp/users/lila/protection",
        json={"enabled": True},
        headers=_auth(client._tok),
    )
    assert r.status_code == 422


async def test_enable_protection_invalid_age_422(client):
    await _seed_minor(client)
    r = await client.post(
        "/api/cp/users/lila/protection",
        json={"enabled": True, "declared_age": 25},
        headers=_auth(client._tok),
    )
    assert r.status_code == 422


async def test_enable_protection_bad_json_400(client):
    r = await client.post(
        "/api/cp/users/lila/protection",
        content="bad",
        headers={**_auth(client._tok), "Content-Type": "application/json"},
    )
    assert r.status_code == 400


async def test_enable_protection_non_admin_403(client):
    await _seed_minor(client)
    db = client._db
    await db.enqueue(
        "INSERT INTO users(username, user_id, display_name, is_admin)"
        " VALUES('mom', 'mom-id', 'Mom', 0)",
    )
    raw = "mom-tok"
    await db.enqueue(
        "INSERT INTO api_tokens(token_id, user_id, label, token_hash)"
        " VALUES('tm', 'mom-id', 't', ?)",
        (sha256_token_hash(raw),),
    )
    r = await client.post(
        "/api/cp/users/lila/protection",
        json={"enabled": True, "declared_age": 12},
        headers=_auth(raw),
    )
    assert r.status_code == 403


async def test_disable_protection_204(client):
    await _seed_minor(client)
    # enable first
    r = await client.post(
        "/api/cp/users/lila/protection",
        json={"enabled": True, "declared_age": 12},
        headers=_auth(client._tok),
    )
    assert r.status_code == 204
    r = await client.post(
        "/api/cp/users/lila/protection",
        json={"enabled": False},
        headers=_auth(client._tok),
    )
    assert r.status_code == 204


async def _admin_named(
    client, username: str, uid: str, *, state="active", protected=False
):
    """An admin with a token. ``protected`` builds a row that is both — only
    a legacy row (from before migration 0167) can be: it is inserted so."""
    await client._db.enqueue(
        "INSERT INTO users(username, user_id, display_name, is_admin, state,"
        " child_protection_enabled, is_minor, declared_age)"
        " VALUES(?,?,?,1,?,?,?,?)",
        (
            username,
            uid,
            username,
            state,
            int(protected),
            int(protected),
            15 if protected else None,
        ),
    )
    await client._db.enqueue(
        "INSERT INTO api_tokens(token_id, user_id, label, token_hash) VALUES(?,?,?,?)",
        (f"t-{uid}", uid, "t", sha256_token_hash(f"{uid}-tok")),
    )
    return f"{uid}-tok"


async def test_protecting_an_admin_says_to_remove_the_admin_rights_422(client):
    await _seed_minor(client)
    await client._db.enqueue("UPDATE users SET is_admin=1 WHERE user_id='lila-id'")
    r = await client.post(
        "/api/cp/users/lila/protection",
        json={"enabled": True, "declared_age": 12},
        headers=_auth(client._tok),
    )
    assert r.status_code == 422
    assert "remove the admin rights" in r.json()["error"]["detail"]


async def test_a_protected_admin_cannot_lift_protection_403(client):
    """Fable: a protected admin turned their own protection off (and so
    their guardians' blocks) — or another child's."""
    await _seed_minor(client)
    await _protect_lila(client)
    boss = await _admin_named(client, "boss", "boss-id", protected=True)
    for username in ("boss", "lila"):
        r = await client.post(
            f"/api/cp/users/{username}/protection",
            json={"enabled": False},
            headers=_auth(boss),
        )
        assert r.status_code == 403
    rows = await client._db.fetchall(
        "SELECT child_protection_enabled FROM users WHERE username IN ('boss','lila')"
    )
    assert [r["child_protection_enabled"] for r in rows] == [1, 1]


async def test_a_protected_admin_cannot_add_or_remove_a_guardian_403(client):
    await _seed_minor(client)
    await _seed_minor(client, username="mom", uid="mom-id")
    await _seed_minor(client, username="dad", uid="dad-id")
    await _protect_lila(client)
    await client._db.enqueue(
        "INSERT INTO cp_guardians(minor_user_id, guardian_user_id, granted_by)"
        " VALUES('lila-id', 'mom-id', 'x')"
    )
    boss = await _admin_named(client, "boss", "boss-id", protected=True)
    r = await client.delete(
        "/api/cp/users/lila-id/guardians/mom-id", headers=_auth(boss)
    )
    assert r.status_code == 403
    r = await client.post("/api/cp/users/lila-id/guardians/dad-id", headers=_auth(boss))
    assert r.status_code == 403
    rows = await client._db.fetchall("SELECT guardian_user_id FROM cp_guardians")
    assert [r["guardian_user_id"] for r in rows] == ["mom-id"]


async def test_guardian_and_minor_lists_take_an_unprotected_active_admin(client):
    """Fable: the two CP lists gated on the session's admin flag; they take
    the CP admin rule (an active admin who is not protected) like the rest,
    and the subject and guardian keep their own reads."""
    await _seed_minor(client)
    await _seed_minor(client, username="mom", uid="mom-id")
    await _protect_lila(client)
    await client._db.enqueue(
        "INSERT INTO cp_guardians(minor_user_id, guardian_user_id, granted_by)"
        " VALUES('lila-id', 'mom-id', 'x')"
    )
    legacy = await _admin_named(client, "boss", "boss-id", protected=True)
    gone = await _admin_named(client, "ex", "ex-id", state="inactive")
    paths = ("/api/cp/users/lila-id/guardians", "/api/cp/minors?guardian_id=mom-id")
    for path in paths:
        r = await client.get(path, headers=_auth(legacy))
        assert r.status_code == 403, path
        r = await client.get(path, headers=_auth(gone))
        assert r.status_code in (401, 403), path
        r = await client.get(path, headers=_auth(client._tok))
        assert r.status_code == 200, path
    # The service alone decides, whatever the session's admin flag says:
    # the subject and the guardian keep their own reads.
    svc = client.server.app[K.child_protection_service_key]
    with pytest.raises(GuardianRequiredError):
        await svc.list_guardians_for("lila-id", actor_user_id="ex-id")
    assert await svc.list_guardians_for("lila-id", actor_user_id="lila-id") == [
        "mom-id"
    ]
    assert await svc.list_minors_for("mom-id", actor_user_id="mom-id") == ["lila-id"]


# ─── Guardians ───────────────────────────────────────────────────────────


async def _protect_lila(client) -> None:
    await client._db.enqueue(
        "UPDATE users SET child_protection_enabled=1, is_minor=1,"
        " declared_age=12 WHERE user_id='lila-id'"
    )


async def test_add_guardian_to_an_unprotected_account_422(client):
    """A guardian only for a protected account (migration 0165)."""
    await _seed_minor(client)
    await _seed_minor(client, username="mom", uid="mom-id")
    r = await client.post(
        "/api/cp/users/lila-id/guardians/mom-id",
        headers=_auth(client._tok),
    )
    assert r.status_code == 422
    r = await client.get("/api/cp/users/lila-id/guardians", headers=_auth(client._tok))
    assert r.json()["guardians"] == []


async def test_add_guardian_admin_204(client):
    await _seed_minor(client)
    await _seed_minor(client, username="mom", uid="mom-id")
    await _protect_lila(client)
    r = await client.post(
        "/api/cp/users/lila-id/guardians/mom-id",
        headers=_auth(client._tok),
    )
    assert r.status_code == 204


async def test_list_guardians_admin_sees_all(client):
    await _seed_minor(client)
    await _seed_minor(client, username="mom", uid="mom-id")
    await _protect_lila(client)
    r = await client.post(
        "/api/cp/users/lila-id/guardians/mom-id",
        headers=_auth(client._tok),
    )
    assert r.status_code == 204
    r = await client.get(
        "/api/cp/users/lila-id/guardians",
        headers=_auth(client._tok),
    )
    assert r.status_code == 200
    assert r.json()["guardians"] == ["mom-id"]


async def test_remove_guardian_204(client):
    await _seed_minor(client)
    await _seed_minor(client, username="mom", uid="mom-id")
    await _protect_lila(client)
    await client.post(
        "/api/cp/users/lila-id/guardians/mom-id",
        headers=_auth(client._tok),
    )
    r = await client.delete(
        "/api/cp/users/lila-id/guardians/mom-id",
        headers=_auth(client._tok),
    )
    assert r.status_code == 204


# ─── Per-minor blocks ────────────────────────────────────────────────────


async def test_block_for_minor_requires_guardian_403(client):
    await _seed_minor(client)
    # admin is not a guardian → 403
    r = await client.post(
        "/api/cp/minors/lila-id/blocks/bad-id",
        headers=_auth(client._tok),
    )
    assert r.status_code == 403


async def test_block_for_minor_succeeds_when_guardian(client):
    await _seed_minor(client)
    await _seed_minor(client, username="mom", uid="mom-id")
    raw = "mom-tok"
    await client._db.enqueue(
        "INSERT INTO api_tokens(token_id, user_id, label, token_hash)"
        " VALUES('tm2', 'mom-id', 't', ?)",
        (sha256_token_hash(raw),),
    )
    # Admin assigns mom as guardian.
    await _protect_lila(client)
    await client.post(
        "/api/cp/users/lila-id/guardians/mom-id",
        headers=_auth(client._tok),
    )
    # Now mom can block.
    r = await client.post(
        "/api/cp/minors/lila-id/blocks/bad-id",
        headers=_auth(raw),
    )
    assert r.status_code == 204
    # And unblock.
    r = await client.delete(
        "/api/cp/minors/lila-id/blocks/bad-id",
        headers=_auth(raw),
    )
    assert r.status_code == 204


async def test_admin_unblock_for_minor_204(client):
    """A household admin removes a guardian block of a protected account —
    after a lift + re-protection no guardian is left to do it."""
    await _seed_minor(client)
    await _protect_lila(client)
    await client._db.enqueue(
        "INSERT INTO cp_minor_blocks(minor_user_id, blocked_user_id, blocked_by)"
        " VALUES('lila-id', 'bad-id', 'gone-guardian')"
    )
    r = await client.delete(
        "/api/cp/minors/lila-id/blocks/bad-id",
        headers=_auth(client._tok),
    )
    assert r.status_code == 204
    row = await client._db.fetchone(
        "SELECT 1 FROM cp_minor_blocks WHERE minor_user_id='lila-id'"
    )
    assert row is None


# ─── Space age gate ──────────────────────────────────────────────────────


async def test_get_age_gate_default_for_unknown_space(client):
    r = await client.get(
        "/api/cp/spaces/sp-nope/age-gate",
        headers=_auth(client._tok),
    )
    assert r.status_code == 200
    body = r.json()
    assert body == {"min_age": 0}


async def test_set_age_gate_admin_204(client):
    await _seed_space(client)
    r = await client.patch(
        "/api/cp/spaces/sp-1/age-gate",
        json={"min_age": 13},
        headers=_auth(client._tok),
    )
    assert r.status_code == 204
    r = await client.get(
        "/api/cp/spaces/sp-1/age-gate",
        headers=_auth(client._tok),
    )
    body = r.json()
    assert body["min_age"] == 13


async def test_set_age_gate_missing_min_age_422(client):
    await _seed_space(client)
    r = await client.patch(
        "/api/cp/spaces/sp-1/age-gate",
        json={},
        headers=_auth(client._tok),
    )
    assert r.status_code == 422


async def test_set_age_gate_bad_json_400(client):
    await _seed_space(client)
    r = await client.patch(
        "/api/cp/spaces/sp-1/age-gate",
        content="bad",
        headers={**_auth(client._tok), "Content-Type": "application/json"},
    )
    assert r.status_code == 400


async def test_set_age_gate_unknown_space_404(client):
    r = await client.patch(
        "/api/cp/spaces/sp-missing/age-gate",
        json={"min_age": 13},
        headers=_auth(client._tok),
    )
    assert r.status_code == 404


async def test_set_age_gate_invalid_value_422(client):
    await _seed_space(client)
    r = await client.patch(
        "/api/cp/spaces/sp-1/age-gate",
        json={"min_age": 21},
        headers=_auth(client._tok),
    )
    assert r.status_code == 422


# ─── Guardian audit log (§CP) ──────────────────────────────────────────────


async def test_audit_log_admin_can_read(client):
    """The admin (seeded by the test fixture) reads a protected account's
    audit log."""
    await _seed_minor(client)
    await _protect_lila(client)
    r = await client.get(
        "/api/cp/minors/lila-id/audit-log",
        headers=_auth(client._tok),
    )
    assert r.status_code == 200
    body = r.json()
    assert "entries" in body


async def test_audit_log_forbidden_for_non_guardian(client):
    """A non-admin non-guardian gets 403."""
    db = client._db
    await db.enqueue(
        "INSERT INTO users(username, user_id, display_name, is_admin) VALUES(?,?,?,0)",
        ("stranger", "stranger-uid", "Stranger"),
    )
    await db.enqueue(
        "INSERT INTO api_tokens(token_id, user_id, label, token_hash) VALUES(?,?,?,?)",
        ("ts", "stranger-uid", "t", sha256_token_hash("stranger-tok")),
    )
    r = await client.get(
        "/api/cp/minors/lila-uid/audit-log",
        headers={"Authorization": "Bearer stranger-tok"},
    )
    assert r.status_code == 403


# ─── /api/cp/minors (guardian list) ──────────────────────────────────────


async def test_list_minors_for_self_guardian_200(client):
    """Every caller can list their own assigned minors."""
    await _seed_minor(client)
    # admin is a guardian of lila.
    await _protect_lila(client)
    await client.post(
        "/api/cp/users/lila-id/guardians/" + client._uid,
        headers=_auth(client._tok),
    )
    r = await client.get("/api/cp/minors", headers=_auth(client._tok))
    assert r.status_code == 200
    body = r.json()
    assert "lila-id" in body["minors"]


async def test_list_minors_other_guardian_requires_admin(client):
    """Non-admin asking for another user's minors → 403."""
    db = client._db
    await db.enqueue(
        "INSERT INTO users(username, user_id, display_name, is_admin) VALUES(?,?,?,0)",
        ("bob", "bob-uid", "Bob"),
    )
    await db.enqueue(
        "INSERT INTO api_tokens(token_id, user_id, label, token_hash) VALUES(?,?,?,?)",
        ("tb", "bob-uid", "t", sha256_token_hash("bob-tok")),
    )
    r = await client.get(
        "/api/cp/minors?guardian_id=some-other-id",
        headers={"Authorization": "Bearer bob-tok"},
    )
    assert r.status_code == 403


# ─── /api/cp/minors/{id}/blocks (list) ──────────────────────────────────


async def test_list_blocks_as_guardian_200(client):
    await _seed_minor(client)
    await _protect_lila(client)
    await client.post(
        "/api/cp/users/lila-id/guardians/" + client._uid,
        headers=_auth(client._tok),
    )
    # Block a random user.
    await client.post(
        "/api/cp/minors/lila-id/blocks/bad-user-id",
        headers=_auth(client._tok),
    )
    r = await client.get(
        "/api/cp/minors/lila-id/blocks",
        headers=_auth(client._tok),
    )
    assert r.status_code == 200
    body = r.json()
    assert any(b["blocked_user_id"] == "bad-user-id" for b in body["blocks"])


async def test_list_blocks_non_guardian_403(client):
    await _seed_minor(client)
    db = client._db
    await db.enqueue(
        "INSERT INTO users(username, user_id, display_name, is_admin) VALUES(?,?,?,0)",
        ("stranger", "stranger-uid", "Stranger"),
    )
    await db.enqueue(
        "INSERT INTO api_tokens(token_id, user_id, label, token_hash) VALUES(?,?,?,?)",
        ("ts2", "stranger-uid", "t", sha256_token_hash("stranger-tok2")),
    )
    r = await client.get(
        "/api/cp/minors/lila-id/blocks",
        headers={"Authorization": "Bearer stranger-tok2"},
    )
    assert r.status_code == 403


# ─── /api/cp/minors/{id}/conversations + /dm-contacts ────────────────────


async def test_list_conversations_as_guardian_200(client):
    await _seed_minor(client)
    await _protect_lila(client)
    await client.post(
        "/api/cp/users/lila-id/guardians/" + client._uid,
        headers=_auth(client._tok),
    )
    r = await client.get(
        "/api/cp/minors/lila-id/conversations",
        headers=_auth(client._tok),
    )
    assert r.status_code == 200
    body = r.json()
    assert isinstance(body["conversations"], list)


async def test_list_conversations_non_guardian_403(client):
    await _seed_minor(client)
    db = client._db
    await db.enqueue(
        "INSERT INTO users(username, user_id, display_name, is_admin) VALUES(?,?,?,0)",
        ("outside", "outside-uid", "Out"),
    )
    await db.enqueue(
        "INSERT INTO api_tokens(token_id, user_id, label, token_hash) VALUES(?,?,?,?)",
        ("ts3", "outside-uid", "t", sha256_token_hash("outside-tok")),
    )
    r = await client.get(
        "/api/cp/minors/lila-id/conversations",
        headers={"Authorization": "Bearer outside-tok"},
    )
    assert r.status_code == 403


async def test_list_dm_contacts_as_guardian_200(client):
    await _seed_minor(client)
    await _protect_lila(client)
    await client.post(
        "/api/cp/users/lila-id/guardians/" + client._uid,
        headers=_auth(client._tok),
    )
    r = await client.get(
        "/api/cp/minors/lila-id/dm-contacts",
        headers=_auth(client._tok),
    )
    assert r.status_code == 200
    body = r.json()
    assert isinstance(body["contacts"], list)


# ─── Membership audit (§CP) ────────────────────────────────────────────────


async def test_membership_audit_admin_can_read(client):
    """The seeded admin reads a protected account's membership-audit trail."""
    await _seed_minor(client)
    await _protect_lila(client)
    r = await client.get(
        "/api/cp/minors/lila-id/membership-audit",
        headers=_auth(client._tok),
    )
    assert r.status_code == 200
    body = r.json()
    assert body == {"entries": []}


async def test_membership_audit_forbidden_for_stranger(client):
    """Non-admin, non-guardian → 403."""
    db = client._db
    await db.enqueue(
        "INSERT INTO users(username, user_id, display_name, is_admin) VALUES(?,?,?,0)",
        ("stranger", "stranger-uid", "Stranger"),
    )
    await db.enqueue(
        "INSERT INTO api_tokens(token_id, user_id, label, token_hash) VALUES(?,?,?,?)",
        ("t-mem", "stranger-uid", "t", sha256_token_hash("stranger-tok")),
    )
    r = await client.get(
        "/api/cp/minors/lila-id/membership-audit",
        headers={"Authorization": "Bearer stranger-tok"},
    )
    assert r.status_code == 403


async def test_membership_audit_returns_recorded_rows(client):
    """After the service records a join, the endpoint surfaces it."""
    db = client._db
    # Seed a minor with CP enabled.
    await db.enqueue(
        "INSERT INTO users(username, user_id, display_name, is_admin,"
        " is_minor, child_protection_enabled) VALUES(?,?,?,0,1,1)",
        ("lila", "lila-id", "Lila"),
    )
    # Append a row directly via the CP service (exposed on the app).
    svc = client.app[K.child_protection_service_key]
    await svc.record_membership_change(
        user_id="lila-id",
        space_id="sp-audit",
        action="removed",
        actor_id=client._uid,
    )
    r = await client.get(
        "/api/cp/minors/lila-id/membership-audit",
        headers=_auth(client._tok),
    )
    assert r.status_code == 200
    body = r.json()
    assert len(body["entries"]) == 1
    assert body["entries"][0]["action"] == "removed"
    assert body["entries"][0]["space_id"] == "sp-audit"


async def test_membership_audit_limit_clamped(client):
    """``limit`` query param is clamped to 1..200."""
    await _seed_minor(client)
    await _protect_lila(client)
    r = await client.get(
        "/api/cp/minors/lila-id/membership-audit?limit=100000",
        headers=_auth(client._tok),
    )
    assert r.status_code == 200
    # No crash — the service accepted the clamped value.

    r2 = await client.get(
        "/api/cp/minors/lila-id/membership-audit?limit=garbage",
        headers=_auth(client._tok),
    )
    assert r2.status_code == 200


async def test_membership_audit_requires_auth(client):
    r = await client.get("/api/cp/minors/anyone/membership-audit")
    assert r.status_code == 401


# ─── Protection status (admin panel "Protected" column) ──────────────────


async def test_protection_status_admin_reflects_minor(client):
    """``GET /api/cp/protection`` shows is_minor + declared_age per user —
    the admin panel's only source (these are stripped from /api/users)."""
    await _seed_minor(client, username="lila", uid="lila-id")
    await client.post(
        "/api/cp/users/lila/protection",
        json={"enabled": True, "declared_age": 9},
        headers=_auth(client._tok),
    )
    r = await client.get("/api/cp/protection", headers=_auth(client._tok))
    assert r.status_code == 200
    rows = r.json()["users"]
    by_user = {u["username"]: u for u in rows}
    assert by_user["lila"]["is_minor"] is True
    assert by_user["lila"]["declared_age"] == 9
    # The admin themselves is not a minor.
    assert by_user["admin"]["is_minor"] is False


async def test_protection_status_non_admin_403(client):
    db = client._db
    await db.enqueue(
        "INSERT INTO users(username, user_id, display_name, is_admin)"
        " VALUES('kid', 'kid-id', 'Kid', 0)",
    )
    raw = "kid-tok"
    await db.enqueue(
        "INSERT INTO api_tokens(token_id, user_id, label, token_hash)"
        " VALUES('tk', 'kid-id', 't', ?)",
        (sha256_token_hash(raw),),
    )
    r = await client.get("/api/cp/protection", headers=_auth(raw))
    assert r.status_code == 403


async def test_protection_status_requires_auth(client):
    r = await client.get("/api/cp/protection")
    assert r.status_code == 401


# ─── The age gate is no oracle for a space you're not in ────────────────


async def test_get_age_gate_answers_an_outsider_like_an_unknown_space(client):
    """A local user with no seat learned a private space's ``min_age`` (and
    so that it exists — an unknown id answered ``0``). Now: a seat or a
    household admin reads it; anyone else gets the space gate's 403, for a
    real id and an unknown one alike."""
    hdr = await _add_user(client, "guest", "uid-guest")
    member = await _add_user(client, "mia", "uid-mia")
    await _seed_rg_space(client, "sp-teen", "private")
    await client._db.enqueue("UPDATE spaces SET min_age = 16 WHERE id='sp-teen'")
    await _seat(client, "sp-teen", "uid-mia", "member")
    for sid in ("sp-teen", "sp-nope"):
        r = await client.get(f"/api/cp/spaces/{sid}/age-gate", headers=hdr)
        assert r.status_code == 403, r.text
        assert r.json()["error"]["detail"] == "Not a space member."
    r = await client.get("/api/cp/spaces/sp-teen/age-gate", headers=member)
    assert r.json() == {"min_age": 16}
    r = await client.get("/api/cp/spaces/sp-teen/age-gate", headers=_auth(client._tok))
    assert r.json() == {"min_age": 16}


# ─── Guardian removes the minor from a space ─────────────────────────────


async def test_guardian_kick_ends_the_minors_seat(client):
    await _seed_minor(client)
    mom = await _add_user(client, "mom", "mom-id")
    await _protect_lila(client)
    await client.post(
        "/api/cp/users/lila-id/guardians/mom-id", headers=_auth(client._tok)
    )
    await _seed_space(client, sid="sp-k")
    await _seat(client, "sp-k", "lila-id", "member")
    r = await client.post(
        "/api/cp/users/lila/protection",
        json={"enabled": True, "declared_age": 12},
        headers=_auth(client._tok),
    )
    assert r.status_code == 204
    r = await client.post("/api/cp/minors/lila-id/spaces/sp-k/kick", headers=mom)
    assert r.status_code == 200
    assert r.json()["removed"] is True
    # Both audits name the guardian: the action and the membership change.
    cp = client.app[K.child_protection_service_key]
    actions = await cp.list_audit_log("lila-id")
    assert any(
        a["action"] == "kick_from_space" and a["guardian_id"] == "mom-id"
        for a in actions
    )
    changes = await cp.get_membership_audit("lila-id", "mom-id")
    assert [(c["action"], c["actor_id"]) for c in changes] == [("removed", "mom-id")]
    row = await client._db.fetchone(
        "SELECT 1 FROM space_members WHERE space_id='sp-k' AND user_id='lila-id'"
    )
    assert row is None
    r = await client.post("/api/cp/minors/lila-id/spaces/sp-k/kick", headers=mom)
    assert r.json()["removed"] is False


async def test_kick_by_someone_not_the_minors_guardian_even_an_admin_403(client):
    await _seed_minor(client)
    await _seed_space(client, sid="sp-k")
    await _seat(client, "sp-k", "lila-id", "member")
    r = await client.post(
        "/api/cp/minors/lila-id/spaces/sp-k/kick", headers=_auth(client._tok)
    )
    assert r.status_code == 403
    row = await client._db.fetchone(
        "SELECT 1 FROM space_members WHERE space_id='sp-k' AND user_id='lila-id'"
    )
    assert row is not None


async def test_an_admin_reads_no_unprotected_persons_dm_list_403(client):
    """The admin bypass of the guardian reads holds only for a protected
    account (Fable review): an adult's DM list, spaces and audit trails
    are nobody else's to read."""
    await _seed_minor(client)
    for path in (
        "conversations",
        "dm-contacts",
        "spaces",
        "blocks",
        "audit-log",
        "membership-audit",
    ):
        r = await client.get(
            f"/api/cp/minors/lila-id/{path}", headers=_auth(client._tok)
        )
        assert r.status_code == 403, path
