"""Tests for socialhome.repositories.peer_user_visibility_repo."""

from __future__ import annotations

import pytest

from socialhome.repositories.cp_repo import SqliteCpRepo
from socialhome.repositories.peer_user_visibility_repo import (
    SqlitePeerUserVisibilityRepo,
)


@pytest.fixture
async def repo(tmp_dir):
    from socialhome.db.database import AsyncDatabase

    db = AsyncDatabase(tmp_dir / "test.db", batch_timeout_ms=10)
    await db.startup()
    # The FK targets (``remote_instances`` / ``users``) need stub rows
    # so the inserts succeed under PRAGMA foreign_keys=ON.
    await db.enqueue(
        "INSERT INTO remote_instances(id, display_name, remote_identity_pk, "
        "key_self_to_remote, key_remote_to_self, remote_inbox_url, "
        "local_inbox_id, status) "
        "VALUES('peer-1','Peer One','aa','enc','enc','https://p1','wh-1','confirmed')",
    )
    await db.enqueue(
        "INSERT INTO users(username, user_id, display_name, is_admin) "
        "VALUES('alice','uid-alice','Alice',1)",
    )
    await db.enqueue(
        "INSERT INTO users(username, user_id, display_name, is_admin) "
        "VALUES('lily','uid-lily','Lily',0)",
    )
    yield SqlitePeerUserVisibilityRepo(db)
    await db.shutdown()


async def _visible(repo, instance_id: str, user_id: str) -> bool:
    return user_id not in await repo.hidden_user_ids_for_peer(instance_id)


async def test_adults_are_visible_when_no_row(repo):
    assert await _visible(repo, "peer-1", "uid-alice") is True
    assert await _visible(repo, "peer-1", "uid-lily") is True


async def test_set_visibility_then_reads_back(repo):
    await repo.set_visibility(
        instance_id="peer-1",
        user_id="uid-lily",
        visible=False,
        set_by="uid-alice",
    )
    assert await _visible(repo, "peer-1", "uid-lily") is False
    # Other users / peers stay default-visible.
    assert await _visible(repo, "peer-1", "uid-alice") is True
    assert await _visible(repo, "other-peer", "uid-lily") is True


async def test_set_visibility_upserts_in_place(repo):
    await repo.set_visibility(
        instance_id="peer-1",
        user_id="uid-lily",
        visible=False,
        set_by=None,
    )
    await repo.set_visibility(
        instance_id="peer-1",
        user_id="uid-lily",
        visible=True,
        set_by="uid-alice",
    )
    assert await _visible(repo, "peer-1", "uid-lily") is True
    rows = await repo.list_for_peer("peer-1")
    # One row, flipped — not two.
    matching = [r for r in rows if r.user_id == "uid-lily"]
    assert len(matching) == 1
    assert matching[0].visible is True
    assert matching[0].set_by == "uid-alice"


async def test_hidden_user_ids_for_peer_returns_only_hidden(repo):
    await repo.set_visibility(
        instance_id="peer-1",
        user_id="uid-lily",
        visible=False,
        set_by=None,
    )
    # Explicit-allow row should NOT show up in the hidden set.
    await repo.set_visibility(
        instance_id="peer-1",
        user_id="uid-alice",
        visible=True,
        set_by=None,
    )
    hidden = await repo.hidden_user_ids_for_peer("peer-1")
    assert hidden == frozenset({"uid-lily"})


async def test_list_for_peer_returns_all_rows_for_that_peer(repo):
    await repo.set_visibility(
        instance_id="peer-1",
        user_id="uid-lily",
        visible=False,
        set_by=None,
    )
    await repo.set_visibility(
        instance_id="peer-1",
        user_id="uid-alice",
        visible=True,
        set_by=None,
    )
    rows = await repo.list_for_peer("peer-1")
    assert {r.user_id for r in rows} == {"uid-lily", "uid-alice"}


async def test_list_for_peer_empty_for_unknown_peer(repo):
    rows = await repo.list_for_peer("unknown-peer")
    assert rows == []


async def test_hidden_user_ids_for_peer_empty_when_no_rows(repo):
    assert await repo.hidden_user_ids_for_peer("peer-1") == frozenset()


async def test_a_protected_account_is_hidden_until_an_admin_allows_it(repo):
    """Owner 2026-12-02: no row hides a protected account (an adult stays
    visible); an explicit allow shows it, an explicit hide hides it."""
    await repo._db.enqueue(
        "UPDATE users SET child_protection_enabled=1 WHERE user_id='uid-lily'"
    )
    assert await _visible(repo, "peer-1", "uid-lily") is False
    assert await _visible(repo, "peer-1", "uid-alice") is True
    assert await _visible(repo, "peer-1", "uid-nobody") is True
    assert await repo.hidden_user_ids_for_peer("peer-1") == {"uid-lily"}
    await repo.set_visibility(
        instance_id="peer-1", user_id="uid-lily", visible=True, set_by="uid-alice"
    )
    assert await _visible(repo, "peer-1", "uid-lily") is True
    assert await repo.hidden_user_ids_for_peer("peer-1") == frozenset()
    await repo.set_visibility(
        instance_id="peer-1", user_id="uid-lily", visible=False, set_by="uid-alice"
    )
    assert await _visible(repo, "peer-1", "uid-lily") is False
    assert await repo.hidden_user_ids_for_peer("peer-1") == {"uid-lily"}


@pytest.mark.parametrize("protected", [False, True])
@pytest.mark.parametrize("row", [None, True, False])
async def test_the_dm_rule_reads_the_switch_as_every_outbound_gate(
    repo, protected, row
):
    """Parity (review B4): the DM rule's SQL twin
    (``SqliteCpRepo.get_remote_instance_status``) gives the same verdict as
    the outbound gates' ``hidden_user_ids_for_peer`` — adult / protected ×
    no row / allowed / hidden."""
    db = repo._db
    await db.enqueue(
        "UPDATE users SET child_protection_enabled=? WHERE user_id='uid-lily'",
        (1 if protected else 0,),
    )
    if row is not None:
        await repo.set_visibility(
            instance_id="peer-1", user_id="uid-lily", visible=row, set_by=None
        )
    status = await SqliteCpRepo(db).get_remote_instance_status(
        "peer-1", user_id="uid-lily"
    )
    assert status is not None
    expected = row if row is not None else not protected
    assert status["visible"] is expected
    assert await _visible(repo, "peer-1", "uid-lily") is expected
