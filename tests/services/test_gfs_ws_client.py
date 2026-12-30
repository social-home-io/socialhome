"""Tests for ``GfsWebSocketClient`` (spec §24.12, SH-side WS client)."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ed25519
from wirehawk import (
    ConnectError,
    ConnectionClosedError,
    TLSError,
    WebSocketClosed,
    WebSocketError,
    WebSocketHandshakeError,
    web,
)

from socialhome.crypto import b64url_decode, b64url_encode, verify_ed25519
from socialhome.domain.ws_binary_frame import encode_binary_frame
from socialhome.federation.inbound_validator import (
    NoMemberCardError,
    UnpairedPeerRefusedError,
)
from socialhome.http_client import new_client
from socialhome.services.gfs_ws_client import (
    ENVELOPE_MEDIA_FRAME,
    RING_CONNECTED_FRAME,
    GfsWebSocketClient,
    _to_ws_url,
)
from tests.http_harness import AsyncTestServer

try:
    import pytest_socket  # noqa: F401

    @pytest.fixture(autouse=True)
    def _enable_sockets(socket_enabled):
        """Re-enable sockets if the HA pytest plugin disabled them.

        CI does not install ``pytest-socket``; on those runs this fixture
        is not registered and the test uses sockets normally.
        """

except ImportError:  # pragma: no cover - CI path
    pass


# ── Helpers ────────────────────────────────────────────────────────────────────


def _gen_keypair() -> tuple[bytes, bytes]:
    priv = ed25519.Ed25519PrivateKey.generate()
    seed = priv.private_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PrivateFormat.Raw,
        encryption_algorithm=serialization.NoEncryption(),
    )
    pub = priv.public_key().public_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PublicFormat.Raw,
    )
    return seed, pub


# ── _to_ws_url ─────────────────────────────────────────────────────────────────


def test_to_ws_url_https():
    assert _to_ws_url("https://gfs.example.com") == "wss://gfs.example.com/gfs/ws"


def test_to_ws_url_http():
    assert _to_ws_url("http://localhost:8124") == "ws://localhost:8124/gfs/ws"


def test_to_ws_url_strips_trailing_slash():
    assert _to_ws_url("https://gfs.example.com/") == "wss://gfs.example.com/gfs/ws"


# ── is_alive ─────────────────────────────────────────────────────────────────


def _make_idle_client() -> GfsWebSocketClient:
    """A client whose loop never connects (no server) — used to probe the
    task lifecycle without a network round-trip."""

    async def _noop(_frame: dict) -> None:
        return None

    return GfsWebSocketClient(
        gfs_url="http://gfs.invalid",
        instance_id="sh-1",
        signing_key=b"\x00" * 32,
        session_factory=new_client,
        on_relay=_noop,
    )


async def test_is_alive_false_before_start():
    """No loop task spawned yet → not alive."""
    client = _make_idle_client()
    assert client.is_alive() is False


async def test_is_alive_true_while_loop_running():
    client = _make_idle_client()
    await client.start()
    try:
        # The connect-and-listen loop task is running (it'll keep retrying the
        # unreachable URL with backoff), so the supervisor sees it as alive.
        assert client.is_alive() is True
    finally:
        await client.stop()


async def test_is_alive_false_after_stop():
    client = _make_idle_client()
    await client.start()
    await client.stop()
    assert client.is_alive() is False


async def test_is_alive_false_when_loop_task_done():
    """If the loop task finishes/dies, the client reports not alive even though
    ``stop()`` was never called — this is the liveness the supervisor checks."""
    client = _make_idle_client()

    async def _instant() -> None:
        return None

    client._task = asyncio.create_task(_instant())
    await client._task
    assert client.is_alive() is False


# ── In-process fake GFS WebSocket server ──────────────────────────────────────


class _FakeGfsServer:
    """Stub GFS that exposes ``/gfs/ws`` for the client to connect to.

    Records each hello frame and exposes a queue of relay frames the test
    can push to the client.
    """

    def __init__(self) -> None:
        self.hellos: list[dict] = []
        self.last_ws: web.AsyncWebSocket | None = None
        self.connect_count: int = 0
        self.outbound: asyncio.Queue[dict] = asyncio.Queue()
        self.close_first_connect: bool = False
        self.close_code: int = 4401
        self.close_reason: str = "reject"
        # When True, EVERY connect's hello is closed (not just the first).
        self.always_close: bool = False

    async def handler(self, request: web.Request) -> None:
        ws = await request.websocket()
        self.connect_count += 1
        msg = await ws.receive(timeout=5)
        self.hellos.append(json.loads(msg.data))
        if self.always_close or (self.close_first_connect and self.connect_count == 1):
            await ws.close(code=self.close_code, reason=self.close_reason)
            return
        self.last_ws = ws
        # Read the client's side too, like the real GFS route does: that is
        # what answers the client's CLOSE frame.
        reader = asyncio.create_task(self._read_until_closed(ws))
        # Drain queued outbound frames for the duration of the connection.
        try:
            while not ws.closed:
                try:
                    frame = await asyncio.wait_for(
                        self.outbound.get(),
                        timeout=0.05,
                    )
                except TimeoutError:
                    if ws.closed:
                        break
                    continue
                await ws.send_json(frame)
        except WebSocketClosed:
            # The client went away mid-send.
            pass
        finally:
            reader.cancel()

    @staticmethod
    async def _read_until_closed(ws: web.AsyncWebSocket) -> None:
        # Ends on the client's CLOSE, which was answered by then.
        async for _msg in ws:
            pass


@pytest.fixture
async def fake_gfs():
    server_obj = _FakeGfsServer()
    app = web.Application()
    app.add_route("GET", "/gfs/ws", server_obj.handler)
    server = AsyncTestServer(app)
    await server.start()
    server_obj.url = server.base_url
    yield server_obj
    await server.close()


@pytest.fixture
async def http_session():
    async with new_client() as session:
        yield session


# ── Tests ──────────────────────────────────────────────────────────────────────


async def test_client_sends_signed_hello(fake_gfs, http_session):
    seed, pub = _gen_keypair()
    relays: list[dict] = []

    async def on_relay(frame: dict) -> None:
        relays.append(frame)

    client = GfsWebSocketClient(
        gfs_url=fake_gfs.url,
        instance_id="sh-1",
        signing_key=seed,
        session_factory=lambda: http_session,
        on_relay=on_relay,
    )
    await client.start()
    try:
        for _ in range(100):
            # Connected is "hello sent"; the server may read it later.
            if client.connected and fake_gfs.hellos:
                break
            await asyncio.sleep(0.02)
        assert client.connected
        assert len(fake_gfs.hellos) == 1
        hello = fake_gfs.hellos[0]
        assert hello["type"] == "hello"
        assert hello["instance_id"] == "sh-1"
        assert isinstance(hello["ts"], int)
        assert abs(hello["ts"] - int(time.time())) < 5
        # Verify the signature against the test's pub key.
        sig = b64url_decode(hello["sig"])
        msg = f"sh-1|{hello['ts']}".encode()
        assert verify_ed25519(pub, msg, sig)
        # #5b: we ask for a space key when we miss one, so the server need
        # not have every owner re-seal on each of our reconnects.
        assert "space_key_pull" not in hello["accepts"]
    finally:
        await client.stop()


async def test_client_dispatches_inbound_relay(fake_gfs, http_session):
    seed, _pub = _gen_keypair()
    relays: list[dict] = []

    async def on_relay(frame: dict) -> None:
        relays.append(frame)

    client = GfsWebSocketClient(
        gfs_url=fake_gfs.url,
        instance_id="sh-2",
        signing_key=seed,
        session_factory=lambda: http_session,
        on_relay=on_relay,
    )
    await client.start()
    try:
        for _ in range(100):
            if client.connected:
                break
            await asyncio.sleep(0.02)
        await fake_gfs.outbound.put(
            {"type": "relay", "space_id": "s1", "payload": {"x": 1}},
        )
        for _ in range(100):
            if relays:
                break
            await asyncio.sleep(0.02)
        assert relays
        assert relays[0]["space_id"] == "s1"
        assert relays[0]["payload"] == {"x": 1}
    finally:
        await client.stop()


async def test_client_ignores_non_relay_frames(fake_gfs, http_session):
    seed, _pub = _gen_keypair()
    relays: list[dict] = []

    async def on_relay(frame: dict) -> None:
        relays.append(frame)

    client = GfsWebSocketClient(
        gfs_url=fake_gfs.url,
        instance_id="sh-3",
        signing_key=seed,
        session_factory=lambda: http_session,
        on_relay=on_relay,
    )
    await client.start()
    try:
        for _ in range(100):
            if client.connected:
                break
            await asyncio.sleep(0.02)
        await fake_gfs.outbound.put({"type": "noise", "msg": "ignored"})
        await fake_gfs.outbound.put(
            {"type": "relay", "space_id": "s2", "payload": {}},
        )
        for _ in range(100):
            if relays:
                break
            await asyncio.sleep(0.02)
        assert len(relays) == 1
        assert relays[0]["type"] == "relay"
        assert relays[0]["space_id"] == "s2"
    finally:
        await client.stop()


async def test_client_invokes_on_connected_after_connect(fake_gfs, http_session):
    """``on_connected`` fires once a WS handshake succeeds — the hook the
    supervisor uses to re-fetch /gfs/info and refresh the stored name."""
    seed, _pub = _gen_keypair()
    connected: list[int] = []

    async def on_relay(frame: dict) -> None:
        pass

    async def on_connected() -> None:
        connected.append(1)

    client = GfsWebSocketClient(
        gfs_url=fake_gfs.url,
        instance_id="sh-oc",
        signing_key=seed,
        session_factory=lambda: http_session,
        on_relay=on_relay,
        on_connected=on_connected,
    )
    await client.start()
    try:
        for _ in range(100):
            if connected:
                break
            await asyncio.sleep(0.02)
        assert connected
    finally:
        await client.stop()


async def test_client_on_connected_exception_does_not_kill_loop(fake_gfs, http_session):
    """A raising ``on_connected`` is contained — the WS keeps relaying."""
    seed, _pub = _gen_keypair()
    relays: list[dict] = []

    async def on_relay(frame: dict) -> None:
        relays.append(frame)

    async def on_connected() -> None:
        raise RuntimeError("boom")

    client = GfsWebSocketClient(
        gfs_url=fake_gfs.url,
        instance_id="sh-oce",
        signing_key=seed,
        session_factory=lambda: http_session,
        on_relay=on_relay,
        on_connected=on_connected,
    )
    await client.start()
    try:
        for _ in range(100):
            if client.connected:
                break
            await asyncio.sleep(0.02)
        assert client.connected
        await fake_gfs.outbound.put(
            {"type": "relay", "space_id": "s-oce", "payload": {}},
        )
        for _ in range(100):
            if relays:
                break
            await asyncio.sleep(0.02)
        assert relays and relays[0]["space_id"] == "s-oce"
    finally:
        await client.stop()


async def test_client_dispatches_moment_public_frames(fake_gfs, http_session):
    """``incoming_public_moment`` + ``incoming_public_moment_delete``
    frames go to the dedicated handler."""
    seed, _pub = _gen_keypair()
    moments: list[dict] = []
    follows: list[dict] = []

    async def on_relay(frame: dict) -> None:
        pass

    async def on_moment(frame: dict) -> None:
        moments.append(frame)

    async def on_follow(frame: dict) -> None:
        follows.append(frame)

    client = GfsWebSocketClient(
        gfs_url=fake_gfs.url,
        instance_id="sh-mp",
        signing_key=seed,
        session_factory=lambda: http_session,
        on_relay=on_relay,
        on_moment_public=on_moment,
        on_follow_changed=on_follow,
    )
    await client.start()
    try:
        for _ in range(100):
            if client.connected:
                break
            await asyncio.sleep(0.02)
        await fake_gfs.outbound.put(
            {"type": "incoming_public_moment", "payload": {"moment_id": "m-1"}},
        )
        await fake_gfs.outbound.put(
            {
                "type": "incoming_public_moment_delete",
                "payload": {"moment_id": "m-1"},
            },
        )
        await fake_gfs.outbound.put(
            {
                "type": "follow_changed",
                "action": "add",
                "follower_user_id": "u-2",
                "follower_instance_id": "inst-2",
                "followed_user_id": "u-1",
            },
        )
        for _ in range(100):
            if len(moments) >= 2 and follows:
                break
            await asyncio.sleep(0.02)
        assert len(moments) == 2
        assert moments[0]["type"] == "incoming_public_moment"
        assert moments[1]["type"] == "incoming_public_moment_delete"
        assert len(follows) == 1
        assert follows[0]["action"] == "add"
    finally:
        await client.stop()


async def test_client_ignores_a_legacy_new_subscriber_frame(
    fake_gfs, http_session, caplog
):
    """v_96 — the household no longer answers the GFS's ``new_subscriber``
    notify (no key handoff, no profiles bundle). A GFS still sending one
    gets it ignored quietly: no relay consumer sees it, nothing above
    DEBUG is logged, and the loop survives."""
    caplog.set_level(logging.DEBUG, logger="socialhome")
    seed, _pub = _gen_keypair()
    relays: list[dict] = []

    async def on_relay(frame: dict) -> None:
        relays.append(frame)

    client = GfsWebSocketClient(
        gfs_url=fake_gfs.url,
        instance_id="sh-ns",
        signing_key=seed,
        session_factory=lambda: http_session,
        on_relay=on_relay,
    )
    assert not hasattr(client, "attach_new_subscriber_handler")
    await client.start()
    try:
        for _ in range(100):
            if client.connected:
                break
            await asyncio.sleep(0.02)
        await fake_gfs.outbound.put(
            {
                "type": "new_subscriber",
                "space_id": "sp-1",
                "subscriber": {"instance_id": "sub-1"},
            },
        )
        for _ in range(100):
            if any("new_subscriber" in r.getMessage() for r in caplog.records):
                break
            await asyncio.sleep(0.02)
        await asyncio.sleep(0.05)
        assert client.connected  # loop survived
        assert relays == []
        noted = [r for r in caplog.records if "new_subscriber" in r.getMessage()]
        assert noted and all(r.levelno == logging.DEBUG for r in noted)
    finally:
        await client.stop()


async def test_client_drops_moment_signal_when_no_handler(fake_gfs, http_session):
    """No-handler path is a debug log, not a crash."""
    seed, _pub = _gen_keypair()
    relays: list[dict] = []

    async def on_relay(frame: dict) -> None:
        relays.append(frame)

    client = GfsWebSocketClient(
        gfs_url=fake_gfs.url,
        instance_id="sh-ms-noop",
        signing_key=seed,
        session_factory=lambda: http_session,
        on_relay=on_relay,
    )
    await client.start()
    try:
        for _ in range(100):
            if client.connected:
                break
            await asyncio.sleep(0.02)
        await fake_gfs.outbound.put(
            {"type": "moment_signal", "kind": "offer", "session_id": "s"},
        )
        await fake_gfs.outbound.put({"type": "relay", "space_id": "s", "payload": {}})
        for _ in range(100):
            if relays:
                break
            await asyncio.sleep(0.02)
        # Relay still dispatched, moment_signal dropped silently.
        assert len(relays) == 1
    finally:
        await client.stop()


async def test_client_drops_moment_public_when_no_handler(fake_gfs, http_session):
    """No-handler path is a debug log, not a crash."""
    seed, _pub = _gen_keypair()
    relays: list[dict] = []

    async def on_relay(frame: dict) -> None:
        relays.append(frame)

    client = GfsWebSocketClient(
        gfs_url=fake_gfs.url,
        instance_id="sh-noop",
        signing_key=seed,
        session_factory=lambda: http_session,
        on_relay=on_relay,
    )
    await client.start()
    try:
        for _ in range(100):
            if client.connected:
                break
            await asyncio.sleep(0.02)
        await fake_gfs.outbound.put(
            {"type": "incoming_public_moment", "payload": {"moment_id": "m-1"}},
        )
        await fake_gfs.outbound.put(
            {"type": "relay", "space_id": "s", "payload": {}},
        )
        for _ in range(100):
            if relays:
                break
            await asyncio.sleep(0.02)
        # Relay still got dispatched, moment_public dropped silently.
        assert len(relays) == 1
    finally:
        await client.stop()


async def test_client_reconnects_with_backoff(fake_gfs, http_session):
    """When the GFS rejects the first connect, the client retries."""
    seed, _pub = _gen_keypair()
    fake_gfs.close_first_connect = True
    fake_gfs.close_code = 4401

    async def on_relay(frame: dict) -> None:
        pass

    client = GfsWebSocketClient(
        gfs_url=fake_gfs.url,
        instance_id="sh-4",
        signing_key=seed,
        session_factory=lambda: http_session,
        on_relay=on_relay,
        reconnect_delays=(0.05,),
    )
    await client.start()
    try:
        for _ in range(200):
            if fake_gfs.connect_count >= 2 and client.connected:
                break
            await asyncio.sleep(0.02)
        assert fake_gfs.connect_count >= 2
        assert client.connected
    finally:
        await client.stop()


async def test_client_stop_idempotent(fake_gfs, http_session):
    seed, _pub = _gen_keypair()

    async def on_relay(frame: dict) -> None:
        pass

    client = GfsWebSocketClient(
        gfs_url=fake_gfs.url,
        instance_id="sh-5",
        signing_key=seed,
        session_factory=lambda: http_session,
        on_relay=on_relay,
    )
    await client.start()
    await client.stop()
    await client.stop()  # second stop must not raise


async def test_client_handler_exception_does_not_kill_loop(fake_gfs, http_session):
    seed, _pub = _gen_keypair()
    seen: list[int] = []

    async def on_relay(frame: dict) -> None:
        seen.append(len(seen))
        if len(seen) == 1:
            raise RuntimeError("boom")

    client = GfsWebSocketClient(
        gfs_url=fake_gfs.url,
        instance_id="sh-6",
        signing_key=seed,
        session_factory=lambda: http_session,
        on_relay=on_relay,
    )
    await client.start()
    try:
        for _ in range(100):
            if client.connected:
                break
            await asyncio.sleep(0.02)
        await fake_gfs.outbound.put({"type": "relay", "n": 1})
        await fake_gfs.outbound.put({"type": "relay", "n": 2})
        for _ in range(100):
            if len(seen) == 2:
                break
            await asyncio.sleep(0.02)
        assert seen == [0, 1]  # second frame still dispatched after the boom
        assert client.connected
    finally:
        await client.stop()


async def test_on_text_logs_the_received_frame_size_at_debug(caplog):
    """Each frame's size is logged at DEBUG — the household side of the
    per-follower cost the GFS counts in its admin overview."""
    seed, _pub = _gen_keypair()
    got: list[dict] = []

    async def _relay(frame: dict) -> None:
        got.append(frame)

    client = GfsWebSocketClient(
        gfs_url="https://gfs.test",
        instance_id="sh-x",
        signing_key=seed,
        session_factory=lambda: None,  # never started
        on_relay=_relay,
    )
    raw = json.dumps({"type": "relay", "event_type": "space_item", "payload": "x"})
    with caplog.at_level(logging.DEBUG, logger="socialhome.services.gfs_ws_client"):
        await client._on_text(raw)
    assert got and got[0]["event_type"] == "space_item"
    assert any(
        f"type='relay' event='space_item' chars={len(raw)}" in r.getMessage()
        for r in caplog.records
    )


async def test_a_binary_frame_is_rebuilt_then_dispatched(caplog):
    """``ws_binary1``: the ciphertext string comes back exactly before the
    relay handler (and its signature checks) sees the frame."""
    seed, _pub = _gen_keypair()
    got: list[dict] = []

    async def _relay(frame: dict) -> None:
        got.append(frame)

    client = GfsWebSocketClient(
        gfs_url="https://gfs.test",
        instance_id="sh-x",
        signing_key=seed,
        session_factory=lambda: None,  # never started
        on_relay=_relay,
    )
    frame = {
        "type": "relay",
        "space_id": "sp",
        "event_type": "space_item",
        "epoch": 1,
        "payload": f"{b64url_encode(os.urandom(12))}:{b64url_encode(os.urandom(600))}",
    }
    data = encode_binary_frame(frame)
    with caplog.at_level(logging.DEBUG, logger="socialhome.services.gfs_ws_client"):
        await client._on_binary(data)
    assert got == [frame]
    assert any(f"bytes={len(data)}" in r.getMessage() for r in caplog.records)


@pytest.mark.parametrize("data", [b"", b"\x09\x00\x02{}", b"\x01\xff\xff{}"])
async def test_a_malformed_binary_frame_is_dropped_with_one_line(caplog, data):
    seed, _pub = _gen_keypair()
    got: list[dict] = []

    async def _relay(frame: dict) -> None:
        got.append(frame)

    client = GfsWebSocketClient(
        gfs_url="https://gfs.test",
        instance_id="sh-x",
        signing_key=seed,
        session_factory=lambda: None,
        on_relay=_relay,
    )
    with caplog.at_level(logging.WARNING):
        await client._on_binary(data)
    assert got == []
    assert "malformed binary frame" in caplog.text
    assert "Traceback" not in caplog.text


def test_the_hello_asks_for_binary_frames():
    seed, _pub = _gen_keypair()
    client = GfsWebSocketClient(
        gfs_url="https://gfs.test",
        instance_id="sh-x",
        signing_key=seed,
        session_factory=lambda: None,
        on_relay=None,
    )
    assert "ws_binary1" in client._build_hello()["accepts"]
    # No frame carries a plaintext writer cert any more (v_90): no label.
    assert "space_item_no_cert" not in client._build_hello()["accepts"]


async def test_on_text_dispatch_covers_every_frame_type():
    """Drive ``_on_text`` directly (no socket) so every dispatch branch
    is exercised deterministically — frame routing, the no-handler drop,
    malformed JSON, non-dict, and unknown types."""
    seed, _pub = _gen_keypair()
    got: dict[str, list[dict]] = {
        "relay": [],
        "highlight": [],
        "moment_public": [],
        "follow": [],
    }

    def _sink(key: str):
        async def _h(frame: dict) -> None:
            got[key].append(frame)

        return _h

    client = GfsWebSocketClient(
        gfs_url="https://gfs.test",
        instance_id="sh-x",
        signing_key=seed,
        session_factory=lambda: None,  # never started
        on_relay=_sink("relay"),
        on_highlight_signal=_sink("highlight"),
        on_moment_public=_sink("moment_public"),
        on_follow_changed=_sink("follow"),
    )

    await client._on_text(json.dumps({"type": "highlight_signal", "kind": "offer"}))
    # The retired public-moments index frame is ignored.
    await client._on_text(json.dumps({"type": "moment_signal", "kind": "offer"}))
    await client._on_text(json.dumps({"type": "incoming_public_moment", "payload": {}}))
    await client._on_text(
        json.dumps({"type": "incoming_public_moment_delete", "payload": {}})
    )
    await client._on_text(json.dumps({"type": "follow_changed", "action": "add"}))
    # v_62: a sealed moment key goes to the moment inbound, a key request to
    # the author-side notice handler.
    await client._on_text(json.dumps({"type": "moment_key", "payload": {}}))
    # v_66: delete certificates a reconnect brings go to the moment inbound.
    await client._on_text(json.dumps({"type": "moment_delete_certs", "certs": []}))
    # v_68: a follower's sealed reaction goes to the moment inbound too.
    await client._on_text(json.dumps({"type": "moment_reaction", "sealed": {}}))
    await client._on_text(json.dumps({"type": "moment_key_request"}))
    # Unknown type + non-dict + malformed JSON are all silently ignored.
    await client._on_text(json.dumps({"type": "who_knows"}))
    await client._on_text(json.dumps(123))
    await client._on_text("{not json")

    assert len(got["highlight"]) == 1
    assert len(got["moment_public"]) == 5
    assert len(got["follow"]) == 2


async def test_on_text_drops_frames_when_handlers_unset():
    """With no handlers attached, signal frames are dropped, not crashed."""
    seed, _pub = _gen_keypair()
    client = GfsWebSocketClient(
        gfs_url="https://gfs.test",
        instance_id="sh-y",
        signing_key=seed,
        session_factory=lambda: None,
        on_relay=_sink_noop,
    )
    # None of these have handlers — each hits its no-handler return branch.
    await client._on_text(json.dumps({"type": "highlight_signal"}))
    await client._on_text(json.dumps({"type": "moment_signal"}))
    await client._on_text(json.dumps({"type": "incoming_public_moment"}))
    await client._on_text(json.dumps({"type": "follow_changed"}))


async def _sink_noop(_frame: dict) -> None:
    return None


async def test_on_text_swallows_handler_exception():
    """A raising signal handler is logged, not propagated."""
    seed, _pub = _gen_keypair()

    async def _boom(_frame: dict) -> None:
        raise RuntimeError("boom")

    client = GfsWebSocketClient(
        gfs_url="https://gfs.test",
        instance_id="sh-z",
        signing_key=seed,
        session_factory=lambda: None,
        on_relay=_sink_noop,
        on_highlight_signal=_boom,
        on_moment_public=_boom,
        on_follow_changed=_boom,
    )
    # Must not raise.
    await client._on_text(json.dumps({"type": "highlight_signal"}))
    await client._on_text(json.dumps({"type": "moment_signal"}))
    await client._on_text(json.dumps({"type": "incoming_public_moment"}))
    await client._on_text(json.dumps({"type": "follow_changed"}))


async def test_on_text_server_info_updated_invokes_on_connected():
    """A ``server_info_updated`` frame re-runs the reconnect refresh hook
    (``on_connected``) and does NOT fall through to the relay handler."""
    seed, _pub = _gen_keypair()
    refreshed: list[int] = []
    relayed: list[dict] = []

    async def on_connected() -> None:
        refreshed.append(1)

    async def on_relay(frame: dict) -> None:
        relayed.append(frame)

    client = GfsWebSocketClient(
        gfs_url="https://gfs.test",
        instance_id="sh-info",
        signing_key=seed,
        session_factory=lambda: None,
        on_relay=on_relay,
        on_connected=on_connected,
    )

    await client._on_text(
        json.dumps({"type": "server_info_updated", "server_name": "X"})
    )

    assert refreshed == [1]
    assert relayed == []  # did not fall through to the relay handler


async def test_on_text_server_info_updated_without_hook_is_noop():
    """No ``on_connected`` wired → the frame is a safe no-op (no crash)."""
    seed, _pub = _gen_keypair()
    client = GfsWebSocketClient(
        gfs_url="https://gfs.test",
        instance_id="sh-info2",
        signing_key=seed,
        session_factory=lambda: None,
        on_relay=_sink_noop,
    )

    # Must not raise.
    await client._on_text(
        json.dumps({"type": "server_info_updated", "server_name": "Y"})
    )


# ── Auth-close detection (4401) + backoff ──────────────────────────────────────


async def test_client_sets_last_auth_error_on_4401(fake_gfs, http_session):
    """A server-initiated 4401 close surfaces the GFS reason on
    ``last_auth_error`` — under the bug the close is never detected so this
    stays ``None`` forever."""
    seed, _pub = _gen_keypair()
    fake_gfs.always_close = True
    fake_gfs.close_code = 4401
    fake_gfs.close_reason = "unknown-instance"

    async def on_relay(frame: dict) -> None:
        pass

    client = GfsWebSocketClient(
        gfs_url=fake_gfs.url,
        instance_id="sh-ae",
        signing_key=seed,
        session_factory=lambda: http_session,
        on_relay=on_relay,
        reconnect_delays=(0.05, 0.1),
    )
    await client.start()
    try:
        for _ in range(200):
            if client.last_auth_error is not None:
                break
            await asyncio.sleep(0.02)
        assert client.last_auth_error == "unknown-instance"
    finally:
        await client.stop()


async def test_client_sanitizes_malicious_close_reason(fake_gfs, http_session):
    """The GFS-controlled close reason flows into ``last_auth_error`` (logged
    + rendered in the SPA). A malicious/compromised GFS could embed newlines /
    control chars (log-injection) or an overlong string. The client MUST strip
    control chars and cap the length before storing it."""
    seed, _pub = _gen_keypair()
    fake_gfs.always_close = True
    fake_gfs.close_code = 4401
    # Newline + control chars + overlong. The WS close reason is ≤123 bytes;
    # stay under that so the close frame itself is valid.
    fake_gfs.close_reason = "evil\nINFO:forged log line" + "x" * 90

    async def on_relay(frame: dict) -> None:
        pass

    client = GfsWebSocketClient(
        gfs_url=fake_gfs.url,
        instance_id="sh-evil",
        signing_key=seed,
        session_factory=lambda: http_session,
        on_relay=on_relay,
        reconnect_delays=(0.05, 0.1),
    )
    await client.start()
    try:
        for _ in range(200):
            if client.last_auth_error is not None:
                break
            await asyncio.sleep(0.02)
        reason = client.last_auth_error
        assert reason is not None
        # No control characters (incl. newlines) survived.
        assert "\n" not in reason
        assert all(ch.isprintable() for ch in reason)
        # Capped length.
        assert len(reason) <= 80
        # Leading visible text is preserved.
        assert reason.startswith("evil")
    finally:
        await client.stop()


async def test_client_backs_off_on_repeated_auth_rejection(fake_gfs, http_session):
    """An always-rejecting GFS must NOT be hammered ~1/min-delay — the loop
    takes the auth-failure path (so ``attempt`` keeps growing and the backoff
    widens) instead of resetting to the floor delay every time."""
    seed, _pub = _gen_keypair()
    fake_gfs.always_close = True
    fake_gfs.close_code = 4401
    fake_gfs.close_reason = "unknown-instance"

    async def on_relay(frame: dict) -> None:
        pass

    client = GfsWebSocketClient(
        gfs_url=fake_gfs.url,
        instance_id="sh-bo",
        signing_key=seed,
        session_factory=lambda: http_session,
        on_relay=on_relay,
        reconnect_delays=(0.05, 0.1, 0.2),
    )
    await client.start()
    try:
        # Wait until the auth-failure path has been taken at least once.
        for _ in range(200):
            if client.last_auth_error is not None:
                break
            await asyncio.sleep(0.02)
        assert client.last_auth_error == "unknown-instance"

        # Observe a ~1.5s window. With growing backoff (0.05→0.1→0.2 then
        # clamped at 0.2) the worst case is ~1 connect / 0.2s ≈ 8 connects.
        # Under the bug (attempt reset → 0.05s floor) it would be ~30. Assert
        # a bound comfortably between the two so timing jitter can't flip it.
        start = fake_gfs.connect_count
        await asyncio.sleep(1.5)
        delta = fake_gfs.connect_count - start
        assert delta <= 15, f"too many reconnects ({delta}) — backoff not applied"
    finally:
        await client.stop()


async def test_client_clean_close_reconnects_promptly(fake_gfs, http_session):
    """A normal (1000) server close is NOT an auth failure — the client
    resets backoff and reconnects fast, ending up connected. Guards that the
    auth-close fix didn't turn every disconnect into a backoff."""
    seed, _pub = _gen_keypair()
    fake_gfs.close_first_connect = True
    fake_gfs.close_code = 1000
    fake_gfs.close_reason = "bye"

    async def on_relay(frame: dict) -> None:
        pass

    client = GfsWebSocketClient(
        gfs_url=fake_gfs.url,
        instance_id="sh-cc",
        signing_key=seed,
        session_factory=lambda: http_session,
        on_relay=on_relay,
        reconnect_delays=(0.05,),
    )
    await client.start()
    try:
        for _ in range(200):
            if fake_gfs.connect_count >= 2 and client.connected:
                break
            await asyncio.sleep(0.02)
        assert fake_gfs.connect_count >= 2
        assert client.connected
        # A clean close is not an auth failure.
        assert client.last_auth_error is None
    finally:
        await client.stop()


async def test_client_last_auth_error_clears_on_successful_connect(
    fake_gfs, http_session
):
    """After a rejected attempt sets ``last_auth_error``, flipping the server
    to accept must clear it once the session is live."""
    seed, _pub = _gen_keypair()
    fake_gfs.always_close = True
    fake_gfs.close_code = 4401
    fake_gfs.close_reason = "unknown-instance"

    async def on_relay(frame: dict) -> None:
        pass

    client = GfsWebSocketClient(
        gfs_url=fake_gfs.url,
        instance_id="sh-clear",
        signing_key=seed,
        session_factory=lambda: http_session,
        on_relay=on_relay,
        reconnect_delays=(0.05,),
    )
    await client.start()
    try:
        for _ in range(200):
            if client.last_auth_error is not None:
                break
            await asyncio.sleep(0.02)
        assert client.last_auth_error == "unknown-instance"

        # Flip the server to accept; the next connect succeeds.
        fake_gfs.always_close = False
        for _ in range(200):
            if client.connected and client.last_auth_error is None:
                break
            await asyncio.sleep(0.02)
        assert client.connected
        assert client.last_auth_error is None
    finally:
        await client.stop()


# ── envelope frames (§D2b invite bootstrap) ───────────────────────────────


async def test_client_dispatches_envelope_frames(fake_gfs, http_session):
    """``envelope`` frames — the sealed §D2b invite blob another household
    addressed to us — go to the invite-bootstrap handler, not ``on_relay``."""
    seed, _pub = _gen_keypair()
    envelopes: list[dict] = []
    relayed: list[dict] = []

    async def on_relay(frame: dict) -> None:
        relayed.append(frame)

    async def on_envelope(frame: dict) -> None:
        envelopes.append(frame)

    client = GfsWebSocketClient(
        gfs_url=fake_gfs.url,
        instance_id="sh-env",
        signing_key=seed,
        session_factory=lambda: http_session,
        on_relay=on_relay,
        on_envelope=on_envelope,
    )
    await client.start()
    try:
        for _ in range(100):
            if client.connected:
                break
            await asyncio.sleep(0.02)
        await fake_gfs.outbound.put(
            {
                "type": "envelope",
                "sealed": {
                    "kem_suite": "x25519",
                    "eph_pk": "ab" * 32,
                    "ciphertext": "deadbeef",
                },
            },
        )
        for _ in range(100):
            if envelopes:
                break
            await asyncio.sleep(0.02)
        assert len(envelopes) == 1
        assert envelopes[0]["sealed"]["ciphertext"] == "deadbeef"
        # Mutation guard: routing the frame to on_relay instead fails here.
        assert relayed == []
    finally:
        await client.stop()


async def test_client_attach_envelope_handler_late_binds(fake_gfs, http_session):
    """The redeem coordinator is wired after the WS client, so the handler
    must be attachable post-construction."""
    seed, _pub = _gen_keypair()
    envelopes: list[dict] = []

    async def on_envelope(frame: dict) -> None:
        envelopes.append(frame)

    client = GfsWebSocketClient(
        gfs_url=fake_gfs.url,
        instance_id="sh-env2",
        signing_key=seed,
        session_factory=lambda: http_session,
        on_relay=_sink_noop,
    )
    client.attach_envelope_handler(on_envelope)
    await client.start()
    try:
        for _ in range(100):
            if client.connected:
                break
            await asyncio.sleep(0.02)
        await fake_gfs.outbound.put({"type": "envelope", "sealed": {}})
        for _ in range(100):
            if envelopes:
                break
            await asyncio.sleep(0.02)
        assert len(envelopes) == 1
    finally:
        await client.stop()


async def test_on_text_drops_envelope_when_no_handler(caplog):
    """No handler attached → the frame is dropped, not crashed — but
    LOUDLY. The connection server deletes its queue row to hand us this
    frame, so a drop here loses the envelope permanently (a redeem that
    never completes, a space event that silently never lands). At DEBUG
    that was invisible on any normal deployment."""
    seed, _pub = _gen_keypair()
    client = GfsWebSocketClient(
        gfs_url="https://gfs.test",
        instance_id="sh-env3",
        signing_key=seed,
        session_factory=lambda: None,
        on_relay=_sink_noop,
    )
    with caplog.at_level(logging.WARNING):
        await client._on_text(json.dumps({"type": "envelope", "sealed": {}}))
    assert any(
        r.levelno == logging.WARNING and "no " in r.getMessage() for r in caplog.records
    )


async def test_on_text_swallows_envelope_handler_exception(caplog):
    """A rejected blob (bad signature, replay, …) is logged, never fatal —
    and the log line carries the rejection, not the ciphertext."""
    seed, _pub = _gen_keypair()

    async def boom(_frame: dict) -> None:
        raise ValueError("Replay detected: bootstrap nonce='n1'")

    client = GfsWebSocketClient(
        gfs_url="https://gfs.test",
        instance_id="sh-env4",
        signing_key=seed,
        session_factory=lambda: None,
        on_relay=_sink_noop,
        on_envelope=boom,
    )
    await client._on_text(
        json.dumps({"type": "envelope", "sealed": {"ciphertext": "secret-blob"}}),
    )
    assert "Replay detected" in caplog.text
    assert "secret-blob" not in caplog.text


@pytest.mark.parametrize(
    ("error", "text"),
    [
        (UnpairedPeerRefusedError, "No instance found for instance_id='x'"),
        # P9 (demo audit): a member that just learned our card sends before
        # the host's directory brings us its card — a handled drop.
        (NoMemberCardError, "no member card of this sender for this space"),
    ],
)
async def test_on_text_is_quiet_about_a_refusal_already_logged(caplog, error, text):
    """A relayed envelope its pipeline step refused and logged (a household
    whose row we dropped moments ago; a sender whose member card has not
    reached us yet) is a handled drop: the socket must not log it again at
    WARNING with a traceback, exactly like the inbox route and the
    DataChannel."""
    seed, _pub = _gen_keypair()

    async def refuse(_frame: dict) -> None:
        raise error(text)

    client = GfsWebSocketClient(
        gfs_url="https://gfs.test",
        instance_id="sh-env5",
        signing_key=seed,
        session_factory=lambda: None,
        on_relay=_sink_noop,
        on_envelope=refuse,
    )
    with caplog.at_level(logging.DEBUG):
        await client._on_text(json.dumps({"type": "envelope", "sealed": {}}))
    assert [r for r in caplog.records if r.levelno >= logging.WARNING] == []
    assert text in caplog.text


async def test_a_refused_media_frame_is_still_counted(monkeypatch):
    """The quiet path is for control envelopes; a media frame refused for
    the same reason still reaches the media-refusal note."""
    seed, _pub = _gen_keypair()

    async def refuse(_frame: dict) -> None:
        raise UnpairedPeerRefusedError("No instance found for instance_id='x'")

    client = GfsWebSocketClient(
        gfs_url="https://gfs.test",
        instance_id="sh-env6",
        signing_key=seed,
        session_factory=lambda: None,
        on_relay=_sink_noop,
        on_envelope=refuse,
    )
    noted: list[Exception] = []
    monkeypatch.setattr(
        GfsWebSocketClient, "_note_media_refused", lambda self, exc: noted.append(exc)
    )
    await client._on_text(json.dumps({"type": ENVELOPE_MEDIA_FRAME, "body": {}}))
    assert len(noted) == 1


async def test_stop_on_a_connected_client_returns_promptly_without_cancel(
    fake_gfs,
    http_session,
):
    """Regression: ``stop()`` used to set ``_stop`` and then wait while the
    loop sat in ``ws.receive()`` — which never looks at ``_stop`` — so every
    stop of a live link burned the full 5 s timeout and then cancelled the
    task mid-receive. It must close the socket so the loop exits cleanly."""
    seed, _pub = _gen_keypair()

    async def on_relay(_frame: dict) -> None:
        return None

    client = GfsWebSocketClient(
        gfs_url=fake_gfs.url,
        instance_id="sh-1",
        signing_key=seed,
        session_factory=lambda: http_session,
        on_relay=on_relay,
    )
    await client.start()
    for _ in range(100):
        if client.connected:
            break
        await asyncio.sleep(0.02)
    assert client.connected
    task = client._task
    assert task is not None

    started = time.monotonic()
    await client.stop()
    elapsed = time.monotonic() - started

    assert elapsed < 2.0, f"stop() took {elapsed:.2f}s on a live link"
    assert task.done() and not task.cancelled(), "loop was cancelled, not stopped"
    assert not client.connected


async def test_stop_cancels_a_loop_task_that_ends_cancelled():
    """``stop()``'s fallback: if awaiting the loop task raises (it timed out,
    or the task was already cancelled) the task is cancelled and dropped,
    never re-raised into the caller's shutdown path."""
    client = _make_idle_client()
    stuck = asyncio.create_task(asyncio.Event().wait())
    stuck.cancel()
    client._task = stuck

    await client.stop()

    assert client._task is None
    assert stuck.cancelled()


async def test_a_space_media_request_goes_to_its_handler():
    """v_83 — a GFS asks for a space blob a reader missed; no handler (an
    older wiring) drops it, a raising handler is logged, not propagated."""
    seed, _pub = _gen_keypair()
    got: list[dict] = []

    async def _h(frame: dict) -> None:
        got.append(frame)

    async def _boom(_frame: dict) -> None:
        raise RuntimeError("boom")

    client = GfsWebSocketClient(
        gfs_url="https://gfs.test",
        instance_id="sh-od",
        signing_key=seed,
        session_factory=lambda: None,
        on_relay=_sink_noop,
    )
    frame = {"type": "space_media_request", "ticket": "t"}
    await client._on_text(json.dumps(frame))
    client.attach_space_media_request_handler(_h)
    await client._on_text(json.dumps(frame))
    assert got == [frame]
    client.attach_space_media_request_handler(_boom)
    await client._on_text(json.dumps(frame))


# ── Binary relay media frames (v_87) ─────────────────────────────────────


def test_the_hello_lists_envelope_media():
    seed, _pub = _gen_keypair()
    client = GfsWebSocketClient(
        gfs_url="https://gfs.test",
        instance_id="sh-x",
        signing_key=seed,
        session_factory=lambda: None,
        on_relay=None,
    )
    assert "envelope_media" in client._build_hello()["accepts"]


async def test_a_relay_media_frame_goes_to_the_envelope_handler_unchanged():
    seed, _pub = _gen_keypair()
    got: list[dict] = []

    async def _env(frame: dict) -> None:
        got.append(frame)

    client = GfsWebSocketClient(
        gfs_url="https://gfs.test",
        instance_id="sh-x",
        signing_key=seed,
        session_factory=lambda: None,
        on_relay=None,
        on_envelope=_env,
    )
    data = b"\x00SHR\x01" + b"b" * 32 + os.urandom(1000)
    await client._on_binary(data)
    assert got == [{"type": "envelope_media", "body": data}]


async def test_a_relay_media_frame_without_a_handler_is_dropped_loudly(caplog):
    seed, _pub = _gen_keypair()
    client = GfsWebSocketClient(
        gfs_url="https://gfs.test",
        instance_id="sh-x",
        signing_key=seed,
        session_factory=lambda: None,
        on_relay=None,
    )
    with caplog.at_level(logging.WARNING):
        await client._on_binary(b"\x00SHR\x01" + b"b" * 32 + b"x")
    assert "no handler is attached" in caplog.text


async def test_refused_media_frames_warn_once_a_minute_without_a_traceback(caplog):
    seed, _pub = _gen_keypair()

    async def _refuse(frame: dict) -> None:
        raise ValueError("relay media frame does not open")

    client = GfsWebSocketClient(
        gfs_url="https://gfs.test",
        instance_id="sh-x",
        signing_key=seed,
        session_factory=lambda: None,
        on_relay=None,
        on_envelope=_refuse,
    )
    data = b"\x00SHR\x01" + b"b" * 32 + b"x"
    with caplog.at_level(logging.WARNING):
        for _ in range(5):
            await client._on_binary(data)
    warnings = [r for r in caplog.records if "media frame" in r.getMessage()]
    assert len(warnings) == 1
    assert "Traceback" not in caplog.text
    assert all(r.exc_info is None for r in warnings)


# ── v_97: the channel ring ───────────────────────────────────────────────


async def test_ring_answers_and_item_positions_go_to_on_ring(fake_gfs, http_session):
    """A ring answer goes to ``on_ring`` only; a relay item with a ring
    position goes to ``on_relay`` FIRST, then its position to ``on_ring``;
    every (re)connect tells ``on_ring`` first; a frame the household sends
    reaches the GFS."""
    seed, _pub = _gen_keypair()
    order: list[str] = []

    async def on_relay(frame: dict) -> None:
        order.append("relay")

    async def on_ring(frame: dict) -> None:
        order.append(f"ring:{frame['type']}")

    client = GfsWebSocketClient(
        gfs_url=fake_gfs.url,
        instance_id="sh-ring",
        signing_key=seed,
        session_factory=lambda: http_session,
        on_relay=on_relay,
        on_ring=on_ring,
    )
    assert await client.send_frame({"type": "channel_watch"}) is False
    await client.start()
    try:
        for _ in range(100):
            if client.connected:
                break
            await asyncio.sleep(0.02)
        await fake_gfs.outbound.put({"type": "channel_heads", "heads": []})
        await fake_gfs.outbound.put(
            {"type": "relay", "channel_id": "c" * 32, "seq": 1, "ring_id": "0" * 16}
        )
        await fake_gfs.outbound.put({"type": "relay", "channel_id": "c" * 32})
        for _ in range(100):
            if order.count("relay") == 2:
                break
            await asyncio.sleep(0.02)
        assert order == [
            f"ring:{RING_CONNECTED_FRAME}",
            "ring:channel_heads",
            "relay",
            "ring:relay",
            "relay",
        ]
        assert await client.send_frame({"type": "channel_watch", "watch": []})
    finally:
        await client.stop()


async def _loop_once_with(
    exc: BaseException, caplog, monkeypatch
) -> list[logging.LogRecord]:
    """Run one ``_loop`` round whose connect attempt raises ``exc``, then stop."""
    client = _make_idle_client()

    async def _fail(self: GfsWebSocketClient, _url: str) -> None:
        self._stop.set()
        raise exc

    monkeypatch.setattr(GfsWebSocketClient, "_run_once", _fail)
    with caplog.at_level(logging.INFO, logger="socialhome.services.gfs_ws_client"):
        await client._loop()
    return [r for r in caplog.records if "connection to" in r.getMessage()]


@pytest.mark.parametrize(
    "exc",
    [
        ConnectError("cannot connect"),
        ConnectionClosedError("server closed"),
        ConnectionRefusedError("refused"),
        TimeoutError(),
    ],
)
async def test_a_down_gfs_logs_one_line_without_a_traceback(exc, caplog, monkeypatch):
    """A GFS that is down or unreachable is an expected state: the reconnect
    loop says so in one INFO line, never with a traceback."""
    (record,) = await _loop_once_with(exc, caplog, monkeypatch)
    assert record.levelno == logging.INFO
    assert record.exc_info is None


async def test_an_unexpected_error_still_logs_its_traceback(caplog, monkeypatch):
    """Anything that isn't a connection error keeps its traceback, so a real
    bug in the session code stays diagnosable."""
    (record,) = await _loop_once_with(RuntimeError("bug"), caplog, monkeypatch)
    assert record.exc_info is not None


async def test_a_failing_refresh_on_server_info_updated_never_ends_the_session(caplog):
    """The refresh a ``server_info_updated`` frame runs may fail (it makes
    HTTP calls and DB writes). That failure is logged with its traceback and
    never escapes into the reconnect loop, where it would look like a
    connection failure and tear the healthy socket down."""
    seed, _pub = _gen_keypair()

    async def on_connected() -> None:
        raise OSError("disk full")

    async def on_relay(_frame: dict) -> None:
        return None

    client = GfsWebSocketClient(
        gfs_url="https://gfs.test",
        instance_id="sh-info",
        signing_key=seed,
        session_factory=lambda: None,
        on_relay=on_relay,
        on_connected=on_connected,
    )
    with caplog.at_level(logging.WARNING, logger="socialhome.services.gfs_ws_client"):
        await client._on_text(
            json.dumps({"type": "server_info_updated", "server_name": "X"})
        )
    (record,) = [r for r in caplog.records if "on_connected" in r.getMessage()]
    assert record.exc_info is not None


async def test_a_down_gfs_names_the_error_type(caplog, monkeypatch):
    """An error with an empty message still says what failed."""
    (record,) = await _loop_once_with(TimeoutError(), caplog, monkeypatch)
    assert "TimeoutError" in record.getMessage()


async def test_a_rejected_handshake_keeps_its_traceback(caplog, monkeypatch):
    """A 4xx/5xx on the WebSocket upgrade is not a transport error: it names
    the status and keeps its traceback."""
    exc = WebSocketHandshakeError("rejected", status_code=403)
    (record,) = await _loop_once_with(exc, caplog, monkeypatch)
    assert "HTTP 403" in record.getMessage()
    assert record.exc_info is not None


# ── Socket options and expected disconnects ───────────────────────────────


class _RefusingSession:
    """``websocket()`` records its config, then fails with *error*."""

    def __init__(self, error: BaseException) -> None:
        self.error = error
        self.configs: list = []

    async def websocket(self, url, *, config=None, **_kw):
        self.configs.append(config)
        raise self.error


def _client_on(session, **kw) -> GfsWebSocketClient:
    async def _noop(_frame: dict) -> None:
        return None

    return GfsWebSocketClient(
        gfs_url="http://gfs.invalid",
        instance_id="sh-1",
        signing_key=b"\x00" * 32,
        session_factory=lambda: session,
        on_relay=_noop,
        **kw,
    )


async def test_the_socket_keeps_the_old_heartbeat_and_pong_deadline():
    """A ping every 30 s; a peer whose pong does not come within 15 s is
    given up."""
    session = _RefusingSession(ConnectError("down"))
    with pytest.raises(ConnectError):
        await _client_on(session)._run_once("ws://gfs.invalid/gfs/ws")
    (config,) = session.configs
    assert config.ping_interval == 30.0
    assert config.ping_timeout == 15.0
    assert config.max_message_size == 4 * 1024 * 1024


async def _one_failed_attempt(error: BaseException, caplog) -> list:
    session = _RefusingSession(error)
    client = _client_on(session, reconnect_delays=(30.0,))
    with caplog.at_level(logging.INFO, logger="socialhome.services.gfs_ws_client"):
        await client.start()
        for _ in range(200):
            if session.configs:
                break
            await asyncio.sleep(0.01)
        await asyncio.sleep(0.01)
        await client.stop()
    return [r for r in caplog.records if "connection to" in r.getMessage()]


@pytest.mark.parametrize(
    "error",
    [
        ConnectError("refused"),
        TLSError("certificate verify failed"),
        ConnectionClosedError("reset"),
        TimeoutError(),
        OSError("unreachable"),
        WebSocketClosed(1009, "message too big"),
        WebSocketError("frame over max_message_size"),
    ],
    ids=lambda e: type(e).__name__,
)
async def test_an_expected_disconnect_is_one_line_without_traceback(error, caplog):
    """A GFS that is down, a broken TLS link or a socket the peer (or an
    oversize frame) closed is an expected state of a reconnect loop: one
    line, never a traceback on every retry."""
    (record,) = await _one_failed_attempt(error, caplog)
    assert record.exc_info is None
    assert type(error).__name__ in record.getMessage()


async def test_a_refused_upgrade_keeps_its_traceback(caplog, wirehawk_async_server):
    """The same with a server that answers the upgrade with a 403."""

    async def refuse(request: web.Request) -> web.Response:
        return web.Response(status=403)

    app = web.Application()
    app.add_route("GET", "/gfs/ws", refuse)
    server = await wirehawk_async_server(app)

    def _refusals() -> list:
        return [r for r in caplog.records if "HTTP 403" in r.getMessage()]

    async with new_client() as session:
        client = _client_on(session, reconnect_delays=(30.0,))
        client._gfs_url = server.base_url
        with caplog.at_level(logging.INFO, logger="socialhome.services.gfs_ws_client"):
            await client.start()
            for _ in range(200):
                if _refusals():
                    break
                await asyncio.sleep(0.01)
            await client.stop()
    (record,) = _refusals()
    assert record.exc_info is not None
