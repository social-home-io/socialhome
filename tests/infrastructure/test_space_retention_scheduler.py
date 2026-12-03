"""Tests for SpaceRetentionScheduler (§27181, §47092)."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta

import pytest

from socialhome.config import Config
from socialhome.db.database import AsyncDatabase
from socialhome.domain.events import SpacePostCreated
from socialhome.domain.post import Post, PostType
from socialhome.federation.owner_bound_id import SPACE_POST_KIND, mint_owner_bound_id
from socialhome.infrastructure import space_retention_scheduler as retention_mod
from socialhome.infrastructure.event_bus import EventBus
from socialhome.infrastructure.space_retention_scheduler import (
    MEMBER_PURGE_GRACE,
    SpaceRetentionScheduler,
)
from socialhome.repositories.conversation_repo import SqliteConversationRepo
from socialhome.repositories.gallery_repo import SqliteGalleryRepo
from socialhome.repositories.media_reference_repo import SqliteMediaReferenceRepo
from socialhome.repositories.search_repo import SqliteSearchRepo
from socialhome.repositories.space_post_repo import SqliteSpacePostRepo
from socialhome.repositories.space_repo import SqliteSpaceRepo
from socialhome.services.gallery_service import GalleryService
from socialhome.services.search_service import SearchService
from socialhome.services.system_album_bridge import SystemAlbumBridge


def _bound(space_id: str) -> str:
    return mint_owner_bound_id(
        SPACE_POST_KIND, space_id=space_id, owner_user_id="u-author"
    )


def _sched(db, **kw) -> SpaceRetentionScheduler:
    return SpaceRetentionScheduler(
        own_instance_id="iid",
        space_repo=SqliteSpaceRepo(db),
        space_post_repo=SqliteSpacePostRepo(db),
        **kw,
    )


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
    sched = _sched(db)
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
    sched = _sched(db)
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
    sched = _sched(db)
    n = await sched._prune_once()
    assert n == 0


async def test_scheduler_lifecycle_safe(env):
    db = env
    s = _sched(db, interval_seconds=10.0)
    await s.start()
    await s.start()  # idempotent
    await s.stop()


async def test_scheduler_loop_ticks(env):
    db = env
    s = _sched(db, interval_seconds=0.05)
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
    n = await _sched(db)._prune_once()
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
    n = await _sched(db)._prune_once()
    assert n == 1
    rows = {
        r["id"]: r["deleted"]
        for r in await db.fetchall("SELECT id, deleted FROM space_posts")
    }
    assert rows == {"old-text": 1, "old-poll": 0}


async def test_a_member_household_removes_its_own_expired_copy(env):
    """Owner decision 2026-12-02: every household that holds the space
    enforces its retention on its own copy, by the same horizon and
    exemptions. A household that is not the owner removes the expired post
    outright (no tombstone that could travel); the owner keeps one."""
    db = env
    await db.enqueue(
        "INSERT INTO spaces(id, name, owner_instance_id, owner_username, "
        "identity_public_key, retention_days, retention_exempt_json) "
        "VALUES('sp-mirror', 't', 'other-iid', 'u', ?, 7, '[\"poll\"]')",
        ("bb" * 32,),
    )
    old = (datetime.now(UTC) - timedelta(days=10)).strftime("%Y-%m-%d %H:%M:%S")
    fresh = (datetime.now(UTC) - timedelta(days=1)).strftime("%Y-%m-%d %H:%M:%S")
    bound = _bound("sp-mirror")
    for pid, type_, created in (
        (bound, "text", old),
        ("mirror-old-legacy", "text", old),
        ("mirror-old-poll", "poll", old),
        ("mirror-fresh", "text", fresh),
    ):
        await db.enqueue(
            "INSERT INTO space_posts(id, space_id, author, type, content,"
            " created_at) VALUES(?, 'sp-mirror', 'u-author', ?, 'hi', ?)",
            (pid, type_, created),
        )
    await _seed_post(db, "hosted-old", days_old=10)
    n = await _sched(db)._prune_once()
    assert n == 2
    rows = {
        r["id"]: r["deleted"]
        for r in await db.fetchall("SELECT id, deleted FROM space_posts")
    }
    assert bound not in rows
    # A legacy id stays as it was: the owner's tombstone settles it later
    # (a member stores no tombstone stub for a legacy id it does not hold).
    assert rows == {
        "mirror-old-legacy": 0,
        "mirror-old-poll": 0,
        "mirror-fresh": 0,
        "hosted-old": 1,
    }


async def test_zero_retention_days_keeps_everything(env):
    """``retention_days`` <= 0 means keep forever, as the sync window reads
    it — never "everything is expired"."""
    db = env
    await db.enqueue("UPDATE spaces SET retention_days=0 WHERE id='sp-1'")
    await _seed_post(db, "old", days_old=10)
    assert await _sched(db)._prune_once() == 0


def _chat_scheduler(db, pruned: list[str]) -> SpaceRetentionScheduler:
    async def _on_pruned(ids: list[str]) -> None:
        pruned.extend(ids)

    return _sched(
        db,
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
    assert await _sched(db)._prune_once() == 0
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


class _RecordingBus(EventBus):
    """An event bus that records every publish — the only way anything
    reaches the wire (outbound federation, channel, GFS relay all listen
    on it)."""

    def __init__(self) -> None:
        super().__init__()
        self.published: list[object] = []

    async def publish(self, event) -> None:  # type: ignore[override]
        self.published.append(event)
        await super().publish(event)


@pytest.mark.parametrize("owner", ["iid", "other-iid"], ids=["host", "member"])
async def test_an_expired_picture_post_leaves_album_and_search_and_sends_nothing(
    env, tmp_dir, owner
):
    """On the host and on a member alike, an expired picture post drops its
    Posts-album copy (so its file is freed) and its search entry — and the
    prune publishes nothing: no PostDeleted, so no SPACE_POST_DELETED, no
    channel removal and no GFS relay can follow from it."""
    db = env
    await db.enqueue("UPDATE spaces SET owner_instance_id=? WHERE id='sp-1'", (owner,))
    media = tmp_dir / "media"
    media.mkdir()
    (media / "pic.webp").write_bytes(b"x")
    bus = _RecordingBus()
    cfg = Config(
        data_dir=str(tmp_dir),
        db_path=str(tmp_dir / "t.db"),
        media_path=str(media),
        mode="standalone",
    )
    refs = SqliteMediaReferenceRepo(db)
    gallery = GalleryService(
        SqliteGalleryRepo(db), SqliteSpaceRepo(db), bus, cfg, media_refs=refs
    )
    search = SearchService(bus, SqliteSearchRepo(db))
    search.wire()
    SystemAlbumBridge(gallery, bus).wire()
    old = datetime.now(UTC) - timedelta(days=10)
    pid = _bound("sp-1")
    await db.enqueue(
        "INSERT INTO space_posts(id, space_id, author, type, content, created_at,"
        " image_urls_json) VALUES(?, 'sp-1', 'u-author', 'image', 'sunset',"
        " ?, '[\"api/media/pic.webp\"]')",
        (pid, old.strftime("%Y-%m-%d %H:%M:%S")),
    )
    post = Post(
        id=pid,
        author="u-author",
        type=PostType.IMAGE,
        content="sunset",
        created_at=old,
        image_urls=("api/media/pic.webp",),
    )
    # The post arrived here as any post does: Posts album + search entry.
    await bus.publish(SpacePostCreated(post=post, space_id="sp-1"))
    assert await gallery._repo.list_items_by_source_post(pid)
    assert await search.search("sunset")
    bus.published.clear()

    sched = _sched(
        db,
        media_dir=media,
        media_refs=refs,
        unmirror_post=gallery.unmirror_post,
        on_posts_pruned=search.remove_space_posts,
    )
    assert await sched._prune_once() == 1

    assert bus.published == []
    assert await gallery._repo.list_items_by_source_post(pid) == []
    assert await search.search("sunset") == []
    assert not (media / "pic.webp").exists()
    row = await db.fetchone("SELECT deleted FROM space_posts WHERE id=?", (pid,))
    if owner == "iid":
        assert row["deleted"] == 1  # the owner keeps its tombstone
    else:
        assert row is None  # removed: nothing left that could travel


async def test_a_failing_album_or_search_cleanup_does_not_stop_the_prune(env):
    """The posts are already expired: a cleanup hook that fails is logged
    and the rest of the pass goes on."""
    db = env
    await _seed_post(db, "old-1", days_old=10)
    await _seed_post(db, "old-2", days_old=11)
    unmirrored: list[str] = []

    async def _unmirror(post_id: str) -> None:
        unmirrored.append(post_id)
        raise RuntimeError("gallery down")

    async def _search(_ids: list[str]) -> None:
        raise RuntimeError("search down")

    sched = _sched(db, unmirror_post=_unmirror, on_posts_pruned=_search)
    assert await sched._prune_once() == 2
    # Before the tombstone and again after it (idempotent).
    assert sorted(unmirrored) == ["old-1", "old-1", "old-2", "old-2"]
    rows = await db.fetchall("SELECT deleted FROM space_posts")
    assert [r["deleted"] for r in rows] == [1, 1]


async def test_a_huge_retention_neither_overflows_nor_stops_the_pass(env):
    """``retention_days`` far past what ``timedelta`` can subtract reads as
    the 100-year cap: that space keeps its posts, every other space and the
    chats are still pruned."""
    db = env
    pruned: list[str] = []
    await db.enqueue(
        "INSERT INTO spaces(id, name, owner_instance_id, owner_username, "
        "identity_public_key, retention_days, retention_exempt_json) "
        "VALUES('sp-huge', 't', 'other-iid', 'u', ?, 1000000000, '[]')",
        ("dd" * 32,),
    )
    await _seed_chat(db, "sp-huge", "chat-h", [("h-old", 400)])
    await _seed_post(db, "old", days_old=10)
    await _seed_chat(db, "sp-1", "chat-1", [("c-old", 10)])
    n = await _chat_scheduler(db, pruned)._prune_once()
    assert n == 2  # sp-1's post + its chat message
    assert pruned == ["c-old"]
    assert (await _chat_rows(db))["h-old"] == (0, "hi")


async def test_one_failing_space_does_not_stop_the_others(env):
    db = env
    await db.enqueue(
        "INSERT INTO spaces(id, name, owner_instance_id, owner_username, "
        "identity_public_key, retention_days, retention_exempt_json) "
        "VALUES('sp-0', 't', 'iid', 'u', ?, 7, '[]')",
        ("ee" * 32,),
    )
    await _seed_post(db, "old", days_old=10)
    posts = SqliteSpacePostRepo(db)
    real = posts.expire_posts

    async def _expire(space_id, **kw):
        if space_id == "sp-0":
            raise RuntimeError("bad row")
        return await real(space_id, **kw)

    posts.expire_posts = _expire  # type: ignore[method-assign]
    sched = SpaceRetentionScheduler(
        own_instance_id="iid", space_repo=SqliteSpaceRepo(db), space_post_repo=posts
    )
    assert await sched._prune_once() == 1


async def test_a_member_waits_out_the_grace_so_the_owners_tombstone_lands_first(env):
    """A member removes its copy only :data:`MEMBER_PURGE_GRACE` past the
    horizon: until then the owner's tombstone normally settles the post,
    and its copy agrees with the owner's sync pages."""
    db = env
    await db.enqueue(
        "INSERT INTO spaces(id, name, owner_instance_id, owner_username, "
        "identity_public_key, retention_days, retention_exempt_json) "
        "VALUES('sp-mirror', 't', 'other-iid', 'u', ?, 7, '[]')",
        ("bb" * 32,),
    )
    inside, past = (
        _bound("sp-mirror"),
        mint_owner_bound_id(
            SPACE_POST_KIND, space_id="sp-mirror", owner_user_id="u-other"
        ),
    )
    for pid, author, days in ((inside, "u-author", 8), (past, "u-other", 10)):
        created = (datetime.now(UTC) - timedelta(days=days)).strftime(
            "%Y-%m-%d %H:%M:%S"
        )
        await db.enqueue(
            "INSERT INTO space_posts(id, space_id, author, type, content,"
            " created_at) VALUES(?, 'sp-mirror', ?, 'text', 'hi', ?)",
            (pid, author, created),
        )
    assert MEMBER_PURGE_GRACE == timedelta(days=2)
    assert await _sched(db)._prune_once() == 1
    ids = {r["id"] for r in await db.fetchall("SELECT id FROM space_posts")}
    assert ids == {inside}


async def test_a_member_cleans_album_and_search_before_it_removes_the_row(env):
    """Album copy and search entry go first (both idempotent): a pass cut
    short leaves the post for the next pass to find, never an album copy or
    search entry with no post left to find it by."""
    db = env
    await db.enqueue(
        "INSERT INTO spaces(id, name, owner_instance_id, owner_username, "
        "identity_public_key, retention_days, retention_exempt_json) "
        "VALUES('sp-mirror', 't', 'other-iid', 'u', ?, 7, '[]')",
        ("bb" * 32,),
    )
    pid = _bound("sp-mirror")
    created = (datetime.now(UTC) - timedelta(days=10)).strftime("%Y-%m-%d %H:%M:%S")
    await db.enqueue(
        "INSERT INTO space_posts(id, space_id, author, type, content, created_at)"
        " VALUES(?, 'sp-mirror', 'u-author', 'text', 'hi', ?)",
        (pid, created),
    )
    seen: list[tuple[str, bool]] = []

    async def _held() -> bool:
        return bool(await db.fetchall("SELECT 1 FROM space_posts WHERE id=?", (pid,)))

    async def _unmirror(post_id: str) -> None:
        seen.append(("album", await _held()))
        raise RuntimeError("crash mid-pass")

    async def _search(ids: list[str]) -> None:
        seen.append(("search", await _held()))

    sched = _sched(db, unmirror_post=_unmirror, on_posts_pruned=_search)
    assert await sched._prune_once() == 1
    assert seen == [("album", True), ("search", True)]


async def test_the_owner_cleans_album_and_search_before_it_tombstones(env):
    """On the owner too, album copy and search entry go first while the post
    is still live — a later pass skips tombstones, so cleanup after the
    tombstone would be lost to a crash in between."""
    db = env
    await _seed_post(db, "p-old", days_old=10)
    seen: list[tuple[str, int]] = []

    async def _deleted() -> int:
        row = await db.fetchone("SELECT deleted FROM space_posts WHERE id='p-old'")
        return row["deleted"]

    async def _unmirror(post_id: str) -> None:
        seen.append(("album", await _deleted()))

    async def _search(ids: list[str]) -> None:
        if ids:
            seen.append(("search", await _deleted()))

    sched = _sched(db, unmirror_post=_unmirror, on_posts_pruned=_search)
    assert await sched._prune_once() == 1
    # First while the post is live; the idempotent repeat after the
    # tombstone catches one re-mirrored in between.
    assert seen == [("album", 0), ("search", 0), ("album", 1), ("search", 1)]
    assert await _deleted() == 1


async def test_a_failing_purge_batch_still_frees_the_files_of_earlier_ones(
    env, monkeypatch
):
    """A member purges one batch per transaction, cleaning it just before and
    freeing its files right after it commits — a later batch that fails cannot leave
    an earlier batch's files behind with no row to find them by."""
    db = env
    await db.enqueue(
        "INSERT INTO spaces(id, name, owner_instance_id, owner_username, "
        "identity_public_key, retention_days, retention_exempt_json) "
        "VALUES('sp-mirror', 't', 'other-iid', 'u', ?, 7, '[]')",
        ("bb" * 32,),
    )
    created = (datetime.now(UTC) - timedelta(days=10)).strftime("%Y-%m-%d %H:%M:%S")
    ids = [_bound("sp-mirror") for _ in range(2)]
    assert len(set(ids)) == 2
    for pid in ids:
        await db.enqueue(
            "INSERT INTO space_posts(id, space_id, author, type, content, created_at)"
            " VALUES(?, 'sp-mirror', 'u-author', 'text', 'hi', ?)",
            (pid, created),
        )
    monkeypatch.setattr(retention_mod, "PURGE_BATCH", 1)
    freed: list[str] = []

    async def _unlink(media_dir, refs, space_id, kind, post) -> None:
        freed.append(post.id)

    monkeypatch.setattr(retention_mod, "unlink_space_item_media", _unlink)
    forgotten: list[str] = []

    async def _unmirror(post_id: str) -> None:
        forgotten.append(post_id)

    sched = _sched(db, unmirror_post=_unmirror)
    real = sched._posts.purge_posts
    calls = 0

    async def _purge(*a, **kw):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise RuntimeError("disk full")
        return await real(*a, **kw)

    monkeypatch.setattr(sched._posts, "purge_posts", _purge)
    await sched._prune_once()  # the failing space is logged, not raised
    left = {r["id"] for r in await db.fetchall("SELECT id FROM space_posts")}
    assert len(left) == 1
    assert freed == [p for p in ids if p not in left]
    # Each batch is cleaned just before it goes: the failed one was cleaned
    # (idempotent) but stays live and listed for the next pass.
    assert forgotten == ids


async def test_the_owner_cleans_a_post_that_expires_after_its_list(env, monkeypatch):
    """A post tombstoned by the owner's expire but missed by its list (or
    re-mirrored in between) still loses its album copy and search entry."""
    db = env
    mirrored: list[str] = []

    async def _unmirror(post_id: str) -> None:
        mirrored.append(post_id)

    sched = _sched(db, unmirror_post=_unmirror)

    async def _list_none(*a, **kw):
        return []

    monkeypatch.setattr(sched._posts, "list_expired_posts", _list_none)
    await _seed_post(db, "p-late", days_old=10)
    assert await sched._prune_once() == 1
    assert mirrored == ["p-late"]
