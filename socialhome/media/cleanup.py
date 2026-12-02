"""Fail-soft removal of a stored media file given its ``api/media/`` URL.

Several services own a media file 1:1 with a DB row (a DM message blob,
a gallery upload, …) and must delete the file when the row goes away —
otherwise blobs accumulate on disk forever. They all need the same
small, defensive operation: map the stored ``api/media/<filename>`` URL
to ``media_dir/<basename>`` and remove it without ever letting disk
state block the row deletion.

This helper is deliberately conservative — it only resolves the URL's
*basename* under ``media_dir`` (no path traversal) and swallows a
missing file / FS error.

A row's file name is not proof that the row owns the file: a blob can be
shared (feed-post media mirrored into a gallery system album), and a row
received from another household may name a file that belongs to another
row. Per-row delete paths therefore call :func:`unlink_unreferenced`,
which removes a file only once no remaining row references it.
:func:`unlink_media` is the raw primitive underneath. A space item (post,
comment, calendar event) — live, remote, channel or §25.6 tombstone
delete alike — goes through :func:`unlink_space_item_media`, which picks
the files the item may free and hands them to :func:`unlink_unreferenced`.
"""

from __future__ import annotations

import logging
import pathlib
from collections.abc import Iterable
from typing import TYPE_CHECKING

import aiofiles.os

from ..domain.media_constraints import TRANSIENT_DM_MEDIA_RE, space_media_ref
from ..domain.space_media_fields import item_media_urls

if TYPE_CHECKING:
    from ..repositories.media_reference_repo import AbstractMediaReferenceRepo

log = logging.getLogger(__name__)

#: Above this many files in one call, read the whole reference set once.
BATCH_REFERENCE_THRESHOLD: int = 8

#: Item types whose received files keep the name their sender chose (a
#: comment's picture without a hash, ``comment_media_ref``) instead of a
#: name bound to the sending household. Any member can name such a file —
#: one still in flight here, its row not landed yet — so a delete of one of
#: these items frees only its GFS copies, which this space's
#: ``space_media_refs`` rows prove are its own; the rest is the orphan
#: sweep's, past its grace.
SENDER_NAMED_RESOURCES: frozenset[str] = frozenset({"comments"})


def media_basename(media_url: str | None) -> str | None:
    """Resolve a stored ``api/media/<file>`` URL to its bare filename.

    Tolerates a leading ``/`` and a ``?query``. Returns ``None`` for an
    empty/``.``/``..`` value. Splitting on ``/`` guarantees the result has
    no path separator, so ``media_dir / basename`` can't escape media_dir.
    """
    if not media_url:
        return None
    name = media_url.rsplit("/", 1)[-1].split("?", 1)[0]
    if not name or name in (".", ".."):
        return None
    return name


async def unlink_media(media_dir: pathlib.Path, media_url: str | None) -> bool:
    """Best-effort delete of the local file backing ``media_url``.

    ``media_url`` is the stored ``api/media/<filename>`` form (a leading
    ``/`` and a ``?query`` are tolerated). Returns ``True`` iff a file
    was removed. Never raises: a missing file, an unresolvable URL, or a
    filesystem error is logged at debug and swallowed.
    """
    filename = media_basename(media_url)
    if filename is None:
        return False
    path = media_dir / filename
    try:
        await aiofiles.os.remove(path)
        return True
    except FileNotFoundError:
        return False
    except OSError as exc:  # pragma: no cover — defensive
        log.debug("unlink_media: failed to remove %s: %s", path, exc)
        return False


async def unlink_unreferenced(
    media_dir: pathlib.Path | None,
    refs: AbstractMediaReferenceRepo | None,
    media_urls: Iterable[str | None],
) -> int:
    """Delete each file in ``media_urls`` that no DB row still references.

    Call it *after* the owning row is gone (or its media columns cleared),
    so the only references left are other rows'. A freed name's
    ``space_media_refs`` row (where a GFS space file lives) is dropped too,
    file or not. Without a reference repo nothing is deleted — a file that
    might still be in use is kept, and the orphan sweep reclaims it once
    nothing points at it. Returns the
    number of files removed; never raises.
    """
    if media_dir is None or refs is None:
        return 0
    names: list[str] = []
    for url in media_urls:
        name = media_basename(url)
        # A DM transient is ``dm_gc``'s — never a row's, so a reference
        # check alone would always free it (the orphan sweep skips it too).
        if name is None or name in names or TRANSIENT_DM_MEDIA_RE.search(name):
            continue
        names.append(name)
    if not names:
        return 0
    try:
        if len(names) > BATCH_REFERENCE_THRESHOLD:
            # A retention sweep or a space purge: one full read beats a
            # per-file scan.
            live = await refs.referenced_basenames()
            unused = [n for n in names if n not in live]
        else:
            unused = [n for n in names if not await refs.is_referenced(n)]
    except Exception:
        # Cannot tell what is still in use — keep everything; the orphan
        # sweep reclaims it later.
        log.warning(
            "media cleanup: reference check failed; keeping files", exc_info=True
        )
        return 0
    if unused:
        try:
            # A freed GFS space file's descriptor (``space_media_refs``)
            # goes with it, and first — so nothing fetches the file back
            # between the two. One rule for every delete path; a row that
            # could not be dropped is the orphan sweep's.
            await refs.forget_space_media_refs(unused)
        except Exception:
            log.warning(
                "media cleanup: space media refs of freed files not dropped",
                exc_info=True,
            )
    removed = 0
    for name in unused:
        if await unlink_media(media_dir, name):
            removed += 1
    return removed


async def unlink_space_item_media(
    media_dir: pathlib.Path | None,
    refs: AbstractMediaReferenceRepo | None,
    space_id: str,
    resource: str,
    item: object,
) -> int:
    """Free the files a deleted space *item* of §25.6 *resource* showed.

    The one rule for every path that deletes a space item — the member's
    own delete, a remote or relayed one, a §25.6 tombstone: *item* is the
    row as held before the delete, and the call comes after it (and after
    the delete's events, so a mirrored gallery copy is gone first). Of the
    files the item's registry fields name, it may free its space files —
    never a name another receiving path owns (a DM or moment file, junk a
    legacy synced row kept; nor any file of a :data:`SENDER_NAMED_RESOURCES`
    item) — and the GFS reader copies (``sg-``) this space's
    ``space_media_refs`` name. :func:`unlink_unreferenced` then
    frees those nothing else names, their descriptor rows first.
    Returns the number of files removed; never raises.
    """
    if media_dir is None or refs is None:
        return 0
    urls = item_media_urls(resource, item)
    names = [n for n in map(media_basename, urls) if n]
    try:
        copies = await refs.gfs_copies_in_space(space_id, names)
    except Exception:
        # Cannot tell whose a copy is — keep the copies; the orphan sweep
        # reclaims them (and their rows) later.
        log.warning("media cleanup: space copy lookup failed", exc_info=True)
        copies = set()
    own_names = resource not in SENDER_NAMED_RESOURCES
    media = [
        u
        for u in urls
        if media_basename(u) in copies or (own_names and space_media_ref(u))
    ]
    return await unlink_unreferenced(media_dir, refs, media)
