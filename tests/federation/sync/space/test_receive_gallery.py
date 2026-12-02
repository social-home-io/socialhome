"""``receive_gallery``: gallery albums and items by §25.6 sync."""

from __future__ import annotations

import logging
from unittest.mock import AsyncMock

from socialhome.domain.events import (
    GalleryAlbumCreated,
    GalleryItemSynced,
    GalleryItemUploaded,
)
from socialhome.domain.gallery import GalleryAlbum
from socialhome.federation.pending_parent_buffer import (
    PARENT_GALLERY_ITEM,
    PendingParentBuffer,
)
from socialhome.federation.sync.space.stream_health import HeldBack
from tests.federation.sync.space.receiver_fakes import (
    _SYNC_REFS,
    _GfsMediaSink,
    _here,
    _send,
)


async def test_persist_album_failure_is_logged_not_swallowed(receiver, caplog):
    """A failing album insert must surface, not vanish.

    ``create_album`` is already ``ON CONFLICT DO NOTHING``, so a
    redelivered album never reaches the exception path — which means the
    old blanket ``except Exception: pass`` (commented "already exists")
    could only ever hide real failures. It hid #650 for as long as gallery
    sync has existed: a remotely-owned album violated
    ``owner_user_id REFERENCES users``, so members got image bytes and no
    rows.
    """
    r, _space_repo, _ = receiver
    r._gallery_repo.create_album = AsyncMock(side_effect=RuntimeError("boom"))

    held_back = HeldBack()
    with caplog.at_level(logging.WARNING, logger="socialhome"):
        await r._persist_album(
            {"id": "al-1", "space_id": "sp-1", "name": "Holiday", "is_system": 0},
            "sp-1",
            from_host=True,
            held_back=held_back,
            provider="peer-a",
        )

    assert "gallery album al-1" in caplog.text
    # Nor does it count as stored: a failure, never a forgivable hold.
    assert held_back.failed and held_back.count == 0


async def test_persist_gallery_item_failure_is_logged_not_swallowed(receiver, caplog):
    """Same for items — a missing parent album must not be silent."""
    r, _space_repo, _ = receiver
    r._gallery_repo.create_item_in_space = AsyncMock(side_effect=RuntimeError("boom"))
    held_back = HeldBack()

    with caplog.at_level(logging.WARNING, logger="socialhome"):
        await r._persist_gallery_item(
            {
                "id": "it-1",
                "album_id": "al-missing",
                "uploaded_by": "u-remote",
                "item_type": "photo",
                "url": "/api/media/a.webp",
                "thumbnail_url": "/api/media/t.webp",
                "width": 10,
                "height": 10,
            },
            "sp-1",
            held_back,
        )

    assert "gallery item it-1" in caplog.text
    assert held_back.failed and held_back.count == 0


async def test_gallery_album_then_item(setup):
    r, c, kp = setup
    await _send(
        r,
        kp,
        "gallery",
        [
            {
                "kind": "album",
                "id": "a-1",
                "space_id": "sp-1",
                "owner_user_id": "u-1",
                "name": "Trip",
            },
            {
                "kind": "item",
                "id": "i-1",
                "album_id": "a-1",
                "uploaded_by": "u-1",
                "item_type": "photo",
                "url": "/m/x.jpg",
                "thumbnail_url": "/m/x-thumb.jpg",
                "width": 1024,
                "height": 768,
            },
        ],
    )
    assert len(c.gallery_albums) == 1 and c.gallery_albums[0].id == "a-1"
    assert len(c.gallery_items) == 1 and c.gallery_items[0].id == "i-1"
    assert c.item_edits == []  # a new item: nothing to edit


def _item_record(**over) -> dict:
    record = {
        "kind": "item",
        "id": "i-1",
        "album_id": "a-1",
        "uploaded_by": "u-1",
        "item_type": "photo",
        "url": "/m/x.jpg",
        "thumbnail_url": "/m/x-thumb.jpg",
    }
    return {**record, **over}


async def test_a_held_gallery_item_takes_the_hosts_caption_day_and_album(setup):
    """v_79 (sync line 79): an item held here takes the host's caption, day
    taken and album — the edits a household below v_79 was never sent live
    reach it with one full stream once it upgrades."""
    r, c, kp = setup
    albums = [
        {
            "kind": "album",
            "id": a,
            "space_id": "sp-1",
            "owner_user_id": "u-1",
            "name": a,
        }
        for a in ("a-1", "a-2")
    ]
    await _send(r, kp, "gallery", [*albums, _item_record()])
    assert c.item_edits == []

    await _send(
        r,
        kp,
        "gallery",
        [_item_record(album_id="a-2", caption="  Lake  ", taken_at="2026-07-12")],
    )
    assert c.item_edits == [
        ("i-1", {"caption": "Lake", "taken_at": "2026-07-12"}, "a-2"),
    ]


async def test_a_held_gallery_item_skips_a_value_the_local_rules_refuse(setup):
    r, c, kp = setup
    album = {"kind": "album", "id": "a-1", "space_id": "sp-1", "owner_user_id": "u-1"}
    await _send(r, kp, "gallery", [{**album, "name": "A"}, _item_record()])
    await _send(
        r, kp, "gallery", [_item_record(caption="x" * 301, taken_at="12.07.2026")]
    )
    # Neither value is stored; the item stays in its album.
    assert c.item_edits == []


async def test_gallery_album_lands_in_the_synced_space_not_the_records(setup):
    """A record's own ``space_id`` (another space, or none = household
    gallery) is untrusted: the album is filed under the stream's space."""
    r, c, kp = setup
    await _send(
        r,
        kp,
        "gallery",
        [
            {"kind": "album", "id": "a-x", "space_id": "sp-other", "name": "X"},
            {"kind": "album", "id": "a-y", "space_id": None, "name": "Y"},
        ],
    )
    assert [a.space_id for a in c.gallery_albums] == ["sp-1", "sp-1"]


async def test_a_synced_album_deleted_here_is_not_brought_back(setup):
    """A sync from a household that missed the delete re-sends the album and
    its items; neither comes back."""
    r, c, kp = setup
    c.deleted_albums.add(("sp-1", "a-gone"))
    await _send(
        r,
        kp,
        "gallery",
        [
            {"kind": "album", "id": "a-gone", "owner_user_id": "u-1", "name": "G"},
            {
                "kind": "item",
                "id": "i-gone",
                "album_id": "a-gone",
                "uploaded_by": "u-1",
                "thumbnail_url": "api/media/g.webp",
            },
            {"kind": "album", "id": "a-kept", "owner_user_id": "u-1", "name": "K"},
        ],
    )
    assert [a.id for a in c.gallery_albums] == ["a-kept"]
    assert c.gallery_items == []


async def test_synced_item_media_references_are_normalised(setup):
    r, c, kp = setup
    await _send(
        r,
        kp,
        "gallery",
        [
            {
                "kind": "item",
                "id": "i-n",
                "album_id": "a-1",
                "uploaded_by": "u-1",
                "url": "https://elsewhere.example/x.webp",
                "thumbnail_url": "/api/media/t.webp?sig=1",
            },
        ],
    )
    item = c.gallery_items[0]
    assert (item.url, item.thumbnail_url) == ("", _here("t.webp"))


async def test_an_album_the_stream_creates_releases_what_waited_for_it(setup, bus):
    """F7: a gallery item that reached us live before its album waits in
    the parent-wait buffer; an album this stream creates announces itself
    (never echoed: it names its provider), so the item replays. An album
    held here already announces nothing."""
    r, _c, kp = setup
    seen: list[GalleryAlbumCreated] = []

    async def _keep(event: GalleryAlbumCreated) -> None:
        seen.append(event)

    bus.subscribe(GalleryAlbumCreated, _keep)
    album = {"kind": "album", "id": "a-1", "owner_user_id": "u-1", "name": "Trip"}
    await _send(r, kp, "gallery", [album])
    assert [(e.album_id, e.space_id, e.owner_id) for e in seen] == [
        ("a-1", "sp-1", "u-1")
    ]
    assert seen[0].origin_instance_id is not None
    await _send(r, kp, "gallery", [album])
    assert len(seen) == 1


async def test_an_album_insert_that_lands_nothing_announces_nothing(
    setup, bus, monkeypatch
):
    """Fable F7 m2: ``create_album`` is ``ON CONFLICT DO NOTHING`` — an id
    held as another space's deleted row inserts nothing, so nothing is
    announced (no phantom SPA frame, no replay of what waits on it)."""
    r, _c, kp = setup
    seen: list[GalleryAlbumCreated] = []

    async def _keep(event: GalleryAlbumCreated) -> None:
        seen.append(event)

    async def _conflict(album) -> None:
        return None

    bus.subscribe(GalleryAlbumCreated, _keep)
    monkeypatch.setattr(r._gallery_repo, "create_album", _conflict)
    album = {"kind": "album", "id": "a-1", "owner_user_id": "u-1", "name": "Trip"}
    await _send(r, kp, "gallery", [album])
    assert seen == []


async def test_an_item_the_stream_creates_releases_the_edits_held_for_it(setup, bus):
    """An edit or a delete of a photo not held here waits for the photo
    (``gallery_item`` hold); a photo a §25.6 stream inserts announces
    itself with :class:`GalleryItemSynced`, so the held edit replays. It
    is never :class:`GalleryItemUploaded`: catch-up history fires no "new
    photos" notification, no live frame and no fan-out. A redelivered
    item announces nothing."""
    r, _c, kp = setup
    buffer = PendingParentBuffer()
    buffer.attach_bus(bus)
    replayed: list[str] = []
    uploaded: list[GalleryItemUploaded] = []
    synced: list[GalleryItemSynced] = []

    async def _replay() -> None:
        replayed.append("edit")

    async def _keep_uploaded(event: GalleryItemUploaded) -> None:
        uploaded.append(event)

    async def _keep_synced(event: GalleryItemSynced) -> None:
        synced.append(event)

    bus.subscribe(GalleryItemUploaded, _keep_uploaded)
    bus.subscribe(GalleryItemSynced, _keep_synced)
    assert buffer.hold(
        space_id="sp-1",
        kind=PARENT_GALLERY_ITEM,
        parent_id="i-1",
        token="t-1",
        sender="peer-b",
        size=100,
        replay=_replay,
        label="SPACE_GALLERY_ITEM_UPDATED",
    )
    album = {"kind": "album", "id": "a-1", "owner_user_id": "u-1", "name": "Trip"}
    item = {
        "kind": "item",
        "id": "i-1",
        "album_id": "a-1",
        "uploaded_by": "u-1",
        "thumbnail_url": "api/media/t.webp",
    }
    await _send(r, kp, "gallery", [album, item])
    assert replayed == ["edit"]
    assert [(e.item_id, e.album_id, e.space_id) for e in synced] == [
        ("i-1", "a-1", "sp-1")
    ]
    assert uploaded == []
    # Redelivered: the row is held already — nothing announced.
    await _send(r, kp, "gallery", [album, item])
    assert len(synced) == 1
    assert replayed == ["edit"]
    assert uploaded == []


async def test_whether_an_item_is_new_comes_from_the_insert_itself(setup, bus):
    """A member's stream does not read each item before inserting it: the
    insert says whether it landed a row. A real insert announces
    :class:`GalleryItemSynced` once; a redelivery announces nothing."""
    r, c, _kp = setup
    c.gallery_albums.append(
        GalleryAlbum(id="a-1", space_id="sp-1", owner_user_id="u-1", name="Trip")
    )
    reads: list[str] = []

    async def _counting_get_item(item_id):
        reads.append(item_id)

    r._gallery_repo.get_item = _counting_get_item
    synced: list[GalleryItemSynced] = []

    async def _keep_synced(event: GalleryItemSynced) -> None:
        synced.append(event)

    bus.subscribe(GalleryItemSynced, _keep_synced)
    item = {
        "id": "i-1",
        "album_id": "a-1",
        "uploaded_by": "u-1",
        "thumbnail_url": "api/media/t.webp",
    }
    for _ in range(2):  # the second is a redelivery
        assert await r._persist_gallery_item(
            dict(item), "sp-1", HeldBack(), from_host=False, provider="peer-b"
        )
    assert [(e.item_id, e.space_id) for e in synced] == [("i-1", "sp-1")]
    assert [i.id for i in c.gallery_items] == ["i-1"]
    assert reads == []


async def test_an_item_naming_another_spaces_album_announces_nothing(setup, bus):
    """A member's stream whose item names an album held here for ANOTHER
    space lands nothing (the insert refuses it) — so no
    :class:`GalleryItemSynced`: nothing held for that id in this space is
    released by a row that never landed."""
    r, c, _kp = setup
    c.gallery_albums.append(
        GalleryAlbum(id="a-x", space_id="sp-other", owner_user_id="u-1", name="X")
    )
    synced: list[GalleryItemSynced] = []

    async def _keep_synced(event: GalleryItemSynced) -> None:
        synced.append(event)

    bus.subscribe(GalleryItemSynced, _keep_synced)
    item = {
        "id": "i-x",
        "album_id": "a-x",
        "uploaded_by": "u-1",
        "thumbnail_url": "api/media/t.webp",
    }
    assert not await r._persist_gallery_item(
        item, "sp-1", HeldBack(), from_host=False, provider="peer-b"
    )
    assert synced == []
    assert c.gallery_items == []


async def test_a_held_delete_the_insert_releases_keeps_no_media(setup, bus):
    """M-3: a delete that reached us live before the photo waits for it; the
    photo's §25.6 insert releases it (``GalleryItemSynced``), which deletes
    the photo again. Its described files must then not be kept (no
    ``space_media_refs`` row, no prefetch of a file nothing shows): the
    release runs before the media is kept, and a photo gone after it keeps
    nothing."""
    r, c, kp = setup
    sink = _GfsMediaSink()
    r.attach_gfs_media(sink)
    buffer = PendingParentBuffer()
    buffer.attach_bus(bus)

    async def _replay_delete() -> None:
        c.gallery_items[:] = [i for i in c.gallery_items if i.id != "i-1"]

    assert buffer.hold(
        space_id="sp-1",
        kind=PARENT_GALLERY_ITEM,
        parent_id="i-1",
        token="t-1",
        sender="peer-b",
        size=100,
        replay=_replay_delete,
        label="SPACE_GALLERY_ITEM_DELETED",
    )
    album = {"kind": "album", "id": "a-1", "owner_user_id": "u-1", "name": "Trip"}
    item = {
        "kind": "item",
        "id": "i-1",
        "album_id": "a-1",
        "uploaded_by": "u-1",
        "url": "api/media/a.webp",
        "media_refs": _SYNC_REFS,
    }
    await _send(r, kp, "gallery", [album, item])
    assert c.gallery_items == []
    assert sink.kept == []
    # Without a held delete the same photo keeps its files.
    await _send(r, kp, "gallery", [{**item, "id": "i-2"}])
    assert [i.id for i in c.gallery_items] == ["i-2"]
    assert sink.kept == [{"a.webp": "sg-a.webp"}]
