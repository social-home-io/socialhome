"""Typed aiohttp app keys for the GFS process."""

from __future__ import annotations

from typing import TYPE_CHECKING

from aiohttp.web import AppKey
from wirehawk.client import AsyncClient

from ..db import AsyncDatabase
from .admin_service import GfsAdminService
from .channel_ring import GfsChannelRing
from .channels import GfsChannelService
from .cluster import ClusterService
from .cluster_relay import ClusterRelayFanOut
from .config import GfsConfig
from .envelope_relay import GfsEnvelopeRelay
from .fan_out_workers import GfsFanOutWorkers
from .federation import GfsFederationService
from .highlight_publications import HighlightPublicationRegistry
from .invites import GfsInviteService
from .mailbox_tickets import MailboxTicketService
from .mailboxes import GfsMailboxService
from .moment_delete_log import MomentDeleteLog
from .moment_media import GfsMomentMediaStore
from .moment_public_registry import MomentPublicRegistry
from .node_route import MisrouteWarning
from .public_viewer import PublicViewerLinks
from .relay_bridge import RelayBridge
from .repositories import (
    AbstractClusterRepo,
    AbstractGfsAdminRepo,
    AbstractGfsChannelRepo,
    AbstractGfsChannelRingRepo,
    AbstractGfsEnvelopeQueueRepo,
    AbstractGfsFederationRepo,
    AbstractGfsHighlightPublicationRepo,
    AbstractGfsHighlightTokenRepo,
    AbstractGfsInviteRepo,
    AbstractGfsMailboxRepo,
    AbstractGfsMomentFollowRepo,
    AbstractGfsUserPictureRepo,
    AbstractGfsUserRegistrationRepo,
)
from .rtc_transport import GfsRtcSession
from .space_media import GfsSpaceMediaStore
from .space_media_auth import GfsSpaceMediaAuth
from .space_media_on_demand import GfsSpaceMediaOnDemand
from .ws_registry import GfsWebSocketRegistry

if TYPE_CHECKING:
    # ``public`` imports this module, so the resolver type is annotation-only.
    # ``admin`` reads ``gfs_client_ip_key`` off the app, so it imports this
    # module — the auth type stays annotation-only to keep that one-way.
    from .admin import AdminAuth
    from .public import ClientIpResolver, PairingTokenService

gfs_db_key: AppKey[AsyncDatabase] = AppKey("gfs_db")
gfs_config_key: AppKey[GfsConfig] = AppKey("gfs_config")
#: Resolves a request's client IP under the configured trusted-proxy policy.
#: One parsed instance per server — never build one per request.
gfs_client_ip_key: AppKey[ClientIpResolver] = AppKey("gfs_client_ip")
gfs_federation_key: AppKey[GfsFederationService] = AppKey("gfs_federation")
gfs_fed_repo_key: AppKey[AbstractGfsFederationRepo] = AppKey("gfs_fed_repo")
gfs_admin_repo_key: AppKey[AbstractGfsAdminRepo] = AppKey("gfs_admin_repo")
gfs_admin_auth_key: AppKey[AdminAuth] = AppKey("gfs_admin_auth")
#: One-time pairing tokens (``/gfs/register`` / the public pair page).
gfs_token_service_key: AppKey[PairingTokenService] = AppKey("gfs_token_service")
gfs_admin_service_key: AppKey[GfsAdminService] = AppKey("gfs_admin_service")
gfs_cluster_key: AppKey[ClusterService] = AppKey("gfs_cluster")
gfs_cluster_repo_key: AppKey[AbstractClusterRepo] = AppKey("gfs_cluster_repo")
gfs_rtc_key: AppKey[GfsRtcSession] = AppKey("gfs_rtc")
gfs_relay_bridge_key: AppKey[RelayBridge] = AppKey("gfs_relay_bridge")
gfs_misroute_key: AppKey[MisrouteWarning] = AppKey("gfs_misroute")
gfs_cluster_fan_out_key: AppKey[ClusterRelayFanOut] = AppKey("gfs_cluster_fan_out")
gfs_ws_registry_key: AppKey[GfsWebSocketRegistry] = AppKey("gfs_ws_registry")
gfs_http_session_key: AppKey[AsyncClient] = AppKey("gfs_http_session")
gfs_highlight_pub_repo_key: AppKey[AbstractGfsHighlightPublicationRepo] = AppKey(
    "gfs_highlight_pub_repo"
)
gfs_highlight_token_repo_key: AppKey[AbstractGfsHighlightTokenRepo] = AppKey(
    "gfs_highlight_token_repo"
)
gfs_highlight_pub_service_key: AppKey[HighlightPublicationRegistry] = AppKey(
    "gfs_highlight_pub_service"
)
gfs_moment_public_user_repo_key: AppKey[AbstractGfsUserRegistrationRepo] = AppKey(
    "gfs_moment_public_user_repo"
)
gfs_moment_public_follow_repo_key: AppKey[AbstractGfsMomentFollowRepo] = AppKey(
    "gfs_moment_public_follow_repo"
)
gfs_moment_public_registry_key: AppKey[MomentPublicRegistry] = AppKey(
    "gfs_moment_public_registry"
)
gfs_user_picture_repo_key: AppKey[AbstractGfsUserPictureRepo] = AppKey(
    "gfs_user_picture_repo"
)
#: Encrypted public-moment media blobs (v_63).
gfs_moment_media_store_key: AppKey[GfsMomentMediaStore] = AppKey(
    "gfs_moment_media_store"
)
#: Signed public-moment delete certificates, kept 30 days (v_66).
gfs_moment_delete_log_key: AppKey[MomentDeleteLog] = AppKey("gfs_moment_delete_log")
#: The encrypted, short-lived space media cache and who may write to it.
gfs_space_media_store_key: AppKey[GfsSpaceMediaStore] = AppKey("gfs_space_media_store")
gfs_space_media_auth_key: AppKey[GfsSpaceMediaAuth] = AppKey("gfs_space_media_auth")
gfs_space_media_on_demand_key: AppKey[GfsSpaceMediaOnDemand] = AppKey(
    "gfs_space_media_on_demand"
)

#: Store-and-forward queue backing ``POST /gfs/envelope`` (§D2b).
gfs_envelope_queue_repo_key: AppKey[AbstractGfsEnvelopeQueueRepo] = AppKey(
    "gfs_envelope_queue_repo"
)
#: Deliver-or-queue relay for opaque household-to-household envelopes.
gfs_envelope_relay_key: AppKey[GfsEnvelopeRelay] = AppKey("gfs_envelope_relay")
#: Anonymous per-space mailboxes (GFS redesign PR 1): the pinned keys, the
#: register / claim service and the claim sockets (their own registry —
#: never mixed into the identified ``/gfs/ws`` one).
gfs_mailbox_repo_key: AppKey[AbstractGfsMailboxRepo] = AppKey("gfs_mailbox_repo")
gfs_mailbox_service_key: AppKey[GfsMailboxService] = AppKey("gfs_mailbox_service")
gfs_mailbox_tickets_key: AppKey[MailboxTicketService] = AppKey("gfs_mailbox_tickets")
gfs_mailbox_ws_registry_key: AppKey[GfsWebSocketRegistry] = AppKey(
    "gfs_mailbox_ws_registry"
)

#: Bulletin board of owner-minted invite links (§24.8.5).
gfs_invite_repo_key: AppKey[AbstractGfsInviteRepo] = AppKey("gfs_invite_repo")
#: Mint / revoke / look up invite links. The public ``GET /join/{token}`` page
#: reads THROUGH this (never around it into the database) so the "a fetch
#: writes nothing" rule has exactly one place it could be broken.
gfs_invite_service_key: AppKey[GfsInviteService] = AppKey("gfs_invite_service")

#: The background fan-out workers that push accepted channel items.
gfs_fan_out_key: AppKey[GfsFanOutWorkers] = AppKey("gfs_fan_out")

#: Opaque channels (v_51 private, v_96 global): registration, pins, epochs,
#: seats and relay — keyed by a random id, never by a space.
gfs_channel_repo_key: AppKey[AbstractGfsChannelRepo] = AppKey("gfs_channel_repo")
gfs_channel_service_key: AppKey[GfsChannelService] = AppKey("gfs_channel_service")
gfs_channel_ring_key: AppKey[GfsChannelRing] = AppKey("gfs_channel_ring")
gfs_channel_ring_repo_key: AppKey[AbstractGfsChannelRingRepo] = AppKey(
    "gfs_channel_ring_repo"
)

#: Viewer links for the public pages (``/spaces``, ``/join``, ``/moments/{user}``)
#: — ``None`` when they render on this server (:mod:`.public_viewer`).
gfs_public_viewer_key: AppKey[PublicViewerLinks | None] = AppKey("gfs_public_viewer")
