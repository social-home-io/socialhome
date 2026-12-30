"""Route views for the GFS wirehawk application.

Each module groups views by URL concern:

* :mod:`.relay`   — ``/gfs/*`` HTTPS endpoints (register, info, proof,
  report / appeal, the space directory + listing publish, healthz).
* :mod:`.ws`      — ``/gfs/ws`` SH↔GFS WebSocket transport (spec §24.12,
  primary path).
* :mod:`.cluster` — ``/cluster/*`` + admin cluster tab.
* :mod:`.rtc`     — the Ed25519 check of signed household → GFS requests.
* :mod:`.admin`   — ``/admin/api/*`` admin portal JSON routes + static
  index + ``/admin/login`` / ``/admin/logout``.

:func:`register_routes` is the single entry point the GFS app uses to
wire every view onto an :class:`wirehawk.web.Application`.
"""

from __future__ import annotations

from pathlib import Path

from wirehawk import web

from ...domain.gfs_channel import (
    CHANNEL_EPOCH_ROUTE,
    CHANNEL_PUBLISH_ANON_ROUTE,
    CHANNEL_REGISTER_ROUTE,
    CHANNEL_SUBSCRIBE_ROUTE,
    CHANNEL_UNREGISTER_ROUTE,
    CHANNEL_UNSUBSCRIBE_ROUTE,
)
from ...domain.gfs_mailbox import (
    ENVELOPE_MULTI_PATH,
    MAILBOX_REGISTER_ROUTE,
    MAILBOX_TICKETS_ROUTE,
    MAILBOX_UNREGISTER_ROUTE,
    MAILBOX_WS_ROUTE,
)
from ...gfs_proof import PROOF_ROUTE
from .. import admin as admin_mod
from ..link_preview import SPACE_IMAGE_ROUTE
from ..public import handle_invite_page, handle_landing, handle_space_page
from ..route_limits import GfsRouteLimits
from ..viewer_cors import VIEWER_POST, VIEWER_READ
from .admin import (
    AdminAppealCollectionView,
    AdminAppealDecideView,
    AdminAuditView,
    AdminBrandingHeaderImageView,
    AdminBrandingView,
    AdminClientActionView,
    AdminClientCollectionView,
    AdminClusterCollectionView,
    AdminClusterPeerCollectionView,
    AdminClusterPeerDetailView,
    AdminClusterPeerPingView,
    AdminOverviewView,
    AdminPolicyView,
    AdminReportCollectionView,
    AdminReportReviewView,
    AdminSpaceActionView,
    AdminSpaceCollectionView,
    AdminUiIndexView,
    BrandingMediaView,
)
from .channels import (
    ChannelEpochView,
    ChannelPublishAnonView,
    ChannelRegisterView,
    ChannelSubscribeView,
    ChannelUnregisterView,
    ChannelUnsubscribeView,
)
from .cluster import (
    ClusterHealthView,
    ClusterSignalingBeginView,
    ClusterSignalingEndView,
    ClusterSyncView,
)
from .envelope import EnvelopeMultiRelayView, EnvelopeRelayView
from .highlight_rtc import (
    HighlightIceServersView,
    HighlightRelayStreamView,
    HighlightRelayUploadView,
    HighlightRtcAnswerView,
    HighlightRtcAuthorIceView,
    HighlightRtcOfferView,
    HighlightRtcSessionView,
    HighlightRtcViewerIceView,
)
from .highlights import (
    HighlightPublicLandingView,
    HighlightPublishView,
    HighlightTokenMintView,
    HighlightTokenRevokeView,
    HighlightUnpublishView,
)
from .invites import SpaceInviteTokenView, SpaceInviteView
from .mailbox import (
    MailboxRegisterView,
    MailboxTicketsView,
    MailboxUnregisterView,
    MailboxWebSocketView,
)
from .moments_public import (
    GfsMomentCountsView,
    GfsMomentDeleteCertView,
    GfsMomentFollowerStatsView,
    GfsMomentKeyRequestView,
    GfsMomentKeysView,
    GfsMomentMediaDeleteView,
    GfsMomentMediaView,
    GfsMomentPublicDeleteView,
    GfsMomentPublicPublishView,
    GfsMomentReactView,
    GfsMomentSuitesView,
    GfsUserDeregisterView,
    GfsUserDetailHtmlView,
    GfsUserDetailView,
    GfsUserDirectoryHtmlView,
    GfsUserDirectoryView,
    GfsUserFollowView,
    GfsUserPictureView,
    GfsUserRegisterView,
    GfsUserUnfollowView,
)
from .relay import (
    AppealView,
    GfsInfoView,
    GfsProofView,
    HealthzView,
    InstanceUpdateView,
    RegisterView,
    ReportView,
    SignupTokenView,
    SpaceDetailView,
    SpacePublishView,
    SpacesListView,
    SpaceUnpublishView,
)
from .space_media import (
    SPACE_MEDIA_DELETE_ROUTE,
    SPACE_MEDIA_ROUTE,
    GfsMediaDeleteView,
    GfsMediaView,
)
from .space_media_on_demand import (
    SPACE_MEDIA_DECLINE_ROUTE,
    SPACE_MEDIA_SERVE_ROUTE,
    SPACE_MEDIA_WANTED_ROUTE,
    GfsMediaDeclineView,
    GfsMediaServeView,
    GfsMediaWantedView,
)
from .viewer_pages import (
    InvitePageDataView,
    PersonPageDataView,
    SpacePageDataView,
    SpacePageImageView,
)
from .ws import GfsWebSocketView


def register_routes(
    app: web.Application,
    *,
    limits: GfsRouteLimits,
    admin_ui_dir: Path,
    public_static_dir: Path | None = None,
) -> None:
    """Mount every GFS view onto *app*.

    Accepts ``admin_ui_dir`` for the admin-static mount and the optional
    ``public_static_dir`` that holds the §highlights_public viewer
    bundle. Tests pass ``None`` for the static dir when they don't
    care about the public landing JS.
    """
    # Pairing handshake (spec §24.12 — the only HTTPS hop in the
    # primary flow; everything afterwards rides the WebSocket below).
    # ``/gfs/info`` is the public-key descriptor HFS clients fetch after
    # scanning the QR (which only ships ``{base_url, token}``); they
    # then POST to ``/gfs/register`` with ``{token, instance_id,
    # public_key}``.
    app.router.add_view("/gfs/info", GfsInfoView)
    app.router.add_view("/gfs/register", RegisterView, rate_limit=limits.register)
    # Proof of possession: the GFS signs a household's fresh nonce, bound to
    # its own base_url, so a host replaying ``/gfs/info`` elsewhere can't pass
    # for it. Unauthenticated, identity-free, rate-limited per IP.
    app.router.add_view(PROOF_ROUTE, GfsProofView, rate_limit=limits.proof)
    # Open sign-up (operator opt-in): a fresh pairing token over JSON, so
    # household onboarding can connect without scanning the QR code.
    app.router.add_view("/gfs/signup-token", SignupTokenView, rate_limit=limits.signup)
    # Signed self-service rename for an already-registered instance — the
    # pairing token is single-use, so re-registering to change the name
    # isn't possible (verify-then-mutate against the registered pubkey).
    app.router.add_view("/gfs/instance", InstanceUpdateView)

    # Persistent SH↔GFS WebSocket — primary transport (spec §24.12).
    app.router.add_view("/gfs/ws", GfsWebSocketView)

    # Opaque household-to-household relay (§D2b invite bootstrap). Anonymous
    # by design: the body names only the recipient, the payload is sealed
    # end-to-end, and every well-formed request gets the same 202.
    app.router.add_view("/gfs/envelope", EnvelopeRelayView, rate_limit=limits.envelope)
    # ONE sealed frame for many mailboxes (v_91): the body is stored once and
    # pushed byte-identical to each; the same uniform 202.
    app.router.add_view(
        ENVELOPE_MULTI_PATH, EnvelopeMultiRelayView, rate_limit=limits.envelope_multi
    )
    # Anonymous per-space mailboxes (GFS redesign PR 1): register a mailbox
    # key with proof of possession, claim its frames on a socket of its own.
    app.router.add_view(
        MAILBOX_REGISTER_ROUTE, MailboxRegisterView, rate_limit=limits.mailbox_register
    )
    app.router.add_view(
        MAILBOX_WS_ROUTE, MailboxWebSocketView, rate_limit=limits.mailbox_claim
    )
    # Drop a mailbox when the household leaves its space (redesign PR 2):
    # signed by the mailbox key, the same answer whatever happened.
    app.router.add_view(
        MAILBOX_UNREGISTER_ROUTE,
        MailboxUnregisterView,
        rate_limit=limits.mailbox_unregister,
    )
    # A registered household's daily batch of anonymous registration
    # tickets (Privacy Pass): signed by the household, blind-signed here.
    app.router.add_view(
        MAILBOX_TICKETS_ROUTE, MailboxTicketsView, rate_limit=limits.mailbox_tickets
    )
    # The encrypted, short-lived space media cache: ONE scope-free path —
    # upload (PUT) and fetch (GET) by address, and a delete. The scope (a
    # space's opaque channel) rides only inside the signed claim / delete
    # body, never in the URL.
    app.router.add_view(SPACE_MEDIA_ROUTE, GfsMediaView)
    # The upload alone is limited, not the fetch: a CDN serves most of those.
    app.add_route(
        "PUT", SPACE_MEDIA_ROUTE, GfsMediaView, rate_limit=limits.space_media_writes
    )
    app.router.add_view(
        SPACE_MEDIA_DELETE_ROUTE,
        GfsMediaDeleteView,
        rate_limit=limits.space_media_writes,
    )
    # v_83 — on demand: a reader asks for a blob it missed (scope in the
    # body); the asked holder serves it to a ticket naming this node (the
    # balancer routes it here, like a highlight relay) or declines.
    app.router.add_view(
        SPACE_MEDIA_WANTED_ROUTE,
        GfsMediaWantedView,
        rate_limit=limits.space_media_wanted,
    )
    app.router.add_view(SPACE_MEDIA_SERVE_ROUTE, GfsMediaServeView)
    app.router.add_view(SPACE_MEDIA_DECLINE_ROUTE, GfsMediaDeclineView)
    # Opaque channels (v_51 private, v_96 global) — every id in the body.
    channels = web.RouteTableDef(rate_limit=limits.channels)
    channels.add_view(CHANNEL_REGISTER_ROUTE, ChannelRegisterView)
    channels.add_view(CHANNEL_EPOCH_ROUTE, ChannelEpochView)
    channels.add_view(CHANNEL_UNREGISTER_ROUTE, ChannelUnregisterView)
    channels.add_view(CHANNEL_SUBSCRIBE_ROUTE, ChannelSubscribeView)
    channels.add_view(CHANNEL_UNSUBSCRIBE_ROUTE, ChannelUnsubscribeView)
    channels.add_view(CHANNEL_PUBLISH_ANON_ROUTE, ChannelPublishAnonView)
    app.add_routes(channels)
    app.router.add_view("/gfs/report", ReportView)
    app.router.add_view("/gfs/appeal", AppealView)
    app.router.add_view("/gfs/spaces", SpacesListView)
    app.router.add_view("/gfs/spaces/{space_id}", SpaceDetailView)
    app.router.add_view("/gfs/spaces/{space_id}/publish", SpacePublishView)
    app.router.add_view("/gfs/spaces/{space_id}/unpublish", SpaceUnpublishView)
    # Owner-minted invite links (§24.8.5). The mint/revoke pair is signed by
    # the owning household; the public half is ``GET /join/{gfs_token}``
    # below.
    app.router.add_view("/gfs/spaces/{space_id}/invite", SpaceInviteView)
    app.router.add_view(
        "/gfs/spaces/{space_id}/invite/{gfs_token}",
        SpaceInviteTokenView,
    )
    app.router.add_view("/healthz", HealthzView)

    # Public SSR pages (spec §24.7 / §24.8) — staying procedural since
    # they only implement GET and need no auth / body parsing.
    app.add_route("GET", "/", handle_landing, rate_limit=limits.pages)
    app.add_route("GET", "/spaces/{slug}", handle_space_page, rate_limit=limits.pages)
    app.add_route(
        "GET", "/join/{gfs_token}", handle_invite_page, rate_limit=limits.pages
    )
    # Their content as JSON for the pinned viewer (``..public_viewer``), which
    # the pages above redirect to when one is configured. Anonymous,
    # cross-origin (``..viewer_cors``), rate limited with the pages.
    app.router.add_view(
        "/gfs/pages/spaces/{space_id}",
        SpacePageDataView,
        cors=VIEWER_READ,
        rate_limit=limits.viewer_pages,
    )
    app.router.add_view(
        SPACE_IMAGE_ROUTE, SpacePageImageView, rate_limit=limits.viewer_pages
    )
    app.router.add_view(
        "/gfs/pages/invite",
        InvitePageDataView,
        rate_limit=limits.viewer_pages,
        cors=VIEWER_POST,
        cross_site=web.CrossSite.ALLOW,
    )
    app.router.add_view(
        "/gfs/pages/people/{user_id}",
        PersonPageDataView,
        cors=VIEWER_READ,
        rate_limit=limits.viewer_pages,
    )

    # Cluster (spec §24.10).
    app.router.add_view("/cluster/sync", ClusterSyncView)
    app.router.add_view("/cluster/health", ClusterHealthView)
    # Spec §24.10.7 — round-robin sync-signaling node selection.
    app.router.add_view(
        "/cluster/signaling-session",
        ClusterSignalingBeginView,
    )
    app.router.add_view(
        "/cluster/signaling-session/release",
        ClusterSignalingEndView,
    )

    # Public highlight publications (§highlights_public). Signed wire endpoints
    # for author SH instances; the public landing is anonymous.
    app.router.add_view(
        "/gfs/highlights/{highlight_id}/publish",
        HighlightPublishView,
    )
    app.router.add_view(
        "/gfs/highlights/{highlight_id}/tokens",
        HighlightTokenMintView,
    )
    app.router.add_view(
        "/gfs/highlight_tokens/{token}/revoke",
        HighlightTokenRevokeView,
    )
    app.router.add_view(
        "/gfs/highlights/{highlight_id}/unpublish",
        HighlightUnpublishView,
    )
    app.router.add_view(
        "/highlight/{instance_id}/{highlight_id}/{token}",
        HighlightPublicLandingView,
        rate_limit=limits.pages,
    )

    # Public-viewer signalling for the public-highlight flow. The offer
    # endpoint is anonymous (token-gated); the answer endpoints are
    # Ed25519-signed by the author SH (``routes.rtc._rtc_authenticate``).
    app.router.add_view(
        "/gfs/highlights/ice-servers",
        HighlightIceServersView,
        cors=VIEWER_READ,
        rate_limit=limits.ice_servers,
    )
    app.router.add_view(
        "/gfs/highlight_rtc/offer",
        HighlightRtcOfferView,
        rate_limit=limits.public_rtc,
        cors=VIEWER_POST,
        cross_site=web.CrossSite.ALLOW,
    )
    app.router.add_view(
        "/gfs/highlight_rtc/session/{session_id}",
        HighlightRtcSessionView,
        cors=VIEWER_READ,
    )
    app.router.add_view(
        "/gfs/highlight_rtc/ice/viewer",
        HighlightRtcViewerIceView,
        cors=VIEWER_POST,
        cross_site=web.CrossSite.ALLOW,
    )
    app.router.add_view("/gfs/highlight_rtc/answer", HighlightRtcAnswerView)
    app.router.add_view("/gfs/highlight_rtc/ice/author", HighlightRtcAuthorIceView)
    # GFS-relay fallback: anon guest stream (token-gated) + signed author upload.
    app.router.add_view(
        "/gfs/highlight_rtc/relay/{instance_id}/{highlight_id}",
        HighlightRelayStreamView,
        rate_limit=limits.public_rtc,
        cors=VIEWER_READ,
    )
    app.router.add_view(
        "/gfs/highlight_rtc/relay-stream/{relay_id}",
        HighlightRelayUploadView,
    )

    # Public Momentum (§Momentum-public). Signed wire endpoints for
    # registration / follow + unsigned discovery for households. The
    # whole surface lives under ``/gfs/moments/*`` so the public
    # Momentum feature is one namespace on the wire.
    app.router.add_view("/gfs/moments/users/register", GfsUserRegisterView)
    app.router.add_view(
        "/gfs/moments/users/{user_id}/deregister", GfsUserDeregisterView
    )
    app.router.add_view("/gfs/moments/users/{user_id}/follow", GfsUserFollowView)
    app.router.add_view("/gfs/moments/users/{user_id}/unfollow", GfsUserUnfollowView)
    app.router.add_view("/gfs/moments/publish", GfsMomentPublicPublishView)
    app.router.add_view("/gfs/moments/delete", GfsMomentPublicDeleteView)
    app.router.add_view("/gfs/moments/delete_cert", GfsMomentDeleteCertView)
    # v_62 — sealed moment keys, routed to the one follower each names.
    app.router.add_view("/gfs/moments/keys", GfsMomentKeysView)
    # v_63 — encrypted moment media, content-addressed.
    app.router.add_view("/gfs/moments/media/{blob_id}", GfsMomentMediaView)
    app.router.add_view("/gfs/moments/media/{blob_id}/delete", GfsMomentMediaDeleteView)
    app.router.add_view("/gfs/moments/suites", GfsMomentSuitesView)
    app.router.add_view(
        "/gfs/moments/users/{user_id}/key_request", GfsMomentKeyRequestView
    )
    # v_68 — a follower household's sealed reaction, to the author only.
    app.router.add_view("/gfs/moments/users/{user_id}/react", GfsMomentReactView)
    # v_69 — an author household's encrypted reaction totals, live only.
    app.router.add_view("/gfs/moments/counts", GfsMomentCountsView)
    app.router.add_view(
        "/gfs/moments/users/{user_id}/follower_stats", GfsMomentFollowerStatsView
    )
    app.router.add_view("/gfs/moments/users/{user_id}/picture", GfsUserPictureView)
    app.router.add_view("/gfs/moments/users", GfsUserDirectoryView)
    app.router.add_view("/gfs/moments/users/{user_id}", GfsUserDetailView)
    app.router.add_view("/moments", GfsUserDirectoryHtmlView)
    app.router.add_view("/moments/{user_id}", GfsUserDetailHtmlView)

    # Admin portal — login/logout stay as module-level functions in
    # ``global_server.admin`` since they wire cookie lifecycle.
    app.add_route("POST", "/admin/login", admin_mod.handle_login)
    app.add_route("POST", "/admin/logout", admin_mod.handle_logout)

    # Admin static UI.
    app.router.add_view("/admin", AdminUiIndexView)
    if admin_ui_dir.is_dir():
        # No directory index: a directory path is a 404.
        app.add_static("/admin/static/", admin_ui_dir, index=None)
    # Branding images only — top-level files of ``media/``, one segment, no
    # dot-file. Never a static mount of the dir: blobs live beside it.
    app.router.add_view("/media/{name}", BrandingMediaView)
    if public_static_dir is not None and public_static_dir.is_dir():
        # Hosts the vanilla-JS public-viewer bundle for §highlights_public.
        # The landing page references ``/static/highlight_public_viewer.js``.
        app.add_static("/static/", public_static_dir, index=None)

    # Admin JSON API: each route asks for the operator's session.
    admin = web.RouteTableDef(auth=admin_mod.ADMIN_AUTH)
    admin.add_view("/admin/api/overview", AdminOverviewView)
    admin.add_view("/admin/api/clients", AdminClientCollectionView)
    admin.add_view(
        "/admin/api/clients/{instance_id}/{action}",
        AdminClientActionView,
    )
    admin.add_view("/admin/api/spaces", AdminSpaceCollectionView)
    admin.add_view(
        "/admin/api/spaces/{space_id}/{action}",
        AdminSpaceActionView,
    )
    admin.add_view("/admin/api/policy", AdminPolicyView)
    admin.add_view("/admin/api/branding", AdminBrandingView)
    admin.add_view(
        "/admin/api/branding/header-image",
        AdminBrandingHeaderImageView,
    )
    admin.add_view("/admin/api/reports", AdminReportCollectionView)
    admin.add_view(
        "/admin/api/reports/{report_id}/review",
        AdminReportReviewView,
    )
    admin.add_view("/admin/api/appeals", AdminAppealCollectionView)
    admin.add_view(
        "/admin/api/appeals/{appeal_id}/decide",
        AdminAppealDecideView,
    )
    admin.add_view("/admin/api/audit", AdminAuditView)

    admin.add_view("/admin/api/cluster", AdminClusterCollectionView)
    admin.add_view(
        "/admin/api/cluster/peers",
        AdminClusterPeerCollectionView,
    )
    admin.add_view(
        "/admin/api/cluster/peers/{node_id}",
        AdminClusterPeerDetailView,
    )
    admin.add_view(
        "/admin/api/cluster/peers/{node_id}/ping",
        AdminClusterPeerPingView,
    )
    app.add_routes(admin)


__all__ = ["register_routes"]
