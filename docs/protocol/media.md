# Media transport — the binary `fed-media-v1` channel

## Summary

Cross-household media (DM attachments and space-post / gallery images)
is delivered as **chunks**. Three transports carry those chunks:

1. **JSON over `fed-v1`** (the original path) — each chunk is a
   base64 string inside the `DM_MEDIA_BLOB` / `SPACE_MEDIA_BLOB`
   federation envelope, AES-256-GCM-encrypted like any event and sent
   on the shared `fed-v1` control DataChannel (or HTTPS inbox /
   `SPACE_ROUTED` on fallback).
2. **Binary over `fed-media-v1`** (capability **v_14**) — a second
   DataChannel multiplexed on the *same* federation `PeerConnection`
   carries each chunk as a length-prefixed binary frame with the raw
   bytes encrypted directly (no base64).
3. **Binary over the HTTPS inbox** (capability **v_81**) — when no
   channel is open, the same frame is POSTed to the peer's own inbox URL
   behind a 4-byte magic and a suite byte; the inbox tells it from a
   JSON envelope by the body alone (see
   [Binary frames on the HTTPS inbox](#binary-frames-on-the-https-inbox-v_81)).

The binary path exists because the JSON path inflates media ~1.77× on
the wire (base64 of the chunk, then base64 of the ciphertext) **and**
forces multi-hundred-KB media frames through the same ordered SCTP
stream as latency-sensitive control events (presence, typing,
reactions) — head-of-line blocking. A second SCTP DataChannel is an
independent stream, so big media no longer blocks control traffic, and
it rides the existing PeerConnection: no extra ICE / DTLS / TURN
handshake.

## Scope

`FederationService.send_media_chunk` tries the legs below in order for
every media chunk; a leg that does not apply or does not land falls
through to the next, so the chunk always delivers:

1. **The `fed-media-v1` DataChannel** — point to point, over a live
   WebRTC link: to a CONFIRMED household we hold a row for (paired, or —
   v_97, `FederationCapability.MIN_FOR_DIRECT_SEAT_LINK` — a seat met
   through a GFS that holds a direct link with us) advertising
   `proto_version ≥ 14` (`FederationCapability.MIN_FOR_MEDIA_CHANNEL`),
   or (v_98, `MIN_FOR_MESH_DIRECT`) to a member household we hold **no**
   row for that asked us for the file with a reply key
   ([Direct links without a seat](#direct-links-without-a-seat-v_98)) —
   only while the channel is open and the chunk fits its negotiated
   message size.
2. **A binary body over HTTPS (v_81)** — to a paired household's inbox
   URL (`proto_version ≥ 81`, `FederationCapability.MIN_FOR_MEDIA_HTTPS`;
   not while it is known to be away or its inbox keeps refusing binary
   bodies), or to the **web address** a household met through a GFS (or,
   v_98, one we hold no row for) announced in its sealed request, once
   that address proved the household
   ([Direct exchange](#direct-exchange-transport-order-and-limits-owner-2026-11-28)).
   A seat's row never carries an inbox URL.
3. **The GFS relay as one binary frame (v_87)** — to a seat
   (`InstanceSource.SPACE_SESSION`) whose GFS proves `envelope_media`
   (`relay_media_ok`), 512 KiB chunks
   ([gfs-relay](./gfs-relay.md#binary-media-frames-v_87)); otherwise JSON
   chunks of `RELAY_JSON_CHUNK_BYTES` (96 KiB). Never for a reply-key
   answer (it has no row and no relay).
4. **The JSON `SPACE_MEDIA_BLOB`** — every older peer's wire shape; a
   mesh-only member gets it through `SPACE_ROUTED` in 384 KiB chunks
   (`ROUTED_CHUNK_BYTES`), so the routed envelope fits the first hop's
   inbox (see [DM media → Chunking](dm-media.md#chunking)).

- **Encryption-first (§25.8.21).** The raw chunk is AES-256-GCM
  encrypted under the directional session key (a reply-key answer: under
  its reply key, used as the session key); nothing media-bearing
  ever crosses the wire in cleartext.

## Frame format

Every frame on `fed-media-v1`:

```
[u8 frame_type][u32 header_len BE][header_bytes][u32 payload_len BE][payload_bytes]
```

- **`frame_type`** — `1` = `MEDIA_CHUNK` (v1). Forward-compatible: a
  receiver skips an unknown type rather than erroring, so future frame
  kinds (flow-control, resume) can share the channel without a new
  label.
- **`header_bytes`** — the signed federation **envelope JSON**,
  verbatim. It is the *same* shape `send_event` builds (`msg_id`,
  `event_type` = `dm_media_blob` / `space_media_blob`, `from_instance`,
  `to_instance`, `timestamp`, `space_id`, `proto_version`, `sig_suite`,
  `signatures`, `encrypted_payload`). The framing layer treats it as
  opaque so the exact signed bytes are re-parsed by the §24.11
  pipeline.
- **`payload_bytes`** — `nonce(12) ‖ AES-256-GCM(raw_chunk)`. Raw
  binary, never base64.

The envelope's `encrypted_payload` is the AES-256-GCM-encrypted **chunk
metadata** (the same fields the JSON `*_MEDIA_BLOB` payload carries —
`media_blob_id` / `message_id` / `filename` / `transfer_id` /
`chunk_index` / `chunk_count` / `final` / … — but **without**
`bytes_b64`), plus two media fields:

- `media_aead_suite` — `"aesgcm-256"`, validated against
  `SUPPORTED_MEDIA_AEAD_SUITES`; unknown suites are rejected with no
  default fallback (the project-wide crypto-suite rule).
- `chunk_sha256` — b64url SHA-256 of the **plaintext** chunk. This is
  the binding (see Security).
- `media_frame_suite` — `"fed-media-v1"` (v_81 on; a channel frame from
  an older sender has none and reads as v1), validated against
  `SUPPORTED_MEDIA_FRAME_SUITES`. Required on the HTTPS inbox, where it
  must equal the body's suite byte.

## Binary frames on the HTTPS inbox (v_81)

With no media channel open, a v_81 peer gets each chunk as one POST to
the inbox URL it advertised — `…/federation/inbox/{inbox_id}`, or Home
Assistant's `/api/socialhome/inbox/{inbox_id}` in ha / haos — instead
of the base64 JSON chunk:

```
[ "\0SHM" ][ u8 frame suite (0x01 = fed-media-v1) ][ one fed-media-v1 frame ]
```

The frame is exactly the channel's (`frame_type` 1, signed header,
sealed chunk); the body carries everything §24.11 needs, nothing rides in
a header. `"\0"` never starts a JSON text, so the inbox decides from the
body alone (`media_framing.is_media_body`) — Home Assistant's inbox
relay (the companion integration through socialhome-client
`forward_inbox_envelope`) forwards every body raw as
`application/octet-stream` and drops custom headers, so it carries both
shapes unchanged and needs no update; the peer's `proto_version` is all
a sender needs. An unknown suite byte is refused
(`UnsupportedMediaFrameSuite`, no default), as are trailing bytes, any
other frame type and any event but `SPACE_MEDIA_BLOB` /
`DM_MEDIA_BLOB` (an extra pipeline step, before any crypto). The header
runs the JSON inbox's §24.11 chain (lookup by inbox id), then the
channel's tail (suites, decrypt, `chunk_sha256`). The body cap is one
512 KiB chunk + 16 KiB (`HTTPS_MEDIA_MAX_BODY_BYTES`), checked against
`Content-Length` once the magic is read and while streaming; binary
bodies have their own per-IP backstop (3 600 / min) and a per-household
budget once the signature verified (600 chunks / min). Any non-2xx answer
sends the JSON chunk instead, and the sender remembers it per peer
(`MediaHttpsBackoff`): a 429 skips the leg for its `Retry-After`, another
4xx for 10 min at once, 5xx / no answer for 10 min after 3 in a row, then
one chunk probes again — see [DM media](dm-media.md#binary-media-on-the-https-inbox-v_81).

Wire cost for a 512 KiB chunk: **525 323 B** binary vs **932 911 B**
JSON (−44 %); a 200 MiB video (400 chunks) 210.1 MB vs 373.2 MB per
receiving household.

## Security model

The binary frame inherits every §24.11 guarantee unchanged, because the
header **is** a normal federation envelope and the receiver runs it
through the same validation pipeline (`validate_inbound_rtc`):

- **Origin authentication** — Ed25519 (suite-aware) signature over the
  envelope. The signed-byte reconstruction in `make_verify_signature` is
  untouched.
- **Replay** — the envelope's `msg_id` against the existing replay
  cache; each chunk is its own envelope with its own `msg_id`.
- **Timestamp / ban / idempotency / deprovisioned-author** — same
  pipeline steps; an `early_response` short-circuit skips assembly.
- **Confidentiality** — chunk + metadata both AES-256-GCM under the
  directional session key.

**Binding the binary payload to the signed envelope.** `chunk_sha256`
lives *inside* the AES-GCM-encrypted, signature-covered metadata. So:

- tampering with `payload_bytes` → the receiver's `sha256(plaintext)`
  check fails;
- tampering with `chunk_sha256` → the GCM tag (or the envelope
  signature) fails;
- swapping payloads between two valid frames → each frame's
  `chunk_sha256` commits to its own chunk, and re-delivering an
  identical frame is dropped by the replay cache.

The receiver verifies `sha256(plaintext) == chunk_sha256` **after** GCM
decryption (constant-time compare), so the hash binds the exact bytes
written to disk. Both the metadata AEAD and the chunk AEAD draw a fresh
random 96-bit nonce; the shared-key message count stays many orders of
magnitude below the GCM birthday bound for any realistic peer lifetime
(see [`../crypto.md`](../crypto.md)).

## Flow

```mermaid
sequenceDiagram
    participant A as Sender (HFS A)
    participant B as Receiver (HFS B)
    Note over A,B: fed PeerConnection already up:<br/>fed-v1 (control) + fed-media-v1 (media)

    A->>A: send_media_chunk(payload, raw_chunk)
    alt peer CONFIRMED & v≥14 & channel open
        A->>A: encrypt metadata (+chunk_sha256) → envelope, sign
        A->>A: AES-GCM(raw_chunk) → payload_bytes
        A-->>B: fed-media-v1: [frame_type][header][payload]
        B->>B: validate_inbound_rtc(header)  (§24.11)
        B->>B: check media_aead_suite + decrypt payload
        B->>B: verify sha256(plaintext) == chunk_sha256
        B->>B: dispatch event(media_bytes=raw) → assemble chunk
    else peer CONFIRMED & v≥81 & has an inbox URL (channel down)
        A-->>B: POST remote_inbox_url (direct or via HA's inbox relay):<br/>["\0SHM"][0x01][frame_type][header][payload]
        B->>B: is_media_body → decode_body (suite byte)
        B->>B: media HTTPS pipeline(header)  (§24.11 + event-type gate)
        B->>B: frame suite == byte, media_aead_suite, decrypt, sha256
        B->>B: dispatch event(media_bytes=raw) → assemble chunk
    else sub-v81 / non-CONFIRMED / mesh / POST failed
        A-->>B: fed-v1 / HTTPS / SPACE_ROUTED:<br/>JSON *_MEDIA_BLOB { bytes_b64 }
        B->>B: §24.11 dispatch → base64-decode → assemble chunk
    end
```

Both paths converge on the same receiver assembly
(`_assemble_dm_chunk` / `_assemble_space_chunk`): the handlers prefer
`event.media_bytes` (binary path) and fall back to base64 `bytes_b64`
(JSON path), so chunking, part-file reassembly, and the
`dm.media_ready` WebSocket notify are identical regardless of transport.

## Receiver scope + write-once

Whatever the transport, the receiver writes a chunk only for what the
sending household was sent it for. Both blob types share
[`inbound_media_store.py`](../../socialhome/services/inbound_media_store.py):

- **Strict names.** The target name (`filename`, or the DM
  `message_id`) must be one safe path component — no separators, no
  leading dot, no NUL or whitespace. `chunk_index` / `chunk_count` must
  be in range.
- **Write-once.** Chunks assemble into a temp file that is moved into
  place with a hard link that fails on an existing name (check-then-
  replace on filesystems without hard links). A file already present —
  another space's picture, a DM attachment, the household's own upload,
  or an earlier copy of the same blob — is never replaced; a same-size
  re-delivery is a quiet no-op, anything else logs a WARNING.
- **One media directory, two namespaces.** Space files and DM
  attachments share `media_dir`. A received DM attachment is stored as
  `dm-<sha256("dm-media", from_instance, message_id)[:40]>.<ext>`
  (`dm_media_name`) — bound to the household that sent its chunks — and
  a `SPACE_MEDIA_BLOB` never writes a reserved name
  (`is_reserved_media_name`: the `dm-` / `gm-` prefixes, owned by DM
  attachments and GFS moment media, and the DM transients
  `*.preview.webp` / `*.part<N>` / `*.assembled`). So a space blob for a
  row not seen yet can never plant a DM's file, whichever arrives first,
  and only the DM sender's own household can fill its name. Before
  2026-11-06 the DM file was `<message_id>.<ext>` and a household that
  knew the id could plant it through a space blob for the DM to adopt.
- **Size caps.** A file must fit what the receiving path accepts, from
  the upload limits in `domain/media_constraints.py`: a space file at
  most `SPACE_MEDIA_MAX_BYTES` (`VIDEO_MAX_UPLOAD_BYTES`, 200 MiB — a
  space video is the biggest thing a space ships), a DM attachment per
  its declared type (`dm_media_max_bytes`, see
  [`dm-media.md`](./dm-media.md#chunking)). Every chunk checks the
  declared `file_size_bytes`, so the first one to land refuses an
  oversized file, and a chunk must fit its share of it (`(chunk_count −
  1) × len(chunk) < file_size_bytes`, true of every sender's equal split)
  — the parts on disk stay under twice the declared size. A refused
  chunk is dropped with a WARNING and nothing is written.
- **Sender-bound names (`SPACE_MEDIA_BLOB`).** A received space file
  never keeps the name its sender used. A file `F` that household `H`
  delivers is stored and referenced here as
  `sd-<sha256("space-direct", space_id, H, F)[:40]>.<ext>`
  (`space_direct_media_name`), where `H` is the household this one
  authenticated: the envelope's sender, a `SPACE_ROUTED` inner event's
  origin (`path[0]`, proven by `_origin_authenticated`), or the §25.6
  provider. Both sides use it:
  - a `SPACE_MEDIA_BLOB` from `H` for `filename` is assembled under `H`'s
    name for it;
  - a row `H` delivers has each of its files renamed the same way before
    it is stored (`SpaceMediaNamer`). That covers a post (media, pictures,
    file, link-preview image), a bazaar listing's photos, a gallery item,
    a calendar cover, a held moderation submission, and the §25.6 records
    of the same kinds.
  - **Space pages are the exception (v_82).** Every household keeps the
    host's version of a page byte for byte (its hash is the version's
    identity), so a page keeps the names the **host** chose. On a member
    household those names never address the shared store: a page's file
    `N` is kept page-scoped as `sp-<sha256("space-page", space, N)>`
    (`space_page_media_name`, a reserved prefix) and the page routes map
    each name to that copy on read. Only the space's host ships a page's
    files to a member (correlated by the page); anyone else's push is
    refused. On the host, a file a member adds takes that household's
    `sd-` name (the body rewritten to it), and the member ships the bytes
    to the host alone. See [`pages.md`](./pages.md#files-v_82).

  So a file name is never first come, first served. A member household
  that learned `F` from someone else's post and pushes bytes for it,
  correlated with that post or with a decoy row of its own that names
  `F`, only ever fills its own name. No row from another household points
  there. Before 2026-11-07 the first complete copy of a name was the one
  every row naming it showed, here and in what this household re-sealed
  for its link-joined readers through the GFS media cache.

  The name does not depend on the receiver, so every household that got
  `F` from `H` calls it the same. A row this household already holds
  keeps the file it has when the incoming name is that same file: the
  identical name (a relay of a file from the same origin), the sender's
  name mapped (the same household again), or this household's own upload
  as another household calls it (`space_direct_media_name(space, us, F)`).
  A collaborator's edit of an event that kept its cover therefore keeps
  it. A new cover in an update takes the updating household's name, since
  that household ships the bytes (`_ship_cover`). A moderation release
  names the item's files as the host holds them: the receiver aligns
  those names with its own copy of the item before comparing
  (`SpaceAuthorship._aligned_media`). The release then takes the host's
  names, and the host ships the bytes.

  Every household that relays a row ships the bytes under the name its
  own row holds. The paths that do this are: the author's live push, the
  §25.6 catch-up (`_enqueue_catchup_media`), the §4.4 resume / §319.6
  resync replay (`SpaceSyncResumeProvider`), the moderation submission
  (`_send_media`), and a released post or cover from the host. The wire
  is unchanged, so there is no protocol version.

  The resume / resync replay enqueues the replayed rows' files for the
  one household that asked — the rows name the files' hashes like their
  live events ([sync.md](./sync.md), "A replayed row is its live event"),
  so the bytes land under the rows' content names — with these bounds:
  - ONE direct upload budget shared with `SPACE_MEDIA_WANTED` and pieces
    (`file_gate.DirectUploadBudget`: the holder's rate over 10 min, one
    requester at most half — see "Direct exchange: transport order and
    limits"); a file past the budget, or one that isn't here, is skipped;
  - a household that does not own the space (a v_92 helper, a
    seed-holding delegated admin too) replays only its own people's rows
    and ships only their files;
  - one replay per (household, space) per `RESUME_COOLDOWN_S` (30 min);
    a sooner request is dropped. The window sits in the replay itself
    (`replay_space_to` / `replay_calendar_to`), so `SPACE_SYNC_RESUME`
    and a §319.6 `INSTANCE_RESYNC_REQUEST` share it. It is taken before
    the replay awaits anything, so concurrent requests can't all pass.

  The cost is at most half the holder's rate to one household (1.76 GiB
  per 10 min at the default 6 MiB/s), one replay per 30 min, even when a
  member asks with an old `since` — sized so a newcomer's catch-up takes
  minutes, not hours (owner 2026-11-28). The rows themselves were already
  capped at `MAX_PER_RESOURCE`.

  A file whose sends ran out of attempts (`status='failed'` in
  `space_media_outbox`) is re-armed by the next enqueue of the same file
  for the same household, for example a catch-up or a replay. A row still
  queued or in flight is left to the scheduler. The re-arms are bounded
  by what enqueues them: a live post once, a §25.6 initial catch-up by
  the sync scheduler's session limits, and a replay by the window above.
- **The host fills a missing file.** Sometimes a known row shows a file
  under exactly the name `filename` and that file is not here, for
  example:
  - the author's push failed for good (the host holds the file as
    `sd(space, author, F)`, the same name the row shows, because names
    don't depend on the receiver);
  - a row stored before files were bound to their sender.

  The space's **owner household** (`owner_instance_id`, the roster
  authority every member's §25.6 catch-up comes from) may then store its
  bytes under that name (`_host_fills`). It writes once and never
  replaces a file.

  This is the rule for **unhashed** (legacy `sd-`) names. A **hashed**
  file of a row held here is filled more widely — by the row's author
  household or any trusted household — because its bytes are checked
  against the hash (v_86,
  [Who fills a hashed file](#who-fills-a-hashed-file-v_86)).

  No other household may fill an unhashed name, not even one with content
  authority. An admin or moderator household, or a delegated admin
  acting for an offline owner, that learned a member's name could
  otherwise plant its bytes while that member's push to us is still
  queued, and write-once would then refuse the real copy. A delegated
  admin's own catch-up still ships its rows and files under its own,
  matching names.
- **Moderation release to GFS followers.** The host holds a remote
  submitter's files under that household's names, while the author's
  signed inner names them as the author does. `approved_relay_for`
  compares the two through `same_file`: the identical name, or the
  author's name mapped for the inner's verified origin. The relay keeps
  the author's signed names and `media_refs`.
- **GFS relay path.** A post relayed through a GFS
  (`space_public_inbound`) keeps only the file references its signed
  descriptor renamed to a reader name (`sg-`, `_only_described_files`).
  That is the only way the author's bytes reach a household on this path.

  Any other name is dropped: an `sd-` file received from some household,
  or a plain name that may be one of this household's own uploads, from
  another space even. A link card stays, with its picture only when
  described. A heal takes the files from the copy that carries them.
- **Space scope (`SPACE_MEDIA_BLOB`).** The envelope must name one space
  (`resolve_space_id`: routing `space_id`, payload copy as fallback, a
  mismatch is a refusal) and a `correlation_id` (`post_id` on older
  senders). When that row is already known (a space post, the bazaar
  listing behind a bazaar post, a gallery item, or a space calendar
  event), two things are checked:
  - It must live in that space. If not, the blob is refused with a
    WARNING.
  - It must show the sender's name for `filename` (post `media_url` /
    `image_urls` / `file_meta.url` / link-preview image, listing
    `image_urls`, gallery `url` / `thumbnail_url`, event `cover_url`). If
    not, the blob is skipped at INFO. This is routine: another household
    delivered the row here, for example the host's catch-up of a post its
    author also pushed.

  Files of a submission held for moderation (a new event's cover, an
  edit's new cover or pictures) are correlated by the **moderation queue
  item id**, never the target row, whose current media an edit replaces.
  When the reviewer household holds that item, the item must be in that
  space and propose the file (`moderation_media_urls`). Files the target
  already has (its `current_snapshot`: an event's cover, a post's
  pictures) are not sent again.
- **Blob before its row.** The row's own event, the mesh, a held write
  or the §25.6 catch-up can deliver a blob before the post, listing or
  gallery item it belongs to. Such a blob is stored at once under the
  sender's name. When the same household's row lands, it points there.
  A row from another household points elsewhere, and the unreferenced
  file goes to the orphan sweep. There is no hold and no adoption step.
- **Per-sender assembly.** Part files live under
  `media_dir/.partial/<sha256(from_instance, transfer_id, chunk_count)>/`
  (DM: `transfer_id` = `dm:<message_id>`), so two households' chunks
  never mix into one file — nor two attempts of one transfer that were
  chunked differently (a retry is re-chunked for its tier: 240 KiB over
  an older channel, 512 KiB over HTTPS).
- **Any order.** Senders pipeline chunks, so the `final` chunk can land
  before the others. Every chunk handler calls `store_chunk`: the part is
  written to a temp name and renamed into place, one directory listing
  tells whether the set is complete, and whichever chunk completes it
  assembles — never "on `final`". Each assembly writes its own temp file
  inside the part directory, so two chunks completing at once never mix
  bytes, and only one publishes. The assembled file must be exactly the
  declared `file_size_bytes` (a multi-chunk blob without a positive one
  is dropped with a WARNING), else the parts are dropped and nothing is
  published. A chunk landing after the file exists drops any leftover
  parts. A set that never completes is removed by the media orphan
  sweep once its folder has been untouched for 3 days (far past the
  senders' retry horizon; every landing chunk refreshes it), at most 200
  folders per pass. Neither the sweep nor `drop_parts` follows a
  symlink: a symlinked `.partial` is skipped, an entry is aged by its own
  `lstat` and unlinked without touching its target, a part folder's
  contents are never descended into (a folder holding a sub-directory
  stays and is logged, not counted), and `store_chunk` refuses a
  `.partial` or part folder that is a symlink. DM rules (sender household, announced `media_blob_id`) are in
  [`dm-media.md`](./dm-media.md#chunking).

Residuals, by design:

- Bytes for a row come from the household that delivered that row
  here. The exceptions: the host filling a missing file (above), and — for
  a hashed file — the author's or a trusted household (v_86, below). A
  plain member's copy never fills another person's file.
- A household reaching a member's post first through the GFS relay
  shows only its described files. A file without a descriptor (over
  8 MiB) is not shown there; the row's reference to it is dropped.
- Rows stored before this change keep their names. A push for one of
  them still in flight lands under the new name and goes unreferenced.
- One file relayed through several households is stored once per
  delivering household. That costs bytes, not correctness.

`tests/protocol/test_media_blob_scope.py` pins these rules:
- the decoy post and the bazaar decoy;
- a cover race by another writer;
- a push before its row;
- the host's catch-up round trip;
- the host filling an author's failed push;
- the mesh.
`test_space_moderation_federated.py` covers a reviewed picture released
everywhere.

Residual: a household may start many transfers it never completes; each
is bounded (chunk count, size cap, twice-the-declared-size parts) and
swept after 3 days, but there is no per-sender quota on how many message
ids / transfers a household may open at once (each a part set, or a
never-adopted `dm-` file swept as an orphan) — candidate follow-up issue.

## File hashes and content-addressed names (v_85)

Every space item that shows files carries their SHA-256, inside its
encrypted payload (live events) and in each §25.6 record:

```json
"files": {"<author file name>": {"h": "<64 hex>"}},
"files_suite": "sha256"
```

* **Items:** posts (`media_url`, `image_urls`, `file_meta.url`, the
  link-card thumbnail), comments (`media_url` — a comment's picture now
  ships as a `SPACE_MEDIA_BLOB` too, to v_85 member households), calendar
  covers, gallery items (thumbnail + file), bazaar listings and moderation
  submissions (not a page's, nor a post's with an author-signed follower
  copy — see below). At most 16 entries.
* **No size on the wire:** a receiver could not check it against the bytes
  before they land, and the hash already refuses a truncated file; an
  entry's other keys are ignored.
* **Suite:** `FILE_HASH_SUITE_SHA256` / `SUPPORTED_FILE_HASH_SUITES` in
  `domain/file_hashes.py`. An unknown or missing suite, a map that is not a
  mapping, more than 16 entries or any bad entry rejects the map **whole**
  (`UnsupportedFileHashSuite`); the item then takes the legacy names.
* **Who vouches:** a live event — the author household's envelope
  signature (the authorship rule binds sender and author); a §25.6 record —
  only the host or a delegated admin (`_acts_as_host`), which attaches
  hashes computed from **its own copy**, content from before v_85 included
  (owner decision B). Another provider's map is ignored.
* **Names:** a hashed file is stored and referenced as
  `sc-` + `sha256("space-content" ‖ space ‖ h)[:40]` + the extension.
  **Invariant:** nothing is stored under an `sc-` name unless it is
  exactly the content name of the declared hash in that space AND the
  bytes hash to it — enforced in one place, `inbound_media_store`
  (`content_name_binds` in `store_chunk`; `link_once` and `write_once`
  never write an `sc-` name; the owner's fill of a missing name never
  takes one). A local upload never mints an `sc-` name (uuid hex). So
  nothing is first-come: a member's item that names another item's file
  name with its own bytes (a decoy row) resolves to ITS OWN content name,
  and the space id in the name keeps two spaces' copies apart. A raw `sc-`
  name is never taken from the wire: it is re-derived from the hash the
  item claims, or — unhashed — rebound to its sender (`sd-`) like any
  name; a comment's raw `sc-` reference is dropped.
* **Rows held here keep their names:** a file the stored row already shows
  (by its own name, or under the sender's `sd-` name) is not re-pointed by
  an edit or a stream that now carries hashes — no re-download at upgrade.
  When the item carries a hash map the hash decides, on every receiving
  path through one call (`SpaceMediaNamer.localize_held`): a live event (a
  collaborator's edit of our event that keeps our cover, a post edit), a
  host's moderation release of our own person's item — a create too: the
  queued item's files count as held (`SpaceAuthorship.released_files`:
  only an item one of our users submitted, and only when the event passes
  every release check for it — content authority, approver, item status,
  feature and content, the same `_release_refusal` as
  `may_author_approved` — and only for the row that is the item's target;
  a plain member's claim of a release gets nothing)
  — the moderation queue, and a §25.6 record (a host's stream, a
  row verified against a signed sync page). A page proposal carries no hash
  map, so it keeps the page rule. A held file whose bytes, hashed
  here (`MediaFileHasher`, cached by name, size, mtime, inode and ctime),
  are the committed hash under the same extension keeps its name even when
  the sender calls it by its content name (`SpaceMediaNamer.held_files`) —
  the author's own upload stays under its upload name, so the author neither
  fetches its own file from the host nor loses it from `confined_to_space`
  (it still serves it under the content name on a `SPACE_MEDIA_WANTED`,
  below), and a release of its own submission still matches the item held
  here. Such a file takes no GFS name either. A held file with other bytes
  takes the content name (R2). Only a name this household minted (its own
  upload) is kept this way: never an `sd-` name (bytes a household
  delivered, which that household alone could refill), an `sc-` or a
  reserved name. Held names always come from this household's own stored
  row (or queued item), never from the wire.
* **`SPACE_MEDIA_BLOB`** carries `h` + `h_suite` (the sender reads it from
  the household hasher's cache). The receiver stores it under the content
  name when the correlated row (a post, listing, gallery item, calendar
  event, comment or held submission) shows that name; under the sender's
  `sd-` name when a legacy row shows that one; and when the row is not
  here yet, under the content name **and**, as a hard link to the same
  verified bytes, the sender's `sd-` name (the row may arrive unhashed — a
  page, a non-host provider, a follower-copy post) — also when the content
  file is already here. The unreferenced name goes with the orphan sweep.
  Every case checks the bytes against `h`.
* **Cleanup:** an `sc-` file may back several items of its space. Per-row
  delete paths remove a file only once no row references it
  (`unlink_unreferenced`), and the orphan sweep drops an unreferenced one
  after its 24 h grace — both read `media_reference_repo`, whose space
  rows (the sweep's reference set, `may_reference`, `live_in_space`,
  `confined_to_space`, a space item's files) are generated from the same
  registry (`space_media_columns()`), so every column an `sc-` name lives
  in — a post's attachment (`file_meta_json` `$.url`) included — counts.
* **Pages carry no map.** A page body keeps its host's names byte for byte
  (v_82) and a member's `sp-` name is derived at read time; only the host
  fills a page's files. A content name would need the hash at read time,
  so pages keep `sp-`; their blobs still carry `h`, checked on assembly.
* **Moderated posts with an author-signed follower copy** are submitted
  without a map: the host matches that copy's file names against the files
  it holds by their sender-bound names (`approved_relay_for`). The host's
  release carries the hashes of its own copies either way.
* **GFS media cache (v_80 / v_83):** a described file the item's valid
  hash map covers (the same map the direct names take: a live event's, or a
  §25.6 record's only from the host) is **content-named too** — one name on
  every path, so a host's or helper's hashed push lands under the very name
  the row shows. Its `space_media_refs` row keeps `local_name` = the `sc-`
  name (item and origin unchanged: the blob's AAD still names them), and a
  fetch (or v_83 on-demand answer) of it hashes the decrypted bytes and
  refuses them (WARNING, nothing written) unless they are that content
  name's hash (`write_once` writes an `sc-` name only with the hash that
  binds it). Two households describing the same hashed file land on the
  same name; the first row stays. A post relayed through a GFS (the
  host's or a seed holder's public relay, a member's anonymous publish)
  carries the map too, under the author's own separate signature
  (`files_sig`, see [crypto.md](../crypto.md)), so a member that gets the
  GFS copy before the host's direct one names each file exactly as that one
  would — the first copy can no longer leave a member with a reader name it
  could never ask the host or a helper for (`SPACE_MEDIA_WANTED` asks only
  for `sc-` / `sd-` names). An **unhashed** described file (an older
  author, a map whose signature fails) keeps its reader-derived `sg-` name
  — the sealed blob binds the item and its origin (AAD), the descriptor is
  author-signed. A holder asked to re-upload a file it stores
  content-addressed tries the item's `sc-` files; the sealed address picks
  the right one.
* **Sync line 85:** a household crossing it gets one full stream of rows,
  but no catch-up media (it holds the files; `shape_crossed`). Only a
  newcomer or a reset gets the space's files again.
* **Older households (below v_85)** are sent no map (a moderation release
  check refuses keys it does not classify) and keep the sender-bound names.

### Who fills a hashed file (v_86)

A household that holds a row whose hash map lists `h` takes the missing
file `sc(S, h)` from more households than the one that delivered the row —
the bytes are checked against `h`, so a helper can deliver a picture but
never change it (owner decision A, 2026-11-08). A `SPACE_MEDIA_BLOB` with
`h` for a row held here lands **only when all of these hold**
(`FederationInboundService._fills_content`):

1. **The row is held here and live** — a post, comment, gallery item,
   calendar event, bazaar listing or held submission of space `S`
   (`_space_media_in_scope`); not a deleted post or comment, not a
   rejected or expired submission.
2. **The row shows `sc(S, h)`** — its map listed `h` when it arrived
   (an `h` the row does not list is refused).
3. **The target is `sc(S, h)`** of the envelope's space — derived from
   `h`, never from the wire name; a blob naming another space for a row
   of `S` is a row of another space and refused.
4. **The sender is the row's author household or a trusted one:**
   `SpaceAuthorship.acts_for(row author)` (any seat, the author's own
   row), or `has_content_authority` — the host, a delegated admin, a live
   `admin` or `moderator` seat as this household's roster mirror records
   it. A plain member household that is not the author, a household with
   no seat, and a banned author's household are refused.
5. **The bytes hash to `h`** (`store_chunk`, `content_name_binds`).
6. **The file is absent** — write-once: an existing file is never
   replaced.

Unchanged:

- **Unhashed files** (`sd-` / `sg-` / `sp-`) keep the owner-only fill
  (#1311, above). A moderator's push for a legacy row is refused.
- **Rows** of other people still come only from the host or a delegated
  admin (`receiver_base._acts_as_host`, `may_author`); a helper sends files
  only.
- **A row not held here:** a blob that overtakes its row still lands
  (verified, under the content name and the sender's `sd-` name); the
  receiver cannot tell an author's early push from anything else before
  the row arrives, and the orphan sweep removes an unreferenced copy after
  24 h. **But** the content name depends only on `(S, h)`, so when a live
  row held here already shows `sc(S, h)` (`media_reference_repo
  .is_referenced`), a blob naming a row id we do not hold is a fill by
  another id: only a trusted household's lands under the content name; any
  other sender's bytes keep only their sender-bound `sd-` name
  (`_fill_by_another_id`). The author fills under its row's own id.
  Residual: a soft-deleted post still lists its pictures but no longer
  counts as a reference, so such a blob may land under the deleted post's
  name — nothing shows it, the sweep removes it. Bounded by the existing
  per-sender inbound limits.
- **Members are equal on every path:** the rule reads only the roster
  mirror (`space_remote_members`), so a paired, mesh-reached or
  relay-seated admin / moderator household is trusted the same way, and a
  receiver applies it the same way whichever transport delivered the blob.
  (The GFS relay does not carry these blobs yet: its envelope cap is below
  a media chunk — relay-sync PR 3.)

**Sending side.** Since v_92 a helper fills another person's file only
when one household asks it for that file on view with
`SPACE_MEDIA_WANTED` ([below](#older-files-on-view--space_media_wanted-v_92))
— and a member asks a helper only while the host is silent or
unreachable. The file gate (`federation/sync/space/file_gate.py`) decides
which files of a row a household ships on a §25.6 catch-up and on a
`SPACE_MEDIA_WANTED`; a replay (`SPACE_SYNC_RESUME` or a §319.6 `space:`
resync, `resume.replay_space_to`) ships the files of the rows it replays:

| Provider | Full §25.6 catch-up (v_92: items of the last 30 days, ≤ 200 files, every transport) | Replay (resume / resync, v_92: ≤ 30 days back) | `SPACE_MEDIA_WANTED` |
|---|---|---|---|
| Host: the owner, or a delegated admin serving as host (`serves_as_host`) | every file of those rows | the owner: every file of the replayed rows (a delegated admin replays like an admin household, next row) | every asked-for file |
| Admin / moderator household | its own people's files only | its own people's rows and their files only (the fallback while the host is silent, [sync.md](./sync.md#host-offline-trusted-helpers-v_92)) | other people's files too — the bytes proven to hash to the asked-for content name |
| Any other household | its own people's files only | its own people's rows and their files | its own people's files only |

"Host" here is the roster authority, `host_equivalence.serves_as_host`
(the owner, or delegation on + one of our people in a live `admin` seat +
the seed of the key the space pins) — the sending side of every receiver's
`acts_as_host`. A held space seed alone is no host: a demoted admin keeps
its old seed until the owner's rotation, a rotation leaves it a retired
key's. Such a household streams and ships like any non-host: its own
people's rows and files, and other people's hashed files on a
`SPACE_MEDIA_WANTED` only while it still holds a live `admin` / `moderator`
seat (a v_97 piece is served by blob address to any seated household, as
before — the reader checks its hash). A page's files stay the owner's to
ship on a catch-up (`_hosts_space`, v_82).

Replays, `SPACE_MEDIA_WANTED` and pieces share ONE budget: the direct upload budget (owner 2026-11-28: the holder's `direct_upload_bytes_per_s`, default 6 MiB/s, over 10 min; one requester ≤ half — 1.76 GiB / 10 min — and ≤ 3 000 files)
(`DirectUploadBudget`).

Why not on the full catch-up or a helper's replay: a full stream is the
host's job and the host already ships every file. A newcomer that pairs
with k helper households would otherwise receive each picture up to k + 1
times — the copies are dropped write-once, but the bandwidth is spent. A
`SPACE_MEDIA_WANTED` is targeted: one household asked one provider for a
file it is looking at.

Rows are unchanged (`_OwnPeopleOnly`): a helper never streams other
people's rows. A requester below v_86 gets no helper fills (a v_85
receiver would take them, an older one would store them under a name no
row shows). Since v_92 relay-seated requesters get the same bounded
catch-up pushes as everyone; the outbox drops one at send time while their
GFS media cache holds the file.

**Cost (recipients × files × bytes per trigger):** a replay is asked by
one household of one provider (`SPACE_SYNC_RESUME` after a long offline,
or an admin's targeted `INSTANCE_RESYNC_REQUEST`; the upgrade resync asks
for capabilities only), so one trigger costs **1 recipient × ≤ 3 000
files × ≤ half the helper's 10-minute rate** (1.76 GiB at the default
6 MiB/s) per helper. A provider serves one replay per (household, space)
per 30 min (`RESUME_COOLDOWN_S`). Worst realistic case — a household that
asks all 5 moderator households of a space at once: each ships at most
its own people's missing files, bounded by its own uplink setting;
duplicates are dropped write-once at the receiver, the bytes still cross
once per asked helper.
Full streams add nothing for helpers: a plain member household now ships
*less* than before (only its own people's files). For one missing file
a member asks with `SPACE_MEDIA_WANTED` (host first, a helper as
fallback) instead of a replay.

## Older files on view — `SPACE_MEDIA_WANTED` (v_92)

**Who asks this way (P10, owner 2026-11-27: by path, never by role).** A
household with a paired row to the host, or a version it claimed over the
mesh, asks with `SPACE_MEDIA_WANTED` (host first, a helper as fallback),
member or follower alike. A household that reaches the space only through a
GFS — a relay seat and/or a channel seat, no paired row, no mesh claim —
fetches a missed file through its GFS's v_83 on-demand path instead, member
or follower alike (`FederationService.reaches_host_directly`). So v_92
media healing now covers paired / mesh households only; GFS spaces deliver
through their GFS.

**Why.** A member household can hold a live space item whose file never
reached it: a push the GFS relay accepted and dropped, a catch-up that
left the file out for its budget, a picture past the GFS media cache's few
days. Before v_92 only the host's 30-minute §25.6 catch-up healed it — and
nothing while the host was offline. Since v_92 every hashed file is stored
under its content name `sc(S, h)` on every path (GFS-described ones too),
so any household that holds the file can deliver it, checked against `h`.

**Wire.** `SPACE_MEDIA_WANTED` `{space_id, files: [{item, name}, …]}` —
`space_id` is the routing field; the list is inside the encrypted
payload. 1–50 entries (`MAX_WANTED_FILES`); `item` is the id of the live
item that shows the file (a post, comment, calendar event, space-album
item or bazaar listing — the listing by its wrapper post's id), `name` is
the `sc-` content name the requester stores the file under (the requester
keeps no raw `h`; every v_85 household names the file the same way). The
answer is ordinary `SPACE_MEDIA_BLOB` pushes (with `h`), so the receiver's
v_86 fill rule above decides — from the host, a content authority or the
row's author household only, bytes checked against the row's `h`.

**A piece (v_97, `MIN_FOR_DIRECT_PIECES`).** Over a direct link only, a
request may name ONE piece of a file over 8 MiB instead of files:
`{space_id, piece: {blob, scope, scope_id, hint}}` — `blob` the piece's
address, `hint` the sealed locator a GFS on-demand ask carries (it names
`filename#i/N`). The holder finds it by the on-demand rules and answers
with `SPACE_MEDIA_BLOB` chunks `{space_id, piece: {blob, proof},
chunk_index, chunk_count, final, file_size_bytes}` carrying the sealed
piece (no `filename`: the file handler ignores them), only over the link's
`fed-media-v1` channel — see [Files in pieces](#files-in-pieces-sm1p). A
holder that will not send it now (busy, the requester's budget spent, not
held) answers `SPACE_MEDIA_BLOB {space_id, piece: {blob, declined: true}}`
— no bytes — and the reader asks the next holder at once.

**Requester** (`services/space_media_wanted.py`, `SpaceMediaWanted`).

- A view (`GET /api/media/{name}`) that misses an `sc-` file — after the
  GFS media cache (every reader reached through a GFS reads it; only the
  v_83 on-demand ask behind it is a follower's, see Fallback) — schedules
  a lookup in the background; the view answers 404 at once.
- Only live items of a space in which **this household holds a member
  seat** (a writer role). A follower household keeps the v_83 GFS
  on-demand path.
- Views add their names to ONE pending set (deduplicated, ≤ 500,
  `MAX_PENDING_NAMES`) drained by ONE task: after 2 s (`COALESCE_S`,
  fixed) it looks the names up, groups them per space and sends one
  request per 50 names of a space, so a gallery grid with more than 50
  missing pictures asks for all of them.
- **Provider:** the space's host — the households acting as host here,
  owner first, then the delegated admin that invited us
  (`host_equivalence.acting_hosts`, the same households the scheduler
  BEGINs and waits on); the first at v_92 that takes it ends it. A trusted household (a live `admin` /
  `moderator` seat in the roster mirror; the owner is the host), sorted by
  instance id and started at this household's stable offset, never
  ourselves — the one picker the helper resume uses too
  (`federation/sync/space/trusted_helpers.py`) — gets the request ONLY
  when no host at v_92 could be reached or the host is **silent**
  (`HostContact.is_silent`: it left the scheduler's last round unanswered
  for 120 s and has not been heard since — a sync answer or any verified
  event of the space from it ends that at once). One batch never goes to
  both: while the host is silent it goes to a helper INSTEAD of the host (a
  send to an offline host's GFS mailbox "succeeds" with nobody to answer),
  and to the host only when no helper took it. Never after a wait while the
  host answers, so the request reaches a helper only while the host is
  away (like any catch-up, whoever serves it learns which items were asked
  for — inside the space's members, never the GFS). At most 2 helpers are tried (`MAX_HELPERS`); the first
  that takes the request ends it. Only providers at v_92
  (`space_member_supports`: a paired row's version, else the mesh claim); a
  host below v_92 that answers is left to its catch-up.
- **The host itself misses a file** (a member's push to it was lost — e.g.
  a media chunk sent into a mesh route that went stale when the host
  restarted): it asks the household of the item's author first (the roster
  mirror's seat for the row's owner; that household holds the file as its
  own people's and the file gate ships it), then a helper.
- **A sender-bound (legacy, unhashed) name** (`sd-` = H(space, the
  household that delivered the row, its file name)) is asked only of the
  household of the item's author — the one it is bound to, by host and
  member alike; no host or helper can match it. That household matches
  `space_direct_media_name(space, its own id, file)` of its own files and
  sends the bytes under the file's own name, so the requester binds them
  to it again and they land under the name the row shows. It ships only
  its own people's rows' files that way (`CatchUpFileGate.own_only`):
  never another person's row it merely relayed. **Limit:** a row taken
  from a §25.6 stream without a hash map (a non-host provider's record)
  names its files `sd(space, that provider, file)` (`receiver
  ._localize_record`): asking the author does not match those — they heal
  only when that provider streams or pushes them again.
- Sent with `send_with_mesh_fallback` — paired, mesh `SPACE_ROUTED`, a
  mailbox seat or the host hop, whichever reaches the provider (the type is
  in `SPACE_SESSION_ALLOWED_EVENT_TYPES`).
- One name is asked again only after 10 min (`NAME_COOLDOWN_S`; the map
  is bounded like the pending set). A name that was never queued (past the
  pending bound, no live row yet, a follower seat, a failed lookup) is not
  held on that cooldown: the next view asks again.

**Provider** (`SpaceMediaWantedProvider`, registered for the event).

1. The requester must hold a **writer (member) seat** in the space in this
   household's roster mirror — the predicate the §25.6 provider uses for
   member-only data (`SpaceWriterHouseholds.may_receive`) — else the whole
   request is dropped (a follower-only household asks its GFS, v_83); so is a request with no list or more than 50
   entries. A malformed entry (no item, an item id over 200 chars, a name
   that is not a safe `sc-` name) is skipped alone.
2. The item must be a **live item of that space** showing a file whose
   content name is `name` (`media_reference_repo.live_item_files`, the
   space checked in SQL): a stored `sc-` name matches directly; an
   unhashed local file (the host's own upload under its original name)
   matches when `sc(S, sha256(file), basename) == name` (hashed off-loop
   and cached by `MediaFileHasher`). No match, a deleted item or a file not
   here: skipped.
3. The **file gate** (`CatchUpFileGates.for_space(space, fills=True)`)
   with the item's owner: the host ships every file, an admin / moderator
   household other people's files too, any household its own people's
   files. A file step 2 matched is proven hashed whatever name it is
   stored under here (a member that got the item first as the public
   GFS copy, which carries no hash map, keeps it under its `sg-` name);
   it is sent under the asked-for `sc-` name, read from the local file —
   a receiver refuses a reserved `sg-` filename.
4. ONE **budget**, shared with the resume's files and pieces
   (`DirectUploadBudget`, wired once): the direct upload budget (owner 2026-11-28: the holder's `direct_upload_bytes_per_s`, default 6 MiB/s, over 10 min; one requester ≤ half — 1.76 GiB / 10 min — and ≤ 3 000 files) (a request arriving with the
   window spent queues nothing, before any query or hash). Over it:
   skipped (logged at INFO with counts), and a v_97 requester is told which
   names (`declined_files`, at most one answer per 5 s) so it asks the next
   holder at once.
5. Queued with `enqueue_for_blob(..., push=True)`: the media outbox never
   drops such a row for "reads from its GFS" — the requester already
   missed it. The mark is in memory and LRU-bounded (`MAX_PUSHED_MARKS`,
   4096 rows): a mark lost to a restart or to eviction only means the push
   may be skipped while the reader's GFS cache holds the file — the member
   asks again on its next view after the cooldown.

```mermaid
sequenceDiagram
    participant V as Viewer (member household)
    participant H as Host
    participant A as Helper (admin / moderator household)
    V->>V: GET /api/media/sc-… misses (404), lookup live items
    Note over V: collect names of the space for 2 s (≤ 50)
    V->>H: SPACE_MEDIA_WANTED {space_id, files: [{item, name}]}
    H->>H: member? live item shows name? file gate + budget
    H-->>V: SPACE_MEDIA_BLOB (h, push=True) for each file it holds
    Note over V: H silent (no answer to the last round) or unreachable: A instead of H
    V->>A: SPACE_MEDIA_WANTED {space_id, files: [the same names]}
    A-->>V: SPACE_MEDIA_BLOB (proven-hashed files, shared budget)
```

**The author's household (v_98).** With the host away and no helper
taking the request, a member asks the household of each item's author
(seated in the space, at v_92) — it holds its own people's files — the
same order as a direct fetch in a GFS space (owner 2026-11-28, A7: members
may learn who opened their file; nobody outside the space does). One we
hold no row for is dialled first (at most 20 s) and gets a reply key, so
its answer may take a direct link
([Direct links without a seat](#direct-links-without-a-seat-v_98)).

**Fallback.** A provider below v_92 is skipped; a host below v_92 that
answers, or no helper and no author household left, means the file waits
for the §25.6 catch-up. A requester below v_92 never asks. A member of a space whose
**host** is below v_92 keeps the v_83 GFS on-demand ask during the rollout
(`SpaceMediaGfsFetcher`, `space_member_supports(host, v_92)`); a member
with a v_92 host uses it only for a file it holds under a name that is
not an `sc-` content name — an `sg-` name taken from the public GFS copy
(no hash map) or before v_92. `SPACE_MEDIA_WANTED` carries content names
only, so that ask is how such a file heals past the GFS cache.

**Known limit (PR 5).** A member's `sg-` file heals only through its own
GFS ask (above) — while no GFS holder answers, it waits for the host's
§25.6 catch-up.

**Without a view (rows applied without their files).** A push counts as
done for its sender once the first hop took it. A relay that later drops
it — the target stayed away past the mesh's pending window (270 s) — tells
nobody, so the receiving side closes the gap with the same request:

- Every verified inbound event of a space (a live row, a sync / resume
  chunk, a helper's catch-up; not `SPACE_MEDIA_BLOB` / `SPACE_MEDIA_WANTED`
  themselves) marks the space after its handlers ran
  (`FederationService._dispatch_event` → `SpaceMediaWanted.applied`, O(1)).
- ONE check per marked space runs `APPLY_GRACE_S` (5 min) after the first
  mark — a row's file normally follows it; by then the push arrived or is
  lost. It reads the newest live items of the last 30 days
  (`recent_item_files`: **the newest 50 rows of each kind** — post, comment,
  calendar cover, album item, listing; a missing file of an older row heals
  on view) and asks for the `sc-` / `sd-` names that are not in the media
  dir: ≤ 50 files per check, never a file the household reads from a GFS
  media cache (it holds a `space_media_refs` row), never for a follower
  seat. A row created less than the grace ago is left out — its push may
  still be on its way — and the space is checked again a grace later; so
  is a space with more than 50 missing files.
- A name is settled (not asked again without a view) once a provider
  **accepted** its request. A request nobody took is made again by the
  space's next check, `MAX_CHECK_ATTEMPTS` (3) times in all; after that
  the file waits for a view.
- Routing and the provider's checks and budget are the view's: the host
  sends **one request per author household**, each naming only the files
  of that household's people's items (an author household may ship no
  others; an `sd-` name always goes there) and what no author took to a
  helper; a member asks its host, a helper only while the host is silent.

So a host that was down for ten minutes while a mesh-only member posted a
picture holds the picture a few minutes after the row reaches it, before
anyone opens the post. **Cost:** nothing on the wire while every file is
here (one bounded local read per active space per 5 min); per lost file one
request entry (< 1 KiB per ≤ 50 files) to one provider and the file's bytes
once, inside the provider's direct upload budget. Worst case, a host
back after a day with 200 missing pictures of 5 authors: 50 files per
check, so 4 checks and ≤ 20 requests (one per author household per check),
each within that household's uplink setting; nothing fans out.

**Cost (recipients × files × bytes per trigger).** One old file on view:
1 request (< 1 KiB) to the host and the file's bytes once (+ at most
`MAX_HELPERS` = 2 more requests while the host is silent or unreachable).
A batch of 50 files: 1 request, the files' bytes once. Per requester ≤
half the provider's rate (1.76 GiB per 10 min at the default), the same
provider's resume files and pieces included — a host that answers is the
only provider, so one household scrolling a whole space's old pictures
pulls at most that, and only bytes it is missing. Nothing fans out: the
request goes to one provider at a time and the answer to the one
requester; a global space with 10 000 followers adds nothing (followers
never send it).

It replaced the v_87 relay media refill (a `refill` field narrowing
`SPACE_SYNC_RESUME` to one resource, sent only to the host), which was
dropped before any release (v_87 first shipped in 2026.11.19 without it):
no build sends it, and a stray `refill` field is ignored — the request is
an ordinary resume (`tests/federation/sync/space/test_resume.py`).

## Space media via the GFS cache (v_80)

**Who.** Two kinds of household read a space only through a GFS and so
never get the chunks above:

- a **member seated from an invite link** (`InstanceSource.SPACE_SESSION`,
  reached only through the GFS envelope relay, whose sealed cap of
  ~191 KiB refuses media chunks) at `proto_version ≥ 80`
  (`FederationCapability.MIN_FOR_SPACE_MEDIA_REFS`);
- a **follower of a global space**, which reads the relayed post inner —
  gated on the GFS's signed `space_media` capability
  ([`discovery.md`](./discovery.md#space-media-cache-on-a-gfs-capability-space_media)),
  not on a household version.

Paired and mesh members of a **mesh space** keep the `SPACE_MEDIA_BLOB`
push above, unchanged. In a **GFS space** (v_97, below) every household
takes the files from the cache.

**Descriptor.** The item carries, INSIDE its encrypted payload:

```json
"media_refs": {"<local filename>": {"blob_id": "<sm1 address>", "suite": "aesgcm-256-pad-det", "epoch": 3, "size": 1048604, "scope": "channel", "addr_suite": "sm1"}}
```

one entry per file of the item. Which files an item has is ONE rule,
the space media-field registry `SPACE_MEDIA_ITEMS`
(`domain/space_media_fields`, read through `record_media_urls` /
`post_media_urls` in `domain/space_media_ref`): a post's
media, pictures, attached file and link-card thumbnail; an event's cover; a
gallery item's thumbnail and full file; a page's cover and body pictures —
the sender describes exactly these
and every receiver (live, follower, §25.6) allows exactly the files ITS
stored copy of the item shows. A receiver drops an entry for a file it
doesn't show and keeps the rest; a descriptor of more than 16 entries is
refused whole. A reserved name (`gm-` moment media, `dm-` chat files —
`is_reserved_media_name`) is never described, never kept and never fetched,
and a received space item drops such references altogether. `size` is the
sealed blob's byte count.
`blob_id` is the GFS's **scope-bound address** —
`sha256("sm1|" + scope + "|" + scope_id + "|" + blob)`
(`domain/gfs_space_media.space_media_address`, `addr_suite: "sm1"`) — and
`scope` says which kind — `channel` only since v_96 (the `space` scope is
gone, owner decision Q5; a descriptor naming it is dropped like an unknown
scope); the descriptor never names the scope id: a reader re-derives the
address with the channel id it knows itself. An unknown scope or address
suite is refused (WARNING), never defaulted. No GFS URL: every reader fetches from the
GFS it reaches the space through.
It rides:

| Item | Where |
|---|---|
| Space post | `SPACE_POST_CREATED` (per link-joined v_80 member), the `public_relay` inner (followers, through a seed holder's relay) and the v_49 member-publish inner — the last two **under the author's own signature** (`media_refs_sig`, suite `media_refs_sig_suite: "ed25519"`, domain `space-post-media-refs:v1:`, bound to the post, space and author; `services/space_public_author.py`), next to the post's v_85 file hashes under their own author signature (`files_sig`, domain `space-post-files:v1:`). It is a separate signature, like the link card's, so a follower on an older build still verifies the post and shows it without GFS pictures. The signature also binds `item_type` and `edited_at`, so an older descriptor can't ride a newer edit. A follower takes the descriptor ONLY when that signature verifies: an unsigned one, or one a re-publisher swapped, is dropped. A copy stripped of its descriptor that wins the race heals add-only: a later copy or edit of the same author's post carrying a signed descriptor renames the stored post's files, but only while the post has no rows. Anyone holding the content key (a member with the writer group key) can re-wrap the author's inner, and the AAD's household proves nothing to a key holder. The post stands without those pictures; an unknown suite is refused. A post edit that can overtake its create carries the signed descriptor too |
| Calendar event | `SPACE_CALENDAR_EVENT_CREATED` / `_UPDATED`, only when the cover is new or changed |
| Gallery item | `SPACE_GALLERY_ITEM_CREATED` (thumbnail + full file) |
| Space page (v_82) | the host's `SPACE_PAGE_CREATED` / `_UPDATED`, to a link-joined **v_82** member: one descriptor for the whole version and its open sides (≤ `MAX_PAGE_DESCRIPTOR_ENTRIES`, 16 × 4). Kept page-scoped (`space_page_media_name`, never the name the page shows, the page itself unchanged), fetched only while that page or an open side shows the file (`localize_as_shown`) |
| §25.6 records | `posts` / `calendar` / `gallery` records streamed to a link-joined v_80 requester ([`sync.md`](./sync.md), sync line 80); `pages` records from the host to a link-joined v_82 one (sync line 82) |

Post edits carry no media, so no descriptor. Toward members the descriptor
is added per peer (the `per_peer` hook of `broadcast_to_space_members`),
only for link-joined v_80 members — never on the shared payload a paired
member gets.

**Sealing** ([`crypto.md`](../crypto.md#space-media-in-a-gfs-cache-aesgcm-256-pad-det)):
HKDF of the epoch's space content key, a **deterministic** nonce (the same
file sealed again is the byte-identical blob, so a re-upload matches the
descriptors readers hold), padded to the moment-media size buckets, at most
8 MiB of file. Larger files are skipped.

**Only the space's own files.** A member can name any local file in an
item (a private album's photo, another space's picture, a household post's
file). The sender describes — and, re-checked, uploads — a file only when
it is no reserved name and every row that references it is content of this
space (`MediaReferenceRepo.confined_to_space`: gallery items by their
album's space, every other source by its own space; household rows, DMs,
moments and household / private albums never count). So nothing outside
the space is ever sealed under its key, live or in a catch-up.

**Upload** (`SpaceMediaGfsUploader`). When an item with local media is
created in a space that has link-joined v_80 members or (for posts)
followers, the author's household plans the GFSs those readers use — each
link-joined member's `relay_via` connection, plus every GFS the space's
opaque channel lives on — keeps the ones whose signed block proved
`space_media` with the `channel` scope (and whose `max_blob_bytes` the blob
fits), seals each file once, computes its scope-bound address and `PUT`s it
once per GFS to the one scope-free path `PUT /gfs/media/{blob_id}` — the
scope rides only inside the signed claim header (`scope`, `scope_id`,
`addr_suite`), never in a URL. Since v_96 the claim always names the
space's **channel** (v_51 private with `private_gfs` on, v_96 global), so
the GFS learns the random channel id, never the space: signed by the
**channel key** (a seed holder whose seed derives the stored channel key),
else the member's **channel writer key** from its grant, always with the
grant's shifted channel epoch. A space without a channel plans nothing: its
link-joined readers get the files by the push (`SPACE_MEDIA_BLOB`). A
channel takes media once ONE member household holds a seat on it (the owner
never subscribes). The request never names `from_instance` (the identified
writer-cert and channel-cert kinds are gone since v_90, the `space` scope's
authority and writer-group-key kinds since v_96).
`200 already_stored` is success (coalescing; it does not refresh the
blob's expiry) and is remembered per (GFS, blob) until min(7 days, that
GFS's signed `ttl_s`) — after that the GFS may have dropped it, so a repeat
sends it again; a space this household holds no authorization for is warned
about once and nothing is sent; a refusal (403 / 413 / 422) is a WARNING and dropped; a
transport error, 408 (too slow), 429 (per-scope rate or per-prefix byte
budget), 503 (busy, or the cache switched off) or another 5xx is retried at
most 4 times (backoff 30 s, doubling). Because the address binds the scope,
uploading before the item goes out is not needed for safety; uploads are
still queued at once. Since v_97 the queue is the **durable item queue**
(`space_item_outbox`, rows of kind `space_media_upload`; see
[space-items.md](./space-items.md#the-durable-item-queue-gfs-spaces)): one
row per blob (or piece) per GFS, a small locator — never the bytes, which
are sealed again when the row goes (deterministic) — retried with the
queue's backoff until the GFS takes it, a restart losing nothing; a GFS that
refuses it for good, or a file too large for every GFS of the space, is
shown to its author ("Couldn't send"). A file deleted or changed meanwhile
is not sent.

**Reader** (`SpaceMediaGfsFetcher`). **The file's name is the
reader's.** Any member can name any file name it has seen, and every member
holds the space key, so a bare file name proves nothing. Before the item is
saved, each file it shows and describes is renamed to this household's own
name for it, `gfs_space_media_name(space, delivering household, item, filename)`
(`sg-` + a hash), and the item's reference is rewritten to it — the
delivering household being the one the receiver authenticated (the
envelope's sender; for followers, the author household the signed inner
proves; for §25.6, the provider), never a descriptor field. A member naming
another item's file in its own item therefore only ever gets its own copy,
in either order; it can never take over the picture another item shows.
The exception is a file the item's valid v_85 hash map covers: it takes its
content name (`sc-`, see [File hashes](#file-hashes-and-content-addressed-names-v_85)),
which names the bytes themselves — so the fetch verifies them against it
(a mismatch is refused, nothing written).
`sg-` is a reserved prefix: no received item and no `SPACE_MEDIA_BLOB` may
name it. The blob's AAD names the item and the delivering household, and
the fetch opens it with the row's values. A file the same item already has
here keeps the name it has (an update that re-sends the URL without a
descriptor, a second household re-describing it). The entries are kept as
`space_media_refs` rows ([`database.md`](../database.md)) once the item is
stored, written once — only the same item moves its row to a newer epoch
(its file sealed again after a key rotation). A §25.6 record's descriptor
counts only when the record creates the item here or comes from the host's
stream: a member household streaming an item held here can't attach its
blobs to it. A link card's thumbnail is cached per URL and backs posts in
other spaces and the feed; those references don't keep it from a space's
readers (`confined_to_space`). It keeps the files its source calls for on
arrival (the per-source table under "GFS spaces" below; 3 at a time, ≤ 1 000
waiting, ≤ 1 GiB and ≤ 200 per space; a prefetch that finds the blob on no
GFS — the item usually outruns the author's upload — tries again after 10 s
and 60 s, unless the space's last 5 prefetches all found nothing: then it
tries once until one lands); anything else — or a file past the backlog —
is fetched when first viewed: `GET /api/media/{local_name}` checks who may open the file
first, then asks the fetcher; concurrent viewers share one fetch, each waits
at most 20 s, and a file no GFS held is not asked for again on a view for
5 minutes. At most 6 fetches run at once. A fetch tries this household's
connection to the GFS the link-joined pair relays through (`relay_via`),
then its other GFS connections (≤ 4 sources) — connections only, over the
**cookie-less, address-pinned session** (`anon_session`), so a fetch is not
linkable to the household and a URL it holds no connection to is never
fetched: `GET /gfs/media/{blob_id}` (anonymous), bounded by the
descriptor's `size`, checks that the blob sits
at its scope-bound address for the scope id this household knows,
decrypts with the epoch's media key and writes the file write-once under
its `sg-` name (an `sc-` name only once the bytes hash to it). An unknown suite, a
blob not at its address (or a channel scope with no channel id known here)
or a failed decrypt is refused with a WARNING and writes nothing.

**They are pushed like every member.** `SPACE_MEDIA_BLOB` is queued to a
link-joined member as to any other (live posts / gallery / covers, page
files, a §25.6 catch-up); the relay carries it as v_87 binary frames (a GFS
proving `envelope_media`) or as JSON chunks of `RELAY_JSON_CHUNK_BYTES`.
The media outbox skips a push only while the reader's GFS is known to hold
the file (we uploaded it there, within the cache's TTL —
`SpaceMediaGfsUploader.reads_from_gfs`); a catch-up row of a v_92 reader
behind frames, and a row it asked for (`SPACE_MEDIA_WANTED`), is never
skipped.

```mermaid
sequenceDiagram
    participant A as Author household
    participant G as GFS (+ CDN)
    participant E as Link-joined member
    participant F as Follower
    Note over A: seal each file once (space key, deterministic nonce)
    A->>G: PUT /gfs/media/{blob_id}<br/>X-SH-Space-Media-Auth (scope in the signed claim)
    G-->>A: 201 stored (200 already_stored)
    A->>G: POST /gfs/envelope (sealed SPACE_POST_CREATED + media_refs)
    G->>E: relay envelope
    A->>G: POST /gfs/channels/publish-anon (encrypted item + media_refs, v_96)
    G->>F: channel frame (follower's channel seat)
    E->>G: GET /gfs/media/{blob_id} (prefetch / on view)
    G-->>E: ciphertext
    Note over E: scope-bound address check, decrypt, write-once
    F->>G: GET /gfs/media/{blob_id}
    G-->>F: ciphertext (CDN-cached)
```

**Cost.** One upload per file per GFS — never per reader or per member.
The descriptor is ~150 B per file per item. A 700 KB photo in a space with
200 link-joined members: one upload (padded to the 1 MiB bucket) per GFS
those members use, plus 200 × ~150 B descriptors inside envelopes that go
out anyway; reads are served by the GFS and its CDN. A global space with
10 000 followers: still one upload per GFS; the CDN absorbs the reads.

**Privacy residuals.** The GFS sees ciphertext, its size bucket, the space
id on upload, the upload time and the uploader's address, and fetch times
at one-hour resolution; never who fetched, and never which household
uploaded (no upload kind names one since v_90). The deterministic nonce reveals only "the same file
was sealed twice under the same key", which the content address shows
anyway. A file in pieces (v_97) carries its piece manifest with
every piece upload and on-demand serve, so the GFS can link the pieces of
one file and learn its size to within 8 MiB (files up to 200 MiB); it
still never learns what the file is or who opens it.

**Files over 8 MiB** go in pieces since v_97 (below). A blob the cache
evicted or expired comes back on view since v_83 (below). Tracked follow-ups: **comment media** and **a seed holder's
relayed copy of an approved post** carry no descriptor yet. A private space whose owner left `private_gfs`
off has no channel: its link-joined members get the files by the push
(`SPACE_MEDIA_BLOB`), not through a GFS cache.

## GFS spaces: every household from the cache (v_97)

Owner 2026-11-27: in a **GFS space** (a global space, or a private one with
`private_gfs` on — [space-items.md](./space-items.md)) every household —
paired, mesh, link-joined, member or follower — takes the space's pictures
and files from the GFS space media cache. One path:

The rule applies per household (`SpaceMediaGfsUploader.cache_only`): a
v_97 household of a space whose channel is stored here, once the space's
14-day window closed, while the space's host is v_97 too. A v_96 host (its
own files carry no descriptor) or a space with no stored channel yet keeps
the push.

- **Descriptor on the shared copy.** A post, a comment's picture, a
  calendar cover, a gallery item, a bazaar listing's photos or a page
  version with its open conflict sides (up to 64 files) carries
  `media_refs` on the one payload every household reads (so it still goes
  as ONE space item), not in a per-household copy.
- **Every other path describes too.** A page proposal to a cache-only
  host; a moderation submission to a cache-only reviewer household (only
  that household's copy carries the descriptor; uploaded at once through
  the durable queue; the household acting as the space's host keeps every
  file of a held submission, as it will release it); a §25.6 catch-up to
  a cache-only requester (lazy: described from our copy, never uploaded),
  the rows of a verified sync-page fetch (`__rows__`) to one too, through
  the same describing path; a `SPACE_SYNC_RESUME` replay (lazy too).
- **The lazy catch-up describes every record** — no record or byte budget
  falls back to asking. The cost is CPU only: one seal (AES-GCM + SHA-256)
  per file per stream, in a worker thread, at most 2 describing streams per
  household at once (the rest wait), the stream yielding between records;
  the address does not depend on the requester, so the provider remembers
  16 384 of them (≈ 10 MB) and the next requester of the same epoch costs a
  lookup. Measured ≈ 650 MiB/s on an x86 dev box; a Raspberry Pi 4 (no
  AES / SHA extensions) ≈ 60–100 MiB/s: a full stream of a space holding
  10 GiB of files ≈ 15 s here, ≈ 2–3 min of one core on a Pi 4 — once per
  full stream (a join, a crossed sync line); an incremental stream
  describes its changed records only.
- **A file held only as a descriptor is fetched before it is described
  again.** A household republishing a file it never fetched (a video
  nobody viewed here) — a host releasing an approved item, its catch-up, a
  replay — fetches it first: at most 2 such fetches per space at once,
  each waited for at most 20 s (the fetch goes on). A catch-up holds a
  record back while its file is still on its way (the stream is not clean,
  so the requester's watermark stays and the next stream sends it,
  described); a replay leaves such a row to the catch-up. A file **no GFS
  holds** right now is held back the same way, for 5 streams of that
  requester (`MAX_DESCRIBE_MISS_STREAMS`); after that its record goes
  without the file, with a WARNING, so a lost blob never stalls a
  household's catch-up. A `REQUEST_MORE` slice that holds a record back
  keeps the stream unclean too (`held_back`), before or after the
  sentinel. A cache-only household never otherwise gets an item with files
  and no descriptor.
- **A file named elsewhere gets a copy of its own.** At post (a file
  post's file too), comment, listing and space event creation, a space
  event's cover edit and a page's create, edit or conflict resolution (its
  cover and the files its body adds) — always after the write's gate, and
  only in a GFS space — a file another place already
  references (another space, the household feed, a DM) is given a copy
  local to this space — a new name, the same bytes (a hard link where the
  file system allows, else written whole under a temporary name and
  renamed; `MediaRefGuard.space_copies`) — and the item names
  the copy, so it is this space's own (`confined_to_space`) on every path.
  The cache holds it once per space it is posted to, as it would two
  uploads.
- **Uploads** go to every GFS the space's channel lives on (plus each
  link-joined member's), through the durable item queue (above).
- **No push.** No `SPACE_MEDIA_BLOB` row is queued for a cache-only
  household — live, catch-up or replay (`SpaceMediaGfsUploader
  .push_targets`) — except the answer to its own `SPACE_MEDIA_WANTED`.
- **Media routing: many readers → the cache, one reader → direct** (owner
  2026-11-28). The GFS cache is for content many households read at once;
  filling it for one reader's old file only crowds out the files many read.
  So:

  | Situation | Path |
  |---|---|
  | New content (a live post, comment, gallery item, chat picture, calendar cover, page, listing) — the upload at creation | uploaded once to the GFS cache; every reader fetches it there |
  | A live item's file a reader syncs or views while the cache holds it | the GFS cache |
  | A catch-up's old file (a newcomer's gallery, upcoming covers, active listings, current pages) | **direct** from a holder → the GFS cache if it still holds it (never v_83 without a view) |
  | The host archive's scan (a file it missed) | **direct** from a holder → the GFS cache |
  | A view the GFS cache missed (it let the file go) | the cache → **direct** from an acting host, then the household that delivered the item → v_83 on demand |
  | A big file in pieces (> 8 MiB) | per piece, as the rows above: one reader (catch-up, archive scan) **direct** first, then the cache; a view the cache, then **direct**, then v_83 on demand — pieces already here are kept whoever delivered them |
  | A mesh space (no channel) | pushes, `SPACE_MEDIA_WANTED` to the host / helpers — each answer in the direct-exchange order below, the mesh route last |

  **Direct** (`services/space_media_direct.py`): the households that can
  ship the file under the `SPACE_MEDIA_WANTED` file gate — the acting
  hosts (owner first), then the household that delivered the item — one at
  a time, at most 3 — for a view too (owner 2026-11-28: households inside
  the space may learn who fetched a file from them; anyone outside the
  space still learns nothing). One `SPACE_MEDIA_WANTED` for the file's
  content name (`sc-` only — a file without one is never asked for
  directly); the holder's `SPACE_MEDIA_BLOB` comes back as binary frames in
  the **direct-exchange order** (below), checked against the content name.
  A link that does not come up within 20 s is no reason to skip a holder:
  the request goes anyway and the answer takes the next leg. A holder over
  its budget for us says so at once (`declined_files`, v_97) and the next
  is asked with no backoff; nothing delivered within 120 s → that holder
  backs off 15 min and the next path is tried. At most 2 direct fetches at
  once, one per space; links this opened to seats close after 10 min idle
  (a transfer keeps them busy; at most 8 kept). Nothing is stored on the
  GFS.

  **A file in pieces** (v_97, `MIN_FOR_DIRECT_PIECES`; coordinator
  2026-11-28 under the owner's routing rule): the missing pieces one at a
  time, each by one `SPACE_MEDIA_WANTED` `{space_id, piece: {blob, scope,
  scope_id, hint}}` to a holder at v_97 (an older one is not asked). The
  holder finds the piece by exactly the on-demand rules
  (`SpaceMediaGfsResponder.find_piece_for_member`: the hint opens under
  the space media key, only its own names, confined to the space and live
  in it, resealed at exactly that address — a hint naming a whole file is
  declined before any file is read), and sends the very sealed piece the
  GFS cache would hold, with its proof, as binary `SPACE_MEDIA_BLOB`
  chunks of at most 512 KiB (every leg can carry them) in the
  direct-exchange order — never a JSON chunk
  (`FederationService.send_media_direct`); a chunk no leg takes stops the
  send. Before any work the holder takes a slot (4 finds or sends at once,
  2 per requester) and charges 8 MiB to the requester's direct upload
  budget — found or not, so made-up requests are paid for — and at most 16
  pieces it does not hold per requester per 10 minutes; a busy or
  over-budget holder, or one that does not hold it, declines at once (at
  most one decline per requester per 5 s). The reader takes chunks only
  from the holder it asked, for the piece it asked; checks the joined piece
  as the GFS does (`check_piece`: its SHA-256 in the manifest, the manifest
  → the file address → this piece's address), whichever leg it took; opens
  it under its piece name and keeps it in the file's part directory; the
  joined file must hash to its content name. It waits by **progress**, not
  a deadline: 90 s for the first chunk (the holder may describe the whole
  file first), 75 s between chunks, 5 min in all. A decline asks the next
  holder with no backoff; a piece that stalls (or fails the check) backs the
  holder off (15 min) and the next path takes the rest — only the missing
  pieces, whoever delivers them, so a link dropped mid-file or a restart
  resumes where it stopped. **Cost** per piece: < 2 KiB of request,
  ≤ 8 MiB + 32 bytes once household to household, the proof (≤ 2.3 KiB) on
  each 512 KiB chunk; the holder reseals the piece (and, once per file,
  describes it: one pass over the file). Nothing stored on the GFS.

  **v_83 on demand** is the last resort for a view: the GFS asks a seated
  holder and **streams** old content through to the waiting reader without
  storing it (`Cache-Control: no-store`); only content stored within 7
  days or asked 3 times within the hour is re-uploaded into the cache
  ("Cache or stream", below) — so a single reader's old file never refills
  the cache.

  **Cost** per directly fetched file: one link setup when none is up (a
  few relayed signalling envelopes, ~2–6 KiB through the GFS mailbox), a
  < 1 KiB request, the file's bytes once household to household.

### Direct exchange: transport order and limits (owner 2026-11-28)

Every **direct exchange** — a file or piece a household asks one holder
for (`SPACE_MEDIA_WANTED`, above and in "Older files on view"), and a
holder's catch-up / resume files — travels in ONE order, for every
household, every role, in every space:

| | GFS space | Mesh space |
|---|---|---|
| 1 | a direct WebRTC link (`fed-media-v1`, waiting up to 20 s for room, once per piece) | the same |
| 2 | the other household's **web address** over HTTPS, binary v_81 bodies: a paired household's inbox URL, or the address a household met through a GFS **announced** in its sealed request (`web_address`) | the same |
| 3 | the **GFS relay**, one binary `\x00SHR` frame per chunk (v_87, `envelope_media`) | the **mesh route** (`SPACE_ROUTED`, sealed end to end through other households) |

The piece / SHA checks are the same on every leg. `[federation] webrtc =
false` (a real operator option for networks that block WebRTC, default
`true`) skips leg 1 everywhere: the household never dials, answers no
OFFER and drops every candidate — it still announces and uses web
addresses. Leg 3 over the GFS relay is for households met through a GFS
(seats): a **paired** household whose inbox is unreachable and that has no
link gets no piece over the relay (its pairing's relay fallback carries
envelopes, not direct-exchange media) — the reader asks the next holder or
the cache.

**Web addresses of households met through a GFS** (owner 2026-11-28): a
seat holds no inbox URL of its own, so the reader announces its own inbox
address inside the sealed, signed request (`SPACE_MEDIA_WANTED`
`web_address`); the holder keeps it for that household alone, in memory,
for an hour, and POSTs the answer there before the relay. Guards
(`federation/web_address.py`, each tested): `https://` only, a public name
or public IP literal, port 443 or an unprivileged one (≥ 1024), an inbox
path (no query, no dot segments), no fragment, ≤ 512 characters; the name is
resolved again at EVERY connection and refused when any answer is a
private, loopback, link-local, CGNAT, multicast, reserved or unspecified
address (also inside IPv4-mapped / NAT64 / 6to4 / Teredo IPv6), so
rebinding and redirects to internal names fail; at most one same-host
redirect; the inbox timeout and body cap; a household may move its address
at most once a minute; at most 1 024 kept. The URL must be plain ASCII in
the form the client connects to (IDNA names; no Unicode digits or dots, no
numeric IPv4 shorthand), and the connector's socket factory refuses any
non-public address at connect time, IP literals included. **Ownership
proof:** a 2xx proves nothing, so the inbox answers every validated binary
body — and every validated JSON envelope from a household met through a GFS
— with a `web_receipt`: HMAC-SHA256 over the envelope's `msg_id` under an
HKDF subkey of the pair's session key (suite `hkdf-sha256+hmac-sha256`,
[crypto.md](../crypto.md)). The answer is read to its end, at most 4 KiB
(an answer split over several network fragments still carries its
receipt). Home Assistant's inbox relay (`ha` / `haos` households) mirrors
the answer (status, body, Content-Type) back unchanged, so the receipt
works through it too. **Proof before any media byte**: no media
goes to an announced address until it proved the household. The first
contact is ONE probe — an ordinary sealed, signed
`INSTANCE_CAPABILITIES_UPDATED` JSON envelope carrying only our version
(a ~0.5 KiB envelope, ~1.5 KiB on the wire) — shared by every chunk that wants that address meanwhile
(single flight). A valid receipt within 10 s proves the address; anything
else (no receipt, a wrong one, an error status, a timeout) refuses it, and
the chunk takes the next leg (relay / mesh). After that, a media answer
that is a 2xx without a valid receipt or a 4xx other than 429 refuses it
too; a proven address answering 429, a 5xx or nothing is a busy or down
inbox: backed off like any HTTPS media leg, not refused. Refusals are kept
by **host** (another path, port or inbox id on the same host is refused
with it) for an hour, at most 8 hosts per household — and when that list
is full, every new address from that household is refused until an entry
expires (fail closed); after a refusal no other address is taken from that
household for a minute; nothing marks the household reachable. Holder-wide:
at most one unproven probe in flight per host, at most 60 unproven probes
an hour across all households and 4 for any one household (an address
change starts a new probe), and a host refused for 2 households is not
probed for any other unproven household for an hour (a household already
proven there keeps working; two households refused at one host can so
keep it unprobed for others, and ~15 households at their 4 an hour can
spend a holder's 60 — availability only, their media takes the relay). The probe is an ordinary capabilities announcement at the
receiver: it records our version and raises the "household is back" event
(a users snapshot if changed, a channel catch-up where the prober hosts one
of its spaces) — at most 4 times an hour per household. So what a household can aim at a third party
is one ~1.5 KiB probe per host, never media:

| Case | Bytes a victim gets |
|---|---|
| One reader aiming at a victim | one ~1.5 KiB probe per host per hour (at most 4 an hour, 8 hosts, then closed) |
| 200 holders, one victim | ≈ 0.6 MiB per hour (each holder: 2 probes, then the host is refused) |
| Worst case, 200 holders (Sybil households + a wildcard domain) | ≈ 0.3 MiB per minute (each holder at most 60 probes an hour) |

A household whose own
address is `http://` or on a LAN announces nothing (its answers take the
relay). Paired households keep their pairing's inbox URL.

**Mesh-only households** (members reached only over the mesh, no pairing
and no seat) take the same order with no row at all — see
[Direct links without a seat](#direct-links-without-a-seat-v_98) below.

**Limits** (owner 2026-11-28: "Sending 200 MB should not take that many
hours because of a limit"). Everything a holder ships on request — files,
pieces, a resume's files — is charged to ONE direct upload budget
(`file_gate.DirectUploadBudget`):

- **the holder's rate**: `[federation] direct_upload_bytes_per_s`, default
  **6 MiB/s** (floor 1 MiB/s), counted over a **10-minute window** —
  3.5 GiB per window in all;
- **per requester**: at most **half** of it (1.76 GiB / 10 min), and at most
  3 000 files per window;
- **a reserve for light requesters**: a quarter of the window (≈ 880 MiB)
  goes only to requesters that took under 1/16 of it (≈ 225 MiB) so far —
  two heavy requesters spend at most three quarters, and a newcomer's few
  files still go;
- **per piece request**: 8 MiB charged before any work, found or not; at
  most 16 misses per requester per window; 4 pieces found / sent at once,
  2 per requester;
- **per piece send**: at most **90 s** in all; a chunk waits for room on
  the link at most 20 s, **once per piece** (after a chunk that waited or
  went off the link, the next ones take the next leg at once), so a reader
  that drains slowly never holds a slot for long. A piece that stops part
  way (no leg took a chunk, the relay stayed throttled, the 90 s passed) is
  answered with a decline, and the reader asks the next holder at once,
  with no backoff;
- **the relay leg** is paced to the GFS's media budget (1 MiB/s, under its
  64 MiB a minute per address) and a 429 is retried every 3 s, both within
  20 s per chunk — under the reader's 75 s wait between chunks (90 s for a piece's first chunk, which may follow the holder's describe pass). A GFS that stalls the last relay POST itself (its 60 s timeout) can still outlast that wait; the reader then backs that holder off and asks the next one. A handshake's OFFER
  the GFS throttled is dropped (best effort, [push-relay.md](push-relay.md)):
  no link comes up that round, so the media stays on the relay leg until
  the next send dials again;
- **declines**: a holder sends at most one per requester per 5 s; a reader
  skips a holder that declined anything of its own within the last 5 s, and
  never backs off a holder whose silence follows a decline;
- **a file shipped whole** (a `files` entry, a resume's file) is at most
  **64 MiB** (`file_gate.MAX_ASKED_FILE_BYTES`, the media outbox's
  in-flight bound — it reads a file whole): a larger one is declined,
  uncharged, and comes in 8 MiB pieces or from the GFS cache.

| | Old (32 MiB / 30 min) | Now (default 6 MiB/s) |
|---|---|---|
| A 200 MiB file (25 pieces), one holder | ≈ 4–4.5 h | one window: as fast as the link or web address carries it (≈ 35 s at the holder's full 6 MiB/s); over the GFS relay ≈ 3.5 min (1 MiB/s) |
| A newcomer's 2 GiB gallery, one holder | ≈ 32 h | ≈ 12 min (two windows) |
| A 2 GiB mesh resume | 32 MiB per resume | 1.76 GiB at once, the rest at the next resume or on view |

**A busy space** (a 10 000-seat global space; a popular old 200 MiB video
wanted by many newcomers at once; 3 holders — the host plus 2 trusted
households). The **bytes** bind, not the slots: one holder's window is
3.5 GiB, ≈ 17 copies of the video per 10 minutes (≈ 13 to heavy requesters,
the reserve for light ones), so the three holders give ≈ 52 copies per 10
minutes. At once, each holder serves at most 4 pieces (2 per requester),
so the 13th requester at once is declined. Every requester past that —
declined at once (a few bytes, at most one per 5 s) — goes to the GFS cache
or v_83 on demand, the path built for many readers. A holder's worst case
is its configured uplink (and the relay pace on that leg), never more; a
requester's worst case is half of one holder's window. A made-up hint
costs its sender 8 MiB of its share, and 16 misses stop it for the window.

- **A file the cache can't take is shown, never pushed.** No GFS of the
  space keeps media (or this household holds no upload authorization):
  its author sees "Couldn't send" (`refused`); a file over 8 MiB with no
  GFS keeping pieces, or over 200 MiB: "too large to send".
- **The host keeps every file** (owner 2026-11-28). Every household acting
  as the space's host (its owner, and a delegated admin household that
  serves as host — `serves_as_host`) fetches EVERY described file on
  arrival — videos and files in pieces too, the one exception to "big files
  are fetched on view" — so it stays the space's long-term holder after the
  GFS cache let a blob go (a reader then fetches it from the host
  directly). A bounded background queue: 2 fetches at once, at most 4 096
  files / 4 GiB waiting, within the household quota's free space. Every 15
  minutes (and at start) a scan queues the hosted spaces' rows without a
  file again, at most 512 per space — a file still uploading, a full queue
  or a restart is caught up there, fetched directly from a holder first
  (one reader); a file missed 3 scans in a row is asked for only every 8th
  scan (≈ 2 h), with one WARNING. The host never evicts a synced file and
  has no storage opt-out.
- **Every household keeps what people are likely to open** (owner
  2026-11-28, one rule for members and followers alike —
  `domain/space_media_sync.py`):

  | Source | Kept without a view |
  |---|---|
  | An item that arrives live | always |
  | Gallery albums and items | always, catch-up included |
  | A page's current version (and its open sides) | always |
  | Posts and comments from a catch-up | within 7 days of creation |
  | Calendar covers | while the event (or its series) is upcoming |
  | Bazaar photos | while the listing is active |
  | A held submission (reviewer households) | its pictures |
  | Page history, old posts, old comments | on view only |

  Every kept file is at most **50 MiB** (`SYNC_MAX_FILE_BYTES`, every space
  size); a larger file (pieces) is fetched on view, and kept by the host.
  Up to 3 such fetches at once, a catch-up's at most 1 (live content
  first). Live syncs and a catch-up's syncs wait in separate backlogs, each
  ≤ 1 000 files / 1 GiB, ≤ 200 files / 256 MiB per space; a retry's wait
  holds no slot. A post's or comment's stamp more than 5 minutes ahead of
  the clock never counts as new.
- **Storage for synced space files** (owner 2026-11-28). Three settings
  bound them (Admin › Storage, `PUT /api/admin/storage/quota`, kept in
  `instance_config` `storage.settings` across restarts; the config file
  gives the defaults): per space `space_sync_bytes` (default **2 GiB**,
  0 = only what is opened), all spaces together `space_sync_total_bytes`
  (default **8 GiB**), and the household quota's **free space** — synced
  files never take room from the household's own uploads: an upload that
  would not fit evicts synced files first (`evict_for_upload`, oldest view
  first, a recent view too), and is refused only if still over. A file is
  synced only when it fits after making room by the rules below — never
  fetched just to be evicted again. Eviction (`SpaceMediaGfsFetcher.sweep`,
  after a file landed — at most every 10 min per space, with a trailing
  sweep — and at once when a setting changes): never-viewed files first
  (oldest first), then the least recently viewed
  (`space_media_refs.viewed_at`, stamped at most once a day per file by
  `GET /api/media`); never a file viewed in the last 30 days, one being
  fetched, or anything on a household acting as host (nor when that role
  can't be read). The household's own files have no `space_media_refs`
  row: never counted, never evicted. The row stays, so a view fetches the
  file again (the cache, else directly from a holder, else v_83). With the
  host plus every syncing household holding a file, even a space where
  most households set 0 keeps it reachable.
- **Cost of keeping files** (owner 2026-11-28, CDN-cacheable): GFS egress
  per new item ≈ households that open the space in its window × bytes.
  A 10 000-seat space (~3 000 households opening it in a week): a 0.4 MB
  picture ≈ 1.2 GB, a 30 MB video ≈ **90 GB**; a 50-household space: 16 MB
  and 1.2 GB. Storage per household of a busy 10 000-seat space ≈ 100–400
  MB a day until its 2 GiB budget, of a 50-household space ≈ 10–70 MB a day.
- **Residual: a held submission's file evicted before review.** The
  review queue shows a submission's picture count, never the pictures; the
  host keeps them on arrival. A file the GFS evicted before the host
  fetched it (the host offline past the cache's TTL) is not uploaded again
  by the submitter (no retry cycle for submissions): the released item
  shows it missing. Documented, not fixed (coordinator 1A).
- **Residual (H3d): a release within the describe wait.** A host that
  releases an approved item (or replays one) while the file it now
  describes is still being fetched (up to 20 s) sends the item without
  that file; with the host keeping every file on arrival this needs a
  submission approved within seconds of arriving. Accepted (owner
  2026-11-28).

`tests/protocol/test_gfs_space_media_cache_only.py` pins the rule across
every path: each module that queues a push names the test proving a
cache-only household gets the same files described.

Mesh spaces keep the push and `SPACE_MEDIA_WANTED`; their direct
exchanges follow the order above (the mesh route last).

### Direct links without a seat (v_98)

Owner 2026-11-29 (design D2, "one path, two key sources"): two member
households of a space that hold **no row** for each other — neither paired
nor seated through a GFS, they reach each other only over the mesh — take
the same direct exchange as everyone else, without any row being made.

**The two key sources are final** (owner decision 2026-12-02): a household
we hold a row for (paired, or seated through a GFS) keeps the pair's
session key; a reply key is used only where no row exists. Seats do not
move to reply keys — there is nothing on their row to delete, and their
direct legs already have forward secrecy from DTLS (the link) and TLS (the
web address); the GFS relay leg is left out of the reply-key lookup on
purpose (it carries no reply-key answer).

| | Household we hold a row for (paired / seat) | Member we hold no row for (v_98) |
|---|---|---|
| RTC signalling | its own sealed events (seat: through the GFS relay) | `SPACE_ROUTED` inners over the mesh (sealed to it, origin-signed) |
| Who may open a link | paired, or a seat at v_97 seated with us | a household at v_98 (by its mesh claim, exchanged as soon as either household first gets the other's member row — [capabilities](./capabilities.md#sender-side-gating)) seated with us in a shared space — the same gate |
| What the link carries | §24.11 envelopes, media and app frames | one-hop `SPACE_ROUTED` envelopes (`[origin, target]`, judged like any routed one) and the media frames of its direct answers |
| A direct answer's key | the pair's session key | a **reply key** the request carried (`x25519-hkdf-sha256-v1`; the reader's half one per holder, the holder's ephemeral fresh per request) |
| Leg order | link → web address → GFS relay | link → web address (`<base>/<inbox>` of that request) → the mesh route |
| Receipt / prove-before-bulk | `web_receipt` under the session key | the same `web_receipt`, under the reply key |
| Budget | `DirectUploadBudget` | the same |

**The reply key.** The reader's `SPACE_MEDIA_WANTED` (a routed inner,
sealed and origin-signed) carries `reply_key: {suite, pk, inbox}` — a fresh
X25519 key and a random 32-hex inbox id (one live pair per holder) — and, when it has a public https
address, `web_address: <base>/<inbox>`. The holder keeps it (only for a
household it holds no row for, after the seat gate) and seals each answer
frame exactly as #1439 does, under `HKDF-SHA256(X25519(holder ephemeral,
reader key), salt = inbox)` as the session key, adding four plaintext
routing fields: `reply_key_suite`, `reply_to` (the inbox id), `reply_eph_pk`,
`identity_pk`.
The reader resolves the frame — on the HTTPS inbox by the inbox id, on a
link by `reply_to` — to a transient row of its own request, only when the
sender is the household it asked, its identity key derives to its id and
the event is a media chunk or the address probe; the unchanged §24.11 chain
then checks timestamp, signature, replay, decrypt, ban and gates. A wrong
routing field opens nothing (another request, another key). Forward secrecy:
the holder's ephemeral is fresh per request; the reader's key lives at most
15 min (plus a 2 min grace) after its last request to that holder. The
reader derives an answer's key once per holder ephemeral (`reply_eph_pk`),
not per frame: its request entry keeps the last one derived, and a frame
naming another ephemeral derives anew. Bounds: 256 reader keys (one per holder, renewed by each
request — so its address stays the same and stays proven), 512 holder
keys (one per requester), each for 15 min after its last request; a full table refuses a new key (the fetch keeps the mesh
route), it never evicts a live one.

```mermaid
sequenceDiagram
    participant C as c (reader)
    participant B as b (relay, not a member)
    participant D as d (holder)
    Note over C,D: c and d are members of one space and hold no row for each other
    C->>B: SPACE_ROUTED{FEDERATION_RTC_OFFER} (sealed to d, origin-signed)
    B->>D: forwards the ciphertext
    D->>B: SPACE_ROUTED{FEDERATION_RTC_ANSWER / ICE}
    B->>C: forwards the ciphertext
    Note over C,D: DataChannel up (DTLS fingerprints rode the signed seals)
    C->>D: one-hop SPACE_ROUTED{SPACE_MEDIA_WANTED + reply_key + web_address}
    D-->>C: fed-media-v1 frames under HKDF(X25519(d_eph, reply_key))
    Note over C: transient row of its own request, then the unchanged §24.11 chain
```

The one-hop shortcut is taken once a route to the household was
discovered (its ephemeral key seals the envelope): a route cooldown on the
mesh also holds back the link's first envelope.

**Replay.** Every routed leg to a v_98 target carries `sealed.sent_at`,
bound into the AEAD (a relay can neither change nor strip it): the target
refuses one more than 300 s off (a host hop sealed to the static key: the
relay window, it may wait in a GFS queue), requires it on a direct link,
and claims each forward leg once in the durable §24.11 replay cache (25 h)
after its gates passed.

**Cost.** Per file: the link's setup is ~3–6 routed envelopes (offer,
answer, a few candidates; ~2 KiB each, multiplied by the mesh path length)
once per link; the request carries ~0.1 KiB more (the reply key); each
answer frame ~0.2 KiB more (three routing fields); one X25519 + HKDF per
request on each side. The file's bytes then travel once, household to
household — instead of base64 JSON chunks at the routed chunk size through
every relay on the path. Example: a 200 MiB file over a 3-hop mesh route
was ≈ 3 × 267 MiB of relay traffic (base64); directly it is 200 MiB once.
No new state but bounded in-memory tables; no migration.

**Off.** `[federation] webrtc = false` skips the link (no offer, no answer);
the web address and then the mesh route carry the answer.

### Files in pieces (`sm1p`)

A file over one blob (8 MiB), up to the 200 MiB upload cap, is split into
fixed **8 MiB pieces**. Each piece is sealed like a file (same suite, same
deterministic nonce rule) under the piece name `filename#i/N` — in its AAD
and nonce, so a piece can't be moved to another place, into a file of
another length, or onto another file (`space_media_seal.piece_aad_name`).

- **The item carries ONE entry**: `{blob_id: file address, suite, epoch,
  size: the file's bytes, scope, addr_suite: "sm1p", sha256: the whole
  file}` — no piece list; the piece count follows from the size. Each
  piece's address is derived from the file address and its index; the file
  address commits to the SHA-256 of every sealed piece, and the GFS checks
  each piece against it ([discovery.md](./discovery.md#space-media-cache-on-a-gfs-capability-space_media)).
  An older receiver drops the entry (unknown keys) and shows the item
  without that file.
- **Upload**: one durable row per piece per GFS proving `pieces`, each
  carrying the piece manifest (≤ 25 × 64 hex), all rows of one file stored
  in one go (never half a file); file uploads run in their own lane of the
  durable queue — their own loop, bound (1 000 rows per space) and
  backoff — so an 8 MiB upload never holds a chat message back, and a busy
  answer defers that GFS's other pieces, not the items. A GFS of the space
  without `pieces` gets no big file, and with none the author is told
  ("too large to send") and the file keeps the household push. Past 200
  MiB nothing goes through a GFS.
- **Reader**: the file takes its content name (`sc-`, the whole-file
  checksum; a hash map that names another hash is refused). A view fetches
  the pieces still missing, one at a time, from its GFS sources; each must
  open under its piece name and have its piece's length; it is kept in a
  part directory, so a fetch cut short (the view's 20 s, a restart, a
  direct link that dropped) resumes with only the missing pieces — from
  the cache or from a holder over a direct link (above), whichever comes
  next. A piece no GFS holds is asked for **on demand, alone** (the hint
  names the piece). When all are here, the joined
  file must hash to its content name — else every piece is dropped and
  nothing is written. A file in pieces is fetched on view only — unless it
  is at most 50 MiB and its source is kept (above) — and always by the
  household acting as the space's host.
- **Holder** (on demand): any household holding the file — under the
  author's name or its own (`sc-` / `sd-` / `sg-`) — finds it under the
  same names and rules as a whole file, describes it in pieces under the
  AUTHOR's file name (the AAD's; sealed once, remembered by the file's size
  and mtime) and reseals only the asked piece, sending its proof. A locator
  whose file seals to other addresses is remembered for 10 minutes, so
  made-up addresses never make it seal 200 MiB again.
- **Refused once, not again at once.** A refused file (a piece that does
  not open, a wrong checksum) enters the view's 5-minute miss memory like
  a miss. A piece's GET gets 120 s.
- **Bounds.** The part directories of unfinished fetches hold at most
  512 MiB together (the least recently written go first, never the file
  being fetched). On the GFS one file in pieces takes at most half of a
  scope's share (`space_max_bytes`, 256 MiB): the file is known from the
  piece proof's manifest, its stored pieces are added up, and a piece past
  it is `413 file_over_share` (on an upload and an on-demand re-upload
  alike) — no new GFS state.
- **Residual** (follow-up): a content-named row is first-describer-wins,
  so a member who describes a file's checksum first with a junk address
  makes the file unfetchable until that row goes.
- **Not yet** (follow-up): progressive playback while pieces arrive;
  a reader with the file in another space still fetches it.

**Cost (a 200 MiB video in a global space, 10 000 followers, 2 GFSs).**
Upload: 25 pieces × 2 GFSs = 50 PUTs of ~8 MiB = 400 MiB once from the
author (never per reader); durable rows: 50 × ~2 KiB. A reader who plays
it: 25 GETs = 200 MiB from the GFS / CDN — only on view, never prefetched;
200 viewers ≈ 40 GB, CDN-cached. An evicted piece: ≤ `cache_after_requests`
(3) holder uploads of 8 MiB per piece before it is cached again — only the
missing piece, never the whole file. The holder's cost per asked piece:
one 200 MiB reseal the first time (the manifest, then remembered) plus the
8 MiB piece, inside the holder budgets below (512 MiB / h per GFS, 1 GiB /
h in all). The descriptor: ~230 B per file per item.

## Space media on demand (v_83)

**Why.** The GFS keeps a space blob only as a cache: a few days at most,
and the least recently fetched go first when it is full. Before v_83 a
reader that missed a blob — an older picture, one evicted from a busy
cache — never got it. Now a view asks for it, and a household that holds
the file sends it again. GFS side, routes, settings and bounds:
[`discovery.md`](./discovery.md#space-media-on-demand-v_83).

**Who.** Followers of a global space reached through a GFS. Since v_92
a household holding a member seat (link-joined included) asks its host or
a helper with [`SPACE_MEDIA_WANTED`](#older-files-on-view--space_media_wanted-v_92)
instead — unless the space's host is below v_92 (rollout), then it keeps
this ask (the uploader still pushes it the file: a member's push is dropped
only while its GFS is known to hold the file). Paired and mesh members never
use it.

**Reader** (`SpaceMediaGfsFetcher`). Only a **view**
(`GET /api/media/{local_name}`) whose fetch found the blob on no GFS asks —
never a prefetch, so only a person looking at the item makes a household
send anything. It asks the first source whose signed `space_media`
capability carries `on_demand: {wait_s}`:
`POST /gfs/media/{blob_id}/wanted` with `{scope, scope_id, hint}` over the
same cookie-less, address-pinned session as the fetch. The **hint**
(`space_media_hint.py`, suite `smh1-aesgcm-256`) seals what the descriptor
says about the file — the item, the household that sealed it, the author's
file name, and when it was sealed (`t`) — under a key derived from the
epoch's space media key, with a random nonce and the scope, scope id, blob
and epoch in the AAD. The GFS can't open it; it names nothing about the
reader; a holder refuses one sealed more than 600 s ago
(`HINT_MAX_AGE_S`), so a GFS can't keep it and replay it later. The answer is checked and
stored exactly like a fetched blob (scope-bound address, decrypt,
write-once); a miss there is a miss, and the view's 5-minute miss cache
applies.

**Holder** (`SpaceMediaGfsResponder`). A household lists
`space_media_serve` in its GFS hello and answers the GFS's
`space_media_request {ticket, scope, scope_id, blob_id, mode, hint}` — but
only where the GFS may ask it: a household holding a seat on that GFS for
the space's channel (the only scope since v_96 — the owner's answer for a
listed space's `space` scope went with that scope; the owner holds no seat
on its own channel, so it is never asked). Every other request is declined
`not_held` before any key or crypto is touched, so a GFS can't probe which
spaces a household belongs to beyond the seats it already knows.
Otherwise it opens the hint (a stale or
unopenable one: `bad_hint`), finds the file under its own name for it (the
author's name, the `sd-` / `sg-` name it got the file under, or for a
page's file (v_82) its page-scoped `sp-` copy — never a
reserved `dm-` / `gm-` name), requires that only this space's content
references it (`confined_to_space`) and that a **live** row of the space
shows it (`live_in_space`: not a deleted post, comment, listing, event, page
or album item — a page's cover and every picture its body shows count, as
the page is now, with its version history and open conflict sides (v_97:
its members see them) — never only a moderation queue or a closed snapshot,
never a deleted page's; a deleted item's picture never comes back), seals it again (deterministic, so
byte-identical) and checks that it sits at exactly the asked address (a
file held but at another address: `bad_hint`). A locator's
addresses are remembered for 10 minutes, so the same locator sent with
other blob ids is declined without a new reseal. Then it sends
`PUT /gfs/media/serve/{ticket}` over its AUTHENTICATED GFS session (never
the cookie-less one anonymous `wanted` requests and publishes ride, so the
GFS can't link them), signed by its household key over
`{instance_id, media_ticket, op: "serve", ts}` — with its normal upload
authorization for a `cache` request, at most once per (GFS, blob) per
10 minutes — or `POST …/decline` (`op: "decline"`, body
`{"reason": "bad_hint" | "not_held"}`). On `bad_hint` the GFS asks it again
with another waiting reader's hint; on `not_held` it moves on. Budgets are
per GFS **and** in all: at most 2 answers at once per GFS and 4 in all
(past either the frame is dropped before any work), at most 512 MiB an hour
per GFS and 1 GiB in all (past either: `not_held`) — charged BEFORE the
bytes go (a GFS that reads them and answers an error still spent the
budget), refunded only when no connection was made.

**Large videos go at once (since v_96).** Until v_96 a video whose blob
was at least 1 MiB was described but uploaded only on demand — and only by
the household that **owned** the listed space, because the GFS asked a
`space`-scope blob's owner. Under the channel scope the owner holds no
seat, so the GFS never asks it; the lazy path went with the `space` scope
(decided with the GFS removal in v_96): every file of a space with a channel
is uploaded eagerly (≤ 8 MiB), pictures and videos alike, and a blob that
later leaves the cache comes back from a seated holder below.

**Followers don't get pages.** Page files on demand (v_82 × v_83) reach
members only: followers of a global space never receive a space's pages, so
they never hold a page descriptor to ask with (see
[pages.md](./pages.md#scope)) — an allowed follower subset.

**Cache or stream.** The GFS decides per request: content asked
`cache_after_requests` (3) times within the hour, or content it stored
within `fresh_seconds` (7 days) while the cache is below 95 % full, is
re-uploaded into the cache; anything else — old content, a one-off view, a
full cache — is streamed to the waiting reader(s) and not stored
(`Cache-Control: no-store`). Only one household is asked at a time: a
seated household of the space's channel (at most 3 in turn, those with a
socket on the node first). Readers of one blob arriving
together share one decision and one session.

**Wanted → one re-upload** (a cluster: the reader's request lands on node B,
the holder's socket is on node A):

```mermaid
sequenceDiagram
    participant R as Reader household
    participant LB as Load balancer
    participant B as GFS node B
    participant DB as Shared gfs.db + data dir
    participant A as GFS node A
    participant H as Holder (a seat of the channel)
    R->>LB: POST /gfs/media/{blob_id}/wanted {scope, scope_id, hint}
    LB->>B: (any node)
    B->>DB: not cached, count the request — stored lately or asked often?
    Note over B: room for a session on this node
    B->>DB: claim the one re-upload of this blob (cluster-wide)
    Note over B: session, ticket = route_tag(B).random
    B->>A: NODE_DRAIN_HINT typed instance frame
    A->>H: WS space_media_request {ticket, mode: cache, hint}
    Note over H: seat on this channel? fresh hint? find the file,<br/>confined_to_space + live_in_space, re-seal, check the address
    H->>LB: PUT /gfs/media/serve/{tag}.{rand}<br/>signed op serve + X-SH-Space-Media-Auth
    LB->>B: routed by the ticket's tag
    B-->>R: chunks as they arrive (last byte held back)
    Note over B: whole body at the asked address
    B-->>R: last byte (no-store)
    B->>DB: store (normal caps, the holder's upload authorization)
    B-->>H: 200 {stored: true}
    Note over R: address check, decrypt, write-once
    Note over B,DB: later readers get the cached blob<br/>(GET /gfs/media/{blob_id}, CDN-cacheable)
```

**Miss → stream** (old content or a full cache: nothing stored):

```mermaid
sequenceDiagram
    participant R as Reader household
    participant G as GFS node
    participant H as Holder
    R->>G: POST /gfs/media/{blob_id}/wanted {scope, scope_id, hint}
    G->>G: not cached, old content or cache ≥ full_percent → stream
    G->>H: WS space_media_request {ticket, mode: stream, hint}
    alt holder has the file
        H->>G: PUT /gfs/media/serve/{ticket} (signed, no upload auth)
        G-->>R: 200 piped blob, Cache-Control: no-store
        Note over G: verified at its address, kept in memory<br/>coalesce_seconds for joiners, never on disk
        G-->>H: 200 {stored: false}
    else hint stale or unusable
        H->>G: POST /gfs/media/serve/{ticket}/decline {reason: bad_hint}
        G->>H: same request with the next waiting reader's hint (≤ 4 kept)
    else no seat here, no live file, over its budget
        H->>G: POST /gfs/media/serve/{ticket}/decline {reason: not_held}
        G-->>R: 404 no-store (after the next holder, if any)
    end
```

**Cost.** Per trigger: the holder sends one blob (≤ 8 MiB; a typical
picture is a 64 KiB–1 MiB bucket) to the GFS; the GFS sends each waiting
reader one copy; in stream mode nothing is stored. The fully cached path is
unchanged (an immutable `GET`, served by the CDN).

- **A global space with 10 000 followers viewing 200 expired pictures**
  (~300 KiB each). Without on-demand they all miss for good. With it, each
  picture costs at most `cache_after_requests` (3) holder uploads before it
  is cached — stream, stream, re-upload — and on a cluster at most one
  stream per node per `coalesce_seconds` plus ONE re-upload cluster-wide:
  ≤ 200 × (3 + nodes − 1) × 300 KiB ≈ 200 × 6 × 300 KiB ≈ **360 MB from the
  owner household, once**. The 10 000 × 200 = 2 M reads (≈ 600 GB) are
  then served by the cache and the CDN — the same as if the pictures had
  never expired. Prefetch never asks, so only views cost. The owner's
  512 MiB / h per GFS (1 GiB / h in all) and the scope's 512 MiB / h stream
  budget cap any burst: past them, clean misses.
- **One hostile reader asking for every blob id it can see.** ≤ 60 `wanted`
  / min per IP and ≤ 240 holder requests an hour per /48 or /24
  (cluster-wide). The bytes those requests make holders send are capped
  per prefix at 1/8 of a scope's stream budget — **≤ 64 MiB / h per
  prefix, every scope together** at the defaults — and per scope at 512 MiB / h, and the holder
  sends at most 512 MiB / h to that GFS, so honest readers keep at least
  7/8 of the scope's budget. A repeat of a blob a holder said it doesn't
  hold asks nobody within `coalesce_seconds`; a junk or forged hint only
  makes the holder decline `bad_hint` — the GFS then tries an honest
  reader's hint, and the blob is not marked missing (the address must match
  a real descriptor); a replayed hint goes stale after 600 s. Waiting
  connections are ≤ 4 per client and ≤ 8 per prefix, and a reader that
  stops reading is cut off.

**Fallback.** A reader below v_83 never asks (a blob that left the cache
stays missing for it, as before). A holder below v_83 never listed
`space_media_serve` and is never asked. A GFS without `on_demand` is
never asked.

## A space's cover and icon

Not media chunks: a space's cover and icon travel inline (`cover_webp_base64` /
`icon_webp_base64`) in the config change and the join snapshot, within ONE
cap per image kind for every member however its household is reached —
`SPACE_COVER_MAX_BYTES` 64 KiB, `SPACE_ICON_MAX_BYTES` 16 KiB (owner decision
2026-11-15). An upload is re-encoded within it where it is set; a peer's image
over it is not stored (the held one stays, WARNING). See "One cover size for
every member" in [spaces.md](./spaces.md).

## Implementation pointers

- Framing: [`socialhome/federation/media_framing.py`](../../socialhome/federation/media_framing.py) (`encode` / `decode` for the channel; `encode_body` / `decode_body` / `is_media_body` for the inbox)
- Signed header + sealed chunk (both binary legs): [`socialhome/federation/media_envelope.py`](../../socialhome/federation/media_envelope.py)
- Inbox body sniffing: [`socialhome/routes/federation.py`](../../socialhome/routes/federation.py) (`FederationInboxView`); `FederationService.handle_inbound_media_https`, `FederationTransport.send_media_https`
- Channel lifecycle + `send_media`: [`socialhome/federation/transport.py`](../../socialhome/federation/transport.py) (`_RtcPeer`, `FederationTransport.send_media`)
- Send + receive + per-chunk crypto: [`socialhome/federation/federation_service.py`](../../socialhome/federation/federation_service.py) (`send_media_chunk`, `handle_inbound_media_frame`, `validate_inbound_rtc`)
- Raw-bytes AEAD: [`socialhome/federation/encoder.py`](../../socialhome/federation/encoder.py) (`encrypt_bytes` / `decrypt_bytes`)
- Senders: [`dm_media_sync_service.py`](../../socialhome/services/dm_media_sync_service.py), [`space_media_sync_service.py`](../../socialhome/services/space_media_sync_service.py)
- Receiver assembly: [`federation_inbound_service.py`](../../socialhome/services/federation_inbound_service.py)
- Capability: [`socialhome/domain/federation_capabilities.py`](../../socialhome/domain/federation_capabilities.py) (`MIN_FOR_MEDIA_CHANNEL`, `MIN_FOR_SPACE_MEDIA_REFS`, `MIN_FOR_PAGE_MEDIA`, `MIN_FOR_SPACE_MEDIA_ON_DEMAND`)
- Page files (v_82): [`page_federation_outbound.py`](../../socialhome/services/page_federation_outbound.py) (`_ship_files`), [`page_proposal_forwarder.py`](../../socialhome/services/page_proposal_forwarder.py) (`_ship_files`), [`federation_inbound/space_content.py`](../../socialhome/services/federation_inbound/space_content.py) (`_localized_proposal`, `_keep_page_media`), [`space_media_names.py`](../../socialhome/services/space_media_names.py) (`pages`)
- GFS media cache (v_80): [`space_media_seal.py`](../../socialhome/space_media_seal.py), [`domain/space_media_ref.py`](../../socialhome/domain/space_media_ref.py), [`domain/space_media_fields.py`](../../socialhome/domain/space_media_fields.py) (the space media-field registry), [`space_media_gfs_uploader.py`](../../socialhome/services/space_media_gfs_uploader.py), [`space_media_gfs_fetcher.py`](../../socialhome/services/space_media_gfs_fetcher.py), [`space_media_refs.py`](../../socialhome/services/space_media_refs.py), [`sync/space/media_refs.py`](../../socialhome/federation/sync/space/media_refs.py)
- Older files on view (v_92): [`space_media_wanted.py`](../../socialhome/services/space_media_wanted.py) (`SpaceMediaWanted`, `SpaceMediaWantedProvider`), [`media_reference_repo.py`](../../socialhome/repositories/media_reference_repo.py) (`space_rows_of`, `live_item_files`), [`routes/media.py`](../../socialhome/routes/media.py) (`MediaServeView`), [`space_media_sync_service.py`](../../socialhome/services/space_media_sync_service.py) (`enqueue_for_blob(push=True)`)
- Space media on demand (v_83): [`space_media_hint.py`](../../socialhome/space_media_hint.py), [`domain/gfs_space_media_on_demand.py`](../../socialhome/domain/gfs_space_media_on_demand.py), [`space_media_gfs_responder.py`](../../socialhome/services/space_media_gfs_responder.py), [`space_media_gfs_fetcher.py`](../../socialhome/services/space_media_gfs_fetcher.py) (`_want`), [`gfs_connection_service.py`](../../socialhome/services/gfs_connection_service.py) (`want_space_media`, `serve_space_media`, `space_media_on_demand_wait`), GFS [`space_media_on_demand.py`](../../socialhome/global_server/space_media_on_demand.py) + [`routes/space_media_on_demand.py`](../../socialhome/global_server/routes/space_media_on_demand.py)

## Spec refs

§24.11 (inbound validation pipeline), §24.12 (WebRTC transport),
§25.8.21 (encryption-first), capability versioning
([`capabilities.md`](./capabilities.md)), DM media
([`dm-media.md`](./dm-media.md)).
