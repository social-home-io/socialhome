# Invites & Join Requests

Cross-household membership — how a user on HFS A ends up as a member
of a space hosted on HFS B. Two flows: admin-initiated private invites
and user-initiated join requests. Both are designed so GFS can relay
without ever seeing which space, which user, or which household.

## Scope

- **HFS**: mints invite tokens, stores pending invitations, handles
  accept/decline, publishes the resulting `SPACE_MEMBER_JOINED` event.
- **GFS**: only acts as an opaque relay between instances that are not
  yet directly paired — `POST /gfs/envelope` for the built §D2b
  bootstrap path (see [The relay leg](#the-relay-leg--post-gfsenvelope)),
  and the documented-but-unbuilt `_VIA` events it supersedes.

## Event types

**Private invites** (admin → specific remote user)

`SPACE_PRIVATE_INVITE`, `SPACE_PRIVATE_INVITE_ACCEPT`,
`SPACE_PRIVATE_INVITE_DECLINE`, `SPACE_REMOTE_MEMBER_REMOVED`.

**Open invites / join requests**

`SPACE_INVITE`, `SPACE_INVITE_VIA`, `SPACE_ACCEPT`,
`SPACE_JOIN_REQUEST`, `SPACE_JOIN_REQUEST_VIA`,
`SPACE_JOIN_REQUEST_REPLY_VIA`, `SPACE_JOIN_REQUEST_APPROVED`,
`SPACE_JOIN_REQUEST_DENIED`, `SPACE_JOIN_REQUEST_EXPIRED`,
`SPACE_JOIN_REQUEST_WITHDRAWN`.

**Token-based invite redeem** (receiver-initiated, no admin approval —
the token IS the approval)

`SPACE_INVITE_TOKEN_REDEEM`, `SPACE_INVITE_TOKEN_REDEEM_ACK`,
`SPACE_INVITE_TOKEN_REDEEM_DENY`.

**Forwarded invite-link mint** (an admin on a member household, v_52; see
["Links minted on a member household"](#links-minted-on-a-member-household-v_52))

`SPACE_REMOTE_ADMIN_ACTION` (`action: "create_invite_link"`),
`SPACE_INVITE_LINK_FORWARD_RESULT`.

**Bootstrap invite redeem** (no pre-existing relationship at all — §D2b,
v_29; see ["Bootstrap redeem"](#bootstrap-redeem--an-invite-link-from-a-stranger-d2b-v_29))

`SPACE_INVITE_BOOTSTRAP_REDEEM`, `SPACE_INVITE_BOOTSTRAP_REDEEM_ACK`,
`SPACE_INVITE_BOOTSTRAP_REDEEM_DENY`.

Used when a member shares a `socialhome://invite#…` code with someone
on a paired peer instance. The receiver pastes the code locally; their
backend recognises ``issuer_instance_id`` as a CONFIRMED peer and
sends ``SPACE_INVITE_TOKEN_REDEEM`` to the issuer carrying the token
and the receiving user's identity — ``redeemer_user_id`` plus
``redeemer_anchor``, the person's identity anchor, inside the encrypted
payload (P5, see [Person-ID anchor](#the-redeem-proves-the-person-it-names-p5)).
The issuer first checks that ``derive_user_id(the sender's pinned identity
key, redeemer_anchor) == redeemer_user_id``, then validates the token
(exists, not expired, ``uses_remaining > 0``), atomically decrements,
seats the receiver as a ``SpaceRemoteMember`` + records the
``(space, instance)`` mapping, then sends ``SPACE_INVITE_TOKEN_REDEEM_ACK``
back with ``{space_id, role, space_meta}`` — where ``space_meta`` is the
full ``build_space_snapshot_for_federation`` blob (config + cover/icon
bytes, each within the one cap ``SPACE_COVER_MAX_BYTES`` /
``SPACE_ICON_MAX_BYTES`` + content key + member
roster). Any failure (token unknown, expired,
exhausted, banned, persistence error) → ``SPACE_INVITE_TOKEN_REDEEM_DENY``
with a string ``reason``.

**A redeem is committed only once its ACK is on its way.** The issuer spends
the use (the atomic ``consume_invite_token`` UPDATE — still the one
single-use guard, however many redeems race) and writes the remote seat
first, because the ACK's roster snapshot has to carry it. Everything anyone
else observes — the ``SpaceRemoteSeatLive`` event, the v_23
``SPACE_MEMBER_JOINED`` gossip, the ``space_instances`` fan-out row, a pending
admin elevation — runs only after the ACK has been handed to its transport
(a direct send that misses lands in the durable outbox and counts as sent).
When the ACK cannot leave at all, the redeem is rolled back: the seat is
tombstoned, the use is handed back (``release_invite_token_use``, capped at
the minted total) and, on the §D2b leg, the space-scoped instance row seated
for the reply is dropped again — so there is no phantom member on the host,
nothing was gossiped, and the link still works. Redeems from one household
are serialised, so a rollback can never undo a seat a concurrent redeem of
the same household committed.

**A retry after a lost ACK is answered again.** If the ACK was accepted but
never reached the joiner (the relay took it, then the joiner's socket
dropped; an outboxed ACK arrived after the joiner's 10 s timeout), the
issuer has committed and a single-use link is spent. The joiner's retry is
not a DENY: when the token — in any state but revoked — names a space in
which that exact ``(instance, user)`` already holds a live, unbanned seat, the
issuer rebuilds the ACK from that seat and sends it again, spending, writing
and gossiping nothing. The seat is keyed on the authenticated instance id,
so another household holding the same token string gets nothing from it.

The receiver awaits the ACK on a nonce-keyed Future inside the
``POST /api/spaces/join`` handler (10 s timeout). On success it seats the
join **locally** from the ACK's ``space_meta``: a stub ``spaces`` row
(``stub_space_from_metadata``), the cover/icon bytes, the content key, its
own ``space_members`` row, the ``(space, instance)`` mapping, and the rest
of the roster as ``SpaceRemoteMember`` rows — so ``/api/spaces`` shows the
space immediately. (An older issuer that ships no ``space_meta`` falls back
to the mapping-only behaviour.) Once the space's authority key has been
rotated (v_44), the ACK's — and the §D1b invite's — ``space_meta`` also
carries the owner's ``authority_cert`` + ``authority_key_epoch``; the
receiver applies the cert to the stub it just seated, recording the epoch
(and re-pinning a re-invited member's stub that still names a retired key),
so a replay of an older cert can never move the pin back. From v_49 the
issuer also puts the redeeming household's OWN ``writer_cert`` into the ACK's
``space_meta`` (issued after its instance row exists — on the §D2b leg, the
``space_session`` seat — so the v_49 gate reads what it advertised); the
receiver stores it on the epoch's ``space_keys`` row once it verifies against
the stub's pinned space key and its own identity key. See
[`spaces.md`](./spaces.md#writer-certificates-v_49). The endpoint returns ``{space_id, role}``
like the local path; on DENY returns 422 with the reason; on timeout 504.

**§CP.F1 age gate:** the receiver enforces the host's ``min_age`` (carried
in ``space_meta``) against the redeeming user **before** persisting
anything — a protected minor below the bar is refused locally (nothing
seated: no stub, content key, membership, or mapping) and the handler
returns 403 ``"This space is restricted to users aged N+."`` The
redeemer's household is the only party that knows the redeemer's declared
age, so it must run this check; the host's per-token seat of the remote
member is inert without the receiver's mapping + key.

**Protected invitee (§CP.F3):** an inbound ``SPACE_PRIVATE_INVITE`` or
``SPACE_INVITE`` for a protected account is dropped silently, as a DM
would be, unless the sending household may exchange with her — the DM
rule (a confirmed paired household allowed to see her: only after an
admin allows it) and no guardian block between her and the inviter. A
relayed ``SPACE_INVITE_VIA`` names no household we know, so it is
dropped for her (fail closed).

**§D1b anti-hijack:** before seating, the receiver refuses any ACK (and any
``SPACE_PRIVATE_INVITE``) whose ``space_id`` collides with a space it
**already holds under a different host** — otherwise a malicious issuer
could ship a snapshot that clobbers that space's config + imports a foreign
content key. The check (``can_seat_remote_stub``) compares the
**authenticated** envelope sender against the existing row's
``owner_instance_id``, never the issuer-controlled ``meta.owner_instance_id``
(which a malicious host could spoof). A brand-new space, or a re-seat by the
same owning host, is always allowed. Mirrors the host-authority guard on the
``SPACE_CONFIG_CHANGED`` inbound path. The stub's stored ``owner_instance_id``
is likewise the authenticated sender, **not** the snapshot's claimed owner
(``stub_space_from_metadata`` ignores ``meta.owner_instance_id``) — so a
forged owner can't be stamped on a new stub and later trusted by the guard.

When the receiving HFS is **not** directly paired with the issuer
(the user pasted a code from a friend-of-a-friend), the redeem flows
through the federation mesh — see [`spaces.md` → "Mesh routing
(SPACE_ROUTED)"](spaces.md#mesh-routing-space_routed). The
``SPACE_INVITE_TOKEN_REDEEM`` envelope is sealed under an ephemeral
X25519 key only the issuer can read; relays forward the opaque
ciphertext along a source-route discovered via
``SPACE_FIND_ROUTE`` / ``SPACE_ROUTE_FOUND``. The ACK / DENY rides
the reply leg of the same envelope so the discovery cost is paid
once per redeem regardless of hop count.

## Bootstrap redeem — an invite link from a stranger (§D2b, v_29)

Everything above assumes the two households already know each other:
the token redeem needs the issuer to be a CONFIRMED peer, or to sit at
the end of a mesh chain of confirmed peers. Somebody who is handed an
invite link by a household they have never federated with satisfies
neither, and used to get *"no route to issuer — pair with them, or with
one of their household's peers"*.

**Possession of a valid, unexpired, unexhausted invite token IS the
authorization.** The space owner minted it deliberately, so the redeem
runs straight through — no approval prompt, no admin queue.

This path supersedes the `SPACE_INVITE_VIA` / `SPACE_JOIN_REQUEST_VIA`
design above **for the invite-link case**. Those `_VIA` flows are
documented but unbuilt; a bootstrap redeem is not a request for
permission, so it has no reply-to-admin leg at all.

### Event types

`SPACE_INVITE_BOOTSTRAP_REDEEM`, `SPACE_INVITE_BOOTSTRAP_REDEEM_ACK`,
`SPACE_INVITE_BOOTSTRAP_REDEEM_DENY`.

These are **not** §24.11 envelopes. They are the `kind` discriminators
of a JSON body sealed inside an opaque blob (see the wire shape below);
the enum entries exist so the wire strings live in one place.

### Transport — an opaque blob through the connection server

The invite blob is served from a **public** page on the connection
server (GFS) to anyone who opens the link, so it must not carry the
issuer's `inbox_url` — that would publish a household's network address
to strangers. Neither side ever learns the other's address on this path.

The blob carries `{invite_token, space_id, display_hint,
issuer_instance_id, issuer_identity_pk, issuer_keywrap_pk,
issuer_keywrap_sig, issuer_proto_version, expires_at}` plus the base URL
of the connection server that serves it (`via_gfs.gfs_url` in the
`socialhome://invite#…` code). The two key fields are public keys, not
addresses: the Ed25519 identity key that the instance id is derived from,
and the static X25519 **key-wrap** key with its self-signature under that
identity.

The redeeming household seals its request to that key-wrap key and hands
the ciphertext to the GFS addressed to `issuer_instance_id`; the GFS
pushes it to that household over its existing socket. The issuer opens
it, validates, and replies through the same relay, sealed to the
redeemer's key-wrap key — which rode *inside* the request.

### Client leg — the household side of the relay

- **Out:** `POST {gfs_base}/gfs/envelope` with exactly
  `{"to_instance", "sealed"}` (`services/gfs_envelope_sender.py`). The body
  is rebuilt from the recipient id + the sealed box rather than forwarded,
  so no caller can add a third field; there is no `from_instance` and no
  household transport signature, the same identity-free discipline
  `POST /gfs/channels/publish-anon` follows. The answer is a uniform
  `202 {"status":"accepted"}` for anything well-formed — a sender learns
  nothing about the recipient — with `400` / `413` / `429` for malformed,
  oversize or throttled. Every non-2xx is a transport failure, logged at
  INFO with the server's name and never the blob.
- **In:** the GFS pushes `{"type":"envelope","sealed":{…}}` on `/gfs/ws`;
  `services/gfs_ws_client.py` routes it to
  `services/gfs_relay_inbound.GfsRelayInbound.handle_frame`, which
  throttles, opens it and routes on the sealed `kind` — bootstrap bodies
  to `SpaceInviteTokenRedeemCoordinator.handle_bootstrap_body` (the
  fail-closed order below), relayed §24.11 envelopes to the pipeline.
  Unknown frame types keep being ignored at DEBUG.
- **Which server:** the blob is minted per connection server, so the
  redeemer hands its request to the one that served the invite
  (`InviteBootstrapHint.gfs_url`) and the issuer answers on the one the
  request arrived on — a household paired with several servers never
  replies somewhere the requester isn't listening.
- **Capability gate:** the household relays only through a server whose
  **signed** `/gfs/info` capability block (verified against the key pinned
  for that pairing) carries `envelope_relay: true`. An older server has no
  such route, so the redeem fails immediately with *"this connection server
  can't relay invites yet"* instead of a 404 behind a ten-second timeout.
  A server the redeeming household isn't connected to at all fails the same
  way, naming that instead.

### Wire shape

Outer (all the relay sees):

```json
{"to_instance": "<32 hex>",
 "sealed": {"kem_suite": "x25519", "eph_pk": "…", "ciphertext": "…"}}
```

Inner (the sealed plaintext — JSON, Ed25519-signed over its canonical
sorted-key bytes with the sender's own identity key):

```json
{"kind": "space_invite_bootstrap_redeem",
 "sig_suite": "ed25519",
 "invite_token": "…", "space_id": "…",
 "redeem_nonce": "<hex>", "ts": "<tz-aware ISO-8601>",
 "instance_id": "…", "identity_pk": "<hex>",
 "keywrap_pk": "<hex>", "keywrap_sig": "<b64url>",
 "display_name": "…", "proto_version": 29,
 "redeemer_user_id": "…", "redeemer_anchor": "…",
 "redeemer_public_key": "…", "redeemer_display_name": "…",
 "signature": "<hex>"}
```

`redeemer_anchor` proves `redeemer_user_id` against the body's own
`identity_pk` (bound to `instance_id` by the anti-tamper check below) —
see [The redeem proves the person it names](#the-redeem-proves-the-person-it-names-p5).

The reply mirrors it with the issuer's identity + key-wrap material and
either `{space_id, role, space_meta}` (ACK — the same
`build_space_snapshot_for_federation` blob the §D2 path returns,
content key and roster included) or `{reason}` (DENY).

**Member cards (v_89).** When the issuer is at v_89 or above, the
redeemer adds its signed member card to the sealed redeem as `card`: its
key-wrap key and, when it has one, its ONE anonymous mailbox at the
invite's GFS (shared by every space it reaches there; minted, registered and
claimed before the redeem leaves). The issuer verifies the card (the
instance id derives from its identity key; a mailbox named there must be at
the GFS the body came through) and returns its own card as `card` in the
sealed ACK. Both keep the other's card on the pair's `space_instances` row,
and later envelopes to a household whose card names a mailbox go to the
mailbox id instead of the instance id. Once seated the redeemer also sends
`SPACE_MEMBER_CARD`, and the host passes the cards on to the space's
seated households (followers included, v_96) in `SPACE_MAILBOX_DIRECTORY`,
so every member can reach it.
An older issuer ignores the field. See [gfs-relay.md](./gfs-relay.md#one-mailbox-per-household-reachable-by-every-member-v_89).

**The ACK always fits the relay.** A 1200 px space cover is dimension-capped,
not byte-capped — a detailed photo is several hundred KiB of WebP — and the
snapshot used to embed it verbatim. Base64'd twice (in `space_meta`, then in
the sealed ciphertext) a ~200 KiB cover alone overran the 256 KiB
`MAX_SEALED_BLOB_BYTES`, so the relay answered 413 (or the redeemer dropped
the blob before unsealing it): the issuer had spent the token and seated the
joiner, and the joiner waited out its 10 s timeout for a 504. The snapshot now
bounds each image by the one cap every path carries
(`domain/media_constraints`, owner decision 2026-11-15): `SPACE_COVER_MAX_BYTES`
64 KiB, `SPACE_ICON_MAX_BYTES` 16 KiB — the same for the §D2b bootstrap ACK
over `/gfs/envelope`, the §D1b private invite and the §D2 redeem ACK, so a
joiner sees the cover every member sees. An upload is stored within it.

An image under the cap ships byte-for-byte; one over it (stored before the
cap) ships as a smaller
WebP rendition (`ImageProcessor.fit_within`, shrunk not cropped, logged at
INFO on the host) under the host's own `cover_hash` / `icon_hash`; one that
cannot be shrunk under the bound is left out (WARNING). The wire shape is
unchanged — `cover_webp_base64` / `icon_webp_base64` were always optional —
so no protocol version is involved. `seal_bootstrap_envelope` itself refuses
to produce a blob over either cap (`BootstrapEnvelopeTooLarge`); if the ACK
still does not fit (a roster big enough to fill it on its own), the issuer
resends it without the images, and only when even that fails answers DENY
with `REDEEM_DENY_REASON_TOO_LARGE`, which the redeemer maps to its own
"this space is too big to join through an invite link" wording (the issuer's
text is still never rendered). A relay that refuses a reply is logged at
WARNING on the issuer — the redeemer can only see its own timeout. Either
way — a refused ACK or a `REDEEM_DENY_REASON_TOO_LARGE` answer — the issuer
rolls the redeem back (see "A redeem is committed only once its ACK is on
its way" above): no seat, no gossip, and the link keeps its use.

A later cover or icon change reaches a link-joined member too: the
`SPACE_CONFIG_CHANGED` for it carries the new image — the same bytes every
member gets, within the one cap that fits the relay (see "One cover size for
every member" in [spaces.md](./spaces.md)). Other space media
(post pictures, calendar covers, gallery items) reaches a link-joined v_80
member through the GFS media cache (see "Media through the GFS cache" below).

The routing envelope is **identity-free** — the #677 lesson. The
sender's identity, the token, the space, the users, the nonce and the
signature all live inside the ciphertext, so the relay sees a recipient
id, a blob size and a timing, and nothing else. Both `sig_suite` and
`kem_suite` are validated against a supported set with no
default-on-missing (`docs/crypto.md` → "The suite contract").

**Why the key-wrap key and not the identity key?** An Ed25519 key can't
do ECDH, and this codebase has no Ed25519→X25519 conversion.
`federation/keywrap_seal.py` is the static-recipient sealed box built
for exactly this situation ("seal to a household that is not a paired
peer, using a key learned from the GFS"), and it ships
`verify_keywrap_binding` to defeat a GFS substituting a key-wrap key it
controls. `routed_crypto.py`'s sealing is the wrong tool here: it
negotiates a *target ephemeral* key over an online `SPACE_FIND_ROUTE`
round-trip, and there is no mesh path to run one over.

### The mint + landing leg — where the blob comes from

The transport above starts with a blob in a stranger's hands. That blob
gets there through the connection server's **bulletin board**: the owner
parks it, a visitor's browser picks it up.

| | |
|---|---|
| `POST /gfs/spaces/{id}/invite` | Owner parks a blob. Body `{owning_instance, blob, expires_at, ts, signature}`, signed over canonical `{action:"mint_invite", owning_instance, space_id, ts}` and verified against the household's registered instance key (±300 s). Returns `201 {gfs_token, url}`. |
| `GET /join/{gfs_token}` | Public page. Shows the space's already-public directory metadata and the `socialhome://invite#<blob>` code as copyable text, **and** a QR of the short link to this page, `{base_url}/join/{gfs_token}` (below). With `[server] public_viewer_base_url` set (the default) it is a hand-off page (generic link-preview tags + a refresh) to the pinned viewer, which renders it (below); empty, this server renders it. |
| `POST /gfs/pages/invite` | The same page's content for the viewer: body `{token}`, answer `{server_name, space: {name, accent_color, icon}, invite_code, qr}` (`qr`: a PNG `data:` URI of the same short link) or one `404 {server_name}` for every dead link. Cross-origin, no credentials, the same 30 / min / IP window as `/join/`. |
| `DELETE\|POST /gfs/spaces/{id}/invite/{gfs_token}` | Owner takes it down. Signed over `{action:"revoke_invite", gfs_token, owning_instance, space_id, ts}`. `204`, idempotent. |

The `action` discriminator lives inside the signed bytes on both verbs,
so a captured mint signature is not a revoke signature and the reverse —
the same domain separation `subscribe` / `unsubscribe` / `unpublish`
already use. On revoke the **token** is inside them too, so a revoke for
one link can't be redirected at another.

**What the connection server is here.** A bulletin board and nothing
more. It holds an opaque string it never parses (size ≤ 4 KiB and
base64url alphabet are the only checks — a household must be able to
grow a field in the payload, or move to a Phase-2 PQ suite, without any
server being redeployed). It shows a space name it already publishes on
`/spaces/{id}` and `GET /gfs/spaces`. And it hands the string to whoever
asks.

**It must never learn who redeemed.** `GET /join/{token}` writes
*nothing* into the database: no use counter, no fetch row, nothing that
outlives the request. `gfs_invite_tokens` has carried `uses` / `max_uses` columns
since GFS migration `0001`; they stay dead forever, and the repo's SQL
never names them (`tests/global_server/test_repositories.py` asserts
that against the compiled statements, not the prose). Whether an invite
may still be redeemed is decided by the **issuing household** — the only
party that can decide it without building a record of who joined what.
The redeem itself is authorised end-to-end by that household anyway, so
a server-side counter would buy nothing and cost the property the whole
feature rests on.

**The access log is the honest residual, and it is not nothing.** The
statement above is about what the *application* persists; it is not a
statement about the socket. `GET /join/{token}` is an ordinary HTTP
request, and the access log records it next to the visitor's IP and the
timestamp. The GFS's own access log writes the token segment as
`/join/***` (`redacting_access_log_formatter`, `socialhome/access_log.py` — the
same for the owner's `DELETE /gfs/spaces/{space_id}/invite/{gfs_token}`),
so it keeps *visitor IP → time* for "someone opened an invite link", not
which link. That residual is the same shape of concession
`POST /gfs/envelope` and `POST /gfs/channels/publish-anon` already make and has the
same answer: closing it needs a mix/onion egress and is out of scope. It
is signed off in [`../principles.md`](../principles.md) alongside those.
**Operator note:** a reverse proxy in front of the GFS keeps its own
access log, which this redaction does not reach — redact the path
component of `/join/` lines there too (or drop them entirely) and keep
access-log retention short; Social Home itself never needs them.

**In the pinned viewer.** The page a visitor sees is the same static,
content-addressed page a public highlight link opens
([highlights_public.md](highlights_public.md#pinned-viewer), "The
public pages"): `GET /join/{token}` answers a hand-off page whose
`<meta http-equiv="refresh">` opens
`{viewer}/v/<hash>/#v=join&g=<this GFS>&t=<token>` without looking the
token up, so the answer is the same for every token. Its link-preview tags
are generic ("You're invited to a space", the server's name) — a chat
app's unfurl says nothing about the space, the inviter or whether the
token is live; `Referrer-Policy: no-referrer`, `no-store`,
`default-src 'none'`. The token rides
only in the fragment — the viewer's host never receives it, and no
`Referer` carries it — and the viewer hands it to this server in a POST
body, so it is never in a request line either. The page keeps every
flow: the space's name and icon, the three steps, the code with a Copy
button (it selects the code where the clipboard is refused), the QR
(still rendered here, delivered as a `data:` PNG — the viewer ships no
QR encoder), "New to Social Home? Learn how to get it", and the one
"expired or revoked" state; in the visitor's language (en, de, nl, fr,
es) and colour scheme. A GFS without a viewer renders the page itself,
as before; old links keep working either way.

### The invite QR carries the link

The QR — on the GFS's own page and the PNG it hands the viewer — encodes
the short link `{base_url}/join/{gfs_token}`
(`global_server/invites.py` `invite_link_url`; the configured
`[server] base_url`, never the request's `Host`), **not** the
`socialhome://invite#…` code. That code is ~900 characters: a version-24
QR of 113 × 113 modules, about 1.5 CSS px per module at the page's 180 px,
which no phone reads off a screen — and a phone's own camera can't open a
`socialhome://` link anyway. The short link is a version-5 QR (37 × 37).
The viewer only displays the PNG it is given, so the GFS alone decides
this. The code stays on the page as copyable text; pasting it works as
before.

- **Phone camera:** opens the invite page in the browser.
- **The app's scanner or paste field:** recognises a `…/join/{token}` link
  (and the viewer's `…#v=join&g=<gfs>&t=<token>` address, mapped to the
  same link) and asks **its own household** to resolve it:
  `POST /api/spaces/invite-link {url}` → `{invite_code}`
  (`services/invite_link_service.py`). The household sends
  `POST {gfs}/gfs/pages/invite {token}` — the call the viewer makes — and
  the SPA redeems the code exactly like a pasted one. A dead link answers
  `404`, shown as the usual "expired or revoked" message.
- **Guarded like a user-typed URL** (SSRF): `https://` only, no
  user-info / query / fragment, host and port from the link, every
  resolved address public (no loopback, private, link-local, CGNAT…) and
  pinned for the connection; no redirects, one 8 s deadline, at most
  64 KiB of answer. The one exception is a GFS this household has an
  **active** connection to (same scheme, host, port and path as its
  stored base URL): that one is asked at the stored URL over the
  household's own anonymous GFS session, so a LAN or plain-http GFS works.
  10 / min / user.
- **Privacy:** the browser never contacts the GFS (no third-party
  fetches). The household's IP and the token reach that GFS once, in an
  anonymous request (`User-Agent: SocialHome`). A genuine GFS learns
  nothing a redeem through it (`POST /gfs/envelope`) would not show it
  anyway; a crafted link can make the household reveal its IP to any
  public host the person scans — as a pasted code naming that host as
  its GFS already does. Nothing new is stored on either side.

**Nor may the blob carry an address.** The page is served to anyone with
the link, so the payload holds public keys and ids only — the redeem
travels by instance id through `POST /gfs/envelope` (above). This is the
same constraint stated in "Transport", enforced at the other end.

**Listing state gates the link.** A mint is refused unless the caller
owns the space *and* the space is `status='active'` and not `withdrawn`.
Withdrawing a listing deletes every invite for it: `withdrawn` is
reversible, but an invite link is a standing public URL already sitting
in other people's chats, and leaving it live would keep a working side
door into a listing its owner deliberately delisted. Re-publishing
restores the listing, not the old links.

**Capability-gated.** `GET /gfs/info`'s SIGNED capability block carries
`invite_links: true`. A household refuses to mint against a server that
hasn't proved it, rather than handing the owner a URL that 404s for
everyone they send it to.

```mermaid
sequenceDiagram
    autonumber
    participant O as Owner household
    participant G as Connection server (GFS)
    participant B as Visitor's browser
    participant R as Redeemer household
    participant V as Pinned viewer (static page)

    O->>G: GET /gfs/info
    G-->>O: capabilities {invite_links: true} + signature
    Note over O: verify against the key pinned at pair time
    O->>G: POST /gfs/spaces/{id}/invite<br/>{blob, expires_at, ts, sig(action=mint_invite)}
    Note over G: verify sig vs registered key · owner? · listed?<br/>blob checked for SIZE + ALPHABET only
    G-->>O: 201 {gfs_token, url}
    O-->>B: shares {gfs}/join/{gfs_token} (chat, email, paper)

    B->>G: GET /join/{gfs_token}
    G-->>B: 200 hand-off page (generic og: tags) + refresh to {viewer}/v/<hash>/#v=join&g=…&t={gfs_token}
    B->>V: GET /v/<hash>/ (the fragment stays in the browser)
    V-->>B: index.html + viewer.js (SRI)
    B->>G: POST /gfs/pages/invite {token} (CORS, no credentials)
    Note over G: pure read — no counter, no row, no token in any log
    G-->>B: space name + icon + socialhome://invite#<blob> + QR of {gfs}/join/{gfs_token}
    alt pastes the code
        B-->>R: human copies the code into their OWN Social Home
    else scans the QR in the app
        B-->>R: the app's scanner reads {gfs}/join/{gfs_token}
        R->>G: POST /gfs/pages/invite {token} (anonymous, SSRF-guarded)
        G-->>R: invite_code (404 → "expired or revoked")
    end

    R->>G: POST /gfs/envelope<br/>{to_instance, sealed}
    Note over G,R: the sealed redeem leg — see above
    G-->>R: 202 accepted

    O->>G: DELETE /gfs/spaces/{id}/invite/{gfs_token}<br/>{ts, sig(action=revoke_invite, gfs_token)}
    G-->>O: 204 (idempotent)
```

**Why no clickable "Open in Social Home" button.** The visitor has to
redeem from *their own* household, and a deep link can only ever open
the issuer's — the wrong instance, where they have no account. The SPA's
own wrong-instance fallback (`SpaceJoinLanding.tsx`) reaches the same
conclusion and renders the same code. The page that used to sit at this
URL offered `sh://gfs-invite/…`, a scheme no client has ever registered:
a CTA that did nothing on every device it was clicked on. The per-space
page's `sh://join-space/…` was the same bug and is gone with it.

### The relay leg — `POST /gfs/envelope`

The connection server half of the transport above. It is what the
`_VIA` relay design at the top of this page described but never built,
and it **supersedes** it: `SPACE_INVITE_VIA` /
`SPACE_JOIN_REQUEST_VIA` / `SPACE_JOIN_REQUEST_REPLY_VIA` wrapped a
§24.11 envelope (with its `from_instance`) in a GFS hop; this carries an
end-to-end sealed blob whose routing envelope names **only the
recipient**. New work uses this leg; the `_VIA` event types stay
documented and unimplemented.

Request:

```json
POST /gfs/envelope
{"to_instance": "<instance id>",
 "sealed": {"kem_suite": "x25519", "eph_pk": "…", "ciphertext": "…"}}
```

Response, always:

```json
202 {"status": "accepted"}
```

**Unauthenticated on purpose.** The sender is deliberately anonymous —
the point of the relay is that neither household learns the other's
address and the server learns neither's relationship to the other. There
is no identity on the wire to authenticate, so a per-IP sliding window
(`ENVELOPE_MAX_PER_MINUTE`, 600/min → 429) is the accountability handle,
the same posture `POST /gfs/channels/publish-anon` takes.

**Why 600 and not 30.** The first number treated this relay as a
sideband for the redeem handshake. It is not: for a link-joined
household it is the *only* transport, so every federation envelope to
that peer rides it — each space post, each reaction, each calendar
event, each sync chunk — and a single space catch-up backfill is
hundreds of chunks on its own. At 30/min the relay throttled all of a
household's federation traffic to a trickle and a first sync could not
finish. 600/min is still a ceiling on what one household can push
through a relay it does not own, and the durable cost stays bounded at
the other end by the per-recipient queue caps below.

**A 429 is a cooldown, not a verdict.** The requesting household treats
it as back-off-and-retry rather than as a failed send, so a burst that
brushes the window delays traffic instead of dropping it.

**The 202 is uniform.** Recipient online, recipient offline, recipient
not registered on that server at all — byte-identical response in every
case. Anything else would be a presence/existence oracle: an anonymous
caller could walk instance ids and learn which households use the server
and which are awake. An envelope for an unknown, pending or banned
recipient is dropped server-side, logged at DEBUG, and stored nowhere.

**The timing is uniform too.** The three outcomes cost different work
(an unknown id is one indexed miss, an online one a socket write, an
offline one a DB insert), so the route never waits for them: it validates
the outer shape, hands the envelope to `GfsEnvelopeRelay.submit` — which
schedules the lookup / push / enqueue as a background task — and answers.
At most `ENVELOPE_MAX_INFLIGHT` (256) such tasks run at once, and at most
`ENVELOPE_MAX_INFLIGHT_PER_RECIPIENT` (16) for any one recipient; past
either the envelope is dropped with a rate-limited WARNING (one line per
minute with the drop count and no recipient id, never one per envelope)
and the caller still gets the same `202`. The per-recipient bound means a
flood aimed at one household — even one that stopped reading its socket —
can never cost another recipient its envelope, so a canary's fate says
nothing about a target's load. A live push that stalls for 10 s
(`WS_SEND_TIMEOUT_S`) evicts the socket and queues the envelope instead. One recipient's envelopes are processed in the order they
were posted (a per-recipient lock), so the hand-off does not reorder a
sender's stream.
Malformed bodies are a 400 and anything over
`ENVELOPE_MAX_BODY_BYTES` (320 KiB, sized from the ACK's `space_meta`
under the household's own 256 KiB sealed-blob cap, which the household
never exceeds — see "The ACK always fits the relay") a 413 — both are
about the bytes the caller sent, so neither says anything about the
recipient.

**Store and forward.** A live `/gfs/ws` socket receives
`{"type": "envelope", "sealed": {…}}` and nothing else. Otherwise the
blob waits in `gfs_envelope_queue` for `ENVELOPE_QUEUE_TTL_SECONDS`
(24 h — an issuer household may simply be asleep overnight, and dropping
would make an invite link fail for exactly that reason), capped at
`ENVELOPE_QUEUE_MAX_PER_RECIPIENT` (2000) and
`ENVELOPE_QUEUE_MAX_BYTES_PER_RECIPIENT` (64 MiB) — at either ceiling
the NEW envelope is **tail-dropped** (never evict-oldest: on an
anonymous endpoint, evicting the oldest hands a stranger a delete
primitive over a sleeping household's mail), logged at WARNING with
the recipient and the depth, and still answered with the same uniform
`202`. Queued envelopes are drained
in order on that household's next authenticated hello, each row deleted
only after its frame went out. Expired rows are swept by the GFS
maintenance loop.

**Across cluster nodes.** The queue table is shared by every node of a
GFS cluster, but a node only knows its own sockets — so an envelope posted
to node A for a household connected to node B is queued by A. A then
sends one coalesced `NODE_DRAIN_HINT {instances:[…]}` cluster frame (ids
only, batched for up to 0.5 s) and B, which holds the socket, drains the
household's queue at once rather than on its next reconnect. Drains are
serialised per household, so a hello drain and a hint drain racing each
other never deliver a row twice.

**What the server must never do**, and what its tests pin: parse or log
the sealed content, store or log any sender attribute (there is none),
return anything that distinguishes one recipient from another, or
forward a frame to anybody but `to_instance`. The `sealed` dict is
checked for exactly its three non-empty string keys — an extra key is a
400, so no routing hint or sender id rides along — and the suite tag is
never validated server-side, since it is the recipient's to enforce and
a relay that gated on it would have to be redeployed before households
could move to the Phase-2 hybrid suite.

A household discovers the leg from the **signed** capability block on
`GET /gfs/info` (`"envelope_relay": true`, verified against the GFS key
it pinned at pair time), so it only attempts a bootstrap redeem against
a server that proved it can carry one.

Implementation: `global_server/envelope_relay.py` (constants,
validation, deliver-or-queue), `global_server/routes/envelope.py` (the
HTTP surface), `global_server/routes/ws.py` (the drain on hello),
`global_server/migrations/0011_envelope_queue.sql`.

### Fail-closed order (issuer side)

Cheapest check first; every rung has its own regression test.

1. **Process-wide rate limit** (3 000 / min) — before the unseal, so a
   flood costs a list append rather than an AES-GCM open. It is the only
   bucket available at that point, because which family a blob belongs to
   is inside the ciphertext. Every household that reaches us through a
   GFS shares it, so a frame over it is held and opened once it frees,
   never dropped — the GFS already dequeued it (see
   [gfs-relay → Inbound budgets on the household](./gfs-relay.md#inbound-budgets-on-the-household)).
1b. **Per-family rate limit**, once the blob is open: bootstrap bodies
   (60 / min) and relayed §24.11 envelopes (3 000 / min, held like the
   above) draw on separate allowances. They share this socket but not
   their cadences — an active space's relayed traffic is orders of
   magnitude more frequent than invite redeems, so one shared budget let
   either starve the other.
2. **Size / shape caps** on the sealed blob.
3. **Unseal** with our key-wrap private key; an unknown `kem_suite` is
   rejected outright, never defaulted.
4. **Shape caps** on the plaintext, JSON parse, known `kind`,
   right-leg `kind`.
5. **Signature suite** against `SUPPORTED_BOOTSTRAP_SIG_SUITES`.
6. **Anti-tamper identity check** (§4.1.2) —
   `derive_instance_id(identity_pk)` must equal the claimed
   `instance_id`, so nobody can keep a victim's id while signing with
   their own keypair.
7. **Signature** over the canonical bytes, verified against the body's
   own `identity_pk` (TOFU — the token is the authorization; the key
   only has to be self-consistent). On the reply leg the identity is
   additionally **pinned** to the one the invite blob advertised.
8. **Timestamp** — tz-aware, ±300 s, same window as §24.11.
9. **Replay** — the `redeem_nonce` goes through the same
   `crypto.ReplayCache` + durable `federation_replay_cache` table the
   §24.11 pipeline uses, namespaced `invite-bootstrap:<nonce>` so it
   can never collide with an envelope `msg_id`.
10. **Per-sender rate limit**, once the signature has proven who the
    sender is.
11. **Key-wrap binding** of the redeemer's own key — we refuse to seal
    a space snapshot (content key included) to a key nobody vouched for.
11b. **Person-ID anchor** (P5) — `derive_user_id(identity_pk,
    redeemer_anchor)` must be `redeemer_user_id`; otherwise the opaque
    DENY, before the token, the ban or any seat is read.
12. **Token + ban, in one statement** — `consume_invite_token`, a single
    atomic UPDATE guarding `uses_remaining > 0`, the expiry, **and** the
    §13.7 ban (`NOT EXISTS (SELECT 1 FROM space_bans …)` correlated on
    the token's own space) — and, since P7b, the redeeming household's
    ban (`space_instance_bans`, by the authenticated instance id). Unknown
    / expired / exhausted / banned →
    DENY. The ban used to be a second query run *after* the consume with
    no refund, so a banned household could spend a twenty-use link in
    twenty requests — and the distinct reason told it its own ban status
    one attempt at a time. Inside the statement the counter never moves.
13. **§CP.F1 age gate** — run by the *redeemer* against the host's
    `min_age` from the ACK's `space_meta`, before any local
    persistence, exactly as on the §D2 path.

Every denial ships the existing DENY shape with **one opaque
`reason`** (`REDEEM_DENY_REASON`). Unknown token, expired, exhausted,
banned and an issuer storage fault at any stage are byte-identical on the
wire: the differences are all facts about the issuer's private state, and
reporting them separately let anybody holding a public link enumerate
them. The detail stays in the issuer's own `log.exception`. The one
exception is a [local community](./local-communities.md): the redeem
carries the redeemer's home rounded to ~1 km (`join_location`, once the
person agreed), and once the token was consumed and the ban check passed
the issuer may answer `"local area location required"`, `"home outside the
local area"`, `"local area refusals rate-limited"` or — near the edge —
`"join request sent to the admins"` (with `space_id` + `request_id` of the
request it filed). The use is handed back. The redeemer maps them to its own
`LOCATION_REQUIRED` / `OUTSIDE_AREA` / `LOCAL_AREA_RATE_LIMITED` /
`JOIN_REQUEST_SENT` errors. On the
redeemer side the issuer's string is logged and then **replaced** with a
fixed local message before it reaches the SPA — on this leg the issuer is
a household we met through a public link, and rendering its text verbatim
would put an unknown party's string in our UI. A failed DENY is logged and
swallowed (the redeemer then just times out, which is what a dropped
frame looks like anyway).

### Why the §24.11 pipeline is bypassed

The pipeline resolves signing keys from a CONFIRMED `remote_instances`
row, which by definition does not exist for a stranger. §11 pairing has
the identical problem and solves it the same way — a self-signed,
TOFU-verified body dispatched ahead of the pipeline (see
[`pairing.md`](pairing.md)). The pipeline itself is untouched; no
ordinary event gets a weaker check.

This applies to the **redeem handshake only**. Once the pair is seated
the row exists, and every envelope that then rides the same relay goes
through the pipeline unchanged — see *Delivery afterwards* below.

### What this deliberately does NOT create

A bootstrap redeem seats a **space-scoped** `remote_instances` row —
`InstanceSource.space_session`, the value the schema has carried since
§13 and nothing had ever used. It is CONFIRMED (the space needs a keyed
instance row to federate against) but it is **not a social peer**:

The table has two columns because the two directions are enforced by
different code and were not, at first, enforced equally. **Send** is what
our outbound fan-outs will address to such a row — `list_social_instances`
excludes it, so every non-space fan-out skips it. **Receive** is what the
§24.11 inbound pipeline will accept *from* it: the `check_peer_class` step
(`federation/inbound_validator.py`) rejects any `event_type` outside
`SPACE_SESSION_ALLOWED_EVENT_TYPES` (`domain/federation.py`). Deny by
default — a federation event type added tomorrow is refused from this peer
class until somebody classifies it on purpose.

| Surface | Send (we → them) | Receive (them → we) |
|---|---|---|
| DM send / relay graph | excluded | rejected |
| Profile sync (`USER_UPDATED`), user roster (`USERS_SYNC`) | excluded | rejected |
| Presence (`USER_ONLINE` / `IDLE` / `OFFLINE`, `PRESENCE_UPDATED`) | excluded | rejected |
| Calls (`CALL_*`) | excluded | rejected |
| Friends constellation, calendar invitee picker, app peer picker | excluded | rejected |
| Moments, highlights ("all paired" audience) | excluded | rejected |
| URL change (`URL_UPDATED`), network discovery (`NETWORK_SYNC`) | excluded | rejected |
| Home GPS (`LOCAL_HOME_LOCATION_CHANGED`) | excluded, and the seat is written with `share_home=False` | rejected |
| Public-space directory snapshot (`SPACE_DIRECTORY_SYNC`) | excluded | rejected |
| Auto-pair vouching relay (§11 trust transit) | excluded | rejected |
| Capability announce (`INSTANCE_CAPABILITIES_UPDATED`) | sent | **accepted** |
| Capability re-sync request (`INSTANCE_RESYNC_REQUEST`) | excluded | rejected |
| Mesh routing (`SPACE_FIND_ROUTE` / `_ROUTE_FOUND` / `SPACE_ROUTED`) | excluded from `_mesh_capable_peers` — we never probe them and never forward theirs | rejected |
| Route-stale nack (`SPACE_ROUTE_STALE`) | sent | **accepted** (it only invalidates our own cached route to them) |
| Space content, pages, tasks, polls, stickies, calendar, schedules, gallery, bazaar, zones, reports | sent | **accepted** |
| Space media bytes (`SPACE_MEDIA_BLOB`) | sent | **accepted** |
| Space roster + config + age gate | sent | **accepted** |
| Space content key (`SPACE_KEY_EXCHANGE` / `_ACK` / `_REKEY`) | sent | **accepted** |
| Space seed delegation (`SPACE_ADMIN_KEY_SHARE`, v_94) | sent to an admin household the owner approved, while delegation is on | **accepted** — only from the acting host, only with a live admin seat of our own, only a seed that is the private half of the pinned key; never in a multi frame |
| Catch-up sync chunks (`SPACE_SYNC_BEGIN` … `_COMPLETE`) | sent | **accepted** |
| Direct-sync RTC signalling (`SPACE_SYNC_OFFER` / `_ANSWER` / `_ICE` / `_DIRECT_READY`) | never | rejected — it exists to negotiate a *direct* connection, and neither household has the other's address by design |
| A host's capacity refusal of a sync BEGIN (`SPACE_SYNC_DIRECT_FAILED` with `too_many_sessions` / `node_capacity` / `rate_limited`, v_96) | sent, at most one per space per 10 min | **accepted** — only for a BEGIN we sent to that household (it becomes `SpaceSyncDeferred`); any other `_DIRECT_FAILED` from a seat is ignored, and only a party to a session may end it |
| Join requests (`SPACE_JOIN_REQUEST*`) | excluded | rejected — they are already a member; this is the ask-an-admin flow |
| A second invite token from the same household (`SPACE_INVITE_TOKEN_REDEEM` / `_ACK` / `_DENY`) | sent | **accepted** — the pair now exists, so `request_redeem` takes the direct-peer branch and the token is still the whole authorization |
| Cross-household admin action (`SPACE_REMOTE_ADMIN_KICK` / `_ACTION`) | sent | **accepted** — the host re-validates `space_remote_members.role`, so this authenticates the sender without authorizing them |
| Seat teardown (`SPACE_SESSION_CLEANUP`) | sent when the last shared membership ends | **accepted** |

The seat is also **revoked** when the membership that bought it ends. A
`space_session` row exists for exactly one reason — the two households
share a space — so when the last shared membership goes (kick, ban, leave
or dissolve), `SpaceService.revoke_space_session_if_orphaned` deletes the
row and its session keys, and ships `SPACE_SESSION_CLEANUP` so the other
side drops its mirror. The receiver re-derives the same answer from its
own `space_instances` rows rather than trusting the sender, so a household
that shares two spaces and leaves one cannot tear down the seat the other
still needs.

A link-joined member that leaves (v_49) tells the host with
`SPACE_INSTANCE_LEFT {space_id, user_id}` over the same connection-server
relay as every other envelope; the host ends that household's seat, drops
its `space_instances` row with its last seat, rotates the content key, and
then revokes the §D2b seat. See [`spaces.md`](./spaces.md#member-leave-v_49).

No `PairingConfirmed` is published either — that event kicks off the
user-roster sync, the DM-history backfill and the public-space snapshot,
none of which a space-scoped relationship is entitled to. An existing
row is never overwritten or re-keyed by an invite link.

Session keys for the row come from a static-static X25519 exchange over
the two published key-wrap keys (each already verified as bound to its
identity), HKDF'd into the usual directional pair, so each side's send
key is the other's receive key with no extra round-trip.

### Flow

```mermaid
sequenceDiagram
    autonumber
    participant R as HFS R (redeemer)
    participant G as GFS (relay)
    participant I as HFS I (issuer)
    Note over R: opens the public invite link,<br/>reads the blob
    R->>G: GET /gfs/info (signed capabilities)
    G-->>R: envelope_relay: true
    R->>R: verify_keywrap_binding(issuer keys)
    R->>R: sign body (own identity key),<br/>seal to issuer key-wrap key
    R->>G: POST /gfs/envelope<br/>{to_instance: I, sealed}
    G-->>R: 202 accepted (uniform — online, offline or unknown)
    G->>I: ws {type: envelope, sealed}<br/>(queued up to 24 h if offline)
    Note over I: unseal → anti-tamper → signature →<br/>ts → replay → token → ban
    alt token valid
        I->>I: consume token, seat remote member<br/>(role in the same INSERT),<br/>space_instances, space_session row
        I-->>I: SPACE_MEMBER_JOINED roster gossip<br/>to every member household (v_23,<br/>subscriber roles gated on v_30)
        I->>G: POST /gfs/envelope<br/>{to_instance: R, sealed ACK + space_meta}
        G->>R: ws {type: envelope, sealed}
        Note over R: §CP.F1 age gate, §D1b anti-hijack,<br/>then seat stub + key + roster
    else denied
        I->>G: POST /gfs/envelope<br/>{to_instance: R, sealed DENY + reason}
        G->>R: ws {type: envelope, sealed}
    end
```

### Version gate

The redeemer gates the attempt on `issuer_proto_version` **from the
blob** — there is no peer row to run `peer_supports` against, which is
exactly why the blob carries it. Below
`FederationCapability.MIN_FOR_INVITE_BOOTSTRAP_REDEEM` (v_29) the
redeemer fails immediately with the unchanged *"no route to issuer —
pair with them, or with one of their household's peers"* rather than
burning a timeout on a household that has no handler for the envelope.

### Delivery afterwards — every envelope rides the relay

Seating a `space_session` row is only half the job: the pair holds
matching directional session keys but **no address for each other**, by
design (the invite blob is public, so neither household publishes an
`inbox_url`), and a `space_session` peer may have no mesh path either.
Option 1 of the three that were open here is what shipped: every
federation envelope between such a pair is carried by the same
`POST /gfs/envelope` relay the redeem handshake used. From v_89 an
envelope goes to the counterpart's one mailbox at that GFS when its member
card names one and the GFS proves `envelope_mailbox`; otherwise it is
addressed to the instance id as below
([gfs-relay.md](./gfs-relay.md#one-mailbox-per-household-reachable-by-every-member-v_89)).

`FederationTransport.send` picks the transport. A peer with
`source = space_session` is routed to `GfsRelayTransport`
(`federation/gfs_relay_transport.py`) — never RTC signalling (which
itself travels over the peer relationship this pair does not have) and
never the HTTPS inbox (there is no URL; a fall-through would POST at the
empty string). Every other peer keeps the RTC-first / HTTPS-fallback
path, with one addition below.

**Paired households may use the same relay as a last resort.** A QR- or
auto-paired peer (`source = manual`) is relayed only when this household
opted into the relay with it (`remote_instances.gfs_relay`) and holds at
least one confirmed route for it (`peer_gfs_routes` — each route is one of
OUR `gfs_connections` rows; the peer's server ids are never stored). The
order is RTC → HTTPS inbox → relay: the relay is tried when the inbox was
not reached (network error, timeout, 5xx; never on a 4xx, which is the
peer's own pipeline answering) or when the peer has no inbox URL at all,
round-robin over the routes, each at most once per send. The wire is the
identical sealed `{to_instance, sealed}` body — the route only picks which
of our connections carries it, and nothing about it enters the blob. On
the receiving side the §24.11 pipeline's **relay opt-in** gate
(`make_check_relay_opt_in`) refuses a relayed envelope from a paired peer
whose `gfs_relay` is off, so a peer cannot move the pair onto a connection
server on its own. No new event type, no `proto_version` bump: the
receiver's inbound path is unchanged. Discovering and confirming routes,
and opting in at pairing, are separate follow-ups — until they land no
paired peer has a route, so the fallback is inert.

**The envelope is sealed a second time.** A §24.11 envelope is already
AES-256-GCM-encrypted under the pair key and Ed25519-signed, but its
*routing* fields are plaintext by construction — `from_instance`,
`to_instance`, `event_type`, `space_id`, `msg_id`, `timestamp`. Handing
that to the relay would give the connection server the social graph §D2b
exists to withhold. So the whole envelope JSON is sealed to the peer's
static key-wrap key (`keywrap_seal.seal_to_keywrap`, `kem_suite` tag
included — the same primitive the bootstrap used) and the relay is handed
the identity-free `{to_instance, sealed}` body:

```jsonc
// what the connection server sees, per envelope
{"to_instance": "<32 hex>",
 "sealed": {"kem_suite": "x25519", "eph_pk": "…", "ciphertext": "…"}}

// the sealed plaintext, readable only by the addressed household
{"kind": "space_relay_envelope", "envelope": { …the §24.11 envelope… },
 "_pad": "000…"}
```

**The sealed plaintext is padded to a size bucket.** Before sealing, the
wrapper gets a `_pad` key of ASCII `0`s so the plaintext is exactly one of
`RELAY_SIZE_BUCKETS` — 4, 16, 64, 128 or 191 KiB (the item ladder of
the member-publish relay from 4 KiB up, plus one rung; no 1 KiB rung, since
a plain write's compact envelope fits there and its moderation submission
does not). The ciphertext length is the one
property of the payload the relay still observes, and unpadded it was
telling: a moderation submission (item + snapshot + the author's signed
inner) is about twice a plain write, a reaction a fraction of a post.
Padded, the relay learns per envelope only **the recipient, the timing and
the size bucket**. The pad sits inside the seal (authenticated with the
rest) and beside `envelope`, never in it: the receiver reads `kind` and
`envelope` only and hands the pipeline `nbjson.dumps(envelope)`, so the
bytes the signature step verifies are identical with or without the pad,
and a receiver from before padding — which ignores wrapper keys it does
not know — opens a padded blob unchanged. No seal-format change, no new
`kem_suite`, no `proto_version` gate. 191 KiB is the largest plaintext
whose seal every receiver opens (`unseal_envelope_body` refuses a
ciphertext string over `MAX_SEALED_BLOB_BYTES`, 256 KiB of base64), so an
envelope that does not fit the top bucket is refused by the sender with a
permanent 413 — there is no unpadded "too big to hide" class. Queue cost:
padding at most quadruples a small frame, so a recipient's full 2000-row
queue of 4 KiB-bucket envelopes is ~11 MiB, inside the 64 MiB
per-recipient byte cap.

The `kind` marker is what lets one socket carry two families — bootstrap
redeem bodies and full federation envelopes — without either side
sniffing at field shapes. Inbound, `GfsRelayInbound.handle_frame` unseals,
reads the marker, and hands a `space_relay_envelope` to the
**unmodified** §24.11 pipeline (the lookup-by-`instance_id` variant, as a
relayed envelope carries no inbox id): row lookup → **peer class** →
**relay opt-in** (a paired peer only, below) → timestamp window → Ed25519 verify under the pair key → replay → decrypt
→ idempotency → ban → dispatch. Riding the relay buys no exemption; the
seal is confidentiality, not authorization. Anyone can read the public
invite blob and seal a blob to that key-wrap key — the signature is what
says who sent it, and an envelope that is not from this pair is dropped
at the verify step.

**The one concession is the timestamp window.** The relay answers `202`
the moment it accepts a blob, and that acceptance *is* the delivery
contract: an offline household gets the bytes on its next hello, up to
`ENVELOPE_QUEUE_TTL_SECONDS` (24 h) later. Judged against the ±300 s
live-wire window, every envelope queued for a sleeping household would be
rejected on arrival — and because the sender saw a `202` it never used
the outbox, so the event would simply be gone. Envelopes tagged with the
`gfs_relay` transport therefore get
`RELAY_TIMESTAMP_SKEW_SECONDS` (24 h + 300 s) instead. A timestamp
window is only ever as safe as the replay memory behind it, so the two
are pinned together: `REPLAY_CACHE_WINDOW` is 25 h — strictly longer than
that skew budget — and a test asserts the inequality, so shrinking the
retention fails loudly rather than quietly reopening the gap. Every other
transport keeps ±300 s.

**A relay `202` is acceptance, not delivery.** `DeliveryResult.via` is
`"gfs_relay"` on this path and the field exists so an operator-facing
count never reads it as confirmed delivery: the uniform `202` is
identical whether the recipient is online, asleep, or not a client of
that server at all.

Two pieces of the seat are persisted for this, both read off the row on
every send so they survive a restart:

| Column | Holds | Why it cannot be re-derived |
|---|---|---|
| `remote_instances.remote_keywrap_pk` | the peer's static X25519 key-wrap pub (verified bound to its identity at seat time) | `remote_identity_pk` is Ed25519 and there is no Ed25519→X25519 conversion here; the session keys are one-way HKDF outputs. Re-fetching it from the GFS is exactly the substitution `verify_keywrap_binding` defeats. Migration `0050`. |
| `remote_instances.relay_via` | the base URL of the connection server that introduced the pair | Reused: the column already answers "who do I go through to reach this peer" (it holds an introducer `instance_id` for auto-paired peers). The two sources never mix on one row. |

```mermaid
sequenceDiagram
    autonumber
    participant H as HFS host
    participant G as GFS (relay)
    participant M as HFS link-joined member
    Note over H: space event → broadcast_to_space_members
    H->>H: §24.11 envelope: encrypt payload<br/>under the pair key, Ed25519-sign
    H->>H: seal the WHOLE envelope to the<br/>member's key-wrap pub (kem_suite x25519)
    H->>G: POST /gfs/envelope<br/>{to_instance: M, sealed}
    G-->>H: 202 accepted (uniform)
    G->>M: ws {type: envelope, sealed}<br/>(queued up to 24 h if offline)
    M->>M: unseal → kind: space_relay_envelope
    M->>M: §24.11 pipeline:<br/>lookup → peer class → ts (relay window) →<br/>signature → replay → decrypt →<br/>idempotency → ban → dispatch
    Note over M: member replies the same way,<br/>sealed to the host's key-wrap pub
```

**Failure handling.** A relay that refuses or is unreachable is an
ordinary transport failure: `send_event` queues the envelope in
`federation_outbox`, and redelivery re-uses the same selection point
rather than POSTing at the empty inbox URL. A relay `202` is recorded
only as a local, in-memory relay-acceptance time — never as
reachability, and nothing about it goes back to the connection server.
The seat is never listed on `/api/connections`: a household met through
an invite link is no pairing, and its people are reached through the
space (whose member list names the household).

**Media through the GFS cache (v_80).** `SPACE_MEDIA_BLOB` chunks do not fit
the relay: its envelope cap (`RELAY_MAX_ENVELOPE_BYTES`, ~191 KiB) is far below
a media chunk, and `GfsRelayTransport` refuses an oversize envelope
**locally**, at WARNING, never shipping one to earn a 413. So no
`SPACE_MEDIA_BLOB` is queued to a link-joined member any more — live (v_80)
or in a §25.6 catch-up (any version). Instead a post, calendar cover or
gallery item to a link-joined v_80 member carries a `media_refs` descriptor
inside its encrypted payload (and the §25.6 records streamed to it do too,
sync line 80); the author's household seals each file once and uploads it
once to that member's GFS (`relay_via`), and the member fetches, checks and
decrypts it there — see [`media.md`](./media.md#space-media-via-the-gfs-cache-v_80).
A link-joined member below v_80 still gets only what fits the relay (its
posts' text, not their pictures). Files over 8 MiB are not cached yet.

**Mesh-sized media through the relay (v_87).** The relay can now carry a
full 512 KiB chunk: a household sends it as one binary `\x00SHR` frame
(the chunk's inbox media body sealed to the member's key-wrap key) when the
member is at v_87 and its GFS proves `envelope_media` — see
[`gfs-relay.md`](./gfs-relay.md#binary-media-frames-v_87). Live pictures
still go through the cache above; the relay push is used for a v_87 member
whose GFS keeps **no** space media cache (its signed block proves
`envelope_media` and carries no `space_media`), which before got no pictures
at all. Without `envelope_media` or below v_87 a chunk to a link-joined
member is a JSON envelope of at most 96 KiB (`RELAY_JSON_CHUNK_BYTES`), which
fits the relay's envelope cap. Catching up older files over the relay
(files no longer in the cache) comes with the wanted / catch-up work after
the GFS redesign.
A private space with an opaque channel (v_51) uploads under the GFS's
channel scope, so the GFS learns only the channel id.

**Posting without the host (v_49).** A link-joined member's own posts in a
PUBLIC/GLOBAL space no longer depend on the host being online: the member
publishes them to the space's connection server itself, anonymously under
the writer group key (member publish, see
[`discovery.md`](./discovery.md#member-publish-v_49-one-anonymous-mode-since-v_90)), and
subscribes to the space's fan-out to receive the other members' items.
The `space_session` relay above still carries everything else.

**Private spaces: members reach each other through an opaque channel
(v_51).** In a PRIVATE space the member path above was the only one: a
link-joined member's post reached the host over `/gfs/envelope` and the
other members only once the host relayed it, so with the host offline it
reached nobody. A private space reaches a connection server only once its
**owner turned `private_gfs` ON** ("use the connection server for this
space"; a stranger can join it through a link only then). With the option
on, the owner creates an **opaque channel** for the space at its
`private_channels` connection server — a random 128-bit id and a key
derived from the space seed, registered anonymously, never the space id,
name or key — and every v_51 member household gets its grant in the roster
snapshot, then in every rekey. **Every** member household connected to that
server — link-joined, paired and mesh-only — gets a pass and takes a seat,
so all of them receive each other's items live while the host is offline
(trusted: identified with a channel cert; strict: anonymous with the
channel writer key). A member with no usable seat catches up from the host
when it is back. Receivers map the channel id to the space locally and run
the strict-frame checks. Turning the option off (refused while link-joined
members remain) or the last remote member leaving retires the channel.
Full design, wire and residuals:
[`discovery.md`](./discovery.md#opaque-channels-private-and-global).

```mermaid
sequenceDiagram
    autonumber
    participant H as HFS host (owner)
    participant G as GFS
    participant E as HFS link-joined member
    participant M as HFS paired member
    Note over H: owner turned private_gfs ON (gfs-type link allowed)
    E->>G: POST /gfs/envelope {to_instance: H, sealed redeem}
    G->>H: ws {type: envelope, sealed}
    Note over H: seat goes live (SpaceRemoteSeatLive)
    H->>G: POST /gfs/channels/register (anonymous, channel-key-signed)
    H->>G: POST /gfs/channels/epoch (channel-key-signed)
    H->>G: POST /gfs/envelope {to_instance: E, sealed roster snapshot + grant with pass}
    H-->>M: roster snapshot + grant with pass (its own pair transport)
    E->>G: POST /gfs/channels/subscribe {channel_pass}
    M->>G: POST /gfs/channels/subscribe {channel_pass}
    Note over H: host offline
    M->>G: POST /gfs/channels/publish(-anon) {channel_id, payload}
    G-->>E: ws {type: relay, channel_id, space_item, epoch, payload}
    E->>G: POST /gfs/channels/publish(-anon) {channel_id, payload}
    G-->>M: ws {type: relay, channel_id, space_item, epoch, payload}
    E->>G: POST /gfs/envelope {to_instance: H, sealed post} (queued for H)
    Note over H: host back — catches both posts up
    Note over G: learns the member households on it,<br/>timing and size — never the space
```

**What the connection server learns** on top of the link-pair residual
(recipient ids, timing, size of each envelope): the channel's seats — every
member household connected to it, paired ones included (the owner's
`private_gfs` opt-in) — when items flow and their size bucket, never which
member household published one. Never the space id, name, key or content. The owner is not named by channel traffic but stays inferable by
IP and timing (it is the `to_instance` of every member's envelope). Signed
off in [`principles.md`](../principles.md).

### Token lifetime

Invite tokens minted through the SPA now carry a default expiry
(`DEFAULT_INVITE_TOKEN_TTL_SECONDS`, 7 days) and the endpoint accepts
`ttl_seconds`. Omitting the field takes that default; **both an explicit
`null` and `0` mean "never expires"** — `null` is the service's own
spelling (`ttl_seconds=None`) and `0` is what the SPA's expiry picker
sends, so `routes.spaces.SpaceInviteTokenView` normalises the two at the
HTTP boundary. A negative or non-integer value is a 422. The lifetime is
a TTL rather than an absolute instant on purpose: the expiry is anchored
on the *issuer's* clock, so a wrong client clock cannot mint a link that
outlives its intent. Before this, links were immortal until exhausted —
tolerable when only a paired peer could redeem one, not when a stranger
can. Callers that mint their own short-lived tokens
(`invite_remote_user`, remote join-request approval: 5 minutes) go
straight to `space_repo.create_invite_token` with an explicit
`expires_at` and are unchanged.

**A never-expiring link is not a never-expiring *web page*.** The two
artifacts a link produces have different lifetimes, and a "never
expires" choice only governs one of them:

- The **pasteable code** — `socialhome://invite#<blob>` — keeps working
  for as long as the local `space_invite_tokens` row is live (not
  expired, not exhausted, not revoked). The issuing household decides
  every redeem, so an immortal row means an immortal code.
- The **published web link** — the `/join/{gfs_token}` page on the
  connection server — expires after at most **30 days**. The blob is a
  row on somebody else's disk, so the server caps how long it will hold
  one (`global_server.invites.INVITE_MAX_TTL_SECONDS`) and the household
  clamps its requested expiry to the same ceiling before asking
  (`services.space_service.PUBLISHED_INVITE_MAX_TTL_SECONDS`). A link
  minted with no expiry is published with the cap; one minted with a
  shorter expiry is published with the shorter of the two.

After those 30 days the /join page is gone and the local token is still
live: the code still redeems, the URL does not. Re-publishing mints a
new link.

The household-side cap subtracts a **300 s safety margin** from the
server's 30-day maximum. The two clocks are independent and the server's
check is a strict `expires_at - now > INVITE_MAX_TTL_SECONDS`, so a
household asking for exactly 30 days against a connection server whose
clock is a second behind would be refused with a 422 for a link it
considered perfectly legal. Shaving five minutes off makes that class of
failure unreachable, at a cost no one can perceive.

### The role a link grants

A link carries the seat the redeemer lands in — `member`, `subscriber`,
`moderator` or `admin` — stored on the `space_invite_tokens` row (migration
0053; `moderator` since 0080) and
read back out of the atomic `consume_invite_token`. **The issuer's row
decides.** The redeem request never names a role: the token is a bearer
credential the redeemer holds and replays, so a role encoded in the token
string, or asked for in the request, would be attacker-controlled input.
Every redeem path reads the same column — the local `accept_invite_token`,
the §D2 `_consume_seat_and_build_ack` (whose ACK carries `role`), and the
§D2b bootstrap redeem, which shares that helper.

An `admin` link is minted the same way but, since 2026-09-19, does not
grant admin on redeem — see "An `admin`/mod link is approved" below.

Who may mint what:

| Actor | `member` | `subscriber` | `moderator` | `admin` | `owner` |
|---|---|---|---|---|---|
| Owner | yes | yes | yes | yes | never |
| Admin | yes | yes | yes | **no** (403) | never |
| Moderator / member / subscriber | no | no | no | no | never |

An admin minting an `admin` link would be self-service promotion by
proxy, so that case re-checks with `_require_owner`. A `moderator` link
mirrors who may **promote** to moderator — the same `role_change_allowed`
matrix (`_check_role_change(actor, member → moderator)`), so a link never
grants a seat its minter could not have granted by hand; a moderator holds
no settings authority and may not mint any link. `owner` is never
mintable at all (422) — ownership moves only through
`transfer_ownership`.

#### Links minted on a member household (v_52)

A link is a row in the issuer's `space_invite_tokens` table and every
redeem path consumes it there, so the **host** (`owner_instance_id`)
always holds it. Any admin may still mint, list and revoke a space's links —
an admin on a member household's stub included: each request is
**forwarded to the host**, which acts on its own table and answers, so a
forwarded link's redeems are those of any host link.

```mermaid
sequenceDiagram
    participant A as Admin (member household)
    participant M as Member household
    participant H as Host
    A->>M: POST / GET / DELETE /api/spaces/{id}/invite-tokens[/{token}]
    Note over M: same local checks (admin seat;<br/>mint: moderator matrix, admin = owner only)
    M->>H: SPACE_REMOTE_ADMIN_ACTION<br/>{action: create_invite_link | list_invite_links |<br/>revoke_invite_link, params: {request_nonce, …}}
    Note over H: actor = signed sender + actor_user_id:<br/>live owner/admin seat? then the action's own rules
    H->>H: mint into / read / delete from space_invite_tokens
    H-->>M: SPACE_INVITE_LINK_FORWARD_RESULT<br/>{space_id, request_nonce, link | links | revoked | error}
    M-->>A: 201 link / 200 {tokens} / 204
```

Params per action: `create_invite_link` — `{role, uses, ttl_seconds, via,
publish_gfs_url}`; `list_invite_links` — none; `revoke_invite_link` —
`{token}`.

* **The host decides**, with its own data: the actor is the
  §24.11-authenticated sender household plus `actor_user_id`, and must hold
  a **live** `admin` seat there — the same seat that may mint, list and
  revoke on the host (a member, a moderator, a removed admin or a forged
  actor gets `error: "forbidden"`).
* **Mint:** the moderator matrix runs under that seat's role, an `admin`
  link stays owner-only (the owner is never a remote seat, so no forwarded
  mint grants it), and `via` is resolved on the host — including the
  private-space connection-server option (`error: "private_gfs_off"`). The
  member household names its chosen connection server by URL
  (`publish_gfs_url`); the host publishes through ITS own connection to
  that server, or answers `error: "gfs_not_paired"`. The member household
  never parks a blob.
* **List:** the host answers with the space's live links — exactly what its
  own (non-owner) admins see: every link except `admin` links, which are
  the owner's alone (a remote seat is never the owner). Same shape, `via`
  included. The member household's own table holds none of them.
* **Revoke:** the host deletes the row and takes a parked blob down on its
  connection server, fail-soft, exactly like a local revoke; idempotent. An
  `admin` link is refused (`forbidden` → 403).
* **Never held for owner approval.** Unlike a forwarded config edit or
  role change, these need no more than the seat that acts on the host.
* **Synchronous.** The API waits up to 20 s for the host's answer; no
  answer (the host is offline) or a request that went nowhere is
  `503 HOST_UNREACHABLE`. Error codes map to the same responses as a local
  request: `forbidden` → 403, `private_gfs_off` → 409 `PRIVATE_GFS_OFF`,
  `gfs_publish_failed` → 422 `GFS_PUBLISH_FAILED`, anything else → 422.
* **Older hosts.** A host below v_52 would drop the unknown action in
  silence, so the member household refuses up front with
  `409 HOST_TOO_OLD` (`feature: "invite_link"`).

#### A `moderator` link seats a moderator

Unlike an `admin` link, a `moderator` link seats **straight through** on
every redeem path — the local `accept_invite_token`, a paired or mesh §D2
redeem, and a link-joined §D2b one — with no pending elevation. A
moderator holds content authority only: no settings authority, never the
signing seed (`list_admin_instances` is role-exact `admin`), so there is no
seed or config power for a leaked link to hand out, and a link-joined
moderator acts through the host like any link-joined seat (it decides
moderation items over `SPACE_MODERATION_DECIDED`, which is in
`SPACE_SESSION_ALLOWED_EVENT_TYPES`). Promoting a link-joined household to
moderator is likewise unrestricted, so the link mirrors that.

The seat federates exactly like a promoted moderator: the redeem's roster
gossip is an authority-signed JOINED with `role: "moderator"` on the v_30
floor (every v_30+ receiver coerces an unknown role down to `member`), and
the household's writer certificate is computed from the seat — `write`
under `MODERATED` posting, where a plain member gets `comment`.

**Older redeemers.** A household below v_41 cannot store a moderator
seat. Where a promotion refuses such a household
(`HouseholdUpgradeRequiredError`), a link is honoured as a **member** seat
instead — never a DENY — and the issuer logs it at INFO. The issuer judges
the version by the redeemer's `remote_instances` row (paired or
link-joined), by the mesh version claim sealed inside a routed REDEEM (a
mesh-only household — see `mesh_member_claim`), or, on the §D2b leg where
no row exists yet, by the `proto_version` in the redeemer's sealed,
identity-signed request (the value its space-session row is then seated
with). No version or claim → `member` (fail closed).

A `subscriber` link works regardless of any "strangers may subscribe"
space setting: that setting governs people who walked up on their own,
while an explicit invite is the owner deciding otherwise for one named
link. Turning the setting **off** still ends every follower seat already
taken, a link's included: a seat is a seat, and a follower is a member
with the read-only role on every path (v_96, see
[spaces.md › Keys and rotation](./spaces.md#keys-and-rotation)).

A **follow** (v_96) is the walk-up case that setting governs. It is no
link: the host approves the follow request on its own while
`allow_subscribers` is on and mints a single-use `subscriber` token **bound
to the applicant household and person** (`bound_instance_id` /
`bound_user_id`, the same binding an admin's approval of a join request
uses), which the applicant redeems automatically — over §D2 when paired or
mesh-reachable, over the §D2b bootstrap leg when the follow came through a
GFS. Because the seat is written by that redeem, `allow_subscribers` is
re-checked there for a bound `subscriber` token only (`consume_invite_token`
reports `bound_instance_id`): switched off between the approval and the
redeem → `REDEEM_DENY_REASON`, the use handed back. See
[spaces.md › Followers](./spaces.md#followers-v_96).

#### An `admin`/mod link is approved, never granted straight through (2026-09-19)

An `admin` link does **not** seat an admin. A link can be forwarded or
leaked — anyone who saw the URL could redeem it — and admin carries
kick / ban / config, so redeeming an `admin` link seats the household as
a **member** now and files a pending **elevation** the owner approves
with a click. A leaked admin link is therefore at worst a revocable
member. Member, subscriber and moderator links are unchanged: the token is
the authorization and they seat straight through.

The elevation is a `space_join_requests` row with `requested_role =
'admin'` (migration 0055) — the same table, review flow, expiry, REST
surface (`GET /api/spaces/{id}/join-requests`,
`POST …/{request_id}/approve`) and SPA queue that a join request uses; a
NULL `requested_role` is the historical "join as member" request. Filed
on every redeem path (local `accept_invite_token`, the §D2 /
§D2b `_consume_seat_and_build_ack`, which downgrades the seat to `member`
before it gossips it and carries `pending_role: "admin"` back in the
ACK). Approving runs the existing **owner-only** promote — `set_role`
for a local member, `set_remote_member_role` for a remote one — so an
admin who is not the owner cannot approve an admin grant either. Denying
or letting it expire leaves the person a member.

A pending elevation is one row per **(household, user id)**
(`remote_applicant_instance_id`, `user_id`; a local member's row has no
household). A remote `user_id` is whatever the redeeming household
sends, so the user id alone is no key: somebody holding a leaked admin
link who redeemed first under another person's user id would otherwise
swallow that person's own request. Both are filed, each shown with its
own household ID, and approving one neither approves nor removes the
other. A repeat from the same household still files nothing new — also
when two redeems arrive together: a partial UNIQUE index over the pending
elevations (migration 0148) lets one insert through, and the admins are
told once.

#### An admin met through a link holds the signing seed like any admin

Every space admin is equal, whichever way its household is reached (owner
decision 2026-11-15, v_94). This retires the earlier rule that a household
met through a link or a connection server never holds the space's Ed25519
signing seed.

An `admin` link still does not grant admin straight through. The
redeeming household is seated as a member with the admin role **pending**,
and only the owner's click (`set_remote_member_role`) makes it an admin. From
then on it is an admin like a paired one. While the owner lets admins act for
it (`delegated_admin_authority`), the owner hands it the seed with
`SPACE_ADMIN_KEY_SHARE`, sealed under the seat's session key and carried by
the GFS mailbox or relay as ciphertext. The share itself is one sealed frame
for one mailbox: no space id, no event type, no key. Afterwards
the household sends the GFS what any writer household sends (anonymous
items, the same fan-out seat, nothing on a reconnect beyond the seat
re-take every writer sends) and answers nothing a GFS hands it differently,
so in a publicly readable space the GFS cannot tell which household was
handed the seed
([discovery.md](./discovery.md#a-delegated-admin-is-a-writer-to-the-gfs)).
Residuals, stated plainly: an admin household without a mailbox (an older
sealed-redeem seat) is reached by an instance-addressed relay frame, whose
routing body shows the GFS its instance id (`to_instance`) — as every frame
to such a seat does; what only the seed can sign (the notice of a
rotation the admin runs, a removal made on its household)
still goes out, anonymously, so the GFS can learn that some household
besides the owner holds the seed, not which. (On a private space's opaque
channel a delegated admin's own seat is renewed on the rekey of a rotation
it runs, like every member's.) See
[gfs-relay.md](./gfs-relay.md#residuals). With delegation
off, no admin holds the seed on any path, and a link-joined admin acts
through the host (`SPACE_REMOTE_ADMIN_ACTION`) like a paired one.

The two old reasons no longer hold:

- **Taking the seed back works on every path.** When the household's last
  admin seat ends, the owner rotates the space authority key (v_44). The
  rotation bundle reaches link-joined members too (`SPACE_AUTHORITY_ROTATED`
  is in the seat vocabulary). Every GFS that lists the space re-pins from the
  owner's cert *before* the per-member bundles go out. Any seed share still
  queued in the owner's outbox is dropped (one a GFS already holds carries the retired key's seed, which every re-pinned household refuses). The pin on a GFS moves only on a publish signed by the
  owner household carrying an owner-household cert with a higher epoch, so a
  revoked admin can neither re-pin nor rotate. The owner shares no seed with
  any admin while a GFS that lists the space has not proved
  `authority_rotation`, while a GFS has not confirmed pinning the current
  key — one the space was withdrawn from included — or while a GFS still
  owes a retired channel's unregister; each of those is re-sent until the
  server confirms ([spaces.md](./spaces.md), "Durable re-pin"). A kick made
  by another admin while the owner was away reaches the owner on that
  admin's next sync, and a removed household cannot gossip itself back in.
- **A link is not an acquaintance, but the owner's click is.** The seed goes
  only to a household the owner itself approved as admin. On the space it
  hosts, the owner refuses seed-signed gossip that keeps or sets an admin
  seat, so no other admin can mint one either.

A link-seated admin household below v_94 refuses the type at its peer-class
gate, so the owner skips it (WARNING) and that admin acts through the host
until it upgrades. Full flow:
[spaces.md](./spaces.md#delegated-admin-signing-seed-share-space_admin_key_share-v_22).

#### A Follower link works across households (v_30)

A `subscriber` link handed to a household that has never federated with
the issuer is the flagship case for a published link: give a stranger a
URL and they can *read* the space. It is a real seat, not a special
case — the household lands in `space_remote_members` with
`role='subscriber'` (migration `0054` widened the CHECK to admit it) and
in `space_instances` alongside every other member household.

**The model, in one line:** a Follower household is a member household
on the transport and a reader in the roster.

| | Follower household |
|---|---|
| Content stream | Same as a member. `broadcast_to_space_members` targets `space_instances`, so posts, comments, calendar, roster and config events all arrive — over whichever transport that pair uses (`space_session` relay for a link-joined peer, direct/mesh for a paired one). |
| Content key | Same as a member. The §D1b handoff ships the epoch key in the ACK's `space_meta` (`apply_space_content_key_from_metadata`), and every later rotation reaches it because rotation fans out over `space_instances`. |
| Local seat | The redeeming user gets a local `space_members` row at `role='subscriber'`, so their own household's `_assert_writable_member` / `_reject_subscriber` refuse their writes with the usual message. |
| Writes, everywhere | Refused **again** by every household that receives them, regardless of what the sending household claims. A follower holds a valid content key, so it can produce a well-formed, correctly-signed write of any content type; the seat the RECEIVER holds for the signed `from_instance` is the authority. Step 12 of the §24.11 pipeline (`make_check_space_writer`) drops it before dispatch, across the whole `SPACE_WRITE_EVENT_TYPES` vocabulary (`*_UPDATED` / `*_DELETED` included) and on the mesh-routed path too. Enforced on member households, not only the host — space content fans out peer-to-peer. `allow_subscriber_comment` still governs comments, exactly as it does for a local follower (and the author must name a live `subscriber` seat of that household). A household the receiver holds no roster row for is not gated, which is why the host gossips the new seat to every member household at redeem time. Full rule: [spaces.md](./spaces.md). |
| Roster | Listed. `GET /api/spaces/{id}/members` merges `space_remote_members` into the member list and emits `role` verbatim — the same way a LOCAL subscriber is listed today, which is the behaviour this mirrors. |
| Revocation | Identical to a member's. Kick/ban tombstones the seat, drops the household from `space_instances` when its last seat goes, rotates the epoch key, and — for a link-joined peer with no other shared space — revokes the `space_session` row via `revoke_space_session_if_orphaned`. |

Why a row rather than "no row = no write": the row is what makes the
household *revocable*. The kick path is keyed on
`(space_id, instance_id, user_id)` in `space_remote_members` and the SPA's
member list is built from it, so a follower with no row could be neither
listed nor kicked — and because `instance_in_any_space` reads
`space_instances` alone, and the only path that prunes that row is the
"last remote member gone" check inside the kick, its `space_session` seat
could never be revoked either. The DB is the authority; absence of a row
is not.

`owner` remains unmintable and unseatable on either side, and a Follower
household cannot promote itself: **roster mutations are accepted only
from the space's host, or under the space-authority signature** — which
covers the seat it holds, the bans, the members, and the invitation
family. A `SPACE_PRIVATE_INVITE` is the *host* inviting one of our users,
so it is refused for a space we already know under a different owner; its
accept is bound to the invitation it answers (right household, right
user, still pending — one invitation, one seat) and never raises an
existing live seat's role. Full rule: [spaces.md](./spaces.md#roster-authority).

A redeem of a follower link consumes a use like any other redeem — there
is no pre-consume refusal left. (There was one, precisely so that a
published Follower link could not be burned to zero by strangers
redeeming something that was going to be denied; with the redeem
succeeding, the counter is doing its ordinary job again.)

**Older peers.** `role='subscriber'` is not storable below v_30: a
sub-v_30 household's CHECK rejects it, `apply_member_event` raises, and
the WHOLE roster event is lost — tombstone included, unhealable because
the version guard drops the retry at the same `member_version`. So a
follower's roster gossip is gated on
`FederationCapability.MIN_FOR_REMOTE_SUBSCRIBER_ROLE`: a behind household
simply does not learn about the follower, which is strictly better than
losing the event that carried it. Receivers also coerce an
out-of-vocabulary role to `member` rather than dropping the mutation.
Because that household then holds no row for the follower at all, its own
space-writer gate treats it as an unconverged mirror and does not refuse
its writes — the seat becomes enforceable there on upgrade. The host, and
every v_30 member household, refuses them throughout.

### Listing and revoking links

| Endpoint | Who | Notes |
|---|---|---|
| `GET /api/spaces/{id}/invite-tokens` | admin or owner | Live links only — expired and exhausted rows are excluded because they grant nothing. `admin` links are listed to the **owner only**: they are the owner's to mint, so a plain admin never sees their tokens or codes. |
| `DELETE /api/spaces/{id}/invite-tokens/{token}` | admin or owner | `204`, idempotent. Any admin may revoke any of the space's links — a link belongs to the space, not to its minter — except an `admin` link, which only the owner revokes (`403` for anyone else). |

Revoke is total: the local row goes AND the blob comes down on the
connection server the link was published to (the `gfs_id` / `gfs_token` /
`gfs_url` triple on the row). The server leg is fail-soft — the local row
is what actually decides a redeem, so a server that is down still leaves
the link dead, with one WARNING naming it so an operator can retry.

**Revoke never un-seats people who already joined.** Taking the door away
is not the same decision as evicting the people who walked through it;
that is member removal, with its own path and its own audit trail.

### Publishing a link to a connection server

`POST /api/spaces/{id}/invite-tokens` with `publish_to_gfs: <gfs_id>`
parks the link's blob on that one paired server's bulletin board and
returns its shareable `url`. Only a **global** space's link: a GFS parks
links only for a space it lists, so any other tier is refused before
anything is sent (`409 TIER_CHANGE_REQUIRED` for a public space,
`SPACE_NOT_PUBLIC` for a private / household one — by the stub too, and
again by the host on a forwarded mint). Its unpublished code still
redeems through the relay (§D2b). One token, one server: the blob names the
relay that serves it (`via_gfs`), so a copy on a second server would be a
different blob and therefore a different token.

The response's `gfs` block carries both URLs — `url`, the shareable
/join page a person opens, and `gfs_url`, the server's base URL that the
blob's `via_gfs` names — so a client never has to parse one out of the
other.

The mint is **publish-first**: the token string is minted, sealed into
the blob, published, and only then persisted. A publish failure (an
unpaired server, or one whose signed `/gfs/info` block lacks
`invite_links`) leaves **no local row** — the owner is told the link does
not exist rather than being shown one in the list that resolves to
nothing. The inverse ordering's failure mode (a blob on a server with no
local row) is inert anyway: the redeem denies on an unknown token and the
server sweeps the blob at expiry.

The blob and the `code` in the response come from **one builder**
(`socialhome/federation/invite_code.py`), so the paste path and the
browser /join path can never drift apart. Its fields are listed in that
module and mirrored by `client/src/lib/spaceInviteCode.ts`; the §D2b
bootstrap block rides on every `gfs`-type code, published or not, so a code
copied out of the SPA redeems through the relay just like one lifted off a
/join page.

### The link type: `gfs` or `internal`

Every link has a type, chosen by the issuer at mint time
(`POST /api/spaces/{id}/invite-tokens` → `via`) and stored on the row
(`space_invite_tokens.via`, migration 0079):

| `via` | Who can redeem it | Touches a connection server? |
|---|---|---|
| `gfs` | anyone — a household that never met the issuer redeems it through the relay (§D2b), paired / mesh households directly | yes: the relay (and, for a public / global space, the bulletin board when published) |
| `internal` | only households paired with the issuer or reachable over the mesh (§D2 direct / routed redeem) | **never** — no listing, no parking, no relay |
| `gfs_legacy` | never minted — a live link of a private space migration 0079 left OFF; redeems like `gfs` (grandfathered) | yes, and the first relay join turns the space's `private_gfs` ON |

- **Default when omitted:** `internal` on a PRIVATE space whose owner has
  `private_gfs` OFF; `gfs` otherwise (a private space with the option ON,
  and every public / global space — today's behaviour, so an older client
  that never sends `via` keeps working).
- **`gfs` on a private space with `private_gfs` OFF** → `409
  PRIVATE_GFS_OFF`; nothing is written. An unknown `via`, or `internal`
  together with `publish_to_gfs`, → `422`.
- **An internal code carries no key-wrap key** (`issuer_keywrap_pk` /
  `issuer_keywrap_sig` are absent) and no `via_gfs`: there is nothing to
  seal a relayed redeem to, so `routes/spaces.py::_bootstrap_hint` builds no
  §D2b hint and the redeemer only tries the direct and mesh paths. The
  identity key stays (a mesh redeem verifies the issuer's routed reply with
  it).
- **The issuer enforces it, not the code.** Its key-wrap key is the same on
  every code it ever minted, so a holder of an internal token who saw any
  other link of the household could graft it on. The issuer therefore
  refuses — answering the uniform DENY and handing the use back — any
  redeem that reached it over the connection-server relay (a §D2b bootstrap
  redeem, or a plain §D2 redeem from a `space_session` household, whose only
  route is the relay) when the consumed token is `internal`, or when the
  token's space is PRIVATE with `private_gfs` OFF
  (`SpaceInviteTokenRedeemCoordinator._relay_redeem_allowed`).
- **Turning `private_gfs` OFF deletes every `gfs` and `gfs_legacy` link**
  of the space (and takes a parked blob down); `internal` links keep
  working.
- **Grandfathered links (owner decision 2026-10-04).** Migration 0079 turned
  `private_gfs` ON only for private spaces that already have a link-joined
  household. A private space that only had live invite links starts OFF,
  and those links — minted when every link was relay-redeemable — become
  `gfs_legacy`: listed with that `via`, still redeemable over the relay
  until used up or expired, their code unchanged. The issuer accepts a
  relayed redeem of one into the OFF space, and once the seat is committed
  (the joiner already in `space_instances`) it turns the option ON through
  the owner's own config path (`SpaceService.enable_private_gfs_for_legacy_link`
  → `update_config`: config federation, channel, grants to every member,
  the joiner included). A paired household redeeming one directly needs no
  connection server and leaves the option OFF. No link can be minted as
  `gfs_legacy` (`422`), and while the option is OFF a new `gfs` link is
  still `409 PRIVATE_GFS_OFF`. Links of public / global spaces stayed
  `gfs`.

### The redeem proves the person it names (P5)

Every path that seats a person another household names — an invite-link
redeem (§D2 paired, mesh-routed, §D2b bootstrap), a private invitation's
accept, a follow approval — proves the user id before it seats:
the request carries the person's **identity anchor** (`redeemer_anchor` /
`invitee_anchor` / `user_anchor`, always inside the encrypted payload or the
sealed body, never a routing field) and the host checks
`derive_user_id(the sender household's identity key, anchor) == user_id`
(`space_member_guard.user_id_proven`). The key is the one the host already
holds: the sender's pinned `remote_instances` key, a mesh-only sender's
origin-authenticated mesh claim (it derives to the sender), or a §D2b body's
`identity_pk` (bound to its `instance_id`). A user id is minted as
`derive_user_id(own key, identity_anchor or username)`, so a household can
only ever be seated under ids derived from its own key — never somebody
else's, never one of the host's own people.

The proof is checked **first** — before the re-ACK, the token consume, the
ban and every roster read — and a failure gets the same opaque
`REDEEM_DENY_REASON` (the accept and the follow: the same silent drop) with
the link untouched, so the answer depends only on the requester's own
anchor: no "is / was user X here" probe through a multi-use link. It
replaces the P4 first-come rule (refuse an id held — tombstones included —
under another household), which let whoever redeemed a link under somebody's
id first lock that person out of the space for good. The anchor is
mandatory, with no version fallback (a version is the requester's own
claim, so any fallback would be attacker-downgradable): a redeemer,
invitee or applicant below v_96 can no longer be seated by a v_96 host.
The anchor is never logged.

## Flow — private invite (paired peers)

```mermaid
sequenceDiagram
    autonumber
    participant A as HFS A (admin)
    participant B as HFS B (invitee)
    A->>A: mint invite token
    A->>B: SPACE_PRIVATE_INVITE<br/>(encrypted: space_id,<br/>token, display hint, space_meta)
    Note over B: store the invitation + its snapshot<br/>(content key KEK-wrapped) — no stub
    Note over B: user sees invitation<br/>in UI
    alt user accepts
        Note over B: per-space seating lock held
        B->>B: seat stub + key + roster<br/>from THIS invitation's snapshot
        B->>A: SPACE_PRIVATE_INVITE_ACCEPT
        Note over B: send failed → roll the fresh stub back
        B->>B: mark accepted, expire other<br/>households' invitations
        A->>A: add SpaceRemoteMember
        A->>B: SPACE_MEMBER_JOINED + SPACE_KEY_EXCHANGE
    else user declines
        B->>A: SPACE_PRIVATE_INVITE_DECLINE
    end
```

**Nothing is seated before the accept** (migration 0093). The invitee
household stores the invitation row with the issuer's `space_meta`
(`space_invitations.join_snapshot`; the content key in it KEK-wrapped and
bound to that invitation) and writes no space row, household rows, seats,
pinned key, cover or icon. Accepting seats the stub from that invitation's
own snapshot — owner statement, inviter proof and epoch are checked then,
the statement's freshness judged at the RECEIPT time stored with it (see
[discovery.md](./discovery.md), "An invitation seats nothing until the user
accepts it") — and the §CP.F1 age gate reads the snapshot's `min_age`. The
accept runs under a per-space seating lock shared with the invite-link
redeem and the GFS-mirror subscribe, re-reading the invitation and the space
row inside it, so two joins for one space id never both seat. The stub is
seated BEFORE the ACCEPT goes out, so the host's `SPACE_ROSTER_SNAPSHOT`
(writer cert / key, channel grant) always finds it — the host re-sends that
snapshot in reply to the member's sync BEGIN when its roster digest or
writer cert is behind. A failed seat, or a send that
definitively cannot reach the host (not confirmed, no route, too large),
rolls a fresh stub back and leaves the invitation pending; an ACCEPT parked
for redelivery (durable outbox, relay throttle, mesh retry) reaches the
host later, so the seat and the accept stay. Pending invitations for one
space id from different households coexist and are each listed; after an
accept the ones from any household but the space's owner and the issuer are
expired. A space this household already joined under another owner refuses
the accept (`403`), and so does an invitation whose owner no longer
resolves as it did on receipt (never seated under the issuer instead) or
whose sealed content key does not open here. An invitation that could only
be refused is dropped on receipt; so is one over the receive-side caps (50
pending per issuing household, 20 per space id and issuing household, with
or without a snapshot; rows pending over 90 days stop counting). A new
invitation from the same household to the same user for the same space
supersedes the older one, and an accept answers the issuer's other pending
ones to that user. Answering an invitation drops its snapshot. At startup,
stubs older builds pre-seated for invitations nobody here accepted are
dropped with their snapshot-less pending invitations, so the real owner can
invite again — never a GFS-mirror stub (mirror provenance or a recorded
GFS seat), whose teardown is the mirror's.

**Validated as of receipt.** An invitation's owner statement, inviter proof
and authority key are checked as of its RECEIPT time (`received_at_ms` in the
local, KEK-protected snapshot), not at the accept. An invitation left pending
for a long time can therefore still be accepted after the owner rotated its
authority key: the household seats the stub on the key the snapshot names and
learns the current key through the normal sync / rotation catch-up afterwards.
If the owner no longer resolves as it did on receipt, the accept is refused
and the user needs a new invitation.

### Private invite over the federation mesh (v_6+)

The sealed `SPACE_PRIVATE_INVITE` payload carries `host_identity_pk` —
the inviting household's Ed25519 identity public key. A mesh invitee never
pairs with the host, so this is the only way it can later verify the
host's signatures on the §25.6 catch-up stream; it is kept with the
invitation and persisted on the space stub at the user's accept, only when
`derive_instance_id(pk)` matches the authenticated sender. Absent on an older sender (the field is additive, no capability
bump — a receiver that finds it missing keeps the previous behaviour). See
[`sync.md` → "Authenticating a chunk from an unpaired
host"](sync.md#authenticating-a-chunk-from-an-unpaired-host).


When the invitee's household is **not** directly paired with the
admin, `SpaceService` falls back to mesh routing transparently —
the four private-invite envelopes (`SPACE_PRIVATE_INVITE`,
`_ACCEPT`, `_DECLINE`, `SPACE_REMOTE_MEMBER_REMOVED`) ride
`SPACE_ROUTED` along a chain of confirmed v_6+ peers discovered
via `SPACE_FIND_ROUTE` / `SPACE_ROUTE_FOUND`. Each direction is
its own forward leg with a fresh discovery (the admin / invitee
may take arbitrary time between actions, so we don't try to keep
the reply-leg ephemerals warm). The same rule holds for a routed
leg that is *not* a short request/response — a §25.6 catch-up
stream re-consults discovery per chunk and therefore re-keys
through the origin's cache expiry rather than holding one
ephemeral open for the whole stream (see
[`../crypto.md`](../crypto.md) → "Routed-envelope seal"). See [`spaces.md` → "Mesh routing
(SPACE_ROUTED)"](spaces.md#mesh-routing-space_routed) for the
envelope shape; the inner event payload is unchanged.

If neither a direct pair nor a discovered mesh route reaches the
invitee, `invite_remote_user` raises `SpacePermissionError("no
path to invitee household")` — operators see the same 422
response they'd get today for an unconfirmed peer. SPA picker
extensions to surface mesh-only invitees are an explicit
follow-up; today the picker still lists confirmed-pair members
only. Indirect invites use the receiver-initiated
[`socialhome://invite#…` token-redeem flow](#token-based-invite-redeem-receiver-initiated-no-admin-approval--the-token-is-the-approval)
instead.

## Flow — join request via GFS relay

Used when a user wants to join a public space hosted on an HFS they
aren't paired with. The GFS forwards the opaque `_VIA` envelope
without ever decrypting it.

The host files a `SPACE_JOIN_REQUEST` (direct or relayed) only for a
live `public` / `global` space **it hosts** whose join mode takes
requests (not `invite_only`), from an applicant not banned there. A
request for a `private` space (joined by invite only), a `household`
space (this household's people only), a space another household hosts,
or an unknown / dissolved id is dropped with a WARNING — nothing is
filed and no admin is notified. The local route
`POST /api/spaces/{id}/join-requests` applies the same tier rule to the
host's own users (see [api.md](../api.md)).

**Who may answer a request.** Both households keep a copy of a
cross-household request under the same `request_id`, and each copy names
the *other* party in `remote_applicant_instance_id`: the host's copy names
the applicant household, the applicant's copy names the host the request
went to (an "Ask to join", or a redeem / invitation accept the host turned
into a request). An answer is taken only from that household, in its
direction, and only while the request is still `pending`:

| Answer | Sender must be | Lands on |
|---|---|---|
| `SPACE_JOIN_REQUEST_APPROVED` / `_DENIED` / `_EXPIRED` | the host named on the applicant's copy | the applicant's copy (never a host's copy) |
| `SPACE_JOIN_REQUEST_WITHDRAWN` | the applicant household named on the host's copy | the host's copy (a space this household owns, or an admin elevation it filed) |
| `SPACE_JOIN_REQUEST_REPLY_VIA` | as for the `status` it carries | as for that status |

The sender is the envelope's `from_instance`, which the §24.11 pipeline
proved by signature. That holds on every transport an answer travels
today: direct, the GFS envelope relay (the whole signed envelope rides
inside the seal) and the mesh (`SPACE_ROUTED` dispatches the inner event
with the authenticated origin). A `space_id` in the answer must match the
request's. Anything else — a third household that learnt the id, an
applicant approving its own request on the host (which would let
`has_approved_join_request` seat it in a local community past the admins
and the area check), an answer to a local user's request, an answer naming
another space — is dropped with a WARNING naming the sender and the
request: no state change, no event. A relay forwarding a `_REPLY_VIA` in
its own name is not the host and is dropped the same way.

```mermaid
sequenceDiagram
    autonumber
    participant U as HFS U (user)
    participant G as GFS
    participant H as HFS H (host)
    U->>G: SPACE_JOIN_REQUEST_VIA<br/>(recipient_instance_id)
    G->>H: SPACE_JOIN_REQUEST
    Note over H: admin reviews queue
    alt approve
        H->>G: SPACE_JOIN_REQUEST_REPLY_VIA<br/>(APPROVED, key material)
        G->>U: SPACE_JOIN_REQUEST_APPROVED
        Note over U,H: direct peering established
    else deny
        H->>G: SPACE_JOIN_REQUEST_REPLY_VIA<br/>(DENIED)
        G->>U: SPACE_JOIN_REQUEST_DENIED
    end
```

## Receiver-side handoff (SPA)

The SPA layers three equivalent artifacts on top of the same backend
invite token so the receiver can choose the easiest channel:

- **Invite code** — `socialhome://invite#<base64url(JSON)>`. Single-line,
  chat-safe. The receiver pastes it into their own Social Home's
  Spaces → "Join with invite code" card. The payload sits in the URL
  fragment so a stray paste into a browser address bar never sends the
  token to anyone's server logs.
- **Link** — an HTTPS URL anchored on the issuer's `document.baseURI`
  (so the HA Supervisor ingress prefix is honoured rather than skipped).
  Lands on `SpaceJoinLanding` which redeems the token via
  `POST /api/spaces/join`. When the receiver follows this link from
  the wrong instance, the landing renders the same token back as an
  invite code + QR so the receiver can finish the handoff on their own
  home.
- **QR** — encodes the `socialhome://invite#…` form. For same-room
  handoffs.

**What actually travels in the redeem.** `token` is the only required
field, but it is no longer the only one. For a code minted on another
household the SPA also sends `issuer_instance_id` — which is what turns
a local `accept_invite_token` into a §D2 cross-instance redeem — and
`space_id`. For a code from a household this one has never met, the §D2b
bootstrap block rides along too: `issuer_identity_pk`,
`issuer_keywrap_pk` and `issuer_keywrap_sig` (all three required for the
block to count at all), `issuer_proto_version`, `expires_at`, and `gfs`,
the base URL of the connection server that served the invite. Eight
fields, and each one earns its place: the keys are what the redeem is
sealed to and verified against, and `gfs` is the only address either
side has. They are used **only** when neither a direct pairing nor a
mesh route reaches the issuer — both are strictly better and are tried
first. The remaining metadata in the encoded JSON
(`space_display_hint`, `issuer_instance_url`) is for client-side preview
and wrong-instance detection only, and is never sent.

**The wrong-instance fallback fetches a complete code.** When the
receiver opens a `/join` link while signed in to a different household,
the landing page cannot redeem — but it can hand the receiver something
their own home *can* act on. It calls the public
`GET /api/invite-links/{token}/code` on the issuing household, which
answers `200 {"code": "socialhome://invite#<blob>"}` for a live link and
`404` for anything else, and renders that as copyable text + QR. The
endpoint needs no auth because the token is already the credential —
anyone holding it can redeem the link — and it is per-IP rate limited so
the token space cannot be walked. Without it the fallback could only
echo the bare token back, which carries no keys and no relay and is
therefore a dead end for exactly the receiver who needs it most.

## Zero-leak guarantee (§D1b)

Every field that would identify which space, which invitee, or which
admin is inside the encrypted payload. GFS sees only:

- `event_type` (category, not target)
- `from_instance` / `to_instance` (routing)
- `epoch` (for replay cache)

This holds even when both the inviter and invitee are brand-new to
each other — the invitation carries enough material for the invitee
to pair with the host after accepting, not before.

## Removal

`SPACE_REMOTE_MEMBER_REMOVED` is the counterpart to
`SPACE_MEMBER_LEFT` for cross-household membership: when an admin
removes a remote user, the host broadcasts this event to the user's
home instance so the UI clears local state.

## Implementation

Backend (federation + persistence):

- `socialhome/services/federation_inbound/space_invites.py` —
  inbound handlers.
- `socialhome/federation/private_invite_handler.py` — encrypted
  private-invite logic.
- `socialhome/services/space_service.py` —
  `invite_remote_user()`, `accept_remote_invite()`,
  `decline_remote_invite()`, `request_join_remote()`,
  `create_invite_token()`, `accept_invite_token()`.
- `socialhome/repositories/space_invitation_repo.py` — pending
  invitations.
- `socialhome/routes/spaces.py` — REST endpoints
  (`/api/spaces/{id}/invite-tokens`, `/api/spaces/{id}/remote-invites`,
  `/api/spaces/join`, `/api/remote_invites/{token}/accept|decline`).
- `socialhome/federation/invite_token_redeem.py` — receiver-side
  coordinator for the ``SPACE_INVITE_TOKEN_REDEEM`` /
  ``_ACK`` / ``_DENY`` round-trip; transparently ships via
  ``SPACE_ROUTED`` for non-paired issuers and falls back to direct
  delivery for paired ones.
  Its `handle_bootstrap_body` validates and answers the bootstrap bodies
  the relay leg delivers.
- `socialhome/services/gfs_relay_inbound.py` — the inbound end of the
  relay leg: `GfsRelayInbound.handle_frame` throttles, unseals, hands a
  `space_relay_envelope` (from a link-joined or an opted-in paired peer)
  to the §24.11 pipeline and bootstrap bodies to the coordinator; it
  exposes the delivering server as `RELAY_DELIVERED_VIA` (our own
  `gfs_connections.id`) for the duration of the dispatch.
- `socialhome/federation/gfs_relay_transport.py` — `GfsRelayTransport`,
  the third `TransportStrategy` tier: seals a §24.11 envelope to a
  link-joined peer's key-wrap key and hands it to the connection server
  that introduced the pair. Selected in
  `socialhome/federation/transport.py` for `source = space_session`, and
  as the last-resort fallback for an opted-in paired peer (below).
- `socialhome/services/gfs_envelope_sender.py` — the
  `POST {gfs}/gfs/envelope` carrier, shared by the redeem handshake and
  the delivery leg (one HTTP client, one capability cache).

SPA (issuer + receiver side):

- `client/src/lib/spaceInviteCode.ts` — `socialhome://invite#…`
  build / decode. Decoder accepts the URI form, raw JSON, and bare
  hex tokens.
- `client/src/components/SpaceInviteDialog.tsx` — issuer-side share
  dialog with code / link / QR.
- `client/src/components/RemoteInviteDialog.tsx` — admin-side
  targeted-peer picker over `/api/friends`.
- `client/src/features/spaces/SpaceJoinByCodeCard.tsx` — receiver-side
  paste-or-scan card on the Spaces dashboard.
- `client/src/features/spaces/SpaceJoinLanding.tsx` — legacy
  `/join?token=…` deep-link handler with wrong-instance fallback.

## Spec references

§D1b (zero-leak cross-household invites),
§25.8.20 (session keys in accepted invites),
§25.8.21 (encryption-first rule).
