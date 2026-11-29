"""``[federation] webrtc = false`` (owner 2026-11-28, decision D).

An operator behind a network that blocks WebRTC (or the federation demo,
for the fallback steps) turns direct WebRTC links off: the transport then
never dials, never answers an OFFER and never parks an ICE candidate —
every envelope and media chunk goes over the HTTPS inbox or the GFS relay.
"""

from __future__ import annotations

from socialhome.domain.federation import (
    DeliveryResult,
    FederationEventType,
    InstanceSource,
    PairingStatus,
    RemoteInstance,
)
from socialhome.federation.media_https_backoff import MediaPostResult
from socialhome.federation.transport import FederationTransport


def _instance(iid: str = "peer-1") -> RemoteInstance:
    return RemoteInstance(
        id=iid,
        display_name=iid,
        remote_identity_pk="aa" * 32,
        key_self_to_remote="enc",
        key_remote_to_self="enc",
        remote_inbox_url="https://peer/wh",
        local_inbox_id=f"wh-{iid}",
        status=PairingStatus.CONFIRMED,
        source=InstanceSource.MANUAL,
    )


class _Inbox:
    def __init__(self) -> None:
        self.calls: list[dict] = []

    async def send(self, *, instance, envelope_dict):
        self.calls.append(envelope_dict)
        return True, 200


class _Signaler:
    def __init__(self) -> None:
        self.events: list[tuple[str, FederationEventType, dict]] = []

    async def __call__(self, to_instance_id, event_type, payload):
        self.events.append((to_instance_id, event_type, payload))
        return DeliveryResult(instance_id=to_instance_id, ok=True, status_code=200)


def _transport(*, rtc_enabled: bool) -> tuple[FederationTransport, _Inbox, _Signaler]:
    inbox, signal = _Inbox(), _Signaler()
    t = FederationTransport(
        own_instance_id="self-iid",
        https_inbox=inbox,
        signaling_send=signal,
        ice_prime_timeout_s=0.01,
        rtc_enabled=rtc_enabled,
    )
    return t, inbox, signal


async def test_rtc_is_on_by_default():
    t = FederationTransport(
        own_instance_id="self-iid", https_inbox=_Inbox(), signaling_send=_Signaler()
    )
    assert t.rtc_enabled is True


async def test_send_never_dials_when_webrtc_is_off():
    t, inbox, signal = _transport(rtc_enabled=False)
    result = await t.send(instance=_instance(), envelope_dict={"msg_id": "x"})
    assert result.ok is True
    assert inbox.calls  # the HTTPS inbox carried it
    assert not t.has_peer("peer-1")
    assert signal.events == []  # no OFFER


async def test_open_link_is_a_no_op_when_webrtc_is_off():
    t, _inbox, signal = _transport(rtc_enabled=False)
    await t.open_link(_instance().id)
    assert not t.has_peer("peer-1")
    assert not t.is_media_ready("peer-1")
    assert signal.events == []


async def test_an_offer_is_dropped_when_webrtc_is_off():
    t, _inbox, signal = _transport(rtc_enabled=False)
    await t.on_rtc_offer(
        from_instance="peer-5",
        payload={"sdp": "v=0\r\no=- 0 0 IN IP4 0.0.0.0\r\n", "sdp_type": "offer"},
    )
    assert not t.has_peer("peer-5")
    assert signal.events == []  # no ANSWER


async def test_an_ice_candidate_is_dropped_when_webrtc_is_off():
    t, _inbox, _signal = _transport(rtc_enabled=False)
    await t.on_rtc_ice(
        from_instance="peer-5",
        payload={"candidate": "candidate:1 1 UDP 1 1.2.3.4 1 typ host", "sdp_mid": "0"},
    )
    assert not t.has_peer("peer-5")


async def test_media_over_https_never_dials_when_webrtc_is_off():
    t, _inbox, signal = _transport(rtc_enabled=False)

    class _MediaInbox(_Inbox):
        async def send_media(self, *, instance, body):
            return MediaPostResult(ok=True, status_code=200)

    t._https_inbox = _MediaInbox()  # type: ignore[assignment]
    answer = await t.send_media_https(
        instance=_instance(), header_dict={"msg_id": "m"}, payload_bytes=b"x"
    )
    assert answer.ok is True
    assert not t.has_peer("peer-1")
    assert signal.events == []
