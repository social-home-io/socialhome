# Pairing

The one-time handshake that establishes an end-to-end encrypted trust
relationship between two HFS instances. All subsequent federation
traffic between the pair rides on the directional session keys derived
here.

## Scope

- **HFS**: full participant. Scans / presents a QR code, runs the
  three-message DH handshake, stores the resulting session keys.
- **GFS**: uninvolved for a classic code (`reach = url`, the default) —
  pairing is strictly peer-to-peer. A code with a **GFS reach**
  (`url_gfs` / `gfs`, [below](#reach--pairing-through-a-gfs)) names ONE
  connection server both households use; it relays the sealed
  peer-accept / -confirm as opaque, identity-free blobs and learns
  nothing else.

**Not a pairing:** the §D2b invite-link bootstrap redeem
([`invites.md`](./invites.md)) also short-circuits the §24.11 pipeline
with a self-signed, TOFU-verified body, but it is not a handshake — it
creates a **space-scoped** `remote_instances` row
(`InstanceSource.space_session`) that is excluded from DMs, the user
roster, presence, the friends constellation and the auto-pair vouching
relay, and it publishes no `PairingConfirmed`. It runs over the
connection server rather than the inbox URL, and it never creates a
paired (`manual`) row — a GFS-reach pairing does. Such a seat is never
taken for a pairing, and the two households can still pair
([below](#pairing-with-a-household-you-share-a-space-with)).

## Event types

`PAIRING_INTRO`, `PAIRING_INTRO_RELAY`, `PAIRING_INTRO_AUTO`,
`PAIRING_INTRO_AUTO_ACK`, `PAIRING_INTRO_AUTO_ACK_VIA`,
`PAIRING_ACCEPT`, `PAIRING_CONFIRM`, `PAIRING_PEER_ACCEPT`,
`PAIRING_PEER_CONFIRM`, `PAIRING_ABORT`, `UNPAIR`, `URL_UPDATED`.

## Receiver rules

- An inbox `PAIRING_CONFIRM` never confirms a pairing. A pairing becomes
  `CONFIRMED` only through this household's own verification step (the
  admin entering the code, the token-bound peer-confirm, or the vouched
  auto-pair finalisation); the event is logged at WARNING and ignored.
- The first authenticated envelope from a household this admin approved
  through a trust relay (a keyed `pending_sent` row) confirms that pairing
  ([auto-pair](#flow--auto-pair-via-relay)); nothing a pending peer sends
  ever confirms a pairing-code half-pair.
- A household we hold a space seat for is not paired: every pairing check
  asks `is_paired` (confirmed and not `space_session`), never the status
  alone. Its pending half waits beside the seat
  ([below](#pairing-with-a-household-you-share-a-space-with)), and the
  seat is replaced only on proof that the other household confirmed.
- `PAIRING_ABORT` cancels a pending session only when the peer identity
  stored on it derives to the envelope's `from_instance` — a household
  can cancel its own handshake, never another's. It also drops the
  sender's half-pair row unless that pairing is confirmed, and — only the
  one of the code it names — our half kept beside the sender's space seat
  (never the seat). A space seat may send it only while such a half
  exists. Sent by an admin
  cancelling a pending pairing ([below](#cancelling-a-pending-pairing)) and
  by a trust-relay target declining a request.

## Flow — direct QR handshake

The bootstrap handshake rides the **federation inbox URL** as two
plaintext, Ed25519-signed federation events: `PAIRING_PEER_ACCEPT`
(B → A) and `PAIRING_PEER_CONFIRM` (A → B). The receiving
federation-inbox view peeks the body's `event_type` and dispatches
pairing events directly to the pairing coordinator — short of the
§24.11 pipeline, which assumes a confirmed `RemoteInstance` row that
doesn't exist until pairing completes.

The federation inbox path is the only public surface peers reach
through the HA / HAOS Supervisor Ingress proxy, so anchoring the
bootstrap there is what keeps QR pairing working under those modes.
Auth is the body's Ed25519 signature (TOFU on first contact, plus
the SAS round-trip to close the MITM window).

```mermaid
sequenceDiagram
    autonumber
    participant A as HFS A<br/>(inviter)
    participant B as HFS B<br/>(scanner)

    A->>A: admin picks "share our home"<br/>(pre-set from share_home_default)<br/>→ generate QR (own_inbox_id, identity_pk,<br/>dh_pk, inbox_url, token, expiry,<br/>home_lat? / home_lon? only when on)
    Note over A,B: user shows QR to B

    B->>B: admin picks "share our home" → scan QR<br/>→ accept_pairing(share_home)<br/>derives shared DH secret,<br/>stores local RemoteInstance for A<br/>(share_home = B's choice)
    B->>A: POST {A.inbox_url}<br/>{event_type: PAIRING_PEER_ACCEPT,<br/>B.identity_pk, B.dh_pk,<br/>B.inbox_url, B.display_name,<br/>token, SAS, home_lat?, home_lon?,<br/>Ed25519 signature}

    A->>A: federation-inbox view dispatches<br/>PAIRING_PEER_ACCEPT → handle_peer_accept:<br/>TOFU verify sig, derive shared secret,<br/>KEK-encrypt keys, save RemoteInstance for B,<br/>publish PairingAcceptReceived
    A-->>A: WS pairing.accept_received →<br/>admin UI auto-fills SAS digits

    Note over A,B: admins compare SAS<br/>out-of-band

    A->>A: admin enters SAS → confirm_pairing()<br/>flips local RemoteInstance → CONFIRMED
    A->>B: POST {B.inbox_url}<br/>{event_type: PAIRING_PEER_CONFIRM,<br/>token, A.instance_id, Ed25519 signature}

    B->>B: federation-inbox view dispatches<br/>PAIRING_PEER_CONFIRM → handle_peer_confirm:<br/>verify sig with stored A.identity_pk,<br/>flip local RemoteInstance → CONFIRMED,<br/>publish PairingConfirmed

    Note over A,B: both sides hold CONFIRMED pair;<br/>normal §24.11 federation starts here.
    A-->>B: URL_UPDATED<br/>(if URL changes later)
```

### `PAIRING_PEER_ACCEPT` body fields

| Field | Required | Notes |
|---|---|---|
| `event_type` | yes | `"PAIRING_PEER_ACCEPT"` |
| `identity_pk` | yes | B's Ed25519 public key (base64). |
| `dh_pk` | yes | B's X25519 ephemeral DH public key (base64). |
| `inbox_url` | yes | B's federation inbox URL. May be `""` only on a GFS-reach pairing when B carries `keywrap_*` (B has no address; A reaches it through the bootstrap GFS). |
| `display_name` | no | B's household display name. |
| `token` | yes | The pairing token from A's QR / copy code. |
| `verification_code` | yes | SAS digits to be verified out-of-band. |
| `sig_suite` | no | `"ed25519+mldsa65"` when B supports hybrid PQ signatures. |
| `pq_identity_pk` | no | B's ML-DSA-65 public key (when `sig_suite` is hybrid). |
| `pq_algorithm` | no | PQ algorithm name (when `sig_suite` is hybrid). |
| `home_lat` | no | B's household latitude as the centre of its ~3 km grid cell (`coarse_home_for_peer`) — never the 4 dp home; A coarsens again on receipt. Sent only when B's admin shares B's home with A ([below](#home-sharing-is-chosen-before-the-handshake)) and both `home_lat` and `home_lon` are available (HA / HAOS mode, or operator-configured). See [home-location.md](./home-location.md). |
| `home_lon` | no | B's household longitude, the same ~3 km cell centre. |
| `keywrap_pk` | GFS reach | B's static X25519 key-wrap public key (hex) — what A seals relayed traffic to. |
| `keywrap_sig` | GFS reach | Ed25519 self-signature of `keywrap_pk` by B's identity key (b64url). A verifies the binding and refuses the accept on a mismatch (fail closed). |
| `keywrap_suite` | GFS reach | `"x25519"` (`keywrap_seal.KEM_SUITE_X25519`). Unknown or missing → refused, never defaulted. |
| `proto_version` | GFS reach | B's protocol version, recorded as a high-water mark so A can probe relay routes as soon as the pair confirms. |
| `signature` | yes | Ed25519 signature over the body (TOFU auth). |

### Household inbox URLs

Every inbox URL a household learns from outside — the QR / copy code's
`inbox_url`, the `PAIRING_PEER_ACCEPT` body's `inbox_url`, the simple-pairing
`a_inbox_url` / `from_a_inbox_url` / `c_inbox_url`, and `URL_UPDATED` — is
checked where it enters, before anything is stored or sent
(`socialhome/peer_url.py::validate_peer_url`):

- scheme `http://` or `https://`;
- a host is present;
- no credentials (`user@` / `user:pass@`) in the URL;
- no whitespace or control characters, a valid port, at most 2048 characters.

Plain `http://` stays allowed on any host: households pair across a LAN by
address or name (`homeassistant.local`), and envelope content is protected by
the pairing keys rather than the transport. The outbound pairing client
re-checks the URL right before each POST and does not follow redirects;
the envelope transport that later POSTs to the stored inbox URL follows at
most one same-host hop (see `docs/architecture.md`, Redirects).
A scanned code that fails the check is refused by `POST /api/pairing/accept`
with `422 INVALID_PEER_URL`; a peer-accept body that fails it gets `400`.

Connection-server (GFS) URLs apply the same rules plus a TLS requirement:
`https://`, or plain `http://` only on loopback / a private network. In the
other direction there is nothing to check: a household registers no address
with a connection server (`POST /gfs/register` carries none — the GFS holds
no household address and its relay fan-out is WebSocket-only).

When `home_lat` / `home_lon` are present, A records them on B's newly-created
`remote_instances` row immediately — the map pin is available as soon as the
pair is confirmed, without waiting for a separate `LOCAL_HOME_LOCATION_CHANGED`
broadcast.

### Home sharing is chosen before the handshake

Sharing a household's home location with a paired household is a per-pair
switch (`remote_instances.share_home`), **on by default** for a new pair
(owner decision 2026-10-19) — and every sender of the home honours it, the
handshake included. No pair row exists when a code is minted or scanned, so
the admin chooses on the pairing dialog's start step, before *Show my QR* or
*Scan*:

- The switch is pre-set from the household setting **Share our home with new
  connections** (`preferences.share_home_default`, Admin › Household ›
  Connections, on by default). Changing that setting never touches an
  existing pair.
- **A (code owner):** `POST /api/pairing/initiate {share_home}` — the code
  carries A's `home_lat` / `home_lon` only when it is on. The choice is kept
  on the pairing session (`pending_pairings.share_home`) and becomes the
  `share_home` of the row A creates when B's peer-accept arrives.
- **B (scanner):** `POST /api/pairing/accept {…code, share_home}` — the
  peer-accept carries B's home only when it is on, and B's row for A gets the
  same switch. A `share_home` key inside a code is the other household's data
  and never decides it: the SPA sets the field after the code's own ones.
- Neither the code nor the peer-accept says what was chosen: "off" reads
  exactly like "no home set".
- A pair made through an introducer ([auto-pair](#flow--auto-pair-via-relay))
  carries no home in its handshake; its row takes the household default.
- Server side, a missing choice fails closed in the coordinator; the routes
  fill it from the household default, and the SPA sends it explicitly (off
  when the default cannot be read).

After that, the switch is changed per connection under Manage
(`PATCH /api/pairing/connections/{id} {share_home}`), which revokes or
restores the peer's pin at once ([home-location.md](./home-location.md#revoking-access)).

## Reach — pairing through a GFS

A household with no reachable URL — or an admin who wants a fallback for
when its URL is down — issues a code with a **reach**
(`POST /api/pairing/initiate {reach, gfs_id?}`, see [`api.md`](../api.md)):

| `reach` | Code carries | When |
|---|---|---|
| `url` (default) | `inbox_url` — no GFS information anywhere | today's code; needs a federation base |
| `url_gfs` | `inbox_url` + the bootstrap GFS | needs a base and a relay-capable GFS connection |
| `gfs` | the bootstrap GFS only (`inbox_url = ""`) | needs a relay-capable GFS connection |

The bootstrap GFS is one of the code owner's own active connections whose
server proved `envelope_relay` on its signed `/gfs/info` (the requested
`gfs_id` when it qualifies, else the first). It is the only server ever
revealed, and only to whoever holds the code.

### Extra code fields (`url_gfs` / `gfs` only)

| Field | Notes |
|---|---|
| `reach` | `"url_gfs"` or `"gfs"`. An unknown value is refused (`INVALID_REACH`), never defaulted. |
| `gfs` | `{url, instance_id}` — the bootstrap server's base URL and the `gfs_instance_id` the owner pinned for it. |
| `keywrap_pk` / `keywrap_sig` / `keywrap_suite` | The owner's static key-wrap key (the one `/gfs/info` serves — never a fresh key), its identity binding signature, and the `"x25519"` suite tag. |
| `proto_version` | The owner's protocol version (see `PAIRING_PEER_ACCEPT` above). |

### Rules

- **Scanner adopts the code's reach.** It verifies the key-wrap binding
  (`verify_keywrap_binding`; fail closed — `KEYWRAP_INVALID`). When the
  code has no `inbox_url` (`gfs`) or the scanner has no URL of its own,
  it must itself be connected to the bootstrap server — matched by the
  pinned `gfs_instance_id`, falling back to the normalized base URL —
  or the scan is refused with `GFS_NOT_SHARED` **before any state is
  written or anything is sent**.
- **Delivery.** A body goes to the other side's inbox when it has one;
  otherwise — or when that POST did not reach the peer (network error,
  timeout, 5xx; never after a 4xx, which is the peer's own answer) and
  we hold a route to it through the bootstrap server — the *same signed body* is wrapped
  as `{kind: "pairing_peer_accept" | "pairing_peer_confirm", pairing:
  <signed body>}`, padded to a relay size bucket, sealed to the other
  side's key-wrap key and posted to the bootstrap server as the
  identity-free `{to_instance, sealed}`.
- **Receiving a relayed body.** `GfsRelayInbound` opens it, throttles it
  (own bucket, the bootstrap-body budget) and hands the inner body to
  the very handler the inbox uses — token, signature, expiry and
  single-use checks unchanged — with one more: the delivering connection
  (`RELAY_DELIVERED_VIA`) must be the one the pairing session was issued
  with (`pending_pairings.relay_via`); anything else is dropped. A frame
  from a server that is not one of our active connections never reaches
  a handler. Conversely, for a session on which we offered no address
  (`gfs` code / scanner without URL) a body on the inbox path is refused
  — nobody could know our inbox id.
- **Confirm checks** (inbox or relay): the session must not have expired,
  and the signer named in the confirm must be the household the token's
  session was made with (`pending_pairings.peer_identity_pk`).
- **Both sides opt into the relay.** Whoever writes the peer's row —
  the scanner on scan, the code owner on the accept — sets `gfs_relay`,
  stores the verified `remote_keywrap_pk` and **seeds one route**: its
  own connection to the bootstrap server — but only where the peer
  provably reads that server. The scanner always may (the code owner is
  on it by construction). The code owner seeds only when the accept
  arrived through the bootstrap server, or the scanner has no URL (a
  scanner without one refuses a code whose server it is not on). A
  scanner that answered at our inbox with its own URL may not be on that
  server at all; a route there would make every fallback a silent `202`
  and tell the server the scanner's id, so the code owner keeps the
  opt-in and the key and leaves the routes to discovery. This is not the poisoning case
  of [`gfs-relay.md`](./gfs-relay.md): the server was named in the
  out-of-band code and we are ourselves registered there — never seeded
  from where a relayed frame merely arrived. The row exists with the
  opt-in before any relayed message from the peer can arrive (the
  §24.11 relay opt-in gate would refuse it otherwise). `remote_inbox_url`
  stays `""` for a peer with no address; its first `URL_UPDATED` fills it.
- **After confirm** each side asks route discovery to probe the peer;
  the seeded route expires after 72 h like any route no ack refreshes.
- **A classic `url` pairing means no GFS**, also when it replaces an
  earlier GFS pairing with the same household: both sides switch the
  relay opt-in off and drop that peer's routes. Either admin can turn the
  fallback on later, per connection — the key-wrap keys then travel in
  `INSTANCE_CAPABILITIES_UPDATED` (v_54, see
  [`gfs-relay.md`](./gfs-relay.md#turning-the-fallback-on-for-an-existing-pair)).
- A `proto_version` above our own is recorded as our own (a newer peer
  is relied on for what we know); a non-integer one is ignored.

```mermaid
sequenceDiagram
    autonumber
    participant A as HFS A<br/>(code owner, no URL)
    participant G as GFS G<br/>(both connected)
    participant B as HFS B<br/>(scanner, no URL)

    A->>A: initiate {reach: gfs}<br/>session.relay_via = conn A·G
    Note over A,B: QR / code: token, identity_pk, dh_pk, inbox_url "",<br/>reach, gfs {url, instance_id}, keywrap_pk/sig/suite
    B->>B: verify key-wrap binding,<br/>match G among own connections (else GFS_NOT_SHARED)
    B->>B: row for A: manual, PENDING_RECEIVED, gfs_relay=1,<br/>keywrap pk, route (A, conn B·G)
    B->>G: POST /gfs/envelope {to_instance: A, sealed}<br/>(PAIRING_PEER_ACCEPT incl. B's keywrap)
    G->>A: WS frame {sealed}
    A->>A: open → handle_peer_accept (token, sig, expiry,<br/>single use, delivered via conn A·G ✓)
    A->>A: row for B: gfs_relay=1, keywrap pk,<br/>route (B, conn A·G); SAS to admin
    Note over A,B: admins compare SAS out-of-band
    A->>A: confirm → CONFIRMED
    A->>G: POST /gfs/envelope {to_instance: B, sealed}<br/>(PAIRING_PEER_CONFIRM)
    G->>B: WS frame {sealed}
    B->>B: handle_peer_confirm (delivered via conn B·G ✓) → CONFIRMED
    Note over A,B: each side: probe_peer → route discovery refines routes;<br/>§24.11 traffic rides the seeded route meanwhile
```

### Older households

No protocol bump: the new code fields and relay kinds reach only a peer
that just showed it has them. An older code owner never issues a reach
code; an older scanner of a `gfs` code fails closed on the empty
`inbox_url` (`validate_peer_url`, as any classic code without a URL); an
older scanner of a `url_gfs` code ignores the extra fields and pairs
URL-only — its accept carries no key-wrap key, so the code owner pairs
URL-only too (no opt-in, no route, no probe).

### Error codes

| Code | Where | Meaning |
|---|---|---|
| `INVALID_REACH` (422) | initiate, accept | Unknown `reach`. |
| `NOT_CONFIGURED` (422) | initiate | `url` / `url_gfs` without a federation base. |
| `GFS_NOT_CONNECTED` (422) | initiate | `url_gfs` / `gfs` without an active, relay-capable GFS connection. |
| `GFS_NOT_SHARED` (422) | accept | The code (or our missing URL) needs its bootstrap GFS, and we are not connected to it. Nothing was sent. |
| `KEYWRAP_INVALID` (422) | accept | The code's key-wrap key is missing, unlabelled or not bound to its identity. |

Implementation: `socialhome/federation/pairing_gfs_reach.py`,
`socialhome/federation/pairing_coordinator.py`,
`socialhome/federation/peer_pairing_client.py` (`build_relay_envelope`),
`socialhome/services/gfs_relay_inbound.py`. Tests:
`tests/protocol/test_gfs_pairing_reach.py`.

## Manual code fallback — `socialhome://` URL scheme

The QR path fails the moment a camera is missing or denied, the QR is
too small to focus on a phone screen, or the two households are
pairing remotely (over chat / SMS / email). To keep pairing possible
in those cases, the SPA exposes a **copy/paste pairing code** as an
equal-weight peer to the QR — not a hidden fallback.

The code is a single-line `socialhome://` URL that survives chat
copy/paste round-trips. Two shapes:

- **Instance pairing (households)** — `socialhome://pair#<base64url(JSON)>`.
  The fragment carries the exact same JSON object the QR encodes
  (`token`, `instance_id`, `identity_pk`, `dh_pk`, `inbox_url`,
  `expires_at`, plus the optional post-quantum `pq_*` fields).
  Encoding the payload in the **URL fragment** (`#…`) — rather than
  a query string — keeps it client-side: a stray paste into a
  browser address bar never sends the secret to a third party's
  server logs, because fragments are not transmitted on HTTP
  requests.

- **GFS pairing** — `socialhome://gfs-pair/{base_url}?token={token}`.
  Direct migration of the GFS landing's previous `sh://gfs-pair/…`
  scheme. The pairing token is single-use with a 10-minute TTL
  (§24.7.4) — short enough to make casual reuse a non-issue, long
  enough for a screenshot ↔ paste handoff in another room.

### Back-compat

The scanner-side paste field accepts both the new `socialhome://pair#…`
URL and **raw multi-field JSON** (what the older QR codes encoded
directly). A code in flight in someone's chat thread keeps working
across the 5-minute token TTL.

### Where it shows up

- **Inviter side** — the modal renders the QR and the
  `socialhome://pair#…` code in a peer card, side-by-side on desktop
  and stacked under an OR divider on mobile. A "Copy code" button
  next to the card writes the URL to the clipboard.
- **Scanner side** — a two-method picker (Scan QR / Paste code) at
  the top of the scan step replaces the previous camera-with-buried-
  fallback layout. Both methods are equal-weight cards. The paste
  textarea decodes whichever shape the user provides.
- **GFS landing page** — the server-rendered HTML (`GET /` on a GFS)
  renders the `socialhome://gfs-pair/…` URL next to the QR with a
  small inline-JS Copy code button. The QR encodes the same URL.

## Flow — auto-pair via relay

When two instances can't scan each other's QR but share a mutual peer
`C`, they can bootstrap trust via `C`. The relay sees only opaque
ciphertext; the two endpoints derive the session keys themselves.

```mermaid
sequenceDiagram
    autonumber
    participant A as HFS A
    participant B as HFS B<br/>(relay — vouches for both)
    participant C as HFS C<br/>(target)
    A->>B: PAIRING_INTRO_AUTO<br/>{target_id: C, a_dh_pk, a_inbox_url}
    B->>C: PAIRING_INTRO_AUTO<br/>{from_a_*, vouch_sig over A's identity}
    Note over C: admin one-clicks "approve"<br/>(no QR scan, vouched by B)<br/>row for A stored pending_sent — not confirmed
    C->>B: PAIRING_INTRO_AUTO_ACK_VIA<br/>{to_a_id, c_pk, c_dh_pk, ack_sig}
    B->>A: PAIRING_INTRO_AUTO_ACK<br/>(forwarded — both hops over established trust)
    Note over A: verify vouch + ack sigs;<br/>confirm only over its own still-pending row
    A->>C: first envelope (INSTANCE_CAPABILITIES_UPDATED, …)<br/>signed + encrypted under the new session key
    Note over C: verifies and decrypts → A completed the pairing<br/>→ C confirms its row before dispatch
    Note over A,C: A↔C CONFIRMED on both sides;<br/>federation envelopes flow normally.
```

C's approval is **not** a pairing yet: A may have cancelled its request
meanwhile, and a one-sided confirmed row would be a pairing A never
agreed to. C stores A's row `pending_sent` with the derived keys; the
first envelope from A that passes the §24.11 signature check **and**
decrypts under that session key (pipeline step 7b,
`make_confirm_relay_approval`) proves A holds the DH secret B vouched for
and confirmed on its side, so C confirms its row then — before the event
is dispatched. A sends one on every new pairing anyway (its on-pair
`INSTANCE_CAPABILITIES_UPDATED`), so there is no wire change. This applies
only to a keyed `pending_sent` row (an approval); a pairing-code half-pair
(`pending_received`) is never confirmed by anything the peer sends. A
cancelled request never sends that envelope, so C's approval stays pending
until C's admin cancels it.

A request is answerable for 24 h (`AUTO_PAIR_REQUEST_TTL_SECONDS`): C's
approval inbox forgets it, C refuses to approve it past A's signed `ts`
(`410 REQUEST_EXPIRED`), and A forgets its own outstanding request. A
stamp dated past the federation clock-skew window (±300 s,
`TIMESTAMP_SKEW_SECONDS`) is no real clock's: B does not vouch for it and C
treats it as expired.

Every id on this flow is bound to its key (§4.1.2): C queues an
introduction only when `from_a_id` is a household id **and** derives from
`from_a_pk` — otherwise a vouching peer could seat its own key under
another household's id — and A accepts an ack only when `c_id` derives
from `c_pk`. (Since then every keyed half-pair's id is its key's, which is
what lets a cancel find the sessions naming that key without touching
another household's.) C
refuses to approve for a household it is already paired with (`409
PAIRING_CONFIRMED`). A's `target_instance_id` must be a derived household
id (32 lowercase base32 characters, `is_instance_id`).

The ack rides through `B` rather than directly C → A because A
holds only a `PENDING_SENT` row for C (no identity key yet) — a
direct C → A envelope would fail the §24.11 inbound signature
check. Both legs of the ack are over established trust (A↔B and
B↔C are confirmed pairs, set up via QR before the auto-pair flow
started).

## Pairing with a household you share a space with

Two households that share a space reached through a GFS hold a **space
seat** for each other: a confirmed `space_session` row whose keys carry the
space's events (a sealed-redeem seat between a link-joined household and
the host, or the lazy directory seat two members make from each other's
[member card](./gfs-relay.md#one-mailbox-per-household-reachable-by-every-member-v_89)).

**A seat is not a pairing.** Sharing a space never pairs anybody — the
people have not chosen each other, and households met through a GFS stay
shielded from each other until they do. Only a handshake the people
approve (a pairing code, or an introduction through a household both know)
upgrades a seat, and both handshakes follow one rule
([`PendingPairings`](../../socialhome/federation/pending_pairing.py)):

- **Over a seat, the pending half waits beside it.** The `pending_*` half
  a handshake normally stores in the `remote_instances` row (its keys, the
  peer's inbox URL, our inbox id for it, the per-pair choices) is kept in
  memory instead, and the seat row is not touched. The space keeps flowing
  under the seat's keys the whole time. Whether the row is a seat is
  decided inside the write (`save_pending_instance`).
- **A seat and a pending pairing never overwrite each other**, whichever
  comes first: a seat made while a handshake's row is pending takes the
  row and the handshake goes on beside it; a lazy seat is never made over
  an unpair tombstone (it would cancel the queued `UNPAIR`).
- **A seat is replaced only on proof that the other household confirmed**,
  in one transaction (`upgrade_seat_instance`): keys, inbox URL, a fresh
  inbox id, `share_home` / `gfs_relay` as chosen in this handshake.
  Replacing it cuts the seat's keys, so a household that replaced its seat
  alone would have lost the space between the two. The proof is:

  | Handshake | Side | Replaces its seat on |
  |---|---|---|
  | Trust relay | requester | the approver's signed ack |
  | Trust relay | approver | the requester's first envelope under the approved keys |
  | Pairing code | scanner | the code owner's signed peer-confirm |
  | Pairing code | code owner (its admin entered the code) | the scanner's first envelope under the code's keys |

  The last row is the difference to a pairing without a seat, where the
  code owner's row confirms at once: here its half turns into an
  *approval* that waits (`PEER_HELLO_WAIT_SECONDS`, 24 h), the wizard says
  "waiting for them to confirm", and the Connections list shows it as
  pending. A scanner that answers the peer-confirm with a refusal is no
  longer waiting: the half is dropped, the seat is untouched, the admin is
  told to start again.
- **A cancel or an expiry forgets the half.** The seat is as it was.
- **A seat is never "already paired"**, never vouches for an
  introduction, and is nobody an introducer vouches to.

```mermaid
sequenceDiagram
    autonumber
    participant A as HFS A<br/>(seat for C)
    participant B as HFS B<br/>(paired with both)
    participant C as HFS C<br/>(seat for A)
    Note over A,C: A and C share a space: SPACE_* flow under the seat keys<br/>(GFS mailbox) — before, during and until the pair confirms
    A->>B: PAIRING_INTRO_AUTO {target_id: C, …}
    Note over A: request kept BESIDE the seat (pending_sent, no key)
    B->>C: PAIRING_INTRO_AUTO {from_a_*, vouch_sig}
    Note over C: admin approves → approval kept BESIDE the seat<br/>(pending_sent, new keys, its own inbox id)
    C->>B: PAIRING_INTRO_AUTO_ACK_VIA
    B->>A: PAIRING_INTRO_AUTO_ACK
    Note over A: sigs verify → the confirmed pair REPLACES the seat
    A->>C: first envelope, under the NEW keys
    Note over C: verifies + decrypts under the approved keys<br/>→ the confirmed pair REPLACES the seat → dispatch
    Note over A,C: paired: SPACE_* and everything else go direct
```

```mermaid
sequenceDiagram
    autonumber
    participant A as HFS A — shows the code<br/>(seat for C)
    participant C as HFS C — scans<br/>(seat for A)
    C->>A: PAIRING_PEER_ACCEPT (inbox, or sealed through the code's GFS)
    Note over A,C: both halves kept BESIDE the seats — SPACE_* keep flowing under the seat keys
    Note over A: admin enters the code → the half waits as an approval<br/>the seat STAYS
    A->>C: PAIRING_PEER_CONFIRM (signed)
    Note over C: the confirmed pair REPLACES the seat
    C->>A: first envelope under the code's keys<br/>(inbox, DataChannel or GFS relay)
    Note over A: verifies + decrypts under the code's keys<br/>→ the confirmed pair REPLACES the seat → dispatch
```

The wire is unchanged — no new event, no new field. What a household
without a seat for the other (or an older one, see below) sees and stores
is what it always was.

**Bounds.** A pairing code's half lives for `PAIRING_TTL_SECONDS` (5 min),
a trust-relay request for `AUTO_PAIR_REQUEST_TTL_SECONDS` (24 h), a code
whose admin entered it for `PEER_HELLO_WAIT_SECONDS` (24 h); a trust-relay
approval has no expiry, as its row never had — it ends with the
requester's first envelope or our admin's cancel. At most 64 halves are
kept. They are in memory only, and no key of an unconfirmed handshake is
written to disk. The connections list shows a staged half as the pending
pairing it is (`shares_space: true`); the seat itself is never listed
there — a household we only share a space with is no connection, and the
space's member list names it.

**Each handshake confirms its own half.** A half is replaced when another
handshake with the same household starts, so every confirmation checks the
half first: a pairing code (the admin's entry, the signed peer-confirm)
confirms only a `code` half whose inbox is the one that code's session
minted; an ack only our `request`; a first envelope only an `approval` —
and a trust-relay approval always gets a fresh inbox id. A
code can therefore never confirm keys and an address an introducer vouched
for, nor another code's. A half without the peer's identity key or session
keys is never confirmed. Saving, confirming and cancelling a half kept
beside a seat are serialised per household, so a confirm and a cancel of
the same half have exactly one winner, as the row path's single
transaction guarantees. (Two households that each request the other
through a friend, and each approve before either ack arrives, both hold an
approval and both ignore the ack for their own request: either cancels and
pairs again.)

**What the inbound pipeline accepts.** Only an **approval** is ever read
under a staged half's keys (`make_check_staged_half`): a trust-relay
approval, or a pairing code our own admin entered. A pairing code nobody
verified, and our own keyless request, open nothing.

- On the HTTPS inbox the approval is resolved by its own inbox id
  (`FederationService._lookup_inbox`).
- On the transports that know the sender only by its id (GFS relay,
  mailbox, DataChannel — the only ones a GFS-reach pairing has) the lookup
  finds the seat row and carries the approval beside it. The envelope is
  the seat's unless it turns out to be the pairing's: an event a seat may
  not send, or a payload that opens only under the approval's keys. Over
  the relay the approval must itself be a relay pairing (its code had a
  GFS reach), the rule a paired peer's row is held to.
- **A cancel never confirms.** `PAIRING_ABORT` and `UNPAIR` are what a
  household sends to end a handshake; read under an approval's keys they
  prove the opposite of "it confirmed". A staged approval is cancelled by
  them (exactly the half those keys belong to) and nothing is dispatched;
  a row approval is left unconfirmed to the event's handler.
- **Only listed events confirm (fail closed).** Every
  `FederationEventType` is classified in
  [`domain/pairing_events.py`](../../socialhome/domain/pairing_events.py):
  it *confirms* (ordinary traffic a household seals under a pairing's keys
  only once its own side is confirmed — the post-pair capabilities and
  `USERS_SYNC`, space and DM events…), it *ends* a pairing (above), or it
  is a *handshake* message (`PAIRING_*`), which proves nothing. A type
  nobody classified confirms nothing, and a test fails until it is
  classified. An envelope that does not confirm a staged approval is
  refused.
- The first such envelope confirms the pair before dispatch — the half it
  was read under, not another handshake's that took its place meanwhile;
  the others the peer sent at the same time go on once it is confirmed.
  A hybrid-suite signature is checked against the approval's keys (a seat
  row holds no post-quantum key). If the pair
  is NOT confirmed by then (the approval was withdrawn in that very
  moment), the envelope is refused with the answer an unknown inbox gets
  (fail closed).

The seat's own traffic keeps using the seat row.

**Cancelling over a seat.** The cancel of a pairing code is sent on both
routes: as the seat's own traffic — a `PAIRING_ABORT {token}` under the
seat's keys, on whatever route reaches the seat (mailbox, relay, host
hop), queued in the outbox like any envelope — and once to the code's own
inbox under the code's keys, when the peer gave one (for a household on
an older release, whose half is its row and which no longer reads the
seat). A seat may send exactly that one pairing event,
and only while a pairing code's half is kept beside it
(`make_check_peer_class`); the receiver cancels only the half of the code
the abort names. So the other household hears it however the two reach
each other — also with no inbox address at all — and cannot enter the code
afterwards. Withdrawing a trust-relay approval sends `UNPAIR` under the
approval's keys, as without a seat.

**The moment of the switch, and its limits.** Each side switches from the
seat's keys to the pair's when IT confirms; the two confirmations are one
message apart.

- A space envelope sealed under the seat's keys that reaches the side
  which already switched is refused there and not re-sent. Because each
  side switches only on proof that the other is in, that is the instant
  between two messages.
- The side that confirms first is the one that received a signed message
  (the ack, the peer-confirm). If the OTHER side loses its half before
  the first envelope arrives — it restarted (the half is in memory), or
  its 24 h ran out — one household holds the pairing and the other still
  the seat, and nothing flows between the two. The household holding the
  pairing sees a connection that never connects and removes it: its
  `UNPAIR` is answered `unknown_inbox`, which settles after a few attempts
  (`PAIR_WINDOW_404_ATTEMPTS`), and it is seated again from the card
  (below). Then the people can pair again.

**Reached through a GFS stays true.** A household that joined by link is
flagged "GFS-reached" by its host and keeps one mailbox at that GFS; every
other member reaches it there. That does not change when the household and
its host pair: the redeem that MADE the seat records its GFS and each
side's role once, on the card's row of that redeem's space
(`space_instances.mailbox`: `gfs`, `gfs_role`) — never guessed from who
hosts a space, never rewritten by a later space or an ownership transfer,
dropped with the card — and `_reached_by_gfs` / `_space_gfs` read it when
the row is a pairing.

**After an unpair** the seat is back: the purge of the pair's row is
followed by the member directory seating the household again from its
member card (`SpaceMemberDirectory.reseat`, wired as
`PeerUnpairService.attach_after_purge`), when we hold a card of it that
our own roster still lets us use, in a space our people are in — the
directory seat of two members, or, for a link-joined household and its
host, the sealed-redeem seat through the GFS of that redeem with each
side's role in it. Both households derive the same static-static keys as
before. Limits:

- without a member card (a household below v_89) there is nothing to
  re-seat from;
- a sealed-redeem seat made before this release has no such record: if
  its two households pair, the joiner is no longer flagged GFS-reached,
  and after an unpair they get a directory seat. Joining by the link
  again restores it;
- a sealed redeem (a link join) over an unpair tombstone replaces the
  tombstone and with it the queued `UNPAIR`: this side holds a seat, the
  other still the pairing until its own traffic is refused for good
  (`PAIR_WINDOW_404_ATTEMPTS`) or its people remove the connection;
- an unpair tombstone (the peer was offline) is re-seated only once it is
  purged.

**Mixed versions (v_80 and earlier releases).** An older household knows
none of this and needs none of it on the wire. Paired with one that does:

- a **cancel** from an older scanner before our admin entered the code is
  sent under the code's keys to the code's inbox and refused there (404):
  our half ends with the code (5 min). Our own cancel reaches an older
  household on the code's inbox (above);
- as the **approver** of a trust-relay request from a household it holds a
  seat for, it answers nothing ("already paired") — the request expires;
- as the **requester**, it refuses to ask ("already paired");
- with a **pairing code**, it overwrites its own seat with the pending
  row, as before: the space between the two pauses until the people
  finish. If the older household SHOWS the code, it confirms its row when
  its admin enters it, and its peer-confirm completes our side. If it
  SCANS, it confirms on our peer-confirm and then announces its
  capabilities under the code's keys — the first envelope our side waits
  for. The pairing completes either way.

## Roster catch-up on pair-confirm — `USERS_SYNC`

Pairing carries the *instance's* metadata but no per-user roster.
Without a roster push, the peer's local ``remote_users`` mirror sits
empty until each member of the freshly-paired household happens to
edit their profile — at which point the existing
``USER_UPDATED`` outbound fans the change. In practice this means
the household sees only the admin (or whoever first touched their
profile) on the Friends dashboard / DM picker.

`UsersSyncOutbound` closes the gap. On `PairingConfirmed` it sends
a single `USERS_SYNC` envelope to the new peer:

```
{"users": [
  {"user_id", "username", "display_name", "bio", "picture_hash", "handle",
   "status": {"emoji", "text", "expires_at"} | null,
   "picture_webp_base64": <optional bytes>,
   <identity binding / identity_anchor fields, capability-gated>},
  ...
]}
```

The receiver-side handler (`FederationInboundService._on_users_sync`)
iterates the list and upserts each row through the same
``_upsert_remote_user`` path ``USER_UPDATED`` uses. The per-pair
user-visibility filter applies on the sender — admins who have hidden
a user from a peer keep that user out of the snapshot.

`status` is the user's current status — the shape
`USER_STATUS_UPDATED` ships on a change — so a friend's status shows
on the new peer right after pairing instead of only after their next
status change. It is `null` when the user has none or it is past its
`expires_at`. The receiver lands it only for an entry it accepted
(the user is homed on the sender), with the same caps as
`USER_STATUS_UPDATED`: an object is cached on
`remote_users.status_json` (one already past its deadline is stored as
a clear), `null` clears it, and a status that breaks the caps is
refused with a WARNING while the rest of the entry still lands. An
entry without the key — an older sender — leaves the cached status as
is. Like every field of the entry it rides the pairwise-encrypted
payload. No capability bump: an older receiver ignores the unknown
key, and a newer receiver treats its absence as "unchanged".

An entry (or a `USER_UPDATED`) with an explicit `picture_hash: null`
and no bytes means "no picture": the receiver clears the hash and drops
any picture bytes it cached for that user. A protected account goes to a
household where someone its guardian blocked is homed with its name only
(`bio`, `picture_hash` and `status` `null`, no bytes) — see
[presence.md](./presence.md) (§CP.F2).

When every local user is hidden from the peer (or there are no
local users at all), the envelope is suppressed entirely — no
empty-roster sync.

### Keeping the roster current

The snapshot above is not the only time a household's members travel.
A paired household sees the current members — new, changed and removed —
on every path, each sent only to the paired (social) households the
member is visible to (never a household met through an invite link,
never a GFS), through the same builders, so the per-pair hide list and
the §CP.F2 guardian-block rule always apply:

| Change on the sending household | Sent | By |
|---|---|---|
| Member created (`UserProvisioned`, e.g. a child account) | `USER_UPDATED` | `ProfileFederationOutbound` |
| Profile edit, rename, reactivation (`UserProfileUpdated`) | `USER_UPDATED` | `ProfileFederationOutbound` |
| Member removed (`UserDeprovisioned`) | `USER_REMOVED` | `ProfileFederationOutbound` |
| Hidden / shown again for one pair | `USER_REMOVED` / `USER_UPDATED` | `PATCH …/visible-users` |
| Protected, guardian block added / lifted | name only / full profile | §CP.F2 hooks ([presence.md](./presence.md)) |
| The paired household connects fresh | `USERS_SYNC` (if changed) | `UsersSyncOutbound` |

**On a fresh connect.** A household sends `INSTANCE_CAPABILITIES_UPDATED`
to every paired household on each startup; the receiver raises
`PeerCapabilitiesAdvertised` (the "that household is back" edge the GFS
fallback and the private-space catch-up use too) and `UsersSyncOutbound`
answers a paired household with the snapshot. That is the moment it may
have missed something: a member added while it was offline, a
`USER_REMOVED` that aged out of the outbox. It is once per startup of
that household, not per message or per transport flap — a DataChannel
that drops and reopens, or a send that fails and then succeeds, does not
raise it. A household that restarts over and over still gets the
snapshot once: we keep, per household and in memory, a digest of the
last snapshot it accepted from us (the entries without the per-send
signature fields and picture bytes — `picture_hash` covers those) and
skip a reconnect whose snapshot is the same. A snapshot the household
did not take (left in the outbox, refused, or only accepted by a GFS
relay, whose queue may expire) goes again on the next connect; after our
own restart the first reconnect sends once; an unpair forgets it. The
snapshot is queued latest-only (`outbox_key` `users_sync`), so at most
one, the newest, waits for a household that is away. A snapshot whose
hide list cannot be read is not sent (fail closed — it would carry hidden
members back).

**The receiver reconciles.** The snapshot carries `complete: true` and
`as_of` (when it was taken, the sender's clock): it names every member
the receiver may see. A receiver that holds a member of the sender that
a complete snapshot leaves out takes it as `USER_REMOVED` (deprovisioned,
content purged) — removed, or hidden from this household, both mean
exactly that — unless that row was written from an envelope the sender
sent after `as_of`: `remote_users.synced_at` keeps the envelope timestamp
of the `USER_UPDATED` / `USERS_SYNC` that wrote it (the sender's clock,
the same clock as `as_of`), so a snapshot that waited in a queue never
undoes a newer `USER_UPDATED` (a member created, reactivated or shown
again meanwhile). Only rows homed on the sender are touched, a member who
moved out (a move redirect on the row) is left alone, and a snapshot
without both fields (an older sender) removes nobody. No capability bump:
an older receiver ignores the fields, and every receiver already takes
`USERS_SYNC` from a paired household.

A removed member's DMs, moments and highlights are purged at the paired
household at once (the `USER_REMOVED` cascade, as for hiding), even
though the removal is a soft delete here with a 30-day grace period:
reactivating the person brings their profile back there, not that
content.

```mermaid
sequenceDiagram
    participant A as Household A (sender)
    participant B as Household B (paired)
    Note over A,B: B is offline
    A->>A: parent creates child account (UserProvisioned)
    A--xB: USER_UPDATED (undelivered / ages out)
    A->>A: member removed (UserDeprovisioned)
    A--xB: USER_REMOVED (undelivered / ages out)
    Note over B: B starts again
    B->>A: INSTANCE_CAPABILITIES_UPDATED
    A->>A: PeerCapabilitiesAdvertised, paired? snapshot changed?
    A->>B: USERS_SYNC {users, complete: true, as_of}
    B->>B: upsert named members, remove the ones not named<br/>(unless written after as_of)
    B->>A: INSTANCE_CAPABILITIES_UPDATED (B restarts again)
    A->>A: same snapshot already accepted — nothing sent
```

**Cost.** Per change: one `USER_UPDATED` (~1 KB, plus the ≤ 24 KB
picture only when the picture itself changed) or `USER_REMOVED` (~100 B)
per paired household the member is visible to. Per fresh connect of a
paired household: nothing when it already has this snapshot; otherwise
one `USERS_SYNC` of every member visible to it — ~1 KB per member plus up
to ~32 KB (base64) per member with a picture. Worst realistic case: 8
members, all with pictures (~270 KB), and 10 paired households that each
restart once after our own restart: ~2.7 MB, once; a household that
restarts every few seconds costs one snapshot, not one per restart.

## Per-pair user visibility

The admin Connection-Detail modal toggles which **local** users
surface to a paired peer. Default-visible for adults: a household
member shows up unless an admin has explicitly hidden them via
`PATCH /api/pairing/connections/{instance_id}/visible-users`. A
**protected account is hidden by default** (owner decision 2026-12-02):
it surfaces to a household only once an admin allows it there (an
explicit `visible=1` row) — on a household paired after the 2026-12-03
update; **existing pairs keep what they see** (owner 2026-12-03, below).
State lives in `peer_user_visibility`; the
one reader is `SqlitePeerUserVisibilityRepo` (`hidden_user_ids_for_peer`,
which joins `users.child_protection_enabled`), and every sender-side gate
reads it through the `VisibilityMixin` on each outbound service, as do
the roster snapshot (`USERS_SYNC`), the admin's toggle and the DM rule
(`SqliteCpRepo.get_remote_instance_status`, its SQL twin).

**Semantic: hide = remove.** A hide flips three things in one
admin click (every hide sends `USER_REMOVED` again — it is idempotent, so
re-sending a hide retries it, and an explicit hide of a protected account
hidden by default tells the household too):

1. The peer is told to forget the user — `USER_REMOVED` fires and
   the peer's inbound handler marks the row
   `remote_users.deprovisioned_at`, dropping the user from
   `/api/friends`, the DM picker, member lists, and autocomplete.
2. The peer **cascade-purges** every moment, highlight, and DM
   conversation that user is involved in — hard delete on the
   peer's side so no orphan content from the hidden user lingers.
3. Future user-scoped envelopes from that user are dropped two
   different ways (sender + receiver, defence-in-depth — see
   below).

**Protected accounts (§CP.F3).** The switch is also the household's
consent for a protected account: the DM rule lets it message a confirmed
pair only while it is visible there (owner rule 2026-12-02). Hiding a
protected account steps it out of every group, game table and live call
still seating that household (a step-out that fails answers `422`;
re-sending the hide retries it), through the same hook an unpair runs
(`ProtectionGateMixin.on_households_refused`). Hidden is her default: a
newly paired household, or one re-paired after an unpair (which deletes
the pair's rows), gets neither her profile nor her messages until an
admin allows her there; allowing writes the explicit row and sends her
profile (`USER_UPDATED`). **Existing pairs keep what they see** (owner
2026-12-03): migration 0167 writes the explicit allow (`visible=1`) for
every protected account on every pair confirmed at the update (a space
seat is no pair and gets none) where no row decided — no row meant visible before — so nothing is hidden or
stepped out at the first start. Turning protection on later does the
same for that account on every pair confirmed at that moment (insert
only: a hide or an allow an admin set stays as it was), so only a
household paired after she was protected starts without her. Re-saving
an account that is already protected changes no row.
Turning protection off sends those households her profile again. Existing
pairs need no migration: where no row exists the new default applies, the
next roster snapshot (`complete: true`) drops her on the receiver, and
every start re-runs the (idempotent) step-out for each protected account
(`ChildProtectionService.reconcile_on_startup`) — in the background after
the port opens, as the last of the startup steps (`StartupAnnouncer`), since
leaving a group or a call is a live send per household.

**Shared spaces are their own consent.** The per-pair switch governs what
goes to a household as such — her profile, presence, DMs, calls, moments,
highlights, personal-calendar and space invites. A space roster and the
posts in a space she shares with that household are not governed by it:
joining a space is its own decision (with its own child-protection rules,
§CP.R), and its members see her there as any member.

Un-hide fires `USER_UPDATED`, which un-sets `deprovisioned_at` on
the peer's `remote_users` row. The user re-appears, but the
purged content does **not** come back — un-hiding is a fresh
start, not a rewind.

**Sender-side gates** (efficient + privacy-respecting). Every
direct-fan-out user-scoped event is gated through the
`peer_user_visibility` lookup before the envelope is built. The
plaintext never hits the wire and never gets decrypted on the
blocked peer's process:

- `USER_UPDATED`, `USERS_SYNC` (profile catch-up)
- `USER_ONLINE`, `USER_IDLE`, `USER_OFFLINE` (session presence)
- `DM_MESSAGE`, `DM_MESSAGE_REACTION`, `DM_MEDIA_BLOB`, `DM_USER_TYPING`
- `DM_RELAY` (at the originating node only — forwarding hops
  handle opaque ciphertext and cannot gate)
- `DM_HISTORY_CHUNK` (filtered at the conversation level:
  cross-household DMs are 1:1, so a hidden local participant
  suppresses the entire conversation's catch-up; the
  `DM_HISTORY_COMPLETE` envelope still fires so the requester's
  state machine terminates cleanly)
- `HIGHLIGHT_CREATED`, `HIGHLIGHT_FRAME_APPENDED`,
  `HIGHLIGHT_FRAME_VIEWED`, `HIGHLIGHT_FRAME_REACTED`,
  `HIGHLIGHT_FRAME_REACTION_REMOVED`
- `MOMENT_CREATED`, `MOMENT_REACTED`,
  `MOMENT_REACTION_REMOVED`, `MOMENT_REACTIONS_COUNTED` (v_69 — the
  author's totals, sent and relayed under the same per-pair gate as the
  moment)

Deletes are **not** gated: `DM_MESSAGE_DELETED`, `HIGHLIGHT_DELETED`,
`HIGHLIGHT_FRAME_DELETED` and `MOMENT_DELETED` carry ids only and follow
the row wherever it may have gone — content sent before a hide (or before
the account was protected and so hidden by default) must not linger
there or in a moment's hop-2/3 copies. A guardian block (§CP.F2) holds
back no delete either.

`MOMENT_REACTION_ROUTED` (v_67) is not on the list: it is only ever sent
toward an origin household this one is **not** paired with (so there is no
per-pair hide list to apply), sealed end to end to that origin, and the
relays it passes see neither who reacted nor with what. Reacting is the
person's own act toward that author. When the origin **is** a confirmed
peer — even if the author has no roster row here yet, e.g. a moment first
seen at hop 2 through another neighbour — the reaction takes the direct
`MOMENT_REACTED` path and the hide list above applies: a person hidden from
that household reaches it by neither path
(`tests/protocol/test_moment_reaction_routed.py`,
`test_reactor_hidden_from_a_paired_origin_sends_nothing`).

**Receiver-side backstop**. `MomentFederationOutbound` runs a 3-hop
relay (`relay_inbound`) — a household that's *not* the originator
re-broadcasts moments to its own peers, so a moment from a hidden
user can leak back to the blocked peer via that relay. The mid-path
relayer has no visibility into the originator's per-pair hide
policy, so the sender-side gate can't help. §24.11 step 11
(`make_check_deprovisioned_author`) closes the hole: every inbound
user-scoped envelope is checked against the receiver's
`remote_users.deprovisioned_at`, and dropped silently if the
author has been purged. The step runs after `persist_replay` so
the relayer's outbox sees a 200 OK and stops redelivering.

The deprovisioned-author filter covers the same event-type list as
the sender gates, keyed off the per-event-type author field
(`sender_user_id` / `reactor_user_id` / `viewer_user_id` /
`author_user_id` / `user_id`).

Space-scoped events (`SPACE_POST_CREATED`, `SPACE_COMMENT_*`,
`SPACE_STICKY_*`, `SPACE_CALENDAR_*`, etc.) are **not** gated by
this toggle — spaces own their own audience model.

Wire compat: zero. No new event types, no payload-field additions,
no `proto_version` bump. The sender simply doesn't emit some
envelopes, and the receiver drops some that arrive via relay.

## Key derivation

Each side holds an **Ed25519 identity key** (long-lived) and generates
a fresh **X25519 DH keypair** per pairing. The shared secret feeds
HKDF-SHA256 to produce two directional AES-256-GCM keys:

- `key_self_to_remote` — encrypts outbound envelopes.
- `key_remote_to_self` — decrypts inbound envelopes.

Both are stored alongside the peer in `remote_instances` with a
`PairingStatus.CONFIRMED` row. See `docs/crypto.md` for the full key
schedule.

## Local alias — household-only rename of a paired peer

The peer's `display_name` is whatever it sent on the federation
handshake. When it's empty or cryptic (e.g. the truncated
`instance_id`, "z7k63zfi") the admin is stuck with that name in
every UI surface — Friends dashboard, Connections list, DM picker.

The `remote_instances.local_alias` column (added in migration
`0005`) lets the admin pick a name they want to see for the
connection without renaming the peer remotely. The choice is
**never federated** — purely local UX state. Storage rules:

- `NULL` (default) → SPA falls back to `display_name`.
- Set via `PATCH /api/pairing/connections/{instance_id}/alias`
  with `{"alias": "Brother's house"}` (admin-only, 80-char cap).
- Cleared by posting `{"alias": null}` or a whitespace-only string.

The HTTP read shapes (`GET /api/pairing/connections`,
`GET /api/friends`) return `display_name` already resolved to the
effective value — the SPA renders one field and gets the alias
preference for free. The raw federated name stays available as
`federated_display_name` so the manage modal can show "They
advertise themselves as <federated_name>" alongside the editable
alias input.

A subsequent `save_instance` (e.g. URL rotation) preserves the
alias because the upsert doesn't touch the `local_alias` column.

## Pairing wizard — "Configure sharing" step

After the SAS verification succeeds and the pair is confirmed, the pairing
wizard advances to a **Configure sharing** step instead of closing
immediately. The step shows the `<ShareHomeToggle/>` component for the
just-paired peer, showing the choice made on the start step
([above](#home-sharing-is-chosen-before-the-handshake)). Operators can
flip it before hitting the final **Done** button; the change is applied via
`PATCH /api/pairing/connections/{instance_id}` with `{"share_home": false}`
and fires the one-shot null-coord revoke envelope described in
[home-location.md](./home-location.md#revoking-access). Leaving the toggle
as it is requires no extra API call.

This step only appears for household pairings (the QR and copy-code flows);
GFS pairings do not expose the toggle.

## Federation inbox base — per-adapter shape

The pairing coordinator works with a "federation inbox base" URL —
the string a peer would POST to with a per-peer suffix appended.
What that string actually is depends on the platform adapter:

- **Standalone** — adapter owns the route. Returns
  `{external_url}/federation/inbox`; the addon listens on
  `/federation/inbox/{inbox_id}` directly.
- **HA / HAOS** — addon sits behind HA Core. The HA integration
  pushes the bare external URL (Nabu Casa Remote UI or admin-set
  `external_url`) via `PUT /api/ha/integration/federation-base`
  and registers an HA Core HTTP view at
  `/api/socialhome/inbox/{inbox_id}` that forwards into the addon's
  own `/federation/inbox/{inbox_id}`. The adapter splices that
  path onto the pushed value, so callers see
  `{external_url}/api/socialhome/inbox`. The append is idempotent —
  a future integration that ever pushes the full path won't cause
  a double-append.

Every adapter returns `None` until the URL is configured; the
pairing route surfaces that as a 422 `NOT_CONFIGURED` so the admin
knows to wire it up before issuing a QR. This applies to
household↔household pairing only — connecting to a GFS
(`/api/gfs/connections*`) never consults the federation base, so a
Home Assistant App can join the GFS before it has a public URL.

## URL rotation — `URL_UPDATED`

When this instance's externally-reachable inbox URL changes — admin
rotates `external_url` in standalone mode, Nabu Casa Remote UI flips
on/off in HA mode, or a reverse-proxy gets reconfigured — every
confirmed peer is told so their `remote_inbox_url` tracks the move.
Without this, the next envelope delivery silently fails with a
"No instance found" rejection at the stale URL.

```mermaid
sequenceDiagram
    autonumber
    participant A as HFS A<br/>(URL changed)
    participant B as HFS B<br/>(peer)
    A->>A: detect base URL change<br/>(adapter.get_federation_base)
    loop for each confirmed peer
        A->>B: URL_UPDATED<br/>(inbox_url = new_base/peer.local_inbox_id)
        B->>B: update remote_instances.remote_inbox_url<br/>for A
    end
```

Payload: `{"inbox_url": "<full per-peer URL>"}`. The URL is
per-peer: sender appends the recipient's `local_inbox_id` to the new
base, so each `URL_UPDATED` envelope delivers to exactly one peer
with that peer's own secret path.

Who is told: every confirmed **paired** (`manual`) peer — including one
with no address of its own (paired [through a GFS](#reach--pairing-through-a-gfs);
the envelope rides the relay) — and never a household met through an
invite link (`space_session`: the GFS shields both addresses). The
published base is the adapter's **effective** one
(`adapter.get_federation_base()`): under HA that is the pushed URL plus
the HA-hosted forwarder path `/api/socialhome/inbox`, and an admin
override wins over a pushed value — `PUT /api/ha/integration/federation-base`
publishes only when that effective base changed.

Validation at the receiver: the envelope is already signature-verified
by the §24.11 inbound pipeline. The handler additionally rejects
empty URLs and anything that fails the
[household inbox URL rules](#household-inbox-urls). A peer whose stored
URL is `""` (paired through a GFS) takes its first URL this way.

## TTL + cleanup

`PAIRING_TTL_SECONDS = 300` — five minutes from the QR being issued
(or scanned) to the SAS being entered on both sides. Past that, every
handler in the coordinator rejects the in-progress message with
`Pairing session has expired`.

`PairingSessionPruneScheduler` (in
[`socialhome/infrastructure/`](../../socialhome/infrastructure/pairing_session_prune_scheduler.py))
runs once a minute and calls
[`federation_repo.cleanup_expired_pairings`](../../socialhome/repositories/federation_repo.py).
That call deletes the expired `pending_pairings` row AND any
PENDING_SENT / PENDING_RECEIVED `remote_instances` row whose
`local_inbox_id` matched it (with everything queued or learned for that
row, as in [Cleanup](#cleanup), in one transaction) — so the SPA's pending handshake list
self-empties within ~1 minute of expiry. CONFIRMED rows are protected
by an explicit status filter (the real `confirm()` path deletes the
session before flipping the instance, so the scenario is defensive
rather than actual).

## Cancelling a pending pairing

A pairing that was never confirmed is not unpaired — there is nothing to
tear down on the other side but a handshake in flight, and a tombstone that
retries an `UNPAIR` for 30 days would be wrong for a household that may not
even know us. Our admin cancels it instead
(`DELETE /api/pairing/pending/{instance_id}`, the "Cancel pairing" action on
a pending card; `DELETE /api/pairing/connections/{instance_id}` on a pending
row takes the same path). Implemented by
[`PairingCancelService`](../../socialhome/services/pairing_cancel_service.py).

A pending pairing with a household we share a space with has no row of its
own ([above](#pairing-with-a-household-you-share-a-space-with)): its
cancel drops the sessions, then forgets the half, then tells the peer with
the half's keys — and never touches the seat: the space keeps working, and
a second cancel is a `404` like any other. For a pairing code the peer
is told over the seat (a queued `PAIRING_ABORT {token}`, on whatever
route reaches the seat), so it hears it with or without an inbox address
and drops the half of that code and its session. `DELETE
/api/pairing/connections/{instance_id}` never unpairs a seat (`404`).

### Pending states

| Our state (`pending_kind`) | Where it comes from | What we hold | What the peer holds | Cancel |
|---|---|---|---|---|
| Code shown, not scanned | `initiate` | `pending_pairings` session only — no row, not in the connections list | the code (if it was shared) | not listed; the session expires after 5 min, and a late scan's peer-accept is then refused (`404 No pending pairing`) |
| `pending_received` (`code`) — issuer | the scanner's signed peer-accept landed | session (token, SAS) + keyed row | session + keyed row (`pending_received`) | sessions + row in one transaction, then `PAIRING_ABORT` |
| `pending_received` (`code`) — scanner | we scanned the code | session (token, SAS) + keyed row | session; plus our keyed row once our peer-accept reached it | sessions + row in one transaction, then `PAIRING_ABORT` |
| `pending_sent` (`request`) — trust relay, we asked | we asked a confirmed peer to introduce us | provisional row **without a key** + in-memory request | the target holds the vouched request in its approval inbox (24 h); no row, no channel to us | row in one transaction, in-memory request forgotten — nothing is sent |
| `pending_sent` (`approval`) — trust relay, we approved | our admin approved an introduction | keyed row, waiting for the requester's first envelope | it confirms when our ack reaches it | row in one transaction, then `UNPAIR` — the requester may already have confirmed on our ack, and `UNPAIR`'s receiver forgets the signer whatever its row's status (a `PAIRING_ABORT` would leave its confirmed row) |

### Order

1. **Cancel, atomically** (`cancel_pending_instance`): one transaction
   deletes the `pending_pairings` sessions behind the row (by its
   `local_inbox_id`, and any naming the peer's identity key) and the row
   itself — only while it is still pending — with its queued outbox
   envelopes, DM / space media and mesh hints. Every way to finish the
   handshake confirms through `promote_pending_instance`, which needs that
   session (SAS entry, the peer's signed `PAIRING_PEER_CONFIRM`, direct or
   relayed through a GFS) or that pending row (trust-relay ack, the
   requester's first envelope) in **its** own transaction. Whichever
   commits first wins; the loser changes nothing — a confirm after a cancel
   is refused (`404 No pending pairing`) and never writes the row back, and
   a cancel after a confirm answers `409 PAIRING_CONFIRMED` having removed
   and sent nothing. The trust-relay request is then forgotten in memory
   (a late ack is ignored).
2. **Tell the peer — only now, best effort, never a leak.** Only when the
   removed row held the peer's identity key and our session key (the peer
   has state about us, and a signed, encrypted channel exists): one
   `PAIRING_ABORT` `{token, reason: "cancelled"}` for a pairing-code
   half-pair — or one `UNPAIR` `{}` for a trust-relay approval, whose
   requester may already be confirmed — sealed with the captured
   row (`send_event_once` — one attempt to its inbox, never queued, no
   retry). The token is the one the peer already holds. Its receiver drops
   only the **signer's** pending session and half-pair (never a confirmed
   pairing) and pushes `pairing.aborted`. Bounded to 5 s.
3. **Announce** `PeerUnpaired` → `connection.removed`, once; a second
   cancel finds nothing and is a quiet `404`. The response carries
   `peer_notified`, and the SPA says when the other household may not know
   yet.

Residual: a peer that missed our abort and whose admin enters the SAS before
its session expires flips its own half to confirmed (a local step, as when
our session had simply expired); its peer-confirm is refused, our inbox
refuses everything it sends, and its admin can remove the connection. A
trust-relay target that approves after we cancelled is **not** left
confirmed — its approval waits for an envelope we never send, and its admin
can cancel it. A target that withdraws its approval sends the requester an
`UNPAIR`; if the requester had not processed the ack yet it cannot verify
that envelope (its provisional row has no key), and when the ack then
arrives it confirms a pairing the target already dropped — its first
envelope is refused there, and its admin can remove the connection.

```mermaid
sequenceDiagram
    participant AdminA as Admin (household A)
    participant A as Household A
    participant B as Household B (pending)
    AdminA->>A: DELETE /api/pairing/pending/B
    alt row still pending (one transaction)
        A->>A: delete sessions + row + queued rows<br/>forget auto-pair request
        opt removed row held B's key
            A->>B: PAIRING_ABORT {token, reason} — or UNPAIR {} for an approval<br/>(encrypted, signed; one try, ≤ 5 s)
            B->>B: drop session + half-pair of A (signer only) / forget A
        end
        A->>A: PeerUnpaired (connection.removed)
        A-->>AdminA: 200 {ok, peer_notified}
    else confirmed first (SAS / peer-confirm committed)
        A-->>AdminA: 409 PAIRING_CONFIRMED (nothing removed, nothing sent)
    else already gone
        A-->>AdminA: 404
    end
    Note over B,A: late peer-accept / peer-confirm / SAS / ack → refused (no session, no pending row)
```

## Unpairing

Either admin can end a pairing (`DELETE /api/pairing/connections/{instance_id}`),
and both households forget each other — not just the one that clicked, and
not just when the other household happens to be online.

The household that unpairs sends a signed, encrypted `UNPAIR` to the peer
**before** forgetting it. The order matters: the envelope is encrypted with
the pairwise session key and delivered to the inbox URL stored on the
peer's `remote_instances` row, so it can only go out while that row still
exists. The payload is empty — the receiver unpairs the **signer**
(`from_instance`, bound to the verified signature by the §24.11 pipeline),
never a household named in the body, so one peer can never tear down
another's pairing.

The first attempt is bounded (5 s, `UNPAIR_NOTIFY_TIMEOUT_S`) so an
unreachable peer never blocks the admin's unpair. When it lands, both sides
run the cleanup below and the route reports `peer_notified: true`.

**"Lands" means the peer's receipt.** The `UNPAIR` never rides the
DataChannel, even an open one (`NEEDS_RECEIPT_EVENT_TYPES` in
`federation/transport.py`): a DataChannel send succeeds once the frame is in
our own SCTP buffer, so a peer that died a moment ago — its close not yet
seen here — would swallow it while the unpair reported `peer_notified: true`
and forgot the peer instead of keeping a tombstone, and the peer would never
learn. The HTTPS inbox answers 2xx only after the peer's §24.11 pipeline
took the envelope. (Outbox redelivery was HTTPS-only already.)

**Frames already on the way.** The `UNPAIR` and the peer's own traffic
travel independently (the `UNPAIR` over the HTTPS inbox, the peer's
frames over the still-open DataChannel), so envelopes the peer sealed
before it processed the `UNPAIR` — typically a just-restarted household's
catch-up burst (`SPACE_SYNC_BEGIN`, roster snapshot, routed frames) — can
reach our pipeline after we purged its row. For `UNPAIR_SEND_RACE_S`
(300 s) after the purge such a DataChannel frame is refused as an unpaired
peer: the same `No instance found` a stranger gets, logged at INFO instead
of WARNING. The purge marks the household before its row goes, so a frame
landing mid-purge counts too. Past the window, or from a household we never
held, the refusal stays a WARNING.

**The WebRTC connection closes.** The purge ends with
`FederationTransport.close_peer`: the peer leaves the registry at once (no
send picks it up again), then the PeerConnection closes once the
DataChannel's send buffer has drained — bounded by
`RTC_CLOSE_FLUSH_TIMEOUT_S` (2 s) — so frames the channel accepted a
moment ago still leave. A household receiving an `UNPAIR` over the
DataChannel (an older peer still sends it there) finishes handling it even
though its purge closes the very connection it arrived on. A tombstone keeps its connection until it is
purged. If the pair later re-pairs, either side builds a fresh connection:
a peer whose channel the other side closed counts as spent and is rebuilt
on the next send or inbound OFFER — at most once a minute for inbound
OFFERs, so a peer that keeps closing and re-dialling cannot make us build a
connection per OFFER. An old connection that fails while it drains never
evicts the new one a quick re-pair built.

### A peer that is offline at unpair time

When the first attempt does not land, the route reports
`peer_notified: false` and the pairing becomes an **unpair tombstone**
rather than being deleted: the `remote_instances` row stays with
`status = 'unpairing'` (a value the schema has always allowed — no
migration), because outbox redelivery needs its session key and inbox URL.
The tombstone grants **no trust**:

- every ordinary read hides it (`get_instance`, `list_instances`, social /
  space fan-outs), so it is gone from the connections list, rosters, DMs and
  every send path at once (`PeerUnpaired` fires immediately);
- the peer's people (`remote_users`) and our per-peer visibility rows are
  dropped right away, exactly as the row delete would cascade them;
- the §24.11 pipeline refuses everything it sends except its own `UNPAIR`,
  with the same `404 No instance found` a household we never knew gets
  (step 4b, after the signature check);
- the outbox sends it nothing but the `UNPAIR` — and an `UNPAIR` goes only to
  a tombstone, so a stale one can never hit a pairing made later. Queued DM
  and space media for it (`dm_media_outbox`, `space_media_outbox`) is
  dropped when the tombstone is made, and those senders skip tombstones —
  not even the space mesh fallback reaches it.
- the outbox refuses to *queue* anything else for it, too — and anything at
  all for a peer whose row is gone. The check is part of the outbox `INSERT`,
  so a send that was already in flight when the pairing ended (a space-sync
  offer, an ICE candidate) cannot leave a row behind the unpair's purge. The
  DM and space media outboxes carry the same `INSERT` guard: DM media only
  for a live (non-`unpairing`) pairing; space media never for a tombstone,
  and otherwise only for a paired household or a member household of that
  space (a mesh-only member has no `remote_instances` row).

Exactly one `UNPAIR` is queued, with a 30-day `expires_at`
(`UNPAIR_RETRY_MAX_AGE`) and the outbox's normal backoff. A signed envelope
from the tombstoned peer proves it is back online and pulls that retry
forward to the next outbox tick (only when the retry is parked in the
future, so a peer that keeps sending costs one read per envelope, not a
write). A `404` that does not carry our own `unknown_inbox` marker came
from something in front of the peer (e.g. its Home Assistant integration
not loaded yet), so for the `UNPAIR` it stays a retry until the 30-day
expiry instead of ending the tombstone. The tombstone ends when:

- the `UNPAIR` is delivered, or refused for good (the peer already forgot
  us — a 4xx from its Social Home) — the row is purged;
- the peer's own `UNPAIR` reaches us;
- the `UNPAIR` expires — the retention sweep fails it and the tombstone is
  purged; a peer returning after that is refused as a stranger;
- we pair with that household again — the new row (fresh keys, fresh inbox
  id) replaces the tombstone in one transaction.

The retry state lives in that one outbox row, so the tombstone needs no
column of its own.

### Cleanup

Both directions run the same cleanup (`PeerUnpairService.forget`), built on
`PeerUnpairService.purge` — the one helper every service that removes a
`remote_instances` row goes through (unpair, the space-session cleanup of a
link-joined seat, an inbound `PAIRING_ABORT` for a half-paired household).
In order:

- delete the `remote_instances` row first (`remote_users` and
  `peer_user_visibility` cascade) — from then on every outbox `INSERT`
  refuses the household, so the deletes below sweep everything a send still
  in flight could have queued,
- drop every queued outbox envelope for the peer (it can never be
  delivered without the row), and its queued DM / space media,
- drop the mesh topology the peer announced (`network_discovery` rows it
  is the source of — it is no longer a trusted neighbour),
- publish `PeerUnpaired`, which pushes `connection.removed` to every
  household member (`forget` only; the other purge callers publish their
  own event or none).

A crash between the row delete and the outbox delete leaves rows addressed
to nobody; the outbox's retention sweep (`purge_orphaned`, also run at
startup) deletes every `federation_outbox` row whose `remote_instances` row
is gone, whatever its status; the DM and space media outboxes run the same
sweep when their sync services start (space media keeps rows for a member
household of that space). A tombstone still has its row, so its queued
`UNPAIR` survives the sweep. The repository's own bulk housekeeping —
expired pending handshakes, a tombstone replaced by a re-pair — runs the
same cleanup in the same order inside its own transaction: the instance
row first, then its outbox envelopes, DM and space media and the mesh
hints it announced (the re-pair before the new row is written, so nothing
the new pairing queues is touched).

Space membership is **not** touched. A space is shared by its members, not
by the pairing: two households that stop being direct connections stay
co-members of any space they share, and its content keeps arriving over the
mesh.

```mermaid
sequenceDiagram
    participant AdminA as Admin (household A)
    participant A as Household A
    participant B as Household B
    AdminA->>A: DELETE /api/pairing/connections/B
    A->>B: UNPAIR (encrypted, Ed25519-signed; ≤ 5 s)
    alt B online
        B->>B: §24.11 pipeline — verify A's signature
        B->>B: forget(A): outbox, mesh hints, row, PeerUnpaired
        A->>A: forget(B)
        A-->>AdminA: 200 {ok, peer_notified: true}
    else B offline
        A->>A: tombstone B (status 'unpairing'), queue one UNPAIR (30 d)
        A-->>AdminA: 200 {ok, peer_notified: false}
        Note over B: B comes back, still thinks it is paired
        B->>A: any envelope (e.g. INSTANCE_CAPABILITIES_UPDATED)
        A-->>B: 404 No instance found (signature checked, UNPAIR pulled forward)
        A->>B: UNPAIR (outbox retry)
        B->>B: forget(A)
        B-->>A: 2xx
        A->>A: purge tombstone
    end
```

## Implementation

- `socialhome/federation/pairing_coordinator.py` — state machine for
  direct + auto-pair flows, plus `handle_peer_accept` /
  `handle_peer_confirm` for the bootstrap transport.
- `socialhome/federation/peer_pairing_client.py` — outbound HTTP
  client that POSTs `PAIRING_PEER_ACCEPT` / `PAIRING_PEER_CONFIRM`
  bodies directly to the peer's federation `inbox_url`. Signs bodies
  with Ed25519 using this instance's identity seed.
- `socialhome/peer_url.py` — `validate_peer_url`, the shared
  household / connection-server URL rules.
- `socialhome/routes/federation.py` — `FederationInboxView` peeks the
  body's `event_type` and dispatches `PAIRING_PEER_ACCEPT` /
  `PAIRING_PEER_CONFIRM` to the pairing coordinator ahead of the
  §24.11 pipeline.
- `socialhome/routes/pairing.py` — local-only admin routes used by
  the UI (`/api/pairing/initiate`, `/accept`, `/confirm`). All three
  require a signed-in admin (bearer token, or ingress headers under haos);
  none is on the auth middleware's public-path list — the peer's side of
  the handshake only ever arrives through the federation inbox. Managing
  household connections is admin-only throughout: introductions,
  auto-pair via a trusted peer, the approve / decline queues, per-peer
  settings, cancelling a pending pairing and unpairing all answer `403` to
  a non-admin. Only the
  connections listing stays readable by every signed-in member.
- `socialhome/services/federation_inbound/pairing.py` — §24.11
  inbound handlers for already-paired peers (covers
  `PAIRING_INTRO_RELAY`, `URL_UPDATED`, `UNPAIR`).
- `socialhome/services/peer_unpair_service.py` — `unpair` (send
  `UNPAIR`, then forget) and the shared `forget` step both directions use;
  `attach_after_purge` re-seats a household we still share a space with.
- `socialhome/federation/pending_pairing.py` — `PendingPairings`: where a
  handshake's pending half lives (the row, or beside a space seat), for
  the QR handshake, the trust relay, the cancel and the inbound pipeline.
  `domain/federation.py` — `is_space_seat` / `is_paired`.
- `socialhome/services/pairing_cancel_service.py` — `cancel_pending`
  (close the handshake, `PAIRING_ABORT`, forget the half-pair) for a
  pairing that was never confirmed.
- `socialhome/services/url_update_outbound.py` — outbound fan-out of
  `URL_UPDATED` when this instance's base URL changes.
- `socialhome/crypto.py` — key derivation primitives.

## Spec references

§11 (Instance Pairing & Encrypted Inboxes),
§25.8.20 (session key derivation),
§S-13/S-14 (SAS verification and answer-origin audits).
