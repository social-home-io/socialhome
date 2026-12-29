"""Application factory (§5.2).

``create_app()`` wires the full dependency graph:

1. Load ``Config`` from environment / options.json
2. Create ``AsyncDatabase``
3. Instantiate repositories
4. Create ``EventBus``
5. Instantiate services (inject repos + bus)
6. Wire ``NotificationService``
7. Build auth middleware (``ChainedStrategy``: HA ingress + bearer token)
8. Build rate-limit middleware
9. Create ``wirehawk.web.Application`` with middlewares
10. Mount routes
11. Register ``on_startup`` (db.startup, ha_bootstrap) and ``on_cleanup`` (db.shutdown)

Entry point: ``python -m socialhome.app`` (or via ``socialhome/__main__.py``).
"""

from __future__ import annotations

import logging
import pathlib
from collections.abc import Awaitable, Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import aiolibdatachannel as rtc
import nbjson
from wirehawk import web
from wirehawk.client import AsyncClient, Limits

from . import __version__
from . import app_keys as K
from .access_log import SECRETS_LOG_FILTER
from .app_engines import AppEngineRegistry
from .app_engines.draw import AppDrawService
from .auth import (
    BearerTokenStrategy,
    ChainedStrategy,
    HaIngressStrategy,
    SignedMediaStrategy,
    require_auth,
)
from .config import Config
from .crypto import REPLAY_CACHE_WINDOW
from .dashboard.advertiser import DisplayAdvertiser
from .dashboard.app import build_dashboard_app
from .dashboard.auth import DashboardAuth
from .dashboard.controller import DashboardController, address_hosts, local_hostnames
from .dashboard.render import DashboardRenderer
from .dashboard.server import DashboardServer
from .db import AsyncDatabase
from .domain.conversation import SystemChatScope
from .domain.events import (
    AppEnabledChanged,
    AppInstalled,
    AppUninstalled,
    PeerProtoVersionRaised,
    UserBlocked,
)
from .domain.federation import (
    DELIVERY_ERROR_RELAY_THROTTLED,
    DELIVERY_ERROR_RELAY_TOO_LARGE,
    FederationEventType,
    InstanceSource,
    PairingStatus,
)
from .domain.gfs_channel import InvalidChannelWire, valid_channel_id
from .domain.space import ContentAction, SpaceRole
from .exception_text import describe_exception
from .federation.auto_pair_coordinator import AutoPairCoordinator
from .federation.federation_service import MULTI_MAX_TRANSIENT, FederationService
from .federation.gfs_join_request import GfsJoinRequestCoordinator
from .federation.gfs_relay_transport import GfsRelayTransport
from .federation.host_equivalence import acting_hosts, serves_as_host
from .federation.host_hop import HostHop
from .federation.inbox_reply import inbox_holds_envelope
from .federation.invite_link_forward import InviteLinkForwardCoordinator
from .federation.invite_token_redeem import SpaceInviteTokenRedeemCoordinator
from .federation.pairing_gfs_reach import PairingGfsReach
from .federation.peer_directory_handler import PeerDirectoryHandler
from .federation.pending_parent_buffer import PendingParentBuffer
from .federation.pending_seat_buffer import PendingSeatBuffer
from .federation.private_invite_handler import PrivateSpaceInviteHandler
from .federation.route_discovery import RouteDiscoveryService
from .federation.routed_envelope import SpaceRoutedHandler
from .federation.space_authorship import SpaceAuthorship
from .federation.space_item_dispatch import SpaceItemDispatch
from .federation.sync import (
    BansExporter,
    BazaarExporter,
    CalendarDeletedExporter,
    CalendarExporter,
    ChatMessagesDeletedExporter,
    ChatMessagesExporter,
    ChunkBuilder,
    CommentsDeletedExporter,
    CommentsExporter,
    GalleryAlbumsDeletedExporter,
    GalleryExporter,
    GalleryItemsDeletedExporter,
    MemberPicturesExporter,
    MembersExporter,
    PagesDeletedExporter,
    PagesExporter,
    PollsExporter,
    PostsDeletedExporter,
    PostsExporter,
    SchedulesExporter,
    SpaceSyncReceiver,
    SpaceSyncScheduler,
    SpaceSyncService,
    StickiesDeletedExporter,
    StickiesExporter,
    SyncWindows,
    TaskListsDeletedExporter,
    TaskListsExporter,
    TasksArchivedExporter,
    TasksDeletedExporter,
    TasksExporter,
    TimetablesExporter,
    ZonesDeletedExporter,
    ZonesExporter,
)
from .federation.sync.dm_history import (
    DmHistoryProvider,
    DmHistoryReceiver,
    DmHistoryScheduler,
)
from .federation.sync.space.file_gate import CatchUpFileGates, DirectUploadBudget
from .federation.sync.space.host_contact import HostContact
from .federation.sync.space.page_state import PageStateHasher
from .federation.sync.space.pages import PAGE_KEY_WAIT_MAX, SyncPageService
from .federation.sync.space.resume import SpaceSyncResumeProvider
from .federation.sync.space.watermark import SyncWatermarks
from .federation.sync_manager import SyncSessionManager, make_sync_reject_reason
from .federation.transport import (
    TRANSPORT_ERROR_NO_MAILBOX,
    FederationTransport,
    HttpsInboxTransport,
    https_failure_is_relayable,
)
from .hardening import (
    DEFAULT_JSON_MAX_BYTES,
    SECURITY_HEADERS,
    build_body_size_middleware,
    build_cors_deny_middleware,
    install_security_headers,
)
from .http_client import new_client, read_capped, total_timeout
from .http_server import household_server_config
from .i18n import Catalog
from .identity_bootstrap import IdentityMaterial, ensure_instance_identity
from .infrastructure import (
    PAIR_WINDOW_404_ATTEMPTS,
    DeliveryOutcome,
    EventBus,
    IdempotencyCache,
    KeyManager,
    OutboxProcessor,
    ReconnectSyncQueue,
    RetryAfter,
    WebSocketManager,
)
from .infrastructure.app_pending_session_scheduler import (
    AppPendingSessionPruneScheduler,
)
from .infrastructure.audio_transcript_scheduler import AudioTranscriptScheduler
from .infrastructure.auth_audit_cleanup_scheduler import AuthAuditCleanupScheduler
from .infrastructure.calendar_reminder_scheduler import (
    CalendarReminderScheduler,
)
from .infrastructure.dm_gc_scheduler import DmGcScheduler
from .infrastructure.dm_relay_seen_scheduler import DmRelaySeenPruneScheduler
from .infrastructure.gallery_trash_purge_scheduler import GalleryTrashPurgeScheduler
from .infrastructure.gfs_capability_warmup import GfsCapabilityWarmup
from .infrastructure.gfs_cleanup_scheduler import GfsCleanupScheduler
from .infrastructure.gfs_info_refresh_scheduler import GfsInfoRefreshScheduler
from .infrastructure.gfs_reconcile_retry import GfsReconcileRetry
from .infrastructure.gfs_route_discovery_scheduler import GfsRouteDiscoveryScheduler
from .infrastructure.gfs_ws_supervisor import GfsWebSocketSupervisor
from .infrastructure.highlight_retention_scheduler import HighlightRetentionScheduler
from .infrastructure.join_request_expiry_scheduler import JoinRequestExpiryScheduler
from .infrastructure.media_orphan_sweep_scheduler import MediaOrphanSweepScheduler
from .infrastructure.moderation_expiry_scheduler import ModerationExpiryScheduler
from .infrastructure.moment_retention_scheduler import MomentRetentionScheduler
from .infrastructure.notification_cleanup_scheduler import (
    NotificationCleanupScheduler,
)
from .infrastructure.owed_rotation_scheduler import OwedRotationScheduler
from .infrastructure.page_lock_scheduler import PageLockExpiryScheduler
from .infrastructure.pairing_relay_scheduler import PairingRelayRetentionScheduler
from .infrastructure.pairing_session_prune_scheduler import (
    PairingSessionPruneScheduler,
)
from .infrastructure.password_reset_cleanup_scheduler import (
    PasswordResetCleanupScheduler,
)
from .infrastructure.poll_deadline_scheduler import PollDeadlineScheduler
from .infrastructure.post_draft_scheduler import PostDraftCleanupScheduler
from .infrastructure.replay_cache_scheduler import ReplayCachePruneScheduler
from .infrastructure.space_retention_scheduler import SpaceRetentionScheduler
from .infrastructure.startup_announcer import StartupAnnouncer
from .infrastructure.task_deadline_scheduler import TaskDeadlineScheduler
from .infrastructure.task_recurrence_scheduler import TaskRecurrenceScheduler
from .infrastructure.user_identity import ensure_user_identities
from .infrastructure.user_status_expiry_scheduler import UserStatusExpiryScheduler
from .login_throttle import LoginThrottle
from .media.image_processor import ImageProcessor
from .media.profile_picture import PublicPictureCache
from .media.video_processor import VideoProcessor
from .media_signer import MediaUrlSigner, derive_signing_key
from .outbound_fetch import OutboundFetcher
from .peer_http import post_to_peer
from .pinned_viewer import load_pinned_viewer
from .platform import build_platform_adapter
from .platform.adapter import Capability, PlatformAdapter
from .rate_limiter import (
    RateLimiter,
    address_client_key,
    build_rate_limit_middleware,
    ingress_client_key,
)
from .repositories import (
    SqliteBazaarRepo,
    SqliteCalendarRepo,
    SqliteConversationRepo,
    SqliteFederationRepo,
    SqliteNotificationRepo,
    SqliteOutboxRepo,
    SqlitePageRepo,
    SqlitePeerUserVisibilityRepo,
    SqlitePostRepo,
    SqlitePushSubscriptionRepo,
    SqliteShoppingRepo,
    SqliteSpaceCalendarRepo,
    SqliteSpacePostRepo,
    SqliteSpaceRepo,
    SqliteSpaceTaskRepo,
    SqliteStickyRepo,
    SqliteTaskRepo,
    SqliteUserRepo,
)
from .repositories.alias_repo import SqliteAliasRepo
from .repositories.app_engine_state_repo import SqliteAppEngineStateRepo
from .repositories.app_group_repo import SqliteAppGroupRepo
from .repositories.app_repo import SqliteAppRepo
from .repositories.auth_audit_log_repo import SqliteAuthAuditLogRepo
from .repositories.call_repo import SqliteCallRepo
from .repositories.cp_repo import SqliteCpRepo
from .repositories.dm_media_outbox_repo import SqliteDmMediaOutboxRepo
from .repositories.dm_routing_repo import SqliteDmRoutingRepo
from .repositories.federation_repo import AbstractFederationRepo
from .repositories.gallery_repo import SqliteGalleryRepo
from .repositories.gfs_connection_repo import (
    AbstractGfsConnectionRepo,
    SqliteGfsConnectionRepo,
)
from .repositories.highlight_repo import SqliteHighlightRepo
from .repositories.household_zone_repo import SqliteHouseholdZoneRepo
from .repositories.instance_ban_repo import SqliteHouseholdInstanceBanRepo
from .repositories.instance_config_repo import SqliteInstanceConfigRepo
from .repositories.local_area_attempt_repo import SqliteLocalAreaAttemptRepo
from .repositories.media_reference_repo import SqliteMediaReferenceRepo
from .repositories.media_transcode_repo import SqliteMediaTranscodeRepo
from .repositories.moment_public_repo import (
    SqliteMomentPublicFollowRepo,
    SqliteMomentPublicKeyRepo,
    SqliteMomentPublicRegistrationRepo,
    SqliteMomentPublicShareRepo,
)
from .repositories.moment_repo import SqliteMomentRepo
from .repositories.pairing_relay_repo import SqlitePairingRelayRepo
from .repositories.password_reset_repo import SqlitePasswordResetRepo
from .repositories.peer_space_directory_repo import SqlitePeerSpaceDirectoryRepo
from .repositories.poll_repo import SqlitePollRepo
from .repositories.preferences_repo import SqlitePreferencesRepo
from .repositories.presence_repo import SqlitePresenceRepo
from .repositories.profile_picture_repo import SqliteProfilePictureRepo
from .repositories.public_space_repo import SqlitePublicSpaceRepo
from .repositories.report_repo import SqliteReportRepo
from .repositories.search_repo import SqliteSearchRepo
from .repositories.space_author_profile_repo import SqliteSpaceAuthorProfileRepo
from .repositories.space_bot_repo import SqliteSpaceBotRepo
from .repositories.space_cover_repo import SqliteSpaceCoverRepo
from .repositories.space_icon_repo import SqliteSpaceIconRepo
from .repositories.space_item_outbox_repo import SqliteSpaceItemOutboxRepo
from .repositories.space_key_repo import SqliteSpaceKeyRepo
from .repositories.space_media_outbox_repo import SqliteSpaceMediaOutboxRepo
from .repositories.space_media_ref_repo import SqliteSpaceMediaRefRepo
from .repositories.space_poll_repo import SqliteSpacePollRepo
from .repositories.space_proposal_repo import SqliteSpaceProposalRepo
from .repositories.space_remote_location_repo import (
    SqliteSpaceRemoteLocationRepo,
)
from .repositories.space_remote_member_repo import SqliteSpaceRemoteMemberRepo
from .repositories.space_sync_page_repo import SqliteSpaceSyncPageRepo
from .repositories.space_sync_watermark_repo import SqliteSpaceSyncWatermarkRepo
from .repositories.space_zone_repo import SqliteSpaceZoneRepo
from .repositories.theme_repo import SqliteThemeRepo
from .repositories.timetable_repo import (
    SqliteSpaceTimetableRepo,
    SqliteTimetableRepo,
)
from .routes import setup_routes
from .routes.gallery import GALLERY_LARGE_UPLOAD
from .routes.space_seat_gate import build_space_seat_gate_middleware
from .services import (
    DmService,
    FeedService,
    NotificationService,
    SpaceService,
    UserService,
)
from .services.alias_service import AliasResolver, AliasService
from .services.app_catalog_service import (
    AppCatalogService,
    download_bundle,
    release_session,
)
from .services.app_federation_service import AppFederationService
from .services.app_group_service import AppGroupService
from .services.app_service import AppService
from .services.app_update_scheduler import AppUpdateScheduler
from .services.audio_transcription_service import AudioTranscriptionService
from .services.auto_pair_inbox import AutoPairInbox
from .services.backup_service import BackupService
from .services.bazaar_faq_service import BazaarFaqService
from .services.bazaar_outbound import BazaarOutbound
from .services.bazaar_service import BazaarExpiryScheduler, BazaarService
from .services.bazaar_thread_outbound import BazaarThreadOutbound
from .services.bazaar_thread_service import BazaarThreadService
from .services.bot_bridge_service import BotBridgeService
from .services.calendar_feed_bridge import CalendarFeedBridge
from .services.calendar_import_service import CalendarImportService
from .services.calendar_service import (
    CalendarModerationHandler,
    CalendarService,
    SpaceCalendarService,
)
from .services.call_service import CallSignalingService, StaleCallCleanupScheduler
from .services.capabilities_outbound import CapabilitiesOutbound
from .services.capability_resync import request_capability_resync
from .services.channel_ring_client import ChannelRingClient
from .services.child_protection_service import ChildProtectionService
from .services.corner_service import CornerService
from .services.dashboard_display_service import DashboardDisplayService
from .services.dashboard_photo_frame_service import DashboardPhotoFrameService
from .services.dashboard_settings_service import DashboardSettingsService
from .services.data_export_service import DataExportService
from .services.dm_media_sync_service import DmMediaSyncService
from .services.dm_routing_service import DmRoutingService
from .services.federation_inbound import (
    BazaarFaqInboundHandlers,
    BazaarThreadInboundHandlers,
    PairingInboundHandlers,
    PersonalCalendarInboundHandlers,
    ResyncInboundHandlers,
    SpaceChatInboundHandlers,
    SpaceContentInboundHandlers,
    SpaceInviteInboundHandlers,
    SpaceMembershipInboundHandlers,
)
from .services.federation_inbound_service import FederationInboundService
from .services.friends_service import FriendsService
from .services.gallery_favourites_service import GalleryFavouritesService
from .services.gallery_federation_outbound import GalleryFederationOutbound
from .services.gallery_on_this_day_service import GalleryOnThisDayService
from .services.gallery_search_service import GallerySearchService
from .services.gallery_service import GalleryService
from .services.gallery_share_service import GalleryShareService
from .services.gallery_upload_batcher import GalleryUploadBatcher
from .services.gfs_channel_service import GfsChannelService
from .services.gfs_connection_service import GfsConnectionService
from .services.gfs_envelope_sender import GfsEnvelopeSender
from .services.gfs_mailbox_service import GfsMailboxService
from .services.gfs_member_publish_service import GfsMemberPublishService
from .services.gfs_relay_inbound import GfsRelayInbound
from .services.gfs_route_discovery_service import GfsRouteDiscoveryService
from .services.gfs_server_selection_service import GfsServerSelectionService
from .services.highlight_federation_outbound import HighlightFederationOutbound
from .services.highlight_publication_service import HighlightPublicationService
from .services.highlight_service import HighlightService
from .services.highlight_signaling_handler import HighlightSignalingHandler
from .services.home_location_service import HomeLocationService
from .services.household_chat_service import HouseholdChatService
from .services.household_dashboard_service import HouseholdDashboardService
from .services.household_zone_service import HouseholdZoneService
from .services.household_zone_sync import HouseholdZoneSync
from .services.invite_link_service import InviteLinkService
from .services.legacy_album_deletes import LegacyAlbumDeletes
from .services.link_preview_service import LinkPreviewService
from .services.local_community import LocalAreaBudget
from .services.map_tile_service import MapTileService
from .services.media_orphan_sweep_service import MediaOrphanSweepService
from .services.media_ref_guard import MediaRefGuard
from .services.media_transcode_service import MediaTranscodeService
from .services.moment_archive_service import MomentArchiveService
from .services.moment_federation_outbound import MomentFederationOutbound
from .services.moment_public_inbound import MomentPublicInbound
from .services.moment_public_key_inbound import MomentPublicKeyInbound
from .services.moment_public_key_outbound import MomentPublicKeyOutbound
from .services.moment_public_media_inbound import MomentPublicMediaInbound
from .services.moment_public_media_outbound import MomentPublicMediaOutbound
from .services.moment_public_outbound import MomentPublicOutbound
from .services.moment_public_service import MomentPublicService
from .services.moment_public_share_service import MomentPublicShareService
from .services.moment_reaction_counts import MomentReactionCounts
from .services.moment_reaction_gfs import MomentReactionGfs
from .services.moment_reaction_router import MomentReactionRouter
from .services.moment_service import MomentService
from .services.notification_delivery_worker import NotificationDeliveryWorker
from .services.notification_settings_service import NotificationSettingsService
from .services.online_status_service import OnlineStatusService
from .services.page_conflict_service import PageConflictService, PageMode
from .services.page_federation_outbound import PageFederationOutbound
from .services.page_proposal_forwarder import PageProposalForwarder
from .services.pairing_cancel_service import PairingCancelService
from .services.pairing_relay_queue import PairingRelayQueue
from .services.peer_directory_service import PeerDirectoryService
from .services.peer_gfs_relay_service import PeerGfsRelayService
from .services.peer_home_sharing_service import PeerHomeSharingService
from .services.peer_unpair_service import PeerUnpairService
from .services.pending_decrypts_cache import PendingDecryptsCache
from .services.person_summary_service import PersonSummaryService
from .services.poll_federation_outbound import PollFederationOutbound
from .services.poll_service import PollService
from .services.preferences_service import PreferencesService
from .services.presence_service import PresenceService
from .services.profile_federation_outbound import ProfileFederationOutbound
from .services.profile_sync_service import ProfileSyncService
from .services.public_space_discovery_service import PublicSpaceDiscoveryService
from .services.push_service import PushService, load_or_create_vapid
from .services.push_withdraw_service import PushWithdrawService
from .services.realtime_service import RealtimeService
from .services.recovery_kit_service import RecoveryKitService
from .services.recovery_reconnect_service import (
    RecoveryReconnectService,
    restored_from_kit_alone,
)
from .services.relay_policy import RelayPolicy
from .services.report_scope import ReportScope
from .services.report_service import ReportService
from .services.schedule_calendar_bridge import ScheduleCalendarBridge
from .services.schedule_federation_outbound import ScheduleFederationOutbound
from .services.search_service import SearchService
from .services.setup_service import SetupService
from .services.shopping_service import ShoppingService
from .services.space_app_table_service import SpaceTableService
from .services.space_approval_service import SpaceApprovalService
from .services.space_author_profile_outbound import SpaceAuthorProfileOutbound
from .services.space_authority_pin import owner_statement_for_delegated
from .services.space_authority_rotation_service import SpaceAuthorityRotationService
from .services.space_bot_service import SpaceBotService
from .services.space_calendar_reminder_scheduler import (
    SpaceCalendarReminderScheduler,
)
from .services.space_chat_outbound import SpaceChatOutbound
from .services.space_chat_service import SpaceChatService
from .services.space_config_outbound import SpaceConfigOutbound
from .services.space_crypto_service import (
    SpaceContentEncryption,
)
from .services.space_gfs_needed_service import SpaceGfsNeededService
from .services.space_item_outbox import SpaceItemOutbox
from .services.space_listing_counts_service import SpaceListingCountsService
from .services.space_location_outbound import SpaceLocationOutbound
from .services.space_media_direct import (
    SeatLinkReaper,
    SpaceMediaDirect,
    shares_a_seated_space,
)
from .services.space_media_gfs_fetcher import SpaceMediaGfsFetcher
from .services.space_media_gfs_responder import SpaceMediaGfsResponder
from .services.space_media_gfs_uploader import SpaceMediaGfsUploader
from .services.space_media_names import SpaceMediaNamer
from .services.space_media_sync_service import SpaceMediaSyncService
from .services.space_media_wanted import SpaceMediaWanted, SpaceMediaWantedProvider
from .services.space_member_directory import SpaceMemberDirectory
from .services.space_member_profile_federation_outbound import (
    SpaceMemberProfileFederationOutbound,
)
from .services.space_mentions import SpaceMentionResolver
from .services.space_moderation_federation import SpaceModerationFederation
from .services.space_moderation_service import SpaceModerationService
from .services.space_page_service import PageModerationHandler, SpacePageService
from .services.space_post_moderation import PostModerationHandler, SpacePostAttachments
from .services.space_post_outbound import SpacePostOutbound
from .services.space_public_inbound import (
    RELAY_KEY_WAIT_MAX_FRAMES,
    SpacePublicInbound,
)
from .services.space_public_outbound import SpacePublicOutbound
from .services.space_rsvp_mirror_bridge import SpaceRsvpMirrorBridge
from .services.space_service import own_inviter_proof
from .services.space_summary_service import SpaceSummaryService
from .services.space_sync_status import SpaceSyncStatusService
from .services.space_writer_cert_service import SpaceWriterCertService
from .services.space_writer_households import SEAT_ROLES, SpaceWriterHouseholds
from .services.space_zone_outbound import SpaceZoneOutbound
from .services.space_zone_service import SpaceZoneService
from .services.sticky_federation_outbound import StickyFederationOutbound
from .services.sticky_service import StickyModerationHandler, StickyService
from .services.storage_quota_service import StorageQuotaService
from .services.stt_service import SttService
from .services.system_album_bridge import SystemAlbumBridge
from .services.system_chat_policy import (
    HouseholdChatAccess,
    SpaceChatAccess,
    SystemChatPolicy,
)
from .services.task_federation_outbound import TaskFederationOutbound
from .services.task_service import SpaceTaskService, TaskModerationHandler, TaskService
from .services.theme_service import ThemeService
from .services.timetable_federation_outbound import TimetableFederationOutbound
from .services.timetable_service import SpaceTimetableService, TimetableService
from .services.typing_service import TypingService
from .services.url_update_outbound import UrlUpdateOutbound
from .services.user_move_service import UserMoveService
from .services.user_status_outbound import UserStatusOutbound
from .services.users_sync_outbound import UsersSyncOutbound
from .webrtc_ice import build_ice_servers, warn_if_no_turn, warn_if_turn_unusable

log = logging.getLogger(__name__)

#: ``User-Agent`` sent with every upstream map-tile fetch.
#:
#: The OSMF tile usage policy requires a request to identify the
#: application AND give the operators a way to reach whoever is running
#: it — a browser can send neither header, which is the whole reason the
#: tiles are proxied here. Keep the contact address reachable: it is what
#: OSM uses before blocking traffic, and losing it turns every map grey
#: again. (Home Assistant Core's ``map_tiles`` integration publishes
#: ``abuse@home-assistant.io`` for the same reason.)
MAP_TILE_USER_AGENT: str = (
    f"SocialHome/{__version__} (+https://social-home.io; abuse@social-home.io)"
)


async def _deliver_outbox_entry(
    federation_service: FederationService,
    federation_repo,
    peer_unpair: PeerUnpairService,
    entry,
    *,
    still_wanted=None,
) -> DeliveryOutcome | RetryAfter:
    """The :class:`OutboxProcessor` delivery callback.

    :func:`_redeliver_envelope` does the work; an ``UNPAIR`` that reached a
    verdict (delivered, or refused for good — the peer already forgot us)
    also ends the peer's unpair tombstone. ``still_wanted`` (the moderation
    queue's check) drops a retry the target may no longer receive — a
    pending item to a household that no longer reviews the space.
    """
    if still_wanted is not None and not await still_wanted(entry):
        return DeliveryOutcome.PERMANENT
    outcome = await _redeliver_envelope(federation_service, federation_repo, entry)
    # Only a verdict ends the tombstone: SUCCESS, or PERMANENT. TRANSIENT
    # and a throttled ``RetryAfter`` both mean "not delivered yet".
    if entry.event_type is FederationEventType.UNPAIR and outcome in (
        DeliveryOutcome.SUCCESS,
        DeliveryOutcome.PERMANENT,
    ):
        await peer_unpair.finish_unpair(entry.instance_id)
    return outcome


def _build_outbox_processor(
    app: web.Application,
    outbox_repo,
    federation_service: FederationService,
    federation_repo,
    peer_unpair: PeerUnpairService,
) -> OutboxProcessor:
    """The :class:`OutboxProcessor` that drains ``federation_outbox``.

    Each row is re-delivered by :func:`_deliver_outbox_entry` (a row queued
    with its sealed envelope is re-stamped + re-signed; a ref row, migration
    0145, has the stored payload sealed for its peer). ``after_prune``: once
    the retention sweep has failed an UNPAIR past its max age, that peer's
    unpair tombstone is purged. ``multi``: due ref rows of one multi
    payload to mailbox seats on one GFS go up as ONE upload (v_91); rows the
    moderation check refuses stay single. The federation service wakes it
    when a broadcast queued a multi payload — it is the only multi sender.
    Both tell the sync status when a space's rows are queued or leave the
    queue (its "N waiting to send", migration 0150).
    """

    def _still_wanted():
        """The moderation queue's check, once its service is wired."""
        moderation = app.state.get(K.space_moderation_service_key)
        return moderation.outbox_entry_wanted if moderation is not None else None

    async def _deliver(entry):
        return await _deliver_outbox_entry(
            federation_service,
            federation_repo,
            peer_unpair,
            entry,
            still_wanted=_still_wanted(),
        )

    def _space_changed(space_id: str) -> None:
        """A space's rows were queued or left the queue: the sync status
        frames its "N waiting to send" if it moved (once it is wired)."""
        status = app.state.get(K.space_sync_status_key)
        if status is not None:
            status.outbox_changed(space_id)

    processor = OutboxProcessor(
        outbox_repo,
        _deliver,
        after_prune=peer_unpair.sweep_tombstones,
        multi=federation_service,
        space_changed=_space_changed,
    )
    federation_service.attach_outbox_wake(
        processor.wake, still_wanted=_still_wanted, space_changed=_space_changed
    )
    return processor


def _parse_retry_after_s(value: str | None) -> float | None:
    """``Retry-After`` as delta-seconds, or ``None`` when absent/unusable.

    Only the delta-seconds form is honoured — our own inbox sends it
    (``routes/federation.py``). The HTTP-date form is ignored rather than
    trusted against a peer's clock; the caller falls back to the backoff.
    """
    if not value:
        return None
    try:
        seconds = int(value.strip())
    except ValueError:
        return None
    return float(seconds) if seconds >= 0 else None


def _throttled_outcome(entry, resp) -> DeliveryOutcome | RetryAfter:
    """Outcome for an inbox that answered 429: always a retry, never a drop."""
    retry_after_s = _parse_retry_after_s(resp.headers.get("Retry-After"))
    log.info(
        "outbox: %s rate-limited %s (HTTP 429) — retrying %s",
        entry.instance_id,
        entry.id,
        f"after its Retry-After of {int(retry_after_s)}s"
        if retry_after_s is not None
        else "on the backoff schedule",
    )
    if retry_after_s is None:
        return DeliveryOutcome.TRANSIENT
    return RetryAfter(seconds=retry_after_s)


async def _redeliver_envelope(
    federation_service: FederationService,
    federation_repo,
    entry,
) -> DeliveryOutcome | RetryAfter:
    """Re-POST a previously-built envelope from an :class:`OutboxEntry`.

    The envelope JSON stored in ``payload_json`` is already signed and
    encrypted from the original :meth:`FederationService.send_event`
    call. Before POSTing we re-stamp + re-sign it with a fresh
    ``timestamp`` via :meth:`FederationService.resign_for_redelivery`
    (same ``msg_id`` / ``encrypted_payload``) so an entry queued more
    than ±300s ago is no longer dropped for clock skew — without this a
    NEVER_DROP event (ban / key revocation / SPACE_DISSOLVED) to any
    peer offline longer than 5 min was silently lost.

    Status code mapping:

    * 2xx → :attr:`DeliveryOutcome.SUCCESS`.
    * 429 → :attr:`DeliveryOutcome.TRANSIENT`, or :class:`RetryAfter`
      when the inbox sent a delta-seconds ``Retry-After``. A rate limit is
      back-pressure ("later"), not a refusal ("never"): dropping it lost
      unrelated envelopes (an UNPAIR, a replayed highlight) to one echo
      storm. Bounded like any transient failure — :data:`MAX_ATTEMPTS`,
      the 7-day TTL and the per-peer pending cap.
    * 410 ``{"code": "REPLAY"}`` → :attr:`DeliveryOutcome.SUCCESS`: the
      peer says it already holds this envelope — a POST of ours that
      timed out while it was still working on it, then this retry
      (:mod:`socialhome.federation.inbox_reply`). Delivered, not
      "permanently rejected".
    * other 4xx → :attr:`DeliveryOutcome.PERMANENT` (drop). The federation
      inbox returns 4xx for several distinct reasons — most are
      genuinely "the receiver has this state already" (success-
      equivalent) and the rest are "the receiver will never accept
      this envelope" (irrecoverable). Either way retrying won't help.
      Timestamp skew is **no longer** a drop reason: the envelope is
      re-signed with a fresh timestamp on every attempt. The remaining
      terminal reasons are:

      * **410 without the duplicate code** — a peer that predates the
        code and already saw this ``msg_id`` (their state is consistent
        with ours), or one whose answer was rewritten on the way.
      * **403 banned / signature invalid** — receiver refuses this
        sender. Dropping the entry is the right call: retrying gives
        the sender no path to recover, and the ban / key revocation
        is authoritative on the receiver side.
      * **400 / 404** — malformed envelope or unknown inbox. Same
        reasoning — the next attempt POSTs identical bytes.

    * 5xx, 408 (the request did not arrive whole), timeout, network error
      → :attr:`DeliveryOutcome.TRANSIENT`
      (reschedule with backoff) — unless the peer is a paired household
      we opted into the relay with (``RemoteInstance.gfs_relay``): it gets
      the connection-server relay first, and its acceptance is SUCCESS.

    A household with no inbox URL — seated from an invite link, or paired
    and opted into the relay — goes straight to the relay
    (:func:`_redeliver_via_gfs_relay`).
    """
    instance = await federation_repo.get_instance(
        entry.instance_id,
        include_unpairing=True,
    )
    if instance is None:
        # Peer was unpaired (the row in ``remote_instances`` is gone)
        # between the original ``send_event`` enqueue and this retry —
        # behaviour change vs. pre-:class:`DeliveryOutcome`, where this
        # path returned False and burned through MAX_ATTEMPTS before
        # giving up. Retrying serves no purpose: there is no row to
        # mark reachable, no URL to POST to, and the operator already
        # decided to drop the peer.
        log.warning("outbox: unknown instance %s — dropping", entry.instance_id)
        return DeliveryOutcome.PERMANENT

    # Unpair tombstone (§11): a peer we unpaired while it was offline gets
    # our queued UNPAIR and nothing else — and an UNPAIR goes to nobody
    # BUT a tombstone. The second half matters after a re-pair: the old
    # UNPAIR still queued for that household is superseded by the new
    # pairing and must never reach it.
    tombstoned = instance.status is PairingStatus.UNPAIRING
    if (entry.event_type is FederationEventType.UNPAIR) is not tombstoned:
        log.info(
            "outbox: dropping %s %s for %s — %s",
            entry.event_type.value,
            entry.id,
            entry.instance_id,
            "the peer is being unpaired"
            if tombstoned
            else "superseded, the peer is paired again",
        )
        return DeliveryOutcome.PERMANENT

    # Re-stamp + re-sign BEFORE the delivery try: a malformed / legacy /
    # suite-mismatched stored envelope can't be fixed by retrying, so a
    # parse/sign failure is PERMANENT (drop). Doing this inside the try
    # would turn a corrupt row into an immortal TRANSIENT retry — and for
    # the NEVER_DROP events this fix protects, that's a ceiling-backoff loop
    # that never ends. (A row whose stored sig_suite needs a signer this
    # node no longer has — e.g. a PQ suite after the PQ signer was removed —
    # also drops PERMANENT here; pre-fix it would have looped on skew. That's
    # correct: the node that originally signed it had the signer, so a missing
    # one is misconfiguration, not a transient condition.)
    try:
        if entry.payload_id is not None:
            # Migration 0145: a ref row stores no envelope — seal the stored
            # payload for this one peer now (its id as ``msg_id``).
            body = await federation_service.seal_outbox_entry(entry, instance)
        else:
            body = federation_service.resign_for_redelivery(entry.payload_json)
    except Exception as exc:
        log.warning(
            "outbox: undecodable entry %s — dropping: %s", entry.id, exc, exc_info=True
        )
        return DeliveryOutcome.PERMANENT

    if instance.source is InstanceSource.SPACE_SESSION or (
        instance.gfs_relay and not instance.remote_inbox_url
    ):
        # A household seated from an invite link — or a paired one that
        # opted into the relay and has no inbox URL — has nothing to POST
        # to: re-POSTing would target the empty string on every attempt
        # until the entry burns through MAX_ATTEMPTS. Its envelopes ride
        # the connection-server relay.
        return await _redeliver_via_gfs_relay(
            federation_service,
            entry,
            instance,
            body,
            fallback=False,
        )

    #: The inbox's status, or ``None`` when it never answered — decides
    #: whether an unanswered attempt may fall back to the relay below.
    https_status: int | None = None
    try:
        client = await federation_service._get_http_client()
        async with post_to_peer(
            client,
            instance.remote_inbox_url,
            content=body,
            headers={"Content-Type": "application/json"},
            timeout=total_timeout(10),
        ) as resp:
            https_status = resp.status_code
            if 200 <= resp.status_code < 300:
                await federation_repo.mark_reachable(entry.instance_id)
                return DeliveryOutcome.SUCCESS
            # A 408 is no answer of the inbox: the envelope never arrived whole.
            if 400 <= resp.status_code < 500 and resp.status_code != 408:
                # 4xx still proves reachability: the peer received the
                # HTTP request, ran our envelope through their §24.11
                # pipeline, and returned a deliberate refusal. The most
                # common case in the post-charset-bug fallout is 410
                # ``Replay detected`` on backlog entries the peer
                # already processed — without ``mark_reachable`` here
                # the ``RemoteInstance`` row stays stuck on its
                # last-seen ``unreachable_since`` value and the SPA's
                # online indicator never goes green even though every
                # outbox tick is succeeding from the receiver's view.
                await federation_repo.mark_reachable(entry.instance_id)
                if resp.status_code == 429:
                    return _throttled_outcome(entry, resp)
                if await inbox_holds_envelope(resp):
                    # Our earlier POST reached the peer and timed out on
                    # our side while it was still being worked on; this
                    # retry is its duplicate. The peer holds the envelope.
                    log.info(
                        "outbox: %s already holds %s — delivered",
                        entry.instance_id,
                        entry.id,
                    )
                    return DeliveryOutcome.SUCCESS
                # 404 ``No instance found`` is *transient*: the peer just
                # hasn't installed its RemoteInstance row for us yet,
                # which happens in the relay-pair handshake window where
                # our ``INSTANCE_CAPABILITIES_UPDATED`` (fired from the
                # synchronous ``PairingConfirmed`` bus subscriber) races
                # ahead of the ack reaching the peer. Retry through the
                # outbox so the envelope lands once the peer's mirror
                # catches up. Other 4xx (a 410 without the duplicate code,
                # 422 ``Malformed`` etc.) stay PERMANENT —
                # those are genuinely "the peer will never accept this".
                if resp.status_code == 404:
                    # WHO produced this 404 matters, and the status alone
                    # can't say. Our own inbox answers a rejected inbox id
                    # with ``{"error": "unknown_inbox"}``
                    # (``routes/federation`` ``_GENERIC_ERROR_BY_STATUS``),
                    # so a body carrying that marker means the peer's
                    # Social Home saw the request and refused it. A 404
                    # WITHOUT it came from something in front of the peer —
                    # most often, under ha/haos, the companion integration's
                    # ``/api/socialhome/inbox/{id}`` view not being
                    # registered because the integration isn't loaded. That
                    # needs fixing on the peer's Home Assistant, not by
                    # re-pairing, and it can appear with no Social Home
                    # change at all (an HA restart is enough).
                    peer_rejected = False
                    try:
                        head, _cut = await read_capped(resp.iter_bytes(), 200)
                        body_text = head.decode("utf-8", "replace")
                        peer_rejected = "unknown_inbox" in body_text
                    except Exception:  # pragma: no cover — diagnostics only
                        log.debug(
                            "_redeliver_envelope: fail-soft error ignored",
                            exc_info=True,
                        )
                        body_text = ""
                    # Bounded, not indefinite. The race this covers clears
                    # in seconds; beyond that the peer genuinely cannot
                    # resolve the inbox id we hold, and retrying the full
                    # ladder just burns ~8 hours and a PeerConnection per
                    # attempt to reach the same conclusion.
                    # Exception: an UNPAIR to a tombstone. A 404 not from
                    # the peer's Social Home says nothing about whether it
                    # still holds us — it has simply not been told yet.
                    # Dropping it would purge the tombstone and leave the
                    # peer paired to us for good, so it keeps retrying
                    # until the UNPAIR's own ``expires_at``.
                    unpair_blocked = (
                        entry.event_type is FederationEventType.UNPAIR
                        and not peer_rejected
                    )
                    if unpair_blocked or entry.attempts < PAIR_WINDOW_404_ATTEMPTS:
                        log.info(
                            "outbox: %s returned 404 for %s (%s) — attempt"
                            " %d, retrying (%s)",
                            entry.instance_id,
                            entry.id,
                            "peer's Social Home rejected the inbox id"
                            if peer_rejected
                            else "not from the peer's Social Home",
                            entry.attempts + 1,
                            "UNPAIR not delivered yet"
                            if unpair_blocked
                            else "pair-window race",
                        )
                        return DeliveryOutcome.TRANSIENT
                    if peer_rejected:
                        log.warning(
                            "outbox: %s still returns 404 for %s after %d"
                            " attempts — dropping. The peer's Social Home"
                            " cannot resolve the inbox id we hold for it:"
                            " either it has no pairing row for us (re-pair to"
                            " fix), or its row is still provisional because"
                            " an auto-pair ack never landed.",
                            entry.instance_id,
                            entry.id,
                            entry.attempts + 1,
                        )
                    else:
                        log.warning(
                            "outbox: %s still returns 404 for %s after %d"
                            " attempts — dropping. The response did not come"
                            " from the peer's Social Home (no 'unknown_inbox'"
                            " marker), so something in front of it answered:"
                            " under Home Assistant this is typically the"
                            " companion integration not being loaded, so its"
                            " /api/socialhome/inbox view isn't registered."
                            " Body was: %r",
                            entry.instance_id,
                            entry.id,
                            entry.attempts + 1,
                            body_text,
                        )
                    return DeliveryOutcome.PERMANENT
                log.warning(
                    "outbox: %s returned terminal HTTP %d for %s — dropping",
                    entry.instance_id,
                    resp.status_code,
                    entry.id,
                )
                return DeliveryOutcome.PERMANENT
            log.warning(
                "outbox: %s returned HTTP %d for %s",
                entry.instance_id,
                resp.status_code,
                entry.id,
            )
    except Exception as exc:
        # Same empty-message trap as the transport's send path — and worse
        # here, because this is the line that explains why an envelope is
        # being retried at all.
        log.debug(
            "outbox: redelivery error %s to %s: %s",
            entry.id,
            entry.instance_id,
            describe_exception(exc),
            exc_info=True,
        )
    # Every 2xx and other 4xx answered above. On a network error / timeout, a
    # 408 or a 5xx the peer's inbox was NOT reached, so a paired peer we opted
    # into the relay with gets the relay before the entry is rescheduled (any
    # other 4xx never does: that is the peer's own pipeline answering, and the relay
    # would earn the identical refusal).
    if instance.gfs_relay and https_failure_is_relayable(https_status):
        return await _redeliver_via_gfs_relay(
            federation_service,
            entry,
            instance,
            body,
            fallback=True,
        )
    return DeliveryOutcome.TRANSIENT


#: Failed mailbox attempts of one outbox row (multi uploads included)
#: after which a member seated from the host's directory gets the row
#: through the host hop instead: its GFS keeps failing (down, or a listed
#: GFS whose address stopped vetting) — the same bound after which a multi
#: payload goes per row (:data:`MULTI_MAX_TRANSIENT`).
MAILBOX_HOST_HOP_AFTER: int = MULTI_MAX_TRANSIENT


def _mailbox_out_of_reach(entry, error: str | None) -> bool:
    """Whether a failed mailbox send of *entry* is one a retry will not
    deliver: no mailbox in reach (its GFS left the space's signed list since
    the row was queued, or stopped proving mailboxes), a frame too large for
    the JSON relay with no binary route, or a GFS that kept failing for
    :data:`MAILBOX_HOST_HOP_AFTER` attempts. A throttle is never one."""
    if error in (TRANSPORT_ERROR_NO_MAILBOX, DELIVERY_ERROR_RELAY_TOO_LARGE):
        return True
    return (
        error != DELIVERY_ERROR_RELAY_THROTTLED
        and entry.attempts >= MAILBOX_HOST_HOP_AFTER
    )


async def _redeliver_via_gfs_relay(
    federation_service: FederationService,
    entry,
    instance,
    body: bytes | str,
    *,
    fallback: bool,
) -> DeliveryOutcome:
    """Redeliver one outbox entry through the connection-server relay.

    Reaches the transport facade's one relay selection point
    (:meth:`FederationTransport.send_via_gfs_relay`): a link-joined
    household goes to the server that introduced the pair, a paired one
    round-robin over its confirmed routes.

    ``fallback`` says whether the relay is the peer's ONLY tier (``False``
    — a link-joined household, or a paired one with no inbox URL) or a
    second attempt after the HTTPS inbox was not reached (``True``). It
    decides what a failure means: with no other tier a too-large frame is
    PERMANENT (it can never fit), but after an HTTPS failure the inbox may
    come back, so every relay failure stays TRANSIENT.
    """
    transport = federation_service.transport
    if transport is None:
        if fallback:
            return DeliveryOutcome.TRANSIENT
        log.warning(
            "outbox: %s is reachable only through the connection-server "
            "relay, which is not wired — dropping",
            entry.instance_id,
        )
        return DeliveryOutcome.PERMANENT
    envelope_dict = nbjson.loads(body)
    result = None
    if not fallback:
        try:
            # v_87 — a row too large for a JSON relay envelope goes as one
            # binary relay frame (``None``: the JSON envelope below).
            result = await federation_service.relay_outbox_frame(
                entry, instance, envelope_dict
            )
        except ValueError as exc:
            log.warning("outbox: unusable entry %s — dropping: %s", entry.id, exc)
            return DeliveryOutcome.PERMANENT
    if result is None:
        result = await transport.send_via_gfs_relay(
            instance=instance,
            envelope_dict=envelope_dict,
        )
    if not result.ok and _mailbox_out_of_reach(entry, result.error):
        # A member seated from the host's directory whose mailbox frame a
        # retry will not deliver: the space's host carries it (only such a
        # seat's stored payload — ``host_hop_outbox_entry`` says None else).
        try:
            hopped = await federation_service.host_hop_outbox_entry(entry, instance)
        except ValueError as exc:
            log.warning("outbox: unusable entry %s — dropping: %s", entry.id, exc)
            return DeliveryOutcome.PERMANENT
        if hopped is not None:
            return hopped
    if result.ok:
        # NO ``mark_reachable`` here. The relay answers a uniform 202
        # to every well-formed envelope — recipient online, offline,
        # or not a client of that server at all — because any other
        # answer would be a presence oracle. That 202 is an
        # ACCEPTANCE, not a delivery, so it cannot clear the
        # household's ``unreachable_since``; an inbound envelope
        # from them is what proves they are there. It IS recorded as
        # a relay acceptance for the operator's diagnostics.
        federation_service.note_relay_accepted(entry.instance_id)
        return DeliveryOutcome.SUCCESS
    if not fallback and result.error == DELIVERY_ERROR_RELAY_TOO_LARGE:
        # Deterministic: the envelope is over the relay's JSON cap and
        # cannot go as a binary relay frame either (the peer is below
        # v_87, its GFS carries none, or not even a frame fits it) — and
        # will be on every retry too. Retrying spends the whole attempt budget
        # re-deriving one length compare and then reports a
        # permanent condition as a transient one. The transport
        # already logged a WARNING naming the peer, event type and
        # size, so this drop is not silent.
        return DeliveryOutcome.PERMANENT
    return DeliveryOutcome.TRANSIENT


def _build_gfs_route_resolver(
    *,
    federation_repo: AbstractFederationRepo,
    gfs_connection_repo: AbstractGfsConnectionRepo,
) -> Callable[[str], Awaitable[list[str]]]:
    """The relay-route resolver :class:`FederationTransport` reads per send.

    Maps a paired peer's confirmed routes (``peer_gfs_routes`` — each one
    of OUR ``gfs_connections`` ids) to the base URLs of those connections,
    keeping only connections that are active right now, in the routes'
    stable order. ``gfs_connections.inbox_url`` is the server's base URL.
    """

    async def _resolve(instance_id: str) -> list[str]:
        routes = await federation_repo.list_gfs_routes(instance_id)
        if not routes:
            return []
        active = {
            conn.id: conn.inbox_url
            for conn in await gfs_connection_repo.list_active()
            if conn.status == "active" and conn.inbox_url
        }
        return [
            active[route.gfs_connection_id]
            for route in routes
            if route.gfs_connection_id in active
        ]

    return _resolve


def _build_gfs_relay_inbound(
    *,
    federation_service: FederationService,
    keywrap_private_key: bytes,
    invite_coordinator: SpaceInviteTokenRedeemCoordinator,
    gfs_connection_repo: AbstractGfsConnectionRepo,
    rate_limiter: RateLimiter,
) -> GfsRelayInbound:
    """Build the inbound leg of the connection-server envelope relay."""
    return GfsRelayInbound(
        federation=federation_service,
        keywrap_private_key=keywrap_private_key,
        invite_coordinator=invite_coordinator,
        gfs_connection_repo=gfs_connection_repo,
        rate_limiter=rate_limiter,
    )


def _build_gfs_mailboxes(
    *,
    repos: SimpleNamespace,
    key_manager: KeyManager,
    gfs_connection_service: GfsConnectionService,
    identity: IdentityMaterial,
    instance_id: str,
    gfs_relay_inbound: GfsRelayInbound,
    gfs_envelope_sender: GfsEnvelopeSender,
) -> tuple[GfsMailboxService, SpaceMemberDirectory]:
    """v_89 — this household's ONE mailbox per GFS (frames on it handed to
    the relay's inbound leg) and the member directory on top of it."""
    # Every mailbox request rides its own cookie-less session with no
    # keep-alive: no pooled connection carries mailbox traffic next to the
    # identified one, and no cookie of the identified session reaches a
    # mailbox. Closed by stop().
    mailbox_session = new_client(cookie_jar=False, limits=Limits(keepalive=False))
    gfs_envelope_sender.attach_mailbox_session(mailbox_session)
    mailboxes = GfsMailboxService(
        mailbox_session=mailbox_session,
        instance_config=repos.instance_config,
        key_manager=key_manager,
        gfs_repo=repos.gfs_connection,
        gfs_service=gfs_connection_service,
        instance_id=instance_id,
        identity_seed=identity.identity_seed,
    )

    async def _inbound(frame: dict | bytes, keys) -> object:
        return await gfs_relay_inbound.handle_mailbox_frame(frame, keys=keys)

    mailboxes.attach_inbound(_inbound)
    directory = SpaceMemberDirectory(
        space_repo=repos.space,
        federation_repo=repos.federation,
        mailboxes=mailboxes,
        instance_id=instance_id,
        identity_seed=identity.identity_seed,
        identity_pk=identity.identity_public_key,
        keywrap_pk=identity.keywrap_public_key,
        keywrap_sig=identity.keywrap_sig,
        # Who acts as a space's host: its owner, or the delegated admin
        # that invited us (``federation/host_equivalence.py``).
        remote_member_repo=repos.space_remote_member,
    )
    return mailboxes, directory


def _build_gfs_join_requests(
    *,
    federation_service: FederationService,
    repos: SimpleNamespace,
    bus: EventBus,
    relay_sender: GfsEnvelopeSender,
    identity,
    rate_limiter: RateLimiter,
) -> GfsJoinRequestCoordinator:
    """ "Ask to join" through the GFS (v_84): our own published key-wrap
    key + binding signature (never a fresh key) and the relay sender; the
    host's keys come off the GFS listing (authority-signed, pinned)."""
    return GfsJoinRequestCoordinator(
        federation=federation_service,
        federation_repo=repos.federation,
        space_repo=repos.space,
        public_space_repo=repos.public_space,
        user_repo=repos.user,
        bus=bus,
        relay_sender=relay_sender,
        keywrap_public_key=identity.keywrap_public_key,
        keywrap_sig=identity.keywrap_sig,
        rate_limiter=rate_limiter,
    )


def _build_gfs_route_discovery(
    *,
    federation_service: FederationService,
    federation_repo: AbstractFederationRepo,
    gfs_connection_repo: AbstractGfsConnectionRepo,
    gfs_connection_service: GfsConnectionService,
) -> tuple[GfsRouteDiscoveryService, GfsRouteDiscoveryScheduler]:
    """Shared-GFS route discovery (v_53): the probe / ack service, its
    inbound handlers on the registry, and the scheduler that drives it.

    Probes go only through our own connections whose server proved the
    ``envelope_relay`` capability — the same signed-capability check the
    relay sender uses.
    """
    service = GfsRouteDiscoveryService(
        federation=federation_service,
        federation_repo=federation_repo,
        gfs_connection_repo=gfs_connection_repo,
        envelope_relay_supported=gfs_connection_service.envelope_relay_supported,
    )
    service.attach_to(federation_service)
    return service, GfsRouteDiscoveryScheduler(service)


def _build_pairing_gfs_reach(
    *,
    gfs_connection_repo: AbstractGfsConnectionRepo,
    gfs_connection_service: GfsConnectionService,
    relay_sender: GfsEnvelopeSender,
    identity,
    route_discovery: GfsRouteDiscoveryService,
) -> PairingGfsReach:
    """GFS reach for §11 pairing codes: our own relay-capable connections
    (the same signed-capability check the relay sender uses), our
    published key-wrap key + binding signature (never a fresh key), the
    relay sender, and route discovery for a freshly confirmed pair."""
    return PairingGfsReach(
        gfs_connection_repo=gfs_connection_repo,
        envelope_relay_supported=gfs_connection_service.envelope_relay_supported,
        relay_sender=relay_sender,
        keywrap_public_key=identity.keywrap_public_key,
        keywrap_sig=identity.keywrap_sig,
        probe_peer=route_discovery.probe_peer,
    )


def _build_gfs_server_selection(
    *,
    repos: SimpleNamespace,
    bus: EventBus,
    gfs_connection_service: GfsConnectionService,
) -> GfsServerSelectionService:
    """The owner's signed GFS list (``spaces.gfs_servers``, migration 0093):
    re-derived after every listing change and every config change of a space
    we own, and sent to the members in a config change. Signs nothing until
    the household identity is attached at startup. Its read side tells the
    connection service where a space's items go (v_57)."""
    selection = GfsServerSelectionService(
        space_repo=repos.space,
        gfs_repo=repos.gfs_connection,
        bus=bus,
        user_repo=repos.user,
        gfs_connection_service=gfs_connection_service,
    )
    gfs_connection_service.attach_on_listings_changed(selection.sync_snapshot)
    gfs_connection_service.attach_change_lock(selection.changing)
    # v_57 — every send to a space's GFSs (member publish, delegated-admin
    # notices, the host relay) reaches every server on the owner's list.
    gfs_connection_service.attach_member_servers(selection.member_servers)
    # A disconnected GFS leaves the owner's private-channel lists too (the
    # FK cascade that removes its rows bypasses every service).
    gfs_connection_service.attach_on_removed(selection.on_connection_removed)
    selection.wire()
    return selection


def _build_space_gfs_needed(
    app: web.Application,
    *,
    repos: SimpleNamespace,
    bus: EventBus,
    notification_service: NotificationService,
    gfs_server_selection: GfsServerSelectionService,
    gfs_connection_service: GfsConnectionService,
) -> SpaceGfsNeededService:
    """The household admins' bell while this household stands in for a
    space's host but isn't on every GFS of it: checked when the seat
    arrives, on an applied owner config (a new GFS list), on a new GFS
    connection and once at startup. Local only. Whether we stand in is
    asked of the space service in ``app`` at call time — startup swaps it
    for one that knows the real instance id."""
    needed = SpaceGfsNeededService(
        space_repo=repos.space,
        notifications=notification_service,
        bus=bus,
        stands_in=lambda space: app[K.space_service_key].stands_in_for_host(space),
        describe=gfs_server_selection.describe,
    )
    needed.wire()
    gfs_connection_service.attach_on_connected(needed.on_connection_added)
    return needed


def _build_peer_gfs_relay(
    *,
    federation_repo: AbstractFederationRepo,
    capabilities_outbound: CapabilitiesOutbound,
    route_discovery: GfsRouteDiscoveryService,
    bus: EventBus,
) -> PeerGfsRelayService:
    """The per-connection GFS fallback switch (v_54): our key-wrap key
    rides the capabilities announcement to the one peer, then route
    discovery probes it — and again as soon as the peer's key arrives."""
    service = PeerGfsRelayService(
        federation_repo=federation_repo,
        send_capabilities=capabilities_outbound.resend_to,
        probe_peer=route_discovery.probe_peer,
        forget_probes=route_discovery.forget_peer,
        bus=bus,
    )
    service.wire()
    return service


def _build_gfs_cleanup_scheduler(
    gfs_connection_service: GfsConnectionService,
    gfs_channels: GfsChannelService | None,
) -> GfsCleanupScheduler:
    """The periodic retry of what a GFS still owes after a space key
    rotation: space key re-pins (listings and withdrawn listings) and a
    private space's channel unregisters. Each step sends only what is still
    owed."""
    steps: list[tuple[str, Callable[[], Awaitable[int]]]] = [
        ("space key re-pins still owed", gfs_connection_service.repin_owed)
    ]
    if gfs_channels is not None:
        steps.append(("channel unregisters confirmed", gfs_channels.withdraw_pending))
    return GfsCleanupScheduler(steps)


def _wire_space_authority_rotation(
    *,
    bus: EventBus,
    space_repo,
    remote_member_repo,
    own_instance_id: str,
    federation_service,
    federation_repo,
    space_crypto,
    space_service,
    gfs_connection_service,
    writer_certs: SpaceWriterCertService | None = None,
) -> SpaceAuthorityRotationService:
    """Build + wire :class:`SpaceAuthorityRotationService` (v_44)."""
    svc = SpaceAuthorityRotationService(
        space_repo=space_repo,
        remote_member_repo=remote_member_repo,
        bus=bus,
        own_instance_id=own_instance_id,
    )
    svc.attach_federation(federation_service, federation_repo)
    svc.attach_space_crypto(space_crypto)
    svc.attach_space_service(space_service)
    space_service.attach_authority_rotation(svc)
    svc.attach_gfs(gfs_connection_service)
    if writer_certs is not None:
        svc.attach_writer_certs(writer_certs)
    svc.wire()
    svc.attach_to(federation_service)
    return svc


#: Channel frames one channel may bring this household per minute, before
#: any decrypt / verify. v_97, sized for an ACTIVE 10 000-seat space (owner
#: 2026-11-27): a GFS admits at most 1 200 items a minute into a channel
#: (cluster-wide, ``CHANNEL_PUBLISH_MAX_PER_MINUTE`` — this package does not
#: import the server's); the household reads a channel on one GFS (owner
#: Q8 A: one seat, failover), and a ring fetch pages 500 items every 20 s —
#: 1 500 a minute. A household watching the space gets BOTH on one key —
#: live pushes at the channel's cap and the fetch of what it missed — so
#: the budget is their sum (2 700) with room to spare: a viewer opening a
#: busy space that is behind catches up instead of dropping fetched frames
#: and gapping (10k review, finding 7). A frame dropped here keeps the ring
#: cursor before it: it comes again on the next fetch (a copy from a second
#: GFS is a duplicate anyway). Space sync heals the rest.
GFS_CHANNEL_FRAMES_PER_MINUTE: int = 3_000

#: Channel frames per minute across EVERY channel — the household-wide
#: ceiling, as for every other relayed frame (``RELAY_ENVELOPE_INBOUND_LIMIT``).
#: Charged only for a well-formed channel id with room left in its own
#: budget, so a GFS inventing channel ids mints at most this many 32-hex
#: per-channel keys a minute. Two channels at their full rate (four busy
#: ones at the live cap); at 100 a second the decrypt + Ed25519 verify stays
#: far below one core.
#: Residual: ONE misbehaving GFS can spend this ceiling and so delay the
#: channel frames of the household's other GFSs (it could already withhold
#: its own); the ring fetch and space sync heal.
GFS_CHANNEL_FRAMES_PER_MINUTE_ALL: int = 6_000

#: The limiter keys: ``gfs_channel:<channel_id>`` and the household-wide one.
GFS_CHANNEL_BUDGET_PREFIX: str = "gfs_channel:"
GFS_CHANNEL_BUDGET_ALL: str = "gfs_channel:*"

#: Idle per-channel keys are swept once the limiter holds this many keys:
#: the household-wide ceiling keeps live channel keys under 6 000, so a sweep
#: runs at most every couple of minutes however many ids a GFS invents.
GFS_CHANNEL_BUDGET_SWEEP_AT: int = 8192


def _gfs_channel_budget(limiter: RateLimiter, channel_id: object) -> bool:
    """Spend one channel frame of the household-wide and the per-channel
    budget on the federation inbound limiter; ``False`` (logged at WARNING,
    at most once a minute) when either is spent. A malformed channel id is
    refused before any key is made from it (the frame would be dropped
    later anyway)."""
    try:
        channel_id = valid_channel_id(channel_id)
    except InvalidChannelWire:
        return False
    if limiter.key_count > GFS_CHANNEL_BUDGET_SWEEP_AT:
        limiter.prune(window_s=60, prefix=GFS_CHANNEL_BUDGET_PREFIX)
    per_channel = f"{GFS_CHANNEL_BUDGET_PREFIX}{channel_id}"
    if (
        limiter.has_room(per_channel, limit=GFS_CHANNEL_FRAMES_PER_MINUTE, window_s=60)
        and limiter.is_allowed(
            GFS_CHANNEL_BUDGET_ALL, limit=GFS_CHANNEL_FRAMES_PER_MINUTE_ALL, window_s=60
        )
        and limiter.is_allowed(
            per_channel,
            limit=GFS_CHANNEL_FRAMES_PER_MINUTE,
            window_s=60,
        )
    ):
        return True
    if limiter.is_allowed("gfs_channel_drop_warn", limit=1, window_s=60):
        log.warning(
            "gfs.channel: inbound channel frames over budget (%d a minute per "
            "channel, %d in all) — dropping before decrypt; space sync heals",
            GFS_CHANNEL_FRAMES_PER_MINUTE,
            GFS_CHANNEL_FRAMES_PER_MINUTE_ALL,
        )
    return False


async def dispatch_gfs_relay_frame(
    frame: dict,
    *,
    gfs_channels: GfsChannelService | None = None,
    inbound_limiter: RateLimiter | None = None,
) -> bool:
    """Route one inbound GFS fan-out frame to its consumer. ``True`` when it
    was handed on (applied, or held for its key / parent); ``False`` when it
    was dropped here — the v_97 ring client then keeps its cursor before it.

    The only space content a GFS relays to a household is an opaque channel
    frame (v_51 private, v_96 global): it names a channel, never a space or
    a household, and the channel service maps it locally. A channel frame
    first spends the channel budget on *inbound_limiter* (the federation
    inbound limiter): over it, it is dropped before any decrypt or signature
    check.

    Any other relay frame — the space-keyed ``space_post_public`` /
    ``space_item`` / key handoff / profiles bundle a GFS running the legacy
    code may still send — is dropped at DEBUG without being parsed further
    (nothing from it, an outer ``from_instance`` included, is logged).
    """
    if "channel_id" not in frame:
        log.debug("gfs.relay: dropping a non-channel relay frame (legacy GFS)")
        return False
    log.info(
        "gfs.relay.received: channel=%s event=%s",
        frame.get("channel_id"),
        frame.get("event_type"),
    )
    if gfs_channels is None:
        return False
    if inbound_limiter is not None and not _gfs_channel_budget(
        inbound_limiter, frame.get("channel_id")
    ):
        return False
    await gfs_channels.handle_frame(frame)
    return True


def _default_ice_servers(
    config: Config,
    *,
    hmac_user_id: str | None = None,
) -> list[dict]:
    """Build the WebRTC ICE-server list from :class:`Config`.

    When ``hmac_user_id`` is provided AND ``webrtc_turn_secret`` is
    set, the TURN credentials are derived via coturn's TURN-REST
    HMAC scheme (time-limited, no static secret on the wire) — this
    is the production-recommended setup. Falls back to the static
    ``webrtc_turn_user`` / ``webrtc_turn_cred`` pair when those are
    configured instead. Returned in the form expected by both
    ``RTCPeerConnection`` and ``aiolibdatachannel``.

    For the federation transport (server-to-server WebRTC) pass the
    local ``instance_id`` as ``hmac_user_id`` — that's a
    reasonable per-instance identity that's already stable + known
    to the operator. The SPA's ``/api/calls/ice-servers`` builds the
    same list per-user via the same helper.
    """
    return build_ice_servers(
        stun_url=config.webrtc_stun_url,
        turn_url=config.webrtc_turn_url,
        turn_user=config.webrtc_turn_user,
        turn_cred=config.webrtc_turn_cred,
        turn_secret=config.webrtc_turn_secret,
        turn_ttl_seconds=config.webrtc_turn_ttl_seconds,
        hmac_user_id=hmac_user_id,
    )


def _build_repos(db: AsyncDatabase):
    """Instantiate every repository for the given database.

    Returned as a :class:`types.SimpleNamespace` so service builders can
    pick attributes by name (``repos.user``, ``repos.post`` …). This is
    the only place that knows about :mod:`socialhome.repositories` —
    keep new repos here so :func:`create_app` stays narrow.
    """
    return SimpleNamespace(
        user=SqliteUserRepo(db),
        post=SqlitePostRepo(db),
        space=SqliteSpaceRepo(db),
        space_post=SqliteSpacePostRepo(db),
        notification=SqliteNotificationRepo(db),
        conversation=SqliteConversationRepo(db),
        task=SqliteTaskRepo(db),
        timetable=SqliteTimetableRepo(db),
        space_timetable=SqliteSpaceTimetableRepo(db),
        space_task=SqliteSpaceTaskRepo(db),
        calendar=SqliteCalendarRepo(db),
        space_cal=SqliteSpaceCalendarRepo(db),
        shopping=SqliteShoppingRepo(db),
        outbox=SqliteOutboxRepo(db),
        federation=SqliteFederationRepo(db),
        page=SqlitePageRepo(db),
        sticky=SqliteStickyRepo(db),
        highlight=SqliteHighlightRepo(db),
        moment=SqliteMomentRepo(db),
        bazaar=SqliteBazaarRepo(db),
        push_sub=SqlitePushSubscriptionRepo(db),
        gallery=SqliteGalleryRepo(db),
        media_transcode=SqliteMediaTranscodeRepo(db),
        media_reference=SqliteMediaReferenceRepo(db),
        space_key=SqliteSpaceKeyRepo(db),
        search=SqliteSearchRepo(db),
        theme=SqliteThemeRepo(db),
        cp=SqliteCpRepo(db),
        dm_routing=SqliteDmRoutingRepo(db),
        dm_media_outbox=SqliteDmMediaOutboxRepo(db),
        space_item_outbox=SqliteSpaceItemOutboxRepo(db),
        space_media_outbox=SqliteSpaceMediaOutboxRepo(db),
        app=SqliteAppRepo(db),
        app_group=SqliteAppGroupRepo(db),
        app_engine_state=SqliteAppEngineStateRepo(db),
        preferences=SqlitePreferencesRepo(db),
        presence=SqlitePresenceRepo(db),
        public_space=SqlitePublicSpaceRepo(db),
        peer_space_directory=SqlitePeerSpaceDirectoryRepo(db),
        space_remote_member=SqliteSpaceRemoteMemberRepo(db),
        space_author_profile=SqliteSpaceAuthorProfileRepo(db),
        moment_public_registration=SqliteMomentPublicRegistrationRepo(db),
        moment_public_follow=SqliteMomentPublicFollowRepo(db),
        moment_public_key=SqliteMomentPublicKeyRepo(db),
        moment_public_share=SqliteMomentPublicShareRepo(db),
        space_proposal=SqliteSpaceProposalRepo(db),
        space_remote_location=SqliteSpaceRemoteLocationRepo(db),
        poll=SqlitePollRepo(db),
        space_poll=SqliteSpacePollRepo(db),
        gfs_connection=SqliteGfsConnectionRepo(db),
        call=SqliteCallRepo(db),
        profile_picture=SqliteProfilePictureRepo(db),
        space_cover=SqliteSpaceCoverRepo(db),
        space_icon=SqliteSpaceIconRepo(db),
        space_bot=SqliteSpaceBotRepo(db),
        alias=SqliteAliasRepo(db),
        pairing_relay=SqlitePairingRelayRepo(db),
        space_zone=SqliteSpaceZoneRepo(db),
        household_zone=SqliteHouseholdZoneRepo(db),
        space_sync_watermark=SqliteSpaceSyncWatermarkRepo(db),
        space_sync_page=SqliteSpaceSyncPageRepo(db),
        space_media_ref=SqliteSpaceMediaRefRepo(db),
        password_reset=SqlitePasswordResetRepo(db),
        local_area_attempt=SqliteLocalAreaAttemptRepo(db),
        auth_audit_log=SqliteAuthAuditLogRepo(db),
        peer_user_visibility=SqlitePeerUserVisibilityRepo(db),
        instance_config=SqliteInstanceConfigRepo(db),
    )


def _wire_federation_stack(
    *,
    app: web.Application,
    config: Config,
    db: AsyncDatabase,
    bus: EventBus,
    http_session: AsyncClient,
    key_manager: KeyManager,
    identity,
    federation_repo,
    outbox_repo,
    conversation_repo,
    space_post_repo,
    space_repo,
    peer_space_directory_repo,
    space_remote_member_repo,
    space_remote_location_repo,
    space_cover_repo,
    space_icon_repo,
    user_repo,
    profile_picture_repo,
    page_repo,
    page_conflict_service,
    sticky_repo,
    highlight_repo,
    moment_repo,
    space_task_repo,
    space_calendar_repo,
    calendar_repo,
    space_poll_repo,
    gallery_repo,
    bazaar_repo,
    space_crypto,
    reconnect_queue,
    idempotency_cache,
    typing_service,
    dm_service,
    dm_media_sync_service,
    space_media_sync_service,
    dm_routing_service,
    dm_routing_repo,
    dm_media_outbox_repo,
    space_media_outbox_repo,
    presence_service,
    online_status_service,
    report_service,
    report_repo,
    pairing_relay_repo,
    space_zone_repo,
    space_sync_watermark_repo,
    space_sync_page_repo,
    presence_repo,
    ws_manager,
    peer_user_visibility_repo,
    media_reference_repo,
    space_timetable_repo,
    preferences_repo,
    local_area_budget: LocalAreaBudget,
):
    """Build :class:`FederationService` + attach the whole federation stack.

    Extracted from ``_on_startup`` so the wiring order is a readable flat
    sequence rather than 200 lines nested under the startup hook. Returns
    a :class:`SimpleNamespace` with the handles callers need:

    * ``federation_service`` — the built service (already has session,
      replay cache warmed, sync manager / typing / presence / dm-routing
      attached, plus the FederationInboundService bridge).
    * ``sync_manager`` — returned so the outer scope can stash it in
      ``app[K.sync_session_manager_key]``.
    * ``inbound_service`` — registered for the ``K.federation_inbound_service_key``.
    * ``pairing_relay_queue`` — §11.9 queue, already wired to the bus.
    """
    federation_service = FederationService(
        db=db,
        federation_repo=federation_repo,
        outbox_repo=outbox_repo,
        key_manager=key_manager,
        bus=bus,
        own_instance_id=identity.instance_id,
        own_identity_seed=identity.identity_seed,
        own_identity_pk=identity.identity_public_key,
        # ``hmac_user_id`` matters: without it a ``webrtc_turn_secret``
        # deployment gets TURN entries carrying no username/credential.
        # This list is not idle — space sync reads it and ships it to the
        # peer inside SPACE_SYNC_OFFER, so a credential-less entry is
        # advertised to the far side, coturn rejects it, and the session
        # quietly falls back to HTTPS. The transport builds its own list
        # with the id further down; these two must agree.
        ice_servers=_default_ice_servers(
            config,
            hmac_user_id=identity.instance_id,
        ),
        own_pq_seed=identity.pq_seed,
        own_pq_pk=identity.pq_public_key,
        sig_suite=config.federation_sig_suite,
    )
    federation_service.attach_session(http_session)
    # Enables the §24.11 receiver-side deprovisioned-author filter so
    # envelopes from a remote user we've marked ``deprovisioned_at``
    # (e.g. via an inbound ``USER_REMOVED``) get dropped before
    # dispatch — backstops the sender-side per-pair gate for events
    # that arrived via mesh relay (Momentum 3-hop).
    federation_service.attach_user_repo(user_repo)
    # §24.11 step 12 — read-only-Follower gate. A household that
    # redeemed a Follower invite link sits in ``space_instances`` (so it
    # receives the content stream and the epoch key) and holds a
    # ``role='subscriber'`` seat; every space-content write it sends is
    # refused here rather than trusted to its own local gate. Wired on
    # EVERY household, not just a host: space content fans out
    # peer-to-peer from the originating household, so a member household
    # receives a follower's writes directly.
    federation_service.attach_space_write_gate(
        space_repo,
        space_remote_member_repo,
    )

    async def _get_max_seq(space_id: str) -> int:
        row = await db.fetchone(
            "SELECT MAX(seq) AS m FROM space_posts WHERE space_id=?",
            (space_id,),
        )
        return int(row["m"] or 0) if row else 0

    async def _check_member(space_id: str, instance_id: str) -> bool:
        row = await db.fetchone(
            "SELECT 1 FROM space_instances WHERE space_id=? AND instance_id=?",
            (space_id, instance_id),
        )
        return row is not None

    async def _owner_statement_for(space_id: str) -> dict | None:
        # Migration 0093: what a household we never seated is answered with —
        # only for a space we OWN with delegated admins (the only case an
        # inviter other than us can exist).
        space = await space_repo.get(space_id)
        if space is None:
            return None
        return owner_statement_for_delegated(federation_service, space, owned_only=True)

    async def _sync_inviter_proof_for(space_id: str) -> dict | None:
        # Migration 0093: as a delegated admin, re-prove the seed of the key
        # we pin to the households we invited (they check who sends it).
        space = await space_repo.get(space_id)
        if space is None or not space.features.delegated_admin_authority:
            return None
        return await own_inviter_proof(
            space_repo, space, federation_service.own_instance_id
        )

    async def _sync_owner_statement_for(space_id: str) -> dict | None:
        space = await space_repo.get(space_id)
        if space is None:
            return None
        return owner_statement_for_delegated(federation_service, space)

    sync_manager = SyncSessionManager(
        federation_repo,
        get_max_seq=_get_max_seq,
        check_member=_check_member,
        reject_reason=make_sync_reject_reason(
            space_repo,
            space_remote_member_repo,
            own_instance_id=lambda: federation_service.own_instance_id,
        ),
        owner_statement_for=_owner_statement_for,
    )
    federation_service.attach_sync_manager(sync_manager)
    federation_service.attach_idempotency_cache(idempotency_cache)
    federation_service.attach_typing_service(typing_service)
    typing_service.attach_federation(federation_service, identity.instance_id)
    dm_service.attach_federation(
        federation_service,
        federation_repo,
        identity.instance_id,
    )
    report_service.attach_federation(
        federation_service,
        identity.instance_id,
    )
    report_service.watch_seats(bus)
    # A household that (again) reviews a space asks its host with a §25.6
    # BEGIN; the host re-sends the pending reports then.
    federation_service._event_registry.register(
        FederationEventType.SPACE_SYNC_BEGIN, report_service.on_sync_begin
    )
    dm_routing_service.attach_federation(
        federation_service,
        own_instance_id=identity.instance_id,
    )
    # DM media sync needs federation to dispatch DM_MEDIA_BLOB
    # events; wire it now that the federation service exists.
    dm_media_sync_service.attach_federation(federation_service)
    space_media_sync_service.attach_federation(federation_service)
    federation_service.attach_dm_routing(dm_routing_service)
    federation_service.attach_presence_service(presence_service)
    # Online status (session presence) — federation hooks both ways:
    # outbound transitions fan to confirmed peers; inbound USER_ONLINE /
    # USER_IDLE / USER_OFFLINE events update the remote-state cache so
    # household members on a paired instance get their dot.
    federation_service.attach_online_status_service(online_status_service)
    online_status_service.attach_federation(
        federation_service=federation_service,
        federation_repo=federation_repo,
        own_instance_id=identity.instance_id,
        visibility_repo=peer_user_visibility_repo,
    )
    # §CP.F2: no online state of a protected account to a blocked person's
    # household.
    online_status_service.attach_child_protection(app[K.child_protection_service_key])

    # §Momentum outbound is constructed first so the inbound handler
    # can hand it off as the relay bridge — the inbound calls
    # ``relay_inbound`` to forward an envelope another hop.
    # §Momentum-relay-policy gate — instance ban + open-report
    # short-circuit. Wired into both the inbound persist path and
    # every outbound fan-out / relay path.
    household_instance_ban_repo = SqliteHouseholdInstanceBanRepo(db)
    relay_policy = RelayPolicy(
        ban_repo=household_instance_ban_repo,
        report_repo=report_repo,
    )

    moment_federation_outbound = MomentFederationOutbound(
        bus=bus,
        federation_service=federation_service,
        federation_repo=federation_repo,
        user_repo=user_repo,
        relay_policy=relay_policy,
        visibility_repo=peer_user_visibility_repo,
    )
    # §CP.F2: nothing of a protected account to a blocked person's household.
    moment_federation_outbound.attach_child_protection(
        app[K.child_protection_service_key]
    )
    moment_federation_outbound.wire()
    # v_67 — reactions reach authors further away: the origin's key-wrap key
    # on creates, return tokens on relays, MOMENT_REACTION_ROUTED inbound.
    # Its key material is attached in the startup hook.
    moment_reaction_router = MomentReactionRouter(
        bus=bus,
        federation_service=federation_service,
        federation_repo=federation_repo,
        moment_repo=moment_repo,
        user_repo=user_repo,
        ban_repo=household_instance_ban_repo,
    )
    moment_reaction_router.attach_child_protection(app[K.child_protection_service_key])
    moment_reaction_router.attach_to(federation_service)
    moment_federation_outbound.attach_reaction_router(moment_reaction_router)
    # v_69 — everyone sees the full reaction count: this household's
    # moments' totals at checkpoints (started at startup), and the totals
    # other households send for theirs (MOMENT_REACTIONS_COUNTED inbound).
    moment_reaction_counts = MomentReactionCounts(
        bus=bus,
        federation_service=federation_service,
        moment_repo=moment_repo,
        user_repo=user_repo,
        outbound=moment_federation_outbound,
    )
    moment_reaction_counts.attach_child_protection(app[K.child_protection_service_key])
    moment_reaction_counts.attach_to(federation_service)

    # §24.11 authorship: the users a space-content payload names must be
    # seated on the household that signed it. Writes naming a user (or
    # coming from a household) the roster mirror has no row for at all wait
    # in the bounded seat buffer until that seat lands, then replay.
    pending_seat_buffer = PendingSeatBuffer()
    federation_service.attach_pending_seat_buffer(pending_seat_buffer)
    space_authorship = SpaceAuthorship(
        space_repo=space_repo,
        remote_member_repo=space_remote_member_repo,
        user_repo=user_repo,
        pending=pending_seat_buffer,
        # The senders' proto_version: a v_42 sender always names its actor.
        federation_repo=federation_repo,
    )
    # A comment / reaction / edit / delete that overtook the post (or the
    # parent comment) it references on another delivery path waits here and
    # replays when the parent lands — shared by the federated handlers and
    # the GFS member-publish door (``SpacePublicInbound``).
    # Subscribed to the bus late (``attach_bus`` below the outbound / realtime
    # wiring), so a post's own fan-out runs before the replays it releases.
    pending_parent_buffer = PendingParentBuffer()

    inbound_service = FederationInboundService(
        bus=bus,
        conversation_repo=conversation_repo,
        space_post_repo=space_post_repo,
        space_repo=space_repo,
        user_repo=user_repo,
        highlight_repo=highlight_repo,
        moment_repo=moment_repo,
        moment_outbound=moment_federation_outbound,
        profile_picture_repo=profile_picture_repo,
        report_service=report_service,
        dm_routing_repo=dm_routing_repo,
        relay_policy=relay_policy,
        # v_3 DM media — receiver writes the embedded preview here
        # on DM_MESSAGE, then the full bytes from DM_MEDIA_BLOB.
        # ``realtime`` is wired later via :meth:`attach_realtime`
        # because :class:`RealtimeService` is constructed downstream
        # of this point.
        media_dir=pathlib.Path(config.media_path),
        realtime=None,
        # SPACE_MEDIA_BLOB scope: which space a gallery item / bazaar
        # listing the blob is for lives in.
        gallery_repo=gallery_repo,
        bazaar_repo=bazaar_repo,
        # The roster mirror: binds a space post / comment author to the
        # household that signed it (§24.11 authorship), and lets the
        # profile / role-change handlers find a remote member's seat.
        space_remote_member_repo=space_remote_member_repo,
        pending_seat_buffer=pending_seat_buffer,
        pending_parent_buffer=pending_parent_buffer,
        authorship_federation_repo=federation_repo,
        # A host's cover / icon change ships the image; members store it.
        space_cover_repo=space_cover_repo,
        space_icon_repo=space_icon_repo,
        # An approved announce card must link an event of its own space.
        space_calendar_repo=space_calendar_repo,
        # SPACE_MEDIA_BLOB scope: a space page's cover and body pictures.
        page_repo=page_repo,
    )
    inbound_service.attach_to(federation_service)
    inbound_service.attach_media_references(media_reference_repo)
    inbound_service.attach_groups(dm_service.groups)
    inbound_service.attach_moment_reaction_router(moment_reaction_router)

    # Move-out redirect (move-out): land USER_MOVED redirects + serve the
    # USER_IDENTITY_RESOLVE pull backstop.
    user_move_service = UserMoveService(user_repo=user_repo)
    user_move_service.attach_to(federation_service)
    app[K.user_move_service_key] = user_move_service

    # Family-of-handler modules for pairing, space membership, invites,
    # and content mirroring (§13). Each registers its own slice of the
    # event-dispatch registry so federation_inbound_service stays thin.
    # One teardown path for both directions of an unpair: the local
    # ``DELETE /api/pairing/connections/{id}`` (notify, then forget) and
    # the peer's inbound ``UNPAIR`` (forget).
    peer_unpair_service = PeerUnpairService(
        bus=bus,
        federation=federation_service,
        federation_repo=federation_repo,
        outbox_repo=outbox_repo,
        routing_repo=dm_routing_repo,
        dm_media_outbox_repo=dm_media_outbox_repo,
        space_media_outbox_repo=space_media_outbox_repo,
        # Saved moments from an unpaired household go with the pairing.
        moment_repo=moment_repo,
    )
    pairing_handlers = PairingInboundHandlers(
        bus=bus,
        federation_repo=federation_repo,
        peer_unpair=peer_unpair_service,
    )
    pairing_handlers.attach_to(federation_service)

    # Transitive auto-pair coordinator (§11 "simple pairing") —
    # intermediaries auto-forward without admin approval; the target's
    # admin still reviews each incoming request (one click, no QR).
    auto_pair_inbox = AutoPairInbox(bus=bus)
    auto_pair_coordinator = AutoPairCoordinator(
        federation_repo=federation_repo,
        key_manager=key_manager,
        bus=bus,
        federation_service=federation_service,
        own_identity_seed=identity.identity_seed,
        own_identity_pk=identity.identity_public_key,
        inbox=auto_pair_inbox,
        preferences_repo=preferences_repo,
        # One store for every handshake and the inbound pipeline.
        pending_pairings=federation_service.pending_pairings,
    )
    federation_service._event_registry.register(
        FederationEventType.PAIRING_INTRO_AUTO,
        auto_pair_coordinator.on_intro_at_target,
    )
    federation_service._event_registry.register(
        FederationEventType.PAIRING_INTRO_AUTO_ACK,
        auto_pair_coordinator.on_ack_at_originator,
    )
    federation_service._event_registry.register(
        FederationEventType.PAIRING_INTRO_AUTO_ACK_VIA,
        auto_pair_coordinator.on_ack_via_at_relay,
    )
    app[K.auto_pair_coordinator_key] = auto_pair_coordinator
    app[K.auto_pair_inbox_key] = auto_pair_inbox
    # "Needs you" keeps a pairing request pinned only while it waits here.
    app[K.notification_service_key].attach_pair_inbox(auto_pair_inbox)
    # Cancelling a pairing that was never confirmed (``DELETE
    # /api/pairing/pending/{id}``): closes the handshake, tells the peer
    # with a ``PAIRING_ABORT``, forgets the half-pair — no unpair tombstone.
    app[K.pairing_cancel_service_key] = PairingCancelService(
        bus=bus,
        federation=federation_service,
        federation_repo=federation_repo,
        auto_pair=auto_pair_coordinator,
        pending_pairings=federation_service.pending_pairings,
    )
    space_membership_handlers = SpaceMembershipInboundHandlers(
        bus=bus,
        space_repo=space_repo,
        seat_repo=space_remote_member_repo,
        users=user_repo,
    )
    space_membership_handlers.attach_to(federation_service)
    app[K.space_membership_handlers_key] = space_membership_handlers
    space_invite_handlers = SpaceInviteInboundHandlers(
        bus=bus,
        space_repo=space_repo,
        # A local community: the applicant's daily check budget.
        local_area_budget=local_area_budget,
    )
    space_invite_handlers.attach_to(federation_service)
    space_invite_handlers.attach_child_protection(app[K.child_protection_service_key])
    app[K.space_invite_handlers_key] = space_invite_handlers
    PeerDirectoryHandler(peer_space_directory_repo).attach_to(federation_service)
    private_invite_handler = PrivateSpaceInviteHandler(
        bus=bus,
        space_repo=space_repo,
        remote_member_repo=space_remote_member_repo,
        cover_repo=space_cover_repo,
        icon_repo=space_icon_repo,
        space_crypto_service=space_crypto,
        remote_location_repo=space_remote_location_repo,
        # A local community: the accepting person's daily check budget.
        local_area_budget=local_area_budget,
    )
    private_invite_handler.attach_to(federation_service)
    private_invite_handler.attach_child_protection(app[K.child_protection_service_key])
    app[K.private_invite_handler_key] = private_invite_handler
    # Overtaking album deletes no tombstone row can prove (legacy ids,
    # owner-less v_33 deletes) — restart-scoped; see legacy_album_deletes.
    legacy_album_deletes = LegacyAlbumDeletes()
    content_inbound = SpaceContentInboundHandlers(
        bus=bus,
        # §24.11 authorship — the users a content payload names must be
        # seated on the household that signed it.
        authorship=space_authorship,
        post_repo=space_post_repo,
        page_repo=page_repo,
        sticky_repo=sticky_repo,
        task_repo=space_task_repo,
        calendar_repo=space_calendar_repo,
        poll_repo=space_poll_repo,
        gallery_repo=gallery_repo,
        zone_repo=space_zone_repo,
        bazaar_repo=bazaar_repo,
        timetable_repo=space_timetable_repo,
        # A federated gallery delete removes the files it leaves unused.
        media_dir=pathlib.Path(config.media_path),
        media_refs=media_reference_repo,
        legacy_album_deletes=legacy_album_deletes,
        # v_48: another household's version of a held page — fast-forward,
        # merge or conflict instead of last write wins.
        page_conflicts=page_conflict_service,
        # A poll that overtakes its post, a vote that overtakes its poll.
        pending_parents=pending_parent_buffer,
    )
    content_inbound.attach_to(federation_service)
    personal_calendar_handlers = PersonalCalendarInboundHandlers(
        bus=bus,
        calendar_repo=calendar_repo,
        user_repo=user_repo,
    )
    # §CP.F2 / §CP.F3: an invite or answer passes only where a protected
    # account may message (the DM rule) and no guardian block stands.
    personal_calendar_handlers.attach_child_protection(
        app[K.child_protection_service_key]
    )
    personal_calendar_handlers.attach_to(federation_service)

    # §25.6 Direct Space Sync — content transfer over DataChannel. What
    # streams is the space's retention window (everything when it keeps
    # forever), read page by page — no fixed size limit.
    sync_windows = SyncWindows(space_repo)
    exporters: dict = {
        "bans": BansExporter(space_repo),
        "members": MembersExporter(
            space_repo,
            profile_picture_repo,
            # A household that does not own the space never streams the
            # owner household's member rows (they come from the owner).
            own_instance_id=federation_service.own_instance_id,
            remote_member_repo=space_remote_member_repo,
        ),
        "member_pictures": MemberPicturesExporter(
            space_repo,
            profile_picture_repo,
        ),
        "posts_deleted": PostsDeletedExporter(space_post_repo),
        "posts": PostsExporter(space_post_repo, sync_windows),
        "comments_deleted": CommentsDeletedExporter(space_post_repo),
        "comments": CommentsExporter(space_post_repo, sync_windows),
        "task_lists": TaskListsExporter(space_task_repo),
        "task_lists_deleted": TaskListsDeletedExporter(space_task_repo),
        "tasks_deleted": TasksDeletedExporter(space_task_repo),
        "tasks": TasksExporter(space_task_repo),
        "tasks_archived": TasksArchivedExporter(space_task_repo),
        "pages_deleted": PagesDeletedExporter(page_repo),
        "pages": PagesExporter(page_repo),
        "stickies_deleted": StickiesDeletedExporter(sticky_repo),
        "stickies": StickiesExporter(sticky_repo),
        "calendar_deleted": CalendarDeletedExporter(space_calendar_repo),
        "calendar": CalendarExporter(space_calendar_repo),
        "gallery_albums_deleted": GalleryAlbumsDeletedExporter(gallery_repo),
        "gallery_items_deleted": GalleryItemsDeletedExporter(gallery_repo),
        "gallery": GalleryExporter(gallery_repo),
        "polls": PollsExporter(space_poll_repo, space_post_repo, sync_windows),
        "schedules": SchedulesExporter(space_poll_repo, space_post_repo, sync_windows),
        "space_zones_deleted": ZonesDeletedExporter(space_zone_repo),
        "space_zones": ZonesExporter(space_zone_repo),
        "bazaar": BazaarExporter(bazaar_repo, sync_windows),
        "timetables": TimetablesExporter(space_timetable_repo),
        # v_55 — streamed only to a writer household (the chat gate is
        # attached with the space chat, ``_build_space_chat_federation``).
        "chat_messages_deleted": ChatMessagesDeletedExporter(
            conversation_repo, space_repo
        ),
        "chat_messages": ChatMessagesExporter(conversation_repo, space_repo),
    }
    chunk_builder = ChunkBuilder(
        encoder=federation_service._encoder,
        crypto=space_crypto,
    )
    space_sync_service = SpaceSyncService(
        builder=chunk_builder,
        exporters=exporters,
        sig_suite=config.federation_sig_suite,
        # Catch-up media: after the metadata chunks stream the requester
        # also gets the files of the space's recent items (30 days, 200
        # files) via the shared SpaceMediaSyncService outbox.
        media_sync=space_media_sync_service,
        item_files=media_reference_repo,
        windows=sync_windows,
        # §25.6 incremental sessions: a periodic sync streams only the rows
        # changed since the household's last confirmed stream (0086).
        watermarks=SyncWatermarks(space_sync_watermark_repo),
        # Migration 0093: each stream's sentinel carries the owner's
        # statement (fresh on the owner, relayed by a member) for spaces
        # with delegated admins — no config edit, no sequence bump.
        owner_statement_for=_sync_owner_statement_for,
        inviter_proof_for=_sync_inviter_proof_for,
    )
    space_sync_receiver = SpaceSyncReceiver(
        bus=bus,
        encoder=federation_service._encoder,
        crypto=space_crypto,
        federation_repo=federation_repo,
        space_repo=space_repo,
        space_post_repo=space_post_repo,
        space_task_repo=space_task_repo,
        page_repo=page_repo,
        sticky_repo=sticky_repo,
        space_calendar_repo=space_calendar_repo,
        gallery_repo=gallery_repo,
        zone_repo=space_zone_repo,
        bazaar_repo=bazaar_repo,
        profile_picture_repo=profile_picture_repo,
        poll_repo=space_poll_repo,
        pending_decrypts=app[K.pending_decrypts_cache_key],
        authorship=space_authorship,
        # A streamed gallery delete removes the files it leaves unused.
        media_dir=pathlib.Path(config.media_path),
        media_refs=media_reference_repo,
        legacy_album_deletes=legacy_album_deletes,
        timetable_repo=space_timetable_repo,
        page_conflicts=page_conflict_service,
        # §25.6 echo (0087): a clean stream records the provider's snapshot.
        applied_seqs=space_sync_watermark_repo,
        # v_58: whether a provider's ``members`` picture reset is trusted.
        peer_version=federation_service.space_member_version,
    )
    federation_service.attach_space_sync(
        service=space_sync_service,
        receiver=space_sync_receiver,
    )
    # HTTPS-mode (Part C) needs to send SPACE_SYNC_CHUNK federation
    # events when a session can't open a DataChannel. Wire after
    # attach_space_sync so the chicken/egg between the two services
    # is resolved without a constructor cycle.
    space_sync_service.attach_federation(federation_service)

    async def _roster_authority(space_id: str) -> bool:
        # Receivers take the roster, and other people's rows and files,
        # only from a household acting as their host (``acts_as_host``):
        # its other side is ``serves_as_host`` — the owner, or a delegated
        # admin with a live admin seat and the pinned key's seed. A held
        # seed alone (a demoted admin's, a retired key's) is no host.
        return await serves_as_host(
            space_repo,
            await space_repo.get(space_id),
            own_instance_id=federation_service.own_instance_id,
        )

    async def _own_members(space_id: str) -> set[str]:
        return set(await space_repo.list_local_member_user_ids(space_id))

    space_sync_service.attach_roster_authority(
        _roster_authority, own_members=_own_members
    )

    async def _hosts_space(space_id: str) -> bool:
        space = await space_repo.get(space_id)
        return (
            space is not None
            and space.owner_instance_id == federation_service.own_instance_id
        )

    # v_82: the host's catch-up ships its pages' files.
    space_sync_service.attach_pages(
        page_repo, hosts=_hosts_space, media_refs=media_reference_repo
    )
    app[K.space_sync_service_key] = space_sync_service
    app[K.space_sync_receiver_key] = space_sync_receiver

    # Scheduler: periodic tick + subscribe to PairingConfirmed.
    space_sync_scheduler = SpaceSyncScheduler(
        bus=bus,
        federation=federation_service,
        federation_repo=federation_repo,
        space_repo=space_repo,
        queue=reconnect_queue,
        sync_manager=sync_manager,
        own_instance_id=identity.instance_id,
        # §25.6 echo (0087): a periodic BEGIN carries it as ``have_seq``.
        applied_seqs=space_sync_watermark_repo,
        # Migration 0093: a trusted inviting admin is a mesh target too.
        seat_repo=space_remote_member_repo,
    )
    space_sync_scheduler.wire()
    app[K.space_sync_scheduler_key] = space_sync_scheduler

    # Per-event outbound for space stickies (§19) — complements the
    # snapshot sync above with immediate fan-out of individual mutations
    # so co-members see changes within the same second, not the next tick.
    sticky_federation_outbound = StickyFederationOutbound(
        bus=bus,
        federation_service=federation_service,
    )
    sticky_federation_outbound.wire()

    task_federation_outbound = TaskFederationOutbound(
        bus=bus,
        federation_service=federation_service,
    )
    task_federation_outbound.wire()

    # F3 — broadcasts SPACE_PAGE_* mutations to member households so
    # wiki edits federate in realtime (matching the inbound side already
    # wired in federation_inbound.space_content).
    page_federation_outbound = PageFederationOutbound(
        bus=bus,
        federation_service=federation_service,
    )
    # v_82: a host version's new files (cover, body pictures) follow it to
    # the other member households over the space media outbox.
    page_federation_outbound.attach_media(
        media_sync=space_media_sync_service,
        space_repo=space_repo,
        media_refs=media_reference_repo,
    )
    page_federation_outbound.wire()
    # v_48 host-sequenced pages: the conflict service sequences pages this
    # household hosts and mirrors the host's versions of the others; the
    # forwarder proposes this household's drafts to their host.
    page_conflict_service.attach_federation(
        federation_service,
        own_instance_id=identity.instance_id,
        space_repo=space_repo,
    )
    page_proposal_forwarder = PageProposalForwarder(
        page_repo=page_repo,
        conflicts=page_conflict_service,
        federation_service=federation_service,
        federation_repo=federation_repo,
        bus=bus,
    )
    # v_82: a draft's new files go to the host with it.
    page_proposal_forwarder.attach_media_sync(space_media_sync_service)
    page_proposal_forwarder.wire()
    app[K.page_proposal_forwarder_key] = page_proposal_forwarder

    # The members' whereabouts and zones go to every seated household — a
    # follower is a limited member but still a member (owner 2026-11-26,
    # P10); it reads the map, it never shares its own location.
    member_households = SpaceWriterHouseholds(
        space_remote_member_repo,
        own_instance_id=identity.instance_id,
        roles=SEAT_ROLES,
    )
    # §23.8.6 — fan a household PresenceUpdated out to opted-in spaces
    # as a GPS-only WS frame + sealed federation event. ``zone_name`` is
    # never on a space-bound payload (HA zones are household-only data).
    space_location_outbound = SpaceLocationOutbound(
        bus=bus,
        ws=ws_manager,
        federation_service=federation_service,
        space_repo=space_repo,
        space_zone_repo=space_zone_repo,
        user_repo=user_repo,
        presence_repo=presence_repo,
        member_households=member_households,
    )
    space_location_outbound.wire()
    app[K.space_location_outbound_key] = space_location_outbound

    # §23.8.7 — federate per-space zone CRUD to remote member instances.
    space_zone_outbound = SpaceZoneOutbound(
        bus=bus,
        federation_service=federation_service,
        member_households=member_households,
    )
    space_zone_outbound.wire()

    # v_39 — federate space-timetable edits to the space's member households.
    timetable_federation_outbound = TimetableFederationOutbound(
        bus=bus,
        federation_service=federation_service,
    )
    timetable_federation_outbound.wire()

    schedule_federation_outbound = ScheduleFederationOutbound(
        bus=bus,
        federation_service=federation_service,
    )
    schedule_federation_outbound.wire()

    poll_federation_outbound = PollFederationOutbound(
        bus=bus,
        federation_service=federation_service,
    )
    poll_federation_outbound.wire()

    profile_federation_outbound = ProfileFederationOutbound(
        bus=bus,
        federation_service=federation_service,
        federation_repo=federation_repo,
        visibility_repo=peer_user_visibility_repo,
        user_repo=user_repo,
        profile_picture_repo=profile_picture_repo,
    )
    # §CP.F2: a protected account's name only — no picture, no bio — to a
    # blocked person's household; the full profile again once lifted.
    profile_federation_outbound.attach_child_protection(
        app[K.child_protection_service_key]
    )
    profile_federation_outbound.wire()
    app[K.profile_federation_outbound_key] = profile_federation_outbound

    # USER_STATUS_UPDATED — a local user's status (set, changed, cleared or
    # expired) reaches paired households; the inbound half already exists.
    user_status_outbound = UserStatusOutbound(
        bus=bus,
        federation_service=federation_service,
        federation_repo=federation_repo,
        user_repo=user_repo,
        visibility_repo=peer_user_visibility_repo,
    )
    # §CP.F2: a protected account's status reads as cleared on a blocked
    # person's household.
    user_status_outbound.attach_child_protection(app[K.child_protection_service_key])
    user_status_outbound.wire()

    # Roster catch-up — on PairingConfirmed, send the new peer a single
    # USERS_SYNC envelope carrying every (visible) local user so their
    # remote_users mirror is populated immediately. Without this the
    # peer only sees household members who happen to edit their profile
    # after pairing — which usually means only the admin shows up. The same
    # snapshot goes again when a paired household connects fresh (its
    # startup capabilities), unless it already has it.
    users_sync_outbound = UsersSyncOutbound(
        bus=bus,
        federation_service=federation_service,
        user_repo=user_repo,
        profile_picture_repo=profile_picture_repo,
        visibility_repo=peer_user_visibility_repo,
        # A fresh connect (PeerCapabilitiesAdvertised) is answered with the
        # snapshot only for a paired (social) household.
        federation_repo=federation_repo,
    )
    # §CP.F2: a protected account's name only (no picture, bio or status) to
    # a blocked person's household.
    users_sync_outbound.attach_child_protection(app[K.child_protection_service_key])
    users_sync_outbound.wire()
    app[K.users_sync_outbound_key] = users_sync_outbound
    # §CP.F2: what a block drops from the outbox is replaced by one snapshot.
    profile_federation_outbound.attach_snapshot_sender(
        users_sync_outbound.send_snapshot
    )

    # §Highlights — fan HighlightFrameAdded / HighlightRemoved / HighlightFrameRemoved
    # to peer instances based on the highlight's audience. The subscriber
    # gates on "is the author local?" so it doesn't re-fan inbound
    # republished events.
    highlight_federation_outbound = HighlightFederationOutbound(
        bus=bus,
        federation_service=federation_service,
        federation_repo=federation_repo,
        user_repo=user_repo,
        visibility_repo=peer_user_visibility_repo,
    )
    # §CP.F2: nothing of a protected account to a blocked person's household.
    highlight_federation_outbound.attach_child_protection(
        app[K.child_protection_service_key]
    )
    highlight_federation_outbound.wire()
    # A remote view / reaction counts only from someone the highlight reached.
    inbound_service.attach_highlight_audience(highlight_federation_outbound)
    # v_70: a narrowing waits until every household it removes people from
    # keeps the removal (HIGHLIGHT_AUDIENCE_PEER_TOO_OLD).
    app[K.highlight_service_key].attach_audience_gate(
        highlight_federation_outbound.may_change_audience
    )

    # §11 URL rotation fan-out. Triggered by
    # PATCH /api/ha/integration/federation-base when the HA integration
    # reports a new externally-reachable base URL.
    url_update_outbound = UrlUpdateOutbound(
        federation_service=federation_service,
        federation_repo=federation_repo,
    )
    app[K.url_update_outbound_key] = url_update_outbound

    # Capabilities advertisement — fan out our ``proto_version`` to
    # every confirmed peer at startup AND on each newly-confirmed pair
    # (via the bus subscription below), so peers paired mid-run also
    # learn our version without waiting for the next restart.
    capabilities_outbound = CapabilitiesOutbound(
        federation_service=federation_service,
        federation_repo=federation_repo,
        bus=bus,
        # v_54 — our key-wrap key for peers we opt into the GFS relay with.
        keywrap_public_key=identity.keywrap_public_key,
        keywrap_sig=identity.keywrap_sig,
        # v_96 — how far our people look for moments (decision C).
        moment_repo=moment_repo,
    )
    capabilities_outbound.wire()
    app[K.capabilities_outbound_key] = capabilities_outbound
    # A member household of one of our spaces that we reach only over the
    # mesh holds no row for us: the scheduler's mesh sweep tells it our
    # version (migration 0078), and a household whose own claim just raised
    # its version here is answered right away.
    space_sync_scheduler.attach_mesh_announce(capabilities_outbound.announce_over_mesh)
    # ... and a household that joins mid-run is told at once: the first seat
    # that gives it a member row here runs that pass now.
    private_invite_handler.attach_member_household_added(
        space_sync_scheduler.nudge_mesh_announce
    )
    federation_service.attach_mesh_claim_answer(
        capabilities_outbound.announce_over_mesh
    )

    peer_directory_service = PeerDirectoryService(
        bus=bus,
        federation_service=federation_service,
        federation_repo=federation_repo,
        space_repo=space_repo,
    )
    peer_directory_service.wire()
    app[K.peer_directory_service_key] = peer_directory_service

    space_member_profile_federation_outbound = SpaceMemberProfileFederationOutbound(
        bus=bus,
        federation_service=federation_service,
        space_repo=space_repo,
    )
    space_member_profile_federation_outbound.wire()

    # §23.119 — gallery albums and items federate per-event (v_33) so
    # peers see them in near real-time between chunked sync ticks, and
    # SPACE_SYNC_RESUME has something to replay after long offlines.
    gallery_federation_outbound = GalleryFederationOutbound(
        bus=bus,
        federation_service=federation_service,
        gallery_repo=gallery_repo,
        space_repo=space_repo,
        media_sync=space_media_sync_service,
    )
    gallery_federation_outbound.wire()

    # Bazaar listing federation — the wrapper PostType.BAZAAR post
    # federates via SpacePostOutbound with just the caption; this
    # service ships the full BazaarListing payload + image bytes so
    # remote members see price / mode / photos / status, not just the
    # caption. See ``socialhome/services/bazaar_outbound.py``.
    bazaar_outbound = BazaarOutbound(
        bus=bus,
        federation_service=federation_service,
        bazaar_repo=bazaar_repo,
        media_sync=space_media_sync_service,
        federation_repo=federation_repo,
        user_repo=user_repo,
        # v_73 — an offer goes to the one household seating its seller.
        remote_member_repo=space_remote_member_repo,
        file_hasher=space_media_sync_service.file_hasher,
    )

    # DM history sync: reconcile missed messages when a peer reconnects.
    dm_history_provider = DmHistoryProvider(
        conversation_repo=conversation_repo,
        federation_service=federation_service,
        user_repo=user_repo,
        visibility_repo=peer_user_visibility_repo,
    )
    dm_history_receiver = DmHistoryReceiver(
        conversation_repo=conversation_repo,
        user_repo=user_repo,
        bus=bus,
        federation_service=federation_service,
    )

    async def _dm_history_request(event) -> None:
        await dm_history_provider.handle_request(event)

    async def _dm_history_chunk(event) -> None:
        await dm_history_receiver.handle_chunk(event)

    async def _dm_history_chunk_ack(event) -> None:
        await dm_history_provider.handle_ack(event)

    federation_service._event_registry.register(
        FederationEventType.DM_HISTORY_REQUEST,
        _dm_history_request,
    )
    federation_service._event_registry.register(
        FederationEventType.DM_HISTORY_CHUNK,
        _dm_history_chunk,
    )
    federation_service._event_registry.register(
        FederationEventType.DM_HISTORY_COMPLETE,
        dm_history_receiver.handle_complete,
    )
    federation_service._event_registry.register(
        FederationEventType.DM_HISTORY_CHUNK_ACK,
        _dm_history_chunk_ack,
    )

    # Spec §4.4 / §11452 — long-offline catch-up. Reconnecting peer asks
    # for events newer than ``since``; we replay individual ``SPACE_*_CREATED``
    # events for posts, comments, tasks, pages, stickies, calendar events
    # and the gallery (albums, album deletes, items).
    # ONE direct upload budget across a resume's files, SPACE_MEDIA_WANTED
    # and pieces asked for directly — sized to this household's uplink
    # (``[federation] direct_upload_bytes_per_s``, owner 2026-11-28).
    file_budget = DirectUploadBudget(bytes_per_s=config.direct_upload_bytes_per_s)
    space_sync_resume_provider = SpaceSyncResumeProvider(
        federation_service=federation_service,
        space_repo=space_repo,
        space_post_repo=space_post_repo,
        space_task_repo=space_task_repo,
        page_repo=page_repo,
        sticky_repo=sticky_repo,
        space_calendar_repo=space_calendar_repo,
        gallery_repo=gallery_repo,
        space_poll_repo=space_poll_repo,
        # A replayed row's files ship from us: the receiver names them by
        # the household that delivered the row (``SpaceMediaNamer``) —
        # bounded per request by the files' sizes here.
        media_sync=space_media_sync_service,
        media_dir=pathlib.Path(config.media_path),
        # v_82: only a replayed page's own files ship.
        media_refs=media_reference_repo,
        budget=file_budget,
        # v_85: a replayed row names its files' hashes, as its live event.
        file_hasher=space_media_sync_service.file_hasher,
    )

    # A household the host's roster snapshot adds gets our recent rows.
    private_invite_handler.attach_space_resume(space_sync_resume_provider)
    app[K.space_sync_resume_key] = space_sync_resume_provider

    # v_86 — which files of a row we ship: on a catch-up, as a non-host
    # household, our own people's files only; on a SPACE_MEDIA_WANTED,
    # holding an admin / moderator seat, other people's too.
    file_gates = CatchUpFileGates(
        space_repo=space_repo, roster_authority=_roster_authority
    )
    space_sync_service.attach_file_gates(file_gates)
    # v_92 — a resume from a household that does not own the space (a
    # trusted helper while the host is offline, a seed-holding delegated
    # admin too) carries only its own people's rows and their files, to
    # seated households only.
    space_sync_resume_provider.attach_row_scope(
        own_members=_own_members,
        # Helpers replay to every seated household, followers included
        # (P10): a follower syncs like a member.
        member_gate=SpaceWriterHouseholds(
            space_remote_member_repo,
            own_instance_id=identity.instance_id,
            roles=SEAT_ROLES,
        ).may_receive,
    )
    # v_92 — the receiver notes each answer of a space's acting host; a
    # member household whose host stays silent asks ONE trusted helper. Any
    # verified event from a silent host (federation dispatch) ends it.
    host_contact = HostContact()
    space_sync_receiver.attach_host_contact(host_contact)
    federation_service.attach_host_contact(host_contact)
    space_sync_scheduler.attach_helpers(
        host_contact=host_contact,
        resume=space_sync_resume_provider,
        roster_authority=_roster_authority,
        # A helper's resume starts at its people's newest row stored here
        # before this process started (the boot marks, set at startup).
        newest_from=space_post_repo.newest_from_household,
    )
    # Migration 0150 — each sync outcome of a space's acting hosts, and the
    # "does this space need sync?" status a member reads.
    app[K.space_sync_status_key] = _build_space_sync_status(
        bus=bus,
        space_repo=space_repo,
        seat_repo=space_remote_member_repo,
        outcomes=space_sync_watermark_repo,
        outbox=outbox_repo,
        sync_manager=sync_manager,
        receiver=space_sync_receiver,
        scheduler=space_sync_scheduler,
        federation_service=federation_service,
        own_instance_id=identity.instance_id,
    )
    # v_95 — signed sync pages: sealed lazily by a signing host, pushed to
    # the member households, verified and kept, read by the sync status.
    app[K.sync_page_service_key] = _build_sync_pages(
        repo=space_sync_page_repo,
        space_repo=space_repo,
        seat_repo=space_remote_member_repo,
        seqs=space_sync_watermark_repo,
        crypto=space_crypto,
        exporters=exporters,
        windows=sync_windows,
        file_hasher=space_media_sync_service.file_hasher,
        provider=space_sync_service,
        receiver=space_sync_receiver,
        scheduler=space_sync_scheduler,
        status=app[K.space_sync_status_key],
        sync_manager=sync_manager,
        federation_service=federation_service,
        host_contact=host_contact,
        own_instance_id=identity.instance_id,
        bus=bus,
    )
    # v_92 — a member household that views a space file it misses asks the
    # host (then a trusted helper) for it; we answer such requests too.
    (
        app[K.space_media_wanted_key],
        app[K.space_media_wanted_provider_key],
    ) = _build_space_media_wanted(
        federation_service=federation_service,
        space_repo=space_repo,
        space_remote_member_repo=space_remote_member_repo,
        media_reference_repo=media_reference_repo,
        file_gates=file_gates,
        file_budget=file_budget,
        host_contact=host_contact,
        space_media_sync_service=space_media_sync_service,
        own_instance_id=identity.instance_id,
        config=config,
    )

    async def _space_sync_resume(event) -> None:
        await space_sync_resume_provider.handle_request(event)

    federation_service._event_registry.register(
        FederationEventType.SPACE_SYNC_RESUME,
        _space_sync_resume,
    )

    # §319.6 — let a peer ask us to re-broadcast capabilities / a space's
    # content / a space's calendar. Reuses the resume provider's
    # membership-gated replay so a non-member can never pull space content.
    ResyncInboundHandlers(
        capabilities_outbound=capabilities_outbound,
        space_resume=space_sync_resume_provider,
    ).attach_to(federation_service)

    dm_history_scheduler = DmHistoryScheduler(
        bus=bus,
        federation=federation_service,
        conversation_repo=conversation_repo,
        queue=reconnect_queue,
        own_instance_id=identity.instance_id,
        user_repo=user_repo,
        visibility_repo=peer_user_visibility_repo,
    )
    dm_history_scheduler.wire()
    # v_37 cross-household groups: the membership authority's roster /
    # leave handlers, and a catch-up pull when a roster seats us.
    dm_service.groups.attach_to(federation_service)
    dm_service.groups.attach_history(dm_history_scheduler)
    dm_service.groups.attach_pending(pending_seat_buffer)
    app[K.dm_history_provider_key] = dm_history_provider
    app[K.dm_history_receiver_key] = dm_history_receiver
    app[K.dm_history_scheduler_key] = dm_history_scheduler

    pairing_relay_queue = PairingRelayQueue(
        bus=bus,
        federation=federation_service,
        repo=pairing_relay_repo,
        own_instance_id=identity.instance_id,
    )
    pairing_relay_queue.wire()

    # Register handles — each one has a matching AppKey so later startup
    # / cleanup hooks (and tests) can look them up by name.
    app[K.federation_service_key] = federation_service
    app[K.sync_session_manager_key] = sync_manager
    app[K.dm_routing_service_key] = dm_routing_service
    app[K.federation_inbound_service_key] = inbound_service
    app[K.pairing_relay_queue_key] = pairing_relay_queue
    app[K.peer_unpair_service_key] = peer_unpair_service
    app[K.household_instance_ban_repo_key] = household_instance_ban_repo
    app[K.relay_policy_key] = relay_policy
    app[K.moment_reaction_router_key] = moment_reaction_router
    app[K.moment_reaction_counts_key] = moment_reaction_counts

    return SimpleNamespace(
        federation_service=federation_service,
        sync_manager=sync_manager,
        inbound_service=inbound_service,
        space_authorship=space_authorship,
        pending_parent_buffer=pending_parent_buffer,
        pairing_relay_queue=pairing_relay_queue,
        household_instance_ban_repo=household_instance_ban_repo,
        relay_policy=relay_policy,
        moment_reaction_router=moment_reaction_router,
        moment_reaction_counts=moment_reaction_counts,
        content_inbound=content_inbound,
        gallery_federation_outbound=gallery_federation_outbound,
        bazaar_outbound=bazaar_outbound,
        page_federation_outbound=page_federation_outbound,
    )


def _build_space_sync_status(
    *,
    bus: EventBus,
    space_repo,
    seat_repo,
    outcomes,
    outbox,
    sync_manager: SyncSessionManager,
    receiver,
    scheduler,
    federation_service: FederationService,
    own_instance_id: str,
) -> SpaceSyncStatusService:
    """The §25.6 sync status (migration 0150): outcomes from the receiver
    (via the bus), the scheduler's silent-host verdict and the receiver's
    stream starts; "catching up" from the session manager; "Not sent yet"
    from the outbox (``FederationService.undelivered_space_items``)."""

    async def _hosts(space) -> list[str]:
        return await acting_hosts(
            space_repo, seat_repo, space, own_instance_id=own_instance_id
        )

    def _receiving(
        space_id: str, providers: list[str], ignore_sync_id: str = ""
    ) -> bool:
        return sync_manager.receiving(
            space_id, own_instance_id, providers, ignore_sync_id=ignore_sync_id
        )

    status = SpaceSyncStatusService(
        bus=bus,
        space_repo=space_repo,
        outcomes=outcomes,
        outbox=outbox,
        hosts=_hosts,
        own_instance_id=own_instance_id,
        receiving=_receiving,
    )
    status.wire()
    scheduler.attach_status(status)
    receiver.attach_stream_watch(status)

    async def _unsent_posts(space_id: str) -> list[str]:
        return await federation_service.undelivered_space_items(
            space_id, FederationEventType.SPACE_POST_CREATED
        )

    status.attach_delivery(_unsent_posts)
    return status


def _build_sync_pages(
    *,
    repo,
    space_repo,
    seat_repo,
    seqs,
    crypto,
    exporters: dict,
    windows: SyncWindows,
    file_hasher,
    provider: SpaceSyncService,
    receiver: SpaceSyncReceiver,
    scheduler: SpaceSyncScheduler,
    status: SpaceSyncStatusService,
    sync_manager: SyncSessionManager,
    federation_service: FederationService,
    host_contact: HostContact,
    own_instance_id: str,
    bus: EventBus,
) -> SyncPageService:
    """v_95 sync pages (``docs/protocol/sync-pages.md``): the signer pushes
    each new page (at most hourly) to every member household as
    ``SPACE_SYNC_PAGE``, a provider sends it to one household whose BEGIN
    names an older page, the receiver verifies and keeps one, every BEGIN
    names the page we hold, and the sync status reads it."""
    pages = SyncPageService(
        repo=repo,
        spaces=space_repo,
        seqs=seqs,
        crypto=crypto,
        state=PageStateHasher(exporters=exporters, windows=windows, files=file_hasher),
        exporters=exporters,
        own_instance_id=own_instance_id,
        on_change=status.page_changed,
    )
    provider.attach_sync_pages(pages)
    receiver.attach_sync_pages(pages)
    # A page that beat its epoch's key is parked in a hold of its own: it
    # can never evict a §25.6 sync chunk parked in the shared cache.
    pages.attach_pending_decrypts(
        PendingDecryptsCache(bus=bus, max_entries=PAGE_KEY_WAIT_MAX)
    )
    scheduler.attach_sync_pages(pages.ref_for, pages.buckets_for, pages.have_for)
    status.attach_pages(pages.position)

    async def _hosts(space) -> list[str]:
        return await acting_hosts(
            space_repo, seat_repo, space, own_instance_id=own_instance_id
        )

    # Unexplained differences are listed by one acting host, on the next
    # round's BEGIN to it; its listings are taken only for the page that
    # BEGIN asked about (our pending-request record of it).
    pages.attach_hosts(_hosts)

    def _asked(sync_id: str) -> dict | None:
        request = sync_manager.pending_sync_request(sync_id)
        if request is None or not request.buckets:
            return None
        return request.page_ref

    pages.attach_asks(_asked)
    # Phase 3 — while no acting host answers (or we are the owner), what
    # the newest page proves we lack comes from any member household: the
    # fetch rides an ordinary incremental BEGIN to it, every row verified.
    pages.attach_member_fetch(
        seats=seat_repo,
        versions=federation_service,
        silent=host_contact.is_silent,
        request=scheduler.sync_with,
        apply=receiver.apply_verified,
    )
    scheduler.attach_host_silent(pages.host_silent)
    # Delivery: the space fan-out to the writer households (paired and mesh
    # members directly, GFS-reached ones in one multi upload per GFS), at
    # most hourly per space (the scheduler's tick pushes a page that waited
    # for the hour mark); one receive path for the push and the targeted
    # send a stale BEGIN ref gets.
    # P10: pages are pushed to every seated household, followers included.
    writers = SpaceWriterHouseholds(
        seat_repo, own_instance_id=own_instance_id, roles=SEAT_ROLES
    )

    async def _seated(space_id: str) -> set[str]:
        return set(await writers.households(space_id))

    pages.attach_push(sender=federation_service, seated=_seated)
    federation_service._event_registry.register(
        FederationEventType.SPACE_SYNC_PAGE, pages.on_page_event
    )
    scheduler.attach_page_push(pages.push_due)
    return pages


def _build_space_media_wanted(
    *,
    federation_service: FederationService,
    space_repo: SqliteSpaceRepo,
    space_remote_member_repo: SqliteSpaceRemoteMemberRepo,
    media_reference_repo: SqliteMediaReferenceRepo,
    file_gates: CatchUpFileGates,
    file_budget: DirectUploadBudget,
    host_contact: HostContact,
    space_media_sync_service: SpaceMediaSyncService,
    own_instance_id: str,
    config: Config,
) -> tuple[SpaceMediaWanted, SpaceMediaWantedProvider]:
    """v_92 ``SPACE_MEDIA_WANTED``: the requester the media route schedules
    on a miss (a helper only while ``host_contact`` shows the host silent),
    and the provider registered for the inbound event (the file gate
    decides what we ship, within the shared budget; the media outbox
    pushes it)."""
    provider = SpaceMediaWantedProvider(
        # Every seated household — a follower's too (P10): it asks for a
        # missing file like a member.
        member_gate=SpaceWriterHouseholds(
            space_remote_member_repo,
            own_instance_id=own_instance_id,
            roles=SEAT_ROLES,
        ).may_receive,
        media_refs=media_reference_repo,
        file_gates=file_gates,
        hasher=space_media_sync_service.file_hasher,
        media_sync=space_media_sync_service,
        media_dir=pathlib.Path(config.media_path),
        budget=file_budget,
        # A sender-bound (``sd-``) name is ours to deliver only when bound
        # to this household.
        own_instance_id=own_instance_id,
    )

    async def _space_media_wanted(event) -> None:
        await provider.handle(event)

    federation_service._event_registry.register(
        FederationEventType.SPACE_MEDIA_WANTED, _space_media_wanted
    )
    wanted = SpaceMediaWanted(
        media_refs=media_reference_repo,
        space_repo=space_repo,
        remote_members=space_remote_member_repo,
        federation=federation_service,
        host_contact=host_contact,
        own_instance_id=own_instance_id,
        media_dir=pathlib.Path(config.media_path),
    )
    # Not only on view: every verified event of a space has the files of
    # its recent rows checked, and the ones that never arrived asked for.
    federation_service.attach_space_applied(wanted.applied)
    return wanted, provider


def _build_page_files_reach_host(
    page_conflicts: PageConflictService, uploader: SpaceMediaGfsUploader
) -> Callable[[str], Awaitable[bool]]:
    """``check(space_id)``: whether a page's new files can reach the space's
    host from here (v_82). Every member pushes them through the outbox —
    also over the GFS relay when the host takes binary relay frames (v_87).
    Only a household whose host's relay cannot carry the push (a v_80–86
    seat, a GFS without ``envelope_media``) hands them over through its GFS
    media cache, which it needs an upload authorization for. v_97: a host
    that takes a GFS space's files only from the cache gets them described
    and queued in the durable outbox — sent once this household's grant
    lands (the queue tells the author if it never does)."""

    async def _reach(space_id: str) -> bool:
        mode, host = await page_conflicts.mode(space_id)
        if mode is not PageMode.MEMBER or not host:
            return True
        if await uploader.cache_only(space_id, host):
            return True
        if not await uploader.is_relay_reader(host):
            return True
        if await uploader.takes_relay_frames(host):
            return True
        return await uploader.can_upload(space_id)

    return _reach


def _build_space_media_gfs(
    *,
    app: web.Application,
    config: Config,
    repos: SimpleNamespace,
    space_repo,
    space_crypto: SpaceContentEncryption,
    gfs_connection_service: GfsConnectionService,
    federation_service,
    identity_seed: bytes,
) -> tuple[SpaceMediaGfsUploader, SpaceMediaGfsFetcher]:
    """v_80 — the GFS space media cache, household side. The uploader seals
    a space item's files once and uploads them once per GFS its link-joined
    members / followers read through; the fetcher keeps the ``media_refs``
    an item arrives with and turns them into local files (prefetch on
    arrival, fetch on view)."""
    media_dir = pathlib.Path(config.media_path)
    uploader = SpaceMediaGfsUploader(
        space_repo=space_repo,
        space_crypto=space_crypto,
        federation_repo=repos.federation,
        gfs_service=gfs_connection_service,
        # Only files nothing but the space's own content references are
        # ever sealed under its key (a member may name any file).
        media_refs=repos.media_reference,
        media_dir=media_dir,
    )
    uploader.attach_federation(federation_service)

    async def _acting_hosts(space) -> list[str]:
        return await acting_hosts(
            space_repo,
            repos.space_remote_member,
            space,
            own_instance_id=federation_service.own_instance_id,
        )

    uploader.attach_acting_hosts(_acting_hosts)
    fetcher = SpaceMediaGfsFetcher(
        refs_repo=repos.space_media_ref,
        space_crypto=space_crypto,
        gfs_service=gfs_connection_service,
        gfs_repo=repos.gfs_connection,
        federation_repo=repos.federation,
        space_repo=space_repo,
        federation=federation_service,
        media_dir=media_dir,
    )
    # v_83 — the holder side of on demand: a GFS asks this household for a
    # blob a reader missed; it re-seals the file and re-uploads or streams.
    responder = SpaceMediaGfsResponder(
        gfs_repo=repos.gfs_connection,
        gfs_service=gfs_connection_service,
        space_repo=space_repo,
        space_crypto=space_crypto,
        media_refs=repos.media_reference,
        uploader=uploader,
        media_dir=media_dir,
    )
    responder.attach_federation(federation_service)
    if (wanted := app.state.get(K.space_media_wanted_key)) is not None:
        # A file this household reads from a GFS media cache is fetched
        # there (prefetch / on view), never asked for by the file check.
        wanted.attach_gfs_refs(repos.space_media_ref.get)
    # v_97 — a file held here only as a descriptor is fetched before it is
    # described again (no loss for a cache-only household).
    uploader.attach_fetcher(fetcher)
    app[K.space_media_gfs_uploader_key] = uploader
    app[K.space_media_gfs_fetcher_key] = fetcher
    app[K.space_media_gfs_responder_key] = responder
    return uploader, fetcher


def _build_timetables(repos: SimpleNamespace, bus: EventBus) -> TimetableService:
    """The household timetable (Stundenplan) service.

    Assignees are checked against the local user directory; the
    ``feat_timetable`` gate and household tz are wired later via
    ``attach_household_features``.
    """
    return TimetableService(repos.timetable, bus, user_repo=repos.user)


def _build_friends(
    repos: SimpleNamespace,
    *,
    child_protection: ChildProtectionService,
    online_status: OnlineStatusService,
    alias_resolver: AliasResolver,
) -> FriendsService:
    """The ``GET /api/friends`` overview — people, presence, status, bio,
    with personal + guardian blocks applied."""
    return FriendsService(
        repos.user,
        repos.federation,
        child_protection=child_protection,
        online_status=online_status,
        alias_resolver=alias_resolver,
    )


def _build_home_location(
    repos: SimpleNamespace, bus: EventBus, platform_adapter: PlatformAdapter
) -> HomeLocationService:
    """Admin › Settings › Our home location. The home is the platform's
    when it has one (Home Assistant) — asked through
    ``adapter.home_location``, never ``config.mode``."""
    return HomeLocationService(
        repos.federation, bus=bus, source=platform_adapter.home_location
    )


def _build_space_timetables(
    repos: SimpleNamespace, bus: EventBus
) -> SpaceTimetableService:
    """A space's shared timetables — members read, owners / admins edit,
    behind the space's ``timetable`` feature."""
    return SpaceTimetableService(repos.space_timetable, repos.space, bus)


def _build_person_summary(
    repos: SimpleNamespace, alias_resolver: AliasResolver
) -> PersonSummaryService:
    """Who a person is, as a viewer may see them — named from the
    household's users, the space rosters, the space author profiles (v_60)
    and the GFS public follows."""
    people = PersonSummaryService(repos.user, repos.federation, alias_resolver)
    people.attach_space_rosters(repos.space, repos.space_remote_member)
    people.attach_author_profiles(repos.space_author_profile)
    people.attach_public_follows(repos.moment_public_follow)
    return people


def _build_notification_delivery(
    notification_service: NotificationService,
) -> NotificationDeliveryWorker:
    """The worker that runs notification handlers off the publisher's
    path — one batched job per event (call before ``wire()``)."""
    worker = NotificationDeliveryWorker()
    notification_service.attach_delivery_worker(worker)
    return worker


def _build_notification_settings(
    repos: SimpleNamespace,
    user_service: UserService,
    system_chats: SystemChatPolicy,
) -> NotificationSettingsService:
    """Settings → Notifications: the eight kinds, space levels with a
    duration, muted posts and the "Muted and changed" list."""
    return NotificationSettingsService(
        users=repos.user,
        user_service=user_service,
        notifs=repos.notification,
        spaces=repos.space,
        convos=repos.conversation,
        posts=repos.post,
        space_posts=repos.space_post,
        system_chats=system_chats,
    )


def _build_space_summary(repos: SimpleNamespace) -> SpaceSummaryService:
    """Per-section counts of a space (More's section rows) — read-time
    only, from the sections' own repos."""
    return SpaceSummaryService(
        space_repo=repos.space,
        task_repo=repos.space_task,
        page_repo=repos.page,
        gallery_repo=repos.gallery,
        sticky_repo=repos.sticky,
        bazaar_repo=repos.bazaar,
        calendar_repo=repos.space_cal,
    )


def _build_space_chat_federation(
    *,
    app: web.Application,
    bus: EventBus,
    federation_service: FederationService,
    authorship: SpaceAuthorship,
    space_repo,
    remote_member_repo,
    conversation_repo,
    user_repo,
    chat_service: SpaceChatService,
    policy: SystemChatPolicy,
    child_protection: ChildProtectionService,
    own_instance_id: str,
) -> None:
    """Wire a space's chat to the other member households (v_55).

    Outbound ``SPACE_CHAT_*`` to the households holding a writer seat; the
    inbound handlers on the event registry; and the §25.6 catch-up — the
    ``chat_messages`` exporter (gated per requester to the same writer
    households) and the receiver's chat sink (the live create rule).
    """
    # Every seated household reads the chat — a follower's too (P10, owner
    # 2026-11-26); only writer seats post (SpaceChatAccess).
    audience = SpaceWriterHouseholds(
        remote_member_repo, own_instance_id=own_instance_id, roles=SEAT_ROLES
    )
    SpaceChatOutbound(
        bus=bus,
        federation_service=federation_service,
        conversation_repo=conversation_repo,
        audience=audience,
    ).wire()
    handlers = SpaceChatInboundHandlers(
        bus=bus,
        authorship=authorship,
        space_repo=space_repo,
        remote_member_repo=remote_member_repo,
        conversation_repo=conversation_repo,
        user_repo=user_repo,
        chat_service=chat_service,
        policy=policy,
    )
    # §CP.F2: a guardian-blocked sender is withheld from the protected reader.
    handlers.attach_child_protection(child_protection)
    handlers.attach_to(federation_service)
    app[K.space_sync_service_key].attach_member_gate(audience.may_receive)
    # The ban reason: owner / admin households only (owner 2026-11-27).
    admins = SpaceWriterHouseholds(
        remote_member_repo,
        own_instance_id=own_instance_id,
        roles=frozenset({SpaceRole.OWNER, SpaceRole.ADMIN}),
    )
    app[K.space_sync_service_key].attach_admin_gate(admins.may_receive)
    app[K.space_sync_receiver_key].attach_chat_sink(handlers)


def _build_bazaar_threads_federation(
    *,
    bus: EventBus,
    federation_service: FederationService,
    federation_repo: AbstractFederationRepo,
    threads: BazaarThreadService,
    bazaar_repo,
    space_repo,
    remote_member_repo,
    conversation_repo,
    user_repo,
    child_protection: ChildProtectionService,
) -> None:
    """Wire "Ask the seller" threads to the other households (v_74).

    The thread service learns whether the seller's household is paired or
    new enough; the outbound sends each local message to the other person's
    household only; the inbound handler sits on the event registry.
    """
    threads.attach_federation(federation_service, federation_repo)
    BazaarThreadOutbound(
        bus=bus,
        federation_service=federation_service,
        conversation_repo=conversation_repo,
        bazaar_repo=bazaar_repo,
    ).wire()
    handlers = BazaarThreadInboundHandlers(
        bus=bus,
        bazaar_repo=bazaar_repo,
        space_repo=space_repo,
        remote_member_repo=remote_member_repo,
        conversation_repo=conversation_repo,
        user_repo=user_repo,
    )
    # §CP.R / §CP.F2: a protected account is never asked; guardian blocks hold.
    handlers.attach_child_protection(child_protection)
    handlers.attach_to(federation_service)


def _build_app_catalog(config: Config) -> AppCatalogService | None:
    """The app catalog reader, or ``None`` when ``apps_catalog_url`` is empty
    — the documented way to turn the catalog off (``config.py``). With no
    catalog, browse answers "disabled" and update checks find nothing,
    instead of fetching an empty URL (a 500)."""
    url = config.apps_catalog_url.strip()
    if not url:
        return None
    return AppCatalogService(session_factory=release_session, catalog_url=url)


def _build_link_previews(
    config: Config, preferences_service: PreferencesService
) -> LinkPreviewService:
    """The author-side link preview builder behind the SSRF guard.

    The household fetches a linked page once when a member posts it; the
    preview then travels inside the post so receivers never fetch it.
    """
    return LinkPreviewService(
        fetcher=OutboundFetcher(),
        image_processor=ImageProcessor(),
        media_dir=pathlib.Path(config.media_path),
        preferences=preferences_service,
    )


def _build_household_dashboard(
    config: Config,
    repos: SimpleNamespace,
    platform_adapter: PlatformAdapter,
    preferences_service: PreferencesService,
    catalog: Catalog,
    *,
    user_service: UserService,
    presence_service: PresenceService,
    household_zone_service: HouseholdZoneService,
    calendar_service: CalendarService,
    task_service: TaskService,
    shopping_service: ShoppingService,
    timetable_service: TimetableService,
    sticky_service: StickyService,
    theme_service: ThemeService,
    household_chat_service: HouseholdChatService,
    child_protection_service: ChildProtectionService,
    dm_service: DmService,
    map_tile_service: MapTileService,
) -> SimpleNamespace:
    """Settings service, cookie auth, snapshot service and own-port
    listener of the household dashboard (``socialhome/dashboard/``).

    The keyword services are what the read-only snapshots read (the
    household chat only through its read-only glances, filtered by the
    child-protection guardian blocks); the theme service gives the accent
    colour. ``dm_service`` takes the one write: a "Got it" on a mention
    (a ✅ reaction to the household-chat message). ``map_tile_service``
    is the main app's tile proxy, reused for Home's Map tab (``/tiles/…``
    on the dashboard's port) — one upstream, one cache.

    One :class:`DashboardAuth` and one :class:`DashboardRenderer` for the
    process: the login throttle must survive a listener restart (port
    change), and the renderer reads templates + static files from disk —
    done here, at wiring time, never in the server's async start path.
    """
    settings = DashboardSettingsService(
        repos.instance_config,
        fixed_port=platform_adapter.fixed_dashboard_port,
        main_port=config.listen_port,
    )
    auth = DashboardAuth(settings)
    # Wall panels: pending pairings live in memory, like the throttles —
    # one for the process, so a listener restart keeps them. The
    # platform's directory (Home Assistant) lists panels to connect.
    displays = DashboardDisplayService(
        settings,
        auth,
        directory=platform_adapter.displays,
        audit=repos.auth_audit_log,
    )
    renderer = DashboardRenderer(catalog)
    own_names = local_hostnames()
    snapshots = HouseholdDashboardService(
        user_service=user_service,
        presence_service=presence_service,
        household_zones=household_zone_service,
        calendar_service=calendar_service,
        task_service=task_service,
        shopping_service=shopping_service,
        timetable_service=timetable_service,
        sticky_service=sticky_service,
        preferences_service=preferences_service,
        dashboard_settings=settings,
        household_chat=household_chat_service,
        child_protection=child_protection_service,
        acknowledgements=dm_service,
    )
    # The photo screensaver (gallery D10): the picked albums' stored WebPs.
    photos = DashboardPhotoFrameService(
        repos.gallery,
        settings,
        repos.instance_config,
        media_dir=config.media_path,
    )

    async def household_name() -> str:
        prefs = await preferences_service.get_household()
        return prefs.household_name or "Home"

    async def household_tz() -> str:
        return (await preferences_service.get_household()).tz

    async def extra_hosts() -> frozenset[str]:
        return address_hosts(await settings.get())

    def build_app() -> web.Application:
        return build_dashboard_app(
            settings_service=settings,
            auth=auth,
            displays=displays,
            renderer=renderer,
            household_name=household_name,
            household_tz=household_tz,
            household_theme=theme_service.get_household_theme,
            snapshots=snapshots,
            tiles=map_tile_service,
            photos=photos,
            extra_hosts=extra_hosts,
            local_hostnames=own_names,
        )

    # Wall panels find the dashboard over mDNS — only where an announcement
    # can reach the LAN (not from the Home Assistant App's bridge network).
    advertiser = (
        DisplayAdvertiser(host=config.listen_host)
        if Capability.MDNS_ADVERTISE in platform_adapter.capabilities
        else None
    )
    server = DashboardServer(
        build_app=build_app, host=config.listen_host, advertiser=advertiser
    )
    controller = DashboardController(settings, server, local_hostnames=own_names)
    return SimpleNamespace(
        settings=settings,
        auth=auth,
        displays=displays,
        snapshots=snapshots,
        photos=photos,
        advertiser=advertiser,
        server=server,
        controller=controller,
    )


def _build_space_moderation(
    *,
    space_repo,
    user_repo,
    bus: EventBus,
    federation_repo,
    own_instance_id: str,
    space_service: SpaceService,
    page_service: SpacePageService,
    task_service: SpaceTaskService,
    sticky_service: StickyService,
    calendar_service: SpaceCalendarService,
    space_poll_service: PollService,
    bazaar_service: BazaarService,
    federated: SpaceModerationFederation | None = None,
) -> SpaceModerationService:
    """The §4.3 moderation queue + its per-(feature, action) handler
    registry, attached to every content service that can queue.

    Built at startup, once the real ``SpaceService`` (with this household's
    instance id — the queue lives on the host) exists. Posts register only
    ``create``: an edit / delete of somebody else's post is content
    authority's alone and never queues."""
    moderation = SpaceModerationService(
        space_repo,
        user_repo=user_repo,
        bus=bus,
        federation_repo=federation_repo,
        own_instance_id=own_instance_id,
    )
    # A post's poll / schedule poll / Bazaar listing ride with it (created
    # with the post, or on its approval) — and the Bazaar must mint its
    # wrapper post through the real SpaceService, which knows it is the host.
    space_service.attach_post_attachments(
        SpacePostAttachments(
            poll_service=space_poll_service, bazaar_service=bazaar_service
        )
    )
    bazaar_service.attach_spaces(space_service)
    writes = (ContentAction.CREATE, ContentAction.EDIT, ContentAction.DELETE)
    registrations: tuple[tuple[Any, str, Any, tuple[ContentAction, ...]], ...] = (
        (
            space_service,
            "posts",
            PostModerationHandler(space_service),
            (ContentAction.CREATE,),
        ),
        (page_service, "pages", PageModerationHandler(page_service), writes),
        (task_service, "tasks", TaskModerationHandler(task_service), writes),
        (sticky_service, "stickies", StickyModerationHandler(sticky_service), writes),
        (
            calendar_service,
            "calendar",
            CalendarModerationHandler(calendar_service),
            writes,
        ),
    )
    for service, feature, handler, actions in registrations:
        service.attach_moderation(moderation)
        for action in actions:
            moderation.register(feature, action, handler)
    if federated is not None:
        # v_43: items and decisions travel to and from the households that
        # review (SPACE_MODERATION_SUBMITTED / _DECIDED, targeted sends).
        federated.bind(moderation)
    # A household that stops reviewing drops other households' pending items.
    moderation.watch_seats(bus)
    return moderation


#: Browser-loaded media (``<img src>`` / ``<video src>``) served from this
#: household's own storage. These GETs authenticate with a signed URL, i.e.
#: as the constant ``SIGNED_URL_PRINCIPAL``, so they used to land in one
#: household-wide bucket per first two path segments at the 60/min default:
#: one Friends page (22+ avatars) 429'd on its third load and the avatars
#: fell back to initials. Each gets its own looser rule, bucketed per
#: client address (``per_client_signed_rules``) so one busy browser — or a
#: leaked URL — can't drain everyone's budget. 600/min still caps what a
#: single client can pull; the bytes are local, nothing goes upstream.
#: Behind HA ingress (``Capability.INGRESS``) every browser has the
#: Supervisor's address, so the client is the Supervisor-stamped HA user
#: instead (:func:`~socialhome.rate_limiter.ingress_client_key`).
SIGNED_MEDIA_GET_LIMIT: tuple[int, int] = (600, 60)
SIGNED_MEDIA_GET_RULES: tuple[str, ...] = (
    "GET /api/media/*",
    "GET /api/users/*/picture",
    "GET /api/spaces/*/members/*/picture",
    # A space post's author picture (a remote author's, by space-scoped id).
    "GET /api/spaces/*/authors/*/picture",
    "GET /api/spaces/*/cover",
    "GET /api/spaces/*/icon",
)


def _build_middleware(
    config: Config,
    limiter: RateLimiter,
    *,
    capabilities: frozenset[Capability] = frozenset(),
):
    """Compose the HTTP middleware stack.

    Order matters: hardening runs first (cheap rejects), then auth,
    then per-route rate limiting. This mirrors the §25.7 hardening
    section in the spec.
    """
    # A household gallery video (5 minutes of phone video) is bigger than
    # the generic media cap; its route streams it to disk under its own.
    body_size_middleware = build_body_size_middleware(
        large_uploads=(GALLERY_LARGE_UPLOAD,),
    )
    cors_middleware = build_cors_deny_middleware(
        allowed_origins=config.cors_allowed_origins,
    )
    rate_middleware = build_rate_limit_middleware(
        limiter,
        default_limit=60,
        default_window_s=60,
        # Order matters: the most-specific patterns must come first so
        # they short-circuit the broader prefix matches that follow.
        per_client_signed_rules=frozenset(SIGNED_MEDIA_GET_RULES),
        signed_client_key=(
            ingress_client_key
            if Capability.INGRESS in capabilities
            else address_client_key
        ),
        limits={
            **dict.fromkeys(SIGNED_MEDIA_GET_RULES, SIGNED_MEDIA_GET_LIMIT),
            # Discover-tab avatars proxied from a GFS: every hit is an
            # upstream fetch, so — like map tiles — the bucket stays
            # household-wide (not in ``per_client_signed_rules``) to cap
            # what a leaked URL can drive at the GFS. Its own rule so it
            # no longer shares the 60/min ``api/gfs`` default bucket.
            "GET /api/gfs/*/moments/users/*/picture": (300, 60),
            # Action endpoints (use ``*`` glob so the {id} segment matches).
            "/api/spaces/*/ban": (5, 60),  # moderation
            "/api/calls/*/decline": (10, 60),
            "/api/calls/*/hangup": (30, 60),
            # Trickle ICE: every leg of a group-call mesh posts its own
            # candidates within seconds (5 legs × several candidates), and
            # the broad ``/api/calls`` limit below would 429 them.
            "/api/calls/*/ice": (300, 60),
            # The rest of an in-call browser's traffic gets its own buckets
            # too: under the broad 10/min ``/api/calls`` limit a callee who
            # had been in a call within the last minute (``quality`` is
            # sampled every 10 s) got 429 on ``POST /join`` and its
            # callee-to-callee leg was never offered. A group callee
            # answers the ring plus one leg per other callee (≤ 4) and
            # offers its own legs in one ``join``.
            "/api/calls/*/answer": (60, 60),
            "/api/calls/*/join": (30, 60),
            "/api/calls/*/quality": (30, 60),
            "/api/calls/ice-servers": (30, 60),
            # Map tiles — *looser* than the default, and listed ahead of
            # any broader prefix because ``_pick`` returns the first
            # match in insertion order. Leaflet's ``<img>`` loads all
            # authenticate as the constant ``SIGNED_URL_PRINCIPAL``, so
            # one bucket is shared by every member of the household and
            # every map on the page; a desktop viewport is ~20 tiles, so
            # the 60/min default turned the map grey after one pan.
            # 1200/min covers several members panning several maps while
            # still capping what a leaked signed URL can drive upstream —
            # unbounded traffic from the household IP risks an OSMF ban.
            "/api/map/tiles": (1200, 60),
            # Conversations — *looser* than the default. Every
            # ``/api/conversations/...`` path shares one bucket per user,
            # and opening a single thread costs about 8 requests (list,
            # item, members, messages, delivery states, gaps, read, …),
            # so the 60/min default 429'd the 8th thread opened in a
            # minute and the thread rendered empty. 600/min covers fast
            # switching between chats and the embedded household chat.
            "/api/conversations": (600, 60),
            # Spaces — *looser* than the default for the same reason:
            # opening one space costs ~10 requests (detail, members, feed,
            # theme, moderation, proposals, notif-prefs, compat, chat, …),
            # so the 60/min default 429'd the ~6th space opened in a minute.
            # The writes worth keeping tight get method rules (they match
            # the method and whole path, and win over every path rule):
            # create shares its path with the list, so it needs one.
            "POST /api/spaces": (20, 60),  # create
            "POST /api/spaces/join": (20, 60),  # redeem an invite code
            "POST /api/spaces/*/join-requests": (20, 60),
            "POST /api/spaces/*/invite-tokens": (30, 60),
            "POST /api/spaces/*/remote-invites": (30, 60),
            "POST|DELETE /api/spaces/*/subscribe": (20, 60),
            "/api/spaces": (600, 60),
            # Sensitive surfaces — tighter than the 60/min default.
            "/api/me/tokens": (10, 60),  # API token create
            # Household posting. A method rule: as a path prefix it also
            # capped reading a post's comments, reactions and permalink at
            # 30/min. Those, and commenting / reacting, use the 60/min
            # default ``api/feed`` bucket.
            "POST /api/feed/posts": (30, 60),
            # The home page's corner bundle: refreshed (throttled, ≤ 1 per
            # 10 s per open page) on live frames, so it gets its own bucket
            # instead of sharing the 60/min ``api/me`` one with profile
            # writes. 120/min covers a few open tabs and devices.
            "GET /api/me/corner": (120, 60),
            # Bazaar reads: each listing card reads its listing (bids,
            # offers and saved flag ride along), so a feed of 20 listings
            # plus the Bazaar page 429'd under the 60/min default. Reads are
            # local and cheap: 300/min per person. Bids, offers, questions
            # and saves stay in the 60/min default ``api/bazaar`` bucket.
            # One rule (one bucket) for the list and every read under it.
            "GET /api/bazaar*": (300, 60),
            # Changing who sees today's highlight: each change can send the
            # day's frames (≤ 30) to every household it adds, so at most 6
            # changes an hour per author — ≤ 6 × 30 envelopes per added
            # household an hour, one author's own action.
            "PATCH /api/highlights/*/audience": (6, 3600),
            # Composer live link card — each call may make the household
            # fetch a page (the service adds its own per-member and
            # household fetch budget on top).
            "/api/link-preview": (30, 60),
            # Resolving a scanned / pasted GFS invite link: each call makes
            # the household ask that GFS once (an anonymous request).
            "POST /api/spaces/invite-link": (10, 60),
            # App messages (moves) get their own bucket (C#31): a game's
            # move is a store write plus a send, and every app call shared
            # the 60/min ``/api/apps`` default, so a quick game 429'd. Each
            # send is one envelope to one household (never a fan-out):
            # ≤ 300 a minute per person.
            # fnmatch's ``*`` crosses ``/``: messages at a group table
            # (``POST …/groups/{sid}/messages``, v_76) share this bucket;
            # the table's hub adds its own send budget (600 envelopes a
            # minute per table).
            "POST /api/apps/*/messages": (300, 60),
            # An app's saved data (``store`` list / get / set / delete) gets
            # its own bucket too: a fast game saves around each move (a
            # Battleships shot, the board), so writes paired 1:1 with moves
            # hit the 60/min default. Sized like the moves it goes with: each
            # call touches one key of the caller's own data, at most
            # ``APP_KV_MAX_VALUE_BYTES`` (64 KiB) — ≤ 300 × 64 KiB ≈ 19 MiB a
            # minute per person at the worst, inside the 500-key quota, local
            # only (never federated). Method rules on the store's own verbs:
            # fnmatch's ``*`` crosses ``/``, so a path rule would also take
            # ``POST …/sessions/store…/accept`` out of the default bucket.
            "GET|PUT|DELETE /api/apps/*/store/*": (300, 60),
            "GET /api/apps/*/store": (300, 60),
            # Gallery uploads get their own bucket: picking a holiday's 80
            # photos sent 80 POSTs through the 60/min default, which the
            # album and item lists shared — 79 were refused and the album
            # read "empty". The SPA sends one file at a time, so a batch is
            # bounded by upload time anyway; each file is ≤ 100 MiB, checked
            # against the household storage quota, and stored here (a space
            # album's items federate per item to member households only).
            # Browsing (lists, album detail) gets a loose bucket of its own,
            # like Spaces, so a big upload never locks the gallery.
            "POST /api/gallery/albums/*/items": (300, 60),
            # One share copies up to 50 photos to a space's member
            # households (≈ 50 × 0.55 MB × households − 1): ten a minute
            # is plenty for a person and bounds what a script could send.
            "POST /api/gallery/share": (10, 60),
            "/api/gallery": (600, 60),
            # GPS pings: 10 a minute per PERSON is enforced by the view
            # (``routes/presence.py``) — Home Assistant posts the whole
            # household's with one token. This is only the ceiling for that
            # token: a household of 30 at the full rate.
            "/api/presence/location": (300, 60),
            "/api/calls": (10, 60),  # initiate / signal
            # Connection management — per-peer reads (visible users,
            # transport detail), admin toggles (home sharing, GFS fallback)
            # and unpair. Opening one Manage panel spends two requests, so
            # the old 5/min handshake bucket 429'd after two opens and a
            # toggle. The longest matching prefix wins.
            "/api/pairing/connections": (30, 60),
            # Cancelling pending pairings — an admin clearing a few stale
            # cards in a row; the same cadence as connection management.
            "/api/pairing/pending": (30, 60),
            # The read-only inboxes (auto-pair and relay requests), which the
            # Connections page refetches on WS events: one bucket of their
            # own, so neither they nor the handshakes starve the other. A
            # method rule: the approve / decline POSTs under the same paths
            # stay handshakes (``*-requests`` matches only the list paths).
            "GET /api/pairing/*-requests": (30, 60),
            # Pairing handshakes (initiate / accept / confirm / introduce,
            # auto-pair, inbox approve / decline). Admin-only and
            # authenticated; at 5/min an admin pairing a room of households
            # (a community event) 429'd mid-handshake from the third one.
            # One pairing spends 2–3 calls per side, so 30/min is ~10 a
            # minute; each pairing's federation cost is one handshake with
            # one peer, never a fan-out.
            "/api/pairing": (30, 60),
        },
    )
    return (
        body_size_middleware,
        cors_middleware,
        rate_middleware,
        build_space_seat_gate_middleware(),
    )


def create_app(config: Config | None = None) -> web.Application:
    """Build and return the configured :class:`wirehawk.web.Application`.

    The application is **not** started here — call ``web.run_app()`` or
    hand it to a test server, with its own ``config``: it holds the server settings
    (:func:`~socialhome.http_server.household_server_config`). Startup/shutdown hooks are registered so
    the app is self-contained.

    Parameters
    ----------
    config:
        Optional pre-built config. When ``None`` (the default) the factory
        calls ``Config.from_env()`` — suitable for production. Pass an
        explicit config in tests.
    """
    if config is None:
        config = Config.from_env()

    # Configure logging
    logging.basicConfig(level=getattr(logging, config.log_level, logging.INFO))

    # Capture ``warnings.warn(...)`` calls through the standard logger
    # so deprecation / resource warnings flow through the same
    # handlers and filters as everything else (mirrors HA Core's
    # ``async_enable_logging``).
    logging.captureWarnings(True)

    # Quiet the server's per-request access log — every request was
    # being emitted at INFO and drowning real signal. Home Assistant
    # Core (``homeassistant/bootstrap.py``) and the Supervisor
    # (``supervisor/bootstrap.py``) set theirs to WARNING too.
    logging.getLogger("wirehawk.access").setLevel(logging.WARNING)
    # The traceback of a failed request may hold a bearer token.
    logging.getLogger("wirehawk.web").addFilter(SECRETS_LOG_FILTER)

    # Route libdatachannel's native ICE/DTLS/SCTP logs through Python's
    # logging module so operators see them in the same stream they
    # already watch. The adapter derives the native filter level from
    # the Python logger's effective level, so INFO-level deployments
    # pay no formatting cost for DEBUG traffic.
    rtc.install_python_logger(logging.getLogger("aiolibdatachannel"))

    # ── Database ─────────────────────────────────────────────────────────
    db = AsyncDatabase(
        config.db_path,
        batch_max=config.db_write_batch_max,
        batch_timeout_ms=config.db_write_batch_timeout_ms,
    )

    # ── Repositories ─────────────────────────────────────────────────────
    repos = _build_repos(db)
    #: The local-community daily join budgets (SQLite, migration 0109) —
    #: one instance shared by every seat path.
    local_area_budget = LocalAreaBudget(repos.local_area_attempt)
    # Local aliases so the rest of the wiring stays readable.
    user_repo = repos.user
    post_repo = repos.post
    space_repo = repos.space
    space_post_repo = repos.space_post
    notification_repo = repos.notification
    conversation_repo = repos.conversation
    task_repo = repos.task
    space_task_repo = repos.space_task
    calendar_repo = repos.calendar
    space_cal_repo = repos.space_cal
    shopping_repo = repos.shopping
    outbox_repo = repos.outbox
    federation_repo = repos.federation
    page_repo = repos.page
    sticky_repo = repos.sticky
    highlight_repo = repos.highlight
    moment_repo = repos.moment
    bazaar_repo = repos.bazaar
    push_sub_repo = repos.push_sub
    gallery_repo = repos.gallery
    space_key_repo = repos.space_key
    search_repo = repos.search
    theme_repo = repos.theme
    profile_picture_repo = repos.profile_picture
    space_cover_repo = repos.space_cover
    space_icon_repo = repos.space_icon
    space_bot_repo = repos.space_bot

    # ── Event bus ────────────────────────────────────────────────────────
    bus = EventBus()

    # ── Services ─────────────────────────────────────────────────────────
    # own_instance_public_key is fetched in on_startup (db not open yet);
    # we pass a sentinel and patch in the startup hook.
    _sentinel_pk: bytes = bytes(32)

    # What runs under each sign-in: the auth strategies fill it, a revocation
    # in ``UserService`` ends it.
    active_requests = web.ActiveRequests()
    user_service = UserService(
        user_repo,
        bus,
        own_instance_public_key=_sentinel_pk,
        profile_picture_repo=profile_picture_repo,
        active_requests=active_requests,
    )
    feed_service = FeedService(
        post_repo,
        user_repo,
        bus,
        media_dir=pathlib.Path(config.media_path),
        media_refs=repos.media_reference,
    )
    space_service = SpaceService(
        space_repo,
        space_post_repo,
        user_repo,
        bus,
        own_instance_id="unknown",  # patched on startup
        media_dir=pathlib.Path(config.media_path),
        media_refs=repos.media_reference,
    )
    space_service.attach_profile_picture_repo(profile_picture_repo)
    space_service.attach_cover_repo(space_cover_repo)
    space_service.attach_icon_repo(space_icon_repo)
    space_service.attach_gallery_repo(gallery_repo)
    space_service.attach_bazaar_repo(bazaar_repo)
    space_service.attach_local_area_budget(local_area_budget)
    # Multi-admin approval (quorum) for critical space actions (dissolve /
    # publication-tier). ``own_instance_id`` is patched on startup like
    # SpaceService; ``attach`` wires federation + space_service below.
    space_approval_service = SpaceApprovalService(
        repos.space_proposal,
        space_repo,
        repos.space_remote_member,
        user_repo,
        bus,
        own_instance_id="unknown",  # patched on startup
    )
    space_approval_service.attach(space_service=space_service)
    # i18n catalog — loaded once at process start, used by NotificationService.
    i18n_dir = Path(__file__).parent / "i18n" / "messages"
    i18n = Catalog.from_directory(i18n_dir)

    notification_service = NotificationService(
        notification_repo,
        user_repo,
        space_repo,
        bus,
        i18n=i18n,
        conversation_repo=conversation_repo,
    )
    # v_3 DM media sync — preview builder + DM_MEDIA_BLOB outbox
    # scheduler. Wired before DmService so it can be passed in;
    # ``attach_federation`` later sets the FederationService once it
    # exists (DM ↔ federation cycle).
    dm_media_sync_service = DmMediaSyncService(
        convos=conversation_repo,
        outbox=repos.dm_media_outbox,
        federation=None,  # set by attach_federation below
        media_dir=pathlib.Path(config.media_path),
        visibility_repo=repos.peer_user_visibility,
        federation_repo=federation_repo,
    )
    # Space media sync — same shape as DmMediaSyncService but tied
    # to space_media_outbox so the two streams backoff
    # independently. Federation attached post-stack-build like DM.
    space_media_sync_service = SpaceMediaSyncService(
        outbox=repos.space_media_outbox,
        federation=None,
        media_dir=pathlib.Path(config.media_path),
        federation_repo=federation_repo,
    )
    # DmService starts without ``audio_transcription`` — the platform
    # adapter is built much later in ``create_app``, so the service is
    # attached via :meth:`DmService.attach_audio_transcription` (same
    # pattern as ``attach_federation``) once the adapter exists.
    # ``media_dir`` is safe to pass now; it doesn't depend on the
    # adapter.
    dm_service = DmService(
        conversation_repo,
        user_repo,
        bus,
        dm_routing_repo=repos.dm_routing,
        media_sync=dm_media_sync_service,
        media_dir=pathlib.Path(config.media_path),
        media_refs=repos.media_reference,
        visibility_repo=repos.peer_user_visibility,
    )
    report_repo = SqliteReportRepo(db)
    report_service = ReportService(
        report_repo=report_repo,
        user_repo=user_repo,
        bus=bus,
        space_repo=space_repo,
        space_post_repo=space_post_repo,
        remote_member_repo=repos.space_remote_member,
        scope=ReportScope(
            space_post_repo=space_post_repo,
            post_repo=post_repo,
            page_repo=page_repo,
            sticky_repo=sticky_repo,
            space_task_repo=space_task_repo,
            space_calendar_repo=repos.space_cal,
            gallery_repo=gallery_repo,
        ),
    )
    task_service = TaskService(task_repo, bus, user_repo=user_repo)
    space_task_service = SpaceTaskService(
        space_task_repo,
        bus,
        space_repo=space_repo,
        remote_member_repo=repos.space_remote_member,
    )
    sticky_service = StickyService(sticky_repo, bus, space_repo=space_repo)
    timetable_service = _build_timetables(repos, bus)
    space_timetable_service = _build_space_timetables(repos, bus)
    calendar_service = CalendarService(calendar_repo, bus)
    # Subscribe to UserProvisioned so every freshly-created household
    # member gets a default calendar row — without this, the household
    # calendar's member-filter strip stays hidden until the new member
    # manually clicks "+ New event" the first time.
    calendar_service.wire()
    space_cal_service = SpaceCalendarService(
        space_cal_repo,
        bus,
        media_dir=pathlib.Path(config.media_path),
        media_refs=repos.media_reference,
    )
    # Phase E: subscribe to SpaceMemberLeft so leaving a space drops
    # your RSVPs on its events.
    space_cal_service.wire()
    shopping_service = ShoppingService(shopping_repo, bus)

    # Wire notification handlers onto the bus, each event one job on the
    # delivery worker (started / drained with the app).
    notification_delivery = _build_notification_delivery(notification_service)
    notification_service.wire()

    # ── WebSocket realtime ────────────────────────────────────────────────
    ws_manager = WebSocketManager()
    realtime_service = RealtimeService(
        bus,
        ws_manager,
        user_repo=user_repo,
        space_repo=space_repo,
        conversation_repo=conversation_repo,
        media_transcode_repo=repos.media_transcode,
        cp_repo=repos.cp,
        gallery_repo=repos.gallery,
        calendar_repo=repos.calendar,
    )
    realtime_service.wire()

    # ── Web Push ──────────────────────────────────────────────────────────
    vapid = load_or_create_vapid(config.data_dir)
    push_service = PushService(sub_repo=push_sub_repo, vapid=vapid)
    # Hook push fan-out into the notification service (§25.3 — title only).
    notification_service.attach_push_service(push_service)
    # Handled pushes come back off the devices (read, answered, handled).
    push_withdraw_service = PushWithdrawService(user_repo)
    push_withdraw_service.attach_push_service(push_service)
    notification_service.attach_push_withdraw(push_withdraw_service)
    # Let the DM notification path skip recipients with the thread
    # open — see :meth:`NotificationService.on_dm_message_created`.
    notification_service.attach_ws_manager(ws_manager)

    # ── Search (FTS5) ─────────────────────────────────────────────────────
    search_service = SearchService(bus, search_repo)
    search_service.wire()
    # Access filtering (§23.2.6): drop hits the caller can't see.
    search_service.attach_access_repos(
        space_repo=space_repo,
        user_repo=user_repo,
        conversation_repo=conversation_repo,
    )

    # ── Themes ────────────────────────────────────────────────────────────
    theme_service = ThemeService(theme_repo, space_repo)

    # ── Storage quota ─────────────────────────────────────────────────────
    storage_quota = StorageQuotaService(
        media_path=config.media_path,
        quota_bytes=config.max_storage_bytes,
        space_sync_bytes=config.space_sync_max_bytes,
        # Owner 2026-11-28: an admin's storage settings survive a restart.
        settings_repo=repos.instance_config,
    )

    # ── Backup (HA-mode only) ─────────────────────────────────────────────
    # Backup service — adapter-agnostic. HA Supervisor calls pre/post
    # snapshot; standalone operators call via API or cron.
    backup_service = BackupService(db, config.media_path, schema_version=1)
    recovery_kit_service = RecoveryKitService(db, config.data_dir)

    # ── Idempotency + reconnect orchestration ────────────────────────────
    idempotency_cache = IdempotencyCache(ttl_seconds=3600)
    reconnect_queue = ReconnectSyncQueue()

    # ── GFS connection service (§24) ────────────────────────────────────
    gfs_connection_service = GfsConnectionService(repos.gfs_connection)
    gfs_server_selection = _build_gfs_server_selection(
        repos=repos, bus=bus, gfs_connection_service=gfs_connection_service
    )
    # A listed space's public link opens the same pinned viewer as this
    # household's public highlight and moment links.
    gfs_server_selection.attach_viewer(
        base_url=config.highlights_public_viewer_base_url,
        viewer=load_pinned_viewer(),
    )
    # Hook space_service so a space entering the global tier is listed on
    # the GFSs its owner chose, and one leaving it is withdrawn from the
    # GFSs that list it (§D1). Never "every active GFS".
    space_service.attach_gfs_connection_service(gfs_connection_service)
    space_service.attach_gfs_server_selection(gfs_server_selection)

    # ── Public space discovery (GFS poll) ────────────────────────────────
    public_space_discovery = PublicSpaceDiscoveryService(
        repos.public_space,
        gfs_connection_repo=repos.gfs_connection,
    )
    # A connection added or removed refreshes Discover at once — not at the
    # next hourly tick (before, a new GFS's spaces showed only after a
    # restart, and a removed one's stayed listed).
    gfs_connection_service.attach_on_connected(
        public_space_discovery.on_connections_changed
    )
    gfs_connection_service.attach_on_removed(
        public_space_discovery.on_connections_changed
    )
    # v_97 — a join of a GFS-directory space needs a ring connection to a
    # GFS whose directory lists it (firm consent).
    space_service.attach_gfs_listing_sources(public_space_discovery.listed_on)

    # ── A space's member + follower counts (owner decision 2026-11-23) ───
    # Shown on the space page from the roster or the host's shared listing;
    # re-shared (coalesced) when they change, once federation is up.
    space_listing_counts = SpaceListingCountsService(
        bus=bus,
        space_repo=repos.space,
        public_space_repo=repos.public_space,
        peer_space_directory_repo=repos.peer_space_directory,
        gfs=gfs_connection_service,
    )
    space_listing_counts.wire()

    # ── Map tile proxy ───────────────────────────────────────────────────
    # OSM returns 403 to browser-issued tile requests (a browser cannot set
    # ``User-Agent``/``Referer``), so the backend fetches tiles instead with
    # an identifying agent string. ``attach_session`` happens in startup.
    map_tile_service = MapTileService(
        config.map_tile_url,
        user_agent=MAP_TILE_USER_AGENT,
    )

    # ── Background video-transcode scheduler ─────────────────────────────
    # Drains ``media_transcode_jobs`` — the upload endpoints stash source
    # bytes + enqueue a row, this service transcodes in the background so
    # uploads return immediately with a "processing" placeholder. Started
    # in ``_on_startup`` / stopped in cleanup alongside the DM media sync.
    media_transcode_service = MediaTranscodeService(
        repo=repos.media_transcode,
        media_dir=pathlib.Path(config.media_path),
        processor=VideoProcessor(),
        bus=bus,
    )

    # ── Gallery service ──────────────────────────────────────────────────
    gallery_service = GalleryService(
        gallery_repo,
        space_repo,
        bus,
        config,
        media_transcode_repo=repos.media_transcode,
        media_transcode_service=media_transcode_service,
        media_refs=repos.media_reference,
        user_repo=repos.user,
        storage_quota=storage_quota,
        instance_config=repos.instance_config,
    )
    # Leaving the household keeps photos: a removed person's albums pass
    # to an admin. Deleted household photos wait 30 days in the trash.
    gallery_service.wire()
    gallery_trash_purge_scheduler = GalleryTrashPurgeScheduler(gallery_service)
    # D9: one "new photos" event per upload batch, coalesced on the server.
    gallery_upload_batcher = GalleryUploadBatcher(bus)
    gallery_upload_batcher.wire()
    # "On this day" (D14): one memory card per person, never a notification.
    gallery_on_this_day_service = GalleryOnThisDayService(
        gallery_repo, repos.user, gallery_service
    )
    # Favourites (D12): each person's own ♡, private, never federated.
    gallery_favourites_service = GalleryFavouritesService(
        gallery_repo, space_repo, gallery_service
    )
    # D8: share a copy of household photos to the feed, a space or a chat
    # — through those targets' own services, no new federation event.
    gallery_share_service = GalleryShareService(
        repo=gallery_repo,
        gallery=gallery_service,
        feed=feed_service,
        spaces=space_service,
        space_repo=space_repo,
        dms=dm_service,
        conversation_repo=conversation_repo,
        user_repo=repos.user,
        transcode_repo=repos.media_transcode,
        transcode_service=media_transcode_service,
        bus=bus,
        media_dir=pathlib.Path(config.media_path),
        media_refs=repos.media_reference,
        storage_quota=storage_quota,
    )
    gallery_share_service.wire()

    # ── System "Posts" album bridge (§Gallery) ──────────────────────────
    # Subscribes to feed-post lifecycle events and mirrors photo/video
    # media into the auto-managed "Posts" album per scope. Lazy
    # creation: the album row only appears once a member shares
    # something with media.
    system_album_bridge = SystemAlbumBridge(gallery_service, bus)
    system_album_bridge.wire()

    # ── Child protection service ────────────────────────────────────────
    child_protection_service = ChildProtectionService(repos.cp, user_repo, bus)
    # The space repo for the guardian's space views; ``kick_from_space``
    # ends a seat through the space service (attached at startup).
    child_protection_service.attach_space_repo(space_repo)
    child_protection_service.attach_conversation_repo(conversation_repo)
    # An ended pairing is a household the DM rule (§CP.F3) now refuses:
    # protected accounts step out of what still seats it.
    child_protection_service.wire()

    # ── Personal user aliases (§4.1.6) ──────────────────────────────────
    # Viewer-private renames of other users (local or remote). Used by
    # the member-list endpoint and any future render path that needs
    # alias resolution. Aliases never federate.
    alias_service = AliasService(repos.alias, repos.user)
    alias_resolver = AliasResolver(repos.alias)
    person_summary_service = _build_person_summary(repos, alias_resolver)

    # ── Preferences service (household-wide + per-user toggles) ─────────
    preferences_service = PreferencesService(
        repo=repos.preferences,
        bus=bus,
    )

    # Gallery search (D11): captions, album names, who added it, month /
    # year — under every rule of who may see an album. The global search
    # shows its count on the "Photos" chip.
    gallery_search_service = GallerySearchService(
        gallery_repo,
        space_repo,
        user_repo,
        gallery_service,
        household_features=preferences_service,
    )
    search_service.attach_gallery_search(gallery_search_service)

    # ── System chats (household chat on group-DM storage) ───────────────
    # Access is decided live by the policy (DmService defers to it for every
    # conversation with ``system_scope`` set); the service keeps the seats.
    household_chat_access = HouseholdChatAccess(preferences_service)
    system_chat_policy = SystemChatPolicy(user_repo, household=household_chat_access)
    dm_service.attach_system_chats(system_chat_policy)
    household_chat_service = HouseholdChatService(
        conversation_repo, user_repo, household_chat_access, bus
    )
    household_chat_service.wire()
    # A space's chat: its local writer seats while ``features.chat`` is on
    # (the federation half is wired with the federation stack, see
    # ``_build_space_chat_federation``).
    space_chat_access = SpaceChatAccess(space_repo, repos.space_remote_member)
    system_chat_policy.register(SystemChatScope.SPACE, space_chat_access)
    space_chat_service = SpaceChatService(
        conversation_repo,
        user_repo,
        space_repo,
        space_chat_access,
        system_chat_policy,
        bus,
    )
    space_chat_service.wire()

    # ── Link previews (author-side, SSRF-guarded) ────────────────────────
    link_preview_service = _build_link_previews(config, preferences_service)
    feed_service.attach_link_previews(link_preview_service)
    space_service.attach_link_previews(link_preview_service)

    # ── App service (Social Home Apps install / uninstall / enable) ──────
    app_catalog = _build_app_catalog(config)
    app_service = AppService(
        repo=repos.app,
        catalog=app_catalog,
        apps_path=pathlib.Path(config.apps_path),
        downloader=download_bundle,
        bus=bus,
        cp_repo=repos.cp,
        core_version=__version__,
        users=repos.user,
        group_repo=repos.app_group,
    )

    # Feature gating for §18: wire household toggle enforcement into
    # every service that owns a toggleable surface. Disabling
    # ``feat_tasks`` immediately makes POST /api/tasks return 403.
    feed_service.attach_household_features(preferences_service)
    task_service.attach_household_features(preferences_service)
    timetable_service.attach_household_features(preferences_service)
    calendar_service.attach_household_features(preferences_service)
    # Age-from-birthday checks count in the household's tz.
    child_protection_service.attach_household_features(preferences_service)
    # Space-calendar event creation walks the same tz resolution chain
    # as personal events. Wire the helpers it needs: the household
    # service (final UTC fallback) and the space repo (per-space tz).
    space_cal_service.attach_household_features(preferences_service)
    space_cal_service.attach_space_repo(space_repo)
    feed_service.attach_storage_quota(storage_quota)

    # Schedule-poll → space calendar bridge (§9 / §23.53). Needs both
    # the space calendar service and the household-features toggle
    # service, so it wires in here (after both are built).
    schedule_calendar_bridge = ScheduleCalendarBridge(
        bus=bus,
        space_calendar_service=space_cal_service,
        household_features=preferences_service,
    )
    schedule_calendar_bridge.wire()

    # Phase B: surface calendar events in the space feed. Subscribes to
    # CalendarEventCreated/Updated/Deleted on the bus and writes a
    # PostType.EVENT post via the post repo. Idempotent — a duplicate
    # CalendarEventCreated (e.g. local + federation replay) is a no-op.
    calendar_feed_bridge = CalendarFeedBridge(
        bus=bus,
        post_repo=space_post_repo,
        calendar_repo=space_cal_repo,
        space_repo=space_repo,
        remote_member_repo=repos.space_remote_member,
    )
    calendar_feed_bridge.wire()

    # Personal-calendar mirror for space RSVPs (§23.7 follow-up):
    # accepting "going" on a space event drops a mirror onto the
    # member's personal calendar so they see their commitments
    # alongside household events. Subscribes to SpaceRsvpChanged +
    # CalendarEventUpdated/Deleted on the bus.
    space_rsvp_mirror_bridge = SpaceRsvpMirrorBridge(
        bus=bus,
        calendar_repo=calendar_repo,
        space_calendar_repo=space_cal_repo,
        user_repo=user_repo,
    )
    space_rsvp_mirror_bridge.wire()

    # Phase D: per-user space-event reminder scheduler. Polls fire_at
    # on a 30 s cadence and emits EventReminderDue events that the
    # notification service translates into push + in-app rows.
    # Started/stopped from app's on_startup / on_cleanup hooks below.
    space_calendar_reminder_scheduler = SpaceCalendarReminderScheduler(
        calendar_repo=space_cal_repo,
        bus=bus,
    )
    notification_service.attach_calendar_repo(space_cal_repo)
    notification_service.attach_remote_member_repo(repos.space_remote_member)
    notification_service.attach_author_profile_repo(repos.space_author_profile)
    # Only a household below v_43 warns about "Reviewed" (federated moderation).
    notification_service.attach_federation_repo(repos.federation)
    notification_service.attach_report_repo(report_repo)
    notification_service.attach_bazaar_repo(bazaar_repo)
    # "Needs you" checks a game invite still waits.
    notification_service.attach_app_repo(repos.app)
    # Game rows ("Your turn with Ben in Chess", invites, …) name the app in
    # the reader's language.
    notification_service.attach_app_catalog(app_catalog)
    notification_service.attach_personal_calendar_repo(calendar_repo)
    # D6 comment audience + D13 post reactions read the posts.
    notification_service.attach_post_repos(repos.post, repos.space_post)
    # A closed poll tells the people who voted in it (poll_result).
    notification_service.attach_poll_repos(repos.poll, repos.space_poll)
    # An upload batch tells who sees the album ("new photos", D9).
    notification_service.attach_gallery_repo(gallery_repo)

    # ── Per-user data export (§25.8.7) ──────────────────────────────────
    data_export_service = DataExportService(db)

    # ── DM relay routing (§12.5) ────────────────────────────────────────
    dm_routing_service = DmRoutingService(
        repos.dm_routing,
        federation_repo,
        child_protection_service=child_protection_service,
        visibility_repo=repos.peer_user_visibility,
    )

    # ── Page conflict resolution (§4.4.4.1) ─────────────────────────────
    # Built before the federation stack: the inbound handler and the
    # §25.6 sync receiver apply other households' versions through it
    # (v_48), sharing its per-page lock with local edits.
    page_conflict_service = PageConflictService(page_repo, bus=bus)
    # Space wiki writes: scope, writer seat, ``pages`` access level (§4.3).
    space_page_service = SpacePageService(
        page_repo,
        space_repo=space_repo,
        bus=bus,
        conflict_service=page_conflict_service,
        # v_82: a member's own draft file vs. its page-scoped copy.
        media_dir=pathlib.Path(config.media_path),
    )

    # ── Household zones (local-only; GPS→zone match for presence) ──────
    household_zone_service = HouseholdZoneService(repos.household_zone, bus=bus)

    # ── Presence service (local + remote) ──────────────────────────────
    presence_service = PresenceService(
        repos.presence, repos.user, bus, zone_matcher=household_zone_service
    )

    # ── Online status (session presence) ───────────────────────────────
    online_status_service = OnlineStatusService(
        ws_manager=ws_manager,
        user_repo=repos.user,
        bus=bus,
    )

    # ── Per-space zone catalogue (§23.8.7) ─────────────────────────────
    space_zone_service = SpaceZoneService(
        repos.space_zone,
        repos.space,
        repos.user,
        bus,
    )

    # ── Poll + schedule-poll service (§9) ──────────────────────────────
    poll_service = PollService(repos.poll, bus)
    space_poll_service = PollService(repos.space_poll, bus)
    # Polls past their ``closes_at`` close on the household that wrote them.
    poll_deadline_scheduler = PollDeadlineScheduler((poll_service, space_poll_service))

    # ── Bazaar service + expiry scheduler (§9, §23.15) ─────────────────
    # Bazaar listings are space-scoped: the wrapper post lives in
    # ``space_posts`` (not the household feed), so we wire SpaceService
    # rather than FeedService. Membership / writability / moderation
    # gates are inherited from SpaceService.create_post.
    bazaar_service = BazaarService(bazaar_repo, bus)
    bazaar_service.attach_spaces(space_service)
    bazaar_expiry_scheduler = BazaarExpiryScheduler(bazaar_service)
    # "Ask the seller" (v_74): DmService asks it on every message in a
    # listing thread; federation attaches at startup.
    bazaar_thread_service = BazaarThreadService(
        bazaar_service=bazaar_service,
        bazaar_repo=bazaar_repo,
        conversation_repo=conversation_repo,
        user_repo=user_repo,
        space_repo=space_repo,
        remote_member_repo=repos.space_remote_member,
        dm_service=dm_service,
    )
    dm_service.attach_listing_threads(bazaar_thread_service)
    # A listing's questions and answers (v_75): the seller writes them; the
    # outbound sends each change to every member household.
    bazaar_faq_service = BazaarFaqService(
        bazaar_service=bazaar_service, bazaar_repo=bazaar_repo, bus=bus
    )

    # ── Highlights (§Highlights) ────────────────────────────────────────────
    highlight_service = HighlightService(
        highlight_repo,
        user_repo,
        bus,
        media_dir=pathlib.Path(config.media_path),
        media_refs=repos.media_reference,
        post_repo=repos.post,
        space_post_repo=repos.space_post,
        space_repo=repos.space,
    )
    highlight_retention_scheduler = HighlightRetentionScheduler(highlight_service)
    # Public-publish service. ``attach_session`` + ``attach_identity``
    # are called from the startup hook once the shared HTTP client
    # and federation signing key are available — same lifecycle as
    # ``ReportService``.
    highlight_publication_service = HighlightPublicationService(
        highlight_repo,
        repos.gfs_connection,
        # Mints a link only on a GFS whose signed capability block proves
        # its viewer page opens the sealed stream.
        gfs_capabilities=gfs_connection_service,
        # Links open the pinned viewer (a page no GFS serves); empty base
        # URL → the GFS-served page (less safe, self-hosters' choice).
        public_viewer_base_url=config.highlights_public_viewer_base_url,
        pinned_viewer=load_pinned_viewer(),
    )
    # Author-side signalling answerer for the public-highlight flow.
    # ``attach_session`` + ``attach_identity`` happen in the startup
    # hook (mirrors ``HighlightPublicationService``); the WS supervisor
    # forwards every ``highlight_signal`` frame here.
    # One cache of the small public profile pictures (M4): re-encoded once
    # per source picture, shared by the public highlight page and the
    # author profiles for a space's followers.
    public_picture_cache = PublicPictureCache()
    highlight_signaling_handler = HighlightSignalingHandler(
        highlight_repo,
        repos.gfs_connection,
        media_dir=str(config.media_path),
    )
    # Who shared it: a sealed author_profile frame for the public page.
    highlight_signaling_handler.attach_author_profiles(
        user_repo=user_repo,
        picture_repo=profile_picture_repo,
        picture_cache=public_picture_cache,
    )
    # ── Momentum (§Momentum) ───────────────────────────────────────────
    # ``own_instance_id`` is bound after federation identity is loaded
    # in the startup hook (see ``moment_service.attach_instance_id``).
    # ``moment_repo`` is shared with the federation inbound handler so
    # remote-author rows land in the same table.
    # Saving someone's moment (decision 6b) is offered only where its
    # author's delete can reach the copy: a paired v_66+ household
    # (``federation_repo``) or a GFS that keeps delete certificates.
    moment_service = MomentService(
        moment_repo,
        user_repo,
        bus,
        media_dir=pathlib.Path(config.media_path),
        media_refs=repos.media_reference,
        federation_repo=repos.federation,
        gfs_delete_log=gfs_connection_service,
        # v_96: the household's maximum reach (``moments.reach_max``).
        config_repo=repos.instance_config,
    )
    # §CP.R (v_96): a protected account's moments go one hop.
    moment_service.attach_child_protection(child_protection_service)
    # Your own moments stay in your archive (decision 6a); the household's
    # per-person media cap is enforced on the same hourly retention tick.
    moment_archive_service = MomentArchiveService(
        moment_repo,
        repos.instance_config,
        media_dir=pathlib.Path(config.media_path),
        media_refs=repos.media_reference,
    )
    moment_retention_scheduler = MomentRetentionScheduler(
        moment_service, archive=moment_archive_service
    )

    # ── Public Momentum via GFS (§Momentum-public) ─────────────────────
    moment_public_registration_repo = repos.moment_public_registration
    moment_public_follow_repo = repos.moment_public_follow
    # v_62 — public moments are encrypted from the GFS under each author's
    # moment content key: minted + sealed to followers here (author side),
    # taken in from followed authors there (follower side).
    moment_public_key_repo = repos.moment_public_key
    moment_public_key_outbound = MomentPublicKeyOutbound(
        key_repo=moment_public_key_repo,
        registration_repo=moment_public_registration_repo,
        user_repo=user_repo,
        gfs_repo=repos.gfs_connection,
        gfs_service=gfs_connection_service,
    )
    moment_public_key_inbound = MomentPublicKeyInbound(
        key_repo=moment_public_key_repo,
        follow_repo=moment_public_follow_repo,
        user_repo=user_repo,
        gfs_repo=repos.gfs_connection,
    )
    moment_public_service = MomentPublicService(
        moment_public_registration_repo,
        moment_public_follow_repo,
        user_repo,
        repos.gfs_connection,
        profile_picture_repo=profile_picture_repo,
        federation_repo=repos.federation,
    )
    moment_public_outbound = MomentPublicOutbound(
        bus=bus,
        moment_repo=moment_repo,
        registration_repo=moment_public_registration_repo,
        user_repo=user_repo,
        gfs_repo=repos.gfs_connection,
        key_outbound=moment_public_key_outbound,
        gfs_service=gfs_connection_service,
    )
    moment_public_outbound.wire()
    moment_public_inbound = MomentPublicInbound(
        bus=bus,
        moment_repo=moment_repo,
        follow_repo=moment_public_follow_repo,
        key_inbound=moment_public_key_inbound,
    )
    # v_63 — a public moment's file, sealed once and uploaded per GFS
    # (author side); fetched, checked and kept (follower side).
    moment_public_media_outbound = MomentPublicMediaOutbound(
        gfs_repo=repos.gfs_connection,
        gfs_service=gfs_connection_service,
        media_dir=pathlib.Path(config.media_path),
    )
    moment_public_outbound.attach_media(moment_public_media_outbound)
    # per-moment share links on the pinned viewer.
    moment_public_share_service = MomentPublicShareService(
        share_repo=repos.moment_public_share,
        moment_repo=moment_repo,
        user_repo=user_repo,
        registration_repo=moment_public_registration_repo,
        gfs_repo=repos.gfs_connection,
        media_outbound=moment_public_media_outbound,
    )
    moment_public_share_service.attach_viewer(
        base_url=config.highlights_public_viewer_base_url,
        viewer=load_pinned_viewer(),
    )
    moment_public_outbound.attach_shares(moment_public_share_service)
    moment_public_media_inbound = MomentPublicMediaInbound(
        gfs_repo=repos.gfs_connection, media_dir=pathlib.Path(config.media_path)
    )
    moment_public_inbound.attach_media(moment_public_media_inbound)
    # v_68 — a reaction to a public moment that came through a GFS goes back
    # through that GFS, sealed to the author household's key-wrap key.
    moment_reaction_gfs = MomentReactionGfs(
        gfs_repo=repos.gfs_connection,
        follow_repo=moment_public_follow_repo,
        capabilities=gfs_connection_service,
    )
    moment_public_service.attach_key_inbound(moment_public_key_inbound)
    moment_public_service.attach_key_outbound(moment_public_key_outbound)
    # A local author blocking someone marks their moment key for rotation.
    bus.subscribe(UserBlocked, moment_public_key_outbound.on_user_blocked)
    moment_public_service.attach_capabilities(gfs_connection_service)
    # §CP.R: every service that owns a surface a protected account may not
    # use (bazaar, public spaces, public moments / links, API tokens,
    # calendar feeds) checks it through ChildProtectionService.
    # DMs and notifications enforce guardian blocks (§CP.F2) through the
    # same wiring (the inbound + history-sync halves attach at startup);
    # people lists show the other side of one by name only.
    for gated in (
        user_service,
        space_service,
        space_approval_service,
        space_cal_service,
        calendar_service,
        bazaar_service,
        bazaar_thread_service,
        bazaar_faq_service,
        highlight_publication_service,
        highlight_signaling_handler,
        moment_public_service,
        moment_public_outbound,
        moment_public_key_outbound,
        dm_service,
        notification_service,
        person_summary_service,
    ):
        gated.attach_child_protection(child_protection_service)
    # Public space-content relay (Phase 5a2) is constructed in
    # ``_on_startup`` — its producer/consumer both depend on
    # ``space_crypto`` (SpaceContentEncryption), which is only built once
    # the identity seed + KEK are available at startup.
    space_public_outbound: SpacePublicOutbound | None = None
    gfs_member_publish: GfsMemberPublishService | None = None
    gfs_channels: GfsChannelService | None = None
    space_public_inbound: SpacePublicInbound | None = None
    space_authority_rotation: SpaceAuthorityRotationService | None = None
    profile_sync_service = ProfileSyncService(
        bus=bus,
        registration_repo=moment_public_registration_repo,
        public_service=moment_public_service,
    )
    profile_sync_service.wire()

    # ── My Corner aggregator (§23) ─────────────────────────────────────
    corner_service = CornerService(
        notification_repo=notification_repo,
        conversation_repo=conversation_repo,
        calendar_repo=calendar_repo,
        presence_service=presence_service,
        task_repo=task_repo,
        bazaar_repo=bazaar_repo,
        user_repo=user_repo,
        space_repo=space_repo,
        space_post_repo=space_post_repo,
        timetable_service=timetable_service,
        preferences_service=preferences_service,
        space_timetable_service=space_timetable_service,
    )
    # §CP.F2: the dashboard's presence slice follows ``/api/presence``.
    corner_service.attach_child_protection(child_protection_service)

    # ── Typing service (relay typing indicators) ────────────────────────
    typing_service = TypingService(
        conversation_repo=conversation_repo,
        user_repo=user_repo,
        ws_manager=ws_manager,
        space_repo=space_repo,
        visibility_repo=repos.peer_user_visibility,
    )
    # §CP.F2: no typing indicator across a guardian block.
    typing_service.attach_child_protection(child_protection_service)
    typing_service.attach_system_chats(system_chat_policy)

    # ── Platform adapter (HA vs standalone) ──────────────────────────────
    platform_adapter = build_platform_adapter(
        config.mode, db, config, instance_config=repos.instance_config
    )
    # Platform zones (Home Assistant's ``zone.*``) → household zones. With
    # no ``adapter.zones`` the sync never starts and reports unavailable.
    household_zone_sync = HouseholdZoneSync(
        household_zone_service, repos.instance_config, platform_adapter.zones
    )

    # ── Household dashboard (wall tablet, own port) ──────────────────────
    dashboard = _build_household_dashboard(
        config,
        repos,
        platform_adapter,
        preferences_service,
        i18n,
        user_service=user_service,
        presence_service=presence_service,
        household_zone_service=household_zone_service,
        calendar_service=calendar_service,
        task_service=task_service,
        shopping_service=shopping_service,
        timetable_service=timetable_service,
        sticky_service=sticky_service,
        theme_service=theme_service,
        household_chat_service=household_chat_service,
        child_protection_service=child_protection_service,
        dm_service=dm_service,
        map_tile_service=map_tile_service,
    )

    # Voice-note transcription depends on ``adapter.stt``; fail-silent
    # when the platform doesn't expose one (standalone v1, HA without
    # ``stt_entity_id``). Wired into DmService via the late-binder
    # because the service itself was constructed long before
    # ``platform_adapter`` exists.
    audio_transcription_service = AudioTranscriptionService(platform_adapter)
    dm_service.attach_audio_transcription(audio_transcription_service)

    # Fan notifications through the adapter's push channel too (§25.3) —
    # HA mode calls ``notify.mobile_app_<user>``, standalone POSTs to
    # ``platform_users.notify_endpoint``.
    notification_service.attach_platform_adapter(platform_adapter)
    push_withdraw_service.attach_platform_adapter(platform_adapter)

    # HA event bridge — only when running on HA. Lets users automate on
    # socialhome.* events from the HA side.
    # Calendar import — ICS-file path is always available; the AI paths
    # (photo / prompt) surface a 503 at request time when the adapter
    # lacks generate_ai_data.
    calendar_import_service = CalendarImportService(platform_adapter)

    # STT — adapter-agnostic wrapper; the route checks supports_stt and
    # closes with an error frame when the adapter has no STT backing
    # (standalone mode today).
    stt_service = SttService(platform_adapter)

    # First-boot wizard — gates `/api/setup/*` and feeds
    # `setup_required` into `/api/instance/config` so the SPA can
    # redirect to `/setup` until the operator completes the flow.
    setup_service = SetupService(repos.instance_config)

    # ── Auth middleware ───────────────────────────────────────────────────
    # Order matters: signed-URL checks first so browser-loaded media (img,
    # video, download links) authenticate via ``?exp=&sig=`` without ever
    # surfacing the bearer token. Bearer + HA ingress remain as fallbacks
    # for fetch()-driven traffic.
    #
    # ``HaIngressStrategy`` only makes sense when the platform adapter
    # actually advertises :data:`Capability.INGRESS` (i.e. ``haos`` mode
    # behind the HA Supervisor ingress proxy). Wiring it on standalone or
    # the basic ``ha`` adapter would noisily log the
    # "token validation is disabled" warning on every cold start AND
    # leave a tiny attack surface — a request smuggling
    # ``X-Remote-User-Name`` past a non-ingress reverse proxy could bypass
    # bearer auth. Gate on the capability and the strategy disappears
    # entirely outside HAOS.
    bearer_strategy = BearerTokenStrategy(user_repo, active_requests)
    signed_media_strategy = SignedMediaStrategy()
    strategies: list = [signed_media_strategy]
    if Capability.INGRESS in platform_adapter.capabilities:
        # ``haos`` mode runs behind the HA Supervisor ingress proxy.
        # Supervisor authenticates the user upstream and stamps
        # ``X-Remote-User-Name`` on the proxied request; we trust that
        # header the same way every other HA add-on does (node-red,
        # vscode, file-editor, ESPHome…). Capability gating keeps the
        # strategy off in ``standalone`` / ``ha`` modes where there is
        # no Supervisor in front of us.
        strategies.append(HaIngressStrategy(user_repo, active_requests))
    strategies.append(bearer_strategy)
    chained_strategy = ChainedStrategy(*strategies)
    auth_middleware = require_auth(chained_strategy)

    # ── Rate-limit + hardening middleware (§25.7) ────────────────────────
    limiter = RateLimiter()
    (
        body_size_middleware,
        cors_middleware,
        rate_middleware,
        space_seat_gate_middleware,
    ) = _build_middleware(config, limiter, capabilities=platform_adapter.capabilities)

    # ── Application ───────────────────────────────────────────────────────
    # Order matters: hardening runs first (cheap rejects), then auth,
    # then per-route rate limiting.
    #
    # Every body read, whole or streamed, is capped at the server's
    # ``max_body_size``, pinned at the JSON cap; routes that take larger
    # bodies raise it on their own request through the capped readers in
    # ``hardening`` instead of widening this for every route.
    app = web.Application(
        config=household_server_config(
            host=config.listen_host,
            port=config.listen_port,
            max_body_size=DEFAULT_JSON_MAX_BYTES,
            error_headers=SECURITY_HEADERS,
        ),
        middlewares=[
            body_size_middleware,
            cors_middleware,
            auth_middleware,
            rate_middleware,
            # After auth + rate limiting: no seat in the path space → the
            # read gate's 403, so no space route is an existence oracle.
            space_seat_gate_middleware,
        ],
    )
    # Security headers go on at prepare time, so streamed responses
    # (``/api/media/*``) and early rejects carry them too.
    install_security_headers(app)

    # ── Federation infrastructure (KEK + federation + outbox processor) ──
    # The KEK protects the Ed25519 identity seed at rest; the seed is needed
    # by FederationService for envelope signing. Both are loaded in
    # _on_startup once the DB is open.
    key_manager: KeyManager | None = None
    federation_service: FederationService | None = None
    outbox_processor: OutboxProcessor | None = None
    stale_call_scheduler: StaleCallCleanupScheduler | None = None
    gfs_ws_supervisor: GfsWebSocketSupervisor | None = None
    gfs_capability_warmup: GfsCapabilityWarmup | None = None
    startup_announcer: StartupAnnouncer | None = None
    gfs_info_refresh: GfsInfoRefreshScheduler | None = None
    gfs_reconcile_retry: GfsReconcileRetry | None = None
    routed_handler: SpaceRoutedHandler | None = None
    replay_cache_scheduler: ReplayCachePruneScheduler | None = None
    gfs_cleanup_scheduler: GfsCleanupScheduler | None = None
    owed_rotation_scheduler: OwedRotationScheduler | None = None
    gfs_route_discovery_scheduler: GfsRouteDiscoveryScheduler | None = None
    moderation_expiry_scheduler: ModerationExpiryScheduler | None = None
    join_request_expiry_scheduler: JoinRequestExpiryScheduler | None = None
    app_pending_session_scheduler: AppPendingSessionPruneScheduler | None = None
    audio_transcript_scheduler: AudioTranscriptScheduler | None = None
    dm_relay_seen_scheduler: DmRelaySeenPruneScheduler | None = None
    password_reset_cleanup_scheduler: PasswordResetCleanupScheduler | None = None
    auth_audit_cleanup_scheduler: AuthAuditCleanupScheduler | None = None
    notification_cleanup_scheduler: NotificationCleanupScheduler | None = None
    user_status_expiry_scheduler: UserStatusExpiryScheduler | None = None
    pairing_relay_scheduler: PairingRelayRetentionScheduler | None = None
    pairing_session_prune_scheduler: PairingSessionPruneScheduler | None = None
    dm_gc_scheduler: DmGcScheduler | None = None
    media_sweep_scheduler: MediaOrphanSweepScheduler | None = None
    page_lock_scheduler: PageLockExpiryScheduler | None = None
    space_retention_scheduler: SpaceRetentionScheduler | None = None
    post_draft_scheduler: PostDraftCleanupScheduler | None = None
    calendar_reminder_scheduler: CalendarReminderScheduler | None = None
    task_deadline_scheduler: TaskDeadlineScheduler | None = None
    task_recurrence_scheduler: TaskRecurrenceScheduler | None = None
    app_update_scheduler: AppUpdateScheduler | None = None

    # Store services / repos in app using typed AppKeys (no warnings)
    app[K.config_key] = config
    # Expose the same limiter so public endpoints (e.g. the federation
    # inbox) can implement IP-bucket limits without a second instance.
    app[K.rate_limiter_key] = limiter
    # Wrong passwords / reset links only (§25.7): /api/auth/token, reset.
    app[K.login_throttle_key] = LoginThrottle()
    app[K.db_key] = db
    app[K.instance_config_repo_key] = repos.instance_config
    app[K.event_bus_key] = bus
    app[K.ws_manager_key] = ws_manager
    app[K.push_service_key] = push_service
    app[K.push_subscription_repo_key] = push_sub_repo
    app[K.search_service_key] = search_service
    app[K.theme_service_key] = theme_service
    app[K.storage_quota_service_key] = storage_quota
    app[K.backup_service_key] = backup_service
    app[K.recovery_kit_service_key] = recovery_kit_service
    app[K.idempotency_cache_key] = idempotency_cache
    app[K.reconnect_queue_key] = reconnect_queue
    app[K.gfs_connection_service_key] = gfs_connection_service
    app[K.gfs_server_selection_service_key] = gfs_server_selection
    app[K.gfs_connection_repo_key] = repos.gfs_connection
    app[K.public_space_discovery_key] = public_space_discovery
    app[K.map_tile_service_key] = map_tile_service
    app[K.peer_space_directory_repo_key] = repos.peer_space_directory
    app[K.space_listing_counts_service_key] = space_listing_counts
    app[K.gallery_service_key] = gallery_service
    app[K.gallery_trash_purge_scheduler_key] = gallery_trash_purge_scheduler
    app[K.gallery_repo_key] = gallery_repo
    app[K.gallery_on_this_day_service_key] = gallery_on_this_day_service
    app[K.gallery_favourites_service_key] = gallery_favourites_service
    app[K.gallery_share_service_key] = gallery_share_service
    app[K.gallery_search_service_key] = gallery_search_service
    app[K.media_transcode_repo_key] = repos.media_transcode
    app[K.media_transcode_service_key] = media_transcode_service
    app[K.child_protection_service_key] = child_protection_service
    app[K.typing_service_key] = typing_service
    app[K.preferences_service_key] = preferences_service
    app[K.household_chat_service_key] = household_chat_service
    app[K.space_chat_service_key] = space_chat_service
    app[K.link_preview_service_key] = link_preview_service
    app[K.invite_link_service_key] = InviteLinkService(gfs_connection_service)
    app[K.app_service_key] = app_service
    app[K.alias_service_key] = alias_service
    app[K.alias_resolver_key] = alias_resolver
    app[K.person_summary_service_key] = person_summary_service
    app[K.space_author_profile_repo_key] = repos.space_author_profile
    app[K.data_export_service_key] = data_export_service
    app[K.i18n_key] = i18n
    app[K.platform_adapter_key] = platform_adapter
    app[K.dashboard_settings_service_key] = dashboard.settings
    app[K.dashboard_auth_key] = dashboard.auth
    app[K.dashboard_display_service_key] = dashboard.displays
    app[K.dashboard_photo_frame_service_key] = dashboard.photos
    app[K.dashboard_server_key] = dashboard.server
    app[K.dashboard_controller_key] = dashboard.controller
    app[K.calendar_import_service_key] = calendar_import_service
    app[K.stt_service_key] = stt_service
    app[K.setup_service_key] = setup_service
    app[K.user_service_key] = user_service
    app[K.feed_service_key] = feed_service
    app[K.space_service_key] = space_service
    app[K.space_approval_service_key] = space_approval_service
    app[K.notification_service_key] = notification_service
    space_gfs_needed = _build_space_gfs_needed(
        app,
        repos=repos,
        bus=bus,
        notification_service=notification_service,
        gfs_server_selection=gfs_server_selection,
        gfs_connection_service=gfs_connection_service,
    )
    app[K.notification_delivery_key] = notification_delivery
    app[K.notification_settings_service_key] = _build_notification_settings(
        repos, user_service, system_chat_policy
    )
    app[K.dm_service_key] = dm_service
    app[K.report_repo_key] = report_repo
    app[K.report_service_key] = report_service
    app[K.task_service_key] = task_service
    app[K.space_task_service_key] = space_task_service
    app[K.timetable_service_key] = timetable_service
    app[K.space_timetable_service_key] = space_timetable_service
    app[K.space_summary_service_key] = _build_space_summary(repos)
    app[K.calendar_service_key] = calendar_service
    app[K.space_cal_service_key] = space_cal_service
    app[K.shopping_service_key] = shopping_service
    # Bot-bridge stack — HA automations post into spaces/DMs via a thin
    # inbound service; SpaceBotService handles the admin/member CRUD.
    bot_bridge_service = BotBridgeService(
        space_post_repo,
        space_repo,
        conversation_repo,
        bus,
        mention_resolver=SpaceMentionResolver(
            space_repo, user_repo, repos.space_remote_member
        ),
    )
    space_bot_service = SpaceBotService(
        space_bot_repo,
        space_repo,
        user_repo,
        bus,
    )
    app[K.space_bot_repo_key] = space_bot_repo
    app[K.space_bot_service_key] = space_bot_service
    app[K.bot_bridge_service_key] = bot_bridge_service
    app[K.user_repo_key] = user_repo
    app[K.password_reset_repo_key] = repos.password_reset
    app[K.auth_audit_log_repo_key] = repos.auth_audit_log
    app[K.profile_picture_repo_key] = profile_picture_repo
    app[K.space_cover_repo_key] = space_cover_repo
    app[K.space_icon_repo_key] = space_icon_repo
    app[K.post_repo_key] = post_repo
    app[K.space_repo_key] = space_repo
    app[K.space_remote_member_repo_key] = repos.space_remote_member
    app[K.space_remote_location_repo_key] = repos.space_remote_location
    app[K.notification_repo_key] = notification_repo
    app[K.conversation_repo_key] = conversation_repo
    app[K.outbox_repo_key] = outbox_repo
    app[K.federation_repo_key] = federation_repo
    app[K.peer_user_visibility_repo_key] = repos.peer_user_visibility
    app[K.page_repo_key] = page_repo
    app[K.page_conflict_service_key] = page_conflict_service
    app[K.space_page_service_key] = space_page_service
    app[K.presence_service_key] = presence_service
    app[K.online_status_service_key] = online_status_service
    app[K.friends_service_key] = _build_friends(
        repos,
        child_protection=child_protection_service,
        online_status=online_status_service,
        alias_resolver=alias_resolver,
    )
    app[K.space_zone_service_key] = space_zone_service
    app[K.space_zone_repo_key] = repos.space_zone
    app[K.household_zone_service_key] = household_zone_service
    app[K.household_zone_repo_key] = repos.household_zone
    app[K.household_zone_sync_key] = household_zone_sync
    app[K.home_location_service_key] = _build_home_location(
        repos, bus, platform_adapter
    )
    app[K.poll_service_key] = poll_service
    app[K.space_poll_service_key] = space_poll_service
    app[K.bazaar_service_key] = bazaar_service
    app[K.bazaar_thread_service_key] = bazaar_thread_service
    app[K.bazaar_faq_service_key] = bazaar_faq_service
    app[K.corner_service_key] = corner_service
    app[K.sticky_repo_key] = sticky_repo
    app[K.sticky_service_key] = sticky_service
    app[K.bazaar_repo_key] = bazaar_repo
    app[K.shopping_repo_key] = shopping_repo
    app[K.highlight_repo_key] = highlight_repo
    app[K.highlight_service_key] = highlight_service
    # Who may name a stored file in a write (private albums D7, other
    # people's chat attachments, a space's photos): one guard for every
    # local write sink (``services/media_ref_guard.py``).
    media_ref_guard = MediaRefGuard(
        repos.media_reference, media_dir=pathlib.Path(config.media_path)
    )
    # Only a GFS space's writes get copies of files named elsewhere.
    media_ref_guard.attach_spaces(repos.space)
    app[K.media_ref_guard_key] = media_ref_guard
    for guarded in (
        feed_service,
        space_service,
        dm_service,
        task_service,
        calendar_service,
        space_cal_service,
        space_page_service,
        bazaar_service,
        highlight_service,
        moment_service,
    ):
        guarded.attach_media_guard(media_ref_guard)
    app[K.highlight_retention_scheduler_key] = highlight_retention_scheduler
    app[K.highlight_publication_service_key] = highlight_publication_service
    app[K.moment_repo_key] = moment_repo
    app[K.moment_service_key] = moment_service
    app[K.moment_archive_service_key] = moment_archive_service
    app[K.moment_retention_scheduler_key] = moment_retention_scheduler
    app[K.moment_public_registration_repo_key] = moment_public_registration_repo
    app[K.moment_public_follow_repo_key] = moment_public_follow_repo
    app[K.moment_public_service_key] = moment_public_service
    app[K.moment_public_share_service_key] = moment_public_share_service
    app[K.moment_public_outbound_key] = moment_public_outbound
    app[K.moment_public_inbound_key] = moment_public_inbound

    # ── Mount routes ─────────────────────────────────────────────────────
    setup_routes(app)

    # ── Startup / cleanup hooks ───────────────────────────────────────────

    async def _on_startup(app: web.Application) -> None:
        nonlocal key_manager, federation_service, outbox_processor
        log.info("socialhome: starting up (mode=%s)", config.mode)
        await db.startup()
        # v_92 — which rows were stored before this process started, read
        # before ANY inbound path (GFS mailboxes, GFS websockets, RTC) can
        # store something queued while we were down: a helper resume counts
        # only those (handed to the scheduler once it is built). A failed
        # read leaves none, and then no helper is asked.
        boot_row_marks: tuple[int, int] | None = None
        try:
            boot_row_marks = await space_post_repo.row_marks()
        except Exception:
            log.exception(
                "startup: reading the boot row marks failed — no helper resume"
            )
        # Notification fan-out runs here from now on, off the publisher.
        await notification_delivery.start()

        # Shared HTTP client — every HTTP caller in the app (HA adapter,
        # Supervisor client, federation, GFS, standalone push) reuses its
        # connection pool. Closed in _on_cleanup.
        http_session = new_client(timeout=total_timeout(30))
        app[K.http_session_key] = http_session
        gfs_connection_service.attach_session(http_session)
        # Anonymous publishes ride their own cookie-less session, so no
        # cookie from the household's authenticated GFS calls can link an
        # anonymous publish back to it. Closed in _on_cleanup.
        gfs_connection_service.attach_publish_session(
            new_client(timeout=total_timeout(30), cookie_jar=False)
        )
        public_space_discovery.attach_session(http_session)
        map_tile_service.attach_session(http_session)

        # 1. KEK — encrypts identity_private_key at rest.
        key_manager = KeyManager.from_data_dir(config.data_dir)
        app[K.key_manager_key] = key_manager
        # The space repo wraps each space's Ed25519 seed under this KEK; it
        # was built in ``_build_repos`` before the KEK existed, so wire it now.
        space_repo.attach_key_manager(key_manager)
        # The user repo unwraps each user's Ed25519 identity seed under the
        # same KEK (proto-v_25 per-user identity binding) — same late-wiring.
        user_repo.attach_key_manager(key_manager)
        # A retired private channel's signing seed waits wrapped under it
        # until every GFS confirmed the unregister (migration 0147).
        repos.gfs_connection.attach_key_manager(key_manager)
        # The dashboard's tablet-cookie key is stored wrapped under it too.
        dashboard.settings.attach_key_manager(key_manager)
        # Owner 2026-11-28 — the admin's saved storage settings.
        await storage_quota.load()

        # 2. Identity bootstrap — generates row on first start, returns
        #    decrypted seed + public key + derived instance_id. When the
        #    configured sig_suite includes a PQ algorithm the bundle
        #    also carries ML-DSA-65 seed + public key.
        identity = await ensure_instance_identity(
            db,
            key_manager,
            display_name=config.instance_name,
            sig_suite=config.federation_sig_suite,
        )
        # Backfill a KEK-wrapped Ed25519 identity key for every local user
        # lacking one (e.g. rows created before this feature, or by a bare
        # UserService during early boot). Runs right after the instance
        # identity + KEK exist; new users get theirs at provision time.
        await ensure_user_identities(
            db,
            key_manager,
            sig_suite=config.federation_sig_suite,
        )

        identity_seed = identity.identity_seed
        if dashboard.advertiser is not None:
            # The mDNS name + ``id`` TXT key derive from the secret seed (not
            # the public instance id); the listener starts (step 10) after.
            dashboard.advertiser.attach_identity(identity_seed)
        identity_pk = identity.identity_public_key
        real_instance_id = identity.instance_id
        app[K.instance_id_key] = real_instance_id
        app[K.instance_signing_key_key] = identity_seed
        app[K.instance_public_key_key] = identity_pk
        app[K.instance_keywrap_public_key_key] = identity.keywrap_public_key
        app[K.instance_keywrap_sig_key] = identity.keywrap_sig
        # Stamp Momentum rows with the local instance_id so the 3-hop
        # relay can guard against echo loops (origin_instance_id check).
        moment_service.attach_instance_id(real_instance_id)

        # Wire the GFS publish context so global-space metadata + an
        # Ed25519 signature ride the publish call (otherwise the GFS
        # only sees ``{space_id}`` and lands a pending row).
        gfs_connection_service.attach_publish_context(
            space_repo=repos.space,
            own_instance_id=real_instance_id,
            own_signing_key=identity_seed,
            theme_repo=repos.theme,
            cover_repo=repos.space_cover,
            icon_repo=repos.space_icon,
        )
        # v_84 — a global space that takes requests lists the keys an "Ask to
        # join" is sealed to: our own published key-wrap key + its binding
        # signature (never a fresh key), signed with the space authority key.
        gfs_connection_service.attach_join_contact_keys(
            identity.keywrap_public_key.hex(), identity.keywrap_sig
        )
        # The owner's GFS list is signed with the household identity key.
        gfs_server_selection.attach_identity(
            own_instance_id=real_instance_id, own_signing_key=identity_seed
        )

        # Short-lived signed URLs for browser-loaded media — see §23.21
        # ``media_signer.py``. The HMAC key is HKDF-derived from the
        # identity seed so it never reuses the federation Ed25519 key
        # material directly. Stashed here (rather than at app-build time)
        # because the seed only becomes available after this bootstrap.
        media_signer = MediaUrlSigner(key=derive_signing_key(identity_seed))
        app[K.media_signer_key] = media_signer
        # WebSocket frames for ``post.created`` / ``comment.added`` etc.
        # need the same signed URL shape as the REST responses, so the
        # SPA can render `<img src={post.media_url}>` straight from the
        # frame without a follow-up REST hydrate.
        realtime_service.attach_media_signer(media_signer)

        # Report service auto-forwards fraud reports to every paired GFS.
        # Identity seed is the Ed25519 signing key used on /gfs/report.
        report_service.attach_gfs(
            gfs_connection_service,
            signing_key=identity_seed,
        )
        # Same identity binding for the public-highlight publish service —
        # needs the signing key for the GFS publish/revoke envelopes
        # plus the shared HTTP client for the round-trip itself.
        highlight_publication_service.attach_session(http_session)
        highlight_publication_service.attach_identity(
            own_instance_id=real_instance_id,
            signing_key=identity_seed,
        )
        # And the matching wiring for the answerer side. The handler
        # will receive ``highlight_signal`` frames once the supervisor
        # gets ``attach_highlight_signal_handler`` — see below where the
        # supervisor is constructed.
        # Author-side answerers need the operator's STUN/TURN so a guest
        # behind NAT can complete the direct DataChannel; without them the
        # peer offers host candidates only and most cross-NAT viewers fall
        # back to the GFS relay. Use the same per-instance HMAC TURN identity
        # the federation transport uses.
        public_ice_servers = _default_ice_servers(config, hmac_user_id=real_instance_id)
        highlight_signaling_handler.attach_session(http_session)
        highlight_signaling_handler.attach_identity(
            own_instance_id=real_instance_id,
            signing_key=identity_seed,
        )
        highlight_signaling_handler.attach_ice_servers(public_ice_servers)
        # Public-Momentum service + outbound subscriber. Same shape as
        # ``highlight_publication_service``: shared session + signing
        # key wired up after federation identity loads.
        moment_public_service.attach_session(http_session)
        moment_public_service.attach_identity(
            own_instance_id=real_instance_id,
            signing_key=identity_seed,
        )
        moment_public_outbound.attach_session(http_session)
        moment_public_outbound.attach_identity(
            own_instance_id=real_instance_id,
            signing_key=identity_seed,
            # v_68: named in every sealed create body, for followers'
            # reactions through a GFS.
            keywrap_public_key=identity.keywrap_public_key,
        )
        moment_reaction_gfs.attach_session(http_session)
        moment_reaction_gfs.attach_identity(
            own_instance_id=real_instance_id, signing_key=identity_seed
        )
        # Failed reaction posts to a GFS are retried for a day (v_68).
        await moment_reaction_gfs.start()
        moment_public_key_outbound.attach_session(http_session)
        moment_public_key_outbound.attach_identity(
            own_instance_id=real_instance_id,
            signing_key=identity_seed,
            key_manager=key_manager,
        )
        moment_public_key_inbound.attach_session(http_session)
        moment_public_key_inbound.attach_identity(
            own_instance_id=real_instance_id,
            signing_key=identity_seed,
            key_manager=key_manager,
            keywrap_private_key=identity.keywrap_private_key,
        )
        # Sealed moment keys go to the GFS in batches (v_62).
        await moment_public_key_outbound.start()
        # Failed delete certificate posts are retried for a day (v_66).
        await moment_public_outbound.start()
        moment_public_media_outbound.attach_session(http_session)
        moment_public_media_outbound.attach_identity(
            own_instance_id=real_instance_id,
            signing_key=identity_seed,
        )
        moment_public_media_inbound.attach_session(http_session)
        moment_public_share_service.attach_identity(key_manager=key_manager)
        await moment_public_media_inbound.start()

        # 3. Replace UserService with one carrying the real public key.
        real_user_service = UserService(
            user_repo,
            bus,
            own_instance_public_key=identity_pk,
            profile_picture_repo=profile_picture_repo,
            key_manager=key_manager,
            active_requests=active_requests,
        )
        real_user_service.attach_child_protection(child_protection_service)
        app[K.user_service_key] = real_user_service

        # 4. Replace SpaceService with one carrying the real instance_id.
        real_space_service = SpaceService(
            space_repo,
            space_post_repo,
            user_repo,
            bus,
            own_instance_id=real_instance_id,
            media_dir=pathlib.Path(config.media_path),
            media_refs=repos.media_reference,
        )
        # §CP.F1 age gate on add_member + §CP.R public-tier gate.
        real_space_service.attach_child_protection(child_protection_service)
        # §CP — a guardian's removal of their minor is the minor's leave.
        child_protection_service.attach_space_service(real_space_service)
        real_space_service.attach_local_area_budget(local_area_budget)
        # A follow of a space we hold no row for finds its host in a paired
        # household's directory or the cached GFS listing (v_96).
        real_space_service.attach_public_space_directory(
            repos.public_space, peer_directory=repos.peer_space_directory
        )
        # A new local user becomes a member of every household space we host.
        # Only this service knows our real instance id — the placeholder
        # built at wiring time is never subscribed.
        real_space_service.wire_household_seating()
        real_space_service.attach_profile_picture_repo(profile_picture_repo)
        real_space_service.attach_cover_repo(space_cover_repo)
        real_space_service.attach_icon_repo(space_icon_repo)
        real_space_service.attach_gallery_repo(gallery_repo)
        real_space_service.attach_link_previews(link_preview_service)
        real_space_service.attach_media_guard(app[K.media_ref_guard_key])
        real_space_service.attach_bazaar_repo(bazaar_repo)
        real_space_service.attach_gfs_connection_service(gfs_connection_service)
        real_space_service.attach_gfs_server_selection(gfs_server_selection)
        # Invite codes carry this household's published key-wrap triple
        # (the §D2b bootstrap block) so a stranger can seal a redeem to
        # us. Same key /gfs/info serves — never a fresh one.
        real_space_service.attach_invite_identity(
            keywrap_public_key=identity.keywrap_public_key,
            keywrap_sig=identity.keywrap_sig,
        )
        # ``attach_federation`` is deferred until just after
        # ``_wire_federation_stack`` returns the live ``federation_service``
        # (see below). Calling it here would bind ``_federation`` to the
        # ``None`` placeholder declared at the top of ``create_app``,
        # which makes ``invite_remote_user`` (§D1b cross-household
        # invites) raise ``RuntimeError: federation not attached`` with
        # a 500.
        app[K.space_service_key] = real_space_service
        # A shared copy posts into a space through the real service.
        gallery_share_service.attach_space_service(real_space_service)

        # 5a. SpaceContentEncryption — per-space epoch keys, KEK-protected.
        # Wires the bus so ``import_key`` publishes
        # :class:`SpaceContentKeyImported` for the
        # :class:`PendingDecryptsCache` to drain stashed sync chunks (#122).
        space_crypto = SpaceContentEncryption(
            space_key_repo,
            key_manager,
            bus=bus,
            # Phase 4b — stamp every locally-minted epoch with this household's
            # id so concurrent delegated-admin rotations converge deterministically.
            own_instance_id=identity.instance_id,
        )
        app[K.space_crypto_service_key] = space_crypto
        pending_decrypts_cache = PendingDecryptsCache(bus=bus)
        app[K.pending_decrypts_cache_key] = pending_decrypts_cache
        # #117 — wire content-key export/import into the §D1b paths
        # so new remote members can actually decrypt the events they
        # receive. Without this, the joiner's local space_keys is
        # empty and every SPACE_POST_CREATED inbound raises.
        real_space_service.attach_space_crypto_service(space_crypto)
        # v_49 — space writer certificates: issued by seed holders from the
        # roster, held per (space, epoch) on ``space_keys``, carried in the
        # relayed public-post inner. Federation is attached once it exists.
        writer_certs = SpaceWriterCertService(
            space_repo=space_repo,
            remote_member_repo=repos.space_remote_member,
            space_key_repo=space_key_repo,
            own_instance_id=real_instance_id,
            own_identity_pk=identity_pk,
        )
        real_space_service.attach_writer_certs(writer_certs)

        # Public space-content relay (Phase 5a2). Producer fans a
        # PUBLIC/GLOBAL space post out to the GFS as an encrypted,
        # authority-signed envelope (GFS stays content-blind); consumer
        # verifies + decrypts + dedupes the relayed envelope on receive.
        # Built here (not in create_app) because both depend on
        # ``space_crypto``, which only exists once the seed/KEK are wired.
        nonlocal space_public_outbound, space_public_inbound
        nonlocal gfs_member_publish, gfs_channels
        # Member publish (household side): our own items into a space's
        # opaque channel, epoch notices there on rotation.
        gfs_member_publish = GfsMemberPublishService(
            conn_repo=repos.gfs_connection,
            space_repo=space_repo,
            space_crypto=space_crypto,
            writer_certs=writer_certs,
        )
        real_space_service.attach_member_gfs(gfs_member_publish)
        gfs_member_publish.attach_items(
            config=repos.instance_config,
            mentions=SpaceMentionResolver(
                space_repo, user_repo, repos.space_remote_member
            ),
            remote_members=repos.space_remote_member,
        )
        # v_97 — this household signs its space items as itself.
        gfs_member_publish.attach_identity(
            instance_id=real_instance_id,
            identity_seed=identity.identity_seed,
            identity_pk=identity.identity_public_key,
        )
        _member = gfs_member_publish

        async def _announce_after_repin(space_id: str, gfs_id: str) -> object:
            return await _member.announce_epoch(space_id, only=gfs_id)

        gfs_connection_service.attach_on_repinned(_announce_after_repin)
        # v_51 — opaque connection-server channels for PRIVATE spaces with
        # link-joined members: created by the owner, grants ride the writer
        # cert channels, members subscribe and publish through them.
        gfs_channels = GfsChannelService(
            gfs=gfs_connection_service,
            conn_repo=repos.gfs_connection,
            space_repo=space_repo,
            space_key_repo=space_key_repo,
            remote_member_repo=repos.space_remote_member,
            federation_repo=repos.federation,
            space_crypto=space_crypto,
            writer_certs=writer_certs,
            own_instance_id=real_instance_id,
            own_identity_seed=identity_seed,
            key_manager=key_manager,
        )
        gfs_member_publish.attach_channels(gfs_channels)
        # v_97 — a GFS space's content waits in a durable queue until every
        # planned GFS took it (owner 2026-11-27: retry, never a fallback).
        space_item_outbox = SpaceItemOutbox(repos.space_item_outbox)
        space_item_outbox.attach(
            sender=gfs_channels.deliver_item, planner=gfs_channels.planned_gfs_ids
        )
        # F6 — a space's held items go the moment its hold on a GFS ends
        # (its epoch notice landed), not at their backoff.
        gfs_channels.attach_item_outbox(space_item_outbox)

        async def _tell_unsent(space_id: str, author_user_id: str) -> None:
            # An item naming nobody is the household admins' to see.
            users = (
                [author_user_id]
                if author_user_id
                else [u.user_id for u in await user_repo.list_active() if u.is_admin]
            )
            for user_id in users:
                await ws_manager.broadcast_to_user(
                    user_id, {"type": "space.unsent", "space_id": space_id}
                )

        space_item_outbox.attach_notify(_tell_unsent)
        if (item_status := app.state.get(K.space_sync_status_key)) is not None:
            space_item_outbox.attach_changed(item_status.outbox_changed)
            item_status.attach_items_waiting(space_item_outbox.waiting)
        gfs_member_publish.attach_outbox(space_item_outbox)
        app[K.space_item_outbox_key] = space_item_outbox
        writer_certs.attach_channels(gfs_channels)
        gfs_channels.attach_space_service(real_space_service)
        gfs_channels.wire(bus)
        # A connection adopted its server's new public id: re-register the
        # owner's channels there and re-issue grants naming the new id.
        gfs_connection_service.attach_on_rebound(gfs_channels.on_gfs_rebound)
        # The owner changed a private space's channel servers: register the
        # channel there (only there) and re-grant the members.
        gfs_server_selection.attach_channel_hook(gfs_channels.on_servers_changed)
        # ...or the same in the background (a GFS disconnect re-signed the
        # list), and take the channel down on a GFS being disconnected —
        # from the connection handed in, before its row (and its pending
        # withdrawals, migration 0095) go.
        gfs_server_selection.attach_follow_later(gfs_channels.follow_later)
        gfs_connection_service.attach_on_disconnect(gfs_channels.on_gfs_disconnect)
        # A reconnect read a GFS's capability: settle a provisional upgrade
        # adoption of it (kept, or dropped from the channel list).
        gfs_channels.attach_capability_hook(gfs_server_selection.capability_known)
        space_public_outbound = SpacePublicOutbound(
            bus=bus,
            space_repo=space_repo,
            space_crypto=space_crypto,
            user_repo=user_repo,
        )
        space_public_outbound.attach_identity(own_instance_id=real_instance_id)
        space_public_outbound.attach_writer_certs(writer_certs)
        space_public_outbound.attach_channels(gfs_channels)
        space_public_outbound.attach_posts(space_post_repo)
        space_public_outbound.wire()
        space_public_inbound = SpacePublicInbound(
            bus=bus,
            space_repo=space_repo,
            space_crypto=space_crypto,
            space_post_repo=space_post_repo,
            mention_resolver=SpaceMentionResolver(
                space_repo, user_repo, repos.space_remote_member
            ),
            media_dir=pathlib.Path(config.media_path),
            media_refs=repos.media_reference,
        )
        # The GFS fans a relay out to every subscriber (it can't identify the
        # publisher to exclude it any more) — our own id is what the self-echo
        # guard drops on.
        space_public_inbound.attach_identity(own_instance_id=real_instance_id)
        space_public_inbound.attach_writer_certs(writer_certs)
        # v_60 — a GFS follower keeps the authors' published profiles.
        space_public_inbound.attach_author_profiles(
            app[K.space_author_profile_repo_key]
        )
        gfs_channels.attach_inbound(space_public_inbound)
        # A frame under an epoch we hold no key for yet (a channel item that
        # beat its rekey) is held and replayed once the key lands by
        # federation. Its own small hold: relayed frames can never evict the
        # §25.6 sync chunks parked in the shared cache.
        space_public_inbound.attach_key_wait(
            PendingDecryptsCache(bus=bus, max_entries=RELAY_KEY_WAIT_MAX_FRAMES),
        )

        # 5. Federation stack — FederationService + sync manager + typing/dm/
        #    presence attach + inbound bridge + pairing-relay queue.
        fed = _wire_federation_stack(
            app=app,
            config=config,
            db=db,
            bus=bus,
            http_session=http_session,
            key_manager=key_manager,
            identity=identity,
            federation_repo=federation_repo,
            outbox_repo=outbox_repo,
            conversation_repo=conversation_repo,
            space_post_repo=space_post_repo,
            space_repo=space_repo,
            peer_space_directory_repo=repos.peer_space_directory,
            space_remote_member_repo=repos.space_remote_member,
            space_remote_location_repo=repos.space_remote_location,
            space_cover_repo=space_cover_repo,
            space_icon_repo=space_icon_repo,
            user_repo=user_repo,
            profile_picture_repo=profile_picture_repo,
            page_repo=page_repo,
            page_conflict_service=page_conflict_service,
            sticky_repo=sticky_repo,
            highlight_repo=highlight_repo,
            moment_repo=moment_repo,
            space_task_repo=space_task_repo,
            space_calendar_repo=space_cal_repo,
            calendar_repo=calendar_repo,
            space_poll_repo=repos.space_poll,
            gallery_repo=repos.gallery,
            bazaar_repo=bazaar_repo,
            space_crypto=space_crypto,
            reconnect_queue=reconnect_queue,
            idempotency_cache=idempotency_cache,
            typing_service=typing_service,
            dm_service=dm_service,
            dm_media_sync_service=dm_media_sync_service,
            space_media_sync_service=space_media_sync_service,
            dm_routing_service=dm_routing_service,
            dm_routing_repo=repos.dm_routing,
            dm_media_outbox_repo=repos.dm_media_outbox,
            space_media_outbox_repo=repos.space_media_outbox,
            presence_service=presence_service,
            online_status_service=online_status_service,
            report_service=report_service,
            report_repo=report_repo,
            pairing_relay_repo=repos.pairing_relay,
            space_zone_repo=repos.space_zone,
            space_sync_watermark_repo=repos.space_sync_watermark,
            space_sync_page_repo=repos.space_sync_page,
            presence_repo=repos.presence,
            ws_manager=ws_manager,
            peer_user_visibility_repo=repos.peer_user_visibility,
            media_reference_repo=repos.media_reference,
            space_timetable_repo=repos.space_timetable,
            preferences_repo=repos.preferences,
            local_area_budget=local_area_budget,
        )
        federation_service = fed.federation_service
        sync_manager = fed.sync_manager
        # Counts re-share to the GFS listings and the paired directory.
        space_listing_counts.attach(
            peer_directory=app[K.peer_directory_service_key],
            own_instance_id=identity.instance_id,
        )
        if boot_row_marks is not None:
            app[K.space_sync_scheduler_key].set_row_marks(boot_row_marks)
        # v_67: ``reactions_reach`` on every moment the API returns; seal /
        # open routed reactions with the existing key-wrap key, and return
        # tokens under a key derived from the existing routing secret.
        moment_service.attach_reaction_reach(fed.moment_reaction_router)
        fed.moment_reaction_router.attach_identity(
            keywrap_private_key=identity.keywrap_private_key,
            keywrap_public_key=identity.keywrap_public_key,
            keywrap_sig=identity.keywrap_sig,
            routing_secret=identity.routing_secret,
        )
        # v_68: reactions to GFS moments go through their GFS; a follower's
        # ``moment_reaction`` frame is opened and checked by the router.
        fed.moment_reaction_router.attach_gfs(moment_reaction_gfs)
        moment_public_inbound.attach_reactions(fed.moment_reaction_router)
        # v_69: public moments' totals go through their GFSs too, and the
        # totals a followed author's household sends are kept.
        fed.moment_reaction_counts.attach_gfs(moment_public_outbound)
        moment_public_inbound.attach_counts(fed.moment_reaction_counts)
        await fed.moment_reaction_counts.start()
        # Cross-household private-space invites (§D1b) need a live
        # ``FederationService``. Wire it now that ``_wire_federation_stack``
        # has returned the real one — see the matching deferral note
        # above the ``app[K.space_service_key] = real_space_service``
        # registration.
        real_space_service.attach_federation(
            federation_service=federation_service,
            federation_repo=federation_repo,
            remote_member_repo=repos.space_remote_member,
        )
        writer_certs.attach_federation(federation_service)
        if gfs_channels is not None:
            gfs_channels.attach_federation(federation_service)
            gfs_channels.attach_sync_scheduler(app[K.space_sync_scheduler_key])
        app[K.private_invite_handler_key].attach_writer_certs(writer_certs)
        # A space-session seat is dropped through the same purge as an
        # unpair, so its queued envelopes and mesh hints go with it.
        real_space_service.attach_instance_purger(app[K.peer_unpair_service_key])
        # §4.3 moderation queue for every MODERATED feature, held by every
        # household that reviews (v_43 federated moderation).
        moderation_federation = SpaceModerationFederation(
            federation_service=federation_service,
            space_repo=space_repo,
            remote_member_repo=repos.space_remote_member,
            authorship=fed.space_authorship,
            media_sync=space_media_sync_service,
        )
        moderation_federation.attach_to(federation_service)
        # Received space files take names bound to the household that
        # delivered them; one namer, knowing who "we" are, for every path.
        media_names = SpaceMediaNamer(
            own_instance_id=real_instance_id,
            # A held file with the bytes an item commits keeps its name
            # (the author's own upload, which the host calls by content).
            files=space_media_sync_service.file_hasher,
        )
        moderation_federation.attach_media_names(media_names)
        # v_82: a reviewed page edit keeps the names its page already shows.
        moderation_federation.attach_page_media(space_page_service.held_media)
        fed.space_authorship.attach_media_names(media_names)
        fed.inbound_service.attach_media_names(media_names)
        fed.content_inbound.attach_media_names(media_names)
        app[K.space_sync_receiver_key].attach_media_names(media_names)
        moderation_federation.attach_identity(
            own_instance_pk=identity_pk,
            own_identity_seed=identity_seed,
            user_repo=user_repo,
        )
        space_moderation = _build_space_moderation(
            space_repo=space_repo,
            user_repo=user_repo,
            bus=bus,
            federation_repo=federation_repo,
            own_instance_id=real_instance_id,
            federated=moderation_federation,
            space_service=real_space_service,
            page_service=space_page_service,
            task_service=space_task_service,
            sticky_service=sticky_service,
            calendar_service=space_cal_service,
            space_poll_service=space_poll_service,
            bazaar_service=bazaar_service,
        )
        app[K.space_moderation_service_key] = space_moderation
        # Catch-up for a reviewer household rides the §25.6 BEGIN to the
        # host: it echoes the items it holds by state, the host answers with
        # what it lacks (``moderation_federation.on_sync_begin``). A
        # household that starts reviewing asks at once.
        app[K.space_sync_scheduler_key].attach_moderation_echo(
            moderation_federation.held_echo
        )
        space_moderation.attach_host_sync(
            app[K.space_sync_scheduler_key].sync_with_host
        )
        # Releases of items held here are checked against our own rows, and
        # move the held row to approved (v_43).
        fed.space_authorship.attach_moderation(
            held_rows=space_moderation.held_row,
            on_release=space_moderation.note_release,
        )
        # v_55 — the space chat between member households (writers only).
        _build_space_chat_federation(
            app=app,
            bus=bus,
            federation_service=federation_service,
            authorship=fed.space_authorship,
            space_repo=space_repo,
            remote_member_repo=repos.space_remote_member,
            conversation_repo=conversation_repo,
            user_repo=user_repo,
            chat_service=space_chat_service,
            policy=system_chat_policy,
            child_protection=child_protection_service,
            own_instance_id=real_instance_id,
        )
        # v_74 — "Ask the seller": one household per message, the space's
        # own transport.
        _build_bazaar_threads_federation(
            bus=bus,
            federation_service=federation_service,
            federation_repo=federation_repo,
            threads=bazaar_thread_service,
            bazaar_repo=bazaar_repo,
            space_repo=space_repo,
            remote_member_repo=repos.space_remote_member,
            conversation_repo=conversation_repo,
            user_repo=user_repo,
            child_protection=child_protection_service,
        )
        # v_75 — a listing's questions and answers, from its seller's
        # household only.
        BazaarFaqInboundHandlers(
            bus=bus,
            bazaar_repo=bazaar_repo,
            space_repo=space_repo,
            user_repo=user_repo,
            authorship=fed.space_authorship,
        ).attach_to(federation_service)
        # v_49 — member households check a member-published ``space_item``
        # against their own roster and access levels too.
        if space_public_inbound is not None:
            space_public_inbound.attach_authorship(fed.space_authorship)
            space_public_inbound.attach_pending_parents(fed.pending_parent_buffer)
            # v_97 — event-shaped space items: verified here, then the same
            # gates and handler as the federation event they replace.
            space_public_inbound.attach_item_dispatch(
                SpaceItemDispatch(
                    federation=federation_service,
                    writer_certs=writer_certs,
                    own_instance_id=real_instance_id,
                )
            )
            # v_97 — SPACE_ITEM / SPACE_MENTION_NOTE take the same door.
            space_public_inbound.attach_to(federation_service)
        # v_97 (owner F3) — shared pins are republished every 15 minutes.
        await app[K.space_location_outbound_key].start()
        if gfs_member_publish is not None:
            # v_97 — a mesh space's change goes to v_97 member households as
            # one sealed SPACE_ITEM (the legacy event to older ones).
            federation_service.attach_item_sealer(gfs_member_publish.seal_event_item)
        nonlocal moderation_expiry_scheduler
        moderation_expiry_scheduler = ModerationExpiryScheduler(space_moderation)
        await moderation_expiry_scheduler.start()
        # Join requests nobody answered expire (their ``expires_at``), which
        # frees a slot under the cap of requests from the GFS (v_84).
        nonlocal join_request_expiry_scheduler
        join_request_expiry_scheduler = JoinRequestExpiryScheduler(real_space_service)
        await join_request_expiry_scheduler.start()
        # #114 phase 2 — the SPACE_REMOTE_ADMIN_KICK inbound handler
        # was constructed inside ``_wire_federation_stack`` before
        # ``real_space_service`` existed; wire it now so the host
        # can actually dispatch the validated kick into the service.
        app[K.private_invite_handler_key].attach_space_service(
            real_space_service,
        )
        # v_49 — a member household's SPACE_INSTANCE_LEFT ends its seats here.
        app[K.space_membership_handlers_key].attach_space_service(real_space_service)
        # v_96 — a remote follow (SPACE_JOIN_REQUEST for the subscriber
        # role) is approved by the host on its own.
        app[K.space_invite_handlers_key].attach_follow_approver(
            real_space_service.approve_remote_follow, rate_limiter=limiter
        )
        # v_44 — rotate the space authority key when an admin household is
        # revoked (owner side), and apply the owner's rotation bundle
        # (member side).
        nonlocal space_authority_rotation
        space_authority_rotation = _wire_space_authority_rotation(
            bus=bus,
            space_repo=space_repo,
            remote_member_repo=repos.space_remote_member,
            own_instance_id=real_instance_id,
            federation_service=federation_service,
            federation_repo=federation_repo,
            space_crypto=space_crypto,
            space_service=real_space_service,
            gfs_connection_service=gfs_connection_service,
            writer_certs=writer_certs,
        )
        if gfs_member_publish is not None:
            space_authority_rotation.attach_member_gfs(gfs_member_publish)
        app[K.space_authority_rotation_key] = space_authority_rotation
        # v_46: a member's BEGIN to a space's owner echoes its held
        # authority epochs, so a restored owner learns what it forgot.
        app[K.space_sync_scheduler_key].attach_authority_echo(
            space_authority_rotation.authority_epoch_echo
        )
        # v_32 roster snapshots: the host re-sends its whole roster to a
        # member household that just upgraded…
        bus.subscribe(
            PeerProtoVersionRaised,
            real_space_service.on_peer_proto_version_raised,
        )
        # …and repairs a mirror that missed gossip in reply to the member's
        # sync BEGIN. An older member echoes the roster version it applied
        # (``roster_echo``); ours carries a digest of the mirror.
        app[K.space_sync_scheduler_key].attach_roster_echo(
            real_space_service.roster_echo_for
        )
        # The roster repair: a member's BEGIN carries the digest of its
        # roster mirror; the host answers with a snapshot only on a mismatch.
        app[K.space_sync_scheduler_key].attach_roster_digest(
            real_space_service.roster_digest_for
        )
        # …only for a BEGIN the sync admission let in (S-6: 5/h per
        # household), never for a refused one.
        federation_service.attach_sync_begin_admitted(
            real_space_service.on_sync_begin_roster
        )
        # Multi-admin approval (quorum) — rebuild with the real instance_id
        # (mirrors the real_space_service rebuild) and wire federation + the
        # real space_service it executes approved actions through.
        real_space_approval_service = SpaceApprovalService(
            repos.space_proposal,
            space_repo,
            repos.space_remote_member,
            user_repo,
            bus,
            own_instance_id=real_instance_id,
        )
        real_space_approval_service.attach(
            federation_service=federation_service,
            space_service=real_space_service,
        )
        real_space_approval_service.attach_child_protection(child_protection_service)
        app[K.space_approval_service_key] = real_space_approval_service
        # The private-invite handler dispatches the propose / vote verbs and
        # the SPACE_ADMIN_PROPOSAL_UPDATED mirror into the approval service.
        app[K.private_invite_handler_key].attach_approval_service(
            real_space_approval_service,
        )
        # §D2 PR 2 — federation-mesh routing primitives. The discovery
        # service runs BFS-flooded probes to find a chain of confirmed
        # peers leading to an instance we aren't directly paired with;
        # the routed-envelope handler wraps an inner event for
        # multi-hop forwarding along the discovered chain. Both wire
        # into the federation event registry via attach_to().
        route_discovery = RouteDiscoveryService(
            federation_service=federation_service,
            federation_repo=federation_repo,
            max_hops=config.max_route_hops,
        )
        route_discovery.attach_to(federation_service)
        nonlocal routed_handler
        routed_handler = SpaceRoutedHandler(
            federation_service=federation_service,
            federation_repo=federation_repo,
            event_dispatcher=federation_service._dispatch_event,
            # The discovery service holds the target-side ephemeral
            # privates it minted in response to FIND_ROUTE probes;
            # the routed handler asks it for the matching priv when
            # an inbound SPACE_ROUTED forward leg lands here.
            target_eph_lookup=route_discovery.lookup_target_eph_priv,
        )
        routed_handler.attach_to(federation_service)
        # A media chunk the target nacked (it restarted and cannot open
        # what was sealed to its old key) is not retransmitted by the mesh
        # (the file is on disk; every other large inner is kept and
        # retransmitted): the media outbox queues the file again.
        routed_handler.attach_lost_inner_listener(
            FederationEventType.SPACE_MEDIA_BLOB,
            space_media_sync_service.on_mesh_chunk_lost,
        )
        # Mesh lives on the federation service so every outbound that
        # goes through ``send_with_mesh_fallback`` (private invites,
        # space-content broadcasts, future per-peer fanouts) sees the
        # same direct-then-mesh logic without each service rewiring.
        federation_service.attach_mesh(
            route_service=route_discovery,
            routed_handler=routed_handler,
        )
        # §D2 cross-instance invite-token redeem — wires the
        # ``SPACE_INVITE_TOKEN_REDEEM*`` family into the federation
        # event registry and gives ``space_service`` the driver it
        # delegates to when a local user pastes a peer's token. PR 2
        # injects the mesh-routing pair so REDEEMs against unpaired
        # issuers transparently route through a discovered chain
        # rather than fail-fast with "pair first".
        invite_redeem_coordinator = SpaceInviteTokenRedeemCoordinator(
            bus=bus,
            federation_service=federation_service,
            space_repo=space_repo,
            space_remote_member_repo=repos.space_remote_member,
            user_repo=user_repo,
            federation_repo=federation_repo,
            route_service=route_discovery,
            routed_handler=routed_handler,
            cover_repo=space_cover_repo,
            icon_repo=space_icon_repo,
            space_crypto_service=space_crypto,
            child_protection_service=child_protection_service,
            local_area_budget=local_area_budget,
        )
        invite_redeem_coordinator.attach_to(federation_service)
        invite_redeem_coordinator.attach_writer_certs(writer_certs)
        real_space_service.attach_redeem_coordinator(invite_redeem_coordinator)
        # v_52 — a member household's admin mints invite links on the host.
        invite_forwarder = InviteLinkForwardCoordinator(
            federation_service=federation_service,
        )
        invite_forwarder.attach_space_service(real_space_service)
        invite_forwarder.attach_to(federation_service)
        real_space_service.attach_invite_forwarder(invite_forwarder)
        # Migration 0093: an invitation no longer seats a stub before its
        # accept. Drop the stubs older builds pre-seated for invitations
        # nobody here ever accepted — they would block the real owner's
        # invitation for the same id. Idempotent; fail-soft.
        try:
            await real_space_service.sweep_unjoined_invitation_stubs()
        except Exception:
            log.exception("spaces: unjoined invitation stub sweep failed at startup")
        # §D2b — redeeming an invite link from a household we have never
        # met. The sealed blob goes out through a connection server
        # addressed by instance id only; the key-wrap triple is this
        # household's OWN published static X25519 key + its binding
        # signature (the same material ``/gfs/info`` serves and the
        # subscriber key handoff uses — never a fresh keypair), so the
        # issuer can seal its reply back and both sides derive matching
        # space-session keys. The inbound leg is attached to the GFS
        # socket further down (``attach_envelope_handler``).
        gfs_envelope_sender = GfsEnvelopeSender(
            gfs_service=gfs_connection_service,
            gfs_repo=repos.gfs_connection,
        )
        invite_redeem_coordinator.attach_bootstrap(
            relay_sender=gfs_envelope_sender,
            keywrap_private_key=identity.keywrap_private_key,
            keywrap_public_key=identity.keywrap_public_key,
            keywrap_sig=identity.keywrap_sig,
            key_manager=key_manager,
            rate_limiter=limiter,
        )
        # Inbound leg of the relay: owns the socket's ``envelope`` frames,
        # sends relayed §24.11 envelopes (link-joined or paired peers) to
        # the pipeline and bootstrap bodies to the coordinator above.
        gfs_relay_inbound = _build_gfs_relay_inbound(
            federation_service=federation_service,
            keywrap_private_key=identity.keywrap_private_key,
            invite_coordinator=invite_redeem_coordinator,
            gfs_connection_repo=repos.gfs_connection,
            rate_limiter=limiter,
        )
        # v_84 — "Ask to join" a global space found in a GFS directory from
        # a household its host never paired with: sealed both ways over the
        # same relay, keys from the GFS that listed it.
        gfs_join_requests = _build_gfs_join_requests(
            federation_service=federation_service,
            repos=repos,
            bus=bus,
            relay_sender=gfs_envelope_sender,
            identity=identity,
            rate_limiter=limiter,
        )
        gfs_relay_inbound.attach_join_requests(gfs_join_requests)
        # v_89 — ONE anonymous mailbox per GFS for a household that reaches
        # a space through it (minted at seat time, released when nothing
        # needs it), member cards and the host's member directory (any
        # member reaches a GFS-reached one), and the host as the one
        # SPACE_ROUTED hop for a member with no connection to that GFS.
        space_mailboxes, member_directory = _build_gfs_mailboxes(
            repos=repos,
            key_manager=key_manager,
            gfs_connection_service=gfs_connection_service,
            identity=identity,
            instance_id=real_instance_id,
            gfs_relay_inbound=gfs_relay_inbound,
            gfs_envelope_sender=gfs_envelope_sender,
        )
        invite_redeem_coordinator.attach_mailboxes(space_mailboxes, member_directory)
        real_space_service.attach_space_mailboxes(space_mailboxes)
        # #1449 — spaces our people left before the release existed kept
        # their household rows and the seats those justified. Idempotent;
        # fail-soft. Before any transport starts, so no join races it;
        # mailboxes a purged seat needed go at the mailbox sweep's tick.
        # After a Recovery Kit alone it judges no seat (it would cut the
        # households that kept theirs off).
        try:
            await real_space_service.sweep_unjoined_spaces(
                judge_seats=not await restored_from_kit_alone(repos.instance_config)
            )
        except Exception:
            log.exception("spaces: unjoined space sweep failed at startup")
        member_directory.attach_seat_ender(
            real_space_service.end_space_session_if_unused
        )
        member_directory.attach_to(federation_service)
        member_directory.wire(bus)
        # A pairing that ends leaves the space the two households share as
        # it was before they paired: the household is seated again from
        # its member card.
        app[K.peer_unpair_service_key].attach_after_purge(member_directory.reseat)
        if gfs_channels is not None:
            # A joiner's "seated" card re-sends its private-channel grant:
            # the one sent when its seat went live can beat its seat.
            member_directory.attach_on_seated(gfs_channels.on_member_seated)
        # Repair of a lost directory delta rides the periodic §25.6 sync:
        # the BEGIN echoes the member's ``dir_seq``; a host ahead answers.
        app[K.space_sync_scheduler_key].attach_directory_echo(
            member_directory.directory_seq
        )
        federation_service._event_registry.register(
            FederationEventType.SPACE_SYNC_BEGIN, member_directory.on_sync_begin
        )
        host_hop = HostHop(
            own_instance_id=real_instance_id,
            card_of=member_directory.usable_card_of,
            hosts_of=member_directory.hop_hosts,
            acting_hosts=member_directory.hosts_of,
            serves=member_directory.serves,
            keywrap_private_key=identity.keywrap_private_key,
            keywrap_public_key=identity.keywrap_public_key,
            ask_host=member_directory.ask_host,
        )
        routed_handler.attach_host_hop(host_hop)
        federation_service.attach_member_mesh(
            host_hop=host_hop, mailbox_sender_check=member_directory.sender_allowed
        )
        await space_mailboxes.start()
        app[K.space_mailbox_service_key] = space_mailboxes
        app[K.space_member_directory_key] = member_directory
        app[K.gfs_relay_inbound_key] = gfs_relay_inbound
        real_space_service.attach_gfs_join_requests(gfs_join_requests)
        # An approval whose redeem did not seat its person yet (the host was
        # offline, we restarted): retried now, and on every GFS reconnect.
        gfs_join_requests.resume_soon()
        # v_53 — which connection servers we share with each opted-in
        # paired peer, found by probing through each of our own servers
        # (``docs/protocol/gfs-relay.md``). Started with the other
        # schedulers below; a GFS (re)connect triggers an early round.
        nonlocal gfs_route_discovery_scheduler
        gfs_route_discovery, gfs_route_discovery_scheduler = _build_gfs_route_discovery(
            federation_service=federation_service,
            federation_repo=repos.federation,
            gfs_connection_repo=repos.gfs_connection,
            gfs_connection_service=gfs_connection_service,
        )
        app[K.gfs_route_discovery_key] = gfs_route_discovery
        app[K.gfs_route_discovery_scheduler_key] = gfs_route_discovery_scheduler
        # v_54 — the admin's per-connection switch for pairs made without
        # a GFS reach (``PATCH /api/pairing/connections/{id}`` ``gfs_relay``).
        app[K.peer_gfs_relay_service_key] = _build_peer_gfs_relay(
            federation_repo=repos.federation,
            capabilities_outbound=app[K.capabilities_outbound_key],
            route_discovery=gfs_route_discovery,
            bus=bus,
        )
        # Pairing codes with a GFS reach (``url_gfs`` / ``gfs``): the code
        # names one of our relay-capable connections, the peer-accept /
        # -confirm ride it sealed when a side has no URL, and a confirmed
        # pair is handed to route discovery above.
        federation_service.attach_pairing_gfs_reach(
            _build_pairing_gfs_reach(
                gfs_connection_repo=repos.gfs_connection,
                gfs_connection_service=gfs_connection_service,
                relay_sender=gfs_envelope_sender,
                identity=identity,
                route_discovery=gfs_route_discovery,
            ),
        )
        # #117 followup — federate SPACE_POST_CREATED outbound so
        # remote members on other households actually receive posts
        # in spaces they belong to. The inbound side was already
        # wired in federation_inbound_service; this is the missing
        # producer.
        space_post_outbound = SpacePostOutbound(
            bus=bus,
            federation_service=federation_service,
            space_repo=space_repo,
            user_repo=user_repo,
            media_sync=space_media_sync_service,
            federation_repo=repos.federation,
        )
        space_post_outbound.attach_identity(
            own_instance_id=real_instance_id,
            own_instance_public_key=identity_pk,
            own_identity_seed=identity_seed,
        )
        space_post_outbound.attach_writer_certs(writer_certs)
        # v_85 — every space item with files carries their SHA-256 (one
        # hasher for the household, shared with the SPACE_MEDIA_BLOB sender).
        file_hasher = space_media_sync_service.file_hasher
        for sender in (
            space_post_outbound,
            space_cal_service,
            fed.gallery_federation_outbound,
            moderation_federation,
        ):
            sender.attach_file_hasher(file_hasher)
        # §25.6: the host's (or a delegated admin's) catch-up vouches for
        # the hashes of the files it streams.
        app[K.space_sync_service_key].attach_file_hasher(file_hasher)
        if gfs_member_publish is not None:
            sync_status = app.state.get(K.space_sync_status_key)
            space_post_outbound.attach_member_gfs(
                gfs_member_publish,
                # A post a GFS took is no longer "Not sent yet".
                on_published=(
                    sync_status.post_reached_gfs if sync_status is not None else None
                ),
            )
            # v_60 — our authors' public profiles for a space's GFS followers.
            author_profiles: SpaceAuthorProfileOutbound = SpaceAuthorProfileOutbound(
                bus=bus,
                space_repo=space_repo,
                user_repo=user_repo,
                picture_repo=profile_picture_repo,
                federation_repo=repos.federation,
                member_gfs=gfs_member_publish,
                own_instance_id=real_instance_id,
                own_instance_pk=identity_pk,
                own_identity_seed=identity_seed,
                preferences_repo=repos.preferences,
                picture_cache=public_picture_cache,
            )
            author_profiles.attach_child_protection(child_protection_service)
            # The record of what we published (the dedupe, persisted).
            author_profiles.attach_profile_cache(repos.space_author_profile)
            author_profiles.wire()
        # Federate per-edit config changes (rename, emoji, feature
        # toggles, location_mode flips, retention bumps) to remote
        # member stubs in realtime. Before this, SPACE_CONFIG_CHANGED
        # only shipped via the §D1b catch-up reply, so toggling
        # ``location_mode`` on the host left every remote stub with
        # the prior mode — the receiver-side strict ``mode_filter``
        # in the space-map API then dropped pin rows that had
        # otherwise been validated + persisted.
        SpaceConfigOutbound(
            bus=bus,
            federation_service=federation_service,
            space_repo=space_repo,
            cover_repo=space_cover_repo,
            icon_repo=space_icon_repo,
        ).wire()
        # Wire RSVP propagation onto the calendar service. Done after
        # federation_service is built so the service can broadcast on
        # rsvp() / remove_rsvp() (§Phase A).
        space_cal_service.attach_federation(federation_service)
        # An event's cover file follows the event to the other member
        # households over the same media outbox post pictures ride.
        space_cal_service.attach_media_sync(space_media_sync_service)
        # v_80 — space pictures for households that read a space through a
        # GFS (link-joined members, followers): sealed once, uploaded once
        # per GFS, described by ``media_refs`` inside the encrypted item.
        space_media_uploader, space_media_fetcher = _build_space_media_gfs(
            app=app,
            config=config,
            repos=repos,
            space_repo=space_repo,
            space_crypto=space_crypto,
            gfs_connection_service=gfs_connection_service,
            federation_service=federation_service,
            identity_seed=identity_seed,
        )
        # Owner 2026-11-28 — "Storage for synced space files", the
        # household's storage setting (0 = only what it opens).
        # Synced files stay within the storage settings and the quota's
        # free space; the household's own upload evicts them first.
        space_media_fetcher.attach_storage(storage_quota)
        storage_quota.attach_synced_files(
            evict=space_media_fetcher.evict_for_upload,
            changed=space_media_fetcher.settings_changed,
        )
        # Fable I6 — the host archive scan (at start, then every 15 min).
        await space_media_fetcher.start()
        # Owner 2026-11-28 — a file one reader wants (a catch-up, the host
        # archive's scan, a view the cache missed) comes straight from a
        # household that holds it, over a direct link; households met
        # through a GFS may open one when seated together in a space.
        space_media_direct = SpaceMediaDirect(
            federation=federation_service,
            spaces=space_repo,
            seats=repos.space_remote_member,
            media_dir=pathlib.Path(config.media_path),
        )
        space_media_fetcher.attach_direct(space_media_direct)
        # v_97 — a file over 8 MiB comes piece by piece over the same link:
        # the holder finds a piece by the on-demand rules (the responder),
        # charges it to the SPACE_MEDIA_WANTED budget and sends it as
        # SPACE_MEDIA_BLOB chunks, which the reader takes beside the file
        # handler (a piece's chunk names no file, so that one ignores it).
        space_media_direct.attach_finder(app[K.space_media_gfs_responder_key])
        app[K.space_media_wanted_provider_key].attach_pieces(space_media_direct)
        federation_service._event_registry.register(
            FederationEventType.SPACE_MEDIA_BLOB, space_media_direct.on_piece_chunk
        )

        async def _shares_a_seated_space(instance_id: str) -> bool:
            return await shares_a_seated_space(
                space_repo, repos.space_remote_member, instance_id
            )

        federation_service.attach_direct_link_gate(_shares_a_seated_space)
        # Idle direct links with seats close after 10 min (either side).
        seat_link_reaper = SeatLinkReaper(federation_service)
        app[K.seat_link_reaper_key] = seat_link_reaper
        await seat_link_reaper.start()
        if gfs_channels is not None:
            # A private space with an opaque channel uploads under its
            # channel scope (the GFS never learns the space).
            space_media_uploader.attach_channels(gfs_channels)
            space_media_fetcher.attach_channels(gfs_channels)
            # v_83 — a holder answers a channel request only for a seat it
            # holds on the asking GFS.
            app[K.space_media_gfs_responder_key].attach_channels(gfs_channels)
        space_post_outbound.attach_media_gfs(space_media_uploader)
        space_cal_service.attach_media_gfs(space_media_uploader)
        fed.gallery_federation_outbound.attach_media_gfs(space_media_uploader)
        fed.bazaar_outbound.attach_media_gfs(space_media_uploader)
        fed.page_federation_outbound.attach_media_gfs(space_media_uploader)
        # v_97 — a submission's files for a reviewer household that reads a
        # GFS space from the cache only: described, uploaded, kept.
        moderation_federation.attach_media_gfs(space_media_uploader)
        moderation_federation.attach_gfs_media(space_media_fetcher)
        # …and the outbox skips a SPACE_MEDIA_BLOB push to one of them only
        # while its GFS is known to hold the file (every member is pushed
        # the rest, through the relay like any envelope).
        space_media_sync_service.attach_relay_readers(space_media_uploader)
        fed.inbound_service.attach_gfs_media(space_media_fetcher)
        # v_82: a page's files keep the names the host's page shows.
        space_media_fetcher.attach_pages(page_repo)
        fed.content_inbound.attach_gfs_media(space_media_fetcher)

        # v_82: a link-joined proposer's page files ride its GFS media
        # cache, described inside its (envelope-signed) proposal.
        app[K.page_proposal_forwarder_key].attach_media_gfs(space_media_uploader)

        space_page_service.attach_files_reach_host(
            _build_page_files_reach_host(page_conflict_service, space_media_uploader)
        )
        if space_public_inbound is not None:
            space_public_inbound.attach_gfs_media(space_media_fetcher)
        # §25.6: a stream to a link-joined member carries the records'
        # ``media_refs`` (sync line 80); the receiving side keeps them.
        app[K.space_sync_service_key].attach_media_gfs(space_media_uploader)
        # v_97 — a replay to a cache-only household describes its files.
        app[K.space_sync_resume_key].attach_media_gfs(space_media_uploader)
        app[K.space_sync_receiver_key].attach_gfs_media(space_media_fetcher)
        if (item_outbox := app.state.get(K.space_item_outbox_key)) is not None:
            # v_97 — every space file upload waits in the durable item queue
            # (one row per blob or piece per GFS) and goes from there.
            space_media_uploader.attach_outbox(item_outbox)
            item_outbox.attach_media(space_media_uploader.deliver)
        # v_97 — a live item's file described for the GFS cache is pushed
        # only to the households that cannot read it there.
        space_media_sync_service.attach_cache_readers(space_media_uploader.push_targets)
        if gfs_member_publish is not None:
            space_media_uploader.attach_legacy_window(
                gfs_member_publish.in_legacy_window
            )
        # Late-bind realtime into the federation inbound — the
        # DM_MEDIA_BLOB handler uses it to fan ``dm.media_ready``
        # frames to local participants when the full bytes for a
        # cross-household media DM land.
        fed.inbound_service.attach_realtime(realtime_service)
        # §CP.F2: guardian blocks on inbound DMs and DM history sync.
        fed.inbound_service.attach_child_protection(child_protection_service)
        # Last on the post / comment events: the parent's own fan-out and
        # realtime frame go first, then the items it releases replay.
        fed.pending_parent_buffer.attach_bus(bus)
        app[K.dm_history_receiver_key].attach_child_protection(child_protection_service)
        # Personal calendar federation (§23.60). Cross-household invites
        # ride on regular send_event envelopes; attendee → instance
        # routing happens inside the service via the user/federation
        # repos.
        calendar_service.attach_federation(
            federation_service,
            federation_repo=federation_repo,
            user_repo=user_repo,
        )
        await federation_service.warm_replay_cache()

        # Federation transport facade (§24.12.5): WebRTC DataChannel
        # primary, HTTPS HTTPS inbox fallback. The signalling callback is
        # send_event itself — SDP offers/answers/ICE ride on top of the
        # existing signed envelope path.
        async def _signaling_send(
            to_instance_id: str,
            event_type,
            payload,
        ):
            # v_98 — to a member household we hold no row for, as a routed
            # inner over the mesh (``send_link_signal``).
            return await federation_service.send_link_signal(
                to_instance_id, event_type, payload
            )

        # Pass the local ``instance_id`` as the HMAC-TURN user so a
        # coturn-style REST credential (when ``webrtc_turn_secret`` is
        # set) is bound to this instance. Without it the federation
        # transport would silently drop down to static TURN creds —
        # which a security-conscious operator running coturn with
        # ``--use-auth-secret`` would refuse to accept.
        fed_ice_servers = _default_ice_servers(
            config,
            hmac_user_id=real_instance_id,
        )
        warn_if_no_turn(fed_ice_servers)
        warn_if_turn_unusable(fed_ice_servers)
        fed_transport = FederationTransport(
            own_instance_id=real_instance_id,
            https_inbox=HttpsInboxTransport(
                client_factory=federation_service._get_http_client,
            ),
            # Third tier: households seated from an invite link hold no
            # address for each other, so their envelopes are sealed to
            # the peer's key-wrap key and carried by the connection
            # server that introduced them. Same ``RelayEnvelopeSender``
            # the bootstrap redeem uses — one HTTP client, one capability
            # cache, one footprint on that server.
            gfs_relay=GfsRelayTransport(relay_sender=gfs_envelope_sender),
            # The same tier as a last-resort fallback for paired peers we
            # opted into the relay with, over their confirmed routes.
            gfs_routes=_build_gfs_route_resolver(
                federation_repo=repos.federation,
                gfs_connection_repo=repos.gfs_connection,
            ),
            # v_89 — a carded household's GFS mailbox, when our connection
            # to its GFS proved mailboxes.
            mailbox_targets=member_directory.target_for,
            signaling_send=_signaling_send,
            ice_servers=fed_ice_servers,
            inbound_handler=federation_service.handle_inbound_rtc,
            media_inbound_handler=federation_service.handle_inbound_media_frame,
            app_inbound_handler=federation_service._app_inbound_handler,
            bus=bus,
            rtc_enabled=config.federation_webrtc,
        )
        federation_service.attach_transport(fed_transport)
        # Owner 2026-11-28 (decision C): a direct request to a household met
        # through a GFS announces our own web address (https, public only).
        federation_service.attach_web_base(platform_adapter.get_federation_base)
        # Platforms that push an ICE-server list after startup (the HA
        # adapters' ``web_rtc/ice_servers`` pull) release the transport's
        # first-handshake gate themselves when that list lands. Everyone
        # else has to say so up front, or the first outbound send waits
        # out the prime timeout for a list that is never coming.
        if not platform_adapter.provides_ice_servers:
            fed_transport.mark_ice_primed()
        app[K.federation_transport_key] = fed_transport

        # SH's HA platform adapter (HaAdapter / HaosAdapter) pulls HA
        # Core's ``web_rtc/ice_servers`` list over the HA WebSocket on
        # startup and refreshes daily — see
        # :mod:`socialhome.platform.ha.ice_servers_sync`. Until that
        # first fetch lands the federation transport uses the
        # ``_default_ice_servers(config)`` list (Config-level
        # ``webrtc_*`` fields). Standalone mode never pulls; the Config
        # defaults are the steady state there.

        app[K.federation_service_key] = federation_service
        app[K.sync_session_manager_key] = sync_manager
        app[K.dm_routing_service_key] = dm_routing_service

        # PeerHomeSharingService — flips remote_instances.share_home and fires
        # a one-shot LOCAL_HOME_LOCATION_CHANGED to the affected peer so its map
        # updates immediately (null coords on OFF, current coords on ON).
        peer_home_sharing_service = PeerHomeSharingService(
            federation_repo=federation_repo,
            federation_service=federation_service,
        )
        app[K.peer_home_sharing_service_key] = peer_home_sharing_service

        # CallSignalingService — backend relay for WebRTC voice/video.
        call_signaling = CallSignalingService(
            call_repo=repos.call,
            conversation_repo=conversation_repo,
            user_repo=user_repo,
            own_identity_seed=identity_seed,
            federation_service=federation_service,
            ws_manager=ws_manager,
            # Ringing / missed calls → NotificationService (push + row).
            bus=bus,
        )
        federation_service.attach_call_signaling(call_signaling)
        # §CP.F2: guardian blocks hold for calls as for DMs.
        call_signaling.attach_child_protection(child_protection_service)
        app[K.call_signaling_service_key] = call_signaling
        app[K.call_repo_key] = repos.call

        # AppFederationService — bridges inbound APP_SESSION / APP_MESSAGE
        # federation events and binary fed-app-v1 DataChannel frames into
        # WebSocket pushes for local users. Constructed after FederationService
        # and FederationTransport so it can call attach_apps() which registers
        # both the JSON event-registry handlers and the binary-channel path
        # (already threaded into the transport via app_inbound_handler above).
        app_federation_service = AppFederationService(
            app_repo=repos.app,
            user_repo=user_repo,
            ws=ws_manager,
            federation=federation_service,
            federation_repo=federation_repo,
            cp_repo=repos.cp,
            bus=bus,
            # D10: an invite for an app the household doesn't have (or
            # turned off) waits as a Needs-you row, named by the catalog.
            notifications=repos.notification,
            catalog=app[K.app_service_key],
            # The invite sheet's "pick everyone from a space" (group play).
            spaces=repos.space,
            space_remote_members=repos.space_remote_member,
        )
        # …and becomes playable once the app is added or turned on. Those
        # rows are written by notification delivery jobs, so every step
        # that reads them runs in order behind those jobs.
        app_federation_service.attach_delivery_worker(notification_delivery)
        bus.subscribe(AppInstalled, app_federation_service.on_app_usable)
        bus.subscribe(AppEnabledChanged, app_federation_service.on_app_usable)
        federation_service.attach_apps(app_federation_service)
        # D9: an uninstall tells the households people here play it with.
        app_service.attach_sessions(app_federation_service)
        # §CP.F2: guardian blocks hold for app sessions as for calls / DMs.
        app_federation_service.attach_child_protection(child_protection_service)
        app[K.app_federation_service_key] = app_federation_service

        # AppGroupService — group tables (v_76): the hub's roster, the
        # copies other households keep, and each household's own rules for
        # its people. Its ``group_*`` verbs arrive through the app bridge,
        # and its invites count towards the bridge's invite caps.
        app_group_service = AppGroupService(
            group_repo=repos.app_group,
            app_repo=repos.app,
            user_repo=user_repo,
            app_federation=app_federation_service,
            federation=federation_service,
            federation_repo=federation_repo,
            key_manager=key_manager,
            ws=ws_manager,
            bus=bus,
        )
        app_federation_service.attach_groups(app_group_service)
        bus.subscribe(AppUninstalled, app_group_service.on_app_uninstalled)
        bus.subscribe(UserBlocked, app_group_service.on_user_blocked)
        # §CP.F2 / D8: guardian blocks and children's rules hold at tables.
        app_group_service.attach_child_protection(child_protection_service)
        app[K.app_group_service_key] = app_group_service
        # v_77 — games in a space: the cards, the space's transport for a
        # space table's verbs and messages, the games list and its rules.
        space_app_table_service = SpaceTableService(
            groups=app_group_service,
            group_repo=repos.app_group,
            app_repo=repos.app,
            app_federation=app_federation_service,
            space_repo=space_repo,
            remote_member_repo=repos.space_remote_member,
            user_repo=user_repo,
            federation=federation_service,
            authorship=fed.space_authorship,
            ws=ws_manager,
            bus=bus,
        )
        app_group_service.attach_space_tables(space_app_table_service)
        space_app_table_service.attach_to(federation_service)
        space_app_table_service.wire(bus)
        app[K.space_app_table_service_key] = space_app_table_service
        # v_78 — app engines: Social Home features apps call at their
        # tables, behind one registry (the manifest's ``engines`` gate). The
        # first is the gift draw: each household's own steps of the mix,
        # the hub's rounds, the result for Social Home's own sheet.
        app_engine_registry = AppEngineRegistry(app_repo=repos.app)
        app_draw_service = AppDrawService(
            groups=app_group_service,
            group_repo=repos.app_group,
            state_repo=repos.app_engine_state,
            app_federation=app_federation_service,
            user_repo=user_repo,
            federation=federation_service,
            key_manager=key_manager,
            ws=ws_manager,
            household_label=config.instance_name,
            bus=bus,
        )
        app_engine_registry.register(app_draw_service)
        app_group_service.attach_engines(app_engine_registry)
        app[K.app_engine_registry_key] = app_engine_registry

        # Stale-call cleanup scheduler (§26.8).
        nonlocal stale_call_scheduler
        stale_call_scheduler = StaleCallCleanupScheduler(call_signaling)
        await stale_call_scheduler.start()

        # GFS WebSocket supervisor (§24.12) — opens a persistent
        # ``wss://`` connection to every paired GFS so relay events
        # arrive without an HTTPS callback. SH→GFS REST stays unchanged.
        # Inbound relay frames are logged here today; integration into the
        # federation inbound pipeline is a follow-up.
        async def _on_gfs_relay(frame: dict) -> bool:
            return await dispatch_gfs_relay_frame(
                frame,
                gfs_channels=gfs_channels,
                inbound_limiter=federation_service.inbound_limiter,
            )

        # Relay inbound leg — the GFS pushes ``{type:"envelope", sealed}``
        # when another household sealed a blob addressed to this one (an
        # invite redeem from a stranger, the issuer's sealed reply, or a
        # relayed §24.11 envelope from a link-joined or paired peer). The
        # frame carries nothing else: every check reads material from
        # inside the ciphertext. ``gfs_url`` is bound per connection by the
        # supervisor so a reply goes back out the server the request
        # arrived on.
        async def _on_gfs_envelope(frame: dict, *, gfs_url: str = "") -> None:
            await gfs_relay_inbound.handle_frame(frame, gfs_url=gfs_url)

        # Re-fetch the GFS's current server_name on each WS (re)connect and
        # refresh the stored display_name if the operator renamed the
        # server (a rename typically restarts the GFS → forces a reconnect).
        async def _on_gfs_connected(gfs_id: str) -> None:
            # v_53 — a connection came up: re-learn which servers we share
            # with our opted-in peers. First, and non-blocking, so a failing
            # self-heal below never swallows it; coalesced and gap-limited,
            # so a reconnect storm or a flapping socket costs one round.
            if gfs_route_discovery_scheduler is not None:
                gfs_route_discovery_scheduler.trigger()
            # v_84 — a connection came up: retry approvals of "Ask to join"
            # that have not seated their person yet (own task, non-blocking).
            gfs_join_requests.resume_soon()
            # v_97 — content items waiting for this GFS go now.
            if (item_outbox := app.state.get(K.space_item_outbox_key)) is not None:
                try:
                    await item_outbox.expedite(gfs_id)
                except Exception:
                    log.exception("gfs: item queue expedite failed for %s", gfs_id)
            # v_89 — mailbox tickets: a household with none gets a batch now
            # rather than at its first daily slot. Fail-soft.
            try:
                await space_mailboxes.on_connected(gfs_id)
            except Exception:
                log.exception("gfs: mailbox ticket refill failed for %s", gfs_id)
            await gfs_connection_service.refresh_connection_metadata(gfs_id)
            # Proof of possession: once this connection's server has proved
            # it holds the pinned key (the persisted ratchet), the bulk
            # reconcile below — pin heal, epoch notices, the name push —
            # runs only after a fresh
            # proof at this address. (The socket's signed hello is already
            # out; user-driven traffic is not gated.) A retryable answer
            # holds it for a bounded retry instead of dropping it.
            await _gated_gfs_reconcile(gfs_id)

        async def _gfs_reconcile(gfs_id: str) -> None:
            """The bulk reconnect reconcile, run past the possession gate."""
            # Self-heal the space-authority pins on the GFS: every
            # space-authority-signed request the GFS takes for a listed space
            # (the listing's sealed contact, the space media cache) verifies
            # against the key it pinned, so a row that pinned none (published
            # before the pin existed) refuses them until the metadata is
            # published again. Re-publish each space we published to this GFS
            # — idempotent (the pin only moves on an owner-certified rotation,
            # v_44) and fail-soft.
            await gfs_connection_service.heal_space_pins(gfs_id)
            # v_62 — tell this server what we can open, so follows made
            # before the upgrade get encrypted public moments (fail-soft,
            # once per process per server).
            await moment_public_service.declare_suites(gfs_id)
            # And withdraw what must no longer be listed there: a space that
            # left the global tier or was dissolved while this GFS was down.
            try:
                await gfs_server_selection.retry_withdrawals(gfs_id)
            except Exception:
                log.exception("gfs: withdrawal retry failed for %s", gfs_id)
            # Re-announce the current epoch of every space we OWN (the
            # owner's notice also confirms what a delegated admin rotated
            # meanwhile; a delegated admin sends nothing here). Fail-soft.
            if gfs_member_publish is not None:
                try:
                    await gfs_member_publish.announce_held_epochs(gfs_id)
                except Exception:
                    log.exception(
                        "gfs: member publish reconnect hook failed for %s", gfs_id
                    )
            # Self-heal the household name on the GFS: a rename is pushed only
            # best-effort on edit (and never re-pushed), so a GFS that was down
            # at rename time — or that re-created our client row — keeps showing
            # the stale name forever. Re-push the *current* federated
            # display_name (instance_identity self-row, the same source the
            # pairing QR + peers use) on every (re)connect. Fail-soft: a push
            # failure must never break the metadata refresh.
            try:
                local_identity = await federation_repo.get_local_identity()
                current_name = (local_identity or {}).get("display_name")
                if current_name:
                    await gfs_connection_service.push_display_name(gfs_id, current_name)
            except Exception:
                log.warning(
                    "GFS %s: re-pushing household display_name on reconnect failed",
                    gfs_id,
                    exc_info=True,
                )

        async def _gated_gfs_reconcile(gfs_id: str) -> str:
            """Gate + reconcile; a ``retry`` answer is handed to the bounded
            retry (15 s, 1 min, 5 min, then the hourly pass). Returns the
            retry vocabulary: ``done`` / ``retry`` / ``skip``."""
            result = await gfs_connection_service.possession_gate(gfs_id)
            if result == "pass":
                reconcile_retry.cancel(gfs_id)
                await _gfs_reconcile(gfs_id)
                return "done"
            if result == "retry":
                reconcile_retry.schedule(gfs_id)
                return "retry"
            reconcile_retry.cancel(gfs_id)
            return "skip"

        async def _retry_gfs_reconcile(gfs_id: str) -> str:
            """One retry attempt (the retry loop owns the pending state)."""
            result = await gfs_connection_service.possession_gate(gfs_id)
            if result == "pass":
                await _gfs_reconcile(gfs_id)
                return "done"
            return "retry" if result == "retry" else "skip"

        reconcile_retry = GfsReconcileRetry(_retry_gfs_reconcile)
        nonlocal gfs_reconcile_retry
        gfs_reconcile_retry = reconcile_retry

        # Post-restore authority rotation BEFORE any transport starts (GFS
        # WebSocket, outbox, reconnect queue): until it runs, the hosted
        # space rows are the restored ones, and nothing arriving from a peer
        # may act on them (v_46 — an echo would otherwise rotate off a stale
        # admin list and share it a seed). Inbound HTTP opens only after
        # startup. The rotation service also defers echoes while it is
        # pending, should it fail here.
        recovery_reconnect_service = RecoveryReconnectService(
            repos.instance_config, app[K.url_update_outbound_key], platform_adapter
        )
        app[K.recovery_reconnect_service_key] = recovery_reconnect_service
        if space_authority_rotation is not None:
            space_authority_rotation.attach_restore_gate(
                recovery_reconnect_service.authority_rotation_pending
            )
            await recovery_reconnect_service.maybe_rotate_space_authority(
                space_authority_rotation
            )

        nonlocal gfs_ws_supervisor
        gfs_ws_supervisor = GfsWebSocketSupervisor(
            repo=repos.gfs_connection,
            instance_id=real_instance_id,
            signing_key=identity_seed,
            session_factory=lambda: http_session,
            on_relay=_on_gfs_relay,
            on_highlight_signal=highlight_signaling_handler.handle_signal,
            on_moment_public=moment_public_inbound.handle,
            # v_62 — a follower to seal the author's moment key to.
            on_follow_changed=moment_public_key_outbound.handle,
            on_envelope=_on_gfs_envelope,
            on_connected=_on_gfs_connected,
        )
        # v_83 — a GFS asks this household for a space blob a reader missed.
        if (responder := app.state.get(K.space_media_gfs_responder_key)) is not None:
            gfs_ws_supervisor.attach_space_media_request_handler(responder.handle)
        # v_97 — a GFS space's channel ring: watch while viewed (the host
        # always), cursors per GFS, fetch on open, gaps → §25.6 catch-up.
        if gfs_channels is not None:
            ring_client = ChannelRingClient(
                spaces=repos.space,
                channels=gfs_channels,
                config=repos.instance_config,
                bus=bus,
                own_instance_id=real_instance_id,
            )
            ring_client.attach_sender(gfs_ws_supervisor.send)
            ring_client.attach_sync_scheduler(app[K.space_sync_scheduler_key])
            gfs_ws_supervisor.attach_ring_handler(ring_client.on_frame)
            # A seat's cursor starts at the head its subscribe answer names.
            gfs_channels.attach_seat_listener(ring_client.seated)
            await ring_client.start()
            app[K.channel_ring_client_key] = ring_client
        await gfs_ws_supervisor.start()
        app[K.gfs_ws_supervisor_key] = gfs_ws_supervisor
        # A new active connection's push socket opens at once, not at the
        # next reconcile.
        gfs_connection_service.attach_on_connected(gfs_ws_supervisor.add)
        # A removed connection's push socket closes at once: nothing that
        # server pushes after the household left it is taken in.
        gfs_connection_service.attach_on_removed(
            lambda conn: gfs_ws_supervisor.forget(conn.id)
        )
        # v_89 — and its mailbox-ticket loops stop with it.
        gfs_connection_service.attach_on_removed(space_mailboxes.forget_connection)
        # Warm the RAM-only GFS capability cache now, not only when each
        # socket connects: until then ``GET /api/gfs/connections`` reads
        # ``envelope_relay: false`` and the pairing reach picker / GFS
        # fallback switch stay hidden. Background, one pass, fail-soft.
        nonlocal gfs_capability_warmup
        gfs_capability_warmup = GfsCapabilityWarmup(
            gfs_connection_service.warm_capabilities
        )
        await gfs_capability_warmup.start()
        # Re-read every server's /gfs/info about hourly (jittered), so a
        # household whose socket stays up for days still adopts its
        # server's new public id (only one the server signs it replaces).
        nonlocal gfs_info_refresh

        async def _hourly_gfs_refresh(*, should_stop) -> int:
            refreshed = await gfs_connection_service.refresh_all_metadata(
                should_stop=should_stop
            )
            # A reconcile still held back by a retryable proof answer gets
            # another gate + reconcile each pass until it runs or is refused.
            await reconcile_retry.run_pending()
            # A connection still awaiting its GFS operator's approval past
            # its backoff asks once more each pass (none pending: nothing).
            await gfs_connection_service.check_pending_approvals()
            return refreshed

        gfs_info_refresh = GfsInfoRefreshScheduler(_hourly_gfs_refresh)
        await gfs_info_refresh.start()

        # 6. OutboxProcessor — drains federation_outbox in the background.
        peer_unpair_service = app[K.peer_unpair_service_key]

        outbox_processor = _build_outbox_processor(
            app, outbox_repo, federation_service, federation_repo, peer_unpair_service
        )
        await outbox_processor.start()
        app[K.outbox_processor_key] = outbox_processor

        # Reconnect queue — drains backlog work in priority order.
        await reconnect_queue.start()

        # Replay-cache pruner (§24.11) — keeps federation_replay_cache
        # bounded so a long-running instance doesn't accumulate years of
        # signed-envelope ids on disk.
        nonlocal replay_cache_scheduler
        replay_cache_scheduler = ReplayCachePruneScheduler(
            federation_repo, window=REPLAY_CACHE_WINDOW
        )
        await replay_cache_scheduler.start()
        # What a GFS still owes after a space key rotation is re-sent until
        # it confirms (durable re-pin / channel retire).
        nonlocal gfs_cleanup_scheduler
        gfs_cleanup_scheduler = _build_gfs_cleanup_scheduler(
            gfs_connection_service, gfs_channels
        )
        await gfs_cleanup_scheduler.start()
        # v_96 — a follower's leave owes the space a content-key rotation;
        # the hourly sweep pays each debt once it is a day old (owner or
        # seed-holding acting host only).
        nonlocal owed_rotation_scheduler
        owed_rotation_scheduler = OwedRotationScheduler(app[K.space_service_key])
        await owed_rotation_scheduler.start()
        await push_withdraw_service.start()
        if gfs_route_discovery_scheduler is not None:
            await gfs_route_discovery_scheduler.start()

        # The connection service re-asks pending approvals.
        await gfs_connection_service.start()
        if gfs_member_publish is not None:
            await gfs_member_publish.start()
        if gfs_channels is not None:
            await gfs_channels.start()
        if (item_outbox := app.state.get(K.space_item_outbox_key)) is not None:
            await item_outbox.start()

        # v_48: page drafts waiting for their host — flushed now, then on a
        # tick and whenever a host answers again.
        page_forwarder = app.state.get(K.page_proposal_forwarder_key)
        if page_forwarder is not None:
            await page_forwarder.start()

        # App-pending-session pruner — sweeps TTL-expired inbound app-session
        # invites so the table can't accumulate abandoned invites forever
        # (the per-pair cap bounds a flood; this clears the slow leak).
        nonlocal app_pending_session_scheduler
        app_pending_session_scheduler = AppPendingSessionPruneScheduler(
            repos.app, groups=app[K.app_group_service_key]
        )
        await app_pending_session_scheduler.start()

        # DM-relay-seen pruner (§12.5.3) — same shape as the replay-cache
        # pruner, but for the DM_RELAY dedup ring. Without this the
        # ``dm_relay_seen`` table grows unbounded for the lifetime of
        # the instance.
        nonlocal dm_relay_seen_scheduler
        dm_relay_seen_scheduler = DmRelaySeenPruneScheduler(dm_routing_service)
        await dm_relay_seen_scheduler.start()

        # DM media outbox scheduler (§DM-media) — flushes
        # ``dm_media_outbox`` rows by reading the full bytes off
        # disk + dispatching ``DM_MEDIA_BLOB`` to the target peer.
        # Sleeps between ticks; an immediate first tick happens on
        # ``start()`` so a fresh boot picks up rows queued before
        # the previous run was killed.
        await dm_media_sync_service.start()
        # Same shape for the space-post media outbox scheduler.
        await space_media_sync_service.start()
        # Background video-transcode scheduler — drains
        # ``media_transcode_jobs`` so async uploads resolve their
        # "processing" placeholder. Reclaims orphaned rows on start.
        await media_transcode_service.start()

        # Voice-note receiver-side fallback STT. Runs only when the
        # adapter advertises ``Capability.STT`` — otherwise the
        # scheduler would burn CPU on every tick decoding blobs whose
        # transcription would fail-silent anyway.
        nonlocal audio_transcript_scheduler
        if platform_adapter.supports_stt:
            audio_transcript_scheduler = AudioTranscriptScheduler(
                conversation_repo=conversation_repo,
                user_repo=user_repo,
                transcribe=audio_transcription_service,
                bus=bus,
                media_dir=pathlib.Path(config.media_path),
            )
            # §CP.F2: no transcript across a guardian block.
            audio_transcript_scheduler.attach_child_protection(
                app[K.child_protection_service_key]
            )
            await audio_transcript_scheduler.start()

        # Password-reset cleanup — drops expired admin-issued reset
        # tokens so the table doesn't accumulate one row per reset
        # forever (1h TTL, runs hourly).
        nonlocal password_reset_cleanup_scheduler
        password_reset_cleanup_scheduler = PasswordResetCleanupScheduler(
            repos.password_reset,
        )
        await password_reset_cleanup_scheduler.start()

        # Auth-audit cleanup — drops aged rows so the append-only trail
        # can't be grown without bound by repeated failed logins
        # (90-day retention, runs hourly).
        nonlocal auth_audit_cleanup_scheduler
        auth_audit_cleanup_scheduler = AuthAuditCleanupScheduler(
            repos.auth_audit_log,
        )
        await auth_audit_cleanup_scheduler.start()

        # Notification cleanup — drops in-app notification rows older than
        # the 90-day retention window so inactive users' rows don't pile up
        # forever (per-user cap only prunes on fresh inserts; runs hourly).
        nonlocal notification_cleanup_scheduler
        notification_cleanup_scheduler = NotificationCleanupScheduler(
            repos.notification,
        )
        await notification_cleanup_scheduler.start()

        # User-status expiry — clears a status once its "clear after"
        # deadline passes, so tabs + paired households drop it (runs
        # every minute). Uses the UserService carrying the real key.
        nonlocal user_status_expiry_scheduler
        user_status_expiry_scheduler = UserStatusExpiryScheduler(
            app[K.user_service_key],
        )
        await user_status_expiry_scheduler.start()

        # Online-status idle scanner — promotes online → idle after 5
        # minutes of WS-frame silence and back to online on activity.
        await online_status_service.start()

        # Pairing-relay retention (§11.9) — drops approved/declined
        # rows after a week and pending rows after a month so the
        # admin queue table stays bounded.
        nonlocal pairing_relay_scheduler
        pairing_relay_scheduler = PairingRelayRetentionScheduler(
            repos.pairing_relay,
        )
        await pairing_relay_scheduler.start()

        # Pairing-session retention (§11) — drops ``pending_pairings``
        # rows past their ``expires_at`` and the orphan PENDING
        # ``remote_instances`` they pointed at, so the SPA's pending
        # handshake list doesn't grow forever when a peer never
        # completes the SAS step.
        nonlocal pairing_session_prune_scheduler
        pairing_session_prune_scheduler = PairingSessionPruneScheduler(
            federation_repo,
        )
        await pairing_session_prune_scheduler.start()

        # DM GC (§23.47c) — hard-deletes conversations whose every
        # local member has soft-left and which have no remote members.
        nonlocal dm_gc_scheduler
        dm_gc_scheduler = DmGcScheduler(
            conversation_repo,
            media_dir=pathlib.Path(config.media_path),
        )
        await dm_gc_scheduler.start()

        # Media orphan sweep — backstop that removes media-dir files no DB
        # row references (e.g. media whose post was deleted remotely). 24 h
        # grace + skip-patterns guard in-flight transfers + DM intermediates.
        nonlocal media_sweep_scheduler
        media_sweep_scheduler = MediaOrphanSweepScheduler(
            MediaOrphanSweepService(
                media_dir=pathlib.Path(config.media_path),
                reference_repo=repos.media_reference,
                media_transcode_repo=repos.media_transcode,
            ),
        )
        await media_sweep_scheduler.start()

        # Bazaar auction expiry — closes due auctions on a 60-s cadence.
        await bazaar_expiry_scheduler.start()
        await poll_deadline_scheduler.start()

        # Highlights retention — drops expired + over-max highlights per author.
        await highlight_retention_scheduler.start()

        # Momentum retention — drops moments past their expires_at.
        await moment_retention_scheduler.start()

        # Gallery trash — purges household photos deleted 30+ days ago.
        await gallery_trash_purge_scheduler.start()
        await gallery_upload_batcher.start()

        # Page-lock + retention + draft cleanup schedulers.
        nonlocal page_lock_scheduler, space_retention_scheduler
        nonlocal post_draft_scheduler, calendar_reminder_scheduler
        nonlocal task_deadline_scheduler, task_recurrence_scheduler
        page_lock_scheduler = PageLockExpiryScheduler(page_repo)
        await page_lock_scheduler.start()

        space_retention_scheduler = SpaceRetentionScheduler(
            own_instance_id=real_instance_id,
            space_repo=repos.space,
            space_post_repo=space_post_repo,
            media_dir=pathlib.Path(config.media_path),
            media_refs=repos.media_reference,
            # An expired post leaves the Posts album and search too.
            unmirror_post=app[K.gallery_service_key].unmirror_post,
            on_posts_pruned=app[K.search_service_key].remove_space_posts,
            # The space chats too (v_55); a pruned message leaves search.
            conversation_repo=conversation_repo,
            on_chat_pruned=app[K.search_service_key].remove_messages,
        )
        await space_retention_scheduler.start()

        post_draft_scheduler = PostDraftCleanupScheduler(db)
        await post_draft_scheduler.start()

        calendar_reminder_scheduler = CalendarReminderScheduler(
            calendar_repo=calendar_repo,
            user_repo=user_repo,
            notif_service=notification_service,
        )
        await calendar_reminder_scheduler.start()

        # Phase D: per-user space-event reminders.
        await space_calendar_reminder_scheduler.start()

        task_deadline_scheduler = TaskDeadlineScheduler(
            repo=task_repo,
            db=db,
            bus=bus,
            preferences=preferences_service,
        )
        await task_deadline_scheduler.start()

        task_recurrence_scheduler = TaskRecurrenceScheduler(task_service)
        await task_recurrence_scheduler.start()

        # App-update background checker — polls the app catalog once per day
        # so the admin can see available updates without a manual refresh.
        nonlocal app_update_scheduler
        # Game rows name an app in the reader's language from its bundle's
        # own i18n until the catalog answers (installs from before it was
        # kept read it from disk once).
        try:
            await app_service.heal_manifest_names()
        except Exception as exc:
            log.warning("app names: heal failed: %s", exc, exc_info=True)
        app_update_scheduler = AppUpdateScheduler(app_service)
        await app_update_scheduler.start()

        # Public-space discovery poller (no-op when no GFS connections).
        await public_space_discovery.start()

        # §25.6 space-sync scheduler (periodic + event-driven).
        sync_sched = app.state.get(K.space_sync_scheduler_key)
        if sync_sched is not None:
            await sync_sched.start()

        # 7. Platform adapter startup — HA adapter runs bootstrap + wires
        #    HaBridgeService; standalone adapter is a no-op.
        await platform_adapter.on_startup(app)
        # Wire any extra services the adapter provides into the app dict.
        for key, svc in platform_adapter.get_extra_services().items():
            app[key] = svc
        # After the adapter's startup — its zone source reads the client
        # built there. First run right away, then every 5 minutes.
        await household_zone_sync.start()

        # 8. Default-calendar backfill. Runs after the adapter (so the
        #    headless ``provision_admin`` path is included) and after the
        #    HA bootstrap (so synced persons are visible). Idempotent —
        #    a no-op on the steady state, picks up upgraders + any user
        #    whose creation path bypassed the ``UserProvisioned`` event.
        active_users = await user_service.list_active()
        created = await calendar_service.backfill_default_calendars(
            [u.username for u in active_users],
        )
        if created:
            log.info(
                "calendar: seeded %d default calendar(s) for existing users",
                created,
            )

        # 8b. Owner GFS choice: an owned public space hand-published to a GFS
        #     becomes global (public is never on a GFS), an owned global
        #     space without a signed GFS list gets one. Idempotent.
        try:
            await gfs_server_selection.reconcile_on_startup()
        except Exception:
            log.exception("gfs: owner GFS selection reconcile failed at startup")

        # 8c. A space this household stands in for whose GFSs it isn't all
        #     on: its admins get one bell (deduped on the row — a restart
        #     doesn't bell again for the same GFS).
        try:
            await space_gfs_needed.check_all()
        except Exception:
            log.exception("gfs: GFS-needed check failed at startup")

        # 9. Tell paired households we're back — in the background, so the
        #    listen port opens now. Each step awaits one federation send per
        #    confirmed peer (RTC offer + inbox POST, 10 s each); awaited here,
        #    one silent peer held the household off the network for tens of
        #    seconds. Order is kept; each step is fail-soft and anything
        #    undelivered sits in the outbox as before.
        #    a. One-shot post-restore reconnect: on the FIRST boot after a
        #       Recovery Kit restore, URL_UPDATED to every confirmed peer
        #       (guarded to run once; the authority rotation for a restore
        #       already ran above, before any transport started).
        #    b. Our protocol_version to every confirmed peer. Peers that
        #       haven't got it yet default to ``proto_version=1``, so
        #       senders gating on ``peer_supports(...)`` stay safe meanwhile.
        #    c. After an upgrade (OURS increased since last boot), ask peers
        #       to re-advertise theirs — capabilities only, no content
        #       replay; one-shot per upgrade (persisted last-OURS).
        #    d. §CP.F3: every protected account steps out of what seats a
        #       household it may not exchange with — every gate is attached
        #       above. Leaving a group or hanging up a call is a live send
        #       per household, so it runs here too, last. Idempotent; a
        #       failure is logged and retried at the next start, hide or
        #       unpair. The message gates refuse on their own meanwhile.
        # The outbound this startup wired, taken now — not looked up when the
        # background step gets to it, so the announcement always goes to the
        # same object whatever replaces the app key later.
        cap_outbound = app.state.get(K.capabilities_outbound_key)

        async def _announce_capabilities() -> None:
            if cap_outbound is not None:
                await cap_outbound.publish()

        async def _resync_capabilities() -> None:
            await request_capability_resync(
                federation=federation_service,
                federation_repo=federation_repo,
                identity_repo=federation_repo,
            )

        nonlocal startup_announcer
        startup_announcer = StartupAnnouncer(
            [
                ("post-restore reconnect", recovery_reconnect_service.maybe_reconnect),
                ("capabilities announcement", _announce_capabilities),
                ("capability re-sync", _resync_capabilities),
                (
                    "child protection step-out reconcile",
                    child_protection_service.reconcile_on_startup,
                ),
            ]
        )
        await startup_announcer.start()
        app[K.startup_announcer_key] = startup_announcer

        # 10. Household dashboard listener — last, once everything it reads
        #     is up. A taken port must not stop the main app: the admin UI
        #     shows ``running: false`` and the admin can pick another port.
        await dashboard.controller.start()

    async def _on_shutdown(app: web.Application) -> None:
        """Tell every connected WebSocket client we're going away.

        Runs before ``on_cleanup`` so the handler tasks can exit their
        ``async for msg in ws`` loops and run their ``finally`` blocks
        (which call ``ws_manager.unregister``) while the rest of the
        app is still alive. Without this, Ctrl-C hangs as long as any
        browser tab still has the SPA open.
        """
        log.info("socialhome: shutdown — closing live WebSockets")
        await ws_manager.close_all()

    async def _on_cleanup(app: web.Application) -> None:
        log.info("socialhome: shutting down")
        # Startup announcements still in flight finish (or are cut off)
        # while the federation client and the database are still up.
        if startup_announcer is not None:
            await startup_announcer.stop()
        # Highlight events already decided (frames, audience changes,
        # deletes) are published off the author's lock; send them while
        # the federation client and the database are still up.
        await app[K.highlight_service_key].stop()
        # Fresh-connect roster snapshots still being sent.
        await app[K.users_sync_outbound_key].drain()
        # Upload batches still open become their "new photos" rows first.
        await gallery_upload_batcher.stop()
        # Deliver the notifications still queued while the database, the
        # push session and the platform adapter are up.
        await notification_delivery.stop()
        # Then the dashboard listener (it reads the database).
        await dashboard.controller.stop()
        # Before the adapter closes its HA client.
        await household_zone_sync.stop()
        await platform_adapter.on_cleanup(app)
        if outbox_processor is not None:
            await outbox_processor.stop()
        # The sync status: outcomes still being recorded finish (bounded),
        # its rechecks end — after the outbox (which tells it of rows) and
        # while the database is up.
        if (sync_status := app.state.get(K.space_sync_status_key)) is not None:
            await sync_status.stop()
        if stale_call_scheduler is not None:
            await stale_call_scheduler.stop()
        if gfs_capability_warmup is not None:
            await gfs_capability_warmup.stop()
        if gfs_info_refresh is not None:
            await gfs_info_refresh.stop()
        if gfs_reconcile_retry is not None:
            await gfs_reconcile_retry.stop()
        if (pins := app.state.get(K.space_location_outbound_key)) is not None:
            await pins.stop()
        if gfs_ws_supervisor is not None:
            await gfs_ws_supervisor.stop()
        # After the sockets: no frame moves a cursor after its last flush.
        if (ring_client := app.state.get(K.channel_ring_client_key)) is not None:
            await ring_client.stop()
        # v_89 — the anonymous mailbox claim sockets and ticket loops.
        if (space_mailboxes := app.state.get(K.space_mailbox_service_key)) is not None:
            await space_mailboxes.stop()
        # Relayed frames held over a budget: no more retries once the
        # sockets that deliver them are down (before the database closes).
        if (relay_inbound := app.state.get(K.gfs_relay_inbound_key)) is not None:
            await relay_inbound.stop()
        # Before the HTTP session closes: queued sealed moment keys ride it.
        await moment_public_key_outbound.stop()
        await moment_public_outbound.stop()
        # The totals checkpoint loop (v_69) — before the session closes.
        if (reaction_counts := app.state.get(K.moment_reaction_counts_key)) is not None:
            await reaction_counts.stop()
        # Sends any reaction still waiting for its 3 s debounce (v_67).
        if (reaction_router := app.state.get(K.moment_reaction_router_key)) is not None:
            await reaction_router.stop()
        await moment_reaction_gfs.stop()
        await moment_public_media_inbound.stop()
        # A count re-share waiting for its window rides the publish session.
        await space_listing_counts.stop()
        # Before the publish session closes: a retry rides it.
        await gfs_connection_service.stop()
        if gfs_member_publish is not None:
            await gfs_member_publish.stop()
        # The durable item queue keeps what waits on disk: its loop ends
        # before the publish session closes.
        if (item_outbox := app.state.get(K.space_item_outbox_key)) is not None:
            await item_outbox.stop()
        if gfs_channels is not None:
            await gfs_channels.stop()
        gfs_publish_session = gfs_connection_service.publish_client()
        if gfs_publish_session is not None:
            await gfs_publish_session.close()
        # Wind down any in-flight public-viewer sessions before
        # closing the shared HTTP client below.
        await highlight_signaling_handler.stop()
        if replay_cache_scheduler is not None:
            await replay_cache_scheduler.stop()
        if gfs_cleanup_scheduler is not None:
            await gfs_cleanup_scheduler.stop()
        if owed_rotation_scheduler is not None:
            await owed_rotation_scheduler.stop()
        # Before the shared HTTP session closes: pending withdraws go out.
        await push_withdraw_service.stop()
        if gfs_route_discovery_scheduler is not None:
            await gfs_route_discovery_scheduler.stop()
        page_forwarder = app.state.get(K.page_proposal_forwarder_key)
        if page_forwarder is not None:
            await page_forwarder.stop()
        if moderation_expiry_scheduler is not None:
            await moderation_expiry_scheduler.stop()
        if join_request_expiry_scheduler is not None:
            await join_request_expiry_scheduler.stop()
        if app_pending_session_scheduler is not None:
            await app_pending_session_scheduler.stop()
        space_app_table_service = app.state.get(K.space_app_table_service_key)
        if space_app_table_service is not None:
            await space_app_table_service.stop()
        app_engine_registry = app.state.get(K.app_engine_registry_key)
        if app_engine_registry is not None:
            await app_engine_registry.stop()
        app_group_service = app.state.get(K.app_group_service_key)
        if app_group_service is not None:
            await app_group_service.stop()
        if dm_relay_seen_scheduler is not None:
            await dm_relay_seen_scheduler.stop()
        if audio_transcript_scheduler is not None:
            await audio_transcript_scheduler.stop()
        # DM media outbox scheduler — drain any in-flight blob send
        # so we don't leave a row marked ``in_flight`` past the
        # restart (the next boot would see it stuck and never retry).
        await dm_media_sync_service.stop()
        # v_92 — file requests waiting for their window or a provider end
        # without sending more.
        if (wanted := app.state.get(K.space_media_wanted_key)) is not None:
            await wanted.stop()
        await space_media_sync_service.stop()
        if (fetcher := app.state.get(K.space_media_gfs_fetcher_key)) is not None:
            await fetcher.stop()
        if (reaper := app.state.get(K.seat_link_reaper_key)) is not None:
            await reaper.stop()
        if (responder := app.state.get(K.space_media_gfs_responder_key)) is not None:
            await responder.stop()
        await media_transcode_service.stop()
        if password_reset_cleanup_scheduler is not None:
            await password_reset_cleanup_scheduler.stop()
        if auth_audit_cleanup_scheduler is not None:
            await auth_audit_cleanup_scheduler.stop()
        if notification_cleanup_scheduler is not None:
            await notification_cleanup_scheduler.stop()
        if user_status_expiry_scheduler is not None:
            await user_status_expiry_scheduler.stop()
        await online_status_service.stop()
        if pairing_relay_scheduler is not None:
            await pairing_relay_scheduler.stop()
        if pairing_session_prune_scheduler is not None:
            await pairing_session_prune_scheduler.stop()
        if dm_gc_scheduler is not None:
            await dm_gc_scheduler.stop()
        if media_sweep_scheduler is not None:
            await media_sweep_scheduler.stop()
        if page_lock_scheduler is not None:
            await page_lock_scheduler.stop()
        if space_retention_scheduler is not None:
            await space_retention_scheduler.stop()
        if post_draft_scheduler is not None:
            await post_draft_scheduler.stop()
        if calendar_reminder_scheduler is not None:
            await calendar_reminder_scheduler.stop()
        await space_calendar_reminder_scheduler.stop()
        if task_deadline_scheduler is not None:
            await task_deadline_scheduler.stop()
        if task_recurrence_scheduler is not None:
            await task_recurrence_scheduler.stop()
        if app_update_scheduler is not None:
            await app_update_scheduler.stop()
        sync_sched = app.state.get(K.space_sync_scheduler_key)
        if sync_sched is not None:
            await sync_sched.stop()
        # Background sync-page seals, root checks and member fetches (they
        # read the DB and send over the federation stack): ended while both
        # are up, before the federation service stops. Closed, the service
        # starts nothing more — a stream end or an inbound event after this
        # is a no-op there.
        await app[K.sync_page_service_key].close()
        # v_46 echo-triggered rotations / re-sends: drained (bounded) while
        # the database is still up.
        if space_authority_rotation is not None:
            await space_authority_rotation.stop()
        await bazaar_expiry_scheduler.stop()
        await poll_deadline_scheduler.stop()
        await highlight_retention_scheduler.stop()
        await moment_retention_scheduler.stop()
        await gallery_trash_purge_scheduler.stop()
        # Cancel any deferred mesh retransmit parked in the routed-envelope
        # handler BEFORE the transport below closes — a task waking after
        # that would only fail its send against a torn-down channel.
        # The deferred mesh re-sends of space broadcasts go first: they ride
        # the routed handler, so stopping it underneath them would fail them.
        # Pushes to the households a roster snapshot added: ended while the
        # federation stack and the database are still up.
        if (invites := app.state.get(K.private_invite_handler_key)) is not None:
            await invites.stop()
        fed_svc = app.state.get(K.federation_service_key)
        if fed_svc is not None:
            await fed_svc.stop()
        if routed_handler is not None:
            await routed_handler.stop()
        # Close all RTC DataChannels so the peers see a clean EOF.
        if fed_svc is not None and getattr(fed_svc, "_transport", None) is not None:
            await fed_svc._transport.close_all()
        await reconnect_queue.stop()
        await public_space_discovery.stop()
        await db.shutdown()
        # Close the shared HTTP session last — every other shutdown step
        # above may still want to issue a final HTTP call.
        http_session = app.state.get(K.http_session_key)
        if http_session is not None:
            await http_session.close()

    app.on_startup.append(_on_startup)
    app.on_shutdown.append(_on_shutdown)
    app.on_cleanup.append(_on_cleanup)

    return app


if __name__ == "__main__":
    app = create_app()
    web.run_app(app, config=app.config)
