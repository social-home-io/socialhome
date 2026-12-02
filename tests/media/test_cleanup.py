"""Tests for the fail-soft media-file unlink helper."""

import pathlib
from datetime import UTC, datetime
from types import SimpleNamespace

from socialhome.domain.post import Comment, CommentType
from socialhome.media.cleanup import (
    BATCH_REFERENCE_THRESHOLD,
    media_basename,
    unlink_media,
    unlink_space_item_media,
    unlink_unreferenced,
)


def test_media_basename_strips_prefix_and_query():
    assert media_basename("api/media/a.webp") == "a.webp"
    assert media_basename("/api/media/a.webp?v=3") == "a.webp"
    assert media_basename("bare.webp") == "bare.webp"


def test_media_basename_rejects_empty_and_traversal():
    assert media_basename(None) is None
    assert media_basename("") is None
    assert media_basename("api/media/..") is None


async def _touch(d: pathlib.Path, name: str) -> pathlib.Path:
    p = d / name
    p.write_bytes(b"x")
    return p


async def test_removes_existing_file(tmp_path):
    p = await _touch(tmp_path, "abc.webp")
    assert await unlink_media(tmp_path, "api/media/abc.webp") is True
    assert not p.exists()


async def test_tolerates_leading_slash_and_query(tmp_path):
    await _touch(tmp_path, "abc.webp")
    assert await unlink_media(tmp_path, "/api/media/abc.webp?v=2") is True
    assert not (tmp_path / "abc.webp").exists()


async def test_missing_file_is_noop(tmp_path):
    assert await unlink_media(tmp_path, "api/media/gone.webp") is False


async def test_none_and_empty_url(tmp_path):
    assert await unlink_media(tmp_path, None) is False
    assert await unlink_media(tmp_path, "") is False


async def test_no_path_traversal(tmp_path):
    # A file outside media_dir must never be reached — only the basename
    # is used, so this resolves to media_dir/passwd (which doesn't exist).
    outside = tmp_path.parent / "secret.txt"
    outside.write_bytes(b"keep me")
    assert await unlink_media(tmp_path, "api/media/../../secret.txt") is False
    assert outside.exists()


class _Refs:
    def __init__(self, *live: str) -> None:
        self.live = set(live)
        self.asked: list[str] = []
        self.forgotten: list[str] = []

    async def referenced_basenames(self) -> set[str]:
        return set(self.live)

    async def is_referenced(self, basename: str) -> bool:
        self.asked.append(basename)
        return basename in self.live

    async def forget_space_media_refs(self, names) -> None:
        self.forgotten.extend(names)


async def test_unlink_unreferenced_keeps_a_file_another_row_still_uses(tmp_path):
    shared = await _touch(tmp_path, "shared.webp")
    own = await _touch(tmp_path, "own.webp")
    refs = _Refs("shared.webp")
    removed = await unlink_unreferenced(
        tmp_path, refs, ["api/media/shared.webp", "/api/media/own.webp?v=1", None]
    )
    assert removed == 1
    assert shared.exists()
    assert not own.exists()
    assert refs.asked == ["shared.webp", "own.webp"]


async def test_unlink_unreferenced_keeps_files_without_a_reference_check(tmp_path):
    """No way to tell whether another row uses the file → keep it (the
    orphan sweep reclaims it once nothing does)."""
    p = await _touch(tmp_path, "abc.webp")
    assert await unlink_unreferenced(tmp_path, None, ["api/media/abc.webp"]) == 0
    assert p.exists()


async def test_unlink_unreferenced_without_a_media_dir_is_a_noop():
    assert await unlink_unreferenced(None, _Refs(), ["api/media/abc.webp"]) == 0


async def test_unlink_unreferenced_ignores_duplicates_and_bad_names(tmp_path):
    await _touch(tmp_path, "a.webp")
    refs = _Refs()
    removed = await unlink_unreferenced(
        tmp_path, refs, ["api/media/a.webp", "a.webp", "", "api/media/.."]
    )
    assert removed == 1
    assert refs.asked == ["a.webp"]


async def test_unlink_unreferenced_reads_the_reference_set_once_for_a_batch(tmp_path):
    names = [f"f{i}.webp" for i in range(BATCH_REFERENCE_THRESHOLD + 2)]
    for n in names:
        await _touch(tmp_path, n)
    refs = _Refs(names[0])
    removed = await unlink_unreferenced(
        tmp_path, refs, [f"api/media/{n}" for n in names]
    )
    assert removed == len(names) - 1
    assert refs.asked == []  # no per-file query
    assert (tmp_path / names[0]).exists()


async def test_unlink_unreferenced_keeps_files_when_the_check_fails(tmp_path):
    p = await _touch(tmp_path, "abc.webp")

    class _Broken(_Refs):
        async def is_referenced(self, basename: str) -> bool:
            raise RuntimeError("db gone")

    assert await unlink_unreferenced(tmp_path, _Broken(), ["api/media/abc.webp"]) == 0
    assert p.exists()


async def test_unlink_unreferenced_never_removes_a_dm_transient(tmp_path):
    """A DM transient (``.preview.webp`` / ``.part<N>`` / ``.assembled``)
    is ``dm_gc``'s: no row references it, so a reference check alone would
    remove it — skipped, as the orphan sweep skips it."""
    names = ["m1.preview.webp", "m2.part0003", "m3.assembled"]
    files = [await _touch(tmp_path, n) for n in names]
    removed = await unlink_unreferenced(
        tmp_path, _Refs(), [f"api/media/{n}" for n in names]
    )
    assert removed == 0
    assert all(f.exists() for f in files)


async def test_unlink_unreferenced_drops_the_descriptor_rows_of_freed_names(tmp_path):
    """A freed name's ``space_media_refs`` row goes with it — before its
    file, so nothing fetches the file back in between; a name another row
    still shows keeps its row (one rule for every delete path)."""
    await _touch(tmp_path, "sg-freed.webp")
    await _touch(tmp_path, "sg-shared.webp")

    class _Ordered(_Refs):
        async def forget_space_media_refs(self, names) -> None:
            for n in names:
                assert (tmp_path / n).exists()  # the row goes first
            await super().forget_space_media_refs(names)

    refs = _Ordered("sg-shared.webp")
    removed = await unlink_unreferenced(
        tmp_path, refs, ["api/media/sg-freed.webp", "api/media/sg-shared.webp"]
    )
    assert removed == 1
    assert refs.forgotten == ["sg-freed.webp"]


async def test_unlink_unreferenced_forgets_a_freed_name_without_a_file(tmp_path):
    """A reader copy never fetched here has a row but no file: the row
    still goes once nothing names it."""
    refs = _Refs()
    assert await unlink_unreferenced(tmp_path, refs, ["api/media/sg-x.webp"]) == 0
    assert refs.forgotten == ["sg-x.webp"]


async def test_unlink_unreferenced_forgets_nothing_when_the_check_fails(tmp_path):
    class _Broken(_Refs):
        async def is_referenced(self, basename: str) -> bool:
            raise RuntimeError("db gone")

    refs = _Broken()
    await unlink_unreferenced(tmp_path, refs, ["api/media/sg-x.webp"])
    assert refs.forgotten == []


async def test_unlink_unreferenced_still_frees_files_when_forgetting_fails(tmp_path):
    """A row that could not be dropped is the orphan sweep's; the file
    still goes."""
    p = await _touch(tmp_path, "sg-x.webp")

    class _Stuck(_Refs):
        async def forget_space_media_refs(self, names) -> None:
            raise RuntimeError("db busy")

    assert await unlink_unreferenced(tmp_path, _Stuck(), ["api/media/sg-x.webp"]) == 1
    assert not p.exists()


class _SpaceRefs(_Refs):
    """:class:`_Refs` plus the GFS reader copies one space's rows name."""

    def __init__(self, *live: str, copies: dict[str, set[str]] | None = None) -> None:
        super().__init__(*live)
        self.copies = copies or {}

    async def gfs_copies_in_space(self, space_id: str, names) -> set[str]:
        return {n for n in names if n in self.copies.get(space_id, set())}


def _comment(media_url: str | None) -> Comment:
    return Comment(
        id="c1",
        post_id="p1",
        author="u1",
        type=CommentType.IMAGE,
        created_at=datetime(2026, 12, 2, tzinfo=UTC),
        media_url=media_url,
    )


def _event(cover_url: str | None) -> SimpleNamespace:
    """A calendar event as the registry reads it (its ``cover_url``)."""
    return SimpleNamespace(cover_url=cover_url)


async def test_unlink_space_item_media_frees_the_files_the_item_showed(tmp_path):
    """The one helper every space item delete path calls: the item's
    registry fields name what goes, and a freed name's descriptor row goes
    with it."""
    p = await _touch(tmp_path, "c.webp")
    refs = _SpaceRefs()
    removed = await unlink_space_item_media(
        tmp_path, refs, "sp1", "calendar", _event("api/media/c.webp")
    )
    assert removed == 1
    assert not p.exists()
    assert refs.forgotten == ["c.webp"]


async def test_a_comment_delete_never_frees_a_name_its_sender_chose(tmp_path):
    """A received comment keeps the name its sender sent — any member could
    name a file still in flight here (its row not landed yet), then delete
    the comment. Only a GFS copy this space's descriptor rows prove is the
    comment's; the rest is the orphan sweep's, past its grace."""
    in_flight = await _touch(tmp_path, "sd-" + "ab" * 20 + ".webp")
    copy = await _touch(tmp_path, "sg-mine.webp")
    refs = _SpaceRefs(copies={"sp1": {"sg-mine.webp"}})
    await unlink_space_item_media(
        tmp_path, refs, "sp1", "comments", _comment(f"api/media/{in_flight.name}")
    )
    await unlink_space_item_media(
        tmp_path, refs, "sp1", "comments", _comment("api/media/sg-mine.webp")
    )
    assert in_flight.exists()
    assert not copy.exists()
    assert refs.forgotten == ["sg-mine.webp"]


async def test_unlink_space_item_media_frees_only_this_spaces_gfs_copies(tmp_path):
    """A GFS reader copy (``sg-``) is a reserved name: freed only when this
    space's ``space_media_refs`` name it, never another space's."""
    mine = await _touch(tmp_path, "sg-mine.webp")
    theirs = await _touch(tmp_path, "sg-theirs.webp")
    refs = _SpaceRefs(copies={"sp1": {"sg-mine.webp"}, "sp2": {"sg-theirs.webp"}})
    await unlink_space_item_media(
        tmp_path, refs, "sp1", "comments", _comment("api/media/sg-mine.webp")
    )
    await unlink_space_item_media(
        tmp_path, refs, "sp1", "comments", _comment("api/media/sg-theirs.webp")
    )
    assert not mine.exists()
    assert theirs.exists()
    assert refs.forgotten == ["sg-mine.webp"]


async def test_unlink_space_item_media_never_frees_another_paths_name(tmp_path):
    """A received item may name a DM or moment file: never its to free."""
    dm = await _touch(tmp_path, "dm-x.webp")
    removed = await unlink_space_item_media(
        tmp_path, _SpaceRefs(), "sp1", "comments", _comment("api/media/dm-x.webp")
    )
    assert removed == 0
    assert dm.exists()


async def test_unlink_space_item_media_keeps_files_another_row_uses(tmp_path):
    p = await _touch(tmp_path, "c.webp")
    refs = _SpaceRefs("c.webp")
    await unlink_space_item_media(
        tmp_path, refs, "sp1", "calendar", _event("api/media/c.webp")
    )
    assert p.exists()
    assert refs.forgotten == []


async def test_unlink_space_item_media_without_wiring_is_a_noop(tmp_path):
    p = await _touch(tmp_path, "c.webp")
    item = _comment("api/media/c.webp")
    assert (
        await unlink_space_item_media(None, _SpaceRefs(), "sp1", "comments", item) == 0
    )
    assert await unlink_space_item_media(tmp_path, None, "sp1", "comments", item) == 0
    assert p.exists()


async def test_unlink_space_item_media_keeps_copies_when_the_lookup_fails(tmp_path):
    """Cannot tell whether a copy is this space's: it stays (the orphan
    sweep's); the item's plain space files still go."""
    copy = await _touch(tmp_path, "sg-x.webp")

    class _Broken(_SpaceRefs):
        async def gfs_copies_in_space(self, space_id, names) -> set[str]:
            raise RuntimeError("db gone")

    removed = await unlink_space_item_media(
        tmp_path, _Broken(), "sp1", "comments", _comment("api/media/sg-x.webp")
    )
    assert removed == 0
    assert copy.exists()
