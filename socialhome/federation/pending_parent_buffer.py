"""Space items held until the post (or parent comment) they reference lands.

A poll waits the same way: its definition (``SPACE_POLL_CREATED``) for its
post, and a vote or a close for the poll itself (:data:`PARENT_POLL`,
released on :class:`~socialhome.domain.events.PollCreated`) — a vote from
one household routinely reaches a third before the author's definition.
A gallery item waits for its album (:data:`PARENT_ALBUM`, released on
:class:`~socialhome.domain.events.GalleryAlbumCreated`) — an album made while
a member household was offline sits in the sender's outbox while the item
uploaded into it right after reaches that household first. An edit or a
delete of a gallery item not held here waits for that item itself
(:data:`PARENT_GALLERY_ITEM`, released on
:class:`~socialhome.domain.events.GalleryItemUploaded`, or
:class:`~socialhome.domain.events.GalleryItemSynced` for an item a §25.6
stream inserts) — not for the album
it names: a move names only its new album, and the album's share of the
buffer may be full. A replayed create publishes ``GalleryItemUploaded``, so
the drain replays its edits and deletes right after it.

A comment, a reaction, an edit or a delete names the row it hangs off — the
post, or for a reply the parent comment. With several delivery paths per
space (direct federation, ``SPACE_ROUTED``, the host's relay of a member's
write, the v_49 member publish over one or more GFSs, a private space's
opaque channel, §25.6 sync) the item routinely overtakes its parent: a
member's comment reaches the host over the direct path before the post
comes back over a GFS, or a household that just came back online hears the
comment live before the catch-up carries the post. Refusing it then loses
it on that household for good when the post later arrives live (nothing
resends a write that was answered ``ok``).

:class:`PendingParentBuffer` holds such an item and replays it when the
parent lands — on :class:`~socialhome.domain.events.SpacePostCreated`,
:class:`~socialhome.domain.events.SpacePostSynced` (a post) or
:class:`~socialhome.domain.events.CommentAdded` /
:class:`~socialhome.domain.events.SpaceCommentSynced` (a parent comment). The
replay is the caller's own closure and re-runs the item's door from the top
(the §24.11 post-decrypt gates and the handler for a federated event; the
decrypt, writer-cert, author-signature and roster checks for a
``space_item``), so every authorship and writer check is taken again with
the parent in place.

Only an **absent** parent is waited for. A parent held here as a deleted
row (a tombstone) or in another space is a refusal, never a hold — the
caller checks before it holds. A parent that never arrives drops the item
when its entry expires, logged at DEBUG. Bounded the same way as the seat
buffer (:class:`~socialhome.federation.bounded_hold.BoundedHold`): entries,
entries per sending household, entries per parent, entries per parent from
one origin household (:data:`DEFAULT_MAX_PER_KEY_PER_SENDER` — one
household cannot crowd the others' items for a parent out), bytes, bytes per
sending household, bytes per item, TTL. The per-parent share counts the
item's **verified origin** (``share_key``): the household whose signature
the inbound path checked — a ``space_item``'s signed origin, a
``SPACE_ROUTED`` inner's signed ``path[0]``, a ``SPACE_ITEM``'s proven
origin, a direct envelope's signer — so a host or mesh relay passing on many
members' items for one parent is not held to one household's 16. Where the
item carries no origin of its own that anyone verified (the host's §25.6
resume / §319.6 resync replay of a member's row and a moderation release,
both sent as ``from_instance`` = the relaying household; an authority
notice on the opaque channel, charged to the host) the share falls back to
the sending household. The per-sender totals always charge the sender. Each entry is charged its payload plus a
fixed :data:`ENTRY_OVERHEAD_BYTES` for the closure and token it keeps.

**Replays drain iteratively.** A replayed comment lands and publishes
:class:`~socialhome.domain.events.CommentAdded`, which releases the replies
held for it — from inside the outer replay. Doing that recursively would
nest one replay per thread level (a long reply chain overflows the stack
and loses the rest), so the outermost :meth:`PendingParentBuffer.release`
owns a work queue: a release made while a drain is running only enqueues
its parent, and the drain loop replays it next.
"""

from __future__ import annotations

import logging
import time
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING

from ..domain.events import (
    CommentAdded,
    GalleryAlbumCreated,
    GalleryItemSynced,
    GalleryItemUploaded,
    PollCreated,
    SpaceCommentSynced,
    SpacePostCreated,
    SpacePostSynced,
)
from .bounded_hold import BoundedHold, HoldKey

if TYPE_CHECKING:
    from ..infrastructure.event_bus import EventBus

log = logging.getLogger(__name__)

#: The parent kinds an item may wait for.
PARENT_POST = "post"
PARENT_COMMENT = "comment"
#: The reply poll of a post, keyed by the post's id.
PARENT_POLL = "poll"
#: The space gallery album a gallery item is uploaded into.
PARENT_ALBUM = "album"
#: The space gallery item an edit or a delete names.
PARENT_GALLERY_ITEM = "gallery_item"
_PARENT_KINDS = (
    PARENT_POST,
    PARENT_COMMENT,
    PARENT_POLL,
    PARENT_ALBUM,
    PARENT_GALLERY_ITEM,
)

#: Defaults — long enough for a host coming back online to hear the post
#: over another path, small against a flood.
DEFAULT_TTL_SECONDS = 600.0
DEFAULT_MAX_ENTRIES = 512
DEFAULT_MAX_PER_KEY = 64
#: One household's share of one parent's slots: a quarter, so a household
#: flooding junk at a parent leaves 48 slots to the others (at least three
#: more households fill theirs), while 16 items from one household waiting
#: on the same parent within the TTL is already a burst (what does not fit
#: is refused as before and heals on the next §25.6 sync). For every kind.
DEFAULT_MAX_PER_KEY_PER_SENDER = DEFAULT_MAX_PER_KEY // 4
DEFAULT_MAX_PER_SENDER = 128
DEFAULT_MAX_BYTES = 4 * 1024 * 1024
#: One household's share of the byte budget — so no single sender can fill
#: the shared bytes even below its entry cap.
DEFAULT_MAX_BYTES_PER_SENDER = DEFAULT_MAX_BYTES // 8
#: A held item larger than this is not held (a comment frame is a few KiB).
DEFAULT_MAX_ITEM_BYTES = 64 * 1024
#: Charged on top of each item's payload: the replay closure, the token and
#: the bookkeeping record it keeps alive.
ENTRY_OVERHEAD_BYTES = 512

#: Re-runs the held item's door from the top. Never expected to raise.
Replay = Callable[[], Awaitable[None]]


class AwaitingParent(Exception):
    """An item's parent row is not held here at all (not deleted, not in
    another space — simply absent). Raised by an apply step that cannot
    replay itself; its caller holds the whole frame in the buffer."""

    def __init__(self, kind: str, parent_id: str) -> None:
        super().__init__(f"{kind} {parent_id} not held here yet")
        self.kind = kind
        self.parent_id = parent_id


@dataclass(slots=True, frozen=True)
class _Waiting:
    """Buffer-local record (never leaves this module)."""

    replay: Replay
    label: str


class PendingParentBuffer:
    """Bounded, expiring hold for space items waiting on their parent row."""

    __slots__ = ("_draining", "_hold", "_queue")

    def __init__(
        self,
        *,
        ttl_seconds: float = DEFAULT_TTL_SECONDS,
        max_entries: int = DEFAULT_MAX_ENTRIES,
        max_per_key: int = DEFAULT_MAX_PER_KEY,
        max_per_sender: int = DEFAULT_MAX_PER_SENDER,
        max_per_key_per_sender: int = DEFAULT_MAX_PER_KEY_PER_SENDER,
        max_bytes: int = DEFAULT_MAX_BYTES,
        max_bytes_per_sender: int = DEFAULT_MAX_BYTES_PER_SENDER,
        max_item_bytes: int = DEFAULT_MAX_ITEM_BYTES,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._hold: BoundedHold[_Waiting] = BoundedHold(
            ttl_seconds=ttl_seconds,
            max_entries=max_entries,
            max_per_key=max_per_key,
            max_per_sender=max_per_sender,
            max_per_key_per_sender=max_per_key_per_sender,
            max_bytes=max_bytes,
            max_bytes_per_sender=max_bytes_per_sender,
            max_entry_bytes=max_item_bytes + ENTRY_OVERHEAD_BYTES,
            clock=clock,
            on_expire=_log_expired,
        )
        #: Parents that landed while a drain was running (see the module
        #: docstring) — replayed by that drain, never recursively.
        self._queue: deque[HoldKey] = deque()
        self._draining = False

    def __len__(self) -> int:
        return len(self._hold)

    def purge(self) -> None:
        """Drop every expired entry now (also done on each hold / release)."""
        self._hold.purge()

    def attach_bus(self, bus: EventBus) -> None:
        """Replay held items when their parent lands."""
        bus.subscribe(SpacePostCreated, self._on_post_created)
        bus.subscribe(SpacePostSynced, self._on_post_synced)
        bus.subscribe(CommentAdded, self._on_comment_added)
        bus.subscribe(SpaceCommentSynced, self._on_comment_synced)
        bus.subscribe(PollCreated, self._on_poll_created)
        bus.subscribe(GalleryAlbumCreated, self._on_album_created)
        bus.subscribe(GalleryItemUploaded, self._on_gallery_item_uploaded)
        bus.subscribe(GalleryItemSynced, self._on_gallery_item_synced)

    def hold(
        self,
        *,
        space_id: str,
        kind: str,
        parent_id: str,
        token: str,
        sender: str,
        size: int,
        replay: Replay,
        label: str,
        share_key: str | None = None,
    ) -> bool:
        """Hold ``replay`` until ``kind`` ``parent_id`` lands in ``space_id``.

        ``token`` identifies the delivery (a second copy of the same item
        over another GFS takes no second slot — a short digest, not the
        payload); ``sender`` is the household the per-sender caps charge;
        ``share_key`` the item's verified origin household, which the
        per-parent share counts (``None`` — no verified origin — counts
        ``sender``); ``size`` the bytes the replay keeps alive (the frame or payload),
        charged with :data:`ENTRY_OVERHEAD_BYTES` on top. ``False`` when it
        cannot be held — the caller then refuses the item as before."""
        if not space_id or not parent_id or kind not in _PARENT_KINDS:
            return False
        if self._hold.hold(
            (space_id, kind, parent_id),
            _Waiting(replay, label),
            token=token,
            sender=sender,
            size=size + ENTRY_OVERHEAD_BYTES,
            share_key=share_key,
        ):
            log.debug(
                "%s: %s %s not held here yet — holding until it lands",
                label,
                kind,
                parent_id,
            )
            return True
        log.info(
            "%s: parent-wait buffer is full — not holding (waits on %s %s)",
            label,
            kind,
            parent_id,
        )
        return False

    async def release(self, *, space_id: str, kind: str, parent_id: str) -> int:
        """``kind`` ``parent_id`` landed in ``space_id``: replay every item
        held for it, oldest first — and, iteratively, every item held for a
        parent those replays land. Returns how many were replayed; ``0``
        from a release made inside a running drain, which only enqueues."""
        self._queue.append((space_id, kind, parent_id))
        if self._draining:
            return 0
        self._draining = True
        replayed = 0
        try:
            while self._queue:
                key = self._queue.popleft()
                for w in self._hold.release(key):
                    log.info(
                        "replaying %s now that %s %s landed", w.label, key[1], key[2]
                    )
                    replayed += 1
                    try:
                        await w.replay()
                    except Exception:
                        log.exception("replay of held %s failed", w.label)
        finally:
            self._draining = False
        return replayed

    async def _on_post_created(self, event: SpacePostCreated) -> None:
        await self.release(
            space_id=event.space_id, kind=PARENT_POST, parent_id=event.post.id
        )

    async def _on_post_synced(self, event: SpacePostSynced) -> None:
        await self.release(
            space_id=event.space_id, kind=PARENT_POST, parent_id=event.post.id
        )

    async def _on_comment_added(self, event: CommentAdded) -> None:
        if event.space_id:
            await self.release(
                space_id=event.space_id,
                kind=PARENT_COMMENT,
                parent_id=event.comment.id,
            )

    async def _on_poll_created(self, event: PollCreated) -> None:
        if event.space_id:
            await self.release(
                space_id=event.space_id, kind=PARENT_POLL, parent_id=event.post_id
            )

    async def _on_album_created(self, event: GalleryAlbumCreated) -> None:
        if event.space_id:
            await self.release(
                space_id=event.space_id, kind=PARENT_ALBUM, parent_id=event.album_id
            )

    async def _on_gallery_item_uploaded(self, event: GalleryItemUploaded) -> None:
        if event.space_id:
            await self.release(
                space_id=event.space_id,
                kind=PARENT_GALLERY_ITEM,
                parent_id=event.item_id,
            )

    async def _on_gallery_item_synced(self, event: GalleryItemSynced) -> None:
        await self.release(
            space_id=event.space_id,
            kind=PARENT_GALLERY_ITEM,
            parent_id=event.item_id,
        )

    async def _on_comment_synced(self, event: SpaceCommentSynced) -> None:
        await self.release(
            space_id=event.space_id, kind=PARENT_COMMENT, parent_id=event.comment.id
        )


def _log_expired(key: HoldKey, waiting: _Waiting) -> None:
    space_id, kind, parent_id = key
    log.debug(
        "%s: %s %s never arrived in space %s — held item dropped",
        waiting.label,
        kind,
        parent_id,
        space_id,
    )
