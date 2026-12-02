"""Tests for SearchService — domain-event-driven indexing."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from socialhome.db.database import AsyncDatabase
from socialhome.domain.events import (
    PostCreated,
    PostDeleted,
    PostEdited,
    SpacePostCreated,
)
from socialhome.domain.post import Post, PostType
from socialhome.infrastructure.event_bus import EventBus
from socialhome.repositories.search_repo import (
    SCOPE_POST,
    SCOPE_SPACE_POST,
    SqliteSearchRepo,
)
from socialhome.services.search_service import SearchService


@pytest.fixture
async def env(tmp_dir):
    db = AsyncDatabase(tmp_dir / "t.db", batch_timeout_ms=10)
    await db.startup()
    bus = EventBus()
    repo = SqliteSearchRepo(db)
    svc = SearchService(bus, repo)
    svc.wire()
    yield svc, bus, repo
    await db.shutdown()


def _post(post_id: str, content: str) -> Post:
    return Post(
        id=post_id,
        author="u1",
        type=PostType.TEXT,
        content=content,
        created_at=datetime(2026, 4, 15, tzinfo=UTC),
    )


async def test_post_created_event_indexes_post(env):
    svc, bus, _ = env
    await bus.publish(PostCreated(post=_post("p1", "search me")))
    hits = await svc.search("search")
    assert len(hits) == 1
    assert hits[0].ref_id == "p1"


async def test_post_edited_event_replaces_index_entry(env):
    svc, bus, _ = env
    await bus.publish(PostCreated(post=_post("p1", "old text")))
    await bus.publish(PostEdited(post=_post("p1", "new text")))
    assert await svc.search("old") == []
    new_hits = await svc.search("new")
    assert len(new_hits) == 1


async def test_post_deleted_event_removes_index_entry(env):
    svc, bus, _ = env
    await bus.publish(PostCreated(post=_post("p1", "to be removed")))
    await bus.publish(PostDeleted(post_id="p1"))
    assert await svc.search("removed") == []


async def test_a_deleted_space_post_leaves_the_index(env):
    """A space post is indexed under the space scope, so its delete must
    drop that entry (it used to drop only the household-feed scope)."""
    svc, bus, _ = env
    await bus.publish(
        SpacePostCreated(post=_post("sp1", "secret recipe"), space_id="sp-A")
    )
    await bus.publish(PostDeleted(post_id="sp1", space_id="sp-A"))
    assert await svc.search("recipe") == []


async def test_remove_space_posts_drops_them_without_an_event(env):
    """The retention sweep clears expired space posts with no event: it
    hands their ids over and they leave search; others stay."""
    svc, bus, _ = env
    for pid in ("sp1", "sp2"):
        await bus.publish(
            SpacePostCreated(post=_post(pid, f"recipe {pid}"), space_id="sp-A")
        )
    await svc.remove_space_posts(["sp1"])
    assert [h.ref_id for h in await svc.search("recipe")] == ["sp2"]


async def test_space_post_created_indexes_with_space_scope(env):
    svc, bus, _ = env
    await bus.publish(
        SpacePostCreated(post=_post("sp1", "secret recipe"), space_id="sp-A")
    )
    hits = await svc.search("recipe")
    assert len(hits) == 1
    assert hits[0].scope == SCOPE_SPACE_POST
    assert hits[0].space_id == "sp-A"


async def test_search_filters_by_scope(env):
    svc, bus, _ = env
    await bus.publish(PostCreated(post=_post("p1", "needle in feed")))
    await bus.publish(
        SpacePostCreated(post=_post("sp1", "needle in space"), space_id="sp-A")
    )
    only_feed = await svc.search("needle", scope=SCOPE_POST)
    assert {h.ref_id for h in only_feed} == {"p1"}


async def test_post_with_empty_content_is_not_indexed(env):
    """File posts with no caption should be skipped — they have no text."""
    svc, bus, _ = env
    await bus.publish(PostCreated(post=_post("p1", "")))
    assert await svc.search("anything") == []


# ─── Page indexing (§18) ──────────────────────────────────────────────────


async def test_page_created_event_indexes_page(env):
    from socialhome.domain.events import PageCreated
    from socialhome.repositories.search_repo import SCOPE_PAGE

    svc, bus, _ = env
    await bus.publish(
        PageCreated(
            page_id="page-1",
            space_id=None,
            title="Grocery notes",
            content="flour sugar butter",
        )
    )
    hits = await svc.search("butter")
    assert len(hits) == 1
    assert hits[0].scope == SCOPE_PAGE
    assert hits[0].ref_id == "page-1"


async def test_page_updated_event_replaces_index_entry(env):
    from socialhome.domain.events import PageCreated, PageUpdated

    svc, bus, _ = env
    await bus.publish(
        PageCreated(
            page_id="page-2",
            space_id=None,
            title="t",
            content="original text",
        )
    )
    await bus.publish(
        PageUpdated(
            page_id="page-2",
            space_id=None,
            title="t",
            content="refreshed body",
        )
    )
    assert (await svc.search("original")) == []
    assert [h.ref_id for h in await svc.search("refreshed")] == ["page-2"]


async def test_page_deleted_event_removes_index_entry(env):
    from socialhome.domain.events import PageCreated, PageDeleted

    svc, bus, _ = env
    await bus.publish(
        PageCreated(
            page_id="page-3",
            space_id=None,
            title="t",
            content="doomed page",
        )
    )
    await bus.publish(PageDeleted(page_id="page-3"))
    assert (await svc.search("doomed")) == []


async def test_empty_page_not_indexed(env):
    from socialhome.domain.events import PageCreated

    svc, bus, _ = env
    await bus.publish(
        PageCreated(
            page_id="page-4",
            space_id=None,
            title="",
            content="",
        )
    )
    assert await svc.search("anything") == []


# ─── DM messages ──────────────────────────────────────────────────────────


async def test_dm_message_is_indexed_with_scope_message(env):
    from socialhome.domain.events import DmMessageCreated
    from socialhome.repositories.search_repo import SCOPE_MESSAGE

    svc, bus, _ = env
    await bus.publish(
        DmMessageCreated(
            conversation_id="c-1",
            message_id="m-1",
            sender_user_id="u1",
            sender_display_name="Anna",
            recipient_user_ids=("u2",),
            content="meet at the library tomorrow",
        )
    )
    hits = await svc.search("library")
    assert len(hits) == 1
    assert hits[0].scope == SCOPE_MESSAGE
    assert hits[0].ref_id == "m-1"


async def test_location_dm_indexes_label_not_coordinates(env):
    from socialhome.domain.events import DmMessageCreated

    svc, bus, _ = env
    for mid, content in (
        (
            "m-loc",
            '{"lat":52.3702,"lon":4.8952,"label":"Harbour cafe","accuracy_m":null}',
        ),
        ("m-nolabel", '{"lat":1.5,"lon":2.5,"label":null,"accuracy_m":null}'),
        ("m-bad", "not json"),
    ):
        await bus.publish(
            DmMessageCreated(
                conversation_id="c-1",
                message_id=mid,
                sender_user_id="u1",
                sender_display_name="Anna",
                recipient_user_ids=("u2",),
                content=content,
                message_type="location",
            )
        )
    hits = await svc.search("harbour")
    assert [h.ref_id for h in hits] == ["m-loc"]
    assert await svc.search("52.3702") == []
    assert await svc.search("lat") == []


async def test_empty_dm_message_not_indexed(env):
    from socialhome.domain.events import DmMessageCreated

    svc, bus, _ = env
    await bus.publish(
        DmMessageCreated(
            conversation_id="c-1",
            message_id="m-2",
            sender_user_id="u1",
            sender_display_name="Anna",
            recipient_user_ids=("u2",),
            content="",
        )
    )
    assert await svc.search("x") == []


async def test_a_deleted_or_pruned_message_leaves_the_index(env):
    from socialhome.domain.events import DmMessageCreated, DmMessageDeleted

    svc, bus, _ = env
    for mid, text in (("m-1", "library at noon"), ("m-2", "library at night")):
        await bus.publish(
            DmMessageCreated(
                conversation_id="c-1",
                message_id=mid,
                sender_user_id="u1",
                sender_display_name="Anna",
                recipient_user_ids=("u2",),
                content=text,
            )
        )
    await bus.publish(
        DmMessageDeleted(
            conversation_id="c-1",
            message_id="m-1",
            sender_user_id="u1",
            actor_user_id="u1",
        )
    )
    assert [h.ref_id for h in await svc.search("library")] == ["m-2"]
    await svc.remove_messages(["m-2"])
    assert await svc.search("library") == []


class _GalleryCount:
    """Stands in for GallerySearchService: the count a viewer may see."""

    def __init__(self, n: int) -> None:
        self.n = n
        self.calls: list[tuple[str, str]] = []

    async def count(self, q: str, *, user_id: str) -> int:
        self.calls.append((q, user_id))
        return self.n


async def test_gallery_rows_are_counted_through_the_gallery_only(env):
    svc, _bus, repo = env
    # A gallery caption in the index (migration 0141's triggers write it).
    await repo._db.enqueue(
        "INSERT INTO search_index(scope, ref_id, space_id, title, body)"
        " VALUES('gallery_item', 'g-1', NULL, '', 'secret beach')"
    )
    out = await svc.search_with_counts("beach", caller_user_id="u1")
    assert out == {"hits": [], "counts": {}}
    assert await svc.search("beach") == []

    gallery = _GalleryCount(3)
    svc.attach_gallery_search(gallery)  # type: ignore[arg-type]
    out = await svc.search_with_counts("beach", caller_user_id="u1")
    assert out["hits"] == []
    assert out["counts"] == {"gallery_item": 3}
    assert gallery.calls == [("beach", "u1")]
    # Nothing the viewer may see: no chip count at all.
    gallery.n = 0
    out = await svc.search_with_counts("beach", caller_user_id="u1")
    assert out["counts"] == {}
