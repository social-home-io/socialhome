"""Migration 0166 — a guardian link names an active guardian. Deprovisioning
a guardian (``users.state`` leaving ``'active'``, on every path that writes
it) ends their links, reactivating them brings none back, links already held
by an inactive guardian are dropped, and a new link to one is refused."""

from __future__ import annotations

import sqlite3

import pytest

from tests.db.connections import connect
from tests.migration_chain import apply_through

_VERSION = 166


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


def test_before_0166_a_deprovisioned_guardian_kept_the_link(tmp_path):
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


def test_a_legacy_protected_admin_row_still_takes_every_other_write(tmp_path):
    """No destructive repair: a row that was both before 0166 keeps working
    (the user upsert rewrites ``is_admin`` on every save)."""
    c = _fresh(tmp_path)
    apply_through(c, _VERSION - 1)
    _household(c)
    c.execute("UPDATE users SET is_admin=1 WHERE user_id='kid'")
    apply_through(c, _VERSION)
    c.execute("UPDATE users SET display_name='Kid', is_admin=1 WHERE user_id='kid'")
    # Demoting it is fine; promoting it back is not.
    c.execute("UPDATE users SET is_admin=0 WHERE user_id='kid'")
    with pytest.raises(sqlite3.IntegrityError):
        c.execute("UPDATE users SET is_admin=1 WHERE user_id='kid'")
