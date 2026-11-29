"""v_98 — mesh seats in :class:`FederationService`: the one routing rule
(a mesh seat with no live direct link is sent to as ``SPACE_ROUTED``), the
outbox redelivery, the relay-only rules a mesh seat must not take, and the
on-demand seat itself (:meth:`FederationService.ensure_mesh_seat`)."""

from __future__ import annotations

import dataclasses
from unittest.mock import AsyncMock, MagicMock

import pytest

from socialhome.domain.federation import (
    DeliveryResult,
    FederationEventType,
    InstanceSource,
)
from socialhome.domain.federation_capabilities import OURS
from socialhome.domain.media_chunking import (
    HTTPS_CHUNK_BYTES,
    routed_media_chunk_bytes,
)
from socialhome.federation.federation_service import (
    DELIVERY_ERROR_QUEUED,
    DELIVERY_ERROR_RELAY_CHUNK_RESIZE,
)
from socialhome.federation.transport import OFF_CHANNEL_EVENT_TYPES
from socialhome.infrastructure.outbox_processor import DeliveryOutcome
from tests.federation.test_federation_service import (
    InMemoryFederationRepo,
    InMemoryOutboxRepo,
    _make_kek_manager,
    _make_mesh_pair,
    _make_remote_instance,
    _make_service,
)

SPACE = "space-mesh-1"
POST = FederationEventType.SPACE_POST_CREATED


class _Transport:
    """The facade's surface these paths read: a link that is up or not."""

    def __init__(self, *, link: bool = False, rtc: bool = True) -> None:
        self.link = link
        self.rtc_enabled = rtc
        self.sent: list[dict] = []
        self.relayed: list[dict] = []

    def link_carries(self, instance_id: str, event_type: str) -> bool:
        return self.link and event_type not in OFF_CHANNEL_EVENT_TYPES

    def is_ready(self, instance_id: str) -> bool:
        return self.link

    def is_media_ready(self, instance_id: str) -> bool:
        return self.link

    async def send(self, *, instance, envelope_dict):
        self.sent.append(envelope_dict)
        return MagicMock(ok=self.link, via="rtc", status_code=None, error=None)

    async def send_via_gfs_relay(self, *, instance, envelope_dict):
        self.relayed.append(envelope_dict)
        return MagicMock(ok=False, via="gfs_relay", status_code=None, error="no_relay")

    async def relay_media_ready(self, instance) -> bool:
        return False

    async def relay_frame_ready(self, instance, **kw) -> bool:
        return False

    async def mailbox_reachable(self, instance, space_id) -> bool:
        return False


async def _env(*, link: bool = False, route=True, mesh_seat: bool = True):
    km = _make_kek_manager()
    repo = InMemoryFederationRepo()
    outbox = InMemoryOutboxRepo()
    svc, _ = _make_service(federation_repo=repo, outbox_repo=outbox, key_manager=km)
    inst, _key = _make_remote_instance(km)
    inst = dataclasses.replace(
        inst,
        source=InstanceSource.SPACE_SESSION,
        remote_inbox_url="",
        relay_via=None,
        seat_via_mesh=mesh_seat,
        proto_version=OURS,
    )
    await repo.save_instance(inst)
    transport = _Transport(link=link)
    svc.attach_transport(transport)
    path = [svc.own_instance_id, "relay-hop", inst.id]
    route_service, routed_handler, _discover, send_routed = _make_mesh_pair(
        route=(path, "eph") if route else None
    )
    svc.attach_mesh(route_service=route_service, routed_handler=routed_handler)
    host_hop = MagicMock()
    host_hop.send = AsyncMock(return_value=DeliveryResult(instance_id=inst.id, ok=True))
    svc.attach_member_mesh(host_hop=host_hop, mailbox_sender_check=AsyncMock())
    return svc, inst, transport, send_routed, outbox, host_hop


# ── the routing rule ──────────────────────────────────────────────────────


async def test_a_mesh_seat_with_no_link_is_sent_to_over_the_mesh():
    svc, inst, transport, send_routed, _o, _h = await _env(link=False)
    result = await svc.send_event(
        to_instance_id=inst.id, event_type=POST, payload={"x": 1}, space_id=SPACE
    )
    assert result.ok and result.via == "mesh"
    send_routed.assert_awaited_once()
    kw = send_routed.await_args.kwargs
    assert kw["inner_event_type"] is POST and kw["inner_payload"] == {"x": 1}
    assert transport.sent == [] and transport.relayed == []


async def test_a_mesh_seat_with_a_live_link_takes_the_link():
    svc, inst, transport, send_routed, _o, _h = await _env(link=True)
    result = await svc.send_event(
        to_instance_id=inst.id, event_type=POST, payload={"x": 1}, space_id=SPACE
    )
    assert result.ok and result.via == "rtc"
    assert len(transport.sent) == 1
    send_routed.assert_not_awaited()


async def test_link_signalling_to_a_mesh_seat_goes_over_the_mesh():
    """The RTC offer that sets up the link never rides it (off-channel):
    for a mesh seat it is signalled over the mesh, sealed end to end."""
    svc, inst, transport, send_routed, _o, _h = await _env(link=True)
    result = await svc.send_event(
        to_instance_id=inst.id,
        event_type=FederationEventType.FEDERATION_RTC_OFFER,
        payload={"sdp": "o"},
    )
    assert result.ok and result.via == "mesh"
    assert transport.sent == []
    send_routed.assert_awaited_once()


async def test_a_seat_made_through_a_gfs_keeps_the_relay():
    svc, inst, transport, send_routed, _o, _h = await _env(mesh_seat=False)
    await svc.send_event(
        to_instance_id=inst.id, event_type=POST, payload={"x": 1}, space_id=SPACE
    )
    send_routed.assert_not_awaited()
    # The transport's seat path (its link, else the GFS relay) — unchanged.
    assert len(transport.sent) == 1


async def test_no_route_queues_to_the_outbox():
    svc, inst, transport, _send_routed, outbox, _h = await _env(route=False)
    result = await svc.send_event(
        to_instance_id=inst.id, event_type=POST, payload={"x": 1}, space_id=SPACE
    )
    assert not result.ok and result.error == DELIVERY_ERROR_QUEUED
    assert [e.instance_id for e in outbox.entries()] == [inst.id]
    assert transport.relayed == []


async def test_a_dropped_ice_candidate_is_not_queued():
    svc, inst, _t, _s, outbox, _h = await _env(route=False)
    result = await svc.send_event(
        to_instance_id=inst.id,
        event_type=FederationEventType.FEDERATION_RTC_ICE,
        payload={"candidate": "c"},
    )
    assert not result.ok
    assert outbox.entries() == []


async def test_mesh_fallback_never_takes_the_host_hop_for_a_mesh_seat():
    svc, inst, _t, send_routed, _o, host_hop = await _env()
    result = await svc.send_with_mesh_fallback(
        to_instance_id=inst.id, event_type=POST, payload={"x": 1}, space_id=SPACE
    )
    assert result.ok
    host_hop.send.assert_not_awaited()
    send_routed.assert_awaited_once()


# ── outbox redelivery ─────────────────────────────────────────────────────


async def test_outbox_redelivers_a_mesh_seats_row_over_the_mesh():
    svc, inst, transport, send_routed, outbox, _h = await _env(route=False)
    await svc.send_event(
        to_instance_id=inst.id, event_type=POST, payload={"x": 2}, space_id=SPACE
    )
    (entry,) = outbox.entries()
    body = await svc.seal_outbox_entry(entry, inst)
    # The route is back.
    svc._route_service.discover_route = AsyncMock(
        return_value=([svc.own_instance_id, "hop", inst.id], "eph")
    )
    outcome = await svc.redeliver_to_mesh_seat(entry, inst, body)
    assert outcome is DeliveryOutcome.SUCCESS
    kw = send_routed.await_args.kwargs
    assert kw["inner_event_type"] is POST and kw["inner_payload"] == {"x": 2}
    assert transport.relayed == []


async def test_outbox_redelivery_over_a_link_that_came_up():
    svc, inst, transport, send_routed, outbox, _h = await _env(route=False)
    await svc.send_event(
        to_instance_id=inst.id, event_type=POST, payload={"x": 3}, space_id=SPACE
    )
    (entry,) = outbox.entries()
    body = await svc.seal_outbox_entry(entry, inst)
    transport.link = True
    outcome = await svc.redeliver_to_mesh_seat(entry, inst, body)
    assert outcome is DeliveryOutcome.SUCCESS
    assert len(transport.sent) == 1
    send_routed.assert_not_awaited()


async def test_outbox_redelivery_with_no_route_stays_transient():
    svc, inst, _t, _s, outbox, _h = await _env(route=False)
    await svc.send_event(
        to_instance_id=inst.id, event_type=POST, payload={"x": 4}, space_id=SPACE
    )
    (entry,) = outbox.entries()
    body = await svc.seal_outbox_entry(entry, inst)
    outcome = await svc.redeliver_to_mesh_seat(entry, inst, body)
    assert outcome is DeliveryOutcome.TRANSIENT


# ── relay-only rules a mesh seat never takes ──────────────────────────────


async def test_a_large_event_reaches_a_mesh_seat():
    svc, inst, *_ = await _env()
    assert await svc.large_event_reaches(inst.id, space_id=SPACE) is True


async def test_a_mesh_seat_gets_routed_sized_media_chunks():
    svc, inst, *_ = await _env()
    size = 5 * 1024 * 1024
    assert await svc.mesh_media_chunk_bytes(
        inst.id, file_size_bytes=size
    ) == routed_media_chunk_bytes(file_size_bytes=size)


async def test_a_full_chunk_to_a_mesh_seat_goes_over_the_mesh_not_resized():
    svc, inst, _t, send_routed, _o, _h = await _env()
    result = await svc.send_media_chunk(
        to_instance_id=inst.id,
        event_type=FederationEventType.SPACE_MEDIA_BLOB,
        payload={"space_id": SPACE, "chunk_index": 0},
        raw_chunk=b"\0" * HTTPS_CHUNK_BYTES,
        space_id=SPACE,
        mesh_fallback=True,
    )
    assert result.error != DELIVERY_ERROR_RELAY_CHUNK_RESIZE
    assert result.ok
    send_routed.assert_awaited_once()


async def test_our_web_address_goes_to_a_mesh_seat():
    svc, inst, *_ = await _env()
    svc.attach_web_base(AsyncMock(return_value="https://home.example.org/fed"))
    assert await svc.own_web_address(inst.id) == (
        f"https://home.example.org/fed/{inst.local_inbox_id}"
    )


# ── the seat on demand ────────────────────────────────────────────────────


async def test_ensure_mesh_seat_asks_the_attached_handshake():
    svc, *_ = await _env()
    seats = MagicMock()
    seats.ensure = AsyncMock(return_value=True)
    svc.attach_mesh_seats(seats)
    assert await svc.ensure_mesh_seat("holder-x", SPACE) is True
    seats.ensure.assert_awaited_once_with("holder-x", SPACE)


async def test_ensure_mesh_seat_without_the_handshake_makes_nothing():
    svc, *_ = await _env()
    assert await svc.ensure_mesh_seat("holder-x", SPACE) is False


@pytest.mark.parametrize(
    ("rtc", "base", "expected"),
    [
        (True, None, True),
        (False, "https://home.example.org/fed", True),
        (False, "http://192.168.1.5:8099/fed", False),
        (False, None, False),
    ],
)
async def test_direct_reachable(rtc, base, expected):
    svc, *_ = await _env()
    svc._transport.rtc_enabled = rtc
    if base is not None:
        svc.attach_web_base(AsyncMock(return_value=base))
    assert await svc.direct_reachable() is expected
