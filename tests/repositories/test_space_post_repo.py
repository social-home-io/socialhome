"""Tests for SqliteSpacePostRepo — space feed posts, reactions, comments."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from socialhome.domain.link_preview import LinkPreview
from socialhome.domain.post import Comment, CommentType, FileMeta, Post, PostType
from socialhome.domain.space_item import stamp_to_db
from socialhome.repositories.space_post_repo import SqliteSpacePostRepo
from tests.repositories.sync_page_plans import query_plans, set_statistics


@pytest.fixture
async def env(tmp_dir):
    """Env with a space post repo and a seeded space + user."""
    from socialhome.crypto import derive_instance_id, generate_identity_keypair
    from socialhome.db.database import AsyncDatabase

    kp = generate_identity_keypair()
    iid = derive_instance_id(kp.public_key)
    db = AsyncDatabase(tmp_dir / "test.db", batch_timeout_ms=10)
    await db.startup()
    await db.enqueue(
        "INSERT INTO instance_identity(instance_id, identity_private_key,"
        " identity_public_key, routing_secret) VALUES(?,?,?,?)",
        (iid, kp.private_key.hex(), kp.public_key.hex(), "aa" * 32),
    )
    await db.enqueue(
        "INSERT INTO users(username, user_id, display_name) VALUES(?,?,?)",
        ("alice", "uid-alice", "Alice"),
    )
    await db.enqueue(
        "INSERT INTO spaces(id, name, owner_instance_id, owner_username, identity_public_key)"
        " VALUES(?,?,?,?,?)",
        ("sp-1", "TestSpace", "inst-x", "alice", "aabb" * 16),
    )

    class E:
        pass

    e = E()
    e.db = db
    e.repo = SqliteSpacePostRepo(db)
    e.space_id = "sp-1"
    yield e
    await db.shutdown()


def _post(post_id: str, author: str = "uid-alice") -> Post:
    return Post(
        id=post_id,
        author=author,
        type=PostType.TEXT,
        created_at=datetime.now(UTC),
        content="Hello space!",
    )


def _comment(comment_id: str, post_id: str, author: str = "uid-alice") -> Comment:
    return Comment(
        id=comment_id,
        post_id=post_id,
        author=author,
        type=CommentType.TEXT,
        created_at=datetime.now(UTC),
        content="Great post!",
    )


# ── Posts ─────────────────────────────────────────────────────────────────


async def test_save_and_get_post(env):
    """save persists a space post; get retrieves (space_id, post)."""
    post = _post("sp-p1")
    await env.repo.save(env.space_id, post)
    result = await env.repo.get("sp-p1")
    assert result is not None
    sid, fetched = result
    assert sid == env.space_id
    assert fetched.content == "Hello space!"


async def test_insert_event_card_once_per_linked_event(env):
    """``insert_event_card`` inserts only while no post links the event, in
    one statement — a second card for the same event is refused (False),
    concurrent callers included."""
    first = replace(_post("card-1"), type=PostType.EVENT, linked_event_id="ev-1")
    second = replace(_post("card-2"), type=PostType.EVENT, linked_event_id="ev-1")
    results = await asyncio.gather(
        env.repo.insert_event_card(env.space_id, first),
        env.repo.insert_event_card(env.space_id, second),
    )
    assert sorted(results) == [False, True]
    rows = await env.db.fetchall(
        "SELECT id FROM space_posts WHERE linked_event_id='ev-1'"
    )
    assert len(rows) == 1
    other = replace(_post("card-3"), type=PostType.EVENT, linked_event_id="ev-2")
    assert await env.repo.insert_event_card(env.space_id, other) is True
    got = await env.repo.get("card-3")
    assert got is not None and got[1].linked_event_id == "ev-2"


async def test_get_missing_post(env):
    """get returns None for an unknown post id."""
    assert await env.repo.get("nope") is None


async def test_list_feed_scoped_to_space(env):
    """list_feed returns only posts for the given space_id."""
    await env.repo.save(env.space_id, _post("sp-lf1"))
    await env.repo.save(env.space_id, _post("sp-lf2"))
    results = await env.repo.list_feed(env.space_id)
    assert len(results) == 2


async def test_list_feed_excludes_hidden_from_feed(env):
    """list_feed drops posts flagged hidden_from_feed (Bazaar/calendar
    anchor posts the author didn't announce) but still persists them."""
    from dataclasses import replace

    visible = _post("sp-vis")
    hidden = replace(_post("sp-hid"), hidden_from_feed=True)
    await env.repo.save(env.space_id, visible)
    await env.repo.save(env.space_id, hidden)
    feed_ids = {p.id for p in await env.repo.list_feed(env.space_id)}
    assert "sp-vis" in feed_ids
    assert "sp-hid" not in feed_ids
    # The hidden post still exists and round-trips its flag (the Bazaar
    # tab reads it by id regardless of feed visibility).
    got = await env.repo.get("sp-hid")
    assert got is not None
    assert got[1].hidden_from_feed is True


async def test_list_sync_page_ships_hidden_anchors_but_not_deleted_posts(env):
    """The §25.6 catch-up exporters enumerate through ``list_sync_page``.

    A bazaar listing or calendar event the author did not announce hangs
    on a ``hidden_from_feed`` anchor post; ``bazaar_listings.post_id``
    references it. ``list_feed`` rightly hides that anchor from readers,
    but a joiner that never receives it cannot store the listing — the
    INSERT fails its FK and the listing silently never arrives. So the
    sync query includes every non-deleted post, flag intact, and still
    skips soft-deleted rows (the provider never back-emits deletes).
    """
    from dataclasses import replace

    visible = _post("sp-sync-vis")
    hidden = replace(_post("sp-sync-anchor"), hidden_from_feed=True)
    gone = _post("sp-sync-gone")
    for p in (visible, hidden, gone):
        await env.repo.save(env.space_id, p)
    await env.repo.soft_delete("sp-sync-gone", space_id=env.space_id)

    page, cursor = await env.repo.list_sync_page(env.space_id)
    synced = {p.id: p for p in page}
    assert cursor is None
    assert set(synced) == {"sp-sync-vis", "sp-sync-anchor"}
    # The deleted post is the tombstone page — ids and author, no content.
    gone_page, _ = await env.repo.list_post_tombstones_page(env.space_id)
    assert [(t.id, t.author, t.type) for t in gone_page] == [
        ("sp-sync-gone", "uid-alice", "text")
    ]
    assert synced["sp-sync-anchor"].hidden_from_feed is True
    # And the feed contract is unchanged: the anchor stays out of it.
    assert "sp-sync-anchor" not in {
        p.id for p in await env.repo.list_feed(env.space_id)
    }


async def test_list_feed_excludes_deleted(env):
    """list_feed does not return soft-deleted posts."""
    post = _post("sp-del-1")
    await env.repo.save(env.space_id, post)
    await env.repo.soft_delete("sp-del-1", space_id=env.space_id)
    results = await env.repo.list_feed(env.space_id)
    assert not any(p.id == "sp-del-1" for p in results)


async def test_list_since_returns_strictly_newer_posts(env):
    """``list_since`` is exclusive on ``since`` and ASC-ordered by created_at."""
    older = Post(
        id="sp-old",
        author="uid-alice",
        type=PostType.TEXT,
        created_at=datetime(2026, 1, 1, tzinfo=UTC),
        content="old",
    )
    newer = Post(
        id="sp-new",
        author="uid-alice",
        type=PostType.TEXT,
        created_at=datetime(2026, 4, 1, 12, tzinfo=UTC),
        content="new",
    )
    await env.repo.save(env.space_id, older)
    await env.repo.save(env.space_id, newer)
    cutoff = datetime(2026, 4, 1, tzinfo=UTC).isoformat()
    results = await env.repo.list_since(env.space_id, cutoff)
    assert [p.id for p in results] == ["sp-new"]


async def test_list_since_excludes_deleted(env):
    """Soft-deleted posts are not replayed on resume."""
    post = _post("sp-deleted")
    await env.repo.save(env.space_id, post)
    await env.repo.soft_delete("sp-deleted", space_id=env.space_id)
    results = await env.repo.list_since(env.space_id, "2020-01-01T00:00:00+00:00")
    assert not any(p.id == "sp-deleted" for p in results)


async def test_list_since_respects_limit(env):
    """``limit`` caps the burst size to bound a single resume."""
    for i in range(5):
        await env.repo.save(env.space_id, _post(f"sp-l-{i}"))
    results = await env.repo.list_since(
        env.space_id,
        "2020-01-01T00:00:00+00:00",
        limit=2,
    )
    assert len(results) == 2


async def test_soft_delete_sets_moderated_flag(env):
    """soft_delete with moderated_by sets the moderated flag on the post."""
    post = _post("sp-mod-1")
    await env.repo.save(env.space_id, post)
    await env.repo.soft_delete(
        "sp-mod-1", space_id=env.space_id, moderated_by="uid-admin"
    )
    result = await env.repo.get("sp-mod-1")
    _, fetched = result
    assert fetched.deleted is True
    assert fetched.moderated is True


async def test_edit_post(env):
    """edit updates the post's content and sets edited_at."""
    post = _post("sp-edit-1")
    await env.repo.save(env.space_id, post)
    await env.repo.edit("sp-edit-1", "Updated content", space_id=env.space_id)
    _, fetched = await env.repo.get("sp-edit-1")
    assert fetched.content == "Updated content"
    assert fetched.edited_at is not None


# ── Reactions ─────────────────────────────────────────────────────────────


async def test_add_reaction(env):
    """add_reaction adds a user's reaction and returns updated post."""
    post = _post("sp-react-1")
    await env.repo.save(env.space_id, post)
    updated = await env.repo.add_reaction(
        "sp-react-1", "👍", "uid-alice", space_id=env.space_id
    )
    assert "👍" in updated.reactions
    assert "uid-alice" in updated.reactions["👍"]


async def test_remove_reaction(env):
    """remove_reaction removes a user's reaction from the post."""
    post = _post("sp-react-2")
    await env.repo.save(env.space_id, post)
    await env.repo.add_reaction("sp-react-2", "❤️", "uid-alice", space_id=env.space_id)
    updated = await env.repo.remove_reaction(
        "sp-react-2", "❤️", "uid-alice", space_id=env.space_id
    )
    assert "❤️" not in updated.reactions


async def test_add_reaction_concurrent(env):
    """Concurrent reaction adds are serialised correctly."""
    post = _post("sp-conc-1")
    await env.repo.save(env.space_id, post)
    # Run two additions concurrently
    await asyncio.gather(
        env.repo.add_reaction("sp-conc-1", "🎉", "uid-alice", space_id=env.space_id),
        env.repo.add_reaction("sp-conc-1", "🎉", "uid-bob", space_id=env.space_id),
    )
    _, fetched = await env.repo.get("sp-conc-1")
    assert len(fetched.reactions.get("🎉", frozenset())) == 2


# ── Comments ──────────────────────────────────────────────────────────────


async def test_add_and_list_comments(env):
    """add_comment persists a comment; list_comments retrieves it."""
    post = _post("sp-comm-1")
    await env.repo.save(env.space_id, post)
    comment = _comment("cmt-1", "sp-comm-1")
    await env.repo.add_comment(comment, space_id=env.space_id)
    comments = await env.repo.list_comments("sp-comm-1")
    assert len(comments) == 1
    assert comments[0].content == "Great post!"


async def test_get_comment(env):
    """get_comment retrieves a specific comment by id."""
    post = _post("sp-gc-1")
    await env.repo.save(env.space_id, post)
    comment = _comment("gcmt-1", "sp-gc-1")
    await env.repo.add_comment(comment, space_id=env.space_id)
    fetched = await env.repo.get_comment("gcmt-1")
    assert fetched is not None
    assert fetched.id == "gcmt-1"


async def test_soft_delete_comment(env):
    """soft_delete_comment marks the comment deleted."""
    post = _post("sp-dcom-1")
    await env.repo.save(env.space_id, post)
    comment = _comment("dcmt-1", "sp-dcom-1")
    await env.repo.add_comment(comment, space_id=env.space_id)
    await env.repo.soft_delete_comment("dcmt-1", space_id=env.space_id)
    fetched = await env.repo.get_comment("dcmt-1")
    assert fetched.deleted is True


async def test_list_comments_since_joins_through_post(env):
    """``list_comments_since`` filters by parent post's space_id (JOIN)."""
    # Post in our space.
    in_space = Post(
        id="sp-cs-1",
        author="uid-alice",
        type=PostType.TEXT,
        created_at=datetime(2026, 1, 1, tzinfo=UTC),
        content="x",
    )
    await env.repo.save(env.space_id, in_space)
    # Comment on the in-space post (created today).
    c = Comment(
        id="cmt-now",
        post_id="sp-cs-1",
        author="uid-alice",
        type=CommentType.TEXT,
        created_at=datetime.now(UTC),
        content="recent",
    )
    await env.repo.add_comment(c, space_id=env.space_id)
    # An older comment on the same post.
    old = Comment(
        id="cmt-old",
        post_id="sp-cs-1",
        author="uid-alice",
        type=CommentType.TEXT,
        created_at=datetime(2025, 1, 1, tzinfo=UTC),
        content="old",
    )
    await env.repo.add_comment(old, space_id=env.space_id)

    cutoff = datetime(2025, 6, 1, tzinfo=UTC).isoformat()
    rows = await env.repo.list_comments_since(env.space_id, cutoff)
    ids = [c.id for _, c in rows]
    # Only the recent comment's date passes ``cutoff``.
    assert "cmt-now" in ids
    assert "cmt-old" not in ids
    # Tuple shape: (post_id, Comment).
    post_ids = {pid for pid, _ in rows}
    assert post_ids == {"sp-cs-1"}


async def test_list_comments_since_excludes_soft_deleted(env):
    """Soft-deleted comments are not replayed on resume."""
    post = _post("sp-cs-2")
    await env.repo.save(env.space_id, post)
    c = Comment(
        id="cmt-del",
        post_id="sp-cs-2",
        author="uid-alice",
        type=CommentType.TEXT,
        created_at=datetime.now(UTC),
        content="bye",
    )
    await env.repo.add_comment(c, space_id=env.space_id)
    await env.repo.soft_delete_comment("cmt-del", space_id=env.space_id)
    rows = await env.repo.list_comments_since(
        env.space_id,
        "2020-01-01T00:00:00+00:00",
    )
    assert "cmt-del" not in [c.id for _, c in rows]


# ── Cross-space scoping ────────────────────────────────────────────
#
# The §24.11 pipeline gates an inbound envelope against ONE space id. Every
# mutator therefore takes that gated ``space_id`` and scopes its statement on
# it, so a household with a seat in space A can never name a row of space B.


@pytest.fixture
async def two(env):
    """``env`` plus a second space B, each holding one post + one comment."""
    await env.db.enqueue(
        "INSERT INTO spaces(id, name, owner_instance_id, owner_username,"
        " identity_public_key) VALUES(?,?,?,?,?)",
        ("sp-B", "OtherSpace", "inst-y", "alice", "ccdd" * 16),
    )
    env.space_a = env.space_id
    env.space_b = "sp-B"
    await env.repo.save(env.space_a, _post("post-a"))
    await env.repo.save(env.space_b, _post("post-b"))
    await env.repo.add_comment(_comment("cmt-a", "post-a"), space_id=env.space_a)
    await env.repo.add_comment(_comment("cmt-b", "post-b"), space_id=env.space_b)
    await env.repo.add_reaction("post-b", "👍", "uid-bob", space_id=env.space_b)
    yield env


async def _post_row(env, post_id: str) -> dict:
    row = await env.db.fetchone("SELECT * FROM space_posts WHERE id=?", (post_id,))
    return dict(row)


async def _comment_row(env, comment_id: str) -> dict:
    row = await env.db.fetchone(
        "SELECT * FROM space_post_comments WHERE id=?",
        (comment_id,),
    )
    return dict(row)


async def test_save_refuses_upsert_onto_another_spaces_post(two):
    """An id owned by B cannot be re-saved under A — B's row is untouched."""
    before = await _post_row(two, "post-b")
    from dataclasses import replace

    evil = replace(_post("post-b"), content="pwned")
    assert await two.repo.save(two.space_a, evil) is None
    assert await _post_row(two, "post-b") == before
    # And no shadow row was created in A.
    rows = await two.db.fetchall(
        "SELECT id FROM space_posts WHERE space_id=?",
        (two.space_a,),
    )
    assert [r["id"] for r in rows] == ["post-a"]


async def test_save_same_space_upsert_still_works(two):
    """The own-space upsert path is unchanged and returns the post."""
    from dataclasses import replace

    updated = replace(_post("post-b"), content="legit edit")
    saved = await two.repo.save(two.space_b, updated)
    assert saved is not None
    got = await two.repo.get("post-b")
    assert got[1].content == "legit edit"


async def test_soft_delete_is_space_scoped(two):
    before = await _post_row(two, "post-b")
    assert await two.repo.soft_delete("post-b", space_id=two.space_a) is False
    assert await _post_row(two, "post-b") == before
    assert await two.repo.soft_delete("post-b", space_id=two.space_b) is True
    assert (await two.repo.get("post-b"))[1].deleted is True


async def test_edit_is_space_scoped(two):
    before = await _post_row(two, "post-b")
    assert await two.repo.edit("post-b", "pwned", space_id=two.space_a) is False
    assert await _post_row(two, "post-b") == before
    assert await two.repo.edit("post-b", "fine", space_id=two.space_b) is True
    assert (await two.repo.get("post-b"))[1].content == "fine"


async def test_add_reaction_is_space_scoped(two):
    before = await _post_row(two, "post-b")
    with pytest.raises(KeyError):
        await two.repo.add_reaction("post-b", "🎉", "uid-eve", space_id=two.space_a)
    assert await _post_row(two, "post-b") == before
    updated = await two.repo.add_reaction(
        "post-b", "🎉", "uid-alice", space_id=two.space_b
    )
    assert "uid-alice" in updated.reactions["🎉"]


async def test_remove_reaction_is_space_scoped(two):
    before = await _post_row(two, "post-b")
    with pytest.raises(KeyError):
        await two.repo.remove_reaction("post-b", "👍", "uid-bob", space_id=two.space_a)
    assert await _post_row(two, "post-b") == before
    updated = await two.repo.remove_reaction(
        "post-b", "👍", "uid-bob", space_id=two.space_b
    )
    assert "👍" not in updated.reactions


async def test_increment_comment_count_is_space_scoped(two):
    before = await _post_row(two, "post-b")
    assert (
        await two.repo.increment_comment_count("post-b", space_id=two.space_a) is False
    )
    assert await _post_row(two, "post-b") == before
    assert (
        await two.repo.increment_comment_count("post-b", space_id=two.space_b) is True
    )
    assert (await _post_row(two, "post-b"))["comment_count"] == before[
        "comment_count"
    ] + 1


async def test_decrement_comment_count_is_space_scoped(two):
    await two.repo.increment_comment_count("post-b", space_id=two.space_b)
    before = await _post_row(two, "post-b")
    assert (
        await two.repo.decrement_comment_count("post-b", space_id=two.space_a) is False
    )
    assert await _post_row(two, "post-b") == before
    assert (
        await two.repo.decrement_comment_count("post-b", space_id=two.space_b) is True
    )
    assert (await _post_row(two, "post-b"))["comment_count"] == before[
        "comment_count"
    ] - 1


async def test_add_comment_is_space_scoped(two):
    """A comment on B's post cannot be inserted under A's gated space."""
    assert (
        await two.repo.add_comment(_comment("cmt-evil", "post-b"), space_id=two.space_a)
        is False
    )
    assert await two.repo.get_comment("cmt-evil") is None
    assert (
        await two.repo.add_comment(_comment("cmt-ok", "post-b"), space_id=two.space_b)
        is True
    )
    assert await two.repo.get_comment("cmt-ok") is not None


async def test_add_comment_reply_must_thread_under_the_same_post(two):
    """A reply cannot hang under a comment of another post / space."""
    from dataclasses import replace

    cross = replace(_comment("cmt-x", "post-a"), parent_id="cmt-b")
    assert await two.repo.add_comment(cross, space_id=two.space_a) is False
    assert await two.repo.get_comment("cmt-x") is None
    ok = replace(_comment("cmt-r", "post-a"), parent_id="cmt-a")
    assert await two.repo.add_comment(ok, space_id=two.space_a) is True
    assert (await two.repo.get_comment("cmt-r")).parent_id == "cmt-a"


async def test_soft_delete_comment_is_space_scoped(two):
    before = await _comment_row(two, "cmt-b")
    assert await two.repo.soft_delete_comment("cmt-b", space_id=two.space_a) is False
    assert await _comment_row(two, "cmt-b") == before
    assert await two.repo.soft_delete_comment("cmt-b", space_id=two.space_b) is True
    assert (await two.repo.get_comment("cmt-b")).deleted is True


async def test_edit_comment_is_space_scoped(two):
    before = await _comment_row(two, "cmt-b")
    assert await two.repo.edit_comment("cmt-b", "pwned", space_id=two.space_a) is False
    assert await _comment_row(two, "cmt-b") == before
    assert await two.repo.edit_comment("cmt-b", "fine", space_id=two.space_b) is True
    assert (await two.repo.get_comment("cmt-b")).content == "fine"


async def test_link_preview_round_trip_and_cleared_on_delete(env):
    """The author-built preview persists with the post and goes with its
    content on a soft delete."""
    import dataclasses

    from socialhome.domain.link_preview import LinkPreview

    preview = LinkPreview(
        url="https://example.com/a",
        title="Title",
        description="Desc",
        site_name="Example",
        thumbnail_url="api/media/abc.webp",
    )
    await env.repo.save(
        env.space_id, dataclasses.replace(_post("lp-1"), link_preview=preview)
    )
    _, fetched = await env.repo.get("lp-1")
    assert fetched.link_preview == preview
    assert await env.repo.soft_delete("lp-1", space_id=env.space_id)
    _, gone = await env.repo.get("lp-1")
    assert gone.link_preview is None


async def test_malformed_stored_link_preview_reads_as_none(env):
    await env.repo.save(env.space_id, _post("lp-2"))
    await env.db.enqueue(
        "UPDATE space_posts SET link_preview_json=? WHERE id=?",
        ('{"url": "javascript:alert(1)", "title": "x"}', "lp-2"),
    )
    _, fetched = await env.repo.get("lp-2")
    assert fetched.link_preview is None


# ─── v_49: last-writer-wins stamps for member-published edits ──────────


async def _edited_at(env, table: str, row_id: str) -> str | None:
    row = await env.db.fetchone(f"SELECT edited_at FROM {table} WHERE id=?", (row_id,))
    return row["edited_at"]


async def test_a_stamped_post_edit_applies_only_over_an_older_stamp(env):
    await env.repo.save(env.space_id, _post("p1"))
    s1, s2 = "2026-10-03 12:00:01.000000", "2026-10-03 12:00:02.000000"
    assert await env.repo.edit("p1", "second", space_id=env.space_id, edited_at=s2)
    # An older edit arriving late never wins over the newer one.
    assert not await env.repo.edit("p1", "first", space_id=env.space_id, edited_at=s1)
    # Neither does a replay of the same stamp.
    assert not await env.repo.edit("p1", "again", space_id=env.space_id, edited_at=s2)
    _sid, post = await env.repo.get("p1")
    assert post.content == "second"
    assert await _edited_at(env, "space_posts", "p1") == s2


async def test_a_stamped_post_edit_never_touches_a_deleted_post(env):
    await env.repo.save(env.space_id, _post("p1"))
    await env.repo.soft_delete("p1", space_id=env.space_id)
    assert not await env.repo.edit(
        "p1", "back", space_id=env.space_id, edited_at="2026-10-03 12:00:00.000000"
    )
    _sid, post = await env.repo.get("p1")
    assert post.deleted and post.content is None


async def test_an_unstamped_post_edit_keeps_todays_behaviour(env):
    await env.repo.save(env.space_id, _post("p1"))
    assert await env.repo.edit("p1", "local", space_id=env.space_id)
    assert await _edited_at(env, "space_posts", "p1") is not None


async def test_a_stamped_comment_edit_applies_only_over_an_older_stamp(env):
    await env.repo.save(env.space_id, _post("p1"))
    await env.repo.add_comment(_comment("c1", "p1"), space_id=env.space_id)
    s1, s2 = "2026-10-03 12:00:01.000000", "2026-10-03 12:00:02.000000"
    assert await env.repo.edit_comment(
        "c1", "second", space_id=env.space_id, edited_at=s2
    )
    assert not await env.repo.edit_comment(
        "c1", "first", space_id=env.space_id, edited_at=s1
    )
    assert (await env.repo.get_comment("c1")).content == "second"


async def test_add_comment_keeps_the_rows_edited_at(env):
    await env.repo.save(env.space_id, _post("p1"))
    stamped = Comment(
        id="c1",
        post_id="p1",
        author="uid-alice",
        type=CommentType.TEXT,
        created_at=datetime.now(UTC),
        content="edited before it arrived",
        edited_at=datetime(2026, 10, 3, 12, tzinfo=UTC),
    )
    assert await env.repo.add_comment(stamped, space_id=env.space_id)
    assert (await _edited_at(env, "space_post_comments", "c1")).startswith("2026-10-03")


# ─── v_49: persisted reaction stamps (member relay ordering) ───────────


async def test_a_stamped_reaction_lands_only_over_an_older_stamp(env):
    from socialhome.domain.space_item import StaleItemStamp

    await env.repo.save(env.space_id, _post("p1"))
    # Stamps relative to now: a removal older than the tombstone horizon is
    # pruned on write by design, so fixed dates turn this test red later.
    s1, s2 = _ago(0.002), _ago(0.001)
    await env.repo.add_reaction("p1", "👍", "u-bob", space_id=env.space_id, stamp=s1)
    await env.repo.remove_reaction("p1", "👍", "u-bob", space_id=env.space_id, stamp=s2)
    # A duplicate of the older add — another server's copy, a queued copy,
    # after a restart — never brings the reaction back.
    with pytest.raises(StaleItemStamp):
        await env.repo.add_reaction(
            "p1", "👍", "u-bob", space_id=env.space_id, stamp=s1
        )
    _sid, post = await env.repo.get("p1")
    assert "👍" not in post.reactions


async def test_an_unstamped_reaction_is_stamped_with_now(env):
    """A local reaction (or any path without a signed stamp) records the
    current time, so an older relayed copy can't undo it either."""
    from socialhome.domain.space_item import StaleItemStamp

    await env.repo.save(env.space_id, _post("p1"))
    await env.repo.add_reaction("p1", "👍", "u-bob", space_id=env.space_id)
    await env.repo.remove_reaction("p1", "👍", "u-bob", space_id=env.space_id)
    with pytest.raises(StaleItemStamp):
        await env.repo.add_reaction(
            "p1", "👍", "u-bob", space_id=env.space_id, stamp="2000-01-01 00:00:00"
        )


async def _stamps(env, post_id="p1") -> dict:
    import json

    row = await env.db.fetchone(
        "SELECT reaction_stamps_json FROM space_posts WHERE id=?", (post_id,)
    )
    return json.loads(row["reaction_stamps_json"] or "{}")


def _ago(hours: float) -> str:
    from datetime import timedelta

    from socialhome.domain.space_item import stamp_to_db

    return stamp_to_db(datetime.now(UTC) - timedelta(hours=hours))


async def test_a_removal_tombstone_outlives_the_duplicate_horizon_only(env):
    """A removal is remembered for 30 days — the reach of a catch-up,
    since a removal travels only as its stamp (v_93), and far longer than
    any duplicate can arrive; past that it is dropped."""
    await env.repo.save(env.space_id, _post("p1"))
    for user, hours in (("u-old", 31 * 24), ("u-recent", 29 * 24)):
        await env.repo.add_reaction(
            "p1", "👍", user, space_id=env.space_id, stamp=_ago(hours + 1)
        )
        await env.repo.remove_reaction(
            "p1", "👍", user, space_id=env.space_id, stamp=_ago(hours)
        )
    stamps = await _stamps(env)
    assert "u-recent\x00👍" in stamps
    assert "u-old\x00👍" not in stamps


async def test_one_user_cannot_push_out_anothers_tombstones(env, monkeypatch):
    import socialhome.repositories.space_post_repo as mod

    monkeypatch.setattr(mod, "MAX_REACTION_STAMPS_PER_USER", 3)
    await env.repo.save(env.space_id, _post("p1"))
    await env.repo.add_reaction("p1", "👍", "u-bob", space_id=env.space_id)
    await env.repo.remove_reaction("p1", "👍", "u-bob", space_id=env.space_id)
    for n in range(6):
        emoji = f"e{n}"
        await env.repo.add_reaction("p1", emoji, "u-eve", space_id=env.space_id)
        await env.repo.remove_reaction("p1", emoji, "u-eve", space_id=env.space_id)
    stamps = await _stamps(env)
    assert "u-bob\x00👍" in stamps
    eve = [k for k in stamps if k.startswith("u-eve\x00")]
    assert len(eve) == 3
    assert "u-eve\x00e5" in stamps and "u-eve\x00e0" not in stamps


async def test_add_comment_of_a_held_id_is_a_no_op_not_an_error(env):
    await env.repo.save(env.space_id, _post("p1"))
    assert await env.repo.add_comment(_comment("c1", "p1"), space_id=env.space_id)
    dup = _comment("c1", "p1")
    assert not await env.repo.add_comment(dup, space_id=env.space_id)
    assert (await env.repo.get_comment("c1")).content == "Great post!"


def _aged(post_id: str, days: float, *, type: PostType = PostType.TEXT) -> Post:
    from datetime import timedelta

    return Post(
        id=post_id,
        author="uid-alice",
        type=type,
        created_at=datetime.now(UTC) - timedelta(days=days),
        content="x",
    )


def _cutoff(days: float) -> str:
    from datetime import timedelta

    return (datetime.now(UTC) - timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")


async def test_list_sync_page_pages_every_post_newest_first(env):
    """No fixed cap: keyset pages walk every post exactly once."""
    for i in range(7):
        await env.repo.save(env.space_id, _aged(f"pg-{i}", days=7 - i))
    seen: list[str] = []
    cursor = None
    pages = 0
    while True:
        page, cursor = await env.repo.list_sync_page(
            env.space_id, cursor=cursor, limit=3
        )
        seen.extend(p.id for p in page)
        pages += 1
        if cursor is None:
            break
    assert seen == [f"pg-{i}" for i in reversed(range(7))]
    assert pages == 3


async def test_list_sync_page_keeps_the_retention_window_and_exempt_types(env):
    await env.repo.save(env.space_id, _aged("new", days=1))
    await env.repo.save(env.space_id, _aged("old", days=30))
    await env.repo.save(env.space_id, _aged("old-poll", days=30, type=PostType.POLL))
    await env.repo.save(env.space_id, _aged("gone-new", days=1))
    await env.repo.save(env.space_id, _aged("gone-old", days=30))
    for pid in ("gone-new", "gone-old"):
        await env.repo.soft_delete(pid, space_id=env.space_id)
    live, _ = await env.repo.list_sync_page(
        env.space_id, cutoff=_cutoff(7), exempt_types=("poll",)
    )
    assert {p.id for p in live} == {"new", "old-poll"}
    live, _ = await env.repo.list_sync_page(env.space_id, cutoff=_cutoff(7))
    assert {p.id for p in live} == {"new"}
    # Tombstones carry no window: an old delete (or a retention expiry)
    # must still reach a household that holds the row.
    gone, _ = await env.repo.list_post_tombstones_page(env.space_id)
    assert {t.id for t in gone} == {"gone-new", "gone-old"}
    # Keep forever: everything.
    live, _ = await env.repo.list_sync_page(env.space_id)
    assert {p.id for p in live} == {"new", "old", "old-poll"}


async def test_list_comments_sync_page_splits_live_and_tombstones(env):
    await env.repo.save(env.space_id, _aged("p-new", days=1))
    await env.repo.save(env.space_id, _aged("p-old", days=30))
    await env.repo.save(env.space_id, _aged("p-gone", days=1))
    for cid, pid in (
        ("c-1", "p-new"),
        ("c-2", "p-new"),
        ("c-old", "p-old"),
        ("c-on-gone", "p-gone"),
    ):
        await env.repo.add_comment(_comment(cid, pid), space_id=env.space_id)
    await env.repo.soft_delete_comment("c-2", space_id=env.space_id)
    await env.repo.soft_delete("p-gone", space_id=env.space_id)

    live, cursor = await env.repo.list_comments_sync_page(env.space_id)
    # A live comment on a deleted post never streams; nor does a deleted one.
    assert [c.id for c in live] == ["c-1", "c-old"] and cursor is None
    live, _ = await env.repo.list_comments_sync_page(env.space_id, cutoff=_cutoff(7))
    assert [c.id for c in live] == ["c-1"]
    gone, _ = await env.repo.list_comments_sync_page(env.space_id, deleted=True)
    assert [(c.id, c.content) for c in gone] == [("c-2", None)]
    # Paged: one row per page, oldest stored first, every row once.
    seen, cursor = [], None
    while True:
        page, cursor = await env.repo.list_comments_sync_page(
            env.space_id, cursor=cursor, limit=1
        )
        seen.extend(c.id for c in page)
        if cursor is None:
            break
    assert seen == ["c-1", "c-old"]
    # Another space's comments never appear.
    other, _ = await env.repo.list_comments_sync_page("sp-other")
    assert other == []


async def test_list_post_tombstones_page_names_a_moderator_removal(env):
    await env.repo.save(env.space_id, _aged("mod", days=1, type=PostType.POLL))
    await env.repo.save(env.space_id, _aged("own", days=1))
    await env.repo.save(env.space_id, _aged("live", days=1))
    await env.repo.soft_delete("mod", space_id=env.space_id, moderated_by="u-mod")
    await env.repo.soft_delete("own", space_id=env.space_id)
    seen, cursor = [], None
    while True:
        page, cursor = await env.repo.list_post_tombstones_page(
            env.space_id, cursor=cursor, limit=1
        )
        seen.extend(page)
        if cursor is None:
            break
    by_id = {t.id: t for t in seen}
    assert set(by_id) == {"mod", "own"}
    assert (by_id["mod"].type, by_id["mod"].moderated, by_id["mod"].moderated_by) == (
        "poll",
        True,
        "u-mod",
    )
    assert (by_id["own"].moderated, by_id["own"].moderated_by) == (False, None)
    # A repeated delete never forgets the moderator.
    await env.repo.soft_delete("mod", space_id=env.space_id)
    (again,) = [
        t
        for t in (await env.repo.list_post_tombstones_page(env.space_id))[0]
        if t.id == "mod"
    ]
    assert again.moderated_by == "u-mod"


# ─── §25.6 incremental reads (migration 0086 ``sync_seq``) ─────────────


async def _counter(db) -> int:
    row = await db.fetchone("SELECT seq FROM sync_seq_counter WHERE id=1")
    return int(row["seq"])


async def test_sync_pages_since_a_stamp_return_only_rows_changed_after_it(env):
    for pid in ("p-a", "p-b", "p-c"):
        await env.repo.save(env.space_id, _post(pid))
    await env.repo.add_comment(_comment("k-a", "p-a"), space_id=env.space_id)
    await env.repo.add_comment(_comment("k-b", "p-b"), space_id=env.space_id)
    mark = await _counter(env.db)
    # After the mark: an edit, a reaction, a delete, a comment edit, a
    # comment delete.
    await env.repo.edit("p-a", "edited", space_id=env.space_id)
    await env.db.enqueue(
        "UPDATE space_posts SET reactions='{\"x\":[\"u\"]}' WHERE id='p-b'"
    )
    await env.repo.soft_delete("p-c", space_id=env.space_id)
    await env.repo.edit_comment("k-a", "changed", space_id=env.space_id)
    await env.repo.soft_delete_comment("k-b", space_id=env.space_id)

    live, _ = await env.repo.list_sync_page(env.space_id, since=mark)
    assert {p.id for p in live} == {"p-a", "p-b"}
    gone, _ = await env.repo.list_post_tombstones_page(env.space_id, since=mark)
    assert [t.id for t in gone] == ["p-c"]
    comments, _ = await env.repo.list_comments_sync_page(env.space_id, since=mark)
    assert [c.id for c in comments] == ["k-a"]
    gone_c, _ = await env.repo.list_comments_sync_page(
        env.space_id, deleted=True, since=mark
    )
    assert [c.id for c in gone_c] == ["k-b"]
    # Nothing changed since the latest stamp; ``since=None`` is everything.
    now = await _counter(env.db)
    assert await env.repo.list_sync_page(env.space_id, since=now) == ([], None)
    assert await env.repo.list_comments_sync_page(env.space_id, since=now) == (
        [],
        None,
    )
    full, _ = await env.repo.list_sync_page(env.space_id)
    assert {p.id for p in full} == {"p-a", "p-b"}


async def test_list_comment_author_ids_names_live_commenters_once(env):
    """D6: who else commented on a space post — each person once, never
    someone whose only comment was deleted."""
    await env.repo.save(env.space_id, _post("sp-who"))
    for cid, author in (("c1", "uid-bob"), ("c2", "uid-bob"), ("c3", "uid-cleo")):
        await env.repo.add_comment(
            _comment(cid, "sp-who", author), space_id=env.space_id
        )
    await env.repo.soft_delete_comment("c3", space_id=env.space_id)
    assert await env.repo.list_comment_author_ids("sp-who") == {"uid-bob"}
    assert await env.repo.list_comment_author_ids("nope") == set()


async def test_set_media_rewrites_only_the_files_of_a_live_post(env):
    """#1309 round 4: the GFS-media heal renames a stored post's files; the
    rest of the row (content, reactions, edit stamp) is untouched."""
    post = replace(
        _post("sp-m1"),
        type=PostType.IMAGE,
        media_url="api/media/m.webp",
        image_urls=("api/media/a.webp",),
        file_meta=FileMeta(
            url="api/media/d.pdf",
            mime_type="application/pdf",
            original_name="d.pdf",
            size_bytes=3,
        ),
        link_preview=LinkPreview(
            url="https://example.org", title="t", thumbnail_url="api/media/c.webp"
        ),
    )
    await env.repo.save(env.space_id, post)
    renamed = replace(
        post,
        content="NOT WRITTEN",
        media_url="api/media/sg-m.webp",
        image_urls=("api/media/sg-a.webp",),
        file_meta=replace(post.file_meta, url="api/media/sg-d.pdf"),
        link_preview=replace(post.link_preview, thumbnail_url="api/media/sg-c.webp"),
    )
    assert await env.repo.set_media(renamed, space_id=env.space_id) is True
    _sid, got = await env.repo.get("sp-m1")
    assert got.content == "Hello space!"
    assert got.media_url == "api/media/sg-m.webp"
    assert got.image_urls == ("api/media/sg-a.webp",)
    assert got.file_meta.url == "api/media/sg-d.pdf"
    assert got.link_preview.thumbnail_url == "api/media/sg-c.webp"
    # Another space, or a deleted post: nothing written.
    assert await env.repo.set_media(renamed, space_id="sp-other") is False
    await env.repo.soft_delete("sp-m1", space_id=env.space_id)
    assert await env.repo.set_media(renamed, space_id=env.space_id) is False


# ── §25.6 reaction stamps (v_92) ─────────────────────────────────────────


def _recent(minutes: int) -> str:
    return (
        (datetime.now(UTC) - timedelta(minutes=minutes))
        .replace(tzinfo=None)
        .isoformat(sep=" ", timespec="microseconds")
    )


async def _reacted_post(env):
    await env.repo.save(
        env.space_id,
        Post(id="sp-r1", author="u", type=PostType.TEXT, created_at=datetime.now(UTC)),
    )
    await env.repo.add_reaction(
        "sp-r1", "👍", "u-c", space_id=env.space_id, stamp=_recent(10)
    )


async def test_list_reaction_stamps_names_the_posts_with_any(env):
    await _reacted_post(env)
    stamps = await env.repo.list_reaction_stamps(["sp-r1", "nope"])
    assert list(stamps) == ["sp-r1"]
    assert stamps["sp-r1"]["u-c\x00👍"][1] is True


async def test_merge_reaction_stamps_last_writer_wins(env):
    await _reacted_post(env)
    # An older removal changes nothing; a newer one removes.
    assert not await env.repo.merge_reaction_stamps(
        "sp-r1", {"u-c\x00👍": [_recent(20), False]}, space_id=env.space_id
    )
    assert await env.repo.merge_reaction_stamps(
        "sp-r1",
        {"u-c\x00👍": [_recent(5), False], "u-d\x00🎉": [_recent(5), True]},
        space_id=env.space_id,
    )
    _sid, got = await env.repo.get("sp-r1")
    assert got.reactions == {"🎉": frozenset({"u-d"})}
    # Another space's post is never touched.
    assert not await env.repo.merge_reaction_stamps(
        "sp-r1", {"u-e\x00🎉": [_recent(1), True]}, space_id="sp-other"
    )


async def test_merge_reaction_stamps_follows_the_sources_sets_past_the_horizon(env):
    await env.repo.save(
        env.space_id,
        Post(
            id="sp-r2",
            author="u",
            type=PostType.TEXT,
            created_at=datetime.now(UTC),
            reactions={"👍": frozenset({"u-old"})},
        ),
    )
    await env.repo.add_reaction(
        "sp-r2", "❤️", "u-new", space_id=env.space_id, stamp=_recent(1)
    )
    # The source holds neither: the unstamped old one goes, the fresh stays.
    assert await env.repo.merge_reaction_stamps(
        "sp-r2", {}, space_id=env.space_id, reactions={"🙂": ["u-x"]}
    )
    _sid, got = await env.repo.get("sp-r2")
    assert got.reactions == {
        "❤️": frozenset({"u-new"}),
        "🙂": frozenset({"u-x"}),
    }


async def test_merge_reaction_stamps_never_touches_our_own_people(env):
    await env.repo.save(
        env.space_id,
        Post(
            id="sp-r3",
            author="u",
            type=PostType.TEXT,
            created_at=datetime.now(UTC),
            reactions={"👋": frozenset({"u-ours"})},
        ),
    )
    keep = frozenset({"u-ours"})
    # Neither the source's sets (it lacks ours) nor its stamps (one for
    # ours) change our people's reactions; everybody else's converge.
    assert await env.repo.merge_reaction_stamps(
        "sp-r3",
        {"u-ours\x00🎉": [_recent(1), True], "u-c\x00🎉": [_recent(1), True]},
        space_id=env.space_id,
        reactions={"🎉": ["u-c", "u-ours"]},
        keep_users=keep,
    )
    _sid, got = await env.repo.get("sp-r3")
    assert got.reactions == {"👋": frozenset({"u-ours"}), "🎉": frozenset({"u-c"})}


# ── v_92 helper resume: where a helper's replay starts ───────────────────


async def test_newest_from_household_is_its_peoples_newest_post_or_comment(env):
    """The newest ``created_at`` (UTC, naive) of the space's posts and
    comments written by the people seated for one household — the persisted
    point a helper resume to that household starts from."""
    for uid, iid in (("uid-hb", "inst-b"), ("uid-hc", "inst-c")):
        await env.db.enqueue(
            "INSERT INTO space_remote_members(space_id, instance_id, user_id, role)"
            " VALUES(?,?,?,?)",
            (env.space_id, iid, uid, "moderator"),
        )
    assert await env.repo.newest_from_household(env.space_id, "inst-b") is None
    t0 = datetime(2026, 11, 1, 12, 0, tzinfo=UTC)
    await env.repo.save(env.space_id, replace(_post("p-b", "uid-hb"), created_at=t0))
    await env.repo.save(
        env.space_id,
        replace(_post("p-c", "uid-hc"), created_at=t0 + timedelta(days=2)),
    )
    assert await env.repo.newest_from_household(env.space_id, "inst-b") == (
        "2026-11-01 12:00:00"
    )
    await env.repo.add_comment(
        replace(_comment("c-b", "p-c", "uid-hb"), created_at=t0 + timedelta(hours=5)),
        space_id=env.space_id,
    )
    assert await env.repo.newest_from_household(env.space_id, "inst-b") == (
        "2026-11-01 17:00:00"
    )
    assert await env.repo.newest_from_household("sp-other", "inst-b") is None


async def test_newest_from_household_upto_counts_only_rows_held_at_boot(env):
    """``upto`` (the row marks taken when this process started): only rows
    STORED before it count, whatever their ``created_at`` — a gap row that
    arrives after a restart with an older stamp, or a live post, must not
    move a helper resume past the rows still missing."""
    await env.db.enqueue(
        "INSERT INTO space_remote_members(space_id, instance_id, user_id, role)"
        " VALUES(?,?,?,?)",
        (env.space_id, "inst-b", "uid-hb", "moderator"),
    )
    t0 = datetime(2026, 11, 1, 12, 0, tzinfo=UTC)
    await env.repo.save(env.space_id, replace(_post("p-old", "uid-hb"), created_at=t0))
    marks = await env.repo.row_marks()
    # Stored after the marks: a live post (newer stamp) and a late gap row
    # and comment whose stamps sit just after the pre-boot row.
    await env.repo.save(
        env.space_id,
        replace(_post("p-live", "uid-hb"), created_at=t0 + timedelta(days=1)),
    )
    await env.repo.save(
        env.space_id,
        replace(_post("p-late", "uid-hb"), created_at=t0 + timedelta(hours=1)),
    )
    await env.repo.add_comment(
        replace(
            _comment("c-late", "p-old", "uid-hb"), created_at=t0 + timedelta(hours=2)
        ),
        space_id=env.space_id,
    )
    assert (
        await env.repo.newest_from_household(env.space_id, "inst-b", upto=marks)
        == "2026-11-01 12:00:00"
    )
    assert await env.repo.newest_from_household(env.space_id, "inst-b") == (
        "2026-11-02 12:00:00"
    )


async def test_row_marks_are_zero_on_an_empty_database(env):
    """Nothing stored yet: the marks count nothing (no row is held at boot)."""
    assert await env.repo.row_marks() == (0, 0)
    assert (
        await env.repo.newest_from_household(env.space_id, "inst-b", upto=(0, 0))
        is None
    )


# ─── v_93: federated reactions — stamps, caps, convergence ───────────────


async def test_merge_never_drops_a_reaction_that_holds_a_live_add_stamp(env):
    """A removal travels only as a stamp. A reaction whose add this
    household applied stays even when the source's sets lack it — however
    old the stamp: the source may simply never have received it (an older
    host, a lost event). An UNSTAMPED one still follows the source."""
    await env.repo.save(
        env.space_id,
        Post(
            id="sp-m1",
            author="u",
            type=PostType.TEXT,
            created_at=datetime.now(UTC),
            reactions={"👍": frozenset({"u-unstamped"})},
        ),
    )
    await env.repo.add_reaction(
        "sp-m1", "❤️", "u-old", space_id=env.space_id, stamp="2026-01-01 00:00:00"
    )
    assert await env.repo.merge_reaction_stamps(
        "sp-m1", {}, space_id=env.space_id, reactions={}
    )
    _sid, got = await env.repo.get("sp-m1")
    assert got.reactions == {"❤️": frozenset({"u-old"})}


async def test_a_local_reaction_is_stamped_after_the_one_it_replaces(env):
    """``react`` returns the stamp it wrote: now, or just after the held
    stamp when the clock stepped back — so the change is never older than
    the one it replaces, here or on any other household."""
    await env.repo.save(env.space_id, _post("p1"))
    ahead = _ago(-0.05)  # the add was stamped 3 minutes ahead of our clock
    await env.repo.add_reaction("p1", "👍", "u-bob", space_id=env.space_id, stamp=ahead)
    post, at = await env.repo.react(
        "p1", "👍", "u-bob", space_id=env.space_id, added=False
    )
    assert "👍" not in post.reactions
    assert at > ahead
    assert (await env.repo.list_reaction_stamps(["p1"]))["p1"]["u-bob\x00👍"] == [
        at,
        False,
    ]


async def test_one_person_holds_at_most_five_reactions_on_a_post(env):
    from socialhome.domain.space_item import MAX_REACTIONS_PER_USER_PER_POST

    assert MAX_REACTIONS_PER_USER_PER_POST == 5
    await env.repo.save(env.space_id, _post("p1"))
    emoji = ["👍", "❤️", "🎉", "😂", "😮", "😢"]
    for e in emoji[:5]:
        await env.repo.react("p1", e, "u-bob", space_id=env.space_id, added=True)
    with pytest.raises(ValueError, match="(?i)too many"):
        await env.repo.react("p1", emoji[5], "u-bob", space_id=env.space_id, added=True)
    # Re-adding one already held is no sixth; somebody else is not capped
    # by bob.
    await env.repo.react("p1", emoji[0], "u-bob", space_id=env.space_id, added=True)
    post, _at = await env.repo.react(
        "p1", emoji[5], "u-eve", space_id=env.space_id, added=True
    )
    assert sorted(e for e, users in post.reactions.items() if "u-bob" in users) == (
        sorted(emoji[:5])
    )


@pytest.mark.parametrize("order", [(0, 1, 2, 3, 4, 5, 6), (6, 5, 4, 3, 2, 1, 0)])
async def test_a_received_overflow_keeps_the_newest_five_in_any_order(env, order):
    """Received reactions past the per-person cap: every household keeps
    the same five — the newest by stamp — whatever order they arrive in."""
    await env.repo.save(env.space_id, _post("p1"))
    emoji = ["👍", "❤️", "🎉", "😂", "😮", "😢", "🙏"]
    for i in order:
        await env.repo.add_reaction(
            "p1", emoji[i], "u-bob", space_id=env.space_id, stamp=_recent(30 - i)
        )
    _sid, post = await env.repo.get("p1")
    assert sorted(post.reactions) == sorted(emoji[2:])
    # Taking one of the five back lets the next newest show again.
    post = await env.repo.remove_reaction(
        "p1", emoji[6], "u-bob", space_id=env.space_id, stamp=_recent(1)
    )
    assert sorted(post.reactions) == sorted(emoji[1:6])


async def test_a_space_post_has_no_post_wide_emoji_cap(env):
    """The post-wide cap made households diverge (each kept whichever 20
    arrived first) and let one member fill every slot: the per-person cap
    replaces it."""
    await env.repo.save(env.space_id, _post("p1"))
    for i in range(25):
        await env.repo.add_reaction(
            "p1", chr(0x1F600 + i), f"u-{i}", space_id=env.space_id, stamp=_recent(1)
        )
    _sid, post = await env.repo.get("p1")
    assert len(post.reactions) == 25


# ── ``edited_at`` keeps ONE stored shape ──────────────────────────────────


@pytest.mark.parametrize("aware", [True, False], ids=["tz-aware", "naive-utc"])
async def test_a_saved_edit_stamp_has_the_shape_stamped_edits_compare(env, aware):
    """``edit`` compares ``edited_at`` as a string in the ``stamp_to_db``
    shape (``YYYY-MM-DD HH:MM:SS.ffffff``). ``save`` — the §25.6 stream and
    a re-sent create write a held row's stamp through it — once wrote
    ``…T10:00:00``: 'T' sorts after ' ', so every later edit of the same
    UTC day was silently dropped."""
    db, repo = env.db, env.repo
    ten = datetime(2026, 6, 1, 10, tzinfo=UTC)
    await repo.save(
        "sp-1",
        replace(_post("p-1"), edited_at=ten if aware else ten.replace(tzinfo=None)),
    )
    row = await db.fetchone("SELECT edited_at FROM space_posts WHERE id='p-1'")
    assert row["edited_at"] == "2026-06-01 10:00:00.000000"
    later = stamp_to_db(datetime(2026, 6, 1, 15, tzinfo=UTC))
    assert await repo.edit("p-1", "same day", space_id="sp-1", edited_at=later)
    assert (await repo.get("p-1"))[1].content == "same day"
    # … and an older one still loses.
    older = stamp_to_db(datetime(2026, 6, 1, 9, tzinfo=UTC))
    assert not await repo.edit("p-1", "stale", space_id="sp-1", edited_at=older)


@pytest.mark.parametrize("stored", ["2026-06-01T10:00:00", "2026-06-01T10:00:00+00:00"])
async def test_a_row_stamped_in_the_old_shape_still_takes_a_later_edit(env, stored):
    """Rows the old ``save`` stamped stay on disk: the comparison reads
    their 'T' as the space it stands for."""
    db, repo = env.db, env.repo
    await repo.save("sp-1", _post("p-1"))
    await repo.add_comment(_comment("c-1", "p-1"), space_id="sp-1")
    await db.enqueue("UPDATE space_posts SET edited_at=? WHERE id='p-1'", (stored,))
    await db.enqueue(
        "UPDATE space_post_comments SET edited_at=? WHERE id='c-1'", (stored,)
    )
    later = stamp_to_db(datetime(2026, 6, 1, 15, tzinfo=UTC))
    older = stamp_to_db(datetime(2026, 6, 1, 9, tzinfo=UTC))
    assert not await repo.edit("p-1", "stale", space_id="sp-1", edited_at=older)
    assert await repo.edit("p-1", "same day", space_id="sp-1", edited_at=later)
    assert not await repo.edit_comment("c-1", "stale", space_id="sp-1", edited_at=older)
    assert await repo.edit_comment("c-1", "same day", space_id="sp-1", edited_at=later)


# ── §25.6 sync pages: a seekable keyset cursor ───────────────────────────

# The query shapes from before the keyset rewrite, verbatim: the rewrite
# must page the same rows, in the same order, with the same cursors.
_OLD_POSTS_PAGE = (
    "SELECT rowid AS sync_rowid, id FROM space_posts"
    " WHERE space_id=? AND deleted=0{window}"
    " AND (? IS NULL OR rowid < ?) ORDER BY rowid DESC LIMIT ?"
)
_OLD_TOMBSTONES_PAGE = (
    "SELECT rowid AS sync_rowid, id FROM space_posts"
    " WHERE space_id=? AND deleted=1"
    " AND (? IS NULL OR rowid < ?) ORDER BY rowid DESC LIMIT ?"
)


async def _seed_interleaved(env, n: int, *, spaces: int = 2, big: bool = False) -> None:
    """``n`` posts spread round-robin over sp-1 and ``spaces - 1`` others
    (``big``: sp-1 takes two of every three, the others share the rest),
    every 4th one deleted, every 3rd one outside a 2025 retention window."""
    others = [f"sp-x{k}" for k in range(spaces - 1)]
    for sid in others:
        await env.db.enqueue(
            "INSERT INTO spaces(id, name, owner_instance_id,"
            " owner_username, identity_public_key) VALUES(?,?,?,?,?)",
            (sid, "Other", "inst-y", "alice", "ccdd" * 16),
        )
    ring = ["sp-1", *others]

    def _fill(conn):
        conn.executemany(
            "INSERT INTO space_posts(id, space_id, author, type, content,"
            " created_at, deleted) VALUES(?,?,?,?,?,?,?)",
            [
                (
                    f"kp-{i}",
                    (
                        ring[i % len(ring)]
                        if not big
                        else "sp-1"
                        if i % 3 != 2
                        else others[(i // 3) % len(others)]
                    ),
                    "uid-alice",
                    "text",
                    "x",
                    "2020-01-01 00:00:00" if i % 3 == 0 else "2026-01-01 00:00:00",
                    int(i % 4 == 0),
                )
                for i in range(n)
            ],
        )

    await env.db.transact(_fill)


async def _old_pages(env, sql: str, params: tuple, limit: int) -> list[list[str]]:
    pages, cursor = [], None
    while True:
        rows = await env.db.fetchall(sql, (*params, cursor, cursor, limit))
        pages.append([r["id"] for r in rows])
        if len(rows) < limit:
            return pages
        cursor = rows[-1]["sync_rowid"]


async def _new_pages(fetch, limit: int) -> list[list[str]]:
    pages, cursor = [], None
    while True:
        page, cursor = await fetch(cursor=cursor, limit=limit)
        pages.append([p.id for p in page])
        if cursor is None:
            return pages


@pytest.mark.parametrize("cutoff", [None, "2025-01-01 00:00:00"])
async def test_list_sync_page_pages_exactly_like_the_old_or_cursor(env, cutoff):
    await _seed_interleaved(env, 61)
    window = " AND datetime(created_at) >= datetime(?)" if cutoff else ""
    old = await _old_pages(
        env,
        _OLD_POSTS_PAGE.format(window=window),
        (env.space_id, *((cutoff,) if cutoff else ())),
        4,
    )
    new = await _new_pages(
        lambda **kw: env.repo.list_sync_page(env.space_id, cutoff=cutoff, **kw), 4
    )
    assert len(new) >= 3  # several pages
    assert new == old
    flat = [i for page in new for i in page]
    assert len(flat) == len(set(flat))  # no repeats
    rowid = {
        r["id"]: r["rowid"]
        for r in await env.db.fetchall("SELECT rowid, id FROM space_posts")
    }
    assert [rowid[i] for i in flat] == sorted((rowid[i] for i in flat), reverse=True)
    # No gaps: every live sp-1 post inside the window, nothing else.
    held = await env.db.fetchall(
        "SELECT id FROM space_posts WHERE space_id='sp-1' AND deleted=0"
        + (" AND created_at >= '2025'" if cutoff else "")
    )
    assert set(flat) == {r["id"] for r in held}


async def test_list_post_tombstones_page_pages_exactly_like_the_old_or_cursor(env):
    await _seed_interleaved(env, 61)
    old = await _old_pages(env, _OLD_TOMBSTONES_PAGE, (env.space_id,), 2)
    new = await _new_pages(
        lambda **kw: env.repo.list_post_tombstones_page(env.space_id, **kw), 2
    )
    assert len(new) > 3
    assert new == old
    held = await env.db.fetchall(
        "SELECT id FROM space_posts WHERE space_id='sp-1' AND deleted=1"
    )
    assert sorted(i for p in new for i in p) == sorted(r["id"] for r in held)


async def test_list_sync_page_first_page_starts_at_the_newest_row(env):
    """The sentinel first page starts at the very top of the table."""
    await _seed_interleaved(env, 9)
    page, cursor = await env.repo.list_sync_page(env.space_id, limit=2)
    # sp-1 holds the even ids; kp-8, kp-4 and kp-0 are deleted.
    assert [p.id for p in page] == ["kp-6", "kp-2"]
    assert cursor == await env.db.fetchval(
        "SELECT rowid FROM space_posts WHERE id='kp-2'"
    )
    page, cursor = await env.repo.list_sync_page(env.space_id, cursor=cursor, limit=2)
    assert (page, cursor) == ([], None)


_SYNC_PAGE_READS = {
    "posts": lambda env: env.repo.list_sync_page(env.space_id, limit=50),
    "posts-windowed": lambda env: env.repo.list_sync_page(
        env.space_id, cutoff="2025-01-01 00:00:00", limit=50
    ),
    "tombstones": lambda env: env.repo.list_post_tombstones_page(
        env.space_id, limit=50
    ),
    # Past the first page of an incremental run (more than ``limit``
    # changed): the keyset walk, never a re-sort of every changed row.
    "posts-since-page-2": lambda env: env.repo.list_sync_page(
        env.space_id, since=0, cursor=2**40, limit=50
    ),
    "tombstones-since-page-2": lambda env: env.repo.list_post_tombstones_page(
        env.space_id, since=0, cursor=2**40, limit=50
    ),
}

# The first page of an incremental run — the quiet check reads only this,
# every 30 min per (household, space), and usually finds nothing.
_FIRST_CHANGED_PAGE_READS = {
    "posts-since": lambda env, since: env.repo.list_sync_page(
        env.space_id, since=since, limit=50
    ),
    "tombstones-since": lambda env, since: env.repo.list_post_tombstones_page(
        env.space_id, since=since, limit=50
    ),
}


async def _big_space_among_many(env, *, stats: bool) -> None:
    await _seed_interleaved(env, 3000, spaces=50, big=True)
    await set_statistics(env.db, on=stats)


_KEYSET_SEEK = "idx_space_posts_sync_keyset (space_id=? AND deleted=? AND rowid<?)"


@pytest.mark.parametrize("stats", [False, True], ids=["no-stats", "optimized"])
@pytest.mark.parametrize("read", sorted(_SYNC_PAGE_READS))
async def test_a_big_space_among_many_seeks_the_keyset_index(env, read, stats):
    """A page of a big space walks ``idx_space_posts_sync_keyset`` down from
    the cursor and stops after ``limit`` rows — no temp B-tree over the
    whole space per page (that made a 40k-post export O(n²), ~1.1 s). With
    many spaces the planner's averages make the space look small, so
    statistics alone did not get here (migration 0152)."""
    await _big_space_among_many(env, stats=stats)
    plans = await query_plans(env.db, lambda: _SYNC_PAGE_READS[read](env))
    for plan in plans:
        assert "TEMP B-TREE" not in plan, plan
        assert _KEYSET_SEEK in plan, plan


@pytest.mark.parametrize("stats", [False, True], ids=["no-stats", "optimized"])
@pytest.mark.parametrize("read", sorted(_FIRST_CHANGED_PAGE_READS))
async def test_the_first_changed_page_reads_the_change_stamp_index(env, read, stats):
    """A quiet check or a small incremental run touches only the changed
    rows (``idx_space_posts_sync_seq``, ~0.1 ms) — the keyset index would
    walk the whole space (~7 ms for 40k posts) for every household, every
    round."""
    await _big_space_among_many(env, stats=stats)
    mark = await env.db.fetchval("SELECT max(sync_seq) FROM space_posts")
    plans = await query_plans(
        env.db, lambda: _FIRST_CHANGED_PAGE_READS[read](env, mark)
    )
    for plan in plans:
        assert "idx_space_posts_sync_seq (space_id=? AND sync_seq>?)" in plan, plan


@pytest.mark.parametrize("cutoff", [None, "2025-01-01 00:00:00"])
async def test_an_incremental_run_pages_exactly_like_the_old_or_cursor(env, cutoff):
    """First page by change stamp, later pages by the keyset: the same rows,
    order and cursors as the one old query."""
    await _seed_interleaved(env, 121)
    mark = await env.db.fetchval("SELECT sync_seq FROM space_posts WHERE id='kp-40'")
    window = " AND datetime(created_at) >= datetime(?)" if cutoff else ""
    old = await _old_pages(
        env,
        _OLD_POSTS_PAGE.format(window=window + " AND sync_seq > ?"),
        (env.space_id, *((cutoff,) if cutoff else ()), mark),
        4,
    )
    new = await _new_pages(
        lambda **kw: env.repo.list_sync_page(
            env.space_id, cutoff=cutoff, since=mark, **kw
        ),
        4,
    )
    assert len(new) >= 3
    assert new == old
    old_gone = await _old_pages(
        env,
        _OLD_TOMBSTONES_PAGE.replace(
            " AND (? IS NULL", " AND sync_seq > ? AND (? IS NULL"
        ),
        (env.space_id, mark),
        2,
    )
    new_gone = await _new_pages(
        lambda **kw: env.repo.list_post_tombstones_page(env.space_id, since=mark, **kw),
        2,
    )
    assert len(new_gone) >= 3
    assert new_gone == old_gone


async def test_a_small_space_among_many_pages_every_row_once(env):
    await _seed_interleaved(env, 3000, spaces=50, big=True)
    seen, cursor = [], None
    while True:
        page, cursor = await env.repo.list_sync_page("sp-x3", cursor=cursor, limit=3)
        seen.extend(p.id for p in page)
        if cursor is None:
            break
    held = await env.db.fetchall(
        "SELECT id FROM space_posts WHERE space_id='sp-x3' AND deleted=0"
        " ORDER BY rowid DESC"
    )
    assert len(held) > 6
    assert seen == [r["id"] for r in held]


# ── Comments: the same first-changed-page rule ───────────────────────────

_OLD_COMMENTS_PAGE = (
    "SELECT c.rowid AS sync_rowid, c.id FROM space_post_comments c"
    " JOIN space_posts p ON p.id = c.post_id"
    " WHERE p.space_id=? AND c.deleted=?{live} AND c.sync_seq > ?"
    " AND c.rowid > ? ORDER BY c.rowid LIMIT ?"
)


async def _seed_comments(env, posts: int, comments: int) -> None:
    """``posts`` posts over 5 spaces (sp-1 the big one) and ``comments``
    comments spread over them, every 5th deleted."""
    await _seed_interleaved(env, posts, spaces=5, big=True)

    def _fill(conn):
        conn.executemany(
            "INSERT INTO space_post_comments(id, post_id, author, type, content,"
            " created_at, deleted) VALUES(?,?,?,?,?,?,?)",
            [
                (
                    f"kc-{k}",
                    f"kp-{(k * 7) % posts}",
                    "uid-alice",
                    "text",
                    "c",
                    "2026-01-01 00:00:00",
                    int(k % 5 == 0),
                )
                for k in range(comments)
            ],
        )

    await env.db.transact(_fill)


@pytest.mark.parametrize("deleted", [False, True], ids=["live", "deleted"])
async def test_an_incremental_comments_run_pages_exactly_like_one_query(env, deleted):
    await _seed_comments(env, 120, 300)
    mark = await env.db.fetchval(
        "SELECT sync_seq FROM space_post_comments WHERE id='kc-60'"
    )
    old, cursor = [], None
    while True:
        rows = await env.db.fetchall(
            _OLD_COMMENTS_PAGE.format(live="" if deleted else " AND p.deleted=0"),
            (env.space_id, int(deleted), mark, cursor or 0, 3),
        )
        old.append([r["id"] for r in rows])
        if len(rows) < 3:
            break
        cursor = rows[-1]["sync_rowid"]
    new, cursor = [], None
    while True:
        page, cursor = await env.repo.list_comments_sync_page(
            env.space_id, deleted=deleted, since=mark, cursor=cursor, limit=3
        )
        new.append([c.id for c in page])
        if cursor is None:
            break
    assert len(new) >= 3
    assert new == old


@pytest.mark.parametrize("stats", [False, True], ids=["no-stats", "optimized"])
@pytest.mark.parametrize("deleted", [False, True], ids=["live", "deleted"])
async def test_a_quiet_comments_check_reads_the_change_stamps(env, stats, deleted):
    """First incremental page — all a quiet check reads: only the changed
    comments (``idx_space_post_comments_sync_seq``), never a walk of the
    space's posts (~10 ms) or of every comment (~0.4 ms per 6k)."""
    await _seed_comments(env, 600, 900)
    await set_statistics(env.db, on=stats)
    mark = await env.db.fetchval("SELECT max(sync_seq) FROM space_post_comments")
    first = await query_plans(
        env.db,
        lambda: env.repo.list_comments_sync_page(
            env.space_id, deleted=deleted, since=mark, limit=50
        ),
    )
    for plan in first:
        assert "idx_space_post_comments_sync_seq (sync_seq>?)" in plan, plan
    # Past the first page (many changed): the stamp index stays out — it
    # would re-sort every changed comment for every page.
    later = await query_plans(
        env.db,
        lambda: env.repo.list_comments_sync_page(
            env.space_id, deleted=deleted, since=0, cursor=1, limit=50
        ),
    )
    for plan in later:
        assert "idx_space_post_comments_sync_seq" not in plan, plan


async def test_expire_posts_soft_deletes_old_unexempt_posts_and_returns_them(env):
    """The retention prune: posts past the cutoff go as a soft_delete does
    (content and media cleared), returned as held before; an exempt type
    and a fresh post stay."""
    old = datetime.now(UTC) - timedelta(days=10)
    await env.repo.save(
        env.space_id,
        replace(
            _post("old"),
            created_at=old,
            type=PostType.IMAGE,
            media_url="api/media/a.webp",
        ),
    )
    await env.repo.save(
        env.space_id, replace(_post("old-poll"), created_at=old, type=PostType.POLL)
    )
    await env.repo.save(env.space_id, _post("fresh"))
    cutoff = (datetime.now(UTC) - timedelta(days=7)).strftime("%Y-%m-%d %H:%M:%S")
    expired = await env.repo.expire_posts(
        env.space_id, cutoff=cutoff, exempt_types={"poll"}
    )
    assert [p.id for p in expired] == ["old"]
    assert expired[0].media_url == "api/media/a.webp"
    _sid, gone = await env.repo.get("old")
    assert gone.deleted and gone.content is None and gone.media_url is None
    assert not (await env.repo.get("old-poll"))[1].deleted
    assert not (await env.repo.get("fresh"))[1].deleted
    # A second pass finds nothing left to expire.
    assert (
        await env.repo.expire_posts(env.space_id, cutoff=cutoff, exempt_types={"poll"})
        == []
    )


async def _child_counts(env, post_id: str) -> dict[str, int]:
    counts: dict[str, int] = {}
    for table, where in (
        ("space_posts", "id=?"),
        ("space_post_comments", "post_id=?"),
        ("space_polls", "post_id=?"),
        ("space_poll_options", "post_id=?"),
        (
            "space_poll_votes",
            "option_id IN (SELECT id FROM space_poll_options WHERE post_id=?)",
        ),
        ("space_schedule_slots", "post_id=?"),
        ("space_schedule_poll_meta", "post_id=?"),
    ):
        row = await env.db.fetchone(
            f"SELECT COUNT(*) AS n FROM {table} WHERE {where}", (post_id,)
        )
        counts[table] = row["n"]
    return counts


async def test_purge_posts_removes_the_posts_with_every_child(env):
    """A household that is not the owner expires a post by removing its
    copy outright — no tombstone, so nothing can travel — and its comments
    (replies too), poll and schedule rows go with it in the same
    transaction; nothing is left orphaned. Exempt, fresh and already
    deleted posts stay."""
    old = datetime.now(UTC) - timedelta(days=10)
    await env.repo.save(
        env.space_id,
        replace(_post("old"), created_at=old, media_url="api/media/a.webp"),
    )
    await env.repo.save(
        env.space_id, replace(_post("old-poll"), created_at=old, type=PostType.POLL)
    )
    await env.repo.save(env.space_id, replace(_post("old-gone"), created_at=old))
    await env.repo.soft_delete("old-gone", space_id=env.space_id)
    await env.repo.save(env.space_id, _post("fresh"))
    await env.repo.add_comment(_comment("c-1", "old"), space_id=env.space_id)
    await env.repo.add_comment(
        replace(_comment("c-2", "old"), parent_id="c-1"), space_id=env.space_id
    )
    for sql, params in (
        ("INSERT INTO space_polls(post_id, question) VALUES('old', 'q')", ()),
        (
            "INSERT INTO space_poll_options(id, post_id, text) VALUES('o-1', 'old', 'a')",
            (),
        ),
        (
            "INSERT INTO space_poll_votes(option_id, voter_user_id) VALUES('o-1', 'u')",
            (),
        ),
        (
            "INSERT INTO space_schedule_poll_meta(post_id, title) VALUES('old', 't')",
            (),
        ),
        (
            (
                "INSERT INTO space_schedule_slots(id, post_id, slot_date)"
                " VALUES('s-1', 'old', '2026-12-24')"
            ),
            (),
        ),
    ):
        await env.db.enqueue(sql, params)
    cutoff = (datetime.now(UTC) - timedelta(days=7)).strftime("%Y-%m-%d %H:%M:%S")

    picked = await env.repo.list_expired_posts(
        env.space_id, cutoff=cutoff, exempt_types={"poll"}, purgeable=True
    )
    assert [p.id for p in picked] == ["old"]
    # Only the ids asked for, and only while they still qualify.
    purged = await env.repo.purge_posts(
        env.space_id,
        ["old", "fresh", "old-poll", "old-gone"],
        cutoff=cutoff,
        exempt_types={"poll"},
    )

    assert [p.id for p in purged] == ["old"]
    assert purged[0].media_url == "api/media/a.webp"  # as held, for its files
    assert await env.repo.get("old") is None
    assert set((await _child_counts(env, "old")).values()) == {0}
    assert await env.db.fetchall("PRAGMA foreign_key_check") == []
    assert not (await env.repo.get("old-poll"))[1].deleted
    assert (await env.repo.get("old-gone"))[1].deleted  # a tombstone stays
    assert not (await env.repo.get("fresh"))[1].deleted
    assert (
        await env.repo.purge_posts(
            env.space_id, ["old"], cutoff=cutoff, exempt_types={"poll"}
        )
        == []
    )
    assert (
        await env.repo.list_expired_posts(
            env.space_id, cutoff=cutoff, exempt_types={"poll"}, purgeable=True
        )
        == []
    )


async def test_purge_posts_keeps_a_bazaar_listing_post(env):
    """A listing's post anchors the listing and, through it, the buyers'
    conversations (ON DELETE CASCADE): removing it would delete people's
    chats, so it is kept — when in doubt, delete less."""
    old = datetime.now(UTC) - timedelta(days=10)
    await env.repo.save(
        env.space_id, replace(_post("listing"), created_at=old, type=PostType.BAZAAR)
    )
    await env.db.enqueue(
        "INSERT INTO bazaar_listings(post_id, space_id, seller_user_id, mode,"
        " title, end_time, currency) VALUES('listing', ?, 'uid-alice', 'fixed',"
        " 'Bike', '2027-01-01T00:00:00+00:00', 'EUR')",
        (env.space_id,),
    )
    cutoff = (datetime.now(UTC) - timedelta(days=7)).strftime("%Y-%m-%d %H:%M:%S")
    assert (
        await env.repo.list_expired_posts(env.space_id, cutoff=cutoff, purgeable=True)
        == []
    )
    assert await env.repo.purge_posts(env.space_id, ["listing"], cutoff=cutoff) == []
    assert await env.repo.get("listing") is not None
