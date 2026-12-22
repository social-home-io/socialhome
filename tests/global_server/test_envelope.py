"""Integration tests for ``POST /gfs/envelope`` (§D2b opaque relay).

Real GFS app, real SQLite, real aiohttp client + WebSocket. The
security-marked tests pin the two properties the endpoint exists for: the
response is a byte-identical ``202`` no matter who (or whether) the
recipient is, and the sealed blob never reaches a log line.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ed25519

from socialhome.capabilities_sig import verify_capabilities
from socialhome.crypto import b64url_encode, sign_ed25519
from socialhome.domain.relay_media_frame import (
    RELAY_MEDIA_MAGIC,
    VALID_SEALED_LENGTHS,
    build_relay_media_body,
)
from socialhome.global_server import envelope_relay as envelope_relay_mod
from socialhome.global_server.app_keys import (
    gfs_cluster_key,
    gfs_db_key,
    gfs_envelope_queue_repo_key,
    gfs_envelope_relay_key,
    gfs_fed_repo_key,
    gfs_moment_public_registry_key,
    gfs_ws_registry_key,
)
from socialhome.global_server.config import EnvelopeMediaConfig, GfsConfig
from socialhome.global_server.domain import ClientInstance
from socialhome.global_server.envelope_relay import (
    ENVELOPE_MAX_BODY_BYTES,
    ENVELOPE_MAX_PER_MINUTE,
    GfsEnvelopeRelay,
)
from socialhome.global_server.server import create_gfs_app
from tests.http_harness import AsyncTestClient

CIPHERTEXT = "bm9uY2U:Y2lwaGVydGV4dC1ieXRlcw"
EPH_PK = "ZXBoZW1lcmFsLXB1YmxpYy1rZXktYnl0ZXM"


def _sealed(marker: str = CIPHERTEXT) -> dict[str, str]:
    return {"kem_suite": "x25519", "eph_pk": EPH_PK, "ciphertext": marker}


def _envelope(to_instance: str, marker: str = CIPHERTEXT) -> dict:
    return {"to_instance": to_instance, "sealed": _sealed(marker)}


def _gen_ed25519() -> tuple[bytes, str]:
    priv = ed25519.Ed25519PrivateKey.generate()
    seed = priv.private_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PrivateFormat.Raw,
        encryption_algorithm=serialization.NoEncryption(),
    )
    pub_hex = (
        priv.public_key()
        .public_bytes(
            encoding=serialization.Encoding.Raw,
            format=serialization.PublicFormat.Raw,
        )
        .hex()
    )
    return seed, pub_hex


def _hello(instance_id: str, seed: bytes) -> dict:
    ts = int(time.time())
    return {
        "type": "hello",
        "instance_id": instance_id,
        "ts": ts,
        "sig": b64url_encode(sign_ed25519(seed, f"{instance_id}|{ts}".encode())),
    }


@pytest.fixture
async def gfs(tmp_dir):
    cfg = GfsConfig(
        host="127.0.0.1",
        port=0,
        base_url="http://gfs.test",
        data_dir=str(tmp_dir),
        instance_id="gfs-node-a",
        cluster_enabled=False,
        cluster_node_id="gfs-node-a",
        cluster_peers=(),
    )
    app = create_gfs_app(cfg)
    seed, pub_hex = _gen_ed25519()
    async with AsyncTestClient(app) as tc:
        await app[gfs_fed_repo_key].upsert_instance(
            ClientInstance(
                instance_id="recipient2home2222222222222222aa",
                display_name="Recipient",
                public_key=pub_hex,
                status="active",
            )
        )
        tc._seed = seed
        tc._app = app
        yield tc


async def _settle(app) -> None:
    """Wait until every background ``accept`` the route handed off is done."""
    relay = app[gfs_envelope_relay_key]
    for _ in range(500):
        if relay.in_flight == 0:
            return
        await asyncio.sleep(0.01)
    raise AssertionError("background envelope work never settled")


async def _wait_connected(app, instance_id: str) -> None:
    registry = app[gfs_ws_registry_key]
    for _ in range(200):
        if registry.is_connected(instance_id):
            return
        await asyncio.sleep(0.01)
    raise AssertionError(f"{instance_id} never connected")


# ── Delivery ─────────────────────────────────────────────────────────────


async def test_online_recipient_receives_exactly_type_and_sealed(gfs):
    async with await gfs.websocket("/gfs/ws") as ws:
        await ws.send_json(_hello("recipient2home2222222222222222aa", gfs._seed))
        await _wait_connected(gfs._app, "recipient2home2222222222222222aa")

        resp = await gfs.post(
            "/gfs/envelope", json=_envelope("recipient2home2222222222222222aa")
        )
        assert resp.status_code == 202

        frame = await asyncio.wait_for(ws.receive_json(), timeout=5)

    assert frame == {"type": "envelope", "sealed": _sealed()}


async def test_offline_recipient_is_queued_then_drained_in_order_on_hello(gfs):
    for i in range(3):
        resp = await gfs.post(
            "/gfs/envelope",
            json=_envelope("recipient2home2222222222222222aa", f"ct-{i}"),
        )
        assert resp.status_code == 202

    await _settle(gfs._app)
    queue_repo = gfs._app[gfs_envelope_queue_repo_key]
    assert await queue_repo.count_for("recipient2home2222222222222222aa") == 3

    async with await gfs.websocket("/gfs/ws") as ws:
        await ws.send_json(_hello("recipient2home2222222222222222aa", gfs._seed))
        frames = [
            await asyncio.wait_for(ws.receive_json(), timeout=5) for _ in range(3)
        ]

    assert [f["sealed"]["ciphertext"] for f in frames] == ["ct-0", "ct-1", "ct-2"]
    assert all(set(f) == {"type", "sealed"} for f in frames)
    # The drain deletes each row only AFTER its frame went out (at-least-once),
    # so the last frame can arrive before its delete commits.
    for _ in range(500):
        if await queue_repo.count_for("recipient2home2222222222222222aa") == 0:
            break
        await asyncio.sleep(0.01)
    assert await queue_repo.count_for("recipient2home2222222222222222aa") == 0


@pytest.mark.security
async def test_unknown_recipient_is_accepted_and_stores_nothing(gfs):
    resp = await gfs.post(
        "/gfs/envelope", json=_envelope("stranger2home2222222222222222abc")
    )
    assert resp.status_code == 202

    await _settle(gfs._app)
    rows = await gfs._app[gfs_db_key].fetchall("SELECT * FROM gfs_envelope_queue", ())
    assert rows == []


# ── Uniform response ─────────────────────────────────────────────────────


@pytest.mark.security
async def test_response_is_byte_identical_online_offline_and_unknown(gfs):
    """Any variation here is a presence/existence oracle: an anonymous caller
    could walk instance ids and learn which households use this server and
    which are awake."""
    offline = await gfs.post(
        "/gfs/envelope", json=_envelope("recipient2home2222222222222222aa")
    )
    offline_body = offline.content

    unknown = await gfs.post(
        "/gfs/envelope", json=_envelope("stranger2home2222222222222222abc")
    )
    unknown_body = unknown.content

    async with await gfs.websocket("/gfs/ws") as ws:
        await ws.send_json(_hello("recipient2home2222222222222222aa", gfs._seed))
        await _wait_connected(gfs._app, "recipient2home2222222222222222aa")
        online = await gfs.post(
            "/gfs/envelope", json=_envelope("recipient2home2222222222222222aa")
        )
        online_body = online.content

    assert online.status_code == offline.status_code == unknown.status_code == 202
    assert online_body == offline_body == unknown_body
    assert json.loads(online_body) == {"status": "accepted"}


@pytest.mark.security
async def test_response_does_not_wait_for_the_recipient_lookup(gfs, monkeypatch):
    """Timing is part of the uniform answer: the 202 goes out before the
    lookup / push / enqueue runs, so how long that takes (unknown → fast
    drop, online → socket write, offline → DB insert) never shows up in the
    response latency."""
    release = asyncio.Event()
    started = asyncio.Event()

    async def _blocked(self, to_instance, sealed):
        started.set()
        await release.wait()

    monkeypatch.setattr(GfsEnvelopeRelay, "accept", _blocked)
    resp = await asyncio.wait_for(
        gfs.post("/gfs/envelope", json=_envelope("recipient2home2222222222222222aa")),
        timeout=2,
    )
    assert resp.status_code == 202
    assert resp.json() == {"status": "accepted"}
    await asyncio.wait_for(started.wait(), timeout=2)
    assert gfs._app[gfs_envelope_relay_key].in_flight == 1
    release.set()
    await _settle(gfs._app)


@pytest.mark.security
async def test_a_saturated_relay_still_answers_the_uniform_202(gfs, monkeypatch):
    relay = gfs._app[gfs_envelope_relay_key]
    monkeypatch.setattr(relay, "_max_inflight", 0)
    resp = await gfs.post(
        "/gfs/envelope", json=_envelope("recipient2home2222222222222222aa")
    )
    assert resp.status_code == 202
    assert resp.json() == {"status": "accepted"}
    await _settle(gfs._app)
    queue_repo = gfs._app[gfs_envelope_queue_repo_key]
    assert await queue_repo.count_for("recipient2home2222222222222222aa") == 0


async def test_the_relay_and_the_cluster_are_wired_both_ways(gfs, monkeypatch):
    relay = gfs._app[gfs_envelope_relay_key]
    cluster = gfs._app[gfs_cluster_key]
    assert relay._cluster is cluster
    # A hinted drain runs the relay's queue drain, then the household's
    # undelivered sealed moment keys (kept in the shared mailbox).
    calls: list[tuple[str, str]] = []

    async def _drain(_self, instance_id: str) -> int:
        calls.append(("queue", instance_id))
        return 2

    async def _keys(_self, instance_id: str) -> int:
        calls.append(("keys", instance_id))
        return 1

    monkeypatch.setattr(type(relay), "drain", _drain)
    monkeypatch.setattr(
        type(gfs._app[gfs_moment_public_registry_key]), "on_follower_connected", _keys
    )
    assert cluster._drain_cb is not None
    assert await cluster._drain_cb("h") == 3
    assert calls == [("queue", "h"), ("keys", "h")]


async def test_shutdown_settles_in_flight_envelope_work(tmp_dir, monkeypatch):
    cfg = GfsConfig(
        host="127.0.0.1",
        port=0,
        base_url="http://gfs.test",
        data_dir=str(tmp_dir),
        instance_id="gfs-node-a",
        cluster_enabled=False,
        cluster_node_id="gfs-node-a",
        cluster_peers=(),
    )

    async def _forever(self, to_instance, sealed):
        await asyncio.Event().wait()

    monkeypatch.setattr(GfsEnvelopeRelay, "accept", _forever)
    monkeypatch.setattr(envelope_relay_mod, "ENVELOPE_CLOSE_TIMEOUT_S", 0.05)
    app = create_gfs_app(cfg)
    async with AsyncTestClient(app) as tc:
        resp = await tc.post(
            "/gfs/envelope", json=_envelope("recipient2home2222222222222222aa")
        )
        assert resp.status_code == 202
        assert app[gfs_envelope_relay_key].in_flight == 1
    assert app[gfs_envelope_relay_key].in_flight == 0


# ── Rejections ───────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"to_instance": "recipient2home2222222222222222aa"},
        {"sealed": _sealed()},
        {"to_instance": "", "sealed": _sealed()},
        {"to_instance": "x" * 129, "sealed": _sealed()},
        {"to_instance": ["recipient2home2222222222222222aa"], "sealed": _sealed()},
        {"to_instance": "recipient2home2222222222222222aa", "sealed": "opaque"},
        {
            "to_instance": "recipient2home2222222222222222aa",
            "sealed": {"kem_suite": "x25519"},
        },
        {
            "to_instance": "recipient2home2222222222222222aa",
            "sealed": {**_sealed(), "from_instance": "sender.home"},
        },
    ],
)
async def test_malformed_body_is_400(gfs, body):
    resp = await gfs.post("/gfs/envelope", json=body)
    assert resp.status_code == 400


async def test_non_json_body_is_400(gfs):
    resp = await gfs.post("/gfs/envelope", content=b"{not json")
    assert resp.status_code == 400


async def test_json_array_body_is_400(gfs):
    resp = await gfs.post("/gfs/envelope", content=b"[1,2,3]")
    assert resp.status_code == 400


async def test_oversize_body_is_413(gfs):
    oversized = json.dumps(
        {
            "to_instance": "recipient2home2222222222222222aa",
            "sealed": {
                "kem_suite": "x25519",
                "eph_pk": EPH_PK,
                "ciphertext": "A" * (ENVELOPE_MAX_BODY_BYTES + 1),
            },
        }
    ).encode()
    resp = await gfs.post(
        "/gfs/envelope",
        content=oversized,
        headers={"Content-Type": "application/json"},
    )
    assert resp.status_code == 413


async def test_rate_limiter_sheds_a_flood_from_one_ip(gfs):
    statuses = []
    for _ in range(ENVELOPE_MAX_PER_MINUTE + 1):
        resp = await gfs.post(
            "/gfs/envelope", json=_envelope("recipient2home2222222222222222aa")
        )
        statuses.append(resp.status_code)
    assert statuses[:ENVELOPE_MAX_PER_MINUTE] == [202] * ENVELOPE_MAX_PER_MINUTE
    assert statuses[-1] == 429


# ── Logging discipline ───────────────────────────────────────────────────


@pytest.mark.security
async def test_no_log_record_carries_the_sealed_material(gfs, caplog):
    with caplog.at_level(logging.DEBUG):
        await gfs.post(
            "/gfs/envelope", json=_envelope("recipient2home2222222222222222aa")
        )
        await gfs.post(
            "/gfs/envelope", json=_envelope("stranger2home2222222222222222abc")
        )
        await _settle(gfs._app)
        async with await gfs.websocket("/gfs/ws") as ws:
            await ws.send_json(_hello("recipient2home2222222222222222aa", gfs._seed))
            await asyncio.wait_for(ws.receive_json(), timeout=5)

    for record in caplog.records:
        rendered = record.getMessage()
        assert CIPHERTEXT not in rendered
        assert EPH_PK not in rendered


# ── Capability advertisement ─────────────────────────────────────────────


@pytest.mark.security
async def test_gfs_info_advertises_envelope_relay_inside_the_signed_block(gfs):
    resp = await gfs.get("/gfs/info")
    assert resp.status_code == 200
    body = resp.json()

    assert body["capabilities"]["envelope_relay"] is True
    assert verify_capabilities(
        body["public_key"],
        body["gfs_instance_id"],
        body["capabilities"],
        body["capabilities_sig"],
        body["capabilities_sig_suite"],
    )


# ── to_instance shape (log forgery) ──────────────────────────────────────


FORGED_ID = (
    "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa\n"
    "2026-09-18 00:00:00 WARNING gfs.envelope: ACCEPTED forged line"
)


@pytest.mark.security
async def test_a_newline_in_to_instance_is_a_400_and_forges_no_log_line(gfs, caplog):
    """The relay is anonymous by design, so ``to_instance`` is attacker-
    controlled on every request — and the server writes it into its own log
    lines. A length-only bound let a caller author a second, entirely
    fabricated log record."""
    with caplog.at_level(logging.DEBUG):
        resp = await gfs.post(
            "/gfs/envelope",
            json={"to_instance": FORGED_ID, "sealed": _sealed()},
        )
    assert resp.status_code == 400
    for record in caplog.records:
        assert "forged line" not in record.getMessage()

    rows = await gfs._app[gfs_db_key].fetchall("SELECT * FROM gfs_envelope_queue", ())
    assert rows == []


# ── Binary media frames (v_87) ───────────────────────────────────────────

RECIPIENT = "recipient2home2222222222222222aa"


def _media_body(n: int = 200 * 1024, to: str = RECIPIENT) -> bytes:
    """A frame whose sealed part is the smallest valid length >= *n*."""
    size = min(v for v in VALID_SEALED_LENGTHS if v >= n)
    return build_relay_media_body(to, os.urandom(size))


async def test_media_frame_reaches_a_labelled_socket_byte_identical(gfs):
    body = _media_body(516 * 1024)
    async with await gfs.websocket("/gfs/ws") as ws:
        await ws.send_json(
            {**_hello(RECIPIENT, gfs._seed), "accepts": ["envelope_media"]}
        )
        await _wait_connected(gfs._app, RECIPIENT)
        resp = await gfs.post("/gfs/envelope", content=body)
        assert resp.status_code == 202
        assert resp.json() == {"status": "accepted"}
        msg = await asyncio.wait_for(ws.receive_bytes(), timeout=5)
    assert msg == body


async def test_offline_media_is_drained_as_binary_on_a_labelled_hello(gfs):
    body = _media_body()
    resp = await gfs.post("/gfs/envelope", content=body)
    assert resp.status_code == 202
    for _ in range(500):
        if gfs._app[gfs_envelope_relay_key].media_inflight_bytes == 0:
            break
        await asyncio.sleep(0.01)
    queue = gfs._app[gfs_envelope_queue_repo_key]
    assert await queue.media_bytes_for(RECIPIENT, now=0) == len(body)
    async with await gfs.websocket("/gfs/ws") as ws:
        await ws.send_json(
            {**_hello(RECIPIENT, gfs._seed), "accepts": ["envelope_media"]}
        )
        msg = await asyncio.wait_for(ws.receive_bytes(), timeout=5)
    assert msg == body


@pytest.mark.security
async def test_media_answer_is_the_uniform_202_for_an_unknown_recipient(gfs):
    known = await gfs.post("/gfs/envelope", content=_media_body())
    unknown = await gfs.post(
        "/gfs/envelope",
        content=_media_body(to="stranger2home2222222222222222abc"),
    )
    assert known.status_code == unknown.status_code == 202
    assert known.content == unknown.content


@pytest.mark.security
async def test_media_body_over_528_kib_is_413(gfs):
    body = build_relay_media_body(RECIPIENT, b"\x00" * (528 * 1024))
    resp = await gfs.post("/gfs/envelope", content=body)
    assert resp.status_code == 413


@pytest.mark.security
async def test_a_json_body_keeps_its_320_kib_cap(gfs):
    resp = await gfs.post(
        "/gfs/envelope",
        content=b"{" + b" " * (ENVELOPE_MAX_BODY_BYTES + 10) + b"}",
        headers={"Content-Type": "application/json"},
    )
    assert resp.status_code == 413


@pytest.mark.parametrize(
    "body",
    [
        RELAY_MEDIA_MAGIC + b"\x09" + b"a" * 32 + b"x",
        RELAY_MEDIA_MAGIC + b"\x01" + b"A" * 32 + b"x",
        RELAY_MEDIA_MAGIC + b"\x01" + b"a" * 32,
    ],
)
async def test_malformed_media_body_is_400(gfs, body):
    resp = await gfs.post("/gfs/envelope", content=body)
    assert resp.status_code == 400


@pytest.mark.security
async def test_per_ip_media_byte_budget_sheds_with_429(gfs, monkeypatch):
    relay = gfs._app[gfs_envelope_relay_key]
    monkeypatch.setattr(
        relay, "_media_budget", envelope_relay_mod.SlidingByteBudget(600 * 1024)
    )
    first = await gfs.post("/gfs/envelope", content=_media_body(400 * 1024))
    second = await gfs.post("/gfs/envelope", content=_media_body(400 * 1024))
    assert (first.status_code, second.status_code) == (202, 429)
    # JSON envelopes are not charged to the media byte budget.
    third = await gfs.post("/gfs/envelope", json=_envelope(RECIPIENT))
    assert third.status_code == 202


@pytest.mark.security
async def test_gfs_info_signs_envelope_media(gfs):
    body = (await gfs.get("/gfs/info")).json()
    assert body["capabilities"]["envelope_media"] is True
    assert verify_capabilities(
        body["public_key"],
        body["gfs_instance_id"],
        body["capabilities"],
        body["capabilities_sig"],
        body["capabilities_sig_suite"],
    )


async def test_media_off_drops_the_capability_and_refuses_the_body(tmp_dir):
    cfg = GfsConfig(
        host="127.0.0.1",
        port=0,
        base_url="http://gfs.test",
        data_dir=str(tmp_dir),
        instance_id="gfs-node-a",
        cluster_enabled=False,
        cluster_node_id="gfs-node-a",
        cluster_peers=(),
        envelope_media=EnvelopeMediaConfig(enabled=False),
    )
    async with AsyncTestClient(create_gfs_app(cfg)) as tc:
        info = (await tc.get("/gfs/info")).json()
        assert "envelope_media" not in info["capabilities"]
        resp = await tc.post("/gfs/envelope", content=_media_body())
        assert resp.status_code == 400
