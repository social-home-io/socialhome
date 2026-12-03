"""Coverage fill for :class:`FederationService` inbound handlers.

These handlers receive a :class:`FederationEvent` + dispatch to a
downstream service. Tests fire each handler directly with a stubbed
service wired so every branch (service attached vs None, missing
fields, etc.) is exercised.
"""

from __future__ import annotations

import asyncio
import base64
import logging
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import socialhome.federation.federation_service as fed_mod
from socialhome.crypto import ReplayCache
from socialhome.domain.events import (
    PairingIntroRelayReceived,
    SpaceSyncComplete,
    SpaceSyncDeferred,
)
from socialhome.domain.federation import (
    MULTI_EVENT_TYPES,
    MULTI_SEND_EXCLUDED_EVENT_TYPES,
    RTC_SIGNAL_EVENT_TYPES,
    DeliveryResult,
    FederationEventType,
    InstanceSource,
    PairingStatus,
)
from socialhome.federation.federation_service import FederationService
from socialhome.federation.sync_manager import PendingSyncRequest, SyncSessionManager
from socialhome.federation.sync_rtc import SyncSessionRecord


def _event(
    event_type: str,
    payload: dict,
    *,
    from_instance: str = "peer-1",
    space_id: str | None = None,
):
    return SimpleNamespace(
        event_type=event_type,
        payload=payload,
        from_instance=from_instance,
        space_id=space_id,
    )


@pytest.fixture
def svc():
    """Construct a FederationService without running create_app — enough
    for the inbound handlers, which don't need a real DB."""
    return _bare_svc()


def _bare_svc(own_instance_id: str = "self-iid") -> FederationService:
    """The :func:`svc` fixture's service; a test playing both households of
    one exchange builds the second with its own id."""
    s = FederationService.__new__(FederationService)
    # Minimal state for the handlers we test.
    s._bus = MagicMock()
    s._bus.publish = AsyncMock()
    s._dm_routing_service = None
    s._typing_service = None
    s._presence_service = None
    s._transport = None
    s._call_signaling = None
    s._sync_manager = None
    s._sync_begin_admitted = None
    s._space_sync_service = None
    s._space_sync_receiver = None
    # F8 — the §25.6 streams this household serves, ended by ``stop``.
    s._stopping = False
    s._sync_stream_tasks = set()
    # #648 — the mesh BEGIN path drops the cached route to the requester
    # before streaming, and rejections go out over the mesh fallback.
    s._route_service = None
    s._routed_handler = None
    s._last_mesh_begin_at = {}
    s._own_instance_id = own_instance_id
    s._own_identity_seed = b"\x00" * 32
    s._ice_servers = []
    # Paired by default: ``is_confirmed_peer`` / ``send_with_mesh_fallback``
    # read ``remote_instances`` through this repo, so the requester-side
    # sync helpers short-circuit into (the usually patched) ``send_event``
    # exactly as they did before the mesh-aware conversion. Mesh tests
    # flip ``get_instance`` to return ``None`` (no pairing row).
    s._federation_repo = MagicMock()
    s._federation_repo.get_instance = AsyncMock(
        return_value=SimpleNamespace(
            status=PairingStatus.CONFIRMED, source=InstanceSource.MANUAL
        ),
    )
    return s


def _unpair(svc) -> None:
    """Make every counterpart look like a mesh-only household — no
    ``remote_instances`` row at all (the shape that used to hit
    ``send_event: unknown instance``)."""
    svc._federation_repo.get_instance = AsyncMock(return_value=None)


def _attach_mesh(svc, *, target: str):
    """Wire a route service + routed handler so ``send_with_mesh_fallback``
    takes the SPACE_ROUTED branch. Returns the ``send_routed`` mock."""
    route_service = MagicMock()
    route_service.cooldown_remaining = MagicMock(return_value=0.0)
    route_service.discover_route = AsyncMock(
        return_value=([svc._own_instance_id, "relay", target], "eph-pk"),
    )
    route_service.invalidate = AsyncMock()
    route_service.invalidate_if_eph = AsyncMock(return_value=True)
    routed_handler = MagicMock()
    routed_handler.send_routed = AsyncMock(return_value="route-id")
    svc._route_service = route_service
    svc._routed_handler = routed_handler
    return routed_handler.send_routed


def _unknown_instance_warnings(caplog) -> list[logging.LogRecord]:
    return [
        r
        for r in caplog.records
        if r.levelno >= logging.WARNING and "unknown instance" in r.getMessage()
    ]


# ─── _handle_pairing_intro_relay ─────────────────────────────────────


async def test_handle_pairing_intro_relay_publishes_event(svc):
    await svc._handle_pairing_intro_relay(
        _event(
            "PAIRING_INTRO_RELAY",
            {"target_instance_id": "target", "message": "hi"},
        )
    )
    svc._bus.publish.assert_awaited_once()
    published = svc._bus.publish.await_args.args[0]
    assert isinstance(published, PairingIntroRelayReceived)
    assert published.target_instance_id == "target"


async def test_handle_pairing_intro_relay_truncates_message(svc):
    huge = "x" * 10_000
    await svc._handle_pairing_intro_relay(
        _event(
            "PAIRING_INTRO_RELAY",
            {"target_instance_id": "t", "message": huge},
        )
    )
    msg = svc._bus.publish.await_args.args[0].message
    assert len(msg) == 500


# ─── _handle_dm_relay ────────────────────────────────────────────────


async def test_handle_dm_relay_noop_without_service(svc):
    # No routing service attached → silent return.
    await svc._handle_dm_relay(_event("DM_RELAY", {"message_id": "m"}))


async def test_handle_dm_relay_delegates(svc):
    svc._dm_routing_service = MagicMock()
    svc._dm_routing_service.handle_inbound_relay = AsyncMock(
        return_value="delivered",
    )
    await svc._handle_dm_relay(_event("DM_RELAY", {"message_id": "m"}))
    svc._dm_routing_service.handle_inbound_relay.assert_awaited_once()


# ─── _handle_dm_user_typing ─────────────────────────────────────────


async def test_handle_dm_user_typing_noop_without_service(svc):
    await svc._handle_dm_user_typing(_event("DM_USER_TYPING", {}))


async def test_handle_dm_user_typing_delegates(svc):
    svc._typing_service = MagicMock()
    svc._typing_service.handle_remote_typing = AsyncMock()
    await svc._handle_dm_user_typing(_event("DM_USER_TYPING", {}))
    svc._typing_service.handle_remote_typing.assert_awaited_once()


# ─── _handle_presence_updated ───────────────────────────────────────


async def test_handle_presence_updated_no_service_logs(svc):
    await svc._handle_presence_updated(
        _event("PRESENCE_UPDATED", {"status": "online"}),
    )


async def test_handle_presence_updated_delegates(svc):
    svc._presence_service = MagicMock()
    svc._presence_service.apply_remote = AsyncMock()
    await svc._handle_presence_updated(
        _event("PRESENCE_UPDATED", {"status": "away"}),
    )
    svc._presence_service.apply_remote.assert_awaited_once()


# ─── _handle_transport_event ────────────────────────────────────────


async def test_handle_transport_event_no_transport_noop(svc):
    await svc._handle_transport_event(
        _event(FederationEventType.FEDERATION_RTC_OFFER, {"sdp": "x"}),
    )


async def test_handle_transport_event_offer(svc):
    svc._transport = MagicMock()
    svc._transport.on_rtc_offer = AsyncMock()
    ev = _event(FederationEventType.FEDERATION_RTC_OFFER, {"sdp": "x"})
    # enum-typed event_type for match/case.
    ev.event_type = FederationEventType.FEDERATION_RTC_OFFER
    await svc._handle_transport_event(ev)
    svc._transport.on_rtc_offer.assert_awaited_once()


async def test_handle_transport_event_answer(svc):
    svc._transport = MagicMock()
    svc._transport.on_rtc_answer = AsyncMock()
    ev = _event(FederationEventType.FEDERATION_RTC_ANSWER, {"sdp": "x"})
    ev.event_type = FederationEventType.FEDERATION_RTC_ANSWER
    await svc._handle_transport_event(ev)
    svc._transport.on_rtc_answer.assert_awaited_once()


async def test_handle_transport_event_ice(svc):
    svc._transport = MagicMock()
    svc._transport.on_rtc_ice = AsyncMock()
    ev = _event(FederationEventType.FEDERATION_RTC_ICE, {"candidate": "c"})
    ev.event_type = FederationEventType.FEDERATION_RTC_ICE
    await svc._handle_transport_event(ev)
    svc._transport.on_rtc_ice.assert_awaited_once()


# ─── _handle_call_signal ────────────────────────────────────────────


async def test_handle_call_signal_no_signaler_noop(svc):
    await svc._handle_call_signal(_event("CALL_SIGNAL", {}))


async def test_handle_call_signal_delegates(svc):
    svc._call_signaling = MagicMock()
    svc._call_signaling.handle_federated_signal = AsyncMock()
    await svc._handle_call_signal(_event("CALL_SIGNAL", {}))
    svc._call_signaling.handle_federated_signal.assert_awaited_once()


# ─── _handle_space_sync_complete ────────────────────────────────────


async def test_handle_space_sync_complete_no_manager(svc):
    await svc._handle_space_sync_complete(_event("SPACE_SYNC_COMPLETE", {}))


async def test_handle_space_sync_complete_delegates(svc):
    svc._sync_manager = MagicMock()
    svc._sync_manager.close_session = MagicMock()
    svc._sync_manager.get_session = MagicMock(
        return_value=SimpleNamespace(requester_instance_id="peer-a")
    )
    await svc._handle_space_sync_complete(
        _event("SPACE_SYNC_COMPLETE", {"sync_id": "s1"}, from_instance="peer-a"),
    )
    svc._sync_manager.close_session.assert_called_once_with("s1")


async def test_handle_space_sync_complete_only_from_the_requester(svc):
    """Only the household the stream went to may end a session."""
    svc._sync_manager = MagicMock()
    svc._sync_manager.close_session = MagicMock()
    svc._sync_manager.get_session = MagicMock(
        return_value=SimpleNamespace(requester_instance_id="peer-a")
    )
    svc._space_sync_service = MagicMock()
    svc._space_sync_service.confirm_complete = AsyncMock()
    await svc._handle_space_sync_complete(
        _event("SPACE_SYNC_COMPLETE", {"sync_id": "s1"}, from_instance="peer-b"),
    )
    svc._sync_manager.close_session.assert_not_called()
    # A forged completion never advances the requester's §25.6 watermark.
    svc._space_sync_service.confirm_complete.assert_not_awaited()


async def test_handle_space_sync_complete_confirms_the_stream_before_closing(svc):
    """The requester's completion is what advances its incremental-sync
    watermark — recorded from the session, before the session is freed."""
    session = SimpleNamespace(requester_instance_id="peer-a")
    order: list[str] = []
    svc._sync_manager = MagicMock()
    svc._sync_manager.get_session = MagicMock(return_value=session)
    svc._sync_manager.close_session = MagicMock(
        side_effect=lambda _sid: order.append("close")
    )
    svc._space_sync_service = MagicMock()

    async def _confirm(record):
        assert record is session
        order.append("confirm")

    svc._space_sync_service.confirm_complete = _confirm
    await svc._handle_space_sync_complete(
        _event(
            "SPACE_SYNC_COMPLETE",
            {"sync_id": "s1", "clean": True},
            from_instance="peer-a",
        ),
    )
    assert order == ["confirm", "close"]


@pytest.mark.parametrize("payload", [{"clean": False}, {}, {"clean": "yes"}])
async def test_an_unclean_or_unmarked_completion_never_confirms(svc, payload):
    """The requester could not apply every chunk (or did not say): the
    session is freed, the watermark stays — the next periodic session
    re-streams what the household did not store."""
    svc._sync_manager = MagicMock()
    svc._sync_manager.get_session = MagicMock(
        return_value=SimpleNamespace(requester_instance_id="peer-a")
    )
    svc._sync_manager.close_session = MagicMock()
    svc._space_sync_service = MagicMock()
    svc._space_sync_service.confirm_complete = AsyncMock()
    await svc._handle_space_sync_complete(
        _event(
            "SPACE_SYNC_COMPLETE",
            {"sync_id": "s1", **payload},
            from_instance="peer-a",
        ),
    )
    svc._space_sync_service.confirm_complete.assert_not_awaited()
    svc._sync_manager.close_session.assert_called_once_with("s1")


async def test_a_landed_stream_frees_both_sessions(svc):
    """The provider used to keep every finished stream's session until the
    30-minute stale reaper — three per household — so a household that
    restarted could not be served again (the federation demo's missed page
    delete). The requester now closes its own session and tells the
    provider (SPACE_SYNC_COMPLETE), which frees its slot."""
    svc._sync_manager = MagicMock()
    svc._sync_manager.close_session = MagicMock()
    svc._sync_manager.get_session = MagicMock(
        return_value=SimpleNamespace(provider_instance_id="host")
    )
    with patch.object(
        FederationService, "send_with_mesh_fallback", new_callable=AsyncMock
    ) as send:
        await svc._on_space_sync_landed(
            SpaceSyncComplete(
                space_id="sp", from_instance="host", sync_id="s9", clean=True
            )
        )
        await asyncio.sleep(0)  # the close runs once this delivery returned
    svc._sync_manager.close_session.assert_called_once_with("s9")
    send.assert_awaited_once_with(
        to_instance_id="host",
        event_type=FederationEventType.SPACE_SYNC_COMPLETE,
        payload={"sync_id": "s9", "space_id": "sp", "clean": True},
        space_id="sp",
    )


async def test_a_sentinel_from_another_household_closes_nothing(svc):
    """The sentinel names a sync id; only that session's provider may end
    it. A paired peer that learned our sync id with another provider must
    not cut that stream short by signing a sentinel naming it."""
    svc._sync_manager = MagicMock()
    svc._sync_manager.close_session = MagicMock()
    svc._sync_manager.get_session = MagicMock(
        return_value=SimpleNamespace(provider_instance_id="host")
    )
    with patch.object(
        FederationService, "send_with_mesh_fallback", new_callable=AsyncMock
    ) as send:
        await svc._on_space_sync_landed(
            SpaceSyncComplete(space_id="sp", from_instance="intruder", sync_id="s9")
        )
        await asyncio.sleep(0)
    svc._sync_manager.close_session.assert_not_called()
    send.assert_not_awaited()


async def test_a_landed_stream_without_a_sync_id_sends_nothing(svc):
    svc._sync_manager = MagicMock()
    with patch.object(
        FederationService, "send_with_mesh_fallback", new_callable=AsyncMock
    ) as send:
        await svc._on_space_sync_landed(
            SpaceSyncComplete(space_id="sp", from_instance="host")
        )
    send.assert_not_awaited()


# ─── _handle_space_sync_begin ──────────────────────────────────────


async def test_handle_space_sync_begin_no_manager(svc):
    await svc._handle_space_sync_begin(
        _event("SPACE_SYNC_BEGIN", {"sync_id": "s", "space_id": "sp"}),
    )


async def test_handle_space_sync_begin_missing_fields(svc):
    svc._sync_manager = MagicMock()
    svc._sync_manager.begin_session = AsyncMock()
    await svc._handle_space_sync_begin(_event("SPACE_SYNC_BEGIN", {}))
    svc._sync_manager.begin_session.assert_not_awaited()


async def test_handle_space_sync_begin_accepted_no_prefer_direct(svc):
    """Accepted with ``prefer_direct=False`` flips the session into
    HTTPS-mode (Part C) and immediately schedules ``stream_initial``
    — the chunks ride ``SPACE_SYNC_CHUNK`` federation events instead
    of waiting on an SDP / ICE handshake. Without this path the
    relay-fallback ``trigger_relay_sync`` returned a BEGIN that the
    provider accepted and then ignored, so a peer that couldn't
    open a DataChannel got stuck."""
    record = SimpleNamespace(
        sync_id="s",
        rtc=None,
        transport_mode="rtc",
    )
    svc._sync_manager = MagicMock()
    svc._sync_manager.begin_session = AsyncMock(
        return_value=SimpleNamespace(
            accepted=True,
            next_event=None,
            next_payload=None,
        ),
    )
    svc._sync_manager.get_session = MagicMock(return_value=record)
    svc._space_sync_service = MagicMock()
    svc._space_sync_service.stream_initial = AsyncMock()
    await svc._handle_space_sync_begin(
        _event(
            "SPACE_SYNC_BEGIN",
            {"sync_id": "s", "space_id": "sp", "sync_mode": "initial"},
            space_id="sp",
        )
    )
    # Yield once so the create_task body runs.
    await asyncio.sleep(0)
    assert record.transport_mode == "https"
    svc._space_sync_service.stream_initial.assert_awaited_once_with(record)


@pytest.mark.parametrize(("accepted", "called"), [(True, True), (False, False)])
async def test_only_an_admitted_begin_reaches_the_roster_repair(svc, accepted, called):
    """Review C1: the roster repair runs only for a BEGIN the S-6 / S-8
    admission let in — never for one refused (rate limited, too many
    sessions), so a member cannot buy a snapshot per BEGIN past 5/h."""
    svc._sync_manager = MagicMock()
    svc._sync_manager.begin_session = AsyncMock(
        return_value=SimpleNamespace(
            accepted=accepted,
            next_event=None
            if accepted
            else FederationEventType.SPACE_SYNC_DIRECT_FAILED,
            next_payload=None if accepted else {"reason": "rate_limited"},
        ),
    )
    svc._sync_manager.get_session = MagicMock(
        return_value=SimpleNamespace(sync_id="s", rtc=None, transport_mode="rtc")
    )
    svc._space_sync_service = MagicMock()
    svc._space_sync_service.stream_initial = AsyncMock()
    seen: list = []

    async def _admitted(event):
        seen.append(event)

    svc.attach_sync_begin_admitted(_admitted)
    event = _event(
        "SPACE_SYNC_BEGIN",
        {"sync_id": "s", "space_id": "sp", "sync_mode": "incremental"},
        space_id="sp",
    )
    with patch.object(
        FederationService, "send_with_mesh_fallback", new_callable=AsyncMock
    ):
        await svc._handle_space_sync_begin(event)
        await asyncio.sleep(0)
    assert (seen == [event]) is called
    assert bool(seen) is called


@pytest.mark.parametrize(
    ("wire", "parsed"),
    [(12, 12), (None, None), ("12", None), (-3, None), (2**63, None)],
)
async def test_handle_space_sync_begin_parses_the_have_seq_echo(svc, wire, parsed):
    """The BEGIN's ``have_seq`` (migration 0087) reaches the session parsed:
    only a non-negative int survives; anything else streams in full."""
    svc._sync_manager = MagicMock()
    svc._sync_manager.begin_session = AsyncMock(
        return_value=SimpleNamespace(accepted=False, next_event=None)
    )
    payload = {"sync_id": "s", "space_id": "sp", "sync_mode": "incremental"}
    if wire is not None:
        payload["have_seq"] = wire
    await svc._handle_space_sync_begin(
        _event("SPACE_SYNC_BEGIN", payload, space_id="sp")
    )
    kwargs = svc._sync_manager.begin_session.await_args.kwargs
    assert kwargs["have_seq"] == parsed
    assert kwargs["sync_mode"] == "incremental"


async def test_handle_space_sync_begin_parses_a_verified_fetch(svc):
    """Phase 3: ``rows: true`` + the ``have`` hint reach the session parsed;
    a malformed hint asks for listings only."""
    svc._sync_manager = MagicMock()
    svc._sync_manager.begin_session = AsyncMock(
        return_value=SimpleNamespace(accepted=False, next_event=None)
    )
    hint = base64.urlsafe_b64encode(b"\x05" * 8).decode().rstrip("=")
    for extra, parsed in (
        ({"rows": True, "have": hint}, (True, frozenset({b"\x05" * 8}))),
        ({"rows": True, "have": 3}, (False, None)),
        ({}, (False, None)),
    ):
        payload = {"sync_id": "s", "space_id": "sp", "sync_mode": "buckets", **extra}
        await svc._handle_space_sync_begin(
            _event("SPACE_SYNC_BEGIN", payload, space_id="sp")
        )
        kwargs = svc._sync_manager.begin_session.await_args.kwargs
        assert (kwargs["want_rows"], kwargs["have"]) == parsed


async def test_handle_space_sync_begin_parses_the_sync_page(svc):
    """v_95: the BEGIN's ``page`` reaches the session parsed (root as raw
    bytes); a malformed one is dropped — the requester then gets the full
    vector."""
    svc._sync_manager = MagicMock()
    svc._sync_manager.begin_session = AsyncMock(
        return_value=SimpleNamespace(accepted=False, next_event=None)
    )
    root = b"\x07" * 32
    good = {
        "signer": "h",
        "epoch": 2,
        "seq": 5,
        "issued_at": 6,
        "root": base64.urlsafe_b64encode(root).decode().rstrip("="),
    }
    for wire, parsed in (
        (good, {**good, "root": root}),
        ({"signer": "h"}, None),
        ("x", None),
    ):
        payload = {"sync_id": "s", "space_id": "sp", "page": wire}
        await svc._handle_space_sync_begin(
            _event("SPACE_SYNC_BEGIN", payload, space_id="sp")
        )
        kwargs = svc._sync_manager.begin_session.await_args.kwargs
        assert kwargs["page_ref"] == parsed


async def test_handle_space_sync_begin_parses_the_buckets(svc):
    """v_95: a ``buckets`` session's bucket list reaches the session parsed
    and bounded (≤ 8 distinct indices), anything else dropped."""
    svc._sync_manager = MagicMock()
    svc._sync_manager.begin_session = AsyncMock(
        return_value=SimpleNamespace(accepted=False, next_event=None)
    )
    for wire, parsed in (([5, 1, 5], [5, 1]), (list(range(9)), None), ("x", None)):
        payload = {
            "sync_id": "s",
            "space_id": "sp",
            "sync_mode": "buckets",
            "buckets": wire,
        }
        await svc._handle_space_sync_begin(
            _event("SPACE_SYNC_BEGIN", payload, space_id="sp")
        )
        assert svc._sync_manager.begin_session.await_args.kwargs["buckets"] == parsed


async def test_handle_space_sync_begin_offer_has_no_signaling_node(svc):
    """The OFFER carries only the SDP + ICE servers — the GFS is never asked
    for a signaling node, so it learns nothing about the sync."""
    record = SimpleNamespace()
    record.rtc = SimpleNamespace(create_offer=AsyncMock(return_value="sdp-x"))
    svc._sync_manager = MagicMock()
    svc._sync_manager.begin_session = AsyncMock(
        return_value=SimpleNamespace(
            accepted=True,
            next_event=None,
            next_payload=None,
        ),
    )
    svc._sync_manager.get_session = MagicMock(return_value=record)
    with (
        patch.object(
            FederationService,
            "is_confirmed_peer",
            new_callable=AsyncMock,
            return_value=True,
        ),
        patch.object(
            FederationService,
            "send_event",
            new_callable=AsyncMock,
        ) as send_mock,
    ):
        await svc._handle_space_sync_begin(
            _event(
                "SPACE_SYNC_BEGIN",
                {
                    "sync_id": "s3",
                    "space_id": "sp",
                    "sync_mode": "initial",
                    "prefer_direct": True,
                },
                space_id="sp",
            ),
        )
        sent_payload = send_mock.await_args.kwargs["payload"]
    assert sent_payload == {"sync_id": "s3", "sdp_offer": "sdp-x", "ice_servers": []}


async def test_handle_space_sync_begin_rejected_sends_to_v20_peer(svc):
    """A non-member SPACE_SYNC_BEGIN from a v_20+ peer triggers a
    SPACE_SYNC_REJECTED reply so the member can reconcile its stub.

    Routed through ``send_with_mesh_fallback`` rather than ``send_event``
    (#648): a mesh-only requester is by definition not a CONFIRMED peer,
    so a bare ``send_event`` reply is silence — and a requester met with
    silence retries until it hits the rate limit.
    """
    svc._sync_manager = MagicMock()
    svc._sync_manager.begin_session = AsyncMock(
        return_value=SimpleNamespace(
            accepted=False,
            reason="not_a_member",
            next_event=FederationEventType.SPACE_SYNC_REJECTED,
            next_payload={
                "sync_id": "s9",
                "space_id": "sp",
                "reason": "removed",
            },
        ),
    )
    with (
        patch.object(
            FederationService,
            "peer_supports",
            new_callable=AsyncMock,
            return_value=True,
        ),
        patch.object(
            FederationService,
            "send_with_mesh_fallback",
            new_callable=AsyncMock,
        ) as send_mock,
    ):
        await svc._handle_space_sync_begin(
            _event(
                "SPACE_SYNC_BEGIN",
                {"sync_id": "s9", "space_id": "sp"},
                space_id="sp",
            ),
        )
    send_mock.assert_awaited_once()
    kwargs = send_mock.await_args.kwargs
    assert kwargs["event_type"] is FederationEventType.SPACE_SYNC_REJECTED
    assert kwargs["payload"]["reason"] == "removed"


async def test_handle_space_sync_begin_rejected_silent_for_sub_v20_peer(svc):
    """The SAME reject against a sub-v_20 peer (no SPACE_SYNC_REJECTED
    handler) falls back to the S-1 silent drop — no send."""
    svc._sync_manager = MagicMock()
    svc._sync_manager.begin_session = AsyncMock(
        return_value=SimpleNamespace(
            accepted=False,
            reason="not_a_member",
            next_event=FederationEventType.SPACE_SYNC_REJECTED,
            next_payload={
                "sync_id": "s10",
                "space_id": "sp",
                "reason": "dissolved",
            },
        ),
    )
    with (
        patch.object(
            FederationService,
            "peer_supports",
            new_callable=AsyncMock,
            return_value=False,
        ),
        patch.object(
            FederationService,
            "send_event",
            new_callable=AsyncMock,
        ) as send_mock,
    ):
        await svc._handle_space_sync_begin(
            _event(
                "SPACE_SYNC_BEGIN",
                {"sync_id": "s10", "space_id": "sp"},
                space_id="sp",
            ),
        )
    send_mock.assert_not_awaited()


async def test_handle_space_sync_begin_link_joined_requester_forced_https(svc):
    """A requester seated from an invite link (``space_session``) is CONFIRMED
    but relay-only: its own peer-class step refuses SPACE_SYNC_OFFER / _ICE
    from us, so the host streams in relay mode even on ``prefer_direct``."""
    record = SimpleNamespace(sync_id="l1", rtc=None, transport_mode="rtc")
    svc._sync_manager = MagicMock()
    svc._sync_manager.begin_session = AsyncMock(
        return_value=SimpleNamespace(accepted=True, next_event=None, next_payload=None),
    )
    svc._sync_manager.get_session = MagicMock(return_value=record)
    svc._space_sync_service = MagicMock()
    svc._space_sync_service.stream_initial = AsyncMock()
    svc._federation_repo.get_instance = AsyncMock(
        return_value=SimpleNamespace(
            status=PairingStatus.CONFIRMED, source=InstanceSource.SPACE_SESSION
        ),
    )
    with patch.object(
        FederationService, "send_event", new_callable=AsyncMock
    ) as send_mock:
        await svc._handle_space_sync_begin(
            _event(
                "SPACE_SYNC_BEGIN",
                {
                    "sync_id": "l1",
                    "space_id": "sp",
                    "sync_mode": "initial",
                    "prefer_direct": True,
                },
                space_id="sp",
            ),
        )
        await asyncio.sleep(0)
    assert record.transport_mode == "https"
    svc._space_sync_service.stream_initial.assert_awaited_once_with(record)
    assert not [
        c
        for c in send_mock.await_args_list
        if c.kwargs.get("event_type") is FederationEventType.SPACE_SYNC_OFFER
    ]
    assert await svc.is_space_session_peer("x")


async def test_handle_space_sync_begin_mesh_requester_forced_https(svc):
    """A mesh-only (non-confirmed) requester is forced to HTTPS mode
    even when its BEGIN says ``prefer_direct=True`` — WebRTC ICE can't
    traverse a relay, so the host streams chunks over SPACE_SYNC_CHUNK
    instead of an RTC offer it could never deliver."""
    record = SimpleNamespace(
        sync_id="m1",
        rtc=None,
        transport_mode="rtc",
    )
    svc._sync_manager = MagicMock()
    svc._sync_manager.begin_session = AsyncMock(
        return_value=SimpleNamespace(
            accepted=True,
            next_event=None,
            next_payload=None,
        ),
    )
    svc._sync_manager.get_session = MagicMock(return_value=record)
    svc._space_sync_service = MagicMock()
    svc._space_sync_service.stream_initial = AsyncMock()
    with (
        patch.object(
            FederationService,
            "is_confirmed_peer",
            new_callable=AsyncMock,
            return_value=False,
        ),
        patch.object(
            FederationService,
            "send_event",
            new_callable=AsyncMock,
        ) as send_mock,
    ):
        await svc._handle_space_sync_begin(
            _event(
                "SPACE_SYNC_BEGIN",
                {
                    "sync_id": "m1",
                    "space_id": "sp",
                    "sync_mode": "initial",
                    "prefer_direct": True,
                },
                space_id="sp",
            ),
        )
        await asyncio.sleep(0)
    assert record.transport_mode == "https"
    svc._space_sync_service.stream_initial.assert_awaited_once_with(record)
    # No RTC offer is sent to a peer that can't complete the handshake.
    send_mock.assert_not_awaited()


async def test_handle_space_sync_begin_confirmed_prefer_direct_uses_rtc(svc):
    """A CONFIRMED direct peer with ``prefer_direct=True`` still takes
    the RTC path — an SDP offer is built and SPACE_SYNC_OFFER is sent."""
    record = SimpleNamespace()
    record.rtc = SimpleNamespace(create_offer=AsyncMock(return_value="sdp-x"))
    svc._sync_manager = MagicMock()
    svc._sync_manager.begin_session = AsyncMock(
        return_value=SimpleNamespace(
            accepted=True,
            next_event=None,
            next_payload=None,
        ),
    )
    svc._sync_manager.get_session = MagicMock(return_value=record)
    with (
        patch.object(
            FederationService,
            "is_confirmed_peer",
            new_callable=AsyncMock,
            return_value=True,
        ),
        patch.object(
            FederationService,
            "send_event",
            new_callable=AsyncMock,
        ) as send_mock,
    ):
        await svc._handle_space_sync_begin(
            _event(
                "SPACE_SYNC_BEGIN",
                {
                    "sync_id": "c1",
                    "space_id": "sp",
                    "sync_mode": "initial",
                    "prefer_direct": True,
                },
                space_id="sp",
            ),
        )
    record.rtc.create_offer.assert_awaited_once()
    send_mock.assert_awaited_once()
    assert (
        send_mock.await_args.kwargs["event_type"]
        is FederationEventType.SPACE_SYNC_OFFER
    )


def _quiet_begin_svc(svc, *, quiet: bool):
    record = SimpleNamespace(sync_id="q1", transport_mode="rtc")
    record.rtc = SimpleNamespace(
        create_offer=AsyncMock(return_value="sdp-x"), close=MagicMock()
    )
    rtc = record.rtc
    svc._sync_manager = MagicMock()
    svc._sync_manager.begin_session = AsyncMock(
        return_value=SimpleNamespace(accepted=True, next_event=None, next_payload=None),
    )
    svc._sync_manager.get_session = MagicMock(return_value=record)
    svc._space_sync_service = MagicMock()
    svc._space_sync_service.stream_initial = AsyncMock()
    svc._space_sync_service.is_quiet = AsyncMock(return_value=quiet)
    return record, rtc


async def _quiet_begin(svc, payload: dict):
    with (
        patch.object(
            FederationService,
            "is_confirmed_peer",
            new_callable=AsyncMock,
            return_value=True,
        ),
        patch.object(FederationService, "send_event", new_callable=AsyncMock) as send,
    ):
        await svc._handle_space_sync_begin(
            _event(
                "SPACE_SYNC_BEGIN",
                {
                    "sync_id": "q1",
                    "space_id": "sp",
                    "sync_mode": "incremental",
                    "prefer_direct": True,
                    **payload,
                },
                space_id="sp",
            ),
        )
        await asyncio.sleep(0)
    return send


async def test_a_quiet_session_goes_over_the_relay_without_webrtc(svc):
    """#2(d): a periodic session with nothing to stream used to cost an
    OFFER, an ANSWER, a trickle of ICE candidates both ways, a DTLS
    handshake and DIRECT_READY — for one sentinel. A requester that says
    it takes a quiet stream over the relay (``quiet_relay``) gets just the
    sentinel as a ``SPACE_SYNC_CHUNK``: no OFFER, and the RTC handle is
    torn down."""
    record, rtc = _quiet_begin_svc(svc, quiet=True)
    send = await _quiet_begin(svc, {"quiet_relay": True})
    assert record.transport_mode == "https"
    assert record.rtc is None
    rtc.close.assert_called_once()
    rtc.create_offer.assert_not_awaited()
    svc._space_sync_service.stream_initial.assert_awaited_once_with(record)
    send.assert_not_awaited()


async def test_a_session_with_something_to_stream_keeps_webrtc(svc):
    record, rtc = _quiet_begin_svc(svc, quiet=False)
    send = await _quiet_begin(svc, {"quiet_relay": True})
    assert record.transport_mode == "rtc"
    rtc.create_offer.assert_awaited_once()
    assert send.await_args.kwargs["event_type"] is FederationEventType.SPACE_SYNC_OFFER


async def test_an_older_requester_keeps_webrtc_even_when_quiet(svc):
    """Without ``quiet_relay`` the requester holds no session for a chunk
    that arrives before an OFFER, so it would drop the sentinel."""
    record, rtc = _quiet_begin_svc(svc, quiet=True)
    await _quiet_begin(svc, {})
    rtc.create_offer.assert_awaited_once()
    svc._space_sync_service.is_quiet.assert_not_awaited()
    assert record.transport_mode == "rtc"


async def test_handle_space_sync_begin_confirmed_no_prefer_direct_uses_https(svc):
    """A CONFIRMED direct peer with ``prefer_direct=False`` still uses
    HTTPS mode (unchanged behaviour — the requester asked for relay)."""
    record = SimpleNamespace(
        sync_id="c2",
        rtc=None,
        transport_mode="rtc",
    )
    svc._sync_manager = MagicMock()
    svc._sync_manager.begin_session = AsyncMock(
        return_value=SimpleNamespace(
            accepted=True,
            next_event=None,
            next_payload=None,
        ),
    )
    svc._sync_manager.get_session = MagicMock(return_value=record)
    svc._space_sync_service = MagicMock()
    svc._space_sync_service.stream_initial = AsyncMock()
    with (
        patch.object(
            FederationService,
            "is_confirmed_peer",
            new_callable=AsyncMock,
            return_value=True,
        ),
        patch.object(
            FederationService,
            "send_event",
            new_callable=AsyncMock,
        ) as send_mock,
    ):
        await svc._handle_space_sync_begin(
            _event(
                "SPACE_SYNC_BEGIN",
                {"sync_id": "c2", "space_id": "sp", "sync_mode": "initial"},
                space_id="sp",
            ),
        )
        await asyncio.sleep(0)
    assert record.transport_mode == "https"
    svc._space_sync_service.stream_initial.assert_awaited_once_with(record)
    send_mock.assert_not_awaited()


# ─── _handle_space_sync_offer ──────────────────────────────────────


async def test_handle_space_sync_offer_no_manager(svc):
    await svc._handle_space_sync_offer(
        _event("SPACE_SYNC_OFFER", {"sync_id": "s", "sdp_offer": "x"}),
    )


def _solicited(svc, *, provider="peer-1", space_id="sp"):
    """Mark ``sync_id`` "s1"/"s" as one WE asked for.

    An OFFER is only ever an answer to our own ``SPACE_SYNC_BEGIN``, so
    the requester now looks the sync_id up before it mints a session.
    """
    svc._sync_manager.pending_sync_request = MagicMock(
        return_value=SimpleNamespace(
            sync_id="s1",
            space_id=space_id,
            provider_instance_id=provider,
            sync_mode="incremental",
            have_seq=41,
            roster_digest=None,
            page_ref=None,
            buckets=None,
            fetch_have=None,
        ),
    )


async def test_handle_space_sync_offer_missing_fields(svc):
    svc._sync_manager = MagicMock()
    _solicited(svc)
    svc._sync_manager.apply_offer = AsyncMock()
    await svc._handle_space_sync_offer(_event("SPACE_SYNC_OFFER", {}))
    svc._sync_manager.apply_offer.assert_not_awaited()


async def test_handle_space_sync_offer_apply_offer_called(svc):
    """apply_offer is awaited with the received SDP."""
    svc._sync_manager = MagicMock()
    _solicited(svc)
    svc._sync_manager.apply_offer = AsyncMock(return_value="sdp-answer")
    try:
        await svc._handle_space_sync_offer(
            _event(
                "SPACE_SYNC_OFFER",
                {"sync_id": "s1", "sdp_offer": "sdp-x", "ice_servers": []},
                space_id="sp",
            )
        )
    except AttributeError:
        # send_event isn't reachable on the bare __new__ instance; we
        # only cover the apply_offer branch here.
        pass
    svc._sync_manager.apply_offer.assert_awaited_once()
    # The session carries what our BEGIN asked for, so a relay retry after
    # an ICE timeout asks for the same (incremental) stream.
    kwargs = svc._sync_manager.apply_offer.await_args.kwargs
    assert (kwargs["sync_mode"], kwargs["have_seq"]) == ("incremental", 41)


# ─── Part A: requester-side direct-ready / direct-failed watcher ──


async def test_offer_handler_spawns_ready_watcher(svc):
    """After ``apply_offer`` builds the answer and we ship it back,
    the requester MUST start a watcher that emits DIRECT_READY when
    the DataChannel opens. Before this fix nothing did, so the
    provider sat waiting forever and the sync silently failed."""
    rtc_session = SimpleNamespace(
        wait_ready=AsyncMock(return_value=True),
        recv_chunk=AsyncMock(side_effect=ConnectionError("eof")),
    )
    record = SimpleNamespace(
        sync_id="s",
        space_id="sp",
        rtc=rtc_session,
        rtc_watcher=None,
    )
    svc._sync_manager = MagicMock()
    _solicited(svc)
    svc._sync_manager.apply_offer = AsyncMock(return_value="sdp-ans")
    svc._sync_manager.get_session = MagicMock(return_value=record)
    svc._space_sync_receiver = SimpleNamespace(on_chunk=AsyncMock())
    with patch.object(
        FederationService,
        "send_event",
        new_callable=AsyncMock,
    ) as send_mock:
        await svc._handle_space_sync_offer(
            _event(
                "SPACE_SYNC_OFFER",
                {"sync_id": "s", "sdp_offer": "x"},
                space_id="sp",
            ),
        )
        # Drive the watcher one tick so the wait_ready + emit run.
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        # The answer ships immediately; the ready event fires after
        # the watcher resolves.
        sent_events = [c.kwargs["event_type"].value for c in send_mock.await_args_list]
    assert "space_sync_answer" in sent_events
    assert "space_sync_direct_ready" in sent_events


async def test_offer_handler_emits_direct_failed_on_ice_timeout(svc):
    """When ``wait_ready`` returns ``False`` (the 15 s ICE timeout
    expired), the watcher MUST send DIRECT_FAILED back to the
    provider so the existing relay-fallback hook re-issues the BEGIN
    with ``prefer_direct=False``. Before this, the requester just
    sat there with the session half-open."""
    rtc_session = SimpleNamespace(
        wait_ready=AsyncMock(return_value=False),
        recv_chunk=AsyncMock(side_effect=ConnectionError("not_open")),
    )
    record = SimpleNamespace(
        sync_id="s",
        space_id="sp",
        rtc=rtc_session,
        rtc_watcher=None,
    )
    svc._sync_manager = MagicMock()
    _solicited(svc)
    svc._sync_manager.apply_offer = AsyncMock(return_value="sdp-ans")
    svc._sync_manager.get_session = MagicMock(return_value=record)
    svc._space_sync_receiver = SimpleNamespace(on_chunk=AsyncMock())
    with patch.object(
        FederationService,
        "send_event",
        new_callable=AsyncMock,
    ) as send_mock:
        await svc._handle_space_sync_offer(
            _event(
                "SPACE_SYNC_OFFER",
                {"sync_id": "s", "sdp_offer": "x"},
                space_id="sp",
            ),
        )
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        sent_events = [c.kwargs["event_type"].value for c in send_mock.await_args_list]
    assert "space_sync_direct_failed" in sent_events
    failed_call = next(
        c
        for c in send_mock.await_args_list
        if c.kwargs["event_type"].value == "space_sync_direct_failed"
    )
    assert failed_call.kwargs["payload"]["reason"] == "ice_timeout"


async def test_offer_handler_ice_timeout_emits_relay_begin_when_peer_supports(svc):
    """Requester-side ICE timeout sends DIRECT_FAILED (for the
    provider's cleanup) AND locally re-issues the BEGIN with
    ``prefer_direct=False``. Gated on the provider supporting v_13+
    so older peers don't get a BEGIN they can't honour."""
    rtc_session = SimpleNamespace(
        wait_ready=AsyncMock(return_value=False),
        recv_chunk=AsyncMock(side_effect=ConnectionError("not_open")),
    )
    record = SimpleNamespace(
        sync_id="s",
        space_id="sp",
        rtc=rtc_session,
        rtc_watcher=None,
    )
    svc._sync_manager = MagicMock()
    _solicited(svc)
    svc._sync_manager.apply_offer = AsyncMock(return_value="sdp-ans")
    svc._sync_manager.get_session = MagicMock(return_value=record)
    svc._sync_manager.trigger_relay_sync = AsyncMock(
        return_value=SimpleNamespace(
            next_event=MagicMock(value="space_sync_begin"),
            next_payload={
                "sync_id": "s-new",
                "space_id": "sp",
                "prefer_direct": False,
            },
        ),
    )
    svc._space_sync_receiver = SimpleNamespace(on_chunk=AsyncMock())
    with (
        patch.object(
            FederationService,
            "send_event",
            new_callable=AsyncMock,
        ) as send_mock,
        patch.object(
            FederationService,
            "peer_supports",
            new_callable=AsyncMock,
            return_value=True,
        ),
    ):
        await svc._handle_space_sync_offer(
            _event(
                "SPACE_SYNC_OFFER",
                {"sync_id": "s", "sdp_offer": "x"},
                space_id="sp",
            ),
        )
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        sent = [c.kwargs["event_type"] for c in send_mock.await_args_list]
    # Order: ANSWER (immediate) → DIRECT_FAILED + relay BEGIN (from watcher).
    sent_values = [getattr(e, "value", e) for e in sent]
    assert "space_sync_direct_failed" in sent_values
    assert "space_sync_begin" in sent_values
    svc._sync_manager.trigger_relay_sync.assert_awaited_once_with("s")


async def test_offer_handler_ice_timeout_skips_relay_for_old_peer(svc):
    """When the provider doesn't advertise v_13, the requester only
    emits DIRECT_FAILED (so the provider cleans up) and closes its
    own session — without sending a BEGIN the older provider would
    accept and silently ignore."""
    rtc_session = SimpleNamespace(
        wait_ready=AsyncMock(return_value=False),
        recv_chunk=AsyncMock(side_effect=ConnectionError("not_open")),
    )
    record = SimpleNamespace(
        sync_id="s",
        space_id="sp",
        rtc=rtc_session,
        rtc_watcher=None,
    )
    svc._sync_manager = MagicMock()
    _solicited(svc)
    svc._sync_manager.apply_offer = AsyncMock(return_value="sdp-ans")
    svc._sync_manager.get_session = MagicMock(return_value=record)
    svc._sync_manager.trigger_relay_sync = AsyncMock()
    svc._sync_manager.close_session = MagicMock()
    svc._space_sync_receiver = SimpleNamespace(on_chunk=AsyncMock())
    with (
        patch.object(
            FederationService,
            "send_event",
            new_callable=AsyncMock,
        ) as send_mock,
        patch.object(
            FederationService,
            "peer_supports",
            new_callable=AsyncMock,
            return_value=False,
        ),
    ):
        await svc._handle_space_sync_offer(
            _event(
                "SPACE_SYNC_OFFER",
                {"sync_id": "s", "sdp_offer": "x"},
                space_id="sp",
            ),
        )
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        sent_values = [c.kwargs["event_type"].value for c in send_mock.await_args_list]
    assert "space_sync_direct_failed" in sent_values
    assert "space_sync_begin" not in sent_values
    svc._sync_manager.trigger_relay_sync.assert_not_awaited()
    svc._sync_manager.close_session.assert_called_once_with("s")


# ─── Mesh-only requester: the sync helpers must not plain-send toward an
# unpaired provider (no ``remote_instances`` row → ``send_event`` logs
# "unknown instance" and drops the event with no outbox). ─────────────

LOGGER = "socialhome.federation.federation_service"


def _rtc_record(*, ready: bool):
    rtc_session = SimpleNamespace(
        wait_ready=AsyncMock(return_value=ready),
        recv_chunk=AsyncMock(side_effect=ConnectionError("eof")),
    )
    return SimpleNamespace(
        sync_id="s",
        space_id="sp",
        rtc=rtc_session,
        rtc_watcher=None,
        provider_instance_id="mesh-provider",
        requester_instance_id="self-iid",
    )


async def test_offer_from_unpaired_provider_is_skipped_with_debug_log(svc, caplog):
    """(b) — an OFFER from a provider we hold no pairing row for cannot be
    answered: ANSWER/ICE ride direct ``send_event`` and the host never
    offers a mesh requester anyway. Skip the whole dance at debug — no
    RTC session, no ANSWER, and no ``unknown instance`` warning."""
    _unpair(svc)
    svc._sync_manager = MagicMock()
    _solicited(svc, provider="mesh-provider")
    svc._sync_manager.apply_offer = AsyncMock(return_value="sdp-ans")
    caplog.set_level(logging.DEBUG, logger=LOGGER)
    with patch.object(
        FederationService,
        "send_event",
        new_callable=AsyncMock,
    ) as send_mock:
        await svc._handle_space_sync_offer(
            _event(
                "SPACE_SYNC_OFFER",
                {"sync_id": "s", "sdp_offer": "x"},
                from_instance="mesh-provider",
                space_id="sp",
            ),
        )
    svc._sync_manager.apply_offer.assert_not_awaited()
    send_mock.assert_not_awaited()
    assert _unknown_instance_warnings(caplog) == []
    debug = [r for r in caplog.records if r.levelno == logging.DEBUG]
    assert any("mesh" in r.getMessage() for r in debug)


async def test_offer_from_confirmed_provider_answers_via_plain_send_event(svc):
    """Paired peer: the ANSWER goes out over plain ``send_event`` with the
    same payload as before — the (b) guard is invisible to it."""
    svc._sync_manager = MagicMock()
    _solicited(svc, provider="paired-provider")
    svc._sync_manager.apply_offer = AsyncMock(return_value="sdp-ans")
    svc._sync_manager.get_session = MagicMock(return_value=None)
    with patch.object(
        FederationService,
        "send_event",
        new_callable=AsyncMock,
    ) as send_mock:
        await svc._handle_space_sync_offer(
            _event(
                "SPACE_SYNC_OFFER",
                {"sync_id": "s", "sdp_offer": "x"},
                from_instance="paired-provider",
                space_id="sp",
            ),
        )
    send_mock.assert_awaited_once_with(
        to_instance_id="paired-provider",
        event_type=FederationEventType.SPACE_SYNC_ANSWER,
        payload={"sync_id": "s", "sdp_answer": "sdp-ans"},
        space_id="sp",
    )


async def test_watcher_direct_ready_skipped_for_mesh_provider(svc, caplog):
    """(b) — DIRECT_READY only means something on the direct path (an open
    DataChannel); toward a mesh-only provider it is not sent at all."""
    _unpair(svc)
    send_routed = _attach_mesh(svc, target="mesh-provider")
    record = _rtc_record(ready=True)
    svc._space_sync_receiver = SimpleNamespace(on_chunk=AsyncMock())
    caplog.set_level(logging.DEBUG, logger=LOGGER)
    with patch.object(
        FederationService,
        "send_event",
        new_callable=AsyncMock,
    ) as send_mock:
        await svc._watch_requester_rtc(record, "mesh-provider")
    send_mock.assert_not_awaited()
    send_routed.assert_not_awaited()
    assert _unknown_instance_warnings(caplog) == []
    assert any(
        r.levelno == logging.DEBUG and "DIRECT_READY" in r.getMessage()
        for r in caplog.records
    )


async def test_watcher_ice_timeout_routes_failed_and_begin_via_mesh(svc, caplog):
    """(a) — regression for the live four-household run: a mesh-only
    requester whose ICE watcher timed out used to plain-``send_event``
    DIRECT_FAILED and the relay BEGIN toward a provider it has no row
    for, logging ``send_event: unknown instance`` and losing both. Both
    legs now ride SPACE_ROUTED via ``send_with_mesh_fallback``."""
    _unpair(svc)
    send_routed = _attach_mesh(svc, target="mesh-provider")
    record = _rtc_record(ready=False)
    svc._sync_manager = MagicMock()
    svc._sync_manager.trigger_relay_sync = AsyncMock(
        return_value=SimpleNamespace(
            next_event=FederationEventType.SPACE_SYNC_BEGIN,
            next_payload={
                "sync_id": "s-new",
                "space_id": "sp",
                "prefer_direct": False,
            },
        ),
    )
    caplog.set_level(logging.DEBUG, logger=LOGGER)
    with patch.object(
        FederationService,
        "peer_supports",
        new_callable=AsyncMock,
        return_value=True,
    ):
        # Real ``send_event`` on purpose — with no row it is exactly the
        # code path that logged the warning before the fix.
        await svc._watch_requester_rtc(record, "mesh-provider")
    assert _unknown_instance_warnings(caplog) == []
    inner = [
        (c.kwargs["inner_event_type"], c.kwargs["inner_payload"])
        for c in send_routed.await_args_list
    ]
    assert inner == [
        (
            FederationEventType.SPACE_SYNC_DIRECT_FAILED,
            {"sync_id": "s", "reason": "ice_timeout"},
        ),
        (
            FederationEventType.SPACE_SYNC_BEGIN,
            {"sync_id": "s-new", "space_id": "sp", "prefer_direct": False},
        ),
    ]


async def test_watcher_ice_timeout_confirmed_provider_uses_plain_send_event(svc):
    """Paired peer: DIRECT_FAILED + relay BEGIN still go out over plain
    ``send_event`` (the short-circuit) — the mesh is never touched."""
    send_routed = _attach_mesh(svc, target="paired-provider")
    record = _rtc_record(ready=False)
    svc._sync_manager = MagicMock()
    svc._sync_manager.trigger_relay_sync = AsyncMock(
        return_value=SimpleNamespace(
            next_event=FederationEventType.SPACE_SYNC_BEGIN,
            next_payload={
                "sync_id": "s-new",
                "space_id": "sp",
                "prefer_direct": False,
            },
        ),
    )
    with (
        patch.object(
            FederationService,
            "send_event",
            new_callable=AsyncMock,
        ) as send_mock,
        patch.object(
            FederationService,
            "peer_supports",
            new_callable=AsyncMock,
            return_value=True,
        ),
    ):
        await svc._watch_requester_rtc(record, "paired-provider")
    send_routed.assert_not_awaited()
    svc._route_service.discover_route.assert_not_awaited()
    assert [c.kwargs for c in send_mock.await_args_list] == [
        {
            "to_instance_id": "paired-provider",
            "event_type": FederationEventType.SPACE_SYNC_DIRECT_FAILED,
            "payload": {"sync_id": "s", "reason": "ice_timeout"},
            "space_id": "sp",
        },
        {
            "to_instance_id": "paired-provider",
            "event_type": FederationEventType.SPACE_SYNC_BEGIN,
            "payload": {"sync_id": "s-new", "space_id": "sp", "prefer_direct": False},
            "space_id": "sp",
        },
    ]


async def test_maybe_trigger_relay_retry_routes_begin_via_mesh(svc, caplog):
    """(a) — the re-BEGIN toward a mesh-only provider rides SPACE_ROUTED;
    no ``unknown instance`` warning."""
    _unpair(svc)
    send_routed = _attach_mesh(svc, target="mesh-provider")
    svc._sync_manager = MagicMock()
    svc._sync_manager.trigger_relay_sync = AsyncMock(
        return_value=SimpleNamespace(
            next_event=FederationEventType.SPACE_SYNC_BEGIN,
            next_payload={"sync_id": "s2", "space_id": "sp", "prefer_direct": False},
        ),
    )
    caplog.set_level(logging.DEBUG, logger=LOGGER)
    with patch.object(
        FederationService,
        "peer_supports",
        new_callable=AsyncMock,
        return_value=True,
    ):
        await svc._maybe_trigger_relay_retry("s", "mesh-provider")
    assert _unknown_instance_warnings(caplog) == []
    send_routed.assert_awaited_once()
    kwargs = send_routed.await_args.kwargs
    assert kwargs["inner_event_type"] is FederationEventType.SPACE_SYNC_BEGIN
    assert kwargs["inner_payload"] == {
        "sync_id": "s2",
        "space_id": "sp",
        "prefer_direct": False,
    }


async def test_handle_direct_failed_requester_routes_begin_via_mesh(svc, caplog):
    """(a) — a mesh-only requester told DIRECT_FAILED by its provider
    re-issues the relay BEGIN over SPACE_ROUTED, not a doomed plain send."""
    _unpair(svc)
    send_routed = _attach_mesh(svc, target="mesh-provider")
    session = SimpleNamespace(
        sync_id="s1",
        requester_instance_id="self-iid",
        provider_instance_id="mesh-provider",
    )
    svc._sync_manager = MagicMock()
    svc._sync_manager.get_session = MagicMock(return_value=session)
    svc._sync_manager.trigger_relay_sync = AsyncMock(
        return_value=SimpleNamespace(
            next_event=FederationEventType.SPACE_SYNC_BEGIN,
            next_payload={"sync_id": "s1b", "space_id": "sp", "prefer_direct": False},
        ),
    )
    caplog.set_level(logging.DEBUG, logger=LOGGER)
    await svc._handle_space_sync_direct_failed(
        _event(
            "SPACE_SYNC_DIRECT_FAILED",
            {"sync_id": "s1"},
            from_instance="mesh-provider",
            space_id="sp",
        ),
    )
    assert _unknown_instance_warnings(caplog) == []
    send_routed.assert_awaited_once()
    kwargs = send_routed.await_args.kwargs
    assert kwargs["inner_event_type"] is FederationEventType.SPACE_SYNC_BEGIN
    assert kwargs["inner_payload"]["sync_id"] == "s1b"


async def test_handle_direct_failed_requester_confirmed_uses_plain_send_event(svc):
    """Paired peer: same BEGIN, same payload, over plain ``send_event``."""
    send_routed = _attach_mesh(svc, target="paired-provider")
    session = SimpleNamespace(
        sync_id="s1",
        requester_instance_id="self-iid",
        provider_instance_id="paired-provider",
    )
    svc._sync_manager = MagicMock()
    svc._sync_manager.get_session = MagicMock(return_value=session)
    svc._sync_manager.trigger_relay_sync = AsyncMock(
        return_value=SimpleNamespace(
            next_event=FederationEventType.SPACE_SYNC_BEGIN,
            next_payload={"sync_id": "s1b", "space_id": "sp", "prefer_direct": False},
        ),
    )
    with patch.object(
        FederationService,
        "send_event",
        new_callable=AsyncMock,
    ) as send_mock:
        await svc._handle_space_sync_direct_failed(
            _event(
                "SPACE_SYNC_DIRECT_FAILED",
                {"sync_id": "s1"},
                from_instance="paired-provider",
                space_id="sp",
            ),
        )
    send_routed.assert_not_awaited()
    send_mock.assert_awaited_once_with(
        to_instance_id="paired-provider",
        event_type=FederationEventType.SPACE_SYNC_BEGIN,
        payload={"sync_id": "s1b", "space_id": "sp", "prefer_direct": False},
        space_id="sp",
    )


# ─── Part C: SPACE_SYNC_CHUNK inbound (HTTPS fallback) ─────────────


async def test_handle_space_sync_chunk_forwards_to_receiver(svc):
    """The HTTPS fallback ships chunks as signed ``SPACE_SYNC_CHUNK``
    federation events. The handler must forward the inner chunk
    body to the receiver, which runs the same signature +
    decryption pipeline RTC frames go through."""
    svc._sync_manager = MagicMock()
    svc._sync_manager.get_session = MagicMock(
        return_value=SimpleNamespace(provider_instance_id="peer-id", space_id="sp"),
    )
    svc._space_sync_receiver = SimpleNamespace(on_chunk=AsyncMock())
    await svc._handle_space_sync_chunk(
        _event(
            "SPACE_SYNC_CHUNK",
            {"sync_id": "s", "chunk": "raw-bytes"},
            from_instance="peer-id",
        ),
    )
    svc._space_sync_receiver.on_chunk.assert_awaited_once_with(
        "raw-bytes",
        from_instance="peer-id",
        expected_space_id="sp",
    )
    # Each chunk is progress: a long stream is not reaped mid-way.
    svc._sync_manager.touch_session.assert_called_once_with("s")


async def test_handle_space_sync_chunk_rejects_wrong_provider(svc):
    """The provider_instance_id on the session must match the
    envelope's from_instance — otherwise a paired peer could inject
    chunks into someone else's sync session."""
    svc._sync_manager = MagicMock()
    svc._sync_manager.get_session = MagicMock(
        return_value=SimpleNamespace(provider_instance_id="legit-peer", space_id="sp"),
    )
    svc._space_sync_receiver = SimpleNamespace(on_chunk=AsyncMock())
    await svc._handle_space_sync_chunk(
        _event(
            "SPACE_SYNC_CHUNK",
            {"sync_id": "s", "chunk": "raw"},
            from_instance="attacker",
        ),
    )
    svc._space_sync_receiver.on_chunk.assert_not_awaited()
    svc._sync_manager.touch_session.assert_not_called()


# ─── _handle_space_sync_answer ─────────────────────────────────────


async def test_handle_space_sync_answer_no_manager(svc):
    await svc._handle_space_sync_answer(
        _event("SPACE_SYNC_ANSWER", {"sync_id": "s", "sdp_answer": "x"}),
    )


async def test_handle_space_sync_answer_missing(svc):
    svc._sync_manager = MagicMock()
    svc._sync_manager.apply_answer = AsyncMock()
    await svc._handle_space_sync_answer(_event("SPACE_SYNC_ANSWER", {}))
    svc._sync_manager.apply_answer.assert_not_awaited()


async def test_handle_space_sync_answer_happy(svc):
    svc._sync_manager = MagicMock()
    svc._sync_manager.apply_answer = AsyncMock()
    await svc._handle_space_sync_answer(
        _event(
            "SPACE_SYNC_ANSWER",
            {"sync_id": "s1", "sdp_answer": "a"},
        )
    )
    svc._sync_manager.apply_answer.assert_awaited_once()


async def test_a_sync_closed_during_the_answer_is_a_debug_line(svc, caplog):
    """The session closed while the provider applied the answer (the
    requester gave up, the reaper ran): ``ConnectionError``, which must not
    reach the dispatch registry's ``log.error`` with a traceback."""
    svc._sync_manager = MagicMock()
    svc._sync_manager.apply_answer = AsyncMock(
        side_effect=ConnectionError("sync session closed")
    )
    caplog.set_level("DEBUG", logger="socialhome.federation.federation_service")
    await svc._handle_space_sync_answer(
        _event("SPACE_SYNC_ANSWER", {"sync_id": "s1", "sdp_answer": "a"})
    )
    (rec,) = [r for r in caplog.records if "closed during handshake" in r.message]
    assert rec.levelname == "DEBUG"


async def test_a_sync_closed_during_the_offer_sends_no_answer(svc, caplog):
    svc._sync_manager = MagicMock()
    _solicited(svc)
    svc._sync_manager.apply_offer = AsyncMock(
        side_effect=ConnectionError("sync session closed")
    )
    caplog.set_level("DEBUG", logger="socialhome.federation.federation_service")
    with patch.object(FederationService, "send_event", new_callable=AsyncMock) as send:
        await svc._handle_space_sync_offer(
            _event(
                "SPACE_SYNC_OFFER",
                {"sync_id": "s1", "sdp_offer": "sdp-x", "ice_servers": []},
                space_id="sp",
            )
        )
    send.assert_not_awaited()
    (rec,) = [r for r in caplog.records if "closed during handshake" in r.message]
    assert rec.levelname == "DEBUG"


# ─── _handle_space_sync_ice ────────────────────────────────────────


async def test_handle_space_sync_ice_no_manager(svc):
    await svc._handle_space_sync_ice(
        _event("SPACE_SYNC_ICE", {"sync_id": "s", "candidate": "c"}),
    )


async def test_handle_space_sync_ice_missing(svc):
    svc._sync_manager = MagicMock()
    svc._sync_manager.apply_ice = AsyncMock()
    await svc._handle_space_sync_ice(_event("SPACE_SYNC_ICE", {}))
    svc._sync_manager.apply_ice.assert_not_awaited()


async def test_handle_space_sync_ice_happy(svc):
    svc._sync_manager = MagicMock()
    svc._sync_manager.apply_ice = AsyncMock()
    await svc._handle_space_sync_ice(
        _event(
            "SPACE_SYNC_ICE",
            {"sync_id": "s1", "candidate": "candidate:1"},
        )
    )
    svc._sync_manager.apply_ice.assert_awaited_once()


# ─── _handle_space_sync_direct_ready ──────────────────────────────


async def test_handle_direct_ready_no_services(svc):
    await svc._handle_space_sync_direct_ready(
        _event("SPACE_SYNC_DIRECT_READY", {"sync_id": "s"}),
    )


async def test_handle_direct_ready_missing_sync_id(svc):
    svc._sync_manager = MagicMock()
    svc._space_sync_service = MagicMock()
    await svc._handle_space_sync_direct_ready(
        _event("SPACE_SYNC_DIRECT_READY", {}),
    )


async def test_handle_direct_ready_unknown_session(svc):
    svc._sync_manager = MagicMock()
    svc._sync_manager.get_session = MagicMock(return_value=None)
    svc._space_sync_service = MagicMock()
    await svc._handle_space_sync_direct_ready(
        _event("SPACE_SYNC_DIRECT_READY", {"sync_id": "s1"}),
    )


async def test_handle_direct_ready_wrong_origin_skipped(svc):
    svc._sync_manager = MagicMock()
    svc._sync_manager.get_session = MagicMock(
        return_value=SimpleNamespace(requester_instance_id="the-requester"),
    )
    svc._space_sync_service = MagicMock()
    svc._space_sync_service.stream_initial = AsyncMock()
    await svc._handle_space_sync_direct_ready(
        _event(
            "SPACE_SYNC_DIRECT_READY",
            {"sync_id": "s1"},
            from_instance="imposter",
        )
    )
    svc._space_sync_service.stream_initial.assert_not_awaited()


# ─── _handle_space_sync_direct_failed ────────────────────────────


async def test_handle_direct_failed_no_manager(svc):
    await svc._handle_space_sync_direct_failed(
        _event("SPACE_SYNC_DIRECT_FAILED", {}),
    )


async def test_handle_direct_failed_missing_sync_id(svc):
    svc._sync_manager = MagicMock()
    svc._sync_manager.trigger_relay_sync = AsyncMock()
    await svc._handle_space_sync_direct_failed(
        _event("SPACE_SYNC_DIRECT_FAILED", {}),
    )
    svc._sync_manager.trigger_relay_sync.assert_not_awaited()


async def test_handle_direct_failed_no_next_event(svc):
    """trigger_relay_sync returning no next_event short-circuits."""
    svc._sync_manager = MagicMock()
    svc._sync_manager.get_session = MagicMock(return_value=None)
    svc._sync_manager.trigger_relay_sync = AsyncMock(
        return_value=SimpleNamespace(next_event=None, next_payload=None),
    )
    await svc._handle_space_sync_direct_failed(
        _event("SPACE_SYNC_DIRECT_FAILED", {"sync_id": "s1"}),
    )
    svc._sync_manager.trigger_relay_sync.assert_awaited_once()


async def test_handle_direct_failed_as_provider_skips_retry(svc):
    """When local is the provider for the sync_id (the requester sent
    DIRECT_FAILED on their ICE timeout), the handler MUST close the
    session and stop — bouncing a fresh BEGIN at the requester from
    this side is the wrong direction."""
    session = SimpleNamespace(
        sync_id="s1",
        requester_instance_id="peer-1",  # the requester sent it
        provider_instance_id="self-iid",  # local IS the provider
    )
    svc._sync_manager = MagicMock()
    svc._sync_manager.get_session = MagicMock(return_value=session)
    svc._sync_manager.trigger_relay_sync = AsyncMock()
    svc._sync_manager.close_session = MagicMock()
    with patch.object(
        FederationService,
        "send_event",
        new_callable=AsyncMock,
    ) as send_mock:
        await svc._handle_space_sync_direct_failed(
            _event("SPACE_SYNC_DIRECT_FAILED", {"sync_id": "s1"}),
        )
    svc._sync_manager.close_session.assert_called_once_with("s1")
    svc._sync_manager.trigger_relay_sync.assert_not_awaited()
    send_mock.assert_not_awaited()


# ─── _handle_space_sync_request_more ──────────────────────────────


async def test_handle_request_more_no_manager(svc):
    await svc._handle_space_sync_request_more(
        _event("SPACE_SYNC_REQUEST_MORE", {}),
    )


async def test_handle_request_more_clamp_returns_none(svc):
    svc._sync_manager = MagicMock()
    svc._sync_manager.clamp_request_more = AsyncMock(return_value=None)
    await svc._handle_space_sync_request_more(
        _event("SPACE_SYNC_REQUEST_MORE", {"sync_id": "s"}),
    )


async def test_request_more_only_answers_the_household_that_asked(svc):
    """A sync session belongs to ONE requester. ``sync_id`` is the only
    thing addressing the session, so without this check any peer that
    learns (or guesses) one can ask us to re-stream a space's history —
    and the provider ships it to ``session.requester_instance_id``, not
    to the asker, so the theft is silent on both ends. The sibling
    ``SPACE_SYNC_CHUNK`` handler has always pinned its counterpart; this
    one did not.
    """
    session = SimpleNamespace(
        sync_id="s-1",
        space_id="sp-1",
        requester_instance_id="the-requester",
    )
    svc._sync_manager = MagicMock()
    svc._sync_manager.clamp_request_more = AsyncMock(
        return_value={"sync_id": "s-1", "resource": "posts"},
    )
    svc._sync_manager.get_session = MagicMock(return_value=session)
    svc._space_sync_service = MagicMock()
    svc._space_sync_service.stream_request_more = AsyncMock()

    await svc._handle_space_sync_request_more(
        _event(
            "SPACE_SYNC_REQUEST_MORE",
            {"sync_id": "s-1"},
            from_instance="somebody-else",
        ),
    )
    await asyncio.sleep(0)

    svc._space_sync_service.stream_request_more.assert_not_awaited()


async def test_request_more_from_the_real_requester_still_streams(svc):
    """The other side of the same branch — the pin must not break the
    ordinary "give me an older slice" round."""
    session = SimpleNamespace(
        sync_id="s-2",
        space_id="sp-1",
        requester_instance_id="peer-1",
    )
    svc._sync_manager = MagicMock()
    svc._sync_manager.clamp_request_more = AsyncMock(
        return_value={"sync_id": "s-2", "resource": "posts"},
    )
    svc._sync_manager.get_session = MagicMock(return_value=session)
    svc._space_sync_service = MagicMock()
    svc._space_sync_service.stream_request_more = AsyncMock()

    await svc._handle_space_sync_request_more(
        _event(
            "SPACE_SYNC_REQUEST_MORE",
            {"sync_id": "s-2"},
            from_instance="peer-1",
        ),
    )
    await asyncio.sleep(0)

    svc._space_sync_service.stream_request_more.assert_awaited_once()


# ─── _handle_instance_sync_status ────────────────────────────────


async def test_handle_instance_sync_status_no_manager(svc):
    await svc._handle_instance_sync_status(
        _event("INSTANCE_SYNC_STATUS", {}),
    )


async def test_handle_instance_sync_status_delegates(svc):
    svc._sync_manager = MagicMock()
    svc._sync_manager.validate_instance_sync_status = AsyncMock(
        return_value=["sp1", "sp2"],
    )
    await svc._handle_instance_sync_status(
        _event("INSTANCE_SYNC_STATUS", {"spaces": []}),
    )


# ─── _validate_inbound_media ─────────────────────────────────────


async def test_validate_inbound_media_none_is_noop(svc):
    ev = _event("SPACE_POST_CREATED", {})
    await svc._validate_inbound_media(ev)
    # Still no file_meta.
    assert ev.payload.get("file_meta") is None


async def test_validate_inbound_media_valid_keeps_meta(svc):
    meta = {
        "kind": "image",
        "mime_type": "image/webp",
        "size_bytes": 100,
        "orig_filename": "x.webp",
    }
    ev = _event("SPACE_POST_CREATED", {"file_meta": meta})
    await svc._validate_inbound_media(ev)
    # Valid metadata is preserved (or may be normalised).
    assert "file_meta" in ev.payload


async def test_validate_inbound_media_invalid_is_stripped(svc):
    ev = _event(
        "SPACE_POST_CREATED",
        {"file_meta": {"bogus": True}},  # missing required fields
    )
    await svc._validate_inbound_media(ev)
    # Stripped.
    assert "file_meta" not in ev.payload


# ── #648: the host re-probes before streaming to a mesh requester ─────


async def test_mesh_begin_invalidates_cached_route_before_streaming(svc):
    """A mesh BEGIN drops the host's cached route to the requester first.

    Every chunk of the stream is sealed under the ``target_eph_pk`` the
    host's route cache holds, but the private half only ever lived in the
    requester's RAM. If the requester restarted, that pub is dead and the
    host would seal the whole stream under it — chunks silently dropped on
    arrival, metadata lost for good (the media path self-heals via its
    durable outbox; the one-shot metadata stream does not).

    A BEGIN is proof the requester is alive *now*, so the cached route is
    dropped and the first chunk re-probes for a full-TTL key minted by the
    requester's current process.
    """
    record = SimpleNamespace(sync_id="m2", rtc=None, transport_mode="rtc")
    svc._sync_manager = MagicMock()
    svc._sync_manager.begin_session = AsyncMock(
        return_value=SimpleNamespace(
            accepted=True,
            next_event=None,
            next_payload=None,
        ),
    )
    svc._sync_manager.get_session = MagicMock(return_value=record)
    svc._space_sync_service = MagicMock()
    svc._space_sync_service.stream_initial = AsyncMock()
    svc._route_service = MagicMock()
    svc._route_service.invalidate_if_older_than = AsyncMock(return_value=True)

    with patch.object(
        FederationService,
        "is_confirmed_peer",
        new_callable=AsyncMock,
        return_value=False,
    ):
        await svc._handle_space_sync_begin(
            _event(
                "SPACE_SYNC_BEGIN",
                {"sync_id": "m2", "space_id": "sp", "prefer_direct": False},
                space_id="sp",
            ),
        )
        await asyncio.sleep(0)

    svc._route_service.invalidate_if_older_than.assert_awaited_once()
    assert svc._route_service.invalidate_if_older_than.await_args.args[0] == "peer-1"
    svc._space_sync_service.stream_initial.assert_awaited_once_with(record)


async def test_confirmed_peer_begin_leaves_route_cache_alone(svc):
    """A CONFIRMED requester's BEGIN must not force a re-probe.

    Its chunks go out over the direct path, which never touches a target
    ephemeral, so invalidating would spend a pointless BFS per BEGIN.
    """
    record = SimpleNamespace(sync_id="m3", rtc=None, transport_mode="rtc")
    svc._sync_manager = MagicMock()
    svc._sync_manager.begin_session = AsyncMock(
        return_value=SimpleNamespace(
            accepted=True,
            next_event=None,
            next_payload=None,
        ),
    )
    svc._sync_manager.get_session = MagicMock(return_value=record)
    svc._space_sync_service = MagicMock()
    svc._space_sync_service.stream_initial = AsyncMock()
    svc._route_service = MagicMock()
    svc._route_service.invalidate_if_older_than = AsyncMock(return_value=True)

    with patch.object(
        FederationService,
        "is_confirmed_peer",
        new_callable=AsyncMock,
        return_value=True,
    ):
        await svc._handle_space_sync_begin(
            _event(
                "SPACE_SYNC_BEGIN",
                # prefer_direct=False → still the HTTPS branch, but the
                # requester is a confirmed peer.
                {"sync_id": "m3", "space_id": "sp", "prefer_direct": False},
                space_id="sp",
            ),
        )
        await asyncio.sleep(0)

    svc._route_service.invalidate_if_older_than.assert_not_awaited()
    svc._space_sync_service.stream_initial.assert_awaited_once_with(record)


async def test_mesh_begin_survives_unwired_route_service(svc):
    """No mesh attached → the stream still starts, no AttributeError."""
    record = SimpleNamespace(sync_id="m4", rtc=None, transport_mode="rtc")
    svc._sync_manager = MagicMock()
    svc._sync_manager.begin_session = AsyncMock(
        return_value=SimpleNamespace(
            accepted=True,
            next_event=None,
            next_payload=None,
        ),
    )
    svc._sync_manager.get_session = MagicMock(return_value=record)
    svc._space_sync_service = MagicMock()
    svc._space_sync_service.stream_initial = AsyncMock()
    svc._route_service = None

    with patch.object(
        FederationService,
        "is_confirmed_peer",
        new_callable=AsyncMock,
        return_value=False,
    ):
        await svc._handle_space_sync_begin(
            _event(
                "SPACE_SYNC_BEGIN",
                {"sync_id": "m4", "space_id": "sp", "prefer_direct": False},
                space_id="sp",
            ),
        )
        await asyncio.sleep(0)

    svc._space_sync_service.stream_initial.assert_awaited_once_with(record)


# ─── F3: an unsolicited sync offer is not a session ────────────────


async def test_handle_space_sync_offer_refuses_an_unsolicited_sync_id(svc):
    """``apply_offer`` MINTS a requester session for any ``sync_id`` it is
    handed, with an empty ``provider_instance_id`` — and the chunk
    handler's provider pin used to skip on that empty string. So an
    unsolicited OFFER bought a peer a session whose chunks were persisted
    with no provider and no space pinned at all."""
    svc._sync_manager = MagicMock()
    svc._sync_manager.pending_sync_request = MagicMock(return_value=None)
    svc._sync_manager.apply_offer = AsyncMock()
    with patch.object(FederationService, "send_event", new_callable=AsyncMock):
        await svc._handle_space_sync_offer(
            _event(
                "SPACE_SYNC_OFFER",
                {"sync_id": "never-asked", "sdp_offer": "x"},
                space_id="sp",
            ),
        )
    svc._sync_manager.apply_offer.assert_not_awaited()


@pytest.mark.parametrize(
    ("recent", "level"),
    [(False, logging.WARNING), (True, logging.INFO)],
)
async def test_unsolicited_offer_shortly_after_a_restart_logs_info(
    svc, caplog, recent, level
):
    """An OFFER for an unknown sync_id is refused either way. Long after we
    started it is suspicious (WARNING); shortly after, it is most likely a
    provider answering a BEGIN we sent before a restart — it queued the
    OFFER while we were down and its outbox redelivers it, re-stamped — and
    the pending request died with that process (INFO: seen on every
    restarted household in the federation demo)."""
    svc._sync_manager = MagicMock()
    svc._sync_manager.pending_sync_request = MagicMock(return_value=None)
    svc._sync_manager.restarted_recently = MagicMock(return_value=recent)
    svc._sync_manager.apply_offer = AsyncMock()
    caplog.set_level(logging.DEBUG, logger=LOGGER)
    with patch.object(FederationService, "send_event", new_callable=AsyncMock):
        await svc._handle_space_sync_offer(
            _event(
                "SPACE_SYNC_OFFER",
                {"sync_id": "old-one", "sdp_offer": "x"},
                space_id="sp",
            ),
        )
    svc._sync_manager.apply_offer.assert_not_awaited()
    [record] = [r for r in caplog.records if "old-one" in r.getMessage()]
    assert record.levelno == level


@pytest.mark.parametrize("recent", [False, True])
async def test_unsolicited_offer_releases_the_providers_session(svc, recent):
    """An OFFER we will not answer still holds a session on its provider —
    one of the 3 it allows our household — until its 30-min reaper: a
    BEGIN we queued before a restart and the outbox redelivered after it
    got three such answers in the federation demo, and our next BEGIN (a
    rejoin) was refused ``too_many_sessions`` for minutes. Tell the
    provider at once, as the ICE watcher does, and never from the outbox
    (the session lives only in the provider's memory)."""
    svc._sync_manager = MagicMock()
    svc._sync_manager.pending_sync_request = MagicMock(return_value=None)
    svc._sync_manager.restarted_recently = MagicMock(return_value=recent)
    svc._sync_manager.has_session = MagicMock(return_value=False)
    svc._sync_manager.apply_offer = AsyncMock()
    with patch.object(FederationService, "send_event", new_callable=AsyncMock) as send:
        await svc._handle_space_sync_offer(
            _event(
                "SPACE_SYNC_OFFER",
                {"sync_id": "old-one", "sdp_offer": "x"},
                space_id="sp",
            ),
        )
    svc._sync_manager.apply_offer.assert_not_awaited()
    send.assert_awaited_once_with(
        to_instance_id="peer-1",
        event_type=FederationEventType.SPACE_SYNC_DIRECT_FAILED,
        payload={"sync_id": "old-one", "reason": "not_requested"},
        space_id="sp",
        queue=False,
    )


async def test_unsolicited_offer_from_an_unpaired_household_is_not_answered(svc):
    """An OFFER only ever comes from a paired provider; one from a household
    we hold no CONFIRMED row for gets nothing back."""
    _unpair(svc)
    svc._sync_manager = MagicMock()
    svc._sync_manager.pending_sync_request = MagicMock(return_value=None)
    svc._sync_manager.restarted_recently = MagicMock(return_value=False)
    with patch.object(FederationService, "send_event", new_callable=AsyncMock) as send:
        await svc._handle_space_sync_offer(
            _event(
                "SPACE_SYNC_OFFER",
                {"sync_id": "old-one", "sdp_offer": "x"},
                space_id="sp",
            ),
        )
    send.assert_not_awaited()


async def test_offer_for_a_session_we_still_hold_is_not_released(svc):
    """A duplicate OFFER arriving after its pending request aged out must
    not end the stream we still receive under that id."""
    svc._sync_manager = MagicMock()
    svc._sync_manager.pending_sync_request = MagicMock(return_value=None)
    svc._sync_manager.restarted_recently = MagicMock(return_value=False)
    svc._sync_manager.has_session = MagicMock(return_value=True)
    with patch.object(FederationService, "send_event", new_callable=AsyncMock) as send:
        await svc._handle_space_sync_offer(
            _event(
                "SPACE_SYNC_OFFER",
                {"sync_id": "live-one", "sdp_offer": "x"},
                space_id="sp",
            ),
        )
    send.assert_not_awaited()


async def test_stale_begins_no_longer_block_a_rejoin_sync():
    """Regression (federation demo ``space-rejoin``): household c's BEGINs
    of three spaces, queued while host a was down and redelivered after c
    restarted, were admitted by a; c dropped the three OFFERs (it never
    issued them), so a held c's 3 session slots and refused c's rejoin sync
    ``too_many_sessions`` until the 30-min reaper. c's answer to each
    OFFER now frees the slot on a, and the rejoin BEGIN is admitted."""
    host = _bare_svc("host-a")
    host._sync_manager = SyncSessionManager(MagicMock())
    for i in range(3):
        decision = await host._sync_manager.begin_session(
            sync_id=f"stale-{i}",
            space_id=f"sp-{i}",
            requester_instance_id="house-c",
            provider_instance_id="host-a",
            sync_mode="incremental",
        )
        assert decision.accepted
    member = _bare_svc("house-c")
    member._sync_manager = SyncSessionManager(MagicMock())
    with patch.object(FederationService, "send_event", new_callable=AsyncMock) as send:
        for i in range(3):
            await member._handle_space_sync_offer(
                _event(
                    "SPACE_SYNC_OFFER",
                    {"sync_id": f"stale-{i}", "sdp_offer": "x"},
                    from_instance="host-a",
                    space_id=f"sp-{i}",
                ),
            )
    assert send.await_count == 3
    for call in send.await_args_list:
        assert call.kwargs["to_instance_id"] == "host-a"
        await host._handle_space_sync_direct_failed(
            _event(
                str(call.kwargs["event_type"]),
                call.kwargs["payload"],
                from_instance="house-c",
                space_id=call.kwargs["space_id"],
            ),
        )
    assert host._sync_manager.active_sessions_for_instance("house-c") == 0
    rejoin = await host._sync_manager.begin_session(
        sync_id="rejoin",
        space_id="sp-rejoined",
        requester_instance_id="house-c",
        provider_instance_id="host-a",
        sync_mode="initial",
    )
    assert rejoin.accepted


async def test_relay_retry_for_a_provider_unpaired_meanwhile_logs_info(svc, caplog):
    """The provider was unpaired (row purged) during the 15 s ICE wait:
    there is no version to judge, so no "does not advertise v_13" WARNING —
    the direct session is dropped at INFO and nothing is sent."""
    _unpair(svc)
    svc._sync_manager = MagicMock()
    svc._sync_manager.trigger_relay_sync = AsyncMock()
    caplog.set_level(logging.DEBUG, logger=LOGGER)
    with patch.object(
        FederationService, "send_with_mesh_fallback", new_callable=AsyncMock
    ) as send:
        await svc._maybe_trigger_relay_retry("s", "gone-provider")
    send.assert_not_awaited()
    svc._sync_manager.trigger_relay_sync.assert_not_awaited()
    svc._sync_manager.close_session.assert_called_once_with("s")
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]
    assert any("no longer paired" in r.getMessage() for r in caplog.records)


async def test_relay_retry_for_an_old_paired_provider_still_warns(svc, caplog):
    """A paired provider below v_13 keeps the loud diagnosis."""
    svc._sync_manager = MagicMock()
    caplog.set_level(logging.DEBUG, logger=LOGGER)
    with patch.object(
        FederationService, "peer_supports", new_callable=AsyncMock, return_value=False
    ):
        await svc._maybe_trigger_relay_retry("s", "old-provider")
    assert any(
        r.levelno == logging.WARNING and "does not advertise" in r.getMessage()
        for r in caplog.records
    )


async def test_handle_space_sync_offer_refuses_an_offer_from_another_household(svc):
    """We asked ONE household. A second one answering with the same
    sync_id is either a race we don't want or an injection."""
    svc._sync_manager = MagicMock()
    _solicited(svc, provider="the-host")
    svc._sync_manager.apply_offer = AsyncMock()
    await svc._handle_space_sync_offer(
        _event(
            "SPACE_SYNC_OFFER",
            {"sync_id": "s1", "sdp_offer": "x"},
            from_instance="someone-else",
            space_id="sp",
        ),
    )
    svc._sync_manager.apply_offer.assert_not_awaited()


async def test_handle_space_sync_offer_pins_the_provider_on_the_session(svc):
    """The session records WHO is allowed to stream into it, so the chunk
    handler has something to check."""
    svc._sync_manager = MagicMock()
    _solicited(svc)
    svc._sync_manager.apply_offer = AsyncMock(return_value="sdp-ans")
    svc._sync_manager.get_session = MagicMock(return_value=None)
    with patch.object(FederationService, "send_event", new_callable=AsyncMock):
        await svc._handle_space_sync_offer(
            _event(
                "SPACE_SYNC_OFFER",
                {"sync_id": "s1", "sdp_offer": "x"},
                space_id="sp",
            ),
        )
    assert (
        svc._sync_manager.apply_offer.await_args.kwargs["provider_instance_id"]
        == "peer-1"
    )


async def test_a_quiet_stream_for_our_own_request_opens_its_session(svc):
    """#2(d): the provider answered our direct BEGIN with a relay stream
    (nothing to stream), so no OFFER minted a session. A chunk from the
    very household we asked, for a sync id we issued, opens the HTTPS
    receive session pinned to it — and goes to the receiver."""
    svc._sync_manager = MagicMock()
    opened = SimpleNamespace(provider_instance_id="peer-1", space_id="sp")
    # No session until the chunk opens one.
    svc._sync_manager.get_session = MagicMock(side_effect=[None, opened])
    _solicited(svc, provider="peer-1", space_id="sp")
    svc._space_sync_receiver = SimpleNamespace(on_chunk=AsyncMock())
    await svc._handle_space_sync_chunk(
        _event(
            "SPACE_SYNC_CHUNK",
            {"sync_id": "s1", "chunk": "raw"},
            from_instance="peer-1",
        ),
    )
    svc._sync_manager.register_requester_https_session.assert_called_once_with(
        sync_id="s1",
        space_id="sp",
        requester_instance_id=svc._own_instance_id,
        provider_instance_id="peer-1",
        sync_mode="incremental",
    )
    svc._space_sync_receiver.on_chunk.assert_awaited_once_with(
        "raw", from_instance="peer-1", expected_space_id="sp"
    )


async def test_a_quiet_stream_lands_through_the_real_session_manager(svc):
    """The same, against the real :class:`SyncSessionManager`: the request
    our BEGIN recorded opens an HTTPS receive session pinned to the
    provider, which then takes the stream's further chunks."""
    mgr = SyncSessionManager(MagicMock())
    svc._sync_manager = mgr
    mgr.record_sync_request(
        sync_id="s1",
        space_id="sp",
        provider_instance_id="peer-1",
        sync_mode="incremental",
    )
    svc._space_sync_receiver = SimpleNamespace(on_chunk=AsyncMock())
    for raw in ("c-1", "sentinel"):
        await svc._handle_space_sync_chunk(
            _event(
                "SPACE_SYNC_CHUNK",
                {"sync_id": "s1", "chunk": raw},
                from_instance="peer-1",
            ),
        )
    session = mgr.get_session("s1")
    assert session is not None
    assert (session.transport_mode, session.provider_instance_id) == ("https", "peer-1")
    assert session.requester_instance_id == svc._own_instance_id
    assert svc._space_sync_receiver.on_chunk.await_count == 2


@pytest.mark.parametrize("asked", ["peer-1", None])
async def test_a_chunk_for_a_request_we_did_not_send_it_opens_nothing(svc, asked):
    """Only the household we asked may open the session: a chunk from
    anyone else (or for an id we never issued) is dropped as before."""
    svc._sync_manager = MagicMock()
    svc._sync_manager.get_session = MagicMock(return_value=None)
    if asked is None:
        svc._sync_manager.pending_sync_request = MagicMock(return_value=None)
    else:
        _solicited(svc, provider=asked)
    svc._space_sync_receiver = SimpleNamespace(on_chunk=AsyncMock())
    await svc._handle_space_sync_chunk(
        _event(
            "SPACE_SYNC_CHUNK",
            {"sync_id": "s1", "chunk": "raw"},
            from_instance="intruder",
        ),
    )
    svc._sync_manager.register_requester_https_session.assert_not_called()
    svc._space_sync_receiver.on_chunk.assert_not_awaited()


async def test_handle_space_sync_chunk_refuses_an_unpinned_session(svc):
    """An empty ``provider_instance_id`` is a REFUSAL, never a skip. The
    falsy guard was the second half of the unsolicited-offer hole: the
    session it minted pinned nobody, so every peer passed."""
    svc._sync_manager = MagicMock()
    svc._sync_manager.get_session = MagicMock(
        return_value=SimpleNamespace(provider_instance_id="", space_id="sp"),
    )
    svc._space_sync_receiver = SimpleNamespace(on_chunk=AsyncMock())
    await svc._handle_space_sync_chunk(
        _event(
            "SPACE_SYNC_CHUNK",
            {"sync_id": "s", "chunk": "raw"},
            from_instance="anyone",
        ),
    )
    svc._space_sync_receiver.on_chunk.assert_not_awaited()


# ─── A provider at capacity defers our sync (restart catch-up) ────────


@pytest.mark.parametrize(
    "reason", ["too_many_sessions", "node_capacity", "rate_limited"]
)
async def test_handle_direct_failed_at_capacity_defers_our_request(svc, reason):
    """A provider caps concurrent syncs per household (S-6). A household
    that restarts and asks one host for more spaces than the cap used to
    lose the rest until the 30-minute tick: the refusal named a sync_id
    with no session here, so nothing retried it. Now the scheduler is told
    to ask again."""
    svc._sync_manager = MagicMock()
    svc._sync_manager.get_session = MagicMock(return_value=None)
    svc._sync_manager.pending_sync_request = MagicMock(
        return_value=PendingSyncRequest(
            sync_id="s1", space_id="sp", provider_instance_id="host", created_at=0
        )
    )
    svc._sync_manager.forget_sync_request = MagicMock()
    svc._sync_manager.trigger_relay_sync = AsyncMock()
    await svc._handle_space_sync_direct_failed(
        _event(
            "SPACE_SYNC_DIRECT_FAILED",
            {"sync_id": "s1", "reason": reason},
            from_instance="host",
        ),
    )
    svc._bus.publish.assert_awaited_once()
    published = svc._bus.publish.await_args.args[0]
    assert isinstance(published, SpaceSyncDeferred)
    assert (published.space_id, published.provider_instance_id) == ("sp", "host")
    # The host's own refusal travels with it: every one is its answer (v_92
    # trigger 10); the scheduler retries only a capacity refusal.
    assert published.reason == reason
    svc._sync_manager.forget_sync_request.assert_called_once_with("s1")
    svc._sync_manager.trigger_relay_sync.assert_not_awaited()


async def test_a_deferred_periodic_sync_stays_incremental(svc):
    """The deferral carries what the refused BEGIN asked for. Before, the
    retry fell back to ``"initial"`` — a full stream plus every media blob
    of the space — for what was a periodic, changes-only sync."""
    svc._sync_manager = MagicMock()
    svc._sync_manager.get_session = MagicMock(return_value=None)
    svc._sync_manager.pending_sync_request = MagicMock(
        return_value=PendingSyncRequest(
            sync_id="s1",
            space_id="sp",
            provider_instance_id="host",
            created_at=0,
            sync_mode="incremental",
            have_seq=41,
            roster_digest=None,
        )
    )
    svc._sync_manager.forget_sync_request = MagicMock()
    await svc._handle_space_sync_direct_failed(
        _event(
            "SPACE_SYNC_DIRECT_FAILED",
            {"sync_id": "s1", "reason": "too_many_sessions"},
            from_instance="host",
        ),
    )
    published = svc._bus.publish.await_args.args[0]
    assert published.sync_mode == "incremental"
    assert published.sync_id == "s1"


@pytest.mark.parametrize(
    ("reason", "sender"),
    [("tier3_abort", "host"), ("too_many_sessions", "someone-else")],
)
async def test_handle_direct_failed_defers_only_a_refusal_from_our_provider(
    svc, reason, sender
):
    svc._sync_manager = MagicMock()
    svc._sync_manager.get_session = MagicMock(return_value=None)
    svc._sync_manager.pending_sync_request = MagicMock(
        return_value=PendingSyncRequest(
            sync_id="s1", space_id="sp", provider_instance_id="host", created_at=0
        )
    )
    svc._sync_manager.trigger_relay_sync = AsyncMock(
        return_value=SimpleNamespace(next_event=None, next_payload=None),
    )
    await svc._handle_space_sync_direct_failed(
        _event(
            "SPACE_SYNC_DIRECT_FAILED",
            {"sync_id": "s1", "reason": reason},
            from_instance=sender,
        ),
    )
    svc._bus.publish.assert_not_awaited()


def _refusing_manager(reason: str) -> MagicMock:
    manager = MagicMock()
    manager.begin_session = AsyncMock(
        return_value=SimpleNamespace(
            accepted=False,
            next_event=FederationEventType.SPACE_SYNC_DIRECT_FAILED,
            next_payload={"sync_id": "s", "reason": reason},
        ),
    )
    return manager


async def test_a_refused_begin_still_reaches_a_paired_household(svc):
    svc._sync_manager = _refusing_manager("rate_limited")
    with (
        patch.object(
            FederationService,
            "is_space_session_peer",
            new_callable=AsyncMock,
            return_value=False,
        ),
        patch.object(
            FederationService, "send_with_mesh_fallback", new_callable=AsyncMock
        ) as send,
    ):
        await svc._handle_space_sync_begin(
            _event(
                "SPACE_SYNC_BEGIN", {"sync_id": "s", "space_id": "sp"}, space_id="sp"
            )
        )
    send.assert_awaited_once()


# ─── A stream cut before its sentinel is asked for again ───────────────


def _cut_svc(svc, *, recv_error: BaseException):
    """A paired provider whose DataChannel delivers one chunk, then fails."""
    svc._sync_manager = SyncSessionManager(MagicMock())
    record = SyncSessionRecord(
        sync_id="s-cut",
        space_id="sp",
        requester_instance_id="self-iid",
        provider_instance_id="paired-provider",
        sync_mode="incremental",
    )
    record.rtc = SimpleNamespace(  # type: ignore[assignment]
        wait_ready=AsyncMock(return_value=True),
        recv_chunk=AsyncMock(side_effect=[b"chunk-1", recv_error]),
        close=MagicMock(),
    )
    svc._sync_manager._sessions["s-cut"] = record
    svc._sync_manager.record_sync_request(
        sync_id="s-cut", space_id="sp", provider_instance_id="paired-provider"
    )
    svc._space_sync_receiver = SimpleNamespace(on_chunk=AsyncMock())
    return record


@pytest.mark.parametrize(
    "recv_error",
    [ConnectionError("closed"), RuntimeError("libdatachannel")],
)
async def test_a_stream_cut_before_its_sentinel_is_asked_again(svc, recv_error):
    """The host restarted mid-stream: the requester closes the session and
    asks again (``SpaceSyncDeferred``, ``interrupted``) in the cut stream's
    mode — before, it waited for the 30-minute periodic tick."""
    record = _cut_svc(svc, recv_error=recv_error)
    with patch.object(FederationService, "send_event", new_callable=AsyncMock):
        await svc._watch_requester_rtc(record, "paired-provider")
    svc._space_sync_receiver.on_chunk.assert_awaited_once()
    assert not svc._sync_manager.has_session("s-cut")
    assert svc._sync_manager.pending_sync_request("s-cut") is None
    record.rtc.close.assert_called_once()
    (deferred,) = [c.args[0] for c in svc._bus.publish.await_args_list]
    assert deferred == SpaceSyncDeferred(
        space_id="sp",
        provider_instance_id="paired-provider",
        sync_mode="incremental",
        sync_id="s-cut",
        reason="interrupted",
        occurred_at=deferred.occurred_at,
    )


async def test_a_channel_closing_after_the_sentinel_asks_nothing(svc):
    record = _cut_svc(svc, recv_error=ConnectionError("closed"))
    record.sentinel_landed = True
    with patch.object(FederationService, "send_event", new_callable=AsyncMock):
        await svc._watch_requester_rtc(record, "paired-provider")
    svc._bus.publish.assert_not_awaited()


async def test_a_cut_on_a_session_already_closed_asks_nothing(svc):
    """Reaped (or ended) meanwhile: not this drain's to report."""
    record = _cut_svc(svc, recv_error=ConnectionError("closed"))
    svc._sync_manager._sessions.pop("s-cut")
    with patch.object(FederationService, "send_event", new_callable=AsyncMock):
        await svc._watch_requester_rtc(record, "paired-provider")
    svc._bus.publish.assert_not_awaited()


async def test_the_sentinel_marks_the_stream_ended(svc):
    """``SpaceSyncComplete`` (the sentinel landed) marks the session, so the
    channel closing right after it is not taken for a cut."""
    record = _cut_svc(svc, recv_error=ConnectionError("closed"))
    with patch.object(
        FederationService, "send_with_mesh_fallback", new_callable=AsyncMock
    ):
        await svc._on_space_sync_landed(
            SpaceSyncComplete(
                space_id="sp", from_instance="paired-provider", sync_id="s-cut"
            )
        )
    assert record.sentinel_landed


@pytest.mark.parametrize("raw", [False, True])
async def test_send_with_mesh_fallback_hands_the_raw_body_choice_to_the_route(svc, raw):
    """Whether the target reads a raw sealed body is the caller's knowledge
    (a §25.6 provider knows its requester's version); the mesh route only
    carries it to ``send_routed``, on the first try and on the retry."""
    _unpair(svc)
    send_routed = _attach_mesh(svc, target="mesh-member")
    send_routed.side_effect = [ConnectionError("hop gone"), "route-2"]
    result = await svc.send_with_mesh_fallback(
        to_instance_id="mesh-member",
        event_type=FederationEventType.SPACE_SYNC_CHUNK,
        payload={"sync_id": "s", "chunk": "{}"},
        space_id="sp",
        routed_raw_body=raw,
    )
    assert result.ok
    assert [c.kwargs["raw_body_ok"] for c in send_routed.await_args_list] == [raw, raw]


# ── P9: an invite-link household hears a capacity refusal of its BEGIN ──


def _session_peer(svc) -> None:
    svc._federation_repo.get_instance = AsyncMock(
        return_value=SimpleNamespace(
            status=PairingStatus.CONFIRMED, source=InstanceSource.SPACE_SESSION
        ),
    )


def _refusing_begin(svc, reason: str) -> None:
    svc._sync_manager = MagicMock()
    svc._sync_manager.begin_session = AsyncMock(
        return_value=SimpleNamespace(
            accepted=False,
            next_event=FederationEventType.SPACE_SYNC_DIRECT_FAILED,
            next_payload={"sync_id": "s", "reason": reason},
        ),
    )


def _begin():
    return _event("SPACE_SYNC_BEGIN", {"sync_id": "s", "space_id": "sp"}, space_id="sp")


@pytest.mark.parametrize(
    "reason", ["too_many_sessions", "node_capacity", "rate_limited"]
)
async def test_a_capacity_refused_begin_answers_an_invite_link_household(
    svc, reason, monkeypatch
):
    """A household seated from an invite link used to get silence when its
    BEGIN was refused for capacity, and waited for its next periodic sync
    (30 min) — a role change's catch-up colliding with the reconnect syncs
    of many spaces was lost. The refusal negotiates no direct connection,
    so it is answered like any member's."""
    _refusing_begin(svc, reason)
    _session_peer(svc)
    monkeypatch.setattr(
        FederationService, "peer_supports", AsyncMock(return_value=True)
    )
    with patch.object(
        FederationService, "send_with_mesh_fallback", new_callable=AsyncMock
    ) as send:
        await svc._handle_space_sync_begin(_begin())
    send.assert_awaited_once()
    assert send.await_args.kwargs["event_type"] is (
        FederationEventType.SPACE_SYNC_DIRECT_FAILED
    )
    assert send.await_args.kwargs["payload"]["reason"] == reason


@pytest.mark.parametrize(
    ("reason", "supports"), [("ice_timeout", True), ("rate_limited", False)]
)
async def test_an_invite_link_household_gets_no_other_direct_failed(
    svc, reason, supports, monkeypatch
):
    """Only a capacity refusal goes to an invite-link household, and only
    to one at v_96 (an older one refuses the event at its peer-class step)."""
    _refusing_begin(svc, reason)
    _session_peer(svc)
    monkeypatch.setattr(
        FederationService, "peer_supports", AsyncMock(return_value=supports)
    )
    with patch.object(
        FederationService, "send_with_mesh_fallback", new_callable=AsyncMock
    ) as send:
        await svc._handle_space_sync_begin(_begin())
    send.assert_not_awaited()


async def test_an_invite_link_host_refusal_defers_our_request(svc):
    """The requester side: the invite-link host's capacity refusal is the
    same deferral a paired host's is (the scheduler asks again shortly)."""
    _session_peer(svc)
    svc._sync_manager = MagicMock()
    svc._sync_manager.get_session = MagicMock(return_value=None)
    svc._sync_manager.pending_sync_request = MagicMock(
        return_value=PendingSyncRequest(
            sync_id="s1", space_id="sp", provider_instance_id="host", created_at=0
        )
    )
    svc._sync_manager.forget_sync_request = MagicMock()
    svc._sync_manager.trigger_relay_sync = AsyncMock()
    await svc._handle_space_sync_direct_failed(
        _event(
            "SPACE_SYNC_DIRECT_FAILED",
            {"sync_id": "s1", "reason": "too_many_sessions"},
            from_instance="host",
        ),
    )
    published = svc._bus.publish.await_args.args[0]
    assert isinstance(published, SpaceSyncDeferred)
    svc._sync_manager.trigger_relay_sync.assert_not_awaited()


@pytest.mark.parametrize("reason", [None, "ice_timeout"])
async def test_an_invite_link_peer_cannot_drive_a_relay_retry(svc, reason):
    """Any other DIRECT_FAILED from an invite-link household is ignored:
    the pair negotiates no direct connection, so there is nothing to fall
    back from or to close."""
    _session_peer(svc)
    svc._sync_manager = MagicMock()
    svc._sync_manager.get_session = MagicMock(
        return_value=SimpleNamespace(
            requester_instance_id="host", provider_instance_id="self-iid"
        )
    )
    svc._own_instance_id = "self-iid"
    svc._sync_manager.close_session = MagicMock()
    svc._sync_manager.trigger_relay_sync = AsyncMock()
    payload = {"sync_id": "s1"}
    if reason:
        payload["reason"] = reason
    await svc._handle_space_sync_direct_failed(
        _event("SPACE_SYNC_DIRECT_FAILED", payload, from_instance="host")
    )
    svc._sync_manager.trigger_relay_sync.assert_not_awaited()
    svc._sync_manager.close_session.assert_not_called()
    svc._bus.publish.assert_not_awaited()


async def test_direct_failed_from_no_party_to_the_session_is_ignored(svc):
    """P9 review F2: a DIRECT_FAILED may reach us through a host hop from a
    household that is neither side of the session; it neither closes the
    session nor turns it into a relay sync."""
    svc._sync_manager = MagicMock()
    svc._sync_manager.get_session = MagicMock(
        return_value=SimpleNamespace(
            sync_id="s1",
            requester_instance_id="peer-1",
            provider_instance_id="self-iid",
        )
    )
    svc._own_instance_id = "self-iid"
    svc._sync_manager.close_session = MagicMock()
    svc._sync_manager.trigger_relay_sync = AsyncMock()
    await svc._handle_space_sync_direct_failed(
        _event("SPACE_SYNC_DIRECT_FAILED", {"sync_id": "s1"}, from_instance="stranger")
    )
    svc._sync_manager.close_session.assert_not_called()
    svc._sync_manager.trigger_relay_sync.assert_not_awaited()


@pytest.mark.parametrize("pending_from", [None, "someone-else"])
async def test_an_invite_link_refusal_without_our_request_is_dropped(svc, pending_from):
    """P9 review F4: a session peer's capacity refusal naming no BEGIN we
    sent to it (none pending, or one to another provider) defers nothing
    and starts no relay."""
    _session_peer(svc)
    svc._sync_manager = MagicMock()
    svc._sync_manager.get_session = MagicMock(return_value=None)
    svc._sync_manager.pending_sync_request = MagicMock(
        return_value=None
        if pending_from is None
        else PendingSyncRequest(
            sync_id="s1", space_id="sp", provider_instance_id=pending_from, created_at=0
        )
    )
    svc._sync_manager.trigger_relay_sync = AsyncMock()
    await svc._handle_space_sync_direct_failed(
        _event(
            "SPACE_SYNC_DIRECT_FAILED",
            {"sync_id": "s1", "reason": "rate_limited"},
            from_instance="host",
        )
    )
    svc._bus.publish.assert_not_awaited()
    svc._sync_manager.trigger_relay_sync.assert_not_awaited()


async def test_an_invite_link_household_hears_one_refusal_per_space_window(
    svc, monkeypatch
):
    """P9 review F1: a spent BEGIN budget is answered once per space per
    window to an invite-link household, then silence — not one relayed
    answer per BEGIN."""
    svc._sync_manager = SyncSessionManager(federation_repo=MagicMock())
    monkeypatch.setattr(
        SyncSessionManager,
        "begin_session",
        AsyncMock(
            return_value=SimpleNamespace(
                accepted=False,
                next_event=FederationEventType.SPACE_SYNC_DIRECT_FAILED,
                next_payload={"sync_id": "s", "reason": "rate_limited"},
            )
        ),
    )
    _session_peer(svc)
    monkeypatch.setattr(
        FederationService, "peer_supports", AsyncMock(return_value=True)
    )
    with patch.object(
        FederationService, "send_with_mesh_fallback", new_callable=AsyncMock
    ) as send:
        for _ in range(4):
            await svc._handle_space_sync_begin(_begin())
        await svc._handle_space_sync_begin(
            _event(
                "SPACE_SYNC_BEGIN", {"sync_id": "t", "space_id": "sp2"}, space_id="sp2"
            )
        )
    assert send.await_count == 2  # one per space


# ── v_97 (owner 2026-11-28): direct links to households met via a GFS ──


def _seat_peer(
    svc, monkeypatch, *, version: int = 97, shares: bool = True
) -> list[str]:
    """The sender is a household met through a GFS; returns the gate's
    calls."""
    svc._federation_repo.get_instance = AsyncMock(
        return_value=SimpleNamespace(
            id="peer-1",
            status=PairingStatus.CONFIRMED,
            source=InstanceSource.SPACE_SESSION,
        )
    )
    asked: list[str] = []

    async def gate(iid):
        asked.append(iid)
        return shares

    svc._direct_link_gate = gate
    svc._seat_links = {}

    async def supports(self, iid, *, min_version):
        return version >= min_version

    monkeypatch.setattr(FederationService, "peer_supports", supports)
    return asked


@pytest.mark.parametrize(
    ("version", "shares", "taken"),
    [(97, True, True), (97, False, False), (96, True, False)],
    ids=["seated together", "no shared seat", "older than v_97"],
)
async def test_a_seats_offer_is_taken_only_from_a_household_seated_with_us(
    svc, monkeypatch, version, shares, taken
):
    """A household met through a GFS may open a direct link (its offer /
    answer / ICE come through the relay) only when it is at v_97 and holds
    a seat in a space a local person is seated in."""
    _seat_peer(svc, monkeypatch, version=version, shares=shares)
    svc._transport = MagicMock()
    svc._transport.on_rtc_offer = AsyncMock()
    ev = _event(FederationEventType.FEDERATION_RTC_OFFER, {"sdp": "x"})
    ev.event_type = FederationEventType.FEDERATION_RTC_OFFER
    await svc._handle_transport_event(ev)
    assert svc._transport.on_rtc_offer.await_count == (1 if taken else 0)


async def test_no_gate_wired_means_no_link_to_a_seat(svc, monkeypatch):
    _seat_peer(svc, monkeypatch)
    svc._direct_link_gate = None
    svc._transport = MagicMock()
    svc._transport.on_rtc_ice = AsyncMock()
    ev = _event(FederationEventType.FEDERATION_RTC_ICE, {"candidate": "c"})
    ev.event_type = FederationEventType.FEDERATION_RTC_ICE
    await svc._handle_transport_event(ev)
    svc._transport.on_rtc_ice.assert_not_awaited()


async def test_open_direct_link_waits_for_the_media_channel(svc, monkeypatch):
    monkeypatch.setattr(fed_mod, "DIRECT_LINK_POLL_S", 0.0)
    _seat_peer(svc, monkeypatch)
    ready = iter([False, False, True])
    svc._transport = MagicMock()
    svc._transport.is_media_ready = lambda iid: next(ready)
    svc._transport.open_link = AsyncMock()
    assert await svc.open_direct_link("peer-1", timeout_s=5)
    svc._transport.open_link.assert_awaited_once()


async def test_open_direct_link_refuses_a_seat_outside_the_gate(svc, monkeypatch):
    _seat_peer(svc, monkeypatch, shares=False)
    svc._transport = MagicMock()
    svc._transport.is_media_ready = lambda iid: False
    svc._transport.open_link = AsyncMock()
    assert not await svc.open_direct_link("peer-1", timeout_s=0.01)
    svc._transport.open_link.assert_not_awaited()


async def test_open_direct_link_gives_up_after_the_wait(svc, monkeypatch):
    _seat_peer(svc, monkeypatch)
    svc._transport = MagicMock()
    svc._transport.is_media_ready = lambda iid: False
    svc._transport.open_link = AsyncMock()
    assert not await svc.open_direct_link("peer-1", timeout_s=0.0)


async def test_only_a_seats_link_is_closed_when_idle(svc, monkeypatch):
    svc._transport = MagicMock()
    svc._transport.close_peer = AsyncMock()
    await svc.close_seat_link("paired")  # the default row: a paired household
    svc._transport.close_peer.assert_not_awaited()
    _seat_peer(svc, monkeypatch)
    await svc.close_seat_link("peer-1")
    svc._transport.close_peer.assert_awaited_once_with("peer-1")


async def test_a2_rtc_from_a_household_without_a_confirmed_row_is_refused(svc):
    """Fable A2: no row (a routed inner from a stranger) — no peer."""
    svc._federation_repo.get_instance = AsyncMock(return_value=None)
    svc._transport = MagicMock()
    svc._transport.on_rtc_offer = AsyncMock()
    ev = _event(FederationEventType.FEDERATION_RTC_OFFER, {"sdp": "x"})
    ev.event_type = FederationEventType.FEDERATION_RTC_OFFER
    await svc._handle_transport_event(ev)
    svc._transport.on_rtc_offer.assert_not_awaited()


def test_a1_rtc_signalling_never_rides_a_multi_frame():
    """Fable A1: a link is negotiated pairwise — one multi frame must never
    make every receiver open a PeerConnection."""
    assert RTC_SIGNAL_EVENT_TYPES <= MULTI_SEND_EXCLUDED_EVENT_TYPES
    assert not RTC_SIGNAL_EVENT_TYPES & MULTI_EVENT_TYPES


async def test_a3_seat_links_are_capped_and_reaped_both_sides(svc, monkeypatch):
    """Fable A3/A4: an OFFER taken from a seat counts as a link here too;
    past MAX_SEAT_LINKS the least recently used closes; the reaper closes
    an idle one and one whose household is no longer seated with us."""
    monkeypatch.setattr(fed_mod, "MAX_SEAT_LINKS", 2)
    _seat_peer(svc, monkeypatch)
    svc._seat_links = {}
    svc._transport = MagicMock()
    svc._transport.on_rtc_offer = AsyncMock()
    svc._transport.close_peer = AsyncMock()
    for iid in ("s1", "s2", "s3"):
        ev = _event(FederationEventType.FEDERATION_RTC_OFFER, {"sdp": "x"})
        ev.event_type = FederationEventType.FEDERATION_RTC_OFFER
        ev.from_instance = iid
        await svc._handle_transport_event(ev)
    assert list(svc._seat_links) == ["s2", "s3"]
    svc._transport.close_peer.assert_awaited_once_with("s1")
    svc._seat_links["s2"] -= 10_000  # idle
    links = dict(svc._seat_links)
    asked = _seat_peer(svc, monkeypatch, shares=False)  # s3 no longer seated
    svc._seat_links = links
    assert await svc.reap_seat_links(idle_s=600) == 2
    assert svc._seat_links == {}
    assert asked == ["s3"]


async def test_dialling_a_seats_link_says_it_is_signalled_through_the_gfs(
    svc, monkeypatch, caplog
):
    """The demo tells a GFS-signalled link from a paired one by this line."""
    monkeypatch.setattr(fed_mod, "DIRECT_LINK_POLL_S", 0.0)
    _seat_peer(svc, monkeypatch)
    ready = iter([False, True])
    svc._transport = MagicMock()
    svc._transport.is_media_ready = lambda iid: next(ready)
    svc._transport.open_link = AsyncMock()
    with caplog.at_level("INFO", logger=fed_mod.__name__):
        assert await svc.open_direct_link("peer-1", timeout_s=5)
    assert "direct link to peer-1: dialling (signalled through the GFS relay)" in (
        caplog.text
    )


# ── v_98: a direct link to a member household we hold no row for ──


def _rowless_member(
    svc, monkeypatch, *, version: int = 98, shares: bool = True
) -> list[str]:
    """The counterpart is a member household we reach only over the mesh
    (no row); its mesh claim says *version*. Returns the gate's calls."""
    _unpair(svc)
    asked: list[str] = []

    async def gate(iid):
        asked.append(iid)
        return shares

    svc._direct_link_gate = gate
    svc._seat_links = {}

    async def member_supports(self, iid, *, min_version):
        return version >= min_version

    async def supports(self, iid, *, min_version):
        return False  # no row: never judged as a paired peer

    monkeypatch.setattr(FederationService, "space_member_supports", member_supports)
    monkeypatch.setattr(FederationService, "peer_supports", supports)
    return asked


def _routed_rtc(kind: FederationEventType, payload: dict, *, routed: bool = True):
    ev = _event(kind, payload)
    ev.event_type = kind
    ev.routed_path = [ev.from_instance, "self-iid"] if routed else None
    return ev


@pytest.mark.parametrize(
    ("version", "shares", "routed", "taken"),
    [
        (98, True, True, True),
        (98, False, True, False),
        (97, True, True, False),
        (98, True, False, False),
    ],
    ids=["seated together", "no shared seat", "older than v_98", "not routed"],
)
async def test_a_rowless_members_offer_is_taken_only_routed_and_through_the_gate(
    svc, monkeypatch, version, shares, routed, taken
):
    """A member household we hold no row for may open a direct link only by
    a routed inner (origin-signed, sealed to us), at v_98 by its mesh claim,
    and seated with us in a shared space — the gate a seat passes."""
    _rowless_member(svc, monkeypatch, version=version, shares=shares)
    svc._transport = MagicMock()
    svc._transport.on_rtc_offer = AsyncMock()
    ev = _routed_rtc(
        FederationEventType.FEDERATION_RTC_OFFER, {"sdp": "x"}, routed=routed
    )
    await svc._handle_transport_event(ev)
    assert svc._transport.on_rtc_offer.await_count == (1 if taken else 0)
    assert list(svc._seat_links) == (["peer-1"] if taken else [])


async def test_an_unpairing_household_is_never_taken_as_rowless(svc, monkeypatch):
    """A tombstoned row is not "no row": its RTC stays refused."""
    _rowless_member(svc, monkeypatch)
    svc._federation_repo.get_instance = AsyncMock(
        return_value=SimpleNamespace(
            status=PairingStatus.UNPAIRING, source=InstanceSource.MANUAL
        )
    )
    svc._transport = MagicMock()
    svc._transport.on_rtc_ice = AsyncMock()
    await svc._handle_transport_event(
        _routed_rtc(FederationEventType.FEDERATION_RTC_ICE, {"candidate": "c"})
    )
    svc._transport.on_rtc_ice.assert_not_awaited()


async def test_dialling_a_rowless_member_is_signalled_over_the_mesh(
    svc, monkeypatch, caplog
):
    monkeypatch.setattr(fed_mod, "DIRECT_LINK_POLL_S", 0.0)
    _rowless_member(svc, monkeypatch)
    ready = iter([False, True])
    svc._transport = MagicMock()
    svc._transport.is_media_ready = lambda iid: next(ready)
    svc._transport.open_link = AsyncMock()
    svc._transport.has_peer = lambda iid: True
    with caplog.at_level("INFO", logger=fed_mod.__name__):
        assert await svc.open_direct_link("peer-1", timeout_s=5)
    svc._transport.open_link.assert_awaited_once_with("peer-1")
    assert "direct link to peer-1: dialling (signalled over the mesh)" in caplog.text
    assert list(svc._seat_links) == ["peer-1"]


@pytest.mark.parametrize(
    ("version", "shares"), [(97, True), (98, False)], ids=["older", "not seated"]
)
async def test_a_rowless_member_outside_the_gate_is_never_dialled(
    svc, monkeypatch, version, shares
):
    _rowless_member(svc, monkeypatch, version=version, shares=shares)
    svc._transport = MagicMock()
    svc._transport.is_media_ready = lambda iid: False
    svc._transport.open_link = AsyncMock()
    assert not await svc.open_direct_link("peer-1", timeout_s=0.01)
    svc._transport.open_link.assert_not_awaited()


async def test_a_rowless_link_is_closed_when_idle_or_no_longer_seated(svc, monkeypatch):
    _rowless_member(svc, monkeypatch, shares=False)
    svc._seat_links = {"r1": fed_mod.time.monotonic()}
    svc._transport = MagicMock()
    svc._transport.close_peer = AsyncMock()
    assert await svc.reap_seat_links(idle_s=600) == 1
    svc._transport.close_peer.assert_awaited_once_with("r1")


async def test_a_one_hop_routed_envelope_rides_the_rowless_link(svc):
    """send_event to a household we hold no row for: a one-hop SPACE_ROUTED
    goes over the link as a frame; nothing else does, and nothing queues."""
    _unpair(svc)
    svc._transport = MagicMock()
    svc._transport.send_frame = AsyncMock(return_value=True)
    svc._seat_links = {}
    hop = {"path": ["self-iid", "peer-1"], "position": 0, "sealed": {}}
    result = await svc.send_event(
        to_instance_id="peer-1",
        event_type=FederationEventType.SPACE_ROUTED,
        payload=hop,
        space_id="sp",
    )
    assert result.ok and result.via == "rtc"
    to, frame = svc._transport.send_frame.await_args.args
    assert to == "peer-1"
    assert frame["event_type"] == "space_routed"
    assert frame["from_instance"] == "self-iid"
    assert frame["to_instance"] == "peer-1"
    assert frame["payload"] is hop
    svc._transport.send_frame.return_value = False
    down = await svc.send_event(
        to_instance_id="peer-1",
        event_type=FederationEventType.SPACE_ROUTED,
        payload=hop,
    )
    assert not down.ok and down.error == fed_mod.DELIVERY_ERROR_NO_DIRECT_LINK


@pytest.mark.parametrize(
    ("event_type", "payload"),
    [
        (
            FederationEventType.DM_MESSAGE,
            {"path": ["self-iid", "peer-1"], "position": 0},
        ),
        (
            FederationEventType.SPACE_ROUTED,
            {"path": ["self-iid", "relay", "peer-1"], "position": 0},
        ),
        (FederationEventType.SPACE_ROUTED, {"path": ["x", "peer-1"], "position": 0}),
    ],
    ids=["not routed", "not one hop", "not ours"],
)
async def test_nothing_but_our_one_hop_route_rides_a_rowless_link(
    svc, monkeypatch, event_type, payload
):
    _unpair(svc)
    monkeypatch.setattr(
        FederationService, "_unpaired_recently", lambda self, iid: False
    )
    svc._transport = MagicMock()
    svc._transport.send_frame = AsyncMock(return_value=True)
    result = await svc.send_event(
        to_instance_id="peer-1", event_type=event_type, payload=payload
    )
    assert not result.ok and result.error == "unknown_instance"
    svc._transport.send_frame.assert_not_awaited()


async def test_mesh_fallback_takes_the_rowless_link_as_a_one_hop_route(svc):
    _unpair(svc)
    send_routed = _attach_mesh(svc, target="peer-1")

    async def took(**kw):
        kw["first_leg"].append(DeliveryResult(instance_id="peer-1", ok=True))
        return "rid"

    send_routed.side_effect = took
    svc._transport = MagicMock()
    svc._transport.is_ready = lambda iid: True
    result = await svc.send_with_mesh_fallback(
        to_instance_id="peer-1",
        event_type=FederationEventType.SPACE_MEDIA_WANTED,
        payload={"space_id": "sp"},
    )
    assert result.ok and result.via == "rtc"
    assert send_routed.await_count == 1
    assert send_routed.await_args.kwargs["path"] == ["self-iid", "peer-1"]
    assert send_routed.await_args.kwargs["target_eph_pk_b64"] == "eph-pk"


async def test_mesh_fallback_keeps_the_mesh_route_when_the_link_drops(svc):
    _unpair(svc)
    send_routed = _attach_mesh(svc, target="peer-1")

    async def dropped(**kw):
        # Only the one-hop leg over the link is refused; the mesh route's
        # first hop takes it.
        if "first_leg" in kw and len(kw["path"]) == 2:
            kw["first_leg"].append(
                DeliveryResult(instance_id="peer-1", ok=False, error="no_direct_link")
            )
        return "rid"

    send_routed.side_effect = dropped
    svc._transport = MagicMock()
    svc._transport.is_ready = lambda iid: True
    result = await svc.send_with_mesh_fallback(
        to_instance_id="peer-1",
        event_type=FederationEventType.SPACE_MEDIA_WANTED,
        payload={"space_id": "sp"},
    )
    assert result.ok and result.via != "rtc"
    paths = [c.kwargs["path"] for c in send_routed.await_args_list]
    assert paths == [["self-iid", "peer-1"], ["self-iid", "relay", "peer-1"]]


async def test_a_paired_household_never_takes_the_one_hop_shortcut(svc, monkeypatch):
    """With a row, send_with_mesh_fallback is send_event as ever."""
    svc_send_event = AsyncMock(return_value=DeliveryResult(instance_id="p", ok=True))
    monkeypatch.setattr(FederationService, "send_event", svc_send_event)
    send_routed = _attach_mesh(svc, target="p")
    svc._transport = MagicMock()
    svc._transport.is_ready = lambda iid: True
    await svc.send_with_mesh_fallback(
        to_instance_id="p",
        event_type=FederationEventType.SPACE_MEDIA_WANTED,
        payload={},
    )
    svc_send_event.assert_awaited_once()
    send_routed.assert_not_awaited()


async def test_link_signals_go_routed_to_a_rowless_member_else_as_events(
    svc, monkeypatch
):
    svc_send_event = AsyncMock(return_value=DeliveryResult(instance_id="p", ok=True))
    monkeypatch.setattr(FederationService, "send_event", svc_send_event)
    svc_send_with_mesh_fallback = AsyncMock(
        return_value=DeliveryResult(instance_id="p", ok=True)
    )
    monkeypatch.setattr(
        FederationService, "send_with_mesh_fallback", svc_send_with_mesh_fallback
    )
    await svc.send_link_signal(
        "p", FederationEventType.FEDERATION_RTC_OFFER, {"sdp": "s"}
    )
    svc_send_event.assert_awaited_once()
    svc_send_with_mesh_fallback.assert_not_awaited()
    _unpair(svc)
    await svc.send_link_signal("p", FederationEventType.FEDERATION_RTC_ICE, {"c": 1})
    svc_send_with_mesh_fallback.assert_awaited_once_with(
        to_instance_id="p",
        event_type=FederationEventType.FEDERATION_RTC_ICE,
        payload={"c": 1},
    )


async def test_a_rowless_links_frames_go_to_the_routed_handler_not_the_pipeline(
    svc, monkeypatch
):
    _unpair(svc)
    svc._seat_links = {}
    svc._routed_handler = MagicMock()
    svc._routed_handler.receive_direct = AsyncMock(return_value=True)
    svc_validate_inbound_rtc = AsyncMock()
    monkeypatch.setattr(
        FederationService, "validate_inbound_rtc", svc_validate_inbound_rtc
    )
    out = await svc.handle_inbound_rtc("peer-1", b'{"event_type": "space_routed"}')
    assert out == {"status": "ok"}
    svc._routed_handler.receive_direct.assert_awaited_once_with(
        "peer-1", {"event_type": "space_routed"}
    )
    svc_validate_inbound_rtc.assert_not_awaited()
    await svc.handle_inbound_rtc("peer-1", b"not json")
    assert svc._routed_handler.receive_direct.await_args.args == ("peer-1", None)


async def test_a_paired_links_frames_keep_the_full_pipeline(svc, monkeypatch):
    svc._seat_links = {}
    svc._routed_handler = MagicMock()
    svc._routed_handler.receive_direct = AsyncMock()
    svc_validate_inbound_rtc = AsyncMock(
        return_value=SimpleNamespace(early_response={"status": "dup"}, event=None)
    )
    monkeypatch.setattr(
        FederationService, "validate_inbound_rtc", svc_validate_inbound_rtc
    )
    assert await svc.handle_inbound_rtc("peer-1", b"{}") == {"status": "dup"}
    svc._routed_handler.receive_direct.assert_not_awaited()


async def test_a_routed_forward_leg_is_claimed_once_durably(svc):
    """The replay fix keeps a taken route id in the §24.11 replay cache
    (25 h, persisted), not in a per-process dict."""
    svc._replay_cache = ReplayCache(window=fed_mod.REPLAY_CACHE_WINDOW)
    svc._federation_repo.insert_replay_id = AsyncMock()
    assert await svc.claim_routed("origin-a", "route-1")
    assert not await svc.claim_routed("origin-a", "route-1")
    svc._federation_repo.insert_replay_id.assert_awaited_once_with(
        "routed:origin-a:route-1"
    )


async def test_v99_a_route_id_claim_is_per_origin(svc):
    """A household that learned a route id as a relay and sent its own
    SPACE_ROUTED under it first does not suppress the real origin's."""
    svc._replay_cache = ReplayCache(window=fed_mod.REPLAY_CACHE_WINDOW)
    svc._federation_repo.insert_replay_id = AsyncMock()
    assert await svc.claim_routed("relay-x", "route-1")
    assert await svc.claim_routed("origin-a", "route-1")


async def test_v99_a_legacy_claim_is_honoured_read_only(svc):
    """TRIPWIRE (v_99): a route taken before the upgrade restart sits in the
    replay cache under ``routed:<route_id>``; it is refused, and the legacy
    key is never written again (or a pre-claim would return). Drop the
    legacy read 25 h (the replay window) after v_99 ships."""
    svc._replay_cache = ReplayCache(window=fed_mod.REPLAY_CACHE_WINDOW)
    svc._replay_cache.load([("routed:route-old", datetime.now(UTC).isoformat())])
    svc._federation_repo.insert_replay_id = AsyncMock()
    assert not await svc.claim_routed("origin-a", "route-old")
    svc._federation_repo.insert_replay_id.assert_not_awaited()
    assert await svc.claim_routed("origin-a", "route-new")
    assert not svc._replay_cache.contains("routed:route-new")


async def test_v99_a_legacy_claim_also_blocks_a_retransmit_naming_it(svc):
    """TRIPWIRE (v_99): the original was taken before the upgrade restart
    (legacy key ``routed:<route_id>``); its retransmit arrives after it under
    a new route id naming it in ``retry_of``. The target claims the new id,
    then ``retry_of`` — which the legacy key refuses, so the item is not
    taken twice over the upgrade. Drop with the legacy read."""
    svc._replay_cache = ReplayCache(window=fed_mod.REPLAY_CACHE_WINDOW)
    svc._replay_cache.load([("routed:route-old", datetime.now(UTC).isoformat())])
    svc._federation_repo.insert_replay_id = AsyncMock()
    assert await svc.claim_routed("origin-a", "route-retry")
    assert not await svc.claim_routed("origin-a", "route-old")
    svc._federation_repo.insert_replay_id.assert_awaited_once_with(
        "routed:origin-a:route-retry"
    )


def test_the_routed_claim_namespace_is_reserved():
    """Round 2 I3: an envelope msg_id ``routed:<id>`` is refused at parse,
    so no signed sender can pre-claim a route id it saw relayed."""
    assert fed_mod.ROUTED_REPLAY_PREFIX in fed_mod.RESERVED_REPLAY_PREFIXES


@pytest.mark.parametrize(
    ("transport", "multi"),
    [("gfs_relay", False), ("", True)],
    ids=["relay", "multi"],
)
def test_the_reply_key_fallback_is_only_for_a_live_link(svc, transport, multi):
    """Round 2 I2: never the GFS relay, a mailbox or a multi frame."""
    svc._reply_keys = MagicMock()
    ctx = SimpleNamespace(
        transport=transport,
        multi_frame=multi,
        instance_id="peer-1",
        envelope={"reply_to": "a" * 32},
    )
    assert svc._reply_key_frame_instance(ctx) is None
    svc._reply_keys.inbox_for_frame.assert_not_called()


async def test_m2_a_candidate_from_a_rowless_member_counts_as_a_link(svc, monkeypatch):
    """An ICE candidate may mint the peer on its own: it is counted (cap,
    reaper) like an OFFER."""
    _rowless_member(svc, monkeypatch)
    svc._transport = MagicMock()
    svc._transport.on_rtc_ice = AsyncMock()
    await svc._handle_transport_event(
        _routed_rtc(FederationEventType.FEDERATION_RTC_ICE, {"candidate": "c"})
    )
    assert list(svc._seat_links) == ["peer-1"]


async def test_m1_a_frame_a_rowless_link_does_not_carry_closes_it(svc, monkeypatch):
    _unpair(svc)
    svc._seat_links = {"peer-1": 0.0}
    svc._transport = MagicMock()
    svc._transport.close_peer = AsyncMock()
    svc._routed_handler = MagicMock()
    svc._routed_handler.receive_direct = AsyncMock(return_value=False)
    await svc.handle_inbound_rtc("peer-1", b"{}")
    svc._transport.close_peer.assert_awaited_once_with("peer-1")
    assert svc._seat_links == {"peer-1": 0.0}  # junk never keeps it alive
    svc._routed_handler.receive_direct.return_value = True
    await svc.handle_inbound_rtc("peer-1", b"{}")
    assert svc._seat_links["peer-1"] > 0.0


async def _blocking_stream(started: asyncio.Event, ended: list[str]):
    """A stream that runs until it is cancelled (reads the DB as it goes)."""

    async def _run(*_a, **_kw) -> None:
        started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            ended.append("cancelled")
            raise

    return _run


async def test_stop_ends_the_sync_streams_we_serve_before_returning(svc):
    """F8: app cleanup closes the database right after the federation stack
    stops. A §25.6 stream (initial or a REQUEST_MORE slice) was a bare
    ``create_task`` nobody owned, so a household stopped mid-stream logged
    ``stream_initial failed … AsyncDatabase has been shut down`` with a
    traceback. ``stop`` now cancels and awaits them; none starts after."""
    record = SimpleNamespace(
        sync_id="s", rtc=None, transport_mode="rtc", requester_instance_id="peer-1"
    )
    svc._sync_manager = MagicMock()
    svc._sync_manager.begin_session = AsyncMock(
        return_value=SimpleNamespace(accepted=True, next_event=None, next_payload=None)
    )
    svc._sync_manager.get_session = MagicMock(return_value=record)
    svc._sync_manager.clamp_request_more = AsyncMock(
        return_value={"sync_id": "s", "resource": "posts"}
    )
    started, more_started = asyncio.Event(), asyncio.Event()
    ended: list[str] = []
    svc._space_sync_service = MagicMock()
    svc._space_sync_service.stream_initial = await _blocking_stream(started, ended)
    svc._space_sync_service.stream_request_more = await _blocking_stream(
        more_started, ended
    )
    begin = _event(
        "SPACE_SYNC_BEGIN",
        {"sync_id": "s", "space_id": "sp", "sync_mode": "initial"},
        space_id="sp",
    )
    await svc._handle_space_sync_begin(begin)
    await svc._handle_space_sync_request_more(
        _event("SPACE_SYNC_REQUEST_MORE", {"sync_id": "s"}, from_instance="peer-1")
    )
    async with asyncio.timeout(1):
        await started.wait()
        await more_started.wait()
    # What ``stop`` tears down besides the streams (not under test here).
    svc._inbound_retry = SimpleNamespace(stop=AsyncMock())
    svc._deferred_mesh_tasks = {}
    svc._mesh_claim_answer_tasks = set()
    svc._deferred_mesh_queues = {}
    svc._deferred_mesh_wake = {}
    svc._deferred_mesh_cap_logged = set()
    # A sync we receive: its chunk drain writes to the database too.
    drain_ended: list[str] = []
    drain_started = asyncio.Event()
    drain = asyncio.create_task((await _blocking_stream(drain_started, drain_ended))())
    await drain_started.wait()

    def _close_all():
        drain.cancel()  # as SyncSessionManager.close_session does
        return [drain]

    svc._sync_manager.close_all = MagicMock(side_effect=_close_all)
    async with asyncio.timeout(1):
        await svc.stop()
    assert ended == ["cancelled", "cancelled"]
    svc._sync_manager.close_all.assert_called_once_with()
    assert drain.done() and drain_ended == ["cancelled"]  # awaited by stop()
    # Stopped: a late BEGIN starts no stream.
    started.clear()
    await svc._handle_space_sync_begin(begin)
    await asyncio.sleep(0.01)
    assert not started.is_set()


@pytest.mark.parametrize(
    "reason", ["too_many_sessions", "node_capacity", "rate_limited"]
)
async def test_a_mesh_requesters_refused_begin_is_deferred_not_re_sent(svc, reason):
    """Fable review I3: a mesh requester registers its receive session before
    the BEGIN goes out (``register_requester_https_session``), so a capacity
    refusal found a session and fell through to ``trigger_relay_sync`` —
    a new BEGIN at once, refused again, with no back-off, for as long as the
    host stayed full (up to an hour for ``rate_limited``). A refusal of a
    BEGIN we sent to that provider is a deferral, session or not."""
    _unpair(svc)
    session = SimpleNamespace(
        sync_id="s1",
        requester_instance_id="self-iid",
        provider_instance_id="mesh-provider",
    )
    request = SimpleNamespace(
        provider_instance_id="mesh-provider", space_id="sp", sync_mode="initial"
    )
    svc._sync_manager = MagicMock()
    svc._sync_manager.get_session = MagicMock(return_value=session)
    svc._sync_manager.pending_sync_request = MagicMock(return_value=request)
    svc._sync_manager.trigger_relay_sync = AsyncMock()
    await svc._handle_space_sync_direct_failed(
        _event(
            "SPACE_SYNC_DIRECT_FAILED",
            {"sync_id": "s1", "reason": reason},
            from_instance="mesh-provider",
            space_id="sp",
        ),
    )
    svc._sync_manager.trigger_relay_sync.assert_not_awaited()
    svc._sync_manager.close_session.assert_called_once_with("s1")
    svc._sync_manager.forget_sync_request.assert_called_once_with("s1")
    deferred = svc._bus.publish.await_args.args[0]
    assert isinstance(deferred, SpaceSyncDeferred)
    assert (deferred.space_id, deferred.provider_instance_id, deferred.reason) == (
        "sp",
        "mesh-provider",
        reason,
    )


async def test_no_sync_session_is_made_once_stopping(svc):
    """F8 re-review: between stop() (which closed every sync session) and
    the transport's close, an OFFER, a BEGIN or a DIRECT_FAILED still
    arriving makes no session — nobody would close it or await its drain."""
    svc._stopping = True
    svc._sync_manager = MagicMock()
    svc._sync_manager.begin_session = AsyncMock()
    svc._sync_manager.apply_offer = AsyncMock()
    svc._sync_manager.trigger_relay_sync = AsyncMock()
    for etype, payload in (
        ("SPACE_SYNC_BEGIN", {"sync_id": "s", "space_id": "sp"}),
        ("SPACE_SYNC_OFFER", {"sync_id": "s", "sdp_offer": "x"}),
        ("SPACE_SYNC_DIRECT_FAILED", {"sync_id": "s", "reason": "ice_timeout"}),
    ):
        handler = {
            "SPACE_SYNC_BEGIN": svc._handle_space_sync_begin,
            "SPACE_SYNC_OFFER": svc._handle_space_sync_offer,
            "SPACE_SYNC_DIRECT_FAILED": svc._handle_space_sync_direct_failed,
        }[etype]
        await handler(_event(etype, payload, space_id="sp"))
    svc._sync_manager.begin_session.assert_not_awaited()
    svc._sync_manager.apply_offer.assert_not_awaited()
    svc._sync_manager.trigger_relay_sync.assert_not_awaited()


async def test_an_offer_handled_across_stop_closes_its_new_session(svc, monkeypatch):
    """F8 re-review: an OFFER whose handler was already past the stopping
    check when stop() ran closes the session it made instead of starting
    a drain nobody owns."""
    pending = SimpleNamespace(
        provider_instance_id="peer-1",
        space_id="sp",
        sync_mode="initial",
        have_seq=None,
        roster_digest=None,
        page_ref=None,
        buckets=None,
        fetch_have=None,
    )
    record = SimpleNamespace(rtc=object(), rtc_watcher=None)
    svc._sync_manager = MagicMock()
    svc._sync_manager.pending_sync_request = MagicMock(return_value=pending)
    svc._sync_manager.get_session = MagicMock(return_value=record)

    async def _apply_offer(**_kw):
        svc._stopping = True  # stop() ran while the offer was applied
        return "answer"

    svc._sync_manager.apply_offer = _apply_offer
    monkeypatch.setattr(
        FederationService, "is_confirmed_peer", AsyncMock(return_value=True)
    )
    monkeypatch.setattr(FederationService, "send_event", AsyncMock())
    await svc._handle_space_sync_offer(
        _event(
            "SPACE_SYNC_OFFER",
            {"sync_id": "s", "sdp_offer": "x"},
            from_instance="peer-1",
            space_id="sp",
        )
    )
    svc._sync_manager.close_session.assert_called_once_with("s")
    assert record.rtc_watcher is None
