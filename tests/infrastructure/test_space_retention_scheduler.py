"""Tests for SpaceRetentionScheduler (§27181, §47092)."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta

import pytest

from socialhome.db.database import AsyncDatabase
from socialhome.infrastructure.space_retention_scheduler import (
    SpaceRetentionScheduler,
)
from socialhome.repositories.conversation_repo import SqliteConversationRepo
from socialhome.repositories.media_reference_repo import SqliteMediaReferenceRepo
from socialhome.repositories.space_post_repo import SqliteSpacePostRepo


def _sched(db, **kw) -> SpaceRetentionScheduler:
    return SpaceRetentionScheduler(db, space_post_repo=SqliteSpacePostRepo(db), **kw)


@pytest.fixture
async def env(tmp_dir):
    db = AsyncDatabase(tmp_dir / "t.db", batch_timeout_ms=10)
    await db.startup()
    # Seed a space with 7-day retention.
    await db.enqueue(
        "INSERT INTO spaces(id, name, owner_instance_id, owner_username, "
        "identity_public_key, retention_days, retention_exempt_json) "
        "VALUES('sp-1', 't', 'iid', 'u', ?, 7, '[]')",
        ("aa" * 32,),
    )
    yield db
    await db.shutdown()


async def _seed_post(db, post_id, *, days_old, type_="text"):
    from datetime import datetime, timedelta

    created = (datetime.now(UTC) - timedelta(days=days_old)).strftime(
        "%Y-%m-%d %H:%M:%S",
    )
    await db.enqueue(
        "INSERT INTO space_posts(id, space_id, author, type, content, created_at) "
        "VALUES(?, 'sp-1', 'u-author', ?, 'hi', ?)",
        (post_id, type_, created),
    )


async def test_prune_deletes_old_posts(env):
    """Posts older than retention_days get soft-deleted."""
    db = env
    await _seed_post(db, "old", days_old=10)
    await _seed_post(db, "fresh", days_old=1)
    sched = _sched(db, own_instance_id="iid")
    n = await sched._prune_once()
    assert n == 1
    rows = {
        r["id"]: r["deleted"]
        for r in await db.fetchall(
            "SELECT id, deleted FROM space_posts",
        )
    }
    assert rows == {"old": 1, "fresh": 0}


async def test_exempt_types_are_kept(env):
    """Posts whose type is in retention_exempt_json survive."""
    db = env
    await db.enqueue(
        "UPDATE spaces SET retention_exempt_json='[\"poll\"]' WHERE id='sp-1'",
    )
    await _seed_post(db, "old-poll", days_old=10, type_="poll")
    await _seed_post(db, "old-text", days_old=10, type_="text")
    sched = _sched(db, own_instance_id="iid")
    n = await sched._prune_once()
    assert n == 1
    rows = {
        r["id"]: r["deleted"]
        for r in await db.fetchall(
            "SELECT id, deleted FROM space_posts",
        )
    }
    assert rows == {"old-poll": 0, "old-text": 1}


async def test_no_retention_means_no_prune(env):
    """Spaces with retention_days IS NULL are skipped."""
    db = env
    await db.enqueue("UPDATE spaces SET retention_days=NULL WHERE id='sp-1'")
    await _seed_post(db, "old", days_old=10)
    sched = _sched(db, own_instance_id="iid")
    n = await sched._prune_once()
    assert n == 0


async def test_scheduler_lifecycle_safe(env):
    db = env
    s = _sched(db, own_instance_id="iid", interval_seconds=10.0)
    await s.start()
    await s.start()  # idempotent
    await s.stop()


async def test_scheduler_loop_ticks(env):
    db = env
    s = _sched(db, own_instance_id="iid", interval_seconds=0.05)
    await s.start()
    await asyncio.sleep(0.12)
    await s.stop()


async def _seed_iso_post(db, post_id, *, created_at):
    """Seed a post with the shape production actually writes: tz-aware ISO."""
    await db.enqueue(
        "INSERT INTO space_posts(id, space_id, author, type, content, created_at) "
        "VALUES(?, 'sp-1', 'u-author', 'text', 'hi', ?)",
        (post_id, created_at),
    )


async def test_prune_handles_tz_aware_created_at_on_the_boundary_day(env):
    """A post past retention is deleted even on the cutoff's own date.

    Regression: ``space_posts.created_at`` is always written as tz-aware
    ISO 8601 (``SpacePost.created_at`` → ``_iso_or_none``) while the sweep
    builds a naive ``"%Y-%m-%d %H:%M:%S"`` cutoff. Compared as raw TEXT,
    ``"T"`` (0x54) sorts above ``" "`` (0x20), so whenever the two dates
    tied the post read as "not old enough" and never expired.
    """
    db = env
    now = datetime.now(UTC)
    cutoff_day = (now - timedelta(days=7)).date().isoformat()
    await _seed_iso_post(db, "old", created_at=f"{cutoff_day}T00:00:00.000001+00:00")
    await _seed_iso_post(db, "fresh", created_at=now.isoformat())
    n = await _sched(db, own_instance_id="iid")._prune_once()
    assert n == 1
    rows = {
        r["id"]: r["deleted"]
        for r in await db.fetchall("SELECT id, deleted FROM space_posts")
    }
    assert rows == {"old": 1, "fresh": 0}


async def test_prune_boundary_day_respects_exempt_types(env):
    """The exempt-types branch normalises timestamps the same way."""
    db = env
    await db.enqueue(
        "UPDATE spaces SET retention_exempt_json='[\"poll\"]' WHERE id='sp-1'"
    )
    now = datetime.now(UTC)
    cutoff_day = (now - timedelta(days=7)).date().isoformat()
    stamp = f"{cutoff_day}T00:00:00.000001+00:00"
    await _seed_iso_post(db, "old-text", created_at=stamp)
    await db.enqueue(
        "INSERT INTO space_posts(id, space_id, author, type, content, created_at) "
        "VALUES('old-poll', 'sp-1', 'u-author', 'poll', 'hi', ?)",
        (stamp,),
    )
    n = await _sched(db, own_instance_id="iid")._prune_once()
    assert n == 1
    rows = {
        r["id"]: r["deleted"]
        for r in await db.fetchall("SELECT id, deleted FROM space_posts")
    }
    assert rows == {"old-text": 1, "old-poll": 0}


async def test_mirrored_space_is_never_pruned_here(env):
    """Retention settings federate so a member household's copy shows the
    host's real values, but the host alone enforces them. A space hosted on
    another household is skipped, so a mirror never deletes posts on its own."""
    db = env
    await db.enqueue(
        "INSERT INTO spaces(id, name, owner_instance_id, owner_username, "
        "identity_public_key, retention_days, retention_exempt_json) "
        "VALUES('sp-mirror', 't', 'other-iid', 'u', ?, 7, '[]')",
        ("bb" * 32,),
    )
    old = (datetime.now(UTC) - timedelta(days=10)).strftime("%Y-%m-%d %H:%M:%S")
    await db.enqueue(
        "INSERT INTO space_posts(id, space_id, author, type, content, created_at) "
        "VALUES('mirror-old', 'sp-mirror', 'u-author', 'text', 'hi', ?)",
        (old,),
    )
    await _seed_post(db, "hosted-old", days_old=10)
    n = await _sched(db, own_instance_id="iid")._prune_once()
    assert n == 1
    rows = {
        r["id"]: r["deleted"]
        for r in await db.fetchall("SELECT id, deleted FROM space_posts")
    }
    assert rows == {"mirror-old": 0, "hosted-old": 1}


def _chat_scheduler(db, pruned: list[str]) -> SpaceRetentionScheduler:
    async def _on_pruned(ids: list[str]) -> None:
        pruned.extend(ids)

    return _sched(
        db,
        own_instance_id="iid",
        conversation_repo=SqliteConversationRepo(db),
        on_chat_pruned=_on_pruned,
    )


async def _seed_chat(db, space_id, conv_id, msgs):
    await db.enqueue(
        "INSERT INTO conversations(id, type, system_scope, space_id)"
        " VALUES(?, 'group_dm', 'space', ?)",
        (conv_id, space_id),
    )
    for msg_id, days_old in msgs:
        created = (datetime.now(UTC) - timedelta(days=days_old)).isoformat()
        await db.enqueue(
            "INSERT INTO conversation_messages(id, conversation_id, sender_user_id,"
            " content, created_at) VALUES(?, ?, 'u-author', 'hi', ?)",
            (msg_id, conv_id, created),
        )


async def _chat_rows(db) -> dict[str, tuple[int, str]]:
    return {
        r["id"]: (r["deleted"], r["content"])
        for r in await db.fetchall(
            "SELECT id, deleted, content FROM conversation_messages"
        )
    }


async def test_space_chat_messages_past_retention_are_soft_deleted(env):
    """The space chat (v_55) follows the space's retention: old messages are
    cleared (content gone, row kept), fresh ones stay."""
    db = env
    pruned: list[str] = []
    await _seed_chat(db, "sp-1", "chat-1", [("c-old", 10), ("c-new", 1)])
    n = await _chat_scheduler(db, pruned)._prune_once()
    assert n == 1
    assert await _chat_rows(db) == {"c-old": (1, ""), "c-new": (0, "hi")}
    # The search index is told which messages went.
    assert pruned == ["c-old"]


async def test_space_chat_is_pruned_on_a_member_household_too(env):
    """Each household keeps its own copy of a space's chat, so a mirrored
    space's chat is pruned here as well (unlike its posts)."""
    db = env
    pruned: list[str] = []
    await db.enqueue(
        "INSERT INTO spaces(id, name, owner_instance_id, owner_username, "
        "identity_public_key, retention_days, retention_exempt_json) "
        "VALUES('sp-mirror', 't', 'other-iid', 'u', ?, 7, '[]')",
        ("bb" * 32,),
    )
    await _seed_chat(db, "sp-mirror", "chat-m", [("m-old", 10)])
    n = await _chat_scheduler(db, pruned)._prune_once()
    assert n == 1
    assert await _chat_rows(db) == {"m-old": (1, "")}


async def test_space_chat_without_retention_and_dms_are_untouched(env):
    db = env
    pruned: list[str] = []
    await db.enqueue(
        "INSERT INTO spaces(id, name, owner_instance_id, owner_username, "
        "identity_public_key) VALUES('sp-keep', 't', 'iid', 'u', ?)",
        ("cc" * 32,),
    )
    await _seed_chat(db, "sp-keep", "chat-k", [("k-old", 400)])
    await db.enqueue("INSERT INTO conversations(id, type) VALUES('dm-1', 'dm')")
    old = (datetime.now(UTC) - timedelta(days=400)).isoformat()
    await db.enqueue(
        "INSERT INTO conversation_messages(id, conversation_id, sender_user_id,"
        " content, created_at) VALUES('dm-old', 'dm-1', 'u-author', 'hi', ?)",
        (old,),
    )
    n = await _chat_scheduler(db, pruned)._prune_once()
    assert n == 0
    assert await _chat_rows(db) == {"k-old": (0, "hi"), "dm-old": (0, "hi")}
    assert pruned == []


async def test_without_a_conversation_repo_no_chat_is_pruned(env):
    db = env
    await _seed_chat(db, "sp-1", "chat-1", [("c-old", 10)])
    assert await _sched(db, own_instance_id="iid")._prune_once() == 0
    assert await _chat_rows(db) == {"c-old": (0, "hi")}


async def test_an_expired_post_frees_its_pictures_and_descriptor_rows(env, tmp_dir):
    """A post the host's retention expires is deleted like any other: its
    content goes, and the files it showed — with their ``space_media_refs``
    rows — are freed at once, not at the next orphan sweep."""
    db = env
    media = tmp_dir / "media"
    media.mkdir()
    copy = "sg-" + "a1" * 20 + ".webp"
    for name in ("own.webp", copy, "fresh.webp"):
        (media / name).write_bytes(b"x")
    await _seed_post(db, "old", days_old=10)
    await _seed_post(db, "fresh", days_old=1)
    await db.enqueue(
        "UPDATE space_posts SET type='image', media_url='api/media/own.webp',"
        " image_urls_json=? WHERE id='old'",
        (f'["api/media/{copy}"]',),
    )
    await db.enqueue(
        "UPDATE space_posts SET type='image', media_url='api/media/fresh.webp'"
        " WHERE id='fresh'"
    )
    await db.enqueue(
        "INSERT INTO space_media_refs(local_name, filename, space_id, blob_id,"
        " suite, epoch, size, scope, addr_suite, item_id, origin) VALUES(?,"
        " 'f.webp', 'sp-1', ?, 'aesgcm-256-pad-det', 1, 10, 'space', 'sm1',"
        " 'old', 'o')",
        (copy, "c" * 64),
    )
    sched = _sched(
        db,
        own_instance_id="iid",
        media_dir=media,
        media_refs=SqliteMediaReferenceRepo(db),
    )
    assert await sched._prune_once() == 1
    row = await db.fetchone("SELECT deleted, content FROM space_posts WHERE id='old'")
    assert row["deleted"] == 1 and row["content"] is None
    assert not (media / "own.webp").exists()
    assert not (media / copy).exists()
    assert await db.fetchall("SELECT 1 FROM space_media_refs") == []
    assert (media / "fresh.webp").exists()
