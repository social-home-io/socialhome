"""Typed application keys for the application's state.

Using :class:`wirehawk.web.AppKey` instead of bare string keys eliminates
``NotAppKeyWarning`` and gives type checkers visibility into the app dict.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from wirehawk.client import AsyncClient
from wirehawk.web import AppKey

from .config import Config
from .db import AsyncDatabase

if TYPE_CHECKING:  # circular at runtime: services → … → auth → app_keys
    from .repositories.instance_config_repo import AbstractInstanceConfigRepo
    from .services.invite_link_service import InviteLinkService
    from .services.link_preview_service import LinkPreviewService
    from .services.map_tile_service import MapTileService

# ── Core ─────────────────────────────────────────────────────────────────
config_key: AppKey[Config] = AppKey("config")
db_key: AppKey[AsyncDatabase] = AppKey("db")
instance_config_repo_key: AppKey[AbstractInstanceConfigRepo] = AppKey(
    "instance_config_repo"
)
#: Shared HTTP client (wirehawk ``AsyncClient``) used by every HTTP caller in the app
#: (HA adapter, Supervisor client, federation, GFS, standalone push).
#: Created during app startup, closed on cleanup.
http_session_key: AppKey[AsyncClient] = AppKey("http_session")

# ── Federation infrastructure ────────────────────────────────────────────
key_manager_key: AppKey = AppKey("key_manager")
event_bus_key: AppKey = AppKey("event_bus")
federation_service_key: AppKey = AppKey("federation_service")
outbox_processor_key: AppKey = AppKey("outbox_processor")
sync_session_manager_key: AppKey = AppKey("sync_session_manager")
call_signaling_service_key: AppKey = AppKey("call_signaling_service")
call_repo_key: AppKey = AppKey("call_repo")
ws_manager_key: AppKey = AppKey("ws_manager")
push_service_key: AppKey = AppKey("push_service")
push_subscription_repo_key: AppKey = AppKey("push_subscription_repo")
search_service_key: AppKey = AppKey("search_service")
theme_service_key: AppKey = AppKey("theme_service")
space_crypto_service_key: AppKey = AppKey("space_crypto_service")
space_authority_rotation_key: AppKey = AppKey("space_authority_rotation")
pending_decrypts_cache_key: AppKey = AppKey("pending_decrypts_cache")
private_invite_handler_key: AppKey = AppKey("private_invite_handler")
space_membership_handlers_key: AppKey = AppKey("space_membership_handlers")
space_invite_handlers_key: AppKey = AppKey("space_invite_handlers")
calendar_import_service_key: AppKey = AppKey("calendar_import_service")
storage_quota_service_key: AppKey = AppKey("storage_quota_service")
backup_service_key: AppKey = AppKey("backup_service")
recovery_kit_service_key: AppKey = AppKey("recovery_kit_service")
recovery_reconnect_service_key: AppKey = AppKey("recovery_reconnect_service")
i18n_key: AppKey = AppKey("i18n")
idempotency_cache_key: AppKey = AppKey("idempotency_cache")
reconnect_queue_key: AppKey = AppKey("reconnect_queue")
public_space_discovery_key: AppKey = AppKey("public_space_discovery")
peer_space_directory_repo_key: AppKey = AppKey("peer_space_directory_repo")
peer_directory_service_key: AppKey = AppKey("peer_directory_service")
space_listing_counts_service_key: AppKey = AppKey("space_listing_counts_service")
platform_adapter_key: AppKey = AppKey("platform_adapter")
gallery_service_key: AppKey = AppKey("gallery_service")
#: v_80 — the GFS space media cache, household side: the uploader (sender)
#: and the fetcher (reader; ``GET /api/media/{name}`` fetch-on-view).
space_media_gfs_uploader_key: AppKey = AppKey("space_media_gfs_uploader")
space_media_gfs_fetcher_key: AppKey = AppKey("space_media_gfs_fetcher")
#: v_97 — closes idle direct links with households met through a GFS.
seat_link_reaper_key: AppKey = AppKey("seat_link_reaper")
space_media_gfs_responder_key: AppKey = AppKey("space_media_gfs_responder")
#: v_92 — asks the host (then a trusted helper) for a space file this member
#: household misses (``GET /api/media/{name}`` miss, ``SPACE_MEDIA_WANTED``).
space_media_wanted_key: AppKey = AppKey("space_media_wanted")
#: v_92 — answers an inbound ``SPACE_MEDIA_WANTED`` (v_97: a piece too).
space_media_wanted_provider_key: AppKey = AppKey("space_media_wanted_provider")
gallery_repo_key: AppKey = AppKey("gallery_repo")
gallery_on_this_day_service_key: AppKey = AppKey("gallery_on_this_day_service")
gallery_favourites_service_key: AppKey = AppKey("gallery_favourites_service")
gallery_share_service_key: AppKey = AppKey("gallery_share_service")
gallery_search_service_key: AppKey = AppKey("gallery_search_service")
media_transcode_repo_key: AppKey = AppKey("media_transcode_repo")
media_transcode_service_key: AppKey = AppKey("media_transcode_service")
child_protection_service_key: AppKey = AppKey("child_protection_service")
typing_service_key: AppKey = AppKey("typing_service")
preferences_service_key: AppKey = AppKey("preferences_service")
# Household dashboard (own port): settings, cookie auth (last-seen), listener.
dashboard_settings_service_key: AppKey = AppKey("dashboard_settings_service")
dashboard_auth_key: AppKey = AppKey("dashboard_auth")
dashboard_display_service_key: AppKey = AppKey("dashboard_display_service")
dashboard_photo_frame_service_key: AppKey = AppKey("dashboard_photo_frame_service")
dashboard_server_key: AppKey = AppKey("dashboard_server")
dashboard_controller_key: AppKey = AppKey("dashboard_controller")
household_chat_service_key: AppKey = AppKey("household_chat_service")
space_chat_service_key: AppKey = AppKey("space_chat_service")
app_service_key: AppKey = AppKey("app_service")
app_federation_service_key: AppKey = AppKey("app_federation_service")
app_group_service_key: AppKey = AppKey("app_group_service")
app_engine_registry_key: AppKey = AppKey("app_engine_registry")
space_app_table_service_key: AppKey = AppKey("space_app_table_service")
alias_service_key: AppKey = AppKey("alias_service")
alias_resolver_key: AppKey = AppKey("alias_resolver")
person_summary_service_key: AppKey = AppKey("person_summary_service")
data_export_service_key: AppKey = AppKey("data_export_service")
dm_routing_service_key: AppKey = AppKey("dm_routing_service")
federation_inbound_service_key: AppKey = AppKey("federation_inbound_service")
user_move_service_key: AppKey = AppKey("user_move_service")
pairing_relay_queue_key: AppKey = AppKey("pairing_relay_queue")
peer_unpair_service_key: AppKey = AppKey("peer_unpair_service")
pairing_cancel_service_key: AppKey = AppKey("pairing_cancel_service")
space_sync_service_key: AppKey = AppKey("space_sync_service")
space_sync_receiver_key: AppKey = AppKey("space_sync_receiver")
space_sync_scheduler_key: AppKey = AppKey("space_sync_scheduler")
space_sync_resume_key: AppKey = AppKey("space_sync_resume")
space_sync_status_key: AppKey = AppKey("space_sync_status")
sync_page_service_key: AppKey = AppKey("sync_page_service")
dm_history_provider_key: AppKey = AppKey("dm_history_provider")
dm_history_receiver_key: AppKey = AppKey("dm_history_receiver")
dm_history_scheduler_key: AppKey = AppKey("dm_history_scheduler")
report_repo_key: AppKey = AppKey("report_repo")
report_service_key: AppKey = AppKey("report_service")
page_conflict_service_key: AppKey = AppKey("page_conflict_service")
page_proposal_forwarder_key: AppKey = AppKey("page_proposal_forwarder")
space_page_service_key: AppKey = AppKey("space_page_service")
#: The §4.3 space moderation queue (every MODERATED feature, host-local).
space_moderation_service_key: AppKey = AppKey("space_moderation_service")
rate_limiter_key: AppKey = AppKey("rate_limiter")
#: Failures-only throttle for ``/api/auth/token`` and password reset. Set at
#: startup: its known-device cookies are signed with a key from the identity.
login_throttle_key: AppKey = AppKey("login_throttle")
presence_service_key: AppKey = AppKey("presence_service")
online_status_service_key: AppKey = AppKey("online_status_service")
friends_service_key: AppKey = AppKey("friends_service")
space_zone_service_key: AppKey = AppKey("space_zone_service")
space_zone_repo_key: AppKey = AppKey("space_zone_repo")
household_zone_service_key: AppKey = AppKey("household_zone_service")
household_zone_repo_key: AppKey = AppKey("household_zone_repo")
household_zone_sync_key: AppKey = AppKey("household_zone_sync")
#: Admin › Settings › Our home location (set here, or mirrored from HA).
home_location_service_key: AppKey = AppKey("home_location_service")
poll_service_key: AppKey = AppKey("poll_service")
space_poll_service_key: AppKey = AppKey("space_poll_service")
bazaar_service_key: AppKey = AppKey("bazaar_service")
bazaar_thread_service_key: AppKey = AppKey("bazaar_thread_service")
bazaar_faq_service_key: AppKey = AppKey("bazaar_faq_service")
instance_id_key: AppKey[str] = AppKey("instance_id")
instance_signing_key_key: AppKey[bytes] = AppKey("instance_signing_key")
instance_public_key_key: AppKey[bytes] = AppKey("instance_public_key")
#: Per-instance X25519 key-wrap PUBLIC key (raw 32 bytes). Set in
#: ``_on_startup`` from the identity bootstrap; published at GFS
#: registration so a future content-key handoff can seal to us.
instance_keywrap_public_key_key: AppKey[bytes] = AppKey("instance_keywrap_public_key")
#: Ed25519 self-signature (b64url) over the key-wrap pubkey. Set in
#: ``_on_startup``; published at GFS registration so a remote sealer can bind
#: our key-wrap key to our identity end-to-end (``verify_keywrap_binding``).
instance_keywrap_sig_key: AppKey[str] = AppKey("instance_keywrap_sig")
#: HMAC signer for short-lived browser-loaded media URLs (§23.21). Set
#: in ``_on_startup`` once ``identity_seed`` is available; route
#: handlers and the auth strategy read it via ``request.app[…]``.
media_signer_key: AppKey = AppKey("media_signer")
media_ref_guard_key: AppKey = AppKey("media_ref_guard")
#: Map tile proxy (§map). Fetches OSM raster tiles with an identifying
#: ``User-Agent`` the browser cannot send, so the SPA's maps render.
map_tile_service_key: AppKey[MapTileService] = AppKey("map_tile_service")
#: Author-side link preview builder behind the SSRF-guarded fetcher
#: (``POST /api/link-preview`` + post create).
link_preview_service_key: AppKey[LinkPreviewService] = AppKey("link_preview_service")
#: Resolves a GFS invite link to its code (``POST /api/spaces/invite-link``).
invite_link_service_key: AppKey[InviteLinkService] = AppKey("invite_link_service")
ha_bridge_service_key: AppKey = AppKey("ha_bridge_service")
url_update_outbound_key: AppKey = AppKey("url_update_outbound")
capabilities_outbound_key: AppKey = AppKey("capabilities_outbound")
bot_bridge_service_key: AppKey = AppKey("bot_bridge_service")
space_bot_service_key: AppKey = AppKey("space_bot_service")
space_bot_repo_key: AppKey = AppKey("space_bot_repo")
stt_service_key: AppKey = AppKey("stt_service")
setup_service_key: AppKey = AppKey("setup_service")

gfs_connection_service_key: AppKey = AppKey("gfs_connection_service")
gfs_connection_repo_key: AppKey = AppKey("gfs_connection_repo")
#: The owner's choice of GFSs for a global space + the members' signed list.
gfs_server_selection_service_key: AppKey = AppKey("gfs_server_selection_service")
gfs_ws_supervisor_key: AppKey = AppKey("gfs_ws_supervisor")
#: v_97 — the household side of the GFS channel ring (watch, cursors, fetch).
channel_ring_client_key: AppKey = AppKey("channel_ring_client")
#: v_97 — the durable queue of a GFS space's content items (migration 0158).
space_item_outbox_key: AppKey = AppKey("space_item_outbox")
#: v_97 — the space pin fan-out (its 15-minute keepalive).
space_location_outbound_key: AppKey = AppKey("space_location_outbound")
#: v_89 — this household's GFS mailboxes (one per GFS) and member directory.
space_mailbox_service_key: AppKey = AppKey("space_mailbox_service")
space_member_directory_key: AppKey = AppKey("space_member_directory")
#: The inbound leg of the GFS relay (its held-frame drain stops on cleanup).
gfs_relay_inbound_key: AppKey = AppKey("gfs_relay_inbound")
startup_announcer_key: AppKey = AppKey("startup_announcer")
#: v_53 shared-GFS route discovery — ``probe_peer`` after a pairing confirm.
gfs_route_discovery_key: AppKey = AppKey("gfs_route_discovery")
gfs_route_discovery_scheduler_key: AppKey = AppKey("gfs_route_discovery_scheduler")

# ── Services ─────────────────────────────────────────────────────────────
user_service_key: AppKey = AppKey("user_service")
feed_service_key: AppKey = AppKey("feed_service")
space_service_key: AppKey = AppKey("space_service")
space_approval_service_key: AppKey = AppKey("space_approval_service")
notification_service_key: AppKey = AppKey("notification_service")
notification_delivery_key: AppKey = AppKey("notification_delivery")
notification_settings_service_key: AppKey = AppKey("notification_settings_service")
dm_service_key: AppKey = AppKey("dm_service")
corner_service_key: AppKey = AppKey("corner_service")
auto_pair_coordinator_key: AppKey = AppKey("auto_pair_coordinator")
auto_pair_inbox_key: AppKey = AppKey("auto_pair_inbox")
task_service_key: AppKey = AppKey("task_service")
space_task_service_key: AppKey = AppKey("space_task_service")
sticky_service_key: AppKey = AppKey("sticky_service")
timetable_service_key: AppKey = AppKey("timetable_service")
space_timetable_service_key: AppKey = AppKey("space_timetable_service")
space_summary_service_key: AppKey = AppKey("space_summary_service")
calendar_service_key: AppKey = AppKey("calendar_service")
space_cal_service_key: AppKey = AppKey("space_cal_service")
shopping_service_key: AppKey = AppKey("shopping_service")
peer_home_sharing_service_key: AppKey = AppKey("peer_home_sharing_service")
#: v_54 — the per-connection GFS fallback switch (PATCH ``gfs_relay``).
peer_gfs_relay_service_key: AppKey = AppKey("peer_gfs_relay_service")
#: ``USER_UPDATED`` sender — the visible-users re-publish goes through it so
#: the §CP.F2 guardian-block rule holds there too.
profile_federation_outbound_key: AppKey = AppKey("profile_federation_outbound")
#: ``USERS_SYNC`` sender — pair-confirm and fresh-connect roster snapshots
#: (drained at shutdown).
users_sync_outbound_key: AppKey = AppKey("users_sync_outbound")

# ── Repos (exposed for routes / federation / inboxs) ───────────────────
user_repo_key: AppKey = AppKey("user_repo")
password_reset_repo_key: AppKey = AppKey("password_reset_repo")
auth_audit_log_repo_key: AppKey = AppKey("auth_audit_log_repo")
profile_picture_repo_key: AppKey = AppKey("profile_picture_repo")
post_repo_key: AppKey = AppKey("post_repo")
space_repo_key: AppKey = AppKey("space_repo")
space_remote_member_repo_key: AppKey = AppKey("space_remote_member_repo")
#: v_60 — a GFS follower's cache of a space's author profiles.
space_author_profile_repo_key: AppKey = AppKey("space_author_profile_repo")
space_remote_location_repo_key: AppKey = AppKey("space_remote_location_repo")
space_cover_repo_key: AppKey = AppKey("space_cover_repo")
space_icon_repo_key: AppKey = AppKey("space_icon_repo")
notification_repo_key: AppKey = AppKey("notification_repo")
conversation_repo_key: AppKey = AppKey("conversation_repo")
outbox_repo_key: AppKey = AppKey("outbox_repo")
federation_repo_key: AppKey = AppKey("federation_repo")
federation_transport_key: AppKey = AppKey("federation_transport")
peer_user_visibility_repo_key: AppKey = AppKey("peer_user_visibility_repo")
page_repo_key: AppKey = AppKey("page_repo")
sticky_repo_key: AppKey = AppKey("sticky_repo")
bazaar_repo_key: AppKey = AppKey("bazaar_repo")
shopping_repo_key: AppKey = AppKey("shopping_repo")
highlight_repo_key: AppKey = AppKey("highlight_repo")
highlight_service_key: AppKey = AppKey("highlight_service")
highlight_retention_scheduler_key: AppKey = AppKey("highlight_retention_scheduler")
highlight_publication_service_key: AppKey = AppKey("highlight_publication_service")
moment_repo_key: AppKey = AppKey("moment_repo")
moment_service_key: AppKey = AppKey("moment_service")
moment_archive_service_key: AppKey = AppKey("moment_archive_service")
moment_reaction_router_key: AppKey = AppKey("moment_reaction_router")
moment_reaction_counts_key: AppKey = AppKey("moment_reaction_counts")
moment_retention_scheduler_key: AppKey = AppKey("moment_retention_scheduler")
gallery_trash_purge_scheduler_key: AppKey = AppKey("gallery_trash_purge_scheduler")
moment_public_registration_repo_key: AppKey = AppKey("moment_public_registration_repo")
moment_public_follow_repo_key: AppKey = AppKey("moment_public_follow_repo")
moment_public_service_key: AppKey = AppKey("moment_public_service")
#: Per-moment share links for public moments.
moment_public_share_service_key: AppKey = AppKey("moment_public_share_service")
moment_public_outbound_key: AppKey = AppKey("moment_public_outbound")
moment_public_inbound_key: AppKey = AppKey("moment_public_inbound")
household_instance_ban_repo_key: AppKey = AppKey("household_instance_ban_repo")
relay_policy_key: AppKey = AppKey("relay_policy")
