"""Hourly retention prune for space content (§27181, §47092).

For every space THIS household hosts that has a non-NULL
``retention_days`` setting, content older than that horizon is soft-deleted unless the post's
``type`` appears in ``spaces.retention_exempt_json`` (e.g. an admin
might exempt ``"poll"`` so historic decisions stay readable).

Retention settings also federate to member households (so a co-admin on
another household sees and re-saves the real values), but only the host
enforces them: a mirrored space — ``owner_instance_id`` is another
household — is skipped, so a member's copy never deletes posts on its own.

An expired post is soft-deleted as any post delete is
(``AbstractSpacePostRepo.expire_posts``: content and media columns cleared,
the row kept as its tombstone), and the files it showed are freed at once
with their ``space_media_refs`` rows (``unlink_space_item_media``), not left
to the orphan sweep.

The space's **chat** (v_55) is pruned by the same horizon, on EVERY
household that holds a chat for the space — not only the host: each
household keeps its own copy of the chat (no household re-streams old
messages beyond the catch-up window), so a member's copy would otherwise
outlive the space's retention forever. Expired chat messages are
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

import orjson

from ..db import AsyncDatabase
from ..media.cleanup import unlink_space_item_media
from ..repositories.conversation_repo import AbstractConversationRepo
from ..repositories.media_reference_repo import AbstractMediaReferenceRepo
from ..repositories.space_post_repo import AbstractSpacePostRepo

log = logging.getLogger(__name__)


class SpaceRetentionScheduler:
    """Background loop that prunes expired space content per space."""

    __slots__ = (
        "_convos",
        "_db",
        "_interval",
        "_media_dir",
        "_media_refs",
        "_on_chat_pruned",
        "_own_instance_id",
        "_posts",
        "_stop",
        "_task",
    )

    def __init__(
        self,
        db: AsyncDatabase,
        *,
        own_instance_id: str,
        space_post_repo: AbstractSpacePostRepo,
        interval_seconds: float = 3600.0,
        conversation_repo: AbstractConversationRepo | None = None,
        on_chat_pruned: Callable[[list[str]], Awaitable[None]] | None = None,
        media_dir: pathlib.Path | None = None,
        media_refs: AbstractMediaReferenceRepo | None = None,
    ) -> None:
        self._db = db
        self._posts = space_post_repo
        #: An expired post's files go unless another row names them.
        #: ``None``: the orphan sweep's.
        self._media_dir = media_dir
        self._media_refs = media_refs
        #: Where the space chats live; ``None`` prunes no chat.
        self._convos = conversation_repo
        #: Told the ids of pruned chat messages (drops them from search).
        self._on_chat_pruned = on_chat_pruned
        self._own_instance_id = own_instance_id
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
        """Run one prune pass over every hosted space with retention configured.

        Returns the total number of soft-deleted posts. Exposed for tests.
        """
        spaces = await self._db.fetchall(
            "SELECT id, retention_days, retention_exempt_json "
            "FROM spaces WHERE retention_days IS NOT NULL AND owner_instance_id=?",
            (self._own_instance_id,),
        )
        total = 0
        for s in spaces:
            try:
                exempt = set(orjson.loads(s["retention_exempt_json"] or "[]"))
            except ValueError, TypeError:
                exempt = set()
            cutoff = (
                datetime.now(UTC) - timedelta(days=int(s["retention_days"]))
            ).strftime("%Y-%m-%d %H:%M:%S")
            expired = await self._posts.expire_posts(
                s["id"], cutoff=cutoff, exempt_types=exempt
            )
            for post in expired:
                await unlink_space_item_media(
                    self._media_dir, self._media_refs, s["id"], "posts", post
                )
            total += len(expired)
        total += await self._prune_chats()
        return total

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
