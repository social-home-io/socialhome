"""Delete media-dir files that no DB row references (orphans).

The per-delete cleanup paths (DM, gallery, posts, highlights, moments) catch
the common cases, but some files still leak — most notably media whose owning
row was removed by a *remote* federation event. This sweep is the backstop:
it lists the media dir, and deletes any file that

  1. is NOT referenced by any DB row (see ``AbstractMediaReferenceRepo``), AND
  2. is older than :data:`GRACE_SECONDS` (so in-flight uploads / freshly
     created rows whose commit races the sweep are never reaped), AND
  3. is NOT a transient DM intermediate (``*.preview.webp`` / ``*.part<NNNN>``
     / ``*.assembled*``) — those aren't in any ``media_url`` column and are
     owned by ``dm_gc``; sweeping them would clobber in-progress transfers.

Only top-level regular files are considered — sub-directories (the
``.partial/`` chunk staging area, the async-transcode ``transcode_src/``
source stash) are skipped entirely by :meth:`sweep_once`. Each has its own
pass, run by the scheduler alongside the top-level sweep each tick:
:meth:`sweep_transcode_src_once` for the transcode stash and
:meth:`sweep_partial_once` for chunk sets that never completed.

The same pass drops the ``space_media_refs`` rows (where a GFS space file
lives) that no row names any more and that are older than the grace window
(:meth:`MediaOrphanSweepService._forget_orphan_space_media_refs`): a delete
that leaves its files to this sweep (a space page's tombstone, a delete
whose cleanup failed) leaves its descriptors too, and a leftover row would have the
host's archive scan fetch the deleted item's file back from the GFS. Its
first pass also repairs the rows deletes leaked before.

Fail-soft: any per-file error is logged and skipped so one bad file never
aborts the pass.
"""

from __future__ import annotations

import logging
import pathlib
import stat
import time
from datetime import UTC, datetime
from typing import TYPE_CHECKING

import aiofiles.os

from ..domain.media_constraints import TRANSIENT_DM_MEDIA_RE
from ..repositories.media_reference_repo import AbstractMediaReferenceRepo
from .inbound_media_store import drop_parts

if TYPE_CHECKING:
    from ..repositories.media_transcode_repo import AbstractMediaTranscodeRepo

log = logging.getLogger(__name__)

#: Sub-directory of the media root holding async-transcode source blobs.
_TRANSCODE_SRC_DIRNAME = "transcode_src"

#: Files younger than this (by mtime) are never swept — guards in-flight
#: uploads and rows whose DB commit races a sweep pass.
GRACE_SECONDS: int = 24 * 60 * 60

#: Sub-directory of the media root holding in-flight chunk sets.
_PARTIAL_DIRNAME = ".partial"

#: A ``.partial/<key>/`` chunk set untouched this long is abandoned. Far
#: past the senders' retry horizon — ``MAX_ATTEMPTS`` (6) tries with
#: backoff capped at 30 min give up within a few hours — and every chunk
#: that lands refreshes the folder, so a transfer still in progress (even
#: a slow 4096-chunk one) is never hit.
PARTIAL_GRACE_SECONDS: int = 3 * 24 * 60 * 60

#: At most this many abandoned chunk sets are removed per pass.
PARTIAL_SWEEP_LIMIT: int = 200

#: Transient DM artifacts that aren't referenced by a ``media_url`` column.
#: ``dm_gc`` owns these; the sweep must leave them alone.
_SKIP_RE = TRANSIENT_DM_MEDIA_RE


class MediaOrphanSweepService:
    """One-pass sweep of unreferenced media files."""

    __slots__ = ("_grace", "_media_dir", "_refs", "_transcode")

    def __init__(
        self,
        *,
        media_dir: pathlib.Path,
        reference_repo: AbstractMediaReferenceRepo,
        grace_seconds: int = GRACE_SECONDS,
        media_transcode_repo: AbstractMediaTranscodeRepo | None = None,
    ) -> None:
        self._media_dir = media_dir
        self._refs = reference_repo
        self._grace = grace_seconds
        self._transcode = media_transcode_repo

    async def sweep_once(self, *, now: float | None = None) -> int:
        """Delete orphaned media files; return the count removed."""
        now = time.time() if now is None else now
        referenced = await self._refs.referenced_basenames()
        # Descriptor rows first, so nothing fetches a file back between the
        # two passes.
        referenced = await self._forget_orphan_space_media_refs(referenced, now)
        try:
            entries = await aiofiles.os.listdir(self._media_dir)
        except FileNotFoundError:
            return 0
        except OSError as exc:  # pragma: no cover — defensive
            log.warning("media-sweep: listdir failed: %s", exc)
            return 0

        removed = 0
        for name in entries:
            if name in referenced or _SKIP_RE.search(name):
                continue
            path = self._media_dir / name
            try:
                st = await aiofiles.os.stat(path)
                # Skip directories (e.g. the DM ``.partial/`` staging area)
                # and anything still within the grace window.
                if stat.S_ISDIR(st.st_mode):
                    continue
                if now - st.st_mtime < self._grace:
                    continue
                await aiofiles.os.remove(path)
                removed += 1
            except FileNotFoundError:
                continue
            except OSError as exc:  # pragma: no cover — defensive
                log.debug("media-sweep: could not remove %s: %s", path, exc)
        if removed:
            log.info("media-sweep: removed %d orphaned media file(s)", removed)
        return removed

    async def _forget_orphan_space_media_refs(
        self, referenced: set[str], now: float
    ) -> set[str]:
        """Drop the ``space_media_refs`` rows older than the grace window
        that no row names — the backstop of :func:`~socialhome.media.
        cleanup.unlink_unreferenced`'s drop, for deletes that never call it.
        The reference set is read again right before the delete, so a row
        an item started to show meanwhile stays. Returns the freshest
        reference set. Never raises.

        A dropped row is gone for good (unlike a swept file, which its row
        could fetch again): any new column or item type that shows a
        described file must join the reference registry
        (``media_reference_repo``) in the same change."""
        cutoff = datetime.fromtimestamp(now - self._grace, UTC).strftime(
            "%Y-%m-%d %H:%M:%S"
        )
        try:
            stale = await self._refs.stale_space_media_ref_names(cutoff)
            candidates = [n for n in stale if n not in referenced]
            if not candidates:
                return referenced
            referenced = await self._refs.referenced_basenames()
            orphans = [n for n in candidates if n not in referenced]
            await self._refs.forget_space_media_refs(orphans)
        except Exception:
            log.warning("media-sweep: space media refs not swept", exc_info=True)
            return referenced
        if orphans:
            log.info(
                "media-sweep: dropped %d space media ref(s) nothing names",
                len(orphans),
            )
        return referenced

    async def sweep_transcode_src_once(self, *, now: float | None = None) -> int:
        """Delete leaked async-transcode source blobs; return count removed.

        On upload the raw source bytes are stashed at
        ``media_dir/transcode_src/<uuid>.bin`` and a ``media_transcode_jobs``
        row referencing that path is enqueued. The scheduler deletes the temp
        source on success and on permanent failure, so a blob only leaks in a
        narrow crash window (written but the row never processed/cleaned).
        This pass reaps those: any ``transcode_src`` file no job row
        references and older than the grace window.

        No-op when the service was built without a transcode repo (so a caller
        that doesn't wire one stays inert).
        """
        if self._transcode is None:
            return 0
        now = time.time() if now is None else now
        src_dir = self._media_dir / _TRANSCODE_SRC_DIRNAME
        try:
            entries = await aiofiles.os.listdir(src_dir)
        except FileNotFoundError:
            return 0
        except OSError as exc:  # pragma: no cover — defensive
            log.warning("media-sweep: transcode_src listdir failed: %s", exc)
            return 0

        active = await self._transcode.active_source_paths()
        removed = 0
        for name in entries:
            path = src_dir / name
            if str(path) in active:
                continue
            try:
                st = await aiofiles.os.stat(path)
                if stat.S_ISDIR(st.st_mode):
                    continue
                if now - st.st_mtime < self._grace:
                    continue
                await aiofiles.os.remove(path)
                removed += 1
            except FileNotFoundError:
                continue
            except OSError as exc:  # pragma: no cover — defensive
                log.debug("media-sweep: could not remove %s: %s", path, exc)
        if removed:
            log.info("media-sweep: removed %d leaked transcode source(s)", removed)
        return removed

    async def sweep_partial_once(
        self,
        *,
        now: float | None = None,
        limit: int = PARTIAL_SWEEP_LIMIT,
    ) -> int:
        """Delete abandoned chunk sets under ``.partial/``; return the count.

        Each ``.partial/<key>/`` folder holds one in-flight transfer's
        parts (space and DM media, see :mod:`inbound_media_store`). A set
        that completes is removed by the chunk that assembles it; one that
        never completes — a retracted DM, a sender that gave up after its
        retries, an earlier attempt chunked for another tier, a crash —
        would otherwise stay forever. A folder goes once nothing in it
        (nor the folder itself) changed for :data:`PARTIAL_GRACE_SECONDS`;
        at most ``limit`` folders per pass.

        Symlinks are never followed: a ``.partial`` that is itself a link
        is left alone, a link inside it is aged by its own ``lstat`` and
        unlinked (its target untouched), and a folder's entries are never
        descended into (:func:`drop_parts`).
        """
        now = time.time() if now is None else now
        root = self._media_dir / _PARTIAL_DIRNAME
        try:
            if await aiofiles.os.path.islink(root):
                log.warning("media-sweep: %s is a symlink — not sweeping it", root)
                return 0
            names = await aiofiles.os.listdir(root)
        except FileNotFoundError:
            return 0
        except OSError as exc:  # pragma: no cover — defensive
            log.warning("media-sweep: .partial listdir failed: %s", exc)
            return 0
        removed = 0
        for name in names:
            if removed >= limit:
                break
            path = root / name
            try:
                newest = await _newest_mtime(path)
            except FileNotFoundError:
                continue
            except OSError as exc:  # pragma: no cover — defensive
                log.debug("media-sweep: could not stat %s: %s", path, exc)
                continue
            if now - newest < PARTIAL_GRACE_SECONDS:
                continue
            # Unlinks a symlink or a stray file without following it. A
            # folder holding something it won't descend into (a planted
            # sub-directory) stays — not counted, and said so.
            if await drop_parts(path):
                removed += 1
            else:
                log.warning("media-sweep: could not remove %s — left in place", path)
        if removed:
            log.info("media-sweep: removed %d abandoned chunk set(s)", removed)
        return removed


async def _newest_mtime(path: pathlib.Path) -> float:
    """The latest mtime of ``path`` and, for a real folder, of what it holds.

    ``lstat`` throughout: a symlink is aged by the link itself and never
    listed through, so nothing outside ``.partial`` is ever looked at.
    """
    st = await aiofiles.os.stat(path, follow_symlinks=False)
    newest = st.st_mtime
    if not stat.S_ISDIR(st.st_mode):
        return newest
    for entry in await aiofiles.os.listdir(path):
        try:
            entry_st = await aiofiles.os.stat(path / entry, follow_symlinks=False)
        except FileNotFoundError:
            continue
        newest = max(newest, entry_st.st_mtime)
    return newest
