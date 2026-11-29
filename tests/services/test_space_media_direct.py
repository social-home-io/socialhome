"""A space file for one reader, straight from a household that holds it
(owner 2026-11-28 media routing, ``services/space_media_direct``)."""

from __future__ import annotations

import asyncio
import hashlib
from dataclasses import dataclass, replace
from types import SimpleNamespace

import pytest

import socialhome.services.space_media_direct as mod
from socialhome.domain.federation import FederationEventType
from socialhome.domain.federation_capabilities import FederationCapability
from socialhome.domain.file_hashes import space_content_media_name
from socialhome.domain.gfs_space_media import (
    PIECE_BYTES,
    PieceProof,
    piece_address,
    pieced_file_address,
)
from socialhome.domain.media_chunking import HTTPS_CHUNK_BYTES
from socialhome.domain.space_media_ref import SpaceMediaRef
from socialhome.federation.web_address import WEB_ADDRESS_TIMEOUT_S
from socialhome.services.space_media_direct import (
    SpaceMediaDirect,
    shares_a_seated_space,
)

SPACE = "sp-1"
OWN = "own-household"
HOST = "host-household"
AUTHOR = "author-household"
NAME = space_content_media_name(SPACE, "ab" * 32, "g.webp")


def _ref(local_name: str = NAME, origin: str = AUTHOR) -> SpaceMediaRef:
    return SpaceMediaRef(
        filename="g.webp",
        space_id=SPACE,
        blob_id="0" * 64,
        suite="s",
        epoch=2,
        size=10,
        scope="channel",
        addr_suite="sm1",
        item_id="g-1",
        origin=origin,
        local_name=local_name,
    )


@dataclass
class _Result:
    ok: bool


class _Fed:
    """Links that come up (or not) per household; a holder that delivers
    writes the file into the media dir, as the inbound blob handler does."""

    own_instance_id = OWN

    def __init__(self, media_dir, *, links=(), delivers=(), address=None):
        self.dir = media_dir
        self.links = set(links)
        self.delivers = set(delivers)
        self.opened: list[str] = []
        self.sent: list[tuple[str, dict]] = []
        self.closed: list[str] = []
        #: Our own web address as announced to a seat (decision C).
        self.address = address
        self.noted: list[tuple[str, object]] = []

    async def open_direct_link(self, instance_id, *, timeout_s):
        self.opened.append(instance_id)
        return instance_id in self.links

    async def direct_request_fields(self, holder, *, dial_s=0.0):
        # Decision C (a seat): our web address; a rowless holder's reply
        # key is FederationService's (tested there).
        return {"web_address": self.address} if self.address else {}

    async def note_web_address(self, instance_id, url):
        self.noted.append((instance_id, url))
        return True

    async def close_seat_link(self, instance_id):
        self.closed.append(instance_id)

    async def send_with_mesh_fallback(
        self, *, to_instance_id, event_type, payload, space_id=None
    ):
        # v_98 — every request and decline is sent the one way a member
        # household is reached (direct with a row, routed without one).
        return await self.send_event(
            to_instance_id=to_instance_id,
            event_type=event_type,
            payload=payload,
            space_id=space_id,
        )

    async def space_member_supports(self, instance_id, *, min_version):
        return await self.peer_supports(instance_id, min_version=min_version)

    async def send_event(self, *, to_instance_id, event_type, payload, space_id=None):
        assert event_type is FederationEventType.SPACE_MEDIA_WANTED
        self.sent.append((to_instance_id, payload))
        if to_instance_id in self.delivers:
            for f in payload["files"]:
                (self.dir / f["name"]).write_bytes(b"pic")
        return _Result(ok=True)


class _Spaces:
    async def get(self, space_id):
        return SimpleNamespace(id=space_id, owner_instance_id=HOST)

    async def get_invited_by(self, space_id):
        return None


@pytest.fixture(autouse=True)
def _fast(monkeypatch):
    monkeypatch.setattr(mod, "DIRECT_FILE_WAIT_S", 0.05)
    monkeypatch.setattr(mod, "DIRECT_FILE_UNLINKED_WAIT_S", 0.05)
    monkeypatch.setattr(mod, "DIRECT_POLL_S", 0.01)


def _direct(tmp_path, fed, *, seated=((SPACE, AUTHOR),)):
    return SpaceMediaDirect(
        federation=fed, spaces=_Spaces(), seats=_Seats(set(seated)), media_dir=tmp_path
    )


async def test_the_host_is_asked_first_over_a_direct_link(tmp_path):
    """The acting host first: one SPACE_MEDIA_WANTED for the file by its
    content name, over the link; the file is here when it returns True."""
    fed = _Fed(tmp_path, links={HOST, AUTHOR}, delivers={HOST})
    assert await _direct(tmp_path, fed).fetch(_ref())
    assert fed.opened == [HOST]
    assert fed.sent == [
        (HOST, {"space_id": SPACE, "files": [{"item": "g-1", "name": NAME}]})
    ]
    assert (tmp_path / NAME).read_bytes() == b"pic"


async def test_a_holder_without_a_link_is_still_asked(tmp_path):
    """Owner 2026-11-28 (decision B, replaces "link only"): no link to the
    host (NAT, WebRTC off, offline) is no reason to skip it — the request
    goes anyway and the answer takes the web address or the GFS relay."""
    fed = _Fed(tmp_path, links=(), delivers={HOST})
    assert await _direct(tmp_path, fed).fetch(_ref())
    assert fed.opened == [HOST]
    assert [to for to, _p in fed.sent] == [HOST]


async def test_the_request_announces_our_web_address(tmp_path):
    """Decision C: to a household met through a GFS the request carries our
    own web address (the federation service gives one only for a seat)."""
    url = "https://me.example.org/federation/inbox/x"
    fed = _Fed(tmp_path, delivers={HOST}, address=url)
    assert await _direct(tmp_path, fed).fetch(_ref())
    assert fed.sent[0][1]["web_address"] == url


async def test_nobody_delivers_means_false_for_the_cache_to_try(tmp_path):
    fed = _Fed(tmp_path, links={HOST, AUTHOR})
    assert not await _direct(tmp_path, fed).fetch(_ref())
    assert [to for to, _p in fed.sent] == [HOST, AUTHOR]


async def test_only_a_content_name_is_asked_for(tmp_path):
    """A file with no content name (no hash known) can't be proven by the
    holder's provider: never asked for directly."""
    fed = _Fed(tmp_path, links={HOST}, delivers={HOST})
    assert not await _direct(tmp_path, fed).fetch(_ref(local_name="sg-abc.webp"))
    assert fed.opened == []


async def test_we_never_ask_ourselves(tmp_path):
    fed = _Fed(tmp_path, links={HOST})
    await _direct(tmp_path, fed).fetch(_ref(origin=OWN))
    assert OWN not in fed.opened


async def test_a_holder_that_failed_is_not_asked_again_for_a_while(tmp_path):
    """Fable A6: a holder that delivered nothing costs one wait — later
    files skip it until the backoff ends."""
    fed = _Fed(tmp_path, links={AUTHOR}, delivers={AUTHOR})
    d = _direct(tmp_path, fed)
    assert await d.fetch(_ref())
    (tmp_path / NAME).unlink()
    assert await d.fetch(_ref())
    assert fed.opened == [HOST, AUTHOR, AUTHOR]


async def test_a_holder_skipped_for_its_backoff_says_so(tmp_path, caplog):
    """A fetch that asked nobody (every holder backed off) is told apart in
    the log from one nobody answered (the demo found it silent)."""
    fed = _Fed(tmp_path, links=())
    d = _direct(tmp_path, fed)
    assert not await d.fetch(_ref())
    fed.opened.clear()
    with caplog.at_level("INFO", logger=mod.__name__):
        assert not await d.fetch(_ref())
    assert fed.opened == []
    assert f"{HOST} skipped (backed off" in caplog.text


async def test_a_declined_file_asks_the_next_holder_without_a_backoff(tmp_path):
    """Decision A: a holder over its budget for us says so at once
    (``declined_files``) — the next holder is asked straight away and the
    first is not backed off (the holder's rate is its own, never mirrored)."""

    class _Declines(_Fed):
        async def send_event(
            self, *, to_instance_id, event_type, payload, space_id=None
        ):
            if to_instance_id == HOST:
                self.sent.append((to_instance_id, payload))
                names = [f["name"] for f in payload["files"]]
                asyncio.get_running_loop().call_soon(
                    lambda: asyncio.ensure_future(
                        self.reader.on_piece_chunk(
                            SimpleNamespace(
                                from_instance=HOST,
                                media_bytes=None,
                                payload={"space_id": SPACE, "declined_files": names},
                            )
                        )
                    )
                )
                return _Result(ok=True)
            return await super().send_event(
                to_instance_id=to_instance_id,
                event_type=event_type,
                payload=payload,
                space_id=space_id,
            )

    fed = _Declines(tmp_path, delivers={AUTHOR})
    d = _direct(tmp_path, fed)
    fed.reader = d
    assert await d.fetch(_ref())
    assert [to for to, _p in fed.sent] == [HOST, AUTHOR]
    assert d._may_ask(HOST)
    assert d._file_waits == {}


@pytest.mark.security
async def test_a_decline_naming_nothing_we_wait_for_is_no_excuse(tmp_path):
    """Fable round 4, I1: a holder answering every request with an empty
    or made-up ``declined_files`` must not dodge the backoff for silence."""
    d = _direct(tmp_path, _Fed(tmp_path))
    d._file_waits[(HOST, NAME)] = asyncio.Event()
    for names in ([], ["sc-made-up.webp"]):
        await d.on_piece_chunk(
            SimpleNamespace(
                from_instance=HOST,
                media_bytes=None,
                payload={"space_id": SPACE, "declined_files": names},
            )
        )
    assert HOST not in d._declined_by
    await d.on_piece_chunk(
        SimpleNamespace(
            from_instance=HOST,
            media_bytes=None,
            payload={"space_id": SPACE, "declined_files": [NAME]},
        )
    )
    assert HOST in d._declined_by


def test_a_chunks_legs_together_fit_the_readers_idle_wait():
    """Fable round 4, I2: link room + one web-address POST + the relay's
    wait run one after another — together under the reader's idle wait."""
    # Round 5, M-e: the web-address POST may follow its one same-host
    # redirect (two timeouts), and the first chunk also waits for the
    # holder's describe pass.
    legs = mod.PIECE_ROOM_WAIT_S + 2 * WEB_ADDRESS_TIMEOUT_S + mod.PIECE_RELAY_WAIT_S
    assert legs < mod.PIECE_IDLE_S
    assert legs + 10.0 < mod.PIECE_FIRST_CHUNK_WAIT_S


@pytest.mark.security
async def test_a_decline_from_another_household_is_ignored(tmp_path):
    """Only the holder asked may decline its own file for us."""
    d = _direct(tmp_path, _Fed(tmp_path))
    flag = asyncio.Event()
    d._file_waits[(HOST, NAME)] = flag
    await d.on_piece_chunk(
        SimpleNamespace(
            from_instance=AUTHOR,
            media_bytes=None,
            payload={"space_id": SPACE, "declined_files": [NAME]},
        )
    )
    assert not flag.is_set()


async def test_a_file_larger_than_its_blob_is_dropped(tmp_path):
    """Fable A11: the delivered file may not be larger than the sealed
    blob the sync policy and the storage judged."""

    class _Big(_Fed):
        async def send_event(
            self, *, to_instance_id, event_type, payload, space_id=None
        ):
            for f in payload["files"]:
                (self.dir / f["name"]).write_bytes(b"x" * 1000)
            return _Result(ok=True)

    fed = _Big(tmp_path, links={HOST})
    assert not await _direct(tmp_path, fed).fetch(_ref())
    assert not (tmp_path / NAME).exists()


async def test_the_reaper_closes_idle_links_on_its_schedule(monkeypatch):
    """Fable A3/A4: idle seat links are reaped by a scheduler (the _stop
    event lifecycle), not only after a fetch."""
    monkeypatch.setattr(mod, "REAP_INTERVAL_S", 0.01)
    calls: list[float] = []

    class _F:
        async def reap_seat_links(self, *, idle_s):
            calls.append(idle_s)
            return 1

    reaper = mod.SeatLinkReaper(_F())
    await reaper.start()
    await asyncio.sleep(0.05)
    await reaper.stop()
    assert calls and calls[0] == mod.LINK_IDLE_S


class _Seats:
    def __init__(self, seated):
        self.seated = seated

    async def list_for_instance(self, space_id, instance_id, *, include_tombstoned):
        assert include_tombstoned is False
        return ["seat"] if (space_id, instance_id) in self.seated else []


class _AllSpaces:
    def __init__(self, local):
        self.local = local

    async def list_all(self):
        return [SimpleNamespace(id="sp-1"), SimpleNamespace(id="sp-2")]

    async def list_local_member_user_ids(self, space_id):
        return ["u-me"] if space_id in self.local else []


async def test_a_link_needs_a_space_both_households_are_seated_in():
    """v_97 gate: the household holds a live seat in a space a local
    person is seated in — no shared seat (or only one side), no link."""
    seats = _Seats({("sp-1", "peer")})
    assert await shares_a_seated_space(_AllSpaces({"sp-1"}), seats, "peer")
    assert not await shares_a_seated_space(_AllSpaces({"sp-2"}), seats, "peer")
    assert not await shares_a_seated_space(_AllSpaces({"sp-1"}), seats, "other")


async def test_the_gate_fails_closed():
    class _Broken(_AllSpaces):
        async def list_all(self):
            raise RuntimeError("db gone")

    assert not await shares_a_seated_space(_Broken(set()), _Seats(set()), "peer")


async def test_a7_a_view_asks_the_author_after_the_acting_hosts(tmp_path):
    """Owner 2026-11-28 (A7): a view the GFS cache missed may ask the
    household that delivered the item too — people inside the space may
    learn who fetched a file from them; outside stays hidden. The acting
    hosts first, then the delivering household."""
    fed = _Fed(tmp_path, links={AUTHOR}, delivers={AUTHOR})
    assert await _direct(tmp_path, fed).fetch(_ref())
    assert fed.opened == [HOST, AUTHOR]
    assert [to for to, _p in fed.sent] == [HOST, AUTHOR]


@pytest.mark.security
async def test_i4_a_household_no_longer_in_the_space_is_never_asked(tmp_path):
    """Fable review I4: the household that delivered the item is asked only
    while it holds a live seat in THIS space — one that left or was removed
    (still paired, or seated elsewhere) never learns who opened the file."""
    fed = _Fed(tmp_path, links={AUTHOR}, delivers={AUTHOR})
    assert not await _direct(tmp_path, fed, seated=()).fetch(_ref())
    assert AUTHOR not in fed.opened
    assert AUTHOR not in [to for to, _p in fed.sent]


# ── v_97: a file in pieces over the direct link ──────────────────────────

CHANNEL = "ch-1"


def _pieces(*blobs: bytes):
    """``(file address, [piece addresses], proof headers)`` of sealed pieces
    *blobs* — what an author household describes."""
    manifest = [hashlib.sha256(b).hexdigest() for b in blobs]
    file_addr = pieced_file_address("channel", CHANNEL, manifest)
    addrs = [piece_address(file_addr, i) for i in range(len(blobs))]
    proofs = [
        PieceProof(manifest=tuple(manifest), index=i).to_header()
        for i in range(len(blobs))
    ]
    return file_addr, addrs, proofs


def _big_ref(file_addr: str) -> SpaceMediaRef:
    return replace(
        _ref(),
        blob_id=file_addr,
        size=PIECE_BYTES + 5,
        addr_suite="sm1p",
    )


class _PieceFed(_Fed):
    """A holder answers a piece request with chunks of *serve* (address →
    (blob, proof)) through the reader's ``on_piece_chunk``."""

    def __init__(self, media_dir, *, links=(), serve=None, old=(), decline=()):
        super().__init__(media_dir, links=links)
        self.chunk_bytes = 4
        self.serve = serve or {}
        self.old = set(old)
        self.decline = set(decline)
        self.reader: SpaceMediaDirect | None = None
        self.up = set(links)
        self.chunks: list[tuple[str, dict, bytes]] = []
        self.tasks: set[asyncio.Task] = set()
        #: How many chunks the link takes before it drops (None: all).
        self.link_takes: int | None = None
        self.room_waits: list[float] = []
        self.relay_waits: list[float | None] = []
        #: Seconds each chunk takes to go (a slow link / paced relay).
        self.chunk_delay = 0.0
        #: The leg every chunk takes.
        self.leg = "rtc"
        self.fallthrough: list = []
        self.declines: list[tuple[str, dict]] = []

    async def peer_supports(self, instance_id, *, min_version):
        assert min_version == FederationCapability.MIN_FOR_DIRECT_PIECES
        return instance_id not in self.old

    def media_chunk_bytes(self, instance_id, *, file_size_bytes):
        return self.chunk_bytes

    async def send_media_direct(
        self,
        *,
        to_instance_id,
        event_type,
        payload,
        raw_chunk,
        space_id=None,
        timeout_s,
        relay_wait_s=None,
    ):
        assert event_type is FederationEventType.SPACE_MEDIA_BLOB
        self.room_waits.append(timeout_s)
        self.relay_waits.append(relay_wait_s)
        if self.chunk_delay:
            await asyncio.sleep(self.chunk_delay)
        if to_instance_id not in self.up or (
            self.link_takes is not None and len(self.chunks) >= self.link_takes
        ):
            return False
        self.chunks.append((to_instance_id, payload, raw_chunk))
        return self.leg

    async def send_media_chunk(self, **kw):
        # The JSON-capable sender: never used for a piece (binary only).
        self.fallthrough.append(kw)
        return _Result(ok=True)

    async def send_event(self, *, to_instance_id, event_type, payload, space_id=None):
        if event_type is FederationEventType.SPACE_MEDIA_BLOB:
            self.declines.append((to_instance_id, payload))
            return _Result(ok=True)
        assert event_type is FederationEventType.SPACE_MEDIA_WANTED
        self.sent.append((to_instance_id, payload))
        piece = payload.get(mod.PIECE_FIELD)
        if piece and to_instance_id in self.decline:
            task = asyncio.create_task(
                self.reader.on_piece_chunk(
                    SimpleNamespace(
                        from_instance=to_instance_id,
                        media_bytes=None,
                        payload={
                            "space_id": SPACE,
                            mod.PIECE_FIELD: {"blob": piece["blob"], "declined": True},
                        },
                    )
                )
            )
            self.tasks.add(task)
            return _Result(ok=True)
        served = self.serve.get((to_instance_id, piece["blob"])) if piece else None
        if served is not None:
            blob, proof = served
            task = asyncio.create_task(
                _deliver(self.reader, to_instance_id, piece["blob"], blob, proof)
            )
            self.tasks.add(task)
        return _Result(ok=True)


async def _deliver(reader, holder, address, blob, proof, *, size=4):
    count = -(-len(blob) // size)
    for i in range(count):
        await reader.on_piece_chunk(
            SimpleNamespace(
                from_instance=holder,
                media_bytes=blob[i * size : (i + 1) * size],
                payload={
                    "space_id": SPACE,
                    mod.PIECE_FIELD: {"blob": address, "proof": proof},
                    "chunk_index": i,
                    "chunk_count": count,
                    "final": i == count - 1,
                },
            )
        )


def _reader(tmp_path, fed):
    d = _direct(tmp_path, fed)
    fed.reader = d
    return d


@pytest.fixture
def _fast_pieces(monkeypatch):
    monkeypatch.setattr(mod, "PIECE_FIRST_CHUNK_WAIT_S", 0.2)
    monkeypatch.setattr(mod, "PIECE_IDLE_S", 0.2)


async def test_a_piece_comes_over_the_link_and_is_checked(tmp_path, _fast_pieces):
    """One SPACE_MEDIA_WANTED naming the piece (address, scope, hint) over
    the link; the holder's chunks join to the sealed piece, which passes the
    GFS's own check (its hash in the manifest → the file address)."""
    blobs = (b"piece-zero-bytes", b"one")
    file_addr, addrs, proofs = _pieces(*blobs)
    fed = _PieceFed(
        tmp_path, links={HOST}, serve={(HOST, addrs[0]): (blobs[0], proofs[0])}
    )
    d = _reader(tmp_path, fed)
    hint = {"suite": "h", "epoch": 2, "ct": "x"}
    got = await d.fetch_piece(
        _big_ref(file_addr), address=addrs[0], scope_id=CHANNEL, hint=hint
    )
    assert got == blobs[0]
    assert fed.sent == [
        (
            HOST,
            {
                "space_id": SPACE,
                "piece": {
                    "blob": addrs[0],
                    "scope": "channel",
                    "scope_id": CHANNEL,
                    "hint": hint,
                },
            },
        )
    ]


@pytest.mark.security
async def test_a_piece_that_is_not_that_piece_is_refused(tmp_path, _fast_pieces):
    """A holder answers piece 0 with other bytes (or with piece 1's proof):
    the GFS's check fails, nothing is returned, the holder backs off and the
    next one is asked."""
    blobs = (b"piece-zero-bytes", b"one")
    file_addr, addrs, proofs = _pieces(*blobs)
    fed = _PieceFed(
        tmp_path,
        links={HOST, AUTHOR},
        serve={
            (HOST, addrs[0]): (b"forged-bytes!!", proofs[0]),
            (AUTHOR, addrs[0]): (blobs[0], proofs[1]),
        },
    )
    d = _reader(tmp_path, fed)
    ref = _big_ref(file_addr)
    assert await d.fetch_piece(ref, address=addrs[0], scope_id=CHANNEL, hint={}) is None
    assert [to for to, _p in fed.sent] == [HOST, AUTHOR]
    assert not d._may_ask(HOST)


@pytest.mark.security
async def test_chunks_nobody_asked_for_are_dropped(tmp_path):
    """A chunk for a piece not asked of that household (another holder, or
    another piece) never reaches a wait."""
    blobs = (b"piece-zero-bytes", b"one")
    _file_addr, addrs, proofs = _pieces(*blobs)
    d = _reader(tmp_path, _PieceFed(tmp_path))
    wait = mod._PieceWait("channel", CHANNEL)
    d._waits[(HOST, addrs[0])] = wait
    await _deliver(d, AUTHOR, addrs[0], blobs[0], proofs[0])
    await _deliver(d, HOST, addrs[1], blobs[1], proofs[1])
    assert not wait.done.is_set() and wait.chunks == {}


async def test_chunks_that_do_not_add_up_are_refused(tmp_path):
    blobs = (b"piece-zero-bytes", b"one")
    _file_addr, addrs, proofs = _pieces(*blobs)
    d = _reader(tmp_path, _PieceFed(tmp_path))
    wait = mod._PieceWait("channel", CHANNEL)
    d._waits[(HOST, addrs[0])] = wait
    piece = {"blob": addrs[0], "proof": proofs[0]}
    await d.on_piece_chunk(
        SimpleNamespace(
            from_instance=HOST,
            media_bytes=b"ab",
            payload={"chunk_index": 0, "chunk_count": 3, "piece": piece},
        )
    )
    # Another chunk count mid-piece: refused whole.
    await d.on_piece_chunk(
        SimpleNamespace(
            from_instance=HOST,
            media_bytes=b"cd",
            payload={"chunk_index": 1, "chunk_count": 2, "piece": piece},
        )
    )
    assert wait.done.is_set() and wait.blob is None


async def test_an_ordinary_files_chunk_is_left_to_the_file_handler(tmp_path):
    d = _reader(tmp_path, _PieceFed(tmp_path))
    await d.on_piece_chunk(
        SimpleNamespace(
            from_instance=HOST, media_bytes=b"x", payload={"filename": "a.webp"}
        )
    )
    assert d._waits == {}


async def test_an_older_holder_is_never_asked_for_a_piece(tmp_path, _fast_pieces):
    """Below v_97 a holder answers no piece request: not asked (and not
    held against it)."""
    blobs = (b"piece-zero-bytes", b"one")
    file_addr, addrs, proofs = _pieces(*blobs)
    fed = _PieceFed(
        tmp_path,
        links={HOST, AUTHOR},
        old={HOST},
        serve={(AUTHOR, addrs[0]): (blobs[0], proofs[0])},
    )
    d = _reader(tmp_path, fed)
    got = await d.fetch_piece(
        _big_ref(file_addr), address=addrs[0], scope_id=CHANNEL, hint={}
    )
    assert got == blobs[0]
    assert HOST not in fed.opened and d._may_ask(HOST)


async def test_a_piece_is_asked_for_without_a_link(tmp_path, _fast_pieces):
    """Decision B: no link up — the piece is still asked for; the holder's
    chunks take its web address or the relay."""
    blobs = (b"piece-zero-bytes", b"one")
    file_addr, addrs, proofs = _pieces(*blobs)
    fed = _PieceFed(tmp_path, links=(), serve={(HOST, addrs[0]): (blobs[0], proofs[0])})
    d = _reader(tmp_path, fed)
    got = await d.fetch_piece(
        _big_ref(file_addr), address=addrs[0], scope_id=CHANNEL, hint={}
    )
    assert got == blobs[0]


async def test_a_slow_but_steady_piece_is_waited_for(tmp_path, monkeypatch):
    """N3: the wait follows progress — a piece whose chunks keep coming is
    taken even when it takes longer than one idle period in all."""
    monkeypatch.setattr(mod, "PIECE_FIRST_CHUNK_WAIT_S", 0.3)
    monkeypatch.setattr(mod, "PIECE_IDLE_S", 0.1)
    monkeypatch.setattr(mod, "PIECE_MAX_S", 5.0)
    blobs = (b"piece-zero-bytes", b"one")
    _file_addr, addrs, proofs = _pieces(*blobs)
    wait = mod._PieceWait("channel", CHANNEL)
    d = _reader(tmp_path, _PieceFed(tmp_path))
    d._waits[(HOST, addrs[0])] = wait

    async def _trickle():
        await asyncio.sleep(0.2)  # the holder's first pass
        count = 4
        for i in range(count):
            await d.on_piece_chunk(
                SimpleNamespace(
                    from_instance=HOST,
                    media_bytes=blobs[0][i * 4 : (i + 1) * 4],
                    payload={
                        mod.PIECE_FIELD: {"blob": addrs[0], "proof": proofs[0]},
                        "chunk_index": i,
                        "chunk_count": count,
                    },
                )
            )
            await asyncio.sleep(0.06)

    task = asyncio.create_task(_trickle())
    assert await d._piece_arrives(wait)
    await task
    assert wait.blob == blobs[0]


async def test_a_stalled_piece_gives_up_after_the_idle_time(tmp_path, monkeypatch):
    monkeypatch.setattr(mod, "PIECE_FIRST_CHUNK_WAIT_S", 0.2)
    monkeypatch.setattr(mod, "PIECE_IDLE_S", 0.05)
    wait = mod._PieceWait("channel", CHANNEL)
    assert not await SpaceMediaDirect._piece_arrives(wait)


async def test_a_silent_holder_costs_one_wait(tmp_path, _fast_pieces):
    blobs = (b"piece-zero-bytes", b"one")
    file_addr, addrs, _proofs = _pieces(*blobs)
    fed = _PieceFed(tmp_path, links={HOST})
    d = _reader(tmp_path, fed)
    got = await d.fetch_piece(
        _big_ref(file_addr), address=addrs[0], scope_id=CHANNEL, hint={}
    )
    assert got is None
    assert d._waits == {} and not d._may_ask(HOST)


class _Finder:
    def __init__(self, found=(b"0123456789", "proof")):
        self.asked = []
        self.found = found
        self.gate: asyncio.Event | None = None

    async def find_piece_for_member(self, space_id, scope, scope_id, blob_id, hint):
        self.asked.append((space_id, scope, scope_id, blob_id, hint))
        if self.gate is not None:
            await self.gate.wait()
        return self.found


ADDR = "a" * 64
PIECE_REQ = {"blob": ADDR, "scope": "channel", "scope_id": CHANNEL, "hint": {"h": 1}}


class _Budget:
    def __init__(self, ok=True):
        self.ok = ok
        self.charged: list[int] = []

    def __call__(self, size):
        if self.ok:
            self.charged.append(size)
        return self.ok


def _holder(tmp_path, fed, finder=None):
    d = _direct(tmp_path, fed)
    d.attach_finder(finder or _Finder())
    return d


async def test_the_holder_sends_a_found_piece_in_binary_chunks(tmp_path):
    """The holder side: a piece found by the on-demand rules goes back as
    SPACE_MEDIA_BLOB chunks naming the piece and its proof — no file name
    (the file handler ignores them) — binary only (link → web address →
    relay, ``send_media_direct``), each chunk waiting for room on the link;
    charged before the find."""
    fed = _PieceFed(tmp_path, links={"reader"})
    finder = _Finder()
    d = _holder(tmp_path, fed, finder)
    budget = _Budget()
    assert d.serve_piece("reader", SPACE, PIECE_REQ, charge=budget)
    await d.drain()
    assert finder.asked == [(SPACE, "channel", CHANNEL, ADDR, {"h": 1})]
    assert budget.charged == [mod.PIECE_CHARGE_BYTES]
    assert b"".join(raw for _to, _p, raw in fed.chunks) == b"0123456789"
    for to, payload, _raw in fed.chunks:
        assert to == "reader" and "filename" not in payload
        assert payload["piece"] == {"blob": ADDR, "proof": "proof"}
    assert [p["chunk_index"] for _t, p, _r in fed.chunks] == [0, 1, 2]
    assert fed.room_waits == [mod.PIECE_ROOM_WAIT_S] * 3
    # I4: the relay leg may wait (paced, a 429 waited out) — within the
    # reader's idle time between chunks.
    assert fed.relay_waits == [mod.PIECE_RELAY_WAIT_S] * 3
    assert mod.PIECE_ROOM_WAIT_S < mod.PIECE_IDLE_S
    assert mod.PIECE_RELAY_WAIT_S < mod.PIECE_IDLE_S
    assert fed.fallthrough == [] and fed.declines == []


@pytest.mark.security
async def test_a_slow_drain_waits_for_room_once_per_piece(tmp_path, monkeypatch):
    """Fable round 3, I5: a reader that drains its link slowly makes the
    holder wait for room once per piece, not once per chunk."""
    monkeypatch.setattr(mod, "SLOW_CHUNK_S", 0.01)
    fed = _PieceFed(tmp_path, links={"reader"})
    fed.chunk_delay = 0.02
    d = _holder(tmp_path, fed)
    assert d.serve_piece("reader", SPACE, PIECE_REQ, charge=_Budget())
    await d.drain()
    assert len(fed.chunks) == 3
    assert fed.room_waits[0] == mod.PIECE_ROOM_WAIT_S
    assert fed.room_waits[1:] == [0.0, 0.0]


async def test_a_chunk_off_the_link_stops_the_room_waits(tmp_path):
    fed = _PieceFed(tmp_path, links={"reader"})
    fed.leg = "gfs_relay"
    d = _holder(tmp_path, fed)
    assert d.serve_piece("reader", SPACE, PIECE_REQ, charge=_Budget())
    await d.drain()
    assert fed.room_waits == [mod.PIECE_ROOM_WAIT_S, 0.0, 0.0]


@pytest.mark.security
async def test_a_piece_has_a_deadline_and_says_it_stopped(tmp_path, monkeypatch):
    """I5: a piece that takes longer than PIECE_SEND_MAX_S frees its slot —
    and the reader is told at once (I4), even right after another decline
    (the decline gap is for refusals that cost nothing)."""
    monkeypatch.setattr(mod, "PIECE_SEND_MAX_S", 0.05)
    fed = _PieceFed(tmp_path, links={"reader"})
    fed.chunk_delay = 0.03
    d = _holder(tmp_path, fed)
    d._declined_at["reader"] = mod.time.monotonic()
    assert d.serve_piece("reader", SPACE, PIECE_REQ, charge=_Budget())
    await d.drain()
    assert 0 < len(fed.chunks) < 3
    assert d._serving == {}
    assert fed.declines == [
        ("reader", {"space_id": SPACE, "piece": {"blob": ADDR, "declined": True}})
    ]


async def test_a_piece_no_path_takes_says_it_stopped(tmp_path):
    """I4: the relay stayed throttled (or nothing took a chunk): the reader
    is told, so it asks the next holder without backing this one off."""
    fed = _PieceFed(tmp_path, links={"reader"})
    fed.link_takes = 1
    d = _holder(tmp_path, fed)
    assert d.serve_piece("reader", SPACE, PIECE_REQ, charge=_Budget())
    await d.drain()
    assert fed.declines == [
        ("reader", {"space_id": SPACE, "piece": {"blob": ADDR, "declined": True}})
    ]


async def test_a_piece_stopped_after_some_chunks_asks_the_next_holder(
    tmp_path, _fast_pieces
):
    """I4: a decline after chunks is taken — the partial piece is dropped,
    the holder is not backed off, the next holder is asked."""
    blobs = (b"piece-zero-bytes", b"one")
    file_addr, addrs, proofs = _pieces(*blobs)
    fed = _PieceFed(
        tmp_path,
        links={HOST, AUTHOR},
        serve={(AUTHOR, addrs[0]): (blobs[0], proofs[0])},
    )
    d = _reader(tmp_path, fed)
    real = fed.send_event

    async def _partial_then_stop(*, to_instance_id, event_type, payload, space_id=None):
        if to_instance_id != HOST:
            return await real(
                to_instance_id=to_instance_id,
                event_type=event_type,
                payload=payload,
                space_id=space_id,
            )
        fed.sent.append((HOST, payload))

        async def _go():
            await d.on_piece_chunk(
                SimpleNamespace(
                    from_instance=HOST,
                    media_bytes=blobs[0][:4],
                    payload={
                        "space_id": SPACE,
                        mod.PIECE_FIELD: {"blob": addrs[0], "proof": proofs[0]},
                        "chunk_index": 0,
                        "chunk_count": 4,
                    },
                )
            )
            await d.on_piece_chunk(
                SimpleNamespace(
                    from_instance=HOST,
                    media_bytes=None,
                    payload={
                        "space_id": SPACE,
                        mod.PIECE_FIELD: {"blob": addrs[0], "declined": True},
                    },
                )
            )

        fed.tasks.add(asyncio.create_task(_go()))
        return _Result(ok=True)

    fed.send_event = _partial_then_stop
    got = await d.fetch_piece(
        _big_ref(file_addr), address=addrs[0], scope_id=CHANNEL, hint={}
    )
    assert got == blobs[0]
    assert [to for to, _p in fed.sent] == [HOST, AUTHOR]
    assert d._may_ask(HOST)


@pytest.mark.security
async def test_a_holder_that_just_declined_is_skipped_without_a_backoff(
    tmp_path, _fast_pieces
):
    """Fable round 3, I6: a holder sends at most one decline per
    DECLINE_GAP_S, so a second request within it would get no answer and
    back the holder off for 15 minutes. The reader skips a holder that
    declined within the gap instead — no request, no backoff."""
    blobs = (b"piece-zero-bytes", b"one")
    file_addr, addrs, proofs = _pieces(*blobs)
    fed = _PieceFed(
        tmp_path,
        links={HOST, AUTHOR},
        decline={HOST},
        serve={
            (AUTHOR, addrs[0]): (blobs[0], proofs[0]),
            (AUTHOR, addrs[1]): (blobs[1], proofs[1]),
        },
    )
    d = _reader(tmp_path, fed)
    ref = _big_ref(file_addr)
    assert await d.fetch_piece(ref, address=addrs[0], scope_id=CHANNEL, hint={})
    assert await d.fetch_piece(ref, address=addrs[1], scope_id=CHANNEL, hint={})
    assert [to for to, _p in fed.sent] == [HOST, AUTHOR, AUTHOR]
    assert d._may_ask(HOST)


@pytest.mark.security
async def test_a_silent_answer_right_after_a_decline_is_no_backoff(
    tmp_path, _fast_pieces
):
    """I6: the holder declined something else while our request was out —
    its silence is the decline gap, not a dead holder."""
    blobs = (b"piece-zero-bytes", b"one")
    file_addr, addrs, _proofs = _pieces(*blobs)
    fed = _PieceFed(tmp_path, links={HOST})
    d = _reader(tmp_path, fed)
    real = fed.send_event

    async def _decline_other(*, to_instance_id, event_type, payload, space_id=None):
        result = await real(
            to_instance_id=to_instance_id,
            event_type=event_type,
            payload=payload,
            space_id=space_id,
        )
        await d.on_piece_chunk(
            SimpleNamespace(
                from_instance=HOST,
                media_bytes=None,
                payload={"space_id": SPACE, "declined_files": ["sc-other"]},
            )
        )
        return result

    fed.send_event = _decline_other
    # Another fetch of ours waits on that holder too (a second space).
    d._file_waits[(HOST, "sc-other")] = asyncio.Event()
    got = await d.fetch_piece(
        _big_ref(file_addr), address=addrs[0], scope_id=CHANNEL, hint={}
    )
    assert got is None
    assert d._failed.get(HOST) is None


@pytest.mark.security
async def test_a_chunk_no_path_takes_stops_the_piece_never_json(tmp_path):
    """Decision B: when neither the link, the web address nor the relay
    takes a chunk, the send stops — a piece never goes as a JSON chunk."""
    fed = _PieceFed(tmp_path, links={"reader"})
    fed.link_takes = 1
    d = _holder(tmp_path, fed)
    assert d.serve_piece("reader", SPACE, PIECE_REQ, charge=_Budget())
    await d.drain()
    assert len(fed.chunks) == 1
    assert fed.fallthrough == []


async def test_a_piece_is_served_without_a_link(tmp_path):
    """Decision B (replaces M4): asked without a direct link, the piece is
    still found and sent — over the web address or the relay."""
    fed = _PieceFed(tmp_path, links=())
    fed.up = {"reader"}  # some path takes the chunks
    finder = _Finder()
    d = _holder(tmp_path, fed, finder)
    assert d.serve_piece("reader", SPACE, PIECE_REQ, charge=_Budget())
    await d.drain()
    assert finder.asked and fed.chunks


async def test_piece_chunks_fit_every_path(tmp_path):
    """N7: a chunk is at most HTTPS_CHUNK_BYTES, whatever the link
    negotiated, so the web address and the relay can take any chunk."""
    fed = _PieceFed(tmp_path, links={"reader"})
    fed.chunk_bytes = 4 * HTTPS_CHUNK_BYTES
    finder = _Finder(found=(b"x" * (2 * HTTPS_CHUNK_BYTES + 1), "proof"))
    d = _holder(tmp_path, fed, finder)
    assert d.serve_piece("reader", SPACE, PIECE_REQ, charge=_Budget())
    await d.drain()
    assert [len(raw) for _t, _p, raw in fed.chunks] == [
        HTTPS_CHUNK_BYTES,
        HTTPS_CHUNK_BYTES,
        1,
    ]


@pytest.mark.security
async def test_a_made_up_piece_is_charged_and_declined(tmp_path):
    """Fable I2: every find is paid for before it runs, found or not; a
    miss is declined (M1) so the reader asks the next holder at once."""
    fed = _PieceFed(tmp_path, links={"reader"})
    finder = _Finder(found=None)
    d = _holder(tmp_path, fed, finder)
    budget = _Budget()
    assert d.serve_piece("reader", SPACE, PIECE_REQ, charge=budget)
    await d.drain()
    assert budget.charged == [mod.PIECE_CHARGE_BYTES]
    assert fed.chunks == []
    assert fed.declines == [
        ("reader", {"space_id": SPACE, "piece": {"blob": ADDR, "declined": True}})
    ]


@pytest.mark.security
async def test_over_the_budget_nothing_is_looked_for(tmp_path):
    fed = _PieceFed(tmp_path, links={"reader"})
    finder = _Finder()
    d = _holder(tmp_path, fed, finder)
    assert not d.serve_piece("reader", SPACE, PIECE_REQ, charge=_Budget(ok=False))
    await d.drain()
    assert finder.asked == [] and fed.chunks == []
    assert [pl["piece"]["declined"] for _to, pl in fed.declines] == [True]


@pytest.mark.security
async def test_finds_are_bounded_per_requester_and_in_all(tmp_path):
    """Fable I2 / N5: two finds / sends per requester at a time (a reader
    fetches in two spaces at once), four in all — past either a request is
    declined before any work (nothing charged)."""
    fed = _PieceFed(tmp_path, links={"r1", "r2", "r3"})
    finder = _Finder()
    finder.gate = asyncio.Event()
    d = _holder(tmp_path, fed, finder)
    budget = _Budget()
    assert d.serve_piece("r1", SPACE, PIECE_REQ, charge=budget)
    assert d.serve_piece("r1", SPACE, PIECE_REQ, charge=budget)
    assert not d.serve_piece("r1", SPACE, PIECE_REQ, charge=budget)
    assert d.serve_piece("r2", SPACE, PIECE_REQ, charge=budget)
    assert d.serve_piece("r2", SPACE, PIECE_REQ, charge=budget)
    assert not d.serve_piece("r3", SPACE, PIECE_REQ, charge=budget)
    await asyncio.sleep(0)
    assert len(finder.asked) == 4 and len(budget.charged) == 4
    finder.gate.set()
    await d.drain()
    assert sorted(to for to, _pl in fed.declines) == ["r1", "r3"]
    # Slots are free again once the sends are done.
    assert d.serve_piece("r3", SPACE, PIECE_REQ, charge=budget)
    await d.drain()


@pytest.mark.security
async def test_declines_are_bounded_per_requester(tmp_path):
    """N5: at most one decline per requester per DECLINE_GAP_S — a flood of
    refused requests never costs a send each."""
    fed = _PieceFed(tmp_path, links={"r1"})
    d = _holder(tmp_path, fed)
    for _ in range(20):
        assert not d.serve_piece("r1", SPACE, PIECE_REQ, charge=_Budget(ok=False))
    await d.drain()
    assert len(fed.declines) == 1


@pytest.mark.security
async def test_misses_are_capped_per_requester(tmp_path):
    """Decision A: pieces this household does not hold (made-up hints) are
    paid for and capped — past MAX_PIECE_MISSES nothing more is looked for."""
    fed = _PieceFed(tmp_path, links={"r1"})
    finder = _Finder(found=None)
    d = _holder(tmp_path, fed, finder)
    budget = _Budget()
    for _ in range(mod.MAX_PIECE_MISSES + 5):
        d.serve_piece("r1", SPACE, PIECE_REQ, charge=budget)
        await d.drain()
    assert len(finder.asked) == mod.MAX_PIECE_MISSES
    assert len(budget.charged) == mod.MAX_PIECE_MISSES


async def test_a_declined_piece_asks_the_next_holder_without_a_backoff(
    tmp_path, _fast_pieces
):
    """M1: a holder that declines (busy, budget, not held) is not taken for
    a dead one — no wait, no backoff; the next holder delivers."""
    blobs = (b"piece-zero-bytes", b"one")
    file_addr, addrs, proofs = _pieces(*blobs)
    fed = _PieceFed(
        tmp_path,
        links={HOST, AUTHOR},
        decline={HOST},
        serve={(AUTHOR, addrs[0]): (blobs[0], proofs[0])},
    )
    d = _reader(tmp_path, fed)
    got = await d.fetch_piece(
        _big_ref(file_addr), address=addrs[0], scope_id=CHANNEL, hint={}
    )
    assert got == blobs[0]
    assert [to for to, _p in fed.sent] == [HOST, AUTHOR]
    assert d._may_ask(HOST)


def test_a_piece_costs_a_whole_piece():
    """Fable I2: what a piece request costs before any work — a made-up
    hint costs as much as a real piece."""
    assert mod.PIECE_CHARGE_BYTES == PIECE_BYTES


async def test_a_malformed_piece_request_finds_nothing(tmp_path):
    class _Never:
        async def find_piece_for_member(self, *a):
            raise AssertionError("never asked")

    fed = _PieceFed(tmp_path, links={"reader"})
    d = _direct(tmp_path, fed)
    d.attach_finder(_Never())
    assert await d.find_piece(SPACE, {"blob": "x", "scope": "channel"}) is None
    assert await d.find_piece(SPACE, "piece") is None
    budget = _Budget()
    assert not d.serve_piece("reader", SPACE, {"blob": "x"}, charge=budget)
    assert not d.serve_piece("reader", SPACE, "piece", charge=budget)
    assert budget.charged == []


async def test_a_holder_without_a_link_gets_the_short_wait(tmp_path, monkeypatch):
    """Decision B: without a link an offline holder reached through the
    relay (which accepts everything) costs the short wait, not 120 s."""
    monkeypatch.setattr(mod, "DIRECT_FILE_WAIT_S", 5.0)
    monkeypatch.setattr(mod, "DIRECT_FILE_UNLINKED_WAIT_S", 0.05)
    fed = _Fed(tmp_path, links=(), delivers={AUTHOR})
    started = asyncio.get_running_loop().time()
    assert await _direct(tmp_path, fed).fetch(_ref())
    assert asyncio.get_running_loop().time() - started < 2.0
    assert [to for to, _p in fed.sent] == [HOST, AUTHOR]


async def test_a_request_goes_the_way_its_holder_is_reached(tmp_path, monkeypatch):
    """v_98 (final review I2): the request and a decline go through
    ``send_with_mesh_fallback`` — direct with a row, routed (or one hop over
    the link just dialled) to a member we hold no row for — never a bare
    ``send_event`` that a rowless holder can't take."""
    fed = _Fed(tmp_path, links={HOST}, delivers={HOST})
    plain = []

    async def no_plain_send(**kw):
        plain.append(kw)
        raise AssertionError("send_event to a holder")

    monkeypatch.setattr(fed, "send_event", no_plain_send, raising=False)
    routed = []

    async def via_mesh_fallback(*, to_instance_id, event_type, payload, space_id=None):
        routed.append(to_instance_id)
        if to_instance_id in fed.delivers:
            (tmp_path / payload["files"][0]["name"]).write_bytes(b"pic")
        return _Result(True)

    monkeypatch.setattr(
        fed, "send_with_mesh_fallback", via_mesh_fallback, raising=False
    )
    assert await _direct(tmp_path, fed).fetch(_ref())
    assert routed == [HOST] and plain == []
