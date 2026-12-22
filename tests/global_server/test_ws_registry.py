"""Tests for ``GfsWebSocketRegistry`` (spec §24.12)."""

from __future__ import annotations

import asyncio
import os
from datetime import UTC, datetime
from typing import Any

import nbjson
import pytest

from socialhome.crypto import b64url_encode
from socialhome.domain.ws_binary_frame import decode_binary_frame
from socialhome.global_server import ws_registry as ws_registry_mod
from socialhome.global_server.ws_registry import GfsWebSocketRegistry

# ── Fakes ──────────────────────────────────────────────────────────────────────


class _FakeWS:
    """Stand-in for :class:`wirehawk.web.AsyncWebSocket`.

    The registry only calls ``send_text`` / ``send_bytes``, ``close`` and
    ``abort``; we record them so tests can assert on them, and a ``broken``
    flag triggers the same eviction path the real socket would on a dropped
    TCP connection. Closing (or aborting) fails the sends still in flight,
    as the real socket does.
    """

    def __init__(self, *, broken: bool = False) -> None:
        self.sent: list[str] = []
        self.sent_bytes = []
        self.closed_with: tuple[int, str] | None = None
        self.aborted = False
        self._broken = broken
        self.gone = asyncio.Event()

    @property
    def closed(self) -> bool:
        return self.closed_with is not None

    async def send_text(self, msg: str) -> None:
        if self._broken:
            raise ConnectionResetError("simulated drop")
        self.sent.append(msg)

    async def send_bytes(self, data: bytes) -> None:
        if self._broken:
            raise ConnectionResetError("simulated drop")
        self.sent_bytes.append(data)

    async def close(self, *, code: int = 1000, reason: str = "") -> None:
        self.closed_with = (code, reason)
        self.gone.set()

    def abort(self) -> None:
        self.aborted = True
        self.gone.set()

    async def stall(self) -> None:
        """A send the peer never reads: pending until the socket goes."""
        await self.gone.wait()
        raise ConnectionResetError("socket closed")


@pytest.fixture
def registry() -> GfsWebSocketRegistry:
    return GfsWebSocketRegistry()


# ── register / unregister ──────────────────────────────────────────────────────


async def test_register_then_unregister_clears_entry(registry):
    ws = _FakeWS()
    await registry.register("inst-1", ws)
    assert registry.is_connected("inst-1") is True
    assert registry.connection_count() == 1
    assert registry.connected_instances() == {"inst-1"}

    await registry.unregister("inst-1", ws)
    assert registry.is_connected("inst-1") is False
    assert registry.connection_count() == 0


async def test_register_evicts_previous_socket(registry):
    """A second connect for the same instance closes the first with 4409."""
    first = _FakeWS()
    second = _FakeWS()
    await registry.register("inst-1", first)
    await registry.register("inst-1", second)

    assert first.closed_with == (4409, "replaced")
    assert registry.is_connected("inst-1") is True
    assert registry.connection_count() == 1


async def test_unregister_ignores_stale_socket(registry):
    """Unregistering a socket that's already been replaced is a no-op."""
    first = _FakeWS()
    second = _FakeWS()
    await registry.register("inst-1", first)
    await registry.register("inst-1", second)
    # First's owner sees the close and tries to unregister itself —
    # but the registry now points at ``second``; nothing should change.
    await registry.unregister("inst-1", first)
    assert registry.is_connected("inst-1") is True


# ── send ───────────────────────────────────────────────────────────────────────


async def test_send_returns_false_when_no_socket(registry):
    delivered = await registry.send("nobody-home", {"type": "relay", "x": 1})
    assert delivered is False


async def test_send_pushes_json_payload(registry):
    ws = _FakeWS()
    await registry.register("inst-1", ws)

    delivered = await registry.send("inst-1", {"type": "relay", "x": 1})
    assert delivered is True
    assert len(ws.sent) == 1
    assert '"type": "relay"' in ws.sent[0] or '"type":"relay"' in ws.sent[0]


async def test_send_drops_dead_socket_on_failure(registry):
    ws = _FakeWS(broken=True)
    await registry.register("inst-1", ws)

    delivered = await registry.send("inst-1", {"type": "relay"})
    assert delivered is False
    # Dead socket is evicted so a second call returns False without retrying.
    assert registry.is_connected("inst-1") is False


async def test_send_serializes_default_str_for_unknown_types(registry):
    """Datetime-like objects survive json.dumps via the ``default=str`` fallback."""

    class _NotJsonNative:
        def __str__(self) -> str:
            return "stringified"

    ws = _FakeWS()
    await registry.register("inst-1", ws)
    payload: dict[str, Any] = {"type": "relay", "obj": _NotJsonNative()}

    delivered = await registry.send("inst-1", payload)
    assert delivered is True
    assert "stringified" in ws.sent[0]


async def test_send_unserialisable_frame_returns_false_without_raising(registry):
    """An encode failure must not escape ``send``. Fan-out gathers every
    delivery, so a raised TypeError propagated out of ``_deliver_one`` and
    turned the whole relay request into a 500."""

    class _Unhashable:
        """A key nbjson cannot encode — ``default=`` covers values, not keys."""

    ws = _FakeWS()
    await registry.register("inst-1", ws)
    payload: dict[Any, Any] = {"type": "relay", _Unhashable(): 1}

    delivered = await registry.send("inst-1", payload)
    assert delivered is False
    assert ws.sent == []
    # The socket itself is healthy — an encode bug must not evict it.
    assert registry.is_connected("inst-1") is True


async def test_send_unserialisable_frame_does_not_break_broadcast(registry):
    """One unserialisable frame returns 0 delivered rather than raising."""
    ws = _FakeWS()
    await registry.register("inst-1", ws)

    class _Unhashable:
        pass

    assert await registry.broadcast({_Unhashable(): 1}) == 0


# ── broadcast ────────────────────────────────────────────────────────────────────


async def test_broadcast_sends_to_every_connected_socket(registry):
    a, b, c = _FakeWS(), _FakeWS(), _FakeWS()
    await registry.register("inst-1", a)
    await registry.register("inst-2", b)
    await registry.register("inst-3", c)

    delivered = await registry.broadcast(
        {"type": "server_info_updated", "server_name": "New"}
    )

    assert delivered == 3
    for ws in (a, b, c):
        assert len(ws.sent) == 1
        assert "server_info_updated" in ws.sent[0]


async def test_broadcast_tolerates_failed_socket(registry):
    """A broken socket is evicted and not counted; the rest still receive."""
    good = _FakeWS()
    broken = _FakeWS(broken=True)
    await registry.register("inst-good", good)
    await registry.register("inst-broken", broken)

    delivered = await registry.broadcast(
        {"type": "server_info_updated", "server_name": "X"}
    )

    assert delivered == 1
    assert len(good.sent) == 1
    assert registry.is_connected("inst-broken") is False


async def test_broadcast_returns_zero_when_no_sockets(registry):
    delivered = await registry.broadcast({"type": "server_info_updated"})
    assert delivered == 0


# ── close_all ──────────────────────────────────────────────────────────────────


async def test_close_all_closes_every_socket(registry):
    a, b = _FakeWS(), _FakeWS()
    await registry.register("inst-1", a)
    await registry.register("inst-2", b)

    await registry.close_all()

    assert a.closed_with == (1001, "server-shutdown")
    assert b.closed_with == (1001, "server-shutdown")
    assert registry.connection_count() == 0


# ── stalled sockets ────────────────────────────────────────────────────────────


class _StalledWS(_FakeWS):
    """A peer that stopped reading: ``send_text`` blocks on a paused
    transport until the socket goes."""

    def __init__(self) -> None:
        super().__init__()
        self.send_started = asyncio.Event()

    async def send_text(self, msg: str) -> None:
        self.send_started.set()
        await self.stall()


async def test_a_stalled_send_times_out_returns_false_and_evicts(registry, monkeypatch):
    """A household that stops reading must not hold the sender (an envelope
    accept, a drain, a fan-out worker) until the heartbeat notices."""
    monkeypatch.setattr(ws_registry_mod, "WS_SEND_TIMEOUT_S", 0.02)
    ws = _StalledWS()
    await registry.register("inst-1", ws)

    assert await asyncio.wait_for(registry.send("inst-1", {"a": 1}), timeout=1) is False
    assert registry.is_connected("inst-1") is False
    # The stalled socket is closed in the background so the household
    # reconnects (and drains its queue) instead of hanging on.
    await registry.close_all()
    assert ws.closed_with is not None
    # The next send fails fast — no second stall.
    assert (
        await asyncio.wait_for(registry.send("inst-1", {"a": 1}), timeout=0.01) is False
    )


def test_send_timeout_is_the_documented_value():
    assert ws_registry_mod.WS_SEND_TIMEOUT_S == 10.0


# ── fan-out counters ───────────────────────────────────────────────────────────


async def test_a_delivered_frame_is_counted_by_kind_and_bytes(registry):
    ws = _FakeWS()
    await registry.register("inst-1", ws)
    frame = {"type": "relay", "event_type": "space_item", "payload": "é" * 100}
    assert await registry.send("inst-1", frame) is True
    snap = registry.fanout_stats.snapshot()
    assert snap["by_kind"] == {
        "relay:space_item": {"frames": 1, "bytes": len(ws.sent[0].encode())}
    }


async def test_an_undelivered_frame_is_not_counted(registry):
    await registry.register("inst-1", _FakeWS(broken=True))
    assert await registry.send("inst-1", {"type": "relay"}) is False
    assert await registry.send("nobody", {"type": "relay"}) is False
    assert registry.fanout_stats.snapshot()["total"] == {"frames": 0, "bytes": 0}


# ── ws_binary1 (binary frames, per connection) ─────────────────────────────

_CT = f"{b64url_encode(os.urandom(12))}:{b64url_encode(os.urandom(1040))}"
_ITEM = {
    "type": "relay",
    "space_id": "sp",
    "event_type": "space_item",
    "epoch": 3,
    "payload": _CT,
}


async def test_a_binary_socket_gets_a_binary_frame_and_a_text_one_text(registry):
    """Per connection: the same frame goes binary to the socket that asked
    and as text to the other — nobody falls back."""
    binary, text = _FakeWS(), _FakeWS()
    await registry.register("bin", binary, binary=True)
    await registry.register("txt", text)
    assert await registry.send("bin", _ITEM)
    assert await registry.send("txt", _ITEM)
    assert binary.sent == [] and len(binary.sent_bytes) == 1
    assert text.sent_bytes == [] and len(text.sent) == 1
    assert decode_binary_frame(binary.sent_bytes[0]) == nbjson.loads(text.sent[0])
    assert len(binary.sent_bytes[0]) < len(text.sent[0].encode()) * 0.8
    by_kind = registry.fanout_stats.snapshot()["by_kind"]["relay:space_item"]
    assert by_kind["bytes"] == len(binary.sent_bytes[0]) + len(text.sent[0])


async def test_a_frame_without_a_listed_ciphertext_stays_text(registry):
    ws = _FakeWS()
    await registry.register("bin", ws, binary=True)
    assert await registry.send("bin", {"type": "new_subscriber", "space_id": "sp"})
    assert len(ws.sent) == 1 and ws.sent_bytes == []


async def test_the_binary_header_encodes_exactly_like_a_text_frame(registry):
    """Same encoder for both (``default=str``, datetimes passed through it),
    so a binary follower reads the same values a text follower does."""
    binary, text = _FakeWS(), _FakeWS()
    await registry.register("bin", binary, binary=True)
    await registry.register("txt", text)
    frame = {**_ITEM, "when": datetime(2026, 1, 1, tzinfo=UTC)}
    assert await registry.send("bin", frame)
    assert await registry.send("txt", frame)
    assert decode_binary_frame(binary.sent_bytes[0]) == nbjson.loads(text.sent[0])


async def test_the_binary_choice_follows_the_current_socket(registry):
    first, second = _FakeWS(), _FakeWS()
    await registry.register("inst", first, binary=True)
    await registry.register("inst", second)  # reconnect without the label
    assert await registry.send("inst", _ITEM)
    assert len(second.sent) == 1 and second.sent_bytes == []
    await registry.register("inst", first, binary=True)
    await registry.unregister("inst", first)
    assert "inst" not in registry._binary


async def test_a_dead_binary_socket_is_evicted(registry):
    await registry.register("bin", _FakeWS(broken=True), binary=True)
    assert await registry.send("bin", _ITEM) is False
    assert registry.is_connected("bin") is False
    assert "bin" not in registry._binary


async def test_a_media_request_reaches_only_a_socket_that_serves_media(registry):
    """v_83 — ``space_media_request`` goes only to a socket whose hello
    listed ``space_media_serve``: an older household would drop it and leave
    the reader waiting, so ``send`` reports it undelivered instead. Per
    connection: a reconnect without the label drops it."""
    frame = {"type": "space_media_request", "ticket": "0" * 32}
    new, old = _FakeWS(), _FakeWS()
    await registry.register("new", new, media_serve=True)
    await registry.register("old", old)
    assert registry.takes("new", "space_media_request")
    assert not registry.takes("old", "space_media_request")
    assert registry.takes("old", "relay")
    assert not registry.takes("gone", "relay")
    assert await registry.send("new", frame)
    assert not await registry.send("old", frame)
    assert len(new.sent) == 1 and old.sent == []
    again = _FakeWS()
    await registry.register("new", again)
    assert not await registry.send("new", frame)
    await registry.register("new", again, media_serve=True)
    await registry.unregister("new", again)
    assert "new" not in registry._media_serve


# ── Binary relay media frames (v_87) ───────────────────────────────────────


async def test_media_goes_only_to_a_socket_that_listed_envelope_media(registry):
    labelled, plain = _FakeWS(), _FakeWS()
    await registry.register("lab", labelled, envelope_media=True)
    await registry.register("old", plain)
    assert registry.takes_media("lab") and not registry.takes_media("old")
    assert await registry.send_media("lab", b"\x00SHR-body")
    assert not await registry.send_media("old", b"\x00SHR-body")
    assert not await registry.send_media("nobody", b"\x00SHR-body")
    assert labelled.sent_bytes == [b"\x00SHR-body"] and plain.sent_bytes == []
    stats = registry.fanout_stats.snapshot()["by_kind"]["envelope_media"]
    assert stats["bytes"] == len(b"\x00SHR-body")


async def test_the_media_label_follows_the_current_socket(registry):
    first, second = _FakeWS(), _FakeWS()
    await registry.register("x", first, envelope_media=True)
    await registry.register("x", second)
    assert not registry.takes_media("x")
    await registry.unregister("x", second)
    assert not registry.takes_media("x")


async def test_a_dead_media_socket_is_evicted(registry):
    ws = _FakeWS(broken=True)
    await registry.register("x", ws, envelope_media=True)
    assert not await registry.send_media("x", b"\x00SHR")
    assert not registry.is_connected("x")


class _SlowBytesWS(_FakeWS):
    def __init__(self) -> None:
        super().__init__()
        self.flush = asyncio.Event()

    async def send_bytes(self, data: bytes) -> None:
        await self.flush.wait()
        self.sent_bytes.append(data)


async def test_a_slow_media_push_is_dropped_but_never_evicts_the_socket(
    registry, monkeypatch
):
    monkeypatch.setattr(ws_registry_mod, "WS_MEDIA_SEND_TIMEOUT_S", 0.05)
    ws = _SlowBytesWS()
    await registry.register("x", ws, envelope_media=True)
    assert not await registry.send_media("x", b"\x00SHR-slow")
    assert registry.is_connected("x")
    assert ws.closed_with is None
    # Control frames still go out on the same socket.
    assert await registry.send("x", {"type": "envelope", "sealed": {}})
    ws.flush.set()  # the dropped push still goes out
    await asyncio.sleep(0)
    assert ws.sent_bytes == [b"\x00SHR-slow"]


class _HeldBytesWS(_FakeWS):
    """A socket that has not written its media pushes yet: each
    ``send_bytes`` is pending until :attr:`flush` is set."""

    def __init__(self) -> None:
        super().__init__()
        self.flush = asyncio.Event()
        self.attempts = 0

    async def send_bytes(self, data: bytes) -> None:
        self.attempts += 1
        await self.flush.wait()
        self.sent_bytes.append(data)


async def _back_up(registry, monkeypatch, instance_id: str) -> _HeldBytesWS:
    """A media socket with one timed-out push it still has to write — more
    than ``WS_MEDIA_MAX_BUFFERED_BYTES`` unsent."""
    monkeypatch.setattr(ws_registry_mod, "WS_MEDIA_SEND_TIMEOUT_S", 0.02)
    monkeypatch.setattr(ws_registry_mod, "WS_MEDIA_MAX_BUFFERED_BYTES", 4)
    ws = _HeldBytesWS()
    await registry.register(instance_id, ws, envelope_media=True)
    assert not await registry.send_media(instance_id, b"\x00SHR-held")
    assert ws.attempts == 1
    return ws


async def test_media_is_not_pushed_onto_a_backed_up_socket(registry, monkeypatch):
    """Control frames must never queue behind media bytes: with more than
    ``WS_MEDIA_MAX_BUFFERED_BYTES`` still unsent — a timed-out push counts
    until the socket wrote it — the media push is skipped (the row stays
    queued) and the socket is kept."""
    busy = await _back_up(registry, monkeypatch, "x")
    assert not await registry.send_media("x", b"\x00SHR-1")
    assert busy.attempts == 1  # skipped, never handed to the socket
    assert registry.is_connected("x")
    # Once the socket wrote the held push, media flows again.
    busy.flush.set()
    for _ in range(3):
        await asyncio.sleep(0)
    assert await registry.send_media("x", b"\x00SHR-2")
    assert busy.sent_bytes == [b"\x00SHR-held", b"\x00SHR-2"]


async def test_the_unsent_count_is_dropped_with_a_failed_send(registry):
    """A send that fails leaves nothing counted against its socket."""
    ws = _FakeWS(broken=True)
    await registry.register("x", ws, envelope_media=True)
    assert not await registry.send_media("x", b"\x00SHR")
    await asyncio.sleep(0)
    assert registry._unsent == {}


# ── A failed push closes the socket; a cancelled one leaves it alone ──────────


class _RaisingWS(_FakeWS):
    """A socket whose sends raise *exc* — a reset peer, a closing transport,
    a server bug: whatever it is, this push did not go out."""

    def __init__(self, exc: BaseException) -> None:
        super().__init__()
        self._exc = exc

    async def send_text(self, msg: str) -> None:
        raise self._exc

    async def send_bytes(self, data: bytes) -> None:
        raise self._exc


async def _settle_closes(registry: GfsWebSocketRegistry) -> None:
    await asyncio.gather(*list(registry._closing), return_exceptions=True)


def _no_labels(registry: GfsWebSocketRegistry, instance_id: str) -> bool:
    return not any(
        instance_id in labels
        for labels in (
            registry._binary,
            registry._media_serve,
            registry._envelope_media,
        )
    )


_SEND_FAILURES = [
    OSError("broken pipe"),
    ConnectionResetError("reset by peer"),
    RuntimeError("transport closing"),
    ValueError("anything else"),
]


@pytest.mark.parametrize("exc", _SEND_FAILURES, ids=lambda e: type(e).__name__)
@pytest.mark.parametrize("binary", [False, True], ids=["text", "binary"])
async def test_a_push_that_raises_closes_and_drops_the_socket(registry, exc, binary):
    """Dropping the socket from the registry without closing it left the
    household connected but deaf: nothing more reached it, and it had no
    reason to reconnect (and drain what was queued meanwhile). A failed push
    now closes the socket too, so the household reconnects."""
    ws = _RaisingWS(exc)
    await registry.register(
        "inst-1", ws, binary=binary, media_serve=True, envelope_media=True
    )
    frame = {"type": "envelope", "sealed": {"ciphertext": "bm9uY2U:Y3Q"}}
    assert await registry.send("inst-1", frame) is False
    assert registry.is_connected("inst-1") is False
    await _settle_closes(registry)
    assert ws.closed_with is not None
    assert ws.closed_with[0] == ws_registry_mod.EVICT_SEND_FAILED_CODE
    assert _no_labels(registry, "inst-1")


@pytest.mark.parametrize("exc", _SEND_FAILURES, ids=lambda e: type(e).__name__)
async def test_a_media_push_that_raises_closes_and_drops_the_socket(registry, exc):
    ws = _RaisingWS(exc)
    await registry.register("inst-1", ws, envelope_media=True)
    assert await registry.send_media("inst-1", b"\x00SHR") is False
    assert registry.is_connected("inst-1") is False
    await _settle_closes(registry)
    assert ws.closed_with is not None
    assert ws.closed_with[0] == ws_registry_mod.EVICT_SEND_FAILED_CODE
    assert _no_labels(registry, "inst-1")


class _BlockingWS(_FakeWS):
    """A healthy socket whose push is still in flight when the CALLER is
    cancelled (a fan-out worker shut down, a request handler torn down)."""

    def __init__(self) -> None:
        super().__init__()
        self.started = asyncio.Event()

    async def send_text(self, msg: str) -> None:
        self.started.set()
        await self.stall()

    async def send_bytes(self, data: bytes) -> None:
        self.started.set()
        await self.stall()


@pytest.mark.parametrize("media", [False, True], ids=["frame", "media"])
async def test_a_cancelled_push_propagates_and_keeps_the_socket(registry, media):
    """The cancellation is the caller's, not the peer's: it must propagate
    (swallowing it broke the caller's own cancellation) and the socket —
    healthy, as the server writes a handed-over frame whole — stays fully
    registered, labels and all."""
    ws = _BlockingWS()
    await registry.register("inst-1", ws, envelope_media=True, media_serve=True)
    push = (
        registry.send_media("inst-1", b"\x00SHR")
        if media
        else registry.send("inst-1", {"type": "envelope", "sealed": {}})
    )
    task = asyncio.create_task(push)
    await ws.started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await _settle_closes(registry)
    assert registry.is_connected("inst-1")
    assert registry.takes_media("inst-1")
    assert registry.takes("inst-1", "space_media_request")
    assert ws.closed_with is None
    ws.abort()  # end the frame still in flight
    await asyncio.sleep(0)


async def test_a_backed_up_media_skip_keeps_the_socket_open(registry, monkeypatch):
    """The deliberate skip (#1325) is not a failure: no eviction, no close."""
    busy = await _back_up(registry, monkeypatch, "x")
    assert not await registry.send_media("x", b"\x00SHR-1")
    await _settle_closes(registry)
    assert registry.is_connected("x")
    assert busy.closed_with is None
    busy.flush.set()
    await asyncio.sleep(0)


# ── v_97: ring sockets take a channel item only while watching ──────────

_CH = "a" * 32


def _item(**extra) -> dict:
    return {
        "type": "relay",
        "channel_id": _CH,
        "epoch": 1,
        "payload": "p",
        "seq": 1,
        "ring_id": "0" * 16,
        **extra,
    }


async def test_a_ring_socket_skips_unwatched_items_without_queueing(registry):
    ws = _FakeWS()
    await registry.register("inst-1", ws, ring=True)
    assert registry.ring_instances() == ["inst-1"]
    # Reported delivered (the ring holds it), nothing sent.
    assert await registry.send("inst-1", _item()) is True
    assert ws.sent == []
    registry.set_watching("inst-1", add=[_CH], remove=())
    assert await registry.send("inst-1", _item()) is True
    assert len(ws.sent) == 1
    registry.set_watching("inst-1", add=[], remove=(_CH,))
    assert await registry.send("inst-1", _item()) is True
    assert len(ws.sent) == 1


async def test_direct_sends_reach_a_ring_socket_and_push_all_is_no_bypass(registry):
    ws = _FakeWS()
    await registry.register("inst-1", ws, ring=True)
    # No item bypasses the watch filter (a ``push_all`` key means nothing).
    assert await registry.send("inst-1", _item(push_all=True)) is True
    assert ws.sent == []
    assert await registry.send_direct("inst-1", _item()) is True
    # Not a channel item at all: never filtered.
    assert await registry.send("inst-1", {"type": "envelope", "sealed": {}}) is True
    assert len(ws.sent) == 2


async def test_a_v96_socket_takes_every_item_and_watches_nothing(registry):
    ws = _FakeWS()
    await registry.register("inst-1", ws)
    registry.set_watching("inst-1", add=[_CH], remove=())
    assert registry.watching("inst-1") == frozenset()
    assert await registry.send("inst-1", _item()) is True
    assert len(ws.sent) == 1


async def test_a_v96_socket_skips_an_item_a_v97_household_published(registry):
    """M6 — an item published with ``ring_class`` comes from a v_97
    household, which sends a v_96 member household the legacy event too: a
    v_96 socket would only log it as unsupported (double traffic)."""
    ws = _FakeWS()
    await registry.register("inst-1", ws)
    assert registry.skips_live("inst-1", _item(ring_class="durable")) is True
    assert await registry.send("inst-1", _item(ring_class="durable")) is True
    assert ws.sent == []
    # A v_96 publisher's item (no ring class) still reaches it.
    assert await registry.send("inst-1", _item()) is True
    assert len(ws.sent) == 1


async def test_watching_is_bounded_and_dies_with_the_socket(registry, monkeypatch):
    monkeypatch.setattr(ws_registry_mod, "MAX_WATCHED_CHANNELS", 2)
    ws = _FakeWS()
    await registry.register("inst-1", ws, ring=True)
    registry.set_watching("inst-1", add=["1" * 32, "2" * 32, "3" * 32], remove=())
    assert len(registry.watching("inst-1")) == 2
    assert registry.is_current("inst-1", ws)
    # A new socket starts watching nothing; the old one's set is gone.
    ws2 = _FakeWS()
    await registry.register("inst-1", ws2, ring=True)
    assert registry.watching("inst-1") == frozenset()
    await registry.unregister("inst-1", ws2)
    assert registry.ring_instances() == []
    assert not registry.is_current("inst-1", ws2)


async def test_an_item_from_no_ring_always_reaches_a_ring_socket(registry):
    """A frame without a ring position (an older node in a mixed cluster)
    can't be fetched later, so the watch filter never drops it."""
    ws = _FakeWS()
    await registry.register("inst-1", ws, ring=True)
    plain = {"type": "relay", "channel_id": _CH, "epoch": 1, "payload": "p"}
    assert await registry.send("inst-1", plain) is True
    assert len(ws.sent) == 1


async def test_a_closed_ring_socket_is_not_reported_delivered(registry):
    ws = _FakeWS()
    await registry.register("inst-1", ws, ring=True)
    await registry.unregister("inst-1", ws)
    assert await registry.send("inst-1", _item()) is False
    assert registry.watching("inst-1") == frozenset()
