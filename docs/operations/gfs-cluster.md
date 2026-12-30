# Running a GFS as a cluster behind a load balancer

## When you need this

A GFS can run as several processes (nodes) on one shared `gfs.db` behind a
load balancer — the production `gfs.social-home.io` runs four Nomad
allocations behind Cloudflare and HAProxy (round-robin). Most GFS state is in
the shared database, and the cluster protocol (§24.10, `[cluster]`) carries
pushes to the node that holds a household's `/gfs/ws` socket
([protocol/discovery.md](../protocol/discovery.md), "Queued frames reach a
household on any cluster node" and the bullets after it).

One thing is not in the database on purpose: a **public-highlight viewing
session**. Its WebRTC signalling state and its relay byte pipe live in the
memory of the node that took the viewer's offer (or relay GET) — nothing is
shared between nodes and no highlight byte crosses nodes. The load balancer
must therefore send every later request of that session to the same node.
Without it, three viewers in four on a four-node cluster never see the
highlight.

## How a session names its node

Each node has a **route tag**: `[cluster] route_tag` in the config file, or
`GFS_CLUSTER_ROUTE_TAG` in the environment (an empty value counts as unset).
It is 1–64 characters of `A-Z a-z 0-9 -`, unique per node, and means nothing
outside your deployment — a Nomad allocation id is a good choice. An unusable
value is a startup error; a cluster node without one logs a WARNING at
startup.

Every session id and relay id the node mints is `<route_tag>.<32 hex>`. The
viewer and the author's household treat the id as opaque, exactly as before,
so neither needs an update — the pinned viewer and older households included.
The balancer reads the tag back from:

| Request | Where the id is |
|---|---|
| `GET /gfs/highlight_rtc/session/<id>` | last path segment |
| `POST /gfs/highlight_rtc/relay-stream/<id>` | last path segment |
| `POST /gfs/highlight_rtc/answer` | JSON body `session_id` |
| `POST /gfs/highlight_rtc/ice/viewer` | JSON body `session_id` |
| `POST /gfs/highlight_rtc/ice/author` | JSON body `session_id` |
| `PUT /gfs/media/serve/<ticket>` | last path segment (v_83, space media on demand) |
| `POST /gfs/media/serve/<ticket>/decline` | fourth path segment (v_83) |

The space media ticket works the same way: a reader's
`POST /gfs/media/{blob}/wanted` — which may land on **any** node — opens a
session in that node's memory, and the node asks a holder household (over
the cluster, wherever its socket is) to send the blob to
`/gfs/media/serve/<route_tag>.<32 hex>`. That upload must reach the node
holding the waiting reader.

Everything else — the offer and the relay GET that create a session, and
every other GFS route — keeps the normal balancing. The author's household
may hold its socket on any node: the offer, the viewer's ICE and the relay
request reach it through the cluster.

A request whose tag names no live node goes to the normal pool. The node it
reaches does not hold the session and answers `404`; the viewer then falls
back to the relay at once (a node restart or redeploy loses its sessions the
same way — they live for two minutes at most). A node that gets a request
for another node's session logs, at most once a minute:

```
gfs: N public-highlight request(s) for a session of another node reached this node (route tag '…') — the load balancer does not route by [cluster] route_tag …
```

That line means the balancer rules below are missing or wrong.

## HAProxy

HAProxy 2.4 or newer (`wait-for-body`, `json_query`). In the frontend, before
`default_backend`:

```haproxy
  acl hl_id_in_path path_reg ^/gfs/highlight_rtc/(session|relay-stream)/[^/]+$
  acl sm_ticket_in_path path_reg ^/gfs/media/serve/[^/]+(/decline)?$
  acl hl_id_in_body path /gfs/highlight_rtc/answer /gfs/highlight_rtc/ice/viewer /gfs/highlight_rtc/ice/author
  http-request set-var(txn.gfs_node) path,field(5,/),field(1,.) if hl_id_in_path
  http-request set-var(txn.gfs_node) path,field(5,/),field(1,.) if sm_ticket_in_path
  http-request wait-for-body time 2s if hl_id_in_body METH_POST
  http-request set-var(txn.gfs_node) req.body,json_query('$.session_id'),field(1,.) if hl_id_in_body METH_POST
  use_backend gfs_node_%[var(txn.gfs_node)] if { var(txn.gfs_node) -m found }
  default_backend gfs_app
```

and one backend per node, named `gfs_node_<route_tag>`, tracking the health
of the same server in the main pool:

```haproxy
backend gfs_node_<route_tag>
  server gfs-0 127.0.0.1:<port> track gfs_app/gfs-0
```

`use_backend` with a dynamic name falls through to `default_backend` when no
backend of that name exists, so an id without a tag (an older node during a
rolling upgrade) or with a stale one is balanced normally. `wait-for-body`
only buffers the three small signalling POSTs; their bodies are an SDP or one
ICE candidate. The gfs-deployment repository renders both parts from the
Nomad service registry (`route_tag = NOMAD_ALLOC_ID`, one backend per
`nomadService "gfs"` entry, keyed by its `AllocID`).

The space media serve upload is a body of up to 8 MiB: it is never buffered
by these rules (the ticket is in the path), only routed.

Other balancers need the same two things: route by the text before the first
`.` of the id in those seven places, and fall back to normal balancing when it
names no node. Without the serve rule, a holder's upload lands on another
node, which answers `404 unknown_ticket`; the reader then gets a clean miss
after its wait (one in N on an N-node cluster still works).

## Space media cache on a shared data dir

The space media cache (`[space_media]`, [protocol/discovery.md](../protocol/discovery.md#space-media-cache-on-a-gfs-capability-space_media))
keeps encrypted blobs as files under `<data_dir>/space_media/` (not under the public `media/` branding dir) and their
rows in the shared `gfs.db`, so every node must mount the **same** data dir:
whichever node took an upload, any node serves the fetch. Size
`max_bytes` (default 5 GiB) to the disk that volume has — it is a cache, so
the owner holding the most bytes — a household across all its spaces, or
for channel blobs the uploader's network prefix (/48, IPv4 /24) — loses its own least recently
fetched blobs first when it is full — never one global order and never per
scope, so one household can't flush the others with many spaces (and a space or channel past `space_max_bytes` evicts
its own least recently fetched). One client address uploads at most
`ip_bytes_per_hour` (1 GiB) an hour across every scope, counted cluster-wide
in `gfs.db`. A private space's channel takes media while a member household
holds a seat in it. And
nothing lives past `ttl_seconds` (3 days). Behind Cloudflare a fetch (`GET /gfs/media/{blob}`) is
`Cache-Control: public, max-age=3600, immutable`, so the edge absorbs
repeated reads; a miss is `no-store`. Set `max_bytes = 0` (or
`GFS_SPACE_MEDIA_MAX_BYTES=0`) to turn the cache off — uploads then answer
`503 space_media_disabled` and it is no longer advertised in `/gfs/info`.
Concurrent uploads on several nodes may briefly hold the total above
`max_bytes` by the uploads other nodes have in flight — at most
(nodes − 1) × 8 MiB, each node making room one upload at a time; leave that
much disk headroom. The upload rate holds exactly (reserved in the shared
database). One node at a time (a lease row in `gfs.db`) runs the hourly
orphan sweep: it walks the next 100 000 entries of the shared directory —
resuming where the last run stopped — and removes files left without a row
(a crash mid-upload) and stale `.part` files older than 10 minutes. Every
node's sweep also removes stale `.part` files under `media/moments/` (a page
of that directory per run, the same code). The admin overview (`GET /admin/api/overview`,
`space_media`) shows the blobs and bytes held and this node's evictions and
quota refusals — in the admin portal, the **Media cache** card on Overview:
used of `max_bytes` with a bar, the number of pictures and files, the TTL,
and this node's evictions and refusals since it started (or "Turned off"
while `max_bytes = 0`). Each node counts its own; reload against another
node to see its counters.

### Missed pictures on request (v_83)

When a reader views a picture the cache no longer holds, it asks
(`POST /gfs/media/{blob}/wanted`) and the GFS asks one household that holds
the file to send it again — streamed to the waiting reader(s) and not kept,
or re-uploaded into the cache when the content is fresh or asked for
repeatedly ([protocol/discovery.md](../protocol/discovery.md#space-media-on-demand-v_83)).
The `wanted` request can land on any node; the holder's upload is routed
to the node that took it by the ticket's route tag (the HAProxy rule
above). What a blob needs across nodes — when it was stored, how often it
was asked, the one re-upload claim — is in `gfs.db`
(`gfs_space_media_demand`), so a blob is re-uploaded once per
`coalesce_seconds` cluster-wide; streams are per node (at most one per node
per window), held in memory only. All keys go in `[space_media]`, each
with an env override `GFS_SPACE_MEDIA_<KEY>` (upper case):

| Key | Default | |
|---|---|---|
| `on_demand` | `true` | Turn the whole thing off (`false`): every `wanted` is a `404` and `/gfs/info` stops advertising it. |
| `fresh_seconds` | `604800` (7 days) | Content stored here at most this long ago goes back into the cache. |
| `cache_after_requests` | `3` | Requests within `request_window_seconds` that earn a re-upload, however full the cache. |
| `request_window_seconds` | `3600` | The window for that count. |
| `coalesce_seconds` | `60` | One re-upload per blob per window; a delivered stream stays joinable this long; one the holder could not serve (not an unusable hint) is not asked again on that node this long. |
| `full_percent` | `95` | Above this share of `max_bytes`, only repeatedly asked content is cached. |
| `stream_wait_seconds` | `25` | The longest a reader waits for a holder (1–60). |
| `max_streams` | `16` | Holder sessions per node (each ≤ 8 MiB in memory). |
| `scope_max_streams` | `4` | Holder sessions per space or channel per node. |
| `scope_stream_bytes_per_hour` | `536870912` (512 MiB) | Bytes one space or channel may stream an hour, cluster-wide; one reader network prefix may use at most 1/8 of it (64 MiB by default). |
| `prefix_wanted_per_hour` | `240` | Holder requests one reader network prefix (/48, IPv4 /24) may trigger an hour, cluster-wide. |

Memory: at most `max_streams` × 8 MiB (128 MiB by default) per node for
sessions in flight — a session a slow reader is still being written from
counts too, and a reader that stops reading is cut off; a holder must
deliver within 120 s. The **Media cache** card on Overview adds this node's
holder requests, streams served (and bytes), re-uploads, declines and
requests nobody could serve ("Not found"), or says the feature is off.

## Envelope relay media frames (v_87)

`POST /gfs/envelope` also takes binary media frames (`\x00SHR`, up to
**528 KiB**, see [gfs-relay.md](../protocol/gfs-relay.md#binary-media-frames-v_87)).
Their caps live in `[envelope_relay]`, each with a `GFS_ENVELOPE_RELAY_<KEY>`
env override:

```toml
[envelope_relay]
media = true                                # carry them; false drops the envelope_media capability
media_ip_bytes_per_minute = 67108864        # 64 MiB per client address, per node (429 past it)
media_queue_bytes_per_recipient = 16777216  # 16 MiB queued for one offline household (tail-drop)
media_queue_ttl_seconds = 3600              # 1 h
media_queue_max_total_bytes = 1073741824    # 1 GiB queued for everyone (tail-drop)
media_max_inflight_bytes = 67108864         # 64 MiB held in memory between answer and push
```

The queue is the shared `gfs_media_queue` table (GFS migration 0028), so a
frame posted to one node for a household connected to another is drained by
that node on the `NODE_DRAIN_HINT` (ids only — the bytes never cross the
cluster link, so the 768 KiB `relays` cap does not apply).

**Per-node budgets multiply.** The byte budget and the in-flight bound are
counted in each node's memory. Behind the round-robin balancer one client
address spreads over every node, so with 4 allocs it gets about
**4 × 64 MiB ≈ 256 MiB of media a minute**, and the cluster can hold about
**4 × 64 MiB ≈ 256 MiB of media in flight** (each node its own 64 MiB). The
queue caps (16 MiB per recipient, 1 GiB total) are in the shared database
and hold cluster-wide. Size `media_ip_bytes_per_minute` and
`media_max_inflight_bytes` per node with that in mind.

**Residual (documented, accepted):** the 1 GiB server-wide media queue is
shared by every offline recipient, so an anonymous sender that knows many
instance ids can fill it (tail-drop) and further media for OFFLINE
households is dropped until rows expire (1 h, swept on every insert). Live
recipients are unaffected — a frame for a connected household is pushed,
never queued — and so are the control envelopes (their own table and caps).
No per-sender share: the queue would have to store a sender address next to
the recipient, which the GFS must never keep. A dropped frame heals on the
reader's next view (see [gfs-relay.md](../protocol/gfs-relay.md#binary-media-frames-v_87)).

**Proxy body limits.** Every front end must let a 528 KiB request body
through on `/gfs/envelope`. HAProxy has no request body limit by default and
does not buffer it unless a rule asks (`wait-for-body` is only on the three
signalling POSTs above), so the stock config is fine; nginx defaults to
`client_max_body_size 1m` (fine), and Cloudflare's 100 MB default upload limit
(Free / Pro) is far above it. A front end set below 528 KiB answers 413, and a
household then cannot send media frames through that server.

## Channel rings (v_97)

Every opaque channel keeps ONE ring of its recent encrypted items in the
shared database (`gfs_channel_ring`, GFS migration 0034): watching
households get items live, the others fetch on open (see
[space items](../protocol/space-items.md#the-channel-ring-gfs-capability-channel_ring)).
The bounds live in `[channel_ring]`, each with a `GFS_CHANNEL_RING_<KEY>`
env override. The defaults are sized for an ACTIVE space of 10 000 seats;
the effective values are advertised in the signed `/gfs/info`
`channel_ring` block, so households see the real numbers:

```toml
[channel_ring]
max_bytes = 268435456           # 256 MiB per channel (oldest dropped past it)
max_items = 131072              # items per channel
durable_ttl_seconds = 86400     # 24 h (1800 – 86400; households refuse older items)
ephemeral_ttl_seconds = 900     # 15 min, live location pins (60 – 900, ≤ the durable age)
server_max_bytes = 8589934592   # 8 GiB for every ring together (≥ max_bytes; biggest rings trimmed first)
```

`max_bytes` takes 60 MiB – 4 GiB (a ring holds at least 15 minutes of a
channel at its 4 MiB a minute). A value out of bounds, an unknown key
(a typo never silently keeps the default), an ephemeral age above the
durable one, or a server cap below one ring refuses to start, naming the
key. The ring is shared by every node (one SQLite file), so these bounds
hold cluster-wide; size `server_max_bytes` to the disk under `data_dir`.
The lower bounds keep a ring longer than two 15-minute heads pings: a
smaller one would make every seat that only pulls hear `channel_gap` on
each ping and run a catch-up from the space's hosts.

## Anonymous mailboxes (GFS redesign PR 1)

A GFS with mailboxes on (the default) advertises `envelope_mailbox` in its
signed `/gfs/info` and serves two anonymous routes (see
[gfs-relay.md](../protocol/gfs-relay.md#anonymous-mailboxes-gfs-redesign-pr-1)):
`POST /gfs/mailbox/register` and the claim socket `GET /gfs/mailbox/ws`.
With them comes the signed capability `mailbox_tickets` and the identified
route `POST /gfs/mailbox/tickets`: a registered household fetches a daily
batch of anonymous Privacy Pass tickets, and every NEW mailbox spends one
([gfs-relay.md](../protocol/gfs-relay.md#mailbox-registration-tickets)).
The keys live in `[envelope_relay]`, each with a `GFS_ENVELOPE_RELAY_<KEY>`
env override:

```toml
[envelope_relay]
mailboxes = true            # serve them; false drops the routes (404) and the capability
mailbox_max_per_ip = 200            # NEW mailboxes per address per UTC day (/64; ×16 per /56, ×256 per /48) — a backstop
mailbox_tickets_per_day = 50        # registration tickets per registered household per UTC day (shared table)
mailbox_ticket_epoch_days = 30      # one ticket issuer key per epoch; its tickets redeem for one more epoch
mailbox_max_sockets_per_ip = 512    # open claim sockets per address (/64; ×16 /56, ×256 /48)
mailbox_idle_days = 30              # last claim (or registration) this many days ago → dropped
mailbox_queue_max_per_recipient = 2000        # queued envelopes for one offline mailbox (one per household, all its spaces)
mailbox_queue_bytes_per_recipient = 33554432  # 32 MiB
mailbox_queue_max_total_bytes = 268435456     # 256 MiB for ALL mailboxes, then tail-drop …
mailbox_queue_ceiling_bytes = 1073741824      # … except a mailbox under its reserve (< 20 envelopes, < 64 KiB), up to 1 GiB
mailbox_media_queue_bytes_per_recipient = 16777216  # 16 MiB of media for one mailbox
mailbox_media_queue_max_total_bytes = 268435456     # 256 MiB of media for ALL mailboxes (tail-drop)
```

`mailbox_max_new_per_day` is **gone** (a leftover key or
`GFS_ENVELOPE_RELAY_MAILBOX_MAX_NEW_PER_DAY` is ignored — delete it): ~100 addresses could burn the
server-wide 20 000 and block every new space join for a day. The bound on
mailboxes is now `mailbox_tickets_per_day` × the registered households —
who may register a household stays your gate (pairing tokens, open
sign-up). Env form: `GFS_ENVELOPE_RELAY_MAILBOX_TICKETS_PER_DAY`,
`GFS_ENVELOPE_RELAY_MAILBOX_TICKET_EPOCH_DAYS`.

**Open sign-up multiplies it.** With `auto_accept_clients = true` (the
default) every self-registered household is `active` at once and gets
`mailbox_tickets_per_day` tickets a day, so sybil *households* — and their
mailboxes — are limited only by the registration limits (pair tokens, the
per-address `/gfs/register` and sign-up rate limits) and the per-address
mailbox backstop (`mailbox_max_per_ip`). On a public GFS that worries you,
set `auto_accept_clients = false` and approve households in the admin UI, or
lower `mailbox_tickets_per_day`; a household you suspend stops getting
tickets at once.

**Small GFS, small anonymity set.** A ticket hides its household among the
households that fetched under the same issuer key in that epoch. Keep
`mailbox_ticket_epoch_days` long (30; households refuse below 7) — a
shorter epoch makes that set smaller.

**Tickets across nodes.** The issuer key (`gfs_ticket_issuer_keys`, one
RSA-2048 key per epoch, made by the first node that needs it), the
per-household daily count (`gfs_ticket_issuance`) and the spent-ticket set
(`gfs_spent_tickets`) all live in the shared database, so a ticket issued
by node A redeems on node B, and a ticket spent on one node is refused
(`409 ticket_spent`) on every other. The issuer **private key is stored
unencrypted in the database** (PKCS#8): the GFS has no key-encryption key
to wrap it under — the identity seed is itself a plain file, and an
approved-key cluster shares no secret at all. Back it up with the database
and protect the database like the identity seed. Losing it costs only a
refetch (households get `403 stale_ticket_key` and fetch new tickets).
Leaking it is an **abuse** risk only — the holder can mint mailboxes until
the epoch's key retires (two epochs at most) — with **no privacy impact**:
the key signs blinded messages, so it can't tie a ticket to a household. The maintenance loop prunes
retired keys, past days' counts and spent nonces of retired keys.

Mailbox frames live in a pool of their own: they never count against, and
never evict, households' queued envelopes (1 GiB total, tail-drop with the
same reserve up to 2 GiB) or media
(`media_queue_max_total_bytes`). Worst-case queue disk ≈ 2.75 GiB whatever
the number of minted ids (see
[gfs-relay.md](../protocol/gfs-relay.md#anonymous-mailboxes-gfs-redesign-pr-1)).

The per-address caps and the 30 / min register limit (120 / min claim
sockets, 30 / min ticket requests) count in each node's memory — the caps in salted count-min sketches
that keep no address at all — and are divided over the live nodes like the
other anonymous limits (below). The address is never written to the
database or logged next to a mailbox id.

**Per-alloc public ids.** A registration and a claim are bound to the GFS id
the household pinned. A node accepts its own id, its `instance_id_aliases`
and the ids its shared-key siblings report in their HELLO / heartbeat, so
a cluster whose allocs still serve `gfs-N` ids works (register via one
alloc, claim on another). Every node also writes its own id and its
siblings' ids to the shared `gfs_known_gfs_ids` table and accepts any id
seen there in the last 90 days, so a household pinned to an alloc that
has since gone keeps claiming. **Retiring a node or changing an id still
needs `instance_id_aliases`** on the remaining nodes: the table only knows
ids that were live while this release ran, and `/gfs/info` / the rest of
the protocol rely on the aliases — the gfs-cluster demo checks it (step 3k). A
freshly started alloc learns a sibling's id from that sibling's first
HELLO / heartbeat (≤ 30 s); until then a claim bound to it is refused like a
wrong key and the household retries. Still
move every alloc to one `instance_id` (the cluster logs an ERROR until
then).

**No sticky routing needed.** The registrations (`gfs_mailboxes`) and the
queued frames (`gfs_envelope_queue` / `gfs_media_queue`, keyed by the
mailbox id) are in the shared database, and a frame posted to one node for a
mailbox whose claim socket another node holds is drained by that node on the
`NODE_DRAIN_HINT` (it carries mailbox ids like instance ids). So both routes
can be round-robined like `/gfs/ws`.

**What `gfs-deployment` needs** (no change in this repo; open it there):

- **Routes.** Send `/gfs/mailbox/register` (POST, ≤ 2 KiB body),
  `/gfs/mailbox/tickets` (POST, ≤ 32 KiB body) and
  `/gfs/mailbox/ws` (GET + `Upgrade: websocket`) to the GFS backend like
  `/gfs/envelope` and `/gfs/ws` — if the frontend lists paths explicitly,
  add all three. The WebSocket route needs the same `timeout tunnel` as `/gfs/ws`
  (the GFS pings every 30 s, inside Cloudflare's 100 s idle timeout, so an
  idle claim socket stays up through both).
- **Connections and file descriptors.** Every household reached through the
  GFS holds one extra socket **per space** it is reached for (one mailbox per
  socket, by design), on top of its `/gfs/ws`. Size HAProxy `maxconn`
  (frontend and per-server) and each Nomad alloc's `nofile` ulimit for
  `households × (1 + spaces reached via this GFS)`; e.g. 2 000 households in
  5 such spaces each is ~12 000 sockets (~3 000 per alloc on 4 allocs, plus
  the same again on HAProxy, which holds both sides). Raise
  `ulimit -n` / Nomad `config { ulimit { nofile = "65536:65536" } }` and
  `maxconn` accordingly.
- **Cloudflare.** WebSockets on (already needed for `/gfs/ws`); no rule
  change.

**Rolling upgrade.** A node older than this release has no mailbox routes
(`404`) and drops an envelope addressed to a mailbox id as "unknown
recipient" (the same uniform `202`). Households use mailboxes only from
redesign PR 2 on, and only where `/gfs/info` signs `envelope_mailbox`, so
upgrade every node before rolling out a household release that uses them.

## HTTP server settings (`[http]`)

The optional `[http]` table tunes the GFS's HTTP server (wirehawk). Every
key is optional; an absent table or key gives the default
shown below. It is file-only: no `GFS_HTTP_*`
environment variables.

```toml
[http]
max_connections = 10000         # open connections; 0 = unlimited
max_connections_per_client = 0  # open connections per client address; 0 = off
max_websockets = 0              # open WebSockets of all clients together; 0 = off
backlog = 1024                  # listen queue
io_threads = 0                  # native I/O threads; 0 = automatic (up to 4)
file_threads = 4                # threads sending static files
keepalive_timeout = 75          # idle keep-alive connection, seconds
request_header_timeout = 30     # to send the request headers, seconds
body_read_timeout = 60          # no request-body byte for this long, seconds
write_timeout = 60              # no response byte written for this long, seconds
shutdown_grace = 5              # for in-flight requests on stop, seconds
http2 = true                    # HTTP/2 (h2c prior knowledge on a plain listener)
http2_max_concurrent_streams = 32
access_log = true               # one redacted line per request
```

A value out of its bounds, of the wrong type (a string, a bool for a
number, `nan`, `inf`) or an unknown key stops startup with an error that
names `[http]` and the key; nothing is clamped. Timeouts take a TOML
integer or float.

| Key | Bounds | Why these bounds |
|---|---|---|
| `max_connections` | 0, or 64 – 1 000 000 | Every connected household holds a WebSocket open, so this caps households as well as visitors. Below 64 a handful of households, the admin page and cluster peers fill it; above a million is past Linux's default per-process file limit (`nr_open`). Past the cap a new connection is closed as soon as it is accepted. |
| `max_connections_per_client` | 0, or 16 – 1 000 000 | Off by default; see [below](#connections-per-client). Below 16, one browser and one household at the same address could already fill it. |
| `max_websockets` | 0, or 64 – 1 000 000 | Off by default. Households hold their WebSockets open all day, so they can use up `max_connections` and leave none for the public pages and the admin page. Set it about 10 % below `max_connections` to keep some free. One more gets a 503 with `Retry-After` before its credentials are checked, and the household tries again later. With several cluster nodes each one counts for itself. |
| `backlog` | 16 – 65 535 | The kernel also caps it at `net.core.somaxconn`; 65 535 is that setting's historical ceiling. |
| `io_threads` | 0 – 64 | The most threads that do the network work; 0 picks min(4, CPUs). Leave it at 0, see [below](#io-threads). |
| `file_threads` | 1 – 64 | Static files (admin UI, public page assets) are small; wirehawk needs at least one. |
| `keepalive_timeout` | 1 – 3600 s | 0 would close every connection after one request. An hour is long enough for any client that means to come back. |
| `request_header_timeout` | 1 – 300 s | The slow-headers (slowloris) guard: under a second fails slow mobile links, over five minutes protects nothing. |
| `body_read_timeout` | 1 – 3600 s | An idle timeout (no byte for that long). In all, a body has 5 minutes to arrive, or this value if it is longer; space media and highlight relay streams have no such total. The routes' own progress windows (space media: 64 KiB per 5 s) still apply on top. |
| `write_timeout` | 1 – 3600 s | Idle, like the body read: a highlight relay stream that keeps moving is never cut. |
| `shutdown_grace` | 0 – 600 s | 0 stops at once. Keep it **below the container's stop timeout** (Docker's default is 10 s, `docker stop -t` / `stop_grace_period` raise it) with a few seconds to spare: the database is closed after the grace, and a killed container skips that. |
| `http2_max_concurrent_streams` | 1 – 1024 | At least one stream; past 1024 one connection could hold more requests than a household ever needs. The default is 32, below wirehawk's 128: each stream may hold a body of up to the route's cap before any handler runs, so this bounds what one connection can make the server buffer. |

`max_connections` only helps if the process may open that many files: set
the file descriptor limit high enough (`ulimit -n`, Docker's
`--ulimit nofile=…`, systemd's `LimitNOFILE=`), with room for the database
and outbound connections.

### I/O threads

`io_threads` is a maximum. On Linux the GFS starts with two (one on a machine
with two CPUs or fewer), adds one when they are busy and Python isn't, takes it
away again when the load falls, and never uses more than the machine has CPUs.
The automatic maximum of 4 is enough for any network a GFS usually has.
Measured over HTTPS on a 16-thread development machine, clients on the same
machine, a few seconds each, so read it as an order of magnitude:

| At most … I/O threads | 1 | 4 | 12 |
|---|---|---|---|
| Messages to 2 100 open WebSockets, 3 KB each | 84 000/s | 143 000/s | 132 000/s |
| New TLS connections | 5 900/s | 11 700/s | 11 500/s |
| Downloads of 1 MiB | 2.4 GB/s | 9.7 GB/s | 8.2 GB/s |

Messages to households are limited by Python's one thread: with a maximum of 4
or of 12, only two I/O threads were in use. If that is what holds a GFS up,
more I/O threads don't help; [add a node](#when-you-need-this). Downloads are
limited by the network: one I/O thread already sends more than 10 Gbit/s. So a
higher value is only for large files over a faster network than that. Set
`io_threads` yourself where a container has a CPU quota (`docker --cpus`),
which the GFS doesn't see.

### Connections per client

`max_connections` is one limit for everybody, so a single client could use
it up. **When the GFS faces the internet itself** (`[tls]`, no reverse
proxy), also limit each client:

```toml
[http]
max_connections_per_client = 200
```

It counts the open connections of one IPv4 address or one IPv6 `/64`, TCP
and HTTP/3 together, and closes one more before its TLS handshake. Nothing
is logged for it. Before you pick a lower value:

- **Many people can share one address.** All households and visitors behind
  one NAT count together, and with a provider's CGNAT that can be hundreds
  of customers.
- **Every connected household holds connections open all the time**: its
  `/gfs/ws` WebSocket, usually a mailbox claim socket (`/gfs/mailbox/ws`),
  and a few more for its requests. Browsers add up to six each over HTTP/1.1.
  Households that find no free connection keep retrying, so for them the GFS
  is down.
- `[envelope_relay] mailbox_max_sockets_per_ip` (512) is a limit of its own;
  the lower of the two is what counts.
- **Look at the addresses in the access log first.** Behind a NAT that hides
  them, such as Docker's userland proxy (see *Client addresses*
  [below](#running-without-a-reverse-proxy-tls)), all those visitors share the
  gateway's address and so the one limit.

**Behind a reverse proxy, limit connections in the proxy.** All of them come
from its address here, so loopback and every network in
`[server] trusted_proxies` have no per-client limit. A proxy on a public
address that is not in that list would be limited like one client. With
several cluster nodes each one counts for itself.

`access_log = false` only turns the log off; when on, the redacting
formatter (invite, share and revoke tokens never reach the log) is always
used.

Not configurable, on purpose:

- **Worker processes.** The WebSocket registries, rate limiters, relay
  sessions and public-highlight sessions live in the memory of one
  process; a second process would split them. Scale out with `[cluster]`
  (this page).
- **The request body cap.** The protocol and the per-route limits define
  it (1 MiB by default, more on the routes that need it).
- **Debug tracebacks, the error / security headers and the JSON codec.**
- **Ciphers and client certificates.** TLS and HTTP/3 have their own
  `[tls]` table (below): the certificate, the minimum version and HTTP/3
  only.
- **Response compression.** Pages that carry secrets (invite and pairing
  tokens) would be open to BREACH-style attacks.

## Running without a reverse proxy (`[tls]`)

Behind a reverse proxy (the usual setup) the proxy terminates TLS and the
GFS speaks plain HTTP: leave `[tls]` out. Without one, the GFS can serve
HTTPS itself, and HTTP/3 too:

```toml
[server]
base_url = "https://gfs.example.org"   # must be https:// with [tls]
port = 443

[tls]
cert_file = "/var/lib/sh-gfs/tls/fullchain.pem"   # PEM, full chain, leaf first
key_file = "/var/lib/sh-gfs/tls/privkey.pem"      # PEM, unencrypted
min_version = "1.2"                                # or "1.3"
http3 = true                                       # also QUIC on 443/udp
```

- **Both files are required.** A table with one of them, `http3 = true`
  without them, a missing or unreadable file, a file that holds no PEM
  certificate or key, an encrypted key, or a key that does not match the
  first certificate stops startup with an error naming the file. The GFS
  never falls back to plain HTTP and never logs key material. A relative
  path is relative to the working directory, like `data_dir`.
- **File permissions.** The image runs as `gfsuser` (uid and gid 10001).
  Mount the files read-only and make the key readable by that user only,
  for example `chown 10001:10001 privkey.pem && chmod 600 privkey.pem`
  on the host.
- **Ports.** Publish the port for TCP and, with `http3`, for UDP:
  `docker run -p 443:443/tcp -p 443:443/udp …` with `[server] port = 443`.
  The image `EXPOSE`s `8765/tcp` and `8765/udp` for the default port. In
  a container `gfsuser` may bind ports below 1024: Docker sets
  `net.ipv4.ip_unprivileged_port_start=0` in a container's network
  namespace (checked with Docker 29: uid 10001 bound 443/tcp and 443/udp).
  On a host without Docker, a non-root server needs
  `CAP_NET_BIND_SERVICE` (systemd `AmbientCapabilities=`) or that sysctl.
- **HTTP/3 port.** The server advertises HTTP/3 (`Alt-Svc: h3=":<port>"`)
  on the port it listens on. If a container or firewall publishes another
  one, name it, or browsers never find HTTP/3 and stay on HTTP/2:

  ```toml
  # docker run -p 443:8765/tcp -p 443:8765/udp …
  [tls]
  http3 = true
  alt_svc_port = 443      # 1 – 65535; the published UDP port
  ```

  Without `http3 = true` the key stops startup. When the advertised port is
  not the one in `base_url` (443 when it names none), the GFS logs a WARNING
  at startup.
- **Client addresses.** With `[tls]`, `trusted_proxies` defaults to
  empty: no `X-Forwarded-For` is believed, because a visitor can reach
  the GFS from a private address and would otherwise spoof its address
  past the rate limits. Docker's port publishing can do exactly that: a
  connection through Docker's userland proxy arrives from the bridge
  network's gateway (checked: a connection from the host to a published
  port showed `172.18.0.1`), so every such visitor shares one rate-limit
  bucket. Host networking (`--network host`) avoids the NAT and the GFS
  sees the real peer. A `trusted_proxies` set in the file or by
  `GFS_TRUSTED_PROXIES` always wins (TLS re-encrypted behind a proxy is a
  valid setup); with `[tls]`, a list that names a private or loopback
  network logs a WARNING at startup. The example config from `--init`
  leaves `trusted_proxies` commented out for this reason: unset, it is
  the private ranges without `[tls]` and empty with it.
- **Renewal.** Replace both files, then send the GFS a SIGHUP: see
  [below](#renewing-the-certificate). No restart is needed.

### Renewing the certificate

On **SIGHUP** the GFS reads `cert_file` and `key_file` again and uses them
for new connections, over HTTP/3 too. Open connections carry on, so no
household drops its WebSocket. The log says how it went:

- `reloaded the TLS certificates` (INFO).
- `TLS reload failed, keeping the current certificates: …` (ERROR): a file is
  missing, unreadable or encrypted, or the key does not match. The old
  certificate stays in use until a later SIGHUP succeeds, but a restart with
  these files fails.

Without `[tls]` there is nothing to reload: the GFS only logs that. SIGHUP
never stops a running server; use SIGTERM or SIGINT. Only the files are read
again: a changed `global_server.toml` still needs a restart.

Let the ACME client's deploy hook copy the files and send the signal. certbot
keeps its own copies readable by root only, so give the GFS user copies:

```sh
#!/bin/sh
# /etc/letsencrypt/renewal-hooks/deploy/gfs.sh (executable)
set -e
dir=/srv/gfs/tls    # on the host; mounted into the container as a directory
install -o 10001 -g 10001 -m 644 "$RENEWED_LINEAGE/fullchain.pem" "$dir/fullchain.pem"
install -o 10001 -g 10001 -m 600 "$RENEWED_LINEAGE/privkey.pem" "$dir/privkey.pem"
docker kill --signal=HUP gfs
```

- **Docker:** mount the directory (`-v /srv/gfs/tls:/var/lib/sh-gfs/tls:ro`),
  not the two files: a mounted file stays the old one when the hook replaces
  it. `docker kill --signal=HUP` only sends the signal, it does not stop the
  container.
- **systemd:** put `ExecReload=/bin/kill -HUP $MAINPID` in the unit and end
  the hook with `systemctl reload <unit>`; use the service's own user in
  `install`.
- **Cluster:** every node reads its own files and needs its own signal.

Not included: a second plain-HTTP listener, an HTTP → HTTPS redirect,
HSTS and ACME (certificate issuance). Use an ACME client (certbot, lego,
acme.sh) that writes the PEM files, or a reverse proxy.

## Client addresses behind a CDN

Every per-client limit keys on the address the GFS resolves for a request
(`[server] trusted_proxies`; see *Which IP a GFS limiter counts* in
[`docs/api.md`](../api.md)): the TCP peer, or — when the peer is a trusted
proxy — the **last** `X-Forwarded-For` entry. Two things break that behind
Cloudflare:

- Cloudflare *appends* the visitor's address, and a proxy that appends too
  (`option forwardfor` in HAProxy, `proxy_add_x_forwarded_for` in nginx)
  leaves a Cloudflare edge address in the last place. Every visitor that
  edge serves then shares one budget, and the busiest minute 429s them all.
- An appended header keeps whatever the client sent first, so a client
  that reaches the proxy directly could pick its own address.

An entry is an address, with or without a port (`203.0.113.7`,
`203.0.113.7:51234`, `[2001:db8::1]:51234`). Anything else makes all the
proxy's clients share one budget, the proxy's.

The fix is to have the proxy **set** a single `X-Forwarded-For`: the TCP
peer, or `CF-Connecting-IP` when — and only when — the peer is one of
Cloudflare's addresses. Then list only that proxy in `trusted_proxies`.
This is what the official deployment does (gfs-deployment
`nomad/jobs/loadbalancer.nomad.hcl`).

HAProxy (`cloudflare-ips.lst` holds the ranges from
<https://www.cloudflare.com/ips-v4> and <https://www.cloudflare.com/ips-v6>,
one per line — refresh it when Cloudflare changes them):

```haproxy
frontend gfs_http
  bind *:80
  # No `option forwardfor`: it adds a second header line instead of
  # replacing the client's.
  acl from_cloudflare src -f /etc/haproxy/cloudflare-ips.lst
  acl has_cf_ip req.hdr(CF-Connecting-IP) -m found
  # Baseline: the peer we actually see. set-header replaces every
  # X-Forwarded-For the caller sent.
  http-request set-header X-Forwarded-For %[src]
  # Behind Cloudflare the client is the address Cloudflare saw.
  http-request set-header X-Forwarded-For %[req.hdr(CF-Connecting-IP)] if from_cloudflare has_cf_ip
  # A CF-Connecting-IP from anyone else is forged.
  http-request del-header CF-Connecting-IP if !from_cloudflare
  default_backend gfs_app
```

nginx (`ngx_http_realip_module`): `real_ip_header` is read only from peers
in `set_real_ip_from`, and `$remote_addr` becomes that address — so send it
as the one hop, never `$proxy_add_x_forwarded_for`:

```nginx
# One line per Cloudflare range (ips-v4 + ips-v6).
set_real_ip_from 173.245.48.0/20;
set_real_ip_from 2400:cb00::/32;
# …the rest of the ranges…
real_ip_header CF-Connecting-IP;
real_ip_recursive off;

server {
    listen 80;
    location / {
        proxy_pass http://gfs_backend;
        proxy_set_header X-Forwarded-For $remote_addr;   # set, not append
        proxy_set_header CF-Connecting-IP "";            # don't pass it on
        proxy_set_header Host $host;
    }
}
```

Pass `Host` on as it came. The GFS compares it with the page's address to
refuse admin requests that other sites' pages send; with another `Host`, a
browser on a plain HTTP address other than `base_url` gets a `403` at the
admin login.

Behind a **Cloudflare Tunnel** (`cloudflared`) the TCP peer is the local
tunnel process, not a Cloudflare edge address, so the range check above
never matches. Trust `CF-Connecting-IP` from the tunnel's own address
instead (in HAProxy, `acl from_cloudflare src 127.0.0.1` when `cloudflared`
runs on the same host; in nginx, `set_real_ip_from 127.0.0.1;`), and make
sure nothing but the tunnel can reach that listener.

and in `global_server.toml`, only the proxy itself:

```toml
[server]
trusted_proxies = ["127.0.0.1/32"]   # the HAProxy / nginx address, nothing else
```

**Check it.** A GFS that counts one client address for more than half of
at least 600 requests in five minutes logs, at most once an hour:

```
GFS: one client address (162.158.…) made 540 of the last 600 requests (90%) in 5 min — if that is your proxy or CDN, every visitor shares one rate-limit budget. …
```

If the address is a Cloudflare edge or your own proxy, the recipe above is
missing. A real heavy client (one big household) can trip it too; then it
names a household's address and the setup is fine.

## Rate limits across nodes

The anonymous per-IP limits on the public pages, the highlight offer /
relay entry points, `/gfs/highlights/ice-servers` and the space media
`wanted` requests (60 / min) and the mailbox register / claim limits count in each node's
memory, so each node allows its share — the limit divided by the live
nodes, rounded up (`public.node_share`). Behind round-robin, a client gets
about one budget across the cluster. When a node goes away its peers mark
it offline after three missed heartbeats and the share grows back.
Before the first heartbeat round after a start, a node counts only itself.

## Rollout

Both orders are safe; this one never routes a tagged id nowhere:

1. Deploy the GFS version with route tags, setting `route_tag` on every node.
   Until the balancer routes by tag, sessions behave as before.
2. Deploy the balancer rules. From then on every session sticks to its node.

Doing the balancer first is also fine: ids without a tag match no per-node
backend and are balanced as before.

## Check it

`python .claude/skills/federation-demo/harness.py gfs-cluster` runs three
nodes on one database behind a balancer and plays a highlight link through
it (step 3g) — with the real HAProxy rules above when `GFS_DEMO_HAPROXY`
names an `haproxy` binary, otherwise with an in-process stand-in that applies
the same rules.

On a live cluster, open a public highlight link a few times: every attempt
should play, and no node should log the misroute WARNING above.

## Cost

Per viewing session, at most: the offer (an SDP, ~2–6 KiB), up to 32 viewer
ICE candidates (~300 bytes each) and one relay request (~400 bytes) forwarded
once to each other node, riding the coalesced `NODE_DRAIN_HINT` frames (at
most one per peer every 1.5 s, however many sessions). Nothing is forwarded
when the author's socket is on the node that took the request. No highlight
byte crosses nodes: the relay upload goes to the node holding the viewer's
GET.
