"""Federation domain types (§4.1 / §11 / §24).

Only pure dataclasses and enums live here — no I/O, no service logic.

The :class:`FederationEventType` enum is the wire vocabulary. Adding a new
event type is a protocol change and must be done with care.
"""

from __future__ import annotations

import enum
from dataclasses import dataclass, field

from .errors import CodedError
from .federation_capabilities import FederationCapability

# ─── Event type vocabulary (§24.11) ───────────────────────────────────────


class FederationEventType(str, enum.Enum):
    """All federation event types exchanged between instances.

    Values are the literal strings used on the wire. The ``str`` mixin means
    ``FederationEventType.FOO == "foo"`` evaluates true, which simplifies
    JSON parsing.
    """

    # ── Pairing ──
    PAIRING_INTRO = "pairing_intro"
    PAIRING_INTRO_RELAY = "pairing_intro_relay"
    PAIRING_INTRO_AUTO = "pairing_intro_auto"
    PAIRING_INTRO_AUTO_ACK = "pairing_intro_auto_ack"
    #: Fan-out at startup (and after the advertised capability set
    #: changes) — carries ``{proto_version, features}`` so peers can
    #: gate optional fields per receiver. See
    #: :mod:`socialhome.domain.federation_capabilities`.
    INSTANCE_CAPABILITIES_UPDATED = "instance_capabilities_updated"
    #: §319.6 — a peer asks us to re-broadcast state for a named scope
    #: (``capabilities`` / ``space:<id>`` / ``calendar:<id>``). The handler
    #: dispatches the scope and re-sends to the requester; space / calendar
    #: scopes are membership-gated. Capability-gated on
    #: :data:`FederationCapability.MIN_FOR_INSTANCE_RESYNC` (v_19).
    INSTANCE_RESYNC_REQUEST = "instance_resync_request"
    #: ``C → B`` carrying the same ack body as ``PAIRING_INTRO_AUTO_ACK``.
    #: B then forwards as ``PAIRING_INTRO_AUTO_ACK`` to A. Required because
    #: A has no confirmed pairing with C yet, so a direct C→A envelope
    #: would fail the inbound pipeline's signature check (the
    #: PENDING_SENT row A holds for C has no identity key on it).
    PAIRING_INTRO_AUTO_ACK_VIA = "pairing_intro_auto_ack_via"
    PAIRING_ACCEPT = "pairing_accept"
    PAIRING_CONFIRM = "pairing_confirm"
    #: §11 bootstrap handshake carried on the federation inbox URL
    #: instead of a dedicated REST route. Plaintext, Ed25519-signed body
    #: (TOFU on identity_pk + SAS round-trip). The receiving inbox view
    #: dispatches these short of the §24.11 pipeline because the
    #: ``RemoteInstance`` lookup that the pipeline assumes hasn't
    #: happened yet — the pair is being created by this message.
    PAIRING_PEER_ACCEPT = "pairing_peer_accept"
    PAIRING_PEER_CONFIRM = "pairing_peer_confirm"
    PAIRING_ABORT = "pairing_abort"
    UNPAIR = "unpair"
    URL_UPDATED = "url_updated"
    #: v_53 — shared-GFS route discovery for the paired relay fallback
    #: (``docs/protocol/gfs-relay.md``). A household sends one probe
    #: through EACH of its own connection servers; the peer receives it
    #: only through the ones it shares, and answers with
    #: :attr:`GFS_RELAY_PROBE_ACK` through that same server. Both payloads
    #: are ``{nonce}`` only, inside the encrypted payload — never a server
    #: URL, server id or connection id. Paired (``manual``) peers only:
    #: deliberately absent from :data:`SPACE_SESSION_ALLOWED_EVENT_TYPES`.
    GFS_RELAY_PROBE = "gfs_relay_probe"
    GFS_RELAY_PROBE_ACK = "gfs_relay_probe_ack"
    #: Sent on startup when the local HA-sourced home GPS coordinates
    #: change vs. the previously-stored value, and on first boot of
    #: a fresh instance. Payload: ``{"latitude": float, "longitude":
    #: float}`` — the ~3 km grid-cell centre (``coarse_home_for_peer``),
    #: never the 4 dp home; both null revokes. Confirmed peers update
    #: their :class:`RemoteInstance.home_lat` / ``home_lon`` columns
    #: so the SPA's federation map renders the move.
    LOCAL_HOME_LOCATION_CHANGED = "local_home_location_changed"

    # ── User sync ──
    USERS_SYNC = "users_sync"
    USER_UPDATED = "user_updated"
    USER_REMOVED = "user_removed"
    USER_STATUS_UPDATED = "user_status_updated"
    USER_MOVED = "user_moved"
    USER_IDENTITY_RESOLVE = "user_identity_resolve"

    # ── Space structural ──
    SPACE_CREATED = "space_created"
    SPACE_AGE_GATE_UPDATED = "space_age_gate_updated"
    SPACE_CONFIG_CHANGED = "space_config_changed"
    SPACE_CONFIG_CATCH_UP = "space_config_catch_up"
    SPACE_DISSOLVED = "space_dissolved"
    SPACE_INSTANCE_LEFT = "space_instance_left"
    SPACE_MEMBER_JOINED = "space_member_joined"
    SPACE_MEMBER_LEFT = "space_member_left"
    #: v_32 — the host's whole roster for one space in one event: a list
    #: of individually authority-signed ``SPACE_MEMBER_JOINED`` /
    #: ``SPACE_MEMBER_LEFT`` payloads, merged like live roster gossip.
    SPACE_ROSTER_SNAPSHOT = "space_roster_snapshot"
    SPACE_MEMBER_BANNED = "space_member_banned"
    SPACE_MEMBER_UNBANNED = "space_member_unbanned"
    #: Host promoted / demoted a member's role (#114). Broadcasts to
    #: every member household so every household's view of the
    #: roster stays in sync. v_8+.
    SPACE_MEMBER_ROLE_CHANGED = "space_member_role_changed"
    #: Cross-household admin command — remote admin on household A
    #: requests the host to kick a member (#114 phase 2, v_9+). The
    #: host validates the actor's role in ``space_remote_members.role``
    #: before dispatching. Payload carries actor identity + target.
    SPACE_REMOTE_ADMIN_KICK = "space_remote_admin_kick"
    #: Generic cross-household admin action (v_15+). A remote admin
    #: requests the host to run an admin-level mutation (config edit,
    #: ban / unban, archive / unarchive). The host re-validates the
    #: actor's ``space_remote_members.role`` and runs the real host
    #: method as the owner; the result federates back via the normal
    #: outbounds. Payload carries actor identity + ``action`` + ``params``.
    #: Generalises ``SPACE_REMOTE_ADMIN_KICK`` (kept for back-compat).
    SPACE_REMOTE_ADMIN_ACTION = "space_remote_admin_action"
    #: Host → member household: the answer to a forwarded invite-link
    #: request (``SPACE_REMOTE_ADMIN_ACTION`` ``create_invite_link`` /
    #: ``list_invite_links`` / ``revoke_invite_link``, v_52) —
    #: ``{space_id, request_nonce}`` plus ``link`` / ``links`` / ``revoked``,
    #: or ``error``.
    #: See :mod:`socialhome.federation.invite_link_forward`.
    SPACE_INVITE_LINK_FORWARD_RESULT = "space_invite_link_forward_result"
    #: Host → admin households: mirror of an open / resolved critical-action
    #: approval proposal + its tally (v_16+). Lets a remote admin's SPA
    #: render the pending dissolve / publication-tier change and vote. The
    #: payload carries the SPA-facing proposal view. Members that don't
    #: support it simply don't show the pending UI.
    SPACE_ADMIN_PROPOSAL_UPDATED = "space_admin_proposal_updated"

    # ── Space invitations / join requests ──
    SPACE_INVITE = "space_invite"
    SPACE_INVITE_VIA = "space_invite_via"
    SPACE_ACCEPT = "space_accept"
    SPACE_JOIN_REQUEST = "space_join_request"
    SPACE_JOIN_REQUEST_VIA = "space_join_request_via"
    SPACE_JOIN_REQUEST_REPLY_VIA = "space_join_request_reply_via"
    SPACE_JOIN_REQUEST_APPROVED = "space_join_request_approved"
    SPACE_JOIN_REQUEST_DENIED = "space_join_request_denied"
    SPACE_JOIN_REQUEST_EXPIRED = "space_join_request_expired"
    SPACE_JOIN_REQUEST_WITHDRAWN = "space_join_request_withdrawn"
    # ── Token-based invite redeem (receiver-initiated, no admin
    # approval — the token IS the approval). Mirrors
    # ``SPACE_JOIN_REQUEST`` but for the open-invite token-paste
    # flow surfaced by the SPA's "Join with invite code" card. ──
    SPACE_INVITE_TOKEN_REDEEM = "space_invite_token_redeem"
    SPACE_INVITE_TOKEN_REDEEM_ACK = "space_invite_token_redeem_ack"
    SPACE_INVITE_TOKEN_REDEEM_DENY = "space_invite_token_redeem_deny"
    # ── §D2b invite-link bootstrap redeem (v_29) ──
    #
    # Same intent as the three above, but between households with **no**
    # pre-existing relationship: no confirmed pair, no mesh route, no
    # address. The body is sealed to the counterpart's published
    # key-wrap key and relayed by instance id through a connection
    # server, so these never ride an encrypted federation envelope and
    # never reach the §24.11 pipeline — they are dispatched ahead of it
    # exactly like the §11 pairing bootstrap. The values below are the
    # inner ``kind`` discriminators inside the sealed blob (see
    # ``socialhome.federation.invite_bootstrap``).
    SPACE_INVITE_BOOTSTRAP_REDEEM = "space_invite_bootstrap_redeem"
    SPACE_INVITE_BOOTSTRAP_REDEEM_ACK = "space_invite_bootstrap_redeem_ack"
    SPACE_INVITE_BOOTSTRAP_REDEEM_DENY = "space_invite_bootstrap_redeem_deny"
    # The same sealed relay leg for an "Ask to join" on a global space found
    # in a GFS directory, from a household not paired with its host (v_84,
    # ``socialhome.federation.gfs_join_request``): the request (applicant →
    # host) and, later, the host's answer (approved, carrying a single-use
    # invite token the applicant redeems over the §D2b bootstrap leg; or
    # denied).
    SPACE_JOIN_REQUEST_BOOTSTRAP = "space_join_request_bootstrap"
    SPACE_JOIN_REQUEST_BOOTSTRAP_ANSWER = "space_join_request_bootstrap_answer"
    # ── Federation mesh routing (v_6 PR 2) ──
    #
    # Generic source-routed envelope. Wraps **any** inner
    # FederationEventType for multi-hop forwarding through a chain of
    # confirmed peers when the origin isn't directly paired with the
    # target. One envelope shape for every flow — invite redeem, space
    # posts, comments, future events — so adding mesh-aware support
    # for a new event type doesn't need a new wire definition. Payload:
    # ``{route_id, path, position, inner_event_type, inner_payload}``.
    # Each hop:
    #
    # * drops if ``route_id`` seen recently (loop prevention);
    # * drops if self appears in ``path`` past current position (cycle);
    # * if next hop in ``path`` after ``position`` is self → unwrap,
    #   dispatch the inner event tagged with ``origin_instance_id =
    #   path[0]``;
    # * else forward to ``path[position+1]`` with position bumped.
    #
    # The response (ACK / DENY for redeems, future per-handler results
    # for other flows) wraps in a new SPACE_ROUTED with the reverse
    # path so both directions use one envelope.
    SPACE_ROUTED = "space_routed"
    # Route discovery — origin probes the federation graph for a
    # path to a target that isn't a direct peer. Loop prevention:
    # drop on seen request_id, drop if self is in ``hops_traversed``.
    # Response routes back along the same chain via cached
    # ``{request_id: caller_instance_id}`` (TTL ~60 s).
    SPACE_FIND_ROUTE = "space_find_route"
    SPACE_ROUTE_FOUND = "space_route_found"
    # Route-stale nack — target signals "no cached eph priv for this
    # pub" back along the reverse path so the origin invalidates its
    # cached route and retransmits once, instead of sealing under a
    # dead key until ``ROUTE_CACHE_TTL_S`` expires.
    SPACE_ROUTE_STALE = "space_route_stale"

    # ── Space content ──
    SPACE_POST_CREATED = "space_post_created"
    SPACE_POST_UPDATED = "space_post_updated"
    SPACE_POST_DELETED = "space_post_deleted"
    #: Inline-ship the WebP / WebM / file bytes that ``SPACE_POST_CREATED``
    #: referenced by URL. Without this companion event, a remote
    #: member's SPA renders ``<img src="api/media/foo.webp">`` against
    #: their OWN base href, which has no file → broken image. The
    #: receiver persists the bytes to their local ``media_path``
    #: under the same filename so the existing relative URL resolves.
    SPACE_MEDIA_BLOB = "space_media_blob"
    #: v_92 — a member household asks ONE provider (the space's host, then a
    #: trusted admin / moderator household) for files of live items it holds
    #: but whose bytes never reached it: ``{space_id, files: [{item, name}]}``
    #: (≤ 50 entries; ``name`` is the ``sc-`` content name). The answer is
    #: ordinary ``SPACE_MEDIA_BLOB`` pushes (``services/space_media_wanted``).
    SPACE_MEDIA_WANTED = "space_media_wanted"
    #: v_98 — two member households of a space that reach each other only
    #: over the mesh seat each other on demand (``federation/mesh_seat``):
    #: ``{space_id, card, nonce}`` and the answer ``{space_id, card, nonce,
    #: answer: true}``, all inside the payload. Travels ONLY as a
    #: ``SPACE_ROUTED`` inner (origin-signed, sealed end to end); ``card``
    #: is the household's own member card (v_89).
    SPACE_SEAT_CARD = "space_seat_card"
    #: v_93 — a member's reaction on a space post, added or removed, to
    #: every member household: ``{space_id, post_id, user_id, emoji, action:
    #: "add" | "remove", at}`` (all inside the encrypted payload). ``at`` is
    #: the reactor's action time; a receiver applies it only when newer than
    #: the stamp it holds for that (post, user, emoji)
    #: (``space_posts.reaction_stamps_json``), so apply is order-independent
    #: and a late add never brings back a removed reaction. The reactor is
    #: seated on the sender. See ``docs/protocol/spaces.md``.
    SPACE_POST_REACTION = "space_post_reaction"
    SPACE_COMMENT_CREATED = "space_comment_created"
    SPACE_COMMENT_UPDATED = "space_comment_updated"
    SPACE_COMMENT_DELETED = "space_comment_deleted"
    SPACE_MEMBER_PROFILE_UPDATED = "space_member_profile_updated"
    SPACE_PAGE_CREATED = "space_page_created"
    SPACE_PAGE_UPDATED = "space_page_updated"
    SPACE_PAGE_DELETED = "space_page_deleted"
    SPACE_TASK_CREATED = "space_task_created"
    SPACE_TASK_UPDATED = "space_task_updated"
    SPACE_TASK_DELETED = "space_task_deleted"
    #: v_40 — a space task list's lifecycle (create / rename / delete), so a
    #: member household holds the list its tasks are filed under.
    SPACE_TASK_LIST_CREATED = "space_task_list_created"
    SPACE_TASK_LIST_UPDATED = "space_task_list_updated"
    SPACE_TASK_LIST_DELETED = "space_task_list_deleted"
    SPACE_POLL_CREATED = "space_poll_created"
    SPACE_POLL_VOTE_CAST = "space_poll_vote_cast"
    SPACE_POLL_CLOSED = "space_poll_closed"
    SPACE_STICKY_CREATED = "space_sticky_created"
    SPACE_STICKY_UPDATED = "space_sticky_updated"
    SPACE_STICKY_DELETED = "space_sticky_deleted"
    SPACE_CALENDAR_EVENT_CREATED = "space_calendar_event_created"
    SPACE_CALENDAR_EVENT_UPDATED = "space_calendar_event_updated"
    SPACE_CALENDAR_EVENT_DELETED = "space_calendar_event_deleted"
    # Per-(event, user, occurrence) RSVP propagation. Out-of-order
    # arrivals (RSVP before its event) buffer in pending_federated_rsvps
    # and flush on event arrival.
    SPACE_RSVP_UPDATED = "space_rsvp_updated"
    SPACE_RSVP_DELETED = "space_rsvp_deleted"
    # Personal calendar federation (§23.60). Cross-household invites
    # land on the recipient's personal calendar with origin='remote_invite'.
    # Local household members are NOT invited — coordinating with a
    # household member is done by writing directly to their calendar.
    # Only confirmed paired-instance users appear in the invite picker.
    PERSONAL_CALENDAR_EVENT_CREATED = "personal_calendar_event_created"
    PERSONAL_CALENDAR_EVENT_UPDATED = "personal_calendar_event_updated"
    PERSONAL_CALENDAR_EVENT_DELETED = "personal_calendar_event_deleted"
    PERSONAL_CALENDAR_RSVP_UPDATED = "personal_calendar_rsvp_updated"
    PERSONAL_CALENDAR_RSVP_DELETED = "personal_calendar_rsvp_deleted"
    #: Schedule-poll bootstrap. Carries slot definitions + title +
    #: deadline so a remote member can render the slot picker. Without
    #: this, only ``SPACE_SCHEDULE_RESPONSE_UPDATED`` / ``_FINALIZED``
    #: federated and remote members saw an empty schedule poll until
    #: §25.6 catch-up sync ran (and catch-up didn't cover slot defs
    #: either, F5 fixes both layers).
    SPACE_SCHEDULE_CREATED = "space_schedule_created"
    SPACE_SCHEDULE_RESPONSE_UPDATED = "space_schedule_response_updated"
    SPACE_SCHEDULE_FINALIZED = "space_schedule_finalized"
    SPACE_LOCATION_UPDATED = "space_location_updated"
    # ── Space-defined zones (§23.8.7). Per-space display catalogue,
    # sealed under the space content key. CRUD is admin-only at the
    # source; the inbound handler applies the upsert/delete to the
    # local space_zones table. Zones are a display layer — they never
    # replace coordinates on the wire, and HA zones do not propagate.
    SPACE_ZONE_UPSERTED = "space_zone_upserted"
    SPACE_ZONE_DELETED = "space_zone_deleted"
    # ── Space timetables (v_39). A class *Stundenplan* the space admins
    # maintain; the whole timetable rides as one upserted aggregate
    # (last-writer-wins on ``version``), and a delete tombstones the id.
    # Admin-only at the source; the inbound handler refuses anything not
    # authored by a moderator seated on the sending household.
    SPACE_TIMETABLE_UPSERTED = "space_timetable_upserted"
    SPACE_TIMETABLE_DELETED = "space_timetable_deleted"
    # ── Space chat (v_55) — the space's own group chat (a system
    # conversation on group-DM storage, one per space). Each household
    # keeps its own chat for the space; the wire names the space, never a
    # conversation id. Fanned out to every household holding a seat, a
    # follower-only one included (P10: it reads the chat). Message ids are
    # owner-bound (``space-chat-message``) to the author. Read receipts,
    # delivery state and typing are never federated. See
    # ``docs/protocol/space-chat.md``.
    SPACE_CHAT_MESSAGE_CREATED = "space_chat_message_created"
    SPACE_CHAT_MESSAGE_UPDATED = "space_chat_message_updated"
    SPACE_CHAT_MESSAGE_DELETED = "space_chat_message_deleted"
    SPACE_CHAT_REACTION = "space_chat_reaction"
    # ── Federated moderation (v_43, §4.3 ``MODERATED``). A member's pending
    # item travels from the submitter's household to the households that may
    # review it — the host and every household holding a live admin /
    # moderator seat — one targeted send each over the pairwise session
    # (never ``broadcast_to_space_members``: a plain member household must
    # never see pending content). The verdict follows to the host, the
    # approver households and the submitter's household. Approved content
    # itself rides the ordinary ``SPACE_*`` event with a ``moderation``
    # approval block. See ``docs/protocol/moderation.md``.
    SPACE_MODERATION_SUBMITTED = "space_moderation_submitted"
    SPACE_MODERATION_DECIDED = "space_moderation_decided"
    # ── Gallery (§23.119) — per-event push complementing the chunked
    # initial sync. Items carry the thumbnail and the full ``url``; both
    # files follow over the media outbox (``SPACE_MEDIA_BLOB``). Albums
    # federate their own lifecycle (v_33): an item names its album by id,
    # so an album a member creates after the others joined has to reach
    # them before the items uploaded into it can land anywhere.
    SPACE_GALLERY_ALBUM_CREATED = "space_gallery_album_created"
    SPACE_GALLERY_ALBUM_UPDATED = "space_gallery_album_updated"
    SPACE_GALLERY_ALBUM_DELETED = "space_gallery_album_deleted"
    SPACE_GALLERY_ITEM_CREATED = "space_gallery_item_created"
    SPACE_GALLERY_ITEM_DELETED = "space_gallery_item_deleted"
    # v_79: a photo's caption, day taken or album (within the space)
    # changed — ``{id, album_id, caption, taken_at, actor_user_id}``, the
    # item's whole editable state, sealed like every space event. From the
    # uploader's household or one with content authority.
    SPACE_GALLERY_ITEM_UPDATED = "space_gallery_item_updated"
    # ── Bazaar (§5.6) — per-space marketplace listings. The wrapper
    # ``PostType.BAZAAR`` post federates via ``SPACE_POST_CREATED``
    # with just the caption; this event carries the full
    # :class:`BazaarListing` payload (mode, price, photos, status, …)
    # so remote members see what's actually for sale, not just the
    # title. Image bytes ship through the same media outbox the
    # post + gallery paths use (correlation_id = listing.post_id).
    BAZAAR_LISTING_CREATED = "bazaar_listing_created"
    #: Status-only update on an existing listing (F8) — SOLD / EXPIRED /
    #: CANCELLED. Receivers update their local row's status.
    BAZAAR_LISTING_UPDATED = "bazaar_listing_updated"
    #: F7 — a remote bidder placed a bid (or offer). Receivers
    #: persist into ``bazaar_bids`` so the seller's host (and every
    #: other member's local view) see the same canonical bid id +
    #: amount. Required because the bid endpoint on a non-seller's
    #: instance can't reach the seller's DB directly.
    BAZAAR_BID_PLACED = "bazaar_bid_placed"
    #: F7 — seller marked an offer as accepted (and the listing as
    #: sold). Receivers flip the bid row's ``accepted=true`` and apply
    #: the matching ``mark_sold`` so winner_user_id / winning_price
    #: stay consistent.
    BAZAAR_OFFER_ACCEPTED = "bazaar_offer_accepted"
    #: v_73 — a buyer's household → the SELLER's household only: an offer
    #: on a fixed-price / negotiable listing (``bazaar_offers``, not a bid).
    #: Offers are private to the seller and the offerer, so it never fans
    #: out to the space: one targeted, sealed envelope. Payload (all
    #: sealed): ``offer_id``, ``listing_post_id``, ``offerer_user_id``,
    #: ``amount``, ``message``.
    BAZAAR_OFFER_MADE = "bazaar_offer_made"
    #: v_73 — an offer's answer, between the same two households only: the
    #: seller's household → the offerer's (``accepted`` / ``rejected``), the
    #: offerer's → the seller's (``withdrawn``). Payload (sealed):
    #: ``offer_id``, ``listing_post_id``, ``status``, and for a rejection
    #: the seller's ``reason`` (≤ 280 characters). The sale itself reaches
    #: every member household as ``BAZAAR_LISTING_UPDATED``.
    #: Keyed on ``bid_id`` instead (``status: rejected``) it is a declined
    #: auction bid: the seller's household → every member household (each
    #: mirrors the bid), the ``reason`` inside the bidder's household's
    #: copy only. A v_73 receiver that knows only ``offer_id`` drops it.
    BAZAAR_OFFER_UPDATED = "bazaar_offer_updated"
    #: v_74 "Ask the seller" — one message of the private 1:1 thread
    #: between a buyer and the seller about one listing. Sent to the OTHER
    #: person's household only (``broadcast_to_space_members`` narrowed to
    #: that one member household: direct, ``SPACE_ROUTED`` across a relay,
    #: or the link-joined relay seat). Every field but ``space_id`` is in
    #: the encrypted payload. See ``docs/protocol/bazaar.md``.
    BAZAAR_THREAD_MESSAGE = "bazaar_thread_message"
    #: v_75 — one entry of a listing's public questions and answers (the
    #: seller's FAQ): added, edited or removed. From the seller's household
    #: to every member household (``broadcast_to_space_members``); every
    #: field but ``space_id`` is in the encrypted payload. Newer ``rev``
    #: wins, a removal is final. See ``docs/protocol/bazaar.md``.
    BAZAAR_LISTING_FAQ_UPDATED = "bazaar_listing_faq_updated"
    #: v_77 — a game table opened in a space: its *card* (upsert by
    #: ``rev``). From the table's host household to every seated household
    #: (``broadcast_to_space_members`` narrowed with ``only_instances``) —
    #: a follower-only one included (P10: it sees, never joins), never a GFS.
    #: ``space_id`` is the only routing field; the card (table id, app,
    #: host, note, players, seats taken, state, expiry) is encrypted. See
    #: ``docs/protocol/app-groups.md``.
    SPACE_APP_TABLE = "space_app_table"
    #: v_77 — one ``group_*`` verb of a space table between its host
    #: household and ONE player's household, over the space's own transport
    #: (``broadcast_to_space_members`` narrowed to that household: direct,
    #: ``SPACE_ROUTED`` across a relay, the link-joined relay seat). Same
    #: sealed payload as the ``APP_SESSION`` group verbs; ``space_id`` is
    #: the only routing field.
    SPACE_APP_SESSION = "space_app_session"

    # ── Space encryption key exchange ──
    SPACE_KEY_EXCHANGE = "space_key_exchange"
    SPACE_KEY_EXCHANGE_ACK = "space_key_exchange_ack"
    SPACE_KEY_EXCHANGE_REKEY = "space_key_exchange_rekey"
    SPACE_ADMIN_KEY_SHARE = "space_admin_key_share"
    #: v_44 — owner host → each member household: the space authority key
    #: was rotated (an admin household was revoked). Carries the
    #: owner-signed ``authority_cert`` plus the owner's baseline config,
    #: roster and content key, all signed with the NEW key. Only
    #: ``space_id`` travels in plaintext.
    SPACE_AUTHORITY_ROTATED = "space_authority_rotated"
    SPACE_SESSION_CLEANUP = "space_session_cleanup"
    #: v_89 — a member household gives the space's host its signed member
    #: key card (identity + key-wrap keys, its ONE mailbox at the space's
    #: GFS or none). Routing ``space_id``; encrypted payload ``{"card"}``.
    SPACE_MEMBER_CARD = "space_member_card"
    #: v_89 — the host's member directory for one space, to every seated
    #: household (followers too since v_96, same path): ``{"cards": [card…],
    #: "removed": [instance_id…], "snapshot": bool}`` in the encrypted
    #: payload; one bounded snapshot to a newcomer, deltas after that.
    #: Taken from the space's host only.
    SPACE_MAILBOX_DIRECTORY = "space_mailbox_directory"

    # ── Space sync ──
    SPACE_SYNC_BEGIN = "space_sync_begin"
    SPACE_SYNC_CHUNK = "space_sync_chunk"
    SPACE_SYNC_CHUNK_ACK = "space_sync_chunk_ack"
    SPACE_SYNC_RESUME = "space_sync_resume"
    SPACE_SYNC_COMPLETE = "space_sync_complete"
    SPACE_SYNC_OFFER = "space_sync_offer"
    SPACE_SYNC_ANSWER = "space_sync_answer"
    SPACE_SYNC_ICE = "space_sync_ice"
    SPACE_SYNC_DIRECT_READY = "space_sync_direct_ready"
    #: v_95 sync pages: the space authority's newest signed page and its
    #: bucket vector (``docs/protocol/sync-pages.md``), ``{page_sealed:
    #: {epoch, payload}}`` — sealed under the space content key inside the
    #: encrypted payload. Pushed by the signer to every seated household
    #: (a follower's included, P10) at most hourly, and sent to ONE household whose
    #: BEGIN names an older page than the one last pushed.
    SPACE_SYNC_PAGE = "space_sync_page"
    #: v_97 space items (``docs/protocol/space-items.md``): ``{space_id,
    #: epoch, item}`` — one content change sealed under the space content
    #: key (an author-signed v2 inner; host statements stay on the guaranteed
    #: per-household path, never an item), applied by the handler of the
    #: event it replaces after the same gates. A mesh
    #: space's items go to its v_97 member households as this event.
    SPACE_ITEM = "space_item"
    #: v_97 — the same sealed item, sent to ONE household whose people it
    #: mentions, so it notifies at once (a GFS space's non-watching
    #: households otherwise see it at their next fetch).
    SPACE_MENTION_NOTE = "space_mention_note"
    SPACE_SYNC_DIRECT_FAILED = "space_sync_direct_failed"
    SPACE_SYNC_REQUEST_MORE = "space_sync_request_more"
    SPACE_SYNC_REJECTED = "space_sync_rejected"

    # ── Resilience / partition handling ──
    INSTANCE_SYNC_STATUS = "instance_sync_status"
    SPACE_PARTITION_GAP = "space_partition_gap"
    NODE_PARTITION_CATCHUP = "node_partition_catchup"
    NODE_PARTITION_GAP = "node_partition_gap"

    # ── DM relay ──
    DM_USER_TYPING = "dm_user_typing"
    DM_RELAY = "dm_relay"
    DM_MESSAGE = "dm_message"
    #: Full-quality media bytes for a previously-sent ``DM_MESSAGE``.
    #: Gated on :data:`FederationCapability.MIN_FOR_DM_MEDIA_SYNC`
    #: (proto_version 3) — see :mod:`socialhome.federation.compat.dm_media_v3`
    #: for the sub-v_3 fallback. Payload carries ``media_blob_id``
    #: (matches the ``DM_MESSAGE`` it follows), ``message_id``,
    #: ``conversation_id``, and the encrypted bytes. The full pipeline
    #: (sender outbox + receiver inbox handler + scheduler) lands
    #: incrementally in follow-up PRs; this entry reserves the wire
    #: name so the capability bump is honest about what v_3 advertises.
    DM_MEDIA_BLOB = "dm_media_blob"
    DM_MESSAGE_DELETED = "dm_message_deleted"
    DM_MESSAGE_REACTION = "dm_message_reaction"
    DM_MEMBER_ADDED = "dm_member_added"
    #: v_37 — the whole member list of a cross-household group
    #: conversation, versioned, sent by its authority household (the one
    #: the owner-bound conversation id commits to) to every member
    #: household, and once more to a household it just removed. The only
    #: event that ever seats anyone in a group; see ``docs/protocol/dm.md``.
    DM_GROUP_ROSTER = "dm_group_roster"
    #: v_37 — a member household tells the authority that one of its own
    #: seated users left; the authority answers with a new roster.
    DM_GROUP_LEAVE = "dm_group_leave"
    # Retired, never reuse: ``dm_contact_request`` / ``_accepted`` /
    # ``_declined`` — a 1:1 between paired households needs no request.
    DM_HISTORY_REQUEST = "dm_history_request"
    DM_HISTORY_CHUNK = "dm_history_chunk"
    DM_HISTORY_CHUNK_ACK = "dm_history_chunk_ack"
    DM_HISTORY_COMPLETE = "dm_history_complete"

    # ── Public space advertisement ──
    PUBLIC_SPACE_ADVERTISE = "public_space_advertise"
    PUBLIC_SPACE_WITHDRAWN = "public_space_withdrawn"

    # ── Peer-to-peer public-space directory sync (§D1a) ──
    # One household publishes a snapshot of its ``type=public`` spaces
    # to each CONFIRMED peer so the peer's space browser can list them
    # under "From friends" without going via the GFS.
    SPACE_DIRECTORY_SYNC = "space_directory_sync"

    # ── Cross-household invites for private spaces (§D1b, zero-leak) ──
    # Plaintext envelope carries only routing fields. All space metadata
    # (space_id, display hint, inviter, invite_token) rides inside the
    # encrypted payload. See `federation/private_invite_handler.py`.
    SPACE_PRIVATE_INVITE = "space_private_invite"
    SPACE_PRIVATE_INVITE_ACCEPT = "space_private_invite_accept"
    SPACE_PRIVATE_INVITE_DECLINE = "space_private_invite_decline"
    SPACE_REMOTE_MEMBER_REMOVED = "space_remote_member_removed"

    # ── Moderation ──
    SPACE_REPORT = "space_report"
    #: A reviewer's resolve / dismiss of a space report, synced to the
    #: other reviewer households (v_45). First decision wins.
    SPACE_REPORT_DECIDED = "space_report_decided"
    #: The host tells a reporter's household that the space report it filed
    #: was reviewed (v_71) — no verdict, no moderator, nothing new about
    #: the subject; only the key the reporter's household already holds.
    SPACE_REPORT_ANSWERED = "space_report_answered"

    # ── Presence ──
    PRESENCE_UPDATED = "presence_updated"
    # Session presence (online/idle/offline) — orthogonal to physical
    # PRESENCE_UPDATED. Fans out to every confirmed peer so cross-
    # instance household members can show the green/amber dot too.
    USER_ONLINE = "user_online"
    USER_IDLE = "user_idle"
    USER_OFFLINE = "user_offline"

    # ── WebRTC / calls ──
    CALL_OFFER = "call_offer"
    CALL_ANSWER = "call_answer"
    CALL_DECLINE = "call_decline"
    CALL_BUSY = "call_busy"
    CALL_HANGUP = "call_hangup"
    CALL_END = "call_end"
    CALL_ICE = "call_ice"
    CALL_ICE_CANDIDATE = "call_ice_candidate"
    CALL_QUALITY = "call_quality"

    # ── Highlights (§Highlights) ──
    # Personal "highlights" pillar — per-author per-day frame bag, federated
    # to peers per the author's audience kind. See ``highlight_service`` for
    # outbound fan-out and ``federation/sync/highlight_inbound.py`` for the
    # inbound handlers (registered via ``_event_registry``).
    HIGHLIGHT_CREATED = "highlight_created"
    HIGHLIGHT_FRAME_APPENDED = "highlight_frame_appended"
    HIGHLIGHT_FRAME_DELETED = "highlight_frame_deleted"
    HIGHLIGHT_DELETED = "highlight_deleted"
    HIGHLIGHT_FRAME_VIEWED = "highlight_frame_viewed"
    HIGHLIGHT_FRAME_REACTED = "highlight_frame_reacted"
    HIGHLIGHT_FRAME_REACTION_REMOVED = "highlight_frame_reaction_removed"

    # ── Momentum (§Momentum) — household-broadcast posts relayed up to 5 hops ──
    MOMENT_CREATED = "moment_created"
    MOMENT_DELETED = "moment_deleted"
    MOMENT_REACTED = "moment_reacted"
    MOMENT_REACTION_REMOVED = "moment_reaction_removed"
    # v_67 — a reaction sealed to the origin household's key-wrap key,
    # carried back hop by hop along the moment's return tokens to an author
    # the reactor's household is not paired with.
    MOMENT_REACTION_ROUTED = "moment_reaction_routed"
    # v_69 — the author's household re-broadcasts a moment's reaction totals
    # (per-emoji counts, never who), signed by it, at fixed checkpoints and
    # only on change; relayed like ``MOMENT_CREATED`` to households that hold
    # or relayed the moment.
    MOMENT_REACTIONS_COUNTED = "moment_reactions_counted"

    # ── Public Momentum (§Momentum-public) — GFS → author back-channel for
    # follower bookkeeping. The public moment itself rides as a WS frame
    # outside the §24.11 inbound pipeline, but the GFS surfaces follow
    # changes back to the author over the same federation envelope shape
    # so the author's instance can update follower-count UI and prefs.
    MOMENT_PUBLIC_FOLLOW = "moment_public_follow"
    MOMENT_PUBLIC_UNFOLLOW = "moment_public_unfollow"

    # ── Network discovery ──
    NETWORK_SYNC = "network_sync"

    # ── P2P federation-level WebRTC signalling (§24.12.5) ──
    # Used to bootstrap a persistent DataChannel between paired
    # Social Home instances over the existing signed HTTPS inbox. Once
    # the channel is open, routine federation envelopes are delivered
    # over it and HTTPS acts as fallback only.
    FEDERATION_RTC_OFFER = "federation_rtc_offer"
    FEDERATION_RTC_ANSWER = "federation_rtc_answer"
    FEDERATION_RTC_ICE = "federation_rtc_ice"

    # ── Social Home Apps (§Apps) — cross-household app federation bridge ──
    #: Session lifecycle for a Social Home App federation session. Controls
    #: the per-pair ``fed-app-v1`` DataChannel (v_17+ fast path) or falls
    #: back gracefully to the ``fed-v1`` / HTTPS JSON event path for older
    #: peers. Session setup / teardown always rides the event path regardless
    #: of peer version.
    APP_SESSION = "app_session"
    #: Application-layer message between Social Home App instances on paired
    #: households. On v_17+ CONFIRMED direct peers the binary ``fed-app-v1``
    #: DataChannel is the fast path; sub-v_17 peers receive this as a standard
    #: JSON federation event on ``fed-v1`` / HTTPS (same fallback shape as the
    #: v_14 media channel). Payload is fully encrypted per §25.8.21.
    APP_MESSAGE = "app_message"


# Subsets used throughout the service layer ────────────────────────────────

#: Events whose plaintext payloads are permitted to carry routing metadata
#: only. The encrypted envelope is required for anything else (§25.8.20–21).
PAIRING_EVENTS: frozenset[FederationEventType] = frozenset(
    {
        FederationEventType.PAIRING_INTRO,
        FederationEventType.PAIRING_INTRO_RELAY,
        FederationEventType.PAIRING_INTRO_AUTO,
        FederationEventType.PAIRING_INTRO_AUTO_ACK,
        FederationEventType.PAIRING_INTRO_AUTO_ACK_VIA,
        FederationEventType.PAIRING_ACCEPT,
        FederationEventType.PAIRING_CONFIRM,
        FederationEventType.PAIRING_PEER_ACCEPT,
        FederationEventType.PAIRING_PEER_CONFIRM,
        FederationEventType.PAIRING_ABORT,
        FederationEventType.UNPAIR,
        FederationEventType.LOCAL_HOME_LOCATION_CHANGED,
    }
)

#: Structural events that must survive retention pruning (§4.4.7 / §25.8.19).
STRUCTURAL_EVENTS: frozenset[FederationEventType] = frozenset(
    {
        FederationEventType.SPACE_CREATED,
        FederationEventType.SPACE_DISSOLVED,
        FederationEventType.SPACE_CONFIG_CHANGED,
        FederationEventType.SPACE_MEMBER_JOINED,
        FederationEventType.SPACE_MEMBER_LEFT,
        FederationEventType.SPACE_MEMBER_BANNED,
        FederationEventType.SPACE_MEMBER_UNBANNED,
        FederationEventType.SPACE_MEMBER_ROLE_CHANGED,
        FederationEventType.SPACE_KEY_EXCHANGE,
        FederationEventType.SPACE_KEY_EXCHANGE_REKEY,
        FederationEventType.SPACE_ADMIN_KEY_SHARE,
        FederationEventType.SPACE_AUTHORITY_ROTATED,
    }
)


#: What a **space-scoped** peer may send us (§D2b).
#:
#: A household seated from an invite link holds an
#: :data:`InstanceSource.SPACE_SESSION` ``remote_instances`` row: a valid,
#: unexpired, unexhausted invite token was the whole of its authorization,
#: and what it bought was *one space*, not a social relationship. Yet the
#: row is CONFIRMED and carries directional session keys, so without this
#: gate the §24.11 pipeline happily validates and dispatches **any** event
#: type from it — DMs, the user roster, presence, call signalling, moments,
#: mesh-route probes. That is the shape of the finding this list closes:
#: the pipeline had no notion of peer class at all.
#:
#: The rule is **deny by default**. The
#: ``check_peer_class`` step in :mod:`socialhome.federation.inbound_validator`
#: rejects anything not named here, so a newly-added
#: :class:`FederationEventType` is refused from a space-scoped peer until
#: somebody deliberately classifies it (pinned by a test that enumerates
#: ``set(FederationEventType)``).
#:
#: Membership in *any* shared space is NOT re-checked here — the ban step
#: only fires when the envelope carries a ``space_id``, and the handlers
#: themselves are membership-gated. This list is about the *class* of
#: traffic a link-joined household is entitled to emit at all.
#: The WebRTC signalling of the federation link (pairwise negotiation).
RTC_SIGNAL_EVENT_TYPES: frozenset[FederationEventType] = frozenset(
    {
        FederationEventType.FEDERATION_RTC_OFFER,
        FederationEventType.FEDERATION_RTC_ANSWER,
        FederationEventType.FEDERATION_RTC_ICE,
    }
)

SPACE_SESSION_ALLOWED_EVENT_TYPES: frozenset[FederationEventType] = frozenset(
    {
        #: Peers exchange their protocol version on every startup; without
        #: it both sides stay pinned at v_1 and every capability-gated
        #: field is suppressed forever. The only non-``SPACE_*`` entry.
        FederationEventType.INSTANCE_CAPABILITIES_UPDATED,
        #: v_97 (owner 2026-11-28) — a direct WebRTC link between
        #: households met through a GFS, signalled through the relay: its
        #: handler takes it only from a household seated with us in a
        #: shared space (``FederationService._handle_transport_event``).
        FederationEventType.FEDERATION_RTC_OFFER,
        FederationEventType.FEDERATION_RTC_ANSWER,
        FederationEventType.FEDERATION_RTC_ICE,
        # ── Structure / config of the space we actually share ──
        #: The host dissolving the space, or a household leaving it, is
        #: exactly the news a link-joined member must not miss.
        FederationEventType.SPACE_DISSOLVED,
        FederationEventType.SPACE_INSTANCE_LEFT,
        #: Config edits (name, description, features, join mode, retention)
        #: and the catch-up replay of them. A member whose config rots shows
        #: a stale space forever.
        FederationEventType.SPACE_CONFIG_CHANGED,
        FederationEventType.SPACE_CONFIG_CATCH_UP,
        #: Age gate: a §CP.F1 restriction tightened after the join has to
        #: reach the member household that enforces it locally.
        FederationEventType.SPACE_AGE_GATE_UPDATED,
        # ── Roster ──
        #: The Members tab, and the per-member keys the content-key epoch
        #: is distributed against. A roster that never updates leaves the
        #: member unable to attribute — or decrypt — anything.
        FederationEventType.SPACE_MEMBER_JOINED,
        FederationEventType.SPACE_MEMBER_LEFT,
        #: The host's whole roster at once (v_32) — how a link-joined
        #: member's mirror heals after missing gossip.
        FederationEventType.SPACE_ROSTER_SNAPSHOT,
        FederationEventType.SPACE_MEMBER_BANNED,
        FederationEventType.SPACE_MEMBER_UNBANNED,
        FederationEventType.SPACE_MEMBER_ROLE_CHANGED,
        FederationEventType.SPACE_MEMBER_PROFILE_UPDATED,
        #: Host → the kicked household: "your member is out". Dropping it
        #: would leave a removed member believing they are still seated.
        FederationEventType.SPACE_REMOTE_MEMBER_REMOVED,
        #: Host → admin households: the mirror of a pending critical-action
        #: proposal plus its tally. Read-only on the receiver.
        FederationEventType.SPACE_ADMIN_PROPOSAL_UPDATED,
        #: A link-joined member that the host later promoted to admin is an
        #: admin: these are its only way to act. Safe to accept because the
        #: host re-validates the actor's ``space_remote_members.role``
        #: before running anything — authentication here, authorization
        #: there.
        FederationEventType.SPACE_REMOTE_ADMIN_KICK,
        FederationEventType.SPACE_REMOTE_ADMIN_ACTION,
        #: Host → a link-joined admin: the answer to its forwarded
        #: invite-link mint (v_52). Accepted only for a request in flight
        #: addressed to the sender.
        FederationEventType.SPACE_INVITE_LINK_FORWARD_RESULT,
        #: Teardown of the space-scoped relationship itself (§D2b): the
        #: side that drops its row tells the other to drop its own.
        FederationEventType.SPACE_SESSION_CLEANUP,
        #: v_89 — a member's card to the host, and the host's member
        #: directory (taken from the space's host only). Each card is
        #: self-certifying; neither grants a right.
        FederationEventType.SPACE_MEMBER_CARD,
        FederationEventType.SPACE_MAILBOX_DIRECTORY,
        #: v_96 — the host's capacity refusal of our sync BEGIN
        #: (``too_many_sessions`` / ``node_capacity`` / ``rate_limited``), so
        #: we ask again shortly instead of at the next periodic sync. Its
        #: handler ignores every other DIRECT_FAILED from such a household:
        #: the pair negotiates no direct connection.
        FederationEventType.SPACE_SYNC_DIRECT_FAILED,
        # ── Content ──
        #: The space's own posts, comments and every pillar rendered
        #: inside it. This is what "joined the space" means.
        FederationEventType.SPACE_POST_CREATED,
        FederationEventType.SPACE_POST_UPDATED,
        FederationEventType.SPACE_POST_DELETED,
        #: v_93 — reactions on the space's posts: every member household
        #: sees the same counts, whichever way it is reached.
        FederationEventType.SPACE_POST_REACTION,
        FederationEventType.SPACE_COMMENT_CREATED,
        FederationEventType.SPACE_COMMENT_UPDATED,
        FederationEventType.SPACE_COMMENT_DELETED,
        FederationEventType.SPACE_PAGE_CREATED,
        FederationEventType.SPACE_PAGE_UPDATED,
        FederationEventType.SPACE_PAGE_DELETED,
        FederationEventType.SPACE_TASK_CREATED,
        FederationEventType.SPACE_TASK_UPDATED,
        FederationEventType.SPACE_TASK_DELETED,
        FederationEventType.SPACE_TASK_LIST_CREATED,
        FederationEventType.SPACE_TASK_LIST_UPDATED,
        FederationEventType.SPACE_TASK_LIST_DELETED,
        FederationEventType.SPACE_POLL_CREATED,
        FederationEventType.SPACE_POLL_VOTE_CAST,
        FederationEventType.SPACE_POLL_CLOSED,
        FederationEventType.SPACE_STICKY_CREATED,
        FederationEventType.SPACE_STICKY_UPDATED,
        FederationEventType.SPACE_STICKY_DELETED,
        FederationEventType.SPACE_CALENDAR_EVENT_CREATED,
        FederationEventType.SPACE_CALENDAR_EVENT_UPDATED,
        FederationEventType.SPACE_CALENDAR_EVENT_DELETED,
        FederationEventType.SPACE_RSVP_UPDATED,
        FederationEventType.SPACE_RSVP_DELETED,
        FederationEventType.SPACE_SCHEDULE_CREATED,
        FederationEventType.SPACE_SCHEDULE_RESPONSE_UPDATED,
        FederationEventType.SPACE_SCHEDULE_FINALIZED,
        FederationEventType.SPACE_GALLERY_ALBUM_CREATED,
        FederationEventType.SPACE_GALLERY_ALBUM_UPDATED,
        FederationEventType.SPACE_GALLERY_ALBUM_DELETED,
        FederationEventType.SPACE_GALLERY_ITEM_CREATED,
        FederationEventType.SPACE_GALLERY_ITEM_UPDATED,
        FederationEventType.SPACE_GALLERY_ITEM_DELETED,
        FederationEventType.BAZAAR_LISTING_CREATED,
        FederationEventType.BAZAAR_LISTING_UPDATED,
        FederationEventType.BAZAAR_BID_PLACED,
        FederationEventType.BAZAAR_OFFER_ACCEPTED,
        FederationEventType.BAZAAR_OFFER_MADE,
        FederationEventType.BAZAAR_OFFER_UPDATED,
        #: "Ask the seller" (v_74): a link-joined member asks a seller, and
        #: hears back, over its relay seat — the space's own transport.
        FederationEventType.BAZAAR_THREAD_MESSAGE,
        #: A listing's questions and answers (v_75), the seller's to write.
        FederationEventType.BAZAAR_LISTING_FAQ_UPDATED,
        #: Game tables in the space (v_77): a link-joined member household
        #: hears the cards and plays over its relay seat.
        FederationEventType.SPACE_APP_TABLE,
        FederationEventType.SPACE_APP_SESSION,
        #: Space-scoped location pins and the space's own zone catalogue —
        #: a display layer inside the space, distinct from the household
        #: ``PRESENCE_UPDATED`` fan-out (which stays excluded).
        FederationEventType.SPACE_LOCATION_UPDATED,
        FederationEventType.SPACE_ZONE_UPSERTED,
        FederationEventType.SPACE_ZONE_DELETED,
        #: The space's shared timetables (v_39) — space content like tasks.
        FederationEventType.SPACE_TIMETABLE_UPSERTED,
        FederationEventType.SPACE_TIMETABLE_DELETED,
        #: The space's chat (v_55) — space content like comments: a
        #: link-joined MEMBER household talks in it (a follower-only one
        #: is never sent it, and its writes die at the writer gate).
        FederationEventType.SPACE_CHAT_MESSAGE_CREATED,
        FederationEventType.SPACE_CHAT_MESSAGE_UPDATED,
        FederationEventType.SPACE_CHAT_MESSAGE_DELETED,
        FederationEventType.SPACE_CHAT_REACTION,
        #: Moderation reports raised inside the space.
        FederationEventType.SPACE_REPORT,
        #: A reviewer's verdict on one (v_45) — a link-joined moderator decides.
        FederationEventType.SPACE_REPORT_DECIDED,
        #: The host's "your report was reviewed" (v_71) — a link-joined
        #: reporter's household hears it too.
        FederationEventType.SPACE_REPORT_ANSWERED,
        #: Federated moderation (v_43): a link-joined member's submission to
        #: the reviewers, and a link-joined moderator's verdict. Both are
        #: re-judged by their handlers (the submitter seated on the sender;
        #: the decider a content-authority seat on the sender).
        FederationEventType.SPACE_MODERATION_SUBMITTED,
        FederationEventType.SPACE_MODERATION_DECIDED,
        # ── Media ──
        #: The bytes ``SPACE_POST_CREATED`` / the gallery referenced by
        #: URL. Without them a member renders broken images.
        FederationEventType.SPACE_MEDIA_BLOB,
        #: v_92 — a link-joined member asks its host (or a trusted helper)
        #: for files of items it holds, and a link-joined admin / moderator
        #: may be asked. The provider re-checks membership.
        FederationEventType.SPACE_MEDIA_WANTED,
        # ── Content-key epochs ──
        #: The per-space AES key handshake and its rotations. Excluded from
        #: this set, a member decrypts nothing after the first rekey.
        FederationEventType.SPACE_KEY_EXCHANGE,
        FederationEventType.SPACE_KEY_EXCHANGE_ACK,
        FederationEventType.SPACE_KEY_EXCHANGE_REKEY,
        #: The owner's authority-key rotation (v_44). A link-joined member
        #: that misses it stays pinned to the revoked key and drops every
        #: later authority-signed event. Authorized by the owner household's
        #: own signature on the cert, never by the sender's class.
        FederationEventType.SPACE_AUTHORITY_ROTATED,
        #: The space signing seed for a delegated admin (v_22). Every space
        #: admin is equal, whichever way its household is reached (owner
        #: decision 2026-11-15): an admin seated from an invite link or the
        #: GFS directory takes it too. Authorized by the handler, never by the
        #: sender's class: only from the acting host, only into a space whose
        #: local copy delegates, only by a household holding a live admin
        #: seat, and only a seed that is the private half of the pinned key.
        FederationEventType.SPACE_ADMIN_KEY_SHARE,
        # ── Catch-up sync (§25.6) ──
        #: The chunked backfill that populates a fresh seat. The RTC
        #: *signalling* half of sync (``SPACE_SYNC_OFFER`` / ``_ANSWER`` /
        #: ``_ICE`` / ``_DIRECT_READY``) is deliberately absent: it exists to
        #: negotiate a DIRECT peer connection, and the whole point of §D2b
        #: is that these two households never learn each other's address.
        #: ``_DIRECT_FAILED`` is listed above only for a BEGIN's capacity
        #: refusal (v_96); its handler ignores anything else from a seat.
        #: v_95: the signed sync page pushed to every member household —
        #: a GFS-seated one included (members equal on any path).
        FederationEventType.SPACE_SYNC_PAGE,
        #: v_97: a space item and a mention note — every member path.
        FederationEventType.SPACE_ITEM,
        FederationEventType.SPACE_MENTION_NOTE,
        FederationEventType.SPACE_SYNC_BEGIN,
        FederationEventType.SPACE_SYNC_CHUNK,
        FederationEventType.SPACE_SYNC_CHUNK_ACK,
        FederationEventType.SPACE_SYNC_RESUME,
        FederationEventType.SPACE_SYNC_COMPLETE,
        FederationEventType.SPACE_SYNC_REQUEST_MORE,
        FederationEventType.SPACE_SYNC_REJECTED,
        #: Space-scoped partition repair. Its node-scoped siblings
        #: (``NODE_PARTITION_*``, ``INSTANCE_SYNC_STATUS``) are about the
        #: whole household and stay out.
        FederationEventType.SPACE_PARTITION_GAP,
        # ── Routing: the host hop only ──
        #: A link-joined household is never a mesh hop (``_mesh_capable_peers``
        #: excludes it), so ``SPACE_FIND_ROUTE`` / ``SPACE_ROUTE_FOUND`` /
        #: ``SPACE_ROUTE_STALE`` have no meaning coming from one
        #: (``SPACE_ROUTE_FOUND`` carries ``path`` — every relay household's
        #: id — so answering a stranger's probe would hand them a map of our
        #: social graph) — nor going to one: a host hop is sealed to the
        #: target's static key-wrap key, so nothing on it goes stale, and no
        #: household nacks or forwards a nack to a seat
        #: (``SpaceRoutedHandler``). ``SPACE_ROUTED`` is let through for ONE
        #: shape only (v_89, :mod:`socialhome.federation.host_hop`): a three-hop
        #: ``[member, host, member]`` route of one space, between two member
        #: households whose cards the host holds — so a member with no
        #: connection to a GFS still reaches a household that reaches the
        #: space only through it. Every other shape from this peer class is
        #: dropped by ``SpaceRoutedHandler``.
        FederationEventType.SPACE_ROUTED,
        # ── Joining a SECOND space from the same household ──
        #: Once the pair exists, ``request_redeem`` takes the direct-peer
        #: branch, so a second invite token from this household rides the
        #: §24.11 pipeline rather than the bootstrap relay. The token is
        #: still the whole authorization. ``SPACE_JOIN_REQUEST*`` stays
        #: out — that is the ask-an-admin flow, and this peer class does
        #: not get to queue itself for approval.
        FederationEventType.SPACE_INVITE_TOKEN_REDEEM,
        FederationEventType.SPACE_INVITE_TOKEN_REDEEM_ACK,
        FederationEventType.SPACE_INVITE_TOKEN_REDEEM_DENY,
        # ── Answers to what a household asked before it was seated ──
        #: v_98 peer-class audit: a mesh seat is made on demand, so a
        #: household may become a seat while its join request or its
        #: acceptance of a private invite is still on its way. The host's
        #: answer to a request it sent (one household, the requester), and
        #: its acceptance of an invitation we sent it (authorized by the
        #: invitation's token and the proven invitee — never by the
        #: sender's class), still arrive. Asking to join stays out.
        FederationEventType.SPACE_JOIN_REQUEST_APPROVED,
        FederationEventType.SPACE_JOIN_REQUEST_DENIED,
        FederationEventType.SPACE_PRIVATE_INVITE_ACCEPT,
        #: v_98 — the mesh seat handshake itself (``federation/mesh_seat``):
        #: a repeat request from a household already seated over the mesh
        #: (the holder re-sends its card, seats nothing new). Taken only as
        #: a ``SPACE_ROUTED`` inner.
        FederationEventType.SPACE_SEAT_CARD,
    }
)
#: Deliberately **excluded**, for the record: every DM / presence / call /
#: highlight / moment / user-sync / pairing / public-directory type (none of
#: it is space federation); ``SPACE_JOIN_REQUEST*`` (they are already a member);
#: ``SPACE_PRIVATE_INVITE*`` and ``SPACE_INVITE*`` (§D1b social invites);
#: ``SPACE_CREATED`` (the shared space is seated by the redeem ACK — a
#: ``SPACE_CREATED`` from this peer class would seat an unrelated one);
#: and the four mesh-routing types above.


#: v_91 — the members of :data:`SPACE_SESSION_ALLOWED_EVENT_TYPES` that never
#: ride a multi-recipient mailbox frame (one body sealed once, its key
#: wrapped to many member households' mailboxes). A multi frame is for an event
#: whose identical bytes every listed member household may read; these are
#: addressed to ONE household, carry key material, negotiate a pairwise
#: stream, or route — a receiver refuses any of them inside a multi frame.
MULTI_SEND_EXCLUDED_EVENT_TYPES: frozenset[FederationEventType] = frozenset(
    {
        #: v_97 — a mention note is for the mentioned household only.
        FederationEventType.SPACE_MENTION_NOTE,
        #: v_97 (Fable A1) — a direct link is negotiated pairwise: one multi
        #: frame must never make every receiver open a PeerConnection.
        FederationEventType.FEDERATION_RTC_OFFER,
        FederationEventType.FEDERATION_RTC_ANSWER,
        FederationEventType.FEDERATION_RTC_ICE,
        # ── Single recipient by design ──
        #: The host's member directory and a member's card: per-household
        #: (the directory is filtered per recipient, the card goes to the
        #: host only).
        FederationEventType.SPACE_MAILBOX_DIRECTORY,
        FederationEventType.SPACE_MEMBER_CARD,
        #: Host → the kicked household / → the requesting admin / → the
        #: reporter; member → host admin commands.
        FederationEventType.SPACE_REMOTE_MEMBER_REMOVED,
        FederationEventType.SPACE_INVITE_LINK_FORWARD_RESULT,
        FederationEventType.SPACE_REPORT_ANSWERED,
        FederationEventType.SPACE_REMOTE_ADMIN_KICK,
        FederationEventType.SPACE_REMOTE_ADMIN_ACTION,
        #: v_92 — a member's file request goes to ONE provider.
        FederationEventType.SPACE_MEDIA_WANTED,
        #: Pairwise teardown of one space session.
        FederationEventType.SPACE_SESSION_CLEANUP,
        #: A private seller ↔ asker thread, and an offer to the seller only.
        FederationEventType.BAZAAR_THREAD_MESSAGE,
        FederationEventType.BAZAAR_OFFER_MADE,
        #: Invite-token redeem and its answer: one household, one token.
        FederationEventType.SPACE_INVITE_TOKEN_REDEEM,
        FederationEventType.SPACE_INVITE_TOKEN_REDEEM_ACK,
        FederationEventType.SPACE_INVITE_TOKEN_REDEEM_DENY,
        #: v_98 — one household's join answer, an invitation's acceptance,
        #: and the mesh seat handshake.
        FederationEventType.SPACE_JOIN_REQUEST_APPROVED,
        FederationEventType.SPACE_JOIN_REQUEST_DENIED,
        FederationEventType.SPACE_PRIVATE_INVITE_ACCEPT,
        FederationEventType.SPACE_SEAT_CARD,
        # ── Key material ──
        #: The content-key handshake and rekey are sealed to one household;
        #: a multi frame opens under the very key they deliver.
        FederationEventType.SPACE_KEY_EXCHANGE,
        FederationEventType.SPACE_KEY_EXCHANGE_ACK,
        FederationEventType.SPACE_KEY_EXCHANGE_REKEY,
        #: The space signing seed: for ONE admin household, never a body
        #: every listed household can read.
        FederationEventType.SPACE_ADMIN_KEY_SHARE,
        # ── Pairwise streams ──
        #: Catch-up backfill to one newcomer and its acks/flow control, the
        #: config catch-up answer, and partition repair between two peers.
        FederationEventType.SPACE_CONFIG_CATCH_UP,
        FederationEventType.SPACE_SYNC_BEGIN,
        FederationEventType.SPACE_SYNC_CHUNK,
        FederationEventType.SPACE_SYNC_CHUNK_ACK,
        FederationEventType.SPACE_SYNC_RESUME,
        FederationEventType.SPACE_SYNC_COMPLETE,
        FederationEventType.SPACE_SYNC_REQUEST_MORE,
        FederationEventType.SPACE_SYNC_REJECTED,
        #: v_96 — the capacity refusal of one household's BEGIN.
        FederationEventType.SPACE_SYNC_DIRECT_FAILED,
        FederationEventType.SPACE_PARTITION_GAP,
        # ── Not one space's content ──
        #: Mesh routing (an inner envelope sealed to one target) and the
        #: per-peer protocol version, which names no space.
        FederationEventType.SPACE_ROUTED,
        FederationEventType.INSTANCE_CAPABILITIES_UPDATED,
    }
)

#: v_91 — the event types a multi-recipient frame may carry (the sender
#: groups only these; the receiver refuses any other inside one).
MULTI_EVENT_TYPES: frozenset[FederationEventType] = (
    SPACE_SESSION_ALLOWED_EVENT_TYPES - MULTI_SEND_EXCLUDED_EVENT_TYPES
)


#: Space-content **writes** — every event type that mutates content inside
#: a space (create, update or delete of a post, comment, page, task, poll,
#: sticky, calendar event, RSVP, schedule, gallery album or item, bazaar listing /
#: bid / offer, zone, timetable, location pin, or the media bytes a post
#: references).
#:
#: This is the vocabulary the §24.11 ``check_space_writer`` step refuses
#: from a household that holds only **Follower** seats in the space
#: (``space_remote_members.role = 'subscriber'``, migration 0054). Such a
#: household is a full participant on the transport — it sits in
#: ``space_instances``, so ``broadcast_to_space_members`` delivers the
#: content stream and the epoch content key reaches it — which means it
#: holds everything needed to produce a perfectly well-formed, correctly
#: signed write. The seat the RECEIVER holds for the signed
#: ``from_instance`` is the only authority that matters, and it is read on
#: every receiving household, not just the host: space content fans out
#: peer-to-peer from the ORIGINATING household
#: (:meth:`FederationService.broadcast_to_space_members`), so a member
#: household is a first-class enforcement point, not a mirror of one.
#:
#: It is also the vocabulary the ``check_space_archived`` step refuses into
#: a space that is **archived** here (read-only to peers as it is locally),
#: so a type classified here is frozen by an archive the moment it is
#: classified — removals excepted
#: (:data:`ARCHIVED_ALLOWED_REMOVAL_TYPES`) — and a type in :data:`SPACE_READER_EVENT_TYPES` (config —
#: including the host's unarchive —, roster, key epochs, sync) still applies.
#:
#: The classification is **exhaustive over the enum**: every ``SPACE_*`` /
#: ``BAZAAR_*`` type is either here or in
#: :data:`SPACE_READER_EVENT_TYPES`, pinned by a test that enumerates
#: ``set(FederationEventType)`` (the same default-deny idiom as
#: :data:`SPACE_SESSION_ALLOWED_EVENT_TYPES`). A new space event type
#: fails that test until somebody classifies it on purpose, so the default
#: for anything unclassified is "somebody must decide", never "a follower
#: may send it".
SPACE_WRITE_EVENT_TYPES: frozenset[FederationEventType] = frozenset(
    {
        # ── Posts, comments and the bytes they reference ──
        FederationEventType.SPACE_POST_CREATED,
        FederationEventType.SPACE_POST_UPDATED,
        FederationEventType.SPACE_POST_DELETED,
        #: v_93 — a reaction changes a post's shared state. A follower-only
        #: household's is refused, bar the ``allow_subscriber_react`` opt-in
        #: (``check_space_writer``); an archived space takes none.
        FederationEventType.SPACE_POST_REACTION,
        #: The WebP / WebM / file bytes a post or gallery item points at.
        #: A write: it lands rows in the local media store, and shipping
        #: it is how a sender puts content bytes on our disk.
        FederationEventType.SPACE_MEDIA_BLOB,
        FederationEventType.SPACE_COMMENT_CREATED,
        FederationEventType.SPACE_COMMENT_UPDATED,
        FederationEventType.SPACE_COMMENT_DELETED,
        # ── Pages / tasks / polls / stickies ──
        FederationEventType.SPACE_PAGE_CREATED,
        FederationEventType.SPACE_PAGE_UPDATED,
        FederationEventType.SPACE_PAGE_DELETED,
        FederationEventType.SPACE_TASK_CREATED,
        FederationEventType.SPACE_TASK_UPDATED,
        FederationEventType.SPACE_TASK_DELETED,
        FederationEventType.SPACE_TASK_LIST_CREATED,
        FederationEventType.SPACE_TASK_LIST_UPDATED,
        FederationEventType.SPACE_TASK_LIST_DELETED,
        FederationEventType.SPACE_POLL_CREATED,
        FederationEventType.SPACE_POLL_VOTE_CAST,
        FederationEventType.SPACE_POLL_CLOSED,
        FederationEventType.SPACE_STICKY_CREATED,
        FederationEventType.SPACE_STICKY_UPDATED,
        FederationEventType.SPACE_STICKY_DELETED,
        # ── Calendar, RSVPs and scheduling polls ──
        FederationEventType.SPACE_CALENDAR_EVENT_CREATED,
        FederationEventType.SPACE_CALENDAR_EVENT_UPDATED,
        FederationEventType.SPACE_CALENDAR_EVENT_DELETED,
        FederationEventType.SPACE_RSVP_UPDATED,
        FederationEventType.SPACE_RSVP_DELETED,
        FederationEventType.SPACE_SCHEDULE_CREATED,
        FederationEventType.SPACE_SCHEDULE_RESPONSE_UPDATED,
        FederationEventType.SPACE_SCHEDULE_FINALIZED,
        # ── Gallery ──
        FederationEventType.SPACE_GALLERY_ALBUM_CREATED,
        FederationEventType.SPACE_GALLERY_ALBUM_UPDATED,
        FederationEventType.SPACE_GALLERY_ALBUM_DELETED,
        FederationEventType.SPACE_GALLERY_ITEM_CREATED,
        FederationEventType.SPACE_GALLERY_ITEM_UPDATED,
        FederationEventType.SPACE_GALLERY_ITEM_DELETED,
        # ── Bazaar (listings live in a space like any other content) ──
        FederationEventType.BAZAAR_LISTING_CREATED,
        FederationEventType.BAZAAR_LISTING_UPDATED,
        FederationEventType.BAZAAR_BID_PLACED,
        FederationEventType.BAZAAR_OFFER_ACCEPTED,
        FederationEventType.BAZAAR_OFFER_MADE,
        FederationEventType.BAZAAR_OFFER_UPDATED,
        #: "Ask the seller" (v_74): trading is for writers — a Follower
        #: household neither asks nor is asked.
        FederationEventType.BAZAAR_THREAD_MESSAGE,
        #: A listing's questions and answers (v_75), the seller's to write.
        FederationEventType.BAZAAR_LISTING_FAQ_UPDATED,
        # ── Game tables (v_77): members play, followers never see one ──
        FederationEventType.SPACE_APP_TABLE,
        FederationEventType.SPACE_APP_SESSION,
        # ── Map: shared location pins and zones ──
        FederationEventType.SPACE_LOCATION_UPDATED,
        FederationEventType.SPACE_ZONE_UPSERTED,
        FederationEventType.SPACE_ZONE_DELETED,
        # ── Shared timetables (admin-authored) ──
        FederationEventType.SPACE_TIMETABLE_UPSERTED,
        FederationEventType.SPACE_TIMETABLE_DELETED,
        # ── Space chat (v_55): followers neither read nor write it ──
        FederationEventType.SPACE_CHAT_MESSAGE_CREATED,
        FederationEventType.SPACE_CHAT_MESSAGE_UPDATED,
        FederationEventType.SPACE_CHAT_MESSAGE_DELETED,
        FederationEventType.SPACE_CHAT_REACTION,
        # ── Federated moderation (v_43) ──
        #: A member's pending item: content, so a Follower household may not
        #: submit one and an archived space takes none.
        FederationEventType.SPACE_MODERATION_SUBMITTED,
    }
)

#: The removals the ``check_space_archived`` step lets through into a space
#: that is archived (or dissolved) here, from any sender.
#:
#: An archive freezes the space against new content, but a removal must
#: always propagate: the local API still lets an author delete their own
#: post or comment in an archived space, and if every peer dropped that
#: delete the row would live on in every other copy forever — a privacy
#: regression, not a read-only guarantee. Whether the sender may remove
#: THAT row is still decided by the handler (authorship / ``may_mutate``),
#: exactly as in a live space.
#:
#: Exactly the ``*_DELETED`` members of :data:`SPACE_WRITE_EVENT_TYPES`,
#: pinned by a test, so a new delete type is either listed here or fails.
ARCHIVED_ALLOWED_REMOVAL_TYPES: frozenset[FederationEventType] = frozenset(
    {
        FederationEventType.SPACE_POST_DELETED,
        FederationEventType.SPACE_COMMENT_DELETED,
        FederationEventType.SPACE_PAGE_DELETED,
        FederationEventType.SPACE_TASK_DELETED,
        FederationEventType.SPACE_TASK_LIST_DELETED,
        FederationEventType.SPACE_STICKY_DELETED,
        FederationEventType.SPACE_CALENDAR_EVENT_DELETED,
        FederationEventType.SPACE_RSVP_DELETED,
        FederationEventType.SPACE_GALLERY_ALBUM_DELETED,
        FederationEventType.SPACE_GALLERY_ITEM_DELETED,
        FederationEventType.SPACE_ZONE_DELETED,
        FederationEventType.SPACE_TIMETABLE_DELETED,
        FederationEventType.SPACE_CHAT_MESSAGE_DELETED,
    }
)

#: The explicit complement of :data:`SPACE_WRITE_EVENT_TYPES` over the
#: ``SPACE_*`` / ``BAZAAR_*`` families: space vocabulary a **reader**
#: household may legitimately send.
#:
#: Being listed here is not an authorization — most of these carry their
#: own: the roster / config family is authority-signed and verified
#: against ``spaces.identity_public_key``, the admin-action family is
#: re-decided by the host, ``SPACE_REPORT`` is a report *about* content
#: rather than content, and the sync / key-exchange / routing families are
#: transport machinery every seated household needs. What the list means
#: is "the Follower gate does not fire for this type", and the reason is
#: recorded here so the decision is reviewable rather than implied by an
#: omission.
SPACE_READER_EVENT_TYPES: frozenset[FederationEventType] = frozenset(
    {
        # ── Space structure / config (authority-signed, verified on apply) ──
        FederationEventType.SPACE_CREATED,
        FederationEventType.SPACE_AGE_GATE_UPDATED,
        FederationEventType.SPACE_CONFIG_CHANGED,
        FederationEventType.SPACE_CONFIG_CATCH_UP,
        FederationEventType.SPACE_DISSOLVED,
        FederationEventType.SPACE_INSTANCE_LEFT,
        # ── Roster / membership (authority-signed; a leave is a reader's
        #    own right, and a kick is re-decided by the host) ──
        FederationEventType.SPACE_MEMBER_JOINED,
        FederationEventType.SPACE_MEMBER_LEFT,
        FederationEventType.SPACE_ROSTER_SNAPSHOT,
        FederationEventType.SPACE_MEMBER_BANNED,
        FederationEventType.SPACE_MEMBER_UNBANNED,
        FederationEventType.SPACE_MEMBER_ROLE_CHANGED,
        FederationEventType.SPACE_MEMBER_PROFILE_UPDATED,
        FederationEventType.SPACE_REMOTE_MEMBER_REMOVED,
        FederationEventType.SPACE_REMOTE_ADMIN_KICK,
        FederationEventType.SPACE_REMOTE_ADMIN_ACTION,
        FederationEventType.SPACE_ADMIN_PROPOSAL_UPDATED,
        # ── Invites / joins (how a household gets a seat at all) ──
        #    (the forwarded-mint answer is a reply to a request we made,
        #    not content — v_52)
        FederationEventType.SPACE_INVITE_LINK_FORWARD_RESULT,
        FederationEventType.SPACE_INVITE,
        FederationEventType.SPACE_INVITE_VIA,
        FederationEventType.SPACE_ACCEPT,
        FederationEventType.SPACE_JOIN_REQUEST,
        FederationEventType.SPACE_JOIN_REQUEST_VIA,
        FederationEventType.SPACE_JOIN_REQUEST_REPLY_VIA,
        FederationEventType.SPACE_JOIN_REQUEST_APPROVED,
        FederationEventType.SPACE_JOIN_REQUEST_DENIED,
        FederationEventType.SPACE_JOIN_REQUEST_EXPIRED,
        FederationEventType.SPACE_JOIN_REQUEST_WITHDRAWN,
        FederationEventType.SPACE_INVITE_TOKEN_REDEEM,
        FederationEventType.SPACE_INVITE_TOKEN_REDEEM_ACK,
        FederationEventType.SPACE_INVITE_TOKEN_REDEEM_DENY,
        FederationEventType.SPACE_INVITE_BOOTSTRAP_REDEEM,
        FederationEventType.SPACE_INVITE_BOOTSTRAP_REDEEM_ACK,
        FederationEventType.SPACE_INVITE_BOOTSTRAP_REDEEM_DENY,
        FederationEventType.SPACE_JOIN_REQUEST_BOOTSTRAP,
        FederationEventType.SPACE_JOIN_REQUEST_BOOTSTRAP_ANSWER,
        FederationEventType.SPACE_PRIVATE_INVITE,
        FederationEventType.SPACE_PRIVATE_INVITE_ACCEPT,
        FederationEventType.SPACE_PRIVATE_INVITE_DECLINE,
        # ── Mesh routing. SPACE_ROUTED is a wrapper, never content: its
        #    INNER event is re-gated after the unwrap
        #    (``SpaceRoutedHandler._unwrap_and_dispatch``), which is the
        #    only reason it can sit on this side of the line. ──
        FederationEventType.SPACE_ROUTED,
        FederationEventType.SPACE_FIND_ROUTE,
        FederationEventType.SPACE_ROUTE_FOUND,
        FederationEventType.SPACE_ROUTE_STALE,
        # ── Crypto: epoch keys and session teardown ──
        FederationEventType.SPACE_KEY_EXCHANGE,
        FederationEventType.SPACE_KEY_EXCHANGE_ACK,
        FederationEventType.SPACE_KEY_EXCHANGE_REKEY,
        FederationEventType.SPACE_ADMIN_KEY_SHARE,
        FederationEventType.SPACE_AUTHORITY_ROTATED,
        FederationEventType.SPACE_SESSION_CLEANUP,
        FederationEventType.SPACE_MEMBER_CARD,
        FederationEventType.SPACE_MAILBOX_DIRECTORY,
        # ── §25.6 catch-up sync. A reader syncs the same way a member
        #    does; what the chunks may CONTAIN is the exporter's call on
        #    the sending side, not this gate's. ──
        #: v_95: authority-signed, never content; any member relays it.
        FederationEventType.SPACE_SYNC_PAGE,
        #: v_97: the envelope only carries a sealed item; the item's own
        #: type is gated (writer seat included) when it is applied, on its
        #: proven origin (``SpaceItemDispatch``).
        FederationEventType.SPACE_ITEM,
        FederationEventType.SPACE_MENTION_NOTE,
        FederationEventType.SPACE_SYNC_BEGIN,
        FederationEventType.SPACE_SYNC_CHUNK,
        FederationEventType.SPACE_SYNC_CHUNK_ACK,
        FederationEventType.SPACE_SYNC_RESUME,
        FederationEventType.SPACE_SYNC_COMPLETE,
        FederationEventType.SPACE_SYNC_OFFER,
        FederationEventType.SPACE_SYNC_ANSWER,
        FederationEventType.SPACE_SYNC_ICE,
        FederationEventType.SPACE_SYNC_DIRECT_READY,
        FederationEventType.SPACE_SYNC_DIRECT_FAILED,
        FederationEventType.SPACE_SYNC_REQUEST_MORE,
        FederationEventType.SPACE_SYNC_REJECTED,
        FederationEventType.SPACE_PARTITION_GAP,
        #: v_92 — a request for the files of items the asker already holds:
        #: it lands nothing on the provider (the answer is the provider's own
        #: ``SPACE_MEDIA_BLOB``), and the provider re-checks the seat. Any
        #: seated household may send it — since v_97 a follower too, over a
        #: direct link to a holder (a file or one piece of a big file).
        FederationEventType.SPACE_MEDIA_WANTED,
        #: v_98 — a mesh seat handshake writes no space content; its
        #: handler checks both households hold a live seat (a follower's
        #: household may fetch a file directly too).
        FederationEventType.SPACE_SEAT_CARD,
        # ── Directory + moderation ──
        FederationEventType.SPACE_DIRECTORY_SYNC,
        #: A report is *about* content, not content: the whole point is
        #: that somebody who can only read still has a way to flag what
        #: they read.
        FederationEventType.SPACE_REPORT,
        #: A verdict on a space report (v_45). Not content; its handler
        #: admits it only from a household with content authority, naming
        #: a decider seated there (``moderates_as``).
        FederationEventType.SPACE_REPORT_DECIDED,
        #: "Your report was reviewed" (v_71). Not content: it names only a
        #: report the receiving household itself filed, and its handler
        #: admits it only from the space's host.
        FederationEventType.SPACE_REPORT_ANSWERED,
        #: A verdict on a pending item (v_43). Not content itself — the
        #: approved content rides its own ``SPACE_*`` write — and it must
        #: still land in an archived space (a reject works there). Its
        #: handler admits it only from a household with content authority,
        #: naming a decider seated there (``moderates_as``), so a Follower
        #: household gains nothing by sending one.
        FederationEventType.SPACE_MODERATION_DECIDED,
    }
)


# ─── Pairing state machine (§11) ──────────────────────────────────────────


class PairingStatus(str, enum.Enum):
    PENDING_SENT = "pending_sent"
    PENDING_RECEIVED = "pending_received"
    CONFIRMED = "confirmed"
    UNPAIRING = "unpairing"


class InstanceSource(str, enum.Enum):
    """How a remote_instances row came into existence.

    ``manual`` — classic QR-based pairing (§11).
    ``space_session`` — derived at space-join time from the admin key share
    flow, without ever exchanging a full pairing handshake (§13).
    """

    MANUAL = "manual"
    SPACE_SESSION = "space_session"


# ─── RemoteInstance (§4.1 / remote_instances table) ───────────────────────


@dataclass(slots=True, frozen=True)
class RemoteInstance:
    """A peer instance we know about.

    Mirrors the ``remote_instances`` row. All keys are stored KEK-encrypted at
    rest on the DB layer; the :class:`KeyManager` decrypts before handing the
    value to this dataclass.
    """

    id: str  # 32-char instance_id (derive_instance_id)
    display_name: str
    remote_identity_pk: str  # 64 hex chars — Ed25519 public key
    key_self_to_remote: str  # AES-256-GCM session key (ciphertext)
    key_remote_to_self: str  # AES-256-GCM session key (ciphertext)
    remote_inbox_url: str
    local_inbox_id: str
    status: PairingStatus = PairingStatus.CONFIRMED
    intro_relay_enabled: bool = True
    source: InstanceSource = InstanceSource.MANUAL
    #: Monotonic protocol version the peer last advertised via
    #: :data:`FederationEventType.INSTANCE_CAPABILITIES_UPDATED`. Senders
    #: gate optional fields with
    #: ``FederationService.peer_supports(instance_id, min_version=N)`` —
    #: see :mod:`socialhome.domain.federation_capabilities` for the
    #: known thresholds. Defaults to ``1`` (oldest known wire) so a
    #: peer that hasn't sent an announcement yet is treated as the
    #: most conservative shape.
    proto_version: int = 1
    # Post-quantum identity material advertised by the peer during
    # pairing. ``remote_pq_algorithm`` is non-None when the peer supports
    # a PQ suite; ``remote_pq_identity_pk`` is the hex-encoded PQ public
    # key. Both stay ``None`` on classical peers.
    remote_pq_algorithm: str | None = None
    remote_pq_identity_pk: str | None = None
    #: Per-peer negotiated wire suite — see ``federation.crypto_suite``.
    #: Default ``"ed25519"`` matches the classical (and safest-floor)
    #: behaviour when the remote side doesn't advertise a hybrid key.
    sig_suite: str = "ed25519"
    #: Who introduced this peer. For an auto-paired peer (§11 trust
    #: relay) that is the introducer's ``instance_id``. For a
    #: :data:`InstanceSource.SPACE_SESSION` row — a household seated from
    #: an invite link, which has no address at all — it is instead the
    #: **base URL of the connection server that introduced the pair**,
    #: because that relay is the only way to reach them
    #: (:mod:`socialhome.federation.gfs_relay_transport`). Deliberately
    #: the same column: both values answer "who do I go through to reach
    #: this peer", the two sources never mix on one row, and nothing reads
    #: ``relay_via`` as an instance id without first excluding
    #: ``space_session`` (``auto_pair_coordinator`` refuses those rows as
    #: introducers outright).
    relay_via: str | None = None
    #: The peer's static X25519 **key-wrap** public key, hex — verified
    #: bound to :attr:`remote_identity_pk` at seat time via
    #: :func:`~socialhome.federation.keywrap_seal.verify_keywrap_binding`.
    #: Set on :data:`InstanceSource.SPACE_SESSION` rows, where it is what
    #: every outbound envelope is sealed to before the connection server
    #: carries it — and on :data:`InstanceSource.MANUAL` rows that opted
    #: into the relay fallback (:attr:`gfs_relay`), for the same reason.
    #: ``None`` on every other peer (they have an address; nothing needs
    #: sealing).
    remote_keywrap_pk: str | None = None
    home_lat: float | None = None  # ~3 km cell centre (coarse_home_for_peer)
    home_lon: float | None = None
    paired_at: str | None = None
    created_at: str | None = None
    last_reachable_at: str | None = None
    unreachable_since: str | None = None
    #: ISO 8601 UTC timestamp of when this peer last advertised its
    #: capabilities (``INSTANCE_CAPABILITIES_UPDATED``). ``None`` means the
    #: peer has never advertised — it's paired but mid-first-handshake, so
    #: its ``proto_version`` is still the conservative default rather than a
    #: confirmed value. Surfaced in the admin federation-compatibility panel.
    capabilities_seen_at: str | None = None
    #: Local-only alias the admin set in the UI ("Brother's house").
    #: Never federated — purely a display string for this household.
    #: When ``None`` the SPA falls back to :attr:`display_name`.
    local_alias: str | None = None
    #: Whether to share this household's home location with this peer.
    #: Never federated on its own — purely a local opt-in/opt-out toggle.
    #: Defaults to ``True`` so existing paired peers keep the pre-toggle
    #: behaviour (share coordinates when the peer supports §4.5).
    share_home: bool = True
    #: Our opt-in for relaying envelopes to / from this paired peer through
    #: a connection server (``POST /gfs/envelope``) when neither RTC nor the
    #: HTTPS inbox reaches it. Local-only, never federated. ``False`` (the
    #: default) also makes the inbound pipeline refuse a relayed envelope
    #: from this peer. Meaningful only on :data:`InstanceSource.MANUAL`
    #: rows — a :data:`InstanceSource.SPACE_SESSION` peer is relay-only by
    #: construction. The routes it may use are :class:`PeerGfsRoute` rows.
    gfs_relay: bool = False
    #: v_98 — a :data:`InstanceSource.SPACE_SESSION` seat made over the
    #: mesh (``SPACE_SEAT_CARD``, migration 0160): a member household of a
    #: shared space we reach only through other households. With no live
    #: direct link, :meth:`FederationService.send_event` sends to it as
    #: ``SPACE_ROUTED`` (never the GFS relay it has none of).
    seat_via_mesh: bool = False

    def is_reachable(self) -> bool:
        return self.unreachable_since is None

    @property
    def effective_display_name(self) -> str:
        """The user-facing name: local alias if set, else the peer's
        federated display name. Use this everywhere the connection
        is rendered to the household — list views, the friends
        dashboard, the DM picker."""
        alias = (self.local_alias or "").strip()
        return alias or self.display_name


# ─── Space version compatibility (#319 ¶5) ────────────────────────────────


@dataclass(slots=True, frozen=True)
class BehindMember:
    """A member household whose protocol version lags behind ours, lacking
    one or more shared-space features."""

    instance_id: str
    display_name: str
    proto_version: int
    lacking_features: tuple[str, ...]
    #: Stable slugs of ``lacking_features``, same order
    #: (``CAPABILITY_FEATURE_KEYS``) — what the SPA translates.
    lacking_feature_keys: tuple[str, ...] = ()


@dataclass(slots=True, frozen=True)
class SpaceVersionCompat:
    """Per-space protocol-version compatibility of member households.

    Powers the space-admin banner ("these space features won't work until
    member household X upgrades"). Households that have never advertised
    capabilities (mid-handshake) are EXCLUDED from every field — counting
    them would phantom-nag with the conservative default version.
    """

    ours: int
    #: Min proto_version across member households whose capabilities are
    #: known; ``None`` when there are no known remote members.
    min_member_proto_version: int | None
    #: Space features unavailable because the weakest known member lacks them.
    lagging_features: tuple[str, ...]
    behind_members: tuple[BehindMember, ...]
    #: Stable slugs of ``lagging_features``, same order.
    lagging_feature_keys: tuple[str, ...] = ()


# ─── Wire envelope (§24.11) ───────────────────────────────────────────────


@dataclass(slots=True, frozen=True)
class FederationEnvelope:
    """Cleartext routing envelope of a federation message.

    Only routing metadata is in the clear. The ``encrypted_payload`` field
    carries the AES-256-GCM ciphertext produced from the directional
    session key (§25.8.20–21).
    """

    msg_id: str  # UUID; used by ReplayCache
    event_type: FederationEventType
    from_instance: str  # instance_id
    to_instance: str  # instance_id
    timestamp: str  # ISO-8601 UTC
    encrypted_payload: str  # b64url(nonce:ciphertext:tag)
    signature: str  # b64url Ed25519 signature
    space_id: str | None = None  # space-scoped events only
    epoch: int | None = None  # encryption epoch (§25.8.20)
    proto_version: int = 1


@dataclass(slots=True, frozen=True)
class DecryptedPayload:
    """The decrypted inner JSON of a federation message.

    Contains the ``event_type`` repeated (for matching) and the full
    event-specific payload dict.
    """

    event_type: FederationEventType
    payload: dict


# ─── Pairing in-flight state ──────────────────────────────────────────────


# ─── Pairing reach (§11, GFS fallback) ────────────────────────────────────

#: How a pairing code tells the scanner to reach its owner. ``url`` is the
#: classic code (an inbox URL, no GFS information anywhere); ``url_gfs``
#: adds one bootstrap connection server (GFS) as a relay fallback; ``gfs``
#: carries no address at all — the pairing travels through that server.
PAIRING_REACH_URL: str = "url"
PAIRING_REACH_URL_GFS: str = "url_gfs"
PAIRING_REACH_GFS: str = "gfs"
SUPPORTED_PAIRING_REACHES: frozenset[str] = frozenset(
    {PAIRING_REACH_URL, PAIRING_REACH_URL_GFS, PAIRING_REACH_GFS}
)


class PairingReachInvalidError(CodedError, ValueError):
    """A pairing code (or initiate request) names a reach this build does
    not know. Fail closed — never fall back to a default reach."""

    status = 422
    code = "INVALID_REACH"
    detail = "Unknown pairing reach."


class GfsNotConnectedError(CodedError, ValueError):
    """A GFS reach was asked for, but this household has no active
    connection server that can relay envelopes."""

    status = 422
    code = "GFS_NOT_CONNECTED"
    detail = "Connect to a GFS that relays envelopes before pairing through one."


class GfsNotSharedError(CodedError, ValueError):
    """The scanned code can only be answered through its bootstrap GFS,
    and this household is not connected to that server."""

    status = 422
    code = "GFS_NOT_SHARED"
    detail = "This household is not connected to the GFS this pairing code uses."


class GfsRelayPeerNotFoundError(CodedError, LookupError):
    """The GFS fallback switch names a household we hold no row for."""

    status = 404
    code = "NOT_FOUND"
    detail = "Peer not found."


class GfsRelayNotAllowedError(CodedError, ValueError):
    """The GFS fallback switch is only for a confirmed household paired
    directly (``source = manual``). A household met through an invite link
    rides the GFS that introduced it already; a pairing that is still in
    progress has nothing to fall back from yet."""

    status = 409
    code = "GFS_RELAY_NOT_ALLOWED"
    detail = "The GFS fallback is only for confirmed, directly paired households."


class PendingPairingNotFoundError(CodedError, LookupError):
    """A cancel names a household we hold no pending pairing with."""

    status = 404
    code = "NOT_FOUND"
    detail = "No pending pairing with this household."


class PairingAlreadyConfirmedError(CodedError, ValueError):
    """A cancel was asked for a pairing that is confirmed (it may have been
    confirmed a moment ago). Cancelling never tears down a live pairing —
    removing a connection is the unpair."""

    status = 409
    code = "PAIRING_CONFIRMED"
    detail = "This pairing is already confirmed — remove the connection instead."


class AutoPairRequestExpiredError(CodedError, ValueError):
    """A trust-relay introduction is too old to approve — the household
    that asked has long stopped waiting for the answer."""

    status = 410
    code = "REQUEST_EXPIRED"
    detail = "This pairing request has expired — ask them to send a new one."


class PairingKeywrapInvalidError(CodedError, ValueError):
    """The peer's key-wrap key is missing, of an unknown suite, or not
    bound to its identity key — never seal anything to it."""

    status = 422
    code = "KEYWRAP_INVALID"
    detail = "The pairing code's keys don't check out — ask for a fresh one."


class FederationBaseManagedByPlatformError(CodedError):
    """``PUT /api/admin/federation/external-url`` on a platform that owns
    the federation base (``PlatformAdapter.honours_manual_federation_base``
    is ``False`` — the Home Assistant App, where the integration supplies
    it). Refused rather than stored: the value would never take effect."""

    status = 422
    code = "FEDERATION_BASE_MANAGED_BY_PLATFORM"
    detail = "This home's address is managed by Home Assistant."


@dataclass(slots=True, frozen=True)
class PairingSession:
    """An in-progress pairing handshake (§11).

    ``relay_via`` on a QR session is THIS household's own
    ``gfs_connections.id`` of the bootstrap GFS when the code's reach
    includes a GFS (``url_gfs`` / ``gfs``) — on the code owner the server
    the code named, on the scanner its own connection to that same server.
    ``None`` for a classic ``url`` code. A relayed pairing body for this
    session is honoured only when it arrived through exactly that
    connection. The column predates the QR flow and was never written for
    QR sessions, so no migration was needed. Never put on a wire.
    """

    token: str  # URL-safe random token from QR
    own_identity_pk: str  # 64 hex
    own_dh_pk: str  # 64 hex (X25519)
    own_dh_sk: str  # 64 hex (X25519) — kept until confirm
    inbox_url: str
    # Our own per-peer inbox secret, generated at initiate/accept time.
    # Baked into the URL the peer POSTs to (`inbox_url` ends in this id).
    # Moves onto ``RemoteInstance.local_inbox_id`` when the pair confirms.
    own_local_inbox_id: str
    peer_identity_pk: str | None = None
    peer_dh_pk: str | None = None
    peer_inbox_url: str | None = None
    intro_note: str | None = None
    relay_via: str | None = None
    verification_code: str | None = None  # 6-digit SAS
    issued_at: str | None = None
    expires_at: str | None = None
    status: PairingStatus = PairingStatus.PENDING_SENT
    #: Whether this household shares its home location with the household
    #: on the other end of this session — the admin's choice when the code
    #: was minted (initiator) or scanned (scanner). The initiator's pair row
    #: is created only when the scanner's peer-accept arrives, so the
    #: choice is kept here until then. Local-only; never put on a wire.
    share_home: bool = False


# ─── Broadcast / delivery results ─────────────────────────────────────────


#: :attr:`DeliveryResult.error` value meaning "we never put a probe on the
#: wire": mesh route discovery is inside its negative cooldown for this
#: target, so the send failed WITHOUT testing whether the route works. It is
#: deliberately distinct from the generic ``"no_route"`` (we probed, and the
#: flood found nothing): the cooldown is a transient window a caller can wait
#: out, and a caller that conflates the two burns its whole retry budget in
#: milliseconds against a route that is seconds from warming up.
DELIVERY_ERROR_ROUTE_COOLDOWN: str = "route_cooldown"

#: :attr:`DeliveryResult.error` value meaning "we probed the mesh and the
#: flood found no route to this target" (or the route it found was too
#: short to use). Unlike :data:`DELIVERY_ERROR_ROUTE_COOLDOWN` a probe did
#: go out — but a mesh route can appear seconds later (a relay comes back,
#: the target reconnects), so ``broadcast_to_space_members`` defers and
#: retries it with backoff rather than writing the member off.
DELIVERY_ERROR_NO_ROUTE: str = "no_route"

#: :attr:`DeliveryResult.error` value meaning "a route was found but the
#: routed send failed, twice — once on the cached path, once on a freshly
#: probed one". Deferred and retried like :data:`DELIVERY_ERROR_NO_ROUTE`.
DELIVERY_ERROR_ROUTED_SEND_FAILED: str = "routed_send_failed"

#: :attr:`DeliveryResult.error` value meaning "the connection-server relay
#: answered 429". Like :data:`DELIVERY_ERROR_ROUTE_COOLDOWN` this is a
#: *waitable* window, not a broken path: the relay is up, the envelope is
#: well-formed, and the same send succeeds once the sliding window drains
#: (:data:`~socialhome.federation.invite_bootstrap.RELAY_THROTTLE_COOLDOWN_S`
#: is how long to wait, carried on :attr:`DeliveryResult.retry_after_s`).
#: A caller that reads it as terminal abandons a space-sync catch-up over a
#: few seconds of back-pressure, which is the bug it exists to prevent.
#: The envelope is still parked in the durable outbox — a throttle costs a
#: delay, never an event.
DELIVERY_ERROR_RELAY_THROTTLED: str = "relay_throttled"

#: :attr:`DeliveryResult.error` value meaning "this frame structurally
#: cannot ride the connection-server relay". The relay body cap is a fixed
#: 320 KiB and a media chunk is megabytes, so the refusal is *deterministic*
#: — the identical envelope fails identically on every attempt. It is the
#: opposite of :data:`DELIVERY_ERROR_RELAY_THROTTLED`: never retry it, or the
#: outbox spends its whole attempt budget re-proving the same arithmetic and
#: then reports a transient-looking failure for a permanent condition.
DELIVERY_ERROR_RELAY_TOO_LARGE: str = "relay_too_large"

#: v_87 — a media chunk cut for a binary relay frame (512 KiB) whose relay
#: path no longer carries them (the GFS stopped proving ``envelope_media``,
#: or the peer's version fell). Not sent: a JSON envelope would 413 for good.
#: RETRYABLE — the media outbox re-cuts the file on its next attempt, and
#: the chunk size is derived again for the path as it is then.
DELIVERY_ERROR_RELAY_CHUNK_RESIZE: str = "relay_chunk_resize"


#: :attr:`DeliveryResult.error` value meaning "enqueued to the durable
#: ``federation_outbox`` for retry" — NOT a loss. ``send_event`` emits it
#: only AFTER the envelope is queued, so the outbox drainer redelivers once
#: the direct peer is reachable again. The literal stays ``"delivery_failed"``
#: for log consumers that already match it; the name carries the semantics.
#: It and :data:`DELIVERY_ERROR_MESH_DEFERRED` are the ``ok=False`` reasons
#: that are *not* terminal. The mesh path has no outbox: a broadcast's
#: :data:`DELIVERY_ERROR_ROUTE_COOLDOWN` / :data:`DELIVERY_ERROR_NO_ROUTE` /
#: :data:`DELIVERY_ERROR_ROUTED_SEND_FAILED` miss is queued for a bounded
#: retry (reported as :data:`DELIVERY_ERROR_MESH_DEFERRED`), and every other
#: mesh reason (``not_confirmed`` …) is a permanent loss.
DELIVERY_ERROR_QUEUED: str = "delivery_failed"


#: :attr:`DeliveryResult.error` value meaning "this state was already
#: replaced" — NOT a loss. For latest-only state (online status, a pin on a
#: space map; ``federation_retention.supersede_key``) whose direct send failed
#: while a newer send of the same state to the same peer was already under
#: way: that newer send delivers (or queues) the current state, so queueing
#: this older one would only land it afterwards and roll the peer back.
DELIVERY_ERROR_SUPERSEDED: str = "superseded"

#: :attr:`DeliveryResult.error` value meaning "a best-effort signal (a
#: trickled ICE candidate, ``federation_retention.BEST_EFFORT``) did not go
#: through at once and was dropped" — never queued, never held against the
#: peer (N2).
DELIVERY_ERROR_DROPPED: str = "dropped"


#: :attr:`DeliveryResult.error` value meaning "the peer's outbox is full of
#: this household's own events, and this row we only relay (a stranger's
#: moment create or totals, v_96) was dropped rather than evict one of
#: them" — a terminal miss for this peer, by design.
DELIVERY_ERROR_RELAYED_ROW_DROPPED: str = "relayed_row_dropped"


#: :attr:`DeliveryResult.error` value meaning "queued in the mesh target's
#: deferred FIFO" — NOT a loss yet. ``FederationService.broadcast_to_space_members``
#: reports it for a mesh-only member it could not reach (route cooldown, no
#: route, routed send failed), and for every later broadcast to that member
#: while its queue is pending (so order is kept). The queue re-sends with a
#: bounded backoff — immediately when a route to the member is learned — and
#: logs one WARNING naming what it gave up on once the budget is spent.
DELIVERY_ERROR_MESH_DEFERRED: str = "mesh_retry_scheduled"

#: :attr:`DeliveryResult.error` value meaning "the mesh target's deferred
#: queue (or the global ceiling on deferred targets) is full" — a terminal
#: miss, reported by ``broadcast_to_space_members``' WARNING.
DELIVERY_ERROR_MESH_DEFER_FULL: str = "mesh_retry_queue_full"

#: :attr:`DeliveryResult.error` value meaning "not tried: this household
#: has no path of ours (no ``remote_instances`` row, no mesh claim) and
#: another household hosts the space" — the host holds its seat and serves
#: its catch-up. Role-neutral (P10, H1): a member and a follower in that
#: position alike. NOT a loss.
DELIVERY_ERROR_HOST_HOP: str = "reached_by_host"


@dataclass(slots=True, frozen=True)
class DeliveryResult:
    """Result of sending a single federation message to a single peer."""

    instance_id: str
    ok: bool
    status_code: int | None = None
    error: str | None = None
    #: Which transport carried it — ``"rtc"``, ``"https"`` or
    #: ``"gfs_relay"``; ``None`` when no transport facade was attached.
    #:
    #: **``via="gfs_relay"`` with ``ok=True`` means ACCEPTED, not
    #: delivered.** The connection server answers a uniform ``202`` to
    #: every well-formed envelope (any other answer would be a
    #: presence oracle), so a household that is offline — or not a
    #: client of that server at all — produces exactly the same result
    #: as one that took the frame off its live socket. What the ``202``
    #: buys is the queue: the blob waits up to
    #: ``ENVELOPE_QUEUE_TTL_SECONDS`` and drains on the recipient's next
    #: hello. Read a ``gfs_relay`` success as "handed to the relay",
    #: never as "the other household has it", and don't present it to an
    #: operator as confirmed delivery.
    via: str | None = None
    #: Seconds the caller should wait before retrying, when the sender knows.
    #: Set on the :data:`DELIVERY_ERROR_ROUTE_COOLDOWN` path (the remaining
    #: negative-cooldown window); ``None`` everywhere else.
    retry_after_s: float | None = None
    #: ``True`` (with ``ok=False`` and :data:`DELIVERY_ERROR_QUEUED`) when
    #: nothing failed: the outbox ordering gate holds this live send behind
    #: the seat's pending rows (``FederationService._must_queue_behind``).
    #: It is in the durable outbox and goes out in order — a caller with its
    #: own retry (the space picture sync) must not send it again.
    held_in_order: bool = False


def is_relay_only(
    last_relay_accepted_at: str | None,
    last_reachable_at: str | None,
) -> bool:
    """Whether a peer's recent traffic has only been *accepted by the relay*.

    A connection-server relay ``202`` (``DeliveryResult.via="gfs_relay"``)
    is an acceptance, never a delivery, so it deliberately does not touch
    ``last_reachable_at``. The peer is "relay-only" when the relay has
    taken something for it more recently than any proven delivery (or
    there has never been one). Both arguments are UTC timestamps in the
    SQLite ``datetime('now')`` shape (``"YYYY-MM-DD HH:MM:SS"``), which
    order lexicographically. A delivery in the same second as the latest
    acceptance counts as delivered.
    """
    if not last_relay_accepted_at:
        return False
    if not last_reachable_at:
        return True
    return last_relay_accepted_at > last_reachable_at


def gfs_relay_available(instance: RemoteInstance) -> bool:
    """Whether the GFS fallback can work with this peer at all.

    Only a confirmed, directly paired household (``source = manual``) at
    v_53+ takes part in route discovery. Both sides also need the other's
    key-wrap key: either we already hold the peer's (a pairing made with a
    GFS reach) or the peer runs v_54+, which sends it in
    ``INSTANCE_CAPABILITIES_UPDATED`` once its own admin turns the
    fallback on. A peer below that never will — the SPA tells the admin
    the other household needs a newer Social Home. Pure, no I/O.
    """
    if instance.status is not PairingStatus.CONFIRMED:
        return False
    if instance.source is not InstanceSource.MANUAL:
        return False
    if instance.proto_version < FederationCapability.MIN_FOR_GFS_RELAY_ROUTES:
        return False
    return bool(instance.remote_keywrap_pk) or (
        instance.proto_version >= FederationCapability.MIN_FOR_GFS_RELAY_KEY_EXCHANGE
    )


#: ``pending_kind`` values — which handshake a pending row is.
PENDING_KIND_CODE: str = "code"
PENDING_KIND_REQUEST: str = "request"
PENDING_KIND_APPROVAL: str = "approval"


def pending_kind(instance: RemoteInstance) -> str | None:
    """Which handshake a pending ``remote_instances`` row is, or ``None``
    when it is not pending. Pure, no I/O.

    * ``code`` — a pairing code (QR / manual code) shown or scanned, the
      SAS not entered yet (``pending_received``, either side).
    * ``request`` — we asked a confirmed peer to introduce us to this
      household (trust relay): a provisional row with no key.
    * ``approval`` — our admin approved this household's introduction; we
      wait for its signed confirmation (keyed ``pending_sent``).
    """
    if instance.status is PairingStatus.PENDING_RECEIVED:
        return PENDING_KIND_CODE
    if instance.status is PairingStatus.PENDING_SENT:
        if instance.remote_identity_pk and instance.key_self_to_remote:
            return PENDING_KIND_APPROVAL
        return PENDING_KIND_REQUEST
    return None


def is_space_seat(instance: RemoteInstance | None) -> bool:
    """Whether *instance* is a live space seat: a confirmed
    :data:`InstanceSource.SPACE_SESSION` row. Pure, no I/O.

    A seat is NOT a pairing. Two households that share a space hold one
    for each other so the space's own events flow; it says nothing about
    the people having chosen each other. Every pairing check asks this
    (or :func:`is_paired`) instead of reading ``status`` alone — a bare
    ``status is CONFIRMED`` took a seat for "already paired" and made
    pairing over a shared space impossible.
    """
    return (
        instance is not None
        and instance.status is PairingStatus.CONFIRMED
        and instance.source is InstanceSource.SPACE_SESSION
    )


def is_paired(instance: RemoteInstance | None) -> bool:
    """Whether *instance* is a confirmed pairing the people approved (QR
    or trust relay) — a confirmed row that is not a space seat
    (:func:`is_space_seat`). Pure, no I/O."""
    return (
        instance is not None
        and instance.status is PairingStatus.CONFIRMED
        and instance.source is not InstanceSource.SPACE_SESSION
    )


@dataclass(slots=True, frozen=True)
class BroadcastResult:
    """Aggregate result of fan-out to many peers."""

    attempted: int
    succeeded: int
    failed: int
    results: tuple[DeliveryResult, ...] = field(default_factory=tuple)

    @property
    def all_ok(self) -> bool:
        return self.failed == 0 and self.attempted > 0

    @property
    def terminal_failures(self) -> tuple[DeliveryResult, ...]:
        """The ``ok=False`` results that are genuine losses.

        Excludes :data:`DELIVERY_ERROR_QUEUED` — a direct-peer send that
        ``send_event`` already parked in the durable outbox and that
        redelivers on its own — :data:`DELIVERY_ERROR_SUPERSEDED` (a newer
        send of the same state carries it), and
        :data:`DELIVERY_ERROR_MESH_DEFERRED`, a
        mesh send with one re-send armed for after the route cooldown (that
        retry warns on its own if it misses). What remains is the mesh-path
        subset that got its only attempt, i.e. what a caller should warn
        about. ``failed`` keeps counting every ``ok=False`` result regardless.
        """
        return tuple(
            r
            for r in self.results
            if not r.ok
            and r.error
            not in (
                DELIVERY_ERROR_QUEUED,
                DELIVERY_ERROR_SUPERSEDED,
                DELIVERY_ERROR_MESH_DEFERRED,
                DELIVERY_ERROR_HOST_HOP,
            )
        )


# ─── High-level typed inbound event ───────────────────────────────────────


@dataclass(slots=True, frozen=True)
class FederationEvent:
    """A fully-validated inbound event ready for the service layer.

    Produced by the federation service after envelope parse → timestamp skew
    check → instance lookup → ban check → Ed25519 verify → replay check →
    decrypt. Anything downstream of that validation sees this type, never the
    raw envelope.
    """

    msg_id: str
    event_type: FederationEventType
    from_instance: str
    to_instance: str
    timestamp: str
    payload: dict
    space_id: str | None = None
    epoch: int | None = None
    #: Source-route the event traversed when it arrived via
    #: :data:`FederationEventType.SPACE_ROUTED`. ``None`` for any event
    #: delivered directly (the common case). When set, this is the
    #: full path from origin (``path[0]``) to target (``path[-1]``,
    #: which equals ``to_instance`` on the unwrap step) — handlers
    #: that ship a response (ACK / DENY / …) read it to ship the
    #: reply back via the reverse path so both legs use mesh routing.
    #:
    #: Wire-invisible: only ever populated by
    #: :class:`socialhome.federation.routed_envelope.SpaceRoutedHandler`
    #: when it unwraps an inbound SPACE_ROUTED envelope and
    #: synthesises a fresh :class:`FederationEvent` for the inner
    #: event_type. The inbound validator (which constructs
    #: :class:`FederationEvent` from the wire envelope) never sets
    #: it — there is no on-disk / on-wire field for ``routed_path``.
    routed_path: list[str] | None = None
    #: Forward-leg ``route_id`` nonce when this event arrived via
    #: :data:`FederationEventType.SPACE_ROUTED`. ``None`` for direct
    #: deliveries. Set together with ``routed_path`` by the unwrap
    #: step so a handler that wants to ship an encrypted reply can
    #: hand it back to
    #: :meth:`SpaceRoutedHandler.send_routed_reply` — the reply leg
    #: re-uses the forward leg's ephemeral keypairs keyed on the same
    #: ``route_id``. Wire-invisible; never persisted.
    routed_route_id: str | None = None
    #: Decrypted raw media bytes when this event arrived as a binary frame
    #: on the ``fed-media-v1`` DataChannel (§24.12). ``None`` for every
    #: event delivered as JSON (the common case) — handlers then fall back
    #: to the base64 ``bytes_b64`` field in :attr:`payload`. Set by
    #: :meth:`FederationService.handle_inbound_media_frame` after the
    #: §24.11 pipeline validates the wrapping envelope and the per-chunk
    #: ``chunk_sha256`` binding checks out, so a media handler that reads
    #: this sees bytes already authenticated + integrity-checked.
    #:
    #: Wire-invisible in the same sense as :attr:`routed_path`: it is
    #: never a field on the JSON envelope. The binary transport carries
    #: the bytes alongside (not inside) the signed envelope and the
    #: receiver attaches them here before dispatch.
    media_bytes: bytes | None = None


# ─── GFS connection types (§24 — Global Federation Server) ──────────────


@dataclass(slots=True, frozen=True)
class GfsConnection:
    """A paired Global Federation Server connection."""

    id: str
    gfs_instance_id: str
    display_name: str
    public_key: str
    inbox_url: str
    status: str  # pending | active | suspended
    paired_at: str
    created_at: str | None = None
    #: When this connection's server first proved possession of the pinned
    #: key (``POST /gfs/proof``); from then on the proof is REQUIRED (0094).
    #: ``None`` = never proven (an older GFS, or not checked yet).
    proof_required_at: str | None = None
    #: ``False`` for an in-memory LISTING target (v_57): a server on the
    #: space owner's signed GFS list this household is NOT registered on.
    #: Never stored; only anonymous requests go to it, over a cookie-less
    #: session pinned to a vetted public address
    #: (:mod:`socialhome.services.gfs_server_targets`).
    registered: bool = True


@dataclass(slots=True, frozen=True)
class PeerGfsRoute:
    """One connection server a paired peer was confirmed reachable through.

    Mirrors a ``peer_gfs_routes`` row. ``gfs_connection_id`` is THIS
    household's own ``gfs_connections.id`` — never the peer's — and none of
    these fields ever goes on a wire. ``confirmed_at`` is when the route
    was first proven, ``last_ack_at`` when it last was (expiry reads it);
    both tz-aware UTC ISO 8601.
    """

    instance_id: str
    gfs_connection_id: str
    confirmed_at: str
    last_ack_at: str


@dataclass(slots=True, frozen=True)
class GfsSpacePublication:
    """A space published to a GFS."""

    space_id: str
    gfs_connection_id: str
    published_at: str
    status: str = "active"  # active | pending | banned (GFS-returned)
