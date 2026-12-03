"""Hourly retention prune for space content (§27181, §47092).

A space's retention (``retention_days`` plus ``retention_exempt_json``) is
enforced by EVERY household that holds the space, each on its own local
copy (owner decision 2026-12-02), by the same horizon and exemptions.
Retention settings federate from the host, so each copy reads the same
values. Posts older than the horizon expire unless their ``type`` is exempt
(an admin might exempt ``"poll"`` so historic decisions stay readable).

How a post expires depends on whose space it is:

* **The owner** soft-deletes it as any post delete is
  (``AbstractSpacePostRepo.expire_posts``: content and media cleared, the
  row kept as its tombstone). Its §25.6 ``posts_deleted`` stream carries
  that tombstone, as always — how a member on an older release, which
  never sweeps, learns the expiry.
* **Every other household** removes its copy outright, once the post is
  :data:`MEMBER_PURGE_GRACE` past the horizon (the owner's tombstone
  normally settles it first, so its copy agrees with the owner's sync
  pages): ``purge_posts`` removes the post and its comments, poll and
  schedule rows in one transaction, after its album copy and search entry
  are gone (so a pass cut short leaves nothing unfindable). A bazaar
  listing's post and a legacy (not owner-bound) id are kept. No tombstone
  is written, so the expiry has nothing to export and cannot make any other
  household delete a post — even when this household's retention is stale
  and shorter than the space's. Such a household self-heals: the host's
  stream (or a sync-page fetch) brings back a post the space still keeps.

Either way the post's Posts-album copy goes (``unmirror_post``), the files
it showed go with their ``space_media_refs`` rows
(``unlink_space_item_media``), and it leaves search (``on_posts_pruned``).
The prune is local and silent: it publishes no domain event (no
``PostDeleted``), so nothing reaches the wire — no ``SPACE_POST_DELETED``,
no channel removal, no GFS relay. A §25.6 sync streams only the live posts
the retention window keeps (:mod:`socialhome.federation.sync.space.window`)
and never revives a post held deleted here. Comments are not swept on
their own.

The space's **chat** (v_55) is pruned by the same horizon, on every
household that holds a chat for the space. Expired chat messages are
soft-deleted exactly like ``DmService.delete_message`` does (content and
media cleared, the row kept for reply links); ``retention_exempt_json``
names post types and does not apply to chat.

Mirrors the start/stop pattern of :class:`PageLockExpiryScheduler` so
it plugs into the existing app-startup hook list.
"""

from __future__ import annotations

import asyncio
import logging
import pathlib
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta

from ..domain.space import Space, retention_cutoff
from ..federation.owner_bound_id import (
    SPACE_POST_KIND,
    OwnerBinding,
    check_owner_bound_id,
)
from ..media.cleanup import unlink_space_item_media
from ..repositories.conversation_repo import AbstractConversationRepo
from ..repositories.media_reference_repo import AbstractMediaReferenceRepo
from ..repositories.space_post_repo import AbstractSpacePostRepo
from ..repositories.space_repo import AbstractSpaceRepo

log = logging.getLogger(__name__)

#: How long past the horizon a household that is not the owner waits
#: before it removes its copy itself: the owner's tombstone normally lands
#: first, so its copy and the owner's sync pages agree; the removal is the
#: fallback for an owner that stays away.
MEMBER_PURGE_GRACE: timedelta = timedelta(days=2)

#: Posts a non-owner removes per ``purge_posts`` call (one transaction).
PURGE_BATCH: int = 500


class SpaceRetentionScheduler:
    """Background loop that prunes expired space content per space."""

    __slots__ = (
        "_convos",
        "_interval",
        "_media_dir",
        "_media_refs",
        "_on_chat_pruned",
        "_on_posts_pruned",
        "_own_instance_id",
        "_posts",
        "_spaces",
        "_stop",
        "_task",
        "_unmirror_post",
    )

    def __init__(
        self,
        *,
        own_instance_id: str,
        space_repo: AbstractSpaceRepo,
        space_post_repo: AbstractSpacePostRepo,
        interval_seconds: float = 3600.0,
        conversation_repo: AbstractConversationRepo | None = None,
        on_chat_pruned: Callable[[list[str]], Awaitable[None]] | None = None,
        media_dir: pathlib.Path | None = None,
        media_refs: AbstractMediaReferenceRepo | None = None,
        unmirror_post: Callable[[str], Awaitable[None]] | None = None,
        on_posts_pruned: Callable[[list[str]], Awaitable[None]] | None = None,
    ) -> None:
        self._own_instance_id = own_instance_id
        self._spaces = space_repo
        self._posts = space_post_repo
        #: Drops an expired post's Posts-album copy (the gallery's
        #: ``unmirror_post``) before its files are freed.
        self._unmirror_post = unmirror_post
        #: Told the ids of expired posts (drops them from search).
        self._on_posts_pruned = on_posts_pruned
        #: An expired post's files go unless another row names them.
        #: ``None``: the orphan sweep's.
        self._media_dir = media_dir
        self._media_refs = media_refs
        #: Where the space chats live; ``None`` prunes no chat.
        self._convos = conversation_repo
        #: Told the ids of pruned chat messages (drops them from search).
        self._on_chat_pruned = on_chat_pruned
        self._interval = interval_seconds
        self._task: asyncio.Task | None = None
        self._stop = asyncio.Event()

    async def start(self) -> None:
        if self._task is not None and not self._task.done():
            return
        self._stop.clear()
        self._task = asyncio.create_task(self._loop())

    async def stop(self) -> None:
        self._stop.set()
        if self._task is not None:
            try:
                await asyncio.wait_for(self._task, timeout=5.0)
            except TimeoutError, asyncio.CancelledError:
                self._task.cancel()
            self._task = None

    async def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                pruned = await self._prune_once()
                if pruned:
                    log.info(
                        "space-retention: expired %d posts / chat messages",
                        pruned,
                    )
            except Exception as exc:  # pragma: no cover
                log.warning("space-retention loop failed: %s", exc, exc_info=True)
            try:
                await asyncio.wait_for(
                    self._stop.wait(),
                    timeout=self._interval,
                )
            except TimeoutError:
                continue

    async def _prune_once(self) -> int:
        """Run one prune pass over every held space with retention set.

        Returns the total number of expired posts and chat messages. Each
        space is pruned on its own: one that fails is logged and the pass
        goes on. Exposed for tests.
        """
        total = 0
        now = datetime.now(UTC)
        for space in await self._spaces.list_with_retention():
            try:
                total += await self._prune_space(space, now)
            except Exception:
                log.warning(
                    "space-retention: prune of %s failed", space.id, exc_info=True
                )
        total += await self._prune_chats()
        return total

    async def _prune_space(self, space: Space, now: datetime) -> int:
        if space.owner_instance_id == self._own_instance_id:
            return await self._expire_owned(space, now)
        return await self._purge_held(space, now)

    async def _expire_owned(self, space: Space, now: datetime) -> int:
        """The owner keeps a tombstone: its stream tells every household
        that has not expired the post itself (one on an older release never
        sweeps)."""
        cutoff = retention_cutoff(space.retention_days, now)
        if cutoff is None:
            return 0  # keep forever, as the sync window reads it
        exempt = space.retention_exempt_types
        # Album copy and search entry first (both idempotent): once the
        # post is a tombstone no later pass would find it again.
        listed = await self._posts.list_expired_posts(
            space.id, cutoff=cutoff, exempt_types=exempt
        )
        await self._forget([p.id for p in listed])
        expired = await self._posts.expire_posts(
            space.id, cutoff=cutoff, exempt_types=exempt
        )
        # Again over every tombstoned post: one re-mirrored or re-indexed
        # (or newly expired) since the list would otherwise keep its copy.
        await self._forget([p.id for p in expired])
        for post in expired:
            # After the row: a file is freed once nothing names it.
            await unlink_space_item_media(
                self._media_dir, self._media_refs, space.id, "posts", post
            )
        return len(expired)

    async def _purge_held(self, space: Space, now: datetime) -> int:
        """Any other household removes its copy, so nothing can travel —
        after :data:`MEMBER_PURGE_GRACE`, so the owner's tombstone normally
        settles the post first (and the copy matches the owner's pages).
        The album copy and the search entry go BEFORE the row: both are
        idempotent, and a pass cut short finds the post again next time."""
        cutoff = retention_cutoff(space.retention_days, now - MEMBER_PURGE_GRACE)
        if cutoff is None:
            return 0
        exempt = space.retention_exempt_types
        candidates = [
            p
            for p in await self._posts.list_expired_posts(
                space.id, cutoff=cutoff, exempt_types=exempt, purgeable=True
            )
            if _bound_post(space.id, p.id, p.author)
        ]
        if not candidates:
            return 0
        ids = [p.id for p in candidates]
        removed = 0
        # One batch (one transaction) at a time, cleaned just before and its
        # files freed right after it commits: a later batch that fails
        # leaves earlier ones complete and its own posts live and listed.
        for start in range(0, len(ids), PURGE_BATCH):
            batch = ids[start : start + PURGE_BATCH]
            await self._forget(batch)
            for post in await self._posts.purge_posts(
                space.id, batch, cutoff=cutoff, exempt_types=exempt
            ):
                # After the row: a file is freed once nothing names it.
                await unlink_space_item_media(
                    self._media_dir, self._media_refs, space.id, "posts", post
                )
                removed += 1
        return removed

    async def _forget(self, post_ids: list[str]) -> None:
        """Drop posts' album copies and search entries (idempotent)."""
        for post_id in post_ids:
            await self._unmirror(post_id)
        await self._unsearch(post_ids)

    async def _unsearch(self, post_ids: list[str]) -> None:
        """Drop posts from search. Fail-soft, like :meth:`_unmirror`."""
        if not post_ids or self._on_posts_pruned is None:
            return
        try:
            await self._on_posts_pruned(post_ids)
        except Exception:
            log.warning("space-retention: search cleanup failed", exc_info=True)

    async def _unmirror(self, post_id: str) -> None:
        """Drop an expired post's Posts-album copy. Fail-soft: the post is
        already expired, so a failure here must not stop the rest."""
        if self._unmirror_post is None:
            return
        try:
            await self._unmirror_post(post_id)
        except Exception:
            log.warning(
                "space-retention: album cleanup failed for %s", post_id, exc_info=True
            )

    async def _prune_chats(self) -> int:
        """Soft-delete space-chat messages past their space's retention
        horizon, on every space this household holds a chat for, and tell
        ``on_chat_pruned`` (the search index) which ones went."""
        if self._convos is None:
            return 0
        pruned = await self._convos.prune_space_chat_messages(now=datetime.now(UTC))
        if pruned and self._on_chat_pruned is not None:
            await self._on_chat_pruned(pruned)
        return len(pruned)


def _bound_post(space_id: str, post_id: str, author: str) -> bool:
    """Whether a member household may remove its copy of an expired post:
    only an owner-bound id, which the owner's later tombstone re-creates
    here as a stub (and so settles once). A legacy id's tombstone is not
    stored for a post not held, so its copy stays until that tombstone
    soft-deletes it, as before."""
    return (
        check_owner_bound_id(
            SPACE_POST_KIND, post_id, space_id=space_id, owner_user_id=author
        )
        is OwnerBinding.VALID
    )
