"""A space file for ONE reader, straight from a household that holds it.

Owner 2026-11-28 (media routing): new content that goes to many households
is uploaded once to the GFS space media cache and read from there. A file
only one or a few readers want — a catch-up's old file, a newcomer's
gallery sync, a file past the cache's lifetime, the host archive catching
up, a missed file on view after the cache let it go — is fetched DIRECTLY
from a household that holds it, never re-uploaded into the cache for one
reader. Order for such a fetch (the caller, ``SpaceMediaGfsFetcher``):
direct link → the GFS cache if it still holds it → v_83 on demand (which
streams old content through, storing nothing).

**Direct.** :meth:`SpaceMediaDirect.fetch` asks the households that can
ship the file (the ``SPACE_MEDIA_WANTED`` provider's file gate: the
households acting as the space's host — owner first — then the household
that delivered the item, which holds its own people's files) one at a
time, at most :data:`MAX_DIRECT_HOLDERS`:

1. a direct WebRTC link to it — the one a paired household already has,
   or one opened now (:meth:`FederationService.open_direct_link`). Since
   owner 2026-11-28 households that met only through a GFS may hold one
   too (both see each other's IP; standard behaviour, no setting): its
   offer / answer / ICE travel as ordinary sealed federation events through
   the GFS relay, and each side takes them only from a household seated
   with it in a shared space (v_97);
2. one ``SPACE_MEDIA_WANTED`` for the file (v_92, unchanged) over that
   link; the holder's ``SPACE_MEDIA_BLOB`` comes back as binary frames on
   ``fed-media-v1`` and the receiver checks the bytes against the content
   name before storing them (``sc-``: the one name every path agrees on —
   a file without one is never asked for);
3. the file is waited for at most :data:`DIRECT_FILE_WAIT_S`.

A holder whose link does not come up (NAT without TURN, offline, older than
v_97) is skipped; when none delivers, the caller goes on to the GFS cache.

**A file in pieces** (> 8 MiB, v_97 ``MIN_FOR_DIRECT_PIECES``) comes over
the same link one piece at a time (:meth:`SpaceMediaDirect.fetch_piece`):
one ``SPACE_MEDIA_WANTED`` with a ``piece`` — its address, the scope and
the sealed hint a GFS on-demand ask carries — and the holder answers with
the very sealed piece the GFS cache would hold and its proof
(:meth:`~.space_media_gfs_responder.SpaceMediaGfsResponder
.find_piece_for_member`: the on-demand rules), as ``SPACE_MEDIA_BLOB``
chunks on ``fed-media-v1`` only — a holder whose link went down stops,
it never sends a piece through a relay. The reader checks the piece as the
GFS does (:func:`~socialhome.domain.gfs_space_media.check_piece`: its
hash in the manifest, the manifest → the file address → this piece's
address), then opens it under its piece name; the joined file must hash
to its content name (``SpaceMediaGfsFetcher``). Pieces already here are
kept, so a fetch cut short — the link dropped, the reader restarted —
resumes with only the missing pieces, from a holder or the cache. One
piece is held in memory while it arrives (≤ 8 MiB; at most
:data:`MAX_DIRECT_AT_ONCE` at once).

**Bounds.** At most :data:`MAX_DIRECT_AT_ONCE` direct fetches at once and
one per space; the holder's provider budget (50 files / 32 MiB per
requester and space per 30 minutes) bounds what one household can pull. A
link this service opened to a household met through a GFS is closed again
once idle for :data:`LINK_IDLE_S`, and at most :data:`MAX_SEAT_LINKS` such
links are kept (the least recently used goes first).

**Cost.** Per file: one link setup when none is up (a few relayed
signalling envelopes, ~2–6 KiB through the GFS mailbox), a < 1 KiB request,
and the file's bytes once, household to household — nothing stored on the
GFS. A newcomer's 2 GiB gallery from a host: ~2 GiB once over one link,
paced by the provider budget (32 MiB / 30 min per holder).
"""

from __future__ import annotations

import asyncio
import logging
import pathlib
import time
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
from ..domain.media_chunking import split_into_chunks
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

#: How long a link may take to come up, and the file to arrive over it.
DIRECT_LINK_WAIT_S: float = 20.0
DIRECT_FILE_WAIT_S: float = 120.0
DIRECT_POLL_S: float = 0.5
#: Holders asked per file, direct fetches at once (one per space).
MAX_DIRECT_HOLDERS: int = 3
MAX_DIRECT_AT_ONCE: int = 2
#: A holder that delivered nothing is not asked again for this long
#: (Fable A6: a dead or silent holder costs one wait, not one per file).
HOLDER_BACKOFF_S: float = 900.0
#: What one holder ships one requester per space and window (the
#: ``SPACE_MEDIA_WANTED`` provider's budget, ``SpaceFileBudget``): past it
#: the holder drops the request unanswered, so it is not asked.
HOLDER_FILES_PER_WINDOW: int = 50
HOLDER_BYTES_PER_WINDOW: int = 32 * 1024 * 1024
HOLDER_WINDOW_S: float = 1800.0
MAX_TRACKED_HOLDERS: int = 4096
#: A direct link with a household met through a GFS is closed once idle
#: this long (``FederationService.reap_seat_links``; at most
#: ``MAX_SEAT_LINKS`` kept, either side).
LINK_IDLE_S: float = 600.0
#: A file in pieces: how long one piece may take to arrive over the link.
DIRECT_PIECE_WAIT_S: float = 60.0
#: Pieces this household finds and sends at once as a holder — in all, and
#: per requester (Fable I2: each find may seal the piece, or describe the
#: whole file once; each piece ≤ 8 MiB held). Past either, a request is
#: declined before any work.
MAX_PIECE_SENDS: int = 2
MAX_PIECE_SENDS_PER_REQUESTER: int = 1
#: What one piece request costs the (requester, space) budget — the SAME
#: number on both sides (Fable I3): the holder charges it before any work,
#: found or not (Fable I2), and the reader counts it per ask.
PIECE_CHARGE_BYTES: int = PIECE_BYTES
#: How long one chunk of a piece may wait for room on the link's media
#: channel before the holder stops (never another path — Fable I1).
PIECE_ROOM_WAIT_S: float = 30.0
#: The ``SPACE_MEDIA_WANTED`` / ``SPACE_MEDIA_BLOB`` field naming a piece.
PIECE_FIELD: str = "piece"
_MAX_PROOF_CHARS: int = 8192


class _Result(Protocol):
    @property
    def ok(self) -> bool: ...


class _Federation(Protocol):
    @property
    def own_instance_id(self) -> str: ...

    async def open_direct_link(self, instance_id: str, *, timeout_s: float) -> bool: ...

    def direct_link_up(self, instance_id: str) -> bool: ...

    async def peer_supports(self, instance_id: str, *, min_version: int) -> bool: ...

    def media_chunk_bytes(self, instance_id: str, *, file_size_bytes: int) -> int: ...

    async def send_media_on_link(
        self,
        *,
        to_instance_id: str,
        event_type: FederationEventType,
        payload: dict,
        raw_chunk: bytes,
        space_id: str | None = None,
        timeout_s: float,
    ) -> bool: ...

    async def send_event(
        self,
        *,
        to_instance_id: str,
        event_type: FederationEventType,
        payload: dict,
        space_id: str | None = None,
    ) -> _Result: ...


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
    """Fetch one file of a space from a household that holds it."""

    __slots__ = (
        "_asked",
        "_dir",
        "_failed",
        "_fed",
        "_finder",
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
        #: (holder, space) → (window start, files, bytes) asked of it.
        self._asked: dict[tuple[str, str], tuple[float, int, int]] = {}
        #: (holder, piece address) → the piece being received from it.
        self._waits: dict[tuple[str, str], _PieceWait] = {}
        #: Holder side: finds a piece by the on-demand rules (the responder).
        self._finder: _PieceFinder | None = None
        #: Holder side: pieces being found / sent now, and declines.
        self._sends: set[asyncio.Task] = set()
        #: Holder side: requester → pieces being found or sent for it.
        self._serving: dict[str, int] = {}

    def attach_finder(self, finder: _PieceFinder) -> None:
        """The holder side's piece finder (``SpaceMediaGfsResponder``)."""
        self._finder = finder

    async def fetch(self, ref: SpaceMediaRef) -> bool:
        """Whether *ref*'s file is here now, fetched from a holder over a
        direct link. Never raises."""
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

    def _may_ask(self, holder: str, space_id: str, size: int) -> bool:
        """Not a holder that just failed, nor one whose budget for us in
        this space is spent (it would drop the request unanswered)."""
        now = time.monotonic()
        if self._failed.get(holder, 0.0) > now:
            return False
        start, files, used = self._asked.get((holder, space_id), (now, 0, 0))
        if now - start > HOLDER_WINDOW_S:
            return True
        return (
            files < HOLDER_FILES_PER_WINDOW
            and used + max(size, 0) <= HOLDER_BYTES_PER_WINDOW
        )

    def _count_ask(self, holder: str, space_id: str, size: int) -> None:
        now = time.monotonic()
        key = (holder, space_id)
        start, files, used = self._asked.get(key, (now, 0, 0))
        if now - start > HOLDER_WINDOW_S:
            start, files, used = now, 0, 0
        self._asked[key] = (start, files + 1, used + max(size, 0))
        while len(self._asked) > MAX_TRACKED_HOLDERS:
            self._asked.pop(next(iter(self._asked)))

    def _fail(self, holder: str) -> None:
        self._failed[holder] = time.monotonic() + HOLDER_BACKOFF_S
        while len(self._failed) > MAX_TRACKED_HOLDERS:
            self._failed.pop(next(iter(self._failed)))

    def _skipped(self, holder: str, ref: SpaceMediaRef, size: int) -> bool:
        """Whether *holder* is not asked now — logged, so a fetch that
        asked nobody can be told from one nobody answered."""
        if self._may_ask(holder, ref.space_id, size):
            return False
        log.info(
            "space media %s: %s skipped (backed off, or its budget for us is spent)",
            ref.local_name,
            holder,
        )
        return True

    async def _from(self, holder: str, ref: SpaceMediaRef, path: pathlib.Path) -> bool:
        if self._skipped(holder, ref, ref.size):
            return False
        if not await self._fed.open_direct_link(holder, timeout_s=DIRECT_LINK_WAIT_S):
            log.info(
                "space media %s: no direct link to %s — next holder",
                ref.local_name,
                holder,
            )
            self._fail(holder)
            return False
        self._count_ask(holder, ref.space_id, ref.size)
        result = await self._fed.send_event(
            to_instance_id=holder,
            event_type=FederationEventType.SPACE_MEDIA_WANTED,
            payload={
                "space_id": ref.space_id,
                "files": [{"item": ref.item_id, "name": ref.local_name}],
            },
            space_id=ref.space_id,
        )
        if not result.ok:
            self._fail(holder)
            return False
        deadline = time.monotonic() + DIRECT_FILE_WAIT_S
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
            await asyncio.sleep(DIRECT_POLL_S)
        log.info(
            "space media %s: %s did not deliver it in %.0f s",
            ref.local_name,
            holder,
            DIRECT_FILE_WAIT_S,
        )
        self._fail(holder)
        return False

    # ── A file in pieces: the reader (v_97) ──────────────────────────────

    async def fetch_piece(
        self, ref: SpaceMediaRef, *, address: str, scope_id: str, hint: dict
    ) -> bytes | None:
        """The sealed piece at *address* of *ref*'s file, from a holder over
        a direct link and checked against the file's address — ``None`` when
        no holder delivers it (the caller goes on to the GFS cache). *hint*
        is the sealed locator naming the piece (as a GFS on-demand ask
        carries). Never raises."""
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
        if self._skipped(holder, ref, PIECE_CHARGE_BYTES):
            return None
        if not await self._fed.peer_supports(
            holder, min_version=FederationCapability.MIN_FOR_DIRECT_PIECES
        ):
            return None  # an older holder answers no piece: not a failure
        if not await self._fed.open_direct_link(holder, timeout_s=DIRECT_LINK_WAIT_S):
            log.info(
                "space media %s: no direct link to %s — next holder",
                ref.local_name,
                holder,
            )
            self._fail(holder)
            return None
        self._count_ask(holder, ref.space_id, PIECE_CHARGE_BYTES)
        key = (holder, address)
        wait = _PieceWait(ref.scope, scope_id)
        self._waits[key] = wait
        try:
            result = await self._fed.send_event(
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
                },
                space_id=ref.space_id,
            )
            if result.ok:
                try:
                    await asyncio.wait_for(wait.done.wait(), DIRECT_PIECE_WAIT_S)
                except TimeoutError:
                    log.info(
                        "space media %s: %s did not deliver piece %s in %.0f s",
                        ref.local_name,
                        holder,
                        address[:12],
                        DIRECT_PIECE_WAIT_S,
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
            self._fail(holder)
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

    async def on_piece_chunk(self, event: FederationEvent) -> None:
        """A ``SPACE_MEDIA_BLOB`` chunk of a piece (registered beside the
        file handler, which ignores it: it names no file). Taken only from
        the holder it was asked of, for the piece asked; the joined piece
        must pass the GFS's own check before anyone sees it."""
        payload = event.payload if isinstance(event.payload, dict) else {}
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
        if piece.get("declined") is True and not wait.chunks:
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

    # ── A file in pieces: the holder (v_97) ──────────────────────────────

    def serve_piece(
        self, requester: str, space_id: str, piece: object, *, charge: _Charge
    ) -> bool:
        """Answer a ``piece`` request of *requester* — a household seated in
        *space_id* (the provider checked the seat) — over the direct link it
        asked on: whether the piece is being found and sent (in the
        background). Before any work (Fable I2, M4): the link must be up,
        a slot free (:data:`MAX_PIECE_SENDS`, one per requester) and
        :data:`PIECE_CHARGE_BYTES` charged to the (requester, space) budget
        by *charge* — found or not, so made-up requests are paid for. A busy
        or over-budget holder declines at once (the reader asks the next)."""
        address = piece.get("blob") if isinstance(piece, dict) else None
        if self._finder is None or not is_blob_id(address):
            log.info("space media piece from %s: malformed — dropped", requester)
            return False
        address = str(address)
        if not self._fed.direct_link_up(requester):
            log.info(
                "space media piece %s from %s: asked without a direct link — dropped",
                address[:12],
                requester,
            )
            return False
        if (
            sum(self._serving.values()) >= MAX_PIECE_SENDS
            or self._serving.get(requester, 0) >= MAX_PIECE_SENDS_PER_REQUESTER
        ):
            log.info(
                "space media piece %s from %s: busy — declined", address[:12], requester
            )
            self._spawn(self._decline(requester, space_id, address))
            return False
        if not charge(PIECE_CHARGE_BYTES):
            log.info(
                "space media piece %s from %s: over the budget — declined",
                address[:12],
                requester,
            )
            self._spawn(self._decline(requester, space_id, address))
            return False
        self._serving[requester] = self._serving.get(requester, 0) + 1
        self._spawn(self._serve(requester, space_id, address, piece))
        return True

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
                await self._decline(requester, space_id, address)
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

    async def _decline(self, requester: str, space_id: str, address: str) -> None:
        """Tell *requester* this piece is not coming now (M1): a few bytes,
        no file name, nothing of the piece — so it asks the next holder
        instead of waiting it out and backing us off."""
        try:
            await self._fed.send_event(
                to_instance_id=requester,
                event_type=FederationEventType.SPACE_MEDIA_BLOB,
                payload={
                    "space_id": space_id,
                    PIECE_FIELD: {"blob": address, "declined": True},
                },
                space_id=space_id,
            )
        except Exception:
            log.info(
                "space media piece decline to %s not sent", requester, exc_info=True
            )

    async def _send_piece(
        self, requester: str, space_id: str, address: str, blob: bytes, proof: str
    ) -> None:
        """The piece as ``SPACE_MEDIA_BLOB`` chunks over the link's media
        channel ONLY (Fable I1): each chunk waits for room there
        (:data:`PIECE_ROOM_WAIT_S`); a link that drops or stays full stops
        the send — never the HTTPS inbox, the GFS relay or JSON."""
        try:
            common = {
                "space_id": space_id,
                PIECE_FIELD: {"blob": address, "proof": proof},
                "file_size_bytes": len(blob),
            }
            size = self._fed.media_chunk_bytes(requester, file_size_bytes=len(blob))
            for seq, raw in split_into_chunks(blob, size):
                if not await self._fed.send_media_on_link(
                    to_instance_id=requester,
                    event_type=FederationEventType.SPACE_MEDIA_BLOB,
                    payload={**common, **seq},
                    raw_chunk=raw,
                    space_id=space_id,
                    timeout_s=PIECE_ROOM_WAIT_S,
                ):
                    log.info(
                        "space media piece %s: the link to %s is down or full"
                        " — stopped",
                        address[:12],
                        requester,
                    )
                    return
            log.info(
                "space media piece %s: sent directly to %s (%d bytes)",
                address[:12],
                requester,
                len(blob),
            )
        except Exception:
            log.warning(
                "space media piece %s to %s failed",
                address[:12],
                requester,
                exc_info=True,
            )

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
    "DIRECT_FILE_WAIT_S",
    "DIRECT_LINK_WAIT_S",
    "DIRECT_PIECE_WAIT_S",
    "LINK_IDLE_S",
    "MAX_DIRECT_AT_ONCE",
    "MAX_DIRECT_HOLDERS",
    "MAX_PIECE_SENDS",
    "MAX_PIECE_SENDS_PER_REQUESTER",
    "PIECE_CHARGE_BYTES",
    "PIECE_FIELD",
    "PIECE_ROOM_WAIT_S",
    "REAP_INTERVAL_S",
    "SeatLinkReaper",
    "SpaceMediaDirect",
    "shares_a_seated_space",
]
