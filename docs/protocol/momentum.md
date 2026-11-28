# Momentum

Household-broadcast posts pillar — a *moment* is a one-shot post
(text + optional image / ≤ 15-second video) that fans out to every
paired peer **and their paired peers, up to 3 hops** by default (1–5,
the author's reach, v_96). Replies are themselves moments and carry a ``parent_moment_id`` that pins them
to a thread root.

## Scope

- **HFS**: full participant. Authors post moments, peers receive and
  re-broadcast through a hop-counted relay (at most ``MOMENT_MAX_HOPS`` = 5,
  bounded by the signed reach).
- **GFS**: uninvolved. Moments are personal-scope.

## Event types

`MOMENT_CREATED`, `MOMENT_DELETED`, `MOMENT_REACTED`,
`MOMENT_REACTION_REMOVED`, `MOMENT_REACTION_ROUTED` (v_67 — a reaction
carried back to an author further away, [below](#routed-reactions-v_67)),
`MOMENT_REACTIONS_COUNTED` (v_69 — the author household's reaction totals,
[below](#reaction-totals-v_69)).

Plaintext fields on every envelope: `event_type`, `from_instance`,
`to_instance`, `moment_id`, `origin_instance_id`, `hop_count`. Routing
data only — everything else (`content`, `media_url`, `media_type`,
`duration_ms`, `parent_moment_id`, `expires_at`, `author_user_id`,
`reactor_user_id`, `emoji`, the v_35 origin signature
`origin_identity_pk` / `origin_sig` / `origin_sig_suite`, the v_38
`no_relay` and v_96 `reach` marks (signed, on creates and deletes —
[Reach](#reach--how-far-a-persons-moments-go-v_96)), and the v_67
`origin_keywrap_*` fields and return tokens `rt` / `rt_suite`) lives inside
the encrypted payload (§25.8.21). No new event type carries the reach: a
v_96 household's `INSTANCE_CAPABILITIES_UPDATED` adds one field,
`moment_look_hops` (how far its people look, said as at least 3), to its
directly paired households only. A `MOMENT_REACTION_ROUTED` carries only
`moment_id`, `origin_instance_id`, `rt`, `rt_suite` and an opaque `sealed`
reaction — who reacted and with what is sealed end to end to the origin
household; the relays between see neither. A `MOMENT_REACTIONS_COUNTED`
carries its per-emoji counts and total inside the encrypted payload too —
never who reacted.

## Retention

* **The author chooses how long followers keep their moments**
  (decision 6d, v_65): ``moments.follower_retention_days`` in
  ``users.preferences_json``, 1–30 days, **7 by default** (Settings ›
  Privacy › Momentum). It sets ``moments.expires_at = created_at + N days``
  on every new moment — top-level and replies — and ``expires_at`` travels
  under the origin signature (``_SIGNED_FIELDS``), so every household and
  GFS follower keeps the author's choice. A reply never outlives its
  thread: its ``expires_at`` is at most its root's. A change applies to new
  moments only.
* **Receivers clamp** (v_65): a received ``expires_at`` is kept at most
  ``created_at + 30 days`` (``MOMENT_MAX_LIFETIME_DAYS``) on both the
  household path (``occurred_at``) and the GFS path (sealed
  ``created_at``) — a signature proves who chose a value, not that it is
  reasonable. An in-range value is kept byte for byte, and a relay
  forwards the envelope unchanged (the clamp is local). A create whose
  clamped expiry has passed is refused and not relayed. An older (v_64)
  receiver keeps whatever the author signed.
* Visibility cap: **24 hours** for moments where the local viewer
  doesn't follow the author. ``moment_repo.list_visible_to`` collapses
  the author's window to 24 h unless the viewer follows the author —
  directly (``user_follows``) **or through a GFS**
  (``moment_public_follows``); both are a follow. The same rule drives the
  detail read, trending hashtags and reply counts.
* The retention scheduler runs hourly and deletes anything past its
  ``expires_at`` — others' moments and delete tombstones alike; reactions
  cascade.
* **Your own moments stay in your archive** (decision 6a). A moment
  written on this household (``received_via = 'self'``) that its author
  hasn't deleted is never pruned here: past ``expires_at`` it leaves every
  inbox and only its author can still open it
  (``GET /api/moments/archive?scope=own``, ``GET /api/moments/{id}``).
  Replies to it close at expiry (the households a reply would reach no
  longer hold the moment). This is **local only**: every other household
  prunes its copy at the signed ``expires_at`` as before, and nothing on
  the wire changes. An own tombstone still goes at expiry, and so does a
  public moment's share-link item key (``moment_public_shares``) — a
  share link never outlives the moment.
* **Household archive cap.** The admin sets a per-person cap on archived
  media (``PUT /api/admin/moments/archive-cap``, ``instance_config`` key
  ``moments.archive_cap_bytes``; default 2 GiB, ``0`` = no limit). The same
  hourly tick drops the oldest archived pictures and videos of anyone past
  it — at most 200 per tick: the text stays, ``media_url`` is cleared and
  the file is removed once no other row references it. A moment others can
  still see keeps its picture. Nobody is notified; the Yours tab says it
  up front. Saved moments count toward the saver's cap too (below).

## Archive & saves

Your own moments are archived (above). **Someone else's moment you keep by
saving it** (decision 6b, sign-offs 3 + 5, 2026-10-25): a saved moment stays
with you past its end until its author deletes it. Saves are **local
only** — nothing goes on the wire, no household or GFS learns who saved
what, and no protocol version changes.

* **Storage.** One ``moment_saves`` row per (person, moment) — migration
  ``0124``. While any save of a moment exists the retention prune and its
  media sweep skip the row; the file stays because the row still names it.
* **Who reads it.** The saver alone can open a saved moment past the 24 h
  window and past ``expires_at`` (``get_readable``); block, guardian-block,
  protected-account (§CP.R — only moments from its household and paired
  households, see [Protected accounts](#protected-accounts-cpr)) and
  ``max_hops`` filters still apply (a protected account's save made before
  protection was turned on stays hidden; saving a 2–5-hop moment is the
  unknown-id 404), so a blocked author's saved moment is
  hidden (and back on unblock). Replies still close at expiry.
* **Offered only where a delete can still reach the copy** — the server
  enforces it (``422 SAVE_UNAVAILABLE``) and returns ``can_save`` per item
  so the SPA hides the button otherwise:
  * a housemate's moment (a local delete tombstones it);
  * a mesh moment whose origin is a household **we are paired with**
    (a social peer, not a space-session seat) on **v_66+**
    (``MIN_FOR_LATE_MOMENT_DELETES``): it sends us its deletes and keeps
    them queued 30 days. A friend-of-friend origin (no pairing here) is not
    offered — its delete reaches us only through relays we can't vouch for;
  * a GFS-delivered moment whose GFS proved ``moment_delete_log``: it keeps
    the signed delete certificate 30 days for followers that reconnect.
  Your own moments are never "saved" (``422 OWN_MOMENT``) — they are already
  under Yours. A protected account's moments can be saved like any moment,
  and a protected viewer saves within the protected filters (sign-off 5).
* **Deletes remove saves.** A tombstone — any path: the author's
  ``MOMENT_DELETED`` over the mesh, a GFS delete certificate, a local
  author or admin delete, ``USER_REMOVED`` — drops every save of the
  moment in the same transaction (trigger
  ``trg_moment_saves_drop_on_tombstone``). A replayed create brings back
  neither the moment nor the save.
* **Unfollow and unpair drop saved copies** (sign-off 3). When a person's
  last follow of an author goes (``user_follows`` or
  ``moment_public_follows``; removing a GFS connection cascades its
  follows) their saves of that author's moments go — triggers in ``0124``.
  When this household unpairs a household — locally, by the peer's
  ``UNPAIR``, or as an unpair tombstone — every save of a moment that came
  from it (``received_via = 'household'`` and that ``origin_instance_id``)
  goes (``PeerUnpairService``). A moment records only its origin, not the
  relaying peer; since saving needs a paired origin, the origin is the
  household it came through.
* **Media cap.** Saved files count toward the saver's per-person archive
  cap (a file several people saved counts for each; a housemate's moment
  counts toward its author's archive instead). Past the cap one
  oldest-first order applies per person — an own moment by when it was
  written, a saved one by when it was saved — and a saved moment past its
  expiry loses its media like an own one (the text stays), only when no one
  else here saved it.
* **API.** ``PUT`` / ``DELETE /api/moments/{id}/save``,
  ``GET /api/moments/archive?scope=saved`` (newest save first, ``before`` =
  ``saved_at``); every moment item carries ``saved_by_me`` and
  ``can_save``. The SPA: a 🔖 Save / Saved toggle on inbox rows and the
  moment's page (``aria-pressed``), and Yours › Saved.
* Protocol test: ``tests/protocol/test_moment_saves.py`` (security).

## Hashtags

A moment's content is scanned at save time for ``#tag`` tokens: ``#``
followed by letters, marks, numbers or ``_`` in any script (Unicode
categories L, M, N — ``#Kürbisfest``, ``#Fußball``, ``#東京``), not
right after such a character (``issue#42`` is no tag). A run longer than
32 code points is no tag. Up to ten tags per post are stored NFC +
lowercased in ``moment_hashtags`` (composite PK ``(moment_id, tag)``);
``?tag=`` is normalised the same way. The same rule runs on the SPA
(``features/momentum/hashtags.tsx``) so the rendered chip and the
indexed row stay in lockstep. Tags are derived per household from the
content — nothing about them travels on the wire. Federated edits / relay
updates rewrite the row set on each ``save`` so the trending list is
always derived from the *current* content.

* ``GET /api/moments/archive?tag=<name>`` filters to a single tag.
* ``GET /api/moments/hashtags`` returns the trending tags inside the
  viewer's visibility window — block-, follow- and hop-aware via the
  same filter as ``list_visible_to`` so a blocked author's tag never
  surfaces. A count is the number of top-level moments the tag view
  (``GET /api/moments?top_level=1&tag=<name>``) lists; replies are not
  counted.

## Rate limit

One **top-level** moment per author per 15 minutes (``MOMENT_RATE_WINDOW``,
``domain/moment.py``); relaying households hold a signed author to the same
rule (see [Relay rules: per-author cap](#relay-rules-per-author-cap)).
``moment_repo.latest_top_level_at`` ignores rows where
``parent_moment_id IS NOT NULL`` so back-and-forth replies are
unconstrained. Reactions are exempt. **A deleted moment still counts**
(owner 2026-11-24: creating and deleting are different things — a delete
never gives the slot back; its tombstone keeps ``created_at``). Before,
post / delete / post went through without limit, so a person fixing a
typo twice posted moments relays then dropped. A delete by anyone (the
author, an admin, a guardian) neither frees nor extends the slot: it runs
from ``created_at``. A deleted reply stays a reply (its tombstone keeps
its parent), so it never moves the limit; only rows written here
(``received_via='self'``) count. Known, older edge: deleting a root
detaches its live replies (and pruning an expired root, through the
foreign key, any of its replies), which then count as top-level for the
rest of their 15 minutes.

## Mesh relay

Up to `MOMENT_MAX_HOPS` (5) hops, bounded by the moment's signed reach
(default 3); hops 4–5 only toward households that look that far
(decision C, below).

```
              hop=1                 hop=2                 hop=3
A (author)  ────►  B (paired)  ────►  C (B's paired)  ────►  D (C's paired)
                                       (skips A)              (skips A and B)
```

* The author's instance fans the envelope with
  ``hop_count = 1`` and ``origin_instance_id = self``.
* Receivers persist the **first** copy and republish ``MomentCreated``
  on the local bus for the realtime layer. In a mesh one copy arrives
  per relaying neighbour; a later copy is neither stored nor announced
  again — it only lowers the stored ``hop_count`` when it comes from
  closer to the origin.
* The inbound handler then calls
  ``MomentFederationOutbound.relay_inbound``, which bumps
  ``hop_count`` and re-fans to every paired peer **except**
  ``origin_instance_id`` and the immediate ``from_instance``.
* **Once per moment.** The relay remembers, per (event type,
  ``moment_id``), the lowest hop it relayed at (in memory, 48 h,
  at most 50 000 entries). A later copy is relayed only when it arrives
  at a lower hop — relayed on, that one reaches further — and at most once
  (v_96 F8), except the origin's own copy and the first copy forwarded at
  a hop ≤ 3 after only copies forwarded past 3 (``MOMENT_UNGATED_HOPS``):
  a wave toward lookers only (hops 4–5) never uses up the wave to every
  household, so copies claiming hops 4 then 3 can't stop the genuine
  hop-2 copy reaching the default-look peers. A relay sends at most two
  gated and two ungated waves per moment. Creates, deletes and totals are
  tracked apart.
* **Creates relay for 48 h** (v_65). A ``MOMENT_CREATED`` whose signed
  ``occurred_at`` is more than 48 h ago (``MOMENT_RELAY_MAX_AGE_HOURS``),
  or missing, is still stored here but not passed on. Mesh copies travel
  in seconds and an outbox retries for well under a day; with moments that
  live up to a month, an old signed create is a replay that must not
  re-flood the mesh. The seen-map remembers for the same 48 h, so within
  that window no copy is relayed twice.
* **Deletes relay only when they changed something** (v_65). A
  ``MOMENT_DELETED`` travels on only when this household removed a live
  moment or recorded a new tombstone for one it never held; a delete for a
  tombstone it already holds (a replay — possible for the month a
  tombstone lives) goes no further, even after a restart wiped the
  seen-map. Deletes are not age-gated.
* **Deletes keep trying for 30 days** (v_66). An outbox gives an ordinary
  event 13 attempts over ~10 h, then drops it, so a ``MOMENT_DELETED`` to a
  household offline for a weekend never arrived and the moment stayed on
  its screen for up to a month. ``MOMENT_DELETED`` is now outbox
  ``LONG_LIVED`` (``domain/federation_retention.py``): past the ladder it
  keeps retrying on the 4 h ceiling until 30 days after it was queued, then
  the retention sweep ends it. It is still evictable under the per-peer
  cap (1 000 pending), unlike ``NEVER_DROP`` — and a delete we only relay
  is evicted before anything of our own. Every hop queues its own
  copy, so a delete crosses every hop the moment went even when the households between
  were offline for weeks; a pure pass-through household relays it as
  before, only when it changed something there.
* **A relayed household's deletes are capped per origin** (adversarial
  review F2). A paired household can sign deletes for made-up ids under its
  own origin; each is new to us, so we relay it, and an offline peer used to
  get every one as a 30-day row. The outbox key of a queued delete says who
  signed it (``moment_delete_key``: ours, or relayed for origin X); a peer
  holds at most ``MAX_LONG_LIVED_RELAYED_PER_ORIGIN`` (100) long-lived
  deletes relayed for one origin — past that, a relayed delete is queued in
  the ordinary class (7 days, given up after ~10 h). Our own deletes are
  never capped. **Cost:** per delete, the same fan-out as the moment (up to
  `MOMENT_MAX_HOPS`, bounded by the signed reach); a
  peer that stays offline costs at most ~180 extra delivery attempts over
  30 days per queued delete (one per 4 h, ±30 % jitter), each a re-signed
  envelope of < 1 KB. A household offline for 30 days with 1 000 of our own
  deletes queued for it is ~1 000 rows of < 1 KB. Hostile worst case: one
  flooding origin, N households that each relay to the same offline peer —
  each relaying household queues its own copies, so the peer is owed
  N × 100 long-lived rows, N × 100 × ~180 ≈ N × 18 000 attempts over the
  month (before: N × 1 000 × ~180 ≈ N × 180 000, and each relaying household's
  own events evicted by the flood); the flood's remainder costs N × ≤ 13
  attempts per row over ~10 h and is evicted first at the cap. Older (v_65) relays
  give up after ~10 h as before; a delete reaching a public follower
  through a GFS is covered by the GFS's certificate log
  ([`momentum_public.md`](./momentum_public.md#late-deletes-delete-certificates-v_66)).
* When ``hop_count >= min(reach, MOMENT_MAX_HOPS)`` (the cap is 5; reach
  defaults to 3), the relay short-circuits.

**Cost.** In a fully-connected mesh of *n* households, re-relaying every
copy cost (n−1) + (n−1)(n−2) + (n−1)(n−2)(n−3) envelopes per moment
(25 260 for n = 31); relaying once costs (n−1) + (n−1)(n−2) (900).

### Relay rules: per-author cap

Owner decisions 2026-11-24 ("cap per author", based on the posting rate
limit; no admin cap on how far people look). With reach up to 5 hops, one
author could make every household within 5 hops pass on a flood. The
author's household already takes at most one top-level moment per person
per 15 minutes, a deleted one included ([Rate limit](#rate-limit),
`429 MOMENT_RATE_LIMIT`); a
relaying household holds the **signed author** to the same rule, from the
same constant (``MOMENT_RATE_WINDOW`` in ``domain/moment.py``), in
``MomentFederationOutbound.relay_inbound``. Anything above it comes from a
household ignoring the rule, so dropping the forward is safe. Local
policy: nothing on the wire changes, no protocol bump, no sync change.

* **Key: the signed author.** Budgets are per (``origin_instance_id``,
  ``author_user_id``) — both inside the origin signature — never the
  neighbour that handed the copy over, so relaying through many
  households doesn't launder a flood. The origin is in the key so a
  household naming another household's person (whose home we don't know
  yet) spends only its own budget, never theirs.
* **Top-level moments: the posting rate limit, signed.** At most
  ``MOMENT_RELAY_PER_RATE_WINDOW`` (2: one, plus one of slack for an origin
  clock stepped back or a re-send after our restart) new top-level moments
  per author per 15-minute slot of their **signed** ``occurred_at``
  (``moment_rate_slot``). Two moments an honest household let through are
  at least 15 minutes apart by its own clock, so they never share a slot
  (no clock skew between households enters). Counting by the signed time,
  not by arrival, means an outbox backlog — an hour of moments delivered
  at once after we were offline — all goes. A moment signed more than one
  window (15 min) ahead of our clock is not relayed (logged like a capped
  one): it would open slots no honest author has. One window, not the
  §24.11 300 s, because that skew is checked per hop and adds up between
  an origin and a far relay. Past slots are bounded by the 48 h relay age,
  and a slot's count is kept for as long as a moment signed in it can be
  relayed at all (48 h + two windows), so it can't be refilled.
* **Replies: 30 an hour.** The origin doesn't rate-limit replies, so they
  get ``MOMENT_RELAY_AUTHOR_CAP`` (30) forwards per author per sliding hour
  of arrival — a lively hour of replies. ``parent_moment_id`` is signed but
  can name anything, so a household ignoring the rules can move
  top-level moments into this budget (and a deleted root turns its
  replies top-level everywhere); the total per author stays 8 + 30 an
  hour.
* **Deletes.** Free: a delete of a moment whose create this household
  relayed lately (seen-map, 48 h) or that wiped a moment stored here (a
  capped delete is never resent, so dropping one would leave the moment on
  every household behind us for weeks). Charged, 30 an hour on a budget of
  their own (posting never starves deletes): a delete of a moment this
  household neither relayed nor stored, or whose create it capped — a
  delete for a made-up id is new everywhere and would otherwise travel
  uncapped, at any claimed hop.
* **Not counted twice.** A copy of a moment already relayed is dropped by
  the seen-map before any budget, and a closer copy is relayed again free
  (bounded there: at most two gated and two ungated waves per moment);
  totals are free (every receiver already budgets them per origin, and
  they are relayed only for a moment held or relayed here). A stored copy
  is no licence to forward: a refused create leaves no seen-map mark, so
  each later copy of it is charged again. A copy is charged even when the
  look gate then hands it to nobody.
* **Over the cap.** The forward is dropped: nothing is said to the sender,
  and an INFO line is logged at most once per window per author and kind
  (ids quoted and cut to 64 characters).
* **Forwarding only, never storing.** The inbound handler stores a moment
  for the people here who look (``max_hops``, follows) before the relay
  runs; the cap doesn't touch that. Storing costs only this household,
  once per moment, under its own people's choice — the people who follow
  a busy author must not lose their moments to a cap meant to stop
  amplification. The flood that amplifies is the forward: one moment
  becomes *d − 1* envelopes at every hop.
* **Nobody is exempt, nobody needs to be.** The author's own household
  never relays its own moments (its fan-out is the origin path, under the
  posting rate limit). The origin's directly paired households get every
  moment it sends (that is the origin's own upload, between households
  that chose to pair), and are capped like any relay when they pass them
  on — the first and biggest amplification point.
* **Memory.** The shared ``RateLimiter`` with ``max_keys`` (least recently
  touched dropped first — a refused key is touched by every refusal, so
  ordinary traffic doesn't evict it; a flood of new keys can, which only
  resets budgets): rate slots ``RELAY_SLOT_KEYS_MAX`` (50 000, like the
  seen-map: every top-level moment relayed in 48 h, ≤ 2 stamps, ~0.3 KB
  each ≈ 15 MB at worst), reply / delete budgets ``RELAY_AUTHOR_KEYS_MAX``
  (10 000, ≤ 30 stamps ≈ 10–15 MB at worst). A capped create leaves one
  entry in the 50 000-entry seen-map (so its delete is charged); a flood
  can push older entries out, after which their deletes fall to the
  delete budget — no worse than before, when every relayed create took
  two. Keys are a 16-byte digest,
  so a peer-chosen id can't make one large. In memory only, no table, no
  migration; a restart forgets them.

**Cost.** Nothing is added on the wire. Per relaying household and
author: top-level ≤ 2 new moments per 15-minute slot of signed time — at
most 8 an hour going forward, and once per 48 h a back-dated burst over
the up to 194 slots in [now − 48 h, now + 15 min], ≤ 2 × 194 = 388; replies
≤ 30 an hour; deletes of unknown moments ≤ 30 an hour. Each forward goes
to *d* − 1 peers: at *d* = 10 and the steady maximum (8 + 30 creates,
30 deletes) ≈ 340 create envelopes ≈ 0.9 MB (2.5 KB each) plus 270 delete
envelopes (< 1 KB) an hour. Free traffic rides on those: one delete per
relayed or stored moment, a closer copy at most two gated and two ungated
waves per moment (hard bound ≈ 4 × that; honest meshes see the first
wave), and after our restart one delete per moment of that author stored
here. An honest author (≤ 4 top-level an hour) never meets the cap.
Network-wide, a flooding origin at 1 moment a second, reach 5, *d* = 10
tree (≈ 74 000 envelopes per moment): uncapped ≈ 3 600 × 74 000 ≈ 266
million envelopes an hour; capped, every hop past the first carries at
most 8 top-level + 30 replies of it, ≈ 38 × 74 000 ≈ 2.8 million (first
waves) — plus the origin's own *d* direct copies, which its paired
households can stop by unpairing or banning it. These numbers hold for a
flooder with one identity (below).

**Open (recommendations, not built).**

* *Many fresh author identities from one malicious household.* Author ids
  are free to mint, so every per-author cap is bypassed by a household
  that mints authors — its paired neighbours relay each new author's
  first moments at full rate. Today's bound is that household's inbound
  budget (600 envelopes a minute over the inbox and the GFS legs) and
  banning or unpairing it (relay policy).
* *A per-origin-household cap.* Recommended next step, cheap: the same
  slot rule keyed on the signed origin alone, sized for a household's
  people (e.g. 2 × the number of people a household plausibly has, say
  20 per 15-minute slot) — it stops one household minting authors under
  its own key. It doesn't stop minting origin keys (also free, but each
  new origin needs a paired household willing to relay it as hop 2, which
  then shows up as that neighbour); against that, a per-neighbour budget
  for origins we hold no key for is the backstop. Neither is built: no
  flood has been seen, and a household-size number is a guess the owner
  should make.

**Left out.** A per-neighbour cap on every relay (an honest relay
forwards everyone's moments; it would throttle them), an admin setting
for the cap, capping storage (above), refusing over-long author ids at the
inbound handler (the cap's keys and log line are bounded anyway).
Residual: a pass-through household (it stores nothing) that forgot
relaying a create (48 h, a restart) charges that moment's delete to the
delete budget — an author deleting more than 30 such old moments in an
hour leaves the rest on households behind it that got them only through
this one, until they expire.

## Reach — how far a person's moments go (v_96)

Owner decisions 2026-11-23 (answers A/B/C below). Each person chooses how
many hops their moments travel over the household mesh (1–5, default 3),
under a household maximum an admin sets. The reach is signed by the origin
on every create and delete, relays forward a copy only while
``hop < min(reach, MOMENT_MAX_HOPS)``, hops 4–5 go only toward households
that look that far (``moment_look_hops``, decision C), and a household keeps
a moment only when someone there will see it — everyone else forwards it
and stores nothing. ``GET /api/moments/limits`` carries the caller's
``reach`` and the household ``reach_max``, admins set the maximum with
``PUT /api/admin/moments/reach-max``, a person sets theirs in the
``moments`` block of ``PATCH /api/me`` preferences, and every moment item
carries its row's ``reach`` (see [api.md](../api.md)). Settings › Momentum
offers "Show moments up to" and "How far my moments go" 1–5, and every
text about how far a moment goes says the moment's or the person's real
reach.

### Rules

* **Reach is per person**, not per moment: "My moments go up to N hops",
  N = 1…5, default 3 — ``moments.reach`` in ``users.preferences_json``
  (next to ``max_hops`` and ``follower_retention_days``; no new table).
* **Household maximum**: an admin sets ``moments.reach_max`` (1…5, default
  5 = no limit) in ``instance_config`` — the same store and admin-route
  shape as ``moments.archive_cap_bytes``
  (``PUT /api/admin/moments/reach-max``). A person may choose less, never
  more.
* **Effective reach** = ``1`` for a protected (child) account (as today,
  cannot be raised), else ``min(person reach, household max)``. It is
  computed when the moment is written and kept on its row (below), so a
  later settings change never changes where an existing moment's delete or
  totals go.
* **Global cap 5** (``MOMENT_MAX_HOPS = 5``) for reach and for the viewer's
  "Show moments up to" (``moments.max_hops``, options 1…5). The viewer
  default stays **3**: raising it would make every household keep moments
  from up to 5 hops by default (the storage rule below keys on it) and
  multiply relay traffic for people who never asked; going further is an
  opt-in.

### Wire (``MOMENT_CREATED`` and ``MOMENT_DELETED``)

The reach rides inside the encrypted payload (§25.8.21): the relays, which
already read the payload to relay it, see it, and nobody else does. **One
signed shape**: it sits under the origin's signature, so a relay can
neither raise it, strip it nor splice it onto another moment:

| Reach | On the wire | Signed bytes | Origin sends to |
|---|---|---|---|
| 1 | ``no_relay: true`` (the v_38 mark) | ``moment-origin:v2:`` (unchanged) | ≥ v_38 peers (protected or chosen — both honour the signed mark) |
| 2, 4, 5 | ``reach: N`` | ``moment-origin:v3:`` = the v1 fields **plus** ``reach`` | 2: ≥ v_96 peers · 4–5: every peer |
| 3 | nothing new | ``moment-origin:v1:``, byte for byte | every peer (as today) |

* **Deletes carry the same mark, signed the same way** (``reach`` or
  ``no_relay`` inside the delete's v3 / v2 bytes), so a relay can't send a
  delete further than its moment went, or shorter. This also closed a
  leak: before v_96 a protected account's delete was sent unmarked and
  relayed 3 hops, leaving the child's id as a tombstone there; it is a
  signed ``no_relay`` delete now. The GFS delete certificate (v_66) keeps its
  fixed v1 field set: for a public moment the origin signs the certificate
  separately over the v1 bytes.
* **GFS delete certificates stay v1** (accepted residual): for a public
  moment whose reach isn't 3, the separately signed v1 certificate can be
  replayed by anyone holding it as an *unmarked* mesh delete, which then
  travels the default 3 hops instead of the moment's reach. Bounded: public
  moments only (their delete already goes to every GFS), and the delete
  itself is genuine — it only reaches further than the moment, never a
  different moment.
* **Receivers refuse** (neither store nor relay) a relayed create or delete
  whose ``reach`` is not an integer in {2, 4, 5}, that carries both
  ``reach`` and ``no_relay``, or that carries ``reach`` on the legacy
  unsigned path. No ``reach`` ⇒ 3. No new crypto shape: the same Ed25519
  identity key and ``origin_sig_suite`` tag; an unknown suite is refused as
  before.
* **Relays honour it**: forward only while ``hop < reach``. A
  reach-carrying copy goes only to ≥ v_96 peers — an older household
  verifies v1 bytes only and would drop it.
* **The relay clamp** (adversarial review F1). ``hop_count`` stays outside
  the signature (each relay bumps it). Before v_96 a relay copy not sent by
  its origin was *stored* at hop ≥ 2 but *relayed* with the hop it claimed, so a
  malicious relay resetting it to 1 got an honest relay to pass it on as if
  it came from the origin. v_96 relays forward ``max(hop, 2) + 1`` and
  refuse a create whose (clamped) hop is above its reach. A malicious relay
  at distance *k* can still pass a moment to its own peers and claim a low
  hop, so the bound through honest relays is *k + r − 1* instead of
  *k + r*: for reach 2 honest relays forward nothing it injects. Reach is a
  **consent and cost bound among honest households**, not a guarantee
  against a paired household that misbehaves — that household already
  holds the plaintext.
* **One closer re-relay per moment** (F8): a copy arriving closer than the
  one relayed is relayed again at most once, so a relay claiming hops
  4, 3, 2 … gets one extra wave, not *r − 1*. The origin's own copy
  (hop 1, bound by its envelope) is always relayed when closer — a relay
  can't burn that slot.
* **A far delete never suppresses the genuine one**: a delete tombstone
  keeps the lowest (clamped) hop a copy came at; a copy closer than that
  lowers it and travels on (``MomentTombstone.CLOSER``). The hop only goes
  down, so one delete is relayed at most ``MOMENT_MAX_HOPS`` − 1 times by a
  household, and a replay at the same or a higher hop still stops. Wiping a
  held moment records the delete's hop, not the create's; a delete that came
  through a GFS records ``GFS_DELETE_HOP`` (above every mesh hop), so the
  mesh copy arriving later still travels on.
* **Totals** (``MOMENT_REACTIONS_COUNTED``, payload unchanged — its field
  set is closed) follow the create: the origin sends them under the same
  version gate as the moment (≥ v_96 for reach 2), and a relay passes them
  on only when it relayed the create (seen-map, 48 h) or holds the moment at
  ``hop < reach``. Beyond a forward-only relay totals are best effort for
  48 h (the +3 d checkpoint and anything after a restart stop there).
  Deletes never depend on the seen-map — they stay tombstone-gated.
* **Return tokens** follow the cap: ``MAX_RETURN_TOKENS = MOMENT_MAX_HOPS − 1
  = 4``. A routed reaction drops a token at every relay on its way back,
  so an older relay on the path only parses ≤ 2. Each relay keeps, inside
  the token it mints (sealed, opened only by itself — no new wire field,
  ``rt_suite`` unchanged), the hop it had the moment at and the moment's
  reach. A reaction coming back must carry exactly that many tokens (a
  truncated chain dies at the first relay), and the neighbour is held to
  the per-source rate (``moment_reaction_router``) when it sits on the
  moment's last hop (our hop + 1 ≥ ``min(reach, MOMENT_MAX_HOPS)`` — nobody
  beyond it relays); otherwise the mixed bucket. A token minted before
  (no hop inside; it lives until the moment expires, ≤ 30 days) falls
  back to the rule it was minted under: ``len(tokens) == 2``
  (``PRE_V96_SOURCE_RETURN_TOKENS``, the cap was 3). An envelope refused at
  the relay (bad token, wrong count, a chain that doesn't lead back) is
  never charged to the neighbour's budget; it counts against a failure
  bucket (``RELAY_FAILURES_PER_NEIGHBOUR_PER_MIN``, 180 a minute), past
  which refusals are logged at DEBUG only. An older relay
  at hop 2 still applies its own source bucket to two-token envelopes from
  a v_96 hop-3 relay that aggregates hops 3–5 behind it — reactions from
  hops 4–5 past an older relay may be throttled (documented degradation).
* **Replies** go ``min(own reach, parent's reach)`` when the parent is held
  here (the row keeps its reach). The bound counts hops from the
  replier's own household, not from the parent's author: a reply never
  goes more hops from its author than the parent may go from its own, but
  a reply from a household 2 hops out to a reach-2 moment can land 4 hops
  from the parent's author.
* **Public moments** (``is_public``, through the owner's GFSs) are a
  separate path and unchanged: reach governs only the household mesh.

### Storage: a household keeps a moment only if someone here will see it

``SqliteMomentRepo.has_visible_recipient`` (pure pass-through below):

* store when a local non-protected person's ``max_hops ≥ hop``, **or** a
  local person follows the author (``user_follows`` /
  ``moment_public_follows``) and has not blocked them (personal or guardian
  block) — a follow then shows the author's moments whatever the follower's
  ``max_hops`` (the inbox rule changes the same way, so "stored" and "seen"
  stay one rule); protected accounts still only at hop 1; only active,
  undeleted people count (the same people as ``moment_look_hops``);
* the GFS path keeps a followed author's public moment by the same rule
  (``has_visible_recipient(…, via_gfs=True)``, asked at hop 1 — a GFS row's
  hop — where a protected account counts at no hop, since it never sees a
  GFS moment): it is kept when any current, unblocked adult here will see
  it (as the reads show it to every adult for 24 h), and a follow row
  whose follower was removed, is protected or blocks the author keeps
  nothing — no row, no file — unless someone else here will see it;
* **a follow is bound to the author's household** (adversarial review,
  P3): the origin signature proves which household signed a moment, not
  that its author lives there, and a follow lifts ``max_hops``. A mesh
  moment whose author's home is known here (``remote_users``) must come
  from that home (as before); one whose author is followed through a GFS
  but whose home is not known here must come from the household that
  follow pinned (``derive_instance_id(followed_instance_pk)`` — an
  instance id is its key's hash), else it is refused and not relayed.
  *Residual:* an author followed only through ``user_follows`` whose home
  is not known here (one met 2–5 hops away, or a household since
  unpaired) cannot be bound without a new wire field (an author anchor —
  ``derive_user_id(origin_pk, anchor)``), so a household within reach
  could still post in that id to its followers — as it can today to
  anyone whose ``max_hops`` covers it. The increment is narrow: the look
  stays ``max_hops``-only, so such a copy only arrives at a hop someone
  here already looks at; what is new is that a follower with a lower
  ``max_hops`` sees it too. An unpair drops the household's
  ``remote_users`` rows, so its authors become unbound. A pin that does
  not decode binds nothing. The pin is what the GFS directory said; the
  GFS register route binding ``home_instance_pk`` to the registering
  household is a follow-up too;
* rows kept for a follower stay until they expire when the follow ends
  (unfollow, block, removal): nobody can read them (the reads apply the
  rule per viewer), and they go at ``expires_at`` (≤ 30 days);
* otherwise the household forwards within reach and keeps nothing but the
  in-memory, id-only relay seen-map (bounded, 48 h) — and, for a delete,
  the content-free 30-day tombstone it already keeps (which is what makes a
  replayed delete stop);
* reactions pass a forward-only household as before: return tokens open
  with the relay's key, not a row (routes are kept only on stored rows,
  which is where reactions start); replies are moments; deletes are
  tombstone-gated; totals as above;
* media: mesh moments carry only a media *reference*; no household fetches
  mesh moment bytes (only the GFS public path does, and only for a stored
  row) — nothing to skip;
* **the look stays ``max_hops``-only.** A follow keeps the followed
  author's moments that *reach* this household, but does not raise
  ``moment_look_hops`` (decision C): a follower whose ``max_hops`` is 3
  gets no hop-4–5 copy of the author from relays, since nobody sends one
  toward a household that does not look that far. Owner-accepted
  trade-off — following someone far away and seeing all of them means
  raising "Show moments up to".

Accepted residuals (final review, P5):

* **A pre-0154 row deleted after protection was lifted.** A row written
  before migration ``0154`` has no ``reach`` (NULL = 3). If its author was
  protected when it was posted (it went out ``no_relay``, one hop) and the
  protection was lifted before the delete, the delete goes unmarked and
  is relayed 3 hops — the inverse of the documented edge where a moment
  posted before protection is deleted as far as it went. It only leaves a
  content-free tombstone of the moment id at households 2–3 hops out, and
  ages out: such rows expire within 30 days of the upgrade.
* **The ``moment.created`` WebSocket refresh hint** goes to every
  household member's sockets, including one whose ``max_hops`` hides a row
  kept only for a follower (protected accounts and people who blocked the
  author are skipped). The frame is a refresh hint; the read that follows
  applies the per-viewer rule, so nobody sees the row — they only learn
  that a moment (its id and author id) arrived. Same class as before v_96.
* **A reply to a received pre-0154 ``no_relay`` row** (final review F2).
  A paired household that stored a protected account's moment before
  migration ``0154`` keeps no mark on the row (NULL = 3), so a reply from
  there goes up to ``min(own reach, 3)`` hops carrying the child's
  ``parent_moment_id`` — as before v_96. Totals stay ``no_relay`` (the
  signed mark rides in the counts payload). Transitional: such rows
  expire within 30 days of the upgrade.
* **A reply notification can reach a parent author whose ``max_hops``
  hides the reply** (pre-existing): the bell row names the reply, the
  thread read does not show it. Protected parent authors are still not
  notified from outside their circle.

Release-blocker tests: ``tests/protocol/test_moment_forward_only.py``
(forward within reach and keep nothing — no row, route, hashtag or media
file; a follower keeps and alone sees; reactions from behind pass on
return tokens; a reply like a create; a delete passes as a content-free
tombstone and a replay stops; one relay per create from any neighbour,
and no relay of a replay past 48 h after a restart; totals pass while the
seen-map remembers the create; no media fetch).

### Per-moment row: ``moments.reach`` (migration audit)

1. *Every path audited:* the origin needs the reach a moment was sent with
   when it deletes it (``MomentDeleted`` fan-out), sends totals, or a
   reply's parent bounds it; a relay holding the row needs it to bound
   totals. The person's current setting is not enough (lowered after
   posting ⇒ the delete misses households that hold the moment for up to
   30 days).
2. *Alternatives rejected:* the delete always travelling 5 hops (leaks the
   author's activity to households the moment never reached); the
   in-memory seen-map (lost on restart, absent on the origin); reusing
   ``hop_count`` (it means where the row landed).
3. *Smallest change:* ``ALTER TABLE moments ADD COLUMN reach INTEGER`` —
   NULL = 3 (every existing row), no backfill, no index.

### Older peers (< v_96)

* reach 2 ⇒ the moment is not sent to them at all (they would relay it
  to 3 hops). Reach 1 (protected or chosen) keeps the v_38 gate — they
  honour the signed ``no_relay``.
* reach 4–5 ⇒ an older household **paired with the author** gets it (a
  direct delivery is bound by its envelope, no origin check) and relays it
  verbatim up to hop 3; an older household **further away** can't verify
  the v3 bytes and drops it — it sees that person's moments again once it
  updates (owner answer A). Hops 4–5 beyond an older relay are lost.
* No sync stream carries moments, so ``SYNC_RECORD_LINES`` is unchanged.
* **Outbox** (F5): relayed creates and totals go under a relayed outbox
  key and are evicted first, like relayed deletes, so strangers' moments
  queued for an offline peer never push out this household's own events.

### Cost (do the math)

Envelope size, measured (``sign_moment_origin`` + key-wrap fields + return
tokens, AES-GCM + base64 + ~500 B outer fields):

| Content | 0 tokens | 2 tokens | 4 tokens (hop 5) |
|---|---|---|---|
| typical, 110 chars | 1.8 KB | 2.1 KB | 2.5 KB |
| 1 000 × 4-byte chars (worst) | 7.0 KB | 7.3 KB | 7.6 KB |

Media adds **0 bytes** on the mesh (a reference only; see Storage).
``reach`` adds ~10 B.

Each household relays a moment at most once (seen-map), to its *d − 1*
other peers. Tree (no overlap — the upper bound) households reached at hop
*h*: *d(d−1)^(h−1)*; envelopes per moment ≈ households reached:

| d | reach 3 | reach 5 | × |
|---|---|---|---|
| 3 | 21 | 93 | 4.4 |
| 5 | 105 | 1 705 | 16 |
| 10 | 910 | 73 810 | 81 |

With clustered pairing (half of a household's peers already know each
other, branching ≈ (d−1)/2) d = 10 gives ≈ 505 envelopes at reach 3 and
≈ 10 500 at reach 5 (× 21).

**Per household per day** (the number that matters on a Home Assistant
box): it relays the moments of every author within *reach − 1* hops. With
≈ 4 moments per household per day (rate limit: ≤ 96 top-level per person),
typical 2 KB envelopes (2.5 KB at hops 4–5), everyone at the same reach,
tree bound, creates only:

| d | reach 3 relays/day (upload) | reach 5 relays/day (upload) |
|---|---|---|
| 3 | 9 households' moments → 72 env ≈ 0.15 MB | 45 → 360 env ≈ 0.7 MB |
| 5 | 25 → 400 env ≈ 0.8 MB | 425 → 6 800 env ≈ 14 MB |
| 10 | 100 → 3 600 env ≈ 7 MB | 8 200 → 295 000 env ≈ 590 MB |

Multipliers on top of the creates: each delete is one more tree of
< 1 KB envelopes; totals add up to 3 checkpoints per reacted moment
(< 1 KB); a closer copy costs at most one extra wave. Inbound is one copy
per moment in a tree but up to *d* copies in a dense mesh — at d = 10,
reach 5 that is up to ≈ 3 million envelopes/day per household, each a
signature check and a replay-cache write before the seen-map drops it.
Storage does not grow with reach (it follows local viewers' ``max_hops``,
default 3, and their follows of authors whose moments reach the
household) — unless someone here looks 5 hops, when a d = 10 tree delivers
≈ 295 000 moments/day ≈ 450 MB/day of rows. The relay seen-map
(``RELAY_SEEN_MAX`` 50 000 entries, two per relayed create, plus deletes
and totals revs) overflows inside its 48 h window past ≈ 12 000 relayed
creates/day — at d = 10, reach 5; past that a replayed create younger than
48 h can be relayed again. The outbox (1 000 rows per peer) fills in
≈ 45 min for a peer that is offline at d = 10, reach 5 (≈ 14 h at d = 5) —
hence relayed rows are evicted first (above).

Without a bound the worst case is d = 10, everyone at reach 5, a large
tree-like network: ≈ 74 000 envelopes per moment, ≈ 590 MB/day upload per
household. Hence decision C.

### Bound for hops 4–5: only toward who looks (decision C)

A v_96 household tells its paired peers one number, ``moment_look_hops``
— the largest ``max_hops`` among its non-protected people, never said
below 3 — in ``INSTANCE_CAPABILITIES_UPDATED``, sent when it changes. A relay sends a
hop-4 or hop-5 copy only to a peer whose ``moment_look_hops`` is at least
that hop (a peer not heard from since our start — older, or its answer
still on the way — gets none, except a delete: see *Applied* below). Hops
1–3 are unchanged.

In detail:

* **Computed** by ``SqliteMomentRepo.moment_look_hops``: the widest
  ``moments.max_hops`` among active, non-protected people (a missing or
  integer value — a bool, a string, a fraction — counts as 3, exactly as
  the preference parser reads it; an integer is clamped to 1–5); a
  household of only protected people computes 1. **Advertised as
  ``max(look, 3)``** (``MOMENT_UNGATED_HOPS``): a relay only uses a look
  past 3, so a smaller one would reveal what people chose, or that a
  household is only protected people, for nothing.
* **Sent** in every startup announcement to directly paired households
  (``source = manual``) — never to a household seated from an invite link,
  never over the mesh or to a GFS — and re-sent to every paired v_96
  household when the *advertised* value changes (a ``moments``
  preferences patch, a person added, removed or reactivated, child
  protection on or off — a change below 3 sends nothing; the last
  advertised value is kept in memory, and nothing is re-sent before the
  startup announcement). A household that just reached v_96 learns it by
  asking: its upgrade resync asks every peer for capabilities.
  Capabilities sends are latest-only in the outbox (key
  ``capabilities``): an offline peer keeps one queued row, the newest, so
  an older look never lands after a newer one.
* **Kept** by the receiver in memory (``FederationService``, one int per
  peer — no table, no migration) only from a directly paired household
  (``source = manual``, as ``URL_UPDATED``) and only when it is an integer
  1–5 (not a bool); anything else, or a missing field, leaves the kept
  value. An
  unpair forgets it (a new pairing sends our capabilities again).
* **Re-learned after our restart** with the existing resync primitive:
  at every startup we send ``INSTANCE_RESYNC_REQUEST`` ``{scope:
  "capabilities"}`` to every confirmed social peer at v_96
  (``request_capability_resync``; after an upgrade, to every peer with
  the handler, as before). Each answers with its capabilities, which
  carry the value; the outbox retries the request (latest-only, key
  ``resync:capabilities`` — one queued per peer however often we restart),
  so a peer offline at our start answers once it is back. Older peers are not asked (they
  never send the field). Until a peer answers it gets no hop-4–5 create
  or totals (a delete still goes, below).
  Cost: one request (≈ 0.3 KB) plus one reply (≈ 0.5 KB) per v_96 peer
  per restart — d = 10: ≈ 8 KB per restart.
* **Applied** to every relayed copy at hop 4 or 5 — create, delete and
  totals alike, read from that in-memory value — together
  with the v_96 version gate (an older household refuses a hop above 3).
  **A delete also goes to an unknown look:** a hop-4–5 delete goes to
  every directly paired (``source = manual``) v_96 peer whose look is not
  known here yet (after our restart, before its answer lands); a known
  look below the hop still skips it. Otherwise the delete would be lost
  for good: once its tombstone is held here every later copy of it stops,
  so a peer that holds the moment through us would keep it up to 30
  days. Cost: a delete is < 1 KB and content-free, and the extra sends
  happen only in the restart window — at most one per v_96 paired peer
  per delete relayed then (d = 10: < 10 KB per delete), and none once the
  looks are back. Creates and totals still skip an unknown look.
  **A delete follows the farthest look said since our start**
  (``FederationService.peer_moment_look_high``, final review F1): a
  household that looked 5 hops when a moment reached it and looks 3 now
  may still hold it — a follower there reads it whatever its
  ``max_hops``, and the looker may raise it again — so its delete still
  goes there. Totals follow the current look. Residual: the farthest look
  lives in memory, so after *our* restart (the peer's answer then makes
  its look known and low) a household whose look fell before it may miss
  the delete of a moment it got earlier; it expires with the row.
  Accepted edge (Fable #7): a create or totals relayed while a peer's look is still
  unknown here (after our restart, before its answer) is remembered in the
  seen-map, so that peer misses that one moment's hop-4–5 copy through us
  even once its look arrives — unless a closer copy re-opens the slot
  (the gated/ungated rule above). It may still get it through another
  relay; the window is one round trip per peer after a restart.

Trade-offs (accepted by the owner):

* a paired household learns one number: "someone here looks *N* hops" —
  not who, not which authors;
* a hop-5 household is reached only through a hop-4 household that itself
  looks ≥ 4;
* a follower whose ``max_hops`` is 3 no longer gets a followed author's
  hop-4–5 moments over the mesh (a GFS follow still does).

**Cost with the bound.** Let *p* be the share of households whose
``moment_look_hops ≥ 4`` and *q* the share ≥ 5 (viewer default 3, so both
are opt-ins; *p* = 10 %, *q* = 5 % below). Per moment, tree bound, reach 5:

| d | reach 3 | reach 5, no bound | reach 5, bound | × vs reach 3 |
|---|---|---|---|---|
| 3 | 21 | 93 | 21 + 2.4 + 0.2 ≈ 24 | 1.1 |
| 5 | 105 | 1 705 | 105 + 32 + 6.4 ≈ 143 | 1.4 |
| 10 | 910 | 73 810 | 910 + 729 + 328 ≈ 1 967 | 2.2 |

(hop 4: hop-3 households × (d−1) × *p* envelopes, each landing on a
looker; hop 5: those hop-4 lookers × (d−1) × *q*.)

Per household per day, creates, 2–2.5 KB envelopes, everyone at reach 5:
a household forwards authors within 2 hops to all *d − 1* peers (the
reach-3 load) and authors 3 hops away only to its looking peers:

| d | reach 3 | reach 5, bound (*p* = 10 %) | reach 5, no bound |
|---|---|---|---|
| 3 | 0.15 MB | 0.15 + 0.02 ≈ 0.2 MB | 0.7 MB |
| 5 | 0.8 MB | 0.8 + 0.3 ≈ 1.1 MB | 14 MB |
| 10 | 7 MB | 7 + 7 ≈ 14 MB | 590 MB |

A household that itself looks 5 hops additionally receives and stores the
moments of authors 4–5 hops away through looking peers — the cost lands on
whoever asked for it. **Worst case with the bound:** every household opts
in to 5 (*p* = *q* = 100 %) — then it is the unbounded row again, but only
because everyone asked to see that far; the seen-map overflow and the
outbox eviction above still hold the per-household memory bounded.

### Owner answers (2026-11-23)

* **A — one signed shape.** An older household not paired with the author
  drops a reach-4–5 moment until it updates (a reach-3 one it still gets).
* **B — reach 1** uses the signed ``no_relay`` mark and goes to paired
  households from **v_38** on; only reach 2 needs v_96.
* **C — the bound above**, viewer default stays 3.
* **The setting's help text** (owner, 2026-11-24) says only that steps 4
  and 5 reach households where someone looks that far — not what older
  households miss (A, B): that is a transition detail of the protocol,
  not something a person chooses by.
* Accepted too: the relay clamp, signed deletes (with the protected-account
  delete fix), relayed outbox rows evicted first, ``MAX_RETURN_TOKENS = 4``,
  reply reach = min(own, parent), the ``moments.reach`` column with its
  audit. Protocol version **v_96**.

## Per-user max-hops visibility (§Momentum-relay-policy)

The wire cap (5 since v_96, 3 before) and the signed reach govern how far a
moment is *relayed*. **What each
user sees** is a separate, per-user knob: ``moments.max_hops`` in
``users.preferences_json`` (default 3, clamped to 1..5 since v_96).

* ``max_hops = 1`` — only moments authored by direct paired peers.
* ``max_hops = 2`` — direct peers plus their peers.
* ``max_hops = 3`` — up to three hops (default).
* ``max_hops = 4`` / ``5`` — further (v_96, an opt-in: the household then
  advertises ``moment_look_hops`` so relays send it hop-4–5 copies).

The recipient instance writes the inbound ``hop_count`` onto the
``moments`` row; every read applies ``(viewer follows the author OR
m.hop_count <= ?)`` against the viewer's preference
(``moment_repo._WITHIN_HOPS_SQL``) — the inbox and ``?tag=``, trending
tags, the detail read, a thread's replies and ``reply_count``, and the
Saved list. **A follower sees the followed author's moments whatever their
``max_hops``** (a follow through ``user_follows`` or a GFS
``moment_public_follows``) — the same rule the household stores by
(§ Storage above), so "stored" and "seen" stay one rule. The ``max_hops``
cap still holds for every author the viewer does not follow, and child
protection (below) still applies on top: a protected follower sees no
moment from beyond hop 1. A follow does not make the household look
further (``moment_look_hops`` stays ``max_hops``-only, § Storage).

``hop_count`` is outside the origin signature (each relay bumps it), so the
receiver never trusts a low one from a relay: a copy whose sender is not its
``origin_instance_id`` is stored at hop **≥ 2** whatever it claims (the
relay still forwards the payload as it came). Hop 1 therefore always means
"sent by its origin" — a moment written here (``received_via='self'``) or
by a member of a directly paired household.

### Protected accounts (§CP.R)

A protected (child) account sees moments from its **own household and its
directly paired households only** — the same circle its own ``no_relay``
moments reach (v_38; owner decision 14, 2026-10-25). Never one relayed from
2–5 hops away (``hop_count > 1``), never one that came through a GFS
(``received_via='gfs'``), whatever its ``max_hops``.

It is a read-time, per-viewer filter (``moment_repo._PROTECTED_CIRCLE_SQL``
— the row is household-wide, an adult housemate still sees it; no migration,
nothing on the wire changes), applied on every moment read: the inbox and
archive (``?tag=`` too), the detail read (the unknown-id 404 — so reacting
to or saving one is refused like an unknown id), a thread's replies and its
``reply_count``, trending tags, and the Saved list. The live
``moment.created`` and ``moment.reaction_changed`` frames skip a protected
account's sockets for such a moment (``MomentCreated`` /
``MomentReactionTotalsUpdated`` carry ``hop_count``), and a reply from
outside the circle never notifies a protected parent author. Enabling or
lifting protection takes effect on the next read.

### Pure pass-through

If **no local user** will see an inbound moment — nobody whose
``max_hops`` covers its hop and nobody who follows its author, after
personal ``user_blocks`` and guardian blocks (§CP.F2) and child protection
(a protected account counts only for a hop-1 moment) — the recipient
instance
**skips the local persist** but **still relays** onward. This
keeps the household acting as a transparent forwarder when no one
locally subscribes — saves disk + retention work without breaking
the mesh. The check is ``moment_repo.has_visible_recipient(...)``.

### Flagged-relay block

The relay path is gated by :class:`RelayPolicy`. Two negative
signals stop both ingress and onward fan-out:

* The source instance is on the household's
  ``household_instance_bans`` table (set by the operator from the
  Settings → Federation page).
* There is at least one ``status='pending'`` row in
  ``content_reports`` against the moment id OR the author user id.
  Local moderation overrides federation fan-out — neither persist
  nor relay run while a report is open.

Per-user ``user_blocks`` are intentionally NOT consulted here.
Personal block lists stay private; tying them to the relay would
couple two trust models and leak block-list shape to peers.

## Authority

* **1-hop direct** (``from_instance == origin_instance_id``): the
  sending peer must be the author's home instance. Inbound rejects on
  mismatch.
* **2/3-hop relay** (``from_instance != origin_instance_id``): the
  moment must carry its **origin signature** (v_35, below), and the
  ``origin_instance_id`` must match the author's home instance lookup.
  Unknown authors (``USER_UPDATED`` envelope hasn't landed yet) are
  accepted on first sight once the signature verifies.
* **Never ours:** a moment whose claimed origin is this household, or
  whose author is one of our own users, is refused on every path — those
  only originate here.
* **Stored row wins:** a `MOMENT_CREATED` / `MOMENT_DELETED` naming a
  moment id this household holds is applied only when the stored author
  and origin match the payload. A delete tombstone (below) still binds
  its id to its author and origin.
* **Creator-bound id (v_36):** because the first household to name a
  moment id here decides whose it is (the stored row, or a delete's
  tombstone), a moment's id commits to its author
  (`federation/owner_bound_id.py`, the unscoped `moment` kind — no space
  component, the commitment covers the author alone). A `MOMENT_CREATED`
  or `MOMENT_DELETED` naming a bound id for any other author, or under an
  unknown suite nibble, is refused at WARNING before either binding could
  form: not stored, not tombstoned, not relayed — the public (GFS) inbound
  applies the same check. The author's own early delete still sticks. A
  legacy (uuid4) id keeps the first-come rule. See
  [`capabilities.md`](./capabilities.md) (v_36).
* **Reactions** (`MOMENT_REACTED` / `_REMOVED`) are honoured only for a
  moment authored here, from a reactor homed on the sending household;
  the published author is the stored one. A reaction is exactly one emoji
  of ≤ 32 bytes (`is_valid_moment_reaction`) — refused otherwise, here, on
  the route (`422 INVALID_REACTION`), in the service and inside a routed
  reaction.
* **Routed reactions** (`MOMENT_REACTION_ROUTED`, v_67) are honoured at the
  origin only when the seal opens with this household's key-wrap key; the
  reactor's household key derives to `reactor_instance_id` (and equals the
  pinned key when that household is paired here); its signature verifies
  under a known `reaction_sig_suite`;
  `derive_user_id(reactor_identity_pk, reactor_anchor) == reactor_user_id`;
  the moment is authored here, live and before its `expires_at`; the
  reactor is not one of ours, not blocked by the author, not separated by a
  guardian block and its household is not banned; the author is not a
  protected account (its moments are `no_relay`); the reaction is at most
  25 h old (5 min of clock skew ahead) and not a replay (a 25 h digest
  cache). A relay forwards one only when its own return token opens (this
  moment, handed back by the neighbour it was minted for, not expired) to a
  confirmed v_67 household. Everything else is refused at WARNING
  (`tests/protocol/test_moment_reaction_routed.py`) — except a second copy
  of a reaction already taken (its other route, #1178 F13, or a replay),
  which is dropped on its digest before any crypto, at DEBUG, and charged
  only to the delivering neighbour's replay bucket (≤ 600 a minute, then
  WARNING) — never to the room its honest reactions have. A reaction that came
  through a GFS (`moment_reaction` frame, v_68) gets the same checks plus:
  the household the GFS authenticated is the reactor's own, and the moment
  is public ([`momentum_public.md`](momentum_public.md#reactions-through-the-gfs-v_68),
  `tests/protocol/test_moment_reaction_gfs.py`).
* Refused events are logged at WARNING and never relayed
  (`tests/protocol/test_moment_scope.py`).

### Origin signature (v_35)

Moments relayed by another household are checked against the household
that posted them. Every relay re-sends a moment under its own envelope
signature, so the §24.11 pipeline proves only the last hop; the origin
household therefore signs each `MOMENT_CREATED` / `MOMENT_DELETED` it
authors with its Ed25519 identity key
(`socialhome/moment_origin.py`, wire shape in
[`crypto.md`](../crypto.md)). The signature covers the event type, the
suite and every stored field — never `hop_count` — and relays forward it
verbatim.

* A receiver handed a moment by a household other than its claimed origin
  verifies the signature against the key it pins for that origin, or, for
  a friend-of-friend origin it never paired with, against the shipped
  `origin_identity_pk` provided `derive_instance_id(pk) ==
  origin_instance_id`.
* **Deletes** follow the same rule: a relayed `MOMENT_DELETED` removes a
  moment only when the origin signed it; the author's own household can
  still delete directly.
* **Refused** — unsigned relays naming a v_35+ origin or an origin with no
  `remote_instances` row, a signature that does not verify, a shipped key
  that disagrees with the pinned one or does not derive to the origin, and
  any unknown `origin_sig_suite`. Refused events are logged at WARNING and
  never relayed (`tests/protocol/test_moment_origin_signature.py`).
* **`no_relay`** (v_38) — a protected account's moments go to its
  household's directly paired households only. The origin marks them
  `no_relay: true` inside the origin signature (`moment-origin:v2:`
  domain), sends them only to households at v_38 or above (an older one
  might relay them), no household relays a marked moment, and a receiver
  refuses one that arrives from anyone but its origin
  (`tests/protocol/test_moment_no_relay.py`).
* **Legacy window** — an unsigned relay whose origin this household holds a
  row for at `proto_version` < 35 is accepted and logged at INFO; it closes
  as origins upgrade. See [`capabilities.md`](./capabilities.md) (v_35).

### Deletes stick

The origin signature proves who made a moment, not that it still exists:
a relay can hold a genuinely signed `MOMENT_CREATED` and re-send it after
the origin deleted the moment, and relays deliver out of order, so a
delete can arrive before its create. A verified delete is therefore never
forgotten until the moment could no longer be shown anyway:

* **Tombstone.** Every accepted `MOMENT_DELETED` — and a local delete by
  the author or an admin, and a GFS-relayed public delete — keeps the
  `moments` row with content, media, tags and reactions wiped and
  `deleted_at` set. The tombstone keeps the row's own `expires_at`.
* **Held delete.** A delete for a moment this household has not stored
  yet inserts the tombstone directly, expiring after the maximum moment
  lifetime (30 days from receipt, v_65 — no create for it can outlive
  that; 7 days on an older build). The delete still travels on, so
  households that do hold the moment apply it (pure pass-through
  households tombstone too, so they stop relaying a replay). A delete that
  finds the tombstone already there changed nothing and is not relayed
  again.
* **Refused create.** A `MOMENT_CREATED` for a tombstoned id is refused
  (INFO log): not stored, not relayed. The repo's upsert also never
  writes over a tombstone, so no path can bring one back.
* **Sweep.** The retention scheduler removes expired tombstones with the
  expired moments. A create that is itself past its `expires_at` (clamped
  to 30 days after `occurred_at`) is refused (INFO) and not relayed, so the
  sweep never re-opens the window.
* Tombstones live in SQLite and survive a restart
  (`tests/protocol/test_moment_delete_tombstone.py`; the lifetime clamp
  and relay rules: `tests/protocol/test_moment_lifetime.py`).

### Media references

A received moment keeps its `media_url` only when it is a local media
reference (`api/media/<name>`, kept verbatim —
`inbound_media_store.verbatim_local_media_ref`). Anything else (a
third-party URL, `javascript:`) is dropped with its `media_type`, so a
peer can't make every viewer's browser load a tracker; the text of the
moment still lands. The relay forwards the original payload unchanged.
The same rule applies to public moments received through the GFS.

## Routed reactions (v_67)

Owner decision 9, sign-off 2 (2026-10-25). A moment reaches households up to
`MOMENT_MAX_HOPS` hops from its author (bounded by the signed reach), but a reaction used to go back only to an
author's household **paired** with the reactor's (the household had to hold
the author in its roster); anyone further away reacted into the void. Now a
reaction goes back along the path the moment came.

* **The origin ships its key-wrap key.** Every `MOMENT_CREATED` an origin
  fans out (not a `no_relay` one) carries `origin_keywrap_pk` /
  `origin_keywrap_sig` / `origin_keywrap_suite` — its existing static
  X25519 key-wrap key, outside the origin signature, bound to its identity
  key (`verify_keywrap_binding`), ~200 B.
* **Each relay leaves a return token.** A v_67 relay forwarding a create to
  its peer X appends a token only it can open, naming the household it got
  the moment from, valid for that moment, from X, until the moment's
  expiry ([`crypto.md`](../crypto.md)). Only when every relay before it did
  (`len(rt) == hop − 1`); otherwise it strips the incomplete chain.
* **The receiver keeps up to three routes.** A household that stores a
  relayed moment keeps a route `{kw, via, rt, rt_suite}` in
  `moments.reaction_route` (migration 0125; a JSON list since #1178 F13,
  one object on rows written before) when the key-wrap key is bound and
  the chain is complete — from the first three copies through **distinct
  neighbours**, first come, first kept. A copy that claims fewer hops never
  displaces a usable route: `hop_count` is outside the origin signature, so
  a neighbour could claim a shorter hop than it is just to become the
  route and then drop what it should carry back. A kept route whose
  neighbour is no longer a confirmed v_67 peer (it unpaired, or is older)
  can carry nothing, so it is skipped when sending and gives its slot to
  the next copy that arrives (#1197 review). Saves, `mark_public` and
  re-saves keep the routes; a tombstone drops them (trigger).
* **A reaction goes back hop by hop.** When the author's household is this
  one or a paired one — found from the roster, **or the moment's
  `origin_instance_id` is a confirmed peer** (an author with no roster row
  yet, e.g. one first seen at hop 2) — the direct `MOMENT_REACTED` path is
  used as before, under the per-pair hide list: a person hidden from that
  household reaches it by neither path. Only an origin this household is
  not paired with is routed to. Otherwise, after a 3 s debounce (the latest state per moment and person;
  the outbox keeps one queued per peer), the reactor's household signs the
  reaction, pads it to 1 KB and seals it to the origin's key-wrap key once,
  and sends that same `MOMENT_REACTION_ROUTED` along **two** of the kept
  routes whose `via` neighbour is a confirmed peer that `peer_supports`
  v_67 — all of them when there are two or fewer, otherwise two picked at
  random afresh for each reaction. There is no delivery feedback, so the
  reactor can't learn which path drops; picking per reaction means a relay
  that drops and sits on some of the kept paths still misses the reactions
  sent around it. The origin takes the first copy and drops the other on
  its replay digest, before opening it (no WARNING, charged only to a
  replay bucket). Each relay opens its own (last)
  token, pops it and forwards to the household it names (a confirmed v_67
  peer); when that is the origin, the origin gets it with no tokens left.
  Relays keep no state.
* **The origin applies it** after the checks under [Authority](#authority):
  adds and removals in `occurred_at` order, to the millisecond, against
  the stored `reacted_at` **and** the stored removal: a removal deletes the
  reaction row and keeps a watermark in `moment_reaction_removals`
  (migration 0125), so an add that is older — late, or a replay after a
  restart wiped the in-memory replay cache — never brings it back, and an
  identical replay of the newest change is a no-op. A reactor the origin doesn't know shows
  as "Someone" — no new column.
* **Through a GFS (v_68).** A moment that came through a GFS has no mesh
  route; its reactions take the same sealed reaction back through that GFS
  to the author's household instead (`POST
  /gfs/moments/users/{author}/react`, pushed as `moment_reaction`) — see
  [`momentum_public.md` § Reactions through the GFS](momentum_public.md#reactions-through-the-gfs-v_68).
* **Degraded.** No complete route (an older origin or relay on the path, a
  first neighbour below v_67), or a moment from a GFS that can't take it (an
  older GFS, an author household that named no key-wrap key): the
  reaction stays in the reactor's household, as before. Every API item
  carries `reactions_reach` — `author` or `household` — and the SPA keeps
  React on every card and says "Reactions here are seen in your household
  only" where they can't reach.
* **Rate limits** (#1178 F14: one misbehaving household behind a relay
  must not use up the room of everyone else behind it). A relay holds
  every envelope from one downstream neighbour to **one** budget: ≤ 180 a
  minute and ≤ 30 a minute per moment — 3× one household's own rate, since
  the neighbour may be a relay carrying several households' reactions, so
  one household behind it sending junk at the full source rate leaves the
  others room. Inside that budget, a neighbour on the moment's **last
  hop** — the relay's own return token says the hop it had the moment at
  and the moment's reach (v_96), so nobody beyond that neighbour relays —
  hands over only its own reactions and is held to the *source* rate:
  ≤ 60 a minute, ≤ 10 per moment. The same token pins the token count
  (exactly the relay's hop), so a truncated chain is refused at the first
  relay. Those are the real totals: one neighbour gets ≤ 180 forwards a
  minute however its envelopes mix, and an envelope the relay refuses is
  not charged (#1197 review). The mixed budget is one size whatever the
  levels beyond the neighbour (not scaled); a token minted before (no hop
  inside; it lives until the moment expires, ≤ 30 days) keeps the rule it
  was minted under (two tokens = source rate, the cap was 3).

  The origin keeps four budgets. Before any crypto, per neighbour handing
  reactions over: a copy of a reaction it already took (the expected second
  copy, or a replay) is recognised on its replay digest — a hash over the
  ciphertext, no seal opened — and charged only to a **replay** bucket
  (≤ 600 a minute; over it, logged at WARNING; either way dropped). Every
  other envelope counts against ≤ 1200 seals opened a minute (the crypto
  backstop — each costs about what that neighbour's envelope already did
  in the §24.11 pipeline), and ≤ 600 **failures** a minute — a reaction
  that doesn't open, verify or pass a check is charged to the neighbour's
  failure bucket, never to the room its good reactions have, so junk
  through relay R (≤ 180 a minute from any one neighbour of R) doesn't stop
  R's honest reactions, and neither do replays of one genuine seal. After
  every check: ≤ 60 a minute per reactor household, charged only for a
  reaction that changed something, so a replay cannot use up that
  household's budget either.
* **Residual availability limits.** A dropping relay **anywhere on the
  path** — the first neighbour or one further on — loses what it should
  carry back. While a reactor keeps three routes and the dropper sits on
  only one, every reaction still gets through on the other picked route;
  when it sits on two of the three (e.g. upstream of two of the reactor's
  neighbours), about one reaction in three takes only those two and is
  lost (each one independently, so a lost removal can leave a stale
  reaction); when it sits on every kept route, nothing gets through. The
  reactor can't tell — there is no delivery feedback, and the UI says
  `author`. And four neighbours of one relay sending junk at its limit can
  still fill that relay's failure budget at the origin for the minute.
  All of this costs availability of reactions only — never their privacy
  or integrity.
* **Privacy residual (signed off 2026-10-25).** A relay learns that its
  direct neighbour — or that neighbour's part of the mesh — reacted to
  moment M: not who, not with what (the seal is one size), and not who else
  is beyond. No household learns any non-adjacent part of the pairing graph
  ([`principles.md`](../principles.md)). With several kept routes (#1178
  F13) the relays on every path used learn this; the origin sees one sealed
  reaction arrive from up to two of its neighbours (a household's
  reactions from up to three) and so learns the reactor's household is
  within two relays of each — the same kind of fact it had for one ("this
  reactor's household is in that neighbour's part of the mesh"), never
  which households are in between. Relays on different paths that collude
  can link the two copies of one reaction (the same ciphertext): they learn
  their neighbours' parts of the mesh share a reactor household — not who,
  not with what.

**Cost.** One reaction is one envelope of ~1.6 KB per hop of a route
(hop-encrypted sealed reaction + up to `MAX_RETURN_TOKENS` tokens; up to
`MOMENT_MAX_HOPS`, bounded by the signed reach) and goes along at most two
routes: ≤ 10 envelopes, ~16 KB (≤ 6, ~10 KB at the default reach 3) — the same order as the
create it answers. Two routes is the **typical** case, not the exception:
any reactor with two or more neighbours that hold the moment keeps two (up
to three) routes, so expect 2× the envelopes of a single path. The origin
opens only the first copy — the second is dropped on its digest before
any crypto (two copies arriving at the very same moment may both be
opened; the second is then dropped too). A sparse mesh averaging 2 hops:
60 reactions to one popular moment ≈ 240 envelopes ≈ 400 KB in total (120
/ 200 KB where a reactor has only one route), spread over the households
on the paths; coalescing caps a person who toggles at one per 3 s. A fully
connected mesh uses the direct path (one envelope). Every create grows by
~200 B (key-wrap key + binding) plus ~110 B per relay token; each stored
moment keeps ≤ 3 routes (≤ ~1 KB). Worst case per relay: 180 forwarded
envelopes a minute from each neighbour, ≤ 60 of them its own reactions —
bounded, each one forwarded envelope, nothing stored. Worst case at the
origin per neighbour a minute: ≤ 1200 seal opens, about the crypto the
same envelopes already cost in the §24.11 pipeline, plus ≤ 600 replay
digests (a hash each).

```mermaid
sequenceDiagram
    autonumber
    participant A as Origin A<br/>(author)
    participant B as Relay B<br/>(paired with A, C)
    participant C as Reactor C<br/>(not paired with A)

    A->>B: MOMENT_CREATED hop=1, origin_sig,<br/>origin_keywrap_pk/sig/suite
    Note over B: store; relay on, appending<br/>rt_B = AESGCM(k_B, exp ‖ "A")<br/>AAD "moment-return:v1|M|C"
    B->>C: MOMENT_CREATED hop=2, rt=[rt_B]
    Note over C: verify origin_sig + key-wrap binding<br/>keep route {kw, via=B, rt=[rt_B]}
    Note over C: person reacts 👏 — 3 s debounce,<br/>sign with C's identity key,<br/>pad 1 KB, seal to A's key-wrap key
    C->>B: MOMENT_REACTION_ROUTED {M, origin=A, rt=[rt_B], sealed}
    Note over B: open rt_B (AAD names C, not expired)<br/>→ prev = A = origin; rate limits
    B->>A: MOMENT_REACTION_ROUTED {M, origin=A, rt=[], sealed}
    Note over A: open seal, verify C's key → id → user id,<br/>signature, moment live + authored here,<br/>not blocked / banned / no_relay, ≤ 25 h, not replayed
    A->>A: apply in occurred_at order<br/>publish MomentReactionChanged → author notified
```

## Reaction totals (v_69)

Owner decision 10 (2026-10-25): **everyone sees the full reaction count.**
Since v_67 / v_68 a reaction reaches the author's household from paired,
2–5-hop and GFS followers alike — so only that household holds a moment's
full count; every other household holds only its own people's reactions.
The author's household therefore re-broadcasts the **totals**: per-emoji
counts (the 8 most used) and the total over every emoji — **never who
reacted**.

**When — fixed checkpoints, only on change.** The author's household looks
at its own live moments once a minute
(`MomentReactionCounts.tick`) and sends a moment's totals at
**+10 min, +6 h and +3 days** after it was made — the last only while
followers still keep the moment (`expires_at` past it) — and **only when
they changed** since its last send on the mesh. A moment nobody reacted to
sends nothing. **Paced:** at most 8 mesh updates a tick (ticks ≥ 60 s
apart — under every receiver's 10-a-minute budget per origin, with room
for delivery jitter); more due at once wait for the next ticks, a
restart's catch-up after live checkpoints. A checkpoint counts as sent only
once handed to the outbox — a send that fails stays due and is tried again
next tick. What was last sent is kept in memory only; after a restart each
own live moment of the last 24 h that has reactions gets one mesh checkpoint
(its latest due one; the GFS path only its last one — see
[`momentum_public.md`](momentum_public.md#reaction-totals-through-the-gfs-v_69)),
older ones wait for their next — so a restart costs
at most one update per moment of the last day, spread at 8 a minute (60
such moments: ~8 minutes). Public moments also go through their GFSs, on
their own checkpoints
([`momentum_public.md`](momentum_public.md#reaction-totals-through-the-gfs-v_69)).

**Wire.** New event `MOMENT_REACTIONS_COUNTED`, hop-encrypted like every
federation payload (§25.8.21 — the counts are content):

```
{moment_id, author_user_id, origin_instance_id, rev, counts: {emoji: n, …},
 total, hop_count, origin_identity_pk, counts_sig_suite: "ed25519",
 counts_sig [, no_relay: true]}
```

`rev` is the checkpoint's due time in Unix ms — when the moment was made
plus the checkpoint's offset (`checkpoint_rev`), never the clock at send.
It grows with the checkpoints, and the same checkpoint always carries the
same rev: a restart's re-send of a checkpoint a receiver already kept is
"not newer" there — dropped quietly, no budget spent — so an origin that
restarts often still gets its next checkpoint through (before this, every
re-send was a fresh clock rev, and a household restarting 4+ times a day
had its honest totals refused as over the per-moment budget). Nothing is
stored for it: the rev is derived from `created_at`. A re-send whose
counts changed since the first send of that checkpoint is not kept where
the first one was, so after a catch-up what receivers hold counts as
unknown (for a moment that had reactions at the restart): the next
checkpoint goes out whatever the totals are (even back to zero), and
brings them. A late send leaves less of the 25 h age window for an offline peer's
outbox (a catch-up's rev may already be ~18 h old); a drop there is quiet,
and the next checkpoint heals it. A mesh and a GFS
checkpoint of one moment order by when they were due (the two +10 min ones
share a rev). `counts_sig` is the
origin household's Ed25519 **identity** key over `b"moment-counts:v1:"` +
canonical JSON of every field but `hop_count` and `counts_sig`
([`crypto.md`](../crypto.md)). Sent with a
latest-only outbox key per (peer, moment): a newer update replaces one still
queued for an offline peer.

**Receiver.** Keeps the totals (`moments.reaction_summary`, migration 0127)
only when: the shape is exact (≤ 8 emoji, each one emoji of ≤ 32 bytes,
counts ≤ total); the origin is not this household and the author not one of
its people; the signature verifies against the key pinned for the origin, or
a shipped key that derives to it (§4.1.2) — an unknown suite is refused,
never defaulted; `rev` is at most 5 min ahead and at most 25 h old; the
moment is held here, live (not a tombstone, not expired), by that author
**and** that origin; and `rev` is newer than the one kept (read from the
database, so it holds across a restart). **Budgets come last:** a household
takes at most 10 new (moment, rev) a minute per origin and 4 per moment a
day (at most 3 checkpoint revs, plus one spare — a re-send repeats its
checkpoint's rev, so restarts cost nothing), charged only for totals it actually kept
or relayed — once per rev, not per copy, and per signing origin (a
household naming another origin's moment id spends only its own budget).
Every refusal above happens before a budget is touched, so a neighbour
replaying genuine old, older-than-kept or unheld totals spends nobody's
budget. A delete's tombstone wipes the totals (trigger) and refuses new
ones. Realtime: the household's open
views get a `moment.reaction_changed` hint (no reactor), except anyone who
blocked the author.

**Relay.** Like a create (`relay_inbound`): every verified copy is offered,
the seen-map relays it once per **(moment, rev)** (or again from closer),
only when this household holds the moment from the mesh or relayed its
create — as **that origin's** moment (a household that never passed the
moment on has nobody downstream who holds it; totals signed by another
household for that moment id are refused outright) — only while `rev` is
under 25 h old and newer than the last one it passed on, never a `no_relay` one
(a protected account's moment — its totals go to paired households only and
a receiver refuses one relayed), only below `min(reach, MOMENT_MAX_HOPS)`, and **only to v_69 peers**
(`peer_supports(…, MIN_FOR_MOMENT_REACTION_COUNTS)`) under the same hide
list, guardian blocks and relay policy as the moment. A copy that came only
through a GFS is never relayed to the mesh.

**Who receives totals.** The author's household sends them to **every**
confirmed v_69 peer, and each relay to every v_69 peer of its own — the
same audience a create reaches, plus any household paired since the moment
was made. A household that neither holds the moment nor relayed its create
drops them (nothing kept, nothing relayed, no budget spent), but it can read
that one update: the moment's id, author and totals — never who reacted.
Narrowing the first hop to the households that got the create would not
narrow the relays, so it is not done.

**API.** For a moment from another household whose reactions reach the
author (`reactions_reach: "author"`) the API returns the author household's
totals once it sent any — `reaction_count`, `reaction_counts` and
`reaction_totals_at` (its `rev`) — **exactly**, and the caller's own
reaction (`my_reaction`, from the rows here) marked separately, never added
on top: **never over-counted, at most one checkpoint stale.** A reaction
row keeps only its latest emoji and time, so one changed or made after the
totals can't be told from one already in them — adding it counted a changed
emoji twice (and a `rev` skewed up to 5 min did the same, or added a ninth
emoji). The next checkpoint brings the caller's reaction into the numbers.
Everywhere else — this household's own moments (every reaction is here), a
moment whose reactions stay here (`reactions_reach: "household"` keeps its
note), or no totals yet — the reactions held here.

```mermaid
sequenceDiagram
    participant A as Author household (origin)
    participant B as Paired household (v_69)
    participant C as 2 hops away (v_69)
    participant O as Paired household (v_68)
    Note over A: +10 min: totals changed since the last send
    A->>B: MOMENT_REACTIONS_COUNTED {M, rev, counts, total, hop 1, counts_sig}
    Note over A,O: never sent to a v_68 peer
    B->>B: verify counts_sig (origin key), moment held, rev newer → keep
    B->>C: same payload, hop 2 (B relayed M's create)
    C->>C: verify, keep — no relay to A or B
    Note over A: +6 h: unchanged → nothing sent
```

**Cost** (measured with the real encoders). A totals envelope is
**1.09 KB** (one emoji) to **1.21 KB** (eight, the cap); a text moment's
create ~1.6 KB.

* *31 households, fully paired:* the origin sends 30, each relays once to 28
  → **870 envelopes ≈ 0.95 MB per update**; the moment itself ≈ 1.4 MB. At
  most 3 updates a moment and only on change — typically 2 ≈ 1.9 MB ≈ 1.4
  moment-equivalents. Per-reaction relaying instead: 60 reactions × 870 ≈
  52 000 envelopes (≈ 57 MB).
* *Sparse mesh (degree ~4):* 4 + 12 + 36 = 52 (≤ ~100 with overlaps)
  envelopes ≈ **57–110 KB per update**.
* *Worst case per origin:* the receiver budgets cap what any origin can make
  a household take and relay — 10 new revs a minute, 4 per moment a day —
  and a relay replaying genuine old totals costs one signature check each,
  no budget and no relay.
* *Residual — a burst through an offline peer's outbox.* The author paces
  its sends, but a peer offline for a while gets every queued update
  (latest-only per moment) when it comes back, in one outbox drain. Past 10
  a minute from one origin the rest are refused there and wait for those
  moments' next checkpoint — stale, never wrong.

## Mermaid sequence — local author posts a moment

```mermaid
sequenceDiagram
    autonumber
    participant U as Author<br/>(HFS A)
    participant SA as MomentService<br/>(A)
    participant Bus as EventBus
    participant Fed as FederationService<br/>(A)
    participant B as Peer HFS B
    participant SB as MomentService<br/>(B)
    participant C as Peer HFS C<br/>(B's peer)
    participant D as Peer HFS D<br/>(4–5 hops from A,<br/>reach 5)

    U->>SA: POST /api/moments<br/>{content, media?, parent_moment_id?}
    SA->>SA: 15-min rate-limit check<br/>effective reach = protected ? 1 :<br/>min(person reach, household reach_max)<br/>(reply: min(own, parent's))<br/>persist row with ``reach``
    SA->>Bus: publish MomentCreated
    Bus->>Fed: outbound subscriber<br/>signs origin_sig over v1 / v2 (no_relay) /<br/>v3 (reach) bytes (A identity key)<br/>fans hop=1 to paired peers<br/>(reach 2: only ≥ v_96, reach 1: ≥ v_38)
    Fed->>B: encrypted MOMENT_CREATED (hop=1, origin=A, reach?, origin_sig)
    Note over B: §24.11 pipeline:<br/>verify, decrypt; refuse a bad reach mark<br/>store only if someone here sees it<br/>(max_hops ≥ hop, or follows the author)
    B->>SB: dispatch via _event_registry<br/>save (if kept) + republish MomentCreated
    SB-->>Fed: relay_inbound if hop < min(reach, 5)<br/>→ fan hop=2 to B's peers (skip A)<br/>reach-carrying copy only to ≥ v_96
    Fed->>C: encrypted MOMENT_CREATED (hop=2, origin=A, origin_sig verbatim)
    Note over C: sender B ≠ origin A → verify origin_sig<br/>against A pinned key (or derived pk);<br/>refuse if clamped hop max(hop,2) > reach<br/>then store-if-seen + relay at max(hop,2)+1
    C-->>D: … via further relays (hop 3 → 4 → 5):<br/>a hop-4–5 copy only if D advertised<br/>moment_look_hops ≥ that hop (v_96; a delete<br/>also to a v_96 peer whose look is unknown)
    Note over D: nobody here looks 4 hops<br/>and nobody follows the author?<br/>→ forward within reach, keep nothing
```

## Notifications

``NotificationService`` subscribes to the moment + follow bus
events and writes a :class:`Notification` row to the recipient's
bell when:

| Event                          | Recipient                | Type                |
|--------------------------------|--------------------------|---------------------|
| ``MomentReactionChanged``      | The moment author        | ``moment_reacted``  |
| ``MomentCreated`` (with parent)| The parent moment author | ``moment_replied``  |
| ``UserFollowed``               | The followed user        | ``user_followed``   |

A reaction is an in-app row only, grouped per moment, never a push (D13);
a reply and a follow push.

A protected parent author is not notified of a reply from outside its
household and paired households (``hop_count > 1`` or through a GFS) — the
reply is hidden from it too. Cleared reactions (``emoji is None``) don't fire a new
notification — the original reaction was the signal. Self-
reactions, self-replies, and self-follows are silent. Recipients
who live on a peer instance get the notification on *their*
instance after the federation event lands, not on the actor's
instance.

A reply notification links to the moment it answers with the reply
picked out (``/momentum/{parent_id}?reply={reply_id}``): the moment page
scrolls to it. Opening a reply's own ``/momentum/{reply_id}`` goes there
too; when the moment is gone the page shows the reply alone, saying so.
``/momentum/{id}/reply`` is the moment page with its reply field focused —
the one place a reply is written.

## Block + report

* **Block.** The viewer's personal block list (``user_blocks``) is
  consulted by ``moment_repo.list_visible_to`` so a blocked author's
  moments never surface — same plumbing the Highlights pillar uses.
  A thread follows the same rule per reply: ``list_replies`` and the
  ``reply_count`` from ``count_engagement_for`` take the viewer and
  apply the inbox filter without its 24-hour window (personal block,
  guardian block both ways, ``max_hops``, only household and paired
  replies for a protected account), so a hidden person's reply neither shows nor
  counts, and an older reply stays as long as its thread is readable.
* **Report.** ``POST /api/moments/{id}/report`` files a
  ``content_reports`` row with ``target_type='moment'``. The same
  table also accepts ``target_type='highlight'`` (filed via
  ``POST /api/highlights/{id}/report``) so admin triage runs through one
  queue at ``/api/admin/reports?status=pending``.

## Implementation pointers

- Schema: `socialhome/migrations/0001_initial.sql` — `moments`,
  `moment_reactions`, `user_follows`. ``moments.author_user_id`` is
  plain text (no FK) so federated remote-author rows live alongside
  local rows. `0057_moment_tombstone.sql` adds `moments.deleted_at`
  (delete tombstones). `0124_moment_saves.sql` adds `moment_saves`
  (saved moments, decision 6b). `0125_moment_reaction_route.sql` adds
  `moments.reaction_route` (v_67). `0127_moment_reaction_summary.sql` adds
  `moments.reaction_summary` (v_69). `0154_moment_reach.sql` adds
  `moments.reach` (v_96, NULL = 3).
- Reach (v_96): signed marks and the reach of a payload
  ``socialhome/moment_origin.py`` (``sign_moment_origin`` /
  ``verify_moment_origin`` over the v1 / v2 / v3 bytes,
  ``moment_reach_of``, ``reach_marks_of``, ``moment_hop_of`` — the relay
  clamp); effective reach on create / delete and the household maximum
  ``MomentService`` (``effective_reach``, ``set_reach_max``); person reach
  ``services/user_preferences.py`` (``moments.reach``); relay rule
  ``hop < min(reach, MOMENT_MAX_HOPS)``, version gates and the hop-4–5
  look gate in ``MomentFederationOutbound.relay_inbound``; storage rule
  ``SqliteMomentRepo.has_visible_recipient``; the look
  ``SqliteMomentRepo.moment_look_hops``, advertised by
  ``services/capabilities_outbound.py``, kept by
  ``federation/federation_service.py`` (``peer_moment_look_hops``) from
  ``services/federation_inbound/pairing.py`` and re-learned at startup by
  ``services/capability_resync.py``; relayed outbox keys
  ``domain/federation_retention.py`` (``moment-relay:``), evicted first by
  ``repositories/outbox_repo.py``. Release-blocker tests
  ``tests/protocol/test_moment_reach.py`` and
  ``tests/protocol/test_moment_forward_only.py``.
- Per-author relay cap: ``MomentFederationOutbound._author_budget_allows``
  (``MOMENT_RELAY_PER_RATE_WINDOW`` over ``domain/moment.py``
  ``MOMENT_RATE_WINDOW`` / ``moment_rate_slot``; ``MOMENT_RELAY_AUTHOR_CAP``
  for replies and deletes) on the shared ``socialhome/rate_limiter.py``
  (``max_keys``).
- Domain: `socialhome/domain/moment.py` (caps + dataclasses);
  events at `socialhome/domain/events.py`.
- Repo: `socialhome/repositories/moment_repo.py`.
- Service: `socialhome/services/moment_service.py`.
- Outbound federation:
  ``socialhome/services/moment_federation_outbound.py``.
- Reactions through a GFS (v_68): `services/moment_reaction_gfs.py`
  (follower side), `MomentReactionRouter.on_gfs_reaction` (author side) —
  see [`momentum_public.md`](momentum_public.md#reactions-through-the-gfs-v_68)
- Reaction totals (v_69): signature ``socialhome/moment_counts.py``;
  checkpoints, receiver and GFS hand-off
  ``socialhome/services/moment_reaction_counts.py`` (registers
  ``MOMENT_REACTIONS_COUNTED``); relay in
  ``MomentFederationOutbound.relay_inbound`` / ``fan_counts``.
- Routed reactions (v_67): wire + crypto
  ``socialhome/federation/moment_reaction_route.py``; reactor / relay /
  origin ``socialhome/services/moment_reaction_router.py``.
- Inbound federation: handler block in
  ``socialhome/services/federation_inbound_service.py`` (registered
  by ``attach_to`` for the four ``MOMENT_*`` event types;
  ``MOMENT_REACTION_ROUTED`` is registered by ``MomentReactionRouter``). Calls
  ``moment_outbound.relay_inbound`` for the relay step.
- Realtime push:
  ``socialhome/services/realtime_service.py`` — broadcasts
  ``moment.created`` / ``moment.deleted`` to the household and
  ``moment.reaction_changed`` only to the author's WS sessions — and (v_69)
  a reactor-free ``moment.reaction_changed`` to the household when newer
  totals arrive for a moment held here.
- Routes: `socialhome/routes/moments.py` (incl. `GET /api/moments/limits`
  with `reach` / `reach_max` and `PUT /api/admin/moments/reach-max`, v_96).
- Retention scheduler:
  `socialhome/infrastructure/moment_retention_scheduler.py`.
- Frontend: `client/src/features/momentum/`,
  `client/src/store/blocks.ts` (re-used).

## Spec refs

- §24.11 inbound validation pipeline (encryption-first applies).
- §25.8.21 every field encrypted unless required for routing.
- §Momentum (this page) for the retention + relay model, and
  [Reach](#reach--how-far-a-persons-moments-go-v_96) (owner decisions
  2026-11-23) for the per-person reach, the household maximum, the
  hop-4–5 look bound and the store-only-if-seen rule.
- [`capabilities.md`](./capabilities.md) v_96
  (`FederationCapability.MIN_FOR_MOMENT_REACH`) for the older-peer
  fallbacks.
