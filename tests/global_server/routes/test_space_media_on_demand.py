"""Space media on demand over HTTP (v_83) — real GFS app, real SQLite, real
client; the holder household is a fake socket that answers the way a
household does (a signed ``PUT /gfs/media/serve/{ticket}`` or a decline)."""

from __future__ import annotations

import asyncio
import hashlib
import os
import time

import aiohttp
import orjson
import pytest
from aiohttp.test_utils import TestClient, TestServer

from socialhome.canonical_json import canonical_bytes
from socialhome.crypto import b64url_encode, ed25519_public_key, sign_ed25519
from socialhome.domain.gfs_space_media import (
    AUTH_CHANNEL,
    PIECE_PROOF_HEADER,
    SCOPE_CHANNEL,
    SPACE_MEDIA_AUTH_HEADER,
    PieceProof,
    SpaceMediaClaim,
    SpaceMediaUploadAuth,
    piece_address,
    pieced_file_address,
    space_media_address,
)
from socialhome.domain.gfs_space_media_on_demand import serve_signing_body
from socialhome.gfs_channel import channel_pk_of
from socialhome.global_server import space_media_on_demand as od_mod
from socialhome.global_server.app_keys import (
    gfs_channel_repo_key,
    gfs_fed_repo_key,
    gfs_space_media_auth_key,
    gfs_space_media_on_demand_key,
    gfs_space_media_store_key,
    gfs_ws_registry_key,
)
from socialhome.global_server.blob_store import BLOB_OVERHEAD
from socialhome.global_server.channels import ChannelEpochTooSoon
from socialhome.global_server.config import GfsConfig, SpaceMediaOnDemandConfig
from socialhome.global_server.domain import ClientInstance, GfsSpaceMedia
from socialhome.global_server.server import create_gfs_app
from socialhome.moment_public_media import PAD_BUCKETS
from socialhome.space_media_hint import SpaceMediaLocator, seal_space_media_hint

SEED = os.urandom(32)
PK = ed25519_public_key(SEED)
HOST_SEED = os.urandom(32)
SEAT_SEED = os.urandom(32)
HOST = "host"
SEAT = "seat"
OTHER = "other"
CHANNEL = "1e" * 16
CHANNEL2 = "2e" * 16
CHANNEL_SEED = os.urandom(32)
#: Since v_96 the one media scope is a space's channel (owner decision Q5):
#: the tests' default scope is the channel, whose seat (HOST) is the holder
#: this server may ask.
SPACE = CHANNEL
SCOPE_SPACE = SCOPE_CHANNEL
SMALL = PAD_BUCKETS[1] + BLOB_OVERHEAD


class _HolderWS:
    """A household's socket as the registry sees it: frames go to a queue."""

    def __init__(self) -> None:
        self.closed = False
        self.frames: asyncio.Queue[dict] = asyncio.Queue()
        self.count = 0

    async def send_str(self, data: str) -> None:
        self.count += 1
        self.frames.put_nowait(orjson.loads(data))

    async def send_bytes(self, data: bytes) -> None:  # pragma: no cover
        raise AssertionError("a media request is never a binary frame")

    async def close(self, **_kw) -> None:
        self.closed = True


def _cfg(**over) -> SpaceMediaOnDemandConfig:
    base = {"stream_wait_seconds": 5, "coalesce_seconds": 30}
    base.update(over)
    return SpaceMediaOnDemandConfig(**base)


@pytest.fixture
async def gfs(tmp_dir, request):
    params = getattr(request, "param", None) or {}
    cfg = GfsConfig(
        host="127.0.0.1",
        port=0,
        base_url="http://gfs.test",
        data_dir=str(tmp_dir),
        instance_id="gfs-test",
        space_media_on_demand=_cfg(**params.get("od", {})),
        **params.get("cfg", {}),
    )
    app = create_gfs_app(cfg)
    async with TestClient(TestServer(app)) as tc:
        fed = app[gfs_fed_repo_key]
        for iid, seed in (
            (HOST, HOST_SEED),
            (SEAT, SEAT_SEED),
            (OTHER, os.urandom(32)),
        ):
            await fed.upsert_instance(
                ClientInstance(
                    instance_id=iid,
                    display_name=iid,
                    public_key=ed25519_public_key(seed).hex(),
                    status="active",
                )
            )
        channels = app[gfs_channel_repo_key]
        now = int(time.time())
        await channels.register(
            CHANNEL,
            channel_suite="ed25519",
            channel_pk=channel_pk_of(CHANNEL_SEED),
            now=now,
        )
        await channels.set_epoch(CHANNEL, 3, expected=None, now=now)
        await channels.add_subscriber(CHANNEL, HOST, pass_epoch=3, now=now)
        # A second channel, where only SEAT holds a seat.
        await channels.register(
            CHANNEL2,
            channel_suite="ed25519",
            channel_pk=channel_pk_of(CHANNEL_SEED),
            now=now,
        )
        await channels.set_epoch(CHANNEL2, 3, expected=None, now=now)
        await channels.add_subscriber(CHANNEL2, SEAT, pass_epoch=3, now=now)
        tc.app_ = app
        yield tc


async def _connect(tc, iid: str, *, serves: bool = True) -> _HolderWS:
    ws = _HolderWS()
    await tc.app_[gfs_ws_registry_key].register(iid, ws, media_serve=serves)
    return ws


def _hint(blob_id: str, scope=SCOPE_SPACE, scope_id=SPACE) -> dict:
    return seal_space_media_hint(
        media_key=os.urandom(32),
        scope=scope,
        scope_id=scope_id,
        blob_id=blob_id,
        epoch=1,
        locator=SpaceMediaLocator(item_id="post", origin="author", filename="p.webp"),
    )


async def _want(tc, blob_id: str, scope=SCOPE_SPACE, scope_id=SPACE, *, reader=0):
    """One reader's request; *reader* picks its own network (10.<n>.0.1)
    — readers are separate households, each under its own budgets."""
    return await tc.post(
        f"/gfs/media/{blob_id}/wanted",
        json={
            "scope": scope,
            "scope_id": scope_id,
            "hint": _hint(blob_id, scope, scope_id),
        },
        headers={"X-Forwarded-For": f"10.{reader}.0.1"},
    )


def _serve_headers(iid: str, seed: bytes, ticket: str, op: str = "serve") -> dict:
    ts = int(time.time())
    sig = sign_ed25519(seed, canonical_bytes(serve_signing_body(iid, ticket, ts, op)))
    return {
        "X-SH-Instance": iid,
        "X-SH-Timestamp": str(ts),
        "X-SH-Signature": b64url_encode(sig),
        "Content-Type": "application/octet-stream",
    }


def _auth(blob: bytes, blob_id: str, addr_suite: str = "sm1") -> str:
    now = int(time.time())
    claim = SpaceMediaClaim(
        scope=SCOPE_SPACE,
        scope_id=SPACE,
        blob_id=blob_id,
        size=len(blob),
        expires_at=now + 86_400,
        ts=now,
        addr_suite=addr_suite,
    )
    sig = sign_ed25519(CHANNEL_SEED, claim.channel_signing_bytes())
    return SpaceMediaUploadAuth(
        claim=claim, kind=AUTH_CHANNEL, sig=b64url_encode(sig), sig_suite="ed25519"
    ).to_header()


async def _answer(tc, ws: _HolderWS, iid: str, seed: bytes, blob: bytes, *, auth=True):
    """Wait for one request and serve *blob* (what a household does)."""
    frame = await asyncio.wait_for(ws.frames.get(), 5)
    headers = _serve_headers(iid, seed, frame["ticket"])
    if auth and frame["mode"] == "cache":
        headers[SPACE_MEDIA_AUTH_HEADER] = _auth(blob, frame["blob_id"])
    resp = await tc.put(
        f"/gfs/media/serve/{frame['ticket']}", data=blob, headers=headers
    )
    return frame, resp.status, await resp.json()


def _blob(scope=SCOPE_SPACE, scope_id=SPACE) -> tuple[bytes, str]:
    data = os.urandom(SMALL)
    return data, space_media_address(scope, scope_id, data)


async def _mark_stored(tc, blob_id: str, *, ago: int, scope=SCOPE_SPACE, sid=SPACE):
    """The cache stored *blob_id* *ago* seconds ago and dropped it since."""
    now = int(time.time())
    await tc.app_[gfs_space_media_on_demand_key]._demand.note_dropped(
        [
            GfsSpaceMedia(
                blob_id=blob_id,
                size=SMALL,
                created_at=now - ago,
                expires_at=now - ago + 10,
                last_fetched_at=now - ago,
                scope_kind=scope,
                scope_id=sid,
            )
        ],
        now=now,
    )


# ── Cache or stream ──────────────────────────────────────────────────────


async def test_a_cached_blob_is_answered_from_the_cache(gfs):
    data, bid = _blob()
    store = gfs.app_[gfs_space_media_store_key]
    await store.put(
        scope_kind=SCOPE_SPACE,
        scope_id=SPACE,
        blob_id=bid,
        data=data,
        expires_at=int(time.time()) + 3600,
    )
    ws = await _connect(gfs, HOST)
    resp = await _want(gfs, bid)
    assert resp.status == 200
    assert await resp.read() == data
    assert resp.headers["Cache-Control"] == "no-store"
    assert ws.count == 0


async def test_old_content_streams_and_nothing_is_stored(gfs):
    """Never stored here (or long ago): the holder streams it, the reader
    gets the exact bytes, the cache keeps nothing, nor may a CDN."""
    data, bid = _blob()
    ws = await _connect(gfs, HOST)
    reader = asyncio.create_task(_want(gfs, bid))
    frame, status, body = await _answer(gfs, ws, HOST, HOST_SEED, data)
    resp = await reader
    assert frame["mode"] == "stream"
    assert (status, body) == (200, {"stored": False})
    assert resp.status == 200 and await resp.read() == data
    assert resp.headers["Cache-Control"] == "no-store"
    assert await gfs.app_[gfs_space_media_store_key].read(bid) is None


async def test_the_holder_learns_no_reader(gfs):
    """The request names the blob, its scope, the sealed hint and a ticket
    — no reader address, bucket or identity."""
    data, bid = _blob()
    ws = await _connect(gfs, HOST)
    reader = asyncio.create_task(_want(gfs, bid))
    frame, _, _ = await _answer(gfs, ws, HOST, HOST_SEED, data)
    await reader
    assert set(frame) == {
        "type",
        "ticket",
        "scope",
        "scope_id",
        "blob_id",
        "mode",
        "hint",
    }
    assert set(frame["hint"]) == {"suite", "epoch", "ct"}
    assert "127.0.0.1" not in orjson.dumps(frame).decode()


async def test_fresh_content_is_re_uploaded_into_the_cache(gfs):
    data, bid = _blob()
    await _mark_stored(gfs, bid, ago=3600)
    ws = await _connect(gfs, HOST)
    reader = asyncio.create_task(_want(gfs, bid))
    frame, status, body = await _answer(gfs, ws, HOST, HOST_SEED, data)
    assert frame["mode"] == "cache"
    assert (status, body) == (200, {"stored": True})
    assert await (await reader).read() == data
    # Every later reader is served from the cache — the plain GET too.
    resp = await gfs.get(f"/gfs/media/{bid}")
    assert resp.status == 200 and await resp.read() == data
    stats = await gfs.app_[gfs_space_media_on_demand_key].stats()
    assert stats["reuploads"] == 1 and stats["streams_served"] == 1


async def test_a_not_yet_keyed_writer_epoch_streams_and_stores_nothing(
    gfs, monkeypatch
):
    """F6: the holder's cache authorization names an epoch the channel has
    not keyed yet ("not yet", not a refusal): the reader still gets the
    stream, nothing is stored — never a 500 after the bytes arrived."""
    data, bid = _blob()
    await _mark_stored(gfs, bid, ago=3600)

    async def not_yet(*_a, **_kw):
        raise ChannelEpochTooSoon(30)

    monkeypatch.setattr(
        type(gfs.app_[gfs_space_media_auth_key]), "authorize_upload", not_yet
    )
    ws = await _connect(gfs, HOST)
    reader = asyncio.create_task(_want(gfs, bid))
    frame, status, body = await _answer(gfs, ws, HOST, HOST_SEED, data)
    assert frame["mode"] == "cache"
    assert (status, body) == (200, {"stored": False})
    assert await (await reader).read() == data


@pytest.mark.parametrize(
    "gfs", [{"cfg": {"space_media_max_bytes": SMALL}}], indirect=True
)
async def test_a_full_cache_streams_fresh_content_and_stores_nothing(gfs):
    store = gfs.app_[gfs_space_media_store_key]
    filler, fid = _blob()
    await store.put(
        scope_kind=SCOPE_SPACE,
        scope_id=SPACE,
        blob_id=fid,
        data=filler,
        expires_at=int(time.time()) + 3600,
    )
    data, bid = _blob()
    await _mark_stored(gfs, bid, ago=60)
    ws = await _connect(gfs, HOST)
    reader = asyncio.create_task(_want(gfs, bid))
    frame, _status, body = await _answer(gfs, ws, HOST, HOST_SEED, data)
    assert frame["mode"] == "stream"
    assert body == {"stored": False}
    assert await (await reader).read() == data
    assert await store.read(bid) is None
    assert await store.read(fid) == filler


@pytest.mark.parametrize(
    "gfs", [{"od": {"cache_after_requests": 3, "coalesce_seconds": 1}}], indirect=True
)
async def test_content_requested_n_times_gets_cached(gfs, monkeypatch):
    """Old content streams — until it is asked for the Nth time within the
    window: then it is re-uploaded into the cache."""
    data, bid = _blob()
    ws = await _connect(gfs, HOST)
    svc = gfs.app_[gfs_space_media_on_demand_key]
    modes = []
    for _ in range(3):
        reader = asyncio.create_task(_want(gfs, bid))
        frame, _, _ = await _answer(gfs, ws, HOST, HOST_SEED, data)
        modes.append(frame["mode"])
        assert await (await reader).read() == data
        # The session lingers coalesce_seconds; let it go.
        for s in list(svc._sessions.values()):
            svc._close(s)
    assert modes == ["stream", "stream", "cache"]
    assert await gfs.app_[gfs_space_media_store_key].read(bid) == data


# ── Coalescing ───────────────────────────────────────────────────────────


async def test_fifty_readers_share_one_stream(gfs):
    data, bid = _blob()
    ws = await _connect(gfs, HOST)
    readers = [asyncio.create_task(_want(gfs, bid, reader=n)) for n in range(50)]
    await asyncio.sleep(0.2)
    _, status, _ = await _answer(gfs, ws, HOST, HOST_SEED, data)
    assert status == 200
    bodies = [await (await r).read() for r in readers]
    assert all(b == data for b in bodies)
    assert ws.count == 1


async def test_fifty_readers_share_one_re_upload(gfs):
    data, bid = _blob()
    await _mark_stored(gfs, bid, ago=60)
    ws = await _connect(gfs, HOST)
    readers = [asyncio.create_task(_want(gfs, bid, reader=n)) for n in range(50)]
    await asyncio.sleep(0.2)
    frame, _, body = await _answer(gfs, ws, HOST, HOST_SEED, data)
    assert (frame["mode"], body) == ("cache", {"stored": True})
    assert all([await (await r).read() == data for r in readers])
    assert ws.count == 1


async def test_a_reader_right_after_a_stream_joins_it_without_a_new_request(gfs):
    data, bid = _blob()
    ws = await _connect(gfs, HOST)
    first = asyncio.create_task(_want(gfs, bid))
    await _answer(gfs, ws, HOST, HOST_SEED, data)
    assert await (await first).read() == data
    again = await _want(gfs, bid)
    assert await again.read() == data
    assert ws.count == 1


# ── Clean misses, bounded ────────────────────────────────────────────────


async def test_an_offline_holder_is_a_clean_miss_and_a_repeat_asks_nobody(gfs):
    _, bid = _blob()
    started = time.monotonic()
    resp = await _want(gfs, bid)
    assert resp.status == 404
    assert resp.headers["Cache-Control"] == "no-store"
    assert time.monotonic() - started < 5
    # The holder comes online, but a repeat inside the window asks nobody.
    ws = await _connect(gfs, HOST)
    assert (await _want(gfs, bid)).status == 404
    assert ws.count == 0


@pytest.mark.parametrize("gfs", [{"od": {"stream_wait_seconds": 2}}], indirect=True)
async def test_a_holder_that_never_answers_is_a_bounded_miss(gfs, monkeypatch):
    monkeypatch.setattr(od_mod, "HOLDER_START_TIMEOUT_S", 1.0)
    _, bid = _blob()
    ws = await _connect(gfs, HOST)
    started = time.monotonic()
    resp = await _want(gfs, bid)
    assert resp.status == 404
    assert time.monotonic() - started < 4
    assert ws.count == 1


async def test_a_decline_is_a_miss_at_once(gfs):
    _, bid = _blob()
    ws = await _connect(gfs, HOST)
    reader = asyncio.create_task(_want(gfs, bid))
    frame = await asyncio.wait_for(ws.frames.get(), 5)
    started = time.monotonic()
    resp = await gfs.post(
        f"/gfs/media/serve/{frame['ticket']}/decline",
        headers=_serve_headers(HOST, HOST_SEED, frame["ticket"], "decline"),
    )
    assert resp.status == 200
    assert (await reader).status == 404
    assert time.monotonic() - started < 2


async def test_a_holder_without_the_label_is_never_asked(gfs):
    _, bid = _blob()
    ws = await _connect(gfs, HOST, serves=False)
    assert (await _want(gfs, bid)).status == 404
    assert ws.count == 0


async def test_other_bytes_never_reach_a_reader_whole_and_are_not_stored(gfs):
    _data, bid = _blob()
    await _mark_stored(gfs, bid, ago=60)
    ws = await _connect(gfs, HOST)
    reader = asyncio.create_task(_want(gfs, bid))
    _, status, _ = await _answer(gfs, ws, HOST, HOST_SEED, os.urandom(SMALL))
    assert status == 422
    resp = await reader
    # Cut short of Content-Length: the client never sees a whole body.
    with pytest.raises(aiohttp.ClientPayloadError):
        await resp.read()
    assert await gfs.app_[gfs_space_media_store_key].read(bid) is None


async def test_only_the_household_asked_may_serve(gfs):
    data, bid = _blob()
    ws = await _connect(gfs, HOST)
    reader = asyncio.create_task(_want(gfs, bid))
    frame = await asyncio.wait_for(ws.frames.get(), 5)
    resp = await gfs.put(
        f"/gfs/media/serve/{frame['ticket']}",
        data=data,
        headers=_serve_headers(SEAT, SEAT_SEED, frame["ticket"]),
    )
    assert resp.status == 403
    bad = _serve_headers(HOST, HOST_SEED, frame["ticket"])
    bad["X-SH-Signature"] = b64url_encode(b"x" * 64)
    assert (
        await gfs.put(f"/gfs/media/serve/{frame['ticket']}", data=data, headers=bad)
    ).status == 401
    ok = await gfs.put(
        f"/gfs/media/serve/{frame['ticket']}",
        data=data,
        headers=_serve_headers(HOST, HOST_SEED, frame["ticket"]),
    )
    assert ok.status == 200
    assert await (await reader).read() == data
    assert (
        await gfs.put(
            "/gfs/media/serve/" + "0" * 32,
            data=data,
            headers=_serve_headers(HOST, HOST_SEED, "0" * 32),
        )
    ).status == 404


# ── Scopes ───────────────────────────────────────────────────────────────


async def test_a_channel_is_served_by_its_seated_key_holders_only(gfs):
    data, bid = _blob(SCOPE_CHANNEL, CHANNEL2)
    host_ws = await _connect(gfs, HOST)
    other_ws = await _connect(gfs, OTHER)
    seat_ws = await _connect(gfs, SEAT)
    reader = asyncio.create_task(_want(gfs, bid, SCOPE_CHANNEL, CHANNEL2))
    frame, status, _ = await _answer(gfs, seat_ws, SEAT, SEAT_SEED, data)
    assert (frame["scope"], frame["scope_id"], status) == (SCOPE_CHANNEL, CHANNEL2, 200)
    assert await (await reader).read() == data
    assert host_ws.count == 0 and other_ws.count == 0


async def test_an_unlisted_scope_or_bad_body_asks_nobody(gfs):
    ws = await _connect(gfs, HOST)
    _, bid = _blob(scope_id="3e" * 16)
    assert (await _want(gfs, bid, SCOPE_CHANNEL, "3e" * 16)).status == 404
    resp = await gfs.post(f"/gfs/media/{bid}/wanted", json={"scope": "space"})
    assert resp.status == 422
    assert ws.count == 0


@pytest.mark.parametrize("gfs", [{"od": {"prefix_wanted_per_hour": 2}}], indirect=True)
async def test_one_reader_prefix_is_bounded(gfs):
    for _ in range(2):
        _, bid = _blob()
        assert (await _want(gfs, bid)).status == 404
    _, bid = _blob()
    resp = await _want(gfs, bid)
    assert resp.status == 429
    assert resp.headers["Retry-After"] == "600"


@pytest.mark.parametrize("gfs", [{"od": {"enabled": False}}], indirect=True)
async def test_off_is_a_miss_and_not_advertised(gfs):
    _, bid = _blob()
    assert (await _want(gfs, bid)).status == 404
    info = await (await gfs.get("/gfs/info")).json()
    assert "on_demand" not in info["capabilities"]["space_media"]


# ── Review regressions (adversarial round 1) ─────────────────────────────


async def test_concurrent_readers_never_open_a_second_session(gfs):
    """Review H1: readers arriving while the first one is being decided
    share its session — one holder request, everybody served (repeated:
    the race was intermittent)."""
    ws = await _connect(gfs, HOST)
    for round_ in range(5):
        data, bid = _blob()
        readers = [
            asyncio.create_task(_want(gfs, bid, reader=n + 10 * round_))
            for n in range(10)
        ]
        _, status, _ = await _answer(gfs, ws, HOST, HOST_SEED, data)
        assert status == 200
        assert all([await (await r).read() == data for r in readers])
        assert ws.frames.empty()
    assert ws.count == 5


async def test_a_junk_hint_never_makes_a_blob_dark(gfs):
    """Review M1: a reader without the key sends a junk hint first; the
    holder declines it as ``bad_hint`` and the GFS asks again with the next
    reader's hint — the real reader is served, nothing is marked missing."""
    data, bid = _blob()
    ws = await _connect(gfs, HOST)
    junk = asyncio.create_task(_want(gfs, bid, reader=1))
    first = await asyncio.wait_for(ws.frames.get(), 5)
    real = asyncio.create_task(_want(gfs, bid, reader=2))
    await asyncio.sleep(0.2)
    resp = await gfs.post(
        f"/gfs/media/serve/{first['ticket']}/decline",
        json={"reason": "bad_hint"},
        headers=_serve_headers(HOST, HOST_SEED, first["ticket"], "decline"),
    )
    assert resp.status == 200
    second = await asyncio.wait_for(ws.frames.get(), 5)
    assert second["ticket"] == first["ticket"]
    assert second["hint"] != first["hint"]
    ok = await gfs.put(
        f"/gfs/media/serve/{second['ticket']}",
        data=data,
        headers=_serve_headers(HOST, HOST_SEED, second["ticket"]),
    )
    assert ok.status == 200
    assert await (await real).read() == data
    assert await (await junk).read() == data


async def test_only_junk_hints_leave_the_blob_askable(gfs):
    _, bid = _blob()
    ws = await _connect(gfs, HOST)
    reader = asyncio.create_task(_want(gfs, bid))
    frame = await asyncio.wait_for(ws.frames.get(), 5)
    await gfs.post(
        f"/gfs/media/serve/{frame['ticket']}/decline",
        json={"reason": "bad_hint"},
        headers=_serve_headers(HOST, HOST_SEED, frame["ticket"], "decline"),
    )
    assert (await reader).status == 404
    # Not marked missing: the next reader asks the holder again.
    again = asyncio.create_task(_want(gfs, bid))
    await asyncio.wait_for(ws.frames.get(), 5)
    again.cancel()


async def test_a_serve_signature_is_not_a_decline(gfs):
    """Review L4: the signed body names the operation."""
    _, bid = _blob()
    ws = await _connect(gfs, HOST)
    reader = asyncio.create_task(_want(gfs, bid))
    frame = await asyncio.wait_for(ws.frames.get(), 5)
    resp = await gfs.post(
        f"/gfs/media/serve/{frame['ticket']}/decline",
        headers=_serve_headers(HOST, HOST_SEED, frame["ticket"], "serve"),
    )
    assert resp.status == 401
    reader.cancel()


async def test_a_second_serve_of_one_ticket_is_refused(gfs):
    """Review L1: the first PUT claims the ticket before any await."""
    data, bid = _blob()
    ws = await _connect(gfs, HOST)
    reader = asyncio.create_task(_want(gfs, bid))
    frame = await asyncio.wait_for(ws.frames.get(), 5)
    url = f"/gfs/media/serve/{frame['ticket']}"
    puts = await asyncio.gather(
        gfs.put(
            url, data=data, headers=_serve_headers(HOST, HOST_SEED, frame["ticket"])
        ),
        gfs.put(
            url, data=data, headers=_serve_headers(HOST, HOST_SEED, frame["ticket"])
        ),
    )
    assert sorted(p.status for p in puts) == [200, 409]
    assert await (await reader).read() == data


# ── Review regressions (adversarial round 2) ─────────────────────────────


@pytest.mark.parametrize(
    "gfs", [{"od": {"scope_stream_bytes_per_hour": SMALL * 8}}], indirect=True
)
async def test_a_reader_past_its_stream_share_never_makes_a_holder_send(gfs):
    """Review N2: the opener's prefix share (1/8 of the scope's budget) is
    checked BEFORE any holder is asked — no holder seals and sends bytes
    that would be refused, and the blob is not marked missing."""
    ws = await _connect(gfs, HOST)
    data, bid = _blob()
    reader = asyncio.create_task(_want(gfs, bid, reader=7))
    await _answer(gfs, ws, HOST, HOST_SEED, data)
    assert await (await reader).read() == data
    _, other = _blob()
    resp = await _want(gfs, other, reader=7)
    assert resp.status == 429
    assert ws.count == 1
    # Another reader is not limited by that one's share, and the blob was
    # not marked missing.
    other_reader = asyncio.create_task(_want(gfs, other, reader=8))
    await asyncio.wait_for(ws.frames.get(), 5)
    other_reader.cancel()


async def test_a_quota_refusal_ends_the_session_at_once(gfs, monkeypatch):
    """Review N1: a holder's bytes refused by a budget race end the session
    (never a session hanging forever, its slot leaked)."""
    svc = gfs.app_[gfs_space_media_on_demand_key]

    async def refuse(_self, _session, _size):
        return False

    monkeypatch.setattr(od_mod.GfsSpaceMediaOnDemand, "charge_stream", refuse)
    data, bid = _blob()
    ws = await _connect(gfs, HOST)
    reader = asyncio.create_task(_want(gfs, bid))
    frame = await asyncio.wait_for(ws.frames.get(), 5)
    resp = await gfs.put(
        f"/gfs/media/serve/{frame['ticket']}",
        data=data,
        headers=_serve_headers(HOST, HOST_SEED, frame["ticket"]),
    )
    assert resp.status == 429
    assert (await reader).status == 404
    for _ in range(50):
        if not svc._sessions:
            break
        await asyncio.sleep(0.05)
    assert svc._sessions == {}
    assert svc._recent == {}


async def test_one_reader_prefix_has_one_hint_in_a_session(gfs):
    """Review N3: joiners from one prefix can't fill the hint slots."""
    ws = await _connect(gfs, HOST)
    _, bid = _blob()
    readers = [asyncio.create_task(_want(gfs, bid, reader=3)) for _ in range(4)]
    await asyncio.wait_for(ws.frames.get(), 5)
    svc = gfs.app_[gfs_space_media_on_demand_key]
    (session,) = svc._sessions.values()
    assert len(session.hints) == 1
    for r in readers:
        r.cancel()


# ── #1317 independent review ──────────────────────────────────────────────


async def test_a_cached_answer_is_bounded_by_a_reader_deadline(gfs, monkeypatch):
    """#1317 review 7: a cached blob is written under a deadline too — a
    reader that stops reading can't hold it."""
    data, bid = _blob()
    await gfs.app_[gfs_space_media_store_key].put(
        scope_kind=SCOPE_SPACE,
        scope_id=SPACE,
        blob_id=bid,
        data=data,
        expires_at=int(time.time()) + 3600,
    )
    monkeypatch.setattr(
        od_mod.GfsSpaceMediaOnDemand, "cached_deadline", lambda _self, _size: 0.0
    )
    resp = await _want(gfs, bid)
    with pytest.raises(aiohttp.ClientPayloadError):
        await resp.read()


@pytest.mark.parametrize("gfs", [{"od": {"stream_wait_seconds": 8}}], indirect=True)
async def test_readers_on_a_node_without_the_claim_poll_once_and_stop_with_it(
    gfs, monkeypatch
):
    """#1317 review 8: readers waiting for another node's re-upload share
    ONE poll of the shared cache, which stops as soon as that claim ends
    (the other node streamed, or nobody answered) — not 0.5 s per reader
    for the whole wait."""
    _data, bid = _blob()
    await _mark_stored(gfs, bid, ago=60)
    svc = gfs.app_[gfs_space_media_on_demand_key]
    now = int(time.time())
    await svc._demand.note_request(bid, SCOPE_SPACE, SPACE, now=now, window_s=3600)
    # Another node holds the one re-upload.
    assert await svc._demand.claim(bid, SCOPE_SPACE, SPACE, now=now, hold_s=60)
    reads = {"n": 0}
    store_cls = type(gfs.app_[gfs_space_media_store_key])
    real_read = store_cls.read

    async def counting_read(self, blob_id, **kw):
        if blob_id == bid:
            reads["n"] += 1
        return await real_read(self, blob_id, **kw)

    monkeypatch.setattr(store_cls, "read", counting_read)
    started = time.monotonic()
    readers = [asyncio.create_task(_want(gfs, bid, reader=n)) for n in range(3)]
    await asyncio.sleep(2.0)
    await svc._demand.release_claim(bid, SCOPE_SPACE, SPACE, until=now + 60)
    statuses = [(await r).status for r in readers]
    assert statuses == [404, 404, 404]
    assert time.monotonic() - started < 4.5
    # One poller (≈ every 0.5 s) plus each reader's first look.
    assert reads["n"] <= 10


# ── v_97 pieces: a holder serves a piece with its proof ──────────────────


def _piece() -> tuple[list[bytes], PieceProof, str]:
    pieces = [os.urandom(SMALL) for _ in range(3)]
    proof = PieceProof(
        manifest=tuple(hashlib.sha256(p).hexdigest() for p in pieces), index=2
    )
    addr = piece_address(
        pieced_file_address(SCOPE_SPACE, SPACE, proof.manifest), proof.index
    )
    return pieces, proof, addr


async def _answer_piece(
    tc, ws, blob: bytes, proof: PieceProof | str, *, claim_suite: str = "sm1p"
):
    frame = await asyncio.wait_for(ws.frames.get(), 5)
    headers = _serve_headers(HOST, HOST_SEED, frame["ticket"])
    headers[PIECE_PROOF_HEADER] = proof if isinstance(proof, str) else proof.to_header()
    if frame["mode"] == "cache":
        headers[SPACE_MEDIA_AUTH_HEADER] = _auth(
            blob, frame["blob_id"], addr_suite=claim_suite
        )
    resp = await tc.put(
        f"/gfs/media/serve/{frame['ticket']}", data=blob, headers=headers
    )
    return frame, resp.status, await resp.json()


async def test_a_piece_is_streamed_when_its_proof_places_it(gfs):
    pieces, proof, addr = _piece()
    ws = await _connect(gfs, HOST)
    reader = asyncio.create_task(_want(gfs, addr))
    _frame, status, body = await _answer_piece(gfs, ws, pieces[2], proof)
    resp = await reader
    assert (status, body) == (200, {"stored": False})
    assert resp.status == 200 and await resp.read() == pieces[2]


async def test_a_re_uploaded_piece_is_stored_under_its_proof(gfs):
    pieces, proof, addr = _piece()
    await _mark_stored(gfs, addr, ago=60)
    ws = await _connect(gfs, HOST)
    reader = asyncio.create_task(_want(gfs, addr))
    frame, status, body = await _answer_piece(gfs, ws, pieces[2], proof)
    resp = await reader
    assert frame["mode"] == "cache"
    assert (status, body) == (200, {"stored": True})
    assert await resp.read() == pieces[2]
    assert await gfs.app_[gfs_space_media_store_key].read(addr) == pieces[2]


async def test_a_wrong_piece_with_a_proof_never_reaches_a_reader_whole(gfs):
    pieces, proof, addr = _piece()
    await _mark_stored(gfs, addr, ago=60)
    ws = await _connect(gfs, HOST)
    reader = asyncio.create_task(_want(gfs, addr))
    # The right proof with other bytes, and a proof of another index.
    _, status, _ = await _answer_piece(gfs, ws, pieces[1], proof)
    assert status == 422
    resp = await reader
    with pytest.raises(aiohttp.ClientPayloadError):
        await resp.read()
    assert await gfs.app_[gfs_space_media_store_key].read(addr) is None


async def test_a_malformed_piece_proof_is_refused_before_any_byte(gfs):
    pieces, _proof, addr = _piece()
    ws = await _connect(gfs, HOST)
    reader = asyncio.create_task(_want(gfs, addr))
    _, status, body = await _answer_piece(gfs, ws, pieces[2], "garbage")
    assert (status, body) == (422, {"error": "bad_piece_proof"})
    reader.cancel()


async def test_a_piece_under_an_sm1_claim_is_streamed_never_stored(gfs):
    """The serve's claim must say what the body is: a proof with an sm1
    claim (or the reverse) is never stored."""
    pieces, proof, addr = _piece()
    await _mark_stored(gfs, addr, ago=60)
    ws = await _connect(gfs, HOST)
    reader = asyncio.create_task(_want(gfs, addr))
    frame, status, body = await _answer_piece(
        gfs, ws, pieces[2], proof, claim_suite="sm1"
    )
    resp = await reader
    assert frame["mode"] == "cache"
    assert (status, body) == (200, {"stored": False})
    assert await resp.read() == pieces[2]
    assert await gfs.app_[gfs_space_media_store_key].read(addr) is None
