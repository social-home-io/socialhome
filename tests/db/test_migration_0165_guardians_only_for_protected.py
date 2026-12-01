"""Migration 0165 — a guardian link only ever joins an unprotected person to
a protected account of this household. Rows that break the rule (left by
lifting protection, or assigned to an adult) are dropped, a new one is
refused, and lifting protection (or protecting the guardian) drops the
links it ends — on every path that changes the flag."""

from __future__ import annotations

import sqlite3

import pytest

from tests.db.connections import connect
from tests.migration_chain import apply_through

_VERSION = 165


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


def _household(c) -> None:
    _user(c, "kid", protected=True)
    _user(c, "teen", protected=True)
    _user(c, "adult")
    _user(c, "mom")


def test_repair_drops_links_that_break_the_rule(tmp_path):
    c = _fresh(tmp_path)
    apply_through(c, _VERSION - 1)
    _household(c)
    _link(c, "kid", "mom")  # kept
    _link(c, "adult", "mom")  # protection lifted (or never on)
    _link(c, "kid", "teen")  # a protected guardian
    _link(c, "kid", "kid")  # one's own guardian
    apply_through(c, _VERSION)
    assert _links(c) == [("kid", "mom")]


@pytest.mark.parametrize(
    ("minor", "guardian"),
    [("adult", "mom"), ("kid", "teen"), ("kid", "kid"), ("ghost", "mom")],
)
def test_a_link_that_breaks_the_rule_is_refused(tmp_path, minor, guardian):
    c = _fresh(tmp_path)
    apply_through(c, _VERSION)
    _household(c)
    with pytest.raises(sqlite3.IntegrityError):
        _link(c, minor, guardian)
    # ``INSERT OR IGNORE`` (the repo's) is refused too, not skipped.
    with pytest.raises(sqlite3.IntegrityError):
        c.execute(
            "INSERT OR IGNORE INTO cp_guardians(minor_user_id, guardian_user_id,"
            " granted_by) VALUES(?, ?, 'admin')",
            (minor, guardian),
        )
    assert _links(c) == []


def test_a_link_cannot_be_moved_onto_an_unprotected_account(tmp_path):
    c = _fresh(tmp_path)
    apply_through(c, _VERSION)
    _household(c)
    _link(c, "kid", "mom")
    with pytest.raises(sqlite3.IntegrityError):
        c.execute("UPDATE cp_guardians SET minor_user_id='adult'")
    with pytest.raises(sqlite3.IntegrityError):
        c.execute("UPDATE cp_guardians SET guardian_user_id='teen'")
    assert _links(c) == [("kid", "mom")]


def test_lifting_protection_drops_the_accounts_guardians(tmp_path):
    c = _fresh(tmp_path)
    apply_through(c, _VERSION)
    _household(c)
    _link(c, "kid", "mom")
    _link(c, "kid", "adult")
    _link(c, "teen", "mom")
    c.execute("UPDATE users SET child_protection_enabled=0 WHERE user_id='kid'")
    assert _links(c) == [("teen", "mom")]
    # Protecting it again brings nobody back.
    c.execute("UPDATE users SET child_protection_enabled=1 WHERE user_id='kid'")
    assert _links(c) == [("teen", "mom")]


def test_protecting_a_guardian_drops_their_guardianships(tmp_path):
    c = _fresh(tmp_path)
    apply_through(c, _VERSION)
    _household(c)
    _link(c, "kid", "mom")
    _link(c, "teen", "mom")
    _link(c, "kid", "adult")
    c.execute("UPDATE users SET child_protection_enabled=1 WHERE user_id='mom'")
    assert _links(c) == [("kid", "adult")]


def test_an_update_that_keeps_the_flag_keeps_every_link(tmp_path):
    """The user upsert rewrites every column, the flag included: only a
    real change of the flag ends a link."""
    c = _fresh(tmp_path)
    apply_through(c, _VERSION)
    _household(c)
    _link(c, "kid", "mom")
    c.execute(
        "UPDATE users SET display_name='Kid', child_protection_enabled=1"
        " WHERE user_id='kid'"
    )
    c.execute(
        "UPDATE users SET display_name='Mom', child_protection_enabled=0"
        " WHERE user_id='mom'"
    )
    assert _links(c) == [("kid", "mom")]


def test_before_0165_a_link_to_an_adult_was_stored(tmp_path):
    """The bug, pinned on the previous schema."""
    c = _fresh(tmp_path)
    apply_through(c, _VERSION - 1)
    _household(c)
    _link(c, "adult", "mom")
    _link(c, "kid", "mom")
    c.execute("UPDATE users SET child_protection_enabled=0 WHERE user_id='kid'")
    # Lifting protection kept the kid's guardian too.
    assert _links(c) == [("adult", "mom"), ("kid", "mom")]


def _block(c, minor: str, blocked: str) -> None:
    c.execute(
        "INSERT INTO cp_minor_blocks(minor_user_id, blocked_user_id, blocked_by)"
        " VALUES(?, ?, 'mom')",
        (minor, blocked),
    )


def _blocks(c) -> list[tuple[str, str]]:
    return [
        (r[0], r[1])
        for r in c.execute(
            "SELECT minor_user_id, blocked_user_id FROM cp_minor_blocks ORDER BY 1, 2"
        )
    ]


def test_repair_drops_blocks_of_an_unprotected_account(tmp_path):
    c = _fresh(tmp_path)
    apply_through(c, _VERSION - 1)
    _household(c)
    _block(c, "kid", "x")
    _block(c, "adult", "x")
    apply_through(c, _VERSION)
    assert _blocks(c) == [("kid", "x")]


def test_a_block_needs_a_protected_account(tmp_path):
    c = _fresh(tmp_path)
    apply_through(c, _VERSION)
    _household(c)
    with pytest.raises(sqlite3.IntegrityError):
        _block(c, "adult", "x")
    assert _blocks(c) == []


def test_lifting_protection_drops_the_accounts_blocks(tmp_path):
    c = _fresh(tmp_path)
    apply_through(c, _VERSION)
    _household(c)
    _block(c, "kid", "x")
    _block(c, "teen", "x")
    c.execute("UPDATE users SET child_protection_enabled=0 WHERE user_id='kid'")
    c.execute("UPDATE users SET child_protection_enabled=1 WHERE user_id='kid'")
    assert _blocks(c) == [("teen", "x")]
