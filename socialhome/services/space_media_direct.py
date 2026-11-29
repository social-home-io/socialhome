"""A space file for ONE reader, straight from a household that holds it.

Owner 2026-11-28 (media routing): new content that goes to many households
is uploaded once to the GFS space media cache and read from there. A file
only one or a few readers want — a catch-up's old file, a newcomer's
gallery sync, a file past the cache's lifetime, the host archive catching
up, a missed file on view after the cache let it go — is fetched DIRECTLY
from a household that holds it, never re-uploaded into the cache for one
reader. Order for such a fetch (the caller, ``SpaceMediaGfsFetcher``):
direct → the GFS cache if it still holds it → v_83 on demand (which
streams old content through, storing nothing).

**Direct.** :meth:`SpaceMediaDirect.fetch` asks the households that can
ship the file (the ``SPACE_MEDIA_WANTED`` provider's file gate: the
households acting as the space's host — owner first — then the household
that delivered the item, which holds its own people's files) one at a
time, at most :data:`MAX_DIRECT_HOLDERS`, with one ``SPACE_MEDIA_WANTED``
for the file (v_92, unchanged) by its content name (``sc-``: the one name
every path agrees on — a file without one is never asked for directly).
The answer travels in the owner's order (2026-11-28, decision B):

1. a direct WebRTC link — the one a paired household already has, or one
   opened now (:meth:`FederationService.open_direct_link`, waited for at
   most :data:`DIRECT_LINK_WAIT_S`; households met only through a GFS may
   hold one too, signalled sealed through the GFS relay, v_97);
2. the reader's own web address over HTTPS (binary v_81 bodies): a paired
   household's inbox URL, or — for a household met through a GFS — the
   address the reader announces in the request (``web_address``, decision
   C, guarded by :mod:`socialhome.federation.web_address`);
3. the GFS relay as binary frames (v_87) — in a mesh space, the mesh route
   (the provider's outbox push, ``send_media_chunk(mesh_fallback=True)``).

The receiver checks the bytes against the content name before storing
them. The file is waited for at most :data:`DIRECT_FILE_WAIT_S`; a holder
over its budget for us says so at once (``declined_files``) and the next
one is asked with no backoff; a holder that sends nothing backs off
:data:`HOLDER_BACKOFF_S`.

**A file in pieces** (> 8 MiB, v_97 ``MIN_FOR_DIRECT_PIECES``) comes one
piece at a time (:meth:`SpaceMediaDirect.fetch_piece`): one
``SPACE_MEDIA_WANTED`` with a ``piece`` — its address, the scope and the
sealed hint a GFS on-demand ask carries — and the holder answers with the
very sealed piece the GFS cache would hold and its proof
(:meth:`~.space_media_gfs_responder.SpaceMediaGfsResponder
.find_piece_for_member`: the on-demand rules), as ``SPACE_MEDIA_BLOB``
binary chunks of at most ``HTTPS_CHUNK_BYTES`` in the same order — the
link, then the web address, then the GFS relay — never a JSON chunk
(:meth:`FederationService.send_media_direct`). The reader checks the
piece as the GFS does (:func:`~socialhome.domain.gfs_space_media
.check_piece`: its hash in the manifest, the manifest → the file address
→ this piece's address), whichever path it took, then opens it under its
piece name; the joined file must hash to its content name
(``SpaceMediaGfsFetcher``). It waits for a piece by its progress, not a
total deadline (N3): :data:`PIECE_FIRST_CHUNK_WAIT_S` for the first chunk
(the holder's one describe of the file comes first),
:data:`PIECE_IDLE_S` between chunks, :data:`PIECE_MAX_S` in all. Pieces
already here are kept, so a fetch cut short resumes with only the missing
pieces, from a holder or the cache.

**Holder bounds** (owner 2026-11-28, decision A): every file and piece
shipped on request is charged to ONE direct upload budget
(:class:`~socialhome.federation.sync.space.file_gate.DirectUploadBudget`:
``[federation] direct_upload_bytes_per_s``, default 6 MiB/s, over a
10-minute window; one requester at most half of it) BEFORE any work — a
piece :data:`PIECE_CHARGE_BYTES`, found or not, so a made-up hint costs;
at most :data:`MAX_PIECE_MISSES` misses (a piece not held) per requester
per window; :data:`MAX_PIECE_SENDS` pieces found / sent at once,
:data:`MAX_PIECE_SENDS_PER_REQUESTER` per requester; at most one decline
per requester per :data:`DECLINE_GAP_S` (a reader skips a holder that
declined within it, I6). A piece's send takes at most
:data:`PIECE_SEND_MAX_S` and waits for room on the link once (I5); its
relay leg is paced to the GFS media budget, a 429 waited out (I4); a piece
stopped part way is answered with a decline.

**Reader bounds.** At most :data:`MAX_DIRECT_AT_ONCE` direct fetches at
once and one per space. A link this service opened to a household met
through a GFS is closed again once idle for :data:`LINK_IDLE_S` (a
transfer keeps it busy), and at most ``MAX_SEAT_LINKS`` such links are
kept (the least recently used goes first).

**Cost.** Per file: one link setup when none is up (a few relayed
signalling envelopes, ~2–6 KiB through the GFS mailbox), a < 1 KiB
request, and the file's bytes once, household to household — nothing
stored on the GFS. A 200 MiB file from one holder at the default rate:
25 pieces in one window, as fast as the leg carries them (over the GFS
relay ≈ 3.5 min at its 1 MiB/s pace); a newcomer's 2 GiB gallery ≈ 12 min
from one holder. Busy: a holder serves 4 pieces at once (2 per requester)
and its window's bytes bind — ≈ 17 copies of a 200 MiB file per 10
minutes; past that a requester is declined and asks the next holder or the
cache (media.md, "A busy space").
"""

from __future__ import annotations

import asyncio
import logging
import pathlib
import time
from collections import OrderedDict
from typing import TYPE_CHECKING, Protocol

import aiofiles.os

from ..domain.federation import FederationEventType
from ..domain.federation_capabilities import FederationCapability
from ..domain.file_hashes import is_space_content_media_name
from ..domain.gfs_space_media import (
    PIECE_BYTES,
    InvalidPieceProof,
    PieceProof,
    check_piece,
)
from ..domain.media_chunking import HTTPS_CHUNK_BYTES, split_into_chunks
from ..federation.host_equivalence import acting_hosts
from ..moment_public_media import MAX_BLOB_BYTES, is_blob_id
from .inbound_media_store import media_file_path, parse_chunk_meta, remove_quietly

if TYPE_CHECKING:
    from collections.abc import Coroutine

    from ..domain.federation import FederationEvent
    from ..domain.space_media_ref import SpaceMediaRef
    from ..repositories.space_remote_member_repo import AbstractSpaceRemoteMemberRepo
    from ..repositories.space_repo import AbstractSpaceRepo

log = logging.getLogger(__name__)

#: How long a link may take to come up before the request goes anyway
#: (the answer then takes the web address or the relay).
DIRECT_LINK_WAIT_S: float = 20.0
#: How long a whole file (≤ 8 MiB) may take to arrive — over a link that
#: came up, and without one (over the web address or the relay a holder
#: that is up answers within seconds; an offline one costs this once, then
#: backs off).
DIRECT_FILE_WAIT_S: float = 120.0
DIRECT_FILE_UNLINKED_WAIT_S: float = 30.0
DIRECT_POLL_S: float = 0.2
#: Holders asked per file, direct fetches at once (one per space).
MAX_DIRECT_HOLDERS: int = 3
MAX_DIRECT_AT_ONCE: int = 2
#: A holder that delivered nothing is not asked again for this long
#: (Fable A6: a dead or silent holder costs one wait, not one per file).
HOLDER_BACKOFF_S: float = 900.0
MAX_TRACKED_HOLDERS: int = 4096
#: A direct link with a household met through a GFS is closed once idle
#: this long (``FederationService.reap_seat_links``; at most
#: ``MAX_SEAT_LINKS`` kept, either side).
LINK_IDLE_S: float = 600.0
#: A piece: the first chunk may take this long (the holder may describe the
#: whole file first — one pass, ≈ 2–4 s for 200 MiB on a Raspberry Pi) …
PIECE_FIRST_CHUNK_WAIT_S: float = 90.0
#: … then at most this long between chunks — over the holder's longest
#: wait for one chunk (link room + a web-address POST and its one redirect
#: + the relay's wait, one after another: round 4 I2, round 5 M-e) …
PIECE_IDLE_S: float = 75.0
#: … and this long in all (N3: progress, not a total deadline, decides).
PIECE_MAX_S: float = 300.0
#: Pieces this household finds and sends at once as a holder — in all, and
#: per requester (a reader runs up to 2 direct fetches, in two spaces).
#: Past either, a request is declined before any work.
MAX_PIECE_SENDS: int = 4
MAX_PIECE_SENDS_PER_REQUESTER: int = 2
#: What one piece request costs the requester's direct upload budget,
#: charged before any work, found or not (Fable I2).
PIECE_CHARGE_BYTES: int = PIECE_BYTES
#: Pieces a requester may ask for that this household does not hold
#: (made-up or stale hints) per :data:`MISS_WINDOW_S`; past it, declined
#: before any work.
MAX_PIECE_MISSES: int = 16
MISS_WINDOW_S: float = 600.0
#: At most one decline to a requester per this many seconds (N5): a busy
#: holder never spends a send per refused request.
DECLINE_GAP_S: float = 5.0
#: How long one chunk may wait for room on the link's media channel before
#: it goes on to the web address / the relay — once per piece (I5): after
#: a chunk that waited (took :data:`SLOW_CHUNK_S` or more) or went off the
#: link, the piece's next chunks take the next leg at once. Under the
#: reader's :data:`PIECE_IDLE_S`.
PIECE_ROOM_WAIT_S: float = 20.0
SLOW_CHUNK_S: float = 1.0
#: How long one chunk's relay leg may wait — paced to the GFS's media
#: budget, a 429 waited out (I4). Under the reader's :data:`PIECE_IDLE_S`.
PIECE_RELAY_WAIT_S: float = 20.0
#: A piece's whole send may take this long (I5): a slow reader never holds
#: one of the :data:`MAX_PIECE_SENDS` slots for longer.
PIECE_SEND_MAX_S: float = 90.0
#: The ``SPACE_MEDIA_WANTED`` / ``SPACE_MEDIA_BLOB`` field naming a piece.
PIECE_FIELD: str = "piece"
#: The ``SPACE_MEDIA_BLOB`` field naming files declined for now.
DECLINED_FILES_FIELD: str = "declined_files"
#: Most names one decline carries (a request names at most 50).
MAX_DECLINED_NAMES: int = 50
_MAX_PROOF_CHARS: int = 8192


class _Result(Protocol):
    @property
    def ok(self) -> bool: ...


class _Federation(Protocol):
    @property
    def own_instance_id(self) -> str: ...

    async def open_direct_link(self, instance_id: str, *, timeout_s: float) -> bool: ...

    async def space_member_supports(
        self, instance_id: str, *, min_version: int
    ) -> bool: ...

    def media_chunk_bytes(self, instance_id: str, *, file_size_bytes: int) -> int: ...

    async def send_media_direct(
        self,
        *,
        to_instance_id: str,
        event_type: FederationEventType,
        payload: dict,
        raw_chunk: bytes,
        space_id: str | None = None,
        timeout_s: float,
        relay_wait_s: float | None = None,
    ) -> str | None: ...

    async def send_with_mesh_fallback(
        self,
        *,
        to_instance_id: str,
        event_type: FederationEventType,
        payload: dict,
        space_id: str | None = None,
    ) -> _Result: ...

    async def direct_request_fields(
        self, holder: str, *, dial_s: float = 0.0
    ) -> dict: ...

    async def note_web_address(self, instance_id: str, url: object) -> bool: ...

    async def note_reply_key(self, requester: str, field: object) -> bool: ...


class _Charge(Protocol):
    def __call__(self, size: int) -> bool: ...


class _PieceFinder(Protocol):
    async def find_piece_for_member(
        self,
        space_id: str,
        scope: str,
        scope_id: str,
        blob_id: str,
        hint_wire: object,
    ) -> tuple[bytes, str] | None: ...


class _PieceWait:
    """One piece asked of one holder: its chunks as they arrive."""

    __slots__ = (
        "blob",
        "chunks",
        "count",
        "declined",
        "done",
        "progress",
        "proof",
        "scope",
        "scope_id",
    )

    def __init__(self, scope: str, scope_id: str) -> None:
        self.scope = scope
        self.scope_id = scope_id
        self.proof = ""
        self.count = 0
        self.chunks: dict[int, bytes] = {}
        self.done = asyncio.Event()
        #: Set on every accepted chunk (N3: the wait follows progress).
        self.progress = asyncio.Event()
        #: The checked sealed piece; ``None`` when refused or not here.
        self.blob: bytes | None = None
        #: The holder said it will not send it now (busy, its budget for us
        #: spent, not held): no backoff, the next holder is asked (M1).
        self.declined = False


async def shares_a_seated_space(
    spaces: AbstractSpaceRepo,
    seats: AbstractSpaceRemoteMemberRepo,
    instance_id: str,
) -> bool:
    """Whether household *instance_id* holds a live seat in a space a local
    person holds a seat in — the one condition for a direct link between
    households met through a GFS (v_97). Fail closed."""
    try:
        for space in await spaces.list_all():
            if not await seats.list_for_instance(
                space.id, instance_id, include_tombstoned=False
            ):
                continue
            if await spaces.list_local_member_user_ids(space.id):
                return True
    except Exception:
        log.warning("seats shared with %s not read", instance_id, exc_info=True)
    return False


class SpaceMediaDirect:
    """Fetch one file of a space from a household that holds it — and, as
    a holder, answer such requests for pieces."""

    __slots__ = (
        "_declined_at",
        "_declined_by",
        "_dir",
        "_failed",
        "_fed",
        "_file_waits",
        "_finder",
        "_misses",
        "_running",
        "_seats",
        "_sem",
        "_sends",
        "_serving",
        "_spaces",
        "_waits",
    )

    def __init__(
        self,
        *,
        federation: _Federation,
        spaces: AbstractSpaceRepo,
        seats: AbstractSpaceRemoteMemberRepo | None,
        media_dir: pathlib.Path,
    ) -> None:
        self._fed = federation
        self._spaces = spaces
        self._seats = seats
        self._dir = pathlib.Path(media_dir)
        self._sem = asyncio.Semaphore(MAX_DIRECT_AT_ONCE)
        #: Spaces with a direct fetch running (one each).
        self._running: dict[str, asyncio.Lock] = {}
        #: holder → monotonic time until which it is not asked (A6).
        self._failed: dict[str, float] = {}
        #: (holder, file name) → set when the holder declined it for now.
        self._file_waits: dict[tuple[str, str], asyncio.Event] = {}
        #: (holder, piece address) → the piece being received from it.
        self._waits: dict[tuple[str, str], _PieceWait] = {}
        #: Holder side: finds a piece by the on-demand rules (the responder).
        self._finder: _PieceFinder | None = None
        #: Holder side: pieces being found / sent now, and declines.
        self._sends: set[asyncio.Task] = set()
        #: Holder side: requester → pieces being found or sent for it.
        self._serving: dict[str, int] = {}
        #: Holder side: requester → [window start, pieces not held].
        self._misses: OrderedDict[str, list[float]] = OrderedDict()
        #: Holder side: requester → monotonic time of its last decline.
        self._declined_at: OrderedDict[str, float] = OrderedDict()
        #: Reader side: holder → monotonic time it last declined anything
        #: of ours (I6: it sends one decline per DECLINE_GAP_S at most).
        self._declined_by: OrderedDict[str, float] = OrderedDict()

    def attach_finder(self, finder: _PieceFinder) -> None:
        """The holder side's piece finder (``SpaceMediaGfsResponder``)."""
        self._finder = finder

    async def fetch(self, ref: SpaceMediaRef) -> bool:
        """Whether *ref*'s file is here now, fetched directly from a
        holder. Never raises."""
        path = media_file_path(self._dir, ref.local_name)
        if path is None or not is_space_content_media_name(ref.local_name):
            return False  # asked by its content name only
        try:
            holders = await self._holders(ref)
        except Exception:
            log.warning(
                "space media %s: holders not read", ref.local_name, exc_info=True
            )
            return False
        # One per space (a lock per space this household reads directly).
        lock = self._running.setdefault(ref.space_id, asyncio.Lock())
        try:
            async with self._sem, lock:
                for holder in holders[:MAX_DIRECT_HOLDERS]:
                    if await self._from(holder, ref, path):
                        return True
                return False
        except Exception:
            log.warning(
                "space media %s: direct fetch failed", ref.local_name, exc_info=True
            )
            return False

    async def _holders(self, ref: SpaceMediaRef) -> list[str]:
        """Who may ship it: the acting hosts (owner first), then the
        household that delivered the item — only while it holds a live seat
        in this space (Fable review I4: one that left never learns who
        opened the file)."""
        own = self._fed.own_instance_id
        space = await self._spaces.get(ref.space_id)
        found: list[str] = []
        if space is not None:
            found.extend(
                await acting_hosts(
                    self._spaces, self._seats, space, own_instance_id=own
                )
            )
        if (
            ref.origin
            and self._seats is not None
            and await self._seats.list_for_instance(
                ref.space_id, ref.origin, include_tombstoned=False
            )
        ):
            found.append(ref.origin)
        out: list[str] = []
        for iid in found:
            if iid and iid != own and iid not in out:
                out.append(iid)
        return out

    def _may_ask(self, holder: str) -> bool:
        """Not a holder that just failed. Its budget for us is the holder's
        own (its uplink, ``direct_upload_bytes_per_s``): a holder over it
        declines at once, so nothing is mirrored here."""
        return self._failed.get(holder, 0.0) <= time.monotonic()

    def _fail(self, holder: str) -> None:
        self._failed[holder] = time.monotonic() + HOLDER_BACKOFF_S
        while len(self._failed) > MAX_TRACKED_HOLDERS:
            self._failed.pop(next(iter(self._failed)))

    def _skipped(self, holder: str, ref: SpaceMediaRef) -> bool:
        """Whether *holder* is not asked now — logged, so a fetch that
        asked nobody can be told from one nobody answered."""
        if self._declined_since(holder, time.monotonic() - DECLINE_GAP_S):
            # I6: it declined something of ours just now and would not
            # answer another request within its decline gap — busy, not
            # dead: the next holder, no backoff.
            log.info(
                "space media %s: %s skipped (it declined a request just now)",
                ref.local_name,
                holder,
            )
            return True
        if self._may_ask(holder):
            return False
        log.info(
            "space media %s: %s skipped (backed off after delivering nothing)",
            ref.local_name,
            holder,
        )
        return True

    def _note_declined(self, holder: str) -> None:
        self._declined_by[holder] = time.monotonic()
        self._declined_by.move_to_end(holder)
        while len(self._declined_by) > MAX_TRACKED_HOLDERS:
            self._declined_by.popitem(last=False)

    def _declined_since(self, holder: str, since: float) -> bool:
        return self._declined_by.get(holder, float("-inf")) >= since

    def _fail_unless_declined(self, holder: str, asked_at: float) -> None:
        """Back *holder* off for silence — unless it declined something of
        ours since just before we asked (I6: its decline gap swallowed the
        answer to this request; it is busy, not dead)."""
        if not self._declined_since(holder, asked_at - DECLINE_GAP_S):
            self._fail(holder)

    async def _prepare(self, holder: str, ref: SpaceMediaRef) -> tuple[bool, dict]:
        """Before a request: whether a direct link came up within
        :data:`DIRECT_LINK_WAIT_S` (without one the answer takes the web
        address or the relay — never a reason to skip the holder, decision
        B), and the fields the request carries: our own web address for a
        household met through a GFS (decision C)."""
        linked = await self._fed.open_direct_link(holder, timeout_s=DIRECT_LINK_WAIT_S)
        if not linked:
            log.info(
                "space media %s: no direct link to %s — its answer takes the "
                "web address or the relay",
                ref.local_name,
                holder,
            )
        # Decision C / v_98 (one path, two key sources): our web address
        # for a seat; for a holder we hold no row for, a reply key too.
        return linked, await self._fed.direct_request_fields(holder)

    async def _from(self, holder: str, ref: SpaceMediaRef, path: pathlib.Path) -> bool:
        if self._skipped(holder, ref):
            return False
        linked, extra = await self._prepare(holder, ref)
        wait_s = DIRECT_FILE_WAIT_S if linked else DIRECT_FILE_UNLINKED_WAIT_S
        key = (holder, ref.local_name)
        declined = self._file_waits[key] = asyncio.Event()
        asked_at = time.monotonic()
        try:
            result = await self._fed.send_with_mesh_fallback(
                to_instance_id=holder,
                event_type=FederationEventType.SPACE_MEDIA_WANTED,
                payload={
                    "space_id": ref.space_id,
                    "files": [{"item": ref.item_id, "name": ref.local_name}],
                    **extra,
                },
                space_id=ref.space_id,
            )
            if not result.ok:
                self._fail(holder)
                return False
            deadline = time.monotonic() + wait_s
            while time.monotonic() < deadline:
                if await aiofiles.os.path.isfile(path):
                    if not await self._fits(ref, path):
                        return False
                    log.info(
                        "space media %s (%s of %s): fetched directly from %s",
                        ref.local_name,
                        ref.filename,
                        ref.item_id,
                        holder,
                    )
                    return True
                if declined.is_set():
                    log.info(
                        "space media %s: %s declined it for now — next holder",
                        ref.local_name,
                        holder,
                    )
                    return False
                try:
                    await asyncio.wait_for(declined.wait(), DIRECT_POLL_S)
                except TimeoutError:
                    pass
        finally:
            if self._file_waits.get(key) is declined:
                del self._file_waits[key]
        log.info(
            "space media %s: %s did not deliver it in %.0f s",
            ref.local_name,
            holder,
            wait_s,
        )
        self._fail_unless_declined(holder, asked_at)
        return False

    # ── A file in pieces: the reader (v_97) ──────────────────────────────

    async def fetch_piece(
        self, ref: SpaceMediaRef, *, address: str, scope_id: str, hint: dict
    ) -> bytes | None:
        """The sealed piece at *address* of *ref*'s file, from a holder and
        checked against the file's address — ``None`` when no holder
        delivers it (the caller goes on to the GFS cache). *hint* is the
        sealed locator naming the piece (as a GFS on-demand ask carries).
        Never raises."""
        try:
            holders = await self._holders(ref)
        except Exception:
            log.warning(
                "space media %s: holders not read", ref.local_name, exc_info=True
            )
            return None
        lock = self._running.setdefault(ref.space_id, asyncio.Lock())
        try:
            async with self._sem, lock:
                for holder in holders[:MAX_DIRECT_HOLDERS]:
                    blob = await self._piece_from(holder, ref, address, scope_id, hint)
                    if blob is not None:
                        return blob
                return None
        except Exception:
            log.warning(
                "space media %s: direct piece fetch failed",
                ref.local_name,
                exc_info=True,
            )
            return None

    async def _piece_from(
        self,
        holder: str,
        ref: SpaceMediaRef,
        address: str,
        scope_id: str,
        hint: dict,
    ) -> bytes | None:
        if self._skipped(holder, ref):
            return None
        if not await self._fed.space_member_supports(
            holder, min_version=FederationCapability.MIN_FOR_DIRECT_PIECES
        ):
            return None  # an older holder answers no piece: not a failure
        _linked, extra = await self._prepare(holder, ref)
        key = (holder, address)
        wait = _PieceWait(ref.scope, scope_id)
        self._waits[key] = wait
        asked_at = time.monotonic()
        try:
            result = await self._fed.send_with_mesh_fallback(
                to_instance_id=holder,
                event_type=FederationEventType.SPACE_MEDIA_WANTED,
                payload={
                    "space_id": ref.space_id,
                    PIECE_FIELD: {
                        "blob": address,
                        "scope": ref.scope,
                        "scope_id": scope_id,
                        "hint": hint,
                    },
                    **extra,
                },
                space_id=ref.space_id,
            )
            if result.ok and not await self._piece_arrives(wait):
                log.info(
                    "space media %s: %s stopped sending piece %s",
                    ref.local_name,
                    holder,
                    address[:12],
                )
        finally:
            self._waits.pop(key, None)
        if wait.declined:
            log.info(
                "space media %s: %s declined piece %s for now — next holder",
                ref.local_name,
                holder,
                address[:12],
            )
            return None
        if wait.blob is None:
            self._fail_unless_declined(holder, asked_at)
            return None
        log.info(
            "space media %s (%s of %s): piece %s fetched directly from %s",
            ref.local_name,
            ref.filename,
            ref.item_id,
            address[:12],
            holder,
        )
        return wait.blob

    @staticmethod
    async def _piece_arrives(wait: _PieceWait) -> bool:
        """Wait for *wait* by its progress (N3): the first chunk within
        :data:`PIECE_FIRST_CHUNK_WAIT_S`, every next one within
        :data:`PIECE_IDLE_S`, all of it within :data:`PIECE_MAX_S`.
        ``False`` when it stalled or ran out of time."""
        end = time.monotonic() + PIECE_MAX_S
        idle = PIECE_FIRST_CHUNK_WAIT_S
        while not wait.done.is_set():
            left = end - time.monotonic()
            if left <= 0:
                return False
            wait.progress.clear()
            done = asyncio.ensure_future(wait.done.wait())
            moved = asyncio.ensure_future(wait.progress.wait())
            try:
                finished, _pending = await asyncio.wait(
                    {done, moved},
                    timeout=min(idle, left),
                    return_when=asyncio.FIRST_COMPLETED,
                )
            finally:
                done.cancel()
                moved.cancel()
            if not finished:
                return False
            idle = PIECE_IDLE_S
        return True

    async def on_piece_chunk(self, event: FederationEvent) -> None:
        """A ``SPACE_MEDIA_BLOB`` answer of a direct exchange (registered
        beside the file handler, which ignores it: it names no file) — a
        chunk of a piece, a piece declined, or files declined. Taken only
        from the holder it was asked of, for what was asked; a joined piece
        must pass the GFS's own check before anyone sees it."""
        payload = event.payload if isinstance(event.payload, dict) else {}
        names = payload.get(DECLINED_FILES_FIELD)
        if isinstance(names, list):
            for name in names[:MAX_DECLINED_NAMES]:
                if isinstance(name, str):
                    flag = self._file_waits.get((event.from_instance, name))
                    if flag is not None:
                        # Round 4, I1: only a decline of a file we wait for
                        # counts — an empty or made-up list never excuses
                        # silence.
                        self._note_declined(event.from_instance)
                        flag.set()
            return
        piece = payload.get(PIECE_FIELD)
        if not isinstance(piece, dict):
            return  # an ordinary file's chunk
        address = piece.get("blob")
        wait = (
            self._waits.get((event.from_instance, address))
            if isinstance(address, str)
            else None
        )
        if wait is None or wait.done.is_set():
            log.info(
                "space media piece from %s: not asked for — dropped",
                event.from_instance,
            )
            return
        if piece.get("declined") is True:
            # Busy, over its budget, not held — or (I4) it stopped part way
            # (its relay stayed throttled, its piece deadline passed): the
            # partial piece is dropped, the next holder is asked, no backoff.
            self._note_declined(event.from_instance)
            wait.chunks.clear()
            wait.declined = True
            wait.done.set()
            return
        proof = piece.get("proof")
        meta = parse_chunk_meta(payload.get("chunk_index"), payload.get("chunk_count"))
        raw = event.media_bytes
        if (
            raw is None
            or meta is None
            or not isinstance(proof, str)
            or not 0 < len(proof) <= _MAX_PROOF_CHARS
        ):
            log.warning(
                "space media piece %s from %s: malformed chunk — refused",
                str(address)[:12],
                event.from_instance,
            )
            wait.done.set()
            return
        index, count = meta
        if not wait.count:
            wait.count, wait.proof = count, proof
        held = sum(len(c) for i, c in wait.chunks.items() if i != index)
        if (
            count != wait.count
            or proof != wait.proof
            or held + len(raw) > MAX_BLOB_BYTES
        ):
            log.warning(
                "space media piece %s from %s: chunks do not add up — refused",
                str(address)[:12],
                event.from_instance,
            )
            wait.chunks.clear()
            wait.done.set()
            return
        wait.chunks[index] = raw
        wait.progress.set()
        if len(wait.chunks) < wait.count:
            return
        blob = b"".join(wait.chunks[i] for i in range(wait.count))
        wait.chunks.clear()
        if await self._piece_checks(wait, str(address), blob):
            wait.blob = blob
        else:
            log.warning(
                "space media piece %s from %s: not that piece of the file — refused",
                str(address)[:12],
                event.from_instance,
            )
        wait.done.set()

    @staticmethod
    async def _piece_checks(wait: _PieceWait, address: str, blob: bytes) -> bool:
        try:
            proof = PieceProof.from_header(wait.proof)
        except InvalidPieceProof:
            return False
        return await asyncio.to_thread(
            check_piece, wait.scope, wait.scope_id, address, blob, proof
        )

    # ── The holder (v_97) ────────────────────────────────────────────────

    async def note_web_address(self, requester: str, url: object) -> None:
        """Keep the web address *requester* announced for itself in its
        request (decision C; the federation service keeps it for a seat
        only, guarded). Never raises."""
        if url is None:
            return
        try:
            await self._fed.note_web_address(requester, url)
        except Exception:
            log.info("web address of %s not kept", requester, exc_info=True)

    async def note_reply_key(self, requester: str, field: object) -> None:
        """v_98 — keep the reply key *requester* (a member household we
        hold no row for) sent in its request: its direct answer is sealed
        under it (the federation service keeps it, bounded). Never
        raises."""
        try:
            await self._fed.note_reply_key(requester, field)
        except Exception:
            log.info("reply key of %s not kept", requester, exc_info=True)

    def serve_piece(
        self, requester: str, space_id: str, piece: object, *, charge: _Charge
    ) -> bool:
        """Answer a ``piece`` request of *requester* — a household seated in
        *space_id* (the provider checked the seat): whether the piece is
        being found and sent (in the background). Before any work (Fable
        I2): a slot free (:data:`MAX_PIECE_SENDS`,
        :data:`MAX_PIECE_SENDS_PER_REQUESTER`), the requester's misses
        under :data:`MAX_PIECE_MISSES`, and :data:`PIECE_CHARGE_BYTES`
        charged to the direct upload budget by *charge* — found or not, so
        made-up requests are paid for. A busy or over-budget holder
        declines at once (the reader asks the next)."""
        address = piece.get("blob") if isinstance(piece, dict) else None
        if self._finder is None or not is_blob_id(address):
            log.info("space media piece from %s: malformed — dropped", requester)
            return False
        address = str(address)
        if (
            sum(self._serving.values()) >= MAX_PIECE_SENDS
            or self._serving.get(requester, 0) >= MAX_PIECE_SENDS_PER_REQUESTER
        ):
            log.info(
                "space media piece %s from %s: busy — declined", address[:12], requester
            )
            self._decline(
                requester, space_id, {PIECE_FIELD: {"blob": address, "declined": True}}
            )
            return False
        if self._missed_too_often(requester) or not charge(PIECE_CHARGE_BYTES):
            log.info(
                "space media piece %s from %s: over the budget — declined",
                address[:12],
                requester,
            )
            self._decline(
                requester, space_id, {PIECE_FIELD: {"blob": address, "declined": True}}
            )
            return False
        self._serving[requester] = self._serving.get(requester, 0) + 1
        self._spawn(self._serve(requester, space_id, address, piece))
        return True

    def decline_files(self, requester: str, space_id: str, names: list[str]) -> None:
        """Tell *requester* these asked-for files are not coming now (the
        direct upload budget for it is spent): it asks the next holder at
        once instead of waiting out the file (decision A). v_97 requesters
        only; at most one decline per :data:`DECLINE_GAP_S`."""
        names = [n for n in names if isinstance(n, str)][:MAX_DECLINED_NAMES]
        if names:
            self._decline(
                requester, space_id, {DECLINED_FILES_FIELD: names}, needs_v97=True
            )

    def _missed_too_often(self, requester: str) -> bool:
        window = self._misses.get(requester)
        if window is None or time.monotonic() - window[0] >= MISS_WINDOW_S:
            return False
        return window[1] >= MAX_PIECE_MISSES

    def _note_miss(self, requester: str) -> None:
        now = time.monotonic()
        window = self._misses.get(requester)
        if window is None or now - window[0] >= MISS_WINDOW_S:
            window = [now, 0.0]
        window[1] += 1
        self._misses[requester] = window
        self._misses.move_to_end(requester)
        while len(self._misses) > MAX_TRACKED_HOLDERS:
            self._misses.popitem(last=False)

    def _spawn(self, coro: Coroutine[object, object, None]) -> None:
        task = asyncio.create_task(coro)
        self._sends.add(task)
        task.add_done_callback(self._sends.discard)

    async def _serve(
        self, requester: str, space_id: str, address: str, piece: object
    ) -> None:
        try:
            found = await self.find_piece(space_id, piece)
            if found is None:
                log.info(
                    "space media piece %s for %s: not held here — declined",
                    address[:12],
                    requester,
                )
                self._note_miss(requester)
                self._decline(
                    requester,
                    space_id,
                    {PIECE_FIELD: {"blob": address, "declined": True}},
                )
                return
            await self._send_piece(requester, space_id, *found)
        finally:
            left = self._serving.get(requester, 1) - 1
            if left > 0:
                self._serving[requester] = left
            else:
                self._serving.pop(requester, None)

    async def find_piece(
        self, space_id: str, piece: object
    ) -> tuple[str, bytes, str] | None:
        """``(address, sealed piece, proof)`` for a ``piece`` request in
        *space_id*, by the on-demand rules — or ``None``. Never raises."""
        if self._finder is None or not isinstance(piece, dict):
            return None
        address = piece.get("blob")
        scope = piece.get("scope")
        scope_id = piece.get("scope_id")
        if not (
            is_blob_id(address)
            and isinstance(scope, str)
            and isinstance(scope_id, str)
            and scope_id
        ):
            return None
        try:
            found = await self._finder.find_piece_for_member(
                space_id, scope, scope_id, str(address), piece.get("hint")
            )
        except Exception:
            log.warning("space media piece not found", exc_info=True)
            return None
        if found is None:
            return None
        return str(address), found[0], found[1]

    def _decline(
        self,
        requester: str,
        space_id: str,
        fields: dict,
        *,
        needs_v97: bool = False,
        force: bool = False,
    ) -> None:
        """Tell *requester* something it asked for is not coming now (M1):
        a few bytes, nothing of the file — at most one per
        :data:`DECLINE_GAP_S` per requester (N5); the rest are dropped (the
        reader skips a holder that declined within the gap, I6). *force*:
        a piece stopped part way (I4/I5) — it already cost far more than a
        decline, and the reader must not wait it out."""
        now = time.monotonic()
        if (
            not force
            and now - self._declined_at.get(requester, -DECLINE_GAP_S) < DECLINE_GAP_S
        ):
            return
        self._declined_at[requester] = now
        self._declined_at.move_to_end(requester)
        while len(self._declined_at) > MAX_TRACKED_HOLDERS:
            self._declined_at.popitem(last=False)
        self._spawn(self._send_decline(requester, space_id, fields, needs_v97))

    async def _send_decline(
        self, requester: str, space_id: str, fields: dict, needs_v97: bool
    ) -> None:
        try:
            if needs_v97 and not await self._fed.space_member_supports(
                requester, min_version=FederationCapability.MIN_FOR_DIRECT_PIECES
            ):
                return
            await self._fed.send_with_mesh_fallback(
                to_instance_id=requester,
                event_type=FederationEventType.SPACE_MEDIA_BLOB,
                payload={"space_id": space_id, **fields},
                space_id=space_id,
            )
        except Exception:
            log.info("space media decline to %s not sent", requester, exc_info=True)

    async def _send_piece(
        self, requester: str, space_id: str, address: str, blob: bytes, proof: str
    ) -> None:
        """The piece as binary ``SPACE_MEDIA_BLOB`` chunks in the owner's
        order — the link (waiting up to :data:`PIECE_ROOM_WAIT_S` for room,
        once per piece: I5), the requester's web address, the GFS relay
        (paced, a 429 waited out up to :data:`PIECE_RELAY_WAIT_S`: I4) —
        never a JSON chunk (``FederationService.send_media_direct``). Each
        chunk is at most ``HTTPS_CHUNK_BYTES``, so every leg can carry it
        (N7). A chunk no leg takes, or a piece past
        :data:`PIECE_SEND_MAX_S`, stops the send and tells the reader
        (declined), which asks the next holder at once."""
        if not await self._send_chunks(requester, space_id, address, blob, proof):
            self._decline(
                requester,
                space_id,
                {PIECE_FIELD: {"blob": address, "declined": True}},
                force=True,
            )

    async def _send_chunks(
        self, requester: str, space_id: str, address: str, blob: bytes, proof: str
    ) -> bool:
        """Whether every chunk of the piece went (see :meth:`_send_piece`)."""
        try:
            common = {
                "space_id": space_id,
                PIECE_FIELD: {"blob": address, "proof": proof},
                "file_size_bytes": len(blob),
            }
            size = min(
                self._fed.media_chunk_bytes(requester, file_size_bytes=len(blob)),
                HTTPS_CHUNK_BYTES,
            )
            legs: list[str] = []
            deadline = time.monotonic() + PIECE_SEND_MAX_S
            room = PIECE_ROOM_WAIT_S
            for seq, raw in split_into_chunks(blob, size):
                started = time.monotonic()
                left = deadline - started
                if left <= 0:
                    log.info(
                        "space media piece %s: %s took longer than %.0f s — stopped",
                        address[:12],
                        requester,
                        PIECE_SEND_MAX_S,
                    )
                    return False
                leg = await self._fed.send_media_direct(
                    to_instance_id=requester,
                    event_type=FederationEventType.SPACE_MEDIA_BLOB,
                    payload={**common, **seq},
                    raw_chunk=raw,
                    space_id=space_id,
                    timeout_s=min(room, left),
                    relay_wait_s=min(PIECE_RELAY_WAIT_S, left),
                )
                if not leg:
                    log.info(
                        "space media piece %s: no path to %s took a chunk — stopped",
                        address[:12],
                        requester,
                    )
                    return False
                if leg != "rtc" or time.monotonic() - started >= SLOW_CHUNK_S:
                    room = 0.0  # I5: the link is waited for once per piece
                if leg not in legs:
                    legs.append(str(leg))
            log.info(
                "space media piece %s: sent directly to %s (%d bytes, over %s)",
                address[:12],
                requester,
                len(blob),
                " + ".join(legs),
            )
            return True
        except Exception:
            log.warning(
                "space media piece %s to %s failed",
                address[:12],
                requester,
                exc_info=True,
            )
            return False

    async def drain(self) -> None:
        """Wait for the pieces being found / sent and the declines (tests)."""
        while self._sends:
            await asyncio.gather(*list(self._sends), return_exceptions=True)

    async def _fits(self, ref: SpaceMediaRef, path: pathlib.Path) -> bool:
        """Fable A11: the file is no larger than its sealed blob (the size
        the sync policy and the storage judged); else it goes again."""
        try:
            size = (await aiofiles.os.stat(path)).st_size
        except OSError:
            return False
        if size <= max(ref.size, 0):
            return True
        log.warning(
            "space media %s: %d bytes delivered for a %d-byte blob — dropped",
            ref.local_name,
            size,
            ref.size,
        )
        await remove_quietly(path)
        return False


class _Reaper(Protocol):
    async def reap_seat_links(self, *, idle_s: float) -> int: ...


#: How often idle seat links are looked for.
REAP_INTERVAL_S: float = 60.0


class SeatLinkReaper:
    """Close idle direct links with households met through a GFS, and
    those no longer seated with us (Fable A3/A4), every
    :data:`REAP_INTERVAL_S` — the ``_stop`` event lifecycle."""

    __slots__ = ("_fed", "_stop", "_task")

    def __init__(self, federation: _Reaper) -> None:
        self._fed = federation
        self._stop = asyncio.Event()
        self._task: asyncio.Task | None = None

    async def start(self) -> None:
        self._stop.clear()
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._loop(), name="seat-link-reaper")

    async def stop(self) -> None:
        self._stop.set()
        if self._task is not None:
            await self._task
            self._task = None

    async def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=REAP_INTERVAL_S)
            except TimeoutError:
                pass
            if self._stop.is_set():
                return
            try:
                closed = await self._fed.reap_seat_links(idle_s=LINK_IDLE_S)
                if closed:
                    log.info("direct links: %d idle or unseated link(s) closed", closed)
            except Exception:
                log.warning("direct links: reaping failed", exc_info=True)


__all__ = [
    "DECLINED_FILES_FIELD",
    "DECLINE_GAP_S",
    "DIRECT_FILE_UNLINKED_WAIT_S",
    "DIRECT_FILE_WAIT_S",
    "DIRECT_LINK_WAIT_S",
    "LINK_IDLE_S",
    "MAX_DIRECT_AT_ONCE",
    "MAX_DIRECT_HOLDERS",
    "MAX_PIECE_MISSES",
    "MAX_PIECE_SENDS",
    "MAX_PIECE_SENDS_PER_REQUESTER",
    "PIECE_CHARGE_BYTES",
    "PIECE_FIELD",
    "PIECE_FIRST_CHUNK_WAIT_S",
    "PIECE_IDLE_S",
    "PIECE_MAX_S",
    "PIECE_RELAY_WAIT_S",
    "PIECE_ROOM_WAIT_S",
    "PIECE_SEND_MAX_S",
    "REAP_INTERVAL_S",
    "SLOW_CHUNK_S",
    "SeatLinkReaper",
    "SpaceMediaDirect",
    "shares_a_seated_space",
]
