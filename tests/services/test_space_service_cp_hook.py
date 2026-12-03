"""Verify SpaceService.add_member enforces the §CP.F1 age gate."""

from __future__ import annotations

import pytest

from socialhome.crypto import (
    derive_instance_id,
    generate_identity_keypair,
)
from socialhome.db.database import AsyncDatabase
from socialhome.domain.space import SpacePermissionError
from socialhome.infrastructure.event_bus import EventBus
from socialhome.repositories.cp_repo import SqliteCpRepo
from socialhome.repositories.space_post_repo import SqliteSpacePostRepo
from socialhome.repositories.space_repo import SqliteSpaceRepo
from socialhome.repositories.user_repo import SqliteUserRepo
from socialhome.services.child_protection_service import (
    ChildProtectionService,
)
from socialhome.services.space_service import SpaceService


@pytest.fixture
async def env(tmp_dir):
    kp = generate_identity_keypair()
    iid = derive_instance_id(kp.public_key)
    db = AsyncDatabase(tmp_dir / "t.db", batch_timeout_ms=10)
    await db.startup()
    await db.enqueue(
        "INSERT INTO instance_identity(instance_id, identity_private_key,"
        " identity_public_key, routing_secret) VALUES(?,?,?,?)",
        (iid, kp.private_key.hex(), kp.public_key.hex(), "aa" * 32),
    )
    await db.enqueue(
        "INSERT INTO users(username, user_id, display_name, is_admin)"
        " VALUES('admin', 'admin-id', 'Admin', 1)",
    )
    await db.enqueue(
        "INSERT INTO users(username, user_id, display_name, is_admin)"
        " VALUES('lila', 'lila-id', 'Lila', 0)",
    )
    await db.enqueue(
        "INSERT INTO spaces(id, name, owner_instance_id, owner_username,"
        " identity_public_key) VALUES('sp-adult', 'X', ?, 'admin', ?)",
        (iid, "ab" * 32),
    )
    await db.enqueue(
        "INSERT INTO space_members(space_id, user_id, role)"
        " VALUES('sp-adult', 'admin-id', 'owner')",
    )
    bus = EventBus()
    user_repo = SqliteUserRepo(db)
    space_repo = SqliteSpaceRepo(db)
    space_post_repo = SqliteSpacePostRepo(db)
    space_svc = SpaceService(
        space_repo,
        space_post_repo,
        user_repo,
        bus,
        own_instance_id=iid,
    )
    cp_svc = ChildProtectionService(SqliteCpRepo(db), user_repo, bus)
    space_svc.attach_child_protection(cp_svc)
    yield space_svc, cp_svc
    await db.shutdown()


# ─── §CP.F1 enforcement ──────────────────────────────────────────────────


async def test_add_member_blocks_underage_minor(env):
    space_svc, cp_svc = env
    await cp_svc.enable_protection(
        minor_username="lila",
        declared_age=12,
        actor_user_id="admin-id",
    )
    await cp_svc.update_space_age_gate(
        "sp-adult",
        min_age=18,
        actor_user_id="admin-id",
    )
    with pytest.raises(SpacePermissionError, match="18"):
        await space_svc.add_member(
            "sp-adult",
            actor_username="admin",
            user_id="lila-id",
        )


async def test_add_member_allows_minor_above_min_age(env):
    space_svc, cp_svc = env
    await cp_svc.enable_protection(
        minor_username="lila",
        declared_age=15,
        actor_user_id="admin-id",
    )
    await cp_svc.update_space_age_gate(
        "sp-adult",
        min_age=13,
        actor_user_id="admin-id",
    )
    member = await space_svc.add_member(
        "sp-adult",
        actor_username="admin",
        user_id="lila-id",
    )
    assert member.user_id == "lila-id"


async def test_add_member_allows_unprotected_user(env):
    space_svc, cp_svc = env
    await cp_svc.update_space_age_gate(
        "sp-adult",
        min_age=18,
        actor_user_id="admin-id",
    )
    # lila has no CP enabled → no age gate enforcement.
    member = await space_svc.add_member(
        "sp-adult",
        actor_username="admin",
        user_id="lila-id",
    )
    assert member.user_id == "lila-id"


async def test_add_member_no_cp_attached_works_unchanged(env):
    space_svc, cp_svc = env
    space_svc.attach_child_protection(None)
    await cp_svc.enable_protection(
        minor_username="lila",
        declared_age=12,
        actor_user_id="admin-id",
    )
    await cp_svc.update_space_age_gate(
        "sp-adult",
        min_age=18,
        actor_user_id="admin-id",
    )
    # Detached CP → no enforcement.
    member = await space_svc.add_member(
        "sp-adult",
        actor_username="admin",
        user_id="lila-id",
    )
    assert member.user_id == "lila-id"


# ─── Membership audit (§CP) — add_member / remove_member / ban hooks ──────


async def test_add_member_appends_joined_audit_for_minor(env):
    space_svc, cp_svc = env
    await cp_svc.enable_protection(
        minor_username="lila",
        declared_age=15,
        actor_user_id="admin-id",
    )
    await space_svc.add_member(
        "sp-adult",
        actor_username="admin",
        user_id="lila-id",
    )
    entries = await cp_svc.get_membership_audit(
        minor_user_id="lila-id",
        requester_user_id="admin-id",
    )
    actions = [e["action"] for e in entries]
    assert "joined" in actions
    joined = next(e for e in entries if e["action"] == "joined")
    assert joined["space_id"] == "sp-adult"
    assert joined["actor_id"] == "admin-id"


async def test_add_member_skips_audit_for_non_minor(env):
    space_svc, cp_svc = env
    await space_svc.add_member(
        "sp-adult",
        actor_username="admin",
        user_id="lila-id",
    )
    # Read past the guardian/admin gate: it answers only for a protected
    # account.
    assert await cp_svc._repo.list_membership_audit("lila-id", limit=50) == []


async def test_remove_member_appends_removed_audit_for_minor(env):
    space_svc, cp_svc = env
    await cp_svc.enable_protection(
        minor_username="lila",
        declared_age=15,
        actor_user_id="admin-id",
    )
    await space_svc.add_member(
        "sp-adult",
        actor_username="admin",
        user_id="lila-id",
    )
    await space_svc.remove_member(
        "sp-adult",
        actor_username="admin",
        user_id="lila-id",
    )
    entries = await cp_svc.get_membership_audit(
        minor_user_id="lila-id",
        requester_user_id="admin-id",
    )
    actions = [e["action"] for e in entries]
    assert "joined" in actions
    assert "removed" in actions


async def test_ban_appends_blocked_audit_for_minor(env):
    space_svc, cp_svc = env
    await cp_svc.enable_protection(
        minor_username="lila",
        declared_age=15,
        actor_user_id="admin-id",
    )
    await space_svc.add_member(
        "sp-adult",
        actor_username="admin",
        user_id="lila-id",
    )
    await space_svc.ban(
        "sp-adult",
        actor_username="admin",
        user_id="lila-id",
        reason="repeated violations",
    )
    entries = await cp_svc.get_membership_audit(
        minor_user_id="lila-id",
        requester_user_id="admin-id",
    )
    actions = [e["action"] for e in entries]
    assert "blocked" in actions


# ─── §CP.R: a protected owner's space stays off the public tiers ─────────


async def _kid_owned_space(space_svc, db_space_id: str = "sp-kid") -> None:
    db = space_svc._spaces._db
    await db.enqueue(
        "INSERT INTO spaces(id, name, owner_instance_id, owner_username,"
        " identity_public_key) VALUES(?, 'Den', ?, 'lila', ?)",
        (db_space_id, space_svc._own_instance_id, "cd" * 32),
    )
    await db.enqueue(
        "INSERT INTO space_members(space_id, user_id, role) VALUES(?, 'lila-id', 'owner')",
        (db_space_id,),
    )
    await db.enqueue(
        "INSERT INTO space_members(space_id, user_id, role) VALUES(?, 'admin-id', 'admin')",
        (db_space_id,),
    )


@pytest.mark.parametrize("tier", ["public", "global"])
async def test_update_config_never_publishes_a_protected_owners_space(env, tier):
    space_svc, cp_svc = env
    await _kid_owned_space(space_svc)
    await cp_svc.enable_protection(
        minor_username="lila", declared_age=12, actor_user_id="admin-id"
    )
    with pytest.raises(SpacePermissionError, match="can't be made public"):
        await space_svc.update_config("sp-kid", actor_username="admin", space_type=tier)
    # Other edits (and the private / household tiers) stay open.
    updated = await space_svc.update_config(
        "sp-kid", actor_username="admin", space_type="household"
    )
    assert updated.space_type.value == "household"


async def test_update_config_publishes_an_adults_space(env):
    space_svc, _ = env
    await _kid_owned_space(space_svc)
    # lila is not protected here.
    updated = await space_svc.update_config(
        "sp-kid", actor_username="admin", space_type="public"
    )
    assert updated.space_type.value == "public"


async def test_public_space_is_not_transferred_to_a_protected_account(env):
    space_svc, cp_svc = env
    await space_svc.update_config(
        "sp-adult", actor_username="admin", space_type="public"
    )
    await space_svc._spaces._db.enqueue(
        "INSERT INTO space_members(space_id, user_id, role)"
        " VALUES('sp-adult', 'lila-id', 'member')",
    )
    await cp_svc.enable_protection(
        minor_username="lila", declared_age=12, actor_user_id="admin-id"
    )
    with pytest.raises(SpacePermissionError, match="private first"):
        await space_svc.transfer_ownership(
            "sp-adult", actor_username="admin", to_user_id="lila-id"
        )
    await cp_svc.disable_protection(minor_username="lila", actor_user_id="admin-id")
    await space_svc.transfer_ownership(
        "sp-adult", actor_username="admin", to_user_id="lila-id"
    )
