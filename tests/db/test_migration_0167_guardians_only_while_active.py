"""Migration 0167 — a guardian link names an active guardian. Deprovisioning
a guardian (``users.state`` leaving ``'active'``, on every path that writes
it) ends their links, reactivating them brings none back, links already held
by an inactive guardian are dropped, and a new link to one is refused."""

from __future__ import annotations

import sqlite3

import pytest

from socialhome.db.migrations import discover_migrations
from tests.db.connections import connect
from tests.migration_chain import apply_through

_VERSION = 167


def _fresh(tmp_path) -> sqlite3.Connection:
    c = connect(tmp_path / "t.db", isolation_level=None)
    c.row_factory = sqlite3.Row
    c.execute("PRAGMA foreign_keys=ON")
    c.execute(
        "CREATE TABLE IF NOT EXISTS schema_version ("
        " version INTEGER PRIMARY KEY, description TEXT,"
        " applied_at TEXT NOT NULL DEFAULT (datetime('now')))"
    )
    return c


def _user(c, uid: str, *, protected: bool = False) -> None:
    c.execute(
        "INSERT INTO users(username, user_id, display_name,"
        " child_protection_enabled, is_minor) VALUES(?, ?, ?, ?, ?)",
        (uid, uid, uid, int(protected), int(protected)),
    )


def _link(c, minor: str, guardian: str) -> None:
    c.execute(
        "INSERT INTO cp_guardians(minor_user_id, guardian_user_id, granted_by)"
        " VALUES(?, ?, 'admin')",
        (minor, guardian),
    )


def _links(c) -> list[tuple[str, str]]:
    return [
        (r[0], r[1])
        for r in c.execute(
            "SELECT minor_user_id, guardian_user_id FROM cp_guardians ORDER BY 1, 2"
        )
    ]


def _deprovision(c, uid: str) -> None:
    """``SqliteUserRepo.soft_delete``'s write."""
    c.execute(
        "UPDATE users SET state='inactive', deleted_at='2026-12-01T00:00:00+00:00',"
        " grace_until='2026-12-31T00:00:00+00:00' WHERE user_id=?",
        (uid,),
    )


def _household(c) -> None:
    _user(c, "kid", protected=True)
    _user(c, "teen", protected=True)
    _user(c, "mom")
    _user(c, "dad")


def test_repair_drops_links_of_an_inactive_guardian(tmp_path):
    c = _fresh(tmp_path)
    apply_through(c, _VERSION - 1)
    _household(c)
    _link(c, "kid", "mom")
    _link(c, "teen", "mom")
    _link(c, "kid", "dad")
    _deprovision(c, "mom")
    apply_through(c, _VERSION)
    assert _links(c) == [("kid", "dad")]


def test_deprovisioning_a_guardian_ends_their_links(tmp_path):
    c = _fresh(tmp_path)
    apply_through(c, _VERSION)
    _household(c)
    _link(c, "kid", "mom")
    _link(c, "teen", "mom")
    _link(c, "kid", "dad")
    _deprovision(c, "mom")
    assert _links(c) == [("kid", "dad")]
    # Reactivating them brings nothing back.
    c.execute(
        "UPDATE users SET state='active', deleted_at=NULL, grace_until=NULL"
        " WHERE user_id='mom'"
    )
    assert _links(c) == [("kid", "dad")]


def test_an_update_that_keeps_a_guardian_active_keeps_every_link(tmp_path):
    """The user upsert rewrites ``state`` on every save."""
    c = _fresh(tmp_path)
    apply_through(c, _VERSION)
    _household(c)
    _link(c, "kid", "mom")
    c.execute("UPDATE users SET display_name='Mom', state='active' WHERE user_id='mom'")
    assert _links(c) == [("kid", "mom")]


def test_a_link_to_an_inactive_guardian_is_refused(tmp_path):
    c = _fresh(tmp_path)
    apply_through(c, _VERSION)
    _household(c)
    _deprovision(c, "mom")
    with pytest.raises(sqlite3.IntegrityError):
        _link(c, "kid", "mom")
    with pytest.raises(sqlite3.IntegrityError):
        c.execute(
            "INSERT OR IGNORE INTO cp_guardians(minor_user_id, guardian_user_id,"
            " granted_by) VALUES('kid', 'mom', 'admin')"
        )
    _link(c, "kid", "dad")
    with pytest.raises(sqlite3.IntegrityError):
        c.execute("UPDATE cp_guardians SET guardian_user_id='mom'")
    assert _links(c) == [("kid", "dad")]


def test_before_0167_a_deprovisioned_guardian_kept_the_link(tmp_path):
    """The bug, pinned on the previous schema."""
    c = _fresh(tmp_path)
    apply_through(c, _VERSION - 1)
    _household(c)
    _link(c, "kid", "mom")
    _deprovision(c, "mom")
    assert _links(c) == [("kid", "mom")]


def test_a_protected_account_cannot_become_an_admin(tmp_path):
    """Neither order: promoting a protected person, or protecting an admin."""
    c = _fresh(tmp_path)
    apply_through(c, _VERSION)
    _household(c)
    with pytest.raises(sqlite3.IntegrityError):
        c.execute("UPDATE users SET is_admin=1 WHERE user_id='kid'")
    c.execute("UPDATE users SET is_admin=1 WHERE user_id='mom'")
    with pytest.raises(sqlite3.IntegrityError):
        c.execute("UPDATE users SET child_protection_enabled=1 WHERE user_id='mom'")
    rows = c.execute(
        "SELECT user_id FROM users WHERE is_admin=1 AND child_protection_enabled=1"
    ).fetchall()
    assert rows == []


def _legacy_admin(c, uid: str) -> None:
    """A protected admin as a released build allowed (before 0167)."""
    c.execute("UPDATE users SET is_admin=1 WHERE user_id=?", (uid,))


def _flags(c, uid: str) -> tuple:
    r = c.execute(
        "SELECT is_admin, child_protection_enabled, is_minor, declared_age"
        " FROM users WHERE user_id=?",
        (uid,),
    ).fetchone()
    return tuple(r)


def test_repair_demotes_a_protected_admin_when_another_admin_remains(tmp_path):
    c = _fresh(tmp_path)
    apply_through(c, _VERSION - 1)
    _household(c)
    c.execute("UPDATE users SET declared_age=12 WHERE user_id='kid'")
    _legacy_admin(c, "kid")
    _legacy_admin(c, "mom")
    _link(c, "kid", "dad")
    apply_through(c, _VERSION)
    assert _flags(c, "kid") == (0, 1, 1, 12)  # still protected, not an admin
    assert _flags(c, "mom")[0] == 1
    assert _links(c) == [("kid", "dad")]


def test_repair_lifts_protection_of_a_households_only_admins(tmp_path):
    """With no other usable admin, demoting would leave the household with
    none; the protection goes instead — as ``disable_protection`` does (and
    the account could lift it itself on the released build)."""
    c = _fresh(tmp_path)
    apply_through(c, _VERSION - 1)
    _household(c)
    _legacy_admin(c, "kid")
    c.execute("UPDATE users SET is_admin=1, state='inactive' WHERE user_id='mom'")
    _link(c, "kid", "dad")
    apply_through(c, _VERSION)
    assert _flags(c, "kid") == (1, 0, 0, None)
    assert _links(c) == []  # 0165: the lift ends the guardianships


def test_repair_leaves_no_row_both_protected_and_admin(tmp_path):
    c = _fresh(tmp_path)
    apply_through(c, _VERSION - 1)
    _household(c)
    _legacy_admin(c, "kid")
    _legacy_admin(c, "teen")
    c.execute("UPDATE users SET state='inactive' WHERE user_id='teen'")
    apply_through(c, _VERSION)
    both = c.execute(
        "SELECT user_id FROM users WHERE is_admin=1 AND child_protection_enabled=1"
    ).fetchall()
    assert both == []


def test_repair_completes_a_half_reactivated_row(tmp_path):
    """An older HAOS boot set ``state='active'`` and left ``deleted_at``:
    one definition of active from here on."""
    c = _fresh(tmp_path)
    apply_through(c, _VERSION - 1)
    _household(c)
    c.execute(
        "UPDATE users SET deleted_at='2026-01-01', grace_until='2026-02-01'"
        " WHERE user_id='mom'"
    )
    apply_through(c, _VERSION)
    row = c.execute(
        "SELECT deleted_at, grace_until FROM users WHERE user_id='mom'"
    ).fetchone()
    assert tuple(row) == (None, None)


def _usable(c) -> list[str]:
    return [
        r[0]
        for r in c.execute(
            "SELECT user_id FROM users WHERE is_admin=1 AND child_protection_enabled=0"
            " AND state='active' AND deleted_at IS NULL ORDER BY 1"
        )
    ]


@pytest.mark.parametrize(
    "change",
    [
        "is_admin=0",
        "state='inactive'",
        "deleted_at='2026-12-01'",
    ],
)
def test_the_last_usable_admin_stays(tmp_path, change):
    """Fable 4: the service's last-admin check was check-then-act — two
    concurrent demotions ended with none. The database holds the rule."""
    c = _fresh(tmp_path)
    apply_through(c, _VERSION)
    _household(c)
    c.execute("UPDATE users SET is_admin=1 WHERE user_id IN ('mom','dad')")
    c.execute(f"UPDATE users SET {change} WHERE user_id='mom'")
    with pytest.raises(sqlite3.IntegrityError, match="last usable admin"):
        c.execute(f"UPDATE users SET {change} WHERE user_id='dad'")
    assert _usable(c) == ["dad"]


def test_a_household_without_an_admin_still_takes_writes(tmp_path):
    """Before setup there is no admin: only a usable admin leaving trips it."""
    c = _fresh(tmp_path)
    apply_through(c, _VERSION)
    _household(c)
    c.execute(
        "UPDATE users SET display_name='Mom', state='inactive' WHERE user_id='mom'"
    )
    c.execute("UPDATE users SET is_admin=1 WHERE user_id='dad'")
    c.execute("UPDATE users SET display_name='Dad', is_admin=1 WHERE user_id='dad'")
    assert _usable(c) == ["dad"]


def test_the_lift_is_audited(tmp_path):
    """Fable 4: the protection the repair lifts is written to the guardian
    audit log, so the household can see it happened."""
    c = _fresh(tmp_path)
    apply_through(c, _VERSION - 1)
    _household(c)
    _legacy_admin(c, "kid")
    apply_through(c, _VERSION)
    rows = c.execute(
        "SELECT minor_id, guardian_id, action FROM guardian_audit_log"
    ).fetchall()
    assert [tuple(r) for r in rows] == [("kid", "system", "protection_lifted")]


def test_running_the_script_again_does_not_fail(tmp_path):
    """Final review N1: the script is re-run safe — a crash after its
    triggers were created but before ``schema_version`` recorded it must
    not wedge the next start. A second run keeps every rule in force."""
    c = _fresh(tmp_path)
    apply_through(c, _VERSION)
    mig = next(m for m in discover_migrations() if m.version == _VERSION)
    mig.apply(c)
    _household(c)
    _link(c, "kid", "mom")
    _deprovision(c, "mom")
    assert _links(c) == []


# ── Existing pairs keep what they see (owner 2026-12-03) ────────────────


def _peer(c, iid: str, *, status: str = "confirmed", source: str = "manual") -> None:
    c.execute(
        "INSERT INTO remote_instances(id, display_name, remote_identity_pk,"
        " key_self_to_remote, key_remote_to_self, remote_inbox_url,"
        " local_inbox_id, status, source)"
        " VALUES(?, 'P', 'aa', 'k', 'k', 'https://x', ?, ?, ?)",
        (iid, f"wh-{iid}", status, source),
    )


def _vis(c) -> set[tuple[str, str, int]]:
    return {
        (r[0], r[1], int(r[2]))
        for r in c.execute(
            "SELECT instance_id, user_id, visible FROM peer_user_visibility"
        )
    }


def test_a_protected_account_stays_visible_on_every_existing_pair(tmp_path):
    """Hidden-until-allowed is for households paired after the update: on a
    pair confirmed before it, a protected account stays as visible as it
    was — an explicit allow is written where no row decided; a hide stays,
    adults get no row, and a pair still pending starts hidden. A space seat
    isn't a pair: it gets none, so its upgrade to a pair starts hidden."""
    c = _fresh(tmp_path)
    apply_through(c, _VERSION - 1)
    _household(c)
    _peer(c, "grandma")
    _peer(c, "seat", source="space_session")
    _peer(c, "pending", status="pending_sent")
    c.execute(
        "INSERT INTO peer_user_visibility(instance_id, user_id, visible)"
        " VALUES('grandma', 'teen', 0)"
    )
    apply_through(c, _VERSION)
    assert _vis(c) == {
        ("grandma", "kid", 1),
        ("grandma", "teen", 0),
    }


def test_the_existing_pairs_repair_runs_again_without_changing_a_row(tmp_path):
    c = _fresh(tmp_path)
    apply_through(c, _VERSION - 1)
    _household(c)
    _peer(c, "grandma")
    apply_through(c, _VERSION)
    c.execute(
        "UPDATE peer_user_visibility SET visible=0"
        " WHERE instance_id='grandma' AND user_id='kid'"
    )
    next(m for m in discover_migrations() if m.version == _VERSION).apply(c)
    assert ("grandma", "kid", 0) in _vis(c)
