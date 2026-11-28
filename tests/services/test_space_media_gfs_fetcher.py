"""The reader side of the GFS space media cache
(:mod:`socialhome.services.space_media_gfs_fetcher`)."""

from __future__ import annotations

import asyncio
import hashlib
import logging
import os
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta

from socialhome.crypto import ed25519_public_key
from socialhome.domain import space_media_sync as sync_mod
from socialhome.domain.federation import InstanceSource
from socialhome.domain.federation_capabilities import FederationCapability
from socialhome.domain.file_hashes import (
    FileHash,
    sha256_hex,
    space_content_media_name,
)
from socialhome.domain.gfs_space_media import (
    PIECE_BYTES,
    piece_address,
    pieced_file_address,
    space_media_address,
)
from socialhome.domain.space import SpaceFeatures, SpaceRole, SpaceType
from socialhome.domain.space_media_ref import SpaceMediaRef, space_page_media_name
from socialhome.domain.space_media_sync import SyncHint, SyncSource
from socialhome.services import space_media_gfs_fetcher as fetch_mod
from socialhome.services.inbound_media_store import (
    gfs_space_media_name,
    space_direct_media_name,
)
from socialhome.services.space_media_gfs_fetcher import SpaceMediaGfsFetcher
from socialhome.space_media_hint import open_space_media_hint, parse_hint_wire
from socialhome.space_media_seal import (
    SPACE_MEDIA_SUITE_AESGCM256_PADDED,
    derive_space_media_key,
    piece_aad_name,
    seal_space_media,
)

SPACE = "sp-1"
KEY = derive_space_media_key(bytes(range(32)))
SUITE = SPACE_MEDIA_SUITE_AESGCM256_PADDED
ITEM = "post-1"
ORIGIN = "peer-a"


def _blob(
    name: str,
    data: bytes,
    *,
    epoch: int = 2,
    key: bytes = KEY,
    item_id: str = ITEM,
    origin: str = ORIGIN,
) -> bytes:
    return seal_space_media(
        media_key=key,
        space_id=SPACE,
        epoch=epoch,
        item_id=item_id,
        origin=origin,
        filename=name,
        data=data,
    )


CHANNEL_ID = "c" * 32


def _L(
    name: str, origin: str = ORIGIN, space_id: str = SPACE, item_id: str = ITEM
) -> str:
    """This household's name for *name* of *item_id* as delivered by *origin*."""
    return gfs_space_media_name(space_id, origin, item_id, name)


def _addr(blob: bytes, scope: str = "channel", scope_id: str = CHANNEL_ID) -> str:
    """The blob's scope-bound GFS address (sm1)."""
    return space_media_address(scope, scope_id, blob)


def _wire(
    name: str,
    blob: bytes,
    *,
    epoch: int = 2,
    suite: str = SUITE,
    scope: str = "channel",
    blob_id: str | None = None,
) -> dict:
    scope_id = SPACE if scope == "space" else CHANNEL_ID
    return {
        name: {
            "blob_id": blob_id or _addr(blob, scope, scope_id),
            "suite": suite,
            "epoch": epoch,
            "size": len(blob),
            "scope": scope,
            "addr_suite": "sm1",
        }
    }


async def _recv(
    f,
    space_id,
    raw,
    urls,
    *,
    item_id: str = ITEM,
    origin: str = ORIGIN,
    prefetch: bool = True,
    hint: SyncHint | None = None,
):
    """As an inbound handler does it: localize the item (before it is
    saved), then keep its rows. Returns the kept rows."""
    loc = await f.localize(space_id, raw, urls, item_id=item_id, origin=origin)
    return await f.keep(loc, prefetch=prefetch, hint=hint)


class _Refs:
    """The repo's rules: keyed by local name; only the same item moves a
    row to a newer epoch."""

    def __init__(self):
        self.rows: dict[str, SpaceMediaRef] = {}

    async def save_many(self, refs):
        for r in refs:
            held = self.rows.get(r.local_name)
            if held is None or (
                held.item_id == r.item_id
                and held.space_id == r.space_id
                and r.epoch > held.epoch
            ):
                self.rows[r.local_name] = r

    async def get(self, local_name):
        return self.rows.get(local_name)

    async def list_for_item(self, space_id, item_id):
        return [
            r
            for r in self.rows.values()
            if r.space_id == space_id and r.item_id == item_id
        ]

    async def list_for_space(self, space_id):
        return [r for r in self.rows.values() if r.space_id == space_id]

    async def list_space_ids(self):
        return sorted({r.space_id for r in self.rows.values()})

    async def mark_viewed(self, local_name):
        row = self.rows.get(local_name)
        if row is not None:
            self.rows[local_name] = replace(row, viewed_at="2026-11-28 12:00:00")


class _Storage:
    """The household's storage settings (StorageQuotaService)."""

    def __init__(self, per_space=2 * 1024**3, total=8 * 1024**3, free=None):
        self.space_sync_bytes = per_space
        self.space_sync_total_bytes = total
        self.free = free
        self.stored: list[int] = []
        self.freed: list[int] = []

    async def free_for_sync(self):
        return self.free

    def note_stored(self, size):
        self.stored.append(size)
        if self.free is not None:
            self.free -= size

    def note_freed(self, size):
        self.freed.append(size)
        if self.free is not None:
            self.free += size


class _Crypto:
    def __init__(self, epochs=(2,)):
        self.epochs = epochs

    async def media_key(self, space_id, *, epoch=None):
        if space_id != SPACE or (epoch is not None and epoch not in self.epochs):
            return None
        return (epoch if epoch is not None else self.epochs[-1]), KEY


class _Gfs:
    def __init__(self, blobs: dict[str, bytes], *, delay: float = 0.0, known_urls=None):
        self.blobs = blobs
        self.delay = delay
        #: Base URLs this household holds a connection to (``None``: any).
        self.known_urls = known_urls
        self.fetches: list[tuple[str, str]] = []

    async def connection_for_url(self, url):
        if self.known_urls is not None and url not in self.known_urls:
            return None
        return _Conn("relay-" + url, url)

    async def space_media_on_demand_wait(self, conn):
        return None  # a GFS before v_83: proves no on-demand

    async def fetch_space_media(self, conn, blob_id, *, max_bytes, timeout_s):
        base_url = conn.inbox_url
        self.fetches.append((base_url, blob_id))
        if self.delay:
            await asyncio.sleep(self.delay)
        blob = self.blobs.get(base_url + "|" + blob_id) or self.blobs.get(blob_id)
        if blob is None or len(blob) > max_bytes:
            return None
        return blob


@dataclass
class _Conn:
    id: str
    inbox_url: str


class _GfsRepo:
    def __init__(self, conns=()):
        self.conns = list(conns)

    async def list_active(self):
        return self.conns


@dataclass
class _Inst:
    id: str
    source: InstanceSource
    relay_via: str | None = None


class _FedRepo:
    def __init__(self, insts=()):
        self.insts = {i.id: i for i in insts}

    async def list_member_instance_ids(self, space_id):
        return list(self.insts)

    async def get_instance(self, iid):
        return self.insts.get(iid)


HOST = _Inst("a", InstanceSource.SPACE_SESSION, relay_via="https://g1.example")


@dataclass
class _Seat:
    user_id: str
    role: SpaceRole


V92 = FederationCapability.MIN_FOR_SPACE_MEDIA_WANTED
SPACE_HOST = "host-h"


@dataclass
class _Space:
    id: str
    owner_instance_id: str
    space_type: SpaceType = SpaceType.PRIVATE
    features: SpaceFeatures = field(default_factory=SpaceFeatures)
    identity_public_key: str = ""


class _Spaces:
    """The reader's own channel id of a private space, and its seat: a
    follower household by default (v_92: only a follower asks its GFS).
    ``gfs``: a GFS space (v_97 — global): its files come from the GFS cache
    for everyone."""

    def __init__(
        self,
        channel_id: str | None = CHANNEL_ID,
        *,
        member: bool = False,
        gfs: bool = False,
    ):
        self.channel_id = channel_id
        self.role = SpaceRole.MEMBER if member else SpaceRole.SUBSCRIBER
        self.gfs = gfs

    async def get(self, space_id):
        kind = SpaceType.GLOBAL if self.gfs else SpaceType.PRIVATE
        return _Space(space_id, SPACE_HOST, space_type=kind)

    async def get_gfs_channel(self, space_id):
        return (self.channel_id, "pk") if self.channel_id else None

    async def list_local_member_user_ids(self, space_id):
        return ["u-me"]

    async def list_members(self, space_id):
        return [_Seat("u-me", self.role)]


class _Fed:
    """``space_member_supports`` over fixed household versions."""

    def __init__(self, versions, *, direct: bool = False, own: str = "me"):
        self.versions = dict(versions)
        #: This household's own id (``SPACE_HOST``: it owns the space).
        self.own_instance_id = own
        #: This household reaches the host other than through a GFS (P10).
        self.direct = direct

    async def reaches_host_directly(self, space_id):
        return self.direct

    async def space_member_supports(self, instance_id, *, min_version):
        return self.versions.get(instance_id, 0) >= min_version


def _fetcher(
    tmp_path,
    gfs,
    *,
    conns=(),
    insts=(HOST,),
    channel_id=CHANNEL_ID,
    member=False,
    host_version=V92,
    direct=None,
    gfs_space=False,
    host=False,
):
    f = SpaceMediaGfsFetcher(
        refs_repo=_Refs(),
        space_crypto=_Crypto(),
        gfs_service=gfs,
        gfs_repo=_GfsRepo(conns),
        federation_repo=_FedRepo(insts),
        space_repo=_Spaces(channel_id, member=member, gfs=gfs_space),
        # By default a member reaches the host directly and a follower only
        # through its GFS — the path, not the role, decides (P10).
        federation=_Fed(
            {SPACE_HOST: host_version},
            direct=member if direct is None else direct,
            own=SPACE_HOST if host else "me",
        ),
        media_dir=tmp_path,
    )
    f.attach_storage(_Storage())
    return f


async def test_receive_stores_the_items_own_refs(tmp_path):
    blob = _blob("a.webp", b"x")
    f = _fetcher(tmp_path, _Gfs({}))
    refs = await _recv(
        f,
        SPACE,
        {**_wire("a.webp", blob), **_wire("b.webp", blob)},
        ["api/media/a.webp", "api/media/b.webp"],
        prefetch=False,
    )
    assert {r.filename for r in refs} == {"a.webp", "b.webp"}
    assert {r.local_name for r in refs} == {_L("a.webp"), _L("b.webp")}
    assert (await f._refs.get(_L("a.webp"))).blob_id == _addr(blob)


async def test_receive_ignores_refs_for_files_the_item_does_not_show(tmp_path):
    blob = _blob("a.webp", b"x")
    f = _fetcher(tmp_path, _Gfs({}))
    refs = await _recv(
        f, SPACE, _wire("secret.webp", blob), ["api/media/a.webp"], prefetch=False
    )
    assert refs == []
    assert await _recv(f, SPACE, None, ["api/media/a.webp"]) == []


async def test_prefetch_writes_the_picture_byte_identical(tmp_path):
    data = os.urandom(70_000)
    blob = _blob("a.webp", data)
    gfs = _Gfs({_addr(blob): blob})
    f = _fetcher(tmp_path, gfs)
    await _recv(f, SPACE, _wire("a.webp", blob), ["api/media/a.webp"])
    await asyncio.wait_for(f.drain(), timeout=5)
    assert (tmp_path / _L("a.webp")).read_bytes() == data
    # From the GFS the link-joined pair relays through.
    assert gfs.fetches[0] == ("https://g1.example", _addr(blob))
    assert not any(p.name.startswith(".") for p in tmp_path.iterdir() if p.is_file())


async def test_an_old_posts_files_wait_for_a_view(tmp_path):
    """Owner 2026-11-28: a catch-up post older than the live window keeps
    its files on view only."""
    blob = _blob("v.mp4", b"x")
    gfs = _Gfs({_addr(blob): blob})
    f = _fetcher(tmp_path, gfs)
    old = SyncHint(SyncSource.POST, created_at=datetime.now(UTC) - timedelta(days=30))
    await _recv(f, SPACE, _wire("v.mp4", blob), ["api/media/v.mp4"], hint=old)
    await asyncio.wait_for(f.drain(), timeout=5)
    assert gfs.fetches == []
    assert await f.ensure_local(_L("v.mp4")) is True
    assert (tmp_path / _L("v.mp4")).read_bytes() == b"x"


async def test_ensure_local_without_a_ref_or_with_a_file(tmp_path):
    f = _fetcher(tmp_path, _Gfs({}))
    assert await f.ensure_local("nope.webp") is False
    (tmp_path / _L("here.webp")).write_bytes(b"h")
    blob = _blob("here.webp", b"other")
    await _recv(
        f, SPACE, _wire("here.webp", blob), ["api/media/here.webp"], prefetch=False
    )
    assert await f.ensure_local(_L("here.webp")) is True
    assert (tmp_path / _L("here.webp")).read_bytes() == b"h"  # write-once
    assert await f.ensure_local("../etc") is False


async def test_a_view_of_a_direct_file_still_on_its_way_is_quiet(tmp_path, caplog):
    """A file another household pushes (``sd-`` / a local name) and that has
    not arrived yet is routine for a viewer — never a GFS fetch, never a
    WARNING (the media route asks on every 404)."""
    f = _fetcher(tmp_path, _Gfs({}))
    with caplog.at_level("WARNING"):
        assert await f.ensure_local("sd-" + "a" * 40 + ".webp") is False
        assert await f.ensure_local("nope.webp") is False
    assert caplog.text == ""


async def test_concurrent_views_coalesce_into_one_fetch(tmp_path):
    data = b"pic" * 100
    blob = _blob("a.webp", data)
    gfs = _Gfs({_addr(blob): blob}, delay=0.1)
    f = _fetcher(tmp_path, gfs)
    await _recv(f, SPACE, _wire("a.webp", blob), ["api/media/a.webp"], prefetch=False)
    results = await asyncio.gather(*(f.ensure_local(_L("a.webp")) for _ in range(5)))
    assert results == [True] * 5
    assert len(gfs.fetches) == 1


async def test_a_slow_gfs_times_out(tmp_path, monkeypatch):
    blob = _blob("a.webp", b"x")
    gfs = _Gfs({_addr(blob): blob}, delay=1.0)
    f = _fetcher(tmp_path, gfs)
    await _recv(f, SPACE, _wire("a.webp", blob), ["api/media/a.webp"], prefetch=False)
    assert await f.ensure_local(_L("a.webp"), timeout_s=0.05) is False
    await f.stop()


async def test_bad_hash_is_refused(tmp_path, caplog):
    blob = _blob("a.webp", b"x")
    other = _blob("a.webp", b"y")
    gfs = _Gfs({_addr(blob): other})
    f = _fetcher(tmp_path, gfs)
    await _recv(f, SPACE, _wire("a.webp", blob), ["api/media/a.webp"], prefetch=False)
    with caplog.at_level(logging.WARNING):
        assert await f.ensure_local(_L("a.webp")) is False
    assert "address" in caplog.text
    assert not (tmp_path / _L("a.webp")).exists()


async def test_a_blob_sealed_for_another_file_is_refused(tmp_path, caplog):
    """Right hash, wrong AAD (sealed for another file name): decrypt fails."""
    blob = _blob("other.webp", b"x")
    gfs = _Gfs({_addr(blob): blob})
    f = _fetcher(tmp_path, gfs)
    await _recv(f, SPACE, _wire("a.webp", blob), ["api/media/a.webp"], prefetch=False)
    with caplog.at_level(logging.WARNING):
        assert await f.ensure_local(_L("a.webp")) is False
    assert "decrypt" in caplog.text
    assert not (tmp_path / _L("a.webp")).exists()


async def test_unknown_suite_is_refused(tmp_path, caplog):
    blob = _blob("a.webp", b"x")
    f = _fetcher(tmp_path, _Gfs({_addr(blob): blob}))
    # A stored row with a suite this build lacks (written by a newer build).
    await f._refs.save_many(
        [
            SpaceMediaRef(
                filename="a.webp",
                local_name=_L("a.webp"),
                item_id=ITEM,
                origin=ORIGIN,
                space_id=SPACE,
                blob_id=_addr(blob),
                suite="future-suite",
                epoch=2,
                size=len(blob),
                scope="channel",
                addr_suite="sm1",
            )
        ]
    )
    with caplog.at_level(logging.WARNING):
        assert await f.ensure_local(_L("a.webp")) is False
    assert "suite" in caplog.text


async def test_no_epoch_key_is_refused(tmp_path, caplog):
    blob = _blob("a.webp", b"x", epoch=7)
    f = _fetcher(tmp_path, _Gfs({_addr(blob): blob}))
    await _recv(
        f, SPACE, _wire("a.webp", blob, epoch=7), ["api/media/a.webp"], prefetch=False
    )
    with caplog.at_level(logging.WARNING):
        assert await f.ensure_local(_L("a.webp")) is False
    assert "key" in caplog.text


async def test_falls_back_to_this_households_own_gfs_connections(tmp_path):
    """A follower reads through the GFS it is connected to."""
    blob = _blob("a.webp", b"x")
    gfs = _Gfs({"https://g2.example|" + _addr(blob): blob})
    f = _fetcher(tmp_path, gfs, conns=[_Conn("g2", "https://g2.example")], insts=())
    await _recv(f, SPACE, _wire("a.webp", blob), ["api/media/a.webp"], prefetch=False)
    assert await f.ensure_local(_L("a.webp")) is True
    assert [u for u, _ in gfs.fetches] == ["https://g2.example"]


async def test_a_miss_everywhere_is_false(tmp_path):
    blob = _blob("a.webp", b"x")
    gfs = _Gfs({})
    f = _fetcher(tmp_path, gfs, conns=[_Conn("g2", "https://g2.example")])
    await _recv(f, SPACE, _wire("a.webp", blob), ["api/media/a.webp"], prefetch=False)
    assert await f.ensure_local(_L("a.webp")) is False
    assert [u for u, _ in gfs.fetches] == ["https://g1.example", "https://g2.example"]


async def test_prefetch_backlog_is_bounded(tmp_path, monkeypatch):
    monkeypatch.setattr(fetch_mod, "MAX_PREFETCH_PENDING", 1)
    blob = _blob("a.webp", b"x")
    blob2 = _blob("b.webp", b"y")
    gfs = _Gfs({_addr(blob): blob, _addr(blob2): blob2}, delay=0.05)
    f = _fetcher(tmp_path, gfs)
    await _recv(
        f,
        SPACE,
        {**_wire("a.webp", blob), **_wire("b.webp", blob2)},
        ["api/media/a.webp", "api/media/b.webp"],
    )
    await asyncio.wait_for(f.drain(), timeout=5)
    assert len(gfs.fetches) == 1  # the other waits for a view


async def test_a_fetch_is_logged_with_its_gfs(tmp_path, caplog):
    """One INFO line per file fetched from a GFS — what an operator (and the
    federation demo) reads to see the cache served it. Names the file, the
    blob address and the GFS; never a key."""
    blob = _blob("a.webp", b"x")
    f = _fetcher(tmp_path, _Gfs({_addr(blob): blob}))
    await _recv(f, SPACE, _wire("a.webp", blob), ["api/media/a.webp"], prefetch=False)
    with caplog.at_level(logging.INFO):
        assert await f.ensure_local(_L("a.webp")) is True
    line = next(r.getMessage() for r in caplog.records if "fetched" in r.getMessage())
    assert "a.webp" in line and _addr(blob)[:12] in line
    assert "https://g1.example" in line


class _LateGfs(_Gfs):
    """Holds the blob only from the *n*-th fetch on — the upload lands
    after the item that names it (federation demo, gfs-space-post)."""

    def __init__(self, blobs, *, from_call: int):
        super().__init__(blobs)
        self.from_call = from_call

    async def fetch_space_media(self, conn, blob_id, *, max_bytes, timeout_s):
        self.fetches.append((conn.inbox_url, blob_id))
        if len(self.fetches) < self.from_call:
            return None
        return self.blobs.get(blob_id)


async def test_a_prefetch_that_misses_retries_with_backoff(tmp_path, monkeypatch):
    monkeypatch.setattr(fetch_mod, "PREFETCH_RETRY_DELAYS_S", (0.0, 0.0))
    data = b"late picture"
    blob = _blob("a.webp", data)
    gfs = _LateGfs({_addr(blob): blob}, from_call=3)
    f = _fetcher(tmp_path, gfs, insts=())
    f._gfs_repo.conns = [_Conn("g1", "https://g1.example")]
    await _recv(f, SPACE, _wire("a.webp", blob), ["api/media/a.webp"])
    await asyncio.wait_for(f.drain(), timeout=5)
    assert (tmp_path / _L("a.webp")).read_bytes() == data
    assert len(gfs.fetches) == 3


async def test_prefetch_retries_are_bounded(tmp_path, monkeypatch):
    monkeypatch.setattr(fetch_mod, "PREFETCH_RETRY_DELAYS_S", (0.0, 0.0))
    blob = _blob("a.webp", b"x")
    gfs = _LateGfs({_addr(blob): blob}, from_call=99)
    f = _fetcher(tmp_path, gfs, insts=())
    f._gfs_repo.conns = [_Conn("g1", "https://g1.example")]
    await _recv(f, SPACE, _wire("a.webp", blob), ["api/media/a.webp"])
    await asyncio.wait_for(f.drain(), timeout=5)
    assert len(gfs.fetches) == 3  # the first try + two retries
    assert not (tmp_path / _L("a.webp")).exists()


async def test_a_refused_blob_is_not_retried(tmp_path, monkeypatch):
    monkeypatch.setattr(fetch_mod, "PREFETCH_RETRY_DELAYS_S", (0.0, 0.0))
    blob = _blob("a.webp", b"x")
    gfs = _Gfs({_addr(blob): _blob("a.webp", b"other")})
    f = _fetcher(tmp_path, gfs, insts=())
    f._gfs_repo.conns = [_Conn("g1", "https://g1.example")]
    await _recv(f, SPACE, _wire("a.webp", blob), ["api/media/a.webp"])
    await asyncio.wait_for(f.drain(), timeout=5)
    assert len(gfs.fetches) == 1


async def test_a_blob_at_another_scopes_address_is_refused(tmp_path, caplog):
    """The reader re-derives the address with its own channel id. A blob
    whose bytes hash right but that sits at another channel's address is
    refused."""
    blob = _blob("a.webp", b"x")
    other = _addr(blob, "channel", "d" * 32)
    gfs = _Gfs({other: blob})
    f = _fetcher(tmp_path, gfs)
    await _recv(
        f,
        SPACE,
        _wire("a.webp", blob, blob_id=other),
        ["api/media/a.webp"],
        prefetch=False,
    )
    with caplog.at_level(logging.WARNING):
        assert await f.ensure_local(_L("a.webp")) is False
    assert "address" in caplog.text
    assert not (tmp_path / _L("a.webp")).exists()


async def test_a_channel_blob_is_checked_with_the_readers_own_channel_id(tmp_path):
    data = b"private picture"
    blob = _blob("a.webp", data)
    gfs = _Gfs({_addr(blob, "channel", CHANNEL_ID): blob})
    f = _fetcher(tmp_path, gfs, channel_id=CHANNEL_ID)
    await _recv(
        f,
        SPACE,
        _wire("a.webp", blob, scope="channel"),
        ["api/media/a.webp"],
        prefetch=False,
    )
    assert await f.ensure_local(_L("a.webp")) is True
    assert (tmp_path / _L("a.webp")).read_bytes() == data


async def test_a_channel_blob_without_a_channel_here_is_refused(tmp_path, caplog):
    blob = _blob("a.webp", b"x")
    gfs = _Gfs({_addr(blob, "channel", CHANNEL_ID): blob})
    f = _fetcher(tmp_path, gfs, channel_id=None)
    await _recv(
        f,
        SPACE,
        _wire("a.webp", blob, scope="channel"),
        ["api/media/a.webp"],
        prefetch=False,
    )
    with caplog.at_level(logging.WARNING):
        assert await f.ensure_local(_L("a.webp")) is False
    assert gfs.fetches == []


async def test_a_descriptor_never_names_a_reserved_file(tmp_path):
    """#1309 review B: a ``gm-`` (moment media) or ``dm-`` (chat) name is
    another receiving path's; a descriptor naming one is dropped even when
    the item lists it, so a GFS blob can never land there."""
    blob = _blob("gm-x.webp", b"x")
    f = _fetcher(tmp_path, _Gfs({_addr(blob): blob}))
    refs = await _recv(
        f, SPACE, _wire("gm-x.webp", blob), ["api/media/gm-x.webp"], prefetch=False
    )
    assert refs == []
    assert await f._refs.get(_L("gm-x.webp")) is None


async def test_a_stored_row_for_a_reserved_name_is_never_fetched(tmp_path):
    blob = _blob("dm-x.webp", b"x")
    gfs = _Gfs({_addr(blob): blob})
    f = _fetcher(tmp_path, gfs)
    await f._refs.save_many(
        [
            SpaceMediaRef(
                filename="dm-x.webp",
                local_name="dm-x.webp",
                item_id=ITEM,
                origin=ORIGIN,
                space_id=SPACE,
                blob_id=_addr(blob),
                suite=SUITE,
                epoch=2,
                size=len(blob),
                scope="channel",
                addr_suite="sm1",
            )
        ]
    )
    assert await f.ensure_local("dm-x.webp") is False
    assert gfs.fetches == []
    assert not (tmp_path / "dm-x.webp").exists()


async def test_a_relay_via_url_without_a_connection_here_is_never_fetched(tmp_path):
    """#1309 review E: a fetch rides only a connection this household
    holds (the cookie-less, address-pinned session) — never a raw URL a
    peer row names."""
    blob = _blob("a.webp", b"x")
    gfs = _Gfs({_addr(blob): blob}, known_urls=set())
    f = _fetcher(tmp_path, gfs)
    await _recv(f, SPACE, _wire("a.webp", blob), ["api/media/a.webp"], prefetch=False)
    assert await f.ensure_local(_L("a.webp")) is False
    assert gfs.fetches == []


# ── Bounded work for a reader (#1309 review G) ───────────────────────────


async def test_a_miss_on_view_is_remembered_for_a_while(tmp_path, monkeypatch):
    """A file no GFS holds isn't asked for again on every view (up to four
    GFSs each time) — for MISS_TTL_S."""
    clock = [1000.0]
    monkeypatch.setattr(fetch_mod, "_monotonic", lambda: clock[0])
    blob = _blob("a.webp", b"x")
    gfs = _Gfs({})
    f = _fetcher(tmp_path, gfs)
    await _recv(f, SPACE, _wire("a.webp", blob), ["api/media/a.webp"], prefetch=False)
    assert await f.ensure_local(_L("a.webp")) is False
    asked = len(gfs.fetches)
    assert asked >= 1
    assert await f.ensure_local(_L("a.webp")) is False
    assert len(gfs.fetches) == asked  # remembered: no GFS asked
    clock[0] += fetch_mod.MISS_TTL_S
    gfs.blobs[_addr(blob)] = blob
    assert await f.ensure_local(_L("a.webp")) is True


async def test_one_space_cannot_fill_the_prefetch_queue(tmp_path, monkeypatch):
    monkeypatch.setattr(fetch_mod, "MAX_PREFETCH_PER_SPACE", 1)
    monkeypatch.setattr(fetch_mod, "PREFETCH_RETRY_DELAYS_S", ())
    blobs = {name: _blob(name, name.encode()) for name in ("a.webp", "b.webp")}
    gfs = _Gfs({_addr(b): b for b in blobs.values()}, delay=0.05)
    f = _fetcher(tmp_path, gfs)
    wire = {}
    for name, b in blobs.items():
        wire.update(_wire(name, b))
    await _recv(f, SPACE, wire, ["api/media/a.webp", "api/media/b.webp"])
    await asyncio.wait_for(f.drain(), timeout=5)
    assert len(gfs.fetches) == 1  # the other waits for a view


async def test_fetches_run_under_a_global_cap(tmp_path, monkeypatch):
    monkeypatch.setattr(fetch_mod, "MAX_CONCURRENT_FETCHES", 1)
    inflight = 0
    peak = 0
    blobs = {name: _blob(name, name.encode()) for name in ("a.webp", "b.webp")}

    class _Counting(_Gfs):
        async def fetch_space_media(self, conn, blob_id, *, max_bytes, timeout_s):
            nonlocal inflight, peak
            inflight += 1
            peak = max(peak, inflight)
            await asyncio.sleep(0.05)
            inflight -= 1
            return await super().fetch_space_media(
                conn, blob_id, max_bytes=max_bytes, timeout_s=timeout_s
            )

    f = _fetcher(tmp_path, _Counting({_addr(b): b for b in blobs.values()}))
    wire = {}
    for name, b in blobs.items():
        wire.update(_wire(name, b))
    await _recv(
        f, SPACE, wire, ["api/media/a.webp", "api/media/b.webp"], prefetch=False
    )
    assert await asyncio.gather(
        f.ensure_local(_L("a.webp")), f.ensure_local(_L("b.webp"))
    ) == [
        True,
        True,
    ]
    assert peak == 1


# ── #1309 re-review 1: a file's name is the reader's, never first-claim ──


async def test_a_member_naming_another_items_file_only_gets_its_own_copy(tmp_path):
    """Regression (#1309 re-review 1): member M learned A's file name F and
    sent its own item naming F with a blob M sealed itself. Under the old
    write-once-by-name rule, whichever descriptor came first took F for
    every item, so A's post could show M's picture. Now each household's F
    lands under the reader's own name for (space, that household, F): A's
    post shows A's bytes, M's item shows M's, in either order."""
    a_blob = _blob("a.webp", b"A's picture")
    m_blob = _blob("a.webp", b"M's picture", item_id="post-m", origin="peer-m")
    gfs = _Gfs({_addr(a_blob): a_blob, _addr(m_blob): m_blob})
    f = _fetcher(tmp_path, gfs)
    # M first — the order the old rule lost on.
    m_loc = await f.localize(
        SPACE,
        _wire("a.webp", m_blob),
        ["api/media/a.webp"],
        item_id="post-m",
        origin="peer-m",
    )
    await f.keep(m_loc, prefetch=False)
    a_loc = await f.localize(
        SPACE,
        _wire("a.webp", a_blob),
        ["api/media/a.webp"],
        item_id=ITEM,
        origin=ORIGIN,
    )
    await f.keep(a_loc, prefetch=False)
    assert a_loc.url("api/media/a.webp") == "api/media/" + _L("a.webp")
    assert m_loc.url("api/media/a.webp") == "api/media/" + _L(
        "a.webp", "peer-m", item_id="post-m"
    )
    assert await f.ensure_local(_L("a.webp")) is True
    assert await f.ensure_local(_L("a.webp", "peer-m", item_id="post-m")) is True
    assert (tmp_path / _L("a.webp")).read_bytes() == b"A's picture"
    assert (
        tmp_path / _L("a.webp", "peer-m", item_id="post-m")
    ).read_bytes() == b"M's picture"
    assert not (tmp_path / "a.webp").exists()


async def test_another_household_describing_the_same_item_keeps_its_binding(
    tmp_path,
):
    """A second household's descriptor for a file the SAME item already
    has here (a collaborative edit re-sending the cover) keeps the item's
    first binding: no new row, the reference maps to the name it has."""
    a_blob = _blob("a.webp", b"A")
    m_blob = _blob("a.webp", b"M", origin="peer-m")
    f = _fetcher(tmp_path, _Gfs({}))
    await _recv(f, SPACE, _wire("a.webp", a_blob), ["api/media/a.webp"], prefetch=False)
    loc = await f.localize(
        SPACE,
        _wire("a.webp", m_blob),
        ["api/media/a.webp"],
        item_id=ITEM,
        origin="peer-m",
    )
    assert loc.refs == ()
    assert loc.url("api/media/a.webp") == "api/media/" + _L("a.webp")
    assert await f._refs.get(_L("a.webp", "peer-m")) is None


async def test_an_update_without_a_descriptor_keeps_the_items_names(tmp_path):
    """A calendar update re-sends its cover URL without a descriptor when
    the cover did not change: the reference keeps the reader's name."""
    blob = _blob("a.webp", b"x")
    f = _fetcher(tmp_path, _Gfs({}))
    await _recv(f, SPACE, _wire("a.webp", blob), ["api/media/a.webp"], prefetch=False)
    loc = await f.localize(
        SPACE, None, ["api/media/a.webp"], item_id=ITEM, origin="peer-m"
    )
    assert loc.refs == ()
    assert loc.url("/api/media/a.webp") == "/api/media/" + _L("a.webp")
    # Another item naming the same file gets nothing renamed.
    other = await f.localize(
        SPACE, None, ["api/media/a.webp"], item_id="post-9", origin=ORIGIN
    )
    assert other.url("api/media/a.webp") == "api/media/a.webp"


async def test_a_blob_sealed_for_another_item_or_household_is_refused(tmp_path, caplog):
    """The AAD names the item and the household that sealed it: a blob of
    A's item, re-described by M for M's own item, does not open."""
    a_blob = _blob("a.webp", b"A's picture")
    f = _fetcher(tmp_path, _Gfs({_addr(a_blob): a_blob}))
    await _recv(
        f,
        SPACE,
        _wire("a.webp", a_blob),
        ["api/media/a.webp"],
        item_id="post-m",
        origin="peer-m",
        prefetch=False,
    )
    with caplog.at_level(logging.WARNING):
        assert await f.ensure_local(_L("a.webp", "peer-m", item_id="post-m")) is False
    assert "decrypt" in caplog.text
    assert not (tmp_path / _L("a.webp", "peer-m", item_id="post-m")).exists()


async def test_only_a_gfs_space_media_name_is_ever_fetched(tmp_path):
    """The fetcher writes ``sg-`` names only — a row under any other name
    (an older build's, a crafted one) is never fetched."""
    blob = _blob("a.webp", b"x")
    gfs = _Gfs({_addr(blob): blob})
    f = _fetcher(tmp_path, gfs)
    await f._refs.save_many(
        [
            SpaceMediaRef(
                filename="a.webp",
                local_name="a.webp",
                item_id=ITEM,
                origin=ORIGIN,
                space_id=SPACE,
                blob_id=_addr(blob),
                suite=SUITE,
                epoch=2,
                size=len(blob),
                scope="channel",
                addr_suite="sm1",
            )
        ]
    )
    assert await f.ensure_local("a.webp") is False
    assert gfs.fetches == []


async def test_without_an_origin_nothing_is_localized(tmp_path):
    blob = _blob("a.webp", b"x")
    f = _fetcher(tmp_path, _Gfs({}))
    loc = await f.localize(
        SPACE, _wire("a.webp", blob), ["api/media/a.webp"], item_id=ITEM, origin=""
    )
    assert (dict(loc.names), loc.refs) == ({}, ())


# ── #1309 re-review 4: the same item follows a key rotation ──────────────


async def test_the_same_item_moves_its_file_to_a_newer_epoch(tmp_path, monkeypatch):
    """After a rotation the author seals the file again under the new epoch;
    the old blob expires at the GFS TTL. The same item's newer descriptor
    moves the row (and forgets a remembered miss), so the file is not a
    permanent miss."""
    clock = [1000.0]
    monkeypatch.setattr(fetch_mod, "_monotonic", lambda: clock[0])
    old = _blob("a.webp", b"pic", epoch=2)
    new = _blob("a.webp", b"pic", epoch=3)
    gfs = _Gfs({})
    f = _fetcher(tmp_path, gfs)
    f._crypto = _Crypto(epochs=(2, 3))
    await _recv(f, SPACE, _wire("a.webp", old), ["api/media/a.webp"], prefetch=False)
    assert await f.ensure_local(_L("a.webp")) is False  # the old blob expired
    gfs.blobs[_addr(new)] = new
    await _recv(
        f, SPACE, _wire("a.webp", new, epoch=3), ["api/media/a.webp"], prefetch=False
    )
    assert (await f._refs.get(_L("a.webp"))).epoch == 3
    assert await f.ensure_local(_L("a.webp")) is True
    assert (tmp_path / _L("a.webp")).read_bytes() == b"pic"


# ── #1309 re-review 5: one space's misses can't starve prefetch ──────────


def test_the_per_space_prefetch_cap_is_small():
    """One space never takes more than a fifth of the backlog."""
    assert fetch_mod.MAX_PREFETCH_PER_SPACE * 5 <= fetch_mod.MAX_PREFETCH_PENDING


async def test_a_space_that_keeps_missing_stops_retrying(tmp_path, monkeypatch):
    """After MAX_SPACE_PREFETCH_MISSES prefetches of one space found their
    blob nowhere, that space's prefetches try once and stop (views still
    fetch). One that lands resets the count."""
    monkeypatch.setattr(fetch_mod, "PREFETCH_RETRY_DELAYS_S", (0.0, 0.0))
    monkeypatch.setattr(fetch_mod, "MAX_SPACE_PREFETCH_MISSES", 2)
    gfs = _Gfs({})
    f = _fetcher(tmp_path, gfs)
    for i in range(2):
        name = f"m{i}.webp"
        await _recv(
            f,
            SPACE,
            _wire(name, _blob(name, b"x", item_id=f"p{i}"), epoch=2),
            [f"api/media/{name}"],
            item_id=f"p{i}",
        )
        await asyncio.wait_for(f.drain(), timeout=5)
    assert len(gfs.fetches) == 6  # 2 prefetches x (1 try + 2 retries)
    gfs.fetches.clear()
    await _recv(
        f,
        SPACE,
        _wire("late.webp", _blob("late.webp", b"x", item_id="p9")),
        ["api/media/late.webp"],
        item_id="p9",
    )
    await asyncio.wait_for(f.drain(), timeout=5)
    assert len(gfs.fetches) == 1  # one try, no retries
    # A prefetch that lands resets the space.
    ok = _blob("ok.webp", b"ok", item_id="p10")
    gfs.blobs[_addr(ok)] = ok
    await _recv(f, SPACE, _wire("ok.webp", ok), ["api/media/ok.webp"], item_id="p10")
    await asyncio.wait_for(f.drain(), timeout=5)
    assert f._space_misses.get(SPACE, 0) == 0


async def test_two_items_of_one_household_each_follow_a_rotation(tmp_path):
    """#1309 round 3 (item 3): two items X and Y from the same household
    naming one file F shared one row bound to X, so Y's re-description at a
    newer epoch could not move it. The item is in the reader's name: each
    item owns its row."""
    f = _fetcher(tmp_path, _Gfs({}))
    f._crypto = _Crypto(epochs=(2, 3))
    x_old = _blob("a.webp", b"pic", epoch=2, item_id="post-x")
    y_old = _blob("a.webp", b"pic", epoch=2, item_id="post-y")
    y_new = _blob("a.webp", b"pic", epoch=3, item_id="post-y")
    for item, blob, epoch in (
        ("post-x", x_old, 2),
        ("post-y", y_old, 2),
        ("post-y", y_new, 3),
    ):
        await _recv(
            f,
            SPACE,
            _wire("a.webp", blob, epoch=epoch),
            ["api/media/a.webp"],
            item_id=item,
            prefetch=False,
        )
    x = await f._refs.get(_L("a.webp", item_id="post-x"))
    y = await f._refs.get(_L("a.webp", item_id="post-y"))
    assert x.local_name != y.local_name
    assert (x.item_id, x.epoch) == ("post-x", 2)
    assert (y.item_id, y.epoch) == ("post-y", 3)


async def test_has_item_refs(tmp_path):
    """#1309 round 4: the follower heal runs only for an item with no rows
    yet — it never replaces refs or names an item already has."""
    f = _fetcher(tmp_path, _Gfs({}))
    assert await f.has_item_refs(SPACE, ITEM) is False
    blob = _blob("a.webp", b"x")
    await _recv(f, SPACE, _wire("a.webp", blob), ["api/media/a.webp"], prefetch=False)
    assert await f.has_item_refs(SPACE, ITEM) is True
    assert await f.has_item_refs(SPACE, "post-9") is False


# ── v_82: a page's files, page-scoped on a reader ───────────────────────

PAGE = "pg-1"
SHOWN = "sd-" + "1" * 40 + ".webp"


def _sp(name: str) -> str:
    return space_page_media_name(SPACE, name)


@dataclass
class _Page:
    content: str
    cover_image_url: str | None = None


class _Pages:
    def __init__(self) -> None:
        self.pages: dict[tuple[str, str], _Page] = {}
        self.sides: dict[tuple[str, str], list[_Page]] = {}

    async def get_space_page(self, page_id, *, space_id):
        return self.pages.get((space_id, page_id))

    async def list_conflict_sides(self, page_id, *, space_id):
        return list(self.sides.get((space_id, page_id), ()))


def _page_fetcher(tmp_path, gfs):
    f = _fetcher(tmp_path, gfs)
    pages = _Pages()
    f.attach_pages(pages)
    return f, pages


async def _keep_page(f, raw, urls):
    loc = f.localize_as_shown(SPACE, raw, urls, item_id=PAGE, origin=ORIGIN)
    return await f.keep(loc, prefetch=False)


async def test_a_pages_files_are_kept_page_scoped_and_fetched(tmp_path):
    """A page is the host's version byte for byte; its files are kept under
    page-scoped names (never the shared name the page shows) and fetched
    while the page — or an open side — shows them."""
    data = b"page picture"
    blob = _blob(SHOWN, data, item_id=PAGE)
    side = _blob("s.webp", b"side picture", item_id=PAGE)
    gfs = _Gfs({_addr(blob): blob, _addr(side): side})
    f, pages = _page_fetcher(tmp_path, gfs)
    pages.pages[(SPACE, PAGE)] = _Page(content="", cover_image_url=f"api/media/{SHOWN}")
    pages.sides[(SPACE, PAGE)] = [_Page(content="![s](api/media/s.webp)")]
    rows = await _keep_page(
        f,
        {**_wire(SHOWN, blob), **_wire("s.webp", side)},
        [f"api/media/{SHOWN}", "api/media/s.webp"],
    )
    assert {(r.local_name, r.filename, r.item_id) for r in rows} == {
        (_sp(SHOWN), SHOWN, PAGE),
        (_sp("s.webp"), "s.webp", PAGE),
    }
    assert await f.ensure_local(_sp(SHOWN)) is True
    assert await f.ensure_local(_sp("s.webp")) is True
    assert (tmp_path / _sp(SHOWN)).read_bytes() == data
    assert not (tmp_path / SHOWN).exists()  # never the shared name
    assert await f.ensure_local(SHOWN) is False


async def test_a_page_file_its_page_no_longer_shows_is_never_fetched(tmp_path):
    blob = _blob(SHOWN, b"x", item_id=PAGE)
    gfs = _Gfs({_addr(blob): blob})
    f, pages = _page_fetcher(tmp_path, gfs)
    await _keep_page(f, _wire(SHOWN, blob), [f"api/media/{SHOWN}"])
    assert await f.ensure_local(_sp(SHOWN)) is False
    pages.pages[(SPACE, PAGE)] = _Page(content="no pictures")
    assert await f.ensure_local(_sp(SHOWN)) is False
    assert gfs.fetches == []


async def test_a_page_descriptor_never_names_a_reserved_or_unshown_file(tmp_path):
    blob = _blob("dm-x.webp", b"x", item_id=PAGE)
    f, _pages = _page_fetcher(tmp_path, _Gfs({_addr(blob): blob}))
    rows = await _keep_page(
        f,
        {**_wire("dm-x.webp", blob), **_wire("other.webp", blob)},
        ["api/media/dm-x.webp"],
    )
    assert rows == []


async def test_without_pages_attached_nothing_page_scoped_is_kept(tmp_path):
    blob = _blob(SHOWN, b"x", item_id=PAGE)
    f = _fetcher(tmp_path, _Gfs({_addr(blob): blob}))
    loc = f.localize_as_shown(
        SPACE, _wire(SHOWN, blob), [f"api/media/{SHOWN}"], item_id=PAGE, origin=ORIGIN
    )
    assert loc.refs == ()
    assert await f.ensure_local(_sp(SHOWN)) is False


# ── v_82: a link-joined proposer's page files, fetched by the host ───────

PROPOSER = "hh-e"


def _sd(name: str, origin: str = PROPOSER) -> str:
    return space_direct_media_name(SPACE, origin, name)


async def test_the_host_fetches_a_proposers_file_under_its_sender_bound_name(
    tmp_path,
):
    """A link-joined proposer can't push bytes to the host: it describes
    its new files, and the host fetches each under the proposer's own
    ``sd-`` name — the one the renamed page shows, which nobody else can
    fill. The blob's AAD names the page and the proposer."""
    data = b"new picture"
    blob = _blob("n.webp", data, item_id=PAGE, origin=PROPOSER)
    gfs = _Gfs({_addr(blob): blob})
    f = _fetcher(tmp_path, gfs)
    loc = f.localize_proposal(
        SPACE,
        _wire("n.webp", blob),
        {"n.webp": _sd("n.webp")},
        item_id=PAGE,
        origin=PROPOSER,
    )
    rows = await f.keep(loc, prefetch=False)
    assert [(r.local_name, r.filename, r.origin) for r in rows] == [
        (_sd("n.webp"), "n.webp", PROPOSER)
    ]
    assert await f.ensure_local(_sd("n.webp")) is True
    assert (tmp_path / _sd("n.webp")).read_bytes() == data


async def test_a_proposal_descriptor_never_names_another_households_file(tmp_path):
    """Only the files the proposal ADDS are described — each under the
    name bound to the proposer. A descriptor entry for a file the page
    already shows (another household's ``sd-`` file) or for a name not
    bound to the proposer is dropped, never fetched."""
    theirs = space_direct_media_name(SPACE, "hh-b", "f.webp")
    blob = _blob(theirs, b"planted", item_id=PAGE, origin=PROPOSER)
    f = _fetcher(tmp_path, _Gfs({_addr(blob): blob}))
    loc = f.localize_proposal(
        SPACE,
        {**_wire(theirs, blob), **_wire("n.webp", blob)},
        {"n.webp": theirs},  # a local name not bound to the proposer
        item_id=PAGE,
        origin=PROPOSER,
    )
    assert loc.refs == ()
    assert await f.ensure_local(theirs) is False
    assert not (tmp_path / theirs).exists()


async def test_a_blob_sealed_by_another_household_is_refused(tmp_path, caplog):
    """A forged descriptor: the blob at the address was sealed for another
    household (or page) — the AAD fails, nothing is written."""
    blob = _blob("n.webp", b"x", item_id=PAGE, origin="hh-mallory")
    f = _fetcher(tmp_path, _Gfs({_addr(blob): blob}))
    loc = f.localize_proposal(
        SPACE,
        _wire("n.webp", blob),
        {"n.webp": _sd("n.webp")},
        item_id=PAGE,
        origin=PROPOSER,
    )
    await f.keep(loc, prefetch=False)
    with caplog.at_level("WARNING"):
        assert await f.ensure_local(_sd("n.webp")) is False
    assert not (tmp_path / _sd("n.webp")).exists()
    assert "cannot decrypt" in caplog.text


# ── On demand (v_83): a view that misses asks the GFS ────────────────────


class _OnDemandGfs(_Gfs):
    """A GFS that proves ``on_demand``: a ``wanted`` gets the blob from a
    holder (``served``), or nothing."""

    def __init__(self, blobs, *, served=None, wait=25, **kw):
        super().__init__(blobs, **kw)
        self.served = served or {}
        self.wait = wait
        self.wanted: list[tuple[str, str, dict]] = []

    async def space_media_on_demand_wait(self, conn):
        return self.wait

    async def want_space_media(self, conn, blob_id, body, *, max_bytes, timeout_s):
        self.wanted.append((conn.inbox_url, blob_id, body))
        blob = self.served.get(blob_id)
        if blob is None or len(blob) > max_bytes:
            return None
        return blob


async def test_a_view_that_misses_asks_once_and_gets_the_bytes(tmp_path):
    """The blob left the cache: one ``wanted`` (to the first GFS that can
    take it), and the reader gets byte-identical bytes."""
    data = os.urandom(5000)
    blob = _blob("a.webp", data)
    gfs = _OnDemandGfs({}, served={_addr(blob): blob})
    f = _fetcher(tmp_path, gfs)
    await _recv(f, SPACE, _wire("a.webp", blob), ["api/media/a.webp"], prefetch=False)
    assert await f.ensure_local(_L("a.webp")) is True
    assert (tmp_path / _L("a.webp")).read_bytes() == data
    assert len(gfs.wanted) == 1
    url, bid, body = gfs.wanted[0]
    assert (url, bid) == ("https://g1.example", _addr(blob))
    # The body names the scope and a sealed hint — nothing about the reader.
    assert set(body) == {"scope", "scope_id", "hint"}
    assert (body["scope"], body["scope_id"]) == ("channel", CHANNEL_ID)
    hint = parse_hint_wire(body["hint"])
    loc = open_space_media_hint(
        hint, media_key=KEY, scope="channel", scope_id=CHANNEL_ID, blob_id=_addr(blob)
    )
    assert (loc.item_id, loc.origin, loc.filename) == (ITEM, ORIGIN, "a.webp")


async def test_a_member_household_never_asks_its_gfs_for_a_content_named_file(
    tmp_path,
):
    """v_92: a household holding a member seat in a space whose host is at
    v_92 asks its host or a helper with ``SPACE_MEDIA_WANTED`` for an
    ``sc-`` file — never its GFS's on-demand path."""
    data = b"x"
    blob = _blob("a.webp", data)
    gfs = _OnDemandGfs({}, served={_addr(blob): blob})
    f = _fetcher(tmp_path, gfs, member=True)
    await _recv_hashed(f, _wire("a.webp", blob), data)
    assert await f.ensure_local(_sc("a.webp", data)) is False
    assert gfs.wanted == []


async def test_a_member_holding_a_gfs_named_file_still_asks_its_gfs(tmp_path):
    """A member keeps a file under its ``sg-`` name when it took it from the
    public GFS copy (no hash map, or before v_92) — ``SPACE_MEDIA_WANTED``
    asks only for ``sc-`` content names, so its GFS on-demand ask is the
    one way that file heals past the cache."""
    data = os.urandom(300)
    blob = _blob("a.webp", data)
    gfs = _OnDemandGfs({}, served={_addr(blob): blob})
    f = _fetcher(tmp_path, gfs, member=True)
    await _recv(f, SPACE, _wire("a.webp", blob), ["api/media/a.webp"], prefetch=False)
    assert await f.ensure_local(_L("a.webp")) is True
    assert (tmp_path / _L("a.webp")).read_bytes() == data
    assert len(gfs.wanted) == 1


async def test_a_member_whose_host_is_below_v92_still_asks_its_gfs(tmp_path):
    """Rollout: a host below v_92 answers no ``SPACE_MEDIA_WANTED``, so a
    member of its space keeps the v_83 on-demand ask it had before."""
    data = os.urandom(300)
    blob = _blob("a.webp", data)
    gfs = _OnDemandGfs({}, served={_addr(blob): blob})
    f = _fetcher(tmp_path, gfs, member=True, host_version=V92 - 1)
    await _recv_hashed(f, _wire("a.webp", blob), data)
    assert await f.ensure_local(_sc("a.webp", data)) is True
    assert (tmp_path / _sc("a.webp", data)).read_bytes() == data
    assert len(gfs.wanted) == 1


async def test_a_wanted_answer_is_checked_like_a_fetch(tmp_path, caplog):
    blob = _blob("a.webp", b"x")
    other = _blob("a.webp", b"y")
    gfs = _OnDemandGfs({}, served={_addr(blob): other})
    f = _fetcher(tmp_path, gfs)
    await _recv(f, SPACE, _wire("a.webp", blob), ["api/media/a.webp"], prefetch=False)
    assert await f.ensure_local(_L("a.webp")) is False
    assert not (tmp_path / _L("a.webp")).exists()


async def test_a_prefetch_never_asks(tmp_path, monkeypatch):
    """Only a view asks: a prefetch storm of many followers never makes a
    holder upload anything."""
    monkeypatch.setattr(fetch_mod, "PREFETCH_RETRY_DELAYS_S", ())
    blob = _blob("a.webp", b"x")
    gfs = _OnDemandGfs({}, served={_addr(blob): blob})
    f = _fetcher(tmp_path, gfs)
    await _recv(f, SPACE, _wire("a.webp", blob), ["api/media/a.webp"])
    await asyncio.wait_for(f.drain(), timeout=5)
    assert gfs.wanted == []


async def test_a_wanted_miss_is_remembered_by_the_miss_cache(tmp_path):
    blob = _blob("a.webp", b"x")
    gfs = _OnDemandGfs({})
    f = _fetcher(tmp_path, gfs)
    await _recv(f, SPACE, _wire("a.webp", blob), ["api/media/a.webp"], prefetch=False)
    assert await f.ensure_local(_L("a.webp")) is False
    assert await f.ensure_local(_L("a.webp")) is False
    assert len(gfs.wanted) == 1


async def test_a_gfs_without_on_demand_is_never_asked(tmp_path):
    blob = _blob("a.webp", b"x")
    gfs = _OnDemandGfs({}, served={_addr(blob): blob}, wait=None)
    f = _fetcher(tmp_path, gfs)
    await _recv(f, SPACE, _wire("a.webp", blob), ["api/media/a.webp"], prefetch=False)
    assert await f.ensure_local(_L("a.webp")) is False
    assert gfs.wanted == []


async def test_a_channel_blob_is_asked_under_the_readers_channel(tmp_path):
    data = os.urandom(100)
    blob = _blob("a.webp", data)
    bid = _addr(blob, "channel", CHANNEL_ID)
    gfs = _OnDemandGfs({}, served={bid: blob})
    f = _fetcher(tmp_path, gfs, channel_id=CHANNEL_ID)
    await _recv(
        f,
        SPACE,
        _wire("a.webp", blob, scope="channel"),
        ["api/media/a.webp"],
        prefetch=False,
    )
    assert await f.ensure_local(_L("a.webp")) is True
    assert gfs.wanted[0][2]["scope_id"] == CHANNEL_ID


async def test_a_follower_asks_through_its_own_gfs_connection(tmp_path):
    """Members-equal and followers alike: a follower (no link-joined pair)
    asks the GFS it holds a connection to and gets the same bytes."""
    data = os.urandom(300)
    blob = _blob("a.webp", data)
    gfs = _OnDemandGfs({}, served={_addr(blob): blob})
    f = _fetcher(tmp_path, gfs, conns=[_Conn("g9", "https://g9.example")], insts=())
    await _recv(f, SPACE, _wire("a.webp", blob), ["api/media/a.webp"], prefetch=False)
    assert await f.ensure_local(_L("a.webp")) is True
    assert (tmp_path / _L("a.webp")).read_bytes() == data
    assert gfs.wanted[0][0] == "https://g9.example"


# ── v_85 hashed files: one content name on every path ───────────────────


def _sc(name: str, data: bytes) -> str:
    return space_content_media_name(SPACE, sha256_hex(data), name)


def _hashes(name: str, data: bytes) -> dict[str, FileHash]:
    return {name: FileHash(sha256_hex(data))}


async def _recv_hashed(f, raw, data, *, origin: str = ORIGIN, names=("a.webp",)):
    loc = await f.localize(
        SPACE,
        raw,
        [f"api/media/{n}" for n in names],
        item_id=ITEM,
        origin=origin,
        hashes=_hashes("a.webp", data),
    )
    await f.keep(loc, prefetch=False)
    return loc


async def test_a_hashed_described_file_takes_its_content_name(tmp_path):
    """A file the item's hash map covers is named ``sc-`` even when a GFS
    describes it: the same name a host's or helper's push lands under."""
    data = b"picture"
    blob = _blob("a.webp", data)
    f = _fetcher(tmp_path, _Gfs({}))
    loc = await _recv_hashed(
        f,
        {**_wire("a.webp", blob), **_wire("b.webp", blob)},
        data,
        names=("a.webp", "b.webp"),
    )
    assert loc.names == {"a.webp": _sc("a.webp", data), "b.webp": _L("b.webp")}
    by_name = {r.filename: r for r in loc.refs}
    assert by_name["a.webp"].local_name == _sc("a.webp", data)
    # The blob's AAD still names the item and the sealing household.
    assert (by_name["a.webp"].item_id, by_name["a.webp"].origin) == (ITEM, ORIGIN)
    assert by_name["b.webp"].local_name == _L("b.webp")  # unhashed: unchanged
    assert (await f._refs.get(_sc("a.webp", data))).blob_id == _addr(blob)


async def test_the_same_hashed_file_described_by_two_households_is_one_name(
    tmp_path, caplog
):
    data = b"picture"
    f = _fetcher(tmp_path, _Gfs({}))
    await _recv_hashed(f, _wire("a.webp", _blob("a.webp", data)), data)
    with caplog.at_level("INFO"):
        second = await _recv_hashed(
            f,
            _wire("a.webp", _blob("a.webp", data, origin="peer-b")),
            data,
            origin="peer-b",
        )
    assert second.names == {"a.webp": _sc("a.webp", data)}
    assert "described by" not in caplog.text
    # The row keeps the household whose blob it names (its AAD).
    assert (await f._refs.get(_sc("a.webp", data))).origin == ORIGIN


async def test_a_content_named_described_file_is_fetched_and_verified(tmp_path):
    data = os.urandom(3000)
    blob = _blob("a.webp", data)
    f = _fetcher(tmp_path, _Gfs({_addr(blob): blob}))
    await _recv_hashed(f, _wire("a.webp", blob), data)
    assert await f.ensure_local(_sc("a.webp", data)) is True
    assert (tmp_path / _sc("a.webp", data)).read_bytes() == data


async def test_a_content_named_file_whose_bytes_do_not_hash_is_refused(
    tmp_path, caplog
):
    """The author's map says h; the sealed bytes hash to something else —
    nothing is written under the content name."""
    data = b"the real picture"
    blob = _blob("a.webp", b"something else")
    f = _fetcher(tmp_path, _Gfs({_addr(blob): blob}))
    await _recv_hashed(f, _wire("a.webp", blob), data)
    with caplog.at_level("WARNING"):
        assert await f.ensure_local(_sc("a.webp", data)) is False
    assert not (tmp_path / _sc("a.webp", data)).exists()
    assert "does not hash" in caplog.text


async def test_a_wanted_content_named_file_is_verified_too(tmp_path, caplog):
    data = b"the real picture"
    wrong = _blob("a.webp", b"another picture")
    gfs = _OnDemandGfs({}, served={_addr(wrong): wrong})
    f = _fetcher(tmp_path, gfs)
    await _recv_hashed(f, _wire("a.webp", wrong), data)
    with caplog.at_level("WARNING"):
        assert await f.ensure_local(_sc("a.webp", data)) is False
    assert len(gfs.wanted) == 1
    assert not (tmp_path / _sc("a.webp", data)).exists()
    assert "does not hash" in caplog.text


async def test_a_content_name_without_a_ref_row_is_never_fetched(tmp_path, caplog):
    """An ``sc-`` file a household pushes (no descriptor) that is not here
    yet stays quiet — never a GFS fetch."""
    gfs = _Gfs({})
    f = _fetcher(tmp_path, gfs)
    with caplog.at_level("WARNING"):
        assert await f.ensure_local(_sc("a.webp", b"x")) is False
    assert gfs.fetches == []
    assert caplog.text == ""


# ── v_97: files in pieces, and GFS spaces ask their GFS ─────────────────


BIG_SIZE = 2 * PIECE_BYTES + 4321


def _pieced(name: str, data: bytes):
    """``(wire entry, {piece address: blob}, [addresses])`` of *data* sealed
    in pieces by ORIGIN for ITEM, as an author household does."""
    count = -(-len(data) // PIECE_BYTES)
    blobs = [
        _blob(
            piece_aad_name(name, i, count),
            data[i * PIECE_BYTES : (i + 1) * PIECE_BYTES],
        )
        for i in range(count)
    ]
    manifest = [hashlib.sha256(b).hexdigest() for b in blobs]
    file_addr = pieced_file_address("channel", CHANNEL_ID, manifest)
    addrs = [piece_address(file_addr, i) for i in range(count)]
    wire = {
        name: {
            "blob_id": file_addr,
            "suite": SUITE,
            "epoch": 2,
            "size": len(data),
            "scope": "channel",
            "addr_suite": "sm1p",
            "sha256": sha256_hex(data),
        }
    }
    return wire, dict(zip(addrs, blobs, strict=True)), addrs


async def _recv_pieced(f, wire, *, prefetch=False):
    loc = await f.localize(
        SPACE, wire, ["api/media/v.webm"], item_id=ITEM, origin=ORIGIN
    )
    await f.keep(loc, prefetch=prefetch)
    return loc


async def test_a_file_in_pieces_is_fetched_and_joined(tmp_path):
    data = os.urandom(BIG_SIZE)
    wire, blobs, _addrs = _pieced("v.webm", data)
    f = _fetcher(tmp_path, _Gfs(blobs), conns=[_Conn("g", "https://g")])
    loc = await _recv_pieced(f, wire)
    # Its content name — the whole file's checksum.
    assert loc.names == {"v.webm": _sc("v.webm", data)}
    assert await f.ensure_local(_sc("v.webm", data), timeout_s=30) is True
    assert (tmp_path / _sc("v.webm", data)).read_bytes() == data


async def test_only_the_missing_piece_is_fetched_again(tmp_path):
    data = os.urandom(BIG_SIZE)
    wire, blobs, addrs = _pieced("v.webm", data)
    held = {a: b for a, b in blobs.items() if a != addrs[1]}
    gfs = _Gfs(held)
    f = _fetcher(tmp_path, gfs, conns=[_Conn("g", "https://g")])
    await _recv_pieced(f, wire)
    name = _sc("v.webm", data)
    assert await f.ensure_local(name, timeout_s=30) is False
    # The piece lands on the GFS later; the next view takes only what is
    # still missing — piece 0 is kept from the first try.
    gfs.blobs[addrs[1]] = blobs[addrs[1]]
    f._misses.clear()
    gfs.fetches.clear()
    assert await f.ensure_local(name, timeout_s=30) is True
    assert [b for _u, b in gfs.fetches] == [addrs[1], addrs[2]]
    assert (tmp_path / name).read_bytes() == data


async def test_a_missing_piece_is_asked_for_on_demand_alone(tmp_path):
    data = os.urandom(BIG_SIZE)
    wire, blobs, addrs = _pieced("v.webm", data)
    held = {a: b for a, b in blobs.items() if a != addrs[2]}
    gfs = _OnDemandGfs(held, served={addrs[2]: blobs[addrs[2]]})
    f = _fetcher(tmp_path, gfs, conns=[_Conn("g", "https://g")])
    await _recv_pieced(f, wire)
    assert await f.ensure_local(_sc("v.webm", data), timeout_s=30) is True
    assert [b for _u, b, _body in gfs.wanted] == [addrs[2]]
    # The hint names the piece (the holder reseals exactly that piece).
    hint = parse_hint_wire(gfs.wanted[0][2]["hint"])
    loc = open_space_media_hint(
        hint, media_key=KEY, scope="channel", scope_id=CHANNEL_ID, blob_id=addrs[2]
    )
    assert loc.filename == piece_aad_name("v.webm", 2, 3)


async def test_a_tampered_piece_is_refused(tmp_path):
    """A key holder seals other bytes as piece 1 (or moves piece 0 there):
    it does not open under piece 1's name, nothing is written."""
    data = os.urandom(BIG_SIZE)
    wire, blobs, addrs = _pieced("v.webm", data)
    forged = dict(blobs)
    forged[addrs[1]] = blobs[addrs[0]]
    f = _fetcher(tmp_path, _Gfs(forged), conns=[_Conn("g", "https://g")])
    await _recv_pieced(f, wire)
    assert await f.ensure_local(_sc("v.webm", data), timeout_s=30) is False
    assert not (tmp_path / _sc("v.webm", data)).exists()


async def test_a_wrong_whole_file_checksum_writes_nothing(tmp_path):
    """Every piece opens, but the joined file is not what the descriptor's
    checksum says: every piece is dropped and nothing is written."""
    data = os.urandom(BIG_SIZE)
    wire, blobs, _addrs = _pieced("v.webm", data)
    other = os.urandom(BIG_SIZE)
    wire["v.webm"]["sha256"] = sha256_hex(other)
    gfs = _Gfs(blobs)
    f = _fetcher(tmp_path, gfs, conns=[_Conn("g", "https://g")])
    await _recv_pieced(f, wire)
    name = _sc("v.webm", other)
    assert await f.ensure_local(name, timeout_s=30) is False
    assert not (tmp_path / name).exists()
    assert not (tmp_path / ".partial" / f"pieces-{name}").exists()
    # The next view does not download the 200 MiB again at once.
    gfs.fetches.clear()
    assert await f.ensure_local(name, timeout_s=30) is False
    assert gfs.fetches == []


async def test_a_file_over_the_sync_cap_is_never_prefetched(tmp_path, monkeypatch):
    monkeypatch.setattr(sync_mod, "SYNC_MAX_FILE_BYTES", PIECE_BYTES)
    data = os.urandom(PIECE_BYTES + 1)
    wire, blobs, _addrs = _pieced("v.webp", data)
    wire = {"v.webm": wire["v.webp"]}
    gfs = _Gfs(blobs)
    f = _fetcher(tmp_path, gfs, conns=[_Conn("g", "https://g")])
    await _recv_pieced(f, wire, prefetch=True)
    await f.drain()
    assert gfs.fetches == []


async def test_a_gfs_space_member_asks_its_gfs_never_its_host(tmp_path):
    """v_97 (owner 2026-11-27): a member household of a GFS space — even
    one that reaches the host directly — takes a missed file from its GFS
    on demand; no SPACE_MEDIA_WANTED to the host."""
    data = b"x"
    blob = _blob("a.webp", data)
    gfs = _OnDemandGfs({}, served={_addr(blob): blob})
    f = _fetcher(tmp_path, gfs, member=True, gfs_space=True)
    await _recv_hashed(f, _wire("a.webp", blob), data)
    assert await f.ensure_local(_sc("a.webp", data)) is True
    assert len(gfs.wanted) == 1


async def test_part_directories_stay_under_their_cap(tmp_path, monkeypatch):
    """v_97 — the pieces of fetches that never completed can't fill the
    disk: past the cap the least recently written part directory goes
    (never the file being fetched)."""
    monkeypatch.setattr(fetch_mod, "MAX_PARTIAL_PIECE_BYTES", PIECE_BYTES + 1024)
    old = tmp_path / ".partial" / "pieces-sc-old.webm"
    old.mkdir(parents=True)
    (old / "000000").write_bytes(b"x" * 4096)
    data = os.urandom(PIECE_BYTES + 99)
    wire, blobs, _addrs = _pieced("v.webm", data)
    f = _fetcher(tmp_path, _Gfs(blobs), conns=[_Conn("g", "https://g")])
    await _recv_pieced(f, wire)
    assert await f.ensure_local(_sc("v.webm", data), timeout_s=30) is True
    assert not old.exists()


async def test_fetching_tells_a_fetch_still_running(tmp_path):
    """``fetching`` tells a fetch still running (a catch-up holds a record
    back for its next stream while it is)."""
    f = _fetcher(tmp_path, _Gfs({}), conns=[_Conn("g", "https://g")])
    assert not f.fetching("x.webm")
    f._inflight[("x.webm", True)] = None  # a fetch running now
    assert f.fetching("x.webm")


async def _settle(f):
    while f._tasks:
        await asyncio.gather(*list(f._tasks))


async def _public_space(space_id):
    return _Space(space_id, SPACE_HOST, space_type=SpaceType.PUBLIC)


async def test_the_host_of_a_gfs_space_keeps_every_described_file(tmp_path):
    """v_97 (owner 2026-11-28) — the acting host of a GFS space fetches
    EVERY described file on arrival, a file in pieces too, so it stays the
    space's long-term holder; a member household does not."""
    data = os.urandom(BIG_SIZE)
    wire, blobs, _addrs = _pieced("v.webm", data)
    name = _sc("v.webm", data)
    (tmp_path / "m").mkdir()
    member = _fetcher(
        tmp_path / "m", _Gfs(blobs), conns=[_Conn("g", "https://g")], gfs_space=True
    )
    await _recv_pieced(member, wire)
    await _settle(member)
    assert not (tmp_path / "m" / name).exists()
    (tmp_path / "h").mkdir()
    host = _fetcher(
        tmp_path / "h",
        _Gfs(blobs),
        conns=[_Conn("g", "https://g")],
        gfs_space=True,
        host=True,
    )
    await _recv_pieced(host, wire)
    await _settle(host)
    assert (tmp_path / "h" / name).read_bytes() == data


async def test_the_host_of_a_mesh_space_prefetches_only_pictures(tmp_path):
    """A space without a channel tier (its files are pushed): its host's
    keep is the plain one — no file in pieces is fetched on arrival."""
    data = os.urandom(BIG_SIZE)
    wire, blobs, _addrs = _pieced("v.webm", data)
    f = _fetcher(tmp_path, _Gfs(blobs), conns=[_Conn("g", "https://g")], host=True)
    f._spaces.get = _public_space
    await _recv_pieced(f, wire)
    await _settle(f)
    assert not (tmp_path / _sc("v.webm", data)).exists()


async def test_the_host_archive_is_bounded_by_bytes(tmp_path, monkeypatch, caplog):
    """The host's archive queue waits at most MAX_HOST_ARCHIVE_BYTES: a
    file past it is left for a view, with a WARNING."""
    monkeypatch.setattr(fetch_mod, "MAX_HOST_ARCHIVE_BYTES", BIG_SIZE - 1)
    data = os.urandom(BIG_SIZE)
    wire, blobs, _addrs = _pieced("v.webm", data)
    f = _fetcher(
        tmp_path,
        _Gfs(blobs),
        conns=[_Conn("g", "https://g")],
        gfs_space=True,
        host=True,
    )
    with caplog.at_level("INFO"):
        await _recv_pieced(f, wire)
        await _settle(f)
    assert not (tmp_path / _sc("v.webm", data)).exists()
    assert "archive full" in caplog.text


async def test_the_host_archive_runs_a_bounded_number_at_once(tmp_path, monkeypatch):
    """At most HOST_ARCHIVE_CONCURRENCY archive fetches run at once; the
    rest wait in the queue and are all fetched."""
    monkeypatch.setattr(fetch_mod, "HOST_ARCHIVE_CONCURRENCY", 1)

    class _Counting(_Gfs):
        running = 0
        peak = 0

        async def fetch_space_media(self, conn, blob_id, *, max_bytes, timeout_s):
            type(self).running += 1
            type(self).peak = max(type(self).peak, type(self).running)
            try:
                await asyncio.sleep(0.01)
                return await super().fetch_space_media(
                    conn, blob_id, max_bytes=max_bytes, timeout_s=timeout_s
                )
            finally:
                type(self).running -= 1

    gfs = _Counting({})
    f = _fetcher(
        tmp_path, gfs, conns=[_Conn("g", "https://g")], gfs_space=True, host=True
    )
    for i in range(4):
        name = f"v{i}.webm"
        blob = _blob(name, b"x" * 10)
        gfs.blobs[_addr(blob)] = blob
        await _recv(f, SPACE, _wire(name, blob), [f"api/media/{name}"])
    await _settle(f)
    assert _Counting.peak == 1
    assert len(list(tmp_path.glob("sg-*"))) == 4


async def test_the_host_archive_scan_catches_up_a_miss(tmp_path, monkeypatch, caplog):
    """Fable I6 — a file no GFS held yet (its upload still running) is not
    retried by a sleeping task per file: the next archive scan queues the
    hosted space's rows without a file again. After
    HOST_ARCHIVE_MISSES_BEFORE_BACKOFF scans in a row it is asked for only
    every HOST_ARCHIVE_BACKOFF_SCANS-th scan, with one WARNING."""
    monkeypatch.setattr(fetch_mod, "HOST_ARCHIVE_MISSES_BEFORE_BACKOFF", 2)
    monkeypatch.setattr(fetch_mod, "HOST_ARCHIVE_BACKOFF_SCANS", 3)
    gfs = _Gfs({})
    f = _fetcher(
        tmp_path,
        gfs,
        conns=[_Conn("g", "https://g")],
        insts=(),
        gfs_space=True,
        host=True,
    )
    blob = _blob("v.webm", b"y" * 10)
    await _recv(f, SPACE, _wire("v.webm", blob), ["api/media/v.webm"])
    await _settle(f)
    assert len(gfs.fetches) == 1
    assert not f._timers  # nothing sleeps per file
    with caplog.at_level("WARNING"):
        assert await f.archive_scan() == 1  # scan 1: the second miss
        await _settle(f)
    assert "holds no copy" in caplog.text
    asked = len(gfs.fetches)
    assert await f.archive_scan() == 0  # scan 2: backed off
    gfs.blobs[_addr(blob)] = blob
    assert await f.archive_scan() == 1  # scan 3: every 3rd
    await _settle(f)
    assert len(gfs.fetches) == asked + 1
    assert (tmp_path / _L("v.webm")).read_bytes() == b"y" * 10
    assert await f.archive_scan() == 0  # held: nothing to do


async def test_the_host_archive_scan_is_bounded_per_space(tmp_path, monkeypatch):
    monkeypatch.setattr(fetch_mod, "MAX_HOST_ARCHIVE_PER_SCAN", 2)
    gfs = _Gfs({})
    f = _fetcher(
        tmp_path, gfs, conns=[_Conn("g", "https://g")], gfs_space=True, host=True
    )
    for i in range(5):
        name = f"v{i}.webm"
        await _recv(
            f,
            SPACE,
            _wire(name, _blob(name, b"x")),
            [f"api/media/{name}"],
            prefetch=False,
        )
    assert await f.archive_scan() == 2


async def test_the_host_archive_keeps_within_the_quotas_free_space(tmp_path, caplog):
    blob = _blob("v.webm", b"y" * 10)
    gfs = _Gfs({_addr(blob): blob})
    f = _fetcher(
        tmp_path, gfs, conns=[_Conn("g", "https://g")], gfs_space=True, host=True
    )
    f.attach_storage(_Storage(free=5))
    with caplog.at_level("WARNING"):
        await _recv(f, SPACE, _wire("v.webm", blob), ["api/media/v.webm"])
        await _settle(f)
    assert gfs.fetches == []
    assert "quota is full" in caplog.text


async def test_b7_a_full_quota_warns_once_per_pass_not_per_file(tmp_path, caplog):
    """Fable B7: files that don't fit wait for the next scan; the archive
    says so once per pass instead of one WARNING per file."""
    gfs = _Gfs({})
    f = _fetcher(
        tmp_path, gfs, conns=[_Conn("g", "https://g")], gfs_space=True, host=True
    )
    f.attach_storage(_Storage(free=5))
    with caplog.at_level("WARNING"):
        for i in range(4):
            name = f"w{i}.webm"
            blob = _blob(name, b"z" * 10)
            await _recv(f, SPACE, _wire(name, blob), [f"api/media/{name}"])
        await _settle(f)
    assert gfs.fetches == []
    warned = [r for r in caplog.records if "quota is full" in r.getMessage()]
    assert 1 <= len(warned) < 4


async def test_a_delegated_admin_acting_as_host_keeps_every_file(tmp_path):
    """Owner reminder 2026-11-28: "the host" is every household acting as
    host (``serves_as_host``): a delegated admin household — delegation on,
    a local admin seat, the space's authority seed — archives every file
    like the owner."""
    data = os.urandom(BIG_SIZE)
    wire, blobs, _addrs = _pieced("v.webm", data)
    f = _fetcher(tmp_path, _Gfs(blobs), conns=[_Conn("g", "https://g")])
    seed = bytes(range(32))
    spaces = f._spaces

    async def get(space_id):
        return _Space(
            space_id,
            SPACE_HOST,
            space_type=SpaceType.GLOBAL,
            features=SpaceFeatures(delegated_admin_authority=True),
            identity_public_key=ed25519_public_key(seed).hex(),
        )

    async def get_space_seed(space_id):
        return seed

    async def list_members(space_id):
        return [_Seat("u-me", SpaceRole.ADMIN)]

    spaces.get = get
    spaces.get_space_seed = get_space_seed
    spaces.list_members = list_members
    await _recv_pieced(f, wire)
    await _settle(f)
    assert (tmp_path / _sc("v.webm", data)).read_bytes() == data


async def test_a_live_video_and_an_old_gallery_picture_are_synced(tmp_path):
    """Owner 2026-11-28 (per source): a live item's files sync, videos too
    (up to the cap); a gallery's files sync whatever their age (albums
    stay complete after a catch-up)."""
    video = _blob("v.webm", b"video")
    old_pic = _blob("g.webp", b"pic", item_id="g-1")
    gfs = _Gfs({_addr(video): video, _addr(old_pic): old_pic})
    f = _fetcher(tmp_path, gfs)
    await _recv(f, SPACE, _wire("v.webm", video), ["api/media/v.webm"])
    await _recv(
        f,
        SPACE,
        _wire("g.webp", old_pic),
        ["api/media/g.webp"],
        item_id="g-1",
        hint=SyncHint(SyncSource.GALLERY, created_at=datetime(2020, 1, 1, tzinfo=UTC)),
    )
    await asyncio.wait_for(f.drain(), timeout=5)
    assert (tmp_path / _L("v.webm")).read_bytes() == b"video"
    assert (tmp_path / _L("g.webp", item_id="g-1")).read_bytes() == b"pic"


async def test_a_zero_budget_syncs_nothing_but_the_host_keeps_all(tmp_path):
    """Storage for synced space files 0 = "only what I open": nothing is
    synced; the host of a GFS space still keeps every file."""
    blob = _blob("a.webp", b"x")
    gfs = _Gfs({_addr(blob): blob})
    f = _fetcher(tmp_path, gfs)
    f.attach_storage(_Storage(per_space=0))
    await _recv(f, SPACE, _wire("a.webp", blob), ["api/media/a.webp"])
    await asyncio.wait_for(f.drain(), timeout=5)
    assert gfs.fetches == []
    (tmp_path / "h").mkdir()
    host = _fetcher(
        tmp_path / "h", gfs, conns=[_Conn("g", "https://g")], gfs_space=True, host=True
    )
    host.attach_storage(_Storage(per_space=0))
    await _recv(host, SPACE, _wire("a.webp", blob), ["api/media/a.webp"])
    await asyncio.wait_for(host.drain(), timeout=5)
    assert (tmp_path / "h" / _L("a.webp")).read_bytes() == b"x"


async def test_the_prefetch_backlog_is_bounded_by_bytes(tmp_path, monkeypatch):
    a = _blob("a.webp", b"x" * 10)
    b = _blob("b.webp", b"y" * 10)
    monkeypatch.setattr(fetch_mod, "MAX_PREFETCH_BYTES", len(a) + 1)
    gfs = _Gfs({_addr(a): a, _addr(b): b}, delay=0.05)
    f = _fetcher(tmp_path, gfs)
    await _recv(
        f,
        SPACE,
        {**_wire("a.webp", a), **_wire("b.webp", b)},
        ["api/media/a.webp", "api/media/b.webp"],
    )
    await asyncio.wait_for(f.drain(), timeout=5)
    assert len(gfs.fetches) == 1  # the other waits for a view


def _held(f, tmp_path, name, *, item_id, size, viewed=None, origin=ORIGIN, age_days=1):
    ref = SpaceMediaRef(
        filename=name,
        space_id=SPACE,
        blob_id="0" * 64,
        suite="s",
        epoch=2,
        size=size,
        scope="channel",
        addr_suite="sm1",
        item_id=item_id,
        origin=origin,
        local_name=_L(name, origin=origin, item_id=item_id),
        created_at=(datetime.now(UTC) - timedelta(days=age_days)).strftime(
            "%Y-%m-%d %H:%M:%S"
        ),
        viewed_at=viewed,
    )
    f._refs.rows[ref.local_name] = ref
    (tmp_path / ref.local_name).write_bytes(b"z" * size)
    return ref.local_name


def _ago(days):
    return (datetime.now(UTC) - timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")


async def test_the_budget_evicts_the_least_recently_viewed_synced_file(tmp_path):
    """Past the space's budget, synced files never viewed go first (oldest
    first), then the least recently viewed; a file viewed within 30 days
    never goes (Fable M2: the household's own files have no row at all)."""
    f = _fetcher(tmp_path, _Gfs({}))
    f.attach_storage(_Storage(per_space=150))
    never_old = _held(f, tmp_path, "a.webp", item_id="1", size=100, age_days=9)
    never_new = _held(f, tmp_path, "b.webp", item_id="2", size=100, age_days=1)
    viewed_old = _held(f, tmp_path, "c.webp", item_id="3", size=100, viewed=_ago(60))
    viewed_new = _held(f, tmp_path, "d.webp", item_id="4", size=100, viewed=_ago(2))
    (tmp_path / "own.webp").write_bytes(b"o" * 500)
    await f.sweep(SPACE)
    left = {p.name for p in tmp_path.iterdir()}
    assert never_old not in left and never_new not in left
    assert viewed_old not in left
    assert {viewed_new, "own.webp"} <= left
    # The rows stay: a view fetches the file again.
    assert never_old in f._refs.rows


async def test_the_host_never_evicts(tmp_path):
    f = _fetcher(tmp_path, _Gfs({}), gfs_space=True, host=True)
    f.attach_storage(_Storage(per_space=10))
    name = _held(f, tmp_path, "a.webp", item_id="1", size=100)
    await f.sweep(SPACE)
    assert (tmp_path / name).exists()


async def test_a_view_is_stamped_once_a_day(tmp_path):
    f = _fetcher(tmp_path, _Gfs({}))
    name = _held(f, tmp_path, "a.webp", item_id="1", size=10)
    calls = []
    real = f._refs.mark_viewed

    async def counting(local_name):
        calls.append(local_name)
        await real(local_name)

    f._refs.mark_viewed = counting
    await f.note_viewed(name)
    await f.note_viewed(name)
    await f.note_viewed("not-a-space-file.webp")
    assert calls == [name]
    assert f._refs.rows[name].viewed_at is not None


# ── Fable I3/I4/I7/I8 — the synced-files storage ──────────────────────────


async def test_no_room_means_no_fetch_and_no_churn(tmp_path):
    """Fable I3: files viewed lately fill the space's storage — a new sync
    is not fetched only to be evicted again; it waits for a view."""
    blob = _blob("a.webp", b"x" * 10)
    gfs = _Gfs({_addr(blob): blob})
    f = _fetcher(tmp_path, gfs)
    f.attach_storage(_Storage(per_space=len(blob) + 100))
    _held(f, tmp_path, "c.webp", item_id="3", size=100, viewed=_ago(1))
    _held(f, tmp_path, "d.webp", item_id="4", size=45, viewed=_ago(2))
    await _recv(f, SPACE, _wire("a.webp", blob), ["api/media/a.webp"])
    await asyncio.wait_for(f.drain(), timeout=5)
    assert gfs.fetches == []
    assert len(list(tmp_path.glob("sg-*"))) == 2


async def test_room_is_made_from_never_viewed_files_first(tmp_path):
    """A new sync takes the place of an old never-viewed one (LRU), before
    the fetch — the space stays within its storage throughout."""
    blob = _blob("a.webp", b"x" * 10)
    gfs = _Gfs({_addr(blob): blob})
    f = _fetcher(tmp_path, gfs)
    f.attach_storage(_Storage(per_space=len(blob) + 100))
    old = _held(f, tmp_path, "c.webp", item_id="3", size=100, age_days=5)
    seen = _held(f, tmp_path, "d.webp", item_id="4", size=45, viewed=_ago(2))
    await _recv(f, SPACE, _wire("a.webp", blob), ["api/media/a.webp"])
    await asyncio.wait_for(f.drain(), timeout=5)
    left = {p.name for p in tmp_path.iterdir()}
    assert old not in left and seen in left and _L("a.webp") in left


async def test_the_total_cap_and_the_quotas_free_space_bound_syncs(tmp_path):
    """Owner 2026-11-28 (I4): all spaces' synced files together stay within
    the total cap, and every synced file within the quota's free space."""
    blob = _blob("a.webp", b"x" * 10)
    gfs = _Gfs({_addr(blob): blob})
    f = _fetcher(tmp_path, gfs)
    f.attach_storage(_Storage(total=len(blob) + 50))
    _held(f, tmp_path, "c.webp", item_id="3", size=100, viewed=_ago(1))
    await _recv(f, SPACE, _wire("a.webp", blob), ["api/media/a.webp"])
    await asyncio.wait_for(f.drain(), timeout=5)
    assert gfs.fetches == []
    (tmp_path / "q").mkdir()
    g = _fetcher(tmp_path / "q", gfs)
    storage = _Storage(free=len(blob) - 1)
    g.attach_storage(storage)
    await _recv(g, SPACE, _wire("a.webp", blob), ["api/media/a.webp"])
    await asyncio.wait_for(g.drain(), timeout=5)
    assert gfs.fetches == []
    storage.free = 10_000
    await _recv(g, SPACE, _wire("a.webp", blob), ["api/media/a.webp"])
    await asyncio.wait_for(g.drain(), timeout=5)
    assert storage.stored == [len(blob)]


async def test_an_upload_evicts_synced_files_even_viewed_ones(tmp_path):
    """Owner 2026-11-28: the household's own upload always wins — even a
    file viewed yesterday goes, oldest view first; one being fetched
    stays."""
    f = _fetcher(tmp_path, _Gfs({}))
    a = _held(f, tmp_path, "a.webp", item_id="1", size=100, viewed=_ago(1))
    b = _held(f, tmp_path, "b.webp", item_id="2", size=100, viewed=_ago(3))
    assert await f.evict_for_upload(50) == 100
    left = {p.name for p in tmp_path.iterdir()}
    assert a in left and b not in left


async def test_a_sweep_never_evicts_on_a_host_role_it_cannot_read(tmp_path):
    """Fable I7: a failed host-role read means "maybe the host" — skip."""
    f = _fetcher(tmp_path, _Gfs({}))
    f.attach_storage(_Storage(per_space=0))
    name = _held(f, tmp_path, "a.webp", item_id="1", size=100)

    async def broken(space_id):
        raise RuntimeError("db gone")

    f._spaces.get = broken
    assert await f.sweep(SPACE) == 0
    assert (tmp_path / name).exists()


async def test_a_lower_setting_sweeps_at_once(tmp_path):
    """Fable I3: a new storage setting applies now, not at the next sync;
    with 0 ("only what I open") the never-viewed files go."""
    f = _fetcher(tmp_path, _Gfs({}))
    old = _held(f, tmp_path, "a.webp", item_id="1", size=100)
    seen = _held(f, tmp_path, "b.webp", item_id="2", size=100, viewed=_ago(1))
    f.attach_storage(_Storage(per_space=0))
    f.settings_changed()
    await asyncio.wait_for(f.drain(), timeout=5)
    left = {p.name for p in tmp_path.iterdir()}
    assert old not in left and seen in left


async def test_a_catch_up_backlog_never_takes_a_live_items_slot(tmp_path, monkeypatch):
    """Fable I8: an old gallery's syncs wait in their own backlog — a full
    one leaves the live item's sync untouched; per space, the waiting bytes
    are bounded too."""
    monkeypatch.setattr(fetch_mod, "MAX_PREFETCH_PER_SPACE", 1)
    f = _fetcher(tmp_path, _Gfs({}, delay=0.05))
    f._prefetch("old-1", SPACE, 10, catch_up=True)
    f._prefetch("old-2", SPACE, 10, catch_up=True)  # catch-up full
    f._prefetch("live", SPACE, 10)
    assert f._backlogs[True].pending == 1
    assert f._backlogs[False].pending == 1
    await asyncio.wait_for(f.drain(), timeout=5)
    assert f._backlogs[True].pending == f._backlogs[False].pending == 0
    monkeypatch.setattr(fetch_mod, "MAX_PREFETCH_PER_SPACE", 10)
    monkeypatch.setattr(fetch_mod, "MAX_PREFETCH_BYTES_PER_SPACE", 15)
    f._prefetch("big-1", SPACE, 10)
    f._prefetch("big-2", SPACE, 10)
    assert f._backlogs[False].pending == 1
    await asyncio.wait_for(f.drain(), timeout=5)


async def test_a_retry_waits_without_holding_the_catch_up_slot(tmp_path, monkeypatch):
    """Fable I8: a miss's wait before the next try holds no semaphore."""
    monkeypatch.setattr(fetch_mod, "PREFETCH_RETRY_DELAYS_S", (0.2,))
    blob = _blob("a.webp", b"x")
    gfs = _Gfs({})
    f = _fetcher(tmp_path, gfs)
    await _recv(
        f,
        SPACE,
        _wire("a.webp", blob),
        ["api/media/a.webp"],
        hint=SyncHint(SyncSource.GALLERY, created_at=datetime(2020, 1, 1, tzinfo=UTC)),
    )
    await asyncio.sleep(0.05)
    assert len(gfs.fetches) == 1
    assert not f._catch_up_sem.locked()
    await asyncio.wait_for(f.drain(), timeout=5)


async def test_a_failed_view_stamp_is_tried_again(tmp_path):
    """Fable M5: the view is remembered only once it was stamped."""
    f = _fetcher(tmp_path, _Gfs({}))
    name = _held(f, tmp_path, "a.webp", item_id="1", size=10)
    real = f._refs.mark_viewed
    fail = [True]

    async def flaky(local_name):
        if fail.pop():
            raise RuntimeError("busy")
        await real(local_name)

    f._refs.mark_viewed = flaky
    fail.insert(0, False)
    await f.note_viewed(name)
    await f.note_viewed(name)
    assert f._refs.rows[name].viewed_at is not None


# ── Owner 2026-11-28 routing: one reader → direct, many → the GFS cache ───


class _Direct:
    """A holder household over a direct link: writes the file (as the
    inbound blob handler would) when it holds it."""

    def __init__(self, tmp_path, holds: dict[str, bytes] | None = None):
        self.dir = tmp_path
        self.holds = holds or {}
        self.asked: list[str] = []

    async def fetch(self, ref):
        self.asked.append(ref.local_name)
        data = self.holds.get(ref.local_name)
        if data is None:
            return False
        (self.dir / ref.local_name).write_bytes(data)
        return True


_OLD_GALLERY = SyncHint(SyncSource.GALLERY, created_at=datetime(2020, 1, 1, tzinfo=UTC))


async def test_a_catch_up_file_comes_direct_and_the_gfs_is_not_asked(tmp_path):
    """A newcomer's old gallery file (one reader): straight from a holder
    household over a direct link — the GFS cache is not asked, and nothing
    is uploaded to it for this one reader."""
    blob = _blob("g.webp", b"pic", item_id="g-1")
    gfs = _Gfs({_addr(blob): blob})
    f = _fetcher(tmp_path, gfs)
    name = _L("g.webp", item_id="g-1")
    direct = _Direct(tmp_path, {name: b"pic"})
    f.attach_direct(direct)
    await _recv(
        f,
        SPACE,
        _wire("g.webp", blob),
        ["api/media/g.webp"],
        item_id="g-1",
        hint=_OLD_GALLERY,
    )
    await asyncio.wait_for(f.drain(), timeout=5)
    assert direct.asked == [name]
    assert gfs.fetches == []
    assert (tmp_path / name).read_bytes() == b"pic"


async def test_a_catch_up_file_no_holder_delivers_falls_back_to_the_cache(tmp_path):
    blob = _blob("g.webp", b"pic", item_id="g-1")
    gfs = _Gfs({_addr(blob): blob})
    f = _fetcher(tmp_path, gfs)
    direct = _Direct(tmp_path)
    f.attach_direct(direct)
    await _recv(
        f,
        SPACE,
        _wire("g.webp", blob),
        ["api/media/g.webp"],
        item_id="g-1",
        hint=_OLD_GALLERY,
    )
    await asyncio.wait_for(f.drain(), timeout=5)
    assert len(direct.asked) == 1 and len(gfs.fetches) >= 1
    assert (tmp_path / _L("g.webp", item_id="g-1")).read_bytes() == b"pic"


async def test_a_live_items_file_comes_from_the_cache_only(tmp_path):
    """New content many households read: the GFS cache, never a holder."""
    blob = _blob("a.webp", b"x")
    gfs = _Gfs({_addr(blob): blob})
    f = _fetcher(tmp_path, gfs)
    direct = _Direct(tmp_path, {_L("a.webp"): b"x"})
    f.attach_direct(direct)
    await _recv(f, SPACE, _wire("a.webp", blob), ["api/media/a.webp"])
    await asyncio.wait_for(f.drain(), timeout=5)
    assert direct.asked == []
    assert len(gfs.fetches) == 1


async def test_a_view_the_cache_misses_goes_direct_before_on_demand(tmp_path):
    """A view: the cache first (fast while it holds the file); a miss —
    the cache let it go — asks a holder directly, before v_83."""
    blob = _blob("a.webp", b"x")
    gfs = _Gfs({})
    f = _fetcher(tmp_path, gfs)
    direct = _Direct(tmp_path, {_L("a.webp"): b"x"})
    f.attach_direct(direct)
    await _recv(f, SPACE, _wire("a.webp", blob), ["api/media/a.webp"], prefetch=False)
    assert await f.ensure_local(_L("a.webp"))
    assert len(gfs.fetches) >= 1 and direct.asked == [_L("a.webp")]


async def test_the_host_archive_scan_fetches_direct(tmp_path):
    """The host's archive catching up a missed file is one reader too."""
    blob = _blob("v.webm", b"y" * 10)
    gfs = _Gfs({})
    f = _fetcher(
        tmp_path,
        gfs,
        conns=[_Conn("g", "https://g")],
        insts=(),
        gfs_space=True,
        host=True,
    )
    await _recv(f, SPACE, _wire("v.webm", blob), ["api/media/v.webm"])
    await _settle(f)  # on arrival (live): the cache — which missed
    asked = len(gfs.fetches)
    direct = _Direct(tmp_path, {_L("v.webm"): b"y" * 10})
    f.attach_direct(direct)
    assert await f.archive_scan() == 1
    await _settle(f)
    assert direct.asked == [_L("v.webm")]
    assert len(gfs.fetches) == asked


async def test_b1_an_upload_that_would_not_fit_anyway_evicts_nothing(tmp_path):
    """Fable B1: eviction for an upload is all or nothing — a declared size
    the synced files can't make room for removes none of them."""
    f = _fetcher(tmp_path, _Gfs({}))
    a = _held(f, tmp_path, "a.webp", item_id="1", size=100)
    assert await f.evict_for_upload(10_000) == 0
    assert (tmp_path / a).exists()
    assert await f.evict_for_upload(50) == 100
    assert not (tmp_path / a).exists()


async def test_b2_a_space_hosted_since_the_count_is_never_evicted(tmp_path):
    """Fable B2: the host role is read again at eviction — a household that
    became the space's host after the count keeps every file."""
    f = _fetcher(tmp_path, _Gfs({}))
    name = _held(f, tmp_path, "a.webp", item_id="1", size=100)
    await f._ledger()
    f._federation.own_instance_id = SPACE_HOST  # now it acts as host
    f._spaces.gfs = True
    assert await f.evict_for_upload(50) == 0
    assert (tmp_path / name).exists()


async def test_b3_evicted_bytes_are_free_at_once(tmp_path):
    """Fable B3: what an eviction frees is told to the storage service."""
    f = _fetcher(tmp_path, _Gfs({}))
    storage = _Storage(free=0)
    f.attach_storage(storage)
    _held(f, tmp_path, "a.webp", item_id="1", size=100)
    await f.evict_for_upload(50)
    assert storage.freed == [100]


# ── v_97: a file in pieces over a direct link (coordinator 2026-11-28) ────


class _DirectPieces(_Direct):
    """A holder over a direct link that holds some pieces (by address): the
    sealed bytes the GFS cache would hold, as ``SpaceMediaDirect`` returns
    them once checked."""

    def __init__(self, tmp_path, pieces: dict[str, bytes]):
        super().__init__(tmp_path)
        self.pieces = pieces
        self.piece_asks: list[tuple[str, str, str]] = []

    async def fetch_piece(self, ref, *, address, scope_id, hint):
        loc = open_space_media_hint(
            parse_hint_wire(hint),
            media_key=KEY,
            scope="channel",
            scope_id=scope_id,
            blob_id=address,
        )
        self.piece_asks.append((address, scope_id, loc.filename))
        return self.pieces.get(address)


async def test_a_view_the_cache_missed_takes_a_big_file_direct_piece_by_piece(
    tmp_path,
):
    """A file over 8 MiB the cache let go: each piece from a holder over a
    direct link, asked by its address with a hint naming exactly that piece
    (``filename#i/N``), opened under its piece name, joined and checked
    against the whole file's checksum — byte-identical."""
    data = os.urandom(BIG_SIZE)
    wire, blobs, addrs = _pieced("v.webm", data)
    gfs = _Gfs({})
    f = _fetcher(tmp_path, gfs, conns=[_Conn("g", "https://g")])
    direct = _DirectPieces(tmp_path, blobs)
    f.attach_direct(direct)
    await _recv_pieced(f, wire)
    name = _sc("v.webm", data)
    assert await f.ensure_local(name, timeout_s=30) is True
    assert (tmp_path / name).read_bytes() == data
    assert direct.piece_asks == [
        (addrs[i], CHANNEL_ID, piece_aad_name("v.webm", i, 3)) for i in range(3)
    ]
    assert direct.asked == []  # never asked for as one file
    assert not (tmp_path / ".partial" / f"pieces-{name}").exists()


async def test_a_direct_fetch_cut_short_resumes_with_only_the_missing_pieces(
    tmp_path,
):
    """The holder delivers piece 0, then nothing (its link dropped): piece
    0 is kept, and only pieces 1 and 2 come from the cache — nothing is
    fetched twice."""
    data = os.urandom(BIG_SIZE)
    wire, blobs, addrs = _pieced("v.webm", data)
    gfs = _Gfs({a: b for a, b in blobs.items() if a != addrs[0]})
    f = _fetcher(tmp_path, gfs, conns=[_Conn("g", "https://g")])
    direct = _DirectPieces(tmp_path, {addrs[0]: blobs[addrs[0]]})
    await _recv_pieced(f, wire)
    await _settle(f)  # the arrival's sync (the cache, which missed piece 0)
    gfs.fetches.clear()
    f._misses.clear()
    f.attach_direct(direct)
    name = _sc("v.webm", data)
    assert await f.ensure_local(name, timeout_s=30) is True
    assert (tmp_path / name).read_bytes() == data
    assert [a for a, _s, _n in direct.piece_asks] == [addrs[0], addrs[1]]
    # The cache: piece 0 first (missed), then — after the holder — only
    # the two pieces still missing.
    asked = list(dict.fromkeys(b for _u, b in gfs.fetches))
    assert asked == [addrs[0], addrs[1], addrs[2]]
    assert sum(b == addrs[1] for _u, b in gfs.fetches) == 1


async def test_two_fetches_of_one_big_file_share_its_part_directory_in_turn(
    tmp_path,
):
    """Fable M2: two fetches of the same file in pieces at once (a view and
    the archive scan) take its part directory one after the other — the
    second finds the file joined and asks for nothing (it used to fetch
    every piece again and race the first one's join and clean-up)."""
    data = os.urandom(BIG_SIZE)
    wire, blobs, _addrs = _pieced("v.webm", data)
    f = _fetcher(tmp_path, _Gfs({}), conns=[_Conn("g", "https://g")])
    gate = asyncio.Event()

    class _Slow(_DirectPieces):
        async def fetch_piece(self, ref, *, address, scope_id, hint):
            await gate.wait()
            return await super().fetch_piece(
                ref, address=address, scope_id=scope_id, hint=hint
            )

    direct = _Slow(tmp_path, blobs)
    f.attach_direct(direct)
    await _recv_pieced(f, wire)
    await _settle(f)
    name = _sc("v.webm", data)
    ref = await f._refs.get(name)
    path = tmp_path / name
    first = asyncio.create_task(f._direct_pieced(ref, path))
    second = asyncio.create_task(f._direct_pieced(ref, path))
    await asyncio.sleep(0.01)
    gate.set()
    assert await first is True and await second is True
    assert len(direct.piece_asks) == 3
    assert path.read_bytes() == data


async def test_a_wrong_piece_from_a_holder_is_refused_and_nothing_written(tmp_path):
    """A holder (a key holder) answers piece 1 with piece 0's bytes: it does
    not open under piece 1's name — nothing is joined from it."""
    data = os.urandom(BIG_SIZE)
    wire, blobs, addrs = _pieced("v.webm", data)
    f = _fetcher(tmp_path, _Gfs({}), conns=[_Conn("g", "https://g")])
    forged = dict(blobs)
    forged[addrs[1]] = blobs[addrs[0]]
    f.attach_direct(_DirectPieces(tmp_path, forged))
    await _recv_pieced(f, wire)
    name = _sc("v.webm", data)
    assert await f.ensure_local(name, timeout_s=30) is False
    assert not (tmp_path / name).exists()


async def test_a_catch_up_big_file_comes_direct_first(tmp_path):
    """One reader's big file (the host archive's scan): direct from a
    holder first, the GFS cache not asked at all."""
    data = os.urandom(BIG_SIZE)
    wire, blobs, _addrs = _pieced("v.webm", data)
    gfs = _Gfs(blobs)
    f = _fetcher(tmp_path, gfs, conns=[_Conn("g", "https://g")])
    direct = _DirectPieces(tmp_path, blobs)
    f.attach_direct(direct)
    await _recv_pieced(f, wire)
    name = _sc("v.webm", data)
    assert await f._fetch_task(name, single=True) == "stored"
    assert gfs.fetches == []
    assert (tmp_path / name).read_bytes() == data
