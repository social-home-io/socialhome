"""DataExportService — per-user GDPR-style data export (§25.8.7).

A user requests their own data; the service walks every table that
references their ``user_id`` (or ``username``) and returns a single
JSON blob (admins can also request another user's export for legal
process — gated at the route layer).

This is *not* the household backup (:class:`BackupService`) — that
captures the whole instance state for restore. Data export is
user-scoped and intentionally lossy: it returns only rows that
belong to or were authored by the specified user.
"""

from __future__ import annotations

import base64
import logging
from dataclasses import dataclass
from datetime import UTC, datetime

import orjson

from ..db import AsyncDatabase
from ..domain.errors import NotFoundError
from ..repositories.gallery_repo import ALBUM_VISIBLE_TO_SQL

log = logging.getLogger(__name__)


# ─── What gets exported ──────────────────────────────────────────────────

#: Tables and the column linking each row to a user_id. Order matches
#: the order the user encounters surfaces in the UI — feed first,
#: then DMs, then planning, then media.
#: Fields scrubbed from every exported row. These are either cryptographic
#: secrets (useless to the subject, dangerous if leaked) or structural
#: hashes that do not reveal anything the subject didn't already know.
_SCRUB_FIELDS: frozenset[str] = frozenset(
    {
        "password_hash",
        "identity_private_key",
        "routing_secret",
        "private_key",
        "session_key",
        "auth_secret",
        "p256dh",
        "token_hash",
        # A push endpoint is a SENSITIVE_FIELDS capability URL.
        "endpoint",
    }
)


#: Per-table extra scrubs: fields of the subject's own row that are about
#: somebody else. A moderation item's ``current_snapshot`` holds the OTHER
#: author's item the subject edited / deleted; ``reviewed_by`` names the
#: moderator. The subject keeps their own ``payload_json``.
_TABLE_SCRUB_FIELDS: dict[str, frozenset[str]] = {
    "space_moderation_queue": frozenset({"current_snapshot", "reviewed_by"}),
    # Who handled the subject's report is the moderator's business.
    "content_reports": frozenset({"resolved_by", "sole_reviewer_user_id"}),
    # Who last edited, locked, asked to delete or deleted a page the subject
    # created, and who moderated their post, are other people's actions.
    "pages": frozenset(
        {
            "last_editor_user_id",
            "locked_by",
            "delete_requested_by",
            "delete_approved_by",
        }
    ),
    "space_pages": frozenset(
        {
            "last_editor_user_id",
            "locked_by",
            "delete_requested_by",
            "delete_approved_by",
            "deleted_by",
        }
    ),
    "space_posts": frozenset({"moderated_by"}),
    "peer_user_visibility": frozenset({"set_by"}),
}

#: Tables only the subject's own export carries. Someone else's export (a
#: household admin's of a member) leaves out the subject's drafts, live
#: location, private nicknames, app storage, reading marks and highlights
#: (their audience is chosen per person) — like the private albums (D7).
_SELF_ONLY_TABLES: frozenset[str] = frozenset(
    {
        "post_drafts",
        "presence",
        "user_aliases",
        "highlights",
        "highlight_frames",
        "highlight_frame_reactions",
        "highlight_frame_views",
        "feed_read_positions",
    }
)


def _scrub(row: dict, table: str = "") -> dict:
    """Drop the scrubbed fields — and every KEK-wrapped ``*private_key``
    column (``users.user_identity_private_key``, …) whatever its name."""
    drop = _SCRUB_FIELDS | _TABLE_SCRUB_FIELDS.get(table, frozenset())
    return {
        k: v for k, v in row.items() if k not in drop and not k.endswith("private_key")
    }


#: Notification types that can be about a household album.
_GALLERY_NOTIF_TYPES: frozenset[str] = frozenset(
    {"gallery_added", "gallery_shared", "gallery_album_trashed"}
)


def _about_hidden(table: str, row: dict, hidden: frozenset[str]) -> bool:
    """Whether an export *row* belongs to (or tells of) a private album the
    viewer can't see: the album itself, a photo in it, or a gallery
    notification that names it (its link or object key)."""
    if table == "gallery_albums":
        return row.get("id") in hidden
    if table == "gallery_items":
        return row.get("album_id") in hidden
    if table == "gallery_favourites":
        return row.get("item_id") in hidden
    if table == "notifications" and row.get("type") in _GALLERY_NOTIF_TYPES:
        text = " ".join(str(v) for v in row.values() if isinstance(v, str))
        return any(album_id in text for album_id in hidden)
    return False


#: The subject's own name, for the tables that link a person by username.
_OWN_USERNAME = "(SELECT username FROM users WHERE user_id = ?)"
_OWN_FEED_POSTS = "(SELECT id FROM feed_posts WHERE author = ?)"

#: Every table holding the subject's own rows, and the clause that picks
#: exactly those rows (each ``?`` is bound to the subject's ``user_id``).
#: A test runs every query against the migrated schema, and makes every
#: table with a person column appear here or in :data:`NOT_IN_USER_EXPORT`.
EXPORTABLE_QUERIES: tuple[tuple[str, str], ...] = (
    # Profile and household-wide personal settings.
    ("users", "WHERE user_id = ?"),
    ("user_profile_pictures", "WHERE user_id = ?"),
    ("user_blocks", "WHERE blocker_user_id = ?"),
    ("user_follows", "WHERE follower_user_id = ?"),
    ("user_aliases", "WHERE viewer_user_id = ?"),
    ("peer_user_visibility", "WHERE user_id = ?"),
    ("presence", f"WHERE username = {_OWN_USERNAME}"),
    # Feed.
    ("feed_posts", "WHERE author = ?"),
    ("post_comments", "WHERE author = ?"),
    ("polls", f"WHERE post_id IN {_OWN_FEED_POSTS}"),
    ("poll_options", f"WHERE post_id IN {_OWN_FEED_POSTS}"),
    ("schedule_poll_meta", f"WHERE post_id IN {_OWN_FEED_POSTS}"),
    ("schedule_slots", f"WHERE post_id IN {_OWN_FEED_POSTS}"),
    ("poll_votes", "WHERE voter_user_id = ?"),
    ("schedule_responses", "WHERE user_id = ?"),
    ("saved_posts", "WHERE user_id = ?"),
    ("feed_read_positions", "WHERE user_id = ?"),
    ("post_drafts", f"WHERE username = {_OWN_USERNAME}"),
    # Moments and highlights. Which moments the subject saved (decision
    # 6b) — ids and when; the moments themselves are other people's content.
    ("moments", "WHERE author_user_id = ? AND deleted_at IS NULL"),
    ("moment_reactions", "WHERE reactor_user_id = ?"),
    ("moment_saves", "WHERE user_id = ?"),
    ("moment_public_follows", "WHERE follower_user_id = ?"),
    ("highlights", "WHERE author_user_id = ?"),
    (
        "highlight_frames",
        "WHERE highlight_id IN (SELECT id FROM highlights WHERE author_user_id = ?)",
    ),
    ("highlight_frame_reactions", "WHERE reactor_user_id = ?"),
    ("highlight_frame_views", "WHERE viewer_user_id = ?"),
    # Spaces: the subject's seats, settings and own content.
    ("space_members", "WHERE user_id = ?"),
    ("space_member_profile_pictures", "WHERE user_id = ?"),
    ("space_aliases", f"WHERE local_username = {_OWN_USERNAME}"),
    ("space_notif_prefs", "WHERE user_id = ?"),
    ("pinned_sidebar_spaces", "WHERE user_id = ?"),
    ("hidden_public_spaces", "WHERE user_id = ?"),
    ("space_posts", "WHERE author = ?"),
    ("space_post_comments", "WHERE author = ?"),
    ("space_poll_votes", "WHERE voter_user_id = ?"),
    ("space_schedule_responses", "WHERE user_id = ?"),
    # The subject's own submissions to space moderation queues (§4.3) —
    # pending, decided or expired; content NULLed by the 7-day purge.
    ("space_moderation_queue", "WHERE submitted_by = ?"),
    ("space_calendar_events", "WHERE created_by = ? AND deleted_at IS NULL"),
    ("space_calendar_rsvps", "WHERE user_id = ?"),
    ("space_calendar_rsvp_reminders", "WHERE user_id = ?"),
    ("space_task_lists", "WHERE created_by = ? AND deleted_at IS NULL"),
    ("space_tasks", "WHERE created_by = ? AND deleted_at IS NULL"),
    ("space_pages", "WHERE created_by = ? AND deleted_at IS NULL"),
    ("space_timetables", "WHERE created_by = ? AND deleted_at IS NULL"),
    ("space_zones", "WHERE created_by = ? AND deleted_at IS NULL"),
    # A tombstone (migration 0085) is a deleted row, not the subject's content.
    ("stickies", "WHERE author = ? AND deleted_at IS NULL"),
    ("bazaar_listings", "WHERE seller_user_id = ?"),
    ("bazaar_bids", "WHERE bidder_user_id = ?"),
    ("bazaar_offers", "WHERE offerer_user_id = ?"),
    # The seller's own questions and answers on their listings (v_75);
    # a removal marker holds no words.
    (
        "bazaar_listing_faq",
        (
            "WHERE removed = 0 AND listing_post_id IN"
            " (SELECT post_id FROM bazaar_listings WHERE seller_user_id = ?)"
        ),
    ),
    ("saved_bazaar_listings", "WHERE user_id = ?"),
    ("content_reports", "WHERE reporter_user_id = ?"),
    # Conversations.
    # ``conversations.created_by`` is never written: the subject's are the
    # ones they are (or were) a member of.
    (
        "conversations",
        (
            "WHERE id IN (SELECT conversation_id FROM conversation_members"
            f" WHERE username = {_OWN_USERNAME})"
        ),
    ),
    ("conversation_members", f"WHERE username = {_OWN_USERNAME}"),
    ("conversation_messages", "WHERE sender_user_id = ?"),
    ("message_reactions", "WHERE user_id = ?"),
    ("call_sessions", "WHERE initiator_user_id = ? OR callee_user_id = ?"),
    # Household planning.
    ("task_lists", "WHERE created_by = ?"),
    ("tasks", "WHERE created_by = ?"),
    ("task_comments", "WHERE author = ?"),
    ("task_attachments", "WHERE uploaded_by = ?"),
    ("timetables", "WHERE created_by = ?"),
    ("calendars", f"WHERE owner_username = {_OWN_USERNAME}"),
    ("calendar_events", "WHERE created_by = ?"),
    ("calendar_event_rsvps", "WHERE user_id = ?"),
    ("pages", "WHERE created_by = ?"),
    ("shopping_list_items", "WHERE created_by = ?"),
    ("gallery_albums", "WHERE owner_user_id = ? AND deleted_at IS NULL"),
    ("gallery_items", "WHERE uploaded_by = ? AND deleted_at IS NULL"),
    ("gallery_favourites", "WHERE user_id = ?"),
    ("notifications", "WHERE user_id = ?"),
    ("push_subscriptions", "WHERE user_id = ?"),
)

#: Tables that name a person but hold none of the subject's own data to
#: hand over, each with the reason. Together with :data:`EXPORTABLE_QUERIES`
#: this covers every table with a person column (a test holds it to the
#: schema), so a new one is decided on, not forgotten.
NOT_IN_USER_EXPORT: dict[str, str] = {
    "api_tokens": "login credentials (token hashes)",
    "platform_tokens": "login credentials (token hashes)",
    "platform_users": "login credentials (password hash); profile is in users",
    "password_reset_tokens": "one-time login credentials",
    "space_calendar_feed_tokens": "the token is the calendar feed's credential",
    "space_invite_tokens": "a space's invite credentials",
    "space_bots": "a space's bot and its token",
    "space_keys": "a space's encryption keys",
    "moment_public_keys": "encryption keys",
    "moment_public_shares": "encryption keys of share links",
    "moment_public_registrations": "GFS registration bookkeeping",
    "auth_audit_log": "the household's security log (IP addresses)",
    "app_group_held": "a live game session, gone when it ends",
    "app_group_sessions": "a live game session, gone when it ends",
    "app_pending_sessions": "a live game session, gone when it ends",
    "installed_apps": "a household install, not personal data",
    "app_kv": "an app's own storage, opaque to people",
    "media_transcode_jobs": "a media conversion queue",
    "call_quality_samples": "call telemetry",
    "conversation_delivery_state": "delivery bookkeeping",
    "conversation_message_gaps": "delivery bookkeeping",
    "conversation_relay_paths": "delivery bookkeeping",
    "conversation_sender_sequences": "delivery bookkeeping",
    "highlight_stamps": "delivery bookkeeping",
    "space_item_outbox": "delivery queue",
    "pending_federated_rsvps": "other households' answers in flight",
    "conversation_remote_members": "other households' people",
    "remote_presence": "other households' people",
    "remote_users": "other households' people",
    "space_remote_members": "other households' people",
    "space_remote_member_locations": "other households' people",
    "space_author_profiles": "a space's signed copy of profiles (from users)",
    "gallery_album_audience": "who else may see an album — other people",
    "page_edit_history": "earlier versions of shared pages: others' words",
    "space_page_snapshots": "earlier versions of shared pages: others' words",
    "moment_reaction_removals": "markers of reactions taken back",
    "blocked_discover_instances": "a household moderation decision",
    "household_instance_bans": "a household moderation decision",
    "space_bans": "a space moderation decision about someone",
    "space_instance_bans": "a space moderation decision",
    "space_join_requests": "a space's join requests, about the applicant",
    "space_invitations": "invitations, about the invited person",
    "space_admin_proposals": "space governance between households",
    "space_admin_proposal_votes": "space governance between households",
    "spaces": "a space's settings, not a person's data",
    "cp_guardians": "child-protection records, kept by guardians and admins",
    "cp_minor_blocks": "child-protection records, kept by guardians and admins",
    "guardian_audit_log": "child-protection records, kept by guardians and admins",
    "minor_space_memberships_audit": (
        "child-protection records, kept by guardians and admins"
    ),
}


@dataclass(slots=True, frozen=True)
class DataExport:
    """A user's exported data.

    ``tables`` maps table-name → list-of-rows. Empty tables are
    omitted to keep the JSON small.
    """

    user_id: str
    exported_at: str
    tables: dict[str, list[dict]]


class DataExportService:
    """Build per-user data exports."""

    __slots__ = ("_db",)

    def __init__(self, db: AsyncDatabase) -> None:
        self._db = db

    async def export_for_user(
        self, user_id: str, *, viewer_user_id: str | None = None
    ) -> DataExport:
        """Walk every table linked to *user_id* and return a snapshot.

        The export intentionally includes the user's own email, phone,
        DOB, etc. — GDPR grants the subject access to *their own*
        personal data. Crypto material that is useless to the user and
        dangerous if leaked (password_hash, identity_private_key,
        routing_secret, session keys) is scrubbed via
        :data:`_SCRUB_FIELDS` before serialisation.

        ``viewer_user_id`` — someone else asking (a household admin's
        export of a member): the private gallery albums (D7) the viewer
        can't see are left out — the albums, the photos in them and the
        notification rows about them (an admin can't open a private album,
        so its export can't either).
        """
        if (
            await self._db.fetchone("SELECT 1 FROM users WHERE user_id = ?", (user_id,))
            is None
        ):
            # Only a person of this household has an export: another
            # household's person's id would hand out what they sent us.
            raise NotFoundError(f"no local user {user_id}")
        hidden: frozenset[str] = frozenset()
        someone_else = viewer_user_id is not None and viewer_user_id != user_id
        if viewer_user_id is not None and someone_else:
            hidden = await self._albums_hidden_from(viewer_user_id)
        tables: dict[str, list[dict]] = {}
        for table, where_clause in EXPORTABLE_QUERIES:
            if someone_else and table in _SELF_ONLY_TABLES:
                continue
            # No try/except: a query the schema can't run fails the export
            # instead of quietly leaving a table out (a schema-guard test
            # runs every query).
            rows = await self._db.fetchall(
                f"SELECT * FROM {table} {where_clause}",
                (user_id,) * where_clause.count("?"),
            )
            kept = [dict(r) for r in rows]
            if hidden:
                kept = [r for r in kept if not _about_hidden(table, r, hidden)]
            if not kept:
                continue
            tables[table] = [_scrub(r, table) for r in kept]
        return DataExport(
            user_id=user_id,
            exported_at=datetime.now(UTC).isoformat(),
            tables=tables,
        )

    async def _albums_hidden_from(self, viewer_user_id: str) -> frozenset[str]:
        """Every private household album *viewer_user_id* can't see — the
        gallery's one visibility rule (``ALBUM_VISIBLE_TO_SQL``)."""
        rows = await self._db.fetchall(
            "SELECT a.id FROM gallery_albums a WHERE a.space_id IS NULL"
            " AND a.audience = 'chosen' AND NOT " + ALBUM_VISIBLE_TO_SQL,
            (viewer_user_id, viewer_user_id),
        )
        albums = [r[0] for r in rows]
        if not albums:
            return frozenset()
        # And the photos in them — a favourite names a photo, not its album.
        marks = ",".join("?" for _ in albums)
        items = await self._db.fetchall(
            f"SELECT id FROM gallery_items WHERE album_id IN ({marks})",
            tuple(albums),
        )
        return frozenset(albums) | frozenset(r[0] for r in items)

    async def export_to_bytes(
        self, user_id: str, *, viewer_user_id: str | None = None
    ) -> bytes:
        """Convenience: build the export and serialise to UTF-8 JSON."""
        export = await self.export_for_user(user_id, viewer_user_id=viewer_user_id)
        return orjson.dumps(
            {
                "user_id": export.user_id,
                "exported_at": export.exported_at,
                "tables": export.tables,
            },
            option=orjson.OPT_INDENT_2,
            default=_json_default,
        )


def _json_default(value: object) -> str:
    """A BLOB (a profile picture) as base64; anything else as ``str``."""
    if isinstance(value, bytes | bytearray | memoryview):
        return base64.b64encode(bytes(value)).decode("ascii")
    return str(value)
