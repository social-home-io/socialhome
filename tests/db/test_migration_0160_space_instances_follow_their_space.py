"""Migration 0160 — ``space_instances`` rows of a space that is gone are
dropped, and from then on a deleted space takes its rows along."""

from __future__ import annotations

import sqlite3

import pytest

from tests.migration_chain import apply_through

_VERSION = 160


@pytest.fixture
def db(tmp_path):
    c = sqlite3.connect(tmp_path / "t.db", isolation_level=None)
    c.execute(
        "CREATE TABLE IF NOT EXISTS schema_version ("
        " version INTEGER PRIMARY KEY, description TEXT,"
        " applied_at TEXT NOT NULL DEFAULT (datetime('now')))"
    )
    apply_through(c, _VERSION - 1)
    for space_id in ("s-live", "s-other"):
        c.execute(
            "INSERT INTO spaces(id, name, owner_instance_id, owner_username,"
            " identity_public_key) VALUES(?, 'S', 'i', 'o', 'aa')",
            (space_id,),
        )
    for space_id, household in (
        ("s-live", "h1"),
        ("s-other", "h1"),
        ("s-other", "h2"),
        ("s-gone", "h1"),
        ("s-gone", "h3"),
    ):
        c.execute(
            "INSERT INTO space_instances(space_id, instance_id) VALUES(?, ?)",
            (space_id, household),
        )
    yield c
    c.close()


def _rows(db) -> list[tuple[str, str]]:
    return sorted(db.execute("SELECT space_id, instance_id FROM space_instances"))


def test_rows_of_a_space_that_is_gone_are_dropped(db):
    apply_through(db, _VERSION)
    assert _rows(db) == [("s-live", "h1"), ("s-other", "h1"), ("s-other", "h2")]


def test_a_deleted_space_takes_its_rows_along(db):
    apply_through(db, _VERSION)
    db.execute("DELETE FROM spaces WHERE id='s-other'")
    assert _rows(db) == [("s-live", "h1")]
