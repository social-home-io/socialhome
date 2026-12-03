"""A DataChannel's inbound turn is handed back while a handler waits on
the mesh (:mod:`socialhome.federation.inbound_turn`).

A peer's DataChannel frames are handled one at a time. A handler that
waits for a route discovery — whose SPACE_ROUTE_FOUND reply comes back on
that very channel — used to hold the channel until the discovery timed
out, so the reply was read only after the handler had given up
(federation-demo ``mesh-direct``: d's ANSWER to c's mesh-signalled OFFER
was lost every time d's cached route ran through a stopped household).
"""

from __future__ import annotations

import asyncio
import functools
import logging
import time
from types import SimpleNamespace

import orjson
import pytest

from socialhome.domain.events import SpaceSyncComplete
from socialhome.domain.federation import (
    DeliveryResult,
    FederationEvent,
    FederationEventType,
)
from socialhome.federation import inbound_turn
from socialhome.federation.federation_service import FederationService
from socialhome.federation.inbound_turn import (
    MAX_YIELDED_INBOUND,
    yield_inbound_turn,
)
from socialhome.federation.transport import FederationTransport
from tests.federation.test_route_discovery import _build_mesh


class _Inbox:
    async def send(self, *, instance, envelope_dict):
        return True, 200


async def _signal(to_instance_id, event_type, payload):
    return DeliveryResult(instance_id=to_instance_id, ok=True, status_code=200)


def _rowless_federation(mesh_send, *, holds_row: bool = False) -> SimpleNamespace:
    """What :meth:`FederationService.send_link_signal` reads of its self."""

    async def _holds_row(instance_id: str) -> bool:
        return holds_row

    async def _send_event(**kwargs) -> DeliveryResult:
        return DeliveryResult(instance_id=kwargs["to_instance_id"], ok=True)

    return SimpleNamespace(
        _holds_row=_holds_row,
        send_with_mesh_fallback=mesh_send,
        send_event=_send_event,
    )


def _transport(own_id: str, handler) -> FederationTransport:
    return FederationTransport(
        own_instance_id=own_id,
        https_inbox=_Inbox(),
        signaling_send=_signal,
        inbound_handler=handler,
    )


async def _read(channel: asyncio.Queue, on_inbound) -> None:
    """The DataChannel receive loop: one frame at a time, in order."""
    while True:
        frame = await channel.get()
        await on_inbound(frame)


async def test_a_handler_waiting_on_route_discovery_does_not_block_its_reply():
    """REGRESSION (federation-demo ``mesh-direct``): household d handles
    a frame from b (c's OFFER, routed through b) by sending to c, which
    needs a fresh route. The SPACE_ROUTE_FOUND for that discovery comes
    back from b — on the same DataChannel, behind the frame still being
    handled. The discovery must see it, not time out."""
    nodes = _build_mesh(
        {"d": ["b"], "b": ["d", "c"], "c": ["b"]},
        discovery_timeout_s=2.0,
    )
    d, b, c = nodes["d"], nodes["b"], nodes["c"]
    channel: asyncio.Queue = asyncio.Queue()  # b's DataChannel into d
    events: dict[str, FederationEvent] = {}
    routes: list = []

    async def _onto_channel(ev: FederationEvent) -> None:
        events[ev.msg_id] = ev
        await channel.put({"kind": "route_found", "msg_id": ev.msg_id})

    # b's sends to d ride the channel instead of landing directly.
    b.fed.peers[d.instance_id] = SimpleNamespace(
        service=SimpleNamespace(
            _on_find_route=d.service._on_find_route,
            _on_route_found=_onto_channel,
        )
    )

    async def _mesh_send(**kwargs) -> DeliveryResult:
        # d holds no row for c and no cached route: it discovers one.
        routes.append(await d.service.discover_route(kwargs["to_instance_id"]))
        return DeliveryResult(instance_id=kwargs["to_instance_id"], ok=True)

    fed = _rowless_federation(_mesh_send)

    async def _handler(from_instance: str, raw: bytes) -> None:
        frame = orjson.loads(raw)
        if frame["kind"] == "offer":
            # d answers c's OFFER — through the real send_link_signal.
            await FederationService.send_link_signal(
                fed,  # type: ignore[arg-type]
                c.instance_id,
                FederationEventType.FEDERATION_RTC_ANSWER,
                {"sdp": "answer"},
            )
        else:
            await d.service._on_route_found(events[frame["msg_id"]])

    t = _transport(d.instance_id, _handler)
    reader = asyncio.create_task(_read(channel, t._inbound_factory(b.instance_id)))
    try:
        started = time.monotonic()
        await channel.put({"kind": "offer"})
        async with asyncio.timeout(5):
            while not routes:
                await asyncio.sleep(0.01)
        elapsed = time.monotonic() - started
    finally:
        reader.cancel()
        await asyncio.gather(reader, return_exceptions=True)
        await t.close_all()
    assert routes[0] is not None, "the discovery timed out behind its own reply"
    path, _eph = routes[0]
    assert path == [d.instance_id, b.instance_id, c.instance_id]
    # Resolved by the reply's collection window, not the hard cap (2 × 2 s).
    assert elapsed < 4.0


async def test_frames_stay_in_order_until_a_handler_yields():
    """A handler that never yields keeps the channel: the receive loop does
    not start the next frame's handler before it ends (order unchanged)."""
    started: list[int] = []
    gate = asyncio.Event()

    async def _handler(from_instance: str, raw: bytes) -> None:
        frame = orjson.loads(raw)
        started.append(frame["n"])
        if frame["n"] == 1:
            await gate.wait()

    t = _transport("self-iid", _handler)
    channel: asyncio.Queue = asyncio.Queue()
    reader = asyncio.create_task(_read(channel, t._inbound_factory("peer")))
    try:
        await channel.put({"n": 1})
        await channel.put({"n": 2})
        await asyncio.sleep(0.05)
        assert started == [1]  # frame 2 waits behind frame 1's turn
        gate.set()
        async with asyncio.timeout(1):
            while started != [1, 2]:
                await asyncio.sleep(0.01)
    finally:
        reader.cancel()
        await asyncio.gather(reader, return_exceptions=True)
        await t.close_all()


async def test_a_handler_orphaned_by_its_reader_still_has_its_error_logged(caplog):
    """The receive loop cancelled (PeerConnection closed) while a handler
    holds its turn: the handler runs on, and its failure is logged."""
    gate = asyncio.Event()

    async def _handler(from_instance: str, raw: bytes) -> None:
        await gate.wait()
        raise RuntimeError("orphan-boom")

    t = _transport("self-iid", _handler)
    reading = asyncio.create_task(t._inbound_factory("peer")({"n": 1}))
    await asyncio.sleep(0.02)
    reading.cancel()
    await asyncio.gather(reading, return_exceptions=True)
    with caplog.at_level(logging.WARNING):
        gate.set()
        await asyncio.gather(*list(t._inbound_tasks), return_exceptions=True)
        await asyncio.sleep(0)
    assert "orphan-boom" in caplog.text
    await t.close_all()


async def test_a_yielded_handler_runs_on_and_is_cancelled_by_close_all():
    gate = asyncio.Event()
    finished: list[bool] = []

    async def _handler(from_instance: str, raw: bytes) -> None:
        yield_inbound_turn()
        await gate.wait()
        finished.append(True)

    t = _transport("self-iid", _handler)
    on_inbound = t._inbound_factory("peer")
    async with asyncio.timeout(1):
        await on_inbound({"n": 1})  # returns once the handler yields
    assert len(t._inbound_tasks) == 1
    await t.close_all()
    assert not t._inbound_tasks
    assert finished == []


async def test_yielded_handlers_are_bounded_per_channel():
    """At most MAX_YIELDED_INBOUND handlers of one channel run past their
    turn; the next one that yields holds the channel to its end, as before
    the turn could be yielded at all."""
    gate = asyncio.Event()

    async def _handler(from_instance: str, raw: bytes) -> None:
        yield_inbound_turn()
        await gate.wait()

    t = _transport("self-iid", _handler)
    on_inbound = t._inbound_factory("peer")
    async with asyncio.timeout(1):
        for n in range(MAX_YIELDED_INBOUND):
            await on_inbound({"n": n})
    over = asyncio.create_task(on_inbound({"n": "over"}))
    await asyncio.sleep(0.05)
    assert not over.done()
    gate.set()
    async with asyncio.timeout(1):
        await over
    # Another channel has its own budget.
    other = t._inbound_factory("other-peer")
    gate.clear()
    async with asyncio.timeout(1):
        await other({"n": 0})
    gate.set()
    await t.close_all()


async def test_a_failing_yielded_handler_is_logged(caplog):
    async def _handler(from_instance: str, raw: bytes) -> None:
        yield_inbound_turn()
        await asyncio.sleep(0)
        raise RuntimeError("boom")

    t = _transport("self-iid", _handler)
    on_inbound = t._inbound_factory("peer")
    with caplog.at_level(logging.WARNING):
        await on_inbound({"n": 1})
        await asyncio.gather(*list(t._inbound_tasks), return_exceptions=True)
        await asyncio.sleep(0)
    assert "boom" in caplog.text
    await t.close_all()


async def test_a_failing_handler_that_kept_its_turn_raises_to_the_reader():
    async def _handler(from_instance: str, raw: bytes) -> None:
        raise RuntimeError("boom")

    t = _transport("self-iid", _handler)
    with pytest.raises(RuntimeError, match="boom"):
        await t._inbound_factory("peer")({"n": 1})
    await t.close_all()


async def test_yield_outside_a_turn_is_a_no_op():
    yield_inbound_turn()  # an HTTPS-inbox request, a scheduler, a test
    assert inbound_turn._turn.get() is None


async def test_a_spawned_task_outliving_its_handler_cannot_yield_a_turn():
    turn = asyncio.Event()
    token = inbound_turn.hold_turn(turn)
    late = asyncio.Event()
    child = asyncio.create_task(_yields_after(late))
    inbound_turn.release_turn(token)  # the handler ended
    late.set()
    await child
    assert not turn.is_set()


async def _yields_after(gate: asyncio.Event) -> None:
    await gate.wait()
    yield_inbound_turn()


async def test_yield_sets_the_current_turn():
    turn = asyncio.Event()
    token = inbound_turn.hold_turn(turn)
    try:
        yield_inbound_turn()
    finally:
        inbound_turn.release_turn(token)
    assert turn.is_set()

    # A task the handler spawns inherits the context, not the handler's
    # remaining work: its yield is a no-op.
    parent_turn = asyncio.Event()
    token = inbound_turn.hold_turn(parent_turn)
    try:
        await asyncio.create_task(_yields())
    finally:
        inbound_turn.release_turn(token)
    assert not parent_turn.is_set()


async def _yields() -> None:
    yield_inbound_turn()


async def test_route_discovery_never_yields_a_turn_itself():
    """Yielding is opt-in at a call site: a shared helper that yielded would
    take the ordering of every handler below it (Fable review)."""
    nodes = _build_mesh({"a": ["b"], "b": ["a"]}, discovery_timeout_s=0.05)
    turn = asyncio.Event()
    token = inbound_turn.hold_turn(turn)
    try:
        assert await nodes["a"].service.discover_route(nodes["b"].instance_id)
    finally:
        inbound_turn.release_turn(token)
    assert not turn.is_set()


@pytest.mark.parametrize(("holds_row", "yields"), [(False, True), (True, False)])
async def test_a_link_signal_yields_the_turn_only_over_the_mesh(holds_row, yields):
    async def _mesh_send(**kwargs) -> DeliveryResult:
        return DeliveryResult(instance_id=kwargs["to_instance_id"], ok=True)

    fed = _rowless_federation(_mesh_send, holds_row=holds_row)
    turn = asyncio.Event()
    token = inbound_turn.hold_turn(turn)
    try:
        await FederationService.send_link_signal(
            fed,  # type: ignore[arg-type]
            "peer",
            FederationEventType.FEDERATION_RTC_ANSWER,
            {"sdp": "s"},
        )
    finally:
        inbound_turn.release_turn(token)
    assert turn.is_set() is yields


# ─── The §25.6 sync replies a mesh-only household gets (follow-up of F1) ───
#
# Each handler below answers a household it holds no row for through
# ``send_with_mesh_fallback`` — which may have to discover a route whose
# SPACE_ROUTE_FOUND comes back on the very channel the handler holds.


async def _reply_reaches_c(fed_for, handle) -> None:
    """Run ``handle(fed, c)`` as the handler of a frame on b's DataChannel
    into d, where ``fed_for(mesh_send, c)`` builds the service ``self``
    whose mesh send discovers a route d → c. Asserts the discovery saw its
    ROUTE_FOUND (read from that same channel) rather than timing out."""
    nodes = _build_mesh(
        {"d": ["b"], "b": ["d", "c"], "c": ["b"]},
        discovery_timeout_s=2.0,
    )
    d, b, c = nodes["d"], nodes["b"], nodes["c"]
    channel: asyncio.Queue = asyncio.Queue()
    events: dict[str, FederationEvent] = {}
    routes: list = []
    sent: list[tuple[str, FederationEventType]] = []

    async def _onto_channel(ev: FederationEvent) -> None:
        events[ev.msg_id] = ev
        await channel.put({"kind": "route_found", "msg_id": ev.msg_id})

    b.fed.peers[d.instance_id] = SimpleNamespace(
        service=SimpleNamespace(
            _on_find_route=d.service._on_find_route,
            _on_route_found=_onto_channel,
        )
    )

    async def _mesh_send(**kwargs) -> DeliveryResult:
        routes.append(await d.service.discover_route(kwargs["to_instance_id"]))
        sent.append((kwargs["to_instance_id"], kwargs["event_type"]))
        return DeliveryResult(instance_id=kwargs["to_instance_id"], ok=True)

    fed = fed_for(_mesh_send, c.instance_id)

    async def _handler(from_instance: str, raw: bytes) -> None:
        frame = orjson.loads(raw)
        if frame["kind"] == "go":
            await handle(fed, c.instance_id)
        else:
            await d.service._on_route_found(events[frame["msg_id"]])

    t = _transport(d.instance_id, _handler)
    reader = asyncio.create_task(_read(channel, t._inbound_factory(b.instance_id)))
    try:
        await channel.put({"kind": "go"})
        async with asyncio.timeout(5):
            while not routes:
                await asyncio.sleep(0.01)
    finally:
        reader.cancel()
        await asyncio.gather(reader, return_exceptions=True)
        await t.close_all()
    assert routes[0] is not None, "the discovery timed out behind its own reply"
    assert routes[0][0] == [d.instance_id, b.instance_id, c.instance_id]
    assert sent and sent[0][0] == c.instance_id


def _sync_fed(mesh_send, *, sync_manager, own: str = "d-self") -> SimpleNamespace:
    """What the §25.6 sync handlers read of their ``self``: a household
    that holds no row for the other party (reached only over the mesh)."""

    async def _no(*_a, **_kw) -> bool:
        return False

    fed = SimpleNamespace(
        _sync_manager=sync_manager,
        _own_instance_id=own,
        _stopping=False,
        _ice_servers=[],
        _holds_row=_no,
        is_space_session_peer=_no,
        peer_supports=_no,
        send_with_mesh_fallback=mesh_send,
    )
    fed._reached_over_mesh_only = functools.partial(
        FederationService._reached_over_mesh_only, fed
    )
    return fed


def _event(event_type: FederationEventType, frm: str, payload: dict) -> FederationEvent:
    return FederationEvent(
        msg_id="m-1",
        event_type=event_type,
        from_instance=frm,
        to_instance="d-self",
        timestamp="2026-11-30T00:00:00+00:00",
        payload=payload,
        space_id="sp-1",
    )


async def test_a_sync_complete_waiting_on_route_discovery_does_not_block_its_reply():
    """The sentinel of a relay-mode stream from a mesh-only host lands; our
    SPACE_SYNC_COMPLETE to it needs a fresh route (a hop went down). Without
    the hand-back the discovery timed out behind its own reply and the
    provider's session slot stayed taken until its stale reaper."""
    session = SimpleNamespace(provider_instance_id="", sentinel_landed=False)

    def _fed(mesh_send, c_id):
        session.provider_instance_id = c_id
        mgr = SimpleNamespace(
            get_session=lambda _sid: session, close_session=lambda _sid: None
        )
        return _sync_fed(mesh_send, sync_manager=mgr)

    async def _handle(fed, c_id):
        await FederationService._on_space_sync_landed(
            fed,  # type: ignore[arg-type]
            SpaceSyncComplete(
                space_id="sp-1", from_instance=c_id, sync_id="sy-1", clean=True
            ),
        )

    await _reply_reaches_c(_fed, _handle)
    assert session.sentinel_landed  # set before the turn was handed back


async def test_a_relay_begin_after_direct_failed_does_not_block_on_route_discovery():
    """Our direct sync with a mesh-only provider failed; the relay BEGIN we
    re-issue (``trigger_relay_sync``) needs a fresh route to it."""
    triggered: list[str] = []
    decision = SimpleNamespace(
        next_event=FederationEventType.SPACE_SYNC_BEGIN,
        next_payload={"sync_id": "sy-1", "prefer_direct": False},
    )

    async def _trigger(sync_id):
        triggered.append(sync_id)
        return decision

    def _fed(mesh_send, c_id):
        session = SimpleNamespace(
            requester_instance_id="d-self", provider_instance_id=c_id
        )
        mgr = SimpleNamespace(
            get_session=lambda _sid: session, trigger_relay_sync=_trigger
        )
        return _sync_fed(mesh_send, sync_manager=mgr)

    async def _handle(fed, c_id):
        await FederationService._handle_space_sync_direct_failed(
            fed,  # type: ignore[arg-type]
            _event(
                FederationEventType.SPACE_SYNC_DIRECT_FAILED,
                c_id,
                {"sync_id": "sy-1", "reason": "ice_timeout"},
            ),
        )

    await _reply_reaches_c(_fed, _handle)
    assert triggered == ["sy-1"]  # the relay state moved before the yield


def _sync_handler_calls():
    """Each audited sync site: (its fed ``sync_manager``, the call)."""
    session = SimpleNamespace(
        provider_instance_id="c-peer",
        requester_instance_id="d-self",
        sentinel_landed=False,
    )

    async def _refuse(**_kw):
        return SimpleNamespace(
            accepted=False,
            next_event=FederationEventType.SPACE_SYNC_DIRECT_FAILED,
            next_payload={"reason": "rate_limited"},
        )

    async def _relay(_sid):
        return SimpleNamespace(
            next_event=FederationEventType.SPACE_SYNC_BEGIN, next_payload={}
        )

    mgr = SimpleNamespace(
        get_session=lambda _sid: session,
        close_session=lambda _sid: None,
        begin_session=_refuse,
        trigger_relay_sync=_relay,
    )
    landed = SpaceSyncComplete(
        space_id="sp-1", from_instance="c-peer", sync_id="sy-1", clean=True
    )
    begin = _event(FederationEventType.SPACE_SYNC_BEGIN, "c-peer", {"sync_id": "sy-1"})
    failed = _event(
        FederationEventType.SPACE_SYNC_DIRECT_FAILED,
        "c-peer",
        {"sync_id": "sy-1", "reason": "ice_timeout"},
    )
    return mgr, [
        lambda fed: FederationService._on_space_sync_landed(fed, landed),
        lambda fed: FederationService._handle_space_sync_begin(fed, begin),
        lambda fed: FederationService._handle_space_sync_direct_failed(fed, failed),
    ]


@pytest.mark.parametrize("site", [0, 1, 2])
@pytest.mark.parametrize(("holds_row", "yields"), [(False, True), (True, False)])
async def test_sync_replies_yield_only_toward_a_mesh_only_household(
    site, holds_row, yields
):
    """A household we hold a row for is answered directly (no discovery):
    its handler keeps the channel's order. Only a mesh-only one yields —
    and never the refusal of a BEGIN (site 1): more handlers of that event
    run after it, and any household can provoke a refusal (Fable review)."""
    mgr, calls = _sync_handler_calls()

    async def _send(**kwargs) -> DeliveryResult:
        return DeliveryResult(instance_id=kwargs["to_instance_id"], ok=True)

    fed = _sync_fed(_send, sync_manager=mgr)

    async def _holds(_iid: str) -> bool:
        return holds_row

    fed._holds_row = _holds
    turn = asyncio.Event()
    token = inbound_turn.hold_turn(turn)
    try:
        await calls[site](fed)
    finally:
        inbound_turn.release_turn(token)
    assert turn.is_set() is (yields and site != 1)


async def test_a_failed_row_read_keeps_the_turn_and_still_sends():
    """Review M1/M7: reading the row raises — the handler keeps its turn
    (no yield on a guess) and its reply still goes out."""
    mgr, calls = _sync_handler_calls()
    sent: list[str] = []

    async def _send(**kwargs) -> DeliveryResult:
        sent.append(kwargs["to_instance_id"])
        return DeliveryResult(instance_id=kwargs["to_instance_id"], ok=True)

    fed = _sync_fed(_send, sync_manager=mgr)

    async def _boom(_iid: str) -> bool:
        raise RuntimeError("db gone")

    fed._holds_row = _boom
    for site in (0, 2):
        turn = asyncio.Event()
        token = inbound_turn.hold_turn(turn)
        try:
            await calls[site](fed)
        finally:
            inbound_turn.release_turn(token)
        assert not turn.is_set()
    assert sent == ["c-peer", "c-peer"]
