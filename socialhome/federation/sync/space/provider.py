"""Provider-side space sync (§25.6).

:class:`SpaceSyncService.stream_initial` walks :data:`RESOURCE_ORDER`,
paginates each resource via its exporter, encrypts + signs chunks,
and writes them to the DataChannel. Emits a final
``__complete__`` sentinel when done.

:class:`SpaceSyncService.stream_request_more` streams the slice asked
for by a peer's ``SPACE_SYNC_REQUEST_MORE`` event (after S-12 clamping).

Callers fire-and-forget via ``asyncio.create_task``; the session
record tracks the task so :class:`SyncSessionManager.close_session`
can cancel mid-stream if the peer gives up.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import sqlite3
from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any, Protocol

import nbjson

from ....domain.federation import (
    DELIVERY_ERROR_RELAY_THROTTLED,
    DELIVERY_ERROR_ROUTE_COOLDOWN,
    DeliveryResult,
    FederationEventType,
)
from ....domain.federation_capabilities import FederationCapability
from ....domain.file_hashes import file_hashes_to_wire
from ....domain.relay_media_frame import RELAY_SYNC_RECORD_MAX_BYTES
from ....domain.space_media_ref import (
    FILE_HASH_RESOURCES,
    MEDIA_REF_RESOURCES,
    MEDIA_REFS_FIELD,
    PAGE_HISTORY_FILES,
    STREAM_HISTORY_FILES,
    described_record_urls,
    page_media_urls,
    recent_history_files,
    record_file_urls,
)
from ....services.space_media_names import space_own_files
from .exporter import (
    FETCHED_ROWS_RESOURCE,
    LISTING_RESOURCE,
    RESOURCE_ORDER,
    BatchedExporter,
    ChunkBuilder,
    ConditionalExporter,
    IncrementalExporter,
    ResourceExporter,
    record_batches,
    serialise_chunk,
)
from .exporters.bazaar import BazaarExporter
from .exporters.calendar import CalendarExporter
from .exporters.members import PreModeratorMembersExporter
from .exporters.polls import PollsExporter
from .exporters.posts import PostsExporter
from .exporters.schedules import SchedulesExporter
from .exporters.timetables_deleted import TimetablesDeletedExporter
from .file_gate import CatchUpFileGates
from .watermark import session_shape
from .window import SyncWindows

if TYPE_CHECKING:
    from ...sync_manager import SyncSessionRecord
    from .exporter import ResourceExporter
    from .watermark import SyncWatermarks

log = logging.getLogger(__name__)


#: Consecutive failed chunk ships after which ``stream_initial`` gives up.
#: Each attempt on the mesh path costs a BFS plus a 3-hop signed round, so
#: continuing to push into a broken path is pure cost — the requester's
#: re-BEGIN is what recovers the stream (#648).
MAX_CONSECUTIVE_CHUNK_FAILURES: int = 3

#: ``DeliveryResult.error`` for a chunk the session's DataChannel refused
#: (closed — the requester went away mid-stream — or backpressured). Not a
#: waitable window: it counts a strike like any other failed delivery.
SYNC_ERROR_RTC_CHANNEL: str = "rtc_channel_unavailable"

#: Upper bound on a single wait for a route-discovery negative cooldown.
#: ``RouteDiscoveryService.ROUTE_NEGATIVE_COOLDOWN_S`` is 30 s today; the cap
#: is deliberately a local constant rather than an import of that value, so a
#: wrong/huge ``retry_after_s`` (a future cooldown change, a mocked sender)
#: can never park a provider task for an unbounded time.
MAX_ROUTE_COOLDOWN_WAIT_S: float = 35.0

#: How many cooldown windows ONE stream will wait out before a cooldown
#: failure starts counting against :data:`MAX_CONSECUTIVE_CHUNK_FAILURES`
#: like any other failure. Two waits ≈ a minute of patience for a route that
#: is genuinely coming back (one lost discovery window, one retry); a
#: household that is actually unreachable still terminates the stream.
MAX_ROUTE_COOLDOWN_WAITS: int = 2

#: Upper bound on a single wait for a connection-server relay 429.
#: :data:`~socialhome.federation.invite_bootstrap.RELAY_THROTTLE_COOLDOWN_S`
#: is what the sender actually reports; like the route-cooldown cap above
#: this is a deliberately local ceiling so a wrong ``retry_after_s`` cannot
#: park a provider task.
MAX_RELAY_THROTTLE_WAIT_S: float = 10.0

#: How many relay windows ONE stream will wait out. Much larger than
#: :data:`MAX_ROUTE_COOLDOWN_WAITS` because the two conditions are not
#: comparable: a route cooldown is an anomaly (discovery found nothing),
#: while relay back-pressure is the *expected* steady state of a big
#: catch-up — a household seated from an invite link has no other
#: transport, so a few hundred chunks meeting a per-minute window is
#: normal operation, not a broken path. ~20 waits ≈ 100 s of patience,
#: still bounded so a relay that never lets us through terminates.
MAX_RELAY_THROTTLE_WAITS: int = 20

#: A full catch-up ships the files of the items created in the last 30
#: days only — on every path. An older file arrives when a member opens it
#: (v_92 ``SPACE_MEDIA_WANTED``).
CATCHUP_MEDIA_MAX_AGE_S: int = 30 * 86_400
#: … at most this many files per stream, newest first across every kind of
#: item (≈ 60 MB at ~300 KB a picture, mostly from the GFS cache for a
#: reader behind one while a file is ≤ 3 days old).
CATCHUP_MEDIA_MAX_FILES: int = 200


class _ItemFiles(Protocol):
    async def recent_item_files(
        self, space_id: str, *, cutoff: str, limit: int
    ) -> list[tuple[str, str, str | None, list[str]]]: ...


def _wait_budget(error: str) -> tuple[int, float] | None:
    """``(max waits per stream, ceiling on one wait)`` for a waitable failure.

    Two delivery failures are *windows* rather than broken paths: mesh
    route-discovery's negative cooldown and the connection-server relay's
    per-minute limit. Both mean "we never got a fair attempt"; everything
    else means "we tried and it did not work" and counts a strike.

    Resolved per call rather than baked into a module-level table so the
    caps stay patchable in tests — and so the two budgets can never be
    conflated into one number, which is the bug that let a stream arrive
    at the relay window with its route-cooldown patience already spent.
    """
    if error == DELIVERY_ERROR_ROUTE_COOLDOWN:
        return MAX_ROUTE_COOLDOWN_WAITS, MAX_ROUTE_COOLDOWN_WAIT_S
    if error == DELIVERY_ERROR_RELAY_THROTTLED:
        return MAX_RELAY_THROTTLE_WAITS, MAX_RELAY_THROTTLE_WAIT_S
    return None


#: Resources a plain member household (not the host, nor a delegated admin
#: serving as host — ``host_equivalence.serves_as_host``) streams only for
#: its own people
#: (:meth:`SpaceSyncService.attach_roster_authority`). Every receiver takes
#: the roster and the moderation list only from the roster authority
#: (``receiver._admit``), so ``bans`` goes not at all; ``members`` goes for
#: the picture resets only the member's own household may make; and
#: ``member_pictures`` for the pictures only it may ship (``acts_for``).
_OWN_PEOPLE_RESOURCES: frozenset[str] = frozenset(
    {"bans", "members", "member_pictures"}
)


def _user_of(record: dict[str, Any]) -> str | None:
    return str(record.get("user_id") or "")


def _first_of(*fields: str) -> Callable[[dict[str, Any]], str | None]:
    """The owner is the first of *fields* the record carries; a record
    naming none is kept (``None``) — the receiver judges it itself."""

    def _owner(record: dict[str, Any]) -> str | None:
        for name in fields:
            value = record.get(name)
            if value:
                return str(value)
        return None

    return _owner


def _gallery_owner(record: dict[str, Any]) -> str | None:
    if record.get("kind") == "album":
        return _first_of("owner_user_id", "owner_id")(record)
    return _first_of("uploaded_by", "uploader")(record)


#: The content a plain member household streams only for its own people
#: (step 16): each resource's record → the user who made it, the person
#: ``receiver._admit`` requires the provider to speak for (``acts_for``)
#: before it adds the row. Removals, zones, timetables, schedules and the
#: chat are not here: their own rules (a moderator household may remove
#: anyone's row, an admin household owns zones…) are the receiver's.
_OWN_CONTENT_OWNERS: dict[str, Callable[[dict[str, Any]], str | None]] = {
    "posts": _first_of("author"),
    "comments": _first_of("author"),
    "task_lists": _first_of("created_by"),
    "tasks": _first_of("created_by"),
    "tasks_archived": _first_of("created_by"),
    "pages": _first_of("created_by"),
    "stickies": _first_of("author", "created_by"),
    "calendar": _first_of("created_by"),
    "gallery": _gallery_owner,
    "bazaar": _first_of("seller_user_id"),
}


#: v_80 — records of one resource a stream to a link-joined member describes
#: (newest first): each costs a seal (cached) and, once per GFS, an upload.
MAX_CATCHUP_MEDIA_RECORDS: int = 500


class _MediaPlanner(Protocol):
    async def is_relay_reader(self, instance_id: str) -> bool: ...

    async def reads_space_from_cache(self, space_id: str, instance_id: str) -> bool: ...

    async def takes_relay_frames(self, instance_id: str) -> bool: ...

    async def stored_plan_for_reader(
        self, space_id: str, media_urls: list[str], instance_id: str, *, item_id: str
    ) -> Any: ...

    async def plan_for_reader(
        self,
        space_id: str,
        media_urls: list[str],
        instance_id: str,
        *,
        item_id: str,
        stream: object | None = None,
    ) -> Any: ...

    async def upload(self, plan: Any) -> None: ...


def _note_held_back(session: SyncSessionRecord, exporter: object) -> None:
    """v_97 (review M3, Fable M1) — a record held back (a file still on its
    way here): the watermark stays and the next stream sends it. Marked as
    soon as the slice defers one — before its next chunk or the sentinel
    goes, not only once the slice ended."""
    if getattr(exporter, "deferred", False):
        session.held_back = True
        session.stream_clean = False


class _WithMediaRefs:
    """v_80 — a resource streamed to a member household seated from an
    invite link whose GFS keeps a space media cache: each record that shows
    files carries their ``media_refs`` descriptor (computed from our copy of
    the file — the deterministic seal gives the same address every time).
    At most :data:`MAX_CATCHUP_MEDIA_RECORDS` records per resource per
    stream.

    ``stored_only`` (a v_92 requester whose relay takes binary frames,
    which gets a catch-up's files like any member — the bounded catch-up
    push and ``SPACE_MEDIA_WANTED``):
    only the files its GFS is already known to hold are described, and
    nothing is uploaded. Otherwise (a v_80 requester, which can ask for
    nothing) every file is described and queued for upload to its GFS.

    ``lazy`` (v_97, owner 2026-11-27 — a household that reads a GFS space
    from the cache only, which never asks for a file nor gets one pushed):
    EVERY record is described, from our copy, never uploaded — no record
    or byte budget, since a record without a descriptor would leave its
    files unreachable. The cost is CPU only: each file is sealed once per
    stream in a worker thread (the uploader caps the household's sealing
    workers and remembers each address, so the next requester of the same
    epoch costs a lookup); the stream yields between records."""

    __slots__ = (
        "_budget",
        "_inner",
        "_lazy",
        "_media",
        "_requester",
        "_stored_only",
        "_stream",
        "deferred",
        "resource",
    )

    def __init__(
        self,
        inner: ResourceExporter,
        media: _MediaPlanner,
        requester: str,
        *,
        stored_only: bool = False,
        lazy: bool = False,
    ) -> None:
        self._inner = inner
        self._media = media
        self._requester = requester
        self._stored_only = stored_only
        self._lazy = lazy and not stored_only
        self._budget = MAX_CATCHUP_MEDIA_RECORDS
        #: This stream, as the uploader counts a file's describe misses
        #: (one per stream, Fable I2).
        self._stream = object()
        self.resource = inner.resource
        #: v_97 — a record held back: a file it shows is still on its way
        #: here from the GFS. The stream then keeps the requester's
        #: watermark, so the next one sends the record, described.
        self.deferred = False

    async def describe(
        self, space_id: str, rows: list[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        """*rows* described for the requester (a verified fetch's rows,
        review M2); a row held back sets :attr:`deferred`."""
        return await self._add(space_id, rows)

    @property
    def inner(self) -> ResourceExporter:
        """The plain exporter — what the quiet check reads (review M3: no
        file is sealed or fetched inside the BEGIN handler)."""
        return self._inner

    async def _add(
        self, space_id: str, rows: list[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for row in rows:
            urls = described_record_urls(self.resource, row)
            if urls and (self._lazy or self._budget > 0):
                # The item the descriptor is sealed for — the id the reader
                # keeps it under: a bazaar listing is its wrapper post's.
                item_id = str(
                    (row.get("post_id") if self.resource == "bazaar" else row.get("id"))
                    or ""
                )
                try:
                    if self._stored_only:
                        # Only blobs its GFS is known to hold, address for
                        # address — looked up, never sealed; nothing is
                        # uploaded.
                        plan = await self._media.stored_plan_for_reader(
                            space_id, urls, self._requester, item_id=item_id
                        )
                    else:
                        # Sealed for the record's own item — the id the
                        # reader keeps the descriptor (and opens the blob)
                        # under.
                        plan = await self._media.plan_for_reader(
                            space_id,
                            urls,
                            self._requester,
                            item_id=item_id,
                            stream=self._stream,
                        )
                except Exception:
                    log.warning(
                        "sync: media of a %s record not described for %s",
                        self.resource,
                        self._requester,
                        exc_info=True,
                    )
                    if self._lazy:
                        # Never undescribed to a cache-only reader: the
                        # next stream sends it (review H3c).
                        self.deferred = True
                        continue
                    plan = None
                if self._lazy:
                    # Sealing ran in a worker thread; let other work in
                    # between records of a long stream.
                    await asyncio.sleep(0)
                elif not self._stored_only:
                    # Every described record costs a seal and an upload.
                    self._budget -= 1
                if self._lazy and plan is not None and plan.pending:
                    # Never without a descriptor to a cache-only reader (it
                    # would ask for the file): the next stream sends it.
                    self.deferred = True
                    continue
                if plan is not None:
                    if self._stored_only:
                        # Only a descriptor that goes out spends the budget.
                        self._budget -= 1
                    row = {**row, MEDIA_REFS_FIELD: plan.wire()}
                    if not self._stored_only:
                        await self._media.upload(plan)
            out.append(row)
        return out

    async def list_records(self, space_id: str) -> list[dict[str, Any]]:
        return await self._add(space_id, await self._inner.list_records(space_id))

    async def iter_batches(self, space_id: str) -> AsyncIterator[list[dict[str, Any]]]:
        inner = self._inner
        if not isinstance(inner, BatchedExporter):
            yield await self.list_records(space_id)
            return
        async for batch in inner.iter_batches(space_id):
            yield await self._add(space_id, batch)

    async def iter_changed(
        self, space_id: str, since: int
    ) -> AsyncIterator[list[dict[str, Any]]]:
        inner = self._inner
        if not isinstance(inner, IncrementalExporter):
            async for batch in self.iter_batches(space_id):
                yield batch
            return
        async for batch in inner.iter_changed(space_id, since):
            yield await self._add(space_id, batch)


#: v_85 — records of one resource a host's stream hashes the files of (its
#: own copies; a file is read once per change — the hasher caches by size
#: and mtime). Records past it stream without a map (a new receiver gives
#: their files the legacy names).
MAX_CATCHUP_HASHED_RECORDS: int = 200


class _FileHasher(Protocol):
    async def hashes_for(self, urls: Any) -> dict: ...


class _SyncPages(Protocol):
    async def listing_records(
        self,
        *,
        space_id: str,
        page_ref: Any,
        buckets: list[int],
        requester_version: int,
    ) -> list[dict]: ...

    async def fetch_records(
        self,
        *,
        space_id: str,
        page_ref: Any,
        buckets: list[int],
        requester_version: int,
        have: frozenset[bytes] | None,
        max_record_bytes: int | None,
    ) -> tuple[list[dict], list[dict]]: ...

    async def offer_page(
        self,
        *,
        space_id: str,
        requester: str,
        requester_version: int,
        requester_ref: Any,
        fetch: bool = False,
    ) -> None: ...


class _WithFileHashes:
    """v_85 — a resource the host (or a delegated admin) streams to a v_85
    requester: each record that shows files carries their ``files`` hash
    map, computed from OUR copy of each file — content from before v_85
    included (owner decision B). Receivers take it from the host only. At
    most :data:`MAX_CATCHUP_HASHED_RECORDS` records per resource per
    stream."""

    __slots__ = ("_budget", "_hasher", "_inner", "resource")

    def __init__(self, inner: ResourceExporter, hasher: _FileHasher) -> None:
        self._inner = inner
        self._hasher = hasher
        self._budget = MAX_CATCHUP_HASHED_RECORDS
        self.resource = inner.resource

    async def _add(self, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for row in rows:
            urls = record_file_urls(self.resource, row)
            if urls and self._budget > 0:
                self._budget -= 1
                try:
                    wire = file_hashes_to_wire(await self._hasher.hashes_for(urls))
                except Exception:
                    log.warning(
                        "sync: files of a %s record not hashed",
                        self.resource,
                        exc_info=True,
                    )
                    wire = {}
                if wire:
                    row = {**row, **wire}
            out.append(row)
        return out

    async def list_records(self, space_id: str) -> list[dict[str, Any]]:
        return await self._add(await self._inner.list_records(space_id))

    async def iter_batches(self, space_id: str) -> AsyncIterator[list[dict[str, Any]]]:
        inner = self._inner
        if not isinstance(inner, BatchedExporter):
            yield await self.list_records(space_id)
            return
        async for batch in inner.iter_batches(space_id):
            yield await self._add(batch)

    async def iter_changed(
        self, space_id: str, since: int
    ) -> AsyncIterator[list[dict[str, Any]]]:
        inner = self._inner
        if not isinstance(inner, IncrementalExporter):
            async for batch in self.iter_batches(space_id):
                yield batch
            return
        async for batch in inner.iter_changed(space_id, since):
            yield await self._add(batch)


class _WithoutBanReasons:
    """The ``bans`` resource without each ban's free-text ``reason`` — for
    a household holding no owner / admin seat (owner 2026-11-27)."""

    __slots__ = ("_inner", "resource")

    def __init__(self, inner: ResourceExporter) -> None:
        self._inner = inner
        self.resource = inner.resource

    async def list_records(self, space_id: str) -> list[dict[str, Any]]:
        return [
            {k: v for k, v in r.items() if k != "reason"}
            for r in await self._inner.list_records(space_id)
        ]


class _OwnPeopleOnly:
    """A resource narrowed to this household's own people: a record is kept
    when its owner (``owner_of``, by default its ``user_id``) is one of them,
    or when it names none."""

    __slots__ = ("_inner", "_own", "_owner_of", "resource")

    def __init__(
        self,
        inner: ResourceExporter,
        own: Callable[[str], Awaitable[set[str]]],
        owner_of: Callable[[dict[str, Any]], str | None] = _user_of,
    ) -> None:
        self._inner = inner
        self._own = own
        self._owner_of = owner_of
        self.resource = inner.resource

    def _keep(self, rows: list[dict[str, Any]], own: set[str]) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for r in rows:
            owner = self._owner_of(r)
            if owner is None or owner in own:
                out.append(r)
        return out

    async def list_records(self, space_id: str) -> list[dict[str, Any]]:
        own = await self._own(space_id)
        return self._keep(await self._inner.list_records(space_id), own)

    async def iter_batches(self, space_id: str) -> AsyncIterator[list[dict[str, Any]]]:
        """The inner exporter's pages, narrowed the same way."""
        own = await self._own(space_id)
        inner = self._inner
        if not isinstance(inner, BatchedExporter):
            yield self._keep(await inner.list_records(space_id), own)
            return
        async for batch in inner.iter_batches(space_id):
            yield self._keep(batch, own)

    async def iter_changed(
        self, space_id: str, since: int
    ) -> AsyncIterator[list[dict[str, Any]]]:
        """The inner exporter's changed rows, narrowed the same way."""
        own = await self._own(space_id)
        inner = self._inner
        if not isinstance(inner, IncrementalExporter):
            async for batch in self.iter_batches(space_id):
                yield batch
            return
        async for batch in inner.iter_changed(space_id, since):
            yield self._keep(batch, own)


#: The resources with no change stamp, which a session used to stream
#: whole every time: the roster and the moderation list. An incremental
#: session sends them only when they differ from what this household last
#: streamed to the requester (:class:`_UnlessUnchanged`, #2(c)).
_KEPT_FULL_RESOURCES: frozenset[str] = frozenset({"bans", "members"})

#: ``(space_id, requester, resource) -> (records digest, snapshot)`` of the
#: last clean, confirmed stream — in memory only: a restarted household
#: streams each roster once more.
_SentMap = dict[tuple[str, str, str], tuple[str, int]]


def _records_digest(records: list[dict[str, Any]]) -> str:
    """Order-free: rows tied on the listing's sort key (``joined_at``) may
    come back in any order, which is no change."""
    digest = hashlib.sha256()
    for row in sorted(nbjson.dumps(r, option=nbjson.OPT_SORT_KEYS) for r in records):
        digest.update(row)
        digest.update(b"\n")
    return digest.hexdigest()


class _UnlessUnchanged:
    """A kept-full resource that an incremental session sends only when it
    changed since the stream the requester confirmed (#2(c)).

    The records are read and digested every session; they are skipped when
    the digest equals the one of the last clean, confirmed stream to this
    requester AND the session's watermark still covers that stream (a
    household restored from a backup echoes an older ``have_seq``, so its
    ``since`` falls below it and the records go again). The digest of what
    this session holds is noted on the session; :meth:`SpaceSyncService.
    confirm_complete` keeps it once the requester confirms. A full session
    (``since`` ``None``) streams through :meth:`list_records`, as always."""

    __slots__ = ("_inner", "_prior", "_session", "resource")

    def __init__(
        self,
        inner: ResourceExporter,
        session: SyncSessionRecord,
        prior: tuple[str, int] | None,
    ) -> None:
        self._inner = inner
        self._session = session
        self._prior = prior
        self.resource = inner.resource

    async def _read(self, space_id: str) -> tuple[list[dict[str, Any]], str]:
        records = await self._inner.list_records(space_id)
        digest = _records_digest(records)
        self._session.kept_full_digests[self.resource] = digest
        return records, digest

    async def list_records(self, space_id: str) -> list[dict[str, Any]]:
        records, _digest = await self._read(space_id)
        return records

    async def iter_changed(
        self, space_id: str, since: int
    ) -> AsyncIterator[list[dict[str, Any]]]:
        records, digest = await self._read(space_id)
        prior = self._prior
        if prior is not None and prior[0] == digest and since >= prior[1]:
            return
        yield records


class SpaceSyncService:
    """Streams encrypted space content over a negotiated DataChannel."""

    __slots__ = (
        "_admin_gate",
        "_builder",
        "_exporters",
        "_federation",
        "_file_gates",
        "_file_hasher",
        "_inviter_proof_for",
        "_item_files",
        "_media_gfs",
        "_media_sync",
        "_member_gate",
        "_own_members",
        "_owner_statement_for",
        "_page_media_refs",
        "_page_repo",
        "_pages_hosted",
        "_roster_authority",
        "_roster_sent",
        "_sig_suite",
        "_sync_pages",
        "_watermarks",
        "_windows",
    )

    async def _offer_page(self, session: SyncSessionRecord) -> None:
        """v_95: the stream ends — when the requester's BEGIN ``page`` shows
        it missed a push, the page service sends it the newest page as its
        own ``SPACE_SYNC_PAGE`` event (never on the sentinel), and a seal due
        here starts. To any seated household — a follower's too (P10: a
        follower syncs like a member, the page commits the rows it holds)."""
        if (
            self._sync_pages is None
            or self._member_gate is None
            or not await self._member_gate(
                session.space_id, session.requester_instance_id
            )
        ):
            return
        await self._sync_pages.offer_page(
            space_id=session.space_id,
            requester=session.requester_instance_id,
            requester_version=await self._session_version(session),
            requester_ref=getattr(session, "page_ref", None),
            fetch=bool(getattr(session, "want_rows", False)),
        )

    async def _sentinel_proof(self, space_id: str) -> dict | None:
        if self._inviter_proof_for is None:
            return None
        try:
            return await self._inviter_proof_for(space_id)
        except Exception:
            log.exception("sync: inviter proof for %s failed", space_id)
            return None

    async def _sentinel_statement(self, space_id: str) -> dict | None:
        if self._owner_statement_for is None:
            return None
        try:
            return await self._owner_statement_for(space_id)
        except Exception:
            log.exception("sync: owner statement for %s failed", space_id)
            return None

    def __init__(
        self,
        *,
        builder: ChunkBuilder,
        exporters: dict[str, ResourceExporter],
        sig_suite: str = "ed25519",
        media_sync=None,
        item_files: _ItemFiles | None = None,
        windows: SyncWindows | None = None,
        watermarks: SyncWatermarks | None = None,
        owner_statement_for: Callable[[str], Awaitable[dict | None]] | None = None,
        inviter_proof_for: Callable[[str], Awaitable[dict | None]] | None = None,
    ) -> None:
        self._builder = builder
        #: Migration 0093 — the owner statement each stream's sentinel
        #: carries (``None``: none).
        self._owner_statement_for = owner_statement_for
        #: Migration 0093 — our own inviter proof (a delegated admin) each
        #: sentinel carries (``None``: none).
        self._inviter_proof_for = inviter_proof_for
        #: §25.6 incremental sessions (migration 0086): the per-household
        #: watermark a periodic session streams covered rows above. ``None``
        #: (not wired): every session streams in full, as before.
        self._watermarks = watermarks
        self._roster_sent: _SentMap = {}
        #: The space's retention window bounds the catch-up media as it
        #: bounds the metadata chunks (the exporters hold their own).
        #: ``None``: no window known — everything (keep forever).
        self._windows = windows
        self._exporters = exporters
        self._sig_suite = sig_suite
        #: Optional — when wired, the provider enqueues the files of the
        #: space's recent items after the metadata chunks stream, so a
        #: catch-up sync ALSO ships the pictures (not just the rows).
        self._media_sync = media_sync
        #: The space's recent items and the files they show — the bounded
        #: catch-up media's candidates (:meth:`_enqueue_catchup_media`).
        self._item_files: _ItemFiles | None = item_files
        #: v_82 — space pages, whose files (cover, body pictures) ride the
        #: catch-up media of the space's host (:meth:`attach_pages`).
        self._page_repo = None
        self._page_media_refs = None
        self._pages_hosted: Callable[[str], Awaitable[bool]] | None = None
        #: Set by :meth:`attach_federation` after the federation
        #: service is constructed (resolves the chicken/egg between
        #: ``FederationService`` and ``SpaceSyncService``). Required
        #: for HTTPS-mode chunk delivery (``session.transport_mode ==
        #: "https"``); ``_send`` falls back to RTC when ``None``.
        self._federation = None
        #: Who may receive the chat (v_55) by catch-up:
        #: ``(space_id, requester_instance_id) -> bool`` — a household
        #: holding a seat, a follower's included (P10;
        #: :meth:`SpaceWriterHouseholds.may_receive` with ``SEAT_ROLES``).
        #: ``None`` streams none of it (fail closed).
        self._member_gate: Callable[[str, str], Awaitable[bool]] | None = None
        #: Who may receive a ban's free-text ``reason``:
        #: ``(space_id, requester_instance_id) -> bool`` — a household
        #: holding an owner / admin seat (owner 2026-11-27, every role
        #: alike). ``None`` strips it for everyone (fail closed).
        self._admin_gate: Callable[[str, str], Awaitable[bool]] | None = None
        #: Whether this household may speak for a space's roster:
        #: ``space_id -> bool`` (``serves_as_host``: the owner, or a delegated
        #: admin — live admin seat, the pinned key's seed — that may be a
        #: member's trusted inviter). ``None``: every session
        #: streams the roster, as before.
        self._roster_authority: Callable[[str], Awaitable[bool]] | None = None
        #: ``space_id -> this household's own people`` — the only pictures
        #: a plain member household's ``member_pictures`` carries.
        self._own_members: Callable[[str], Awaitable[set[str]]] | None = None
        #: v_80 — describes the files of a stream to a link-joined member
        #: and uploads them to its GFS (``None``: no descriptors).
        self._media_gfs: _MediaPlanner | None = None
        #: v_85 — hashes the files of the records the host streams
        #: (``None``: no ``files`` maps).
        self._file_hasher: _FileHasher | None = None
        #: v_86 — which files of a row this household ships on catch-up
        #: (``None``: every file of every row, as before).
        self._file_gates: CatchUpFileGates | None = None
        #: v_95 — signed sync pages: each sentinel carries the newest page
        #: held here (``None``: no pages).
        self._sync_pages: _SyncPages | None = None

    def attach_sync_pages(self, pages: _SyncPages) -> None:
        """Wire the v_95 sync pages (``docs/protocol/sync-pages.md``)."""
        self._sync_pages = pages

    def attach_file_gates(self, gates: CatchUpFileGates) -> None:
        """Wire the v_86 catch-up file gate: on a full stream a non-host
        household ships only its own people's files (:mod:`.file_gate`)."""
        self._file_gates = gates

    def attach_file_hasher(self, hasher: _FileHasher) -> None:
        """Wire the household's file hasher (v_85): records with files that
        this household streams as the space's host (or a delegated admin)
        to a v_85 requester carry ``files``."""
        self._file_hasher = hasher

    def attach_media_gfs(self, media_gfs: _MediaPlanner) -> None:
        """Wire the v_80 GFS media uploader: posts / calendar / gallery
        records streamed to a member seated from an invite link at
        ``FederationCapability.MIN_FOR_SPACE_MEDIA_REFS`` (sync line 80)
        carry ``media_refs``."""
        self._media_gfs = media_gfs

    def attach_pages(
        self, page_repo, *, hosts: Callable[[str], Awaitable[bool]], media_refs
    ) -> None:
        """Wire the space pages (v_82): the host's catch-up ships each
        page's files to a requester at v_82 — a page keeps the names the
        host's version shows, which only the host fills on a receiver — and
        a link-joined one gets them as the ``pages`` records' descriptor.
        ``hosts(space_id)``: whether this household is the space's host.
        Only the space's own files ship (``media_refs.confined_to_space``):
        a page stored before v_82 may name a household file."""
        self._page_repo = page_repo
        self._pages_hosted = hosts
        self._page_media_refs = media_refs

    async def _takes_page_media(self, space_id: str, requester: str) -> bool:
        """Whether *requester* gets the files of *space_id*'s pages from us:
        we host the space, and it is at v_82 (unknown without federation)."""
        if self._pages_hosted is None or not await self._pages_hosted(space_id):
            return False
        if self._federation is None:
            return True
        return bool(
            await self._federation.space_member_supports(
                requester, min_version=FederationCapability.MIN_FOR_PAGE_MEDIA
            )
        )

    def attach_roster_authority(
        self,
        check: Callable[[str], Awaitable[bool]],
        *,
        own_members: Callable[[str], Awaitable[set[str]]] | None = None,
    ) -> None:
        """Wire who streams the roster. A household no receiver takes it
        from (a plain member household) leaves ``members`` / ``bans`` out
        and streams only its own people's pictures: its ``space_members``
        also mirrors the host's members, whose pictures every receiver
        refuses from it (``receiver._admit``: ``acts_for``)."""
        self._roster_authority = check
        self._own_members = own_members

    def attach_member_gate(self, gate: Callable[[str, str], Awaitable[bool]]) -> None:
        """Wire who may receive a space's chat by catch-up — any seated
        household, a follower's included (P10, owner 2026-11-26)."""
        self._member_gate = gate

    def attach_admin_gate(self, gate: Callable[[str, str], Awaitable[bool]]) -> None:
        """Wire who may receive a ban's ``reason`` by catch-up: a household
        holding an owner / admin seat (owner 2026-11-27)."""
        self._admin_gate = gate

    async def _exporter_for(
        self, resource: str, session: SyncSessionRecord
    ) -> ResourceExporter | None:
        """The exporter for ``resource``, shaped for this requester and —
        on a plain member household — narrowed to its own people's content
        (:data:`_OWN_CONTENT_OWNERS`, step 16). v_80: toward a link-joined
        member, records that show files carry ``media_refs``."""
        exporter = await self._shaped_exporter(resource, session)
        if (
            exporter is not None
            and resource == "bans"
            and not (
                self._admin_gate is not None
                and await self._admin_gate(
                    session.space_id, session.requester_instance_id
                )
            )
        ):
            # Who is banned and by whom (authorship checks, a person ban's
            # lift) reach every seated household; why only an owner / admin
            # household (owner 2026-11-27, every role alike). ``bans`` is not
            # committed by a sync page, so no checksum differs.
            exporter = _WithoutBanReasons(exporter)
        owner_of = _OWN_CONTENT_OWNERS.get(resource)
        if not (
            exporter is None
            or owner_of is None
            or self._own_members is None
            or self._roster_authority is None
            or await self._roster_authority(session.space_id)
        ):
            exporter = _OwnPeopleOnly(exporter, self._own_members, owner_of)
        if (
            exporter is not None
            and resource in FILE_HASH_RESOURCES
            and self._file_hasher is not None
            and self._roster_authority is not None
            and await self._roster_authority(session.space_id)
            and await self._session_version(session)
            >= FederationCapability.MIN_FOR_CONTENT_FILE_HASHES
        ):
            # v_85 — the host (or a delegated admin) vouches for the files
            # it streams: each record carries their hashes (decision B).
            exporter = _WithFileHashes(exporter, self._file_hasher)
        if exporter is not None:
            exporter = await self._with_media_refs(exporter, resource, session)
        return exporter

    async def _with_media_refs(
        self, exporter: ResourceExporter, resource: str, session: SyncSessionRecord
    ) -> ResourceExporter:
        """*exporter* wrapped so its records describe their files
        (:class:`_WithMediaRefs`) for a requester that takes them from a GFS
        media cache — a stream's records and a verified fetch's rows alike
        (review M2)."""
        if (
            resource in MEDIA_REF_RESOURCES
            and self._media_gfs is not None
            and await self._reads_from_cache(session)
            and (
                resource != "pages"
                or await self._takes_page_media(
                    session.space_id, session.requester_instance_id
                )
            )
        ):
            return _WithMediaRefs(
                exporter,
                self._media_gfs,
                session.requester_instance_id,
                stored_only=await self._narrow_gfs_catchup(session),
                lazy=await self._media_gfs.reads_space_from_cache(
                    session.space_id, session.requester_instance_id
                ),
            )
        return exporter

    async def _described_rows(
        self, session: SyncSessionRecord, rows: list[dict]
    ) -> list[dict]:
        """A verified fetch's ``__rows__``, each row describing its files
        for the requester like a streamed record (review M2). A row whose
        file is still on its way here is held back — the requester's page
        compare asks for it again. Bounded like a stream: one wrapper per
        resource, so a non-lazy requester keeps the record budget."""
        wrappers: dict[str, ResourceExporter] = {}
        out: list[dict] = []
        for wire in rows:
            resource = str(wire.get("r") or "")
            record = wire.get("row")
            if resource not in wrappers:
                wrappers[resource] = await self._with_media_refs(
                    _Listings([], resource=resource), resource, session
                )
            wrapper = wrappers[resource]
            if not isinstance(wrapper, _WithMediaRefs) or not isinstance(record, dict):
                out.append(wire)
                continue
            wrapper.deferred = False
            described = await wrapper.describe(session.space_id, [record])
            if wrapper.deferred or not described:
                continue
            out.append({**wire, "row": described[0]})
        return out

    async def _reads_from_cache(self, session: SyncSessionRecord) -> bool:
        """Whether the requester takes the stream's files from a GFS
        media cache: a link-joined reader, or (v_97) any v_97 household of
        a GFS space — its records then carry the descriptor."""
        assert self._media_gfs is not None
        requester = session.requester_instance_id
        return await self._media_gfs.is_relay_reader(
            requester
        ) or await self._media_gfs.reads_space_from_cache(session.space_id, requester)

    async def _narrow_gfs_catchup(self, session: SyncSessionRecord) -> bool:
        """Whether this requester — a member reading a GFS media cache — is
        at v_92 behind a relay that takes full-size binary frames: the
        bounded catch-up push then carries its files (descriptors only for
        blobs its GFS holds). Without frames the pushes would go as small
        JSON chunks — the GFS cache stays its path."""
        return (
            self._media_gfs is not None
            and await self._session_version(session)
            >= FederationCapability.MIN_FOR_SPACE_MEDIA_WANTED
            and await self._media_gfs.is_relay_reader(session.requester_instance_id)
            and await self._media_gfs.takes_relay_frames(session.requester_instance_id)
            # v_97 — a GFS space's v_97 household takes every file from the
            # cache (no catch-up push): every record is described.
            and not await self._media_gfs.reads_space_from_cache(
                session.space_id, session.requester_instance_id
            )
        )

    async def _shaped_exporter(
        self, resource: str, session: SyncSessionRecord
    ) -> ResourceExporter | None:
        """The exporter for ``resource``, shaped for this requester.

        v_41: a requester below ``MIN_FOR_SPACE_MODERATOR_ROLE`` (or one we
        cannot ask — no federation attached) gets moderator rows as
        ``member`` (:class:`PreModeratorMembersExporter`).

        v_55: the space chat (``chat_messages``) goes only to a requester at
        ``MIN_FOR_SPACE_CHAT`` or later that holds a seat in the space (the
        seat gate — a follower's included, P10) — an older one, or one we
        cannot ask, gets no exporter at all. Every other resource goes to
        every seated household alike: a follower reads everything a member
        does (owner 2026-11-26).
        """
        exporter = self._exporters.get(resource)
        if (
            exporter is not None
            and resource in _OWN_PEOPLE_RESOURCES
            and self._roster_authority is not None
            and not await self._roster_authority(session.space_id)
        ):
            # A plain member household: only its own people's rows. Every
            # receiver refuses the rest from it, and ``members`` still
            # carries the picture resets only it may make
            # (``receiver._apply_picture_resets``).
            if resource == "member_pictures":
                if self._own_members is None:
                    return exporter
                return _OwnPeopleOnly(exporter, self._own_members)
            if resource == "bans" or self._own_members is None:
                return None
            exporter = _OwnPeopleOnly(exporter, self._own_members)
        version = await self._session_version(session)
        if exporter is not None and not _item_state(version):
            exporter = _without_item_state(exporter)
        elif (
            isinstance(exporter, PollsExporter)
            and version < FederationCapability.MIN_FOR_ITEM_MERGE_STAMPS
        ):
            # v_92 / v_93 merge the host's vote LIST; v_94 its vote stamps.
            exporter = exporter.unstamped_votes()
        if exporter is not None and resource == "calendar":
            if isinstance(exporter, CalendarExporter) and not _series_rows(version):
                return exporter.expanded()
            return exporter
        if exporter is not None and resource in (
            "chat_messages",
            "chat_messages_deleted",
        ):
            allowed = (
                self._member_gate is not None
                and self._federation is not None
                and version >= FederationCapability.MIN_FOR_SPACE_CHAT
                and await self._member_gate(
                    session.space_id, session.requester_instance_id
                )
            )
            return exporter if allowed else None
        if exporter is None or resource != "members":
            return exporter
        # The session's version (a paired row's, else the mesh claim), like
        # every other gate here: a mesh-only member at v_41 gets moderators.
        if version >= FederationCapability.MIN_FOR_SPACE_MODERATOR_ROLE:
            return exporter
        return PreModeratorMembersExporter(exporter)

    async def _record_limit(self, session: SyncSessionRecord) -> int | None:
        """The largest record a stream to this requester carries, or
        ``None``: a household behind a GFS gets each chunk as one relay
        frame (:data:`RELAY_SYNC_RECORD_MAX_BYTES`); every other path
        takes what it always took."""
        if self._federation is None or getattr(session, "transport_mode", "") != (
            "https"
        ):
            return None
        if await self._federation.is_space_session_peer(session.requester_instance_id):
            return RELAY_SYNC_RECORD_MAX_BYTES
        return None

    async def _session_version(self, session: SyncSessionRecord) -> int:
        """The requester's protocol version (a space member household, which
        may be mesh-only), read once per session and kept on it: every
        version gate of the session — the exporters, the shape, the chunk
        numbering — follows the same reading. ``0`` when we cannot ask."""
        cached = getattr(session, "peer_version", None)
        if cached is None:
            cached = await self._peer_version(session.requester_instance_id)
            session.peer_version = cached
        return int(cached)

    def attach_federation(self, federation_service) -> None:
        """Wire the federation service so HTTPS-mode sessions can
        stream chunks via ``SPACE_SYNC_CHUNK`` events."""
        self._federation = federation_service

    async def stream_initial(self, session: SyncSessionRecord) -> None:
        """Send every resource for ``session.space_id`` over the channel
        in :data:`RESOURCE_ORDER`, then a ``__complete__`` sentinel.

        Safe to call from ``asyncio.create_task`` — exceptions are
        logged, not re-raised. Callers rely on the session record's
        task slot to cancel this if the channel dies.
        """
        sync_id = session.sync_id
        space_id = session.space_id
        consecutive_failures = 0
        # Any failed chunk — even one the stream recovered from — means the
        # requester may lack a row, so the stream may not advance its
        # watermark (it still completes; the next session re-streams).
        any_failure = False
        # Per-stream patience, one count per waitable reason — see
        # :meth:`_send_chunk`.
        waits: dict[str, int] = {}
        session.stream_clean = False
        # Chunks put on the wire — the sentinel carries the count, so the
        # requester can tell one that never arrived (StreamHealth).
        chunk_count = 0
        try:
            plan = await self._plan(session)
            # v_56: number the chunks (inside the encrypted payload) so the
            # requester counts distinct ones; an older one counts as before.
            indexed = _series_rows(await self._session_version(session))
            record_limit = await self._record_limit(session)
            for exporter in plan:
                async for envelope in self._builder.build_chunks(
                    exporter=exporter,
                    space_id=space_id,
                    sync_id=sync_id,
                    sig_suite=self._sig_suite,
                    since=session.since_seq,
                    next_index=_allocator(session) if indexed else None,
                    max_record_bytes=record_limit,
                ):
                    if _stopped(session):
                        return
                    sent = await self._send_chunk(session, envelope, waits)
                    chunk_count += 1
                    if sent:
                        # Progress: the stale reaper measures idleness, so
                        # a long stream survives while chunks flow.
                        session.touch()
                        consecutive_failures = 0
                        continue
                    any_failure = True
                    consecutive_failures += 1
                    if consecutive_failures >= MAX_CONSECUTIVE_CHUNK_FAILURES:
                        log.warning(
                            "sync %s: abandoning stream for space %s to %s "
                            "after %d consecutive chunk failures — the "
                            "requester must re-BEGIN to get this metadata",
                            sync_id,
                            space_id,
                            session.requester_instance_id,
                            consecutive_failures,
                        )
                        # Drop the session, or it holds one of the
                        # requester's three active-session slots until the
                        # 30-minute stale TTL — starving the re-BEGIN that
                        # is the documented recovery. Recovery is usually
                        # seconds away: a ROUTE_FOUND that missed the
                        # discovery window warms the cache right after this.
                        self._close_session(sync_id)
                        return
                if getattr(exporter, "deferred", False):
                    # v_97 — a record held back (a file still on its way
                    # here): the watermark stays, the next stream sends it.
                    any_failure = True
            # v_95: the bucket listings the BEGIN asked for, right before
            # the sentinel (the requester classifies on it, after this
            # stream's rows are applied).
            async for envelope in self._listing_chunks(session, indexed, record_limit):
                if _stopped(session):
                    return
                chunk_count += 1
                if await self._send_chunk(session, envelope, waits):
                    session.touch()
                else:
                    any_failure = True
            sentinel = await self._builder.build_sentinel(
                space_id=space_id,
                sync_id=sync_id,
                sig_suite=self._sig_suite,
                # Numbered (v_56): every index the session handed out —
                # a REQUEST_MORE slice that ran alongside included, whose
                # chunks the requester counts too.
                chunk_count=(
                    int(getattr(session, "next_chunk_index", 0))
                    if indexed
                    else chunk_count
                ),
                snapshot_seq=session.snapshot_seq,
                owner_statement=await self._sentinel_statement(space_id),
                inviter_proof=await self._sentinel_proof(space_id),
            )
            if _stopped(session):
                return
            # Marked before the sentinel ships: the requester's
            # ``SPACE_SYNC_COMPLETE`` may land before ``_send`` returns.
            # A REQUEST_MORE slice that held a record back keeps it unclean
            # too (review M3).
            session.stream_clean = not any_failure and not getattr(
                session, "held_back", False
            )
            sent_sentinel = await self._send(session, sentinel)
            # v_95: after the sentinel shipped (a network send of its own
            # never delays the stream's end — security check 2, L7).
            await self._offer_page(session)
            if not sent_sentinel.ok:
                session.stream_clean = False
            # An ``incremental`` session is the periodic re-sync of a
            # household that is already caught up (the scheduler's 30-min
            # tick): it ships no media — the live media outbox already
            # delivered every blob created since, and re-enqueueing every
            # blob of the space each tick re-shipped the whole space's bytes
            # to every peer every 30 minutes. Nor does a full stream that is
            # full only because the requester crossed a sync line (v_85 and
            # the others): it holds the files already.
            if session.sync_mode == "incremental" or session.shape_crossed:
                return
            # Catch-up media: enumerate every post + gallery item in
            # the space, collect their media URLs, and enqueue
            # ``space_media_outbox`` rows so the requesting peer
            # receives the bytes via the same scheduler that real-time
            # uploads use. The receiver lands them on its media path
            # under the SAME filename the metadata referenced, so the
            # rendered ``<img src>`` resolves the moment the chunks
            # finish landing. The rows are bounded — same blob to
            # same peer dedups at the ON CONFLICT primary key.
            await self._enqueue_catchup_media(
                space_id,
                session.requester_instance_id,
                # The narrow v_92 descriptor matches blobs by address, the
                # outbox's "reads from its GFS" skip by file name: a file
                # held under another item or epoch would lose both. Its
                # catch-up rows go as ``push`` rows, never skipped.
                push=await self._narrow_gfs_catchup(session),
            )
        except Exception:  # pragma: no cover
            log.exception(
                "stream_initial failed for sync_id=%s space=%s",
                sync_id,
                space_id,
            )
            # Same reasoning as the abandon path above — a session whose
            # stream died is garbage, and holding it blocks the retry.
            self._close_session(sync_id)

    async def _listing_chunks(
        self,
        session: SyncSessionRecord,
        indexed: bool,
        record_limit: int | None,
    ) -> AsyncIterator[dict[str, Any]]:
        """``__listing__`` chunks for the ``buckets`` the BEGIN named (v_95,
        sync pages): to any seated household, a follower's included (P10);
        the page service gates on its version. Nothing when none were asked.

        Phase 3 (``rows: true`` — a verified fetch, which any member
        household may be asked): the listings of the buckets this household
        can prove (held unchanged since the page; never ``current``), then
        those buckets' rows the requester's ``have`` hint does not name, as
        ``__rows__`` chunks — bounded (rows, bytes, the record cap of the
        requester's path)."""
        buckets = list(getattr(session, "buckets", None) or [])
        if _stopped(session):
            return
        if (
            not buckets
            or self._sync_pages is None
            or self._member_gate is None
            or not await self._member_gate(
                session.space_id, session.requester_instance_id
            )
        ):
            return
        rows: list[dict] = []
        try:
            if getattr(session, "want_rows", False):
                records, rows = await self._sync_pages.fetch_records(
                    space_id=session.space_id,
                    page_ref=getattr(session, "page_ref", None),
                    buckets=buckets,
                    requester_version=await self._session_version(session),
                    have=getattr(session, "have", None),
                    max_record_bytes=record_limit,
                )
            else:
                records = await self._sync_pages.listing_records(
                    space_id=session.space_id,
                    page_ref=getattr(session, "page_ref", None),
                    buckets=buckets,
                    requester_version=await self._session_version(session),
                )
        except Exception:
            log.exception(
                "sync %s: listings of space %s failed",
                session.sync_id,
                session.space_id,
            )
            return
        if rows:
            rows = await self._described_rows(session, rows)
        log.info(
            "sync %s: %d bucket listing(s) of space %s to %s",
            session.sync_id,
            len(records),
            session.space_id,
            session.requester_instance_id,
        )
        for part in (
            _Listings(records),
            _Listings(rows, resource=FETCHED_ROWS_RESOURCE),
        ):
            async for envelope in self._builder.build_chunks(
                exporter=part,
                space_id=session.space_id,
                sync_id=session.sync_id,
                sig_suite=self._sig_suite,
                next_index=_allocator(session) if indexed else None,
                max_record_bytes=record_limit,
            ):
                yield envelope

    async def _plan(self, session: SyncSessionRecord) -> list[ResourceExporter]:
        """The exporters this session streams, in :data:`RESOURCE_ORDER`,
        and — with watermarks wired — its snapshot, shape and ``since``.

        The snapshot is read before any exporter reads a row: a row changed
        while the stream runs is stamped above it, so it streams next time
        whether or not this stream's keyset paging caught it.
        """
        exporters: list[ResourceExporter] = []
        for resource in RESOURCE_ORDER:
            exporter = await self._exporter_for(resource, session)
            if exporter is None:
                log.debug("no exporter for resource %s — skipping", resource)
                continue
            if isinstance(exporter, ConditionalExporter) and not (
                await exporter.is_active(session.space_id)
            ):
                log.debug("resource %s is off in this space — skipping", resource)
                continue
            exporters.append(exporter)
        session.snapshot_seq = None
        session.since_seq = None
        session.shape = ""
        session.shape_crossed = False
        if self._watermarks is None:
            return exporters
        session.snapshot_seq = await self._watermarks.snapshot()
        session.shape = session_shape(
            peer_version=await self._session_version(session),
            retention=(
                await self._windows.retention_key(session.space_id)
                if self._windows is not None
                else ""
            ),
            resources=(e.resource for e in exporters),
        )
        session.since_seq = await self._watermarks.since_for(
            space_id=session.space_id,
            instance_id=session.requester_instance_id,
            shape=session.shape,
            sync_mode=session.sync_mode,
            # The requester's echo (migration 0087): ``None`` streams in
            # full, a lower one re-streams what a rolled-back requester lost.
            have_seq=getattr(session, "have_seq", None),
            # #2(f): the daily full pass is the host's (the roster
            # authority) — a plain member household stays incremental.
            anti_entropy=(
                self._roster_authority is None
                or await self._roster_authority(session.space_id)
            ),
        )
        session.shape_crossed = session.since_seq is None and (
            await self._watermarks.shape_crossed(
                space_id=session.space_id,
                instance_id=session.requester_instance_id,
                shape=session.shape,
                have_seq=getattr(session, "have_seq", None),
            )
        )
        session.kept_full_digests = {}
        exporters = [
            _UnlessUnchanged(
                e,
                session,
                self._roster_sent.get(
                    (session.space_id, session.requester_instance_id, e.resource)
                ),
            )
            if e.resource in _KEPT_FULL_RESOURCES
            else e
            for e in exporters
        ]
        log.info(
            "sync %s: %s stream of space %s to %s (snapshot %d%s)",
            session.sync_id,
            "full" if session.since_seq is None else "incremental",
            session.space_id,
            session.requester_instance_id,
            session.snapshot_seq,
            "" if session.since_seq is None else f", since {session.since_seq}",
        )
        return exporters

    async def is_quiet(self, session: SyncSessionRecord) -> bool:
        """Whether ``session`` has nothing to stream but its sentinel (#2(d)):
        an incremental session in which no resource yields a record — the
        covered ones changed nothing and the kept-full ones are unchanged
        since the stream the requester confirmed (#2(c)). Reads only up to
        the first record. Never for a full session, nor without
        watermarks. Fail-soft: an error means "not quiet" (the session
        streams as before)."""
        if self._watermarks is None:
            return False
        try:
            plan = await self._plan(session)
            since = session.since_seq
            if since is None:
                return False
            for exporter in plan:
                if isinstance(exporter, _WithMediaRefs):
                    # Whether a record changed, not its descriptor (M3).
                    exporter = exporter.inner
                batches = record_batches(exporter, session.space_id, since=since)
                try:
                    async for _batch in batches:
                        return False
                finally:
                    await batches.aclose()
        except Exception:
            log.exception("sync %s: quiet check failed", session.sync_id)
            return False
        return True

    async def _peer_version(self, instance_id: str) -> int:
        """The requester's protocol version, part of the session shape — a
        household that upgrades gets one full stream (it may now take
        resources it dropped as unknown)."""
        if self._federation is None:
            return 0
        return int(await self._federation.space_member_version(instance_id))

    async def confirm_complete(self, session: SyncSessionRecord) -> None:
        """The requester confirmed our stream (``SPACE_SYNC_COMPLETE`` from
        the household it went to): advance its watermark to the session's
        snapshot — only for a stream that shipped every chunk. Fail-soft: a
        watermark not recorded only means the next session streams more."""
        snapshot = getattr(session, "snapshot_seq", None)
        if (
            self._watermarks is None
            or not getattr(session, "stream_clean", False)
            or getattr(session, "held_back", False)
            or snapshot is None
        ):
            return
        # What the requester now holds of the kept-full resources (#2(c)).
        for resource, digest in (
            getattr(session, "kept_full_digests", None) or {}
        ).items():
            self._roster_sent[
                (session.space_id, session.requester_instance_id, resource)
            ] = (digest, int(snapshot))
        try:
            await self._watermarks.confirm(
                space_id=session.space_id,
                instance_id=session.requester_instance_id,
                seq=int(snapshot),
                shape=session.shape,
                full=session.since_seq is None,
            )
        except Exception:  # pragma: no cover — bookkeeping must not break sync
            log.exception(
                "sync %s: recording the watermark of %s for space %s failed",
                session.sync_id,
                session.requester_instance_id,
                session.space_id,
            )

    async def _send_chunk(
        self,
        session,
        envelope: dict[str, Any],
        waits: dict[str, int],
    ) -> bool:
        """Ship one chunk, waiting out delivery windows that are not failures.

        ``waits`` counts how many windows of each kind this STREAM has
        already sat out — the caller owns it for the whole stream, so the
        patience budget is per-stream rather than per-chunk, and each
        reason keeps its own count (see :func:`_wait_budget`).

        Two ``ok=False`` results mean "we never got a fair attempt":

        * :data:`DELIVERY_ERROR_ROUTE_COOLDOWN` — ``RouteDiscoveryService``
          arms a 30 s negative cooldown after a flood that found nothing,
          and while it is live ``discover_route`` returns ``None``
          *immediately, without probing*. The chunk loop has no delay
          between chunks, so a single missed discovery window used to fail
          :data:`MAX_CONSECUTIVE_CHUNK_FAILURES` chunks within
          milliseconds and abandon the entire stream — converting a
          two-second race into a permanent loss, exactly when the cache
          was about to warm from a ROUTE_FOUND that missed the window.
        * :data:`DELIVERY_ERROR_RELAY_THROTTLED` — the connection server
          is over its per-minute window. A household seated from an
          invite link has NO other transport, and a first catch-up is
          hundreds of chunks, so meeting that window is ordinary
          operation; three of them in a row used to abandon the backfill
          and leave the household in a space it could not see.

        Both are waited out and the SAME chunk is retried, bounded so a
        genuinely unreachable household (or a relay that never lets us
        through) still terminates the stream. Every other failure counts
        a strike, unchanged.
        """
        while True:
            result = await self._send(session, envelope)
            if result.ok:
                return True
            reason = result.error or ""
            budget = _wait_budget(reason)
            if budget is None:
                # We probed (or the ship itself broke), so it counts.
                return False
            max_waits, max_wait_s = budget
            done = waits.get(reason, 0)
            if done >= max_waits:
                log.warning(
                    "sync %s: delivery to %s still blocked (%s) after %d "
                    "waits — counting it as a chunk failure",
                    session.sync_id,
                    session.requester_instance_id,
                    reason,
                    done,
                )
                return False
            waits[reason] = done + 1
            delay = min(max(result.retry_after_s or 0.0, 0.0), max_wait_s)
            log.info(
                "sync %s: delivery to %s is inside a %s window — waiting "
                "%.1fs and retrying the same chunk (wait %d/%d)",
                session.sync_id,
                session.requester_instance_id,
                reason,
                delay,
                done + 1,
                max_waits,
            )
            await asyncio.sleep(delay)

    def _close_session(self, sync_id: str) -> None:
        """Best-effort teardown of a session whose stream is over."""
        fed = self._federation
        if fed is None:
            return
        try:
            fed.close_sync_session(sync_id)
        except Exception:  # pragma: no cover — teardown must never raise
            log.exception("sync %s: closing the abandoned session failed", sync_id)

    async def _enqueue_catchup_media(
        self,
        space_id: str,
        target_instance_id: str,
        *,
        push: bool = False,
    ) -> None:
        """Enqueue the files of the space's RECENT items for the requester —
        bounded on every path (paired, mesh, GFS-reached member alike).

        Candidates are the live items (posts and their attachments / link
        cards, comments, space-album items, bazaar listings, calendar
        covers — :meth:`~socialhome.repositories.media_reference_repo
        .SqliteMediaReferenceRepo.recent_item_files`) created in the last
        :data:`CATCHUP_MEDIA_MAX_AGE_S`, newest first across every kind, cut
        at :data:`CATCHUP_MEDIA_MAX_FILES` files per stream after the file
        gate. An older file arrives when a member opens it (v_92
        ``SPACE_MEDIA_WANTED``, ``services/space_media_wanted.py``). Whether
        a push goes at all is decided at send time: the outbox drops one
        while the reader's GFS cache holds the file
        (``space_media_sync_service._dispatch``).

        Repo reads catch :class:`sqlite3.Error` only — a renamed / missing
        repo method raises ``AttributeError`` (a logic bug), which
        propagates to ``stream_initial``'s outer handler as one visible
        failure (#443). Same dedup as the realtime enqueue: the
        ``(blob_id, target_instance_id)`` primary key drops duplicates.
        """
        if self._media_sync is None or target_instance_id == "":
            return
        if self._item_files is not None:
            gate = (
                # A full stream is the host's job (it ships every file): a
                # helper ships only its own people's here, so k helpers
                # never re-send one file.
                await self._file_gates.for_space(space_id)
                if self._file_gates is not None
                else None
            )
            cutoff = (
                datetime.now(UTC) - timedelta(seconds=CATCHUP_MEDIA_MAX_AGE_S)
            ).strftime("%Y-%m-%d %H:%M:%S")
            budget = CATCHUP_MEDIA_MAX_FILES
            try:
                items = await self._item_files.recent_item_files(
                    space_id, cutoff=cutoff, limit=budget
                )
            except sqlite3.Error:
                log.exception(
                    "sync-catchup-media: list recent items failed for space=%s",
                    space_id,
                )
                items = []
            for _created_at, item_id, owner, names in items:
                if budget <= 0:
                    break
                urls = names if gate is None else gate.ship(owner, names)
                # Only what is here: the host may hold a member's row whose
                # file never arrived (it asks the author on view, v_92). A
                # file we lack is neither queued — every attempt would fail
                # — nor charged to the stream's budget.
                urls = (await self._media_sync.held_files(urls))[:budget]
                budget -= len(urls)
                await self._enqueue_media(
                    space_id, target_instance_id, item_id, urls, push=push
                )
        # Page files — the host's catch-up only (v_82).
        await self._enqueue_page_media(space_id, target_instance_id, push=push)

    async def _enqueue_page_media(
        self, space_id: str, target_instance_id: str, *, push: bool = False
    ) -> None:
        """v_82 — every live page's files, from the space's host only."""
        if self._page_repo is None or not await self._takes_page_media(
            space_id, target_instance_id
        ):
            return
        try:
            pages = await self._page_repo.list(space_id=space_id)
        except sqlite3.Error:
            log.exception(
                "sync-catchup-media: list pages failed for space=%s", space_id
            )
            return
        history_budget = STREAM_HISTORY_FILES
        for page in pages:
            # The version and its open sides (each bounded by the page cap),
            # and its newest history files — at most PAGE_HISTORY_FILES per
            # page and STREAM_HISTORY_FILES per stream. An older one comes
            # back with the version that shows it again.
            urls = page_media_urls(page.cover_image_url, page.content)
            try:
                for side in await self._page_repo.list_conflict_sides(
                    page.id, space_id=space_id
                ):
                    urls.extend(page_media_urls(side.cover_image_url, side.content))
                if history_budget > 0:
                    versions = await self._page_repo.list_versions(
                        page.id, space_id=space_id
                    )
                    history = recent_history_files(
                        ((v.cover_image_url, v.content) for v in reversed(versions)),
                        shown=urls,
                        limit=min(PAGE_HISTORY_FILES, history_budget),
                    )
                    history_budget -= len(history)
                    urls.extend(history)
            except sqlite3.Error:
                log.exception("sync-catchup-media: history of page %s failed", page.id)
            own = await space_own_files(
                self._page_media_refs, space_id, list(dict.fromkeys(urls))
            )
            # Only what is here, like the items' files above: a member's
            # page file whose push never reached us cannot ship, and every
            # attempt would fail on the missing source.
            if self._media_sync is not None:
                own = await self._media_sync.held_files(own)
            await self._enqueue_media(
                space_id, target_instance_id, page.id, own, push=push
            )

    async def _enqueue_media(
        self,
        space_id: str,
        target_instance_id: str,
        correlation_id: str,
        urls: list[str],
        *,
        push: bool = False,
    ) -> None:
        """Enqueue one row's media for the requester. One outbox insert
        hitting a transient SQLite error (lock, disk full) must not kill
        the whole walk — the next sync re-enqueues. ``push``: never
        dropped for "reads from its GFS" (:meth:`_enqueue_catchup_media`)."""
        if not urls or self._media_sync is None:
            return
        try:
            await self._media_sync.enqueue_for_blob(
                space_id=space_id,
                correlation_id=correlation_id,
                target_instance_ids=[target_instance_id],
                media_urls=urls,
                push=push,
            )
        except sqlite3.Error:
            log.exception(
                "sync-catchup-media: enqueue failed for %s in space=%s",
                correlation_id,
                space_id,
            )

    async def stream_request_more(
        self,
        session: SyncSessionRecord,
        cleaned: dict[str, Any],
    ) -> None:
        """Stream the specific resource slice the peer asked for.

        ``cleaned`` is the output of ``sync_manager.clamp_request_more``:
        already validated to be one of :data:`ALLOWED_RESOURCES` within
        sane bounds.
        """
        resource = str(cleaned.get("resource") or "")
        exporter = await self._exporter_for(resource, session)
        if exporter is None:
            log.debug(
                "REQUEST_MORE for %s has no exporter — skipping",
                resource,
            )
            return
        indexed = _series_rows(await self._session_version(session))
        try:
            async for envelope in self._builder.build_chunks(
                exporter=exporter,
                space_id=session.space_id,
                sync_id=session.sync_id,
                sig_suite=self._sig_suite,
                # v_56: from the session's one counter, so a slice never
                # reuses an index of the stream it runs next to.
                next_index=_allocator(session) if indexed else None,
                max_record_bytes=await self._record_limit(session),
            ):
                _note_held_back(session, exporter)
                if _stopped(session):
                    return
                result = await self._send(session, envelope)
                if result.error == SYNC_ERROR_RTC_CHANNEL:
                    # The channel is gone; the rest of the slice would only
                    # fail the same way.
                    return
        except Exception:  # pragma: no cover
            log.exception(
                "stream_request_more failed for sync_id=%s resource=%s",
                session.sync_id,
                resource,
            )
        finally:
            _note_held_back(session, exporter)

    async def _send(self, session, envelope: dict[str, Any]) -> DeliveryResult:
        """Serialise and dispatch one envelope to the requester.

        Returns the :class:`DeliveryResult` of the ship. On the RTC path a
        closed or backpressured DataChannel is a failed result with
        :data:`SYNC_ERROR_RTC_CHANNEL`, not an exception. A failed
        result means the requester will be missing this chunk; callers count
        consecutive failures and abandon the stream rather than spending a
        full BFS-plus-3-hop round per remaining chunk on a path that is not
        working (#648). The result's ``error`` matters as well as its ``ok``:
        :data:`DELIVERY_ERROR_ROUTE_COOLDOWN` is a waitable window rather
        than a broken path — see :meth:`_send_chunk`.

        Picks the transport based on ``session.transport_mode``:

        * ``"rtc"`` — write the chunk to the open DataChannel.
        * ``"https"`` — wrap the serialised chunk in a signed
          ``SPACE_SYNC_CHUNK`` federation event and let the inbox
          path carry it. This is what Part C (Pascal's
          "fallback to https and federation/inbox for sync") wires up:
          when the WebRTC handshake never finished — carrier-grade
          NAT, missing STUN reachability — the requester re-issued
          the BEGIN with ``prefer_direct=False`` and the provider
          marked the session ``"https"`` accordingly. ``_send``
          honours that without the rest of the streaming logic
          having to know which path it took.
        """
        mode = getattr(session, "transport_mode", "rtc")
        if mode == "rtc":
            rtc_session = getattr(session, "rtc", None)
            if rtc_session is None:
                raise RuntimeError(
                    f"SyncSessionRecord {session.sync_id} has no rtc handle",
                )
            try:
                await rtc_session.send_chunk(serialise_chunk(envelope))
            except ConnectionError as exc:
                # The DataChannel closed under us (the requester went
                # offline mid-stream) or is backpressured. A failed
                # delivery like any other — it counts a strike and the
                # stream is abandoned with one WARNING — never an
                # exception that tears the whole stream down at ERROR
                # with a traceback for an ordinary disconnect.
                log.info(
                    "sync %s: chunk to %s not sent over the DataChannel: %s",
                    session.sync_id,
                    session.requester_instance_id,
                    exc,
                )
                return DeliveryResult(
                    instance_id=session.requester_instance_id,
                    ok=False,
                    error=SYNC_ERROR_RTC_CHANNEL,
                )
            return DeliveryResult(
                instance_id=session.requester_instance_id,
                ok=True,
            )
        if mode == "https":
            if self._federation is None:
                raise RuntimeError(
                    "HTTPS-mode SpaceSyncService requires attach_federation",
                )
            # A member that joined over a MESH route isn't a confirmed
            # direct peer, so a bare ``send_event`` can't reach it — the
            # chunks must ride ``SPACE_ROUTED``. ``send_with_mesh_fallback``
            # picks the direct path internally for a confirmed peer and
            # discovers a routed path otherwise.
            #
            # ``.decode()`` matters: the routed path seals the inner
            # payload for the target household and that sealing
            # JSON-encodes it, so raw ``bytes`` can't be shipped over the
            # mesh at all ("Object of type bytes is not JSON
            # serializable"). The direct path tolerates bytes, which is
            # why passing them through only ever broke the relayed
            # topology — silently, since the failure surfaces as a
            # warning inside the send. JSON is UTF-8 by definition so the
            # decode is lossless, and ``parse_chunk`` takes ``bytes | str``.
            #
            # Over a mesh route the record's ciphertext rides raw inside the
            # seal (``sync-chunk-raw-v1``) when the JSON would not fit a hop
            # — only toward a requester that reads that layout (v_87).
            result = await self._federation.send_with_mesh_fallback(
                to_instance_id=session.requester_instance_id,
                event_type=FederationEventType.SPACE_SYNC_CHUNK,
                payload={
                    "sync_id": session.sync_id,
                    "chunk": serialise_chunk(envelope).decode(),
                },
                space_id=session.space_id,
                routed_raw_body=await self._session_version(session)
                >= FederationCapability.MIN_FOR_RELAY_MEDIA,
            )
            # Don't swallow a broken stream. Every chunk failing is what
            # left a mesh member with a space, a content key and media
            # bytes but no post rows, and nothing said so.
            ok = result is None or bool(getattr(result, "ok", True))
            # ``DeliveryResult`` carries ``error``; the original ``reason``
            # spelling made this diagnostic always print ``None`` — for
            # exactly the failure it exists to report.
            error = None if ok else getattr(result, "error", None)
            if not ok:
                log.warning(
                    "sync %s: chunk ship to %s failed (%s) — the requester "
                    "will be missing metadata",
                    session.sync_id,
                    session.requester_instance_id,
                    error,
                )
            return DeliveryResult(
                instance_id=session.requester_instance_id,
                ok=ok,
                error=error,
                retry_after_s=getattr(result, "retry_after_s", None),
            )
        raise ValueError(
            f"Unknown transport_mode {mode!r} on session {session.sync_id}",
        )


def _stopped(session: SyncSessionRecord) -> bool:
    """The session was closed under its stream (a new BEGIN of the same
    requester and space replaced it, or it ended): stop streaming."""
    if not getattr(session, "closed", False):
        return False
    log.info(
        "sync %s: stream of space %s to %s stopped (session closed)",
        session.sync_id,
        session.space_id,
        session.requester_instance_id,
    )
    return True


class _Listings:
    """The bucket listings a BEGIN's ``buckets`` asked for, as an exporter
    (or, Phase 3, its fetched rows: *resource* ``__rows__``)."""

    __slots__ = ("_records", "resource")

    def __init__(
        self, records: list[dict[str, Any]], resource: str = LISTING_RESOURCE
    ) -> None:
        self._records = records
        self.resource = resource

    async def list_records(self, space_id: str) -> list[dict[str, Any]]:
        return list(self._records)


def _series_rows(version: int) -> bool:
    """v_56: does a requester at ``version`` take calendar series rows and
    numbered chunks? One we cannot ask (``0``) gets the older shape — never a
    series row an older receiver would flatten."""
    return version >= FederationCapability.MIN_FOR_SYNC_SERIES_ROWS


def _item_state(version: int) -> bool:
    """v_92: does a requester at ``version`` take the item state a lost live
    event leaves behind (poll votes, schedule answers and picks, RSVPs,
    reaction stamps, bazaar bids, timetable tombstones)? One we cannot ask (``0``) gets
    the older shapes."""
    return version >= FederationCapability.MIN_FOR_SYNC_ITEM_STATE


def _without_item_state(exporter: ResourceExporter) -> ResourceExporter | None:
    """``exporter`` in the record shape before v_92 — ``None`` for a
    resource that did not exist then."""
    if isinstance(exporter, PostsExporter):
        return exporter.without_reaction_stamps()
    if isinstance(exporter, PollsExporter):
        return exporter.without_votes()
    if isinstance(exporter, SchedulesExporter):
        return exporter.slots_only()
    if isinstance(exporter, CalendarExporter):
        return exporter.without_rsvps()
    if isinstance(exporter, BazaarExporter):
        return exporter.without_bids()
    if isinstance(exporter, TimetablesDeletedExporter):
        return None
    return exporter


def _allocator(session: SyncSessionRecord) -> Callable[[], int]:
    """The session's one ``chunk_index`` counter (v_56): every chunk of the
    session — the stream's and any REQUEST_MORE slice's — takes the next
    value, never a reassigned one."""

    def _next() -> int:
        index = int(getattr(session, "next_chunk_index", 0))
        session.next_chunk_index = index + 1
        return index

    return _next
