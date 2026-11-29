"""Tests for the proto_version announcement path.

Covers the three surfaces that together implement the §federation
protocol versioning rule:

1. ``CapabilitiesOutbound.publish`` builds the right envelope and
   skips own / unconfirmed peers.
2. The inbound handler in ``federation_inbound.pairing`` writes the
   announced version onto the ``remote_instances`` row.
3. ``FederationService.peer_supports(instance_id, min_version=N)``
   returns the right answer at each version boundary.
"""

from __future__ import annotations

import dataclasses
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from socialhome.domain.events import (
    CpProtectionDisabled,
    CpProtectionEnabled,
    PairingConfirmed,
    PeerProtoVersionRaised,
    UserDeprovisioned,
    UserPreferencesPatched,
    UserProfileUpdated,
    UserProvisioned,
)
from socialhome.domain.federation import (
    FederationEventType,
    InstanceSource,
    PairingStatus,
    RemoteInstance,
)
from socialhome.domain.federation_capabilities import OURS as OUR_PROTO_VERSION
from socialhome.services.capabilities_outbound import (
    CAPABILITIES_OUTBOX_KEY,
    CapabilitiesOutbound,
)


def _peer(instance_id: str, *, proto_version: int = 1) -> RemoteInstance:
    return RemoteInstance(
        id=instance_id,
        display_name=instance_id,
        remote_identity_pk="aa" * 32,
        key_self_to_remote="enc",
        key_remote_to_self="enc",
        remote_inbox_url=f"https://example.test/{instance_id}",
        local_inbox_id=f"local-{instance_id}",
        status=PairingStatus.CONFIRMED,
        source=InstanceSource.MANUAL,
        proto_version=proto_version,
    )


@pytest.mark.asyncio
async def test_capabilities_reach_a_household_seated_from_an_invite_link():
    """``proto_version`` is how a sender knows which optional fields a peer
    can parse, and it is exchanged in exactly one place — this fan-out.

    A link-joined household is not a *social* peer (no DMs, no roster, no
    presence) but it IS a federation peer: space posts, comments, roster
    events and sync chunks all flow to it. Reading the social list here
    meant its version froze at whatever it advertised the moment it was
    seated, so every later ``peer_supports`` gate answered from stale
    data and silently withheld fields it could handle.
    """
    social = _peer("inst-social")
    link_joined = _peer("inst-link")
    link_joined = dataclasses.replace(
        link_joined,
        source=InstanceSource.SPACE_SESSION,
        remote_inbox_url="",
        relay_via="https://gfs.example.org",
    )
    # v_89 — a member seated from a host's directory (no relay of its own)
    # learns our version from our member card, not from this fan-out.
    directory_seat = dataclasses.replace(
        _peer("inst-directory"),
        source=InstanceSource.SPACE_SESSION,
        remote_inbox_url="",
        relay_via=None,
    )
    repo = SimpleNamespace(
        list_instances=AsyncMock(return_value=[social, link_joined, directory_seat]),
        list_social_instances=AsyncMock(return_value=[social]),
        get_local_identity=AsyncMock(return_value={"display_name": "My Home"}),
    )
    fed = SimpleNamespace(_own_instance_id="inst-self", send_event=AsyncMock())
    out = CapabilitiesOutbound(federation_service=fed, federation_repo=repo)

    sent = await out.publish()

    assert sent == 2
    targets = {c.kwargs["to_instance_id"] for c in fed.send_event.await_args_list}
    assert targets == {"inst-social", "inst-link"}
    # Only CONFIRMED rows — the enumeration must not widen to every row.
    assert repo.list_instances.await_args.kwargs["status"] == (
        PairingStatus.CONFIRMED.value
    )


@pytest.mark.asyncio
async def test_capabilities_outbound_fans_out_to_confirmed_peers():
    peer_a = _peer("inst-a")
    peer_b = _peer("inst-b")
    repo = SimpleNamespace(
        list_instances=AsyncMock(return_value=[peer_a, peer_b]),
        list_social_instances=AsyncMock(return_value=[peer_a, peer_b]),
        get_local_identity=AsyncMock(return_value={"display_name": "My Home"}),
    )
    fed = SimpleNamespace(
        _own_instance_id="inst-self",
        send_event=AsyncMock(),
    )
    out = CapabilitiesOutbound(
        federation_service=fed,
        federation_repo=repo,
    )

    sent = await out.publish()

    assert sent == 2
    assert fed.send_event.await_count == 2
    # Same payload to every peer — the integer is build-wide, and our
    # federated household name rides along so renames reach paired peers.
    for call in fed.send_event.await_args_list:
        assert call.kwargs["event_type"] == (
            FederationEventType.INSTANCE_CAPABILITIES_UPDATED
        )
        assert call.kwargs["payload"] == {
            "proto_version": OUR_PROTO_VERSION,
            "display_name": "My Home",
        }
    targets = {c.kwargs["to_instance_id"] for c in fed.send_event.await_args_list}
    assert targets == {"inst-a", "inst-b"}


@pytest.mark.asyncio
async def test_capabilities_outbound_omits_blank_display_name():
    """A blank / missing local display_name → no ``display_name`` key in the
    payload (older-peer-compatible, additive shape)."""
    peer = _peer("inst-a")
    repo = SimpleNamespace(
        list_instances=AsyncMock(return_value=[peer]),
        list_social_instances=AsyncMock(return_value=[peer]),
        get_local_identity=AsyncMock(return_value={"display_name": "   "}),
    )
    fed = SimpleNamespace(_own_instance_id="inst-self", send_event=AsyncMock())
    out = CapabilitiesOutbound(federation_service=fed, federation_repo=repo)

    await out.publish()

    call = fed.send_event.await_args
    assert call.kwargs["payload"] == {"proto_version": OUR_PROTO_VERSION}


@pytest.mark.asyncio
async def test_capabilities_outbound_omits_when_no_local_identity():
    """No self-row yet (early bootstrap) → still sends, name omitted."""
    peer = _peer("inst-a")
    repo = SimpleNamespace(
        list_instances=AsyncMock(return_value=[peer]),
        list_social_instances=AsyncMock(return_value=[peer]),
        get_local_identity=AsyncMock(return_value=None),
    )
    fed = SimpleNamespace(_own_instance_id="inst-self", send_event=AsyncMock())
    out = CapabilitiesOutbound(federation_service=fed, federation_repo=repo)

    await out.publish()

    call = fed.send_event.await_args
    assert call.kwargs["payload"] == {"proto_version": OUR_PROTO_VERSION}


@pytest.mark.asyncio
async def test_capabilities_outbound_skips_self():
    peer = _peer("inst-self")
    repo = SimpleNamespace(
        list_instances=AsyncMock(return_value=[peer]),
        list_social_instances=AsyncMock(return_value=[peer]),
    )
    fed = SimpleNamespace(
        _own_instance_id="inst-self",
        send_event=AsyncMock(),
    )
    out = CapabilitiesOutbound(
        federation_service=fed,
        federation_repo=repo,
    )

    sent = await out.publish()

    assert sent == 0
    assert fed.send_event.await_count == 0


@pytest.mark.asyncio
async def test_capabilities_outbound_tolerates_repo_failure():
    repo = SimpleNamespace(
        list_instances=AsyncMock(side_effect=RuntimeError("boom")),
        list_social_instances=AsyncMock(side_effect=RuntimeError("boom")),
    )
    fed = SimpleNamespace(_own_instance_id="inst-self", send_event=AsyncMock())
    out = CapabilitiesOutbound(
        federation_service=fed,
        federation_repo=repo,
    )

    # Must not raise — the outbound is fire-and-forget at startup.
    sent = await out.publish()
    assert sent == 0


@pytest.mark.asyncio
async def test_resend_to_re_advertises_to_one_peer():
    """``resend_to`` (the §319.6 resync entry) sends one capabilities
    envelope to the named peer and returns True."""
    repo = SimpleNamespace(
        list_instances=AsyncMock(return_value=[]),
        list_social_instances=AsyncMock(return_value=[]),
        get_local_identity=AsyncMock(return_value={"display_name": "My Home"}),
    )
    fed = SimpleNamespace(_own_instance_id="inst-self", send_event=AsyncMock())
    out = CapabilitiesOutbound(federation_service=fed, federation_repo=repo)

    ok = await out.resend_to("inst-a")

    assert ok is True
    fed.send_event.assert_awaited_once()
    call = fed.send_event.await_args
    assert call.kwargs["to_instance_id"] == "inst-a"
    assert call.kwargs["event_type"] == (
        FederationEventType.INSTANCE_CAPABILITIES_UPDATED
    )
    assert call.kwargs["payload"] == {
        "proto_version": OUR_PROTO_VERSION,
        "display_name": "My Home",
    }


@pytest.mark.asyncio
async def test_resend_to_skips_self():
    """``resend_to`` to our own instance id is a no-op returning False."""
    repo = SimpleNamespace(list_social_instances=AsyncMock(return_value=[]))
    fed = SimpleNamespace(_own_instance_id="inst-self", send_event=AsyncMock())
    out = CapabilitiesOutbound(federation_service=fed, federation_repo=repo)

    ok = await out.resend_to("inst-self")

    assert ok is False
    fed.send_event.assert_not_awaited()


# ── Mesh-only member households (migration 0078) ────────────────────────────────


def _mesh_out(*, row=None, ok=True):
    repo = SimpleNamespace(get_instance=AsyncMock(return_value=row))
    fed = SimpleNamespace(
        _own_instance_id="inst-self",
        own_identity_pk=b"\x07" * 32,
        send_with_mesh_fallback=AsyncMock(return_value=SimpleNamespace(ok=ok)),
    )
    return CapabilitiesOutbound(federation_service=fed, federation_repo=repo), fed


@pytest.mark.asyncio
async def test_mesh_host_gets_our_version_claim_over_the_mesh():
    """A space host we are not paired with holds no row for us: it learns
    our version + identity key from this announcement, which rides
    ``send_with_mesh_fallback`` (SPACE_ROUTED, sealed end to end)."""
    out, fed = _mesh_out()
    assert await out.announce_over_mesh("host-c") is True
    kw = fed.send_with_mesh_fallback.await_args.kwargs
    assert kw["to_instance_id"] == "host-c"
    assert kw["event_type"] is FederationEventType.INSTANCE_CAPABILITIES_UPDATED
    assert kw["payload"] == {
        "proto_version": OUR_PROTO_VERSION,
        "member_proto_version": OUR_PROTO_VERSION,
        "member_identity_pk": ("07" * 32),
    }


@pytest.mark.asyncio
async def test_mesh_announce_failure_is_reported_for_a_retry(caplog):
    """Returned for a retry, logged at DEBUG only: a household no route
    reaches fails on every sweep, and the scheduler reports it once."""
    out, _fed = _mesh_out(ok=False)
    with caplog.at_level("INFO"):
        assert await out.announce_over_mesh("host-c") is False
    assert "mesh announcement" not in caplog.text


@pytest.mark.asyncio
async def test_paired_host_needs_no_mesh_announcement():
    out, fed = _mesh_out(row=_peer("host-c"))
    assert await out.announce_over_mesh("host-c") is True
    fed.send_with_mesh_fallback.assert_not_awaited()
    assert await out.announce_over_mesh("inst-self") is True
    fed.send_with_mesh_fallback.assert_not_awaited()


# ─── v_54: our key-wrap key for peers we opted into the GFS relay with ────

_OUR_KEYWRAP = bytes(range(32))


def _keyed_outbound(row: RemoteInstance | None):
    repo = SimpleNamespace(
        get_instance=AsyncMock(return_value=row),
        get_local_identity=AsyncMock(return_value={"display_name": "Home"}),
    )
    fed = SimpleNamespace(_own_instance_id="inst-self", send_event=AsyncMock())
    out = CapabilitiesOutbound(
        federation_service=fed,
        federation_repo=repo,
        keywrap_public_key=_OUR_KEYWRAP,
        keywrap_sig="sig-b64",
    )
    return out, fed


@pytest.mark.asyncio
async def test_an_opted_in_paired_peer_gets_our_keywrap_key():
    out, fed = _keyed_outbound(dataclasses.replace(_peer("inst-a"), gfs_relay=True))

    assert await out.resend_to("inst-a") is True

    payload = fed.send_event.await_args.kwargs["payload"]
    assert payload["keywrap_pk"] == _OUR_KEYWRAP.hex()
    assert payload["keywrap_sig"] == "sig-b64"
    assert payload["keywrap_suite"] == "x25519"
    assert payload["gfs_relay"] is True
    assert payload["proto_version"] == OUR_PROTO_VERSION


@pytest.mark.asyncio
async def test_a_paired_peer_we_did_not_opt_in_with_is_told_so():
    """``gfs_relay: false`` makes the peer drop its routes to us — our
    inbound gate refuses its relayed envelopes, and the relay would answer
    202 to every one of them (silent loss)."""
    out, fed = _keyed_outbound(_peer("inst-a"))

    await out.resend_to("inst-a")

    payload = fed.send_event.await_args.kwargs["payload"]
    assert payload["gfs_relay"] is False
    assert "keywrap_pk" not in payload


@pytest.mark.asyncio
async def test_a_link_joined_household_gets_no_relay_marker():
    out, fed = _keyed_outbound(
        dataclasses.replace(
            _peer("inst-a"), gfs_relay=True, source=InstanceSource.SPACE_SESSION
        )
    )

    await out.resend_to("inst-a")

    assert "gfs_relay" not in fed.send_event.await_args.kwargs["payload"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "row",
    [
        _peer("inst-a"),  # not opted in
        dataclasses.replace(
            _peer("inst-a"),
            gfs_relay=True,
            source=InstanceSource.SPACE_SESSION,
        ),
        None,  # row vanished between the trigger and the send
    ],
    ids=["not-opted-in", "link-joined", "no-row"],
)
async def test_no_keywrap_key_for_a_peer_we_did_not_opt_in_with(row):
    out, fed = _keyed_outbound(row)

    await out.resend_to("inst-a")

    payload = fed.send_event.await_args.kwargs["payload"]
    assert not {"keywrap_pk", "keywrap_sig", "keywrap_suite"} & payload.keys()


@pytest.mark.asyncio
async def test_no_keywrap_key_when_none_is_configured():
    repo = SimpleNamespace(
        get_instance=AsyncMock(
            return_value=dataclasses.replace(_peer("inst-a"), gfs_relay=True),
        ),
        get_local_identity=AsyncMock(return_value=None),
    )
    fed = SimpleNamespace(_own_instance_id="inst-self", send_event=AsyncMock())
    out = CapabilitiesOutbound(federation_service=fed, federation_repo=repo)

    await out.resend_to("inst-a")

    assert "keywrap_pk" not in fed.send_event.await_args.kwargs["payload"]
    repo.get_instance.assert_not_awaited()


# ── v_96 decision C: moment_look_hops ────────────────────────────────────


def _look_outbound(peers: list[RemoteInstance], looks: list[int]):
    """An outbound whose household looks ``looks[0]``, then ``looks[1]`` …"""
    by_id = {p.id: p for p in peers}
    repo = SimpleNamespace(
        list_instances=AsyncMock(return_value=peers),
        get_instance=AsyncMock(side_effect=lambda iid: by_id.get(iid)),
        get_local_identity=AsyncMock(return_value=None),
    )
    moments = SimpleNamespace(moment_look_hops=AsyncMock(side_effect=looks))
    fed = SimpleNamespace(_own_instance_id="inst-self", send_event=AsyncMock())
    bus = SimpleNamespace(subscribe=MagicMock())
    out = CapabilitiesOutbound(
        federation_service=fed, federation_repo=repo, bus=bus, moment_repo=moments
    )
    return out, fed, bus, moments


def _looks_sent(fed) -> dict[str, object]:
    return {
        c.kwargs["to_instance_id"]: c.kwargs["payload"].get("moment_look_hops")
        for c in fed.send_event.await_args_list
    }


_V96 = _peer("inst-96", proto_version=96)
_V95 = _peer("inst-95", proto_version=95)
_SEAT = dataclasses.replace(
    _peer("inst-seat", proto_version=96),
    source=InstanceSource.SPACE_SESSION,
    relay_via="https://gfs.example.org",
)


@pytest.mark.asyncio
async def test_publish_carries_the_look_to_paired_households_only():
    out, fed, _bus, moments = _look_outbound([_V96, _V95, _SEAT], [4])
    assert await out.publish() == 3
    assert _looks_sent(fed) == {"inst-96": 4, "inst-95": 4, "inst-seat": None}
    seat = fed.send_event.await_args_list[2].kwargs["payload"]
    assert "moment_look_hops" not in seat
    assert moments.moment_look_hops.await_count == 1  # read once per fan-out


@pytest.mark.asyncio
async def test_a_changed_look_is_re_sent_to_v96_paired_households_only():
    out, fed, _bus, _moments = _look_outbound([_V96, _V95, _SEAT], [3, 3, 5, 5])
    await out.publish()
    fed.send_event.reset_mock()
    assert await out.refresh_moment_look() == 0  # 3 → 3: nothing sent
    assert await out.refresh_moment_look() == 1  # 3 → 5
    assert _looks_sent(fed) == {"inst-96": 5}
    fed.send_event.reset_mock()
    assert await out.refresh_moment_look() == 0  # 5 → 5
    fed.send_event.assert_not_awaited()


@pytest.mark.asyncio
async def test_only_a_moments_patch_recomputes_the_look():
    out, _fed, _bus, moments = _look_outbound([_V96], [3, 3, 3])
    await out.publish()
    moments.moment_look_hops.reset_mock()
    await out._on_look_input(
        UserPreferencesPatched(user_id="u", keys=frozenset({"locale"}))
    )
    moments.moment_look_hops.assert_not_awaited()
    await out._on_look_input(
        UserPreferencesPatched(user_id="u", keys=frozenset({"moments"}))
    )
    await out._on_look_input(UserProvisioned(user_id="u", username="u", is_admin=False))
    assert moments.moment_look_hops.await_count == 2


@pytest.mark.asyncio
async def test_wire_listens_to_whatever_may_change_the_look():
    out, _fed, bus, _moments = _look_outbound([], [3])
    out.wire()
    kinds = {c.args[0] for c in bus.subscribe.call_args_list}
    assert {
        PairingConfirmed,
        UserPreferencesPatched,
        UserProvisioned,
        UserProfileUpdated,
        UserDeprovisioned,
        CpProtectionEnabled,
        CpProtectionDisabled,
    } <= kinds
    # An upgraded peer asks us itself (its startup capability resync).
    assert PeerProtoVersionRaised not in kinds


@pytest.mark.asyncio
async def test_without_a_moment_repo_no_look_is_sent_or_listened_for():
    repo = SimpleNamespace(
        list_instances=AsyncMock(return_value=[_V96]),
        get_instance=AsyncMock(return_value=_V96),
        get_local_identity=AsyncMock(return_value=None),
    )
    fed = SimpleNamespace(_own_instance_id="inst-self", send_event=AsyncMock())
    bus = SimpleNamespace(subscribe=MagicMock())
    out = CapabilitiesOutbound(federation_service=fed, federation_repo=repo, bus=bus)
    out.wire()
    await out.publish()
    assert "moment_look_hops" not in fed.send_event.await_args.kwargs["payload"]
    assert await out.refresh_moment_look() == 0
    assert {c.args[0] for c in bus.subscribe.call_args_list} == {PairingConfirmed}


@pytest.mark.asyncio
async def test_a_look_below_the_ungated_hops_is_advertised_as_3():
    """Fable #4: a look under 3 is never used by a relay (hops 1–3 go to
    everyone) — say 3, so it reveals nothing."""
    out, fed, _bus, _moments = _look_outbound([_V96], [1])
    await out.publish()
    assert _looks_sent(fed) == {"inst-96": 3}


@pytest.mark.asyncio
async def test_a_change_below_3_is_not_re_sent():
    """Fable #4: only a change of the advertised value is sent — a
    protection toggle moving the look between 1 and 3 sends nothing."""
    out, fed, _bus, _moments = _look_outbound([_V96], [3, 1, 2, 4])
    await out.publish()
    fed.send_event.reset_mock()
    assert await out.refresh_moment_look() == 0  # 3 → 1: still says 3
    assert await out.refresh_moment_look() == 0  # 1 → 2: still says 3
    assert await out.refresh_moment_look() == 1  # → 4
    assert _looks_sent(fed) == {"inst-96": 4}


@pytest.mark.asyncio
async def test_no_look_refresh_before_the_startup_publish():
    """Fable #12: the startup publish carries the look — a refresh before
    it sends nothing (and reads nothing)."""
    out, fed, _bus, moments = _look_outbound([_V96], [5])
    assert await out.refresh_moment_look() == 0
    fed.send_event.assert_not_awaited()
    moments.moment_look_hops.assert_not_awaited()


@pytest.mark.asyncio
async def test_capabilities_sends_are_latest_only_per_peer():
    """Fable #3: every capabilities send carries one outbox key, so an
    offline peer keeps one queued row — the newest look."""
    out, fed, _bus, _moments = _look_outbound([_V96], [3, 3, 5])
    await out.publish()
    await out.resend_to("inst-96")
    await out.refresh_moment_look()
    keys = {c.kwargs.get("outbox_key") for c in fed.send_event.await_args_list}
    assert keys == {CAPABILITIES_OUTBOX_KEY} == {"capabilities"}


@pytest.mark.asyncio
async def test_capabilities_reach_a_mesh_seat():
    """v_98 — a mesh seat learns our version from this fan-out (over the
    mesh): no host directory passes our card on to it."""
    mesh_seat = dataclasses.replace(
        _peer("inst-mesh"),
        source=InstanceSource.SPACE_SESSION,
        remote_inbox_url="",
        relay_via=None,
        seat_via_mesh=True,
    )
    repo = SimpleNamespace(
        list_instances=AsyncMock(return_value=[mesh_seat]),
        list_social_instances=AsyncMock(return_value=[]),
        get_local_identity=AsyncMock(return_value={"display_name": "My Home"}),
    )
    fed = SimpleNamespace(_own_instance_id="inst-self", send_event=AsyncMock())
    out = CapabilitiesOutbound(federation_service=fed, federation_repo=repo)
    assert await out.publish() == 1
    assert fed.send_event.await_args.kwargs["to_instance_id"] == "inst-mesh"
