"""Sync initiation scheduler (§25.6).

Triggers:

1. **Event-driven** — on :class:`PairingConfirmed` enqueue a P4 initial
   sync for every space we know the peer is a member of.
2. **Periodic** — every :data:`PERIODIC_INTERVAL_SECONDS` walk the set
   of confirmed peers and enqueue a P6 incremental sync per shared
   space (unless we're already in the quiet window from the last tick).
3. **On-demand** — called directly from the admin route when a user
   hits "Sync now".
4. **Mesh catch-up** — a space whose host is reachable only over the
   mesh is invisible to triggers 1 and 2 (both walk CONFIRMED peers),
   so a restart would leave it permanently un-synced: the requester's
   ``sync_id`` and the host's route cache both live in RAM. Startup and
   every periodic tick re-issue ``SPACE_SYNC_BEGIN`` for any such space
   that has not yet been seen to complete (#648).
5. **Deferred** — a provider caps concurrent syncs per household (S-6),
   so a household that restarts and asks one host for more spaces than
   the cap gets ``too_many_sessions`` for the rest. The requester's
   federation service turns that into :class:`SpaceSyncDeferred` and the
   scheduler asks again after :data:`DEFERRED_SYNC_RETRY_S` (growing,
   at most :data:`MAX_DEFERRED_SYNC_RETRIES` until that space completes),
   in the mode the refused BEGIN asked for — a periodic sync stays
   ``"incremental"``. A stream whose DataChannel closed before its
   sentinel (the provider restarted mid-stream) is asked again the same
   way (``reason="interrupted"``). A rate-limited BEGIN (``rate_limited``)
   is left to the periodic tick.
6. **Authority epoch echo** (v_46) — a BEGIN to a space's owner carries
   the ``authority_epoch_echo`` the attached builder returns
   (:meth:`attach_authority_echo`), and :class:`SpaceAuthorityEchoDue`
   sends one to the owner right away.
7. **Mesh-only version announcement** — the same mesh sweep hands each
   household we reach only over the mesh — the hosts of the spaces we
   joined, and every member household of a space one of our people is a
   member of (hosted here or elsewhere) — to the attached announcer
   (:meth:`attach_mesh_announce`) once per process, so it learns our
   version + identity key: a host can deliver our writer cert (migration
   0078), and any member household's version-gated broadcast reaches us.
   A household no route reaches after :data:`MAX_MESH_ANNOUNCE_ATTEMPTS`
   attempts is tried only every :data:`MESH_ANNOUNCE_SLOW_EVERY` sweeps.
   When a seat gives a household its first member row here (it joined
   mid-run), :meth:`nudge_mesh_announce` runs this pass at once.
8. **Per-provider slots** — every BEGIN this scheduler sends holds one of
   the provider's :data:`MAX_ACTIVE_SESSIONS_PER_INSTANCE` slots until its
   ``SpaceSyncComplete`` (or deferral, or :data:`INFLIGHT_BEGIN_TTL_S`). A
   sync asked for while all are held waits — one entry per space, the
   stronger mode and the more urgent priority kept — and goes when one
   frees, so a periodic tick over many shared spaces is never refused.
9. **Joined** — one of our people took a seat in a space hosted by a
   paired household — an accepted invitation, a redeemed invite link or an
   approved join request, all of which publish :class:`SpaceMemberJoined`:
   ask it for the space now, not at the next periodic tick, unless a
   stream from it already applied cleanly here. A host reachable only
   over the mesh is the accept's own ``begin_mesh_catchup_sync``, or else
   the periodic mesh catch-up (trigger 4).
11. **Inviter re-proof** — the space key rotated and this household was
    invited by a delegated admin (:class:`SpaceInviterReproofDue`): that
    admin gets the incremental BEGIN now; its sentinel's inviter proof for
    the new key makes it count as host here again (migration 0093).
10. **Host offline: trusted helpers** (v_92) — for every space this
    household holds a member seat in but does not host, a round's BEGIN to
    the household acting as host — from the moment it actually goes out
    (not when queued; a parked or skipped BEGIN expects no answer) — waits
    :data:`HOST_ANSWER_WAIT_S` (fixed) for its answer
    (:class:`~.host_contact.HostContact`, marked by the receiver — an empty
    session's sentinel counts — and by any signed refusal of the BEGIN). No
    answer: the hosts are recorded unreachable (the sync status, migration
    0150, :meth:`SpaceSyncScheduler.attach_status`), and — unless we hold
    the space's roster authority (host-equivalent: nothing to fall back
    from) — ONE trusted helper (:mod:`.trusted_helpers`: a live ``admin`` /
    ``moderator`` seat household at v_92 other than us and the host,
    sorted, starting at a stable per-household offset so a space's members
    spread over its helpers, one step further each round; none at v_92 →
    wait for the host) gets
    ``SPACE_SYNC_RESUME`` since the newest of: the host last heard, the
    newest row this household held from that helper's people BEFORE this
    process started minus :data:`HELPER_OVERLAP_S` (read from the database,
    so a restart or a rotation to another helper never replays more than
    that helper's gap, and a live post landing after a restart cannot move
    it past the gap), ``RESUME_MAX_AGE_S`` ago — never later than now: its
    own people's rows and their files. The round also marks the host silent
    (``HostContact.went_silent``, with the households it waited on) until
    one of them answers a BEGIN or sends any verified event of the space.
    v_95 (sync pages Phase 3): the same round tells the page service
    (:meth:`SpaceSyncScheduler.attach_host_silent`), which fetches what the
    newest signed page proves we lack from ANY member household — every
    row verified against the page, so not only the helper's own people's.
    The host is still
    asked first every tick — a mesh-only host too, with the small
    incremental BEGIN once its full catch-up completed or hit its cap
    (:meth:`SpaceSyncScheduler._mesh_incremental`). Every member alike —
    paired, mesh or GFS-reached.

Follows the `_stop: asyncio.Event` lifecycle (CLAUDE.md "Schedulers").
"""

from __future__ import annotations

import asyncio
import logging
import os
import time
import uuid
from collections import OrderedDict
from collections.abc import Awaitable, Callable, Iterable
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Protocol

from ....domain.events import (
    PairingConfirmed,
    SpaceAuthorityEchoDue,
    SpaceInviterReproofDue,
    SpaceMemberJoined,
    SpaceSyncComplete,
    SpaceSyncDeferred,
)
from ....domain.federation import (
    FederationEventType,
    InstanceSource,
    PairingStatus,
    RemoteInstance,
)
from ....domain.federation_capabilities import FederationCapability
from ....domain.space import Space, SpaceType
from ....infrastructure.event_bus import EventBus
from ....infrastructure.reconnect_queue import P1_SECURITY, P4_DM, P6_PRODUCTIVITY
from ...host_equivalence import acting_hosts, member_household_here
from ...sync_manager import MAX_ACTIVE_SESSIONS_PER_INSTANCE
from .resume import RESUME_MAX_AGE_S
from .trusted_helpers import helper_offset, trusted_helpers

if TYPE_CHECKING:
    from ....infrastructure.reconnect_queue import ReconnectSyncQueue
    from ....repositories.federation_repo import AbstractFederationRepo
    from ....repositories.space_remote_member_repo import (
        AbstractSpaceRemoteMemberRepo,
    )
    from ....repositories.space_repo import AbstractSpaceRepo
    from ....repositories.space_sync_watermark_repo import (
        AbstractSpaceSyncWatermarkRepo,
    )
    from ...federation_service import FederationService
    from ...sync_manager import SyncSessionManager

log = logging.getLogger(__name__)


#: 30 minutes between periodic ticks — comfortably under the S-6 5/h
#: per (instance, space) rate limit.
PERIODIC_INTERVAL_SECONDS: float = 30 * 60

#: Idle time (no chunk moved — ``SyncSessionRecord.last_activity``) past
#: which an in-memory sync session is considered abandoned and reaped by
#: the periodic tick (§25.6 backstop for the never-emitted
#: ``SPACE_SYNC_COMPLETE``). Idle, not age: a big stream may run longer
#: than this and is kept while it makes progress. With the periodic tick a
#: leaked session lives at most ~PERIODIC_INTERVAL_SECONDS + this TTL.
STALE_SESSION_TTL_SECONDS: float = 1800.0

#: Delay before the startup mesh catch-up sweep. Long enough for the
#: ``INSTANCE_CAPABILITIES_UPDATED`` exchange to have settled (so
#: ``is_confirmed_peer`` and ``peer_supports`` answer truthfully) and for
#: the mesh's confirmed-peer set to be reachable, short enough that a
#: restarted household isn't waiting a full periodic interval for the
#: metadata it is missing.
STARTUP_MESH_CATCHUP_DELAY_SECONDS: float = 45.0

#: Cap on *delivered* mesh catch-up BEGINs per (space, host) per process
#: lifetime. The host enforces 5/h per (instance, space) itself; this keeps a
#: crash-looping host from burning that budget and starving a real sync later.
#: Only BEGINs that actually shipped count — a ``no_route`` never reached the
#: host and so never touched its budget (#648).
MAX_MESH_CATCHUP_ATTEMPTS: int = 3

#: Failed version announcements to one mesh-only household before the sweep
#: slows down for it: it no longer counts as pending (the startup retries
#: end) and is tried only every :data:`MESH_ANNOUNCE_SLOW_EVERY` sweeps. It
#: is never given up — a household that comes online needs our version, or
#: its version-gated broadcasts skip us.
MAX_MESH_ANNOUNCE_ATTEMPTS: int = 3
#: With the 30-minute tick: one route probe per household every 4 hours.
MESH_ANNOUNCE_SLOW_EVERY: int = 8

#: First delay before asking a provider again for a sync it deferred for
#: lack of a slot; the n-th retry waits n times this. Long enough for the
#: provider's concurrent syncs to us to finish (an initial stream takes
#: seconds), short enough that a restarted household catches up in a minute
#: or two rather than at the next 30-minute tick.
DEFERRED_SYNC_RETRY_S: float = 20.0

#: Retries of one deferred (space, provider) sync before the periodic tick
#: is left to pick it up. Reset when that sync completes. A capacity
#: refusal spends none of the provider's 5 / h budget.
MAX_DEFERRED_SYNC_RETRIES: int = 6

#: How long a BEGIN we sent holds one of the provider's
#: :data:`MAX_ACTIVE_SESSIONS_PER_INSTANCE` slots in our own count when its
#: end never reaches us (an ICE failure, a lost ``__complete__``). Past it
#: the slot is taken back: a host that is in fact still busy answers
#: ``too_many_sessions`` and the deferral asks again — the cap can delay a
#: sync, never wedge one. A periodic stream normally ends in seconds.
INFLIGHT_BEGIN_TTL_S: float = 120.0

#: Which request wins when one space is asked for twice while it waits for
#: a slot — the one that streams more.
_MODE_RANK: dict[str, int] = {"incremental": 0, "initial": 1, "full": 2}

#: Delays between startup sweep passes, in seconds. A household that has just
#: rebooted cannot route anywhere yet: the confirmed-peer transports are still
#: coming up, so ``discover_route`` returns None and the BEGIN fails with
#: ``no_route``. That is transient and must be retried in seconds — waiting
#: for the next 30-minute tick is what left a restarted mesh member empty even
#: with the trigger in place. Bounded and finite: after the last pass the
#: periodic tick is the backstop.
STARTUP_MESH_CATCHUP_RETRY_DELAYS_S: tuple[float, ...] = (15.0, 30.0, 60.0, 120.0)

#: How long after this round's BEGIN to a space's host the scheduler waits
#: for its answer (trigger 10) before it asks a trusted helper instead.
#: Fixed — never random: a stream that is answered begins in seconds.
HOST_ANSWER_WAIT_S: float = 120.0

#: A helper resume reaches back to the newest row this household holds from
#: that helper's people minus this overlap — rows written around it are
#: replayed again, everything older is not. Files the requester still lacks
#: arrive when someone opens them (``SPACE_MEDIA_WANTED``).
HELPER_OVERLAP_S: float = 5 * 60.0


class _HostContact(Protocol):
    def now(self) -> float: ...

    def heard(self, space_id: str) -> None: ...

    def heard_since(self, space_id: str, t: float) -> bool: ...

    def last_heard_iso(self, space_id: str) -> str | None: ...

    def went_silent(self, space_id: str, hosts: Iterable[str]) -> None: ...


class _SyncStatus(Protocol):
    async def host_unreachable(self, space_id: str, hosts: Iterable[str]) -> None: ...


class _NewestFrom(Protocol):
    async def __call__(
        self, space_id: str, instance_id: str, *, upto: tuple[int, int] | None = None
    ) -> str | None: ...


class _ResumeSender(Protocol):
    async def send_request(
        self, *, space_id: str, instance_id: str, since: str
    ) -> bool: ...


#: ``(space, helper)`` pairs whose last successful ask is remembered.
MAX_HELPER_ASKS_TRACKED: int = 4096


def _parse_utc(iso: str | None) -> datetime | None:
    if not iso:
        return None
    try:
        at = datetime.fromisoformat(iso)
    except ValueError:
        return None
    return at if at.tzinfo is not None else at.replace(tzinfo=UTC)


def _resume_since(
    last_heard_iso: str | None,
    newest_row_iso: str | None,
    last_ask: datetime | None,
) -> str:
    """Where a helper resume starts: the newest of when the host was last
    heard, the newest row held here (stored before this process started —
    the caller's boot marks) from the helper's people minus
    :data:`HELPER_OVERLAP_S` (it replays only its own people's rows), this
    process's last SUCCESSFUL ask to that helper minus the same overlap
    (delta per round while the host stays silent), and ``RESUME_MAX_AGE_S``
    ago (the provider clamps to the same floor). Never in the future."""
    now = datetime.now(UTC)
    overlap = timedelta(seconds=HELPER_OVERLAP_S)
    since = now - timedelta(seconds=RESUME_MAX_AGE_S)
    newest = _parse_utc(newest_row_iso)
    for point in (
        _parse_utc(last_heard_iso),
        newest - overlap if newest is not None else None,
        last_ask - overlap if last_ask is not None else None,
    ):
        if point is not None and point > since:
            since = point
    return min(since, now).isoformat()


class SpaceSyncScheduler:
    """Orchestrates sync initiation across pairs + spaces."""

    __slots__ = (
        "_applied_seqs",
        "_authority_echo",
        "_bus",
        "_deferred_attempts",
        "_deferred_tasks",
        "_directory_echo",
        "_drain_timers",
        "_federation",
        "_federation_repo",
        "_helper_asks",
        "_helper_checks",
        "_helper_round",
        "_host_ask_due",
        "_host_contact",
        "_host_silent",
        "_inflight",
        "_interval",
        "_mesh_announce",
        "_mesh_announce_again",
        "_mesh_announce_failed",
        "_mesh_announce_lock",
        "_mesh_announce_task",
        "_mesh_announced",
        "_mesh_catchup_attempts",
        "_mesh_catchup_done",
        "_moderation_echo",
        "_newest_from",
        "_own_instance_id",
        "_page_push",
        "_parked",
        "_queue",
        "_resume",
        "_roster_authority",
        "_roster_digest",
        "_roster_echo",
        "_row_marks",
        "_seat_repo",
        "_space_repo",
        "_startup_task",
        "_status",
        "_stop",
        "_sync_manager",
        "_sync_page_buckets",
        "_sync_page_have",
        "_sync_page_ref",
        "_task",
    )

    def __init__(
        self,
        *,
        bus: EventBus,
        federation: FederationService,
        federation_repo: AbstractFederationRepo,
        space_repo: AbstractSpaceRepo,
        queue: ReconnectSyncQueue,
        sync_manager: SyncSessionManager,
        own_instance_id: str,
        interval_seconds: float = PERIODIC_INTERVAL_SECONDS,
        applied_seqs: AbstractSpaceSyncWatermarkRepo | None = None,
        seat_repo: AbstractSpaceRemoteMemberRepo | None = None,
    ) -> None:
        self._bus = bus
        #: The roster mirror: a trusted inviting admin household is a mesh
        #: catch-up target too (migration 0093). ``None``: owner only.
        self._seat_repo = seat_repo
        #: §25.6 echo (migration 0087): the provider snapshot of the last
        #: stream we applied cleanly, per (space, provider) — a periodic
        #: BEGIN carries it as ``have_seq``. ``None``: never sent, so every
        #: periodic session streams in full.
        self._applied_seqs = applied_seqs
        self._federation = federation
        self._federation_repo = federation_repo
        self._space_repo = space_repo
        self._queue = queue
        self._sync_manager = sync_manager
        self._own_instance_id = own_instance_id
        self._interval = interval_seconds
        self._task: asyncio.Task | None = None
        self._stop = asyncio.Event()
        self._startup_task: asyncio.Task | None = None
        #: ``(space_id, host_instance_id)`` seen to complete this process.
        #: The watermark is the protocol's own end-of-stream sentinel, not a
        #: content heuristic — ``stream_initial`` emits it unconditionally,
        #: even for a space with zero rows, so a legitimately empty space
        #: completes on the first attempt and never retries.
        self._mesh_catchup_done: set[tuple[str, str]] = set()
        self._mesh_catchup_attempts: dict[tuple[str, str], int] = {}
        #: v_46 authority epoch echo builder (see :meth:`attach_authority_echo`).
        self._authority_echo: Callable[[str, str], Awaitable[dict | None]] | None = None
        #: Roster echo builder (see :meth:`attach_roster_echo`).
        self._roster_echo: Callable[[str, str], Awaitable[dict | None]] | None = None
        #: Roster digest builder (see :meth:`attach_roster_digest`).
        self._roster_digest: Callable[[str, str], Awaitable[dict | None]] | None = None
        #: v_95 — ``space_id ->`` the sync page we hold (BEGIN ``page``).
        self._sync_page_ref: Callable[[str, str], Awaitable[dict | None]] | None = None
        self._sync_page_buckets: Callable[[str, str, dict], list[int] | None] | None = (
            None
        )
        self._sync_page_have: Callable[[str, str, dict], str | None] | None = None
        #: v_89 member directory version echo (see :meth:`attach_directory_echo`).
        self._directory_echo: Callable[[str, str], Awaitable[int | None]] | None = None
        #: Moderation queue echo (see :meth:`attach_moderation_echo`).
        self._moderation_echo: Callable[[str, str], Awaitable[dict | None]] | None = (
            None
        )
        #: ``(space_id, provider)`` → deferred retries since it last completed.
        self._deferred_attempts: dict[tuple[str, str], int] = {}
        #: Pending deferred-retry waits (they end on ``_stop``).
        self._deferred_tasks: set[asyncio.Task] = set()
        #: Mesh-only host version announcer (see :meth:`attach_mesh_announce`).
        self._mesh_announce: Callable[[str], Awaitable[bool]] | None = None
        #: Mesh-only hosts our version reached this process.
        self._mesh_announced: set[str] = set()
        #: household → announcements that failed, then sweeps skipped since
        #: (:data:`MAX_MESH_ANNOUNCE_ATTEMPTS`).
        self._mesh_announce_failed: dict[str, int] = {}
        #: One announcement pass at a time (the tick's, the startup sweep's
        #: or a nudged one), so no household is told twice by two passes.
        self._mesh_announce_lock = asyncio.Lock()
        #: The pass :meth:`nudge_mesh_announce` started, and whether another
        #: nudge came while it ran (one more pass then, not one per nudge).
        self._mesh_announce_task: asyncio.Task[None] | None = None
        self._mesh_announce_again = False
        #: provider → {sync_id: (space_id, monotonic sent-at)} — the BEGINs
        #: we sent it that have not ended yet. A provider serves at most
        #: :data:`MAX_ACTIVE_SESSIONS_PER_INSTANCE` of ours at once and
        #: refuses the rest, so we never ask for more (trigger 8).
        self._inflight: dict[str, dict[str, tuple[str, float]]] = {}
        #: provider → {space_id: (sync_mode, priority)} waiting for a slot,
        #: one entry per space.
        self._parked: dict[str, dict[str, tuple[str, int]]] = {}
        #: provider → the timer that reclaims stale slots for its waiters.
        self._drain_timers: dict[str, asyncio.Task] = {}
        #: v_92 trigger 10 (:meth:`attach_helpers`); ``None``: no fallback.
        self._host_contact: _HostContact | None = None
        self._resume: _ResumeSender | None = None
        self._roster_authority: Callable[[str], Awaitable[bool]] | None = None
        #: ``(space, household) →`` the newest row held here from its people.
        self._newest_from: _NewestFrom | None = None
        #: ``MAX(rowid)`` of the rows ``_newest_from`` reads, taken at
        #: ``start()``: only rows stored before it count.
        self._row_marks: tuple[int, int] | None = None
        #: ``(space, helper) -> when this process last asked it`` (only a
        #: successful send).
        self._helper_asks: OrderedDict[tuple[str, str], datetime] = OrderedDict()
        #: space → the households acting as its host whose answer this
        #: round's BEGIN awaits: set by the tick, consumed when the BEGIN to
        #: one of them actually goes out (a parked one keeps it until sent).
        self._host_ask_due: dict[str, set[str]] = {}
        #: space → fallback rounds so far (picks the next helper).
        self._helper_round: dict[str, int] = {}
        #: space → its pending wait for the host's answer (one at a time).
        self._helper_checks: dict[str, asyncio.Task] = {}
        #: Where a round's silent hosts are recorded (migration 0150,
        #: :meth:`attach_status`); ``None``: not recorded.
        self._status: _SyncStatus | None = None
        #: v_95 sync pages Phase 3 (:meth:`attach_host_silent`): told when a
        #: space's hosts went silent, to catch up from a member household.
        self._host_silent: Callable[[str], None] | None = None
        #: v_95 sync pages (:meth:`attach_page_push`): each tick pushes the
        #: pages that waited for their hour mark.
        self._page_push: Callable[[], Awaitable[None]] | None = None

    def attach_status(self, status: _SyncStatus) -> None:
        """Wire the sync status (``SpaceSyncStatusService``): a round whose
        BEGIN the households acting as the host left unanswered records
        them ``unreachable`` — what makes a member read "host offline"."""
        self._status = status

    def attach_helpers(
        self,
        *,
        host_contact: _HostContact,
        resume: _ResumeSender,
        roster_authority: Callable[[str], Awaitable[bool]],
        newest_from: _NewestFrom,
    ) -> None:
        """Wire trigger 10 (v_92): the host contact the receiver marks, the
        ``SPACE_SYNC_RESUME`` sender, whether we hold a space's roster
        authority (then we are host-equivalent: nothing to fall back from),
        ``newest_from(space, household, upto=)`` — the newest row held here
        from that household's people among the rows stored by ``upto`` (the
        boot marks, :meth:`set_row_marks`). Needs the roster mirror
        (``seat_repo``) for the helpers."""
        self._host_contact = host_contact
        self._resume = resume
        self._roster_authority = roster_authority
        self._newest_from = newest_from

    def attach_host_silent(self, on_silent: Callable[[str], None]) -> None:
        """``on_silent(space_id)`` — called when trigger 10 finds a space's
        acting hosts silent (sync pages Phase 3,
        ``SyncPageService.host_silent``), and every tick for each space we
        own (no host above us): what the newest signed page proves we lack
        is fetched, verified, from a member household. Next to the helper
        resume, which covers rows newer than the page."""
        self._host_silent = on_silent

    def attach_page_push(self, push_due: Callable[[], Awaitable[None]]) -> None:
        """``push_due()`` — called every tick (sync pages,
        ``SyncPageService.push_due``): a page sealed within the hour after
        its space's last push goes out at the hour mark, once."""
        self._page_push = push_due

    def set_row_marks(self, marks: tuple[int, int]) -> None:
        """Which rows were stored before this process started — read by the
        app at startup BEFORE any inbound path (GFS mailboxes, GFS
        websockets, RTC) can store anything: a row that arrives later (a
        live post, a late gap row with an older stamp) must not move a
        helper resume past rows still missing. Never set (the read failed):
        no helper is asked (:meth:`_await_host_answer`). Once only."""
        if self._row_marks is None:
            self._row_marks = marks

    def attach_authority_echo(
        self, echo: Callable[[str, str], Awaitable[dict | None]]
    ) -> None:
        """``echo(space_id, to_instance_id)`` → the ``authority_epoch_echo``
        a BEGIN to that household carries, or ``None``
        (``SpaceAuthorityRotationService.authority_epoch_echo``, v_46)."""
        self._authority_echo = echo

    def attach_directory_echo(
        self, echo: Callable[[str, str], Awaitable[int | None]]
    ) -> None:
        """``echo(space_id, to_instance_id)`` → the ``dir_seq`` of the
        space's member directory we hold, carried by a BEGIN to the space's
        host (v_89, ``SpaceMemberDirectory.directory_seq``): a host that is
        ahead answers with one snapshot, so a lost directory delta is
        repaired by this periodic sync. ``None`` → not sent."""
        self._directory_echo = echo

    def attach_moderation_echo(
        self, echo: Callable[[str, str], Awaitable[dict | None]]
    ) -> None:
        """``echo(space_id, to_instance_id)`` → the moderation items we
        hold for the space, by state, carried as ``mod_held`` by a BEGIN to
        the space's host from a household that reviews it
        (``SpaceModerationFederation.held_echo``): the host answers with
        the pending items we lack and the decisions we missed. ``None`` →
        not sent (a plain member household, another target)."""
        self._moderation_echo = echo

    async def _moderation_echo_for(
        self, space_id: str, to_instance_id: str
    ) -> dict | None:
        if self._moderation_echo is None:
            return None
        try:
            return await self._moderation_echo(space_id, to_instance_id)
        except Exception:
            log.debug("moderation echo failed", exc_info=True)
            return None

    async def sync_with_host(self, space_id: str) -> None:
        """Send the incremental §25.6 BEGIN to ``space_id``'s host now,
        outside the periodic tick — with every echo a BEGIN carries. For a
        household that just started reviewing the space: the host answers
        its ``mod_held`` echo with the items already pending."""
        space = await self._space_repo.get(space_id)
        if space is None or space.dissolved:
            return
        host = space.owner_instance_id
        if not host or host == self._own_instance_id:
            return
        if await self._federation.is_confirmed_peer(host):
            await self.enqueue_sync_for_space(
                space_id=space_id, peer_instance_id=host, sync_mode="incremental"
            )
        else:
            await self._mesh_incremental(space, host, periodic=True, done=True)

    async def sync_with(self, space_id: str, instance_id: str) -> None:
        """One incremental §25.6 BEGIN of *space_id* to *instance_id* now,
        with every field a BEGIN carries — sync pages Phase 3: the member
        household a verified fetch asks, whose ``buckets`` / ``rows`` /
        ``have`` ride this BEGIN (:meth:`_page_fields_for`). The same
        BEGIN a periodic tick sends a paired co-member (a mesh-only one over
        the mesh); skipped while a sync of the space from it runs, like
        every BEGIN — the fetch then rides the next one."""
        space = await self._space_repo.get(space_id)
        if (
            space is None
            or space.dissolved
            or not instance_id
            or instance_id == self._own_instance_id
        ):
            return
        if await self._federation.is_confirmed_peer(instance_id):
            await self.enqueue_sync_for_space(
                space_id=space_id,
                peer_instance_id=instance_id,
                sync_mode="incremental",
            )
        else:
            await self._mesh_incremental(space, instance_id, periodic=True, done=True)

    async def sync_now(self, space_id: str) -> list[str]:
        """The "Sync now" of one space: the small incremental BEGIN (never a
        full stream) of one round, right away, to each household acting as
        its host here — a mesh-only one over the mesh
        (:meth:`_mesh_incremental`). Never to a paired co-member: its BEGIN
        budget (5 / h per household and space) would go on 3 Sync now plus
        2 periodic rounds, and the host is the one whose view the status
        reads. Returns the households asked. Only for a space one of our
        people holds a seat in (a follower's included, v_96; a bare mirror never contacts the host);
        a space hosted here has no host to ask, so it asks its paired member
        households — the only source of what it lacks. The providers' own
        budget still applies."""
        space = await self._space_repo.get(space_id)
        if space is None or not await member_household_here(
            self._space_repo, space, own_instance_id=self._own_instance_id
        ):
            return []
        hosted_here = space.owner_instance_id == self._own_instance_id
        asked: list[str] = []
        if not hosted_here:
            for host in await self._mesh_targets(space):
                if await self._federation.is_confirmed_peer(host):
                    await self.enqueue_sync_for_space(
                        space_id=space.id,
                        peer_instance_id=host,
                        sync_mode="incremental",
                    )
                else:
                    await self._mesh_incremental(space, host, periodic=True, done=True)
                asked.append(host)
            return asked
        peers = {p.id for p in await self._sweep_peers()}
        for member in await self._space_repo.list_member_instances(space.id):
            if member == self._own_instance_id or member not in peers:
                continue
            await self.enqueue_sync_for_space(
                space_id=space.id, peer_instance_id=member, sync_mode="incremental"
            )
            asked.append(member)
        return asked

    def attach_roster_echo(
        self, echo: Callable[[str, str], Awaitable[dict | None]]
    ) -> None:
        """``echo(space_id, to_instance_id)`` → the ``roster_echo`` a BEGIN
        to that household carries, or ``None``
        (``SpaceService.roster_echo_for``): the roster version of the last
        snapshot we applied from that host, so it stops resending it."""
        self._roster_echo = echo

    def attach_roster_digest(
        self, digest: Callable[[str, str], Awaitable[dict | None]]
    ) -> None:
        """``digest(space_id, to_instance_id)`` → the ``roster_digest`` a
        BEGIN to that household carries, or ``None``
        (``SpaceService.roster_digest_for``, only to the space's host): the
        host repairs our roster mirror only when its digest differs. Carried
        on every BEGIN path — direct, mesh catch-up / incremental, and the
        relay re-BEGIN after an ICE timeout."""
        self._roster_digest = digest

    async def _roster_digest_for(
        self, space_id: str, to_instance_id: str
    ) -> dict | None:
        if self._roster_digest is None:
            return None
        try:
            return await self._roster_digest(space_id, to_instance_id)
        except Exception:
            log.exception("roster digest for %s failed", space_id)
            return None

    def attach_sync_pages(
        self,
        ref_for: Callable[[str, str], Awaitable[dict | None]],
        buckets_for: Callable[[str, str, dict], list[int] | None] | None = None,
        have_for: Callable[[str, str, dict], str | None] | None = None,
    ) -> None:
        """``ref_for(space_id, to_instance_id)`` → the sync page we hold for
        the space — or, for an ask to that household, the page the ask is
        about — as a BEGIN's ``page`` (v_95, ``SyncPageService.ref_for``), or
        ``None``.
        Carried on every BEGIN path to a provider at ``MIN_FOR_SYNC_PAGES``
        so it sends its page only when newer than ours. ``buckets_for(
        space_id, to_instance_id)`` — the buckets whose listings that BEGIN
        asks for (``SyncPageService.buckets_for``): a listing rides the
        round, never a BEGIN of its own. ``have_for(space_id,
        to_instance_id, page)`` — Phase 3: when those buckets are a verified
        fetch from that member household, the ``have`` hint (the BEGIN then
        asks for the rows too; ``SyncPageService.have_for``)."""
        self._sync_page_ref = ref_for
        self._sync_page_buckets = buckets_for
        self._sync_page_have = have_for

    async def _page_fields_for(self, space_id: str, to_instance_id: str) -> dict:
        """v_95 fields of a BEGIN to *to_instance_id*: ``page`` (the page we
        hold — a provider whose last pushed page is newer sends it to us,
        ``SPACE_SYNC_PAGE``) and ``buckets`` (listings asked of that
        household). Only to a household at ``MIN_FOR_SYNC_PAGES``."""
        if self._sync_page_ref is None:
            return {}
        try:
            if not await self._federation.space_member_supports(
                to_instance_id, min_version=FederationCapability.MIN_FOR_SYNC_PAGES
            ):
                return {}
            out: dict = {}
            ref = await self._sync_page_ref(space_id, to_instance_id)
            if ref is not None:
                out["page"] = ref
                buckets = (
                    self._sync_page_buckets(space_id, to_instance_id, ref)
                    if self._sync_page_buckets is not None
                    else None
                )
                if buckets:
                    out["buckets"] = buckets
                    have = (
                        self._sync_page_have(space_id, to_instance_id, ref)
                        if self._sync_page_have is not None
                        else None
                    )
                    if have is not None:
                        # Phase 3: a verified fetch from that member household
                        # — its rows too, minus those we hold.
                        out["rows"] = True
                        out["have"] = have
            return out
        except Exception:
            log.exception("sync page fields for %s failed", space_id)
            return {}

    async def _mesh_page_fields(self, space_id: str, host: str) -> dict:
        """:meth:`_page_fields_for` as ``begin_mesh_catchup_sync`` keywords."""
        fields = await self._page_fields_for(space_id, host)
        return {
            "page_ref": fields.get("page"),
            "buckets": fields.get("buckets"),
            "have": fields.get("have"),
        }

    def attach_mesh_announce(self, announce: Callable[[str], Awaitable[bool]]) -> None:
        """``announce(instance_id)`` → ``True`` once nothing more is needed
        (``CapabilitiesOutbound.announce_over_mesh``). Run by the mesh sweep
        for every household of our spaces we reach only over the mesh: it
        holds no ``remote_instances`` row for us, so without it it could
        gate nothing on our version — a host: no writer cert, writer key or
        channel grant for us (migration 0078); any member household: its
        version-gated broadcasts (a reaction, a bazaar listing) skip us."""
        self._mesh_announce = announce

    def nudge_mesh_announce(self, household: str) -> None:
        """A seat just gave *household* its first ``space_instances`` row
        here (``PrivateSpaceInviteHandler``): run the announcement pass of
        the mesh sweep now, so a household that joined mid-run gets our
        version claim — and a v_98 direct link is let in — without waiting
        for the next 30-minute tick. The same pass, not a new path: one
        household at a time, those told this process skipped. A household
        told earlier this run is told again: it has shared no space with us
        since (we, or it, left the last one, and the rows — with the version
        on them — went on both sides), so that telling no longer holds. A
        nudged pass tries only households never tried yet: one an earlier
        attempt failed for stays on the tick's slow-down, so frequent joins
        never probe it more often. Nudges while a pass runs coalesce into
        one more pass. Sync: only starts it."""
        self._mesh_announced.discard(household)
        if self._mesh_announce is None or self._stop.is_set():
            return
        task = self._mesh_announce_task
        if task is not None and not task.done():
            self._mesh_announce_again = True
            return
        self._mesh_announce_again = False
        self._mesh_announce_task = asyncio.create_task(
            self._nudged_mesh_announce(), name="SpaceSyncScheduler-mesh-announce"
        )

    async def _nudged_mesh_announce(self) -> None:
        while not self._stop.is_set():
            await self._tick_mesh_announce(nudged=True)
            if not self._mesh_announce_again:
                return
            self._mesh_announce_again = False

    def wire(self) -> None:
        """Subscribe to the bus events we act on. Idempotent."""
        self._bus.subscribe(PairingConfirmed, self._on_pairing_confirmed)
        self._bus.subscribe(SpaceSyncComplete, self._on_space_sync_complete)
        self._bus.subscribe(SpaceAuthorityEchoDue, self._on_authority_echo_due)
        self._bus.subscribe(SpaceSyncDeferred, self._on_sync_deferred)
        self._bus.subscribe(SpaceMemberJoined, self._on_member_joined)
        self._bus.subscribe(SpaceInviterReproofDue, self._on_inviter_reproof_due)

    async def begin_fields(
        self, *, space_id: str, peer_instance_id: str, sync_mode: str
    ) -> dict[str, int]:
        """The §25.6 incremental fields of a BEGIN to ``peer_instance_id``.

        A periodic (``"incremental"``) session echoes ``have_seq`` — the
        provider's snapshot of the last stream from it we applied cleanly
        (migration 0087). It lives in our database, so after a restore from
        an older file snapshot it is the older value, and the provider
        re-streams what we lost instead of trusting its own watermark.
        Nothing recorded (or the read failed): no field — the provider then
        streams in full. Other modes stream in full anyway.
        """
        if sync_mode != "incremental" or self._applied_seqs is None:
            return {}
        try:
            seq = await self._applied_seqs.applied_seq(space_id, peer_instance_id)
        except Exception:
            log.exception(
                "space sync: reading the applied snapshot of %s for %s failed",
                peer_instance_id,
                space_id,
            )
            return {}
        return {} if seq is None else {"have_seq": int(seq)}

    async def _echo_for(self, space_id: str, to_instance_id: str) -> dict | None:
        if self._authority_echo is None:
            return None
        try:
            return await self._authority_echo(space_id, to_instance_id)
        except Exception:
            log.exception("authority epoch echo for %s failed", space_id)
            return None

    async def _directory_echo_for(
        self, space_id: str, to_instance_id: str
    ) -> int | None:
        if self._directory_echo is None:
            return None
        try:
            return await self._directory_echo(space_id, to_instance_id)
        except Exception:
            log.debug("directory echo failed", exc_info=True)
            return None

    async def _roster_echo_for(self, space_id: str, to_instance_id: str) -> dict | None:
        if self._roster_echo is None:
            return None
        try:
            return await self._roster_echo(space_id, to_instance_id)
        except Exception:
            log.exception("roster echo for %s failed", space_id)
            return None

    async def _on_authority_echo_due(self, event: SpaceAuthorityEchoDue) -> None:
        """Tell the owner now, not on the next periodic tick (v_46)."""
        owner = event.owner_instance_id
        if not owner or owner == self._own_instance_id:
            return
        if await self._federation.is_confirmed_peer(owner):
            # Security priority: ahead of any bulk sync queued in front of it.
            # The owner spends its per-household re-send slot only on an
            # actual re-send, and a proven forgotten epoch never needs one,
            # so a periodic echo just before this one cannot swallow it.
            await self.enqueue_sync_for_space(
                space_id=event.space_id, peer_instance_id=owner, priority=P1_SECURITY
            )
            return
        await self._federation.begin_mesh_catchup_sync(
            space_id=event.space_id,
            host_instance_id=owner,
            extra_payload=await self._echo_for(event.space_id, owner),
            # Every member BEGIN to the host carries the digest: one without
            # it from this version asks for no roster repair.
            roster_digest=await self._roster_digest_for(event.space_id, owner),
            **await self._mesh_page_fields(event.space_id, owner),
        )

    async def _on_inviter_reproof_due(self, event: SpaceInviterReproofDue) -> None:
        """Trigger 11: ask the admin household that invited us for its
        stream now — its sentinel carries the inviter proof for the key the
        space just rotated to. The incremental BEGIN the periodic tick
        would send it once it counts as host again (paired: trigger 2;
        mesh-only: :meth:`_mesh_incremental`)."""
        inviter = event.inviter_instance_id
        space = await self._space_repo.get(event.space_id)
        if (
            space is None
            or space.dissolved
            or not inviter
            or inviter in (self._own_instance_id, space.owner_instance_id)
        ):
            return
        if await self._federation.is_confirmed_peer(inviter):
            await self.enqueue_sync_for_space(
                space_id=space.id,
                peer_instance_id=inviter,
                priority=P1_SECURITY,
                sync_mode="incremental",
            )
            return
        await self._mesh_incremental(space, inviter, periodic=True, done=True)

    async def _on_space_sync_complete(self, event: SpaceSyncComplete) -> None:
        """Record the end-of-stream sentinel as the catch-up watermark.

        Published by the receiver when the ``__complete__`` chunk lands
        (``sync/space/receiver.py``). Until this fires for a (space, host)
        the mesh catch-up trigger keeps re-issuing BEGIN, which is what
        recovers a requester that restarted mid-stream.
        """
        self._mesh_catchup_done.add((event.space_id, event.from_instance))
        self._deferred_attempts.pop((event.space_id, event.from_instance), None)
        # Its slot at the provider is free: the next waiting space goes.
        self._release_slot(event.from_instance, event.sync_id, event.space_id)
        await self._drain_parked(event.from_instance)

    async def _on_member_joined(self, event: SpaceMemberJoined) -> None:
        """We took a seat in a space another household hosts (trigger 9):
        ask its paired host for the space right away. Until now nothing did
        — the accept's ``begin_mesh_catchup_sync`` is a no-op for a paired
        host, leaving the new member with an empty space (no albums, so a
        photo shared into one was refused here) until the next periodic
        tick, up to 30 minutes later. Every way in (an accepted invitation,
        a redeemed link, an approved join request) ends in
        :class:`SpaceMemberJoined`, so all of them ask. Skipped for our own
        space, and for a host a stream already applied cleanly from
        (``applied_seq``, migration 0087): a second person of a household
        that is already in the space costs nothing. A host reachable only
        over the mesh is left to the accept's own ``begin_mesh_catchup_sync``
        (an accepted invitation) or the periodic mesh catch-up (trigger 4).
        A BEGIN that overtakes the accept is refused ``not_seated`` — not
        terminal; the periodic tick asks again."""
        try:
            space = await self._space_repo.get(event.space_id)
            if (
                space is None
                or not space.owner_instance_id
                or space.owner_instance_id == self._own_instance_id
            ):
                return
            for host in await self._mesh_targets(space):
                if not await self._federation.is_confirmed_peer(host):
                    continue
                if (
                    self._applied_seqs is not None
                    and await self._applied_seqs.applied_seq(space.id, host) is not None
                ):
                    continue
                await self.enqueue_sync_for_space(
                    space_id=space.id,
                    peer_instance_id=host,
                    priority=P4_DM,
                    sync_mode="initial",
                )
        except Exception:
            log.exception(
                "space sync after joining %s could not be asked for", event.space_id
            )

    async def _on_sync_deferred(self, event: SpaceSyncDeferred) -> None:
        """A provider refused our BEGIN (or its stream broke off): ask again
        shortly — the sync was never served (trigger 5). The retry asks for
        the same mode the refused BEGIN did; a rate-limited BEGIN is left to
        the periodic tick (asked again now, it is refused again)."""
        # The refused BEGIN holds no session there, so its slot is free for
        # its own retry below. Nothing waiting is pulled in on a refusal:
        # the host has just said it is full.
        self._release_slot(event.provider_instance_id, event.sync_id, event.space_id)
        # Trigger 10: any refusal from the host is its answer — it is online.
        # A cut stream is noticed here, not said by the host.
        if self._host_contact is not None and event.reason != "interrupted":
            try:
                space = await self._space_repo.get(event.space_id)
                if space is not None and event.provider_instance_id in (
                    await self._mesh_targets(space)
                ):
                    self._host_contact.heard(event.space_id)
            except Exception:  # pragma: no cover — defensive
                log.exception("noting the host's deferral failed")
        key = (event.space_id, event.provider_instance_id)
        if (
            event.reason != "interrupted"
            and event.sync_mode != "incremental"
            and key in self._mesh_catchup_attempts
        ):
            # A full mesh catch-up BEGIN the host refused was never served:
            # it does not count against MAX_MESH_CATCHUP_ATTEMPTS. (An
            # incremental BEGIN never counted, so its refusal takes nothing
            # back.)
            self._mesh_catchup_attempts[key] = max(
                0, self._mesh_catchup_attempts[key] - 1
            )
        if event.reason == "rate_limited":
            return
        attempts = self._deferred_attempts.get(key, 0)
        if attempts >= MAX_DEFERRED_SYNC_RETRIES:
            log.warning(
                "space sync %s from %s deferred %d times (%s) — left to the "
                "periodic tick",
                event.space_id,
                event.provider_instance_id,
                attempts,
                event.reason,
            )
            return
        self._deferred_attempts[key] = attempts + 1
        task = asyncio.create_task(
            self._retry_deferred(
                event.space_id,
                event.provider_instance_id,
                DEFERRED_SYNC_RETRY_S * (attempts + 1),
                event.sync_mode,
            ),
            name=f"SpaceSyncScheduler-deferred-{event.space_id}",
        )
        self._deferred_tasks.add(task)
        task.add_done_callback(self._deferred_tasks.discard)

    async def _retry_deferred(
        self, space_id: str, provider: str, delay: float, sync_mode: str
    ) -> None:
        try:
            await asyncio.wait_for(self._stop.wait(), timeout=delay)
            return  # stopped while waiting
        except TimeoutError:
            pass
        if not await self._federation.is_confirmed_peer(provider):
            # Not a confirmed peer: ``enqueue_sync_for_space`` drops a
            # household it holds no paired row for (Fable review I4). Every
            # member is equal — a host reached over the mesh is asked again
            # the same way, over the mesh, with the same back-off — but only
            # while it still serves a space we still hold a seat in.
            space = await self._space_repo.get(space_id)
            if space is None or space.owner_instance_id == self._own_instance_id:
                return
            if space_id not in {
                s.id for s in await self._list_joined_remote_spaces()
            } or provider not in await self._mesh_targets(space):
                return
            if sync_mode == "incremental":
                await self._mesh_incremental(
                    space,
                    provider,
                    periodic=True,
                    done=(space_id, provider) in self._mesh_catchup_done,
                )
            else:
                await self._begin_mesh_catchup(space, provider)
            return
        await self.enqueue_sync_for_space(
            space_id=space_id,
            peer_instance_id=provider,
            priority=P6_PRODUCTIVITY,
            sync_mode=sync_mode,
        )

    # ─── Per-provider slots (trigger 8) ────────────────────────────

    def _free_slots(self, provider: str) -> int:
        """Slots of ``provider``'s per-household cap we may still use;
        reclaims BEGINs older than :data:`INFLIGHT_BEGIN_TTL_S` first."""
        held = self._inflight.get(provider)
        if held:
            cutoff = time.monotonic() - INFLIGHT_BEGIN_TTL_S
            for sync_id in [s for s, (_, at) in held.items() if at < cutoff]:
                del held[sync_id]
            if not held:
                del self._inflight[provider]
        return MAX_ACTIVE_SESSIONS_PER_INSTANCE - len(self._inflight.get(provider, {}))

    def _release_slot(self, provider: str, sync_id: str, space_id: str) -> None:
        """A BEGIN to ``provider`` ended. Addressed by ``sync_id``; an event
        without one frees the slot its space holds."""
        held = self._inflight.get(provider)
        if not held:
            return
        if sync_id and sync_id in held:
            del held[sync_id]
        elif not sync_id:
            match = next((s for s, (sp, _) in held.items() if sp == space_id), None)
            if match is not None:
                del held[match]
        if not held:
            del self._inflight[provider]

    def _park(
        self, provider: str, space_id: str, sync_mode: str, priority: int
    ) -> None:
        """Hold a sync for ``provider`` until a slot frees. One entry per
        space: the mode that streams more and the more urgent priority win."""
        waiting = self._parked.setdefault(provider, {})
        held = waiting.get(space_id)
        if held is not None:
            mode, prio = held
            if _MODE_RANK.get(mode, 1) > _MODE_RANK.get(sync_mode, 1):
                sync_mode = mode
            priority = min(prio, priority)
        waiting[space_id] = (sync_mode, priority)
        timer = self._drain_timers.get(provider)
        if timer is None or timer.done():
            self._drain_timers[provider] = asyncio.create_task(
                self._drain_after_ttl(provider),
                name=f"SpaceSyncScheduler-drain-{provider}",
            )

    async def _drain_after_ttl(self, provider: str) -> None:
        """Backstop for slots whose end never reaches us: once they age
        out, the waiting spaces go. Re-arms while anything still waits."""
        while self._parked.get(provider) and not self._stop.is_set():
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=INFLIGHT_BEGIN_TTL_S)
                return  # stopped while waiting
            except TimeoutError:
                pass
            await self._drain_parked(provider)

    async def _drain_parked(self, provider: str) -> None:
        """Ask for as many waiting spaces as ``provider`` has free slots,
        most urgent first. Each re-checks the cap when the queue runs it."""
        waiting = self._parked.get(provider)
        if not waiting:
            return
        free = self._free_slots(provider)
        if free <= 0:
            return
        order = sorted(waiting.items(), key=lambda item: item[1][1])[:free]
        for space_id, (sync_mode, priority) in order:
            del waiting[space_id]
            await self.enqueue_sync_for_space(
                space_id=space_id,
                peer_instance_id=provider,
                priority=priority,
                sync_mode=sync_mode,
            )
        if not waiting:
            del self._parked[provider]

    async def start(self) -> None:
        """Begin the periodic tick. Idempotent."""
        if self._task is not None and not self._task.done():
            return
        self._stop.clear()
        self._task = asyncio.create_task(self._loop(), name="SpaceSyncScheduler")
        if self._startup_task is None or self._startup_task.done():
            self._startup_task = asyncio.create_task(
                self._startup_mesh_catchup(),
                name="SpaceSyncScheduler-startup-mesh-catchup",
            )

    async def stop(self) -> None:
        self._stop.set()
        if self._deferred_tasks:
            # Each wait ends on ``_stop``; nothing is mid-write.
            await asyncio.gather(*self._deferred_tasks, return_exceptions=True)
        if self._drain_timers:
            # Same: each timer waits on ``_stop`` and returns.
            await asyncio.gather(*self._drain_timers.values(), return_exceptions=True)
            self._drain_timers.clear()
        if self._helper_checks:
            # Same: each host-answer wait ends on ``_stop`` without a send.
            await asyncio.gather(*self._helper_checks.values(), return_exceptions=True)
            self._helper_checks.clear()
        if self._mesh_announce_task is not None:
            # Checks ``_stop`` before each household: at most the one
            # announcement under way finishes (bounded, like the others).
            try:
                await asyncio.wait_for(self._mesh_announce_task, timeout=5.0)
            except TimeoutError, asyncio.CancelledError:
                self._mesh_announce_task.cancel()
            self._mesh_announce_task = None
        if self._startup_task is not None:
            # Waits on ``self._stop`` internally, so setting the event above
            # is enough for it to return on its own.
            try:
                await asyncio.wait_for(self._startup_task, timeout=5.0)
            except TimeoutError, asyncio.CancelledError:
                self._startup_task.cancel()
            self._startup_task = None
        if self._task is not None:
            try:
                await asyncio.wait_for(self._task, timeout=5.0)
            except TimeoutError, asyncio.CancelledError:
                self._task.cancel()
            self._task = None

    async def enqueue_sync_for_space(
        self,
        *,
        space_id: str,
        peer_instance_id: str,
        priority: int = P4_DM,
        sync_mode: str = "initial",
    ) -> None:
        """Queue a sync from us to ``peer_instance_id`` for ``space_id``.

        ``sync_mode`` ``"incremental"`` is the periodic re-sync of a space
        we already hold: the provider re-ships no media and streams only the
        rows changed since the last stream we confirmed (its per-household
        watermark, migration 0086 — a full stream when it has none); "Sync
        now" asks for it too (:meth:`sync_now`). A pairing or an echo is
        ``"initial"`` and also enqueues the catch-up media; a deferred retry
        asks for what was refused.
        While the provider has no free slot for us (trigger 8) the sync
        waits for one rather than being sent.

        Fire-and-forget — the actual ``SPACE_SYNC_BEGIN`` send happens
        when the queue worker picks up the task. Callers should not
        await completion.
        """

        async def _task() -> None:
            # The queue may run this well after it was enqueued: a household
            # unpaired in between (its row purged) has no direct path left —
            # ``send_event`` could only drop the BEGIN as an unknown
            # instance. A member still reachable over the mesh is the mesh
            # catch-up's to sync (``_tick_mesh_catchup``).
            if await self._federation_repo.get_instance(peer_instance_id) is None:
                log.debug(
                    "space sync %s → %s skipped: no longer a paired household",
                    space_id,
                    peer_instance_id,
                )
                return
            # Trigger 8: the provider serves at most
            # MAX_ACTIVE_SESSIONS_PER_INSTANCE syncs of ours at once and
            # refuses the rest — wait for a slot instead of asking anyway.
            if self._free_slots(peer_instance_id) <= 0:
                self._park(peer_instance_id, space_id, sync_mode, priority)
                return
            # Debug knob — when set, the scheduler always asks for
            # HTTPS-mode (Part C) so the federation-demo harness can
            # exercise the fallback path without staging a real ICE
            # failure. Production deployments leave this unset; the
            # runtime negotiates DataChannel first and falls back via
            # ``trigger_relay_sync`` on the 15 s ICE timeout.
            prefer_direct = os.environ.get("SH_FORCE_SYNC_HTTPS") != "1"
            # A household seated from an invite link is relay-only: no
            # address either way, and its direct-sync signalling is refused
            # by the peer-class step — ask it for relay mode straight away.
            if prefer_direct and await self._federation.is_space_session_peer(
                peer_instance_id
            ):
                prefer_direct = False
            # One sync of a space per provider at a time: the provider
            # replaces our earlier session of the space with a new BEGIN's,
            # so a BEGIN while one is in flight or its stream runs (Sync now,
            # a tick, an echo during a long full stream) would cut it off.
            # It is skipped; what it carried rides the next round. Only a
            # restart (nothing in flight here) leaves an orphan to replace.
            if any(
                sp == space_id
                for sp, _at in self._inflight.get(peer_instance_id, {}).values()
            ) or self._sync_manager.syncing_from(
                space_id, self._own_instance_id, peer_instance_id
            ):
                log.debug(
                    "space sync %s → %s skipped: a sync of it is running",
                    space_id,
                    peer_instance_id,
                )
                return
            sync_id = uuid.uuid4().hex
            self._inflight.setdefault(peer_instance_id, {})[sync_id] = (
                space_id,
                time.monotonic(),
            )
            fields = await self.begin_fields(
                space_id=space_id,
                peer_instance_id=peer_instance_id,
                sync_mode=sync_mode,
            )
            roster_digest = await self._roster_digest_for(space_id, peer_instance_id)
            page_fields = await self._page_fields_for(space_id, peer_instance_id)
            page_ref = page_fields.get("page")
            # Record what we are asking for, so the provider's
            # ``SPACE_SYNC_OFFER`` can be recognised as an ANSWER. An
            # offer for a sync_id nobody here issued is refused. The mode
            # and echoes ride along so a relay retry after an ICE timeout
            # asks for the same stream.
            self._federation.record_sync_request(
                sync_id=sync_id,
                space_id=space_id,
                provider_instance_id=peer_instance_id,
                sync_mode=sync_mode,
                have_seq=fields.get("have_seq"),
                roster_digest=roster_digest,
                page_ref=page_ref,
                buckets=page_fields.get("buckets"),
                fetch_have=page_fields.get("have"),
            )
            payload: dict = {
                "sync_id": sync_id,
                "space_id": space_id,
                "sync_mode": sync_mode,
                "prefer_direct": prefer_direct,
                # #2(d): a provider with nothing to stream may answer over
                # the relay (just the sentinel) instead of negotiating
                # WebRTC — our chunk handler opens the session for it. An
                # older provider ignores the flag.
                "quiet_relay": True,
                **fields,
            }
            roster_echo = await self._roster_echo_for(space_id, peer_instance_id)
            if roster_echo is not None:
                payload["roster_echo"] = roster_echo
            if roster_digest is not None:
                payload["roster_digest"] = roster_digest
            payload.update(page_fields)
            dir_seq = await self._directory_echo_for(space_id, peer_instance_id)
            if dir_seq is not None:
                payload["dir_seq"] = dir_seq
            mod_held = await self._moderation_echo_for(space_id, peer_instance_id)
            if mod_held is not None:
                payload["mod_held"] = mod_held
            echo = await self._echo_for(space_id, peer_instance_id)
            if echo is not None:
                payload["authority_epoch_echo"] = echo
            # Trigger 10: the answer is due from now — the BEGIN goes out.
            self._note_host_asked(space_id, peer_instance_id)
            try:
                await self._federation.send_event(
                    to_instance_id=peer_instance_id,
                    event_type=FederationEventType.SPACE_SYNC_BEGIN,
                    payload=payload,
                    space_id=space_id,
                )
            except Exception:  # pragma: no cover
                log.exception(
                    "space sync enqueue failed: peer=%s space=%s",
                    peer_instance_id,
                    space_id,
                )

        self._queue.enqueue(
            priority,
            _task,
            description=f"sync {space_id} → {peer_instance_id}",
        )

    # ─── Event-driven: on PairingConfirmed ──────────────────────────

    async def _on_pairing_confirmed(self, event: PairingConfirmed) -> None:
        """On pair-confirm, enqueue a sync for every space we co-member."""
        peer_id = event.instance_id
        if peer_id == self._own_instance_id:
            return
        # Walk every local space and check whether the new peer is a
        # member-instance of it. Household-scale operator → this list
        # is small; no need to index.
        local_spaces = await self._list_local_space_ids()
        for space_id in local_spaces:
            members = await self._space_repo.list_member_instances(space_id)
            if peer_id in members:
                await self.enqueue_sync_for_space(
                    space_id=space_id,
                    peer_instance_id=peer_id,
                    priority=P4_DM,
                )

    # ─── Periodic tick ──────────────────────────────────────────────

    async def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                await self._tick_once()
            except Exception:  # pragma: no cover
                log.exception("SpaceSyncScheduler tick failed")
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=self._interval)
            except TimeoutError:
                continue

    async def _tick_once(self) -> None:
        # Backstop: reap any abandoned in-memory sync sessions. Wrapped so
        # a reaper error never kills the tick's sync-enqueue work below.
        try:
            self._sync_manager.reap_stale(STALE_SESSION_TTL_SECONDS)
        except Exception:
            log.exception("space-sync-scheduler: reap_stale failed")

        # Trigger 10: which spaces' hosts this round's BEGINs ask (read
        # first; each BEGIN to one of them starts its answer wait as it goes
        # out). A failure here never costs the sweeps.
        try:
            self._host_ask_due = await self._fallback_spaces()
        except Exception:
            log.exception("space-sync-scheduler: listing hosted-elsewhere spaces")
            self._host_ask_due = {}
        await self._tick_sweeps()
        await self._tick_owner_catch_up()
        if self._page_push is not None:
            # v_95: a page sealed within the hour after the last push goes
            # out now, once (the push is at most hourly per space).
            try:
                await self._page_push()
            except Exception:
                log.exception("space-sync-scheduler: pushing due sync pages failed")

    async def _tick_owner_catch_up(self) -> None:
        """Sync pages Phase 3 (final review I3): no host above us ever goes
        silent for a space WE own, so the page service hears of each one
        every tick — its catch-up from members, when a newer page our
        delegated admin sealed while we were away proves we lack rows, goes
        on round by round (a no-op otherwise)."""
        if self._host_silent is None:
            return
        try:
            spaces = await self._list_local_spaces()
        except Exception:
            log.exception("space-sync-scheduler: listing owned spaces failed")
            return
        for space in spaces:
            if space.owner_instance_id != self._own_instance_id:
                continue
            try:
                self._host_silent(space.id)
            except Exception:
                log.exception("space %s: the owner's catch-up round failed", space.id)

    async def _tick_sweeps(self) -> None:
        """The tick's sync sweeps (mesh-only hosts, confirmed peers)."""

        # Mesh-only hosts (#648) — wrapped so a failure here never costs
        # the confirmed-peer sweep below.
        try:
            # Return value (pairs still pending) matters only to the startup
            # sweep's retry loop; the periodic tick just runs again later.
            await self._tick_mesh_catchup(periodic=True)
        except Exception:
            log.exception("space-sync-scheduler: mesh catch-up failed")
        await self._tick_mesh_announce()

        confirmed = await self._sweep_peers()
        local_spaces = await self._list_local_space_ids()
        for peer in confirmed:
            peer_id = peer.id
            for space_id in local_spaces:
                members = await self._space_repo.list_member_instances(space_id)
                if peer_id not in members:
                    continue
                await self.enqueue_sync_for_space(
                    space_id=space_id,
                    peer_instance_id=peer_id,
                    priority=P6_PRODUCTIVITY,
                    sync_mode="incremental",
                )

    async def _sweep_peers(self) -> list[RemoteInstance]:
        """The confirmed peers the periodic sweep asks for each shared
        space."""
        return [
            inst
            for inst in await self._federation_repo.list_instances()
            if inst.status is PairingStatus.CONFIRMED
            # v_89 — a member seated from the host's directory (a
            # ``space_session`` row with no relay of its own) is reached for
            # live fan-out only: catch-up comes from the host, or every
            # member would sync with every GFS-reached member (N² streams
            # through the GFS every 30 min).
            and not (inst.source is InstanceSource.SPACE_SESSION and not inst.relay_via)
        ]

    # ─── Host offline: trusted helpers (trigger 10, v_92) ─────────────

    def _note_host_asked(self, space_id: str, peer_instance_id: str) -> None:
        """A BEGIN for ``space_id`` to ``peer_instance_id`` is going out now.
        If this round awaits that household's answer (it acts as the space's
        host), start the one bounded wait for it — measured from this send."""
        hosts = self._host_ask_due.get(space_id)
        if self._host_contact is None or not hosts or peer_instance_id not in hosts:
            return
        del self._host_ask_due[space_id]
        pending = self._helper_checks.get(space_id)
        if pending is not None and not pending.done():
            return  # never two waits at once for a space
        task = asyncio.create_task(
            self._await_host_answer(space_id, hosts, self._host_contact.now()),
            name=f"SpaceSyncScheduler-host-answer-{space_id}",
        )
        self._helper_checks[space_id] = task
        task.add_done_callback(self._forget_check)

    async def _fallback_spaces(self) -> dict[str, set[str]]:
        """``space_id -> the households acting as its host here`` for every
        space hosted elsewhere we hold a member seat in — the spaces whose
        host could go silent on us. Its silence is recorded for each (the
        sync status); whether a helper is asked is decided once it is found
        silent (:meth:`_await_host_answer`). Empty when no host contact is
        wired (nothing tells us the host answered)."""
        if self._host_contact is None:
            return {}
        out: dict[str, set[str]] = {}
        for space in await self._list_joined_remote_spaces():
            out[space.id] = set(await self._mesh_targets(space))
        return out

    def _forget_check(self, task: asyncio.Task) -> None:
        for space_id, held in list(self._helper_checks.items()):
            if held is task:
                del self._helper_checks[space_id]

    async def _await_host_answer(
        self, space_id: str, hosts: set[str], asked: float
    ) -> None:
        """Wait :data:`HOST_ANSWER_WAIT_S` for the host's answer to this
        round's BEGIN; none (offline, or no path) → record it unreachable
        (the sync status) and, unless we hold the roster authority, ask one
        helper.

        A household holding the roster authority records its silent owner
        too, on purpose: holding the authority does not make it hold the
        content — a delegated admin household can itself be behind — so its
        members honestly read "host offline" while the owner is down. Only
        the helper fallback is skipped for it (nothing to fall back from)."""
        try:
            await asyncio.wait_for(self._stop.wait(), timeout=HOST_ANSWER_WAIT_S)
            return  # stopped while waiting
        except TimeoutError:
            pass
        contact = self._host_contact
        if contact is None or contact.heard_since(space_id, asked):
            return
        if self._status is not None:
            try:
                await self._status.host_unreachable(space_id, hosts)
            except Exception:
                log.exception("space %s: recording the silent host failed", space_id)
        # A helper only where trigger 10 is wired and we do not hold the
        # roster authority (then we are host-equivalent: nothing to fall
        # back from).
        resume, seats, newest_from = self._resume, self._seat_repo, self._newest_from
        authority = self._roster_authority
        if resume is None or seats is None or newest_from is None or authority is None:
            return
        try:
            if await authority(space_id):
                return
        except Exception:
            log.exception("space %s: reading the roster authority failed", space_id)
            return
        contact.went_silent(space_id, hosts)
        if self._host_silent is not None:
            # v_95: the signed page's rows from any member household,
            # verified — independent of the helper resume below.
            try:
                self._host_silent(space_id)
            except Exception:
                log.exception("space %s: the verified member fetch failed", space_id)
        if self._row_marks is None:
            # No boot cut (the startup read failed): a resume could start
            # past rows still missing — ask no helper rather than guess.
            log.info(
                "space %s: the host did not answer; no boot row marks — "
                "no helper resume",
                space_id,
            )
            return
        try:
            rounds = self._helper_round.get(space_id, 0)
            helpers = await trusted_helpers(
                seats,
                self._federation,
                space_id,
                exclude={*hosts, self._own_instance_id},
                offset=helper_offset(self._own_instance_id, space_id) + rounds,
            )
            if not helpers:
                log.info(
                    "space %s: the host did not answer and no trusted helper "
                    "(admin / moderator household at v_%d) is known — waiting "
                    "for the host",
                    space_id,
                    FederationCapability.MIN_FOR_SPACE_MEDIA_WANTED,
                )
                return
            self._helper_round[space_id] = rounds + 1
            helper = helpers[0]
            since = _resume_since(
                contact.last_heard_iso(space_id),
                await newest_from(space_id, helper, upto=self._row_marks),
                self._helper_asks.get((space_id, helper)),
            )
            log.info(
                "space %s: the host did not answer within %.0f s — asking "
                "trusted helper %s for a resume since %s",
                space_id,
                HOST_ANSWER_WAIT_S,
                helper,
                since,
            )
            asked_at = datetime.now(UTC)
            if await resume.send_request(
                space_id=space_id, instance_id=helper, since=since
            ):
                key = (space_id, helper)
                self._helper_asks[key] = asked_at
                self._helper_asks.move_to_end(key)
                while len(self._helper_asks) > MAX_HELPER_ASKS_TRACKED:
                    self._helper_asks.popitem(last=False)
        except Exception:
            log.exception("space %s: asking a trusted helper failed", space_id)

    # ─── Mesh catch-up (#648) ───────────────────────────────────────

    async def _startup_mesh_catchup(self) -> None:
        """Run one mesh catch-up sweep shortly after boot.

        Triggers 1 and 2 both walk CONFIRMED peers, so neither ever fires
        for a mesh-only host. Without this a restarted household waits a
        full periodic interval before asking for the metadata it lost.
        """
        for delay in (
            STARTUP_MESH_CATCHUP_DELAY_SECONDS,
            *STARTUP_MESH_CATCHUP_RETRY_DELAYS_S,
        ):
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=delay)
                return  # stopped while waiting
            except TimeoutError:
                pass
            try:
                pending = await self._tick_mesh_catchup()
            except Exception:  # pragma: no cover
                log.exception("startup mesh catch-up sweep failed")
                return
            pending += await self._tick_mesh_announce()
            if not pending:
                # Every mesh-only host either got its BEGIN, is already
                # complete, or hit the attempt cap. Nothing left to retry —
                # the periodic tick covers anything that regresses later.
                return

    async def _tick_mesh_catchup(self, *, periodic: bool = False) -> int:
        """Re-issue ``SPACE_SYNC_BEGIN`` for each incomplete mesh-only host;
        on a *periodic* tick also the incremental one to every caught-up (or
        capped) mesh-only host (:meth:`_mesh_incremental`).

        ``Space.owner_instance_id`` is the host, so the predicate is exact
        rather than a heuristic: a space we don't own whose owner is not a
        confirmed peer is reachable only over the mesh. Only spaces we hold
        a seat in (:meth:`_list_joined_remote_spaces`, a follower's
        included). Deliberately calls
        ``begin_mesh_catchup_sync`` and NOT ``enqueue_sync_for_space`` —
        the latter ships a bare ``send_event`` with no requester-side
        receive session, which cannot serve a mesh host at all.

        Returns the number of (space, host) pairs that are still **not
        complete** and still under the attempt cap.

        "Complete" is the sentinel watermark, never "we managed to send a
        BEGIN": a delivered BEGIN only means the host started streaming. It
        can still abandon the stream — e.g. the host invalidates its cached
        route to a just-rebooted requester (as it must, or it would seal
        under a dead key) and then cannot re-discover one, because the
        requester→host direction comes up before host→requester. Treating a
        shipped BEGIN as done left exactly that case waiting for the next
        30-minute tick (#648).
        """
        pending = 0
        pairs: list[tuple[Space, str]] = []
        for joined in await self._list_joined_remote_spaces():
            for target in await self._mesh_targets(joined):
                pairs.append((joined, target))
        for space, host in pairs:
            key = (space.id, host)
            attempts = self._mesh_catchup_attempts.get(key, 0)
            done = key in self._mesh_catchup_done
            if done or attempts >= MAX_MESH_CATCHUP_ATTEMPTS:
                # Caught up (sentinel seen), or the FULL catch-up hit its
                # cap. Every member is equal: like a paired host (trigger
                # 2) the host gets the small incremental BEGIN each
                # periodic tick — an up-to-date one answers with only the
                # signed sentinel — so its silence reaches a helper
                # (trigger 10) and a host ahead of our ``dir_seq`` (v_89)
                # answers with a snapshot. The startup sweep sends it only
                # for that echo. Incremental BEGINs never count against
                # the cap: one per 30-min tick stays under the host's 5/h.
                await self._mesh_incremental(space, host, periodic=periodic, done=done)
                continue
            if await self._federation.is_confirmed_peer(host):
                # Triggers 1/2 own this peer; nothing to do here.
                continue
            # Not complete and not capped → still pending, whatever this
            # attempt does. Counted before the send so a shipped-but-doomed
            # stream keeps the retry loop alive.
            pending += 1
            await self._begin_mesh_catchup(space, host)
        return pending

    async def _begin_mesh_catchup(self, space: Space, host: str) -> bool:
        """One full catch-up BEGIN to the mesh-only *host* of *space*
        (:meth:`_tick_mesh_catchup`, a deferred retry). ``True`` when it
        shipped — only such a BEGIN counts against the attempt cap: a
        ``no_route`` never reached the host, so it never touched the host's
        5/h budget either."""
        self._note_host_asked(space.id, host)
        try:
            dir_seq = await self._directory_echo_for(space.id, host)
            shipped = await self._federation.begin_mesh_catchup_sync(
                space_id=space.id,
                host_instance_id=host,
                # The authority echo is the owner's business alone.
                extra_payload=(
                    await self._echo_for(space.id, host)
                    if host == space.owner_instance_id
                    else None
                ),
                dir_seq=dir_seq,
                roster_digest=await self._roster_digest_for(space.id, host),
                **await self._mesh_page_fields(space.id, host),
            )
        except Exception:  # pragma: no cover — begin_* is fail-soft
            log.exception(
                "mesh catch-up BEGIN failed: space=%s host=%s", space.id, host
            )
            shipped = False
        if shipped:
            key = (space.id, host)
            self._mesh_catchup_attempts[key] = (
                self._mesh_catchup_attempts.get(key, 0) + 1
            )
        return bool(shipped)

    async def _mesh_incremental(
        self,
        space: Space,
        host: str,
        *,
        periodic: bool,
        done: bool,
    ) -> None:
        """The incremental BEGIN to a mesh-only *host* outside the full
        catch-up: every periodic tick, else (startup) only to echo a
        caught-up space's ``dir_seq``. Its answer is waited for (trigger
        10) whether or not a route was found — a BEGIN that could not go out
        is never answered either."""
        if await self._federation.is_confirmed_peer(host):
            return  # Triggers 1/2 own this peer.
        dir_seq = await self._directory_echo_for(space.id, host)
        if not periodic and not (done and dir_seq is not None):
            return
        fields = await self.begin_fields(
            space_id=space.id, peer_instance_id=host, sync_mode="incremental"
        )
        self._note_host_asked(space.id, host)
        try:
            await self._federation.begin_mesh_catchup_sync(
                space_id=space.id,
                host_instance_id=host,
                sync_mode="incremental",
                dir_seq=dir_seq,
                have_seq=fields.get("have_seq"),
                mod_held=await self._moderation_echo_for(space.id, host),
                # The authority echo (v_46, and an admin's ``seed_held``)
                # rides every periodic BEGIN to the owner, as it does to a
                # paired owner — or a seat reached only through a GFS would
                # report a lost seed share once per process at most.
                extra_payload=(
                    await self._echo_for(space.id, host)
                    if host == space.owner_instance_id
                    else None
                ),
                roster_digest=await self._roster_digest_for(space.id, host),
                **await self._mesh_page_fields(space.id, host),
            )
        except Exception:  # pragma: no cover — fail-soft
            log.debug("mesh incremental BEGIN failed", exc_info=True)

    async def _tick_mesh_announce(self, *, nudged: bool = False) -> int:
        """Announce our version to each mesh-only household of our spaces
        not yet reached this process: the hosts of the spaces we joined and
        the member households of every space one of our people is a member
        of. Returns how many are still pending. Never raises. ``nudged``
        (:meth:`nudge_mesh_announce`): households an attempt already failed
        for are left to the tick. One pass at a time: a tick waits for a
        nudged pass under way (the same work it would do itself)."""
        if self._mesh_announce is None:
            return 0
        async with self._mesh_announce_lock:
            return await self._mesh_announce_pass(nudged=nudged)

    async def _mesh_announce_pass(self, *, nudged: bool) -> int:
        """:meth:`_tick_mesh_announce` under its lock."""
        assert self._mesh_announce is not None
        pending = 0
        try:
            targets: set[str] = set()
            for space in await self._list_local_spaces():
                # Every space listed is ours (no bare mirror).
                if space.owner_instance_id != self._own_instance_id:
                    targets.update(await self._mesh_targets(space))
                targets.update(await self._space_repo.list_member_instances(space.id))
            targets -= {"", self._own_instance_id}
            households = sorted(targets)
        except Exception:  # pragma: no cover — defensive
            log.exception(
                "space-sync-scheduler: listing the households to announce "
                "our version to failed"
            )
            return 0
        for household in households:
            if self._stop.is_set():
                break
            if household in self._mesh_announced:
                continue
            failed = self._mesh_announce_failed.get(household, 0)
            if nudged and failed:
                continue
            slow = failed >= MAX_MESH_ANNOUNCE_ATTEMPTS
            if slow and (failed + 1 - MAX_MESH_ANNOUNCE_ATTEMPTS) % (
                MESH_ANNOUNCE_SLOW_EVERY
            ):
                self._mesh_announce_failed[household] = failed + 1  # a skip
                continue
            try:
                if await self._federation.is_confirmed_peer(household):
                    self._mesh_announce_failed.pop(household, None)
                    continue
                done = await self._mesh_announce(household)
            except Exception:
                log.exception("mesh version announcement to %s failed", household)
                done = False
            if done:
                self._mesh_announced.add(household)
                self._mesh_announce_failed.pop(household, None)
                continue
            self._mesh_announce_failed[household] = failed + 1
            if slow:
                continue
            pending += 1
            if failed + 1 >= MAX_MESH_ANNOUNCE_ATTEMPTS:
                log.info(
                    "mesh version announcement: no route to %s after %d "
                    "attempts — tried again every %d sweeps",
                    household,
                    MAX_MESH_ANNOUNCE_ATTEMPTS,
                    MESH_ANNOUNCE_SLOW_EVERY,
                )
        return pending

    async def _mesh_targets(self, space: Space) -> list[str]:
        """Who a mesh catch-up / version announcement for *space* goes to:
        its owner, and — on a household a delegated admin invited — that
        inviting admin household while it is host-equivalent here
        (:mod:`socialhome.federation.host_equivalence`). The owner may not
        know of us yet, or be offline; the inviter seated us."""
        return await acting_hosts(
            self._space_repo,
            self._seat_repo,
            space,
            own_instance_id=self._own_instance_id,
        )

    async def _list_joined_remote_spaces(self) -> list[Space]:
        """Spaces hosted elsewhere in which one of our people holds a seat —
        a follower (``subscriber``) seat included (v_96: a follower is a
        member with the read-only role on every path, so it BEGINs its host
        like a member, and gets what a member gets — P10). A bare
        mirror with no seat of ours never contacts the host."""
        return [
            space
            for space in await self._list_local_spaces()
            if space.owner_instance_id
            and space.owner_instance_id != self._own_instance_id
        ]

    async def _list_local_spaces(self) -> list[Space]:
        """The spaces we sync: every space we host, and every space hosted
        elsewhere — of any type, a GLOBAL one included (a household seated
        from an invite link or through the GFS too) — in which one of our
        people holds a seat and that has not ended for us. A space our last
        person left, one that ended on its host, or a bare (directory)
        mirror with no seat is no space of ours: whatever rows it still
        holds, nobody is asked for it."""
        spaces = (
            await self._space_repo.list_by_type(SpaceType.HOUSEHOLD)
            + await self._space_repo.list_by_type(SpaceType.PUBLIC)
            + await self._space_repo.list_by_type(SpaceType.PRIVATE)
            + await self._space_repo.list_by_type(SpaceType.GLOBAL)
        )
        out: list[Space] = []
        for space in spaces:
            if space.dissolved:
                continue
            if await member_household_here(
                self._space_repo, space, own_instance_id=self._own_instance_id
            ):
                out.append(space)
        return out

    async def _list_local_space_ids(self) -> list[str]:
        return [s.id for s in await self._list_local_spaces()]
