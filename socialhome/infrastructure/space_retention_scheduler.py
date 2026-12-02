"""Hourly retention prune for space content (§27181, §47092).

A space's retention (``retention_days`` plus ``retention_exempt_json``) is
enforced by EVERY household that holds the space, each on its own local
copy (owner decision 2026-12-02) — the host and every member alike, by the
same horizon and exemptions. Retention settings federate from the host, so
each copy reads the same values. Posts older than the horizon are
soft-deleted unless their ``type`` is exempt (an admin might exempt
``"poll"`` so historic decisions stay readable).

One path for every household: an expired post is soft-deleted as any post
delete is (``AbstractSpacePostRepo.expire_posts``: content and media
columns cleared, the row kept as its tombstone); its Posts-album copy goes
(``unmirror_post``) and so do the files it showed, with their
``space_media_refs`` rows (``unlink_space_item_media``), not left to the
orphan sweep; and it leaves search (``on_posts_pruned``). Comments are not
pruned on their own: they stay attached to their (now cleared) post.

The prune is local and silent: it publishes no domain event (no
``PostDeleted``), so nothing reaches the wire — no ``SPACE_POST_DELETED``,
no channel removal, no GFS relay. Every household reaches the same state
on its own; a §25.6 sync streams only what the retention window keeps
(:mod:`socialhome.federation.sync.space.window`) — the live posts and
their tombstones alike, so an expiry's tombstone never travels — and never
revives a post held deleted here.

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
from datetime import UTC, datetime

from ..domain.space import Space, retention_cutoff
from ..media.cleanup import unlink_space_item_media
from ..repositories.conversation_repo import AbstractConversationRepo
from ..repositories.media_reference_repo import AbstractMediaReferenceRepo
from ..repositories.space_post_repo import AbstractSpacePostRepo
from ..repositories.space_repo import AbstractSpaceRepo

log = logging.getLogger(__name__)


class SpaceRetentionScheduler:
    """Background loop that prunes expired space content per space."""

    __slots__ = (
        "_convos",
        "_interval",
        "_media_dir",
        "_media_refs",
        "_on_chat_pruned",
        "_on_posts_pruned",
        "_posts",
        "_spaces",
        "_stop",
        "_task",
        "_unmirror_post",
    )

    def __init__(
        self,
        *,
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
                        "space-retention: soft-deleted %d posts / chat messages",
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

        Returns the total number of soft-deleted posts and chat messages.
        Each space is pruned on its own: one that fails is logged and the
        pass goes on. Exposed for tests.
        """
        total = 0
        now = datetime.now(UTC)
        for space in await self._spaces.list_with_retention():
            cutoff = retention_cutoff(space.retention_days, now)
            if cutoff is None:
                continue  # keep forever, as the sync window reads it
            try:
                total += await self._prune_space(space, cutoff)
            except Exception:
                log.warning(
                    "space-retention: prune of %s failed", space.id, exc_info=True
                )
        total += await self._prune_chats()
        return total

    async def _prune_space(self, space: Space, cutoff: str) -> int:
        expired = await self._posts.expire_posts(
            space.id, cutoff=cutoff, exempt_types=space.retention_exempt_types
        )
        for post in expired:
            # The album copy first: it names the same files.
            await self._unmirror(post.id)
            await unlink_space_item_media(
                self._media_dir, self._media_refs, space.id, "posts", post
            )
        if expired and self._on_posts_pruned is not None:
            try:
                await self._on_posts_pruned([p.id for p in expired])
            except Exception:
                log.warning("space-retention: search cleanup failed", exc_info=True)
        return len(expired)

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
