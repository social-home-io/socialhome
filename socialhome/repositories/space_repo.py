"""Space repository — persistence for spaces, members, bans, invitations,
join requests, instance links and config-sequence bookkeeping.

The :class:`AbstractSpaceRepo` protocol is the service-facing surface. The
concrete :class:`SqliteSpaceRepo` implements it against the v1 schema.

What lives here:

* Space CRUD (``save`` / ``get`` / ``list_by_type`` / ``mark_dissolved``).
* Member CRUD (``save_member`` / ``delete_member`` / ``get_member`` /
  ``list_members`` / ``set_role``).
* Cross-instance bookkeeping (``add_space_instance`` / ``list_member_instances``).
* Bans (``ban_member`` / ``unban_member`` / ``list_bans``).
* Invites (``create_invite_token`` / ``consume_invite_token``;
  ``save_invitation`` / ``get_invitation`` / ``update_invitation_status``).
* Join requests (``save_join_request`` / ``list_pending_join_requests`` /
  ``update_join_request_status`` / ``answer_join_request``).
* Sidebar pins and personal space aliases.
* Atomic ``increment_config_sequence``.

Posts, tasks, pages and calendar events are handled by dedicated repos
(:mod:`post_repo`, :mod:`task_repo`, …) — keeping those out of here prevents
this module from becoming another 1000-line dumping ground.
"""

from __future__ import annotations

import uuid
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Protocol, runtime_checkable

from ..db import AsyncDatabase
from ..db.unit_of_work import UnitOfWork
from ..domain.errors import NotFoundError
from ..domain.gfs_server import (
    SignedGfsServerList,
    signed_gfs_server_list_from_column,
    signed_gfs_server_list_to_column,
)
from ..domain.local_community import LocalArea
from ..domain.space import (
    INVITE_VIA_GFS,
    INVITE_VIAS,
    HostedSpaceListing,
    JoinMode,
    MemberSpaceListing,
    ModerationStatus,
    Space,
    SpaceFeatures,
    SpaceMember,
    SpaceModerationItem,
    SpaceRole,
    SpaceType,
    normalize_retention_exempt_types,
)
from ..domain.space_listing_counts import SpaceListingCounts
from ..domain.space_place import PlacePin
from ..infrastructure.hlc import HLC
from .base import bool_col, dump_json, load_json, row_to_dict, rows_to_dicts

#: The one definition of a space's member count (owner decision 13: a
#: follower gets a reduced view and is no member): local seats and live
#: remote seats, never a ``subscriber``, never a tombstoned remote seat —
#: who the space's people list shows. ``s`` is the ``spaces`` row.
MEMBER_COUNT_SQL = """(
    (SELECT COUNT(*) FROM space_members mc
      WHERE mc.space_id = s.id AND mc.role != 'subscriber')
    + (SELECT COUNT(*) FROM space_remote_members rc
        WHERE rc.space_id = s.id AND rc.tombstoned = 0
          AND COALESCE(rc.role, 'member') != 'subscriber')
)"""

#: A space's follower count: live follower seats, local plus remote
#: non-tombstoned — the other half of its listing counts
#: (:class:`~socialhome.domain.space_listing_counts.SpaceListingCounts`).
#: A follower reached only through a GFS is no roster seat (yet), so it is
#: not counted. ``s`` is the ``spaces`` row.
FOLLOWER_COUNT_SQL = """(
    (SELECT COUNT(*) FROM space_members fc
      WHERE fc.space_id = s.id AND fc.role = 'subscriber')
    + (SELECT COUNT(*) FROM space_remote_members rf
        WHERE rf.space_id = s.id AND rf.tombstoned = 0
          AND rf.role = 'subscriber')
)"""

#: The follower count a space's listing declares: :data:`FOLLOWER_COUNT_SQL`
#: while the space takes followers (``allow_subscribers``), else ``NULL`` —
#: a space without followers declares no follower count at all, so every
#: surface (GFS pages, Discover, the space page) shows only its members.
LISTED_FOLLOWER_COUNT_SQL = (
    f"(CASE WHEN s.allow_subscribers = 1 THEN {FOLLOWER_COUNT_SQL} END)"
)


@runtime_checkable
class AbstractSpaceRepo(Protocol):
    # ── Spaces ─────────────────────────────────────────────────────────
    async def save(self, space: Space) -> Space: ...
    async def get(self, space_id: str) -> Space | None: ...
    async def set_space_seed(self, space_id: str, seed: bytes) -> None: ...
    async def set_space_pubkey(self, space_id: str, public_key_hex: str) -> None: ...
    async def get_space_seed(self, space_id: str) -> bytes | None: ...
    async def clear_space_seed(self, space_id: str) -> None: ...
    async def set_space_seed_if_pin(
        self, space_id: str, seed: bytes, *, expected_pk: str
    ) -> bool: ...
    async def rotate_authority_key(
        self,
        space_id: str,
        *,
        public_key_hex: str,
        seed: bytes,
        key_epoch: int,
    ) -> bool: ...
    async def adopt_authority_key(
        self, space_id: str, public_key_hex: str, key_epoch: int
    ) -> bool: ...
    async def claim_authority_baseline(self, space_id: str, key_epoch: int) -> bool: ...
    async def get_authority_baseline(self, space_id: str) -> tuple[int, int]: ...
    async def remember_authority_cert(
        self, space_id: str, *, key_epoch: int, public_key_hex: str, cert: dict
    ) -> bool: ...
    async def get_authority_cert(self, space_id: str) -> dict | None: ...
    async def get_authority_echo(self, space_id: str) -> dict: ...
    async def set_authority_echo(self, space_id: str, record: dict | None) -> None: ...
    async def get_authority_config_epoch(self, space_id: str) -> int: ...
    async def save_config_if_authority_epoch(
        self, space: Space, *, verified_epoch: int
    ) -> bool: ...
    async def mark_config_authority(self, space_id: str) -> None: ...
    async def save_config_baseline(
        self,
        space: Space,
        *,
        author: str,
        epoch: int,
        older_than: int | None = None,
    ) -> bool: ...
    async def mark_seed_shared(self, space_id: str) -> None: ...
    async def get_seed_shared_epoch(self, space_id: str) -> int | None: ...
    async def set_host_identity_pk(self, space_id: str, pk_hex: str) -> None: ...
    async def set_owner_user_id(self, space_id: str, user_id: str | None) -> None: ...
    async def get_gfs_channel(self, space_id: str) -> tuple[str, str] | None: ...
    async def set_gfs_channel(
        self, space_id: str, channel_id: str | None, channel_pk: str | None
    ) -> bool: ...
    async def spaces_for_gfs_channel(self, channel_id: str) -> list[str]: ...
    async def list_channel_spaces(self) -> list[str]: ...
    async def get_gfs_channel_healed_at(self, space_id: str) -> str | None: ...
    async def set_gfs_channel_healed_at(self, space_id: str, at: str) -> None: ...
    async def get_owner_user_id(self, space_id: str) -> str | None: ...
    async def record_owner_change(self, space_id: str, owner_username: str) -> None: ...
    async def get_host_identity_pk(self, space_id: str) -> str | None: ...
    async def set_invited_by(
        self, space_id: str, instance_id: str | None, epoch: int | None = None
    ) -> None: ...
    async def set_invited_by_epoch(self, space_id: str, epoch: int) -> None: ...
    async def get_invited_by_epoch(self, space_id: str) -> int | None: ...
    async def set_owner_statement(
        self, space_id: str, statement_json: str | None
    ) -> None: ...
    async def expire_remote_invitations_except(
        self, space_id: str, keep_instance_ids: frozenset[str]
    ) -> None: ...
    async def get_invited_by(self, space_id: str) -> str | None: ...
    async def set_cover_hash(
        self,
        space_id: str,
        cover_hash: str | None,
    ) -> None: ...
    async def set_icon_hash(
        self,
        space_id: str,
        icon_hash: str | None,
    ) -> None: ...
    async def set_tz(self, space_id: str, tz: str) -> None: ...
    async def set_local_area(self, space_id: str, area: LocalArea | None) -> None: ...
    async def set_place_pin(self, space_id: str, pin: PlacePin | None) -> None: ...
    async def set_gfs_servers(
        self, space_id: str, servers: SignedGfsServerList | None
    ) -> None: ...
    async def has_gfs_servers(self, space_id: str) -> bool: ...
    async def list_by_type(self, space_type: SpaceType) -> list[Space]: ...
    async def list_hosted_listings(
        self,
        own_instance_id: str,
        user_id: str,
        *,
        tiers: frozenset[SpaceType],
    ) -> list[HostedSpaceListing]: ...
    async def list_for_user(self, user_id: str) -> list[Space]: ...
    async def list_member_listings(self, user_id: str) -> list[MemberSpaceListing]: ...
    async def count_members(self, space_id: str) -> int: ...
    async def listing_counts(self, space_id: str) -> SpaceListingCounts | None: ...
    async def holds_roster(self, space_id: str) -> bool: ...
    async def mark_feed_read(self, space_id: str, user_id: str) -> None: ...
    async def list_location_shared_spaces_for_user(
        self, user_id: str
    ) -> list[Space]: ...
    async def list_user_memberships_with_location_feature(
        self, user_id: str
    ) -> list[dict]: ...
    async def list_subscriptions_for_user(self, user_id: str) -> list[dict]: ...
    async def list_all(self) -> list[Space]: ...
    async def list_with_retention(self) -> list[Space]:
        """Every space held here (hosted or mirrored) with ``retention_days``
        set — what the retention sweep prunes."""
        ...

    async def mark_dissolved(self, space_id: str) -> None: ...
    async def set_archived(
        self, space_id: str, archived: bool, reason: str | None = None
    ) -> None: ...
    async def purge(self, space_id: str) -> None: ...
    async def increment_config_sequence(self, space_id: str) -> int: ...
    async def increment_roster_sequence(self, space_id: str) -> int: ...
    async def get_config_author(self, space_id: str) -> str | None: ...
    async def set_config_author(self, space_id: str, instance_id: str) -> None: ...
    async def update_age_gate(
        self,
        space_id: str,
        *,
        min_age: int | None = None,
    ) -> None: ...

    # ── Members ────────────────────────────────────────────────────────
    async def save_member(self, member: SpaceMember) -> SpaceMember: ...
    async def get_member(self, space_id: str, user_id: str) -> SpaceMember | None: ...
    async def list_members(self, space_id: str) -> list[SpaceMember]: ...
    async def delete_member(self, space_id: str, user_id: str) -> None: ...
    async def set_role(self, space_id: str, user_id: str, role: str) -> None: ...
    async def set_member_location_sharing(
        self,
        space_id: str,
        user_id: str,
        enabled: bool,
    ) -> bool: ...
    async def set_member_profile(
        self,
        space_id: str,
        user_id: str,
        *,
        space_display_name: str | None = None,
        picture_hash: str | None | object = None,
    ) -> None: ...
    async def list_local_member_user_ids(self, space_id: str) -> list[str]: ...

    # ── Instances that mirror this space ───────────────────────────────
    async def add_space_instance(self, space_id: str, instance_id: str) -> None: ...
    async def remove_space_instance(self, space_id: str, instance_id: str) -> None: ...
    async def instance_in_any_space(self, instance_id: str) -> bool: ...
    async def set_space_instance_identity_pk(
        self, space_id: str, instance_id: str, pk_hex: str
    ) -> None: ...
    async def get_space_instance_identity_pk(
        self, space_id: str, instance_id: str
    ) -> str | None: ...
    async def set_space_instance_mailbox(
        self, space_id: str, instance_id: str, mailbox_json: str | None
    ) -> None: ...
    async def list_space_instance_mailboxes(self) -> list[tuple[str, str, str]]: ...
    async def get_space_instance_mailbox(
        self, space_id: str, instance_id: str
    ) -> str | None: ...
    async def list_member_instances(self, space_id: str) -> list[str]: ...
    async def list_spaces_with_instances(self) -> list[str]: ...

    # ── Bans ───────────────────────────────────────────────────────────
    async def ban_member(
        self,
        space_id: str,
        user_id: str,
        banned_by: str,
        *,
        identity_pk: str | None = None,
        reason: str | None = None,
        owner_ban: bool = False,
    ) -> None: ...
    async def unban_member(self, space_id: str, user_id: str) -> None: ...
    async def is_banned(self, space_id: str, user_id: str) -> bool: ...
    async def list_bans(self, space_id: str) -> list[dict]: ...
    async def ban_household(
        self,
        space_id: str,
        instance_id: str,
        *,
        reason: str | None = None,
        banned_by: str | None = None,
        owner_ban: bool = False,
    ) -> None: ...
    async def unban_household(self, space_id: str, instance_id: str) -> None: ...
    async def ban_banned_by(
        self,
        space_id: str,
        *,
        user_id: str | None = None,
        instance_id: str | None = None,
    ) -> str | None: ...
    async def is_household_banned(self, space_id: str, instance_id: str) -> bool: ...
    async def list_household_bans(self, space_id: str) -> list[dict]: ...

    # ── Moderation queue ──────────────────────────────────────────────
    async def insert_moderation_item(self, item: SpaceModerationItem) -> None: ...
    async def insert_moderation_item_if_absent(
        self, item: SpaceModerationItem
    ) -> bool: ...
    async def list_moderation_queue(
        self,
        space_id: str,
        *,
        status: ModerationStatus | None = None,
        limit: int = 100,
    ) -> list[SpaceModerationItem]: ...
    async def get_moderation_item(
        self,
        item_id: str,
    ) -> SpaceModerationItem | None: ...
    async def claim_moderation_item(
        self,
        item_id: str,
        *,
        status: ModerationStatus,
        reviewed_by: str | None,
        reason: str | None = None,
        from_statuses: tuple[ModerationStatus, ...] = (ModerationStatus.PENDING,),
    ) -> bool: ...
    async def release_moderation_item(
        self, item_id: str, *, claimed_status: ModerationStatus
    ) -> bool: ...
    async def count_pending(
        self, space_id: str, *, submitted_by: str | None = None
    ) -> int: ...
    async def count_pending_from_instance(
        self, space_id: str, instance_id: str
    ) -> int: ...
    async def mark_release_requested(
        self, item_id: str, *, reviewed_by: str
    ) -> bool: ...
    async def fill_moderation_tombstone(self, item: SpaceModerationItem) -> bool: ...
    async def revive_moderation_item(self, item: SpaceModerationItem) -> bool: ...
    async def list_moderation_open(
        self, space_id: str, now: datetime, *, limit: int
    ) -> list[SpaceModerationItem]: ...
    async def count_moderation_tombstones(self, from_instance: str) -> int: ...
    async def delete_stale_tombstones(self, before: datetime) -> int: ...
    async def drop_pending_from_others(
        self, space_id: str, *, keep_submitters: frozenset[str]
    ) -> int: ...
    async def list_moderation_for_submitter(
        self,
        space_id: str,
        user_id: str,
        *,
        status: ModerationStatus | None = None,
        limit: int = 100,
    ) -> list[SpaceModerationItem]: ...
    async def list_pending_for_target(
        self, space_id: str, feature: str, target_id: str
    ) -> list[SpaceModerationItem]: ...
    async def expire_due(self, now: datetime) -> list[SpaceModerationItem]: ...
    async def purge_payloads(self, before: datetime) -> int: ...

    # ── Invite tokens ──────────────────────────────────────────────────
    async def create_invite_token(
        self,
        space_id: str,
        created_by: str,
        *,
        uses: int = 1,
        expires_at: str | None = None,
        token: str | None = None,
        role: str = SpaceRole.MEMBER.value,
        gfs_id: str | None = None,
        gfs_token: str | None = None,
        gfs_url: str | None = None,
        via: str = INVITE_VIA_GFS,
        bound_instance_id: str | None = None,
        bound_user_id: str | None = None,
    ) -> str: ...
    async def get_live_invite_token(self, token: str) -> dict | None: ...
    async def consume_invite_token(
        self,
        token: str,
        *,
        redeemer_user_id: str | None = None,
        redeemer_instance_id: str | None = None,
    ) -> dict | None: ...
    async def release_invite_token_use(self, token: str) -> None: ...
    async def get_invite_token_space_id(self, token: str) -> str | None: ...
    async def list_live_invite_tokens(self, space_id: str) -> list[dict]: ...
    async def get_invite_token_role(self, space_id: str, token: str) -> str | None: ...
    async def delete_invite_token(self, space_id: str, token: str) -> dict | None: ...
    async def delete_invite_tokens_via(self, space_id: str, via: str) -> list[dict]: ...

    # ── Invitations ────────────────────────────────────────────────────
    async def save_invitation(
        self,
        space_id: str,
        invited_user_id: str,
        invited_by: str,
        *,
        ttl_days: int = 7,
    ) -> str: ...
    async def save_remote_invitation(
        self,
        space_id: str,
        *,
        invited_by: str,
        remote_instance_id: str,
        remote_user_id: str,
        invite_token: str,
        space_display_hint: str | None = None,
        ttl_minutes: int = 15,
        join_snapshot: str | None = None,
    ) -> str: ...
    async def get_invitation(self, invitation_id: str) -> dict | None: ...
    async def get_invitation_by_token(self, token: str) -> dict | None: ...
    async def list_pending_remote_invites_for(
        self,
        user_id: str,
    ) -> list[dict]: ...
    async def list_pending_local_invites_for(
        self,
        user_id: str,
    ) -> list[dict]: ...
    async def update_invitation_status(
        self,
        invitation_id: str,
        status: str,
    ) -> None: ...
    async def count_pending_remote_invitations(
        self, issuer_instance_id: str, *, space_id: str | None = None
    ) -> int: ...
    async def list_unjoined_invitation_stubs(
        self, own_instance_id: str | None
    ) -> list[str]: ...
    async def expire_snapshotless_remote_invitations(self, space_id: str) -> int: ...
    async def supersede_pending_remote_invitations(
        self, space_id: str, issuer_instance_id: str, user_id: str
    ) -> None: ...
    async def is_user_remote_member(
        self,
        space_id: str,
        user_id: str,
    ) -> bool:
        """Whether ``user_id`` accepted a remote (cross-household) invite
        for ``space_id`` — i.e. is a member of a peer-owned space via
        the §D1b invitation flow. Distinct from
        :meth:`get_member`, which only sees rows in the local
        ``space_members`` table.
        """
        ...

    # ── Join requests ──────────────────────────────────────────────────
    async def save_join_request(
        self,
        space_id: str,
        user_id: str,
        *,
        message: str | None = None,
        ttl_days: float = 7,
        remote_applicant_instance_id: str | None = None,
        remote_applicant_pk: str | None = None,
        request_id: str | None = None,
        requested_role: str | None = None,
        area_verdict: str | None = None,
        gfs_relay: str | None = None,
    ) -> str: ...
    async def get_join_request(self, request_id: str) -> dict | None: ...
    async def list_pending_join_requests(self, space_id: str) -> list[dict]: ...
    async def has_live_pending_join_request(
        self,
        space_id: str,
        user_id: str,
        *,
        remote_applicant_instance_id: str,
    ) -> bool: ...
    async def has_approved_join_request(
        self,
        space_id: str,
        user_id: str,
        *,
        remote_applicant_instance_id: str,
        within_days: int,
    ) -> bool: ...
    async def list_pending_join_request_space_ids_for_user(
        self,
        user_id: str,
        *,
        own_instance_id: str,
    ) -> list[str]: ...
    async def update_join_request_status(
        self,
        request_id: str,
        status: str,
        *,
        reviewed_by: str | None = None,
    ) -> None: ...
    async def answer_join_request(
        self,
        request_id: str,
        status: str,
        *,
        reviewed_by: str | None = None,
    ) -> bool: ...
    async def list_expired_join_requests(self) -> list[dict]: ...
    async def prune_settled_remote_approvals(self, *, older_than_days: int) -> int: ...
    async def set_join_request_gfs_relay(
        self, request_id: str, gfs_relay: str
    ) -> None: ...
    async def list_pending_gfs_join_requests(
        self, *, space_id: str | None = None
    ) -> list[dict]: ...
    async def list_recent_gfs_join_requests(
        self, user_id: str, *, within_hours: int
    ) -> list[dict]: ...

    # ── Sidebar + aliases ──────────────────────────────────────────────
    async def pin_sidebar(
        self,
        user_id: str,
        space_id: str,
        position: int,
    ) -> None: ...
    async def unpin_sidebar(self, user_id: str, space_id: str) -> None: ...
    async def set_space_alias(
        self,
        space_id: str,
        local_username: str,
        alias: str,
    ) -> None: ...
    async def get_space_alias(
        self,
        space_id: str,
        local_username: str,
    ) -> str | None: ...

    # ── Sidebar links (admin-configurable quick-links) ─────────────────
    async def list_links(self, space_id: str) -> list[dict]: ...
    async def upsert_link(
        self,
        *,
        link_id: str,
        space_id: str,
        label: str,
        url: str,
        position: int,
    ) -> None: ...
    async def delete_link(self, link_id: str) -> None: ...
    async def get_link(self, link_id: str) -> dict | None: ...


# ─── Concrete SQLite implementation ───────────────────────────────────────


class SqliteSpaceRepo:
    """SQLite-backed :class:`AbstractSpaceRepo`.

    ``key_manager`` is the household KEK used to wrap each space's Ed25519
    identity *private* seed at rest (``spaces.identity_private_key``). It is
    unavailable when the repos are built (the KEK is loaded later, in
    ``_on_startup``), so it can also be wired post-construction via
    :meth:`attach_key_manager`. The seed accessors (:meth:`set_space_seed` /
    :meth:`get_space_seed`) require it; every other method works without it.
    """

    def __init__(self, db: AsyncDatabase, *, key_manager=None) -> None:
        self._db = db
        self._kek = key_manager

    def attach_key_manager(self, key_manager) -> None:
        """Wire the household KEK after construction (see class docstring)."""
        self._kek = key_manager

    # ── Spaces ─────────────────────────────────────────────────────────

    async def save(self, space: Space) -> Space:
        sql, params = self._save_statement(space)
        await self._db.enqueue(sql, params)
        return space

    async def save_config_if_authority_epoch(
        self, space: Space, *, verified_epoch: int
    ) -> bool:
        """Apply an authority-signed config snapshot ATOMICALLY (v_44).

        One transaction: the save lands only while the space still pins the
        key epoch the snapshot's signature verified against, and records
        that epoch as the config's ``authority_config_epoch``. A rotation
        between the verify and the write makes this a no-op (``False``), so
        an old-key config can never be stored as a new-key one.
        """
        sql, params = self._save_statement(space)

        def _run(conn) -> bool:
            row = conn.execute(
                "SELECT authority_key_epoch FROM spaces WHERE id=?", (space.id,)
            ).fetchone()
            if row is None or int(row[0]) != verified_epoch:
                return False
            conn.execute(sql, params)
            conn.execute(
                "UPDATE spaces SET authority_config_epoch=? WHERE id=?",
                (verified_epoch, space.id),
            )
            return True

        return bool(await self._db.transact(_run))

    async def save_config_baseline(
        self,
        space: Space,
        *,
        author: str,
        epoch: int,
        older_than: int | None = None,
    ) -> bool:
        """Apply the owner's baseline config from a rotation bundle (v_44),
        ATOMICALLY.

        One transaction: the save lands only while the space pins ``epoch``
        AND no config was applied under that epoch yet
        (``authority_config_epoch < epoch``); it records ``author`` as the
        config author and stamps ``authority_config_epoch``. A config that a
        concurrent inbound edit applied under the new key in between is
        therefore never rolled back (``False``).

        ``older_than`` (a missed-baseline catch-up) narrows that further: only
        a config applied under a key epoch BELOW it is replaced.
        """
        sql, params = self._save_statement(space)
        cutoff = epoch if older_than is None else min(older_than, epoch)

        def _run(conn) -> bool:
            row = conn.execute(
                "SELECT authority_key_epoch, authority_config_epoch"
                " FROM spaces WHERE id=?",
                (space.id,),
            ).fetchone()
            if row is None or int(row[0]) != epoch or int(row[1]) >= cutoff:
                return False
            conn.execute(sql, params)
            conn.execute(
                "UPDATE spaces SET authority_config_epoch=?,"
                " config_author_instance=? WHERE id=?",
                (epoch, author, space.id),
            )
            return True

        return bool(await self._db.transact(_run))

    @staticmethod
    def _save_statement(space: Space) -> tuple[str, tuple]:
        """The upsert ``save`` runs, as ``(sql, params)``."""
        cols = space.features.to_columns()
        return (
            """
            INSERT INTO spaces(
                id, name, description, emoji,
                owner_instance_id, owner_username, identity_public_key,
                config_sequence, roster_sequence, config_hlc,
                space_type, join_mode, join_code,
                retention_days, retention_exempt_json,
                feature_calendar, feature_todo, feature_location, location_mode,
                feature_stickies, feature_pages, feature_gallery, feature_bazaar,
                feature_timetable, feature_chat,
                posts_access, pages_access, stickies_access,
                calendar_access, tasks_access,
                allow_subscribers,
                allow_subscriber_comment, allow_subscriber_react,
                delegated_admin_authority, private_gfs,
                allow_post_text, allow_post_image, allow_post_video,
                allow_post_transcript, allow_post_poll, allow_post_schedule,
                allow_post_file, allow_post_bazaar,
                allow_post_event, allow_post_location, allow_post_highlight_share,
                allowed_apps,
                lat, lon, radius_km, bot_enabled, allow_here_mention,
                dissolved, archived, archived_reason, about_markdown, cover_hash, tz,
                min_age, category
            ) VALUES(
                -- 60 placeholders, one per column listed above.
                ?, ?, ?, ?,                   -- id, name, description, emoji
                ?, ?, ?,                      -- owner_instance_id, owner_username, identity_public_key
                ?, ?, ?,                      -- config_sequence, roster_sequence, config_hlc
                ?, ?, ?,                      -- space_type, join_mode, join_code
                ?, ?,                         -- retention_days, retention_exempt_json
                ?, ?, ?, ?,                   -- feature_calendar, feature_todo, feature_location, location_mode
                ?, ?, ?, ?,                   -- feature_stickies, feature_pages, feature_gallery, feature_bazaar
                ?, ?,                         -- feature_timetable, feature_chat
                ?, ?, ?,                      -- posts_access, pages_access, stickies_access
                ?, ?,                         -- calendar_access, tasks_access
                ?,                            -- allow_subscribers
                ?, ?,                         -- allow_subscriber_comment, allow_subscriber_react
                ?, ?,                         -- delegated_admin_authority, private_gfs
                ?, ?, ?,                      -- allow_post_text, allow_post_image, allow_post_video
                ?, ?, ?,                      -- allow_post_transcript, allow_post_poll, allow_post_schedule
                ?, ?,                         -- allow_post_file, allow_post_bazaar
                ?, ?, ?,                      -- allow_post_event, allow_post_location, allow_post_highlight_share
                ?,                            -- allowed_apps
                ?, ?, ?, ?, ?,                -- lat, lon, radius_km, bot_enabled, allow_here_mention
                ?, ?, ?, ?, ?, ?,             -- dissolved, archived, archived_reason, about_markdown, cover_hash, tz
                ?, ?                          -- min_age, category
            )
            ON CONFLICT(id) DO UPDATE SET
                name=excluded.name,
                description=excluded.description,
                emoji=excluded.emoji,
                config_sequence=excluded.config_sequence,
                roster_sequence=excluded.roster_sequence,
                config_hlc=excluded.config_hlc,
                space_type=excluded.space_type,
                join_mode=excluded.join_mode,
                join_code=excluded.join_code,
                retention_days=excluded.retention_days,
                retention_exempt_json=excluded.retention_exempt_json,
                feature_calendar=excluded.feature_calendar,
                feature_todo=excluded.feature_todo,
                feature_location=excluded.feature_location,
                location_mode=excluded.location_mode,
                feature_stickies=excluded.feature_stickies,
                feature_pages=excluded.feature_pages,
                feature_gallery=excluded.feature_gallery,
                feature_bazaar=excluded.feature_bazaar,
                feature_timetable=excluded.feature_timetable,
                feature_chat=excluded.feature_chat,
                posts_access=excluded.posts_access,
                pages_access=excluded.pages_access,
                stickies_access=excluded.stickies_access,
                calendar_access=excluded.calendar_access,
                tasks_access=excluded.tasks_access,
                allow_subscribers=excluded.allow_subscribers,
                allow_subscriber_comment=excluded.allow_subscriber_comment,
                allow_subscriber_react=excluded.allow_subscriber_react,
                delegated_admin_authority=excluded.delegated_admin_authority,
                private_gfs=excluded.private_gfs,
                allow_post_text=excluded.allow_post_text,
                allow_post_image=excluded.allow_post_image,
                allow_post_video=excluded.allow_post_video,
                allow_post_transcript=excluded.allow_post_transcript,
                allow_post_poll=excluded.allow_post_poll,
                allow_post_schedule=excluded.allow_post_schedule,
                allow_post_file=excluded.allow_post_file,
                allow_post_bazaar=excluded.allow_post_bazaar,
                allow_post_event=excluded.allow_post_event,
                allow_post_location=excluded.allow_post_location,
                allow_post_highlight_share=excluded.allow_post_highlight_share,
                allowed_apps=excluded.allowed_apps,
                lat=excluded.lat,
                lon=excluded.lon,
                radius_km=excluded.radius_km,
                bot_enabled=excluded.bot_enabled,
                allow_here_mention=excluded.allow_here_mention,
                dissolved=excluded.dissolved,
                archived=excluded.archived,
                archived_reason=excluded.archived_reason,
                about_markdown=excluded.about_markdown,
                cover_hash=excluded.cover_hash,
                tz=excluded.tz,
                min_age=excluded.min_age,
                category=excluded.category
            """,
            (
                space.id,
                space.name,
                space.description,
                space.emoji,
                space.owner_instance_id,
                space.owner_username,
                space.identity_public_key,
                space.config_sequence,
                space.roster_sequence,
                space.config_hlc,
                space.space_type.value,
                space.join_mode.value,
                space.join_code,
                space.retention_days,
                dump_json(list(space.retention_exempt_types)),
                cols["feature_calendar"],
                cols["feature_todo"],
                cols["feature_location"],
                cols["location_mode"],
                cols["feature_stickies"],
                cols["feature_pages"],
                cols["feature_gallery"],
                cols["feature_bazaar"],
                cols["feature_timetable"],
                cols["feature_chat"],
                cols["posts_access"],
                cols["pages_access"],
                cols["stickies_access"],
                cols["calendar_access"],
                cols["tasks_access"],
                cols["allow_subscribers"],
                cols["allow_subscriber_comment"],
                cols["allow_subscriber_react"],
                cols["delegated_admin_authority"],
                cols["private_gfs"],
                cols["allow_post_text"],
                cols["allow_post_image"],
                cols["allow_post_video"],
                cols["allow_post_transcript"],
                cols["allow_post_poll"],
                cols["allow_post_schedule"],
                cols["allow_post_file"],
                cols["allow_post_bazaar"],
                cols["allow_post_event"],
                cols["allow_post_location"],
                cols["allow_post_highlight_share"],
                cols["allowed_apps"],
                space.lat,
                space.lon,
                space.radius_km,
                int(space.bot_enabled),
                int(space.allow_here_mention),
                int(space.dissolved),
                int(space.archived),
                space.archived_reason,
                space.about_markdown,
                space.cover_hash,
                space.tz,
                int(space.min_age or 0),
                space.category,
            ),
        )

    async def set_cover_hash(
        self,
        space_id: str,
        cover_hash: str | None,
    ) -> None:
        await self._db.enqueue(
            "UPDATE spaces SET cover_hash=? WHERE id=?",
            (cover_hash, space_id),
        )

    async def set_icon_hash(
        self,
        space_id: str,
        icon_hash: str | None,
    ) -> None:
        await self._db.enqueue(
            "UPDATE spaces SET icon_hash=? WHERE id=?",
            (icon_hash, space_id),
        )

    async def set_gfs_servers(
        self, space_id: str, servers: SignedGfsServerList | None
    ) -> None:
        """Store the owner's signed GFS list (migration 0093) — the ONLY
        writer of the column: ``save`` never touches it, so a config
        snapshot, a ``SPACE_CREATED`` or any other upsert cannot wipe or
        replace it. The caller verified the signature and its freshness."""
        await self._db.enqueue(
            "UPDATE spaces SET gfs_servers=? WHERE id=?",
            (signed_gfs_server_list_to_column(servers), space_id),
        )

    async def has_gfs_servers(self, space_id: str) -> bool:
        """Whether ``spaces.gfs_servers`` holds ANY value — also one this
        build can't read (a suite from a newer build, after a rollback),
        which ``Space.gfs_servers`` reports as ``None``."""
        row = await self._db.fetchone(
            "SELECT gfs_servers IS NOT NULL AS present FROM spaces WHERE id=?",
            (space_id,),
        )
        return bool(row is not None and row["present"])

    async def set_local_area(self, space_id: str, area: LocalArea | None) -> None:
        """Set (or, with ``None``, clear) a space's local-community area —
        ``spaces.lat`` / ``lon`` / ``radius_km`` together. The caller has
        already validated it (4 dp centre, radius bounds)."""
        await self._db.enqueue(
            "UPDATE spaces SET lat=?, lon=?, radius_km=? WHERE id=?",
            (
                area.lat if area is not None else None,
                area.lon if area is not None else None,
                area.radius_km if area is not None else None,
                space_id,
            ),
        )

    async def set_place_pin(self, space_id: str, pin: PlacePin | None) -> None:
        """Set (or, with ``None``, clear) a GLOBAL space's place pin —
        ``spaces.lat`` / ``lon`` and its radius hint in ``radius_km`` (on a
        global space that column is the hint, never an area). The caller
        has validated it (4 dp, hint 0.5–50 km)."""
        await self._db.enqueue(
            "UPDATE spaces SET lat=?, lon=?, radius_km=? WHERE id=?",
            (
                pin.lat if pin is not None else None,
                pin.lon if pin is not None else None,
                pin.radius_km if pin is not None else None,
                space_id,
            ),
        )

    async def set_tz(self, space_id: str, tz: str) -> None:
        """Set the space's IANA timezone anchor.

        Space admins call this to anchor a space to a wall clock that
        differs from the household tz — e.g. a federated multi-household
        space whose canonical wall clock is "Europe/Berlin" even though
        a co-host's local household runs in "America/New_York".
        """
        await self._db.enqueue(
            "UPDATE spaces SET tz=? WHERE id=?",
            (tz, space_id),
        )

    async def get(self, space_id: str) -> Space | None:
        row = await self._db.fetchone(
            "SELECT * FROM spaces WHERE id=?",
            (space_id,),
        )
        return _row_to_space(row_to_dict(row))

    async def set_space_seed(self, space_id: str, seed: bytes) -> None:
        """KEK-wrap the 32-byte Ed25519 ``seed`` and store it in
        ``spaces.identity_private_key``.

        The seed is the space-authority signing key — it MUST NOT federate.
        Stored ciphertext is bound to ``space_id`` as associated data so a
        wrapped seed can't be swapped between rows. Requires the KEK to have
        been wired (constructor or :meth:`attach_key_manager`).
        """
        if self._kek is None:
            raise RuntimeError("space seed persistence requires a key_manager")
        if len(seed) != 32:
            raise ValueError("Ed25519 seed must be 32 bytes")
        wrapped = self._kek.encrypt(seed, associated_data=space_id.encode("utf-8"))
        await self._db.enqueue(
            "UPDATE spaces SET identity_private_key=? WHERE id=?",
            (wrapped, space_id),
        )

    async def set_space_pubkey(self, space_id: str, public_key_hex: str) -> None:
        """Replace ``spaces.identity_public_key`` with ``public_key_hex``.

        A targeted update used only by the owned-space seed mint
        (:meth:`SpaceService.ensure_space_seed`) — the published public key
        is otherwise immutable on a normal ``save`` upsert, so a remote stub
        re-save can never clobber it.
        """
        await self._db.enqueue(
            "UPDATE spaces SET identity_public_key=? WHERE id=?",
            (public_key_hex, space_id),
        )

    async def get_space_seed(self, space_id: str) -> bytes | None:
        """Return the raw 32-byte Ed25519 seed for ``space_id``, or ``None``
        when the column is NULL (pre-upgrade owned space, or a non-owned
        space whose private key we never held).

        Decrypts the KEK-wrapped column with the same associated data
        (``space_id``) used to wrap it.
        """
        if self._kek is None:
            raise RuntimeError("space seed access requires a key_manager")
        row = await self._db.fetchone(
            "SELECT identity_private_key FROM spaces WHERE id=?",
            (space_id,),
        )
        if row is None:
            return None
        wrapped = row["identity_private_key"]
        if wrapped is None:
            return None
        return self._kek.decrypt(wrapped, associated_data=space_id.encode("utf-8"))

    async def set_space_seed_if_pin(
        self, space_id: str, seed: bytes, *, expected_pk: str
    ) -> bool:
        """Store ``seed`` only while the space still pins ``expected_pk``
        (v_44) — the check the key-share handler made, repeated in the same
        statement, so a rotation in between never leaves a retired seed
        stored next to the new pin. Returns whether it was stored."""
        if self._kek is None:
            raise RuntimeError("space seed persistence requires a key_manager")
        if len(seed) != 32:
            raise ValueError("Ed25519 seed must be 32 bytes")
        wrapped = self._kek.encrypt(seed, associated_data=space_id.encode("utf-8"))
        changed = await self._db.enqueue_rowcount(
            "UPDATE spaces SET identity_private_key=? WHERE id=?"
            " AND lower(identity_public_key)=lower(?)",
            (wrapped, space_id, expected_pk),
        )
        return changed > 0

    async def clear_space_seed(self, space_id: str) -> None:
        """Drop this household's copy of the space signing seed.

        Used when a member household learns it may no longer sign for the
        space (delegation turned off, or the seed no longer matches the
        pinned authority key). Idempotent.
        """
        await self._db.enqueue(
            "UPDATE spaces SET identity_private_key=NULL WHERE id=?",
            (space_id,),
        )

    async def rotate_authority_key(
        self,
        space_id: str,
        *,
        public_key_hex: str,
        seed: bytes,
        key_epoch: int,
    ) -> bool:
        """Owner-side rotation (v_44): install a fresh authority keypair at
        ``key_epoch`` in ONE compare-and-set write.

        Pubkey, KEK-wrapped seed and epoch move together, and only when the
        stored epoch is still below ``key_epoch`` — two rotations racing on
        the same space cannot interleave a pubkey from one with the seed of
        the other. Returns whether the row was updated.
        """
        if self._kek is None:
            raise RuntimeError("space seed persistence requires a key_manager")
        if len(seed) != 32:
            raise ValueError("Ed25519 seed must be 32 bytes")
        wrapped = self._kek.encrypt(seed, associated_data=space_id.encode("utf-8"))
        changed = await self._db.enqueue_rowcount(
            "UPDATE spaces SET identity_public_key=?, identity_private_key=?,"
            " authority_key_epoch=? WHERE id=? AND authority_key_epoch < ?",
            (public_key_hex, wrapped, key_epoch, space_id, key_epoch),
        )
        return changed > 0

    async def adopt_authority_key(
        self, space_id: str, public_key_hex: str, key_epoch: int
    ) -> bool:
        """Receiver-side re-pin from a VERIFIED owner cert (v_44).

        Moves the pin and the epoch, and drops any seed we hold — that seed
        belongs to the key being retired (a new one only ever arrives in a
        ``SPACE_ADMIN_KEY_SHARE`` that is checked against the NEW pin). One
        compare-and-set UPDATE: applied only when ``key_epoch`` is strictly
        higher than the stored epoch, so a replayed or reordered older cert
        is a no-op. Callers MUST have verified the cert. Returns whether the
        row was updated.

        When the pin we move AWAY from is a rotated key whose bundle we never
        claimed (adopted inline, from a config / roster / invite cert), its
        baseline is recorded as owed in the same statement — see
        :meth:`get_authority_baseline`. A later post-restore bundle then
        still knows a baseline was missed, whoever delivered the newer cert
        first.
        """
        changed = await self._db.enqueue_rowcount(
            "UPDATE spaces SET identity_public_key=?, authority_key_epoch=?,"
            " identity_private_key=NULL,"
            " authority_baseline_epoch=CASE"
            "  WHEN ABS(authority_baseline_epoch) < authority_key_epoch"
            "  THEN -authority_key_epoch ELSE authority_baseline_epoch END"
            " WHERE id=? AND authority_key_epoch < ?",
            (public_key_hex, key_epoch, space_id, key_epoch),
        )
        return changed > 0

    async def claim_authority_baseline(self, space_id: str, key_epoch: int) -> bool:
        """Claim the one baseline reset for ``key_epoch`` (v_44).

        Compare-and-set on ``authority_baseline_epoch``: True for exactly one
        caller per epoch, so a replayed / redelivered / concurrent rotation
        bundle never resets this household a second time. An owed marker
        (negative, see :meth:`get_authority_baseline`) always compares lower,
        so the claim settles it.
        """
        changed = await self._db.enqueue_rowcount(
            "UPDATE spaces SET authority_baseline_epoch=? WHERE id=?"
            " AND authority_baseline_epoch < ?",
            (key_epoch, space_id, key_epoch),
        )
        return changed > 0

    async def get_authority_baseline(self, space_id: str) -> tuple[int, int]:
        """``(claimed, owed)`` for this space's rotation baselines (v_44).

        ``authority_baseline_epoch`` holds one of two things, so that no
        column is needed for the second:

        * ``>= 0`` — the highest key epoch whose bundle we claimed
          (:meth:`claim_authority_baseline`); nothing owed;
        * ``< 0`` — ``-value`` is a rotated key epoch we pinned and then
          moved past without ever claiming its bundle
          (:meth:`adopt_authority_key`); the claimed epoch is then unknown and
          reads as ``0`` (the conservative answer: more is reset, never
          less). The next claim overwrites it with a plain claimed epoch.

        ``(0, 0)`` for an unknown space.
        """
        row = await self._db.fetchone(
            "SELECT authority_baseline_epoch FROM spaces WHERE id=?", (space_id,)
        )
        raw = int(row["authority_baseline_epoch"] or 0) if row else 0
        return (raw, 0) if raw >= 0 else (0, -raw)

    async def remember_authority_cert(
        self, space_id: str, *, key_epoch: int, public_key_hex: str, cert: dict
    ) -> bool:
        """Keep the owner-signed ``cert`` for the key this row pins (v_46).

        Lands only while the row still pins ``public_key_hex`` at
        ``key_epoch`` — one conditional UPDATE, so a cert for a key we moved
        past (or never held) is never stored. The caller has verified it.
        """
        changed = await self._db.enqueue_rowcount(
            "UPDATE spaces SET authority_cert_json=? WHERE id=?"
            " AND authority_key_epoch=? AND lower(identity_public_key)=?",
            (dump_json(cert), space_id, key_epoch, public_key_hex.lower()),
        )
        return changed > 0

    async def get_authority_cert(self, space_id: str) -> dict | None:
        """The stored cert for the pinned key, or ``None``."""
        row = await self._db.fetchone(
            "SELECT authority_cert_json FROM spaces WHERE id=?", (space_id,)
        )
        cert = load_json(row["authority_cert_json"], None) if row else None
        return cert if isinstance(cert, dict) else None

    async def get_authority_echo(self, space_id: str) -> dict:
        """This household's echo state for the space (v_46); ``{}`` if none
        (see migration 0068 for the member / owner shapes)."""
        row = await self._db.fetchone(
            "SELECT authority_echo_json FROM spaces WHERE id=?", (space_id,)
        )
        record = load_json(row["authority_echo_json"], {}) if row else {}
        return record if isinstance(record, dict) else {}

    async def set_authority_echo(self, space_id: str, record: dict | None) -> None:
        await self._db.enqueue(
            "UPDATE spaces SET authority_echo_json=? WHERE id=?",
            (dump_json(record) if record else None, space_id),
        )

    async def get_authority_config_epoch(self, space_id: str) -> int:
        """The authority-key epoch in force when this space's config was
        last applied (v_44)."""
        row = await self._db.fetchone(
            "SELECT authority_config_epoch FROM spaces WHERE id=?", (space_id,)
        )
        return int(row["authority_config_epoch"] or 0) if row else 0

    async def mark_config_authority(self, space_id: str) -> None:
        """Record that the config just applied was applied under the pin we
        hold now — a later baseline reset must not roll it back."""
        await self._db.enqueue(
            "UPDATE spaces SET authority_config_epoch=authority_key_epoch WHERE id=?",
            (space_id,),
        )

    async def mark_seed_shared(self, space_id: str) -> None:
        """Owner side: the signing seed for the CURRENT key was just shared
        with an admin household."""
        await self._db.enqueue(
            "UPDATE spaces SET authority_seed_shared_epoch=authority_key_epoch"
            " WHERE id=?",
            (space_id,),
        )

    async def get_seed_shared_epoch(self, space_id: str) -> int | None:
        row = await self._db.fetchone(
            "SELECT authority_seed_shared_epoch FROM spaces WHERE id=?", (space_id,)
        )
        if row is None or row["authority_seed_shared_epoch"] is None:
            return None
        return int(row["authority_seed_shared_epoch"])

    async def set_host_identity_pk(self, space_id: str, pk_hex: str) -> None:
        """Record the hosting household's Ed25519 identity pubkey (hex).

        Only meaningful on a *stub* of a remote space whose host we are not
        paired with: the §25.6 receiver needs it to verify the host's
        per-chunk signatures, and a mesh-joined member has no
        ``remote_instances`` row to read one from (#648).

        Callers MUST have verified that ``derive_instance_id(pk)`` matches
        the space's authenticated host before storing — this method does
        not re-check. Public key only; nothing secret goes in this column,
        so unlike :meth:`set_space_seed` it is not KEK-wrapped.
        """
        await self._db.enqueue(
            "UPDATE spaces SET host_identity_pk=? WHERE id=?",
            (pk_hex, space_id),
        )

    async def set_invited_by(
        self, space_id: str, instance_id: str | None, epoch: int | None = None
    ) -> None:
        """Record the delegated admin household that issued THIS household's
        invite into a space it does not own, with the authority-key epoch it
        PROVED (migration 0093, :mod:`socialhome.federation.host_equivalence`).
        Never written by ``save``."""
        await self._db.enqueue(
            "UPDATE spaces SET invited_by_instance=?, invited_by_epoch=? WHERE id=?",
            (instance_id, epoch if instance_id else None, space_id),
        )

    async def set_invited_by_epoch(self, space_id: str, epoch: int) -> None:
        """The inviting admin proved the seed of the key at *epoch* again (a
        re-proof after a rotation). The caller verified the proof."""
        await self._db.enqueue(
            "UPDATE spaces SET invited_by_epoch=?"
            " WHERE id=? AND invited_by_instance IS NOT NULL",
            (epoch, space_id),
        )

    async def get_invited_by_epoch(self, space_id: str) -> int | None:
        row = await self._db.fetchone(
            "SELECT invited_by_epoch FROM spaces WHERE id=?", (space_id,)
        )
        if row is None or row["invited_by_epoch"] is None:
            return None
        return int(row["invited_by_epoch"])

    async def set_owner_statement(
        self, space_id: str, statement_json: str | None
    ) -> None:
        """Store the owner's verified ownership statement (migration 0093).
        The caller verified it and its freshness. Never written by ``save``."""
        await self._db.enqueue(
            "UPDATE spaces SET owner_statement=? WHERE id=?",
            (statement_json, space_id),
        )

    async def expire_remote_invitations_except(
        self, space_id: str, keep_instance_ids: frozenset[str]
    ) -> None:
        """Expire this household's pending cross-household invitations into
        *space_id* from any household outside *keep_instance_ids* — after an
        accept seated the space under its owner, an invitation from another
        household can no longer be joined (migration 0093)."""
        keep = sorted(keep_instance_ids)
        sql = (
            "UPDATE space_invitations SET status='expired', join_snapshot=NULL"
            " WHERE space_id=? AND status='pending'"
            " AND remote_instance_id IS NOT NULL"
        )
        if keep:
            sql += f" AND remote_instance_id NOT IN ({','.join('?' * len(keep))})"
        await self._db.enqueue(sql, (space_id, *keep))

    async def get_invited_by(self, space_id: str) -> str | None:
        row = await self._db.fetchone(
            "SELECT invited_by_instance FROM spaces WHERE id=?",
            (space_id,),
        )
        if row is None or not row["invited_by_instance"]:
            return None
        return str(row["invited_by_instance"])

    async def get_host_identity_pk(self, space_id: str) -> str | None:
        """Return the host household's identity pubkey (hex), or ``None``.

        ``None`` for an owned space, for a stub whose host is a confirmed
        peer (the ``remote_instances`` row serves those), and for stubs
        seated before migration 0045.
        """
        row = await self._db.fetchone(
            "SELECT host_identity_pk FROM spaces WHERE id=?",
            (space_id,),
        )
        if row is None:
            return None
        return row["host_identity_pk"]

    async def get_gfs_channel(self, space_id: str) -> tuple[str, str] | None:
        """The opaque connection-server channel ``(channel_id, channel_pk)``
        this private space uses (v_51, migration 0077), or ``None``."""
        row = await self._db.fetchone(
            "SELECT gfs_channel_id, gfs_channel_pk FROM spaces WHERE id=?",
            (space_id,),
        )
        if row is None or not row["gfs_channel_id"] or not row["gfs_channel_pk"]:
            return None
        return str(row["gfs_channel_id"]), str(row["gfs_channel_pk"])

    async def set_gfs_channel(
        self, space_id: str, channel_id: str | None, channel_pk: str | None
    ) -> bool:
        """Point the space at a channel (``None`` forgets it). ``False`` for
        an unknown space. Several spaces may name one id (no first-come
        claim another space's owner could take): inbound frames try each
        and the content key decides."""
        changed = await self._db.enqueue_rowcount(
            "UPDATE spaces SET gfs_channel_id=?, gfs_channel_pk=? WHERE id=?",
            (channel_id, channel_pk if channel_id is not None else None, space_id),
        )
        return changed > 0

    async def spaces_for_gfs_channel(self, channel_id: str) -> list[str]:
        """Every space that names ``channel_id`` (normally exactly one)."""
        rows = await self._db.fetchall(
            "SELECT id FROM spaces WHERE gfs_channel_id=? ORDER BY id", (channel_id,)
        )
        return [str(r["id"]) for r in rows]

    async def list_channel_spaces(self) -> list[str]:
        """v_97 — every space here that uses a channel (the ring client
        takes ring frames only for their channels)."""
        rows = await self._db.fetchall(
            "SELECT id FROM spaces WHERE gfs_channel_id IS NOT NULL AND dissolved=0"
            " ORDER BY id"
        )
        return [str(r["id"]) for r in rows]

    async def get_gfs_channel_healed_at(self, space_id: str) -> str | None:
        """When the owner last replaced this space's channel after a
        take-over or a squat (UTC ISO 8601), or ``None`` — the per-space
        self-heal cooldown (migration 0077)."""
        row = await self._db.fetchone(
            "SELECT gfs_channel_healed_at FROM spaces WHERE id=?", (space_id,)
        )
        if row is None or not row["gfs_channel_healed_at"]:
            return None
        return str(row["gfs_channel_healed_at"])

    async def set_gfs_channel_healed_at(self, space_id: str, at: str) -> None:
        """Record a take-over replacement (``at``: UTC ISO 8601)."""
        await self._db.enqueue(
            "UPDATE spaces SET gfs_channel_healed_at=? WHERE id=?", (at, space_id)
        )

    async def set_owner_user_id(self, space_id: str, user_id: str | None) -> None:
        """Record the owner's ``user_id`` on a stub (migration 0070); ``None``
        forgets it (the owner changed and no roster has named the new one).

        Callers MUST take it from a roster the space's authenticated host
        sent (its ``role: "owner"`` entry on the host's own instance)."""
        await self._db.enqueue(
            "UPDATE spaces SET owner_user_id=? WHERE id=?",
            (user_id, space_id),
        )

    async def record_owner_change(self, space_id: str, owner_username: str) -> None:
        """Ownership moved: store the new ``owner_username`` (``save`` never
        rewrites the owner columns) and forget the recorded owner seat.

        Two callers: the HOST's own ``transfer_ownership`` (there
        ``owner_user_id`` stays NULL — ``users`` answers it), and a stub
        learning it from its host (a host roster names the new seat later).
        On a stub, callers MUST only pass a value from the space's
        authenticated host."""
        await self._db.enqueue(
            "UPDATE spaces SET owner_username=?, owner_user_id=NULL WHERE id=?",
            (owner_username, space_id),
        )

    async def get_owner_user_id(self, space_id: str) -> str | None:
        """The owner's ``user_id`` recorded on a stub, or ``None``."""
        row = await self._db.fetchone(
            "SELECT owner_user_id FROM spaces WHERE id=?",
            (space_id,),
        )
        if row is None:
            return None
        return row["owner_user_id"]

    async def list_by_type(self, space_type: SpaceType) -> list[Space]:
        rows = await self._db.fetchall(
            "SELECT * FROM spaces WHERE space_type=? AND dissolved=0 ORDER BY name",
            (space_type.value,),
        )
        return [s for s in (_row_to_space(d) for d in rows_to_dicts(rows)) if s]

    async def list_hosted_listings(
        self,
        own_instance_id: str,
        user_id: str,
        *,
        tiers: frozenset[SpaceType],
    ) -> list[HostedSpaceListing]:
        """Every non-dissolved space of the given *tiers* hosted by
        *own_instance_id*, with its seat count and *user_id*'s role / ban
        on it, sorted by name. One query — no per-space round-trip."""
        if not tiers:
            return []
        placeholders = ",".join("?" for _ in tiers)
        rows = await self._db.fetchall(
            f"""
            SELECT s.*,
                   {MEMBER_COUNT_SQL} AS listing_member_count,
                   {LISTED_FOLLOWER_COUNT_SQL} AS listing_follower_count,
                   (SELECT m.role FROM space_members m
                     WHERE m.space_id = s.id AND m.user_id = ?)
                       AS listing_caller_role,
                   EXISTS (SELECT 1 FROM space_bans b
                            WHERE b.space_id = s.id AND b.user_id = ?)
                       AS listing_caller_banned
              FROM spaces s
             WHERE s.owner_instance_id = ?
               AND s.dissolved = 0
               AND s.space_type IN ({placeholders})
             ORDER BY s.name
            """,
            (user_id, user_id, own_instance_id, *sorted(t.value for t in tiers)),
        )
        out: list[HostedSpaceListing] = []
        for d in rows_to_dicts(rows):
            space = _row_to_space(d)
            if space is None:
                continue
            out.append(
                HostedSpaceListing(
                    space=space,
                    member_count=int(d["listing_member_count"] or 0),
                    follower_count=_opt_count(d["listing_follower_count"]),
                    caller_role=d["listing_caller_role"],
                    caller_banned=bool(d["listing_caller_banned"]),
                )
            )
        return out

    async def list_for_user(self, user_id: str) -> list[Space]:
        """Return every active space *user_id* is a member of (§23.48).

        Sorted by space name. Dissolved spaces are excluded.
        """
        rows = await self._db.fetchall(
            """
            SELECT s.* FROM spaces s
              JOIN space_members m ON m.space_id = s.id
             WHERE m.user_id = ? AND s.dissolved = 0
             ORDER BY s.name
            """,
            (user_id,),
        )
        return [s for s in (_row_to_space(d) for d in rows_to_dicts(rows)) if s]

    async def mark_feed_read(self, space_id: str, user_id: str) -> None:
        """The user viewed the space's Feed now (migration 0103's marker
        on their own seat; no seat, no write)."""
        await self._db.enqueue(
            # Milliseconds: a post landing in the same second as the visit
            # is still compared right (``julianday`` reads both shapes).
            "UPDATE space_members"
            " SET feed_read_at = strftime('%Y-%m-%d %H:%M:%f', 'now')"
            " WHERE space_id = ? AND user_id = ?",
            (space_id, user_id),
        )

    async def count_members(self, space_id: str) -> int:
        """The space's member count (:data:`MEMBER_COUNT_SQL`); ``0`` for an
        unknown id."""
        row = await self._db.fetchone(
            f"SELECT {MEMBER_COUNT_SQL} AS n FROM spaces s WHERE s.id = ?",
            (space_id,),
        )
        return int(row["n"]) if row is not None else 0

    async def listing_counts(self, space_id: str) -> SpaceListingCounts | None:
        """The space's listing counts — members (:data:`MEMBER_COUNT_SQL`)
        and followers (:data:`LISTED_FOLLOWER_COUNT_SQL`: ``None`` for a
        space that takes no followers) in one query; ``None`` for an unknown
        id. The one builder every listing path shares (the GFS publish, the
        paired-household directory, the space page)."""
        row = await self._db.fetchone(
            f"SELECT {MEMBER_COUNT_SQL} AS members,"
            f" {LISTED_FOLLOWER_COUNT_SQL} AS followers"
            " FROM spaces s WHERE s.id = ?",
            (space_id,),
        )
        if row is None:
            return None
        return SpaceListingCounts(
            member_count=int(row["members"]),
            follower_count=_opt_count(row["followers"]),
        )

    async def holds_roster(self, space_id: str) -> bool:
        """Whether this household holds *space_id*'s roster: one of its
        people holds a member seat there (the host's owner always does). A
        household that only follows a space holds no roster, so its counts
        come from the space's shared listing instead."""
        row = await self._db.fetchone(
            "SELECT EXISTS (SELECT 1 FROM space_members"
            " WHERE space_id = ? AND role != 'subscriber') AS held",
            (space_id,),
        )
        return bool(row["held"]) if row is not None else False

    async def list_member_listings(self, user_id: str) -> list[MemberSpaceListing]:
        """Every active space *user_id* holds a seat in (as
        :meth:`list_for_user`), with the caller's role, the member count
        (local + remote seats, never a follower; a remote seat only while
        not tombstoned) and the newest feed post's time (else the space's
        own ``created_at``), normalised to naive UTC by ``datetime()`` — the
        column holds both SQLite's naive and Python's tz-aware ISO shape,
        which don't compare as strings. One query — no per-space round-trip."""
        rows = await self._db.fetchall(
            f"""
            SELECT s.*,
                   m.role AS listing_caller_role,
                   {MEMBER_COUNT_SQL} AS listing_member_count,
                   COALESCE(
                       (SELECT MAX(datetime(p.created_at)) FROM space_posts p
                         WHERE p.space_id = s.id AND p.deleted = 0
                           AND p.hidden_from_feed = 0),
                       datetime(s.created_at)
                   ) AS listing_last_activity_at,
                   CASE WHEN m.feed_read_at IS NULL THEN 0 ELSE
                     (SELECT COUNT(*) FROM space_posts p
                       WHERE p.space_id = s.id AND p.deleted = 0
                         AND p.hidden_from_feed = 0 AND p.author != m.user_id
                         AND julianday(p.created_at) > julianday(m.feed_read_at))
                   END AS listing_unread_posts
              FROM spaces s
              JOIN space_members m ON m.space_id = s.id
             WHERE m.user_id = ? AND s.dissolved = 0
             ORDER BY s.name
            """,
            (user_id,),
        )
        out: list[MemberSpaceListing] = []
        for d in rows_to_dicts(rows):
            space = _row_to_space(d)
            if space is None:
                continue
            out.append(
                MemberSpaceListing(
                    space=space,
                    role=d["listing_caller_role"],
                    member_count=int(d["listing_member_count"] or 0),
                    last_activity_at=d["listing_last_activity_at"],
                    unread_posts=int(d["listing_unread_posts"] or 0),
                )
            )
        return out

    async def list_location_shared_spaces_for_user(self, user_id: str) -> list[Space]:
        """Return every space where this user has opted in to location
        sharing (``location_share_enabled = 1``) AND the space has the
        feature on (``feature_location = 1``). Never a follower's seat
        (migration 0102 holds their flag at 0; this is belt and braces).

        Used by :class:`SpaceLocationOutbound` to fan a household
        ``PresenceUpdated`` out to the spaces that should receive a
        space-bound payload (§23.8.6). Both gates must be ON — the
        space-level admin toggle and the per-member opt-in.
        """
        rows = await self._db.fetchall(
            """
            SELECT s.* FROM spaces s
              JOIN space_members m ON m.space_id = s.id
             WHERE m.user_id = ?
               AND m.location_share_enabled = 1
               AND m.role <> 'subscriber'
               AND s.feature_location = 1
               AND s.dissolved = 0
             ORDER BY s.id
            """,
            (user_id,),
        )
        return [s for s in (_row_to_space(d) for d in rows_to_dicts(rows)) if s]

    async def list_user_memberships_with_location_feature(
        self, user_id: str
    ) -> list[dict]:
        """Return every space where *user_id* holds a member's seat (not a
        follower's — a follower can't share, owner decision 13) AND
        ``feature_location = 1``, sorted by space name.

        Each row carries the fields needed by
        ``GET /api/me/space-location-sharing``:
        ``space_id``, ``space_name``, ``space_emoji``,
        ``location_share_enabled``.
        """
        rows = await self._db.fetchall(
            """
            SELECT s.id         AS space_id,
                   s.name       AS space_name,
                   s.emoji      AS space_emoji,
                   m.location_share_enabled AS location_share_enabled
              FROM spaces s
              JOIN space_members m ON m.space_id = s.id
             WHERE m.user_id = ?
               AND m.role <> 'subscriber'
               AND s.feature_location = 1
               AND s.dissolved = 0
             ORDER BY s.name
            """,
            (user_id,),
        )
        return [
            {
                "space_id": r["space_id"],
                "space_name": r["space_name"],
                "space_emoji": r["space_emoji"],
                "location_share_enabled": bool(r["location_share_enabled"]),
            }
            for r in rows_to_dicts(rows)
        ]

    async def list_subscriptions_for_user(self, user_id: str) -> list[dict]:
        """Return ``[{space_id, subscribed_at}]`` for every space where
        *user_id* is a member with ``role='subscriber'``. Newest-joined
        first. Dissolved spaces excluded.

        Subscriptions are read-only memberships for public / global
        spaces — see :meth:`SpaceService.follow_space` for the
        write path. Distinct from the
        ``preferences_json['followed_space_ids']`` dashboard pin list
        used by :mod:`corner_service`, which is a per-user UI pin
        over spaces the user is *already* a full member of.
        """
        rows = await self._db.fetchall(
            """
            SELECT m.space_id AS space_id, m.joined_at AS subscribed_at
              FROM space_members m
              JOIN spaces s ON s.id = m.space_id
             WHERE m.user_id = ?
               AND m.role = 'subscriber'
               AND s.dissolved = 0
             ORDER BY m.joined_at DESC
            """,
            (user_id,),
        )
        return [
            {"space_id": r["space_id"], "subscribed_at": r["subscribed_at"]}
            for r in rows
        ]

    async def list_with_retention(self) -> list[Space]:
        rows = await self._db.fetchall(
            "SELECT * FROM spaces WHERE retention_days IS NOT NULL"
        )
        return [s for s in (_row_to_space(d) for d in rows_to_dicts(rows)) if s]

    async def list_all(self) -> list[Space]:
        """Return every active space hosted on this instance (admin).

        Used by the household-admin "all spaces" panel so the admin can
        survey + dissolve / transfer any space on the household.
        """
        rows = await self._db.fetchall(
            "SELECT * FROM spaces WHERE dissolved=0 ORDER BY name",
        )
        return [s for s in (_row_to_space(d) for d in rows_to_dicts(rows)) if s]

    async def mark_dissolved(self, space_id: str) -> None:
        await self._db.enqueue(
            "UPDATE spaces SET dissolved=1 WHERE id=?",
            (space_id,),
        )

    async def set_archived(
        self, space_id: str, archived: bool, reason: str | None = None
    ) -> None:
        """Soft archive flag + reason. Unlike :meth:`purge` this keeps all
        rows + media; the space stays readable but read-only.

        ``reason`` stamps *why* archived: ``'dissolved'`` (owner dissolved)
        or ``'removed'`` (this household removed). Omitting it (the default
        ``None``) clears the reason — so a normal admin archive carries NULL,
        and unarchiving (``set_archived(id, False)``) resets it to NULL too.
        """
        await self._db.enqueue(
            "UPDATE spaces SET archived=?, archived_reason=? WHERE id=?",
            (int(archived), reason, space_id),
        )

    async def purge(self, space_id: str) -> None:
        """Hard-delete the space and its entire content graph.

        Every space-scoped child table is declared ``REFERENCES
        spaces(id) ON DELETE CASCADE`` and the connection runs ``PRAGMA
        foreign_keys=ON`` (see ``db/database.py``), so dropping the
        parent row cascades the full graph — posts, comments, members,
        gallery albums/items, calendar, pages, tasks, stickies, content
        keys, the media-outbox rows, location pins — in one statement.
        ``space_instances`` has no foreign key; a trigger drops its rows
        with the space (migration 0160).
        Callers must collect any on-disk media filenames *before* calling
        this (the rows that point at them are gone afterwards).
        """
        await self._db.enqueue("DELETE FROM spaces WHERE id=?", (space_id,))

    async def update_age_gate(
        self,
        space_id: str,
        *,
        min_age: int | None = None,
    ) -> None:
        """§CP.F1: set the space's ``min_age`` child-protection gate.

        ``None`` means "don't change it" — callers pass the value they
        received in the federation payload.
        """
        if min_age is None:
            return
        await self._db.enqueue(
            "UPDATE spaces SET min_age=? WHERE id=?",
            (min_age, space_id),
        )

    async def increment_config_sequence(self, space_id: str) -> int:
        """Atomically bump ``spaces.config_sequence`` AND advance the config
        HLC, returning the new sequence.

        After the 0036 roster decouple this is the SOLE per-edit bumper of the
        config-LWW state, so it also ticks ``config_hlc`` in the same
        transaction: the HLC is read, ``tick(now_ms)``-ed off the current value
        (monotonic per node) and written back beside the incremented sequence.
        The advanced HLC rides on the row → picked up by the federation
        snapshot (``space_metadata_for_federation``); callers consume only the
        returned int, so the 8 config-edit call sites are unchanged.

        ``AsyncDatabase.transact`` runs the read + UPDATE inside a single
        ``BEGIN IMMEDIATE`` transaction so concurrent callers always see
        strictly increasing sequence numbers AND a strictly increasing HLC,
        even on SQLite builds that predate the ``RETURNING`` clause.
        """
        now_ms = int(datetime.now(UTC).timestamp() * 1000)

        def _run(conn):
            row = conn.execute(
                "SELECT config_sequence, config_hlc FROM spaces WHERE id=?",
                (space_id,),
            ).fetchone()
            if row is None:
                raise NotFoundError(f"space {space_id!r} not found")
            new_hlc = HLC.parse(row[1]).tick(now_ms)
            conn.execute(
                "UPDATE spaces SET config_sequence = config_sequence + 1, "
                "config_hlc = ? WHERE id=?",
                (str(new_hlc), space_id),
            )
            return int(row[0]) + 1

        return await self._db.transact(_run)

    async def increment_roster_sequence(self, space_id: str) -> int:
        """Atomically bump ``spaces.roster_sequence`` and return the new value.

        Mirrors :meth:`increment_config_sequence` but on the dedicated roster
        counter, so roster gossip versions advance independently of config-LWW
        versions. Same ``BEGIN IMMEDIATE`` UPDATE+SELECT so concurrent callers
        always see strictly increasing values.

        The new value is also above every seat version this household holds
        for the space. On the host that is always so. A member household's
        counter moves only with the config it is sent, while the seats it
        mirrors arrive at the HOST's versions (gossip, a snapshot, a rotation
        baseline) — so a delegated admin's removal, signed at its own lagging
        counter + 1, was BELOW the seat's version and every household dropped
        it as stale: the owner never heard of it and never retired the
        removed admin's key. (Capped one below the widest counter, so a
        forged huge version cannot overflow the next one.)
        """

        def _run(conn):
            cur = conn.execute(
                "UPDATE spaces SET roster_sequence = MIN(MAX(roster_sequence,"
                " COALESCE((SELECT MAX(member_version) FROM space_remote_members"
                " WHERE space_id = spaces.id), 0)), 9223372036854775806) + 1"
                " WHERE id=?",
                (space_id,),
            )
            if cur.rowcount == 0:
                raise NotFoundError(f"space {space_id!r} not found")
            row = conn.execute(
                "SELECT roster_sequence FROM spaces WHERE id=?",
                (space_id,),
            ).fetchone()
            return int(row[0])

        return await self._db.transact(_run)

    async def get_config_author(self, space_id: str) -> str | None:
        """Return the instance id that authored the last config edit we APPLIED.

        v_24 last-writer-wins tie-break key for concurrent same-sequence config
        edits from different admins (see migration 0032). ``None`` for a fresh
        space (never an applied edit) or an unknown space — NULL sorts below any
        real instance id, so an owner's first signed edit always wins the tie.
        """
        row = await self._db.fetchone(
            "SELECT config_author_instance FROM spaces WHERE id=?",
            (space_id,),
        )
        if row is None:
            return None
        return row["config_author_instance"]

    async def set_config_author(self, space_id: str, instance_id: str) -> None:
        """Record ``instance_id`` as the author of the last applied config edit.

        Written by the inbound apply path (and the local authoritative edit
        path) so a later equal-sequence edit can deterministically tie-break.
        """
        await self._db.enqueue(
            "UPDATE spaces SET config_author_instance=? WHERE id=?",
            (instance_id, space_id),
        )

    # ── Members ────────────────────────────────────────────────────────

    async def save_member(self, member: SpaceMember) -> SpaceMember:
        """Seat ``member`` or update the seat's roster columns.

        On an existing seat a ``None`` ``picture_hash`` keeps the held one:
        the per-space picture is owned by :meth:`set_member_profile` (the
        member's own edit, ``SPACE_MEMBER_PROFILE_UPDATED``, the §25.6
        ``member_pictures`` resource, a v_58 ``members`` reset), the only
        path that clears it. A
        roster write — a re-seat, or the §25.6 ``members`` catch-up, whose
        record carries no hash of ours — must never wipe it.
        """
        await self._db.enqueue(
            """
            INSERT INTO space_members(
                space_id, user_id, role, joined_at,
                history_visible_from, location_share_enabled,
                space_display_name, picture_hash
            ) VALUES(?, ?, ?, COALESCE(?, datetime('now')), ?, ?, ?, ?)
            ON CONFLICT(space_id, user_id) DO UPDATE SET
                role=excluded.role,
                history_visible_from=excluded.history_visible_from,
                location_share_enabled=excluded.location_share_enabled,
                space_display_name=excluded.space_display_name,
                picture_hash=COALESCE(excluded.picture_hash, picture_hash)
            """,
            (
                member.space_id,
                member.user_id,
                member.role,
                member.joined_at,
                member.history_visible_from,
                int(member.location_share_enabled),
                member.space_display_name,
                member.picture_hash,
            ),
        )
        return member

    async def set_member_profile(
        self,
        space_id: str,
        user_id: str,
        *,
        space_display_name: str | None = None,
        picture_hash: str | None | object = None,
    ) -> None:
        """Patch per-space profile fields without changing role / timestamps.

        ``picture_hash`` defaults to a sentinel (``None`` sentinel isn't
        usable because ``NULL`` is a valid "clear it" value). Callers pass
        the explicit new value.
        """
        await self._db.enqueue(
            """
            UPDATE space_members
               SET space_display_name=COALESCE(?, space_display_name),
                   picture_hash=?
             WHERE space_id=? AND user_id=?
            """,
            (space_display_name, picture_hash, space_id, user_id),
        )

    async def get_member(self, space_id: str, user_id: str) -> SpaceMember | None:
        row = await self._db.fetchone(
            "SELECT * FROM space_members WHERE space_id=? AND user_id=?",
            (space_id, user_id),
        )
        return _row_to_member(row_to_dict(row))

    async def list_members(self, space_id: str) -> list[SpaceMember]:
        rows = await self._db.fetchall(
            "SELECT * FROM space_members WHERE space_id=? ORDER BY joined_at",
            (space_id,),
        )
        return [m for m in (_row_to_member(d) for d in rows_to_dicts(rows)) if m]

    async def delete_member(self, space_id: str, user_id: str) -> None:
        await self._db.enqueue(
            "DELETE FROM space_members WHERE space_id=? AND user_id=?",
            (space_id, user_id),
        )

    async def set_role(
        self,
        space_id: str,
        user_id: str,
        role: str,
    ) -> None:
        if role not in (
            SpaceRole.OWNER,
            SpaceRole.ADMIN,
            SpaceRole.MODERATOR,
            SpaceRole.MEMBER,
        ):
            raise ValueError(f"invalid role {role!r}")
        await self._db.enqueue(
            "UPDATE space_members SET role=? WHERE space_id=? AND user_id=?",
            (role, space_id, user_id),
        )

    async def set_member_location_sharing(
        self,
        space_id: str,
        user_id: str,
        enabled: bool,
    ) -> bool:
        """Flip a member's ``location_share_enabled`` in this space.

        Returns ``True`` if the row existed and was updated; ``False``
        if no matching member row exists. Used by §23.8.8's
        member-self-service ``PATCH /spaces/{id}/members/me/location-sharing``
        endpoint and by the space admin UI.
        """
        existing = await self._db.fetchone(
            "SELECT 1 FROM space_members WHERE space_id=? AND user_id=?",
            (space_id, user_id),
        )
        if existing is None:
            return False
        await self._db.enqueue(
            "UPDATE space_members SET location_share_enabled=?"
            " WHERE space_id=? AND user_id=?",
            (1 if enabled else 0, space_id, user_id),
        )
        return True

    async def list_local_member_user_ids(self, space_id: str) -> list[str]:
        """Return ``user_id`` values for space members whose home instance is ours.

        Uses the join with ``users`` because local users are the only ones
        that appear in that table.
        """
        rows = await self._db.fetchall(
            """
            SELECT m.user_id FROM space_members m
             JOIN users u ON u.user_id = m.user_id
            WHERE m.space_id=?
            """,
            (space_id,),
        )
        return [r["user_id"] for r in rows]

    # ── Member instances ───────────────────────────────────────────────

    async def add_space_instance(
        self,
        space_id: str,
        instance_id: str,
    ) -> None:
        await self._db.enqueue(
            """
            INSERT INTO space_instances(space_id, instance_id)
            VALUES(?, ?)
            ON CONFLICT(space_id, instance_id) DO UPDATE SET
                last_seen_at=datetime('now')
            """,
            (space_id, instance_id),
        )

    async def set_space_instance_identity_pk(
        self, space_id: str, instance_id: str, pk_hex: str
    ) -> None:
        """Record a member household's identity key on its existing
        ``space_instances`` row for ONE space (migration 0078's column).
        UPDATE-only: never creates membership. The caller checked
        ``derive_instance_id(pk) == instance_id``."""
        await self._db.enqueue(
            "UPDATE space_instances SET identity_pk=?"
            " WHERE space_id=? AND instance_id=?",
            (pk_hex, space_id, instance_id),
        )

    async def get_space_instance_identity_pk(
        self, space_id: str, instance_id: str
    ) -> str | None:
        """The identity key recorded for *instance_id* on its
        ``space_instances`` row of *space_id*, or ``None``."""
        row = await self._db.fetchone(
            "SELECT identity_pk FROM space_instances"
            " WHERE space_id=? AND instance_id=?",
            (space_id, instance_id),
        )
        if row is None or not row["identity_pk"]:
            return None
        return str(row["identity_pk"])

    async def set_space_instance_mailbox(
        self, space_id: str, instance_id: str, mailbox_json: str | None
    ) -> None:
        """Store the mailbox JSON of one (space, household) row (migration
        0144; since v_89 the household's member card and the directory
        bookkeeping). UPDATE-only: never creates membership."""
        await self._db.enqueue(
            "UPDATE space_instances SET mailbox=? WHERE space_id=? AND instance_id=?",
            (mailbox_json, space_id, instance_id),
        )

    async def list_space_instance_mailboxes(self) -> list[tuple[str, str, str]]:
        """Every ``(space_id, instance_id, mailbox_json)`` with a mailbox."""
        rows = await self._db.fetchall(
            "SELECT space_id, instance_id, mailbox FROM space_instances"
            " WHERE mailbox IS NOT NULL"
        )
        return [(r["space_id"], r["instance_id"], r["mailbox"]) for r in rows]

    async def get_space_instance_mailbox(
        self, space_id: str, instance_id: str
    ) -> str | None:
        """One (space, household) row's mailbox JSON, or ``None``."""
        row = await self._db.fetchone(
            "SELECT mailbox FROM space_instances WHERE space_id=? AND instance_id=?",
            (space_id, instance_id),
        )
        return row["mailbox"] if row is not None else None

    async def remove_space_instance(
        self,
        space_id: str,
        instance_id: str,
    ) -> None:
        await self._db.enqueue(
            "DELETE FROM space_instances WHERE space_id=? AND instance_id=?",
            (space_id, instance_id),
        )

    async def list_member_instances(self, space_id: str) -> list[str]:
        rows = await self._db.fetchall(
            "SELECT instance_id FROM space_instances WHERE space_id=?",
            (space_id,),
        )
        return [r["instance_id"] for r in rows]

    async def list_spaces_with_instances(self) -> list[str]:
        """Every space that has at least one ``space_instances`` row."""
        rows = await self._db.fetchall(
            "SELECT DISTINCT space_id FROM space_instances ORDER BY space_id"
        )
        return [r["space_id"] for r in rows]

    async def instance_in_any_space(self, instance_id: str) -> bool:
        """Whether *instance_id* still shares any space with us at all.

        The question a §D2b space-scoped seat's lifetime turns on: that
        ``remote_instances`` row exists solely because the two households
        shared a space, so when the last one goes the row (and its keys)
        has nothing left to authorize.
        """
        row = await self._db.fetchone(
            "SELECT 1 FROM space_instances WHERE instance_id=? LIMIT 1",
            (instance_id,),
        )
        return row is not None

    # ── Bans ───────────────────────────────────────────────────────────

    async def ban_member(
        self,
        space_id: str,
        user_id: str,
        banned_by: str,
        *,
        identity_pk: str | None = None,
        reason: str | None = None,
        owner_ban: bool = False,
    ) -> None:
        """Ban ``user_id`` and drop its seat. A re-ban keeps the first
        banner (P7b Fable review I1 — an admin's re-ban never turns the
        owner's ban into its own) unless ``owner_ban``: the OWNER's ban
        always becomes the owner's (re-review I-B)."""
        # One transaction: the ban row and the seat delete land together
        # or not at all. Two ``enqueue`` calls were two transactions (each
        # awaited its own commit, and the writer isolates statements in
        # savepoints) — a failure between them left a ban beside a live
        # seat, i.e. a banned user who could still read the space.
        async with UnitOfWork(self._db) as uow:
            await uow.exec(
                """
                INSERT INTO space_bans(
                    space_id, user_id, identity_pk, banned_by, reason
                )
                VALUES(?, ?, ?, ?, ?)
                ON CONFLICT(space_id, user_id) DO UPDATE SET
                    identity_pk=excluded.identity_pk,
                    banned_by=CASE WHEN ? THEN excluded.banned_by
                        ELSE COALESCE(space_bans.banned_by, excluded.banned_by)
                    END,
                    reason=excluded.reason
                """,
                (space_id, user_id, identity_pk, banned_by, reason, int(owner_ban)),
            )
            await uow.exec(
                "DELETE FROM space_members WHERE space_id=? AND user_id=?",
                (space_id, user_id),
            )

    async def unban_member(self, space_id: str, user_id: str) -> None:
        await self._db.enqueue(
            "DELETE FROM space_bans WHERE space_id=? AND user_id=?",
            (space_id, user_id),
        )

    async def is_banned(self, space_id: str, user_id: str) -> bool:
        row = await self._db.fetchone(
            "SELECT 1 FROM space_bans WHERE space_id=? AND user_id=?",
            (space_id, user_id),
        )
        return row is not None

    async def list_bans(self, space_id: str) -> list[dict]:
        rows = await self._db.fetchall(
            "SELECT * FROM space_bans WHERE space_id=? ORDER BY banned_at",
            (space_id,),
        )
        return rows_to_dicts(rows)

    # A household ban (``space_instance_bans``, 0001) covers every person of
    # that household. The §24.11 ban step and the space fan-out read the
    # same table (``federation_repo``); seat removal is the service's job.

    async def ban_household(
        self,
        space_id: str,
        instance_id: str,
        *,
        reason: str | None = None,
        banned_by: str | None = None,
        owner_ban: bool = False,
    ) -> None:
        """Ban a whole household; the banner rule of :meth:`ban_member`."""
        await self._db.enqueue(
            """
            INSERT INTO space_instance_bans(space_id, instance_id, reason, banned_by)
            VALUES(?, ?, ?, ?)
            ON CONFLICT(space_id, instance_id) DO UPDATE SET
                reason=excluded.reason,
                -- An unknown banner (NULL, before 0157) takes the first named.
                banned_by=CASE WHEN ? THEN excluded.banned_by
                    ELSE COALESCE(space_instance_bans.banned_by, excluded.banned_by)
                END
            """,
            (space_id, instance_id, reason, banned_by, int(owner_ban)),
        )

    async def ban_banned_by(
        self,
        space_id: str,
        *,
        user_id: str | None = None,
        instance_id: str | None = None,
    ) -> str | None:
        """Who banned the person ``user_id`` or the household
        ``instance_id`` (P7b: only the owner lifts the owner's ban);
        ``None`` for no ban or an unknown banner."""
        if user_id:
            row = await self._db.fetchone(
                "SELECT banned_by FROM space_bans WHERE space_id=? AND user_id=?",
                (space_id, user_id),
            )
        elif instance_id:
            row = await self._db.fetchone(
                "SELECT banned_by FROM space_instance_bans"
                " WHERE space_id=? AND instance_id=?",
                (space_id, instance_id),
            )
        else:
            return None
        return str(row[0]) if row is not None and row[0] else None

    async def unban_household(self, space_id: str, instance_id: str) -> None:
        await self._db.enqueue(
            "DELETE FROM space_instance_bans WHERE space_id=? AND instance_id=?",
            (space_id, instance_id),
        )

    async def is_household_banned(self, space_id: str, instance_id: str) -> bool:
        row = await self._db.fetchone(
            "SELECT 1 FROM space_instance_bans WHERE space_id=? AND instance_id=?",
            (space_id, instance_id),
        )
        return row is not None

    async def list_household_bans(self, space_id: str) -> list[dict]:
        rows = await self._db.fetchall(
            "SELECT space_id, instance_id, banned_at, reason, banned_by"
            " FROM space_instance_bans WHERE space_id=? ORDER BY banned_at",
            (space_id,),
        )
        return rows_to_dicts(rows)

    # ── Moderation queue ──────────────────────────────────────────────

    async def insert_moderation_item(
        self,
        item: SpaceModerationItem,
    ) -> None:
        await self._db.enqueue(
            "INSERT INTO" + _MODERATION_INSERT, _moderation_insert_params(item)
        )

    async def insert_moderation_item_if_absent(
        self,
        item: SpaceModerationItem,
    ) -> bool:
        """Store a federated submission (v_43) unless its id is held already
        — True when this call stored it. A replayed or re-delivered item
        never overwrites the first copy (its status, its content)."""
        changed = await self._db.enqueue_rowcount(
            "INSERT OR IGNORE INTO" + _MODERATION_INSERT,
            _moderation_insert_params(item),
        )
        return changed > 0

    async def list_moderation_queue(
        self,
        space_id: str,
        *,
        status: ModerationStatus | None = None,
        limit: int = 100,
    ) -> list[SpaceModerationItem]:
        if status is None:
            rows = await self._db.fetchall(
                "SELECT * FROM space_moderation_queue WHERE space_id=? "
                "AND feature != '' ORDER BY submitted_at DESC LIMIT ?",
                (space_id, int(limit)),
            )
        else:
            rows = await self._db.fetchall(
                "SELECT * FROM space_moderation_queue "
                "WHERE space_id=? AND status=? "
                "ORDER BY submitted_at DESC LIMIT ?",
                (space_id, status.value, int(limit)),
            )
        return _moderation_items(rows)

    async def get_moderation_item(
        self,
        item_id: str,
    ) -> SpaceModerationItem | None:
        row = await self._db.fetchone(
            "SELECT * FROM space_moderation_queue WHERE id=?",
            (item_id,),
        )
        return _row_to_moderation_item(row_to_dict(row))

    async def claim_moderation_item(
        self,
        item_id: str,
        *,
        status: ModerationStatus,
        reviewed_by: str | None,
        reason: str | None = None,
        from_statuses: tuple[ModerationStatus, ...] = (ModerationStatus.PENDING,),
    ) -> bool:
        """Move an item in one of ``from_statuses`` (default: PENDING) to
        ``status`` — True only for the one caller whose conditional UPDATE
        won. Two moderators approving at once (or an approve racing the
        expiry sweep) leave exactly one winner, so the content is persisted
        once. A federated approval (v_43) also claims a REJECTED row —
        approve beats reject, so every household converges on the content
        that was published."""
        allowed = sorted({s.value for s in from_statuses})
        if not allowed:
            return False
        marks = ",".join("?" for _ in allowed)
        changed = await self._db.enqueue_rowcount(
            f"""
            UPDATE space_moderation_queue
               SET status=?, reviewed_by=?, reviewed_at=?, rejection_reason=?
             WHERE id=? AND status IN ({marks})
            """,
            (
                status.value,
                reviewed_by,
                datetime.now(UTC).isoformat(),
                reason,
                item_id,
                *allowed,
            ),
        )
        return changed > 0

    async def release_moderation_item(
        self, item_id: str, *, claimed_status: ModerationStatus
    ) -> bool:
        """Undo a claim whose apply persisted nothing, so the item can be
        retried. Conditional on the status the caller claimed: it never
        reopens an item somebody else decided (or the expiry sweep moved)
        in between. True when the item is pending again."""
        changed = await self._db.enqueue_rowcount(
            """
            UPDATE space_moderation_queue
               SET status='pending', reviewed_by=NULL, reviewed_at=NULL,
                   rejection_reason=NULL
             WHERE id=? AND status=?
            """,
            (item_id, claimed_status.value),
        )
        return changed > 0

    async def count_pending(
        self, space_id: str, *, submitted_by: str | None = None
    ) -> int:
        if submitted_by is None:
            row = await self._db.fetchone(
                "SELECT COUNT(*) AS n FROM space_moderation_queue "
                "WHERE space_id=? AND status='pending'",
                (space_id,),
            )
        else:
            row = await self._db.fetchone(
                "SELECT COUNT(*) AS n FROM space_moderation_queue "
                "WHERE space_id=? AND status='pending' AND submitted_by=?",
                (space_id, submitted_by),
            )
        return int(row["n"]) if row is not None else 0

    async def count_pending_from_instance(self, space_id: str, instance_id: str) -> int:
        """Pending items whose submitter holds a seat (any) on
        ``instance_id`` in this space — the per-sender-household cap on
        federated submissions (v_43)."""
        row = await self._db.fetchone(
            "SELECT COUNT(*) AS n FROM space_moderation_queue q "
            "WHERE q.space_id=? AND q.status='pending' AND q.submitted_by IN ("
            "SELECT m.user_id FROM space_remote_members m "
            "WHERE m.space_id=? AND m.instance_id=?)",
            (space_id, space_id, instance_id),
        )
        return int(row["n"]) if row is not None else 0

    async def mark_release_requested(self, item_id: str, *, reviewed_by: str) -> bool:
        """Note on a PENDING item that this reviewer household approved it
        and asked the host to publish it (v_43) — it stays pending until the
        host's decision arrives."""
        changed = await self._db.enqueue_rowcount(
            "UPDATE space_moderation_queue SET reviewed_by=?, reviewed_at=? "
            "WHERE id=? AND status='pending'",
            (reviewed_by, datetime.now(UTC).isoformat(), item_id),
        )
        return changed > 0

    async def revive_moderation_item(self, item: SpaceModerationItem) -> bool:
        """Make an EXPIRED copy of ``item`` pending again, with the content
        the space's host just re-sent — a household that stopped reviewing
        purged it (:meth:`drop_pending_from_others`) and reviews again. Only
        an expired row of the same space and submitter; a decided one is
        never reopened."""
        changed = await self._db.enqueue_rowcount(
            "UPDATE space_moderation_queue SET status='pending', feature=?, "
            "action=?, payload_json=?, current_snapshot=?, submitted_at=?, "
            "expires_at=?, reviewed_by=NULL, reviewed_at=NULL, "
            "rejection_reason=NULL "
            "WHERE id=? AND space_id=? AND submitted_by=? AND status='expired'",
            (
                item.feature,
                item.action,
                dump_json(item.payload),
                item.current_snapshot,
                _iso_ts(item.submitted_at),
                _iso_ts(item.expires_at),
                item.id,
                item.space_id,
                item.submitted_by,
            ),
        )
        return changed > 0

    async def list_moderation_open(
        self, space_id: str, now: datetime, *, limit: int
    ) -> list[SpaceModerationItem]:
        """Every item of ``space_id`` held here whose review window is
        still open — any status, pending first, then the newest — for the
        moderation catch-up (what a household echoes, what the host
        compares it with)."""
        rows = await self._db.fetchall(
            "SELECT * FROM space_moderation_queue "
            "WHERE space_id=? AND feature != '' AND expires_at>? "
            "ORDER BY (status='pending') DESC, submitted_at DESC LIMIT ?",
            (space_id, now.isoformat(), int(limit)),
        )
        return _moderation_items(rows)

    async def fill_moderation_tombstone(self, item: SpaceModerationItem) -> bool:
        """Give a decision tombstone (an early decision, v_43) the content of
        the submission that arrived late. Its decided status stays."""
        changed = await self._db.enqueue_rowcount(
            "UPDATE space_moderation_queue SET feature=?, action=?, "
            "submitted_by=?, payload_json=?, current_snapshot=?, "
            "submitted_at=?, expires_at=? WHERE id=? AND space_id=? AND feature=''",
            (
                item.feature,
                item.action,
                item.submitted_by,
                dump_json(item.payload),
                item.current_snapshot,
                _iso_ts(item.submitted_at),
                _iso_ts(item.expires_at),
                item.id,
                item.space_id,
            ),
        )
        return changed > 0

    async def count_moderation_tombstones(self, from_instance: str) -> int:
        """Contentless decision tombstones a household's decisions left."""
        row = await self._db.fetchone(
            "SELECT COUNT(*) AS n FROM space_moderation_queue WHERE feature='' "
            "AND json_extract(current_snapshot, '$.tombstone_from')=?",
            (from_instance,),
        )
        return int(row["n"]) if row is not None else 0

    async def delete_stale_tombstones(self, before: datetime) -> int:
        """Drop contentless tombstones decided before ``before``."""
        return await self._db.enqueue_rowcount(
            "DELETE FROM space_moderation_queue WHERE feature='' "
            "AND COALESCE(reviewed_at, submitted_at) < ?",
            (before.isoformat(),),
        )

    async def drop_pending_from_others(
        self, space_id: str, *, keep_submitters: frozenset[str]
    ) -> int:
        """Expire every pending item of ``space_id`` NOT submitted by one of
        ``keep_submitters`` and NULL its content — a household that no
        longer reviews the space holds nobody else's pending words."""
        keep = sorted(keep_submitters)
        marks = ",".join("?" for _ in keep) or "''"
        return await self._db.enqueue_rowcount(
            "UPDATE space_moderation_queue SET status='expired', "
            "payload_json=NULL, current_snapshot=NULL, reviewed_at=? "
            f"WHERE space_id=? AND status='pending' AND submitted_by NOT IN ({marks})",
            (datetime.now(UTC).isoformat(), space_id, *keep),
        )

    async def list_moderation_for_submitter(
        self,
        space_id: str,
        user_id: str,
        *,
        status: ModerationStatus | None = None,
        limit: int = 100,
    ) -> list[SpaceModerationItem]:
        if status is None:
            rows = await self._db.fetchall(
                "SELECT * FROM space_moderation_queue "
                "WHERE space_id=? AND submitted_by=? "
                "ORDER BY submitted_at DESC LIMIT ?",
                (space_id, user_id, int(limit)),
            )
        else:
            rows = await self._db.fetchall(
                "SELECT * FROM space_moderation_queue "
                "WHERE space_id=? AND submitted_by=? AND status=? "
                "ORDER BY submitted_at DESC LIMIT ?",
                (space_id, user_id, status.value, int(limit)),
            )
        return _moderation_items(rows)

    async def list_pending_for_target(
        self, space_id: str, feature: str, target_id: str
    ) -> list[SpaceModerationItem]:
        rows = await self._db.fetchall(
            "SELECT * FROM space_moderation_queue "
            "WHERE space_id=? AND feature=? AND status='pending' "
            "AND json_extract(payload_json, '$.target_id')=? "
            "ORDER BY submitted_at",
            (space_id, feature, target_id),
        )
        return _moderation_items(rows)

    async def expire_due(self, now: datetime) -> list[SpaceModerationItem]:
        """Mark every PENDING item past ``expires_at`` EXPIRED and return
        the ones this sweep moved (claimed one by one, so an approve racing
        the sweep keeps its own outcome)."""
        rows = await self._db.fetchall(
            "SELECT * FROM space_moderation_queue "
            "WHERE status='pending' AND expires_at<=?",
            (now.isoformat(),),
        )
        moved: list[SpaceModerationItem] = []
        for item in _moderation_items(rows):
            if await self.claim_moderation_item(
                item.id, status=ModerationStatus.EXPIRED, reviewed_by=None
            ):
                moved.append(
                    replace(item, status=ModerationStatus.EXPIRED, reviewed_at=now)
                )
        return moved

    async def purge_payloads(self, before: datetime) -> int:
        """NULL the content of decided / expired items older than
        ``before``. The row stays for audit; the words do not."""
        return await self._db.enqueue_rowcount(
            """
            UPDATE space_moderation_queue
               SET payload_json=NULL, current_snapshot=NULL
             WHERE status != 'pending'
               AND (payload_json IS NOT NULL OR current_snapshot IS NOT NULL)
               AND COALESCE(reviewed_at, submitted_at) < ?
            """,
            (before.isoformat(),),
        )

    # ── Invite tokens ──────────────────────────────────────────────────

    async def create_invite_token(
        self,
        space_id: str,
        created_by: str,
        *,
        uses: int = 1,
        expires_at: str | None = None,
        token: str | None = None,
        role: str = SpaceRole.MEMBER.value,
        gfs_id: str | None = None,
        gfs_token: str | None = None,
        gfs_url: str | None = None,
        via: str = INVITE_VIA_GFS,
        bound_instance_id: str | None = None,
        bound_user_id: str | None = None,
    ) -> str:
        """Mint one invite token and return it.

        ``expires_at`` is an optional UTC timestamp; ``None`` means the
        token never expires and only ``uses`` limits it. Every current
        writer passes the tz-aware ISO 8601 shape
        (``datetime.now(timezone.utc).isoformat()``), but
        :meth:`consume_invite_token` normalises with SQLite's
        ``datetime()`` so the naive ``"YYYY-MM-DD HH:MM:SS"`` shape is
        accepted too.

        ``role`` is the seat the redeemer lands in (``member`` /
        ``subscriber`` / ``admin``); the CHECK in migration 0053 is the
        on-disk authority and ``owner`` is not in it. ``token`` lets the
        caller supply the value it already put inside a published invite
        blob — the GFS publish has to happen before the row exists (see
        ``SpaceService.create_invite_link``), so the token string is
        minted there and handed down rather than generated here.
        ``gfs_*`` record the one connection server the blob was parked
        on, so a later revoke can take it down. ``via`` is the link's type
        (migration 0079): ``gfs`` (redeemable through the connection-server
        relay) or ``internal`` (paired / mesh households only).
        ``bound_instance_id`` / ``bound_user_id`` (migration 0143) make the
        token redeemable by that household and person only — the token an
        approval of an "Ask to join" through the GFS mints; an invite link
        leaves both ``None`` (a bearer token).
        """
        if via not in INVITE_VIAS:
            raise ValueError(f"unknown invite link type {via!r}")
        token = token or uuid.uuid4().hex
        await self._db.enqueue(
            """
            INSERT INTO space_invite_tokens(
                token, space_id, created_by, uses_remaining, expires_at,
                role, gfs_id, gfs_token, gfs_url, uses_total, via,
                bound_instance_id, bound_user_id
            ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                token,
                space_id,
                created_by,
                uses,
                expires_at,
                role,
                gfs_id,
                gfs_token,
                gfs_url,
                # The minted total, kept because ``uses_remaining`` is
                # decremented in place and the admin list wants
                # "3 of 10 left".
                uses,
                via,
                bound_instance_id,
                bound_user_id,
            ),
        )
        return token

    async def get_live_invite_token(self, token: str) -> dict | None:
        """One still-redeemable invite token by its string, or ``None``.

        A **read**: it never touches ``uses_remaining``. Its caller is
        ``GET /api/invite-links/{token}/code``, which hands back the full
        pasteable code for a link that is still live.

        It used to have a second caller: the cross-household redeem
        peeked here to refuse a ``subscriber`` seat before spending a
        use, because ``space_remote_members`` had no row shape for a
        remote reader. Migration 0054 gave it one, so a Follower link now
        redeems like any other and the peek is gone.

        "Live" is the same predicate :meth:`list_live_invite_tokens`
        uses — uses left, and not past ``expires_at`` — with both sides of
        the expiry comparison wrapped in SQLite's ``datetime()`` for the
        reason spelled out on :meth:`consume_invite_token`. It is
        deliberately NOT an authorization check: the row it returns still
        has to go through the consume, whose single atomic UPDATE is what
        actually holds the line against two redeems racing for the last
        use.
        """
        row = await self._db.fetchone(
            """
            SELECT token, space_id, created_by, uses_remaining, created_at,
                   expires_at, role, gfs_id, gfs_token, gfs_url, uses_total,
                   via
              FROM space_invite_tokens
             WHERE token=?
               AND uses_remaining > 0
               AND (
                    expires_at IS NULL
                    OR datetime(expires_at) > datetime('now')
               )
            """,
            (token,),
        )
        if row is None:
            return None
        return {
            "token": row[0],
            "space_id": row[1],
            "created_by": row[2],
            "uses_remaining": row[3],
            "created_at": row[4],
            "expires_at": row[5],
            "role": row[6] or SpaceRole.MEMBER.value,
            "gfs_id": row[7],
            "gfs_token": row[8],
            "gfs_url": row[9],
            "uses_total": row[10],
            "via": row[11] or INVITE_VIA_GFS,
        }

    async def consume_invite_token(
        self,
        token: str,
        *,
        redeemer_user_id: str | None = None,
        redeemer_instance_id: str | None = None,
    ) -> dict | None:
        """Decrement a token's remaining uses and return its metadata.

        A token bound to a household / person (migration 0143 — the one an
        approval of an "Ask to join" through the GFS mints) is consumed only
        by that ``redeemer_instance_id`` and ``redeemer_user_id``; to anyone
        else it reads as dead, in the same statement.

        Returns ``None`` if the token does not exist, has expired, has
        already been fully consumed, or — when ``redeemer_user_id`` is
        given — that user is banned from the token's space, or (with
        ``redeemer_instance_id``) that household is (P7b household ban).

        **``redeemer_user_id`` folds the §13.7 ban into the same atomic
        UPDATE.** The cross-instance redeem used to consume first and check
        the ban afterwards, with no refund: a banned household could burn a
        20-use invite link in twenty requests, and the differential answer
        ("denied" vs "exhausted") told it its own ban status one user at a
        time. As one statement the counter never moves for a banned
        redeemer, so there is nothing to burn and nothing to learn.

        Both sides of the expiry guard are wrapped in SQLite's
        ``datetime()``. ``expires_at`` holds tz-aware ISO 8601
        (``2026-09-18T14:52:14.331881+00:00``) while ``datetime('now')``
        yields the naive ``2026-09-18 15:52:14`` shape — and SQLite
        compares TEXT lexicographically, where ``"T"`` (0x54) sorts above
        ``" "`` (0x20). A raw comparison therefore reported an *expired*
        token as still valid for the whole UTC day it expired on.
        ``datetime()`` parses both shapes, converts a non-UTC offset to
        UTC, and returns the naive form, so the two sides are comparable.
        An unparseable value yields NULL, which fails the guard closed.
        """

        def _run(conn):
            cur = conn.execute(
                """
                UPDATE space_invite_tokens
                   SET uses_remaining = uses_remaining - 1
                 WHERE token=?
                   AND uses_remaining > 0
                   AND (
                        expires_at IS NULL
                        OR datetime(expires_at) > datetime('now')
                   )
                   AND (
                        ? IS NULL
                        OR NOT EXISTS (
                            SELECT 1 FROM space_bans
                             WHERE space_bans.space_id
                                   = space_invite_tokens.space_id
                               AND space_bans.user_id = ?
                        )
                   )
                   AND (
                        ? IS NULL
                        OR NOT EXISTS (
                            SELECT 1 FROM space_instance_bans
                             WHERE space_instance_bans.space_id
                                   = space_invite_tokens.space_id
                               AND space_instance_bans.instance_id = ?
                        )
                   )
                   AND (bound_instance_id IS NULL OR bound_instance_id IS ?)
                   AND (bound_user_id IS NULL OR bound_user_id IS ?)
                """,
                (
                    token,
                    redeemer_user_id,
                    redeemer_user_id,
                    redeemer_instance_id,
                    redeemer_instance_id,
                    redeemer_instance_id,
                    redeemer_user_id,
                ),
            )
            if cur.rowcount == 0:
                return None
            row = conn.execute(
                """
                SELECT space_id, created_by, uses_remaining, expires_at, role,
                       via, gfs_id, bound_instance_id
                  FROM space_invite_tokens WHERE token=?
                """,
                (token,),
            ).fetchone()
            if row is None:
                return None
            return {
                "space_id": row[0],
                "created_by": row[1],
                "uses_remaining": row[2],
                "expires_at": row[3],
                # The seat the issuer decided on at mint time. Every
                # redeem path (local accept, §D2 ACK, §D2b bootstrap)
                # reads it from here — never from the redeem request.
                "role": row[4] or SpaceRole.MEMBER.value,
                # The link's type (0079): a redeem that arrived over the
                # connection-server relay is refused for an ``internal``
                # link — read here, never from the redeem request.
                "via": row[5] or INVITE_VIA_GFS,
                # The GFS connection the link was parked on, if any — a
                # grandfathered link that unlocks ``private_gfs`` makes it
                # the space's channel server.
                "gfs_id": row[6],
                # Migration 0143 — the household an approval's token is
                # bound to (``None`` for an ordinary link).
                "bound_instance_id": row[7],
            }

        return await self._db.transact(_run)

    async def release_invite_token_use(self, token: str) -> None:
        """Give back one use :meth:`consume_invite_token` took.

        The compensating half of a cross-household redeem whose ACK never
        reached the joiner (the connection server refused the reply, or
        the space did not fit it): the joiner holds nothing, so the use it
        was charged is handed back and the link keeps working. Capped at
        ``uses_total`` in the same statement, so a stray release can never
        mint a use the admin did not grant; a revoked (deleted) token is
        simply not there to release. Only ever called for a use the SAME
        redeem just consumed — the counter stays single-use under
        concurrency because the consume itself is the atomic guard.
        """
        await self._db.enqueue(
            """
            UPDATE space_invite_tokens
               SET uses_remaining = uses_remaining + 1
             WHERE token=?
               AND (uses_total IS NULL OR uses_remaining < uses_total)
            """,
            (token,),
        )

    async def get_invite_token_space_id(self, token: str) -> str | None:
        """The space a token was minted for, whatever state it is in.

        Unlike :meth:`get_live_invite_token` this also answers for a spent
        or expired token. Its caller is the retry of a redeem whose ACK
        was lost after the issuer committed it: the redeemer is already
        seated, the single use is gone, and the issuer answers with the
        ACK again rather than a DENY. A revoked (deleted) token reads
        ``None``. A read — never an authorization on its own.
        """
        row = await self._db.fetchone(
            "SELECT space_id FROM space_invite_tokens WHERE token=?",
            (token,),
        )
        return str(row[0]) if row is not None else None

    async def list_live_invite_tokens(self, space_id: str) -> list[dict]:
        """Every still-redeemable invite token of ``space_id``, newest first.

        Expired and exhausted tokens are excluded: they are not links any
        more, and listing them would invite an owner to "revoke" rows that
        already grant nothing. So are tokens bound to one household and
        person — an approval's answer, never a link. The expiry comparison wraps both sides in
        ``datetime()`` for the same reason
        :meth:`consume_invite_token` does — the two stored shapes
        (``…T…+00:00`` and ``… …``) do not compare lexically.
        """
        rows = await self._db.fetchall(
            """
            SELECT token, space_id, created_by, uses_remaining, created_at,
                   expires_at, role, gfs_id, gfs_token, gfs_url, uses_total,
                   via
              FROM space_invite_tokens
             WHERE space_id=?
               AND uses_remaining > 0
               AND (
                    expires_at IS NULL
                    OR datetime(expires_at) > datetime('now')
               )
               -- A bound token answers one approval (an admin's or a
               -- follow's, v_96); it is not a link the admins share.
               AND bound_instance_id IS NULL
             ORDER BY created_at DESC, token DESC
            """,
            (space_id,),
        )
        return rows_to_dicts(rows)

    async def get_invite_token_role(self, space_id: str, token: str) -> str | None:
        """The seat ``token`` grants in ``space_id`` — any row, live or not
        (a revoke works on spent links too) — or ``None``. Scoped to the
        space like :meth:`delete_invite_token`."""
        row = await self._db.fetchone(
            "SELECT role FROM space_invite_tokens WHERE space_id=? AND token=?",
            (space_id, token),
        )
        if row is None:
            return None
        return str(row[0] or SpaceRole.MEMBER.value)

    async def delete_invite_token(self, space_id: str, token: str) -> dict | None:
        """Delete one invite token and return the row it deleted.

        Scoped to ``space_id`` so an admin of one space can never revoke
        another space's link by guessing a token. Returns ``None`` when
        there was nothing to delete — that is what makes revoke
        idempotent. The row comes back so the caller can take the blob
        down on the connection server named in its ``gfs_*`` columns.
        """

        def _run(conn):
            row = conn.execute(
                """
                SELECT token, space_id, created_by, uses_remaining, created_at,
                       expires_at, role, gfs_id, gfs_token, gfs_url,
                       uses_total, via
                  FROM space_invite_tokens
                 WHERE space_id=? AND token=?
                """,
                (space_id, token),
            ).fetchone()
            if row is None:
                return None
            conn.execute(
                "DELETE FROM space_invite_tokens WHERE space_id=? AND token=?",
                (space_id, token),
            )
            return {
                "token": row[0],
                "space_id": row[1],
                "created_by": row[2],
                "uses_remaining": row[3],
                "created_at": row[4],
                "expires_at": row[5],
                "role": row[6] or SpaceRole.MEMBER.value,
                "gfs_id": row[7],
                "gfs_token": row[8],
                "gfs_url": row[9],
                "uses_total": row[10],
                "via": row[11] or INVITE_VIA_GFS,
            }

        return await self._db.transact(_run)

    async def delete_invite_tokens_via(self, space_id: str, via: str) -> list[dict]:
        """Delete every invite token of ``space_id`` of type ``via`` and
        return the deleted rows — the owner turned a private space's
        connection-server option OFF, so its ``gfs`` links must stop
        working (and come down wherever they were parked)."""

        def _run(conn):
            rows = conn.execute(
                """
                SELECT token, gfs_id, gfs_token, gfs_url
                  FROM space_invite_tokens
                 WHERE space_id=? AND via=?
                """,
                (space_id, via),
            ).fetchall()
            conn.execute(
                "DELETE FROM space_invite_tokens WHERE space_id=? AND via=?",
                (space_id, via),
            )
            return [
                {"token": r[0], "gfs_id": r[1], "gfs_token": r[2], "gfs_url": r[3]}
                for r in rows
            ]

        return await self._db.transact(_run)

    # ── Invitations ────────────────────────────────────────────────────

    async def save_invitation(
        self,
        space_id: str,
        invited_user_id: str,
        invited_by: str,
        *,
        ttl_days: int = 7,
    ) -> str:
        invitation_id = uuid.uuid4().hex
        expires = (datetime.now(UTC) + timedelta(days=ttl_days)).isoformat()
        await self._db.enqueue(
            """
            INSERT INTO space_invitations(
                id, space_id, invited_user_id, invited_by, expires_at
            ) VALUES(?, ?, ?, ?, ?)
            """,
            (invitation_id, space_id, invited_user_id, invited_by, expires),
        )
        return invitation_id

    async def save_remote_invitation(
        self,
        space_id: str,
        *,
        invited_by: str,
        remote_instance_id: str,
        remote_user_id: str,
        invite_token: str,
        space_display_hint: str | None = None,
        ttl_minutes: int = 15,
        join_snapshot: str | None = None,
    ) -> str:
        """§D1b — persist a cross-household private-space invitation.

        ``remote_instance_id`` + ``remote_user_id`` identify the peer-side
        counterparty. Semantics of the pair depend on whether this row
        is stored on the host (=invitee's identity) or on the invitee's
        household (=inviter's identity). Rows on both sides share the
        same ``invite_token`` so the accept envelope can round-trip.

        ``join_snapshot`` (invitee side, migration 0093) is the issuer's
        sealed ``space_meta`` the accept seats the stub from. ``expires_at``
        is informational on the invitee side: nothing enforces it (the
        listing, the accept and the issuer's answer check all ignore it).
        """
        invitation_id = uuid.uuid4().hex
        expires = (datetime.now(UTC) + timedelta(minutes=ttl_minutes)).isoformat()
        await self._db.enqueue(
            """
            INSERT INTO space_invitations(
                id, space_id, invited_user_id, invited_by,
                remote_instance_id, remote_user_id, invite_token,
                space_display_hint, expires_at, join_snapshot
            ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                invitation_id,
                space_id,
                remote_user_id,
                invited_by,
                remote_instance_id,
                remote_user_id,
                invite_token,
                space_display_hint,
                expires,
                join_snapshot,
            ),
        )
        return invitation_id

    async def get_invitation(self, invitation_id: str) -> dict | None:
        row = await self._db.fetchone(
            "SELECT * FROM space_invitations WHERE id=?",
            (invitation_id,),
        )
        return row_to_dict(row)

    async def get_invitation_by_token(self, token: str) -> dict | None:
        # ``invite_token`` is partial-UNIQUE in the schema (where
        # invite_token IS NOT NULL), so at most one row can match.
        row = await self._db.fetchone(
            "SELECT * FROM space_invitations WHERE invite_token=?",
            (token,),
        )
        return row_to_dict(row)

    async def list_pending_remote_invites_for(
        self,
        user_id: str,
    ) -> list[dict]:
        """Inbound cross-household invites still waiting on the user's
        accept/decline. ``remote_user_id`` is the invitee on both sides
        (set to the local user's user_id when the row lives on the
        invitee's household).
        """
        rows = await self._db.fetchall(
            """
            SELECT * FROM space_invitations
             WHERE remote_user_id=?
               AND remote_instance_id IS NOT NULL
               AND status='pending'
             ORDER BY created_at DESC
            """,
            (user_id,),
        )
        return rows_to_dicts(rows)

    async def list_pending_local_invites_for(
        self,
        user_id: str,
    ) -> list[dict]:
        """Pending same-household invites where ``user_id`` is the
        invitee. Symmetric to :meth:`list_pending_remote_invites_for`
        but for the local-add flow Pascal asked for: an admin's
        "add member" no longer seats the user immediately — they get
        a row here and have to accept it. ``remote_instance_id IS
        NULL`` distinguishes local from cross-household invites; both
        live in the same table.
        """
        rows = await self._db.fetchall(
            """
            SELECT * FROM space_invitations
             WHERE invited_user_id=?
               AND remote_instance_id IS NULL
               AND status='pending'
             ORDER BY created_at DESC
            """,
            (user_id,),
        )
        return rows_to_dicts(rows)

    async def is_user_remote_member(
        self,
        space_id: str,
        user_id: str,
    ) -> bool:
        row = await self._db.fetchone(
            """
            SELECT 1 FROM space_invitations
             WHERE space_id=? AND remote_user_id=?
               AND remote_instance_id IS NOT NULL
               AND remote_instance_id != ''
               AND status='accepted'
             LIMIT 1
            """,
            (space_id, user_id),
        )
        return row is not None

    async def update_invitation_status(
        self,
        invitation_id: str,
        status: str,
    ) -> None:
        if status not in ("pending", "accepted", "declined", "expired"):
            raise ValueError(f"invalid invitation status {status!r}")
        # An answered invitation's join snapshot (migration 0093) has done
        # its job — drop it with the pending state.
        await self._db.enqueue(
            "UPDATE space_invitations SET status=?,"
            " join_snapshot=CASE WHEN ?='pending' THEN join_snapshot END"
            " WHERE id=?",
            (status, status, invitation_id),
        )

    async def count_pending_remote_invitations(
        self, issuer_instance_id: str, *, space_id: str | None = None
    ) -> int:
        """Pending invitations this household received from
        *issuer_instance_id* (optionally for one *space_id*), with or
        without a join snapshot — what the receive-side caps bound
        (migration 0093). Received means addressed to one of OUR users (a
        host-side row names the remote invitee). A row pending for more than
        90 days no longer counts, so stale ones never hold a slot forever."""
        sql = (
            "SELECT COUNT(*) AS n FROM space_invitations"
            " WHERE remote_instance_id=? AND status='pending'"
            " AND EXISTS (SELECT 1 FROM users u"
            " WHERE u.user_id = space_invitations.remote_user_id)"
            " AND datetime(created_at) > datetime('now', '-90 days')"
        )
        params: tuple = (issuer_instance_id,)
        if space_id is not None:
            sql += " AND space_id=?"
            params = (issuer_instance_id, space_id)
        row = await self._db.fetchone(sql, params)
        return int(row["n"]) if row is not None else 0

    async def list_unjoined_invitation_stubs(
        self, own_instance_id: str | None
    ) -> list[str]:
        """Stubs a cross-household invitation seated before migration 0093
        that nobody here ever joined: a space we do not own, with no local
        member and at least one received invitation, none of them accepted.
        A follower is a member (read-only role), so its space is never
        matched; a row left from a GFS follow-only mirror (``mirror_gfs_id``)
        is never matched either — migration 0155 owns those. Invite-link
        stubs have no invitation row."""
        rows = await self._db.fetchall(
            """
            SELECT s.id FROM spaces s
             WHERE s.owner_instance_id != ?
               AND s.mirror_gfs_id IS NULL
               AND NOT EXISTS (SELECT 1 FROM space_members m WHERE m.space_id = s.id)
               AND EXISTS (
                   SELECT 1 FROM space_invitations i
                    WHERE i.space_id = s.id AND i.remote_instance_id IS NOT NULL)
               AND NOT EXISTS (
                   SELECT 1 FROM space_invitations i
                    WHERE i.space_id = s.id AND i.status = 'accepted')
             ORDER BY s.id
            """,
            (own_instance_id or "",),
        )
        return [str(r["id"]) for r in rows]

    async def supersede_pending_remote_invitations(
        self, space_id: str, issuer_instance_id: str, user_id: str
    ) -> None:
        """Expire the pending invitations *issuer_instance_id* sent our
        *user_id* for *space_id* — a newer one from them (or the accept of
        one) supersedes them, so re-invites never pile up (migration 0093)."""
        await self._db.enqueue(
            "UPDATE space_invitations SET status='expired', join_snapshot=NULL"
            " WHERE space_id=? AND remote_instance_id=? AND remote_user_id=?"
            " AND status='pending'",
            (space_id, issuer_instance_id, user_id),
        )

    async def expire_snapshotless_remote_invitations(self, space_id: str) -> int:
        """Expire the pending received invitations into *space_id* that
        carry no join snapshot (pre-0093: they relied on a pre-seated stub).
        Returns how many."""
        row = await self._db.fetchone(
            "SELECT COUNT(*) AS n FROM space_invitations WHERE space_id=?"
            " AND status='pending' AND remote_instance_id IS NOT NULL"
            " AND join_snapshot IS NULL",
            (space_id,),
        )
        await self._db.enqueue(
            "UPDATE space_invitations SET status='expired' WHERE space_id=?"
            " AND status='pending' AND remote_instance_id IS NOT NULL"
            " AND join_snapshot IS NULL",
            (space_id,),
        )
        return int(row["n"]) if row is not None else 0

    # ── Join requests ──────────────────────────────────────────────────

    async def save_join_request(
        self,
        space_id: str,
        user_id: str,
        *,
        message: str | None = None,
        ttl_days: float = 7,
        remote_applicant_instance_id: str | None = None,
        remote_applicant_pk: str | None = None,
        request_id: str | None = None,
        requested_role: str | None = None,
        area_verdict: str | None = None,
        gfs_relay: str | None = None,
    ) -> str:
        """Persist a pending join request. For cross-household (§D2)
        requests pass ``remote_applicant_instance_id`` and optionally
        ``remote_applicant_pk``. The ``request_id`` arg lets the
        federation-inbound handler reuse the wire id so
        :data:`SPACE_JOIN_REQUEST_APPROVED` round-trips match.

        ``area_verdict`` (``inside`` / ``edge``) — a local community's
        verdict on the location the join carried (migration 0111), so the
        admins see "near the edge"; the location itself is never stored.

        ``gfs_relay`` — JSON relay contact of a household that asked
        through a GFS (migration 0143): where the answer goes back sealed.

        ``requested_role`` — a pending admin elevation is unique per
        (space, household, user id) (migration 0148): when one is already
        pending, nothing is inserted and ITS id is returned, so a caller
        that passed ``request_id`` can tell (the ids differ).
        """
        rid = request_id or uuid.uuid4().hex
        expires = (datetime.now(UTC) + timedelta(days=ttl_days)).isoformat()
        # Twice: a conflicting elevation answered between our insert and the
        # read-back leaves the key free again, so the second insert lands.
        for _ in range(2):
            inserted = await self._db.enqueue_rowcount(
                """
                INSERT INTO space_join_requests(
                    id, space_id, user_id, message, expires_at,
                    remote_applicant_instance_id, remote_applicant_pk,
                    requested_role, area_verdict, gfs_relay
                ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT DO NOTHING
                """,
                (
                    rid,
                    space_id,
                    user_id,
                    message,
                    expires,
                    remote_applicant_instance_id,
                    remote_applicant_pk,
                    requested_role,
                    area_verdict,
                    gfs_relay,
                ),
            )
            if inserted or requested_role is None:
                break
            row = await self._db.fetchone(
                """
                SELECT id FROM space_join_requests
                 WHERE space_id=? AND user_id=?
                   AND IFNULL(remote_applicant_instance_id, '')=?
                   AND status='pending' AND requested_role=?
                """,
                (
                    space_id,
                    user_id,
                    remote_applicant_instance_id or "",
                    requested_role,
                ),
            )
            if row is not None:
                return str(row["id"])
        return rid

    async def has_live_pending_join_request(
        self,
        space_id: str,
        user_id: str,
        *,
        remote_applicant_instance_id: str,
    ) -> bool:
        """Is ``user_id``'s request to the household
        ``remote_applicant_instance_id`` for ``space_id`` still pending AND
        not past its ``expires_at``? The applicant's "already asked" check
        for a follow (v_96): a request the host dropped without a word is
        asked again once it expired, before the sweep marks it. A pending
        admin elevation is not a join request."""
        row = await self._db.fetchone(
            """
            SELECT 1 FROM space_join_requests
             WHERE space_id=? AND user_id=?
               AND remote_applicant_instance_id=?
               AND status='pending'
               AND IFNULL(requested_role, '') != 'admin'
               AND datetime(expires_at) > datetime('now')
             LIMIT 1
            """,
            (space_id, user_id, remote_applicant_instance_id),
        )
        return row is not None

    async def has_approved_join_request(
        self,
        space_id: str,
        user_id: str,
        *,
        remote_applicant_instance_id: str,
        within_days: int,
    ) -> bool:
        """Did an admin approve ``user_id`` of ``remote_applicant_instance_id``
        joining ``space_id`` in the last ``within_days`` days? (A local
        community seats such a person on their redeem without another
        check: the approval was the decision.) An auto-approved follow
        (v_96, ``reviewed_by`` NULL) counts too: it is approved only after
        the same area check said inside (an edge or outside follow is
        refused — following a local community is inside only), so it
        stands for that decision."""
        row = await self._db.fetchone(
            """
            SELECT 1 FROM space_join_requests
             WHERE space_id=? AND user_id=?
               AND remote_applicant_instance_id=?
               AND status='approved'
               AND requested_role IS NULL
               AND datetime(reviewed_at) >= datetime('now', ?)
             LIMIT 1
            """,
            (
                space_id,
                user_id,
                remote_applicant_instance_id,
                f"-{int(within_days)} days",
            ),
        )
        return row is not None

    async def get_join_request(self, request_id: str) -> dict | None:
        """One join request, whatever its status — ``None`` when unknown."""
        row = await self._db.fetchone(
            "SELECT * FROM space_join_requests WHERE id=?", (request_id,)
        )
        return row_to_dict(row)

    async def set_join_request_gfs_relay(self, request_id: str, gfs_relay: str) -> None:
        """Replace a request's ``gfs_relay`` JSON (migration 0143) — the
        applicant keeps the host's approval in it until the redeem seated
        the person."""
        await self._db.enqueue(
            "UPDATE space_join_requests SET gfs_relay=? WHERE id=?",
            (gfs_relay, request_id),
        )

    async def list_pending_gfs_join_requests(
        self, *, space_id: str | None = None
    ) -> list[dict]:
        """Pending requests that crossed the GFS (``gfs_relay`` set), oldest
        first — of one space (the host's cap) or all (the applicant's
        resume of approved-but-unseated requests)."""
        if space_id is None:
            rows = await self._db.fetchall(
                "SELECT * FROM space_join_requests"
                " WHERE status='pending' AND gfs_relay IS NOT NULL"
                " ORDER BY requested_at"
            )
        else:
            rows = await self._db.fetchall(
                "SELECT * FROM space_join_requests"
                " WHERE status='pending' AND gfs_relay IS NOT NULL AND space_id=?"
                " ORDER BY requested_at",
                (space_id,),
            )
        return rows_to_dicts(rows)

    async def list_recent_gfs_join_requests(
        self, user_id: str, *, within_hours: int
    ) -> list[dict]:
        """*user_id*'s requests that crossed the GFS (``gfs_relay`` set),
        asked in the last *within_hours*, newest first, whatever their
        status — the newest per space says whether its host's last answer
        was "busy". The caller tells our own copies (``gfs_relay`` side
        ``applicant``) from a host's."""
        rows = await self._db.fetchall(
            "SELECT * FROM space_join_requests"
            " WHERE user_id=? AND gfs_relay IS NOT NULL"
            " AND requested_at >= datetime('now', ?)"
            " ORDER BY requested_at DESC, rowid DESC",
            (user_id, f"-{int(within_hours)} hours"),
        )
        return rows_to_dicts(rows)

    async def list_pending_join_requests(
        self,
        space_id: str,
    ) -> list[dict]:
        rows = await self._db.fetchall(
            """
            SELECT * FROM space_join_requests
             WHERE space_id=? AND status='pending'
             ORDER BY requested_at
            """,
            (space_id,),
        )
        return rows_to_dicts(rows)

    async def list_pending_join_request_space_ids_for_user(
        self,
        user_id: str,
        *,
        own_instance_id: str,
    ) -> list[str]:
        """Spaces ``user_id`` of THIS household has a pending request for.

        A request is keyed by (household, user id), and a remote ``user_id``
        is whatever the other household sends — so a row another household
        filed under this user id is not theirs. Each household's copy names
        the OTHER party in ``remote_applicant_instance_id``; the host's copy
        is told apart the way the inbound answer check does
        (``federation_inbound/space_invites.py``): a request for a space
        this household owns, or an admin elevation (the applicant's side
        never records one). Ours are a local request (no other party) and
        our outgoing copy (the other party is the host)."""
        rows = await self._db.fetchall(
            """
            SELECT DISTINCT r.space_id FROM space_join_requests AS r
             WHERE r.user_id=? AND r.status='pending'
               AND (
                    r.remote_applicant_instance_id IS NULL
                    OR (
                        r.requested_role IS NULL
                        AND NOT EXISTS (
                            SELECT 1 FROM spaces AS s
                             WHERE s.id = r.space_id
                               AND s.owner_instance_id = ?
                        )
                    )
               )
            """,
            (user_id, own_instance_id),
        )
        return [r["space_id"] for r in rows]

    async def update_join_request_status(
        self,
        request_id: str,
        status: str,
        *,
        reviewed_by: str | None = None,
    ) -> None:
        if status not in ("pending", "approved", "denied", "expired", "withdrawn"):
            raise ValueError(f"invalid join request status {status!r}")
        await self._db.enqueue(
            """
            UPDATE space_join_requests
               SET status=?, reviewed_by=?, reviewed_at=datetime('now')
             WHERE id=?
            """,
            (status, reviewed_by, request_id),
        )

    async def answer_join_request(
        self,
        request_id: str,
        status: str,
        *,
        reviewed_by: str | None = None,
    ) -> bool:
        """Answer a *pending* join request — the one atomic step two admins
        (or two inbound replies) race on. ``True`` when this call moved it
        out of ``pending``; ``False`` when it was answered already (or is
        unknown), so the caller sends, seats and announces nothing."""
        if status not in ("approved", "denied", "expired", "withdrawn"):
            raise ValueError(f"invalid join request answer {status!r}")
        changed = await self._db.enqueue_rowcount(
            """
            UPDATE space_join_requests
               SET status=?, reviewed_by=?, reviewed_at=datetime('now')
             WHERE id=? AND status='pending'
            """,
            (status, reviewed_by, request_id),
        )
        return changed == 1

    async def list_expired_join_requests(self) -> list[dict]:
        rows = await self._db.fetchall(
            """
            SELECT * FROM space_join_requests
             WHERE status='pending'
               -- An empty or unreadable expiry (``datetime()`` → NULL) reads
               -- as expired: a request is never pending forever.
               AND (
                    datetime(expires_at) IS NULL
                    OR datetime(expires_at) < datetime('now')
               )
            """,
        )
        return rows_to_dicts(rows)

    async def prune_settled_remote_approvals(self, *, older_than_days: int) -> int:
        """Delete what a remote approval leaves behind once nothing can use
        it any more (v_96: GFS follows add up to 120 of each per hour per
        space). Returns how many rows went.

        * An automatic (follow) approval — ``approved``, ``reviewed_by``
          NULL, a remote household — answered more than
          ``older_than_days`` ago (past the window
          :meth:`has_approved_join_request` honours it for), with no live
          token bound to that household and person left. An admin's
          approval stays (the admins' record).
        * A token bound to one household and person (an approval's answer,
          never a link) created more than ``older_than_days`` ago and spent
          or expired: a lost ACK's retry reads a spent one
          (:meth:`get_invite_token_space_id`) only while the relay queue
          holds it, a day.

        ``expires_at`` comparisons go through ``datetime()``
        (:meth:`consume_invite_token`); an unreadable one reads as expired.
        """
        window = f"-{int(older_than_days)} days"

        def _run(conn) -> int:
            rows = conn.execute(
                """
                DELETE FROM space_join_requests
                 WHERE status='approved'
                   AND reviewed_by IS NULL
                   AND requested_role IS NULL
                   AND remote_applicant_instance_id IS NOT NULL
                   AND datetime(reviewed_at) < datetime('now', ?)
                   AND NOT EXISTS (
                        SELECT 1 FROM space_invite_tokens AS t
                         WHERE t.space_id = space_join_requests.space_id
                           AND t.bound_instance_id
                               = space_join_requests.remote_applicant_instance_id
                           AND t.bound_user_id = space_join_requests.user_id
                           AND t.uses_remaining > 0
                           AND (
                                t.expires_at IS NULL
                                OR datetime(t.expires_at) > datetime('now')
                           )
                   )
                """,
                (window,),
            ).rowcount
            tokens = conn.execute(
                """
                DELETE FROM space_invite_tokens
                 WHERE bound_instance_id IS NOT NULL
                   AND datetime(created_at) < datetime('now', ?)
                   AND (
                        uses_remaining <= 0
                        OR (
                            expires_at IS NOT NULL
                            AND IFNULL(datetime(expires_at) <= datetime('now'), 1)
                        )
                   )
                """,
                (window,),
            ).rowcount
            return int(rows) + int(tokens)

        return await self._db.transact(_run)

    # ── Sidebar + aliases ──────────────────────────────────────────────

    async def pin_sidebar(
        self,
        user_id: str,
        space_id: str,
        position: int,
    ) -> None:
        await self._db.enqueue(
            """
            INSERT INTO pinned_sidebar_spaces(user_id, space_id, position)
            VALUES(?, ?, ?)
            ON CONFLICT(user_id, space_id) DO UPDATE SET position=excluded.position
            """,
            (user_id, space_id, position),
        )

    async def unpin_sidebar(self, user_id: str, space_id: str) -> None:
        await self._db.enqueue(
            "DELETE FROM pinned_sidebar_spaces WHERE user_id=? AND space_id=?",
            (user_id, space_id),
        )

    async def set_space_alias(
        self,
        space_id: str,
        local_username: str,
        alias: str,
    ) -> None:
        await self._db.enqueue(
            """
            INSERT INTO space_aliases(space_id, local_username, alias)
            VALUES(?, ?, ?)
            ON CONFLICT(space_id, local_username) DO UPDATE SET
                alias=excluded.alias,
                updated_at=datetime('now')
            """,
            (space_id, local_username, alias),
        )

    async def get_space_alias(
        self,
        space_id: str,
        local_username: str,
    ) -> str | None:
        row = await self._db.fetchone(
            "SELECT alias FROM space_aliases WHERE space_id=? AND local_username=?",
            (space_id, local_username),
        )
        return row["alias"] if row else None

    # ── Sidebar links ──────────────────────────────────────────────────

    async def list_links(self, space_id: str) -> list[dict]:
        rows = await self._db.fetchall(
            "SELECT id, label, url, position FROM space_links "
            "WHERE space_id=? ORDER BY position, label",
            (space_id,),
        )
        return [
            {
                "id": r["id"],
                "label": r["label"],
                "url": r["url"],
                "position": int(r["position"] or 0),
            }
            for r in rows
        ]

    async def upsert_link(
        self,
        *,
        link_id: str,
        space_id: str,
        label: str,
        url: str,
        position: int,
    ) -> None:
        await self._db.enqueue(
            """
            INSERT INTO space_links(id, space_id, label, url, position)
            VALUES(?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                label=excluded.label,
                url=excluded.url,
                position=excluded.position
            """,
            (link_id, space_id, label, url, position),
        )

    async def delete_link(self, link_id: str) -> None:
        await self._db.enqueue(
            "DELETE FROM space_links WHERE id=?",
            (link_id,),
        )

    async def get_link(self, link_id: str) -> dict | None:
        row = await self._db.fetchone(
            "SELECT id, space_id, label, url, position FROM space_links WHERE id=?",
            (link_id,),
        )
        if row is None:
            return None
        return {
            "id": row["id"],
            "space_id": row["space_id"],
            "label": row["label"],
            "url": row["url"],
            "position": int(row["position"] or 0),
        }


# ─── Row → domain mapping ─────────────────────────────────────────────────


def _opt_count(value: int | None) -> int | None:
    """A count column that may be ``NULL`` (no number declared). Only the
    follower count can be (``LISTED_FOLLOWER_COUNT_SQL``); a member count
    always has a number."""
    return None if value is None else int(value)


def _row_to_space(row: dict | None) -> Space | None:
    if row is None:
        return None
    features = SpaceFeatures.from_row(row)
    # Lenient: a malformed stored value is dropped; an unknown name stays.
    exempt = normalize_retention_exempt_types(
        load_json(row.get("retention_exempt_json"), [])
    )
    return Space(
        id=row["id"],
        name=row["name"],
        description=row.get("description"),
        emoji=row.get("emoji"),
        owner_instance_id=row["owner_instance_id"],
        owner_username=row["owner_username"],
        identity_public_key=row["identity_public_key"],
        config_sequence=int(row.get("config_sequence") or 0),
        roster_sequence=int(row.get("roster_sequence") or 0),
        config_hlc=str(row.get("config_hlc") or "0-0"),
        authority_key_epoch=int(row.get("authority_key_epoch") or 0),
        features=features,
        space_type=SpaceType(row.get("space_type", "private")),
        join_mode=JoinMode(row.get("join_mode", "invite_only")),
        join_code=row.get("join_code"),
        retention_days=row.get("retention_days"),
        retention_exempt_types=exempt,
        lat=row.get("lat"),
        lon=row.get("lon"),
        radius_km=row.get("radius_km"),
        bot_enabled=bool_col(row.get("bot_enabled", 0)),
        allow_here_mention=bool_col(row.get("allow_here_mention", 0)),
        dissolved=bool_col(row.get("dissolved", 0)),
        archived=bool_col(row.get("archived", 0)),
        archived_reason=row.get("archived_reason"),
        about_markdown=row.get("about_markdown"),
        cover_hash=row.get("cover_hash"),
        icon_hash=row.get("icon_hash"),
        tz=row.get("tz") or "UTC",
        min_age=int(row.get("min_age") or 0),
        category=row.get("category"),
        gfs_servers=signed_gfs_server_list_from_column(row.get("gfs_servers")),
        owner_statement=row.get("owner_statement"),
    )


def _row_to_member(row: dict | None) -> SpaceMember | None:
    if row is None:
        return None
    return SpaceMember(
        space_id=row["space_id"],
        user_id=row["user_id"],
        role=row.get("role", "member"),
        joined_at=row["joined_at"],
        history_visible_from=row.get("history_visible_from"),
        location_share_enabled=bool_col(row.get("location_share_enabled", 0)),
        space_display_name=row.get("space_display_name"),
        picture_hash=row.get("picture_hash"),
    )


def _iso_ts(value) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.isoformat()
    return str(value)


def _parse_ts(value) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value
    try:
        return datetime.fromisoformat(str(value))
    except ValueError:
        return None


#: The column list + placeholders of a moderation-queue insert (after
#: ``INSERT INTO`` / ``INSERT OR IGNORE INTO``).
_MODERATION_INSERT = """ space_moderation_queue(
    id, space_id, feature, action, submitted_by,
    payload_json, current_snapshot,
    submitted_at, expires_at, status,
    reviewed_by, reviewed_at, rejection_reason
) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"""


def _moderation_insert_params(item: SpaceModerationItem) -> tuple:
    return (
        item.id,
        item.space_id,
        item.feature,
        item.action,
        item.submitted_by,
        dump_json(item.payload),
        item.current_snapshot,
        _iso_ts(item.submitted_at),
        _iso_ts(item.expires_at),
        item.status.value,
        item.reviewed_by,
        _iso_ts(item.reviewed_at),
        item.rejection_reason,
    )


def _moderation_items(rows) -> list[SpaceModerationItem]:
    return [
        item
        for item in (_row_to_moderation_item(d) for d in rows_to_dicts(rows))
        if item
    ]


def _row_to_moderation_item(row: dict | None) -> SpaceModerationItem | None:
    if row is None:
        return None
    try:
        status = ModerationStatus(row.get("status") or "pending")
    except ValueError:
        status = ModerationStatus.PENDING
    return SpaceModerationItem(
        id=row["id"],
        space_id=row["space_id"],
        feature=row.get("feature", ""),
        action=row.get("action", ""),
        submitted_by=row.get("submitted_by", ""),
        payload=load_json(row.get("payload_json"), default={}),
        current_snapshot=row.get("current_snapshot"),
        submitted_at=_parse_ts(row.get("submitted_at")) or datetime.now(UTC),
        expires_at=_parse_ts(row.get("expires_at")) or datetime.now(UTC),
        status=status,
        reviewed_by=row.get("reviewed_by"),
        reviewed_at=_parse_ts(row.get("reviewed_at")),
        rejection_reason=row.get("rejection_reason"),
    )
