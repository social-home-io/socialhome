# Design principles

These are the load-bearing decisions Social Home is built on. Every
feature decision, federation event, and data-storage choice is checked
against this list. Distilled from §2 of `spec_work.md`.

## Households first

Social Home runs **inside the household** — as a Home Assistant add-on
or as a standalone container the operator owns. There is no SaaS tier
and no centrally-hosted account system. A household's data lives on
the household's disk; nothing leaves except encrypted federation
envelopes, addressed to peers the household has chosen to pair with.

## One application layer over two topologies

*Owner rule, 2026-11-29.*

Social Home has two topologies for reaching another household: the
**mesh** (paired households, direct links, routes through other
households) and the **GFS** (channels, mailboxes, the relay). They are the
transport layer: they decide *how* bytes travel.

Everything a person uses — posts, comments, chat, location, files, sync,
apps — is the application layer on top. It is written **once**:

- one send path and one receiver for a kind of thing, whatever carries it;
- one frame shape, one receipt, one budget, one set of checks;
- the same rights for every member, whichever way their household is
  reached (see [Every space member is equal](../CLAUDE.md)).

What genuinely differs per topology stays below the line, behind a single
interface: which key seals a message (a pair session key, or a one-time
key when there is no pairing), which carrier is the last resort (the GFS
relay in a GFS space, the mesh route in a mesh space), and how a household
is found. Example: direct file transfer (v_97, extended to households with no pairing in v_98) uses the same send path,
frame, receipt, speed budget and transport order for every pair of
households; only the key source differs.

Why: every topology-specific twin of an application path doubles what has
to be tested and reviewed, and the two copies drift apart — most security
findings in this project came from parallel special cases. Where sharing a
path would make the design worse (weaker security, a real cost), the
topologies may differ, but only after the owner agrees and with the reason
written down.

## Identity model — household + per-user (§2)

Every identity is bound to an Ed25519 public key, and identifiers are
deterministic digests of that key (no central registry). Two layers
exist:

- The **instance** key is the household's transport + trust root: it
  signs every federation envelope and anchors pairing.
- Each user **also** has their **own** Ed25519 keypair (independent user
  identity, **Phase 1** — capability v_25; **Phase 2** — the immutable
  `identity_anchor` at v_26). The private seed is KEK-wrapped and never
  federates; the public half plus a dual-signed binding (the household
  vouches for the specific key, the user proves possession) rides the
  existing user roster (`USERS_SYNC` / `USER_UPDATED`).

**`user_id` is anchored to an opaque per-user value, not the human name
(Phase 2 — capability v_26).** For a user created on v_26+ (standalone),
`user_id = derive_user_id(home_instance_pk, identity_anchor)` where
`identity_anchor` is an immutable uuid4 minted once at provision — so the
identifier is bound to an opaque value, **not** the mutable human name, and
a rename never re-keys the user. **Existing users keep their
username-derived id**: their `identity_anchor` is frozen to `= username`
(haos users likewise), so `user_id` is byte-for-byte the legacy value and
nothing about pre-v_26 accounts churns. The anchor is committed into both
signatures of the user binding; a sub-v_26 peer falls back to the
username-derived id. The per-user **key** remains a *soft alias* — additive,
behaviour-neutral metadata that does not replace `user_id` for addressing,
display, or routing. The remaining roadmap intent is later-phase: make the
user identity fully portable (mutable login + `@handle`, member move-out).
Any change that makes the per-user key *authoritative* over `user_id` —
relaxes the dual-sig / sender-pinned-key verification, or changes how the
`identity_anchor` derives `user_id` — is a §2 identity-model change that
needs explicit reviewer sign-off. See
[`protocol/user-identity.md`](protocol/user-identity.md).

## Space authority pins move only on owner certification (v_44)

A space's authority key (`spaces.identity_public_key`, and the GFS's
`global_spaces.identity_public_key`) used to be **TOFU-pinned and
immutable**: once a household or connection server pinned it, nothing ever
moved it. That made every delegated admin a co-authority for life.

**Relaxed (needs owner sign-off):** a pin may now move, under exactly one
rule. The household that OWNS the space rotates the key when an admin
household is revoked (or delegation is turned off), and announces the new
key with a certificate signed by its **household identity key** — never by
the old space key. A receiver re-pins only when that certificate

- verifies under a known suite (unknown → refused, no default),
- binds to the space's own owner — `derive_instance_id(owner_pk)` equals
  the space's `owner_instance_id`, and `owner_pk` equals the stored host /
  registered key when there is one — and
- carries a strictly HIGHER `key_epoch` than the one it holds.

**Removed in v_96** (see "Sign-off: members know who follows
(v_96)", point 4). Until v_96 there was one deliberate exception, for
a household that merely FOLLOWED a public / global space through a
connection server (no real seat): it re-pinned from
the directory listing of the ONE GFS that seated its mirror — the key that
GFS re-pinned after verifying the owner's cert, plus the GFS's own re-pin
counter — not from the cert itself, which the GFS keeps private so the owner
household's identity key and the rotation time never reach a public page.
That is the same trust such a follower already places in that GFS for its
very first (TOFU) pin; the counter must strictly rise, so the GFS cannot hand
back an older key, and no other connection server can move the pin. Since
v_96 every follower holds a real `subscriber` seat seated by the host, so no
follow-only mirror exists any more and **no household ever takes a pin from
a GFS** — a follower re-pins only from the owner's certificate, like every
other seat.

What this does not relax: no third party — a relay, a GFS, a delegated
admin, the demoted household — can produce such a certificate; the owner
household's identity key is the same trust root that already signs its
federation envelopes, so no new long-lived key or registry exists. A
replayed or older certificate can never restore a revoked key. The
residuals are stated in
[`protocol/spaces.md`](protocol/spaces.md#authority-key-rotation-on-admin-revocation-v_44):
an offline owner rotates nothing until it returns, and households or
connection servers below v_44 stay on the old key.

## Encryption-first (§25.8.21)

Every field in every outgoing federation event is encrypted unless the
federation service genuinely needs it in plaintext to route or
validate. Only `event_type`, `from_instance`, `to_instance`,
`space_id`, and `epoch` stay plaintext; everything else — names,
counts, choices, message bodies — sits inside the AES-256-GCM
payload. There is no `"payload": plaintext_fallback` pattern, and
there is no "trusted instance" mode that skips encryption.

Names travel the same way. A space's followers learn its authors' names,
bios and pictures from the authors' own `author_profile` items (v_60): inside
the space payload, encrypted under the space content key and signed by the
author's household — the GFS relays ciphertext it cannot read and learns
nothing it did not already. A protected (child) account's profile carries
its name only. Since v_96 those items ride the space's opaque channel like
every other item, a new follower gets the members roster in its seat ACK
instead of the v_61 host bundle (which is gone), and a follower who comments
publishes its own `author_profile` the same way; members also know its
people from the roster, as they know any member's (see "Sign-off: members know who follows
(v_96)").

**Public moments are encrypted from the GFS too (v_62, owner decision
2026-10-20).** The former "public Momentum is the one plaintext exception"
is gone: a public moment — text, its photo or video (v_63: padded
ciphertext the GFS stores but can't open), and the author's name,
bio and picture digest — is sealed once under a per-moment key derived from
the author's ratcheted step key, and that key reaches each follower
household sealed to that household alone
([`protocol/momentum_public.md`](protocol/momentum_public.md#encryption-posture-v_62)).
The GFS refuses a plaintext envelope and an older GFS gets no public moments
at all — never a fallback. What stays readable is what the author opted to
list: the public directory entry (name, username, bio, avatar), the surface
strangers discover them by. The GFS is content-blind, not blind: it still
holds the follow graph, author and moment ids, key ids, timing and sizes.
"Public" still means anyone may follow — the GFS operator too, from a
registered household, visibly to the author; what the GFS cannot do is read
without following. The GFS's `/moments/{user_id}` page shows the profile and
a Follow button only; a stranger opens a public moment only through a
per-moment share link whose key — that one moment's item key — rides in the
URL fragment, so the GFS serves only ciphertext it can't open
([`protocol/momentum_public.md`](protocol/momentum_public.md#share-links)).

## Fail closed on crypto

If `SpaceContentEncryption` isn't configured at runtime, the outbound
federation path raises `RuntimeError`. Social Home does not degrade
silently — it stops sending. The same posture applies to signature
verification on inbound: a bad signature drops the envelope on the
floor, no exceptions for "trusted" peers.

## No third-party trust

The Global Federation Server (GFS) sees **routing metadata only** —
which space an event belongs to, which follower socket a relayed frame
goes to, which SDP/ICE candidates of a public-highlight viewer it relays
(`/gfs/highlight_rtc/*`; households' own WebRTC signalling travels inside their sealed federation envelopes, which a GFS may carry only as ciphertext). It never
sees plaintext content,
votes, names, or messages, and it cannot forge content, because every payload
it relays is signed by a key it does not hold and every receiver re-verifies
that signature itself. A compromised or malicious GFS can disrupt discovery
and push, but cannot read or forge content.

*Which* key signs depends on the path, and the difference matters:

- **Household-to-household** federation envelopes are signed with the
  **originating instance's** Ed25519 key (optional ML-DSA-65 hybrid), so the
  GFS cannot impersonate a household there.
- **A space's channel publish** (`POST /gfs/channels/publish-anon`) carries
  **no originating-instance signature at all** — it is signed with the
  channel's writer key, which members (and followers allowed to comment or
  react) hold, never a household key. Forgery is prevented inside the
  sealed item: the author's own signature and writer cert, verified by
  every receiving household against keys it already pins. A GFS that
  fabricated an item would have to forge those, which it cannot. What the
  GFS *can* do on this path is relay a captured item again (receivers
  dedupe by item id) — it cannot author one.

**The channel publish is identity-free.** Since v_96 a space's content
reaches a GFS only through the space's opaque channel (v_51 private, v_96
global; the space-id-keyed `POST /gfs/publish`, `POST /gfs/subscribe` and
`space_subscribers` are removed), plus the sealed household-to-household
envelope relay, which names no space. A publish carries the channel id, the
content epoch and the ciphertext — never `from_instance` or a household
signature — and rides a separate **cookie-less** HTTP session, so no
load-balancer cookie from the household's authenticated GFS calls links the
two. (Those other calls are identified by design: pairing, the GFS
WebSocket, appeals, a seat's signed channel subscribe.) A household uses a
GFS for channels only once its signed `GET /gfs/info` capability block —
verified under the GFS identity key pinned at pair time — proves
`private_channels` (and, for a global space, `subscriber_seats`); a block
stripped on-path reads as "not proven": fail closed, a strip costs a
delivery, never an identity. The GFS holds the follow graph as the
channel's identified seats, without the space id, and never reads what it
relays.

The honest residual: this is not "the GFS cannot learn it". A household
normally holds an authenticated WebSocket to the same server from the same
IP, so an operator can correlate a publish's source IP, timing and size
with that session. Closing that would need a mix/onion egress and is out of
scope. A per-household GFS ban cannot gate an anonymous publish either:
the channel's own limits and the household ban on its identified calls
are the levers (and a moderator's space ban only delists, see "Sign-off: a
GFS moderator's space ban only delists the space"). See
[`protocol/discovery.md`](./protocol/discovery.md).

### A public highlight link is end to end

A public highlight is public to whoever holds its link — never to the GFS
that minted the token and relays the stream. The link's secret rides in
its fragment (`#k=`), which browsers never send to a server, and the
author's household seals every frame to the viewer's ephemeral key and that
secret, on the direct DataChannel and on the GFS relay alike. Nothing is
streamed in the clear: a viewer without a key or a link without a secret
gets nothing.

The link opens the **pinned viewer**: a static, content-addressed page with
its script pinned by SRI, on an origin no GFS runs (by default the project's
GitHub Pages). A GFS serves no code the viewer runs, so it can't rewrite the
script that reads the secret; an SRI hash on a GFS-served page would not
help, since the GFS controls that HTML. The trust moves to the page host —
the `social-home-io` org and GitHub Pages, or a self-hoster's own host — and
the content-addressed path and SRI hash let anyone check that what it serves
is the released build. The GFS-served page remains only for older links and
for households that set `public_viewer_base_url` empty (less safe: that GFS
serves the script). See
[`protocol/highlights_public.md`](./protocol/highlights_public.md#pinned-viewer).

The same viewer renders a GFS's public pages for non-members — a space's
page, an invite landing, a person's profile — from that GFS's JSON
(GFS `public_viewer_base_url`, owner decision 2026-10-21). Those pages hold
no secret, so the gain there is one page, in the visitor's language, that no
GFS can script; the cost is the same page-host trust as above, now also for
what an invite landing shows (a host serving a different build could show a
different invite code). A GFS with the setting empty renders them itself.

### The GFS is not an author-presence oracle

An outsider must not be able to ask the GFS whether a household is
connected. `/gfs/envelope` and the `/gfs/ws` hello already answer
uniformly whether the recipient is online or not. The **anonymous public
viewer routes** follow the same rule:

- **The highlight landing page** `GET /highlight/{instance}/{highlight}/{token}`
  is the same viewer shell for every URL. It does not look up the token or
  check the author's connection, so a live, revoked, expired, never-issued or
  offline-author link all render the same page.
- **The streaming entry points** — `POST /gfs/highlight_rtc/offer`,
  `GET /gfs/highlight_rtc/relay/…` — answer every non-success state
  (unknown author, unknown / revoked / unpublished / expired item, deregistered
  user, author's household not connected, relay capacity full, author never
  started streaming) with one response: `503 {"error":"unavailable"}`,
  `Cache-Control: no-store`. Status, body and headers are the same, and so is
  the work: every branch runs the same token lookup and the same connection
  check. On a cluster the connection check of an author whose socket is not
  on the node that took the request is one cluster round (the node asks the
  others); a link that does not resolve waits for that same round before it
  is refused, so a dead link is not refused faster than an offline author's.
  The viewers show it as "This isn't available right now."
- **Failures are uniform, so they can't be told apart.** Unknown,
  revoked and offline all get the same reply. A caller who gets a 503 learns
  only that this request did not succeed. They cannot tell whether the item
  exists, whether the token was ever valid, or whether the author is offline.
- **No added delay.** Failures answer at once (on a cluster: after the
  one cluster round above, which every failure waits for alike). The relay GET's
  "online but never streamed" branch still waits for its 30 s connect
  budget, because that is how long the author's household gets to start
  streaming. No other failure is held to match it. A delay would hide
  nothing: anyone who can call a relay can call the matching offer, which
  answers `201` or `503` immediately. A delay would also let anonymous
  callers hold a task and a socket open for 30 s each.

**The residual we can't remove: a successful offer shows the author is
online.** The content is streamed live from the author's household, and the
GFS only pushes an offer to a household that is connected. So an offer
accepted with `201` shows that the author's household is connected at that
moment, even if the offer is never answered. A relay that delivers bytes
shows the same. Anyone who holds a valid highlight share link can learn this
(public moments no longer stream from the household — a moment's share link
opens encrypted blobs on the GFS, so it reveals nothing about presence). It is inherent to serving live content
from the author's household instead of storing it on the GFS, and no other
public route reveals more. The public-moments directory lists opted-in users
by design, so whether a user is *registered* is public. Whether they are
*online* is revealed only by a successful offer.

### Sign-off: the connection server learns the recipients of a link-joined pair

Two households introduced by an invite link (§D2b) hold no address for
each other — deliberately, because the invite blob is public. Every
federation envelope between them is therefore carried by the connection
server that introduced them (`POST {gfs}/gfs/envelope`,
`federation/gfs_relay_transport.py`), which means a third party is on the
path of ordinary space traffic for the first time. **What it concedes,
exactly:**

- **The GFS sees, per envelope: `to_instance`, a timestamp and a size
  bucket.** Nothing else is on the wire. The sealed plaintext is padded to
  one of 4 / 16 / 64 / 128 / 191 KiB before sealing, so the blob
  length names a bucket, not the envelope's size — a moderation submission
  and a plain write look alike. The whole §24.11 envelope —
  including the routing fields that are plaintext on every other
  transport (`from_instance`, `event_type`, `space_id`, `msg_id`,
  `timestamp`) — is sealed to the recipient's static X25519 key-wrap key
  before the relay is handed `{to_instance, sealed}`. The relay cannot
  read the content, the event kind, the space, or any name, and the
  *application* wire carries no sender: `POST /gfs/envelope` is
  identity-free and its body is exactly `{to_instance, sealed}`.
- **The sender is nonetheless in the process access log — by IP.**
  "No sender on the wire" is a statement about the body, not about the
  socket. Every `POST /gfs/envelope` is an HTTP request from the sending
  household's address, and the server's access log records it the way it
  records the `/gfs/ws` session the same paragraph already concedes. An
  operator willing to read their own access log can therefore correlate
  *sender IP → recipient instance id → time → size bucket* for every relayed
  envelope, which is the pairwise graph the sealed body withholds. This
  is the same residual the channel publish carries and has the same answer:
  closing it needs a mix/onion egress and is out of scope. `to_instance`
  is validated against the exact instance-id shape (32 lowercase base32
  characters) before it reaches any log line, so a caller cannot author a
  second, fabricated log record through it.
- **It can infer that a household is receiving traffic, how much and
  when.** Sizes are not padded and timings are not batched.
- **A space fan-out to N link-joined members shows the relay N
  recipients at (almost) the same instant.** Those N ids are thereby
  linkable as "plausibly members of one thing" — the relay does not learn
  *what* thing, or that a space is involved at all, but the correlation
  is real and is the sharpest edge of this concession.
- **It can correlate with the household's own WebSocket session** — same
  server, same IP — exactly as the channel-publish residual above notes.
- **One mailbox per household hides the instance id (v_89; owner
  sign-off 2026-11-09).** When both sides are at v_89 and the GFS proves
  `envelope_mailbox`, `to_instance` is the recipient household's ONE
  anonymous mailbox at that GFS, not its instance id, sent over the
  cookie-less session — by the host and by every writer member that holds
  the household's member card. Per mailbox frame the GFS then learns the
  mailbox id, time, size bucket and sender IP; per claim socket its IP and
  online time — never an instance id, space id, event type or sender id.
  Stated plainly, what it can still see:
  - **One household's traffic across all its spaces lands in one
    mailbox**, so the GFS can count it as one recipient and see its total
    volume and rhythm. It cannot tell which or how many spaces that
    traffic belongs to.
  - **Within one space it can cluster that space's member mailboxes**: a
    fan-out hits the same set of mailboxes at (almost) the same instant,
    so the mailboxes of one space's GFS-reached members are linkable as
    "plausibly members of one thing" — the accepted residual, as for
    instance ids above.

  - **A paired or mesh member connected to that GFS owns one too** (owner
    decision 2026-11-09) once a space it is in has a GFS-reached member
    there, so a GFS-only member reaches it with the host offline. It
    costs that household one more claim socket and ticket at that GFS and
    adds its mailbox to the space's cluster above; it opens no new
    identified link, and the mailbox is released once no GFS-reached
    member is left there. A member not connected to that GFS is reached
    through the host hop. It REACHES members there itself when the
    space owner's signed list names that GFS (v_91): it uploads to their
    mailboxes anonymously, over that server's own pinned cookie-less
    session, exactly as its follower publish goes there — so a household
    with no GFS connection at all now contacts the space's listed GFSs to
    deliver to members (address, time, sizes and the recipient mailboxes —
    so the GFS can link that address to those member mailboxes — never its
    identity; the IP residual below).

  - **A space fan-out shows the GFS its exact recipient list (v_91; owner
    sign-off 2026-11-09, wrap per recipient 2026-11-10).** Space content
    for two or more of those mailboxes on one GFS goes up ONCE: the body
    sealed once under a fresh random key and signed once by the sender,
    plus, per recipient mailbox, its id and one opaque wrap of that key to
    the mailbox's key-wrap key (`POST /gfs/envelope/multi`). The GFS
    stores the body once and the wrap with each mailbox's reference, and
    pushes body + wrap to each listed mailbox. It therefore sees exactly
    which mailboxes one item went to — the space's member set as mailbox
    ids, the clustering above made exact — and, because a household's
    one mailbox serves all its spaces, how two spaces' recipient lists
    overlap. It still sees no space id, instance id, event type, sender
    id or content, and a wrap opens only under its mailbox's own key. No
    space key is involved, so a public / global space with GFS
    subscribers may go multi too (a GFS that subscribed holds the space
    key, which opens nothing here), and nothing depends on epochs: the
    audience is the space's current member set, so a removed household
    gets no wrap. Items for one household only — key handoffs, catch-up,
    member cards and directory frames — stay sealed to that mailbox alone.

  Nothing that identifies a household across households reaches the GFS:
  no instance id, no space id, no content. A GFS that logs
  IPs **can** tell which household owns which mailbox: its identified
  socket and its mailbox come from the same IP (see [No random delays for
  GFS unlinkability](#no-random-delays-for-gfs-unlinkability)). The teardown `SPACE_SESSION_CLEANUP`
  (one frame) and a household whose card names no mailbox stay
  instance-addressed. See
  [gfs-relay.md](protocol/gfs-relay.md#one-mailbox-per-household-reachable-by-every-member-v_89).
- **It cannot forge.** The seal is confidentiality only; authorization is
  the Ed25519 signature under the pair's key, checked by the unmodified
  §24.11 pipeline at the receiver. A relay that substitutes, replays or
  edits a blob is dropped there.
- **It can drop or delay.** An at-least-once, best-effort relay is the
  trust level here; a relay that refuses everything makes the pair mute,
  not readable.

**Why this is accepted:** the alternative is exchanging addresses inside
the sealed ACK, which publishes each household's network address to the
other — a strictly larger and more permanent disclosure, to a party the
user knows even less about than their own connection server. A household
that would rather not concede the timing metadata has two exits that need
no code: pair with the other household normally (QR / trust relay), at
which point the peer row is no longer `space_session` and traffic moves
back to RTC / HTTPS, or decline invite-link joins.

**Paired households, opt-in only (owner-approved plan 2026-10-07).** The
same relay can also carry envelopes between two *paired* households, as the
last-resort tier after RTC and the HTTPS inbox. It is off for every pair
until this household opts in for that peer (`remote_instances.gfs_relay`);
without the opt-in nothing is relayed to the peer and a relayed envelope
from it is refused by the §24.11 pipeline. The wire body is unchanged
(`{to_instance, sealed}`), and each household stores only its own
connection-server id per route — no server URL, id or inbox id enters a
payload. For an opted-in pair the connection server learns:

- **Per envelope:** `to_instance`, the time and the size bucket — and the
  sending household's IP in its HTTP access log.
- **That the two households are a pair.** The sender is typically itself
  registered on the same connection server, so the IP it posts from can be
  correlated with its own authenticated `/gfs/ws` socket. Sender identity
  plus `to_instance` is a social-graph edge. This is the same
  IP/timing-correlation limit stated above for link-joined pairs.
- **The timing of every connection attempt** for a peer with no inbox URL:
  the WebRTC offer / answer / ICE signalling is itself an envelope and
  rides the relay too.
- **When the pair's direct path is down**, in fallback mode: a pair that
  normally talks over RTC / HTTPS only appears on the relay while neither
  works.

Round-robin across several connection servers the pair shares spreads these
observations across operators; it does not remove them. The shared servers
are found by a probe / ack through each household's own servers (v_53,
[`protocol/gfs-relay.md`](./protocol/gfs-relay.md)) whose payload is a
random nonce only, so neither household names a server to the other. Each
side records a server only when an ack to its OWN probe comes back through
it, so a malicious connection server re-posting a probe elsewhere cannot
plant a route. One
residual is inherent to any such intersection test: a malicious *paired*
peer we opted in with could post a probe through a server it is not
registered on; our ack, queued there for it, tells it that we use that server
once it connects to collect it.

### Member publish is anonymous to the connection server — one mode (v_49; v_90)

**Owner decisions (2026-10-03, 2026-11-09).** A space member household can
publish its own items over the connection server without the host signing
them, so the host is no longer a single point of failure and a link-joined
member reaches every subscriber live. **There is one mode, and it is
anonymous** (owner decision 2026-11-09, v_90): the trusted / strict
`gfs_publish_mode` and the identified `POST /gfs/member-publish` are gone.
The request (since v_96 the channel's `POST /gfs/channels/publish-anon`;
before it `POST /gfs/member-publish-anon`) carries no household id, no
household signature and no plaintext writer cert — it is authorized by the
epoch's writer group key, which every household allowed to publish anything
in the space shares (posters and commenters alike) and nobody else holds.
This keeps, for publishing, the invariant of the identity-free channel
publish: **the GFS must not learn which household published.**

**What it concedes, exactly:**

- **The GFS learns that *some* publisher of the space posted**, at which
  content epoch, when and in which size bucket — never which household,
  never content, never the item type. The payload is ciphertext under the
  space content key; the outer type is always the generic `space_item`,
  with the real type (post, comment, reaction, edit, delete) inside the
  ciphertext, padded to a size bucket (1 / 4 / 16 / 64 / 128 KiB) inside the
  AEAD so a reaction and a short post are the same length (an item above
  128 KiB is not padded at all, so its exact size shows). The request has an
  exact key set, so nothing can ride alongside the ciphertext in plaintext;
  the writer cert (which names the household and its scope) never leaves
  the ciphertext (pinned by
  `tests/protocol/test_gfs_global_channel_blind.py` and
  `tests/protocol/test_gfs_private_channel_blind.py`).
- **It learns the space's subscriber set**, in which writers look exactly
  like followers: a household with a writer seat auto-subscribes to the
  fan-out of each of its public/global spaces on every capable server, with
  the very same signed request a follower sends. **Since v_96** that set is
  the seats of the space's opaque channel (members and followers alike,
  identified, without the space id): a global space's items go to
  `/gfs/channels/publish-anon` with the same writer group key, and
  `/gfs/member-publish-anon` and the space-keyed subscribe are removed. A
  follower allowed to comment or react holds the same writer key, so its
  publishes look exactly like a member's (see "Sign-off: members know who
  follows (v_96)").
- **It learns when the space content key rotates** — from the owner's
  (household-signed) and delegated admins' (authority-signed) epoch notices
  — as it already could from the `epoch` of authority-signed post relays.
- **It is trusted with metadata, not with authenticity.** It can drop or
  delay items; it cannot forge one, because every receiver re-verifies the
  writer cert inside the ciphertext against its own pinned space key, and
  the author's signature.

What it does **not** hide, stated so nobody reads more into it: the
publish arrives from the household's IP address, like its identified WS, so
IP and timing correlation with the household's authenticated connection
remains the accepted limit of every anonymous GFS path (the server also
limits anonymous publishes per space and client address, the only handle
on abuse it has). **Abuse is unattributable**: every publisher holds the
same key, so the owner cannot tell who floods the space, and rotating the
key does not help (the abuser gets the new one); the remedy is removing
households. **A GFS loses per-household bans and limits for publishers** —
it keeps the per-IP, per-space and per-key limits, and receivers still
enforce writer-cert scope and the author signature on every item.
Revocation is by rotation: a removed publisher keeps the old key until the
next content epoch, plus the 600 s grace. A household that cannot publish
anonymously (below v_90, no key yet, no capable server) never falls back to
an identified request — its items take the host path, and it can no longer
publish over a GFS at all (BREAKING, no compat path).

**Why this is accepted:** a host-independent space is worth the GFS
learning that a publisher posted, never which household or what. Until a
household's GFS advertises `member_publish_strict` in its signed capability
block, nothing is published to it and posts take today's host path.

### Sign-off: a member publishes to GFSs it never connected to (v_57)

**Owner decision (2026-10-10).** A global space is listed on GFSs its owner
chose, and every listed GFS must get every item — a follower who uses only
GFS B must see what a member published through A, even while the host is
offline. So a member household publishes each item to **every** server on
the owner-signed list (`spaces.gfs_servers`), including servers it never
connected to. **What that concedes, exactly:**

- **A GFS a member never connected to sees the member's IP address and
  publish timing — never its household identity.** Nothing identified ever
  goes to such a server: no instance id, no household signature, no
  household key, no writer cert in the clear, no cookie (each one is reached
  over its own cookie-less session), no subscribe and no pairing. It gets
  only the anonymous channel publish (`/gfs/channels/publish-anon`; before
  v_96 also `member-publish-anon`, a delegated admin's authority-signed
  epoch notice and the identity-free `/gfs/publish` relay) and
  the anonymous mailbox frames for members whose card mailbox is there
  (`/gfs/envelope`, `/gfs/envelope/multi`, v_91), and it keeps no
  `client_instances` row for the household. IP and timing
  are the same accepted limit as every anonymous GFS path above; a member
  that does not want any server it never chose to see its address has to
  route its traffic through something that hides it.
- **Every publish is anonymous, everywhere.** A member holding the writer
  group key sends every item anonymously to every listed server, the ones
  it is registered on included (since v_90 there is no identified publish
  at all). A member without the key publishes nothing over any GFS.
- **Only servers the owner signed.** Targets come only from the owner's
  signed list (a delegated admin cannot change it). A listed URL that names
  a private or local address is dropped unless this household holds the
  same connection itself; every other listed host is resolved when a
  request is sent and refused unless every address it resolves to is public,
  and the connection is pinned to those addresses (no DNS rebinding, no
  redirects) — an owner's list can never aim a member's requests at the
  member's own network. A server's capability block is verified against the
  key the owner's list names.
  A server that offers proof of possession must also sign a fresh nonce
  bound to the LISTED URL before anything is sent to it (re-proven hourly);
  one that fails is skipped.
- **The owner can make members open connections to a host of its choice.**
  Any public `https://host:port` the owner signs into the list (a member
  never connected there) gets a TLS connection from every member that
  publishes — public addresses only, https only, the pinned address only,
  nothing identifying on it, and a neutral `User-Agent: SocialHome`. The
  owner already decides where its space's content goes; this is the cost of
  members reaching every listed server while the owner is offline.
- **Each listed entry is its own target.** A listing target is keyed by
  (server id, key, URL), so a stale or hostile entry in one space's list
  never blocks or fills the retry queue of another space's delivery to the
  same server; targets no list has named for a day are forgotten.
- **What it does not change:** a GFS without `member_publish_strict` (an
  older build) gets nothing from a member holding the writer key — never an
  identified copy — only the host's relay; a server whose `/gfs/info` cannot
  be read right now is skipped, exactly as a registered one is; and the
  writer key in a public (not global) space is harmless: it is only usable
  at a GFS that pinned it, i.e. one the owner listed the space on.
- **Order:** the owner pins the epoch and the writer key on a server before
  the list that adds it reaches members, so a member's first anonymous
  publish there is not refused.

Pinned by `tests/protocol/test_gfs_multi_listing_blind.py` and
`tests/protocol/test_gfs_global_channel_blind.py`.

### Sign-off: a private space's opaque channel shows the server its link-joined households (v_51)

**Flagged for owner sign-off.** A PRIVATE space whose members include
households seated through an invite link used to depend on its host for
every item: a link-joined member reaches the host only over the connection
server's `/gfs/envelope`, so nobody else saw its posts while the host was
offline. Since v_51 such a space gets member publishing through an **opaque
channel** (`/gfs/channels/*`, see
[`protocol/discovery.md`](./protocol/discovery.md#opaque-channels-private-and-global)):
a random 128-bit id plus a channel key derived from the space seed. **Since
the owner decision of 2026-10-04 the channel exists only by the owner's
explicit, per-space opt-in** (`SpaceFeatures.private_gfs`, "use the
connection server for this space"; see the next sign-off): created once the
option is ON and the space has a remote member household, retired when it is
turned OFF or the last remote member leaves. **What it concedes, exactly:**

- **The server never learns the space.** No space id, no name, no space
  authority key, no owner household id appears in any channel request,
  frame, log line or stored row (pinned by
  `tests/protocol/test_gfs_private_channel_blind.py`). The channel key is
  HKDF-derived with its own domain separation, so even a server that knows
  the space key (a space that was public once) cannot link the two, and
  every epoch on the wire is shifted by a secret per-channel offset, so the
  space's content epochs (unix seconds after a restore) cannot link it
  either. Content
  and the real item type stay inside the ciphertext, padded to a size
  bucket, exactly as for public spaces. Registration and epoch notices are
  anonymous (channel-key-signed), and every identifier rides in the body,
  never in a URL.
- **It learns the channel's member households — this is the residual.**
  Every member household connected to the channel's server takes a seat (an
  identified, household-signed subscribe with a channel-key-signed pass):
  the link-joined households — whose `/gfs/envelope` traffic it already
  relays (the link-pair residual above) — **and, since 2026-10-04, the
  paired and mesh-only members too** (the next sign-off). It learns that
  set, its size, when it changes (a removed household's seat dies at the
  next rotation), and the timing and size bucket of every item.
- **It learns only that some publisher of the channel posted each item** —
  never which household (one anonymous mode since v_90, as for public
  spaces above).
- **The owner is not named, but is inferable.** The owner holds no grant
  and never subscribes; its registration and notices are anonymous. (Until
  v_96 it never published into the channel either; since v_96 it publishes
  its own household's items, moderation outcomes and items a member could
  not get to the channel — see "Sign-off: members know who
  follows (v_96)", point 3.) But the server already sees the owner's instance id as the
  recipient of every link-joined member's `/gfs/envelope` (the signed-off
  link-pair residual above), the owner registers and announces from the
  same IP as its authenticated WebSocket, and a member's channel publish
  and its envelope to the host leave at the same moment — so IP and timing
  correlation can tie the owner to the channel. A household signature on
  notices would have named it outright; the channel-key signature does not.
- **It learns when the space content key rotates** (channel epoch notices).
- **It is trusted with metadata, not with authenticity.** It can drop or
  delay items; it cannot forge one — every member re-verifies the space
  writer cert inside the ciphertext against its own pinned space key, and
  the author signature.
- **Residual: a seed holder can lock the channel until the owner heals
  it.** Every seed holder (a delegated admin; a revoked one until its
  rotation lands) holds the channel key, and the server cannot tell it from
  the owner: it can step the epoch past the members' (+1 a minute) or pin a
  bogus writer key first. The owner's next notice (each rotation, each GFS
  reconnect, once the owner has been online and caught up for a few
  minutes) sees the server past its current epoch and starts a fresh
  channel automatically — at most one per space per day, persisted, since
  the server's answer is untrusted and a lying server must not drive a
  storm; a seed holder that keeps the seed can repeat it — the remedy is
  revoking that admin. Items still reach the host either way.

**Why this is accepted (signed off 2026-10-04):** the alternative is the status
quo — a link-joined member's posts reach nobody while the host is offline,
which the owner decided (2026-10-03) is the single point of failure member
publishing exists to remove. The disclosure is the same *kind* the
link-pair relay already concedes (recipient households, timing, size). A
household that would rather not appear on the channel can decline to
upgrade (a v_50 member gets no grant and keeps the host path); an owner who
does not want a channel at all leaves the space's connection-server option
OFF (the default for a new private space).

### Sign-off: the owner may let a private space use the connection server — then it learns every subscribed member household (2026-10-04)

**Flagged for owner sign-off.** Owner decision 2026-10-04: a PRIVATE space
carries an explicit, owner-only option `SpaceFeatures.private_gfs` ("use
the connection server for this space"), federated in `SPACE_CONFIG_CHANGED`
and pinned on every household to the owner's own word.

- **OFF — the default for every new private space — the space never touches
  a connection server.** No invite link that redeems through the relay
  (only *internal* links: paired / mesh households, no key-wrap key in the
  code, and the host refuses a relayed redeem of them), no channel
  registration, no notice, no grant, no seat, no publish (pinned by
  `tests/protocol/test_gfs_private_channel_blind.py::test_an_off_private_space_never_touches_the_gfs`).
  Turning it OFF is refused while households that joined through an invite
  link are still members (they have no other route to the host); otherwise
  it revokes every *gfs*-type link, unregisters the channel on every server
  and rotates the content key, so the old epoch's channel credentials die.
- **ON — the owner's opt-in — every member household connected to the
  channel's server takes a seat, paired and mesh-only members included.**
  This reverses #815's "only link-joined households take a seat" for such a
  space: all GFS-connected members receive each other's posts, comments and
  reactions while the host is offline. **The server then learns every
  subscribed member household** of the channel (identified subscribes), not
  only the link-joined ones it already relayed for — still never the space
  id, its name, its key, its owner id or any content (everything in the
  previous sign-off holds). Members not connected to that server keep the
  federation path and catch up from the host when it returns.
- **Existing spaces (owner decision 2026-10-04):** migration 0079 turned
  the option ON only for the private spaces that already have a link-joined
  household (or, on a member household, already hold a v_51 channel — the
  mirror of the same fact); for those spaces the server now also learns
  their paired members connected to it, which it did not before. Every
  other existing private space is OFF — including one that only has live
  invite links. Those links (minted before 0079, when every link was
  relay-redeemable) are **grandfathered** (`via = 'gfs_legacy'`): they stay
  redeemable over the relay until used up or expired, and **the first
  household that joins through one over the relay turns the option ON** on
  the host, through the owner's normal ON path (config federation, channel,
  grants) — so the space reaches the server only because a link its owner
  shared was used, never by the upgrade itself. No new grandfathered link
  can be minted; while OFF, a new `gfs` link is refused. Turning the option
  OFF deletes grandfathered links too.
- **Members follow the owner's word, defensively.** A member household
  never takes a seat on, or publishes into, the channel of a private space
  whose stored option is OFF, whatever grant it holds; when the owner's
  config turns it OFF, or a new epoch arrives without a grant while an
  earlier one seated it, the member unsubscribes at the server and forgets
  the channel.

**Why this is accepted (pending sign-off):** it is the owner's explicit choice
per space, off by default, and it buys what the owner asked for — members
that reach each other without the host. A household that would rather not
appear can decline to connect to that server or stay below v_51 (no grant,
host path).

### Sign-off: private channels on owner-chosen GFSs (v_57)

**Owner decision (2026-10-10):** a private space whose owner turned
`private_gfs` on follows the same model as a global space — the OWNER picks
the GFSs that carry its channel (at most 8, among its own connections that
prove `private_channels`), and members send each item to every one of them.
**What that concedes, exactly:**

- **A channel GFS a member never connected to sees the member's IP address
  and publish timing — never its household identity, never the space.** It
  gets only the anonymous `POST /gfs/channels/publish-anon` (the opaque
  channel id, an epoch, the ciphertext and a writer-key signature), over a
  cookie-less session pinned to the listed address, after it proved
  possession of the listed key. Nothing identified ever goes there: no
  instance id, no household signature, no channel cert, no subscribe, no
  pairing, no `client_instances` row. Everything in the "Sign-off: a member
  publishes to GFSs it never connected to" section above applies to these
  targets as it does to a global space's listing targets.
- **It also gets a delegated admin's epoch notice.** A seed-holding
  admin's channel notice is anonymous (channel-key signed) and goes to every
  chosen server its grant names, so such a server also learns that some
  address announcing that channel's epochs holds the space seed — still
  never which household, and never the space.
- **A GFS the owner did not choose never hears of the channel** — no
  register, notice, unregister, grant or seat, even when the owner holds an
  active, capable connection to it (pinned by
  `tests/protocol/test_gfs_private_channel_multi_blind.py`).
- **Channel publishes are anonymous.** The channel writer key is handed to
  every v_90 writer, and the owner's channel notice pins it; a member
  holding it publishes anonymously to every chosen server. As for global
  spaces, a channel GFS has no per-household bans and limits for publishers
  (it keeps the per-IP, per-channel and per-key limits); receivers still
  enforce the space writer cert inside the ciphertext, and the owner
  revokes a writer by rotating. Older members publish nothing over the
  channel.
- **What it does not change:** seats (identified subscribes) are still taken
  only on servers a member household is registered on — the owner's
  `private_gfs` opt-in above; the owner still never subscribes to or
  publishes into its own channel; no private space with the option OFF ever
  touches a GFS.

### Sign-off: per-user routing on the app channel (§FIX-I2 relaxed, v_18)

`APP_SESSION` and `APP_MESSAGE` events may carry `to_user` (the target user's
username on the receiving household) and `from_user` (the initiator's
username) since capability v_18.  This is a bounded relaxation of the
§FIX-I2 rule that formerly prohibited any stable per-user identifier from
crossing household boundaries on the app channel.

The relaxation is justified by three constraints:

1. **Roster-gating.** Both `open_session` and `send_message` call
   `_assert_target_allowed`, which checks the caller's contact roster —
   the same block-aware pairing-scoped set as `/api/friends` and DMs.
   Targets outside that roster are rejected with `AppContactNotFoundError`
   (HTTP 403).
2. **Consensual relationship.** The roster is built from households that the
   local instance has explicitly paired with through the §11 QR handshake.
   Every person in it is already reachable via DM; surfacing their username
   on the app channel exposes nothing beyond what DMs already expose.
3. **Fallback for older peers.** Sub-v_18 peers receive the legacy
   household-addressed shape (no `to_user`/`from_user`); the receiver fans
   out to all local users as before — the §FIX-I2 posture is preserved for
   any peer that has not upgraded.

**This was an explicit §2 sign-off.**  Reviewers authorising a change that
widens the audience eligible for per-user routing beyond the pairing-scoped
roster (e.g. adding unauthenticated guest channels, GFS-relayed routing, or
any path that bypasses `_assert_target_allowed`) MUST treat it as a §2
principle change requiring a new sign-off.

### Sign-off: space membership is consent to play with its members' households (v_77)

**Signed off by the owner on 2026-10-31** (group play D7, PR #1259). The rule above
keeps per-user app routing to the pairing-scoped roster. Space tables
(v_77) widen the audience of a *group* table: in a space, a member with a
writing seat may sit at a table with members of households that aren't
paired with theirs (or with the table's host household), and their
households then exchange the game's verbs and messages and the table's
roster — seat number, display name, household name, the space user id and
the household's identity key — over the space's own transport (direct,
`SPACE_ROUTED` sealed end to end across a relay, or the link-joined relay
seat). Being in the space and pressing **Join** is the consent, the same
reasoning as Bazaar's "Ask the seller" (v_74).

The bounds that make it acceptable:

1. **Members only.** Only households holding a writer seat in the space
   ever hear of a table (followers, non-member relays and GFSs never; no
   global spaces). The table's host household decides who sits from its
   own copy of the space roster — a live writer seat, not banned.
2. **Nothing beyond the space.** What travels is what the space's member
   list already shows (names) plus the game; no address, no pairing, no
   new direct channel. Directed messages stay sealed to the target
   household's seat key, checked against the household's own identity key
   (its id is that key's fingerprint), so no hub can read them.
3. **Each household's own rules.** Personal and guardian blocks are
   enforced by each player's household (the hub is never told); a
   protected account sits only at a private space's table — with the
   people it already chats with there — and never above the app's age.

A change that lets a table reach anyone outside a space's writer seats, or
seats people without their own Join, is a §2 principle change needing a
new sign-off.

### Sign-off: Social Home Apps execute fetched third-party JavaScript

Social Home Apps (PR1 and later) represent an **explicit, bounded
exception** to the "no third-party trust" posture: an admin may install
an app bundle that originates from the `socialhome-apps` GitHub
releases and is therefore third-party code that runs on the
household's server. Three mitigations gate this before any code executes:

1. **sha256 pinning.** The catalog entry for every app includes a
   `sha256` hex digest. `AppService` downloads the bundle tarball and
   verifies the digest before touching the filesystem — a mismatch
   aborts with an error and the bundle is never unpacked.
2. **Path-traversal guard + apps-dir containment.** Bundle entries are
   unpacked only when their resolved path stays within
   `apps_path/<app_id>/<version>/` (the dedicated `apps_path`, default
   `<data_dir>/apps`). Any entry that would escape that directory is
   rejected and the whole install is rolled back.
3. **Sandboxed-iframe runtime (shipped in PR3).** App JavaScript is
   loaded into `<iframe sandbox="allow-scripts">`. The absence of
   `allow-same-origin` gives the frame an opaque origin so it cannot
   touch the parent's DOM, localStorage, cookies, or identity. A strict
   `Content-Security-Policy` (`connect-src 'none'`, `worker-src 'none'`,
   `frame-ancestors 'self'`, etc.) on every bundle response prevents
   app code from reaching the network. The host SPA validates
   `event.source === iframe.contentWindow` before processing postMessage
   frames (sandboxed iframes expose an opaque `"null"` origin so origin
   checking is bypassable — only the source reference identifies our
   iframe); the bridge is the only host interface and never exposes the
   bearer token — store reads/writes are proxied as per-user,
   server-scoped KV operations.
   The bundle is served via a signed-URL + HttpOnly path-scoped-cookie
   scheme so no credential leaks into the iframe via URL or header.

Reviewers authorising a change to `AppService` install flow, the
sandbox policy, or the postMessage bridge MUST treat any weakening of
these three mitigations as a §2-principle change requiring explicit
sign-off.

### Sign-off: the author's household fetches the links its members post

Link previews add an outbound request that is **not** a federation
envelope to a chosen peer: when a member writes a `text` post that contains
a web link, their own household fetches that page (and its `og:image`)
once, to build the preview card. This narrows "nothing leaves except
encrypted envelopes" to "…plus one fetch of a page a member chose to link,
made by that member's own household". What bounds it:

1. **Author-side only.** Only the household of the person who wrote the
   post fetches. The card travels inside the post (encrypted for a space
   post, like its text; inside the encrypted inner on the GFS relay) and
   receivers are forbidden from fetching — no reader's address ever
   reaches the linked site, and a post shown in many households causes one
   fetch, not one per reader (`tests/protocol/test_link_preview_receiver_no_fetch.py`,
   and the GFS payload-minimization test covers the card's fields).
2. **The site learns what any visitor tells it, no more.** One anonymous
   GET: no cookies, no `Authorization`, no `Referer`, a generic
   `User-Agent`; the household's public IP is the only thing disclosed, at
   the moment the member publishes the link.
3. **It cannot reach the household's LAN.** `socialhome/outbound_fetch.py`
   refuses every non-global address (with DNS pinned against rebinding,
   every redirect hop re-checked, ports 80 / 443 only), so the feature is
   not an SSRF path into Home Assistant, the router or cloud metadata.
4. **Opt-out at both levels.** The author can remove the card before
   posting (`no_link_preview`); the household admin can switch previews
   off entirely (`allow_link_preview`, default on), after which this
   household fetches nothing.

Any change that lets a *receiving* household fetch a preview, forwards a
member's cookies / identity with the request, or weakens the address guard
is a §2-principle change requiring a new sign-off.

### Sign-off: a GFS keeps signed delete certificates 30 days (v_66)

Owner sign-off 4, 2026-10-25. So that a public moment's delete reaches a
follower household that was away when it went out, the GFS keeps the
delete's **certificate** for 30 days and hands it to that household when it
reconnects (`POST /gfs/moments/delete_cert`, `moment_delete_certs`; see
[`protocol/momentum_public.md`](./protocol/momentum_public.md#late-deletes-delete-certificates-v_66)).
This is plaintext the GFS stores. What bounds it:

1. **Nothing it didn't already see.** A certificate names the author, the
   moment id, the author's household and the delete time, with that
   household's identity key and signature — **no content**. The sealed
   delete the GFS already relays shows it the same author, moment id and
   household in plaintext, and the time of the POST. A moment that was
   never public reaches no GFS at all when it is deleted.
2. **Self-verifying, so the GFS can't abuse it.** It is the mesh delete's
   own origin signature (no new key or format). The GFS checks it against
   the key the author's household registered with; every follower checks
   it again against the key it pinned when it followed. The GFS can only
   withhold a certificate, as it can withhold any delete — never forge,
   alter or retarget one.
3. **Bounded.** Kept 30 days, one row per (author, moment), only while
   someone follows that author there, ≤ 1 000 per author; pushed only to a
   household that follows the author, only what it could have missed.
4. **The certificate travels author → GFS → follower** like every
   public delete. Following an author's moments seats nobody in a shared
   space, so it opens no direct link (see "Households met through a GFS
   may connect directly", owner-approved 2026-11-28).

### Sign-off: "delete removes saved copies" is best effort (v_66)

Owner sign-off 3, 2026-10-25 (decision 6c). When an author deletes a moment,
every copy is removed — the follower's, and one a person saved past the
moment's expiry (decision 6b) — **as far as the delete can reach**:

* **30-day horizon.** The mesh keeps a delete queued 30 days per hop and a
  GFS keeps its certificate 30 days. A household away longer, or reachable
  only through a relay that dropped it, keeps its copy. A relay keeps at
  most 100 deletes of one origin per peer that long (more go in the ordinary
  ~10 h class, so a household flooding made-up deletes can't pin its peers'
  queues); our own are never capped. A certificate whose post to a GFS
  kept failing for a day, or across a restart of the author's household,
  is not kept there.
* **Reachable households only.** A household the author's household can no
  longer reach — unpaired, its GFS gone, banned — gets no delete. A
  household that ignores deletes (modified software) is outside what any
  protocol can enforce; a copy someone already has can be kept by them.
* **Save only where a delete can reach.** Saving is offered only for a
  housemate's moment, a mesh moment whose origin is a paired v_66+
  household, or a moment from a GFS that keeps delete certificates — never
  a friend-of-friend copy whose delete would depend on relays. A tombstone
  drops every save of the moment in the same transaction.
* **Saved copies go on unfollow / unpair.** When a person's last follow of
  an author goes, their saves of that author's moments go; when this
  household unpairs a household, every save of a moment from it goes — that
  household's later deletes could no longer reach the copy.

Any change that extends a copy's life past what a delete can reach, keeps
certificates longer than 30 days, or puts content into a certificate is a
§2-principle change requiring a new sign-off.

### Sign-off: a relay learns that its neighbour reacted to a moment (v_67)

Owner decision 9, sign-off 2, 2026-10-25. So that a reaction from a
household two or three hops away reaches the moment's author, it travels
back along the path the moment came, hop by hop
([`protocol/momentum.md`](./protocol/momentum.md#routed-reactions-v_67)).
What each household on the way learns, and what it doesn't:

1. **A relay learns that its direct neighbour — or that neighbour's part of
   the mesh — reacted to moment M.** It handed M to that neighbour itself,
   and gets a `MOMENT_REACTION_ROUTED` back from it. It does **not** learn
   who reacted, with which emoji, or whether it is an add or a removal: the
   reaction is sealed end to end to the origin's key-wrap key and padded to
   one size. It cannot tell its neighbour's own reaction from one further
   out.
2. **No household learns any non-adjacent part of the pairing graph.** A
   return token names only the household the relay got the moment from,
   is readable only by the relay that minted it, and only when handed back
   by the neighbour it was minted for. A reactor holds its neighbours'
   tokens as opaque bytes; the origin sees only the neighbour that
   delivered and the reactor's household, which signs the reaction. Since
   #1178 F13 a reactor keeps up to three routes (the first copies of the
   moment from three distinct neighbours) and sends each reaction, sealed
   once, along two of them picked afresh per reaction, so a neighbour — or
   a relay further on — that drops reactions can't silence it: the relays
   on every path used learn item 1, and the origin may see one reaction
   delivered by two of its neighbours (and that household's reactions by
   up to three) — so it learns the reactor's household is within two
   relays of each of them. Relays on different paths that collude can link
   the two copies of one reaction (the same ciphertext) — the same kind of
   fact again: that their neighbours' parts of the mesh share a reactor
   household, never who, with what, or the households in between.
3. **The origin learns the reactor's household and user id** — as it does
   for a paired reactor today — and nothing about the path. It decides on
   the signed reaction alone (its own key, the reactor's key, the moment).
4. **No new key, no stored state on relays.** The seal reuses the static
   key-wrap key, the tokens a key derived from the existing routing secret;
   relays keep only short-lived rate counters.
5. **Never for a protected account; never through a GFS on the mesh
   route.** A `no_relay` moment carries no key-wrap key and its origin
   refuses routed reactions; a moment that came through a GFS has no mesh
   route — its reactions go back through that GFS instead, under the
   separate sign-off below (v_68).
6. **Never around a per-pair hide list.** A reaction is routed only toward
   an origin household this one is not paired with. When the origin is a
   confirmed peer — even one whose author is not on the roster yet — the
   direct path is used and a person hidden from that household reaches it
   by neither path ([`protocol/pairing.md`](./protocol/pairing.md)).

Anything that lets a relay read the reaction or lets a token name more than
one neighbour is a §2-principle change requiring a new sign-off.

### Sign-off: a GFS learns that a follower household reacted to an author (v_68)

Owner decision 9, sign-off 1, 2026-10-25. So that a reaction to a public
moment that came through a GFS reaches its author, the follower household
posts it to that GFS, which pushes it to the author's household
([`protocol/momentum_public.md`](./protocol/momentum_public.md#reactions-through-the-gfs-v_68)).
What the GFS learns, and what it doesn't:

1. **The GFS learns that follower household F sent author A's household a
   reaction or a removal, and when and how often.** It already knows F
   follows A (the follow graph) and authenticates F's post. It is **not
   told** which person reacted, with which emoji, to which moment, or
   whether it was an add or a removal: the reaction is signed by F's
   household, padded to one size and sealed end to end to A's household
   key-wrap key; the post carries exactly `{instance_id, sealed}` and the
   GFS refuses anything else.

   **Residual — timing.** The GFS can still *guess* from timing what it is
   not told. It knows each public moment of A's it pushed to F, and when: a
   post soon after one push, or while A has only one live moment, points at
   that moment; two posts in quick succession hint at an add and its
   removal (or a change of emoji). The 3 s coalescing per (moment, person)
   blunts the last, not the first. No moment id, person or emoji ever
   reaches it — only the inference its own push log allows.
2. **Nothing new about A or F reaches anyone else.** The frame goes to A's
   household only; `from_instance` is F, which the GFS authenticated and A
   learns from the signed reaction anyway. The GFS tells F nothing back —
   not whether A was online, reached on another node or queued.
3. **F posts to the GFS the moment came on and nowhere else; A answers
   nothing.** A moment reaction seats nobody in a shared space, so it opens
   no direct link (see "Households met through a GFS may connect directly",
   owner-approved 2026-11-28).
4. **The author decides on the signed reaction alone** — the same checks as
   a routed reaction, plus: the household the GFS authenticated is the
   reactor's own, and the moment is public. The GFS can withhold or delay a
   reaction, as it can any moment; it can't forge, alter or replay one
   past those checks.
5. **No new key.** The seal reuses the author household's existing static
   key-wrap key, named inside its signed, encrypted moments; the follower
   keeps it next to the identity key it already pins for that author.

Anything that lets the GFS read who reacted, with what, or to which moment
(rather than guess it from timing, item 1), or that delivers a reaction to
anyone but the author's household, is a §2-principle change requiring a new
sign-off.

### Decision: everyone sees the full reaction count — totals only (v_69)

Owner decision 10, 2026-10-25 (the owner was told: counts are totals only —
never who reacted — sent at checkpoints, only on change). Only a moment's
author household holds every reaction to it, so it re-broadcasts the
totals over the mesh and through the GFSs its public moments go to
([`protocol/momentum.md`](./protocol/momentum.md#reaction-totals-v_69),
[`protocol/momentum_public.md`](./protocol/momentum_public.md#reaction-totals-through-the-gfs-v_69)).
What this tells whom:

1. **Holders learn totals, including reactions from audiences they can't
   see.** A household holding the moment learns how many people reacted
   with which emoji (the 8 most used, and the total) — counting reactions
   from people it doesn't know: the mesh learns how much GFS followers
   reacted, and GFS followers how much the author's paired households did.
   Never who, never which household. Encrypted on every hop (hop-encrypted
   on the mesh, sealed under the moment's item key through a GFS).
2. **Residual — a small count plus timing can hint at who.** A total of 1,
   or a change of 1 between two checkpoints, combined with what a household
   already knows (who it showed the moment to, when someone said they
   liked it) can point at a person. Fixed checkpoints (+10 min, +6 h /
   +3 h, +3 d / +24 h), never per reaction, blunt the timing; they don't
   remove it for a moment with very few reactions.
3. **Residual — the GFS learns that totals changed.** It reads no count: it
   pushes an opaque envelope of fixed fields, its sealed body padded to one
   fixed size, so not even the length differs between one reaction and a
   million, or one emoji and eight. It does learn that moment M has at
   least one reaction and its totals changed before checkpoint *k* — an
   update arrived — and so, over a moment's life, roughly whether it drew
   reactions early or late. It is not told how many, which emoji, or from
   whom.
4. **Mesh totals go to paired v_69 households, kept only where the moment
   is.** The author's household sends them to every confirmed v_69 peer,
   and a relay to every v_69 peer of its own — the audience a create
   reaches, plus any household paired since the moment was made. Only a
   household that holds the moment (or relayed its create) keeps or relays
   them; one that doesn't drops them, but can read that one update — the
   moment's id, author and totals, never who reacted. The same hide list,
   guardian blocks and relay policy apply as to the moment; a protected
   account's totals go to paired households only and are never relayed; a
   GFS pushes them only to followers that are connected and asked for
   them, and never queues them.
5. **No new key.** The mesh totals are signed with the author household's
   existing identity key (a new `moment-counts:v1:` domain); the GFS totals
   ride the existing moment envelope and key.

Anything that sends who reacted, sends totals per reaction rather than at
checkpoints, or lets the GFS read a count is a §2-principle change requiring
a new sign-off.

### Sign-off needed: a global space's listing carries its owner's public keys (v_84)

A global space in "ask to join" (or open) mode can now be asked through
the GFS that lists it, by a household that never paired with its host
([discovery](protocol/discovery.md#ask-to-join-through-the-gfs-v_84)). To
seal the request, that household needs the host's identity key and key-wrap
key. The owner puts them **on its own public listing** (`join_contact`),
signed with the space authority key, only for a space it lists on a GFS and
that takes requests. The household reads them from the directory it already
polls — nobody asks the GFS for anything, so the GFS keeps no record of who
wants which space.

What this relaxes: the owner household's **public** identity and key-wrap
keys appear on the public listing of a space the owner chose to list (until
now they reached a stranger only through an invite link the owner minted).
They are public keys: they name no address, reveal no person and let nobody
read anything; the owner's instance id, which the identity key derives, was
already on the listing.

What it does not relax: the GFS reads nothing it relays (the request is
sealed to the host; the outer shape names only the recipient); the host
decides every request; households met through a GFS still never learn each
other's address; a request's bytes never name the applicant outside the
seal.

**The first-contact trust that remains, stated plainly.** The space
authority key — and, through the contact it signed, the owner household's
identity key — a household pins come from the first GFS that listed the
space to it: trust on first use, as for a follower's first pin of that key.
A GFS that lies on that first contact can list an authority and a contact
of its own, and the household's request is then sealed to that GFS's key:
it would learn that request (the person's id, names and message — not a
password, a location or any space content). Once a household pinned them,
no GFS can swap the keys: a new authority key is taken only with a v_44
cert signed by the pinned owner key at a higher epoch (the GFS's own
counters move nothing), a new contact must be signed by the pinned
authority key and be newer than any contact the pin ever took (and not
future-dated), and the pin lives apart
from the display cache, so withholding a listing until it is purged does
not reset it. Two GFSs listing a space under different authorities make the
space unaskable from that household rather than picking one. A household
that wants no first-contact trust asks with an invite link instead.

**Known denial levers.** Any one GFS a household uses can stop that
household asking a space through the GFS, two ways:

- *Listing the space under another authority key* is a **conflict**: it
  fails closed and stays — a purge of the listing does not clear it, since
  that would re-open the first-contact trust it guards.
- *Dropping the contact* from the listing just leaves nothing to ask
  through **while** it is missing; the pin and the newest `issued_at` it
  took stay, and the owner's next contact (newer than that) is taken again.

Either way the GFS can stop a request, never read or redirect one. The way
out does not depend on the GFS: once the household is paired with the
space's owner household it asks over the pairing (the pin is not
consulted), and the space's people can always invite it with a link.

**What the pin cannot follow.** The owner household key is the root: the
protocol has no way to change it today (an ownership transfer moves a
space between people *of* the owner household; a household identity key is
permanent), so a contact naming another owner key is a conflict, not a
change to follow. Should owner-household changes ever exist, they need an
owner-signed chain here first.

The GFS can still try to tell which household sent a sealed blob by its
network address and timing, as for every envelope it relays (see the
link-joined pair sign-off above) — the lookup that would have told it
directly is gone.

### Sign-off: members know who follows (v_96)

**Signed off by the owner on 2026-11-23** (revised the same day: followers
take the members' path, owner decision "avoid having followers use a
completely different path"). Until v_96 a household could follow a public
or global space two ways: as a GFS subscriber the host never saw (the GFS
held the subscription), or through a follower invite link with a real seat.
v_96 makes it one seat on every path: **a follower is a member with the
read-only `subscriber` role** — auto-approved while the space has
`allow_subscribers` on (ban, age gate and the local-community edge rule
still apply), on the same roster, reached the same way, and a global space's
content reaches members and followers alike over the space's opaque channel
([`protocol/spaces.md`](./protocol/spaces.md#followers-v_96)). What that
concedes, exactly:

1. **Every household of the space knows who follows.** The host, the
   admins, the members and the other followers hold follower seats like
   any seat: the follower household's id, its following users and their
   role. Until v_96 a GFS follower was unknown to the host and to members.
   The app may show them grouped as "Followers".
2. **A follower learns the roster.** A follower that came through a GFS
   gets the roster in its seat ACK and the live gossip, exactly as a
   link-joined member does: member and follower household ids and names.
   It also gets the host's member directory like a member household (same
   path): every seated household's signed card — its key-wrap key and its
   one GFS mailbox (GFS URL, mailbox id, mailbox key) — so its traffic and
   the traffic to it ride the mailboxes, never the instance-addressed relay
   (the GFS sees neither household's instance id). A card is keys and an
   address, never a right. (Owner sign-off 2026-11-25.)
3. **The owner publishes into its own channel** (relaxes the v_51 rule that
   the owner never publishes there). It sends its own household's items,
   moderation outcomes and items whose author could not reach the channel,
   anonymously like any member, into every channel of the space — global
   spaces and private spaces with `private_gfs` on alike. A GFS can link
   channel and space by the owner's IP and timing; it already could, by the
   link-pair residual above.
4. **The follower TOFU re-pin exception is removed.** There is no
   follow-only mirror any more, so no household ever takes an authority pin
   from a GFS listing; the v_44 owner certificate is the only way a pin
   moves.

What does not change: a follower writes only comments and reactions, only
through a signed `reader` cert and only while the space allows them, and it
receives none of the member-only data (zones, location, chat, proposals,
sync pages) the existing role checks keep from it; the GFS reads nothing it
relays and still cannot forge an item; the follower set it sees is the
channel's seats (the channel carries no space id on the wire); households
met through a GFS connect directly only as the 2026-11-28 sign-off below
allows (seated together in a shared space); non-member households on the
mesh still see only `SPACE_ROUTED` ciphertext. Anything that lets a
follower write more, or read member-only data, is a §2-principle change
needing a new sign-off.
### Sign-off: a GFS learns a listed space's member and follower counts (signed off 2026-11-23)

A global space's listing carries `member_count` (members — never followers)
and `follower_count` (live follower seats) inside the owner-signed publish
body, sent only to a GFS that proved the signed `listing_counts` capability.
Each GFS listing the space therefore learns the **exact** counts, and serves
them on its public pages and directory, so anyone reading the directory
learns them too. The owner decided this (2026-11-23): a count is listing
metadata, like the space's name, and a directory showing 0 for every space
was the bug. The counts name nobody, are bounded (`0..10 000 000`, re-checked
by every receiver) and a count change is re-published at most once per
5 minutes per space. The owner's signature covers them on the way **to** the
GFS, so a relay or another registered household cannot alter them; it is
not served onward, so a GFS **can misreport** them to its readers — exactly
as it could misreport the space's name. Readers treat them as the GFS's
word. Since v_96 a follower holds a roster seat on every path (a GFS
follower too), so `follower_count` counts every live follower seat.
Paired households get the same two numbers in the
`SPACE_DIRECTORY_SYNC` snapshot.

### Sign-off: a GFS moderator's space ban only delists the space (v_96)

**Owner sign-off 2026-11-26.** The GFS is content-blind: since v_96 a
global space's content reaches it only through the space's opaque channel,
and the GFS can't tell which channel belongs to which space — that is the
point of the channel. A GFS moderator's space ban (and
`auto_accept_spaces = false`) therefore removes the space from that GFS's
listing and refuses its `join_contact`. It cannot stop the space's channel
or the channel's media. The GFS's lever against abusive content is the
household (mailbox / connection) ban and the per-channel limits, not the
space. Rejected: an admin "drop channel" action fed by a seat holder's
report naming the channel id — the owner mints an unrelated channel at its
next authority rotation or heal, so a drop is undone at once unless the GFS
kept a per-channel registrant identity it deliberately doesn't keep, and
every report would leave the GFS a stored channel ↔ space link.

### Sign-off: space items on the channel ring (v_97, owner-approved 2026-11-27)

**Owner-approved 2026-11-27** (design `channel-items-design`: sign-offs 1–4
with Q1–Q8, sign-offs 5–7 with F1–F8). Since v_97 every space change is one
sealed space item ([`protocol/space-items.md`](./protocol/space-items.md)):
a GFS space carries all of them on its opaque channel, and each channel
keeps a ring at the GFS from which households pull what they missed. What
that concedes, exactly:

1. **A location pin rides the channel too** — as ciphertext under the space
   content key, padded like every item, never readable by the GFS. The GFS
   sees that an `ephemeral` item went by (a 15-minute ring class), which a
   location pin and its 15-minute keepalive are. "People's locations are
   never shared by design" still holds: the pin goes only to the space's
   members (followers included, as members), as before; the GFS gains no
   location, only the item's size bucket and timing.
2. **Joining a GFS space needs a GFS registration.** A household must be
   registered on at least one of the space's listed GFSs before it joins
   (consent up front in the join dialog: "Connect and join" / "Ask an
   admin" / "Cancel" — Cancel sends nothing). This replaces "a member can
   decline to connect to the GFS" for GFS spaces; mesh spaces need no GFS.
3. **The owner takes a channel seat** in a GFS space, like every member
   (until v_97 it only published). The GFS learns one more seated household
   for the channel — the owner's — which it could already link by IP and
   timing (sign-off "members know who follows", item 3).
4. **The ring class and the 2 KiB bucket are visible to the GFS.** A
   publish says `durable` or `ephemeral`, and the smallest buckets are now
   1 KiB and 2 KiB, so the GFS learns which items are short-lived and that
   small items are small. It learns no item type and no content.
5. **The GFS learns who is watching, and when households fetch.** A
   household tells the GFS which channels it is watching (a person has the
   space open, plus 2 minutes) and fetches from the ring when a space is
   opened. The GFS therefore learns, per seated household and channel,
   viewing periods and fetch times — not which person, and still not which
   space the channel is. The host's household always watches.
6. **A mention note reveals its timing.** An item that mentions people in
   another household also goes to that household's mailbox at once
   (`SPACE_MENTION_NOTE`, the item's ciphertext): the GFS sees a mailbox
   envelope at the moment of a channel publish, so it can link "this channel
   item mentioned someone behind this mailbox". It never sees who or what.
7. **The ring keeps ciphertext for up to 24 h** (15 min for ephemeral
   items), one copy per channel (not per seat), bounded per channel and per
   server (8 GiB). The owner signed off 64 MiB / 32 768 items per channel;
   the later owner instruction to size every limit for an active
   10 000-seat space (2026-11-27) raised the shipped defaults to 256 MiB /
   131 072 items per channel (`ChannelRingConfig`; still 24 h at most,
   oldest dropped first) — flagged for a fresh sign-off in the PR. Until v_97 a GFS queued a copy per
   offline seat for 24 h; it now keeps one per channel for everyone.

What does not change: the GFS reads nothing it relays and cannot forge an
item (author signature + writer cert inside the ciphertext, or the space
authority signature for a removal); host statements never ride the
channel — they stay on the per-household guaranteed path; the channel
carries no space id;
non-member households on the mesh still see only `SPACE_ROUTED`
ciphertext; no delivery depends on a role. Anything that lets the GFS read
an item, keep it longer, or link a channel to a space is a new §2 change.

### Mailbox tickets hide a household among its epoch's households

Creating a GFS mailbox spends an anonymous Privacy Pass ticket the
household fetched over its identified channel
([gfs-relay.md](protocol/gfs-relay.md#mailbox-registration-tickets)). The
GFS can't tie a ticket to the fetch, but a ticket only hides its household
among the households that fetched tickets under the **same issuer key in
that epoch**. On a small GFS that set is small — with five active
households a ticket narrows to one of five. That is a property of set size,
not a leak in the design. What grows it: a longer epoch (30 days by
default; households refuse anything under 7) and more households on the
GFS. What keeps the set honest: the household takes a key only when an
anonymous read of `/gfs/info` shows the same one, and at most one new key
per epoch. So a GFS can't single a household out through its identified
session. A GFS that recognises the household's **address** still can: it
can show that address its own key in both views from first contact and
keep it (the stated IP limit). A cross-check outside the GFS — a key id
compared among paired households — was considered and **not built**
(v_88, keep it simple): it would add a federation field and a version bump
for a residual only a GFS that recognises the household's IP can use. Key
consistency stays the anonymous cross-read plus the one-key-per-epoch pin,
which is now persisted per GFS, so a restart cannot reset it; tickets refill
on a GFS connect when the cache is empty.

### No random delays for GFS unlinkability

Owner decision 2026-11-09. A household's identified GFS socket and its
anonymous mailbox (register, claim socket, tickets) come from the **same
IP**. A GFS that logs IPs can therefore tell which household owns which
mailbox, whatever the timing. Random jitter, waits and quiet windows would
only be expensive cover for a gap the IP already leaves open, so there are
none: a mint publishes its card at once, a claim connects at once, tickets
are fetched when needed.

What holds instead:

- the GFS never sees content, space ids or instance ids for mailbox
  traffic (frames carry a mailbox id and a sealed body);
- the GFS stores no mailbox ↔ household link (`gfs_mailboxes` holds the
  key and two day-rounded timestamps, nothing else);
- the project's GFS does not log IPs.

The future path to real unlinkability is **Oblivious HTTP** (RFC 9458)
through a third-party relay, so the GFS never sees the household's IP on
mailbox traffic. Not built.

**The rule:** don't add jitter, waits or quiet windows as a privacy
measure. A review finding a "timing link" between a household's
identified and anonymous GFS traffic is answered by pointing here. Delays
for load or retries (sweep cadence, backoff) are fine.

## No third-party fetches from user content

Viewing content never makes the viewer's browser contact a host the
author picked. An external picture embedded in a post, a page, a space's
about text or an event works as a tracking pixel: the image host learns
every viewer's IP address and the moment they looked — and through
federation that reaches readers in other households, who never chose to
trust that host. Owner decision (2026-10-05): **external images in user
content are blocked entirely.**

1. **Only local pictures render.** A picture shows only when it is this
   household's own media (`api/…` — an upload, a space cover, a profile
   picture). Federated media fields are cut to that shape on receipt
   (`domain/media_constraints.local_media_ref`), and the local
   create / edit paths refuse the same thing up front — a highlight frame,
   moment, post / comment, Bazaar listing, event cover or page cover whose
   media is not a local upload is `422 INVALID_MEDIA_URL`
   (`require_local_media_ref`), so what the author's household accepts is
   exactly what every receiver keeps; the Pages markdown
   renderer turns an external `http(s)` image into a plain link the reader
   may choose to open, and drops any other source
   (`client/src/utils/markdown.ts`); the post renderer has no image
   grammar at all (`client/src/components/markdown.ts`).
2. **The browser enforces it.** The SPA's `img-src` is
   `'self' data: blob:` — no `https:`, no host (`socialhome/csp.py`), so a
   path that slips past the renderers still loads nothing remote.
   App icons render only as inline `data:image/…`; the GFS Momentum
   directory shows only pictures our backend mirrors from the GFS.
3. **Links stay links.** A followed link opens in a new tab with
   `rel="noopener noreferrer"` — a click is the reader's own choice, and
   it sends no `Referer`.

The same holds for the app's own assets: **fonts are self-hosted.** The
SPA bundles Manrope, Fraunces, JetBrains Mono and Nunito
(`client/src/styles/fonts.css`) and the GFS public pages serve Manrope +
Fraunces from their own `/static/fonts/`; until 2026-10 they came from
Google Fonts, which told Google every viewer's IP address and user agent
on every page load and left LAN-only installs without their fonts. Both
CSPs are `font-src 'self'` with no font host, and
`client/scripts/fonts-check.js` (CI) fails if a font CDN shows up in a
built bundle.

Re-admitting any remote image source — a host in `img-src`, an external
`<img>` in a renderer, a federated field that may carry a remote URL — is
a §2-principle change requiring explicit sign-off. (The author-side link
preview fetch above is the one sanctioned outbound fetch tied to content,
and it runs on the author's household, never in a reader's browser.)

## A media reference is a capability

Every read of a post, comment, cover, chat message, moment, highlight
frame, listing, page or task attachment signs its `api/media/<file>`
references again for that write's audience. So whoever may *write* a
reference decides who may *fetch* the file — and a file name alone must
never be enough. A person may name a stored file only when they can open
it today: nobody references it yet (their own fresh upload), or at least
one row that does is theirs to see. A private gallery album's file only
its uploader may name (privacy follows the upload, gallery D7). A
household's own rows (its feed, personal calendar, pages and albums) open
a file to its own people only, never to a remote space member. A reviewed
item opens a file for its submitter alone, and only when no other row and
no other person's item names it: their own fresh upload, or — for someone
from another household — the copy their household delivered (an `sd-`
name), never an unreferenced file of ours. It counts while pending and
while its approval publishes it (approved, inside its review window).
One guard
checks it at every local write sink (`services/media_ref_guard.py`); a
refusal answers like a malformed reference, so it tells nobody that a
file exists.

### Sign-off needed: trusted households fill in a space's hashed files (v_86)

Until v_86 a household took a space file only from the household that
delivered its row, or — to fill a file that never arrived — from the
space's owner household alone (#1311). v_86 lets more households
**fill a missing file**: the row's author household, and any **trusted**
household — the host, a delegated admin, or a household holding a live
`admin` or `moderator` seat (content authority).

Why this is safe: the bytes are stored only under the content name derived
from their declared SHA-256 and the space, and checked against that hash
before they land; an existing file is never replaced. A helper fills a file
whose hash the receiver's own row already lists (v_85) — or, for a row not
here (yet), the bytes land unshown under that hash's name and are swept
after 24 h unless a row arrives that lists it (and a name a held row
already shows is filled from such a blob only by a trusted household). A helper can therefore deliver a
picture, never change, plant or hide one. Nothing else moves:

- **Rows** of other people still come only from the host or a delegated
  admin; a trusted helper sends files only.
- **Unhashed (legacy) files** keep the owner-only fill.
- **Non-members never get space bytes:** helpers send only to households
  holding a writer (member) seat in their roster mirror
  (`SpaceWriterHouseholds.may_receive`), sealed like every space envelope.
- A plain member household fills nobody else's file.

What it relaxes: an admin or moderator household now sends a member's
space files to another member household that asked it to replay the space — it already
holds them as a member and could show them to its own people; the
receiving household is a member that may see them too. Who is trusted is
read from the receiver's own roster mirror, the same one every other
content-authority rule uses (members are equal on every path). See
[media](protocol/media.md#who-fills-a-hashed-file-v_86).

**Signed off by the owner on 2026-11-11 (v_92).** Whoever serves a member's
catch-up or a missing file learns which items that member household asked
for: the host, or — while the host is away — an owner / admin / moderator
household. That is the same as ordinary sync; it stays inside the space's
members and never reaches the GFS. What is specific to helpers:

- **Only content-authority households** (a live `owner` / `admin` /
  `moderator` seat in the member's roster mirror, at v_92), and **only while
  the host is away** — a round's sync request left unanswered (120 s) or the
  send to the host failed, until any verified event from the household
  acting as host (the owner, or the delegated admin that invited us).
- **Only their own people's rows plus hash-checked files:** a helper replays
  its own people's rows (at most 30 days back); another person's file leaves
  it only as one asked-for file whose bytes hash to the content name the
  member's row shows (`SPACE_MEDIA_WANTED`; the v_86 hash checks still apply
  on arrival), and only to households holding a member seat.

See [sync](protocol/sync.md#host-offline-trusted-helpers-v_92) and
[media](protocol/media.md#older-files-on-view--space_media_wanted-v_92).

## Plaintext locally, encrypted on the wire

Local SQLite stores plaintext rows — that is your data, on your disk,
in your house. Federation envelopes are encrypted because the network
is not your house. DM end-to-end encryption is **transport-only**: the
local DB stores plaintext like every other surface, but federation
envelopes carrying DMs are encrypted such that no relay or GFS can
read them.

The same rule applies to **space content**. A household that isn't a
member of a space — but happens to be on the federation mesh between
the host and a remote member — is acting as a routing relay. It MUST
NOT be able to read any space content (posts, comments, reactions,
calendar events, location pins, …). Two layers enforce this:

1. **Direct delivery never reaches non-members.**
   `broadcast_to_space_members` targets `space_instances` (households
   with at least one member of the space), never arbitrary paired
   peers. Sending a `SPACE_*` event to a non-member household is a
   bug, not an optimization.
2. **Mesh-routed delivery seals end-to-end.** When a path between
   members crosses a non-member relay, the inner payload is wrapped
   with `SPACE_ROUTED` and sealed under the target's ephemeral
   X25519 public key (see `socialhome/federation/routed_crypto.py`).
   The relay sees the routing metadata but can't derive the shared
   secret — it holds neither ephemeral private half.

The per-space content key the recipient uses to decrypt is itself
delivered through the §D1b invite/redeem envelope (encrypted between
the host and the joining instance) — never to a routing relay.
Removed members lose access on the next epoch rotation (forward
secrecy). Once a member receives content, they store it plaintext
locally, same shape as every other surface.

## Spec is the source of truth, code wins on disagreement

`spec_work.md` is the canonical specification. When code and spec
disagree, fix the code. When the architecture moves the goalposts
during implementation, fix the spec. This rule is mirrored in
`CLAUDE.md` and `AGENTS.md`; doc files (the ones you're reading) are
forward-derived from code with `§NN` backlinks to the spec.

## GPS truncation (§4 dimension)

Latitude and longitude are truncated to **4 decimal places** before
any storage or transmission. `round(float(lat), 4)` — never store raw
device precision, never cap-at-runtime-but-store-precise. Applied
uniformly: presence updates, space zones, household zones, household
location, public-space discovery rows, a local community's centre. (A
join to a local community is coarser still: the joiner's home rounded to
2 decimals, ~1 km. So is the household home a paired household gets: the
centre of a ~3 km grid cell, below.)

## People's locations are never shared by design

**Owner decision (2026-10-19).** A person's or a household's location
leaves the household only toward a specific paired household its people
trust, under a per-pair switch they control: the per-pair `share_home`
home location — on by default for a new pair, pre-set from the
household's `share_home_default` and shown on the pairing dialog before
anything is sent — and live presence location shared with a peer. Every
sender honours that switch, the pairing code and the scanner's
peer-accept included ([`protocol/pairing.md`](./protocol/pairing.md#home-sharing-is-chosen-before-the-handshake)).
Never via a GFS, never as a side effect of joining a space. The one other
place a household's location travels is a join to a local community, below:
coarse (~1 km), with the person's explicit consent, to that space's host only.
A person may also share their live location in a space they hold a seat in,
under their own per-space switch: off by default, offered only where the
space's admins turned the map on, GPS rounded to 4 dp (or only the zone's
name in `zone_only`). That pin reaches everyone seated in the space (members
and followers alike; owner-approved 2026-11-27: a follower is a limited
member but still a member). The switch says so, with the follower count. A
follower never shares a pin of its own. The pin travels sealed to the seated
households only: never readable by a GFS, never to a household with nobody
seated. Every other federation payload is location-free.

**The household home reaches a paired household only as an area
(owner decision 2026-11-20).** What `share_home` sends is the centre of
the ~3 km grid cell the home lies in (`coarse_home_for_peer`,
[`protocol/home-location.md`](./protocol/home-location.md#precision-the-household-keeps-4-dp-a-paired-household-gets-3-km)),
never the 4 dp house: a fixed grid, so sending it again tells nothing
more; at most ~2.4 km from the real home. The receiver coarsens again
and stores nothing finer (a household on an older release still sends
4 dp). The household keeps its own home at 4 dp. DM location messages,
space map pins, zones and place pins are unchanged — a person chooses
each of those on purpose.

Space locations are not people's locations, and still stay minimal.

### A public local community: its centre stays on the host, a joiner sends ~1 km with the join

**Owner decision (2026-10-19, signed off).** A `public` space may be a
*local community* — bound to a centre and a radius, joinable only by
households whose home lies inside
([`protocol/local-communities.md`](./protocol/local-communities.md)).

- **The centre never leaves the hosting household.** It is usually
  somebody's street. Only the host's own people see it (Settings › Location,
  the About page on the host); the create dialog never reads the device
  position and offers the household's own home only as an explicit shortcut.
  A paired household learns "local community, within X km" — no centre, no
  verdict (`SPACE_DIRECTORY_SYNC`, v_59). Member households never receive the
  area; a public space is never on a GFS.
- **A joiner sends its household's home rounded to ~1 km with the join —
  only with consent, only to the host.** Every join to a local community
  (open join, request, follow, invite accept, invite-link redeem — paired,
  over the mesh, or through a GFS relay) carries `join_location`: the home
  rounded to **2 decimals** (about 1.1 km — a part of town, never a house or
  a street), after the SPA asked: "To check you live in the area, your
  approximate location (about 1 km) is sent to *host* with this request."
  It rides inside the join's own encrypted payload (sealed end to end over a
  mesh relay via SPACE_ROUTED, inside the §D2b sealed body over a GFS — never
  readable by a relay or a GFS), is never forwarded, and is **not stored**:
  the host keeps only the verdict on a pending request (inside / edge). The
  per-pair `share_home` is not used for joining.
- **Only coarse answers, never a distance.** The host decides for the whole
  ~1 km cell: clearly inside → the join proceeds; clearly outside →
  `OUTSIDE_AREA`; **near the edge → always an admin's decision** — a pending
  request even in an open space, answered to the person exactly like any
  request. So moving a home and asking again learns nothing finer than which
  cells are inside. The host's admins see "Near the edge"; approving seats
  the person.
- **What it concedes:** the host learns a joining household's home to about
  1 km, once per join the person agreed to; and a person can learn, per
  ~1 km cell, inside / outside / near the edge. Joins are budgeted as spam
  control (10 per person, 20 per remote household, per community per UTC
  day).

### A global space may carry a place pin — for sorting only

- The owner or an admin may pin a `global` space to a place (a town, a
  club house): Settings › Location, or the create dialog. **Never defaulted
  to the household's home** — the picker has no "use our home" shortcut,
  and both say the place is shown to everyone who can find the space.
- The pin is the space's own published listing metadata, exactly like its
  name and description: it rides the owner's signed publish body to the
  GFSs that list it (only to one advertising the signed `place_pin`
  capability) and is served on their public directory. The GFS can read
  it, as it reads the name — it is not a person's location.
- **The viewer's location goes nowhere.** Discover › Global sorts by the
  distance from the viewer's own household home, computed in the browser
  ("about 3 km away", rounded).
- **An optional radius hint** ("best for people within 10 km") rides with
  the pin, in the same signed listing metadata. The viewer's browser
  compares it with the distance from its own home ("Within the area" /
  "about 12 km away · outside the suggested 10 km", a "Near me" filter) —
  still nothing about the viewer is sent anywhere.
- **Joining never checks it** — neither the pin nor the hint. A join request
  or a follow works as for any global space; the About page says "You're
  expected to follow this space's rules."
- A `public` (non-local) space has no pin: its location is its local
  community's area or nothing.

## One initial migration

v1 ships exactly one schema file: `socialhome/migrations/0001_initial.sql`.
The spec's 33 numbered migrations were collapsed because there is no
migration history to preserve before v1. New schema work after v1
follows the standard `0002_*.sql` pattern.

## Layered architecture

Strict four-layer separation: **domain → repository → service → API**.
Routes are thin `BaseView` subclasses. Services depend on
`Abstract*Repo` Protocols, never on `Sqlite*Repo` concretes. SQL never
appears in services or routes — only in repositories. Domain objects
are pure dataclasses (`@dataclass(slots=True, frozen=True)`) with
behaviour as pure methods.

## Always async

All I/O is `async def`. `time.sleep()` is banned in favour of
`asyncio.sleep()`. Blocking I/O goes through `run_in_executor`. Long-
running schedulers follow the `_stop: asyncio.Event` lifecycle from
`infrastructure/replay_cache_scheduler.py`; the `_running: bool` flag
pattern is gone.

## Spec references

- §2 (design principles)
- §4 (architecture) — for "households first" topology
- §11 (instance pairing) — for the no-third-party-trust posture
- §24.11 (inbound validation pipeline) — for "fail closed on crypto"
- §25.8 / §25.8.21 (post-quantum migration + encryption-first)

### Sign-off: households met through a GFS may connect directly (owner-approved 2026-11-28)

**PRINCIPLE CHANGE.** Until 2026-11-28 households that met only through a
GFS (a seat from an invite link or the space directory,
`InstanceSource.SPACE_SESSION`) never talked directly: every byte between
them went through the GFS relay, and neither learned the other's IP
address. The owner changed that for feature parity with paired households:

- **Standard behaviour, no setting.** Two households seated together in a
  shared space — members, moderators, admins, the owner and followers
  alike — may open a direct WebRTC link (the federation PeerConnection,
  `fed-v1` + `fed-media-v1`). **Both see each other's IP address** (and
  whatever TURN relays, if a TURN server is configured).
- **Signalling through the GFS, sealed.** The offer, answer and ICE
  candidates are ordinary federation events (`FEDERATION_RTC_*`), signed and
  encrypted under the pair's session keys and carried by the GFS relay like
  any other event between the two. The GFS sees that two of its households
  exchanged a few envelopes — what it already sees of their traffic — and
  never the SDP, the candidates or the addresses inside.
- **Who may link to whom.** Each side takes the signalling only from a
  household at v_97 that holds a live seat in a space a local person is
  seated in (`shares_a_seated_space`); anything else is dropped with an INFO
  line. No shared seat (a moment follower, a household that left or was
  removed), no link. A link is opened on demand only (never by an ordinary
  send), closed again when idle for 10 minutes, and at most 8 such links
  are kept. Any shared seat qualifies — not only the acting hosts (owner
  2026-11-28, review A8): a household seated with us in a shared space may
  open one, within those caps.
- **Members may learn who fetched a file from them** (owner 2026-11-28,
  review A7: "it's fine to trust people inside the space as long as
  outside is hidden"). A view the GFS cache missed asks the acting hosts
  first, then the household that delivered the item — so that household
  can learn which household opened its file, and its IP. Nobody outside
  the space learns either.
- **What it carries.** Anything a paired link does: once up, events
  between the two ride it before the relay. Its first use is the owner's
  media routing (2026-11-28): a file only one reader wants (a catch-up, a
  newcomer's gallery, a file the GFS cache let go, the host archive's scan)
  is fetched directly from a household that holds it (`SPACE_MEDIA_WANTED`
  over the link, the bytes on `fed-media-v1`), never re-uploaded into the
  GFS cache for one reader. New content many households read still goes
  through the GFS cache once.
- **Members of a shared space may learn each other's web address**
  (owner 2026-11-28, an extension of this sign-off). A direct exchange
  goes WebRTC → the other household's own web address (HTTPS) → the GFS
  relay (in a mesh space: the mesh route). So a household met through a
  GFS announces its federation inbox address inside the sealed, signed
  request it sends a holder (`SPACE_MEDIA_WANTED` `web_address`); the
  holder POSTs the answer's binary frames there. The rules
  (`federation/web_address.py`, a test for each): only the address that
  household announced for itself, kept for it alone, in memory for an hour,
  never relayed; `https://` only, a public name or a public IP literal, an
  inbox path, at most 512 characters; every connection resolves the name
  again and refuses it if ANY answer is private, loopback, link-local,
  CGNAT, multicast, reserved or unspecified (IPv4-mapped / NAT64 / 6to4 /
  Teredo included), so DNS rebinding and redirects onto internal names
  fail; the host must be plain ASCII in the form the client connects to,
  and the socket factory refuses any non-public address at connect time
  (IP literals included); at most one same-host redirect; the inbox timeout
  and body cap; a household may move its address at most once a minute; at
  most 1 024 kept. **The address must prove it is the household's
  before it gets any file:** the first contact is one small probe (~1.5 KiB on the wire, an
  ordinary sealed envelope), and the inbox answers it — like each binary
  body — with a MAC over the envelope's id under the pair's session key
  (`web_receipt`). Only a valid receipt within 10 s proves the address;
  anything else refuses its host for that household for an hour (at most 8
  hosts, then every new address from it is refused — fail closed), and a
  proven one is refused on a 2xx without a receipt or a 4xx other than
  429. The holder caps probes too: one in flight per host, 60 an hour (4 for
  any one household), and
  none to a host that could not prove two households. Its media then takes
  the relay — one ~1.5 KiB probe per host, never media, so no household can
  aim another's media at a third party. Only
  port 443 or an unprivileged one (≥ 1024) is taken, with no query. A
  household on a LAN or `http://` address announces
  nothing (its answers take the relay). What the holder learns is the
  address it would learn from a WebRTC link anyway.
- **An operator may turn WebRTC off** (`[federation] webrtc = false`, owner
  2026-11-28): for a network that blocks it. Every direct exchange then
  takes the web address or the relay (the household still announces and
  uses web addresses — only the link is off).
- **Abuse bounds.** A household can make us open at most one
  PeerConnection; a re-dial after a closed link is accepted once per
  backoff floor, and an OFFER replaces a live link at most once per floor;
  the holder's direct upload budget (owner 2026-11-28: its
  `direct_upload_bytes_per_s`, default 6 MiB/s, over a 10-minute window,
  one requester at most half; a requested piece paid for before any work,
  and at most 16 misses per requester per window) bounds what one
  household can pull; the file gate decides what a holder may ship at all.

What does not change: the GFS still reads nothing it relays; a household
that met another only through moments, or that holds no seat in a shared
space, still never connects directly; non-member households on the mesh
still see only `SPACE_ROUTED` ciphertext; people's locations still leave a
household only under the per-pair switches (a direct link carries no
location by itself).

**Extended 2026-11-29 (owner-approved, v_98): however they met.**
Households seated together in a shared space may connect directly — and
both see each other's IP address — **however they met**: paired, through a
GFS, or only over the mesh (members that hold no row for each other). The
same gate (v_98 by the household's mesh claim, a live seat in a space a
local person is seated in), the same caps (8 links, idle close) and the
same web address rules apply. For a member reached only over the mesh
nothing new is trusted: no row is made, its RTC signalling travels as
ordinary sealed, origin-signed `SPACE_ROUTED` inners over the mesh, the
link carries only one-hop `SPACE_ROUTED` envelopes judged exactly as a
relay-delivered one, and a direct file answer is sealed under a key the
request itself carried (per request, forward-secret). The relays in
between still see only ciphertext; they never learn the address.
