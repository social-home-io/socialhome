"""GFS repositories — data access for the Global Federation Server.

One module; all repos share the same :class:`AsyncDatabase`.

Split into three protocols:
- :class:`AbstractGfsFederationRepo` — core relay state
  (`client_instances` / `global_spaces`).
- :class:`AbstractGfsAdminRepo` — admin-portal bookkeeping
  (`server_config`, `admin_sessions`, `admin_login_attempts`,
  `admin_audit_log`, `gfs_fraud_reports`, `gfs_appeals`,
  `gfs_pair_tokens`, `gfs_invite_tokens`).
- :class:`AbstractClusterRepo` — node registry + health.

Each concrete class is a thin wrapper over SQL. Services do the
business logic.
"""

from __future__ import annotations

import heapq
import secrets
import time
from typing import Any, Protocol, runtime_checkable

import nbjson

from ..authority_cert import MAX_AUTHORITY_KEY_EPOCH
from ..db import AsyncDatabase
from ..domain.gfs_mailbox import GfsMailbox, TicketIssuerKey
from ..domain.space import normalize_join_mode
from .domain import (
    AdminSession,
    ClientInstance,
    ClusterNode,
    GfsAppeal,
    GfsChannel,
    GfsFraudReport,
    GfsHighlightPublication,
    GfsHighlightToken,
    GfsInviteToken,
    GfsMomentFollow,
    GfsMomentKeyMail,
    GfsMomentMedia,
    GfsPendingDeleteCert,
    GfsQueuedEnvelope,
    GfsQueuedMedia,
    GfsSpaceMedia,
    GfsSpaceMediaDemand,
    GfsUserPicture,
    GfsUserRegistration,
    GlobalSpace,
    RingItem,
    RingState,
    RtcConnection,
)

# Retention for the brute-force counter table. ``admin_login_attempts`` is
# only ever read as a count within a short ``since`` window (the 15-minute
# BRUTE_FORCE_WINDOW_SECONDS in admin.py), so anything older is dead weight.
# 24h comfortably exceeds any rate-limit window; rows are pruned on write,
# keeping the table from growing without bound under repeated failed logins.
_ADMIN_LOGIN_ATTEMPT_RETENTION_SECONDS = 86400

#: Ceiling for ``global_spaces.authority_rotation_seq`` (v_44): SQLite's
#: INTEGER range, the same bound a cert's ``key_epoch`` carries.
_MAX_ROTATION_SEQ = MAX_AUTHORITY_KEY_EPOCH

#: ``upsert_space``'s test for KEEPING the stored owner-declared counts: the
#: incoming row declares none (no ``counts_ts``), or both carry one and the
#: incoming one is older (last-writer-wins).
_COUNTS_KEEP_SQL = (
    "(excluded.counts_ts IS NULL OR (global_spaces.counts_ts IS NOT NULL"
    " AND excluded.counts_ts < global_spaces.counts_ts))"
)

# Retention for ``gfs_pair_tokens``. Tokens are single-use with a 10-min TTL
# and only LIVE ones (unexpired, unconsumed) are counted against the mint
# caps, so a row past the TTL is dead weight. The server-wide live count
# scans the table, so keep it short: an hour comfortably exceeds the TTL, and
# the (hourly) GFS maintenance loop prunes anything older.
PAIR_TOKEN_RETENTION_SECONDS = 3600

# A pairing token is valid for this many seconds after it was minted
# (§24.7.4). Mirrors ``public.PAIR_TOKEN_TTL_SECONDS`` — this module must not
# import the HTTP layer.
PAIR_TOKEN_TTL_SECONDS = 600


# ─── Federation repo ─────────────────────────────────────────────────────


@runtime_checkable
class AbstractGfsFederationRepo(Protocol):
    # Instances
    async def upsert_instance(self, instance: ClientInstance) -> None: ...
    async def register_instance_pinned(self, instance: ClientInstance) -> bool: ...
    async def get_instance(self, instance_id: str) -> ClientInstance | None: ...
    async def list_instances(
        self,
        *,
        status: str | None = None,
    ) -> list[ClientInstance]: ...
    async def set_instance_status(
        self,
        instance_id: str,
        status: str,
    ) -> None: ...
    async def set_instance_display_name(
        self,
        instance_id: str,
        display_name: str,
    ) -> None: ...
    async def delete_instance(self, instance_id: str) -> None: ...

    # Spaces
    async def upsert_space(self, space: GlobalSpace) -> None: ...
    async def set_space_authority(
        self,
        space_id: str,
        *,
        expected_pk: str,
        expected_cert: dict | None,
        new_pk: str,
        cert: dict,
    ) -> bool: ...
    async def raise_authority_rotation_seq(
        self, space_id: str, *, pk: str, seq: int
    ) -> None: ...
    async def get_space(self, space_id: str) -> GlobalSpace | None: ...
    async def list_spaces(
        self,
        *,
        status: str | None = None,
        include_withdrawn: bool = False,
    ) -> list[GlobalSpace]: ...
    async def set_space_status(self, space_id: str, status: str) -> None: ...
    async def set_space_withdrawn(
        self,
        space_id: str,
        withdrawn: bool,
    ) -> None: ...
    async def delete_space(self, space_id: str) -> None: ...
    async def list_spaces_for_instance(
        self,
        instance_id: str,
    ) -> list[GlobalSpace]: ...
    async def mark_relay_seen(self, instance_id: str, *, at: int) -> None: ...
    # RTC transport state (spec §24.12)
    async def upsert_rtc_connection(
        self,
        instance_id: str,
        *,
        transport: str,
    ) -> None: ...
    async def get_rtc_connection(
        self,
        instance_id: str,
    ) -> RtcConnection | None: ...


class SqliteGfsFederationRepo:
    """SQLite-backed :class:`AbstractGfsFederationRepo`."""

    __slots__ = ("_db",)

    def __init__(self, db: AsyncDatabase) -> None:
        self._db = db

    # ── Instances ──────────────────────────────────────────────────────

    async def upsert_instance(self, instance: ClientInstance) -> None:
        await self._db.enqueue(
            """
            INSERT INTO client_instances(
                instance_id, display_name, public_key,
                status, auto_accept, connected_at,
                keywrap_public_key, kem_suite, keywrap_sig
            ) VALUES(?, ?, ?, ?, ?, COALESCE(?, datetime('now')), ?, ?, ?)
            ON CONFLICT(instance_id) DO UPDATE SET
                display_name = excluded.display_name,
                public_key   = excluded.public_key,
                -- A ban is lifted only by an operator (``set_instance_status``):
                -- no upsert turns ``banned`` back into active / pending.
                status       = CASE WHEN client_instances.status = 'banned'
                                    THEN 'banned' ELSE excluded.status END,
                auto_accept  = excluded.auto_accept,
                keywrap_public_key = excluded.keywrap_public_key,
                kem_suite          = excluded.kem_suite,
                keywrap_sig        = excluded.keywrap_sig
            """,
            (
                instance.instance_id,
                instance.display_name,
                instance.public_key,
                instance.status,
                int(instance.auto_accept),
                instance.connected_at or None,
                instance.keywrap_public_key or None,
                instance.kem_suite or None,
                instance.keywrap_sig or None,
            ),
        )

    async def register_instance_pinned(self, instance: ClientInstance) -> bool:
        """:meth:`upsert_instance` for a household's own ``/gfs/register``,
        in ONE statement: a new id is inserted unless a mailbox holds it
        (``gfs_mailboxes``), and an existing row is updated ONLY when the
        request carries the key the row was registered with — a different
        key never takes a row over — and is not banned (a banned row is left
        exactly as it is; an active one is never demoted). ``False`` when
        nothing was written."""
        changed = await self._db.enqueue_rowcount(
            """
            INSERT INTO client_instances(
                instance_id, display_name, public_key,
                status, auto_accept, connected_at,
                keywrap_public_key, kem_suite, keywrap_sig
            )
            SELECT ?, ?, ?, ?, ?, datetime('now'), ?, ?, ?
            WHERE NOT EXISTS (SELECT 1 FROM gfs_mailboxes WHERE mailbox_id = ?)
            ON CONFLICT(instance_id) DO UPDATE SET
                display_name = excluded.display_name,
                -- An operator-accepted household is never demoted to
                -- pending by its own re-register; pending follows the
                -- auto-accept policy as before.
                status       = CASE WHEN client_instances.status = 'active'
                                    THEN 'active' ELSE excluded.status END,
                auto_accept  = excluded.auto_accept,
                keywrap_public_key = excluded.keywrap_public_key,
                kem_suite          = excluded.kem_suite,
                keywrap_sig        = excluded.keywrap_sig
            WHERE client_instances.public_key = excluded.public_key
              -- A banned row is not touched at all: only an operator
              -- (``set_instance_status``) lifts a ban.
              AND client_instances.status != 'banned'
            """,
            (
                instance.instance_id,
                instance.display_name,
                instance.public_key,
                instance.status,
                int(instance.auto_accept),
                instance.keywrap_public_key or None,
                instance.kem_suite or None,
                instance.keywrap_sig or None,
                instance.instance_id,
            ),
        )
        return changed > 0

    async def get_instance(self, instance_id: str) -> ClientInstance | None:
        row = await self._db.fetchone(
            "SELECT * FROM client_instances WHERE instance_id=?",
            (instance_id,),
        )
        return _row_to_instance(_to_dict(row))

    async def list_instances(
        self,
        *,
        status: str | None = None,
    ) -> list[ClientInstance]:
        if status is None:
            rows = await self._db.fetchall(
                "SELECT * FROM client_instances ORDER BY connected_at DESC",
            )
        else:
            rows = await self._db.fetchall(
                "SELECT * FROM client_instances WHERE status=? "
                "ORDER BY connected_at DESC",
                (status,),
            )
        return [i for i in (_row_to_instance(_to_dict(r)) for r in rows) if i]

    async def set_instance_status(
        self,
        instance_id: str,
        status: str,
    ) -> None:
        await self._db.enqueue(
            "UPDATE client_instances SET status=? WHERE instance_id=?",
            (status, instance_id),
        )

    async def set_instance_display_name(
        self,
        instance_id: str,
        display_name: str,
    ) -> None:
        await self._db.enqueue(
            "UPDATE client_instances SET display_name=? WHERE instance_id=?",
            (display_name, instance_id),
        )

    async def delete_instance(self, instance_id: str) -> None:
        await self._db.enqueue(
            "DELETE FROM client_instances WHERE instance_id=?",
            (instance_id,),
        )

    # ── Spaces ─────────────────────────────────────────────────────────

    async def upsert_space(self, space: GlobalSpace) -> None:
        await self._db.enqueue(
            f"""
            INSERT INTO global_spaces(
                space_id, owning_instance, name, description, about_markdown,
                cover_url, icon_url, min_age, category, join_mode,
                allow_subscribers,
                accent_color,
                primary_color, status, subscriber_count, posts_per_week,
                published_at, identity_public_key, withdrawn, authority_cert,
                place_lat, place_lon, place_radius_km, join_contact,
                member_count, follower_count, counts_ts
            ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                     COALESCE(?, datetime('now')), ?, ?, ?, ?, ?, ?, ?,
                     ?, ?, ?)
            ON CONFLICT(space_id) DO UPDATE SET
                name = excluded.name,
                description = excluded.description,
                about_markdown = excluded.about_markdown,
                cover_url = excluded.cover_url,
                icon_url = excluded.icon_url,
                min_age = excluded.min_age,
                category = excluded.category,
                join_mode = excluded.join_mode,
                allow_subscribers = excluded.allow_subscribers,
                accent_color = excluded.accent_color,
                primary_color = excluded.primary_color,
                status = excluded.status,
                -- ``subscriber_count`` is NOT updated here: it counted the
                -- space-keyed relay seats, inert since v_96 (GFS migration
                -- 0033). A NEW row still inserts the given value.
                posts_per_week = excluded.posts_per_week,
                -- The pinned space authority key never moves on an upsert
                -- (see the pin comment in ``federation.publish_space``): an
                -- empty pin (a cluster NODE_SYNC_SPACE rebuilt from a partial
                -- wire shape) must not wipe it, and a DIFFERENT one must not
                -- replace it — re-pinning is the owner-certified
                -- ``set_space_authority`` (v_44) and nothing else. The
                -- stored cert likewise moves only there.
                identity_public_key = COALESCE(
                    NULLIF(global_spaces.identity_public_key, ''),
                    NULLIF(excluded.identity_public_key, '')
                ),
                withdrawn = excluded.withdrawn,
                place_lat = excluded.place_lat,
                place_lon = excluded.place_lon,
                place_radius_km = excluded.place_radius_km,
                join_contact = excluded.join_contact,
                -- The owner-declared counts are last-writer-wins on the
                -- declaring publish's signed ``ts``: a delayed OLDER publish
                -- (or a peer node's stale row) keeps the stored counts, and
                -- so does a row that declares none (no stamp: a count-less
                -- or replayable publish, a peer that never got counts) — in
                -- one statement, so a racing publish cannot wipe them. ISO
                -- strings in UTC at fixed microsecond width compare in time
                -- order. A space that takes no followers has NO follower
                -- count, whatever was declared or stamped before (owner
                -- request 2026-11-24): a count-less publish that turns
                -- followers off, or a peer's row, must not leave one.
                member_count = CASE WHEN {_COUNTS_KEEP_SQL} THEN
                    global_spaces.member_count ELSE excluded.member_count END,
                follower_count = CASE
                    WHEN excluded.allow_subscribers = 0 THEN NULL
                    WHEN {_COUNTS_KEEP_SQL} THEN global_spaces.follower_count
                    ELSE excluded.follower_count END,
                counts_ts = CASE WHEN {_COUNTS_KEEP_SQL} THEN
                    global_spaces.counts_ts ELSE excluded.counts_ts END
            """,
            (
                space.space_id,
                space.owning_instance,
                space.name,
                space.description,
                space.about_markdown,
                space.cover_url,
                space.icon_url,
                space.min_age,
                space.category,
                normalize_join_mode(space.join_mode),
                1 if space.allow_subscribers else 0,
                space.accent_color,
                space.primary_color,
                space.status,
                space.subscriber_count,
                space.posts_per_week,
                space.published_at or None,
                space.identity_public_key or None,
                1 if space.withdrawn else 0,
                _dump_cert(space.authority_cert),
                space.place_lat if space.place_lon is not None else None,
                space.place_lon if space.place_lat is not None else None,
                (
                    space.place_radius_km
                    if space.place_lat is not None and space.place_lon is not None
                    else None
                ),
                _dump_cert(space.join_contact),
                space.member_count,
                space.follower_count if space.allow_subscribers else None,
                space.counts_ts,
            ),
        )

    async def set_space_authority(
        self,
        space_id: str,
        *,
        expected_pk: str,
        expected_cert: dict | None,
        new_pk: str,
        cert: dict,
    ) -> bool:
        """Re-pin a space's authority key from a VERIFIED owner cert (v_44).

        Compare-and-set on the pin AND the stored cert the caller verified
        against, so two concurrent publishes (or a publish racing a cluster
        sync) cannot interleave. The ``authority_rotation_seq`` bump
        saturates at :data:`_MAX_ROTATION_SEQ`. Returns whether the row
        changed.
        """
        changed = await self._db.enqueue_rowcount(
            "UPDATE global_spaces SET identity_public_key=?, authority_cert=?,"
            # The member-publish epoch and writer-key columns (GFS 0014 /
            # 0015) are inert since v_96: nothing reads or writes them.
            " authority_rotation_seq=CASE WHEN authority_rotation_seq >= ?"
            " THEN ? ELSE authority_rotation_seq + 1 END"
            " WHERE space_id=? AND COALESCE(identity_public_key, '')=?"
            " AND COALESCE(authority_cert, '')=?",
            (
                new_pk,
                _dump_cert(cert),
                _MAX_ROTATION_SEQ,
                _MAX_ROTATION_SEQ,
                space_id,
                expected_pk or "",
                _dump_cert(expected_cert) or "",
            ),
        )
        return changed > 0

    async def raise_authority_rotation_seq(
        self, space_id: str, *, pk: str, seq: int
    ) -> None:
        """Max-merge a peer node's ``authority_rotation_seq`` (v_44) — only
        while this node pins ``pk``, the key that seq describes. Never
        lowers it, and never past :data:`_MAX_ROTATION_SEQ` (a hostile
        cluster peer could otherwise gossip a value SQLite cannot hold)."""
        seq = min(max(seq, 0), _MAX_ROTATION_SEQ)
        await self._db.enqueue(
            "UPDATE global_spaces"
            " SET authority_rotation_seq=MAX(authority_rotation_seq, ?)"
            " WHERE space_id=? AND identity_public_key=?",
            (seq, space_id, pk),
        )

    async def get_space(self, space_id: str) -> GlobalSpace | None:
        row = await self._db.fetchone(
            "SELECT * FROM global_spaces WHERE space_id=?",
            (space_id,),
        )
        return _row_to_space(_to_dict(row))

    async def list_spaces(
        self,
        *,
        status: str | None = None,
        include_withdrawn: bool = False,
    ) -> list[GlobalSpace]:
        # ``withdrawn`` rows are excluded by default (and ONLY here + the
        # public detail/SSR reads): this is the discovery listing.
        # ``get_space`` deliberately still returns them — ``publish_space``
        # needs the row for its owner-immutability and TOFU-pin checks, and
        # hiding it would make a re-publish look like a first publish.
        #
        # ``include_withdrawn=True`` is the MODERATOR read (admin console +
        # overview counts): withdrawal is discoverability-only, so an owner
        # who delists a reported space must not thereby put it out of reach
        # of a ban while the relay keeps fanning content to subscribers.
        withdrawn_clause = "" if include_withdrawn else " AND withdrawn=0"
        if status is None:
            rows = await self._db.fetchall(
                f"SELECT * FROM global_spaces WHERE 1=1{withdrawn_clause} "
                "ORDER BY published_at DESC",
            )
        else:
            rows = await self._db.fetchall(
                f"SELECT * FROM global_spaces WHERE status=?{withdrawn_clause} "
                "ORDER BY published_at DESC",
                (status,),
            )
        return [s for s in (_row_to_space(_to_dict(r)) for r in rows) if s]

    async def set_space_status(self, space_id: str, status: str) -> None:
        await self._db.enqueue(
            "UPDATE global_spaces SET status=? WHERE space_id=?",
            (status, space_id),
        )

    async def set_space_withdrawn(self, space_id: str, withdrawn: bool) -> None:
        """Flip the OWNER-withdrawal flag, touching no other column.

        Targeted on purpose: the previous unpublish path round-tripped the
        whole row through :meth:`upsert_space` and silently dropped every
        field it forgot to copy (``icon_url`` / ``primary_color``).
        """
        await self._db.enqueue(
            "UPDATE global_spaces SET withdrawn=? WHERE space_id=?",
            (1 if withdrawn else 0, space_id),
        )

    async def delete_space(self, space_id: str) -> None:
        await self._db.enqueue(
            "DELETE FROM global_spaces WHERE space_id=?",
            (space_id,),
        )

    async def list_spaces_for_instance(
        self,
        instance_id: str,
    ) -> list[GlobalSpace]:
        rows = await self._db.fetchall(
            "SELECT * FROM global_spaces WHERE owning_instance=? "
            "ORDER BY published_at DESC",
            (instance_id,),
        )
        return [s for s in (_row_to_space(_to_dict(r)) for r in rows) if s]

    async def mark_relay_seen(self, instance_id: str, *, at: int) -> None:
        """Record that *instance_id* held its WS session long enough."""
        await self._db.enqueue(
            "UPDATE client_instances SET relay_seen_at=? WHERE instance_id=?",
            (at, instance_id),
        )

    # ── RTC transport state (spec §24.12) ──────────────────────────────

    async def upsert_rtc_connection(
        self,
        instance_id: str,
        *,
        transport: str,
    ) -> None:
        await self._db.enqueue(
            """
            INSERT INTO rtc_connections(instance_id, transport)
            VALUES(?, ?)
            ON CONFLICT(instance_id) DO UPDATE SET
                transport    = excluded.transport,
                last_ping_at = datetime('now')
            """,
            (instance_id, transport),
        )

    async def get_rtc_connection(
        self,
        instance_id: str,
    ) -> RtcConnection | None:
        row = await self._db.fetchone(
            "SELECT * FROM rtc_connections WHERE instance_id=?",
            (instance_id,),
        )
        r = _to_dict(row)
        if r is None:
            return None
        return RtcConnection(
            instance_id=r["instance_id"],
            transport=r["transport"],
            connected_at=r["connected_at"],
            last_ping_at=r["last_ping_at"],
        )


# ─── Admin repo ──────────────────────────────────────────────────────────


@runtime_checkable
class AbstractGfsAdminRepo(Protocol):
    # server_config K/V
    async def get_config(self, key: str) -> str | None: ...
    async def set_config(self, key: str, value: str) -> None: ...
    async def get_configs(self, keys: list[str]) -> dict[str, str]: ...

    # Admin sessions
    async def create_session(self, token: str, expires_at: int) -> None: ...
    async def get_session(self, token: str) -> AdminSession | None: ...
    async def delete_session(self, token: str) -> None: ...
    async def purge_expired_sessions(self, now: int) -> None: ...

    # Brute-force tracking
    async def begin_login_attempt(
        self, ip: str, *, since: int, max_attempts: int
    ) -> bool: ...
    async def release_login_attempt(self, ip: str) -> None: ...
    async def count_failed_attempts(self, ip: str, since: int) -> int: ...

    # Audit log
    async def log_admin_action(
        self,
        *,
        action: str,
        target_type: str | None,
        target_id: str | None,
        metadata: dict,
        admin_ip: str | None,
    ) -> None: ...
    async def list_admin_actions(
        self,
        *,
        action: str | None = None,
        since: int | None = None,
        limit: int = 200,
    ) -> list[dict]: ...

    # Fraud reports
    async def save_fraud_report(self, report: GfsFraudReport) -> bool: ...
    async def get_fraud_report(self, report_id: str) -> GfsFraudReport | None: ...
    async def list_fraud_reports(
        self,
        *,
        status: str | None = None,
        limit: int = 500,
    ) -> list[GfsFraudReport]: ...
    async def count_reporters_for_target(
        self,
        target_type: str,
        target_id: str,
    ) -> int: ...
    async def set_fraud_report_status(
        self,
        report_id: str,
        status: str,
        reviewed_by: str,
    ) -> None: ...
    async def mark_pending_reports_acted(
        self,
        target_type: str,
        target_id: str,
        reviewed_by: str,
    ) -> None: ...
    async def count_reports_by_reporter(
        self,
        reporter_instance_id: str,
        since: int,
    ) -> int: ...

    # Appeals
    async def save_appeal(self, appeal: GfsAppeal) -> None: ...
    async def get_appeal(self, appeal_id: str) -> GfsAppeal | None: ...
    async def list_appeals(
        self,
        *,
        status: str | None = None,
    ) -> list[GfsAppeal]: ...
    async def set_appeal_status(
        self,
        appeal_id: str,
        status: str,
        decided_by: str,
    ) -> None: ...

    # Pair tokens
    async def save_pair_token(
        self,
        token: str,
        ip: str,
        *,
        max_live_per_ip: int,
        max_live_total: int,
        guaranteed_per_ip: int = 0,
    ) -> bool: ...
    async def count_live_pair_tokens(self, ip: str) -> int: ...
    async def consume_pair_token(self, token: str) -> bool: ...
    async def prune_old_pair_tokens(self, cutoff: int) -> int: ...


class SqliteGfsAdminRepo:
    """SQLite-backed :class:`AbstractGfsAdminRepo`."""

    __slots__ = ("_db",)

    def __init__(self, db: AsyncDatabase) -> None:
        self._db = db

    # ── server_config ──────────────────────────────────────────────────

    async def get_config(self, key: str) -> str | None:
        row = await self._db.fetchone(
            "SELECT value FROM server_config WHERE key=?",
            (key,),
        )
        return row["value"] if row else None

    async def set_config(self, key: str, value: str) -> None:
        await self._db.enqueue(
            "INSERT INTO server_config(key, value) VALUES(?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, value),
        )

    async def get_configs(self, keys: list[str]) -> dict[str, str]:
        if not keys:
            return {}
        placeholders = ",".join("?" * len(keys))
        rows = await self._db.fetchall(
            f"SELECT key, value FROM server_config WHERE key IN ({placeholders})",
            tuple(keys),
        )
        return {r["key"]: r["value"] for r in rows}

    # ── Sessions ───────────────────────────────────────────────────────

    async def create_session(self, token: str, expires_at: int) -> None:
        await self._db.enqueue(
            "INSERT INTO admin_sessions(token, expires_at) VALUES(?, ?)",
            (token, expires_at),
        )

    async def get_session(self, token: str) -> AdminSession | None:
        row = await self._db.fetchone(
            "SELECT * FROM admin_sessions WHERE token=?",
            (token,),
        )
        if row is None:
            return None
        return AdminSession(
            token=row["token"],
            expires_at=int(row["expires_at"]),
            created_at=int(row["created_at"]),
        )

    async def delete_session(self, token: str) -> None:
        await self._db.enqueue(
            "DELETE FROM admin_sessions WHERE token=?",
            (token,),
        )

    async def purge_expired_sessions(self, now: int) -> None:
        await self._db.enqueue(
            "DELETE FROM admin_sessions WHERE expires_at < ?",
            (now,),
        )

    # ── Brute-force tracking ──────────────────────────────────────────

    async def begin_login_attempt(
        self, ip: str, *, since: int, max_attempts: int
    ) -> bool:
        """Count an attempt of *ip*, or return ``False`` when it already has
        *max_attempts* since *since*. One statement, so parallel attempts
        (on other cluster nodes too) can't all see the same count."""
        counted = await self._db.enqueue_rowcount(
            "INSERT INTO admin_login_attempts(ip) SELECT ? WHERE "
            "(SELECT COUNT(*) FROM admin_login_attempts "
            "WHERE ip=? AND attempted_at >= ?) < ?",
            (ip, ip, since, max_attempts),
        )
        if not counted:
            return False
        # Prune-on-write: GFS has no recurring cleanup scheduler, and this
        # table is purely a short-window rate-limit counter, so drop rows
        # older than the retention window to keep it bounded.
        now_seconds = int(time.time())
        await self._db.enqueue(
            "DELETE FROM admin_login_attempts WHERE attempted_at < ?",
            (now_seconds - _ADMIN_LOGIN_ATTEMPT_RETENTION_SECONDS,),
        )
        return True

    async def release_login_attempt(self, ip: str) -> None:
        """Give back the latest attempt of *ip*: its password was right."""
        await self._db.enqueue(
            "DELETE FROM admin_login_attempts WHERE rowid = ("
            "SELECT rowid FROM admin_login_attempts WHERE ip=? "
            "ORDER BY attempted_at DESC LIMIT 1)",
            (ip,),
        )

    async def count_failed_attempts(self, ip: str, since: int) -> int:
        return int(
            await self._db.fetchval(
                "SELECT COUNT(*) FROM admin_login_attempts "
                "WHERE ip=? AND attempted_at >= ?",
                (ip, since),
                default=0,
            )
        )

    # ── Audit log ─────────────────────────────────────────────────────

    async def log_admin_action(
        self,
        *,
        action: str,
        target_type: str | None,
        target_id: str | None,
        metadata: dict,
        admin_ip: str | None,
    ) -> None:
        await self._db.enqueue(
            """
            INSERT INTO admin_audit_log(
                action, target_type, target_id, metadata_json, admin_ip
            ) VALUES(?, ?, ?, ?, ?)
            """,
            (
                action,
                target_type,
                target_id,
                nbjson.dumps(metadata or {}).decode(),
                admin_ip,
            ),
        )

    async def list_admin_actions(
        self,
        *,
        action: str | None = None,
        since: int | None = None,
        limit: int = 200,
    ) -> list[dict]:
        clauses = []
        params: list[Any] = []
        if action:
            clauses.append("action=?")
            params.append(action)
        if since:
            clauses.append("created_at >= ?")
            params.append(since)
        where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(int(limit))
        rows = await self._db.fetchall(
            f"SELECT * FROM admin_audit_log{where} ORDER BY created_at DESC LIMIT ?",
            tuple(params),
        )
        return [
            {
                "id": r["id"],
                "action": r["action"],
                "target_type": r["target_type"],
                "target_id": r["target_id"],
                "metadata": _safe_json(r["metadata_json"]),
                "admin_ip": r["admin_ip"],
                "created_at": int(r["created_at"]),
            }
            for r in rows
        ]

    # ── Fraud reports ─────────────────────────────────────────────────

    async def save_fraud_report(self, report: GfsFraudReport) -> bool:
        try:
            await self._db.enqueue(
                """
                INSERT INTO gfs_fraud_reports(
                    id, target_type, target_id, category, notes,
                    reporter_instance_id, reporter_user_id, status,
                    created_at
                ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    report.id,
                    report.target_type,
                    report.target_id,
                    report.category,
                    report.notes,
                    report.reporter_instance_id,
                    report.reporter_user_id,
                    report.status,
                    int(report.created_at),
                ),
            )
            return True
        except Exception as exc:
            if "unique" in str(exc).lower() or "constraint" in str(exc).lower():
                return False
            raise

    async def get_fraud_report(
        self,
        report_id: str,
    ) -> GfsFraudReport | None:
        row = await self._db.fetchone(
            "SELECT * FROM gfs_fraud_reports WHERE id=?",
            (report_id,),
        )
        return _row_to_report(_to_dict(row))

    async def list_fraud_reports(
        self,
        *,
        status: str | None = None,
        limit: int = 500,
    ) -> list[GfsFraudReport]:
        if status is None:
            rows = await self._db.fetchall(
                "SELECT * FROM gfs_fraud_reports ORDER BY created_at DESC LIMIT ?",
                (int(limit),),
            )
        else:
            rows = await self._db.fetchall(
                "SELECT * FROM gfs_fraud_reports WHERE status=? "
                "ORDER BY created_at DESC LIMIT ?",
                (status, int(limit)),
            )
        return [r for r in (_row_to_report(_to_dict(row)) for row in rows) if r]

    async def count_reporters_for_target(
        self,
        target_type: str,
        target_id: str,
    ) -> int:
        return int(
            await self._db.fetchval(
                "SELECT COUNT(DISTINCT reporter_instance_id) "
                "FROM gfs_fraud_reports "
                "WHERE target_type=? AND target_id=? AND status='pending'",
                (target_type, target_id),
                default=0,
            )
        )

    async def set_fraud_report_status(
        self,
        report_id: str,
        status: str,
        reviewed_by: str,
    ) -> None:
        await self._db.enqueue(
            "UPDATE gfs_fraud_reports SET status=?, reviewed_by=?, "
            "reviewed_at=strftime('%s','now') WHERE id=?",
            (status, reviewed_by, report_id),
        )

    async def mark_pending_reports_acted(
        self,
        target_type: str,
        target_id: str,
        reviewed_by: str,
    ) -> None:
        await self._db.enqueue(
            "UPDATE gfs_fraud_reports SET status='acted', "
            "reviewed_by=?, reviewed_at=strftime('%s','now') "
            "WHERE target_type=? AND target_id=? AND status='pending'",
            (reviewed_by, target_type, target_id),
        )

    async def count_reports_by_reporter(
        self,
        reporter_instance_id: str,
        since: int,
    ) -> int:
        return int(
            await self._db.fetchval(
                "SELECT COUNT(*) FROM gfs_fraud_reports "
                "WHERE reporter_instance_id=? AND created_at >= ?",
                (reporter_instance_id, since),
                default=0,
            )
        )

    # ── Appeals ───────────────────────────────────────────────────────

    async def save_appeal(self, appeal: GfsAppeal) -> None:
        await self._db.enqueue(
            """
            INSERT INTO gfs_appeals(
                id, target_type, target_id, message, status, created_at
            ) VALUES(?, ?, ?, ?, ?, ?)
            """,
            (
                appeal.id,
                appeal.target_type,
                appeal.target_id,
                appeal.message,
                appeal.status,
                int(appeal.created_at),
            ),
        )

    async def get_appeal(self, appeal_id: str) -> GfsAppeal | None:
        row = await self._db.fetchone(
            "SELECT * FROM gfs_appeals WHERE id=?",
            (appeal_id,),
        )
        if row is None:
            return None
        return GfsAppeal(
            id=row["id"],
            target_type=row["target_type"],
            target_id=row["target_id"],
            message=row["message"] or "",
            status=row["status"],
            created_at=int(row["created_at"]),
            decided_at=int(row["decided_at"]) if row["decided_at"] else None,
            decided_by=row["decided_by"],
        )

    async def list_appeals(
        self,
        *,
        status: str | None = None,
    ) -> list[GfsAppeal]:
        if status is None:
            rows = await self._db.fetchall(
                "SELECT * FROM gfs_appeals ORDER BY created_at DESC",
            )
        else:
            rows = await self._db.fetchall(
                "SELECT * FROM gfs_appeals WHERE status=? ORDER BY created_at DESC",
                (status,),
            )
        return [
            GfsAppeal(
                id=r["id"],
                target_type=r["target_type"],
                target_id=r["target_id"],
                message=r["message"] or "",
                status=r["status"],
                created_at=int(r["created_at"]),
                decided_at=int(r["decided_at"]) if r["decided_at"] else None,
                decided_by=r["decided_by"],
            )
            for r in rows
        ]

    async def set_appeal_status(
        self,
        appeal_id: str,
        status: str,
        decided_by: str,
    ) -> None:
        await self._db.enqueue(
            "UPDATE gfs_appeals SET status=?, decided_by=?, "
            "decided_at=strftime('%s','now') WHERE id=?",
            (status, decided_by, appeal_id),
        )

    # ── Pair tokens ───────────────────────────────────────────────────

    async def save_pair_token(
        self,
        token: str,
        ip: str,
        *,
        max_live_per_ip: int,
        max_live_total: int,
        guaranteed_per_ip: int = 0,
    ) -> bool:
        """Store *token* for *ip* unless a live-token cap is reached.

        Live = unconsumed and inside the TTL. *ip* may hold at most
        *max_live_per_ip*; the server-wide *max_live_total* applies only once
        *ip* already holds *guaranteed_per_ip* — so a few heavy sources that
        fill the server cap can't deny a code to an address holding none.

        ONE conditional ``INSERT … SELECT``: the counts and the insert are a
        single statement, atomic in SQLite — also across cluster nodes
        sharing the file — so concurrent mints can never overshoot a cap the
        way count-then-insert would. Returns ``True`` iff the token was stored.
        """
        since = int(time.time()) - PAIR_TOKEN_TTL_SECONDS
        changed = await self._db.enqueue_rowcount(
            "INSERT INTO gfs_pair_tokens(token, ip) SELECT ?, ? FROM ("
            "SELECT (SELECT COUNT(*) FROM gfs_pair_tokens WHERE ip=? "
            "AND created_at >= ? AND consumed_at IS NULL) AS per_ip, "
            "(SELECT COUNT(*) FROM gfs_pair_tokens "
            "WHERE created_at >= ? AND consumed_at IS NULL) AS total) "
            "WHERE per_ip < ? AND (per_ip < ? OR total < ?)",
            (
                token,
                ip,
                ip,
                since,
                since,
                max_live_per_ip,
                guaranteed_per_ip,
                max_live_total,
            ),
        )
        return changed == 1

    async def count_live_pair_tokens(self, ip: str) -> int:
        """Live (unexpired, unconsumed) pairing tokens held by *ip* — read
        only after a refused mint, to say which cap was hit."""
        return int(
            await self._db.fetchval(
                "SELECT COUNT(*) FROM gfs_pair_tokens WHERE ip=? "
                "AND created_at >= ? AND consumed_at IS NULL",
                (ip, int(time.time()) - PAIR_TOKEN_TTL_SECONDS),
                default=0,
            )
        )

    async def consume_pair_token(self, token: str) -> bool:
        """Single-use + 10-min TTL, consumed ATOMICALLY.

        One conditional ``UPDATE`` that only matches an unused, unexpired
        row; the token counts as consumed iff exactly one row changed. A
        SELECT-then-UPDATE let concurrent registers all see the row unused
        and all succeed — one token minting unboundedly many households. A
        single statement is atomic in SQLite, also across cluster nodes
        sharing the file.
        """
        changed = await self._db.enqueue_rowcount(
            "UPDATE gfs_pair_tokens SET consumed_at=strftime('%s','now') "
            "WHERE token=? AND consumed_at IS NULL AND created_at >= ?",
            (token, int(time.time()) - PAIR_TOKEN_TTL_SECONDS),
        )
        return changed == 1

    async def prune_old_pair_tokens(self, cutoff: int) -> int:
        """Delete pair tokens created before ``cutoff`` (unix seconds).

        Tokens are single-use with a 10-min TTL and only live ones count
        against the mint caps, so older rows are dead weight.
        """

        def _run(conn) -> int:
            cur = conn.execute(
                "DELETE FROM gfs_pair_tokens WHERE created_at < ?",
                (cutoff,),
            )
            return int(cur.rowcount or 0)

        return await self._db.transact(_run)


# ─── Cluster repo (unchanged surface) ────────────────────────────────────


@runtime_checkable
class AbstractClusterRepo(Protocol):
    async def approve_node(self, node_id: str, url: str, approved_key: str) -> None: ...
    async def list_nodes(self) -> list[ClusterNode]: ...
    async def insert_node(self, node: ClusterNode) -> None: ...
    async def touch_node(
        self,
        node_id: str,
        *,
        status: str,
        last_seen: str | None,
        sibling_url: str = "",
    ) -> None: ...
    async def reclaim_node(
        self,
        node_id: str,
        *,
        url: str,
        public_key: str,
        status: str,
        last_seen: str,
    ) -> None: ...
    async def remove_node(self, node_id: str) -> None: ...
    async def remove_stale_siblings(
        self, *, own_key: str, seen_before: str, keep_node_id: str
    ) -> int: ...
    async def update_active_sync_sessions(
        self,
        node_id: str,
        count: int,
    ) -> None: ...


class SqliteClusterRepo:
    """SQLite-backed :class:`AbstractClusterRepo`."""

    __slots__ = ("_db",)

    def __init__(self, db: AsyncDatabase) -> None:
        self._db = db

    async def approve_node(self, node_id: str, url: str, approved_key: str) -> None:
        """Admin add-peer: create or update the row with its approved key
        and URL.

        The ONLY writer of ``approved_key`` and ``approved_url`` (the URL
        every outbound frame to the node goes to) — the node's cluster-membership
        credential (spec §24.10). Once set it never moves, and neither does
        the URL approved with it: an approval under a different key changes
        nothing (the caller re-reads the row to tell — a losing race between
        two approvals), a re-add under the same key only refreshes the URL,
        and rotation is
        :meth:`remove_node` then a fresh approval. ``public_key`` is set to
        the approved key as well, so a node still on the previous release
        and sharing this DB (which trusts ``public_key``) honours the
        approval during a rolling upgrade.
        """
        await self._db.enqueue(
            """
            INSERT INTO cluster_nodes(
                node_id, url, public_key, approved_key, approved_url
            ) VALUES(?, ?, ?, ?, ?)
            ON CONFLICT(node_id) DO UPDATE SET
                url=CASE
                    WHEN cluster_nodes.approved_key IN ('', excluded.approved_key)
                    THEN excluded.url
                    ELSE cluster_nodes.url
                END,
                approved_url=CASE
                    WHEN cluster_nodes.approved_key IN ('', excluded.approved_key)
                    THEN excluded.approved_url
                    ELSE cluster_nodes.approved_url
                END,
                public_key=CASE
                    WHEN cluster_nodes.approved_key IN ('', excluded.approved_key)
                    THEN excluded.public_key
                    ELSE cluster_nodes.public_key
                END,
                approved_key=COALESCE(
                    NULLIF(cluster_nodes.approved_key, ''),
                    excluded.approved_key
                )
            """,
            (node_id, url, approved_key, approved_key, url),
        )

    async def insert_node(self, node: ClusterNode) -> None:
        """Create a row for a node we have no row for; an existing row is
        left exactly as it is (``ON CONFLICT DO NOTHING``).

        Never used to refresh a row: a refresh that re-created one would
        undo an admin removal that landed while it was in flight.
        """
        await self._db.enqueue(
            """
            INSERT INTO cluster_nodes(
                node_id, url, public_key, status, last_seen
            ) VALUES(?, ?, ?, ?, ?)
            ON CONFLICT(node_id) DO NOTHING
            """,
            (node.node_id, node.url, node.public_key, node.status, node.last_seen),
        )

    async def touch_node(
        self,
        node_id: str,
        *,
        status: str,
        last_seen: str | None,
        sibling_url: str = "",
    ) -> None:
        """Refresh an EXISTING row's liveness — UPDATE only.

        Writes ``status`` + ``last_seen``; never inserts and never touches
        a key. A non-empty *sibling_url* — the URL a shared-seed sibling's
        HELLO verified under our own key carried — replaces ``url``, but
        only on a row with no ``approved_key``: an approved node's URL never
        moves in-band, and the check sits in the UPDATE itself so an admin
        approval racing the caller's read still wins. A row an admin
        removed while the caller was pinging or verifying stays removed,
        and a re-added row keeps its new key.
        """
        await self._db.enqueue(
            """
            UPDATE cluster_nodes SET
                status=?,
                last_seen=?,
                url=CASE WHEN ?<>'' AND approved_key='' THEN ? ELSE url END
            WHERE node_id=?
            """,
            (status, last_seen, sibling_url, sibling_url, node_id),
        )

    async def reclaim_node(
        self,
        node_id: str,
        *,
        url: str,
        public_key: str,
        status: str,
        last_seen: str,
    ) -> None:
        """Re-key an EXISTING row with no approval to our own *public_key*
        and the *url* a HELLO verified under that key carried — UPDATE only.

        For a shared-seed sibling whose row an old-version node sharing the
        DB rewrote by trust-on-first-use. A row an admin approved (or
        removed) meanwhile is left alone.
        """
        await self._db.enqueue(
            """
            UPDATE cluster_nodes SET
                url=?, public_key=?, status=?, last_seen=?
            WHERE node_id=? AND approved_key=''
            """,
            (url, public_key, status, last_seen, node_id),
        )

    async def list_nodes(self) -> list[ClusterNode]:
        rows = await self._db.fetchall(
            "SELECT * FROM cluster_nodes ORDER BY added_at",
        )
        return [
            ClusterNode(
                node_id=r["node_id"],
                url=r["url"],
                public_key=r["public_key"] or "",
                approved_key=r["approved_key"] or "",
                approved_url=r["approved_url"] or "",
                status=r["status"],
                last_seen=r["last_seen"],
                added_at=r["added_at"],
                active_sync_sessions=int(r["active_sync_sessions"] or 0),
            )
            for r in rows
        ]

    async def remove_node(self, node_id: str) -> None:
        await self._db.enqueue(
            "DELETE FROM cluster_nodes WHERE node_id=?",
            (node_id,),
        )

    async def remove_stale_siblings(
        self, *, own_key: str, seen_before: str, keep_node_id: str
    ) -> int:
        """Delete shared-seed sibling rows — no approval, ``public_key`` our
        own *own_key* — last seen (or, never seen, added) before
        *seen_before* (naive UTC ``YYYY-MM-DD HH:MM:SS``). Returns the count.

        One statement, so a row an admin approves concurrently is never
        deleted. ``datetime()`` normalises both timestamp shapes a row may
        hold (naive, or an older build's tz-aware ISO); an unparsable one
        is kept.
        """
        return await self._db.enqueue_rowcount(
            """
            DELETE FROM cluster_nodes
            WHERE approved_key=''
              AND lower(public_key)=?
              AND node_id<>?
              AND datetime(COALESCE(last_seen, added_at)) < datetime(?)
            """,
            (own_key.lower(), keep_node_id, seen_before),
        )

    async def update_active_sync_sessions(
        self,
        node_id: str,
        count: int,
    ) -> None:
        """Persist the per-node sync-signaling load (spec §24.10.7).

        Touches only ``active_sync_sessions`` — keeps the heartbeat /
        round-robin update path from clobbering ``status`` or
        ``last_seen``.
        """
        await self._db.enqueue(
            "UPDATE cluster_nodes SET active_sync_sessions=? WHERE node_id=?",
            (max(0, int(count)), node_id),
        )


# ─── Helpers ──────────────────────────────────────────────────────────────


def _to_dict(row) -> dict | None:
    if row is None:
        return None
    # aiosqlite rows already behave like dicts.
    if isinstance(row, dict):
        return row
    try:
        return dict(row)
    except TypeError:
        return None


def _safe_json(value) -> dict:
    if not value:
        return {}
    try:
        parsed = nbjson.loads(value)
        return parsed if isinstance(parsed, dict) else {}
    except ValueError, TypeError:
        return {}


def _row_to_instance(row: dict | None) -> ClientInstance | None:
    if row is None:
        return None
    return ClientInstance(
        instance_id=row["instance_id"],
        display_name=row.get("display_name", ""),
        public_key=row.get("public_key", ""),
        status=row.get("status", "pending"),
        auto_accept=bool(row.get("auto_accept", 0)),
        connected_at=row.get("connected_at", ""),
        keywrap_public_key=row.get("keywrap_public_key") or "",
        kem_suite=row.get("kem_suite") or "",
        keywrap_sig=row.get("keywrap_sig") or "",
    )


def _row_to_space(row: dict | None) -> GlobalSpace | None:
    if row is None:
        return None
    return GlobalSpace(
        space_id=row["space_id"],
        owning_instance=row.get("owning_instance", ""),
        name=row.get("name", ""),
        description=row.get("description"),
        about_markdown=row.get("about_markdown"),
        cover_url=row.get("cover_url"),
        icon_url=row.get("icon_url"),
        min_age=int(row.get("min_age") or 0),
        category=row.get("category", "general"),
        # Fail-closed: a row written before 0009 (or by a cluster peer that
        # sent no join mode) reads as invite-only — the narrowest way in.
        join_mode=normalize_join_mode(row.get("join_mode")),
        # Fail-closed likewise: a row written before 0010 (or by a cluster
        # peer that sent no flag) is NOT publicly readable until the owner's
        # next signed publish says it is.
        allow_subscribers=bool(row.get("allow_subscribers") or 0),
        accent_color=row.get("accent_color", "#6366f1"),
        primary_color=row.get("primary_color") or "#6366f1",
        status=row.get("status", "pending"),
        subscriber_count=int(row.get("subscriber_count") or 0),
        posts_per_week=float(row.get("posts_per_week") or 0.0),
        published_at=row.get("published_at", ""),
        identity_public_key=row.get("identity_public_key") or "",
        authority_cert=_load_cert(row.get("authority_cert")),
        authority_rotation_seq=int(row.get("authority_rotation_seq") or 0),
        withdrawn=bool(row.get("withdrawn") or 0),
        place_lat=row.get("place_lat"),
        place_lon=row.get("place_lon"),
        place_radius_km=row.get("place_radius_km"),
        join_contact=_load_cert(row.get("join_contact")),
        member_count=_opt_int(row.get("member_count")),
        follower_count=_opt_int(row.get("follower_count")),
        counts_ts=row.get("counts_ts") or None,
    )


def _opt_int(value: object) -> int | None:
    """A stored nullable count: NULL stays ``None`` ("no number")."""
    return int(value) if isinstance(value, int) else None


def _dump_cert(cert: dict | None) -> str | None:
    """Canonical JSON for the stored cert (stable for the CAS compare)."""
    if cert is None:
        return None
    return nbjson.dumps(cert, option=nbjson.OPT_SORT_KEYS).decode()


def _load_cert(raw: object) -> dict | None:
    if not isinstance(raw, str) or not raw:
        return None
    try:
        value = nbjson.loads(raw)
    except ValueError:
        return None
    return value if isinstance(value, dict) else None


def _row_to_report(row: dict | None) -> GfsFraudReport | None:
    if row is None:
        return None
    return GfsFraudReport(
        id=row["id"],
        target_type=row["target_type"],
        target_id=row["target_id"],
        category=row["category"],
        notes=row.get("notes"),
        reporter_instance_id=row["reporter_instance_id"],
        reporter_user_id=row.get("reporter_user_id"),
        status=row["status"],
        created_at=int(row["created_at"]),
        reviewed_by=row.get("reviewed_by"),
        reviewed_at=int(row["reviewed_at"]) if row.get("reviewed_at") else None,
    )


# ─── Highlight publication repos (§highlights_public) ───────────────────────────


@runtime_checkable
class AbstractGfsHighlightPublicationRepo(Protocol):
    async def upsert(self, pub: GfsHighlightPublication) -> None: ...
    async def get(
        self,
        highlight_id: str,
        instance_id: str,
    ) -> GfsHighlightPublication | None: ...
    async def delete(self, highlight_id: str, instance_id: str) -> int: ...
    async def prune_expired(self, now: int) -> int: ...
    async def list_for_instance(
        self,
        instance_id: str,
    ) -> list[GfsHighlightPublication]: ...


class SqliteGfsHighlightPublicationRepo:
    """SQLite-backed :class:`AbstractGfsHighlightPublicationRepo`."""

    __slots__ = ("_db",)

    def __init__(self, db: AsyncDatabase) -> None:
        self._db = db

    async def upsert(self, pub: GfsHighlightPublication) -> None:
        # Re-publishing (e.g. to bump expires_at, or to swap GFSes)
        # overwrites the routing metadata in place — the GFS stores no
        # content, only the signed publish record.
        await self._db.enqueue(
            """
            INSERT INTO gfs_highlight_publications(
                highlight_id, instance_id, expires_at, published_at,
                publish_signature
            ) VALUES(?,?,?,?,?)
            ON CONFLICT(highlight_id, instance_id) DO UPDATE SET
                expires_at            = excluded.expires_at,
                published_at          = excluded.published_at,
                publish_signature     = excluded.publish_signature
            """,
            (
                pub.highlight_id,
                pub.instance_id,
                pub.expires_at,
                pub.published_at,
                pub.publish_signature,
            ),
        )

    async def get(
        self,
        highlight_id: str,
        instance_id: str,
    ) -> GfsHighlightPublication | None:
        row = await self._db.fetchone(
            "SELECT highlight_id, instance_id, expires_at, published_at, "
            "publish_signature "
            "FROM gfs_highlight_publications "
            "WHERE highlight_id=? AND instance_id=?",
            (highlight_id, instance_id),
        )
        return _row_to_highlight_pub(_as_dict(row))

    async def delete(self, highlight_id: str, instance_id: str) -> int:
        # ``rowcount`` lets the caller distinguish "no-op" from "deleted"
        # so the unpublish route can return 404 on stale tokens.
        def _run(conn) -> int:
            cur = conn.execute(
                "DELETE FROM gfs_highlight_publications WHERE highlight_id=? AND instance_id=?",
                (highlight_id, instance_id),
            )
            return int(cur.rowcount or 0)

        return await self._db.transact(_run)

    async def prune_expired(self, now: int) -> int:
        def _run(conn) -> int:
            cur = conn.execute(
                "DELETE FROM gfs_highlight_publications WHERE expires_at < ?",
                (now,),
            )
            return int(cur.rowcount or 0)

        return await self._db.transact(_run)

    async def list_for_instance(
        self,
        instance_id: str,
    ) -> list[GfsHighlightPublication]:
        rows = await self._db.fetchall(
            "SELECT highlight_id, instance_id, expires_at, published_at, "
            "publish_signature "
            "FROM gfs_highlight_publications "
            "WHERE instance_id=? ORDER BY published_at DESC",
            (instance_id,),
        )
        out: list[GfsHighlightPublication] = []
        for r in rows:
            pub = _row_to_highlight_pub(_as_dict(r))
            if pub is not None:
                out.append(pub)
        return out


@runtime_checkable
class AbstractGfsHighlightTokenRepo(Protocol):
    async def insert(self, token: GfsHighlightToken) -> None: ...
    async def lookup_active(
        self,
        token: str,
        *,
        now: int,
    ) -> tuple[GfsHighlightToken, GfsHighlightPublication] | None: ...
    async def list_for(
        self,
        highlight_id: str,
        instance_id: str,
    ) -> list[GfsHighlightToken]: ...
    async def revoke(
        self,
        token: str,
        instance_id: str,
        *,
        now: int,
    ) -> int: ...


class SqliteGfsHighlightTokenRepo:
    """SQLite-backed :class:`AbstractGfsHighlightTokenRepo`.

    ``lookup_active`` joins against ``gfs_highlight_publications`` so the
    public landing page can resolve a token in one round-trip and
    apply the parent's ``expires_at`` cap server-side.
    """

    __slots__ = ("_db",)

    def __init__(self, db: AsyncDatabase) -> None:
        self._db = db

    async def insert(self, token: GfsHighlightToken) -> None:
        await self._db.enqueue(
            """
            INSERT INTO gfs_highlight_tokens(
                token, highlight_id, instance_id, label, created_at, revoked_at
            ) VALUES(?,?,?,?,?,?)
            """,
            (
                token.token,
                token.highlight_id,
                token.instance_id,
                token.label,
                token.created_at,
                token.revoked_at,
            ),
        )

    async def lookup_active(
        self,
        token: str,
        *,
        now: int,
    ) -> tuple[GfsHighlightToken, GfsHighlightPublication] | None:
        row = await self._db.fetchone(
            """
            SELECT t.token, t.highlight_id, t.instance_id, t.label,
                   t.created_at AS t_created_at, t.revoked_at AS t_revoked_at,
                   p.expires_at, p.published_at, p.publish_signature
              FROM gfs_highlight_tokens AS t
              JOIN gfs_highlight_publications AS p
                ON p.highlight_id = t.highlight_id AND p.instance_id = t.instance_id
             WHERE t.token = ?
               AND t.revoked_at IS NULL
               AND p.expires_at > ?
            """,
            (token, now),
        )
        if row is None:
            return None
        d = _as_dict(row)
        tok = GfsHighlightToken(
            token=d["token"],
            highlight_id=d["highlight_id"],
            instance_id=d["instance_id"],
            label=d.get("label"),
            created_at=int(d["t_created_at"]),
            revoked_at=(
                int(d["t_revoked_at"]) if d.get("t_revoked_at") is not None else None
            ),
        )
        pub = GfsHighlightPublication(
            highlight_id=d["highlight_id"],
            instance_id=d["instance_id"],
            expires_at=int(d["expires_at"]),
            published_at=int(d["published_at"]),
            publish_signature=d["publish_signature"],
        )
        return tok, pub

    async def list_for(
        self,
        highlight_id: str,
        instance_id: str,
    ) -> list[GfsHighlightToken]:
        rows = await self._db.fetchall(
            "SELECT token, highlight_id, instance_id, label, created_at, revoked_at "
            "FROM gfs_highlight_tokens "
            "WHERE highlight_id=? AND instance_id=? ORDER BY created_at DESC",
            (highlight_id, instance_id),
        )
        out: list[GfsHighlightToken] = []
        for r in rows:
            d = _as_dict(r)
            out.append(
                GfsHighlightToken(
                    token=d["token"],
                    highlight_id=d["highlight_id"],
                    instance_id=d["instance_id"],
                    label=d.get("label"),
                    created_at=int(d["created_at"]),
                    revoked_at=(
                        int(d["revoked_at"])
                        if d.get("revoked_at") is not None
                        else None
                    ),
                )
            )
        return out

    async def revoke(
        self,
        token: str,
        instance_id: str,
        *,
        now: int,
    ) -> int:
        # ``instance_id`` guard: only the owning instance can revoke its
        # own tokens, not whoever happens to know the token string.
        def _run(conn) -> int:
            cur = conn.execute(
                "UPDATE gfs_highlight_tokens SET revoked_at=? "
                "WHERE token=? AND instance_id=? AND revoked_at IS NULL",
                (now, token, instance_id),
            )
            return int(cur.rowcount or 0)

        return await self._db.transact(_run)


def _as_dict(row: Any) -> dict:
    if row is None:
        return {}
    if isinstance(row, dict):
        return row
    # sqlite3.Row supports keys() + indexing, which is what dict() reads.
    return dict(row)


def _row_to_highlight_pub(row: dict) -> GfsHighlightPublication | None:
    if not row:
        return None
    return GfsHighlightPublication(
        highlight_id=row["highlight_id"],
        instance_id=row["instance_id"],
        expires_at=int(row["expires_at"]),
        published_at=int(row["published_at"]),
        publish_signature=row["publish_signature"],
    )


# ─── Public Momentum directory + follow graph (§Momentum-public) ─────────


@runtime_checkable
class AbstractGfsUserRegistrationRepo(Protocol):
    async def upsert(self, reg: GfsUserRegistration) -> None: ...
    async def delete(self, user_id: str) -> int: ...
    async def get(self, user_id: str) -> GfsUserRegistration | None: ...
    async def list_active(
        self, *, q: str | None = None, limit: int = 200
    ) -> list[GfsUserRegistration]: ...
    async def most_followed_ids(self, *, limit: int = 200) -> list[str]: ...
    async def list_active_by_ids(
        self, user_ids: list[str]
    ) -> list[GfsUserRegistration]: ...
    async def list_for_instance(
        self, instance_id: str
    ) -> list[GfsUserRegistration]: ...
    async def set_picture_digest(
        self, *, user_id: str, picture_digest: str | None
    ) -> int: ...


_USER_REG_COLS = (
    "user_id, instance_id, username, display_name, picture_url, bio, "
    "picture_digest, home_instance_pk, registered_at, status"
)


class SqliteGfsUserRegistrationRepo:
    def __init__(self, db: AsyncDatabase) -> None:
        self._db = db

    async def upsert(self, reg: GfsUserRegistration) -> None:
        await self._db.enqueue(
            "INSERT INTO gfs_user_registrations("
            "user_id, instance_id, username, display_name, picture_url, bio, "
            "picture_digest, home_instance_pk, registered_at, status) "
            "VALUES(?,?,?,?,?,?,?,?,?,?) "
            "ON CONFLICT(user_id) DO UPDATE SET "
            "instance_id=excluded.instance_id, "
            "username=excluded.username, "
            "display_name=excluded.display_name, "
            "picture_url=excluded.picture_url, "
            "bio=excluded.bio, "
            "picture_digest=excluded.picture_digest, "
            "home_instance_pk=excluded.home_instance_pk, "
            "status=excluded.status",
            (
                reg.user_id,
                reg.instance_id,
                reg.username,
                reg.display_name,
                reg.picture_url,
                reg.bio,
                reg.picture_digest,
                reg.home_instance_pk,
                reg.registered_at,
                reg.status,
            ),
        )

    async def delete(self, user_id: str) -> int:
        def _run(conn) -> int:
            cur = conn.execute(
                "DELETE FROM gfs_user_registrations WHERE user_id=?",
                (user_id,),
            )
            return int(cur.rowcount or 0)

        return await self._db.transact(_run)

    async def get(self, user_id: str) -> GfsUserRegistration | None:
        row = await self._db.fetchone(
            f"SELECT {_USER_REG_COLS} FROM gfs_user_registrations WHERE user_id=?",
            (user_id,),
        )
        return _row_to_user_reg(_dict(row))

    async def list_active(
        self, *, q: str | None = None, limit: int = 200
    ) -> list[GfsUserRegistration]:
        # ``q`` is a substring match across display_name + username.
        # Caller-supplied; ``LIKE '%…%'`` is safe because the parameter
        # is bound, not interpolated.
        clamped = max(1, min(int(limit), 200))
        if q:
            like = f"%{q.strip()}%"
            rows = await self._db.fetchall(
                f"SELECT {_USER_REG_COLS} "
                "FROM gfs_user_registrations "
                "WHERE status='active' AND (display_name LIKE ? OR username LIKE ?) "
                "ORDER BY registered_at DESC LIMIT ?",
                (like, like, clamped),
            )
        else:
            rows = await self._db.fetchall(
                f"SELECT {_USER_REG_COLS} "
                "FROM gfs_user_registrations WHERE status='active' "
                "ORDER BY registered_at DESC LIMIT ?",
                (clamped,),
            )
        out = [_row_to_user_reg(_dict(r)) for r in rows]
        return [r for r in out if r is not None]

    async def most_followed_ids(self, *, limit: int = 200) -> list[str]:
        """The ids of the active authors followed by the most households
        (ties newest first) — at most *limit*, at most 200. Households, not
        follower ids: a follow's ``follower_user_id`` is whatever the signed
        household says, so one household could make up followers; it counts
        once here, and follower ids never break a tie either. One count over
        the follow graph per call — the registry keeps the answer a while."""
        clamped = max(1, min(int(limit), 200))
        rows = await self._db.fetchall(
            "SELECT r.user_id FROM gfs_user_registrations r LEFT JOIN ("
            "  SELECT followed_user_id, COUNT(DISTINCT follower_instance_id) AS h"
            "    FROM gfs_moment_follows GROUP BY followed_user_id"
            ") f ON f.followed_user_id = r.user_id "
            "WHERE r.status='active' "
            "ORDER BY COALESCE(f.h, 0) DESC, r.registered_at DESC LIMIT ?",
            (clamped,),
        )
        return [str((_dict(r) or {})["user_id"]) for r in rows]

    async def list_active_by_ids(
        self, user_ids: list[str]
    ) -> list[GfsUserRegistration]:
        """The active registrations among *user_ids* (≤ 200, any order)."""
        ids = list(dict.fromkeys(user_ids))[:200]
        if not ids:
            return []
        marks = ",".join("?" * len(ids))
        rows = await self._db.fetchall(
            f"SELECT {_USER_REG_COLS} FROM gfs_user_registrations "
            f"WHERE status='active' AND user_id IN ({marks})",
            tuple(ids),
        )
        out = [_row_to_user_reg(_dict(r)) for r in rows]
        return [r for r in out if r is not None]

    async def list_for_instance(self, instance_id: str) -> list[GfsUserRegistration]:
        rows = await self._db.fetchall(
            f"SELECT {_USER_REG_COLS} FROM gfs_user_registrations WHERE instance_id=?",
            (instance_id,),
        )
        out = [_row_to_user_reg(_dict(r)) for r in rows]
        return [r for r in out if r is not None]

    async def set_picture_digest(
        self, *, user_id: str, picture_digest: str | None
    ) -> int:
        return await self._db.enqueue(
            "UPDATE gfs_user_registrations SET picture_digest=? WHERE user_id=?",
            (picture_digest, user_id),
        )


def _dict(row: Any) -> dict | None:
    if row is None:
        return None
    return dict(row)


def _row_to_user_reg(row: dict | None) -> GfsUserRegistration | None:
    if row is None:
        return None
    return GfsUserRegistration(
        user_id=row["user_id"],
        instance_id=row["instance_id"],
        username=row["username"],
        display_name=row["display_name"],
        picture_url=row.get("picture_url"),
        home_instance_pk=row["home_instance_pk"],
        registered_at=int(row["registered_at"]),
        status=row.get("status") or "active",
        bio=row.get("bio"),
        picture_digest=row.get("picture_digest"),
    )


@runtime_checkable
class AbstractGfsMomentFollowRepo(Protocol):
    async def upsert(self, follow: GfsMomentFollow) -> None: ...
    async def delete(self, *, follower_user_id: str, followed_user_id: str) -> int: ...
    async def followers_of(self, followed_user_id: str) -> list[GfsMomentFollow]: ...
    async def following_of(self, follower_user_id: str) -> list[GfsMomentFollow]: ...
    async def follower_count(self, followed_user_id: str) -> int: ...
    async def follower_counts(self, followed_user_ids: list[str]) -> dict[str, int]: ...
    async def follower_user_ids_at(
        self, followed_user_id: str, follower_instance_id: str, *, limit: int = 50
    ) -> list[str]: ...
    async def suites_at(
        self, followed_user_id: str, follower_instance_id: str
    ) -> str | None: ...
    async def household_counts(self, followed_user_id: str) -> tuple[int, int]: ...
    async def set_household_suites(
        self, follower_instance_id: str, moment_suites: str
    ) -> int: ...
    async def recently_seen_households(
        self, followed_user_id: str, *, within_s: int
    ) -> set[str]: ...


class SqliteGfsMomentFollowRepo:
    def __init__(self, db: AsyncDatabase) -> None:
        self._db = db

    async def upsert(self, follow: GfsMomentFollow) -> None:
        await self._db.enqueue(
            "INSERT INTO gfs_moment_follows("
            "follower_user_id, follower_instance_id, followed_user_id, created_at,"
            " moment_suites) VALUES(?,?,?,?,?) "
            "ON CONFLICT(follower_user_id, followed_user_id) DO UPDATE SET "
            "follower_instance_id=excluded.follower_instance_id, "
            "moment_suites=excluded.moment_suites",
            (
                follow.follower_user_id,
                follow.follower_instance_id,
                follow.followed_user_id,
                follow.created_at,
                follow.moment_suites,
            ),
        )

    async def delete(self, *, follower_user_id: str, followed_user_id: str) -> int:
        def _run(conn) -> int:
            cur = conn.execute(
                "DELETE FROM gfs_moment_follows "
                "WHERE follower_user_id=? AND followed_user_id=?",
                (follower_user_id, followed_user_id),
            )
            return int(cur.rowcount or 0)

        return await self._db.transact(_run)

    async def followers_of(self, followed_user_id: str) -> list[GfsMomentFollow]:
        rows = await self._db.fetchall(
            "SELECT follower_user_id, follower_instance_id, followed_user_id, "
            "created_at, moment_suites "
            "FROM gfs_moment_follows WHERE followed_user_id=? "
            "ORDER BY created_at DESC",
            (followed_user_id,),
        )
        out = [_row_to_follow(_dict(r)) for r in rows]
        return [f for f in out if f is not None]

    async def following_of(self, follower_user_id: str) -> list[GfsMomentFollow]:
        rows = await self._db.fetchall(
            "SELECT follower_user_id, follower_instance_id, followed_user_id, "
            "created_at, moment_suites "
            "FROM gfs_moment_follows WHERE follower_user_id=? "
            "ORDER BY created_at DESC",
            (follower_user_id,),
        )
        out = [_row_to_follow(_dict(r)) for r in rows]
        return [f for f in out if f is not None]

    async def follower_count(self, followed_user_id: str) -> int:
        row = await self._db.fetchone(
            "SELECT COUNT(*) AS c FROM gfs_moment_follows WHERE followed_user_id=?",
            (followed_user_id,),
        )
        d = _dict(row) or {}
        return int(d.get("c") or 0)

    async def follower_counts(self, followed_user_ids: list[str]) -> dict[str, int]:
        """Follower count per id in *followed_user_ids* (≤ 200, one indexed
        query); an id nobody follows is absent."""
        ids = list(dict.fromkeys(followed_user_ids))[:200]
        if not ids:
            return {}
        marks = ",".join("?" * len(ids))
        rows = await self._db.fetchall(
            "SELECT followed_user_id, COUNT(*) AS c FROM gfs_moment_follows "
            f"WHERE followed_user_id IN ({marks}) GROUP BY followed_user_id",
            tuple(ids),
        )
        out: dict[str, int] = {}
        for raw in rows:
            d = _dict(raw) or {}
            out[str(d["followed_user_id"])] = int(d.get("c") or 0)
        return out

    async def follower_user_ids_at(
        self, followed_user_id: str, follower_instance_id: str, *, limit: int = 50
    ) -> list[str]:
        """The users of one household who follow *followed_user_id* (at
        most *limit*) — empty when that household follows them not at all."""
        rows = await self._db.fetchall(
            "SELECT follower_user_id FROM gfs_moment_follows "
            "WHERE followed_user_id=? AND follower_instance_id=? "
            "ORDER BY follower_user_id LIMIT ?",
            (followed_user_id, follower_instance_id, limit),
        )
        return [str(r["follower_user_id"]) for r in rows]

    async def recently_seen_households(
        self, followed_user_id: str, *, within_s: int
    ) -> set[str]:
        """Active follower households of *followed_user_id* that held a
        ``/gfs/ws`` session long enough within the last *within_s* seconds
        (``client_instances.relay_seen_at``) — only they get a public moment
        queued while offline, as for a member-published space item."""
        rows = await self._db.fetchall(
            "SELECT DISTINCT f.follower_instance_id FROM gfs_moment_follows f"
            " JOIN client_instances ci ON ci.instance_id = f.follower_instance_id"
            " WHERE f.followed_user_id=? AND ci.status='active'"
            " AND ci.relay_seen_at IS NOT NULL AND ci.relay_seen_at >= ?",
            (followed_user_id, int(time.time()) - int(within_s)),
        )
        return {str(r["follower_instance_id"]) for r in rows}

    async def suites_at(
        self, followed_user_id: str, follower_instance_id: str
    ) -> str | None:
        """The suites the household declared on its newest follow of the
        author (``None``: none declared, or no follow)."""
        row = await self._db.fetchone(
            "SELECT moment_suites FROM gfs_moment_follows "
            "WHERE followed_user_id=? AND follower_instance_id=? "
            "ORDER BY created_at DESC LIMIT 1",
            (followed_user_id, follower_instance_id),
        )
        return row["moment_suites"] if row is not None else None

    async def set_household_suites(
        self, follower_instance_id: str, moment_suites: str
    ) -> int:
        """Record what one household can open on every follow it holds here;
        returns how many follows changed."""

        def _run(conn) -> int:
            cur = conn.execute(
                "UPDATE gfs_moment_follows SET moment_suites=? "
                "WHERE follower_instance_id=? AND moment_suites IS NOT ?",
                (moment_suites, follower_instance_id, moment_suites),
            )
            return int(cur.rowcount or 0)

        return await self._db.transact(_run)

    async def household_counts(self, followed_user_id: str) -> tuple[int, int]:
        """``(follower households, of them with no suites declared)``."""
        row = await self._db.fetchone(
            "SELECT COUNT(*) AS households, "
            "SUM(CASE WHEN suites IS NULL THEN 1 ELSE 0 END) AS unable FROM ("
            "SELECT follower_instance_id, MAX(moment_suites) AS suites "
            "FROM gfs_moment_follows WHERE followed_user_id=? "
            "GROUP BY follower_instance_id)",
            (followed_user_id,),
        )
        d = _dict(row) or {}
        return int(d.get("households") or 0), int(d.get("unable") or 0)


def _row_to_follow(row: dict | None) -> GfsMomentFollow | None:
    if row is None:
        return None
    return GfsMomentFollow(
        follower_user_id=row["follower_user_id"],
        follower_instance_id=row["follower_instance_id"],
        followed_user_id=row["followed_user_id"],
        created_at=int(row["created_at"]),
        moment_suites=row.get("moment_suites"),
    )


# ─── Sealed moment key mailbox (v_62) ────────────────────────────────────


@runtime_checkable
class AbstractGfsMomentMediaRepo(Protocol):
    async def add(self, media: GfsMomentMedia) -> bool: ...
    async def get(self, blob_id: str) -> GfsMomentMedia | None: ...
    async def author_usage(
        self, author_user_id: str, *, since: int
    ) -> tuple[int, int]: ...
    async def delete(self, blob_id: str, *, author_user_id: str) -> int: ...
    async def expired(self, now: int, *, limit: int) -> list[str]: ...
    async def delete_ids(self, blob_ids: list[str]) -> int: ...
    async def ids_for_author(self, author_user_id: str) -> list[str]: ...


class SqliteGfsMomentMediaRepo:
    """Encrypted moment media metadata (v_63) — the bytes are files."""

    def __init__(self, db: AsyncDatabase) -> None:
        self._db = db

    async def add(self, media: GfsMomentMedia) -> bool:
        changed = await self._db.enqueue_rowcount(
            "INSERT OR IGNORE INTO gfs_moment_media(blob_id, author_user_id,"
            " size, expires_at) VALUES(?,?,?,?)",
            (media.blob_id, media.author_user_id, media.size, media.expires_at),
        )
        return changed > 0

    async def get(self, blob_id: str) -> GfsMomentMedia | None:
        row = await self._db.fetchone(
            "SELECT blob_id, author_user_id, size, expires_at, created_at"
            " FROM gfs_moment_media WHERE blob_id=?",
            (blob_id,),
        )
        if row is None:
            return None
        return GfsMomentMedia(
            blob_id=row["blob_id"],
            author_user_id=row["author_user_id"],
            size=int(row["size"]),
            expires_at=int(row["expires_at"]),
            created_at=int(row["created_at"]),
        )

    async def author_usage(self, author_user_id: str, *, since: int) -> tuple[int, int]:
        """``(live bytes, blobs uploaded since *since*)`` of one author."""
        row = await self._db.fetchone(
            "SELECT COALESCE(SUM(size), 0) AS live,"
            " COALESCE(SUM(CASE WHEN created_at >= ? THEN 1 ELSE 0 END), 0) AS recent"
            " FROM gfs_moment_media WHERE author_user_id=?",
            (since, author_user_id),
        )
        if row is None:  # pragma: no cover - an aggregate always has a row
            return 0, 0
        return int(row["live"]), int(row["recent"])

    async def delete(self, blob_id: str, *, author_user_id: str) -> int:
        return await self._db.enqueue_rowcount(
            "DELETE FROM gfs_moment_media WHERE blob_id=? AND author_user_id=?",
            (blob_id, author_user_id),
        )

    async def expired(self, now: int, *, limit: int) -> list[str]:
        rows = await self._db.fetchall(
            "SELECT blob_id FROM gfs_moment_media WHERE expires_at <= ?"
            " ORDER BY expires_at LIMIT ?",
            (now, limit),
        )
        return [str(r["blob_id"]) for r in rows]

    async def delete_ids(self, blob_ids: list[str]) -> int:
        if not blob_ids:
            return 0
        marks = ",".join("?" for _ in blob_ids)
        return await self._db.enqueue_rowcount(
            f"DELETE FROM gfs_moment_media WHERE blob_id IN ({marks})",
            tuple(blob_ids),
        )

    async def ids_for_author(self, author_user_id: str) -> list[str]:
        rows = await self._db.fetchall(
            "SELECT blob_id FROM gfs_moment_media WHERE author_user_id=?",
            (author_user_id,),
        )
        return [str(r["blob_id"]) for r in rows]


# ─── Space media cache (GFS 0025) ──────────────────────────────────────


@runtime_checkable
class AbstractGfsSpaceMediaRepo(Protocol):
    """The space media cache's metadata (GFS 0025): one row per blob, each
    in exactly one scope (its address is bound to it)."""

    async def add_blob(self, media: GfsSpaceMedia) -> bool: ...
    async def get_blob(self, blob_id: str) -> GfsSpaceMedia | None: ...
    async def get_servable(self, blob_id: str, *, now: int) -> GfsSpaceMedia | None: ...
    async def known_blob_ids(self, blob_ids: list[str]) -> set[str]: ...
    async def delete_blobs(self, blob_ids: list[str]) -> list[str]: ...
    async def delete_scope_blob(
        self, blob_id: str, *, scope_kind: str, scope_id: str
    ) -> bool: ...
    async def totals(self) -> tuple[int, int]: ...
    async def scope_bytes(self, scope_kind: str, scope_id: str) -> int: ...
    async def largest_scopes(self, *, limit: int) -> list[tuple[str, str, int]]: ...
    async def owner_bytes(self, owner_kind: str, owner_id: str) -> int: ...
    async def largest_owners(self, *, limit: int) -> list[tuple[str, str, int]]: ...
    async def owner_lru(
        self, owner_kind: str, owner_id: str, *, limit: int
    ) -> list[GfsSpaceMedia]: ...
    async def scope_lru(
        self, scope_kind: str, scope_id: str, *, limit: int
    ) -> list[GfsSpaceMedia]: ...
    async def expired(self, now: int, *, limit: int) -> list[GfsSpaceMedia]: ...
    async def touch(self, blob_id: str, *, now: int, min_interval: int) -> bool: ...
    async def reserve_upload(
        self, scope_kind: str, scope_id: str, *, bucket: int, cap: int
    ) -> bool: ...
    async def refund_upload(
        self, scope_kind: str, scope_id: str, *, bucket: int
    ) -> None: ...
    async def upload_counts(
        self, scope_kind: str, scope_id: str, *, bucket: int
    ) -> tuple[int, int]: ...
    async def prune_upload_counts(self, *, before_bucket: int) -> int: ...
    async def reserve_ip_bytes(
        self, ip_key: str, *, bucket: int, size: int, cap: int
    ) -> bool: ...
    async def refund_ip_bytes(self, ip_key: str, *, bucket: int, size: int) -> None: ...
    async def ip_bytes(self, ip_key: str, *, bucket: int) -> tuple[int, int]: ...
    async def prune_ip_bytes(self, *, before_bucket: int) -> int: ...
    async def acquire_sweep_lease(self, holder: str, *, now: int, ttl: int) -> bool: ...
    async def sweep_cursor(self) -> str: ...
    async def set_sweep_cursor(self, cursor: str) -> None: ...


@runtime_checkable
class AbstractGfsSpaceMediaDemandRepo(Protocol):
    """Demand for space blobs that left the cache (GFS 0026, v_83): one row
    per (blob, scope) — when the cache stored it, requests in a window, and
    the cluster-wide re-upload claim."""

    async def note_dropped(self, blobs: list[GfsSpaceMedia], *, now: int) -> None: ...
    async def note_request(
        self, blob_id: str, scope_kind: str, scope_id: str, *, now: int, window_s: int
    ) -> GfsSpaceMediaDemand: ...
    async def claim(
        self, blob_id: str, scope_kind: str, scope_id: str, *, now: int, hold_s: int
    ) -> bool: ...
    async def release_claim(
        self, blob_id: str, scope_kind: str, scope_id: str, *, until: int
    ) -> None: ...
    async def claim_live(
        self, blob_id: str, scope_kind: str, scope_id: str, *, now: int
    ) -> bool: ...
    async def prune(self, *, before: int) -> int: ...


class SqliteGfsSpaceMediaDemandRepo:
    """Space media demand (GFS 0026) in the shared database, so every node
    of a cluster counts the same requests and one claim holds cluster-wide."""

    def __init__(self, db: AsyncDatabase) -> None:
        self._db = db

    async def note_dropped(self, blobs: list[GfsSpaceMedia], *, now: int) -> None:
        """Remember when the cache stored each blob that is leaving it (its
        TTL ran out, or it was evicted) — so a later request knows its age."""
        for media in blobs:
            await self._db.enqueue(
                "INSERT INTO gfs_space_media_demand(blob_id, scope_kind, scope_id,"
                " stored_at, touched_at) VALUES(?,?,?,?,?)"
                " ON CONFLICT(blob_id, scope_kind, scope_id) DO UPDATE SET"
                " stored_at = excluded.stored_at, touched_at = excluded.touched_at",
                (
                    media.blob_id,
                    media.scope_kind,
                    media.scope_id,
                    media.created_at,
                    now,
                ),
            )

    async def note_request(
        self, blob_id: str, scope_kind: str, scope_id: str, *, now: int, window_s: int
    ) -> GfsSpaceMediaDemand:
        """Count one request for the blob in its window (a new window once
        the last is *window_s* old) and return the row."""
        await self._db.enqueue(
            "INSERT INTO gfs_space_media_demand(blob_id, scope_kind, scope_id,"
            " window_start, requests, touched_at) VALUES(?,?,?,?,1,?)"
            " ON CONFLICT(blob_id, scope_kind, scope_id) DO UPDATE SET"
            " requests = CASE WHEN window_start <= excluded.window_start - ?"
            "  THEN 1 ELSE requests + 1 END,"
            " window_start = CASE WHEN window_start <= excluded.window_start - ?"
            "  THEN excluded.window_start ELSE window_start END,"
            " touched_at = excluded.touched_at",
            (blob_id, scope_kind, scope_id, now, now, window_s, window_s),
        )
        row = await self._db.fetchone(
            "SELECT stored_at, requests FROM gfs_space_media_demand"
            " WHERE blob_id=? AND scope_kind=? AND scope_id=?",
            (blob_id, scope_kind, scope_id),
        )
        return GfsSpaceMediaDemand(
            blob_id=blob_id,
            scope_kind=scope_kind,
            scope_id=scope_id,
            stored_at=(
                int(row["stored_at"])
                if row is not None and row["stored_at"] is not None
                else None
            ),
            requests=int(row["requests"]) if row is not None else 1,
        )

    async def claim(
        self, blob_id: str, scope_kind: str, scope_id: str, *, now: int, hold_s: int
    ) -> bool:
        """Take the blob's re-upload for *hold_s* seconds unless another node
        holds it — one conditional update on the single writer."""
        changed = await self._db.enqueue_rowcount(
            "UPDATE gfs_space_media_demand SET claimed_until = ?, touched_at = ?"
            " WHERE blob_id=? AND scope_kind=? AND scope_id=? AND claimed_until <= ?",
            (now + hold_s, now, blob_id, scope_kind, scope_id, now),
        )
        return changed > 0

    async def release_claim(
        self, blob_id: str, scope_kind: str, scope_id: str, *, until: int
    ) -> None:
        """Give back the re-upload claim taken until *until* (the session
        asked nobody usable — only unusable hints, or a quota). Only that
        claim: a later one another node took is never wiped."""
        await self._db.enqueue(
            "UPDATE gfs_space_media_demand SET claimed_until = 0"
            " WHERE blob_id=? AND scope_kind=? AND scope_id=? AND claimed_until=?",
            (blob_id, scope_kind, scope_id, until),
        )

    async def claim_live(
        self, blob_id: str, scope_kind: str, scope_id: str, *, now: int
    ) -> bool:
        """Whether a node still holds the blob's re-upload claim."""
        row = await self._db.fetchone(
            "SELECT claimed_until FROM gfs_space_media_demand"
            " WHERE blob_id=? AND scope_kind=? AND scope_id=?",
            (blob_id, scope_kind, scope_id),
        )
        return row is not None and int(row["claimed_until"]) > now

    async def prune(self, *, before: int) -> int:
        return await self._db.enqueue_rowcount(
            "DELETE FROM gfs_space_media_demand WHERE touched_at < ?", (before,)
        )


_SPACE_MEDIA_COLS = (
    "blob_id, scope_kind, scope_id, size, created_at, expires_at, last_fetched_at,"
    " owner_kind, owner_id"
)


class SqliteGfsSpaceMediaRepo:
    """Space media cache metadata (GFS 0025) — blobs (each in one scope),
    per-scope hourly upload counts, per-address hourly bytes and
    trigger-kept totals. The bytes are files."""

    def __init__(self, db: AsyncDatabase) -> None:
        self._db = db

    # ── Blobs ────────────────────────────────────────────────────────────

    async def add_blob(self, media: GfsSpaceMedia) -> bool:
        """Insert; ``False`` when the blob is already held (another node or
        a retry of the same scope took it first)."""
        changed = await self._db.enqueue_rowcount(
            f"INSERT OR IGNORE INTO gfs_space_media({_SPACE_MEDIA_COLS})"
            " VALUES(?,?,?,?,?,?,?,?,?)",
            (
                media.blob_id,
                media.scope_kind,
                media.scope_id,
                media.size,
                media.created_at,
                media.expires_at,
                media.last_fetched_at,
                media.owner_kind,
                media.owner_id,
            ),
        )
        return changed > 0

    async def get_blob(self, blob_id: str) -> GfsSpaceMedia | None:
        row = await self._db.fetchone(
            f"SELECT {_SPACE_MEDIA_COLS} FROM gfs_space_media WHERE blob_id=?",
            (blob_id,),
        )
        return _space_media(row) if row is not None else None

    async def get_servable(self, blob_id: str, *, now: int) -> GfsSpaceMedia | None:
        """The blob while it may be served: not expired. A channel that is
        gone keeps its blobs for their short TTL."""
        row = await self._db.fetchone(
            f"SELECT {_SPACE_MEDIA_COLS} FROM gfs_space_media m"
            " WHERE m.blob_id=? AND m.expires_at > ?",
            (blob_id, now),
        )
        return _space_media(row) if row is not None else None

    async def known_blob_ids(self, blob_ids: list[str]) -> set[str]:
        if not blob_ids:
            return set()
        marks = ",".join("?" for _ in blob_ids)
        rows = await self._db.fetchall(
            f"SELECT blob_id FROM gfs_space_media WHERE blob_id IN ({marks})",
            tuple(blob_ids),
        )
        return {str(r["blob_id"]) for r in rows}

    async def delete_blobs(self, blob_ids: list[str]) -> list[str]:
        """Drop these rows; returns the ids whose row went (the caller
        removes their files, and only theirs)."""
        if not blob_ids:
            return []
        held = await self.known_blob_ids(blob_ids)
        if not held:
            return []
        marks = ",".join("?" for _ in held)
        await self._db.enqueue(
            f"DELETE FROM gfs_space_media WHERE blob_id IN ({marks})", tuple(held)
        )
        gone = held - await self.known_blob_ids(list(held))
        return [b for b in blob_ids if b in gone]

    async def delete_scope_blob(
        self, blob_id: str, *, scope_kind: str, scope_id: str
    ) -> bool:
        """The scope's seed holder's delete — only a blob of that scope."""
        return (
            await self._db.enqueue_rowcount(
                "DELETE FROM gfs_space_media WHERE blob_id=? AND scope_kind=?"
                " AND scope_id=?",
                (blob_id, scope_kind, scope_id),
            )
            > 0
        )

    async def totals(self) -> tuple[int, int]:
        """``(blobs, bytes)`` held — kept by triggers, one row; expired blobs
        count until the sweep drops them (their files are still on disk)."""
        row = await self._db.fetchone(
            "SELECT blobs, bytes FROM gfs_space_media_totals WHERE id=1"
        )
        if row is None:  # pragma: no cover - the migration seeds the row
            return 0, 0
        return int(row["blobs"]), int(row["bytes"])

    async def scope_bytes(self, scope_kind: str, scope_id: str) -> int:
        """Bytes the scope holds — the trigger-kept row, a primary-key read."""
        row = await self._db.fetchone(
            "SELECT bytes FROM gfs_space_media_scope_bytes"
            " WHERE scope_kind=? AND scope_id=?",
            (scope_kind, scope_id),
        )
        return int(row["bytes"]) if row is not None else 0

    async def largest_scopes(self, *, limit: int) -> list[tuple[str, str, int]]:
        """``(scope_kind, scope_id, bytes)`` of the scopes holding the most —
        an index read of the trigger-kept per-scope totals."""
        rows = await self._db.fetchall(
            "SELECT scope_kind, scope_id, bytes FROM gfs_space_media_scope_bytes"
            " ORDER BY bytes DESC LIMIT ?",
            (limit,),
        )
        return [
            (str(r["scope_kind"]), str(r["scope_id"]), int(r["bytes"])) for r in rows
        ]

    async def owner_bytes(self, owner_kind: str, owner_id: str) -> int:
        """Bytes the fairness owner holds across its blobs (trigger-kept)."""
        row = await self._db.fetchone(
            "SELECT bytes FROM gfs_space_media_owner_bytes"
            " WHERE owner_kind=? AND owner_id=?",
            (owner_kind, owner_id),
        )
        return int(row["bytes"]) if row is not None else 0

    async def largest_owners(self, *, limit: int) -> list[tuple[str, str, int]]:
        """``(owner_kind, owner_id, bytes)`` of the owners holding the most."""
        rows = await self._db.fetchall(
            "SELECT owner_kind, owner_id, bytes FROM gfs_space_media_owner_bytes"
            " ORDER BY bytes DESC LIMIT ?",
            (limit,),
        )
        return [
            (str(r["owner_kind"]), str(r["owner_id"]), int(r["bytes"])) for r in rows
        ]

    async def owner_lru(
        self, owner_kind: str, owner_id: str, *, limit: int
    ) -> list[GfsSpaceMedia]:
        """One owner's blobs (all its scopes), least recently fetched first,
        then oldest."""
        rows = await self._db.fetchall(
            f"SELECT {_SPACE_MEDIA_COLS} FROM gfs_space_media"
            " WHERE owner_kind=? AND owner_id=?"
            " ORDER BY last_fetched_at, created_at LIMIT ?",
            (owner_kind, owner_id, limit),
        )
        return [_space_media(r) for r in rows]

    async def scope_lru(
        self, scope_kind: str, scope_id: str, *, limit: int
    ) -> list[GfsSpaceMedia]:
        """One scope's blobs, least recently fetched first, then oldest."""
        rows = await self._db.fetchall(
            f"SELECT {_SPACE_MEDIA_COLS} FROM gfs_space_media"
            " WHERE scope_kind=? AND scope_id=?"
            " ORDER BY last_fetched_at, created_at LIMIT ?",
            (scope_kind, scope_id, limit),
        )
        return [_space_media(r) for r in rows]

    async def expired(self, now: int, *, limit: int) -> list[GfsSpaceMedia]:
        rows = await self._db.fetchall(
            f"SELECT {_SPACE_MEDIA_COLS} FROM gfs_space_media WHERE expires_at <= ?"
            " ORDER BY expires_at LIMIT ?",
            (now, limit),
        )
        return [_space_media(r) for r in rows]

    async def touch(self, blob_id: str, *, now: int, min_interval: int) -> bool:
        """Mark a fetch — only when the last mark is *min_interval* old, so a
        popular blob costs one write an hour, not one per fetch."""
        changed = await self._db.enqueue_rowcount(
            "UPDATE gfs_space_media SET last_fetched_at=?"
            " WHERE blob_id=? AND last_fetched_at <= ?",
            (now, blob_id, now - min_interval),
        )
        return changed > 0

    # ── Upload counts (the rate limit's own record) ─────────────────────

    async def reserve_upload(
        self, scope_kind: str, scope_id: str, *, bucket: int, cap: int
    ) -> bool:
        """Take one upload slot of *bucket* while its count is under *cap* —
        one upsert-then-check statement on the single writer, so concurrent
        uploads (on any node) can't all pass a read-then-write check."""
        if cap < 1:
            return False
        changed = await self._db.enqueue_rowcount(
            "INSERT INTO gfs_space_media_uploads(scope_kind, scope_id, hour_bucket,"
            " count) VALUES(?,?,?,1)"
            " ON CONFLICT(scope_kind, scope_id, hour_bucket)"
            " DO UPDATE SET count = count + 1 WHERE count < ?",
            (scope_kind, scope_id, bucket, cap),
        )
        return changed > 0

    async def refund_upload(
        self, scope_kind: str, scope_id: str, *, bucket: int
    ) -> None:
        """Give back a slot an upload took but did not use."""
        await self._db.enqueue(
            "UPDATE gfs_space_media_uploads SET count = count - 1"
            " WHERE scope_kind=? AND scope_id=? AND hour_bucket=? AND count > 0",
            (scope_kind, scope_id, bucket),
        )

    async def upload_counts(
        self, scope_kind: str, scope_id: str, *, bucket: int
    ) -> tuple[int, int]:
        """``(uploads in hour bucket, uploads in the one before)``."""
        rows = await self._db.fetchall(
            "SELECT hour_bucket, count FROM gfs_space_media_uploads"
            " WHERE scope_kind=? AND scope_id=? AND hour_bucket IN (?, ?)",
            (scope_kind, scope_id, bucket, bucket - 1),
        )
        by = {int(r["hour_bucket"]): int(r["count"]) for r in rows}
        return by.get(bucket, 0), by.get(bucket - 1, 0)

    async def prune_upload_counts(self, *, before_bucket: int) -> int:
        return await self._db.enqueue_rowcount(
            "DELETE FROM gfs_space_media_uploads WHERE hour_bucket < ?",
            (before_bucket,),
        )

    # ── Per-address byte budget ──────────────────────────────────────────

    async def reserve_ip_bytes(
        self, ip_key: str, *, bucket: int, size: int, cap: int
    ) -> bool:
        """Add *size* bytes to the address's *bucket* while it stays within
        *cap* — one upsert-then-check statement on the single writer, so
        concurrent uploads (on any node) can't all pass."""
        if size > cap:
            return False
        changed = await self._db.enqueue_rowcount(
            "INSERT INTO gfs_space_media_ip_bytes(ip_key, hour_bucket, bytes)"
            " VALUES(?,?,?) ON CONFLICT(ip_key, hour_bucket)"
            " DO UPDATE SET bytes = bytes + excluded.bytes"
            " WHERE bytes + excluded.bytes <= ?",
            (ip_key, bucket, size, cap),
        )
        return changed > 0

    async def refund_ip_bytes(self, ip_key: str, *, bucket: int, size: int) -> None:
        await self._db.enqueue(
            "UPDATE gfs_space_media_ip_bytes SET bytes = MAX(0, bytes - ?)"
            " WHERE ip_key=? AND hour_bucket=?",
            (size, ip_key, bucket),
        )

    async def ip_bytes(self, ip_key: str, *, bucket: int) -> tuple[int, int]:
        """``(bytes in hour bucket, bytes in the one before)``."""
        rows = await self._db.fetchall(
            "SELECT hour_bucket, bytes FROM gfs_space_media_ip_bytes"
            " WHERE ip_key=? AND hour_bucket IN (?, ?)",
            (ip_key, bucket, bucket - 1),
        )
        by = {int(r["hour_bucket"]): int(r["bytes"]) for r in rows}
        return by.get(bucket, 0), by.get(bucket - 1, 0)

    async def prune_ip_bytes(self, *, before_bucket: int) -> int:
        return await self._db.enqueue_rowcount(
            "DELETE FROM gfs_space_media_ip_bytes WHERE hour_bucket < ?",
            (before_bucket,),
        )

    # ── Orphan sweep lease + cursor ──────────────────────────────────────

    async def acquire_sweep_lease(self, holder: str, *, now: int, ttl: int) -> bool:
        """Take (or renew) the orphan sweep for *ttl* seconds unless another
        node holds a live lease."""
        changed = await self._db.enqueue_rowcount(
            "UPDATE gfs_space_media_sweep SET holder=?, lease_until=?"
            " WHERE id=1 AND (lease_until <= ? OR holder = ?)",
            (holder, now + ttl, now, holder),
        )
        return changed > 0

    async def sweep_cursor(self) -> str:
        row = await self._db.fetchone(
            "SELECT cursor FROM gfs_space_media_sweep WHERE id=1"
        )
        return str(row["cursor"]) if row is not None else ""

    async def set_sweep_cursor(self, cursor: str) -> None:
        await self._db.enqueue(
            "UPDATE gfs_space_media_sweep SET cursor=? WHERE id=1", (cursor,)
        )


def _space_media(row) -> GfsSpaceMedia:
    return GfsSpaceMedia(
        blob_id=row["blob_id"],
        size=int(row["size"]),
        created_at=int(row["created_at"]),
        expires_at=int(row["expires_at"]),
        last_fetched_at=int(row["last_fetched_at"]),
        scope_kind=str(row["scope_kind"]),
        scope_id=str(row["scope_id"]),
        owner_kind=str(row["owner_kind"]),
        owner_id=str(row["owner_id"]),
    )


@runtime_checkable
class AbstractGfsMomentDeleteLogRepo(Protocol):
    async def add(
        self, *, author_user_id: str, moment_id: str, cert: str, now: int
    ) -> bool: ...
    async def count_for_author(self, author_user_id: str, *, since: int) -> int: ...
    async def open_cursors(
        self, instance_id: str, *, now: int, ttl_s: int, seen_slack_s: int
    ) -> None: ...
    async def pending(
        self, instance_id: str, *, now: int, ttl_s: int, per_author: int, limit: int
    ) -> list[GfsPendingDeleteCert]: ...
    async def advance_cursor(
        self,
        instance_id: str,
        author_user_id: str,
        *,
        created_at: int,
        moment_id: str,
        now: int,
    ) -> None: ...
    async def close_cursor(self, instance_id: str, author_user_id: str) -> None: ...
    async def close_drained_cursors(
        self, instance_id: str, *, now: int, ttl_s: int
    ) -> None: ...
    async def prune(self, *, older_than: int) -> int: ...
    async def prune_cursors(self, *, older_than: int) -> int: ...


#: SQL fragment: the certificate row ``l`` is of an author a user of the
#: household (the next ``?`` parameter) followed before it was written.
_FOLLOWED_BY_HOUSEHOLD = (
    "EXISTS (SELECT 1 FROM gfs_moment_follows f"
    " WHERE f.follower_instance_id = ?"
    " AND f.followed_user_id = l.author_user_id"
    " AND f.created_at <= l.created_at)"
)

#: SQL fragment: the certificate row ``l`` lies past cursor ``c``.
_PAST_CURSOR = (
    "(l.created_at > c.after_created_at OR (l.created_at = c.after_created_at"
    " AND l.moment_id > c.after_moment_id))"
)


class SqliteGfsMomentDeleteLogRepo:
    """Signed delete certificates of public moments (v_66), one row per
    (author, moment), kept 30 days — what a follower household that was
    offline when a delete went out is handed when it reconnects."""

    def __init__(self, db: AsyncDatabase) -> None:
        self._db = db

    async def add(
        self, *, author_user_id: str, moment_id: str, cert: str, now: int
    ) -> bool:
        """Keep one certificate. ``False`` when that moment's delete is
        already kept (a replay: nothing changes, its 30 days don't restart)."""
        changed = await self._db.enqueue_rowcount(
            "INSERT OR IGNORE INTO gfs_moment_delete_log(author_user_id,"
            " moment_id, cert, created_at) VALUES(?,?,?,?)",
            (author_user_id, moment_id, cert, now),
        )
        return changed > 0

    async def count_for_author(self, author_user_id: str, *, since: int) -> int:
        """Certificates of one author kept since *since* (the live ones)."""
        row = await self._db.fetchone(
            "SELECT COUNT(*) AS c FROM gfs_moment_delete_log"
            " WHERE author_user_id=? AND created_at >= ?",
            (author_user_id, since),
        )
        return int(row["c"]) if row is not None else 0

    async def open_cursors(
        self, instance_id: str, *, now: int, ttl_s: int, seen_slack_s: int
    ) -> None:
        """Open a delivery cursor for every followed author with certificates
        *instance_id* may have missed and no cursor yet: written within the
        last *ttl_s*, after that follow began, and since the household was
        last marked seen (``relay_seen_at``, refreshed hourly while its socket
        is open) minus *seen_slack_s* — the whole *ttl_s* for a household
        never seen. The cursor starts just before the oldest of them. An
        author with a cursor keeps it: whatever it still owes is older than
        the seen mark and must not be skipped (adversarial review F1)."""
        await self._db.enqueue(
            "INSERT OR IGNORE INTO gfs_moment_delete_cursor(instance_id,"
            " author_user_id, after_created_at, after_moment_id, updated_at)"
            " SELECT ?, l.author_user_id, MIN(l.created_at) - 1, '', ?"
            " FROM gfs_moment_delete_log l"
            " WHERE l.created_at >= ?"
            " AND l.created_at >= COALESCE((SELECT ci.relay_seen_at - ?"
            "   FROM client_instances ci WHERE ci.instance_id = ?), 0)"
            f" AND {_FOLLOWED_BY_HOUSEHOLD}"
            " GROUP BY l.author_user_id",
            (instance_id, now, now - ttl_s, seen_slack_s, instance_id, instance_id),
        )

    async def pending(
        self, instance_id: str, *, now: int, ttl_s: int, per_author: int, limit: int
    ) -> list[GfsPendingDeleteCert]:
        """The certificates still owed to *instance_id* past each author's
        cursor — at most *per_author* of one author, at most *limit* in all,
        dealt round-robin: every author's oldest owed one first (the newest
        of those first — a certificate written weeks ago is about a moment
        that has nearly run out anyway), then every author's second, and so
        on. One author's flood never crowds out another's delete."""
        rows = await self._db.fetchall(
            "WITH owed AS ("
            " SELECT l.author_user_id, l.moment_id, l.created_at, l.cert,"
            "  ROW_NUMBER() OVER (PARTITION BY l.author_user_id"
            "   ORDER BY l.created_at, l.moment_id) AS rank,"
            "  COUNT(*) OVER (PARTITION BY l.author_user_id) AS author_left"
            " FROM gfs_moment_delete_log l"
            " JOIN gfs_moment_delete_cursor c ON c.instance_id = ?"
            "  AND c.author_user_id = l.author_user_id"
            " WHERE l.created_at >= ?"
            f" AND {_PAST_CURSOR}"
            f" AND {_FOLLOWED_BY_HOUSEHOLD}"
            ") SELECT * FROM owed WHERE rank <= ?"
            " ORDER BY rank, created_at DESC, author_user_id, moment_id LIMIT ?",
            (instance_id, now - ttl_s, instance_id, per_author, limit),
        )
        return [
            GfsPendingDeleteCert(
                author_user_id=str(r["author_user_id"]),
                moment_id=str(r["moment_id"]),
                created_at=int(r["created_at"]),
                cert=str(r["cert"]),
                rank=int(r["rank"]),
                author_left=int(r["author_left"]),
            )
            for r in rows
        ]

    async def advance_cursor(
        self,
        instance_id: str,
        author_user_id: str,
        *,
        created_at: int,
        moment_id: str,
        now: int,
    ) -> None:
        """Move the cursor past a delivered certificate."""
        await self._db.enqueue(
            "UPDATE gfs_moment_delete_cursor SET after_created_at=?,"
            " after_moment_id=?, updated_at=? WHERE instance_id=?"
            " AND author_user_id=?",
            (created_at, moment_id, now, instance_id, author_user_id),
        )

    async def close_cursor(self, instance_id: str, author_user_id: str) -> None:
        """Drop the cursor of an author whose backlog was delivered."""
        await self._db.enqueue(
            "DELETE FROM gfs_moment_delete_cursor WHERE instance_id=?"
            " AND author_user_id=?",
            (instance_id, author_user_id),
        )

    async def close_drained_cursors(
        self, instance_id: str, *, now: int, ttl_s: int
    ) -> None:
        """Drop *instance_id*'s cursors with nothing left past them (the
        certificates aged out, or the follow ended)."""
        await self._db.enqueue(
            "DELETE FROM gfs_moment_delete_cursor AS c WHERE c.instance_id=?"
            " AND NOT EXISTS (SELECT 1 FROM gfs_moment_delete_log l"
            "  WHERE l.author_user_id = c.author_user_id AND l.created_at >= ?"
            f"  AND {_PAST_CURSOR} AND {_FOLLOWED_BY_HOUSEHOLD})",
            (instance_id, now - ttl_s, instance_id),
        )

    async def prune(self, *, older_than: int) -> int:
        """Drop certificates written before *older_than*."""
        return await self._db.enqueue_rowcount(
            "DELETE FROM gfs_moment_delete_log WHERE created_at < ?",
            (older_than,),
        )

    async def prune_cursors(self, *, older_than: int) -> int:
        """Drop delivery cursors not moved since *older_than* — every
        certificate they point past is gone by then, and a household back
        after that long is owed its whole window again anyway."""
        return await self._db.enqueue_rowcount(
            "DELETE FROM gfs_moment_delete_cursor WHERE updated_at < ?",
            (older_than,),
        )


@runtime_checkable
class AbstractGfsMomentKeyMailboxRepo(Protocol):
    async def put(self, mail: GfsMomentKeyMail) -> bool: ...
    async def get(
        self, author_user_id: str, follower_instance_id: str
    ) -> GfsMomentKeyMail | None: ...
    async def undelivered_for(
        self, follower_instance_id: str, *, limit: int
    ) -> list[GfsMomentKeyMail]: ...
    async def mark_delivered(
        self, author_user_id: str, follower_instance_id: str, key_gen: int
    ) -> None: ...
    async def mark_undelivered(
        self, author_user_id: str, follower_instance_id: str, key_gen: int
    ) -> None: ...
    async def delete(self, author_user_id: str, follower_instance_id: str) -> int: ...


class SqliteGfsMomentKeyMailboxRepo:
    """At most the LATEST sealed key per (author, follower household)."""

    def __init__(self, db: AsyncDatabase) -> None:
        self._db = db

    async def put(self, mail: GfsMomentKeyMail) -> bool:
        """Keep *mail* unless the stored key is newer; ``True`` when kept.

        Never moves a household's key back: the update applies only when
        *mail*'s ``(key_gen, key_step)`` is at least the stored one's, in
        the one statement (no read-then-write race). An author household
        only ever seals its current key, so an older one is a re-post of a
        captured signed body — by anything that terminates TLS in front of
        this server (a CDN, a proxy), which is not this server."""
        changed = await self._db.enqueue_rowcount(
            "INSERT INTO gfs_moment_key_mailbox(author_user_id,"
            " follower_instance_id, key_gen, key_step, delivery, delivered,"
            " updated_at) VALUES(?,?,?,?,?,?,strftime('%s','now')) "
            "ON CONFLICT(author_user_id, follower_instance_id) DO UPDATE SET "
            "key_gen=excluded.key_gen, key_step=excluded.key_step, "
            "delivery=excluded.delivery, delivered=excluded.delivered, "
            "updated_at=excluded.updated_at "
            "WHERE excluded.key_gen > gfs_moment_key_mailbox.key_gen "
            "OR (excluded.key_gen = gfs_moment_key_mailbox.key_gen "
            "AND excluded.key_step >= gfs_moment_key_mailbox.key_step)",
            (
                mail.author_user_id,
                mail.follower_instance_id,
                mail.key_gen,
                mail.key_step,
                mail.delivery,
                int(mail.delivered),
            ),
        )
        return changed > 0

    async def get(
        self, author_user_id: str, follower_instance_id: str
    ) -> GfsMomentKeyMail | None:
        row = await self._db.fetchone(
            "SELECT * FROM gfs_moment_key_mailbox "
            "WHERE author_user_id=? AND follower_instance_id=?",
            (author_user_id, follower_instance_id),
        )
        return _row_to_mail(_dict(row))

    async def undelivered_for(
        self, follower_instance_id: str, *, limit: int
    ) -> list[GfsMomentKeyMail]:
        rows = await self._db.fetchall(
            "SELECT * FROM gfs_moment_key_mailbox "
            "WHERE follower_instance_id=? AND delivered=0 "
            "ORDER BY updated_at LIMIT ?",
            (follower_instance_id, limit),
        )
        out = [_row_to_mail(_dict(r)) for r in rows]
        return [m for m in out if m is not None]

    async def mark_delivered(
        self, author_user_id: str, follower_instance_id: str, key_gen: int
    ) -> None:
        await self._db.enqueue(
            "UPDATE gfs_moment_key_mailbox SET delivered=1 "
            "WHERE author_user_id=? AND follower_instance_id=? AND key_gen=?",
            (author_user_id, follower_instance_id, key_gen),
        )

    async def mark_undelivered(
        self, author_user_id: str, follower_instance_id: str, key_gen: int
    ) -> None:
        """Hand the kept key of generation *key_gen* (and only that one — a
        newer key that landed meanwhile stays as it is) to whichever node
        next pushes this household's undelivered keys."""
        await self._db.enqueue(
            "UPDATE gfs_moment_key_mailbox SET delivered=0 "
            "WHERE author_user_id=? AND follower_instance_id=? AND key_gen=?",
            (author_user_id, follower_instance_id, key_gen),
        )

    async def delete(self, author_user_id: str, follower_instance_id: str) -> int:
        return await self._db.enqueue_rowcount(
            "DELETE FROM gfs_moment_key_mailbox "
            "WHERE author_user_id=? AND follower_instance_id=?",
            (author_user_id, follower_instance_id),
        )


def _row_to_mail(row: dict | None) -> GfsMomentKeyMail | None:
    if row is None:
        return None
    return GfsMomentKeyMail(
        author_user_id=row["author_user_id"],
        follower_instance_id=row["follower_instance_id"],
        key_gen=int(row["key_gen"]),
        key_step=int(row["key_step"]),
        delivery=row["delivery"],
        delivered=bool(row["delivered"]),
    )


# ─── Public-directory avatar mirror (§Momentum-public) ───────────────────


@runtime_checkable
class AbstractGfsUserPictureRepo(Protocol):
    async def upsert(self, picture: GfsUserPicture) -> None: ...
    async def get(self, user_id: str) -> GfsUserPicture | None: ...


class SqliteGfsUserPictureRepo:
    def __init__(self, db: AsyncDatabase) -> None:
        self._db = db

    async def upsert(self, picture: GfsUserPicture) -> None:
        await self._db.enqueue(
            "INSERT INTO gfs_user_pictures(user_id, bytes, mime, digest, updated_at) "
            "VALUES(?,?,?,?,?) "
            "ON CONFLICT(user_id) DO UPDATE SET "
            "bytes=excluded.bytes, mime=excluded.mime, "
            "digest=excluded.digest, updated_at=excluded.updated_at",
            (
                picture.user_id,
                picture.bytes_,
                picture.mime,
                picture.digest,
                picture.updated_at,
            ),
        )

    async def get(self, user_id: str) -> GfsUserPicture | None:
        row = await self._db.fetchone(
            "SELECT user_id, bytes, mime, digest, updated_at "
            "FROM gfs_user_pictures WHERE user_id=?",
            (user_id,),
        )
        d = _dict(row)
        if d is None:
            return None
        return GfsUserPicture(
            user_id=d["user_id"],
            bytes_=bytes(d["bytes"]),
            mime=d["mime"],
            digest=d["digest"],
            updated_at=int(d["updated_at"]),
        )


# ─── Envelope relay queue ────────────────────────────────────────────────

#: ``pool`` of a queued frame (GFS migration 0029): households vs mailboxes.
POOL_HOUSEHOLD: str = "household"
POOL_MAILBOX: str = "mailbox"
#: Every recipient's RESERVE: one holding fewer than this many queued
#: envelopes AND fewer than this many bytes is admitted even when its pool
#: is past its total — up to the pool's ceiling — so a flood of other ids
#: can never block a recipient's first envelopes.
QUEUE_RESERVE_ROWS: int = 20
QUEUE_RESERVE_BYTES: int = 64 * 1024
#: What one REFERENCE row of a multi-recipient frame (GFS migration 0031)
#: adds to its pool's running total ON TOP of its wrap (its
#: ``sealed_json``) — the body itself counts once. Without a row cost a tiny
#: body could park any number of reference rows under a pool that only ever
#: saw the body. MUST match the literal in the 0031 triggers
#: (``tests/global_server/test_migration_0031_envelope_bodies.py`` pins
#: both).
REF_ROW_BYTES: int = 64
#: A queued row's byte charge against its recipient's caps — the same
#: expression the 0029 / 0031 total triggers use for a plain row. A
#: reference row's ``size_bytes`` is its body's size plus its wrap's, so it
#: charges the full frame its mailbox receives.
_HELD_BYTES_SQL: str = (
    "CASE WHEN size_bytes > 0 THEN size_bytes ELSE LENGTH(sealed_json) END"
)


@runtime_checkable
class AbstractGfsEnvelopeQueueRepo(Protocol):
    """Store-and-forward queue for sealed household-to-household envelopes."""

    async def enqueue(
        self,
        to_instance: str,
        sealed_json: str,
        *,
        created_at: int,
        expires_at: int,
        max_per_recipient: int,
        max_bytes_per_recipient: int,
        frame_type: str = "envelope",
        max_total_bytes: int | None = None,
        ceiling_bytes: int | None = None,
        mailbox_pool: bool = False,
    ) -> bool: ...

    async def enqueue_multi(
        self,
        recipients: list[tuple[str, str]],
        body_json: str,
        *,
        created_at: int,
        expires_at: int,
        max_per_recipient: int,
        max_bytes_per_recipient: int,
        max_total_bytes: int,
        ceiling_bytes: int,
    ) -> list[str]: ...

    async def list_for(
        self,
        to_instance: str,
        *,
        now: int,
    ) -> list[GfsQueuedEnvelope]: ...

    async def delete(self, envelope_id: int) -> int: ...

    async def prune_expired(self, now: int) -> int: ...

    async def pool_bytes(self, queue: str, pool: str) -> int: ...

    async def recompute_pool_totals(self) -> None: ...

    async def relay_bytes(self, now: int) -> int: ...

    async def enqueue_relay(
        self,
        to_instance: str,
        frame_json: str,
        *,
        created_at: int,
        expires_at: int,
        max_per_recipient: int,
        max_bytes_per_recipient: int,
        max_total_bytes: int,
        kind_prefix: str | None = None,
        max_kind_per_recipient: int = 0,
        max_kind_row_bytes: int = 0,
    ) -> bool: ...

    async def enqueue_relay_many(
        self,
        to_instances: list[str],
        frame_json: str,
        *,
        created_at: int,
        expires_at: int,
        max_per_recipient: int,
        max_bytes_per_recipient: int,
        max_total_bytes: int,
    ) -> list[str]: ...

    async def count_for(self, to_instance: str) -> int: ...

    async def enqueue_media(
        self,
        to_instance: str,
        body: bytes,
        *,
        created_at: int,
        expires_at: int,
        max_bytes_per_recipient: int,
        max_total_bytes: int,
        mailbox_pool: bool = False,
    ) -> bool: ...

    async def next_media_for(
        self, to_instance: str, *, now: int, after_id: int = 0
    ) -> GfsQueuedMedia | None: ...

    async def delete_media(self, media_id: int) -> int: ...

    async def prune_expired_media(self, now: int) -> int: ...

    async def media_bytes_for(self, to_instance: str, *, now: int) -> int: ...


class SqliteGfsEnvelopeQueueRepo:
    """SQLite-backed :class:`AbstractGfsEnvelopeQueueRepo`.

    The GFS is blind to what it stores here: ``sealed_json`` is written and
    read back verbatim and never parsed. No sender column exists — the
    routing envelope carries none.
    """

    __slots__ = ("_db",)

    def __init__(self, db: AsyncDatabase) -> None:
        self._db = db

    async def enqueue(
        self,
        to_instance: str,
        sealed_json: str,
        *,
        created_at: int,
        expires_at: int,
        max_per_recipient: int,
        max_bytes_per_recipient: int,
        frame_type: str = "envelope",
        max_total_bytes: int | None = None,
        ceiling_bytes: int | None = None,
        mailbox_pool: bool = False,
    ) -> bool:
        """Append one envelope unless this recipient is at cap.

        With *max_total_bytes*, the envelope rows of the recipient's POOL —
        registered mailboxes (*mailbox_pool*) or households — are also held
        to that server-wide total (the running counter, ``gfs_queue_totals``):
        past it the new envelope is tail-dropped unless the recipient is
        under its reserve, admitted up to *ceiling_bytes*
        (:meth:`_pool_admits`). Nothing is ever evicted, and a row of one
        pool never touches the other.

        ``frame_type`` (migration 0014) is ``"envelope"`` or ``"relay"``; the
        two ceilings apply per frame type, so member-published relay items
        can never crowd a household's sealed envelopes out of its queue.

        Returns ``True`` when the row was written, ``False`` when it was
        **tail-dropped** — the caller answers the same uniform ``202``
        either way and logs the drop.

        Tail-drop, not evict-oldest. The relay endpoint is anonymous by
        design, so the previous "keep the newest N, delete the rest"
        eviction handed anyone who knew an instance id a delete primitive:
        ``N`` junk envelopes pushed out ``N`` legitimate queued ones, and
        neither the household nor the original senders ever learned. Under
        tail-drop a flood can only refuse itself; what was already accepted
        stays accepted.

        The count check and the insert share one transaction so two
        concurrent relays to the same offline household can't both see room
        and both write. Expired rows don't count towards either ceiling —
        they are already invisible to ``list_for`` and the TTL sweep will
        collect them, so a queue full of yesterday's blobs must not block
        today's.
        """

        def _run(conn) -> bool:
            count, total_bytes = self._held(conn, to_instance, frame_type, created_at)
            if count >= max_per_recipient:
                return False
            if total_bytes + len(sealed_json) > max_bytes_per_recipient:
                return False
            if max_total_bytes is not None and not self._pool_admits(
                conn,
                len(sealed_json),
                held_rows=count,
                held_bytes=total_bytes,
                now=created_at,
                max_total_bytes=max_total_bytes,
                ceiling_bytes=ceiling_bytes,
                mailbox_pool=mailbox_pool,
            ):
                return False
            conn.execute(
                "INSERT INTO gfs_envelope_queue("
                "to_instance, sealed_json, created_at, expires_at, frame_type,"
                " size_bytes, pool) VALUES(?,?,?,?,?,?,?)",
                (
                    to_instance,
                    sealed_json,
                    created_at,
                    expires_at,
                    frame_type,
                    len(sealed_json),
                    POOL_MAILBOX if mailbox_pool else POOL_HOUSEHOLD,
                ),
            )
            return True

        return await self._db.transact(_run)

    @staticmethod
    def _held(conn, to_instance: str, frame_type: str, now: int) -> tuple[int, int]:
        """``(rows, bytes)`` *to_instance* holds unexpired in *frame_type*.

        Summed from ``size_bytes`` (:data:`_HELD_BYTES_SQL`, the triggers'
        expression for a plain row), so a reference
        row of a multi frame (GFS migration 0031) charges its recipient the
        FULL body although it holds no copy — no cap can be bypassed by
        addressing a frame to many mailboxes at once."""
        row = conn.execute(
            f"SELECT COUNT(*), COALESCE(SUM({_HELD_BYTES_SQL}), 0) "
            "FROM gfs_envelope_queue "
            "WHERE to_instance=? AND frame_type=? AND expires_at > ?",
            (to_instance, frame_type, now),
        ).fetchone()
        return int(row[0] or 0), int(row[1] or 0)

    @staticmethod
    def _held_many(conn, recipients: list[str], now: int) -> dict[str, tuple[int, int]]:
        """:meth:`_held` of the ``envelope`` frames of every recipient in
        *recipients*, in ONE grouped query (a multi upload names up to 500).
        A recipient holding nothing is absent from the result."""
        marks = ",".join("?" * len(recipients))
        rows = conn.execute(
            f"SELECT to_instance, COUNT(*), COALESCE(SUM({_HELD_BYTES_SQL}), 0) "
            "FROM gfs_envelope_queue "
            f"WHERE to_instance IN ({marks}) AND frame_type='envelope'"
            " AND expires_at > ? GROUP BY to_instance",
            (*recipients, now),
        ).fetchall()
        return {r[0]: (int(r[1] or 0), int(r[2] or 0)) for r in rows}

    async def enqueue_multi(
        self,
        recipients: list[tuple[str, str]],
        body_json: str,
        *,
        created_at: int,
        expires_at: int,
        max_per_recipient: int,
        max_bytes_per_recipient: int,
        max_total_bytes: int,
        ceiling_bytes: int,
    ) -> list[str]:
        """Queue ONE multi-recipient frame (v_91) — *body_json* for every
        ``(mailbox, wrap_json)`` in *recipients* that has room; return the
        mailboxes admitted, in order (a repeated mailbox keeps its first wrap).

        One transaction. The body is stored once (``gfs_envelope_bodies``,
        GFS migration 0031) — and only when at least one recipient is
        admitted — and each admitted recipient gets a reference row
        (``sealed_json`` = ITS wrap, ``size_bytes`` = body + wrap,
        ``body_id``) in the mailbox pool. Per recipient the usual tail-drop
        caps apply, charging the full body plus its wrap: a recipient at its
        row or byte cap is skipped, the others are not. The pool is charged
        the body ONCE plus :data:`REF_ROW_BYTES` and its wrap per admitted
        reference (what the triggers count): under the pool total every
        recipient that passed its caps is admitted; past it only those under
        their reserve (:meth:`_pool_admits`), within *ceiling_bytes*.
        Nothing is evicted. The body is freed by a trigger when its last
        reference goes."""
        size = len(body_json)

        def _cost(fits: list[tuple[str, str, int, int]]) -> int:
            # The pool sees the body once, then per reference its row cost
            # and its wrap.
            return size + sum(REF_ROW_BYTES + len(f[1]) for f in fits)

        def _run(conn) -> list[str]:
            wraps: dict[str, str] = {}
            for to, wrap_json in recipients:
                wraps.setdefault(to, wrap_json)
            held_by = self._held_many(conn, list(wraps), created_at)
            fits: list[tuple[str, str, int, int]] = []
            for to, wrap_json in wraps.items():
                count, held = held_by.get(to, (0, 0))
                if (
                    count >= max_per_recipient
                    or held + size + len(wrap_json) > max_bytes_per_recipient
                ):
                    continue
                fits.append((to, wrap_json, count, held))
            if not fits:
                return []
            total = self._pool_total(conn, "envelope", POOL_MAILBOX)
            if total + _cost(fits) > max_total_bytes:
                conn.execute(
                    "DELETE FROM gfs_envelope_queue WHERE pool=? AND expires_at <= ?"
                    " AND frame_type='envelope'",
                    (POOL_MAILBOX, created_at),
                )
                total = self._pool_total(conn, "envelope", POOL_MAILBOX)
            if total + _cost(fits) > max_total_bytes:
                fits = [
                    f
                    for f in fits
                    if f[2] < QUEUE_RESERVE_ROWS and f[3] < QUEUE_RESERVE_BYTES
                ]
                if not fits or total + _cost(fits) > ceiling_bytes:
                    return []
            body_id = conn.execute(
                "INSERT INTO gfs_envelope_bodies(sealed_json, size_bytes,"
                " created_at, expires_at) VALUES(?,?,?,?)",
                (body_json, size, created_at, expires_at),
            ).lastrowid
            conn.executemany(
                "INSERT INTO gfs_envelope_queue(to_instance, sealed_json,"
                " created_at, expires_at, frame_type, size_bytes, pool, body_id)"
                " VALUES(?, ?, ?, ?, 'envelope', ?, ?, ?)",
                [
                    (
                        to,
                        wrap_json,
                        created_at,
                        expires_at,
                        size + len(wrap_json),
                        POOL_MAILBOX,
                        body_id,
                    )
                    for to, wrap_json, _count, _held in fits
                ],
            )
            return [f[0] for f in fits]

        return await self._db.transact(_run)

    @staticmethod
    def _pool_total(conn, queue: str, pool: str) -> int:
        row = conn.execute(
            "SELECT bytes FROM gfs_queue_totals WHERE queue=? AND pool=?",
            (queue, pool),
        ).fetchone()
        return int(row[0]) if row else 0

    async def recompute_pool_totals(self) -> None:
        """Drift repair (hourly maintenance): set every running total to the
        sum of its unexpired-or-not rows, exactly what the triggers keep —
        a multi frame's body counted once in the mailbox pool, each of its
        reference rows :data:`REF_ROW_BYTES` plus its wrap (GFS migration
        0031)."""

        def _run(conn) -> None:
            conn.execute(
                "UPDATE gfs_queue_totals SET bytes = (SELECT COALESCE(SUM("
                "CASE WHEN q.body_id IS NOT NULL THEN ? + LENGTH(q.sealed_json)"
                " WHEN q.size_bytes > 0 THEN q.size_bytes"
                " ELSE LENGTH(q.sealed_json) END), 0) FROM gfs_envelope_queue q"
                " WHERE q.frame_type='envelope'"
                " AND q.pool = gfs_queue_totals.pool)"
                " + CASE WHEN pool = ? THEN (SELECT COALESCE(SUM(b.size_bytes), 0)"
                " FROM gfs_envelope_bodies b) ELSE 0 END"
                " WHERE queue='envelope'",
                (REF_ROW_BYTES, POOL_MAILBOX),
            )
            conn.execute(
                "UPDATE gfs_queue_totals SET bytes = (SELECT COALESCE(SUM("
                "m.size_bytes), 0) FROM gfs_media_queue m"
                " WHERE m.pool = gfs_queue_totals.pool) WHERE queue='media'"
            )

        await self._db.transact(_run)

    async def pool_bytes(self, queue: str, pool: str) -> int:
        """The running byte total of one (queue, pool) — ``gfs_queue_totals``,
        kept by triggers on every insert and delete (GFS migration 0029)."""
        row = await self._db.fetchone(
            "SELECT bytes FROM gfs_queue_totals WHERE queue=? AND pool=?",
            (queue, pool),
        )
        d = _as_dict(row)
        return int(d["bytes"]) if d else 0

    @classmethod
    def _pool_admits(
        cls,
        conn,
        size: int,
        *,
        held_rows: int,
        held_bytes: int,
        now: int,
        max_total_bytes: int,
        ceiling_bytes: int | None,
        mailbox_pool: bool,
    ) -> bool:
        """Whether *size* more bytes fit the recipient's pool (see
        :meth:`enqueue`). Runs inside the caller's transaction and NEVER
        deletes a live row: past the total the new envelope is dropped
        (tail-drop — eviction would hand an anonymous sender a delete
        primitive), unless the recipient is still under its RESERVE
        (:data:`QUEUE_RESERVE_ROWS` envelopes and :data:`QUEUE_RESERVE_BYTES`),
        which is admitted up to *ceiling_bytes*. The pool total is the
        running counter; expired rows of the pool are swept first (an index
        range, only when the total is reached) so they never hold room."""
        pool = POOL_MAILBOX if mailbox_pool else POOL_HOUSEHOLD
        total = cls._pool_total(conn, "envelope", pool)
        if total + size <= max_total_bytes:
            return True
        conn.execute(
            "DELETE FROM gfs_envelope_queue WHERE pool=? AND expires_at <= ?"
            " AND frame_type='envelope'",
            (pool, now),
        )
        total = cls._pool_total(conn, "envelope", pool)
        if total + size <= max_total_bytes:
            return True
        ceiling = max_total_bytes if ceiling_bytes is None else ceiling_bytes
        return (
            held_rows < QUEUE_RESERVE_ROWS
            and held_bytes < QUEUE_RESERVE_BYTES
            and total + size <= ceiling
        )

    async def list_for(
        self,
        to_instance: str,
        *,
        now: int,
    ) -> list[GfsQueuedEnvelope]:
        """Unexpired envelopes for *to_instance*, oldest first.

        Expired rows are skipped here as well as swept by the maintenance
        loop: a household reconnecting between two sweeps must not receive a
        blob whose TTL has already run out.
        """
        # A multi frame's reference row (``body_id``, GFS migration 0031)
        # holds only its wrap; the sealed dict is the one stored body plus
        # that wrap, composed here at push time.
        rows = await self._db.fetchall(
            "SELECT q.id AS id, q.to_instance AS to_instance,"
            " q.sealed_json AS sealed_json, q.body_id AS body_id,"
            " b.sealed_json AS body_json,"
            " q.created_at AS created_at, q.expires_at AS expires_at,"
            " q.frame_type AS frame_type "
            "FROM gfs_envelope_queue q"
            " LEFT JOIN gfs_envelope_bodies b ON b.id = q.body_id "
            "WHERE q.to_instance=? AND q.expires_at > ? "
            "ORDER BY q.created_at ASC, q.id ASC",
            (to_instance, now),
        )
        out: list[GfsQueuedEnvelope] = []
        for row in rows:
            d = _as_dict(row)
            if not d:
                continue
            try:
                sealed = nbjson.loads(d["sealed_json"])
                if d.get("body_id") is not None:
                    body = nbjson.loads(d["body_json"] or "null")
                    if not isinstance(body, dict):
                        continue
                    sealed = {**body, "wrap": sealed}
            except nbjson.JSONDecodeError:
                # Unreachable through the route (the dicts are serialised from
                # a validated shape), but a corrupt row must not wedge the
                # whole drain — skip it and let the TTL sweep collect it.
                continue
            if not isinstance(sealed, dict):
                continue
            out.append(
                GfsQueuedEnvelope(
                    id=int(d["id"]),
                    to_instance=d["to_instance"],
                    sealed=sealed,
                    created_at=int(d["created_at"]),
                    expires_at=int(d["expires_at"]),
                    frame_type=str(d.get("frame_type") or "envelope"),
                )
            )
        return out

    async def delete(self, envelope_id: int) -> int:
        def _run(conn) -> int:
            cur = conn.execute(
                "DELETE FROM gfs_envelope_queue WHERE id=?",
                (envelope_id,),
            )
            return int(cur.rowcount or 0)

        return await self._db.transact(_run)

    async def prune_expired(self, now: int) -> int:
        def _run(conn) -> int:
            cur = conn.execute(
                "DELETE FROM gfs_envelope_queue WHERE expires_at <= ?",
                (now,),
            )
            # The trigger freed every body whose last reference just went;
            # this backstop collects an expired body nothing references (a
            # row written around the trigger) — never one still referenced.
            conn.execute(
                "DELETE FROM gfs_envelope_bodies WHERE expires_at <= ?"
                " AND NOT EXISTS (SELECT 1 FROM gfs_envelope_queue q"
                " WHERE q.body_id = gfs_envelope_bodies.id)",
                (now,),
            )
            return int(cur.rowcount or 0)

        return await self._db.transact(_run)

    # ── Binary relay media frames (v_87, migration 0028) ───────────────

    async def enqueue_media(
        self,
        to_instance: str,
        body: bytes,
        *,
        created_at: int,
        expires_at: int,
        max_bytes_per_recipient: int,
        max_total_bytes: int,
        mailbox_pool: bool = False,
    ) -> bool:
        """Queue one binary relay media frame unless that would pass this
        recipient's media bytes or its POOL's total — registered mailboxes
        (*mailbox_pool*) or everything else, each with its own total, so
        minted mailboxes can never fill the room households' media needs —
        **tail-drop**, for
        the reason :meth:`enqueue` gives (the endpoint is anonymous; eviction
        would be a delete primitive). Its own table: it never counts against,
        and never touches, the envelope queue. One transaction for the sweep
        of expired rows, the check and the insert."""

        def _run(conn) -> bool:
            # Expired rows go first, in this same transaction: they hold no
            # one's budget and no disk for longer than their TTL.
            conn.execute(
                "DELETE FROM gfs_media_queue WHERE expires_at <= ?", (created_at,)
            )
            pool = POOL_MAILBOX if mailbox_pool else POOL_HOUSEHOLD
            mine = conn.execute(
                "SELECT COALESCE(SUM(size_bytes), 0) FROM gfs_media_queue"
                " WHERE to_instance=? AND expires_at > ?",
                (to_instance, created_at),
            ).fetchone()[0]
            total = self._pool_total(conn, "media", pool)
            size = len(body)
            if int(mine) + size > max_bytes_per_recipient:
                return False
            if int(total) + size > max_total_bytes:
                return False
            conn.execute(
                "INSERT INTO gfs_media_queue(to_instance, body, size_bytes,"
                " created_at, expires_at, pool) VALUES(?,?,?,?,?,?)",
                (to_instance, body, size, created_at, expires_at, pool),
            )
            return True

        return await self._db.transact(_run)

    async def next_media_for(
        self, to_instance: str, *, now: int, after_id: int = 0
    ) -> GfsQueuedMedia | None:
        """The oldest unexpired media frame for *to_instance* past
        *after_id* — one row at a time, so a drain holds one frame in
        memory, not a household's whole queue."""
        row = await self._db.fetchone(
            "SELECT id, to_instance, body, created_at, expires_at"
            " FROM gfs_media_queue WHERE to_instance=? AND expires_at > ?"
            " AND id > ? ORDER BY id ASC LIMIT 1",
            (to_instance, now, after_id),
        )
        d = _as_dict(row)
        if not d:
            return None
        return GfsQueuedMedia(
            id=int(d["id"]),
            to_instance=d["to_instance"],
            body=bytes(d["body"]),
            created_at=int(d["created_at"]),
            expires_at=int(d["expires_at"]),
        )

    async def delete_media(self, media_id: int) -> int:
        def _run(conn) -> int:
            cur = conn.execute("DELETE FROM gfs_media_queue WHERE id=?", (media_id,))
            return int(cur.rowcount or 0)

        return await self._db.transact(_run)

    async def prune_expired_media(self, now: int) -> int:
        def _run(conn) -> int:
            cur = conn.execute(
                "DELETE FROM gfs_media_queue WHERE expires_at <= ?", (now,)
            )
            return int(cur.rowcount or 0)

        return await self._db.transact(_run)

    async def media_bytes_for(self, to_instance: str, *, now: int) -> int:
        """Unexpired media bytes queued for *to_instance* (operator logs)."""
        row = await self._db.fetchone(
            "SELECT COALESCE(SUM(size_bytes), 0) AS n FROM gfs_media_queue"
            " WHERE to_instance=? AND expires_at > ?",
            (to_instance, now),
        )
        d = _as_dict(row)
        return int(d["n"]) if d else 0

    async def enqueue_relay(
        self,
        to_instance: str,
        frame_json: str,
        *,
        created_at: int,
        expires_at: int,
        max_per_recipient: int,
        max_bytes_per_recipient: int,
        max_total_bytes: int,
        kind_prefix: str | None = None,
        max_kind_per_recipient: int = 0,
        max_kind_row_bytes: int = 0,
    ) -> bool:
        """Queue one member-published RELAY item, making room fairly.

        Everything happens in ONE transaction, so concurrent fan-outs can't
        both see room and overshoot. Room is made by EVICTION, never by
        refusing the new item: first this recipient's own oldest relay rows
        down to its caps, then — while the server-wide relay total would
        exceed ``max_total_bytes`` — the oldest relay row of whichever
        recipient holds the most relay bytes. A household that floods its
        own seat therefore only ever evicts itself, and no group of
        recipients can starve another below a fair share. Envelope rows are
        never touched. Returns ``False`` only when the item alone exceeds a
        cap.

        A *capped kind* (*kind_prefix* set — v_68 sealed reactions, whose
        rows start with it and are at most *max_kind_row_bytes*) is held to
        its own ``max_kind_per_recipient`` rows and makes room ONLY from its
        own kind: its recipient's oldest row of that kind goes, never a
        public moment or space item; when the recipient's caps can't be met
        that way, or the server-wide cap is reached, the new item is dropped
        (``False``) instead (#1179 F1). Anyone following a public author can
        send reactions, so they must not be able to evict anything else."""
        size = len(frame_json)
        kinded = kind_prefix is not None
        if (
            max_per_recipient <= 0
            or size > max_bytes_per_recipient
            or size > max_total_bytes
        ):
            return False
        if kinded and (
            max_kind_per_recipient <= 0
            or size > max_kind_row_bytes
            or not frame_json.startswith(str(kind_prefix))
        ):
            return False

        # Every sum and the largest-holder pick read ``size_bytes`` through
        # the covering index ``idx_gfs_envelope_queue_relay_size`` (0014) —
        # never the blobs — so this transaction stays short at a full cap.
        # A capped kind's rows are told apart by their first bytes, read only
        # from this recipient's rows no longer than ``max_kind_row_bytes``.
        def _run(conn) -> bool:
            live = "frame_type='relay' AND expires_at > ?"
            own = f"to_instance=? AND {live}"
            own_args: tuple = (to_instance, created_at)
            if kinded:
                own += " AND size_bytes <= ? AND substr(sealed_json, 1, ?) = ?"
                own_args += (max_kind_row_bytes, len(str(kind_prefix)), kind_prefix)
            evict_own = (
                "DELETE FROM gfs_envelope_queue WHERE id = (SELECT id FROM"
                f" gfs_envelope_queue WHERE {own}"
                " ORDER BY created_at ASC, id ASC LIMIT 1)"
            )
            while kinded:
                count = conn.execute(
                    f"SELECT COUNT(*) FROM gfs_envelope_queue WHERE {own}",
                    own_args,
                ).fetchone()[0]
                if int(count) < max_kind_per_recipient:
                    break
                conn.execute(evict_own, own_args)
            while True:
                row = conn.execute(
                    "SELECT COUNT(*), COALESCE(SUM(size_bytes), 0)"
                    f" FROM gfs_envelope_queue WHERE {live} AND to_instance=?",
                    (created_at, to_instance),
                ).fetchone()
                if (
                    int(row[0]) < max_per_recipient
                    and int(row[1]) + size <= max_bytes_per_recipient
                ):
                    break
                cur = conn.execute(evict_own, own_args)
                if not cur.rowcount:
                    return False
            while True:
                total = conn.execute(
                    "SELECT COALESCE(SUM(size_bytes), 0)"
                    f" FROM gfs_envelope_queue WHERE {live}",
                    (created_at,),
                ).fetchone()[0]
                if int(total) + size <= max_total_bytes:
                    break
                if kinded:
                    return False
                # The largest holder; on a tie, someone other than the
                # recipient being written to (it must not evict itself while
                # an equal holder exists).
                biggest = conn.execute(
                    "SELECT to_instance FROM gfs_envelope_queue"
                    f" WHERE {live} GROUP BY to_instance"
                    " ORDER BY SUM(size_bytes) DESC, to_instance = ? ASC"
                    " LIMIT 1",
                    (created_at, to_instance),
                ).fetchone()
                if biggest is None:
                    return False
                conn.execute(
                    "DELETE FROM gfs_envelope_queue WHERE id = (SELECT id FROM"
                    f" gfs_envelope_queue WHERE to_instance=? AND {live}"
                    " ORDER BY created_at ASC, id ASC LIMIT 1)",
                    (biggest[0], created_at),
                )
            conn.execute(
                "INSERT INTO gfs_envelope_queue(to_instance, sealed_json,"
                " created_at, expires_at, frame_type, size_bytes)"
                " VALUES(?,?,?,?, 'relay', ?)",
                (to_instance, frame_json, created_at, expires_at, size),
            )
            return True

        return await self._db.transact(_run)

    async def enqueue_relay_many(
        self,
        to_instances: list[str],
        frame_json: str,
        *,
        created_at: int,
        expires_at: int,
        max_per_recipient: int,
        max_bytes_per_recipient: int,
        max_total_bytes: int,
    ) -> list[str]:
        """:meth:`enqueue_relay` (no capped kind) for each of *to_instances*
        in ONE transaction — the same caps and the same eviction order: the
        recipient's own oldest rows down to its caps, then the oldest row of
        the largest holder while the server-wide total is over.

        A channel item fanned out to 10 000 offline seats used to run 10 000
        transactions, each summing EVERY live relay row for the server-wide
        cap — quadratic, ~5 s per item and growing with every item queued
        (T3.6). Here the server-wide total is read once and then tracked,
        and the holders are ranked once (only when the cap is reached) and
        kept in a heap, so a batch costs one index scan plus per-recipient
        index lookups. Callers keep batches bounded
        (``RELAY_QUEUE_BATCH``) so the write lock is not held long. Returns
        the recipients that got a row; duplicates are queued once."""
        size = len(frame_json)
        if (
            max_per_recipient <= 0
            or size > max_bytes_per_recipient
            or size > max_total_bytes
        ):
            return []

        def _run(conn) -> list[str]:
            live = "frame_type='relay' AND expires_at > ?"
            total = int(
                conn.execute(
                    f"SELECT COALESCE(SUM(size_bytes), 0) FROM gfs_envelope_queue"
                    f" WHERE {live}",
                    (created_at,),
                ).fetchone()[0]
            )
            # Bytes per holder and a max-heap of them, built on the first
            # eviction the server-wide cap needs (most batches never do).
            holders: dict[str, int] = {}
            heap: list[tuple[int, str]] = []
            ranked = False

            def _evict_oldest(holder: str) -> int | None:
                row = conn.execute(
                    "DELETE FROM gfs_envelope_queue WHERE id = (SELECT id FROM"
                    f" gfs_envelope_queue WHERE to_instance=? AND {live}"
                    " ORDER BY created_at ASC, id ASC LIMIT 1) RETURNING size_bytes",
                    (holder, created_at),
                ).fetchone()
                if row is None:
                    return None
                freed = int(row[0])
                if ranked:
                    holders[holder] = holders.get(holder, 0) - freed
                    if holders[holder] > 0:
                        heapq.heappush(heap, (-holders[holder], holder))
                return freed

            def _pop_valid() -> str | None:
                while heap:
                    neg, holder = heapq.heappop(heap)
                    held = holders.get(holder, 0)
                    if held > 0 and held == -neg:  # else a stale entry
                        return holder
                return None

            def _largest(recipient: str) -> str | None:
                # On a tie, someone other than the recipient being written
                # to (it must not evict itself while an equal holder exists).
                first = _pop_valid()
                if first != recipient or first is None:
                    return first
                second = _pop_valid()
                while second == first:  # a second live entry for the same holder
                    second = _pop_valid()
                if second is not None and holders[second] == holders[first]:
                    heapq.heappush(heap, (-holders[first], first))
                    return second
                if second is not None:
                    heapq.heappush(heap, (-holders[second], second))
                return first

            queued: list[str] = []
            for to in dict.fromkeys(to_instances):
                fits = True
                while True:
                    count, held = conn.execute(
                        "SELECT COUNT(*), COALESCE(SUM(size_bytes), 0)"
                        f" FROM gfs_envelope_queue WHERE {live} AND to_instance=?",
                        (created_at, to),
                    ).fetchone()
                    if (
                        int(count) < max_per_recipient
                        and int(held) + size <= max_bytes_per_recipient
                    ):
                        break
                    freed = _evict_oldest(to)
                    if freed is None:
                        fits = False
                        break
                    total -= freed
                while fits and total + size > max_total_bytes:
                    if not ranked:
                        ranked = True
                        holders = {
                            str(r[0]): int(r[1])
                            for r in conn.execute(
                                "SELECT to_instance, SUM(size_bytes) FROM"
                                f" gfs_envelope_queue WHERE {live}"
                                " GROUP BY to_instance",
                                (created_at,),
                            )
                        }
                        heap = [(-b, h) for h, b in holders.items() if b > 0]
                        heapq.heapify(heap)
                    victim = _largest(to)
                    freed = _evict_oldest(victim) if victim is not None else None
                    if freed is None:
                        fits = False
                        break
                    total -= freed
                if not fits:
                    continue
                conn.execute(
                    "INSERT INTO gfs_envelope_queue(to_instance, sealed_json,"
                    " created_at, expires_at, frame_type, size_bytes)"
                    " VALUES(?,?,?,?, 'relay', ?)",
                    (to, frame_json, created_at, expires_at, size),
                )
                total += size
                if ranked:
                    holders[to] = holders.get(to, 0) + size
                    heapq.heappush(heap, (-holders[to], to))
                queued.append(to)
            return queued

        return await self._db.transact(_run)

    async def relay_bytes(self, now: int) -> int:
        """Bytes held in unexpired RELAY rows across every recipient — what
        the server-wide relay cap (``RELAY_QUEUE_MAX_TOTAL_BYTES``) bounds."""
        row = await self._db.fetchone(
            "SELECT COALESCE(SUM(size_bytes), 0) AS n "
            "FROM gfs_envelope_queue WHERE frame_type='relay' AND expires_at > ?",
            (now,),
        )
        d = _as_dict(row)
        return int(d["n"]) if d else 0

    async def count_for(self, to_instance: str) -> int:
        row = await self._db.fetchone(
            "SELECT COUNT(*) AS n FROM gfs_envelope_queue WHERE to_instance=?",
            (to_instance,),
        )
        d = _as_dict(row)
        return int(d["n"]) if d else 0


# ─── Anonymous mailboxes (GFS redesign PR 1, migration 0029) ───────────


@runtime_checkable
class AbstractGfsMailboxRepo(Protocol):
    """Registered GFS mailboxes: the pinned key and two timestamps, nothing
    about the owner (:mod:`socialhome.domain.gfs_mailbox`)."""

    async def get(self, mailbox_id: str) -> GfsMailbox | None: ...

    async def is_mailbox(self, mailbox_id: str) -> bool: ...

    async def mailboxes_among(self, ids: list[str]) -> set[str]: ...

    async def register(
        self,
        mailbox_id: str,
        sign_pk: bytes,
        *,
        now: int,
        ticket_nonce: bytes,
        ticket_expires_at: int,
    ) -> str: ...

    async def remember_gfs_ids(self, ids: set[str], *, day: int) -> None: ...

    async def known_gfs_ids(self, *, since_day: int) -> set[str]: ...

    async def touch_claim(self, mailbox_id: str, *, now: int) -> None: ...

    async def prune_idle(self, *, older_than: int) -> int: ...

    async def unregister(self, mailbox_id: str) -> bool: ...


class SqliteGfsMailboxRepo:
    """SQLite-backed :class:`AbstractGfsMailboxRepo`."""

    __slots__ = ("_db",)

    def __init__(self, db: AsyncDatabase) -> None:
        self._db = db

    async def get(self, mailbox_id: str) -> GfsMailbox | None:
        row = await self._db.fetchone(
            "SELECT mailbox_id, sign_pk, created_at, last_claim_at "
            "FROM gfs_mailboxes WHERE mailbox_id=?",
            (mailbox_id,),
        )
        d = _as_dict(row)
        if not d:
            return None
        last = d.get("last_claim_at")
        return GfsMailbox(
            mailbox_id=str(d["mailbox_id"]),
            sign_pk=bytes(d["sign_pk"]),
            created_at=int(d["created_at"]),
            last_claim_at=int(last) if last is not None else None,
        )

    async def is_mailbox(self, mailbox_id: str) -> bool:
        row = await self._db.fetchone(
            "SELECT 1 FROM gfs_mailboxes WHERE mailbox_id=?", (mailbox_id,)
        )
        return row is not None

    async def mailboxes_among(self, ids: list[str]) -> set[str]:
        """The ids in *ids* that are registered mailboxes and NOT also held
        by an instance (an id held by both can be told apart from neither —
        the same refusal as a single envelope's). One query for up to
        ``MULTI_MAX_RECIPIENTS`` ids (under SQLite's bind limit)."""
        if not ids:
            return set()
        marks = ",".join("?" * len(ids))
        rows = await self._db.fetchall(
            f"SELECT mailbox_id FROM gfs_mailboxes WHERE mailbox_id IN ({marks})"
            " AND mailbox_id NOT IN (SELECT instance_id FROM client_instances"
            f" WHERE instance_id IN ({marks}))",
            (*ids, *ids),
        )
        return {str(_as_dict(r)["mailbox_id"]) for r in rows}

    async def register(
        self,
        mailbox_id: str,
        sign_pk: bytes,
        *,
        now: int,
        ticket_nonce: bytes,
        ticket_expires_at: int,
    ) -> str:
        """Pin *sign_pk* for *mailbox_id* (trust on first use: an existing
        row is never rewritten) and spend the registration ticket
        *ticket_nonce* (``gfs_spent_tickets``, kept until
        *ticket_expires_at*) — in ONE transaction with the check that no
        instance holds the id, so a ticket is spent exactly when a mailbox
        is created. ``"created"``, ``"exists"`` (registered before — the
        caller compares the key; no ticket spent), ``"collision"`` (an
        instance holds the id; no ticket spent) or ``"ticket_spent"`` (the
        nonce was spent before; nothing created). *now* is stored as given
        (the caller rounds it to the day)."""

        def _run(conn) -> str:
            if conn.execute(
                "SELECT 1 FROM client_instances WHERE instance_id=?", (mailbox_id,)
            ).fetchone():
                return "collision"
            if conn.execute(
                "SELECT 1 FROM gfs_mailboxes WHERE mailbox_id=?", (mailbox_id,)
            ).fetchone():
                return "exists"
            spent = conn.execute(
                "INSERT OR IGNORE INTO gfs_spent_tickets(nonce, expires_at)"
                " VALUES(?,?)",
                (ticket_nonce, ticket_expires_at),
            )
            if not spent.rowcount:
                return "ticket_spent"
            conn.execute(
                "INSERT INTO gfs_mailboxes(mailbox_id, sign_pk, created_at)"
                " VALUES(?,?,?)",
                (mailbox_id, sign_pk, now),
            )
            return "created"

        return await self._db.transact(_run)

    async def remember_gfs_ids(self, ids: set[str], *, day: int) -> None:
        """Note that this cluster serves (or served) *ids* on *day*."""
        for gfs_id in sorted(ids):
            await self._db.enqueue(
                "INSERT INTO gfs_known_gfs_ids(gfs_instance_id, last_seen_day)"
                " VALUES(?, ?) ON CONFLICT(gfs_instance_id) DO UPDATE SET"
                " last_seen_day = MAX(last_seen_day, excluded.last_seen_day)",
                (gfs_id, day),
            )

    async def known_gfs_ids(self, *, since_day: int) -> set[str]:
        """The ids this cluster served on or after *since_day*."""
        rows = await self._db.fetchall(
            "SELECT gfs_instance_id FROM gfs_known_gfs_ids WHERE last_seen_day >= ?",
            (since_day,),
        )
        return {str(_as_dict(r)["gfs_instance_id"]) for r in rows}

    async def touch_claim(self, mailbox_id: str, *, now: int) -> None:
        await self._db.enqueue(
            "UPDATE gfs_mailboxes SET last_claim_at=? WHERE mailbox_id=?",
            (now, mailbox_id),
        )

    async def prune_idle(self, *, older_than: int) -> int:
        """Drop every mailbox not claimed since
        *older_than*, with whatever still waits for it in the two queues.
        Returns how many mailboxes went."""

        def _run(conn) -> int:
            idle = (
                "SELECT mailbox_id FROM gfs_mailboxes"
                " WHERE COALESCE(last_claim_at, created_at) < ?"
            )
            conn.execute(
                f"DELETE FROM gfs_envelope_queue WHERE to_instance IN ({idle})",
                (older_than,),
            )
            conn.execute(
                f"DELETE FROM gfs_media_queue WHERE to_instance IN ({idle})",
                (older_than,),
            )
            cur = conn.execute(
                "DELETE FROM gfs_mailboxes"
                " WHERE COALESCE(last_claim_at, created_at) < ?",
                (older_than,),
            )
            return int(cur.rowcount or 0)

        return await self._db.transact(_run)

    async def unregister(self, mailbox_id: str) -> bool:
        """Drop *mailbox_id* with whatever still waits for it in the two
        queues, in one transaction. Returns whether a mailbox went (the
        queues are touched only then, so no instance's rows ever are)."""

        def _run(conn) -> bool:
            cur = conn.execute(
                "DELETE FROM gfs_mailboxes WHERE mailbox_id=?", (mailbox_id,)
            )
            if not cur.rowcount:
                return False
            conn.execute(
                "DELETE FROM gfs_envelope_queue WHERE to_instance=?", (mailbox_id,)
            )
            conn.execute(
                "DELETE FROM gfs_media_queue WHERE to_instance=?", (mailbox_id,)
            )
            return True

        return await self._db.transact(_run)


# ─── Mailbox registration tickets (Privacy Pass, migration 0030) ────────


@runtime_checkable
class AbstractGfsMailboxTicketRepo(Protocol):
    """Issuer keys, per-household daily issuance and spent token nonces —
    nothing that ties an issuance to a redemption."""

    async def key_for_epoch(self, epoch: int) -> TicketIssuerKey | None: ...

    async def add_key(self, key: TicketIssuerKey) -> None: ...

    async def keys_since(self, created_after: int) -> list[TicketIssuerKey]: ...

    async def take_issuance(
        self, instance_id: str, *, day: int, want: int, per_day: int
    ) -> int: ...

    async def prune(self, *, now: int, day: int, keys_before: int) -> None: ...


class SqliteGfsMailboxTicketRepo:
    """SQLite-backed :class:`AbstractGfsMailboxTicketRepo` (the shared DB, so
    every node of a cluster issues under and redeems against the same keys
    and spent set)."""

    __slots__ = ("_db",)

    def __init__(self, db: AsyncDatabase) -> None:
        self._db = db

    @staticmethod
    def _key(d: dict) -> TicketIssuerKey:
        return TicketIssuerKey(
            epoch=int(d["epoch"]),
            key_id=bytes(d["key_id"]),
            private_key_der=bytes(d["private_key"]),
            created_at=int(d["created_at"]),
        )

    async def key_for_epoch(self, epoch: int) -> TicketIssuerKey | None:
        d = _as_dict(
            await self._db.fetchone(
                "SELECT epoch, key_id, private_key, created_at"
                " FROM gfs_ticket_issuer_keys WHERE epoch=?",
                (epoch,),
            )
        )
        return self._key(d) if d else None

    async def add_key(self, key: TicketIssuerKey) -> None:
        """Store *key* unless the epoch has one already (another node won
        the race — the caller re-reads and uses that one)."""
        await self._db.enqueue(
            "INSERT OR IGNORE INTO gfs_ticket_issuer_keys"
            "(epoch, key_id, private_key, created_at) VALUES(?,?,?,?)",
            (key.epoch, key.key_id, key.private_key_der, key.created_at),
        )

    async def keys_since(self, created_after: int) -> list[TicketIssuerKey]:
        rows = await self._db.fetchall(
            "SELECT epoch, key_id, private_key, created_at"
            " FROM gfs_ticket_issuer_keys WHERE created_at > ? ORDER BY epoch",
            (created_after,),
        )
        return [self._key(_as_dict(r)) for r in rows]

    async def take_issuance(
        self, instance_id: str, *, day: int, want: int, per_day: int
    ) -> int:
        """Grant up to *want* of *instance_id*'s *per_day* tickets for *day*
        in one transaction (concurrent requests on every node can't
        overshoot). Returns how many were granted (0 when the day is used
        up). Only today's count is kept — one row per household."""

        def _run(conn) -> int:
            row = conn.execute(
                "SELECT day, issued FROM gfs_ticket_issuance WHERE instance_id=?",
                (instance_id,),
            ).fetchone()
            used = int(row[1]) if row is not None and int(row[0]) == day else 0
            grant = max(0, min(want, per_day - used))
            if grant:
                conn.execute(
                    "INSERT INTO gfs_ticket_issuance(instance_id, day, issued)"
                    " VALUES(?,?,?) ON CONFLICT(instance_id) DO UPDATE SET"
                    " day=excluded.day, issued=excluded.issued",
                    (instance_id, day, used + grant),
                )
            return grant

        return await self._db.transact(_run)

    async def prune(self, *, now: int, day: int, keys_before: int) -> None:
        """Drop spent nonces whose key is no longer accepted, issuance rows
        of past days and keys made before *keys_before*."""
        await self._db.enqueue(
            "DELETE FROM gfs_spent_tickets WHERE expires_at < ?", (now,)
        )
        await self._db.enqueue("DELETE FROM gfs_ticket_issuance WHERE day < ?", (day,))
        await self._db.enqueue(
            "DELETE FROM gfs_ticket_issuer_keys WHERE created_at < ?", (keys_before,)
        )


# ─── Opaque channels for private spaces (v_51) ───────────────────────────


@runtime_checkable
class AbstractGfsChannelRepo(Protocol):
    """Opaque channels and their fan-out seats (migration 0016). Keyed by
    the random channel id only — nothing here names a space or an owner."""

    async def get(self, channel_id: str) -> GfsChannel | None: ...

    async def register(
        self, channel_id: str, *, channel_suite: str, channel_pk: str, now: int
    ) -> bool: ...

    async def touch(self, channel_id: str, *, now: int) -> None: ...

    async def set_epoch(
        self, channel_id: str, epoch: int, *, expected: int | None, now: int
    ) -> bool: ...

    async def pin_writer_key(
        self, channel_id: str, epoch: int, writer_pk: str
    ) -> bool: ...

    async def delete(self, channel_id: str) -> None: ...

    async def add_subscriber(
        self, channel_id: str, instance_id: str, *, pass_epoch: int, now: int
    ) -> None: ...

    async def remove_subscriber(self, channel_id: str, instance_id: str) -> None: ...

    async def count_subscriptions(self, instance_id: str) -> int: ...

    async def has_subscription(self, channel_id: str, instance_id: str) -> bool: ...

    async def list_targets(self, channel_id: str, epochs: set[int]) -> list[str]: ...

    async def list_recently_seen(
        self,
        channel_id: str,
        epochs: set[int],
        *,
        within_s: int,
        include_ring: bool = True,
    ) -> set[str]: ...

    async def prune_idle(self, *, older_than: int) -> int: ...

    async def prune_unused(self, *, older_than: int) -> int: ...

    async def count(self) -> int: ...


class SqliteGfsChannelRepo:
    """SQLite-backed :class:`AbstractGfsChannelRepo`. Every state change is
    one conditional statement, so concurrent writers (a cluster sharing one
    DB) can't interleave a pin or an epoch step."""

    __slots__ = ("_db",)

    def __init__(self, db: AsyncDatabase) -> None:
        self._db = db

    async def get(self, channel_id: str) -> GfsChannel | None:
        row = _as_dict(
            await self._db.fetchone(
                "SELECT * FROM gfs_channels WHERE channel_id=?", (channel_id,)
            )
        )
        if not row:
            return None

        def _int(name: str) -> int | None:
            value = row.get(name)
            return int(value) if value is not None else None

        return GfsChannel(
            channel_id=str(row["channel_id"]),
            channel_suite=str(row["channel_suite"]),
            channel_pk=str(row["channel_pk"]),
            registered_at=int(row.get("registered_at") or 0),
            last_active_at=int(row.get("last_active_at") or 0),
            epoch=_int("content_epoch"),
            epoch_prev=_int("content_epoch_prev"),
            epoch_raised_at=_int("content_epoch_raised_at"),
            writer_key_epoch=_int("writer_key_epoch"),
            writer_key_pk=row.get("writer_key_pk"),
            writer_key_prev_epoch=_int("writer_key_prev_epoch"),
            writer_key_prev_pk=row.get("writer_key_prev_pk"),
        )

    async def register(
        self, channel_id: str, *, channel_suite: str, channel_pk: str, now: int
    ) -> bool:
        """Pin ``channel_pk`` for a NEW channel (trust on first use).
        ``False`` when the id is already registered (the caller compares
        keys)."""
        changed = await self._db.enqueue_rowcount(
            "INSERT OR IGNORE INTO gfs_channels(channel_id, channel_suite,"
            " channel_pk, registered_at, last_active_at) VALUES(?, ?, ?, ?, ?)",
            (channel_id, channel_suite, channel_pk, now, now),
        )
        return changed > 0

    async def touch(self, channel_id: str, *, now: int) -> None:
        await self._db.enqueue(
            "UPDATE gfs_channels SET last_active_at=? WHERE channel_id=?"
            " AND last_active_at < ?",
            (now, channel_id, now),
        )

    async def set_epoch(
        self, channel_id: str, epoch: int, *, expected: int | None, now: int
    ) -> bool:
        """Raise the content epoch to ``epoch`` iff it still is ``expected``
        (compare-and-set: the caller checked the step against that value).
        The old epoch becomes ``prev``. Returns whether the row changed."""
        if expected is None:
            sql = (
                "UPDATE gfs_channels SET content_epoch_prev=NULL,"
                " content_epoch=?, content_epoch_raised_at=?, last_active_at=?"
                " WHERE channel_id=? AND content_epoch IS NULL"
            )
            params: tuple = (epoch, now, now, channel_id)
        else:
            sql = (
                "UPDATE gfs_channels SET content_epoch_prev=content_epoch,"
                " content_epoch=?, content_epoch_raised_at=?, last_active_at=?"
                " WHERE channel_id=? AND content_epoch=? AND ? > content_epoch"
            )
            params = (epoch, now, now, channel_id, expected, epoch)
        return await self._db.enqueue_rowcount(sql, params) > 0

    async def pin_writer_key(self, channel_id: str, epoch: int, writer_pk: str) -> bool:
        """Pin ``writer_pk`` as the writer key of ``epoch``: the first pin of
        an epoch wins (a key is deterministic per epoch, so an honest retry
        repeats it); a newer epoch moves the old pin to ``prev``."""
        changed = await self._db.enqueue_rowcount(
            "UPDATE gfs_channels SET"
            " writer_key_prev_epoch=CASE WHEN writer_key_epoch IS NOT NULL"
            "  THEN writer_key_epoch ELSE writer_key_prev_epoch END,"
            " writer_key_prev_pk=CASE WHEN writer_key_epoch IS NOT NULL"
            "  THEN writer_key_pk ELSE writer_key_prev_pk END,"
            " writer_key_epoch=?, writer_key_pk=?"
            " WHERE channel_id=? AND (writer_key_epoch IS NULL OR ? > writer_key_epoch)",
            (epoch, writer_pk, channel_id, epoch),
        )
        return changed > 0

    async def delete(self, channel_id: str) -> None:
        """Drop the channel; its seats go with it (ON DELETE CASCADE)."""
        await self._db.enqueue(
            "DELETE FROM gfs_channels WHERE channel_id=?", (channel_id,)
        )

    async def add_subscriber(
        self, channel_id: str, instance_id: str, *, pass_epoch: int, now: int
    ) -> None:
        """Take or refresh a seat. A pass never moves a seat's epoch back."""
        await self._db.enqueue(
            "INSERT INTO gfs_channel_subscribers(channel_id, instance_id,"
            " pass_epoch, joined_at) VALUES(?, ?, ?, ?)"
            " ON CONFLICT(channel_id, instance_id) DO UPDATE SET"
            " pass_epoch=MAX(pass_epoch, excluded.pass_epoch)",
            (channel_id, instance_id, pass_epoch, now),
        )

    async def remove_subscriber(self, channel_id: str, instance_id: str) -> None:
        await self._db.enqueue(
            "DELETE FROM gfs_channel_subscribers WHERE channel_id=? AND instance_id=?",
            (channel_id, instance_id),
        )

    async def count_subscriptions(self, instance_id: str) -> int:
        row = _as_dict(
            await self._db.fetchone(
                "SELECT COUNT(*) AS n FROM gfs_channel_subscribers WHERE instance_id=?",
                (instance_id,),
            )
        )
        return int(row.get("n") or 0)

    async def has_subscription(self, channel_id: str, instance_id: str) -> bool:
        row = await self._db.fetchone(
            "SELECT 1 FROM gfs_channel_subscribers WHERE channel_id=? AND instance_id=?",
            (channel_id, instance_id),
        )
        return row is not None

    async def list_targets(self, channel_id: str, epochs: set[int]) -> list[str]:
        """Active households holding a seat whose pass epoch is in
        ``epochs`` (the epochs open right now)."""
        if not epochs:
            return []
        marks = ",".join("?" for _ in epochs)
        rows = await self._db.fetchall(
            "SELECT cs.instance_id FROM gfs_channel_subscribers cs"
            " JOIN client_instances ci USING (instance_id)"
            f" WHERE cs.channel_id=? AND ci.status='active' AND cs.pass_epoch IN ({marks})",
            (channel_id, *sorted(epochs)),
        )
        return [str(_as_dict(r)["instance_id"]) for r in rows]

    async def list_recently_seen(
        self,
        channel_id: str,
        epochs: set[int],
        *,
        within_s: int,
        include_ring: bool = True,
    ) -> set[str]:
        """:meth:`list_targets` narrowed to households that held a WS session
        long enough within ``within_s`` (``client_instances.relay_seen_at``)
        — only they get offline copies queued. ``include_ring=False`` leaves
        out households that read the channel ring (v_97: they pull)."""
        if not epochs:
            return set()
        marks = ",".join("?" for _ in epochs)
        ring = "" if include_ring else " AND ci.channel_ring = 0"
        rows = await self._db.fetchall(
            "SELECT cs.instance_id FROM gfs_channel_subscribers cs"
            " JOIN client_instances ci USING (instance_id)"
            f" WHERE cs.channel_id=? AND ci.status='active' AND cs.pass_epoch IN ({marks})"
            f" AND ci.relay_seen_at IS NOT NULL AND ci.relay_seen_at >= ?{ring}",
            (channel_id, *sorted(epochs), int(time.time()) - int(within_s)),
        )
        return {str(_as_dict(r)["instance_id"]) for r in rows}

    async def prune_idle(self, *, older_than: int) -> int:
        """Drop channels with no registration, notice or publish since
        ``older_than`` (unix seconds). Returns how many."""
        return await self._db.enqueue_rowcount(
            "DELETE FROM gfs_channels WHERE last_active_at < ?", (older_than,)
        )

    async def prune_unused(self, *, older_than: int) -> int:
        """Drop channels registered before ``older_than`` that never got an
        epoch notice or a seat — anonymous registrations nobody uses."""
        return await self._db.enqueue_rowcount(
            "DELETE FROM gfs_channels WHERE registered_at < ?"
            " AND content_epoch IS NULL AND NOT EXISTS ("
            " SELECT 1 FROM gfs_channel_subscribers cs"
            " WHERE cs.channel_id = gfs_channels.channel_id)",
            (older_than,),
        )

    async def count(self) -> int:
        """Live channel rows (the server-wide registration cap)."""
        row = _as_dict(
            await self._db.fetchone("SELECT COUNT(*) AS n FROM gfs_channels")
        )
        return int(row.get("n") or 0)


# ─── Invite tokens ───────────────────────────────────────────────────────


@runtime_checkable
class AbstractGfsInviteRepo(Protocol):
    """Bulletin board for owner-minted space invites (§24.8.5)."""

    async def create(
        self,
        *,
        gfs_token: str,
        space_id: str,
        source_instance_id: str,
        blob: str,
        created_at: int,
        expires_at: int,
    ) -> GfsInviteToken: ...

    async def get_live(
        self,
        gfs_token: str,
        *,
        now: int,
    ) -> GfsInviteToken | None: ...

    async def delete(self, gfs_token: str) -> int: ...

    async def delete_for_space(self, space_id: str) -> int: ...

    async def prune_expired(self, now: int) -> int: ...


class SqliteGfsInviteRepo:
    """SQLite-backed :class:`AbstractGfsInviteRepo`.

    Read-only on the public path: :meth:`get_live` is the ONLY method
    ``GET /join/{gfs_token}`` calls, and it writes nothing. There is
    deliberately no ``bump_uses`` / ``record_fetch`` — counting fetches would
    make this server a record of who opened whose invite (see
    ``migrations/0012_gfs_invite_tokens_blob.sql``). The ``uses`` /
    ``max_uses`` columns 0001 shipped are never named by any statement here.
    """

    __slots__ = ("_db",)

    def __init__(self, db: AsyncDatabase) -> None:
        self._db = db

    async def create(
        self,
        *,
        gfs_token: str,
        space_id: str,
        source_instance_id: str,
        blob: str,
        created_at: int,
        expires_at: int,
    ) -> GfsInviteToken:
        await self._db.enqueue(
            "INSERT INTO gfs_invite_tokens("
            "gfs_token, space_id, source_instance_id, blob, created_at, expires_at"
            ") VALUES(?,?,?,?,?,?)",
            (gfs_token, space_id, source_instance_id, blob, created_at, expires_at),
        )
        return GfsInviteToken(
            gfs_token=gfs_token,
            space_id=space_id,
            source_instance_id=source_instance_id,
            blob=blob,
            created_at=created_at,
            expires_at=expires_at,
        )

    async def get_live(
        self,
        gfs_token: str,
        *,
        now: int,
    ) -> GfsInviteToken | None:
        """The unexpired row for *gfs_token*, or ``None``.

        Expiry is filtered in SQL as well as swept hourly: a visitor arriving
        between two sweeps must not be handed a blob whose TTL has run out.
        """
        row = await self._db.fetchone(
            "SELECT gfs_token, space_id, source_instance_id, blob, "
            "created_at, expires_at FROM gfs_invite_tokens "
            "WHERE gfs_token=? AND expires_at > ?",
            (gfs_token, now),
        )
        d = _as_dict(row)
        if not d:
            return None
        return GfsInviteToken(
            gfs_token=d["gfs_token"],
            space_id=d["space_id"],
            source_instance_id=d["source_instance_id"],
            blob=d["blob"] or "",
            created_at=int(d["created_at"] or 0),
            expires_at=int(d["expires_at"] or 0),
        )

    async def delete(self, gfs_token: str) -> int:
        def _run(conn) -> int:
            cur = conn.execute(
                "DELETE FROM gfs_invite_tokens WHERE gfs_token=?",
                (gfs_token,),
            )
            return int(cur.rowcount or 0)

        return await self._db.transact(_run)

    async def delete_for_space(self, space_id: str) -> int:
        """Drop every invite for *space_id*.

        Called when the owner withdraws the listing: a withdrawn space's
        public page 404s, and its invite page must go with it rather than
        stay a working side door into a listing its owner delisted.
        """

        def _run(conn) -> int:
            cur = conn.execute(
                "DELETE FROM gfs_invite_tokens WHERE space_id=?",
                (space_id,),
            )
            return int(cur.rowcount or 0)

        return await self._db.transact(_run)

    async def prune_expired(self, now: int) -> int:
        def _run(conn) -> int:
            cur = conn.execute(
                "DELETE FROM gfs_invite_tokens WHERE expires_at <= ?",
                (now,),
            )
            return int(cur.rowcount or 0)

        return await self._db.transact(_run)


# ─── v_97: the channel ring (migration 0034) ─────────────────────────────

#: Items one expiry transaction deletes at most (the sweep loops).
EXPIRE_BATCH: int = 5000


@runtime_checkable
class AbstractGfsChannelRingRepo(Protocol):
    """One ring of recent items per channel (``docs/protocol/space-items.md``)."""

    async def append(
        self,
        channel_id: str,
        *,
        epoch: int,
        ring_class: str,
        payload: str,
        now: int,
        max_items: int,
        max_bytes: int,
    ) -> tuple[int, str] | None: ...

    async def state(self, channel_id: str) -> RingState | None: ...

    async def seat_head(self, channel_id: str) -> tuple[int, str] | None: ...

    async def fetch(
        self, channel_id: str, *, after_seq: int, max_items: int, max_bytes: int
    ) -> list[RingItem]: ...

    async def heads_for_seats(
        self, instance_id: str
    ) -> list[tuple[str, int, str, int]]: ...

    async def seat_epoch(self, channel_id: str, instance_id: str) -> int | None: ...

    async def seat_epochs(
        self, instance_id: str, channel_ids: tuple[str, ...]
    ) -> dict[str, int]: ...

    async def expire(self, *, durable_before: int, ephemeral_before: int) -> int: ...

    async def total_bytes(self) -> int: ...

    async def trim_to_cap(self, *, cap: int, batch: int = 256) -> int: ...

    async def set_channel_ring(self, instance_id: str, on: bool) -> None: ...


class SqliteGfsChannelRingRepo:
    """SQLite-backed :class:`AbstractGfsChannelRingRepo`.

    ``append`` allocates the sequence number, inserts the row and trims the
    ring in ONE ``BEGIN IMMEDIATE`` transaction on the shared database, so
    two cluster nodes publishing into one channel can never hand out the
    same ``seq`` or leave a gap (a seq is allocated only together with its
    row)."""

    __slots__ = ("_db",)

    def __init__(self, db: AsyncDatabase) -> None:
        self._db = db

    async def append(
        self,
        channel_id: str,
        *,
        epoch: int,
        ring_class: str,
        payload: str,
        now: int,
        max_items: int,
        max_bytes: int,
    ) -> tuple[int, str] | None:
        """Add one item; ``(seq, ring_id)``, or ``None`` when the channel is
        gone. Evicts the oldest items while the ring holds more than
        ``max_items`` or ``max_bytes`` (the new item always stays)."""
        size = len(payload)

        def _run(conn) -> tuple[int, str] | None:
            row = conn.execute(
                "SELECT head_seq, ring_id FROM gfs_channels WHERE channel_id=?",
                (channel_id,),
            ).fetchone()
            if row is None:
                return None
            ring_id = row[1] or secrets.token_hex(8)
            seq = int(row[0]) + 1
            conn.execute(
                "INSERT INTO gfs_channel_ring(channel_id, seq, epoch, ring_class,"
                " payload, bytes, created_at) VALUES(?, ?, ?, ?, ?, ?, ?)",
                (channel_id, seq, epoch, ring_class, payload, size, now),
            )
            conn.execute(
                "UPDATE gfs_channels SET head_seq=?, ring_id=?,"
                " ring_bytes=ring_bytes + ?, ring_items=ring_items + 1"
                " WHERE channel_id=?",
                (seq, ring_id, size, channel_id),
            )
            ring_bytes, ring_items = conn.execute(
                "SELECT ring_bytes, ring_items FROM gfs_channels WHERE channel_id=?",
                (channel_id,),
            ).fetchone()
            ring_bytes, ring_items = int(ring_bytes), int(ring_items)
            # Count and bytes bounds on the ROWS held, oldest first (never
            # the new item): a hole left by an expired pin costs nothing.
            freed = dropped = floor = 0
            while ring_items - dropped > max_items or ring_bytes - freed > max_bytes:
                oldest = conn.execute(
                    "SELECT seq, bytes, ring_class FROM gfs_channel_ring"
                    " WHERE channel_id=? AND seq<? ORDER BY seq LIMIT 64",
                    (channel_id, seq),
                ).fetchall()
                if not oldest:
                    break
                for old_seq, old_bytes, old_class in oldest:
                    if (
                        ring_items - dropped <= max_items
                        and ring_bytes - freed <= max_bytes
                    ):
                        break
                    conn.execute(
                        "DELETE FROM gfs_channel_ring WHERE channel_id=? AND seq=?",
                        (channel_id, old_seq),
                    )
                    freed += int(old_bytes)
                    dropped += 1
                    if old_class == "durable":
                        floor = max(floor, int(old_seq))
            if dropped:
                conn.execute(
                    "UPDATE gfs_channels SET ring_bytes=ring_bytes - ?,"
                    " ring_items=ring_items - ?,"
                    " durable_floor_seq=MAX(durable_floor_seq, ?)"
                    " WHERE channel_id=?",
                    (freed, dropped, floor, channel_id),
                )
            return seq, ring_id

        return await self._db.transact(_run)

    async def seat_head(self, channel_id: str) -> tuple[int, str] | None:
        """``(head_seq, ring_id)`` a new seat starts at — minting the ring
        id of a ring that holds no item yet (``append`` keeps it), so the
        seat's cursor and the items that follow name one ring. ``None``
        when the channel is gone."""

        def _run(conn) -> tuple[int, str] | None:
            conn.execute(
                "UPDATE gfs_channels SET ring_id=? WHERE channel_id=? AND ring_id IS NULL",
                (secrets.token_hex(8), channel_id),
            )
            row = conn.execute(
                "SELECT head_seq, ring_id FROM gfs_channels WHERE channel_id=?",
                (channel_id,),
            ).fetchone()
            if row is None:
                return None
            return int(row[0] or 0), str(row[1])

        return await self._db.transact(_run)

    async def state(self, channel_id: str) -> RingState | None:
        row = _as_dict(
            await self._db.fetchone(
                "SELECT head_seq, ring_id, durable_floor_seq,"
                " (SELECT MIN(seq) FROM gfs_channel_ring r"
                " WHERE r.channel_id = c.channel_id) AS oldest"
                " FROM gfs_channels c WHERE channel_id=?",
                (channel_id,),
            )
        )
        if not row:
            return None
        oldest = row.get("oldest")
        return RingState(
            head_seq=int(row.get("head_seq") or 0),
            ring_id=row.get("ring_id"),
            oldest_seq=int(oldest) if oldest is not None else None,
            durable_floor=int(row.get("durable_floor_seq") or 0),
        )

    async def fetch(
        self, channel_id: str, *, after_seq: int, max_items: int, max_bytes: int
    ) -> list[RingItem]:
        """Items with ``seq > after_seq``, oldest first, at most ``max_items``
        and about ``max_bytes`` (the first item always fits)."""
        # The page is cut on the stored sizes first, so a fetch never reads
        # more payload bytes than it sends.
        sizes = await self._db.fetchall(
            "SELECT seq, bytes FROM gfs_channel_ring WHERE channel_id=? AND seq>?"
            " ORDER BY seq LIMIT ?",
            (channel_id, after_seq, max_items),
        )
        last = None
        used = 0
        for raw in sizes:
            r = _as_dict(raw)
            if last is not None and used + int(r["bytes"]) > max_bytes:
                break
            used += int(r["bytes"])
            last = int(r["seq"])
        if last is None:
            return []
        rows = await self._db.fetchall(
            "SELECT seq, epoch, ring_class, payload, created_at FROM gfs_channel_ring"
            " WHERE channel_id=? AND seq>? AND seq<=? ORDER BY seq",
            (channel_id, after_seq, last),
        )
        out: list[RingItem] = []
        for raw in rows:
            r = _as_dict(raw)
            out.append(
                RingItem(
                    channel_id=channel_id,
                    seq=int(r["seq"]),
                    epoch=int(r["epoch"]),
                    ring_class=str(r["ring_class"]),
                    payload=str(r["payload"]),
                    created_at=int(r["created_at"]),
                )
            )
        return out

    async def heads_for_seats(
        self, instance_id: str
    ) -> list[tuple[str, int, str, int]]:
        """``(channel_id, head_seq, ring_id, pass_epoch)`` of every channel
        ``instance_id`` holds a seat on whose ring has an item — the caller
        keeps only the seats at an open epoch."""
        rows = await self._db.fetchall(
            "SELECT c.channel_id, c.head_seq, c.ring_id, cs.pass_epoch"
            " FROM gfs_channel_subscribers cs JOIN gfs_channels c USING (channel_id)"
            " JOIN client_instances ci ON ci.instance_id = cs.instance_id"
            " WHERE cs.instance_id=? AND c.ring_id IS NOT NULL AND c.head_seq > 0"
            " AND ci.status='active'",
            (instance_id,),
        )
        return [
            (
                str(r["channel_id"]),
                int(r["head_seq"]),
                str(r["ring_id"]),
                int(r["pass_epoch"]),
            )
            for r in map(_as_dict, rows)
        ]

    async def seat_epoch(self, channel_id: str, instance_id: str) -> int | None:
        row = _as_dict(
            await self._db.fetchone(
                "SELECT cs.pass_epoch FROM gfs_channel_subscribers cs"
                " JOIN client_instances ci ON ci.instance_id = cs.instance_id"
                " WHERE cs.channel_id=? AND cs.instance_id=? AND ci.status='active'",
                (channel_id, instance_id),
            )
        )
        return int(row["pass_epoch"]) if row else None

    async def seat_epochs(
        self, instance_id: str, channel_ids: tuple[str, ...]
    ) -> dict[str, int]:
        """``instance_id``'s seats among ``channel_ids`` (one read), with
        each seat's pass epoch."""
        if not channel_ids:
            return {}
        marks = ",".join("?" for _ in channel_ids)
        rows = await self._db.fetchall(
            "SELECT cs.channel_id, cs.pass_epoch FROM gfs_channel_subscribers cs"
            " JOIN client_instances ci ON ci.instance_id = cs.instance_id"
            f" WHERE cs.instance_id=? AND ci.status='active' AND cs.channel_id IN ({marks})",
            (instance_id, *channel_ids),
        )
        return {str(r["channel_id"]): int(r["pass_epoch"]) for r in map(_as_dict, rows)}

    async def expire(self, *, durable_before: int, ephemeral_before: int) -> int:
        """Drop items past their class's age; returns how many."""

        def _run(conn) -> int:
            # Bounded per transaction (the caller loops): a long pass under
            # BEGIN IMMEDIATE would stall the other nodes' writes.
            cur = conn.execute(
                "DELETE FROM gfs_channel_ring WHERE (channel_id, seq) IN ("
                " SELECT channel_id, seq FROM gfs_channel_ring"
                " WHERE (ring_class='durable' AND created_at<?)"
                " OR (ring_class='ephemeral' AND created_at<?) LIMIT ?)"
                " RETURNING channel_id, bytes, seq, ring_class",
                (durable_before, ephemeral_before, EXPIRE_BATCH),
            )
            freed: dict[str, list[int]] = {}
            n = 0
            for channel_id, size, seq, ring_class in cur.fetchall():
                acc = freed.setdefault(channel_id, [0, 0, 0])
                acc[0] += int(size)
                acc[2] += 1
                if ring_class == "durable":
                    acc[1] = max(acc[1], int(seq))
                n += 1
            for channel_id, (size, floor, rows) in freed.items():
                conn.execute(
                    "UPDATE gfs_channels SET ring_bytes=MAX(0, ring_bytes - ?),"
                    " ring_items=MAX(0, ring_items - ?),"
                    " durable_floor_seq=MAX(durable_floor_seq, ?) WHERE channel_id=?",
                    (size, rows, floor, channel_id),
                )
            return n

        return await self._db.transact(_run)

    async def total_bytes(self) -> int:
        row = _as_dict(
            await self._db.fetchone(
                "SELECT COALESCE(SUM(ring_bytes), 0) AS n FROM gfs_channels"
            )
        )
        return int(row.get("n") or 0)

    async def trim_to_cap(self, *, cap: int, batch: int = 256) -> int:
        """Fair eviction under the server cap: while all rings hold more than
        ``cap`` bytes, cut the biggest ``batch`` rings down to one common
        level (a water level: every ring above it loses its oldest items,
        none below it is touched), so the cut is shared by the biggest
        rings instead of emptying one. Returns the bytes freed."""

        def _run(conn) -> int:
            total = int(
                conn.execute(
                    "SELECT COALESCE(SUM(ring_bytes), 0) FROM gfs_channels"
                    " WHERE ring_bytes > 0"
                ).fetchone()[0]
            )
            excess = total - cap
            if excess <= 0:
                return 0
            rows = conn.execute(
                "SELECT channel_id, ring_bytes FROM gfs_channels WHERE ring_bytes > 0"
                " ORDER BY ring_bytes DESC LIMIT ?",
                (batch + 1,),
            ).fetchall()
            # The ring just past the batch bounds the level from below: no
            # ring in the batch is cut below one we do not look at.
            floor_size = int(rows[batch][1]) if len(rows) > batch else 0
            rows = rows[:batch]
            sizes = [int(r[1]) for r in rows]
            # The highest level L with sum(max(0, size - L)) >= excess.
            level = 0
            for k in range(1, len(sizes) + 1):
                candidate = sizes[k - 1]
                above = sum(sz - candidate for sz in sizes[:k])
                if above >= excess:
                    level = candidate
                    break
                nxt = sizes[k] if k < len(sizes) else floor_size
                if sum(sz - nxt for sz in sizes[:k]) >= excess:
                    level = max(nxt, (sum(sizes[:k]) - excess) // k)
                    break
            else:
                # Even down to the next ring the batch is not enough: cut
                # the batch to it; the caller's next pass goes on.
                level = floor_size
            freed_total = 0
            for (channel_id, ring_bytes), size in zip(rows, sizes, strict=True):
                if size <= level:
                    break
                goal = size - level
                freed = 0
                dropped = 0
                floor = 0
                emptied = False
                while freed < goal:
                    oldest = conn.execute(
                        "SELECT seq, bytes, ring_class FROM gfs_channel_ring"
                        " WHERE channel_id=? ORDER BY seq LIMIT 256",
                        (channel_id,),
                    ).fetchall()
                    if not oldest:
                        emptied = True
                        break
                    for seq, nbytes, ring_class in oldest:
                        conn.execute(
                            "DELETE FROM gfs_channel_ring WHERE channel_id=? AND seq=?",
                            (channel_id, seq),
                        )
                        freed += int(nbytes)
                        dropped += 1
                        if ring_class == "durable":
                            floor = max(floor, int(seq))
                        if freed >= goal:
                            break
                # A ring with no rows left holds 0 bytes, whatever the
                # counter said (a drifted counter never starves the cap).
                conn.execute(
                    "UPDATE gfs_channels SET"
                    " ring_bytes=CASE WHEN ? THEN 0 ELSE MAX(0, ring_bytes - ?) END,"
                    " ring_items=CASE WHEN ? THEN 0 ELSE MAX(0, ring_items - ?) END,"
                    " durable_floor_seq=MAX(durable_floor_seq, ?) WHERE channel_id=?",
                    (int(emptied), freed, int(emptied), dropped, floor, channel_id),
                )
                freed = max(freed, 1) if emptied else freed
                freed_total += freed
            return freed_total

        return await self._db.transact(_run)

    async def set_channel_ring(self, instance_id: str, on: bool) -> None:
        await self._db.enqueue(
            "UPDATE client_instances SET channel_ring=? WHERE instance_id=?"
            " AND channel_ring<>?",
            (int(on), instance_id, int(on)),
        )
