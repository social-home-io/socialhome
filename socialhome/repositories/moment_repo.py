"""Moment repository — persistence for the Momentum pillar (§Momentum).

Manages two tables:

* ``moments`` — per-author broadcast posts (text + optional image /
  short video). Holds local AND federated remote-author rows; the
  ``author_user_id`` column has no FK so peers' content can land
  alongside local content (same convention as
  ``conversation_messages.sender_user_id``).
* ``moment_reactions`` — one row per (moment_id, reactor_user_id),
  holding the current emoji.
* ``moment_saves`` — one row per (user_id, moment_id): a person keeps
  someone's moment past its expiry (decision 6b). The database drops a
  save when the moment is deleted or the person unfollows its author
  (migration 0124's triggers);
  :meth:`SqliteMomentRepo.drop_saves_from_origin` drops them on unpair.

A delete never drops the ``moments`` row: it becomes a **tombstone**
(content, media, tags and reactions wiped, ``deleted_at`` set) that lives
until the row's ``expires_at``, when :meth:`SqliteMomentRepo.prune_expired`
removes it like any other expired moment. Every read below skips
tombstones, and :meth:`SqliteMomentRepo.save` never writes over one — so a
replayed or late-arriving create for a deleted id cannot bring it back.

The visibility query in :meth:`list_visible_to` does *all* the
filtering in one statement: drop blocked authors, collapse the
author-chosen retention (``expires_at``, 1–30 days) to 24 h for
non-followers, and apply the
``before`` cursor for pagination.
"""

from __future__ import annotations

from collections.abc import Collection
from datetime import UTC, datetime
from typing import Protocol, runtime_checkable

import orjson

from ..db import AsyncDatabase
from ..domain.moment import (
    MOMENT_DEFAULT_MAX_HOPS,
    MOMENT_MAX_HOPS,
    Moment,
    MomentReaction,
    MomentReactionRoute,
    MomentReactionSummary,
    MomentTombstone,
    SavedMoment,
    extract_hashtags,
    normalize_hashtag,
    reaction_counts_valid,
)
from .base import row_to_dict, rows_to_dicts
from .cp_repo import (
    GUARDIAN_BLOCK_COUNTERPARTS_SQL,
    guardian_block_counterparts_sql,
)
from .user_repo import active_user_sql

#: A protected account (§CP.R) sees moments from its own household and its
#: directly paired households only — the circle its own ``no_relay`` moments
#: reach (owner decision 14, 2026-10-25). Never one that arrived through a
#: GFS (``received_via = 'gfs'`` — a stranger's public moment another member
#: of the household follows), never one relayed from 2+ hops away
#: (``hop_count > 1``; the inbound handler stores a relayed copy at hop ≥ 2
#: whatever the relay claims). Moments written here are hop 1. Read-time, per
#: viewer: the row is household-wide. Binds the viewer once.
_PROTECTED_CIRCLE_SQL = """
    NOT (
        (m.received_via = 'gfs' OR m.hop_count > 1)
        AND EXISTS (
            SELECT 1 FROM users
             WHERE user_id = ? AND child_protection_enabled = 1
        )
    )
"""

#: A moment written on this household (``received_via = 'self'``) and not
#: deleted: kept for its author past ``expires_at`` (decision 6a — "your
#: moments stay in your archive"). Local only: other households prune their
#: copy at the signed ``expires_at`` as before; nothing on the wire changes.
_OWN_ARCHIVED_SQL = "(m.received_via = 'self' AND m.deleted_at IS NULL)"

#: Somebody here saved the moment (decision 6b). A tombstone never has a
#: save (migration 0124 drops them on delete).
_SAVED_BY_ANYONE_SQL = (
    "EXISTS (SELECT 1 FROM moment_saves AS s WHERE s.moment_id = m.id)"
)

#: What :meth:`SqliteMomentRepo.prune_expired` removes: every row past its
#: ``expires_at`` except a live moment kept in its author's archive or
#: saved by someone here (kept, with its file, while any save of it
#: exists). A tombstone (own or not) still goes at expiry.
_PRUNABLE_SQL = (
    "datetime(m.expires_at) < datetime('now') AND NOT "
    + _OWN_ARCHIVED_SQL
    + " AND NOT "
    + _SAVED_BY_ANYONE_SQL
)


def follows_author_sql(follower: str = "?", author: str = "m.author_user_id") -> str:
    """*follower* follows *author* — on a paired household (``user_follows``)
    or through a GFS (``moment_public_follows``): both are a follow. Each
    argument is a SQL expression — a bind placeholder or a column of the
    outer query; the one fragment the reads and the storage rule share."""
    return f"""
    (
        EXISTS (
            SELECT 1 FROM user_follows
             WHERE follower_user_id = {follower} AND followed_user_id = {author}
        )
        OR EXISTS (
            SELECT 1 FROM moment_public_follows
             WHERE follower_user_id = {follower} AND followed_user_id = {author}
        )
    )
"""


#: The viewer follows the moment's author: a follow keeps the author's
#: moments until their ``expires_at`` (decision 6d). Binds the viewer twice.
_FOLLOWS_AUTHOR_SQL = follows_author_sql()

#: A current person of this household (``users AS u``): active and not
#: deleted. The storage rule (:meth:`SqliteMomentRepo.has_visible_recipient`)
#: and the look (:meth:`SqliteMomentRepo.moment_look_hops`) count the same
#: people, so a removed person neither keeps moments here nor widens the look.
_LOCAL_PERSON_SQL = active_user_sql("u")

#: Within the viewer's reach of sight: the row's ``hop_count`` is at most the
#: viewer's ``max_hops``, or the viewer follows the author — a follow shows
#: the author's moments whatever the viewer's ``max_hops`` (v_96; the same
#: rule :meth:`SqliteMomentRepo.has_visible_recipient` stores by, so "stored"
#: and "seen" stay one rule). Child protection (:data:`_PROTECTED_CIRCLE_SQL`)
#: still applies on top. Binds the viewer twice, then the hop cap — the cap
#: must stay the last placeholder (every ``count("?") - 1`` bind helper below
#: relies on it), which is why ``hop_count <= ?`` comes after the EXISTS.
_WITHIN_HOPS_SQL = f"({_FOLLOWS_AUTHOR_SQL} OR m.hop_count <= ?)"

#: What the inbox shows a viewer — the one rule :meth:`list_visible_to` and
#: :meth:`get_readable` share, so a detail read can never show what the
#: inbox hides: no personal block (§Privacy) or guardian block (§CP.F2,
#: either way) between viewer and author; not expired or deleted; the viewer
#: follows the author (then until its ``expires_at``, whatever their
#: ``max_hops`` — :data:`_WITHIN_HOPS_SQL`), or it is younger than 24 h and
#: within their ``max_hops`` — ``(24 h ∨ F) ∧ (F ∨ hops)`` written as
#: ``F ∨ (24 h ∧ hops)``, one follow check; and, for a protected account (§CP.R),
#: only a moment from its household or a paired one
#: (:data:`_PROTECTED_CIRCLE_SQL`) — the row is household-wide, so the
#: filter is per viewer. Binds the viewer
#: :data:`_VISIBLE_VIEWER_BINDS` times, then the hop cap.
_VISIBLE_SQL = f"""
    {_PROTECTED_CIRCLE_SQL}
    AND m.author_user_id NOT IN (
        SELECT blocked_user_id FROM user_blocks WHERE blocker_user_id = ?
    )
    AND m.author_user_id NOT IN ({GUARDIAN_BLOCK_COUNTERPARTS_SQL})
    AND datetime(m.expires_at) > datetime('now')
    AND m.deleted_at IS NULL
    AND (
        {_FOLLOWS_AUTHOR_SQL}
        OR (
            (julianday('now') - julianday(m.created_at)) * 24 < 24
            AND m.hop_count <= ?
        )
    )
"""

#: How many times :data:`_VISIBLE_SQL` binds the viewer (every placeholder
#: but the trailing hop cap).
_VISIBLE_VIEWER_BINDS = _VISIBLE_SQL.count("?") - 1

#: A moment the viewer saved (decision 6b): readable past the 24 h window
#: and past its expiry, for them only — still never across a personal or
#: guardian block (§CP.F2), never one from outside a protected account's
#: circle (§CP.R — a save made before protection was turned on stays
#: hidden), within the viewer's ``max_hops`` unless they follow the author
#: (:data:`_WITHIN_HOPS_SQL`). Binds the viewer
#: :data:`_SAVED_VIEWER_BINDS` times, then the hop cap.
_SAVED_READABLE_SQL = f"""
    EXISTS (
        SELECT 1 FROM moment_saves AS s
         WHERE s.moment_id = m.id AND s.user_id = ?
    )
    AND {_PROTECTED_CIRCLE_SQL}
    AND m.author_user_id NOT IN (
        SELECT blocked_user_id FROM user_blocks WHERE blocker_user_id = ?
    )
    AND m.author_user_id NOT IN ({GUARDIAN_BLOCK_COUNTERPARTS_SQL})
    AND m.deleted_at IS NULL
    AND {_WITHIN_HOPS_SQL}
"""

#: How many times :data:`_SAVED_READABLE_SQL` binds the viewer.
_SAVED_VIEWER_BINDS = _SAVED_READABLE_SQL.count("?") - 1

#: What one viewer may read: their own live moment (one written here also
#: past its expiry — :data:`_OWN_ARCHIVED_SQL`), anything the inbox shows
#: them (:data:`_VISIBLE_SQL`), or a moment they saved
#: (:data:`_SAVED_READABLE_SQL`). The detail read uses it, so it never
#: shows what the inbox and the Saved list hide. Bind with
#: :func:`_readable_params`.
_READABLE_SQL = f"""
    (
      (m.author_user_id = ? AND m.deleted_at IS NULL
       AND ({_OWN_ARCHIVED_SQL} OR datetime(m.expires_at) > datetime('now')))
      OR ({_VISIBLE_SQL})
      OR ({_SAVED_READABLE_SQL})
    )
"""


#: One person's ``moments.max_hops`` (``u`` = their ``users`` row) as the
#: parser reads it (:func:`~socialhome.services.user_preferences
#: .parse_moment_preferences`): an integer clamped to
#: ``[1, MOMENT_MAX_HOPS]``, anything else — missing, a bool, a string, a
#: fraction, a blob that isn't JSON — the default. Bind
#: :data:`_VIEWER_HOPS_PARAMS`.
_VIEWER_HOPS_SQL = """
    (CASE WHEN json_valid(u.preferences_json)
           AND json_type(u.preferences_json, '$.moments.max_hops') = 'integer'
          THEN MAX(1, MIN(CAST(json_extract(
                   u.preferences_json, '$.moments.max_hops') AS INTEGER), ?))
          ELSE ? END)
"""
_VIEWER_HOPS_PARAMS: tuple[int, int] = (MOMENT_MAX_HOPS, MOMENT_DEFAULT_MAX_HOPS)


def _capped_hops(max_hops: int) -> int:
    """``max_hops`` clamped to the wire cap ``[1, MOMENT_MAX_HOPS]`` (below 1
    would hide even the viewer's own)."""
    return max(1, min(int(max_hops), MOMENT_MAX_HOPS))


def _saved_params(viewer_user_id: str, max_hops: int) -> tuple:
    """Bindings for :data:`_SAVED_READABLE_SQL`."""
    return (*(viewer_user_id,) * _SAVED_VIEWER_BINDS, _capped_hops(max_hops))


def _readable_params(viewer_user_id: str, max_hops: int) -> tuple:
    """Bindings for :data:`_READABLE_SQL`."""
    return (
        viewer_user_id,
        *(viewer_user_id,) * _VISIBLE_VIEWER_BINDS,
        _capped_hops(max_hops),
        *_saved_params(viewer_user_id, max_hops),
    )


#: What one viewer may read of a *thread*: the inbox rule without its
#: 24-hour window. A reply drops out for a personal or guardian block, child
#: protection (§CP.R), the viewer's ``max_hops`` (unless they follow whoever
#: wrote it, :data:`_WITHIN_HOPS_SQL`) or expiry — never because
#: it is a day old and the viewer doesn't follow whoever wrote it, which
#: would empty a thread whose root (a followed author's) is still readable
#: and shrink its count. Binds the viewer, then the hop cap (last); bind with
#: :func:`_thread_params`.
_THREAD_READABLE_SQL = f"""
    (
      (m.author_user_id = ? AND m.deleted_at IS NULL
       AND ({_OWN_ARCHIVED_SQL} OR datetime(m.expires_at) > datetime('now')))
      OR (
        {_PROTECTED_CIRCLE_SQL}
        AND m.author_user_id NOT IN (
            SELECT blocked_user_id FROM user_blocks WHERE blocker_user_id = ?
        )
        AND m.author_user_id NOT IN ({GUARDIAN_BLOCK_COUNTERPARTS_SQL})
        AND datetime(m.expires_at) > datetime('now')
        AND m.deleted_at IS NULL
        AND {_WITHIN_HOPS_SQL}
      )
    )
"""


def _thread_params(viewer_user_id: str, max_hops: int) -> tuple:
    """Bindings for :data:`_THREAD_READABLE_SQL`: the viewer for every
    placeholder but the last, then ``max_hops`` clamped (:func:`_capped_hops`)."""
    capped_hops = _capped_hops(max_hops)
    return (*(viewer_user_id,) * (_THREAD_READABLE_SQL.count("?") - 1), capped_hops)


@runtime_checkable
class AbstractMomentRepo(Protocol):
    async def save(self, moment: Moment) -> Moment: ...
    async def get(
        self,
        moment_id: str,
        *,
        include_deleted: bool = False,
    ) -> Moment | None: ...
    async def delete(self, moment_id: str) -> None: ...
    async def tombstone(
        self,
        moment_id: str,
        *,
        author_user_id: str,
        origin_instance_id: str,
        expires_at: str,
        hop_count: int = 1,
    ) -> MomentTombstone: ...
    async def delete_by_author(self, author_user_id: str) -> int: ...
    async def list_visible_to(
        self,
        viewer_user_id: str,
        *,
        before: str | None = None,
        limit: int = 50,
        tag: str | None = None,
        max_hops: int = MOMENT_DEFAULT_MAX_HOPS,
        top_level: bool = False,
    ) -> list[Moment]: ...
    async def latest_replies(
        self,
        parent_ids: list[str],
        viewer_user_id: str,
        *,
        max_hops: int = MOMENT_DEFAULT_MAX_HOPS,
    ) -> dict[str, Moment]: ...
    async def list_public_for(
        self,
        author_user_id: str,
        *,
        limit: int = 50,
    ) -> list[Moment]: ...
    async def list_replies(
        self,
        parent_moment_id: str,
        *,
        viewer_user_id: str | None = None,
        max_hops: int = MOMENT_DEFAULT_MAX_HOPS,
    ) -> list[Moment]: ...
    async def get_readable(
        self,
        moment_id: str,
        viewer_user_id: str,
        *,
        max_hops: int = MOMENT_DEFAULT_MAX_HOPS,
    ) -> Moment | None: ...
    async def mark_public(self, moment_id: str) -> None: ...
    async def latest_top_level_at(
        self,
        author_user_id: str,
        *,
        since_iso: str,
    ) -> str | None: ...
    async def has_visible_recipient(
        self,
        *,
        author_user_id: str,
        hop_count: int,
        via_gfs: bool = False,
    ) -> bool: ...
    async def moment_look_hops(self) -> int: ...
    async def public_follow_pins(self, author_user_id: str) -> frozenset[str]: ...

    # Reactions -----------------------------------------------------------
    async def set_reaction(
        self,
        moment_id: str,
        reactor_user_id: str,
        emoji: str,
    ) -> None: ...
    async def clear_reaction(
        self,
        moment_id: str,
        reactor_user_id: str,
    ) -> None: ...
    async def list_reactions(self, moment_id: str) -> list[MomentReaction]: ...
    async def apply_reaction_at(
        self,
        moment_id: str,
        reactor_user_id: str,
        emoji: str | None,
        *,
        reacted_at: str,
    ) -> bool: ...

    # Reaction routes (v_67) -----------------------------------------------
    async def add_reaction_route(
        self,
        moment_id: str,
        route: MomentReactionRoute,
        *,
        keep: int,
        replace: Collection[str] = (),
    ) -> bool: ...
    async def get_reaction_routes(
        self, moment_ids: list[str]
    ) -> dict[str, tuple[MomentReactionRoute, ...]]: ...

    # Reaction totals (v_69) -----------------------------------------------
    async def set_reaction_summary(
        self,
        moment_id: str,
        summary: MomentReactionSummary,
        *,
        author_user_id: str,
        origin_instance_id: str,
    ) -> bool: ...
    async def get_reaction_summaries(
        self, moment_ids: list[str]
    ) -> dict[str, MomentReactionSummary]: ...
    async def reaction_tallies(
        self, moment_ids: list[str]
    ) -> dict[str, dict[str, int]]: ...
    async def my_reactions(
        self, moment_ids: list[str], viewer_user_id: str
    ) -> dict[str, tuple[str, str]]: ...
    async def list_own_live_since(self, since_iso: str) -> list[Moment]: ...

    # Engagement counters --------------------------------------------------
    async def count_engagement_for(
        self,
        moment_ids: list[str],
        *,
        viewer_user_id: str | None = None,
        max_hops: int = MOMENT_DEFAULT_MAX_HOPS,
    ) -> dict[str, dict[str, int]]: ...

    # Hashtags ------------------------------------------------------------
    async def list_hashtags_for(self, moment_id: str) -> list[str]: ...
    async def list_top_hashtags(
        self,
        viewer_user_id: str,
        *,
        limit: int = 20,
        max_hops: int = MOMENT_DEFAULT_MAX_HOPS,
    ) -> list[tuple[str, int]]: ...

    # Retention -----------------------------------------------------------
    async def list_expired_media_urls(self) -> list[str]: ...
    async def prune_expired(self) -> int: ...
    async def list_own_archive(
        self,
        author_user_id: str,
        *,
        before: str | None = None,
        limit: int = 50,
    ) -> list[Moment]: ...
    async def list_own_media(
        self, author_user_id: str | None = None
    ) -> list[Moment]: ...
    async def clear_media(self, moment_id: str) -> bool: ...

    # Saves (decision 6b) -------------------------------------------------
    async def add_save(self, user_id: str, moment_id: str) -> bool: ...
    async def remove_save(self, user_id: str, moment_id: str) -> None: ...
    async def saved_ids(self, user_id: str, moment_ids: list[str]) -> set[str]: ...
    async def list_saved(
        self,
        user_id: str,
        *,
        before: str | None = None,
        limit: int = 50,
        max_hops: int = MOMENT_DEFAULT_MAX_HOPS,
    ) -> list[SavedMoment]: ...
    async def list_saved_media(
        self, user_id: str | None = None
    ) -> list[SavedMoment]: ...
    async def clear_saved_media(self, moment_id: str, user_id: str) -> bool: ...
    async def drop_saves_from_origin(self, instance_id: str) -> int: ...


class SqliteMomentRepo:
    """SQLite-backed :class:`AbstractMomentRepo`."""

    __slots__ = ("_db",)

    def __init__(self, db: AsyncDatabase) -> None:
        self._db = db

    async def save(self, moment: Moment) -> Moment:
        """Upsert by id. Inbound federation handlers call this with
        the dedup-by-id semantics the relay needs.

        Re-extracts hashtags from the (possibly edited) content and
        rewrites the ``moment_hashtags`` rows so the trending list
        and the tag-filter query stay correct after a relayed update.
        """
        await self._db.enqueue(
            """
            INSERT INTO moments(
                id, author_user_id, content, media_url, media_type,
                duration_ms, parent_moment_id, origin_instance_id,
                created_at, expires_at, hop_count, is_public,
                received_via, received_via_gfs_id, reach
            ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT(id) DO UPDATE SET
                content=excluded.content,
                media_url=excluded.media_url,
                media_type=excluded.media_type,
                duration_ms=excluded.duration_ms,
                expires_at=excluded.expires_at,
                hop_count=excluded.hop_count,
                is_public=excluded.is_public,
                received_via=excluded.received_via,
                received_via_gfs_id=excluded.received_via_gfs_id,
                reach=excluded.reach
            WHERE moments.deleted_at IS NULL
            """,
            (
                moment.id,
                moment.author_user_id,
                moment.content,
                moment.media_url,
                moment.media_type,
                moment.duration_ms,
                moment.parent_moment_id,
                moment.origin_instance_id,
                moment.created_at,
                moment.expires_at,
                int(moment.hop_count),
                int(moment.is_public),
                moment.received_via,
                moment.received_via_gfs_id,
                moment.reach,
            ),
        )
        # DELETE-INSERT keeps the tag set in sync with the latest
        # content. Cheap because moment_hashtags is keyed on
        # (moment_id, tag) and a moment has at most
        # ``MOMENT_MAX_HASHTAGS_PER_POST`` rows.
        await self._db.enqueue(
            "DELETE FROM moment_hashtags WHERE moment_id=?",
            (moment.id,),
        )
        for tag in extract_hashtags(moment.content):
            await self._db.enqueue(
                "INSERT OR IGNORE INTO moment_hashtags(moment_id, tag)"
                " SELECT ?, ? WHERE EXISTS("
                "SELECT 1 FROM moments WHERE id=? AND deleted_at IS NULL)",
                (moment.id, tag, moment.id),
            )
        return moment

    async def get(
        self,
        moment_id: str,
        *,
        include_deleted: bool = False,
    ) -> Moment | None:
        """The live moment, or ``None``. ``include_deleted`` also returns a
        tombstone (``deleted_at`` set) — for the id→author binding check."""
        row = await self._db.fetchone(
            "SELECT * FROM moments WHERE id=?"
            + ("" if include_deleted else " AND deleted_at IS NULL"),
            (moment_id,),
        )
        return _row_to_moment(row_to_dict(row))

    async def delete(self, moment_id: str) -> None:
        """Turn a stored moment into a tombstone; no-op for an unknown id."""
        await self._db.transact(
            lambda conn: _tombstone_rows(conn, "id=?", (moment_id,)),
        )

    async def tombstone(
        self,
        moment_id: str,
        *,
        author_user_id: str,
        origin_instance_id: str,
        expires_at: str,
        hop_count: int = 1,
    ) -> MomentTombstone:
        """Record that ``moment_id`` was deleted, stored or not.

        ``hop_count`` is the hop this copy of the delete came at (v_96): a
        new tombstone and a wiped moment take it (the delete's hop, not the
        create's — a far delete wiping a moment held closer must leave room
        for the genuine one), and a held tombstone lowered by a closer copy
        reports :attr:`MomentTombstone.CLOSER` — so a far copy landing first
        never suppresses the genuine closer one. Once a tombstone, the hop
        only ever goes down.

        A stored row is wiped in place and keeps its own ``expires_at`` (a
        replay of its create carries the same expiry, so it is refused for
        as long as it could be shown). An unknown id gets a content-free
        row expiring at ``expires_at`` — the caller passes the maximum
        moment lifetime, so the delete is held until any create for it
        could arrive. Says what changed, in one transaction:
        :attr:`MomentTombstone.REMOVED` (a live moment wiped),
        :attr:`~MomentTombstone.RECORDED` (a new tombstone for an id never
        held) or :attr:`~MomentTombstone.ALREADY` (nothing — a replay).
        """

        def _run(conn) -> MomentTombstone:
            if _tombstone_rows(conn, "id=?", (moment_id,)) > 0:
                conn.execute(
                    "UPDATE moments SET hop_count=? WHERE id=?",
                    (hop_count, moment_id),
                )
                return MomentTombstone.REMOVED
            cur = conn.execute(
                "INSERT OR IGNORE INTO moments(id, author_user_id, content,"
                " origin_instance_id, expires_at, received_via, deleted_at,"
                " hop_count)"
                " VALUES(?, ?, '', ?, ?, 'household', datetime('now'), ?)",
                (moment_id, author_user_id, origin_instance_id, expires_at, hop_count),
            )
            if cur.rowcount > 0:
                return MomentTombstone.RECORDED
            lowered = conn.execute(
                "UPDATE moments SET hop_count=? WHERE id=?"
                " AND deleted_at IS NOT NULL AND hop_count>?",
                (hop_count, moment_id, hop_count),
            )
            if lowered.rowcount > 0:
                return MomentTombstone.CLOSER
            return MomentTombstone.ALREADY

        return await self._db.transact(_run)

    async def delete_by_author(self, author_user_id: str) -> int:
        """Tombstone every moment authored by ``author_user_id``.

        Drives the §Connection-Detail visibility cascade: when an inbound
        ``USER_REMOVED`` lands for this user, every moment they ever
        posted is removed from our local view. Forward-only would leave
        orphan content from a user whose row was just deprovisioned —
        the receiver-side rule treats hide as full removal, matching
        the "hide = remove" UX the SPA copy promises.
        """
        return await self._db.transact(
            lambda conn: _tombstone_rows(conn, "author_user_id=?", (author_user_id,)),
        )

    async def list_visible_to(
        self,
        viewer_user_id: str,
        *,
        before: str | None = None,
        limit: int = 50,
        tag: str | None = None,
        max_hops: int = MOMENT_DEFAULT_MAX_HOPS,
        top_level: bool = False,
    ) -> list[Moment]:
        """One query covers blocks, retention, hop visibility, and
        the cursor.

        Visibility:
        * Author is not on the viewer's :table:`user_blocks`, and no
          guardian block (§CP.F2) separates the two.
        * EITHER the moment is < 24 h old, OR the viewer follows the
          author — directly or through a GFS — (then until the moment's
          ``expires_at``, the author's choice of 1–30 days).
        * The row's ``hop_count`` is ≤ the viewer's ``max_hops``
          preference (default 3), or the viewer follows the author.
        * ``before`` is an ISO-8601 ``created_at`` cursor; ``NULL``
          fetches from newest.
        * ``tag`` (lowercase) restricts the result to moments tagged
          with that hashtag — used by the Browse / archive page.
        * ``top_level`` leaves replies out (the Moments list shows each
          thread once, under its root — replies never eat the page, B13).
        """
        limit = max(1, min(int(limit), 100))
        normalised_tag = normalize_hashtag(tag) if tag else None
        # Clamp ``max_hops`` to [1, MOMENT_MAX_HOPS]: a value below 1
        # would hide every row including the user's own moments.
        capped_hops = _capped_hops(max_hops)
        rows = await self._db.fetchall(
            f"""
            SELECT m.* FROM moments AS m
             WHERE {_VISIBLE_SQL}
               AND (? = 0 OR m.parent_moment_id IS NULL)
               AND (? IS NULL OR m.created_at < ?)
               AND (
                 ? IS NULL OR EXISTS (
                     SELECT 1 FROM moment_hashtags
                      WHERE moment_id = m.id AND tag = ?
                 )
               )
             ORDER BY m.created_at DESC
             LIMIT ?
            """,
            (
                *(viewer_user_id,) * _VISIBLE_VIEWER_BINDS,
                capped_hops,
                1 if top_level else 0,
                before,
                before,
                normalised_tag,
                normalised_tag,
                limit,
            ),
        )
        return [m for m in (_row_to_moment(d) for d in rows_to_dicts(rows)) if m]

    async def has_visible_recipient(
        self,
        *,
        author_user_id: str,
        hop_count: int,
        via_gfs: bool = False,
    ) -> bool:
        """True iff at least one local user will see this moment — the
        storage rule (``docs/protocol/momentum.md`` § Storage). Used by the
        inbound federation handler to skip the local persist when no one
        wants the row (pure pass-through — relay continues).

        A user "will see" it iff:
        * They are a current person here (:data:`_LOCAL_PERSON_SQL` —
          active, not deleted; the same people :meth:`moment_look_hops`
          counts).
        * No personal block (:table:`user_blocks`) and no guardian block
          (§CP.F2, either way) separates them from the author.
        * They are not a protected account (§CP.R), or the moment is from a
          paired household (``hop_count`` 1) and did not come through a GFS
          (``via_gfs`` — the GFS inbound path asks with it) — a protected
          account sees no moment from further away or through a GFS
          (:data:`_PROTECTED_CIRCLE_SQL`), whomever it follows.
        * Their ``moments.max_hops`` preference (read from
          ``users.preferences_json``) is ≥ ``hop_count``, **or** they follow
          the author (``user_follows`` / ``moment_public_follows``) — a
          follow shows the author's moments whatever ``max_hops`` says, the
          same rule the reads apply (:data:`_WITHIN_HOPS_SQL`).

        The GFS path asks at hop 1 (a GFS row is stored at hop 1), so any
        current, unblocked adult here keeps it — not only its follower —
        exactly as the reads show a GFS moment to every adult for 24 h.

        The preference is read inline (:data:`_VIEWER_HOPS_SQL`) so we
        don't have to load every user just to compute the gate. Rows
        without a usable ``moments.max_hops`` default to
        :data:`MOMENT_DEFAULT_MAX_HOPS` (3 — matches new accounts).
        """
        hop = int(hop_count)
        protected_counts = int(hop <= 1 and not via_gfs)
        row = await self._db.fetchone(
            f"""
            SELECT 1 FROM users AS u
             WHERE {_LOCAL_PERSON_SQL}
               AND NOT EXISTS (
                 SELECT 1 FROM user_blocks
                  WHERE blocker_user_id = u.user_id
                    AND blocked_user_id = ?
             )
               AND ? NOT IN ({guardian_block_counterparts_sql("u.user_id")})
               AND (u.child_protection_enabled = 0 OR ? = 1)
               AND (
                 {_VIEWER_HOPS_SQL} >= ?
                 OR {follows_author_sql("u.user_id", "?")}
               )
             LIMIT 1
            """,
            (
                author_user_id,
                author_user_id,
                protected_counts,
                *_VIEWER_HOPS_PARAMS,
                hop,
                author_user_id,
                author_user_id,
            ),
        )
        return row is not None

    async def moment_look_hops(self) -> int:
        """v_96 (decision C) — how far this household looks: the widest
        ``moments.max_hops`` among its active, non-protected people
        (:data:`_VIEWER_HOPS_SQL`: 1–5, 3 for anyone who chose nothing), or
        ``1`` when there is none — a protected account sees hop 1 only,
        whatever its preference. Paired households send a hop-4 or hop-5
        copy only to a household that looks that far."""
        row = await self._db.fetchone(
            f"""
            SELECT MAX({_VIEWER_HOPS_SQL}) AS look FROM users AS u
             WHERE u.child_protection_enabled = 0
               AND {_LOCAL_PERSON_SQL}
            """,
            _VIEWER_HOPS_PARAMS,
        )
        look = row["look"] if row is not None else None
        return int(look) if look is not None else 1

    async def public_follow_pins(self, author_user_id: str) -> frozenset[str]:
        """The home-household keys (64-hex Ed25519) pinned for
        *author_user_id* by anyone here who follows them through a GFS
        (``moment_public_follows.followed_instance_pk``) — empty when nobody
        does. The mesh inbound binds such an author's moments to that
        household."""
        rows = await self._db.fetchall(
            "SELECT DISTINCT followed_instance_pk FROM moment_public_follows"
            " WHERE followed_user_id = ?",
            (author_user_id,),
        )
        return frozenset(str(r["followed_instance_pk"]) for r in rows)

    async def list_public_for(
        self,
        author_user_id: str,
        *,
        limit: int = 50,
    ) -> list[Moment]:
        """The author's current PUBLIC, non-expired moments, newest-first.

        Drives the §Momentum-public live index a guest reads through the
        GFS over WebRTC (or the GFS-relay fallback). The predicate is the
        privacy invariant: ONLY ``is_public=1`` rows whose ``expires_at``
        is still in the future are ever returned — private / household
        moments and expired rows are excluded at the query layer so no
        non-public byte can leak onto the public stream.
        """
        limit = max(1, min(int(limit), 100))
        rows = await self._db.fetchall(
            """
            SELECT * FROM moments
             WHERE author_user_id = ? AND is_public = 1
               AND deleted_at IS NULL
               AND datetime(expires_at) > datetime('now')
             ORDER BY created_at DESC
             LIMIT ?
            """,
            (author_user_id, limit),
        )
        return [m for m in (_row_to_moment(d) for d in rows_to_dicts(rows)) if m]

    async def mark_public(self, moment_id: str) -> None:
        """Mark a moment received from another household as public: the
        author also published it through a GFS, and that verified copy
        arrived after the paired one. Only that flag changes — content,
        hops and where the row came from stay. Never a moment authored
        here (``received_via='self'`` decides its own) or a tombstone."""
        await self._db.enqueue(
            "UPDATE moments SET is_public = 1"
            " WHERE id = ? AND received_via != 'self' AND deleted_at IS NULL",
            (moment_id,),
        )

    async def get_readable(
        self,
        moment_id: str,
        viewer_user_id: str,
        *,
        max_hops: int = MOMENT_DEFAULT_MAX_HOPS,
    ) -> Moment | None:
        """``moment_id`` iff *viewer_user_id* may read it: its author (while
        it is live, or from their archive once expired), or anyone the inbox
        would show it to
        (:data:`_VISIBLE_SQL`). ``None`` for an unknown id and a hidden one
        alike."""
        row = await self._db.fetchone(
            f"SELECT m.* FROM moments AS m WHERE m.id = ? AND {_READABLE_SQL}",
            (moment_id, *_readable_params(viewer_user_id, max_hops)),
        )
        return _row_to_moment(row_to_dict(row)) if row is not None else None

    async def list_replies(
        self,
        parent_moment_id: str,
        *,
        viewer_user_id: str | None = None,
        max_hops: int = MOMENT_DEFAULT_MAX_HOPS,
    ) -> list[Moment]:
        """Replies in chronological order so the thread reads top-down.

        With ``viewer_user_id``, only the replies that viewer may read —
        :data:`_THREAD_READABLE_SQL`, the inbox rule without its 24-hour
        window: no personal or guardian block, within ``max_hops``, for a
        protected viewer only a reply from its household or a paired one
        (§CP.R)."""
        if viewer_user_id is None:
            rows = await self._db.fetchall(
                "SELECT * FROM moments WHERE parent_moment_id=?"
                " AND deleted_at IS NULL ORDER BY created_at ASC",
                (parent_moment_id,),
            )
        else:
            rows = await self._db.fetchall(
                f"SELECT m.* FROM moments AS m WHERE m.parent_moment_id=?"
                f" AND {_THREAD_READABLE_SQL} ORDER BY m.created_at ASC",
                (parent_moment_id, *_thread_params(viewer_user_id, max_hops)),
            )
        return [m for m in (_row_to_moment(d) for d in rows_to_dicts(rows)) if m]

    async def latest_replies(
        self,
        parent_ids: list[str],
        viewer_user_id: str,
        *,
        max_hops: int = MOMENT_DEFAULT_MAX_HOPS,
    ) -> dict[str, Moment]:
        """``{root id: its newest reply}`` that *viewer_user_id* may read
        (:data:`_THREAD_READABLE_SQL`, the rule :meth:`list_replies` and the
        reply count use) — the reply a list card shows nested under its
        root. Roots without a readable reply are absent. One query."""
        if not parent_ids:
            return {}
        placeholders = ",".join("?" for _ in parent_ids)
        rows = await self._db.fetchall(
            f"""
            SELECT * FROM (
                SELECT m.*, ROW_NUMBER() OVER (
                    PARTITION BY m.parent_moment_id
                    ORDER BY m.created_at DESC, m.id DESC
                ) AS rn
                  FROM moments AS m
                 WHERE m.parent_moment_id IN ({placeholders})
                   AND {_THREAD_READABLE_SQL}
            ) WHERE rn = 1
            """,
            (*parent_ids, *_thread_params(viewer_user_id, max_hops)),
        )
        out: dict[str, Moment] = {}
        for d in rows_to_dicts(rows):
            m = _row_to_moment(d)
            if m is not None and m.parent_moment_id is not None:
                out[m.parent_moment_id] = m
        return out

    async def latest_top_level_at(
        self,
        author_user_id: str,
        *,
        since_iso: str,
    ) -> str | None:
        """``created_at`` of the author's newest top-level moment since
        ``since_iso``, or ``None``. Top-level moments only — replies are
        exempt from the rate limit (a reply's tombstone keeps its parent).
        A deleted one (its tombstone keeps ``created_at``) still counts: a
        delete never gives the slot back (owner 2026-11-24), the rule
        relays hold a signed author to. Only moments written here
        (``received_via='self'``) — a delivered row never blocks a local
        person."""
        row = await self._db.fetchone(
            "SELECT MAX(created_at) AS last FROM moments "
            "WHERE author_user_id=? AND created_at>=? "
            "AND parent_moment_id IS NULL AND received_via='self'",
            (author_user_id, since_iso),
        )
        return str(row["last"]) if row and row["last"] is not None else None

    # ── Reactions ──────────────────────────────────────────────────────

    async def set_reaction(
        self,
        moment_id: str,
        reactor_user_id: str,
        emoji: str,
    ) -> None:
        await self._db.enqueue(
            """
            INSERT INTO moment_reactions(moment_id, reactor_user_id, emoji)
            VALUES(?, ?, ?)
            ON CONFLICT(moment_id, reactor_user_id) DO UPDATE SET
                emoji=excluded.emoji,
                reacted_at=datetime('now')
            """,
            (moment_id, reactor_user_id, emoji),
        )

    async def clear_reaction(
        self,
        moment_id: str,
        reactor_user_id: str,
    ) -> None:
        await self._db.enqueue(
            "DELETE FROM moment_reactions WHERE moment_id=? AND reactor_user_id=?",
            (moment_id, reactor_user_id),
        )

    async def apply_reaction_at(
        self,
        moment_id: str,
        reactor_user_id: str,
        emoji: str | None,
        *,
        reacted_at: str,
    ) -> bool:
        """Apply a reaction made at *reacted_at* (``YYYY-MM-DD
        HH:MM:SS.mmm`` UTC, the column's shape with milliseconds) only when
        it is newer than both the stored reaction and the stored removal —
        reactions routed from far away (v_67) can arrive out of order or be
        replayed. ``emoji is None`` removes it and keeps a removal watermark
        (``moment_reaction_removals``, migration 0125) so an older add can
        never bring it back, even after a restart. Returns whether a
        reaction row changed; one transaction, live moments only."""

        def _run(conn) -> bool:
            if (
                conn.execute(
                    "SELECT 1 FROM moments WHERE id=? AND deleted_at IS NULL",
                    (moment_id,),
                ).fetchone()
                is None
            ):
                return False
            key = (moment_id, reactor_user_id)
            stored = conn.execute(
                "SELECT emoji, reacted_at FROM moment_reactions"
                " WHERE moment_id=? AND reactor_user_id=?",
                key,
            ).fetchone()
            removed = conn.execute(
                "SELECT removed_at FROM moment_reaction_removals"
                " WHERE moment_id=? AND reactor_user_id=?",
                key,
            ).fetchone()
            marks = [str(r[-1]) for r in (stored, removed) if r is not None]
            if marks and reacted_at <= max(marks):
                return False  # not newer than what we hold: older, or a replay
            if emoji is None:
                # The trigger drops the reaction row along with the insert.
                conn.execute(
                    "INSERT INTO moment_reaction_removals(moment_id,"
                    " reactor_user_id, removed_at) VALUES(?, ?, ?)"
                    " ON CONFLICT(moment_id, reactor_user_id) DO UPDATE SET"
                    " removed_at=excluded.removed_at",
                    (*key, reacted_at),
                )
                return stored is not None
            # The triggers drop the removal watermark along with the upsert.
            conn.execute(
                "INSERT INTO moment_reactions(moment_id, reactor_user_id, emoji,"
                " reacted_at) VALUES(?, ?, ?, ?)"
                " ON CONFLICT(moment_id, reactor_user_id) DO UPDATE SET"
                " emoji=excluded.emoji, reacted_at=excluded.reacted_at",
                (*key, emoji, reacted_at),
            )
            return stored is None or stored[0] != emoji

        return await self._db.transact(_run)

    # ── Reaction routes (v_67) ─────────────────────────────────────────

    async def add_reaction_route(
        self,
        moment_id: str,
        route: MomentReactionRoute,
        *,
        keep: int,
        replace: Collection[str] = (),
    ) -> bool:
        """Add *route* to the routes kept for *moment_id* — unless one via
        the same neighbour is kept already or *keep* are (first come, first
        kept: a later copy never displaces one, #1178 F13). Kept routes via
        a neighbour in *replace* — one the caller found can no longer carry
        a reaction — are dropped first, so *route* may take their slot
        (#1197 review). Only on a live
        moment that arrived from another household (the column's CHECK); a
        tombstone never keeps one (migration 0125's trigger). One
        transaction, so two copies arriving together can't overwrite each
        other. Returns whether it was added."""

        def _run(conn) -> bool:
            row = conn.execute(
                "SELECT reaction_route FROM moments WHERE id=?"
                " AND received_via='household' AND deleted_at IS NULL",
                (moment_id,),
            ).fetchone()
            if row is None:
                return False
            stored = list(_routes_from_json(row[0])) if row[0] is not None else []
            kept = [r for r in stored if r.via not in replace]
            if len(kept) >= keep or any(r.via == route.via for r in kept):
                return False
            conn.execute(
                "UPDATE moments SET reaction_route=? WHERE id=?",
                (_routes_to_json([*kept, route]), moment_id),
            )
            return True

        return await self._db.transact(_run)

    async def get_reaction_routes(
        self, moment_ids: list[str]
    ) -> dict[str, tuple[MomentReactionRoute, ...]]:
        """The stored routes of each live moment in *moment_ids* that has
        any, in the order they were kept (unreadable entries are skipped)."""
        if not moment_ids:
            return {}
        out: dict[str, tuple[MomentReactionRoute, ...]] = {}
        for start in range(0, len(moment_ids), 500):
            chunk = moment_ids[start : start + 500]
            marks = ",".join("?" * len(chunk))
            rows = await self._db.fetchall(
                f"SELECT id, reaction_route FROM moments WHERE id IN ({marks})"
                " AND reaction_route IS NOT NULL AND deleted_at IS NULL",
                tuple(chunk),
            )
            for row in rows:
                routes = _routes_from_json(row["reaction_route"])
                if routes:
                    out[row["id"]] = routes
        return out

    # ── Reaction totals (v_69) ─────────────────────────────────────────

    async def set_reaction_summary(
        self,
        moment_id: str,
        summary: MomentReactionSummary,
        *,
        author_user_id: str,
        origin_instance_id: str,
    ) -> bool:
        """Keep *summary* — the author household's newest totals — on a live
        moment from another household (``received_via`` household or gfs,
        the column's CHECK) whose stored author and origin are the ones
        named, only when its ``rev`` is newer than the one held. Returns
        whether it was kept; one statement, so two copies racing can't
        roll a newer one back."""
        text = orjson.dumps(
            {
                "rev": summary.rev,
                "counts": dict(summary.counts),
                "total": summary.total,
            }
        ).decode()
        changed = await self._db.enqueue_rowcount(
            "UPDATE moments SET reaction_summary=? WHERE id=?"
            " AND author_user_id=? AND origin_instance_id=?"
            " AND received_via IN ('household', 'gfs') AND deleted_at IS NULL"
            " AND (reaction_summary IS NULL"
            "      OR json_extract(reaction_summary, '$.rev') < ?)",
            (text, moment_id, author_user_id, origin_instance_id, summary.rev),
        )
        return changed > 0

    async def get_reaction_summaries(
        self, moment_ids: list[str]
    ) -> dict[str, MomentReactionSummary]:
        """The kept totals of each live moment in *moment_ids* that has
        them (an unreadable value is skipped)."""
        out: dict[str, MomentReactionSummary] = {}
        for start in range(0, len(moment_ids), 500):
            chunk = moment_ids[start : start + 500]
            marks = ",".join("?" * len(chunk))
            rows = await self._db.fetchall(
                f"SELECT id, reaction_summary FROM moments WHERE id IN ({marks})"
                " AND reaction_summary IS NOT NULL AND deleted_at IS NULL",
                tuple(chunk),
            )
            for row in rows:
                summary = _summary_from_json(row["reaction_summary"])
                if summary is not None:
                    out[row["id"]] = summary
        return out

    async def reaction_tallies(
        self, moment_ids: list[str]
    ) -> dict[str, dict[str, int]]:
        """``{moment_id: {emoji: n}}`` of the reactions held here (moments
        without any are left out)."""
        out: dict[str, dict[str, int]] = {}
        for start in range(0, len(moment_ids), 500):
            chunk = moment_ids[start : start + 500]
            marks = ",".join("?" * len(chunk))
            rows = await self._db.fetchall(
                "SELECT moment_id, emoji, COUNT(*) AS n FROM moment_reactions"
                f" WHERE moment_id IN ({marks}) GROUP BY moment_id, emoji",
                tuple(chunk),
            )
            for row in rows:
                out.setdefault(row["moment_id"], {})[row["emoji"]] = int(row["n"])
        return out

    async def my_reactions(
        self, moment_ids: list[str], viewer_user_id: str
    ) -> dict[str, tuple[str, str]]:
        """``{moment_id: (emoji, reacted_at)}`` of *viewer_user_id*'s own
        reactions among *moment_ids*."""
        out: dict[str, tuple[str, str]] = {}
        for start in range(0, len(moment_ids), 500):
            chunk = moment_ids[start : start + 500]
            marks = ",".join("?" * len(chunk))
            rows = await self._db.fetchall(
                "SELECT moment_id, emoji, reacted_at FROM moment_reactions"
                f" WHERE reactor_user_id=? AND moment_id IN ({marks})",
                (viewer_user_id, *chunk),
            )
            for row in rows:
                out[row["moment_id"]] = (row["emoji"], str(row["reacted_at"]))
        return out

    async def list_own_live_since(self, since_iso: str) -> list[Moment]:
        """Every live moment written on this household (``received_via =
        'self'``) created at or after *since_iso* and not yet expired —
        what the v_69 totals scheduler looks at."""
        rows = await self._db.fetchall(
            "SELECT * FROM moments WHERE received_via='self'"
            " AND deleted_at IS NULL AND datetime(created_at) >= datetime(?)"
            " AND datetime(expires_at) > datetime('now')"
            " ORDER BY created_at ASC",
            (since_iso,),
        )
        return [m for m in (_row_to_moment(d) for d in rows_to_dicts(rows)) if m]

    async def list_reactions(self, moment_id: str) -> list[MomentReaction]:
        rows = await self._db.fetchall(
            "SELECT moment_id, reactor_user_id, emoji, reacted_at "
            "FROM moment_reactions WHERE moment_id=? "
            "ORDER BY reacted_at ASC",
            (moment_id,),
        )
        return [
            MomentReaction(
                moment_id=r["moment_id"],
                reactor_user_id=r["reactor_user_id"],
                emoji=r["emoji"],
                reacted_at=r["reacted_at"],
            )
            for r in rows
        ]

    # ── Engagement counters ────────────────────────────────────────────

    async def count_engagement_for(
        self,
        moment_ids: list[str],
        *,
        viewer_user_id: str | None = None,
        max_hops: int = MOMENT_DEFAULT_MAX_HOPS,
    ) -> dict[str, dict[str, int]]:
        """Aggregate reactions + replies for the given moment ids.

        Returns ``{moment_id: {"reaction_count": N, "reply_count": M}}``
        with zeros for ids that have no rows. One trip per table —
        cheap enough for the typical inbox page (≤ 50 ids).

        With ``viewer_user_id``, ``reply_count`` counts only the replies
        :meth:`list_replies` shows that viewer, so the count never
        hints at a reply a block hides.

        The Twitter-style row layout shows these counts inline, so the
        SPA can render the chip row without a per-row follow-up fetch.
        """
        out: dict[str, dict[str, int]] = {
            mid: {"reaction_count": 0, "reply_count": 0} for mid in moment_ids
        }
        if not moment_ids:
            return out
        placeholders = ",".join("?" for _ in moment_ids)
        rxn_rows = await self._db.fetchall(
            f"""
            SELECT moment_id, COUNT(*) AS n
              FROM moment_reactions
             WHERE moment_id IN ({placeholders})
             GROUP BY moment_id
            """,
            tuple(moment_ids),
        )
        for r in rxn_rows:
            out[r["moment_id"]]["reaction_count"] = int(r["n"])
        if viewer_user_id is None:
            readable, params = "m.deleted_at IS NULL", ()
        else:
            readable = _THREAD_READABLE_SQL
            params = _thread_params(viewer_user_id, max_hops)
        rep_rows = await self._db.fetchall(
            f"""
            SELECT m.parent_moment_id AS moment_id, COUNT(*) AS n
              FROM moments AS m
             WHERE m.parent_moment_id IN ({placeholders})
               AND {readable}
             GROUP BY m.parent_moment_id
            """,
            (*moment_ids, *params),
        )
        for r in rep_rows:
            out[r["moment_id"]]["reply_count"] = int(r["n"])
        return out

    # ── Hashtags ───────────────────────────────────────────────────────

    async def list_hashtags_for(self, moment_id: str) -> list[str]:
        rows = await self._db.fetchall(
            "SELECT tag FROM moment_hashtags WHERE moment_id=? ORDER BY tag",
            (moment_id,),
        )
        return [r["tag"] for r in rows]

    async def list_top_hashtags(
        self,
        viewer_user_id: str,
        *,
        limit: int = 20,
        max_hops: int = MOMENT_DEFAULT_MAX_HOPS,
    ) -> list[tuple[str, int]]:
        """Return ``[(tag, n), …]`` of the most-used tags inside the
        viewer's visible window.

        Counts exactly what the tag view lists — :meth:`list_visible_to`
        with ``top_level`` and the viewer's ``max_hops``: the same
        visibility filter (blocks, retention, hop cap) and top-level
        moments only, so a tag with "3" opens a list of three moments,
        not one root and its two replies. Sorted by count desc, then
        alphabetically so the order is stable for equal counts.
        """
        limit = max(1, min(int(limit), 50))
        capped_hops = _capped_hops(max_hops)
        rows = await self._db.fetchall(
            f"""
            SELECT mh.tag AS tag, COUNT(*) AS n
              FROM moment_hashtags AS mh
              JOIN moments AS m ON m.id = mh.moment_id
             WHERE {_VISIBLE_SQL}
               AND m.parent_moment_id IS NULL
             GROUP BY mh.tag
             ORDER BY n DESC, mh.tag ASC
             LIMIT ?
            """,
            (*(viewer_user_id,) * _VISIBLE_VIEWER_BINDS, capped_hops, limit),
        )
        return [(r["tag"], int(r["n"])) for r in rows]

    # ── Retention ──────────────────────────────────────────────────────

    async def list_expired_media_urls(self) -> list[str]:
        """``media_url`` of every row :meth:`prune_expired` would drop.

        Collected before the prune so the caller can delete the backing
        files. The predicate matches ``prune_expired`` exactly, and the
        prune's ``DELETE`` runs a hair later (a superset), so every URL
        returned here is guaranteed to be pruned — we never report a URL
        whose row survives. A moment kept in its author's archive keeps
        its file.
        """
        rows = await self._db.fetchall(
            f"SELECT m.media_url FROM moments AS m WHERE {_PRUNABLE_SQL}"
            " AND m.media_url IS NOT NULL",
        )
        return [r["media_url"] for r in rows_to_dicts(rows) if r.get("media_url")]

    async def prune_expired(self) -> int:
        """Drop rows past their ``expires_at`` — others' moments and
        every delete tombstone. A live moment written here stays in its
        author's archive (decision 6a). Reactions cascade.

        A public moment's share-link item key (``moment_public_shares``)
        goes at expiry too, archived or not: a share copy never outlives
        the moment, so the key has nothing left to open."""
        row = await self._db.fetchone(
            f"SELECT COUNT(*) AS n FROM moments AS m WHERE {_PRUNABLE_SQL}",
        )
        n = int(row["n"]) if row else 0

        def _run(conn) -> None:
            conn.execute(
                "DELETE FROM moment_public_shares WHERE moment_id IN ("
                " SELECT id FROM moments"
                " WHERE datetime(expires_at) < datetime('now'))"
            )
            if n:
                conn.execute(
                    "DELETE FROM moments WHERE id IN ("
                    f" SELECT m.id FROM moments AS m WHERE {_PRUNABLE_SQL})"
                )

        await self._db.transact(_run)
        return n

    # ── Your own archive (decision 6a) ─────────────────────────────────

    async def list_own_archive(
        self,
        author_user_id: str,
        *,
        before: str | None = None,
        limit: int = 50,
    ) -> list[Moment]:
        """Every moment *author_user_id* wrote here and hasn't deleted —
        top-level moments and replies, live and past expiry — newest
        first. ``before`` is the ``created_at`` cursor of the last row of
        the previous page."""
        limit = max(1, min(int(limit), 100))
        rows = await self._db.fetchall(
            f"""
            SELECT m.* FROM moments AS m
             WHERE m.author_user_id = ? AND {_OWN_ARCHIVED_SQL}
               AND (? IS NULL OR m.created_at < ?)
             ORDER BY m.created_at DESC
             LIMIT ?
            """,
            (author_user_id, before, before, limit),
        )
        return [m for m in (_row_to_moment(d) for d in rows_to_dicts(rows)) if m]

    async def list_own_media(self, author_user_id: str | None = None) -> list[Moment]:
        """Archive moments that hold a file — one author's, or (``None``)
        everyone's — grouped by author, oldest first: the order the
        per-person archive cap drops pictures in."""
        rows = await self._db.fetchall(
            f"""
            SELECT m.* FROM moments AS m
             WHERE {_OWN_ARCHIVED_SQL} AND m.media_url IS NOT NULL
               AND (? IS NULL OR m.author_user_id = ?)
             ORDER BY m.author_user_id ASC, m.created_at ASC
            """,
            (author_user_id, author_user_id),
        )
        return [m for m in (_row_to_moment(d) for d in rows_to_dicts(rows)) if m]

    async def clear_media(self, moment_id: str) -> bool:
        """Drop the file reference of an archived moment (its text stays).

        Only a moment past its expiry that is kept in its author's archive:
        one other people can still see keeps its picture. ``True`` iff a
        row changed; the caller removes the file once nothing references
        it."""
        changed = await self._db.enqueue_rowcount(
            "UPDATE moments AS m SET media_url = NULL, media_type = NULL,"
            " duration_ms = NULL"
            f" WHERE m.id = ? AND {_OWN_ARCHIVED_SQL}"
            " AND m.media_url IS NOT NULL"
            " AND datetime(m.expires_at) < datetime('now')",
            (moment_id,),
        )
        return changed > 0

    # ── Saves (decision 6b) ────────────────────────────────────────────

    async def add_save(self, user_id: str, moment_id: str) -> bool:
        """*user_id* keeps *moment_id*. ``True`` iff the save exists
        afterwards — a repeat keeps the first ``saved_at``; an unknown id or
        a tombstone is never saved (``False``). The caller checks that the
        person may read the moment and that a delete can reach it."""
        await self._db.enqueue(
            "INSERT OR IGNORE INTO moment_saves(user_id, moment_id, saved_at)"
            " SELECT ?, id, ? FROM moments WHERE id = ? AND deleted_at IS NULL",
            (user_id, datetime.now(UTC).isoformat(), moment_id),
        )
        return bool(await self.saved_ids(user_id, [moment_id]))

    async def remove_save(self, user_id: str, moment_id: str) -> None:
        """Forget *user_id*'s save of *moment_id* (no-op when absent). The
        row then goes at the next prune if it is past expiry and nobody
        else keeps it."""
        await self._db.enqueue(
            "DELETE FROM moment_saves WHERE user_id = ? AND moment_id = ?",
            (user_id, moment_id),
        )

    async def saved_ids(self, user_id: str, moment_ids: list[str]) -> set[str]:
        """Which of *moment_ids* *user_id* saved — one query per page."""
        if not moment_ids:
            return set()
        placeholders = ",".join("?" for _ in moment_ids)
        rows = await self._db.fetchall(
            "SELECT moment_id FROM moment_saves"
            f" WHERE user_id = ? AND moment_id IN ({placeholders})",
            (user_id, *moment_ids),
        )
        return {r["moment_id"] for r in rows}

    async def list_saved(
        self,
        user_id: str,
        *,
        before: str | None = None,
        limit: int = 50,
        max_hops: int = MOMENT_DEFAULT_MAX_HOPS,
    ) -> list[SavedMoment]:
        """*user_id*'s saved moments they may still read
        (:data:`_SAVED_READABLE_SQL`), newest save first. ``before`` is the
        ``saved_at`` of the last row of the previous page."""
        limit = max(1, min(int(limit), 100))
        rows = await self._db.fetchall(
            f"""
            SELECT m.*, sv.saved_at AS sv_saved_at
              FROM moment_saves AS sv
              JOIN moments AS m ON m.id = sv.moment_id
             WHERE sv.user_id = ?
               AND {_SAVED_READABLE_SQL}
               AND (? IS NULL OR sv.saved_at < ?)
             ORDER BY sv.saved_at DESC
             LIMIT ?
            """,
            (user_id, *_saved_params(user_id, max_hops), before, before, limit),
        )
        return _saved_rows(rows_to_dicts(rows), user_id)

    async def list_saved_media(self, user_id: str | None = None) -> list[SavedMoment]:
        """Saves of moments that hold a file and weren't written here — one
        saver's, or (``None``) everyone's — grouped by saver, oldest save
        first: the order the per-person archive cap drops saved pictures
        in. A housemate's moment counts toward its author's archive, not the
        saver's, so it is left out."""
        rows = await self._db.fetchall(
            """
            SELECT m.*, sv.user_id AS sv_user_id, sv.saved_at AS sv_saved_at
              FROM moment_saves AS sv
              JOIN moments AS m ON m.id = sv.moment_id
             WHERE m.received_via != 'self' AND m.media_url IS NOT NULL
               AND m.deleted_at IS NULL
               AND (? IS NULL OR sv.user_id = ?)
             ORDER BY sv.user_id ASC, sv.saved_at ASC
            """,
            (user_id, user_id),
        )
        return _saved_rows(rows_to_dicts(rows))

    async def clear_saved_media(self, moment_id: str, user_id: str) -> bool:
        """Drop the file reference of a moment *user_id* saved (its text
        stays) — only past its expiry (others who still see it keep the
        picture) and only when no one else here saved it (one person's cap
        never takes another's picture). ``True`` iff a row changed; the
        caller removes the file once nothing references it."""
        changed = await self._db.enqueue_rowcount(
            "UPDATE moments AS m SET media_url = NULL, media_type = NULL,"
            " duration_ms = NULL"
            " WHERE m.id = ? AND m.received_via != 'self'"
            " AND m.media_url IS NOT NULL AND m.deleted_at IS NULL"
            " AND datetime(m.expires_at) < datetime('now')"
            " AND EXISTS (SELECT 1 FROM moment_saves"
            "  WHERE moment_id = m.id AND user_id = ?)"
            " AND NOT EXISTS (SELECT 1 FROM moment_saves"
            "  WHERE moment_id = m.id AND user_id != ?)",
            (moment_id, user_id, user_id),
        )
        return changed > 0

    async def drop_saves_from_origin(self, instance_id: str) -> int:
        """Drop every save of a moment that came from the household
        *instance_id* over the mesh (``received_via = 'household'``, by its
        ``origin_instance_id``) — on unpair (sign-off 3): that household's
        later deletes can no longer reach the copy. A moment stores only
        its origin, not the peer that relayed it; saving is offered only
        when the origin itself is a paired household, so the origin is the
        household it came through. Returns how many saves went."""
        return await self._db.enqueue_rowcount(
            "DELETE FROM moment_saves WHERE moment_id IN ("
            " SELECT id FROM moments"
            "  WHERE origin_instance_id = ? AND received_via = 'household')",
            (instance_id,),
        )


def _saved_rows(rows: list[dict], user_id: str | None = None) -> list[SavedMoment]:
    """``SELECT m.*, sv_saved_at[, sv_user_id]`` rows → :class:`SavedMoment`."""
    out: list[SavedMoment] = []
    for row in rows:
        saved_at = str(row.pop("sv_saved_at"))
        saver = str(row.pop("sv_user_id", None) or user_id or "")
        moment = _row_to_moment(row)
        if moment is not None:
            out.append(SavedMoment(moment=moment, user_id=saver, saved_at=saved_at))
    return out


def _tombstone_rows(conn, where: str, params: tuple) -> int:
    """Wipe the live moments matching ``where`` down to tombstones.

    Runs inside :meth:`AsyncDatabase.transact`. Keeps the id, author, origin
    and ``expires_at`` (what a tombstone must remember); drops content,
    media, tags, reactions, every save (migration 0124's trigger) and the
    reaction route (0125's trigger), in this same transaction; detaches
    live replies (``parent_moment_id`` → NULL, as the old hard delete's
    ``ON DELETE SET NULL`` did). The tombstone keeps its own parent, so a
    deleted reply is still a reply to the posting rate limit. Returns the
    number of live moments tombstoned. ``where`` is a fixed column
    predicate from this module, never caller input.
    """
    ids = [
        r[0]
        for r in conn.execute(
            f"SELECT id FROM moments WHERE {where} AND deleted_at IS NULL",
            params,
        ).fetchall()
    ]
    for mid in ids:
        conn.execute("DELETE FROM moment_hashtags WHERE moment_id=?", (mid,))
        conn.execute("DELETE FROM moment_reactions WHERE moment_id=?", (mid,))
        conn.execute(
            "UPDATE moments SET parent_moment_id=NULL"
            " WHERE parent_moment_id=? AND deleted_at IS NULL",
            (mid,),
        )
        conn.execute(
            "UPDATE moments SET content='', media_url=NULL, media_type=NULL,"
            " duration_ms=NULL, is_public=0,"
            " deleted_at=datetime('now') WHERE id=?",
            (mid,),
        )
    return len(ids)


def _route_from_dict(data: object) -> MomentReactionRoute | None:
    """One stored route ``{kw, via, rt, rt_suite}``, or ``None``."""
    if not isinstance(data, dict):
        return None
    try:
        tokens = data["rt"]
        if not isinstance(tokens, list) or not all(isinstance(t, str) for t in tokens):
            return None
        return MomentReactionRoute(
            keywrap_pk=str(data["kw"]),
            via=str(data["via"]),
            tokens=tuple(tokens),
            token_suite=str(data["rt_suite"]),
        )
    except KeyError, TypeError:
        return None


def _routes_from_json(text: object) -> tuple[MomentReactionRoute, ...]:
    """A stored ``reaction_route`` as its routes: a JSON list of
    ``{kw, via, rt, rt_suite}`` (#1178 F13), or one such object as first
    written (0125). Unreadable entries are skipped."""
    try:
        data = orjson.loads(str(text))
    except orjson.JSONDecodeError:
        return ()
    items = data if isinstance(data, list) else [data]
    return tuple(r for r in map(_route_from_dict, items) if r is not None)


def _routes_to_json(routes: list[MomentReactionRoute]) -> str:
    return orjson.dumps(
        [
            {
                "kw": r.keywrap_pk,
                "via": r.via,
                "rt": list(r.tokens),
                "rt_suite": r.token_suite,
            }
            for r in routes
        ]
    ).decode()


def _summary_from_json(text: object) -> MomentReactionSummary | None:
    """A stored ``reaction_summary`` as :class:`MomentReactionSummary`, or
    ``None`` when it doesn't parse into one."""
    try:
        data = orjson.loads(str(text))
        rev, counts, total = data["rev"], data["counts"], data["total"]
    except orjson.JSONDecodeError, KeyError, TypeError:
        return None
    if not isinstance(rev, int) or not reaction_counts_valid(counts, total):
        return None
    return MomentReactionSummary(
        rev=rev,
        counts=tuple(sorted(counts.items(), key=lambda p: (-p[1], p[0]))),
        total=total,
    )


def _row_to_moment(row: dict | None) -> Moment | None:
    if row is None:
        return None
    return Moment(
        id=row["id"],
        author_user_id=row["author_user_id"],
        content=row.get("content") or "",
        media_url=row.get("media_url"),
        media_type=row.get("media_type"),
        duration_ms=row.get("duration_ms"),
        parent_moment_id=row.get("parent_moment_id"),
        origin_instance_id=row["origin_instance_id"],
        created_at=row["created_at"],
        expires_at=row["expires_at"],
        hop_count=int(row.get("hop_count") or 1),
        is_public=bool(row.get("is_public") or 0),
        received_via=row.get("received_via") or "self",
        received_via_gfs_id=row.get("received_via_gfs_id"),
        deleted_at=row.get("deleted_at"),
        # v_96: NULL — every row from before migration 0154 — stays None
        # (it went 3 hops; its delete and totals go unmarked).
        reach=int(row["reach"]) if row.get("reach") is not None else None,
    )
