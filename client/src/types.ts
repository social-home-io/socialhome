export interface User {
  user_id: string
  username: string
  /** Public ``@``-name — how others find this user. Editable by all users
   *  via ``POST /api/me/handle``; may be null before one is set, in which
   *  case display surfaces fall back to ``username``. */
  handle?: string | null
  display_name: string
  is_admin: boolean
  /** Server-built URL like ``/api/users/{id}/picture?v=<hash>`` or null. */
  picture_url: string | null
  /** Short hex digest of the picture bytes; stable identity the frontend
   *  can compare to detect changes without refetching the image. */
  picture_hash: string | null
  bio: string | null
  /** Provisioning source — `'ha'` gates the "Use Home Assistant
   *  picture" button in Settings. */
  source?: 'manual' | 'ha'
  /** Free-form JSON blob owned by the frontend; parse via
   *  ``getPreferences()`` in ``@/utils/preferences``. */
  preferences_json?: string
  /** IANA timezone anchor for this user's *personal* calendar events.
   *  Defaults to ``"UTC"`` server-side; the SPA's cold-start probe
   *  detects the browser's resolved zone via ``Intl`` on first login
   *  and PATCHes ``/api/me`` so future personal events land in the
   *  user's actual wall clock. Editable from the settings page. */
  tz?: string
  is_new_member: boolean
  /** ``/api/me`` only: the caller's account is under child protection.
   *  Never on other users' payloads, and never an age or minor flag. */
  protected?: boolean
  /** ``/api/me`` only: capability ids the server refuses for this account
   *  (``403 ACCOUNT_PROTECTED``) — see ``components/ProtectedNotice``. */
  restrictions?: string[]
  /** Emoji + one-line status (``PATCH /api/me``). Every field is null
   *  when no status is set; an expired one already reads as unset. */
  status?: UserStatus | null
}

/** Who a bare user id is, as ``GET /api/blocks`` and
 *  ``GET /api/moments/follows`` describe it. ``display_name`` is the
 *  person's own name (``null`` when nobody knows the id any more — render
 *  "Unknown person", never the id); ``personal_alias`` is the viewer's
 *  nickname; ``household`` is ``null`` once that household is unpaired. */
export interface PersonSummary {
  user_id:         string
  display_name?:   string | null
  personal_alias?: string | null
  picture_url?:    string | null
  household?:      string | null
  /** Public bio of someone known only through a public surface — an
   *  author followed through a GFS. Absent for everyone else. */
  bio?:            string | null
}

export interface UserStatus {
  emoji: string | null
  text: string | null
  /** UTC ISO-8601 deadline ("clear after"), or null to keep it. */
  expires_at: string | null
}

/** An author a GFS follower knows only from their published profile
 *  (``GET /api/spaces/{id}/authors``, v_60) — no roster seat. */
export interface SpaceAuthorProfile {
  user_id:      string
  display_name: string
  bio:          string | null
  /** Signed; ``null`` without a picture or across a guardian block. */
  picture_url:  string | null
}

export interface SpaceMemberProfile {
  user_id: string
  role: 'owner' | 'admin' | 'moderator' | 'member'
  joined_at: string
  space_display_name: string | null
  picture_hash: string | null
  picture_url: string | null
  /** Household display name (``GET /api/spaces/{id}/members``). */
  display_name?: string | null
  /** Viewer-private rename (§4.1.6). */
  personal_alias?: string | null
  /** §23.42 — the exact @-token (no ``@``) that mentions this member and
   *  resolves uniquely in the space; ``null`` when not mentionable. */
  mention?: string | null
  /** Set for a member from another household. */
  instance_id?: string | null
  /** Remote rows: the peer household's display name. */
  household_name?: string | null
}

export interface FileAttachment {
  url: string
  mime_type: string
  original_name: string
  size_bytes: number
}

export interface LocationData {
  /** 4-decimal-place truncated by the server (~11 m precision). */
  lat: number
  lon: number
  /** Optional user-typed label (max 80 chars). */
  label?: string | null
}

/** Card for the first web link in a text post. Built once by the AUTHOR's
 *  household and carried inside the post — the SPA never fetches the page.
 *  ``thumbnail_url`` is a signed local ``api/media/…`` URL (or null). */
export interface LinkPreview {
  url: string
  title: string | null
  description: string | null
  site_name: string | null
  thumbnail_url: string | null
}

export interface FeedPost {
  id: string
  author: string
  type: 'text' | 'image' | 'video' | 'transcript' | 'poll' | 'schedule' | 'file' | 'bazaar' | 'event' | 'location' | 'highlight_share'
  content: string | null
  /** Single-URL slot for ``video`` and ``file`` posts. ``image`` posts
   *  leave this ``null`` and use :attr:`image_urls` instead. */
  media_url: string | null
  /** Background-transcode state for ``video`` posts — ``'processing'``
   *  while the worker encodes, ``'failed'`` if it gave up, ``'ready'``
   *  once playable. Absent on non-video posts and on older payloads
   *  (treated as ready). */
  media_status?: 'processing' | 'failed' | 'ready'
  /** Signed ``.webp`` poster URL for ``video`` posts — shares a UUID
   *  stem with :attr:`media_url`'s ``.webm``. Used as the player poster
   *  and the "Processing…" placeholder background. Absent on non-video
   *  posts and older payloads. */
  media_thumbnail_url?: string
  /** 1..5 signed URLs when ``type === 'image'``; empty otherwise. */
  image_urls: string[]
  file_meta: FileAttachment | null
  /** Present when ``type === 'location'`` — drops a marker on a small
   *  map in the feed card. The composer's LocationPicker captures
   *  coordinates via navigator.geolocation. */
  location?: LocationData | null
  /** Author-built link card (see :type:`LinkPreview`). Absent on older
   *  payloads; null when the post has no link or the author removed it. */
  link_preview?: LinkPreview | null
  reactions: Record<string, string[]>
  comment_count: number
  pinned: boolean
  created_at: string
  edited_at: string | null
  /** Present on system-authored posts (author = "system-integration") that
   *  were created via the bot-bridge. Null when the originating bot has been
   *  deleted — feed renderer falls back to a generic Home Assistant chrome. */
  bot?: SpaceBotSummary | null
  /** Phase B: when ``type === 'event'`` this is the linked
   *  ``space_calendar_events.id``. The post body is the event summary;
   *  the comment thread is the event's discussion. NULL on non-event
   *  posts and on posts whose calendar event was deleted. */
  linked_event_id?: string | null
  /** When ``type === 'highlight_share'`` this points at the shared
   *  ``highlights.id``. Becomes ``null`` when the linked highlight is purged
   *  by retention — the share-card renders an "ended" placeholder. */
  linked_highlight_id?: string | null
  /** Newest non-deleted comment on this post, served by ``GET /api/feed``
   *  so the SPA can render a "Lina: Yes please!" preview line under the
   *  card without an N+1 fetch.  ``null`` means "no comments yet" (or
   *  every comment was soft-deleted). Optional in the type because
   *  space feed entries come from a separate route that doesn't carry
   *  the field. */
  latest_comment?: Comment | null
}

// ─── Highlights (§Highlights) ─────────────────────────────────────────────

/** Audience kind for a highlight (matches backend ``HighlightAudience`` enum). */
export type HighlightAudienceKind = 'all_paired' | 'households' | 'users'
/** ``audience_label`` — paired households, the author's household only,
 *  just the viewer, or picked people. */
export type HighlightAudienceLabel = 'paired' | 'household' | 'just_you' | 'people'

/** Single image/video frame inside a :class:`Highlight`. */
export interface HighlightFrame {
  id: string
  highlight_id: string
  sequence: number
  frame_type: 'image' | 'video'
  /** Canonical ``/api/media/{filename}`` path. The browser is expected
   *  to fetch via this URL; the server signs at read time. */
  media_url: string
  caption_text: string | null
  caption_emoji: string | null
  /** Video frames only. Milliseconds. */
  duration_ms: number | null
  created_at: string
  /** Video frames only: background transcode state (absent = ready). */
  media_status?: 'processing' | 'failed' | 'ready'
  /** Video frames only: the signed ``.webp`` poster next to the ``.webm``. */
  thumbnail_url?: string
  /** ``GET /api/highlights/{id}`` only: the caller's own reaction on this
   *  frame, ``null`` when they haven't reacted. */
  my_reaction?: string | null
}

/** Per-author per-day highlight aggregate. */
export interface Highlight {
  id: string
  author_user_id: string
  /** ``YYYY-MM-DD`` UTC. */
  highlight_date: string
  audience_kind: HighlightAudienceKind
  /** Who sees it, coarse — what a viewer may know. Never the ids. */
  audience_label: HighlightAudienceLabel
  /** The author's only: ``instance_id``s (for ``households``) or
   *  ``user_id``s (for ``users``), empty for ``all_paired``. Absent for
   *  every viewer — they must not learn who else was picked. */
  audience?: string[]
  created_at: string
  expires_at: string
  /** When the author has opted into public sharing via a GFS, the
   *  ``gfs_connections.id``. ``null`` while not published. */
  public_gfs_id?: string | null
  public_published_at?: string | null
  /** Who wrote it, as the server names them for the caller — a friend
   *  on another household included (``GET /api/highlights``). */
  author?: Omit<PersonSummary, 'user_id'>
}

/** The caller's own highlight: the server names its ``audience``. */
export type OwnHighlight = Highlight & { audience: string[] }

/** Inbox item: highlight + frames + how many frames the viewer has not seen. */
export interface HighlightInboxItem {
  highlight: Highlight
  frames: HighlightFrame[]
  unseen_count: number
  /** Your own highlight only: how many people watched at least one
   *  frame. Absent on everyone else's. */
  seen_by?: number
}

/** A single Momentum post (§Momentum) — household broadcast that fans
 *  out to a 3-hop peer mesh. ``parent_moment_id`` is the reply parent
 *  (always the *root* of the thread; v1 keeps replies flat).
 *
 *  ``reaction_count`` and ``reply_count`` are aggregated server-side
 *  for the Twitter-style row chips so the inbox doesn't need a per-
 *  row follow-up fetch. */
export interface Moment {
  id:                 string
  author_user_id:     string
  content:            string
  media_url:          string | null
  media_type:         'image' | 'video' | null
  /** Background-transcode state for ``video`` moments — ``'processing'``
   *  while the worker encodes, ``'ready'`` once playable. Absent on
   *  non-video moments and on older payloads (treated as ready). */
  media_status?:      'processing' | 'failed' | 'ready'
  /** Signed ``.webp`` poster URL for ``video`` moments — shares a UUID
   *  stem with :attr:`media_url`'s ``.webm``. Absent on non-video
   *  moments and older payloads. */
  media_thumbnail_url?: string
  duration_ms:        number | null
  parent_moment_id:   string | null
  origin_instance_id: string
  created_at:         string
  expires_at:         string
  reaction_count:     number
  reply_count:        number
  /** Author opted to fan this moment out via at least one GFS
   *  (§Momentum-public). The Inbox renders a "via {gfs}" chip when
   *  combined with ``received_via === 'gfs'``. */
  is_public?:         boolean
  /** ``self`` / ``household`` / ``gfs`` — provenance of the row. */
  received_via?:      'self' | 'household' | 'gfs'
  /** When ``received_via === 'gfs'``, points at the GFS connection
   *  the row arrived through (so the inbox chip can show a label). */
  received_via_gfs_id?: string | null
  /** Who wrote it, as the server names them for the caller — a friend
   *  on another household included (``GET /api/moments``). */
  author?: Omit<PersonSummary, 'user_id'>
  /** The caller saved it (decision 6b): it stays with them past its
   *  expiry until its author deletes it. */
  saved_by_me?:       boolean
  /** Save is offered: only where the author's delete can still reach this
   *  copy (never on your own moments — they're already under Yours). */
  can_save?:          boolean
  /** Where the caller's reaction reaches (v_67): ``author`` — the author's
   *  household gets it; ``household`` — it is seen in this household only
   *  (no route to the author). */
  reactions_reach?:   'author' | 'household'
  /** Per-emoji reaction counts (v_69) — the author household's totals
   *  where they reach it (everyone's reactions, never who), else the
   *  reactions held here. ``reaction_count`` is their total. */
  reaction_counts?:   Record<string, number>
  /** When the author's household sent the totals (Unix ms); ``null`` when
   *  the counts are this household's own. */
  reaction_totals_at?: number | null
  /** The caller's own reaction, if any. */
  my_reaction?:       string | null
  /** When the caller saved it — set on ``?scope=saved`` items only; the
   *  Saved list pages on it. */
  saved_at?:          string
  /** How far away it was written: 1 = this household or a paired one,
   *  2–5 = relayed that many hops. */
  hop_count?:         number
  /** How many hops it goes (v_96, 1–5), fixed when it was written. Read
   *  it through ``momentReach()`` (range-checked). */
  reach:              number
  /** ``GET /api/moments?top_level=1`` only: the newest reply the caller
   *  may read (no counts on it), or ``null``. */
  latest_reply?:      Moment | null
}

/** Author-side public-Momentum registration row. */
export interface MomentPublicRegistration {
  user_id:        string
  gfs_id:         string
  registered_at:  string
  default_share:  boolean
  /** v_62 — ``encrypted``: public moments go through this GFS, encrypted.
   *  ``unsupported_server``: it can't carry encrypted moments yet, so none
   *  are sent through it (never in plaintext). */
  delivery?:      'encrypted' | 'unsupported_server'
  /** v_62 — follower households there on an older Social Home: they are
   *  sent no public moments. ``null`` when the server can't say. */
  followers_unable?: number | null
}

/** Follower-side public-Momentum follow row, surfaces the cached
 *  display fields so the Discover/inbox surfaces don't need a GFS
 *  round-trip on every render. */
export interface MomentPublicFollow {
  follower_user_id:      string
  followed_user_id:      string
  gfs_id:                string
  followed_username:     string
  followed_display_name: string
  created_at:            string
}

/** Entry in a GFS public-user directory (``GET /api/gfs/{id}/moments/users``). */
export interface MomentPublicDirectoryUser {
  user_id:           string
  instance_id:       string
  username:          string
  display_name:      string
  picture_url:       string | null
  picture_digest:    string | null
  bio:               string | null
  home_instance_pk:  string
  registered_at:     number
  follower_count?:   number
}

export interface MomentReaction {
  moment_id:       string
  reactor_user_id: string
  emoji:           string
  reacted_at:      string
}

export interface MomentDetail {
  moment:    Moment
  replies:   Moment[]
  reactions: MomentReaction[]
}

export type BotScope = 'space' | 'member'

export interface SpaceBotSummary {
  bot_id: string
  scope: BotScope
  name: string
  icon: string
  created_by_display_name: string
}

export interface SpaceBot {
  bot_id: string
  space_id: string
  scope: BotScope
  slug: string
  name: string
  icon: string
  created_by: string
  created_at: string
}

/** Shape of `POST /api/spaces/{id}/bots` and `POST .../{bot_id}/token`.
 *  `token` is shown exactly once; the backend only stores its sha256 digest. */
export interface SpaceBotWithToken extends SpaceBot {
  token: string
}

export interface Comment {
  id: string
  post_id: string
  parent_id: string | null
  author: string
  type: 'text' | 'image'
  content: string | null
  media_url: string | null
  deleted?: boolean
  edited_at: string | null
  created_at: string
}

/** v_95: the newest signed sync page held, and how our copy compared
 *  with it (``match`` / ``missing`` / ``differing_buckets`` ``null``: not
 *  compared yet). Shown only in the admin Details. */
export interface SpaceSyncPageWire {
  seq: number
  at: string
  match: boolean | null
  /** Rows a listing PROVED missing (``match: false``). */
  missing: number | null
  differing_buckets: number | null
  /** ``owner`` or ``admin`` (a seed-holding delegated admin). */
  signer_role: string | null
  /** The signer equivocated (two pages that cannot both be honest). */
  conflict: boolean
}

/** ``GET /api/spaces/{id}`` ``sync`` (see ``features/spaces/spaceSync``). */
export interface SpaceSyncWire {
  state: 'up_to_date' | 'catching_up' | 'behind' | 'host_offline' | 'never'
  last_ok_at: string | null
  waiting_to_send: number
  /** "Some posts may be missing" — the one warning. */
  may_be_missing: boolean
  /** Posts written here that no other household has yet ("Not sent
   *  yet" on the post; the SPA marks only the viewer's own). */
  unsent_posts: string[]
  /** Only while "Check now" is refused: when it works again (UTC ISO
   *  8601; the limit is per space for the whole household). */
  next_check_at?: string
  page?: SpaceSyncPageWire
}

export interface Space {
  id: string
  name: string
  description: string | null
  emoji: string | null
  space_type: 'private' | 'household' | 'public' | 'global'
  join_mode: 'invite_only' | 'open' | 'request'
  /** Discovery category (e.g. ``'gaming'``); ``'general'``/absent = none. */
  category?: string
  /** Present on `GET /api/spaces/{id}` AND on every `GET /api/spaces` list
   *  row. Optional only because an older backend's list withheld it — see
   *  the Spaces page Discover. */
  features?: SpaceFeatures
  retention_days: number | null
  /** Post types (``PostType`` values) the retention sweep never deletes.
   *  Only meaningful while ``retention_days`` is set. */
  retention_exempt_types?: string[]
  /** When true, HA automations may post into this space via the
   *  bot-bridge. Required before any SpaceBot is registered. */
  bot_enabled?: boolean
  /** §23.42 — owners/admins may page every member with ``@here``. */
  allow_here_mention?: boolean
  /** Soft, reversible archive. When true the space is read-only (the
   *  server rejects writes) and the SPA groups it out of the active
   *  list + shows a read-only banner. Distinct from a dissolve (hard
   *  delete). */
  archived?: boolean
  /** Why the space is archived. ``null``/absent = a normal reversible
   *  admin archive; ``'dissolved'`` = the owner host dissolved it;
   *  ``'removed'`` = this household was removed. The latter two are
   *  remote-terminated: read-only, content kept, NOT unarchivable. */
  archived_reason?: 'dissolved' | 'removed' | null
  /** §D1b — the instance that originally created this space. When
   *  this differs from the caller's own instance, the local row is a
   *  *stub* mirroring a space hosted on another household. The SPA
   *  gates settings + admin gestures on this field so a remote
   *  member never tries to mutate state the host owns. */
  owner_instance_id?: string
  /** ``GET /api/spaces/{id}`` only: a local community's area (a public
   *  space hosted here bound to a centre + radius); ``null`` otherwise. */
  local_area?: LocalArea | null
  /** ``GET /api/spaces/{id}`` only: a GLOBAL space's place pin (4 dp),
   *  listed with it on its GFSs for sorting by distance; ``null`` otherwise. */
  place?: { lat: number; lon: number; radius_km?: number | null } | null
  /** ``GET /api/spaces/{id}`` only: at least one OTHER household has a
   *  member here. */
  has_remote_households?: boolean
  /** ``GET /api/spaces/{id}`` only (v_51): this PRIVATE space has an
   *  opaque connection-server channel — its owner turned
   *  ``features.private_gfs`` on and the channel is registered. */
  gfs_private_channel?: boolean
  /** ``GET /api/spaces/{id}`` only: where a GLOBAL space is listed — the
   *  owner's signed list, read-only. ``null`` for any other tier or while
   *  no list is known yet. */
  gfs_servers?: SpaceGfsServer[] | null
  /** ``GET /api/spaces/{id}`` only: global but listed on no GFS ("global,
   *  not listed") — the SPA shows a banner until the owner picks one. */
  gfs_unlisted?: boolean
  /** ``GET /api/spaces/{id}`` only: is this household up to date with the
   *  space — ``{state, last_ok_at, waiting_to_send}`` for a member, ``null``
   *  for a follower (``features/spaces/spaceSync``). */
  sync?: SpaceSyncWire | null
  /** ``GET /api/spaces`` rows: the caller's seat (``subscriber`` = follows). */
  my_role?: string
  /** Members (local + remote, never followers). ``GET /api/spaces/{id}``
   *  sends ``null`` when nobody declared a number: show none. */
  member_count?: number | null
  /** ``GET /api/spaces/{id}``: followers; ``null`` when not known or when
   *  the space takes no followers (show none). */
  follower_count?: number | null
  /** ``GET /api/spaces`` rows: newest feed post, else when the space was
   *  created here (naive UTC). */
  last_activity_at?: string | null
  /** ``GET /api/spaces`` rows: posts by others since the caller last
   *  viewed the Feed (0 before the first visit). */
  unread_posts?: number
  /** ``GET /api/spaces`` rows: what waits for the caller (the More badge's
   *  total) — ``null`` unless they are owner / admin / moderator. */
  needs_you?: number | null
  /** ``GET /api/spaces`` rows: "Some posts may be missing" — the list's
   *  dot (``sync.may_be_missing``; never for a follower). */
  sync_may_be_missing?: boolean
  /** v_97 — the space's GFS channel ring holds items not fetched yet (a
   *  heads ping, ``space.activity``); cleared once the space is opened. */
  new_activity?: boolean
  /** The uploaded icon (signed), ``null`` without one. */
  icon_url?: string | null
}

/** One GFS a global space is listed on, as every member sees it. */
export interface SpaceGfsServer {
  display_name: string
  inbox_url: string
  /** This household holds an active connection to that GFS. */
  connected: boolean
}

/** ``GET /api/spaces/{id}/gfs-servers`` — the owner's picker. */
export interface SpaceGfsServersView {
  space_type: Space['space_type']
  /** ``listing`` — a global space's listings; ``channel`` — a private
   *  space's channel servers (never listed anywhere). */
  mode?: 'listing' | 'channel'
  /** Connection ids that list the space (``channel``: its channel servers). */
  gfs_ids: string[]
  /** The server's cap on GFSs per space. */
  max: number
  /** Global, but listed on no GFS. */
  unlisted: boolean
  servers: SpaceGfsServer[] | null
  /** Every connection holding a listing of the space, whatever the
   *  connection's state (a pending / suspended one included, so its
   *  listing can still be withdrawn). */
  listings: {
    gfs_id: string
    display_name: string
    inbox_url: string
    connection_status: GfsConnection['status']
    listing_status: GfsSpacePublication['status']
    /** The link a stranger opens to see the space there: the pinned
     *  viewer's space page (``{viewer}/v/<hash>/#v=space&g=…&s=…``), else
     *  the GFS's own ``/spaces/{id}`` page. ``null`` while the listing
     *  isn't live (pending, banned, or the connection isn't active). */
    public_url?: string | null
  }[]
  /** Every active connection of this household — what can be added. */
  available: {
    gfs_id: string
    display_name: string
    inbox_url: string
    listed: boolean
    listing_status: GfsSpacePublication['status'] | null
    /** ``channel`` mode: whether the server can carry a private channel. */
    channel_capable?: boolean
  }[]
  /** ``channel`` mode: every chosen server, whatever its state (so the owner
   *  can see and drop one that is suspended or no longer carries channels). */
  chosen?: {
    gfs_id: string
    display_name: string
    inbox_url: string
    connection_status: GfsConnection['status']
    channel_capable: boolean
  }[]
}

/** A space feature's access level (``SpaceFeatureAccess`` server-side). */
export type SpaceAccessLevel = 'open' | 'moderated' | 'admin_only'

export interface SpaceFeatures {
  calendar: boolean
  /** A shared weekly timetable (e.g. a class schedule) in the Calendar
   *  tab — members read it, owners / admins edit it. Opt-in; absent →
   *  treat as false. */
  timetable?: boolean
  todo: boolean
  /** When true, the space exposes the per-member GPS map (§23.8.6).
   *  Each member must additionally opt in via PATCH
   *  /api/spaces/{id}/members/me/location-sharing. HA-defined zone
   *  names never reach a space-bound payload — the per-space zone
   *  catalogue (§23.8.7) is what labels GPS pins. */
  location: boolean
  /** Privacy tier for the per-space map (§23.8.6). Only meaningful
   *  when ``location`` is true. ``'gps'`` (default) broadcasts 4dp
   *  GPS to the space; ``'zone_only'`` makes the originating
   *  instance match GPS to a space-defined zone (§23.8.7) and
   *  broadcast only the zone label — raw coordinates never leave
   *  the originating household. */
  location_mode?: 'gps' | 'zone_only'
  stickies: boolean
  pages: boolean
  /** Per-space gallery tab (§23.119). When false the gallery tab is
   *  hidden in the SPA shell; existing albums remain in storage. */
  gallery: boolean
  /** Per-space Bazaar tab (§23.15). When false the marketplace tab is
   *  hidden and new listings are rejected; existing listings remain. */
  bazaar?: boolean
  /** The space chat (Feed tab → Feed | Chat, members only). Absent → on
   *  (the backend default); off hides it and refuses new messages. */
  chat?: boolean
  /** Per-feature access levels (§4.3): who may create / edit / delete.
   *  ``admin_only`` → owners and admins; ``moderated`` queues members'
   *  posts for review (posts only today). Absent on an older host → open. */
  posts_access: SpaceAccessLevel
  pages_access?: SpaceAccessLevel
  tasks_access?: SpaceAccessLevel
  stickies_access?: SpaceAccessLevel
  calendar_access?: SpaceAccessLevel
  /** Admin opt-in: may strangers follow this space read-only at all?
   *  This — not `join_mode` — is what makes a public / global space
   *  publicly readable. Off by default: nothing is relayed, no content
   *  key is sealed to a follower, and Subscribe is refused. Absent →
   *  treat as false. */
  allow_subscribers?: boolean
  /** Subscriber-engagement opt-ins (§23.49). Subscribers are
   *  read-only by default; admins flip these to let followers leave
   *  reactions / comments without promoting them to full members.
   *  Only meaningful while `allow_subscribers` is on. */
  allow_subscriber_comment?: boolean
  allow_subscriber_react?: boolean
  /** Owner opt-in (delegated-admin epic, Phase 1a). When true the owner
   *  has authorised the space's admins to act on the owner's behalf
   *  (moderate / invite / publish) while the owner is offline. Defaults
   *  false (least-privilege). Absent → treat as false. */
  delegated_admin_authority?: boolean
  /** Owner-only, PRIVATE spaces: whether the space uses a connection
   *  server at all. On — connection-server invite links work and member
   *  households reach each other through the server while the host is
   *  offline. Off (the default) — only internal links, and the space
   *  never touches a connection server. Absent → treat as false. */
  private_gfs?: boolean
  /** Post types members may compose in this space (§23.49). An admin
   *  toggles these in space settings to hide post kinds the space
   *  doesn't want (e.g. no polls). Absent → treat as all-allowed
   *  (a freshly-stubbed remote space before the host's config lands). */
  allowed_post_types?: string[]
  /** "Games allowed here" (group play, v_77): the app ids people may
   *  start as a game in this space. Empty / absent → no games. */
  allowed_apps?: string[]
}

/** Per-space display zone (§23.8.7). Members' GPS pins are matched to
 *  zones client-side for display; the wire never carries
 *  preprocessed "member X is in zone Y" labels. */
export interface SpaceZone {
  id: string
  space_id: string
  name: string
  latitude: number
  longitude: number
  radius_m: number
  color: string | null
  /** One emoji shown with the zone, or null for none. */
  icon: string | null
  created_by: string
  created_at: string
  updated_at: string
}

/** One household zone — ``GET /api/household/zones``. Admins edit the
 *  native ones; ``read_only`` rows (``external_id`` set) are synced from
 *  Home Assistant. At most one zone is the household's Home. */
export interface HouseholdZone {
  id: string
  name: string
  latitude: number
  longitude: number
  radius_m: number
  color: string | null
  /** One emoji shown with the zone, or null for none. */
  icon: string | null
  is_home: boolean
  /** The platform entity it mirrors (``zone.work``), or null when the
   *  zone was made in Social Home. */
  external_id: string | null
  read_only: boolean
  created_at: string
  updated_at: string
}

export interface ConversationMemberPreview {
  user_id: string
  username: string
  display_name: string
  picture_url: string | null
}

export interface Conversation {
  id: string
  type: 'dm' | 'group_dm'
  name: string | null
  last_message_at: string | null
  /** When true, HA automations may post system messages into this DM via
   *  the bot-bridge (authenticated with the user's own API token). */
  bot_enabled?: boolean
  /** Other members (not including the caller) — populated by
   *  ``GET /api/conversations`` so the inbox can render avatar stacks
   *  + a peer-name fallback when ``name`` is null. */
  members?: ConversationMemberPreview[]
  member_count?: number
  /** Unread message count for the caller. Populated by
   *  ``GET /api/conversations`` so the inbox can render per-row
   *  chips and the sidebar can sum across rows for the Chats badge. */
  unread?: number
  /** The caller's own mute (UTC ISO 8601; ``9999-…`` = until they turn
   *  it back on), ``null`` when not muted. Muted rows still count
   *  ``unread`` but raise no bell / push and stay out of the Chats badge. */
  muted_until?: string | null
  /** Groups: the caller's own level — every message, or only @-mentions. */
  notif_level?: 'all' | 'mentions'
  /** An "Ask the seller" thread (v_73): the listing it is about and the
   *  thread's state; ``null`` / absent for every other conversation. */
  bazaar_listing?: ListingThreadInfo | null
}

/** The listing card + state of an "Ask the seller" thread, for one viewer
 *  (``bazaar_listing`` on a ``GET /api/conversations`` row). */
export interface ListingThreadInfo {
  post_id: string
  space_id: string
  title: string
  mode: BazaarMode
  status: BazaarStatus
  price: number | null
  start_price: number | null
  winning_price: number | null
  currency: string
  /** The first photo, signed. */
  image_urls: string[]
  seller_user_id: string
  /** The viewer's side of the thread. */
  role: 'buyer' | 'seller'
  other_user_id: string
  /** Either side may still write (until 14 days after the listing ended). */
  writable: boolean
  /** When it turns (turned) read-only; ``null`` while the listing is active. */
  closes_at: string | null
}

/** ``POST /api/bazaar/{id}/ask`` — where "Ask the seller" leads. */
export interface BazaarAskResult {
  kind: 'dm' | 'thread'
  conversation_id: string
}

/** One row of ``GET /api/bazaar/{id}/threads``. */
export interface BazaarThreadRow {
  conversation_id: string
  other_user_id: string
  other_display_name: string | null
  unread: number
  last_message_at: string | null
  writable: boolean
  closes_at: string | null
}

export interface Message {
  id: string
  sender_user_id: string
  content: string
  /** ``"text" | "image" | "video" | "file" | "audio" | "transcript" |
   *  "location" | "call_event"`` — keep ``string`` so future
   *  additions don't require a SPA-side type bump. */
  type: string
  media_url: string | null
  /** ``"image"``/``"video"``/``"file"`` only: original filename + IANA
   *  MIME type + raw byte count of the full media. The SPA uses
   *  ``mime_type`` to pick the render branch (``image/*`` → inline
   *  ``<img>``, ``video/*`` → ``<video>``, everything else → file
   *  pill with a glyph). ``null`` on legacy / non-media messages. */
  file_name?: string | null
  mime_type?: string | null
  file_size_bytes?: number | null
  /** Cross-household sync state. ``"pending"`` = the bubble currently
   *  renders the small preview embedded in the federation envelope
   *  and is waiting for the matching full-bytes blob. ``"failed"`` =
   *  the sender's outbox exhausted its retry budget. ``null`` on
   *  same-household messages or once the full bytes have arrived. */
  media_sync_status?: 'pending' | 'failed' | null
  /** Background-transcode state for ``video`` messages — ``'processing'``
   *  while the worker encodes, ``'ready'`` once playable. Distinct from
   *  :attr:`media_sync_status` (cross-household blob transfer). Absent on
   *  non-video messages and on older payloads (treated as ready). */
  media_status?: 'processing' | 'failed' | 'ready'
  /** Signed ``.webp`` poster URL for ``video`` messages — shares a UUID
   *  stem with :attr:`media_url`'s ``.webm``. Absent on non-video
   *  messages and older payloads. */
  media_thumbnail_url?: string
  /** SPA-only fields set on the optimistic ``tmp-...`` bubble when
   *  its background ``POST`` fails. Never reach the wire / server. */
  send_failed?: boolean
  send_failed_reason?: string
  reply_to_id: string | null
  /** Per-user emoji reactions on this DM message. Each row is one
   *  emoji from one reactor. The SPA aggregates by glyph for the
   *  reaction strip; ``user_id === currentUser.user_id`` flags the
   *  caller's own reaction (so a second tap on the same chip toggles
   *  it off). */
  reactions?: { user_id: string; emoji: string }[]
  deleted: boolean
  created_at: string
  edited_at: string | null
}

/** One person who acted on a notification row (their name as held then). */
export interface NotifActor {
  id: string
  name: string | null
}

/** A notification row's render inputs (0129): who acted since it was last
 *  read, newest first; how many people; events since last read (``new``)
 *  and in all (``total``); the space's name when it was written. */
export interface NotifParams {
  actors: NotifActor[]
  actor_count: number
  new: number
  total: number
  space_name?: string | null
  /** A "Needs you" item: why it can't be decided with one tap (``edge``,
   *  ``unpaired``, ``admin``, ``age``) — it offers "Review" instead. */
  flags?: string[]
  /** A "Needs you" item someone handled: how it ended and who ended it
   *  (``null``: the viewer themself, or nobody). It left the section. */
  handled?: NotifHandled | null
  /** A group game's row (v_76): how many people besides the reader were
   *  invited / joined / play ("… and 3 others"). */
  others?: number | null
  /** A "new photos" row (gallery D9): how many photos and videos it tells
   *  of, and the album's name. */
  items?: number | null
  album?: string | null
}

/** How a "Needs you" item ended. */
export interface NotifHandled {
  outcome: 'approved' | 'declined' | 'accepted' | 'expired' | 'withdrawn' | 'done'
  by: NotifActor | null
}

export interface Notification {
  id: string
  type: string
  title: string
  body: string | null
  link_url: string | null
  read_at: string | null
  created_at: string
  /** What the row is about (``<kind>:<id>``) — ``null`` on a row from
   *  before 0129. Opening the row reads every row about it. */
  object_key?: string | null
  /** The space the thing lives in. */
  space_id?: string | null
  /** Who acted (newest first), the counts and the space's name — the row
   *  renders its sentence from these (``null`` before 0129). */
  params?: NotifParams | null
  new_count?: number
  total_count?: number
  /** The Settings kind the row falls under (D4) — its "…" menu turns it
   *  down. ``null`` for a type no kind files. */
  kind?: NotifKind | null
}

/** Settings → Notifications kinds (D4). */
export type NotifKind =
  | 'messages' | 'replies' | 'needs_you' | 'plans'
  | 'about_you' | 'games' | 'reactions' | 'activity'

export interface ShoppingItem {
  id: string
  text: string
  completed: boolean
  created_by: string
  created_at: string
  completed_at?: string | null
  /** Free-form store / shop name (``"Aldi"``, ``"Bakery"``, …). The
   *  SPA groups items by this when "Group by store" is on; ``null``
   *  / undefined lands in the trailing "No store" section. */
  store?: string | null
}

/** A row in the household's shopping-store catalogue. Carries only
 *  what the SPA needs for the grouped view: the name and the
 *  household-defined position in the list. */
export interface ShoppingStore {
  name: string
  sort_order: number
}

export interface CalendarEvent {
  id: string
  calendar_id: string
  summary: string
  description: string | null
  start: string
  end: string
  all_day: boolean
  attendees?: string[]
  created_by: string
  /** ``remote_invite``: this household's copy of another household's
   *  invite, which its invitee answers. ``local`` (or absent, older
   *  servers) otherwise. */
  origin?: 'local' | 'remote_invite'
  /** RFC 5545 RRULE string for recurring events. ``null`` for one-off events. */
  rrule?: string | null
  /** Phase C: optional per-occurrence "going" capacity. ``null`` = no
   *  cap (open RSVP); integer = host approval required for "going",
   *  overflow lands on waitlist. */
  capacity?: number | null
  /** Whether this event invites a yes/no/maybe response from
   *  ``attendees``. Household events default to ``false`` — they're
   *  just placed on the assigned member's calendar. The host opts in
   *  via the dialog's "Ask invitees to respond" checkbox. Space
   *  events with ``capacity`` set behave as if RSVP is enabled. */
  rsvp_enabled?: boolean
  /** Optional cover image URL (relative ``/api/media/{filename}``).
   *  Renders at the top of EventPostCard on the feed and as a
   *  horizontal thumbnail in the calendar list view. */
  cover_url?: string | null
  /** Free-form location (venue, address, room name, conference URL).
   *  Surfaces under the event title on the card and is emitted on ICS
   *  export. ``null`` means "no location". */
  location?: string | null
  /** IANA timezone the host had in mind when they created the event
   *  (``"Europe/Berlin"``, ``"America/New_York"``). The SPA renders
   *  the event in this wall clock via ``formatEventTime`` and
   *  annotates "≈ HH:MM your time" when the viewer's tz differs.
   *  Defaults to ``"UTC"`` server-side so a missing field still
   *  resolves consistently. */
  tz?: string
  /** Client-stamped grouping uuid. The composer mints one before a
   *  multi-target fan-out and ships it on every ``POST`` in the
   *  batch; every resulting row carries the same value. The
   *  agenda's :func:`groupSharedEvents` prefers this when both rows
   *  have it (intent-driven), falling back to the content-key
   *  heuristic for legacy / sub-version rows. ``null`` for
   *  single-target events and externally-imported rows. Issue #327. */
  client_event_uuid?: string | null
  /** **Authoritative** copy set of a shared event — every row that
   *  shares this event's ``client_event_uuid``, regardless of which
   *  calendars the SPA happens to have loaded. Server-built and
   *  ordered oldest-first (``created_at, id``), with at most one
   *  entry per ``calendar_id`` — the ``ux_calendar_events_fanout``
   *  partial unique index (migration 0047) makes a second local copy
   *  on one calendar impossible. ``[]`` for an event with no
   *  ``client_event_uuid`` (legacy / ICS-imported rows that still rely
   *  on the content-key grouping) and for space events. Never carries
   *  cross-household ``remote_invite`` mirrors. Anything that WRITES
   *  (the edit dialog's full sync) must read this, never the
   *  ``_grouped_*`` render artifacts below. */
  copies?: { event_id: string; calendar_id: string; owner_username: string }[]
  /** Space events read via ``GET /api/calendars/events/{id}`` only:
   *  whether the caller may RSVP (``false`` for a read-only subscriber
   *  or an archived space). A UI hint — the RSVP route enforces it.
   *  Absent elsewhere; treat absent as "may RSVP". */
  can_rsvp?: boolean
  /** Space events via ``GET /api/calendars/events/{id}`` and each row
   *  of ``GET /api/spaces/{id}/calendar/events``: whether the caller may
   *  edit / delete it (a writable seat + the calendar's access level,
   *  §4.3). Absent → leave the creator's Edit as it was; the space
   *  agenda offers Delete only on ``true``. */
  can_edit?: boolean
  /** SPA-only group key, set by :func:`groupSharedEvents`. The composer
   *  fans out a multi-attendee event as one ``POST`` per picked
   *  calendar, which lands as N rows in the DB with the same
   *  ``summary`` / ``start`` / ``end`` / ``created_by`` / ``description``
   *  / ``location`` / ``cover_url``. The grouper merges them into a
   *  single rendered row whose ``_grouped_calendar_ids`` lists every
   *  underlying row's ``calendar_id`` and ``_grouped_event_ids`` lists
   *  the matching DB ids — used to render multi-owner chips on the
   *  agenda. Never reaches the wire.
   *
   *  **Render-time only.** These list the rows that were *loaded and
   *  merged for this render* — i.e. the copies on the currently
   *  VISIBLE calendars. They are NOT the authoritative copy set: a
   *  shared event whose other holders' calendars are hidden merges
   *  into a single-entry group. Use :attr:`copies` for anything that
   *  drives writes; treating these as the copy set is what duplicated
   *  shared events across every member's calendar on edit. */
  _grouped_calendar_ids?: string[]
  _grouped_event_ids?: string[]
}

/** Per-event reminder configured by a user (Phase D). */
export interface EventReminder {
  event_id: string
  user_id: string
  occurrence_at: string
  minutes_before: number
  fire_at: string
  sent_at: string | null
}

/** Per-(event, user, occurrence) RSVP row (Phase A+C). */
export interface EventRsvp {
  user_id: string
  status: 'going' | 'maybe' | 'declined' | 'requested' | 'waitlist'
  occurrence_at: string
  updated_at: string
}

export interface TaskItem {
  id: string
  list_id: string
  title: string
  description: string | null
  status: 'todo' | 'in_progress' | 'done'
  position: number
  due_date: string | null
  assignees: string[]
  created_by: string
  created_at?: string
  updated_at?: string
  /** ``null`` = no priority. Optional only for older fixtures / peers. */
  priority?: TaskPriority | null
  /** Free-form tags, ≤ 10 × ≤ 32 chars, de-duplicated case-insensitively. */
  labels?: string[]
  /** Set when the task was archived (soft-hidden); archived tasks are
   *  not counted as open. */
  archived_at?: string | null
}

export type TaskPriority = 'low' | 'medium' | 'high' | 'urgent'

export interface TaskListEntry {
  id: string
  name: string
  created_by?: string
  /** Open (not done, not archived) tasks, counted by the server when the
   *  roster was fetched — the Organize hub's chip for lists it never
   *  loaded. Absent on a list created since (it has none). */
  open_count?: number
}

/** One row of `GET /api/household/spaces` (Browse › Your household): a
 *  space this household hosts that the caller may find. Never private. */
/** A local community's area: centre (4 dp) + radius in km. Households
 *  join only while their home (rounded to ~1 km, carried by the join with
 *  consent) lies inside. */
export interface LocalArea {
  lat: number
  lon: number
  radius_km: number
}

/** What a paired household learns about another household's local
 *  community: "within X km". No centre and no verdict — the host decides
 *  on the ~1 km location a join carries. */
export interface PeerLocalCommunity {
  radius_km: number
}

export interface HouseholdSpaceRow {
  space_id: string
  name: string
  description: string | null
  emoji: string | null
  space_type: 'household' | 'public' | 'global'
  join_mode: 'invite_only' | 'open' | 'request'
  category: string
  allow_subscribers: boolean
  min_age: number
  /** Members (local + remote, never followers). */
  member_count: number
  /** Followers of the space; ``null`` when it takes no followers. Absent
   *  from an older backend. */
  follower_count?: number | null
  /** The caller's role, `null` when they hold no seat. */
  role: string | null
  /** A local community's area, `null` otherwise. */
  local_area?: LocalArea | null
}

export interface DirectoryEntry {
  /** Unique id of the listed space (host's side). */
  space_id: string
  /** The host household's id — for routing a join request, never shown. */
  host_instance_id: string
  /** The host household's name, from a pairing; ``null`` when we don't
   *  know it (a GFS directory carries none). Show it via ``hostLabel``. */
  host_display_name: string | null
  /** True when we've already CONFIRMED-paired with this host. */
  host_is_paired: boolean
  name: string
  description: string | null
  emoji: string | null
  /** The space's uploaded picture (signed). Only a space of this
   *  household carries it (the About page builds the entry from
   *  ``GET /api/spaces/{id}``); a directory row has none. */
  icon_url?: string | null
  /** Members, as the host household declares them — ``null`` when it
   *  declared none (an older host or GFS): show no number, never 0. */
  member_count: number | null
  /** Followers, as the host declares them — ``null``/absent when unknown
   *  (an older host) or when the space takes no followers. Shown only
   *  with ``followersShown``. */
  follower_count?: number | null
  /** Local/household spaces use the same shape — scope tells us which
   *  browser tab / chip to surface the card in. ``'private'`` never comes
   *  from a directory (private spaces are not listed); only the landing
   *  page builds it, for a member opening their own private space. */
  scope: 'private' | 'household' | 'public' | 'global'
  /** How a person becomes a posting MEMBER. Says nothing about whether
   *  the content is readable — see `allow_subscribers`. */
  join_mode: 'invite_only' | 'open' | 'request'
  /** The host's readability opt-in — three states, not two.
   *
   *  `true`  ⇒ readable: Subscribe is offered.
   *  `false` ⇒ private: the 🔒 "content is private" chip shows.
   *  absent  ⇒ UNKNOWN: no chip, no Subscribe. The peer "From friends"
   *            directory does not carry the flag, and `GET /api/spaces`
   *            (the list) ships no features block — claiming either answer
   *            there would be a guess. Subscribe needs an explicit `true`,
   *            so an older backend never advertises one that 403s. */
  allow_subscribers?: boolean
  min_age: number
  /** Discovery category (e.g. ``'gaming'``). ``'general'``/absent =
   *  unspecified — the card surfaces no category chip in that case. */
  category?: string
  /** Present only on `scope === 'household'` rows built from your own
   *  space list — lets the card surface "Open" when already a member. */
  already_member?: boolean
  /** Outgoing request pending (your request-to-join hasn't been decided
   *  yet). Surfaces as a disabled "Request pending" button. */
  request_pending?: boolean
  /** Asked through the GFS, approved, the seat still being made (v_84):
   *  "Approved, joining…" instead of "Requested". */
  request_joining?: boolean
  /** The request out is a follow this page sent (its host seats it on its
   *  own): "Following…" beside the way to join, not "Requested". */
  follow_pending?: boolean
  /** Asked through the GFS lately and the host answered "busy" (no room
   *  for more requests right now), not asked again since: "Ask to join"
   *  with a "try again later" note. */
  request_busy?: boolean
  /** Global rows only (v_84): the GFS listing carries a verified join
   *  contact for its host, so "Ask to join" goes through the GFS without a
   *  pairing. */
  gfs_askable?: boolean
  /** Caller has a read-only subscription (``role='subscriber'`` row in
   *  ``space_members``). Distinct from ``already_member``: a subscriber
   *  gets the content stream but can't post, comment, or react. */
  already_subscribed?: boolean
  /** A local community's area WITH its centre — only on rows of a space
   *  this household hosts (its own people see the centre). */
  local_area?: LocalArea | null
  /** Paired rows only: a local community hosted by that household — its
   *  radius only. A join to it carries our home rounded to ~1 km, with the
   *  person's consent. Never a centre. */
  local_community?: PeerLocalCommunity | null
  /** Global rows only: the space's place pin, as its GFS lists it — the
   *  distance to it is worked out in this browser, for sorting only. */
  lat?: number | null
  lon?: number | null
  /** Global rows only: the owner's radius hint beside the pin ("best for
   *  people within …") — compared in this browser; never enforced. */
  radius_km?: number | null
}

export interface RemoteInvite {
  invite_token: string
  space_id: string
  inviter_user_id: string
  inviter_instance_id: string
  space_display_hint: string | null
  expires_at: string | null
  created_at: string
}

export interface LocalInvite {
  invitation_id: string
  space_id: string
  /** Inviter's local ``user_id`` (a same-household admin). */
  invited_by: string | null
  /** The inviter's display name; ``null`` when the user is gone. */
  invited_by_display_name?: string | null
  expires_at: string | null
  created_at: string
  /** Landing fields of the space invited to — ``null`` when the space
   *  row is gone. ``space_icon_url`` is signed, ``null`` without an icon. */
  space_name?: string | null
  space_emoji?: string | null
  space_description?: string | null
  space_icon_url?: string | null
  member_count?: number | null
}

export interface GfsConnection {
  id: string
  gfs_instance_id: string
  display_name: string
  inbox_url: string
  status: 'pending' | 'active' | 'suspended'
  paired_at: string
  published_space_count: number
  /** Live WebSocket liveness from the supervisor — distinct from the
   *  stored ``status`` (the pairing state). True only when a socket is
   *  actually open right now. */
  connected?: boolean
  /** Last auth/close reason when not connected (e.g. ``auth-failed`` —
   *  older GFS builds sent ``unknown-instance`` / ``bad-signature`` —
   *  ``ts-skew``); null when connected or never errored.
   *  GFS-controlled — render only via mapped strings or escaped text. */
  last_error?: string | null
  /** The server proved (signed) that it relays household envelopes — a
   *  ``url_gfs`` / ``gfs`` pairing code needs one. Cache-backed and only
   *  ever ``true`` for an ``active`` row; absent on older backends. */
  envelope_relay?: boolean
}

export interface GfsSpacePublication {
  space_id: string
  gfs_connection_id: string
  /** Only the admin ``/api/gfs/publications`` view carries this; the
   *  per-space ``/api/spaces/{id}/publications`` endpoint omits it. */
  gfs_display_name?: string
  published_at: string
  /** ``active`` = live & discoverable; ``pending`` = held for GFS
   *  moderator approval (not yet discoverable); ``banned`` = removed /
   *  rejected by the GFS. */
  status: 'active' | 'pending' | 'banned'
}

export interface Page {
  id: string
  title: string
  content: string
  created_by: string
  created_at: string
  updated_at: string
  last_editor_user_id: string | null
  last_edited_at: string | null
  space_id: string | null
  cover_image_url: string | null
  locked_by: string | null
  locked_at: string | null
  lock_expires_at: string | null
  /** Space pages: concurrent edits from other households wait for a
   *  resolution (v_48). Set on the list and the detail. */
  in_conflict?: boolean
  /** Space page detail: the open conflict's versions, ``null`` without. */
  conflict?: PageConflict | null
  /** Space pages (v_48): the host's sequence number of this version. */
  seq?: number
  /** Space pages: the version this household's unacknowledged edit was
   *  based on — ``null`` when there is none. */
  base_seq?: number | null
  /** Space pages: this household's edit is saved here but still waits for
   *  the space's host to sequence it. */
  pending?: boolean
}

/** One version of an open space-page conflict (§4.4.4.1, v_48). */
export interface PageConflictSide {
  /** ``sha256:…`` version id — what ``resolve-conflict`` names. */
  hash: string
  title: string
  content: string
  /** Who wrote this version. */
  by: string
  /** When the host recorded it. */
  at: string
  cover_image_url?: string | null
  /** The host version its author edited from. */
  base_seq?: number
}

export interface PageConflict {
  sides: PageConflictSide[]
  /** The version the page shows meanwhile (the same on every household). */
  current_hash: string
}

export interface PageVersion {
  id: string
  page_id: string
  version: number
  title: string
  content: string
  edited_by: string
  edited_at: string
  space_id: string | null
  cover_image_url: string | null
}

export interface EditLock {
  locked_by: string
  locked_at: string | null
  lock_expires_at: string | null
}

export type BazaarMode = 'fixed' | 'offer' | 'bid_from' | 'negotiable' | 'auction'
export type BazaarStatus = 'active' | 'sold' | 'expired' | 'cancelled'

export interface BazaarListing {
  post_id: string
  space_id: string
  seller_user_id: string
  mode: BazaarMode
  title: string
  description: string | null
  image_urls: string[]
  end_time: string
  currency: string
  status: BazaarStatus
  price: number | null
  start_price: number | null
  step_price: number | null
  winner_user_id: string | null
  winning_price: number | null
  sold_at: string | null
  created_at: string
  /** ``GET /api/bazaar/{id}`` only: may the viewer bid / make an offer
   *  (a writer seat in the listing's space)? ``false`` for a follower,
   *  who looks and saves but doesn't trade. Absent → assume yes. */
  viewer_can_trade?: boolean
  /** ``GET /api/bazaar/{id}`` only: the seller's questions and answers
   *  (v_75), in display order. Absent on list rows. */
  faq?: BazaarFaqEntry[]
  /** ``GET /api/bazaar/{id}`` only: what a card shows, in the one read —
   *  the bids (reasons only for the seller and that bidder), the viewer's
   *  own offers (every offer for the seller) and the viewer's saved flag. */
  bids?: BazaarBid[]
  offers?: BazaarOffer[]
  viewer_saved?: boolean
}

/** One question and its answer on a listing (v_75). Never names who
 *  asked; only the seller writes them. */
export interface BazaarFaqEntry {
  entry_id: string
  question: string
  answer: string
  position: number
}

export interface BazaarBid {
  id: string
  listing_post_id: string
  bidder_user_id: string
  amount: number
  message: string | null
  accepted: boolean
  rejected: boolean
  rejection_reason: string | null
  withdrawn: boolean
  created_at: string
}

export type BazaarOfferStatus = 'pending' | 'accepted' | 'rejected' | 'withdrawn'

export interface BazaarOffer {
  id: string
  listing_post_id: string
  offerer_user_id: string
  amount: number
  message: string | null
  status: BazaarOfferStatus
  created_at: string
  responded_at: string | null
  /** The seller's words when declined — only the seller and the offerer
   *  ever get the row. ``null``: no reason given. */
  rejection_reason?: string | null
}

// ─── Timetables (household school timetables, "Stundenplan") ─────────
// Mirror ``socialhome/domain/timetable.py`` ``to_wire_dict`` /
// ``timetable_view_dict`` / ``resolved_*_to_dict``. Weekdays are
// 0 = Mon … 6 = Sun; times are ``"HH:MM"``; dates ``"YYYY-MM-DD"``.

/** Theme colour token — never a hex value (the SPA maps it to a tint). */
export type TimetableColor =
  | 'terracotta' | 'amber' | 'olive' | 'moss' | 'teal' | 'sky'
  | 'indigo' | 'violet' | 'rose' | 'slate' | 'sand' | 'coral'

export type TimetableEntryKind = 'lesson' | 'break'

export interface TimetableDefaults {
  lesson_minutes: number
  gap_minutes: number
  day_start: string
}

export interface TimetableEntry {
  id: string
  weekday: number
  start: string
  end: string
  kind: TimetableEntryKind
  label: string | null
  title: string | null
  room: string | null
  teacher: string | null
  note: string | null
  color: TimetableColor | null
  /** Exactly one emoji, for children who can't read yet. */
  icon: string | null
}

export interface TimetableOverride {
  id: string
  date: string
  kind: 'cancel' | 'replace' | 'add'
  entry_id: string | null
  start: string | null
  end: string | null
  entry_kind: TimetableEntryKind
  label: string | null
  title: string | null
  room: string | null
  teacher: string | null
  note: string | null
  color: TimetableColor | null
  icon: string | null
}

export interface TimetableValidity {
  valid_from: string | null
  valid_until: string | null
  excluded_weeks: string[]
}

export interface Timetable {
  schema: number
  id: string
  name: string
  created_by: string
  created_at: string
  updated_at: string
  updated_by: string | null
  version: number
  week_start: 0 | 6
  tz: string
  color: TimetableColor | null
  days: number[]
  defaults: TimetableDefaults
  entries: TimetableEntry[]
  overrides: TimetableOverride[]
  validity: TimetableValidity
  assignees: string[]
  /** Computed by the REST view in the timetable's tz; absent on the
   *  ``timetable.changed`` WS frame (the bare wire dict). */
  active_this_week?: boolean
  valid_today?: boolean
}

export interface EffectiveLesson {
  source_id: string
  date: string
  start: string
  end: string
  kind: TimetableEntryKind
  label: string | null
  title: string | null
  room: string | null
  teacher: string | null
  note: string | null
  color: TimetableColor | null
  icon: string | null
  status: 'normal' | 'cancelled' | 'changed' | 'added'
  override_id: string | null
  original: TimetableEntry | null
}

export interface ResolvedDay {
  date: string
  valid: boolean
  lessons: EffectiveLesson[]
}

export interface ResolvedWeek {
  anchor: string
  valid: boolean
  days: ResolvedDay[]
}
