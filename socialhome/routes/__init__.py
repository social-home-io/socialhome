"""Route handlers — thin handlers that delegate to services.

Each submodule exposes one or more :class:`BaseView` subclasses grouped
by REST resource.  :func:`setup_routes` mounts them all on an
:class:`wirehawk.web.Application`, with what protects them: who may call a
route, and how often.
"""

from __future__ import annotations

import logging

from wirehawk import web

from .. import app_keys as K
from ..route_limits import RouteLimits
from .admin_dashboard import (
    AdminDashboardDisplaysView,
    AdminDashboardDisplayView,
    AdminDashboardHaPanelConnectView,
    AdminDashboardHaPanelsView,
    AdminDashboardPasswordView,
    AdminDashboardPinView,
    AdminDashboardSessionsView,
    AdminDashboardSetupLinkView,
    AdminDashboardView,
)
from .admin_diagnostics import AdminDiagnosticsView
from .admin_federation import (
    AdminFederationCompatView,
    AdminFederationExternalUrlView,
    AdminFederationIceServersView,
    AdminFederationResyncView,
)
from .admin_home_location import AdminHomeLocationView
from .admin_instance import AdminInstanceView
from .admin_instance_bans import (
    InstanceBanCollectionView,
    InstanceBanDetailView,
)
from .aliases import AliasCollectionView, AliasItemView
from .app_bundle import AppBundleView, AppRuntimeView
from .app_engines import AppEngineActionView, AppEngineView
from .app_groups import (
    AppGroupCloseView,
    AppGroupCollectionView,
    AppGroupDeclineView,
    AppGroupDetailView,
    AppGroupJoinView,
    AppGroupLeaveView,
    AppGroupMessagesView,
    AppGroupRemoveView,
    AppGroupStartView,
)
from .apps import (
    AppCatalogView,
    AppCollectionView,
    AppContactsView,
    AppDetailView,
    AppHeldView,
    AppInvitableView,
    AppMessagesView,
    AppPeersView,
    AppRequestsView,
    AppSessionAcceptView,
    AppSessionCancelView,
    AppSessionContinueView,
    AppSessionDeclineView,
    AppSessionsView,
    AppStoreCollectionView,
    AppStoreItemView,
    AppUninstallPreviewView,
    AppUpdatesView,
    AppUpdateView,
)
from .backup import (
    BackupExportView,
    BackupImportView,
    BackupPostView,
    BackupPreView,
)
from .bazaar import (
    BazaarAskView,
    BazaarBidAcceptView,
    BazaarBidCollectionView,
    BazaarBidDetailView,
    BazaarBidRejectView,
    BazaarCollectionView,
    BazaarDetailView,
    BazaarFaqCollectionView,
    BazaarFaqEntryView,
    BazaarOfferAcceptView,
    BazaarOfferCollectionView,
    BazaarOfferDetailView,
    BazaarOfferRejectView,
    BazaarSaveView,
    BazaarThreadCollectionView,
    MySavedBazaarView,
    SpaceBazaarView,
)
from .blocks import BlockCollectionView, BlockDetailView
from .bot_bridge import (
    BotBridgeConversationPostView,
    BotBridgeSpacePostView,
)
from .calendar import (
    CalendarCollectionView,
    CalendarEventApprovalView,
    CalendarEventDeleteView,
    CalendarEventPendingView,
    CalendarEventRemindersView,
    CalendarEventRsvpsView,
    CalendarEventRsvpView,
    CalendarEventsView,
    CalendarImportIcsView,
    CalendarImportImageView,
    CalendarImportPromptView,
    CalendarInviteesView,
    SpaceCalendarEventDetailView,
    SpaceCalendarEventsView,
)
from .calendar_ics import (
    CalendarEventIcsView,
    SpaceCalendarFeedTokenView,
    SpaceCalendarFeedView,
)
from .calls import (
    CallActiveView,
    CallAnswerView,
    CallCollectionView,
    CallDeclineView,
    CallHangupView,
    CallIceView,
    CallJoinView,
    CallQualityView,
    ConversationCallHistoryView,
    IceServersView,
)
from .child_protection import (
    CPAgeGateView,
    CPAuditLogView,
    CPBlockCollectionView,
    CPBlockView,
    CPConversationCollectionView,
    CPDmContactCollectionView,
    CPGuardiansView,
    CPKickView,
    CPMembershipAuditView,
    CPMinorsForGuardianView,
    CPProtectionStatusView,
    CPProtectionView,
    CPSpaceCollectionView,
    MeProtectionView,
)
from .conversations import (
    ConversationCollectionView,
    ConversationDeliveryStatesView,
    ConversationDmView,
    ConversationGapsView,
    ConversationGroupView,
    ConversationItemView,
    ConversationLeaveView,
    ConversationMembersView,
    ConversationMemberView,
    ConversationMessageDeliveryView,
    ConversationMessageItemView,
    ConversationMessageReactionListView,
    ConversationMessageReactionView,
    ConversationMessageView,
    ConversationMuteView,
    ConversationNotifPrefsView,
    ConversationReadView,
    ConversationUnreadView,
)
from .corner import CornerView
from .federation import FederationInboxView
from .feed import (
    FeedCollectionView,
    FeedReadWatermarkView,
    PostCollectionView,
    PostCommentDetailView,
    PostCommentView,
    PostDetailView,
    PostReactionCollectionView,
    PostReactionDetailView,
    PostSaveView,
    SavedPostsView,
)
from .friends import FriendsView, FriendView
from .gallery import (
    AlbumAudienceView,
    AlbumDetailView,
    AlbumItemCollectionView,
    AlbumRestoreView,
    AlbumRetentionView,
    AlbumSeenView,
    DefaultAlbumView,
    GalleryBulkView,
    GalleryDownloadView,
    GalleryFavouritesView,
    GalleryItemDetailView,
    GalleryItemFavouriteView,
    GalleryItemRestoreView,
    GalleryLockedTrashView,
    GalleryOnThisDayView,
    GalleryPersonPhotosView,
    GalleryPersonPhotosZipView,
    GallerySearchView,
    GallerySettingsView,
    GalleryTrashCollectionView,
    GalleryTrashItemView,
    HouseholdAlbumCollectionView,
    SpaceAlbumCollectionView,
)
from .gallery_share import GalleryShareTargetsView, GalleryShareView
from .gfs import (
    GfsAppealView,
    GfsConnectionCollectionView,
    GfsConnectionDetailView,
    GfsDefaultConnectionView,
    GfsPublicationsView,
    GfsSpacePublicationsView,
    GfsSpacePublishView,
    GfsSpaceServersView,
)
from .ha_integration import HaIntegrationFederationBaseView
from .ha_users import HaUserProvisionView, HaUsersCollectionView
from .health import HealthView
from .highlight_publications import (
    HighlightPublishTokenView,
    HighlightPublishView,
)
from .highlights import (
    HighlightAudienceView,
    HighlightDetailView,
    HighlightDmReplyView,
    HighlightFrameDetailView,
    HighlightFrameReactionView,
    HighlightFramesCollectionView,
    HighlightFrameViewView,
    HighlightReportView,
    HighlightsCollectionView,
    HighlightShareView,
)
from .household import (
    HouseholdChatView,
    HouseholdPreferencesView,
    HouseholdSpacesView,
)
from .household_zones import (
    HouseholdZoneDetailView,
    HouseholdZonesCollectionView,
    HouseholdZoneSyncView,
)
from .instance import InstanceConfigView
from .link_preview import LinkPreviewView
from .map_tiles import MapConfigView, MapTileView
from .me_preferences import MePreferencesView
from .me_space_location import MeSpaceLocationSharingView
from .media import MediaServeView, MediaUploadView
from .moments import (
    MomentArchiveCapView,
    MomentArchiveUsageView,
    MomentArchiveView,
    MomentCollectionView,
    MomentDetailView,
    MomentFollowsCollectionView,
    MomentFollowsDetailView,
    MomentHashtagsView,
    MomentLimitsView,
    MomentReachMaxView,
    MomentReactionView,
    MomentReportView,
    MomentSaveView,
    MomentShareLinkView,
)
from .moments_public import (
    GfsUserDirectoryProxyView,
    GfsUserPictureProxyView,
    MomentPublicFollowCollectionView,
    MomentPublicFollowDetailView,
    MomentPublicRegistrationCollectionView,
    MomentPublicRegistrationDetailView,
)
from .notification_settings import (
    MutedPostsView,
    MutedPostView,
    NotificationSettingsView,
)
from .notifications import (
    NotificationCollectionView,
    NotificationNeedsYouView,
    NotificationReadAllView,
    NotificationReadByLinkView,
    NotificationReadByObjectView,
    NotificationReadView,
    NotificationUnreadCountView,
)
from .notify_targets import NotifyTargetsView
from .pages import (
    PageCollectionView,
    PageConflictView,
    PageDeleteApproveView,
    PageDeleteCancelView,
    PageDeleteRequestView,
    PageDetailView,
    PageLockRefreshView,
    PageLockView,
    PageRevertView,
    PageVersionView,
    SpacePageCollectionView,
    SpacePageDetailView,
    SpacePageVersionView,
)
from .pairing import (
    AutoPairInboxApproveView,
    AutoPairInboxCollectionView,
    AutoPairInboxDeclineView,
    AutoPairViaView,
    PairingAcceptView,
    PairingConfirmView,
    PairingConnectionAliasView,
    PairingConnectionCollectionView,
    PairingConnectionDetailView,
    PairingConnectionTransportDetailView,
    PairingConnectionVisibleUsersView,
    PairingInitiateView,
    PairingIntroduceView,
    PairingPendingDetailView,
    PairingRelayApproveView,
    PairingRelayDeclineView,
    PairingRelayRequestCollectionView,
)
from .peer_spaces import PeerSpaceCollectionView
from .polls import (
    PollCloseView,
    PollSummaryView,
    PollVoteView,
    SchedulePollCollectionView,
    SchedulePollFinalizeView,
    SchedulePollRespondView,
    SchedulePollSlotResponseView,
    SchedulePollSummaryView,
)
from .presence import PresenceCollectionView, PresenceLocationView
from .public_spaces import (
    PublicSpaceAskAdminView,
    PublicSpaceBlockInstanceView,
    PublicSpaceCollectionView,
    PublicSpaceHideView,
    PublicSpaceJoinPreflightView,
    PublicSpaceJoinRequestView,
    PublicSpacesRefreshView,
)
from .push import PushSubscribeView, PushSubscriptionListView, PushVapidKeyView
from .recovery import RecoveryKitExportView
from .reports import (
    AdminReportCollectionView,
    AdminReportResolveView,
    ReportCollectionView,
    SpaceReportCollectionView,
    SpaceReportResolveView,
)
from .search import SearchView
from .setup import (
    HaosCompleteSetupView,
    HaOwnerSetupView,
    HaPersonsSetupView,
    RecoverySetupRestoreView,
    StandaloneSetupView,
)
from .shopping import (
    ShoppingClearCompletedView,
    ShoppingCollectionView,
    ShoppingItemCompleteView,
    ShoppingItemDetailView,
    ShoppingItemUncompleteView,
    ShoppingStoreDetailView,
    ShoppingStoresOrderView,
    ShoppingStoresView,
)
from .spa import mount_spa
from .space_bots import (
    SpaceBotCollectionView,
    SpaceBotDetailView,
    SpaceBotTokenView,
)
from .space_games import (
    SpaceGameCloseView,
    SpaceGameJoinView,
    SpaceGamesAllowedView,
    SpaceGamesView,
)
from .space_polls import (
    SpacePollCloseView,
    SpacePollSummaryView,
    SpacePollVoteView,
    SpaceSchedulePollCollectionView,
    SpaceSchedulePollFinalizeView,
    SpaceSchedulePollRespondView,
    SpaceSchedulePollSlotResponseView,
    SpaceSchedulePollSummaryView,
)
from .space_seat_gate import SPACE_SEAT
from .space_zones import SpaceZoneDetailView, SpaceZonesCollectionView
from .spaces import (
    AdminSpaceCollectionView,
    AdminSpaceOwnershipView,
    InviteLinkCodeView,
    LocalInviteCollectionView,
    LocalInviteDecisionView,
    MyJoinRequestsView,
    MySubscriptionsView,
    RemoteInviteCollectionView,
    RemoteInviteDecisionView,
    SpaceArchiveView,
    SpaceAuthorPictureView,
    SpaceAuthorsView,
    SpaceBanListView,
    SpaceBanView,
    SpaceChatUnreadView,
    SpaceChatView,
    SpaceCollectionView,
    SpaceCompatView,
    SpaceCoverView,
    SpaceDetailView,
    SpaceFeedReadView,
    SpaceFeedView,
    SpaceGfsJoinRequestsDeclineView,
    SpaceHouseholdUnbanView,
    SpaceIconView,
    SpaceInviteLinkView,
    SpaceInviteTokenItemView,
    SpaceInviteTokenView,
    SpaceJoinRequestCollectionView,
    SpaceJoinRequestDetailView,
    SpaceJoinView,
    SpaceLinkCollectionView,
    SpaceLinkDetailView,
    SpaceMemberDetailView,
    SpaceMemberLocationSharingView,
    SpaceMemberMePictureView,
    SpaceMemberMeProfileView,
    SpaceMemberPictureView,
    SpaceMembersView,
    SpaceModerationApproveView,
    SpaceModerationMineView,
    SpaceModerationQueueView,
    SpaceModerationRejectView,
    SpaceNotifPrefsView,
    SpaceOwnershipView,
    SpacePostCollectionView,
    SpacePostCommentDetailView,
    SpacePostCommentView,
    SpacePostItemView,
    SpacePostReactionView,
    SpacePresenceView,
    SpaceProposalsView,
    SpaceProposalVoteView,
    SpaceRemoteInviteView,
    SpaceRemoteMemberRoleView,
    SpaceSubscribeView,
    SpaceSummaryView,
    SpaceSyncTriggerView,
    SpaceUnbanView,
    SpaceUnsentView,
)
from .stickies import (
    SpaceStickyCollectionView,
    SpaceStickyDetailView,
    StickyCollectionView,
    StickyDetailView,
)
from .storage import StorageQuotaView, StorageUsageView
from .stt import SttStreamView
from .tasks import (
    SpaceTaskArchiveView,
    SpaceTaskDetailView,
    SpaceTaskListCollectionView,
    SpaceTaskListDetailView,
    SpaceTaskListReorderView,
    SpaceTaskListTasksView,
    TaskArchiveView,
    TaskAttachmentCollectionView,
    TaskAttachmentDetailView,
    TaskCommentCollectionView,
    TaskCommentDetailView,
    TaskDetailView,
    TaskListCollectionView,
    TaskListDetailView,
    TaskListReorderView,
    TaskListTasksView,
)
from .themes import HouseholdThemeView, SpaceThemeView
from .timetables import (
    SpaceTimetableCollectionView,
    SpaceTimetableDayCopyView,
    SpaceTimetableDayGenerateView,
    SpaceTimetableDayShiftView,
    SpaceTimetableDetailView,
    SpaceTimetableDuplicateView,
    SpaceTimetableEntryCollectionView,
    SpaceTimetableEntryDetailView,
    SpaceTimetableOverrideCollectionView,
    SpaceTimetableOverrideDetailView,
    SpaceTimetableValidityView,
    SpaceTimetableWeekOverridesView,
    SpaceTimetableWeekView,
    TimetableCollectionView,
    TimetableDayCopyView,
    TimetableDayGenerateView,
    TimetableDayShiftView,
    TimetableDayView,
    TimetableDetailView,
    TimetableDuplicateView,
    TimetableEntryCollectionView,
    TimetableEntryDetailView,
    TimetableOverrideCollectionView,
    TimetableOverrideDetailView,
    TimetableValidityView,
    TimetableWeekOverridesView,
    TimetableWeekView,
)
from .users import (
    AdminAuthAuditLogView,
    AdminTokenCollectionView,
    AdminTokenDetailView,
    AdminUserCollectionView,
    AuthTokenView,
    IssuePasswordResetView,
    MeExportView,
    MeHandleView,
    MeOnboardingCompleteView,
    MePictureRefreshFromHaView,
    MePictureView,
    MeUsernameView,
    MeView,
    RedeemPasswordResetView,
    TokenCollectionView,
    TokenDetailView,
    UserCollectionView,
    UserDetailView,
    UserExportView,
    UserPictureView,
)
from .ws import WebSocketView

log = logging.getLogger(__name__)


def setup_routes(app: web.Application, limits: RouteLimits) -> None:
    """Add all route definitions to *app*.

    A route needs a signed-in person unless it is registered with ``public``.
    Every route below one space (``/api/spaces/{id}/…``) belongs into
    ``spaces``, which asks for a seat in it. ``limits``: a route without one of
    its own has the application's default.
    """
    # No session: the handler has a check of its own (a signature, a token in
    # the URL, the first-boot gate), or there is nothing to protect. Keep it
    # tight: every route here is an attack surface.
    public = web.RouteTableDef(auth_policy=web.AuthPolicy.PUBLIC, rate_limit=None)
    spaces = web.RouteTableDef(permissions={SPACE_SEAT}, rate_limit=limits.spaces)
    conversations = web.RouteTableDef(rate_limit=limits.conversations)
    gallery = web.RouteTableDef(rate_limit=limits.gallery)

    # ── Health (public — no auth) ───────────────────────────────────────
    public.add_view("/healthz", HealthView)

    # ── Users / auth ────────────────────────────────────────────────────
    app.add_view("/api/me", MeView)
    app.add_view("/api/me/corner", CornerView, rate_limit=limits.corner)
    app.add_view("/api/me/picture", MePictureView)
    app.add_view("/api/me/username", MeUsernameView)
    app.add_view("/api/me/handle", MeHandleView)
    app.add_view("/api/me/picture/refresh-from-ha", MePictureRefreshFromHaView)
    app.add_view("/api/me/notify-targets", NotifyTargetsView)
    app.add_view("/api/me/notification-settings", NotificationSettingsView)
    app.add_view("/api/me/notification-settings/muted-posts", MutedPostsView)
    app.add_view("/api/me/notification-settings/muted-posts/{key}", MutedPostView)
    app.add_view("/api/me/onboarding-complete", MeOnboardingCompleteView)
    app.add_view("/api/me/protection", MeProtectionView)
    app.add_view("/api/me/tokens", TokenCollectionView, rate_limit=limits.api_tokens)
    app.add_view("/api/me/tokens/{id}", TokenDetailView, rate_limit=limits.api_tokens)
    app.add_view("/api/admin/tokens", AdminTokenCollectionView)
    app.add_view("/api/admin/auth-audit", AdminAuthAuditLogView)
    app.add_view("/api/admin/tokens/{id}", AdminTokenDetailView)
    app.add_view("/api/admin/users", AdminUserCollectionView)
    app.add_view(
        "/api/admin/users/{username}/issue-password-reset", IssuePasswordResetView
    )
    app.add_view("/api/admin/instance-bans", InstanceBanCollectionView)
    app.add_view("/api/admin/instance-bans/{instance_id}", InstanceBanDetailView)
    app.add_view("/api/admin/federation/compat", AdminFederationCompatView)
    app.add_view("/api/admin/federation/resync", AdminFederationResyncView)
    app.add_view("/api/admin/federation/external-url", AdminFederationExternalUrlView)
    app.add_view("/api/admin/federation/ice-servers", AdminFederationIceServersView)
    app.add_view("/api/admin/diagnostics", AdminDiagnosticsView)
    app.add_view("/api/admin/instance", AdminInstanceView)
    app.add_view("/api/admin/home-location", AdminHomeLocationView)
    app.add_view("/api/admin/dashboard", AdminDashboardView)
    app.add_view("/api/admin/dashboard/password", AdminDashboardPasswordView)
    app.add_view("/api/admin/dashboard/setup-link", AdminDashboardSetupLinkView)
    app.add_view("/api/admin/dashboard/sessions", AdminDashboardSessionsView)
    app.add_view("/api/admin/dashboard/pin", AdminDashboardPinView)
    app.add_view("/api/admin/dashboard/displays", AdminDashboardDisplaysView)
    # Before ``displays/{display_id}`` (a display id is 16 hex, never "ha").
    app.add_view("/api/admin/dashboard/displays/ha", AdminDashboardHaPanelsView)
    app.add_view(
        "/api/admin/dashboard/displays/ha/{panel_id:[A-Za-z0-9_-]{1,64}}/connect",
        AdminDashboardHaPanelConnectView,
    )
    app.add_view(
        "/api/admin/dashboard/displays/{display_id}", AdminDashboardDisplayView
    )
    app.add_view("/api/me/export", MeExportView)
    app.add_view("/api/users", UserCollectionView)
    app.add_view("/api/users/{user_id}", UserDetailView)
    app.add_view(
        "/api/users/{user_id}/picture", UserPictureView, rate_limit=limits.user_pictures
    )
    app.add_view("/api/users/{user_id}/export", UserExportView)
    # Personal user aliases (§4.1.6) — viewer-private renames.
    app.add_view("/api/aliases/users", AliasCollectionView)
    app.add_view("/api/aliases/users/{user_id}", AliasItemView)
    app.add_view("/api/blocks", BlockCollectionView)
    app.add_view("/api/blocks/{user_id}", BlockDetailView)
    public.add_view("/api/auth/token", AuthTokenView)
    public.add_view("/api/auth/redeem-password-reset", RedeemPasswordResetView)

    # ── Instance metadata + first-boot setup wizard ─────────────────────
    # Public — the SPA needs them
    # before it has a token.
    public.add_view("/api/instance/config", InstanceConfigView)
    public.add_view("/api/setup/standalone", StandaloneSetupView)
    public.add_view("/api/setup/ha/persons", HaPersonsSetupView)
    public.add_view("/api/setup/ha/owner", HaOwnerSetupView)
    public.add_view("/api/setup/haos/complete", HaosCompleteSetupView)
    public.add_view("/api/setup/recovery/restore", RecoverySetupRestoreView)

    # ── Feed / posts ────────────────────────────────────────────────────
    app.add_view("/api/feed", FeedCollectionView)
    app.add_view("/api/feed/posts", PostCollectionView, rate_limit=limits.feed_post)
    app.add_view("/api/feed/posts/{id}", PostDetailView)
    app.add_view("/api/feed/posts/{id}/reactions", PostReactionCollectionView)
    app.add_view("/api/feed/posts/{id}/reactions/{emoji}", PostReactionDetailView)
    app.add_view("/api/feed/posts/{id}/comments", PostCommentView)
    app.add_view("/api/feed/posts/{id}/comments/{cid}", PostCommentDetailView)
    app.add_view("/api/feed/posts/{id}/save", PostSaveView)
    app.add_view("/api/feed/saved", SavedPostsView)
    app.add_view("/api/me/feed/read", FeedReadWatermarkView)

    # ── Spaces ──────────────────────────────────────────────────────────
    app.add_view("/api/admin/spaces", AdminSpaceCollectionView)
    app.add_view("/api/admin/spaces/{id}/ownership", AdminSpaceOwnershipView)
    app.add_route("GET", "/api/spaces", SpaceCollectionView, rate_limit=limits.spaces)
    app.add_view("/api/spaces", SpaceCollectionView, rate_limit=limits.space_create)
    app.add_view("/api/spaces/join", SpaceJoinView, rate_limit=limits.space_join)
    app.add_view(
        "/api/spaces/invite-link",
        SpaceInviteLinkView,
        rate_limit=limits.space_invite_link,
    )
    app.add_view(
        "/api/spaces/chat-unread", SpaceChatUnreadView, rate_limit=limits.spaces
    )
    spaces.add_view("/api/spaces/{id}", SpaceDetailView)
    spaces.add_view("/api/spaces/{id}/proposals", SpaceProposalsView)
    spaces.add_view("/api/spaces/{id}/proposals/{pid}/vote", SpaceProposalVoteView)
    spaces.add_view("/api/spaces/{id}/archive", SpaceArchiveView)
    spaces.add_view("/api/spaces/{id}/compat", SpaceCompatView)
    spaces.add_view("/api/spaces/{id}/summary", SpaceSummaryView)
    # v_97 — the caller's GFS-space items that could not be sent.
    spaces.add_view("/api/spaces/{id}/unsent", SpaceUnsentView)
    spaces.add_view("/api/spaces/{id}/members", SpaceMembersView)
    spaces.add_view("/api/spaces/{id}/members/me", SpaceMemberMeProfileView)
    spaces.add_view("/api/spaces/{id}/members/me/picture", SpaceMemberMePictureView)
    # Route ordering: picture (concrete child) before the dynamic
    # {user_id} detail view, so "me/picture" doesn't match user_id="me"
    # with a trailing /picture suffix (it wouldn't anyway — the router's
    # path matching is exact — but this keeps the reading order
    # obvious).
    spaces.add_view(
        "/api/spaces/{id}/members/{user_id}/picture",
        SpaceMemberPictureView,
        rate_limit=limits.space_member_pictures,
    )
    spaces.add_view("/api/spaces/{id}/members/{user_id}", SpaceMemberDetailView)
    # v_60 — the authors a GFS follower knows from their published profiles.
    spaces.add_view("/api/spaces/{id}/authors", SpaceAuthorsView)
    spaces.add_view(
        "/api/spaces/{id}/authors/{user_id}/picture",
        SpaceAuthorPictureView,
        rate_limit=limits.space_author_pictures,
    )
    spaces.add_view("/api/spaces/{id}/ban", SpaceBanView, rate_limit=limits.space_ban)
    spaces.add_route(
        "POST",
        "/api/spaces/{id}/invite-tokens",
        SpaceInviteTokenView,
        rate_limit=limits.space_invite_token,
    )
    spaces.add_view("/api/spaces/{id}/invite-tokens", SpaceInviteTokenView)
    spaces.add_view("/api/spaces/{id}/invite-tokens/{token}", SpaceInviteTokenItemView)
    # Public (no auth): the token is the credential. Feeds the /join
    # landing page's "wrong instance" fallback with a code that can
    # actually bootstrap a redeem. See ``routes.spaces.InviteLinkCodeView``.
    public.add_view("/api/invite-links/{token}/code", InviteLinkCodeView)
    spaces.add_view("/api/spaces/{id}/presence", SpacePresenceView)
    spaces.add_view("/api/spaces/{id}/zones", SpaceZonesCollectionView)
    spaces.add_view("/api/spaces/{id}/zones/{zone_id}", SpaceZoneDetailView)
    spaces.add_view(
        "/api/spaces/{id}/members/me/location-sharing", SpaceMemberLocationSharingView
    )
    spaces.add_view(
        "/api/spaces/{id}/remote-invites",
        SpaceRemoteInviteView,
        rate_limit=limits.space_remote_invite,
    )
    spaces.add_view(
        "/api/spaces/{id}/remote-members/{instance_id}/{user_id}",
        SpaceRemoteMemberRoleView,
    )
    app.add_view("/api/remote_invites", RemoteInviteCollectionView)
    app.add_view("/api/remote_invites/{token}/{decision}", RemoteInviteDecisionView)
    app.add_view("/api/local_invites", LocalInviteCollectionView)
    app.add_view("/api/local_invites/{id}/{decision}", LocalInviteDecisionView)
    spaces.add_view("/api/spaces/{id}/feed", SpaceFeedView)
    spaces.add_view("/api/spaces/{id}/feed/read", SpaceFeedReadView)
    spaces.add_route(
        "GET", "/api/spaces/{id}/cover", SpaceCoverView, rate_limit=limits.space_covers
    )
    spaces.add_view("/api/spaces/{id}/cover", SpaceCoverView)
    spaces.add_route(
        "GET", "/api/spaces/{id}/icon", SpaceIconView, rate_limit=limits.space_icons
    )
    spaces.add_view("/api/spaces/{id}/icon", SpaceIconView)
    spaces.add_view("/api/spaces/{id}/posts", SpacePostCollectionView)
    spaces.add_view("/api/spaces/{id}/posts/{post_id}", SpacePostItemView)
    spaces.add_view("/api/spaces/{id}/sync", SpaceSyncTriggerView)
    spaces.add_view(
        "/api/spaces/{id}/subscribe",
        SpaceSubscribeView,
        rate_limit=limits.space_subscribe,
    )
    app.add_view("/api/me/subscriptions", MySubscriptionsView)
    app.add_view("/api/me/join-requests", MyJoinRequestsView)
    # Space customisation — admin-configured sidebar links + per-user
    # notification preferences (§23).
    spaces.add_view("/api/spaces/{id}/links", SpaceLinkCollectionView)
    spaces.add_view("/api/spaces/{id}/links/{link_id}", SpaceLinkDetailView)
    spaces.add_view("/api/spaces/{id}/notif-prefs", SpaceNotifPrefsView)
    spaces.add_view("/api/spaces/{id}/chat", SpaceChatView)
    # Bot personas (named bots that post into a space via the bot-bridge).
    spaces.add_view("/api/spaces/{id}/bots", SpaceBotCollectionView)
    spaces.add_view("/api/spaces/{id}/bots/{bot_id}", SpaceBotDetailView)
    spaces.add_view("/api/spaces/{id}/bots/{bot_id}/token", SpaceBotTokenView)
    # Bot-bridge (HA → SH). Space posts auth via per-bot Bearer tokens
    # (a public route; inline auth).
    # Conversation posts use the normal user API token path.
    public.add_view("/api/bot-bridge/spaces/{id}", BotBridgeSpacePostView)
    app.add_view("/api/bot-bridge/conversations/{id}", BotBridgeConversationPostView)
    spaces.add_view("/api/spaces/{id}/moderation", SpaceModerationQueueView)
    spaces.add_view("/api/spaces/{id}/moderation/mine", SpaceModerationMineView)
    spaces.add_view(
        "/api/spaces/{id}/moderation/{item_id}/approve", SpaceModerationApproveView
    )
    spaces.add_view(
        "/api/spaces/{id}/moderation/{item_id}/reject", SpaceModerationRejectView
    )
    spaces.add_view("/api/spaces/{id}/bans", SpaceBanListView)
    spaces.add_view("/api/spaces/{id}/bans/{user_id}", SpaceUnbanView)
    spaces.add_view(
        "/api/spaces/{id}/household-bans/{instance_id}", SpaceHouseholdUnbanView
    )
    # Ownership transfer (owner-only).
    spaces.add_view("/api/spaces/{id}/ownership", SpaceOwnershipView)
    # Join-request review.
    spaces.add_route(
        "POST",
        "/api/spaces/{id}/join-requests",
        SpaceJoinRequestCollectionView,
        rate_limit=limits.space_join_request,
    )
    spaces.add_view("/api/spaces/{id}/join-requests", SpaceJoinRequestCollectionView)
    spaces.add_view(
        "/api/spaces/{id}/join-requests/{request_id}/{action}",
        SpaceJoinRequestDetailView,
    )
    spaces.add_view(
        "/api/spaces/{id}/gfs-join-requests/decline", SpaceGfsJoinRequestsDeclineView
    )
    # Space-post reactions + comments.
    spaces.add_view("/api/spaces/{id}/posts/{post_id}/reactions", SpacePostReactionView)
    spaces.add_view(
        "/api/spaces/{id}/posts/{post_id}/reactions/{emoji}", SpacePostReactionView
    )
    spaces.add_view("/api/spaces/{id}/posts/{post_id}/comments", SpacePostCommentView)
    spaces.add_view(
        "/api/spaces/{id}/posts/{post_id}/comments/{cid}", SpacePostCommentDetailView
    )

    # ── Conversations (DMs) ─────────────────────────────────────────────
    conversations.add_view("/api/conversations", ConversationCollectionView)
    conversations.add_view("/api/conversations/dm", ConversationDmView)
    conversations.add_view("/api/conversations/group", ConversationGroupView)
    conversations.add_view("/api/conversations/{id}/messages", ConversationMessageView)
    conversations.add_view(
        "/api/conversations/{id}/messages/{mid}", ConversationMessageItemView
    )
    conversations.add_view(
        "/api/conversations/{id}/messages/{mid}/delivered",
        ConversationMessageDeliveryView,
    )
    conversations.add_view(
        "/api/conversations/{id}/messages/{mid}/reactions",
        ConversationMessageReactionListView,
    )
    conversations.add_view(
        "/api/conversations/{id}/messages/{mid}/reactions/{emoji}",
        ConversationMessageReactionView,
    )
    conversations.add_view(
        "/api/conversations/{id}/delivery-states", ConversationDeliveryStatesView
    )
    conversations.add_view("/api/conversations/{id}/gaps", ConversationGapsView)
    conversations.add_view("/api/conversations/{id}/read", ConversationReadView)
    conversations.add_view("/api/conversations/{id}/unread", ConversationUnreadView)
    conversations.add_view("/api/conversations/{id}/members", ConversationMembersView)
    conversations.add_view(
        "/api/conversations/{id}/members/{user_id}", ConversationMemberView
    )
    conversations.add_view("/api/conversations/{id}/leave", ConversationLeaveView)
    conversations.add_view("/api/conversations/{id}/mute", ConversationMuteView)
    conversations.add_view(
        "/api/conversations/{id}/notif-prefs", ConversationNotifPrefsView
    )
    conversations.add_view("/api/conversations/{id}", ConversationItemView)

    # ── Notifications ───────────────────────────────────────────────────
    app.add_view("/api/notifications", NotificationCollectionView)
    app.add_view("/api/notifications/unread-count", NotificationUnreadCountView)
    app.add_view("/api/notifications/needs-you", NotificationNeedsYouView)
    app.add_view("/api/notifications/{id}/read", NotificationReadView)
    app.add_view("/api/notifications/read-all", NotificationReadAllView)
    app.add_view("/api/notifications/read-by-link", NotificationReadByLinkView)
    app.add_view("/api/notifications/read-by-object", NotificationReadByObjectView)

    # ── Presence ────────────────────────────────────────────────────────
    app.add_view("/api/presence", PresenceCollectionView)
    app.add_view(
        "/api/presence/location",
        PresenceLocationView,
        rate_limit=limits.presence_location,
    )

    # ── Friends (connected-people dashboard, non-admin) ─────────────────
    app.add_view("/api/friends", FriendsView)
    app.add_view("/api/friends/{user_id}", FriendView)

    # ── Shopping ────────────────────────────────────────────────────────
    app.add_view("/api/shopping", ShoppingCollectionView)
    # ``stores`` is a literal segment — register before ``{id}`` so
    # the router doesn't match it as a UUID. ``clear-completed`` already
    # follows the same rule.
    app.add_view("/api/shopping/clear-completed", ShoppingClearCompletedView)
    app.add_view("/api/shopping/stores", ShoppingStoresView)
    app.add_view("/api/shopping/stores/order", ShoppingStoresOrderView)
    # Encoded ``{name}`` last so it can't shadow ``/stores/order``.
    app.add_view("/api/shopping/stores/{name}", ShoppingStoreDetailView)
    app.add_view("/api/shopping/{id}", ShoppingItemDetailView)
    app.add_view("/api/shopping/{id}/complete", ShoppingItemCompleteView)
    app.add_view("/api/shopping/{id}/uncomplete", ShoppingItemUncompleteView)

    # ── Timetables (household) ──────────────────────────────────────────
    # ``/day`` before ``/{id}`` so "day" is never read as a timetable id.
    app.add_view("/api/timetables", TimetableCollectionView)
    app.add_view("/api/timetables/day", TimetableDayView)
    app.add_view("/api/timetables/{id}", TimetableDetailView)
    app.add_view("/api/timetables/{id}/duplicate", TimetableDuplicateView)
    app.add_view(
        "/api/timetables/{id}/days/{weekday:[0-6]}/generate", TimetableDayGenerateView
    )
    app.add_view("/api/timetables/{id}/days/{weekday:[0-6]}/copy", TimetableDayCopyView)
    app.add_view(
        "/api/timetables/{id}/days/{weekday:[0-6]}/shift", TimetableDayShiftView
    )
    app.add_view("/api/timetables/{id}/entries", TimetableEntryCollectionView)
    app.add_view("/api/timetables/{id}/entries/{entry_id}", TimetableEntryDetailView)
    app.add_view("/api/timetables/{id}/validity", TimetableValidityView)
    app.add_view("/api/timetables/{id}/weeks/{date}", TimetableWeekView)
    app.add_view(
        "/api/timetables/{id}/weeks/{date}/overrides", TimetableWeekOverridesView
    )
    app.add_view("/api/timetables/{id}/overrides", TimetableOverrideCollectionView)
    app.add_view(
        "/api/timetables/{id}/overrides/{override_id}", TimetableOverrideDetailView
    )
    # ── Timetables (space-shared) — same surface, no ``/day`` ────────────
    _tt_space = "/api/spaces/{space_id}/timetables"
    spaces.add_view(_tt_space, SpaceTimetableCollectionView)
    spaces.add_view(_tt_space + "/{id}", SpaceTimetableDetailView)
    spaces.add_view(_tt_space + "/{id}/duplicate", SpaceTimetableDuplicateView)
    spaces.add_view(
        _tt_space + "/{id}/days/{weekday:[0-6]}/generate", SpaceTimetableDayGenerateView
    )
    spaces.add_view(
        _tt_space + "/{id}/days/{weekday:[0-6]}/copy", SpaceTimetableDayCopyView
    )
    spaces.add_view(
        _tt_space + "/{id}/days/{weekday:[0-6]}/shift", SpaceTimetableDayShiftView
    )
    spaces.add_view(_tt_space + "/{id}/entries", SpaceTimetableEntryCollectionView)
    spaces.add_view(
        _tt_space + "/{id}/entries/{entry_id}", SpaceTimetableEntryDetailView
    )
    spaces.add_view(_tt_space + "/{id}/validity", SpaceTimetableValidityView)
    spaces.add_view(_tt_space + "/{id}/weeks/{date}", SpaceTimetableWeekView)
    spaces.add_view(
        _tt_space + "/{id}/weeks/{date}/overrides", SpaceTimetableWeekOverridesView
    )
    spaces.add_view(_tt_space + "/{id}/overrides", SpaceTimetableOverrideCollectionView)
    spaces.add_view(
        _tt_space + "/{id}/overrides/{override_id}", SpaceTimetableOverrideDetailView
    )

    # ── Tasks ───────────────────────────────────────────────────────────
    app.add_view("/api/tasks/lists", TaskListCollectionView)
    app.add_view("/api/tasks/lists/{id}", TaskListDetailView)
    app.add_view("/api/tasks/lists/{id}/tasks", TaskListTasksView)
    app.add_view("/api/tasks/lists/{id}/reorder", TaskListReorderView)
    app.add_view("/api/tasks/{id}", TaskDetailView)
    app.add_view("/api/tasks/{id}/archive", TaskArchiveView)
    app.add_view("/api/tasks/{id}/comments", TaskCommentCollectionView)
    app.add_view("/api/tasks/{id}/comments/{comment_id}", TaskCommentDetailView)
    app.add_view("/api/tasks/{id}/attachments", TaskAttachmentCollectionView)
    app.add_view(
        "/api/tasks/{id}/attachments/{attachment_id}", TaskAttachmentDetailView
    )
    spaces.add_view("/api/spaces/{id}/tasks/lists", SpaceTaskListCollectionView)
    spaces.add_view("/api/spaces/{id}/tasks/lists/{lid}", SpaceTaskListDetailView)
    spaces.add_view("/api/spaces/{id}/tasks/lists/{lid}/tasks", SpaceTaskListTasksView)
    spaces.add_view(
        "/api/spaces/{id}/tasks/lists/{lid}/reorder", SpaceTaskListReorderView
    )
    spaces.add_view("/api/spaces/{id}/tasks/{tid}", SpaceTaskDetailView)
    spaces.add_view("/api/spaces/{id}/tasks/{tid}/archive", SpaceTaskArchiveView)

    # ── Calendar ────────────────────────────────────────────────────────
    # ``invitees`` registers BEFORE the ``{id}`` collection so the router
    # matches the literal segment first — otherwise ``invitees`` would
    # be eaten as a calendar id.
    app.add_view("/api/calendars/invitees", CalendarInviteesView)
    app.add_view("/api/calendars", CalendarCollectionView)
    app.add_view("/api/calendars/{id}/events", CalendarEventsView)
    app.add_view("/api/calendars/{id}/import_ics", CalendarImportIcsView)
    app.add_view("/api/calendars/{id}/import_image", CalendarImportImageView)
    app.add_view("/api/calendars/{id}/import_prompt", CalendarImportPromptView)
    app.add_view("/api/calendars/events/{id}", CalendarEventDeleteView)
    app.add_view("/api/calendars/events/{id}/rsvp", CalendarEventRsvpView)
    app.add_view("/api/calendars/events/{id}/rsvps", CalendarEventRsvpsView)
    app.add_view("/api/calendars/events/{id}/approve", CalendarEventApprovalView)
    app.add_view("/api/calendars/events/{id}/pending", CalendarEventPendingView)
    app.add_view("/api/calendars/events/{id}/reminders", CalendarEventRemindersView)
    # Phase F — iCal export. Path uses a sub-segment to avoid colliding
    # with `/api/calendars/events/{id}` (the router's `{id}` would otherwise
    # eat ``eid.ics`` as the dynamic segment).
    app.add_view("/api/calendars/events/{id}/export.ics", CalendarEventIcsView)
    public.add_view("/api/spaces/{id}/calendar/export.ics", SpaceCalendarFeedView)
    spaces.add_view("/api/spaces/{id}/calendar/feed-token", SpaceCalendarFeedTokenView)
    spaces.add_view("/api/spaces/{id}/calendar/events", SpaceCalendarEventsView)
    spaces.add_view(
        "/api/spaces/{id}/calendar/events/{eid}", SpaceCalendarEventDetailView
    )

    # ── Pages ───────────────────────────────────────────────────────────
    app.add_view("/api/pages", PageCollectionView)
    app.add_view("/api/pages/{id}", PageDetailView)
    app.add_view("/api/pages/{id}/lock", PageLockView)
    app.add_view("/api/pages/{id}/lock/refresh", PageLockRefreshView)
    app.add_view("/api/pages/{id}/versions", PageVersionView)
    app.add_view("/api/pages/{id}/revert", PageRevertView)
    app.add_view("/api/pages/{id}/delete-request", PageDeleteRequestView)
    app.add_view("/api/pages/{id}/delete-approve", PageDeleteApproveView)
    app.add_view("/api/pages/{id}/delete-cancel", PageDeleteCancelView)
    spaces.add_view("/api/spaces/{id}/pages", SpacePageCollectionView)
    spaces.add_view("/api/spaces/{id}/pages/{pid}", SpacePageDetailView)
    spaces.add_view("/api/spaces/{id}/pages/{pid}/versions", SpacePageVersionView)
    spaces.add_view("/api/spaces/{id}/pages/{pid}/resolve-conflict", PageConflictView)

    # ── Stickies ────────────────────────────────────────────────────────
    app.add_view("/api/stickies", StickyCollectionView)
    app.add_view("/api/stickies/{id}", StickyDetailView)
    spaces.add_view("/api/spaces/{id}/stickies", SpaceStickyCollectionView)
    spaces.add_view("/api/spaces/{id}/stickies/{sid}", SpaceStickyDetailView)

    # ── Highlights ────────────────────────────────────────────────────────
    app.add_view("/api/highlights", HighlightsCollectionView)
    app.add_view("/api/highlights/frames", HighlightFramesCollectionView)
    app.add_view("/api/highlights/{id}", HighlightDetailView)
    app.add_view("/api/highlights/frames/{id}", HighlightFrameDetailView)
    app.add_view("/api/highlights/frames/{id}/view", HighlightFrameViewView)
    app.add_view("/api/highlights/frames/{id}/reaction", HighlightFrameReactionView)
    app.add_view("/api/highlights/{id}/share", HighlightShareView)
    app.add_route(
        "PATCH",
        "/api/highlights/{id}/audience",
        HighlightAudienceView,
        rate_limit=limits.highlight_audience,
    )
    app.add_view("/api/highlights/{id}/audience", HighlightAudienceView)
    app.add_view("/api/highlights/frames/{id}/dm-reply", HighlightDmReplyView)
    app.add_view("/api/highlights/{id}/report", HighlightReportView)
    # Public-publish surface — author-only; the GFS holds the tokens.
    app.add_view("/api/highlights/{id}/publish", HighlightPublishView)
    app.add_view("/api/highlights/{id}/publish/{token}", HighlightPublishTokenView)

    # ── Moments (§Momentum) ─────────────────────────────────────────────
    # ``/api/moments/archive`` and ``/api/moments/follows`` come before
    # the ``{id}`` detail route so the router's literal-prefix match wins.
    app.add_view("/api/moments", MomentCollectionView)
    app.add_view("/api/moments/archive", MomentArchiveView)
    app.add_view("/api/moments/archive/usage", MomentArchiveUsageView)
    app.add_view("/api/admin/moments/archive-cap", MomentArchiveCapView)
    app.add_view("/api/admin/moments/reach-max", MomentReachMaxView)
    app.add_view("/api/moments/hashtags", MomentHashtagsView)
    app.add_view("/api/moments/limits", MomentLimitsView)
    app.add_view("/api/moments/follows", MomentFollowsCollectionView)
    app.add_view("/api/moments/follows/{user_id}", MomentFollowsDetailView)
    app.add_view("/api/moments/{id}", MomentDetailView)
    app.add_view("/api/moments/{id}/reaction", MomentReactionView)
    app.add_view("/api/moments/{id}/save", MomentSaveView)
    app.add_view("/api/moments/{id}/report", MomentReportView)
    app.add_view("/api/moments/{id}/share-link", MomentShareLinkView)

    # ── Public Momentum (§Momentum-public) ─────────────────────────────
    # Author-side registration management + follow management. The
    # ``follows`` collection wraps the GFS POST + caches the directory
    # entry locally so signature verification doesn't hit the network.
    app.add_view(
        "/api/moments/public/registrations", MomentPublicRegistrationCollectionView
    )
    app.add_view(
        "/api/moments/public/registrations/{gfs_id}", MomentPublicRegistrationDetailView
    )
    app.add_view("/api/moments/public/follows", MomentPublicFollowCollectionView)
    app.add_view(
        "/api/moments/public/follows/{gfs_id}/{user_id}", MomentPublicFollowDetailView
    )
    app.add_view("/api/gfs/{gfs_id}/moments/users", GfsUserDirectoryProxyView)
    app.add_view(
        "/api/gfs/{gfs_id}/moments/users/{user_id}/picture",
        GfsUserPictureProxyView,
        rate_limit=limits.gfs_pictures,
    )

    # ── Bazaar ──────────────────────────────────────────────────────────
    app.add_route(
        "GET", "/api/bazaar", BazaarCollectionView, rate_limit=limits.bazaar_reads
    )
    app.add_view("/api/bazaar", BazaarCollectionView)
    spaces.add_view("/api/spaces/{id}/bazaar", SpaceBazaarView)
    app.add_route(
        "GET", "/api/bazaar/{id}", BazaarDetailView, rate_limit=limits.bazaar_reads
    )
    app.add_view("/api/bazaar/{id}", BazaarDetailView)
    app.add_route(
        "GET",
        "/api/bazaar/{id}/bids",
        BazaarBidCollectionView,
        rate_limit=limits.bazaar_reads,
    )
    app.add_view("/api/bazaar/{id}/bids", BazaarBidCollectionView)
    app.add_view("/api/bazaar/{id}/bids/{bid_id}", BazaarBidDetailView)
    app.add_view("/api/bazaar/{id}/bids/{bid_id}/accept", BazaarBidAcceptView)
    app.add_view("/api/bazaar/{id}/bids/{bid_id}/reject", BazaarBidRejectView)
    # Fixed-price offers + saved-listing bookmarks (§23.23).
    app.add_route(
        "GET",
        "/api/bazaar/{id}/offers",
        BazaarOfferCollectionView,
        rate_limit=limits.bazaar_reads,
    )
    app.add_view("/api/bazaar/{id}/offers", BazaarOfferCollectionView)
    app.add_view("/api/bazaar/{id}/offers/{offer_id}", BazaarOfferDetailView)
    app.add_view("/api/bazaar/{id}/offers/{offer_id}/accept", BazaarOfferAcceptView)
    app.add_view("/api/bazaar/{id}/offers/{offer_id}/reject", BazaarOfferRejectView)
    app.add_route(
        "GET", "/api/bazaar/{id}/save", BazaarSaveView, rate_limit=limits.bazaar_reads
    )
    app.add_view("/api/bazaar/{id}/save", BazaarSaveView)
    # "Ask the seller" (v_73).
    app.add_view("/api/bazaar/{id}/ask", BazaarAskView)
    app.add_view(
        "/api/bazaar/{id}/threads",
        BazaarThreadCollectionView,
        rate_limit=limits.bazaar_reads,
    )
    # v_75 — a listing's questions and answers (the seller writes them).
    app.add_route(
        "GET",
        "/api/bazaar/{id}/faq",
        BazaarFaqCollectionView,
        rate_limit=limits.bazaar_reads,
    )
    app.add_view("/api/bazaar/{id}/faq", BazaarFaqCollectionView)
    app.add_view("/api/bazaar/{id}/faq/{entry_id}", BazaarFaqEntryView)
    app.add_view("/api/me/bazaar/saved", MySavedBazaarView)

    # ── Link previews (composer live card) ──────────────────────────────
    app.add_view("/api/link-preview", LinkPreviewView, rate_limit=limits.link_preview)

    # ── Map tiles ───────────────────────────────────────────────────────
    app.add_view("/api/map/config", MapConfigView)
    app.add_view("/api/map/tiles", MapTileView, rate_limit=limits.map_tiles)

    # ── Media ───────────────────────────────────────────────────────────
    app.add_view("/api/media/upload", MediaUploadView)
    app.add_view("/api/media/{filename}", MediaServeView, rate_limit=limits.media_files)

    # ── Gallery ─────────────────────────────────────────────────────────
    gallery.add_view("/api/gallery/albums", HouseholdAlbumCollectionView)
    gallery.add_view("/api/gallery/default-album", DefaultAlbumView)
    gallery.add_view("/api/gallery/albums/{album_id}", AlbumDetailView)
    gallery.add_view("/api/gallery/albums/{album_id}/retention", AlbumRetentionView)
    gallery.add_view("/api/gallery/albums/{album_id}/seen", AlbumSeenView)
    gallery.add_view("/api/gallery/albums/{album_id}/audience", AlbumAudienceView)
    gallery.add_view("/api/gallery/settings", GallerySettingsView)
    app.add_route(
        "POST",
        "/api/gallery/albums/{album_id}/items",
        AlbumItemCollectionView,
        rate_limit=limits.gallery_upload,
    )
    gallery.add_view("/api/gallery/albums/{album_id}/items", AlbumItemCollectionView)
    gallery.add_view("/api/gallery/items/{item_id}", GalleryItemDetailView)
    gallery.add_view("/api/gallery/items/{item_id}/restore", GalleryItemRestoreView)
    gallery.add_view("/api/gallery/items/{item_id}/favourite", GalleryItemFavouriteView)
    gallery.add_view("/api/gallery/favourites", GalleryFavouritesView)
    gallery.add_view("/api/gallery/search", GallerySearchView)
    gallery.add_view("/api/gallery/albums/{album_id}/restore", AlbumRestoreView)
    gallery.add_view("/api/gallery/bulk", GalleryBulkView)
    gallery.add_view("/api/gallery/download", GalleryDownloadView)
    app.add_view(
        "/api/gallery/share", GalleryShareView, rate_limit=limits.gallery_share
    )
    gallery.add_view("/api/gallery/share/targets", GalleryShareTargetsView)
    gallery.add_view("/api/gallery/people/{username}/photos", GalleryPersonPhotosView)
    gallery.add_view(
        "/api/gallery/people/{username}/photos/zip", GalleryPersonPhotosZipView
    )
    gallery.add_view("/api/gallery/trash", GalleryTrashCollectionView)
    # Before ``/trash/{item_id}``: the literal path wins.
    gallery.add_view("/api/gallery/trash/locked", GalleryLockedTrashView)
    gallery.add_view("/api/gallery/trash/{item_id}", GalleryTrashItemView)
    gallery.add_view("/api/gallery/on-this-day", GalleryOnThisDayView)
    spaces.add_view("/api/spaces/{space_id}/gallery/albums", SpaceAlbumCollectionView)

    # ── Federation ──────────────────────────────────────────────────────
    public.add_view("/federation/inbox/{inbox_id}", FederationInboxView)

    # ── HA integration bridge (§7.9) ────────────────────────────────────
    app.add_view("/api/ha/integration/federation-base", HaIntegrationFederationBaseView)
    # ``PUT /api/ha/integration/ice-servers`` was removed in favor of
    # SH pulling the list from HA Core over WS directly (see
    # :mod:`socialhome.platform.ha.ice_servers_sync`). HA-integration
    # version ≤ 2026.5.18 still pushes here; the 404 is harmless —
    # the integration logs at WARN and stops trying after the
    # version that drops the push.

    # ── Pairing / connections ───────────────────────────────────────────
    app.add_view(
        "/api/pairing/initiate", PairingInitiateView, rate_limit=limits.pairing
    )
    app.add_view("/api/pairing/accept", PairingAcceptView, rate_limit=limits.pairing)
    app.add_view("/api/pairing/confirm", PairingConfirmView, rate_limit=limits.pairing)
    app.add_view(
        "/api/pairing/introduce", PairingIntroduceView, rate_limit=limits.pairing
    )
    app.add_view(
        "/api/pairing/auto-pair-via", AutoPairViaView, rate_limit=limits.pairing
    )
    app.add_view(
        "/api/pairing/auto-pair-requests",
        AutoPairInboxCollectionView,
        rate_limit=limits.pairing_inboxes,
    )
    app.add_view(
        "/api/pairing/auto-pair-requests/{request_id}/approve",
        AutoPairInboxApproveView,
        rate_limit=limits.pairing,
    )
    app.add_view(
        "/api/pairing/auto-pair-requests/{request_id}/decline",
        AutoPairInboxDeclineView,
        rate_limit=limits.pairing,
    )
    app.add_view(
        "/api/pairing/connections",
        PairingConnectionCollectionView,
        rate_limit=limits.pairing_connections,
    )
    app.add_view(
        "/api/pairing/connections/{instance_id}",
        PairingConnectionDetailView,
        rate_limit=limits.pairing_connections,
    )
    app.add_view(
        "/api/pairing/pending/{instance_id}",
        PairingPendingDetailView,
        rate_limit=limits.pairing_pending,
    )
    app.add_view(
        "/api/pairing/connections/{instance_id}/visible-users",
        PairingConnectionVisibleUsersView,
        rate_limit=limits.pairing_connections,
    )
    app.add_view(
        "/api/pairing/connections/{instance_id}/alias",
        PairingConnectionAliasView,
        rate_limit=limits.pairing_connections,
    )
    app.add_view(
        "/api/pairing/connections/{instance_id}/transport-detail",
        PairingConnectionTransportDetailView,
        rate_limit=limits.pairing_connections,
    )
    app.add_view("/api/connections", PairingConnectionCollectionView)
    app.add_view(
        "/api/pairing/relay-requests",
        PairingRelayRequestCollectionView,
        rate_limit=limits.pairing_inboxes,
    )
    app.add_view(
        "/api/pairing/relay-requests/{id}/approve",
        PairingRelayApproveView,
        rate_limit=limits.pairing,
    )
    app.add_view(
        "/api/pairing/relay-requests/{id}/decline",
        PairingRelayDeclineView,
        rate_limit=limits.pairing,
    )
    # ── GFS connections ────────────────────────────────────────────────
    app.add_view("/api/gfs/connections", GfsConnectionCollectionView)
    # Before ``/{id}`` so ``default`` is never read as a connection id.
    app.add_view("/api/gfs/connections/default", GfsDefaultConnectionView)
    app.add_view("/api/gfs/publications", GfsPublicationsView)
    app.add_view("/api/gfs/connections/{id}", GfsConnectionDetailView)
    app.add_view("/api/gfs/connections/{gfs_id}/appeal", GfsAppealView)
    spaces.add_view("/api/spaces/{id}/publish/{gfs_id}", GfsSpacePublishView)
    spaces.add_view("/api/spaces/{id}/publications", GfsSpacePublicationsView)
    spaces.add_view("/api/spaces/{id}/gfs-servers", GfsSpaceServersView)

    # ── Calls / WebRTC ──────────────────────────────────────────────────
    app.add_view("/api/calls", CallCollectionView, rate_limit=limits.calls)
    app.add_view("/api/calls/active", CallActiveView, rate_limit=limits.calls)
    app.add_view(
        "/api/calls/{call_id}/answer", CallAnswerView, rate_limit=limits.call_answer
    )
    app.add_view("/api/calls/{call_id}/ice", CallIceView, rate_limit=limits.call_ice)
    app.add_view(
        "/api/calls/{call_id}/hangup", CallHangupView, rate_limit=limits.call_hangup
    )
    app.add_view(
        "/api/calls/{call_id}/decline", CallDeclineView, rate_limit=limits.call_decline
    )
    app.add_view("/api/calls/{call_id}/join", CallJoinView, rate_limit=limits.call_join)
    app.add_view(
        "/api/calls/{call_id}/quality", CallQualityView, rate_limit=limits.call_quality
    )
    conversations.add_view("/api/conversations/{id}/calls", ConversationCallHistoryView)
    app.add_view("/api/webrtc/ice_servers", IceServersView)
    app.add_view(
        "/api/calls/ice-servers", IceServersView, rate_limit=limits.call_ice_servers
    )

    # ── WebSocket ───────────────────────────────────────────────────────
    app.add_view("/api/ws", WebSocketView)
    app.add_view("/api/stt/stream", SttStreamView)

    # ── Push ────────────────────────────────────────────────────────────
    app.add_view("/api/push/vapid_public_key", PushVapidKeyView)
    app.add_view("/api/push/subscribe", PushSubscribeView)
    app.add_view("/api/push/subscribe/{sub_id}", PushSubscribeView)
    app.add_view("/api/push/subscriptions", PushSubscriptionListView)

    # ── Search ──────────────────────────────────────────────────────────
    app.add_view("/api/search", SearchView)

    # ── Themes ──────────────────────────────────────────────────────────
    app.add_view("/api/theme", HouseholdThemeView)
    spaces.add_view("/api/spaces/{space_id}/theme", SpaceThemeView)

    # ── Storage ─────────────────────────────────────────────────────────
    app.add_view("/api/storage/usage", StorageUsageView)
    app.add_view("/api/admin/storage/quota", StorageQuotaView)

    # ── Household preferences ────────────────────────────────────────────
    app.add_view("/api/household/preferences", HouseholdPreferencesView)
    app.add_view("/api/household/chat", HouseholdChatView)
    app.add_view("/api/household/spaces", HouseholdSpacesView)
    app.add_view("/api/household/zones", HouseholdZonesCollectionView)
    # Before ``{zone_id}`` — the router matches in registration order.
    app.add_view("/api/household/zones/sync", HouseholdZoneSyncView)
    app.add_view("/api/household/zones/{zone_id}", HouseholdZoneDetailView)

    # ── User preferences ─────────────────────────────────────────────────
    app.add_view("/api/me/preferences", MePreferencesView)
    app.add_view("/api/me/space-location-sharing", MeSpaceLocationSharingView)

    # ── Social Home Apps (§SHApps) ────────────────────────────────────────
    # Register literal-segment paths BEFORE ``/api/apps/{app_id}`` so that
    # "catalog" and "updates" are never captured as an app_id.
    app.add_view("/api/apps", AppCollectionView)
    app.add_view("/api/apps/catalog", AppCatalogView)
    app.add_view("/api/apps/updates", AppUpdatesView)
    app.add_view("/api/apps/{app_id}", AppDetailView)
    app.add_view(
        "/api/apps/{app_id}/store",
        AppStoreCollectionView,
        rate_limit=limits.app_store_list,
    )
    app.add_view("/api/apps/{app_id}/uninstall-preview", AppUninstallPreviewView)
    app.add_view(
        "/api/apps/{app_id}/store/{key}", AppStoreItemView, rate_limit=limits.app_store
    )
    app.add_view("/api/apps/{app_id}/runtime", AppRuntimeView)
    public.add_view("/api/apps/{app_id}/bundle/{tail:.*}", AppBundleView)
    app.add_view("/api/apps/{app_id}/update", AppUpdateView)
    app.add_view("/api/apps/{app_id}/requests", AppRequestsView)
    app.add_view("/api/apps/{app_id}/contacts", AppContactsView)
    app.add_view("/api/apps/{app_id}/invitable", AppInvitableView)
    app.add_view("/api/apps/{app_id}/peers", AppPeersView)
    app.add_view("/api/apps/{app_id}/sessions", AppSessionsView)
    app.add_view(
        "/api/apps/{app_id}/sessions/{session_id}/decline", AppSessionDeclineView
    )
    app.add_view(
        "/api/apps/{app_id}/sessions/{session_id}/accept", AppSessionAcceptView
    )
    app.add_view(
        "/api/apps/{app_id}/sessions/{session_id}/cancel", AppSessionCancelView
    )
    app.add_view(
        "/api/apps/{app_id}/sessions/{session_id}/continue", AppSessionContinueView
    )
    app.add_view(
        "/api/apps/{app_id}/messages", AppMessagesView, rate_limit=limits.app_messages
    )
    app.add_view("/api/apps/{app_id}/held", AppHeldView)
    # Group tables (v_76) — the sheet's group mode, the lobby, Needs you.
    app.add_view("/api/apps/{app_id}/groups", AppGroupCollectionView)
    app.add_view("/api/apps/{app_id}/groups/{session_id}", AppGroupDetailView)
    for verb, view in (
        ("join", AppGroupJoinView),
        ("decline", AppGroupDeclineView),
        ("leave", AppGroupLeaveView),
        ("start", AppGroupStartView),
        ("remove", AppGroupRemoveView),
        ("close", AppGroupCloseView),
    ):
        app.add_view(f"/api/apps/{{app_id}}/groups/{{session_id}}/{verb}", view)
    app.add_view(
        "/api/apps/{app_id}/groups/{session_id}/messages",
        AppGroupMessagesView,
        rate_limit=limits.app_messages,
    )
    # App engines at a table (v_78) — one route family, dispatched through
    # the registry (the bridge's engine.<id>.* and the result sheet).
    engine_base = "/api/apps/{app_id}/groups/{session_id}/engines/{engine}"
    app.add_view(engine_base, AppEngineView)
    app.add_view(f"{engine_base}/{{action}}", AppEngineActionView)
    # Games in a space (v_77) — the Games section, the "Open games" strip.
    spaces.add_view("/api/spaces/{space_id}/games", SpaceGamesView)
    spaces.add_view("/api/spaces/{space_id}/games/allowed", SpaceGamesAllowedView)
    spaces.add_view("/api/spaces/{space_id}/games/{session_id}/join", SpaceGameJoinView)
    spaces.add_view(
        "/api/spaces/{space_id}/games/{session_id}/close", SpaceGameCloseView
    )

    # ── Backup (adapter-agnostic) ────────────────────────────────────────
    app.add_view("/api/backup/pre_backup", BackupPreView)
    app.add_view("/api/backup/post_backup", BackupPostView)
    app.add_view("/api/backup/export", BackupExportView)
    app.add_view("/api/backup/import", BackupImportView)
    app.add_view("/api/recovery-kit", RecoveryKitExportView)

    # ── Public spaces ───────────────────────────────────────────────────
    app.add_view("/api/public_spaces", PublicSpaceCollectionView)
    app.add_view("/api/public_spaces/refresh", PublicSpacesRefreshView)
    app.add_view(
        "/api/public_spaces/{space_id}/join-request", PublicSpaceJoinRequestView
    )
    app.add_view(
        "/api/public_spaces/{space_id}/join-preflight", PublicSpaceJoinPreflightView
    )
    app.add_view("/api/public_spaces/{space_id}/ask-admin", PublicSpaceAskAdminView)
    app.add_view("/api/public_spaces/{space_id}/hide", PublicSpaceHideView)
    app.add_view(
        "/api/public_spaces/blocked_instances/{instance_id}",
        PublicSpaceBlockInstanceView,
    )

    # ── Peer-public-space directory (§D1a) ──────────────────────────────
    app.add_view("/api/peer_spaces", PeerSpaceCollectionView)

    # ── Child protection ────────────────────────────────────────────────
    app.add_view("/api/cp/protection", CPProtectionStatusView)
    app.add_view("/api/cp/users/{username}/protection", CPProtectionView)
    app.add_view("/api/cp/users/{minor_id}/guardians", CPGuardiansView)
    app.add_view("/api/cp/users/{minor_id}/guardians/{guardian_id}", CPGuardiansView)
    app.add_view("/api/cp/minors/{minor_id}/blocks/{blocked_id}", CPBlockView)
    app.add_view("/api/cp/minors/{minor_id}/blocks", CPBlockCollectionView)
    app.add_view("/api/cp/minors/{minor_id}/spaces", CPSpaceCollectionView)
    app.add_view("/api/cp/minors/{minor_id}/spaces/{space_id}/kick", CPKickView)
    app.add_view(
        "/api/cp/minors/{minor_id}/conversations", CPConversationCollectionView
    )
    app.add_view("/api/cp/minors/{minor_id}/dm-contacts", CPDmContactCollectionView)
    app.add_view("/api/cp/minors", CPMinorsForGuardianView)
    app.add_view("/api/cp/spaces/{space_id}/age-gate", CPAgeGateView)
    app.add_view("/api/cp/minors/{minor_id}/audit-log", CPAuditLogView)
    app.add_view("/api/cp/minors/{minor_id}/membership-audit", CPMembershipAuditView)

    # ── Polls ───────────────────────────────────────────────────────────
    app.add_view("/api/posts/{id}/poll", PollSummaryView)
    app.add_view("/api/posts/{id}/poll/vote", PollVoteView)
    app.add_view("/api/posts/{id}/poll/close", PollCloseView)
    app.add_view("/api/posts/{id}/schedule-poll", SchedulePollCollectionView)
    app.add_view("/api/schedule-polls/{id}/finalize", SchedulePollFinalizeView)
    app.add_view("/api/schedule-polls/{id}/respond", SchedulePollRespondView)
    app.add_view(
        "/api/schedule-polls/{id}/slots/{slot_id}/response",
        SchedulePollSlotResponseView,
    )
    app.add_view("/api/schedule-polls/{id}/summary", SchedulePollSummaryView)
    # ── Space-scoped polls + schedule polls ────────────────────────────
    spaces.add_view("/api/spaces/{id}/posts/{pid}/poll", SpacePollSummaryView)
    spaces.add_view("/api/spaces/{id}/posts/{pid}/poll/vote", SpacePollVoteView)
    spaces.add_view("/api/spaces/{id}/posts/{pid}/poll/close", SpacePollCloseView)
    spaces.add_view(
        "/api/spaces/{id}/posts/{pid}/schedule-poll", SpaceSchedulePollCollectionView
    )
    spaces.add_view(
        "/api/spaces/{id}/schedule-polls/{pid}/respond", SpaceSchedulePollRespondView
    )
    spaces.add_view(
        "/api/spaces/{id}/schedule-polls/{pid}/slots/{slot_id}/response",
        SpaceSchedulePollSlotResponseView,
    )
    spaces.add_view(
        "/api/spaces/{id}/schedule-polls/{pid}/finalize", SpaceSchedulePollFinalizeView
    )
    spaces.add_view(
        "/api/spaces/{id}/schedule-polls/{pid}/summary", SpaceSchedulePollSummaryView
    )

    # ── Reports (user-filed) ───────────────────────────────────────────
    app.add_view("/api/reports", ReportCollectionView)
    app.add_view("/api/admin/reports", AdminReportCollectionView)
    app.add_view("/api/admin/reports/{id}/resolve", AdminReportResolveView)
    spaces.add_view("/api/spaces/{id}/reports", SpaceReportCollectionView)
    spaces.add_view(
        "/api/spaces/{id}/reports/{report_id}/resolve", SpaceReportResolveView
    )

    # ── HA user sync (admin only — 501 in standalone mode) ────────────
    app.add_view("/api/admin/ha-users", HaUsersCollectionView)
    app.add_view("/api/admin/ha-users/{username}/provision", HaUserProvisionView)

    # ── Calendar export (iCal) ─────────────────────────────────────────
    from .calendar_export import CalendarExportView

    app.add_view("/api/calendar/{calendar_id}/export.ics", CalendarExportView)

    # ── Adapter-provided routes ────────────────────────────────────────
    adapter = app.state.get(K.platform_adapter_key)
    if adapter is not None:
        for path, view_cls in adapter.get_extra_routes():
            app.add_view(path, view_cls)

    for table in (public, spaces, conversations, gallery):
        app.add_routes(table)

    # ── SPA bundle (index.html + assets) ───────────────────────────────
    # Preact SPA in ``client/`` builds into ``socialhome/static/``; the
    # SPA router handles its own in-app routes, so the backend only
    # serves the entry document plus the PWA manifest, service worker,
    # and the hashed asset bundles.
    mount_spa(app)


__all__ = ["setup_routes"]
