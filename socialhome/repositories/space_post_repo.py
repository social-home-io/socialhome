"""Space post repository — the space-feed analogue of :mod:`post_repo`.

Operates on ``space_posts`` and ``space_post_comments``. The schema of
those tables is near-identical to the household ones, so the row-mapping
and JSON helpers are imported from :mod:`post_repo` rather than
duplicated.

Scope:

* :class:`SqliteSpacePostRepo` covers save / get / list_feed (scoped by
  ``space_id``) / soft_delete / edit / reactions (atomic, with cap) /
  comment counters / comment CRUD / pinning.
* Polls live in :mod:`space_poll_repo` and :mod:`poll_repo`; moderation
  reports live in :mod:`report_repo`.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterable
from datetime import UTC, datetime
from functools import partial
from typing import Protocol, runtime_checkable

import orjson

from ..db import AsyncDatabase
from ..domain.errors import NotFoundError
from ..domain.item_merge import (
    TOMBSTONE_HORIZON_S,
    decode_stamp_map,
    is_newer,
    local_stamp,
    tombstone_cutoff,
)
from ..domain.post import (
    Comment,
    CommentType,
    Post,
    PostTombstone,
    PostType,
)
from ..domain.space_item import (
    MAX_REACTIONS_PER_USER_PER_POST,
    StaleItemStamp,
    TooManyReactionsError,
    stamp_to_db,
)
from ..utils.datetime import parse_iso8601_optional
from .base import (
    bool_col,
    changed_since_sql,
    first_changed_page,
    page_stamp_col,
    retention_window_sql,
    row_to_dict,
    rows_to_dicts,
    sync_page_below,
    sync_page_cursor,
)
from .post_repo import (  # reuse the household post helpers verbatim
    _decode_file_meta,
    _decode_image_urls,
    _decode_link_preview,
    _decode_location,
    _decode_reactions,
    _encode_file_meta,
    _encode_image_urls,
    _encode_link_preview,
    _encode_location,
    _encode_reactions,
    _iso_or_none,
    _to_frozenset,
)


@runtime_checkable
class AbstractSpacePostRepo(Protocol):
    async def save(self, space_id: str, post: Post) -> Post | None: ...
    async def insert_event_card(self, space_id: str, post: Post) -> bool: ...
    async def get(self, post_id: str) -> tuple[str, Post] | None: ...
    async def list_highlight_share_spaces(
        self, highlight_id: str, author: str
    ) -> list[str]: ...
    async def get_by_linked_event_id(
        self,
        event_id: str,
    ) -> tuple[str, Post] | None: ...
    async def list_feed(
        self,
        space_id: str,
        *,
        before: str | None = None,
        limit: int = 20,
    ) -> list[Post]: ...
    async def list_sync_page(
        self,
        space_id: str,
        *,
        cutoff: str | None = None,
        exempt_types: tuple[str, ...] = (),
        cursor: int | None = None,
        limit: int = 200,
        since: int | None = None,
    ) -> tuple[list[Post], int | None]:
        """One page of the space's live posts for a §25.6 sync, newest
        first. Anchors included.

        The catch-up exporters enumerate posts through this, NOT
        :meth:`list_feed`: the feed query drops ``hidden_from_feed`` rows
        (bazaar listing / calendar event anchors the author chose not to
        announce), and a joiner that never receives the anchor cannot
        store the listing that hangs on it — ``bazaar_listings.post_id``
        references ``space_posts(id)``.

        ``cutoff`` / ``exempt_types`` are the space's retention window
        (:func:`~socialhome.repositories.base.retention_window_sql`).
        Returns ``(posts, next_cursor)``; ``next_cursor`` is ``None`` once
        the last page is read, else what to pass as ``cursor`` for the
        next one (keyset on the row id: no page repeats or skips a row).
        """
        ...

    async def list_post_tombstones_page(
        self,
        space_id: str,
        *,
        cursor: int | None = None,
        limit: int = 200,
        since: int | None = None,
    ) -> tuple[list[PostTombstone], int | None]:
        """One page of the space's deleted posts (``posts_deleted``),
        newest first — every one, whatever its age: a delete, or a retention
        expiry on the host, must reach every household that holds the row.
        Identity only (no content). Same ``(rows, next_cursor)`` paging as
        :meth:`list_sync_page`."""
        ...

    async def list_since(
        self,
        space_id: str,
        since: str,
        *,
        limit: int = 500,
    ) -> list[Post]: ...
    async def soft_delete(
        self,
        post_id: str,
        *,
        space_id: str,
        moderated_by: str | None = None,
    ) -> bool: ...
    async def expire_posts(
        self, space_id: str, *, cutoff: str, exempt_types: Iterable[str] = ()
    ) -> list[Post]:
        """Soft-delete the live posts of ``space_id`` created before
        ``cutoff`` (naive UTC) whose type is not in ``exempt_types`` — the
        owner's retention prune — as :meth:`soft_delete` does. Returns them
        as held before, so the caller can free the files they showed."""
        ...

    async def list_expired_posts(
        self,
        space_id: str,
        *,
        cutoff: str,
        exempt_types: Iterable[str] = (),
        purgeable: bool = False,
    ) -> list[Post]:
        """The live posts of ``space_id`` past ``cutoff`` and not exempt —
        what :meth:`expire_posts` picks. ``purgeable``: only those a
        household which is NOT the space's owner may remove (see
        :meth:`purge_posts`) — less any post that anchors a bazaar listing
        (the listing's buyer conversations hang on it)."""
        ...

    async def purge_posts(
        self,
        space_id: str,
        post_ids: Iterable[str],
        *,
        cutoff: str,
        exempt_types: Iterable[str] = (),
    ) -> list[Post]:
        """The retention prune of a household that is NOT the space's
        owner: of ``post_ids``, those :meth:`list_expired_posts` with
        ``purgeable`` would still pick are REMOVED, with every child row (comments, poll,
        schedule — ``ON DELETE CASCADE``), re-checked and removed in one
        transaction per batch of ids. No tombstone
        is written, so the expiry has nothing to export and cannot delete a
        post on any other household. Returns the removed posts as held
        before, so the caller can free the files they showed."""
        ...

    async def edit(
        self,
        post_id: str,
        new_content: str,
        *,
        space_id: str,
        clear_link_preview: bool = False,
        edited_at: str | None = None,
    ) -> bool: ...

    async def add_reaction(
        self,
        post_id: str,
        emoji: str,
        user_id: str,
        *,
        space_id: str,
        stamp: str | None = None,
    ) -> Post: ...
    async def remove_reaction(
        self,
        post_id: str,
        emoji: str,
        user_id: str,
        *,
        space_id: str,
        stamp: str | None = None,
    ) -> Post: ...
    async def react(
        self,
        post_id: str,
        emoji: str,
        user_id: str,
        *,
        space_id: str,
        added: bool,
    ) -> tuple[Post, str]:
        """A LOCAL user's reaction, added or removed: the post and the stamp
        written with it — now, or just after the stamp held for that (user,
        emoji) when the clock stepped back, so the change is never older
        than the one it replaces (v_93: the stamp every other household
        orders it by). An add past :data:`MAX_REACTIONS_PER_USER_PER_POST`
        raises :class:`ValueError`."""
        ...

    async def list_reaction_stamps(
        self, post_ids: list[str]
    ) -> dict[str, dict[str, list]]:
        """``post id → {"user\\0emoji": [stamp, added]}`` for the posts that
        hold any (§25.6 v_92: what the host's ``posts`` records carry)."""
        ...

    async def merge_reaction_stamps(
        self,
        post_id: str,
        stamps: dict[str, list],
        *,
        space_id: str,
        reactions: dict[str, list[str]] | None = None,
        keep_users: frozenset[str] = frozenset(),
    ) -> bool:
        """Apply every reaction stamp of ``stamps`` newer than the one held
        here (last writer wins per user and emoji, as the live reactions).
        ``reactions`` — the same source's reaction sets — settles what no
        stamp orders any more: a held reaction it lacks whose own stamp is
        gone or older than the tombstone horizon is dropped, and one it
        has that nothing here stamps is added. ``keep_users`` (this
        household's own people) are never touched: their reactions are
        authored here. ``True`` when anything changed."""
        ...

    async def increment_comment_count(
        self,
        post_id: str,
        *,
        space_id: str,
    ) -> bool: ...
    async def decrement_comment_count(
        self,
        post_id: str,
        *,
        space_id: str,
    ) -> bool: ...

    async def set_media(self, post: Post, *, space_id: str) -> bool: ...
    async def add_comment(self, comment: Comment, *, space_id: str) -> bool: ...
    async def get_comment(self, comment_id: str) -> Comment | None: ...
    async def list_comments(self, post_id: str) -> list[Comment]: ...
    async def list_comment_author_ids(self, post_id: str) -> set[str]: ...
    async def list_comments_since(
        self,
        space_id: str,
        since: str,
        *,
        limit: int = 500,
    ) -> list[tuple[str, Comment]]: ...
    async def row_marks(self) -> tuple[int, int]:
        """The highest stored ``rowid`` of ``space_posts`` and
        ``space_post_comments`` now (``0`` when empty) — taken once at boot so
        :meth:`newest_from_household` counts only rows held before it."""
        ...

    async def newest_from_household(
        self,
        space_id: str,
        instance_id: str,
        *,
        upto: tuple[int, int] | None = None,
    ) -> str | None:
        """The newest ``created_at`` (``YYYY-MM-DD HH:MM:SS``, UTC) of the
        space's posts and comments held here written by the people seated
        for *instance_id*; ``None``: none (v_92 helper resume). With *upto*
        (:meth:`row_marks`) only rows STORED by then count, whatever their
        stamp."""
        ...

    async def list_comments_sync_page(
        self,
        space_id: str,
        *,
        deleted: bool = False,
        cutoff: str | None = None,
        exempt_types: tuple[str, ...] = (),
        cursor: int | None = None,
        limit: int = 200,
        since: int | None = None,
    ) -> tuple[list[Comment], int | None]:
        """One page of the space's comments for a §25.6 sync, oldest
        stored first (a reply never before its parent): the live ones on
        live posts, or (``deleted=True``) the deleted ones on any post —
        the ``comments_deleted`` tombstones. The retention window is the
        parent post's. Same ``(rows, next_cursor)`` paging as
        :meth:`list_sync_page`."""
        ...

    async def soft_delete_comment(
        self,
        comment_id: str,
        *,
        space_id: str,
    ) -> bool: ...
    async def edit_comment(
        self,
        comment_id: str,
        new_content: str,
        *,
        space_id: str,
        edited_at: str | None = None,
    ) -> bool: ...


#: Ids per ``UPDATE … IN (…)`` of :meth:`SqliteSpacePostRepo.expire_posts`
#: (well under SQLite's bound-parameter limit).
_EXPIRE_BATCH: int = 500


class SqliteSpacePostRepo:
    """SQLite-backed :class:`AbstractSpacePostRepo`."""

    def __init__(self, db: AsyncDatabase) -> None:
        self._db = db

    # ── Posts ──────────────────────────────────────────────────────────

    async def save(self, space_id: str, post: Post) -> Post | None:
        """Insert or update a space post. ``None`` = refused.

        The ``DO UPDATE`` never touches ``space_id`` and is gated on
        ``space_posts.space_id = excluded.space_id``, so an id already
        owned by another space cannot be hijacked by a sender gated for
        this one: SQLite reports ``rowcount == 0`` for the skipped
        conflict resolution and the caller sees ``None``.
        """
        changed = await self._db.enqueue_rowcount(
            f"""
            INSERT INTO space_posts({_POST_INSERT_COLS})
            VALUES({_POST_INSERT_VALUES})
            ON CONFLICT(id) DO UPDATE SET
                content=excluded.content,
                media_url=excluded.media_url,
                reactions=excluded.reactions,
                comment_count=excluded.comment_count,
                pinned=excluded.pinned,
                deleted=excluded.deleted,
                edited_at=excluded.edited_at,
                no_link_preview=excluded.no_link_preview,
                moderated=excluded.moderated,
                file_meta_json=excluded.file_meta_json,
                location_json=excluded.location_json,
                image_urls_json=excluded.image_urls_json,
                linked_event_id=excluded.linked_event_id,
                linked_highlight_id=excluded.linked_highlight_id,
                hidden_from_feed=excluded.hidden_from_feed,
                link_preview_json=excluded.link_preview_json
             WHERE space_posts.space_id = excluded.space_id
            """,
            _post_insert_params(space_id, post),
        )
        return post if changed else None

    async def insert_event_card(self, space_id: str, post: Post) -> bool:
        """Insert *post* as the feed card of ``post.linked_event_id`` unless
        a post already links that event. ``True`` = this call inserted it.

        One statement through the single writer, so two racing mirrors of
        the same event (a live ``CalendarEventCreated`` and a synced one)
        can never both insert — ``idx_space_posts_linked_event`` is not
        unique, so the check has to live in the insert itself.
        """
        changed = await self._db.enqueue_rowcount(
            f"""
            INSERT INTO space_posts({_POST_INSERT_COLS})
            SELECT {_POST_INSERT_VALUES}
             WHERE NOT EXISTS (
                SELECT 1 FROM space_posts WHERE linked_event_id = ?
             )
            ON CONFLICT(id) DO NOTHING
            """,
            (*_post_insert_params(space_id, post), post.linked_event_id),
        )
        return bool(changed)

    async def list_highlight_share_spaces(
        self, highlight_id: str, author: str
    ) -> list[str]:
        """The spaces where *author* shared *highlight_id* and the post is
        still up (the change sheet names them)."""
        rows = await self._db.fetchall(
            "SELECT DISTINCT space_id FROM space_posts"
            " WHERE linked_highlight_id=? AND author=?"
            " AND type='highlight_share' AND deleted=0 ORDER BY space_id",
            (highlight_id, author),
        )
        return [str(r["space_id"]) for r in rows]

    async def get(self, post_id: str) -> tuple[str, Post] | None:
        """Return ``(space_id, post)`` — space id lives only on the row."""
        row = await self._db.fetchone(
            "SELECT * FROM space_posts WHERE id=?",
            (post_id,),
        )
        d = row_to_dict(row)
        if d is None:
            return None
        return d["space_id"], _row_to_space_post(d)

    async def get_by_linked_event_id(
        self,
        event_id: str,
    ) -> tuple[str, Post] | None:
        """Return the auto-created event post for ``event_id``, if any.

        Used by :class:`CalendarFeedBridge` to find the post produced for
        a given calendar event so subsequent updates / deletes can edit
        the same row rather than creating a duplicate.
        """
        row = await self._db.fetchone(
            "SELECT * FROM space_posts WHERE linked_event_id=? LIMIT 1",
            (event_id,),
        )
        d = row_to_dict(row)
        if d is None:
            return None
        return d["space_id"], _row_to_space_post(d)

    async def list_feed(
        self,
        space_id: str,
        *,
        before: str | None = None,
        limit: int = 20,
    ) -> list[Post]:
        # ``hidden_from_feed=0`` drops listing/event anchor posts whose
        # author chose not to announce them in the feed — they live in
        # their own tab (Bazaar, Calendar) instead.
        if before is None:
            rows = await self._db.fetchall(
                "SELECT * FROM space_posts "
                "WHERE space_id=? AND deleted=0 AND hidden_from_feed=0 "
                "ORDER BY created_at DESC LIMIT ?",
                (space_id, int(limit)),
            )
        else:
            rows = await self._db.fetchall(
                "SELECT * FROM space_posts "
                "WHERE space_id=? AND deleted=0 AND hidden_from_feed=0 "
                "AND created_at < ? "
                "ORDER BY created_at DESC LIMIT ?",
                (space_id, before, int(limit)),
            )
        return [_row_to_space_post(d) for d in rows_to_dicts(rows)]

    async def list_sync_page(
        self,
        space_id: str,
        *,
        cutoff: str | None = None,
        exempt_types: tuple[str, ...] = (),
        cursor: int | None = None,
        limit: int = 200,
        since: int | None = None,
    ) -> tuple[list[Post], int | None]:
        # No ``hidden_from_feed`` filter — see the protocol docstring. The
        # receiver stores the flag with the row, so the joiner's feed stays
        # exactly as clean as the provider's.
        window, window_params = retention_window_sql(
            "created_at", cutoff, type_col="type", exempt_types=exempt_types
        )
        changed, changed_params = changed_since_sql(
            page_stamp_col("sync_seq", since, cursor), since
        )
        rows = rows_to_dicts(
            await self._db.fetchall(
                "SELECT rowid AS sync_rowid, * FROM "
                + _sync_page_source(since, cursor)
                + " WHERE space_id=? AND deleted=0"
                + window
                + changed
                + " AND rowid <= ? ORDER BY rowid DESC LIMIT ?",
                (
                    space_id,
                    *window_params,
                    *changed_params,
                    sync_page_below(cursor),
                    int(limit),
                ),
            )
        )
        return [_row_to_space_post(d) for d in rows], sync_page_cursor(rows, limit)

    async def list_post_tombstones_page(
        self,
        space_id: str,
        *,
        cursor: int | None = None,
        limit: int = 200,
        since: int | None = None,
    ) -> tuple[list[PostTombstone], int | None]:
        changed, changed_params = changed_since_sql(
            page_stamp_col("sync_seq", since, cursor), since
        )
        rows = rows_to_dicts(
            await self._db.fetchall(
                "SELECT rowid AS sync_rowid, id, author, type, created_at,"
                " moderated, moderated_by FROM "
                + _sync_page_source(since, cursor)
                + " WHERE space_id=? AND deleted=1"
                + changed
                + " AND rowid <= ? ORDER BY rowid DESC LIMIT ?",
                (space_id, *changed_params, sync_page_below(cursor), int(limit)),
            )
        )
        tombstones = [
            PostTombstone(
                id=d["id"],
                author=d["author"],
                type=d["type"],
                created_at=d["created_at"],
                moderated=bool_col(d["moderated"]),
                moderated_by=d["moderated_by"],
            )
            for d in rows
        ]
        return tombstones, sync_page_cursor(rows, limit)

    async def list_since(
        self,
        space_id: str,
        since: str,
        *,
        limit: int = 500,
    ) -> list[Post]:
        """Posts created after ``since`` (ISO-8601), oldest-first.

        Used by ``SpaceSyncResumeProvider`` (spec §11452) to replay
        catch-up events to a peer that just reconnected. Soft-deleted
        rows are skipped — the provider will not back-emit deletes.
        Capped at ``limit`` (default 500) to bound a single resume
        burst; callers paginate by re-issuing with the latest
        ``created_at`` as the new ``since``.
        """
        rows = await self._db.fetchall(
            "SELECT * FROM space_posts "
            "WHERE space_id=? AND deleted=0 AND datetime(created_at) > datetime(?) "
            "ORDER BY created_at ASC LIMIT ?",
            (space_id, since, int(limit)),
        )
        return [_row_to_space_post(d) for d in rows_to_dicts(rows)]

    async def soft_delete(
        self,
        post_id: str,
        *,
        space_id: str,
        moderated_by: str | None = None,
    ) -> bool:
        """Soft-delete a space post. ``moderated_by`` sets the
        ``moderated=1`` flag so the service layer can distinguish a
        self-delete from an admin removal (§5.2 moderation).

        Scoped to ``space_id`` — returns ``False`` when the post
        does not live in that space (or does not exist).
        """
        return (
            await self._db.enqueue_rowcount(
                """
                UPDATE space_posts
                   SET deleted=1, content=NULL, media_url=NULL,
                       link_preview_json=NULL,
                       moderated=CASE WHEN ? IS NOT NULL THEN 1 ELSE moderated END,
                       moderated_by=COALESCE(?, moderated_by)
                 WHERE id=? AND space_id=?
                """,
                (moderated_by, moderated_by, post_id, space_id),
            )
            > 0
        )

    async def expire_posts(
        self, space_id: str, *, cutoff: str, exempt_types: Iterable[str] = ()
    ) -> list[Post]:
        """The retention prune: what :meth:`soft_delete` does, for every
        live post of ``space_id`` past ``cutoff`` and not exempt.

        ``created_at`` mixes the ISO ``T`` form and the naive form, so both
        sides go through ``datetime()``."""
        rows = rows_to_dicts(
            await self._db.fetchall(
                "SELECT * FROM space_posts WHERE space_id=? AND deleted=0"
                " AND datetime(created_at) < datetime(?)"
                " AND type NOT IN (SELECT value FROM json_each(?))",
                (space_id, cutoff, orjson.dumps(sorted(set(exempt_types))).decode()),
            )
        )
        posts = [_row_to_space_post(d) for d in rows]
        ids = [p.id for p in posts]
        for start in range(0, len(ids), _EXPIRE_BATCH):
            chunk = ids[start : start + _EXPIRE_BATCH]
            marks = ", ".join("?" for _ in chunk)
            await self._db.enqueue(
                "UPDATE space_posts SET deleted=1, content=NULL, media_url=NULL,"
                " link_preview_json=NULL"
                f" WHERE space_id=? AND deleted=0 AND id IN ({marks})",
                (space_id, *chunk),
            )
        return posts

    _EXPIRED_SQL = (
        "SELECT * FROM space_posts p WHERE p.space_id=? AND p.deleted=0"
        " AND datetime(p.created_at) < datetime(?)"
        " AND p.type NOT IN (SELECT value FROM json_each(?))"
    )
    _PURGEABLE_SQL = (
        _EXPIRED_SQL
        + " AND NOT EXISTS (SELECT 1 FROM bazaar_listings b WHERE b.post_id = p.id)"
    )

    async def list_expired_posts(
        self,
        space_id: str,
        *,
        cutoff: str,
        exempt_types: Iterable[str] = (),
        purgeable: bool = False,
    ) -> list[Post]:
        exempt = orjson.dumps(sorted(set(exempt_types))).decode()
        sql = self._PURGEABLE_SQL if purgeable else self._EXPIRED_SQL
        rows = rows_to_dicts(await self._db.fetchall(sql, (space_id, cutoff, exempt)))
        return [_row_to_space_post(d) for d in rows]

    async def purge_posts(
        self,
        space_id: str,
        post_ids: Iterable[str],
        *,
        cutoff: str,
        exempt_types: Iterable[str] = (),
    ) -> list[Post]:
        wanted = list(dict.fromkeys(post_ids))
        exempt = orjson.dumps(sorted(set(exempt_types))).decode()

        def _run(chunk: list[str], conn: sqlite3.Connection) -> list[dict]:
            marks = ", ".join("?" for _ in chunk)
            rows = [
                dict(r)
                for r in conn.execute(
                    self._PURGEABLE_SQL + f" AND p.id IN ({marks})",
                    (space_id, cutoff, exempt, *chunk),
                ).fetchall()
            ]
            ids = [r["id"] for r in rows]
            if ids:
                conn.execute(
                    "DELETE FROM space_posts WHERE space_id=? AND id IN"
                    f" ({', '.join('?' for _ in ids)})",
                    (space_id, *ids),
                )
            return rows

        removed: list[Post] = []
        for start in range(0, len(wanted), _EXPIRE_BATCH):
            chunk = wanted[start : start + _EXPIRE_BATCH]
            rows = await self._db.transact(partial(_run, chunk))
            removed.extend(_row_to_space_post(d) for d in rows)
        return removed

    async def edit(
        self,
        post_id: str,
        new_content: str,
        *,
        space_id: str,
        clear_link_preview: bool = False,
        edited_at: str | None = None,
    ) -> bool:
        """Replace a post's body. ``False`` = not in ``space_id``.
        ``clear_link_preview`` drops the link card (the edit changed or
        removed the link it was built for).

        ``edited_at`` (v_49, a member-published edit) is the author's signed
        edit time in the column's naive-UTC shape: the edit lands only on a
        live post whose stored ``edited_at`` is older (last writer wins), so
        ``False`` also means "a newer edit — or a delete — is already held".
        Without it the edit is stamped ``datetime('now')`` as before."""
        if edited_at is None:
            return (
                await self._db.enqueue_rowcount(
                    "UPDATE space_posts SET content=?, edited_at=datetime('now'), "
                    "link_preview_json=CASE WHEN ? THEN NULL "
                    "ELSE link_preview_json END "
                    "WHERE id=? AND space_id=?",
                    (new_content, int(clear_link_preview), post_id, space_id),
                )
                > 0
            )
        return (
            await self._db.enqueue_rowcount(
                "UPDATE space_posts SET content=?, edited_at=?, "
                "link_preview_json=CASE WHEN ? THEN NULL ELSE link_preview_json END "
                "WHERE id=? AND space_id=? AND deleted=0 "
                # A row an older build stamped ``…T…`` (ISO) still on disk
                # compares as the shape it stands for.
                "AND (edited_at IS NULL OR replace(edited_at, 'T', ' ') < ?)",
                (
                    new_content,
                    edited_at,
                    int(clear_link_preview),
                    post_id,
                    space_id,
                    edited_at,
                ),
            )
            > 0
        )

    async def set_media(self, post: Post, *, space_id: str) -> bool:
        """Write only *post*'s file references (``media_url``, pictures, the
        attached file, the link card's thumbnail) onto the live stored row of
        ``space_id``. ``False`` = no such live post there. The GFS-media heal
        renames a post's files to this household's names for its copies;
        nothing else of the row changes."""
        return (
            await self._db.enqueue_rowcount(
                "UPDATE space_posts SET media_url=?, image_urls_json=?,"
                " file_meta_json=?, link_preview_json=?"
                " WHERE id=? AND space_id=? AND deleted=0",
                (
                    post.media_url,
                    _encode_image_urls(post.image_urls),
                    _encode_file_meta(post.file_meta),
                    _encode_link_preview(post.link_preview),
                    post.id,
                    space_id,
                ),
            )
            > 0
        )

    # ── Reactions (atomic) ─────────────────────────────────────────────
    #
    # Every add / remove also records, in the same transaction, WHEN it was
    # made for its (user, emoji) in ``reaction_stamps_json`` (migration
    # 0075): ``stamp`` is a member-relayed reaction's signed time (naive
    # UTC), a local or unstamped write is stamped now. A stamped write that
    # is not newer than the recorded one raises :class:`StaleItemStamp` and
    # changes nothing — a late duplicate add can never bring back a removed
    # reaction, across restarts too. A removal keeps its entry (added =
    # false) as the tombstone.

    async def add_reaction(
        self,
        post_id: str,
        emoji: str,
        user_id: str,
        *,
        space_id: str,
        stamp: str | None = None,
    ) -> Post:
        """Add a reaction inside ``space_id``.

        Both the SELECT and the UPDATE carry ``AND space_id=?`` so a post
        belonging to another space raises ``KeyError`` instead of being
        mutated.
        """
        post, _at = await self._react(
            post_id, emoji, user_id, space_id=space_id, stamp=stamp, added=True
        )
        return post

    async def remove_reaction(
        self,
        post_id: str,
        emoji: str,
        user_id: str,
        *,
        space_id: str,
        stamp: str | None = None,
    ) -> Post:
        """Remove a reaction inside ``space_id`` — see
        :meth:`add_reaction` for the scoping rule."""
        post, _at = await self._react(
            post_id, emoji, user_id, space_id=space_id, stamp=stamp, added=False
        )
        return post

    async def react(
        self,
        post_id: str,
        emoji: str,
        user_id: str,
        *,
        space_id: str,
        added: bool,
    ) -> tuple[Post, str]:
        return await self._react(
            post_id, emoji, user_id, space_id=space_id, stamp=None, added=added
        )

    async def _react(
        self,
        post_id: str,
        emoji: str,
        user_id: str,
        *,
        space_id: str,
        stamp: str | None,
        added: bool,
    ) -> tuple[Post, str]:
        """``stamp`` given: a received reaction — applied only over an
        older stamp, the per-person cap settled by stamp. ``None``: a local
        one — stamped now (never at or before the held stamp), a reaction
        past the cap refused. The one merge rule
        (:mod:`~socialhome.domain.item_merge`)."""

        def _run(conn):
            where = "id=? AND space_id=?" + (" AND deleted=0" if added else "")
            row = conn.execute(
                f"SELECT * FROM space_posts WHERE {where}",
                (post_id, space_id),
            ).fetchone()
            if row is None:
                raise NotFoundError(f"space post {post_id!r} not found")
            row_dict = dict(row)
            stamps = _decode_stamps(row_dict.get("reaction_stamps_json"))
            key = f"{user_id}\x00{emoji}"
            held = stamps.get(key)
            held_at = held[0] if held is not None else None
            if stamp is not None and not is_newer(stamp, held_at):
                raise StaleItemStamp(f"reaction on {post_id!r} is not newer")
            # A local one is never at or before what it replaces.
            at = stamp or local_stamp(held_at)
            reactions = _decode_reactions(row_dict["reactions"])
            if (
                added
                and stamp is None
                and not (held is not None and held[1])
                and len(_live_adds(stamps, user_id)) >= MAX_REACTIONS_PER_USER_PER_POST
            ):
                raise TooManyReactionsError()
            if added:
                reactions.setdefault(emoji, set()).add(user_id)
            else:
                _discard(reactions, emoji, user_id)
            stamps[key] = [at, added]
            _settle_user_cap(reactions, stamps, user_id)
            conn.execute(
                "UPDATE space_posts SET reactions=?, reaction_stamps_json=? "
                "WHERE id=? AND space_id=?",
                (
                    _encode_reactions(_to_frozenset(reactions)),
                    _encode_stamps(stamps),
                    post_id,
                    space_id,
                ),
            )
            row = conn.execute(
                "SELECT * FROM space_posts WHERE id=? AND space_id=?",
                (post_id, space_id),
            ).fetchone()
            return dict(row), at

        row, at = await self._db.transact(_run)
        return _row_to_space_post(row), at

    async def list_reaction_stamps(
        self, post_ids: list[str]
    ) -> dict[str, dict[str, list]]:
        ids = list(dict.fromkeys(post_ids))
        if not ids:
            return {}
        placeholders = ",".join("?" * len(ids))
        rows = await self._db.fetchall(
            "SELECT id, reaction_stamps_json FROM space_posts"
            f" WHERE id IN ({placeholders}) AND reaction_stamps_json IS NOT NULL",
            tuple(ids),
        )
        out: dict[str, dict[str, list]] = {}
        for r in rows:
            stamps = _decode_stamps(r["reaction_stamps_json"])
            if stamps:
                out[r["id"]] = stamps
        return out

    async def merge_reaction_stamps(
        self,
        post_id: str,
        stamps: dict[str, list],
        *,
        space_id: str,
        reactions: dict[str, list[str]] | None = None,
        keep_users: frozenset[str] = frozenset(),
    ) -> bool:
        incoming = {
            k: v
            for k, v in _decode_stamps(orjson.dumps(stamps).decode()).items()
            if k.partition("\x00")[0] not in keep_users
        }
        source: set[str] | None = (
            None
            if reactions is None
            else {
                f"{user}\x00{emoji}"
                for emoji, users in reactions.items()
                for user in users
                if isinstance(user, str)
                and isinstance(emoji, str)
                and user not in keep_users
            }
        )

        def _run(conn) -> bool:
            row = conn.execute(
                "SELECT reactions, reaction_stamps_json FROM space_posts"
                " WHERE id=? AND space_id=? AND deleted=0",
                (post_id, space_id),
            ).fetchone()
            if row is None:
                return False
            held = _decode_stamps(row["reaction_stamps_json"])
            reactions = _decode_reactions(row["reactions"])
            changed = False
            touched: set[str] = set()
            for key, (at, added) in sorted(incoming.items()):
                user_id, sep, emoji = key.partition("\x00")
                if not sep or not user_id or not emoji or len(emoji) > 64:
                    continue
                prior = held.get(key)
                if not is_newer(at, prior[0] if prior is not None else None):
                    continue
                if added:
                    reactions.setdefault(emoji, set()).add(user_id)
                else:
                    _discard(reactions, emoji, user_id)
                held[key] = [at, added]
                touched.add(user_id)
                changed = True
            for user_id in sorted(touched):
                _settle_user_cap(reactions, held, user_id)
            if source is not None:
                live = {
                    f"{user}\x00{emoji}"
                    for emoji, users in reactions.items()
                    for user in users
                    if user not in keep_users
                }
                for key in sorted(live - source):
                    prior = held.get(key)
                    # A removal travels only as a stamp: a reaction whose
                    # add we applied stays, however old — the source may
                    # never have received it (v_93). Only one no stamp
                    # orders follows the source's sets.
                    if key in incoming or prior is not None:
                        continue
                    user_id, _sep, emoji = key.partition("\x00")
                    _discard(reactions, emoji, user_id)
                    changed = True
                for key in sorted(source - live):
                    user_id, _sep, emoji = key.partition("\x00")
                    if key in held or not user_id or not emoji or len(emoji) > 64:
                        continue
                    reactions.setdefault(emoji, set()).add(user_id)
                    changed = True
            if not changed:
                return False
            conn.execute(
                "UPDATE space_posts SET reactions=?, reaction_stamps_json=? "
                "WHERE id=? AND space_id=?",
                (
                    _encode_reactions(_to_frozenset(reactions)),
                    _encode_stamps(held),
                    post_id,
                    space_id,
                ),
            )
            return True

        return bool(await self._db.transact(_run))

    # ── Comment counters ───────────────────────────────────────────────

    async def increment_comment_count(
        self,
        post_id: str,
        *,
        space_id: str,
    ) -> bool:
        """Bump the counter for a post in ``space_id``."""
        return (
            await self._db.enqueue_rowcount(
                "UPDATE space_posts SET comment_count = comment_count + 1 "
                "WHERE id=? AND space_id=?",
                (post_id, space_id),
            )
            > 0
        )

    async def decrement_comment_count(
        self,
        post_id: str,
        *,
        space_id: str,
    ) -> bool:
        """Lower the counter for a post in ``space_id``."""
        return (
            await self._db.enqueue_rowcount(
                "UPDATE space_posts "
                "SET comment_count = MAX(0, comment_count - 1) "
                "WHERE id=? AND space_id=?",
                (post_id, space_id),
            )
            > 0
        )

    # ── Comments ───────────────────────────────────────────────────────

    async def add_comment(self, comment: Comment, *, space_id: str) -> bool:
        """Insert a comment, but only onto a post in ``space_id``. ``False``
        also for an id already held (a member-relayed copy, a tombstone):
        the held row is kept, never overwritten, and never an error — so a
        batch (a sync chunk) carries on past it.

        A reply's ``parent_id`` must name a comment on the *same* post —
        a thread cannot hang under a comment of another post (or space).

        ``space_post_comments`` has no ``space_id`` of its own — the scope
        lives on the parent post — so the guard is an ``EXISTS`` sub-select
        inside the same statement rather than a handler-side pre-read
        (which would race and could be skipped by a new caller).
        """
        return (
            await self._db.enqueue_rowcount(
                """
                INSERT INTO space_post_comments(
                    id, post_id, parent_id, author, type, content, media_url,
                    deleted, edited_at, created_at
                )
                SELECT ?,?,?,?,?,?,?,?,?, COALESCE(?, datetime('now'))
                 WHERE EXISTS (
                     SELECT 1 FROM space_posts WHERE id=? AND space_id=?
                 )
                   AND (
                     ? IS NULL OR EXISTS (
                         SELECT 1 FROM space_post_comments
                          WHERE id=? AND post_id=?
                     )
                   )
                ON CONFLICT(id) DO NOTHING
                """,
                (
                    comment.id,
                    comment.post_id,
                    comment.parent_id,
                    comment.author,
                    comment.type.value,
                    comment.content,
                    comment.media_url,
                    int(comment.deleted),
                    (
                        stamp_to_db(comment.edited_at)
                        if comment.edited_at is not None
                        else None
                    ),
                    _iso_or_none(comment.created_at),
                    comment.post_id,
                    space_id,
                    comment.parent_id,
                    comment.parent_id,
                    comment.post_id,
                ),
            )
            > 0
        )

    async def get_comment(self, comment_id: str) -> Comment | None:
        row = await self._db.fetchone(
            "SELECT * FROM space_post_comments WHERE id=?",
            (comment_id,),
        )
        return _row_to_space_comment(row_to_dict(row))

    async def list_comments(self, post_id: str) -> list[Comment]:
        rows = await self._db.fetchall(
            "SELECT * FROM space_post_comments WHERE post_id=? ORDER BY created_at",
            (post_id,),
        )
        return [c for c in (_row_to_space_comment(d) for d in rows_to_dicts(rows)) if c]

    async def list_comment_author_ids(self, post_id: str) -> set[str]:
        """Everyone with a live (not deleted) comment on ``post_id`` — the
        people a new comment there is "also commented" news for."""
        rows = await self._db.fetchall(
            "SELECT DISTINCT author FROM space_post_comments"
            " WHERE post_id=? AND deleted=0",
            (post_id,),
        )
        return {str(r["author"]) for r in rows}

    async def list_comments_since(
        self,
        space_id: str,
        since: str,
        *,
        limit: int = 500,
    ) -> list[tuple[str, Comment]]:
        """Comments on posts in *space_id* with ``created_at > since``.

        Returns ``(post_id, Comment)`` pairs so the resume replay can
        emit the ``post_id`` field every ``SPACE_COMMENT_*`` event
        carries. Joins ``space_post_comments`` with ``space_posts`` to
        scope by space (the comment row itself only knows its parent
        post). Soft-deleted comments are omitted from the burst.
        """
        rows = await self._db.fetchall(
            "SELECT c.* FROM space_post_comments c "
            "JOIN space_posts p ON p.id = c.post_id "
            "WHERE p.space_id=? AND c.deleted=0"
            " AND datetime(c.created_at) > datetime(?) "
            "ORDER BY c.created_at ASC LIMIT ?",
            (space_id, since, int(limit)),
        )
        out: list[tuple[str, Comment]] = []
        for d in rows_to_dicts(rows):
            comment = _row_to_space_comment(d)
            if comment is None:
                continue
            out.append((d["post_id"], comment))
        return out

    async def row_marks(self) -> tuple[int, int]:
        row = await self._db.fetchone(
            "SELECT (SELECT COALESCE(MAX(rowid), 0) FROM space_posts) AS p,"
            " (SELECT COALESCE(MAX(rowid), 0) FROM space_post_comments) AS c"
        )
        return (int(row["p"]), int(row["c"])) if row is not None else (0, 0)

    async def newest_from_household(
        self,
        space_id: str,
        instance_id: str,
        *,
        upto: tuple[int, int] | None = None,
    ) -> str | None:
        people = (
            "SELECT user_id FROM space_remote_members"
            " WHERE space_id=? AND instance_id=?"
        )
        cut_posts = cut_comments = ""
        post_cut: tuple[int, ...] = ()
        comment_cut: tuple[int, ...] = ()
        if upto is not None:
            cut_posts = " AND rowid <= ?"
            cut_comments = " AND c.rowid <= ?"
            post_cut, comment_cut = (upto[0],), (upto[1],)
        row = await self._db.fetchone(
            "SELECT MAX(t) AS t FROM ("
            " SELECT MAX(datetime(created_at)) AS t FROM space_posts"
            f" WHERE space_id=? AND author IN ({people}){cut_posts}"
            " UNION ALL"
            " SELECT MAX(datetime(c.created_at)) FROM space_post_comments c"
            " JOIN space_posts p ON p.id = c.post_id"
            f" WHERE p.space_id=? AND c.author IN ({people}){cut_comments})",
            (
                space_id,
                space_id,
                instance_id,
                *post_cut,
                space_id,
                space_id,
                instance_id,
                *comment_cut,
            ),
        )
        return str(row["t"]) if row is not None and row["t"] else None

    async def list_comments_sync_page(
        self,
        space_id: str,
        *,
        deleted: bool = False,
        cutoff: str | None = None,
        exempt_types: tuple[str, ...] = (),
        cursor: int | None = None,
        limit: int = 200,
        since: int | None = None,
    ) -> tuple[list[Comment], int | None]:
        window, window_params = retention_window_sql(
            "p.created_at", cutoff, type_col="p.type", exempt_types=exempt_types
        )
        # See ``first_changed_page``: the first incremental page starts from
        # the changed comments (CROSS JOIN fixes that order).
        changed, changed_params = changed_since_sql(
            page_stamp_col("c.sync_seq", since, cursor), since
        )
        source = (
            "space_post_comments c INDEXED BY idx_space_post_comments_sync_seq"
            " CROSS JOIN space_posts p"
            if first_changed_page(since, cursor)
            else "space_post_comments c JOIN space_posts p"
        )
        rows = rows_to_dicts(
            await self._db.fetchall(
                "SELECT c.rowid AS sync_rowid, c.* FROM "
                + source
                + " ON p.id = c.post_id"
                " WHERE p.space_id=? AND c.deleted=?"
                + ("" if deleted else " AND p.deleted=0")
                + window
                + changed
                + " AND c.rowid > ? ORDER BY c.rowid LIMIT ?",
                (
                    space_id,
                    int(deleted),
                    *window_params,
                    *changed_params,
                    cursor or 0,
                    int(limit),
                ),
            )
        )
        comments = [c for c in (_row_to_space_comment(d) for d in rows) if c]
        return comments, sync_page_cursor(rows, limit)

    async def soft_delete_comment(self, comment_id: str, *, space_id: str) -> bool:
        """Soft-delete a comment whose parent post is in ``space_id``.

        ``False`` also for a comment that is already deleted, so a replayed
        delete cannot lower the parent's counter twice.
        """
        return (
            await self._db.enqueue_rowcount(
                """
                UPDATE space_post_comments
                   SET deleted=1, content=NULL, media_url=NULL
                 WHERE id=? AND deleted=0 AND EXISTS (
                     SELECT 1 FROM space_posts
                      WHERE id = space_post_comments.post_id AND space_id=?
                 )
                """,
                (comment_id, space_id),
            )
            > 0
        )

    async def edit_comment(
        self,
        comment_id: str,
        new_content: str,
        *,
        space_id: str,
        edited_at: str | None = None,
    ) -> bool:
        """Edit a comment whose parent post is in ``space_id``.

        ``edited_at`` — see :meth:`edit`: with it, the edit lands only over
        an older stored stamp (last writer wins)."""
        return (
            await self._db.enqueue_rowcount(
                """
                UPDATE space_post_comments
                   SET content=?, edited_at=COALESCE(?, datetime('now'))
                 WHERE id=? AND deleted=0 AND EXISTS (
                     SELECT 1 FROM space_posts
                      WHERE id = space_post_comments.post_id AND space_id=?
                 )
                   AND (? IS NULL OR edited_at IS NULL
                        OR replace(edited_at, 'T', ' ') < ?)
                """,
                (new_content, edited_at, comment_id, space_id, edited_at, edited_at),
            )
            > 0
        )


# ─── Row → domain ─────────────────────────────────────────────────────────


_POST_INSERT_COLS = (
    "id, space_id, author, bot_id, linked_event_id, type, content,"
    " media_url, reactions, comment_count, pinned, deleted, edited_at,"
    " no_link_preview, moderated, file_meta_json, location_json,"
    " image_urls_json, linked_highlight_id, hidden_from_feed,"
    " link_preview_json, created_at"
)
_POST_INSERT_VALUES = (
    "?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?, COALESCE(?, datetime('now'))"
)


def _post_insert_params(space_id: str, post: Post) -> tuple:
    """The bound values for :data:`_POST_INSERT_COLS`, in order."""
    return (
        post.id,
        space_id,
        post.author,
        post.bot_id,
        post.linked_event_id,
        post.type.value,
        post.content,
        post.media_url,
        _encode_reactions(post.reactions),
        int(post.comment_count),
        int(post.pinned),
        int(post.deleted),
        # The one stored shape (``stamp_to_db``): ``edit`` compares
        # it as a string. An ISO ``…T…`` stamp here once sorted
        # after every same-day edit and dropped them.
        stamp_to_db(post.edited_at) if post.edited_at is not None else None,
        int(post.no_link_preview),
        int(post.moderated),
        _encode_file_meta(post.file_meta),
        _encode_location(post.location),
        _encode_image_urls(post.image_urls),
        post.linked_highlight_id,
        int(post.hidden_from_feed),
        _encode_link_preview(post.link_preview),
        _iso_or_none(post.created_at),
    )


def _sync_page_source(since: int | None, cursor: int | None) -> str:
    """The table a §25.6 posts / tombstones page reads, with the index it
    must use where the planner's choice would be wrong.

    The first page of an incremental run (``since`` set, no cursor) reads
    the change stamps, ``idx_space_posts_sync_seq``: the quiet check
    (``provider.is_quiet``) reads only this page every 30 min per
    (household, space) and usually finds nothing — ~0.1 ms, where the
    planner's pick, the keyset index (migration 0152), walks the whole
    space (~7 ms for 40k posts). Every other page — a full export, or an
    incremental run past its first full page, i.e. many changes — walks
    ``idx_space_posts_sync_keyset`` from the cursor: the stamp index would
    re-sort every changed row for every page (3.3 s for 38k changed).
    ``since`` set means the query has ``sync_seq > ?``, which the partial
    index requires. Same rows either way; only the plan differs.
    """
    if first_changed_page(since, cursor):
        return "space_posts INDEXED BY idx_space_posts_sync_seq"
    return "space_posts"


def _row_to_space_post(row: dict) -> Post:
    reactions = {
        k: frozenset(v) for k, v in _decode_reactions(row.get("reactions")).items()
    }
    return Post(
        id=row["id"],
        author=row["author"],
        type=PostType(row["type"]),
        created_at=parse_iso8601_optional(row.get("created_at")) or datetime.now(UTC),
        content=row.get("content"),
        media_url=row.get("media_url"),
        image_urls=_decode_image_urls(row.get("image_urls_json")),
        reactions=reactions,
        comment_count=int(row.get("comment_count") or 0),
        pinned=bool_col(row.get("pinned", 0)),
        deleted=bool_col(row.get("deleted", 0)),
        edited_at=parse_iso8601_optional(row.get("edited_at")),
        no_link_preview=bool_col(row.get("no_link_preview", 0)),
        moderated=bool_col(row.get("moderated", 0)),
        file_meta=_decode_file_meta(row.get("file_meta_json")),
        location=_decode_location(row.get("location_json")),
        bot_id=row.get("bot_id"),
        linked_event_id=row.get("linked_event_id"),
        linked_highlight_id=row.get("linked_highlight_id"),
        hidden_from_feed=bool_col(row.get("hidden_from_feed", 0)),
        link_preview=_decode_link_preview(row.get("link_preview_json")),
    )


def _row_to_space_comment(row: dict | None) -> Comment | None:
    if row is None:
        return None
    return Comment(
        id=row["id"],
        post_id=row["post_id"],
        author=row["author"],
        type=CommentType(row.get("type", "text")),
        created_at=parse_iso8601_optional(row.get("created_at")) or datetime.now(UTC),
        parent_id=row.get("parent_id"),
        content=row.get("content"),
        media_url=row.get("media_url"),
        deleted=bool_col(row.get("deleted", 0)),
        edited_at=parse_iso8601_optional(row.get("edited_at")),
    )


#: How long a reaction removal's tombstone is kept — the shared horizon of
#: the one merge rule. A removal travels ONLY as its stamp (v_93: a
#: household's reaction sets lacking a reaction is no removal — it may
#: never have received the add), so a household that missed one heals from
#: the host's stamps for as long as the tombstone lives. Bounded by the
#: per-user and per-post caps below.
REACTION_TOMBSTONE_HORIZON_S: int = TOMBSTONE_HORIZON_S

#: Entries one user may hold per post. Over it, that user's OWN oldest
#: tombstones go first, so nobody can push out someone else's.
MAX_REACTION_STAMPS_PER_USER: int = 64

#: Last-resort bound per post (oldest tombstones first, then oldest).
MAX_REACTION_STAMPS_PER_POST: int = 4096


def _discard(reactions: dict[str, set[str]], emoji: str, user_id: str) -> None:
    """Take ``user_id`` off ``emoji``; an emptied emoji goes."""
    bucket = reactions.get(emoji)
    if bucket is not None:
        bucket.discard(user_id)
        if not bucket:
            reactions.pop(emoji, None)


def _live_adds(stamps: dict[str, list], user_id: str) -> list[str]:
    """``user_id``'s stamped adds, newest first (ties by key)."""
    prefix = f"{user_id}\x00"
    keys = [k for k, (_at, added) in stamps.items() if added and k.startswith(prefix)]
    return sorted(keys, key=lambda k: (stamps[k][0], k), reverse=True)


def _settle_user_cap(
    reactions: dict[str, set[str]], stamps: dict[str, list], user_id: str
) -> None:
    """Show exactly ``user_id``'s newest
    :data:`MAX_REACTIONS_PER_USER_PER_POST` stamped adds — a pure function
    of the stamps, so every household shows the same ones whatever order
    they arrived in. One past the cap keeps its stamp and shows again when
    a newer one is taken back."""
    adds = _live_adds(stamps, user_id)
    for n, key in enumerate(adds):
        emoji = key.partition("\x00")[2]
        if n < MAX_REACTIONS_PER_USER_PER_POST:
            reactions.setdefault(emoji, set()).add(user_id)
        else:
            _discard(reactions, emoji, user_id)


def _decode_stamps(raw: object) -> dict[str, list]:
    """``reaction_stamps_json`` → ``{"user\\0emoji": [stamp, added]}``."""
    return {
        k: [str(v[0]), bool(v[1])]
        for k, v in decode_stamp_map(raw).items()
        if len(v) == 2 and isinstance(v[0], str)
    }


def _encode_stamps(stamps: dict[str, list]) -> str:
    """Bound the map by AGE first — a tombstone lives
    :data:`REACTION_TOMBSTONE_HORIZON_S` — then per user, then per post;
    each cap evicts tombstones before live entries, oldest first."""
    cutoff = tombstone_cutoff()
    for k in [k for k, (at, added) in stamps.items() if not added and at < cutoff]:
        del stamps[k]

    def _evict(keys: list[str], cap: int) -> None:
        order = sorted(keys, key=lambda k: (bool(stamps[k][1]), stamps[k][0]))
        for k in order[: max(0, len(keys) - cap)]:
            del stamps[k]

    by_user: dict[str, list[str]] = {}
    for k in stamps:
        by_user.setdefault(k.split("\x00", 1)[0], []).append(k)
    for keys in by_user.values():
        _evict(keys, MAX_REACTION_STAMPS_PER_USER)
    _evict(list(stamps), MAX_REACTION_STAMPS_PER_POST)
    return orjson.dumps(stamps, option=orjson.OPT_SORT_KEYS).decode()
