# Architecture

How Social Home fits together. Distilled from §4 of `spec_work.md`
plus the current code under `socialhome/`.

For the wire-level federation protocol — envelopes, validation
pipeline, per-feature flows — see [`protocol/README.md`](./protocol/README.md).
This page covers the **system shape** behind that protocol: who runs
what, how identity works, how peers stay in sync, how spaces stay
encrypted across membership churn, and how the system recovers when
peers go offline.

## Topology

Each household runs one **Household Federation Server (HFS)**.
Households talk to each other directly, peer-to-peer. A central
**Global Federation Server (GFS)** is consulted only for tasks that
genuinely need a meeting point: public-space discovery, the encrypted
relay of public / global space content to followers, sealed household-to-
household envelopes (§D2b invite links, and the relay fallback for paired
households), and public moments and highlights for people outside
the mesh, including the SDP/ICE signalling of a public highlight's viewers
(`/gfs/highlight_rtc/*`). Push notifications come from each person's own
household, and two paired households signal their WebRTC DataChannel
with federation events inside their sealed envelopes, which a GFS may carry
only as ciphertext (see [push-relay.md](protocol/push-relay.md)). The GFS sees
routing metadata only — never plaintext content, and (since the
anonymous relay) not even which household relayed a space item: since
v_96 a space's content reaches a GFS only through the space's opaque
channel (a channel id, never the space; `publish-anon` names no
household).

For public highlights the GFS adds a **lazy-relay fallback tier**: a guest browser
always tries a direct WebRTC DataChannel to the author's SH first, and
only when that can't connect does the GFS proxy the framed stream over
HTTP — pushing a `relay_offer` to the still-online author, who streams
the byte-identical frames back through the GFS to the guest. The fallback
is author-online only; an offline author still yields "unavailable". One
framing module and one transient in-memory `RelayBridge` serve them, and
**the GFS stores zero highlight content bytes** — the bridge is a pure pipe, never an at-rest copy.
A public highlight link opens the **pinned viewer** — a static,
content-addressed page pinned by SRI on an origin no GFS runs (default:
the project's GitHub Pages, `[highlights] public_viewer_base_url`) — which
talks to the GFS cross-origin (CORS on the anonymous viewer routes only).
The GFS serves no code that reads the link's secret
([highlights_public.md](./protocol/highlights_public.md#pinned-viewer)).
The same viewer is the GFS's public face for non-members: its space
page, invite landing and Momentum profile redirect there
(`[server] public_viewer_base_url`, everything in the fragment) and are
rendered from the GFS's `/gfs/pages/*` JSON, in five languages; a GFS
without a viewer renders them itself, and its `/` landing always stays
its own ([the public pages](./protocol/highlights_public.md#the-public-pages-one-viewer-for-the-outside-world)).

Public moments that fan out to **followers** are encrypted from the GFS
(v_62): each author's household holds a random per-author generation root
ratcheted daily, seals every public moment once under a per-moment key
derived from it, and seals the current step key to each follower household's
key-wrap key; the GFS routes the one ciphertext by author, and each sealed
key to the one household it names (keeping the latest for a household that
is offline)
([`protocol/momentum_public.md`](protocol/momentum_public.md#encryption-posture-v_62)).
A stranger sees a public moment only through its **share link**: the pinned
viewer fetches the moment's sealed share copy and file from the GFS and opens
them with that moment's item key from the URL fragment; the GFS's
`/moments/{user}` page shows the profile and a Follow button only
([`protocol/momentum_public.md`](protocol/momentum_public.md#share-links)).

```mermaid
flowchart LR
    subgraph HFS_A["HFS (household A)"]
        A_app["wirehawk app"]
        A_db[(SQLite)]
        A_pc[("PeerConnection")]
        A_app --- A_db
        A_app --- A_pc
    end
    subgraph HFS_B["HFS (household B)"]
        B_app["wirehawk app"]
        B_db[(SQLite)]
        B_pc[("PeerConnection")]
        B_app --- B_db
        B_app --- B_pc
    end
    subgraph GFS["GFS (public relay)"]
        G_dir["public-space directory"]
        G_relay["encrypted follower relay"]
        G_hl["public-highlight signalling<br/>(viewer SDP/ICE)"]
        G_bridge["RelayBridge<br/>(transient, stores nothing)"]
    end
    V_pub["Public guest<br/>(browser)"]

    A_pc -- "WebRTC DataChannel" --> B_pc
    A_app -- "HTTPS inbox<br/>(fallback)" --> B_app

    A_app -. "publish / subscribe" .-> G_dir
    B_app -. "subscribe" .-> G_dir
    A_app -. "space content<br/>(sealed)" .-> G_relay

    V_pub -. "SDP/ICE" .-> G_hl
    G_hl -. "relay" .-> A_app
    V_pub -- "WebRTC DataChannel (direct)" --> A_pc
    V_pub -. "relay fallback (HTTP)" .-> G_bridge
    A_app -. "framed stream" .-> G_bridge
```

A single HFS can run in three platform modes, selected by `SH_MODE`:

| Mode | Adapter | When |
|---|---|---|
| `standalone` | `StandaloneAdapter` | Direct deploy: local users, password auth, no Home Assistant. |
| `ha` | `HaAdapter` | HA Core + REST: SH talks to a Home Assistant install via REST, but is *not* itself an add-on. |
| `haos` | `HaosAdapter` | HA Supervisor add-on: runs inside HAOS with Ingress auth and Supervisor APIs. |

Mode-specific code lives in `socialhome/platform/{standalone,ha,haos}/`.
Route handlers and services consume the adapter through Provider
Protocols (`AuthProvider`, `UserDirectory`, `PushProvider`, …) plus
a `capabilities` set, never by branching on `config.mode`. See
`socialhome/platform/adapter.py`.

Push (§25.3) fans out to every registered surface: Web Push (browsers,
VAPID) and the platform adapter's `PushProvider`. In `ha` / `haos` mode
that provider targets the user's **HA Companion app** via the notify
service they set per-user in Settings → Notifications
(`preferences.ha_notify_service`, e.g. `notify.mobile_app_<device>`).
HA names that service after the *device*, not the username, so there is
no auto-derived default — an unset value skips HA-app push for that user,
and a configured-but-wrong service is logged at WARNING (not silently
dropped). The push carries only the Companion keys whose contract is
verified ([notifications-basic](https://companion.home-assistant.io/docs/notifications/notifications-basic),
checked against the push relay `home-assistant/mobile-apps-fcm-push`):
`tag` — the bell's `type:link` tag hashed to `socialhome-<32 hex>`, since
iOS turns it into `apns-collapse-id` (≤ 64 bytes) — so a repeat replaces
itself on the phone, and `url` (iOS) / `clickAction` (Android) for the tap.
Once a push no longer needs attention (read anywhere, handled by another
admin, a call answered) `PushProvider.withdraw` sends the Companion
`clear_notification` for its tag, and Web Push devices on Chromium get a
content-free withdraw push their service worker acts on
([push-relay.md](protocol/push-relay.md#withdrawing-a-push)).
A relative URL opens in Home Assistant's own frontend, so the adapter
decides (`companion_click_url`): `ha` → the absolute link on Social Home's
public origin (`get_public_base_url()`), which the SPA's cold load routes
as usual; `haos` → `/<app slug><link>`, inside the App's sidebar panel (HA
registers it at `frontend_url_path=<slug>` only while `ingress_panel` is
on); with neither, no URL is sent. HA's App panel always loads the ingress
root in its iframe, but posts the route after `/<slug>` into it: the SPA
sends `home-assistant/subscribe-properties` to its parent and gets
`home-assistant/properties` with `route = {prefix: "/<slug>", path}` at
once and on every HA route change (home-assistant/frontend
`src/panels/app/ha-panel-app.ts`). HA's route is the pathname only, so the
adapter percent-encodes the link's query / hash into the path
(`/calendar?event=e1` → `/<slug>/calendar%3Fevent%3De1`) and
`client/src/router/haPanelRoute.ts` decodes it once, accepts only a
same-app path to a known route (no `//host`, no `\`, no control
characters — no open redirect), replaces the root entry with it, and
follows only route *changes* (HA re-sends the same route on resize, which
must not pull the user back). Limitation: a second tap on the very same
link while HA already shows that URL is no route change, so HA sends
nothing and the app stays where the user is.

**Home Assistant automation events.** `services/ha_bridge_service.py:
HaBridgeService` (wired by both HA adapters, which advertise
`Capability.AUTOMATION_EVENTS`) fires a narrow set of `socialhome.*`
events on HA's event bus (`POST /api/events/<type>`; HA stores events in
its database and shows them to anyone with admin, logbook or automation
access). Every fired event is classified in `HA_EVENT_SCOPES` (a test
fails on an unclassified one, and the bridge refuses to fire it). Every
event that concerns or names a person or carries user content is
**personal**: `notification_new` (the recipient), `dm_received` (each
local recipient), `post_created` / `space_post_created` (the author;
not for a calendar event's feed card, which has `calendar_event_created`),
`space_post_moderated` (the author whose post was removed),
`task_assigned` (the assignee), `task_completed` (who completed it),
`task_deadline_due` (each assignee), `calendar_event_created` (the
creator), `calendar_event_deleted` (who deleted it), `bazaar_bid_placed`
(the seller), `user_status_changed` and `presence_updated` (that person).
A personal event fires once per subject who is a local account, opted in
under Settings → Notifications (`preferences_json.ha_automation_events`,
off by default) and is not protected (refused on `PATCH /api/me` as
`ha_automations`, dropped when protection starts, and re-checked at fire
time). It carries the subject's own `user_id` / `username`, ids, a kind
and an in-app `link_url` where one exists — never a display name, title,
summary, message, status text, zone, amount or anyone else's id.
`notification_new` fires only when a row pushes: never for an in-app-only
row (activity, reactions) or a silent repeat on a row still unread, again
when a read row re-opens or a chat row re-alerts after five quiet minutes.
A plain chat message makes no row, so only `dm_received` fires for it. The one
**household** event is `space_config_changed`
`{space_id, event_type, sequence}` (a space's settings; no person, no
change payload), which fires without an opt-in. A failed fire is logged
at WARNING.

### Who gets notified

`services/notification_service.py:NotificationService` decides every row
and push from events the household already receives — no notification
ever crosses the wire, so no federation message or `proto_version` exists
for it. The rules (notifications redesign, owner decisions D3 D5 D6 D8 D13):

- **A space level** (`space_notif_prefs.level`): `all` ("Everything"),
  `mentions` ("Replies and mentions"), `muted` ("Nothing"). Someone who
  never chose one gets the default for the space
  (`domain/notification.py:default_space_notif_level`): `all` in a
  household or private space, `mentions` in a public or global space and
  in any space they only follow (a subscriber seat). The household feed
  has no level and is always "Everything".
- **Replies and mentions push.** A comment pushes its post's author
  (`post_replied`), the author of the comment it answers (`comment_replied`,
  threads by `parent_id`) and anyone it @-mentions (`space_mention`) — at
  `all` and `mentions` alike. `@here` (owner / admin, the space allows it)
  pushes the space's members as `space_here`, never a follower, at most once
  per space per 10 minutes; the window is read back from the `space_here`
  rows themselves, so a restart keeps it.
- **Activity is in the app only.** A new post, a comment that isn't a reply
  to you, a new member and a new space-calendar event are rows without a
  push, at `all` only; a comment on a post you commented on also reaches you
  at `mentions` ("also commented"). Nobody else hears about it.
- **New posts group per feed (D5).** At `all`, new posts are one in-app
  row per feed, not one per post: `post_created` is about `feed:household`
  and opens `/feed`, `space_post_created` about `space_feed:<space_id>` and
  opens `/spaces/<id>`. Its params count the posts (`new` since read,
  `total`) and name who posted (newest first, `actor_count`), so a burst
  reads "25 new posts in Familie Alpha from Ben, Anna and 3 others". The
  feed's visit (`read-by-link` of the feed page) reads it; the next post
  re-opens it with `new` 1; 7 quiet days start a fresh row. Deleting one
  post leaves the row (it is about the feed); leaving the space removes it.
  A mention or `@here` in a post stays its own row about the post.
- **Reactions** to your post, moment or highlight are one in-app row per
  thing (`post_reacted`, `moment_reacted`, `highlight_reacted`), never a push.
- **Chats** keep their own badge: a plain message pushes but makes no row;
  an @-mention in a group (`dm_mention`), being added to a group
  (`chat_added`) and a missed call (`call_missed`) do. A ringing call pushes
  (`call_incoming`, no row); the missed call replaces it on the device. Calls
  reach the notification service as local `CallRinging` / `CallMissed`
  events — nothing new on the wire.
- **Small decisions** about you are rows: a poll you voted in was closed or
  reached its deadline (`poll_result`), a date poll you answered got its
  time (`poll_scheduled`), a report you filed was reviewed (`report_answer`,
  naming nobody).
- **Things done to you push** whatever the space level: tasks, an event
  someone else added to your personal calendar, changes to an event you're
  going to, join requests, answers and decisions.
- **One buzz per thing (D8).** The event that starts a row — or re-opens a
  read one — pushes; more activity on a row that is still unread updates it
  silently. A chat re-alerts once it was quiet for five minutes (a plain
  message: the gap before it in the conversation; a mention row: its last
  activity).

`muted` silences a space completely, a mention included.

### Notification delivery (off the publisher's path)

The `EventBus` awaits every subscriber inline, inside the request or
federation-inbound task that published the event. Notifications used to
ride that path, so a post to a 200-member space resolved, wrote and pushed
200 rows — about six database round-trips each — before the poster's
request (or the inbound pipeline) moved on.
`services/notification_delivery_worker.py:NotificationDeliveryWorker` takes
them off it:

- **One job per event.** `NotificationService.wire()` subscribes each
  handler through the worker, so the publisher only puts the handler and
  the event on a bounded `asyncio.Queue` (1 000 jobs) and returns — no
  database work, never one job per recipient.
- **One batch per job.** The worker runs jobs one at a time, in publish
  order (a recipient's rows keep the order of their events, and a delete
  clears what an earlier job wrote), each through
  `NotificationService.run_batched`. Every row still passes `_save_notif`'s
  gate as the handler goes; the people a fan-out names are read once
  (`list_by_ids`, `space_notif_prefs_in`), and the rows are written when
  the handler is done: one `latest_in_groups` read and one `save_batch`
  transaction (a SAVEPOINT per row, so one bad row never sinks the rest),
  then the `NotificationCreated` frames, one `count_unread_many` for
  re-opened rows, and the pushes — Web Push off the event loop
  (`PushService`), in the order the handler made them. Grouping (D7) and
  silent repeats (D8) come out exactly as one save at a time. A space post
  costs the same eight round-trips for 20 members or 200
  (`tests/services/test_notification_delivery_worker.py` counts them).
- **Backpressure, never drops.** A full queue makes the publisher wait for
  a slot and logs a WARNING if it waits more than five seconds.
- **Lifecycle.** The `_stop: asyncio.Event` pattern below; started on app
  startup, stopped first thing on cleanup — the job in hand finishes and
  what is queued is delivered within ten seconds, while the database, the
  push session and the platform adapter are still up. Before `start()` and
  after `stop()` a job runs inline in the publisher, so nothing is lost at
  the edges (and unit tests without a running app see rows at once).
  Anything that must read the rows an event wrote — integration tests —
  awaits `app[notification_delivery_key].drain()` first.
- **Steps that decide on those rows run behind them.** A step that reads
  rows the worker writes, and decides from them, is queued in order with
  the jobs (`worker.call(step)`) instead of running in the publisher: an
  app invite that waits for its app (D10) is created, withdrawn, declined
  and made playable through notification rows, so `AppFederationService`
  runs its arrival, withdrawal and app-arrived steps there (`_in_order`).
  Read inline, a decline still queued left its row open when the app was
  turned on right after, and the declined invite came back playable.

Wall panels adopted in Home Assistant are found through the optional
`DisplayDirectory` Provider (`adapter.displays`; `None` on standalone).
Adapters that wire one advertise `Capability.HA_DISPLAY_DISCOVERY`
(`ha_display_discovery`), which shows "Found in Home Assistant" in Admin ›
Dashboard › Wall panels. `platform/ha/displays.py:HaDisplayDirectory`
(shared by `HaAdapter` and `HaosAdapter`) reads HA's WS
`config/device_registry/list` for ESPHome devices whose `esphome.project`
is `social-home-io.esphome-dashboard` (HA splits it into manufacturer
`social-home-io` / model `esphome-dashboard`; sub-devices skipped), finds
each one's diagnostic *Social Home node* and *Social Home key* sensors in
`config/entity_registry/list` and reads their states (`GET /api/states/…`)
— the ESPHome node name, which HA's device registry doesn't carry but the
action name needs, and the panel's X25519 public key: `connect()` calls
`esphome.<node, "-" → "_">_connect_social_home` with `{sealed}` (REST
`POST /api/services/…`), the claim and address sealed to that key
(`dashboard/claim_seal.py`; no key → *needs update*). A failed read is
`DisplayDiscoveryFailedError` (502), never an empty list; every HA call
failure is logged at WARNING. This is also how the Home Assistant App —
whose mDNS can't reach the LAN — gets panels connected without a typed
address.

Household zones (§23.8) can follow the platform's own places through
the optional `ZoneSource` Provider (`adapter.zones`; `None` on
standalone). Adapters that wire one also advertise `Capability.ZONE_SYNC`
(`zone_sync` in `/api/instance/config`), which shows the sync switch in
Admin › Zones. In `ha` / `haos` mode `platform/ha/zones.py:HaZoneSource`
reads Home Assistant's `zone.*` entities from `GET /api/states`
(passive zones left out, `zone.home` = the Home zone, `mdi:*` icons
mapped to one emoji, no colour — HA stores none) and raises
`ZoneSourceUnavailableError` when HA can't be read — or answers without
`zone.home`, which HA's zone integration always creates, i.e. HA is
still starting — so a failed call is never mistaken for "no zones". `services/household_zone_sync.py:
HouseholdZoneSync` mirrors them via `HouseholdZoneService.mirror_external`
at startup and every 5 minutes while the household's option is on (the
default; `instance_config` key `household_zones.sync_enabled`); turning
it off removes the synced zones once and the loop idles. The app starts
it after the adapter's `on_startup` and stops it before `on_cleanup`,
for whichever adapter has a zone source — no mode branching.

The household's own **home location** (`instance_identity.home_lat` /
`home_lon`, 4 dp) comes from the platform when it has one, through the
optional `HomeLocationSource` Provider (`adapter.home_location`; `None` on
standalone). Adapters that wire one advertise
`Capability.HOME_LOCATION_SYNC` (`home_location_sync`), and Admin ›
Settings › Our home location shows it read-only ("change it in Home
Assistant"). In `ha` / `haos` mode `platform/ha_home_location.py:
HaHomeLocationSource` reads `latitude` / `longitude` of HA Core's
`GET /api/config` (`0, 0` = none set); the adapters also persist it at
startup. Without a source (standalone) the admin sets it there — a map pick
or typed latitude / longitude. `services/home_location_service.py:
HomeLocationService` (`/api/admin/home-location`) holds the rules: it asks
the source again on every read, stores a changed home and publishes
`LocalHomeLocationUpdated` (peers with `share_home` on, the household's own
tabs), and refuses to set one the platform owns. The home stays in the
household otherwise — a local-community join sends a ~1 km version only
with the person's consent ([local communities](protocol/local-communities.md)).

## Space delivery: content on items, control on the guaranteed path

Owner-approved 2026-11-27 ([space items](protocol/space-items.md)). A space
is either a **mesh space** (no GFS: direct + mesh) or a **GFS space**
(global, or private with `private_gfs`: its GFS channel only, no mesh).

- **Content** (posts, comments, reactions, chat, location, zones, polls,
  calendar, tasks, pages, gallery, …) is one signed space item. In a GFS
  space it rides the channel, where the GFS keeps a ring households watch
  and fetch from; in a mesh space it travels as `SPACE_ITEM`. Either way
  one receiver (`SpaceItemDispatch`) runs the same gates and the same
  handler as the event it replaces, so no feature has its own fan-out.
- **Control** (bans, role changes, dissolve, config, roster, keys, invites
  / joins, reports) never rides the channel: it stays on the per-household
  guaranteed path (direct / mailbox, queued NEVER_DROP), which gives each
  household durable, in-order delivery.

## Identity (§4.1)

Every identity in Social Home — instance and user — is bound to an
Ed25519 public key. Identifiers are deterministic 32-character base32
strings derived from a SHA-256 of that key, so any party can verify a
claimed `instance_id` or `user_id` by recomputing the digest. No
central registry is involved.

- **`instance_id`** — derived from the HFS's long-term Ed25519 public
  key (`derive_instance_id(public_key_bytes)`). Generated once on first
  startup and never reassigned. Stored in `instance_identity`.
- **`user_id`** — derived from the **home instance's** public key plus
  the user's immutable **`identity_anchor`**, with a null-byte separator
  (`derive_user_id(instance_pk, identity_anchor)`, v_26). The anchor is a
  uuid4 for users created on v_26+ (standalone) and the **frozen username**
  for existing rows, for haos users, and for the first admin of a standalone
  / ha household (all three re-mirror deterministically, so the derivation
  input has to be stable) — so `user_id` is bound to an opaque per-user
  value, **not** the human name. Every local minting path goes through the
  one helper `identity_bootstrap.derive_local_user_id` (username-anchored) or
  `UserService.provision` (uuid4-anchored); a `user_id` is **never**
  synthesised from a string, and migration `0049` repairs the installs where
  it once was. This frees the human name for a later
  mutable login + `@handle` without re-keying the user's federated identity
  (a rename leaves `user_id` stable). Globally unique, cryptographically
  bound to the home instance, and survives across spaces and DMs.
- **`UserIdentityAssertion`** — when an instance refers to one of
  its users in a federation event (`USERS_SYNC`, embedded in space
  events, etc.), it ships a signed assertion binding the `user_id`
  to the username + display name. Receivers verify the signature
  with the home instance's public key on every inbound event.
- **`username`** — a **mutable login label** distinct from the
  cryptographic `user_id`. Standalone users rename it via
  `POST /api/me/username`; HA-mode usernames follow the HA person
  name on every boot. Renames cascade locally (migration `0042`
  adds `ON UPDATE CASCADE` to all referencing foreign keys) and
  federate via `USER_UPDATED` events so peers keep their
  `remote_users.username` in sync. The cryptographic identity
  (`user_id` / `identity_anchor`) is unaffected by a rename.
- **`handle`** — a **public `@handle`** (distinct from both the
  cryptographic `user_id` and the login `username`). A mutable,
  per-household-unique, case-insensitive display name set via
  `POST /api/me/handle` by any local user (including HA-managed).
  Unsigned public display metadata (federated on `USER_UPDATED` /
  `USERS_SYNC` alongside `display_name` and `picture`, never part of
  the signed identity binding). On remote instances cached in
  `remote_users.handle` (per-peer COALESCE-sticky so older peers or
  non-handle edits never null the cached value).

#### Instance identity vs. per-user identity

The two identities above play different roles:

- **Instance identity** (the `instance_id` key) is the **transport +
  trust root**. It signs every federation envelope, anchors pairing, and
  is what `from_instance` is bound to. It belongs to the *household*, not
  to any one member.
- **Per-user identity** (independent user identity, **Phase 1** —
  capability v_25) gives each household member their **own** Ed25519
  keypair, distinct from the instance key. A household publishes a
  user's public key plus a *dual-signed binding* (instance signature
  vouching for the specific key + user self-signature proving
  possession) inside the existing `USERS_SYNC` / `USER_UPDATED` payloads;
  receivers verify it against the sender's pinned instance key and store
  the remote user's public key on `remote_users`.

Phase 1 is **behaviour-neutral and portable-by-design**: the legacy
`user_id` (`derive_user_id(home_instance_pk, username)`) stays the
*canonical* address for every user-scoped surface, and the per-user key
is additive metadata — a peer that ignores it works exactly as before.
**Phase 2** (capability v_26) takes the first portability step: `user_id`
now derives from an immutable `identity_anchor` (uuid for new users, frozen
username for existing/haos) instead of the mutable username, so the human
name can later become a mutable login + `@handle` without re-keying. The
anchor is carried in the binding and committed into **both** signatures;
verify re-derives `user_id` from it (sub-v_26 falls back to username — see
*Migration tail* in the protocol doc). The remaining roadmap intent is
later-phase: resolve / cache the binding on demand, then make a user's
identity fully **portable** so a member can move out of one household and
carry their key. Migrations `0040_user_identity_keys.sql` (key columns) and
`0041_user_identity_anchor.sql` (the `identity_anchor` columns) provision
the storage; `infrastructure/user_identity.py` mints the keys and
`services/user_service.py` mints the anchor. See
[`protocol/user-identity.md`](protocol/user-identity.md).

### Post-quantum migration (§25.8)

Identity is **classical Ed25519 by default**, with optional **ML-DSA-65
hybrid signatures** wired in. When `federation_sig_suite =
'ed25519+mldsa65'` is set, every signed payload carries both an
Ed25519 and an ML-DSA-65 signature; receivers verify both. The
fallback to classical happens automatically per-peer based on what
each side advertised at pairing — see `remote_instances.sig_suite`.

The PQ key material lives alongside the classical key in
`instance_identity` (columns `pq_algorithm`, `pq_private_key`,
`pq_public_key`); peer PQ keys live in `remote_instances.remote_pq_*`.
Key generation is done by `socialhome/federation/pq_signer.py` and
the bootstrap is in `infrastructure/key_manager.py`.

### Implementation pointers

- `socialhome/federation/crypto_suite.py` — derive_instance_id /
  derive_user_id, signature verification, hybrid suite selection.
- `socialhome/infrastructure/key_manager.py` — first-startup keypair
  generation, KEK encryption of private key material at rest.
- `socialhome/repositories/federation_repo.py` — `instance_identity`
  + `remote_instances` reads/writes.
- `socialhome/infrastructure/user_identity.py` +
  `socialhome/services/user_identity_binding.py` — per-user identity key
  minting/backfill and the outbound binding fields (Phase 1).
- See [`protocol/pairing.md`](./protocol/pairing.md) for the
  pairing handshake that bootstraps trust between two instances, and
  [`protocol/user-identity.md`](./protocol/user-identity.md) for the
  per-user identity binding carried on the roster.

## Progressive sync (§4.2)

Federation traffic is split across three transports based on what the
event needs and whether the peer is reachable:

| Tier | Transport | Used for |
|---|---|---|
| 1 — hot | WebRTC DataChannel `fed-v1` | Routine, real-time envelopes once the P2P channel is up. |
| 2 — warm | WebRTC DataChannel `sync-v1` | Bulk content sync (initial sync after pairing, recovery after long offline). |
| 3 — cold | HTTPS inbox `POST /federation/inbox/{id}` | Fallback before/while DataChannel is down, and for peers behind a blocked UDP path. |
| 4 — no address / last resort | Connection-server envelope relay `POST {gfs}/gfs/envelope` — to the instance id, or (v_89) to the household's one anonymous mailbox at that GFS | Households seated from an invite link or a GFS "Ask to join" (§D2b): the pair never exchanged an address, so tiers 1-3 have nothing to dial. Also the last-resort fallback for a **paired** household this household opted into the relay with (`remote_instances.gfs_relay` — set by a pairing code with a GFS reach, or later per connection by the admin, v_54), over its confirmed `peer_gfs_routes`. |

**Redirects.** Every outbound POST to a household inbox — tier 3 and outbox
redelivery (a connection server never POSTs to a household: it holds no
household address, and its relay fan-out is WebSocket-only) — goes through
`socialhome/peer_http.post_to_peer`, which never lets the client follow a `3xx`.
At most one hop is followed by hand, and only when it stays on the stored
address: same host, same scheme and port or an `http`→`https` upgrade (a
downgrade is refused), a target that passes `validate_peer_url`, status
301/302/307/308. Anything else is a failed delivery, logged at WARNING with
host names only. Calls to a connection server (and GFS cluster peers) pass
`follow_redirects=False` outright; `tests/test_peer_http.py` guards both.
Where a client does follow redirects, none leads further inside than the server
that sent it (`http_client.REDIRECTS`): a public server can't send a request on
to a private or loopback address.

Tier 4 is a `TransportStrategy` like the others
(`federation/gfs_relay_transport.GfsRelayTransport`). `FederationTransport`
selects it in two cases:

- `source = space_session` — the tier, to the connection server that
  introduced the pair (`relay_via`). Since v_97 (owner-approved
  2026-11-28) such a pair, seated together in a shared space, may also hold
  a direct WebRTC link opened on demand (`FederationTransport.open_link`
  via `FederationService.open_direct_link`; the RTC signalling rides this
  tier as the pair's sealed events): while it is up the pair's events take
  it first, and it carries single-reader file fetches
  (`services/space_media_direct`); it is never dialled by an ordinary send
  and closes after 10 minutes idle. From v_89 this tier has a second
  target: the household's **one GFS mailbox** at that GFS, shared by every
  space it reaches there. Per send, `FederationTransport._mailbox_target`
  asks `GfsMailboxService` for the counterpart's verified member card
  (stored in `space_instances.mailbox` from the sealed redeem / ACK,
  `SPACE_MEMBER_CARD`, or the host's `SPACE_MAILBOX_DIRECTORY`); when it
  names a mailbox at v_89 or above and our connection to that GFS proved
  `envelope_mailbox`, the envelope (or v_87 media frame) is sealed to the
  mailbox key and addressed to the mailbox id
  (`GfsRelayTransport.send_mailbox` / `send_media_mailbox`, over the
  anonymous session). Otherwise it is addressed to the instance id as
  before. `GfsMailboxService` also owns this household's side: the
  KEK-wrapped mailbox root, tickets, one mailbox and one anonymous claim
  socket per GFS (`instance_config` `gfs_mailboxes`), our signed member
  card, and unregistering a mailbox once nothing needs it. A GFS whose
  claim socket stays down for 10 min while another of ours works is
  demoted (stored), and our cards move to a mailbox at another GFS of
  the space — one listed by its owner minted on demand — with no switch
  back unless that one fails too
  ([gfs-relay.md](protocol/gfs-relay.md), "Failover").
  **Member directory.** `SpaceMemberDirectory` on the host passes the
  cards it holds to every seated household (followers too since v_96,
  same path); a member seats each carded household lazily as a
  `space_session` row with no `relay_via` (static-static keys from the
  card's key-wrap key), so its own fan-out reaches that household's
  mailbox — a follower's like a member's (P10: no follower-specific
  delivery rule). A seat is not a pairing: a pairing handshake between the
  two keeps its pending half in memory beside the seat
  (`federation/pending_pairing.py`) and only the confirmed pair replaces
  the row; an unpair re-seats from the card. Such a directory seat is
  skipped by the 30-min sync tick and
  the capabilities fan-out, and is never sent an instance-addressed relay
  frame: when no mailbox is reachable (no connection to that GFS, or the
  household has none) `FederationService.send_with_mesh_fallback` sends a
  three-hop `SPACE_ROUTED` `[member, host, member]` through the space's
  host, sealed to the target's key-wrap key (`federation/host_hop.py`).
  See [`protocol/gfs-relay.md`](./protocol/gfs-relay.md#one-mailbox-per-household-reachable-by-every-member-v_89).
- `source = manual` with our `gfs_relay` opt-in on — the **fallback**: RTC
  if the DataChannel is open, else the HTTPS inbox, and only when the inbox
  was not reached (network error, timeout, 5xx — never a 4xx, which is the
  peer's own pipeline answering) or the peer has no inbox URL at all, the
  relay. Routes are this household's own `gfs_connections` rows confirmed
  for the peer (`peer_gfs_routes`; only active connections count); sends
  round-robin over them with a per-peer in-memory index, trying each route
  at most once, so one send can still land when one server is down. A
  throttled server moves on to the next route; a too-large frame stops at
  once. As a fallback only an acceptance counts: any relay failure
  reports the original HTTPS failure, so the envelope is queued for
  retry and the peer marked unreachable exactly as without the relay.
  Only where the relay is the sole tier (no inbox URL) does a throttle
  surface as the waitable `relay_throttled` and a too-large frame as
  permanent. With no URL the RTC offer is still kicked — it rides the relay
  like any other envelope, so a DataChannel can come up later. The outbox
  redelivery reaches the same selection point
  (`FederationTransport.send_via_gfs_relay`). Without the opt-in or a
  route, a paired peer is never relayed, and the §24.11 pipeline refuses a
  relayed envelope from it (`make_check_relay_opt_in`). Routes are
  *discovered*, never configured (v_53,
  `services/gfs_route_discovery_service.py`): we probe the peer through
  each of our own connection servers, it acks through the one each probe
  arrived on and probes back, and each side records a server only when
  an ack to ITS OWN probe came back through it (a received probe proves
  nothing — a malicious server can re-post it elsewhere). No server is
  ever named on the wire.
  `infrastructure/gfs_route_discovery_scheduler.py` re-probes every
  24 h ± 1 h and on a GFS reconnect (coalesced, at most one triggered
  round per 10 min), and drops routes not refreshed for 72 h; see [`protocol/gfs-relay.md`](./protocol/gfs-relay.md). Because the connection server is a third party
— not a household — the whole §24.11 envelope (its routing fields are
plaintext by construction) is sealed to the peer's static X25519 key-wrap
key before the relay sees it, so the *wire* carries only `(to_instance,
time, size)` — no sender, no space, no event type, no token. That is a
statement about the request body, not about the socket: the sending
household's IP is still in the connection server's HTTP access log. See
[`protocol/invites.md`](./protocol/invites.md) for the wire shape and
[`principles.md`](./principles.md) for that residual and the rest of the
metadata this tier concedes.

**A member behind a GFS is a member like any other.** Tier 4 is only a
transport: a space member household reached through it gets the same
content and the same flows as a paired or mesh-only one — the roster
repair its sync BEGIN asks for (a snapshot only when the roster digest it
carries is wrong), the media outbox's
`SPACE_MEDIA_BLOB` pushes, page files it proposes, and from v_92 the same
bounded catch-up push and `SPACE_MEDIA_WANTED` as everyone. How the bytes
travel depends on the far end: a seat at v_87 or above whose GFS proves
`envelope_media` takes full 512 KiB binary relay frames
(`FederationService.relay_media_ok`); any other seat (v_80–86, or a GFS
without `envelope_media`) takes the same push as JSON chunks of
`RELAY_JSON_CHUNK_BYTES` through the relay. Where those small chunks would
be the only way — a member's page proposal to such a host, a v_92 catch-up
to such a member — the GFS media cache stays the path instead. What stays specific to it is listed, with
a reason, in `tests/protocol/test_gfs_member_special_case_guard.py`: the
seat itself (redeem, teardown), the transport
(relay sizes and frames, mailboxes and multi uploads, no direct-sync
signalling, no inbox POST), the seat's inbound vocabulary, the member
directory, exclusions from non-space surfaces (DMs, moments, pairing) and
the GFS media cache — a reader whose GFS keeps one is described its files
(`media_refs`), and its push is skipped only while that cache is known to
hold the file. The space signing seed is not an exception either: an admin
household reached only through a GFS gets it like a paired one (v_94,
`SPACE_ADMIN_KEY_SHARE` over the seat), and revoking it rotates the key and
re-pins every GFS that lists the space.

A tier-4 success is an **acceptance, not a delivery**: the relay answers
a uniform `202` whether the recipient is online, offline or not one of
its clients (anything else would be a presence oracle), so
`DeliveryResult.via="gfs_relay"` never calls `mark_reachable`. What the
operator sees instead is `FederationService.last_relay_accepted_at` — an
in-memory, local-only timestamp — surfaced on `/api/connections` and the
diagnostics bundle beside `last_reachable_at`, with a derived
`relay_only` flag when the relay has taken traffic more recently than any
proven delivery. The Manage panel renders it as a "Connection server"
row with a *Relay only* chip.

The Connections page renders the current per-peer transport tier as
an inline glyph (⚡ for WebRTC, ☁ for HTTPS), updated live via the
`peer.transport_changed` WS frame. The Manage detail panel adds a
plain-English explanation of which tier is active and, for peers
that recently received a relayed DM, the relay path. The signal is
strictly diagnostic — federation behaviour is identical at every
tier; only the latency differs.

All tiers run their inbound traffic through the same §24.11
validation pipeline (parse → timestamp → instance lookup → ban check
→ Ed25519 verify → replay cache → per-household budget → decrypt →
authorize → dispatch). The budget (`make_check_instance_rate`, 600
envelopes and 600 media chunks a minute per verified household) is charged
on the HTTPS inbox (`429` + `Retry-After`) and the GFS relay legs (the frame
is held and run again once it frees — `GfsRelayInbound`, the GFS cannot
redeliver), never on a DataChannel frame (no redelivery; read one frame at
a time); see [api → Rate limits](./api.md#rate-limits).
Whether an envelope arrives over RTC, HTTPS or the connection-server
relay is invisible to the per-event handlers; every path lands in
`federation/inbound_validator.InboundPipeline`. Relayed frames enter
through `services/gfs_relay_inbound.GfsRelayInbound`, which throttles,
unseals with the household's key-wrap key and routes on the sealed
`kind`: §24.11 envelopes to the pipeline (with `RELAY_DELIVERED_VIA`
naming our own `gfs_connections.id` for the delivering server during the
dispatch), invite-bootstrap bodies to the redeem coordinator. A frame on
our GFS mailbox (v_89, `handle_mailbox_frame`) is opened with that
mailbox's own key, must be a relayed §24.11 envelope (or media frame), and
enters the pipeline with transport `TRANSPORT_GFS_MAILBOX` — the relay's
timestamp window and opt-in gate, plus `make_check_mailbox_sender` right
after the parse: an envelope of a space is taken only from a member
household of that space whose verified member card we hold, and a
space-less `SPACE_*` envelope is refused on a mailbox.

The authorize steps run **after** the replay-id is persisted, so a
dropped envelope still answers 200 and the sender's outbox stops
redelivering: `check_deprovisioned_author` drops user-scoped events
from a remote user we have hidden, `check_space_archived` drops a
space-content write into a space that is archived here (read-only to peers
as it is locally — see [`protocol/spaces.md`](./protocol/spaces.md#an-archived-space-is-read-only-to-peers-too)),
and `check_space_writer` drops a
space-content write from a household that holds only read-only
Follower seats in that space (`space_remote_members.role =
'subscriber'`) — or only tombstoned ones.

`check_space_writer` is **household-level and keyed on the signed
`from_instance`**, never on a payload author field the sender writes,
and it runs on **every receiving household, not only the space's
host**: space content fans out peer-to-peer from the *originating*
household (`broadcast_to_space_members`), so a member household
receives a follower's writes directly. It covers the whole write
vocabulary (`SPACE_WRITE_EVENT_TYPES` — posts, comments, pages, tasks,
polls, stickies, calendar events, RSVPs, schedules, gallery albums and items,
bazaar listings / bids / offers, zones, location pins, media blobs,
and every `*_UPDATED` / `*_DELETED` sibling), with one opt-in:
`SPACE_COMMENT_CREATED` when the space has `allow_subscriber_comment`
on and the payload's author names a live `subscriber` seat of that
same household. A household the receiver holds **no** roster row for
(the space host excepted) is not a writer: its write is held in a bounded
buffer and replayed through the same gates once a seat for it lands —
roster convergence, not trust — and a removed household is read back
**including its tombstones**, so it is refused, never held. The same gates re-run on the inner event
of a `SPACE_ROUTED` envelope after the mesh unwrap
(`run_post_decrypt_gates`), which would otherwise dispatch without
passing through the pipeline at all.

```mermaid
flowchart LR
    inbound[("inbound envelope")]
    inbound --> parse["JSON parse"]
    parse --> ts["timestamp ±300 s"]
    ts --> instance["instance lookup"]
    instance --> ban["ban check"]
    ban --> sig["Ed25519 verify"]
    sig --> replay["replay cache"]
    replay --> budget["per-household budget"]
    budget --> decrypt["decrypt payload"]
    decrypt --> authz["authorize author<br/>(hidden user / Follower seat)"]
    authz --> dispatch["event dispatch"]
    dispatch --> handler["per-event handler"]
```

### Federation map — peer home location

The HA and HAOS adapters fetch `latitude` / `longitude` from HA Core's
`GET /api/config` during `on_startup` and persist them (truncated to 4dp)
to `instance_identity.home_lat` / `home_lon`. Persistence fires a
`LocalHomeLocationUpdated` bus event, which two subscribers consume:

- **`FederationService`** fans out `LOCAL_HOME_LOCATION_CHANGED` to every
  confirmed peer whose `proto_version ≥ 5` (capability v5). The peer stores
  the coordinates on `remote_instances.home_lat` / `home_lon` and publishes
  `PeerHomeChanged`.
- **`RealtimeService`** pushes a `local.home_changed` WS frame to every
  connected client so the SPA's Connections Map tab updates the own-household
  pin without a page reload.

Inbound `LOCAL_HOME_LOCATION_CHANGED` triggers the same `PeerHomeChanged`
event, which `RealtimeService` broadcasts as a `peer.home_changed` WS frame
so the Map tab can move or add the peer's pin. The `PAIRING_PEER_ACCEPT`
bootstrap message also carries `home_lat` / `home_lon` when available, so
the map is populated immediately after pairing without waiting for a
subsequent broadcast.

The Connections page exposes a **List | Map** tab toggle. The Map tab
renders an OpenStreetMap canvas (Leaflet) with one pin per household — own
household marked distinctly, peers marked with transport-indicator badges
(WebRTC / HTTPS). Tapping a pin opens a popup with distance and 8-point
compass bearing. Peers without coordinates appear in a "Not on map" footer
below the canvas. Standalone and third-party instances never have a
home location unless the operator configures one explicitly; the UI
degrades gracefully in that case.

See [`protocol/home-location.md`](./protocol/home-location.md) for the
full wire protocol and sequence diagram.

### Outbox and retries

Outbound envelopes go to `federation_outbox` first
(`socialhome/repositories/outbox_repo.py`). The
`infrastructure/outbox_processor.py` scheduler walks the table on a
fixed cadence, picks the best transport for each peer (RTC if open,
HTTPS otherwise), and retries with exponential backoff. Since v_90 a
failed send stores the event payload ONCE (`federation_outbox_payloads`,
KEK-wrapped, migration 0145) with one row per recipient referencing it;
the envelope is sealed per peer only at send time. A pass never waits for
its deliveries: it starts them and returns, and recipients with a
delivery in flight are *busy* (in memory) and left out of later passes
until it ends, so each recipient's rows go one at a time in due order.
Per-recipient sends share 8 slots, each bounded by a 120 s timeout. The
outbox is also the **only multi-recipient sender**: a space broadcast
writes the mailbox seats behind one GFS to it as one *multi payload* (with
a stable `msg_id` every envelope built from it carries) and wakes it
(`OutboxProcessor.wake`); the pass uploads the payload once per GFS — the
body sealed once under a fresh key wrapped to each mailbox — on its own 4
slots, so a hung peer never delays it. A throttled, timed-out or `5xx`
upload is retried as a whole; a `4xx` refusal goes per row. A live send to
a seat with a multi row pending is queued behind it
([gfs-relay](protocol/gfs-relay.md#one-upload-for-many-mailboxes-v_91)). Structural /
security-critical events have `expires_at = NULL` and never age out;
ordinary events have a 7-day TTL (§4.4.7), and a moment's delete
(`LONG_LIVED`, v_66) 30 days of retries on the ceiling backoff. A delivered envelope's row is
**deleted on success** (`mark_delivered`) — the receiver's 2xx satisfies
at-least-once and nothing reads delivered rows, so the queue never keeps
a tombstone per delivered event. The processor also runs a periodic
retention sweep folded into the same loop with two phases:
`expire_past_retention` flips undelivered ordinary events to `failed` at
7 days (NEVER_DROP events keep retrying indefinitely), and
`purge_terminal` DELETEs terminal (`delivered`/`failed`) rows older than
`TERMINAL_GRACE` (24 h) in bounded batches. Together these bound the
table: failures are kept 24 h for operator diagnostics then purged, and
the pre-change historical `delivered`/`failed` backlog is reclaimed over
successive sweep ticks. A hard **per-peer pending cap**
(`MAX_PENDING_PER_PEER`, default 1000) bounds the table independently of
the TTL: when a peer is at/over the cap, `enqueue` evicts that peer's
oldest *droppable* (non-NEVER_DROP) pending row before inserting the new
one, so a permanently-offline peer plus a busy space can't flood the
outbox. NEVER_DROP rows are never evicted — if the backlog is entirely
NEVER_DROP the new row is still inserted over the cap rather than dropping
a security/structural event.

**State, not history, is queued latest-only.** A person's online status
(`USER_ONLINE` / `USER_IDLE` / `USER_OFFLINE`) and their pin on a space map
(`SPACE_LOCATION_UPDATED`) describe *current* state: an outbox row for one
of them carries a local `supersede_key` (`online:<user>` /
`location:<space>:<user>`, `domain/federation_retention.supersede_key`).
`enqueue` replaces the peer's pending row with the same key instead of
adding another, and a newer state delivered directly drops it — so a peer
that is away gets one envelope per person (and space) when it is back,
never an older state after a newer one, and these rows never push a queued
DM or post out at the per-peer cap. **Call negotiation** (`CALL_OFFER`,
`CALL_ANSWER`, `CALL_ICE*`, `CALL_BUSY`, `CALL_DECLINE`, `CALL_QUALITY`)
is `SHORT_LIVED`: a 2-minute TTL instead of 7 days, since a call rings for
90 s. `CALL_HANGUP` / `CALL_END` keep the ordinary TTL.

**What a redelivery response means.** 2xx is delivered. 5xx, a timeout or
a network error is transient (backoff), and so is a 408: the envelope did not
arrive whole, so nobody refused it (a reverse proxy may send one).
**429 is transient too** — a rate limit is back-pressure ("later"), never a refusal: the receiving inbox
answers its per-IP throttle with a delta-seconds `Retry-After`, and the
outbox honours it as a *floor* on the next backoff delay (never sooner than
the peer asked; capped at the 4 h ceiling so a peer cannot park an entry,
then jittered upward by up to 30 % so a throttled burst does not come back on
one tick). A 429 still costs an attempt, so a
peer that throttles forever is bounded exactly like an offline one —
`MAX_ATTEMPTS`, the 7-day TTL and the per-peer pending cap — and a 429 never
paints the household unreachable. **A 410 with `{"code": "REPLAY"}` is a
delivery**: the peer answers that it already holds this envelope (our
earlier POST timed out on our side while the peer was still working on
it), so the row is marked delivered — see
[Replay cache](#replay-cache). Every other 4xx (any other 410 — timestamp
skew, a peer that predates the code — 403 bad signature, 400 malformed) is
permanent and dropped. The inbox itself answers a body that stops arriving
with 503, not 408, because older households drop on a 408 too; 404 is
retried briefly for the pair-window race (`PAIR_WINDOW_404_ATTEMPTS`).
Treating 429 as permanent once turned a single echo storm into the silent
loss of unrelated envelopes (an `UNPAIR`, a replayed highlight).

**A relay answers before it passes a leg on.** A household relaying a
`SPACE_ROUTED` leg (or a `SPACE_ROUTE_STALE` nack walking back) returns from
its handler as soon as the leg is validated and queued; the forward runs as
its own task, in order per next hop while held in memory
(`SpaceRoutedHandler._relay_onward`; a leg sent through the outbox may be
overtaken — routed legs are independent per `route_id`, and parallel inline
forwards were never ordered either). An
HTTPS-inbox POST answers only once its handler returns, so a relay that
awaited its forward held the sender's POST open on the next household's
handler — two relays forwarding toward each other waited on each other until
the senders' 10 s timeouts (F5). What is held in memory is bounded per next
hop (64 legs, 4 MiB) and overall (16 MiB); a leg past a bound goes to the
relay's durable outbox instead (`FederationService.queue_relayed`, a
payload-ref row sealed when it goes, so a large leg to a GFS-seated hop still
leaves as a binary frame), so the
handler never waits and a dead hop holds only its share. A failed forward
lands in the outbox as before. Either way a leg that is pure transit
carries its own outbox row key (`routed-relay:<leg id>`, `relayed_route_key`,
one per leg so no two legs collapse — `send_event(row_key=…)` /
`queue_relayed`, a row label only: no latest-only state is claimed for the
live send), which the per-peer cap evicts before any row of the relay's own.
Pure transit (`SpaceRoutedHandler._pure_transit`) means a `SPACE_ROUTE_STALE`
nack (route repair, no content) or a `SPACE_ROUTED` leg naming a `space_id`
this household holds no row for (`FederationService.holds_space`). A leg of a
space we hold a seat in — the host passing on a member's host-hop leg, a
member relaying on the mesh — keeps the ordinary row, so members stay equal
on every path; a mesh leg names no `space_id` (the relay cannot tell whose
space it is), so it keeps the ordinary row too. `stop()` gives queued forwards 2 s and hands
the rest to the outbox — each was answered to its sender already. Only a
crash between answering and sending loses the legs held in memory (before,
the sender's unanswered POST was retried and met the replay cache, which
counted it as held — lost all the same). Any inbox request whose validation + handlers take longer
than `INBOX_SLOW_WARN_S` (5 s) is logged at WARNING with its event type (a
routed envelope's inner type too), sender and the time each half took —
never content or the inbox id.

**The mesh path has no outbox.** A space broadcast to a mesh-only member
(`broadcast_to_space_members` → `send_with_mesh_fallback` →
`SPACE_ROUTED`) that the mesh cannot reach right now is **deferred, not
lost**. Three misses qualify (`DEFERRABLE_MESH_ERRORS`): `route_cooldown`
(route discovery was inside its 30 s negative cooldown, so the attempt never
reached the wire), `no_route` (a real probe found nothing — a relay may come
back, or the member reconnect, seconds later) and `routed_send_failed` (a
route was found but the relay failed on the cached and on a freshly probed
path). The broadcast then opens a **per-target FIFO** for that member and
reports it as `mesh_retry_scheduled` (not a terminal failure). While the
FIFO exists, every later broadcast to the same member queues behind it
instead of overtaking, so the member sees events in broadcast order. One
task per target sends the queue in order from the head, on a private copy of
the exact payload variant that member was sent (legacy variants
included). A delivered item is popped and the next goes; a deferrable miss
keeps the head first and **backs off**: re-send *n* waits at least
`MESH_DEFERRED_RETRY_BACKOFF_S[n-1]` (0 s, 60 s, 120 s, 240 s), never inside
the target's negative route cooldown, plus a 5 s margin — roughly 35 s,
65 s, 125 s, 245 s after a `no_route`, ~8 minutes in all. Each re-send after
a cooldown is a fresh route discovery. A **route learned** for that member
(`RouteDiscoveryService.add_route_learned_listener` →
`FederationService.on_route_learned`, fired whenever a route is cached,
including a late `SPACE_ROUTE_FOUND`) or the member **coming back online**
(`ConnectionReachable` for that household — it is a direct peer again)
cuts the current wait short, so the queue drains the moment a path exists. Progress resets the budget (it is per
outage); after four re-sends in a row miss, the whole queue is given up with
one WARNING naming each lost event and its space. Before each send it
re-reads membership, so a household that left or was removed meanwhile gets
no space content (the drop logs a WARNING) — except for the two broadcast
events that remove their own recipient (`SPACE_DISSOLVED`,
`SPACE_MEMBER_LEFT`), which go to the members as they were at broadcast time
minus any household banned since: `dissolve_space` purges `space_instances`
right after its broadcast, and a re-read would lose the very event that tells
the member. A re-send that fails for a reason waiting cannot fix
(`not_confirmed`) or raises costs only that item. Concurrent broadcasts that
miss together join the same queue — one queue and one drain task per target,
ever. Bounds: 64 queued sends per target, 256 deferred targets and a 16 MiB
byte budget across all queues (serialized payload size); a single payload
over 256 KiB is never deferred (WARNING). Past any of them the broadcast
reports `mesh_retry_queue_full` as a terminal miss, logged once per target.
A wake raised by the drain's OWN re-send (its re-discovery caches a route and
fires `on_route_learned` for the same target) is ignored — the wake event is
cleared after each pass — so the backoff is never skipped by itself. `FederationService.stop()` cancels pending queues and
refuses new ones; app cleanup runs it before the routed handler and the
transport stop. What the budget does not bridge is healed by §25.6 sync.

**GFS publishes are retried in memory.** An anonymous GFS publish (the
opaque channel's requests since v_96; the space-keyed `POST /gfs/publish`
it was built for has no household sender any more) is not a peer
envelope, so the outbox does not carry it. A *transient* failure — transport error, timeout, 408, 429, 5xx —
goes to `services/gfs_publish_retry.py`'s `GfsPublishRetryQueue`: a
per-connection FIFO retried with backoff (5 s, 30 s, 2 min, 10 min — four
retries, ~13 minutes), honouring a 429's delta-seconds `Retry-After` as the
floor of the next wait (capped at 15 minutes). Any other 4xx, or an
unfollowed redirect, is permanent and not retried. While a connection has
retries pending, a new publish to it queues behind them, so subscribers see
order. A queued item is exactly `{space_id, event_type, payload}` — there is
no slot for `from_instance` or a household signature, so a retry cannot add
identity. **There is no identified body at all:** a channel publish goes only
to a GFS whose signed capability block proves what the channel needs
(`private_channels`, and `subscriber_seats` for a global space). Before each
retry the sender re-checks that the space still uses that server and
re-checks the capability the same way. **Why in memory:** the outbox
row is keyed by a recipient instance and re-signed on redelivery — a GFS
publish has neither — so carrying it there, or in a new table, would be a
migration for a payload that is already authority-signed public ciphertext,
deduped by post id on the subscriber side, and only worth retrying for
minutes. A restart loses the queue (logged), which costs no more than before
the queue existed. Bounded at 256 pending publishes, at most 64 per
connection so one dead GFS cannot crowd out the others. A GFS already known
to lack the capability stays "unsupported" even if a later `/gfs/info`
refresh fails; only a connection with no answer at all is "unknown". The
publish and its retries ride a **separate cookie-less client**
(`cookie_jar=False`), so a sticky load-balancer cookie from the household's
authenticated GFS calls can never be replayed on an anonymous publish. The
loop follows the
`_stop: asyncio.Event` scheduler pattern and is started / stopped with the
app.

### Bulk sync

Initial content sync after pairing (and recovery sync after a long
outage) runs over the dedicated `sync-v1` DataChannel label so the
chunky Tier-2 traffic doesn't head-of-line block routine Tier-1
envelopes. The orchestration lives in
`socialhome/federation/sync_manager.py` and the per-feature
chunkers under `socialhome/federation/sync/space/` and
`socialhome/federation/sync/dm_history/`. Wire details are in
[`protocol/sync.md`](./protocol/sync.md).

A sync session is **requester-initiated and pinned end to end**. The
requester records every `SPACE_SYNC_BEGIN` it sends
(`SyncSessionManager.record_sync_request`); a `SPACE_SYNC_OFFER` is only
an answer, so one naming a `sync_id` nobody here issued — or arriving
from a household we did not ask — is dropped. The session then carries
the provider it belongs to, and every chunk is checked against both that
provider and the session's own `space_id`. Without those three pins an
unsolicited offer minted a session with no provider and no space, and its
chunks wrote members (role included), bans and content for any space the
sender named.

**A sync tells the GFS nothing.** The OFFER, ANSWER and every ICE candidate
ride the signed household-to-household path (or `SPACE_ROUTED` over the mesh);
the GFS is not on the sync path at all. Households used to call
`POST /cluster/signaling-session` (and `/release`) on their GFS before and
after every direct sync, with `from_instance` and a household signature, so
the GFS logged which household started a direct sync, when, and how long its
ICE phase ran. The `signaling_node` URL it returned rode in the OFFER but no
receiver ever used it. Households no longer make that call, the OFFER carries
no `signaling_node`, and `FederationService` holds no GFS client at all
(tripwire: `tests/protocol/test_gfs_no_sync_signaling.py`). The GFS still
answers the endpoint so an older household keeps working; a newer requester
ignores the field in an older provider's OFFER.

## Space cryptographic identity (§4.3)

Every space has its own Ed25519 keypair and a per-epoch AES-256
content key. Members who can read the space hold the current epoch's
content key; members who left or were banned cannot — because the
**epoch advances** on member removal, and the new key is delivered
only to remaining members.

- `spaces.identity_public_key` — the space's Ed25519 authority public
  key, minted at creation. It is no longer permanent (v_44): when an admin
  household that held the seed is revoked (or delegation is turned off)
  the owner rotates it, bumping `spaces.authority_key_epoch` and announcing
  the new key with a cert signed by the owner HOUSEHOLD's identity key
  (`authority_cert.py`). Every receiver — member, admin, subscriber, GFS —
  re-pins only from a cert that binds to the space's owner and carries a
  higher epoch (`services/space_authority_pin.py`), and every
  authority-signature verifier then reads the new pin.
- `space_keys(space_id, epoch)` — one row per epoch holding the
  KEK-encrypted AES-256 content key.
- Membership change → rekey: when a member is removed or banned,
  `space_crypto_service.py` derives a new content key, increments
  `epoch`, and ships a `SPACE_KEY_ROTATED` event encrypted to each
  remaining member's identity key.

Detailed flow with diagrams is in
[`protocol/spaces.md`](./protocol/spaces.md). The space-level
`config_sequence` column on `spaces` provides last-writer-wins
ordering for non-key config changes.

### Implementation pointers

- `socialhome/services/space_crypto_service.py` — key derivation,
  rekey orchestration.
- `socialhome/repositories/space_key_repo.py` — `space_keys` reads
  and writes.
- `socialhome/services/space_service.py` — membership churn that
  triggers rekey.
- `socialhome/services/space_authority_rotation_service.py` — the owner's
  authority-key rotation on admin revocation and the member-side
  `SPACE_AUTHORITY_ROTATED` handler (v_44).

## Resilience and outage recovery (§4.4)

Federation is asynchronous: peers go offline, networks partition,
addons get restarted. The system is designed so that none of this
loses data, and every event is processed at most once.

### Disaster recovery (Recovery Kit)

A household's identity *is* its `instance_identity` row (Ed25519 keypair,
KEK-wrapped); peers pin its public key, so total disk loss would otherwise
mean re-pairing with everyone in person. Two recovery paths, selected by
capability (never `config.mode`):

- **haos:** the HA Supervisor backup already captures the add-on's
  `{data_dir}` — both the SQLite DB and `.kek_salt` — so restoring an HA
  backup reconstitutes the same `instance_id` with no SH-specific step.
- **standalone / ha:** a **Recovery Kit** (`.shrk`) — a passphrase-sealed
  export of the *trust layer* (`instance_identity`, `remote_instances`,
  `spaces`, `space_keys`) plus the `.kek_salt`. The shareable data backup
  deliberately excludes all of these (`NEVER_EXPORT`), so the Kit is the only
  artifact that brings identity + peer trust back. Wire format + crypto:
  `docs/crypto.md` "Recovery Kit"; impl: `services/recovery_crypto.py` +
  `services/recovery_kit_service.py`.

Build via admin `POST /api/recovery-kit`. Restore on a fresh box via the
setup wizard (`POST /api/setup/recovery/restore`): the box auto-mints a
throwaway identity at startup, so the endpoint validates the Kit, wipes the
throwaway trust rows, restores the Kit's, marks setup complete, and triggers
a process restart so the restored identity/KEK load cleanly. Because the same
Ed25519 key returns, the first post-restart boot fans a signed `URL_UPDATED`
out to every restored peer (`services/recovery_reconnect_service.py`, triggered
by the `recovery.recovered_at` marker and guarded by a `recovery.reconnected_at`
marker so it fires exactly once) so peers re-point at the possibly-new inbox
URL; the §4.4 sync below then re-pulls content over the re-established
transport.

**What the data backup and the data export hold.** Every table of the
schema is in exactly one of three lists of `services/backup_service.py`:
`EXPORTABLE_TABLES` (backed up, in restore order — parents first),
`NEVER_EXPORT` (secrets: keys, token hashes, password hashes, bearer invite
and feed tokens) or `SKIPPED_TABLES` (transport / sync state, caches of other
households, in-flight work, logs, the full-text index and the instance's own
bookkeeping). A schema test holds the three to the migrated schema, so a
renamed or new table can't silently drop out of the backup (until 2026-11
`feed_comments` and `calendar_rsvps` named no table, so no backup held a feed
comment or an RSVP). Restore inserts with foreign keys on: a parent of the
Recovery Kit's trust layer (`remote_instances`) is there when the Kit was
restored first, and a `SET NULL` reference to a table no restore brings back
(a space post's bot) is cleared instead of losing the row. BLOB cells (profile
pictures, space covers) travel as `{"$b64": …}`. The archive holds every
member's household data (DMs, private albums, child-protection records) and
is as confidential as the data directory; it carries no unwrapped key, token
hash or bearer token (KEK-wrapped seeds are useless without the data
directory's KEK). A restore checks every table
before the first insert, takes only the table's own column names, writes
media only inside the media dir, rounds coordinates to 4 dp, marks reminders
whose time passed as sent, and inserts a reply that came before its comment
on a second pass. App installs are skipped: their bundles are not in the
archive. The per-person export
(`services/data_export_service.py`) works the same way: `EXPORTABLE_QUERIES`
picks the subject's own rows only, and every table with a person column is in
it or in `NOT_IN_USER_EXPORT` with its reason; a query the schema can't run
fails the export instead of leaving a table out. Only a person of this
household has an export; an admin's export of a member leaves out their
drafts, live location, nicknames, reading marks and highlights, and no
export carries a KEK-wrapped key or a push endpoint.

### Replay cache

Every accepted envelope's `msg_id` lands in `federation_replay_cache`
with a received-at timestamp. Inbound validation rejects any envelope
whose `msg_id` is already cached (idempotency at the federation
boundary). The
`infrastructure/replay_cache_scheduler.py` evicts entries older than
the §24.11 horizon on a slow cadence so the table doesn't grow
unboundedly.

**A duplicate is refused, and the sender is told it was one.** The HTTPS
inbox answers a replay-cache hit with `410 {"error": "gone", "code":
"REPLAY"}` (`federation/inbox_reply.py`) and logs it at INFO. The usual
cause is benign: a sender's inbox POST is bounded at 10 s, so when the
receiver is still working on the envelope the sender gives up and its
outbox re-sends the same `msg_id` (re-signed); or the DataChannel → HTTPS
failover delivers a second copy. A sender that reads the code counts the
envelope as delivered (the outbox row is marked delivered, the first HTTPS
send counts as `ok`) instead of dropping it as permanently rejected. The
code is additive — status and `error` are unchanged, so a sender that
predates it drops the row as before, which loses nothing — and fail-safe:
only a 410 whose JSON body carries exactly that code counts (a binary
media body never does). It is no oracle: the replay step runs after the
signature step, so only an envelope signed by the paired household's
pinned key can earn it, and a timestamp-skew 410 (decided before the
signature) never carries it.

"Already holds" means the receiver recorded the `msg_id` and owns the
envelope from there (a handler that fails afterwards is the receiver's to
retry). An **internal error** between the replay step and the step that
persists the id takes the id back out of the cache: the sender is answered
5xx, retries the same `msg_id`, and that retry is processed instead of
being refused as a replay of an envelope that was never applied. A refusal
(a 4xx) keeps the id — it is final for that envelope.

That horizon (`crypto.REPLAY_CACHE_WINDOW`) is **25 h**, and it is set by
the widest timestamp window any transport allows, not by the outbox's
~5.2 h redelivery cadence. A §D2b envelope carried by the connection
server's store-and-forward relay may be drained up to 24 h after it was
signed, so the timestamp step accepts `24 h + 300 s` for that transport
(`RELAY_TIMESTAMP_SKEW_SECONDS`). A timestamp window is only as safe as
the replay memory behind it — anywhere the two diverge a captured
envelope can be replayed into the gap — so the retention is held
strictly above it and a test asserts the inequality.

### Idempotency keys

Mutating HTTP routes accept an `Idempotency-Key` header; the
`infrastructure/idempotency.py` middleware deduplicates by
`(user_id, key)`. Combined with the replay cache, this means
both API callers and federation peers can retry safely.

### Inbound handler retry

An envelope's `msg_id` is stored in the replay cache *before* its handlers
run, so the sender cannot deliver it again (and on the DataChannel, the GFS
relay, a GFS mailbox and the mesh it gets no answer at all). A handler
that then fails on a busy or locked database (`sqlite3.OperationalError`
with SQLite's result code `SQLITE_BUSY` / `SQLITE_LOCKED`; the failing
write did not commit) is run **once more, in place**, 1 s after the failure, after
the receiver checked again that the sender is still a peer and that the
post-decrypt gates (ban, deprovisioned author, archived space, writer
seat) still pass (`federation/inbound_retry.py`, called by
`EventDispatchRegistry.dispatch`). The replay cache is not touched. Call
negotiation, typing, RTC signalling, the sync streams and the
`SPACE_ROUTED` wrapper are never retried. Every handler failure that is
final is one ERROR record naming the handler, the event type, the sending
household and the exception class, with its traceback — the message never
carries the payload.

Limits: the whole handler runs again, so the writes it made before the
failing one are repeated — handlers must be idempotent up to it (the ones
checked return early on a duplicate, or upsert); any other failure (handler
I/O, a timeout, a bug) is not retried — the handler may already have
written something; a later event of the same
sender arriving on another connection (a second HTTPS POST, another
transport) can be applied before a retried one; an event waiting for its
second try when the process restarts is lost. The space sync remains the
heal for space content.

### Reconnect queue

When a peer flips from `unreachable` → `confirmed`, the
`infrastructure/reconnect_queue.py` flushes any envelopes that
piled up in `federation_outbox` for that peer in dependency order.
This is what makes "long offline → come back online" recover
without operator intervention.

### Schedulers (the `_stop: asyncio.Event` pattern)

Every background loop in `socialhome/infrastructure/` follows the
same lifecycle: `_stop: asyncio.Event` set in `stop()`, drained in
`start()`, body is `while not self._stop.is_set()`. Reference
template: `replay_cache_scheduler.py`. Schedulers cover replay-cache
eviction, shared-GFS relay route discovery and expiry
(`gfs_route_discovery_scheduler.py`), the retry of space key re-pins and
channel unregisters a GFS still owes after a key rotation
(`gfs_cleanup_scheduler.py`), outbox processing, calendar reminders, page-lock expiry,
post-draft GC, pairing-relay flush, post-rotation tasks, space
retention, task deadlines, recurring-task spawning, password-reset-token
GC, auth-audit-log pruning (`auth_audit_cleanup_scheduler.py` drops
`auth_audit_log` rows older than 90 days hourly, so the append-only trail
can't be grown without bound by repeated failed logins), and
notification-feed GC (`notification_cleanup_scheduler.py` drops
`notifications` rows older than 90 days hourly), the notification delivery
worker (`services/notification_delivery_worker.py`, a queue consumer rather
than a timer — see "Notification delivery" above), and the space moderation
queue sweep (`moderation_expiry_scheduler.py`, hourly: pending items past
their 7-day window expire, and decided / expired items lose their content
7 days later), and poll deadlines (`poll_deadline_scheduler.py`, every
60 s: closes the polls this household wrote whose `closes_at` passed, once
each — an atomic `closed=0 → 1` update; a space poll's close goes out as the
one `SPACE_POLL_CLOSED` the author's button would send), and the app update
check (`services/app_update_scheduler.py`, daily: `AppService.check_for_updates`
re-fetches the app catalog and, for each installed app with a newer
compatible version, publishes `AppUpdateAvailable` to the household's
admins — the notification service keeps **one** `app_update` Needs-you row
per admin per app, re-opened for an even newer version — and
`AppUpdateGone` for the others, which resolves their rows. A check that
couldn't reach the catalog announces and withdraws nothing. Nothing is
installed: an admin updates with one tap, and a version asking for new
permissions waits for their yes; older versions are never offered),
and the household gallery trash (`gallery_trash_purge_scheduler.py`,
hourly: `GalleryService.purge_expired_trash` deletes household photos and
videos deleted more than 30 days ago — at most 20 × 500 per pass — and
the trashed albums left empty, then their files through `aiofiles`
unless another row still names them; spaces have no trash), and owed
follower rotations (`owed_rotation_scheduler.py`, hourly: a follower's
leave or removal owes its space a content-key rotation instead of making
one, v_96; each space whose debt is 24 h old is rotated once by
`SpaceService.pay_owed_rotation` — the owner, or a seed-holding acting
host once the debt is 48 h old — and any rotation in between pays it
first).

The GFS runs its own periodic maintenance sweep
(`global_server/maintenance.py`, same `_stop: asyncio.Event` lifecycle as
`global_server/cluster.py`): hourly it purges expired `admin_sessions`,
expired `gfs_highlight_publications`, and aged `gfs_pair_tokens`, each
prune best-effort and independently guarded. Before this loop the GFS had
no recurring cleanup — only a boot-time session purge and the cluster
heartbeat — so those tables grew unbounded on a long-running process.

### Space moderation queue (§4.3 `moderated`)

`services/space_moderation_service.py` — `SpaceModerationService` owns the
review queue for every access-levelled feature: submit, list,
the submitter's own items, approve, reject, expire. It is a **registry**:
each content service registers a `ModerationHandler` per
`(feature, action)` in `app._build_space_moderation` (`validate` the
payload with the live path's codecs, `snapshot` the live row, `apply` the
write, `preview` it for the SPA). Content services stay decoupled from it:
they hold only the narrow `ModerationSubmitter` protocol, and
`ContentAccessMixin._submit_for_review` turns a QUEUE decision into a
stored item plus `ContentQueuedForReview`, which `BaseView` answers 202 —
so no caller can mistake a queued write for a persisted one, and without
an attached queue the write fails closed. Approval replays the write
through the content service's normal persist path with `approved_by` (the
gate then judges the approver), after a conditional claim of the row so
it is applied once. Posts carry their attachments (poll, schedule poll,
Bazaar listing) through the queue (`space_post_moderation.py`) so they are
created with the post.

**Federated moderation (v_43).** The queue is held by every household that
reviews: the submitter's own household, the host, and every household with
a live admin / moderator seat. `services/space_moderation_federation.py`
(`SpaceModerationFederation`, bound to the queue in
`app._build_space_moderation`) sends a new item to those households only —
one targeted sealed `SPACE_MODERATION_SUBMITTED` per household through
`send_with_mesh_fallback` (`SPACE_ROUTED`-sealed on the mesh), never
`broadcast_to_space_members` — and decisions as `SPACE_MODERATION_DECIDED`;
its inbound handlers run the receiver checks and store items through the
queue (`store_received`, `apply_decision` — approve beats reject). Any
reviewer household decides; an approval made off the host is sent to the
host (`send_release_request`), and only the host applies an item, from its
own stored copy (`release_remote`): the apply runs inside
`services/moderation_release.py`'s `release_scope` (a `contextvars` value
the bus carries to every subscriber, since it awaits them in the
publishing task), and each content outbound bridge adds the approval block
via `with_release`. Receivers judge that block with
`SpaceAuthorship.may_author_approved` — from the host only; a household
holding the item checks that the release equals it in every applied field
(`federation/moderation_approval.py`), against its own copy of the row for
an edit.

**Catch-up.** The host holds every pending item, so it repairs a reviewer
household's copy: that household's §25.6 `SPACE_SYNC_BEGIN` to the host
echoes what it holds by state (`mod_held`,
`SpaceSyncScheduler.attach_moderation_echo` →
`SpaceModerationFederation.held_echo`), and the host's
`on_sync_begin` sends that one household the pending items it lacks or
purged and the decisions it missed, and applies a rejection it never got
— only for a live admin / moderator seat, rate limited and bounded. The
host re-sends a space's pending reports on the same BEGIN, once per
promotion (`ReportService.on_sync_begin`). Any space event too large for a JSON
envelope on the GFS relay (a pending item, a large page, a §25.6 sync chunk
holding one) goes to a household behind a GFS as one binary relay frame
(the v_87 media frame, the payload as its bytes;
`FederationService.relay_event_frame`, `RELAY_FRAME_EVENT_TYPES`), so a
household behind a GFS keeps the size limits of local federation. A household whose person is promoted sends that
BEGIN at once (`SpaceSyncScheduler.sync_with_host`). The queue never
enters the §25.6 stream
([`protocol/moderation.md`](./protocol/moderation.md#re-delivery-and-catch-up)).

### GFS cluster membership

A GFS can run as several symmetric nodes (§24.10). The one state they do not
share is a public-highlight viewing session: it stays in the memory of the
node that started it, its ids carry that node's `[cluster] route_tag`, and
the load balancer routes the rest of the session there
([`operations/gfs-cluster.md`](operations/gfs-cluster.md)). Otherwise the
nodes are symmetric: in production several processes share one `gfs.db` and
one identity seed behind a load balancer and gossip state over
`POST /cluster/sync`. Each node announces
`[cluster] advertise_url` (falling back to `[server] base_url`) as the
address its peers reach it at; behind a shared load balancer every node must
advertise its own address (node IP + port), or frames reach a random node
and are refused `wrong_recipient`. Nodes are told apart by `[cluster]
node_id` (unique — set it; an empty one falls back to `instance_id` and a
duplicate is flagged); `[server] instance_id` is the GFS's public identity
that households pin and sign into requests, so it is the SAME on every node
(HELLO / heartbeat carry it and the aliases; a same-key sibling reporting an
unlinked id is flagged in the admin view, never a `/healthz` failure; see
[`protocol/discovery.md`](protocol/discovery.md) "One public identity per
GFS"). Membership is operator-approved,
never trust-on-first-use: a node is a member **if and only if** its frames
verify under a key the receiving node already holds. That is either the
GFS's own identity key (`gfs_identity.seed`: an operator who gave a node the
seed approved it) or the key an operator approved for the node through
`POST /admin/api/cluster/peers` (`node_id` + `url` + `public_key`), stored in
`cluster_nodes.approved_key` — a column only that admin call writes. The
row's legacy `public_key` column is never a trust anchor: older builds wrote
it by trust-on-first-use, and an old-version node still sharing `gfs.db`
during a rolling upgrade keeps doing so, harmlessly. The decision is one pure function,
`global_server/cluster.py:authorize_frame`, taken before any signature work:
a `NODE_HELLO` under a key the node does not hold is refused
(`unapproved_node`) and writes nothing; any other frame needs a row that is a
member (`is_member`: an approved key, or our own identity key on the row —
which only a HELLO verified under our seed can have written, in this build or
an old one); the same predicate gates every OUTBOUND path too (fan-out,
heartbeats, partition catch-up, the signaling pick and the public
`/cluster/health` list), so a row an old-version node inserted by
trust-on-first-use never receives a fraud report, a relay or a heartbeat. A
sibling row such an old node rewrote to another key is reclaimed by the
sibling's next HELLO under our key (key and URL together); a HELLO for a known node under a
different key is refused (`key_mismatch`, WARNING) — an approval never moves
in-band, and the repo's `approve_node` keeps a non-empty `approved_key` in SQL
as well, so rotation is delete then re-add. Liveness refreshes (a HELLO, a heartbeat, the heartbeat loop's ping) are UPDATE-only (`touch_node`), so an admin removal that lands while a ping or a verify is in flight stays removed and a re-added key is never reverted; only add-peer and a first HELLO under our own key create a row. An approved node's URL does not move in-band either: it is
always reached at `approved_url`, so a member cannot point our heartbeats and
fan-out at another address. A shared-seed sibling's `url` does follow its own
HELLO or heartbeat (`NODE_HEARTBEAT` carries the sender's `url`;
`touch_node(sibling_url=…)`, UPDATE only, never on a row with an approved
key, never the receiver's own URL — a duplicated `advertise_url` is refused
with a WARNING): the frame verified under our own seed, so the sender is this
GFS, and an alloc redeployed on a new port is reached there. Heartbeats always
name their recipient, so even a stale replayed to-less HELLO is corrected
within one heartbeat interval. The public `/cluster/health` lists member
`node_id` / `status` / `last_seen` only — peer URLs (internal addresses) are
admin-only. Every peer URL (admin add-peer, HELLO, `[cluster] peers`) goes through `global_server/peer_url.py:normalized_peer_url`: printable ASCII re-serialised from validated parts (no whitespace, control or bidi characters, an IDNA host, a real port), and never a link-local or cloud-metadata address (`169.254.0.0/16`, `100.100.100.200`, `fe80::/10`, `fd00:ec2::254`, in any IPv6-mapped, SIIT, NAT64 or legacy numeric spelling, the local-use NAT64 range `64:ff9b:1::/48`, or a metadata host name such as `metadata.google.internal`; the IP checks run again on the IDNA-encoded host, so a fullwidth or circled-digit spelling cannot slip an address past them) — private and loopback addresses stay allowed; a DNS name that resolves to a metadata address is not caught (no lookup at validation time). Each frame signs `{type, from, to, ts, nonce,
sig_suite, payload}`: the sender id is the signed `from` only, `to` names the
recipient node (another node refuses it, 409 `wrong_recipient`; absent from
older senders — deprecated, refused once every node runs the release after the first one shipping `to` — and from a HELLO to a not-yet-known configured URL; `[cluster] peers` are normalised at load like stored URLs, so a HELLO to a known peer always names it), `ts` must sit
within ±300 s of the receiver's wall clock and not before the receiving
process started, and an accepted frame's digest is remembered until its own
`ts` + 301 s on the wall clock — the clock the freshness check reads — so a
byte-identical resend is a 409 for as long as it could still be fresh
(`ClusterReplayCache`). Whatever the cache forgets (expired) raises a floor:
a frame with a `ts` at or below it counts as seen, so a wall-clock step back
never reopens a replay. A live digest is never evicted — evicting would have
to raise the floor to its `ts`, and a member dating frames `now + 300` could
then push it past every honest frame — so when the sending node's 660-entry share is full, the NEW frame is
refused (503 `replay_cache_full`, the sender retries). There is no total
cap: only members' verified frames are recorded, so the per-node share
bounds it. A first own-key HELLO creates a row only while fewer than 32
shared-seed siblings (rows with no approval holding our key) are on the
roster (403 `cluster_full`); approved rows and non-member rows do not count.
Every Nomad allocation is a new node id under the shared seed, so the
heartbeat loop drops a sibling row unseen for 10 heartbeat intervals
(`CLUSTER_STALE_SIBLING_S`, 300 s) — never an approved row. Removing a
sibling, by hand or by that cleanup, is therefore temporary: a live sibling
rejoins with its next HELLO. Every refusal is charged to the source
address, never to the node it names. An address that spent its budget is
shed, but not blindly: its frames still take the cheap checks, and one that
names an approved node is verified — accepted if it verifies, so junk from a
member's own address cannot lock the member out; a failed verify spends a
small failed-verify budget keyed on the (node, source address) pair — so
forgeries "from" other addresses cannot spend the one the member's address
uses — under a per-node ceiling across addresses (1200 / min), so forgery CPU
stays bounded. **Cluster listeners should set an explicit
`[server] trusted_proxies`** (only the real proxy, or `[]`): the default
trusts every private range, so any host there can claim any address through
`X-Forwarded-For`. **Upgrade (breaking):** every key
stored before this rule came from first-contact TOFU or from a pre-#677 key
derived from the public instance id, and the old add-peer never stored one,
so GFS migration `0017_cluster_approved_key.sql` adds `approved_key` and
`approved_url` empty for every row (additive `ADD COLUMN`s; nothing is
cleared, because `public_key` is no longer trusted). Outbound traffic to an
approved node goes to `approved_url` — the URL approved with its key — never
to `url`, which an old-version node rewrites on any HELLO it trusts on first
use; a sibling's `url` can only be rewritten together with its `public_key`,
which makes the row no member. A shared-seed sibling stays a member
through our own key; a peer with its own distinct key must be re-added by an
operator. `key_source` in the admin cluster view is `approved` (an
admin-approved key), `own` (our key: approved, or a shared-seed sibling's
HELLO) or `none` (neither — re-add it if it has its own key).
**Rolling upgrades:** the guarantee holds for nodes on this version. While a
node on an older version still serves the same `gfs.db`, that old node keeps
its old behaviour — it accepts first-contact HELLOs, sends cluster traffic to
the rows they create and accepts replays of old frames — and a captured
seed-signed HELLO replayed through it can bring back a decommissioned
sibling's row at that sibling's former address. New nodes never send to or
accept from rows that are not members, but finish a rolling upgrade promptly
and do not reuse a decommissioned node's address while old nodes run.
**Residual risks:** an attacker who can send from a member's own
address and forge more than 30 frames a minute naming it — or forge 1200 a
minute naming it from many shed addresses while the member's own address is
shed — delays that member (keep `trusted_proxies` to the real proxy); a frame without `to` (older
sender, or a HELLO to a configured URL not yet known) can be replayed once to
each other node inside its 300 s window (the replay cache is per process); clock skew above 300 s partitions
the cluster (run NTP); two nodes sharing a `node_id` are indistinguishable;
and a seed holder can churn sibling node ids, holding up to 32 sibling rows at a time,
each with its own 660-digest replay share (it holds our identity, so this
is no escalation).

**Cross-node envelope drain.** Nodes share `gfs.db`, so the store-and-forward
`gfs_envelope_queue` is shared, but each node's `/gfs/ws` registry is its own
memory. A node that queues an envelope (`POST /gfs/envelope`) or a member
item for a household gives `ClusterService.hint_drain` the recipient id; ids
are coalesced for up to 0.5 s and sent as one fire-and-forget
`NODE_DRAIN_HINT {instances:[…]}` (≤ 256 ids a frame) to every member peer.
The receiver validates each id against the instance-id shape and drains,
through `GfsEnvelopeRelay.drain`, every one it holds a socket for — so a
household connected to node B gets an envelope posted to node A now, not on
its next reconnect. The relay and the cluster are wired by setters
(`relay.attach_cluster`, `cluster.attach_drain`) because each calls the
other. `drain` holds a per-household lock, so a hello drain and a hint drain
never send the same row twice; repeated hints for a household whose hinted
drain is still running coalesce into one more drain. The lock is per
process: during a reconnect that moves a household between nodes, a stale
socket on the old node can in rare cases take a frame another node also
delivers. Receivers tolerate it — a relayed §24.11 envelope is dropped by the
pipeline's replay step (`msg_id`), an invite-bootstrap body by its
`redeem_nonce` replay guard, a member item by its item-id dedupe. (The
targeted `POST /gfs/publish` queue and the `new_subscriber` owner notices
that rode the same hint went with the space-keyed relay in v_96.)

**Cross-node broadcast fan-out.** A channel item (before v_96 also a
broadcast `POST /gfs/publish` and a space-keyed member publish) reached only
the sockets of the node that took the request — on four nodes behind a round-robin balancer about three followers in
four missed every post (the old `NODE_RELAY` frame never had a production caller; removed in P9). Now the
accepting node pushes to its own sockets and hands the item to
`ClusterRelayFanOut.forward` (`global_server/cluster_relay.py`); it rides the
next `NODE_DRAIN_HINT` as `relays:[…]`, ONE copy per peer node however many
subscribers. Each receiver resolves the item's audience (a `channel` id;
the `space` audience went in v_96) from the shared DB, pushes to the members whose socket it holds, never
forwards again, and dedupes on its own digest of the frame (10 min). For member
and channel items it answers with `held` (the audience members it holds), so
the accepting node queues offline copies only for the recently-seen
subscribers no node holds. Riding the drain hint rather than reviving
`NODE_RELAY` keeps one coalesced, paced stream per peer — at most one frame
per `DRAIN_HINT_MIN_GAP_S` (1.5 s, ≤ 40 / min, inside the receiver's 60 / min
budget; busier traffic fills frames instead of adding them) — and an older
node simply ignores the key, so a mixed-version cluster keeps today's
behaviour. A household's `relay_seen_at` (the offline-copy window) is
re-marked hourly while its socket stays open, so a long-lived connection on
any node keeps its catch-up position. Public moments use the same path
(`MomentPublicRegistry`): a moment or tombstone is forwarded once per peer
with audience `followers` (the author's follower households that can open
it), and a recently-seen follower household no node holds gets it queued in
the shared relay queue as its own `incoming_public_moment[_delete]` frame;
`follow_changed` / `moment_key_request` for an author whose socket is
elsewhere ride as audience `instance` items; and a sealed moment key for a
household elsewhere stays undelivered in the shared mailbox while the
household id rides the drain hint, so the node holding its socket pushes it
(a hinted drain runs the queue drain, then the mailbox). Every push
to a `/gfs/ws` socket is bounded by `WS_SEND_TIMEOUT_S` (10 s,
`global_server/ws_registry.py`): a socket whose peer stopped reading is
evicted and closed (1013) rather than holding an accept, a drain or a fan-out
worker until the heartbeat notices; the envelope falls back to the queue.

### Database writer (write coalescing)

Every process (household or GFS node) owns one `AsyncDatabase`
(`socialhome/db/database.py`): WAL-mode SQLite, reads straight on the
connection, writes through `enqueue()` into a queue drained by a single
sentinel-driven writer task (`_writer_loop`, the documented exception to the
`_stop` scheduler pattern). The writer takes the first queued statement,
then waits up to the **write-batch window** for companions (or until
`batch_max`, 50, are queued), and only then opens `BEGIN IMMEDIATE`, runs
each statement under its own `SAVEPOINT` (one bad statement fails only its
own caller) and commits. No transaction or file lock is held while the
window runs, so on a GFS cluster (several nodes sharing one `gfs.db`, with
`busy_timeout` = 5 s) the window never blocks another node — a node only
waits for another node's short flush.

The window *is* a floor on every write that arrives alone, and each
sequential `enqueue` a request makes pays it again. It defaults to 5 ms
(`DEFAULT_WRITE_BATCH_WINDOW_MS`); it was 500 ms, which made creating a post
take ~2 s and every GFS write half a second. A burst still coalesces at 5 ms
(the drain takes whatever is queued, up to `batch_max`). Knobs: household
`db_write_batch_timeout_ms` / `SH_DB_WRITE_BATCH_TIMEOUT_MS`; GFS
`[server] write_batch_window_ms` / `GFS_WRITE_BATCH_WINDOW_MS`. `0` commits
each statement alone (slower under a burst). Multi-statement atomic steps
use `transact()` / `UnitOfWork`, which bypass the window.

The writer also keeps the planner's statistics fresh: `PRAGMA
optimize=0x10002` on open, `PRAGMA optimize` at most hourly after a batch
(`DEFAULT_OPTIMIZE_INTERVAL_S`) and once at shutdown — no extra scheduler.
See [`database.md`](./database.md#planner-statistics-pragma-optimize).

### Async media transcoding

Video uploads transcode in the background instead of blocking the
request. `POST /api/media/upload` (and gallery video upload) stashes
the raw source bytes in a temp file, enqueues one `media_transcode_jobs`
row keyed by the eventual output filename, and returns immediately with
`media_status:"processing"` so the SPA renders a "Processing…"
placeholder. `MediaTranscodeService`
(`socialhome/services/media_transcode_service.py`) drains the queue —
mirroring the DM media-sync outbox/scheduler pattern: it claims each due
job, transcodes the source to a VP9/Opus `.webm` plus a WebP poster,
writes both under the media root, deletes the row (readiness == absent
row), and publishes `MediaTranscodeReady`. The realtime service turns
that event into a `media.ready` WS frame pushed to the uploader so its
SPA swaps the placeholder for the player; other viewers pick up
readiness via the `media_status` field on their next list fetch
(`'processing'` / `'failed'` / `'ready'`, absent ⇒ ready). It uses the
same `_stop`/`_wake` `asyncio.Event` scheduler family as the other
background services, with jittered exponential backoff that flips a job
to `status='failed'` after its retry budget.

### Space media fields (one registry)

Which fields of a space item are files is declared once, in
`SPACE_MEDIA_ITEMS` (`socialhome/domain/space_media_fields.py`): posts
(`media_url`, `image_urls`, `file_meta.url`, the link card's
`thumbnail_url`), comments, calendar covers, gallery items, bazaar listings
and pages (cover + markdown body, plus a resolution's wire-only
`merged_content`), each field with its shape (one / list / markdown), its
DB column and its inbound limit. Every consumer reads it: the descriptor
and hash-map rules (`record_media_urls`, `record_file_urls`), the send
hooks and the `SPACE_MEDIA_BLOB` scope check (`item_media_urls`), space
moderation (what a queued item names, its renames, the inbound sanitizer)
and the media reference repo, whose space rows are generated from
`space_media_columns()` with per-table condition maps (a missing condition
fails at import; household tables stay hand-listed). One pattern,
`LOCAL_MEDIA_REF_RE`, reads a markdown body for the signer, the repo and a
page's renames. The same registry drives what a deleted post and a purged space free (`space_files`: only canonical, non-reserved space files and the space's own `sg-` GFS reader copies, never a DM's or a transient). Tripwire tests (`tests/domain/test_space_media_fields.py`
plus each consumer's) fail when a file-like domain field is neither
registered nor named as not-a-file, or a consumer misses a field.

### Host-sequenced documents (space pages, v_48)

A space page is shared by every member household, and any writer may
edit it while others are offline. A decentralised merge, where each
household merges what it receives, cannot guarantee convergence: merges
are not associative, an undo looks like an old version, history caps
create spurious conflicts, and households end up holding different
conflict sets. Space pages therefore have **one sequencer, the space's
host**, which is already the roster and moderation authority:

- **Members propose.** A local edit is an optimistic draft
  (`space_pages.pending_base_seq`). `PageProposalForwarder` sends it to
  the host alone, stop and wait: one outstanding proposal per page,
  nothing while the host is unreachable, a flush on `ConnectionReachable`,
  at startup and every 30 min.
- **The host decides.** `PageConflictService.sequence` gates the
  proposal and either fast-forwards it, merges it three-way against its
  base (a bounded Myers diff with an ops budget, run in a thread under
  the page lock) or keeps it as a conflict side (one per user, capped,
  overflow to history; conflicts never block edits). Each commit bumps
  `space_pages.seq` and is broadcast with the conflict list.
- **Members mirror by `seq`** (`PageConflictService.mirror`). A newer
  version applies (over a draft only when it answers that draft), an
  older one is ignored, and versions from anyone but the host never touch
  a held page. Sync and resume carry `seq` the same way.

A host below v_48 keeps last write wins. Lives in
`socialhome/services/page_conflict_service.py` and
`socialhome/services/page_proposal_forwarder.py`. The space wiki's own
writes (create / update with the stale-update check / delete /
resolve-conflict / versions, each by mode) live in
`socialhome/services/space_page_service.py` (`SpacePageService`). That
covers path-space scoping, the writer seat, the `pages` access level and
the `PageCreated` / `PageUpdated` / `PageDeleted` events with their actor,
so `routes/pages.py` stays thin. Protocol:
[`protocol/pages.md`](./protocol/pages.md).

### Implementation pointers

- `socialhome/infrastructure/replay_cache_scheduler.py` (template).
- `socialhome/infrastructure/outbox_processor.py`.
- `socialhome/infrastructure/idempotency.py`.
- `socialhome/infrastructure/reconnect_queue.py`.
- `socialhome/services/page_conflict_service.py`,
  `socialhome/services/page_proposal_forwarder.py`.

## Social Home Apps

Social Home supports admin-installed embedded JS apps sourced from the
separate `socialhome-apps` GitHub repository. The catalog and bundles
are **release-fetched**: `AppService` downloads `catalog.json` from the
configured release URL (`apps_catalog_url` / `SH_APPS_CATALOG_URL`),
and on install downloads the bundle tarball, verifies its `sha256`
against the catalog entry, and unpacks it with a path-traversal guard
under `apps_path/<app_id>/<version>/` (`apps_path` / `SH_APPS_PATH`,
default `<data_dir>/apps` — a dedicated app directory separate from user
media, so on HAOS it persists at `/data/apps`). A mismatch aborts the
install — a bundle is never unpacked until its digest is confirmed.
Bundles are bounded (8 MiB download, 32 MiB / 256 files unpacked, 60 s
timeout) so a broken or hostile catalog can't exhaust memory or disk, and
an empty `apps_catalog_url` turns the catalog off instead of failing.
Bundle responses carry a CSP `sandbox allow-scripts` matching the
`AppHost` iframe, so the opaque origin holds even when a bundle URL is
opened outside the frame.

The registry lives in `installed_apps` (see `database.md` → **Apps**)
with the service/repo pair `AppService` / `SqliteAppRepo`
(`socialhome/services/app_service.py`,
`socialhome/repositories/app_repo.py`). Routes are under
`socialhome/routes/apps.py`.

**PR2** adds `app_kv` (per-user key-value storage per app).

### Sandbox runtime (PR3)

Two routes power the sandbox execution path:

- `GET /api/apps/{app_id}/runtime` — bearer-authed member endpoint.
  Returns `{app_id, name, entry_url, self_user_id, capabilities}` where
  `entry_url` is a short-lived signed bundle URL. 404 when not installed;
  403 when disabled.
- `GET /api/apps/{app_id}/bundle/{tail}` — serves the bundle's static
  files. Authorization uses the media-signer signature baked into the
  `entry_url` (`?exp=&sig=`); on first access those query parameters are
  exchanged for a short-lived HttpOnly path-scoped cookie so relative
  sub-resources load without carrying credentials. No bearer token is
  required or accepted. Every response carries a strict Content-Security-Policy
  (`connect-src 'none'`, `worker-src 'none'`, `frame-ancestors 'self'`, etc.)
  and `X-Frame-Options: SAMEORIGIN`. Path traversal is guarded and the route
  re-checks that the app is still enabled on every request.

The `secure_cookies` config key (`SH_SECURE_COOKIES`, default `false`) adds
the `Secure` attribute to the bundle cookie — set it true whenever the server
is behind TLS.

The SPA loads the app bundle inside `<iframe sandbox="allow-scripts">`. The
absence of `allow-same-origin` gives the iframe an opaque origin so it cannot
read the parent's DOM, localStorage, or cookies. App code can't reach the
network because of the `connect-src 'none'` CSP, and the bearer token is never
passed into the iframe. The only host interface is a postMessage bridge: the
SPA host validates `event.source === iframe.contentWindow` before relaying
messages (origin checking is unreliable — sandboxed iframes expose an opaque
`"null"` origin, so only the source reference identifies our iframe), and the
bridge exposes only the documented per-user store API — never the raw bearer
token.

Real-time events are delivered via the existing `/api/ws` WebSocket: the server
routes `app.message` frames to the SPA connection that has the matching app
launched.  The host bridge forwards qualifying frames into the iframe as
`MessageEvent`s.

### App-to-app federation (PR4, capability v_17; person-to-person v_18)

`AppFederationService` (`socialhome/services/app_federation_service.py`)
bridges between the federation layer and the SPA:

- **Session control** (`APP_SESSION`, verb `"open"/"accept"/"close"`) always
  rides the JSON federation event path over `fed-v1` or the HTTPS inbox, so
  sessions open and close correctly even against pre-v17 peers.
- **App messages** take the fast path when the peer is v_17+ CONFIRMED with an
  open `fed-app-v1` DataChannel: AES-256-GCM-sealed binary frames with a
  `payload_sha256` binding (same security model as the v_14 media channel).
  Otherwise `FederationService.send_app_message` falls back transparently to
  an `APP_MESSAGE` JSON event.
- **Person-to-person sessions (v_18):** `open_session` and `send_message`
  target a specific person (local or remote) via a `target` dict
  (`{instance_id, user_ref, is_local}`). Local-loopback sessions deliver a
  frame straight to the target and initiator over WebSocket — no federation
  send. Remote sessions include `to_user`/`from_user` in the JSON event when
  the peer is v_18+, so the receiver can route to the addressed person instead
  of fanning out to all local users. An `AppChallengeReceived` domain event
  fires for the addressed user (→ bell row + title-only push per §25.3).
- **Contact roster** (`GET /api/apps/{app_id}/contacts`): the same
  block-aware, pairing-scoped person set as `/api/friends` and DMs. Both
  `open_session` and `send_message` gate on `_assert_target_allowed` (→
  `AppContactNotFoundError`, HTTP 403) — the send cannot address anyone
  outside this roster.
- **Inbound delivery** (both paths): after §24.11 validation and decryption,
  `_deliver` routes to the addressed user and names the sender (`from_user`)
  on the `app.message` WS frame (v_18+; the JSON payload or, on the binary
  `fed-app-v1` path, the frame's sealed envelope metadata), or fans the frame
  to every local user when an older sender names nobody.
- **REST:** `GET /api/apps/{app_id}/peers`, `GET /api/apps/{app_id}/contacts`,
  `POST /api/apps/{app_id}/sessions`, `POST /api/apps/{app_id}/messages`.

See [`protocol/apps.md`](./protocol/apps.md) for the wire protocol and
sequence diagram, and [`docs/crypto.md`](./crypto.md) for the `fed-app-v1`
AEAD suite details.

### App engines (v_78)

An *app engine* is a Social Home feature an app calls at its group tables
— the app asks and hears the state, every household at the table does the
work (and the cryptography) itself, and anything private shows only in
Social Home's own screens. The first is the gift draw; the design names a
later "deal" (secret cards or roles). Layout:

```
socialhome/app_engines/
  registry.py   AppEngine Protocol (engine_id, suites, steps, on_inbound,
                call, table_changed, person_left, stop) + AppEngineRegistry
  domain.py     VERB_ENGINE ("engine"), ENGINE_SUITE_FIELD, EngineCall, errors
  draw/         crypto.py (pure), domain.py (pure), service.py (AppDrawService)
socialhome/routes/app_engines.py                 …/groups/{table}/engines/{engine}[/{action}]
socialhome/repositories/app_engine_state_repo.py  app_engine_state (0138)
client/src/features/apps/engines/                engineBridge.ts + draw/ (result sheet)
```

The registry is the one gate: an app calls only engines its manifest
declares (`engines`) and this Social Home has; an inbound `engine` step is
taken only for a known engine, one of its suites and steps, and a table
whose app as installed here declares it. `AppGroupService` hands the
`engine` verb and every table change to the registry; `create_app` builds
the registry and registers each engine. A new engine is a new package under
`app_engines/` registered there — no group-service, route or wire change.
See [`protocol/app-engines.md`](./protocol/app-engines.md).

## System chats on group-DM storage

The household chat and each space's chat are not a new chat
system: it is a `group_dm` conversation the household creates itself,
marked by `conversations.system_scope` (`household` / `space`, migration
0082). Messages, edit / delete, reactions, mentions, unread, mute and the
per-member notification level are the group-DM machinery unchanged, served
by the existing `/api/conversations/{id}/...` routes.

- **Access is computed, seats are state.** `SystemChatPolicy`
  (`services/system_chat_policy.py`) answers read / write live with one
  access strategy per scope — household: an active local user while
  `feat_household_chat` is on; space (`SpaceChatAccess`): a local
  `space_members` seat (a follower reads, P10), not banned,
  `features.chat` on, the space not dissolved — posting needs a writer
  role and the space not archived, and its owner / admins / moderators may delete anyone's
  message; a scope without registered rules is refused.
  `DmService._require_membership` defers to it whenever `system_scope` is
  set. Seat rows only hold per-user state; `HouseholdChatService`
  reconciles them on `UserProvisioned` / `UserDeprovisioned` and lazily on
  `GET /api/household/chat`, and a caller the policy allows without a seat
  yet is seated on first use.
- **Out of every DM path.** `list_for_user` filters `system_scope IS NULL`
  (inbox, DM badge, the guardian's DM view), the DM GC sweep skips system
  chats, `GET /api/conversations/{id}` and the group-management calls
  (rename, add / remove, leave) answer 404, calls are refused (409
  `calls_unavailable`; an inbound `CALL_OFFER` never rings), the HA bridge
  fires no `socialhome.dm_received` (`DmMessageCreated.system_scope`),
  `DmService._fan_to_remote` never federates them, and `DmScope` plus the
  inbound `DM_*` / roster handlers refuse any id that resolves to one.
  `dm.*` WS frames carry `system_scope` / `space_id` so the SPA can route
  them to the feed / space Chat tab.
- **Child protection.** Being in the household is the consent, so guardian
  blocks never refuse a send or make the chat unusable for a protected
  account; the blocked person's messages are withheld from it (recipients,
  `list_messages`, unread, notifications) instead.
- **Notifications** link the household chat to `/?tab=chat` and read
  "{sender} in Household chat"; a space chat links to its Chat section
  `/spaces/{id}/chat` and reads "{sender} in {space}" (title only,
  §25.3). New space-chat seats start at notification level `mentions`.
- **Space chats federate, as their own events.** A space chat never
  rides the DM path. `SpaceChatService` keeps its seats in step with the
  live policy (on member join / leave, role change, ban, feature toggle,
  and lazily on `GET /api/spaces/{id}/chat`). Each local fan-out also
  asks the policy, so a seat the reconciler has not caught up on yet
  never receives anything. `SpaceChatOutbound` ships
  `SPACE_CHAT_*` (v_55) to the households holding a writer seat
  (`broadcast_to_space_members(..., only_instances=…)`); a follower-only
  household gets nothing. Every field but `space_id` is encrypted and no
  conversation id travels, because each household keeps its own chat for
  the space. Message ids are owner-bound (`space-chat-message`). The
  inbound handlers (`federation_inbound/space_chat.py`) re-check
  authorship on the space roster. The `chat_messages` catch-up resource
  carries the messages inside the space's retention window (the whole
  chat without retention) to a v_55 writer household, and the space's
  retention prunes every household's copy. See
  [`protocol/space-chat.md`](./protocol/space-chat.md).

## Map tiles

Every map surface (location pins, space zones, the Federation map) renders
raster tiles through the backend, never straight from the browser.

The reason is a hard constraint, not a preference. The OpenStreetMap
Foundation's tile usage policy requires each request to identify itself via
`User-Agent` or `Referer`, and a browser can supply neither — both are
forbidden header names, so a page cannot set them, and OSM rejects
referer-less browser requests with HTTP 403. Pointing `L.tileLayer` at
`tile.openstreetmap.org` therefore produces a grey map. Home Assistant Core
reached the same conclusion and added its own tile proxy for the same reason.

How it works:

- `MapTileService` (`socialhome/services/map_tile_service.py`) fetches
  upstream with an identifying `User-Agent`, validates the coordinates,
  bounds the response size and the number of concurrent fetches, and keeps a
  byte-capped in-memory LRU cache. The cache is memory-only on purpose —
  hosts commonly run from SD cards. A stale entry is never dropped for age:
  while upstream is unreachable an old tile is what keeps the map readable.
- `GET /api/map/config` hands the SPA a **relative**, already-signed tile
  template (`api/map/tiles?z={z}&x={x}&y={y}&exp=…&sig=…`). Relative because
  the document base under HA Supervisor ingress is
  `/api/hassio_ingress/<token>/`; an origin-anchored URL breaks haos.
- `GET /api/map/tiles` is authorised by the existing `MediaUrlSigner`
  (`SignedMediaStrategy`). Leaflet loads tiles with an `<img>`, which cannot
  carry `Authorization: Bearer`, and under ingress the SPA holds no token at
  all — a signed URL is the only mechanism that works in all three modes.
  The coordinates ride in the unsigned query string, so one signature
  authorises the whole tile endpoint; unlike the per-resource media
  signatures this capability is deliberately broad, and it exposes no user
  data.
- `map_tile_url` / `SH_MAP_TILE_URL` lets an operator point at their own
  tile server. Its query string is treated as a secret (third-party
  providers put API keys there) and is scrubbed from logs and error text.

Do not "simplify" this back into a direct tile URL in the SPA — that is the
bug this replaced.

## Link previews and the outbound fetch guard

A `text` post whose content contains a web link shows a preview card
(title, description, site name, image). The card is built **once, on the
author's household**, and then travels inside the post:

```mermaid
sequenceDiagram
    participant C as Composer (author)
    participant A as Author household
    participant W as Linked site
    participant M as Member household
    C->>A: POST /api/link-preview {url}
    A->>W: guarded GET (HTML up to </head>, ≤ 2 MiB; og:image ≤ 2 MiB)
    W-->>A: page + image
    A-->>C: {preview} (cached ~15 min)
    C->>A: POST /api/spaces/{id}/posts {content, no_link_preview?}
    A->>A: preview from cache (server is the source of truth)
    A->>M: SPACE_POST_CREATED (encrypted, carries link_preview)
    A->>M: SPACE_MEDIA_BLOB (the re-encoded image)
    Note over M: renders the card — never contacts W
```

- `LinkPreviewService` (`socialhome/services/link_preview_service.py`)
  owns the cache (per normalised URL, negative results too), in-flight
  dedupe, a per-member and per-household fetch budget, and the admin switch
  (`preferences.allow_link_preview`). The client never supplies card
  fields; it can only opt a post out (`no_link_preview`).
- The page's `og:image` is decoded under a pixel cap and re-encoded to a
  fresh WebP with no metadata (`ImageProcessor.link_preview`, in
  `asyncio.to_thread`), stored as ordinary local media and referenced as
  `api/media/<name>` — the card never hot-links the site.
- Receivers (`FederationInboundService._post_from_payload`, the space-sync
  receiver, `SpacePublicInbound`) re-validate every field
  (`wire_link_preview`: lengths, `http(s)`-only URL, image kept only as a
  local media ref) and never fetch. On the GFS public relay the card rides
  inside the encrypted inner under its own suite-tagged author signature
  (`space_public_author.verified_link_preview`), so subscribers that predate
  it still verify the post.

**`socialhome/outbound_fetch.py`** is the SSRF guard every user-supplied URL
goes through (today only link previews; use it for any future "fetch what a
user typed"):

- `http` / `https` only, ports 80 / 443 only, no user-info;
- the host is resolved by the guard and **every** answer must be globally
  routable (`is_public_address`: `is_global`, plus explicit refusal of
  loopback, RFC 1918, link-local incl. cloud metadata, CGNAT, multicast,
  unspecified, reserved, IPv6 ULA / site-local, and IPv4 embedded in IPv6 —
  mapped, 6to4, Teredo); legacy numeric IPv4 spellings (`2130706433`,
  `0x7f.1`, `0177.0.0.1`) are parsed as the address they name;
- the connection is **pinned** to the vetted addresses by a resolver that
  answers only that host, so DNS rebinding between check and connect is
  impossible; TLS still verifies against the host name;
- redirects are followed by hand (≤ 3), each hop re-vetted from scratch;
- one 5 s deadline for the whole fetch (DNS included), 3 s connect and
  per-read timeouts, bodies read in chunks and never past the cap
  (`LinkPreviewService` shares one 5 s budget between the page and its
  image, so a post create waits at most that long on the network; a page
  is read only up to its `</head>` — `stop_after` — and never past 2 MiB,
  room for heads like YouTube's ~866 KB);
- the host that is vetted is the one the client connects to: the URL is
  parsed once, by the client's own parser in its strict form
  (`http_client.parse_dialled_url`), which refuses every spelling another
  parser could read as another host or port (`127.1`, Unicode digit
  look-alikes, `:080`, a backslash before the query, any user-info); an
  internationalised name is fine;
- NAT64 / DNS64 answers (`64:ff9b::/96`) count as non-global and are
  refused, so a v6-only network behind NAT64 gets no previews (fails
  safe);
- no cookies, no `Authorization`, no proxy from the environment, a generic
  `User-Agent`.

## Security headers and Content-Security-Policy

The SPA's bearer token lives in `localStorage`, so a single injected script
is an account takeover. DOMPurify and Preact's escaping are the first line;
the Content-Security-Policy on the SPA shell is the second — even if markup
lands in the DOM unsanitised, the browser refuses to run inline or foreign
script.

- **Where it is built:** `socialhome/csp.py`. `SPA_CSP_DIRECTIVES` is the
  directive table; `build_spa_csp()` renders it once (cached) — the policy
  is the same in every platform mode.
  `SpaIndexView` / `SpaCatchallView` (`routes/spa.py`) serve it, enforced
  (not report-only), on every response that carries the shell.
- **The policy:** `default-src 'self'`, `script-src 'self'` (no
  `'unsafe-inline'`, no `'unsafe-eval'`, no hashes), `object-src 'none'`,
  `base-uri 'self'`, `form-action 'self'`, `connect-src 'self'` (fetch +
  same-host WebSocket), `worker-src 'self'` (push service worker),
  `frame-src 'self'` (sandboxed app bundles, which carry their own stricter
  CSP from `routes/app_bundle.py`), `media-src 'self' blob:`. Relaxations,
  each for one reason: `img-src` adds `data:` (QR codes, Leaflet sprites,
  app catalog icons) and `blob:` (local upload previews) — **no `https:`
  and no host**: an external picture in user content would be a tracking
  pixel for every viewer (owner decision 2026-10-05, see
  `docs/principles.md` → "No third-party fetches from user content");
  `style-src-attr 'unsafe-inline'` for the `style="…"`
  attributes in Leaflet pin / popup HTML (`<style>` elements stay blocked).
  `style-src` and `font-src` are `'self'` only: every font (Manrope,
  Fraunces, JetBrains Mono, Nunito) is bundled with the SPA
  (`client/src/styles/fonts.css`, never a font CDN, never inlined as
  `data:`). Map tiles and link-preview images are proxied/stored locally,
  so no tile host is ever needed, whatever `map_tile_url` says.
- **Same-origin framing in every mode:** the shell is
  `frame-ancestors 'self'`, and the global `X-Frame-Options: SAMEORIGIN`
  from `hardening.py` agrees with it (the SPA sets no override). HA's
  add-on panel frames `/api/hassio_ingress/<token>/` on HA's own origin
  (`haos`), and an `ha` install may sit behind a same-origin path-prefix
  proxy framed by an HA `panel_iframe`; a same-origin framer gives an
  attacker nothing, and every other origin is refused. All responses keep
  the global headers from `hardening.py` (`X-Frame-Options: SAMEORIGIN`,
  `Permissions-Policy`, `nosniff`, `Referrer-Policy`). The
  server adds them (`ServerConfig(security_headers=SECURITY_HEADERS)`), so
  streamed responses (`/api/media/*`, app bundles) and the errors the
  server answers itself carry them too; a header a handler sets
  explicitly wins. The GFS (`global_server/server.py`) has the
  same setting, so its JSON APIs, public pages and picture proxy send
  `nosniff` and friends too, but with camera, microphone and location
  switched off (`GFS_SECURITY_HEADERS`): only the household app uses them.
  The GFS picture proxy keeps its own `MEDIA_CSP`.
- **GFS public pages have their own strict policy:** the anonymous,
  server-rendered pages — landing `/`, `/spaces/{id}`, `/join/{token}`
  (live and dead), the highlight viewer `/highlight/…` (one shell for every
  URL), and the Momentum directory `/moments` + `/moments/{user}` — all
  go out through `global_server/html_page.py:html_response`, which sets
  `csp.build_public_page_csp()`:
  `default-src 'self'; script-src 'self'; style-src 'self'
  'sha256-…'; font-src 'self'; img-src 'self' data: blob:; media-src 'self'
  blob:; connect-src 'self'; object-src 'none'; base-uri 'self';
  form-action 'self'; frame-ancestors 'none'`. No `'unsafe-inline'`
  anywhere: the copy-code button is the file
  `global_server/static/copy_button.js` (it wires every
  `button[data-copy-target]`), each page's one inline `<style>` is
  admitted by the sha256 of its exact text (computed per response — the
  space / invite pages theme it with the owner's colours), and the
  landing's per-space accent stripe is a class + rule in that `<style>`
  rather than a `style=` attribute. Owner colours pass `css_color()`
  (plain hex only) before they reach the stylesheet, so a hash never
  admits attacker CSS. `img-src` names no third-party host: space cover /
  icon are `data:` URIs the household publishes, the operator header image
  is a root-relative `/media/…`, and the viewers render WebRTC bytes as
  `blob:`. Fonts (Manrope + Fraunces) come from the GFS's own
  `/static/fonts/fonts.css` (`global_server/static/fonts/`), so an
  anonymous visitor's browser never reaches a font CDN.
  `<script type="application/json">` boot blocks are inert data.
  `tests/global_server/conftest.py:assert_strict_public_page` checks every
  page and status for the header, no inline executable script, no
  `on*=` / `style=` attributes, and a hash for every `<style>`. Core
  serves no public HTML besides the SPA shell.
- **`<base href>` from `X-Ingress-Path` only behind ingress:** the shell's
  `<base href>` is rewritten from `X-Ingress-Path` only when the adapter
  advertises `Capability.INGRESS` (`haos`, where Supervisor sets the
  header), and only when the value is HA Core's exact shape
  `/api/hassio_ingress/<token>` (`^/api/hassio_ingress/[A-Za-z0-9_-]+/?$`;
  Supervisor mints the token with `secrets.token_urlsafe()`). Anything
  else — every standalone / `ha` request, `//evil`, `javascript:`, other
  paths — leaves the base at `/`. The shell carries
  `Vary: X-Ingress-Path` so a shared cache never serves one prefix's
  shell for another. The app-bundle cookie `Path`
  (`routes/app_bundle.py`) follows the same rule; both call
  `routes/ingress_path.py:trusted_ingress_path`.
- **No third-party fetches or Referer from markdown:** Pages /
  space-about markdown (`client/src/utils/markdown.ts`) renders a picture
  only from this household's own `api/…` paths (uploads). An external
  `http(s)` image becomes a plain `target=_blank` link labelled with its
  alt text (or its host), so viewing never contacts the image host; any
  other source (`data:`, `javascript:`, a non-upload relative path) is
  dropped, keeping the alt text. A DOMPurify `afterSanitizeAttributes`
  hook gives every link that is not an in-app path
  `rel="noopener noreferrer"`, and the surviving local `<img>`s
  `referrerpolicy="no-referrer"` + `loading="lazy"` (moot for a
  same-origin fetch; kept as a backstop), after the attribute allow-list,
  so an author can't override them. The post renderer
  (`client/src/components/markdown.ts`) has no image grammar and marks its
  `target=_blank` links `noreferrer`. App icons render only as
  `data:image/…` (`client/src/utils/appIcon.ts`; the published catalog
  ships `data:` SVGs) — a remote `icon_url` shows the placeholder.
- **Stored media is sandboxed:** a stored `.svg` / `.html` opened directly
  would otherwise run as a document on our origin.
  `csp.media_response_headers()` shapes every stored-file response
  (`/api/media/{filename}`, which serves feed / DM / gallery / link-preview
  files; the GFS picture proxy `/api/gfs/{gfs_id}/moments/users/{user_id}/picture`;
  the GFS's own `/gfs/moments/users/{user_id}/picture`). Only
  `image/jpeg|png|webp|gif|avif`, `application/pdf`, `text/plain`,
  `text/csv` and the audio / video the server writes itself
  (`PLAYABLE_MEDIA_TYPES`: `video/webm` from the transcoder, voice notes
  as `audio/ogg` / `.webm` / `audio/mp4` (`.m4a`), and `audio/webm`) are
  served inline. Anything else (SVG, HTML, XML, JS, `.mp3` / `.mov` /
  playlists stored through the file passthrough, unknown) becomes
  `Content-Type: application/octet-stream` +
  `Content-Disposition: attachment`, so it downloads. Every response
  carries `default-src 'none'; img-src 'self' data:; media-src 'self';
  style-src 'unsafe-inline'; form-action 'none'; sandbox` (`MEDIA_CSP`;
  `form-action` is spelled out because it does not fall back to
  `default-src`). The exception is `PLAYABLE_MEDIA_TYPES`, which drop
  `sandbox` (`PLAYABLE_MEDIA_CSP`):
  Chromium's sandboxed (opaque-origin) media document re-fetches its own
  `src` cross-origin and fails CORS, so the file would not play. A media
  document runs no page script, and `default-src 'none'` still refuses
  any. PDFs preview under `sandbox` in Chromium's PDF viewer. Profile /
  space pictures (always re-encoded `image/webp`) carry `MEDIA_CSP` as
  well. App bundles (`routes/app_bundle.py`) keep their own policy.

Rules:

- **No inline scripts.** `client/index.html` loads the pre-paint theme
  bootstrap from `public/assets/theme-boot.js`; the STT AudioWorklet is a
  Vite-emitted file, not a Blob URL (and `vite.config.ts` never inlines a
  script asset as `data:`). `tests/routes/test_spa.py` fails on any inline
  `<script>` in the template or the built shell. Don't add `eval` /
  `new Function` either.
- **New external hosts go through the builder.** A new CDN, font host,
  embed or API origin is a reviewed edit to `SPA_CSP_DIRECTIVES` with a
  one-line reason in the `csp.py` docstring — never a header string in a
  route, never a meta tag. Prefer proxying through the backend (like map
  tiles) over adding a host.
- **GFS pages are separate:** the GFS (`global_server/`) serves its own
  public HTML under `build_public_page_csp()`, not this policy. No inline
  `<script>` there either (ship a file in `global_server/static/`), no
  `style=` attributes, and an inline `<style>` only via
  `html_response(..., inline_styles=[css])`.

## Household dashboard (own port)

A wall tablet in the hallway shows the household at a glance. It is not a
household member and has no account: it signs in once with a
household-wide **dashboard password** the admin sets
(`/api/admin/dashboard*`, see [api.md](./api.md#hfs--household-dashboard);
the SPA's **Admin › Dashboard** tab, `client/src/features/admin/DashboardTab.tsx`,
drives it) and is then served by a **separate web application on its own port**
(`socialhome/dashboard/`, default `8100`).

- **Separate app + server.** `DashboardServer` (`dashboard/server.py`) owns
  one `web.AsyncServer` and moves it between "off" and "listening on port N";
  a port change binds the new port before releasing the old one, so a
  taken port (409 `DASHBOARD_PORT_IN_USE`) leaves the old one serving.
  `DashboardController` (`dashboard/controller.py`) is what the admin API
  and startup talk to: an edit touching `enabled` / `port` is saved,
  applied and — on any listener error — rolled back to the stored
  snapshot from before it, all under one lock, so concurrent admin edits
  can't interleave; other edits never touch the listener. `create_app`
  wires it in `_build_household_dashboard`, starts it last in
  `_on_startup` when the stored settings say `enabled` (a taken port is
  logged at WARNING and never stops the main app), and stops it first in
  `_on_cleanup`. `DashboardSettingsService` caches the stored settings in
  memory (every write path replaces or drops the cache), so per-request
  reads (locale, `Host` allow-list) don't hit the database. The
  `DashboardAuth` (throttle state) and `DashboardRenderer` (Jinja templates
  + preloaded static files, read from disk once at wiring time) are built
  once per process and survive a listener restart.
- **None of the main pipeline.** No main-app sign-in, no main-app bearer
  tokens and no HA ingress: on this port `X-Hass-Source` /
  `X-Remote-User-Name` come straight from the network and would be
  spoofable, so the dashboard never looks at them. The only credentials
  are its own cookie and, under `/api/display/v1/`, a paired wall panel's
  device token (below).
- **Stateless signed cookie.** `sh_dash` = `b64url(payload).b64url(HMAC-SHA256)`
  over `{v, epoch, issued_at, keep, locked, n}`. `n` is a random
  **session id**: minted at sign-in, `/lock` and `/unlock`, carried
  unchanged by renewal (an older cookie without it gets one derived from
  its signature, which renewal then carries). The 32-byte HMAC key is stored in
  `instance_config` wrapped under the instance KEK (`KeyManager`, attached
  at startup) and cached unwrapped in memory. 12 h session, 365 d when the
  tablet ticks "keep me signed in" (and for setup links), renewed after a
  day of use. It is `HttpOnly`, `SameSite=Strict`, and `Secure` over TLS or
  for a request to the admin-set `https://` address (a TLS-terminating
  proxy that keeps `Host` hands us plain HTTP); a direct plain-HTTP LAN
  request never gets `Secure`, which the browser would drop. Bumping the stored **epoch** — "Sign out all tablets" or a
  new password — invalidates every cookie at once.
- **Throttles.** Failed attempts are counted up front, per client address
  (socket peer only, never `X-Forwarded-For`): 5 per 15 min. `/login`
  also feeds a global brake — over 30 failures in 15 min hold every
  client back (logged once). The 256-bit setup token on `/enter` uses only
  the per-client limit. scrypt checks run one at a time (a semaphore) in a
  worker thread. The throttle table is bounded; a full table of locked-out
  clients fails closed. Privacy-lock PIN guesses (per locked tablet
  session, per paired panel) live in a bounded table of their own that
  never evicts a bucket with a live failure — a full one asks new locks
  to wait — so flooding the login table from many addresses can't hand a
  PIN guesser a fresh budget.
- **Wall panels (displays) + device tokens.** Small always-on screens
  (an ESPHome panel) aren't browsers, so they don't use the cookie: they
  pair with a code and then send `Authorization: Bearer <token>` to a JSON
  API under `/api/display/v1/` on the same port
  (`dashboard/display_api.py`). Pairing runs the other way round from a
  tablet: the panel calls `POST /api/display/v1/pair` (anonymous,
  10 / 10 min per client address) and shows a 6-character code (no
  look-alikes); an admin types it with a name into **Admin › Dashboard ›
  Wall panels**; `DashboardDisplayService`
  (`services/dashboard_display_service.py`) compares every pending code in
  constant time (wrong codes: one global 5 / 15 min bucket of their own,
  `DashboardAuth.begin_pair_code` — fixed size and fully separate from the
  login / PIN failure table and the login brake, so failed tablet logins
  can't hold pairing back), mints a 256-bit
  token, stores only its SHA-256 and parks the token on the pending entry,
  which the panel collects exactly once by polling its random 128-bit
  `pair_id`. Pending pairings live in memory (≤32, 10 min); the paired
  panels (`DashboardDisplay`, ≤20) are a JSON list in `instance_config`
  under `dashboard.displays`, written by `DashboardSettingsService` under
  the same lock as the epoch — so every epoch bump ("Sign out all
  tablets", a new password, a reseed of a corrupt stored epoch — checked
  before the list is first loaded) empties the list in the same write, and no
  in-flight write can bring a panel back.
  **Connect from Home Assistant** (ha / haos, `DisplayDirectory` above) is
  a second way to pair: the admin presses Connect on a panel found in HA;
  `DashboardDisplayService.connect_platform_panel` mints a single-use
  **claim** (256 bits, SHA-256 in memory, ≤20 — one per panel — 10 min,
  bound to the panel's HA id, its MAC, its published public key and the
  session epoch), seals it with the dashboard address to the panel's
  X25519 key (ECIES, suite `x25519-hkdf-sha256-aes256gcm`, see
  `docs/crypto.md`) and has HA call the panel's `connect_social_home`
  ESPHome action with `{sealed}`; the panel opens it and spends the claim
  at `POST /api/display/v1/pair/claim` (headers `X-Display-Mac`, compared
  against the MAC in HA's device registry, and `X-Display-Key`, compared
  in constant time against the key it was sealed to) and gets its token in
  that answer. HA's recorder only stores ciphertext and the panel's public
  key; the long-lived token never crosses HA. A display records the panel's
  self-reported MAC (write-once) so the HA list can show it as connected;
  a claim spend stores a new display that *takes over* the older ones
  with the same MAC (`DashboardDisplay.replaces`): they keep working until
  the new token's first authenticated request, which removes them in the
  same write (`DashboardSettingsService.take_over`) — so a claim spent by
  someone else in HA can't break the panel's working pairing unless that
  token is actually used. A later Connect drops a still-unused one, and
  so does removing (or a PIN sign-out of) the display it would take over;
  a taken-over privacy lock carries over. The 20-panel cap counts what
  stays once every pending takeover is done.
  Each group of routes has a sign-in of its own
  (`SESSION_AUTH`, `PANEL_AUTH`), which keeps the two
  credentials apart: under the prefix only the bearer token is read
  (cookies are ignored, so the same-origin `POST` check is skipped — no
  ambient credential), everywhere else only the cookie. A panel's
  `last_seen_at` / firmware / model (`X-Display-Firmware` /
  `X-Display-Model`, printable ASCII, ≤64 chars) are written at most once a
  minute. Tokens are never logged.
- **Wall-panel privacy lock + "Got it".** A panel has no cookie, so its
  lock is the `locked` flag on its stored `DashboardDisplay` record
  (`POST /api/display/v1/lock`, only while a PIN is set) — a reboot or a
  restart keeps it. The session guard answers a locked panel with the 423
  lock screen on everything but `POST /unlock`, and treats a flag with no
  PIN as unlocked (like a tablet's locked cookie); removing the PIN clears
  every flag in the same critical section, the first new PIN clears any
  left behind. `DashboardDisplayService.unlock` mirrors the tablet's
  `UnlockView`: the guess is counted before the scrypt check in the shared
  failure table, keyed on the panel id
  (`DashboardAuth.display_pin_throttle_key`, never the global brake); once
  the fifth wrong PIN in 15 min unpairs the panel (the tablet's
  sign-out; `params.remaining` never reads 0), so a new bucket takes an
  admin pairing it again.
  `POST /api/display/v1/ack` calls the same
  `HouseholdDashboardService.acknowledge` as the tablet (every eligibility
  rule re-derived) under the same 30 / 5 min budget, per panel. Admins can
  lift a panel's lock (`PATCH …/displays/{id}` `{"locked": false}`).
- **Home Assistant "Privacy lock" entity.** The ESPHome panel firmware
  exposes its lock to Home Assistant as a `lock` entity ("Privacy lock")
  on the panel's device. Locking from HA is the panel's own
  `POST /api/display/v1/lock` and always allowed (still needs a PIN).
  Unlocking from HA is PIN-less, so it is gated by the admin setting
  `DashboardSettings.panel_unlock_from_ha` (off by default):
  `POST /api/display/v1/unlock/ha` → `DashboardDisplayService.unlock_from_ha`
  answers 403 `DISPLAY_HA_UNLOCK_OFF` while it is off (the panel keeps the
  entity locked; the refusal is logged at INFO); while it is on it clears
  the stored flag, logs at INFO and writes a `display_ha_unlock` row (with
  the caller's address) to `auth_audit_log` (a failed audit write only
  warns — the lock is already lifted). It deliberately leaves the panel's
  wrong-PIN count alone: the household PIN also unlocks every tablet, and
  resetting the count on each HA unlock would let a token holder loop
  lock → 4 wrong PINs → `/unlock/ha` → lock … and guess the PIN far faster
  than the throttle allows. Failures age out of the window; only the admin
  rescue and a correct PIN reset them. The route passes the locked-panel guard like `/unlock` and is
  budgeted 6 / 5 min per panel (`DashboardAuth.begin_display_ha_unlock`),
  counted before the setting is read. The lock body and board `settings`
  carry `ha_unlock` (the wire name for `panel_unlock_from_ha`), so the
  firmware knows whether HA may unlock. **Trust note:** Home Assistant
  has no per-entity permissions, so with the setting on every Home
  Assistant user (not only admins), any long-lived access token or
  integration, a voice assistant the lock entity is exposed to, and anyone
  who can reach the panel's ESPHome API can lift the lock. The server
  only sees the panel's bearer token, so it can't tell an HA-driven unlock
  from any other call the panel makes. Operators should keep ESPHome API
  encryption on (the panel firmware ships it on by default —
  `api: encryption: {}`) and set an OTA password.
- **Wall-panel JSON (API v1).** A panel renders the same boards as the
  tablet, from JSON: `GET /api/display/v1/home` · `messages` · `notes` ·
  `map` · `person/{id}` · `theme`. There is one source for what a board
  shows — `dashboard/boards.py` builds the view models (tabs, banners,
  Overview, timeline, person page, picture view, map) once, and both the
  Jinja templates and `dashboard/display_json.py` spell them, so the panel
  can't drift from the wall. Every string a person reads is pre-formatted
  on the server (household-zone times, "in 20 min", the dashboard i18n
  catalog), so the firmware is locale-free and layout-only. Responses carry
  an `ETag` (`If-None-Match` → 304, so the 30 s poll is cheap; the clock is
  truncated to the minute for that reason). Images: WebP avatars are
  transcoded to PNG (`dashboard/avatars.py`) and emoji are transcoded to
  PNG from a bundled lossless-WebP Twemoji subset (`dashboard/emoji.py`,
  CC-BY 4.0) — the panel firmware decodes PNG only — Pillow runs in
  `asyncio.to_thread`, nothing is fetched from a third party. A panel whose
  record is `locked` gets `423` with only the lock-screen data. The contract
  is the JSON Schemas in `docs/display-api/v1/`; see
  [display-api/README.md](./display-api/README.md) for versioning.
- **Wall-panel map picture.** A panel can't run `map.js`, so
  `GET /api/display/v1/map.png` paints the Map tab server-side: the same
  view model (`map_view.py` → `dashboard/map_scene.py`), the same framing
  (`dashboard/map_frame.py` is a line-by-line port of `map.js`'s geometry,
  held to it by shared test vectors that both pytest and Vitest check),
  tiles from the shared `MapTileService` (no new upstream), Pillow in
  `asyncio.to_thread` (`dashboard/map_render.py`, Roboto bundled under
  SIL OFL — the firmware's font). `dashboard/map_png.py` bounds tile
  fetches (4 at once, 10 s per picture), paints one picture at a time and
  keeps the last eight. The `ETag` hashes everything that decides the
  pixels (scene, both schemes' colours, the tile source tag, a render
  version) plus size and scheme, so a panel's 30 s poll is a 304 that
  paints nothing; `/map` announces the default picture's. Missing tiles
  or photos leave the board colour / initials and a separate ETag
  (redrawn after a minute); a per-panel budget caps fresh paintings.
- **Discovery over mDNS.** `DisplayAdvertiser` (`dashboard/advertiser.py`,
  python-zeroconf) announces the dashboard as `_socialhome-dash._tcp`
  so panels find it without a typed address. `DashboardServer` drives it:
  announce after every successful bind, re-announce on a port change,
  withdraw (goodbye packets) on stop — the TXT contract is in
  [api.md](./api.md#hfs--household-dashboard). The name and `id` are 6
  hex characters of a domain-separated hash of the secret identity seed
  (attached at identity bootstrap, before the listener starts) — not of
  the instance id, which paired households and the GFS know and could
  match against; no household name or member data. A port change
  re-publishes the SRV record in place (`async_update_service`: no
  goodbye, no second probe). Addresses are the
  host's routable LAN addresses for the bind (`listen_host`): loopback,
  link-local and container / VM / VPN interfaces (`docker*`, `br-*`,
  `veth*`, `hassio`, `wg*`, …) are skipped, and the responder joins
  multicast only on those addresses. A loopback bind announces nothing.
  Gated on `Capability.MDNS_ADVERTISE` (standalone and `ha`; not `haos` —
  the Home Assistant App has no `host_network`, so multicast from its
  bridge network never reaches the LAN; panels there use a typed address
  or Home Assistant). Fail-soft: any error (no multicast, socket refused,
  a 10 s probe timeout) logs one WARNING until the next success and never
  touches the listener. The announcement runs in a task of its own:
  `advertise` only records the wanted port and returns, so the listener
  lock (`DashboardServer.apply`, e.g. enabling from the admin API) never
  waits for the ~1.2 s name probe; the task always converges on the last
  request, and `withdraw` waits for it (goodbye sent, sockets closed), so
  a stop or rebind straight after an enable can't be overtaken by the
  probe. Every 60 s (`RESCAN_INTERVAL_S`; not for a loopback bind) it
  rescans the LAN addresses and follows a change (DHCP renumbering, an
  interface coming up or going away) in place: the record is re-announced
  with the new set (`async_update_service`, cache-flush records so panels
  drop the old addresses) and the responder's sockets move onto it
  (`async_update_interfaces`) — no goodbye, no new probe. Losing every
  address withdraws until one is back, under the name already won. A
  failed or address-less announcement is retried on the same beat. If an
  address vanishes between the scan and the responder start (an expiring
  IPv6 privacy address on a `::` bind), the start is retried once on a
  fresh scan, or its IPv4 part; later rescans compare against the scan,
  so a persistent IPv4-only fallback doesn't flap.
- **Privacy lock.** When a guest is around, someone taps 🔒 and the
  tablet shows a neutral lock screen (household name, clock and date in
  the household time zone — no person, picture, presence, event or
  chore) until a 4–6 digit **PIN** is typed. The PIN is admin-set and
  separate from the dashboard password (`dashboard.pin_hash`, scrypt).
  The lock is a claim in the tablet's own cookie (`l`), not server
  state: it is per tablet, survives reloads and browser restarts, and
  needs no table — cookie renewal carries it over. Cookies minted
  before the claim existed (exactly `{v,e,i,k}`) still verify, as
  unlocked; only `{v,e,i,k}`, `{v,e,i,k,l}` and `{v,e,i,k,l,n}` are
  accepted. For a locked session the session guard answers every
  content route itself (lock page / `X-Dashboard-Locked` fragment
  marker / 423), so no view has to remember to check: such a route has the
  permission `UNLOCKED`, and a test lists the few that don't. Deleting the PIN
  makes locked cookies count as unlocked (nothing could unlock them
  otherwise).
  - **Races.** Only page loads renew the cookie — an allow-list of `GET` /
    `HEAD` `/`, `/messages`, `/notes`, `/map` and `/p/{id}` (with a 200); never `/fragment/…`, `/avatar/…`, `/tiles/…`, static files or
    a `POST` — and `POST /lock` revokes the incoming unlocked cookie as
    *locked* — by session id, so every renewed copy of it too: if a
    slow response still lands one, it shows the lock screen (not a
    sign-out). Renewal re-checks revocation just before
    issuing, so a request in flight across a `/lock` renews into a
    locked cookie. `dashboard.js` reloads pages restored from the
    back/forward cache.
  - **PIN throttle.** Per lock: the bucket is the locked session's id
    alone. Not the client address — tablets behind one TLS proxy share
    it, and a guesser rotating addresses (an IPv6 /64 each) would get a
    fresh bucket per address. Not the cookie value — renewal keeps the
    id, so it doesn't reset the bucket either. A locked session can't
    mint a new id: `/lock` on it changes nothing (no cookie, no
    revocation) and `/unlock` needs the PIN. Never the global brake.
    The wrong PIN that spends this lock's 5 / 15 min (or any try past
    them) **signs the tablet out** and revokes the session as *signed out*,
    so neither a copied nor a renewed cookie of it can keep guessing;
    only the household password helps then. Any other hold-back (a
    full throttle table) only asks the tablet to wait. `/unlock`
    answers with redirects only (Post/Redirect/Get); the `?pin=wrong`
    lock screen shows the tries left from the lock's bucket (the flag
    carries no number, so it can't be spoofed).
  - **Revocation is in memory.** A bounded map of session ids (10k;
    an entry lasts a full cookie lifetime from the revocation, so no
    copy issued before it outlives it). Entries are added only by a
    `/lock` from an unlocked session (a password or PIN holder) or by a
    lock's own sign-out — one per session — so someone holding only a
    locked cookie can't flood it. `/lock` records its entry before its
    first `await` and mints nothing if the session already has one, so
    concurrent `/lock`s of one copied unlocked cookie yield one locked
    session, not one PIN budget each. **An entry is never dropped while its
    cookie could still verify** — that would let a signed-out tablet
    back in. When full, entries past their cookie's lifetime or of an
    older epoch (dead since "Sign out all tablets") go first. Still
    full, the tablet-cookie key is replaced
    (`DashboardSettingsService.rotate_cookie_secret`, stored KEK-wrapped
    in `instance_config`): every tablet cookie stops verifying, durably,
    and the map is cleared. Wall panels (bearer tokens bound to the
    epoch, not cookies) stay paired — an epoch bump would unpair them
    all. Refusing new revocations or sessions instead was rejected:
    entries live up to a year, so a full map would block locking and
    the wrong-PIN sign-out that long. `cookie_key()` hands out the key
    with a per-process version, swapped together with the key after it
    is stored, and the map is cleared in that same step — so a verify
    never pairs the old key with an empty map. Claims carry the version
    that verified them: an older one counts as signed out, and `issue(…,
    continuing=claims)` (renewal, `/lock`, `/unlock`) raises
    `StaleSessionError` rather than sign it under the new key. If storing
    the new key fails, nothing changes and the map is kept (the request
    errors; fail closed). A restart forgets the map: a signed-out
    lock is a plain locked cookie again (still behind the PIN, whose
    throttle also restarts), a pre-lock copy an unlocked one. Not
    persisted on purpose — a 10k-entry write per lock is a poor trade
    for a lock-race and five more PIN guesses per restart; the durable
    revocation is the session epoch — "Sign out all tablets" or a new
    password.
- **Host allow-list (DNS rebinding).** The server (`allowed_hosts`) answers
  421 before the app sees the request to any `Host` that is not an IP literal, `localhost`, `homeassistant`, the
  machine's own host names, a home-network suffix (`.local`, `.lan`,
  `.home`, `.internal`, `.home.arpa`) or the host of the admin-set
  dashboard address — so a public name rebound to the tablet's LAN address
  can't reach the dashboard with the victim browser's cookie.
- **Headers.** A same-origin-only CSP (`default-src 'self'`, no inline
  script, inline `<style>` only by hash, `frame-ancestors 'none'`,
  `form-action 'self'`), `X-Frame-Options: DENY`,
  `Referrer-Policy: same-origin` (not `no-referrer`, which makes browsers
  send `Origin: null` on the dashboard's own form posts), a narrow
  `Permissions-Policy` (wake lock only) and `Cache-Control: no-store` on
  every page. `POST`s must be same-origin (`Origin` / `Referer` against
  `Host`); bodies are capped at 16 KiB.
- **Fixed port on the Home Assistant App.** HA Supervisor owns the host
  port mapping, so `PlatformAdapter.fixed_dashboard_port` returns `8100`
  there and the port can't be changed (422 `DASHBOARD_PORT_FIXED`);
  standalone and `ha` installs return `None` and let the admin choose.
  The tablet URL uses the *host* port instead:
  `PlatformAdapter.dashboard_host_port()` reads it from Supervisor's
  `GET /addons/self/info` `network["8100/tcp"]` (cached for the process —
  a new mapping only applies after the App restarts), and the admin API
  reports `host_port_mapped: false` when the App declares the port but the
  user hasn't turned it on (`null` when the App release doesn't declare it
  — an expected state, logged once at INFO). The host part comes from
  `PlatformAdapter.dashboard_lan_host()` — the HA host's primary private
  LAN IPv4 from Supervisor's `GET /network/info` (asked on every admin
  page load, never cached; `None` + WARNING on failure) — so an admin on
  a remote URL (Nabu Casa) still gets a tablet-usable address. Precedence:
  admin-set `address` > platform LAN host > the admin's request host.

Settings, password hash, PIN hash, cookie key, epoch and the pending setup token live
under `dashboard.*` keys of `instance_config` (no table of their own —
[database.md](./database.md)). Operator guidance (LAN only, TLS, port
mapping): [operations/household-dashboard.md](./operations/household-dashboard.md).

**What the tablet shows.** `HouseholdDashboardService`
(`services/household_dashboard_service.py`) builds the read model the
views render: a `HomeSnapshot` (people, today's events, next up, chores,
shopping, household stickies, today's school timetables, night-mode
"tomorrow") and a per-member `PersonSnapshot` — frozen types in
`domain/household_dashboard.py`. It only reads the owning services, never
anything with side effects — the one write is a "Got it" on a mention
(below) — and is *household-safe*: presence is home /
away / a zone name — plus, on Home only, each shown member's shared 4-dp
point and when it last changed, and the household's own zones, for the
Map tab (below; a person page never carries a location) — events come from members' personal
calendars (recurring ones as occurrences, a shared household event once),
and DMs, notifications, space chats and polls never appear (the
household chat only as the opt-in glance below). School is only the
timetables a member is *assigned* to: space timetables pinned to someone's
Home are deliberately ignored (unlike My Corner), because a pin is a
personal Home choice — a parent pinning a child's class plan — and on the
shared screen it would show that parent as being at school. A member the admin
hid is removed from every slice (an event or chore left with only hidden
people is dropped, and a shared event never takes its id or colour from a
hidden member's copy); a section whose household `feat_*` toggle is off is
empty and its service isn't called (person colours follow members'
calendar colours only while the calendar is on, else a fixed palette);
status text shows only with
`show_status_text`. "Today" and every time in a snapshot are in the
household zone (`HouseholdPreferences.tz`). Each slice fails soft — logged
at WARNING, empty — so one broken service never blanks the tablet. The
picture-view default (on for child-protected minors) is one shared rule,
`picture_effective`, used by the admin API too.

**Home › Map: who is where** (`dashboard/map_view.py`, `static/map.js`).
The owner reversed the earlier "no map on the wall" rule: the Map tab
shows live photo markers in Home Assistant 2026.10's people/zone style.
`HouseholdDashboardService.home` adds each shown member's GPS point (4 dp,
as stored — no extra rounding), `located_at` (the presence row's
`updated_at` in the household zone) and the household zones
(`HouseholdZoneService.list_zones`, Home first; colour via
`domain.household_zone.zone_color`, the SPA's `zoneColor` hash on
`external_id || id`) — only while the presence section is on, and never
on a person page. `map_view` puts a member a presence row places in a
zone (`home` → the Home zone, `zone` → the zone of that name) in that
zone's bubble at the zone centre — their own point is never drawn —
and everyone else at their own point (a zone name the household has no
zone for is such a point, named after it); a location over an hour old
is stale (faded, "last seen 2 h ago", never red), over a day gone;
someone sharing neither a point nor a known zone is not shown, nor is a
point whose presence is unknown (HA `unavailable` — it would read
"Away"). Visibility is the dashboard's: shown members only (minors
included, by the owner's decision) and the presence toggle; per-viewer
blocks don't apply on a wall with no viewer. The tab
exists while anyone is located; otherwise `/map` (and its fragment) 303
to Overview, as at night. The privacy lock answers `/map` with the lock
screen and `/tiles/…` with 423 like every other route (the guard, not
the view); unlock lands on Overview. Person frames are `--kf` in the
page style (`contrast.frame_color`: the person colour nudged toward
black / white until 3:1 on the light / lifted-dark bubble). The browser
draws it without Leaflet: `map.js` fits everyone at an integer Web
Mercator zoom (insets for bubbles and names, at most zoom 16; beyond
regional zoom 9 the household keeps the frame and far people get an edge
chip), keeps the frame across 30 s refreshes unless someone leaves it,
merges overlapping bubbles (screen-pixel rule) with a place caption,
places markers through the CSSOM (no style attributes — the CSP holds)
and handles selection (ring, callout, "Show everyone", 60 s reset). Tiles
come from the dashboard's own `/tiles/{z}/{x}/{y}`, which reuses the main
app's `MapTileService` (one upstream, one cache, one identifying
`User-Agent`) behind the dashboard session — the tablet never fetches
from a third party. The "Who's where" list is the accessible equivalent
of the map (`role="img"` with a spoken summary; bubbles are
`aria-hidden`).

**Household messages (opt-in glance).** With the admin's
`show_household_messages` (default off) and `feat_household_chat` on,
Home carries the household-chat messages of the last 24 hours (at most
30, newest first — one read, `CHAT_MAX_AGE` / `CHAT_SHOWN`) and
picture-view pages the newest three of the last six hours (wall-clock
age) — nothing at night, and a reader person page never reads them.
Home's Overview card shows the newest three of the last six hours of
that list (`messages.card_rows`); the Messages tab shows all of it. The source is the household group
chat only, through `HouseholdChatService.recent_messages`: a plain read
(`ConversationRepo.list_recent_messages`) that finds the chat with
`get_household_chat` and never creates it, never reconciles seats and
never moves anyone's read watermark — the tablet can't mark anything read
(never the `summary` path, which reconciles). Only what a person writes or
records counts: text (typed or dictated), photo, video, file and voice
notes; location pins (no coordinates on the wall), call entries, deleted
or blank messages, anything stamped more than two minutes ahead (shown
only once it isn't in the future) and anything from a hidden person stay
out (filtered in SQL, then again in the snapshot; a coarse `created_at`
bound lets the `(conversation_id, created_at)` index narrow the scan
before the exact `julianday` compare). Guardian blocks (§CP.F2) hold on
the shared screen and fail closed: for every protected member (hidden
ones too) the people a block separates them from never appear, and
neither does the protected member while one of those people is shown —
the chat already hides them from each other, and either could be the
one standing at the wall; if the blocks can't be read, no message shows.
An edit shows its latest text; captions of media aren't shown;
reactions, mentions and links are plain text. `dashboard/messages.py` turns each into a row —
media as "📷 Photo" / "🎬 Video" / "📎 File", a voice note as its
transcript or "🎤 Voice message", "new" + "4 min ago" for one under 15
minutes, else its clock time — and the sentence tap-to-speak reads
("Anna says: …", "Anna sent a photo."), rendered into a `data-say`
attribute (Jinja-escaped); the picture view shows the sender's face, a
💬 and one short caption line (`MessageRow.caption`, cut to 40
characters by `clip`), and a tap reads the whole message. Every sender is a shown
person whose colour is already in the page style, so a new or deleted
message just swaps in with the next fragment (no view-key change).

**Home tabs: Overview · Messages · Notes · Map** (`dashboard/tabs.py`).
Home is three views behind one rail entry (Home stays current on all
three): `/` (Overview — the glance above), `/messages` (the household
chat of the last day, grouped Today / Yesterday by the household's day,
each row one `aria-pressed` toggle that reads the whole message aloud,
text cut at 220 characters on a word) and `/notes` (every sticky on a
flat board, up to a hard bound of 100 — `MAX_STICKIES`; the "Notes · N"
label and a "+ N more" line use the true count, `stickies_total`). Overview always shows; Messages while the messages opt-in
and the household chat are on (`HomeSnapshot.messages_on` — even with
nothing to show: an empty state); Notes while the stickies section is
on. With only Overview there is no tab bar; a tab that doesn't show is
404. Every tab has the bar (with a badge counting messages under 15
minutes old that the tab lists — time-based, a shared board has no read
state; a bannered `@here` is not counted — never on
the Messages tab itself) and one alert slot under it: the offline
banner, then the `@here` banners, so "Got it" is in reach from any tab.
While an `@here` is on a banner its message is left out of the Overview
card (not backfilled) and the Messages list. Each tab has its own
fragment (`/fragment/home/messages`, `/fragment/home/notes`) and view
key (the tab is part of it, so a swap never crosses tabs); Messages and
Notes return to Overview after `idle_return_minutes`, and at night they
303 to `/` — night starting on a tab changes the fragment's view key, so
the page reloads into that redirect. The banners hide
with the day view at night; the tab bar and "See all" links stay hidden
all night, even on a woken board (they would only bounce back). Note cards (Overview's three and the Notes
board) are the household colour softened toward the page — mixed in
Oklab on the server (`contrast.note_colors`: 82 % light, 75 % dark and
at night) and emitted as `--kb` — with an ink picked against that fill
(`--kn`: the board's warm `#1f1d1a` where black would win and it still
reaches 4.5:1, else black or white); faces and lanes keep `--kt`.

**Mentions (same opt-in).** Household-chat `@here` and `@name`
mentions of the last hour that nobody has acknowledged ride along on
every page: `@here` as a banner at the top of Home, `@name` as a dot on
that person's face in the rail (and the phone face strip) plus a card at
the top of their page — a text card with "Got it" on a reader page, a
face + 💬 tile (tap to hear, on-device voices only) with a big ✓ in
picture view. `HouseholdChatService.recent_mentions` reads the newest
100 member-written messages (`MENTIONABLE_TYPES`) of the hour from the
same senders as the messages (shown, guardian blocks fail closed),
parses them with `DmMentionResolver.parse_with_here` — a dashboard-only
parse that keeps `@here`, which chat notifications still drop — and
reads every ✅ on them in one query
(`ConversationRepo.list_reactions_with_emoji`). **No new state: the ✅
reaction in `message_reactions` is the acknowledgement** — an `@here` is
seen once anyone but its sender reacted ✅, an `@name` once that person
did. A mention of a hidden person, or of the sender themself, is
skipped. "Got it" (`POST /ack`, the dashboard's one data write) is
re-derived from scratch by `HouseholdDashboardService.acknowledge`
(nothing the tablet sends is trusted; 404 for anything the wall doesn't
show), then `DmService.acknowledge_on_dashboard` adds the ✅ — as
`DASHBOARD_AUTHOR` (`household-dashboard`, no user row; the chat shows a
count) for `@here`, as the person for their own mention — and publishes
the usual `DmMessageReactionChanged` so open chats update live. The
household chat is never federated, so neither is this. Every tablet
sees it on its next refresh. The fragment carries a hidden marker (rail
badges, mention keys, the `mention_sound` switch): the rail sits outside
the swapped `<main>`, so `dashboard.js` re-badges it after each swap,
and plays one short two-note WebAudio tone (made on the device, peak gain
0.1, softer than the app ringtone's 0.12) per new mention per tablet (keys remembered in `sessionStorage`) —
never at night, never when locked (nothing is rendered), silent where
autoplay is blocked; the first tap anywhere unlocks audio.

**How it is rendered.** The views (`dashboard/views.py`) fetch a snapshot
per request and render Jinja templates (`dashboard/templates/`); the pure
`dashboard/presenter.py` decides the look — swim-lane geometry, the
night-mode item, time phrases (`dashboard/clock.py`: 24-hour times in the
household zone, localised "in 28 min" / "2 days late"). The CSP has no
`'unsafe-inline'` and pages carry no `style=` attribute, so every colour
(person, calendar, timetable, sticky, household theme) is validated as a
plain hex (`dashboard/contrast.py`) and lands only as a class (`.kN` sets
`--kc` / `--kt`, the ink picked for WCAG contrast) in **one** inline
`<style>` admitted by its sha256 in that response's CSP
(`dashboard/policy.py`). The household theme colour becomes the accent
only per colour scheme where it reaches 4.5:1 on the page backgrounds;
otherwise the built-in high-contrast accent stays. Timeline positions are
whole-percent classes (`.x-N` / `.w-N`) in the static stylesheet; a bar
too narrow for its title shows an icon (`dashboard/icons.py`: its leading
emoji or a keyword guess, else 🔹; forced below 10 % of the day, else
by a container query on its real width). A bar that is over fades only
its fill — the colour composited at 50 % over the card for each scheme
on the server (`--kp`), with black or white ink picked against that fill
(`--kq`, `contrast.past_colors`), the same rule as the wall panel — so
its label stays readable in dark mode. A past row in a day list (Home's
narrow list, a person's school and today lists) likewise fades only its
decoration — no fill of its own, the colour strip at `--kp`, the emoji at
half strength — and draws its words in `--dash-muted`, never at reduced
opacity; offline, live data (`[data-live]`) turns grey and fades only its
pictures. `test_contrast` keeps every translucent rule in the stylesheet
on a picture or a disabled control. Home also renders the day as a
chronological list, which a media query swaps in for the lanes under
600 px (the server can't know the width). On a person page events are
painted in that person's colour, not the colour of whichever calendar copy
of a shared event won the merge.

**Live refresh, offline, idle, night.** `dashboard.js` (CSP
`script-src 'self'`) ticks the clock every second from the server's time
(`data-now`; the tablet's own clock is never trusted) and reloads at the
household's midnight. Every 30 s it fetches the page's `/fragment/…`
(the `<main>` content only) and swaps it in; a fragment carries a *view
key* — a digest of everything outside `<main>`: the inline style, night
mode, the rail (names, pictures), the page, locale, PIN, idle and wake
settings —
and a different key reloads the whole page, because a fragment can't add
CSS the page's CSP never admitted. The lock marker reloads into the lock
screen, 401 goes to `/login?next=…`, 404 (person hidden) goes Home. Two
failed refreshes in a row show the offline banner (rendered hidden in
every fragment, with that snapshot's time), hide relative times
(`data-rel`) and grey "now" / presence (`data-live`) until a refresh works.
A person page, and Home's Messages / Notes tab, returns to Overview after
`idle_return_minutes` without a touch. A Messages-tab row keeps
`aria-pressed` in step with what is read, and a polite live region
(`[data-say-status]`, outside `<main>` so a refresh never cuts it off)
says "Reading Anna's message aloud".
A household message is a `<button>`: a tap reads its `data-say` with the
browser's `speechSynthesis` in the page language — only on a tap, one
utterance at a time, a second tap stops it, a swap that drops the message
(deleted, pushed out or aged out) stops it too, and so does leaving the
page; a static 🔊 badge shows while it speaks (on a picture tile only
then — the tile itself is the affordance). Speech never leaves the
tablet: only an on-device voice (`localService`) for the page language
is used — never a remote one such as Chrome's "Google …" voices — and an
utterance whose voice can't be pinned isn't spoken (the engine could
fall back to a remote default). Only where such a voice exists (checked
again when voices load late) does the script add the "Read aloud"
description and the 🔊 affordance; elsewhere the message is still shown
and a tap does nothing.
That return and the midnight reload first probe the server and, while it
can't be reached, keep the last page and the ticking clock (retrying).
With `keep_screen_on` the Screen Wake Lock is requested and re-acquired
when the page becomes visible again. Every 10 minutes the content drifts
1–2 px against burn-in (not under `prefers-reduced-motion`). Night mode is
decided on the server (`is_night`, the household's night window): the
page shows only a dim clock, the date and the first item of the morning
(today's next before noon, tomorrow's first from noon on); the day view is
rendered too but hidden, and a tap shows it — rail and lock button
included — for 60 s. Without JS the page reloads every two minutes
(`<noscript>` refresh).

**Picture view.** A person with `picture_view` (the admin's per-person
choice; default on for child-protected minors, `picture_effective`) gets
`_person_picture.html.j2` instead of the reader page — pictures first,
every tile's real title and time in its `aria-label`. Each tile also
carries a small muted helper caption (`PictureTile.caption`: the title;
NOW / NEXT add the start time, "All day" for an all-day event) and each
section a small-caps label, for a grown-up explaining the picture; both
are `aria-hidden` (the label already says it) and use `--dash-muted`,
which clears 4.5:1 on the tile and card surfaces in both themes and at
night (`tests/dashboard/test_contrast.py`).
`dashboard/picture.py` builds it from the same `PersonSnapshot`: hand
angles from the household wall time; the NEXT *wedge*, a time-timer
sector of the clock face from the minute hand clockwise to where it will
be when NEXT starts (real minutes, computed in UTC so a DST switch can't
stretch it; capped at a full disc from 60 minutes out, repeated as a pie
on the NEXT card); the day's items bucketed into four day parts (🌅 < 12,
☀️ < 17, 🌇 < 20, 🌙) with past / running / cancelled states; tomorrow as
"sleeps"; today's jobs and who's home vs away. The clock is inline SVG
drawn only with presentation attributes (the CSP forbids `style=`);
`dashboard.js` re-checks every second, writes the hands when they
change (`setAttribute("transform", …)`, the same formula), and the wedge — like a relative time — is
`data-rel`, hidden while the data is stale. Icons come from
`dashboard/icons.py`: a lesson's own timetable icon, a title's leading
emoji, else a keyword guess over normalised words (casefolded, diacritics
stripped) in en / de / es / fr / nl that mirrors the SPA's `suggestIcon`
— whole words for short keywords, word starts for 4 letters, anywhere in
a word from 5 letters so German compounds match, with explicit
word-start / whole-word markers where a stem hides in common words or
surnames ("Kerstin", "Müller", "zwischen", "Preise") — else a neutral
🔹. The subject table (kept equal to the SPA's by a test) is used only
for lessons; a title's leading emoji counts only when it is a picture,
not a letterlike or enclosed letter / digit (©, Ⓜ️, 🅰️, 🔟).
Home's narrow lane bars use the same guess. Picture mode is part of the
view key (it changes the rail and the night view), so toggling it reloads
the tablet; night mode for a picture person is the analog clock, 🌙 / 🌅
and the morning's first icon.

## Where things live

| Concern | Path |
|---|---|
| Domain types (frozen dataclasses) | `socialhome/domain/` |
| Repositories (the only place SQL lives) | `socialhome/repositories/` |
| Services (business logic) | `socialhome/services/` |
| Federation (envelope, signing, transport, sync) | `socialhome/federation/` |
| Routes (`BaseView` subclasses) | `socialhome/routes/` |
| App engines (Social Home features apps call at tables; registry + one package per engine) | `socialhome/app_engines/` |
| Background schedulers | `socialhome/infrastructure/` |
| Platform adapters (HA / HAOS / standalone) | `socialhome/platform/` |
| Household dashboard (own-port app, cookie auth) | `socialhome/dashboard/` |
| DB layer + Unit of Work | `socialhome/db/` |
| Schema | `socialhome/migrations/0001_initial.sql` |

The repository layer never imports from services; services depend on
`Abstract*Repo` Protocols, never on `Sqlite*Repo` concretes. `BaseView`
maps domain exceptions to HTTP responses centrally
(`socialhome/routes/base.py`). See `CLAUDE.md` for the full set of
architectural rules.

**Space-content repositories carry the space boundary.** Every mutator on
a space-content table (`space_posts`, `space_post_comments`, `space_tasks`,
`space_task_lists`, `space_pages`, `stickies`, `space_calendar_events`,
`space_calendar_rsvps`, the `space_poll_*` / `space_schedule_*` family,
`gallery_albums`, `gallery_items`, `space_zones`, `bazaar_listings`, `bazaar_bids`) takes a
`space_id` and scopes its statement with it — `AND space_id = ?`, an
`ON CONFLICT` clause that never rewrites `space_id` and refuses a row of
another space, or, for a child row, a parent check inside the same
statement or transaction. The mutator reports whether a row was affected
so the caller can refuse and log. Authorisation for a federated write is
checked against one space id (see
[`docs/protocol/spaces.md`](protocol/spaces.md)); putting the predicate in
the repository is what makes the write land in that same space. Tables
whose rows can also be household-owned take `space_id: str | None`
(`None` = the household's own row, never passed by a federation handler);
repositories shared with a household surface (polls, gallery) expose the
scoped federation writes as separate `*_in_space` methods.

**Federated writes are bound to the sending household's members.** Inside
the gated space, every inbound content handler resolves the users a
payload names (author, creator, voter, seller …) — or, for an edit or
delete, the stored row's owner — and requires a live seat for that user on
the envelope's signed `from_instance` in `space_remote_members`
(`socialhome/federation/space_authorship.py`). Moderators (the host, or a
household holding a live `admin` seat) may edit and delete owned rows;
collaborative rows (tasks, pages, stickies, calendar events) accept any
writer household; the host may relay a remote member's create. The §25.6
catch-up stream is held to the same rules unless it comes from the host —
its tombstone resources (`posts_deleted`, `comments_deleted`,
`pages_deleted`, `task_lists_deleted`, `tasks_deleted`,
`stickies_deleted`, `calendar_deleted`, `gallery_albums_deleted`,
`gallery_items_deleted`, `space_zones_deleted`,
`chat_messages_deleted`) to the live delete rule. What it streams is the
space's retention window for live posts and chat (everything without
retention; gallery items and every tombstone resource always in full),
read page by page in bounded memory — never a fixed count. The 30-minute
periodic re-sync is `incremental`: no media re-ship, and — for the
content resources (posts and their polls / schedules / listings,
comments, chat, gallery, calendar, stickies, zones, task lists, tasks,
pages, timetables and every tombstone resource) — only the rows changed
since the stream the household last confirmed; only the roster (bans,
members, member pictures), which every record is admitted against, is
streamed whole every time. Each covered row
carries a trigger-maintained change stamp from one monotonic per-household
counter (migrations 0086, 0088), and the provider keeps, on the household's
`space_instances` row, the counter snapshot of its last confirmed stream.
The requester echoes, from its own `space_instances` row (migration 0087),
the snapshot of the last stream it applied cleanly (`have_seq`), and the
provider streams since the lower of the two — so a household restored from
an older file snapshot re-streams the gap on its next periodic session;
no watermark, no echo, a changed session shape (record shape, the
household's version, retention, its resource set) or a last full stream
older than a day falls back to the whole window. A full stream's catch-up
media is bounded on every path (the files of the last 30 days' items, ≤ 200
per stream; older ones arrive on view). While a space's host does not answer
a round's BEGIN, a member asks ONE trusted (admin / moderator) household
for the bounded `SPACE_SYNC_RESUME` — that household's own people's rows
and their files (v_92); a missing file on view goes to the host, and to a
helper only while the host is silent or unreachable (`SPACE_MEDIA_WANTED`). A session is reaped only when idle,
never mid-stream; see
[`protocol/sync.md`](./protocol/sync.md#what-a-sync-streams) and
[incremental sessions](./protocol/sync.md#incremental-sessions-change-stamps--per-household-watermark).
Because every author is bound to the roster mirror, the mirror must heal on
its own: the host sends a v_32 roster snapshot on seat, on a member's
upgrade, and in reply to a member's sync BEGIN whose `roster_digest` (a
SHA-256 of the live seats it mirrors, `domain/space_roster_digest.py`)
differs from the host's for it — never on the host's own timer, so with
gossip working a roster repair costs zero envelopes (an older household's
`roster_echo` is answered the same way); only an admitted BEGIN counts, and
by one rule: a mismatch gets one snapshot (the host's live seats and its
removals of the last 30 days — every removal on a consecutive repair —
merged entry by entry, strictly newer wins; a seat of the host's own
household it does not name ends, any other household's seat is never
inferred from absence) unless one went to that
household within its cooldown — 30 min, doubling to a day on every
consecutive mismatch — with at most two repair snapshots a minute per space
and six host-wide, so a restart cannot burst — and a
write that beat the gossip
seating its author or household waits in a bounded in-memory buffer until
the seat lands. The per-family table is in
[`docs/protocol/spaces.md`](protocol/spaces.md).

**Per-feature access levels are enforced on every household (v_42).** A
space's `posts` / `pages` / `tasks` / `stickies` / `calendar` access level
(`open` / `moderated` / `admin_only`) is decided by the pure
`SpaceFeatures.access_decision` and asked twice: by each local write path
through the behaviour-only `ContentAccessMixin`
(`socialhome/services/content_access.py`, composed into `SpaceService`,
`SpaceTaskService`, `StickyService`, `SpaceCalendarService`,
`SpacePageService` and the bot bridge) against the household's own copy of
the features, and by every receiver — inbound handlers and non-host sync
records — through `SpaceAuthorship.access_admits`, which binds the
payload's `actor_user_id` to the sending household before checking its
seat. See [`docs/protocol/spaces.md`](protocol/spaces.md#feature-access-levels-v_42).

## Spec references

- §2 — design principles (mirrored in [`principles.md`](./principles.md))
- §4 — architecture overview (this page)
- §4.1 — identity system
- §4.2 — progressive sync and DataChannel
- §4.3 — space cryptographic identity
- §4.4 — resilience and outage recovery
- §11 — instance pairing
- §13 — spaces
- §24.11 — inbound validation pipeline
- §25.8 — post-quantum signature migration
