"""Tests for ChildProtectionService (§CP)."""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from socialhome.crypto import (
    derive_instance_id,
    generate_identity_keypair,
)
from socialhome.db.database import AsyncDatabase
from socialhome.domain.child_protection import (
    PROTECTED_ACCOUNT_RESTRICTIONS,
    AccountProtectedError,
    ProtectedCapability,
)
from socialhome.domain.conversation import Conversation, ConversationType
from socialhome.domain.errors import AdminCannotBeProtectedError, HaOwnerError
from socialhome.domain.events import CpGuardianRemoved, PeerUnpaired
from socialhome.domain.preferences import HouseholdPreferences
from socialhome.domain.space import SpacePermissionError
from socialhome.domain.user import HA_INTEGRATION_TOKEN_LABEL
from socialhome.infrastructure.event_bus import EventBus
from socialhome.repositories.conversation_repo import SqliteConversationRepo
from socialhome.repositories.cp_repo import SqliteCpRepo
from socialhome.repositories.space_repo import SqliteSpaceRepo
from socialhome.repositories.user_repo import SqliteUserRepo
from socialhome.security import SENSITIVE_FIELDS
from socialhome.services.child_protection_service import (
    ChildProtectionService,
    GuardianRequiredError,
    ProtectionIncompleteError,
    UserNotFoundError,
    _age_on,
)
from socialhome.services.user_service import UserService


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
        "INSERT INTO users(username, user_id, display_name, is_admin)"
        " VALUES('mom', 'mom-id', 'Mom', 0)",
    )
    await db.enqueue(
        "INSERT INTO spaces(id, name, owner_instance_id, owner_username,"
        " identity_public_key) VALUES('sp-adult', 'X', ?, 'admin', ?)",
        (iid, "ab" * 32),
    )
    svc = ChildProtectionService(SqliteCpRepo(db), SqliteUserRepo(db), EventBus())
    yield svc, db
    await db.shutdown()


# ─── Enable / disable ────────────────────────────────────────────────────


async def test_enable_protection_admin_succeeds(env):
    svc, db = env
    await svc.enable_protection(
        minor_username="lila",
        declared_age=12,
        actor_user_id="admin-id",
    )
    row = await db.fetchone(
        "SELECT child_protection_enabled, declared_age FROM users WHERE username='lila'",
    )
    assert row["child_protection_enabled"] == 1
    assert row["declared_age"] == 12


async def test_enable_protection_non_admin_403(env):
    svc, _ = env
    with pytest.raises(SpacePermissionError):
        await svc.enable_protection(
            minor_username="lila",
            declared_age=12,
            actor_user_id="mom-id",
        )


async def test_enable_protection_invalid_age_422(env):
    svc, _ = env
    with pytest.raises(ValueError):
        await svc.enable_protection(
            minor_username="lila",
            declared_age=18,
            actor_user_id="admin-id",
        )
    with pytest.raises(ValueError):
        await svc.enable_protection(
            minor_username="lila",
            declared_age=-1,
            actor_user_id="admin-id",
        )


async def test_enable_protection_dob_consistency_check(env):
    svc, _ = env
    # 12-year-old DOB inconsistent with declared_age=8 → reject.
    with pytest.raises(ValueError):
        await svc.enable_protection(
            minor_username="lila",
            declared_age=8,
            actor_user_id="admin-id",
            date_of_birth="2014-01-01",  # ~12 years old
        )


async def test_enable_protection_invalid_dob_format(env):
    svc, _ = env
    with pytest.raises(ValueError):
        await svc.enable_protection(
            minor_username="lila",
            declared_age=12,
            actor_user_id="admin-id",
            date_of_birth="not-a-date",
        )


# ─── DOB consistency follows the household date ──────────────────────────
#
# Lila turns 13 on 2026-10-12. ``declared_age=11`` is within ±1 of 12 but
# two off 13, so the check flips exactly on the household's birthday —
# not the server's (UTC) date, and not a ``days // 365`` approximation
# that drifts a day per leap year.

_DOB_13TH = "2013-10-12"


class _Prefs:
    def __init__(self, tz: str) -> None:
        self.tz = tz

    async def get_household(self) -> HouseholdPreferences:
        return HouseholdPreferences(tz=self.tz)


class _BrokenPrefs:
    async def get_household(self) -> HouseholdPreferences:
        raise RuntimeError("prefs db gone")


async def test_dob_check_uses_household_date_east_of_utc(env):
    """12:00 UTC on 10-11 is already 10-12 (the birthday) in Auckland."""
    svc, _ = env
    svc.attach_household_features(_Prefs("Pacific/Auckland"))
    with pytest.raises(ValueError, match="computed 13"):
        await svc.enable_protection(
            minor_username="lila",
            declared_age=11,
            actor_user_id="admin-id",
            date_of_birth=_DOB_13TH,
            now=datetime(2026, 10, 11, 12, 0, tzinfo=UTC),
        )


async def test_dob_check_same_instant_in_utc_household_is_day_before(env):
    """The same instant in a UTC household is still 10-11 → age 12."""
    svc, db = env
    svc.attach_household_features(_Prefs("UTC"))
    await svc.enable_protection(
        minor_username="lila",
        declared_age=11,
        actor_user_id="admin-id",
        date_of_birth=_DOB_13TH,
        now=datetime(2026, 10, 11, 12, 0, tzinfo=UTC),
    )
    row = await db.fetchone("SELECT declared_age FROM users WHERE username='lila'")
    assert row["declared_age"] == 11


async def test_dob_check_uses_household_date_west_of_utc(env):
    """03:00 UTC on 10-12 (the birthday in UTC) is still 10-11 in LA."""
    svc, db = env
    svc.attach_household_features(_Prefs("America/Los_Angeles"))
    await svc.enable_protection(
        minor_username="lila",
        declared_age=11,
        actor_user_id="admin-id",
        date_of_birth=_DOB_13TH,
        now=datetime(2026, 10, 12, 3, 0, tzinfo=UTC),
    )
    row = await db.fetchone("SELECT declared_age FROM users WHERE username='lila'")
    assert row["declared_age"] == 11


async def test_dob_check_day_before_birthday_counts_previous_age(env):
    """No ``days // 365`` drift: three leap days must not age her early."""
    svc, _ = env
    svc.attach_household_features(_Prefs("UTC"))
    # 2026-10-11 is the day before her 13th → 12; declared 14 is 2 off.
    with pytest.raises(ValueError, match="computed 12"):
        await svc.enable_protection(
            minor_username="lila",
            declared_age=14,
            actor_user_id="admin-id",
            date_of_birth=_DOB_13TH,
            now=datetime(2026, 10, 11, 23, 0, tzinfo=UTC),
        )


def test_age_on_leap_day_birthday_ages_up_on_march_first():
    dob = datetime(2012, 2, 29).date()
    assert _age_on(dob, datetime(2025, 2, 28).date()) == 12
    assert _age_on(dob, datetime(2025, 3, 1).date()) == 13
    assert _age_on(dob, datetime(2024, 2, 29).date()) == 12


async def test_dob_check_without_preferences_uses_utc(env):
    svc, _ = env
    with pytest.raises(ValueError, match="computed 13"):
        await svc.enable_protection(
            minor_username="lila",
            declared_age=11,
            actor_user_id="admin-id",
            date_of_birth=_DOB_13TH,
            now=datetime(2026, 10, 12, 3, 0, tzinfo=UTC),
        )


async def test_dob_check_prefs_failure_falls_back_to_utc_with_warning(env, caplog):
    svc, _ = env
    svc.attach_household_features(_BrokenPrefs())
    with (
        caplog.at_level(logging.WARNING),
        pytest.raises(ValueError, match="computed 13"),
    ):
        await svc.enable_protection(
            minor_username="lila",
            declared_age=11,
            actor_user_id="admin-id",
            date_of_birth=_DOB_13TH,
            now=datetime(2026, 10, 12, 3, 0, tzinfo=UTC),
        )
    assert any(
        r.levelno == logging.WARNING and "household tz" in r.getMessage()
        for r in caplog.records
    )


async def test_disable_protection(env):
    svc, db = env
    await svc.enable_protection(
        minor_username="lila",
        declared_age=12,
        actor_user_id="admin-id",
    )
    await svc.disable_protection(
        minor_username="lila",
        actor_user_id="admin-id",
    )
    row = await db.fetchone(
        "SELECT child_protection_enabled, declared_age FROM users WHERE username='lila'",
    )
    assert row["child_protection_enabled"] == 0
    assert row["declared_age"] is None


async def test_list_protection_status_admin_reflects_state(env):
    svc, _ = env
    await svc.enable_protection(
        minor_username="lila",
        declared_age=8,
        actor_user_id="admin-id",
    )
    rows = await svc.list_protection_status(actor_user_id="admin-id")
    by_user = {r["username"]: r for r in rows}
    assert by_user["lila"]["is_minor"] is True
    assert by_user["lila"]["declared_age"] == 8
    assert by_user["mom"]["is_minor"] is False
    assert by_user["admin"]["is_minor"] is False


async def test_list_protection_status_non_admin_403(env):
    svc, _ = env
    with pytest.raises(SpacePermissionError):
        await svc.list_protection_status(actor_user_id="mom-id")


# ─── Guardians ───────────────────────────────────────────────────────────


async def test_add_and_list_guardian(env):
    svc, _ = env
    await _protect(svc)
    await svc.add_guardian(
        minor_user_id="lila-id",
        guardian_user_id="mom-id",
        actor_user_id="admin-id",
    )
    assert await svc.list_guardians("lila-id") == ["mom-id"]
    assert await svc.list_minors_for_guardian("mom-id") == ["lila-id"]


async def test_add_guardian_self_rejected(env):
    svc, _ = env
    with pytest.raises(ValueError):
        await svc.add_guardian(
            minor_user_id="lila-id",
            guardian_user_id="lila-id",
            actor_user_id="admin-id",
        )


async def test_add_guardian_non_admin_403(env):
    svc, _ = env
    with pytest.raises(SpacePermissionError):
        await svc.add_guardian(
            minor_user_id="lila-id",
            guardian_user_id="mom-id",
            actor_user_id="mom-id",
        )


async def test_remove_guardian(env):
    svc, _ = env
    await _protect(svc)
    await svc.add_guardian(
        minor_user_id="lila-id",
        guardian_user_id="mom-id",
        actor_user_id="admin-id",
    )
    await svc.remove_guardian(
        minor_user_id="lila-id",
        guardian_user_id="mom-id",
        actor_user_id="admin-id",
    )
    assert await svc.list_guardians("lila-id") == []


async def test_is_guardian_of(env):
    svc, _ = env
    assert await svc.is_guardian_of("mom-id", "lila-id") is False
    await _protect(svc)
    await svc.add_guardian(
        minor_user_id="lila-id",
        guardian_user_id="mom-id",
        actor_user_id="admin-id",
    )
    assert await svc.is_guardian_of("mom-id", "lila-id") is True


# ─── Per-minor blocks ────────────────────────────────────────────────────


async def test_block_for_minor_requires_guardian(env):
    svc, _ = env
    with pytest.raises(GuardianRequiredError):
        await svc.block_user_for_minor(
            minor_user_id="lila-id",
            blocked_user_id="other-id",
            guardian_user_id="mom-id",
        )


async def test_block_then_unblock(env):
    svc, _ = env
    await _protect(svc)
    await svc.add_guardian(
        minor_user_id="lila-id",
        guardian_user_id="mom-id",
        actor_user_id="admin-id",
    )
    await svc.block_user_for_minor(
        minor_user_id="lila-id",
        blocked_user_id="bad-id",
        guardian_user_id="mom-id",
    )
    assert await svc.is_blocked_for_minor("lila-id", "bad-id") is True
    await svc.unblock_user_for_minor(
        minor_user_id="lila-id",
        blocked_user_id="bad-id",
        guardian_user_id="mom-id",
    )
    assert await svc.is_blocked_for_minor("lila-id", "bad-id") is False


# ─── Space age gate ──────────────────────────────────────────────────────


async def test_set_age_gate_admin_succeeds(env):
    svc, _ = env
    await svc.update_space_age_gate(
        "sp-adult",
        min_age=18,
        actor_user_id="admin-id",
    )
    gate = await svc.get_space_age_gate("sp-adult")
    assert gate["min_age"] == 18


async def test_update_age_gate_min_age_only(env):
    svc, _ = env
    await svc.update_space_age_gate(
        "sp-adult",
        min_age=16,
        actor_user_id="admin-id",
    )
    gate = await svc.get_space_age_gate("sp-adult")
    assert gate["min_age"] == 16


async def test_set_age_gate_invalid_min_age(env):
    svc, _ = env
    with pytest.raises(ValueError):
        await svc.update_space_age_gate(
            "sp-adult",
            min_age=21,
            actor_user_id="admin-id",
        )


async def test_set_age_gate_unknown_space(env):
    svc, _ = env
    with pytest.raises(KeyError):
        await svc.update_space_age_gate(
            "sp-missing",
            min_age=13,
            actor_user_id="admin-id",
        )


async def test_set_age_gate_non_admin_403(env):
    svc, _ = env
    with pytest.raises(SpacePermissionError):
        await svc.update_space_age_gate(
            "sp-adult",
            min_age=13,
            actor_user_id="mom-id",
        )


async def test_get_age_gate_unknown_space_returns_defaults(env):
    svc, _ = env
    gate = await svc.get_space_age_gate("sp-missing")
    assert gate == {"min_age": 0}


# ─── §CP.F1 enforcement ─────────────────────────────────────────────────


async def test_check_age_gate_no_op_for_unprotected_user(env):
    svc, _ = env
    await svc.update_space_age_gate(
        "sp-adult",
        min_age=18,
        actor_user_id="admin-id",
    )
    # Should not raise — admin isn't a protected minor.
    await svc.check_space_age_gate("sp-adult", "admin-id")


async def test_check_age_gate_blocks_underage_minor(env):
    svc, _ = env
    await svc.enable_protection(
        minor_username="lila",
        declared_age=12,
        actor_user_id="admin-id",
    )
    await svc.update_space_age_gate(
        "sp-adult",
        min_age=18,
        actor_user_id="admin-id",
    )
    with pytest.raises(SpacePermissionError, match="18"):
        await svc.check_space_age_gate("sp-adult", "lila-id")


async def test_check_age_gate_allows_minor_above_min_age(env):
    svc, _ = env
    await svc.enable_protection(
        minor_username="lila",
        declared_age=15,
        actor_user_id="admin-id",
    )
    await svc.update_space_age_gate(
        "sp-adult",
        min_age=13,
        actor_user_id="admin-id",
    )
    # 15 ≥ 13 → no raise.
    await svc.check_space_age_gate("sp-adult", "lila-id")


async def test_check_age_gate_no_op_when_min_age_zero(env):
    svc, _ = env
    await svc.enable_protection(
        minor_username="lila",
        declared_age=8,
        actor_user_id="admin-id",
    )
    # min_age default 0 → all ages allowed.
    await svc.check_space_age_gate("sp-adult", "lila-id")


async def test_is_age_allowed_direct_check(env):
    """is_age_allowed gates against an explicit min_age (used by the
    federated invite-link redeem path before the local stub exists)."""
    svc, _ = env
    await svc.enable_protection(
        minor_username="lila",
        declared_age=8,
        actor_user_id="admin-id",
    )
    # min_age 0 → everyone allowed (even the protected minor).
    assert await svc.is_age_allowed("lila-id", 0) is True
    # protected minor below the bar → blocked.
    assert await svc.is_age_allowed("lila-id", 18) is False
    # protected minor at/above the bar → allowed.
    assert await svc.is_age_allowed("lila-id", 8) is True
    # unprotected user → always allowed, even for an 18+ bar.
    assert await svc.is_age_allowed("mom-id", 18) is True


# ─── §CP.F3 DM enforcement ──────────────────────────────────────────────


async def test_dm_allowed_unprotected_user_always(env):
    svc, _ = env
    assert (
        await svc.is_dm_allowed(
            sender_user_id="admin-id",
            target_instance_id="any-instance",
        )
        is True
    )


async def test_dm_allowed_local_dm_for_minor(env):
    svc, _ = env
    await svc.enable_protection(
        minor_username="lila",
        declared_age=12,
        actor_user_id="admin-id",
    )
    assert (
        await svc.is_dm_allowed(
            sender_user_id="lila-id",
            target_instance_id=None,
        )
        is True
    )


async def test_dm_refused_for_minor_to_an_unnamed_household(env):
    """Final review B1: only ``None`` is our own household — an empty
    target (a relayed event naming no household) is unknown, so refused."""
    svc, _ = env
    await svc.enable_protection(
        minor_username="lila",
        declared_age=12,
        actor_user_id="admin-id",
    )
    assert (
        await svc.is_dm_allowed(sender_user_id="lila-id", target_instance_id="")
        is False
    )


async def test_dm_blocked_for_minor_to_unknown_remote(env):
    svc, _ = env
    await svc.enable_protection(
        minor_username="lila",
        declared_age=12,
        actor_user_id="admin-id",
    )
    assert (
        await svc.is_dm_allowed(
            sender_user_id="lila-id",
            target_instance_id="never-paired-iid",
        )
        is False
    )


async def _pair(db, iid: str, *, status: str = "confirmed", via=None) -> None:
    await db.enqueue(
        "INSERT INTO remote_instances(id, display_name, remote_identity_pk,"
        " key_self_to_remote, key_remote_to_self, remote_inbox_url,"
        " local_inbox_id, status, source, relay_via)"
        " VALUES(?, 'P', 'aa', 'k', 'k', 'https://x', ?, ?, 'manual', ?)",
        (iid, f"wh-{iid}", status, via),
    )


async def _hide(db, iid: str, user_id: str) -> None:
    await db.enqueue(
        "INSERT OR REPLACE INTO peer_user_visibility(instance_id, user_id, visible)"
        " VALUES(?, ?, 0)",
        (iid, user_id),
    )


async def _allow(db, iid: str, user_id: str) -> None:
    """The admin allows *user_id* on the pair — a protected account is
    hidden from a household until then (owner 2026-12-02)."""
    await db.enqueue(
        "INSERT OR REPLACE INTO peer_user_visibility(instance_id, user_id, visible)"
        " VALUES(?, ?, 1)",
        (iid, user_id),
    )


async def _protect_lila_only(svc) -> None:
    await svc.enable_protection(
        minor_username="lila",
        declared_age=12,
        actor_user_id="admin-id",
    )


async def _dm_ok(svc, user_id: str, iid: str) -> bool:
    return await svc.is_dm_allowed(sender_user_id=user_id, target_instance_id=iid)


async def test_dm_allowed_for_minor_to_a_paired_household_that_sees_her(env):
    svc, db = env
    await _protect_lila_only(svc)
    await _pair(db, "paired-iid")
    await _allow(db, "paired-iid", "lila-id")
    assert await _dm_ok(svc, "lila-id", "paired-iid") is True


async def test_dm_refused_for_minor_to_a_pair_nobody_allowed_her_on(env):
    """Owner 2026-12-02: no switch set — a protected account is hidden from
    the household, so it is refused until an admin allows her; an adult
    is visible by default."""
    svc, db = env
    await _protect_lila_only(svc)
    await _pair(db, "new-iid")
    assert await _dm_ok(svc, "lila-id", "new-iid") is False
    assert await _dm_ok(svc, "mom-id", "new-iid") is True


async def test_dm_allowed_for_minor_to_a_trust_relay_household_that_sees_her(env):
    """Owner 2026-12-02: how the pair came about no longer matters — a
    household the §11 trust relay introduced (``relay_via`` set) that may
    see the protected account may message it."""
    svc, db = env
    await _protect_lila_only(svc)
    await _pair(db, "intro-iid", via="introducer-iid")
    await _allow(db, "intro-iid", "lila-id")
    assert await _dm_ok(svc, "lila-id", "intro-iid") is True


async def test_dm_blocked_for_minor_to_a_household_she_is_hidden_from(env):
    """§CP.F3: the per-pair visibility is the household's consent. A paired
    household the protected account is hidden from is refused; adults (and
    other accounts) are unaffected."""
    svc, db = env
    await _protect_lila_only(svc)
    await _pair(db, "paired-iid")
    await _hide(db, "paired-iid", "lila-id")
    await _hide(db, "paired-iid", "admin-id")
    assert await _dm_ok(svc, "lila-id", "paired-iid") is False
    assert await _dm_ok(svc, "admin-id", "paired-iid") is True


async def test_dm_blocked_for_minor_to_a_pending_pair(env):
    svc, db = env
    await _protect_lila_only(svc)
    await _pair(db, "pending-iid", status="pending_sent")
    assert await _dm_ok(svc, "lila-id", "pending-iid") is False


async def test_dm_blocked_for_minor_to_an_unpair_tombstone(env):
    """An unpair that couldn't reach the peer leaves an ``unpairing``
    tombstone row: not a confirmed pair, so refused."""
    svc, db = env
    await _protect_lila_only(svc)
    await _pair(db, "gone-iid", status="unpairing")
    assert await _dm_ok(svc, "lila-id", "gone-iid") is False


# ─── A household becomes refused (§CP.F3) ───────────────────────────────


async def test_households_refused_runs_the_gate_hook_for_protected_accounts(env):
    svc, _ = env
    await _protect_lila_only(svc)  # before the gate: it hears only what follows
    gate = _Gate()
    svc.register_gate(gate)
    await svc.households_refused(["lila-id", "admin-id", "nobody-id"])
    assert gate.refused == ["lila-id"]


async def test_households_refused_reports_a_failed_gate(env):
    """Fable F1: a gate that could not step the account out is reported
    (the admin retries; every hook is idempotent)."""
    svc, _ = env
    await _protect_lila_only(svc)  # before the gate: it hears only what follows

    class _Failing(_Gate):
        async def on_households_refused(self, user_id):
            raise RuntimeError("boom")

    svc.register_gate(_Failing())
    with pytest.raises(ProtectionIncompleteError, match="Try again"):
        await svc.households_refused(["lila-id"])


async def test_an_unpair_with_a_failed_gate_logs_a_warning(env, caplog):
    svc, _ = env
    await _protect_lila_only(svc)  # before the gate: it hears only what follows

    class _Failing(_Gate):
        async def on_households_refused(self, user_id):
            raise RuntimeError("boom")

    svc.register_gate(_Failing())
    svc.wire()
    with caplog.at_level(logging.WARNING):
        await svc._bus.publish(PeerUnpaired(instance_id="gone-iid"))
    assert any(
        "could not step" in r.getMessage() and r.levelno == logging.WARNING
        for r in caplog.records
    )


async def test_an_unpair_runs_the_gate_hook_for_every_protected_account(env):
    """A household we unpaired is refused for every protected account here:
    each steps out of what still seats it."""
    svc, _ = env
    await _protect_lila_only(svc)  # before the gate: it hears only what follows
    gate = _Gate()
    svc.register_gate(gate)
    svc.wire()
    await svc._bus.publish(PeerUnpaired(instance_id="gone-iid"))
    assert gate.refused == ["lila-id"]


async def test_the_startup_reconcile_steps_every_protected_account_out(env):
    """Review A1: an account protected before hidden-until-allowed shipped
    has no row on its households — refused since the upgrade, yet nothing
    stepped it out. Each start runs the (idempotent) step-out for every
    protected account; adults are skipped."""
    svc, _ = env
    await _protect_lila_only(svc)  # before the gate: it hears only what follows
    gate = _Gate()
    svc.register_gate(gate)
    await svc.reconcile_on_startup()
    assert gate.refused == ["lila-id"]


async def test_a_failed_startup_reconcile_logs_a_warning(env, caplog):
    """Nobody to answer at startup: a failed step-out is a WARNING (the next
    start, hide or unpair retries it), never a failed boot."""
    svc, _ = env
    await _protect_lila_only(svc)  # before the gate: it hears only what follows

    class _Failing(_Gate):
        async def on_households_refused(self, user_id):
            raise RuntimeError("boom")

    svc.register_gate(_Failing())
    with caplog.at_level(logging.WARNING):
        await svc.reconcile_on_startup()
    assert any(
        "could not step" in r.getMessage() and r.levelno == logging.WARNING
        for r in caplog.records
    )


async def test_protection_runs_the_refusal_hook_on_every_gate(env):
    """Protection drops every allow, so every household is refused at that
    moment: enable_protection runs the one refusal path (calls, groups,
    app tables step out), after the protection hooks."""
    svc, _ = env
    gate = _Gate()
    svc.register_gate(gate)
    await _protect_lila_only(svc)
    assert gate.protected == ["lila-id"]
    assert gate.refused == ["lila-id"]


async def test_a_failed_refusal_on_protection_is_reported(env):
    svc, _ = env

    class _Failing(_Gate):
        async def on_households_refused(self, user_id):
            raise RuntimeError("boom")

    svc.register_gate(_Failing())
    with pytest.raises(ProtectionIncompleteError):
        await _protect_lila_only(svc)
    assert await svc.is_protected("lila-id")


# ─── Guardian audit log ────────────────────────────────────────────────────


async def test_record_action_persists_entry(env):
    svc, _db = env
    await svc.record_action(
        minor_id="lila-id",
        guardian_id="mom-id",
        action="test",
        detail={"k": "v"},
    )
    entries = await svc.list_audit_log("lila-id")
    assert len(entries) == 1
    assert entries[0]["action"] == "test"


async def test_block_user_records_audit_entry(env):
    svc, _db = env
    await svc.enable_protection(
        minor_username="lila",
        declared_age=12,
        actor_user_id="admin-id",
    )
    await svc.add_guardian(
        minor_user_id="lila-id",
        guardian_user_id="mom-id",
        actor_user_id="admin-id",
    )
    await svc.block_user_for_minor(
        minor_user_id="lila-id",
        blocked_user_id="bad-id",
        guardian_user_id="mom-id",
    )
    entries = await svc.list_audit_log("lila-id")
    actions = [e["action"] for e in entries]
    assert "block_user" in actions


async def test_unblock_user_records_audit_entry(env):
    svc, _db = env
    await svc.enable_protection(
        minor_username="lila",
        declared_age=12,
        actor_user_id="admin-id",
    )
    await svc.add_guardian(
        minor_user_id="lila-id",
        guardian_user_id="mom-id",
        actor_user_id="admin-id",
    )
    await svc.block_user_for_minor(
        minor_user_id="lila-id",
        blocked_user_id="bad-id",
        guardian_user_id="mom-id",
    )
    await svc.unblock_user_for_minor(
        minor_user_id="lila-id",
        blocked_user_id="bad-id",
        guardian_user_id="mom-id",
    )
    actions = [e["action"] for e in await svc.list_audit_log("lila-id")]
    assert "unblock_user" in actions


async def test_get_audit_log_allows_guardian(env):
    svc, _db = env
    await svc.enable_protection(
        minor_username="lila",
        declared_age=12,
        actor_user_id="admin-id",
    )
    await svc.add_guardian(
        minor_user_id="lila-id",
        guardian_user_id="mom-id",
        actor_user_id="admin-id",
    )
    await svc.record_action(
        minor_id="lila-id",
        guardian_id="mom-id",
        action="t",
    )
    entries = await svc.get_audit_log(
        minor_user_id="lila-id",
        requester_user_id="mom-id",
    )
    assert len(entries) >= 1


async def test_get_audit_log_allows_admin(env):
    svc, _db = env
    await _protect(svc)
    await svc.record_action(
        minor_id="lila-id",
        guardian_id="mom-id",
        action="t",
    )
    entries = await svc.get_audit_log(
        minor_user_id="lila-id",
        requester_user_id="admin-id",
    )
    assert len(entries) >= 1


async def test_get_audit_log_denies_stranger(env):
    svc, _db = env
    await svc.record_action(
        minor_id="lila-id",
        guardian_id="mom-id",
        action="t",
    )
    with pytest.raises(GuardianRequiredError):
        await svc.get_audit_log(
            minor_user_id="lila-id",
            requester_user_id="mom-id",
        )


# ─── §CP.F2: block auto-removes from shared spaces ───────────────────────


async def test_block_user_removes_minor_from_shared_spaces(env):
    svc, db = env
    await svc.enable_protection(
        minor_username="lila",
        declared_age=12,
        actor_user_id="admin-id",
    )
    await svc.add_guardian(
        minor_user_id="lila-id",
        guardian_user_id="mom-id",
        actor_user_id="admin-id",
    )
    # Put both lila and bad-id in the same space.
    await db.enqueue(
        "INSERT INTO space_members(space_id, user_id, role) VALUES(?, ?, 'member')",
        ("sp-adult", "lila-id"),
    )
    await db.enqueue(
        "INSERT INTO space_members(space_id, user_id, role) VALUES(?, ?, 'member')",
        ("sp-adult", "bad-id"),
    )
    spaces = SimpleNamespace(leave_for=AsyncMock(return_value=True))
    svc.attach_space_service(spaces)
    await svc.block_user_for_minor(
        minor_user_id="lila-id",
        blocked_user_id="bad-id",
        guardian_user_id="mom-id",
    )
    # Through the one leave path (host and every household told), never a
    # bare row delete.
    spaces.leave_for.assert_awaited_once_with(
        "sp-adult", user_id="lila-id", actor_user_id="mom-id"
    )


# ─── list_conversations_for_minor + list_dm_contacts_for_minor ──────────


async def _seed_conv(db, *, conv_id: str, members: list[str]) -> None:
    """Insert a DM conversation + its local members for a given set of
    usernames so ``list_for_user`` resolves each one."""
    c = Conversation(
        id=conv_id,
        type=ConversationType.DM,
        created_at=datetime.now(UTC),
    )
    await db.enqueue(
        "INSERT INTO conversations(id, type, name, created_at,"
        " last_message_at, bot_enabled) VALUES(?, 'dm', NULL, ?, NULL, 0)",
        (c.id, c.created_at.isoformat()),
    )
    for u in members:
        await db.enqueue(
            "INSERT INTO conversation_members(conversation_id, username,"
            " joined_at) VALUES(?, ?, datetime('now'))",
            (conv_id, u),
        )


async def test_list_conversations_for_minor_returns_rows(env):
    svc, db = env
    svc.attach_conversation_repo(SqliteConversationRepo(db))
    await _protect(svc)
    await svc.add_guardian(
        minor_user_id="lila-id",
        guardian_user_id="mom-id",
        actor_user_id="admin-id",
    )
    await _seed_conv(db, conv_id="c1", members=["lila", "mom"])
    rows = await svc.list_conversations_for_minor(
        minor_user_id="lila-id",
        actor_user_id="mom-id",
    )
    assert len(rows) == 1
    assert rows[0]["id"] == "c1"


async def test_list_conversations_for_minor_stranger_denied(env):
    svc, _ = env
    svc.attach_conversation_repo(SqliteConversationRepo(env[1]))
    with pytest.raises(GuardianRequiredError):
        await svc.list_conversations_for_minor(
            minor_user_id="lila-id",
            actor_user_id="mom-id",
        )


async def test_list_dm_contacts_dedups_and_excludes_minor(env):
    svc, db = env
    svc.attach_conversation_repo(SqliteConversationRepo(db))
    await _protect(svc)
    await svc.add_guardian(
        minor_user_id="lila-id",
        guardian_user_id="mom-id",
        actor_user_id="admin-id",
    )
    # lila is in two conversations that share a peer (mom).
    await _seed_conv(db, conv_id="c1", members=["lila", "mom"])
    await _seed_conv(db, conv_id="c2", members=["lila", "mom"])
    contacts = await svc.list_dm_contacts_for_minor(
        minor_user_id="lila-id",
        actor_user_id="mom-id",
    )
    assert [c["username"] for c in contacts] == ["mom"]


async def test_list_dm_contacts_admin_allowed(env):
    svc, db = env
    await _protect(svc)
    svc.attach_conversation_repo(SqliteConversationRepo(db))
    await _seed_conv(db, conv_id="c1", members=["lila", "mom"])
    contacts = await svc.list_dm_contacts_for_minor(
        minor_user_id="lila-id",
        actor_user_id="admin-id",
    )
    assert len(contacts) == 1


# ─── Membership audit ────────────────────────────────────────────────────


async def test_record_membership_change_noop_for_non_minor(env):
    """A user without child-protection enabled triggers no audit rows."""
    svc, db = env
    # 'mom' is not CP-covered.
    await svc.record_membership_change(
        user_id="mom-id",
        space_id="sp-adult",
        action="joined",
        actor_id="admin-id",
    )
    row = await db.fetchone(
        "SELECT COUNT(*) AS n FROM minor_space_memberships_audit",
    )
    assert row["n"] == 0


async def test_record_membership_change_writes_row_for_minor(env):
    svc, db = env
    await svc.enable_protection(
        minor_username="lila",
        declared_age=12,
        actor_user_id="admin-id",
    )
    await svc.record_membership_change(
        user_id="lila-id",
        space_id="sp-adult",
        action="joined",
        actor_id="admin-id",
    )
    rows = await db.fetchall(
        "SELECT * FROM minor_space_memberships_audit WHERE minor_user_id=?",
        ("lila-id",),
    )
    assert len(rows) == 1
    assert rows[0]["action"] == "joined"
    assert rows[0]["space_id"] == "sp-adult"
    assert rows[0]["actor_id"] == "admin-id"


async def test_record_membership_change_rejects_bad_action(env):
    svc, _ = env
    with pytest.raises(ValueError, match="invalid membership action"):
        await svc.record_membership_change(
            user_id="lila-id",
            space_id="sp",
            action="exiled",  # not in the table's CHECK set
            actor_id="admin-id",
        )


async def test_get_membership_audit_guardian_access(env):
    svc, _ = env
    await svc.enable_protection(
        minor_username="lila",
        declared_age=12,
        actor_user_id="admin-id",
    )
    await svc.add_guardian(
        minor_user_id="lila-id",
        guardian_user_id="mom-id",
        actor_user_id="admin-id",
    )
    await svc.record_membership_change(
        user_id="lila-id",
        space_id="sp-adult",
        action="removed",
        actor_id="admin-id",
    )
    entries = await svc.get_membership_audit(
        minor_user_id="lila-id",
        requester_user_id="mom-id",
    )
    assert len(entries) == 1
    assert entries[0]["action"] == "removed"


async def test_get_membership_audit_admin_access(env):
    svc, _ = env
    await svc.enable_protection(
        minor_username="lila",
        declared_age=12,
        actor_user_id="admin-id",
    )
    await svc.record_membership_change(
        user_id="lila-id",
        space_id="sp-adult",
        action="joined",
        actor_id="admin-id",
    )
    # 'admin' is a household admin — must be allowed even though not a
    # guardian.
    entries = await svc.get_membership_audit(
        minor_user_id="lila-id",
        requester_user_id="admin-id",
    )
    assert len(entries) == 1


async def test_get_membership_audit_blocks_strangers(env):
    svc, _ = env
    await svc.enable_protection(
        minor_username="lila",
        declared_age=12,
        actor_user_id="admin-id",
    )
    # 'mom' is neither guardian nor admin yet.
    with pytest.raises(GuardianRequiredError):
        await svc.get_membership_audit(
            minor_user_id="lila-id",
            requester_user_id="mom-id",
        )


# ─── User-existence prechecks (audit follow-up to #280) ──────────────────


async def test_enable_protection_unknown_username_raises(env):
    """A typo'd ``minor_username`` would otherwise UPDATE 0 rows silently
    and still emit ``CpProtectionEnabled`` — surface 404 instead."""
    svc, _ = env
    with pytest.raises(UserNotFoundError) as excinfo:
        await svc.enable_protection(
            minor_username="ghost",
            declared_age=12,
            actor_user_id="admin-id",
        )
    assert "ghost" in str(excinfo.value)


async def test_disable_protection_unknown_username_raises(env):
    svc, _ = env
    with pytest.raises(UserNotFoundError):
        await svc.disable_protection(
            minor_username="ghost",
            actor_user_id="admin-id",
        )


async def test_add_guardian_unknown_minor_raises(env):
    """``cp_guardians.minor_user_id`` is FK to ``users(user_id)``; without
    the precheck a bad id surfaces as ``sqlite3.IntegrityError`` 500."""
    svc, _ = env
    with pytest.raises(UserNotFoundError) as excinfo:
        await svc.add_guardian(
            minor_user_id="nonexistent",
            guardian_user_id="mom-id",
            actor_user_id="admin-id",
        )
    assert "nonexistent" in str(excinfo.value)


async def test_add_guardian_unknown_guardian_raises(env):
    """Same precheck for ``guardian_user_id`` — symmetric FK."""
    svc, _ = env
    with pytest.raises(UserNotFoundError) as excinfo:
        await svc.add_guardian(
            minor_user_id="lila-id",
            guardian_user_id="nonexistent",
            actor_user_id="admin-id",
        )
    assert "nonexistent" in str(excinfo.value)


async def test_add_guardian_both_present_still_works(env):
    """Sanity check: the precheck doesn't break the happy path."""
    svc, db = env
    await _protect(svc)
    await svc.add_guardian(
        minor_user_id="lila-id",
        guardian_user_id="mom-id",
        actor_user_id="admin-id",
    )
    row = await db.fetchone(
        "SELECT 1 FROM cp_guardians WHERE minor_user_id='lila-id' "
        "AND guardian_user_id='mom-id'",
    )
    assert row is not None


# ─── Protected-account restrictions (§CP.R) ──────────────────────────────


async def test_unprotected_user_has_no_restrictions(env):
    svc, _ = env
    assert await svc.is_protected("lila-id") is False
    assert await svc.restrictions_for("lila-id") == ()
    # No-op for an unprotected user.
    await svc.require_unrestricted("lila-id", ProtectedCapability.BAZAAR)


async def test_protected_user_is_restricted(env):
    svc, _ = env
    await svc.enable_protection(
        minor_username="lila", declared_age=12, actor_user_id="admin-id"
    )
    assert await svc.is_protected("lila-id") is True
    assert await svc.restrictions_for("lila-id") == PROTECTED_ACCOUNT_RESTRICTIONS
    with pytest.raises(AccountProtectedError) as exc_info:
        await svc.require_unrestricted("lila-id", ProtectedCapability.API_TOKENS)
    assert exc_info.value.capability is ProtectedCapability.API_TOKENS


async def test_disabling_protection_lifts_restrictions(env):
    svc, _ = env
    await svc.enable_protection(
        minor_username="lila", declared_age=12, actor_user_id="admin-id"
    )
    await svc.disable_protection(minor_username="lila", actor_user_id="admin-id")
    assert await svc.is_protected("lila-id") is False
    await svc.require_unrestricted("lila-id", ProtectedCapability.BAZAAR)


async def test_unknown_user_is_not_protected(env):
    svc, _ = env
    assert await svc.is_protected("nobody-id") is False


async def test_protection_summary_for_self_lists_guardians(env):
    svc, _ = env
    await svc.enable_protection(
        minor_username="lila", declared_age=12, actor_user_id="admin-id"
    )
    await svc.add_guardian(
        minor_user_id="lila-id", guardian_user_id="mom-id", actor_user_id="admin-id"
    )
    summary = await svc.protection_summary_for_self("lila-id")
    assert summary == {
        "protected": True,
        "restrictions": [c.value for c in PROTECTED_ACCOUNT_RESTRICTIONS],
        "guardians": [{"user_id": "mom-id", "username": "mom", "display_name": "Mom"}],
    }
    # Never leaks the sensitive CP fields.
    assert not (set(summary) & SENSITIVE_FIELDS)


async def test_protection_summary_for_unprotected_user(env):
    svc, _ = env
    assert await svc.protection_summary_for_self("mom-id") == {
        "protected": False,
        "restrictions": [],
        "guardians": [],
    }


# ─── Guardian blocks + retroactive hooks (§CP.F2 / §CP.R) ────────────────


class _Gate:
    """A gated service recording the hooks it hears."""

    def __init__(self, *, fail: bool = False):
        self.protected: list[str] = []
        self.blocks: list[tuple[str, str]] = []
        self.lifted: list[tuple[str, frozenset[str]]] = []
        self.refused: list[str] = []
        self._fail = fail

    async def on_account_protected(self, user_id):
        if self._fail:
            raise RuntimeError("boom")
        self.protected.append(user_id)

    async def on_guardian_block(self, minor_user_id, blocked_user_id):
        self.blocks.append((minor_user_id, blocked_user_id))

    async def on_guardian_block_lifted(self, minor_user_id, instance_ids):
        self.lifted.append((minor_user_id, instance_ids))

    async def on_households_refused(self, user_id):
        self.refused.append(user_id)


class _OtherGate(_Gate):
    pass


async def _protect_lila(svc):
    await svc.enable_protection(
        minor_username="lila", declared_age=12, actor_user_id="admin-id"
    )
    await svc.add_guardian(
        minor_user_id="lila-id", guardian_user_id="mom-id", actor_user_id="admin-id"
    )


async def test_guardian_block_is_symmetric_while_protected(env):
    svc, _ = env
    await _protect_lila(svc)
    await svc.block_user_for_minor(
        minor_user_id="lila-id", blocked_user_id="u-x", guardian_user_id="mom-id"
    )
    assert await svc.is_guardian_blocked("lila-id", "u-x")
    assert await svc.is_guardian_blocked("u-x", "lila-id")
    assert not await svc.is_guardian_blocked("lila-id", "mom-id")
    assert not await svc.is_guardian_blocked("", "u-x")
    assert not await svc.is_guardian_blocked("u-x", "u-x")
    assert await svc.guardian_block_counterparts("lila-id") == frozenset({"u-x"})
    assert await svc.guardian_block_counterparts("u-x") == frozenset({"lila-id"})
    assert await svc.guardian_block_counterparts("") == frozenset()
    await svc.disable_protection(minor_username="lila", actor_user_id="admin-id")
    assert not await svc.is_guardian_blocked("u-x", "lila-id")


async def test_enable_protection_runs_every_gate_hook(env):
    svc, _ = env
    gate = _Gate()
    svc.register_gate(gate)
    await _protect_lila(svc)
    assert gate.protected == ["lila-id"]


async def test_a_rebuilt_service_replaces_its_twin(env):
    svc, _ = env
    old, new = _Gate(), _Gate()
    svc.register_gate(old)
    svc.register_gate(new)
    await _protect_lila(svc)
    assert old.protected == []
    assert new.protected == ["lila-id"]


async def test_a_failing_hook_does_not_stop_the_others_and_is_reported(env):
    svc, _ = env
    bad, good = _Gate(fail=True), _OtherGate()
    svc.register_gate(bad)
    svc.register_gate(good)
    with pytest.raises(ProtectionIncompleteError, match="Try again"):
        await svc.enable_protection(
            minor_username="lila", declared_age=12, actor_user_id="admin-id"
        )
    assert good.protected == ["lila-id"]
    # Protection itself is on regardless.
    assert await svc.is_protected("lila-id")


async def test_block_runs_the_guardian_block_hook(env):
    svc, _ = env
    gate = _Gate()
    svc.register_gate(gate)
    await _protect_lila(svc)
    await svc.block_user_for_minor(
        minor_user_id="lila-id", blocked_user_id="u-x", guardian_user_id="mom-id"
    )
    assert gate.blocks == [("lila-id", "u-x")]


async def test_guardian_blocks_household(env):
    svc, db = env
    await _protect_lila(svc)
    await db.enqueue(
        "INSERT INTO remote_instances(id, display_name, remote_identity_pk,"
        " key_self_to_remote, key_remote_to_self, remote_inbox_url,"
        " local_inbox_id, status, source) VALUES('peer-x', 'X', ?, 'k1', 'k2',"
        " 'https://x/wh', 'wh-x', 'confirmed', 'manual')",
        ("00" * 32,),
    )
    await db.enqueue(
        "INSERT INTO remote_users(user_id, instance_id, remote_username,"
        " display_name) VALUES('u-x', 'peer-x', 'x', 'X')"
    )
    await svc.block_user_for_minor(
        minor_user_id="lila-id", blocked_user_id="u-x", guardian_user_id="mom-id"
    )
    assert await svc.guardian_blocks_household("lila-id", "peer-x")
    assert await svc.guardian_blocks_household(None, "peer-x")
    assert not await svc.guardian_blocks_household("mom-id", "peer-x")
    assert not await svc.guardian_blocks_household("lila-id", "")


# ─── Lifting a block (§CP.F2) ───────────────────────────────────────────


async def _seed_remote_users(db) -> None:
    """``u-x`` and ``u-x2`` are homed on peer-x, ``u-y`` on peer-y."""
    for peer in ("peer-x", "peer-y"):
        await db.enqueue(
            "INSERT INTO remote_instances(id, display_name, remote_identity_pk,"
            " key_self_to_remote, key_remote_to_self, remote_inbox_url,"
            " local_inbox_id, status, source) VALUES(?, 'X', ?, 'k1', 'k2',"
            " 'https://x/wh', ?, 'confirmed', 'manual')",
            (peer, "00" * 32, f"wh-{peer}"),
        )
    for uid, peer in (("u-x", "peer-x"), ("u-x2", "peer-x"), ("u-y", "peer-y")):
        await db.enqueue(
            "INSERT INTO remote_users(user_id, instance_id, remote_username,"
            " display_name) VALUES(?, ?, ?, 'X')",
            (uid, peer, uid),
        )


async def _lift_env(env, *blocked: str) -> _Gate:
    svc, db = env
    await _seed_remote_users(db)
    await _protect_lila(svc)
    for uid in blocked:
        await svc.block_user_for_minor(
            minor_user_id="lila-id", blocked_user_id=uid, guardian_user_id="mom-id"
        )
    gate = _Gate()
    svc.register_gate(gate)
    return gate


async def _unblock(svc, uid: str) -> None:
    await svc.unblock_user_for_minor(
        minor_user_id="lila-id", blocked_user_id=uid, guardian_user_id="mom-id"
    )


async def test_unblock_lifts_the_blocked_persons_household(env):
    svc, _ = env
    gate = await _lift_env(env, "u-x", "u-y")
    await _unblock(svc, "u-x")
    assert gate.lifted == [("lila-id", frozenset({"peer-x"}))]


async def test_unblock_keeps_a_household_another_block_still_covers(env):
    svc, _ = env
    gate = await _lift_env(env, "u-x", "u-x2")
    await _unblock(svc, "u-x")
    assert gate.lifted == []
    # The last block naming someone there lifts it.
    await _unblock(svc, "u-x2")
    assert gate.lifted == [("lila-id", frozenset({"peer-x"}))]


async def test_unblock_of_a_local_person_lifts_nothing(env):
    svc, _ = env
    gate = await _lift_env(env, "admin-id")
    await _unblock(svc, "admin-id")
    assert gate.lifted == []


async def test_unblock_after_protection_is_lifted_is_refused(env):
    svc, _ = env
    gate = await _lift_env(env, "u-x")
    await svc.disable_protection(minor_username="lila", actor_user_id="admin-id")
    gate.lifted.clear()
    # Lifting protection ended the guardianship: the unblock is refused.
    with pytest.raises(GuardianRequiredError):
        await _unblock(svc, "u-x")
    assert gate.lifted == []


async def test_an_admin_removes_a_block_kept_across_a_lift(env):
    """A block survives a protection lift and counts again on re-protection,
    but the lift ended every guardianship: a household admin removes it
    before any guardian is assigned again (audited with the admin as actor)."""
    svc, _ = env
    gate = await _lift_env(env, "u-x")
    await svc.disable_protection(minor_username="lila", actor_user_id="admin-id")
    await _protect(svc)
    assert await svc.list_guardians("lila-id") == []
    assert await svc.is_guardian_blocked("lila-id", "u-x")
    gate.lifted.clear()
    await svc.unblock_user_for_minor(
        minor_user_id="lila-id", blocked_user_id="u-x", guardian_user_id="admin-id"
    )
    assert not await svc.is_guardian_blocked("lila-id", "u-x")
    assert gate.lifted == [("lila-id", frozenset({"peer-x"}))]
    log = await svc.list_audit_log("lila-id")
    assert [e["guardian_id"] for e in log if e["action"] == "unblock_user"] == [
        "admin-id"
    ]


async def test_a_non_admin_non_guardian_cannot_remove_a_block(env):
    svc, db = env
    await _lift_env(env, "u-x")
    await db.enqueue(
        "INSERT INTO users(username, user_id, display_name, is_admin)"
        " VALUES('neighbour', 'nb-id', 'Nb', 0)",
    )
    with pytest.raises(GuardianRequiredError):
        await svc.unblock_user_for_minor(
            minor_user_id="lila-id", blocked_user_id="u-x", guardian_user_id="nb-id"
        )
    assert await svc.is_guardian_blocked("lila-id", "u-x")


async def _protected_admin(svc, db) -> None:
    """``boss`` is a household admin under protection — a legacy row: since
    migration 0167 no row becomes both, so it is inserted that way."""
    await db.enqueue(
        "INSERT INTO users(username, user_id, display_name, is_admin,"
        " child_protection_enabled, is_minor, declared_age)"
        " VALUES('boss', 'boss-id', 'Boss', 1, 1, 1, 16)",
    )


async def test_a_protected_admin_cannot_remove_their_own_block(env):
    svc, db = env
    await _protected_admin(svc, db)
    await svc.add_guardian(
        minor_user_id="boss-id", guardian_user_id="mom-id", actor_user_id="admin-id"
    )
    await svc.block_user_for_minor(
        minor_user_id="boss-id", blocked_user_id="u-x", guardian_user_id="mom-id"
    )
    with pytest.raises(GuardianRequiredError):
        await svc.unblock_user_for_minor(
            minor_user_id="boss-id", blocked_user_id="u-x", guardian_user_id="boss-id"
        )
    assert await svc.is_guardian_blocked("boss-id", "u-x")


async def test_a_protected_admin_has_no_admin_reach_over_another_child(env):
    svc, db = env
    await _lift_env(env, "u-x")
    await _protected_admin(svc, db)
    with pytest.raises(GuardianRequiredError):
        await svc.unblock_user_for_minor(
            minor_user_id="lila-id", blocked_user_id="u-x", guardian_user_id="boss-id"
        )
    with pytest.raises(GuardianRequiredError):
        await svc.list_conversations_for_minor(
            minor_user_id="lila-id", actor_user_id="boss-id"
        )
    assert await svc.is_guardian_blocked("lila-id", "u-x")
    # An unprotected admin still can.
    await svc.unblock_user_for_minor(
        minor_user_id="lila-id", blocked_user_id="u-x", guardian_user_id="admin-id"
    )
    assert not await svc.is_guardian_blocked("lila-id", "u-x")


async def test_a_deprovisioned_admin_cannot_remove_a_block(env):
    """Fable: an admin flag on a soft-deleted person gives no admin reach."""
    svc, db = env
    await _lift_env(env, "u-x")
    await db.enqueue(
        "INSERT INTO users(username, user_id, display_name, is_admin, state)"
        " VALUES('gone', 'gone-id', 'Gone', 1, 'inactive')",
    )
    with pytest.raises(GuardianRequiredError):
        await svc.unblock_user_for_minor(
            minor_user_id="lila-id", blocked_user_id="u-x", guardian_user_id="gone-id"
        )
    with pytest.raises(SpacePermissionError):
        await svc.disable_protection(minor_username="lila", actor_user_id="gone-id")
    assert await svc.is_guardian_blocked("lila-id", "u-x")


async def test_an_admin_cannot_be_protected(env):
    """A protected account is not an admin: remove the admin rights first
    (the last admin can't be demoted, so the household keeps one)."""
    svc, _ = env
    with pytest.raises(AdminCannotBeProtectedError, match="remove the admin rights"):
        await svc.enable_protection(
            minor_username="admin", declared_age=16, actor_user_id="admin-id"
        )
    assert not await svc.is_protected("admin-id")


async def test_an_admin_still_cannot_add_a_block(env):
    """Adding a block restricts the child: guardians decide (an admin
    assigns a guardian first)."""
    svc, _ = env
    await _protect(svc)
    with pytest.raises(GuardianRequiredError):
        await svc.block_user_for_minor(
            minor_user_id="lila-id", blocked_user_id="u-x", guardian_user_id="admin-id"
        )


async def test_an_admin_cannot_remove_a_block_while_unprotected(env):
    svc, _ = env
    await _lift_env(env, "u-x")
    await svc.disable_protection(minor_username="lila", actor_user_id="admin-id")
    with pytest.raises(GuardianRequiredError):
        await svc.unblock_user_for_minor(
            minor_user_id="lila-id", blocked_user_id="u-x", guardian_user_id="admin-id"
        )


async def test_disable_protection_lifts_every_covered_household(env):
    svc, _ = env
    gate = await _lift_env(env, "u-x", "u-x2", "u-y", "admin-id")
    await svc.disable_protection(minor_username="lila", actor_user_id="admin-id")
    assert gate.lifted == [("lila-id", frozenset({"peer-x", "peer-y"}))]


async def test_disable_protection_without_blocks_lifts_nothing(env):
    svc, _ = env
    gate = await _lift_env(env)
    await svc.disable_protection(minor_username="lila", actor_user_id="admin-id")
    assert gate.lifted == []


# ─── A blocked remote person placed later (§CP.F2) ─────────────────────


async def test_remote_user_placed_runs_the_block_hooks_for_each_blocking_minor(env):
    """A block on someone with no ``remote_users`` row yet (or again after a
    re-pair) covers their household only once the row lands — the hooks run
    then, as if the block was just added."""
    svc, _db = env
    gate = await _lift_env(env, "u-x")
    await svc.on_remote_user_placed("u-x")
    assert gate.blocks == [("lila-id", "u-x")]


async def test_remote_user_placed_ignores_someone_nobody_blocked(env):
    svc, _db = env
    gate = await _lift_env(env, "u-x")
    await svc.on_remote_user_placed("u-y")
    await svc.on_remote_user_placed("")
    assert gate.blocks == []


async def test_remote_user_placed_ignores_a_block_while_not_protected(env):
    svc, _db = env
    gate = await _lift_env(env, "u-x")
    await svc.disable_protection(minor_username="lila", actor_user_id="admin-id")
    await svc.on_remote_user_placed("u-x")
    assert gate.blocks == []


# ─── A guardian removes their minor from a space ─────────────────────────


async def _protected_lila_seated(svc, db):
    await svc.enable_protection(
        minor_username="lila", declared_age=12, actor_user_id="admin-id"
    )
    await svc.add_guardian(
        minor_user_id="lila-id", guardian_user_id="mom-id", actor_user_id="admin-id"
    )
    svc.attach_space_repo(SqliteSpaceRepo(db))
    await db.enqueue(
        "INSERT INTO space_members(space_id, user_id, role)"
        " VALUES('sp-adult', 'lila-id', 'member')"
    )


async def test_a_guardians_kick_is_the_minors_leave(env):
    """The seat ends through the space service's one leave path (host told,
    roster on every household, release) — never a bare local delete."""
    svc, db = env
    await _protected_lila_seated(svc, db)
    spaces = SimpleNamespace(leave_for=AsyncMock(return_value=True))
    svc.attach_space_service(spaces)
    assert await svc.kick_from_space(
        minor_user_id="lila-id", space_id="sp-adult", guardian_user_id="mom-id"
    )
    spaces.leave_for.assert_awaited_once_with(
        "sp-adult", user_id="lila-id", actor_user_id="mom-id"
    )
    log = await svc.list_audit_log("lila-id")
    assert [e["action"] for e in log].count("kick_from_space") == 1


async def test_a_guardian_row_gives_no_kick_once_protection_is_off(env):
    """A guardian row left after protection was lifted (or set on an adult)
    never ends an adult's seat."""
    svc, db = env
    await _protected_lila_seated(svc, db)
    await svc.disable_protection(minor_username="lila", actor_user_id="admin-id")
    spaces = SimpleNamespace(leave_for=AsyncMock(return_value=True))
    svc.attach_space_service(spaces)
    with pytest.raises(GuardianRequiredError):
        await svc.kick_from_space(
            minor_user_id="lila-id", space_id="sp-adult", guardian_user_id="mom-id"
        )
    spaces.leave_for.assert_not_awaited()


async def test_a_kick_is_audited_even_when_the_leave_fails_part_way(env):
    svc, db = env
    await _protected_lila_seated(svc, db)
    svc.attach_space_service(
        SimpleNamespace(leave_for=AsyncMock(side_effect=RuntimeError("rotation")))
    )
    with pytest.raises(RuntimeError):
        await svc.kick_from_space(
            minor_user_id="lila-id", space_id="sp-adult", guardian_user_id="mom-id"
        )
    log = await svc.list_audit_log("lila-id")
    assert "kick_from_space" in [e["action"] for e in log]


async def test_only_the_minors_guardian_may_kick(env):
    """An admin who is not this minor's guardian (or another minor's
    guardian) gets nothing ended."""
    svc, _db = env
    spaces = SimpleNamespace(leave_for=AsyncMock(return_value=True))
    svc.attach_space_service(spaces)
    with pytest.raises(GuardianRequiredError):
        await svc.kick_from_space(
            minor_user_id="lila-id", space_id="sp-adult", guardian_user_id="admin-id"
        )
    spaces.leave_for.assert_not_awaited()


async def test_a_kick_of_a_minor_without_a_seat_records_nothing(env):
    svc, db = env
    await _protected_lila_seated(svc, db)
    await db.enqueue("DELETE FROM space_members WHERE user_id='lila-id'")
    spaces = SimpleNamespace(leave_for=AsyncMock(return_value=True))
    svc.attach_space_service(spaces)
    assert not await svc.kick_from_space(
        minor_user_id="lila-id", space_id="sp-adult", guardian_user_id="mom-id"
    )
    spaces.leave_for.assert_not_awaited()
    log = await svc.list_audit_log("lila-id")
    assert "kick_from_space" not in [e["action"] for e in log]


async def test_a_former_guardians_block_ends_no_adults_seat(env):
    """Protection lifted: the guardianship ends with it, so a block by the
    former guardian is refused and ends none of the (now adult) person's
    seats."""
    svc, db = env
    await _protected_lila_seated(svc, db)
    await svc.disable_protection(minor_username="lila", actor_user_id="admin-id")
    await db.enqueue(
        "INSERT INTO space_members(space_id, user_id, role)"
        " VALUES('sp-adult', 'bad-id', 'member')"
    )
    spaces = SimpleNamespace(leave_for=AsyncMock(return_value=True))
    svc.attach_space_service(spaces)
    with pytest.raises(GuardianRequiredError):
        await svc.block_user_for_minor(
            minor_user_id="lila-id", blocked_user_id="bad-id", guardian_user_id="mom-id"
        )
    spaces.leave_for.assert_not_awaited()


async def test_a_refused_kick_is_not_audited(env):
    """The minor owns the space: nothing ended, nothing audited."""
    svc, db = env
    await _protected_lila_seated(svc, db)
    svc.attach_space_service(
        SimpleNamespace(leave_for=AsyncMock(side_effect=SpacePermissionError("owner")))
    )
    with pytest.raises(SpacePermissionError):
        await svc.kick_from_space(
            minor_user_id="lila-id", space_id="sp-adult", guardian_user_id="mom-id"
        )
    log = await svc.list_audit_log("lila-id")
    assert "kick_from_space" not in [e["action"] for e in log]


# ─── Guardians only for protected accounts (follow-up to #1462) ─────────


async def _protect(svc, username: str = "lila", age: int = 12) -> None:
    await svc.enable_protection(
        minor_username=username, declared_age=age, actor_user_id="admin-id"
    )


async def _guardian_rows(db) -> list[tuple[str, str]]:
    rows = await db.fetchall(
        "SELECT minor_user_id, guardian_user_id FROM cp_guardians ORDER BY 1, 2"
    )
    return [(r["minor_user_id"], r["guardian_user_id"]) for r in rows]


async def test_add_guardian_refuses_an_unprotected_account(env):
    """A guardian is only ever assigned to a protected account: a link to an
    adult would hand its holder their DM list, spaces and audit log."""
    svc, db = env
    with pytest.raises(ValueError, match="protected"):
        await svc.add_guardian(
            minor_user_id="lila-id",
            guardian_user_id="mom-id",
            actor_user_id="admin-id",
        )
    assert await _guardian_rows(db) == []


async def test_add_guardian_refuses_a_protected_guardian(env):
    """A protected account is nobody's guardian."""
    svc, db = env
    await _protect(svc, "lila")
    await _protect(svc, "mom", age=16)
    with pytest.raises(ValueError, match="protected"):
        await svc.add_guardian(
            minor_user_id="lila-id",
            guardian_user_id="mom-id",
            actor_user_id="admin-id",
        )
    assert await _guardian_rows(db) == []


async def test_disable_protection_ends_every_guardianship(env):
    """Lifting protection ends the guardians' rights over the account, and
    each of them hears of it (their Parent Control list changes)."""
    svc, db = env
    removed: list[tuple[str, str]] = []

    async def _on_removed(event) -> None:
        removed.append((event.minor_user_id, event.guardian_user_id))

    svc._bus.subscribe(CpGuardianRemoved, _on_removed)
    await _protect(svc)
    await svc.add_guardian(
        minor_user_id="lila-id", guardian_user_id="mom-id", actor_user_id="admin-id"
    )
    await svc.disable_protection(minor_username="lila", actor_user_id="admin-id")
    assert await _guardian_rows(db) == []
    assert await svc.is_guardian_of("mom-id", "lila-id") is False
    assert await svc.list_minors_for_guardian("mom-id") == []
    assert removed == [("lila-id", "mom-id")]


async def test_reenabling_protection_restores_no_guardian(env):
    """Turning protection back on starts with no guardian: the earlier one
    regains nothing until an admin assigns them again."""
    svc, _db = env
    await _protect(svc)
    await svc.add_guardian(
        minor_user_id="lila-id", guardian_user_id="mom-id", actor_user_id="admin-id"
    )
    await svc.disable_protection(minor_username="lila", actor_user_id="admin-id")
    await _protect(svc)
    assert await svc.list_guardians("lila-id") == []
    with pytest.raises(GuardianRequiredError):
        await svc.list_conversations_for_minor(
            minor_user_id="lila-id", actor_user_id="mom-id"
        )
    with pytest.raises(GuardianRequiredError):
        await svc.block_user_for_minor(
            minor_user_id="lila-id",
            blocked_user_id="bad-id",
            guardian_user_id="mom-id",
        )
    with pytest.raises(GuardianRequiredError):
        await svc.get_audit_log("lila-id", "mom-id")


async def test_deprovisioning_a_guardian_ends_their_guardianship(env):
    """A guardian who leaves the household stops being anyone's guardian
    (migration 0167), and coming back restores nothing until an admin
    assigns them again."""
    svc, db = env
    users = UserService(
        SqliteUserRepo(db),
        svc._bus,
        own_instance_public_key=generate_identity_keypair().public_key,
    )
    await _protect(svc)
    await svc.add_guardian(
        minor_user_id="lila-id", guardian_user_id="mom-id", actor_user_id="admin-id"
    )
    await users.deprovision("mom")
    assert await _guardian_rows(db) == []
    assert await svc.is_guardian_of("mom-id", "lila-id") is False
    await users.provision(username="mom", display_name="Mom")
    assert await svc.is_guardian_of("mom-id", "lila-id") is False
    assert await svc.list_minors_for_guardian("mom-id") == []
    with pytest.raises(GuardianRequiredError):
        await svc.list_conversations_for_minor(
            minor_user_id="lila-id", actor_user_id="mom-id"
        )


async def test_protecting_a_guardian_ends_their_guardianships(env):
    """A guardian who becomes protected stops being anyone's guardian, and
    the account they looked after hears of it."""
    svc, db = env
    removed: list[tuple[str, str]] = []

    async def _on_removed(event) -> None:
        removed.append((event.minor_user_id, event.guardian_user_id))

    svc._bus.subscribe(CpGuardianRemoved, _on_removed)
    await _protect(svc)
    await svc.add_guardian(
        minor_user_id="lila-id", guardian_user_id="mom-id", actor_user_id="admin-id"
    )
    await _protect(svc, "mom", age=17)
    assert await _guardian_rows(db) == []
    assert removed == [("lila-id", "mom-id")]


async def test_an_admin_reads_nothing_of_an_unprotected_account(env):
    """Fable review: the admin bypass of the guardian reads is for protected
    accounts only — a former guardian who is an admin (or any admin) reads
    no adult's DM list, contacts, spaces, blocks or audit trails."""
    svc, _db = env
    await _protect(svc)
    await svc.disable_protection(minor_username="lila", actor_user_id="admin-id")
    for read in (
        svc.list_conversations_for_minor(
            minor_user_id="lila-id", actor_user_id="admin-id"
        ),
        svc.list_dm_contacts_for_minor(
            minor_user_id="lila-id", actor_user_id="admin-id"
        ),
        svc.list_spaces_for_minor(minor_user_id="lila-id", actor_user_id="admin-id"),
        svc.list_blocks_for_minor(minor_user_id="lila-id", actor_user_id="admin-id"),
        svc.get_audit_log("lila-id", "admin-id"),
        svc.get_membership_audit("lila-id", "admin-id"),
    ):
        with pytest.raises(GuardianRequiredError):
            await read
    # A protected account's admin read still works.
    await _protect(svc)
    assert (
        await svc.list_blocks_for_minor(
            minor_user_id="lila-id", actor_user_id="admin-id"
        )
        == []
    )


async def test_add_guardian_refuses_an_inactive_person(env):
    svc, db = env
    await _protect(svc)
    await db.enqueue("UPDATE users SET state='inactive' WHERE user_id='mom-id'")
    with pytest.raises(ValueError, match="active"):
        await svc.add_guardian(
            minor_user_id="lila-id", guardian_user_id="mom-id", actor_user_id="admin-id"
        )


async def test_dm_refused_senders_names_the_refused_households_people(env):
    """§CP.F3 on the read side: of a conversation's senders, the people of a
    household the rule refuses a protected reader — never her own
    household's, never for an adult; a sender homed nowhere known is
    refused (fail closed)."""
    svc, db = env
    await _protect_lila_only(svc)
    await _pair(db, "seen-iid")
    await _allow(db, "seen-iid", "lila-id")
    await _pair(db, "hidden-iid")
    await _hide(db, "hidden-iid", "lila-id")
    for user_id, iid in (("u-seen", "seen-iid"), ("u-hid", "hidden-iid")):
        await db.enqueue(
            "INSERT INTO remote_users(user_id, instance_id, remote_username,"
            " display_name) VALUES(?,?,?,?)",
            (user_id, iid, user_id, user_id),
        )
    senders = {"mom-id", "u-seen", "u-hid", "u-nowhere"}
    assert await svc.dm_refused_senders("lila-id", senders) == {
        "u-hid",
        "u-nowhere",
    }
    assert await svc.dm_refused_senders("mom-id", senders) == frozenset()


async def test_a_row_still_marked_deleted_is_no_guardian(env):
    """One definition of active: ``state`` alone said 'active' here."""
    svc, db = env
    await _protect(svc)
    await db.enqueue("UPDATE users SET deleted_at='2026-12-01' WHERE user_id='mom-id'")
    with pytest.raises(ValueError, match="active"):
        await svc.add_guardian(
            minor_user_id="lila-id", guardian_user_id="mom-id", actor_user_id="admin-id"
        )


async def test_the_home_assistant_owner_cannot_be_protected(env):
    """Protecting revokes personal API tokens; the HA owner's include the
    HA integration's, which the one-off bootstrap never mints again — so
    the HA owner (even demoted) is refused, and the token stays live."""
    svc, db = env
    users = SqliteUserRepo(db)
    await users.create_api_token("lila-id", "hash-int", HA_INTEGRATION_TOKEN_LABEL)
    with pytest.raises(HaOwnerError):
        await svc.enable_protection(
            minor_username="lila", declared_age=12, actor_user_id="admin-id"
        )
    assert not (await users.get("lila")).child_protection_enabled
    assert await users.holds_live_token("lila-id", HA_INTEGRATION_TOKEN_LABEL)
