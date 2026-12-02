"""Federation inbound service — land remote DM/space/user events locally (§24).

The §24.11 validation pipeline (``federation/inbound_validator.py``) has
already verified signature, replay cache, ban list, and decrypted the
payload by the time an event reaches the event registry. Handlers
attached by this service persist the effect locally and publish the
matching :class:`DomainEvent` on the bus so
:class:`~socialhome.services.realtime_service.RealtimeService` can
fan out to WebSocket clients.

Events without a concrete subscriber fall through to a debug log — the
event dispatch registry never raises, so silent drops are observable.
"""

from __future__ import annotations

import base64
import binascii
import functools
import logging
import pathlib
from collections.abc import Mapping
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Protocol

import aiofiles
import aiofiles.os
import orjson

from ..crypto import (
    UnsupportedUserSigSuite,
    derive_instance_id,
    derive_user_id,
    verify_user_identity_assertion,
)
from ..domain.bazaar_thread import is_listing_thread_id
from ..domain.content_row_id import POST_KEYS, content_row_id, row_id_from_keys
from ..domain.conversation import (
    MESSAGE_TYPES,
    Conversation,
    ConversationMember,
    ConversationMessage,
    ConversationType,
    RemoteConversationMember,
)
from ..domain.dm_location import normalise_location_content
from ..domain.events import (
    CommentAdded,
    CommentDeleted,
    CommentUpdated,
    DmMessageCreated,
    DmMessageDeleted,
    DmMessageReactionChanged,
    DmMessageUpdated,
    HighlightFrameAdded,
    HighlightFrameReactionChanged,
    HighlightFrameRemoved,
    HighlightFrameViewed,
    HighlightRemoved,
    MomentCreated,
    MomentDeleted,
    MomentReactionChanged,
    PostDeleted,
    PostEdited,
    PostReactionChanged,
    SpaceConfigChanged,
    SpaceFeaturesApplied,
    SpaceMemberProfileUpdated,
    SpacePostCreated,
    UserStatusChanged,
)
from ..domain.federation_capabilities import FederationCapability
from ..domain.file_hashes import (
    FileHash,
    blob_hash,
    is_space_content_media_name,
    parse_file_hashes,
    space_content_media_name,
)
from ..domain.highlight import (
    Highlight,
    HighlightAudience,
    HighlightFrame,
    HighlightFrameType,
)
from ..domain.link_preview import card_survives_edit
from ..domain.media_constraints import (
    is_reserved_media_name,
    is_safe_media_name,
    local_media_ref,
    space_media_ref,
)
from ..domain.mention import Mention
from ..domain.moment import (
    MOMENT_MAX_LIFETIME_DAYS,
    MOMENT_REACTION_MAX_EMOJI_BYTES,
    Moment,
    MomentTombstone,
    clamp_moment_expiry,
    is_valid_moment_reaction,
)
from ..domain.picture_hash import clean_picture_hash
from ..domain.post import (
    FEED_POST_MAX_IMAGES,
    Comment,
    CommentType,
    LocationData,
    Post,
    PostType,
    file_meta_from_wire,
    keep_newer_edit,
)
from ..domain.presence import truncate_coord
from ..domain.space import (
    MODERATION_BLOCK_KEY,
    ContentAction,
    ModerationStatus,
    SpaceRole,
    role_change_event_type,
)
from ..domain.space_item import (
    StaleItemStamp,
    item_stamp,
    reaction_emoji_ok,
    stamp_to_db,
    stored_stamp,
)
from ..domain.space_media_fields import item_media_urls
from ..domain.space_media_ref import (
    MEDIA_REFS_FIELD,
    SpaceMediaLocalization,
    post_media_urls,
    space_page_media_name,
)
from ..domain.user import (
    RemoteUser,
    UserIdentityAssertion,
    UserStatus,
    clean_status_emoji,
    clean_status_text,
)
from ..federation.dm_scope import DM_HOLD_SCOPE, DmScope, refuse
from ..federation.host_equivalence import (
    acts_as_host,
    touches_owner_household,
)
from ..federation.owner_bound_id import (
    MOMENT_KIND,
    SPACE_COMMENT_KIND,
    SPACE_POST_KIND,
    OwnerBinding,
    check_owner_bound_id,
    is_owner_bound,
    owner_bound_id_refused,
)
from ..federation.pending_parent_buffer import (
    PARENT_COMMENT,
    PARENT_POST,
    PendingParentBuffer,
)
from ..federation.space_authorship import SpaceAuthorship, payload_actor
from ..federation.space_scope import (
    log_cross_space_refusal,
    log_not_applied,
    resolve_space_id,
)
from ..infrastructure.event_bus import EventBus
from ..infrastructure.hlc import HLC, HLC_MAX_DRIFT_MS
from ..media.cleanup import unlink_space_item_media
from ..media.profile_picture import (
    PROFILE_PICTURE_MAX_DIMENSION,
    reencode_peer_picture,
)
from ..moment_origin import (
    REACH_FIELD,
    carries_no_relay,
    check_relayed_moment_origin,
    moment_hop_of,
    moment_reach_of,
)
from ..rate_limiter import RateLimiter
from ..utils.datetime import parse_iso8601_lenient
from .dm_audience import local_audience
from .dm_mentions import MENTIONABLE_TYPES, DmMentionResolver
from .inbound_media_store import (
    SPACE_MEDIA_MAX_BYTES,
    dm_media_max_bytes,
    dm_media_name,
    drop_parts,
    inbound_size_refusal,
    link_once,
    media_basename,
    media_file_path,
    note_existing,
    parse_chunk_meta,
    partial_key,
    space_direct_media_name,
    space_media_refs,
    store_chunk,
    verbatim_local_media_ref,
)
from .link_preview_service import (
    space_wire_link_preview,
)
from .protection_gate import ProtectionGateMixin
from .space_authority_pin import AuthorityCertOutcome, apply_authority_cert
from .space_crypto_service import (
    UnsupportedAuthoritySuite,
    strip_authority_sig_fields,
    verify_authority_event,
)
from .space_media_names import SpaceMediaNamer, comment_media_ref
from .space_mentions import SpaceMentionResolver
from .space_moderation_federation import moderation_media_urls
from .space_service import (
    apply_gfs_servers_from_metadata,
    apply_owner_statement_from_metadata,
    apply_space_images_from_config_change,
    config_within_limit,
    keep_local_space_state,
    sender_caps_space_images,
    stub_space_from_metadata,
)

if TYPE_CHECKING:
    from ..domain.federation import FederationEvent
    from ..domain.page import Page
    from ..federation.pending_seat_buffer import PendingSeatBuffer
    from ..repositories.bazaar_repo import AbstractBazaarRepo
    from ..repositories.calendar_repo import AbstractSpaceCalendarRepo
    from ..repositories.conversation_repo import AbstractConversationRepo
    from ..repositories.federation_repo import AbstractFederationRepo
    from ..repositories.gallery_repo import AbstractGalleryRepo
    from ..repositories.highlight_repo import AbstractHighlightRepo
    from ..repositories.media_reference_repo import AbstractMediaReferenceRepo
    from ..repositories.moment_repo import AbstractMomentRepo
    from ..repositories.page_repo import AbstractPageRepo
    from ..repositories.space_cover_repo import AbstractSpaceCoverRepo
    from ..repositories.space_icon_repo import AbstractSpaceIconRepo
    from ..repositories.space_post_repo import AbstractSpacePostRepo
    from ..repositories.space_repo import AbstractSpaceRepo
    from ..repositories.user_repo import AbstractUserRepo
    from .dm_group_service import DmGroupService
    from .moment_federation_outbound import MomentFederationOutbound
    from .moment_reaction_router import MomentReactionRouter
    from .relay_policy import RelayPolicy
    from .space_media_gfs_fetcher import SpaceMediaGfsFetcher

log = logging.getLogger(__name__)


#: v_93 — most applied ``SPACE_POST_REACTION`` events ANNOUNCED on the bus
#: (notifications) from one household in one space per minute; one past it
#: is still stored. A backstop a reconnect burst passes: an honest
#: household's queued toggles are coalesced per reaction.
REACTION_ARRIVALS_PER_MIN: int = 600


class HighlightAudienceCheck(Protocol):
    """Who one of our highlights reached (``HighlightFederationOutbound``)."""

    async def reaches(
        self, highlight: Highlight, *, instance_id: str, user_id: str
    ) -> bool: ...


#: Hold-buffer scope for DMs waiting on their sender's user sync.
_DM_HOLD_SCOPE = DM_HOLD_SCOPE

#: Why a ``SPACE_MEDIA_BLOB`` is refused (:meth:`FederationInboundService
#: ._space_media_in_scope`): its row lives in another space…
_ROW_ELSEWHERE = "row of another space"
#: …or its row here does not show the sender's file…
_NOT_ITS_FILE = "not a file of the row as held here"
#: …or (v_86) the row here lists the file's hash, but the sender is neither
#: the row's author household nor a trusted one, or the row is deleted.
_NOT_A_FILLER = "not the author's or a trusted household, or the row is deleted"
#: A held submission's files are filled while it is pending or approved —
#: never once rejected or expired (its payload is purged).
_FILLABLE_HELD = frozenset({ModerationStatus.PENDING, ModerationStatus.APPROVED})


def _scoped(shows_file: bool) -> str | None:
    return None if shows_file else _NOT_ITS_FILE


def _item_names(resource: str, item: object) -> set[str]:
    """The file names a space item of *resource* shows — the registry's
    fields (:func:`~socialhome.domain.space_media_fields.item_media_urls`)."""
    return {media_basename(u) for u in item_media_urls(resource, item)}


def _moment_expired(expires_at: object) -> bool:
    """True iff ``expires_at`` parses and is already in the past.

    Naive timestamps are UTC. An absent or unparseable value is left to
    the existing handling (the row is stored and never shown).
    """
    if not isinstance(expires_at, str) or not expires_at:
        return False
    try:
        when = datetime.fromisoformat(expires_at)
    except ValueError:
        return False
    if when.tzinfo is None:
        when = when.replace(tzinfo=UTC)
    return when <= datetime.now(UTC)


def _instance_ids_of(pks_hex: frozenset[str]) -> set[str]:
    """The instance ids the 64-hex Ed25519 household keys *pks_hex* derive
    (an instance id IS ``derive_instance_id(pk)``); a malformed key derives
    nothing."""
    ids: set[str] = set()
    for pk in pks_hex:
        try:
            ids.add(derive_instance_id(bytes.fromhex(pk)))
        except ValueError:
            continue
    return ids


def _now_iso() -> str:
    return datetime.now(UTC).isoformat()


def _parse_utc(value: object) -> datetime | None:
    """An ISO-8601 time as aware UTC (a naive SQLite ``datetime('now')`` is
    UTC); ``None`` when absent or unreadable."""
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)


def _status_from_wire(p: dict) -> UserStatus | None:
    """Parse a federated ``{emoji, text, expires_at}`` status.

    Same caps the local ``PATCH /api/me`` applies — a peer can't push a
    multi-line essay into our status surfaces; raises ``ValueError`` when
    they are broken. ``None`` when neither emoji nor text is set. Shared by
    ``USER_STATUS_UPDATED`` and the ``status`` of a ``USERS_SYNC`` entry.
    """
    emoji = clean_status_emoji(p.get("emoji"))
    text = clean_status_text(p.get("text"))
    if emoji is None and text is None:
        return None
    return UserStatus(
        emoji=emoji,
        text=text,
        expires_at=str(p["expires_at"]) if p.get("expires_at") else None,
    )


def _coerce_sequence(meta: dict, payload: dict) -> int | None:
    """Pull ``config_sequence`` out of a SPACE_CONFIG_CHANGED payload.

    Senders ship the integer at two layers — the flat legacy
    ``payload["sequence"]`` (catch-up reply path + SpaceConfigOutbound)
    and inside the modern ``space_meta`` blob as
    ``space_meta["config_sequence"]``. Prefer the legacy field because
    it's the one every sender populates today; fall through to the
    space_meta value if a future sender drops the legacy shape.

    Returns ``None`` when neither layer carries an integer — the caller
    treats that as "no guard available, fall through to upsert" so a
    malformed/older sender doesn't accidentally lock us out of legitimate
    updates.
    """
    raw = payload.get("sequence")
    if raw is None:
        raw = meta.get("config_sequence")
    if raw is None:
        return None
    try:
        return int(raw)
    except TypeError, ValueError:
        return None


#: Mapping from canonical media MIME types (produced by
#: :class:`ImageProcessor` / :class:`VideoProcessor`) to file
#: extensions for the receiver-side ``DM_MEDIA_BLOB`` write. Falls
#: back to ``.bin`` for unknown types — the receiver's bubble will
#: still render the file pill (clicking opens the system handler
#: based on response MIME, not extension). Kept narrow on purpose —
#: only MIME types we actually produce or accept upstream.
_MEDIA_MIME_EXT: dict[str, str] = {
    "image/webp": ".webp",
    "image/jpeg": ".jpg",
    "image/png": ".png",
    "image/gif": ".gif",
    "video/webm": ".webm",
    "video/mp4": ".mp4",
    "audio/ogg": ".ogg",
    "audio/webm": ".webm",
    "audio/mp4": ".m4a",
    "application/pdf": ".pdf",
}


def _mime_to_ext(mime_type: str) -> str:
    return _MEDIA_MIME_EXT.get(mime_type.lower(), ".bin")


def _page_scope(
    page: Page, space_id: str, filename: str, sent: str, known_only: bool
) -> str | None:
    """A space page's file (v_82): the page keeps the names its host's
    version shows. One it shows lands (``None``); the name a sender pushes
    that the page shows under a name not bound to the sender is
    :data:`_NOT_ITS_FILE` (only the host fills it, :meth:`_host_fills`).
    Any other sender-bound file is taken (``None``, unless ``known_only``):
    a proposer's new file can overtake the edit that shows it, and a name
    bound to its sender is filled by nobody else."""
    if page.space_id != space_id:
        return _ROW_ELSEWHERE
    shown = _item_names("pages", page)
    if filename in shown:
        return None
    if known_only or sent in shown:
        return _NOT_ITS_FILE
    return None


def _declared_size(payload: dict, raw: bytes, chunk_count: int) -> int:
    """Whole-file size of a media blob: the chunk itself, or the sender's
    ``file_size_bytes`` for a multi-chunk transfer (``-1`` if absent)."""
    if chunk_count == 1:
        return len(raw)
    try:
        return int(payload.get("file_size_bytes") or -1)
    except TypeError, ValueError:
        return -1


def _size_declared(total_size: int, chunk_count: int, what: str, name: str) -> bool:
    """A multi-chunk blob must declare a positive ``file_size_bytes``.

    Every sender has (DM since #323, space since #440); without it the
    assembled-size check could be skipped silently, so such a chunk is
    dropped. A single chunk's size is the chunk itself.
    """
    if chunk_count == 1 or total_size > 0:
        return True
    log.warning(
        "%s: multi-chunk blob %s declares no positive file_size_bytes — dropping",
        what,
        name,
    )
    return False


def _size_allowed(
    *,
    total_size: int,
    chunk_len: int,
    chunk_count: int,
    max_bytes: int,
    what: str,
    name: str,
    from_instance: str,
) -> bool:
    """Whether one chunk of a media blob fits the receiving path's cap.

    Refused (WARNING, nothing written) when the declared whole file is over
    ``max_bytes`` or the chunk can't be part of it — see
    :func:`inbound_size_refusal`.
    """
    reason = inbound_size_refusal(
        total_size=total_size,
        chunk_len=chunk_len,
        chunk_count=chunk_count,
        max_bytes=max_bytes,
    )
    if reason is None:
        return True
    log.warning("%s from %s: %s %s — dropping", what, from_instance, name, reason)
    return False


#: Magic-byte signatures for the MIME types the upload pipeline
#: actually produces — :class:`ImageProcessor` always outputs
#: ``image/webp``, :class:`VideoProcessor` always outputs
#: ``video/webm``, and :class:`AudioProcessor` always outputs
#: ``audio/ogg`` (voice notes). Any other ``mime_type`` declared on
#: an inbound ``image`` / ``video`` / ``audio`` blob means either
#: the sender's instance is compromised or skipped the upload
#: pipeline; ``_bytes_match_mime`` returns ``False`` in that case so
#: :meth:`_on_dm_media_blob` flips the row to
#: ``media_sync_status='failed'``. ``type='file'`` blobs (PDFs,
#: ZIPs, arbitrary payloads) don't have a fixed signature and skip
#: the check.
_BLOB_MAGIC: dict[str, tuple[int, bytes]] = {
    "image/webp": (8, b"WEBP"),
    "video/webm": (0, b"\x1a\x45\xdf\xa3"),
    "audio/ogg": (0, b"OggS"),
    "audio/webm": (0, b"\x1a\x45\xdf\xa3"),
    # Safari's MediaRecorder emits MP4/AAC. ``ftyp`` lives at offset 4
    # in every well-formed ISO base-media file.
    "audio/mp4": (4, b"ftyp"),
}


def _bytes_match_mime(data: bytes, mime_type: str) -> bool | None:
    """Sniff ``data``'s leading bytes against the claimed MIME.

    Returns ``True`` when the bytes match a known signature,
    ``False`` when the claim is image / video / audio but the header
    doesn't match webp / webm / ogg (the upload pipeline never
    produces other image/video/audio formats — anything else is
    suspicious), or ``None`` when there's no signature to check
    (``type='file'`` and the like — direct-trust between paired
    households is the safety net there).
    """
    lower = mime_type.lower()
    sig = _BLOB_MAGIC.get(lower)
    if sig is None:
        # No registered signature. For ``image/*`` / ``video/*`` /
        # ``audio/*`` without a match in :data:`_BLOB_MAGIC` — i.e.
        # the sender claims a format we'd never produce on upload —
        # flag as suspicious. Everything else (``application/*``,
        # ``text/*``, the ``file`` passthrough) just trusts the
        # direct-pairing safety net.
        if lower.startswith(("image/", "video/", "audio/")):
            return False
        return None
    offset, pattern = sig
    return data[offset : offset + len(pattern)] == pattern


class FederationInboundService(ProtectionGateMixin):
    """Apply decrypted inbound federation events to local state.

    Registers handlers for the event families backed by a concrete repo:
    DM messages, space posts/comments, space membership, user status.
    Handlers call the injected repos to persist the row and publish a
    local :class:`DomainEvent` so the realtime layer picks it up.

    Guardian blocks (§CP.F2) are enforced on the way in: a DM from someone
    blocked for a local protected account never reaches it — not stored at
    all when it is the only local audience, withheld from it otherwise.
    """

    __slots__ = (
        "_authorship",
        "_bazaar_repo",
        "_bus",
        "_child_protection",
        "_conversation_repo",
        "_dm_mentions",
        "_dm_routing_repo",
        "_dm_scope",
        "_federation_service",
        "_gallery_repo",
        "_gfs_media",
        "_groups",
        "_highlight_audience",
        "_highlight_repo",
        "_media_dir",
        "_media_names",
        "_media_refs",
        "_mentions",
        "_moment_outbound",
        "_moment_reaction_router",
        "_moment_repo",
        "_page_repo",
        "_pending",
        "_pending_parents",
        "_profile_picture_repo",
        "_reaction_arrivals",
        "_realtime",
        "_relay_policy",
        "_report_service",
        "_space_calendar_repo",
        "_space_cover_repo",
        "_space_icon_repo",
        "_space_post_repo",
        "_space_remote_member_repo",
        "_space_repo",
        "_user_repo",
    )

    def __init__(
        self,
        *,
        bus: EventBus,
        conversation_repo: AbstractConversationRepo,
        space_post_repo: AbstractSpacePostRepo,
        space_repo: AbstractSpaceRepo,
        user_repo: AbstractUserRepo,
        highlight_repo: AbstractHighlightRepo | None = None,
        moment_repo: AbstractMomentRepo | None = None,
        moment_outbound: MomentFederationOutbound | None = None,
        profile_picture_repo=None,
        report_service=None,
        dm_routing_repo=None,
        relay_policy: RelayPolicy | None = None,
        media_dir: pathlib.Path | None = None,
        realtime: object | None = None,
        space_remote_member_repo=None,
        gallery_repo: AbstractGalleryRepo | None = None,
        bazaar_repo: AbstractBazaarRepo | None = None,
        pending_seat_buffer: PendingSeatBuffer | None = None,
        pending_parent_buffer: PendingParentBuffer | None = None,
        authorship_federation_repo: AbstractFederationRepo | None = None,
        space_cover_repo: AbstractSpaceCoverRepo | None = None,
        space_icon_repo: AbstractSpaceIconRepo | None = None,
        space_calendar_repo: AbstractSpaceCalendarRepo | None = None,
        page_repo: AbstractPageRepo | None = None,
    ) -> None:
        self._bus = bus
        self._conversation_repo = conversation_repo
        self._space_post_repo = space_post_repo
        self._space_repo = space_repo
        self._user_repo = user_repo
        self._highlight_repo = highlight_repo
        #: Who a highlight of ours reached (``HighlightFederationOutbound``):
        #: a remote view or reaction from anyone else is dropped.
        self._highlight_audience: HighlightAudienceCheck | None = None
        self._moment_repo = moment_repo
        self._moment_outbound = moment_outbound
        #: v_67 — keeps a relayed moment's reaction route (wired by app).
        self._moment_reaction_router: MomentReactionRouter | None = None
        # v_3 DM media: receiver writes the embedded preview here on
        # ``DM_MESSAGE``, then the full bytes from ``DM_MEDIA_BLOB``.
        # ``realtime`` is the WS publisher — we push
        # ``dm.media_ready`` to the conversation's local members when
        # the full bytes land. Both optional so unit-test stacks can
        # omit them.
        self._media_dir = media_dir
        self._realtime = realtime
        self._profile_picture_repo = profile_picture_repo
        self._report_service = report_service
        self._dm_routing_repo = dm_routing_repo
        self._relay_policy = relay_policy
        # #117 — needed to route SPACE_MEMBER_JOINED writes to the
        # right table. Optional so legacy test stacks that don't
        # exercise the cross-household path can omit it.
        self._space_remote_member_repo = space_remote_member_repo
        # Resolve which space a SPACE_MEDIA_BLOB's gallery item / bazaar
        # listing lives in. Optional so unit-test stacks can omit them.
        self._gallery_repo = gallery_repo
        self._bazaar_repo = bazaar_repo
        #: §24.11 authorship — binds the author a post / comment names to
        #: the household that signed it. Built from the roster mirror, so
        #: without one there is nothing to bind against and every space
        #: post / comment write is refused (fail closed, see
        #: :meth:`_space_authorship`).
        self._authorship: SpaceAuthorship | None = (
            SpaceAuthorship(
                space_repo=space_repo,
                remote_member_repo=space_remote_member_repo,
                user_repo=user_repo,
                pending=pending_seat_buffer,
                federation_repo=authorship_federation_repo,
            )
            if space_remote_member_repo is not None
            else None
        )
        #: @-mentions in inbound space posts / comments resolve against
        #: THIS household's view of the space's members (local + remote
        #: seats) on the decrypted content — nothing mention-related is on
        #: the wire.
        self._mentions = SpaceMentionResolver(
            space_repo, user_repo, space_remote_member_repo
        )
        #: DM / group-DM mentions resolve against THIS household's seats of
        #: the conversation, on the decrypted message.
        self._dm_mentions = DmMentionResolver(conversation_repo, user_repo)
        #: §24.11 DM binding — ties the conversation, message and person a
        #: DM payload names to the household that signed it.
        self._dm_scope = DmScope(
            conversation_repo=conversation_repo,
            user_repo=user_repo,
        )
        #: Holds a DM whose sender this household has no user row for yet
        #: (the sender's profile sync trails their first message); released
        #: when that user syncs. ``None`` refuses instead.
        self._pending = pending_seat_buffer
        #: Holds a space comment / edit / delete whose post (or parent
        #: comment) has not landed here yet — it overtook its parent on
        #: another path — and replays it when the parent lands. ``None``
        #: refuses instead.
        self._pending_parents = pending_parent_buffer
        #: v_93 — when each (sending household, space)'s post reactions
        #: arrived (:data:`REACTION_ARRIVALS_PER_MIN`).
        self._reaction_arrivals = RateLimiter()
        self._federation_service = None
        #: Where a member stores the cover / icon a host's
        #: ``SPACE_CONFIG_CHANGED`` ships. Optional so unit-test stacks can
        #: omit them (the image is then simply not stored).
        self._space_cover_repo = space_cover_repo
        self._space_icon_repo = space_icon_repo
        #: Where an approved announce card's linked event must live (v_43):
        #: without it such a card is refused.
        self._space_calendar_repo = space_calendar_repo
        #: SPACE_MEDIA_BLOB scope (v_82): a space page's cover and body
        #: pictures.
        self._page_repo = page_repo
        #: Group-conversation authority (v_37) — a deprovisioned member of a
        #: cross-household group leaves it instead of taking it down.
        self._groups: DmGroupService | None = None
        self._child_protection = None
        #: v_80 — keeps a space post's ``media_refs`` (its pictures in a GFS
        #: media cache) and fetches them; ``None`` ignores the descriptor.
        self._gfs_media: SpaceMediaGfsFetcher | None = None
        #: Received space files take this household's names (sender-bound).
        self._media_names = SpaceMediaNamer()
        #: v_86 — whether a row here already shows a content name
        #: (:meth:`attach_media_references`; ``None``: not checked).
        self._media_refs: AbstractMediaReferenceRepo | None = None

    def attach_moment_reaction_router(self, router: MomentReactionRouter) -> None:
        """v_67: keep the reaction route a relayed ``MOMENT_CREATED`` carries."""
        self._moment_reaction_router = router

    async def _comment_gfs_media(
        self,
        event: FederationEvent,
        space_id: str,
        comment_id: str,
        hashes: Mapping[str, FileHash] | None,
    ) -> SpaceMediaLocalization | None:
        """v_97 — the GFS-cache names of a comment's picture its
        ``media_refs`` describes (``None``: no descriptor, no fetcher)."""
        raw = event.payload.get(MEDIA_REFS_FIELD)
        url = space_media_ref(event.payload.get("media_url"))
        if self._gfs_media is None or raw is None or url is None:
            return None
        loc = await self._gfs_media.localize(
            space_id,
            raw,
            [url],
            item_id=comment_id,
            origin=event.from_instance,
            hashes=hashes,
        )
        return loc if loc.names else None

    async def _localize_space_media(
        self,
        event: FederationEvent,
        space_id: str,
        item_id: str,
        urls: list[str],
        *,
        held: list[str] | None = None,
    ) -> SpaceMediaLocalization:
        """This household's names for item *item_id*'s files, as delivered
        by the envelope's (authenticated) sender: its direct names
        (:class:`SpaceMediaNamer`; *held* — the files the stored row shows
        already, and on a release of our own person's item the files that
        item shows) under the v_80 GFS reader names (empty
        without a fetcher)."""
        hashes = parse_file_hashes(event.payload)
        released = (
            await self._authorship.released_files(event, space_id, item_id)
            if self._authorship is not None
            else []
        )
        return await self._media_names.localize_held(
            space_id,
            event.from_instance,
            urls,
            held=[*(held or ()), *released],
            # v_85 — vouched for by the sender's envelope signature.
            hashes=hashes,
            gfs=(
                None
                if self._gfs_media is None
                else functools.partial(
                    self._gfs_media.localize,
                    space_id,
                    event.payload.get(MEDIA_REFS_FIELD),
                    item_id=item_id,
                    origin=event.from_instance,
                    hashes=hashes,
                )
            ),
        )

    def attach_media_names(self, namer: SpaceMediaNamer) -> None:
        """Wire the shared namer (it knows this household's instance id) —
        here and in this service's authorship binder (release checks)."""
        self._media_names = namer
        if self._authorship is not None:
            self._authorship.attach_media_names(namer)

    def attach_media_references(self, refs: AbstractMediaReferenceRepo) -> None:
        """Wire the media reference index (v_86): a hashed blob naming a
        row id not held here may not fill a content name a held row
        already shows unless its sender is trusted."""
        self._media_refs = refs

    def attach_gfs_media(self, fetcher: SpaceMediaGfsFetcher) -> None:
        """Wire the v_80 GFS media fetcher (``media_refs`` on space posts)."""
        self._gfs_media = fetcher

    def attach_groups(self, groups: DmGroupService) -> None:
        """Wire the group-membership authority (built with the DM stack)."""
        self._groups = groups

    def attach_realtime(self, realtime: object) -> None:
        """Wire the realtime broadcaster after construction.

        :class:`RealtimeService` is constructed downstream of this
        service in :func:`create_app`, so the realtime handle gets
        set after the fact. Used by ``_on_dm_media_blob`` to fan a
        ``dm.media_ready`` WS frame to local participants once the
        full bytes for a cross-household media DM have landed.
        """
        self._realtime = realtime

    def attach_to(self, federation_service) -> None:
        """Register inbound handlers on the federation event registry."""
        from ..domain.federation import FederationEventType as FET

        # Stash so handlers (role-change routing, config pinning) can
        # read own_instance_id without threading it through every call.
        self._federation_service = federation_service
        registry = federation_service._event_registry
        registry.register(FET.DM_MESSAGE, self._on_dm_message)
        registry.register(FET.DM_MEDIA_BLOB, self._on_dm_media_blob)
        registry.register(FET.DM_MESSAGE_DELETED, self._on_dm_deleted)
        registry.register(FET.DM_MESSAGE_REACTION, self._on_dm_reaction)

        registry.register(FET.SPACE_POST_CREATED, self._on_space_post_created)
        registry.register(FET.SPACE_POST_UPDATED, self._on_space_post_updated)
        registry.register(FET.SPACE_POST_DELETED, self._on_space_post_deleted)
        registry.register(FET.SPACE_MEDIA_BLOB, self._on_space_media_blob)
        registry.register(FET.SPACE_POST_REACTION, self._on_space_post_reaction)
        registry.register(FET.SPACE_COMMENT_CREATED, self._on_space_comment_added)
        registry.register(FET.SPACE_COMMENT_UPDATED, self._on_space_comment_updated)
        registry.register(FET.SPACE_COMMENT_DELETED, self._on_space_comment_deleted)

        # v_23: SPACE_MEMBER_JOINED / SPACE_MEMBER_LEFT are owned SOLELY by the
        # authority-verifying gossip handler in PrivateSpaceInviteHandler — it
        # rejects any event whose payload isn't signed by the space seed. There
        # is intentionally NO legacy handler here: an unsigned roster mutation
        # must never be applied (a confirmed peer could otherwise forge/evict a
        # roster entry). Role changes stay host-authoritative below.
        registry.register(
            FET.SPACE_MEMBER_ROLE_CHANGED, self._on_space_member_role_changed
        )
        registry.register(
            FET.SPACE_MEMBER_PROFILE_UPDATED,
            self._on_space_member_profile_updated,
        )
        # §D1b — apply config changes (rename, emoji, feature toggles)
        # from the host to our local stub of a remote space so the
        # card the joiner sees in /spaces stays in sync.
        registry.register(FET.SPACE_CONFIG_CHANGED, self._on_space_config_changed)

        registry.register(FET.USERS_SYNC, self._on_users_sync)
        registry.register(FET.USER_UPDATED, self._on_user_updated)
        registry.register(FET.USER_REMOVED, self._on_user_removed)
        registry.register(FET.USER_STATUS_UPDATED, self._on_user_status_updated)

        registry.register(FET.SPACE_REPORT, self._on_space_report)
        registry.register(FET.SPACE_REPORT_DECIDED, self._on_space_report_decided)
        registry.register(FET.SPACE_REPORT_ANSWERED, self._on_space_report_answered)

        # Highlights — only registered when a highlight repo is wired in. Tests
        # that instantiate :class:`FederationInboundService` for non-
        # highlight coverage don't need to plumb a highlight repo through.
        if self._highlight_repo is not None:
            registry.register(FET.HIGHLIGHT_CREATED, self._on_highlight_created)
            registry.register(
                FET.HIGHLIGHT_FRAME_APPENDED, self._on_highlight_frame_appended
            )
            registry.register(
                FET.HIGHLIGHT_FRAME_DELETED, self._on_highlight_frame_deleted
            )
            registry.register(FET.HIGHLIGHT_DELETED, self._on_highlight_deleted)
            registry.register(
                FET.HIGHLIGHT_FRAME_VIEWED, self._on_highlight_frame_viewed
            )
            registry.register(
                FET.HIGHLIGHT_FRAME_REACTED, self._on_highlight_frame_reacted
            )
            registry.register(
                FET.HIGHLIGHT_FRAME_REACTION_REMOVED,
                self._on_highlight_frame_reaction_removed,
            )

        # Moments — only registered when the moment repo is wired.
        if self._moment_repo is not None:
            registry.register(FET.MOMENT_CREATED, self._on_moment_created)
            registry.register(FET.MOMENT_DELETED, self._on_moment_deleted)
            registry.register(FET.MOMENT_REACTED, self._on_moment_reacted)
            registry.register(
                FET.MOMENT_REACTION_REMOVED,
                self._on_moment_reaction_removed,
            )

    # ── DM handlers ────────────────────────────────────────────────────

    async def _on_dm_message(self, event: FederationEvent) -> None:
        p = event.payload
        conv_id = str(p.get("conversation_id") or "")
        message_id = str(p.get("message_id") or "")
        sender_user_id = str(p.get("sender_user_id") or "")
        content = str(p.get("content") or "")
        msg_type = str(p.get("type") or "text")
        if not conv_id or not message_id or not sender_user_id:
            log.debug("DM_MESSAGE missing required field: %s", p)
            return
        if not is_safe_media_name(message_id):
            # The id names the preview / blob files under media_dir — an
            # absolute or ``../`` id would write outside it. The raw value
            # is not logged (it is attacker-chosen).
            log.warning(
                "DM_MESSAGE from %s: rejecting unsafe message id",
                event.from_instance,
            )
            return
        if msg_type not in MESSAGE_TYPES:
            msg_type = "text"
        if msg_type == "location":
            # Never trust the sender's rounding: re-validate and re-round
            # (4-dp coords, coarse accuracy) before anything is stored,
            # and refuse a malformed pin outright.
            try:
                content = normalise_location_content(content)
            except ValueError as exc:
                log.warning(
                    "DM_MESSAGE %s from %s: malformed location refused: %s",
                    message_id,
                    event.from_instance,
                    exc,
                )
                return
        recipients = tuple(str(r) for r in p.get("recipient_user_ids") or ())
        if not await self._dm_message_in_scope(
            event, conv_id, message_id, sender_user_id, recipients
        ):
            return
        withheld = await self._guardian_withheld(
            conv_id, sender_user_id, recipients, event.from_instance
        )
        if withheld is None:
            # §CP.F2 — fail closed: nothing is stored and no conversation is
            # opened; the media bytes that follow are refused by the same
            # rule (see :meth:`_media_blob_guardian_refused`).
            refuse(
                event,
                "guardian block or DM rule",
                conversation=conv_id,
                message=message_id,
                sender=sender_user_id,
            )
            return
        if await self._personally_blocked_dm(conv_id, sender_user_id, recipients):
            # §Privacy — a 1:1 from someone the local party blocked. The
            # block never leaves this household, so it is enforced here:
            # nothing is stored and no conversation is opened.
            refuse(
                event,
                "personal block",
                conversation=conv_id,
                message=message_id,
                sender=sender_user_id,
            )
            return

        # Cross-household DMs arrive without the conversation ever
        # being created on this instance — the *sender's* household
        # built it locally via :meth:`DmService.create_dm` and we just
        # got the first DM_MESSAGE for it. Auto-create the conversation
        # row + seat the local recipient(s) FIRST so the §12.5
        # gap-detection block below (which writes
        # ``conversation_sender_sequences`` with an FK → ``conversations``)
        # doesn't trip a FOREIGN KEY constraint failure on the receiver
        # the very first time a sender ships a DM. Idempotent —
        # ``conversation_repo`` upserts.
        await self._ensure_remote_dm_conversation(
            conv_id=conv_id,
            sender_instance_id=event.from_instance,
            sender_user_id=sender_user_id,
            sender_display_name=str(p.get("sender_display_name") or ""),
            recipient_user_ids=recipients,
            occurred_at=p.get("occurred_at"),
        )

        # §12.5 gap detection — when the sender stamps a monotonic
        # ``sender_seq`` on the envelope, compare against our last-seen
        # value and persist one ``conversation_message_gaps`` row per
        # missing sequence. Skipped when the routing repo isn't wired
        # or the payload doesn't carry a seq (backwards-compat path).
        sender_seq = p.get("sender_seq")
        if self._dm_routing_repo is not None and sender_seq is not None:
            try:
                incoming = int(sender_seq)
            except TypeError, ValueError:
                incoming = 0
            if incoming > 0:
                last = await self._dm_routing_repo.peek_sender_seq(
                    conversation_id=conv_id,
                    sender_user_id=sender_user_id,
                )
                if last == 0:
                    # First message ever from this sender on this conv.
                    # We have no baseline — claiming "everything below
                    # ``incoming`` is missing" is meaningless. Seed the
                    # watermark to ``incoming`` and sweep any open-gap
                    # rows that the pre-fix detector inserted while the
                    # watermark stayed pinned at 0 (those rows are
                    # bogus by construction — you can't legitimately
                    # track missing seqs before you've received
                    # anything).
                    await self._dm_routing_repo.clear_all_gaps_for_sender(
                        conversation_id=conv_id,
                        sender_user_id=sender_user_id,
                    )
                    await self._dm_routing_repo.record_received_seq(
                        conversation_id=conv_id,
                        sender_user_id=sender_user_id,
                        seq=incoming,
                    )
                elif incoming > last + 1:
                    missing = list(range(last + 1, incoming))
                    log.warning(
                        "DM gap detected conv=%s sender=%s missing=%d..%d",
                        conv_id,
                        sender_user_id,
                        missing[0],
                        missing[-1],
                    )
                    await self._dm_routing_repo.insert_gaps(
                        conversation_id=conv_id,
                        sender_user_id=sender_user_id,
                        expected_seqs=missing,
                    )
                    await self._dm_routing_repo.record_received_seq(
                        conversation_id=conv_id,
                        sender_user_id=sender_user_id,
                        seq=incoming,
                    )
                elif incoming <= last:
                    # Out-of-order delivery resolving a previously-
                    # recorded gap; clear it so the UI banner disappears.
                    await self._dm_routing_repo.resolve_gap(
                        conversation_id=conv_id,
                        sender_user_id=sender_user_id,
                        expected_seq=incoming,
                    )
                else:
                    # Normal forward case (incoming == last + 1). Just
                    # advance the high-watermark.
                    await self._dm_routing_repo.record_received_seq(
                        conversation_id=conv_id,
                        sender_user_id=sender_user_id,
                        seq=incoming,
                    )

        # ── v_3: cross-household media preview ───────────────────────
        # When the sender embedded a ``preview_bytes_b64`` we save it
        # to local media storage now so the bubble can render
        # immediately. ``media_sync_status='pending'`` tells the SPA
        # to keep the bubble's brightness-pulse overlay until the
        # follow-up ``DM_MEDIA_BLOB`` arrives and we swap to the
        # full-quality bytes. Senders at v_2 don't carry these
        # fields; ``media_url`` from the payload (if any) goes
        # through unchanged.
        media_url, media_sync_status = await self._receive_media_preview(
            payload=p,
            message_id=message_id,
            msg_type=msg_type,
            from_instance=event.from_instance,
        )

        msg = ConversationMessage(
            id=message_id,
            conversation_id=conv_id,
            sender_user_id=sender_user_id,
            content=content,
            created_at=parse_iso8601_lenient(p.get("occurred_at")),
            type=msg_type,
            media_url=media_url,
            file_name=p.get("file_name"),
            mime_type=p.get("mime_type"),
            file_size_bytes=(
                int(p["file_size_bytes"])
                if isinstance(p.get("file_size_bytes"), (int, str))
                and str(p.get("file_size_bytes")).lstrip("-").isdigit()
                else None
            ),
            media_blob_id=p.get("media_blob_id"),
            media_sync_status=media_sync_status,
        )
        # ``save_message_returning_created`` is race-safe: when the
        # same envelope arrives via two transports (perfect-negotiation
        # WebRTC + HTTPS-inbox failover) only the first call returns
        # ``created=True``. The previous peek-then-save pattern raced
        # — both transports could see ``existing=None`` before either
        # wrote — and the user got two bell rows + two pushes for one
        # message.
        # An edit re-fan: keep the content it replaces, so only the people
        # the edit newly @-mentions are notified (never the ones before).
        prior = (
            await self._conversation_repo.get_message(message_id)
            if p.get("edited_at") is not None and msg_type in MENTIONABLE_TYPES
            else None
        )
        _, created = await self._conversation_repo.save_message_returning_created(msg)
        # Who hears about it here: the conversation's own local members —
        # never whoever the sender listed in ``recipient_user_ids`` (a
        # sender could name any local user). A 1:1 the local member hid
        # still reaches them (as before); a group member who left doesn't.
        local_recipients = tuple(
            uid for uid in await self._local_member_ids(conv_id) if uid not in withheld
        )

        if not created:
            # Two cases land here:
            #   (a) sender re-fanned the envelope with updated ``content``
            #       — a voice-note transcript or an explicit edit, signalled
            #       by ``edited_at`` in the payload.
            #   (b) the same envelope arrived a second time via a different
            #       transport (perfect-negotiation WebRTC + HTTPS-inbox
            #       failover) with no real edit.
            # Only (a) is worth firing ``DmMessageUpdated`` for. (b) is a
            # silent no-op — the row is already in the DB and the SPA has
            # already painted the bubble from the first delivery; emitting
            # a redundant ``dm.message_updated`` frame would falsely trip
            # any future "(edited)" indicator the SPA picks up.
            edited_at_iso = p.get("edited_at")
            if edited_at_iso is None:
                return
            await self._bus.publish(
                DmMessageUpdated(
                    conversation_id=conv_id,
                    message_id=message_id,
                    sender_user_id=sender_user_id,
                    recipient_user_ids=local_recipients,
                    content=content,
                    edited_at=parse_iso8601_lenient(edited_at_iso),
                    new_mentions=(
                        await self._dm_mentions.added(conv_id, prior.content, content)
                        if prior is not None
                        else ()
                    ),
                    sender_display_name=str(p.get("sender_display_name") or "") or None,
                )
            )
            return

        await self._bus.publish(
            DmMessageCreated(
                conversation_id=conv_id,
                message_id=message_id,
                sender_user_id=sender_user_id,
                sender_display_name=str(p.get("sender_display_name") or sender_user_id),
                recipient_user_ids=local_recipients,
                content=content,
                message_type=msg_type,
                media_url=media_url,
                reply_to_id=p.get("reply_to_id"),
                occurred_at=msg.created_at,
                mentions=(
                    await self._dm_mentions.resolve(conv_id, content)
                    if msg_type in MENTIONABLE_TYPES
                    else ()
                ),
            )
        )

    async def _ensure_remote_dm_conversation(
        self,
        *,
        conv_id: str,
        sender_instance_id: str,
        sender_user_id: str,
        sender_display_name: str,
        recipient_user_ids: tuple,
        occurred_at: object,
    ) -> None:
        """Ensure the local conversation row + the recipient's local
        membership exist for an inbound cross-household DM.

        The sender's household creates the conversation locally on
        send; the receiver's household has no row until the first
        DM_MESSAGE arrives. Without this ensure-step the recipient
        sees nothing in ``GET /api/conversations`` and
        ``GET /api/conversations/{id}/messages`` returns 403
        ("not a member").

        Runs only for a conversation that is not here yet: the seats of an
        existing conversation are never rewritten by an inbound message
        (:meth:`_dm_message_in_scope` already required the sender to hold
        one). Idempotent: ``add_member`` / ``add_remote_member`` upsert on
        the natural keys.
        """
        if await self._conversation_repo.get(conv_id) is not None:
            return
        now_iso = (
            occurred_at
            if isinstance(occurred_at, str) and occurred_at
            else datetime.now(UTC).isoformat()
        )
        try:
            await self._conversation_repo.create(
                Conversation(
                    id=conv_id,
                    type=ConversationType.DM,
                    created_at=parse_iso8601_lenient(now_iso),
                ),
            )
        except Exception as exc:  # pragma: no cover - defensive
            log.debug(
                "_ensure_remote_dm_conversation: create skipped (%s)",
                exc,
                exc_info=True,
            )

        joined_at = datetime.now(UTC).isoformat()

        # Seat each local recipient as a ConversationMember so
        # list_for_user(username) finds the conv.
        get_by_user_id = getattr(self._user_repo, "get_by_user_id", None)
        for rid in recipient_user_ids:
            if get_by_user_id is None:
                break
            local = await get_by_user_id(str(rid))
            if local is None:
                continue
            try:
                await self._conversation_repo.add_member(
                    ConversationMember(
                        conversation_id=conv_id,
                        username=local.username,
                        joined_at=joined_at,
                    ),
                )
            except Exception as exc:  # pragma: no cover - defensive
                log.debug(
                    "_ensure_remote_dm_conversation: add_member %s skipped (%s)",
                    local.username,
                    exc,
                    exc_info=True,
                )

        # Seat the sender as a remote member so the conversation
        # roster reflects who the recipient is talking to.
        get_remote = getattr(self._user_repo, "get_remote", None)
        if get_remote is not None:
            remote = await get_remote(sender_user_id)
            if remote is not None:
                try:
                    await self._conversation_repo.add_remote_member(
                        RemoteConversationMember(
                            conversation_id=conv_id,
                            instance_id=sender_instance_id,
                            remote_username=remote.remote_username,
                            joined_at=joined_at,
                        ),
                    )
                except Exception as exc:  # pragma: no cover - defensive
                    log.debug(
                        "_ensure_remote_dm_conversation: add_remote_member "
                        "%s/%s skipped (%s)",
                        sender_instance_id,
                        remote.remote_username,
                        exc,
                        exc_info=True,
                    )

    async def _dm_message_in_scope(
        self,
        event: FederationEvent,
        conv_id: str,
        message_id: str,
        sender_user_id: str,
        recipients: tuple,
    ) -> bool:
        """Whether ``from_instance`` may write this ``DM_MESSAGE``.

        * the sender is a user of the sending household (never a local
          member, never a third household's user);
        * an existing message id is only ever re-sent (edit, transcript) by
          its own sender, in its own conversation;
        * an existing conversation takes messages only from a sender seated
          in it;
        * a conversation not here yet is opened only for a local recipient,
          and never for a group: a group's seats come only from its
          authority's ``DM_GROUP_ROSTER``, whose arrival also pulls the
          backlog — so a message that overtook the roster is caught up then.

        A group member on a household we never paired with has no user row
        here, only the seat the roster wrote (``seat_of``); that seat is what
        binds them to the signing household.
        """
        scope = self._dm_scope
        reason: str | None = None
        conv = await self._conversation_repo.get(conv_id)
        if conv is not None and not conv.federates_as_dm:
            # A system chat (household / space) never takes DM events: the
            # household chat is never federated, a space chat has its own —
            # and neither does a listing thread (``BAZAAR_THREAD_MESSAGE``).
            refuse(
                event,
                "system conversation",
                conversation=conv_id,
                message=message_id,
                sender=sender_user_id,
            )
            return False
        seat = (
            await scope.seat_of(event, conv_id, sender_user_id)
            if conv is not None
            else None
        )
        # Not a refusal yet: the sender's user row can trail their first
        # DM. Hold it until that user syncs (bounded; see
        # :meth:`_release_held_dms`), refuse only when it can't be held.
        if (
            seat is None
            and await self._user_repo.get_instance_for_user(sender_user_id) is None
            and self._pending is not None
            and self._pending.hold(
                event, space_id=_DM_HOLD_SCOPE, user_id=sender_user_id
            )
        ):
            log.info(
                "DM_MESSAGE from %s: sender %s not synced yet — holding",
                event.from_instance,
                sender_user_id,
            )
            return False
        existing = await self._conversation_repo.get_message(message_id)
        if existing is not None and await self._in_system_chat(
            existing.conversation_id
        ):
            refuse(
                event,
                "system conversation",
                conversation=conv_id,
                message=message_id,
                sender=sender_user_id,
            )
            return False
        if seat is None and not await scope.sent_from(event, sender_user_id):
            reason = "sender is not a user of the sending household"
        elif existing is not None and (
            existing.conversation_id != conv_id
            or existing.sender_user_id != sender_user_id
        ):
            reason = "message id belongs to another message"
        elif conv is not None:
            if seat is None and not await self._heal_legacy_seat(
                event, conv, sender_user_id
            ):
                reason = "sender is not seated in the conversation"
        elif is_owner_bound(conv_id):
            reason = "group conversation not seated here (no roster yet)"
        elif is_listing_thread_id(conv_id):
            # Only ``BAZAAR_THREAD_MESSAGE`` opens a listing thread: a DM
            # must never squat on a thread's derived id.
            reason = "listing-thread id is not a DM"
        elif not await self._has_local_recipient(recipients):
            reason = "no local recipient for a new conversation"
        if reason is None:
            return True
        refuse(
            event,
            reason,
            conversation=conv_id,
            message=message_id,
            sender=sender_user_id,
        )
        return False

    async def _in_system_chat(self, conversation_id: str) -> bool:
        """``conversation_id`` takes no DM events here: a system chat
        (household / space) or a listing thread."""
        conv = await self._conversation_repo.get(conversation_id)
        return conv is not None and not conv.federates_as_dm

    async def _heal_legacy_seat(
        self,
        event: FederationEvent,
        conv: Conversation,
        sender_user_id: str,
    ) -> bool:
        """Seat the sender in an older 1:1 whose remote seat was never written.

        Only for a 1:1 with exactly one local member, no remote seat at all,
        and earlier messages from this very sender — proof they were the other
        party. The sender is already bound to ``from_instance`` by the caller.
        Anything else (a group, a thread with another remote party, a 1:1 the
        sender never wrote in) stays refused.
        """
        if conv.type is not ConversationType.DM:
            return False
        if await self._conversation_repo.list_remote_members(conv.id):
            return False
        if len(await self._conversation_repo.list_members(conv.id)) != 1:
            return False
        if conv.id not in await self._conversation_repo.list_conversations_with_sender(
            sender_user_id
        ):
            return False
        remote = await self._user_repo.get_remote(sender_user_id)
        if remote is None:
            return False
        await self._conversation_repo.add_remote_member(
            RemoteConversationMember(
                conversation_id=conv.id,
                instance_id=event.from_instance,
                remote_username=remote.remote_username,
                joined_at=datetime.now(UTC).isoformat(),
            ),
        )
        log.info(
            "DM: restored %s's seat in older conversation %s",
            sender_user_id,
            conv.id,
        )
        return True

    async def _local_member_ids(self, conv_id: str) -> tuple[str, ...]:
        """``user_id`` of the local members of ``conv_id``.

        A group's members who left are not; a 1:1's hidden member still is.
        """
        conv = await self._conversation_repo.get(conv_id)
        group = conv is not None and conv.type is ConversationType.GROUP_DM
        ids: list[str] = []
        for m in await self._conversation_repo.list_members(conv_id):
            if group and m.deleted_at is not None:
                continue
            user = await self._user_repo.get(m.username)
            if user is not None:
                ids.append(user.user_id)
        return tuple(ids)

    async def _personally_blocked_dm(
        self,
        conv_id: str,
        sender_user_id: str,
        recipients: tuple[str, ...],
    ) -> bool:
        """§Privacy: whether an inbound message is a 1:1 to someone here who
        blocked its sender — a 1:1 already here, or a first message whose
        conversation isn't (a 1:1 by construction; a group's first message
        always follows its roster). Groups ignore personal blocks, as on a
        local send."""
        conv = await self._conversation_repo.get(conv_id)
        if conv is not None:
            if conv.type is not ConversationType.DM:
                return False
            parties: tuple[str, ...] = await self._local_member_ids(conv_id)
        else:
            parties = tuple(str(r) for r in recipients)
        for uid in parties:
            if uid != sender_user_id and await self._user_repo.is_blocked(
                uid, sender_user_id
            ):
                return True
        return False

    async def _guardian_withheld(
        self,
        conv_id: str,
        sender_user_id: str,
        recipients: tuple,
        from_instance: str | None = None,
    ) -> frozenset[str] | None:
        """§CP.F2 / §CP.F3: the local members an inbound DM must not reach.

        ``None`` refuses the message outright — a 1:1 (or a conversation
        not here yet) whose local party a guardian block separates from the
        sender, or a group where every local member is. Otherwise the ids to
        leave out of the local fan-out (empty when nobody is blocked).

        With *from_instance* the DM rule holds on the way in too (owner
        2026-12-01, as for calendar invites): a protected account takes no
        message from a household it may not message. A system chat is
        exempt, as on the way out.
        """
        blocked = await self._guardian_block_counterparts(sender_user_id)
        conv = await self._conversation_repo.get(conv_id)
        dm_rule = (
            from_instance is not None
            and (conv is None or not conv.is_system)
            # One of our own people (a group authority's echo): the DM rule
            # is about other households.
            and await self._user_repo.get_by_user_id(sender_user_id) is None
        )
        if not blocked and not dm_rule:
            return frozenset()
        if conv is not None:
            audience = set(await self._local_member_ids(conv_id))
        else:
            audience = set()
            for rid in recipients:
                local = await self._user_repo.get_by_user_id(str(rid))
                if local is not None:
                    audience.add(local.user_id)
        withheld = audience & blocked
        if dm_rule:
            # Keyed on the sender's own household — a group's authority
            # relays other households' members — and on the household that
            # sent it when the sender isn't known here yet.
            home = (
                await self._user_repo.get_instance_for_user(sender_user_id)
                or from_instance
            )
            for uid in audience - withheld:
                if await self._is_protected(uid) and not (
                    await self._may_message_household(uid, str(home))
                ):
                    withheld.add(uid)
        if not withheld:
            return frozenset()
        if conv is None or conv.type is not ConversationType.GROUP_DM:
            return None
        if withheld == audience:
            return None
        return frozenset(withheld)

    async def _media_blob_guardian_refused(
        self, event: FederationEvent, conv_id: str
    ) -> bool:
        """§CP.F2 for bytes whose message isn't here (never stored, or not
        arrived yet) — decided from what is stored, so it holds across a
        restart. The sender is one of ``from_instance``'s users:

        * the conversation is here → refused when any of its seats on
          ``from_instance`` would have its message refused — by a guardian
          block, or a 1:1 personal block (fail closed);
        * it isn't → refused when a protected account here has a guardian
          block on someone homed on ``from_instance``.
        """
        conv = await self._conversation_repo.get(conv_id) if conv_id else None
        if conv is None:
            return await self._guardian_blocks_household(None, event.from_instance)
        for seat in await self._conversation_repo.list_remote_members(conv_id):
            if seat.instance_id != event.from_instance:
                continue
            seat_uid = seat.user_id
            if seat_uid is None:
                remote = await self._user_repo.get_remote_by_member(
                    seat.instance_id, seat.remote_username
                )
                seat_uid = remote.user_id if remote is not None else None
            if seat_uid and (
                await self._guardian_withheld(
                    conv_id, seat_uid, (), event.from_instance
                )
                is None
                # §Privacy: a 1:1 whose local party blocked the seat.
                or await self._personally_blocked_dm(conv_id, seat_uid, ())
            ):
                return True
        return False

    async def _has_local_recipient(self, recipients: tuple) -> bool:
        for rid in recipients:
            if await self._user_repo.get_by_user_id(str(rid)) is not None:
                return True
        return False

    # ── DM media ─────────────────────────────────────────────────────

    async def _receive_media_preview(
        self,
        *,
        payload: dict,
        message_id: str,
        msg_type: str,
        from_instance: str,
    ) -> tuple[str | None, str | None]:
        """Persist any embedded preview + return the local ``media_url``.

        Returns ``(media_url, media_sync_status)``:

        * For a v_3 media message with ``preview_bytes_b64``: write
          the preview WebP to ``media_dir`` and point ``media_url``
          at the local API path; ``media_sync_status='pending'``
          flags the bubble for the brightness-pulse overlay until
          the matching ``DM_MEDIA_BLOB`` lands.
        * For a v_3 media message *without* a preview (video / file
          today): no local bytes yet, ``media_url`` is ``None`` and
          the SPA renders a placeholder glyph; ``media_sync_status='pending'`` keeps the row in
          the "waiting on blob" state.
        * For a text / transcript / location message, or a media
          message from a sub-v_3 sender (which fell back to text via
          the compat shim): no media to persist; the payload's
          ``media_url`` is kept only in the local upload shape
          (:func:`local_media_ref`) — anything else is ``None`` plus a
          WARNING, since the SPA puts it in an ``href``.
        """
        is_media = msg_type in ("image", "video", "file")
        if not is_media or payload.get("media_blob_id") is None:
            # A non-media message, or media without a blob to sync —
            # nothing for the receiver to build locally. The peer's
            # ``media_url`` lands in an ``href`` / ``src`` on the SPA,
            # so only the local upload shape (``api/media/<name>``)
            # survives; a ``javascript:`` or remote URL is dropped.
            raw = payload.get("media_url")
            media_url_in = local_media_ref(raw)
            if raw is not None and media_url_in is None:
                log.warning(
                    "DM_MESSAGE %s: dropped non-local media_url from peer",
                    message_id,
                )
            return media_url_in, None
        # Reordering guard: ``DM_MEDIA_BLOB`` may have arrived
        # *before* this ``DM_MESSAGE`` (federation transport doesn't
        # guarantee ordering across event types). If the sending
        # household's own blob already assembled the full file
        # (:func:`dm_media_name` binds ``from_instance`` — the household
        # this message came from — so no other household's bytes, and no
        # space blob, can sit under that name), adopt it directly — no
        # preview needed, no pending state.
        # The blob handler's own ``update_media_sync_status`` call
        # no-op'd at the time (row didn't exist yet); the row we're
        # about to create here will pick up the correct URL on its
        # first save.
        if self._media_dir is not None:
            mime_in = str(payload.get("mime_type") or "")
            # Every file name below is built from the peer's message id:
            # resolve each through ``media_file_path`` so nothing outside
            # media_dir is ever read, written or removed (the caller
            # already refused an unsafe id; this is defence in depth).
            full_path = media_file_path(
                self._media_dir,
                dm_media_name(from_instance, message_id, _mime_to_ext(mime_in)),
            )
            preview_path = media_file_path(
                self._media_dir, f"{message_id}.preview.webp"
            )
            if full_path is None or preview_path is None:
                log.warning("DM_MESSAGE: unsafe message id — media not stored")
                return None, None
            if await aiofiles.os.path.isfile(full_path):
                # Drop any stale preview from a previous attempt.
                try:
                    await aiofiles.os.remove(preview_path)
                except FileNotFoundError:
                    pass
                except OSError:  # pragma: no cover
                    pass
                return f"api/media/{full_path.name}", None
        preview_b64 = payload.get("preview_bytes_b64")
        if not preview_b64 or self._media_dir is None:
            # Cross-household media without an embedded preview, or
            # the receiver was launched without a media root (test
            # stack). The SPA renders the type-glyph placeholder
            # until the full blob lands.
            return None, "pending"
        try:
            preview_bytes = base64.b64decode(preview_b64)
        except Exception as exc:  # pragma: no cover
            log.warning(
                "DM_MESSAGE: malformed preview_bytes_b64 for %s: %s",
                message_id,
                exc,
                exc_info=True,
            )
            return None, "pending"
        # Preview file is short-lived — it'll be overwritten when
        # ``DM_MEDIA_BLOB`` arrives. Naming it after the message_id
        # keeps the replace operation atomic on the receiver: the
        # full bytes land at the same filename and the SPA's
        # ``media_url`` doesn't have to change at all.
        dest = media_file_path(self._media_dir, f"{message_id}.preview.webp")
        if dest is None:
            log.warning("DM_MESSAGE: unsafe message id — preview not stored")
            return None, None
        try:
            await aiofiles.os.makedirs(self._media_dir, exist_ok=True)
            async with aiofiles.open(dest, "wb") as f:
                await f.write(preview_bytes)
        except OSError as exc:  # pragma: no cover
            log.warning(
                "DM_MESSAGE: failed to write preview for %s: %s",
                message_id,
                exc,
            )
            return None, "pending"
        return f"api/media/{dest.name}", "pending"

    @staticmethod
    def _media_chunk_bytes(event: FederationEvent) -> bytes | None:
        """Return the decoded chunk bytes for a media blob event.

        Prefers :attr:`FederationEvent.media_bytes` — the
        already-decrypted payload of a binary ``fed-media-v1`` frame
        (which the §24.11 pipeline + ``chunk_sha256`` binding have
        authenticated). Falls back to the base64 ``bytes_b64`` /
        ``bytes_base64`` field of the JSON path. Returns ``None`` when
        neither is present or the base64 is malformed.
        """
        if event.media_bytes is not None:
            return event.media_bytes
        payload = event.payload if isinstance(event.payload, dict) else {}
        b64 = payload.get("bytes_b64") or payload.get("bytes_base64")
        if not isinstance(b64, str):
            return None
        try:
            return base64.b64decode(b64)
        except binascii.Error, ValueError:
            return None

    async def _on_dm_media_blob(self, event: FederationEvent) -> None:
        """Land the full bytes for a previously-arrived ``DM_MESSAGE``.

        Decodes the bytes from one chunk of the blob, writes them
        under ``media_dir`` as a part file keyed by ``chunk_index``,
        and — once every chunk has landed, in whatever order (or for
        legacy single-payload sends) — concatenates the parts into the
        final file, swaps the message row's ``media_url`` to point
        at it, clears ``media_sync_status``, and pushes a
        ``dm.media_ready`` WS frame so the SPA can swap the
        bubble's preview ``<img src>`` for the full media.

        Backwards compat: payloads from older builds (and small
        files from current builds) carry no ``chunk_count``; we
        treat that as a single-chunk transfer. Chunks may arrive
        out of order; each is written as a part under
        ``.partial/<key>/`` (key bound to the sender and chunk count),
        so a re-send of the same attempt overwrites its part and the
        assembly reads them in order.
        """
        p = event.payload
        blob_id = str(p.get("media_blob_id") or "")
        message_id = str(p.get("message_id") or "")
        # Chunk bytes arrive either as the decrypted binary-frame payload
        # (``fed-media-v1``) or as a base64 ``bytes_b64`` field (JSON
        # path). ``_media_chunk_bytes`` prefers the former.
        raw = self._media_chunk_bytes(event)
        if raw is None or not blob_id or not message_id:
            log.debug("DM_MEDIA_BLOB missing required field: %s", p)
            return
        if self._media_dir is None:
            log.warning(
                "DM_MEDIA_BLOB: media_dir not wired; dropping blob %s",
                blob_id,
            )
            return
        # Chunk metadata. Default to a single-chunk transfer for
        # backwards compat with senders that don't emit these
        # fields yet.
        try:
            chunk_index = int(p.get("chunk_index", 0))
            chunk_count = int(p.get("chunk_count", 1))
        except TypeError, ValueError:
            chunk_index = 0
            chunk_count = 1
        if parse_chunk_meta(chunk_index, chunk_count) is None:
            log.warning(
                "DM_MEDIA_BLOB from %s: bad chunk metadata for %s — dropping",
                event.from_instance,
                message_id,
            )
            return
        if not is_safe_media_name(message_id):
            log.warning(
                "DM_MEDIA_BLOB: rejecting message id %r from %s (unsafe name)",
                message_id,
                event.from_instance,
            )
            return
        if not await self._dm_media_in_scope(event, message_id, blob_id):
            return
        # A message already here decides its own type: the cap and the
        # extension come from the row, never from the blob's claim.
        known = await self._conversation_repo.get_message(message_id)
        mime_type = str(
            (known.mime_type if known is not None else None)
            or p.get("mime_type")
            or "application/octet-stream"
        )
        await self._assemble_dm_chunk(
            raw=raw,
            message_id=message_id,
            blob_id=blob_id,
            chunk_index=chunk_index,
            chunk_count=chunk_count,
            mime_type=mime_type,
            conversation_id=str(p.get("conversation_id") or ""),
            from_instance=event.from_instance,
            total_size=_declared_size(p, raw, chunk_count),
        )

    async def _dm_media_in_scope(
        self,
        event: FederationEvent,
        message_id: str,
        blob_id: str,
    ) -> bool:
        """Whether ``from_instance`` may ship the bytes for ``message_id``.

        When the message is already here, only its sender's household may:
        the blob id must be the one the message announced, and the
        sender's home instance must be ``from_instance`` — which also
        rules out a local member's message (home = this instance). A
        message not seen yet (the blob overtook its ``DM_MESSAGE``) is
        accepted: the file lands under :func:`dm_media_name` of *this*
        household, write-once, and ``_receive_media_preview`` adopts it
        only if the message comes from the same household.
        """
        msg = await self._conversation_repo.get_message(message_id)
        named = str((event.payload or {}).get("conversation_id") or "")
        if await self._in_system_chat(
            msg.conversation_id if msg is not None else named
        ):
            refuse(event, "system conversation", message=message_id)
            return False
        if msg is None:
            conv_id = named
            if await self._media_blob_guardian_refused(event, conv_id):
                refuse(event, "guardian block or DM rule", message=message_id)
                return False
            return True
        reason: str | None = None
        if msg.media_blob_id != blob_id:
            reason = "blob id does not match the message"
        elif await self._user_repo.get_instance_for_user(msg.sender_user_id) != (
            event.from_instance
        ):
            reason = "message was not sent from this household"
        if reason is None:
            return True
        log.warning(
            "DM_MEDIA_BLOB from %s: %s (message=%s) — refusing",
            event.from_instance,
            reason,
            message_id,
        )
        return False

    async def _assemble_dm_chunk(
        self,
        *,
        raw: bytes,
        message_id: str,
        blob_id: str,
        chunk_index: int,
        chunk_count: int,
        mime_type: str,
        conversation_id: str,
        from_instance: str,
        total_size: int,
    ) -> None:
        """Write one DM media chunk to disk; assemble once all have landed.

        Source-agnostic core shared by the JSON ``DM_MEDIA_BLOB`` handler
        and the binary ``fed-media-v1`` path — ``raw`` is the already-
        decoded chunk bytes (base64-decoded or AEAD-decrypted upstream).
        Whichever chunk completes the set (chunks land in any order)
        concatenates the parts, swaps the message row's ``media_url``, and
        pushes the ``dm.media_ready`` WS frame.
        ``self._media_dir`` is guaranteed non-None by the caller.

        The file is named :func:`dm_media_name` — bound to
        ``from_instance`` and the message — so it only ever holds bytes
        this household's own chunks assembled: a space blob never writes
        a ``dm-`` name, and another household's chunks assemble under
        another name. That is what makes adopting an existing file safe.

        Write-once: the final file is moved into place with
        :func:`publish_once`, so an existing file is never replaced — a
        re-delivery re-adopts the file already there, but only while the
        row still awaits it (a conditional update), so ``dm.media_ready``
        is pushed once.
        """
        assert self._media_dir is not None
        if not _size_declared(total_size, chunk_count, "DM_MEDIA_BLOB", message_id):
            return
        if not _size_allowed(
            total_size=total_size,
            chunk_len=len(raw),
            chunk_count=chunk_count,
            max_bytes=dm_media_max_bytes(mime_type),
            what="DM_MEDIA_BLOB",
            name=message_id,
            from_instance=from_instance,
        ):
            return
        ext = _mime_to_ext(mime_type)
        dest = self._media_dir / dm_media_name(from_instance, message_id, ext)
        # Parts (and every temp file) live in a folder of this transfer's
        # own, bound to the sending household and the chunk count (a retry
        # chunked for another tier never mixes with an earlier attempt's
        # parts); the media sweep removes a folder a crash leaves behind.
        part_dir = (
            self._media_dir
            / ".partial"
            / partial_key(from_instance, f"dm:{message_id}", chunk_count=chunk_count)
        )
        try:
            await aiofiles.os.makedirs(self._media_dir, exist_ok=True)
            if await aiofiles.os.path.exists(dest):
                # Already landed (a re-delivery, or a chunk after the set
                # completed). Don't rewrite; drop any parts a crash left
                # behind, and let the row adopt the file if it hasn't —
                # the conditional update below pushes at most once.
                await drop_parts(part_dir)
                await note_existing(
                    dest,
                    incoming_size=total_size,
                    what="DM_MEDIA_BLOB",
                    from_instance=from_instance,
                )
            # The sender pipelines a file's chunks, so the ``final`` one
            # may land before the others: whichever chunk completes the
            # set assembles the file. ``None`` — a chunk is still on its
            # way (or the bytes didn't add up); ``False`` — another
            # delivery published the file first and adopts it.
            elif not await store_chunk(
                part_dir,
                chunk_index=chunk_index,
                chunk_count=chunk_count,
                data=raw,
                target=dest,
                expected_size=total_size,
            ):
                return
        except OSError as exc:  # pragma: no cover
            log.warning(
                "DM_MEDIA_BLOB: write failed for %s: %s",
                message_id,
                exc,
            )
            return
        # MIME-byte sniff. Direct-trust between paired households
        # is the primary safety net, but if a sender's instance is
        # ever compromised + lies about the payload type, we want
        # the recipient bubble to surface "this didn't match what
        # was claimed" rather than silently render whatever
        # extension the file ended up with. We still store the
        # file (the user may want to inspect it manually); the
        # status flips to ``failed`` so the SPA shows the warning
        # footnote.
        sniff_result: bool | None = None
        try:
            async with aiofiles.open(dest, "rb") as f:
                head = await f.read(16)
            sniff_result = _bytes_match_mime(head, mime_type)
        except OSError:  # pragma: no cover
            sniff_result = None
        # Drop the preview file if it's there — keeping it around
        # wastes disk space (small) but more importantly an unused
        # ``.preview.webp`` is a vector for stale-state bugs.
        preview = self._media_dir / f"{message_id}.preview.webp"
        try:
            await aiofiles.os.remove(preview)
        except FileNotFoundError:
            pass
        except OSError:  # pragma: no cover
            pass
        new_url = f"api/media/{dest.name}"
        final_status: str | None = None
        if sniff_result is False:
            log.warning(
                "DM_MEDIA_BLOB: bytes for %s don't match claimed "
                "mime_type=%s — flagging as failed",
                message_id,
                mime_type,
            )
            final_status = "failed"
        # Conditional: only a row still awaiting this file changes, and
        # only the delivery that changed it pushes ``dm.media_ready`` — a
        # duplicate (or a second delivery racing the first) stays quiet.
        # The scope check may have run before the row existed; the adopt
        # re-binds the row to this blob and this household atomically, so
        # a row that landed meanwhile never takes another household's file.
        if not await self._conversation_repo.adopt_media_file(
            message_id=message_id,
            status=final_status,
            media_url=new_url,
            media_blob_id=blob_id,
            from_instance=from_instance,
        ):
            return
        # Push the WS frame so the SPA swaps the bubble's preview for
        # the full media without waiting for a refetch. The realtime
        # layer is responsible for fanning to the conversation's
        # local members. Best-effort — if the realtime service isn't
        # wired (test stack), the SPA picks up the new ``media_url``
        # on next ``GET /messages``.
        if self._realtime is not None:
            broadcaster = getattr(self._realtime, "broadcast_dm_media_ready", None)
            if broadcaster is not None:
                # §CP.F2: never to a protected member who blocked the sender.
                stored = await self._conversation_repo.get_message(message_id)
                withheld = (
                    await self._guardian_block_counterparts(stored.sender_user_id)
                    if stored is not None
                    else frozenset()
                )
                extra = {"exclude_user_ids": withheld} if withheld else {}
                try:
                    await broadcaster(
                        message_id=message_id,
                        conversation_id=conversation_id,
                        media_url=new_url,
                        **extra,
                    )
                except Exception as exc:  # pragma: no cover
                    log.debug(
                        "DM_MEDIA_BLOB: realtime broadcast failed: %s",
                        exc,
                        exc_info=True,
                    )

    async def _on_dm_deleted(self, event: FederationEvent) -> None:
        """Soft-delete a message — only its own sender's household may."""
        message_id = str(event.payload.get("message_id") or "")
        conv_id = str(event.payload.get("conversation_id") or "")
        if not message_id:
            return
        msg = await self._conversation_repo.get_message(message_id)
        if msg is None:
            return
        reason: str | None = None
        if await self._in_system_chat(msg.conversation_id):
            reason = "system conversation"
        elif not await self._dm_scope.authored_by_sender(
            event, msg.conversation_id, msg.sender_user_id
        ):
            reason = "message was not sent from this household"
        elif conv_id and conv_id != msg.conversation_id:
            reason = "message is not in the named conversation"
        if reason is not None:
            refuse(event, reason, conversation=conv_id, message=message_id)
            return
        await self._conversation_repo.soft_delete_message(message_id)
        # Open threads drop the bubble; a bell left with nothing unread clears.
        await self._bus.publish(
            DmMessageDeleted(
                conversation_id=msg.conversation_id,
                message_id=message_id,
                sender_user_id=msg.sender_user_id,
                actor_user_id=msg.sender_user_id,
                origin_instance_id=event.from_instance,
                recipient_user_ids=await local_audience(
                    self._conversation_repo,
                    self._user_repo,
                    msg.conversation_id,
                    actor_user_id=msg.sender_user_id,
                ),
            )
        )

    async def _on_dm_reaction(self, event: FederationEvent) -> None:
        p = event.payload
        message_id = str(p.get("message_id") or "")
        user_id = str(p.get("user_id") or "")
        emoji = str(p.get("emoji") or "")
        action = str(p.get("action") or "add")
        conv_id = str(p.get("conversation_id") or "")
        if not message_id or not user_id or not emoji:
            return
        # A reaction is its reactor's own: only a user of the sending
        # household, seated in the message's conversation.
        msg = await self._conversation_repo.get_message(message_id)
        if msg is None:
            return
        reason: str | None = None
        if conv_id and conv_id != msg.conversation_id:
            reason = "message is not in the named conversation"
        elif await self._in_system_chat(msg.conversation_id):
            reason = "system conversation"
        elif not await self._dm_scope.speaks_for(event, msg.conversation_id, user_id):
            reason = "reactor is not a seated user of the sending household"
        if reason is not None:
            refuse(event, reason, message=message_id, user=user_id)
            return
        withheld = await self._guardian_withheld(
            msg.conversation_id, user_id, (), event.from_instance
        )
        if withheld is None:
            # §CP.F2 / §CP.F3 — same rule as the message itself.
            refuse(event, "guardian block or DM rule", message=message_id, user=user_id)
            return
        if action != "remove" and await self._personally_blocked_dm(
            msg.conversation_id, user_id, ()
        ):
            # §Privacy — a 1:1 whose local party blocked the reactor: nothing
            # new from them lands (taking a reaction back still does).
            refuse(event, "personal block", message=message_id, user=user_id)
            return
        if action == "remove":
            await self._conversation_repo.remove_reaction(message_id, user_id, emoji)
        else:
            await self._conversation_repo.add_reaction(message_id, user_id, emoji)
        # Fan to local WS sessions so every open thread tab on this
        # household updates the reaction strip without a refetch.
        members = await self._conversation_repo.list_members(msg.conversation_id)
        recipient_ids: list[str] = []
        for m in members:
            u = await self._user_repo.get(m.username)
            if u is not None and u.user_id not in withheld:
                recipient_ids.append(u.user_id)
        await self._bus.publish(
            DmMessageReactionChanged(
                conversation_id=msg.conversation_id,
                message_id=message_id,
                user_id=user_id,
                emoji=emoji,
                action=action,
                recipient_user_ids=tuple(recipient_ids),
            )
        )

    # ── Space content handlers ─────────────────────────────────────────

    async def _on_space_post_created(self, event: FederationEvent) -> None:
        space_id = resolve_space_id(event)
        if not space_id:
            return
        post = self._post_from_payload(event.payload)
        if post is None:
            return
        # v_36: an owner-bound id commits to its author and space, so a
        # claim of it for anybody else is refused before it can hold the id.
        if owner_bound_id_refused(
            SPACE_POST_KIND,
            post.id,
            space_id=space_id,
            owner_user_id=post.author,
            context=f"{event.event_type} from {event.from_instance}",
        ):
            return
        authorship = self._space_authorship(event)
        if authorship is None:
            return
        # The claimed author must be the sender's own member (or a remote
        # member's row relayed by the host).
        existing = await self._space_post_repo.get(post.id)
        if existing is not None and existing[0] != space_id:
            log_cross_space_refusal(
                event, space_id=space_id, what="post", row_id=post.id
            )
            return
        if existing is not None:
            # A re-send of an existing id is an upsert of that row — an
            # edit — so it is judged like one (the author's household or a
            # moderator; a bot post only a moderator), it keeps the row's
            # author, a deleted post stays deleted, and only a moderator
            # may touch a post held by moderation. Whatever it carries,
            # the state other people put on the row is kept.
            row = existing[1]
            if row.deleted:
                log_not_applied(
                    event, what="post", row_id=post.id, reason="already deleted"
                )
                return
            if (
                row.author != post.author
                or not await authorship.may_mutate(event, space_id, row.author)
                or (
                    row.moderated
                    and not await authorship.has_content_authority(event, space_id)
                )
            ):
                await authorship.hold_or_refuse(
                    event,
                    space_id=space_id,
                    what="post",
                    row_id=post.id,
                    user_id=post.author,
                )
                return
            post = replace(
                post,
                bot_id=row.bot_id,
                linked_event_id=row.linked_event_id,
                linked_highlight_id=row.linked_highlight_id,
                reactions=row.reactions,
                comment_count=row.comment_count,
                pinned=row.pinned,
                deleted=row.deleted,
                moderated=row.moderated,
                hidden_from_feed=row.hidden_from_feed,
                # The "no link card" choice never travels, and a copy
                # without the file attachment (an older sender's) keeps
                # the one held.
                no_link_preview=row.no_link_preview,
                file_meta=post.file_meta or row.file_meta,
            )
            # Last writer wins on ``edited_at``: a re-sent create (a resume
            # replay) from a household that missed an edit never brings the
            # old words back, and one that carries a newer edit brings it.
            post = keep_newer_edit(post, row)
        elif not await authorship.may_author(event, space_id, post.author):
            await authorship.hold_or_refuse(
                event,
                space_id=space_id,
                what="post",
                row_id=post.id,
                user_id=post.author,
            )
            return
        else:
            admitted, linked = await self._approved_card_link(event, space_id, post)
            if not admitted:
                return
            if linked is not None:
                post = replace(post, linked_event_id=linked)
        # §4.3 (v_42): the space's ``posts`` level, by who made the write.
        if not await authorship.access_admits(
            event,
            space_id,
            "posts",
            ContentAction.CREATE if existing is None else ContentAction.EDIT,
            actor=payload_actor(event),
            row_owner=post.author,
            # A new post's actor is its author — or, from the host, the
            # moderator / admin who released it from the queue.
            release_ok=existing is None,
        ):
            return
        raw_relay = event.payload.get("public_relay")
        public_relay = raw_relay if isinstance(raw_relay, dict) else None
        # v_80 — a post that reached us through a GFS relay without its
        # bytes: its files take THIS household's names for the copies in
        # the GFS media cache (bound to the envelope's sender), so another
        # member's item naming the same file can never swap them.
        media = await self._localize_space_media(
            event,
            space_id,
            post.id,
            post_media_urls(post),
            held=post_media_urls(existing[1]) if existing is not None else None,
        )
        post = media.post(post)
        if await self._space_post_repo.save(space_id, post) is None:
            # The id already exists in another space — the sender was
            # gated for this one, so refuse rather than hijack the row.
            log_cross_space_refusal(
                event,
                space_id=space_id,
                what="post",
                row_id=post.id,
            )
            return
        if self._gfs_media is not None:
            await self._gfs_media.keep(media)
        if existing is not None:
            await self._bus.publish(
                PostEdited(
                    post=post,
                    space_id=space_id,
                    origin_instance_id=event.from_instance,
                    new_mentions=await self._edit_mentions(
                        event,
                        space_id,
                        existing[1].content,
                        post.content,
                        author_id=post.author,
                    ),
                )
            )
            return
        await self._bus.publish(
            SpacePostCreated(
                post=post,
                space_id=space_id,
                mentions=await self._mentions.resolve(
                    space_id, post.content, author_id=post.author
                ),
                origin_instance_id=event.from_instance,
                public_relay=public_relay,
            )
        )

    async def _approved_card_link(
        self, event: FederationEvent, space_id: str, post: Post
    ) -> tuple[bool, str | None]:
        """``(admitted, link)``: the event link of an approved announce card
        (v_43), ``None`` for any other post; ``admitted`` False (logged)
        refuses the post.

        Only content released from the moderation queue carries one — every
        household's ``CalendarFeedBridge`` mints its own unreviewed cards —
        and only for an event this space holds (a card linked to another
        space's event would mirror that event's words here), never next to
        a card this household already has for it."""
        linked = event.payload.get("linked_event_id")
        if (
            not isinstance(linked, str)
            or not linked
            or MODERATION_BLOCK_KEY not in event.payload
            or post.type is not PostType.EVENT
        ):
            return True, None
        held = (
            await self._space_calendar_repo.get_event(linked)
            if self._space_calendar_repo is not None
            else None
        )
        if held is None or held[0] != space_id:
            log_cross_space_refusal(
                event, space_id=space_id, what="announce card event", row_id=linked
            )
            return False, None
        if await self._space_post_repo.get_by_linked_event_id(linked) is not None:
            log_not_applied(
                event, what="announce card", row_id=post.id, reason="card already here"
            )
            return False, None
        return True, linked

    async def _on_space_media_blob(self, event: FederationEvent) -> None:
        """Persist a chunked space-post media blob to local media path.

        Mirrors :meth:`_on_dm_media_blob`. The sender's
        :class:`SpaceMediaSyncService` ships one or more chunks (each
        carrying ``chunk_index`` / ``chunk_count`` / ``final``); the
        receiver writes each chunk to a part file under
        ``<media_dir>/.partial/<key>/``; whichever chunk completes the set
        (they land in any order) moves the assembled bytes into place.

        Without this handler the post lands but the picture is broken
        because the URL points at the receiver's media path with no
        backing file.

        Scope (``docs/protocol/media.md``):

        * The envelope must name one space (:func:`resolve_space_id`).
        * **Sender-bound name:** the bytes are stored under
          :func:`space_direct_media_name` ``(space, from_instance,
          filename)`` — never ``filename`` itself. A row this household
          receives from the same household names the file that way
          (:class:`SpaceMediaNamer`), so only that household's bytes can
          ever back it: a member that learned a file name from someone
          else's row and pushes bytes for it (or names it in a decoy row of
          its own) only ever fills its own name.
        * The correlated row — ``correlation_id`` (``post_id`` on older
          senders): a post, a bazaar listing, a gallery item, a calendar
          event or a held moderation item — when already known here, must
          live in that space (WARNING otherwise) and show that name (else
          skipped: another household delivered the row here).
        * Not yet known (the blob overtook its row) → stored; the row will
          point at it if the same household delivers it.
        * **Write-once:** an existing file is never replaced
          (:mod:`inbound_media_store`).

        Safety:

        * ``filename`` must pass :func:`is_safe_media_name` — a single
          path component, no separators / leading dot / NUL.
        * Chunk metadata is range-checked; part files are keyed by the
          sending household so two households' chunks never mix, and
          live under ``.partial`` which ``MediaServeView`` never serves.
        """
        if self._media_dir is None:
            return
        p = event.payload
        filename = str(p.get("filename") or "")
        # Bytes arrive as the decrypted binary-frame payload
        # (``fed-media-v1``) or base64 ``bytes_b64`` / ``bytes_base64``.
        raw = self._media_chunk_bytes(event)
        if not filename or raw is None:
            return
        if not is_safe_media_name(filename):
            log.warning(
                "SPACE_MEDIA_BLOB: rejecting filename %r from %s (unsafe name)",
                filename,
                event.from_instance,
            )
            return
        if is_reserved_media_name(filename):
            # A received DM attachment (``dm-``), GFS moment media (``gm-``)
            # or a DM transient: never a space file, whatever row is named.
            log.warning(
                "SPACE_MEDIA_BLOB: rejecting filename %r from %s (reserved name)",
                filename,
                event.from_instance,
            )
            return
        # v_85 — the whole file's hash: the bytes land content-addressed
        # (``sc-``) and are checked against it before they are stored. A
        # raw ``sc-`` name is never written by naming it.
        h = blob_hash(p)
        if h is None and is_space_content_media_name(filename):
            log.warning(
                "SPACE_MEDIA_BLOB: rejecting filename %r from %s (content name "
                "without its hash)",
                filename,
                event.from_instance,
            )
            return
        chunk_meta = parse_chunk_meta(
            p.get("chunk_index") or 0,
            p.get("chunk_count") or 1,
        )
        if chunk_meta is None:
            log.warning(
                "SPACE_MEDIA_BLOB from %s: bad chunk metadata for %s — dropping",
                event.from_instance,
                filename,
            )
            return
        space_id = resolve_space_id(event)
        correlation_id = str(p.get("correlation_id") or p.get("post_id") or "")
        if not space_id or not correlation_id:
            log.warning(
                "SPACE_MEDIA_BLOB from %s: %s names no space or row — refusing",
                event.from_instance,
                filename,
            )
            return
        page_local = await self._page_file_name(
            event, space_id=space_id, correlation_id=correlation_id, filename=filename
        )
        if page_local == "":
            return  # a page file from anyone but the host (logged)
        alias: str | None = None
        if page_local is not None:
            local, scope = page_local, None
        else:
            local = space_direct_media_name(space_id, event.from_instance, filename)
            scope = None
            if h is not None:
                # A hashed file is the row's content name — unless the row
                # here is a legacy (unhashed) one showing the sender's name.
                content = space_content_media_name(space_id, h, filename)
                scope = await self._space_media_in_scope(
                    space_id=space_id,
                    correlation_id=correlation_id,
                    filename=content,
                    sent=filename,
                )
                if scope != _NOT_ITS_FILE:
                    if scope is None and (
                        await self._space_media_in_scope(
                            space_id=space_id,
                            correlation_id=correlation_id,
                            filename=content,
                            known_only=True,
                        )
                        is not None
                    ):
                        # The row is not here yet (the bytes overtook it):
                        # it may arrive hashed (the content name) or not (a
                        # page, an older provider: the sender's name). The
                        # verified bytes take both — the unreferenced one
                        # goes with the orphan sweep.
                        alias = local
                        if await self._fill_by_another_id(
                            event, space_id=space_id, content=content
                        ):
                            # v_86 — a row held here already shows the
                            # content name: a blob naming a row id we don't
                            # hold must not fill it past the fill rule. The
                            # sender's bytes keep their sender-bound name.
                            content, alias = local, None
                    elif scope is None and not await self._fills_content(
                        event, space_id=space_id, correlation_id=correlation_id
                    ):
                        # v_86 — the row is here and lists h: only its
                        # author's household or a trusted one fills it.
                        scope = _NOT_A_FILLER
                    local = content
            if h is None or scope == _NOT_ITS_FILE:
                scope = await self._space_media_in_scope(
                    space_id=space_id,
                    correlation_id=correlation_id,
                    filename=local,
                    sent=filename,
                )
            if scope == _NOT_ITS_FILE and await self._host_fills(
                event,
                space_id=space_id,
                correlation_id=correlation_id,
                filename=filename,
            ):
                local, scope = filename, None
        if scope is not None:
            # A row of another space: an attempt. A row of this space that
            # shows another name: it reached us from another household (the
            # host's catch-up of a row its author delivered) — routine.
            log.log(
                logging.WARNING if scope == _ROW_ELSEWHERE else logging.INFO,
                "SPACE_MEDIA_BLOB from %s: %s is not media of %s in space %s "
                "as held here (%s) — refusing",
                event.from_instance,
                filename,
                correlation_id,
                space_id,
                scope,
            )
            return
        transfer_id = str(p.get("transfer_id") or "") or filename
        chunk_index, chunk_count = chunk_meta
        await self._assemble_space_chunk(
            raw=raw,
            filename=local,
            alias=alias,
            space_id=space_id,
            partial_dir=partial_key(
                event.from_instance, transfer_id, chunk_count=chunk_count
            ),
            chunk_index=chunk_index,
            chunk_count=chunk_count,
            final=bool(p.get("final")) or chunk_count == 1,
            post_id=correlation_id,
            from_instance=event.from_instance,
            total_size=_declared_size(p, raw, chunk_count),
            expected_sha256=h,
        )

    async def _fills_content(
        self, event: FederationEvent, *, space_id: str, correlation_id: str
    ) -> bool:
        """v_86 — whether the sender may deliver a hashed file of the live
        row ``correlation_id`` held here (its hash map lists the file, so
        the bytes are checked against it): the row's AUTHOR household
        (:meth:`SpaceAuthorship.acts_for`), or a TRUSTED one — the host, a
        delegated admin, a live ``admin`` or ``moderator`` seat
        (:meth:`SpaceAuthorship.has_content_authority`). Nobody fills a
        deleted row's file. Only files: rows still come from the host or a
        delegated admin alone (§25.6 ``receiver_base._acts_as_host``)."""
        authorship = self._space_authorship(event)
        if authorship is None:
            return False
        author = await self._live_row_author(correlation_id)
        if author is None:
            return False
        if await authorship.has_content_authority(event, space_id):
            return True
        if await self._space_repo.is_banned(space_id, author):
            return False
        return await authorship.acts_for(event, space_id, author, any_role=True)

    async def _fill_by_another_id(
        self, event: FederationEvent, *, space_id: str, content: str
    ) -> bool:
        """v_86 — a blob for a row id NOT held here whose content name a row
        held here already shows, from a sender that is not trusted
        (:meth:`SpaceAuthorship.has_content_authority`). The content name
        depends only on (space, h), so without this a member could fill
        any hashed file by naming a made-up row; the row's author fills it
        under the row's own id (:meth:`_fills_content`)."""
        if self._media_refs is None or not await self._media_refs.is_referenced(
            content
        ):
            return False
        authorship = self._space_authorship(event)
        return authorship is None or not await authorship.has_content_authority(
            event, space_id
        )

    async def _live_row_author(self, correlation_id: str) -> str | None:
        """The author of the live row ``correlation_id`` held here — a post
        (a bazaar wrapper's seller), a comment, a gallery item, a calendar
        event or a held moderation item, in :meth:`_space_media_in_scope`'s
        order (pages carry no hash map: their files are the host's alone,
        :meth:`_page_file_name`) — or ``None`` (not held, deleted, or a rejected / expired
        submission). Its space is checked
        by the scope check before this runs."""
        found = await self._space_post_repo.get(correlation_id)
        if found is not None:
            post = found[1]
            return None if post.deleted else post.author
        comment = await self._space_post_repo.get_comment(correlation_id)
        if comment is not None:
            return None if comment.deleted else comment.author
        if self._gallery_repo is not None:
            item = await self._gallery_repo.get_item(correlation_id)
            if item is not None:
                return item.uploaded_by
        if self._space_calendar_repo is not None:
            found_event = await self._space_calendar_repo.get_event(correlation_id)
            if found_event is not None:
                return found_event[1].created_by
        held = await self._space_repo.get_moderation_item(correlation_id)
        if held is not None and held.status in _FILLABLE_HELD:
            return held.submitted_by
        return None

    async def _host_fills(
        self,
        event: FederationEvent,
        *,
        space_id: str,
        correlation_id: str,
        filename: str,
    ) -> bool:
        """Whether the sender may fill ``filename`` itself — the name the
        known row shows here — when that file is missing.

        Only the space's OWNER household (``owner_instance_id``) — the
        roster authority whose §25.6 catch-up every member syncs from: it
        holds a member's file under the very name the row shows (names
        don't depend on the receiver), so its catch-up fills a file the
        author's push never delivered — and a row stored before names were
        bound to their sender. Never an admin / moderator household,
        nor a delegated admin acting for an offline owner: any of them
        could plant its own bytes under a member's name while that
        member's push to us is still queued, and write-once would then
        refuse the real copy. A delegated admin's own catch-up still
        delivers its rows and files under its own (matching) names.
        Write-once: an existing file is never replaced."""
        assert self._media_dir is not None
        if is_space_content_media_name(filename):
            # A content name is filled only by bytes of its own hash — the
            # content-name path above, never under the name as sent.
            return False
        if await aiofiles.os.path.exists(self._media_dir / filename):
            return False
        if (
            await self._space_media_in_scope(
                space_id=space_id,
                correlation_id=correlation_id,
                filename=filename,
                known_only=True,
            )
            is not None
        ):
            return False
        space = await self._space_repo.get(space_id)
        if space is None or space.owner_instance_id != event.from_instance:
            return False
        log.info(
            "SPACE_MEDIA_BLOB from %s: filling %s of %s (missing here) as the "
            "space's host",
            event.from_instance,
            filename,
            correlation_id,
        )
        return True

    async def _page_file_name(
        self,
        event: FederationEvent,
        *,
        space_id: str,
        correlation_id: str,
        filename: str,
    ) -> str | None:
        """v_82 — where a MEMBER household keeps a file of one of its
        space's pages: ``space_page_media_name(space, filename)``, a
        page-scoped name. A page keeps its host's names byte for byte and
        the host chooses them, so they never address the shared store here
        (another space's file, a household one). Only the space's host
        ships a page's files: anyone else's push is refused (``""``), so no
        member can show other households bytes the moderators never saw.
        ``None``: not a page of this space held here, or this household is
        the host (sender-bound names, :meth:`_space_media_in_scope`)."""
        if self._page_repo is None:
            return None
        page = await self._page_repo.get(correlation_id)
        if page is None or page.space_id != space_id:
            return None
        space = await self._space_repo.get(space_id)
        own = (
            str(self._federation_service.own_instance_id or "")
            if self._federation_service is not None
            else ""
        )
        host = space.owner_instance_id if space is not None else ""
        if not host or host == own:
            return None
        if event.from_instance != host:
            log.warning(
                "SPACE_MEDIA_BLOB from %s: %s of page %s in space %s — only the "
                "space's host ships a page's files; refusing",
                event.from_instance,
                filename,
                correlation_id,
                space_id,
            )
            return ""
        return space_page_media_name(space_id, filename)

    async def _space_media_in_scope(
        self,
        *,
        space_id: str,
        correlation_id: str,
        filename: str,
        known_only: bool = False,
        sent: str = "",
    ) -> str | None:
        """Why a blob stored as ``filename`` (this household's name for it)
        for ``correlation_id`` may not land in ``space_id``, or ``None``.
        ``sent`` is the name the blob came under (``filename`` is bound to
        its sender).

        Refused only on positive evidence: the correlated row (a post,
        gallery item, calendar event, or held moderation item) is known
        and lives in another space (:data:`_ROW_ELSEWHERE`), or is known
        and does not show ``filename`` (:data:`_NOT_ITS_FILE`). An unknown
        row is ``None`` — the name is bound to the sender and the write is
        write-once, so accepting it can't replace anything — unless
        ``known_only`` (the row must show ``filename``).
        """
        found = await self._space_post_repo.get(correlation_id)
        if found is not None:
            post_space, post = found
            if post_space != space_id:
                return _ROW_ELSEWHERE
            if filename in _item_names("posts", post):
                return None
            if post.type != PostType.BAZAAR:
                return _NOT_ITS_FILE
            # A bazaar wrapper post carries its photos on the listing row.
            listing = (
                await self._bazaar_repo.get_listing(correlation_id)
                if self._bazaar_repo is not None
                else None
            )
            if listing is None:  # listing not here yet
                return _NOT_ITS_FILE if known_only else None
            if listing.space_id != space_id:
                return _ROW_ELSEWHERE
            return _scoped(filename in _item_names("bazaar", listing))
        # A space comment's picture (v_85 ships it).
        comment = await self._space_post_repo.get_comment(correlation_id)
        if comment is not None:
            parent = await self._space_post_repo.get(comment.post_id)
            if parent is None or parent[0] != space_id:
                return _ROW_ELSEWHERE
            return _scoped(filename in _item_names("comments", comment))
        if self._gallery_repo is not None:
            item = await self._gallery_repo.get_item(correlation_id)
            if item is not None:
                album = await self._gallery_repo.get_album(item.album_id)
                if album is None or album.space_id != space_id:
                    return _ROW_ELSEWHERE
                return _scoped(filename in _item_names("gallery", item))
        if self._space_calendar_repo is not None:
            # A space calendar event's cover.
            found_event = await self._space_calendar_repo.get_event(correlation_id)
            if found_event is not None:
                event_space, event = found_event
                if event_space != space_id:
                    return _ROW_ELSEWHERE
                return _scoped(filename in _item_names("calendar", event))
        if self._page_repo is not None:
            page = await self._page_repo.get(correlation_id)
            if page is not None:
                return _page_scope(page, space_id, filename, sent, known_only)
        # A held submission's files (a new event's cover, an edit's new
        # cover or picture) — correlated by its moderation queue item.
        held = await self._space_repo.get_moderation_item(correlation_id)
        if held is not None:
            if held.space_id != space_id:
                return _ROW_ELSEWHERE
            return _scoped(
                filename in {media_basename(u) for u in moderation_media_urls(held)}
            )
        return _NOT_ITS_FILE if known_only else None

    async def _assemble_space_chunk(
        self,
        *,
        raw: bytes,
        filename: str,
        partial_dir: str,
        chunk_index: int,
        chunk_count: int,
        final: bool,
        post_id: object,
        from_instance: str,
        total_size: int,
        expected_sha256: str | None = None,
        alias: str | None = None,
        space_id: str = "",
    ) -> None:
        """Write one space-media chunk; assemble once all have landed.
        *alias*: a second name the published file also takes (a hard link,
        write-once — v_85, a hashed file whose row is not here yet).

        ``raw`` is the already-decoded chunk bytes; ``filename`` has been
        validated and scope-checked by the caller; ``partial_dir`` is the
        sender- and chunk-count-bound :func:`partial_key`. ``self._media_dir`` is
        guaranteed non-None by the caller. Every path ends in
        :func:`publish_once`, so an existing ``filename`` is never
        replaced.
        """
        assert self._media_dir is not None
        if not _size_declared(total_size, chunk_count, "SPACE_MEDIA_BLOB", filename):
            return
        if not _size_allowed(
            total_size=total_size,
            chunk_len=len(raw),
            chunk_count=chunk_count,
            max_bytes=SPACE_MEDIA_MAX_BYTES,
            what="SPACE_MEDIA_BLOB",
            name=filename,
            from_instance=from_instance,
        ):
            return
        target = self._media_dir / filename
        partial_root = self._media_dir / ".partial" / partial_dir
        if await aiofiles.os.path.exists(target):
            # Already have it — a re-delivery, or a name that belongs to
            # something else. Nothing to write; drop any parts a crash
            # between publish and cleanup left behind (any chunk, not
            # only the final one).
            if final:
                await note_existing(
                    target,
                    incoming_size=total_size,
                    what="SPACE_MEDIA_BLOB",
                    from_instance=from_instance,
                )
                if alias is not None:
                    # The content file is here already (another item): it
                    # holds exactly these bytes, so the sender's name may
                    # point at it too.
                    await link_once(target, self._media_dir / alias)
            await drop_parts(partial_root)
            return
        # The sender pipelines a file's chunks, so the ``final`` one may
        # land before the others: whichever chunk completes the set
        # assembles the file (:func:`store_chunk`, write-once).
        try:
            published = await store_chunk(
                partial_root,
                chunk_index=chunk_index,
                chunk_count=chunk_count,
                data=raw,
                target=target,
                expected_size=total_size,
                expected_sha256=expected_sha256,
                space_id=space_id,
            )
        except OSError as exc:
            log.warning(
                "SPACE_MEDIA_BLOB: chunk %d of %s failed: %s",
                chunk_index,
                filename,
                exc,
            )
            return
        if published is None:
            return
        if not published:
            await note_existing(
                target,
                incoming_size=total_size,
                what="SPACE_MEDIA_BLOB",
                from_instance=from_instance,
            )
            if alias is not None:
                await link_once(target, self._media_dir / alias)
            return
        log.info(
            "SPACE_MEDIA_BLOB: stored %s from %d chunk(s) for post=%s",
            filename,
            chunk_count,
            post_id,
        )
        if alias is not None:
            await link_once(target, self._media_dir / alias)

    async def _on_space_post_updated(self, event: FederationEvent) -> None:
        p = event.payload
        post_id = content_row_id(event.event_type, p)
        new_content = str(p.get("content") or "")
        if not post_id:
            return
        gated_space_id = resolve_space_id(event)
        if not gated_space_id:
            return
        if not await self._owned_post_mutation_allowed(
            event, gated_space_id, post_id, action=ContentAction.EDIT
        ):
            return
        # Same card rule as the author's household applied to its own copy
        # (``card_survives_edit``) — derived from content both sides hold.
        current = await self._space_post_repo.get(post_id)
        current_post = current[1] if current is not None else None
        clear_card = (
            current_post is not None
            and current_post.link_preview is not None
            and not card_survives_edit(current_post.content, new_content)
        )
        if not await self._space_post_repo.edit(
            post_id,
            new_content,
            space_id=gated_space_id,
            clear_link_preview=clear_card,
            edited_at=_edit_stamp(event),
        ):
            held = await self._space_post_repo.get(post_id)
            self._log_edit_not_written(
                event,
                space_id=gated_space_id,
                what="post",
                row_id=post_id,
                held_here=held is not None and held[0] == gated_space_id,
                deleted=held is not None and held[1].deleted,
            )
            return
        refreshed = await self._space_post_repo.get(post_id)
        if refreshed is None:
            return
        space_id, post = refreshed
        await self._bus.publish(
            PostEdited(
                post=post,
                space_id=space_id,
                origin_instance_id=event.from_instance,
                new_mentions=(
                    await self._edit_mentions(
                        event,
                        space_id,
                        current_post.content,
                        post.content,
                        author_id=post.author,
                    )
                    if current_post is not None
                    else ()
                ),
            )
        )

    async def _on_space_post_deleted(self, event: FederationEvent) -> None:
        post_id = content_row_id(event.event_type, event.payload)
        if not post_id:
            return
        space_id = resolve_space_id(event)
        if not space_id:
            return
        if not await self._owned_post_mutation_allowed(
            event, space_id, post_id, action=ContentAction.DELETE
        ):
            return
        # The post as held names the files it showed; soft_delete nulls them.
        held = await self._space_post_repo.get(post_id)
        moderated_by = event.payload.get("moderated_by")
        if not moderated_by:
            # v_42 names the user who made the delete; anyone but the
            # author is a moderator removal. Recorded (migration 0084) so
            # this household's §25.6 ``posts_deleted`` tombstone can name
            # the moderator to a household that missed this event.
            actor = payload_actor(event)
            if actor and held is not None and held[1].author != actor:
                moderated_by = actor
        if not await self._space_post_repo.soft_delete(
            post_id,
            space_id=space_id,
            moderated_by=str(moderated_by) if moderated_by else None,
        ):
            log_cross_space_refusal(
                event,
                space_id=space_id,
                what="post",
                row_id=post_id,
            )
            return
        await self._bus.publish(
            PostDeleted(
                post_id=post_id,
                space_id=space_id,
                origin_instance_id=event.from_instance,
            )
        )
        if held is not None:
            await unlink_space_item_media(
                self._media_dir, self._media_refs, space_id, "posts", held[1]
            )

    async def _on_space_post_reaction(self, event: FederationEvent) -> None:
        """v_93 — a member's reaction on a space post, added or removed.

        The reactor must hold a live seat on the SENDING household that may
        react here: a writer seat, or a follower seat while the space has
        ``allow_subscriber_react`` on (:meth:`SpaceAuthorship.
        item_seat_admits` — never a local user, a banned one, or somebody
        seated elsewhere; the host relays nobody's reaction). The payload's
        ``at`` orders it: applied only over an older stamp held for that
        (post, user, emoji), in the same transaction as the reaction
        (``space_posts.reaction_stamps_json``) — so a re-delivery, a copy
        on a second path (the v_49 ``space_item`` carries the same stamp)
        and a late add after a removal are all no-ops.
        """
        p = event.payload if isinstance(event.payload, dict) else {}
        post_id = str(p.get("post_id") or "")
        reactor = str(p.get("user_id") or "")
        emoji = p.get("emoji")
        action = p.get("action")
        stamp = item_stamp(p.get("at"))
        space_id = resolve_space_id(event)
        if not space_id:
            return
        if (
            not post_id
            or not reactor
            or action not in ("add", "remove")
            # A removal may name an old free-text reaction (pre-v_93).
            or not reaction_emoji_ok(emoji, legacy=action == "remove")
            or stamp is None
        ):
            log_not_applied(
                event, what="post reaction", row_id=post_id, reason="malformed"
            )
            return
        authorship = self._space_authorship(event)
        if authorship is None:
            return
        space = await self._space_repo.get(space_id)
        if space is None or space.dissolved:
            log_not_applied(
                event, what="post reaction", row_id=post_id, reason="space not held"
            )
            return
        if not await authorship.item_seat_admits(
            origin_instance_id=event.from_instance,
            space_id=space_id,
            author_user_id=reactor,
            subscriber_ok=space.features.allow_subscriber_react,
        ):
            await authorship.hold_or_refuse(
                event,
                space_id=space_id,
                what="post reaction",
                row_id=post_id,
                user_id=reactor,
            )
            return
        if await self._space_post_repo.get(post_id) is None:
            # The reaction overtook its post on another delivery path.
            if not self._hold_for_parent(
                event,
                space_id,
                PARENT_POST,
                post_id,
                what="post reaction",
                row_id=post_id,
            ):
                log_not_applied(
                    event,
                    what="post reaction",
                    row_id=post_id,
                    reason="post not held here",
                )
            return
        react = (
            self._space_post_repo.add_reaction
            if action == "add"
            else self._space_post_repo.remove_reaction
        )
        try:
            # Scoped to ``space_id``: a post of another space is a KeyError.
            post = await react(
                post_id, emoji, reactor, space_id=space_id, stamp=stamp_to_db(stamp)
            )
        except StaleItemStamp:
            log_not_applied(
                event, what="post reaction", row_id=post_id, reason="not newer"
            )
            return
        except KeyError, ValueError:
            log_not_applied(
                event,
                what="post reaction",
                row_id=post_id,
                reason="post not in this space, deleted, or full",
            )
            return
        # The backstop per (sending household, space) bounds the work a
        # flood triggers here (the bus event behind notifications), never
        # the state: the reaction above is stored either way, so every
        # household converges — a drop could not be retried (the registry
        # swallows handler errors and the replay cache refuses a re-send)
        # and the host would drop it too. Only an APPLIED reaction counts:
        # a stale copy, a refusal and a held one returned before here.
        if not self._reaction_arrivals.is_allowed(
            f"{event.from_instance}:{space_id}",
            limit=REACTION_ARRIVALS_PER_MIN,
            window_s=60,
        ):
            log.warning(
                "%s from %s: over %d reactions a minute in space %s — stored, "
                "not announced",
                event.event_type,
                event.from_instance,
                REACTION_ARRIVALS_PER_MIN,
                space_id,
            )
            return
        self._reaction_arrivals.prune(window_s=60)
        await self._bus.publish(
            PostReactionChanged(
                post=post,
                space_id=space_id,
                origin_instance_id=event.from_instance,
                reactor_user_id=reactor,
                emoji=emoji,
                added=action == "add",
            )
        )

    async def _on_space_comment_added(self, event: FederationEvent) -> None:
        p = event.payload
        post_id = str(p.get("post_id") or "")
        comment_id = content_row_id(event.event_type, p)
        author = str(p.get("author") or "")
        if not post_id or not comment_id or not author:
            return
        space_id = resolve_space_id(event)
        if not space_id:
            return
        if owner_bound_id_refused(
            SPACE_COMMENT_KIND,
            comment_id,
            space_id=space_id,
            owner_user_id=author,
            context=f"{event.event_type} from {event.from_instance}",
        ):
            return
        authorship = self._space_authorship(event)
        if authorship is None:
            return
        # A live seat of any role counts: a Follower's comment reaches
        # here only through the §24.11 ``allow_subscriber_comment`` opt-in,
        # which already bound that author to a subscriber seat.
        if not await authorship.may_author(
            event, space_id, author, subscriber_comment=True
        ):
            await authorship.hold_or_refuse(
                event,
                space_id=space_id,
                what="comment",
                row_id=comment_id,
                user_id=author,
            )
            return
        # A held id is a duplicate: the v_49 member relay often delivers the
        # comment first, or left a soft-deleted row for a delete that
        # overtook its create — which must stay deleted.
        if await self._space_post_repo.get_comment(comment_id) is not None:
            log_not_applied(
                event, what="comment", row_id=comment_id, reason="already held"
            )
            return
        # The comment overtook its post (or a reply its parent comment) on
        # another delivery path: wait for it rather than lose the comment.
        # A post held as a tombstone stays refused — nobody comments on it.
        parent_id = p.get("parent_id")
        held_post = await self._space_post_repo.get(post_id)
        if held_post is None:
            if not self._hold_for_parent(
                event, space_id, PARENT_POST, post_id, what="comment", row_id=comment_id
            ):
                # Not held (buffer full, or no buffer): an absent post is
                # benign out-of-order delivery, not a cross-space attempt.
                log_not_applied(
                    event,
                    what="comment",
                    row_id=comment_id,
                    reason=f"post {post_id} not held here",
                )
            return
        elif held_post[0] == space_id and held_post[1].deleted:
            log_not_applied(
                event, what="comment", row_id=comment_id, reason="post deleted"
            )
            return
        elif (
            held_post[0] == space_id
            and isinstance(parent_id, str)
            and parent_id
            and await self._space_post_repo.get_comment(parent_id) is None
        ):
            # Not held (buffer full): refused, as before — the repo never
            # stores an orphan reply, on this path or the space_item one.
            if not self._hold_for_parent(
                event,
                space_id,
                PARENT_COMMENT,
                parent_id,
                what="comment",
                row_id=comment_id,
            ):
                log_not_applied(
                    event,
                    what="comment",
                    row_id=comment_id,
                    reason=f"parent comment {parent_id} not held here",
                )
            return
        comment_type_str = str(p.get("type") or "text")
        try:
            comment_type = CommentType(comment_type_str)
        except ValueError:
            comment_type = CommentType.TEXT
        hashes = parse_file_hashes(p)
        media_url = comment_media_ref(space_id, p.get("media_url"), hashes)
        # v_97 — a GFS space's comment picture is read from the GFS cache:
        # its descriptor, bound to the envelope's sender (the item's origin),
        # names this household's copy.
        media = await self._comment_gfs_media(event, space_id, comment_id, hashes)
        if media is not None:
            media_url = media.url(space_media_ref(p.get("media_url"))) or media_url
        comment = Comment(
            id=comment_id,
            post_id=post_id,
            author=author,
            type=comment_type,
            created_at=parse_iso8601_lenient(p.get("occurred_at")),
            parent_id=p.get("parent_id"),
            content=p.get("content") or "",
            # v_85 — a hashed picture takes its content name.
            media_url=media_url,
        )
        if not await self._space_post_repo.add_comment(comment, space_id=space_id):
            log_cross_space_refusal(
                event,
                space_id=space_id,
                what="post",
                row_id=post_id,
            )
            return
        if media is not None and self._gfs_media is not None:
            await self._gfs_media.keep(media)
        await self._space_post_repo.increment_comment_count(
            post_id,
            space_id=space_id,
        )
        await self._bus.publish(
            CommentAdded(
                post_id=post_id,
                comment=comment,
                space_id=space_id,
                origin_instance_id=event.from_instance,
                mentions=await self._mentions.resolve(
                    space_id, comment.content, author_id=comment.author
                ),
            ),
        )

    async def _on_space_comment_updated(self, event: FederationEvent) -> None:
        p = event.payload
        comment_id = content_row_id(event.event_type, p)
        content = p.get("content")
        if not comment_id or content is None:
            return
        space_id = resolve_space_id(event)
        if not space_id:
            return
        if not await self._owned_comment_mutation_allowed(event, space_id, comment_id):
            return
        # The body this edit replaces — only mentions it newly adds notify.
        prior = await self._space_post_repo.get_comment(comment_id)
        # No post id on the wire for this event — the repo's EXISTS
        # sub-select resolves the comment's parent post and checks it
        # lives in the gated space in the same statement.
        if not await self._space_post_repo.edit_comment(
            comment_id,
            str(content),
            space_id=space_id,
            edited_at=_edit_stamp(event),
        ):
            held = await self._space_post_repo.get_comment(comment_id)
            parent = (
                await self._space_post_repo.get(held.post_id)
                if held is not None
                else None
            )
            self._log_edit_not_written(
                event,
                space_id=space_id,
                what="comment",
                row_id=comment_id,
                held_here=parent is not None and parent[0] == space_id,
                deleted=(held is not None and held.deleted)
                or (parent is not None and parent[1].deleted),
            )
            return
        refreshed = await self._space_post_repo.get_comment(comment_id)
        if refreshed is None:
            return
        await self._bus.publish(
            CommentUpdated(
                post_id=refreshed.post_id,
                comment=refreshed,
                space_id=space_id,
                origin_instance_id=event.from_instance,
                new_mentions=await self._edit_mentions(
                    event,
                    space_id,
                    prior.content if prior is not None else None,
                    refreshed.content,
                    author_id=refreshed.author,
                ),
            ),
        )

    async def _on_space_comment_deleted(self, event: FederationEvent) -> None:
        p = event.payload
        comment_id = content_row_id(event.event_type, p)
        post_id = str(p.get("post_id") or "")
        if not comment_id or not post_id:
            return
        space_id = resolve_space_id(event)
        if not space_id:
            return
        if not await self._owned_comment_mutation_allowed(event, space_id, comment_id):
            return
        # The comment as held names the file it showed; the delete nulls it.
        held = await self._space_post_repo.get_comment(comment_id)
        if not await self._space_post_repo.soft_delete_comment(
            comment_id,
            space_id=space_id,
        ):
            log_cross_space_refusal(
                event,
                space_id=space_id,
                what="comment",
                row_id=comment_id,
            )
            return
        # Decrement the comment's REAL parent, not the payload's post id.
        if held is not None:
            post_id = held.post_id
        await self._space_post_repo.decrement_comment_count(
            post_id,
            space_id=space_id,
        )
        await self._bus.publish(
            CommentDeleted(
                post_id=post_id,
                comment_id=comment_id,
                space_id=space_id,
                origin_instance_id=event.from_instance,
            ),
        )
        if held is not None:
            await unlink_space_item_media(
                self._media_dir, self._media_refs, space_id, "comments", held
            )

    # ── Space content authorship (§24.11) ──────────────────────────────

    def _space_authorship(self, event: FederationEvent) -> SpaceAuthorship | None:
        """The authorship binder, or ``None`` (logged) to refuse the write.

        Fail closed: a stack wired without the roster mirror cannot tell
        whose member a payload names, so it accepts no space content.
        """
        if self._authorship is None:
            log.warning(
                "%s from %s: no space roster mirror wired — cannot bind the "
                "author to the sending household; refusing the write",
                event.event_type,
                event.from_instance,
            )
        return self._authorship

    async def _edit_mentions(
        self,
        event: FederationEvent,
        space_id: str,
        before: str | None,
        after: str | None,
        *,
        author_id: str,
    ) -> tuple[Mention, ...]:
        """The mentions an inbound edit newly adds — only when the edit comes
        from the author's own household. A moderator household (the host,
        a remote admin) may edit someone's words, but its edit must not read
        as the author mentioning you — the same rule as a local admin edit."""
        authorship = self._space_authorship(event)
        if authorship is None or not await authorship.acts_for(
            event, space_id, author_id, any_role=True
        ):
            return ()
        return await self._mentions.added(space_id, before, after, author_id=author_id)

    @staticmethod
    def _log_edit_not_written(
        event: FederationEvent,
        *,
        space_id: str,
        what: str,
        row_id: str,
        held_here: bool,
        deleted: bool,
    ) -> None:
        """An edit that passed its gate and still wrote nothing.

        ``held_here`` — the row is in ``space_id``: the edit is not newer
        than what this household holds (last writer wins), or the row was
        deleted here meanwhile (``deleted``). The same edit
        over a second path does that all the time (a GFS ``space_item`` and
        the federated event; the mesh's retransmit to a member that
        restarted), so it is a benign no-op at DEBUG. Anything else is the
        cross-space refusal at WARNING, as before."""
        if held_here:
            log_not_applied(
                event,
                what=what,
                row_id=row_id,
                reason="deleted here"
                if deleted
                else "not newer than what is held here",
            )
            return
        log_cross_space_refusal(event, space_id=space_id, what=what, row_id=row_id)

    def _hold_for_parent(
        self,
        event: FederationEvent,
        space_id: str,
        kind: str,
        parent_id: str,
        *,
        what: str,
        row_id: str,
    ) -> bool:
        """Hold ``event`` until ``kind`` ``parent_id`` lands in ``space_id``,
        then replay it through the §24.11 post-decrypt gates and this
        handler again (:meth:`FederationService.replay_held`). ``False``
        when it cannot be held — the caller refuses as before. Only for a
        parent that is absent here: a tombstoned or foreign parent is the
        caller's refusal."""
        buffer = self._pending_parents
        federation = self._federation_service
        if buffer is None or federation is None:
            return False
        reason = f"{kind} {parent_id} landed"
        return buffer.hold(
            space_id=space_id,
            kind=kind,
            parent_id=parent_id,
            token=f"{event.event_type}:{row_id}:{event.from_instance}:{event.msg_id}",
            sender=event.from_instance,
            size=len(orjson.dumps(event.payload or {})),
            replay=functools.partial(federation.replay_held, event, reason=reason),
            label=f"{event.event_type} from {event.from_instance} ({what} {row_id})",
        )

    async def _owned_post_mutation_allowed(
        self,
        event: FederationEvent,
        space_id: str,
        post_id: str,
        *,
        action: ContentAction,
    ) -> bool:
        """Edit / delete of a space post: the author's household or a
        moderator (the federated "author or space admin" rule of
        ``SpaceService.edit_post`` / ``delete_post``) — and then the
        space's ``posts`` access level for the payload's actor (v_42).

        Also sorts the benign no-ops (unknown here, already deleted) to
        DEBUG from the refusals (another space, not the author's
        household) at WARNING.
        """
        authorship = self._space_authorship(event)
        if authorship is None:
            return False
        got = await self._space_post_repo.get(post_id)
        if got is None:
            if not self._hold_for_parent(
                event, space_id, PARENT_POST, post_id, what="post", row_id=post_id
            ):
                log_not_applied(
                    event, what="post", row_id=post_id, reason="unknown here"
                )
            return False
        row_space, post = got
        if row_space != space_id:
            log_cross_space_refusal(
                event, space_id=space_id, what="post", row_id=post_id
            )
            return False
        if post.deleted:
            log_not_applied(
                event, what="post", row_id=post_id, reason="already deleted"
            )
            return False
        if not await authorship.may_mutate(event, space_id, post.author):
            await authorship.hold_or_refuse(
                event,
                space_id=space_id,
                what="post",
                row_id=post_id,
                user_id=post.author,
            )
            return False
        return await authorship.access_admits(
            event,
            space_id,
            "posts",
            action,
            actor=payload_actor(event),
            row_owner=post.author,
        )

    async def _owned_comment_mutation_allowed(
        self,
        event: FederationEvent,
        space_id: str,
        comment_id: str,
    ) -> bool:
        """Edit / delete of a comment: the author's household or a
        moderator (``SpaceService.edit_comment`` / ``delete_comment``).

        A follower's edit or delete of its own comment needs the comment
        switch (``allow_subscriber_comment``, owner 2026-11-28 replacing F6)
        — also from a household that passed the §24.11 gate on another,
        writer seat, the rule the channel applies (``SpaceItemInbound``)."""
        authorship = self._space_authorship(event)
        if authorship is None:
            return False
        comment = await self._space_post_repo.get_comment(comment_id)
        if comment is None:
            if not await self._may_hold_comment_mutation(
                event, space_id, comment_id, authorship
            ) or not self._hold_for_parent(
                event,
                space_id,
                PARENT_COMMENT,
                comment_id,
                what="comment",
                row_id=comment_id,
            ):
                log_not_applied(
                    event, what="comment", row_id=comment_id, reason="unknown here"
                )
            return False
        parent = await self._space_post_repo.get(comment.post_id)
        if parent is None or parent[0] != space_id:
            log_cross_space_refusal(
                event, space_id=space_id, what="comment", row_id=comment_id
            )
            return False
        if comment.deleted:
            log_not_applied(
                event, what="comment", row_id=comment_id, reason="already deleted"
            )
            return False
        if not await authorship.may_mutate(event, space_id, comment.author):
            await authorship.hold_or_refuse(
                event,
                space_id=space_id,
                what="comment",
                row_id=comment_id,
                user_id=comment.author,
            )
            return False
        if not await self._follower_edit_allowed(
            event, space_id, comment.author, authorship
        ):
            log_not_applied(
                event,
                what="comment",
                row_id=comment_id,
                reason="a follower's edit or delete with the comment switch off",
            )
            return False
        return True

    async def _follower_edit_allowed(
        self,
        event: FederationEvent,
        space_id: str,
        author: str,
        authorship: SpaceAuthorship,
    ) -> bool:
        """An edit or delete by the author's own household whose seat for
        the author is a follower's needs ``allow_subscriber_comment`` in OUR config;
        content authority (host / admin / moderator) edits regardless."""
        seat = await authorship.seat_repo.get(
            space_id, str(event.from_instance or ""), author
        )
        if seat is None or seat.role != SpaceRole.SUBSCRIBER.value:
            return True
        if await authorship.has_content_authority(event, space_id):
            return True
        space = await self._space_repo.get(space_id)
        return bool(space is not None and space.features.allow_subscriber_comment)

    async def _may_hold_comment_mutation(
        self,
        event: FederationEvent,
        space_id: str,
        comment_id: str,
        authorship: SpaceAuthorship,
    ) -> bool:
        """Whether an edit / delete of a comment not held here may wait in
        the parent buffer. A writer household (or the host) may; a
        follower-only household only for its own comment — the id bound to
        the payload's author — and only while the comment switch is on, the
        rule of the comment it overtook. Else a follower with every switch
        off could fill the buffer's slots for ids it does not own (P4
        adversarial review)."""
        if await authorship.writes_here(event, space_id):
            return True
        space = await self._space_repo.get(space_id)
        if space is None or not space.features.allow_subscriber_comment:
            return False
        author = str((event.payload or {}).get("author") or "")
        return (
            bool(author)
            and check_owner_bound_id(
                SPACE_COMMENT_KIND, comment_id, space_id=space_id, owner_user_id=author
            )
            is OwnerBinding.VALID
        )

    # ── Report handler ─────────────────────────────────────────────────

    async def _on_space_report(self, event: FederationEvent) -> None:
        """A peer's member reported content — persist it if it is ours to
        triage. ``ReportService.create_report_from_remote`` re-derives the
        space from the target and checks this household reviews it, the
        reporter's seat on the sender and the ban list."""
        if self._report_service is None:
            log.debug("SPACE_REPORT received but no ReportService attached")
            return
        p = event.payload
        space_id = resolve_space_id(event)
        if space_id is None and (event.space_id or p.get("space_id")):
            return  # routing / payload space disagree (logged)
        notes = p.get("notes")
        await self._report_service.create_report_from_remote(
            reporter_user_id=str(p.get("reporter_user_id") or ""),
            reporter_instance_id=event.from_instance,
            target_type=str(p.get("target_type") or ""),
            target_id=str(p.get("target_id") or ""),
            category=str(p.get("category") or ""),
            notes=notes if isinstance(notes, str) else None,
            space_id=space_id,
            # Trusted by the service only when the sender is the host.
            origin_instance_id=(str(p.get("reporter_instance_id") or "") or None),
        )

    async def _on_space_report_decided(self, event: FederationEvent) -> None:
        """Another reviewer household resolved / dismissed a space report
        (v_45). Admitted only from a household with content authority in
        the space, naming a decider seated there with it (``moderates_as``);
        ``ReportService.apply_remote_decision`` applies the first decision
        and refuses one by the report's subject."""
        if self._report_service is None:
            return
        p = event.payload
        space_id = resolve_space_id(event)
        decided_by = str(p.get("decided_by") or "")
        if not space_id or not decided_by:
            log.warning(
                "SPACE_REPORT_DECIDED from %s: no space / decider — dropped",
                event.from_instance,
            )
            return
        authorship = self._space_authorship(event)
        if authorship is None:
            return
        if not await authorship.has_content_authority(
            event, space_id
        ) or not await authorship.moderates_as(event, space_id, decided_by):
            log.warning(
                "SPACE_REPORT_DECIDED from %s in %s refused: %s holds no "
                "content authority there",
                event.from_instance,
                space_id,
                decided_by,
            )
            return
        await self._report_service.apply_remote_decision(
            space_id=space_id,
            target_type=str(p.get("target_type") or ""),
            target_id=str(p.get("target_id") or ""),
            reporter_user_id=str(p.get("reporter_user_id") or ""),
            decision=str(p.get("decision") or ""),
            decided_by=decided_by,
        )

    async def _on_space_report_answered(self, event: FederationEvent) -> None:
        """The space's host says a report one of our members filed was
        reviewed (v_71). ``ReportService.apply_report_answer`` admits it
        only from the host this household stores for the space, for a
        pending report filed here, and tells the reporter — never who
        reviewed it or what became of it."""
        if self._report_service is None:
            return
        p = event.payload
        space_id = resolve_space_id(event)
        if not space_id:
            log.warning(
                "SPACE_REPORT_ANSWERED from %s: no space — dropped",
                event.from_instance,
            )
            return
        await self._report_service.apply_report_answer(
            sender=event.from_instance,
            space_id=space_id,
            target_type=str(p.get("target_type") or ""),
            target_id=str(p.get("target_id") or ""),
            reporter_user_id=str(p.get("reporter_user_id") or ""),
        )

    # ── Space membership handlers ──────────────────────────────────────

    async def _on_space_member_role_changed(self, event: FederationEvent) -> None:
        """Apply a host's role change locally (§13, multi-admin; v_41
        moderator).

        The host broadcasts ``SPACE_MEMBER_ROLE_CHANGED`` whenever it
        changes a member's role among admin / moderator / member. Without applying it, the role
        lived only on the host: a promoted cross-household admin stayed a
        plain ``member`` on their own household, and every admin guard
        (``_require_admin_or_owner`` reads the *local* role) blocked them —
        so multi-admin never worked end-to-end. Roles are host-authoritative,
        so only honour the event from the space's owner instance.
        """
        space_id = event.space_id or str(event.payload.get("space_id") or "")
        user_id = str(event.payload.get("user_id") or "")
        role = str(event.payload.get("role") or "")
        if (
            not space_id
            or not user_id
            or role
            not in (
                SpaceRole.ADMIN,
                SpaceRole.MODERATOR,
                SpaceRole.MEMBER,
            )
        ):
            return
        space = await self._space_repo.get(space_id)
        if space is None:
            return
        # Host authority: a role change is only valid from the owning
        # instance — or the delegated admin household that invited us, while
        # delegation is on (``host_equivalence``). Reject anything else (a
        # peer can't promote itself).
        if not await acts_as_host(
            self._space_repo,
            self._space_remote_member_repo,
            space,
            event.from_instance,
        ):
            log.debug(
                "SPACE_MEMBER_ROLE_CHANGED for %s from non-host %s — dropping",
                space_id,
                event.from_instance,
            )
            return
        member_instance = str(event.payload.get("instance_id") or "")
        if event.from_instance != space.owner_instance_id and (
            await touches_owner_household(
                self._space_repo,
                self._space_remote_member_repo,
                space,
                user_id=user_id,
                instance_id=member_instance or None,
            )
        ):
            # A trusted inviting admin never changes the owner's own people.
            log.warning(
                "SPACE_MEMBER_ROLE_CHANGED for %s from %s names the owner "
                "household's user — dropping",
                space_id,
                event.from_instance,
            )
            return
        own = (
            self._federation_service.own_instance_id
            if self._federation_service is not None
            else None
        )
        if member_instance and own and member_instance != own:
            # The promoted member lives on another peer household — update
            # our roster mirror so the Members tab shows the right role.
            if self._space_remote_member_repo is None:
                return
            seat = await self._space_remote_member_repo.get(
                space_id, member_instance, user_id
            )
            old_role = seat.role if seat is not None else ""
            await self._space_remote_member_repo.set_role(
                space_id,
                member_instance,
                user_id,
                role,
            )
        else:
            # One of our own users was promoted/demoted — update their
            # local space_members role so the admin guards + SPA see it.
            local = await self._space_repo.get_member(space_id, user_id)
            if local is None:
                return
            old_role = local.role
            await self._space_repo.set_role(space_id, user_id, role)
        # Mirror the host's local notification so connected tabs refresh
        # the roster. Safe on a receiver: space_config_outbound only
        # re-broadcasts when this instance owns the space.
        await self._bus.publish(
            SpaceConfigChanged(
                space_id=space_id,
                event_type=role_change_event_type(old_role, role).value,
                payload={
                    "user_id": user_id,
                    "instance_id": member_instance,
                    "role": role,
                },
                sequence=space.config_sequence,
            )
        )

    async def _on_space_config_changed(
        self,
        event: FederationEvent,
    ) -> None:
        """§D1b — host renamed / re-emoji'd / toggled features. Apply
        to our local stub (if we have one) so the card stays
        accurate. Idempotent — ``save`` upserts.

        We only touch a row whose ``owner_instance_id`` matches the
        envelope's ``from_instance``. That guards against a peer's
        config-change event accidentally clobbering a row we own
        ourselves (impossible under correct usage, but defence in
        depth is cheap).
        """
        space_id = event.space_id or str(event.payload.get("space_id") or "")
        if not space_id:
            return
        # New senders (B2+) wrap the metadata under one ``space_meta``
        # key — the same shape ``stub_space_from_metadata`` consumes
        # everywhere else. Older catch-up pushes ship the metadata
        # flat at the top of the payload (``name``, ``emoji``, …);
        # accept both so renames keep landing while a deployment
        # rolls out.
        meta = event.payload.get("space_meta")
        if not isinstance(meta, dict):
            meta = {
                k: event.payload.get(k)
                for k in (
                    "name",
                    "emoji",
                    "description",
                    "owner_instance_id",
                    "owner_username",
                    "identity_public_key",
                    "config_sequence",
                    "space_type",
                    "join_mode",
                    "tz",
                    "cover_hash",
                    "about_markdown",
                )
                if event.payload.get(k) is not None
            }
            feats = event.payload.get("features")
            if isinstance(feats, dict):
                meta["features"] = feats
        if not meta:
            return
        existing = await self._space_repo.get(space_id)
        if existing is None:
            # No stub yet — config-changed alone doesn't seat us as a
            # member, so creating one here would surface a card the
            # user never joined. Bail.
            return
        if existing.archived_reason:
            # Terminal state: the host dissolved this space (or removed us). A
            # later config snapshot must not revive it — ignore further config
            # changes for a remote-terminated space.
            return
        own_instance_id = (
            self._federation_service.own_instance_id
            if self._federation_service is not None
            else None
        )
        # ── Authority key rotation (v_44) ───────────────────────────────────
        # The owner's snapshot carries its cert for the CURRENT authority key.
        # Apply it BEFORE the signature check below, so a household that
        # missed the rotation bundle can verify an edit signed with the new
        # key. The cert is owner-signed and epoch-ordered, so a forged, stale
        # or replayed one changes nothing (``apply_authority_cert``) and the
        # edit is then judged against the pin we already hold.
        if meta.get("authority_cert") is not None:
            outcome = await apply_authority_cert(
                self._space_repo,
                existing,
                meta.get("authority_cert"),
                own_instance_id=own_instance_id or "",
            )
            if outcome is AuthorityCertOutcome.APPLIED:
                existing = await self._space_repo.get(space_id) or existing
        # ── Authorization (v_24) ────────────────────────────────────────────
        # Two ways an inbound config edit is authorised to mutate our stub:
        #
        #   (a) Legacy owner path — the §24.11-authenticated ``from_instance``
        #       is the row's ``owner_instance_id``. This is the host pushing its
        #       own config (rename / catch-up snapshot). Unchanged, no signature
        #       required (back-compat with pre-v_24 senders).
        #
        #   (b) Authority-signed path — the payload carries an
        #       ``authority_sig`` produced with the space's Ed25519 seed
        #       (:func:`sign_authority_event`). A seed-holding delegated admin
        #       can change config while the owner is offline; the trust root is
        #       the SIGNATURE verified against ``spaces.identity_public_key``,
        #       not ``from_instance``, so any member household (including the
        #       offline owner on reconnect) accepts it regardless of relay.
        #
        # SECURITY — fail-closed:
        #   * If a signature is PRESENT it MUST verify. A present-but-invalid /
        #     unknown-suite / wrong-key signature DROPS the event — it never
        #     falls through to the owner gate (otherwise an attacker could
        #     attach garbage and rely on (a) for an owner-spoofed envelope).
        #   * A NON-owner with NO signature is dropped (today's behaviour) —
        #     only a valid signature relaxes the owner-only gate.
        is_owner = existing.owner_instance_id == event.from_instance
        authority_sig = str(meta.get("authority_sig") or "")
        authority_sig_suite = str(meta.get("authority_sig_suite") or "")
        authority_verified = False
        if authority_sig or authority_sig_suite:
            if not (authority_sig and authority_sig_suite):
                log.warning(
                    "SPACE_CONFIG_CHANGED for %s from %s: partial authority "
                    "signature — dropping",
                    space_id,
                    event.from_instance,
                )
                return
            try:
                authority_verified = verify_authority_event(
                    event_type="space_config_changed",
                    space_id=space_id,
                    payload=strip_authority_sig_fields(meta),
                    authority_sig=authority_sig,
                    authority_sig_suite=authority_sig_suite,
                    space_public_key=bytes.fromhex(existing.identity_public_key),
                )
            except UnsupportedAuthoritySuite:
                log.warning(
                    "SPACE_CONFIG_CHANGED for %s: unknown authority_sig_suite "
                    "%r — dropping",
                    space_id,
                    authority_sig_suite,
                )
                return
            except Exception:
                log.warning(
                    "SPACE_CONFIG_CHANGED for %s: malformed space public key / "
                    "signature — dropping",
                    space_id,
                    exc_info=True,
                )
                return
            if not authority_verified:
                log.warning(
                    "SPACE_CONFIG_CHANGED for %s from %s: authority signature "
                    "did not verify against the space key — dropping",
                    space_id,
                    event.from_instance,
                )
                return
        if not (is_owner or authority_verified):
            # Non-owner, no valid signature → not authorised.
            return
        # ── Last-writer-wins ordering (v_24) ────────────────────────────────
        # With #459, every config edit broadcasts a SPACE_CONFIG_CHANGED, AND
        # the §D1b catch-up path (_push_config_to) still ships a snapshot on
        # demand — out-of-order delivery is normal. With v_24, two delegated
        # admins (or owner + admin) editing while offline of each other can
        # produce two DIFFERENT edits at the SAME ``config_sequence``. A bare
        # ``incoming_seq > existing`` guard would then let whichever arrived
        # LAST win per receiver — non-deterministic divergence.
        #
        # So order on the lexicographic TRIPLE
        # ``(config_sequence, config_hlc, author)`` and apply iff it is STRICTLY
        # GREATER than what we last applied (equal → no-op). The Hybrid Logical
        # Clock (migration 0037, ``HLC`` is ``order=True``) breaks an
        # equal-sequence tie by "later edit wins" — intuitive, monotonic per
        # node and drift-bounded across nodes, so every receiver derives the
        # SAME total order. A legacy zero-HLC row / older sender ships "0-0",
        # so the HLC component TIES and the existing author tie-break decides
        # — behaviour-identical to pre-0037 for non-HLC senders. The author is
        # read out of the AUTHORITY-SIGNED meta (``config_author_instance``),
        # so it can't be forged independently of the signature; the owner
        # legacy path (no signed author) falls back to ``from_instance``.
        # ``None`` author / missing seq / unparseable HLC sort lowest, matching
        # the prior fail-soft default for older senders.
        incoming_seq = _coerce_sequence(meta, event.payload)
        # The tie-break author MUST be authenticated. On the authority-signed
        # path the ``config_author_instance`` field is INSIDE the signed bytes,
        # so a relay can't forge it; trust it. On the legacy owner path there is
        # no signed author, so fall back to the §24.11-authenticated
        # ``from_instance`` (the owner) rather than an unsigned payload field an
        # owner could otherwise stuff to mis-order the LWW.
        if authority_verified:
            incoming_author = str(
                meta.get("config_author_instance") or event.from_instance or ""
            )
        else:
            incoming_author = str(event.from_instance or "")
        if incoming_seq is not None:
            # An unrecorded author (pre-v_24 row, or a stub seated before any
            # config edit) was, by construction, last written by the host —
            # default to ``owner_instance_id`` so an owner's equal-sequence
            # re-push stays a no-op (it doesn't out-rank itself) while a
            # delegated admin's higher-id concurrent edit can still win.
            existing_author = (
                await self._space_repo.get_config_author(space_id)
                or existing.owner_instance_id
                or ""
            )
            incoming_hlc = HLC.parse(meta.get("config_hlc"))
            # A signed config_hlc can't be trusted to be near real time on its
            # own — a seed-holder could stamp a far-future HLC to win every
            # config race forever. Bound it against the event's OWN
            # §24.11-checked envelope timestamp (already within ±300s of real
            # now), NOT local `now` — the envelope ts is identical on every
            # receiver, so this drop decision stays DETERMINISTIC (a local-now
            # clamp would diverge receivers). HLC_MAX_DRIFT_MS mirrors the skew
            # bound. A legacy edit with config_hlc absent (HLC(0,0),
            # physical_ms=0) trivially passes, preserving back-compat.
            envelope_ms = int(parse_iso8601_lenient(event.timestamp).timestamp() * 1000)
            if incoming_hlc.physical_ms > envelope_ms + HLC_MAX_DRIFT_MS:
                log.warning(
                    "SPACE_CONFIG_CHANGED for %s: config_hlc physical=%d outruns "
                    "envelope ts=%d by > %dms — dropping (clock-abuse guard)",
                    space_id,
                    incoming_hlc.physical_ms,
                    envelope_ms,
                    HLC_MAX_DRIFT_MS,
                )
                return
            existing_hlc = HLC.parse(existing.config_hlc)
            if (incoming_seq, incoming_hlc, incoming_author) <= (
                existing.config_sequence,
                existing_hlc,
                existing_author,
            ):
                log.debug(
                    "SPACE_CONFIG_CHANGED for %s: (seq=%d, hlc=%s, author=%s) <= "
                    "(seq=%d, hlc=%s, author=%s) — dropping (out-of-order or "
                    "replay)",
                    space_id,
                    incoming_seq,
                    incoming_hlc,
                    incoming_author,
                    existing.config_sequence,
                    existing_hlc,
                    existing_author,
                )
                return
        refreshed = stub_space_from_metadata(
            space_id,
            host_instance_id=event.from_instance,
            meta=meta,
        )
        # SECURITY: on the household that HOSTS this space, two feature flags
        # are the OWNER's alone — ``allow_subscribers`` (whether strangers on a
        # connection server may read the space) and ``delegated_admin_authority``
        # (whether admins act on the owner's behalf). The authority-signed path
        # above accepts a whole ``features`` block from ANY seed holder, so
        # without this a delegated admin could write over the owner's own row
        # and expose the space — or grant itself delegation. Pin both to what we
        # already store. We pin ONLY where we host: a member household mirroring
        # the space is not the authority for it, and the owner's value is
        # exactly what it should be mirroring.
        if own_instance_id and existing.owner_instance_id == own_instance_id:
            pinned = replace(
                refreshed.features,
                allow_subscribers=existing.features.allow_subscribers,
                delegated_admin_authority=(existing.features.delegated_admin_authority),
            )
            if pinned != refreshed.features:
                log.info(
                    "SPACE_CONFIG_CHANGED for %s from %s tried to change an "
                    "owner-only feature flag on the space we host "
                    "(allow_subscribers / delegated_admin_authority) — pinned "
                    "to the stored values; the rest of the block applies",
                    space_id,
                    event.from_instance,
                )
            refreshed = replace(refreshed, features=pinned)
        # ``private_gfs`` is the OWNER's alone on EVERY household: whether a
        # private space uses a connection server at all is its call. On the
        # host a delegated admin's flip would register (or drop) the channel
        # and reveal the member households to the server; elsewhere the
        # mirror must show the owner's word, not a seed holder's.
        if (
            not is_owner
            and refreshed.features.private_gfs != existing.features.private_gfs
        ):
            log.info(
                "SPACE_CONFIG_CHANGED for %s from %s tried to change the "
                "owner-only private_gfs — kept the stored value",
                space_id,
                event.from_instance,
            )
            refreshed = replace(
                refreshed,
                features=replace(
                    refreshed.features,
                    private_gfs=existing.features.private_gfs,
                ),
            )
        refreshed = keep_local_space_state(
            refreshed,
            existing=existing,
            meta=meta,
            we_host=bool(own_instance_id)
            and existing.owner_instance_id == own_instance_id,
        )
        # The one receiver rule (after authorization and ordering): a config
        # over the limit every household holds and larger than ours keeps
        # our text — its settings still apply, so no household keeps
        # enforcing a stale access level for a size reason.
        refreshed = config_within_limit(
            refreshed,
            held=existing,
            source=f"SPACE_CONFIG_CHANGED from {event.from_instance}",
        )
        if authority_verified:
            # v_44 — the save lands only while the space still pins the key
            # epoch the signature verified against (one atomic write that also
            # records that epoch); a rotation in between drops the old-key
            # edit instead of stamping it as a new-key config.
            if not await self._space_repo.save_config_if_authority_epoch(
                refreshed, verified_epoch=existing.authority_key_epoch
            ):
                log.warning(
                    "SPACE_CONFIG_CHANGED for %s: verified against authority "
                    "epoch %d, but the pin moved before the write — dropped",
                    space_id,
                    existing.authority_key_epoch,
                )
                return
        else:
            # The owner's own unsigned edit (legacy path): authorized by the
            # §24.11 envelope sender, not by the pinned key.
            await self._space_repo.save(refreshed)
            await self._space_repo.mark_config_authority(space_id)
        # The owner's GFS list (migration 0093) is where every member will
        # publish, so it is the OWNER household's alone on every household:
        # ``save`` never writes it, and it is taken only when the owner
        # household signed it (whoever relays it) and it is newer than ours.
        # The owner derives its own list locally and takes none from outside.
        if existing.owner_instance_id != own_instance_id:
            await apply_gfs_servers_from_metadata(
                self._space_repo,
                space_id,
                meta=meta,
                owner_instance_id=existing.owner_instance_id,
            )
            # The owner's ownership statement (migration 0093), kept so we
            # relay it in our own snapshots — only the owner's, and only for
            # the authority key we pin.
            await apply_owner_statement_from_metadata(
                self._space_repo,
                space_id,
                meta={**meta, "identity_public_key": existing.identity_public_key},
                owner_instance_id=existing.owner_instance_id,
                authority_key_epoch=existing.authority_key_epoch,
            )
        if (
            is_owner
            and existing.owner_instance_id != own_instance_id
            and refreshed.owner_username
            and refreshed.owner_username != existing.owner_username
        ):
            # The HOST says ownership moved (transfer_ownership). ``save``
            # never rewrites the owner columns, so record it here, and forget
            # the owner seat (migration 0070) — the host's next roster
            # snapshot names the new owner. Only from the host itself: a
            # seed holder's signed config can't move ownership.
            await self._space_repo.record_owner_change(
                space_id, refreshed.owner_username
            )
        if (
            is_owner
            and existing.features.delegated_admin_authority
            and not refreshed.features.delegated_admin_authority
            and existing.owner_instance_id != own_instance_id
        ):
            # The owner itself turned delegation off: this household may no
            # longer sign for the space. The owner also rotates the key
            # (v_44), but drop our copy now rather than keep a seed nobody
            # authorizes. (Only on the owner's word — a co-admin's signed
            # snapshot must not be able to strip another admin's seed.)
            await self._space_repo.clear_space_seed(space_id)
        # Followers re-read the stored row — after the seed above is gone, so
        # none of them sees a seat this household no longer holds.
        await self._bus.publish(SpaceFeaturesApplied(space_id=space_id))
        # A cover / icon change ships the new image in ``space_meta``; land
        # it (validated) now that the change itself passed every gate above,
        # so an out-of-order older change can never roll the picture back.
        await apply_space_images_from_config_change(
            space_id,
            meta=meta,
            previous=existing,
            cover_repo=self._space_cover_repo,
            icon_repo=self._space_icon_repo,
            sender_caps=functools.partial(
                sender_caps_space_images, self._federation_service, event.from_instance
            ),
        )
        # Record the author of the edit we just applied so a later
        # equal-sequence edit can deterministically tie-break (v_24 LWW).
        if incoming_author:
            await self._space_repo.set_config_author(space_id, incoming_author)

    async def _on_space_member_profile_updated(
        self,
        event: FederationEvent,
    ) -> None:
        p = event.payload
        space_id = event.space_id or str(p.get("space_id") or "")
        user_id = str(p.get("user_id") or "")
        if not space_id or not user_id:
            return
        # SECURITY: a member's per-space display name / picture may only be
        # updated by the household that member is seated on. The seat is
        # looked up in our OWN roster mirror under the §24.11-authenticated
        # ``from_instance`` — never a payload field — so it only exists when
        # ``user_id`` is a live member of this space on the SENDER's
        # household. A local member, a member of another household, a
        # removed member, or an unknown user has no such seat: drop.
        seat = None
        if self._space_remote_member_repo is not None and event.from_instance:
            seat = await self._space_remote_member_repo.get(
                space_id,
                event.from_instance,
                user_id,
            )
        if seat is None:
            log.info(
                "SPACE_MEMBER_PROFILE_UPDATED for %s in %s from %s: no member "
                "seat on the sending household — dropping",
                user_id,
                space_id,
                event.from_instance,
            )
            return
        member = await self._space_repo.get_member(space_id, user_id)
        if member is None:
            # Unknown member on this side — skip silently; a membership
            # event will catch up eventually.
            return
        # A peer's hash is only ever a fallback for "no / rejected bytes" —
        # never stored unless it is in our own 16-hex format (it lands in
        # ``…/picture?v=`` URLs).
        picture_hash = clean_picture_hash(p.get("picture_hash"))
        bytes_b64 = p.get("picture_webp_base64")
        if bytes_b64 and self._profile_picture_repo is not None:
            try:
                webp, local_hash = await reencode_peer_picture(bytes_b64)
                await self._profile_picture_repo.set_member_picture(
                    space_id,
                    user_id,
                    bytes_webp=webp,
                    hash=local_hash,
                    width=PROFILE_PICTURE_MAX_DIMENSION,
                    height=PROFILE_PICTURE_MAX_DIMENSION,
                )
                picture_hash = local_hash
            except Exception as exc:  # pragma: no cover — defensive
                log.warning(
                    "SPACE_MEMBER_PROFILE_UPDATED: bad blob for %s in %s: %s",
                    user_id,
                    space_id,
                    exc,
                    exc_info=True,
                )
        if (
            "picture_hash" in p
            and p["picture_hash"] is None
            and not bytes_b64
            and self._profile_picture_repo is not None
        ):
            # An explicit reset (``picture_hash: null``, no bytes) leaves no
            # picture behind — like the local reset
            # (``SpaceService.clear_member_picture``) — so "no hash" honestly
            # means "no picture": the v_58 §25.6 ``members`` record tells
            # co-members exactly that, and they drop their copy. A
            # display-name-only update or undecodable bytes is no reset.
            await self._profile_picture_repo.clear_member_picture(space_id, user_id)
        await self._space_repo.set_member_profile(
            space_id,
            user_id,
            space_display_name=p.get("space_display_name"),
            picture_hash=picture_hash,
        )
        await self._bus.publish(
            SpaceMemberProfileUpdated(
                space_id=space_id,
                user_id=user_id,
                space_display_name=p.get("space_display_name"),
                picture_hash=picture_hash,
                origin_instance_id=event.from_instance,
            )
        )

    # ── User-profile handlers ──────────────────────────────────────────

    async def _on_users_sync(self, event: FederationEvent) -> None:
        """Import a peer's full user roster.

        Each user is guarded on its own: the batch is a snapshot, so one
        unusable entry must never drop the tail of the envelope. Failures are
        logged at WARNING rather than swallowed — a silently-eaten
        ``IntegrityError`` here is exactly what hid the repaired-user_id
        collision (migration 0049) for a full release.
        """
        users = event.payload.get("users") or []
        if not isinstance(users, list):
            return
        for u in users:
            try:
                accepted = await self._upsert_remote_user(
                    event.from_instance, u, sent_at=event.timestamp
                )
                # ``status`` rides the snapshot so a peer's current status
                # shows right after pairing. Absent key (older sender) =
                # leave the cached status as is; ``null`` = clear.
                if accepted and "status" in u:
                    await self._apply_synced_status(str(u["user_id"]), u["status"])
            except Exception as exc:
                log.warning(
                    "USERS_SYNC: skipping user %r from %s: %s",
                    (u or {}).get("username") if isinstance(u, dict) else u,
                    event.from_instance,
                    exc,
                    exc_info=True,
                )
        if event.payload.get("complete") is True:
            as_of = _parse_utc(event.payload.get("as_of"))
            if as_of is not None:
                await self._drop_unnamed_remote_users(event.from_instance, users, as_of)

    async def _drop_unnamed_remote_users(
        self, instance_id: str, users: list, as_of: datetime
    ) -> None:
        """A complete snapshot names every member of ``instance_id`` we may
        see: one we hold that it leaves out was removed, or hidden from us
        — both mean ``USER_REMOVED`` (which we may have missed while away).

        Only rows homed on the sender (``list_remote_for_instance``), so a
        household can only ever drop its own people. A user who moved out
        to another household is left alone: their old row is a forwarding
        pointer, not a member. Only a snapshot marked ``complete`` with an
        ``as_of`` counts — an older sender's carries neither and drops
        nobody.

        A snapshot can wait in a queue while a newer ``USER_UPDATED``
        (a member created, reactivated or shown again) overtakes it: a row
        written from an envelope the sender sent after the snapshot's
        ``as_of`` is kept. Both times are the sender's clock (``synced_at``
        holds the envelope timestamp), so no skew allowance is needed.
        """
        named = {str(u.get("user_id")) for u in users if isinstance(u, dict)}
        for remote in await self._user_repo.list_remote_for_instance(instance_id):
            if remote.user_id in named:
                continue
            synced = _parse_utc(remote.synced_at)
            if synced is not None and synced > as_of:
                continue
            if await self._user_repo.get_move_link(remote.user_id) is not None:
                continue
            log.info(
                "USERS_SYNC: %s no longer names user %s — removing",
                instance_id,
                remote.user_id,
            )
            await self._remove_remote_user(remote.user_id)

    async def _on_user_updated(self, event: FederationEvent) -> None:
        await self._upsert_remote_user(
            event.from_instance, event.payload, sent_at=event.timestamp
        )

    async def _on_user_removed(self, event: FederationEvent) -> None:
        """Mark a remote user as deprovisioned + cascade-purge their content.

        Two layers of effect:

        * **Deprovision**: the ``remote_users`` row stays so historical
          posts / comments keep resolving to a display name, but the
          ``deprovisioned_at`` flag filters the user out of member
          lists and autocomplete via
          ``list_remote_for_instance``. The §24.11 receiver-side
          filter also keys off this flag to drop future user-scoped
          envelopes from the same user (even ones that arrive via
          mesh relay).
        * **Cascade purge**: every moment, highlight, and DM
          conversation involving this user is hard-deleted. Matches
          the "hide = remove" semantic the SPA copy promises in
          ConnectionDetail — forward-only would leave orphan content
          from a user who just disappeared from the household view.
        """
        user_id = str(event.payload.get("user_id") or "")
        if not user_id:
            return
        # Only the user's home household may remove them — never a local
        # member, another household's user, or an id we have never seen.
        if not await self._dm_scope.sent_from(event, user_id):
            refuse(event, "user is not homed on the sending household", user=user_id)
            return
        log.info("USER_REMOVED: flagging remote user %s as deprovisioned", user_id)
        await self._remove_remote_user(user_id)

    async def _remove_remote_user(self, user_id: str) -> None:
        """Deprovision a remote user and purge their content here — the
        effect of ``USER_REMOVED``, also applied to a member a complete
        ``USERS_SYNC`` no longer names. The caller checked the user is
        homed on the sending household."""
        await self._user_repo.mark_remote_deprovisioned(user_id)

        if self._moment_repo is not None:
            try:
                n = await self._moment_repo.delete_by_author(user_id)
                if n:
                    log.info(
                        "USER_REMOVED cascade: purged %d moments by %s",
                        n,
                        user_id,
                    )
            except Exception as exc:  # pragma: no cover — defensive
                log.warning(
                    "USER_REMOVED cascade: moment purge failed for %s: %s",
                    user_id,
                    exc,
                    exc_info=True,
                )

        if self._highlight_repo is not None:
            try:
                n = await self._highlight_repo.delete_by_author(user_id)
                if n:
                    log.info(
                        "USER_REMOVED cascade: purged %d highlights by %s",
                        n,
                        user_id,
                    )
            except Exception as exc:  # pragma: no cover — defensive
                log.warning(
                    "USER_REMOVED cascade: highlight purge failed for %s: %s",
                    user_id,
                    exc,
                    exc_info=True,
                )

        try:
            conv_ids = await self._conversation_repo.list_conversations_with_sender(
                user_id,
            )
        except Exception as exc:  # pragma: no cover — defensive
            log.warning(
                "USER_REMOVED cascade: conversation lookup failed for %s: %s",
                user_id,
                exc,
                exc_info=True,
            )
            conv_ids = []
        for conv_id in conv_ids:
            conv = await self._conversation_repo.get(conv_id)
            if (
                conv is not None
                and conv.type is ConversationType.GROUP_DM
                and self._groups is not None
            ):
                # A group is everyone's, not the departed user's: clear
                # their messages, and (on its authority) their seat.
                await self._groups.remove_departed_user(conv_id, user_id)
                continue
            try:
                await self._conversation_repo.hard_delete(conv_id)
            except Exception as exc:  # pragma: no cover — defensive
                log.warning(
                    "USER_REMOVED cascade: hard_delete(%s) failed: %s",
                    conv_id,
                    exc,
                    exc_info=True,
                )
        if conv_ids:
            log.info(
                "USER_REMOVED cascade: purged %d conversations involving %s",
                len(conv_ids),
                user_id,
            )

    async def _on_user_status_updated(self, event: FederationEvent) -> None:
        p = event.payload
        user_id = str(p.get("user_id") or "")
        if not user_id:
            return
        if not await self._dm_scope.sent_from(event, user_id):
            refuse(event, "user is not homed on the sending household", user=user_id)
            return
        status: UserStatus | None
        if p.get("status_cleared"):
            status = None
        else:
            try:
                status = _status_from_wire(p)
            except ValueError as exc:
                refuse(event, f"invalid status: {exc}", user=user_id)
                return
        # Cache it on the ``remote_users`` row so ``GET /api/friends`` can
        # show it after a reload, not just on the live WS frame.
        await self._user_repo.set_remote_status(
            user_id, status.to_json() if status is not None else None
        )
        await self._bus.publish(UserStatusChanged(user_id=user_id, status=status))

    async def _apply_synced_status(self, user_id: str, raw: object) -> None:
        """Land the ``status`` of a ``USERS_SYNC`` entry whose user the
        upsert just accepted (so it is homed on the sender).

        ``None`` clears the cached status; an object is checked with the same
        caps as ``USER_STATUS_UPDATED``. A malformed or over-cap status is
        refused (WARNING) and leaves the cached one as is — the rest of the
        entry already landed. One already past its deadline is stored as a
        clear, never resurrected.
        """
        status: UserStatus | None
        if raw is None:
            status = None
        elif isinstance(raw, dict):
            try:
                status = _status_from_wire(raw)
            except ValueError as exc:
                log.warning(
                    "USERS_SYNC: invalid status for %s refused: %s", user_id, exc
                )
                return
            if status is not None and status.is_expired(datetime.now(UTC)):
                status = None
        else:
            log.warning("USERS_SYNC: non-object status for %s refused", user_id)
            return
        await self._user_repo.set_remote_status(
            user_id, status.to_json() if status is not None else None
        )
        await self._bus.publish(UserStatusChanged(user_id=user_id, status=status))

    # ── Highlight handlers ─────────────────────────────────────────────────

    async def _on_highlight_created(self, event: FederationEvent) -> None:
        """Land a remote ``HIGHLIGHT_CREATED`` envelope.

        Persists the parent ``Highlight`` row (or upserts an existing one
        with refreshed audience/expiry) plus the first frame, then
        republishes :class:`HighlightFrameAdded` so :class:`RealtimeService`
        can fan a ``highlight.frame_added`` WS frame to local viewers.

        Authority check: the envelope's signed sender (``from_instance``)
        must equal the home instance of the payload's
        ``author_user_id`` — peers can't impersonate highlights from
        someone else's instance. The upsert is by id, so an id we already
        store must belong to that same author, and the frame id must not
        belong to another highlight (see :meth:`_highlight_write_binds`).
        """
        if self._highlight_repo is None:
            return
        p = event.payload
        highlight = self._highlight_from_payload(p)
        if highlight is None:
            log.debug("HIGHLIGHT_CREATED missing required field: %s", p)
            return
        if not await self._authority_matches(
            event.from_instance, highlight.author_user_id
        ):
            log.warning(
                "HIGHLIGHT_CREATED authority mismatch: envelope from %s, "
                "author %s lives elsewhere — dropped",
                event.from_instance,
                highlight.author_user_id,
            )
            return
        frame = self._frame_from_payload(highlight.id, p)
        if not await self._highlight_write_binds(event, highlight, frame):
            return
        applied = await self._highlight_audience_in_order(event, highlight)
        if applied is None:
            return
        await self._highlight_repo.save_highlight(applied)
        if frame is not None:
            await self._highlight_repo.save_frame(frame)
            await self._publish_frame_added(applied, frame, is_first=True, p=p)

    async def _highlight_audience_in_order(
        self, event: FederationEvent, highlight: Highlight
    ) -> Highlight | None:
        """v_70: the highlight row to store for a CREATED (or a lazily
        created parent), ordered by the author's ``occurred_at``.

        ``None`` — refuse the envelope — when it is no newer than a removal
        we applied (a frame still in flight when the author took the
        highlight away from this household must not bring it back). An
        envelope older than the newest audience we applied keeps the stored
        audience (a re-sent older slice must not roll it back). Otherwise
        the envelope's audience is stamped as the newest. An envelope
        without a parseable ``occurred_at`` is ordered against nothing,
        except that it never outlives a recorded removal.
        """
        if self._highlight_repo is None:  # pragma: no cover — callers gate
            return None
        at = _occurred_at(event.payload)
        stamp = await self._highlight_repo.get_stamp(highlight.id)
        if stamp is not None and stamp.author_user_id != highlight.author_user_id:
            # The id is stamped for another author (it outlives the row
            # ``_highlight_write_binds`` checks against) — never theirs.
            log.warning(
                "%s from %s: highlight id %s is stamped for another author — refusing",
                event.event_type,
                event.from_instance,
                highlight.id,
            )
            return None
        if stamp is not None and stamp.removed_at is not None:
            removed = _parse_stamp(stamp.removed_at)
            if at is None or removed is None or at <= removed:
                log.info(
                    "%s from %s for highlight %s: no newer than its removal "
                    "here — refused",
                    event.event_type,
                    event.from_instance,
                    highlight.id,
                )
                return None
        if at is None:
            return highlight
        applied_at = (
            _parse_stamp(stamp.audience_at)
            if stamp is not None and stamp.audience_at is not None
            else None
        )
        if applied_at is not None and at < applied_at:
            stored = await self._highlight_repo.get_highlight(highlight.id)
            if stored is None:
                return None
            return replace(
                highlight,
                audience_kind=stored.audience_kind,
                audience=stored.audience,
            )
        await self._highlight_repo.stamp_audience(
            highlight.id,
            highlight.author_user_id,
            at.astimezone(UTC).isoformat(),
            highlight.expires_at or "",
        )
        return highlight

    async def _highlight_write_binds(
        self,
        event: FederationEvent,
        highlight: Highlight | None,
        frame: HighlightFrame | None,
    ) -> bool:
        """The by-id upserts may only touch rows that are already the sender's.

        ``save_highlight`` / ``save_frame`` upsert on the bare id the payload
        names, so the id alone must not reach a row that belongs to someone
        else: a stored highlight with that id must have the same author, and
        a stored frame with that id must already hang off the same highlight.
        Refusals are logged at WARNING and change nothing.
        """
        if self._highlight_repo is None:  # pragma: no cover — callers gate
            return False
        reason: str | None = None
        if highlight is not None:
            stored = await self._highlight_repo.get_highlight(highlight.id)
            if stored is not None and stored.author_user_id != (
                highlight.author_user_id
            ):
                reason = "highlight id belongs to another author"
        if reason is None and frame is not None:
            stored_frame = await self._highlight_repo.get_frame(frame.id)
            if stored_frame is not None and stored_frame.highlight_id != (
                frame.highlight_id
            ):
                reason = "frame id belongs to another highlight"
        if reason is None:
            return True
        log.warning(
            "%s from %s: %s (highlight=%s frame=%s) — refusing",
            event.event_type,
            event.from_instance,
            reason,
            highlight.id if highlight is not None else None,
            frame.id if frame is not None else None,
        )
        return False

    async def _on_highlight_frame_appended(self, event: FederationEvent) -> None:
        """Append a frame to an existing remote highlight.

        We expect the ``HIGHLIGHT_CREATED`` envelope to have arrived first —
        if the parent highlight is missing locally (out-of-order delivery
        or pruned by retention), we lazily upsert it from the same
        payload, since every frame envelope carries the routing fields
        the parent needs.
        """
        if self._highlight_repo is None:
            return
        p = event.payload
        highlight_id = str(p.get("highlight_id") or "")
        if not highlight_id:
            log.debug("HIGHLIGHT_FRAME_APPENDED missing highlight_id: %s", p)
            return
        highlight = await self._highlight_repo.get_highlight(highlight_id)
        lazy_parent = highlight is None
        if highlight is None:
            highlight = self._highlight_from_payload(p)
            if highlight is None:
                log.debug(
                    "HIGHLIGHT_FRAME_APPENDED for unknown highlight_id %s and no "
                    "fallback metadata — dropped",
                    highlight_id,
                )
                return
            if not await self._authority_matches(
                event.from_instance, highlight.author_user_id
            ):
                log.warning(
                    "HIGHLIGHT_FRAME_APPENDED authority mismatch (lazy parent): "
                    "envelope from %s, author %s lives elsewhere — dropped",
                    event.from_instance,
                    highlight.author_user_id,
                )
                return
        else:
            if not await self._authority_matches(
                event.from_instance, highlight.author_user_id
            ):
                log.warning(
                    "HIGHLIGHT_FRAME_APPENDED authority mismatch: envelope from "
                    "%s, highlight author %s lives elsewhere — dropped",
                    event.from_instance,
                    highlight.author_user_id,
                )
                return
        frame = self._frame_from_payload(highlight.id, p)
        if frame is None:
            log.debug("HIGHLIGHT_FRAME_APPENDED missing frame fields: %s", p)
            return
        # Bind before any write: a lazily-created parent must not land when
        # the frame id it carries belongs to another highlight.
        if not await self._highlight_write_binds(event, None, frame):
            return
        if lazy_parent:
            parent = await self._highlight_audience_in_order(event, highlight)
            if parent is None:
                return
            highlight = parent
            await self._highlight_repo.save_highlight(highlight)
        await self._highlight_repo.save_frame(frame)
        await self._publish_frame_added(highlight, frame, is_first=False, p=p)

    async def _on_highlight_frame_deleted(self, event: FederationEvent) -> None:
        if self._highlight_repo is None:
            return
        p = event.payload
        frame_id = str(p.get("frame_id") or "")
        if not frame_id:
            return
        # Bind to the stored frame: its own parent highlight's author must
        # live on the sender. A frame we don't hold is nothing to delete.
        frame = await self._highlight_repo.get_frame(frame_id)
        if frame is None:
            return
        highlight = await self._highlight_repo.get_highlight(frame.highlight_id)
        if highlight is None or not await self._authority_matches(
            event.from_instance, highlight.author_user_id
        ):
            log.warning(
                "HIGHLIGHT_FRAME_DELETED from %s: frame %s is not the "
                "sender's — refusing",
                event.from_instance,
                frame_id,
            )
            return
        await self._highlight_repo.delete_frame(frame_id)
        await self._bus.publish(
            HighlightFrameRemoved(
                highlight_id=highlight.id,
                frame_id=frame_id,
                author_user_id=highlight.author_user_id,
                audience_kind=highlight.audience_kind.value,
                audience=highlight.audience,
            )
        )

    async def _on_highlight_deleted(self, event: FederationEvent) -> None:
        if self._highlight_repo is None:
            return
        p = event.payload
        highlight_id = str(p.get("highlight_id") or "")
        if not highlight_id:
            return
        highlight = await self._highlight_repo.get_highlight(highlight_id)
        if highlight is None:
            await self._remember_unheld_removal(event, highlight_id)
            return
        if not await self._authority_matches(
            event.from_instance, highlight.author_user_id
        ):
            log.warning("HIGHLIGHT_DELETED authority mismatch: dropped")
            return
        # v_70: a removal older than the newest audience we applied was
        # overtaken (the author narrowed, then widened again) — stale.
        at = _occurred_at(p)
        stamp = await self._highlight_repo.get_stamp(highlight_id)
        applied_at = (
            _parse_stamp(stamp.audience_at)
            if stamp is not None and stamp.audience_at is not None
            else None
        )
        if at is not None and applied_at is not None and at < applied_at:
            log.info(
                "HIGHLIGHT_DELETED from %s for highlight %s: older than its "
                "audience here — refused",
                event.from_instance,
                highlight_id,
            )
            return
        await self._highlight_repo.delete_highlight(highlight_id)
        if at is not None:
            # Remembered until the highlight would have expired, so an
            # envelope sent before this removal can't recreate it.
            await self._highlight_repo.stamp_removed(
                highlight_id,
                highlight.author_user_id,
                at.astimezone(UTC).isoformat(),
                highlight.expires_at or "",
            )
        await self._bus.publish(
            HighlightRemoved(
                highlight_id=highlight_id,
                author_user_id=highlight.author_user_id,
                audience_kind=highlight.audience_kind.value,
                audience=highlight.audience,
            )
        )

    async def _remember_unheld_removal(
        self, event: FederationEvent, highlight_id: str
    ) -> None:
        """v_70: a removal for a highlight we don't hold yet — its CREATED
        is still on the way (queued or in flight). Remember it, so that
        envelope is refused when it lands. Only from the author's own
        household, and only until the expiry the removal names — capped at
        the longest retention, so a made-up id can't pin a row for long."""
        if self._highlight_repo is None:  # pragma: no cover — callers gate
            return
        p = event.payload
        author = str(p.get("author_user_id") or "")
        at = _occurred_at(p)
        expires = _parse_stamp(p.get("expires_at"))
        if not author or at is None or expires is None:
            return
        if not await self._authority_matches(event.from_instance, author):
            return
        stamp = await self._highlight_repo.get_stamp(highlight_id)
        if stamp is not None and stamp.author_user_id != author:
            return
        latest = datetime.now(UTC) + timedelta(days=HIGHLIGHT_STAMP_MAX_DAYS)
        await self._highlight_repo.stamp_removed(
            highlight_id,
            author,
            at.astimezone(UTC).isoformat(),
            min(expires, latest).astimezone(UTC).isoformat(),
        )

    # ── Highlight back-channel handlers ────────────────────────────────────

    def attach_highlight_audience(self, audience: HighlightAudienceCheck) -> None:
        """Wire the fan-out rule a remote view / reaction is checked
        against (``HighlightFederationOutbound.reaches``)."""
        self._highlight_audience = audience

    async def _on_highlight_frame_viewed(self, event: FederationEvent) -> None:
        """A remote viewer marked one of *our* author's frames as seen.

        Persists the row in ``highlight_frame_views`` and republishes
        :class:`HighlightFrameViewed` so the realtime layer pushes the
        view-count update to the author's WS sessions.
        """
        if self._highlight_repo is None:
            return
        p = event.payload
        highlight_id = str(p.get("highlight_id") or "")
        frame_id = str(p.get("frame_id") or "")
        viewer_user_id = str(p.get("viewer_user_id") or "")
        if not (highlight_id and frame_id and viewer_user_id):
            return
        highlight = await self._local_frame_reply_target(
            event, highlight_id, frame_id, viewer_user_id
        )
        if highlight is None:
            return
        if not await self._highlight_repo.mark_viewed(frame_id, viewer_user_id):
            return  # a repeat receipt (an older viewer household sends one per view)
        await self._bus.publish(
            HighlightFrameViewed(
                highlight_id=highlight.id,
                frame_id=frame_id,
                viewer_user_id=viewer_user_id,
                author_user_id=highlight.author_user_id,
            )
        )

    async def _local_frame_reply_target(
        self,
        event: FederationEvent,
        highlight_id: str,
        frame_id: str,
        actor_user_id: str,
    ) -> Highlight | None:
        """Return our author's highlight iff the sender may reply on ``frame_id``.

        Views and reactions are unicast to the author's home
        (``HighlightFederationOutbound._on_frame_viewed`` /
        ``_on_reaction_changed``), so a reply is honoured only when all of
        these hold — otherwise it is dropped with a WARNING:

        * ``actor_user_id``'s home household is the sending household. An
          unknown user, a local member and another household's user are
          all refused;
        * the frame exists here and hangs off ``highlight_id``;
        * that highlight is authored by one of *our* users;
        * it reached that user: their household is in the audience (a
          ``users`` audience names them), the author is not hidden from it
          and no guardian block covers it
          (``HighlightFederationOutbound.reaches``).

        The caller publishes the stored author, never the payload's.
        """
        if self._highlight_repo is None:  # pragma: no cover — callers gate
            return None
        reason: str | None = None
        highlight: Highlight | None = None
        home = await self._user_repo.get_instance_for_user(actor_user_id)
        if home is None or home != event.from_instance:
            reason = "user does not belong to the sending household"
        else:
            frame = await self._highlight_repo.get_frame(frame_id)
            if frame is None or frame.highlight_id != highlight_id:
                reason = "frame is not part of that highlight here"
            else:
                highlight = await self._highlight_repo.get_highlight(highlight_id)
                if highlight is None or (
                    await self._user_repo.get_by_user_id(highlight.author_user_id)
                    is None
                ):
                    reason = "frame is not authored here"
                elif (
                    self._highlight_audience is not None
                    and not await self._highlight_audience.reaches(
                        highlight,
                        instance_id=event.from_instance,
                        user_id=actor_user_id,
                    )
                ):
                    # Honest households only send these for readers of the
                    # highlight; anything else is a forged view / reaction.
                    reason = "user is not in the highlight's audience"
        if reason is None:
            return highlight
        log.warning(
            "%s from %s: %s (highlight=%s frame=%s user=%s) — refusing",
            event.event_type,
            event.from_instance,
            reason,
            highlight_id,
            frame_id,
            actor_user_id,
        )
        return None

    async def _on_highlight_frame_reacted(self, event: FederationEvent) -> None:
        await self._handle_reaction_envelope(event, removed=False)

    async def _on_highlight_frame_reaction_removed(
        self,
        event: FederationEvent,
    ) -> None:
        await self._handle_reaction_envelope(event, removed=True)

    async def _handle_reaction_envelope(
        self,
        event: FederationEvent,
        *,
        removed: bool,
    ) -> None:
        if self._highlight_repo is None:
            return
        p = event.payload
        highlight_id = str(p.get("highlight_id") or "")
        frame_id = str(p.get("frame_id") or "")
        reactor_user_id = str(p.get("reactor_user_id") or "")
        emoji = None if removed else (p.get("emoji") or None)
        if not (highlight_id and frame_id and reactor_user_id):
            return
        highlight = await self._local_frame_reply_target(
            event, highlight_id, frame_id, reactor_user_id
        )
        if highlight is None:
            return
        if removed or emoji is None:
            await self._highlight_repo.clear_reaction(frame_id, reactor_user_id)
            published_emoji: str | None = None
        else:
            await self._highlight_repo.set_reaction(frame_id, reactor_user_id, emoji)
            published_emoji = emoji
        await self._bus.publish(
            HighlightFrameReactionChanged(
                highlight_id=highlight.id,
                frame_id=frame_id,
                reactor_user_id=reactor_user_id,
                author_user_id=highlight.author_user_id,
                emoji=published_emoji,
            )
        )

    # ── Momentum handlers ──────────────────────────────────────────────

    async def _on_moment_created(self, event: FederationEvent) -> None:
        """Land a remote moment and fire :class:`MomentCreated`.

        Authority check: the envelope's signed sender (``from_instance``)
        must equal the home of ``payload.author_user_id`` for a top-level
        post. The relay (up to ``MOMENT_MAX_HOPS``, bounded by the signed
        reach) re-broadcasts the *original* envelope, so
        when the relay path is in play the receiver verifies against
        ``payload.origin_instance_id`` instead — that's the only field
        that pins the original sender across hops.
        """
        if self._moment_repo is None:
            return
        p = event.payload
        moment_id = str(p.get("moment_id") or "")
        author_user_id = str(p.get("author_user_id") or "")
        origin_instance_id = str(p.get("origin_instance_id") or "")
        if not (moment_id and author_user_id and origin_instance_id):
            log.debug("MOMENT_CREATED missing required fields: %s", p)
            return
        if self._moment_id_refused(event, moment_id, author_user_id):
            return
        admitted = self._moment_reach_admitted(event, origin_instance_id)
        if admitted is None:
            return
        reach, hop_count = admitted
        if not await self._moment_authority_matches(
            event.from_instance,
            origin_instance_id,
            author_user_id,
        ):
            log.warning("MOMENT_CREATED authority mismatch — dropped")
            return
        if not await self._moment_origin_verified(event, origin_instance_id):
            return
        if not await self._moment_row_binds(
            event, moment_id, author_user_id, origin_instance_id
        ):
            return
        if await self._moment_create_is_stale(event, moment_id):
            return
        # §Momentum-relay-policy: drop banned-source / open-report
        # envelopes before either persist or relay.
        if self._relay_policy is not None and not await self._relay_policy.allow_relay(
            source_instance_id=event.from_instance,
            author_user_id=author_user_id,
            target_id=moment_id,
        ):
            log.info(
                "MOMENT_CREATED dropped by relay policy: from=%s moment=%s",
                event.from_instance,
                moment_id,
            )
            return
        # Only a local media reference is stored — a peer's third-party
        # URL would be an ``<img src>`` leaking every viewer's IP.
        moment_media_url = verbatim_local_media_ref(p.get("media_url"))
        media_type = p.get("media_type") if moment_media_url is not None else None
        if media_type not in ("image", "video", None):
            media_type = None
        # ``hop_count`` (clamped in :meth:`_moment_reach_admitted`) is outside
        # the origin signature and each relay bumps it: a copy not sent by
        # its origin is at least 2 hops away whatever it claims — kept out of
        # a protected account's circle (§CP.R) and the viewers' ``max_hops``.
        # The relay below still gets the payload as it came.
        created_at = str(p.get("occurred_at") or _now_iso())
        moment = Moment(
            id=moment_id,
            author_user_id=author_user_id,
            content=str(p.get("content") or ""),
            media_url=moment_media_url,
            media_type=media_type,
            duration_ms=(
                int(p["duration_ms"]) if p.get("duration_ms") is not None else None
            ),
            parent_moment_id=p.get("parent_moment_id"),
            origin_instance_id=origin_instance_id,
            created_at=created_at,
            # v_65: kept at most 30 days whatever the author signed.
            expires_at=clamp_moment_expiry(
                created_at, str(p.get("expires_at") or _now_iso())
            ),
            hop_count=hop_count,
            received_via="household",
            reach=reach,
        )
        # §Momentum-relay-policy pure-pass-through: skip the local
        # persist when no local user can see the row (under their
        # max_hops + block list). The relay still runs below — this
        # instance acts as a transparent forwarder.
        wants_local = await self._moment_repo.has_visible_recipient(
            author_user_id=author_user_id,
            hop_count=hop_count,
        )
        parent_author_user_id: str | None = None
        # In a mesh one copy arrives per relaying neighbour. Only the first
        # is stored and announced; a later one only lowers the stored hop
        # count (which local viewers' ``max_hops`` admit it) when it comes
        # from closer to the origin. Every copy still reaches the relay
        # below, whose seen-map decides what goes on.
        held = await self._moment_repo.get(moment_id) if wants_local else None
        if held is not None:
            if hop_count < held.hop_count:
                await self._moment_repo.save(moment)
            await self._keep_reaction_route(event, moment)
        elif wants_local:
            await self._moment_repo.save(moment)
            await self._keep_reaction_route(event, moment)
            # Look up the parent's author so the local notification
            # handler can ping them when the inbound moment is a reply.
            if moment.parent_moment_id is not None:
                parent = await self._moment_repo.get(moment.parent_moment_id)
                if parent is not None:
                    parent_author_user_id = parent.author_user_id
            # Bus republish so the realtime layer + downstream
            # listeners see the same shape they'd see on a local
            # write.
            await self._bus.publish(
                MomentCreated(
                    moment_id=moment.id,
                    author_user_id=moment.author_user_id,
                    content=moment.content,
                    media_url=moment.media_url,
                    media_type=moment.media_type,
                    duration_ms=moment.duration_ms,
                    parent_moment_id=moment.parent_moment_id,
                    parent_author_user_id=parent_author_user_id,
                    origin_instance_id=moment.origin_instance_id,
                    expires_at=moment.expires_at,
                    hop_count=moment.hop_count,
                    reach=moment.effective_reach,
                )
            )
        # Relay (up to ``MOMENT_MAX_HOPS``, bounded by the signed reach):
        # forward to the rest of *our* paired peers. The
        # outbound's bus subscriber would skip this event (author isn't
        # local), so the relay must be triggered explicitly here. Runs
        # whether or not we persisted locally — the no-redistribute
        # guard inside ``relay_inbound`` is layered on top.
        await self._maybe_relay(
            event_type=event.event_type,
            payload=p,
            from_instance=event.from_instance,
        )

    async def _keep_reaction_route(
        self, event: FederationEvent, moment: Moment
    ) -> None:
        """v_67: keep how a reaction gets back to this relayed moment's
        origin — the router keeps the complete routes of the first copies
        from distinct neighbours (#1178 F13: a closer-claimed copy never
        displaces one, since ``hop_count`` is outside the origin
        signature)."""
        router = self._moment_reaction_router
        if router is None:
            return
        await router.keep_route_from_create(
            moment.id,
            event.payload,
            from_instance=event.from_instance,
            origin_instance_id=moment.origin_instance_id,
            hop_count=moment.hop_count,
        )

    async def _on_moment_deleted(self, event: FederationEvent) -> None:
        if self._moment_repo is None:
            return
        p = event.payload
        moment_id = str(p.get("moment_id") or "")
        author_user_id = str(p.get("author_user_id") or "")
        origin_instance_id = str(p.get("origin_instance_id") or "")
        if not (moment_id and author_user_id and origin_instance_id):
            return
        # A delete for a bound id naming anybody but its author is not
        # remembered — it would otherwise refuse the real moment's create.
        if self._moment_id_refused(event, moment_id, author_user_id):
            return
        # v_96: a delete carries its moment's reach, signed like the create.
        admitted = self._moment_reach_admitted(event, origin_instance_id)
        if admitted is None:
            return
        _reach, hop = admitted
        if not await self._moment_authority_matches(
            event.from_instance,
            origin_instance_id,
            author_user_id,
        ):
            log.warning("MOMENT_DELETED authority mismatch — dropped")
            return
        if not await self._moment_origin_verified(event, origin_instance_id):
            return
        if not await self._moment_row_binds(
            event, moment_id, author_user_id, origin_instance_id
        ):
            return
        # Deletes stick: the row stays as a tombstone until the moment
        # expires, so a replayed create is refused. A moment we never
        # stored (the delete outran its create on another relay path) is
        # held the same way, for the longest a moment can live (30 days).
        # v_96: the tombstone keeps the (clamped) hop this copy came at, so a
        # far copy landing first — at a hop it can't be relayed from — never
        # suppresses the genuine closer one (``CLOSER``, relayed on). Since
        # the stored hop only goes down, one delete is relayed at most
        # MOMENT_MAX_HOPS − 1 times here, and a replay at the same or a
        # higher hop still stops.
        outcome = await self._moment_repo.tombstone(
            moment_id,
            author_user_id=author_user_id,
            origin_instance_id=origin_instance_id,
            expires_at=(
                datetime.now(UTC) + timedelta(days=MOMENT_MAX_LIFETIME_DAYS)
            ).isoformat(),
            hop_count=hop,
        )
        if outcome is MomentTombstone.REMOVED:
            await self._bus.publish(
                MomentDeleted(
                    moment_id=moment_id,
                    author_user_id=author_user_id,
                    origin_instance_id=origin_instance_id,
                )
            )
        if not outcome.changed:
            # v_65: a delete already held here changes nothing, so it goes
            # no further — a replayed delete can't re-flood the mesh for
            # the month its tombstone lives. A new one travels on so
            # households that hold the moment apply it too.
            log.debug("MOMENT_DELETED for %s already held — not relayed", moment_id)
            return
        await self._maybe_relay(
            event_type=event.event_type,
            payload=p,
            from_instance=event.from_instance,
            # A delete that wiped a moment stored here follows it, free of
            # the author cap (unless its create was capped here).
            removed_here=outcome is MomentTombstone.REMOVED,
        )

    async def _on_moment_reacted(self, event: FederationEvent) -> None:
        await self._handle_moment_reaction(event, removed=False)

    async def _on_moment_reaction_removed(
        self,
        event: FederationEvent,
    ) -> None:
        await self._handle_moment_reaction(event, removed=True)

    async def _handle_moment_reaction(
        self,
        event: FederationEvent,
        *,
        removed: bool,
    ) -> None:
        if self._moment_repo is None:
            return
        p = event.payload
        moment_id = str(p.get("moment_id") or "")
        reactor_user_id = str(p.get("reactor_user_id") or "")
        if not (moment_id and reactor_user_id):
            return
        # Reactions are unicast to the author's home: the reactor must be a
        # user of the sending household, and the moment one authored here.
        # The published author is the stored one, never the payload's.
        reason: str | None = None
        moment = None
        if await self._user_repo.get_instance_for_user(reactor_user_id) != (
            event.from_instance
        ):
            reason = "reactor does not belong to the sending household"
        else:
            moment = await self._moment_repo.get(moment_id)
            if moment is None or (
                await self._user_repo.get_by_user_id(moment.author_user_id) is None
            ):
                reason = "moment is not authored here"
        if reason is not None or moment is None:
            log.warning(
                "%s from %s: %s (moment=%s user=%s) — refusing",
                event.event_type,
                event.from_instance,
                reason,
                moment_id,
                reactor_user_id,
            )
            return
        author_user_id = moment.author_user_id
        emoji = None if removed else (p.get("emoji") or None)
        if emoji is not None and not is_valid_moment_reaction(emoji):
            log.warning(
                "%s from %s: emoji is not one emoji of ≤ %d bytes — refusing"
                " (moment=%s user=%s)",
                event.event_type,
                event.from_instance,
                MOMENT_REACTION_MAX_EMOJI_BYTES,
                moment_id,
                reactor_user_id,
            )
            return
        if removed or emoji is None:
            await self._moment_repo.clear_reaction(moment_id, reactor_user_id)
            published_emoji: str | None = None
        else:
            await self._moment_repo.set_reaction(
                moment_id,
                reactor_user_id,
                emoji,
            )
            published_emoji = emoji
        await self._bus.publish(
            MomentReactionChanged(
                moment_id=moment_id,
                reactor_user_id=reactor_user_id,
                author_user_id=author_user_id,
                emoji=published_emoji,
                # Straight from the reactor's (paired) household.
                received_via="household",
            )
        )

    @staticmethod
    def _moment_id_refused(
        event: FederationEvent, moment_id: str, author_user_id: str
    ) -> bool:
        """An owner-bound moment id (v_36) claimed for another author.

        The stored row binds a moment id to whoever named it here first
        (:meth:`_moment_row_binds`, and a delete's tombstone), so a bound id
        is checked before either: a claim for anyone but the author it
        commits to is neither stored, tombstoned nor relayed. A legacy id
        keeps the first-come rule.
        """
        return owner_bound_id_refused(
            MOMENT_KIND,
            moment_id,
            space_id="",
            owner_user_id=author_user_id,
            context=f"{event.event_type} from {event.from_instance}",
        )

    @staticmethod
    def _moment_reach_admitted(
        event: FederationEvent, origin_instance_id: str
    ) -> tuple[int, int] | None:
        """v_96 — ``(reach, hop)`` of a ``MOMENT_CREATED`` /
        ``MOMENT_DELETED``: the reach it claims
        (:func:`~socialhome.moment_origin.moment_reach_of`) and the hop it
        came at (:func:`~socialhome.moment_origin.moment_hop_of`, clamped to
        ≥ 2 for a relayed copy; a missing hop counts as the lowest it could
        be) — or ``None`` when it is refused: not a reach at all
        (``reach`` outside {2, 4, 5}, or with ``no_relay``), or a copy beyond
        it — its hop, at least 2 for a
        copy not sent by its origin (``hop_count`` is outside the signature),
        above the reach. A refused event is neither stored, tombstoned nor
        relayed. Whether the reach is genuine is the origin signature's
        job (:meth:`_moment_origin_verified`, the v3 / v2 bytes)."""
        p = event.payload
        reach = moment_reach_of(p)
        if reach is None:
            log.warning(
                "%s from %s: invalid reach %r — refusing (moment=%s)",
                event.event_type,
                event.from_instance,
                p.get(REACH_FIELD),
                p.get("moment_id"),
            )
            return None
        hop = moment_hop_of(
            p, from_instance=event.from_instance, origin=origin_instance_id
        )
        if hop is None:
            hop = 1 if event.from_instance == origin_instance_id else 2
        if hop > reach:
            log.warning(
                "%s from %s: hop %d beyond the moment's reach %d — refusing"
                " (moment=%s)",
                event.event_type,
                event.from_instance,
                hop,
                reach,
                p.get("moment_id"),
            )
            return None
        return reach, hop

    async def _moment_authority_matches(
        self,
        from_instance: str,
        origin_instance_id: str,
        author_user_id: str,
    ) -> bool:
        """Origin-vs-relay authority check.

        On a 1-hop direct delivery, ``from_instance == origin_instance_id``
        and ``origin_instance_id`` should be the author's home instance.
        On a relayed copy, ``from_instance != origin_instance_id`` —
        we trust the origin field on the payload as long as the
        author's home instance lookup matches. Unknown authors (the
        ``USER_UPDATED`` envelope hasn't landed yet) fall through and
        accept the row.

        Never accepted, whichever path: a moment whose claimed origin is
        this household, or whose author is one of our own users — those
        only ever originate here.
        """
        own = (
            self._federation_service.own_instance_id
            if self._federation_service is not None
            else ""
        )
        if (own and origin_instance_id == own) or (
            await self._user_repo.get_by_user_id(author_user_id) is not None
        ):
            return False
        # Direct delivery or relay alike: the author must live at the origin
        # when we know where they live.
        try:
            home = await self._user_repo.get_instance_for_user(author_user_id)
        except Exception:  # pragma: no cover — defensive
            log.debug(
                "FederationInboundService._moment_authority_matches: fail-soft error ignored",
                exc_info=True,
            )
            return True
        if home is not None:
            return home == origin_instance_id
        # Home unknown here. A follow lifts the follower's ``max_hops``
        # (v_96), so an author someone follows through a GFS is bound to the
        # household key that follow pinned — an instance id IS
        # ``derive_instance_id(pk)`` — and another household can't post in
        # their name to that follower.
        if self._moment_repo is None:  # pragma: no cover — always wired
            return True
        # A pin that doesn't decode (an older directory sent none) proves
        # nothing: it neither binds the author nor refuses their moments.
        homes = _instance_ids_of(
            await self._moment_repo.public_follow_pins(author_user_id)
        )
        if homes and origin_instance_id not in homes:
            log.warning(
                "moment by GFS-followed author %s from %s, not the household "
                "the follow pinned — refusing",
                author_user_id,
                origin_instance_id,
            )
            return False
        return True

    async def _moment_origin_verified(
        self,
        event: FederationEvent,
        origin_instance_id: str,
    ) -> bool:
        """A relayed moment must carry its origin household's signature.

        A direct delivery (``from_instance == origin_instance_id``) is bound
        by the §24.11 envelope signature. A relayed one was re-sent under the
        relay's own envelope, so ``origin_instance_id`` is only the relay's
        claim until the origin's identity signature over the moment verifies
        (v_35, :mod:`socialhome.moment_origin`) — against the key
        pinned for the origin, or a shipped key bound by
        ``derive_instance_id`` for a friend-of-friend origin we never paired
        with. The one exception is the legacy window: an unsigned relay from
        an origin we hold a row for that predates signing, logged at INFO.
        Refused events are neither applied nor relayed.
        """
        if event.from_instance == origin_instance_id:
            return True
        if carries_no_relay(event.payload):
            # v_38: a ``no_relay`` moment only ever comes from its origin.
            log.warning(
                "%s relayed by %s for origin %s: marked no_relay — refusing "
                "(moment=%s)",
                event.event_type,
                event.from_instance,
                origin_instance_id,
                event.payload.get("moment_id"),
            )
            return False
        fed = self._federation_service
        if fed is None:  # no key directory: nothing can be verified
            return False
        verdict = check_relayed_moment_origin(
            event_type=event.event_type,
            payload=event.payload,
            origin_instance_id=origin_instance_id,
            pinned_pk=await fed.peer_identity_public_key(origin_instance_id),
            origin_signs=await fed.peer_supports(
                origin_instance_id,
                min_version=FederationCapability.MIN_FOR_MOMENT_ORIGIN_SIGNATURE,
            ),
        )
        if not verdict.accepted:
            log.warning(
                "%s relayed by %s for origin %s: %s — refusing (moment=%s)",
                event.event_type,
                event.from_instance,
                origin_instance_id,
                verdict.reason,
                event.payload.get("moment_id"),
            )
            return False
        if verdict.legacy:
            log.info(
                "%s relayed by %s: accepting unsigned moment from pre-v_%d"
                " origin %s (legacy window — closes when it upgrades)",
                event.event_type,
                event.from_instance,
                FederationCapability.MIN_FOR_MOMENT_ORIGIN_SIGNATURE,
                origin_instance_id,
            )
        return True

    async def _moment_create_is_stale(
        self,
        event: FederationEvent,
        moment_id: str,
    ) -> bool:
        """A create for a deleted or expired moment is never applied.

        The origin signature proves who made a moment, not that it still
        exists, so a relay can re-send an old signed create. Refused while
        the delete's tombstone exists (until the moment's ``expires_at``);
        once the tombstone is swept the replay is past its own
        ``expires_at`` — clamped to 30 days after its ``occurred_at`` (v_65)
        — and refused on that. Neither is applied or relayed.
        """
        assert self._moment_repo is not None  # callers gate
        stored = await self._moment_repo.get(moment_id, include_deleted=True)
        reason: str | None = None
        if stored is not None and stored.deleted_at is not None:
            reason = "the moment was deleted"
        elif _moment_expired(
            clamp_moment_expiry(
                str(event.payload.get("occurred_at") or ""),
                str(event.payload.get("expires_at") or ""),
            )
        ):
            reason = "the moment has expired"
        if reason is None:
            return False
        log.info(
            "MOMENT_CREATED from %s: %s — refusing (moment=%s)",
            event.from_instance,
            reason,
            moment_id,
        )
        return True

    async def _moment_row_binds(
        self,
        event: FederationEvent,
        moment_id: str,
        author_user_id: str,
        origin_instance_id: str,
    ) -> bool:
        """A moment id we already store must carry the same author + origin.

        ``moment_repo.save`` upserts on the bare id, and a delete names only
        the id: the stored row, not the payload, says whose moment it is.
        Refused writes are neither applied nor relayed.
        """
        if self._moment_repo is None:  # pragma: no cover — callers gate
            return False
        stored = await self._moment_repo.get(moment_id, include_deleted=True)
        if stored is None or (
            stored.author_user_id == author_user_id
            and stored.origin_instance_id == origin_instance_id
        ):
            return True
        log.warning(
            "%s from %s: moment %s belongs to another author — refusing",
            event.event_type,
            event.from_instance,
            moment_id,
        )
        return False

    async def _maybe_relay(
        self,
        *,
        event_type,
        payload: dict,
        from_instance: str,
        removed_here: bool = False,
    ) -> None:
        if self._moment_outbound is None:
            return
        try:
            await self._moment_outbound.relay_inbound(
                event_type=event_type,
                payload=payload,
                from_instance=from_instance,
                removed_here=removed_here,
            )
        except Exception as exc:  # pragma: no cover — defensive
            log.debug("moment-relay failed: %s", exc, exc_info=True)

    async def _publish_frame_added(
        self,
        highlight: Highlight,
        frame: HighlightFrame,
        *,
        is_first: bool,
        p: dict,
    ) -> None:
        await self._bus.publish(
            HighlightFrameAdded(
                highlight_id=highlight.id,
                frame_id=frame.id,
                author_user_id=highlight.author_user_id,
                highlight_date=highlight.highlight_date,
                sequence=frame.sequence,
                is_first_frame=is_first,
                audience_kind=highlight.audience_kind.value,
                audience=highlight.audience,
                frame_type=frame.frame_type.value,
                media_url=frame.media_url,
                caption_text=frame.caption_text,
                caption_emoji=frame.caption_emoji,
                duration_ms=frame.duration_ms,
                expires_at=highlight.expires_at or str(p.get("expires_at") or ""),
            )
        )

    @staticmethod
    def _highlight_from_payload(payload: dict) -> Highlight | None:
        highlight_id = str(payload.get("highlight_id") or "")
        author = str(payload.get("author_user_id") or "")
        highlight_date = str(payload.get("highlight_date") or "")
        if not highlight_id or not author or not highlight_date:
            return None
        try:
            kind = HighlightAudience(str(payload.get("audience_kind") or "all_paired"))
        except ValueError:
            kind = HighlightAudience.ALL_PAIRED
        audience = tuple(str(x) for x in (payload.get("audience") or ()))
        return Highlight(
            id=highlight_id,
            author_user_id=author,
            highlight_date=highlight_date,
            audience_kind=kind,
            audience=audience,
            expires_at=str(payload.get("expires_at") or "") or None,
        )

    @staticmethod
    def _frame_from_payload(highlight_id: str, payload: dict) -> HighlightFrame | None:
        frame_id = str(payload.get("frame_id") or "")
        if not frame_id:
            return None
        try:
            ftype = HighlightFrameType(str(payload.get("frame_type") or "image"))
        except ValueError:
            ftype = HighlightFrameType.IMAGE
        try:
            sequence = int(payload.get("sequence") or 1)
        except TypeError, ValueError:
            sequence = 1
        try:
            duration = (
                int(payload["duration_ms"])
                if payload.get("duration_ms") is not None
                else None
            )
        except TypeError, ValueError:
            duration = None
        # Only a local media reference — a third-party URL would be an
        # ``<img>`` / ``<video>`` src leaking every viewer's IP.
        media_url = verbatim_local_media_ref(payload.get("media_url"))
        if not media_url:
            return None
        return HighlightFrame(
            id=frame_id,
            highlight_id=highlight_id,
            sequence=sequence,
            frame_type=ftype,
            media_url=media_url,
            caption_text=payload.get("caption_text"),
            caption_emoji=payload.get("caption_emoji"),
            duration_ms=duration,
        )

    async def _authority_matches(
        self,
        from_instance: str,
        author_user_id: str,
    ) -> bool:
        """Reject envelopes that claim authorship for a user not on the
        sending instance. Mismatches are logged + dropped so a misbehaved
        peer can't plant content on the audience's behalf."""
        try:
            home = await self._user_repo.get_instance_for_user(author_user_id)
        except Exception as exc:  # pragma: no cover — defensive
            log.debug("highlight authority lookup failed: %s", exc, exc_info=True)
            return False
        # If the author is unknown locally, accept on first sight — the
        # ``USER_UPDATED`` / ``USERS_SYNC`` envelope from the same peer
        # will arrive eventually and seed ``remote_users``.
        if home is None:
            return True
        return home == from_instance

    # ── Helpers ────────────────────────────────────────────────────────

    async def _upsert_remote_user(
        self, instance_id: str, payload: dict, *, sent_at: str | None = None
    ) -> bool:
        """Upsert one published user; ``True`` when it was accepted.

        ``sent_at`` — the envelope's timestamp, on the sender's clock — is
        kept as ``synced_at``, so a complete ``USERS_SYNC`` can tell a row
        written after its ``as_of`` (same clock) from one it supersedes.
        """
        user_id = str(payload.get("user_id") or "")
        username = str(payload.get("username") or payload.get("remote_username") or "")
        if not user_id or not username:
            return False
        # Binding check BEFORE any write — the picture table is shared with
        # local users, so a refused entry must not touch it either. A user
        # already known here (local or remote) is only ever published by
        # their own home household.
        home = await self._user_repo.get_instance_for_user(user_id)
        if home is not None and home != instance_id:
            log.warning(
                "user sync from %s refused: user %s is homed elsewhere",
                instance_id,
                user_id,
            )
            return False
        if home is None and not await self._derives_from_sender(
            instance_id, user_id, username, payload
        ):
            return False
        # The peer's own hash survives only in our 16-hex format — it is
        # interpolated into ``…/picture?v=`` URLs (see ``clean_picture_hash``).
        picture_hash = clean_picture_hash(payload.get("picture_hash"))

        # If the peer shipped fresh picture bytes, revalidate and store
        # locally. We trust the signature on the envelope (§24.11) but
        # still re-encode the image (``reencode_peer_picture``) so a malicious
        # peer can't plant arbitrary bytes in the blob table.
        bytes_b64 = payload.get("picture_webp_base64")
        if bytes_b64 and self._profile_picture_repo is not None:
            try:
                webp, local_hash = await reencode_peer_picture(bytes_b64)
                await self._profile_picture_repo.set_user_picture(
                    user_id,
                    bytes_webp=webp,
                    hash=local_hash,
                    width=PROFILE_PICTURE_MAX_DIMENSION,
                    height=PROFILE_PICTURE_MAX_DIMENSION,
                )
                picture_hash = local_hash
            except Exception as exc:  # pragma: no cover — defensive
                log.warning(
                    "USER_UPDATED: rejected remote picture for %s: %s",
                    user_id,
                    exc,
                    exc_info=True,
                )
        elif (
            "picture_hash" in payload
            and payload["picture_hash"] is None
            and self._profile_picture_repo is not None
        ):
            # An explicit ``picture_hash: null`` (no bytes) means "no
            # picture" — the user removed it, or a guardian block (§CP.F2)
            # sends this household the name only. Drop the cached bytes too,
            # so ``GET /api/users/{id}/picture`` can't keep serving them.
            await self._profile_picture_repo.clear_user_picture(user_id)

        # ``handle`` is unsigned public display metadata (like display_name /
        # picture) — older peers omit it. Pass None through when absent so the
        # repo's COALESCE leaves any previously-cached handle untouched rather
        # than nulling it on a non-handle profile edit.
        raw_handle = payload.get("handle")
        handle = str(raw_handle) if raw_handle else None
        remote = RemoteUser(
            user_id=user_id,
            instance_id=instance_id,
            remote_username=username,
            display_name=str(payload.get("display_name") or username),
            picture_hash=picture_hash,
            bio=payload.get("bio"),
            public_key=payload.get("public_key"),
            handle=handle,
            synced_at=sent_at or _now_iso(),
        )
        await self._user_repo.upsert_remote(remote)
        if home is None and self._child_protection is not None:
            # §CP.F2: a guardian block on this user now places them — the
            # blocks start covering their household here. Never at the cost
            # of the rest of the upsert (held DMs, the identity binding).
            try:
                await self._child_protection.on_remote_user_placed(user_id)
            except Exception as exc:
                log.warning(
                    "§CP.F2 placement of %s failed: %s", user_id, exc, exc_info=True
                )
        await self._release_held_dms(instance_id, user_id)

        # Per-user identity binding (independent user identity, proto v_25).
        # When the entry carries the self-verifying assertion fields, verify
        # the WHOLE assertion against the sender's pinned instance key and, on
        # success, persist the user's own identity public key. This is the
        # transplant-resistant path: the binding can be cached/relayed and
        # re-verified outside the original §24.11 envelope (Phase 3/4), so we
        # check the instance signature here too — not just the user self-sig.
        await self._store_user_identity_binding(instance_id, user_id, payload)
        return True

    async def _release_held_dms(self, instance_id: str, user_id: str) -> None:
        """Replay DMs held for ``user_id`` now that their user row exists.

        Each replay runs the full DM rules again, so a DM some other
        household sent in that user's name is refused at this point.
        """
        if self._pending is None or self._federation_service is None:
            return
        for held in self._pending.release(
            space_id=_DM_HOLD_SCOPE, instance_id=instance_id, user_id=user_id
        ):
            await self._federation_service.replay_held(
                held, reason=f"user {user_id} synced"
            )

    async def _derives_from_sender(
        self,
        instance_id: str,
        user_id: str,
        username: str,
        payload: dict,
    ) -> bool:
        """A first-seen ``user_id`` must derive from the sender's pinned key.

        ``derive_user_id(sender_pk, identity_anchor or username)`` — the same
        construction every household mints its users with — so a household
        can only introduce its own users and never pre-claim somebody else's
        id before that user's home syncs it. Refused (WARNING) when the key
        can't be resolved or the id doesn't derive.
        """
        sender_pk = (
            await self._federation_service.peer_identity_public_key(instance_id)
            if self._federation_service is not None
            else None
        )
        raw_anchor = payload.get("identity_anchor")
        seed = raw_anchor if isinstance(raw_anchor, str) and raw_anchor else username
        derived = ""
        if sender_pk is not None:
            try:
                derived = derive_user_id(sender_pk, seed)
            except ValueError:
                derived = ""
        if derived and derived == user_id:
            return True
        log.warning(
            "user sync from %s refused: new user %s does not derive from the "
            "sender's identity key",
            instance_id,
            user_id,
        )
        return False

    async def _store_user_identity_binding(
        self,
        instance_id: str,
        user_id: str,
        payload: dict,
    ) -> None:
        """Verify + store a per-user identity binding, fail-soft.

        No-op when the binding fields are absent. Any verification failure
        (bad signature, unknown suite, instance_id mismatch, missing sender
        key) logs a WARNING and leaves the key unset — never raises, never
        drops the surrounding sync, never stores an unverified key.
        """
        pubkey_hex = payload.get("user_identity_public_key")
        if not pubkey_hex:
            return  # legacy / first-revision entry — nothing to bind.
        if self._federation_service is None:
            return  # not attached (test stack) — can't resolve sender key.

        sender_pk = await self._federation_service.peer_identity_public_key(instance_id)
        if sender_pk is None:
            log.warning(
                "user-identity-binding: no pinned key for sender %s; "
                "not storing binding for %s",
                instance_id,
                user_id,
            )
            return

        # The anchor (proto v_26) is the uuid the verifier derives user_id from
        # when present (else username, the v_25 path). Reconstruct it onto the
        # assertion so ``verify_user_identity_assertion`` commits to it in both
        # the user_id-derivation check and the signed-bytes check — a forged
        # anchor (one whose derivation doesn't match the asserted user_id, or
        # one not committed to by the instance signature) fails verify and is
        # rejected fail-soft below.
        raw_anchor = payload.get("identity_anchor")
        identity_anchor = str(raw_anchor) if raw_anchor is not None else None
        assertion = UserIdentityAssertion(
            user_id=user_id,
            instance_id=instance_id,
            username=str(
                payload.get("username") or payload.get("remote_username") or ""
            ),
            display_name=str(payload.get("display_name") or ""),
            issued_at=str(payload.get("user_assertion_issued_at") or ""),
            signature=str(payload.get("user_assertion_signature") or ""),
            user_identity_public_key=str(pubkey_hex),
            user_pq_public_key=payload.get("user_pq_public_key"),
            user_sig_suite=payload.get("user_sig_suite"),
            user_signature=payload.get("user_signature"),
            identity_anchor=identity_anchor,
        )
        try:
            verify_user_identity_assertion(assertion, sender_pk)
        except (ValueError, UnsupportedUserSigSuite) as exc:
            # ValueError covers the bind-sanity instance_id mismatch (the
            # assertion's instance_id must equal the sender it's attributed to),
            # bad signatures and expiry; UnsupportedUserSigSuite covers an
            # unknown suite. All fail-soft: legacy upsert already happened.
            log.warning(
                "user-identity-binding: rejected binding for %s from %s: %s",
                user_id,
                instance_id,
                exc,
            )
            return

        # KNOWN LIMITATION (Phase 1): this is an unconditional UPDATE. The
        # assertion's ±24h issued_at staleness gate (in verify) bounds replay,
        # but there is no per-user monotonic freshness check, so a captured
        # ≤24h-old valid binding could replay over a *rotated* key (only ever to
        # a prior LEGITIMATE key — attacker-key injection is blocked by the
        # sender-pinned-key verification above). Inert in Phase 1: user-key
        # rotation does not exist yet. Phase 3/4 (bindings cached + relayed
        # standalone) MUST add a stored-issued_at monotonic guard before the
        # UPDATE. See docs/protocol/capabilities.md v_25 + the design spec.
        await self._user_repo.set_remote_user_identity_key(
            user_id,
            public_key_hex=str(pubkey_hex),
            identity_anchor=identity_anchor,
        )

    def _post_from_payload(self, payload: dict) -> Post | None:
        post_id = row_id_from_keys(payload, POST_KEYS)
        author = str(payload.get("author") or "")
        if not post_id or not author:
            return None
        type_str = str(payload.get("type") or "text")
        try:
            post_type = PostType(type_str)
        except ValueError:
            post_type = PostType.TEXT
        # Location is carried inside the encrypted payload alongside the
        # rest of the post body. Drop it silently if the peer sent
        # malformed coords — the post itself is still readable.
        # GPS coordinates are truncated to 4 decimal places before
        # storage to match the §25 / CLAUDE.md privacy invariant — peers
        # could send full precision, so the receiver re-applies the
        # truncation rather than trusting the wire value.
        location: LocationData | None = None
        raw_loc = payload.get("location")
        if isinstance(raw_loc, dict):
            try:
                lat_t = truncate_coord(float(raw_loc["lat"]))
                lon_t = truncate_coord(float(raw_loc["lon"]))
                if lat_t is None or lon_t is None:
                    raise ValueError("nan coordinate")
                location = LocationData(
                    lat=lat_t,
                    lon=lon_t,
                    label=raw_loc.get("label"),
                )
            except KeyError, TypeError, ValueError:
                location = None
        return Post(
            id=post_id,
            author=author,
            type=post_type,
            content=payload.get("content"),
            # Media references only in the local-upload shape
            # (``api/media/<name>``), never a reserved (DM / moment) name;
            # anything else is dropped.
            media_url=space_media_ref(payload.get("media_url")),
            # The file attachment, past the §5.2 gate
            # (``_validate_inbound_media`` strips a non-conforming one) —
            # a space file only, like the §25.6 stream's.
            file_meta=file_meta_from_wire(payload.get("file_meta")),
            # v_49 shape, on an edited post only: when the words were last
            # edited (no more than the live skew ahead of our clock — a
            # far-future stamp would block every later edit).
            edited_at=stored_stamp(payload.get("edited_at")),
            location=location,
            created_at=parse_iso8601_lenient(payload.get("occurred_at")),
            # Mirror the host's feed visibility. Absent on an older sender
            # → default visible (the historical behaviour).
            hidden_from_feed=bool(payload.get("hidden_from_feed", False)),
            # The multi-image gallery the sender ships (``SpacePostOutbound``).
            # Local-upload references only, capped at the feed maximum; the
            # bytes follow as ``SPACE_MEDIA_BLOB``, which is checked against
            # these names.
            image_urls=space_media_refs(
                payload.get("image_urls"), limit=FEED_POST_MAX_IMAGES
            ),
            # The author-built link card — every field re-validated, the
            # image kept only as a local media ref (its bytes follow as
            # SPACE_MEDIA_BLOB). This household never fetches the URL.
            link_preview=space_wire_link_preview(payload.get("link_preview")),
        )


def _edit_stamp(event: FederationEvent) -> str | None:
    """When the sender made an edit, for last-writer-wins against the edits
    other paths deliver (a GFS ``post_edit`` / ``comment_edit``, a later
    federated edit): the payload's ``edited_at``, else the envelope's own
    timestamp — never this household's clock, so an edit replayed from the
    parent-wait buffer cannot beat a newer one that landed meanwhile.
    ``None`` (stamped now, as before) only when neither parses."""
    stamp = item_stamp(event.payload.get("edited_at")) or item_stamp(
        getattr(event, "timestamp", None)
    )
    return stamp_to_db(stamp) if stamp is not None else None


#: The longest a removal for a highlight we never held is remembered: the
#: longest retention an author can pick (Settings › Highlights, 1–90 days).
HIGHLIGHT_STAMP_MAX_DAYS: int = 90


def _parse_stamp(raw: object) -> datetime | None:
    """A tz-aware ISO-8601 stamp, or ``None`` (naive or unparseable)."""
    if not isinstance(raw, str) or not raw:
        return None
    try:
        when = datetime.fromisoformat(raw)
    except ValueError:
        return None
    return when if when.tzinfo is not None else None


def _occurred_at(payload: dict) -> datetime | None:
    """The author's ``occurred_at`` on a highlight envelope (v_70 orders
    audience upserts and removals by it)."""
    return _parse_stamp(payload.get("occurred_at"))
