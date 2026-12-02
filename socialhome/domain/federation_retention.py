"""§4.4.7 outbox retention policy — which queued federation events expire,
and when. NEVER_DROP events (security / structural state the receiver must
eventually see) never expire and retry indefinitely; all others get a 7-day
TTL from enqueue, after which the receiver rebuilds state via the sync
protocols rather than the outbox replaying a week-stale event. Call
negotiation (:data:`SHORT_LIVED`) gets two minutes instead, a moment's
delete (:data:`LONG_LIVED`, v_66) thirty days, and current state — online
status, a space-map pin — is queued latest-only (:func:`supersede_key`)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from .federation import FederationEventType
from .moment import MOMENT_MAX_LIFETIME_DAYS

#: The outbox's base retry schedule in seconds — index == attempt number
#: after the first failure. The last entry is the ceiling.
BACKOFF_SECONDS: tuple[int, ...] = (
    5,
    10,
    20,
    40,
    80,
    160,
    320,
    640,
    1280,
    2560,
    5120,
    10240,
    14400,
)

#: Max attempts before an outbox entry is moved to ``failed`` (or, for
#: :data:`NEVER_DROP` / long-lived, pinned at the ceiling backoff — and left
#: out of the v_91 seat ordering). Matches the length of
#: :data:`BACKOFF_SECONDS`.
MAX_ATTEMPTS: int = len(BACKOFF_SECONDS)

#: Event types that must NEVER be marked ``failed`` regardless of attempt
#: count (§4.4.7).  These carry security or structural state — admin key
#: shares, bans, unpair signals, key revocations — that the receiver
#: must eventually see, even if the peer is offline for weeks.  Instead
#: of giving up after ``MAX_ATTEMPTS``, the OutboxProcessor keeps retrying
#: on the ceiling backoff (4 hours) indefinitely; these rows are enqueued
#: with ``expires_at = NULL`` so the retention sweep skips them too.
NEVER_DROP: frozenset[FederationEventType] = frozenset(
    {
        FederationEventType.SPACE_MEMBER_BANNED,
        FederationEventType.SPACE_MEMBER_UNBANNED,
        FederationEventType.SPACE_MEMBER_ROLE_CHANGED,
        FederationEventType.SPACE_REMOTE_ADMIN_KICK,
        FederationEventType.SPACE_KEY_EXCHANGE,
        FederationEventType.SPACE_KEY_EXCHANGE_REKEY,
        FederationEventType.SPACE_ADMIN_KEY_SHARE,
        FederationEventType.SPACE_AUTHORITY_ROTATED,
        FederationEventType.SPACE_DISSOLVED,
        FederationEventType.UNPAIR,
    }
)

#: Hard ceiling on PENDING outbox rows per peer. When a peer is over this,
#: enqueue evicts its oldest *droppable* (non-NEVER_DROP) pending row before
#: inserting the new one, so a permanently-offline peer plus a busy space
#: can't flood the outbox. Ordinary events are best-effort (the receiver
#: rebuilds via sync), so dropping the oldest to keep the freshest state is
#: the right trade; NEVER_DROP rows are never evicted.
MAX_PENDING_PER_PEER = 1000

#: Ordinary (non-NEVER_DROP) outbox entries live this long before the prune
#: sweep marks them failed (§4.4.7).
RETENTION_DAYS = 7

#: How long a terminal (failed) outbox row is kept for operator diagnostics
#: before the prune sweep deletes it. Failures (give-up at MAX_ATTEMPTS, 4xx
#: PERMANENT, or expired-past-retention) flip the row to ``failed``; this
#: window lets an operator see recent delivery failures before they're purged.
TERMINAL_GRACE: timedelta = timedelta(hours=24)


#: Call negotiation (§26.8): a call rings for 90 s
#: (``call_service.RINGING_TTL_SECONDS``), so an offer, answer, candidate,
#: busy or decline still queued after a couple of minutes describes a call
#: that is already over — delivering it hours later only rings a dead call
#: or fills the peer's outbox slots. The ladder (5 / 10 / 20 / 40 s) still
#: gets four retries in. ``CALL_HANGUP`` / ``CALL_END`` keep the ordinary
#: TTL: one per call, and the far side's call record waits for it.
SHORT_LIVED: frozenset[FederationEventType] = frozenset(
    {
        FederationEventType.CALL_OFFER,
        FederationEventType.CALL_ANSWER,
        FederationEventType.CALL_DECLINE,
        FederationEventType.CALL_BUSY,
        FederationEventType.CALL_ICE,
        FederationEventType.CALL_ICE_CANDIDATE,
        FederationEventType.CALL_QUALITY,
    }
)

#: Never queued, never held against the peer (N2): a trickled ICE candidate
#: that did not go through at once is worthless later (the handshake moved
#: on), and a failed one must not mark a paired household unreachable —
#: its candidates ride whatever path is up, best effort.
#: A link's OFFER / ANSWER too (Fable round 3, I7): one queued while its
#: candidates were dropped would arrive without them — the side that sent
#: it aborts the handshake instead, and the next send dials again.
BEST_EFFORT: frozenset[FederationEventType] = frozenset(
    {
        FederationEventType.FEDERATION_RTC_ICE,
        FederationEventType.FEDERATION_RTC_OFFER,
        FederationEventType.FEDERATION_RTC_ANSWER,
    }
)

#: How long a :data:`SHORT_LIVED` entry stays queued.
SHORT_LIVED_TTL: timedelta = timedelta(minutes=2)

#: Online status transitions (``USER_ONLINE`` / ``USER_IDLE`` /
#: ``USER_OFFLINE``) — one person's current state, of which only the latest
#: is worth delivering.
_ONLINE_STATUS: frozenset[FederationEventType] = frozenset(
    {
        FederationEventType.USER_ONLINE,
        FederationEventType.USER_IDLE,
        FederationEventType.USER_OFFLINE,
    }
)


#: Events that must still arrive after a long absence, but not forever (v_66).
#: A moment lives up to 30 days at a follower (v_65) — and the next release
#: keeps saved copies past that — while the ordinary ladder gives up after
#: ~10 h, so a ``MOMENT_DELETED`` to a household offline for a weekend was
#: lost and the moment stayed on its screen. These keep retrying on the
#: ceiling backoff (like :data:`NEVER_DROP`) until :data:`LONG_LIVED_TTL`
#: from enqueue, and stay evictable under :data:`MAX_PENDING_PER_PEER`
#: (unlike it). Every relay hop enqueues its own copy, so a delete crosses
#: the mesh even when the households between are offline for weeks.
LONG_LIVED: frozenset[FederationEventType] = frozenset(
    {FederationEventType.MOMENT_DELETED}
)

#: How long a :data:`LONG_LIVED` entry stays queued — a moment's longest
#: life.
LONG_LIVED_TTL: timedelta = timedelta(days=MOMENT_MAX_LIFETIME_DAYS)

#: Relayed :data:`LONG_LIVED` deletes one peer's queue holds per origin
#: household (adversarial review F2). A paired household can sign deletes
#: for made-up ids under its own origin; each is new here, so we relay it,
#: and an offline peer used to get every one as a 30-day row (up to
#: :data:`MAX_PENDING_PER_PEER`, evicting our own events). Past this many
#: pending from one origin, a relayed delete is queued in the ordinary class
#: (:data:`RETENTION_DAYS`, given up at the outbox's ``MAX_ATTEMPTS``). Our
#: own deletes are never capped. A household deleting more than this many
#: moments while one peer is away for over ~10 h is past any honest use.
MAX_LONG_LIVED_RELAYED_PER_ORIGIN: int = 100

#: Outbox keys (the local-only ``supersede_key`` column) of a queued
#: ``MOMENT_DELETED``: who signed it, and so which class it is in. A key
#: makes the row latest-only per (peer, origin, moment) too — the same delete
#: queued twice is one row.
OWN_DELETE_KEY_PREFIX: str = "moment-delete:own:"
RELAYED_DELETE_KEY_PREFIX: str = "moment-delete:relay:"
#: …a relayed one past :data:`MAX_LONG_LIVED_RELAYED_PER_ORIGIN`: ordinary.
CAPPED_DELETE_KEY_PREFIX: str = "moment-delete:relay-capped:"
#: What every relayed delete's key (long-lived or capped) starts with — the
#: rows the per-peer cap evicts first.
ANY_RELAYED_DELETE_KEY_PREFIX: str = "moment-delete:relay"

#: v_96 (F5) — outbox key prefix of a moment create or totals update this
#: household only relays for another origin: ``moment-relay:<kind>:<origin>:
#: <moment id>`` (:func:`relayed_moment_key`). Latest-only per (peer, kind,
#: moment), and evicted first under the per-peer cap, so strangers' moments
#: queued for an offline peer never push out this household's own events.
RELAYED_MOMENT_KEY_PREFIX: str = "moment-relay:"

#: Outbox key prefix of a route leg this household passes on as pure
#: transit — a ``SPACE_ROUTE_STALE`` nack, or a ``SPACE_ROUTED`` leg of a
#: space it holds no seat in (``SpaceRoutedHandler._pure_transit``):
#: ``routed-relay:<leg id>`` (:func:`relayed_route_key`). One key per leg —
#: a key is latest-only per peer, so two legs must never share one — and
#: evicted first under the per-peer cap, so transit legs queued for an
#: offline hop never push out this household's own events. A leg of a
#: space we are in (members are equal on any path) gets none.
RELAYED_ROUTE_KEY_PREFIX: str = "routed-relay:"

#: Key prefixes of the rows the per-peer cap evicts before any other (oldest
#: first among them): every relayed delete, create and totals update, and
#: every route leg relayed for another origin.
EVICT_FIRST_KEY_PREFIXES: tuple[str, ...] = (
    ANY_RELAYED_DELETE_KEY_PREFIX,
    RELAYED_MOMENT_KEY_PREFIX,
    RELAYED_ROUTE_KEY_PREFIX,
)


def relayed_route_key(leg_id: str) -> str:
    """The outbox key of one relayed route leg — *leg_id* unique per leg
    (local only, never on the wire)."""
    return f"{RELAYED_ROUTE_KEY_PREFIX}{leg_id}"


def relayed_moment_key(kind: str, origin_instance_id: str, moment_id: str) -> str:
    """The outbox key of a relayed moment row — *kind* ``create`` or
    ``counts`` — for *origin_instance_id*'s *moment_id* (local only)."""
    return f"{RELAYED_MOMENT_KEY_PREFIX}{kind}:{origin_instance_id}:{moment_id}"


def moment_delete_key(
    event_type: FederationEventType, payload: dict, *, own_instance_id: str
) -> str | None:
    """The outbox key of a ``MOMENT_DELETED`` *payload* — ours, or relayed
    for its origin — or ``None`` for any other event (or one missing its
    ids)."""
    if event_type not in LONG_LIVED:
        return None
    origin = payload.get("origin_instance_id")
    moment_id = payload.get("moment_id")
    if not (isinstance(origin, str) and origin and isinstance(moment_id, str)):
        return None
    if not moment_id:
        return None
    if origin == own_instance_id:
        return f"{OWN_DELETE_KEY_PREFIX}{moment_id}"
    return f"{relayed_delete_prefix(origin)}{moment_id}"


def relayed_delete_prefix(origin_instance_id: str) -> str:
    """What the key of every long-lived delete relayed for
    *origin_instance_id* starts with."""
    return f"{RELAYED_DELETE_KEY_PREFIX}{origin_instance_id}:"


def capped_delete_key(origin_instance_id: str, moment_id: str) -> str:
    """The key of a relayed delete queued past its origin's cap."""
    return f"{CAPPED_DELETE_KEY_PREFIX}{origin_instance_id}:{moment_id}"


def is_long_lived(event_type: FederationEventType, key: str | None) -> bool:
    """Whether a queued entry keeps retrying on the ceiling backoff until its
    :data:`LONG_LIVED_TTL`: a :data:`LONG_LIVED` event not queued past its
    origin's cap. (An entry with no key was queued before keys existed.)"""
    if event_type not in LONG_LIVED:
        return False
    return key is None or not key.startswith(CAPPED_DELETE_KEY_PREFIX)


def admin_seed_key_prefix(space_id: str) -> str:
    """The outbox-key prefix of every queued ``SPACE_ADMIN_KEY_SHARE`` for
    *space_id* (:func:`supersede_key`) — what an authority rotation drops."""
    return f"admin-seed:{space_id}:"


def supersede_key(
    event_type: FederationEventType,
    *,
    space_id: str | None,
    payload: dict,
) -> str | None:
    """The latest-only key of an outbox entry, or ``None`` (kept as is).

    Some events carry *state*, not history: a person's online status, a
    person's pin on a space map, a voter's selection in a space poll
    (``SPACE_POLL_VOTE_CAST`` carries the whole selection; since v_94 the
    receiver orders it by its stamp, so an older one landing late no longer
    wins — the key only saves the slot). For those a newer send makes every
    queued older one worthless — and, where the receiver keeps no stamp,
    harmful: delivered after it, the older one overwrites the newer state
    at the peer — and every queued copy takes a
    slot of the per-peer cap that a DM or a post would otherwise keep. So
    the outbox holds at most one pending row per (peer, key): a new one
    replaces it, and a newer one delivered directly drops it.

    A space's roster snapshot to one household is state too (per space
    and part).

    The key is local-only (an outbox column, never on the wire)."""
    if event_type is FederationEventType.SPACE_POLL_VOTE_CAST:
        post_id, voter = payload.get("post_id"), payload.get("voter_user_id")
        if not (
            space_id
            and isinstance(post_id, str)
            and post_id
            and isinstance(voter, str)
            and voter
        ):
            return None
        return f"poll-vote:{space_id}:{post_id}:{voter}"
    if event_type is FederationEventType.SPACE_ADMIN_KEY_SHARE:
        # Only the newest seed share of a space is worth delivering (an
        # older one carries the seed of a retired key); a rotation drops
        # every queued one by this prefix so none lands after a revocation.
        return f"{admin_seed_key_prefix(space_id)}seed" if space_id else None
    if event_type is FederationEventType.SPACE_SYNC_PAGE:
        # Only the newest signed page of a space is worth delivering: an
        # offline member household gets just that one (sync pages push).
        return f"sync-page:{space_id}" if space_id else None
    if event_type is FederationEventType.SPACE_ROSTER_SNAPSHOT:
        # The host's whole roster for one space, to one household: a newer
        # one makes a queued older one worthless (the receiver merges by
        # version, so only the slot is saved). Per part — a multi-part
        # send's parts replace the older send's same-numbered parts.
        part = payload.get("part", 0)
        if not space_id or not isinstance(part, int) or isinstance(part, bool):
            return None
        if payload.get("entries") == []:
            # A credentials-only snapshot (no roster entry — a real roster
            # is never empty): its own slot, outside the roster prefix, so
            # it never replaces or drops a queued roster snapshot.
            return f"roster-credentials:{space_id}"
        return f"{roster_snapshot_key_prefix(space_id)}{part}"
    user_id = payload.get("user_id")
    if not isinstance(user_id, str) or not user_id:
        return None
    if event_type in _ONLINE_STATUS:
        return f"online:{user_id}"
    if event_type is FederationEventType.SPACE_LOCATION_UPDATED and space_id:
        return f"location:{space_id}:{user_id}"
    if event_type is FederationEventType.SPACE_POST_REACTION and space_id:
        # v_93 — one person's reaction with one emoji on one post: its
        # latest toggle is all a peer needs (receivers order by the stamp
        # anyway), so a flood of toggles holds one slot, not one per click.
        post_id, emoji = payload.get("post_id"), payload.get("emoji")
        if isinstance(post_id, str) and post_id and isinstance(emoji, str) and emoji:
            return f"reaction:{space_id}:{post_id}:{user_id}:{emoji}"
    return None


def roster_snapshot_key_prefix(space_id: str) -> str:
    """What the outbox key of every queued ``SPACE_ROSTER_SNAPSHOT`` part
    of *space_id* starts with — a new snapshot drops them all first, so a
    shorter send never leaves an older one's higher parts behind."""
    return f"roster-snapshot:{space_id}:"


def retention_expires_at(
    event_type: FederationEventType, *, now: datetime | None = None
) -> str | None:
    """ISO-8601 expiry for a freshly-enqueued outbox entry, or ``None`` for
    NEVER_DROP events (which retry indefinitely)."""
    if event_type in NEVER_DROP:
        return None
    base = now or datetime.now(UTC)
    if event_type in SHORT_LIVED:
        return (base + SHORT_LIVED_TTL).isoformat()
    if event_type in LONG_LIVED:
        return (base + LONG_LIVED_TTL).isoformat()
    return (base + timedelta(days=RETENTION_DAYS)).isoformat()
