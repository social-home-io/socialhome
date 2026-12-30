# Cryptography

This document describes every cryptographic primitive Social Home uses,
where each one lives in the code, how keys are stored at rest, what the
wire formats look like, and the path forward to post-quantum (PQ)
cryptography.

> **Status (2026-04-18):** classical crypto is in production shape.
> The hybrid Ed25519 + ML-DSA-65 signature path is wired end-to-end
> behind `Config.federation_sig_suite = "ed25519+mldsa65"` and a
> manually-installed `liboqs-python` package (PyPI rejects the direct
> URL ref so it can't ship as a `socialhome[pq]` extra — see Operator
> checklist below for the install command).
> Further PQ work (ML-KEM for pairing, PQ VAPID) is tracked in
> [§ Post-quantum migration path](#post-quantum-migration-path) below.

## Threat model

Social Home is a federated social network for households. Each
deployment (a household's instance) is a trust boundary. The crypto
layer protects three things:

1. **Authenticity** — a paired peer's admin can prove that a federation
   envelope really came from them. Ed25519 identity signatures today.
2. **Confidentiality** — post bodies, DM contents, space content, and
   pairing key exchanges never appear in plaintext on the network.
   Per-pair AES-256-GCM session keys today.
3. **Forward secrecy (bounded)** — a compromised peer's keys can't
   retroactively decrypt envelopes sent by other pairs. Each pair has
   its own directional keys; the KEK on disk encrypts them at rest.

Explicit non-goals:

* **Deniability / OTR-style forward secrecy** — we don't rotate per-
  message keys. §12.5 DM relay is the closest thing to deniability.
* **Hiding federation metadata from a global adversary** — the GFS
  necessarily sees `space_id` (to fan out), `event_type`, payload size and
  timing, the subscriber set (it is the directory) and source IPs. Content
  stays opaque to it.

  Since v_96 a space's content reaches a GFS only through the space's
  opaque channel (`/gfs/channels/*`: the frame names a channel id, never
  the space, and `publish-anon` names no household); the space-keyed relay
  (`POST /gfs/publish` and its siblings) is gone on both sides — the GFS
  routes answer `404` since P7.

  Hiding the *publishing household's identity* from the GFS is **a goal,
  and it is met on the wire**: `POST /gfs/channels/publish-anon` carries
  the channel id, a timestamp, a nonce, the epoch and the ciphertext,
  signed with the channel writer key — no household key, no
  `from_instance` — and the fan-out frame carries no `from_instance`
  either. The guarantee is precise and worth stating honestly: the GFS does
  not **require, store, log or forward** the publishing household's
  identity. It is *not* "the GFS cannot learn it" — a household normally
  holds an authenticated WebSocket to the same GFS from the same IP, so an
  operator can correlate a publish's source IP, timing and size with that
  session. No protocol change closes that short of a mix/onion egress,
  which is out of scope.
* **Anonymity** — instance IDs are derived from identity public keys
  and are persistent. Users consent to this by accepting the pairing.

The fourth concern that showed up recently — **quantum adversaries
harvesting traffic now to decrypt later** — is what the PQ migration
addresses. See the last section of this document.

## Primitives in use

| Primitive | Algorithm | Key size | Purpose | Source |
|-----------|-----------|----------|---------|--------|
| Identity signatures | Ed25519 | 256-bit | Federation envelopes, user-identity assertions, space config, SDP | `socialhome/crypto.py` |
| Identity signatures (PQ, optional) | ML-DSA-65 (FIPS 204) | 1952-byte pk / 4032-byte sk | Hybrid signature when suite is `ed25519+mldsa65` | `socialhome/federation/pq_signer.py` |
| Key agreement | X25519 (ECDH) | 256-bit | Pairing-time session key derivation | `socialhome/federation/pairing_coordinator.py` |
| Key agreement (ECIES) | X25519 + HKDF-SHA256 + AES-256-GCM | 256-bit | Sealed wall-panel connect claim (suite `x25519-hkdf-sha256-aes256gcm`) | `socialhome/dashboard/claim_seal.py` |
| Key agreement (ECIES, browser) | P-256 ECDH + HKDF-SHA256 + AES-256-GCM | 256-bit | Who shared a public highlight, sealed to the viewer's ephemeral WebCrypto key (suite `p256-hkdf-sha256-aes256gcm`, info `sh-highlight-public-profile:v1`, AAD the highlight id). P-256 because X25519 is not in every supported browser's WebCrypto yet; the PQ lever is the same as for every ECDH here (a hybrid suite on this tag) | `socialhome/services/highlight_public_profile.py`, `client/gfs/sealed_profile.ts` |
| Key agreement (browser, link-bound) | P-256 ECDH + link secret → HKDF-SHA256 → AES-256-GCM | 256-bit | The whole public highlight stream, sealed to the viewer's ephemeral WebCrypto key and the per-link secret in the URL fragment (suite `p256+link-hkdf-sha256-aes256gcm`, info `sh-highlight-public-stream:v1`, salt the link secret, nonce a 96-bit frame counter, AAD the highlight id). The link secret is `HKDF-SHA256(identity seed, info "sh-highlight-link:v1" ‖ highlight ‖ token)` — never sent to a server, so the GFS that minted the token can't open the stream | `socialhome/services/highlight_public_seal.py`, `client/gfs/stream_seal.ts` |
| Symmetric AEAD | AES-256-GCM | 256-bit | Federation payloads, space content, KEK wrap | `cryptography.hazmat.primitives.ciphers.aead.AESGCM` |
| Content address (GFS space media cache) | SHA-256, scope-bound | 128-bit collision (PQ: Grover-bounded preimage) | A space file's ciphertext, uploaded to a GFS media cache, is addressed by `sha256("sm1|" + scope_kind + "|" + scope_id + "|" + ciphertext)` (address suite `addr_suite: "sm1"` in the signed upload claim; unknown suites refused — `UnsupportedSpaceMediaAddrSuite`, the header codec answers 400). Binding the scope makes the same ciphertext a different address in every space or channel, so a party who fetched it can't store it first under its own scope at that space's address. The GFS recomputes it on upload; a reader verifies it with the scope id it knows. A new construction ships as a sibling suite | `socialhome/domain/gfs_space_media.py` (`space_media_address`) |
| Symmetric AEAD (public moment media, v_63) | AES-256-GCM over a padded plaintext | 256-bit | A public moment's photo / video, sealed once under `HKDF(item_key, "sh-moment-media:v1|" + role)`; plaintext `u32 length ‖ file ‖ zeros` up to a 64 KB…8 MB bucket; AAD binds suite, author, moment id and role; the blob is addressed by its SHA-256 (suite `media_suite: "aesgcm-256-pad"`, unknown refused — `UnsupportedMediaSuite`). Role `share` is a moment's **share copy** (text, timestamps, author name, media descriptor; 4 KB bucket) that a per-moment share link opens; the link's fragment carries the moment's item key — never the generation or step key — so it opens that one moment | `socialhome/moment_public_media.py`, `client/gfs/moment_seal.ts` |
| Symmetric AEAD (space media in a GFS cache, v_80) | AES-256-GCM over a padded plaintext, deterministic nonce | 256-bit | A space file (post picture, calendar cover, gallery item) for households that read the space through a GFS, sealed once under `HKDF(epoch content key, "sh-space-media:v1")`; nonce derived from the file name and the file's SHA-256 (a re-seal is the byte-identical blob); same padding buckets as moment media; AAD binds suite, space id, epoch and file name; addressed by its scope-bound `sm1` hash (suite `aesgcm-256-pad-det`, unknown refused — `UnsupportedSpaceMediaSuite`). v_97: a file over 8 MiB is sealed in 8 MiB pieces under the name `filename#i/N` (AAD and nonce), addressed by `sm1p` (a file address committing to every sealed piece's SHA-256, each piece's derived from it; the GFS checks a piece against its manifest proof; unknown address suites refused — `UnsupportedSpaceMediaAddrSuite`). See [Space media in a GFS cache](#space-media-in-a-gfs-cache-aesgcm-256-pad-det) | `socialhome/space_media_seal.py` |
| Symmetric AEAD (public moments, v_62) | AES-256-GCM, 96-bit random nonce; HKDF-SHA256 ratchet + item keys | 256-bit | A public moment sealed before it reaches a GFS under its **item key** `HKDF(step key, "sh-moment-item:v1|" + moment_id)`; the step key ratchets daily `K(g, s+1) = HKDF(K(g, s), "sh-moment-ratchet:v1")` from a random per-author generation root (holders keep only the newest step). Suite `seal_suite: "aesgcm-256"`, AAD `socialhome/moment-public/v2\|suite\|author\|key_gen\|key_step\|moment_id`; the author's household signs the envelope (ciphertext + key id + moment id). The step key reaches each follower household through the static key-wrap seal (`kem_suite: "x25519"`) with `key_suite: "aesgcm-256"` (the space content-key tag). Unknown suites refused (`UnsupportedMomentSealSuite`) | `socialhome/moment_public_seal.py`, `socialhome/services/moment_public_key_outbound.py`, `socialhome/services/moment_public_key_inbound.py` |
| Symmetric AEAD (multi-recipient mailbox frames, v_91) | AES-256-GCM under a fresh random key, wrapped per recipient with the static-recipient seal (X25519 ECIES); SHA-256 audience tags | 256-bit | One space event uploaded once for many member households' GFS mailboxes. A fresh random 32-byte key *K* per upload attempt seals the body `{mr_suite: "mr-wrap-aesgcm-256", ciphertext}` (the relay plaintext padded to a size bucket, AAD `"sh-mr-body:v1\n" + mr_suite`) — the whole signed inner envelope, whose payload rides inside as-is (no second seal; a receiver takes an unencrypted payload only on a frame its mailbox opened as multi); *K* is wrapped to each recipient mailbox's key-wrap key with `seal_to_keywrap` (`kem_suite: "x25519"`). Unknown `mr_suite` refused (`UnsupportedMrSuite`), unknown wrap `kem_suite` refused (`UnsupportedKemSuite`). No space key involved. See [Multi-recipient mailbox frames](#multi-recipient-mailbox-frames-mr-wrap-aesgcm-256-v_91) | `socialhome/federation/multi_recipient.py`, `socialhome/federation/keywrap_seal.py` |
| Blind signature (Privacy Pass) | RSA blind signatures, RFC 9474 `RSABSSA-SHA384-PSS-Deterministic` (Privacy Pass token type 0x0002, RFC 9578 §6) | 2048-bit modulus | Anonymous GFS mailbox registration tickets (suite `privacypass-blindrsa2048-sha384-pss`): a registered household fetches blind-signed tokens, a new mailbox spends one. See [Mailbox registration tickets](#mailbox-registration-tickets-privacypass-blindrsa2048-sha384-pss) | `socialhome/privacy_pass.py`, `socialhome/global_server/mailbox_tickets.py` |
| KDF | HKDF-SHA256 | 32-byte output | Session-key derivation, KEK derivation | `cryptography.hazmat.primitives.kdf.hkdf` |
| Sync page (state commitment, v_95) | SHA-256 leaves / 256 buckets / root, signed Ed25519 by the space authority | 128-bit collision (PQ: Grover-bounded preimage) | A commitment to a space's committed rows: `leaf = SHA-256("sh-sync-leaf:v1:" ‖ canonical commit form)`, bucket = first byte of `SHA-256("sh-sync-rkey:v1:" ‖ resource ‖ 0 ‖ id)`, `root = SHA-256("sh-sync-root:v1:" ‖ 256 bucket hashes)`; the header is signed with `sign_authority_event` (event type `space_sync_page`, its own `authority_sig_suite`) and carries `page_suite: "sha256-b256-c1"` (hash, bucket count, commit-form revision; unknown refused — `UnsupportedPageSuite`). Travels as `SPACE_SYNC_PAGE`, sealed under the space content key (AES-256-GCM via `encrypt_chunk`, AAD `space_id:epoch:page:push`) with its own `seal_suite` (`PAGE_SEAL_SUITE_AESGCM_256`, `SUPPORTED_PAGE_SEAL_SUITES`, unknown refused — `UnsupportedPageSealSuite`). A new commit form or bucket count is a sibling suite | `socialhome/sync_page.py`, `socialhome/federation/sync/space/pages.py` |
| File hash (space content, v_85) | SHA-256 | 128-bit collision (PQ: Grover-bounded preimage) | Every space item with files carries `files: {name: {h}}` + `files_suite: "sha256"` inside its encrypted payload / §25.6 record; `SPACE_MEDIA_BLOB` carries `h` + `h_suite`. Receivers store a hashed file as `sc-` + `sha256("space-content" ‖ space ‖ h)[:40]` and refuse bytes that do not hash to `h`; an unknown or missing suite rejects the map whole (`UnsupportedFileHashSuite`) and the item keeps the legacy sender-bound names. A new hash ships as a sibling suite | `socialhome/domain/file_hashes.py`, `socialhome/services/media_file_hasher.py` |
| MAC (known-device cookie) | HKDF-SHA256 → HMAC-SHA256 | 256-bit (PQ: Grover-bounded, ~128-bit) | Marks a browser a person signed in on, so its login attempts count apart (`docs/api.md`, Rate limits). Made and checked by wirehawk's `KnownDevices` over expiry, a random device id, the scheme and the normalized username, under `HKDF-Expand(identity seed, info "sh-known-device-v1")`. No login and no session. Only this household issues and reads it (no wire shape between households, so no suite field): a new algorithm just makes every device sign in once more | `socialhome/login_throttle.py` |
| MAC (web address receipt, v_97) | HKDF-SHA256 → HMAC-SHA256 | 256-bit (PQ: Grover-bounded, ~128-bit) | Proves an announced web address belongs to the household (owner 2026-11-28, decision C; Fable round 3, I3): the inbox answers a binary media body — and every validated JSON envelope from a household met through a GFS — with `web_receipt = {suite: "hkdf-sha256+hmac-sha256", mac}`, `mac = HMAC-SHA256(HKDF-SHA256(pair session key, info "socialhome/web-address-receipt/v1"), msg_id)` under the directional key the chunk was sealed with. No media goes to an announced address before it proved itself: the first contact is one sealed `INSTANCE_CAPABILITIES_UPDATED` probe whose answer must carry a valid receipt within 10 s, else the address is refused. A proven address is refused on a 2xx without a valid receipt or a 4xx other than 429, and only backed off when busy or down. A refusal holds the address's host for that household for an hour. Unknown or missing suite refused (`UnsupportedReceiptSuite`, `SUPPORTED_RECEIPT_SUITES`) | `socialhome/federation/web_address.py` |
| Hash | SHA-256 | 256-bit | Instance/space/user ID derivation, token hashing, space-page version hashes (`sha256:` suite-prefixed over title + content + cover — they recognise versions, never order them; receivers reject any other prefix, v_48) | `hashlib.sha256`, `socialhome/domain/page_version.py` |
| MAC | HMAC-SHA256 | 256-bit | Relay path selection (`keyed_hash`) | `socialhome/crypto.py` |
| MAC | HMAC-SHA1 | 160-bit | TURN credential generation (coturn REST API) | `socialhome/routes/calls.py` |
| Password hash | scrypt | N=2^14, r=8, p=1 | Standalone-mode user passwords | `socialhome/platform/standalone/adapter.py` |
| Web Push | VAPID (P-256 ECDSA) | P-256 | Push-notification JWT signing | `socialhome/services/push_service.py` |

### Ed25519 public keys: small-order points are refused

OpenSSL (and so `cryptography`) loads any 32-byte Ed25519 public key,
including the 8 small-order points of the curve's torsion subgroup and
their non-canonical `y ≥ p` aliases. Under such a key a signature can be
forged for any message without a private key — e.g. key `01 00…00` with
signature `01 00…00 ‖ 00…00` verifies everything. Nobody holds a real key
of that shape, so Social Home refuses them everywhere:

- `crypto.verify_ed25519` — the single Ed25519 verifier every signature
  path calls (federation envelopes, pairing, GFS household and cluster
  frames, space authority certs, writer certs, user assertions, SDP,
  capability blocks, …) — returns `False` for a small-order key before the
  library sees it;
- `crypto.is_valid_ed25519_public_key` is the shared check for keys an
  operator approves (GFS cluster `POST /admin/api/cluster/peers` → 422
  `invalid_public_key`).

The check is `y mod p ∈ {0, 1, p−1, ±y₈}` (the y-coordinates of the 8
torsion points; the sign bit is irrelevant) — the same set libsodium's
`has_small_order` blacklists. Mixed-order keys are not refused: a forgery
under one still needs the prime-order part's private key.

### Quantum safety at a glance

- **Quantum-safe today:** AES-256-GCM (Grover ⇒ effective 128-bit),
  SHA-256, HKDF-SHA256, HMAC-SHA256, scrypt.
- **Vulnerable to Shor's algorithm:** Ed25519 (signatures), X25519
  (key agreement), P-256 ECDSA (VAPID), RSA-2048 blind signatures (GFS
  mailbox tickets — a forger mints mailboxes, nothing is decrypted; the
  unlinkability of issued tickets is information-theoretic and survives).

### Canonical JSON

Most signed shapes below sign "canonical JSON": sorted keys, compact
separators (`,` and `:`), and ASCII only — every non-ASCII character as a
`\uXXXX` escape (an emoji as its surrogate pair), floats in Python's
`repr` form (`5e-05`, `1e+16`). A verifier rebuilds these bytes from the
parsed fields, so both sides must produce them exactly.
`socialhome/canonical_json.py` is the one place that does:
`canonical_bytes` / `canonical_str` for that form, `canonical_utf8_*` for
the few shapes first signed with raw UTF-8 (the moment origin signature,
the page version hash, the author-profile item), and `legacy_json_dumps`
for the remaining pre-existing shapes with other arguments. Everything
else in the code uses nbjson, which cannot produce this form (no
`ensure_ascii`, different small-float text); the federation envelope,
the space sync stream and pairing were born orjson and sign its bytes,
which nbjson (orjson-compatible) writes byte for byte the same.
Golden vectors in `tests/test_canonical_json.py` pin the bytes.

## Where each primitive is used

**Identity** — every instance mints an Ed25519 keypair at first start
(`identity_bootstrap.py`). The seed is KEK-encrypted and stored in
`instance_identity.identity_private_key`; the public key is the basis
for `instance_id = base32(SHA256(pk)[:20])`. When
`federation_sig_suite = "ed25519+mldsa65"`, a second (ML-DSA-65) key is
minted and stored in `pq_private_key` / `pq_public_key`.

**Federation envelopes** — `FederationService.send_event` builds an
envelope, AES-256-GCM-encrypts the payload under the per-pair session
key, and signs the envelope bytes with every algorithm in the peer's
negotiated `sig_suite`. See `federation/encoder.py`. The wire format is:

```json
{
  "msg_id":            "<uuid4>",
  "event_type":        "dm_message",
  "from_instance":     "<own instance_id>",
  "to_instance":       "<peer instance_id>",
  "timestamp":         "2026-04-18T12:34:56+00:00",
  "encrypted_payload": "<b64url(nonce)>:<b64url(ct+tag)>",
  "space_id":          null,
  "proto_version":     1,
  "sig_suite":         "ed25519" | "ed25519+mldsa65",
  "signatures": {
    "ed25519":  "<b64url Ed25519 sig>",
    "mldsa65":  "<b64url ML-DSA-65 sig>"
  }
}
```

The `signatures` map's key set is enforced to equal the algorithms
parsed from `sig_suite`. Verification is **AND across all algorithms**
(see `encoder.verify_signatures_all`): an attacker must break every
algorithm in the suite, not just one.

**Redelivery re-signs (fresh `timestamp`, same `msg_id`).** The §24.11
pipeline rejects any envelope whose `timestamp` is outside ±300 s. A
queued event redelivered from the outbox days later would fail that gate,
so `FederationService.resign_for_redelivery` rebuilds the envelope with a
fresh `timestamp` and re-signs it (same `msg_id`, same `encrypted_payload`,
same `sig_suite`) on every retry — otherwise structural / security events
in `NEVER_DROP` (bans, key revocations, `SPACE_DISSOLVED`) would be silently
lost to any peer offline more than 5 minutes. The `msg_id` is preserved, so
the receiver's replay cache still dedupes a redelivery whose `2xx` ack was
lost. Because re-signed retries pass the timestamp gate, the replay-dedup
window (`REPLAY_CACHE_WINDOW`, 24 h) is deliberately sized to outlast the
outbox's max jittered redelivery interval (~5.2 h) so a lost-ack retry is
caught by replay rather than applied twice. The re-sign uses the sender's
own signing key — an attacker who captures the bytes still cannot move the
timestamp window themselves (the signature covers `timestamp`).

### Multi-recipient mailbox frames (`mr-wrap-aesgcm-256`, v_91)

A space event whose bytes are identical for every member household that
reaches the space through the same GFS goes up **once**
(`POST /gfs/envelope/multi`). The body is sealed once under a fresh random
32-byte key *K* (AES-256-GCM, AAD `"sh-mr-body:v1\n" + mr_suite`), and *K*
is wrapped to each recipient mailbox's key-wrap key with the same
static-recipient seal a single mailbox frame uses (`seal_to_keywrap`:
ephemeral X25519, HKDF-SHA256, AES-GCM; its own `kem_suite`). The GFS keeps
each wrap with that mailbox's reference and pushes body + wrap; it sees the
mailbox list, one opaque wrap per mailbox, time, size bucket and IP — never
the space, an instance id, the event type or content. No space key or epoch
is involved, so holding a space's content key opens nothing.

- **Two suite checks.** A receiver refuses an unknown `mr_suite`
  (`UnsupportedMrSuite`) before anything else, and an unknown wrap
  `kem_suite` (`UnsupportedKemSuite`, the seal's own check). The PQ
  migration swaps the wrap's `kem_suite` (`x25519+mlkem768`); the body
  suite is symmetric and stays.
- **Audience binding.** Every recipient learns *K*, so the inner envelope's
  signed `to_instance` is `"*:" + ".".join(tags)`, one tag per intended
  recipient household, sorted:
  `tag = b64url(SHA-256("sh-mr-to:v1\n" + instance_id)[:4])` — unkeyed,
  because it sits inside the body the GFS cannot open. A receiver takes the
  frame only when its own tag is listed, so a recipient cannot re-wrap *K*
  and push the frame to a household the sender left out. An envelope whose
  `to_instance` starts with `*` is refused on every other path, and a
  multi frame carries only `MULTI_EVENT_TYPES` (the seat vocabulary minus
  single-recipient, key-carrying, pairwise-stream and routing types).
- **Signed `ed25519` only.** One body serves every recipient, so it cannot
  follow a per-pair negotiated `sig_suite`: v_91 multi frames are signed
  `sig_suite: "ed25519"`. When the hybrid suite (`ed25519+mldsa65`) ships, a
  sender holding a PQ key MUST sign its multi frames hybrid, and receivers
  MUST refuse an ed25519-only multi frame from a sender whose PQ key they
  hold — otherwise the multi path is a downgrade around the hybrid.

**Pairing** — `PairingCoordinator.initiate/accept/confirm` runs a QR-
flow with an ephemeral X25519 ECDH. Two directional keys fall out via
HKDF-SHA256; each is AES-256-GCM-wrapped under the local KEK and
stored in `remote_instances.key_self_to_remote` /
`key_remote_to_self`. The QR payload carries `sig_suite` and
optionally `pq_identity_pk`; the receiver negotiates the intersection
(`crypto_suite.negotiate`) so a classical peer talking to a hybrid peer
settles on classical for that pair.

**Space content** — `SpaceContentEncryption` in
`services/space_crypto_service.py` owns an AES-256-GCM key per space
per epoch. Epochs rotate on membership change; old keys are retained
for historical decryption. `space_id` is the GCM AAD so a key lifted
from one space can't decrypt another. Each epoch row also records
`rotated_by` — the household that minted it — so that when delegation
is enabled two admins can rotate to the same epoch concurrently (owner
offline) and still converge: `import_key` keeps the key whose
`rotated_by` sorts lexicographically smallest at a given
`(space_id, epoch)`, deterministically on every receiver. A NULL
`rotated_by` (legacy/owner-minted, or a pre-rotation peer) never
clobbers a stamped row; both-NULL degrades to last-writer-wins.
Because a rekey *pins* the epoch onto its key, the `SPACE_KEY_EXCHANGE_REKEY`
that ships it is **space-authority-signed** (`authority_sig` over the inner
`space_content_key` meta, same `sign_authority_event` helper as
`SPACE_CONFIG_CHANGED`): the receiver imports only when the sender is the
space owner (`from_instance == owner_instance_id`, back-compat) or the
signature verifies against `spaces.identity_public_key` — so a relay or
removed ex-member can't hijack the content key. An authority-signed rekey
with a blank `rotated_by` is rejected (the smallest-wins tiebreak compares
only authenticated, non-empty minter ids).

**GFS-carried space content** (`services/gfs_member_publish_service.py`,
`services/space_public_outbound.py` / `space_public_inbound.py`) — since
v_96 every item a GFS carries for a space rides the space's opaque channel
(see "Opaque channels" below): the item inner is encrypted under the
space's epoch content key (`SpaceContentEncryption.encrypt`) and signed per
author (`space_item_author` / `space_public_author.build_signed_author_inner`);
the host's authority items (a removal, an approved post, a remote author's
post it puts there) add the **space-authority signature inside the
ciphertext** over `{epoch, inner}` (`space_channel_authority`,
`authority_sig.py`), never on the outer frame. The GFS sees a channel id,
an epoch and a ciphertext in a size bucket; it verifies only the channel
writer key's signature (pinned by the channel key) and fans out to the
channel's seats. The publish is **anonymous**, so the fan-out reaches every
seat, the publisher's own included; a household that gets its own item back
drops it on the id / self-echo guard. Receivers take attribution from the
encrypted, signed inner only.

**Removed in v_96:** the space-keyed relay (`POST /gfs/publish`, the
`space_post_public` envelope authority-signed on the outside, routed by
`space_id`), the GFS subscriber key handoff
(`space_subscriber_key_handoff`, sealed to a follower's key-wrap key and
fanned to every `space_subscribers` seat), the targeted `to` delivery and
the new-follower `space_author_profiles_bundle`. A follower is a member
with the read-only role: it gets the content key by federation like any
member (sealed per peer, or in the redeem ACK) and reads names from the
roster.

The residual limits, stated plainly: the GFS sees a channel id, the epoch
(offset per channel), payload size and timing; it can correlate a publish
with a household's own authenticated WebSocket session by IP/timing; and a
per-instance GFS ban cannot gate an anonymous publish, so revoking the
channel writer key (a rotation) is the moderation lever on that path.

The whole shape is pinned by the §27.9 release blocker
`tests/protocol/test_gfs_payload_minimization.py`. See
`docs/protocol/discovery.md` for the shipped flow.

**Group-table seat seal** (`federation/seat_crypto.py`, v_76) — a
message at a group game table to chosen seats travels through the table's
hub (the host household), which must not read it. Each household at a
table holds one X25519 *seat key* for that table (private half KEK-wrapped
on `app_group_sessions.seat_key_json`, AAD bound to the table id). Its
public half travels signed by the household's Ed25519 identity key:

```
seat_key = {seat_kem_suite: "x25519", pub, sig_suite: "ed25519", sig}
sig over  "socialhome/app_group/seat_key/v1" ‖ lp(session_id) ‖ lp(instance)
          ‖ lp(seat_kem_suite) ‖ lp(pub)            (lp = 4-byte BE length prefix)
```

The hub verifies a joiner's key against the joiner's pinned identity key;
every receiver checks each roster key against the identity key it already
stores for that household (its own key against the one it made) and drops
a snapshot with an unknown suite or a bad signature. A household a
receiver isn't paired with is taken on the hub's word — the stated
residual (a lying hub could then read whispers between two players it
introduced; space tables, v_77, won't have it).

A directed message is sealed per target seat, static–static:

```
shared = X25519(sender household seat priv, target household seat pub)
info   = "socialhome/app_group/seat_seal/v1" ‖ lp(session_id) ‖ lp(from_seat) ‖ lp(to_seat)
key    = HKDF-SHA256(shared, salt = msg_id (16 random bytes), info)
ct     = AES-256-GCM(key, nonce (12 random bytes), data, AAD = info ‖ "|" ‖ msg_id)
entry  = {to_seat, seat_kem_suite: "x25519", nonce, ct}
```

Static–static means only the two households can derive the key and the
receiver learns which household sealed it (it derives with the sender
seat's key; a hub that relabels the sender, moves the entry to another seat
or table, or changes `msg_id` gets a failed tag). No forward secrecy
inside a table's life: a household's seat key lives as long as the table.
`SUPPORTED_SEAT_KEM_SUITES` / `SUPPORTED_SEAT_KEY_SIG_SUITES`; unknown →
`UnsupportedSeatKemSuite` / `UnsupportedSeatKeySigSuite`, never a default.
Phase 2 adds `"x25519+mlkem768"` beside it. Messages *to everyone* are not
sealed beyond the hop envelope: the hub is a player's household, and a group
key it hands out would add nothing. See `docs/protocol/app-groups.md`.

**Gift draw** (`app_engines/draw/crypto.py`, app engine `draw`, v_78) — a
decryption mix of sealed name-boxes (Chaum 1981; for Secret Santa as in
Mauw–Radomirović–Ryan 2010 / Ryan's "Crypto Santa") with key-private card
seals (Bellare–Boldyreva–Desai–Pointcheval 2001). One seal everywhere:

```
seal(to_pub, pt; ctx, label) = eph_pub ‖ AES-256-GCM(k, nonce = 0¹², pt)
  k = HKDF-SHA256(X25519(eph_priv, to_pub), salt = none,
                  info = "socialhome/app_engine/draw/seal/v2" ‖ lp(ctx)
                         ‖ lp("draw|" + label) ‖ lp(eph_pub) ‖ lp(to_pub))
```

A fresh ephemeral key per seal makes the zero nonce safe and the seal name
nobody (key-private). `label` is `layer|k` (mixer k's onion layer), `card`
or `handover`, always after the engine id; `ctx` is the round context
`SHA-256(domain ‖ "draw" ‖ suite ‖ table ‖ gen ‖ round ‖ people ‖ identity
keys ‖ settings)`.

- **Person seeds.** Every person's round derives from a 32-byte seed
  (HMAC-SHA256 counter-mode stream): the X25519 box key, the commitment
  nonce and the ephemeral keys of the onion `seal(M1, … seal(Mh, B))`
  (`32 + 48h` bytes) — so the onion is deterministic, and a complaint that
  reveals the seed lets anyone rebuild it and check it is the one the
  household submitted — and every form it takes on the way (layer k is
  what mixer k takes); each mixer signs the hash of every entry it gives,
  so a seed shows which mixer's output lacks it. Commitment `SHA-256(domain ‖ ctx ‖ instance ‖ user ‖
  box_pub ‖ nonce)`.
- **The circle** is not the mixers' order: each household commits to a
  random `r` (`SHA-256(domain ‖ ctx ‖ instance ‖ r)`) with its onions and
  reveals it after `S` is out; `R = SHA-256(domain ‖ ctx ‖ every r)`; the
  circle is `S` sorted by `SHA-256(domain ‖ ctx ‖ R ‖ box)`.
- **Every key in `S` is checked** for a usable point (X25519 with a fixed
  scalar must not fail); a low-order key voids the round publicly and every
  household opens its seeds, which names the mixer that put it there (or
  the household whose signed seeds don't rebuild what it signed — an
  unsigned opening proves nothing) — only ever before the list is out.
  After it nothing is opened except a complainer's own seed.
- **The round's transcript** (`transcript_keys` → `transcript_batches` →
  `transcript_chain` → `transcript_reveals`, SHA-256 over
  `"socialhome/app_engine/draw/transcript/v1" ‖ previous ‖ stage ‖ values`)
  chains the public values every household relies on, in order: the round context, the signed mixer
  keys, every batch (`r` commitment included), every chain link, the
  reveals and the circle (`circle_digest`). Every signature made after a
  value appeared signs the transcript up to it (in place of the bare
  context), and every household verifies against its own: equivocating any
  value makes signatures fail — the round stalls, nobody is named.
- **Cards**: exactly 1 024 bytes (`u16 len ‖ v1 ‖ rev ‖ lp16(instance,
  user, name, household, wish) ‖ Ed25519 sig ‖ zeros`), signed by the
  person's household over the round context and every field; sealed to the
  giver's box (1 072 bytes). Each household commits to its sealed cards'
  hashes (signed) before any card is sent.
- **Hand-over** (exactly 1 152 bytes, sealed 1 200): the leaver's
  household seals the leaver's box **private key** and every box key handed
  to them before (≤ 29, signed over the round, the leaver and the chain of
  public keys) to the giver's box; the giver checks the first key is exactly
  the box it gives to and each next one the box after it in the circle, and
  opens the new card sealed to the last from the committed list it holds.
- Household Ed25519 signatures (domain-separated, length-prefixed) over:
  the mixer key (the context), the onion batch (onion hashes, commitments,
  `r` commitment; the transcript after the keys), each mix step `(k,
  in-digest, out-digest)` (after the batches), a complaint (it reveals a
  person's seed — two for a couple — for a thrown-away round; after the
  chain or the reveals), an opening (every seed of a void round before any
  card, with `stuck: k` from a mixer whose input doesn't peel; after the
  batches or the chain), the card commitment and `done` (after the
  reveals; a round completes only with every household's), the hand-over.

Every step carries `engine_suite: "x25519-hkdf-aesgcm256"`
(`DRAW_SUITE_X25519_AESGCM`, `SUPPORTED_DRAW_SUITES`); the app engine
registry refuses a suite the engine doesn't list and the engine an unknown
one (`UnsupportedDrawSuite`), never a default. Secrets (mixer keys, seeds,
results, wish lists) are KEK-wrapped in `app_engine_state`, AAD bound to the
table and engine. Phase 2 adds a hybrid KEM suite beside it (the shape keeps
`engine_suite`). See `docs/protocol/app-engines.md`.

**Routed-envelope seal** (`federation/routed_crypto.py`) — for
multi-hop `SPACE_ROUTED` events the inner payload is sealed with a
per-route ephemeral X25519+HKDF directional key (HKDF info
``socialhome/space_routed/{origin-to-target,target-to-origin}``).
The target generates a fresh ephemeral on each `SPACE_FIND_ROUTE`
probe and ships the public via `SPACE_ROUTE_FOUND`; the origin
generates its own ephemeral on `send_routed` and stashes the priv
for the matching reply. Relays only ever see the opaque ciphertext.

**Body suite of the sealed inner.** The sealed plaintext is the inner
payload's JSON — or, for a body that is already ciphertext, its raw layout,
so the route does not base64 that ciphertext twice more: a §25.6
`SPACE_SYNC_CHUNK` whose record would not fit one hop as JSON is sealed in
the `sync-chunk-raw-v1` layout of `federation/relay_event_body.py` (the same
one a GFS relay frame uses). A raw body names its suite in the sealed blob,
`event_body_suite`, and the AEAD binds it (AAD `…|<inner_event_type>|body=
<suite>`), so a relay can neither strip nor rename it. No field = JSON, the
shape and AAD every older target reads. A target refuses a suite outside
`SUPPORTED_EVENT_BODY_SUITES` (`UnsupportedEventBodySuite`, never a default)
and drops the envelope without a nack. Only a target known to read raw
bodies (a §25.6 requester at v_87+, a carded host-hop target) is sent one.
The same rule carries a `SPACE_ROUTED` wrapper through a GFS relay frame
with its sealed ciphertext raw (`space-routed-raw-v1`). Symmetric layouts —
the PQ lever stays the route's `kem_suite`.

**Routed-origin signature (v_31, #692).** The seal proves *confidentiality*
to the target, not *authorship*: the ephemeral X25519 exchange is anonymous,
so any peer that learned the target's `target_eph_pk` can produce a blob the
target decrypts. `path[0]` — which the unwrap turns into the inner event's
`from_instance` — is therefore signed. The authoring household stamps three
sibling fields onto `sealed`:

```
origin_identity_pk : "<64 hex>"   # its Ed25519 identity public key
origin_sig         : "<b64url>"   # Ed25519 over the signing bytes below
origin_sig_suite   : "ed25519"    # suite tag; unknown value → reject
```

```
b"space-routed-origin:v1:" + direction + b":" + route_id
  + b":" + "|".join(path) + b":" + inner_event_type
  + b":" + sha256(kem_suite|origin_eph_pk|target_eph_pk|nonce|ciphertext).hex()
```

`routed_crypto.sign_routed_origin` / `verify_routed_origin`. The endpoint
verifies against the key it already pins for `path[0]`, or — for a mesh
origin it has never paired with, which has no `remote_instances` row — the
shipped pub bound by `derive_instance_id(pk) == path[0]` (§4.1.2). Both legs
are covered; `direction` separates them, so a forward signature cannot be
lifted onto a reply, and `path` binds the target, so a signature captured en
route to one household will not verify at another.

The digest deliberately covers the **ciphertext**, never the plaintext or a
digest of it: a relay already holds every byte that goes into it, whereas
signing the plaintext would hand a relay with a guess at a low-entropy inner
payload a deterministic oracle to confirm the guess with — which §25.8.21
rules out. Authenticity is unaffected: the AEAD tag binds ciphertext to
plaintext under a key the forger does not share with the target.

**Routed `sent_at` (v_98, the replay fix).** Every routed leg (forward and
reply) to a target at v_98 names when its origin sealed it:
`sealed.sent_at`, unix seconds as one canonical decimal string, bound into
the AEAD's associated data (`…|sent_at=<n>` after the route id, inner type,
`ack` and body suite), so a relay can neither change nor strip it — the tag
would fail. The target refuses one more than ±300 s off its clock (a host
hop sealed to its static key-wrap key: the relay window, since its last leg
may wait a day in a GFS queue), requires it on a direct link and on a
static-key host hop from an origin at v_98, and claims each forward leg once
in the durable §24.11 replay cache (`routed:<origin>:<route_id>` from v_99,
keyed by the authenticated origin; 25 h) after its gates passed. A target
below v_98 gets none (its AAD would not match); an origin below v_98 sends
none — the legacy window, bounded by the ephemeral key's 300 s, which closes
as households upgrade. The target keeps the state for its reply leg
(`send_routed_reply`) only once a forward leg passed every gate and claim,
keyed by `(origin, route_id)`: a relay that learned a route id cannot send
its own leg under it to have the target's reply sealed to its key.

**Routed `retry_of`.** The one retransmit after a `SPACE_ROUTE_STALE`
nack names the route it repeats: `sealed.retry_of` is
`nonce:ciphertext` (b64url) — the original `route_id` sealed with AES-256-GCM
under the same origin→target key as the body, a fresh 96-bit nonce and AAD
`space-routed-retry-of:v1:<route_id>`. It rides under the blob's
`kem_suite`; relays see ciphertext only and cannot forge or move it. The
target claims both route ids in the replay cache before dispatch, so only
one of the two copies is taken. **v_99** (`MIN_FOR_ROUTED_RETRY_BOUND`):
`retry_of` goes only to a target at v_99 (by its row or its mesh claim), and
its value is always also bound into the body's AAD (`…|retry_of=<route_id>`
after `sent_at`), so a relay that strips the box leaves a body that no longer
opens. The target opens the box first, then the body with exactly that value
bound — no unbound fallback (a box beside a body sealed without it does not
open); with no box, the AAD without it. A target below v_99, or of unknown
version (no row, no mesh claim), gets no `retry_of` at all — it never shipped
in a release before v_99 — so a relay on both paths can still have such a
target take the item twice, as in every release so far. Not under the origin
signature; the AAD carries it. Cost: ~0.1 KB per retransmit to a v_99 target
(the box), 0 bytes to an older one; the 42 AAD bytes (`|retry_of=` + 32 hex)
travel nowhere.

**Direct-answer reply key (`x25519-hkdf-sha256-v1`, v_98)**
(`federation/reply_keys.py`). A direct file answer to a member household we
hold no row for is the #1439 media frame under a key its request carried
instead of a pair session key. The request (`SPACE_MEDIA_WANTED`, a routed
inner — sealed, origin-signed) names `reply_key: {suite, pk, inbox}`: a
X25519 public key and a random 128-bit inbox id (one pair per holder, renewed by each request to it, so the reader's web address for it stays the same). The holder derives
`HKDF-SHA256(X25519(holder_eph, pk), salt = inbox, info =
"socialhome/direct-reply/v1")` (32 bytes) and uses it exactly as a session
key: the envelope's `encrypted_payload` and the AES-256-GCM chunk
(`aesgcm-256`, fresh 96-bit random nonce per seal), and the `web_receipt`
MAC. The header stays the Ed25519-signed §24.11 envelope; four plaintext
routing fields name the suite (`reply_key_suite`), the request (`reply_to`), the holder's ephemeral
(`reply_eph_pk`) and its identity key (`identity_pk`, which must derive to
`from_instance`). Each is unsigned and needs not be: a changed one selects
another request or derives another key, so nothing opens. Receivers check
the suite against `SUPPORTED_REPLY_KEY_SUITES` and raise
`UnsupportedReplyKeySuite` for anything else — no default; every answer
names its suite (`reply_key_suite`), which must be the request's. Forward
secrecy: the holder's ephemeral is fresh per request; the reader's half
lives in memory at most 15 min after its last request to that holder. PQ lever: a
`x25519+mlkem768` sibling suite with the KEM ciphertext in the request.

A target that cannot open a routed envelope (its private half died with
a restart) answers with a `SPACE_ROUTE_STALE` nack whose `sig` is an
Ed25519 signature by the target's **identity** key over
``b"space-route-stale:v1:" + route_id + b":" + stale_eph_pk``
(`routed_crypto.sign_route_stale` / `verify_route_stale`), tagged
`sig_suite` (`ROUTE_STALE_SIG_SUITE_ED25519`; receivers check it against
`SUPPORTED_ROUTE_STALE_SIG_SUITES` and reject anything unknown — no
default). Like `target_eph_sig` on `SPACE_ROUTE_FOUND` and the per-user
`user_sig_suite` binding it is Ed25519-only today even where
`federation_sig_suite` runs the hybrid; the tag plus the hard reject make
the `"ed25519+mldsa65"` sibling a drop-in.

Both halves live **in memory only** and are bounded by
`DEFAULT_TARGET_EPH_TTL_S` (300 s) measured from the moment the key is
*minted* — never extended on use. That is a deliberate forward-secrecy
bound: a long-lived routed interaction re-keys by running a fresh
discovery, which rotates the ephemeral, rather than by keeping one warm.
Two invariants follow, and both were violated before #648:

* The origin's route cache (which holds the `target_eph_pk` it seals
  under) MUST expire *before* the target's private half. Its TTL is
  therefore derived — `ROUTE_CACHE_TTL_S = DEFAULT_TARGET_EPH_TTL_S -
  ROUTE_CACHE_SAFETY_MARGIN_S` — and anchored on the moment the probe
  was *sent*, since the target minted its key strictly after that. If
  the origin's window can outlive the target's, the origin keeps sealing
  under a key the target has dropped, and the target discards every
  envelope in silence (there is no NACK, and the send already reported
  success).
* Because the private half dies with the process, a target that
  **restarts** invalidates every pub an origin holds for it. Recovery is
  re-discovery, not a longer-lived key: a host admitting a
  `SPACE_SYNC_BEGIN` from a mesh-only requester drops its cached route
  to that requester first, so the stream is sealed under a key minted by
  the requester's current process.
The wire carries a `kem_suite` field (today only `"x25519"`) so a
future hybrid (`x25519+mlkem768`, Phase 2) is a suite-bump rather
than a wire-format break — see [`protocol/spaces.md` → "Mesh
routing"](protocol/spaces.md#mesh-routing-space_routed).

**Static-recipient key-wrap seal** (`federation/keywrap_seal.py`) — a
classic sealed-box (ECIES) for sealing to a household that is **not**
a paired peer and without online ephemeral discovery: the recipient
publishes a long-lived X25519 *key-wrap* public key (at GFS
registration → `instance_identity.keywrap_public_key` /
`ClientInstance.keywrap_public_key`), and the sender does
`DH(fresh-ephemeral, recipient-keywrap-pub)` → HKDF-SHA256 (info
``space-keywrap:v1``) → AES-256-GCM, binding the ephemeral pub as AAD
so a relay can't swap it. A fresh ephemeral per seal means no key
reuse. Same `kem_suite` contract as the routed seal (`"x25519"` today,
reject-unknown, PQ migration is a suite-bump). The Phase-5b-b subscriber content-key handoff
(`space_subscriber_key_handoff`) used this channel to hand the per-space
content key to an unpaired GFS subscriber; it was removed in v_96 (P6) — a
follower is a member and gets the key like any member.

The same seal carries a **public-moment step key** (v_62,
`services/moment_public_key_outbound.py` → `moment_public_key_inbound.py`):
the author's household seals
`{author_user_id, key_gen, key_step, to, key_suite: "aesgcm-256", key}` to
one follower household's key-wrap key — only after `verify_keywrap_binding`
on the GFS-served key, and only to a household that declared (signed, in its
follow) the KEM and seal suites — and signs the delivery
`{author_user_id, instance_id, to, key_gen, key_step, key_suite, sealed,
signature}` with its identity key. The follower checks the signature against
the author key its follow pinned and that the sealed plaintext repeats the
delivery's routing fields, so a GFS can neither read a key nor plant or
re-address one; it takes a key only when it moves forward. Each public moment
is sealed ONCE under its item key, the envelope `{author_user_id,
instance_id, moment_id, key_gen, key_step, seal_suite, ciphertext,
signature}` signed the same way; the GFS refuses any other shape and keeps
only the latest sealed key per (author, follower household), which it can't
open.

**Moment origin signature (v_35)** (`moment_origin.py`) — a
moment travels up to its reach (1–5 hops, default 3, v_96), and each relay re-sends it under its own
envelope signature, so the envelope proves only the last hop. The origin
household therefore signs every `MOMENT_CREATED` / `MOMENT_DELETED` it
authors with its Ed25519 **identity** key (no new key), and three sibling
fields ride inside the encrypted payload:

```
origin_identity_pk : "<64 hex>"   # the origin's Ed25519 identity public key
origin_sig         : "<b64url>"   # Ed25519 over the signing bytes below
origin_sig_suite   : "ed25519"    # suite tag; unknown value → reject
```

```
b"moment-origin:v1:" + canonical_json({
    event_type, sig_suite, moment_id, author_user_id, origin_instance_id,
    occurred_at,
    # MOMENT_CREATED only:
    content, media_url, media_type, duration_ms, parent_moment_id, expires_at,
})   # sort_keys, separators=(",", ":"), UTF-8
```

A `no_relay` moment (v_38 — a protected account's, delivered to the
origin's paired households only) signs the same object plus
`"no_relay": true` under the disjoint domain `b"moment-origin:v2:"`, so a
relay can neither strip the mark (the v1 bytes then don't verify) nor add
it. A moment whose reach is 2, 4 or 5 (v_96 — the person's choice within
the household maximum) signs the v1 object plus `"reach": N` under the
disjoint domain `b"moment-origin:v3:"`, by the same rule: a relay can
neither raise, lower nor strip it, nor splice it onto another moment.
Reach 3 signs exactly the v1 bytes and reach 1 is the v2 `no_relay` mark,
so older verifiers keep working for both. A `MOMENT_DELETED` carries the
same mark as its moment under the same domain. Receivers refuse a `reach`
outside {2, 4, 5}, `reach` together with `no_relay`, or `reach` on a
copy without an origin signature. Same key and same `origin_sig_suite`
tag — no new suite.

`hop_count` is outside the signature (each relay bumps it) and relays
forward the three fields verbatim. The event type is inside the signed
object, so a signed create cannot be replayed as a delete. A receiver
handed a moment by a household other than its claimed origin verifies it
against the key it pins for that origin, or — for a friend-of-friend
origin it has never paired with — against the shipped key, accepted only
when `derive_instance_id(pk) == origin_instance_id` (§4.1.2). Receivers
check `origin_sig_suite` against `SUPPORTED_MOMENT_ORIGIN_SIG_SUITES` and
raise `UnsupportedMomentOriginSuite` on anything else — no default. Like
the routed-origin signature it is Ed25519-only today; the tag plus the
hard reject make the `"ed25519+mldsa65"` sibling a drop-in. Direct
deliveries need no origin signature: there the envelope signer *is* the
origin.

**Delete certificate (v_66).** The same signature, cut out of a
`MOMENT_DELETED`: its four signed fields plus `origin_identity_pk`,
`origin_sig_suite` and `origin_sig` (`moment_origin.delete_cert_refusal`).
A GFS keeps it 30 days for followers that were away; both the GFS and the
follower verify it against a key they already pin. No new key, format or
suite; an unknown `origin_sig_suite` is refused.

**Routed moment reactions (v_67)** (`federation/moment_reaction_route.py`,
`services/moment_reaction_router.py`) — a reaction from a household two to
five hops (v_96; three before) from a moment's author travels back along the path the moment
came. Built only from keys households already hold:

* **Origin key-wrap key on the create.** `MOMENT_CREATED` carries
  `origin_keywrap_pk` / `origin_keywrap_sig` / `origin_keywrap_suite` (the
  `keywrap_wire_fields` shape, prefixed) *outside* the origin signature —
  inside it would change the `moment-origin:v1:` bytes and older verifiers
  would refuse the moment. A receiver keeps it only when
  `verify_keywrap_binding` holds against `origin_identity_pk`, which must
  equal the pinned key (when paired) and derive to `origin_instance_id`; a
  relay can neither swap in its own key-wrap key nor bind one with its own
  identity. An unknown `origin_keywrap_suite` is ignored (no route), never
  defaulted.
* **Return tokens.** A relay forwarding a create to its peer X appends
  `rt = b64url(nonce ‖ AES-256-GCM(k, exp_u64 ‖ prev_hop_id))` with
  `k = HKDF-SHA256(routing_secret, info="moment-return:v1")` — the existing,
  never-transmitted `instance_identity.routing_secret`, so no new key is
  stored — and AAD `"moment-return:v1|" + moment_id + "|" + X`;
  `exp` = the moment's clamped `expires_at`. Suite
  `rt_suite: "aesgcm-256"` (`RETURN_TOKEN_SUITE_AESGCM_256`,
  `SUPPORTED_RETURN_TOKEN_SUITES`, `UnsupportedReturnTokenSuite`). Tokens
  sit outside the origin signature like `hop_count`; tampering only breaks
  delivery (each relay authenticates its own token).
* **The sealed reaction.** The reactor's household signs
  `{kind: "moment_reaction", moment_id, author_user_id,
  origin_instance_id, reactor_user_id, reactor_instance_id,
  reactor_identity_pk, reactor_anchor, emoji (null = removed),
  occurred_at_ms, reaction_sig_suite: "ed25519"}` with its Ed25519 identity
  key over `b"moment-reaction:v1:" + canonical_bytes(…)` (`reaction_sig`;
  `REACTION_SIG_SUITE_ED25519`, `SUPPORTED_REACTION_SIG_SUITES`,
  `UnsupportedReactionSigSuite`), frames it `u16 length ‖ JSON ‖ zeros` to a
  1 KB bucket (an add and a removal seal to the same size) and seals it to
  the origin's key-wrap key with the static key-wrap seal
  (`kem_suite: "x25519"`). The origin accepts it only when
  `derive_instance_id(reactor_identity_pk) == reactor_instance_id` (and the
  key equals the pinned one when paired),
  `derive_user_id(reactor_identity_pk, reactor_anchor) == reactor_user_id`
  and the signature verifies. Relays see only the hop-encrypted
  `{moment_id, origin_instance_id, rt, rt_suite, sealed}`.
* **Through a GFS (v_68).** The same sealed reaction, to the key-wrap key the
  author's household names inside each public moment's sealed body
  (`author_keywrap_pk` + `author_keywrap_suite` — under the envelope
  signature, so a GFS can't swap it; an unknown suite is ignored, never
  defaulted). The follower stores the key **with** its suite
  (`moment_public_follows.followed_keywrap_suite`) and seals only under a
  suite it supports — a stored key under any other suite is not used and
  the reaction stays home. Posted as `{instance_id, sealed}` signed with the household's
  wire signature (`sign_wire`). The GFS sees only that and pushes
  `{from_instance, sealed}`; the author additionally requires
  `from_instance == reactor_instance_id`. No new key, KDF or suite.

Every suite is tagged and an unknown one is refused. The PQ path is the
existing one: `x25519+mlkem768` for the seal, `ed25519+mldsa65` for the
reaction signature; the return tokens are symmetric (AES-256).

**Moment reaction totals (v_69)** (`socialhome/moment_counts.py`,
`services/moment_reaction_counts.py`) — only a moment's author household
holds every reaction to it, so it re-broadcasts the totals (per-emoji counts
and the total, never who). On the mesh, `MOMENT_REACTIONS_COUNTED` is
relayed like a create, so every household must be able to check the counts
against the author's household, not the relay that handed them over. A new
**signature domain**, no new key: the origin household's Ed25519 identity key
signs `b"moment-counts:v1:" + canonical_utf8_bytes({moment_id,
author_user_id, origin_instance_id, rev, counts, total, origin_identity_pk,
counts_sig_suite[, no_relay]})` — every field but `hop_count` (each relay
bumps it) and `counts_sig`. Suite `counts_sig_suite: "ed25519"`
(`COUNTS_SIG_SUITE_ED25519`, `SUPPORTED_COUNTS_SIG_SUITES`,
`UnsupportedCountsSigSuite`); an unknown suite is refused, never verified
under a default. The receiver verifies against the key it pins for the
origin, or — for a household it isn't paired with — the shipped
`origin_identity_pk` provided it derives to `origin_instance_id` (§4.1.2).
`no_relay` (a protected account's moment) is inside the signed bytes, so a
relay can neither strip nor add it. The domain prefix keeps the bytes
disjoint from `moment-origin:` / `moment-reaction:` and every other
identity-key signature. Through a GFS the totals ride the existing
public-moment envelope (`op: "counts"`, AES-256-GCM under the moment's item
key of today's step, the author household's `sign_wire` signature) — no new
key or suite there; its plaintext is padded to exactly 640 bytes
(`COUNTS_BODY_BYTES`, `pad_json_object`'s `_pad` key inside the AEAD) so the
ciphertext length is the same for every totals update. Receivers refuse a
mesh `rev` more than 25 h old or not newer than the one kept before any rate
budget is charged (a replayed genuine signature spends nothing). The PQ path: an `"ed25519+mldsa65"` sibling constant with
both signatures in parallel, the wire shape unchanged.

**`media_refs` author signature (GFS public relay, v_80)**
(`services/space_public_author.py`) — where a public/global space post's
files live in the GFS media cache rides the encrypted relay inner under its
own author signature, built like the link preview's and for the same reason
(a follower on an older build recomputes the main author bytes with its own
field list, so it must not change):

```
media_refs           : {"<file>": {blob_id, suite, epoch, size, scope, addr_suite}}
media_refs_sig       : "<b64url>"   # Ed25519 over the bytes below
media_refs_sig_suite : "ed25519"    # unknown value → descriptor rejected

b"space-post-media-refs:v1:" + canonical_json({
  post_id, space_id, author_user_id, author_pk,
  item_type, edited_at,          # null when absent
  media_refs, media_refs_sig_suite
})
```

`item_type` and `edited_at` bind the descriptor to one version of the post,
so an older (still validly signed) descriptor can't ride a newer edit.

A follower takes the descriptor only when this verifies against the
already-verified `author_pk`. Anyone holding the space content key — a
member with a channel writer key — can re-wrap the author's inner and seal
blobs with any AAD, so neither the outer authority signature nor the seal's
AAD tells the follower the descriptor is the author's. An unsigned or
swapped descriptor is dropped, and the post stands without those pictures.
A member can also re-publish the author's inner with no descriptor at all
(the main signature still verifies) and win the race. The follower then
stores the post without pictures, but a later copy or edit of the same
author's post that carries a signed descriptor heals it, add-only: only
while the post has no `space_media_refs` rows, never replacing names or
rows it already has.

**File hashes on the GFS public relay (`files_sig`)**
(`services/space_public_author.py`, no new version — it ships with v_81..v_94)
— a relayed post's (and a member-published comment's) v_85 file hashes ride
the encrypted relay inner too, so every receiver names each file by its
content (`sc-…`) whichever copy of the item it gets first — the v_92 promise
of one name on every path. A third separate author
signature, for the same reason as the two above: a released (v_80)
household recomputes the main author bytes from its own fixed field list,
so a new signed field there would make it refuse every relayed picture
post. The hash map keeps its own v_85 suite tag (`files_suite`):

```
files           : {"<file>": {"h": "<64 hex>"}}
files_suite     : "sha256"     # FILE_HASH_SUITE_SHA256; unknown → map refused
files_sig       : "<b64url>"   # Ed25519 over the bytes below
files_sig_suite : "ed25519"    # SUPPORTED_FILES_SIG_SUITES; unknown → rejected

b"space-post-files:v1:" + canonical_json({
  post_id, space_id, author_user_id, author_pk,
  item_type, item_target,        # null when absent
  edited_at, ts,                 # a post's / a generic item's version, null when absent
  files, files_suite, files_sig_suite
})
```

A receiver takes the map only when this verifies against the
already-verified `author_pk` (`verified_file_hashes`), after the map's
shape checked out; an unsigned, malformed or swapped map is `{}` and the
files keep their reader (or sender) names. Residual: an `sc-` name is
shared by every item of the space showing that file and its first
`space_media_refs` row stays, so a writer who knows a file's hash can
publish its own item claiming it first and make that copy's GFS fetch fail
for a household that has not described the file yet (the bytes never land
— they must hash to the name). Members carried this since v_85; followers
now too (they are unused today). Follow-up: let a later describer's row
replace one whose fetch was refused for a hash mismatch. The hashes only
choose a name: the bytes fetched from the GFS are still checked against the
hash before anything is written under it.

**Page proposal `media_refs` (v_82) — no extra signature.** A member
household seated from an invite link describes its page proposal's new files
(blobs sealed `aesgcm-256-pad-det` for the page and the proposing household)
in `media_refs` **inside the proposal's encrypted payload**. The GFS relays
the proposer's §24.11 envelope unchanged; the host's pipeline verifies its
Ed25519 signature under the key pinned for that household before the handler
runs, so `from_instance` is the proposer and the descriptor is the
proposer's. The host takes only entries for the files the proposal adds, each
stored under `sd(space, proposer, file)`; the blob's AAD names the page and
the proposer, so a blob sealed by anyone else never decrypts. No new key or
signature: the envelope signature already proves it (CLAUDE.md).

**Link-preview author signature (GFS public relay)**
(`services/space_public_author.py`) — a public/global space post's
author-built link card rides inside the encrypted relay inner, but outside
the main per-author signature's fixed field set (that relay has no version
negotiation; widening the set would make every pre-preview subscriber drop
posts that carry a card). The author's identity seed signs it separately:

```
link_preview           : {url, title, description, site_name, thumbnail_url}
link_preview_sig       : "<b64url>"   # Ed25519 over the bytes below
link_preview_sig_suite : "ed25519"    # unknown value → card rejected
```

```
b"space-post-link-preview:v1:" + canonical_json({
    post_id, space_id, author_user_id, author_pk,
    link_preview, link_preview_sig_suite,
})   # sort_keys, separators=(",", ":"), UTF-8
```

Verified against the same `author_pk` the main author signature already
proved (`verified_link_preview`); a missing / bad signature drops the card,
never the post, so a relayer can strip a card but cannot forge, alter or
move one to another post. `SUPPORTED_LINK_PREVIEW_SIG_SUITES` +
`UnsupportedLinkPreviewSigSuite`, no default — the PQ sibling is a suite
bump.

**Authority kinds (GFS public relay)**
(`services/space_public_authority.py`) — a removal notice rides the
`space_post_public` envelope with **no** per-author signature: the
space-authority signature over the envelope (`authority_sig` +
`authority_sig_suite`, unchanged) is its only authorizer. Receivers key on
the absence: an inner WITHOUT `author_sig` can only be a removal, an inner
WITH one is always verified as an author-signed post. A post approved from
the moderation queue keeps its author's signature — the submitter signs the
inner at submission and the host relays that copy — with an
`authority_kind: "approved_post"` mark outside the author signature, under
the authority signature. No new signed shape and no new suite. Every
host-relay plaintext is padded to the member relay's size buckets (`_pad`,
inside the AEAD, outside every author signature's fixed field list). See
[`protocol/discovery.md`](protocol/discovery.md#moderation-outcomes-on-the-host-relay).

**Authority items on a channel (v_96)** — on a space's opaque channel the
same three kinds (a removal, an approved post, the host's copy of a member's
post) travel as `{"item_type": "authority", "inner": …}` inside the channel
ciphertext, as `{"item_type": "authority", "epoch": E, "inner": …}`. The
channel frame carries no authority signature (the server checks only the
channel writer key, which every writer holds), so the space authority signs
`{"epoch": E, "inner": <inner without its signature fields and padding>}` —
E the content epoch the item is sealed under — with `sign_authority_event`
under its own event type `space_channel_authority` (domain-separated from
`space_post_public`), the usual `authority_sig` + `authority_sig_suite` in
the inner (unknown suite refused, no default). The receiver requires E to
equal the epoch the frame decrypted under, so a key holder cannot re-seal an
old item under a later epoch. Receivers verify
it against the pinned key of the space the channel id maps to; the shape is
refused off the channel. Code: `channel_authority_plaintext` /
`open_channel_authority` in `services/space_public_authority.py`.

The key-wrap pubkey is **self-signed by the identity** so the seal path
never trusts the GFS-served value. At identity setup each household
produces `keywrap_sig = b64url(sign_ed25519(identity_seed,
keywrap_public_key))` (stored `instance_identity.keywrap_sig`, published
at GFS registration → `ClientInstance.keywrap_sig`). Before sealing, the
sender calls `verify_keywrap_binding(instance_id, identity_pub,
keywrap_pub, keywrap_sig)` on the GFS-served
`{instance_id, public_key, keywrap_public_key, keywrap_sig}`, which
returns true only when **all** hold (fail-closed, never raises):
`derive_instance_id(identity_pub) == instance_id` (binds the identity
key to the claimed id — 160-bit, the GFS can't forge it), the key-wrap
pub is 32 bytes, and the Ed25519 signature over the key-wrap pub
verifies against `identity_pub`. A malicious GFS that substitutes a
key-wrap pubkey it controls has no valid signature from the real
identity → rejected, so it can't read the sealed content key. This
mirrors the #596 `derive_instance_id`-binding pattern: authorize against
a key the receiver can bind first-hand, never the directory-served
value. An older HFS that published no `keywrap_sig` is unsealable
(graceful degrade).

**Space content key delivery** (`services/space_crypto_service.py`)
ships the per-space AES-256-GCM key to a new remote member via the
§D1b invite/redeem envelope. The payload wears a `key_suite` field
(today only `"aesgcm-256"`) so future variants (e.g. ChaCha20-Poly1305
for low-power receivers, or a PQ-protected wrapping when Phase 2
lands a hybrid asymmetric channel for it) are wire-additive. AES-256
is Grover-resistant on the symmetric side, so the PQ migration here
is about strengthening the *delivery channel*, not the AEAD primitive.
Receivers reject unknown `key_suite` values rather than fall back —
see `apply_space_content_key_from_metadata` for the validator.

**Owner statement and inviter proof** (`space_meta.owner_statement`,
`space_meta.inviter_proof`, `socialhome/space_owner_statement.py`, migration
0093). Space ids are random, so "who owns this space" is signed: the OWNER
HOUSEHOLD's identity key over `{space_id, owner_instance_id, owner_pk,
authority_pk, authority_key_epoch, issued_at, owner_statement_sig_suite}`
(`b"space-owner-statement:v1:"` + canonical JSON), checked with
`derive_instance_id(owner_pk) == owner_instance_id` and against the
authority key AND epoch the snapshot pins; `issued_at` (unix ms) more than a
day ahead is refused and never signed, and a statement older than 30 days is
refused (`MAX_STATEMENT_AGE_MS`; the owner signs a fresh one into every
config, invite, rotation bundle and §25.6 sync sentinel it sends). The suite tag `owner_statement_sig_suite`
(`SUPPORTED_OWNER_STATEMENT_SUITES`, `UnsupportedOwnerStatementSuite`) is
rejected when unknown. The inviter proof is an ordinary space-authority
signature (`authority_sig_suite`, event type `space_inviter_proof`) over
`{space_id, owner_instance_id, inviter_instance_id, authority_key_epoch,
authority_pk}` — only
seed holders can make one, and the inviter's id is bound in. The v_44
authority cert was the nearest existing shape but exists only from key epoch
1 (epoch 0 is TOFU and the GFS verifies certs with that rule).

**The owner's GFS list** (`space_meta.gfs_servers`,
`domain/gfs_server.py`, `gfs_server_list_sig.py`, migration 0093) — the
GFSs members will send to, so it is signed by the OWNER HOUSEHOLD's Ed25519
identity key: `{servers, issued_at, owner_pk, gfs_servers_sig_suite,
gfs_servers_sig}`, signature over `b"space-gfs-servers:v1:"` + canonical
JSON of `{space_id, owner_instance_id, servers, issued_at, owner_pk,
gfs_servers_sig_suite}`. Receivers verify with keys they already have —
`derive_instance_id(owner_pk) == owner_instance_id` (as for the authority
cert) — and take only an `issued_at` above the stored one, so a relaying
delegated admin can carry the owner's list but not forge, change or replay
it. Two suite tags, each rejected when unknown and never defaulted:
`gfs_servers_sig_suite` (`SUPPORTED_GFS_SERVERS_SIG_SUITES`,
`UnsupportedGfsServersSigSuite`) and, per entry, `gfs_key_suite` for the GFS
identity key a member will pin (`SUPPORTED_GFS_KEY_SUITES`,
`UnsupportedGfsKeySuite`), both `"ed25519"` today.

**Delegated-admin signing-seed delivery** (`SPACE_ADMIN_KEY_SHARE`,
`services/space_service.py`, v_22) — when the owner opts into
`SpaceFeatures.delegated_admin_authority`, the space's Ed25519 signing
*seed* (the private half of `identity_public_key`) is shipped to a
remote admin household so it can sign space-authority events offline.
The seed rides the encrypted peer-pair path (the directional session
key, same AES-256-GCM channel as every other federation event to that
peer) addressed to that one household — **never broadcast**, never in a
v_91 multi frame. To an admin household reached only through a GFS
(v_94) that is the seat's static–static session key, then the mailbox
seal; the GFS carries ciphertext only. That leg has no forward secrecy,
which costs nothing here: a recorded share reveals only the seed of its
own epoch, and reading it later takes the owner's or the admin's key-wrap
key — a household that already holds that epoch's seed — while every
retired epoch's seed is worthless after the re-pins. The
payload carries a `seed_suite` field (today only `"ed25519-seed"`,
validated against `SUPPORTED_SEED_SUITES`, rejected-not-defaulted on
unknown) so a future hybrid PQ signing key is a wire-additive suite
bump. The receiver fails closed — it accepts the seed only from the
authentic owner instance into a space whose *local* copy has
delegation enabled, and only when the b64url payload decodes to
exactly 32 bytes — and, from v_44, only when the seed is the private half
of the key it pins. See `_share_admin_signing_seed` (sender) /
`PrivateSpaceInviteHandler._on_admin_key_share` (receiver).

**Space authority key certificate** (`authority_cert.py`, v_44) — the
space authority key rotates when an admin household is revoked, and the
rotation is announced by a cert signed with the OWNER HOUSEHOLD's identity
key, never with the old space key (which the revoked household holds). Wire
shape `{space_id, owner_instance_id, owner_pk, authority_pk,
authority_key_suite, key_epoch, issued_at, cert_sig_suite, cert_sig}`;
signing bytes `b"space-authority-cert:v1:"` + canonical JSON (sorted keys,
compact) of the cert minus `cert_sig`, so both suite tags are signed. Two
suite tags, each validated against its own frozenset with no default:
`cert_sig_suite` (`SUPPORTED_AUTHORITY_CERT_SUITES`, today `"ed25519"`) for
the owner's signature, `authority_key_suite`
(`SUPPORTED_AUTHORITY_KEY_SUITES`, today `"ed25519"`) for the certified key —
the owner identity and the space key migrate independently, so Phase-2 grows
each set separately (e.g. `"ed25519+mldsa65"` with concatenated key
material). Unknown or missing → `UnsupportedAuthorityCertSuite`. Receivers
bind the cert with keys they already hold — `derive_instance_id(owner_pk)
== owner_instance_id`, plus the stored host / registered key when there is
one — and apply it only at a strictly higher `key_epoch` (an int in
`1..2^63−1`; anything else is refused), so a replayed older cert can never
restore a revoked key. The owner picks `max(current + 1, unix seconds)`. No new long-lived key exists:
the cert is signed by the household identity every peer already pins.

**Space writer certificate** (`writer_cert.py`, domain shape in
`domain/writer_cert.py`, v_49) — the space AUTHORITY key's per-epoch
statement that one household may write in a space, so a member's own signed
item can be authorized without a host signature on every post. Issued by a
seed holder (owner or delegated admin, and only while its seed still matches
the pinned space key) once per writer household per content epoch: `scope:
"write"` for owner / admin / moderator / member seats, `"comment"` for a
follower seat while `allow_subscriber_comment` or (v_96)
`allow_subscriber_react` is on; a household with
several seats gets one cert at its strongest scope. Wire shape (every field
always present) `{cert_suite, space_id, epoch, instance_pk, scope,
issued_at, cert_sig}` — `instance_pk` is the household's Ed25519 identity
public key (b64url), `issued_at` unix seconds. Since v_96 a follower's cert
also carries `"reader": true` (scope `comment` only; the key is ABSENT on
every other cert — never `false` — so a non-reader cert signs exactly the
v_49 bytes). `reader` is a signed field: stripping it, or adding it to a
non-reader cert, breaks `cert_sig`. Receivers apply the space's follower
switches to a reader cert (`reader_cert_permits` in
`domain/space_item.py`: comments only with `allow_subscriber_comment`,
reactions only with `allow_subscriber_react`, `author_profile` with either,
the author's delete of their own comment only with `allow_subscriber_comment`
(owner 2026-11-28, replacing decision F6) — anything else refused). `WriterCert.from_wire` refuses any key outside
`{cert_suite, space_id, epoch, instance_pk, scope, issued_at, cert_sig,
writer_user_ids, users_sig, users_sig_suite, reader}`, a `reader` that is
not exactly `true`, and `reader` on a `write` cert. A pre-v_96 receiver
ignores `reader`, so the signature fails there: a reader cert is issued only
to a v_96 household. Signing bytes
`b"space-writer-cert:v1:"` + canonical JSON (sorted keys, compact) of the
cert minus `cert_sig`, so the suite tag is signed; the prefix is distinct
from `space-authority:v1:` so neither signature can be lifted onto the
other. Suite `cert_suite` validated against `SUPPORTED_WRITER_CERT_SUITES`
(`WRITER_CERT_SUITE_ED25519 = "ed25519"`); unknown →
`UnsupportedWriterCertSuite`, never a default. `verify_writer_cert(cert, *,
space_pubkey, space_id, epoch, author_pk, required_scope)` checks the suite,
the signature against the pinned space key, `space_id` and `epoch` equal,
`instance_pk == author_pk`, and that `scope` permits the action (`write`
implies `comment`); every failure raises. Receivers additionally require
the item's epoch to be the newest they hold, or the previous one for
`WRITER_CERT_EPOCH_GRACE_S` (600 s) after the newest key arrived, so an
old epoch's cert cannot authorize items forever; any scope-reducing change
rotates the content epoch. A cert is not secret. It is delivered to each
household inside encrypted payloads and rides inside the encrypted item to
every member and subscriber — with one deliberate exception: a trusted-mode
member publish (below) carries it in PLAINTEXT to the connection server and
in the fan-out frame, because the server authorizes the publish with it. No
new key: it is
signed by the space authority key every member already pins, and binds the
household identity key every peer already pins.

**Writer-cert user binding (v2)** — the household's writer users
(`writer_user_ids`, sorted, at most 64) signed by the space authority seed
in a SECOND Ed25519 signature: `users_sig` over
`b"space-writer-cert:v2:users:"` + canonical JSON of `{cert_sig, space_id,
epoch, instance_pk, writer_user_ids, users_sig_suite}`. Binding the cert's own
signature ties it to exactly this cert (it cannot be lifted onto another).
Its own suite tag `users_sig_suite` (`WRITER_USERS_SUITE_ED25519 =
"ed25519"`, `SUPPORTED_WRITER_USERS_SUITES`, unknown →
`UnsupportedWriterUsersSuite`, never a default). Kept apart from `cert_sig`
on purpose: the v1 signing bytes (`space-writer-cert:v1:` over the six v1
fields) are unchanged, so a v1 verifier — which ignores the extra fields —
still accepts a bound cert. `verify_writer_users` requires the binding and
the author's user id in it; a member-published `space_item` must carry it,
the host-relay path does not. **The binding never travels in plaintext**:
it names the household's users, so it rides only inside the encrypted inner.
The `writer_cert` a connection server sees (request, fan-out frame, queue)
is the v1 fields alone — the codec serializes nothing else, and the GFS
refuses a request whose cert carries any other key; the receiver checks
that the frame's v1 cert equals the inner cert's v1 fields and verifies the
binding on the inner copy. A household with more than 64 writer users gets
the first 64 bound (logged once per space and household); the rest post
through the host.

**Author-bound item type (v_49 `space_item`)** — an inner built for a
member publish signs two extra fields with the author signature,
`item_type` and `item_target` (the id the item acts on — the post itself for
a post), present-or-absent like `identity_anchor` so host-relay inners keep
their exact v_25 bytes. Receivers require both to match the decrypted item,
so nobody holding the content key can re-wrap a signed post as another kind
of item. A `post_edit` inner (the author's full snapshot of the edited post)
also signs `edited_at` (tz-aware ISO 8601, present-or-absent, so every other
inner keeps its bytes) — the stamp receivers order edits by.

**Generic member item inner** (`services/space_item_author.py`, v_49) —
comments, comment edits / deletes, post deletes and reactions carry their
own author-signed inner: Ed25519 by the author's household identity key
over `b"space-item-author:v1:"` + canonical JSON (sorted keys, compact) of
`{item_type, item_target, space_id, post_id, author_user_id, author_pk,
author_username, identity_anchor?, origin_instance_id, ts, comment_type,
parent_id, content, media_url, created_at, emoji, author_sig_suite}` —
every field always present (`null` when unused) except `identity_anchor`,
present-or-absent as in the post inner. The prefix differs from
`space-post-author:v1:`, so neither inner can be passed off as the other.
Suite tag `author_sig_suite` (`ITEM_AUTHOR_SIG_SUITE_ED25519 = "ed25519"`,
`SUPPORTED_ITEM_AUTHOR_SIG_SUITES`, unknown →
`UnsupportedItemAuthorSigSuite`, never a default). Self-cert as for posts:
`derive_user_id(author_pk, identity_anchor or author_username) ==
author_user_id`. No new key: the household identity key every peer pins.

**Member publish** (v_49; since v_96 only into the space's channel) — a
member household puts its own items on a GFS without a seed holder,
anonymously: `POST /gfs/channels/publish-anon`, authorized by the channel
writer key below. `payload` is AES-256-GCM under the existing per-space
epoch content key — the GFS holds no key. Its plaintext is padded to a size
bucket (1 / 4 / 16 / 64 / 128 KiB, `ITEM_SIZE_BUCKETS`, a `_pad` JSON field)
before encryption, so the padding is authenticated with the item and the
ciphertext length reveals only the bucket. The writer cert and the
author signature ride inside the ciphertext, where receivers check them;
the GFS checks no scope (the item type is hidden; receivers enforce it).

**Retired in v_96:** the space-keyed `POST /gfs/member-publish-anon` and
its `gfs-member-publish-anon:v1:` signing bytes, the content-epoch notice
`POST /gfs/spaces/{id}/epoch` (owner form `gfs-owner-epoch-notice:v1`,
delegated-admin form `space_epoch_notice`), the payload suites `zlib1` /
`zlib1+dict1` (`domain/item_zdict.ZDICT_V1`; a channel carries padded JSON
only), and the **space writer group key** (v_50: `HKDF-SHA256(ikm = space
authority seed, salt = b"socialhome-writer-key:v1", info =
b"<space_id>:<epoch>")`, pinned by the authority-signed
`space-writer-key-cert:v1:` cert on the epoch notice, delivered KEK-wrapped
into `space_keys.writer_key`). Nothing signs with that key any more: no GFS
pins it, no household derives, delivers or stores it (`space_keys.writer_key`,
migration 0076, is inert). Its job passed to the per-channel **channel
writer key** below; the suite constants it introduced
(`WRITER_KEY_SUITE_ED25519`, `SUPPORTED_WRITER_KEY_SUITES`,
`UnsupportedWriterKeySuite`, `domain/writer_key.py`) and the
`writer_sig` helper (`writer_key.py`) stay, used by the channel writer key.

**Opaque channels for private spaces** (`gfs_channel.py`, wire shapes in
`domain/gfs_channel.py`, v_51) — a PRIVATE space with link-joined members
publishes over the connection server through a channel the server knows
only by a random 128-bit `channel_id` (32 hex, `secrets.token_hex(16)`,
minted by the owner, never derived from the `space_id`) and a **channel
key**. Two derived keys, both from the space authority seed, so every seed
holder derives them and nobody stores them:

- `channel_seed = HKDF-SHA256(ikm = space seed, salt =
  b"socialhome-gfs-channel-key:v1", info = b"<space_id>:<channel_id>", 32
  bytes)`;
- `channel_writer_seed = HKDF-SHA256(ikm = space seed, salt =
  b"socialhome-gfs-channel-writer-key:v1", info =
  b"<space_id>:<channel_id>:<channel epoch>", 32 bytes)` — pinned by every
  notice and handed to every v_90 writer, so it publishes anonymously to
  every channel server the owner chose, including ones it never connected
  to (the only channel publish since v_90);
- `epoch_offset = int(HKDF-SHA256(ikm = space seed, salt =
  b"socialhome-gfs-channel-epoch-offset:v1", info =
  b"<space_id>:<channel_id>", 5 bytes))` — every epoch on the wire is
  `content epoch + epoch_offset`, so a server cannot match channel epochs to
  content epochs it saw for the space elsewhere.

The salts differ from each other and from the retired writer group key's,
so neither key equals or relates to the space key or to any other key a
server saw for the space. HKDF is one-way: a server that holds
`channel_pk` — even one that also knows the space public key (a space that
was public before) — cannot link the two without the seed. A v_44 authority
rotation changes the seed, and the owner then starts a FRESH channel (a new
id) — there is no re-pin at all: the revoked seed holder still derives the
old channel key and could race any re-pin chained to it, and a future suite
migration also starts a fresh channel. The owner unregisters the old channel
before the seed is swapped.

Every channel statement is Ed25519 over `prefix + canonical JSON` of the
statement minus its signature, one prefix per statement so no signature can
be lifted onto another, and carries a suite tag:

| Statement | Signed by | Prefix |
|---|---|---|
| registration `{channel_suite, channel_id, channel_pk, gfs_instance_id, ts, nonce}` | the key being registered (proof of possession) | `gfs-channel-register:v1:` |
| epoch notice `{channel_suite, channel_id, gfs_instance_id, ts, nonce, epoch, writer_key_cert?}` | channel key | `gfs-channel-epoch:v1:` |
| unregister `{channel_suite, channel_id, gfs_instance_id, ts, nonce}` | channel key | `gfs-channel-unregister:v1:` |
| `ChannelPass {channel_suite, channel_id, epoch, instance_pk, issued_at}` (scope-free) | channel key | `gfs-channel-pass:v1:` |
| `ChannelWriterKeyCert {writer_key_suite, channel_suite, channel_id, epoch, writer_pk}` | channel key (suite `channel_suite`) | `gfs-channel-writer-key-cert:v1:` |
| anonymous publish `{gfs_instance_id, channel_id, ts, nonce, event_type, epoch, payload, writer_sig_suite}` | channel writer key | `gfs-channel-publish-anon:v1:` |
| grant binding `{channel_suite, space_id, channel_id, channel_pk, epoch, epoch_offset, gfs_ids, binding_sig_suite}` | space AUTHORITY key | `gfs-channel-binding:v1:` |

Suites: `channel_suite` = `CHANNEL_SUITE_ED25519 = "ed25519"`
(`SUPPORTED_CHANNEL_SUITES`, unknown → `UnsupportedChannelSuite`, never a
default) for the channel key and everything it signs; `binding_sig_suite` =
`CHANNEL_BINDING_SUITE_ED25519` (`SUPPORTED_CHANNEL_BINDING_SUITES`) for the
space authority's binding; the writer key reuses `WRITER_KEY_SUITE_ED25519`.
The household-signed channel requests (subscribe / unsubscribe) are the
ordinary household identity signature over canonical JSON with an `action`
domain separator (`gfs-channel-subscribe:v1`, `gfs-channel-unsubscribe:v1`)
— no new key. (The channel cert, `gfs-channel-cert:v1:`, and the identified
channel publish, `gfs-channel-publish:v1`, are gone since v_90.)

**Delivery: the grant** (`gfs_channel`) — `{channel_suite, space_id,
channel_id, channel_pk, epoch, gfs_ids, binding_sig_suite, binding_sig,
channel_pass?, writer_key?}` (`channel_pass` only for a seated household — a paired member's grant without the owner's `private_gfs` is publish-only; `writer_key` only for a v_90 writer), issued per member household per
epoch by a seed holder whose seed matches the pin, riding only inside the
per-peer encrypted payloads of the four writer-cert channels, only to v_51
households. The member verifies the binding against the space key it
already pins (so no other member can hand it a channel of their choosing),
the pass / cert naming its own identity key under `channel_pk`, and the
writer seed matching its pin; it stores the grant KEK-wrapped (AAD
`socialhome-gfs-channel:<space_id>:<epoch>`) on `space_keys.gfs_channel`.
Content stays AES-256-GCM under the space's epoch content key, with the
space writer cert inside the ciphertext as for strict frames; the server
holds no key.

**Why a new key** (the "no new key" rule): the server must authorize
channel statements and pin something, and the only existing candidate — the
space authority key — is exactly what identifies the space; a household
identity key would name the owner. The channel key is derived (nothing new
to store or back up) and lives exactly as long as the authority seed.

**GFS capability block** (`capabilities_sig.py`) — `GET
/gfs/info` is unauthenticated, so the capabilities that decide what a
household uses a server for (e.g. `private_channels` + `subscriber_seats`
for a global space's channel) are signed with the GFS's own Ed25519 identity key, whose public half the household pinned at
pair time (TOFU) and which the same response publishes as `public_key`. No
new key is minted. Wire fields: `capabilities` (the map), `capabilities_sig`
(b64url Ed25519) and `capabilities_sig_suite`
(`CAPS_SIG_SUITE_ED25519 = "ed25519"`, validated against
`SUPPORTED_CAPS_SIG_SUITES`; unknown → `UnsupportedCapsSigSuite`, never a
default). Signing bytes are `b"gfs-capabilities:v1:"` + canonical JSON
(`sort_keys`, compact separators) of `{gfs_instance_id, capabilities}` — the
instance id inside the signed bytes stops a block from being replayed by
another server, the prefix stops it from being lifted onto another statement
that key signs. (The in-process ratchet of a verified `anonymous_publish`
went with the space-keyed relay in v_96.)
There is no identified fallback: a GFS without a verified `true` receives no
publish.

**GFS proof of possession** (`gfs_proof.py`) — the capability block is a
*static* statement: it proves what the GFS key once signed, not that the
server answering `/gfs/info` holds that key, so anyone can replay a real
GFS's descriptor from another address. A GFS that advertises
`proof_of_possession` in its signed block answers `POST /gfs/proof {nonce}`
(a fresh random 32-byte household challenge, b64url) with `proof_sig` (b64url
Ed25519 with the same identity key) and `proof_sig_suite`
(`PROOF_SIG_SUITE_ED25519 = "ed25519"`, validated against
`SUPPORTED_PROOF_SIG_SUITES`; unknown → `UnsupportedProofSigSuite`, never a
default). Signing bytes are `b"gfs-proof:v1:"` + canonical JSON of
`{base_url, gfs_key, nonce, suite}` — the KEY (lowercase hex), not the
instance id, which may differ per node of a load-balanced cluster sharing the
seed: the nonce makes every proof
single-use (no timestamp — freshness comes from the nonce, and a clock check
would only let a skewed GFS clock break pairing), the suite inside the bytes
stops a signature being re-labelled under another suite, and `base_url` is the
GFS's OWN configured `[server] base_url` (normalized: lower-cased scheme,
host in its IDNA / punycode form, default port and trailing slash dropped). Binding the server's own URL
rather than one the requester names is what stops a **relaying impostor**: a
host at another address that forwards the challenge to the real GFS gets back
a genuine signature over the real GFS's URL, which fails when the household
verifies with the address it actually used. The prefix is not JSON, so a
proof can never collide with a cluster frame (canonical JSON) or a capability
block signed by the same key. The household demands the proof at pairing
(before registering — an impostor learns neither the token nor the
household's identity). The first success sets a persisted ratchet
(`gfs_connections.proof_required_at`): from then on the reconnect bulk
reconcile runs only after a fresh proof (a verified failure skips it, a
retryable answer retries it; the signed WebSocket hello and user-driven
traffic are not gated). Not enforced: an impostor replaying a block
signed before the GFS learnt the proof, for a key the household never saw
proven, looks like an older GFS and pairs unproven.

**GFS approval status** (`gfs_client_status.py`) — a household whose
connection is still `pending` asks, on the same `POST /gfs/proof`, whether
the operator approved it. Two signatures, both suite-tagged
(`CLIENT_STATUS_SIG_SUITE_ED25519 = "ed25519"`, validated against
`SUPPORTED_CLIENT_STATUS_SIG_SUITES`; unknown → `UnsupportedClientStatusSigSuite`,
never a default): the household's question `client: {instance_id, sig,
sig_suite, ts}`, Ed25519 with its identity key over
`b"gfs-client-status-request:v1:"` + canonical JSON of `{gfs_key, instance_id,
nonce, suite, ts}` (`gfs_key` = the key it pinned for that GFS, so another GFS
can't replay the question elsewhere; `ts` = unix seconds floored to the
minute), and the GFS's answer `client_status_sig` (+
`client_status_sig_suite`), Ed25519 with the GFS identity key over
`b"gfs-client-status:v1:"` + canonical JSON of `{gfs_key, instance_id, nonce,
request_sig, request_suite, request_ts, status, suite}` — the WHOLE question
is bound, not just its signature. The household verifies the answer against
the key it PINNED for the connection, with its own fresh nonce and its own
question exactly as it sent it, so a status can be neither forged,
relabelled, replayed, lifted from another household's answer nor obtained
for a question someone on the path altered (its signature, its suite or its
time). Before it signs anything the GFS refuses, with an UNSIGNED `400`, a
question whose suite it does not support, whose `sig` is not exactly 64
bytes, or whose `ts` is older than 10 min or more than 5 min ahead — so a
signed `unknown` means only "no such registration" or "the signature did not
verify", and a captured question is no lasting status oracle. The household
reads any non-200 as "ask again later": a skewed clock never reads as a
rejection. The GFS answers the real status only to a question that verifies
against the registered key; an unknown instance is verified against a fixed
dummy key and, like a bad signature, reads `unknown` — no oracle for who is
registered. No URL is bound (a relay forwarding the question unchanged to the
real GFS gets the real answer). The prefixes are distinct from each other,
from `gfs-proof:v1:` and from the capability block's.

The suite-tag retrofit promised in earlier revisions of this doc is
shipped — every cryptographic wire format in the federation surface
carries a ``*_suite`` identifier (signatures, mesh KEM, key-wrap KEM,
content-key delivery, GFS capability block, GFS proof of possession,
writer certificates). A future ChaCha20-Poly1305 or
PQ-protected variant
is therefore a wire-additive change. (An earlier *sealed-sender*
primitive carried its own ``aead_suite``; it was never wired into any
federation path and has been deleted — the shipped GFS relay is the
per-space AES-GCM + space-authority construction described above.)

**Per-user identity binding** (`crypto.py`, independent user identity
Phase 1) — each household member has an Ed25519 **user** key separate
from the household's instance key. When a household publishes one of its
users (`USERS_SYNC` / `USER_UPDATED`, capability v_25) the per-user entry
may carry a *dual-signed* binding, verified by
`verify_user_identity_assertion`:

- The **USER self-signature** (`user_signature`, base64url) covers
  `user_identity_signed_bytes` — a length-prefixed (`_lv`) encoding under
  the `sh/user-identity/v1` domain tag binding `user_id`, `instance_id`,
  `username`, the user public key, and the suite. It proves the user
  holds their own key, independent of the hosting instance.
- The **INSTANCE signature** (`user_assertion_signature`, base64url)
  covers `instance_assertion_signed_bytes`: the legacy
  `user_assertion_signed_bytes` (byte-for-byte back-compat) **extended**,
  when a binding is present, under a `user-binding` domain separator with
  the user pubkey + suite. So the instance signature *commits to the
  specific user key* — verified against the envelope sender's pinned
  instance key, this closes the key-transplant flaw (a swapped user key
  can't reuse the household's instance signature).

The suite tag is `user_sig_suite` (today only
`USER_SIG_SUITE_ED25519 = "ed25519"`, validated against
`SUPPORTED_USER_SIG_SUITES`); a present-but-unknown suite raises
`UnsupportedUserSigSuite` with **no default fallback** (a first-revision
payload that omits the suite defaults to `ed25519`, the documented
migration tripwire). Only the public half ever federates; the private
seed is KEK-wrapped in `users.user_identity_private_key`. See
[`protocol/user-identity.md`](protocol/user-identity.md).

**Binary media chunks** (`federation/media_framing.py`,
`federation/encoder.py:encrypt_bytes`) — media on the `fed-media-v1`
DataChannel ships the raw chunk as `nonce(12) ‖ AES-256-GCM(ct+tag)`,
**not base64**. The chunk's wrapping header is an ordinary signed
federation envelope, so origin auth + replay are the §24.11 envelope
guarantees unchanged. The binary payload is bound to that signed
envelope by a `chunk_sha256` field — the b64url SHA-256 of the
**plaintext** chunk — carried *inside* the AES-GCM-encrypted,
signature-covered envelope metadata. The receiver verifies
`sha256(plaintext) == chunk_sha256` (constant-time) after decryption,
so the hash commits to the exact bytes written to disk; tampering with
the payload fails the hash, tampering with the hash fails the GCM tag
or the signature. The metadata carries a `media_aead_suite` tag (today
only `"aesgcm-256"`, validated against `SUPPORTED_MEDIA_AEAD_SUITES`,
rejected-not-defaulted on unknown). **Frame suite (v_81):** the frame
format itself is tagged `media_frame_suite` (`"fed-media-v1"`,
`MEDIA_FRAME_SUITE_V1` in `SUPPORTED_MEDIA_FRAME_SUITES`, unknown →
`UnsupportedMediaFrameSuite`) inside the same signed metadata. Over the
HTTPS inbox the same frame is the body behind a 4-byte magic `"\0SHM"`
(never the start of a JSON text — the inbox tells the shapes apart from
the body, not a header) and a suite byte (`MEDIA_FRAME_SUITE_IDS`:
`0x01` = `fed-media-v1`), so the receiver knows the layout before it
parses; an unknown byte is refused, and the signed `media_frame_suite`
must equal it (the byte itself is unsigned). A channel frame from a
v_14..v_80 sender has no field and reads as v1 — the migration tripwire.
A new layout ships as a sibling byte + suite name. **Through the GFS relay
(v_87):** that same `\0SHM` body is sealed once more to the recipient's
static X25519 key-wrap key and sent as `"\0SHR" | u8 version 1 |
to_instance | sealed` (`federation/gfs_relay_media.py`), where `sealed` =
`u8 kem-suite id | eph_pk (32) | nonce (12) | AES-256-GCM(ct || tag)`. The
kem-suite byte maps through `KEM_SUITE_IDS` (`0x01` = `"x25519"`, the
suite the JSON relay seal tags as `kem_suite`) and must be in
`SUPPORTED_KEM_SUITES`; an unknown byte is refused with
`UnsupportedKemSuite`, never defaulted — the Phase-2 hybrid takes a new
byte. Key: HKDF-SHA256 over the ephemeral DH output with its own `info`
(`socialhome/relay-media:v1`, distinct from the JSON seal's
`space-keywrap:v1`). AAD: `socialhome/relay_media/v1|` + the outer prefix
(magic, version, recipient id) + the kem-suite byte + `eph_pk`, so a relay
that re-addresses a frame, rewrites its suite byte or swaps the ephemeral
key breaks the tag. Only `sealed` lengths of exactly one bucket + 61 bytes
are accepted, on the GFS and on the household. The plaintext is
`u32 length | body | zero padding` to a size bucket (64 / 128 / 256 /
516 KiB / the 528 KiB cap) so the GFS sees a bucket, not a size. The outer
version byte names the layout the GFS reads (`SUPPORTED_RELAY_MEDIA_VERSIONS`,
`domain/relay_media_frame.py`). **Nonce budget:** both the metadata
AEAD and the chunk AEAD draw a fresh random 96-bit nonce under the same
directional session key already used for every JSON envelope to that
peer. Chunking raises the messages-per-key count (a 200 MiB video ≈ 400
chunks × 2 GCM ops), but stays ~7–8 orders of magnitude under the NIST
SP 800-38D random-nonce birthday bound (~2³² messages/key) for any
realistic peer lifetime — never introduce a deterministic/counter nonce
that could collide with this random-nonce stream. See
[`protocol/media.md`](protocol/media.md).

**Binary app frames** (`federation/app_framing.py`) — app messages on the
`fed-app-v1` DataChannel (capability v_17) follow the same binary wire layout
as the media channel: `nonce(12) ‖ AES-256-GCM(ct+tag)` in the payload bytes,
wrapping header is a signed federation envelope, payload is bound to the header
by a `payload_sha256` field carried inside the encrypted envelope metadata
(identical pattern to `chunk_sha256` on the media channel).  Constants:
`APP_AEAD_SUITE_AESGCM_256 = "aesgcm-256"`, validated against
`SUPPORTED_APP_AEAD_SUITES`; unknown suites raise `UnsupportedAppAeadSuite`
with no default fallback.  Payload ceiling: 1 MiB (tighter than the 4 MiB
media ceiling — app messages are chess moves and whiteboard deltas, not media
blobs).  The JSON `APP_MESSAGE` event fallback uses the same per-pair AES-256-GCM
session key as every other federation envelope (no additional symmetric key
material is needed).  See [`protocol/apps.md`](protocol/apps.md).

**WebRTC SDP signing** (`federation/sdp_signing.py`) — Ed25519
signature over `<sdp_type>:<sdp>` so a MITM can't swap DTLS endpoints.

**Owner-bound row ids** (`federation/owner_bound_id.py`, v_34 albums,
v_36 every other federated row with an owner — space posts, comments,
gallery items, calendar events, tasks, pages, stickies and moments; v_39
space timetables, bound with no legacy window) — a
new row's id commits to its creator, so no other household can claim it
first. The kind (`gallery-album`, `space-post`, `space-comment`,
`gallery-item`, `space-calendar-event`, `space-task`, `space-page`,
`space-sticky`, `space-timetable`, `moment`) domain-separates the commitment per table; the
`moment` kind is unscoped (`UNSCOPED_KINDS`) — its space component is the
empty string, and a scoped kind with no space (or an unscoped one with a
space) never verifies. 32 hex characters in the UUIDv8 layout: `id[0:16]` is a random
nonce (with the UUID version nibble `8`), `id[16]` the suite nibble in the
variant position (`8` = `OWNER_BOUND_ID_SUITE_SHA256`; receivers check it
against `SUPPORTED_OWNER_BOUND_ID_SUITES` and refuse anything else, no
default) and `id[17:32]` the first 60 bits of
SHA-256(`"socialhome/owner-bound-id/v1"` ‖ kind ‖ space_id ‖
owner_user_id ‖ nonce, NUL-separated). Forging a claim for another owner
means a 60-bit preimage per attempt, and the claimed owner must still be
seated on the signing household. A commitment, not a signature — hash-based,
so no PQ migration is needed beyond a suite bump if SHA-256 ever is.

**GFS cluster frames** (`global_server/cluster.py`) — node-to-node gossip on
`POST /cluster/sync` is signed with the GFS identity seed
(`gfs_identity.seed`) over the exact canonical-JSON body bytes, signature in
the `X-Node-Signature` header:

```
{type, from, to, ts, nonce, sig_suite, payload}   # sort_keys, separators=(",", ":")
to        : recipient node id  # another node → 409 wrong_recipient; absent → accepted
ts        : int unix seconds   # ±300 s of the receiver, not before its start
nonce     : b64url(16 random bytes)
sig_suite : "ed25519"          # unknown value → 400, no fallback
```

`CLUSTER_SIG_SUITE_ED25519` / `SUPPORTED_CLUSTER_SIG_SUITES` /
`UnsupportedClusterSigSuite`. A frame with **no** `sig_suite` is from a node
older than the field and is read as Ed25519 — the migration tripwire once
every node ships it; the PQ sibling (`ed25519+mldsa65`) is a suite bump. The
verify key is one the receiver already holds — its own identity key (shared
seed) or the key an operator approved for that node — never one the frame
carries (see `docs/architecture.md`, "GFS cluster membership"). Replay
defence is the `ts` window, a per-node cache of BLAKE2b-256 digests of
accepted frame bytes (each kept until its own `ts` + 301 s on the wall clock;
anything forgotten raises a `ts` floor, so a wall-clock step back never
reopens a replay), and the signed recipient `to`: a frame for node A is
refused by node B. `to` is left out only by older senders and by a HELLO to
a configured URL whose node id the sender does not know yet — those can be
replayed once to each other node inside their window.

**Sealed wall-panel connect claim** (`dashboard/claim_seal.py`) —
*Connect from Home Assistant* hands an ESPHome wall panel its single-use
pairing claim through an ESPHome action called via Home Assistant, and
HA's recorder stores every action's data. So the action carries only
ciphertext, sealed to the panel (ECIES):

- The panel generates an X25519 keypair once (NVS; new on "Forget
  server" / factory reset) and publishes the public half in its
  diagnostic text sensor *Social Home key* (32 bytes, unpadded base64url,
  43 characters — refused unless canonical).
- Social Home seals `{"claim", "url"}` (compact JSON) with a fresh
  ephemeral X25519 key per Connect: `shared = X25519(e, panel_pub)`
  (an all-zero / small-order result is refused);
  `key = HKDF-SHA256(shared, salt = epk ‖ panel_pub, info =
  "socialhome-panel-claim-v1", L = 32)`; AES-256-GCM with a random
  12-byte nonce and `AAD = suite ‖ panel_pub`. The ephemeral key is new
  every time, so a (key, nonce) pair never repeats.
- Wire shape — the action's one variable, `sealed`, compact JSON:

  ```json
  {"ct": "<b64url ct‖tag>", "epk": "<b64url 32>", "nonce": "<b64url 12>",
   "suite": "x25519-hkdf-sha256-aes256gcm"}
  ```

- Suite contract: `PANEL_CLAIM_SUITE_X25519_AESGCM`,
  `SUPPORTED_PANEL_CLAIM_SUITES`, `UnsupportedPanelClaimSuite`. The
  receiver (the firmware; `open_sealed_claim` is the reference) checks
  the suite before any key work and refuses unknown or missing ones —
  there is no default and no plaintext form (the firmware was never
  released without it). Every other failure is one silent refusal.
- The address goes inside the seal — for integrity, not secrecy. Sealed
  in one AEAD with the claim, it can't be swapped: were it plaintext next
  to a sealed claim, whoever can call the action could point the panel at
  their own server, collect the claim it sends there and spend it at the
  real dashboard (the MAC and public key are no secrets). Keep it inside.
- Binding: the pending claim (only its SHA-256 in memory) remembers the
  panel key it was sealed to; `POST /api/display/v1/pair/claim` must
  present it in `X-Display-Key` (compared in constant time, alongside the
  MAC); a mismatch burns the claim and answers the same uniform 404. This
  is a consistency check, **not proof of possession**: the public key is
  readable in HA (`GET /api/states`, the recorder), like the MAC. What
  keeps the claim from anyone but the panel is the seal — only the
  private key opens it.
- The seal gives confidentiality, **not sender authentication**
  (anonymous ECIES): anyone who can call the panel's ESPHome action
  through HA and reads its public key can seal a request of their own —
  a claim for another dashboard, which the panel then pairs with
  (connecting a paired panel replaces its pairing). That is the same
  trust Connect already puts in Home Assistant (whoever runs its actions
  can also reflash the panel); it is not widened here.
- What HA (and its recorder, history, logbook and API readers) sees: the
  ciphertext and the panel's public key, never the claim or the address. Shared vectors (fixed keys and nonces, with intermediate
  values and must-refuse cases):
  `docs/display-api/v1/fixtures/sealed-claim-vectors.json`, opened by
  both `tests/dashboard/test_claim_seal.py` and the firmware's host
  tests.
- PQ: the claim lives 10 minutes and pairs once, so harvest-now-decrypt-
  later gains a dead claim (the dashboard address is the only lasting
  content). Phase 2 is a sibling suite
  (`x25519+mlkem768-hkdf-sha256-aes256gcm`: longer `epk` / panel key,
  same shape).

**Standalone auth** — `StandaloneAdapter` hashes passwords with scrypt
and embeds parameters in the stored hash: `scrypt$16384$8$1$<salt
hex>$<hash hex>`. Parameters can be bumped without a schema change.

### Space media in a GFS cache (`aesgcm-256-pad-det`)

A space member seated from an invite link and a follower of a global space
read the space only through a GFS, which caches the space's files as
ciphertext ([`protocol/media.md`](protocol/media.md#space-media-via-the-gfs-cache-v_80),
v_80). The author's household seals each file once
(`socialhome/space_media_seal.py`, suite `SPACE_MEDIA_SUITE_AESGCM256_PADDED`
= `"aesgcm-256-pad-det"`):

- **Key.** `media_key = HKDF-SHA256(content key of epoch E, salt=None,
  info=b"sh-space-media:v1")`. Whoever holds the space content key for that
  epoch (a member, a follower that received the key) can open the file;
  only the derived key leaves `SpaceContentEncryption.media_key` — never the
  content key itself.
- **Deterministic nonce.** `nonce = HKDF-SHA256(media_key, salt=None,
  info=b"sh-space-media:v1|nonce|" ‖ item_id ‖ "|" ‖ origin ‖ "|" ‖
  filename ‖ "|" ‖ hex(SHA-256(file)), length=12)`. The same file sealed
  again for the same item by the same household is the byte-identical blob
  (the same `blob_id`), so a re-upload after the cache dropped it matches
  the descriptor readers already hold, and the sender keeps no sealed copy.
  Every AAD input is in the derivation, so one nonce never meets two AADs
  (or two files) under one key — no GCM nonce reuse.
- **AAD.** `b"socialhome/space-media/v1|" ‖ suite ‖ "|" ‖ space_id ‖ "|" ‖
  epoch ‖ "|" ‖ item_id ‖ "|" ‖ origin ‖ "|" ‖ filename` — `item_id` the item
  that shows the file, `origin` the household that sealed it (the one a
  reader authenticates as delivering the item). A blob can't be moved onto
  another space, epoch, item, household or file. Every member holds the key,
  so the AAD does not stop a member sealing its own bytes: what stops it
  taking over another item's picture is the reader's naming — a fetched file
  lands under `gfs_space_media_name(space, delivering household, item, filename)`
  (`sg-…`), never under the bare file name
  ([`protocol/media.md`](protocol/media.md#space-media-via-the-gfs-cache-v_80)).
- **Padding.** The moment-media buckets (`moment_public_media.PAD_BUCKETS`,
  4 KB … 8 MiB + 4): plaintext `u32 length ‖ file ‖ zeros`; at most 8 MiB of
  file. Wire: `nonce ‖ ciphertext+tag`.
- **Address.** Bound to the GFS scope the blob is uploaded under:
  `blob_id = SHA-256("sm1|" ‖ scope ‖ "|" ‖ scope_id ‖ "|" ‖ blob)`
  (`domain/gfs_space_media.space_media_address`, `addr_suite: "sm1"` in the
  signed claim and in every `media_refs` entry). The GFS recomputes it on
  upload; a reader recomputes it with the scope id it knows itself (the space
  id, or its own channel id) before decrypting — so a blob fetched from one
  scope can never be stored at, or accepted from, another scope's address.
  Unknown address suites are refused.
- **Suite.** Every `media_refs` entry names its suite; receivers refuse any
  other value (`UnsupportedSpaceMediaSuite`), never a default.

Residual: the deterministic nonce reveals that the same file was sealed
twice under the same key — which the content address shows anyway. It does
not reveal anything about the file. Post-quantum: AES-256 is
Grover-resistant (~128-bit); the key travels over the space content key's
existing delivery channel (`KEY_SUITE_AESGCM_256`), which is where the PQ
migration happens.

### Mailbox registration tickets (`privacypass-blindrsa2048-sha384-pss`)

`POST /gfs/mailbox/register` is anonymous, so every NEW mailbox spends one
ticket a registered household fetched earlier
([`protocol/gfs-relay.md`](protocol/gfs-relay.md#mailbox-registration-tickets)).
The ticket is standard **Privacy Pass**, no home-made scheme: RFC 9576
architecture, RFC 9577 `TokenChallenge` / `Token` encodings, RFC 9578 §6
publicly verifiable issuance (token type `0x0002`), blind RSA RFC 9474
variant `RSABSSA-SHA384-PSS-Deterministic` (SHA-384, MGF1-SHA-384, 48-byte
salt, identity message preparation) on a 2048-bit key.

- **Suite.** `TICKET_SUITE_PP_BLINDRSA = "privacypass-blindrsa2048-sha384-pss"`
  in `SUPPORTED_TICKET_SUITES` (`socialhome/privacy_pass.py`); it rides as
  `suite` in the signed `/gfs/info` capability `mailbox_tickets` and the
  ticket request / response, and as `ticket_suite` on register. Unknown →
  `UnsupportedTicketSuite` (GFS: `400 unsupported_ticket_suite`), never a
  fallback.
- **Key id.** `issuer_key_id` = SHA-256 of the key's RSASSA-PSS
  SubjectPublicKeyInfo (RFC 9578 §6.5), b64url in the capability; the
  household recomputes it from `public_key` and refuses a mismatch.
- **Challenge.** One fixed `TokenChallenge`: issuer `gfs.social-home.io`,
  origin_info `mailbox-register`, empty redemption context (tickets are
  fetched in batches ahead of use). The GFS checks its SHA-256 in every
  token, so a token minted for another purpose never registers a mailbox.
- **Unlinkability.** The GFS signs only blinded messages and keeps none; the
  blinded message it saw is statistically independent of the token it
  later verifies, so no issuance can be matched to a redemption.
- **Key consistency.** Against key partitioning (a key per household to tag
  tickets) the household's `TicketKeyGuard` requires, before blinding and
  before redeeming, the same key in an anonymous read of `/gfs/info`, at
  most one new key per epoch (pinned `(key_id, first_seen)`), and
  `epoch_days` ≥ 7. The anonymity set is the households that fetched under
  the same key in that epoch.
- **Keys.** One per epoch (`mailbox_ticket_epoch_days`, 30), generated by the
  first GFS node that needs it and stored as unencrypted PKCS#8 in the GFS
  database (`gfs_ticket_issuer_keys`) so every cluster node signs and
  verifies with it; accepted for redemption until two epochs after it was
  made. Protect and back up the GFS database like the identity seed.

**Why RSA.** There is no standardised post-quantum blind signature yet;
blind RSA is the one Privacy Pass publicly verifiable issuance defines and
deploys. A quantum forger could mint tickets (= mailboxes, the sybil bound
this replaces), not read anything. Phase 2: a PQ (or hybrid) issuance ships
as a sibling suite on the same `suite` tag, the GFS advertising whichever
it issues.

**Library.** No maintained, MPL-compatible Python implementation of RFC
9474 exists on PyPI, so `socialhome/privacy_pass.py` builds it on the
`cryptography` package. RSASSA-PSS verification — of a redeemed token and
of the unblinded signature inside `finalize` — is OpenSSL's; only
EMSA-PSS-ENCODE, the blinding arithmetic and the raw RSASP1 are written
here. `blind_sign` re-blinds the base with a fresh random factor before
RSASP1 (its timing does not follow the message) and checks the result with
RSAVP1 before it leaves (a fault never leaks the key). The RFC 9474 A.3 and
RFC 9578 A.2 test vectors are mandatory tests (`tests/test_privacy_pass.py`).

### Member key cards (v_89)

Every v_89 household that reaches a space through a GFS — and every member
of such a space — signs one small **member card** and hands it to the
space's host (sealed redeem / ACK field `card`, or `SPACE_MEMBER_CARD`); the
host passes it on to the space's seated households (followers included
since v_96) in `SPACE_MAILBOX_DIRECTORY`
([`protocol/gfs-relay.md`](protocol/gfs-relay.md#one-mailbox-per-household-reachable-by-every-member-v_89)).
It replaces v_88's per-space directory entry (never released). The card is
`{instance_id, identity_pk, keywrap_pk, keywrap_sig, proto_version, rev,
mailbox | null, sig_suite, sig}`, `mailbox` being `{mailbox_id, kem_pk,
kem_suite, sign_pk, gfs, gen}` — the household's ONE mailbox at that GFS.
Two suite tags ride in it, each validated with no fallback
(`domain/member_card.py`, `federation/member_card.py`):

- **Card signature.** `sig_suite: "ed25519"`
  (`CARD_SIG_SUITE_ED25519` in `SUPPORTED_CARD_SIG_SUITES`): the household
  identity key over `"sh-member-card:v1\n"` + canonical JSON
  (`canonical_json.canonical_bytes`) of every card field except `sig`. The
  card is **self-certifying**: the receiver checks that `instance_id`
  derives from `identity_pk` (§4.1.2), verifies the signature under it,
  and checks the key-wrap binding (`verify_keywrap_binding`). A host that
  passes cards on can withhold or drop one, never forge or alter one.
  Phase 2 adds `"ed25519+mldsa65"` beside it.
- **Mailbox seal.** `kem_suite: "x25519"` (`CARD_KEM_SUITE_X25519` in
  `SUPPORTED_CARD_KEM_SUITES`): a frame for the mailbox is the same
  ephemeral X25519 ECIES seal as the relay (`seal_to_keywrap`; for media
  the `\0SHR` seal), made to the card's `kem_pk` instead of the
  household's key-wrap key. The JSON envelope is padded to the relay size
  buckets first, so the bytes per envelope do not change.

An unknown suite raises `UnsupportedMemberCardSuite` (an
`InvalidMemberCard`, a `ValueError`); so do a card whose fields do not
match exactly, a `mailbox_id` that is not the claim key's
(`base32(SHA-256("sh-mbx-v1" ‖ sign_pk))[:32]`) or equals the instance id,
a key-wrap key not bound to the identity, and — when handed over by its
own household — a card naming another household. A refused card is
dropped: that household gets no mailbox target and stays reachable only
the instance-addressed way or through the host. A card in a redeem / ACK
may name a mailbox only at the GFS the body came through.

The mailbox keys derive from the **mailbox root**, a 32-byte secret stored
KEK-wrapped in `instance_config` (`gfs_mailbox_root`), with HKDF-SHA256 from
(GFS id, generation) only — no space id — so one mailbox serves every
space and only `{gen, gfs}` per GFS is stored (`instance_config`
`gfs_mailboxes`).

**Lazy seats and the host hop.** A member seats a carded household from the
card's key-wrap key: static–static session keys, no round-trip — like the
app table seat keys, no forward secrecy for the life of those keys. When it
cannot reach that household's mailbox it sends a three-hop `SPACE_ROUTED`
`[member, host, member]` through the space's host, whose inner payload is
sealed to the target's **static** key-wrap key from its card instead of a
per-route ephemeral (`federation/host_hop.py`; no `SPACE_FIND_ROUTE`
probe). The host sees only ciphertext; the origin signature (v_31) still
binds `path[0]`. That leg has no forward secrecy either: a later leak of
the target's key-wrap key opens recorded host-hop payloads.

Post-quantum: X25519 and Ed25519 here move with the rest of the relay
(`x25519+mlkem768`, `ed25519+mldsa65`) as sibling suites.

## Key storage

### Database

| Table | Column | Content | Wrapped? | AAD |
|-------|--------|---------|----------|-----|
| `instance_identity` | `identity_private_key` | 32-byte Ed25519 seed | KEK AES-256-GCM | — |
| `instance_identity` | `identity_public_key` | 32-byte Ed25519 public key (hex) | no | — |
| `instance_identity` | `pq_private_key` | ML-DSA-65 secret key | KEK AES-256-GCM | — |
| `instance_identity` | `pq_public_key` | ML-DSA-65 public key (hex) | no | — |
| `instance_identity` | `routing_secret` | 32-byte HMAC key (hex) | no *(local-only, never transmitted)* | — |
| `users` | `user_identity_private_key` | 32-byte Ed25519 user seed (per-user identity, Phase 1) | KEK AES-256-GCM | — |
| `users` | `user_identity_public_key` | 32-byte Ed25519 user public key (hex) | no | — |
| `users` | `user_pq_private_key` | ML-DSA-65 user secret key (reserved for PQ; NULL in Phase 1) | KEK AES-256-GCM | — |
| `users` | `user_pq_public_key` | ML-DSA-65 user public key (hex; reserved for PQ; NULL in Phase 1) | no | — |
| `remote_users` | `user_identity_public_key` | Remote user's Ed25519 public key (hex), stored only after the dual-signed binding verifies | no | — |
| `remote_instances` | `key_self_to_remote` | 32-byte session key | KEK AES-256-GCM | — |
| `remote_instances` | `key_remote_to_self` | 32-byte session key | KEK AES-256-GCM | — |
| `remote_instances` | `remote_identity_pk` | Peer Ed25519 public key (hex) | no | — |
| `remote_instances` | `remote_pq_identity_pk` | Peer ML-DSA-65 public key (hex) | no | — |
| `remote_instances` | `sig_suite` | Negotiated per-peer suite | no | — |
| `space_keys` | `content_key_hex` | 32-byte space content key | KEK AES-256-GCM | `space_id` |
| `app_group_sessions` | `seat_key_json` | This household's X25519 seat key at a group table (`priv` KEK-wrapped; `pub` + identity signature in the clear) | `priv`: KEK AES-256-GCM | `socialhome/app_group/seat_key_at_rest\|session_id` |
| `moment_public_keys` | `key_sealed` | 32-byte public-moment step key at `key_step` of generation `key_gen` (own or delivered, v_62), advanced in place | KEK AES-256-GCM | `moment-public-key\|own\|delivered\|author\|key_gen` |
| `pending_pairings` | `own_dh_sk` | X25519 ephemeral secret | KEK AES-256-GCM | — |
| `instance_config` | `gfs_mailbox_root` (key) | 32-byte household GFS mailbox root (v_89); every mailbox key derives from it with the GFS id and a generation | KEK AES-256-GCM | — |
| `platform_users` | `password_hash` | `scrypt$N$r$p$salt$hash` | self-contained (params + salt embedded) | — |
| `api_tokens` | `token_hash` | `sha256(token)` | no | — |

### Filesystem

| Path | Content | Permissions |
|------|---------|-------------|
| `{data_dir}/.kek_salt` | 32-byte random salt (input to KEK HKDF) | `0600` |
| `{data_dir}/.vapid_private.pem` | P-256 ECDSA private key (PKCS8 PEM) | `0600` |
| `{data_dir}/.vapid_public.txt` | P-256 public key (base64url uncompressed point) | `0644` |

On a **GFS** (the separate relay deploy artifact) one more file lives beside
its database:

| Path | Content | Permissions |
|------|---------|-------------|
| `{data_dir}/gfs_identity.seed` | 32-byte Ed25519 seed — the GFS's identity key: signs cluster gossip and the `/gfs/info` capability block, and its public half is what households pin at pair time | `0600` |

Minted randomly on first boot (`secrets.token_bytes(32)`) and read back on
every later boot, or replaced by `[server] signing_seed_hex` / `GFS_SIGNING_SEED`
(64 hex chars) when the operator injects it from a vault. It is never derived
from configuration: deriving it from the publicly-served `gfs_instance_id`
would let anyone recompute the private key and forge a signed capability
block. Losing the file changes the server's identity, so every paired
household must re-pair.

The KEK itself is never stored — it's re-derived from the salt on each
startup via `KeyManager.from_data_dir`. Passphrase-mode deployments
use `KeyManager.from_passphrase(passphrase, salt)`; losing the
passphrase bricks the instance's existing wrapped keys.

### Recovery Kit (`.shrk`)

A **Recovery Kit** is a passphrase-sealed off-box export of the household's
**trust layer** — the at-rest key material that the regular shareable backup
deliberately excludes — so the SAME `instance_id` can be reconstituted on
fresh hardware after disk loss without re-pairing. It captures the
`instance_identity`, `remote_instances`, `spaces`, and `space_keys` rows
(KEK-wrapped values dumped **verbatim**, still wrapped) plus the `.kek_salt`
that re-derives the runtime KEK — so a restored host decrypts those wrapped
values natively. (`spaces` captures every space row; for owned spaces it
also carries the KEK-wrapped signing seed, so you remain the owner after
recovery.) Impl: `services/recovery_crypto.py` (codec) +
`services/recovery_kit_service.py` (build/restore). In `haos` mode the HA
Supervisor backup already captures `{data_dir}` (DB + `.kek_salt`), so the
Kit is the path for `standalone` / `ha` deployments.

The file is one JSON object: a **clear header** + a sealed body. The header
is the AEAD associated data, so tampering any field (e.g. swapping
`instance_id` onto another household, or downgrading a suite) breaks
decryption.

| Field | Content |
|-------|---------|
| `kit_version` | `1` (receivers reject any other) |
| `kdf_suite` | `scrypt-n16384-r8-p1` (`SUPPORTED_RECOVERY_KDF_SUITES`) |
| `aead_suite` | `aesgcm-256` (`SUPPORTED_RECOVERY_AEAD_SUITES`) |
| `instance_id` | the sealing household (clear, for pre-decrypt display) |
| `created_at` | seal time (ISO-8601) |
| `seal_salt` | b64url, 32-byte scrypt salt for the passphrase |
| `nonce` | b64url, 12-byte AES-GCM nonce |
| `ciphertext` | b64url, `AES-256-GCM(payload)`, AAD = canonical header |

- **KDF:** `scrypt(N=2^14, r=8, p=1)` over the UTF-8 passphrase + `seal_salt`
  → 32-byte AES key. Distinct from the KEK's HKDF — the Kit's passphrase seal
  is a **second** layer protecting the `.kek_salt` + wrapped rows off-box.
- **Suite tags** follow the project's `*_suite` contract: validate against the
  `SUPPORTED_RECOVERY_*_SUITES` frozensets, **no default fallback** — an
  unknown suite raises `UnsupportedRecoverySuite`.
- **Fail-closed restore:** writes `.kek_salt`, then a **KEK self-test**
  (decrypt the wrapped identity seed) runs *before* any row is inserted;
  restore refuses a non-empty instance and rolls back atomically on failure.

## Derivation chains

- `KEK = HKDF-SHA256(salt, length=32, info=b"socialhome/kek/from-data-dir")`
- Pairing directional keys (post-ECDH):
  - `key_self_to_remote = HKDF-SHA256(shared_secret, info=b"socialhome/session/self-to-remote")`
  - `key_remote_to_self = HKDF-SHA256(shared_secret, info=b"socialhome/session/remote-to-self")`
- ID derivation (public, deterministic, no secret):
  - `instance_id = base32(SHA256(identity_pk)[:20]).lower()`
  - `space_id    = base32(SHA256(space_pk)[:20]).lower()`
  - `user_id     = base32(SHA256(instance_pk ‖ 0x00 ‖ anchor)[:20]).lower()`
    — `anchor` is the person's `identity_anchor or username`.
  - **Person-ID anchor proof on seating (P5).** A host seats a person
    another household names only when that household proves the id:
    the request carries the person's anchor inside its encrypted payload /
    sealed body — `redeemer_anchor` (§D2 / mesh `SPACE_INVITE_TOKEN_REDEEM`,
    §D2b bootstrap redeem), `invitee_anchor` (`SPACE_PRIVATE_INVITE_ACCEPT`),
    `user_anchor` (`SPACE_JOIN_REQUEST`, GFS join request; a member's request
    carries it too, its seat proven at the redeem of the answer; checked for a
    follow) — and the host checks `derive_user_id(sender_pk, anchor) ==
    user_id` (`space_member_guard.user_id_proven`, fail closed). `sender_pk`
    is a key the host already holds: the pinned `remote_instances` key, a
    mesh-only sender's origin-authenticated mesh claim (derives to the
    sender), or a §D2b body's `identity_pk` (bound to `instance_id` by
    `derive_instance_id`). No new key, signature or suite: the anchor is a
    public derivation input, not a secret, and the check reuses the
    self-certifying id. Checked before any ban / seat / roster / token read,
    refused like every other refusal (no probing), mandatory (no version
    fallback — a version is the requester's own claim).
- Space media key and nonce (v_80, GFS media cache):
  - `media_key = HKDF-SHA256(epoch content key, salt=None, info=b"sh-space-media:v1")`
  - `nonce = HKDF-SHA256(media_key, salt=None, info=b"sh-space-media:v1|nonce|" ‖ filename ‖ "|" ‖ hex(SHA-256(file)))[:12]`
- Moment return-token key (v_67, never sent, nothing stored):
  - `k = HKDF-SHA256(routing_secret, salt=None, info=b"moment-return:v1")`
- Public highlight link secret (the `#k=` fragment, never sent to a server):
  - `link_secret = HKDF-SHA256(identity_seed, salt="", info=b"sh-highlight-link:v1" ‖ 0x00 ‖ highlight_id ‖ 0x00 ‖ token)`
  - Nothing is stored for it, so it is bound to the **long-term identity
    seed**: an identity rotation (a new seed) changes every link secret, and
    every public highlight link made before the rotation stops opening. The
    author makes new links from the highlight's share menu; nothing on the
    GFS changes (its old tokens simply open nothing). The household only
    derives a secret for a share token it minted itself and still holds
    (`highlight_public_tokens`), of at most 256 characters.

## Post-quantum migration path

### Threat: harvest-now-decrypt-later

A quantum adversary can record federation traffic today and decrypt it
years later once a fault-tolerant quantum computer exists. What's at
risk depends on the primitive:

| Primitive | Risk tomorrow | Mitigation in v1 |
|-----------|---------------|------------------|
| Ed25519 identity signatures | Forgeable — attacker can impersonate any peer in replays | **Hybrid Ed25519+ML-DSA-65** (this doc) |
| X25519 pairing ECDH | Shared secret recoverable; all historical envelopes readable | Phase 2 — ML-KEM-768 for pairing |
| AES-256-GCM payload | Safe (Grover ⇒ ~128-bit) | No change needed |
| P-256 VAPID | VAPID JWT forgeable | Phase 3 — pending Web Push spec update |

### The suite contract

The wire-format building block is the `sig_suite` field. Its grammar:
`<algo>` or `<algo>+<algo>+…`, where each `<algo>` appears in
`socialhome/federation/crypto_suite.KNOWN_ALGORITHMS`. Current
registry:

- `ed25519` — classical.
- `mldsa65` — ML-DSA-65 (FIPS 204, NIST security level 3).

A hybrid envelope's `signatures` map must contain exactly one entry
per algorithm in the suite. Verification is AND — missing or invalid
entries reject the envelope.

Extending the suite with a third algorithm (e.g. SLH-DSA for
long-term archival signatures) is a three-step change:

1. Add the identifier to `KNOWN_ALGORITHMS` + `SUPPORTED_SUITES`.
2. Add a signer class alongside `PqSigner`.
3. Extend `FederationEncoder.sign_envelope_all` /
   `verify_signatures_all` to dispatch on the new identifier.

No wire-format or schema change is needed — the `signatures` map
grows naturally.

### Phase 1 — hybrid signatures (done)

- Config: `federation_sig_suite = "ed25519+mldsa65"`.
- Library: `liboqs-python` via the `pq` optional extra.
- Identity: on startup, `ensure_instance_identity` mints an ML-DSA-65
  keypair and persists the secret KEK-encrypted in
  `instance_identity.pq_private_key`. On an existing deployment that
  later enables hybrid, the bootstrap upgrades the row in place.
- Pairing: QR payload carries `pq_identity_pk` + `sig_suite`. The
  receiver runs `crypto_suite.negotiate`; a classical peer paired
  with a hybrid peer runs classical for that pair.
- Wire: every outbound envelope emits the `signatures` map with the
  per-peer suite's algorithms. Every inbound envelope is rejected
  unless every entry verifies.
- Moment signatures: `origin_sig_suite` (v_35), `reaction_sig_suite`
  (v_67) and `counts_sig_suite` (v_69) follow the same contract — each a
  `*_SUITE_ED25519` constant, a `SUPPORTED_*` frozenset and an
  `Unsupported*` error, ready for the hybrid sibling.
- User identity: the per-user binding's `user_sig_suite` follows the
  same suite contract. The PQ migration is wire-additive — grow
  `SUPPORTED_USER_SIG_SUITES` with a sibling
  `USER_SIG_SUITE_*` constant for the hybrid `"ed25519+mldsa65"` variant
  and ship the parallel ML-DSA-65 user signature alongside the Ed25519
  one (the reserved `user_pq_public_key` / `users.user_pq_*` columns
  already hold the material). The signed-bytes layout is unchanged; a
  v_25 receiver that only knows `"ed25519"` rejects the new suite via
  `UnsupportedUserSigSuite` (no default fallback), so the variant ships
  only once both sides advertise it.

### Phase 2 — post-quantum key agreement

Not done in this repo yet. The work is to introduce a `kem_suite`
field to the pairing QR payload and replace X25519 with a hybrid
X25519+ML-KEM-768 KEM (Signal's PQXDH-style). Directional keys would
be derived from the concatenated X25519 + ML-KEM shared secrets
through HKDF. The AES-256-GCM-wrapped session keys on the
`remote_instances` rows stay — only their derivation changes.

### Phase 3 — Web Push VAPID

Blocked on the IETF: Web Push (RFC 8292) currently mandates ECDSA
P-256 for VAPID. When a PQ signature variant lands in the spec,
`services/push_service.py`'s `load_or_create_vapid` grows a PQ branch.
Until then we rely on the transport (browser → push server) being
TLS-protected.

### Phase 4 — retire classical halves

Only once every peer in the federation has rotated to a hybrid suite.
Retirement is a flag on `Config` (`federation_require_pq = True`)
rather than a wire-format change — hybrid receivers start rejecting
classical envelopes. The admin UI should warn about any paired peers
still on `sig_suite = "ed25519"` before the flag is flipped.

## Operator checklist

To enable the hybrid signature suite on a deployment:

1. Install `liboqs-python` next to the existing `socialhome` install:
   `pip install 'oqs @ git+https://github.com/open-quantum-safe/liboqs-python@0.10.0'`
   (PyPI doesn't accept direct URL refs so we can't bundle this as a
   `socialhome[pq]` extra; install it manually). Requires the native
   `liboqs` C library on the host.
2. Set `federation_sig_suite = "ed25519+mldsa65"` in `socialhome.toml`
   (or `SH_FEDERATION_SIG_SUITE=ed25519+mldsa65` as an env var).
3. Restart. `identity_bootstrap` detects the suite change and mints
   the ML-DSA keypair on startup.
4. Re-pair any existing paired peers. Newly paired peers automatically
   negotiate the hybrid suite if they also have it enabled.

`liboqs-python` must be compatible with the host's liboqs C library —
mismatched versions will fail at import. Test this end to end in a
staging deployment before flipping a production instance.

## References

- **NIST FIPS 203** (ML-KEM, standardises CRYSTALS-Kyber).
- **NIST FIPS 204** (ML-DSA, standardises CRYSTALS-Dilithium).
- **NIST FIPS 205** (SLH-DSA, standardises SPHINCS+).
- **Signal "PQXDH"** (2023) — the canonical hybrid KEM protocol
  reference.
- **liboqs-python** — <https://github.com/open-quantum-safe/liboqs-python>.
- **RFC 8292** (VAPID for Web Push).
- **RFC 5869** (HKDF).
- **RFC 7914** (scrypt).
