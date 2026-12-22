"""Integration tests for opaque private-space channels (v_51).

Real GFS app, real SQLite, real aiohttp client + WebSocket. A channel is a
random id + a channel key the server pins on first registration; nothing the
server stores or relays names a space, a space key or an owner household.
"""

from __future__ import annotations

import asyncio
import json
import os
import time
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from socialhome.crypto import (
    b64url_decode,
    b64url_encode,
    derive_instance_id,
    ed25519_public_key,
    sign_ed25519,
)
from socialhome.domain.gfs_channel import (
    CHANNEL_FRAME_KEYS,
    CHANNEL_ROUTES,
    ChannelPublishAnonRequest,
    ChannelSubscribeRequest,
    ChannelUnsubscribeRequest,
    valid_ring_id,
)
from socialhome.gfs_channel import (
    channel_pk_of,
    derive_channel_seed,
    issue_channel_pass,
    issue_channel_writer_key,
    new_channel_id,
    sign_notice,
    sign_publish_anon,
    sign_register,
    sign_unregister,
)
from socialhome.global_server import envelope_relay
from socialhome.global_server.app_keys import (
    gfs_channel_repo_key,
    gfs_channel_service_key,
    gfs_db_key,
    gfs_envelope_queue_repo_key,
    gfs_fan_out_key,
    gfs_fed_repo_key,
    gfs_ws_registry_key,
)
from socialhome.global_server.channels import (
    CHANNEL_ANON_MAX_BYTES_PER_MINUTE_PER_ADDRESS,
    CHANNEL_ANON_MAX_PER_MINUTE_PER_ADDRESS,
    CHANNEL_ANON_PER_NODE_FLOOR,
    CHANNEL_PUBLISH_MAX_BYTES_PER_MINUTE,
    CHANNEL_PUBLISH_MAX_PER_MINUTE,
    CHANNEL_PUBLISH_MAX_PER_MINUTE_LEGACY,
    CHANNEL_PUBLISH_MAX_PER_MINUTE_PER_WRITER_KEY,
    CHANNEL_REGISTER_MAX_PER_MINUTE_PER_IP,
    CHANNEL_ROUTE_MAX_PER_MINUTE_PER_IP,
    FAN_OUT_TARGETS_TTL_S,
    SUBSCRIBE_NOT_YET_RETRY_S,
    ByteBudget,
    ChannelBusy,
    ChannelRateLimited,
    _is_channel_path,
)
from socialhome.global_server.config import GfsConfig
from socialhome.global_server.domain import ClientInstance
from socialhome.global_server.server import create_gfs_app
from tests.http_harness import AsyncTestClient

GFS_ID = "gfs-node-a"
SPACE_SEED = os.urandom(32)
SPACE_PK = ed25519_public_key(SPACE_SEED)
SPACE_ID = "private-space-0f3c"
CT = "bm9uY2U:Y2hhbm5lbC1pdGVtLWNpcGhlcnRleHQ"


class _Household:
    def __init__(self) -> None:
        self.seed = os.urandom(32)
        self.pk = ed25519_public_key(self.seed)
        self.instance_id = derive_instance_id(self.pk)

    def instance(self) -> ClientInstance:
        return ClientInstance(
            instance_id=self.instance_id,
            display_name="H",
            public_key=self.pk.hex(),
            status="active",
        )

    def hello(self) -> dict:
        ts = int(datetime.now(UTC).timestamp())
        sig = sign_ed25519(self.seed, f"{self.instance_id}|{ts}".encode())
        return {
            "type": "hello",
            "instance_id": self.instance_id,
            "ts": ts,
            "sig": b64url_encode(sig),
        }


def _now(delta_s: int = 0) -> str:
    return (datetime.now(UTC) + timedelta(seconds=delta_s)).isoformat()


class _Channel:
    def __init__(self) -> None:
        self.id = new_channel_id()
        self.seed = derive_channel_seed(SPACE_SEED, SPACE_ID, self.id)
        self.pk = channel_pk_of(self.seed)

    def register(self, **kw) -> dict:
        return sign_register(
            channel_seed=self.seed,
            channel_id=self.id,
            gfs_instance_id=kw.pop("gfs_instance_id", GFS_ID),
            ts=kw.pop("ts", _now()),
            **kw,
        ).to_wire()

    def notice(self, epoch: int, wkc=None, *, pin: bool = True, **kw) -> dict:
        """A channel-key-signed notice; like a household's, it pins the
        epoch's channel writer key unless ``pin=False``."""
        if wkc is None and pin:
            wkc = self.writer(epoch).writer_key_cert
        return sign_notice(
            channel_seed=kw.pop("seed", self.seed),
            channel_id=self.id,
            gfs_instance_id=GFS_ID,
            ts=kw.pop("ts", _now()),
            epoch=epoch,
            writer_key_cert=wkc,
        ).to_wire()

    def passport(self, h: _Household, epoch: int):
        return issue_channel_pass(
            channel_seed=self.seed, channel_id=self.id, epoch=epoch, instance_pk=h.pk
        )

    def writer(self, epoch: int):
        return issue_channel_writer_key(
            space_seed=SPACE_SEED, space_id=SPACE_ID, channel_id=self.id, epoch=epoch
        )


def _subscribe_body(ch: _Channel, h: _Household, epoch: int, *, passport=None) -> dict:
    req = ChannelSubscribeRequest(
        instance_id=h.instance_id,
        gfs_instance_id=GFS_ID,
        channel_id=ch.id,
        ts=_now(),
        signature="",
        channel_pass=passport or ch.passport(h, epoch),
    )
    canonical = json.dumps(
        req.signing_payload(), separators=(",", ":"), sort_keys=True
    ).encode()
    return replace(
        req, signature=b64url_encode(sign_ed25519(h.seed, canonical))
    ).to_wire()


def _anon_body(
    ch: _Channel,
    epoch: int,
    *,
    writer_seed: bytes | None = None,
    ts: str = "",
    ring_class: str | None = None,
) -> dict:
    grant = ch.writer(epoch)
    seed = writer_seed or b64url_decode(grant.writer_seed)
    req = ChannelPublishAnonRequest(
        gfs_instance_id=GFS_ID,
        channel_id=ch.id,
        ts=ts or _now(),
        nonce=b64url_encode(os.urandom(16)),
        epoch=epoch,
        payload=CT,
        writer_sig="",
        writer_sig_suite="ed25519",
        ring_class=ring_class,
    )
    return sign_publish_anon(req, writer_seed=seed).to_wire()


@pytest.fixture
async def gfs(tmp_dir, request):
    # ``indirect`` params override config fields (e.g. instance_id_aliases).
    overrides = getattr(request, "param", None) or {}
    cfg = GfsConfig(
        host="127.0.0.1",
        port=0,
        base_url="http://gfs.test",
        data_dir=str(tmp_dir),
        instance_id=overrides.get("instance_id", GFS_ID),
        instance_id_aliases=overrides.get("instance_id_aliases", ()),
        cluster_enabled=False,
        cluster_node_id=GFS_ID,
        cluster_peers=(),
    )
    app = create_gfs_app(cfg)
    async with AsyncTestClient(app) as tc:
        fed = app[gfs_fed_repo_key]
        tc.app_ = app
        tc.member = _Household()
        tc.other = _Household()
        tc.outsider = _Household()
        for h in (tc.member, tc.other, tc.outsider):
            await fed.upsert_instance(h.instance())
            await fed.mark_relay_seen(h.instance_id, at=int(time.time()))
        tc.ch = _Channel()
        yield tc


async def _ready(gfs, epoch: int = 3, wkc=None) -> None:
    resp = await gfs.post("/gfs/channels/register", json=gfs.ch.register())
    assert resp.status_code == 201, resp.text
    resp = await gfs.post("/gfs/channels/epoch", json=gfs.ch.notice(epoch, wkc))
    assert resp.status_code == 200, resp.text


async def _seat(gfs, h: _Household, epoch: int = 3) -> None:
    resp = await gfs.post(
        "/gfs/channels/subscribe", json=_subscribe_body(gfs.ch, h, epoch)
    )
    assert resp.status_code == 200, resp.text


async def _wait_connected(app, instance_id: str) -> None:
    registry = app[gfs_ws_registry_key]
    for _ in range(200):
        if registry.is_connected(instance_id):
            return
        await asyncio.sleep(0.01)
    raise AssertionError("never connected")


async def _queued(gfs, h: _Household) -> list:
    await gfs.app_[gfs_fan_out_key].wait_idle()
    return await gfs.app_[gfs_envelope_queue_repo_key].list_for(h.instance_id, now=0)


def _advance(gfs, seconds: int) -> None:
    svc = gfs.app_[gfs_channel_service_key]
    base = time.time()
    svc._clock = lambda: base + seconds


async def _refused(resp) -> None:
    assert resp.status_code == 403
    assert resp.json() == {"error": "not authorized for this channel"}


# ── Routes carry no identifier in the path ───────────────────────────────


def test_every_channel_route_keeps_ids_out_of_the_url() -> None:
    for route in CHANNEL_ROUTES:
        assert "{" not in route
        assert _is_channel_path(route)
    assert not _is_channel_path("/gfs/member-publish")


async def test_gfs_info_advertises_private_channels(gfs) -> None:
    resp = await gfs.get("/gfs/info")
    body = resp.json()
    assert body["capabilities"]["private_channels"] is True


# ── Registration and pins ────────────────────────────────────────────────


async def test_register_pins_on_first_use_and_refreshes(gfs) -> None:
    resp = await gfs.post("/gfs/channels/register", json=gfs.ch.register())
    assert resp.status_code == 201
    assert resp.json() == {"status": "registered"}
    resp = await gfs.post("/gfs/channels/register", json=gfs.ch.register())
    assert resp.status_code == 200
    assert resp.json() == {"status": "refreshed"}
    row = await gfs.app_[gfs_channel_repo_key].get(gfs.ch.id)
    assert row.channel_pk == gfs.ch.pk


@pytest.mark.security
async def test_another_key_for_a_pinned_id_is_refused_there_is_no_repin(gfs) -> None:
    await _ready(gfs)
    squatter = os.urandom(32)
    body = sign_register(
        channel_seed=squatter, channel_id=gfs.ch.id, gfs_instance_id=GFS_ID, ts=_now()
    ).to_wire()
    resp = await gfs.post("/gfs/channels/register", json=body)
    assert resp.status_code == 409
    row = await gfs.app_[gfs_channel_repo_key].get(gfs.ch.id)
    assert row.channel_pk == gfs.ch.pk
    # A re-pin field is not a feature: the body is malformed.
    body = {**gfs.ch.register(), "repin_cert": {"anything": 1}}
    resp = await gfs.post("/gfs/channels/register", json=body)
    assert resp.status_code == 400


async def test_registration_stops_at_the_server_wide_cap(gfs) -> None:
    """C2: a per-address budget alone lets many addresses grow the table
    without bound — a server-wide cap answers 503."""
    svc = gfs.app_[gfs_channel_service_key]
    svc._max_channels = 3
    for _ in range(3):
        resp = await gfs.post("/gfs/channels/register", json=_Channel().register())
        assert resp.status_code == 201
    resp = await gfs.post("/gfs/channels/register", json=_Channel().register())
    assert resp.status_code == 503
    # Refreshing a channel that exists still works at the cap.
    first = _Channel()
    svc._max_channels = 4
    assert (
        await gfs.post("/gfs/channels/register", json=first.register())
    ).status_code == 201
    assert (
        await gfs.post("/gfs/channels/register", json=first.register())
    ).status_code == 200


@pytest.mark.security
async def test_register_needs_proof_of_possession(gfs) -> None:
    body = gfs.ch.register()
    body["channel_pk"] = channel_pk_of(os.urandom(32))
    await _refused(await gfs.post("/gfs/channels/register", json=body))
    assert await gfs.app_[gfs_channel_repo_key].get(gfs.ch.id) is None


@pytest.mark.security
async def test_register_is_bound_to_this_server_and_fresh(gfs) -> None:
    await _refused(
        await gfs.post(
            "/gfs/channels/register", json=gfs.ch.register(gfs_instance_id="other")
        )
    )
    await _refused(
        await gfs.post("/gfs/channels/register", json=gfs.ch.register(ts=_now(-900)))
    )


async def test_register_is_rate_limited_per_address(gfs) -> None:
    for _ in range(CHANNEL_REGISTER_MAX_PER_MINUTE_PER_IP):
        resp = await gfs.post("/gfs/channels/register", json=_Channel().register())
        assert resp.status_code == 201
    resp = await gfs.post("/gfs/channels/register", json=_Channel().register())
    assert resp.status_code == 429


@pytest.mark.security
async def test_a_refresh_of_a_known_channel_spends_no_register_budget(gfs) -> None:
    """An owner re-registers (refreshes) every channel it runs on a reconnect
    or restart — many at once for a household with many channel spaces.
    That is no new row: it does not spend the per-address register budget,
    which bounds new channels only. A new one past the budget is still 429."""
    known = [_Channel() for _ in range(CHANNEL_REGISTER_MAX_PER_MINUTE_PER_IP)]
    for ch in known:
        resp = await gfs.post("/gfs/channels/register", json=ch.register())
        assert resp.status_code == 201
    for ch in known:  # the burst of refreshes
        resp = await gfs.post("/gfs/channels/register", json=ch.register())
        assert resp.status_code == 200
    resp = await gfs.post("/gfs/channels/register", json=_Channel().register())
    assert resp.status_code == 429
    # Past the spent budget a known id is still judged on its key: another
    # key is 409 (no re-pin), a bad signature 403 — neither is a 429.
    other = _Channel()
    other.id = known[0].id
    resp = await gfs.post("/gfs/channels/register", json=other.register())
    assert resp.status_code == 409
    body = known[1].register()
    body["channel_sig"] = known[2].register()["channel_sig"]
    resp = await gfs.post("/gfs/channels/register", json=body)
    assert resp.status_code == 403


async def test_a_body_naming_a_space_is_malformed(gfs) -> None:
    body = gfs.ch.register()
    body["space_id"] = SPACE_ID
    resp = await gfs.post("/gfs/channels/register", json=body)
    assert resp.status_code == 400


# ── Epoch notices ────────────────────────────────────────────────────────


async def test_epoch_rises_by_one_per_minute_without_any_owner(gfs) -> None:
    await _ready(gfs, epoch=10)
    repo = gfs.app_[gfs_channel_repo_key]
    # Too soon: 429 with when to retry.
    resp = await gfs.post("/gfs/channels/epoch", json=gfs.ch.notice(11))
    assert resp.status_code == 429
    assert 1 <= int(resp.headers["Retry-After"]) <= 60
    assert (await repo.get(gfs.ch.id)).epoch == 10
    _advance(gfs, 61)
    resp = await gfs.post("/gfs/channels/epoch", json=gfs.ch.notice(11, ts=_now(61)))
    assert resp.status_code == 200
    row = await repo.get(gfs.ch.id)
    assert (row.epoch, row.epoch_prev) == (11, 10)
    # A jump of 5 needs 5 minutes; a replay of an older notice changes nothing.
    resp = await gfs.post("/gfs/channels/epoch", json=gfs.ch.notice(16, ts=_now(61)))
    assert resp.status_code == 429
    resp = await gfs.post("/gfs/channels/epoch", json=gfs.ch.notice(9, ts=_now(61)))
    assert resp.status_code == 200
    assert (await repo.get(gfs.ch.id)).epoch == 11


@pytest.mark.security
async def test_a_forged_or_misaddressed_notice_is_refused(gfs) -> None:
    await _ready(gfs)
    await _refused(
        await gfs.post(
            "/gfs/channels/epoch", json=gfs.ch.notice(4, seed=os.urandom(32))
        )
    )
    other = _Channel()
    await _refused(await gfs.post("/gfs/channels/epoch", json=other.notice(1)))


@pytest.mark.security
async def test_first_notice_is_bounded_by_the_ceiling(gfs) -> None:
    resp = await gfs.post("/gfs/channels/register", json=gfs.ch.register())
    assert resp.status_code == 201
    # Channel epochs carry a secret 40-bit offset, so a large first epoch is
    # normal — only one near the 64-bit ceiling is refused.
    resp = await gfs.post("/gfs/channels/epoch", json=gfs.ch.notice(2**41))
    assert resp.status_code == 200
    other = _Channel()
    resp = await gfs.post("/gfs/channels/register", json=other.register())
    assert resp.status_code == 201
    await _refused(await gfs.post("/gfs/channels/epoch", json=other.notice(2**62 + 1)))


async def test_a_notice_carrying_a_publish_mode_is_malformed(gfs) -> None:
    """v_90 — there is one publish mode: a pre-v_90 notice that still names
    one is a 400, and the channel keeps its epoch."""
    await _ready(gfs)
    body = {**gfs.ch.notice(3), "publish_mode": "strict"}
    resp = await gfs.post("/gfs/channels/epoch", json=body)
    assert resp.status_code == 400
    assert (await gfs.app_[gfs_channel_repo_key].get(gfs.ch.id)).epoch == 3


@pytest.mark.security
async def test_a_notice_reports_what_the_server_holds(gfs) -> None:
    """C1: another key holder stepping the epoch locks writers out; the
    answer to the owner's next notice shows it the server is past it."""
    await _ready(gfs, epoch=3)
    _advance(gfs, 61)
    assert (
        await gfs.post("/gfs/channels/epoch", json=gfs.ch.notice(4, ts=_now(61)))
    ).status_code == 200
    _advance(gfs, 122)
    assert (
        await gfs.post("/gfs/channels/epoch", json=gfs.ch.notice(5, ts=_now(122)))
    ).status_code == 200
    # The owner, still at 3, announces: told the server holds 5.
    resp = await gfs.post("/gfs/channels/epoch", json=gfs.ch.notice(3, ts=_now(122)))
    assert resp.status_code == 200
    body = resp.json()
    assert body["epoch"] == 5 and body["writer_pk"] is None
    # Members' publishes at 3 are refused now — the lock-out the owner heals.
    await _refused(
        await gfs.post("/gfs/channels/publish-anon", json=_anon_body(gfs.ch, 3))
    )


async def test_writer_key_is_pinned_only_at_the_current_epoch(gfs) -> None:
    resp = await gfs.post("/gfs/channels/register", json=gfs.ch.register())
    assert resp.status_code == 201
    resp = await gfs.post("/gfs/channels/epoch", json=gfs.ch.notice(3, pin=False))
    assert resp.status_code == 200
    repo = gfs.app_[gfs_channel_repo_key]
    ahead = gfs.ch.writer(5).writer_key_cert
    resp = await gfs.post("/gfs/channels/epoch", json=gfs.ch.notice(5, ahead))
    assert resp.status_code == 429
    assert (await repo.get(gfs.ch.id)).writer_pk_for(5) is None
    now = gfs.ch.writer(3).writer_key_cert
    resp = await gfs.post("/gfs/channels/epoch", json=gfs.ch.notice(3, now))
    assert resp.status_code == 200
    assert (await repo.get(gfs.ch.id)).writer_pk_for(3) == now.writer_pk


async def test_the_next_epochs_writer_key_is_pinned_while_its_notice_waits(gfs) -> None:
    """F6: the owner rotated within a minute of the last raise, so its
    notice for the next epoch is 429 (the one-epoch-a-minute step) — but
    the notice IS verified, so its writer key for that next epoch (the one
    every cert, pass and publish is already admitted at) is pinned at once.
    Members publishing at the new epoch right after their rekey are taken,
    under that verified key — never a 403 their authors are told about.
    The epoch itself still waits for the step; only the next epoch is
    pinned early, and a forged key still gets the uniform refusal."""
    await _ready(gfs, epoch=3)
    await _seat(gfs, gfs.other)
    repo = gfs.app_[gfs_channel_repo_key]
    resp = await gfs.post("/gfs/channels/epoch", json=gfs.ch.notice(4))
    assert resp.status_code == 429
    row = await repo.get(gfs.ch.id)
    assert row.epoch == 3  # the step bound still holds
    assert row.writer_pk_for(4) == gfs.ch.writer(4).writer_key_cert.writer_pk
    assert row.writer_pk_for(3) == gfs.ch.writer(3).writer_key_cert.writer_pk
    resp = await gfs.post("/gfs/channels/publish-anon", json=_anon_body(gfs.ch, 4))
    assert resp.status_code == 200, resp.text
    assert len(await _queued(gfs, gfs.other)) == 1
    # Still the current epoch's key too.
    resp = await gfs.post("/gfs/channels/publish-anon", json=_anon_body(gfs.ch, 3))
    assert resp.status_code == 200, resp.text
    # A forged key for the next epoch: the uniform refusal.
    await _refused(
        await gfs.post(
            "/gfs/channels/publish-anon",
            json=_anon_body(gfs.ch, 4, writer_seed=os.urandom(32)),
        )
    )
    # Two ahead is never pinned early.
    resp = await gfs.post("/gfs/channels/epoch", json=gfs.ch.notice(5))
    assert resp.status_code == 429
    assert (await repo.get(gfs.ch.id)).writer_pk_for(5) is None
    await _refused(
        await gfs.post("/gfs/channels/publish-anon", json=_anon_body(gfs.ch, 5))
    )
    # The notice lands after the step: the same key, nothing changes.
    _advance(gfs, 61)
    resp = await gfs.post("/gfs/channels/epoch", json=gfs.ch.notice(4, ts=_now(61)))
    assert resp.status_code == 200
    assert resp.json()["writer_pk"] == gfs.ch.writer(4).writer_key_cert.writer_pk


async def test_an_early_pin_drops_the_pin_two_epochs_back(gfs) -> None:
    """The accepted trade-off of the early pin (two slots, no migration):
    pinning the next epoch moves the current pin to ``prev`` and drops the
    one before — up to a minute sooner than when the notice lands. An item
    still sealed two epochs back is refused (fail closed; its author keeps
    Retry), only after two rotations within the 600 s grace."""
    await _ready(gfs, epoch=3)
    _advance(gfs, 61)
    resp = await gfs.post("/gfs/channels/epoch", json=gfs.ch.notice(4, ts=_now(61)))
    assert resp.status_code == 200
    resp = await gfs.post("/gfs/channels/epoch", json=gfs.ch.notice(5, ts=_now(61)))
    assert resp.status_code == 429  # pinned early
    row = await gfs.app_[gfs_channel_repo_key].get(gfs.ch.id)
    assert row.writer_pk_for(5) is not None and row.writer_pk_for(4) is not None
    assert row.writer_pk_for(3) is None
    await _refused(
        await gfs.post(
            "/gfs/channels/publish-anon", json=_anon_body(gfs.ch, 3, ts=_now(61))
        )
    )


async def test_a_notice_without_a_writer_key_pins_nothing_early(gfs) -> None:
    await _ready(gfs, epoch=3)
    resp = await gfs.post("/gfs/channels/epoch", json=gfs.ch.notice(4, pin=False))
    assert resp.status_code == 429
    assert (await gfs.app_[gfs_channel_repo_key].get(gfs.ch.id)).writer_pk_for(
        4
    ) is None


# ── Seats ────────────────────────────────────────────────────────────────


@pytest.mark.security
async def test_subscribe_needs_a_pass_for_this_household_and_an_open_epoch(gfs) -> None:
    await _ready(gfs, epoch=3)
    # Someone else's pass.
    body = _subscribe_body(
        gfs.ch, gfs.outsider, 3, passport=gfs.ch.passport(gfs.member, 3)
    )
    await _refused(await gfs.post("/gfs/channels/subscribe", json=body))
    # A pass from a key that is not the pinned one.
    forged = issue_channel_pass(
        channel_seed=os.urandom(32),
        channel_id=gfs.ch.id,
        epoch=3,
        instance_pk=gfs.outsider.pk,
    )
    body = _subscribe_body(gfs.ch, gfs.outsider, 3, passport=forged)
    await _refused(await gfs.post("/gfs/channels/subscribe", json=body))
    # A closed epoch.
    await _refused(
        await gfs.post(
            "/gfs/channels/subscribe", json=_subscribe_body(gfs.ch, gfs.member, 1)
        )
    )
    await _seat(gfs, gfs.member, 3)


async def test_a_pass_for_an_epoch_not_open_yet_is_a_429_not_a_refusal(gfs) -> None:
    """The owner rotated twice within a minute: its notice for the newest
    epoch waits out the one-epoch-a-minute bound (429) while members already
    hold passes for it. Such a pass — valid, AHEAD of the open epochs, or
    for a channel whose first notice has not landed — is "not yet": 429 with
    ``Retry-After``, so the household retries, never a 403 it gives up on.
    A closed (older) epoch stays a refusal."""
    resp = await gfs.post("/gfs/channels/register", json=gfs.ch.register())
    assert resp.status_code == 201
    # No notice yet: nothing is open, the pass is not yet usable.
    resp = await gfs.post(
        "/gfs/channels/subscribe", json=_subscribe_body(gfs.ch, gfs.member, 3)
    )
    assert resp.status_code == 429
    assert int(resp.headers["Retry-After"]) == SUBSCRIBE_NOT_YET_RETRY_S
    resp = await gfs.post("/gfs/channels/epoch", json=gfs.ch.notice(3))
    assert resp.status_code == 200
    # Open: 3 and 4; 5 is ahead — not yet: open once the notice for 5 may
    # land, two steps (2 x 60 s) after the raise to 3 just now.
    resp = await gfs.post(
        "/gfs/channels/subscribe", json=_subscribe_body(gfs.ch, gfs.member, 5)
    )
    assert resp.status_code == 429
    assert 110 <= int(resp.headers["Retry-After"]) <= 120
    # "Not yet" creates nothing: no seat row.
    repo = gfs.app_[gfs_channel_repo_key]
    assert not await repo.has_subscription(gfs.ch.id, gfs.member.instance_id)
    # A closed epoch: refused.
    await _refused(
        await gfs.post(
            "/gfs/channels/subscribe", json=_subscribe_body(gfs.ch, gfs.member, 1)
        )
    )


async def test_a_subscribe_to_a_channel_not_registered_here_is_not_yet(gfs) -> None:
    """A fresh channel's grant can reach a member before the owner's
    register lands on this server (or after the owner retired it): no 403
    the member gives up on, but 429 + Retry-After — it retries, and drops
    the retry once its grant moves on. Only after identity verification."""
    body = _subscribe_body(gfs.ch, gfs.member, 3)  # gfs.ch never registered
    resp = await gfs.post("/gfs/channels/subscribe", json=body)
    assert resp.status_code == 429
    assert int(resp.headers["Retry-After"]) == SUBSCRIBE_NOT_YET_RETRY_S
    repo = gfs.app_[gfs_channel_repo_key]
    assert await repo.get(gfs.ch.id) is None
    # An unknown household still gets the plain refusal, never the 429.
    stranger = _subscribe_body(gfs.ch, _Household(), 3)
    await _refused(await gfs.post("/gfs/channels/subscribe", json=stranger))


async def test_unsubscribe_drops_the_seat(gfs) -> None:
    await _ready(gfs)
    await _seat(gfs, gfs.member)
    req = ChannelUnsubscribeRequest(
        instance_id=gfs.member.instance_id,
        gfs_instance_id=GFS_ID,
        channel_id=gfs.ch.id,
        ts=_now(),
        signature="",
    )
    canonical = json.dumps(
        req.signing_payload(), separators=(",", ":"), sort_keys=True
    ).encode()
    body = replace(
        req, signature=b64url_encode(sign_ed25519(gfs.member.seed, canonical))
    ).to_wire()
    resp = await gfs.post("/gfs/channels/unsubscribe", json=body)
    assert resp.status_code == 200
    repo = gfs.app_[gfs_channel_repo_key]
    assert not await repo.has_subscription(gfs.ch.id, gfs.member.instance_id)


# ── instance_id_aliases: the old public id still addresses this server ──


@pytest.mark.parametrize(
    "gfs",
    [{"instance_id": "gfs-shared", "instance_id_aliases": (GFS_ID,)}],
    indirect=True,
)
async def test_every_channel_request_addressed_to_an_alias_is_accepted(gfs) -> None:
    """Every body here is signed for ``GFS_ID`` — now an alias of the
    server's new shared id: register, notice, subscribe and publish all pass,
    while a request for an unrelated id is still refused."""
    await _ready(gfs)
    await _seat(gfs, gfs.other)
    resp = await gfs.post("/gfs/channels/publish-anon", json=_anon_body(gfs.ch, 3))
    assert resp.status_code == 200, resp.text
    assert len(await _queued(gfs, gfs.other)) == 1
    await _refused(
        await gfs.post(
            "/gfs/channels/register", json=gfs.ch.register(gfs_instance_id="other")
        )
    )
    info = (await gfs.get("/gfs/info")).json()
    assert info["gfs_instance_id"] == "gfs-shared"
    assert info["capabilities"]["replaces"] == [GFS_ID]


# ── Publish (anonymous, the one mode) ────────────────────────────────────


async def test_the_identified_channel_publish_route_is_gone(gfs) -> None:
    """v_90 — ``/gfs/channels/publish`` (household-signed + channel cert) is
    gone; only the anonymous route stays."""
    await _ready(gfs)
    resp = await gfs.post("/gfs/channels/publish", json={"channel_id": gfs.ch.id})
    assert resp.status_code in (404, 405)
    assert "/gfs/channels/publish" not in CHANNEL_ROUTES


async def test_publish_fans_out_an_identity_free_frame(gfs) -> None:
    await _ready(gfs)
    await _seat(gfs, gfs.member)
    await _seat(gfs, gfs.other)
    async with (
        await gfs.websocket("/gfs/ws") as other_ws,
        await gfs.websocket("/gfs/ws") as pub_ws,
    ):
        await other_ws.send_json(gfs.other.hello())
        await pub_ws.send_json(gfs.member.hello())
        await _wait_connected(gfs.app_, gfs.other.instance_id)
        await _wait_connected(gfs.app_, gfs.member.instance_id)
        resp = await gfs.post("/gfs/channels/publish-anon", json=_anon_body(gfs.ch, 3))
        assert resp.status_code == 200
        frame = await asyncio.wait_for(other_ws.receive_json(), timeout=5)
        # No publisher is known, so every seat — the publisher's too — gets
        # it (the household drops its own echo).
        echo = await asyncio.wait_for(pub_ws.receive_json(), timeout=5)
    ring_id = frame.pop("ring_id")
    echo.pop("ring_id")
    assert (
        frame
        == echo
        == {
            "type": "relay",
            "channel_id": gfs.ch.id,
            "event_type": "space_item",
            "epoch": 3,
            "payload": CT,
            # v_97 — its place in the channel's ring (a v_96 household
            # ignores the two keys).
            "seq": 1,
        }
    )
    assert valid_ring_id(ring_id) == ring_id
    assert set(frame) - {"type", "seq"} == CHANNEL_FRAME_KEYS
    for leak in (gfs.member.instance_id, SPACE_ID, SPACE_PK.hex()):
        assert leak not in json.dumps(frame)


async def test_an_offline_seat_gets_the_item_queued(gfs) -> None:
    await _ready(gfs)
    await _seat(gfs, gfs.other)
    resp = await gfs.post("/gfs/channels/publish-anon", json=_anon_body(gfs.ch, 3))
    assert resp.status_code == 200
    queued = await _queued(gfs, gfs.other)
    assert [q.frame_type for q in queued] == ["relay"]
    assert queued[0].sealed["channel_id"] == gfs.ch.id
    # A non-member (no seat) gets nothing.
    assert await _queued(gfs, gfs.outsider) == []


@pytest.mark.security
async def test_the_previous_epoch_closes_after_the_grace(gfs) -> None:
    await _ready(gfs, epoch=3)
    _advance(gfs, 61)
    resp = await gfs.post("/gfs/channels/epoch", json=gfs.ch.notice(4, ts=_now(61)))
    assert resp.status_code == 200
    resp = await gfs.post("/gfs/channels/publish-anon", json=_anon_body(gfs.ch, 3))
    assert resp.status_code == 200  # within the grace
    _advance(gfs, 61 + 601)
    await _refused(
        await gfs.post(
            "/gfs/channels/publish-anon", json=_anon_body(gfs.ch, 3, ts=_now(662))
        )
    )
    # The current epoch still publishes at that time (so the refusal above
    # is the closed epoch, not the clock).
    resp = await gfs.post(
        "/gfs/channels/publish-anon", json=_anon_body(gfs.ch, 4, ts=_now(662))
    )
    assert resp.status_code == 200


@pytest.mark.security
async def test_a_seat_whose_pass_epoch_closed_receives_nothing(gfs) -> None:
    """A household removed at a rotation gets no new pass: once the grace is
    over its old seat is dead, even though the row still exists."""
    await _ready(gfs, epoch=3)
    await _seat(gfs, gfs.outsider, 3)  # will be "removed"
    _advance(gfs, 61)
    resp = await gfs.post("/gfs/channels/epoch", json=gfs.ch.notice(4, ts=_now(61)))
    assert resp.status_code == 200
    _advance(gfs, 61 + 601)
    resp = await gfs.post(
        "/gfs/channels/publish-anon", json=_anon_body(gfs.ch, 4, ts=_now(662))
    )
    assert resp.status_code == 200
    assert await _queued(gfs, gfs.outsider) == []


# ── Anonymous publish: the pin ───────────────────────────────────────────


async def test_anonymous_publish_under_the_pinned_writer_key(gfs) -> None:
    await _ready(gfs, epoch=3)
    await _seat(gfs, gfs.other)
    body = _anon_body(gfs.ch, 3)
    resp = await gfs.post("/gfs/channels/publish-anon", json=body)
    assert resp.status_code == 200, resp.text
    queued = await _queued(gfs, gfs.other)
    assert len(queued) == 1
    assert set(queued[0].sealed) == CHANNEL_FRAME_KEYS | {"seq", "ring_id"}
    # An exact replay is refused.
    await _refused(await gfs.post("/gfs/channels/publish-anon", json=body))


@pytest.mark.security
async def test_anonymous_publish_refusals(gfs) -> None:
    await _ready(gfs, epoch=3)
    # Another key than the pinned one.
    await _refused(
        await gfs.post(
            "/gfs/channels/publish-anon",
            json=_anon_body(gfs.ch, 3, writer_seed=os.urandom(32)),
        )
    )
    # No pin for that epoch.
    await _refused(
        await gfs.post("/gfs/channels/publish-anon", json=_anon_body(gfs.ch, 4))
    )
    # Identity fields are malformed, not ignored.
    body = _anon_body(gfs.ch, 3)
    body["instance_id"] = gfs.member.instance_id
    resp = await gfs.post("/gfs/channels/publish-anon", json=body)
    assert resp.status_code == 400


# ── F5: a follower holding the writer key cannot flood a channel ─────────


def _anon_req(ch: _Channel, epoch: int = 3) -> ChannelPublishAnonRequest:
    """A fresh, validly signed request (new nonce, so never a replay)."""
    return ChannelPublishAnonRequest.from_wire(_anon_body(ch, epoch))


@pytest.mark.security
async def test_one_address_is_bounded_per_channel(gfs) -> None:
    """One client address gets CHANNEL_ANON_MAX_PER_MINUTE_PER_ADDRESS
    publishes a minute into a channel; another address still gets through."""
    await _ready(gfs, epoch=3)
    svc = gfs.app_[gfs_channel_service_key]
    cap = CHANNEL_ANON_MAX_PER_MINUTE_PER_ADDRESS
    for _ in range(cap):
        await svc.publish_anon(_anon_req(gfs.ch), client_ip="203.0.113.7")
    with pytest.raises(ChannelRateLimited):
        await svc.publish_anon(_anon_req(gfs.ch), client_ip="203.0.113.7")
    await svc.publish_anon(_anon_req(gfs.ch), client_ip="198.51.100.9")
    assert cap < CHANNEL_PUBLISH_MAX_PER_MINUTE


@pytest.mark.security
async def test_one_key_holder_spreading_over_addresses_cannot_exceed_the_channel_cap(
    gfs,
) -> None:
    """The channel as a whole takes CHANNEL_PUBLISH_MAX_PER_MINUTE a
    minute whatever the addresses; another channel is unaffected."""
    await _ready(gfs, epoch=3)
    first = gfs.ch
    gfs.ch = _Channel()
    await _ready(gfs, epoch=3)
    second = gfs.ch
    svc = gfs.app_[gfs_channel_service_key]
    cap = CHANNEL_PUBLISH_MAX_PER_MINUTE
    per_ip = CHANNEL_ANON_MAX_PER_MINUTE_PER_ADDRESS
    for i in range(cap):
        # Every address stays under its own per-address bound.
        await svc.publish_anon(
            _anon_req(first), client_ip=f"10.{i // per_ip}.0.{i % per_ip}"
        )
    with pytest.raises(ChannelRateLimited):
        await svc.publish_anon(_anon_req(first), client_ip="192.0.2.250")
    await svc.publish_anon(_anon_req(second), client_ip="192.0.2.250")


@pytest.mark.security
async def test_one_key_holder_needs_five_addresses_to_fill_the_channel(gfs) -> None:
    """F5-b, resized for an active 10 000-seat space (v_97): each address
    takes a fifth of the channel's minute, so four leave an honest writer
    at least one address's share, and only five (IPv6: five /64s) fill
    the channel."""
    await _ready(gfs, epoch=3)
    svc = gfs.app_[gfs_channel_service_key]
    per_addr = CHANNEL_ANON_MAX_PER_MINUTE_PER_ADDRESS
    cap = CHANNEL_PUBLISH_MAX_PER_MINUTE
    assert (per_addr, cap) == (240, 1_200)
    assert per_addr * 5 == cap
    for a in range(4):
        for _ in range(per_addr):
            await svc.publish_anon(_anon_req(gfs.ch), client_ip=f"10.0.0.{a}")
        with pytest.raises(ChannelRateLimited):
            await svc.publish_anon(_anon_req(gfs.ch), client_ip=f"10.0.0.{a}")
    # The honest writer still gets its full share.
    for _ in range(per_addr):
        await svc.publish_anon(_anon_req(gfs.ch), client_ip="198.51.100.9")
    with pytest.raises(ChannelRateLimited):
        await svc.publish_anon(_anon_req(gfs.ch), client_ip="198.51.100.10")


@pytest.mark.security
async def test_channel_limits_are_cluster_wide(gfs) -> None:
    """F5-a: the counters live in each node; with N live nodes each admits
    ceil(L / N), so behind the round-robin balancer the cluster admits
    about L into a channel, not N × L."""
    await _ready(gfs, epoch=3)
    svc = gfs.app_[gfs_channel_service_key]
    svc._nodes = lambda: 4
    # v_97 (owner Q5 B): never below the per-node floor.
    per_addr = max(
        CHANNEL_ANON_PER_NODE_FLOOR, -(-CHANNEL_ANON_MAX_PER_MINUTE_PER_ADDRESS // 4)
    )
    for _ in range(per_addr):
        await svc.publish_anon(_anon_req(gfs.ch), client_ip="203.0.113.7")
    with pytest.raises(ChannelRateLimited):
        await svc.publish_anon(_anon_req(gfs.ch), client_ip="203.0.113.7")
    # The channel's own budget: this node's quarter of 120.
    channel_share = CHANNEL_PUBLISH_MAX_PER_MINUTE // 4
    admitted = per_addr
    a = 0
    while admitted < channel_share:
        a += 1
        for _ in range(min(per_addr, channel_share - admitted)):
            await svc.publish_anon(_anon_req(gfs.ch), client_ip=f"10.1.0.{a}")
            admitted += 1
    with pytest.raises(ChannelRateLimited):
        await svc.publish_anon(_anon_req(gfs.ch), client_ip="192.0.2.250")


@pytest.mark.security
async def test_the_writer_key_bound_is_per_channel_and_epoch(gfs) -> None:
    await _ready(gfs, epoch=3)
    svc = gfs.app_[gfs_channel_service_key]
    # Lift the aggregate / address bounds so only the key bound can answer.
    svc._channel_limiter._limit = 10 * CHANNEL_PUBLISH_MAX_PER_MINUTE_PER_WRITER_KEY
    svc._anon_ip_limiter._limit = 10 * CHANNEL_PUBLISH_MAX_PER_MINUTE_PER_WRITER_KEY
    for _ in range(CHANNEL_PUBLISH_MAX_PER_MINUTE_PER_WRITER_KEY):
        await svc.publish_anon(_anon_req(gfs.ch), client_ip="203.0.113.7")
    with pytest.raises(ChannelRateLimited):
        await svc.publish_anon(_anon_req(gfs.ch), client_ip="203.0.113.7")


@pytest.mark.security
async def test_a_refused_writer_signature_costs_no_budget(gfs) -> None:
    await _ready(gfs, epoch=3)
    svc = gfs.app_[gfs_channel_service_key]
    cap = CHANNEL_ANON_MAX_PER_MINUTE_PER_ADDRESS
    for _ in range(cap + 5):
        bad = ChannelPublishAnonRequest.from_wire(
            _anon_body(gfs.ch, 3, writer_seed=os.urandom(32))
        )
        with pytest.raises(PermissionError):
            await svc.publish_anon(bad, client_ip="203.0.113.7")
    # The address still has its whole budget.
    for _ in range(cap):
        await svc.publish_anon(_anon_req(gfs.ch), client_ip="203.0.113.7")
    with pytest.raises(ChannelRateLimited):
        await svc.publish_anon(_anon_req(gfs.ch), client_ip="203.0.113.7")


@pytest.mark.security
async def test_the_route_answers_429_past_the_address_bound(gfs) -> None:
    await _ready(gfs, epoch=3)
    svc = gfs.app_[gfs_channel_service_key]
    svc._anon_ip_limiter._limit = 1
    resp = await gfs.post("/gfs/channels/publish-anon", json=_anon_body(gfs.ch, 3))
    assert resp.status_code == 200, resp.text
    resp = await gfs.post("/gfs/channels/publish-anon", json=_anon_body(gfs.ch, 3))
    assert resp.status_code == 429


@pytest.mark.security
async def test_the_per_ip_route_limiter_covers_every_channel_route(gfs) -> None:
    assert CHANNEL_ROUTES
    for path in CHANNEL_ROUTES:
        assert _is_channel_path(path), path
    assert _is_channel_path("/gfs/channels/publish-anon")
    # Wired into the real app: past the per-IP budget the route sheds a
    # flood with 429 before any signature work.
    last = 0
    for _ in range(CHANNEL_ROUTE_MAX_PER_MINUTE_PER_IP + 1):
        resp = await gfs.post("/gfs/channels/publish-anon", json={})
        last = resp.status_code
    assert last == 429


# ── Unregister ───────────────────────────────────────────────────────────


async def test_unregister_drops_channel_and_seats(gfs) -> None:
    await _ready(gfs)
    await _seat(gfs, gfs.member)
    forged = sign_unregister(
        channel_seed=os.urandom(32),
        channel_id=gfs.ch.id,
        gfs_instance_id=GFS_ID,
        ts=_now(),
    ).to_wire()
    await _refused(await gfs.post("/gfs/channels/unregister", json=forged))
    body = sign_unregister(
        channel_seed=gfs.ch.seed,
        channel_id=gfs.ch.id,
        gfs_instance_id=GFS_ID,
        ts=_now(),
    ).to_wire()
    resp = await gfs.post("/gfs/channels/unregister", json=body)
    assert resp.status_code == 200
    repo = gfs.app_[gfs_channel_repo_key]
    assert await repo.get(gfs.ch.id) is None
    assert not await repo.has_subscription(gfs.ch.id, gfs.member.instance_id)
    # Idempotent.
    resp = await gfs.post("/gfs/channels/unregister", json=body)
    assert resp.status_code == 200


# ── Blind ────────────────────────────────────────────────────────────────


@pytest.mark.security
async def test_the_server_stores_nothing_that_names_the_space(gfs, tmp_dir) -> None:
    await _ready(gfs, epoch=3)
    await _seat(gfs, gfs.other)
    resp = await gfs.post("/gfs/channels/publish-anon", json=_anon_body(gfs.ch, 3))
    assert resp.status_code == 200
    await gfs.app_[gfs_fan_out_key].wait_idle()
    dump = (tmp_dir / "gfs.db").read_bytes()
    for wal in tmp_dir.glob("gfs.db*"):
        dump += wal.read_bytes()
    for needle in (SPACE_ID, SPACE_PK.hex(), b64url_encode(SPACE_PK)):
        assert needle.encode() not in dump
    assert gfs.ch.id.encode() in dump


# ── L2: the signed ``gfs_key`` binds a channel request to this server ────


@pytest.mark.security
async def test_a_channel_request_bound_to_another_key_is_refused(gfs) -> None:
    own = ((await gfs.get("/gfs/info")).json())["public_key"]
    await _refused(
        await gfs.post(
            "/gfs/channels/register", json=gfs.ch.register(gfs_key="cd" * 32)
        )
    )
    resp = await gfs.post("/gfs/channels/register", json=gfs.ch.register(gfs_key=own))
    assert resp.status_code == 201, resp.text


async def test_the_cluster_audience_of_a_channel_is_its_open_seats(gfs):
    """What another cluster node resolves for a forwarded channel item: the
    seats a local fan-out would reach, and nothing for an unknown channel."""
    await _ready(gfs)
    await _seat(gfs, gfs.member)
    await _seat(gfs, gfs.other)
    svc = gfs.app_[gfs_channel_service_key]
    assert sorted(await svc.audience_targets(gfs.ch.id)) == sorted(
        [gfs.member.instance_id, gfs.other.instance_id]
    )
    assert await svc.audience_targets("no-such-channel") == []


# ── T3.6: a global space's channel — 10 000 seats on one channel ─────────


#: A global space with ~200 author households and ~10 000 followers puts
#: every one of them on ONE channel (subscriber-seats plan §5).
_SCALE_SEATS = 10_000


async def _seat_many(gfs, n: int, epoch: int = 3) -> list[str]:
    """Seat *n* active, recently seen households straight through the
    database — the subscribe route's checks are covered above; this is
    about what one publish costs once they hold seats."""
    db = gfs.app_[gfs_db_key]
    now = int(time.time())
    ids = [f"{i:032x}" for i in range(n)]

    def _insert(conn) -> None:
        conn.executemany(
            "INSERT INTO client_instances(instance_id, public_key, status,"
            " relay_seen_at) VALUES(?, ?, 'active', ?)",
            [(i, "00" * 32, now) for i in ids],
        )
        conn.executemany(
            "INSERT INTO gfs_channel_subscribers(channel_id, instance_id,"
            " pass_epoch, joined_at) VALUES(?, ?, ?, ?)",
            [(gfs.ch.id, i, epoch, now) for i in ids],
        )

    await db.transact(_insert)
    return ids


class _FakeSocket:
    """A live ``/gfs/ws`` session that records what it was sent."""

    closed = False

    def __init__(self, instance_id: str, pushed: list[str]) -> None:
        self._id = instance_id
        self._pushed = pushed

    async def send_text(self, msg: str) -> None:
        assert json.loads(msg)["type"] == "relay"
        self._pushed.append(self._id)


async def _queued_counts(gfs) -> dict[str, int]:
    rows = await gfs.app_[gfs_db_key].fetchall(
        "SELECT to_instance, COUNT(*) AS n FROM gfs_envelope_queue"
        " WHERE frame_type='relay' GROUP BY to_instance"
    )
    return {r["to_instance"]: r["n"] for r in rows}


async def _publish_and_wait(gfs) -> float:
    started = time.monotonic()
    resp = await gfs.post("/gfs/channels/publish-anon", json=_anon_body(gfs.ch, 3))
    assert resp.status_code == 200, resp.text
    await gfs.app_[gfs_fan_out_key].wait_idle()
    return time.monotonic() - started


async def test_ten_thousand_seats_on_one_channel_all_get_the_item(gfs) -> None:
    """One publish reaches all 10 000 seats: the per-instance seat cap is per
    HOUSEHOLD (there is no per-channel seat cap), every seat is a fan-out
    target, a connected seat is pushed live and every other (recently seen)
    seat gets exactly one queued frame.

    Timing guards the queue path: one transaction per offline seat, each
    summing every live relay row for the server-wide cap, made an item to
    10 000 offline seats cost ~5 s and every further item 5 s more (three
    items: ~30 s). Batched it is a fraction of a second per item, so the
    channel's 120 items a minute never back its fan-out worker up."""
    await _ready(gfs)
    ids = await _seat_many(gfs, _SCALE_SEATS)
    svc = gfs.app_[gfs_channel_service_key]
    assert len(await svc.audience_targets(gfs.ch.id)) == _SCALE_SEATS

    # Half the seats hold a live socket on this node: stand-ins for 5 000
    # ``/gfs/ws`` sessions, pushed through the real registry send path.
    live = set(ids[::2])
    pushed: list[str] = []
    registry = gfs.app_[gfs_ws_registry_key]
    for instance_id in live:
        registry._by_instance[instance_id] = _FakeSocket(instance_id, pushed)
    elapsed = [await _publish_and_wait(gfs) for _ in range(3)]
    for instance_id in live:
        registry._by_instance.pop(instance_id)
    assert len(pushed) == 3 * len(live)
    assert set(pushed) == live
    queued = await _queued_counts(gfs)
    assert set(queued) == set(ids) - live
    assert set(queued.values()) == {3}
    assert sum(elapsed) < 10, elapsed


async def test_ten_thousand_offline_seats_at_a_full_relay_queue(gfs, monkeypatch):
    """At the server-wide relay cap every offline copy makes room by fair-share
    eviction (the largest holder's oldest row) — still bounded, still fast:
    the holders are ranked once per batch, not per row."""
    await _ready(gfs)
    await _seat_many(gfs, _SCALE_SEATS)
    await _publish_and_wait(gfs)
    relay = gfs.app_[gfs_envelope_queue_repo_key]
    full = await relay.relay_bytes(0)
    # The cap is exactly what the first item filled.
    monkeypatch.setattr(envelope_relay, "RELAY_QUEUE_MAX_TOTAL_BYTES", full)
    elapsed = await _publish_and_wait(gfs)
    assert await relay.relay_bytes(0) <= full
    queued = await _queued_counts(gfs)
    # The cap holds exactly as many copies as before; fair share keeps every
    # holder within one row of the others (ties among equal holders are
    # broken in id order, so one seat may hold both copies, one neither).
    assert sum(queued.values()) == _SCALE_SEATS
    assert max(queued.values()) <= 2
    assert len(queued) >= _SCALE_SEATS - 1
    assert elapsed < 10, elapsed


# ── v_97: sized for an active 10 000-seat space ──────────────────────────


def test_every_byte_budget_admits_one_largest_item_per_node_a_minute() -> None:
    """Fable review I5: on a 4-node GFS a byte budget's node share can be
    under one largest item (a ~504 KiB page sealed: up to
    MEMBER_PUBLISH_MAX_PAYLOAD_CHARS) — the page would 429 forever once
    anything else was published. The service's budgets floor each node's
    share at one such item; the second within the minute is still refused."""
    from socialhome.domain.gfs_channel import MEMBER_PUBLISH_MAX_PAYLOAD_CHARS

    big = MEMBER_PUBLISH_MAX_PAYLOAD_CHARS
    budget = ByteBudget(1024 * 1024, floor=big)
    assert budget.allow("k", 2_000, 4, now=0.0)
    assert budget.allow("k", big - 2_000, 4, now=1.0)
    assert not budget.allow("k", 1, 4, now=2.0)
    assert budget.allow("k", big, 4, now=61.5)
    # Without a floor the node share (256 KiB) holds, as before.
    plain = ByteBudget(1024 * 1024)
    assert plain.allow("k", 2_000, 4, now=0.0)
    assert not plain.allow("k", big - 2_000, 4, now=1.0)


@pytest.mark.security
async def test_one_address_cannot_spend_the_channels_shared_bytes(gfs) -> None:
    """A quarter of the channel's byte budget per address: one household
    uploading large items can't roll the ring for everyone."""
    await _ready(gfs, epoch=3)
    svc = gfs.app_[gfs_channel_service_key]
    assert CHANNEL_ANON_MAX_BYTES_PER_MINUTE_PER_ADDRESS * 4 == (
        CHANNEL_PUBLISH_MAX_BYTES_PER_MINUTE
    )
    svc._anon_ip_bytes = ByteBudget(2 * len(CT))
    for _ in range(2):
        await svc.publish_anon(_anon_req(gfs.ch), client_ip="203.0.113.7")
    with pytest.raises(ChannelRateLimited):
        await svc.publish_anon(_anon_req(gfs.ch), client_ip="203.0.113.7")
    await svc.publish_anon(_anon_req(gfs.ch), client_ip="198.51.100.9")


async def test_a_busy_channel_resolves_its_seats_once_per_few_seconds(gfs) -> None:
    """At 20 items a second a 10 000-seat channel must not read every seat
    per item: the seats are reused for FAN_OUT_TARGETS_TTL_S, refreshed at
    once by a seat taken here."""
    await _ready(gfs)
    svc = gfs.app_[gfs_channel_service_key]
    await _seat_many(gfs, 2)
    assert len(await svc.audience_targets(gfs.ch.id)) == 2
    db = gfs.app_[gfs_db_key]
    await db.enqueue(
        "INSERT INTO client_instances(instance_id, public_key, status,"
        " relay_seen_at) VALUES(?, ?, 'active', ?)",
        ("f" * 32, "00" * 32, int(time.time())),
    )
    await db.enqueue(
        "INSERT INTO gfs_channel_subscribers(channel_id, instance_id,"
        " pass_epoch, joined_at) VALUES(?, ?, 3, ?)",
        (gfs.ch.id, "f" * 32, int(time.time())),
    )
    assert len(await svc.audience_targets(gfs.ch.id)) == 2
    real = svc._clock
    svc._clock = lambda: real() + FAN_OUT_TARGETS_TTL_S + 1
    assert len(await svc.audience_targets(gfs.ch.id)) == 3


# ── Review of the 10k sizing (Fable, 2026-11-27) ──────────────────────────


@pytest.mark.security
async def test_a_request_the_address_is_refused_never_spends_the_channel(gfs) -> None:
    """Finding 2: one address past its byte budget must not drain the bytes
    every writer of the channel shares."""
    await _ready(gfs, epoch=3)
    svc = gfs.app_[gfs_channel_service_key]
    svc._anon_ip_bytes = ByteBudget(2 * len(CT))
    svc._byte_budget = ByteBudget(3 * len(CT))
    for _ in range(2):
        await svc.publish_anon(_anon_req(gfs.ch), client_ip="203.0.113.7")
    for _ in range(20):
        with pytest.raises(ChannelRateLimited):
            await svc.publish_anon(_anon_req(gfs.ch), client_ip="203.0.113.7")
    # The third unit of the channel's bytes is still there for another one.
    await svc.publish_anon(_anon_req(gfs.ch), client_ip="198.51.100.9")


@pytest.mark.security
async def test_a_busy_refusal_spends_no_budget(gfs, monkeypatch) -> None:
    await _ready(gfs, epoch=3)
    svc = gfs.app_[gfs_channel_service_key]
    svc._byte_budget = ByteBudget(len(CT))
    fan_out = gfs.app_[gfs_fan_out_key]
    monkeypatch.setattr(type(fan_out), "has_room", lambda self, key: False)
    for _ in range(5):
        with pytest.raises(ChannelBusy):
            await svc.publish_anon(_anon_req(gfs.ch), client_ip="203.0.113.7")
    monkeypatch.setattr(type(fan_out), "has_room", lambda self, key: True)
    await svc.publish_anon(_anon_req(gfs.ch), client_ip="203.0.113.7")


@pytest.mark.security
async def test_a_channel_with_non_ring_seats_keeps_the_v96_cap(gfs) -> None:
    """Finding 4: a v_96 seat gets every item pushed (or queued), so the
    ring sizing never applies while one is seated."""
    await _ready(gfs, epoch=3)
    await _seat_many(gfs, 1)  # recently seen, no channel_ring
    svc = gfs.app_[gfs_channel_service_key]
    cap = CHANNEL_PUBLISH_MAX_PER_MINUTE_LEGACY
    for i in range(cap):
        await svc.publish_anon(_anon_req(gfs.ch), client_ip=f"10.{i // 50}.0.{i % 50}")
    with pytest.raises(ChannelRateLimited):
        await svc.publish_anon(_anon_req(gfs.ch), client_ip="192.0.2.250")
    assert cap < CHANNEL_PUBLISH_MAX_PER_MINUTE


async def test_a_re_subscribe_never_forces_a_seat_refill(gfs, monkeypatch) -> None:
    """Finding 3: a seat re-subscribing (hostile, or an epoch wave) can't
    make every item read every seat again."""
    await _ready(gfs)
    await _seat(gfs, gfs.member)
    svc = gfs.app_[gfs_channel_service_key]
    repo = svc._channels
    reads = {"n": 0}
    real = type(repo).list_targets

    async def counting(self, *args, **kwargs):
        reads["n"] += 1
        return await real(self, *args, **kwargs)

    monkeypatch.setattr(type(repo), "list_targets", counting)
    assert gfs.member.instance_id in await svc.audience_targets(gfs.ch.id)
    for _ in range(20):
        await _seat(gfs, gfs.member)
        await svc.audience_targets(gfs.ch.id)
    assert reads["n"] == 1
    # A NEW seat still shows at once.
    await _seat(gfs, gfs.other)
    assert gfs.other.instance_id in await svc.audience_targets(gfs.ch.id)
    assert reads["n"] == 2


async def test_a_refill_racing_a_seat_change_is_not_kept(gfs, monkeypatch) -> None:
    """Finding 12: a refill that read the seats before a change landed must
    not hide that change for the cache's lifetime."""
    await _ready(gfs)
    await _seat(gfs, gfs.member)
    svc = gfs.app_[gfs_channel_service_key]
    repo = svc._channels
    real = type(repo).list_targets
    raced = {"done": False}

    async def racing(self, *args, **kwargs):
        got = await real(self, *args, **kwargs)
        if not raced["done"]:
            raced["done"] = True
            await _seat(gfs, gfs.other)  # lands while the refill reads
        return got

    monkeypatch.setattr(type(repo), "list_targets", racing)
    first = await svc.audience_targets(gfs.ch.id)
    assert gfs.other.instance_id not in first
    assert gfs.other.instance_id in await svc.audience_targets(gfs.ch.id)


@pytest.mark.security
async def test_i2_a_v96_seat_never_slows_a_ring_publish(gfs) -> None:
    """Final review I2: a ring publish is never pushed to or queued for a
    v_96 seat, so one such seat (an honest old household, or a follower
    saying a v_96 hello) never puts the channel on the v_96 cap."""
    await _ready(gfs, epoch=3)
    await _seat_many(gfs, 1)  # recently seen, no channel_ring
    svc = gfs.app_[gfs_channel_service_key]
    for i in range(CHANNEL_PUBLISH_MAX_PER_MINUTE_LEGACY + 5):
        await svc.publish_anon(
            ChannelPublishAnonRequest.from_wire(
                _anon_body(gfs.ch, 3, ring_class="durable")
            ),
            client_ip=f"10.{i // 50}.0.{i % 50}",
        )
