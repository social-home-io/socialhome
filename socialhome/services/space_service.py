"""Space service — spaces, membership, invites, join requests, space posts.

Covers the core space lifecycle a v1 household needs:

* Create and dissolve a space (owner only).
* Update space name / features / join-mode / retention (owner or admin)
  with an atomic ``config_sequence`` bump for federation ordering.
* Member management — add / remove / set-role / list, plus bans.
* Invites (create token, accept), join requests (open→approve/deny).
* Space posts — create, edit, delete, reactions, comments. The ``posts``
  access level (§4.3, :class:`ContentAccessMixin`) gates create / edit /
  delete on every household: ``admin_only`` refuses non-admins (moderators
  included); ``moderated`` queues a member's post on the host.

Permissions enforced here (route layer never duplicates them):

* ``_require_member(space_id, user_id)`` for any read or member-level
  mutation.
* ``_require_admin_or_owner`` — **settings authority**
  (``SETTINGS_AUTHORITY_ROLES``: owner / admin) — for config updates,
  bans, invites, members and roles.
* ``_require_content_authority`` — **content authority**
  (``CONTENT_AUTHORITY_ROLES``: owner / admin / moderator) — for the
  moderation queue and edits / deletes of other people's posts and
  comments.
* ``_require_owner`` for dissolve + ownership transfer.
* Role changes follow :func:`role_change_allowed` (owner: admin /
  moderator / member; admin: member ↔ moderator only).

Polls, tasks, pages and calendar events on a space are delegated to their
own sibling services. The space-posts code here deliberately stops short
of them.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import hashlib
import logging
import re
import time
import unicodedata
import uuid
import weakref
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

import orjson

from ..crypto import (
    derive_instance_id,
    ed25519_public_key,
    generate_identity_keypair,
)
from ..domain.emoji import MAX_EMOJI_CODEPOINTS
from ..domain.errors import (
    ImageTooLargeError,
    NotFoundError,
    SpaceEmojiTooLongError,
    SpaceItemTooLargeError,
    SpaceNameTooLongError,
    SpaceNotPublishableError,
    TierChangeRequiredError,
    WrongTypeError,
)
from ..domain.relay_media_frame import (
    COUNTER_MAX,
    SPACE_CONFIG_ITEM_MAX_BYTES,
    bounded_counter,
    bounded_id,
    space_item_bytes,
    space_item_too_large,
)
from ..federation.gfs_join_request import APPROVAL_TOKEN_TTL, unverified_names
from ..federation.host_equivalence import (
    acting_hosts,
    acts_as_host,
    member_household_here,
    touches_owner_household,
)
from ..federation.host_hop import HOST_HOP_UNAVAILABLE
from ..federation.invite_code import (
    build_invite_code,
    build_invite_payload,
    encode_invite_blob,
)
from ..federation.mesh_member_claim import mesh_member_claim
from ..federation.owner_bound_id import (
    SPACE_COMMENT_KIND,
    SPACE_POST_KIND,
    mint_owner_bound_id,
)
from ..gfs_server_list_sig import verify_gfs_server_list
from ..infrastructure.hlc import HLC
from ..infrastructure.key_manager import KeyManagerError
from ..space_owner_statement import (
    MAX_STATEMENT_FUTURE_SKEW_MS,
    InvalidOwnerStatement,
    sign_inviter_proof,
    verify_inviter_proof,
    verify_owner_statement,
)

if TYPE_CHECKING:
    import pathlib

    from ..federation.gfs_join_request import GfsJoinRequestCoordinator
    from ..federation.invite_bootstrap import InviteBootstrapHint
    from ..federation.route_discovery import RouteDiscoveryService
    from ..federation.routed_envelope import SpaceRoutedHandler
    from ..repositories.peer_space_directory_repo import (
        AbstractPeerSpaceDirectoryRepo,
    )
    from ..repositories.public_space_repo import AbstractPublicSpaceRepo
    from .gfs_mailbox_service import GfsMailboxService
    from .link_preview_service import LinkPreviewService
    from .peer_unpair_service import InstancePurger
    from .space_authority_rotation_service import SpaceAuthorityRotationService
    from .space_moderation_service import ModerationSubmitter
    from .space_writer_cert_service import SpaceWriterCertService
from ..domain.child_protection import (
    PROTECTED_OWNER_PUBLISH_DETAIL,
    PROTECTED_OWNER_TRANSFER_DETAIL,
    ProtectedCapability,
)
from ..domain.errors import GfsSelectionInvalidError
from ..domain.events import (
    CommentAdded,
    CommentDeleted,
    CommentUpdated,
    GfsConnectionAsked,
    LocalSpaceInviteCreated,
    PeerProtoVersionRaised,
    PostDeleted,
    PostEdited,
    PostReactionChanged,
    RemoteJoinRequestApproved,
    SpaceAdminAuthorityRevoked,
    SpaceConfigChanged,
    SpaceDelegationBlocked,
    SpaceInviteAnswered,
    SpaceJoinApproved,
    SpaceJoinDenied,
    SpaceJoinRequested,
    SpaceLocalAreaChanged,
    SpaceLocationFeatureEnabled,
    SpaceLocationModeChanged,
    SpaceMemberJoined,
    SpaceMemberLeft,
    SpaceMemberLocationOptedIn,
    SpaceMemberLocationOptedOut,
    SpaceMemberProfileUpdated,
    SpacePostCreated,
    SpacePostModerated,
    SpaceRemoteSeatEnded,
    SpaceRemoteSeatLive,
    UserProvisioned,
)
from ..domain.federation import (
    DELIVERY_ERROR_MESH_DEFERRED,
    DELIVERY_ERROR_NO_ROUTE,
    DELIVERY_ERROR_QUEUED,
    DELIVERY_ERROR_RELAY_THROTTLED,
    DELIVERY_ERROR_ROUTE_COOLDOWN,
    BehindMember,
    DeliveryResult,
    FederationEvent,
    FederationEventType,
    InstanceSource,
    PairingStatus,
    SpaceVersionCompat,
)
from ..domain.federation_capabilities import (
    OURS,
    FederationCapability,
    space_feature_keys_missing_below,
    space_features_missing_below,
)
from ..domain.federation_retention import roster_snapshot_key_prefix
from ..domain.gfs_server import SignedGfsServerList
from ..domain.link_preview import card_survives_edit
from ..domain.local_community import (
    Eligibility,
    LocalArea,
    local_area_of,
    validate_local_area,
)
from ..domain.media_constraints import (
    SPACE_COVER_MAX_BYTES,
    SPACE_COVER_MAX_DIMENSION,
    SPACE_ICON_MAX_BYTES,
    SPACE_ICON_MAX_DIMENSION,
    SPACE_IMAGE_EMBED_MAX_BYTES,
    SPACE_IMAGE_MAX_SOURCE_PIXELS,
    space_media_ref,
)
from ..domain.mention import Mention
from ..domain.picture_hash import compute_picture_hash
from ..domain.post import (
    FEED_POST_MAX_IMAGES,
    Comment,
    CommentType,
    FileMeta,
    LocationData,
    Post,
    PostType,
)
from ..domain.presence import truncate_coord
from ..domain.space import (
    ACCESS_FEATURES,
    APPROVE_VIA_INLINE,
    APPROVE_VIA_REVIEW,
    CONTENT_AUTHORITY_ROLES,
    INVITE_VIA_GFS,
    INVITE_VIA_GFS_LEGACY,
    INVITE_VIA_INTERNAL,
    INVITE_VIAS,
    NEW_SPACE_FEATURES,
    PUBLIC_SPACE_TIERS,
    SETTINGS_AUTHORITY_ROLES,
    SPACE_CATEGORIES,
    SPACE_NAME_MAX_CHARS,
    WRITER_ROLES,
    AccessDecision,
    AgeRestrictedError,
    AlreadyMemberError,
    BannedFromSpaceError,
    BanNotAllowedError,
    ContentAction,
    GfsConnectionRequiredError,
    GfsJoinReadiness,
    GlobalGfsMembersError,
    HostedSpaceListing,
    HostNotPairedError,
    HostTooOldError,
    HostUnreachableError,
    HouseholdUpgradeRequiredError,
    InvalidSpaceLinkError,
    InvitationSnapshot,
    InviteExpiredError,
    InviteOnlyError,
    JoinMode,
    JoinOwner,
    JoinRequestHandledError,
    JoinRequestSentError,
    LocalAreaDelegatedError,
    LocalAreaPublicOnlyError,
    LocalAreaUnavailableError,
    LocationRequiredError,
    NothingToAskError,
    OutsideAreaError,
    OwnerBanError,
    OwnerStillActiveError,
    OwnerTransferFollowerError,
    OwnerTransferNotLocalError,
    OwnerTransferSelfError,
    PeersTooOldError,
    PlacePinGlobalOnlyError,
    PrivateGfsLinkMembersError,
    PrivateGfsOffError,
    PublicSpaceLimitError,
    RemoteAdminOutcome,
    ReviewRequiredError,
    Space,
    SpaceArchivedError,
    SpaceConfigEventType,
    SpaceFeatureAccess,
    SpaceFeatures,
    SpaceMember,
    SpacePermissionError,
    SpaceRole,
    SpaceType,
    SubscribeNotAllowedError,
    SubscriberReadOnlyError,
    UserAlreadyMemberError,
    UserBannedError,
    join_request_flags,
    mirrorable_remote_role,
    normalize_allowed_apps,
    normalize_category,
    normalize_min_age,
    normalize_retention_exempt_types,
    owner_seat_from_roster,
    restricted_access_changes,
    role_change_allowed,
    role_change_event_type,
    space_ended,
    takes_follows,
    validate_space_link_url,
)
from ..domain.space_app_table import SpaceAppNotAllowedError
from ..domain.space_item import reaction_emoji_ok
from ..domain.space_media_fields import item_media_urls
from ..domain.space_place import PlacePin, validate_place_pin
from ..domain.space_roster_digest import (
    RosterSeat,
    UnsupportedRosterDigestSuite,
    digest_of_roster_seats,
    parse_roster_digest,
    roster_digest,
    roster_digest_wire,
    roster_seats,
)
from ..domain.user import User
from ..domain.writer_cert import WriterEntitlement
from ..federation.invite_link_forward import (
    FORWARDED_INVITE_LINK_ACTION,
    LIST_INVITE_LINKS_ACTION,
    REVOKE_INVITE_LINK_ACTION,
)
from ..infrastructure.event_bus import EventBus
from ..media.cleanup import media_basename, unlink_unreferenced
from ..media.image_processor import ImageProcessor
from ..media.profile_picture import (
    PROFILE_PICTURE_MAX_DIMENSION,
    normalize_profile_picture,
)
from ..rate_limiter import RateLimiter
from ..repositories.media_reference_repo import AbstractMediaReferenceRepo
from ..repositories.space_post_repo import AbstractSpacePostRepo
from ..repositories.space_remote_member_repo import SpaceRemoteMember
from ..repositories.space_repo import AbstractSpaceRepo
from ..repositories.user_repo import AbstractUserRepo
from ..task_drain import wait_tasks_done
from ..utils.timezones import coerce_tz
from .content_access import ContentAccessMixin
from .gfs_channel_service import channel_on
from .gfs_connection_service import GfsConnectionError
from .inbound_media_store import optional_local_media_ref, require_local_media_refs
from .local_community import (
    APPROVAL_HONOURED_DAYS,
    LocalAreaBudget,
    hosted_local_area,
    join_location_for,
    own_home_point,
    pending_join_request_id,
    require_local_eligibility,
)
from .media_ref_guard import MediaRefGuardedMixin
from .protection_gate import ProtectionGateMixin
from .space_authority_pin import (
    apply_authority_cert,
    owner_authority_cert_via,
    owner_statement_via,
)
from .space_crypto_service import (
    KEY_SUITE_AESGCM_256,
    SUPPORTED_KEY_SUITES,
    UnsupportedKeySuite,
    sign_authority_event,
    strip_authority_sig_fields,
)
from .space_member_guard import (
    NOT_A_SPACE_MEMBER,
    SpaceMemberGuardMixin,
    banned_from_space,
    require_seat,
    seat_of,
    user_id_proven,
)
from .space_mentions import SpaceMentionResolver
from .space_post_moderation import SpacePostAttachments, post_to_queue_payload
from .space_purge import purge_space_and_media
from .space_writer_cert_service import scope_weakened

log = logging.getLogger(__name__)

#: Roles :meth:`SpaceService.set_remote_member_role` may assign. ``owner`` is
#: local-only; ``subscriber`` is seated by a Follower link, not a promotion.
_REMOTE_ASSIGNABLE_ROLES: frozenset[SpaceRole] = frozenset(
    {SpaceRole.ADMIN, SpaceRole.MODERATOR, SpaceRole.MEMBER}
)

#: The seats an invite link can grant — the ``space_invite_tokens.role``
#: CHECK (migrations 0053 + 0080), in code. ``owner`` is never mintable.
INVITE_LINK_ROLES: frozenset[str] = frozenset(
    {
        SpaceRole.MEMBER.value,
        SpaceRole.SUBSCRIBER.value,
        SpaceRole.MODERATOR.value,
        SpaceRole.ADMIN.value,
    }
)

#: The 422 text for a role an invite link cannot carry (shown in the SPA).
INVITE_ROLE_ERROR: str = "role must be 'member', 'subscriber', 'moderator' or 'admin'"

#: The ``SPACE_REMOTE_ADMIN_ACTION`` action a member household forwards a
#: role change as (v_47). Params: ``{instance_id, user_id, from_role, role}`` — the
#: target seat's home household (the host's own id for a host-local member).
_SET_MEMBER_ROLE = "set_member_role"


#: Sentinel for ``update_member_profile`` partial-patch kwargs.
_UNSET_MEMBER_PROFILE = object()


#: Wire-suite tag for the delegated-admin signing-seed share (v_22).
#: At most one "delegation blocked" notice per space this often (D1).
DELEGATION_BLOCKED_NOTICE_S: float = 24 * 3600.0

#: Delivery outcomes after which a ``SPACE_ADMIN_KEY_SHARE`` is definitively
#: NOT out (no seat, no route, no host hop): only these leave the seed
#: unmarked as shared. Every other outcome — delivered, or queued in an
#: outbox / behind a hop where it may still land — counts as out.
_SEED_SHARE_NOT_SENT: frozenset[str] = frozenset(
    {
        "not_confirmed",
        DELIVERY_ERROR_NO_ROUTE,
        DELIVERY_ERROR_ROUTE_COOLDOWN,
        HOST_HOP_UNAVAILABLE,
    }
)

#: The ``space_seed`` field of a ``SPACE_ADMIN_KEY_SHARE`` payload carries
#: the raw 32-byte Ed25519 seed, b64url-encoded. The suite tag travels
#: alongside it so a future seed format (e.g. a hybrid PQ signing key) is a
#: suite-bump rather than a breaking change; receivers reject unknown
#: suites (crypto-suite rule, CLAUDE.md) — there is no default fallback.
SEED_SUITE_ED25519 = "ed25519-seed"

#: Supported ``seed_suite`` values a receiver accepts. Unknown → drop.
SUPPORTED_SEED_SUITES: frozenset[str] = frozenset({SEED_SUITE_ED25519})


class UnsupportedSeedSuite(ValueError):
    """Raised when a ``SPACE_ADMIN_KEY_SHARE`` carries an unknown
    ``seed_suite``. The receiver drops the event rather than guessing the
    seed format — distributing/accepting a signing key under an
    unrecognised scheme would be a fail-open hazard."""


#: Upper bound on simultaneously-advertised public spaces per instance
#: (spec §13). Enforced at ``create_space`` time for PUBLIC spaces.
MAX_PUBLIC_SPACES = 5

#: ``SPACE_CATEGORIES`` + ``normalize_category`` (§23.50) live in the pure
#: ``domain.space`` module so the GFS server can import them without pulling in
#: this service; they are imported above and re-exported for the existing
#: ``services.space_service`` call sites (e.g. ``routes/spaces.py``).

#: Default lifetime of an invite token minted through the API when the
#: caller does not pass ``ttl_seconds``. An invite token grants *membership*
#: of a space, so a link that never expires is a standing back door —
#: anyone who ever saw it (chat scrollback, a screenshot, a forwarded
#: mail) can still join months later. Seven days matches the TTL the
#: space invitation and join-request rows already use
#: (``space_repo.save_invitation(ttl_days=7)``) and is long enough to pass
#: a link along out of band. Callers wanting the historical behaviour pass
#: ``ttl_seconds=None``. The 5-minute federation tokens minted by
#: ``invite_remote_user`` / remote join approval go through the repo
#: directly and keep their own, much shorter, expiry.
DEFAULT_INVITE_TOKEN_TTL_SECONDS = 7 * 24 * 60 * 60

#: How long the applicant's row of a paired / mesh follow (v_96) waits for
#: the host's answer. The host answers a follow on its own, at once, or
#: drops it without a word (ban, outside the area, followers off): after
#: this the person's next follow asks again instead of reading "pending"
#: for days. A follow through the GFS keeps the long wait (the relay queue
#: may hold the answer for 24 h).
FOLLOW_REQUEST_TTL = timedelta(minutes=15)

#: How old an owed content-key rotation (a follower's leave or removal,
#: v_96) gets before the sweep pays it — any rotation in between pays it
#: first (spaces.md "Followers (v_96)" → "Keys and rotation").
OWED_ROTATION_MIN_AGE = timedelta(hours=24)

#: Post content caps — matches FeedService values.
MAX_POST_LENGTH = 10_000
MAX_COMMENT_LENGTH = 2_000


#: Safety margin between this household's cap and the connection
#: server's, in seconds.
#:
#: The server's check is a strict ``expires_at - its_now > MAX`` against
#: ITS clock, while the household computes ``our_now + cap`` against
#: OURS. Setting the two numbers equal put every "never expires"
#: published link exactly ON that boundary, so a server running a single
#: second behind us answered 422 — and the owner, who had picked
#: "Never", was told that "30 days" was too long. Five minutes is the
#: same skew budget §24.11 already allows federation envelopes, so a
#: clock sloppy enough to break this breaks federation first.
PUBLISHED_INVITE_CLOCK_MARGIN_SECONDS: int = 300

#: Longest life a connection server will hold an invite blob for
#: (``global_server.invites.INVITE_MAX_TTL_SECONDS`` is 30 days), minus
#: :data:`PUBLISHED_INVITE_CLOCK_MARGIN_SECONDS`. A never-expiring local
#: token is fine — the household decides every redeem — but the public
#: blob is a row on somebody else's disk, so a published link is capped
#: here rather than rejected by the server.
PUBLISHED_INVITE_MAX_TTL_SECONDS: int = 30 * 24 * 3600 - (
    PUBLISHED_INVITE_CLOCK_MARGIN_SECONDS
)


def _invite_expiry_epoch(expires_at: str | None) -> int:
    """Absolute unix-second expiry for the published blob.

    A link with no local expiry still gets a bounded one on the server:
    ``validate_expires_at`` there requires a future instant at most
    :data:`PUBLISHED_INVITE_MAX_TTL_SECONDS` out.
    """
    now = datetime.now(UTC)
    cap = int((now + timedelta(seconds=PUBLISHED_INVITE_MAX_TTL_SECONDS)).timestamp())
    if not expires_at:
        return cap
    try:
        when = int(datetime.fromisoformat(expires_at).timestamp())
    except ValueError:
        return cap
    return min(when, cap)


def _require_link_publishable(space: Space) -> None:
    """Only a GLOBAL space's invite link can be parked on a GFS: the GFS
    holds no other tier ("not the owner of this space"). A public space is
    never on a GFS (:class:`TierChangeRequiredError`); a private or
    household one never leaves its members (:class:`SpaceNotPublishableError`).
    Its unpublished code still works — handed over, redeemed through the
    relay."""
    if space.space_type is SpaceType.GLOBAL:
        return
    if space.space_type is SpaceType.PUBLIC:
        raise TierChangeRequiredError()
    raise SpaceNotPublishableError()


#: Entry bytes (as JSON) one ``SPACE_ROSTER_SNAPSHOT`` part carries: sealed
#: and base64'ed it stays under the GFS relay's JSON envelope (~191 KiB), so
#: a roster of any size reaches a household behind a GFS — about 190 seats a
#: part.
ROSTER_SNAPSHOT_PART_BYTES: int = 96 * 1024

#: The roster repair's one rule (:meth:`SpaceService.on_sync_begin_roster`):
#: a mismatch gets a repair snapshot unless one went to that (space, member
#: household) within its cooldown. The cooldown is this after a snapshot that
#: went out …
ROSTER_REPAIR_COOLDOWN_S: float = 30 * 60
#: … doubling, up to this, on every CONSECUTIVE mismatch answered with a sent
#: snapshot (whether or not its digest moved). Only a matching digest (or a
#: v_80 echo that reached the version sent) puts it back at the start. Gossip
#: still carries every change; the repair is a safety net.
ROSTER_REPAIR_COOLDOWN_MAX_S: float = 24 * 60 * 60
#: A snapshot that was built but did not go out waits this before the next
#: try (no doubling), so a failing household cannot cost a build per BEGIN.
ROSTER_REPAIR_RETRY_S: float = 15 * 60
#: Repair snapshots of this household: at most this many a minute across
#: every space it hosts … The largest roster we plan for — 1000 member
#: households + 10 000 followers, ~11 000 entries — is ~5.5 MB and ~11 000
#: signatures a snapshot; six a minute is ≤ 33 MB/min (~4.4 Mbit/s) and
#: ~66 000 signatures/min (≈ 3 s of one core) at the very worst, a few KB for
#: an ordinary space. A restart or a backup restore that finds every member
#: mismatched cannot burst.
ROSTER_REPAIR_PER_MINUTE: int = 6
#: … and at most this many a minute for any one space, so one space (sybil
#: followers of a public space) cannot starve the others' repairs. A
#: household the budget holds back is not recorded: its next admitted BEGIN
#: asks again.
ROSTER_REPAIR_PER_SPACE_PER_MINUTE: int = 2
#: Tombstones a repair snapshot carries: removals at most this old
#: (``removed_at``), ~500 B each. A CONSECUTIVE repair (the last one did not
#: heal the member) carries every tombstone, so a member offline longer than
#: the window — its LEFT gossip left the outbox after 7 days — still learns
#: of a kick.
ROSTER_TOMBSTONE_WINDOW_S: float = 30 * 24 * 60 * 60
#: A malformed or unknown-suite digest is logged at most once per (space,
#: household) in this window.
ROSTER_REFUSAL_LOG_S: float = 60 * 60
#: How long the host reuses its sorted roster seats for a space at one
#: ``roster_sequence`` (a seat applied without a sequence bump — a
#: delegated admin's gossip — shows up after at most this).
ROSTER_SEATS_CACHE_S: float = 60.0


@dataclass(slots=True)
class _RosterRepair:
    """The roster repair state of one member household of one space.
    Service-local, in memory: the budget bounds what a restart costs."""

    #: No new repair before this (monotonic).
    until: float
    #: When the last snapshot that went out went (monotonic; ``None``: none
    #: yet). A match never leaves the next repair waiting longer than
    #: :data:`ROSTER_REPAIR_COOLDOWN_S` after it.
    sent_at: float | None
    #: The cooldown the last snapshot that went out set.
    cooldown: float
    #: The ``roster_sequence`` that snapshot carried (a v_80 echo at or
    #: past it took it).
    sent_version: int | None
    #: The last answer was a sent snapshot and no match came since: the
    #: next one doubles the cooldown.
    consecutive: bool


#: Asked only when a peer's space image is over the cap: whether its sender
#: caps its images (:func:`sender_caps_space_images`).
SenderCaps = Callable[[], Awaitable[bool]]


def _monotonic() -> float:
    return time.monotonic()


def _removed_since(removed_at: str | None, horizon: datetime) -> bool:
    """Whether a tombstone's ``removed_at`` (SQLite ``datetime('now')``, UTC)
    is at or after *horizon*. Unknown (``None``, unparsable) is old."""
    if not removed_at:
        return False
    try:
        at = datetime.fromisoformat(removed_at)
    except ValueError:
        return False
    if at.tzinfo is None:
        at = at.replace(tzinfo=UTC)
    return at >= horizon


def signed_roster_event(
    space_id: str,
    *,
    user_id: str,
    instance_id: str,
    display_name: str | None,
    user_pk: str | None,
    role: str,
    member_version: int,
    tombstoned: bool,
    seed: bytes,
) -> tuple[FederationEventType, dict]:
    """One roster-gossip event, authority-signed with *seed*: the event
    type (``SPACE_MEMBER_LEFT`` for a removal, else ``SPACE_MEMBER_JOINED``)
    and its payload. The one place the live-gossip shape is spelled, for the
    emitter (:meth:`SpaceService._emit_member_roster_gossip`) and for a
    seed holder re-stating a removal to the host
    (``PrivateSpaceInviteHandler``). Changes no state."""
    event_type = (
        FederationEventType.SPACE_MEMBER_LEFT
        if tombstoned
        else FederationEventType.SPACE_MEMBER_JOINED
    )
    payload: dict = {
        "space_id": space_id,
        "user_id": user_id,
        "instance_id": instance_id,
        "display_name": display_name,
        "user_pk": user_pk,
        "role": role,
        "member_version": member_version,
        "roster_version": member_version,
    }
    # Sign over the bare payload (no sig fields), then merge the two sig
    # fields in. strip_authority_sig_fields is used identically on the
    # verify side so the canonical bytes match.
    payload.update(
        sign_authority_event(
            event_type=event_type.value,
            space_id=space_id,
            payload=strip_authority_sig_fields(payload),
            space_seed=seed,
        )
    )
    return event_type, payload


#: The longest ban reason kept — the same cap a receiver applies (P7b).
MAX_BAN_REASON_CHARS = 500


def signed_ban_event(
    space_id: str,
    *,
    banned: bool,
    seed: bytes,
    user_id: str | None = None,
    instance_id: str | None = None,
    banned_by: str | None = None,
) -> tuple[FederationEventType, dict]:
    """One ban / unban event (P7b), authority-signed with *seed*: a person
    (``user_id``) or a household (``instance_id``). The one place its wire
    shape is spelled, for :meth:`SpaceService._emit_ban` and the tests.
    Changes no state."""
    event_type = (
        FederationEventType.SPACE_MEMBER_BANNED
        if banned
        else FederationEventType.SPACE_MEMBER_UNBANNED
    )
    payload: dict = {"space_id": space_id}
    if user_id is not None:
        payload["user_id"] = user_id
    if instance_id is not None:
        payload["instance_id"] = instance_id
    if banned:
        # The free-text reason stays with the household that wrote it (P7b
        # review): followers in a public space are strangers.
        payload["banned_by"] = banned_by
    payload.update(
        sign_authority_event(
            event_type=event_type.value,
            space_id=space_id,
            payload=strip_authority_sig_fields(payload),
            space_seed=seed,
        )
    )
    return event_type, payload


def _roster_parts(entries: list[dict]) -> list[list[dict]]:
    """*entries* cut into parts of at most
    :data:`ROSTER_SNAPSHOT_PART_BYTES` (at least one entry each), in order.
    A roster that fits is one part."""
    parts: list[list[dict]] = [[]]
    size = 0
    for entry in entries:
        entry_size = len(orjson.dumps(entry))
        if parts[-1] and size + entry_size > ROSTER_SNAPSHOT_PART_BYTES:
            parts.append([])
            size = 0
        parts[-1].append(entry)
        size += entry_size
    return parts


def roster_snapshot_parts(
    space_id: str,
    entries: list[dict],
    *,
    roster_version: int,
    authority_cert: dict | None = None,
    extras: dict | None = None,
) -> list[dict]:
    """The ``SPACE_ROSTER_SNAPSHOT`` payloads that carry *entries*.

    A roster that fits one part is the event it always was. A larger one
    goes in parts — each an ordinary snapshot event, small enough for a
    JSON envelope on the GFS relay, whose entries are signed and merged one
    by one — that say which send they belong to: ``snapshot_id`` (fresh per
    send), ``part`` (0-based) and ``parts``. **Every** part carries the
    version the roster is complete up to and the owner's authority cert, so
    each can be verified on its own, in any order; a receiver records the
    version only once it applied every part of one send
    (``PrivateSpaceInviteHandler``) — a lost or unverifiable part leaves
    nothing recorded and the host's next send heals it. *extras* (the
    receiver's own credentials) ride the first part."""
    cut = _roster_parts(entries)
    snapshot_id = uuid.uuid4().hex
    payloads: list[dict] = []
    for index, part in enumerate(cut):
        payload: dict = {
            "space_id": space_id,
            "entries": part,
            "roster_version": roster_version,
        }
        if len(cut) > 1:
            payload.update(snapshot_id=snapshot_id, part=index, parts=len(cut))
        if authority_cert is not None:
            payload["authority_cert"] = authority_cert
        if index == 0 and extras:
            payload.update(extras)
        payloads.append(payload)
    return payloads


class SpaceService(
    MediaRefGuardedMixin, SpaceMemberGuardMixin, ProtectionGateMixin, ContentAccessMixin
):
    """Orchestrates space lifecycle + member + post flows."""

    __slots__ = (
        "_authority_rotation",
        "_bazaar",
        "_bus",
        "_child_protection",
        "_covers",
        "_delegation_blocked_told",
        "_federation",
        "_federation_repo",
        "_followers_rekeyed",
        "_gallery",
        "_gfs",
        "_gfs_join",
        "_gfs_listing_sources",
        "_gfs_selection",
        "_icons",
        "_instance_purger",
        "_invite_forwarder",
        "_invite_keywrap_pk",
        "_invite_keywrap_sig",
        "_join_approvals",
        "_link_previews",
        "_local_area_budget",
        "_mailboxes",
        "_media_dir",
        "_media_guard",
        "_media_refs",
        "_member_gfs",
        "_moderation",
        "_own_instance_id",
        "_peer_spaces",
        "_pictures",
        "_post_attachments",
        "_posts",
        "_public_spaces",
        "_redeem_coordinator",
        "_remote_members",
        "_roster_applied",
        "_roster_budget",
        "_roster_inflight",
        "_roster_refused",
        "_roster_repairs",
        "_roster_seats_cache",
        "_roster_tasks",
        "_seat_locks",
        "_space_crypto",
        "_spaces",
        "_unfittable",
        "_users",
        "_writer_certs",
    )

    def __init__(
        self,
        space_repo: AbstractSpaceRepo,
        space_post_repo: AbstractSpacePostRepo,
        user_repo: AbstractUserRepo,
        bus: EventBus,
        *,
        own_instance_id: str,
        media_dir: pathlib.Path | None = None,
        media_refs: AbstractMediaReferenceRepo | None = None,
    ) -> None:
        self._spaces = space_repo
        self._posts = space_post_repo
        self._users = user_repo
        self._bus = bus
        #: D1 notices told per space (monotonic seconds), see
        #: :meth:`_tell_owner_delegation_blocked`.
        self._delegation_blocked_told: dict[str, float] = {}
        #: The newest ``(epoch, key digest)`` per space whose delegated-admin
        #: rekey this owner re-sent to its GFS-reached followers
        #: (:meth:`relay_admin_rekey_to_followers`) — the key, not only the
        #: epoch: a tiebreak winner replaces a key at the same epoch.
        self._followers_rekeyed: dict[str, tuple[int, bytes]] = {}
        self._own_instance_id = own_instance_id
        # When both are set, a deleted space post's media file(s) are
        # removed once the post row + its gallery system-album mirror are
        # gone and no other row still references them.
        self._media_dir = media_dir
        self._media_refs = media_refs
        self._child_protection = None
        self._pictures = None
        self._covers = None
        self._icons = None
        self._gfs = None
        self._gfs_selection = None
        #: Per-space lock shared by a follow and the seating paths (an
        #: invitation accept, the stub sweep), so they never interleave.
        #: Weak values: an idle space's lock goes with its last holder.
        self._seat_locks: weakref.WeakValueDictionary[str, asyncio.Lock] = (
            weakref.WeakValueDictionary()
        )
        #: v_49 — announces each rotated epoch to the GFS (member publish).
        self._member_gfs = None
        #: v_49 writer-cert issuer/holder (:class:`SpaceWriterCertService`).
        #: Optional — absent, no cert rides any channel (pre-v_49 behaviour).
        self._writer_certs: SpaceWriterCertService | None = None
        #: Host side — space → member household → the last roster repair
        #: sent to it (:meth:`on_sync_begin_roster`). Bounded by live seats:
        #: a household that left is dropped on its space's next BEGIN, a
        #: space we no longer host (dissolved) at once.
        self._roster_repairs: dict[str, dict[str, _RosterRepair]] = {}
        #: Host side — (space, household) repairs being sent right now.
        self._roster_inflight: set[tuple[str, str]] = set()
        #: Host side — space → household → when its refused digest was
        #: last logged (:data:`ROSTER_REFUSAL_LOG_S`).
        self._roster_refused: dict[str, dict[str, float]] = {}
        #: Host side — the per-minute budget of repair snapshots across
        #: every hosted space (:data:`ROSTER_REPAIR_PER_MINUTE`).
        self._roster_budget = RateLimiter(monotonic=lambda: _monotonic())
        #: Host side — space → (roster_sequence, cached at, sorted seats).
        self._roster_seats_cache: dict[
            str, tuple[int, float, tuple[RosterSeat, ...]]
        ] = {}
        #: Repair snapshots in flight (tracked; see :meth:`wait_roster_repairs`).
        self._roster_tasks: set[asyncio.Task] = set()
        #: Stored covers / icons that cannot be made to fit the cap.
        self._unfittable = UnfittableImages()
        #: Member side — space → (host, roster version of the last snapshot
        #: we applied from it), echoed on our BEGIN to that host.
        self._roster_applied: dict[str, tuple[str, int]] = {}
        self._federation_repo = None
        self._instance_purger: InstancePurger | None = None
        #: The local-community daily check budget
        #: (:meth:`attach_local_area_budget`).
        self._local_area_budget: LocalAreaBudget | None = None
        #: Redeems started by a SPACE_JOIN_REQUEST_APPROVED, running off the
        #: inbound pipeline (:meth:`_on_remote_join_request_approved_bus`).
        self._join_approvals: set[asyncio.Task] = set()
        self._federation = None
        self._remote_members = None
        self._redeem_coordinator = None
        #: "Ask to join" through the GFS (v_84) — both ends; unwired, an
        #: unpaired host answers ``NOT_PAIRED`` as before.
        self._gfs_join: GfsJoinRequestCoordinator | None = None
        #: The directories a follow of a space we hold no row for finds its
        #: host in (:meth:`attach_public_space_directory`): paired households'
        #: public spaces (§D1a) and the GFS directory cache.
        self._peer_spaces: AbstractPeerSpaceDirectoryRepo | None = None
        self._public_spaces: AbstractPublicSpaceRepo | None = None
        #: v_97 — which of our GFS connections list a space in their
        #: directory (:meth:`PublicSpaceDiscoveryService.listed_on`).
        self._gfs_listing_sources: Callable[[str], frozenset[str] | None] | None = None
        #: v_89 — our GFS mailboxes, released when no seat needs them.
        self._mailboxes: GfsMailboxService | None = None
        self._invite_forwarder = None
        self._space_crypto = None
        # Optional: lets ``dissolve_space`` unlink native gallery uploads
        # for the space. When unset, gallery media files are skipped
        # (post media still cleaned via ``space_post_repo``).
        self._gallery = None
        self._bazaar = None
        # §D2b bootstrap material carried inside every invite code we
        # mint. Wired by ``attach_invite_identity`` once the real
        # identity exists; empty until then, which simply yields a code
        # with no bootstrap block (redeemable over the direct / mesh
        # paths, exactly as an older code is).
        self._invite_keywrap_pk = ""
        self._invite_keywrap_sig = ""
        self._link_previews: LinkPreviewService | None = None
        # The space moderation queue (``attach_moderation``) and what rides
        # with a post (polls / schedule polls / Bazaar listings).
        self._moderation: ModerationSubmitter | None = None
        self._post_attachments = SpacePostAttachments()
        # v_44 — re-mints a lost seed of an already-rotated space through a
        # REAL rotation (``attach_authority_rotation``).
        self._authority_rotation: SpaceAuthorityRotationService | None = None

    def attach_invite_identity(
        self,
        *,
        keywrap_public_key: bytes,
        keywrap_sig: str,
    ) -> None:
        """Wire this household's published key-wrap triple for invite codes.

        The same static X25519 key ``/gfs/info`` serves and the
        subscriber key handoff seals to — never a fresh keypair — plus
        the Ed25519 self-signature binding it to our identity. The
        identity public key itself comes off the attached
        :class:`FederationService` (``own_identity_pk``), so the three
        values an invite blob advertises are the one triple this
        household publishes everywhere else.
        """
        self._invite_keywrap_pk = keywrap_public_key.hex()
        self._invite_keywrap_sig = keywrap_sig

    def attach_link_previews(self, svc: LinkPreviewService) -> None:
        """Wire the author-side link preview builder. The preview is built
        here, on the author's household, and federates inside the encrypted
        ``SPACE_POST_CREATED`` payload — member households never fetch the
        URL (``services.link_preview_service``)."""
        self._link_previews = svc

    def attach_gallery_repo(self, gallery_repo) -> None:
        """Wire the gallery repo so a hard-deleted space's gallery media
        files are unlinked alongside its post media."""
        self._gallery = gallery_repo

    def attach_post_attachments(self, attachments: SpacePostAttachments) -> None:
        """Wire the poll / schedule / Bazaar creators a post can carry."""
        self._post_attachments = attachments

    def post_attachments(self) -> SpacePostAttachments:
        return self._post_attachments

    def attach_bazaar_repo(self, bazaar_repo) -> None:
        """Wire the bazaar repo so a hard-deleted space's listing photos
        (which live only on the listing, not the wrapper post) are
        unlinked too."""
        self._bazaar = bazaar_repo

    def attach_profile_picture_repo(self, repo) -> None:
        """Wire the blob store so per-space picture uploads can land."""
        self._pictures = repo

    def attach_cover_repo(self, repo) -> None:
        """Wire the space-cover blob store (§23 customization)."""
        self._covers = repo

    def attach_icon_repo(self, repo) -> None:
        """Wire the space-icon (avatar) blob store (§23 customization)."""
        self._icons = repo

    def attach_space_crypto_service(self, space_crypto) -> None:
        """Wire SpaceContentEncryption so §D1b invite/redeem envelopes
        can ship the current epoch's space content key — the symmetric
        AES-256 secret that decrypts every event in the space. Required
        for cross-household members to read content; without it, the
        receiver's local ``space_keys`` row stays empty and every
        ``decrypt`` call against an inbound event raises."""
        self._space_crypto = space_crypto

    def attach_gfs_connection_service(self, gfs_service) -> None:
        """Wire outbound GFS calls: a space leaving the global tier (or
        dissolved) is withdrawn from the GFSs that list it, and a directory
        setting change refreshes those listings. Optional: when no GFS is
        paired, GfsConnectionService may be absent entirely.
        """
        self._gfs = gfs_service

    def attach_gfs_server_selection(self, selection) -> None:
        """Wire the owner's GFS choice (:class:`GfsServerSelectionService`):
        a space entering the global tier is listed on exactly the GFSs the
        owner chose (``gfs_ids``), never on every active one."""
        self._gfs_selection = selection

    async def check_gfs_selection(
        self, gfs_ids: object, *, required: bool = False
    ) -> tuple[str, ...]:
        """Validate an owner's GFS choice (see
        :meth:`GfsServerSelectionService.check_selection`); ``()`` when no
        selection service is wired."""
        if self._gfs_selection is None:
            return ()
        return await self._gfs_selection.check_selection(gfs_ids, required=required)

    def attach_authority_rotation(
        self, rotation: SpaceAuthorityRotationService
    ) -> None:
        """Wire the v_44 authority rotation, so :meth:`ensure_space_seed`
        re-mints a lost seed of a rotated space by rotating (members get a
        cert for the new key) instead of silently forking the pin."""
        self._authority_rotation = rotation

    def attach_member_gfs(self, member_gfs) -> None:
        """Wire the v_49 GFS epoch notice: every rotation announces the new
        content epoch to each capable GFS listing the space, BEFORE the
        subscriber re-seal (so a removed writer stops being relayed)."""
        self._member_gfs = member_gfs

    def attach_writer_certs(self, writer_certs: SpaceWriterCertService) -> None:
        """Wire the v_49 writer-cert service: the roster snapshot and the
        forward-secrecy rekey then carry each household its own cert."""
        self._writer_certs = writer_certs
        self._bus.subscribe(SpaceRemoteSeatLive, self._reissue_cert_on_new_seat)

    async def _reissue_cert_on_new_seat(self, event: SpaceRemoteSeatLive) -> None:
        """v_49 v2 — a user just took a seat in a household that already
        holds one in a space we host: its cert's user binding does not name
        them yet, so send the household a roster snapshot carrying its
        re-issued cert at once (otherwise the new user could not publish
        over the connection server until the next rotation). A household's
        FIRST seat gets its cert with the seat itself (redeem ACK / snapshot)."""
        if self._writer_certs is None or self._remote_members is None:
            return
        try:
            space = await self._spaces.get(event.space_id)
            if space is None or space.owner_instance_id != self._own_instance_id:
                return
            seats = await self._remote_members.list_for_instance(
                event.space_id, event.instance_id, include_tombstoned=False
            )
            if len(seats) > 1:
                await self.send_roster_snapshot(
                    event.space_id, to_instance_id=event.instance_id
                )
        except Exception:
            log.exception(
                "space %s: re-issuing %s's writer cert after a new seat failed",
                event.space_id,
                event.instance_id,
            )

    def attach_federation(
        self,
        federation_service,
        federation_repo,
        remote_member_repo,
    ) -> None:
        """Wire §D1b cross-household-invite outbound. Optional: when
        federation isn't initialised yet (early boot) or tests don't
        need it, remains None and :meth:`invite_remote_user` raises.

        Also subscribes to :class:`RemoteJoinRequestApproved` so §D2
        federated join-request approvals auto-consume the invite
        token on the applicant's side.
        """
        self._federation = federation_service
        self._federation_repo = federation_repo
        self._remote_members = remote_member_repo
        self._bus.subscribe(
            RemoteJoinRequestApproved,
            self._on_remote_join_request_approved_bus,
        )

    def attach_local_area_budget(self, budget: LocalAreaBudget) -> None:
        """Wire the local-community daily check budget. Unwired, a check a
        person starts on a local community this household hosts fails
        closed (``RuntimeError``) instead of going uncounted."""
        self._local_area_budget = budget

    def attach_instance_purger(self, purger: InstancePurger) -> None:
        """Wire the shared ``remote_instances`` teardown
        (:meth:`PeerUnpairService.purge`) the space-session cleanup drops a
        seat through. Unwired, no seat is ever dropped."""
        self._instance_purger = purger

    def attach_invite_forwarder(self, forwarder) -> None:
        """Wire the v_52 forwarded invite-link mint
        (:class:`~socialhome.federation.invite_link_forward
        .InviteLinkForwardCoordinator`). Without it a member household's
        admin cannot mint links for a space hosted elsewhere."""
        self._invite_forwarder = forwarder

    def attach_space_mailboxes(self, mailboxes: GfsMailboxService) -> None:
        """Wire the v_89 GFS mailboxes: a ``space_session`` seat that ends
        (leave, kick, ban, dissolve) drops a mailbox nothing needs any more
        (:meth:`revoke_space_session_if_orphaned`)."""
        self._mailboxes = mailboxes

    def attach_public_space_directory(
        self,
        repo: AbstractPublicSpaceRepo,
        *,
        peer_directory: AbstractPeerSpaceDirectoryRepo | None = None,
    ) -> None:
        """Wire the directories a follow of a space this household holds no
        row for finds its host in (:meth:`follow_space`): ``peer_directory``
        — the public spaces paired households list (§D1a, no
        ``allow_subscribers``: the host decides) — and ``repo``, the GFS
        directory cache (``public_space_cache``), whose listing also says
        whether the space takes followers."""
        self._public_spaces = repo
        self._peer_spaces = peer_directory

    def attach_gfs_listing_sources(
        self, getter: Callable[[str], frozenset[str] | None]
    ) -> None:
        """v_97 — wire which of our GFS connections list a space in their
        directory (:meth:`PublicSpaceDiscoveryService.listed_on`): the GFSs
        a join of a GFS-directory space needs a ring connection to
        (:meth:`gfs_join_readiness`)."""
        self._gfs_listing_sources = getter

    async def ask_admins_to_connect(
        self,
        space_id: str,
        *,
        user_id: str,
        action: str,
        gfs: str,
        gfs_url: str,
    ) -> int:
        """Owner 2026-11-28 — "Ask an admin of your household": *user_id*
        wants to join (or follow, *action*) *space_id*, which needs a GFS
        connection the household lacks (:meth:`gfs_join_readiness`); its
        admins each get one "Needs you" row (:class:`GfsConnectionAsked`),
        naming the space as this household knows it and *gfs*, opening the
        Connect flow aimed at *gfs_url*. Raises :class:`NothingToAskError`
        when no connection is needed. Local only. Returns how many admins
        were asked."""
        ready = await self.gfs_join_readiness(space_id)
        if not ready.gfs_space or ready.connected:
            raise NothingToAskError()
        name = ""
        space = await self._spaces.get(space_id)
        if space is not None:
            name = space.name
        elif self._public_spaces is not None:
            listing = await self._public_spaces.get(space_id)
            name = str(getattr(listing, "name", "") or "")
        admins = tuple(
            u.user_id
            for u in await self._users.list_active()
            if u.is_admin and u.user_id != user_id
        )
        await self._bus.publish(
            GfsConnectionAsked(
                space_id=space_id,
                space_name=name or space_id,
                requested_by=user_id,
                action="follow" if action == "follow" else "join",
                gfs=gfs,
                gfs_url=gfs_url,
                recipients=admins,
            )
        )
        return len(admins)

    async def gfs_join_readiness(self, space_id: str) -> GfsJoinReadiness:
        """v_97 — whether asking to join (or follow) ``space_id`` needs a
        GFS connection this household lacks (owner 2026-11-27, firm
        consent; ``docs/protocol/space-items.md`` › joining).

        Read from what this household knows, never from the client:

        * a row here (a stub: a follower stepping up, a space we hold a row
          for): a GFS space when its content rides a channel
          (:func:`channel_on` — global, or private with ``private_gfs``) and
          another household hosts it; the GFSs are the owner's signed list,
          of which ours are the ``registered`` targets;
        * else a GFS directory listing (``public_space_cache`` — only a
          GLOBAL space is ever listed on a GFS): a GFS space; the GFSs are
          those of our connections whose directory lists it;
        * else (a paired household's public space, or nothing known): no
          GFS space — a paired directory lists only PUBLIC spaces, and an
          unknown space has nothing to check; its people get the Connect
          prompt after the join if it turns out to be one.

        With no list known (an owner before v_57, an empty list, Discover
        not polled since the start) any ``channel_ring`` connection counts.
        """
        space = await self._spaces.get(space_id)
        if space is not None and not self._hosted_elsewhere(space):
            return GfsJoinReadiness(gfs_space=False, connected=True)
        sources: list[frozenset[str] | None] = []
        if space is not None and channel_on(space):
            # A GFS row: the owner's signed list decides (a directory of ours
            # listing it elsewhere is no seat on one of ITS GFSs).
            sources.append(await self._owner_listed_gfs_ids(space_id))
        # A directory listing makes it a GFS space beside a row that says
        # otherwise (a tier change not synced here yet).
        listing = (
            await self._public_spaces.get(space_id)
            if self._public_spaces is not None and not sources
            else None
        )
        if listing is not None:
            sources.append(
                self._gfs_listing_sources(space_id)
                if self._gfs_listing_sources is not None
                else None
            )
        if not sources:
            return GfsJoinReadiness(gfs_space=False, connected=True)
        known = [x for x in sources if x is not None]
        listed: frozenset[str] | None = (
            frozenset().union(*known) if len(known) == len(sources) else None
        )
        connected = self._gfs is not None and await self._gfs.ring_connected(
            only=listed
        )
        return GfsJoinReadiness(gfs_space=True, connected=connected)

    async def _owner_listed_gfs_ids(self, space_id: str) -> frozenset[str] | None:
        """Our connection ids among the owner's signed GFS list for
        ``space_id``; ``None`` when no (non-empty) list is known."""
        if self._gfs is None:
            return None
        targets = await self._gfs.server_targets(space_id)
        if not targets:
            return None
        return frozenset(t.id for t in targets if t.registered)

    async def _require_gfs_for_snapshot(
        self, space_id: str, host_instance_id: str, meta: dict
    ) -> None:
        """A by-name invitation: the host's snapshot names the tier. A GFS
        space needs any ``channel_ring`` connection before the accept (its
        owner's list is applied only once seated, after its signature
        check; a household on none of its GFSs then gets the Connect
        prompt)."""
        snap = stub_space_from_metadata(
            space_id, host_instance_id=host_instance_id, meta=meta
        )
        if not channel_on(snap) or not self._hosted_elsewhere(snap):
            return
        if self._gfs is None or not await self._gfs.ring_connected():
            raise GfsConnectionRequiredError()

    async def _require_ring_at(self, gfs_url: str) -> None:
        """Raise :class:`GfsConnectionRequiredError` unless this household
        holds an active ``channel_ring`` connection to the GFS at
        ``gfs_url``."""
        if self._gfs is None or not await self._gfs.ring_connected_at(gfs_url):
            raise GfsConnectionRequiredError()

    async def _require_gfs_connection(self, space_id: str) -> None:
        """Raise :class:`GfsConnectionRequiredError` (409) when joining
        ``space_id`` needs a GFS connection this household lacks."""
        ready = await self.gfs_join_readiness(space_id)
        if ready.gfs_space and not ready.connected:
            raise GfsConnectionRequiredError()

    def attach_gfs_join_requests(self, coordinator: GfsJoinRequestCoordinator) -> None:
        """Wire "Ask to join" through the GFS (v_84): a request to a global
        space whose host we never paired with rides the GFS relay sealed,
        and our answer to such a request goes back the same way. The
        coordinator seats an approved person through our redeem."""
        self._gfs_join = coordinator
        coordinator.attach_redeem(self.redeem_invite_token)
        # v_96 — a follow through the GFS is approved on its own here.
        coordinator.attach_follow_approver(self.approve_remote_follow)

    async def list_joining_space_ids(self, user_id: str) -> list[str]:
        """Spaces *user_id* asked to join through the GFS whose host
        approved and whose seat is still being made ("approved, joining…")."""
        if self._gfs_join is None:
            return []
        return await self._gfs_join.joining_space_ids(user_id)

    async def list_busy_join_request_space_ids(self, user_id: str) -> list[str]:
        """Spaces whose host answered *user_id*'s GFS request "busy" lately
        and that they have not asked again since — Discover says "busy, try
        again later" next to "Ask to join"."""
        if self._gfs_join is None:
            return []
        busy = await self._gfs_join.busy_space_ids(user_id)
        if not busy:
            return []
        pending = set(await self.list_pending_join_request_space_ids(user_id))
        return [space_id for space_id in busy if space_id not in pending]

    def attach_redeem_coordinator(self, coordinator) -> None:
        """Wire the §D2 cross-instance invite-token redeem driver.

        Optional: when not attached (early boot / unit tests),
        :meth:`redeem_invite_token` falls back to the local-only
        :meth:`accept_invite_token` path and refuses non-local
        ``issuer_instance_id`` requests.
        """
        self._redeem_coordinator = coordinator
        # And the reverse: the coordinator needs us to sign + fan out the
        # v_23 roster gossip for a seat a redeem just installed, so every
        # OTHER member household holds a row for the new household (the
        # §24.11 space-writer gate has nothing to refuse on without one).
        attach = getattr(coordinator, "attach_space_service", None)
        if attach is not None:
            attach(self)

    def attach_mesh(
        self,
        *,
        route_service: RouteDiscoveryService,
        routed_handler: SpaceRoutedHandler,
    ) -> None:
        """Wire the §D2-PR2 federation-mesh routing pair.

        Thin delegation to :meth:`FederationService.attach_mesh` —
        mesh state lives on the federation service so every space-
        content fanout (not just the private-invite family) benefits
        from per-peer mesh fallback. Kept here so existing wiring
        sites don't have to change their call site, but the source
        of truth is the federation service itself.

        Raises ``RuntimeError`` if :meth:`attach_federation` hasn't
        run yet — there's nowhere to hang the mesh refs without a
        live :class:`FederationService`.
        """
        if self._federation is None:
            raise RuntimeError(
                "space_service.attach_mesh: federation not attached; "
                "call attach_federation first",
            )
        self._federation.attach_mesh(
            route_service=route_service,
            routed_handler=routed_handler,
        )

    async def _on_remote_join_request_approved_bus(
        self,
        event: RemoteJoinRequestApproved,
    ) -> None:
        """Start the approval's redeem and return at once.

        This runs inside the inbound pipeline handling the host's
        SPACE_JOIN_REQUEST_APPROVED, which reads a peer's DataChannel frames
        one at a time — and the redeem waits for the host's ACK on that same
        channel. Awaited here, the ACK could only be read after the redeem
        had timed out: the host seated the household, which never seated
        itself. So the redeem runs as its own task (failures are logged by
        :meth:`on_remote_join_request_approved`).
        """
        task = asyncio.create_task(
            self.on_remote_join_request_approved(
                event.request_id,
                invite_token=event.invite_token,
            ),
            name=f"join-approval-{event.request_id}",
        )
        self._join_approvals.add(task)
        task.add_done_callback(self._join_approvals.discard)

    async def wait_join_approvals(self) -> None:
        """Wait for approval redeems still running (tests, shutdown)."""
        await wait_tasks_done(lambda: self._join_approvals)

    async def on_tier_change(
        self,
        space_id: str,
        *,
        was_global: bool,
        is_global: bool,
        gfs_ids: tuple[str, ...] = (),
    ) -> None:
        """List or withdraw a space we OWN when it crosses the global
        boundary.

        * Entering global: listed on exactly *gfs_ids* — the owner's
          choice, already validated. None chosen (a remote admin's approved
          proposal, or no GFS connected) leaves it "global, not listed"
          until the owner picks servers; the SPA says so (``gfs_unlisted``).
        * Leaving global: withdrawn from the GFSs that list it, and only
          those — a GFS that never listed the space never hears its id.

        Never touches a GFS for a public space (public is discoverable only
        by connected households). Failures are logged by the GFS services;
        never raised.
        """
        if was_global == is_global or not await self._owns(space_id):
            return
        if is_global:
            if not gfs_ids:
                log.info(
                    "space %s is global but listed on no GFS until its owner picks one",
                    space_id,
                )
                return
            if self._gfs_selection is None:
                return
            # Only servers still active at execution (a quorum may have
            # taken days); one disconnected since is skipped, not an error.
            ids = await self._gfs_selection.still_active(gfs_ids)
            if len(ids) < len(gfs_ids):
                log.warning(
                    "space %s: %d chosen GFS(s) no longer connected — not listed there",
                    space_id,
                    len(gfs_ids) - len(ids),
                )
            await self._gfs_selection.apply(space_id, ids)
        elif self._gfs is not None:
            await self._gfs.unpublish_space_from_listed(space_id)

    async def _owns(self, space_id: str) -> bool:
        space = await self._spaces.get(space_id)
        return bool(
            space is not None
            and self._own_instance_id
            and space.owner_instance_id == self._own_instance_id
        )

    async def _ensure_content_key(self, space_id: str) -> None:
        """Mint epoch 0 for a space that sits in a public tier.

        A PUBLIC / GLOBAL space's audience may be followers only —
        nobody is ever invited cross-household, so the §D1b invite-metadata
        builder (the only other caller of ``initialise_for_space``) never
        runs. Without a key the public-relay producers log "no content key …
        cannot relay" forever, and a new follower never receives one
        either. Both of those can happen before the first post, so the key is
        established the moment the space enters a public tier.

        Idempotent (``initialise_for_space`` is a no-op when a key exists, so
        an existing epoch is never rotated away) and fail-soft: the crypto
        service is optional in several stacks, and a minting failure must not
        abort space creation or a config change.
        """
        if self._space_crypto is None:
            return
        try:
            await self._space_crypto.initialise_for_space(space_id)
        except Exception:
            log.exception("failed to mint content key for space=%s", space_id)

    async def set_cover(
        self,
        space_id: str,
        *,
        actor_username: str,
        raw_bytes: bytes,
    ) -> Space:
        """Transcode the upload to WebP, persist, bump cover_hash, and
        publish :class:`SpaceConfigChanged` so federation + WS fan out.
        """
        if self._covers is None:
            raise RuntimeError("cover repo not attached")
        space = await self._require_space(space_id)
        await self._require_admin_or_owner(space, actor_username)
        webp = await _space_image_within_cap(
            raw_bytes, size=SPACE_COVER_MAX_DIMENSION, max_bytes=SPACE_COVER_MAX_BYTES
        )
        hash_ = compute_picture_hash(webp)
        await self._covers.set(
            space_id,
            bytes_webp=webp,
            hash=hash_,
            width=SPACE_COVER_MAX_DIMENSION,
            height=SPACE_COVER_MAX_DIMENSION,
        )
        await self._spaces.set_cover_hash(space_id, hash_)
        sequence = await self._spaces.increment_config_sequence(space_id)
        updated = replace(space, cover_hash=hash_)
        await self._bus.publish(
            SpaceConfigChanged(
                space_id=space_id,
                event_type=SpaceConfigEventType.COVER_UPDATED.value,
                payload={"cover_hash": hash_},
                sequence=sequence,
            )
        )
        return updated

    async def clear_cover(
        self,
        space_id: str,
        *,
        actor_username: str,
    ) -> Space:
        if self._covers is None:
            raise RuntimeError("cover repo not attached")
        space = await self._require_space(space_id)
        await self._require_admin_or_owner(space, actor_username)
        await self._covers.clear(space_id)
        await self._spaces.set_cover_hash(space_id, None)
        sequence = await self._spaces.increment_config_sequence(space_id)
        updated = replace(space, cover_hash=None)
        await self._bus.publish(
            SpaceConfigChanged(
                space_id=space_id,
                event_type=SpaceConfigEventType.COVER_UPDATED.value,
                payload={"cover_hash": None},
                sequence=sequence,
            )
        )
        return updated

    async def set_icon(
        self,
        space_id: str,
        *,
        actor_username: str,
        raw_bytes: bytes,
    ) -> Space:
        """Transcode the upload to a small square WebP, persist as the
        space icon (avatar), bump icon_hash, and publish
        :class:`SpaceConfigChanged`. Mirrors :meth:`set_cover`."""
        if self._icons is None:
            raise RuntimeError("icon repo not attached")
        space = await self._require_space(space_id)
        await self._require_admin_or_owner(space, actor_username)
        webp = await _space_image_within_cap(
            raw_bytes, size=SPACE_ICON_MAX_DIMENSION, max_bytes=SPACE_ICON_MAX_BYTES
        )
        hash_ = compute_picture_hash(webp)
        await self._icons.set(
            space_id,
            bytes_webp=webp,
            hash=hash_,
            width=SPACE_ICON_MAX_DIMENSION,
            height=SPACE_ICON_MAX_DIMENSION,
        )
        await self._spaces.set_icon_hash(space_id, hash_)
        sequence = await self._spaces.increment_config_sequence(space_id)
        updated = replace(space, icon_hash=hash_)
        await self._bus.publish(
            SpaceConfigChanged(
                space_id=space_id,
                event_type=SpaceConfigEventType.ICON_UPDATED.value,
                payload={"icon_hash": hash_},
                sequence=sequence,
            )
        )
        return updated

    async def clear_icon(
        self,
        space_id: str,
        *,
        actor_username: str,
    ) -> Space:
        if self._icons is None:
            raise RuntimeError("icon repo not attached")
        space = await self._require_space(space_id)
        await self._require_admin_or_owner(space, actor_username)
        await self._icons.clear(space_id)
        await self._spaces.set_icon_hash(space_id, None)
        sequence = await self._spaces.increment_config_sequence(space_id)
        updated = replace(space, icon_hash=None)
        await self._bus.publish(
            SpaceConfigChanged(
                space_id=space_id,
                event_type=SpaceConfigEventType.ICON_UPDATED.value,
                payload={"icon_hash": None},
                sequence=sequence,
            )
        )
        return updated

    # ── Space lifecycle ────────────────────────────────────────────────

    async def create_space(
        self,
        *,
        owner_username: str,
        name: str,
        description: str | None = None,
        emoji: str | None = None,
        space_type: SpaceType | str = SpaceType.PRIVATE,
        join_mode: JoinMode | str = JoinMode.INVITE_ONLY,
        features: SpaceFeatures | None = None,
        retention_days: int | None = None,
        retention_exempt_types: tuple[str, ...] | list[str] | None = None,
        category: str | None = None,
        gfs_ids: object = None,
        lat: object = None,
        lon: object = None,
        radius_km: object = None,
        place: object = None,
    ) -> Space:
        """Create a new space and seat the creator as owner.

        ``place`` (``{lat, lon}``) pins a GLOBAL space to a place, for
        sorting Discover by distance only (``domain/space_place``); any other
        tier is a 422 ``PLACE_PIN_GLOBAL_ONLY``. Never defaulted to the
        household's home — the owner chose it.

        ``lat`` / ``lon`` / ``radius_km`` make a PUBLIC space a local
        community (``domain/local_community``): a household joins only while
        its home (rounded to ~1 km and carried by the join) lies inside. All three or none; any other
        tier with an area is a 422 ``LOCAL_AREA_PUBLIC_ONLY``. The centre is
        truncated to 4 dp before it is stored. The creator is seated as owner
        whatever their own home — creating is not joining.

        A GLOBAL space is listed on the GFSs in *gfs_ids* (this household's
        active connections, at most 8) and needs at least one while any is
        active (422 ``GFS_SELECTION_REQUIRED``). Any other tier takes none:
        a public space is never on a GFS."""
        owner = await self._users.get(owner_username)
        if owner is None:
            raise NotFoundError(f"owner {owner_username!r} not found")
        if not name.strip():
            raise ValueError("space name must not be empty")
        require_space_name_and_emoji(name.strip(), emoji)

        stype = _coerce_space_type(space_type)
        jmode = _coerce_join_mode(join_mode)
        if stype is SpaceType.HOUSEHOLD:
            # Everyone in the home is a member — there is no join gate.
            jmode = JoinMode.OPEN

        if category is not None and category not in SPACE_CATEGORIES:
            raise ValueError(f"unknown category {category!r}")
        area = _local_area_from_input(stype, lat, lon, radius_km)
        pin = _place_pin_from_input(stype, place)
        if (
            area is not None
            and features is not None
            and (features.delegated_admin_authority)
        ):
            # Same rule as set_local_area: a delegated admin's household
            # would seat people without the host's area check.
            raise LocalAreaDelegatedError()

        # The owner's GFS choice, checked before anything is stored.
        chosen_gfs: tuple[str, ...] = ()
        if stype is SpaceType.GLOBAL:
            chosen_gfs = await self.check_gfs_selection(gfs_ids, required=True)
        elif gfs_ids:
            raise GfsSelectionInvalidError("not_global")

        if stype in PUBLIC_SPACE_TIERS:
            # §CP.R: a protected account may create private / household
            # spaces, never one advertised to peers or connection servers.
            await self._require_unrestricted(
                owner.user_id, ProtectedCapability.PUBLIC_SPACES
            )

        if stype is SpaceType.PUBLIC:
            count = len(await self._spaces.list_by_type(SpaceType.PUBLIC))
            if count >= MAX_PUBLIC_SPACES:
                raise PublicSpaceLimitError(
                    f"instance already advertises {count} public spaces "
                    f"(max {MAX_PUBLIC_SPACES})"
                )

        kp = generate_identity_keypair()
        exempt_types = normalize_retention_exempt_types(
            retention_exempt_types, strict=True
        )
        space = Space(
            id=uuid.uuid4().hex,
            name=name.strip(),
            owner_instance_id=self._own_instance_id,
            owner_username=owner.username,
            identity_public_key=kp.public_key.hex(),
            config_sequence=0,
            features=features or NEW_SPACE_FEATURES,
            space_type=stype,
            join_mode=jmode,
            description=description.strip() if description else None,
            emoji=emoji,
            retention_days=retention_days
            if (retention_days is None or retention_days > 0)
            else None,
            retention_exempt_types=exempt_types,
            category=category,
            lat=area.lat if area is not None else pin.lat if pin is not None else None,
            lon=area.lon if area is not None else pin.lon if pin is not None else None,
            # A public space's area, or a global pin's radius hint.
            radius_km=(
                area.radius_km
                if area is not None
                else pin.radius_km
                if pin is not None
                else None
            ),
        )
        # The new config, measured whole, within the limit every space has
        # — before anything is stored.
        require_config_fits(space)
        await self._spaces.save(space)
        # Persist the space's Ed25519 PRIVATE seed (KEK-wrapped at rest) so
        # this household — the space owner — can later sign space-authority
        # events. The matching public half is published as
        # ``identity_public_key``; the seed NEVER federates.
        await self._spaces.set_space_seed(space.id, kp.private_key)
        # Seat the creator as owner.
        await self._spaces.save_member(
            SpaceMember(
                space_id=space.id,
                user_id=owner.user_id,
                role=SpaceRole.OWNER,
                joined_at=datetime.now(UTC).isoformat(),
            )
        )
        await self._spaces.add_space_instance(space.id, self._own_instance_id)
        if stype in PUBLIC_SPACE_TIERS:
            await self._ensure_content_key(space.id)
        await self.on_tier_change(
            space.id,
            was_global=False,
            is_global=stype is SpaceType.GLOBAL,
            gfs_ids=chosen_gfs,
        )
        await self.seat_household_members(space, actor_user_id=owner.user_id)
        return space

    async def ensure_space_seed(self, space_id: str) -> bytes | None:
        """Return the space's raw 32-byte Ed25519 seed, minting one if needed.

        * If a seed is already stored, return it unchanged.
        * If the column is NULL **and this household owns the space**, mint a
          fresh keypair, persist the KEK-wrapped seed, replace
          ``identity_public_key`` with the new public half, and return the new
          seed. Pre-upgrade owned spaces had their private key discarded at
          create time, so a *fresh* identity is the only recovery — the old
          public key has no recoverable private half.
        * If the column is NULL on an owned space whose key was already
          rotated (``authority_key_epoch > 0``, v_44), members pin a
          certified key: the seed is re-minted through
          :meth:`SpaceAuthorityRotationService.rotate`, which certifies the
          new key and sends members the bundle. Without a wired rotation it
          returns ``None`` rather than fork the pin.
        * If the column is NULL and the space is **not** owned by this
          household, return ``None`` — we never held its private key and must
          never mint a new identity for a space hosted elsewhere.
        """
        space = await self._spaces.get(space_id)
        if space is None:
            raise NotFoundError(f"space {space_id!r} not found")

        existing = await self._spaces.get_space_seed(space_id)
        if existing is not None:
            return existing

        owned = (
            self._own_instance_id is not None
            and space.owner_instance_id == self._own_instance_id
        )
        if not owned:
            return None

        if space.authority_key_epoch > 0:
            # The members pin a CERTIFIED key: a fresh, uncertified pubkey
            # would fork the space (they refuse everything it signs). Mint it
            # through a real rotation, which certifies it and tells them.
            if self._authority_rotation is None:
                log.warning(
                    "space %s: seed missing at authority epoch %d and no "
                    "rotation wired — not minting an uncertified key",
                    space_id,
                    space.authority_key_epoch,
                )
                return None
            await self._authority_rotation.rotate(space_id)
            return await self._spaces.get_space_seed(space_id)

        kp = generate_identity_keypair()
        # Replace the published public key via a targeted update (``save``'s
        # upsert no longer touches identity_public_key, so a remote stub
        # re-save can't clobber it), then store the matching wrapped seed.
        await self._spaces.set_space_pubkey(space_id, kp.public_key.hex())
        await self._spaces.set_space_seed(space_id, kp.private_key)
        return kp.private_key

    async def dissolve_space(
        self,
        space_id: str,
        *,
        actor_username: str,
    ) -> None:
        """Hard-delete a space and all its content (owner only).

        Dissolution is a permanent removal, not a soft archive:

        1. unpublish from any paired GFS (while the row still exists);
        2. broadcast :data:`FederationEventType.SPACE_DISSOLVED` to every
           member household (explicitly — not via the config-change
           subscriber — so propagation can't silently no-op if that
           subscriber isn't wired) so they hard-delete their copy too;
        3. publish :class:`SpaceConfigChanged` (``DISSOLVED``) for the
           local realtime fan-out so connected tabs drop the space;
        4. drop the entire content graph (FK cascade) and unlink every
           on-disk media file the space owned.

        Steps 1–3 run *before* the purge because the broadcast + WS
        fan-out resolve recipients from the membership / instance rows
        the cascade is about to delete.
        """
        space = await self._require_space(space_id)
        await self._require_owner(space, actor_username)
        if self._gfs is not None and await self._owns(space_id):
            # Withdrawn from the GFSs that list it — whatever its tier (a
            # listing may predate a tier change) — and only those.
            await self._gfs.unpublish_space_from_listed(space_id)
        if self._federation is not None:
            try:
                await self._federation.broadcast_to_space_members(
                    space_id,
                    FederationEventType.SPACE_DISSOLVED,
                    {"space_id": space_id},
                )
            except Exception:
                log.exception("SPACE_DISSOLVED broadcast failed for space=%s", space_id)
        sequence = await self._spaces.increment_config_sequence(space_id)
        await self._bus.publish(
            SpaceConfigChanged(
                space_id=space_id,
                event_type=SpaceConfigEventType.DISSOLVED.value,
                payload={},
                sequence=sequence,
            )
        )
        # Who was in this space before the cascade takes the rows away —
        # needed after the purge to decide which space-scoped seats are
        # now orphaned.
        member_instances = await self._spaces.list_member_instances(space_id)
        await purge_space_and_media(
            space_repo=self._spaces,
            media_dir=self._media_dir,
            media_refs=self._media_refs,
            space_id=space_id,
        )
        self._forget_roster_space(space_id)
        for instance_id in member_instances:
            await self.revoke_space_session_if_orphaned(instance_id)

    async def revoke_space_session_if_orphaned(
        self,
        instance_id: str,
        *,
        notify: bool = True,
    ) -> bool:
        """Drop a §D2b space-scoped seat once nothing justifies it.

        A ``source = space_session`` ``remote_instances`` row exists for
        exactly one reason: an invite token was redeemed and the two
        households ended up sharing a space. It is CONFIRMED and it holds
        live directional session keys — so leaving it behind after the
        last shared membership ends (kick, ban, leave, dissolve) keeps a
        household we have no relationship with holding valid keys to us,
        forever. Nothing else ever cleaned it up.

        The single choke point for all four paths: every one of them ends
        by removing the ``space_instances`` row, so "does this instance
        still appear in ANY of our spaces" is the whole question.

        ``notify=False`` skips the outbound ``SPACE_SESSION_CLEANUP`` and is
        what the *inbound* half passes — otherwise the two households would
        each answer the other's teardown with one of their own, the second
        of which arrives at a household that has already deleted the row
        and is rejected by the pipeline.

        Returns ``True`` when a row was deleted. No-ops — deliberately —
        for a ``manual`` (QR-paired) peer: that relationship was never
        about a space and outlives every space.
        """
        if self._federation_repo is None or self._instance_purger is None:
            return False
        instance = await self._federation_repo.get_instance(instance_id)
        if instance is None or instance.source is not InstanceSource.SPACE_SESSION:
            return False
        # v_89 — one of this household's spaces with *instance_id* ended: a
        # mailbox no space we are in needs any more is closed and
        # unregistered.
        if self._mailboxes is not None:
            try:
                await self._mailboxes.release_unused()
            except Exception:
                log.warning("space session: releasing mailboxes failed", exc_info=True)
        if await self._spaces.instance_in_any_space(instance_id):
            return False
        # Tell the other side first — the send needs the row we are about
        # to delete (the relay transport reads its key-wrap key and its
        # introducing server off it). Best-effort: if it never lands, the
        # peer is left holding a dead seat whose envelopes we now refuse,
        # which is the safe direction to fail.
        if notify and self._federation is not None:
            try:
                await self._federation.send_event(
                    to_instance_id=instance_id,
                    event_type=FederationEventType.SPACE_SESSION_CLEANUP,
                    payload={"reason": "no_shared_spaces"},
                )
            except Exception:
                log.exception(
                    "SPACE_SESSION_CLEANUP to %s failed; dropping our row anyway",
                    instance_id,
                )
        await self._instance_purger.purge(instance_id)
        log.info(
            "space session: dropped the space-scoped seat for %s — no shared "
            "space is left to justify it",
            instance_id,
        )
        return True

    async def release_unjoined_space(self, space_id: str) -> bool:
        """The one place a household stops being a member household of a
        space hosted elsewhere: called by every path that ends our people's
        seats there (a leave or unfollow, the host's removal or ban, the
        space ending on its host). Once :func:`member_household_here` says
        no — none of our people sits in it, or it ended for us
        (:func:`space_ended`: our people keep a read-only copy, but nobody is
        a member any more) — its ``space_instances`` rows go, and with them
        all that rides them: the fan-out targets, the sync sweep's BEGINs and
        watermarks, the households' mesh claims and member cards. A rejoin
        then starts from fresh rows, like a first join. The space and its
        content stay as they are (a leave deletes nothing user visible).
        Under :meth:`seating_lock`, so a join seating the space at the same
        time never loses the rows it just made.

        Then every §D2b seat of the space's households and acting hosts that
        no shared space justifies any more ends, without a notice (each side
        ends its own: the host on our leave, a co-member on the host's LEFT
        gossip) — also when the rows already went with an earlier release.
        One exception while the space has not ended: the owner's seat, when
        the owner takes our ``SPACE_INSTANCE_LEFT`` (v_49) — the leave may
        still be queued on it, and the owner's ``SPACE_SESSION_CLEANUP``
        (or its removal, which ends the space here) ends it. Returns whether
        rows were dropped."""
        own = self._own_instance_id or ""
        space = await self._spaces.get(space_id)
        if space is None or await member_household_here(
            self._spaces, space, own_instance_id=own
        ):
            # The common case (another of our people stays), without waiting
            # on a join that holds the lock across its send.
            return False
        async with self.seating_lock(space_id):
            space = await self._spaces.get(space_id)
            if space is None or await member_household_here(
                self._spaces, space, own_instance_id=own
            ):
                return False
            households = await self._spaces.list_member_instances(space_id)
            for instance_id in households:
                await self._spaces.remove_space_instance(space_id, instance_id)
        if households:
            log.info(
                "space %s: we are no member household of it any more — "
                "dropped its %d member household row(s)",
                space_id,
                len(households),
            )
        owner = space.owner_instance_id
        keep_owner = (
            not space_ended(space)
            and self._federation is not None
            and await self._federation.peer_supports(
                owner, min_version=FederationCapability.MIN_FOR_MEMBER_GFS_PUBLISH
            )
        )
        hosts = await acting_hosts(
            self._spaces, self._remote_members, space, own_instance_id=own
        )
        for instance_id in dict.fromkeys([*households, *hosts]):
            if instance_id == own or (keep_owner and instance_id == owner):
                continue
            await self.revoke_space_session_if_orphaned(instance_id, notify=False)
        return bool(households)

    async def sweep_unjoined_spaces(self, *, judge_seats: bool = True) -> int:
        """Startup (idempotent): the release for spaces our people left
        before :meth:`release_unjoined_space` existed (#1449). Such a space
        kept every household row, so its households stayed fan-out targets
        and their §D2b seats never looked orphaned — the host's
        ``SPACE_SESSION_CLEANUP`` was refused back then, since our stale
        rows still said we shared the space.

        Runs :meth:`release_unjoined_space` (the one rule,
        :func:`member_household_here`) for every space that has household
        rows, then ends every confirmed seat nothing justifies any more (no
        shared space, no live seat in a space we host) and nothing is queued
        on (the purge would drop it). No notice: each side ends its own.
        Each space and seat fails on its own. Mailboxes a purged seat
        needed go at the mailbox sweep's next tick (they are not loaded
        yet). Startup only, before any transport or join runs: it takes no
        seating or redeem lock. See ``docs/protocol/spaces.md``. Returns how
        many spaces were released."""
        released = 0
        for space_id in await self._spaces.list_spaces_with_instances():
            try:
                if await self.release_unjoined_space(space_id):
                    released += 1
            except Exception:
                log.exception("spaces: startup release of %s failed", space_id)
        if released:
            log.warning(
                "spaces: released %d space(s) no person of ours is in any more",
                released,
            )
        if not judge_seats or self._federation_repo is None or self._federation is None:
            # ``judge_seats=False`` after a Recovery Kit alone: the seats came
            # back without the people, rosters and rows that justify them,
            # and the other side keeps its half (no notice is sent) — ending
            # ours would cut it off: its next redeem of an invite of ours
            # goes over its seat and dies here, and a redeem of ours
            # re-seats us with the roles reversed. Leaves, kicks and
            # dissolves still end such a seat (see docs/protocol/spaces.md).
            return released
        # Every confirmed peer; only a space-session seat can end here
        # (``revoke_space_session_if_orphaned`` leaves any other alone).
        seats = await self._federation_repo.list_instances(
            status=PairingStatus.CONFIRMED.value,
        )
        if not await self._users.list_active():
            # No person here yet — the boot between a Recovery Kit restore
            # (seats come back) and the data backup's import (the spaces
            # and rosters that justify them come back): nothing to judge by.
            return released
        justified = await self._households_our_spaces_need()
        for seat in seats:
            if seat.id in justified:
                continue
            try:
                if await self._federation.has_queued_for(seat.id):
                    continue
                await self.revoke_space_session_if_orphaned(seat.id, notify=False)
            except Exception:
                log.exception("spaces: startup seat check of %s failed", seat.id)
        return released

    async def _households_our_spaces_need(self) -> set[str]:
        """Every household a space this household is a member household of
        (:func:`member_household_here`) still needs: its acting hosts, the
        households its ``space_instances`` rows name and those its roster
        seats. Judged by membership, not by ``space_instances`` alone — a
        restore brings seats and rosters back before those rows, and a
        redeem's row can be cut by a crash."""
        own = self._own_instance_id or ""
        needed: set[str] = set()
        for space in await self._spaces.list_all():
            if not await member_household_here(
                self._spaces, space, own_instance_id=own
            ):
                continue
            needed.update(
                await acting_hosts(
                    self._spaces, self._remote_members, space, own_instance_id=own
                )
            )
            needed.update(await self._spaces.list_member_instances(space.id))
            if self._remote_members is not None:
                needed.update(
                    m.instance_id
                    for m in await self._remote_members.list_for_space(space.id)
                )
        return needed

    async def end_space_session_if_unused(self, instance_id: str) -> bool:
        """v_89 — a household left a space's member directory: end its
        ``space_session`` seat once no shared space justifies it. No
        ``SPACE_SESSION_CLEANUP``: a directory seat has no address to send
        one to, and the other side ends its own the same way."""
        return await self.revoke_space_session_if_orphaned(instance_id, notify=False)

    async def apply_space_session_cleanup(self, instance_id: str) -> bool:
        """Inbound half of :meth:`revoke_space_session_if_orphaned`.

        The peer told us it dropped its space-scoped seat for us. We drop
        ours — but only once *our* view agrees there is no shared space
        left, so a peer that leaves one of two shared spaces (or lies)
        can't tear down a seat that is still carrying the other.
        """
        return await self.revoke_space_session_if_orphaned(
            instance_id,
            notify=False,
        )

    async def _forward_admin_action_if_remote(
        self,
        space: Space,
        actor_username: str,
        action: str,
        params: dict,
    ) -> bool:
        """Forward an admin-level mutation to the host when this space is
        hosted on another household (#114, cross-household admin actions,
        v_15+).

        Generalises the kick path in :meth:`remove_member`: a remote admin
        can't mutate their local stub for config / ban / archive (the
        stub isn't authoritative and the change wouldn't federate), so we
        ship a :data:`FederationEventType.SPACE_REMOTE_ADMIN_ACTION` intent
        envelope to the host. The host re-validates the actor's role and
        runs the real method; the result federates back via the normal
        outbounds.

        Returns ``True`` when the action was forwarded — the caller MUST
        then return without touching the local stub. Returns ``False``
        when this instance owns the space, so the caller proceeds with the
        normal local path.

        Raises :class:`SpacePermissionError` when the host is too old to
        handle the action (sub-``MIN_FOR_REMOTE_ADMIN_ACTION``) rather than
        silently mutating the stub into divergence with the host.
        """
        if (
            self._own_instance_id is None
            or not space.owner_instance_id
            or space.owner_instance_id == self._own_instance_id
        ):
            return False  # we are the host — run locally
        if self._federation is None:
            raise RuntimeError(
                "remote-admin action requires federation to be attached",
            )
        if not await self._federation.peer_supports(
            space.owner_instance_id,
            min_version=FederationCapability.MIN_FOR_REMOTE_ADMIN_ACTION,
        ):
            raise SpacePermissionError(
                "this space's host doesn't support remote admin actions yet "
                "— ask the host's operator to upgrade",
            )
        actor = await self._users.get(actor_username)
        if actor is None:
            raise NotFoundError(f"actor {actor_username!r} not found")
        result = await self._federation.send_with_mesh_fallback(
            to_instance_id=space.owner_instance_id,
            event_type=FederationEventType.SPACE_REMOTE_ADMIN_ACTION,
            payload={
                "space_id": space.id,
                "actor_user_id": actor.user_id,
                "actor_instance_id": self._own_instance_id,
                "action": action,
                "params": params,
            },
            space_id=space.id,
        )
        # Never report "sent" for an envelope that went nowhere. A queued
        # direct send (durable outbox) or a throttled relay (still parked)
        # will arrive; every other failure — no route, unknown or
        # unconfirmed host — is a single-attempt loss.
        if (
            isinstance(result, DeliveryResult)
            and not result.ok
            and result.error
            not in (DELIVERY_ERROR_QUEUED, DELIVERY_ERROR_RELAY_THROTTLED)
        ):
            log.warning(
                "forwarded %s for space=%s did not reach host %s: %s",
                action,
                space.id,
                space.owner_instance_id,
                result.error,
            )
            raise HostUnreachableError(space.owner_instance_id)
        return True

    async def _executes_locally_as_delegated_admin(self, space: Space) -> bool:
        """Whether this household may execute an admin action LOCALLY +
        authoritatively instead of forwarding to the (offline) owner host.

        True iff ALL hold (owner-offline-spaces epic, Phase 4a/4b):

        * the space is hosted on ANOTHER household (we're not the owner host);
        * the owner opted in via ``features.delegated_admin_authority``; and
        * THIS household holds the space's Ed25519 signing seed (delivered via
          SPACE_ADMIN_KEY_SHARE, v_22) — so any roster/config event we emit is
          space-authority-signed and every member (incl. the offline owner on
          reconnect) accepts it by verifying the signature, not ``from_instance``.

        When False, the caller falls through to the v_15
        ``_forward_admin_action_if_remote`` path (Phase 6 gates that behind
        owner approval). Fail-closed: any error resolving the seed → False, so
        we forward rather than mutate a non-authoritative local stub. Used by
        both :meth:`update_config` and the removal-class actions (ban / remove)
        so the local-vs-forward decision stays uniform.
        """
        is_remote_host = bool(space.owner_instance_id) and (
            space.owner_instance_id != self._own_instance_id
        )
        if not is_remote_host or not space.features.delegated_admin_authority:
            return False
        try:
            return await self._spaces.get_space_seed(space.id) is not None
        except Exception:
            log.exception(
                "_executes_locally_as_delegated_admin: get_space_seed failed for %s",
                space.id,
            )
            return False

    async def share_admin_signing_seed(
        self,
        space: Space,
        *,
        instance_id: str,
        mint: bool = True,
    ) -> bool:
        """Ship the space's Ed25519 signing seed to a REMOTE admin household
        (delegated-admin authority, v_22).

        SECURITY: this distributes the space's PRIVATE signing key, so it is
        narrowly gated and fail-closed:

        * Only when this household OWNS the space (the owner is the sole
          authoritative holder of the seed).
        * Only when ``features.delegated_admin_authority`` is enabled — the
          owner's explicit opt-in.
        * Only to the admin's ``instance_id``, via the encrypted peer-pair
          path (:meth:`FederationService.send_with_mesh_fallback` → the
          directional session key). The seed is NEVER broadcast.
        * Only when the admin household advertises
          :data:`FederationCapability.MIN_FOR_SPACE_ADMIN_KEY_SHARE`; a
          sub-v_22 peer has no handler, so we SKIP the send and warn rather
          than blast a private key at a peer that would drop it.

        Callers MUST pre-check ownership + the flag (the
        ``set_remote_member_role`` / ``update_config`` call sites do); this
        helper re-asserts ownership defensively and no-ops if it can't mint
        the seed. Failures are logged and swallowed — a missed share never
        breaks the triggering role/config write; the admin simply can't act
        offline until a later re-share succeeds.

        ``True`` when a share passed every gate and was handed to the send
        path (:meth:`prepare_admin_seed_share` + :meth:`send_admin_seed_share`,
        which a caller holding the rotation lock runs apart: build under the
        lock, send outside it).
        """
        prepared = await self.prepare_admin_seed_share(
            space, instance_id=instance_id, mint=mint
        )
        if prepared is None:
            return False
        await self.send_admin_seed_share(prepared, instance_id=instance_id)
        return True

    async def prepare_admin_seed_share(
        self, space: Space, *, instance_id: str, mint: bool = True
    ) -> tuple[Space, dict] | None:
        """Every gate of :meth:`share_admin_signing_seed`, and the payload —
        ``(space as read, payload)`` — or ``None`` (nothing to send). No
        network send; the D1 probe may fetch ``/gfs/info``."""
        if self._federation is None:
            return None
        if (
            self._own_instance_id is None
            or space.owner_instance_id != self._own_instance_id
        ):
            # Not the owner — we don't hold the authoritative seed.
            return None
        if not await self._federation.peer_supports(
            instance_id,
            min_version=FederationCapability.MIN_FOR_SPACE_ADMIN_KEY_SHARE,
        ):
            log.warning(
                "delegated-admin: skipping signing-seed share to %s for space "
                "%s — peer is below v_%d (can't act on space authority offline "
                "until it upgrades)",
                instance_id,
                space.id,
                FederationCapability.MIN_FOR_SPACE_ADMIN_KEY_SHARE,
            )
            return None
        # Every space admin is equal, whichever way its household is reached
        # (owner decision 2026-11-15): one seated from an invite link or the
        # GFS directory (``InstanceSource.SPACE_SESSION``) takes the seed too,
        # over the GFS relay — once its build has the type in its seat
        # vocabulary (v_94). An older one would refuse it at its peer-class
        # gate, so it is not sent and the admin acts through the host.
        if not await self._seed_share_reaches_seat(space, instance_id):
            return None
        # D1 (owner decision 2026-11-15): a seed goes out only while every GFS
        # holding state tied to the space's authority key can be moved onto a
        # new one — otherwise revoking that admin could not be enforced there.
        if self._gfs is not None and not await self._gfs.authority_key_revocable(
            space.id
        ):
            await self._tell_owner_delegation_blocked(space.id)
            log.warning(
                "delegated-admin: not sharing the signing seed for space %s "
                "with %s — a GFS that holds the space's authority key could "
                "not be moved onto a new key, so a revocation would not be "
                "enforced there; the admin acts through the host until then",
                space.id,
                instance_id,
            )
            return None
        # Re-read: a rotation may have moved the key since the caller
        # fetched ``space`` (the share must name the CURRENT key + epoch).
        space = await self._spaces.get(space.id) or space
        rotation_aware = await self._federation.peer_supports(
            instance_id,
            min_version=FederationCapability.MIN_FOR_SPACE_AUTHORITY_ROTATION,
        )
        if space.authority_key_epoch > 0 and not rotation_aware:
            # v_44 — the key was rotated, and a household below v_44 still
            # pins the old one: it would store a seed whose signatures its
            # own verifiers refuse, with no cert to re-pin from. No safe
            # degraded share exists.
            log.warning(
                "delegated-admin: skipping signing-seed share to %s for space "
                "%s — its authority key was rotated and the peer is below v_%d "
                "(it can't re-pin); it acts through the host until it upgrades",
                instance_id,
                space.id,
                FederationCapability.MIN_FOR_SPACE_AUTHORITY_ROTATION,
            )
            return None
        # ``mint=False``: a caller holding the rotation's per-space lock must
        # never re-mint a lost seed — that runs a rotation, which takes the
        # same (non-re-entrant) lock.
        seed = (
            await self.ensure_space_seed(space.id)
            if mint
            else await self._spaces.get_space_seed(space.id)
        )
        if seed is None:
            log.warning(
                "delegated-admin: no signing seed available for space %s — "
                "cannot share to %s",
                space.id,
                instance_id,
            )
            return None
        # The seed, the key it is for and the cert must be one rotation's: a
        # rotation landing between these reads would otherwise ship the new
        # seed under the old epoch and cert (the rotation re-shares to the
        # admins it keeps on its own).
        current = await self._spaces.get(space.id)
        if (
            current is None
            or current.authority_key_epoch != space.authority_key_epoch
            or ed25519_public_key(seed).hex()
            != (current.identity_public_key or "").lower()
        ):
            log.info(
                "delegated-admin: the authority key of %s moved while sharing "
                "its seed with %s — skipped (the rotation re-shares)",
                space.id,
                instance_id,
            )
            return None
        space = current
        # Last word before the payload: the household must STILL hold a live
        # admin seat here and delegation must still be on. A share that
        # waited (a GFS probe, an echo-triggered re-share) must not hand the
        # new seed to a household a rotation revoked meanwhile.
        if not await self._seed_share_still_due(space, instance_id):
            log.info(
                "delegated-admin: %s holds no admin seat in %s (or delegation "
                "is off) — no seed share",
                instance_id,
                space.id,
            )
            return None
        payload: dict = {
            "space_id": space.id,
            "space_seed": base64.urlsafe_b64encode(seed).decode("ascii"),
            "seed_suite": SEED_SUITE_ED25519,
        }
        if rotation_aware:
            # v_44 — which key this seed belongs to, and (once rotated) the
            # owner's cert for it, so the receiver re-pins first and then
            # refuses a seed that doesn't match its pin.
            payload["key_epoch"] = space.authority_key_epoch
            cert = owner_authority_cert_via(self._federation, space)
            if cert is not None:
                payload["authority_cert"] = cert
        return space, payload

    async def send_admin_seed_share(
        self, prepared: tuple[Space, dict], *, instance_id: str
    ) -> None:
        """Send a share :meth:`prepare_admin_seed_share` built, and mark the
        seed as out unless the send definitively did not go out."""
        space, payload = prepared
        assert self._federation is not None
        try:
            # Audit: log the key-blast radius at INFO (recipient + space).
            log.info(
                "delegated-admin: sharing space signing seed for %s to admin "
                "household %s",
                space.id,
                instance_id,
            )
            result = await self._federation.send_with_mesh_fallback(
                to_instance_id=instance_id,
                event_type=FederationEventType.SPACE_ADMIN_KEY_SHARE,
                payload=payload,
                space_id=space.id,
            )
        except Exception:
            log.exception(
                "delegated-admin: signing-seed share to %s for space %s failed",
                instance_id,
                space.id,
            )
            # Whether it left is unknown: count it as out (the safe side).
            await self._spaces.mark_seed_shared(space.id)
            return
        if (
            isinstance(result, DeliveryResult)
            and not result.ok
            and result.error in _SEED_SHARE_NOT_SENT
        ):
            # Definitively not sent (no seat, no route, no host hop): no seed
            # is out. Anything else — delivered, or queued in an outbox /
            # behind a hop where it may still land — counts as out.
            log.warning(
                "delegated-admin: signing-seed share to %s for space %s could "
                "not be sent (%s); the admin acts through the host until a "
                "later share reaches it",
                instance_id,
                space.id,
                result.error,
            )
            return
        # v_44 — remember that a seed for the CURRENT key may be out, so a
        # later revocation rotates even if delegation is off by then.
        await self._spaces.mark_seed_shared(space.id)

    async def _seed_share_still_due(self, space: Space, instance_id: str) -> bool:
        """Delegation is on and *instance_id* holds a live admin seat in
        *space* (as passed — the caller compares its key epoch itself)."""
        if not space.features.delegated_admin_authority:
            return False
        return (
            self._remote_members is None
            or instance_id in await self._remote_members.list_admin_instances(space.id)
        )

    async def admin_seed_share_still_due(
        self, prepared: tuple[Space, dict], *, instance_id: str
    ) -> bool:
        """Re-check a share built under the rotation lock right before it is
        sent outside it: same key epoch and pin as built, delegation on, and
        the household still holds a live admin seat."""
        built, _payload = prepared
        current = await self._spaces.get(built.id)
        return (
            current is not None
            and current.authority_key_epoch == built.authority_key_epoch
            and current.identity_public_key == built.identity_public_key
            and await self._seed_share_still_due(current, instance_id)
        )

    async def _tell_owner_delegation_blocked(self, space_id: str) -> None:
        """D1 liveness: no admin can get the seed while a listing GFS can't
        take a new key (or prove it) — tell the owner, at most once per space
        per :data:`DELEGATION_BLOCKED_NOTICE_S` (a share is retried on every
        admin's echo; one notice is enough)."""
        now = time.monotonic()
        last = self._delegation_blocked_told.get(space_id)
        if last is not None and now - last < DELEGATION_BLOCKED_NOTICE_S:
            return
        self._delegation_blocked_told[space_id] = now
        try:
            await self._bus.publish(SpaceDelegationBlocked(space_id=space_id))
        except Exception:
            log.exception("delegated-admin: notice for %s failed", space_id)

    async def _seed_share_reaches_seat(self, space: Space, instance_id: str) -> bool:
        """Whether a seed share to *instance_id* can be taken there: any
        paired / mesh household, and a household seated from an invite link
        or the GFS directory at or above
        :data:`FederationCapability.MIN_FOR_RELAY_ADMIN_KEY_SHARE`."""
        if self._federation is None or self._federation_repo is None:
            return True
        peer = await self._federation_repo.get_instance(instance_id)
        if peer is None or peer.source is not InstanceSource.SPACE_SESSION:
            return True
        if await self._federation.peer_supports(
            instance_id,
            min_version=FederationCapability.MIN_FOR_RELAY_ADMIN_KEY_SHARE,
        ):
            return True
        log.warning(
            "delegated-admin: skipping signing-seed share to %s for space %s — "
            "a household reached through a GFS takes it from v_%d on; it acts "
            "through the host until it upgrades",
            instance_id,
            space.id,
            FederationCapability.MIN_FOR_RELAY_ADMIN_KEY_SHARE,
        )
        return False

    async def broadcast_remote_member_joined(
        self,
        space_id: str,
        *,
        instance_id: str,
        user_id: str,
        user_pk: str | None,
        display_name: str | None,
        role: str = SpaceRole.MEMBER,
        send_snapshot: bool = True,
    ) -> None:
        """Host-side roster JOINED gossip for a newly-accepted remote member
        (v_23). Called by :meth:`PrivateSpaceInviteHandler._on_accept` after it
        seats the accepting peer, so every member household converges its
        roster. No-ops gracefully if the space is gone or we hold no seed.

        ``send_snapshot`` then brings the joiner's own mirror up to date
        (:meth:`send_roster_snapshot`) — its invitation's roster was taken
        when the invitation was built. An invite-link redeem passes
        ``False``: its ACK carries a roster taken at seat time, and the
        redeemer has no space row yet to apply a snapshot to."""
        space = await self._spaces.get(space_id)
        if space is None:
            return
        await self._emit_member_roster_gossip(
            space,
            user_id=user_id,
            instance_id=instance_id,
            display_name=display_name,
            user_pk=user_pk,
            role=role,
            tombstoned=False,
        )
        if send_snapshot:
            await self.send_roster_snapshot(space.id, to_instance_id=instance_id)

    async def uses_gfs_private_channel(self, space: Space) -> bool:
        """Whether this PRIVATE space uses an opaque connection-server
        channel (v_51): created by its owner once it turned ``private_gfs``
        on and the space has a remote member household."""
        if space.space_type is not SpaceType.PRIVATE:
            return False
        return await self._spaces.get_gfs_channel(space.id) is not None

    async def send_roster_snapshot(
        self,
        space_id: str,
        *,
        to_instance_id: str,
        known_version: int | None = None,
        charge: Callable[[int], bool] | None = None,
        all_tombstones: bool = False,
        credentials_only: bool = False,
    ) -> bool:
        """Send household ``to_instance_id`` the whole roster of a space we host.

        One :data:`FederationEventType.SPACE_ROSTER_SNAPSHOT` carrying every
        seat — live ones as ``SPACE_MEMBER_JOINED`` entries, removals as
        ``SPACE_MEMBER_LEFT`` — each individually authority-signed exactly
        like live roster gossip, so the receiver verifies each against the
        space key and merges it through the same version-guarded CRDT
        (``apply_member_event``). Nothing is re-versioned: a remote seat
        ships the version the host's mirror holds (kept equal to the last
        gossip for it, see :meth:`_emit_member_roster_gossip`), a local
        member — which has no per-row version — the current
        ``roster_sequence``, which is at least every version ever issued. A
        receiver therefore gains what it lacks and drops the rest as
        duplicates, never regressing.

        Why it exists: the §24.11 authorship rule binds every content author
        to the receiver's roster mirror, and that mirror is only as good as
        the gossip that reached it — a joiner's invitation snapshot goes
        stale, a mesh-only or offline household misses gossip, an upgraded
        household may never have received it. Sent on seat, on a peer's
        first v_32 advertisement and in reply to a member's sync BEGIN whose
        roster digest (or, from an older household, ``roster_echo``) shows
        its mirror is wrong (:meth:`on_sync_begin_roster`). v_32+ only; best
        effort. Returns whether a snapshot was sent.

        ``known_version``: the household applied a full snapshot complete up
        to it (an older household's ``roster_echo``), so removals at or
        below it are left out.

        ``charge``: asked with the roster version the snapshot will carry,
        once every cheap check passed, right before it is built (the
        repair's budget); false → nothing is built or sent. A failure while
        building is a WARNING and returns false.

        ``all_tombstones``: carry every tombstone, not only those of the
        last :data:`ROSTER_TOMBSTONE_WINDOW_S`.

        ``credentials_only``: no roster entry — only the household's own
        credentials (writer cert, writer group key, channel grant), which a
        receiver applies from a host snapshot with no entries. Nothing goes
        when it has none.
        """
        if self._federation is None:
            return False
        space = await self._spaces.get(space_id)
        own = self._own_instance_id
        if space is None or not own or space.owner_instance_id != own:
            return False
        # ``space_member_supports``: a mesh-only member household (no
        # ``remote_instances`` row) is judged by the version it claimed over
        # the mesh, so it gets the snapshot — and the credentials in it —
        # like a paired member; an unknown one still gets nothing.
        if to_instance_id == own or not await self._federation.space_member_supports(
            to_instance_id,
            min_version=FederationCapability.MIN_FOR_ROSTER_SNAPSHOT,
        ):
            return False
        try:
            seed = await self.ensure_space_seed(space.id)
        except Exception:
            log.exception("roster-snapshot: ensure_space_seed failed for %s", space.id)
            return False
        if seed is None:
            return False
        current = int(space.roster_sequence)
        if charge is not None and not charge(current):
            return False
        try:
            payloads = await self._build_roster_snapshot(
                space,
                seed=seed,
                to_instance_id=to_instance_id,
                known_version=known_version,
                current=current,
                all_tombstones=all_tombstones,
                credentials_only=credentials_only,
            )
        except Exception:
            log.warning(
                "roster-snapshot: building it for %s in %s failed — nothing sent",
                to_instance_id,
                space.id,
                exc_info=True,
            )
            return False
        if payloads is None:
            return False
        # Supersede the whole older snapshot still queued for this household
        # (every part — the new one may have fewer). A credentials-only one
        # carries no roster: it leaves a queued roster snapshot alone (and
        # has its own outbox slot, ``supersede_key``).
        if not credentials_only:
            try:
                await self._federation.drop_queued_with_key_prefix(
                    to_instance_id, roster_snapshot_key_prefix(space.id)
                )
            except Exception:
                log.exception(
                    "roster-snapshot: dropping queued parts for %s failed", space.id
                )
        ok = True
        for payload in payloads:
            try:
                result = await self._federation.send_with_mesh_fallback(
                    to_instance_id=to_instance_id,
                    event_type=FederationEventType.SPACE_ROSTER_SNAPSHOT,
                    payload=payload,
                    space_id=space.id,
                )
            except Exception:
                log.exception(
                    "roster-snapshot: send to %s failed for %s",
                    to_instance_id,
                    space.id,
                )
                return False
            ok = ok and bool(getattr(result, "ok", True))
        return ok

    async def _build_roster_snapshot(
        self,
        space: Space,
        *,
        seed: bytes,
        to_instance_id: str,
        known_version: int | None,
        current: int,
        all_tombstones: bool,
        credentials_only: bool = False,
    ) -> list[dict] | None:
        """The ``SPACE_ROSTER_SNAPSHOT`` payloads for :meth:`send_roster_snapshot`
        (``None``: nothing to send)."""
        assert self._federation is not None
        # v_49 — the recipient's OWN writer cert for the current epoch (and
        # nobody else's): the snapshot goes to this one household, encrypted
        # to it.
        writer_cert: dict | None = None
        if self._writer_certs is not None:
            try:
                writer_cert = await self._writer_certs.cert_for_peer(
                    space.id, to_instance_id
                )
            except Exception:
                log.exception(
                    "roster-snapshot: writer cert for %s failed in %s",
                    to_instance_id,
                    space.id,
                )
        entries = (
            []
            if credentials_only
            else await self.roster_snapshot_entries(
                space,
                seed=seed,
                to_instance_id=to_instance_id,
                known_version=known_version,
                all_tombstones=all_tombstones,
            )
        )
        # Never empty for a space we host: its owner is always a local seat
        # here, and live seats always ship (``known_version`` drops only
        # removals). Part 0 carries the extras below (writer cert / key,
        # channel grant) — a refusal-only household would otherwise never
        # get them, so an empty roster is a bug worth seeing, not a no-op.
        if not entries and not credentials_only:
            log.warning(
                "roster-snapshot: no entries for %s in hosted space %s — "
                "its credentials did not go out",
                to_instance_id,
                space.id,
            )
            return None
        # Sent with the roster, to this one household: its own credentials.
        extras: dict = {}
        if self._writer_certs is not None:
            if writer_cert is not None:
                extras["writer_cert"] = writer_cert
            # v_51 — the recipient's private-space channel grant (readers
            # too, so not nested under the cert).
            grant = await self._writer_certs.channel_grant_for_peer(
                space.id, to_instance_id
            )
            if grant is not None:
                extras["gfs_channel"] = grant
        if credentials_only and not extras:
            return None
        return roster_snapshot_parts(
            space.id,
            entries,
            # The version this snapshot is complete up to — the member echoes
            # it back on its next BEGIN once it applied every part.
            roster_version=current,
            # v_44 — the owner's cert for the current authority key, so a
            # household that missed the rotation bundle re-pins before
            # verifying these (new-key-signed) entries.
            authority_cert=owner_authority_cert_via(self._federation, space),
            extras=extras,
        )

    async def roster_snapshot_entries(
        self,
        space: Space,
        *,
        seed: bytes,
        to_instance_id: str,
        known_version: int | None = None,
        all_tombstones: bool = False,
    ) -> list[dict]:
        """Every seat of a space we host, authority-signed with ``seed``, as
        ``SPACE_ROSTER_SNAPSHOT`` entries for household ``to_instance_id``.

        ``known_version``: the household applied a full snapshot complete up
        to that roster version, so removals at or below it are left out.
        Every live seat always ships: a seat's version is not a host-counter
        invariant (one applied from a delegated admin's gossip keeps that
        admin's version; a host restored from backup reuses versions).

        Shared by :meth:`send_roster_snapshot` and the v_44 rotation bundle
        (which signs with the NEW key). The receiver's own seats are left out
        — they live in its ``space_members`` — and Follower seats are left
        out for a household below v_30, which cannot store them.
        """
        own = self._own_instance_id or ""
        seats: list[tuple[str, str, str | None, str | None, str, int, bool]] = []
        local = await self._spaces.list_members(space.id)
        names = {
            u.user_id: u.display_name
            for u in await self._users.list_by_ids({m.user_id for m in local})
        }
        current = (await self._spaces.get(space.id) or space).roster_sequence
        for m in local:
            seats.append(
                (
                    m.user_id,
                    own,
                    names.get(m.user_id),
                    None,
                    # The owner ships as ``owner`` so a member household can
                    # record its seat (migration 0070); every receiver of a
                    # snapshot (v_32+) mirrors an unknown/owner role as
                    # ``member``, so nothing else changes for it.
                    SpaceRole.OWNER.value
                    if m.role == SpaceRole.OWNER
                    else mirrorable_remote_role(m.role),
                    int(current),
                    False,
                )
            )
        recent: set[tuple[str, str]] = set()
        horizon = datetime.now(UTC) - timedelta(seconds=ROSTER_TOMBSTONE_WINDOW_S)
        if self._remote_members is not None:
            for r in await self._remote_members.list_for_space_including_tombstones(
                space.id
            ):
                if r.tombstoned and _removed_since(r.removed_at, horizon):
                    recent.add((r.instance_id, r.user_id))
                seats.append(
                    (
                        r.user_id,
                        r.instance_id,
                        r.display_name,
                        r.user_pk,
                        r.role,
                        r.member_version,
                        r.tombstoned,
                    )
                )
        subscriber_ok = self._federation is not None and (
            await self._federation.space_member_supports(
                to_instance_id,
                min_version=FederationCapability.MIN_FOR_REMOTE_SUBSCRIBER_ROLE,
            )
        )
        unsigned: list[tuple[str, dict]] = []
        for user_id, inst, display_name, user_pk, role, version, gone in seats:
            if inst == to_instance_id:
                # The receiver's own members live in its ``space_members``.
                continue
            if gone and known_version is not None and version <= known_version:
                # It holds this removal already (see ``known_version``).
                continue
            if gone and not all_tombstones and (inst, user_id) not in recent:
                # Older than :data:`ROSTER_TOMBSTONE_WINDOW_S`: not carried.
                continue
            if role == SpaceRole.SUBSCRIBER.value and not subscriber_ok:
                continue
            entry_type = (
                FederationEventType.SPACE_MEMBER_LEFT
                if gone
                else FederationEventType.SPACE_MEMBER_JOINED
            )
            payload: dict = {
                "space_id": space.id,
                "user_id": user_id,
                "instance_id": inst,
                "display_name": display_name,
                "user_pk": user_pk,
                "role": role,
                "member_version": version,
                "roster_version": version,
            }
            unsigned.append((entry_type.value, payload))
        if not unsigned:
            return []
        # One signature per seat, per household, every tick — CPU work, so
        # it runs off the event loop.
        return await asyncio.to_thread(
            self._sign_roster_entries_sync, space.id, seed, unsigned
        )

    @staticmethod
    def _sign_roster_entries_sync(
        space_id: str,
        seed: bytes,
        unsigned: list[tuple[str, dict]],
    ) -> list[dict]:
        """Sync body of :meth:`send_roster_snapshot`'s batch signing
        (worker thread): authority-sign each entry exactly like live
        roster gossip."""
        entries: list[dict] = []
        for event_type, payload in unsigned:
            signed = dict(payload)
            signed.update(
                sign_authority_event(
                    event_type=event_type,
                    space_id=space_id,
                    payload=strip_authority_sig_fields(payload),
                    space_seed=seed,
                )
            )
            entries.append({"event_type": event_type, "payload": signed})
        return entries

    async def on_sync_begin_roster(self, event: FederationEvent) -> None:
        """Host side: repair a member household's roster mirror in reply to
        its ``SPACE_SYNC_BEGIN`` — only for a BEGIN the sync admission let
        in (wired through ``FederationService.attach_sync_begin_admitted``,
        so the S-6 limit applies). ONE rule for every member household,
        however it is reached (paired, mesh, or seated from an invite link
        over the GFS relay); the host never sends one on its own timer.

        The member is right when its ``roster_digest`` equals ours for it
        (:meth:`roster_digest_of`) and it holds the writer-cert epoch we
        would send — then nothing. Otherwise it gets a repair snapshot
        (:meth:`send_roster_snapshot`: our live seats and our recent
        tombstones, merged entry by entry, strictly newer wins), unless one
        went to it within its cooldown
        (:meth:`_repair_roster`). A BEGIN without a digest from a household
        at :data:`FederationCapability.MIN_FOR_ROSTER_DIGEST` asks nothing;
        an older (released v_80) household's ``roster_echo`` stands in for
        the digest — right when it echoes our current roster version and
        cert epoch. An unknown suite or a malformed digest is refused
        (logged at most hourly), never a guess.
        """
        p = event.payload if isinstance(event.payload, dict) else {}
        space_id = str(event.space_id or p.get("space_id") or "")
        sender = event.from_instance
        own = self._own_instance_id
        if not space_id or not sender or not own or sender == own:
            return
        space = await self._spaces.get(space_id)
        if space is None or space.owner_instance_id != own:
            self._forget_roster_space(space_id)
            return
        members = set(await self._spaces.list_member_instances(space_id))
        # The repair memory follows the roster: a household that left this
        # space is forgotten on the space's next BEGIN.
        for book in (
            self._roster_repairs.get(space_id, {}),
            self._roster_refused.get(space_id, {}),
        ):
            for inst in [i for i in book if i not in members]:
                del book[inst]
        if sender not in members:
            return
        try:
            digest = parse_roster_digest(p.get("roster_digest"))
        except UnsupportedRosterDigestSuite as exc:
            # Receivers reject an unknown suite — never a fallback.
            self._refuse_roster_digest(space_id, sender, f"unknown suite {exc}")
            return
        if digest is None and "roster_digest" in p:
            self._refuse_roster_digest(space_id, sender, "malformed")
            return
        host_epoch = await self._cert_epoch_for(space_id, sender)
        current = int(space.roster_sequence)
        if digest is not None:
            if digest.digest != await self.roster_digest_of(space, sender):
                await self._repair_roster(
                    space, sender, right=False, took=False, known_version=None
                )
                return
            # The roster is right: at most the household's cert is behind
            # ours — its credentials go alone (no roster entry).
            wants = host_epoch is not None and digest.cert_epoch != host_epoch
            await self._repair_roster(
                space,
                sender,
                right=not wants,
                took=not wants,
                known_version=None,
                credentials_only=True,
            )
            return
        if (
            self._federation is not None
            and await self._federation.space_member_supports(
                sender, min_version=FederationCapability.MIN_FOR_ROSTER_DIGEST
            )
        ):
            return  # a current household's BEGIN without a digest asks nothing
        echo = p.get("roster_echo")
        version: int | None = None
        echo_epoch: int | None = None
        if echo is not None:
            raw = echo.get("roster_version") if isinstance(echo, dict) else None
            echo_epoch = echo.get("cert_epoch") if isinstance(echo, dict) else None
            if (
                not isinstance(raw, int)
                or isinstance(raw, bool)
                or raw < 0
                or (echo_epoch is not None and not isinstance(echo_epoch, int))
            ):
                self._refuse_roster_digest(space_id, sender, "malformed echo")
                return
            version = raw
        rec = self._roster_repairs.get(space_id, {}).get(sender)
        await self._repair_roster(
            space,
            sender,
            # It applied this very roster and holds the cert we would send.
            right=version == current
            and (host_epoch is None or host_epoch == echo_epoch),
            # An echo at or past the version we sent: it took our snapshot.
            took=version is not None
            and rec is not None
            and rec.sent_version is not None
            and version >= rec.sent_version,
            # Removals at or below the echoed version were in the snapshot
            # it applied (an echo ABOVE ours: send it all).
            known_version=version
            if version is not None and version <= current
            else None,
        )

    def _refuse_roster_digest(self, space_id: str, sender: str, why: str) -> None:
        """Log a refused digest — at most once per (space, household) per
        :data:`ROSTER_REFUSAL_LOG_S`, with the sender's text cut short."""
        now = _monotonic()
        book = self._roster_refused.setdefault(space_id, {})
        last = book.get(sender)
        if last is not None and now - last < ROSTER_REFUSAL_LOG_S:
            return
        book[sender] = now
        log.warning(
            "roster digest from %s for %s refused (%s) — no repair",
            sender,
            space_id,
            repr(why)[:80],
        )

    async def _repair_roster(
        self,
        space: Space,
        sender: str,
        *,
        right: bool,
        took: bool,
        known_version: int | None,
        credentials_only: bool = False,
    ) -> None:
        """The one rule. Right → nothing. Wrong → a repair snapshot, unless
        one went to *sender* within its cooldown: 30 min after a snapshot
        that went out, doubling (to a day) on every consecutive mismatch
        answered with a sent snapshot; *took* (the digest matched, or a v_80
        echo reached the version sent) starts it over. Charged against the
        per-space and global budgets only once the snapshot is about to be
        built; a household they hold back is not recorded. A snapshot built
        but not sent waits :data:`ROSTER_REPAIR_RETRY_S`."""
        book = self._roster_repairs.setdefault(space.id, {})
        rec = book.get(sender)
        if took and rec is not None:
            rec.consecutive = False
            if rec.sent_at is not None:
                # Healed: the next miss waits the base cooldown at most.
                rec.until = min(rec.until, rec.sent_at + ROSTER_REPAIR_COOLDOWN_S)
        if right:
            return
        now = _monotonic()
        if rec is not None and now < rec.until:
            return
        key = (space.id, sender)
        if key in self._roster_inflight:
            return
        cooldown = (
            min(rec.cooldown * 2, ROSTER_REPAIR_COOLDOWN_MAX_S)
            if rec is not None and rec.consecutive
            else ROSTER_REPAIR_COOLDOWN_S
        )
        charged = False
        carried: int | None = None
        # A repair that follows one which did not heal carries every
        # tombstone (a member offline past the window).
        consecutive = rec is not None and rec.consecutive

        def _charge(version: int) -> bool:
            nonlocal charged, carried
            space_key = f"roster-repair:{space.id}"
            if not (
                self._roster_budget.has_room(
                    "roster-repair", limit=ROSTER_REPAIR_PER_MINUTE, window_s=60
                )
                and self._roster_budget.has_room(
                    space_key, limit=ROSTER_REPAIR_PER_SPACE_PER_MINUTE, window_s=60
                )
            ):
                log.info(
                    "roster repair for %s in %s deferred — the per-minute "
                    "budget is spent; its next BEGIN asks again",
                    sender,
                    space.id,
                )
                return False
            self._roster_budget.is_allowed(
                "roster-repair", limit=ROSTER_REPAIR_PER_MINUTE, window_s=60
            )
            self._roster_budget.is_allowed(
                space_key, limit=ROSTER_REPAIR_PER_SPACE_PER_MINUTE, window_s=60
            )
            charged = True
            carried = version
            return True

        self._roster_inflight.add(key)

        async def _send() -> None:
            try:
                sent = await self.send_roster_snapshot(
                    space.id,
                    to_instance_id=sender,
                    known_version=known_version,
                    charge=_charge,
                    all_tombstones=consecutive,
                    credentials_only=credentials_only,
                )
            finally:
                self._roster_inflight.discard(key)
            done = _monotonic()
            book = self._roster_repairs.setdefault(space.id, {})
            if sent:
                book[sender] = _RosterRepair(
                    until=done + cooldown,
                    sent_at=done,
                    cooldown=cooldown,
                    sent_version=carried,
                    consecutive=True,
                )
            elif charged:
                prior = book.get(sender)
                book[sender] = _RosterRepair(
                    until=done + ROSTER_REPAIR_RETRY_S,
                    sent_at=prior.sent_at if prior else None,
                    cooldown=prior.cooldown if prior else ROSTER_REPAIR_COOLDOWN_S,
                    sent_version=prior.sent_version if prior else None,
                    consecutive=prior.consecutive if prior else False,
                )

        task = asyncio.create_task(_send(), name=f"roster-repair-{space.id}-{sender}")
        self._roster_tasks.add(task)
        task.add_done_callback(self._roster_tasks.discard)

    def _forget_roster_space(self, space_id: str) -> None:
        """Drop the host-side repair memory of a space we no longer host."""
        self._roster_repairs.pop(space_id, None)
        self._roster_refused.pop(space_id, None)
        self._roster_seats_cache.pop(space_id, None)

    async def _cert_epoch_for(self, space_id: str, instance_id: str) -> int | None:
        """The writer-cert epoch a snapshot to *instance_id* would carry —
        read without signing one."""
        if self._writer_certs is None:
            return None
        try:
            return await self._writer_certs.cert_epoch_for_peer(space_id, instance_id)
        except Exception:
            log.exception("roster repair: writer-cert epoch for %s failed", instance_id)
            return None

    async def _roster_seats_of(self, space: Space) -> tuple[RosterSeat, ...]:
        """*space*'s live seats as hashed, our own members as the ``(us,
        user, role)`` seats a snapshot ships them as — cached per
        ``roster_sequence`` for :data:`ROSTER_SEATS_CACHE_S`."""
        now = _monotonic()
        sequence = int(space.roster_sequence)
        cached = self._roster_seats_cache.get(space.id)
        if (
            cached is not None
            and cached[0] == sequence
            and now - cached[1] < ROSTER_SEATS_CACHE_S
        ):
            return cached[2]
        own = self._own_instance_id or ""
        raw: list[tuple[str, str, str]] = [
            (own, m.user_id, str(getattr(m.role, "value", m.role)))
            for m in await self._spaces.list_members(space.id)
        ]
        if self._remote_members is not None:
            raw.extend(
                (r.instance_id, r.user_id, r.role)
                for r in await self._remote_members.list_for_space(space.id)
            )
        seats = roster_seats(raw)
        self._roster_seats_cache[space.id] = (sequence, now, seats)
        return seats

    async def roster_digest_of(self, space: Space, instance_id: str) -> str:
        """Our digest of *space*'s roster as member household *instance_id*
        mirrors it: every live seat outside that household."""
        return digest_of_roster_seats(
            await self._roster_seats_of(space), exclude_instance=instance_id
        )

    async def wait_roster_repairs(self) -> None:
        """Wait for repair snapshots still being sent (tests, shutdown)."""
        await wait_tasks_done(lambda: self._roster_tasks)

    def note_roster_snapshot_applied(
        self, space_id: str, host_instance_id: str, roster_version: int
    ) -> None:
        """Member side: we applied ``host_instance_id``'s full snapshot of
        ``space_id``, complete up to ``roster_version``."""
        self._roster_applied[space_id] = (host_instance_id, int(roster_version))

    async def roster_echo_for(self, space_id: str, to_instance_id: str) -> dict | None:
        """Member side: the ``roster_echo`` our ``SPACE_SYNC_BEGIN`` to
        ``to_instance_id`` carries — only to the host whose snapshot we
        applied — or ``None`` (then the host keeps sending it)."""
        applied = self._roster_applied.get(space_id)
        if applied is None or applied[0] != to_instance_id:
            return None
        cert_epoch: int | None = None
        if self._writer_certs is not None:
            try:
                wire = await self._writer_certs.current_own_cert_wire(space_id)
            except Exception:
                log.exception("roster echo: own writer cert for %s failed", space_id)
                wire = None
            epoch = wire.get("epoch") if isinstance(wire, dict) else None
            cert_epoch = epoch if isinstance(epoch, int) else None
        return {"roster_version": applied[1], "cert_epoch": cert_epoch}

    async def roster_digest_for(
        self, space_id: str, to_instance_id: str
    ) -> dict | None:
        """Member side: the ``roster_digest`` our ``SPACE_SYNC_BEGIN`` to
        ``to_instance_id`` carries — only to the space's host (the owner),
        never for a space we host — or ``None``. The digest of every live
        seat we mirror outside our own household
        (:mod:`~socialhome.domain.space_roster_digest`) and the writer-cert
        epoch we hold; the host answers with a repair snapshot only
        when its own digest for us differs."""
        own = self._own_instance_id
        if not own or self._remote_members is None:
            return None
        space = await self._spaces.get(space_id)
        if (
            space is None
            or space.owner_instance_id in (own, None, "")
            or (space.owner_instance_id != to_instance_id)
        ):
            return None
        seats = [
            (r.instance_id, r.user_id, r.role)
            for r in await self._remote_members.list_for_space(space_id)
            if r.instance_id != own
        ]
        cert_epoch: int | None = None
        if self._writer_certs is not None:
            try:
                wire = await self._writer_certs.current_own_cert_wire(space_id)
            except Exception:
                log.exception("roster digest: own writer cert for %s failed", space_id)
                wire = None
            epoch = wire.get("epoch") if isinstance(wire, dict) else None
            cert_epoch = epoch if isinstance(epoch, int) else None
        return roster_digest_wire(roster_digest(seats), cert_epoch)

    async def on_peer_proto_version_raised(self, event: PeerProtoVersionRaised) -> None:
        """A member household just upgraded past the roster-snapshot line:
        send it the roster of every space we host that it belongs to, so a
        mirror that never received the gossip heals right away."""

        def _crossed(line: int) -> bool:
            return event.old_version < line <= event.new_version

        # v_32 — the first snapshot it can take. v_49 — the snapshot now
        # carries its writer cert, which it could not hold before. v_90 — and
        # its writer group key (so it publishes over the GFS without waiting
        # for the next rotation).
        if not (
            _crossed(FederationCapability.MIN_FOR_ROSTER_SNAPSHOT)
            or _crossed(FederationCapability.MIN_FOR_MEMBER_GFS_PUBLISH)
            or _crossed(FederationCapability.MIN_FOR_ANON_MEMBER_PUBLISH_ONLY)
        ):
            return
        own = self._own_instance_id
        if not own:
            return
        for space in await self._spaces.list_all():
            if space.owner_instance_id != own:
                continue
            if event.instance_id in await self._spaces.list_member_instances(space.id):
                await self.send_roster_snapshot(
                    space.id, to_instance_id=event.instance_id
                )

    async def _emit_member_roster_gossip(
        self,
        space: Space,
        *,
        user_id: str,
        instance_id: str,
        display_name: str | None,
        user_pk: str | None,
        role: str,
        tombstoned: bool,
    ) -> None:
        """Broadcast an authority-signed roster event to every member household.

        Peer-replicates one roster mutation (v_23) so EVERY member household
        converges its local view, not just the host. A seat / role-change ships
        :data:`FederationEventType.SPACE_MEMBER_JOINED` (the join doubles as the
        role upsert); a removal / kick / ban ships
        :data:`FederationEventType.SPACE_MEMBER_LEFT`.

        Trust model — **authority-signed, not sender-gated.** The payload is
        signed with the space's Ed25519 seed (:func:`sign_authority_event`);
        any receiver trusts it by verifying against
        ``spaces.identity_public_key`` regardless of which household relayed it.
        Only a seed-holder (this phase: the owner host) can sign — if we don't
        hold the seed (non-owned / pre-upgrade non-owner space) we SKIP signing
        + gossip gracefully and fall back to today's host-only behaviour.

        Versioning — ``member_version`` and ``roster_version`` are both sourced
        from the space's dedicated atomic ``roster_sequence`` (bumped once
        here), DECOUPLED from ``config_sequence``. A roster mutation advances
        only the roster counter; a real config edit advances only the config
        counter. This stops a ``set_role`` / ``ban`` from bumping the
        config-LWW version, which used to leave a member household's stub
        ``config_sequence`` lagging the host's so a delegated admin's offline
        config edit collided with the owner at the SAME sequence. The
        receiver's version-guarded CRDT merge (``apply_member_event``) uses
        ``member_version`` to converge regardless of delivery order; a
        replayed/stale event is dropped. ``roster_sequence`` is backfilled from
        ``config_sequence`` once on migration 0036 so it stays strictly above
        every prior ``member_version`` (which was sourced from the old shared
        counter).

        Delivery — fan-out via :meth:`FederationService.broadcast_to_space_members`
        which targets ``space_instances`` (member households only — the
        non-member-relay rule holds; NEVER ``broadcast_to_all``), gated per
        recipient on :data:`FederationCapability.MIN_FOR_SPACE_ROSTER_GOSSIP`
        so a sub-v_23 household is skipped silently (it keeps learning the
        roster via the snapshot / §25.6 sync path). Failures are logged and
        swallowed — a missed gossip never breaks the triggering write; the next
        sync reconciles.
        """
        if self._federation is None:
            return
        # Only a seed-holder can sign. ensure_space_seed returns None for a
        # space this household doesn't own (and can't recover a seed for) —
        # skip gossip rather than crash.
        try:
            seed = await self.ensure_space_seed(space.id)
        except Exception:
            log.exception("roster-gossip: ensure_space_seed failed for %s", space.id)
            return
        if seed is None:
            # A delegation-ON space whose host ISN'T us but for which we hold
            # no seed is an anomaly — Phase-1 SPACE_ADMIN_KEY_SHARE should have
            # delivered it, so a delegated admin can't sign roster gossip and
            # offline-of-owner convergence silently regresses. Surface it at
            # WARNING so it's diagnosable; still skip gracefully (don't crash).
            is_owner_host = (
                self._own_instance_id is not None
                and space.owner_instance_id == self._own_instance_id
            )
            if space.features.delegated_admin_authority and not is_owner_host:
                log.warning(
                    "roster-gossip: no signing seed for delegated-admin space "
                    "%s — Phase-1 key share missing; skipping authority gossip "
                    "(roster won't converge offline-of-owner)",
                    space.id,
                )
            return
        try:
            version = await self._spaces.increment_roster_sequence(space.id)
        except Exception:
            log.exception("roster-gossip: roster_sequence bump failed for %s", space.id)
            return
        # Keep our own mirror at the version we are about to announce. The
        # seat was already written (``add`` / ``set_role`` / ``remove``), but
        # those never set the gossip version, so our mirror would lag every
        # member's — and a roster snapshot built from it would then ship an
        # older version that receivers drop as stale (a demotion or kick
        # between a joiner's invitation and its accept would never reach
        # the joiner).
        # v_41 — a removal must reach EVERY roster-gossip household, so a
        # moderator's LEFT is signed as ``member`` (storable on any v_23+
        # receiver; a tombstone's role grants nothing) instead of being
        # floored at v_30 like a moderator JOINED below. Otherwise a v_23–
        # v_29 household would keep the removed moderator's seat forever.
        if tombstoned and str(role) == SpaceRole.MODERATOR.value:
            role = SpaceRole.MEMBER.value
        if (
            self._remote_members is not None
            and instance_id
            and instance_id != self._own_instance_id
        ):
            try:
                await self._remote_members.apply_member_event(
                    space_id=space.id,
                    user_id=user_id,
                    instance_id=instance_id,
                    display_name=display_name,
                    user_pk=user_pk,
                    role=mirrorable_remote_role(role),
                    member_version=version,
                    tombstoned=tombstoned,
                )
            except Exception:
                log.exception(
                    "roster-gossip: local mirror version update failed for %s",
                    space.id,
                )
        event_type, payload = signed_roster_event(
            space.id,
            user_id=user_id,
            instance_id=instance_id,
            display_name=display_name,
            user_pk=user_pk,
            role=role,
            member_version=version,
            tombstoned=tombstoned,
            seed=seed,
        )
        # v_30 — a ``subscriber`` role is not storable below v_30: the
        # receiver's ``space_remote_members.role`` CHECK rejects it (migration
        # 0054 widened it) and ``apply_member_event`` then raises out of the
        # whole handler, losing the mutation — tombstone included, unhealable
        # because the version guard drops the retry at the same
        # ``member_version``. So a follower's roster event is simply not sent
        # to a sub-v_30 household: it keeps the pre-v_30 view (no follower in
        # its mirror) instead of losing the event that carried one.
        #
        # v_41 — a ``moderator`` role rides the same floor: every v_30+
        # receiver coerces an unknown role DOWN to ``member``
        # (``mirrorable_remote_role`` shipped in v_30), which is the safe
        # degraded view, while a sub-v_30 receiver's CHECK would reject it
        # exactly like a subscriber. The payload is authority-signed, so it
        # cannot be rewritten per peer.
        # (Only a JOINED carries ``moderator`` — a LEFT was rewritten to
        # ``member`` above.)
        min_version = FederationCapability.MIN_FOR_SPACE_ROSTER_GOSSIP
        if str(role) in (SpaceRole.SUBSCRIBER.value, SpaceRole.MODERATOR.value):
            min_version = FederationCapability.MIN_FOR_REMOTE_SUBSCRIBER_ROLE
        try:
            await self._federation.broadcast_to_space_members(
                space.id,
                event_type,
                payload,
                min_proto_version=min_version,
            )
        except Exception:
            log.exception(
                "roster-gossip: %s broadcast failed for %s",
                event_type.value,
                space.id,
            )

    async def archive_space(self, space_id: str, *, actor_username: str) -> None:
        """Archive a space (owner / admin) — a soft, reversible removal.

        The space stays readable but becomes **read-only** and drops out
        of active space lists; nothing is deleted. The read-only state
        federates to member households over the existing
        ``SPACE_CONFIG_CHANGED`` + ``space_meta`` path (``archived`` is a
        space_meta field), so members apply it on their stub via
        :func:`stub_space_from_metadata`. Reverse with
        :meth:`unarchive_space`.
        """
        space = await self._require_space(space_id)
        await self._require_admin_or_owner(space, actor_username)
        if await self._forward_admin_action_if_remote(
            space, actor_username, "archive", {}
        ):
            return
        await self._apply_archive(space_id, True, SpaceConfigEventType.ARCHIVED)

    async def unarchive_space(self, space_id: str, *, actor_username: str) -> None:
        """Restore an archived space to read-write + active lists (owner/admin)."""
        space = await self._require_space(space_id)
        await self._require_admin_or_owner(space, actor_username)
        if space.archived_reason:
            # A space terminated on its host (``dissolved``/``removed``) is a
            # read-only archive — it can't be revived from a member's side.
            raise SpacePermissionError(
                "This space ended on its host — it can't be unarchived."
            )
        if await self._forward_admin_action_if_remote(
            space, actor_username, "unarchive", {}
        ):
            return
        await self._apply_archive(space_id, False, SpaceConfigEventType.UNARCHIVED)

    async def _apply_archive(
        self,
        space_id: str,
        archived: bool,
        event_type: SpaceConfigEventType,
    ) -> None:
        await self._spaces.set_archived(space_id, archived)
        sequence = await self._spaces.increment_config_sequence(space_id)
        await self._bus.publish(
            SpaceConfigChanged(
                space_id=space_id,
                event_type=event_type.value,
                payload={"archived": archived},
                sequence=sequence,
            )
        )

    async def space_version_compat(
        self, space_id: str, *, actor_username: str
    ) -> SpaceVersionCompat:
        """Per-space protocol-version compatibility of member households (#319 ¶5).

        Powers the space-admin banner that warns "these space features won't
        work until member household X upgrades." A household that has never
        advertised capabilities (``capabilities_seen_at is None``) is
        EXCLUDED — it's mid-first-handshake, not genuinely behind, so counting
        its conservative default ``proto_version`` would phantom-nag.
        """
        space = await self._require_space(space_id)
        await self._require_admin_or_owner(space, actor_username)
        if self._federation_repo is None:
            return SpaceVersionCompat(
                ours=OURS,
                min_member_proto_version=None,
                lagging_features=(),
                behind_members=(),
            )
        members = await self._federation_repo.list_instances_in_space(space_id)
        min_known: int | None = None
        behind: list[BehindMember] = []
        for m in members:
            if m.capabilities_seen_at is None:
                continue  # mid-handshake — phantom-nag guard.
            if min_known is None or m.proto_version < min_known:
                min_known = m.proto_version
            if m.proto_version < OURS:
                lacking = space_features_missing_below(m.proto_version)
                if lacking:
                    behind.append(
                        BehindMember(
                            instance_id=m.id,
                            display_name=m.effective_display_name,
                            proto_version=m.proto_version,
                            lacking_features=tuple(lacking),
                            lacking_feature_keys=tuple(
                                space_feature_keys_missing_below(m.proto_version)
                            ),
                        )
                    )
        lagging = (
            tuple(space_features_missing_below(min_known))
            if min_known is not None
            else ()
        )
        return SpaceVersionCompat(
            ours=OURS,
            min_member_proto_version=min_known,
            lagging_features=lagging,
            behind_members=tuple(behind),
            lagging_feature_keys=(
                tuple(space_feature_keys_missing_below(min_known))
                if min_known is not None
                else ()
            ),
        )

    async def config_edits_forward(self, space_id: str) -> bool:
        """Whether a config edit here is forwarded to another household's
        host rather than applied (the route tells the SPA, which then says
        the host decides instead of "saved")."""
        space = await self._require_space(space_id)
        is_remote_host = bool(space.owner_instance_id) and (
            space.owner_instance_id != self._own_instance_id
        )
        return is_remote_host and not await self._executes_locally_as_delegated_admin(
            space
        )

    async def stands_in_for_host(self, space: Space) -> bool:
        """Whether this household can act for *space*'s host while it is
        offline (a delegated admin holding the space's signing seed). The
        SPA marks a GFS of the space this household isn't connected to as
        needed, not optional, when this is true."""
        return await self._executes_locally_as_delegated_admin(space)

    async def _households_below(
        self, space_id: str, min_version: int
    ) -> list[dict[str, object]]:
        """Member households of ``space_id`` that advertised a
        ``proto_version`` below ``min_version``. One that never advertised
        (mid-first-handshake) is skipped, like :meth:`space_version_compat`."""
        if self._federation_repo is None:
            return []
        return [
            {
                "instance_id": m.id,
                "display_name": m.effective_display_name,
                "proto_version": m.proto_version,
            }
            for m in await self._federation_repo.list_instances_in_space(space_id)
            if m.capabilities_seen_at is not None and m.proto_version < min_version
        ]

    async def set_local_area(
        self,
        space_id: str,
        *,
        actor_username: str,
        lat: object,
        lon: object,
        radius_km: object,
    ) -> LocalArea | None:
        """Make a public space a local community, move its area, or (all
        three ``None``) stop it being one. Owner or admin, on the household
        hosting the space (409 ``LOCAL_AREA_UNAVAILABLE`` elsewhere).

        Setting an area needs the PUBLIC tier (422 ``LOCAL_AREA_PUBLIC_ONLY``)
        and "admins on other households can act without the owner" OFF (409
        ``LOCAL_AREA_DELEGATED``): a delegated admin's household seats people
        itself, without the host's check. The centre is truncated to 4 dp.

        Existing members stay when the area moves or shrinks: the check runs
        when a seat is granted, never as an eviction. Clearing works on any
        tier, so a pin left on a space that is no longer public can go.

        Host-local: no ``config_sequence`` bump and no ``SpaceConfigChanged``
        (member households never need it — only the host checks). The
        paired-household directory is re-sent (:class:`SpaceLocalAreaChanged`)
        so peers see the new area. Returns the stored area.
        """
        space = await self._require_space(space_id)
        await self._require_admin_or_owner(space, actor_username)
        if space.owner_instance_id != self._own_instance_id:
            raise LocalAreaUnavailableError()
        if lat is None and lon is None and radius_km is None:
            await self._spaces.set_local_area(space_id, None)
            await self._bus.publish(SpaceLocalAreaChanged(space_id=space_id))
            return None
        area = _local_area_from_input(space.space_type, lat, lon, radius_km)
        assert area is not None
        if space.features.delegated_admin_authority:
            raise LocalAreaDelegatedError()
        await self._spaces.set_local_area(space_id, area)
        await self._bus.publish(SpaceLocalAreaChanged(space_id=space_id))
        return area

    async def set_place_pin(
        self,
        space_id: str,
        *,
        actor_username: str,
        place: object,
    ) -> PlacePin | None:
        """Pin a GLOBAL space to a place (``{lat, lon}``, truncated to 4 dp)
        or, with ``None``, unpin it. Owner or admin, on the household hosting
        the space (409 ``LOCAL_AREA_UNAVAILABLE`` elsewhere); any other tier
        is a 422 ``PLACE_PIN_GLOBAL_ONLY`` (clearing works on any tier).

        The pin is the space's published listing metadata, for sorting only
        — nobody's join is checked against it. Host-local like the area (no
        ``config_sequence`` bump; member households never need it): every
        GFS that already lists the space is re-published so its directory
        shows the new pin. Returns the stored pin.
        """
        space = await self._require_space(space_id)
        await self._require_admin_or_owner(space, actor_username)
        if space.owner_instance_id != self._own_instance_id:
            raise LocalAreaUnavailableError()
        pin = _place_pin_from_input(space.space_type, place)
        await self._spaces.set_place_pin(space_id, pin)
        if self._gfs is not None and space.space_type is SpaceType.GLOBAL:
            # Fail-soft: the service logs and never raises.
            await self._gfs.republish_space(space_id)
        return pin

    async def require_local_seat(
        self, space: Space, *, seeker_user_id: str | None
    ) -> Eligibility | None:
        """The local-community check for a LOCAL user's seat
        (:func:`~socialhome.services.local_community.require_local_eligibility`),
        on this household's own home rounded to ~1 km. ``seeker_user_id`` —
        the person who started it (their daily budget is spent); ``None``
        for an admin's step (an edge home then proceeds: the admin
        decided). ``None`` back: not a local community we host."""
        if hosted_local_area(space, self._own_instance_id) is None:
            return None
        return await require_local_eligibility(
            space,
            household_instance_id=self._own_instance_id or "",
            own_instance_id=self._own_instance_id,
            join_point=await own_home_point(self._federation_repo),
            budget=self._local_area_budget,
            seeker_user_id=seeker_user_id,
        )

    async def _seat_or_review(self, space: Space, user_id: str) -> None:
        """A local person's step that would seat them without asking anyone
        (a follow, an invite accept, an invite link) in a local community
        we host. Proceeds when the home is clearly inside; near the edge it
        becomes a join request for the admins instead
        (:class:`JoinRequestSentError`, worded like any request) — as does
        asking again while a request is pending (no second check)."""
        if hosted_local_area(space, self._own_instance_id) is None:
            return
        pending = await pending_join_request_id(
            self._spaces, space.id, user_id, household_instance_id=None
        )
        if pending is not None:
            raise JoinRequestSentError(params={"request_id": pending})
        verdict = await self.require_local_seat(space, seeker_user_id=user_id)
        if verdict is Eligibility.EDGE:
            rid = await self._file_local_join_request(
                space.id, user_id, area_verdict=verdict
            )
            raise JoinRequestSentError(params={"request_id": rid})

    async def _file_local_join_request(
        self,
        space_id: str,
        user_id: str,
        *,
        message: str | None = None,
        area_verdict: Eligibility | None = None,
    ) -> str:
        """File a local user's pending join request (``area_verdict`` —
        a local community's inside / edge; the location is never kept)."""
        request_id = await self._spaces.save_join_request(
            space_id,
            user_id,
            message=message,
            area_verdict=area_verdict.value if area_verdict is not None else None,
        )
        await self._bus.publish(
            SpaceJoinRequested(
                space_id=space_id,
                user_id=user_id,
                request_id=request_id,
                message=message,
            )
        )
        return request_id

    async def update_config(
        self,
        space_id: str,
        *,
        actor_username: str,
        name: str | None = None,
        description: str | None = None,
        emoji: str | None = None,
        features: SpaceFeatures | None = None,
        join_mode: JoinMode | str | None = None,
        space_type: SpaceType | str | None = None,
        retention_days: int | None = None,
        retention_exempt_types: tuple[str, ...] | list[str] | None = None,
        about_markdown: str | None | object = _UNSET_MEMBER_PROFILE,
        bot_enabled: bool | None = None,
        category: str | None = None,
        allow_here_mention: bool | None = None,
        force: bool = False,
        gfs_ids: tuple[str, ...] = (),
    ) -> Space:
        """Owner or admin may update space metadata. Atomically bumps
        ``config_sequence`` and publishes :class:`SpaceConfigChanged`.

        Raising a feature's access level (§4.3) while a member household
        is below v_42 — which neither enforces it for its own people nor
        names the actor of its writes — raises :class:`PeersTooOldError`
        (409 ``PEERS_TOO_OLD``) naming those households, unless ``force``.

        Flipping ``space_type`` into ``global`` lists the space on the GFSs
        in *gfs_ids* (the owner's choice — none leaves it "global, not
        listed"); out of ``global`` withdraws it from the GFSs that list it
        (:meth:`on_tier_change`). A public space never touches a GFS.
        """
        space = await self._require_space(space_id)
        if _games_list_only(
            space,
            features,
            others=(
                name,
                description,
                emoji,
                join_mode,
                space_type,
                retention_days,
                retention_exempt_types,
                bot_enabled,
                category,
                allow_here_mention,
            ),
            about_markdown=about_markdown,
        ):
            # Owner decision D9 (group play, v_77): the space's games list is
            # chosen by the owner, admins AND moderators — the one setting a
            # moderator changes. Anything else in the same edit needs
            # settings authority as always.
            await self._require_content_authority(space, actor_username)
        else:
            await self._require_admin_or_owner(space, actor_username)

        if category is not None and category not in SPACE_CATEGORIES:
            raise ValueError(f"unknown category {category!r}")
        # Validate before any forward/local path so a bad value is a 422 here
        # and the host only ever receives normalised post types.
        exempt_types: tuple[str, ...] | None = (
            None
            if retention_exempt_types is None
            else normalize_retention_exempt_types(retention_exempt_types, strict=True)
        )

        # SECURITY: toggling delegated_admin_authority is OWNER-only — it is
        # the owner's policy switch that authorises (and triggers distribution
        # of) the space signing seed to admin households. A host-local admin
        # must not be able to enact it, and on a member household no local user
        # holds OWNER so this also blocks a remote admin from initiating the
        # flip (the gate runs before the cross-household forward below, so it
        # can't be laundered through the host's re-execute-as-owner path).
        if (
            features is not None
            and features.delegated_admin_authority
            != space.features.delegated_admin_authority
        ):
            await self._require_owner(space, actor_username)
            # A delegated admin's household seats people without the host's
            # local-community check (it holds no area, and joins carry their
            # location to the host only), so the two never go together.
            if features.delegated_admin_authority and local_area_of(space):
                raise LocalAreaDelegatedError()
        # SECURITY: so is turning public readability on or off.
        # ``allow_subscribers`` decides whether STRANGERS on a connection
        # server may read this space — its posts relay, its content key is
        # sealed to subscribers. A delegated remote admin holds the space seed
        # for day-to-day config while the owner is offline; exposing (or
        # withdrawing) the space's content to the public is the owner's call,
        # exactly like ``delegated_admin_authority`` above, so the same
        # owner-only gate runs before any local-or-forwarded path.
        if (
            features is not None
            and features.allow_subscribers != space.features.allow_subscribers
        ):
            await self._require_owner(space, actor_username)
        # SECURITY: and so is whether a PRIVATE space uses a connection server
        # at all (``private_gfs``): ON tells the server every member household
        # connected to it (never the space). Turning it OFF while households
        # that joined through an invite link are members would strand them —
        # they reach the host only over the server — so it is refused, naming
        # them; the owner removes them first.
        private_gfs_changed = (
            features is not None and features.private_gfs != space.features.private_gfs
        )
        if private_gfs_changed:
            await self._require_owner(space, actor_username)
            assert features is not None
            if not features.private_gfs and space.space_type is SpaceType.PRIVATE:
                stranded = await self._link_joined_households(space_id)
                if stranded:
                    raise PrivateGfsLinkMembersError(stranded)
        # §4.3 / v_42: a level an older member household cannot enforce is
        # applied only once the admin has seen which households lag — and a
        # feature newly set to ``MODERATED`` needs every member household to
        # hold and review items for the others (v_43, federated moderation).
        # Checked before any forward, so a stub asks its host for it only
        # once the admin saw the list (the host re-checks with its view).
        raised_levels = (
            restricted_access_changes(space.features, features)
            if features is not None and not force
            else ()
        )
        if raised_levels:
            needed = (
                FederationCapability.MIN_FOR_FEDERATED_MODERATION
                if any(
                    features is not None
                    and features.access_level(f) is SpaceFeatureAccess.MODERATED
                    for f in raised_levels
                )
                else FederationCapability.MIN_FOR_CONTENT_ACCESS_ENFORCEMENT
            )
            behind = await self._households_below(space_id, needed)
            if behind:
                raise PeersTooOldError(behind)

        # Delegated-admin authoritative path (v_24): when this space has
        # ``delegated_admin_authority`` ON and THIS household holds the space
        # signing seed (delivered to a remote admin via SPACE_ADMIN_KEY_SHARE,
        # or already held by the owner), a local admin can change config
        # AUTHORITATIVELY even while the owner is offline. We do NOT forward to
        # the host — we execute locally (bump config_sequence, persist) and the
        # SpaceConfigOutbound broadcast carries the space-authority signature so
        # every member household (including the offline owner on reconnect)
        # accepts it by verifying the signature, not by trusting from_instance.
        #
        # ``_require_admin_or_owner`` above already proved the actor is an
        # admin/owner; the delegated_admin_authority flip itself stayed
        # OWNER-only (gate above), so this never lets a non-owner enact the
        # delegation policy. When delegation is OFF or no seed is held, fall
        # through to today's v_15 forward-to-host behaviour.
        # After every authorization gate, before anything leaves this household: the
        # name and emoji within their caps, and the config with its texts as
        # they would be (an unsent one stays as it is) within the limit
        # every space has — a space stored before it can still be saved no
        # larger. The whole new config is checked again before it is stored.
        require_space_name_and_emoji(
            name.strip() if name is not None else None,
            (emoji or None) if emoji is not None else None,
        )
        require_config_fits(
            replace(
                space,
                name=name.strip() if name is not None else space.name,
                description=(
                    (description.strip() or None)
                    if description is not None
                    else space.description
                ),
                emoji=(emoji or None) if emoji is not None else space.emoji,
                about_markdown=(
                    ((about_markdown or "").strip() or None)  # type: ignore[attr-defined]
                    if about_markdown is not _UNSET_MEMBER_PROFILE
                    else space.about_markdown
                ),
            ),
            was=space,
        )
        is_remote_host = bool(space.owner_instance_id) and (
            space.owner_instance_id != self._own_instance_id
        )
        executes_locally = await self._executes_locally_as_delegated_admin(space)

        # Cross-household admin config edit — forward to the host (v_15+) unless
        # we are an authoritative seed-holding delegated admin (handled locally).
        if is_remote_host and not executes_locally:
            fwd: dict = {}
            if name is not None:
                fwd["name"] = name
            if description is not None:
                fwd["description"] = description
            if emoji is not None:
                fwd["emoji"] = emoji
            if features is not None:
                # Only the keys that differ from our copy. The host merges a
                # partial block onto its CURRENT features, so re-sending the
                # untouched keys would revert any host-side change our copy
                # hasn't caught up with yet.
                ours = space.features.to_wire_dict()
                changed = {
                    k: v for k, v in features.to_wire_dict().items() if ours.get(k) != v
                }
                if changed:
                    fwd["features"] = changed
                    if force:
                        # The admin chose "apply anyway" after PEERS_TOO_OLD;
                        # the host re-checks with its own (complete) view of
                        # the member households unless this rides along.
                        fwd["force"] = True
            if join_mode is not None:
                fwd["join_mode"] = _coerce_join_mode(join_mode).value
            if space_type is not None:
                fwd["space_type"] = _coerce_space_type(space_type).value
            if retention_days is not None:
                fwd["retention_days"] = retention_days
            if exempt_types is not None:
                fwd["retention_exempt_types"] = list(exempt_types)
            if about_markdown is not _UNSET_MEMBER_PROFILE:
                fwd["about_markdown"] = about_markdown
            if bot_enabled is not None:
                fwd["bot_enabled"] = bool(bot_enabled)
            if category is not None:
                fwd["category"] = category
            if allow_here_mention is not None:
                fwd["allow_here_mention"] = bool(allow_here_mention)
            if not fwd:
                return space  # nothing changed — don't ship an empty edit
            if await self._forward_admin_action_if_remote(
                space, actor_username, "update_config", fwd
            ):
                return space

        # Retention is enforced by the host alone, and the host pins its own
        # values against an inbound config snapshot (our mirror may be stale —
        # see ``keep_local_space_state``). So a seed-holding delegated admin's
        # retention change, applied to our mirror below, ALSO travels to the
        # host as a forwarded edit carrying just those fields.
        if (
            is_remote_host
            and executes_locally
            and (retention_days is not None or exempt_types is not None)
        ):
            retention_fwd: dict = {}
            if retention_days is not None:
                retention_fwd["retention_days"] = retention_days
            if exempt_types is not None:
                retention_fwd["retention_exempt_types"] = list(exempt_types)
            try:
                await self._forward_admin_action_if_remote(
                    space, actor_username, "update_config", retention_fwd
                )
            except HostUnreachableError:
                # Best-effort side-copy: this delegated admin applies the
                # edit authoritatively here (that is the whole point of
                # owner-offline config), so an unreachable host must not
                # abort it. The host learns the retention values from the
                # next forward / config it accepts.
                log.warning(
                    "update_config: retention forward to host %s for space=%s "
                    "did not reach it — applying the edit locally anyway",
                    space.owner_instance_id,
                    space.id,
                )

        # SECURITY (v_24): the publication tier (``space_type``) is owner/quorum
        # gated (v_16 ``SpaceApprovalService``) and the v_15 forward path
        # deliberately EXCLUDES it from ``_REMOTE_CONFIG_FIELDS`` so the host
        # drops a remote admin's tier change. The v_24 delegated-admin
        # local-execute path runs the full body below, so without this guard a
        # seed-holding delegated admin on a remote-owned space could flip
        # PRIVATE→PUBLIC/GLOBAL locally with ZERO quorum. Mirror the forward-path
        # exclusion: a non-owner-host caller may NOT enact a tier change — it
        # must go through the owner / multi-admin approval flow. (The owner-host
        # path and the quorum proposal flow are unchanged; this only blocks the
        # local-execute shortcut.)
        if (
            is_remote_host
            and space_type is not None
            and _coerce_space_type(space_type) is not space.space_type
        ):
            raise SpacePermissionError(
                "publication tier change requires owner / multi-admin approval",
            )

        payload: dict = {}
        new_fields: dict = {}
        was_global = space.space_type is SpaceType.GLOBAL
        will_be_global = was_global
        if name is not None:
            new = name.strip()
            if not new:
                raise ValueError("space name must not be empty")
            new_fields["name"] = new
            payload["name"] = new
        if description is not None:
            new_fields["description"] = description.strip() or None
            payload["description"] = new_fields["description"]
        if emoji is not None:
            new_fields["emoji"] = emoji or None
            payload["emoji"] = new_fields["emoji"]
        location_mode_changed = False
        directory_state_changed = False
        location_feature_just_enabled = False
        delegated_admin_just_enabled = False
        delegated_admin_just_disabled = False
        subscribers_just_disabled = False
        rotated_for_followers = False
        if features is not None:
            location_mode_changed = (
                features.location_mode != space.features.location_mode
            )
            # Track OFF→ON transition so we can nudge members after the write.
            location_feature_just_enabled = (
                not space.features.location and features.location
            )
            # Track delegated-admin OFF→ON so we can distribute the space's
            # signing seed to remote admins after the write (v_22), and
            # ON→OFF so the shared seeds are retired by rotating the
            # authority key (v_44).
            delegated_admin_just_enabled = (
                not space.features.delegated_admin_authority
                and features.delegated_admin_authority
            )
            delegated_admin_just_disabled = (
                space.features.delegated_admin_authority
                and not features.delegated_admin_authority
            )
            # Readability opt-in flipped either way — the GFS has to learn
            # (see the re-publish block below).
            directory_state_changed = (
                features.allow_subscribers != space.features.allow_subscribers
            )
            # Track ON→OFF so we can drop our local followers after the write.
            subscribers_just_disabled = (
                space.features.allow_subscribers and not features.allow_subscribers
            )
            new_fields["features"] = features
            payload["features"] = features.to_wire_dict()
        # A household space seats everyone in the home, so its join mode is
        # always ``open`` (whatever was asked); leaving the household tier
        # falls back to ``invite_only`` unless this edit names a mode.
        target_type = (
            _coerce_space_type(space_type)
            if space_type is not None
            else space.space_type
        )
        entering_household = (
            target_type is SpaceType.HOUSEHOLD
            and space.space_type is not SpaceType.HOUSEHOLD
        )
        if target_type is SpaceType.HOUSEHOLD:
            if join_mode is not None or entering_household:
                join_mode = JoinMode.OPEN
        elif space.space_type is SpaceType.HOUSEHOLD and join_mode is None:
            join_mode = JoinMode.INVITE_ONLY
        if join_mode is not None:
            jmode = _coerce_join_mode(join_mode)
            if not (target_type is SpaceType.HOUSEHOLD and jmode is space.join_mode):
                directory_state_changed = directory_state_changed or (
                    jmode is not space.join_mode
                )
                new_fields["join_mode"] = jmode
                payload["join_mode"] = jmode.value
        if space_type is not None:
            stype = _coerce_space_type(space_type)
            if (
                stype in PUBLIC_SPACE_TIERS
                and stype is not space.space_type
                and await self._owner_is_protected(space)
            ):
                # §CP.R — whoever enacts it (owner, quorum, admin).
                raise SpacePermissionError(PROTECTED_OWNER_PUBLISH_DETAIL)
            if stype is SpaceType.PUBLIC and space.space_type is not SpaceType.PUBLIC:
                count = len(await self._spaces.list_by_type(SpaceType.PUBLIC))
                if count >= MAX_PUBLIC_SPACES:
                    raise PublicSpaceLimitError(
                        f"instance already advertises {count} public spaces "
                        f"(max {MAX_PUBLIC_SPACES})",
                    )
            await self.check_tier_change(space, stype)
            new_fields["space_type"] = stype
            payload["space_type"] = stype.value
            will_be_global = stype is SpaceType.GLOBAL
            if stype is not space.space_type and (
                space.lat is not None
                or space.lon is not None
                or space.radius_km is not None
            ):
                # A public space's area and a global space's pin belong to
                # their tier; leaving it drops them (host-local state — never
                # in ``payload``).
                new_fields["lat"] = None
                new_fields["lon"] = None
                new_fields["radius_km"] = None
        if retention_days is not None:
            # Zero or negative means "no retention limit" → None
            new_fields["retention_days"] = (
                retention_days if retention_days > 0 else None
            )
            payload["retention_days"] = new_fields["retention_days"]
        if exempt_types is not None:
            new_fields["retention_exempt_types"] = exempt_types
            payload["retention_exempt_types"] = list(exempt_types)
        if about_markdown is not _UNSET_MEMBER_PROFILE:
            # Narrow the ``str | None | object`` sentinel to a ``str | None``
            # for mypy — once past the sentinel check, only real values remain.
            raw: str | None = about_markdown  # type: ignore[assignment]
            cleaned = (raw or "").strip() or None
            if cleaned and len(cleaned) > 8000:
                raise ValueError("about_markdown must be ≤ 8000 chars")
            new_fields["about_markdown"] = cleaned
            payload["about_markdown"] = cleaned
        if bot_enabled is not None:
            new_fields["bot_enabled"] = bool(bot_enabled)
            payload["bot_enabled"] = bool(bot_enabled)
        if category is not None:
            new_fields["category"] = category
            payload["category"] = category
        if allow_here_mention is not None:
            # §23.42 — whether owners/admins may page everyone with @here.
            # Federates in ``space_meta`` so every member household enforces
            # it on the posts it receives.
            new_fields["allow_here_mention"] = bool(allow_here_mention)
            payload["allow_here_mention"] = bool(allow_here_mention)

        if not new_fields:
            return space

        updated = replace(space, **new_fields)
        require_config_fits(updated, was=space)
        await self._spaces.save(updated)
        sequence = await self._spaces.increment_config_sequence(space_id)
        # v_24 LWW: record THIS household as the last-applied config author so
        # the ``(config_sequence, author)`` tie-break key matches what every
        # receiver records from the signed broadcast (SpaceConfigOutbound ships
        # ``config_author_instance = own``). Without this, a local authoritative
        # edit leaves the author NULL → fallback ``owner_instance_id``, which
        # mis-orders a concurrent same-sequence peer edit on the editing
        # household while clean members order it correctly → permanent
        # divergence. The owner host records itself here too (it is the author
        # of its own edits), consistent with what its broadcast signs.
        if self._own_instance_id:
            await self._spaces.set_config_author(space_id, self._own_instance_id)
        if "space_type" in new_fields:
            event_type = SpaceConfigEventType.PUBLIC_MODE_CHANGED.value
        elif set(payload.keys()) == {"name"}:
            event_type = SpaceConfigEventType.RENAME.value
        else:
            event_type = SpaceConfigEventType.FEATURE_CHANGED.value
        await self._bus.publish(
            SpaceConfigChanged(
                space_id=space_id,
                event_type=event_type,
                payload=payload,
                sequence=sequence,
            )
        )
        if new_fields.get("space_type") in PUBLIC_SPACE_TIERS:
            # PRIVATE/HOUSEHOLD → PUBLIC/GLOBAL: the space becomes relayable,
            # so it needs the content key the relay + subscriber-handoff paths
            # encrypt under. No-op when it already has one.
            await self._ensure_content_key(space_id)
        await self.on_tier_change(
            space_id,
            was_global=was_global,
            is_global=will_be_global,
            gfs_ids=gfs_ids,
        )
        new_type = new_fields.get("space_type")
        if (
            self._gfs is not None
            and new_type is not None
            and new_type not in PUBLIC_SPACE_TIERS
            and space.space_type is SpaceType.PUBLIC
        ):
            # A PUBLIC space hand-published to a GFS before public stopped
            # meaning "may be on a GFS" (the startup reconcile turns those
            # global): once private or household it must not stay listed.
            # (A GLOBAL space is withdrawn by ``on_tier_change`` above.)
            await self._gfs.unpublish_space_from_listed(space_id)
        if (
            directory_state_changed
            and was_global
            and will_be_global
            and self._gfs is not None
        ):
            # Both dials the GFS directory stores — ``allow_subscribers``
            # (readability — the GFS side of its legacy subscribe enforces it
            # until those routes go) and ``join_mode``
            # (how people get in, shown on the listing) — are re-published on
            # any change. One condition rather than two blocks: the action is
            # identical, and forgetting to add the next directory field to a
            # duplicated block is exactly how the GFS falls out of sync.
            # (On a GFS still running the legacy code, turning
            # ``allow_subscribers`` OFF also purges its space-keyed seats.)
            # Without this the truth would
            # not reach the GFS until the owner's next WS reconnect
            # (``heal_space_pins``). A type flip is already covered above,
            # hence the was_global/will_be_global guard. Only the GFSs that
            # already list the space are refreshed — a settings edit is never
            # how a GFS first learns a space exists. Fail-soft:
            # GfsConnectionService logs and never raises.
            await self._gfs.republish_space(space_id)
        if subscribers_just_disabled:
            # The owner just withdrew public readability, and our local
            # ``role='subscriber'`` rows are EXACTLY the readers withdrawn
            # from: nothing is relayed to them any more and no content key is
            # sealed to them, so a row left behind is a follower reading the
            # space out of the local DB forever with no way to notice. Drop
            # them (they can subscribe again if the owner turns it back on) —
            # real members are untouched, since ``unfollow_space`` refuses
            # to end anything but a subscriber seat. Only OUR people: a
            # self-leave (gossip, SPACE_INSTANCE_LEFT) is never run in the
            # name of another household's mirrored person.
            local_ids = set(await self._spaces.list_local_member_user_ids(space_id))
            for member in await self._spaces.list_members(space_id):
                if member.user_id in local_ids and member.role == SpaceRole.SUBSCRIBER:
                    await self.unfollow_space(member.user_id, space_id)
            # On the owner — the switch is owner-only (``_require_owner``
            # above), so no delegated admin gets here: every remote follower
            # seat ends too and the key rotates at once — not owed (v_96) —
            # which also locks out every follower household.
            if space.owner_instance_id == self._own_instance_id:
                await self._end_remote_follower_seats(updated)
                rotated_for_followers = True
        if location_mode_changed:
            # §23.8.6: refire latest presence so receivers see the new
            # privacy tier within seconds rather than waiting for the
            # next HA push. SpaceLocationOutbound listens.
            await self._bus.publish(
                SpaceLocationModeChanged(
                    space_id=space_id,
                    new_mode=updated.features.location_mode,
                ),
            )
        if location_feature_just_enabled:
            # Nudge members to opt in. Look up the actor's user_id so the
            # notification handler can exclude them.
            actor = await self._users.get(actor_username)
            actor_user_id = actor.user_id if actor is not None else ""
            await self._bus.publish(
                SpaceLocationFeatureEnabled(
                    space_id=space_id,
                    space_name=updated.name,
                    actor_user_id=actor_user_id,
                )
            )
        # Delegated-admin authority just flipped ON: distribute the space's
        # signing seed to every current REMOTE admin household (v_22). Only
        # the owner holds the authoritative seed, so this is a no-op on a
        # member household editing config remotely (which forwarded the edit
        # to the host above and returned before reaching here).
        if (
            delegated_admin_just_enabled
            and space.owner_instance_id == self._own_instance_id
            and self._federation is not None
            and self._remote_members is not None
        ):
            for admin_instance in await self._remote_members.list_admin_instances(
                space_id
            ):
                await self.share_admin_signing_seed(updated, instance_id=admin_instance)
        # Followers off already rotated: that rekey carries every household
        # its new credentials, so a rights change in the same edit adds no
        # second rotation.
        if (
            features is not None
            and not rotated_for_followers
            and (
                features.posts_access != space.features.posts_access
                or features.allow_subscriber_comment
                != space.features.allow_subscriber_comment
                or features.allow_subscriber_react
                != space.features.allow_subscriber_react
            )
        ):
            await self._writer_certs_after_rights_change(space, updated)
        if private_gfs_changed and space.owner_instance_id == self._own_instance_id:
            await self._after_private_gfs_change(updated)
        # Delegated-admin authority just flipped OFF on the space we host:
        # every seed ever shared is now unauthorized. Rotate the authority
        # key and re-share it with nobody (v_44).
        if (
            delegated_admin_just_disabled
            and space.owner_instance_id == self._own_instance_id
        ):
            await self._bus.publish(SpaceAdminAuthorityRevoked(space_id=space_id))
        if entering_household:
            actor = await self._users.get(actor_username)
            await self.seat_household_members(
                updated, actor_user_id=actor.user_id if actor else actor_username
            )
        return updated

    async def set_allowed_apps(
        self, space_id: str, *, actor_username: str, app_ids: object
    ) -> Space:
        """ "Games allowed here" (group play §4, v_77): replace the space's
        games list. The owner, an admin or a moderator (D9); at most
        :data:`~socialhome.domain.space.SPACE_ALLOWED_APPS_MAX` app ids
        (:class:`ValueError` otherwise). A global space has no games
        (:class:`~socialhome.domain.space_app_table.SpaceAppNotAllowedError`).
        Rides the ordinary config path: forwarded to a remote host, signed
        and sent to every member household as ``SPACE_CONFIG_CHANGED``."""
        apps = normalize_allowed_apps(app_ids, strict=True)
        space = await self._require_space(space_id)
        if space.space_type is SpaceType.GLOBAL:
            raise SpaceAppNotAllowedError()
        if apps == space.features.allowed_apps:
            await self._require_content_authority(space, actor_username)
            return space
        return await self.update_config(
            space_id,
            actor_username=actor_username,
            features=replace(space.features, allowed_apps=apps),
        )

    async def enable_private_gfs_for_legacy_link(
        self, space_id: str, *, gfs_id: str | None = None
    ) -> bool:
        """A grandfathered (``gfs_legacy``, pre-migration-0079) invite link
        just seated a household through the connection-server relay into a
        PRIVATE space we host whose ``private_gfs`` is OFF: turn the option
        ON through the owner's own config path — exactly what the owner
        clicking it does (config federation, channel, grants). Owner
        decision 2026-10-04: the first such join opts the space in. Called
        only by the redeem coordinator after the relay redeem committed.
        ``gfs_id`` — the connection the link was parked on: the channel's
        first server (never "every server"; without it the usual turn-on
        default applies). ``True`` when it switched."""
        space = await self._spaces.get(space_id)
        if (
            space is None
            or space.space_type is not SpaceType.PRIVATE
            or space.features.private_gfs
            or space.owner_instance_id != self._own_instance_id
        ):
            return False
        log.info(
            "private gfs: space %s turned on — a household joined through a "
            "grandfathered invite link",
            space_id,
        )
        await self.update_config(
            space_id,
            actor_username=space.owner_username,
            features=replace(space.features, private_gfs=True),
        )
        if gfs_id and self._gfs_selection is not None:
            # The turn-on default found no single server: the link's own
            # GFS — the one this household just came through — is the pick.
            try:
                if (
                    await self._gfs_selection.default_channels(space_id, prefer=gfs_id)
                    and self._member_gfs is not None
                ):
                    await self._member_gfs.enable_channel(space_id)
            except Exception:
                log.exception("private gfs: the link's GFS as channel server failed")
        return True

    async def check_tier_change(self, space: Space, stype: SpaceType) -> None:
        """v_97 — a GLOBAL space may not become public (or a household
        space) while households reach it only through a GFS: those tiers
        have no GFS path. Raises :class:`GlobalGfsMembersError` naming them
        — when the tier change is proposed, and again when it is enacted."""
        if space.space_type is SpaceType.GLOBAL and stype in (
            SpaceType.PUBLIC,
            SpaceType.HOUSEHOLD,
        ):
            stranded = await self._link_joined_households(space.id)
            if stranded:
                raise GlobalGfsMembersError(stranded)

    async def _link_joined_households(self, space_id: str) -> list[dict]:
        """The member households of ``space_id`` seated through an invite
        link (``InstanceSource.SPACE_SESSION``, a live seat here) — they
        reach the host only over a connection server. API shape of the
        ``PRIVATE_GFS_LINK_MEMBERS`` refusal: ``[{instance_id, display_name,
        members: [{user_id, display_name}]}]``."""
        if self._remote_members is None or self._federation_repo is None:
            return []
        by_instance: dict[str, list[SpaceRemoteMember]] = {}
        for seat in await self._remote_members.list_for_space(space_id):
            if seat.instance_id and seat.instance_id != self._own_instance_id:
                by_instance.setdefault(seat.instance_id, []).append(seat)
        out: list[dict] = []
        for instance_id in sorted(by_instance):
            inst = await self._federation_repo.get_instance(instance_id)
            if inst is None or inst.source is not InstanceSource.SPACE_SESSION:
                continue
            out.append(
                {
                    "instance_id": instance_id,
                    "display_name": inst.effective_display_name,
                    "members": [
                        {
                            "user_id": seat.user_id,
                            "display_name": seat.display_name or seat.user_id,
                        }
                        for seat in by_instance[instance_id]
                    ],
                }
            )
        return out

    async def _after_private_gfs_change(self, space: Space) -> None:
        """The owner switched ``private_gfs`` on a PRIVATE space we host.

        * ON: choose the default channel server (the single capable
          connection, when none is chosen yet), start the space's opaque
          channel on the chosen servers now (when it has a remote member
          household), announce it and hand every member household its grant
          — with a seat pass, paired members included.
        * OFF (only reached with no link-joined member left — refused
          earlier otherwise): every ``gfs`` invite link stops working (and
          comes down where it was parked), the channel is unregistered on
          every server, and the content key rotates — the new epoch carries
          no grant, so members unsubscribe and every channel credential of
          the old epoch dies at the server's epoch tiers."""
        if space.space_type is not SpaceType.PRIVATE:
            return
        if space.features.private_gfs:
            # The owner chooses the channel servers; with exactly one capable
            # connection there is nothing to choose — it becomes the default
            # (with several, the owner's pick follows from the settings).
            if self._gfs_selection is not None:
                try:
                    await self._gfs_selection.default_channels(space.id)
                except Exception:
                    log.exception("private gfs: default channel server failed")
            if self._member_gfs is not None:
                try:
                    await self._member_gfs.enable_channel(space.id)
                except Exception:
                    log.exception("private gfs: starting the channel failed")
            return
        gfs_links = [
            row
            for via in (INVITE_VIA_GFS, INVITE_VIA_GFS_LEGACY)
            for row in await self._spaces.delete_invite_tokens_via(space.id, via)
        ]
        for row in gfs_links:
            gfs_id, gfs_token = row.get("gfs_id"), row.get("gfs_token")
            if not gfs_id or not gfs_token or self._gfs is None:
                continue
            try:
                await self._gfs.revoke_invite(space.id, str(gfs_id), str(gfs_token))
            except Exception as exc:
                log.warning(
                    "private gfs off: space=%s link deleted locally but "
                    "connection server %s did not take its blob down: %s",
                    space.id,
                    gfs_id,
                    exc,
                    exc_info=True,
                )
        # A relayed redeem that committed between the refusal check and this
        # write would leave a link-joined member behind: say so, the owner
        # removes it (the relay redeem itself re-reads the flag).
        late = await self._link_joined_households(space.id)
        if late:
            log.warning(
                "private gfs off: space=%s still has link-joined households %s "
                "— they can no longer reach this space; remove them",
                space.id,
                ", ".join(str(h["instance_id"]) for h in late),
            )
        if self._member_gfs is not None:
            try:
                await self._member_gfs.retire_channel(space.id)
            except Exception:
                log.exception("private gfs off: retiring the channel failed")
        await self._rotate_and_distribute_space_key(space.id)

    async def _writer_certs_after_rights_change(
        self, before: Space, after: Space
    ) -> None:
        """v_49 — a setting that decides a seat's write rights changed: the
        ``posts`` access level (who posts directly) or a follower switch
        ("followers may comment" / "may react", v_96: either puts the
        ``subscriber`` role in the comment set). One rule for every role:
        any household whose entitlement shrank (scope, or the users it
        covers) → rotate once, so the old certs and writer key die with the
        epoch; otherwise each household that gained, and can be issued a
        cert, gets its new credentials now, alone (:meth:`_send_credentials`).

        A follower switch turning OFF also rotates whenever a household's
        comment set bound a follower — even if its entitlement looks the
        same (comment off, react still on): a plain comment cert issued to
        that follower before v_96, or by a v_95 delegated admin, carries no
        ``reader`` flag, so only the epoch ending retires it (owner design,
        spaces.md "Followers (v_96)")."""
        if self._writer_certs is None or self._remote_members is None:
            return
        follower_switch_off = (
            before.features.allow_subscriber_comment
            and not after.features.allow_subscriber_comment
        ) or (
            before.features.allow_subscriber_react
            and not after.features.allow_subscriber_react
        )
        seats = await self._remote_members.list_for_space(after.id)
        instances = {r.instance_id for r in seats if r.instance_id}
        # Households holding a follower seat, whatever else they hold: a
        # plain comment cert may have bound that follower earlier in the
        # epoch (while the household only followed), so a switch turning off
        # rotates for it even when its cert now is a write cert.
        with_followers = {
            r.instance_id for r in seats if r.role == SpaceRole.SUBSCRIBER.value
        }
        if self._own_instance_id:
            instances.add(self._own_instance_id)
        gained: list[str] = []
        for instance_id in sorted(instances):
            was = await self._writer_certs.entitlement_for_instance(before, instance_id)
            now = await self._writer_certs.entitlement_for_instance(after, instance_id)
            if scope_weakened(was, now) or (
                follower_switch_off and (was.reader or instance_id in with_followers)
            ):
                log.info(
                    "space %s: a rights change narrows household %s's writers "
                    "— rotating the content key",
                    after.id,
                    instance_id,
                )
                await self._rotate_and_distribute_space_key(after.id)
                return
            if (
                now != was
                and (
                    await self._writer_certs.issuable_entitlement(after, instance_id)
                ).scope
                is not None
            ):
                gained.append(instance_id)
        for instance_id in gained:
            if instance_id != self._own_instance_id:
                await self._send_credentials(after.id, instance_id)

    async def _send_credentials(self, space_id: str, instance_id: str) -> None:
        """Hand one household its own writer cert / writer group key /
        channel grant after they changed without a roster change: a snapshot
        with no roster entry (~1–2 KB). Every receiver since the snapshot
        line (v_32) applies the credentials before it looks at the entries,
        the released v_80 included."""
        try:
            await self.send_roster_snapshot(
                space_id, to_instance_id=instance_id, credentials_only=True
            )
        except Exception:
            log.exception(
                "credentials for %s in %s could not be sent", instance_id, space_id
            )

    # ── Membership ─────────────────────────────────────────────────────

    async def add_member(
        self,
        space_id: str,
        *,
        actor_username: str,
        user_id: str,
        role: str = SpaceRole.MEMBER,
    ) -> SpaceMember:
        """Add a member directly. Used for the owner-admin path and for
        accepting an invite on this instance. Regular members join via
        invite / join-request flows below.

        §CP.F1: when a :class:`ChildProtectionService` is attached, this
        path enforces the space's ``min_age`` against the user's
        ``declared_age``.
        """
        space = await self._require_space(space_id)
        await self._require_admin_or_owner(space, actor_username)
        if await self._spaces.is_banned(space_id, user_id):
            raise UserBannedError()
        # §CP.F1 — block underage minors when CP is wired in.
        if self._child_protection is not None:
            await self._child_protection.check_space_age_gate(space_id, user_id)
        # A local community: no override for an admin's direct add when our
        # home is outside; near the edge the admin's add is the decision.
        await self.require_local_seat(space, seeker_user_id=None)
        actor = await self._users.get(actor_username)
        return await self._seat_local_member(
            space,
            user_id,
            role=role,
            actor_user_id=actor.user_id if actor is not None else actor_username,
        )

    async def _seat_local_member(
        self,
        space: Space,
        user_id: str,
        *,
        role: str = SpaceRole.MEMBER,
        actor_user_id: str,
        automatic: bool = False,
    ) -> SpaceMember:
        """Seat a LOCAL user once the caller's gates (ban, §CP.F1 age,
        authority) have passed: the row, :class:`SpaceMemberJoined`, the
        v_23 roster gossip to member households and the §CP audit.
        ``automatic`` marks a household-tier seat nobody asked for."""
        held = await self._spaces.get_member(space.id, user_id)
        member = (
            # A step up over a follower seat keeps its per-space name,
            # picture, location opt-in and history window.
            replace(held, role=role)
            if held is not None
            else SpaceMember(
                space_id=space.id,
                user_id=user_id,
                role=role,
                joined_at=datetime.now(UTC).isoformat(),
            )
        )
        await self._spaces.save_member(member)
        await self._bus.publish(
            SpaceMemberJoined(
                space_id=space.id,
                user_id=user_id,
                role=role,
                automatic=automatic,
            )
        )
        # v_23 — peer-replicate the seat to every member household so their
        # rosters converge (not just the host's). A local user's home instance
        # is ours.
        joined_users = await self._users.list_by_ids({user_id})
        joined_user = joined_users[0] if joined_users else None
        await self._emit_member_roster_gossip(
            space,
            user_id=user_id,
            instance_id=self._own_instance_id or "",
            display_name=joined_user.display_name if joined_user else None,
            user_pk=joined_user.public_key if joined_user else None,
            role=role,
            tombstoned=False,
        )
        # §CP audit — record joined action for minors. No-op when the
        # user isn't CP-covered or when CP isn't wired.
        if self._child_protection is not None:
            await self._child_protection.record_membership_change(
                user_id=user_id,
                space_id=space.id,
                action="joined",
                actor_id=actor_user_id,
            )
        return member

    async def seat_household_members(
        self,
        space: Space,
        *,
        actor_user_id: str,
        user_ids: set[str] | None = None,
    ) -> list[str]:
        """Seat everyone in the home in a household space we host.

        A ``household`` space means "everyone in your home is a member":
        every ACTIVE local user (``list_active`` — the household chat's
        rule too) without a seat gets a ``member`` seat, limited to
        ``user_ids`` when given. Never for another tier, a household-tier
        stub another household hosts, or a dissolved space; never a user
        banned from the space or a protected account below its §CP.F1 age
        gate; an existing seat (any role) is left as it is. Called on the
        events that make someone a household member of the space — create,
        a move into the tier, a new local user — never by a reconcile, so
        a member who left stays out. Returns the seated user ids.
        """
        if (
            space.space_type is not SpaceType.HOUSEHOLD
            or space.owner_instance_id != self._own_instance_id
            or space.dissolved
        ):
            return []
        seated: list[str] = []
        for user in await self._users.list_active():
            uid = user.user_id
            if user_ids is not None and uid not in user_ids:
                continue
            if await self._spaces.get_member(space.id, uid) is not None:
                continue
            if await self._spaces.is_banned(space.id, uid):
                continue
            if self._child_protection is not None:
                try:
                    await self._child_protection.check_space_age_gate(space.id, uid)
                except AgeRestrictedError:
                    continue
            await self._seat_local_member(
                space, uid, actor_user_id=actor_user_id, automatic=True
            )
            seated.append(uid)
        if seated:
            log.info(
                "household space %s: seated %d member(s) of the household",
                space.id,
                len(seated),
            )
        return seated

    def wire_household_seating(self) -> None:
        """Seat each newly provisioned local user in every household space
        we host. Wired once, on the startup service that knows our real
        instance id."""
        self._bus.subscribe(UserProvisioned, self._seat_provisioned_user)

    async def _seat_provisioned_user(self, event: UserProvisioned) -> None:
        for space in await self._spaces.list_by_type(SpaceType.HOUSEHOLD):
            try:
                await self.seat_household_members(
                    space, actor_user_id=event.user_id, user_ids={event.user_id}
                )
            except Exception:
                # One space must not keep the new user out of the others.
                log.exception(
                    "household space %s: could not seat new user %s",
                    space.id,
                    event.user_id,
                )

    async def invite_local_user(
        self,
        space_id: str,
        *,
        actor_username: str,
        user_id: str,
    ) -> str:
        """Issue a pending invitation to a same-household user. The
        invitee accepts via :meth:`accept_local_invite` (or declines
        via :meth:`decline_local_invite`) before they're seated.

        Pascal's report: "if I invite local member to space — they
        should receive a join request like all others". Before this
        method existed, the route handler called :meth:`add_member`
        directly and the user appeared in the space without ever
        being asked. Cross-household invites already require accept
        (§D1b); this lifts the local path to the same shape.

        Returns the new invitation id so the route can echo it back.
        Idempotent against an existing pending invite for the same
        ``(space_id, user_id)`` — re-issuing returns the existing id
        rather than creating a duplicate row.
        """
        space = await self._require_space(space_id)
        await self._require_admin_or_owner(space, actor_username)
        if await self._spaces.is_banned(space_id, user_id):
            raise UserBannedError()
        # Already a member → 409-shape error so the route can map.
        if await self._spaces.get_member(space_id, user_id) is not None:
            raise UserAlreadyMemberError()
        # §CP.F1 — block underage minors here too, so they never see
        # the accept prompt for a space they couldn't actually join.
        if self._child_protection is not None:
            await self._child_protection.check_space_age_gate(space_id, user_id)
        # A local community: refused up front when our home is outside, so
        # nobody is invited into a space they could not accept (checked
        # again at acceptance).
        await self.require_local_seat(space, seeker_user_id=None)
        # Idempotent re-issue: look for an existing pending row.
        existing = await self._spaces.list_pending_local_invites_for(user_id)
        for row in existing:
            if row.get("space_id") == space_id:
                return str(row["id"])
        actor = await self._users.get(actor_username)
        invited_by = actor.user_id if actor is not None else actor_username
        invitation_id = await self._spaces.save_invitation(
            space_id=space_id,
            invited_user_id=user_id,
            invited_by=invited_by,
        )
        await self._bus.publish(
            LocalSpaceInviteCreated(
                space_id=space_id,
                invitation_id=invitation_id,
                invited_user_id=user_id,
                invited_by=invited_by,
            )
        )
        return invitation_id

    async def list_pending_local_invites(self, user_id: str) -> list[dict]:
        """Same-household invites pending for ``user_id``, each with the
        landing fields of the space it invites to — what a directory entry
        or a discoverable space's landing page already shows a non-member
        (name, emoji, description, icon, member count), never the roster
        or the config — plus the inviter's display name.

        Only the caller's own invitations are listed (the repo filters on
        ``invited_user_id``), so the space fields reach exactly the person
        the space's admin chose to invite.

        ``space_icon_url`` is the canonical (unsigned) ``/api/spaces/{id}/
        icon?v=`` path, ``None`` without an uploaded icon; the route signs it.
        """
        rows = await self._spaces.list_pending_local_invites_for(user_id)
        out: list[dict] = []
        for r in rows:
            space = await self._spaces.get(r["space_id"])
            inviter_id = r.get("invited_by")
            inviter = (
                await self._users.get_by_user_id(inviter_id) if inviter_id else None
            )
            member_count = (
                await self._spaces.count_members(space.id)
                if space is not None
                else None
            )
            out.append(
                {
                    "invitation_id": r["id"],
                    "space_id": r["space_id"],
                    "invited_by": inviter_id,
                    "invited_by_display_name": (
                        inviter.display_name if inviter is not None else None
                    ),
                    "expires_at": r.get("expires_at"),
                    "created_at": r.get("created_at"),
                    "space_name": space.name if space is not None else None,
                    "space_emoji": space.emoji if space is not None else None,
                    "space_description": (
                        space.description if space is not None else None
                    ),
                    "space_icon_url": (
                        f"api/spaces/{space.id}/icon?v={space.icon_hash}"
                        if space is not None and space.icon_hash
                        else None
                    ),
                    "member_count": member_count,
                }
            )
        return out

    async def accept_local_invite(
        self,
        invitation_id: str,
        *,
        user_id: str,
    ) -> SpaceMember:
        """Invitee accepts a same-household invite. Seats the user
        via the existing :meth:`add_member` and marks the row
        accepted. Refuses if the row belongs to a different user or
        already resolved (defence — the route only surfaces pending
        invites for the caller, but a stale request shouldn't sneak
        someone in).
        """
        row = await self._spaces.get_invitation(invitation_id)
        if row is None:
            raise NotFoundError(invitation_id)
        if row.get("invited_user_id") != user_id:
            raise SpacePermissionError(
                "invite belongs to a different user",
            )
        if row.get("remote_instance_id"):
            raise SpacePermissionError(
                "use /api/remote_invites for cross-household invites",
            )
        if row.get("status") != "pending":
            raise SpacePermissionError(
                f"invite already {row.get('status')!r}",
            )
        space = await self._require_space(row["space_id"])
        if await self._spaces.is_banned(space.id, user_id):
            await self._spaces.update_invitation_status(
                invitation_id,
                "declined",
            )
            raise BannedFromSpaceError()
        # §CP.F1 — invite creation gates the invitee, but protection may be
        # enabled *after* the invite was sent; re-check at acceptance so a
        # newly-protected minor can't accept a stale invite into an
        # age-restricted space.
        if self._child_protection is not None:
            await self._child_protection.check_space_age_gate(space.id, user_id)
        # A local community: the area or our home may have changed since
        # the invite went out — refused, or near the edge a join request for
        # the admins; either way the invite stays pending.
        await self._seat_or_review(space, user_id)
        member = SpaceMember(
            space_id=space.id,
            user_id=user_id,
            role=SpaceRole.MEMBER,
            joined_at=datetime.now(UTC).isoformat(),
        )
        await self._spaces.save_member(member)
        await self._spaces.update_invitation_status(invitation_id, "accepted")
        await self._bus.publish(
            SpaceInviteAnswered(space_id=space.id, user_id=user_id, accepted=True)
        )
        await self._bus.publish(
            SpaceMemberJoined(
                space_id=space.id,
                user_id=user_id,
                role=SpaceRole.MEMBER,
            )
        )
        return member

    async def decline_local_invite(
        self,
        invitation_id: str,
        *,
        user_id: str,
    ) -> None:
        """Invitee declines a same-household invite. Marks the row
        declined; no membership row is created. Idempotent — a
        second decline (or accept-after-decline) is a no-op."""
        row = await self._spaces.get_invitation(invitation_id)
        if row is None:
            raise NotFoundError(invitation_id)
        if row.get("invited_user_id") != user_id:
            raise SpacePermissionError(
                "invite belongs to a different user",
            )
        if row.get("remote_instance_id"):
            raise SpacePermissionError(
                "use /api/remote_invites for cross-household invites",
            )
        if row.get("status") == "pending":
            await self._spaces.update_invitation_status(
                invitation_id,
                "declined",
            )
            await self._bus.publish(
                SpaceInviteAnswered(
                    space_id=str(row["space_id"]), user_id=user_id, accepted=False
                )
            )

    async def remove_member(
        self,
        space_id: str,
        *,
        actor_username: str,
        user_id: str,
    ) -> None:
        """Remove a member. Admin/owner can remove anyone; a member can
        remove themselves.

        Cross-household admin actions (#114 phase 2): when this space
        is hosted on another household (``space.owner_instance_id !=
        self.own_instance_id``) AND the actor is *not* removing
        themselves, route through ``SPACE_REMOTE_ADMIN_KICK`` to the
        host. The host validates the actor's role in
        ``space_remote_members.role`` and dispatches the actual kick.
        Self-leave on a remote space still works locally — the user is
        dropping their stub membership; the host learns via
        ``SPACE_MEMBER_LEFT`` outbound below.
        """
        space = await self._require_space(space_id)
        actor = await self._users.get(actor_username)
        if actor is None:
            raise NotFoundError(f"actor {actor_username!r} not found")
        is_self = actor.user_id == user_id
        if not is_self:
            await self._require_admin_or_owner(space, actor_username)
        # Cross-household admin kick — forward to the host, UNLESS this household
        # is a seed-holding delegated admin (delegation ON) acting while the
        # owner is offline (Phase 4b): then we tombstone LOCALLY, the
        # SPACE_MEMBER_LEFT gossip below is space-authority-signed, and the rekey
        # runs for forward secrecy — no forward. Delegation OFF / no seed keeps
        # the v_15 forward path (Phase 6 gates that behind owner approval).
        delegated_local = await self._executes_locally_as_delegated_admin(space)
        if (
            not is_self
            and not delegated_local
            and self._own_instance_id is not None
            and space.owner_instance_id
            and space.owner_instance_id != self._own_instance_id
        ):
            if self._federation is None:
                raise RuntimeError(
                    "remote-admin kick requires federation to be attached",
                )
            await self._federation.send_with_mesh_fallback(
                to_instance_id=space.owner_instance_id,
                event_type=FederationEventType.SPACE_REMOTE_ADMIN_KICK,
                payload={
                    "space_id": space_id,
                    "actor_user_id": actor.user_id,
                    "actor_instance_id": self._own_instance_id,
                    "target_user_id": user_id,
                },
                space_id=space_id,
            )
            return
        target = await self._spaces.get_member(space_id, user_id)
        if target is None:
            return
        await self._leave_local_seat(
            space,
            target,
            actor_user_id=actor.user_id,
            is_self=is_self,
            delegated_local=delegated_local,
        )

    async def leave_for(
        self, space_id: str, *, user_id: str, actor_user_id: str
    ) -> bool:
        """End a local person's seat as THEIR OWN leave, decided by someone
        the caller has authorised to decide it for them — a guardian for
        their minor (§CP, ``ChildProtectionService.kick_from_space``). The
        same path as a self-leave: the row, the roster tombstone, the host's
        ``SPACE_INSTANCE_LEFT`` (paired, mesh or GFS relay), the rotation
        where this household mints keys, and the release once nobody of
        ours is left. ``actor_user_id`` is who the audit names. Returns
        ``False`` when the person holds no seat."""
        space = await self._require_space(space_id)
        target = await self._spaces.get_member(space_id, user_id)
        if target is None:
            return False
        await self._leave_local_seat(
            space,
            target,
            actor_user_id=actor_user_id,
            is_self=True,
            delegated_local=await self._executes_locally_as_delegated_admin(space),
        )
        return True

    async def _leave_local_seat(
        self,
        space: Space,
        target: SpaceMember,
        *,
        actor_user_id: str,
        is_self: bool,
        delegated_local: bool,
    ) -> None:
        """The one way a local seat ends on a leave or a local removal: the
        seat (:meth:`_end_local_seat`), the rotation where we mint, then the
        release."""
        space_id = space.id
        if target.role == SpaceRole.OWNER:
            raise SpacePermissionError(
                "owner cannot be removed (transfer ownership first)"
            )
        await self._end_local_seat(
            space, target, actor_user_id=actor_user_id, is_self=is_self
        )
        # A follower's leave (unfollow) or removal (not a ban) does not
        # rotate at once: the rotation is owed and batched (v_96,
        # :meth:`rotation_owed`). A local follower's household is this one
        # and keeps the key anyway. Only a household that may mint the
        # space's keys rotates: the host, or a seed-holding delegated admin.
        # A plain member household's leave is rotated by the host on its
        # ``SPACE_INSTANCE_LEFT``; minting our own epoch would leave us a key
        # the host never had, which beats the host's real one on a rejoin.
        if target.role != SpaceRole.SUBSCRIBER and (
            not self._hosted_elsewhere(space) or delegated_local
        ):
            await self._rotate_and_distribute_space_key(space_id)
        # Last, once every send of the leave is made (or queued — co-members
        # also learn of it from the host's LEFT gossip): our last person in a
        # space hosted elsewhere takes the household out of it.
        await self.release_unjoined_space(space_id)

    async def _end_local_seat(
        self,
        space: Space,
        target: SpaceMember,
        *,
        actor_user_id: str,
        is_self: bool,
    ) -> None:
        """End a LOCAL user's seat — a leave (``is_self``) or a removal:
        the row, :class:`SpaceMemberLeft`, the v_23 roster tombstone, the
        §CP audit and, for a leave of a space hosted elsewhere, the host's
        ``SPACE_INSTANCE_LEFT``. The caller decides on the rotation."""
        user_id = target.user_id
        await self._spaces.delete_member(space.id, user_id)
        await self._bus.publish(
            SpaceMemberLeft(
                space_id=space.id,
                user_id=user_id,
                role=target.role,
            )
        )
        # v_23 — peer-replicate the removal so every member household
        # tombstones this user in their roster.
        await self._emit_member_roster_gossip(
            space,
            user_id=user_id,
            instance_id=self._own_instance_id or "",
            display_name=None,
            user_pk=None,
            role=target.role,
            tombstoned=True,
        )
        if self._child_protection is not None:
            await self._child_protection.record_membership_change(
                user_id=user_id,
                space_id=space.id,
                action="removed",
                actor_id=actor_user_id,
            )
        if is_self and self._hosted_elsewhere(space):
            # v_49 — tell the host. Without this a member household's leave
            # never reached it: the roster gossip above needs the seed, so the
            # host kept the seat, kept fanning content keys out to us and kept
            # issuing us a write cert.
            await self._notify_host_of_leave(space, user_id)

    async def _notify_host_of_leave(self, space: Space, user_id: str) -> None:
        """Send the host ``SPACE_INSTANCE_LEFT`` for one of our users (v_49).

        Authenticated by the envelope's signed ``from_instance``; the host
        only ever ends seats of that household. A link-joined household's
        send goes over the connection-server relay like any other envelope.
        A host below v_49 is skipped: it would read the event as "the whole
        household left" and drop its ``space_instances`` row while our other
        users may still be seated, without ending any seat.
        """
        host = space.owner_instance_id
        if self._federation is None or not host:
            return
        if not await self._federation.peer_supports(
            host, min_version=FederationCapability.MIN_FOR_MEMBER_GFS_PUBLISH
        ):
            return
        try:
            await self._federation.send_with_mesh_fallback(
                to_instance_id=host,
                event_type=FederationEventType.SPACE_INSTANCE_LEFT,
                payload={"space_id": space.id, "user_id": user_id},
                space_id=space.id,
            )
        except Exception:
            log.exception(
                "leave: could not tell host %s that %s left %s",
                host,
                user_id,
                space.id,
            )

    async def on_remote_member_left(
        self, space_id: str, instance_id: str, user_id: str | None
    ) -> bool:
        """Host side of a member household's leave (v_49).

        ``instance_id`` is the §24.11-authenticated sender; only ITS seats
        end — ``user_id`` names one, ``None`` means all of them. The seats are
        tombstoned; when the household's last seat goes, its
        ``space_instances`` row is removed BEFORE the rotation so the new
        key never reaches it; the roster change is gossiped; and the content
        key rotates once (or the v_44 authority rotation does it, when an
        admin seat ended under delegation). Returns ``False`` when we do not
        host the space (the caller then keeps the old semantics).
        """
        if self._remote_members is None:
            return False
        space = await self._spaces.get(space_id)
        if space is None or not self._own_instance_id:
            return False
        if space.owner_instance_id != self._own_instance_id:
            return False
        live = await self._remote_members.list_for_instance(
            space_id, instance_id, include_tombstoned=False
        )
        ending = [r for r in live if user_id is None or r.user_id == user_id]
        if not ending:
            if not live:
                await self._spaces.remove_space_instance(space_id, instance_id)
            log.info(
                "leave from %s for space %s names no live seat of that "
                "household — nothing to end",
                instance_id,
                space_id,
            )
            return True
        scope_before = await self.writer_entitlement(space, instance_id)
        orphaned = await self._end_remote_seats(space, instance_id, ending)
        admin_ended = any(r.role == SpaceRole.ADMIN for r in ending)
        follows = admin_ended and await self._authority_rotation_follows(
            space, instance_id
        )
        # Rotates when the household's writer scope weakened — unless only
        # follower seats ended: then not at once, even for a follower that
        # held a ``reader`` comment cert. The rotation is owed (v_96,
        # :meth:`rotation_owed`), paid by the next rotation or the daily
        # sweep (:meth:`pay_owed_rotation`).
        if not all(r.role == SpaceRole.SUBSCRIBER for r in ending):
            await self.rotate_if_writer_scope_weakened(
                space_id,
                instance_id,
                scope_before,
                authority_rotation_follows=follows,
            )
        if admin_ended:
            await self._publish_admin_revoked(
                space_id,
                instance_id,
                deferred=follows
                and await self._writer_scope_weakened(
                    space_id, instance_id, scope_before
                ),
            )
        # LAST, as on a kick: a link-joined household's §D2b seat loses its
        # reason to exist once it shares no space with us any more.
        if orphaned:
            await self.revoke_space_session_if_orphaned(instance_id)
        return True

    async def _end_remote_seats(
        self,
        space: Space,
        instance_id: str,
        ending: list[SpaceRemoteMember],
    ) -> bool:
        """Host side: end ``ending`` — live seats of household
        ``instance_id`` — the way its own leave does: tombstone each, drop
        its ``space_instances`` row with its last seat (BEFORE any rotation,
        so the new key never reaches it), gossip each ended seat. The caller
        decides on the rotation and, once that went out, on the §D2b seat.
        Returns whether the household has no live seat left."""
        orphaned = await self._tombstone_remote_seats(space, instance_id, ending)
        await self._gossip_ended_seats(space, instance_id, ending)
        return orphaned

    async def _tombstone_remote_seats(
        self,
        space: Space,
        instance_id: str,
        ending: list[SpaceRemoteMember],
    ) -> bool:
        """Tombstone ``ending`` and drop the household's ``space_instances``
        row with its last live seat. Returns whether none is left.

        The row goes FIRST: a rotation minting between the two steps then
        never reaches the household, and one minting after the tombstone is
        newer than ``removed_at`` — no window where the leaver gets the new
        key and the space owes nothing."""
        assert self._remote_members is not None
        ending_ids = {seat.user_id for seat in ending}
        live = await self._remote_members.list_for_instance(
            space.id, instance_id, include_tombstoned=False
        )
        orphaned = all(seat.user_id in ending_ids for seat in live)
        # A crash between the two leaves a live seat with no fan-out row:
        # the household gets nothing until the leave / kick is retried —
        # the safe side (the old order left a row with no seat).
        if orphaned:
            await self._spaces.remove_space_instance(space.id, instance_id)
        for seat in ending:
            await self._remote_members.remove(space.id, instance_id, seat.user_id)
        return orphaned

    async def _gossip_ended_seats(
        self,
        space: Space,
        instance_id: str,
        ending: list[SpaceRemoteMember],
    ) -> None:
        """The authority-signed LEFT gossip for each ended seat, to the
        households still in the space."""
        for seat in ending:
            await self._emit_member_roster_gossip(
                space,
                user_id=seat.user_id,
                instance_id=instance_id,
                display_name=seat.display_name,
                user_pk=seat.user_pk,
                role=seat.role,
                tombstoned=True,
            )

    async def _end_remote_follower_seats(self, space: Space) -> None:
        """``allow_subscribers`` turned off on the owner: end EVERY live
        remote follower seat, then rotate the content key ONCE.

        A seat is a seat: a follower is a member with the read-only role on
        every path (owner rule, v_96), so the seats a follow, a GFS or an
        explicit follower link created all end — one rule, though
        invites.md lets a follower link be minted with the switch off.

        In three passes, so the cost stays linear: each household is told
        (as on a kick, one notice per seat), then EVERY seat is tombstoned
        and every follower-only household leaves ``space_instances``, and
        only then is each ended seat gossiped — to the member households
        left, never to the followers being removed (gossiping seat by seat
        while they were still listed cost N²/2 sends for N followers). The
        rotation follows at once (no owed debt), then a household left with
        no shared space loses its §D2b seat. Cost: N notices + N × M LEFT
        entries for M member households + M rekeys.
        """
        if self._remote_members is None:
            return
        by_household: dict[str, list[SpaceRemoteMember]] = {}
        for seat in await self._remote_members.list_for_space(space.id):
            if seat.role == SpaceRole.SUBSCRIBER and seat.instance_id:
                by_household.setdefault(seat.instance_id, []).append(seat)
        households = sorted(by_household.items())
        if self._federation is not None:
            for instance_id, seats in households:
                for seat in seats:
                    await self._tell_removed_household(
                        space.id, instance_id, seat.user_id
                    )
        orphaned: list[str] = []
        for instance_id, seats in households:
            if await self._tombstone_remote_seats(space, instance_id, seats):
                orphaned.append(instance_id)
        for instance_id, seats in households:
            await self._gossip_ended_seats(space, instance_id, seats)
            for seat in seats:
                await self._bus.publish(
                    SpaceRemoteSeatEnded(
                        space_id=space.id,
                        instance_id=instance_id,
                        user_id=seat.user_id,
                    )
                )
        await self._rotate_and_distribute_space_key(space.id)
        for instance_id in orphaned:
            await self.revoke_space_session_if_orphaned(instance_id)

    async def set_role(
        self,
        space_id: str,
        *,
        actor_username: str,
        user_id: str,
        role: str,
    ) -> bool:
        """Change a local member's role per :func:`role_change_allowed`.

        The owner sets ``admin`` / ``moderator`` / ``member``; an admin
        moves a target only between ``member`` and ``moderator``. The owner
        cannot be demoted, and ``owner`` is assigned only by
        :meth:`transfer_ownership`.

        On a member household (the space is hosted elsewhere) the change is
        not applied here — the stub's roster is a mirror of the host's. It is
        forwarded to the host as ``set_member_role`` (v_47,
        :meth:`_forward_role_change`), which re-checks everything against its
        own roster and federates the result back. Returns ``True`` when
        forwarded, ``False`` when applied here.
        """
        space = await self._require_space(space_id)
        if role == SpaceRole.OWNER:
            raise ValueError("use transfer_ownership to assign owner role")
        actor = await self._require_admin_or_owner(space, actor_username)
        target = await self._spaces.get_member(space_id, user_id)
        if target is None:
            raise NotFoundError(f"user {user_id!r} is not a member")
        self._check_role_change(actor.role, target.role, role)
        if self._hosted_elsewhere(space):
            if target.role == role:
                return False
            await self._forward_role_change(
                space,
                actor_username,
                instance_id=self._own_instance_id or "",
                user_id=user_id,
                from_role=target.role,
                role=role,
            )
            return True
        await self._apply_local_role(
            space, user_id=user_id, old_role=target.role, role=role
        )
        return False

    async def _apply_local_role(
        self,
        space: Space,
        *,
        user_id: str,
        old_role: str,
        role: str,
    ) -> None:
        """Write a host-local member's new role and federate it. Every check
        (actor authority, matrix, owner refusal, we host) already passed."""
        space_id = space.id
        own = self._own_instance_id or ""
        scope_before = await self.writer_entitlement(space, own)
        await self._spaces.set_role(space_id, user_id, role)
        evt = role_change_event_type(old_role, role)
        # A role change is a ROSTER mutation, not a config edit — it must NOT
        # advance config_sequence (that lagged member stubs and collided
        # offline-of-owner config edits). The roster effect federates via
        # _emit_member_roster_gossip below (roster_sequence). The local bus
        # event still fires for realtime/UI, carrying the CURRENT config
        # sequence unchanged.
        await self._bus.publish(
            SpaceConfigChanged(
                space_id=space_id,
                event_type=evt.value,
                payload={"user_id": user_id, "role": role},
                sequence=space.config_sequence,
            )
        )
        # v_23 — peer-replicate the role change (a JOINED gossip doubles as the
        # role upsert) so every member household's roster reflects the new role.
        role_users = await self._users.list_by_ids({user_id})
        role_user = role_users[0] if role_users else None
        await self._emit_member_roster_gossip(
            space,
            user_id=user_id,
            instance_id=self._own_instance_id or "",
            display_name=role_user.display_name if role_user else None,
            user_pk=role_user.public_key if role_user else None,
            role=role,
            tombstoned=False,
        )
        # v_49 — our own household's write right just got weaker: rotate so
        # its old writer cert dies with the epoch.
        await self.rotate_if_writer_scope_weakened(space_id, own, scope_before)

    async def _authority_rotation_follows(self, space: Space, instance_id: str) -> bool:
        """Whether ``SpaceAuthorityRotationService._on_revoked`` will rotate
        (and so rotate the content key) for this household's ended admin
        seat — the SAME gate: we host, the household keeps no admin seat,
        and delegation is on or a seed was shared at the current key epoch.
        """
        if self._remote_members is None or not self._own_instance_id:
            return False
        if space.owner_instance_id != self._own_instance_id:
            return False
        if any(
            r.role == SpaceRole.ADMIN
            for r in await self._remote_members.list_for_instance(
                space.id, instance_id, include_tombstoned=False
            )
        ):
            return False
        if space.features.delegated_admin_authority:
            return True
        shared = await self._spaces.get_seed_shared_epoch(space.id)
        return shared is not None and shared == space.authority_key_epoch

    async def _writer_scope_weakened(
        self,
        space_id: str,
        instance_id: str,
        scope_before: str | WriterEntitlement | None,
    ) -> bool:
        if self._writer_certs is None:
            return False
        space = await self._spaces.get(space_id)
        if space is None:
            return False
        after = await self._writer_certs.entitlement_for_instance(space, instance_id)
        return scope_weakened(scope_before, after)

    async def _publish_admin_revoked(
        self, space_id: str, instance_id: str, *, deferred: bool
    ) -> None:
        """Publish :class:`SpaceAdminAuthorityRevoked`. When a writer-scope
        rotation was ``deferred`` to the v_44 rotation it triggers, check
        that the content epoch actually moved — the bus swallows handler
        errors, and a failed rotation must not leave the old writer cert
        valid — and rotate here if it did not (fail closed)."""
        crypto = self._space_crypto if deferred else None
        before = await crypto.get_current_epoch(space_id) if crypto else None
        await self._bus.publish(
            SpaceAdminAuthorityRevoked(space_id=space_id, instance_id=instance_id)
        )
        if crypto is None:
            return
        if await crypto.get_current_epoch(space_id) == before:
            log.warning(
                "space %s: the authority rotation for %s did not rotate the "
                "content key — rotating it here",
                space_id,
                instance_id,
            )
            await self._rotate_and_distribute_space_key(space_id)

    async def writer_scope(self, space: Space, instance_id: str) -> str | None:
        """Household ``instance_id``'s writer-cert scope (v_49), or ``None``
        without a cert service."""
        if self._writer_certs is None:
            return None
        return await self._writer_certs.scope_for_instance(space, instance_id)

    async def writer_entitlement(
        self, space: Space, instance_id: str
    ) -> WriterEntitlement | None:
        """Household ``instance_id``'s writer scope AND writer users (the v2
        cert binding) — what :meth:`rotate_if_writer_scope_weakened` compares
        before and after a change. ``None`` without a cert service."""
        if self._writer_certs is None:
            return None
        return await self._writer_certs.entitlement_for_instance(space, instance_id)

    async def rotate_if_writer_scope_weakened(
        self,
        space_id: str,
        instance_id: str,
        scope_before: str | WriterEntitlement | None,
        *,
        authority_rotation_follows: bool = False,
    ) -> bool:
        """Rotate the content key when household ``instance_id`` now holds a
        weaker writer scope than ``scope_before`` (write → comment, any →
        none). A writer cert is valid for its whole epoch, so a reduction of
        rights only takes effect at the next epoch — this makes that epoch
        start now. Promotions never rotate. ``authority_rotation_follows``:
        an admin seat ended under delegation, so the v_44 authority rotation
        rotates the content key itself — skip, one epoch rather than two.
        Returns whether it rotated."""
        if self._writer_certs is None:
            return False
        space = await self._spaces.get(space_id)
        if space is None:
            return False
        after = await self._writer_certs.entitlement_for_instance(space, instance_id)
        if not scope_weakened(scope_before, after):
            return False
        if authority_rotation_follows:
            log.info(
                "space %s: household %s writer scope %s → %s — the authority "
                "rotation will rotate the content key",
                space_id,
                instance_id,
                scope_before,
                after,
            )
            return False
        log.info(
            "space %s: household %s writer scope %s → %s — rotating the content key",
            space_id,
            instance_id,
            scope_before,
            after,
        )
        await self._rotate_and_distribute_space_key(space_id)
        return True

    async def rotation_owed(self, space_id: str) -> datetime | None:
        """Since when ``space_id`` owes a content-key rotation (UTC), or
        ``None`` (v_96).

        A follower's leave or removal (not a ban) ends its seat without a
        rotation; the space owes one while that tombstone is at least as new
        as the current key. Any rotation pays it — the new key is newer —
        so there is no state of its own to keep or clear.
        """
        if self._remote_members is None:
            return None
        since = await self._remote_members.owed_rotation_since(space_id)
        return _owed_since(since) if since is not None else None

    async def list_spaces_owing_rotation(self) -> list[tuple[str, datetime]]:
        """Every space that owes a rotation, with since when (the sweep)."""
        if self._remote_members is None:
            return []
        return [
            (space_id, _owed_since(since))
            for space_id, since in await self._remote_members.list_spaces_owing_rotation()
        ]

    async def pay_owed_rotation(
        self,
        space_id: str,
        *,
        min_age: timedelta = OWED_ROTATION_MIN_AGE,
    ) -> bool:
        """Rotate ``space_id``'s content key once when its owed rotation is
        at least ``min_age`` old. Only the owner or a seed-holding acting
        host rotates (its rekey is authority-signed), the admin only once
        the debt is ``2 × min_age`` old; the debt is re-read here, so a
        rotation that ran meanwhile is not doubled. Returns whether it
        rotated."""
        space = await self._spaces.get(space_id)
        if space is None or not self._own_instance_id:
            return False
        if space.owner_instance_id != self._own_instance_id:
            if not await self._executes_locally_as_delegated_admin(space):
                return False
            # The owner pays first: a seed-holding admin pays only a debt
            # the owner left for a whole extra ``min_age`` (it is away), so
            # the owner and K admins do not each rotate the same debt.
            min_age = min_age * 2
        since = await self.rotation_owed(space_id)
        if since is None or datetime.now(UTC) - since < min_age:
            return False
        log.info(
            "space %s: paying the content-key rotation owed since %s",
            space_id,
            since.isoformat(),
        )
        await self._rotate_and_distribute_space_key(space_id)
        return True

    @staticmethod
    def _check_role_change(actor_role: str, target_role: str, role: str) -> None:
        """Refuse a role change the matrix does not allow (403)."""
        if target_role == SpaceRole.OWNER:
            raise SpacePermissionError("cannot demote the owner")
        if not role_change_allowed(actor_role, target_role, role):
            raise SpacePermissionError(
                f"a space {actor_role} cannot change a {target_role} to {role}",
            )

    async def _forward_role_change(
        self,
        space: Space,
        actor_username: str,
        *,
        instance_id: str,
        user_id: str,
        from_role: str,
        role: str,
    ) -> None:
        """Ship a stub's role change to the space's host (v_47).

        Rides the generic ``SPACE_REMOTE_ADMIN_ACTION`` forward as the
        ``set_member_role`` action; the host runs
        :meth:`_validate_forwarded_role_change` with its own data. A host
        below v_47 drops the unknown action without a word, so it is refused
        here (409 ``HOST_TOO_OLD``) rather than reported as sent. The host
        sends no refusal back: a change it declines simply never shows up.
        """
        if self._federation is None:
            raise RuntimeError("a forwarded role change requires federation")
        host = space.owner_instance_id
        if not host:
            # A stub with no recorded host can't forward anywhere — say so
            # rather than blame the (non-existent) host's version.
            raise HostUnreachableError("", reason="unknown_host")
        if not await self._federation.peer_supports(
            host,
            min_version=FederationCapability.MIN_FOR_FORWARDED_ROLE_CHANGE,
        ):
            raise HostTooOldError(host, feature="role_change")
        await self._forward_admin_action_if_remote(
            space,
            actor_username,
            _SET_MEMBER_ROLE,
            {
                "instance_id": instance_id,
                "user_id": user_id,
                # The role this household saw — the host applies the change
                # only while the seat still holds it, so a request that waited
                # (owner approval, outbox) can't undo a newer decision.
                "from_role": str(from_role),
                "role": str(role),
            },
        )

    async def _validate_forwarded_role_change(
        self,
        space: Space,
        actor_role: str,
        params: dict,
    ) -> tuple[SpaceRole, SpaceMember | SpaceRemoteMember] | None:
        """Host-side checks for a forwarded ``set_member_role`` (v_47), all
        against the HOST's own roster — never the stub's claims:

        * the target seat exists (a host-local member when ``instance_id`` is
          ours, else a ``space_remote_members`` row) and is not the owner;
        * the new role is assignable and differs from the current one;
        * :func:`role_change_allowed` for the actor's live seat role;
        * the v_41 moderator floor on the target's home household.

        Returns ``(new_role, target_seat)``, or ``None`` (logged at INFO) to
        drop it — no differential error goes back to the sender.
        """
        instance_id = str(params.get("instance_id") or "")
        user_id = str(params.get("user_id") or "")
        try:
            role = SpaceRole(str(params.get("role") or ""))
        except ValueError:
            role = None
        if not instance_id or not user_id or role not in _REMOTE_ASSIGNABLE_ROLES:
            log.info(
                "forwarded role change for space=%s: malformed params — dropping",
                space.id,
            )
            return None
        assert role is not None  # narrowed by the membership test above
        local = instance_id == self._own_instance_id
        target: SpaceMember | SpaceRemoteMember | None
        if local:
            target = await self._spaces.get_member(space.id, user_id)
        elif self._remote_members is not None:
            target = await self._remote_members.get(space.id, instance_id, user_id)
        else:
            target = None
        if target is None:
            log.info(
                "forwarded role change for space=%s: no seat %s@%s — dropping",
                space.id,
                user_id,
                instance_id,
            )
            return None
        from_role = str(params.get("from_role") or "")
        if target.role != from_role:
            # The seat moved since the request was made (e.g. the owner
            # decided in the meantime) — the stale ask must not undo it.
            log.info(
                "forwarded role change for space=%s: %s@%s is %s, not the %r "
                "the request was made against — dropping",
                space.id,
                user_id,
                instance_id,
                target.role,
                from_role,
            )
            return None
        if (
            target.role == role
            or target.role == SpaceRole.OWNER
            or not role_change_allowed(actor_role, target.role, role)
        ):
            log.info(
                "forwarded role change for space=%s: a %s may not move %s@%s "
                "from %s to %s — dropping",
                space.id,
                actor_role,
                user_id,
                instance_id,
                target.role,
                role.value,
            )
            return None
        if (
            role == SpaceRole.MODERATOR
            and not local
            and (
                self._federation is None
                # A member household reached only over the mesh has no
                # paired row: judge it by its space-member version claim,
                # as the host's own path does (every member is equal).
                or not await self._federation.space_member_supports(
                    instance_id,
                    min_version=FederationCapability.MIN_FOR_SPACE_MODERATOR_ROLE,
                )
            )
        ):
            log.info(
                "forwarded role change for space=%s: %s's household %s must "
                "upgrade before they can be a moderator — dropping",
                space.id,
                user_id,
                instance_id,
            )
            return None
        return role, target

    async def _apply_forwarded_role_change(
        self,
        space: Space,
        *,
        actor_instance_id: str,
        actor_user_id: str,
        params: dict,
    ) -> None:
        """Run a forwarded ``set_member_role`` on the host. Re-reads the
        actor's live seat (an admin may have been demoted while an owner
        approval was pending) and re-validates before writing."""
        actor_role = await self._live_remote_admin_role(
            space.id, actor_instance_id, actor_user_id
        )
        if actor_role is None:
            log.info(
                "forwarded role change for space=%s: %s@%s no longer an admin "
                "— dropping",
                space.id,
                actor_user_id,
                actor_instance_id,
            )
            return
        change = await self._validate_forwarded_role_change(space, actor_role, params)
        if change is None:
            return
        role, target = change
        if isinstance(target, SpaceMember):
            await self._apply_local_role(
                space, user_id=target.user_id, old_role=target.role, role=role
            )
        else:
            await self._apply_remote_role(space, target=target, role=role)

    async def _live_remote_admin_role(
        self, space_id: str, instance_id: str, user_id: str
    ) -> str | None:
        """The seat role of a remote actor bound to ``instance_id`` (the
        signed sender), when it is ``admin``; else ``None``."""
        if self._remote_members is None or not instance_id or not user_id:
            return None
        seat = await self._remote_members.get(space_id, instance_id, user_id)
        if seat is None or seat.role != SpaceRole.ADMIN:
            return None
        return seat.role

    async def apply_remote_admin_kick(
        self,
        space_id: str,
        *,
        actor_instance_id: str,
        actor_user_id: str,
        target_user_id: str,
    ) -> None:
        """Host-side dispatch for ``SPACE_REMOTE_ADMIN_KICK`` (#114 phase 2).

        The §24.11 pipeline already verified the envelope's
        signature; this method validates the actor's *role* in
        ``space_remote_members.role`` and then dispatches to the
        appropriate local kick path. Three branches:

        * Actor's row is ``admin`` and target is a LOCAL user — call
          :meth:`_remove_local_member_unchecked` (we've already
          validated authority).
        * Actor's row is ``admin`` and target is a REMOTE user (on
          some peer household) — call :meth:`remove_remote_member`'s
          internal path which scrubs ``space_remote_members`` +
          broadcasts ``SPACE_REMOTE_MEMBER_REMOVED`` + rotates.
        * Actor not found / not admin — silently drop. The host
          should not leak permission state via differential errors;
          a stale promotion that's since been revoked is the most
          likely cause and just doing nothing is safe.

        Owner can NOT be kicked through this path — same invariant
        as :meth:`remove_member`.
        """
        if self._remote_members is None:
            log.warning(
                "apply_remote_admin_kick: federation not attached; dropping",
            )
            return
        space = await self._spaces.get(space_id)
        if space is None:
            log.debug(
                "apply_remote_admin_kick: unknown space=%s — dropping",
                space_id,
            )
            return
        if (
            self._own_instance_id is None
            or space.owner_instance_id != self._own_instance_id
        ):
            log.debug(
                "apply_remote_admin_kick: space=%s not hosted here — dropping",
                space_id,
            )
            return
        actor = await self._remote_members.get(
            space_id,
            actor_instance_id,
            actor_user_id,
        )
        if actor is None or actor.role != SpaceRole.ADMIN:
            log.info(
                "apply_remote_admin_kick: actor %s@%s not an admin "
                "of space=%s — dropping",
                actor_user_id,
                actor_instance_id,
                space_id,
            )
            return
        # Look up the target — could be a local user or a remote member.
        local_target = await self._spaces.get_member(space_id, target_user_id)
        if local_target is not None:
            if local_target.role == SpaceRole.OWNER:
                log.info(
                    "apply_remote_admin_kick: owner of space=%s cannot "
                    "be kicked through this path — dropping",
                    space_id,
                )
                return
            owner_username = space.owner_username
            await self.remove_member(
                space_id,
                actor_username=owner_username,
                user_id=target_user_id,
            )
            return
        # Remote target — search all remote-member rows for the user_id.
        remote_rows = await self._remote_members.list_for_space(space_id)
        match = next(
            (r for r in remote_rows if r.user_id == target_user_id),
            None,
        )
        if match is None:
            log.info(
                "apply_remote_admin_kick: target %s not in space=%s — dropping",
                target_user_id,
                space_id,
            )
            return
        await self.remove_remote_member(
            space_id,
            actor_username=space.owner_username,
            instance_id=match.instance_id,
            user_id=target_user_id,
        )

    #: Fields a remote admin may set via ``update_config`` over
    #: ``SPACE_REMOTE_ADMIN_ACTION``. Whitelisted so an unexpected wire
    #: key can never become an ``update_config`` keyword (collision with
    #: ``actor_username`` / unknown kwarg → ``TypeError``).
    #:
    #: ``space_type`` is intentionally absent — the publication tier
    #: (public / global) is gated behind multi-admin approval (v_16,
    #: :class:`SpaceApprovalService`), so it is never applied via a direct
    #: config forward. The host drops it here even if an old / forged client
    #: includes it; a remote admin changes it through the ``propose`` verb.
    #:
    #: ``gfs_servers`` (migration 0093) is absent too, and ``update_config``
    #: takes no such keyword: which GFSs list the space — and so where every
    #: member publishes — is the OWNER's choice alone, and this path runs AS
    #: the owner, so its owner gates are no defence.
    _REMOTE_CONFIG_FIELDS = frozenset(
        {
            "name",
            "description",
            "emoji",
            "features",
            "join_mode",
            "retention_days",
            "retention_exempt_types",
            "about_markdown",
            "bot_enabled",
            "category",
            "allow_here_mention",
        }
    )

    #: The admin actions a remote household may forward (the gate / approval
    #: substrate only makes sense for these; anything else is dropped at the
    #: door so no phantom owner-approval is ever enqueued).
    _FORWARDABLE_ADMIN_ACTIONS = frozenset(
        {
            "update_config",
            "archive",
            "unarchive",
            "ban",
            "unban",
            "invite",
            _SET_MEMBER_ROLE,
        }
    )

    async def apply_remote_admin_action(
        self,
        space_id: str,
        *,
        actor_instance_id: str,
        actor_user_id: str,
        action: str,
        params: dict | None = None,
    ) -> RemoteAdminOutcome:
        """Host-side gate for ``SPACE_REMOTE_ADMIN_ACTION`` (v_15+).

        Generalises :meth:`apply_remote_admin_kick`: the §24.11 pipeline
        already verified the envelope signature, so this validates the
        actor's *role* in ``space_remote_members.role`` and, if the actor
        is an admin, decides whether to run the action **now** or hold it
        for the owner.

        The decision is the space's ``delegated_admin_authority`` opt-in:

        * **ON** → run the real host-side admin method **as the owner**
          immediately (returns :attr:`RemoteAdminOutcome.EXECUTED`); the
          result federates back to every member through the normal
          outbounds (``SPACE_CONFIG_CHANGED`` etc.).
        * **OFF** (default, least-privilege) → do NOT execute; return
          :attr:`RemoteAdminOutcome.NEEDS_OWNER_APPROVAL` so the caller
          can enqueue an owner-approval (the enqueue is a later task).

        Scope is admin-level mutations only: ``update_config``,
        ``archive`` / ``unarchive``, ``ban`` / ``unban``, ``invite`` and
        ``set_member_role`` (v_47). A role change is validated here with the
        host's own roster BEFORE it can be held for approval or run
        (:meth:`_validate_forwarded_role_change`) — under the actor's own
        seat role, never the owner's, so the matrix still caps a remote admin
        at member ↔ moderator. Owner-only actions (dissolve,
        transfer-ownership, granting admin) are NOT forwardable. Unknown actions,
        unauthenticated actors, and spaces not hosted here are silently
        dropped (:attr:`RemoteAdminOutcome.DROPPED`) — no differential
        errors, same posture as the kick path (the most likely cause is a
        promotion that's since been revoked).
        """
        if self._remote_members is None:
            log.warning(
                "apply_remote_admin_action: federation not attached; dropping",
            )
            return RemoteAdminOutcome.DROPPED
        space = await self._spaces.get(space_id)
        if space is None:
            log.debug(
                "apply_remote_admin_action: unknown space=%s — dropping",
                space_id,
            )
            return RemoteAdminOutcome.DROPPED
        if (
            self._own_instance_id is None
            or space.owner_instance_id != self._own_instance_id
        ):
            log.debug(
                "apply_remote_admin_action: space=%s not hosted here — dropping",
                space_id,
            )
            return RemoteAdminOutcome.DROPPED
        actor = await self._remote_members.get(
            space_id,
            actor_instance_id,
            actor_user_id,
        )
        # D9 (v_77): a remote moderator may forward an edit of the games list
        # — and nothing else; the same delegation / owner-approval rule as an
        # admin's forwarded edit applies below.
        games_list_edit = (
            actor is not None
            and actor.role == SpaceRole.MODERATOR
            and action == "update_config"
            and _forwarded_games_list_only(params)
        )
        if not games_list_edit and (actor is None or actor.role != SpaceRole.ADMIN):
            log.info(
                "apply_remote_admin_action: actor %s@%s not an admin "
                "of space=%s — dropping",
                actor_user_id,
                actor_instance_id,
                space_id,
            )
            return RemoteAdminOutcome.DROPPED
        if action not in self._FORWARDABLE_ADMIN_ACTIONS:
            log.info(
                "apply_remote_admin_action: unknown action=%r for space=%s — dropping",
                action,
                space_id,
            )
            return RemoteAdminOutcome.DROPPED
        if (
            action == _SET_MEMBER_ROLE
            and await self._validate_forwarded_role_change(
                space, actor.role, params or {}
            )
            is None
        ):
            # Refused under the host's view — never queued for the owner,
            # so no phantom approval for a change the matrix forbids.
            return RemoteAdminOutcome.DROPPED
        if not space.features.delegated_admin_authority:
            log.info(
                "apply_remote_admin_action: delegation OFF for space=%s — "
                "holding action=%r for owner approval",
                space_id,
                action,
            )
            return RemoteAdminOutcome.NEEDS_OWNER_APPROVAL
        try:
            await self._run_admin_action(
                space,
                space.owner_username,
                action,
                params or {},
                actor_instance_id=actor_instance_id,
                actor_user_id=actor_user_id,
            )
        except SpacePermissionError as exc:
            # Refused for the forwarding admin (e.g. lifting the owner's
            # ban, P7b) — dropped like any other refusal here.
            log.info(
                "apply_remote_admin_action: %r for space=%s from %s@%s refused: %s",
                action,
                space_id,
                actor_user_id,
                actor_instance_id,
                exc,
            )
            return RemoteAdminOutcome.DROPPED
        return RemoteAdminOutcome.EXECUTED

    async def apply_approved_admin_action(
        self,
        space_id: str,
        *,
        action: str,
        params: dict | None = None,
        actor_instance_id: str = "",
        actor_user_id: str = "",
    ) -> None:
        """Execute a previously owner-approved forwarded admin action as the owner.

        The owner-approval gate has already passed; this just re-validates the
        space is still hosted here and runs the action (same path as the
        delegation-ON case). ``actor_*`` name the forwarding admin — a
        ``set_member_role`` re-checks that seat at execution time.
        """
        space = await self._spaces.get(space_id)
        if space is None:
            return
        if (
            self._own_instance_id is None
            or space.owner_instance_id != self._own_instance_id
        ):
            return
        await self._run_admin_action(
            space,
            space.owner_username,
            action,
            params or {},
            actor_instance_id=actor_instance_id,
            actor_user_id=actor_user_id,
            owner_approved=True,
        )

    async def _run_admin_action(
        self,
        space: Space,
        owner_username: str,
        action: str,
        params: dict,
        *,
        actor_instance_id: str = "",
        actor_user_id: str = "",
        owner_approved: bool = False,
    ) -> None:
        """Run a forwarded admin action as the owner. The actor-role gate and
        the delegation/approval decision have already passed. A ban / unban
        is judged and recorded for the forwarding admin
        (``actor_user_id``) unless the owner approved it (then it is the
        owner's own)."""
        space_id = space.id
        owner = owner_username
        p = params
        on_behalf_of = None if owner_approved else (actor_user_id or None)
        match action:
            case "update_config":
                kwargs = {k: v for k, v in p.items() if k in self._REMOTE_CONFIG_FIELDS}
                if kwargs.get("retention_exempt_types") is not None:
                    # Lenient on the wire: drop a value we don't know (a newer
                    # peer's post type, garbage) rather than fail the edit. A
                    # null stays null ("leave the stored list alone").
                    kwargs["retention_exempt_types"] = normalize_retention_exempt_types(
                        kwargs["retention_exempt_types"]
                    )
                feats = kwargs.get("features")
                if feats is not None:
                    # A forwarded edit is an EDIT of an existing space, so an
                    # absent key means "leave it alone" — merge onto the
                    # space's current features rather than the class defaults
                    # (which would reset every key the forwarder didn't send).
                    new_features = SpaceFeatures.from_wire_dict(
                        feats,
                        defaults=space.features,
                    )
                    # Two flags are OWNER-ONLY and a remote-forwarded config
                    # edit must never change either — this runs AS THE OWNER, so
                    # the ``_require_owner`` gates inside ``update_config`` pass
                    # trivially and are no defence here. Pin both to the space's
                    # current value regardless of the wire:
                    #
                    # * ``delegated_admin_authority`` — otherwise an approved /
                    #   self-authorized edit could grant or revoke delegation
                    #   itself.
                    # * ``allow_subscribers`` — otherwise a delegated remote
                    #   admin could expose the space's content to every stranger
                    #   on a connection server (or withdraw it), which is the
                    #   owner's call alone.
                    #
                    # * ``private_gfs`` — whether a private space uses a
                    #   connection server at all, likewise.
                    kwargs["features"] = replace(
                        new_features,
                        delegated_admin_authority=(
                            space.features.delegated_admin_authority
                        ),
                        allow_subscribers=space.features.allow_subscribers,
                        private_gfs=space.features.private_gfs,
                    )
                # The host re-runs the PEERS_TOO_OLD check with its own view
                # of the member households (the forwarder may not be paired
                # with all of them) — unless the forwarding admin already
                # chose "apply anyway".
                try:
                    await self.update_config(
                        space_id,
                        actor_username=owner,
                        force=p.get("force") is True,
                        **kwargs,
                    )
                except PeersTooOldError as exc:
                    # Apply the rest of the edit; keep every access level as
                    # it is. The forwarding admin sees the outcome in the
                    # config broadcast that follows (their stub mirrors the
                    # host), and their SPA said the host decides.
                    log.warning(
                        "forwarded config edit for space %s: raised access "
                        "level not applied — member households too old to "
                        "enforce it (%s); applying the rest",
                        space_id,
                        ", ".join(str(h.get("instance_id")) for h in exc.households),
                    )
                    kwargs["features"] = replace(
                        kwargs["features"],
                        **{
                            f"{f}_access": space.features.access_level(f)
                            for f in ACCESS_FEATURES
                        },
                    )
                    await self.update_config(space_id, actor_username=owner, **kwargs)
            case "archive":
                await self.archive_space(space_id, actor_username=owner)
            case "unarchive":
                await self.unarchive_space(space_id, actor_username=owner)
            case "ban":
                target_id = str(p.get("user_id") or "")
                reason = p.get("reason")
                household = str(p.get("instance_id") or "")
                if household and not target_id:
                    # P7b — a household ban (never on the owner household:
                    # ``ban_household`` refuses it).
                    await self.ban_household(
                        space_id,
                        actor_username=owner,
                        instance_id=household,
                        reason=reason if isinstance(reason, str) else None,
                        on_behalf_of=on_behalf_of,
                    )
                    return
                if not target_id:
                    return
                await self.ban(
                    space_id,
                    actor_username=owner,
                    user_id=target_id,
                    reason=reason if isinstance(reason, str) else None,
                    on_behalf_of=on_behalf_of,
                )
            case "unban":
                target_id = str(p.get("user_id") or "")
                household = str(p.get("instance_id") or "")
                if household and not target_id:
                    await self.unban_household(
                        space_id,
                        actor_username=owner,
                        instance_id=household,
                        on_behalf_of=on_behalf_of,
                    )
                    return
                if not target_id:
                    return
                await self.unban(
                    space_id,
                    actor_username=owner,
                    user_id=target_id,
                    on_behalf_of=on_behalf_of,
                )
            case "invite":
                invitee_instance_id = str(p.get("invitee_instance_id") or "")
                invitee_user_id = str(p.get("invitee_user_id") or "")
                if not invitee_instance_id or not invitee_user_id:
                    return
                # Run AS OWNER (is_owner_host True) → invite_remote_user mints
                # directly and never re-enters the OFF forward branch, so no loop.
                await self.invite_remote_user(
                    space.id,
                    actor_username=owner,
                    invitee_instance_id=invitee_instance_id,
                    invitee_user_id=invitee_user_id,
                )
            case "set_member_role":
                # NOT run as the owner: the matrix is evaluated for the
                # forwarding admin's live seat, so an owner approval can't
                # widen what that admin may do.
                await self._apply_forwarded_role_change(
                    space,
                    actor_instance_id=actor_instance_id,
                    actor_user_id=actor_user_id,
                    params=p,
                )
            case _:
                log.info(
                    "apply_remote_admin_action: unknown action=%r for "
                    "space=%s — dropping",
                    action,
                    space_id,
                )

    async def set_remote_member_role(
        self,
        space_id: str,
        *,
        actor_username: str,
        instance_id: str,
        user_id: str,
        role: str,
    ) -> bool:
        """Cross-household role change (#114, PR #434; moderator v_41).

        Same matrix as :meth:`set_role` (:func:`role_change_allowed`): the
        owner sets ``admin`` / ``moderator`` / ``member``, an admin moves a
        target only between ``member`` and ``moderator``. Updates the
        host's ``space_remote_members.role`` and broadcasts
        ``SPACE_MEMBER_ROLE_CHANGED`` to every member household so each
        household's local view of the roster stays in sync — households
        below v_41 get ``role: "member"`` for a moderator, since they drop a
        role they don't know (a demoted admin would otherwise stay admin
        there).

        Promoting to ``moderator`` a user whose HOME household is below
        v_41 is refused: their own household could not store the seat, so
        they would hold an authority they can't see or use.

        Owner role is not assignable to a remote member — ownership
        carries local-only privileges (dissolve, ownership transfer)
        that can't sensibly cross households.

        On a member household the change is forwarded to the host (v_47,
        :meth:`_forward_role_change`) and ``True`` is returned; the host
        re-checks it (including the moderator floor) with its own data.
        ``False`` when applied here (or a no-op).
        """
        if self._federation is None or self._remote_members is None:
            raise RuntimeError("federation not attached")
        if role not in _REMOTE_ASSIGNABLE_ROLES:
            raise ValueError(
                "remote member role must be 'admin', 'moderator' or 'member', "
                f"got {role!r}",
            )
        space = await self._require_space(space_id)
        actor = await self._require_admin_or_owner(space, actor_username)
        target = await self._remote_members.get(space_id, instance_id, user_id)
        if target is None:
            raise NotFoundError(
                f"remote member {user_id!r}@{instance_id!r} not found in {space_id!r}",
            )
        if target.role == role:
            return False
        self._check_role_change(actor.role, target.role, role)
        if self._hosted_elsewhere(space):
            # The owner sits on the host, mirrored here as a plain seat;
            # refuse here what the host would only drop in silence.
            if instance_id == space.owner_instance_id and user_id == (
                await self._spaces.get_owner_user_id(space_id)
            ):
                raise SpacePermissionError("cannot demote the owner")
            await self._forward_role_change(
                space,
                actor_username,
                instance_id=instance_id,
                user_id=user_id,
                from_role=target.role,
                role=role,
            )
            return True
        # ``space_member_supports``: a member household we are not paired
        # with (mesh, directory seat) is judged by the version it claimed as
        # a member — every member is equal whichever way it is reached.
        if (
            role == SpaceRole.MODERATOR
            and not await self._federation.space_member_supports(
                instance_id,
                min_version=FederationCapability.MIN_FOR_SPACE_MODERATOR_ROLE,
            )
        ):
            raise HouseholdUpgradeRequiredError(
                "this member's household must upgrade before they can be a moderator",
            )
        await self._apply_remote_role(space, target=target, role=role)
        return False

    async def _apply_remote_role(
        self,
        space: Space,
        *,
        target: SpaceRemoteMember,
        role: str,
    ) -> None:
        """Write a remote seat's new role on the host and federate it (the
        role broadcast, roster gossip, the delegated seed share on an admin
        promotion, the v_44 revocation on an admin demotion). Every check
        already passed — called by :meth:`set_remote_member_role` and the
        forwarded ``set_member_role`` path alike."""
        assert self._federation is not None and self._remote_members is not None
        space_id = space.id
        instance_id = target.instance_id
        user_id = target.user_id
        scope_before = (
            await self._writer_certs.entitlement_for_instance(space, instance_id)
            if self._writer_certs is not None
            else None
        )
        await self._remote_members.set_role(space_id, instance_id, user_id, role)
        evt = role_change_event_type(target.role, role)
        # A role change is a ROSTER mutation, not a config edit — it must NOT
        # advance config_sequence. The roster effect federates via
        # _emit_member_roster_gossip below (roster_sequence); the local bus
        # event carries the CURRENT config sequence unchanged.
        await self._bus.publish(
            SpaceConfigChanged(
                space_id=space_id,
                event_type=evt.value,
                payload={
                    "user_id": user_id,
                    "instance_id": instance_id,
                    "role": role,
                },
                sequence=space.config_sequence,
            )
        )
        role_payload = {
            "space_id": space_id,
            "user_id": user_id,
            "instance_id": instance_id,
            "role": role,
        }
        # v_41 — a pre-moderator household drops an unknown role on this
        # event, so it would keep whatever it held (an admin being demoted
        # to moderator would stay admin there). Send it the closest role it
        # knows that grants no more: ``member``.
        legacy = (
            {**role_payload, "role": SpaceRole.MEMBER.value}
            if role == SpaceRole.MODERATOR
            else None
        )
        broadcast = await self._federation.broadcast_to_space_members(
            space_id,
            FederationEventType.SPACE_MEMBER_ROLE_CHANGED,
            role_payload,
            legacy_payload=legacy,
            legacy_below=FederationCapability.MIN_FOR_SPACE_MODERATOR_ROLE,
        )
        # Only TERMINAL failures are worth a WARNING. A direct-peer failure
        # (``DELIVERY_ERROR_QUEUED``) was parked in the durable outbox by
        # ``send_event`` and redelivers on its own — the role change lands
        # late, not never. The mesh fan-out has NO outbox, so a mesh-only
        # member household we couldn't reach never gets this role change —
        # and the v_23 roster gossip right below does NOT rescue it: it rides
        # the same ``broadcast_to_space_members`` helper and fails for the
        # same peers. The local write genuinely succeeded, so the request
        # stays 200 rather than lying about it; a durable outbox for space
        # gossip is deliberately out of scope here. Until there is one, a
        # WARNING naming what did not propagate is the operator's only signal
        # that a remote member's role is now stale on its own household.
        terminal = broadcast.terminal_failures if broadcast is not None else ()
        if terminal:
            log.warning(
                "set_remote_member_role: space=%s role=%s for %s@%s did not "
                "reach %d/%d member household(s): %s — those households keep "
                "the old role until the next full sync (no outbox on the "
                "mesh path)",
                space_id,
                role,
                user_id,
                instance_id,
                len(terminal),
                broadcast.attempted,
                ", ".join(f"{r.instance_id}={r.error}" for r in terminal),
            )
        # v_23 — peer-replicate the role change as an authority-signed JOINED
        # gossip (doubles as the role upsert) so every member household's
        # roster converges, not just the witnesses of the legacy
        # SPACE_MEMBER_ROLE_CHANGED broadcast above.
        await self._emit_member_roster_gossip(
            space,
            user_id=user_id,
            instance_id=instance_id,
            display_name=target.display_name,
            user_pk=target.user_pk,
            role=role,
            tombstoned=False,
        )
        # v_49 — a change that alters the household's write / comment rights.
        # Weaker (write → comment, any → none): rotate the content key, so
        # the cert it already holds dies with the epoch and every household
        # gets a fresh one at its current scope. Stronger (a follower made a
        # member): re-deliver its cert at the new scope, alone, to that one
        # household (:meth:`_send_credentials`). No rotation for a promotion.
        # An admin seat that ended where the v_44 authority rotation will run
        # (delegation on, or a seed shared at the current key epoch) — that
        # rotation rotates the content key itself, so the scope rotation is
        # deferred to it (one epoch, not two) and checked afterwards.
        admin_ended = target.role == SpaceRole.ADMIN and role != SpaceRole.ADMIN
        follows = admin_ended and await self._authority_rotation_follows(
            space, instance_id
        )
        deferred = follows and await self._writer_scope_weakened(
            space_id, instance_id, scope_before
        )
        if (
            not await self.rotate_if_writer_scope_weakened(
                space_id,
                instance_id,
                scope_before,
                authority_rotation_follows=follows,
            )
            and self._writer_certs is not None
            and (
                await self._writer_certs.entitlement_for_instance(space, instance_id)
                != scope_before
            )
        ):
            await self._send_credentials(space_id, instance_id)
        # Delegated-admin authority (v_22): when the owner has opted in and
        # this newly-promoted remote member is an ADMIN, ship the space's
        # Ed25519 signing seed to that admin's household so it can sign
        # space-authority events with the owner offline. Owner-only (the
        # local set_role path needs no share — a local admin's household
        # already holds the seed) and gated on the recipient's capability.
        if (
            role == SpaceRole.ADMIN
            and space.features.delegated_admin_authority
            and space.owner_instance_id == self._own_instance_id
        ):
            await self.share_admin_signing_seed(space, instance_id=instance_id)
        if admin_ended:
            # v_44 — an admin seat just ended. If it was that household's
            # last one, the rotation service retires the authority key the
            # household may hold (callers only reach here on the host).
            await self._publish_admin_revoked(space_id, instance_id, deferred=deferred)

    # ── Per-space profile (§4.1.6) ─────────────────────────────────────

    async def update_member_profile(
        self,
        space_id: str,
        user_id: str,
        *,
        actor_user_id: str,
        space_display_name: str | None | object = _UNSET_MEMBER_PROFILE,
    ) -> SpaceMember:
        """Patch member display-name override. Picture mutations go
        through :meth:`set_member_picture` / :meth:`clear_member_picture`.
        Only the member themselves or a space admin may patch."""
        member = await self._spaces.get_member(space_id, user_id)
        if member is None:
            raise NotFoundError(f"user {user_id!r} is not a member")
        await self._require_self_or_space_admin(
            space_id,
            member=member,
            actor_user_id=actor_user_id,
        )
        if space_display_name is not _UNSET_MEMBER_PROFILE:
            raw: str | None = space_display_name  # type: ignore[assignment]
            next_name = (raw.strip() if raw else None) or None
            await self._spaces.set_member_profile(
                space_id,
                user_id,
                space_display_name=next_name,
                picture_hash=member.picture_hash,
            )
            member = replace(member, space_display_name=next_name)
        await self._bus.publish(
            SpaceMemberProfileUpdated(
                space_id=space_id,
                user_id=user_id,
                space_display_name=member.space_display_name,
                picture_hash=member.picture_hash,
            )
        )
        return member

    async def set_member_picture(
        self,
        space_id: str,
        user_id: str,
        *,
        actor_user_id: str,
        raw_bytes: bytes,
    ) -> SpaceMember:
        if self._pictures is None:
            raise RuntimeError("profile picture repo not attached")
        member = await self._spaces.get_member(space_id, user_id)
        if member is None:
            raise NotFoundError(f"user {user_id!r} is not a member")
        await self._require_self_or_space_admin(
            space_id,
            member=member,
            actor_user_id=actor_user_id,
        )
        webp, hash_ = await normalize_profile_picture(raw_bytes)
        await self._pictures.set_member_picture(
            space_id,
            user_id,
            bytes_webp=webp,
            hash=hash_,
            width=PROFILE_PICTURE_MAX_DIMENSION,
            height=PROFILE_PICTURE_MAX_DIMENSION,
        )
        await self._spaces.set_member_profile(
            space_id,
            user_id,
            space_display_name=member.space_display_name,
            picture_hash=hash_,
        )
        updated = replace(member, picture_hash=hash_)
        await self._bus.publish(
            SpaceMemberProfileUpdated(
                space_id=space_id,
                user_id=user_id,
                space_display_name=updated.space_display_name,
                picture_hash=hash_,
                picture_webp=webp,
            )
        )
        return updated

    async def clear_member_picture(
        self,
        space_id: str,
        user_id: str,
        *,
        actor_user_id: str,
    ) -> SpaceMember:
        if self._pictures is None:
            raise RuntimeError("profile picture repo not attached")
        member = await self._spaces.get_member(space_id, user_id)
        if member is None:
            raise NotFoundError(f"user {user_id!r} is not a member")
        await self._require_self_or_space_admin(
            space_id,
            member=member,
            actor_user_id=actor_user_id,
        )
        await self._pictures.clear_member_picture(space_id, user_id)
        await self._spaces.set_member_profile(
            space_id,
            user_id,
            space_display_name=member.space_display_name,
            picture_hash=None,
        )
        updated = replace(member, picture_hash=None)
        await self._bus.publish(
            SpaceMemberProfileUpdated(
                space_id=space_id,
                user_id=user_id,
                space_display_name=updated.space_display_name,
                picture_hash=None,
            )
        )
        return updated

    async def _require_self_or_space_admin(
        self,
        space_id: str,
        *,
        member: SpaceMember,
        actor_user_id: str,
    ) -> None:
        if member.user_id == actor_user_id:
            return
        actor = await self._spaces.get_member(space_id, actor_user_id)
        if actor is None or actor.role not in SETTINGS_AUTHORITY_ROLES:
            raise PermissionError(
                "only the member or a space admin may change this profile",
            )

    async def transfer_ownership(
        self,
        space_id: str,
        *,
        actor_username: str,
        to_user_id: str,
    ) -> None:
        """Hand the space to another member of THIS household (§23.48).

        Ownership is a user inside the owner household: the space
        authority key, the owner statement and the signed GFS list belong
        to ``owner_instance_id`` and do not move, so the new owner must be
        a local member (a remote seat is refused, not silently 404'd).
        The outgoing owner stays on as admin.
        """
        space = await self._require_space(space_id)
        outgoing = await self._require_owner(space, actor_username)
        self._require_hosted_here(space)
        if to_user_id == outgoing.user_id:
            raise OwnerTransferSelfError()
        new_owner_user = await self._check_new_owner(space, to_user_id)
        await self._move_ownership(
            space,
            outgoing_user_id=outgoing.user_id,
            outgoing_role=SpaceRole.ADMIN,
            new_owner_user_id=to_user_id,
            new_owner_username=new_owner_user.username,
        )

    async def reassign_orphaned_ownership(
        self,
        space_id: str,
        *,
        actor_username: str,
        to_user_id: str,
    ) -> None:
        """A household admin hands a space whose owner is gone to another
        local member (§23.48).

        Only when the owner can't do it themselves: their account here is
        deactivated or deleted. While the owner is active they hand it over
        in the space's settings (409 ``OWNER_ACTIVE``). The same rules as a
        transfer apply to the new owner (a local full member, never a
        follower or someone from another household). The departed owner's
        seat, if it is still there, drops to a plain member — someone who
        left the household keeps no authority over the space.
        """
        actor = await self._actor_or_raise(actor_username)
        if not actor.is_admin:
            raise SpacePermissionError("household admin required")
        space = await self._require_space(space_id)
        self._require_hosted_here(space)
        owner = await self._users.get(space.owner_username)
        if owner is not None and owner.is_active():
            raise OwnerStillActiveError()
        new_owner_user = await self._check_new_owner(space, to_user_id)
        seats = await self._spaces.list_members(space_id)
        outgoing = next((m for m in seats if m.role == SpaceRole.OWNER), None)
        await self._move_ownership(
            space,
            outgoing_user_id=outgoing.user_id if outgoing is not None else None,
            outgoing_role=SpaceRole.MEMBER,
            new_owner_user_id=to_user_id,
            new_owner_username=new_owner_user.username,
        )

    async def ownership_candidates(
        self, space_id: str, *, actor_username: str
    ) -> tuple[bool, list[tuple[SpaceMember, User]]]:
        """For Admin › Spaces: whether the owner is still active here, and
        the local full members who could take the space over (household
        admins only)."""
        actor = await self._actor_or_raise(actor_username)
        if not actor.is_admin:
            raise SpacePermissionError("household admin required")
        space = await self._require_space(space_id)
        owner = await self._users.get(space.owner_username)
        owner_active = owner is not None and owner.is_active()
        out: list[tuple[SpaceMember, User]] = []
        for seat in await self._spaces.list_members(space_id):
            if seat.role in (SpaceRole.OWNER, SpaceRole.SUBSCRIBER):
                continue
            user = await self._users.get_by_user_id(seat.user_id)
            if user is not None and user.is_active():
                out.append((seat, user))
        return owner_active, out

    def _require_hosted_here(self, space: Space) -> None:
        """Fail closed: only the hosting household moves ownership (a
        stub's owner seat is never local)."""
        if space.owner_instance_id != self._own_instance_id:
            raise SpacePermissionError("ownership moves on the hosting household")

    async def _check_new_owner(self, space: Space, to_user_id: str) -> User:
        """The local account that may become ``space``'s owner, or the
        refusal: a member from another household, a follower, someone with
        no active local account, or a protected account for a public /
        global space."""
        new_owner_member = await self._spaces.get_member(space.id, to_user_id)
        if new_owner_member is None:
            if await self._live_remote_seat(space.id, to_user_id) is not None:
                raise OwnerTransferNotLocalError()
            raise NotFoundError(f"user {to_user_id!r} is not a member")
        if new_owner_member.role == SpaceRole.SUBSCRIBER:
            raise OwnerTransferFollowerError()
        if new_owner_member.role == SpaceRole.OWNER:
            raise OwnerTransferSelfError()
        new_owner_user = await self._users.get_by_user_id(to_user_id)
        if new_owner_user is None or not new_owner_user.is_active():
            # A seat without an active local account can't own anything.
            raise OwnerTransferNotLocalError()
        if space.space_type in PUBLIC_SPACE_TIERS and await self._is_protected(
            to_user_id
        ):
            # §CP.R: a protected account never owns a public / global space.
            raise SpacePermissionError(PROTECTED_OWNER_TRANSFER_DETAIL)
        return new_owner_user

    async def _move_ownership(
        self,
        space: Space,
        *,
        outgoing_user_id: str | None,
        outgoing_role: SpaceRole,
        new_owner_user_id: str,
        new_owner_username: str,
    ) -> None:
        """Swap the owner seat and tell every member household."""
        if outgoing_user_id is not None:
            await self._spaces.set_role(space.id, outgoing_user_id, outgoing_role)
        await self._spaces.set_role(space.id, new_owner_user_id, SpaceRole.OWNER)
        # ``save`` never rewrites the owner columns, so the owner name moves
        # through the dedicated write — the config change below ships it to
        # every member household.
        await self._spaces.record_owner_change(space.id, new_owner_username)
        sequence = await self._spaces.increment_config_sequence(space.id)
        await self._bus.publish(
            SpaceConfigChanged(
                space_id=space.id,
                event_type=SpaceConfigEventType.OWNERSHIP_TRANSFERRED.value,
                payload={"new_owner_user_id": new_owner_user_id},
                sequence=sequence,
            )
        )

    async def ban(
        self,
        space_id: str,
        *,
        actor_username: str,
        user_id: str,
        reason: str | None = None,
        on_behalf_of: str | None = None,
    ) -> None:
        """Ban a person. ``on_behalf_of`` names the remote admin whose
        forwarded action the host runs as the owner — recorded as the
        banner, so the owner's-ban rule (:meth:`_require_may_lift`) sees who
        really banned."""
        reason = reason[:MAX_BAN_REASON_CHARS] if reason else None
        space = await self._require_space(space_id)
        await self._require_admin_or_owner(space, actor_username)
        # Owner-offline-spaces epic (Phase 4b): a seed-holding delegated admin
        # on a remote-owned space with delegation ON bans LOCALLY +
        # authoritatively (the SPACE_MEMBER_LEFT gossip below is
        # space-authority-signed + the rekey runs for forward secrecy), instead
        # of forwarding to the offline owner. Delegation OFF / no seed → keep
        # the v_15 forward-to-host path (Phase 6 gates that behind approval).
        if not await self._executes_locally_as_delegated_admin(
            space
        ) and await self._forward_admin_action_if_remote(
            space, actor_username, "ban", {"user_id": user_id, "reason": reason}
        ):
            return
        await self._require_not_owner_household_person(
            space, user_id, on_behalf_of=on_behalf_of
        )
        target = await self._spaces.get_member(space_id, user_id)
        if target is not None and target.role == SpaceRole.OWNER:
            raise BanNotAllowedError("cannot ban the owner", target="person")
        actor = await self._users.get(actor_username)
        assert actor is not None
        remote_seat = (
            await self._live_remote_seat(space_id, user_id) if target is None else None
        )
        stale_seat = (
            await self._remote_members.get_including_tombstones(space_id, "", user_id)
            if target is None and remote_seat is None and self._remote_members
            else None
        )
        banned_by = on_behalf_of or actor.user_id
        await self._spaces.ban_member(
            space_id,
            user_id,
            banned_by=banned_by,
            reason=reason,
            owner_ban=banned_by == await self.owner_user_id(space),
        )
        await self._emit_ban(space, banned=True, user_id=user_id, banned_by=banned_by)
        if remote_seat is not None:
            # The banned user is seated on ANOTHER household. ``ban_member``
            # only drops a local ``space_members`` row, so without this the
            # remote seat — and, for an admin, its authority — would outlive
            # the ban. Take the full cross-household removal path: the seat
            # is tombstoned, the household told, the content key rotated
            # and (v_44) an admin household's authority key retired.
            await self._bus.publish(
                SpaceConfigChanged(
                    space_id=space_id,
                    event_type=SpaceConfigEventType.MEMBER_BANNED.value,
                    payload={"user_id": user_id, "reason": reason},
                    sequence=space.config_sequence,
                )
            )
            await self.remove_remote_member(
                space_id,
                actor_username=actor_username,
                instance_id=remote_seat.instance_id,
                user_id=user_id,
                banned=True,
            )
            return
        if stale_seat is not None:
            # The user's seat on another household is already a tombstone.
            # The ban still lands; the LEFT gossip names THAT household (not
            # ours), and an admin seat that ended without a rotation now gets
            # one (v_44). A follower's debt is read BEFORE the gossip: its
            # re-tombstone stamps ``removed_at`` now, after which every such
            # ban would look owed.
            follower_owed = (
                stale_seat.role == SpaceRole.SUBSCRIBER
                and await self.rotation_owed(space_id) is not None
            )
            await self._bus.publish(
                SpaceConfigChanged(
                    space_id=space_id,
                    event_type=SpaceConfigEventType.MEMBER_BANNED.value,
                    payload={"user_id": user_id, "reason": reason},
                    sequence=space.config_sequence,
                )
            )
            await self._emit_member_roster_gossip(
                space,
                user_id=user_id,
                instance_id=stale_seat.instance_id,
                display_name=stale_seat.display_name,
                user_pk=stale_seat.user_pk,
                role=stale_seat.role,
                tombstoned=True,
            )
            if (
                stale_seat.role == SpaceRole.ADMIN
                and space.owner_instance_id == self._own_instance_id
            ):
                await self._bus.publish(
                    SpaceAdminAuthorityRevoked(
                        space_id=space_id, instance_id=stale_seat.instance_id
                    )
                )
            elif follower_owed:
                # The space owes a rotation (this follower's leave, or another
                # follower's): a ban pays it now instead of at the sweep, so
                # a banned follower who left under the current key loses it
                # at once (v_96).
                await self._rotate_and_distribute_space_key(space_id)
            return
        # A ban is a ROSTER mutation, not a config edit — it must NOT advance
        # config_sequence. The removal federates via the LEFT gossip below
        # (roster_sequence); the local bus event carries the CURRENT config
        # sequence unchanged.
        await self._bus.publish(
            SpaceConfigChanged(
                space_id=space_id,
                event_type=SpaceConfigEventType.MEMBER_BANNED.value,
                payload={"user_id": user_id, "reason": reason},
                sequence=space.config_sequence,
            )
        )
        # v_23 — a ban is a removal: peer-replicate a LEFT gossip so every
        # member household tombstones the banned user in their roster.
        await self._emit_member_roster_gossip(
            space,
            user_id=user_id,
            instance_id=self._own_instance_id or "",
            display_name=None,
            user_pk=None,
            role=target.role if target is not None else SpaceRole.MEMBER,
            tombstoned=True,
        )
        if self._child_protection is not None:
            await self._child_protection.record_membership_change(
                user_id=user_id,
                space_id=space_id,
                action="blocked",
                actor_id=actor.user_id,
            )
        await self._rotate_and_distribute_space_key(space_id)

    async def ban_household(
        self,
        space_id: str,
        *,
        actor_username: str,
        instance_id: str,
        reason: str | None = None,
        on_behalf_of: str | None = None,
    ) -> None:
        """Ban a whole household from ``space_id`` (P7b): every person of
        it, members and followers alike, on every path.

        Owner / admin only (moderators keep content authority). Never the
        owner household nor our own. On a member household without the
        space seed the ban is forwarded to the host as the ``ban`` admin
        action naming the household (a host of this branch's version, else
        :class:`HostTooOldError`). Otherwise each live seat of the household
        is told, then the ban row lands (from then on every seating path and
        the §24.11 pipeline refuse the household), then the seats end the
        way a removal ends them (:meth:`_end_household_seats`, ONE rotation).
        """
        reason = reason[:MAX_BAN_REASON_CHARS] if reason else None
        space = await self._require_space(space_id)
        await self._require_admin_or_owner(space, actor_username)
        if (
            not instance_id
            or instance_id == self._own_instance_id
            or instance_id == space.owner_instance_id
        ):
            raise BanNotAllowedError(
                "this household cannot be banned", target="household"
            )
        if not await self._executes_locally_as_delegated_admin(space):
            await self._require_host_for_household_bans(space)
            if await self._forward_admin_action_if_remote(
                space,
                actor_username,
                "ban",
                {"instance_id": instance_id, "reason": reason},
            ):
                return
        # The row first: from here every seating path refuses the household,
        # so the seats listed next are all it will ever hold (no join or
        # follow slips in between). The direct notices are not ban-filtered,
        # so each seat is still told.
        actor = await self._users.get(actor_username)
        banned_by = on_behalf_of or (actor.user_id if actor is not None else None)
        await self._spaces.ban_household(
            space_id,
            instance_id,
            reason=reason,
            banned_by=banned_by,
            owner_ban=banned_by is not None
            and banned_by == await self.owner_user_id(space),
        )
        ending: list[SpaceRemoteMember] = (
            await self._remote_members.list_for_instance(
                space_id, instance_id, include_tombstoned=False
            )
            if self._remote_members is not None
            else []
        )
        if ending and self._federation is not None:
            for seat in ending:
                await self._tell_removed_household(space_id, instance_id, seat.user_id)
        await self._emit_ban(
            space, banned=True, instance_id=instance_id, banned_by=banned_by
        )
        await self._bus.publish(
            SpaceConfigChanged(
                space_id=space_id,
                event_type=SpaceConfigEventType.MEMBER_BANNED.value,
                payload={"instance_id": instance_id, "reason": reason},
                sequence=space.config_sequence,
            )
        )
        if ending:
            await self._end_household_seats(space, instance_id, ending)

    async def _end_household_seats(
        self,
        space: Space,
        instance_id: str,
        ending: list[SpaceRemoteMember],
    ) -> None:
        """A household ban's removal: end ``ending`` (the household's live
        seats, already told) with the steps a removal takes — tombstone,
        drop ``space_instances``, LEFT gossip, :class:`SpaceRemoteSeatEnded`
        — then ONE rotation (k person bans would rotate k times), retire an
        admin seat's authority on the owner, and last drop the §D2b seat."""
        assert self._remote_members is not None
        # Every live seat ends here, so the household is always left with
        # none (``_end_remote_seats``' answer is always True).
        await self._end_remote_seats(space, instance_id, ending)
        for seat in ending:
            await self._bus.publish(
                SpaceRemoteSeatEnded(
                    space_id=space.id, instance_id=instance_id, user_id=seat.user_id
                )
            )
        await self._rotate_and_distribute_space_key(space.id)
        if space.owner_instance_id == self._own_instance_id and any(
            seat.role == SpaceRole.ADMIN
            for seat in await self._remote_members.list_for_instance(
                space.id, instance_id, include_tombstoned=True
            )
        ):
            # An admin seat of the household — ending now, or one that ended
            # earlier without a rotation — retires its authority here.
            await self._bus.publish(
                SpaceAdminAuthorityRevoked(space_id=space.id, instance_id=instance_id)
            )
        await self.revoke_space_session_if_orphaned(instance_id)

    async def unban_household(
        self,
        space_id: str,
        *,
        actor_username: str,
        instance_id: str,
        on_behalf_of: str | None = None,
    ) -> None:
        """Lift a household ban (P7b). Re-seats nobody: its people join
        again through any path, like after a person's unban. Only the owner
        lifts the owner's ban (:meth:`_require_may_lift`)."""
        space = await self._require_space(space_id)
        member = await self._require_admin_or_owner(space, actor_username)
        if not await self._executes_locally_as_delegated_admin(space):
            await self._require_host_for_household_bans(space)
            if await self._forward_admin_action_if_remote(
                space, actor_username, "unban", {"instance_id": instance_id}
            ):
                return
        await self._require_may_lift(
            space,
            lifter=on_behalf_of or member.user_id,
            banner=await self._spaces.ban_banned_by(space_id, instance_id=instance_id),
        )
        await self._spaces.unban_household(space_id, instance_id)
        await self._emit_ban(space, banned=False, instance_id=instance_id)
        await self._bus.publish(
            SpaceConfigChanged(
                space_id=space_id,
                event_type=SpaceConfigEventType.MEMBER_UNBANNED.value,
                payload={"instance_id": instance_id},
                sequence=space.config_sequence,
            )
        )

    async def _require_not_owner_household_person(
        self, space: Space, user_id: str, *, on_behalf_of: str | None
    ) -> None:
        """Only the owner household decides about its own people's bans (P7b
        Fable re-review I-A / M-a): a remote admin's forwarded ban / unban
        run here on the owner (``on_behalf_of``), or a seed-holding admin
        household acting locally, never names the owner or a person of the
        owner household. The owner household's own admins may."""
        if not self._hosted_elsewhere(space):
            if on_behalf_of is None:
                return
            ours = await self._users.get_by_user_id(user_id) is not None
        else:
            ours = await touches_owner_household(
                self._spaces, self._remote_members, space, user_id=user_id
            )
        if ours or user_id == await self.owner_user_id(space):
            raise BanNotAllowedError(
                "only the owner household decides about its own people",
                target="person",
            )

    async def _require_may_lift(
        self, space: Space, *, lifter: str, banner: str | None
    ) -> None:
        """Only the owner lifts the owner's ban (P7b review finding 5): an
        admin may lift an admin's ban or one whose banner is unknown, never
        one the owner made."""
        if not banner:
            return
        if await self.ban_made_by_owner(space, banner) and lifter != banner:
            raise OwnerBanError()

    async def ban_made_by_owner(self, space: Space, banned_by: str | None) -> bool:
        """Whether a ban whose banner is ``banned_by`` is the owner's — only
        the owner lifts it. An unknown banner (or owner) is not."""
        if not banned_by:
            return False
        owner = await self.owner_user_id(space)
        return owner is not None and banned_by == owner

    async def banned_household_of(self, space_id: str, user_id: str) -> str | None:
        """The household of a banned person, so an admin can ban that whole
        household from the ban list (owner decision B): the seat they held
        here (a tombstone too), else what this household knows of them;
        ``None`` for one of our own people or someone unknown."""
        if self._remote_members is not None:
            seat = await self._remote_members.get_including_tombstones(
                space_id, "", user_id
            )
            if seat is not None:
                return seat.instance_id
        remote = await self._users.get_remote(user_id)
        return remote.instance_id if remote is not None else None

    async def _require_host_for_household_bans(self, space: Space) -> None:
        """A household ban forwarded to a host that predates it would be
        dropped there (no ``user_id``): refuse up front instead."""
        host = space.owner_instance_id
        if (
            host
            and host != self._own_instance_id
            and self._federation is not None
            and not await self._federation.peer_supports(
                host, min_version=FederationCapability.MIN_FOR_SUBSCRIBER_SEATS
            )
        ):
            raise HostTooOldError(host, feature="ban")

    async def _emit_ban(
        self,
        space: Space,
        *,
        banned: bool,
        user_id: str | None = None,
        instance_id: str | None = None,
        banned_by: str | None = None,
    ) -> None:
        """Tell every member household of a ban / unban (P7b), signed with
        the space authority seed, so the owner and every admin household
        hold the same list for their seating paths (leak L1) and members
        drop a lifted ban (leak L2). Same audience as the LEFT gossip a ban
        already sends; the banned household is no longer listed. Only to
        households at the follower-seats version (older ones keep the
        catch-up ``bans`` stream). Best effort: no seed, nothing sent."""
        if self._federation is None:
            return
        try:
            seed = await self.ensure_space_seed(space.id)
        except Exception:
            log.exception("ban event: ensure_space_seed failed for %s", space.id)
            return
        if seed is None:
            return
        event_type, payload = signed_ban_event(
            space.id,
            banned=banned,
            seed=seed,
            user_id=user_id,
            instance_id=instance_id,
            banned_by=banned_by,
        )
        try:
            await self._federation.broadcast_to_space_members(
                space.id,
                event_type,
                payload,
                min_proto_version=FederationCapability.MIN_FOR_SUBSCRIBER_SEATS,
            )
        except Exception:
            log.exception("ban event: broadcast failed for %s", space.id)

    async def _live_remote_seat(self, space_id: str, user_id: str):
        """The live remote seat ``user_id`` holds in ``space_id``, if any."""
        if self._remote_members is None:
            return None
        return next(
            (
                r
                for r in await self._remote_members.list_for_space(space_id)
                if r.user_id == user_id
            ),
            None,
        )

    async def unban(
        self,
        space_id: str,
        *,
        actor_username: str,
        user_id: str,
        on_behalf_of: str | None = None,
    ) -> None:
        space = await self._require_space(space_id)
        member = await self._require_admin_or_owner(space, actor_username)
        if await self._forward_admin_action_if_remote(
            space, actor_username, "unban", {"user_id": user_id}
        ):
            return
        await self._require_not_owner_household_person(
            space, user_id, on_behalf_of=on_behalf_of
        )
        await self._require_may_lift(
            space,
            lifter=on_behalf_of or member.user_id,
            banner=await self._spaces.ban_banned_by(space_id, user_id=user_id),
        )
        await self._spaces.unban_member(space_id, user_id)
        await self._emit_ban(space, banned=False, user_id=user_id)
        # Unban re-adds no membership; it reaches every member household as
        # a signed SPACE_MEMBER_UNBANNED (``_emit_ban``, P7b). It is a ROSTER /
        # moderation event, not a config edit — it must NOT advance
        # config_sequence, and it isn't federated as config (see
        # SpaceConfigOutbound._ROSTER_EVENT_TYPES). The local bus event still
        # fires for realtime/UI, carrying the CURRENT config sequence.
        await self._bus.publish(
            SpaceConfigChanged(
                space_id=space_id,
                event_type=SpaceConfigEventType.MEMBER_UNBANNED.value,
                payload={"user_id": user_id},
                sequence=space.config_sequence,
            )
        )

    # ── Invites / join requests ────────────────────────────────────────

    async def create_invite_token(
        self,
        space_id: str,
        *,
        actor_username: str,
        uses: int = 1,
        ttl_seconds: int | None = DEFAULT_INVITE_TOKEN_TTL_SECONDS,
        role: str = SpaceRole.MEMBER.value,
        via: str | None = None,
    ) -> str:
        """Mint a shareable invite token for ``space_id``.

        Thin wrapper over :meth:`create_invite_link` for callers that
        only want the bearer credential (the §D1b remote invite, the §D2
        join-request approval, and every existing test).

        ``ttl_seconds`` is a lifetime rather than an absolute
        ``expires_at`` on purpose: the expiry is anchored on *our* clock,
        so a wrong client clock can't mint a token that outlives its
        intent. An explicit ``None`` restores the historical
        never-expires behaviour; omitting it takes
        :data:`DEFAULT_INVITE_TOKEN_TTL_SECONDS`.
        """
        link = await self.create_invite_link(
            space_id,
            actor_username=actor_username,
            uses=uses,
            ttl_seconds=ttl_seconds,
            role=role,
            via=via,
        )
        return str(link["token"])

    async def create_invite_link(
        self,
        space_id: str,
        *,
        actor_username: str,
        uses: int = 1,
        ttl_seconds: int | None = DEFAULT_INVITE_TOKEN_TTL_SECONDS,
        role: str = SpaceRole.MEMBER.value,
        publish_to_gfs: str | None = None,
        via: str | None = None,
    ) -> dict:
        """Mint an invite link — the token, the seat it grants, the code.

        ``role`` is the seat the redeemer lands in and is decided HERE,
        by the issuer, and stored on the row. The redeemer never gets to
        ask for it (see the 0053 migration header). Who may mint what:

        * admin **or** owner → ``member`` / ``subscriber`` / ``moderator``
          (the moderator seat mirrors who may promote to it,
          :func:`role_change_allowed`);
        * **owner only** → ``admin``. An admin must not be able to clone
          their own privilege, so this re-checks with
          :meth:`_require_owner`.
        * ``owner`` is never mintable — ownership moves only through
          :meth:`transfer_ownership`.
        * on a member household's stub the same local checks run, then the
          mint is **forwarded to the host** (v_52,
          :mod:`~socialhome.federation.invite_link_forward`), which re-decides
          it against its own roster, mints the token in ITS table (every
          redeem consumes it there), publishes to its own connection server
          and hands the link back — see :meth:`handle_forwarded_invite_action`.

        A ``subscriber`` link works regardless of any
        "strangers may subscribe" space flag: that flag governs people
        who walked up on their own, while an explicit invite is the
        owner deciding otherwise for one named link. (That flag does not
        exist on this branch yet; this seat deliberately does not consult
        it when it lands.)

        ``publish_to_gfs`` parks the link's blob on one connection
        server's bulletin board and returns its public ``url``. Mint is
        **publish-first**: the token string is minted, sealed into the
        blob, published, and only then persisted. A publish failure
        therefore leaves no local row — the owner is told the link does
        not exist rather than being shown one in the list that resolves
        to nothing. The inverse ordering's failure mode (a blob on a
        server with no local row) is inert: the redeem denies on an
        unknown token and the server sweeps the blob at expiry.

        ``ttl_seconds`` bounds the link's life from *now*; an explicit
        ``None`` means it never expires and only ``uses`` limits it.
        (The HTTP layer additionally accepts ``0`` for "never", because
        that is what the SPA's picker sends — see
        ``routes.spaces.SpaceInviteTokenView``.)

        ``via`` is the link's type (migration 0079), stored on the row:
        ``"gfs"`` — redeemable through the connection-server relay by a
        household that never met us (the code carries our key-wrap key);
        ``"internal"`` — paired / mesh households only, never touching a
        connection server. Omitted: ``"internal"`` on a PRIVATE space whose
        owner has ``private_gfs`` OFF, ``"gfs"`` otherwise (today's link). A
        ``"gfs"`` link on a private space with the option OFF raises
        :class:`PrivateGfsOffError`; an internal link is never published.
        """
        space = await self._require_space(space_id)
        seat = self._parse_invite_seat(role)
        issuer = await self._require_admin_or_owner(space, actor_username)
        self._check_invite_seat(issuer.role, seat)
        if via is not None and via not in INVITE_VIAS:
            raise ValueError("via must be 'gfs' or 'internal'")
        if via == INVITE_VIA_INTERNAL and publish_to_gfs:
            raise ValueError("a local invite link is never published to a GFS")
        actor = await self._users.get(actor_username)
        assert actor is not None
        if self._hosted_elsewhere(space):
            if publish_to_gfs:
                # The host decides again; refused here before anything ships.
                _require_link_publishable(space)
            return await self._forward_invite_link(
                space,
                actor_user_id=actor.user_id,
                seat=seat,
                uses=uses,
                ttl_seconds=ttl_seconds,
                via=via,
                publish_to_gfs=publish_to_gfs,
            )
        link_via = self._resolve_invite_via(space, via)
        return await self._mint_invite_link(
            space,
            created_by=actor.user_id,
            seat=seat,
            uses=uses,
            ttl_seconds=ttl_seconds,
            link_via=link_via,
            publish_to_gfs=publish_to_gfs,
        )

    @staticmethod
    def _parse_invite_seat(role: str) -> SpaceRole:
        """The seat ``role`` names, if an invite link may grant it
        (``INVITE_LINK_ROLES``); ``ValueError`` (422) otherwise."""
        try:
            seat = SpaceRole(role)
        except ValueError:
            raise ValueError(
                f"unknown invite role {role!r}: {INVITE_ROLE_ERROR}"
            ) from None
        if seat.value not in INVITE_LINK_ROLES:
            # ``owner`` — ownership moves only through transfer_ownership.
            raise ValueError(f"{seat.value} cannot be granted by an invite link")
        return seat

    def _check_invite_seat(self, issuer_role: str, seat: SpaceRole) -> None:
        """May a seat holding ``issuer_role`` (already owner / admin) mint a
        link for ``seat``? Run by the minting household and again by the
        host on a forwarded mint."""
        if seat is SpaceRole.MODERATOR:
            # Mirrors who may PROMOTE to moderator (the owner, an admin —
            # ``role_change_allowed``), so a link can never grant a seat
            # its minter could not have granted by hand.
            self._check_role_change(issuer_role, SpaceRole.MEMBER, seat)
        if seat is SpaceRole.ADMIN and issuer_role != SpaceRole.OWNER:
            # An admin minting an admin link would be self-service
            # promotion by proxy. Only the owner delegates admin — and the
            # owner is never a remote seat, so no forwarded mint grants it.
            raise SpacePermissionError("owner required")

    async def _forward_invite_link(
        self,
        space: Space,
        *,
        actor_user_id: str,
        seat: SpaceRole,
        uses: int,
        ttl_seconds: int | None,
        via: str | None,
        publish_to_gfs: str | None,
    ) -> dict:
        """Mint on the host for a member household's admin (v_52) and return
        the host's link. The host re-decides every check with its own data;
        ``publish_to_gfs`` (one of OUR connection servers) travels as that
        server's URL and the host publishes to its own connection to it."""
        publish_gfs_url = (
            await self._gfs_base_url(publish_to_gfs) if publish_to_gfs else None
        )
        answer = await self._forward_invite_request(
            space,
            FORWARDED_INVITE_LINK_ACTION,
            actor_user_id=actor_user_id,
            params={
                "role": seat.value,
                "uses": max(1, int(uses)),
                "ttl_seconds": ttl_seconds,
                "via": via,
                "publish_gfs_url": publish_gfs_url,
            },
        )
        link = answer.get("link")
        if isinstance(link, dict) and link.get("token"):
            return link
        raise ValueError("the space's home household could not create this invite link")

    async def _forward_invite_request(
        self,
        space: Space,
        action: str,
        *,
        actor_user_id: str,
        params: dict,
    ) -> dict:
        """Send one forwarded invite-link ``action`` (v_52) to the space's host
        and return its answer, raising the local error for a refusal: the
        same responses a local mint / list / revoke gives."""
        host = space.owner_instance_id
        if not host:
            raise HostUnreachableError("", reason="unknown_host")
        if self._federation is None or self._invite_forwarder is None:
            raise RuntimeError("a forwarded invite link requires federation")
        if not await self._federation.peer_supports(
            host,
            min_version=FederationCapability.MIN_FOR_FORWARDED_INVITE_LINK,
        ):
            raise HostTooOldError(host, feature="invite_link")
        answer = await self._invite_forwarder.request(
            action,
            space_id=space.id,
            host_instance_id=host,
            actor_user_id=actor_user_id,
            own_instance_id=self._own_instance_id or "",
            params=params,
        )
        match answer.get("error"):
            case None:
                return answer
            case "forbidden":
                raise SpacePermissionError(
                    "The space's home household said no. Only the space's "
                    "admins can manage its invite links."
                )
            case "private_gfs_off":
                raise PrivateGfsOffError("this private space does not use the GFS")
            case "not_publishable":
                raise SpaceNotPublishableError()
            case "gfs_publish_failed":
                status = answer.get("gfs_status")
                raise GfsConnectionError(
                    "the space's home household could not publish the link to the GFS",
                    status=status
                    if isinstance(status, int) and not isinstance(status, bool)
                    else None,
                )
            case "gfs_not_paired":
                raise ValueError(
                    "the space's home household is not connected to that GFS"
                )
            case _:
                raise ValueError(
                    "the space's home household could not do this invite-link request"
                )

    async def handle_forwarded_invite_action(
        self,
        space_id: str,
        *,
        action: str,
        actor_instance_id: str,
        actor_user_id: str,
        params: dict,
    ) -> dict:
        """Host side of a forwarded invite-link request (v_52) — never raises.

        Answers ``{"link": …}`` (mint), ``{"links": […]}`` (list),
        ``{"revoked": True}`` (revoke), or ``{"error": code[, "gfs_status":
        n]}``. ``actor_instance_id`` is the §24.11-authenticated sender. The
        actor must hold a LIVE ``owner`` / ``admin`` seat from that household
        on our roster — exactly who may mint, list and revoke here — and every
        other rule runs here with our data. Never held for owner approval."""
        try:
            space = await self._spaces.get(space_id)
            if (
                space is None
                or self._own_instance_id is None
                or space.owner_instance_id != self._own_instance_id
                or self._remote_members is None
            ):
                return {"error": "forbidden"}
            actor = await self._remote_members.get(
                space_id, actor_instance_id, actor_user_id
            )
            if actor is None or actor.role not in SETTINGS_AUTHORITY_ROLES:
                log.info(
                    "forwarded %s: %s@%s holds no admin seat in space %s — refused",
                    action,
                    actor_user_id,
                    actor_instance_id,
                    space_id,
                )
                return {"error": "forbidden"}
            match action:
                case "create_invite_link":
                    answer = await self._forwarded_mint(
                        space, str(actor.role), actor_user_id, params
                    )
                case "list_invite_links":
                    # A remote seat is never the owner: no admin links.
                    answer = {
                        "links": await self._invite_link_rows(
                            space, include_admin=False
                        )
                    }
                case "revoke_invite_link":
                    token = params.get("token")
                    if not isinstance(token, str) or not token:
                        raise ValueError("token must be a non-empty string")
                    await self._revoke_invite_row(space, token, may_revoke_admin=False)
                    answer = {"revoked": True}
                case _:
                    raise ValueError(f"unknown action {action!r}")
        except SpacePermissionError:
            return {"error": "forbidden"}
        except PrivateGfsOffError:
            return {"error": "private_gfs_off"}
        except SpaceNotPublishableError:
            return {"error": "not_publishable"}
        except GfsConnectionError as exc:
            log.warning(
                "forwarded %s for space %s: publish failed: %s", action, space_id, exc
            )
            return {"error": "gfs_publish_failed", "gfs_status": exc.status}
        except (ValueError, KeyError) as exc:
            log.info("forwarded %s for space %s refused: %s", action, space_id, exc)
            return {"error": "invalid"}
        log.info(
            "forwarded %s: done in space %s for %s@%s",
            action,
            space_id,
            actor_user_id,
            actor_instance_id,
        )
        return answer

    async def _forwarded_mint(
        self,
        space: Space,
        actor_role: str,
        actor_user_id: str,
        params: dict,
    ) -> dict:
        """The mint half of :meth:`handle_forwarded_invite_action`: the seat
        matrix, the owner-only ``admin`` link, the ``via`` / private-space
        rules and the publish (through OUR connection to the server named by
        ``publish_gfs_url``, refused when we have none). Minted in OUR table,
        so its redeems work like any link of ours."""
        seat = self._parse_invite_seat(str(params.get("role") or "member"))
        self._check_invite_seat(actor_role, seat)
        via = params.get("via")
        if via is not None and via not in INVITE_VIAS:
            raise ValueError("via must be 'gfs' or 'internal'")
        link_via = self._resolve_invite_via(space, via)
        uses = params.get("uses", 1)
        if isinstance(uses, bool) or not isinstance(uses, int):
            raise WrongTypeError("uses must be an integer")
        ttl = params.get("ttl_seconds", DEFAULT_INVITE_TOKEN_TTL_SECONDS)
        if ttl is not None and (
            isinstance(ttl, bool) or not isinstance(ttl, int) or ttl < 0
        ):
            raise ValueError("ttl_seconds must be a non-negative integer")
        gfs_id: str | None = None
        publish_url = params.get("publish_gfs_url")
        if publish_url:
            if link_via == INVITE_VIA_INTERNAL:
                raise ValueError("a local invite link is never published to a GFS")
            gfs_id = await self._gfs_id_for_url(str(publish_url))
            if gfs_id is None:
                return {"error": "gfs_not_paired"}
        link = await self._mint_invite_link(
            space,
            created_by=actor_user_id,
            seat=seat,
            uses=uses,
            ttl_seconds=ttl or None,
            link_via=link_via,
            publish_to_gfs=gfs_id,
        )
        return {"link": link}

    async def _gfs_id_for_url(self, url: str) -> str | None:
        """Our connection to the server at ``url`` (its id), or ``None``."""
        if self._gfs is None:
            return None
        want = url.rstrip("/")
        for conn in await self._gfs.list_connections():
            if str(conn.inbox_url).rstrip("/") == want:
                return str(conn.id)
        return None

    async def _mint_invite_link(
        self,
        space: Space,
        *,
        created_by: str,
        seat: SpaceRole,
        uses: int,
        ttl_seconds: int | None,
        link_via: str,
        publish_to_gfs: str | None,
    ) -> dict:
        """Write one link into OUR token table (publish-first when
        ``publish_to_gfs``). Every authorization check already passed."""
        space_id = space.id
        expires_at: str | None = None
        if ttl_seconds is not None:
            ttl = max(1, int(ttl_seconds))
            expires_at = (datetime.now(UTC) + timedelta(seconds=ttl)).isoformat()

        token = uuid.uuid4().hex
        gfs_token: str | None = None
        gfs_url: str | None = None
        gfs_base: str | None = None
        if publish_to_gfs:
            gfs_base = await self._gfs_base_url(publish_to_gfs)
            _require_link_publishable(space)
            gfs = self._gfs
            assert gfs is not None  # _gfs_base_url raises when unwired
            gfs_token, gfs_url = await gfs.publish_invite(
                space_id,
                publish_to_gfs,
                encode_invite_blob(
                    self._invite_payload(
                        space,
                        token=token,
                        expires_at=expires_at,
                        gfs_url=gfs_base,
                        via=link_via,
                    )
                ),
                _invite_expiry_epoch(expires_at),
            )
        await self._spaces.create_invite_token(
            space_id,
            created_by=created_by,
            uses=max(1, int(uses)),
            expires_at=expires_at,
            token=token,
            role=seat.value,
            gfs_id=publish_to_gfs or None,
            gfs_token=gfs_token,
            gfs_url=gfs_url,
            via=link_via,
        )
        rows = await self._spaces.list_live_invite_tokens(space_id)
        row = next(
            (r for r in rows if r.get("token") == token),
            # A very short ttl_seconds (or clock skew) can put the row
            # outside the "live" window the instant it is written; the
            # caller still gets back the link it just minted.
            {
                "token": token,
                "role": seat.value,
                "uses_remaining": max(1, int(uses)),
                "uses_total": max(1, int(uses)),
                "expires_at": expires_at,
                "created_by": created_by,
                "created_at": datetime.now(UTC).isoformat(),
                "gfs_id": publish_to_gfs or None,
                "gfs_token": gfs_token,
                "gfs_url": gfs_url,
                "via": link_via,
            },
        )
        return self._invite_link_dict(space, row, gfs_base=gfs_base)

    @staticmethod
    def _resolve_invite_via(space: Space, via: str | None) -> str:
        """The type a new link of ``space`` gets (see
        :meth:`create_invite_link`)."""
        gfs_allowed = (
            space.space_type is not SpaceType.PRIVATE or space.features.private_gfs
        )
        if via is None:
            return INVITE_VIA_GFS if gfs_allowed else INVITE_VIA_INTERNAL
        if via not in INVITE_VIAS:
            raise ValueError("via must be 'gfs' or 'internal'")
        if via == INVITE_VIA_GFS and not gfs_allowed:
            raise PrivateGfsOffError("this private space does not use the GFS")
        return via

    async def invite_code_for_token(self, token: str) -> str | None:
        """The full ``socialhome://invite#…`` code for one live link.

        ``None`` when ``token`` is not a still-redeemable invite link on
        this household — expired, exhausted, revoked, or never ours.

        **The token IS the credential**, which is what makes this
        answerable without a session. Anyone holding it can already
        redeem the link; handing back the code it belongs to grants
        nothing further. What it fixes is the ``/join`` landing page's
        "wrong instance" fallback: a visitor whose HTTPS link landed on
        the ISSUER's instance gets a code to paste into their own home,
        and a code minted client-side carries only the token, the space
        id and the issuer id — no issuer keys, no connection-server URL,
        so the receiving household cannot bootstrap a redeem with it and
        the fallback always dead-ended. Built from the same
        :meth:`_invite_payload` the mint and the admin list use, so the
        three can never drift.

        Deliberately answers ``None`` — a flat 404 at the route — for
        every "no": an expired link and a token that was never ours must
        be indistinguishable, or this becomes a probe for which links a
        household has issued. Rate limiting lives at the route.
        """
        row = await self._spaces.get_live_invite_token(token)
        if row is None:
            return None
        space = await self._spaces.get(str(row["space_id"]))
        if space is None:
            return None
        gfs_base: str | None = None
        gfs_id = row.get("gfs_id")
        if gfs_id:
            try:
                gfs_base = await self._gfs_base_url(str(gfs_id))
            except ValueError:
                # Server unpaired since the link was minted. The code
                # still works for a household that can reach the issuer
                # another way; it just carries no relay hint.
                gfs_base = None
        return build_invite_code(
            self._invite_payload(
                space,
                token=str(row["token"]),
                expires_at=row.get("expires_at"),
                gfs_url=gfs_base,
                via=str(row.get("via") or INVITE_VIA_GFS),
            )
        )

    async def list_invite_links(
        self,
        space_id: str,
        *,
        actor_username: str,
    ) -> list[dict]:
        """Every still-redeemable invite link of ``space_id``, newest first.

        Admin or owner only — the token strings ARE the credentials.
        Expired and exhausted rows are excluded by the repo: they grant
        nothing, so listing them would only invite an owner to "revoke"
        something that is already spent. An ``admin`` link is the owner's
        alone to see (as to mint and revoke): a plain admin's list leaves it
        out.
        """
        space = await self._require_space(space_id)
        issuer = await self._require_admin_or_owner(space, actor_username)
        if self._hosted_elsewhere(space):
            # The links live on the host (v_52): show its list.
            actor = await self._users.get(actor_username)
            assert actor is not None
            answer = await self._forward_invite_request(
                space,
                LIST_INVITE_LINKS_ACTION,
                actor_user_id=actor.user_id,
                params={},
            )
            links = answer.get("links")
            return (
                [x for x in links if isinstance(x, dict)]
                if isinstance(links, list)
                else []
            )
        return await self._invite_link_rows(
            space, include_admin=issuer.role == SpaceRole.OWNER
        )

    async def _invite_link_rows(
        self, space: Space, *, include_admin: bool
    ) -> list[dict]:
        """Every live link of ``space`` in OUR table, API shape. ``admin``
        links only when ``include_admin`` — the viewer is the owner, who
        alone mints them; never for a remote seat (never the owner)."""
        space_id = space.id
        rows = [
            r
            for r in await self._spaces.list_live_invite_tokens(space_id)
            if include_admin or r.get("role") != SpaceRole.ADMIN.value
        ]
        # One lookup for the whole page: a published row's ``code`` has
        # to name the connection server's BASE url (the relay a stranger
        # hands its sealed redeem to), and the row only stores the
        # shareable /join page.
        bases: dict[str, str] = {}
        for gfs_id in {str(r["gfs_id"]) for r in rows if r.get("gfs_id")}:
            try:
                bases[gfs_id] = await self._gfs_base_url(gfs_id)
            except ValueError:
                # Server unpaired since the link was minted — the link
                # still lists (and revokes); its code just carries no
                # relay hint.
                continue
        return [
            self._invite_link_dict(
                space,
                row,
                gfs_base=bases.get(str(row.get("gfs_id") or "")),
            )
            for row in rows
        ]

    async def revoke_invite_link(
        self,
        space_id: str,
        token: str,
        *,
        actor_username: str,
    ) -> None:
        """Take one invite link down, locally and on its connection server.

        Idempotent: an unknown or already-revoked token is a no-op, so a
        double-click and a retry both succeed. Revoke does NOT un-seat
        anybody who already redeemed the link — that is member removal,
        a separate decision with its own audit trail.

        The connection-server leg is fail-soft: the local row is gone
        either way (the household stops honouring the token, which is
        what actually decides a redeem), and a server that is down gets
        one WARNING naming it so an operator can retry. Any admin of the
        space may revoke any of its links, including one another admin
        minted — a link is the space's, not its minter's.
        """
        space = await self._require_space(space_id)
        issuer = await self._require_admin_or_owner(space, actor_username)
        if self._hosted_elsewhere(space):
            # The row (and any parked blob) is the host's (v_52).
            actor = await self._users.get(actor_username)
            assert actor is not None
            await self._forward_invite_request(
                space,
                REVOKE_INVITE_LINK_ACTION,
                actor_user_id=actor.user_id,
                params={"token": token},
            )
            return
        await self._revoke_invite_row(
            space, token, may_revoke_admin=issuer.role == SpaceRole.OWNER
        )

    async def _revoke_invite_row(
        self, space: Space, token: str, *, may_revoke_admin: bool
    ) -> None:
        """Delete one link from OUR table and take its blob down on its
        connection server (fail-soft). Idempotent. An ``admin`` link is the
        owner's alone (``may_revoke_admin``): anyone else is refused (403)
        before anything is deleted. A token's role never changes, so the
        read-then-delete cannot race into the wrong answer."""
        space_id = space.id
        if not may_revoke_admin and (
            await self._spaces.get_invite_token_role(space_id, token)
            == SpaceRole.ADMIN.value
        ):
            raise SpacePermissionError("Only the space owner can revoke an admin link.")
        row = await self._spaces.delete_invite_token(space_id, token)
        if row is None:
            return
        gfs_id = row.get("gfs_id")
        gfs_token = row.get("gfs_token")
        if not gfs_id or not gfs_token or self._gfs is None:
            return
        try:
            await self._gfs.revoke_invite(space_id, str(gfs_id), str(gfs_token))
        except Exception as exc:
            log.warning(
                "invite revoke: space=%s token deleted locally but connection "
                "server %s (%s) did not take the blob down: %s — the link is "
                "dead (we refuse the redeem) but its page stays up until the "
                "server expires it; retry the revoke when it is back",
                space_id,
                gfs_id,
                row.get("gfs_url") or "no url recorded",
                exc,
                exc_info=True,
            )

    def _invite_payload(
        self,
        space: Space,
        *,
        token: str,
        expires_at: str | None,
        gfs_url: str | None,
        via: str = INVITE_VIA_GFS,
    ) -> dict:
        """The decoded invite payload for one link. One builder, two uses:
        the ``code`` the SPA renders and the blob a connection server
        parks, so the paste path and the /join path can never diverge.
        An ``internal`` link's payload carries no key-wrap key and no relay.
        """
        identity_pk = (
            self._federation.own_identity_pk.hex()
            if self._federation is not None
            else ""
        )
        return build_invite_payload(
            token=token,
            space_id=space.id,
            space_display_hint=space.name,
            issuer_instance_id=self._own_instance_id or "",
            issuer_identity_pk=identity_pk,
            issuer_keywrap_pk=self._invite_keywrap_pk,
            issuer_keywrap_sig=self._invite_keywrap_sig,
            issuer_proto_version=OURS,
            expires_at=expires_at,
            gfs_url=gfs_url,
            relay=via != INVITE_VIA_INTERNAL,
        )

    async def _gfs_base_url(self, gfs_id: str) -> str:
        """Base URL of the paired connection server ``gfs_id``.

        Raises ``ValueError`` (→ 422) for an id this household is not
        paired with, BEFORE anything is published or persisted.
        """
        if self._gfs is None:
            raise ValueError("no GFS is paired with this household")
        for conn in await self._gfs.list_connections():
            if conn.id == gfs_id:
                return str(conn.inbox_url)
        raise ValueError(f"GFS {gfs_id!r} is not paired")

    def _invite_link_dict(
        self,
        space: Space,
        row: dict,
        *,
        gfs_base: str | None = None,
    ) -> dict:
        """API shape for one invite link row (see ``docs/api.md``)."""
        gfs_id = row.get("gfs_id")
        gfs_token = row.get("gfs_token")
        via = str(row.get("via") or INVITE_VIA_GFS)
        return {
            "token": row["token"],
            "role": row.get("role") or SpaceRole.MEMBER.value,
            # The link's type (0079): ``gfs`` (redeemable through the
            # connection-server relay) or ``internal`` (paired / mesh only).
            "via": via,
            # What the link was minted with, so the UI can say "3 of 10
            # left". A row from before migration 0053 has no total —
            # falling back to the remaining count is honest ("3 of 3")
            # where inventing one would not be.
            "uses": row.get("uses_total") or row.get("uses_remaining"),
            "uses_remaining": row.get("uses_remaining"),
            "expires_at": row.get("expires_at"),
            "created_by": row.get("created_by"),
            "created_at": row.get("created_at"),
            "code": build_invite_code(
                self._invite_payload(
                    space,
                    token=str(row["token"]),
                    expires_at=row.get("expires_at"),
                    gfs_url=gfs_base,
                    via=via,
                )
            ),
            "gfs": (
                {
                    "gfs_id": gfs_id,
                    "gfs_token": gfs_token,
                    # The shareable /join page…
                    "url": row.get("gfs_url"),
                    # …and the server's BASE url, which the blob's
                    # ``via_gfs`` names. Handed over rather than left to
                    # be parsed back out of the page link.
                    "gfs_url": gfs_base,
                }
                if gfs_id and gfs_token
                else None
            ),
        }

    async def _send_invite_envelope(
        self,
        *,
        to_instance_id: str,
        event_type: FederationEventType,
        payload: dict,
    ) -> None:
        """Ship a private-invite-family envelope to a remote instance.

        Delegates to :meth:`FederationService.send_with_mesh_fallback`
        — direct delivery for CONFIRMED peers, SPACE_ROUTED multi-hop
        for unpaired / unreachable ones, failure otherwise. Raises
        :class:`SpacePermissionError` when neither path is available
        so the route handler returns 4xx instead of 200.
        """
        if self._federation is None or self._federation_repo is None:
            raise RuntimeError("federation not attached")
        result = await self._federation.send_with_mesh_fallback(
            to_instance_id=to_instance_id,
            event_type=event_type,
            payload=payload,
        )
        if not result.ok:
            raise SpacePermissionError("no path to invitee household")

    async def _tell_removed_household(
        self, space_id: str, instance_id: str, user_id: str
    ) -> None:
        """``SPACE_REMOTE_MEMBER_REMOVED`` to the household whose seat is
        about to end — best effort, the removal stands either way.

        Named with its space: a household seated from the host's directory
        is reached at its GFS mailbox (or through the host), and both are
        found per space. A send that is queued (the household is offline)
        counts as said. One that finds no path at all is logged and the
        removal goes on — nobody can keep a seat by being unreachable; such
        a household is answered on its next sync BEGIN to the owner
        (``SPACE_SYNC_REJECTED``).
        """
        assert self._federation is not None
        try:
            result = await self._federation.send_with_mesh_fallback(
                to_instance_id=instance_id,
                event_type=FederationEventType.SPACE_REMOTE_MEMBER_REMOVED,
                payload={"space_id": space_id, "user_id": user_id},
                space_id=space_id,
            )
        except Exception:
            log.warning(
                "space %s: telling %s that %s was removed failed — the removal "
                "stands; its next sync is answered",
                space_id,
                instance_id,
                user_id,
                exc_info=True,
            )
            return
        if result.ok or result.error in (
            DELIVERY_ERROR_QUEUED,
            DELIVERY_ERROR_RELAY_THROTTLED,
            DELIVERY_ERROR_MESH_DEFERRED,
        ):
            return
        log.info(
            "space %s: %s could not be told now that %s was removed (%s) — the "
            "removal stands; its next sync is answered",
            space_id,
            instance_id,
            user_id,
            result.error,
        )

    async def _rotate_and_distribute_space_key(self, space_id: str) -> None:
        """Forward-secrecy: mint a fresh epoch + ship the new key to
        remaining members (#121).

        Called after every member-removal path — local removal, ban,
        and §D1b cross-household kick. Without rotation, a removed
        member who keeps their old at-rest key bytes would still be
        able to decrypt every future post in the space; that defeats
        the entire reason the host kicked them.

        The fan-out targets ``space_instances`` (via
        ``broadcast_to_space_members``), which the cross-household
        kick path scrubs of the removed peer right before calling
        here — so the new key naturally never lands at the kicked
        household. Local-only kicks broadcast to the remaining mesh
        of peer households; the kicked local user's own household
        re-imports the new key in-place (a no-op for them since
        they're not in ``space_members`` anymore).

        Followers are members with the read-only role (v_96), so the
        same broadcast reaches them; there is no separate GFS subscriber
        re-seal any more.

        Failures are logged and swallowed — a rotation that can't
        federate is still better than no rotation, and the kick
        itself succeeded. A subsequent member action retries
        rotation; in steady state the §25.6 sync handshake will
        catch up any peer that missed the rekey.
        """
        if self._space_crypto is None or self._federation is None:
            return
        try:
            new_epoch = await self._space_crypto.rotate_epoch(space_id)
        except Exception:
            log.exception(
                "rotate_and_distribute_space_key: rotate_epoch failed for %s",
                space_id,
            )
            return
        try:
            exported = await self._space_crypto.export_current_key(space_id)
        except Exception:
            log.exception(
                "rotate_and_distribute_space_key: export_current_key failed for %s",
                space_id,
            )
            return
        if exported is None:
            return
        epoch, raw_key = exported
        if epoch != new_epoch:
            log.warning(
                "rotate_and_distribute_space_key: epoch drift for %s "
                "(rotated=%d, exported=%d)",
                space_id,
                new_epoch,
                epoch,
            )
        # v_49 — the GFS epoch notice goes out FIRST (before the member rekey
        # and the subscriber re-seal): until it lands, a writer this rotation
        # removed is still relayed by the GFS. Never raises out of here.
        if self._member_gfs is not None:
            try:
                await self._member_gfs.announce_epoch(space_id)
            except Exception:
                log.exception(
                    "rotate_and_distribute_space_key: GFS epoch notice failed for %s",
                    space_id,
                )
        meta = {
            "epoch": epoch,
            "key_suite": KEY_SUITE_AESGCM_256,
            "key_base64": base64.b64encode(raw_key).decode("ascii"),
            # Phase 4b — the minting household, so concurrent rotations to
            # the same epoch converge on the smallest-``rotated_by`` key on
            # every receiver. Additive optional field: an older peer simply
            # ignores it and falls back to last-writer-wins.
            "rotated_by": self._own_instance_id,
        }
        # SECURITY (rekey authority gate): a rekey PINS the epoch onto its key,
        # so the receiver authenticates the rotator before importing. Sign the
        # inner ``space_content_key`` meta with the space's Ed25519 seed — held
        # by the owner AND by delegated admins (Phase-1 SPACE_ADMIN_KEY_SHARE),
        # so both legit rotators can sign. Use the SAME helpers +
        # ``strip_authority_sig_fields`` config uses so the canonical bytes
        # match on both sides. The OWNER host with NO seed (pre-Phase-0 owned
        # space) ships UNSIGNED — the receiver accepts it via the legacy
        # ``from_instance == owner`` back-compat path.
        try:
            seed = await self._spaces.get_space_seed(space_id)
        except Exception:
            log.exception(
                "rotate_and_distribute_space_key: get_space_seed failed for %s",
                space_id,
            )
            seed = None
        unsigned_meta = dict(meta)
        if seed is not None:
            signed = sign_authority_event(
                event_type="space_key_exchange_rekey",
                space_id=space_id,
                payload=strip_authority_sig_fields(meta),
                space_seed=seed,
            )
            meta.update(signed)
        payload = {"space_id": space_id, "space_content_key": meta}
        # v_44 — once the authority key rotated, a household below v_44 still
        # pins the OLD key and would drop a new-key signature. The owner
        # reaches it over the unsigned owner-from-instance path instead (its
        # rekey handler accepts an unsigned rekey from the host). Only the
        # owner can: a delegated admin's unsigned rekey is refused there.
        space = await self._spaces.get(space_id)
        legacy: dict = {}
        if (
            space is not None
            and space.authority_key_epoch > 0
            and space.owner_instance_id == self._own_instance_id
        ):
            legacy = {
                "legacy_payload": {
                    "space_id": space_id,
                    "space_content_key": unsigned_meta,
                },
                "legacy_below": FederationCapability.MIN_FOR_SPACE_AUTHORITY_ROTATION,
            }
        # v_49 — each member household's copy also carries ITS OWN writer
        # cert for the new epoch (top level, outside the authority-signed key
        # meta), so a revoked writer's old cert dies with the old epoch.
        per_peer = (
            self._writer_certs.peer_payload_hook(space_id, epoch=epoch)
            if self._writer_certs is not None
            else None
        )
        try:
            await self._federation.broadcast_to_space_members(
                space_id,
                FederationEventType.SPACE_KEY_EXCHANGE_REKEY,
                payload,
                per_peer=per_peer,
                **legacy,
            )
        except Exception:
            log.exception(
                "rotate_and_distribute_space_key: rekey broadcast failed for %s",
                space_id,
            )
        # A private space's channel: every member household renews its seat
        # when this rekey reaches it. A delegated admin that ran the
        # rotation renews its own on the same trigger, now — not earlier
        # (right after its notice it would be the first seat on the new
        # epoch) and at no moment of its own, or the connection server
        # could tell which household rotated. No-op for the owner.
        if self._member_gfs is not None:
            try:
                await self._member_gfs.channel_rekey_sent(space_id)
            except Exception:
                log.exception(
                    "rotate_and_distribute_space_key: renewing our own "
                    "channel seat failed for %s",
                    space_id,
                )

    async def relay_admin_rekey_to_followers(self, space_id: str, meta: dict) -> int:
        """Owner side (v_96): re-send a seed-holding delegated admin's rekey
        to the follower households only the owner reaches. Returns how many.

        The admin reaches a follower that came through a GFS only through
        the follower's directory card (same path since v_96: held when the
        follower has a mailbox and the owner's directory reached the
        admin), and sync does not carry the key — so this is the backstop
        for a follower without one, which the admin's rotation alone would
        leave reading nothing until the owner rotates (a duplicate copy is
        applied once: same key, same epoch).
        The owner, which applied the rekey (``meta`` — the admin's
        authority-signed ``space_content_key``, unchanged), sends it over the
        ordinary member rekey path (each copy with the household's own
        writer cert / channel grant for the epoch) to exactly the
        follower-only households it holds a space-session row for. A writer
        household is reached by the admin's own broadcast; a paired or
        mesh follower too.

        Only on the owner, only for another household's rotation, only when
        ``meta`` is the key it now holds at its current epoch (a rekey that
        lost the smallest-``rotated_by`` tiebreak is not passed on), and
        once per epoch per space in this process (a repeat or another
        relay's copy sends nothing). Never raises out of the fan-out."""
        if self._federation is None or self._space_crypto is None:
            return 0
        space = await self._spaces.get(space_id)
        if space is None or space.owner_instance_id != self._own_instance_id:
            return 0
        rotated_by = meta.get("rotated_by")
        if not isinstance(rotated_by, str) or rotated_by in (
            "",
            self._own_instance_id,
        ):
            return 0
        exported = await self._space_crypto.export_current_key(space_id)
        if exported is None:
            return 0
        epoch, raw_key = exported
        try:
            held = int(meta.get("epoch", -1)) == epoch and base64.b64decode(
                str(meta.get("key_base64") or ""), validate=True
            ) == bytes(raw_key)
        except TypeError, ValueError, binascii.Error:
            return 0
        mark = (epoch, hashlib.sha256(bytes(raw_key)).digest())
        previous = self._followers_rekeyed.get(space_id)
        if not held or (
            previous is not None and (previous[0] > epoch or previous == mark)
        ):
            return 0
        # Marked before the awaits (a concurrent copy sends nothing), handed
        # back when the broadcast fails so the next copy is sent.
        self._followers_rekeyed[space_id] = mark
        targets = sorted(
            await self._federation.gfs_reached_followers(
                space_id, await self._spaces.list_member_instances(space_id)
            )
        )
        if not targets:
            return 0  # the mark stays: a later copy has nobody new either
        per_peer = (
            self._writer_certs.peer_payload_hook(space_id, epoch=epoch)
            if self._writer_certs is not None
            else None
        )
        try:
            await self._federation.broadcast_to_space_members(
                space_id,
                FederationEventType.SPACE_KEY_EXCHANGE_REKEY,
                {"space_id": space_id, "space_content_key": dict(meta)},
                per_peer=per_peer,
                only_instances=targets,
            )
        except Exception:
            log.exception(
                "relay_admin_rekey_to_followers: rekey to %d follower "
                "household(s) of %s failed",
                len(targets),
                space_id,
            )
            if self._followers_rekeyed.get(space_id) == mark:
                if previous is None:
                    del self._followers_rekeyed[space_id]
                else:
                    self._followers_rekeyed[space_id] = previous
            return 0
        return len(targets)

    async def invite_remote_user(
        self,
        space_id: str,
        *,
        actor_username: str,
        invitee_instance_id: str,
        invitee_user_id: str,
    ) -> str:
        """§D1b — invite a user on another household into this space.

        Only valid when the invitee's household is a CONFIRMED peer of
        ours. Sends a zero-leak ``SPACE_PRIVATE_INVITE`` envelope (all
        space metadata rides inside the encrypted payload; see
        :data:`FederationEventType.SPACE_PRIVATE_INVITE`).
        Returns the invite token so callers can echo it in their own
        audit log, or an empty string when the invite was forwarded to the
        host for owner approval (delegation OFF).
        """
        if self._federation is None or self._federation_repo is None:
            raise RuntimeError(
                "space_service: federation not attached; "
                "remote invites require a live FederationService",
            )
        space = await self._require_space(space_id)
        actor_member = await self._require_admin_or_owner(space, actor_username)
        # P7b — a banned person, or any person of a banned household, is
        # never invited (owner decision (a): the household ban holds for
        # explicit invites too; unban the household first).
        if await banned_from_space(
            self._spaces,
            space_id,
            user_id=invitee_user_id,
            instance_id=invitee_instance_id,
        ):
            raise UserBannedError()
        # §D3 (Phase 3) — delegated-admin authority gate. The owner/host of a
        # space can always invite. A NON-owner ADMIN (a delegated admin whose
        # household doesn't host the space) may only mint an authoritative
        # invite when the owner opted in via ``delegated_admin_authority`` —
        # otherwise the invite would seat + key-hand-off a member behind the
        # owner's back. The flag-ON path works today because the delegated
        # admin holds the space signing seed (Phase-1 SPACE_ADMIN_KEY_SHARE),
        # so the JOINED roster gossip it emits is authority-signed.
        is_owner_host = (
            self._own_instance_id is not None
            and space.owner_instance_id == self._own_instance_id
        )
        if (
            not is_owner_host
            and actor_member.role == SpaceRole.ADMIN
            and not space.features.delegated_admin_authority
        ):
            # Delegation OFF: the delegated admin can't mint authoritatively, so
            # forward the invite to the host as an owner-approval request
            # (Phase 6). On the owner's approval the host mints the real
            # SPACE_PRIVATE_INVITE as owner. No local token exists yet — return
            # "" to signal "forwarded". If the host is too old to handle remote
            # admin actions, _forward_admin_action_if_remote raises
            # SpacePermissionError — let it propagate (correct fallback).
            forwarded = await self._forward_admin_action_if_remote(
                space,
                actor_username,
                "invite",
                {
                    "invitee_instance_id": invitee_instance_id,
                    "invitee_user_id": invitee_user_id,
                },
            )
            if forwarded:
                return ""
            # Entered the OFF gate but couldn't forward (degenerate: no host
            # instance id) — never mint locally; fail closed.
            raise SpacePermissionError(
                "delegated admin authority is not enabled for this space — "
                "owner approval required",
            )
        # A local community: the accept carries the invitee household's home
        # rounded to ~1 km, with the person's consent, and is decided then
        # (``PrivateInviteHandler._local_area_admits``) — the host knows no
        # home of theirs before. A delegated admin elsewhere never reaches
        # here for such a space: the area and delegation never go together,
        # so its invite was forwarded above.
        actor = await self._users.get(actor_username)
        assert actor is not None

        # Short-TTL (5 min) single-use token minted by create_invite_token;
        # reusable with the existing POST /api/spaces/join path once the
        # invitee accepts.
        expires = (datetime.now(UTC) + timedelta(minutes=5)).isoformat()
        token = await self._spaces.create_invite_token(
            space_id,
            created_by=actor.user_id,
            uses=1,
            expires_at=expires,
        )
        await self._spaces.save_remote_invitation(
            space_id=space_id,
            invited_by=actor.user_id,
            remote_instance_id=invitee_instance_id,
            remote_user_id=invitee_user_id,
            invite_token=token,
            space_display_hint=space.name,
        )
        # §25.8.21 — zero-leak envelope: space_id + invite_token + all
        # space metadata ride in the *encrypted* payload only. We do
        # NOT pass space_id to send_event (would put it in plaintext).
        # ``invitee_user_id`` is required so the receiving instance can
        # fan the invite out to the right local user — without it,
        # :meth:`PrivateSpaceInviteHandler._on_invite` early-returns
        # and ``GET /api/remote_invites`` stays empty on the recipient.
        await self._send_invite_envelope(
            to_instance_id=invitee_instance_id,
            event_type=FederationEventType.SPACE_PRIVATE_INVITE,
            payload={
                "space_id": space_id,
                "invite_token": token,
                "invitee_user_id": invitee_user_id,
                "inviter_user_id": actor.user_id,
                "inviter_display_name": (actor.display_name or actor.username),
                "space_display_hint": space.name,
                "expires_at": expires,
                # #648 — our household's Ed25519 identity pubkey. A member
                # that joins over the mesh is not a paired peer of ours, so
                # it has no ``remote_instances`` row and no way to verify the
                # per-chunk signatures on the §25.6 catch-up stream we're
                # about to send it; every chunk was dropped at "sync chunk
                # from unknown instance". Rides in the *sealed* payload like
                # everything else here (§25.8.21), and the receiver stores it
                # only if ``derive_instance_id(pk)`` matches our
                # authenticated instance id — so it cannot assert an
                # identity its own id doesn't already commit to. Absent on
                # an older sender: the receiver just keeps the previous
                # behaviour (works for a directly-paired host).
                "host_identity_pk": self._federation.own_identity_pk.hex(),
                # §D1b — the receiver needs enough metadata to seat a
                # local *stub* of this space (so it shows up in their
                # /spaces list after accept), without us shipping any
                # data the joiner couldn't already read from the host's
                # SPACE_CONFIG_CHANGED stream after pairing. Keep the
                # shape under one ``space_meta`` key so older receivers
                # ignore it cleanly via dict-get semantics — no version
                # bump needed.
                "space_meta": await build_space_snapshot_for_federation(
                    space,
                    space_repo=self._spaces,
                    remote_member_repo=self._remote_members,
                    user_repo=self._users,
                    own_instance_id=self._own_instance_id,
                    cover_repo=self._covers,
                    icon_repo=self._icons,
                    space_crypto_service=self._space_crypto,
                    authority_cert=owner_authority_cert_via(self._federation, space),
                    owner_statement=owner_statement_via(self._federation, space),
                    unfittable=self._unfittable,
                ),
            },
        )
        return token

    def seating_lock(self, space_id: str) -> asyncio.Lock:
        """The per-space lock held by every path that seats or tears down
        the local stub of *space_id*: a follow, the unjoined-stub sweep, a
        private-invite accept and an invite-link redeem (the redeem
        coordinator shares it). Two joins for one space id from different
        households therefore never both seat — the second re-reads the row
        the first left and is refused (migration 0093)."""
        return self._seat_lock(space_id)

    async def _purge_unjoined_stub(self, space_id: str) -> None:
        """Drop a stub nobody here joined, with everything that came with it:
        the space row and its cascaded graph (its household rows go with it,
        migration 0160), collecting media first."""
        await purge_space_and_media(
            space_repo=self._spaces,
            media_dir=self._media_dir,
            media_refs=self._media_refs,
            space_id=space_id,
        )

    async def accept_remote_invite(
        self,
        *,
        token: str,
        user_id: str,
        share_location: bool = False,
    ) -> None:
        """§D1b — invitee side: accept a cross-household private-space
        invite. Sends a SPACE_PRIVATE_INVITE_ACCEPT back to the host.

        Migration 0093: the invitation seated nothing on receipt — the stub
        is seated HERE, from this invitation's own stored snapshot, under
        :meth:`seating_lock` (re-reading the invitation and the space row
        inside it): :func:`admit_join` decides the owner, judging the owner
        statement's freshness at the RECEIPT time, or refuses a space this
        household already joined under another owner — and refuses rather
        than seat under anyone but the owner resolved on receipt. The stub
        is seated BEFORE the ACCEPT goes out, so the host's roster snapshot
        (credentials included) always finds it; a failed seat or send rolls
        a fresh stub back. Then the pending invitations from other
        households for the space are expired.
        """
        if self._federation is None:
            raise RuntimeError("federation not attached")
        invite = await self._spaces.get_invitation_by_token(token)
        if invite is None:
            raise InviteExpiredError()
        try:
            async with self.seating_lock(str(invite["space_id"])):
                joined = await self._accept_remote_invite_locked(
                    token=token, user_id=user_id, share_location=share_location
                )
        except Exception:
            # A failed accept took its seat back: rows a roster entry made
            # meanwhile go too, when none of our people is left there. Never
            # in place of the accept's own error.
            try:
                await self.release_unjoined_space(str(invite["space_id"]))
            except Exception:
                log.exception(
                    "space %s: releasing after a failed accept failed",
                    invite["space_id"],
                )
            raise
        await self._bus.publish(
            SpaceInviteAnswered(
                space_id=str(invite["space_id"]), user_id=user_id, accepted=True
            )
        )
        if joined is not None:
            # The joiner side of a cross-household join says so like a
            # host-side seat does (the other joiner path, an invite-link /
            # approved-request redeem, does the same in
            # ``SpaceInviteTokenRedeemCoordinator._seat_local_after_ack``):
            # what a new local member needs at once — the fan-out seat on
            # the space's connection servers above all — hangs off it.
            await self._bus.publish(
                SpaceMemberJoined(
                    space_id=joined.space_id,
                    user_id=joined.user_id,
                    role=joined.role,
                )
            )

    async def _accept_remote_invite_locked(
        self, *, token: str, user_id: str, share_location: bool
    ) -> SpaceMember | None:
        """The accept under the space's seating lock. Returns the
        membership row it newly wrote (``None``: no stub to seat in, or the
        person was a member already)."""
        assert self._federation is not None
        invite = await self._spaces.get_invitation_by_token(token)
        if invite is None:
            raise InviteExpiredError()
        host_instance = invite.get("remote_instance_id")
        if not host_instance:
            raise ValueError("not a cross-household invite")
        if (
            str(invite.get("status") or "pending") != "pending"
            or str(invite.get("remote_user_id") or "") != user_id
        ):
            # Another user's invitation, or one already answered / expired
            # (a concurrent accept seated the space under another household).
            raise InviteExpiredError()
        space_id = str(invite["space_id"])
        opened = open_join_snapshot(invite, space_crypto_service=self._space_crypto)
        # §CP.F1 — block an under-age protected minor BEFORE we seat or send
        # anything (no split-brain). The host's ``min_age`` rides in the
        # invitation's stored ``space_meta``; an invitation received before
        # 0093 has it on its pre-seated stub instead.
        if self._child_protection is not None:
            if opened is not None:
                min_age = join_snapshot_min_age(opened.meta)
                if not await self._child_protection.is_age_allowed(user_id, min_age):
                    raise AgeRestrictedError(min_age)
            else:
                await self._child_protection.check_space_age_gate(space_id, user_id)
        join: JoinOwner | None = None
        if opened is not None:
            join = await admit_join(
                self._spaces,
                self._remote_members,
                space_id,
                opened.meta,
                host_instance,
                own_instance_id=self._own_instance_id,
                now_ms=opened.received_at_ms,
            )
            if join is None:
                raise SpacePermissionError(
                    "This invite points at a space that conflicts with one "
                    "you already belong to under a different host."
                )
            if (
                opened.owner_instance_id is not None
                and join.owner_instance_id != opened.owner_instance_id
            ):
                # Never degrade: an invitation proven for the real owner on
                # receipt is never seated under its issuer instead.
                log.warning(
                    "space %s: invitation from %s resolved to owner %s on "
                    "receipt but %s now — refusing the accept",
                    space_id,
                    host_instance,
                    opened.owner_instance_id,
                    join.owner_instance_id,
                )
                raise SpacePermissionError(
                    "This invitation's proof of the space's owner no longer "
                    "holds — ask for a new invitation."
                )
        # v_97 — a GFS space needs a GFS connection first (firm consent),
        # checked before anything is seated or sent. The tier comes from the
        # host's snapshot the invitation carries, else from a row here.
        if opened is not None:
            await self._require_gfs_for_snapshot(space_id, host_instance, opened.meta)
        else:
            await self._require_gfs_connection(space_id)
        # A local community: the accept carries this household's home
        # rounded to ~1 km — only once the person agreed (the SPA asks on
        # ``LOCATION_REQUIRED`` and accepts again), and only to the host.
        join_location: dict[str, float] | None = None
        if opened is not None and isinstance(opened.meta.get("local_community"), dict):
            join_location = await join_location_for(
                self._federation_repo, share_location=share_location
            )
            if join_location is None:
                raise LocationRequiredError(params={"whose": "host"})
        # Look up the accepting user so the ACCEPT envelope can carry
        # their human-readable name to the host (``get_by_user_id`` — the
        # host's roster otherwise shows the raw ``user_id``).
        display = None
        user_pk = None
        anchor = None
        user = await self._users.get_by_user_id(user_id)
        if user is not None:
            display = user.display_name or user.username
            user_pk = getattr(user, "public_key", None)
            anchor = user.person_anchor
        accept_payload: dict = {
            "invite_token": token,
            "invitee_user_id": user_id,
            # P5 — the person's identity anchor: the host seats only an id
            # that derives from our identity key with it. Inside the
            # encrypted payload (mesh: sealed end to end).
            "invitee_anchor": anchor,
            "invitee_public_key": user_pk,
            "invitee_display_name": display,
        }
        if join_location is not None:
            # Sealed with the rest of the accept (direct: the pairwise
            # envelope; mesh: SPACE_ROUTED end to end) — relays never see it.
            accept_payload["join_location"] = join_location
        # A host we are not paired with reaches us only over the mesh and
        # holds no ``remote_instances`` row for us: tell it our version +
        # identity key (sealed end to end, origin-signed) so it can deliver
        # our writer cert / key / channel grant (migration 0078).
        if (
            self._federation_repo is not None
            and await self._federation_repo.get_instance(host_instance) is None
        ):
            accept_payload.update(mesh_member_claim(self._federation.own_identity_pk))
        fresh_seat = opened is not None and await self._spaces.get(space_id) is None
        # What a failed accept puts back: the person's seat before it.
        prior = await self._spaces.get_member(space_id, user_id)
        joined: SpaceMember | None = None
        try:
            if opened is not None and join is not None:
                await seat_join_stub(
                    space_repo=self._spaces,
                    remote_member_repo=self._remote_members,
                    bus=self._bus,
                    space_id=space_id,
                    meta=opened.meta,
                    join=join,
                    issuer_instance_id=host_instance,
                    joining_user_id=user_id,
                    own_instance_id=self._own_instance_id,
                    cover_repo=self._covers,
                    icon_repo=self._icons,
                    space_crypto_service=self._space_crypto,
                    inviter_identity_pk=opened.inviter_identity_pk,
                )
            # Our person is seated BEFORE the ACCEPT goes out: the host
            # answers it with its roster snapshot (on the HTTPS inbox while
            # this send still waits), and a roster entry makes its
            # household's row only while one of our people sits in the
            # space (``member_household_here``).
            joined = await self._seat_accepting_member(space_id, user_id)
            result = await self._federation.send_with_mesh_fallback(
                to_instance_id=host_instance,
                event_type=FederationEventType.SPACE_PRIVATE_INVITE_ACCEPT,
                payload=accept_payload,
            )
            if not result.ok and result.error not in _ACCEPT_DELIVERED_LATER:
                # Definitive: nothing was queued (not confirmed, no route,
                # too large …) — the host will never see this accept.
                log.warning(
                    "space %s: ACCEPT to %s not deliverable (%s)",
                    space_id,
                    host_instance,
                    result.error,
                )
                raise SpacePermissionError(
                    "The inviting household cannot be reached right now — "
                    "try accepting again later."
                )
            if not result.ok:
                # Parked for redelivery (outbox / relay throttle / mesh
                # retry): the host WILL seat us, so we keep the seat and
                # the accept — rolling back would leave the host fanning
                # content out to a household that dropped the space.
                log.info(
                    "space %s: ACCEPT to %s queued for redelivery (%s)",
                    space_id,
                    host_instance,
                    result.error,
                )
        except Exception:
            if fresh_seat:
                log.warning(
                    "space %s: accept failed — rolling back the stub seated "
                    "from the invitation",
                    space_id,
                )
                await self._purge_unjoined_stub(space_id)
            elif prior is not None:
                # The stub predates this accept: the person's seat is put
                # back as it was (a follower stays a follower) ...
                await self._spaces.save_member(prior)
            elif joined is not None:
                # ... or the seat this accept made goes.
                await self._spaces.delete_member(space_id, user_id)
            raise
        await self._spaces.update_invitation_status(
            invite["id"],
            "accepted",
        )
        # The issuer's other pending invitations to this user for the space
        # are answered by this accept.
        await self._spaces.supersede_pending_remote_invitations(
            space_id, host_instance, user_id
        )
        if join is not None:
            await expire_superseded_invitations(
                self._spaces, space_id, join, host_instance
            )
        # Record the (space_id, host_instance_id) mapping locally so
        # later space-scoped events the peer mints (RSVPs, comments,
        # …) federate back to the host. Without this row,
        # ``broadcast_to_space_members`` returns no targets on the
        # invitee side and the events go nowhere.
        await self._spaces.add_space_instance(space_id, host_instance)
        # Kick a §25.6 catch-up so we pull the space's historical posts /
        # gallery / media from the host. When the host is reachable only via the
        # mesh (not a confirmed direct peer), the SpaceSyncScheduler never
        # triggers — so initiate it explicitly here. No-op + fail-soft for a
        # confirmed host (the sync scheduler asks it on the
        # SpaceMemberJoined ``accept_remote_invite`` publishes) or an
        # unwired sync stack. The BEGIN carries our roster digest, like
        # every member BEGIN to the host: the host repairs our mirror (a
        # roster snapshot) only when it differs — there is no periodic
        # resend.
        await self._federation.begin_mesh_catchup_sync(
            space_id=space_id,
            host_instance_id=host_instance,
            roster_digest=await self.roster_digest_for(space_id, host_instance),
        )
        return joined

    async def _seat_accepting_member(
        self, space_id: str, user_id: str
    ) -> SpaceMember | None:
        """§D1b — seat the local membership row pointing at the stub seated
        from the invitation's snapshot (or, for an invitation received
        before 0093, pre-seated on receipt). ``list_for_user`` JOINs on
        ``space_members``, so this is what actually surfaces the space in
        the invitee's ``/api/spaces``. No stub (older sender, no metadata
        shipped): log + skip — the space shows up once SPACE_CONFIG_CHANGED
        upserts it. Returns the new seat, or ``None`` when the person sat
        there already or there is no stub."""
        stub = await self._spaces.get(space_id)
        if stub is None:
            log.warning(
                "accept_remote_invite: stub space row missing for"
                " space_id=%s — invitee will see the invite as accepted"
                " but the space won't show up locally until SPACE_CONFIG"
                "_CHANGED upserts the stub. Sender on older protocol?",
                space_id,
            )
            return None
        was_member = await self._spaces.get_member(space_id, user_id) is not None
        member = SpaceMember(
            space_id=space_id,
            user_id=user_id,
            role=SpaceRole.MEMBER.value,
            joined_at=datetime.now(UTC).isoformat(),
        )
        await self._spaces.save_member(member)
        return None if was_member else member

    async def sweep_unjoined_invitation_stubs(self) -> int:
        """Startup (idempotent): drop stubs seated by a private invitation
        before migration 0093 that nobody here ever joined — no local
        member, no accepted invitation — with their snapshot-less pending
        invitations. Such a stub would block the real owner's invitation
        for the same id forever. Returns how many were dropped."""
        dropped = 0
        expired = 0
        for space_id in await self._spaces.list_unjoined_invitation_stubs(
            self._own_instance_id
        ):
            async with self.seating_lock(space_id):
                if space_id not in await self._spaces.list_unjoined_invitation_stubs(
                    self._own_instance_id
                ):
                    continue
                await self._purge_unjoined_stub(space_id)
                expired += await self._spaces.expire_snapshotless_remote_invitations(
                    space_id
                )
                dropped += 1
        if dropped:
            log.warning(
                "spaces: dropped %d stub(s) seated by never-accepted invitations "
                "before 0093, and expired %d of their pending invitation(s) — "
                "the inviter may invite again",
                dropped,
                expired,
            )
        return dropped

    async def decline_remote_invite(
        self,
        *,
        token: str,
        user_id: str,
    ) -> None:
        if self._federation is None:
            raise RuntimeError("federation not attached")
        invite = await self._spaces.get_invitation_by_token(token)
        if invite is None:
            raise InviteExpiredError()
        host_instance = invite.get("remote_instance_id")
        if not host_instance:
            raise ValueError("not a cross-household invite")
        if (
            str(invite.get("status") or "pending") != "pending"
            or str(invite.get("remote_user_id") or "") != user_id
        ):
            # Only the invited user may answer, and only once.
            raise InviteExpiredError()
        await self._send_invite_envelope(
            to_instance_id=host_instance,
            event_type=FederationEventType.SPACE_PRIVATE_INVITE_DECLINE,
            payload={
                "invite_token": token,
                "invitee_user_id": user_id,
            },
        )
        await self._spaces.update_invitation_status(
            invite["id"],
            "declined",
        )
        await self._bus.publish(
            SpaceInviteAnswered(
                space_id=str(invite["space_id"]), user_id=user_id, accepted=False
            )
        )

    async def remove_remote_member(
        self,
        space_id: str,
        *,
        actor_username: str,
        instance_id: str,
        user_id: str,
        banned: bool = False,
    ) -> None:
        """§D1b — drop a remote member + tell their household.

        The content key rotates at once — except for a follower's removal
        that is not a ban (``banned``): that rotation is owed (v_96,
        :meth:`rotation_owed`)."""
        if self._federation is None or self._remote_members is None:
            raise RuntimeError("federation not attached")
        space = await self._require_space(space_id)
        await self._require_admin_or_owner(space, actor_username)
        # Capture role/display BEFORE the tombstone so the LEFT gossip carries
        # the member's last-known attributes.
        removed = await self._remote_members.get(space_id, instance_id, user_id)
        # The seat's last state even when it is already a tombstone (v_44): a
        # seat that ended through a path that did not rotate still names the
        # role it held, and removing it again must retire that authority.
        last = removed or await self._remote_members.get_including_tombstones(
            space_id, instance_id, user_id
        )
        # The household is told FIRST, naming the space: one seated from the
        # host's directory is reached at its GFS mailbox, and that is found
        # per space — on the member card its ``space_instances`` row keeps,
        # and only while our roster still holds a live seat of it
        # (``SpaceMemberDirectory.target_for``). Sent after the seat was
        # dropped and without the space, an admin that reaches the members
        # only through a GFS (a GFS-only delegated admin acting while the
        # owner is away) got "no path" here — and that answer ABORTED the
        # removal half-way: the seat gone on its own household, no gossip,
        # no rekey. Telling is best effort now; the removal always completes.
        await self._tell_removed_household(space_id, instance_id, user_id)
        # With its last live seat the household leaves ``space_instances``
        # (audit-fix, PR #429: no more space content shipped to a household
        # with nobody in the space) — BEFORE the tombstone (see
        # :meth:`_tombstone_remote_seats`): a key minted in between never
        # reaches the household, one minted after is owed.
        still_present = any(
            r.instance_id == instance_id and r.user_id != user_id
            for r in await self._remote_members.list_for_space(space_id)
        )
        if not still_present:
            await self._spaces.remove_space_instance(space_id, instance_id)
        await self._remote_members.remove(space_id, instance_id, user_id)
        await self._bus.publish(
            SpaceRemoteSeatEnded(
                space_id=space_id, instance_id=instance_id, user_id=user_id
            )
        )
        # v_23 — peer-replicate the kick so every member household tombstones
        # this user in their roster.
        await self._emit_member_roster_gossip(
            space,
            user_id=user_id,
            instance_id=instance_id,
            display_name=removed.display_name if removed else None,
            user_pk=removed.user_pk if removed else None,
            role=removed.role if removed else SpaceRole.MEMBER,
            tombstoned=True,
        )
        if banned or last is None or last.role != SpaceRole.SUBSCRIBER:
            await self._rotate_and_distribute_space_key(space_id)
        if (
            last is not None
            and last.instance_id == instance_id
            and last.role == SpaceRole.ADMIN
            and space.owner_instance_id == self._own_instance_id
        ):
            # v_44 — an admin seat ended on the space we host; the rotation
            # service retires the key if that household holds no admin seat
            # any more. (On a delegated admin's household the host learns of
            # the removal from the LEFT gossip above and rotates there.)
            await self._bus.publish(
                SpaceAdminAuthorityRevoked(space_id=space_id, instance_id=instance_id)
            )
        # LAST: every step above still needs the ``remote_instances`` row to
        # reach this household (the REMOVED notice, the roster gossip, the
        # rekey that gives them forward secrecy). Only once they have all
        # gone out does the §D2b seat lose its reason to exist.
        if not still_present:
            await self.revoke_space_session_if_orphaned(instance_id)

    async def redeem_invite_token(
        self,
        token: str,
        *,
        user_id: str,
        issuer_instance_id: str | None = None,
        bootstrap: InviteBootstrapHint | None = None,
        share_location: bool = False,
    ) -> dict:
        """Consume an invite token, possibly via a cross-instance round-trip.

        ``share_location`` — the person agreed to send this household's
        home, rounded to ~1 km, with the redeem: the issuer asked for it
        (``LOCATION_REQUIRED``, the space is a local community) and the SPA
        asked the person. Never sent without it; a local redeem needs none
        (our own home is checked here).

        When ``issuer_instance_id`` is None or matches our own instance,
        falls through to the local :meth:`accept_invite_token` and
        returns ``{space_id, role}``. Otherwise delegates to the
        attached :class:`SpaceInviteTokenRedeemCoordinator` which
        handshakes with the issuer and returns the same shape. Raises
        :class:`SpacePermissionError` (unpaired / banned / denied) or
        ``TimeoutError`` (issuer unreachable).

        ``bootstrap`` carries what the redeeming household read out of a
        public invite blob (§D2b). It is used only when the issuer is
        neither a confirmed peer nor mesh-reachable — the token is then
        the sole authorization and the redeem travels sealed through a
        connection server.
        """
        if issuer_instance_id is None or issuer_instance_id == self._own_instance_id:
            member = await self.accept_invite_token(token, user_id=user_id)
            result: dict = {"space_id": member.space_id, "role": member.role}
            # An admin/mod link seated them as a member and filed a pending
            # elevation; tell the SPA so it can say "you're in as a member,
            # an admin must approve your admin role".
            for r in await self._spaces.list_pending_join_requests(member.space_id):
                if (
                    r["user_id"] == user_id
                    and not r.get("remote_applicant_instance_id")
                    and r.get("requested_role") == SpaceRole.ADMIN.value
                ):
                    result["pending_role"] = SpaceRole.ADMIN.value
                    break
            return result
        if self._redeem_coordinator is None:
            raise SpacePermissionError(
                "cross-instance invite redeem is not available on this host",
            )
        if bootstrap is not None and bootstrap.gfs_url:
            # v_97 — a GFS invite link exists only for a GFS space (global,
            # or private with ``private_gfs``; a grandfathered link turns it
            # on): connected to that very GFS, with ``channel_ring``, first.
            # Not something the body can claim away — without the GFS URL
            # there is no bootstrap leg.
            await self._require_ring_at(bootstrap.gfs_url)
        if bootstrap is not None and bootstrap.space_id:
            # …and a space we already know is a GFS space (its directory
            # listing, a row), like any join. Otherwise (a paired or mesh
            # issuer) the tier comes only with the redeem's answer: the
            # Connect prompt then shows in the space.
            await self._require_gfs_connection(bootstrap.space_id)
        return await self._redeem_coordinator.request_redeem(
            token,
            viewer_user_id=user_id,
            issuer_instance_id=issuer_instance_id,
            bootstrap=bootstrap,
            join_location=await join_location_for(
                self._federation_repo, share_location=share_location
            ),
        )

    async def accept_invite_token(
        self,
        token: str,
        *,
        user_id: str,
    ) -> SpaceMember:
        """Consume an invite token and seat ``user_id`` in the role it grants.

        The seat comes off the stored row — ``member``, ``subscriber``,
        ``moderator`` or ``admin`` (the last seated as ``member`` plus a
        pending elevation), decided by whoever minted the link. A
        ``subscriber`` link seats a subscriber whatever the space's
        "strangers may subscribe" setting says: that setting governs people
        who walked up on their own; this one was invited by name.
        """
        # §13.7 rides INSIDE the atomic UPDATE (``redeemer_user_id``), the
        # same way the cross-household redeem does it. Consuming first and
        # checking the ban afterwards spent a use on every refusal and
        # never refunded it, so a banned member could exhaust a twenty-use
        # link in twenty clicks — and the differential answer told them
        # their own ban status one attempt at a time.
        row = await self._spaces.consume_invite_token(
            token,
            redeemer_user_id=user_id,
        )
        if row is None:
            # ``None`` is now ambiguous — dead token, or live token plus a
            # banned redeemer — because neither moves the counter. The SPA
            # renders the two differently ("this link is no longer valid"
            # vs "you're banned from this space"), so resolve it with a
            # read. No use was spent either way, and the answer is about
            # the caller's own household, so it is not an oracle.
            peek = await self._spaces.get_live_invite_token(token)
            if peek is not None and await self._spaces.is_banned(
                str(peek["space_id"]),
                user_id,
            ):
                raise BannedFromSpaceError()
            raise InviteExpiredError()
        space_id = row["space_id"]
        seat = SpaceRole(row.get("role") or SpaceRole.MEMBER.value)
        # A local community: an invite link is no override. Refused (or,
        # near the edge, turned into a join request for the admins) AFTER
        # the consume — a dead or banned token answers as before, no oracle —
        # and the use is handed back.
        hosted = await self._spaces.get(space_id)
        if hosted is not None:
            try:
                await self._seat_or_review(hosted, user_id)
            except SpacePermissionError:
                await self._spaces.release_invite_token_use(token)
                raise
        # §CP.F1 — an invite link must not seat an under-age protected minor
        # in an age-restricted space. (The token is already consumed above;
        # a blocked minor burns one use, which beats letting them in.)
        if self._child_protection is not None:
            await self._child_protection.check_space_age_gate(space_id, user_id)
        # An ADMIN/mod link does NOT grant admin straight through (owner
        # decision, 2026-09-19): a link can leak or be forwarded, and admin
        # carries kick/ban/config. The redeemer is seated as a MEMBER now and
        # the elevation waits for the owner's click — approving runs the
        # existing owner-only :meth:`set_role`. A leaked admin link is
        # therefore at worst a revocable member. Member/subscriber links keep
        # seating straight through (the token is the authorization).
        pending_role: str | None = None
        if seat is SpaceRole.ADMIN:
            pending_role = SpaceRole.ADMIN.value
            seat = SpaceRole.MEMBER
        member = SpaceMember(
            space_id=space_id,
            user_id=user_id,
            role=seat,
            joined_at=datetime.now(UTC).isoformat(),
        )
        await self._spaces.save_member(member)
        await self._bus.publish(
            SpaceMemberJoined(
                space_id=space_id,
                user_id=user_id,
                role=seat,
            )
        )
        # v_23 — peer-replicate the seat to every member household, exactly
        # like :meth:`add_member` and a promotion do: a ``moderator`` link's
        # seat federates like a promoted moderator (the gossip floors it at
        # v_30 like a subscriber). Skipped gracefully when we hold no seed.
        space = await self._spaces.get(space_id)
        if space is not None:
            joined = await self._users.list_by_ids({user_id})
            await self._emit_member_roster_gossip(
                space,
                user_id=user_id,
                instance_id=self._own_instance_id or "",
                display_name=joined[0].display_name if joined else None,
                user_pk=joined[0].public_key if joined else None,
                role=seat,
                tombstoned=False,
            )
        if pending_role is not None:
            await self._file_admin_elevation(space_id, user_id)
        return member

    async def _file_admin_elevation(
        self,
        space_id: str,
        user_id: str,
        *,
        remote_instance_id: str | None = None,
        remote_pk: str | None = None,
    ) -> None:
        """Record a pending admin/mod elevation for a just-seated member.

        An admin/mod invite link seats the redeemer as a member and files
        this; the owner approves it with a click (:meth:`approve_join_request`
        runs the owner-only :meth:`set_role` / :meth:`set_remote_member_role`).
        Idempotent — a second admin-link redeem does not stack a second
        request — and a no-op when the user already holds admin/owner.

        SECURITY: one request per (household, user id), never per user id
        alone. A remote ``user_id`` is whatever the redeeming household
        sends, so somebody holding a leaked admin link could redeem first
        under a victim's user id and, with a user-id-only key, swallow the
        victim's own request — leaving the owner one row, the wrong
        household's. Each household's request is its own row, shown with
        its own household ID.
        """
        if remote_instance_id is None:
            existing = await self._spaces.get_member(space_id, user_id)
            if existing is not None and existing.role in (
                SpaceRole.ADMIN,
                SpaceRole.OWNER,
            ):
                return
        pending = await self._spaces.list_pending_join_requests(space_id)
        for r in pending:
            if (
                r["user_id"] == user_id
                and (r.get("remote_applicant_instance_id") or None)
                == (remote_instance_id or None)
                and r.get("requested_role") == SpaceRole.ADMIN.value
            ):
                return
        # The read above is only the cheap path: two redeems arriving
        # together both pass it. The unique index (migration 0148) lets one
        # insert through; the other gets the id on file and announces nothing.
        new_id = uuid.uuid4().hex
        rid = await self._spaces.save_join_request(
            space_id,
            user_id,
            requested_role=SpaceRole.ADMIN.value,
            remote_applicant_instance_id=remote_instance_id,
            remote_applicant_pk=remote_pk,
            request_id=new_id,
        )
        if rid != new_id:
            return
        await self._bus.publish(
            SpaceJoinRequested(
                space_id=space_id,
                user_id=user_id,
                request_id=rid,
                message=None,
            )
        )

    async def file_admin_elevation_request(
        self,
        space_id: str,
        user_id: str,
        *,
        remote_instance_id: str | None = None,
        remote_pk: str | None = None,
    ) -> None:
        """Public entry for the invite-redeem coordinator to file a pending
        admin/mod elevation for a household it just seated as a member over
        the wire. Thin pass-through to :meth:`_file_admin_elevation`."""
        await self._file_admin_elevation(
            space_id,
            user_id,
            remote_instance_id=remote_instance_id,
            remote_pk=remote_pk,
        )

    async def request_join(
        self,
        space_id: str,
        *,
        user_id: str,
        message: str | None = None,
        share_location: bool = False,
    ) -> str | None:
        """A local user asks to join ``space_id``. Returns the pending
        request's id — or ``None`` when they were seated at once: an
        ``open`` space this household hosts needs nobody's approval (the
        about page's Join button).

        Only a space discoverable to the caller takes a request — the set
        whose landing page they may open (:meth:`read_space`): a
        ``public`` / ``global`` space, or a ``household`` space this
        household hosts. A private space is joined by invite only, never
        by a cold request; it, another household's household space, an
        unknown id and an age-gated space hidden from a protected minor
        all answer the read gate's 403 — before the join mode is looked
        at, so the answer says nothing about a space the caller can't
        see."""
        space, seat = await self.read_space(space_id, user_id)
        # Step up (owner 2026-11-26): a follower may ask like anyone — but
        # only where a cold request is allowed at all (a space with a
        # landing page). A follower of a private space was seated by name
        # with the read-only role; its join mode is no way in.
        if seat is not None and (
            seat.role != SpaceRole.SUBSCRIBER or not self._has_landing(space)
        ):
            raise AlreadyMemberError()
        if seat is not None and self._hosted_elsewhere(space):
            # A follower of another household's space asks its host —
            # paired, or through the GFS that lists it — like anyone's
            # request; the approval's member token makes the follower seat a
            # member seat when it is redeemed. What we know here is checked
            # first (join mode, age gate, a request already out).
            if space.join_mode is JoinMode.INVITE_ONLY:
                raise InviteOnlyError()
            if self._child_protection is not None:
                await self._child_protection.check_space_age_gate(space_id, user_id)
            pending = await pending_join_request_id(
                self._spaces,
                space_id,
                user_id,
                household_instance_id=space.owner_instance_id,
            )
            if pending is not None:
                return pending
            return await self.request_join_remote(
                space_id,
                applicant_user_id=user_id,
                host_instance_id=space.owner_instance_id,
                message=message,
                share_location=share_location,
            )
        if space.join_mode is JoinMode.INVITE_ONLY:
            raise InviteOnlyError()
        if await self._spaces.is_banned(space_id, user_id):
            raise BannedFromSpaceError()
        # Asking again while a request is pending answers that request: no
        # second row, and no second local-community check. An open space
        # seats as before — unless it is a local community we host, where a
        # pending request means its check sent the person to review.
        if space.join_mode is not JoinMode.OPEN or (
            hosted_local_area(space, self._own_instance_id) is not None
        ):
            pending = await pending_join_request_id(
                self._spaces, space_id, user_id, household_instance_id=None
            )
            if pending is not None:
                return pending
        # A local community this household hosts: our home (rounded to
        # ~1 km) must not be outside; near the edge even an open space files
        # a request for the admins — answered exactly like any request.
        verdict = await self.require_local_seat(space, seeker_user_id=user_id)
        if (
            space.join_mode is JoinMode.OPEN
            and space.owner_instance_id == self._own_instance_id
            and verdict is not Eligibility.EDGE
        ):
            await self._join_open_space(space, user_id)
            return None
        return await self._file_local_join_request(
            space_id, user_id, message=message, area_verdict=verdict
        )

    async def _join_open_space(self, space: Space, user_id: str) -> None:
        """Seat a local user in an ``open`` space we host — the same seat
        :meth:`accept_local_invite` makes, behind the same §CP.F1 age gate
        (the ban and existing-seat checks ran in :meth:`request_join`)."""
        if self._child_protection is not None:
            await self._child_protection.check_space_age_gate(space.id, user_id)
        await self._seat_local_member(space, user_id, actor_user_id=user_id)

    async def list_pending_join_requests(
        self,
        space_id: str,
        *,
        actor_username: str,
    ) -> list[dict]:
        """Pending join requests for ``space_id``, each enriched with a
        resolved ``display_name`` (admin/owner only).

        The raw row carries only a ``user_id`` — a 32-char hash — so the SPA
        queue showed that for a REMOTE applicant, whose name is not in the
        local household roster (#698). Resolve it here: a remote applicant's
        name comes off its ``space_remote_members`` seat (an admin/mod
        elevation is already seated), a local applicant's from the user repo.
        ``None`` when unknown, so the SPA keeps its own fallback.
        """
        space = await self._require_space(space_id)
        await self._require_admin_or_owner(space, actor_username)
        rows = await self._spaces.list_pending_join_requests(space_id)
        out: list[dict] = []
        for row in rows:
            enriched = dict(row)
            name: str | None = None
            instance_id = row.get("remote_applicant_instance_id")
            user_id = str(row.get("user_id") or "")
            if instance_id and self._remote_members is not None:
                seat = await self._remote_members.get(
                    space_id, str(instance_id), user_id
                )
                if seat is not None:
                    name = seat.display_name
            elif not instance_id:
                user = await self._users.get_by_user_id(user_id)
                if user is not None:
                    name = user.display_name
            enriched["display_name"] = name
            # Asked through the GFS (v_84): the names the applicant sent,
            # marked as such — nobody vouched for them.
            names = unverified_names(row)
            enriched.pop("gfs_relay", None)
            enriched["via_gfs"] = names is not None
            if names is not None:
                enriched["unverified_name"], enriched["unverified_household"] = names
            out.append(enriched)
        return out

    async def _pending_join_request(
        self, request_id: str, *, actor_username: str, space_id: str | None
    ) -> tuple[dict, Space, SpaceMember]:
        """The join request an admin answers, with its space and the
        admin's seat. Refuses a request of another space than the one the
        caller named (404), a caller who is no admin there (403) and a
        request already answered (409 — two admins racing: the loser hears
        who won, not an error)."""
        row = await self._spaces.get_join_request(request_id)
        if row is None or (space_id is not None and row["space_id"] != space_id):
            raise NotFoundError(f"join request {request_id!r} not found")
        space = await self._require_space(row["space_id"])
        actor_member = await self._require_admin_or_owner(space, actor_username)
        if str(row.get("status") or "pending") != "pending":
            raise await self._join_request_handled(row)
        return row, space, actor_member

    async def _join_request_flags(self, space: Space, row: dict) -> tuple[str, ...]:
        """Why *row* may not be approved with one tap — the rule the
        "Needs you" row was built with (:func:`join_request_flags`), checked
        again now: the pairing may have ended since. Without a federation
        repo a remote applicant's household counts as unpaired (fail
        closed)."""
        household = row.get("remote_applicant_instance_id")
        paired = False
        if household and self._federation_repo is not None:
            peer = await self._federation_repo.get_instance(str(household))
            paired = peer is not None and peer.status is PairingStatus.CONFIRMED
        return join_request_flags(row, min_age=space.min_age, household_paired=paired)

    async def _join_request_handled(self, row: dict) -> JoinRequestHandledError:
        """The 409 for an answered request, naming who answered it."""
        reviewer = row.get("reviewed_by")
        who = await self._users.get_by_user_id(reviewer) if reviewer else None
        return JoinRequestHandledError(
            params={
                "status": str(row.get("status") or ""),
                "by": who.display_name if who is not None else "",
            }
        )

    async def _answer_join_request(
        self, request_id: str, status: str, *, reviewed_by: str | None
    ) -> None:
        """Move the request out of ``pending`` — atomically, so of two admins
        answering at once exactly one wins. Every side effect (seat, invite
        token, federation answer, domain event) runs after this; the loser
        gets :class:`JoinRequestHandledError` before any of them."""
        if await self._spaces.answer_join_request(
            request_id, status, reviewed_by=reviewed_by
        ):
            return
        row = await self._spaces.get_join_request(request_id)
        if row is None:
            raise NotFoundError(f"join request {request_id!r} not found")
        raise await self._join_request_handled(row)

    async def approve_join_request(
        self,
        request_id: str,
        *,
        actor_username: str,
        space_id: str | None = None,
        via: str = APPROVE_VIA_REVIEW,
    ) -> SpaceMember | None:
        """Approve a pending join request (of ``space_id``, when given).

        For local applicants, seats the user as a member and returns the
        :class:`SpaceMember`. For §D2 remote applicants, instead produces
        a short-TTL single-use invite token, fires it back via a
        :data:`SPACE_JOIN_REQUEST_APPROVED` envelope, and returns None —
        the applicant's household finalises the join with
        :meth:`accept_invite_token`. A request already answered raises
        :class:`JoinRequestHandledError`.

        ``via`` says where the approval came from. A one-tap approval
        (:data:`APPROVE_VIA_INLINE`, the "Needs you" list) of a request
        with any :data:`~socialhome.domain.space.JOIN_REQUEST_FLAGS` —
        worked out here, never taken from the client — raises
        :class:`ReviewRequiredError` and changes nothing: such a request is
        decided on the review page (:data:`APPROVE_VIA_REVIEW`).
        """
        actor = await self._users.get(actor_username)
        assert actor is not None
        row, space, actor_member = await self._pending_join_request(
            request_id, actor_username=actor_username, space_id=space_id
        )
        if via == APPROVE_VIA_INLINE:
            flags = await self._join_request_flags(space, row)
            if flags:
                raise ReviewRequiredError(flags)
        elif via != APPROVE_VIA_REVIEW:
            raise ValueError(f"unknown approval source {via!r}")
        remote_instance = row.get("remote_applicant_instance_id")
        # P7b — a request filed before its person or household was banned is
        # never approved (a remote approval would only mint a dead token).
        if await banned_from_space(
            self._spaces,
            str(row["space_id"]),
            user_id=str(row["user_id"]),
            instance_id=str(remote_instance) if remote_instance else None,
        ):
            raise UserBannedError()
        # An admin/mod elevation (the applicant is ALREADY a member; an
        # admin link filed this). Approving is the owner's click that runs
        # the existing owner-only promote — ``set_role`` for a local member,
        # ``set_remote_member_role`` for a §D2 one (which federates the
        # role change and the signing-seed share). Both re-check the
        # ``role_change_allowed`` matrix, under which only the owner makes
        # an admin, so an admin who is not the owner cannot approve an admin
        # grant here either — and that is checked BEFORE the request is
        # marked approved, so a refused click does not consume it.
        if row.get("requested_role") == SpaceRole.ADMIN.value:
            self._require_role_host(space)
            if remote_instance:
                seat = (
                    await self._remote_members.get(
                        row["space_id"], remote_instance, row["user_id"]
                    )
                    if self._remote_members is not None
                    else None
                )
            else:
                seat = await self._spaces.get_member(row["space_id"], row["user_id"])
            current = seat.role if seat is not None else SpaceRole.MEMBER.value
            if not role_change_allowed(actor_member.role, current, SpaceRole.ADMIN):
                raise SpacePermissionError(
                    "only the space owner can approve an admin grant",
                )
            await self._answer_join_request(
                request_id, "approved", reviewed_by=actor.user_id
            )
            if remote_instance:
                await self.set_remote_member_role(
                    row["space_id"],
                    actor_username=actor_username,
                    instance_id=remote_instance,
                    user_id=row["user_id"],
                    role=SpaceRole.ADMIN.value,
                )
                await self._bus.publish(
                    SpaceJoinApproved(
                        space_id=row["space_id"],
                        user_id=row["user_id"],
                        request_id=request_id,
                        approved_by=actor.user_id,
                    )
                )
                return None
            await self.set_role(
                row["space_id"],
                actor_username=actor_username,
                user_id=row["user_id"],
                role=SpaceRole.ADMIN.value,
            )
            await self._bus.publish(
                SpaceJoinApproved(
                    space_id=row["space_id"],
                    user_id=row["user_id"],
                    request_id=request_id,
                    approved_by=actor.user_id,
                )
            )
            return await self._spaces.get_member(row["space_id"], row["user_id"])
        # §CP.F1 — a protected minor must not be seated in an over-age space
        # via the request→approve flow either. Check BEFORE flipping the
        # request to "approved" so a blocked minor's request stays pending
        # (never "approved but unseated"). No-op for remote applicants (no
        # local protection record) and when CP isn't wired.
        if self._child_protection is not None and not remote_instance:
            await self._child_protection.check_space_age_gate(
                row["space_id"],
                row["user_id"],
            )
        # A local community: the approval IS the decision (near the edge
        # included) — nothing is re-checked, and the location the request
        # carried was never kept. A remote applicant's redeem of the token
        # minted below is seated on this approval
        # (``has_approved_join_request``).
        if remote_instance:
            # §D2 — cross-household approval: a bound single-use token,
            # federated back; the applicant's household redeems it.
            await self._approve_remote_join_request(
                row, request_id, reviewed_by=actor.user_id, role=SpaceRole.MEMBER
            )
            await self._bus.publish(
                SpaceJoinApproved(
                    space_id=row["space_id"],
                    user_id=row["user_id"],
                    request_id=request_id,
                    approved_by=actor.user_id,
                )
            )
            return None
        await self._answer_join_request(
            request_id, "approved", reviewed_by=actor.user_id
        )
        await self._bus.publish(
            SpaceJoinApproved(
                space_id=row["space_id"],
                user_id=row["user_id"],
                request_id=request_id,
                approved_by=actor.user_id,
            )
        )
        held = await self._spaces.get_member(row["space_id"], row["user_id"])
        if held is not None and held.role != SpaceRole.SUBSCRIBER:
            # Seated another way since the request was filed (a promotion,
            # an invite): the approval changes nothing — never a member
            # written over an admin, by any admin.
            return held
        # The seat every local join makes — the row (over a follower seat
        # on a step up), SpaceMemberJoined and the v_23 roster gossip, so
        # member households learn the new member (or the stepped-up role).
        return await self._seat_local_member(
            space, row["user_id"], actor_user_id=actor.user_id
        )

    async def _approve_remote_join_request(
        self,
        row: dict,
        request_id: str,
        *,
        reviewed_by: str | None,
        role: SpaceRole,
    ) -> str:
        """Approve a REMOTE applicant's pending request — the one path every
        remote approval takes (an admin's click, an auto-approved follow).

        Moves the request to ``approved`` (once — a second answer raises
        :class:`JoinRequestHandledError` before anything is minted), mints a
        single-use token bound to the applicant household and person with
        ``role`` as its seat, and answers the applicant: through the GFS
        when the request came that way (v_84), else directly or over the
        mesh. ``reviewed_by`` is the admin who decided, ``None`` for an
        automatic approval (then the answer names nobody). Returns the
        token. Raises ``RuntimeError`` without federation.
        """
        if self._federation is None:
            raise RuntimeError(
                "space_service: federation not attached; "
                "cannot approve remote join request",
            )
        remote_instance = str(row["remote_applicant_instance_id"])
        await self._answer_join_request(request_id, "approved", reviewed_by=reviewed_by)
        # Asked through the GFS (v_84): the answer may wait in the GFS
        # queue while the applicant is offline, and the applicant then
        # retries its redeem — so its token lives as long as both.
        via_gfs = bool(row.get("gfs_relay")) and self._gfs_join is not None
        ttl = APPROVAL_TOKEN_TTL if via_gfs else timedelta(minutes=5)
        expires = (datetime.now(UTC) + ttl).isoformat()
        token = await self._spaces.create_invite_token(
            row["space_id"],
            # An automatic approval has no admin behind it: the token is the
            # applicant's own (it is bound to them anyway).
            created_by=reviewed_by or str(row["user_id"]),
            uses=1,
            expires_at=expires,
            role=role.value,
            # Redeemable by the approved household and person only — an
            # approval is not a link to pass on.
            bound_instance_id=remote_instance,
            bound_user_id=str(row["user_id"]),
        )
        if via_gfs:
            assert self._gfs_join is not None
            await self._gfs_join.send_answer(
                row,
                answer="approved",
                invite_token=token,
                token_expires_at=expires,
            )
        else:
            # Direct when paired, else over the mesh (sealed end to end):
            # an applicant whose request came from a link redeem or an
            # invite accept may not be paired with us.
            await self._federation.send_with_mesh_fallback(
                to_instance_id=remote_instance,
                event_type=FederationEventType.SPACE_JOIN_REQUEST_APPROVED,
                payload={
                    "request_id": request_id,
                    "space_id": row["space_id"],
                    "invite_token": token,
                    **({"reviewed_by": reviewed_by} if reviewed_by else {}),
                },
            )
        return token

    async def approve_remote_follow(
        self,
        *,
        space_id: str,
        instance_id: str,
        user_id: str,
        request_id: str,
        applicant_identity_pk: bytes | None = None,
        applicant_anchor: object = None,
        applicant_pk: str | None = None,
        area_verdict: Eligibility | None = None,
        gfs_relay: str | None = None,
    ) -> bool:
        """Host side of a remote follow (v_96): a join request with
        ``requested_role = subscriber``, approved automatically while the
        space takes followers.

        Everything is re-checked here, failing closed (``False``, logged,
        nothing stored or sent): FIRST the person-ID anchor (P5) —
        ``derive_user_id(applicant_identity_pk, applicant_anchor)`` must be
        ``user_id`` (:func:`user_id_proven`; ``applicant_identity_pk`` is the
        key we pin for household ``instance_id``, or a GFS request's sealed
        key bound to it), so an applicant can only follow as one of its own
        people, never as somebody else nor one of ours —, then a live (not
        dissolved / archived) public or global space this household hosts,
        ``allow_subscribers`` on (:func:`takes_follows`), an ``INSIDE``
        ``area_verdict`` for a local community, the person not banned, no
        live seat of theirs from that household already
        (a member who follows keeps their seat), and ``request_id`` not used
        before. The join mode does not matter — following is not joining as
        a member. The request is kept (approved; no admin bell — a follow
        needs nobody) and answered with a token bound to the household and
        person for a ``subscriber`` seat, the way an admin's approval answers
        (:meth:`_approve_remote_join_request`). ``gfs_relay`` — the request
        came through a GFS (v_84) and is answered the same way.
        """
        if self._federation is None or not self._own_instance_id:
            log.warning("follow from %s: federation not attached", instance_id)
            return False
        if not user_id_proven(applicant_identity_pk, applicant_anchor, user_id):
            log.info(
                "follow from %s for space %s refused: user id %s is not proven "
                "by the household's identity key",
                instance_id,
                space_id,
                user_id,
            )
            return False
        if self._remote_members is None:
            # "Not seated already" cannot be proved: never approve blind.
            log.warning(
                "follow from %s for space %s dropped: remote seat store not wired",
                instance_id,
                space_id,
            )
            return False
        space = await self._spaces.get(space_id)
        if space is None or not takes_follows(space, self._own_instance_id):
            log.info(
                "follow from %s for space %s refused: not a live public / "
                "global space hosted here that takes followers",
                instance_id,
                space_id,
            )
            return False
        if (
            hosted_local_area(space, self._own_instance_id) is not None
            and area_verdict is not Eligibility.INSIDE
        ):
            # Following a local community is inside only (owner 2026-11-23);
            # the callers check it too — this is the last word.
            log.info(
                "follow from %s refused: not inside the local community %s",
                instance_id,
                space_id,
            )
            return False
        if await banned_from_space(
            self._spaces, space_id, user_id=user_id, instance_id=instance_id
        ):
            log.info("follow from %s refused: banned from %s", instance_id, space_id)
            return False
        if await self._remote_members.get(space_id, instance_id, user_id) is not None:
            log.info(
                "follow from %s for space %s: already seated — nothing to do",
                instance_id,
                space_id,
            )
            return False
        if await self._spaces.get_join_request(request_id) is not None:
            log.info(
                "follow from %s for space %s: request id already used",
                instance_id,
                space_id,
            )
            return False
        rid = await self._spaces.save_join_request(
            space_id,
            user_id,
            remote_applicant_instance_id=instance_id,
            remote_applicant_pk=applicant_pk,
            request_id=request_id,
            area_verdict=area_verdict.value if area_verdict is not None else None,
            gfs_relay=gfs_relay,
        )
        row = await self._spaces.get_join_request(rid)
        if row is None:
            return False
        await self._approve_remote_join_request(
            row, rid, reviewed_by=None, role=SpaceRole.SUBSCRIBER
        )
        return True

    async def deny_join_request(
        self,
        request_id: str,
        *,
        actor_username: str,
        space_id: str | None = None,
    ) -> None:
        """Decline a pending join request (of ``space_id``, when given) —
        only an admin or the owner of its space, and only once."""
        actor = await self._users.get(actor_username)
        assert actor is not None
        r, _space, _seat = await self._pending_join_request(
            request_id, actor_username=actor_username, space_id=space_id
        )
        await self._answer_join_request(request_id, "denied", reviewed_by=actor.user_id)
        remote_instance = r.get("remote_applicant_instance_id")
        if remote_instance and r.get("gfs_relay") and self._gfs_join is not None:
            # Asked through the GFS (v_84): answered the same way.
            await self._gfs_join.send_answer(r, answer="denied")
        elif remote_instance and self._federation is not None:
            await self._federation.send_with_mesh_fallback(
                to_instance_id=remote_instance,
                event_type=FederationEventType.SPACE_JOIN_REQUEST_DENIED,
                payload={
                    "request_id": request_id,
                    "space_id": r["space_id"],
                    "reviewed_by": actor.user_id,
                },
            )
        await self._bus.publish(
            SpaceJoinDenied(
                space_id=r["space_id"],
                user_id=r["user_id"],
                request_id=request_id,
                denied_by=actor.user_id,
            )
        )

    async def decline_gfs_join_requests(
        self, space_id: str, *, actor_username: str
    ) -> int:
        """Decline every pending request to *space_id* that came through
        the GFS (v_84) — anyone on a GFS can ask, so an admin clears a flood
        in one go. Each is declined like one by one (the applicant is told).
        Requests of this household's people or of a paired household are
        left alone. Admin / owner only. Returns how many."""
        space = await self._require_space(space_id)
        await self._require_admin_or_owner(space, actor_username)
        declined = 0
        for row in await self._spaces.list_pending_gfs_join_requests(space_id=space_id):
            try:
                await self.deny_join_request(
                    str(row["id"]), actor_username=actor_username, space_id=space_id
                )
            except JoinRequestHandledError:
                continue  # answered meanwhile (another admin)
            declined += 1
        return declined

    async def expire_due_join_requests(self) -> int:
        """Mark pending join requests past ``expires_at`` expired (both the
        host's and our own outgoing ones). Frees their slot under the cap of
        requests from the GFS (v_84). Returns how many.

        The same sweep prunes what a settled remote approval leaves behind
        (v_96: GFS follows add up to 120 approved rows and bound tokens per
        hour per space): a follow's approved row and a bound token once
        neither can be used any more — past the window an approval is
        honoured for (:data:`APPROVAL_HONOURED_DAYS`, which outlives every
        bound token's expiry), the token spent or expired
        (``prune_settled_remote_approvals``)."""
        expired = 0
        for row in await self._spaces.list_expired_join_requests():
            if await self._spaces.answer_join_request(str(row["id"]), "expired"):
                expired += 1
        pruned = await self._spaces.prune_settled_remote_approvals(
            older_than_days=APPROVAL_HONOURED_DAYS
        )
        if pruned:
            log.info("join requests: pruned %d settled approval row(s)", pruned)
        return expired

    async def request_join_remote(
        self,
        space_id: str,
        *,
        applicant_user_id: str,
        host_instance_id: str,
        message: str | None = None,
        share_location: bool = False,
        requested_role: SpaceRole | None = None,
    ) -> str:
        """§D2 — applicant side: federate a join-request to a remote
        global-space host. The host must be a CONFIRMED peer. Persists
        a local pending-request row keyed by the generated
        ``request_id`` so :meth:`on_remote_join_request_approved` can
        match the inbound approval back to this user.

        ``share_location`` — the person agreed to send this household's
        home, rounded to ~1 km, with the request (a local community's host
        decides on it; :func:`join_location_for`). Without it nothing about
        the home leaves this household.

        ``requested_role`` — :attr:`SpaceRole.SUBSCRIBER` makes it a follow
        (v_96), which the host approves on its own while the space takes
        followers. A paired host below v_96 raises :class:`HostTooOldError`
        (it would file it as an ordinary request to join as a member).
        """
        if self._federation is None or self._federation_repo is None:
            raise RuntimeError("federation not attached")
        # v_97 — a GFS space only with a GFS connection (firm consent):
        # every remote join, request and follow passes here, paired or
        # through the GFS. Nothing is sent without it.
        await self._require_gfs_connection(space_id)
        peer = await self._federation_repo.get_instance(host_instance_id)
        if (
            peer is None
            or peer.status is not PairingStatus.CONFIRMED
            # A space-session seat (another space of this host, joined by
            # link or through the GFS) is no pairing: the host refuses a
            # SPACE_JOIN_REQUEST from it.
            or peer.source is InstanceSource.SPACE_SESSION
        ):
            # Not paired: a global space a GFS of ours lists under this very
            # host is asked through that GFS, sealed (v_84). Anything else
            # still needs a pairing.
            if (
                self._gfs_join is not None
                and await self._gfs_join.host_of_listing(space_id) == host_instance_id
            ):
                # Only a global space is asked through a GFS: even with its
                # directory row gone (the pin outlives it), a GFS space.
                if self._gfs is None or not await self._gfs.ring_connected():
                    raise GfsConnectionRequiredError()
                return await self._gfs_join.request_join(
                    space_id,
                    applicant_user_id=applicant_user_id,
                    host_instance_id=host_instance_id,
                    message=message,
                    requested_role=requested_role,
                )
            raise HostNotPairedError()
        follow = requested_role is SpaceRole.SUBSCRIBER
        if requested_role is not None and not follow:
            raise ValueError(f"cannot ask for the {requested_role!r} role")
        if follow and not await self._federation.peer_supports(
            host_instance_id,
            min_version=FederationCapability.MIN_FOR_SUBSCRIBER_SEATS,
        ):
            raise HostTooOldError(host_instance_id, feature="follow")
        location = await join_location_for(
            self._federation_repo, share_location=share_location
        )
        applicant = await self._users.get_by_user_id(applicant_user_id)
        # Persist locally so the inbound APPROVED handler can look up
        # the applicant_user_id; there's no host-side space row locally.
        # §Audit #11: route through ``save_join_request`` rather than
        # poking the repo's private ``_db`` — no SQL in services.
        request_id = await self._spaces.save_join_request(
            space_id,
            applicant_user_id,
            message=message,
            # A follow is answered at once or dropped without a word: a
            # short wait, so a dropped one is asked again (follow_space).
            ttl_days=FOLLOW_REQUEST_TTL / timedelta(days=1) if follow else 7,
            remote_applicant_instance_id=host_instance_id,
        )
        await self._federation.send_event(
            to_instance_id=host_instance_id,
            event_type=FederationEventType.SPACE_JOIN_REQUEST,
            payload={
                "request_id": request_id,
                "space_id": space_id,
                "user_id": applicant_user_id,
                # P5 — proves ``user_id`` against our identity key; a follow
                # is approved on it (the redeem of the token proves again).
                **(
                    {"user_anchor": applicant.person_anchor}
                    if applicant is not None
                    else {}
                ),
                "message": message,
                # Only with consent, only to the host, inside the envelope's
                # encrypted payload (§25.8.21) — never stored here.
                **({"join_location": location} if location is not None else {}),
                # v_96 — a follow; sealed with the rest of the payload.
                **({"requested_role": SpaceRole.SUBSCRIBER.value} if follow else {}),
            },
            space_id=space_id,
        )
        return request_id

    async def on_remote_join_request_approved(
        self,
        request_id: str,
        *,
        invite_token: str,
    ) -> None:
        """Auto-consume the invite token returned with a
        :data:`SPACE_JOIN_REQUEST_APPROVED` envelope so the applicant
        becomes a space member without further UI clicks.
        """
        r = await self._spaces.get_join_request(request_id)
        if r is None:
            return
        user_id = r.get("user_id")
        if not user_id:
            return
        # The host-minted invite token row lives in the HOST's DB, not
        # ours — ``remote_applicant_instance_id`` carries that host. Route
        # through the cross-instance redeem path (consumes on the host and
        # seats locally). For a LOCAL approval (host None/self),
        # redeem_invite_token falls back to accept_invite_token.
        host = r.get("remote_applicant_instance_id")
        if r.get("gfs_relay"):
            # Asked through the GFS (v_84): its coordinator seats the person
            # (and retries until the token expires) — not this handler.
            return
        try:
            await self.redeem_invite_token(
                invite_token,
                user_id=user_id,
                issuer_instance_id=host,
            )
        except KeyError:
            # Token already consumed/replayed — expected on a duplicate
            # APPROVED envelope; nothing to seat.
            log.debug(
                "join-request %s approval: token already consumed for space=%s user=%s",
                request_id,
                r.get("space_id"),
                user_id,
            )
        except (SpacePermissionError, TimeoutError) as exc:
            # A genuine failure — host unreachable, denied, or banned.
            # Don't crash the inbound pipeline, but surface it: a silent
            # drop here strands the applicant with no membership and no
            # signal. No existing "join failed" notification event to
            # publish, so the WARNING log is the observable signal.
            log.warning(
                "join-request %s approval failed to seat user=%s in "
                "space=%s via host=%s: %s",
                request_id,
                user_id,
                r.get("space_id"),
                host,
                exc,
            )

    # ── Space posts ────────────────────────────────────────────────────

    async def create_post(
        self,
        space_id: str,
        *,
        author_user_id: str,
        type: PostType | str,
        content: str | None = None,
        media_url: str | None = None,
        image_urls: tuple[str, ...] | list[str] = (),
        file_meta: FileMeta | None = None,
        location: LocationData | None = None,
        linked_highlight_id: str | None = None,
        hidden_from_feed: bool = False,
        no_link_preview: bool = False,
        attachments: dict | None = None,
    ) -> Post:
        """Create a post in the space, subject to the feature's access level.

        Returns the persisted :class:`Post` for `open` / admin paths. For
        `moderated` access where the author isn't content authority, the
        post (with its ``attachments`` — poll / schedule / Bazaar listing)
        enters the moderation queue and :class:`ContentQueuedForReview` is
        raised: nothing is persisted until approval.
        """
        space = await self._require_writable_space(space_id)
        author = await self._users.get_by_user_id(author_user_id)
        if author is None:
            raise NotFoundError(f"user {author_user_id!r} not found")
        member = await self._spaces.get_member(space_id, author_user_id)
        if member is None:
            raise SpacePermissionError("not a member of this space")
        self._assert_writable_member(member, action="post")
        if not space.features.allows(type):
            raise SpacePermissionError(f"space does not allow {type!r} posts")

        post_type = _coerce_post_type(type)
        image_urls_tuple = tuple(image_urls)
        _validate_space_content(
            post_type,
            content,
            file_meta,
            location,
            image_urls_tuple,
        )
        # Local uploads only (docs/principles.md "No third-party fetches"):
        # a remote URL leaks every member's IP and receivers drop it.
        media_url = optional_local_media_ref(media_url)
        image_urls_tuple = require_local_media_refs(image_urls_tuple)
        file_url = file_meta.url if file_meta is not None else None
        # Each reference refused under its own field (Fable M7).
        for refs, field in (
            ((media_url,), "media_url"),
            ((file_url,), "file_meta"),
            (image_urls_tuple, "image_urls"),
        ):
            await self._require_openable_media(
                refs, user_id=author_user_id, field=field
            )
        clean_attachments = self._post_attachments.validate(post_type, attachments)
        # ``posts_access`` is enforced on EVERY household from its own copy
        # of the features — the host and each member household's stub
        # alike: ADMIN_ONLY refuses a non-admin's post here, before it can
        # federate (receivers refuse it again, ``access_admits``). A
        # MODERATED post queues on whichever household its author is on
        # and goes to the space's reviewers like every other feature's
        # item (v_43, federated moderation).
        decision = await self._gate(
            space, author.user_id, "posts", ContentAction.CREATE, True
        )
        # v_97 (2A) — after the gate: a file another place names too gets a
        # copy of its own for this space (a FILE post's file too, review
        # H3e), so every path carries it like the space's own.
        own = await self._space_media_copies(
            (media_url, file_url, *image_urls_tuple), space_id=space_id
        )
        media_url = own(media_url)
        image_urls_tuple = tuple(own(u) or u for u in image_urls_tuple)
        if file_meta is not None and file_url:
            file_meta = replace(file_meta, url=own(file_url) or file_url)

        # Truncate to 4dp at the service boundary regardless of what the
        # client sent — the column never holds higher precision than the
        # federated form (§GPS truncation).
        if location is not None:
            location = LocationData(
                lat=truncate_coord(location.lat) or 0.0,
                lon=truncate_coord(location.lon) or 0.0,
                label=location.label,
            )

        # Built here from the post's own text (the client can only opt
        # out); rides inside the encrypted post payload to the members.
        link_preview = (
            await self._link_previews.preview_for_post(
                post_type=post_type,
                content=content,
                user_id=author.user_id,
                no_link_preview=bool(no_link_preview),
            )
            if self._link_previews is not None
            else None
        )

        post = Post(
            # Owner-bound (v_36): no other household can announce this
            # id first as its own user's post.
            id=mint_owner_bound_id(
                SPACE_POST_KIND, space_id=space_id, owner_user_id=author.user_id
            ),
            author=author.user_id,
            type=post_type,
            created_at=datetime.now(UTC),
            content=content,
            media_url=None if post_type is PostType.IMAGE else media_url,
            image_urls=image_urls_tuple,
            file_meta=file_meta,
            location=location,
            linked_highlight_id=linked_highlight_id,
            hidden_from_feed=hidden_from_feed,
            no_link_preview=bool(no_link_preview),
            link_preview=link_preview,
        )
        if decision is AccessDecision.QUEUE:
            await self._submit_for_review(
                space_id,
                author.user_id,
                "posts",
                ContentAction.CREATE,
                payload=post_to_queue_payload(post, clean_attachments),
            )

        await self._persist_post(space_id, post)
        if clean_attachments:
            await self._post_attachments.apply(space_id, post, clean_attachments)
        return post

    async def get_space_post(self, space_id: str, post_id: str) -> Post | None:
        """The post ``post_id`` of ``space_id`` (deleted included), else None."""
        got = await self._posts.get(post_id)
        if got is None or got[0] != space_id:
            return None
        return got[1]

    async def publish_approved_post(
        self,
        space_id: str,
        post: Post,
        *,
        approved_by: str,
        attachments: dict | None = None,
        public_relay: dict | None = None,
    ) -> Post:
        """Publish a post released from the moderation queue — the same
        persist + :class:`SpacePostCreated` path as a direct post, the
        approver named as its ``approved_by`` (v_42). The posts level is
        checked for the APPROVER: ADMIN_ONLY takes a release from an admin
        only. ``public_relay`` is the submitter's author-signed copy the
        queue kept, which a seed holder relays to GFS followers."""
        space = await self._require_writable_space(space_id)
        await self._gate(space, approved_by, "posts", ContentAction.CREATE, False)
        await self._persist_post(
            space_id, post, approved_by=approved_by, public_relay=public_relay
        )
        if attachments:
            await self._post_attachments.apply(space_id, post, attachments)
        return post

    async def _persist_post(
        self,
        space_id: str,
        post: Post,
        *,
        approved_by: str | None = None,
        public_relay: dict | None = None,
    ) -> Post:
        """Persist a Post and publish SpacePostCreated.

        Shared by the direct ``create_post`` path and the moderation-approve
        path so both produce identical state transitions and federation
        broadcasts.
        """
        if await self._posts.save(space_id, post) is None:
            # ``save`` refuses an id already owned by another space.
            # Post ids are uuid4 here, so this is a corruption tripwire.
            raise ValueError(f"post id {post.id!r} already exists in another space")
        await self._bus.publish(
            SpacePostCreated(
                post=post,
                space_id=space_id,
                mentions=await self._mentions().resolve(
                    space_id, post.content, author_id=post.author
                ),
                # The approver of a queued post made it appear — the actor
                # receivers check against the posts level (v_42).
                approved_by=approved_by,
                public_relay=public_relay,
            )
        )
        return post

    async def require_content_access(
        self,
        space_id: str,
        actor_user_id: str,
        feature: str,
        action: ContentAction,
        *,
        owns_target: bool,
    ) -> AccessDecision:
        """The §4.3 access gate for a sibling service that writes this
        space's content through its own repo (the Bazaar's listing edits).
        Raises :class:`AccessAdminOnlyError` on an ADMIN_ONLY refusal."""
        return await self._gate(space_id, actor_user_id, feature, action, owns_target)

    def _mentions(self) -> SpaceMentionResolver:
        """Mention resolver over this household's view of the space's
        members. Built per call so a late ``attach_federation`` (which
        brings the remote-member roster) is always honoured."""
        return SpaceMentionResolver(self._spaces, self._users, self._remote_members)

    async def _edit_mentions(
        self,
        space_id: str,
        before: str | None,
        after: str,
        *,
        author_id: str,
        editor_user_id: str,
    ) -> tuple[Mention, ...]:
        """The mentions an edit newly adds, when the author made it. A
        space admin's moderation edit of someone else's words is not the
        author speaking, so it mentions nobody."""
        if editor_user_id != author_id:
            return ()
        return await self._mentions().added(
            space_id, before, after, author_id=author_id
        )

    async def mention_tokens(self, space_id: str) -> dict[str, str | None]:
        """user_id → the @-token (without ``@``) a composer inserts to
        mention that member so it resolves uniquely (``GET .../members``)."""
        return await self._mentions().tokens(space_id)

    async def _post_in_space(
        self, post_id: str, space_id: str | None
    ) -> tuple[str, Post]:
        """``(space_id, post)`` for ``post_id`` — :class:`KeyError` when it
        doesn't exist, or lives in another space than ``space_id`` (when
        given). An id says nothing about its space, so a by-id write under
        ``/api/spaces/{id}/…`` must refuse a row of a different space."""
        got = await self._posts.get(post_id)
        if got is None or (space_id is not None and got[0] != space_id):
            raise NotFoundError(f"space post {post_id!r} not found in this space")
        return got

    async def edit_post(
        self,
        post_id: str,
        *,
        editor_user_id: str,
        new_content: str,
        space_id: str | None = None,
    ) -> Post:
        """Replace a space post's text. ``space_id`` — the route's PATH
        space (§24.11): a post of another space is :class:`KeyError`
        (→ 404, never 403, so the answer confirms nothing) and unchanged."""
        space_id, post = await self._post_in_space(post_id, space_id)
        if post.deleted:
            raise NotFoundError("post already deleted")
        # Verifies space exists + is writable (not archived) — raises if not.
        space = await self._require_writable_space(space_id)
        if post.author != editor_user_id:
            # Content-authority override (owner / admin / moderator)
            editor = await self._users.get_by_user_id(editor_user_id)
            if editor is None:
                raise PermissionError("not authorised")
            member = await self._spaces.get_member(space_id, editor_user_id)
            if member is None or member.role not in CONTENT_AUTHORITY_ROLES:
                raise PermissionError(
                    "only the author or a space moderator can edit",
                )
        await self._gate(
            space,
            editor_user_id,
            "posts",
            ContentAction.EDIT,
            post.author == editor_user_id,
        )
        _validate_text_length(new_content, limit=MAX_POST_LENGTH)
        await self._posts.edit(
            post_id,
            new_content,
            space_id=space_id,
            clear_link_preview=post.link_preview is not None
            and not card_survives_edit(post.content, new_content),
        )
        refreshed = await self._posts.get(post_id)
        assert refreshed is not None  # just edited — must exist
        # Bus fan-out so subscribers (system-album bridge, search index,
        # SPACE_POST_UPDATED federation outbound) can react. ``space_id``
        # gates the federation broadcast so we don't accidentally fan
        # a household-feed edit out to space members.
        await self._bus.publish(
            PostEdited(
                post=refreshed[1],
                space_id=space_id,
                actor_user_id=editor_user_id,
                new_mentions=await self._edit_mentions(
                    space_id,
                    post.content,
                    new_content,
                    author_id=post.author,
                    editor_user_id=editor_user_id,
                ),
            )
        )
        return refreshed[1]

    async def delete_post(
        self,
        post_id: str,
        *,
        actor_user_id: str,
        space_id: str | None = None,
    ) -> None:
        """Soft-delete a space post. ``space_id`` scopes it to the route's
        PATH space like :meth:`edit_post` (another space's post → 404)."""
        space_id, post = await self._post_in_space(post_id, space_id)
        if post.deleted:
            return
        # Capture media URLs before soft_delete nulls them; unlinked after
        # the PostDeleted publish unmirrors the shared gallery item. Every
        # file the post shows (the registry's ``posts`` fields — its
        # attachment included) that is a space file — never a reserved
        # (DM / GFS copy / transient) name or junk a legacy synced row kept
        # unvalidated. A bazaar wrapper's photos live on its listing row,
        # which outlives the post and keeps them referenced.
        # Its GFS reader copies (``sg-``) go too when this space's
        # ``space_media_refs`` name them.
        urls = item_media_urls("posts", post)
        copies = (
            await self._media_refs.gfs_copies_in_space(
                space_id, [n for n in map(media_basename, urls) if n]
            )
            if self._media_refs is not None
            else set()
        )
        media = [u for u in urls if space_media_ref(u) or media_basename(u) in copies]
        moderated_by: str | None = None
        if post.author != actor_user_id:
            # Moderation path — actor needs content authority
            member = await self._spaces.get_member(space_id, actor_user_id)
            if member is None or member.role not in CONTENT_AUTHORITY_ROLES:
                raise PermissionError(
                    "only the author or a space moderator can delete",
                )
            moderated_by = actor_user_id
        await self._gate(
            space_id,
            actor_user_id,
            "posts",
            ContentAction.DELETE,
            post.author == actor_user_id,
        )
        await self._posts.soft_delete(
            post_id, space_id=space_id, moderated_by=moderated_by
        )
        if moderated_by is not None:
            refreshed = await self._posts.get(post_id)
            assert refreshed is not None  # just soft-deleted — row still exists
            await self._bus.publish(
                SpacePostModerated(
                    space_id=space_id,
                    post=refreshed[1],
                    moderated_by=actor_user_id,
                )
            )
        # Generic post-deleted event — fires on both author + moderation
        # paths so cross-cutting subscribers (system-album bridge, search
        # index, federation outbound for SPACE_POST_DELETED) have a single
        # hook regardless of who deleted the row. ``space_id`` gates the
        # outbound broadcast so household-feed deletes stay local.
        await self._bus.publish(
            PostDeleted(
                post_id=post_id,
                space_id=space_id,
                actor_user_id=actor_user_id,
                author_user_id=post.author,
            )
        )
        # The names came with the post — possibly from another household —
        # so a file goes only when no other row (any space, feed, DM,
        # gallery, …) still points at it.
        await unlink_unreferenced(self._media_dir, self._media_refs, media)
        if copies and self._media_refs is not None:
            # A freed reader copy's descriptor row goes too.
            await self._media_refs.forget_freed_gfs_copies(space_id, copies)

    async def add_reaction(
        self,
        post_id: str,
        *,
        space_id: str,
        user_id: str,
        emoji: str,
    ) -> Post:
        """React to a post of ``space_id``: the reactor needs a seat there
        (403 otherwise; a follower only where the space opts them in) and
        the post must live in that space (``KeyError`` → 404)."""
        emoji = unicodedata.normalize("NFC", emoji.strip())
        if not emoji:
            raise ValueError("emoji must not be empty")
        if not reaction_emoji_ok(emoji):
            # What every other household accepts (v_93): anything else
            # would show here and nowhere else.
            raise ValueError("a reaction is one emoji of at most 32 characters")
        await self.require_reader(space_id, user_id)
        await self._post_in_space(post_id, space_id)
        await self._require_writable_space(space_id)
        await self._reject_subscriber(space_id, user_id, action="react")
        post, at = await self._posts.react(
            post_id, emoji, user_id, space_id=space_id, added=True
        )
        # ``SpacePostOutbound`` sends it on: v_93 to every member household
        # (``SPACE_POST_REACTION``), v_49 over the member relay where the
        # space has one — under the stamp just written. Realtime does not
        # frame space reactions.
        await self._bus.publish(
            PostReactionChanged(
                post=post,
                space_id=space_id,
                reactor_user_id=user_id,
                emoji=emoji,
                added=True,
                occurred_at=datetime.fromisoformat(at).replace(tzinfo=UTC),
            )
        )
        return post

    async def remove_reaction(
        self,
        post_id: str,
        *,
        space_id: str,
        user_id: str,
        emoji: str,
    ) -> Post:
        """Withdraw a reaction — same seat + same-space rules as
        :meth:`add_reaction`."""
        emoji = unicodedata.normalize("NFC", emoji.strip())
        if not reaction_emoji_ok(emoji, legacy=True):
            # The rule every receiver holds a removal to (v_93): one they
            # would all refuse is neither stamped nor sent. Free text from
            # before v_93 passes, so it can still be taken back.
            raise ValueError("a reaction is at most 32 characters")
        await self.require_reader(space_id, user_id)
        await self._post_in_space(post_id, space_id)
        # An archived space is read-only to peers too: they refuse the
        # removal (v_93), so taking it here would leave the copies apart.
        await self._require_writable_space(space_id)
        await self._reject_subscriber(space_id, user_id, action="react")
        post, at = await self._posts.react(
            post_id, emoji, user_id, space_id=space_id, added=False
        )
        await self._bus.publish(
            PostReactionChanged(
                post=post,
                space_id=space_id,
                reactor_user_id=user_id,
                emoji=emoji,
                added=False,
                occurred_at=datetime.fromisoformat(at).replace(tzinfo=UTC),
            )
        )
        return post

    async def add_comment(
        self,
        post_id: str,
        *,
        author_user_id: str,
        content: str | None = None,
        media_url: str | None = None,
        parent_id: str | None = None,
        comment_type: CommentType | str = CommentType.TEXT,
    ) -> Comment:
        got = await self._posts.get(post_id)
        if got is None:
            raise NotFoundError(f"space post {post_id!r} not found")
        space_id, post = got
        if post.deleted:
            raise NotFoundError("cannot comment on deleted post")
        await self._require_writable_space(space_id)
        await self._require_comment_right(space_id, author_user_id)
        ctype = _coerce_comment_type(comment_type)
        if ctype is CommentType.TEXT:
            _validate_text_length(content, limit=MAX_COMMENT_LENGTH)
            if not content or not content.strip():
                raise ValueError("comment content required")
        elif ctype is CommentType.IMAGE and not media_url:
            raise ValueError("image comment requires media_url")
        media_url = optional_local_media_ref(media_url)
        await self._require_openable_media((media_url,), user_id=author_user_id)
        # v_97 (2A) — a file named elsewhere too: a copy of its own here.
        media_url = (await self._space_media_copies((media_url,), space_id=space_id))(
            media_url
        )
        if parent_id is not None:
            parent = await self._posts.get_comment(parent_id)
            if parent is None or parent.post_id != post_id:
                raise NotFoundError(f"parent comment {parent_id!r} not in this post")
        comment = Comment(
            id=mint_owner_bound_id(
                SPACE_COMMENT_KIND, space_id=space_id, owner_user_id=author_user_id
            ),
            post_id=post.id,
            author=author_user_id,
            type=ctype,
            created_at=datetime.now(UTC),
            parent_id=parent_id,
            content=content,
            media_url=media_url,
        )
        await self._posts.add_comment(comment, space_id=space_id)
        await self._posts.increment_comment_count(post_id, space_id=space_id)
        await self._bus.publish(
            CommentAdded(
                post_id=post_id,
                comment=comment,
                space_id=space_id,
                mentions=await self._mentions().resolve(
                    space_id, content, author_id=author_user_id
                ),
            ),
        )
        return comment

    async def list_comments(
        self, space_id: str, post_id: str, *, viewer_user_id: str
    ) -> list[Comment]:
        """Return every comment on a space post in chronological order.

        Used by ``GET /api/spaces/{id}/posts/{post_id}/comments``. The
        caller needs a seat in ``space_id`` (:meth:`require_reader`, 403)
        and the post must live in that space (``KeyError`` → 404) — a
        seat in one space never reads another space's thread by post id.
        Soft-deleted comments are excluded by the repo's filter so the
        response matches what the SPA expects to render.
        """
        await self.require_reader(space_id, viewer_user_id)
        await self._post_in_space(post_id, space_id)
        return await self._posts.list_comments(post_id)

    async def edit_comment(
        self,
        comment_id: str,
        *,
        editor_user_id: str,
        new_content: str,
    ) -> Comment:
        """Edit a space comment's body. Author or content authority only."""
        comment = await self._posts.get_comment(comment_id)
        if comment is None or comment.deleted:
            raise NotFoundError(f"comment {comment_id!r} not found")
        if comment.type is not CommentType.TEXT:
            raise ValueError("only text comments can be edited")
        got = await self._posts.get(comment.post_id)
        if got is None:
            raise NotFoundError("post disappeared")
        space_id, _post = got
        await self._require_writable_space(space_id)
        if comment.author != editor_user_id:
            member = await self._spaces.get_member(space_id, editor_user_id)
            if member is None or member.role not in CONTENT_AUTHORITY_ROLES:
                raise PermissionError(
                    "only the author or a space moderator can edit this comment",
                )
        else:
            await self._require_comment_right(space_id, editor_user_id)
        _validate_text_length(new_content, limit=MAX_COMMENT_LENGTH)
        if not new_content.strip():
            raise ValueError("comment body cannot be empty")
        await self._posts.edit_comment(comment_id, new_content, space_id=space_id)
        updated = await self._posts.get_comment(comment_id)
        assert updated is not None
        await self._bus.publish(
            CommentUpdated(
                post_id=updated.post_id,
                comment=updated,
                space_id=space_id,
                new_mentions=await self._edit_mentions(
                    space_id,
                    comment.content,
                    new_content,
                    author_id=comment.author,
                    editor_user_id=editor_user_id,
                ),
                actor_user_id=editor_user_id,
            ),
        )
        return updated

    async def delete_comment(
        self,
        comment_id: str,
        *,
        actor_user_id: str,
    ) -> None:
        comment = await self._posts.get_comment(comment_id)
        if comment is None:
            raise NotFoundError(f"comment {comment_id!r} not found")
        if comment.deleted:
            return
        got = await self._posts.get(comment.post_id)
        if got is None:
            raise NotFoundError("post disappeared")
        space_id, _post = got
        if comment.author != actor_user_id:
            member = await self._spaces.get_member(space_id, actor_user_id)
            if member is None or member.role not in CONTENT_AUTHORITY_ROLES:
                raise PermissionError(
                    "only the author or a space moderator can delete this comment"
                )
        else:
            # The author's own delete needs the comment right: a follower
            # with the comment switch off can't remove its comment either
            # (owner 2026-11-28, replacing F6) — the rule every other
            # household applies.
            await self._require_comment_right(space_id, actor_user_id)
        await self._posts.soft_delete_comment(comment_id, space_id=space_id)
        await self._posts.decrement_comment_count(comment.post_id, space_id=space_id)
        await self._bus.publish(
            CommentDeleted(
                post_id=comment.post_id,
                comment_id=comment_id,
                space_id=space_id,
                actor_user_id=actor_user_id,
                author_user_id=comment.author,
            ),
        )

    async def _require_comment_right(self, space_id: str, user_id: str) -> None:
        """The one rule for writing, editing and deleting one's OWN comment
        (owner 2026-11-28):
        a seat whose role may comment — every writer role, and
        ``subscriber`` while the space's "followers may comment" switch is
        on. The same right every other household checks (the §24.11 writer
        gate, the ``space_item`` handlers), so a change refused there is
        refused here too. A moderator's edit / delete of someone else's
        comment is content authority, not this."""
        member = await self._spaces.get_member(space_id, user_id)
        if member is None:
            raise SpacePermissionError("not a member of this space")
        # Non-subscribers short-circuit before the (cheap) space lookup.
        space = (
            await self._spaces.get(space_id)
            if member.role == SpaceRole.SUBSCRIBER
            else None
        )
        self._assert_writable_member(member, action="comment", space=space)

    async def set_my_location_sharing(
        self, space_id: str, user_id: str, enabled: bool
    ) -> bool:
        """§23.8.8 member self-service: flip the caller's own
        ``location_share_enabled`` in ``space_id``; returns the new value.

        Needs a seat (403 ``Not a space member.`` otherwise). Turning it
        **on** needs a member's seat: a follower reads the members' pins
        (P10) but never shares a location of its own — 403
        ``SUBSCRIBER_READ_ONLY``. Turning it off is always allowed. On
        opt-in :class:`SpaceMemberLocationOptedIn` refires the member's
        current position for this one space; on opt-out
        :class:`SpaceMemberLocationOptedOut` takes the pin off the member
        households' maps."""
        seat = await require_seat(self._spaces, space_id, user_id)
        if enabled and seat.role not in WRITER_ROLES:
            raise SubscriberReadOnlyError("share location")
        await self._spaces.set_member_location_sharing(space_id, user_id, enabled)
        if enabled:
            await self._bus.publish(
                SpaceMemberLocationOptedIn(space_id=space_id, user_id=user_id)
            )
        else:
            await self._bus.publish(
                SpaceMemberLocationOptedOut(space_id=space_id, user_id=user_id)
            )
        return enabled

    async def require_reader(self, space_id: str, user_id: str) -> SpaceMember:
        """The read gate for a space's content and roster: the caller must
        hold a seat — any role, a read-only follower (``subscriber``)
        included. Anyone else gets :class:`SpacePermissionError` (403).

        Membership is checked BEFORE existence, so an unknown id and a
        space the caller isn't in answer the same 403 — the gate is no
        oracle for which space ids exist. A member of a dissolved space
        still gets the ``KeyError`` (404) :meth:`_require_space` raises.
        """
        member = await require_seat(self._spaces, space_id, user_id)
        await self._require_space(space_id)
        return member

    async def mark_feed_read(self, space_id: str, user_id: str) -> None:
        """The caller viewed the space's Feed: posts before now are no
        longer "new" for them on the Spaces list. Any seat (a follower
        reads the feed too); anyone else gets the read gate's 403."""
        await self.require_reader(space_id, user_id)
        await self._spaces.mark_feed_read(space_id, user_id)

    async def read_space(
        self, space_id: str, user_id: str
    ) -> tuple[Space, SpaceMember | None]:
        """``GET /api/spaces/{id}``: ``(space, the caller's seat)``.

        A seated caller (any role) reads any space. A local caller with no
        seat reads only the landing page of a space that is discoverable to
        them — a ``public`` / ``global`` space (its directory entry links
        here), or a ``household`` space THIS household hosts (household
        scope is by definition open to every local user to find and join)
        — and gets ``None`` for the seat, so the route answers with the
        landing fields only. A private space they aren't in, another
        household's household-tier space, and an unknown id are the same
        403 (see :meth:`require_reader`).
        """
        member = await seat_of(self._spaces, space_id, user_id)
        if member is not None:
            return await self._require_space(space_id), member
        space = await self._spaces.get(space_id)
        if space is None or space.dissolved or not self._has_landing(space):
            raise SpacePermissionError(NOT_A_SPACE_MEMBER)
        if self._child_protection is not None:
            # §CP.F1: the directories hide an age-gated space from a
            # protected minor below its gate, so its landing page does too
            # — with the same 403, not the gate's own message.
            try:
                await self._child_protection.check_space_age_gate(space_id, user_id)
            except AgeRestrictedError:
                raise SpacePermissionError(NOT_A_SPACE_MEMBER) from None
        return space, None

    async def household_directory(self, user_id: str) -> list[HostedSpaceListing]:
        """Browse › Your household: the spaces THIS household hosts that
        ``user_id`` may find — the tiers with a landing page for a local
        user (:meth:`_has_landing`: household, public, global; never
        private). Every space they hold a seat in; a household space they
        are not in (they left, or were removed — everyone in the home may
        come back); a public / global space they are not in only when it
        can be joined (``open`` / ``request``, never ``invite_only``) and
        isn't archived. Never one they are banned from, and never one a
        protected minor is below the §CP.F1 age gate of — the same hiding
        :meth:`read_space` applies."""
        tiers = frozenset({SpaceType.HOUSEHOLD, *PUBLIC_SPACE_TIERS})
        out: list[HostedSpaceListing] = []
        for row in await self._spaces.list_hosted_listings(
            self._own_instance_id, user_id, tiers=tiers
        ):
            if row.caller_role is None and not await self._listed_to_non_member(
                row, user_id
            ):
                continue
            out.append(row)
        return out

    async def _listed_to_non_member(
        self, row: HostedSpaceListing, user_id: str
    ) -> bool:
        space = row.space
        if row.caller_banned or space.archived:
            return False
        if (
            space.space_type is not SpaceType.HOUSEHOLD
            and space.join_mode is JoinMode.INVITE_ONLY
        ):
            return False
        if self._child_protection is not None:
            try:
                await self._child_protection.check_space_age_gate(space.id, user_id)
            except AgeRestrictedError:
                return False
        return True

    def _has_landing(self, space: Space) -> bool:
        """May a local user with no seat see ``space``'s landing page?"""
        if space.space_type in PUBLIC_SPACE_TIERS:
            return True
        return (
            space.space_type is SpaceType.HOUSEHOLD
            and space.owner_instance_id == self._own_instance_id
        )

    async def list_feed(
        self,
        space_id: str,
        *,
        viewer_user_id: str,
        before: str | None = None,
        limit: int = 20,
    ) -> list[Post]:
        await self.require_reader(space_id, viewer_user_id)
        limit = max(1, min(int(limit), 50))
        return await self._posts.list_feed(space_id, before=before, limit=limit)

    async def read_post(
        self, space_id: str, post_id: str, *, viewer_user_id: str
    ) -> Post:
        """One live post of ``space_id`` for its permalink (a notification
        opens it). The feed's read gate (any seat, 403 otherwise); a post
        that is deleted or belongs to another space is ``KeyError`` (404)."""
        await self.require_reader(space_id, viewer_user_id)
        post = await self.get_space_post(space_id, post_id)
        if post is None or post.deleted:
            raise NotFoundError(f"space post {post_id!r} not found")
        return post

    async def get_space(self, space_id: str) -> Space | None:
        """Public read of a space row (``None`` when missing). Used by
        sibling services (e.g. :class:`BazaarService`) that need to read
        a space's feature flags without reaching into the repo directly."""
        return await self._spaces.get(space_id)

    # ── Sidebar pins + aliases (convenience) ───────────────────────────

    async def pin(
        self,
        user_id: str,
        space_id: str,
        position: int = 0,
    ) -> None:
        await self._require_space(space_id)
        await self._spaces.pin_sidebar(user_id, space_id, int(position))

    async def unpin(self, user_id: str, space_id: str) -> None:
        await self._spaces.unpin_sidebar(user_id, space_id)

    async def set_alias(
        self,
        space_id: str,
        *,
        username: str,
        alias: str,
    ) -> None:
        await self._require_space(space_id)
        await self._spaces.set_space_alias(space_id, username, alias)

    # ── Subscriptions (read-only membership) ───────────────────────────
    #
    # Subscribe = add self to the space as a :class:`SpaceMember` with
    # ``role='subscriber'``. Same content delivery as real members: the
    # normal sync + fan-out stream applies. Write paths (post / comment
    # / reaction) gate on role and reject subscribers — they're strictly
    # read-only.
    #
    # Note the name: we use *subscribe* rather than *follow* because the
    # frontend already uses "followed spaces" for a different concept
    # (a dashboard pin list over spaces the user is a full member of —
    # see ``users.preferences_json['followed_space_ids']`` and
    # ``corner_service``). The two features are distinct on purpose.
    #
    # Constraints:
    # * Only ``PUBLIC`` and ``GLOBAL`` spaces are subscribable. Private /
    #   household spaces require an invite.
    # * If the caller is already a member (any non-subscriber role),
    #   subscribe is a no-op — we do not demote real members.
    # * Subscribe respects bans + the §CP.F1 age gate, same as
    #   ``add_member``.

    def _seat_lock(self, space_id: str) -> asyncio.Lock:
        lock = self._seat_locks.get(space_id)
        if lock is None:
            lock = asyncio.Lock()
            self._seat_locks[space_id] = lock
        return lock

    async def follow_space(
        self, user_id: str, space_id: str, *, share_location: bool = False
    ) -> dict:
        """Follow a public / global space (v_96): a join with the read-only
        ``subscriber`` role, approved on its own while the space takes
        followers. Returns ``{"subscribed": bool, "pending": bool}``.

        * A space this household hosts: the seat is written here, on the
          members' path (:meth:`_seat_local_member`), after the same gates as
          a join — tier, ban, ``allow_subscribers``, §CP.F1 age gate and a
          local community's edge rule.
        * Already seated (any role): nothing changes — a member is never
          demoted.
        * A space hosted elsewhere: a join request with
          ``requested_role = subscriber`` to its host — read off our stub,
          else a paired household's directory (§D1a), else the GFS
          directory cache, else a GFS listing's join contact
          (:meth:`request_join_remote`). The host's approval seats the
          person through the redeem, so the answer is ``pending`` (asked
          again once a paired request's short wait has passed unanswered).
          ``share_location`` — the person agreed to send this household's
          home (~1 km) for a local community's host to decide on.
        """
        async with self._seat_lock(space_id):
            return await self._follow_space(
                user_id, space_id, share_location=share_location
            )

    async def _follow_space(
        self, user_id: str, space_id: str, *, share_location: bool
    ) -> dict:
        space = await self._spaces.get(space_id)
        if space is not None:
            if space.space_type not in PUBLIC_SPACE_TIERS:
                if not self._has_landing(space) and (
                    await self._spaces.get_member(space_id, user_id) is None
                ):
                    # A space hidden from the caller (private, another
                    # household's household space) answers exactly like an
                    # unknown id — no existence oracle.
                    raise NotFoundError(f"space {space_id!r} not found")
                raise SubscribeNotAllowedError(
                    "only public / global spaces can be subscribed to",
                )
            if await self._spaces.is_banned(space_id, user_id):
                raise BannedFromSpaceError()
        if await self._spaces.get_member(space_id, user_id) is not None:
            # Already seated (any role) — no-op. Never demote. Deliberately
            # ahead of the readability gate below: an owner turning followers
            # off must not turn an existing member's idempotent re-follow
            # into an error.
            return {"subscribed": True, "pending": False}
        if space is not None and not self._hosted_elsewhere(space):
            await self._follow_hosted_space(space, user_id)
            return {"subscribed": True, "pending": False}
        host = await self._follow_host(space, space_id)
        if host is None:
            raise NotFoundError(f"space {space_id!r} not found")
        if await self._spaces.has_live_pending_join_request(
            space_id, user_id, remote_applicant_instance_id=host
        ):
            # Already asked — the host's answer is on its way. A request
            # past its expiry was dropped by the host without a word (ban,
            # area, followers off): asked again below.
            return {"subscribed": False, "pending": True}
        if space is not None and self._child_protection is not None:
            await self._child_protection.check_space_age_gate(space_id, user_id)
        await self.request_join_remote(
            space_id,
            applicant_user_id=user_id,
            host_instance_id=host,
            share_location=share_location,
            requested_role=SpaceRole.SUBSCRIBER,
        )
        return {"subscribed": False, "pending": True}

    async def _follow_hosted_space(self, space: Space, user_id: str) -> None:
        """A follow of a space this household hosts: a local ``subscriber``
        seat on the members' path, once every gate passed."""
        # Readability is the owner's explicit opt-in. With it OFF no content
        # key is ever sealed to a follower, so a NEW seat here would receive
        # nothing forever — refuse it outright.
        if not space.features.allow_subscribers:
            raise SubscribeNotAllowedError()
        if self._child_protection is not None:
            await self._child_protection.check_space_age_gate(space.id, user_id)
        # A local community: following is inside only (owner 2026-11-23).
        # Outside raises here; near the edge is refused the same way — no
        # admin review for a follow (a member's join keeps it).
        if (
            await self.require_local_seat(space, seeker_user_id=user_id)
            is Eligibility.EDGE
        ):
            raise OutsideAreaError()
        await self._seat_local_member(
            space, user_id, role=SpaceRole.SUBSCRIBER, actor_user_id=user_id
        )

    async def _follow_host(self, space: Space | None, space_id: str) -> str | None:
        """The household to ask for a follow of a space hosted elsewhere,
        or ``None`` when nothing names one. Raises
        :class:`SubscribeNotAllowedError` when what we know of the space
        says it takes no followers."""
        if space is not None:
            if not space.features.allow_subscribers:
                raise SubscribeNotAllowedError()
            return space.owner_instance_id or None
        if self._peer_spaces is not None:
            entry = await self._peer_spaces.get_any(space_id)
            if entry is not None:
                # No ``allow_subscribers`` here: the host refuses when off.
                return entry.instance_id or None
        listing = (
            await self._public_spaces.get(space_id)
            if self._public_spaces is not None
            else None
        )
        if listing is not None:
            if not listing.allow_subscribers:
                raise SubscribeNotAllowedError()
            return listing.instance_id or None
        if self._gfs_join is not None:
            return await self._gfs_join.host_of_listing(space_id)
        return None

    async def unfollow_space(self, user_id: str, space_id: str) -> None:
        """Unfollow = leave the ``subscriber`` seat, the same self-leave a
        member's leave runs (:meth:`_end_local_seat`: tombstone gossip,
        §CP audit, the host told when it is elsewhere) — but no rotation at
        once: a follower's leave is owed and batched (v_96). No-op unless
        the seat is a subscriber's: a real member must leave
        (:meth:`remove_member`), never be silently demoted by an
        unfollow."""
        existing = await self._spaces.get_member(space_id, user_id)
        if existing is None or existing.role != SpaceRole.SUBSCRIBER:
            return
        space = await self._spaces.get(space_id)
        if space is None:
            return
        await self._leave_local_seat(
            space,
            existing,
            actor_user_id=user_id,
            is_self=True,
            delegated_local=False,  # a follower's seat never rotates at once
        )

    async def list_subscriptions(self, user_id: str) -> list[dict]:
        return await self._spaces.list_subscriptions_for_user(user_id)

    async def list_pending_join_request_space_ids(
        self,
        user_id: str,
    ) -> list[str]:
        """Space ids the caller has an outstanding (``pending``) join
        request for — used by the SPA to restore "Request pending" on
        the browser/detail cards after a reload."""
        return await self._spaces.list_pending_join_request_space_ids_for_user(
            user_id,
            own_instance_id=self._own_instance_id,
        )

    # ── Sidebar links (§23 — admin-configurable quick-links) ───────────

    async def list_links(self, space_id: str, *, actor_user_id: str) -> list[dict]:
        await self._require_member(space_id, actor_user_id)
        return await self._spaces.list_links(space_id)

    async def upsert_link(
        self,
        *,
        space_id: str,
        actor_username: str,
        link_id: str | None,
        label: str,
        url: str,
        position: int,
    ) -> dict:
        space = await self._require_space(space_id)
        await self._require_admin_or_owner(space, actor_username)
        label = label.strip()
        if not label:
            raise InvalidSpaceLinkError("label must not be empty")
        url = validate_space_link_url(url)
        link_id = link_id or uuid.uuid4().hex
        await self._spaces.upsert_link(
            link_id=link_id,
            space_id=space_id,
            label=label,
            url=url,
            position=int(position),
        )
        return {
            "id": link_id,
            "label": label,
            "url": url,
            "position": int(position),
        }

    async def delete_link(
        self,
        *,
        link_id: str,
        actor_username: str,
    ) -> None:
        link = await self._spaces.get_link(link_id)
        if link is None:
            raise NotFoundError(f"link {link_id!r} not found")
        space = await self._require_space(link["space_id"])
        await self._require_admin_or_owner(space, actor_username)
        await self._spaces.delete_link(link_id)

    # ── Internal helpers ───────────────────────────────────────────────

    async def _require_space(self, space_id: str) -> Space:
        space = await self._spaces.get(space_id)
        if space is None or space.dissolved:
            raise NotFoundError(f"space {space_id!r} not found")
        return space

    async def _require_writable_space(self, space_id: str) -> Space:
        """Like :meth:`_require_space` but also rejects an **archived**
        space — archive is read-only, so content writes (post / comment /
        edit / react) raise :class:`SpacePermissionError` until the space
        is unarchived. Reads keep using :meth:`_require_space`."""
        space = await self._require_space(space_id)
        if space.archived:
            raise SpaceArchivedError()
        return space

    async def _require_member(
        self,
        space_id: str,
        user_id: str,
    ) -> SpaceMember:
        return await self._member_or_raise(space_id, user_id)

    async def _reject_subscriber(
        self,
        space_id: str,
        user_id: str,
        *,
        action: str = "post",
        space: Space | None = None,
    ) -> None:
        """Raise :class:`SpacePermissionError` if ``user_id`` is a
        subscriber of ``space_id`` and the action isn't admin-opted-in
        for subscribers.  Reactions and comments can be opted in via
        ``SpaceFeatures.allow_subscriber_react`` /
        ``allow_subscriber_comment``; posts always remain member-only.

        Used on write paths that haven't already fetched the member
        row.  For paths that have already fetched the member row,
        prefer :meth:`_assert_writable_member` to avoid a second
        lookup.
        """
        member = await self._spaces.get_member(space_id, user_id)
        if member is None:
            return
        if space is None and member.role == SpaceRole.SUBSCRIBER:
            space = await self._spaces.get(space_id)
        self._assert_writable_member(member, action=action, space=space)

    @staticmethod
    def assert_writable_member(
        member: SpaceMember,
        *,
        action: str = "post",
        space: Space | None = None,
    ) -> None:
        """Public entry to :meth:`_assert_writable_member` for sibling
        services (e.g. :class:`SpaceTaskService`) that own a space write
        path but not the member lookup's service — same rule, one copy."""
        SpaceService._assert_writable_member(member, action=action, space=space)

    @staticmethod
    def _assert_writable_member(
        member: SpaceMember,
        *,
        action: str = "post",
        space: Space | None = None,
    ) -> None:
        """Raise :class:`SpacePermissionError` if ``member`` is a
        read-only subscriber and the action isn't admin-opted-in for
        subscribers.  Use on every write path after the membership
        lookup.
        """
        if member.role != SpaceRole.SUBSCRIBER:
            return
        # Subscriber-engagement opt-ins (§23.49).  Admins may allow
        # subscribers to react and/or comment without making them full
        # members.  Posts (action=='post') stay strictly member-only.
        if space is not None:
            if action == "react" and space.features.allow_subscriber_react:
                return
            if action == "comment" and space.features.allow_subscriber_comment:
                return
        raise SubscriberReadOnlyError(action)

    async def _require_admin_or_owner(
        self,
        space: Space,
        actor_username: str,
    ) -> SpaceMember:
        """Settings authority: owner / admin. A moderator is refused."""
        actor = await self._actor_or_raise(actor_username)
        return await self._role_or_raise(
            space.id,
            actor.user_id,
            SETTINGS_AUTHORITY_ROLES,
            message="admin or owner required",
        )

    async def _require_content_authority(
        self,
        space: Space,
        actor_username: str,
    ) -> SpaceMember:
        """Content authority: owner / admin / moderator."""
        actor = await self._actor_or_raise(actor_username)
        return await self._role_or_raise(
            space.id,
            actor.user_id,
            CONTENT_AUTHORITY_ROLES,
            message="owner, admin or moderator required",
        )

    async def on_account_protected(self, user_id: str) -> None:
        """§CP.R retroactive: a public / global space the account owns goes
        private, through the normal (federated, GFS-unpublishing) config
        path — a protected account never owns an advertised space."""
        owner = await self._users.get_by_user_id(user_id)
        if owner is None:
            return
        for tier in PUBLIC_SPACE_TIERS:
            for space in await self._spaces.list_by_type(tier):
                if (
                    space.owner_username == owner.username
                    and space.owner_instance_id == self._own_instance_id
                ):
                    await self.update_config(
                        space.id,
                        actor_username=owner.username,
                        space_type=SpaceType.PRIVATE,
                    )

    async def _owner_is_protected(self, space: Space) -> bool:
        """Whether the space's local owner is a protected account (§CP.R)."""
        owner = await self._users.get(space.owner_username)
        return owner is not None and await self._is_protected(owner.user_id)

    async def owner_user_id(self, space: Space) -> str | None:
        """The space owner's ``user_id``: from ``users`` on the host; on a
        stub, the seat the host's roster marked ``owner`` (``None`` until a
        roster from the host has said so)."""
        if not self._hosted_elsewhere(space):
            owner = await self._users.get(space.owner_username)
            return owner.user_id if owner is not None else None
        return await self._spaces.get_owner_user_id(space.id)

    def _hosted_elsewhere(self, space: Space) -> bool:
        """Whether ``space`` is hosted on another household (we hold a
        stub). The roster mirror every household trusts is the host's, so a
        role is never rewritten on a stub — it is forwarded (v_47)."""
        return (
            self._own_instance_id is not None
            and space.owner_instance_id != self._own_instance_id
        )

    def _require_role_host(self, space: Space) -> None:
        """Approving an admin-elevation join request happens on the host.

        Role changes themselves forward from a stub (:meth:`set_role`,
        :meth:`set_remote_member_role`); this guard is for the paths with no
        forward shape.
        """
        if self._hosted_elsewhere(space):
            raise SpacePermissionError(
                "roles are changed on the household that hosts this space",
            )

    async def _require_owner(
        self,
        space: Space,
        actor_username: str,
    ) -> SpaceMember:
        actor = await self._actor_or_raise(actor_username)
        return await self._role_or_raise(
            space.id,
            actor.user_id,
            (SpaceRole.OWNER,),
            message="owner required",
        )


# ─── Helpers ──────────────────────────────────────────────────────────────


async def _bounded_space_image(
    webp: bytes,
    *,
    max_bytes: int,
    what: str,
    space_id: str,
) -> bytes | None:
    """``webp`` when it is within ``max_bytes``, else a smaller rendition
    that is, else ``None`` (the image is left out of the snapshot).

    Shrinking is logged at INFO (the joiner gets a lower-resolution copy)
    and omission at WARNING, so an operator asking "why does the new
    member see a smaller / no cover" has the answer in the host's log.
    """
    try:
        fitted = await ImageProcessor().fit_within(webp, max_bytes)
    except ValueError:
        log.warning(
            "space snapshot: stored %s for space %s does not decode — leaving it out",
            what,
            space_id,
        )
        return None
    if fitted is None:
        log.warning(
            "space snapshot: %s for space %s (%d bytes) cannot be shrunk "
            "under %d bytes — leaving it out",
            what,
            space_id,
            len(webp),
            max_bytes,
        )
    elif fitted is not webp:
        log.info(
            "space snapshot: %s for space %s is %d bytes (> %d) — shipping "
            "a %d-byte rendition",
            what,
            space_id,
            len(webp),
            max_bytes,
            len(fitted),
        )
    return fitted


async def _space_image_within_cap(raw: bytes, *, size: int, max_bytes: int) -> bytes:
    """An uploaded cover / icon as the WebP every member gets: bounded to
    *size* px, then re-encoded smaller until it is at most *max_bytes* (the
    one cap, :data:`SPACE_COVER_MAX_BYTES` / :data:`SPACE_ICON_MAX_BYTES`).
    Pillow runs off the event loop. An ordinary photo always fits. An image
    that does not decode, or whose header declares more than
    :data:`SPACE_IMAGE_MAX_SOURCE_PIXELS`, is ``ImageUnreadableError``; one
    not even a :data:`SPACE_IMAGE_FIT_MIN_DIMENSION` px rendition of fits is
    ``ImageTooLargeError`` (422 ``IMAGE_TOO_LARGE``)."""
    processor = ImageProcessor()
    webp = await processor.generate_thumbnail(
        raw, size=size, max_source_pixels=SPACE_IMAGE_MAX_SOURCE_PIXELS
    )
    fitted = await processor.fit_within(webp, max_bytes)
    if fitted is None:
        raise ImageTooLargeError(max_bytes)
    return fitted


class UnfittableImages:
    """(space, cover / icon, image version) whose stored bytes cannot be made
    to fit the cap — left out of every send without re-encoding them again.
    Owned by each sender (instance state), in memory, bounded."""

    __slots__ = ("_seen",)
    MAX = 1024

    def __init__(self) -> None:
        self._seen: OrderedDict[tuple[str, str, str], None] = OrderedDict()

    def __contains__(self, key: object) -> bool:
        return key in self._seen

    def add(self, key: tuple[str, str, str]) -> None:
        self._seen[key] = None
        self._seen.move_to_end(key)
        while len(self._seen) > self.MAX:
            self._seen.popitem(last=False)


async def embed_space_images(
    meta: dict,
    space: Space,
    *,
    cover_repo=None,
    icon_repo=None,
    cover: bool = True,
    icon: bool = True,
    unfittable: UnfittableImages | None = None,
) -> None:
    """Add ``cover_webp_base64`` / ``icon_webp_base64`` to ``meta``.

    The one place a household puts its space's image bytes on the wire:
    the join snapshot (:func:`build_space_snapshot_for_federation`) and a
    cover / icon change (``SpaceConfigOutbound``). Every member gets the
    same image, within the one cap (:data:`SPACE_COVER_MAX_BYTES` /
    :data:`SPACE_ICON_MAX_BYTES`) every path carries. A new upload is
    stored within it (:meth:`SpaceService.set_cover`); one stored before
    the cap existed is re-encoded to fit here (:func:`_bounded_space_image`)
    and the rendition kept in its place under the same version tag, so it
    is re-encoded once. The bytes ship under the host's own ``cover_hash``
    / ``icon_hash``, which is therefore a version tag, not a digest of the
    bytes that travel. Base64 because the envelope is JSON.
    """
    for wanted, repo, hash_, key, max_bytes, what in (
        (
            cover,
            cover_repo,
            space.cover_hash,
            "cover_webp_base64",
            SPACE_COVER_MAX_BYTES,
            "cover",
        ),
        (
            icon,
            icon_repo,
            space.icon_hash,
            "icon_webp_base64",
            SPACE_ICON_MAX_BYTES,
            "icon",
        ),
    ):
        if not wanted or repo is None or not hash_:
            continue
        stored = await repo.get(space.id)
        if stored is None:
            continue
        webp, stored_hash = stored
        fit_key = (space.id, what, stored_hash)
        if unfittable is not None and fit_key in unfittable:
            continue
        fitted = await _bounded_space_image(
            webp,
            max_bytes=max_bytes,
            what=what,
            space_id=space.id,
        )
        if fitted is None:
            if unfittable is not None:
                unfittable.add(fit_key)
            continue
        if fitted is not webp:
            # Stored before the one cap: keep the rendition every member
            # gets, so the next send does not re-encode it again — only over
            # the very version it was made from (a set / clear while the
            # re-encode ran stays).
            await repo.replace_bytes_if_hash(
                space.id, bytes_webp=fitted, hash=stored_hash
            )
        meta[key] = base64.b64encode(fitted).decode("ascii")


async def build_space_snapshot_for_federation(
    space: Space,
    *,
    space_repo,
    remote_member_repo,
    user_repo,
    own_instance_id: str,
    cover_repo=None,
    icon_repo=None,
    space_crypto_service=None,
    authority_cert: dict | None = None,
    owner_statement: dict | None = None,
    unfittable: UnfittableImages | None = None,
) -> dict:
    """:func:`space_metadata_for_federation` + a roster of every
    member of this space.

    Sent by a household that is NOT the owner (a delegated admin's invite),
    the snapshot also carries ``inviter_proof``: this household's id signed
    with the space authority seed it holds (migration 0093,
    :mod:`socialhome.space_owner_statement`), which — with the owner's
    statement — lets the joiner seat the stub under the real owner.

    ``authority_cert`` — see :func:`space_metadata_for_federation`: the
    joiner applies it so a re-invited member whose stub still pins a
    retired key catches up (v_44).

    The cover and icon ship inline within the one cap every path carries
    (:func:`embed_space_images`) — the same image for a paired, mesh-routed
    or invite-link joiner; the cap fits the §D2b invite-link ACK too.

    The roster lets a §D1b joiner mirror the full member list
    locally — without it the joiner's Members tab on a stub of
    Pascal's space shows only herself. Each row carries
    ``(user_id, instance_id, display_name, role, joined_at)`` —
    the minimum the receiver needs to write a
    :class:`SpaceRemoteMember` row that the route handler then
    merges into ``GET /api/spaces/{id}/members``.

    The host's own local users ship with ``instance_id`` set to
    *our* instance, because from the joiner's perspective every
    member of this space lives somewhere else.
    """
    if (
        authority_cert is None
        and own_instance_id
        and space.owner_instance_id != own_instance_id
        and space.authority_key_epoch > 0
    ):
        # A member relays the owner's cert for the key it pins, so the
        # joiner pins the same epoch the owner's statement names.
        authority_cert = await space_repo.get_authority_cert(space.id)
    meta = space_metadata_for_federation(
        space, authority_cert=authority_cert, owner_statement=owner_statement
    )
    proof = await own_inviter_proof(space_repo, space, own_instance_id)
    if proof is not None:
        meta["inviter_proof"] = proof
    # A local community we host: the radius only — never the centre — so an
    # invitee's household knows its accept must carry the household's home
    # rounded to ~1 km and asks the person first.
    area = hosted_local_area(space, own_instance_id)
    if area is not None:
        meta["local_community"] = {"radius_km": area.radius_km}
    # Our own people only: on a delegated admin's household ``space_members``
    # also mirrors the host's (the §25.6 ``members`` resource), and those
    # must never ship as seats on OUR instance — they reach the joiner from
    # the roster mirror below, on their own household.
    ours = set(await space_repo.list_local_member_user_ids(space.id))
    local_members = [
        m for m in await space_repo.list_members(space.id) if m.user_id in ours
    ]
    local_users = await user_repo.list_by_ids({m.user_id for m in local_members})
    name_by_id = {u.user_id: u.display_name for u in local_users}
    roster: list[dict] = []
    for m in local_members:
        roster.append(
            {
                "user_id": m.user_id,
                "instance_id": own_instance_id,
                "display_name": name_by_id.get(m.user_id, ""),
                "role": m.role,
                "joined_at": m.joined_at,
                # v_23 — local members have no per-row gossip version yet
                # (the column lives on space_remote_members, not
                # space_members), so they ship as 0; the receiver's merge
                # treats any later gossip as strictly newer.
                "member_version": 0,
            }
        )
    if remote_member_repo is not None:
        for r in await remote_member_repo.list_for_space(space.id):
            roster.append(
                {
                    "user_id": r.user_id,
                    "instance_id": r.instance_id,
                    "display_name": r.display_name or "",
                    "role": r.role,
                    "joined_at": r.joined_at or "",
                    # Federated peers carry a public_key on the host
                    # side; ship it so the joiner can record it too
                    # and later verify signed events from this user.
                    "user_pk": r.user_pk,
                    # v_23 — the merged convergence version so a freshly-
                    # invited joiner starts already at the host's roster
                    # state and a later in-flight gossip can't regress it.
                    "member_version": r.member_version,
                }
            )
    meta["roster"] = roster
    # The space's dedicated monotonic roster_sequence, shipped for
    # forward-compat / parity with config_sequence. NB: no receiver currently
    # reads roster_version for staleness detection — the per-roster-entry
    # member_version (above) is what the CRDT merge keys on, and the stub's
    # roster_sequence is round-tripped via the base meta's "roster_sequence"
    # key (see space_metadata_for_federation). Decoupled from config_sequence
    # (migration 0036); backfilled from it so it stays strictly above every
    # prior member_version.
    meta["roster_version"] = space.roster_sequence
    # §D1b cover / icon federation (#116) — ship the actual WebP bytes
    # alongside ``cover_hash`` / ``icon_hash``, so a joiner's stub shows the
    # real art rather than the gradient / emoji fallback.
    await embed_space_images(
        meta,
        space,
        cover_repo=cover_repo,
        icon_repo=icon_repo,
        unfittable=unfittable,
    )
    # §D1b content-key handoff (#117) — the space content key is the
    # symmetric AES-256 secret that decrypts every event in this
    # space. Ship it inside the (already-encrypted to the invitee
    # instance) envelope so the new member can read posts, comments,
    # reactions etc. without us having to bolt on per-user
    # asymmetric key delivery. The envelope-level encryption is the
    # security contract here: §D1b promises GFS sees only routing,
    # and an attacker who can already read the envelope payload is
    # the host on either end and already has the key. NEVER ship
    # this dict outside an encrypted federation envelope.
    if space_crypto_service is not None:
        # Ensure the membership-gated content key exists before we try to
        # hand it off. A space shared only over a mesh route may never have
        # minted one (live mesh posts use the per-route SPACE_ROUTED seal,
        # not the content key), so export_current_key would return None and
        # the new member would get no key — leaving them unable to decrypt
        # space content and breaking the §25.6 catch-up sync (whose exporter
        # encrypts each chunk under this key). initialise_for_space is a
        # no-op when a key already exists. Only the space's host reaches this
        # builder (the §D1b invite + redeem-ACK paths), so minting under the
        # local KEK is correct.
        await space_crypto_service.initialise_for_space(space.id)
        key_info = await space_crypto_service.export_current_key(space.id)
        if key_info is not None:
            epoch, raw_key = key_info
            # ``key_suite`` is the forward-compat lever — see
            # :data:`KEY_SUITE_AESGCM_256` in space_crypto_service.
            # Mirrors the ``kem_suite`` convention in
            # ``routed_crypto.py`` so a future PQ-protected variant
            # is a wire-additive change; older receivers reject
            # unknown suites rather than silently fall back.
            meta["space_content_key"] = {
                "epoch": epoch,
                "key_suite": KEY_SUITE_AESGCM_256,
                "key_base64": base64.b64encode(raw_key).decode("ascii"),
            }
    return meta


async def own_inviter_proof(
    space_repo, space: Space, own_instance_id: str | None
) -> dict | None:
    """This household's inviter proof for *space* (migration 0093): its id
    signed with the space authority seed of the key it pins, at that epoch —
    ``None`` unless we are a NON-owner household holding exactly that seed
    (a delegated admin). Shipped in our invite snapshots and in our §25.6
    sentinels, so households we invited re-confirm us after a rotation."""
    if not own_instance_id or space.owner_instance_id == own_instance_id:
        return None
    seed = await space_repo.get_space_seed(space.id)
    if (
        seed is None
        or ed25519_public_key(seed).hex() != space.identity_public_key.lower()
    ):
        return None
    return sign_inviter_proof(
        space_id=space.id,
        owner_instance_id=space.owner_instance_id,
        inviter_instance_id=own_instance_id,
        space_seed=seed,
        authority_key_epoch=space.authority_key_epoch,
    )


async def apply_inviter_reproof(
    space_repo, space_id: str, *, provider: str, proof: object
) -> bool:
    """A §25.6 sentinel from OUR inviting admin carried a fresh inviter proof
    for the key and epoch we pin now: the trust resumes at that epoch
    (migration 0093). From anyone else, or for another key / epoch, it is
    ignored. ``True`` when the proven epoch moved."""
    if proof is None:
        return False
    if await space_repo.get_invited_by(space_id) != provider:
        return False
    space = await space_repo.get(space_id)
    if space is None or not verify_inviter_proof(
        proof,
        space_id=space_id,
        owner_instance_id=space.owner_instance_id,
        inviter_instance_id=provider,
        authority_pk_hex=space.identity_public_key,
        authority_key_epoch=space.authority_key_epoch,
    ):
        return False
    if await space_repo.get_invited_by_epoch(space_id) == space.authority_key_epoch:
        return False
    await space_repo.set_invited_by_epoch(space_id, space.authority_key_epoch)
    log.info(
        "space %s: inviting admin %s re-proved the seed for key epoch %d",
        space_id,
        provider,
        space.authority_key_epoch,
    )
    return True


def space_metadata_for_federation(
    space: Space,
    *,
    authority_cert: dict | None = None,
    owner_statement: dict | None = None,
) -> dict:
    """Snapshot the space's user-visible config for federation envelopes.

    Used by the §D1b invite + redeem-ACK paths so the joiner's
    instance has enough material to seat a local stub row in
    ``spaces`` (name, owner identity, feature toggles, etc.). Mirrors
    the columns ``Space`` already exposes — we deliberately don't
    include host-private state (admins list, ban list, cover bytes;
    those federate over their own dedicated events).

    ``authority_cert`` (v_44) is the owner-signed cert for the space's
    CURRENT authority key (:func:`owner_authority_cert_via`), passed only by
    the owner host once the key has rotated. It rides with
    ``authority_key_epoch`` so a receiver still pinned to an older key
    re-pins BEFORE it verifies anything signed with the new one; an older
    receiver ignores both keys.
    """
    meta = space_metadata_fields(space)
    # The owner household's ownership statement (migration 0093): signed
    # fresh by the owner, relayed by everyone else, so a household a
    # delegated admin invites can seat the stub under the REAL owner.
    if owner_statement is None and space.owner_statement:
        try:
            stored = orjson.loads(space.owner_statement)
        except ValueError:
            stored = None
        owner_statement = stored if isinstance(stored, dict) else None
    if owner_statement is not None:
        meta["owner_statement"] = owner_statement
    if space.gfs_servers is not None:
        # The GFSs the owner lists the space on (migration 0093), signed by
        # the OWNER household, so a member can reach every one of them while
        # the host is offline. Rides only here — inside the encrypted
        # ``space_meta`` member households get — never in a GFS publish body.
        # Any household may relay the owner's signed list (a delegated
        # admin's join snapshot does); receivers verify it against the
        # owner's identity key (:func:`apply_gfs_servers_from_metadata`).
        # ``None`` ("not known") is left off. An older receiver ignores the
        # key.
        meta["gfs_servers"] = space.gfs_servers.to_wire()
    if authority_cert is not None:
        meta["authority_cert"] = authority_cert
        meta["authority_key_epoch"] = space.authority_key_epoch
    return meta


def space_metadata_fields(space: Space) -> dict:
    """The plain config fields of :func:`space_metadata_for_federation`."""
    return {
        "name": space.name,
        "emoji": space.emoji,
        "description": space.description,
        "owner_instance_id": space.owner_instance_id,
        "owner_username": space.owner_username,
        "identity_public_key": space.identity_public_key,
        "config_sequence": space.config_sequence,
        # Hybrid Logical Clock for the config-LWW tie-break (migration 0037).
        # Round-tripped into receiver stubs so two seed-holders' genuinely
        # concurrent same-sequence edits resolve to the LATER one (greater HLC)
        # on every household, deterministically. Missing on an older sender →
        # stub fails soft to "0-0", which ties under the LWW and falls back to
        # the author tie-break (behaviour-identical to pre-0037).
        "config_hlc": space.config_hlc,
        # The dedicated monotonic roster counter (decoupled from
        # config_sequence on migration 0036). Round-tripped into receiver
        # stubs so a delegated admin's offline-of-owner roster gossip emits
        # versions anchored at the host's value — strictly above every other
        # household's stored member_version — instead of restarting at 1 and
        # being dropped by the version-guarded CRDT merge (C1 regression).
        # Missing on an older sender → stub fails soft to config_sequence.
        "roster_sequence": space.roster_sequence,
        "space_type": space.space_type.value,
        "join_mode": space.join_mode.value,
        # Canonical full wire form (all SpaceFeatures fields) so no toggle is
        # silently dropped — receivers ignore unknown keys, so adding the
        # access-level + subscriber fields here is additive and fail-soft.
        # Notable consumers of the now-federated fields:
        # * ``allowed_post_types`` (§23.49) + the ``*_access`` levels (§4.3) — a
        #   member household enforces them locally on every write its users make
        #   (posts, pages, tasks, stickies, calendar: ``ContentAccessMixin``
        #   against its own stub) and again on what it receives
        #   (``SpaceAuthorship.access_admits``). An older sender omitting a field
        #   → the receiver defaults to all-allowed / OPEN (the historical
        #   behaviour).
        # * ``delegated_admin_authority`` — a §D1b joiner's stub (and a member
        #   applying the config-flip broadcast) needs delegation ON locally
        #   before its SPACE_ADMIN_KEY_SHARE handler accepts the signing seed.
        #   Missing on an older sender → receiver defaults OFF (fail-soft).
        "features": space.features.to_wire_dict(),
        "tz": space.tz,
        # §CP.F1 — federate the host's age gate so member households enforce
        # it on their own join paths (a protected minor below ``min_age`` is
        # refused locally). Missing on an older sender → stub defaults to
        # min_age=0 (no restriction), so this is additive + fail-soft.
        "min_age": space.min_age,
        # §23.50 discovery hint — optional, fail-soft (missing → "general").
        "category": normalize_category(space.category),
        "cover_hash": space.cover_hash,
        "icon_hash": space.icon_hash,
        "about_markdown": space.about_markdown,
        # Read-only archive state — federates so member households go
        # read-only too. Reversible (an unarchive ships archived=False).
        "archived": space.archived,
        # §23.42 @here policy — each member household drops @here from posts
        # it receives unless this is on (and the author is owner/admin by its
        # own roster). Missing on an older sender → OFF (fail closed); an
        # older receiver ignores the key (it doesn't notify @here at all).
        "allow_here_mention": space.allow_here_mention,
        # Retention policy ("delete posts older than N days" + the kept post
        # types). Config, not content: member households mirror it so a
        # co-admin seated on another household sees — and doesn't blindly
        # re-save — the host's real values. Only the host enforces it (the
        # sweep skips mirrored spaces) and the host pins its own values
        # against an inbound snapshot. An older receiver ignores the keys; an
        # older sender omits them and the receiver keeps what it has.
        "retention_days": space.retention_days,
        "retention_exempt_types": list(space.retention_exempt_types),
    }


def _config_measure(space: Space) -> dict:
    """A space's config as the rule measures it: :func:`space_metadata_fields`
    with its counters at their widest — they move on every edit and differ
    between the household that saves and every receiver, so all of them
    measure the same number for the same settings and texts. Receivers
    bound them to that width (:func:`stub_space_from_metadata`)."""
    return space_metadata_fields(
        replace(
            space,
            config_sequence=COUNTER_MAX,
            roster_sequence=COUNTER_MAX,
            config_hlc=str(HLC(COUNTER_MAX, COUNTER_MAX)),
        )
    )


def config_item_bytes(space: Space) -> int:
    """A space's config size as the rule measures it."""
    return space_item_bytes(_config_measure(space))


def _config_too_large(space: Space, held: Space | None) -> bool:
    return space_item_too_large(
        _config_measure(space),
        limit=SPACE_CONFIG_ITEM_MAX_BYTES,
        was=_config_measure(held) if held is not None else None,
    )


def require_config_fits(space: Space, *, was: Space | None = None) -> None:
    """413 (``SPACE_ITEM_TOO_LARGE``) for a space whose config — measured
    whole (:func:`config_item_bytes`), every setting — is over the limit
    every space has (``SPACE_CONFIG_ITEM_MAX_BYTES``). *was* matters only
    when it is itself over the limit (stored before the limit existed):
    then a save no larger passes."""
    if _config_too_large(space, was):
        raise SpaceItemTooLargeError(SPACE_CONFIG_ITEM_MAX_BYTES)


def require_space_name_and_emoji(name: str | None, emoji: str | None) -> None:
    """A space's name and emoji within their own caps (422, coded)."""
    if name is not None and len(name) > SPACE_NAME_MAX_CHARS:
        raise SpaceNameTooLongError(SPACE_NAME_MAX_CHARS)
    if emoji is not None and len(emoji) > MAX_EMOJI_CODEPOINTS:
        raise SpaceEmojiTooLongError(MAX_EMOJI_CODEPOINTS)


def config_within_limit(space: Space, *, held: Space | None, source: str) -> Space:
    """The one receiver rule for a space's config (``SPACE_CONFIG_CHANGED``,
    ``SPACE_CREATED``, a join snapshot, a rotation's config, a GFS
    listing): a config over the limit (and, when the copy held is itself
    over it, larger than that copy) keeps the held description and about
    text — nothing held → none — with a WARNING. Every setting is taken,
    and every security step after it runs: a long text never leaves a
    household enforcing stale settings.

    The rest of a config is bounded where it is read
    (:func:`stub_space_from_metadata`: name, emoji, ids, counters, zone,
    hashes, lists), far below the limit, so the config without its two
    free texts always fits."""
    if not _config_too_large(space, held):
        return space
    log.warning(
        "%s for space %s: its config is over the limit of its kind (%d of "
        "%d bytes) — its settings apply, its description / about text is "
        "not taken",
        source,
        space.id,
        config_item_bytes(space),
        SPACE_CONFIG_ITEM_MAX_BYTES,
    )
    return replace(
        space,
        description=held.description if held is not None else None,
        about_markdown=held.about_markdown if held is not None else None,
    )


async def apply_space_content_key_from_metadata(
    space_id: str,
    *,
    meta: dict,
    space_crypto_service,
    verified_pin: tuple[int, str] | None = None,
) -> None:
    """Persist the §D1b shipped space content key on the receiver side.

    The envelope carrying ``meta`` is itself encrypted to this
    instance (§D1b zero-leak), so by the time we read
    ``meta["space_content_key"]`` it's plaintext only inside this
    process. We immediately re-wrap with the local KEK via
    :meth:`SpaceContentEncryption.import_key` so it lands in
    ``space_keys`` with the same at-rest shape every locally-minted
    key has — the at-rest invariant is "wrapped by THIS instance's
    KEK", and the import path preserves it.

    No-op when the receiver doesn't have a SpaceContentEncryption
    service wired (e.g. test stacks with no KEK), when the host
    didn't ship a key (legacy sender, or pre-key-init space), or
    when the payload is malformed (defensive — we'd rather keep
    the user able to *see* the stub than crash the accept handler).
    """
    if space_crypto_service is None:
        return
    payload = meta.get("space_content_key")
    if not isinstance(payload, dict):
        return
    # Forward-compat lever — receivers reject unknown suites rather
    # than fall back to a default. Senders that don't include
    # ``key_suite`` (this build's first revision) default to the
    # single value we support today.
    suite = payload.get("key_suite", KEY_SUITE_AESGCM_256)
    if suite not in SUPPORTED_KEY_SUITES:
        log.warning(
            "apply_space_content_key_from_metadata: unsupported key_suite "
            "%r for %s; receiver will stay unable to decrypt until "
            "upgraded.",
            suite,
            space_id,
        )
        raise UnsupportedKeySuite(
            f"space content key advertises unsupported key_suite={suite!r}; "
            f"this build supports {sorted(SUPPORTED_KEY_SUITES)!r}",
        )
    epoch = payload.get("epoch")
    key_b64 = payload.get("key_base64")
    if not isinstance(key_b64, str) or epoch is None:
        return
    # Phase 4b — the minting household, used by ``import_key`` as a
    # deterministic tiebreak when two delegated admins rotate to the same
    # epoch concurrently. Absent on a pre-Phase-4b sender → None (degrades to
    # last-writer-wins, the historical behaviour).
    rotated_by = payload.get("rotated_by")
    if rotated_by is not None and not isinstance(rotated_by, str):
        rotated_by = None
    try:
        raw = base64.b64decode(key_b64)
    except Exception:  # pragma: no cover — defensive
        log.warning(
            "apply_space_content_key_from_metadata: invalid base64 for %s",
            space_id,
            exc_info=True,
        )
        return
    if len(raw) != 32:
        log.warning(
            "apply_space_content_key_from_metadata: wrong key length %d for %s",
            len(raw),
            space_id,
        )
        return
    try:
        await space_crypto_service.import_key(
            space_id,
            int(epoch),
            raw,
            rotated_by=rotated_by,
            # v_44 — the pin whose signature authorized this key, when one
            # did: the import is dropped if a rotation retired it meanwhile.
            verified_pin=verified_pin,
        )
    except Exception:  # pragma: no cover — defensive
        log.exception(
            "apply_space_content_key_from_metadata: import_key raised for %s",
            space_id,
        )


async def _apply_space_image_from_metadata(
    space_id: str,
    *,
    meta: dict,
    repo,
    what: str,
    b64_key: str,
    hash_key: str,
    max_dimension: int,
    max_bytes: int,
    sender_caps: SenderCaps | None = None,
) -> bool:
    """Persist one space image a host shipped in ``meta``; ``True`` if stored.

    ``sender_caps`` — asked only for an image over the cap: whether its
    sender caps its images (:func:`sender_caps_space_images`; ``None``:
    it does). From the released v_80 line, which does not, an image over
    the cap but within :data:`SPACE_IMAGE_EMBED_MAX_BYTES` is re-encoded
    here and the rendition stored (INFO): that host keeps working until it
    upgrades.

    Bytes from another household are checked before they are kept: at most
    ``max_bytes`` — the one cap every path carries
    (:data:`SPACE_COVER_MAX_BYTES` / :data:`SPACE_ICON_MAX_BYTES`) — and a
    WebP that fully decodes within ``max_dimension`` (Pillow, off the event
    loop). Anything else is dropped at WARNING and the stored image
    is left alone. The bytes are stored under the announced hash — the
    host's version tag for the image, which a shrunken rendition does not
    digest to — so the SPA's ``?v=<hash>`` cache-buster follows the host.
    Their integrity rides the §24.11-authenticated envelope (and, on a
    config change, the space-authority signature over ``space_meta``).
    """
    if repo is None:
        return False
    b64 = meta.get(b64_key)
    if not isinstance(b64, str) or not b64:
        return False
    image_hash = str(meta.get(hash_key) or "")
    if not image_hash:
        return False
    # 4/3 base64 overhead: refuse an oversize blob before decoding it.
    lenient = (
        len(b64) > 4 * -(-max_bytes // 3)
        and sender_caps is not None
        and not await sender_caps()
    )
    limit = SPACE_IMAGE_EMBED_MAX_BYTES if lenient else max_bytes
    if len(b64) > 4 * -(-limit // 3):
        log.warning(
            "space %s: shipped %s is over the %d-byte cap — keeping the one held",
            space_id,
            what,
            limit,
        )
        return False
    try:
        webp = base64.b64decode(b64, validate=True)
    except binascii.Error, ValueError:
        log.warning("space %s: shipped %s is not valid base64", space_id, what)
        return False
    if len(webp) > limit:
        log.warning(
            "space %s: shipped %s is over the %d-byte cap — keeping the one held",
            space_id,
            what,
            limit,
        )
        return False
    if not await ImageProcessor().is_valid_webp(webp, max_dimension=max_dimension):
        log.warning(
            "space %s: shipped %s is not a WebP within %d px — ignoring it",
            space_id,
            what,
            max_dimension,
        )
        return False
    if len(webp) > max_bytes:
        # A released (v_80) host's image over the one cap: keep a rendition
        # within it — every member holds the same size.
        try:
            fitted = await ImageProcessor().fit_within(webp, max_bytes)
        except ValueError:
            fitted = None
        if fitted is None:
            log.warning(
                "space %s: shipped %s cannot be re-encoded under %d bytes — "
                "keeping the one held",
                space_id,
                what,
                max_bytes,
            )
            return False
        log.info(
            "space %s: %s from a released host is %d bytes (> %d) — re-encoded to %d",
            space_id,
            what,
            len(webp),
            max_bytes,
            len(fitted),
        )
        webp = fitted
    # ``width`` / ``height`` aren't shipped — the SPA renders the image at
    # whatever native dimensions the WebP carries, so 0 is fine.
    await repo.set(
        space_id,
        bytes_webp=webp,
        hash=image_hash,
        width=0,
        height=0,
    )
    return True


async def sender_caps_space_images(federation, instance_id: str) -> bool:
    """Whether household *instance_id* sends a space's cover / icon within
    the one cap (:data:`FederationCapability.MIN_FOR_CAPPED_SPACE_IMAGES`)
    — then an over-cap image from it is refused. The released v_80 line
    does not (it sent paired members up to 256 KiB), and neither does a
    household whose version is unknown: its images are re-encoded instead.
    No federation wired: strict."""
    if federation is None:
        return True
    return await federation.space_member_supports(
        instance_id, min_version=FederationCapability.MIN_FOR_CAPPED_SPACE_IMAGES
    )


async def _join_snapshot() -> bool:
    """:data:`SenderCaps` of a join snapshot: lenient (see
    :func:`seat_join_stub`)."""
    return False


async def apply_space_cover_from_metadata(
    space_id: str,
    *,
    meta: dict,
    cover_repo,
    sender_caps: SenderCaps | None = None,
) -> bool:
    """When a §D1b stub-creation event (or a cover change) carries the
    host's WebP cover bytes (``meta['cover_webp_base64']``), validate +
    persist them via the supplied cover repo so the member's
    ``/api/spaces/{id}/cover`` serves the real image instead of the
    gradient placeholder.

    No-op when ``cover_repo`` isn't wired, when the host didn't ship
    bytes (older sender), or when the bytes are not a valid WebP cover
    (the receiver keeps what it had rather than storing junk).
    """
    return await _apply_space_image_from_metadata(
        space_id,
        meta=meta,
        repo=cover_repo,
        what="cover",
        b64_key="cover_webp_base64",
        hash_key="cover_hash",
        max_dimension=SPACE_COVER_MAX_DIMENSION,
        max_bytes=SPACE_COVER_MAX_BYTES,
        sender_caps=sender_caps,
    )


async def apply_space_icon_from_metadata(
    space_id: str,
    *,
    meta: dict,
    icon_repo,
    sender_caps: SenderCaps | None = None,
) -> bool:
    """Persist the host's icon WebP bytes (``meta['icon_webp_base64']``) on
    a member so ``/api/spaces/{id}/icon`` serves the real avatar. Mirrors
    :func:`apply_space_cover_from_metadata`."""
    return await _apply_space_image_from_metadata(
        space_id,
        meta=meta,
        repo=icon_repo,
        what="icon",
        b64_key="icon_webp_base64",
        hash_key="icon_hash",
        max_dimension=SPACE_ICON_MAX_DIMENSION,
        max_bytes=SPACE_ICON_MAX_BYTES,
        sender_caps=sender_caps,
    )


async def apply_space_images_from_config_change(
    space_id: str,
    *,
    meta: dict,
    previous: Space,
    cover_repo,
    icon_repo,
    sender_caps: SenderCaps | None = None,
) -> None:
    """Bring a member's stored cover / icon in line with an APPLIED
    ``SPACE_CONFIG_CHANGED``.

    Called only after the change passed the owner / authority and
    last-writer-wins gates, so an out-of-order older change can never roll
    the picture back. Per image: bytes shipped → validated and stored
    (:func:`_apply_space_image_from_metadata`); hash cleared by the host →
    the stored image is removed; neither → left alone (a rename, or a
    sender too old to ship bytes, whose hash then updates without them).
    Only a ``space_meta`` that carries the hash key at all is considered,
    so an old flat-shaped payload never clears anything.
    """
    for repo, what, hash_key, b64_key, old_hash, max_dimension, max_bytes in (
        (
            cover_repo,
            "cover",
            "cover_hash",
            "cover_webp_base64",
            previous.cover_hash,
            SPACE_COVER_MAX_DIMENSION,
            SPACE_COVER_MAX_BYTES,
        ),
        (
            icon_repo,
            "icon",
            "icon_hash",
            "icon_webp_base64",
            previous.icon_hash,
            SPACE_ICON_MAX_DIMENSION,
            SPACE_ICON_MAX_BYTES,
        ),
    ):
        if repo is None or hash_key not in meta:
            continue
        if meta.get(b64_key):
            await _apply_space_image_from_metadata(
                space_id,
                meta=meta,
                repo=repo,
                what=what,
                b64_key=b64_key,
                hash_key=hash_key,
                max_dimension=max_dimension,
                max_bytes=max_bytes,
                sender_caps=sender_caps,
            )
        elif not meta.get(hash_key) and old_hash:
            await repo.clear(space_id)


def _games_list_only(
    space: Space,
    features: SpaceFeatures | None,
    *,
    others: tuple[object, ...],
    about_markdown: object,
) -> bool:
    """Whether a config edit changes the space's games list
    (``allowed_apps``, v_77) and nothing else — the edit a moderator may
    make (owner decision D9)."""
    if features is None or features.allowed_apps == space.features.allowed_apps:
        return False
    if (
        any(v is not None for v in others)
        or about_markdown is not _UNSET_MEMBER_PROFILE
    ):
        return False
    return replace(features, allowed_apps=space.features.allowed_apps) == space.features


def _forwarded_games_list_only(params: dict | None) -> bool:
    """A forwarded ``update_config`` whose only change is the games list:
    ``{"features": {"allowed_apps": [...]}}``."""
    if not isinstance(params, dict) or set(params) != {"features"}:
        return False
    feats = params.get("features")
    return isinstance(feats, dict) and set(feats) == {"allowed_apps"}


def stub_space_from_metadata(
    space_id: str,
    *,
    host_instance_id: str,
    meta: dict,
) -> Space:
    """Build a :class:`Space` from a federation metadata payload (the
    counterpart to :func:`space_metadata_for_federation`).

    Used by the §D1b inbound paths — ``PrivateSpaceInviteHandler``
    on receipt of ``SPACE_PRIVATE_INVITE`` and the receiver side of
    ``SpaceInviteTokenRedeemCoordinator`` on receipt of the ACK —
    to seat a local **stub** row in ``spaces``. The joiner doesn't
    own the space, but having the row locally is what makes the
    space show up in their ``/api/spaces`` once they accept and a
    matching ``space_members`` row is inserted.

    ``host_instance_id`` becomes the stub's ``owner_instance_id`` (the
    ``meta["owner_instance_id"]`` field itself is not read here). Config
    paths pass the authenticated sender; the §D1b join paths pass
    :func:`seated_owner_instance` — the snapshot's owner, since a delegated
    admin household may issue the invite. The resulting Space's
    ``owner_instance_id != my_instance`` is the runtime signal for "this is
    a remote space" downstream.
    """
    # Faithful inverse of ``space_metadata_for_federation``'s
    # ``to_wire_dict``. ``from_wire_dict`` parses ``location_mode`` +
    # ``allowed_post_types`` with the SAME defaults this used to do by hand
    # (calendar=True, etc.) and ALSO reconstructs the access-level +
    # subscriber + delegated-admin fields the host now ships. A field absent
    # on an older sender falls back to the dataclass default (all-allowed /
    # OPEN / OFF), so absent-field behaviour is unchanged.
    feats_in = meta.get("features") or {}
    features = SpaceFeatures.from_wire_dict(feats_in)
    return Space(
        id=space_id,
        # Everything but the two free texts is bounded here, where it is
        # read — so the config without them always fits its limit
        # (:func:`config_within_limit`) and the counters never pass the
        # width the size rule measures them at.
        name=(str(meta.get("name") or "") or "Untitled space")[:SPACE_NAME_MAX_CHARS],
        emoji=_bounded_emoji(meta.get("emoji")),
        description=_text_or_none(meta.get("description")),
        # The caller decides the owner (see the docstring); this function
        # never reads meta["owner_instance_id"] itself. Every owner-only
        # fact applied later (authority cert, signed GFS list) is verified
        # against that owner's own identity key.
        owner_instance_id=host_instance_id,
        owner_username=bounded_id(meta.get("owner_username")),
        identity_public_key=bounded_id(meta.get("identity_public_key")),
        config_sequence=bounded_counter(meta.get("config_sequence")),
        # Adopt the winning edit's HLC (migration 0037) so a subsequent LOCAL
        # edit ticks causally after it. Fail-soft to "0-0" for an older sender,
        # which ties under the LWW and falls back to the author tie-break.
        # Stored as parsed and bounded — never the raw string.
        config_hlc=_bounded_hlc(meta.get("config_hlc")),
        # Anchor the stub's roster counter to the host's, failing soft to
        # config_sequence on an older sender (see _coerce_roster_sequence).
        roster_sequence=_coerce_roster_sequence(meta),
        features=features,
        space_type=_coerce_space_type(meta.get("space_type") or "private"),
        join_mode=_coerce_join_mode(meta.get("join_mode") or "invite_only"),
        tz=coerce_tz(meta.get("tz"), context="space config"),
        cover_hash=bounded_id(meta.get("cover_hash")) or None,
        icon_hash=bounded_id(meta.get("icon_hash")) or None,
        about_markdown=_text_or_none(meta.get("about_markdown")),
        archived=bool(meta.get("archived", False)),
        # §CP.F1 — carry the host's age gate into the stub so the joiner
        # household enforces it locally. Fail-soft: older sender omits it
        # → min_age 0 (no restriction).
        min_age=_coerce_min_age(meta.get("min_age")),
        category=normalize_category(meta.get("category")),
        allow_here_mention=meta.get("allow_here_mention") is True,
        retention_days=_coerce_retention_days(meta.get("retention_days")),
        # Lenient: drop post types this household doesn't know (a newer
        # peer's) rather than reject the whole snapshot.
        retention_exempt_types=normalize_retention_exempt_types(
            meta.get("retention_exempt_types")
        ),
        # ``gfs_servers`` is deliberately NOT rebuilt here: ``save`` never
        # writes it, and the owner's signed list is applied separately, only
        # after its signature and freshness check
        # (:func:`apply_gfs_servers_from_metadata`).
    )


#: ``DeliveryResult.error`` values an ACCEPT can fail with that still
#: reach the host later — the envelope is parked (durable outbox, relay
#: throttle window, mesh retry queue). Any other failure is definitive.
_ACCEPT_DELIVERED_LATER: frozenset[str] = frozenset(
    {
        DELIVERY_ERROR_QUEUED,
        DELIVERY_ERROR_RELAY_THROTTLED,
        DELIVERY_ERROR_MESH_DEFERRED,
    }
)

#: What a derived instance id looks like (:func:`socialhome.crypto
#: .derive_instance_id`): 32 lowercase base32 characters.
_DERIVED_INSTANCE_ID = re.compile(r"[a-z2-7]{32}")


def meta_pinned_epoch(meta: dict) -> int:
    """The authority-key epoch a ``space_meta`` pins: the epoch its authority
    cert carries (the receiver applies the cert and pins that epoch), else 0
    (the creation-time key, never certified)."""
    epoch = meta.get("authority_key_epoch")
    if (
        meta.get("authority_cert") is None
        or not isinstance(epoch, int)
        or isinstance(epoch, bool)
        or epoch < 0
    ):
        return 0
    return epoch


def _verified_owner_statement(
    space_id: str,
    meta: dict,
    owner_instance_id: str,
    *,
    authority_key_epoch: int | None = None,
    now_ms: int | None = None,
) -> str | None:
    """The canonical JSON of ``meta["owner_statement"]`` when it is the
    owner's valid, recent statement binding the key ``meta`` pins at
    *authority_key_epoch* (default: the epoch ``meta`` pins), else ``None``.
    Recent as of *now_ms* (default: the clock)."""
    statement = meta.get("owner_statement")
    if statement is None:
        return None
    epoch = (
        meta_pinned_epoch(meta) if authority_key_epoch is None else authority_key_epoch
    )
    try:
        verify_owner_statement(
            statement,
            space_id=space_id,
            owner_instance_id=owner_instance_id,
            authority_pk_hex=str(meta.get("identity_public_key") or ""),
            authority_key_epoch=epoch,
            now_ms=now_ms,
        )
    except InvalidOwnerStatement as exc:  # UnsupportedOwnerStatementSuite too
        log.warning(
            "space %s: ignored an owner statement for %s — %s",
            space_id,
            owner_instance_id,
            exc,
        )
        return None
    except ValueError as exc:
        log.warning("space %s: ignored an owner statement — %s", space_id, exc)
        return None
    return orjson.dumps(statement, option=orjson.OPT_SORT_KEYS).decode()


def resolve_join_owner(
    space_id: str,
    meta: dict,
    issuer_instance_id: str,
    *,
    own_instance_id: str | None,
    now_ms: int | None = None,
) -> JoinOwner:
    """Who a §D1b join stub is seated under (invite or invite-link redeem).

    *now_ms* — the moment the owner statement's freshness is judged at
    (default: the clock; an invitation's accept passes its receipt time).

    The issuer, as before 0093 — unless the snapshot names ANOTHER owner and
    proves it: the owner household's signed statement binding this space to
    the authority key the snapshot pins
    (:func:`socialhome.space_owner_statement.verify_owner_statement`) AND the
    issuer's proof that it holds that key's seed
    (:func:`~socialhome.space_owner_statement.verify_inviter_proof`), i.e. it
    is a delegated admin. Only then is the stub seated under the real owner
    with the issuer as its trusted inviter. A claimed owner that is this
    household itself, or not a derived instance id, is refused outright. So
    a household that merely CLAIMS somebody else owns a space — without the
    owner's signature, or without the seed — gets exactly the pre-0093
    result: the stub names the claimant itself, and nothing is gained.
    """
    claimed = meta.get("owner_instance_id")
    if not isinstance(claimed, str) or not claimed or claimed == issuer_instance_id:
        return JoinOwner(
            owner_instance_id=issuer_instance_id,
            statement_json=_verified_owner_statement(
                space_id, meta, issuer_instance_id, now_ms=now_ms
            ),
        )
    if claimed == own_instance_id or _DERIVED_INSTANCE_ID.fullmatch(claimed) is None:
        log.warning(
            "space %s: invite from %s names an impossible owner — seating "
            "under the inviter",
            space_id,
            issuer_instance_id,
        )
        return JoinOwner(owner_instance_id=issuer_instance_id)
    statement_json = _verified_owner_statement(space_id, meta, claimed, now_ms=now_ms)
    proof_ok = verify_inviter_proof(
        meta.get("inviter_proof"),
        space_id=space_id,
        owner_instance_id=claimed,
        inviter_instance_id=issuer_instance_id,
        authority_pk_hex=str(meta.get("identity_public_key") or ""),
        authority_key_epoch=meta_pinned_epoch(meta),
    )
    if statement_json is None or not proof_ok:
        log.warning(
            "space %s: invite from %s names owner %s without %s — seating "
            "under the inviter (no inviting-admin trust)",
            space_id,
            issuer_instance_id,
            claimed,
            "the owner's statement" if statement_json is None else "a seed proof",
        )
        return JoinOwner(owner_instance_id=issuer_instance_id)
    return JoinOwner(
        owner_instance_id=claimed,
        trusted_inviter=issuer_instance_id,
        statement_json=statement_json,
        proven_epoch=meta_pinned_epoch(meta),
    )


async def admit_join(
    space_repo,
    seat_repo,
    space_id: str,
    meta: dict,
    issuer_instance_id: str,
    *,
    own_instance_id: str | None,
    now_ms: int | None = None,
) -> JoinOwner | None:
    """May a §D1b join snapshot from *issuer_instance_id* seat (or refresh)
    the stub of *space_id* — and under which owner? ``None``: refused.

    Checked when the user joins — the accept of a private invite, or an
    invite-link redeem (migration 0093: an invitation never seats anything
    before its accept, so pending invitations from different households
    for one space id never meet here) — and on receipt of an invite for a
    space this household already holds (one that can never be joined is
    dropped right away).

    * No local row: seat it (:func:`resolve_join_owner`).
    * A row under the SAME owner (an earlier accepted join): refreshed only
      by that owner or by our trusted inviting admin
      (:mod:`socialhome.federation.host_equivalence`) — a delegated admin
      re-inviting another of our users.
    * A row under ANOTHER owner, or our own space: refused. The first
      accepted join stays (trust on first use); a later claimant never takes
      the row over.
    """
    jo = resolve_join_owner(
        space_id,
        meta,
        issuer_instance_id,
        own_instance_id=own_instance_id,
        now_ms=now_ms,
    )
    existing = await space_repo.get(space_id)
    if existing is None:
        return jo
    if own_instance_id and existing.owner_instance_id == own_instance_id:
        return None
    if existing.owner_instance_id == jo.owner_instance_id:
        if issuer_instance_id == existing.owner_instance_id:
            return jo
        if jo.trusted_inviter == issuer_instance_id and await acts_as_host(
            space_repo, seat_repo, existing, issuer_instance_id
        ):
            return jo
        log.warning(
            "space %s: join snapshot from %s refused — neither the owner nor "
            "our trusted inviting admin",
            space_id,
            issuer_instance_id,
        )
        return None
    log.warning(
        "space %s: join snapshot from %s names owner %s, but this household "
        "already joined it under %s — the first join stays",
        space_id,
        issuer_instance_id,
        jo.owner_instance_id,
        existing.owner_instance_id,
    )
    return None


def _invitation_key_context(space_id: str, invite_token: str) -> str:
    return f"space-invitation:{space_id}:{invite_token}"


def seal_join_snapshot(
    meta: dict,
    *,
    space_id: str,
    invite_token: str,
    host_identity_pk: object,
    space_crypto_service,
    received_at_ms: int | None = None,
    owner_instance_id: str | None = None,
) -> str:
    """The ``space_invitations.join_snapshot`` JSON for a pending private
    invite (migration 0093): the issuer's ``space_meta`` with its content
    key KEK-wrapped for this invitation, the issuer's claimed identity key,
    the receipt time and the owner resolved on receipt. A key that cannot
    be sealed here (no key store, malformed) is kept only as a marker, so
    the accept refuses rather than seat a space it cannot decrypt. Raises
    :class:`UnsupportedKeySuite` for a key suite this build does not know."""
    stored = dict(meta)
    key = stored.pop("space_content_key", None)
    if isinstance(key, dict):
        suite = key.get("key_suite", KEY_SUITE_AESGCM_256)
        if suite not in SUPPORTED_KEY_SUITES:
            raise UnsupportedKeySuite(
                f"space content key advertises unsupported key_suite={suite!r}"
            )
        raw: bytes | None
        try:
            raw = base64.b64decode(str(key.get("key_base64") or ""), validate=True)
        except binascii.Error, ValueError:
            raw = None
        sealed = None
        if space_crypto_service is not None and raw is not None and len(raw) == 32:
            sealed = space_crypto_service.seal_at_rest(
                raw, context=_invitation_key_context(space_id, invite_token)
            )
        stored["space_content_key"] = {
            "key_suite": suite,
            "epoch": key.get("epoch"),
            "rotated_by": key.get("rotated_by"),
            "sealed_key": sealed,
        }
    return orjson.dumps(
        {
            "meta": stored,
            "host_identity_pk": (
                host_identity_pk if isinstance(host_identity_pk, str) else None
            ),
            "received_at_ms": received_at_ms,
            "owner_instance_id": owner_instance_id,
        }
    ).decode()


def open_join_snapshot(
    invite: dict, *, space_crypto_service
) -> InvitationSnapshot | None:
    """A pending invitation's stored snapshot, its content key unwrapped
    back into the wire shape — or ``None`` for an invitation stored without
    one (before 0093, or an older sender that shipped no ``space_meta``).

    Raises :class:`SpacePermissionError` when the snapshot carries a content
    key that does not open here (no key store, a changed KEK, a tampered
    row): seating a space this household cannot decrypt helps nobody."""
    raw = invite.get("join_snapshot")
    if not raw:
        return None
    try:
        snapshot = orjson.loads(raw)
    except ValueError:
        return None
    meta = snapshot.get("meta") if isinstance(snapshot, dict) else None
    if not isinstance(meta, dict):
        return None
    meta = dict(meta)
    key = meta.pop("space_content_key", None)
    if isinstance(key, dict):
        sealed = key.get("sealed_key")
        try:
            if space_crypto_service is None or not isinstance(sealed, str):
                raise KeyManagerError("no sealed key or no key store")
            clear = space_crypto_service.open_at_rest(
                sealed,
                context=_invitation_key_context(
                    str(invite.get("space_id") or ""),
                    str(invite.get("invite_token") or ""),
                ),
            )
        except KeyManagerError:
            log.warning(
                "space %s: the invitation's sealed content key does not open "
                "here — refusing the accept",
                invite.get("space_id"),
            )
            raise SpacePermissionError(
                "This invitation's space key cannot be opened on this "
                "household — ask for a new invitation."
            ) from None
        meta["space_content_key"] = {
            "key_suite": key.get("key_suite", KEY_SUITE_AESGCM_256),
            "epoch": key.get("epoch"),
            "rotated_by": key.get("rotated_by"),
            "key_base64": base64.b64encode(clear).decode("ascii"),
        }
    host_pk = snapshot.get("host_identity_pk")
    received = snapshot.get("received_at_ms")
    owner = snapshot.get("owner_instance_id")
    return InvitationSnapshot(
        meta=meta,
        inviter_identity_pk=host_pk if isinstance(host_pk, str) else None,
        received_at_ms=(
            received
            if isinstance(received, int) and not isinstance(received, bool)
            else None
        ),
        owner_instance_id=owner if isinstance(owner, str) else None,
    )


def join_snapshot_min_age(meta: dict) -> int:
    """The ``min_age`` a join snapshot carries (§CP.F1), clamped."""
    return _coerce_min_age(meta.get("min_age"))


async def record_inviter_identity_pk(
    space_repo,
    *,
    space_id: str,
    inviter_instance_id: str,
    claimed_pk_hex: object,
    owner_instance_id: str,
) -> None:
    """Store the inviting household's identity pubkey for the space.

    When the inviter is the space's owner the key lands on the stub as
    ``host_identity_pk`` — the owner's key, which the authority-cert check
    also reads. When a delegated admin household invited us, its key must
    never stand in for the owner's: it is recorded instead on that
    household's own ``space_instances`` row (migration 0078's
    ``identity_pk``), the slot the sync receiver reads for a member provider
    it is not paired with — so the catch-up stream that admin sends still
    verifies, without the admin passing any owner check.

    Why this exists (#648): a member that joined over the mesh is not a
    paired peer of the host, so it has no ``remote_instances`` row — and the
    §25.6 sync receiver verifies each chunk's signature against exactly that
    row. The claim is stored **only** when ``derive_instance_id(pk)`` equals
    the inviter's authenticated instance id, so a sender cannot assert any
    key other than its own real one. Anything malformed or mismatched is
    dropped with a warning (fine for a directly-paired host).
    """
    if not claimed_pk_hex:
        return
    if not isinstance(claimed_pk_hex, str):
        log.warning(
            "§D1b: ignoring non-string host_identity_pk from %s",
            inviter_instance_id,
        )
        return
    try:
        pk = bytes.fromhex(claimed_pk_hex)
    except ValueError:
        log.warning(
            "§D1b: ignoring malformed host_identity_pk hex from %s",
            inviter_instance_id,
        )
        return
    if len(pk) != 32:
        log.warning(
            "§D1b: ignoring host_identity_pk of %d bytes from %s (want 32)",
            len(pk),
            inviter_instance_id,
        )
        return
    if derive_instance_id(pk) != inviter_instance_id:
        log.warning(
            "§D1b: host_identity_pk from %s does not derive to its "
            "instance id — refusing to store it for space %s",
            inviter_instance_id,
            space_id,
        )
        return
    if owner_instance_id == inviter_instance_id:
        await space_repo.set_host_identity_pk(space_id, claimed_pk_hex)
        return
    await space_repo.add_space_instance(space_id, inviter_instance_id)
    await space_repo.set_space_instance_identity_pk(
        space_id, inviter_instance_id, claimed_pk_hex.lower()
    )


async def seat_join_stub(
    *,
    space_repo,
    remote_member_repo,
    bus: EventBus,
    space_id: str,
    meta: dict,
    join: JoinOwner,
    issuer_instance_id: str,
    joining_user_id: str,
    own_instance_id: str | None,
    cover_repo=None,
    icon_repo=None,
    space_crypto_service=None,
    inviter_identity_pk: object = None,
) -> None:
    """Seat the local stub of a remote space from an admitted join snapshot
    (:func:`admit_join`) — the private-invite accept and the invite-link
    redeem share it, so their seating never drifts. The stub is seated under
    ``join.owner_instance_id``; the joining user's own ``space_members`` row
    is the caller's (its role differs per path)."""
    owner_instance = join.owner_instance_id
    # The one receiver rule for a space's config: over the limit and larger
    # than what we hold → seated without that text.
    stub = config_within_limit(
        stub_space_from_metadata(space_id, host_instance_id=owner_instance, meta=meta),
        held=await space_repo.get(space_id),
        source=f"join snapshot from {issuer_instance_id}",
    )
    await space_repo.save(stub)
    # Pin the epoch the owner's cert names FIRST (a replayed older cert can
    # never move the pin back), then record the inviting admin + the owner's
    # statement for that key and epoch.
    cert = meta.get("authority_cert")
    if cert is not None:
        seated = await space_repo.get(space_id)
        if seated is not None:
            await apply_authority_cert(
                space_repo, seated, cert, own_instance_id=own_instance_id or ""
            )
    await seat_join_owner_state(space_repo, space_id, join, issuer_instance_id)
    # The owner's signed GFS list, relayed by the issuer; taken only under
    # the owner's signature.
    await apply_gfs_servers_from_metadata(
        space_repo, space_id, meta=meta, owner_instance_id=owner_instance
    )
    await record_inviter_identity_pk(
        space_repo,
        space_id=space_id,
        inviter_instance_id=issuer_instance_id,
        claimed_pk_hex=inviter_identity_pk,
        owner_instance_id=owner_instance,
    )
    # A join snapshot is always taken leniently: it was sealed when the
    # invitation was made, maybe by a host that upgraded since, so its image
    # over the cap is re-encoded rather than dropped.
    await apply_space_cover_from_metadata(
        space_id, meta=meta, cover_repo=cover_repo, sender_caps=_join_snapshot
    )
    await apply_space_icon_from_metadata(
        space_id, meta=meta, icon_repo=icon_repo, sender_caps=_join_snapshot
    )
    await apply_space_content_key_from_metadata(
        space_id, meta=meta, space_crypto_service=space_crypto_service
    )
    # §D1b member-list mirror (#115): every other member as a
    # ``SpaceRemoteMember`` with the snapshot's role (never a blanket
    # ``member`` — mirroring a Follower as a member made every other
    # household accept its writes). The joiner's own row is the caller's.
    roster = meta.get("roster")
    owner_uid = owner_seat_from_roster(roster, owner_instance)
    if owner_uid is not None:
        await space_repo.set_owner_user_id(space_id, owner_uid)
    if not isinstance(roster, list) or remote_member_repo is None:
        return
    for entry in roster:
        if not isinstance(entry, dict):
            continue
        user_id = str(entry.get("user_id") or "")
        inst_id = str(entry.get("instance_id") or "")
        if not user_id or not inst_id or user_id == joining_user_id:
            continue
        await remote_member_repo.add(
            space_id=space_id,
            instance_id=inst_id,
            user_id=user_id,
            user_pk=str(entry["user_pk"]) if entry.get("user_pk") else None,
            display_name=(
                str(entry["display_name"]) if entry.get("display_name") else None
            ),
            role=mirrorable_remote_role(entry.get("role")),
        )
        await bus.publish(
            SpaceRemoteSeatLive(space_id=space_id, instance_id=inst_id, user_id=user_id)
        )


async def expire_superseded_invitations(
    space_repo, space_id: str, join: JoinOwner, issuer_instance_id: str
) -> None:
    """After a join seated *space_id*: expire the pending invitations from
    every other household — the owner's and the issuer's (another local
    user's invitation from them) can still be joined, nobody else's can."""
    await space_repo.expire_remote_invitations_except(
        space_id, frozenset({join.owner_instance_id, issuer_instance_id})
    )


async def seat_join_owner_state(
    space_repo, space_id: str, jo: JoinOwner, issuer_instance_id: str
) -> None:
    """After the stub was saved: record the trusted inviting admin and keep
    the owner's verified statement (both migration 0093)."""
    if jo.trusted_inviter:
        await space_repo.set_invited_by(
            space_id, jo.trusted_inviter, jo.proven_epoch or 0
        )
    if jo.statement_json:
        await store_owner_statement(space_repo, space_id, jo.statement_json)


async def apply_owner_statement_from_metadata(
    space_repo,
    space_id: str,
    *,
    meta: dict,
    owner_instance_id: str,
    authority_key_epoch: int | None = None,
) -> bool:
    """Keep the owner's statement a ``space_meta`` carries — when it verifies
    for the stub's owner and the key (and epoch) we pin, and is newer than
    the one held. ``True`` when stored."""
    statement_json = _verified_owner_statement(
        space_id, meta, owner_instance_id, authority_key_epoch=authority_key_epoch
    )
    if statement_json is None:
        return False
    return await store_owner_statement(space_repo, space_id, statement_json)


async def store_owner_statement(space_repo, space_id: str, statement_json: str) -> bool:
    """Store a VERIFIED statement unless the held one is better: one for
    the same authority key at a higher ``(authority_key_epoch, issued_at)``.
    A held statement for another key (a pin the space has moved on from)
    always gives way."""
    current = await space_repo.get(space_id)
    if current is None:
        return False
    if current.owner_statement:
        try:
            held = orjson.loads(current.owner_statement)
            new = orjson.loads(statement_json)
            same_key = (
                str(held.get("authority_pk", "")).lower()
                == str(new["authority_pk"]).lower()
            )
            if same_key and (
                int(held.get("authority_key_epoch", -1)),
                int(held.get("issued_at", -1)),
            ) >= (int(new["authority_key_epoch"]), int(new["issued_at"])):
                return False
        except ValueError, TypeError, AttributeError, KeyError:
            pass
    await space_repo.set_owner_statement(space_id, statement_json)
    return True


async def apply_gfs_servers_from_metadata(
    space_repo,
    space_id: str,
    *,
    meta: dict,
    owner_instance_id: str,
) -> bool:
    """Store the owner's signed GFS list a ``space_meta`` carries; ``True``
    when it was stored.

    Taken only when it is the OWNER household's signature for this space
    (``derive_instance_id(owner_pk) == owner_instance_id``,
    :func:`socialhome.gfs_server_list_sig.verify_gfs_server_list`) AND its
    ``issued_at`` is newer than the stored list's. Anything else — absent,
    malformed, an unknown suite, another household's signature, a replayed
    older list — leaves the stored value alone (a fresh stub stays ``None``).
    Whoever relays it does not matter: a delegated admin can carry the
    owner's list, never its own.
    """
    if "gfs_servers" not in meta:
        return False
    try:
        signed = SignedGfsServerList.from_wire(meta.get("gfs_servers"))
    except ValueError as exc:  # UnsupportedGfsServersSigSuite included
        log.warning("space %s: ignored a malformed GFS list — %s", space_id, exc)
        return False
    if not verify_gfs_server_list(
        signed, space_id=space_id, owner_instance_id=owner_instance_id
    ):
        log.warning(
            "space %s: ignored a GFS list not signed by the owner household %s",
            space_id,
            owner_instance_id,
        )
        return False
    now_ms = int(datetime.now(UTC).timestamp() * 1000)
    if signed.issued_at > now_ms + MAX_STATEMENT_FUTURE_SKEW_MS:
        # A runaway counter would make every later owner list look older.
        log.warning(
            "space %s: ignored a GFS list issued more than a day ahead", space_id
        )
        return False
    current = await space_repo.get(space_id)
    if current is None:
        return False
    stored = current.gfs_servers
    if stored is not None and signed.issued_at <= stored.issued_at:
        if signed != stored:
            log.info(
                "space %s: ignored an older owner GFS list (issued_at %d <= %d)",
                space_id,
                signed.issued_at,
                stored.issued_at,
            )
        return False
    await space_repo.set_gfs_servers(space_id, signed)
    return True


def keep_local_space_state(
    refreshed: Space,
    *,
    existing: Space,
    meta: dict,
    we_host: bool,
) -> Space:
    """Carry the row's local state across a SPACE_CONFIG_CHANGED snapshot.

    ``stub_space_from_metadata`` rebuilds a whole :class:`Space` from the
    wire, so every field that never federates comes back at its dataclass
    default, and ``save`` writes it over the stored row. On the HOST — which
    receives a seed-holding delegated admin's authority-signed snapshot —
    that used to wipe its join code, geo-gate, bot toggle and retention
    policy. Keep them from ``existing``:

    * Host-local state (join code, geo-gate, bot toggle, dissolve bookkeeping)
      never federates; the stored value always wins.
    * Retention is mirrored (it rides ``space_meta``) but enforced by the host
      alone, so the host pins its own values — a co-admin's mirror may be
      stale, and a co-admin's retention edit reaches the host as a forwarded
      ``update_config`` instead. A member household takes the host's values
      when the snapshot carries them, and keeps what it has when an older
      sender omits them ("absent" is "unknown", not "Forever").
    * The games list (``features.allowed_apps``, v_77) likewise: a snapshot
      from an older household carries no ``allowed_apps`` key, and that
      means "unknown" — the stored list stays, never emptied.
    """
    keep_retention = we_host or "retention_days" not in meta
    keep_exempt = we_host or "retention_exempt_types" not in meta
    feats_in = meta.get("features")
    if not isinstance(feats_in, dict) or "allowed_apps" not in feats_in:
        refreshed = replace(
            refreshed,
            features=replace(
                refreshed.features, allowed_apps=existing.features.allowed_apps
            ),
        )
    return replace(
        refreshed,
        join_code=existing.join_code,
        lat=existing.lat,
        lon=existing.lon,
        radius_km=existing.radius_km,
        bot_enabled=existing.bot_enabled,
        dissolved=existing.dissolved,
        archived_reason=existing.archived_reason,
        retention_days=(
            existing.retention_days if keep_retention else refreshed.retention_days
        ),
        retention_exempt_types=(
            existing.retention_exempt_types
            if keep_exempt
            else refreshed.retention_exempt_types
        ),
        gfs_servers=existing.gfs_servers,
    )


def _coerce_retention_days(value: object) -> int | None:
    """A federated ``retention_days``: a positive int, else ``None`` (forever).

    ``bool`` is an ``int`` subclass, so it is rejected explicitly — a
    malformed ``true`` must not read as "delete after 1 day".
    """
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        return None
    return value


def _coerce_roster_sequence(meta: dict) -> int:
    """Anchor a stub's roster counter from a federation meta payload.

    Reads ``roster_sequence`` when the sender ships it; fails soft to
    ``config_sequence`` when absent (an older sender / pre-fix snapshot).
    config_sequence was the pre-commit gossip source, so it stays ≥ every
    historical member_version — keeping the stub monotonically anchored so a
    delegated admin's offline-of-owner roster gossip emits versions strictly
    above every other household's stored member_version (C1 regression).
    """
    raw = meta.get("roster_sequence")
    if raw is None:
        raw = meta.get("config_sequence") or 0
    return bounded_counter(raw)


def _bounded_hlc(raw: object) -> str:
    """A config HLC read from the wire, parsed and bounded (each part a
    64-bit counter): ``"0-0"`` for anything else."""
    hlc = HLC.parse(raw)
    if not (0 <= hlc.physical_ms <= COUNTER_MAX and 0 <= hlc.counter <= COUNTER_MAX):
        return str(HLC())
    return str(hlc)


def _bounded_emoji(raw: object) -> str | None:
    """A space emoji read from the wire: within its cap, else none."""
    if not isinstance(raw, str) or not raw or len(raw) > MAX_EMOJI_CODEPOINTS:
        return None
    return raw


def _text_or_none(raw: object) -> str | None:
    """A free text of a space's config read from the wire (measured with
    the config): a string, else none."""
    return raw if isinstance(raw, str) else None


def _coerce_min_age(value: object) -> int:
    """Clamp a federated ``min_age`` to the allowed set ({0,13,16,18}).

    Thin alias for :func:`socialhome.domain.space.normalize_min_age`, kept
    for the existing federation importers.
    """
    return normalize_min_age(value)


async def can_seat_remote_stub(
    space_repo,
    space_id: str,
    issuer_instance_id: str,
) -> bool:
    """§D1b anti-hijack — may an inbound stub for *space_id* shipped by
    *issuer_instance_id* be seated / overwritten?

    Returns ``False`` when a local ``spaces`` row already exists owned by a
    **different** instance: a remote peer must not ship metadata that
    clobbers a space we already hold under another host (which would
    rewrite its name/owner/config and import a foreign content key). A
    brand-new space (no local row) is always seatable, and re-seating a
    row already owned by this issuer is fine.

    ``issuer_instance_id`` MUST be the authenticated envelope sender
    (``event.from_instance`` / the redeemed issuer), never the
    attacker-controlled ``meta["owner_instance_id"]`` — otherwise a
    malicious host could spoof the claimed owner to pass the check.
    Mirrors the host-authority guard in
    ``FederationInboundService._on_space_config_changed``.
    """
    existing = await space_repo.get(space_id)
    return existing is None or existing.owner_instance_id == issuer_instance_id


def _local_area_from_input(
    space_type: SpaceType, lat: object, lon: object, radius_km: object
) -> LocalArea | None:
    """The local area a create / settings body names, or ``None`` when it
    names none. All three of ``lat`` / ``lon`` / ``radius_km`` or none
    (``ValueError``, 422); only a PUBLIC space takes one
    (:class:`LocalAreaPublicOnlyError`)."""
    given = [v is not None for v in (lat, lon, radius_km)]
    if not any(given):
        return None
    if not all(given):
        raise ValueError("lat, lon and radius_km go together")
    if space_type is not SpaceType.PUBLIC:
        raise LocalAreaPublicOnlyError()
    return validate_local_area(lat, lon, radius_km)


def _place_pin_from_input(space_type: SpaceType, place: object) -> PlacePin | None:
    """The pin a create / settings body names (``{lat, lon}``), or ``None``
    when it names none. Only a GLOBAL space takes one
    (:class:`PlacePinGlobalOnlyError`); a malformed one is a ``ValueError``
    (422)."""
    if place is None:
        return None
    if space_type is not SpaceType.GLOBAL:
        raise PlacePinGlobalOnlyError()
    return validate_place_pin(place)


def _coerce_space_type(value: SpaceType | str) -> SpaceType:
    if isinstance(value, SpaceType):
        return value
    try:
        return SpaceType(value)
    except ValueError as exc:
        raise ValueError(f"invalid space type {value!r}") from exc


def _coerce_join_mode(value: JoinMode | str) -> JoinMode:
    if isinstance(value, JoinMode):
        return value
    try:
        return JoinMode(value)
    except ValueError as exc:
        raise ValueError(f"invalid join mode {value!r}") from exc


def _owed_since(value: str) -> datetime:
    """The repo's naive UTC ``YYYY-MM-DD HH:MM:SS`` as an aware datetime."""
    return datetime.fromisoformat(value).replace(tzinfo=UTC)


def _coerce_post_type(value: PostType | str) -> PostType:
    if isinstance(value, PostType):
        return value
    try:
        return PostType(value)
    except ValueError as exc:
        raise ValueError(f"invalid post type {value!r}") from exc


def _coerce_comment_type(value: CommentType | str) -> CommentType:
    if isinstance(value, CommentType):
        return value
    try:
        return CommentType(value)
    except ValueError as exc:
        raise ValueError(f"invalid comment type {value!r}") from exc


#: Cap for the optional location-post label. Mirrors
#: feed_service.LOCATION_LABEL_MAX so the household + space surfaces
#: agree.
LOCATION_LABEL_MAX = 80


def _validate_space_content(
    post_type: PostType,
    content: str | None,
    file_meta: FileMeta | None,
    location: LocationData | None = None,
    image_urls: tuple[str, ...] = (),
) -> None:
    if post_type is PostType.FILE and file_meta is None:
        raise ValueError("file post requires file_meta")
    if post_type is PostType.IMAGE:
        if not image_urls:
            raise ValueError("image post requires at least one image_url")
        if len(image_urls) > FEED_POST_MAX_IMAGES:
            raise ValueError(
                f"image post may carry at most {FEED_POST_MAX_IMAGES} images",
            )
    if post_type is PostType.LOCATION:
        if location is None:
            raise ValueError("location post requires lat/lon")
        if location.label is not None and len(location.label) > LOCATION_LABEL_MAX:
            raise ValueError(
                f"location label exceeds {LOCATION_LABEL_MAX} characters",
            )
    if post_type in (PostType.TEXT, PostType.TRANSCRIPT) and (
        not content or not content.strip()
    ):
        raise ValueError(f"{post_type.value} post requires content")
    if post_type is not PostType.IMAGE and image_urls:
        raise ValueError(
            f"{post_type.value} post must not carry image_urls",
        )
    _validate_text_length(content, limit=MAX_POST_LENGTH)


def _validate_text_length(
    content: str | None,
    *,
    limit: int,
) -> None:
    if content is None:
        return
    if len(content) > limit:
        raise ValueError(f"content exceeds maximum length of {limit} characters")
