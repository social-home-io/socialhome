"""Backup / export — admin-only household snapshot.

The export is a tar.gz containing:

* ``manifest.json``         — schema version, instance id, export timestamp.
* ``tables/{name}.json``    — every row of every user-data table as JSON.
  Identity / KEK material is **excluded**, but the archive holds every
  member's household data — DMs, private albums, child-protection records:
  it is confidential, like the data directory itself.
* ``media/...``             — every file under ``config.media_path`` is
  added with its relative path preserved.

Restore (:meth:`BackupService.restore`) is a destructive operation: it
refuses to run unless the target DB is empty (no users), to avoid an
admin nuking a populated household by mistake. The rows go in as one
transaction together with the ``backup.restored_at`` marker, so a restore
that stops part-way leaves the household empty and can be retried.
"""

from __future__ import annotations

import asyncio
import base64
import io
import logging
import math
import sqlite3
import tarfile
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

import aiofiles.os
import orjson

from ..db import AsyncDatabase
from ..domain.picture_hash import clean_picture_hash
from ..utils.timezones import canonical_event_bound
from .recovery_kit_service import TRUST_TABLES

log = logging.getLogger(__name__)

#: Tables whose ``picture_hash`` the DB guards (migration 0098) — restore
#: cleans the column so an old backup's bad hash can't drop the whole row.
#: Tables whose ``start_dt`` / ``end_dt`` migration 0100 keeps tz-aware.
_CALENDAR_BOUND_TABLES: frozenset[str] = frozenset(
    {"calendar_events", "space_calendar_events"}
)

_PICTURE_HASH_TABLES: frozenset[str] = frozenset(
    {"users", "remote_users", "space_members"}
)

#: Coordinate columns a restore rounds to 4 dp.
_COORD_COLUMNS: dict[str, tuple[str, ...]] = {
    "household_zones": ("latitude", "longitude"),
    "space_zones": ("latitude", "longitude"),
    "spaces": ("lat", "lon"),
}

#: Insert passes per table: a reply listed before the comment it answers
#: goes in on a later pass. A dump lists rows in rowid order (parents
#: first), so one pass is the rule; the cap bounds a crafted archive.
_MAX_PASSES = 3

#: Reminders a restore marks sent when their time already passed.
_REMINDER_TABLE = "space_calendar_rsvp_reminders"


# ─── What's safe to export ────────────────────────────────────────────────

#: Tables included in the export, in **restore order**: restore inserts them
#: in this order with foreign keys on, so every parent comes before its
#: children. A parent in the Recovery Kit's trust layer (``remote_instances``,
#: ``spaces``) is restored by the kit first; a ``SET NULL`` reference to a
#: table the backup leaves out (``space_posts.bot_id``) is cleared on
#: restore. Every table of the schema is in exactly one of this tuple,
#: :data:`NEVER_EXPORT` or :data:`SKIPPED_TABLES` — a test holds the three
#: to the migrated schema so a renamed or new table can't silently drop out.
EXPORTABLE_TABLES: tuple[str, ...] = (
    # People and the household.
    "users",
    "user_profile_pictures",
    "remote_users",  # FK remote_instances — needs the Recovery Kit first
    "peer_user_visibility",  # FK remote_instances — same
    "user_blocks",
    "user_follows",
    "user_aliases",
    "cp_guardians",
    "cp_minor_blocks",
    "guardian_audit_log",
    "minor_space_memberships_audit",
    "preferences",
    "household_theme",
    "household_zones",
    "household_instance_bans",
    "blocked_discover_instances",
    "content_reports",
    # Highlights before feed posts (``feed_posts.linked_highlight_id``).
    "highlights",
    "highlight_frames",
    "highlight_frame_reactions",
    "highlight_frame_views",
    "highlight_stamps",
    "feed_posts",
    "post_comments",
    "saved_posts",
    "feed_read_positions",
    "polls",
    "poll_options",
    "poll_votes",
    "schedule_poll_meta",
    "schedule_slots",
    "schedule_responses",
    "moments",
    "moment_hashtags",
    "moment_reactions",
    "moment_reaction_removals",
    "moment_saves",
    # Spaces and their content.
    "spaces",
    "space_members",
    "space_remote_members",
    "space_aliases",
    "space_bans",
    "space_instance_bans",
    "space_covers",
    "space_icons",
    "space_member_profile_pictures",
    # Where a space file not fetched yet lives (0142) — a picture first
    # viewed after the restore is found through it.
    "space_media_refs",
    "space_author_profiles",
    "space_themes",
    "space_links",
    "space_notif_prefs",
    "pinned_sidebar_spaces",
    "hidden_public_spaces",
    "space_posts",
    "space_post_comments",
    "space_polls",
    "space_poll_options",
    "space_poll_votes",
    "space_schedule_poll_meta",
    "space_schedule_slots",
    "space_schedule_responses",
    "space_moderation_queue",
    "space_calendar_events",
    "space_calendar_rsvps",
    "space_calendar_rsvp_reminders",
    "space_task_lists",
    "space_tasks",
    "space_pages",
    "space_page_snapshots",
    "space_timetables",
    "space_zones",
    "stickies",
    "bazaar_listings",
    "bazaar_bids",
    "bazaar_offers",
    # A listing's questions and answers (v_75) — after its listing (FK).
    "bazaar_listing_faq",
    "saved_bazaar_listings",
    # Conversations after bazaar listings (``conversations.bazaar_listing_id``).
    "conversations",
    "conversation_members",
    "conversation_remote_members",
    "conversation_messages",
    "message_reactions",
    "call_sessions",
    # Household planning.
    "task_lists",
    "tasks",
    "task_comments",
    "task_attachments",
    "timetables",
    "calendars",
    "calendar_events",
    "calendar_event_rsvps",
    "pages",
    "page_edit_history",
    "shopping_stores",
    "shopping_list_items",
    "gallery_albums",
    "gallery_items",
    "gallery_album_audience",
    "gallery_favourites",
    "post_drafts",
    "notifications",
)

#: Tables whose names appear in the export but must NEVER appear on the
#: wire. The export will refuse to add them even if the caller passes
#: them through — defence-in-depth against future changes.
NEVER_EXPORT: frozenset[str] = frozenset(
    {
        "instance_identity",
        "space_keys",
        "moment_public_keys",  # KEK-wrapped public-moment content keys (v_62)
        "moment_public_shares",  # KEK-wrapped per-moment share-link keys
        "pending_pairings",
        "remote_instances",  # contains KEK-wrapped session keys
        "api_tokens",  # token hashes — useless out of context but still secret
        "platform_tokens",
        "platform_users",  # password hashes
        "password_reset_tokens",
        "push_subscriptions",
        "space_bots",  # bot token hashes
        "space_calendar_feed_tokens",  # the token IS the .ics feed auth
        "space_invite_tokens",  # bearer invite tokens
        "highlight_public_tokens",
    }
)

#: Tables a backup leaves out on purpose — no secret, but nothing a restore
#: should bring back: transport and sync state the household rebuilds after
#: reconnecting, caches of other households' data, in-flight work, logs, and
#: the instance's own bookkeeping.
SKIPPED_TABLES: frozenset[str] = frozenset(
    {
        # Federation transport, routing and sync state.
        "federation_outbox",
        "federation_outbox_payloads",
        "federation_replay_cache",
        "dm_relay_seen",
        "dm_media_outbox",
        "space_media_outbox",
        "space_item_outbox",
        "space_instances",
        "space_sync_pages",
        "conversation_relay_paths",
        "conversation_delivery_state",
        "conversation_message_gaps",
        "conversation_sender_sequences",
        "pairing_relay",
        "network_discovery",
        "peer_gfs_routes",
        "peer_space_directory",
        "gfs_connections",
        "gfs_channel_withdrawals",
        "gfs_space_publications",
        "gfs_withdrawn_listings",
        "moment_public_follows",
        "moment_public_registrations",
        "public_space_cache",
        "public_space_join_pins",
        # Live or other households' state.
        "presence",
        "remote_presence",
        "space_remote_member_locations",
        # In-flight requests, sessions and jobs.
        "pending_federated_rsvps",
        "space_join_requests",
        "space_invitations",
        "space_admin_proposals",
        "space_admin_proposal_votes",
        "local_area_attempts",
        "app_engine_state",
        "app_group_held",
        "app_group_sessions",
        "app_pending_sessions",
        "media_transcode_jobs",
        # App installs: their bundles live outside the media dir, so the
        # archive can't bring them back — reinstall from the catalog.
        "installed_apps",
        "app_kv",
        "task_deadline_notifications",
        # Logs and telemetry.
        "auth_audit_log",
        "call_quality_samples",
        # The instance's own bookkeeping, and the full-text index (derived;
        # the gallery's triggers refill their part on restore, and a
        # restored copy would duplicate it) with its FTS5 shadow tables.
        "instance_config",
        "sync_seq_counter",  # restored rows take fresh sync_seq numbers
        "schema_version",
        "search_index",
        "search_index_config",
        "search_index_content",
        "search_index_data",
        "search_index_docsize",
        "search_index_idx",
    }
)

#: A ``bytes`` (BLOB) value in a table dump is written as this one-key
#: object — JSON has no bytes type — and turned back into bytes on restore.
_BYTES_KEY = "$b64"

_NOT_EMPTY = (
    "refusing to restore: target database already has users; "
    "wipe the data dir first to restore"
)

#: instance_config key recording when a backup was last restored (v_44).
BACKUP_RESTORED_AT_KEY = "backup.restored_at"


# ─── Errors ──────────────────────────────────────────────────────────────


class BackupError(Exception):
    """Base error class for backup operations."""


class BackupRestoreNotEmpty(BackupError):
    """Restore was attempted on a non-empty database."""


# ─── Service ─────────────────────────────────────────────────────────────


@dataclass(slots=True, frozen=True)
class BackupManifest:
    schema_version: int
    instance_id: str
    exported_at: str
    table_names: list[str]


class BackupService:
    """Stream a tar.gz of the household DB + media files.

    Parameters
    ----------
    db:
        Open AsyncDatabase.
    media_path:
        Directory of uploaded media to include verbatim.
    schema_version:
        Recorded in the manifest. The migration runner tracks the same
        number — restore checks they match.
    """

    __slots__ = ("_db", "_media_path", "_schema_version")

    def __init__(
        self,
        db: AsyncDatabase,
        media_path: str | Path,
        *,
        schema_version: int = 1,
    ) -> None:
        self._db = db
        self._media_path = Path(media_path)
        self._schema_version = schema_version

    # ─── Export ───────────────────────────────────────────────────────────

    async def export_to_bytes(self) -> bytes:
        """Build the export tarball entirely in memory.

        Returns the raw bytes — appropriate for small households. For
        very large exports the route handler can stream to disk via
        :meth:`export_to_path`.
        """
        manifest_payload, table_payloads = await self._collect_export_payloads()
        return await asyncio.to_thread(
            self._build_tarball_bytes, manifest_payload, table_payloads
        )

    async def export_to_path(self, target: str | Path) -> Path:
        target_path = Path(target)
        await aiofiles.os.makedirs(target_path.parent, exist_ok=True)
        manifest_payload, table_payloads = await self._collect_export_payloads()
        await asyncio.to_thread(
            self._build_tarball_to_path,
            target_path,
            manifest_payload,
            table_payloads,
        )
        return target_path

    async def _collect_export_payloads(
        self,
    ) -> tuple[bytes, list[tuple[str, bytes]]]:
        """Gather manifest + per-table JSON via async DB reads.

        The actual tar.gz writes happen in :meth:`_build_tarball_bytes`
        or :meth:`_build_tarball_to_path` — both run inside
        ``asyncio.to_thread`` because tarfile + gzip are sync CPU work.
        """
        instance_row = await self._db.fetchone(
            "SELECT instance_id FROM instance_identity WHERE id='self'",
        )
        instance_id = instance_row["instance_id"] if instance_row else "unknown"

        manifest = BackupManifest(
            schema_version=self._schema_version,
            instance_id=instance_id,
            exported_at=datetime.now(UTC).isoformat(),
            table_names=list(EXPORTABLE_TABLES),
        )
        manifest_payload = orjson.dumps(
            {
                "schema_version": manifest.schema_version,
                "instance_id": manifest.instance_id,
                "exported_at": manifest.exported_at,
                "table_names": manifest.table_names,
            },
            option=orjson.OPT_INDENT_2,
        )

        table_payloads: list[tuple[str, bytes]] = []
        for table in EXPORTABLE_TABLES:
            if table in NEVER_EXPORT:
                continue
            rows = await self._dump_table(table)
            table_payloads.append(
                (table, orjson.dumps(rows, default=_encode_bytes)),
            )
        return manifest_payload, table_payloads

    def _build_tarball_bytes(
        self,
        manifest_payload: bytes,
        table_payloads: list[tuple[str, bytes]],
    ) -> bytes:
        buf = io.BytesIO()
        self._write_tar_sync(buf, manifest_payload, table_payloads)
        return buf.getvalue()

    def _build_tarball_to_path(
        self,
        target_path: Path,
        manifest_payload: bytes,
        table_payloads: list[tuple[str, bytes]],
    ) -> None:
        with target_path.open("wb") as fp:
            self._write_tar_sync(fp, manifest_payload, table_payloads)

    def _write_tar_sync(
        self,
        fp,
        manifest_payload: bytes,
        table_payloads: list[tuple[str, bytes]],
    ) -> None:
        with tarfile.open(fileobj=fp, mode="w:gz") as tar:
            self._tar_add_bytes(tar, "manifest.json", manifest_payload)
            for table, payload in table_payloads:
                self._tar_add_bytes(tar, f"tables/{table}.json", payload)
            self._tar_add_media(tar)

    async def _dump_table(self, table: str) -> list[dict]:
        # No try/except: a table that can't be read fails the backup loudly
        # instead of shipping an archive without it (a schema-guard test
        # keeps every listed table real).
        rows = await self._db.fetchall(f"SELECT * FROM {table}")
        return [dict(r) for r in rows]

    def _tar_add_media(self, tar: tarfile.TarFile) -> None:
        if not self._media_path.exists():
            return
        for path in self._media_path.rglob("*"):
            if path.is_file():
                arcname = "media/" + str(path.relative_to(self._media_path))
                tar.add(path, arcname=arcname, recursive=False)

    @staticmethod
    def _tar_add_bytes(tar: tarfile.TarFile, name: str, payload: bytes) -> None:
        info = tarfile.TarInfo(name=name)
        info.size = len(payload)
        info.mtime = int(datetime.now(UTC).timestamp())
        tar.addfile(info, io.BytesIO(payload))

    # ─── Restore ──────────────────────────────────────────────────────────

    async def restore_from_bytes(self, blob: bytes) -> None:
        """Restore from a tarball. Refuses if DB already has users."""
        await self._guard_db_is_empty()

        # Sync, CPU-bound phase: decompress the gzip stream and pull
        # every table + media member out of the tarball into memory.
        manifest_payload, table_payloads, media_files = await asyncio.to_thread(
            self._read_restore_tar, blob
        )

        manifest = orjson.loads(manifest_payload)
        if int(manifest.get("schema_version", -1)) != self._schema_version:
            raise BackupError(
                f"schema_version mismatch: backup={manifest.get('schema_version')!r} "
                f"current={self._schema_version}"
            )

        # Parents first, whatever order the archive lists its members in.
        # Every table is read and checked before the first row goes in: a
        # malformed archive is refused whole, never half-restored.
        order = {t: i for i, t in enumerate(EXPORTABLE_TABLES)}
        tables: list[tuple[str, list[dict]]] = []
        for table, payload in sorted(table_payloads, key=lambda tp: order[tp[0]]):
            try:
                rows = orjson.loads(payload)
            except orjson.JSONDecodeError as exc:
                raise BackupError(f"tables/{table}.json is not JSON") from exc
            if not isinstance(rows, list) or not all(isinstance(r, dict) for r in rows):
                raise BackupError(f"tables/{table}.json is not a list of rows")
            tables.append((table, rows))
        # Sync, I/O-bound phase: the media files go onto disk first — a file
        # without its row is harmless, and a retry rewrites it. Accepted: an
        # import that then loses the in-transaction emptiness check to a
        # concurrent one may have overwritten a same-named file (admin-only,
        # into an empty household, and it takes a name collision).
        if media_files:
            await asyncio.to_thread(self._write_restore_media, media_files)
        restored_at = datetime.now(UTC).isoformat()

        def _run(conn: sqlite3.Connection) -> None:
            # Again inside the transaction: two imports that both passed the
            # first check must not merge into one household.
            if conn.execute("SELECT 1 FROM users LIMIT 1").fetchone() is not None:
                raise BackupRestoreNotEmpty(_NOT_EMPTY)
            for table, rows in tables:
                self._import_table(conn, table, rows, restored_at)
            _apply_user_rules(conn)
            # A restore that brought back no person (none in the archive, or
            # each one refused) is no restore: marked, the still-empty
            # household would be set up anew and judged as backed up.
            if conn.execute("SELECT 1 FROM users LIMIT 1").fetchone() is None:
                raise BackupError("backup restored no person")
            # v_44 — the restored ``spaces`` rows may name an authority key
            # (and epoch) the space's members have since moved past. Record
            # the restore so the next boot rotates every hosted space with an
            # authority history (``RecoveryReconnectService``), and so a
            # Recovery Kit household counts as backed-up from here on
            # (``restored_from_kit_alone``).
            conn.execute(
                "INSERT INTO instance_config(key,value) VALUES(?,?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (BACKUP_RESTORED_AT_KEY, restored_at),
            )

        # Every row and the marker in ONE transaction (as the Recovery Kit's
        # trust rows): a restore that stops part-way — an error, a crash —
        # leaves the household as empty and unmarked as before, so it can
        # be retried and nothing reads half the rows as a restored backup.
        # A refused or unbindable row is still skipped on its own (a
        # failed statement leaves the transaction open); any other SQLite
        # error rolls the whole import back. Reads wait while this runs —
        # acceptable, as a restore only goes into an empty household.
        await self._db.transact(_run)

    def _read_restore_tar(
        self,
        blob: bytes,
    ) -> tuple[bytes, list[tuple[str, bytes]], list[tuple[str, bytes]]]:
        """Parse the restore tarball and pull every member into memory.

        Returns ``(manifest_payload, table_payloads, media_files)`` where
        media_files holds ``(relative_path, bytes)`` tuples ready to be
        written under ``self._media_path``.
        """
        with tarfile.open(fileobj=io.BytesIO(blob), mode="r:gz") as tar:
            members = {m.name: m for m in tar.getmembers()}
            manifest_member = members.get("manifest.json")
            if manifest_member is None:
                raise BackupError("Backup missing manifest.json")
            data = tar.extractfile(manifest_member)
            if data is None:
                raise BackupError("Could not read manifest.json")
            manifest_payload = data.read()

            table_payloads: list[tuple[str, bytes]] = []
            for name, member in members.items():
                if not name.startswith("tables/") or not name.endswith(".json"):
                    continue
                if name == "manifest.json":
                    continue
                table = name[len("tables/") : -len(".json")]
                if table in NEVER_EXPORT:
                    log.warning("backup: skipping %s (in NEVER_EXPORT)", table)
                    continue
                if table not in EXPORTABLE_TABLES:
                    log.debug("backup: skipping unknown table %s", table)
                    continue
                fobj = tar.extractfile(member)
                if fobj is None:
                    continue
                table_payloads.append((table, fobj.read()))

            media_files: list[tuple[str, bytes]] = []
            for name, member in members.items():
                if not name.startswith("media/") or not member.isfile():
                    continue
                fobj = tar.extractfile(member)
                if fobj is None:
                    continue
                media_files.append((name[len("media/") :], fobj.read()))

        return manifest_payload, table_payloads, media_files

    def _write_restore_media(
        self,
        media_files: list[tuple[str, bytes]],
    ) -> None:
        root = self._media_path.resolve()
        for rel_name, payload in media_files:
            try:
                target = (root / rel_name).resolve()
            except OSError, ValueError:
                log.warning("backup: skipping media with a bad name: %r", rel_name)
                continue
            if target == root or not target.is_relative_to(root):
                # ``media/../x`` or an absolute name: never outside the dir.
                log.warning(
                    "backup: skipping media outside the media dir: %r", rel_name
                )
                continue
            try:
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(payload)
            except OSError as exc:
                log.warning("backup: could not restore media %r: %s", rel_name, exc)

    async def _guard_db_is_empty(self) -> None:
        row = await self._db.fetchone("SELECT COUNT(*) AS n FROM users")
        if row and int(row["n"]) > 0:
            raise BackupRestoreNotEmpty(_NOT_EMPTY)

    @staticmethod
    def _import_table(
        conn: sqlite3.Connection, table: str, rows: list[dict], now_iso: str
    ) -> None:
        """Insert *rows* into *table* on the restore's transaction."""
        if not rows:
            return
        info = conn.execute(f"PRAGMA table_info({table})").fetchall()
        types = {r["name"]: (r["type"] or "").upper() for r in info}
        # Column names come from the archive: only the table's own columns
        # go into the statement (a crafted key is never SQL).
        keys = list(dict.fromkeys(k for row in rows for k in row))
        cols = [c for c in keys if c in types]
        unknown = sorted(set(keys) - set(types))
        if unknown:
            log.warning("backup: %s — ignoring unknown columns %s", table, unknown)
        if not cols:
            return
        blob_cols = frozenset(c for c in cols if types[c] == "BLOB")
        # A ``SET NULL`` reference to a table no restore brings back (a
        # space post's bot) is cleared, so the row itself isn't lost.
        cleared = BackupService._dangling_set_null_columns(conn, table)
        placeholders = ", ".join("?" for _ in cols)
        col_list = ", ".join(cols)
        sql = f"INSERT OR IGNORE INTO {table}({col_list}) VALUES({placeholders})"
        pending = rows
        passes = 0
        failed: list[tuple[dict, Exception]] = []
        while pending and passes < _MAX_PASSES:
            passes += 1
            failed = []
            for row in pending:
                try:
                    clean = _restored_row(table, row, blob_cols, cleared, now_iso)
                    cur = conn.execute(sql, tuple(clean.get(c) for c in cols))
                    if table == "users" and cur.rowcount == 0:
                        # ``OR IGNORE`` drops a duplicate or a CHECK-refused
                        # person without an error: say so.
                        log.warning("backup: a users row was not restored")
                except (
                    # The row itself: refused by a constraint or trigger, or
                    # a cell SQLite can't bind or hold. A transient error
                    # (I/O, disk full, locked) is none of these: it rolls
                    # the whole import back instead of losing a row.
                    sqlite3.IntegrityError,
                    sqlite3.ProgrammingError,
                    sqlite3.DataError,
                    ValueError,
                    TypeError,
                    OverflowError,
                ) as exc:
                    failed.append((row, exc))
            # A reply before the comment it answers (a self-reference) goes
            # in on the next pass; stop once a pass adds nothing.
            if len(failed) == len(pending):
                break
            pending = [row for row, _ in failed]
        for _row, error in failed:
            log.warning("backup: row import failed for %s: %s", table, error)

    @staticmethod
    def _dangling_set_null_columns(
        conn: sqlite3.Connection, table: str
    ) -> tuple[str, ...]:
        """Columns of *table* that reference, ``ON DELETE SET NULL``, a table
        neither the backup nor the Recovery Kit restores."""
        restored = set(EXPORTABLE_TABLES) | set(TRUST_TABLES)
        fks = conn.execute(f"PRAGMA foreign_key_list({table})").fetchall()
        return tuple(
            fk["from"]
            for fk in fks
            if fk["table"] not in restored and fk["on_delete"] == "SET NULL"
        )


def _apply_user_rules(conn: sqlite3.Connection) -> None:
    """Bring restored ``users`` rows to the rules migration 0166 repairs, so
    a pre-0166 archive can't restore what the live schema refuses: one
    definition of active (no ``state='active'`` row still marked deleted),
    and no protected admin — demoted where another usable admin exists,
    otherwise its protection lifted (as ``disable_protection`` does)."""
    conn.execute(
        "UPDATE users SET deleted_at = NULL, grace_until = NULL"
        " WHERE state = 'active' AND deleted_at IS NOT NULL"
    )
    usable = (
        "is_admin = 1 AND child_protection_enabled = 0"
        " AND state = 'active' AND deleted_at IS NULL"
    )
    has_usable_admin = conn.execute(
        f"SELECT 1 FROM users WHERE {usable} LIMIT 1"
    ).fetchone()
    if has_usable_admin is None:
        lift = (
            "is_admin = 1 AND child_protection_enabled = 1"
            " AND state = 'active' AND deleted_at IS NULL"
        )
        lifted = _usernames(conn, lift)
        conn.execute(
            "UPDATE users SET child_protection_enabled = 0, is_minor = 0,"
            f" declared_age = NULL WHERE {lift}"
        )
        if lifted:
            log.warning(
                "backup: protection lifted for %s — a protected account is "
                "not an admin, and no other admin was restored",
                ", ".join(lifted),
            )
    demote = "is_admin = 1 AND child_protection_enabled = 1"
    demoted = _usernames(conn, demote)
    conn.execute(f"UPDATE users SET is_admin = 0 WHERE {demote}")
    if demoted:
        log.warning(
            "backup: %s demoted — a protected account is not an admin",
            ", ".join(demoted),
        )
    if conn.execute(f"SELECT 1 FROM users WHERE {usable} LIMIT 1").fetchone() is None:
        log.warning(
            "backup: the restored household has no usable admin. On Home "
            "Assistant OS the HA owner is made an admin again at the next "
            "start; elsewhere nobody can manage the household — wipe the "
            "data directory and restore a backup taken while it had an "
            "active, unprotected admin"
        )


def _usernames(conn: sqlite3.Connection, where: str) -> list[str]:
    return [
        r["username"]
        for r in conn.execute(f"SELECT username FROM users WHERE {where} ORDER BY 1")
    ]


def _encode_bytes(value: object) -> dict[str, str]:
    """orjson ``default``: a BLOB cell becomes ``{"$b64": "..."}``."""
    if isinstance(value, bytes | bytearray | memoryview):
        return {_BYTES_KEY: base64.b64encode(bytes(value)).decode("ascii")}
    raise TypeError(f"unserialisable {type(value).__name__}")


def _restored_row(
    table: str,
    row: dict,
    blob_cols: frozenset[str],
    cleared: tuple[str, ...],
    now_iso: str,
) -> dict:
    """One archived row brought to the shape the schema takes now. Raises on
    a cell that can't be (the caller logs the row and goes on)."""
    row = dict(row)
    for col in blob_cols:
        value = row.get(col)
        if isinstance(value, dict):
            if set(value) != {_BYTES_KEY} or not isinstance(value[_BYTES_KEY], str):
                raise ValueError(f"{col}: not a {_BYTES_KEY} cell")
            row[col] = base64.b64decode(value[_BYTES_KEY], validate=True)
    if table in _CALENDAR_BOUND_TABLES and "start_dt" in row:
        # A backup from before migration 0100 can carry a date-only /
        # offset-less bound the DB's trigger now refuses; bring it to the
        # column's shape with the migration's rules.
        tz = row.get("tz")
        row["start_dt"] = canonical_event_bound(
            row.get("start_dt"), tz=tz, is_end=False
        )
        row["end_dt"] = canonical_event_bound(row.get("end_dt"), tz=tz, is_end=True)
    if table in _PICTURE_HASH_TABLES and "picture_hash" in row:
        # A backup from before migration 0098 can carry a hash the DB's
        # trigger now refuses; drop the hash, never the row.
        row["picture_hash"] = clean_picture_hash(row.get("picture_hash"))
    for col in _COORD_COLUMNS.get(table, ()):
        if row.get(col) is not None:
            # Coordinates are 4 dp everywhere (CLAUDE.md), an archive's too.
            value = round(float(row[col]), 4)
            limit = 90 if col in ("latitude", "lat") else 180
            if not math.isfinite(value) or abs(value) > limit:
                raise ValueError(f"{col}: {value} is no coordinate")
            row[col] = value
    if (
        table == _REMINDER_TABLE
        and row.get("sent_at") is None
        and str(row.get("fire_at") or "") <= now_iso
    ):
        # A reminder whose time passed while the household was down would
        # all fire at once on restore, for events long over.
        row["sent_at"] = now_iso
    for col in cleared:
        row[col] = None
    return row
