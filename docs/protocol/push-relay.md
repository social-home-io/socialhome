# Push notifications & WebRTC signalling (no GFS)

Two things this page used to describe as GFS services are not, and never
shipped that way:

1. **Push notifications** are sent by the recipient's **own household**,
   straight to the push service of the person's device (Web Push) or to
   their Home Assistant Companion app. No GFS takes part, and no other
   household does: a household notifies only its own people, about events
   it already received.
2. **WebRTC signalling** for the household-to-household DataChannel
   (`fed-v1`) travels as signed federation events between the two paired
   households (`FEDERATION_RTC_OFFER` / `_ANSWER` / `_ICE`), inside their
   sealed federation envelopes like any other event: over the HTTPS inbox,
   the mesh, or the GFS relay tier (`/gfs/envelope`, the fallback for paired
   households), where a GFS carries it only as ciphertext and can't tell it
   from any other envelope. The GFS rendezvous routes that
   once existed (`/gfs/rtc/*`) were removed without any release calling
   them (`socialhome/global_server/routes/rtc.py`). The only WebRTC the GFS
   brokers is a public highlight's anonymous viewer
   ([highlights_public.md](./highlights_public.md)).

## Scope

- **HFS**: stores its people's push subscriptions, sends their
  notifications, and signals the federation DataChannel to each paired
  household — and, on demand, to a household met only through a GFS that
  is seated with it in a shared space (v_97, owner-approved 2026-11-28:
  both then see each other's IP; standard behaviour, no setting; see
  [principles](../principles.md#sign-off-households-met-through-a-gfs-may-connect-directly-owner-approved-2026-11-28)).
  Such a link opens only on demand (a single-reader file fetch,
  [media.md](./media.md)), its signalling travels as that pair's sealed
  events through the GFS relay, each side takes it only from a v_97
  household seated with it in a shared space, and it closes after 10
  minutes idle (at most 8 kept).
- **GFS**: no push, and no signalling of its own between households. It
  may carry a household's sealed envelopes on its relay tier, signalling
  included, only as ciphertext. What the GFS does is listed in
  [discovery.md](./discovery.md): the public-space directory, the
  encrypted relay of public / global space content to followers, sealed
  household-to-household envelopes (§D2b invite links, and the relay
  fallback for paired households), and public moments and highlights.

## Event types

RTC signalling (household to household, inside sealed envelopes):
`FEDERATION_RTC_OFFER`, `FEDERATION_RTC_ANSWER`, `FEDERATION_RTC_ICE`. Since
v_97 they are in `SPACE_SESSION_ALLOWED_EVENT_TYPES`: a seat sends them
through the GFS relay, and `FederationService._handle_transport_event`
takes them from a seat only through the shared-seat gate
(`shares_a_seated_space`).

Push has no event type of its own. A household turns an event it received
(a DM, a post, a mention…) into a local notification for its own people.

## Flow — push to a DM recipient

```mermaid
sequenceDiagram
    autonumber
    participant A as HFS A (sender)
    participant B as HFS B (recipient's household)
    participant WP as Web Push service<br/>(the browser vendor's)
    participant D as Recipient device
    A->>B: DM_MESSAGE (signed, encrypted federation event)
    B->>B: persist, pick the recipient's<br/>push subscriptions
    B->>WP: Web Push (VAPID-signed,<br/>encrypted to the subscription)<br/>title only
    WP->>D: push notification
    Note over D: tapping it opens the SPA at the<br/>conversation (click_url), which reads<br/>the message from its own household
```

In `ha` / `haos` mode the platform's push provider
(`platform/ha/providers.py` `HaPushProvider`) delivers through the
person's configured HA `notify.*` service instead (their Companion app).

## Flow — federation DataChannel bootstrap

```mermaid
sequenceDiagram
    autonumber
    participant A as HFS A (offerer)
    participant B as HFS B (answerer)
    A->>B: FEDERATION_RTC_OFFER (sealed envelope,<br/>HTTPS inbox, mesh or GFS relay)
    B->>B: build answer
    B->>A: FEDERATION_RTC_ANSWER
    par trickle ICE (both directions)
        A->>B: FEDERATION_RTC_ICE
        B->>A: FEDERATION_RTC_ICE
    end
    Note over A,B: fed-v1 DataChannel open —<br/>events ride it from now on,<br/>the HTTPS inbox stays the fallback
```

The ICE candidates are sent only after the OFFER is queued, so a candidate
never overtakes its offer (`federation/transport.py`). TURN credentials
are the household's own (`webrtc_turn_*`, see `docs/operations/turn.md`).

Since v_97 (chanK review N1/N2):

- **OFFER / ANSWER / ICE never ride the DataChannel** they set up — a
  restarted household's ANSWER must not vanish into the old side's dead
  channel. They take the HTTPS inbox, the mesh or the GFS relay.
- **An OFFER replaces a live link at most once per rebuild floor**
  (60 s): the other side restarted and dials again. A second OFFER within
  the floor — a stale one, a reordered glare one, a flood — is ignored.
- **OFFER, ANSWER and ICE candidates are best effort** (`BEST_EFFORT`):
  one that does not go through at once is dropped — never queued, never
  marking the household unreachable. An OFFER queued while its candidates
  were dropped would arrive without them, so a side whose OFFER / ANSWER
  did not go aborts the handshake (the peer is dropped like a failed one,
  under the rebuild backoff) and the next send dials again. Cost: each is a
  few hundred bytes; over the GFS relay a handshake costs ≈ 2–6 KiB in
  all.
- **`[federation] webrtc = false`** (owner 2026-11-28) turns direct links
  off for an operator behind a network that blocks WebRTC: the household
  never dials, answers no OFFER and drops every candidate; every envelope
  and file takes the HTTPS inbox, the web address or the relay
  ([media.md](./media.md)).
- **Households met through a GFS exchange web addresses too**, so a file
  can take HTTPS before the relay: a reader announces its own inbox address
  inside the sealed request (`web_address`), guarded as in
  [principles](../principles.md#sign-off-households-met-through-a-gfs-may-connect-directly-owner-approved-2026-11-28).

## Push privacy (§25.3)

A notification carries the title only. The body is omitted for DMs,
location messages and any other user-generated content.

**A push says who and where, nothing else** (owner decision D11). It may
name people, spaces and chats — these are labels. It never carries message
text, post or comment text, a task title, an event name, a moment caption
or a reaction emoji. So the lock screen shows "Anna in Weekend plans",
"Ahmed assigned you a task in Familie Alpha", "Chloé changed an event
you're going to" or "Ben reacted to your moment". An invite can come from
a household the person never paired with, so its push never names the
space ("Zoë invited you to a space"); the app shows which one.

Every notification type decides in one place what its push says
(`socialhome/services/notification_service.py`): `_PUSH_AS_IS` lists the
types whose title already names only people, spaces and chats, and
`_PUSH_TITLES` gives every other type a who-and-where title, most specific
variant first (with the space, with the person, neither). A type in
neither table pushes a generic "New notification". A test fails when a new
type is in neither table.

Every title, in the app and on the push, is written in the recipient's
own language from the backend catalog (`socialhome/i18n/messages/`; en,
de, nl, fr, es). The in-app notification keeps the full text (for example
"You were assigned: Steuererklärung"). The content is read when the person
opens the notification, from their own household, over an authenticated
request.

Each in-app notification sends one push per device. The Web Push payload
is `{title, click_url?, tag?}`:

- `click_url` is the notification's in-app link. The service worker
  (`client/public/sw.js`) resolves it against its own scope (the HA
  ingress prefix under `haos`, `/` otherwise) and never outside it, then
  focuses an open Social Home window and moves it there, or opens one.
- `tag` is `<type>:<link>` (or `<type>:<notification id>` without a link).
  A repeat on the same item, such as a burst of messages in one chat,
  replaces the notification on the device without alerting again;
  different items never replace each other.

The household sends Web Push on a worker thread, a few devices at a time,
so a slow push service never stalls the server.

## Withdrawing a push

A push comes off the person's devices once it no longer needs attention:

| Trigger | Tags withdrawn |
|---|---|
| A notification read on any device (`POST /api/notifications/{id}/read`, `read-all`, `read-by-link`, `read-by-object`) | the tag of every row that flipped |
| A conversation opened (`POST /api/conversations/{id}/read`) | `dm_message:`, `dm_mention:`, `call_missed:` and `chat_added:` + the chat's link (a chat message has no row, so its push is withdrawn by link) |
| A "Needs you" item handled by another admin (the `handled` list of the `unread_count` frame) | the tag of each recipient's row about it |
| A ringing call answered (on any device), declined, or its invite withdrawn (`CallRingStopped`) | `call_missed:<chat link>` — the ring's tag |

A call that rings out or that the caller gives up on before anyone answered
is **not** withdrawn: "Missed call from Anna" replaces the ring under the
same tag (`CallMissed`).

What it costs:

- **Only what was pushed.** The household remembers, in memory, which tags
  it pushed to whom (`PushWithdrawService`, at most 200 per person, for 3
  days). Reading an in-app-only row, a silent repeat or something already
  withdrawn sends nothing. After a restart older pushes stay on the device
  until they are swiped away or replaced.
- **Coalesced.** Withdraws for one person gather for 2 s and go out as one
  Web Push per device (`{"withdraw": [tags], "tag": first}`; split only past
  3 000 bytes). Opening a chat, then the bell, then a page within a second
  or two is one push, not three. A fresh push with the same tag cancels a
  withdraw still waiting.
- **No content.** A withdraw has no title and no text, only tags (§25.3).

**Web Push.** The service worker (`client/public/sw.js`) closes the shown
notifications with those tags (`registration.getNotifications()`) and shows
nothing. Browsers differ on a push that shows nothing, so the household
only sends a withdraw where it is safe:

- **Chromium (Chrome, Edge, Samsung Internet, Opera, Brave; push services
  `fcm.googleapis.com`, `*.notify.windows.com`): sent.** Chromium only
  counts whether a notification of the site is on screen or a tab of it is
  visible after the push. If neither, the push spends from a silent-push
  budget tied to how much the person uses the site; only when that budget
  is spent does Chromium show its own "This site has been updated in the
  background" notice, and it removes that notice once a real notification
  shows. The subscription is never cancelled
  (`chrome/browser/push_messaging/push_messaging_notification_manager.cc`,
  `DidCountVisibleNotifications` / `ProcessSilentPush`).
- **Safari (`web.push.apple.com`): not sent.** WebKit cancels a push
  subscription after three pushes that show no notification (WebKit bug
  236863, "Enforce silent push quota"; webkit.org "Meet Web Push").
- **Firefox (`*.push.services.mozilla.com`): not sent.** A push without a
  notification spends a quota that only visiting the site refreshes, and an
  exhausted quota expires the subscription (MDN, Push API).

On Safari and Firefox a handled push stays until it is swiped away or a
newer push with the same tag replaces it. A "Handled" replacement
notification was considered and rejected: it would leave something on the
lock screen for every read, which is the opposite of the goal. The extra
`tag` field is for a service worker from before withdraws: it shows the
push as a plain notification under that tag, so it replaces one of the
withdrawn notifications quietly instead of adding one.

**Home Assistant Companion app.** For a person whose notify target is a
`notify.mobile_app_*` service, each tag gets a `clear_notification`:
`{"message": "clear_notification", "data": {"tag": <hashed tag>}}`, the same
hashed tag the push carried (`companion_tag`), one call per tag, at most 20
per burst. Contract: companion.home-assistant.io/docs/notifications/
notifications-basic, "Clearing". The push relay treats it as a command, so
it never counts toward the 500-a-day limit
(home-assistant/mobile-apps-fcm-push `functions/android.js`
`androidMessagesToIgnore`, `functions/ios.js` `clear_notification`, both
`updateRateLimits = false`, @ 72200467). The docs note the app may need to
have been used recently for a clear to land. Any other notify target (a
notify entity, a group, another service) gets nothing: it would show
"clear_notification" as a message. A failed call is logged as a warning.
Standalone's `notify_endpoint` webhook has no withdraw.

## Subscription lifecycle

- `GET /api/push/vapid_public_key`: this household's VAPID public key, for
  the browser's `pushManager.subscribe`. The key pair is generated on first
  start under the data directory.
- `POST /api/push/subscribe`: the device registers its subscription
  (endpoint and keys) with its own household.
- `DELETE /api/push/subscribe/{sub_id}`, `GET /api/push/subscriptions`:
  remove and list the person's devices.

## Implementation

- `socialhome/services/push_service.py`: Web Push sends (VAPID, via the
  optional `pywebpush`) and subscription bookkeeping; withdraw payloads
  and which push services get them (`tolerates_silent_push`).
- `socialhome/services/push_withdraw_service.py`: what was pushed to whom,
  and the coalesced withdraw.
- `socialhome/platform/adapter.py` (`PushProvider`) and
  `socialhome/platform/ha/providers.py` (`HaPushProvider`): the platform
  push path.
- `socialhome/federation/transport.py`: the `fed-v1` DataChannel and its
  `FEDERATION_RTC_*` signalling.
- `socialhome/global_server/routes/rtc.py`: what is left on the GFS side,
  the Ed25519 check of signed household → GFS requests (no signalling
  rendezvous).

## Spec references

§24.12.5 (federation-level WebRTC signalling),
§25.3 (push privacy),
§25.8.21 (encryption-first rule).
