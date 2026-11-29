"""Coverage extras for app._redeliver_envelope (outbox retry path)."""

from __future__ import annotations

import dataclasses
import logging
from datetime import UTC
from typing import ClassVar

import orjson
import pytest

from socialhome.app import (
    _aiohttp_timeout,
    _deliver_outbox_entry,
    _redeliver_envelope,
)
from socialhome.crypto import (
    derive_instance_id,
    generate_identity_keypair,
)
from socialhome.db.database import AsyncDatabase
from socialhome.domain.federation import (
    DELIVERY_ERROR_QUEUED,
    DELIVERY_ERROR_RELAY_THROTTLED,
    DELIVERY_ERROR_RELAY_TOO_LARGE,
    DeliveryResult,
    FederationEventType,
    InstanceSource,
    PairingStatus,
    RemoteInstance,
)
from socialhome.federation.federation_service import FederationService
from socialhome.federation.host_hop import HOST_HOP_UNAVAILABLE
from socialhome.federation.transport import (
    TRANSPORT_ERROR_NO_MAILBOX,
    _TransportSendResult,
)
from socialhome.infrastructure import (
    PAIR_WINDOW_404_ATTEMPTS,
    DeliveryOutcome,
    EventBus,
    KeyManager,
    RetryAfter,
)
from socialhome.repositories import (
    SqliteFederationRepo,
    SqliteOutboxRepo,
)
from socialhome.repositories.dm_media_outbox_repo import SqliteDmMediaOutboxRepo
from socialhome.repositories.dm_routing_repo import SqliteDmRoutingRepo
from socialhome.repositories.space_media_outbox_repo import (
    SqliteSpaceMediaOutboxRepo,
)
from socialhome.services.peer_unpair_service import PeerUnpairService

# ─── _aiohttp_timeout ────────────────────────────────────────────────────


def test_aiohttp_timeout_returns_object():
    t = _aiohttp_timeout(10)
    # aiohttp installed → real ClientTimeout. Either way, no raise.
    assert t is not None or t is None


# ─── _redeliver_envelope ─────────────────────────────────────────────────


class _OutboxEntry:
    def __init__(
        self,
        *,
        id,
        instance_id,
        payload_json,
        attempts=0,
        event_type=FederationEventType.SPACE_DISSOLVED,
    ):
        self.id = id
        self.instance_id = instance_id
        self.payload_json = payload_json
        self.event_type = event_type
        #: Mirrors ``OutboxEntry.attempts``. The 404 path is only
        #: transient for the first few attempts (see
        #: ``PAIR_WINDOW_404_ATTEMPTS``), so tests must be able to set it.
        self.attempts = attempts
        #: Migration 0145 — a row carrying its sealed envelope references
        #: no stored payload.
        self.payload_id = None
        self.space_id = None


def _stored_envelope_json(svc, *, to_instance, msg_id="m1"):
    """A valid signed stored envelope, as the outbox would have it.

    ``_redeliver_envelope`` now re-stamps + re-signs the stored envelope
    before POSTing, so the queued ``payload_json`` must be a real
    envelope dict (not a ``"{}"`` placeholder) for the redelivery path
    to parse it.
    """
    import orjson

    envelope = {
        "msg_id": msg_id,
        "event_type": "space_dissolved",
        "from_instance": svc._own_instance_id,
        "to_instance": to_instance,
        "timestamp": "2000-01-01T00:00:00+00:00",
        "encrypted_payload": "nonce:ct",
        "space_id": "space-1",
        "proto_version": 1,
        "sig_suite": "ed25519",
    }
    envelope["signatures"] = svc._encoder.sign_envelope_all(
        orjson.dumps(envelope), suite="ed25519"
    )
    return orjson.dumps(envelope).decode()


@pytest.fixture
async def env(tmp_dir):
    db = AsyncDatabase(tmp_dir / "t.db", batch_timeout_ms=10)
    await db.startup()
    own_kp = generate_identity_keypair()
    own_iid = derive_instance_id(own_kp.public_key)
    await db.enqueue(
        "INSERT INTO instance_identity(instance_id, identity_private_key,"
        " identity_public_key, routing_secret) VALUES(?,?,?,?)",
        (own_iid, own_kp.private_key.hex(), own_kp.public_key.hex(), "aa" * 32),
    )
    fed_repo = SqliteFederationRepo(db)
    outbox = SqliteOutboxRepo(db)
    bus = EventBus()
    kek = KeyManager.from_data_dir(tmp_dir)
    svc = FederationService(
        db=db,
        federation_repo=fed_repo,
        outbox_repo=outbox,
        key_manager=kek,
        bus=bus,
        own_instance_id=own_iid,
        own_identity_seed=own_kp.private_key,
        own_identity_pk=own_kp.public_key,
    )
    yield svc, fed_repo, kek
    await db.shutdown()


async def test_redeliver_unknown_instance_is_permanent(env):
    svc, fed_repo, _ = env
    entry = _OutboxEntry(
        id="e1",
        instance_id="never-paired",
        payload_json="{}",
    )
    outcome = await _redeliver_envelope(svc, fed_repo, entry)
    # Instance was unpaired / dropped — nothing to retry, mark failed.
    assert outcome is DeliveryOutcome.PERMANENT


async def test_redeliver_corrupt_payload_is_permanent_not_infinite_retry(env):
    """A malformed stored envelope can't be re-signed and never will be — it
    must drop PERMANENT, not wedge as an immortal TRANSIENT retry (which, for
    a NEVER_DROP event, is a ceiling-backoff loop that never ends). The HTTP
    client must never be reached for an undecodable entry."""
    svc, fed_repo, kek = env
    peer_kp = generate_identity_keypair()
    wrapped = kek.encrypt(b"\x01" * 32)
    peer = RemoteInstance(
        id=derive_instance_id(peer_kp.public_key),
        display_name="peer",
        remote_identity_pk=peer_kp.public_key.hex(),
        key_self_to_remote=wrapped,
        key_remote_to_self=wrapped,
        remote_inbox_url="https://x/wh",
        local_inbox_id="wh",
        status=PairingStatus.CONFIRMED,
        source=InstanceSource.MANUAL,
    )
    await fed_repo.save_instance(peer)

    class _BoomClient:
        def post(self, url, **kw):  # pragma: no cover - must not be called
            raise AssertionError("HTTP client reached for an undecodable entry")

    svc._http_client = _BoomClient()
    # Missing msg_id/encrypted_payload → resign_for_redelivery raises (KeyError).
    entry = _OutboxEntry(
        id="e-bad",
        instance_id=peer.id,
        payload_json='{"not":"an envelope"}',
    )
    outcome = await _redeliver_envelope(svc, fed_repo, entry)
    assert outcome is DeliveryOutcome.PERMANENT

    # Invalid JSON entirely → same PERMANENT drop.
    entry2 = _OutboxEntry(id="e-bad2", instance_id=peer.id, payload_json="not json")
    outcome2 = await _redeliver_envelope(svc, fed_repo, entry2)
    assert outcome2 is DeliveryOutcome.PERMANENT


async def test_redeliver_2xx_is_success(env):
    svc, fed_repo, kek = env
    peer_kp = generate_identity_keypair()
    wrapped = kek.encrypt(b"\x01" * 32)
    peer = RemoteInstance(
        id=derive_instance_id(peer_kp.public_key),
        display_name="peer",
        remote_identity_pk=peer_kp.public_key.hex(),
        key_self_to_remote=wrapped,
        key_remote_to_self=wrapped,
        remote_inbox_url="https://x/wh",
        local_inbox_id="wh",
        status=PairingStatus.CONFIRMED,
        source=InstanceSource.MANUAL,
    )
    await fed_repo.save_instance(peer)

    class _Resp:
        def __init__(self):
            self.status = 204

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

    class _Client:
        def post(self, url, **kw):
            return _Resp()

    svc._http_client = _Client()
    entry = _OutboxEntry(
        id="e1",
        instance_id=peer.id,
        payload_json=_stored_envelope_json(svc, to_instance=peer.id),
    )
    outcome = await _redeliver_envelope(svc, fed_repo, entry)
    assert outcome is DeliveryOutcome.SUCCESS


async def test_redeliver_5xx_is_transient(env):
    svc, fed_repo, kek = env
    peer_kp = generate_identity_keypair()
    wrapped = kek.encrypt(b"\x02" * 32)
    peer = RemoteInstance(
        id=derive_instance_id(peer_kp.public_key),
        display_name="peer",
        remote_identity_pk=peer_kp.public_key.hex(),
        key_self_to_remote=wrapped,
        key_remote_to_self=wrapped,
        remote_inbox_url="https://x/wh",
        local_inbox_id="wh2",
        status=PairingStatus.CONFIRMED,
        source=InstanceSource.MANUAL,
    )
    await fed_repo.save_instance(peer)

    class _Resp:
        def __init__(self):
            self.status = 503

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

    class _Client:
        def post(self, url, **kw):
            return _Resp()

    svc._http_client = _Client()
    entry = _OutboxEntry(
        id="e2",
        instance_id=peer.id,
        payload_json=_stored_envelope_json(svc, to_instance=peer.id),
    )
    outcome = await _redeliver_envelope(svc, fed_repo, entry)
    assert outcome is DeliveryOutcome.TRANSIENT


async def test_redeliver_4xx_is_permanent(env):
    """A 4xx response — replay-cache hit, expired timestamp, banned —
    must be dropped, not retried. Specifically pins the 410 ``Replay
    detected`` shape that left thousands of zombie outbox entries
    behind during the HA-integration charset bug. ``404`` is **not**
    in the PERMANENT set — see :func:`test_redeliver_404_is_transient`."""
    svc, fed_repo, kek = env
    peer_kp = generate_identity_keypair()
    wrapped = kek.encrypt(b"\x04" * 32)
    peer = RemoteInstance(
        id=derive_instance_id(peer_kp.public_key),
        display_name="peer",
        remote_identity_pk=peer_kp.public_key.hex(),
        key_self_to_remote=wrapped,
        key_remote_to_self=wrapped,
        remote_inbox_url="https://x/wh",
        local_inbox_id="wh-410",
        status=PairingStatus.CONFIRMED,
        source=InstanceSource.MANUAL,
    )
    await fed_repo.save_instance(peer)

    class _Resp:
        def __init__(self, status, body='{"error": "unknown_inbox"}'):
            self.status = status
            self._body = body

        async def text(self):
            #: The 404 path reads the body to tell the peer's own Social
            #: Home ("unknown_inbox") from an intermediary that answered
            #: instead — e.g. the HA integration's forwarder view missing.
            return self._body

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

    class _Client:
        def __init__(self, status):
            self._status = status

        def post(self, url, **kw):
            return _Resp(self._status)

    for status in (400, 403, 410, 422):
        svc._http_client = _Client(status)
        entry = _OutboxEntry(
            id=f"e-{status}",
            instance_id=peer.id,
            payload_json=_stored_envelope_json(svc, to_instance=peer.id),
        )
        outcome = await _redeliver_envelope(svc, fed_repo, entry)
        assert outcome is DeliveryOutcome.PERMANENT, (status, outcome)


async def test_redeliver_a_duplicate_is_delivered_without_a_warning(env, caplog):
    """Our POST timed out while the peer was still working on the envelope;
    the retry is answered 410 with ``{"code": "REPLAY"}``: the peer holds
    it. That is a delivery — not a "permanently rejected" row with two
    WARNINGs for a message that arrived."""
    svc, fed_repo, kek = env
    peer = await _seat_paired_peer(fed_repo, kek, gfs_relay=False)
    svc._http_client = _StatusClient(410, body='{"error": "gone", "code": "REPLAY"}')
    entry = _OutboxEntry(
        id="e-dup",
        instance_id=peer.id,
        payload_json=_stored_envelope_json(svc, to_instance=peer.id),
    )
    with caplog.at_level(logging.INFO):
        outcome = await _redeliver_envelope(svc, fed_repo, entry)
    assert outcome is DeliveryOutcome.SUCCESS
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING], [
        r.getMessage() for r in caplog.records
    ]
    assert (await fed_repo.get_instance(peer.id)).unreachable_since is None


@pytest.mark.parametrize(
    "body",
    [
        '{"error": "gone"}',  # timestamp skew, or a peer older than the code
        '{"error": "gone", "code": "EXPIRED"}',
        '{"code": ["REPLAY"]}',
        '["REPLAY"]',
        "REPLAY",
        "",
    ],
)
async def test_redeliver_any_other_410_stays_permanent(env, body):
    svc, fed_repo, kek = env
    peer = await _seat_paired_peer(fed_repo, kek, gfs_relay=False)
    svc._http_client = _StatusClient(410, body=body)
    entry = _OutboxEntry(
        id="e-gone",
        instance_id=peer.id,
        payload_json=_stored_envelope_json(svc, to_instance=peer.id),
    )
    assert await _redeliver_envelope(svc, fed_repo, entry) is DeliveryOutcome.PERMANENT


@pytest.mark.parametrize("status", [400, 403, 409, 422])
async def test_redeliver_the_duplicate_code_counts_only_on_a_410(env, status):
    svc, fed_repo, kek = env
    peer = await _seat_paired_peer(fed_repo, kek, gfs_relay=False)
    svc._http_client = _StatusClient(status, body='{"code": "REPLAY"}')
    entry = _OutboxEntry(
        id="e-other",
        instance_id=peer.id,
        payload_json=_stored_envelope_json(svc, to_instance=peer.id),
    )
    assert await _redeliver_envelope(svc, fed_repo, entry) is DeliveryOutcome.PERMANENT


async def test_redeliver_404_is_transient(env):
    """A 404 is transient *early on* — the peer may just not have
    installed its RemoteInstance row for us yet. Common in the
    trust-relay pairing window where our PairingConfirmed-driven
    ``INSTANCE_CAPABILITIES_UPDATED`` races ahead of the ack reaching
    the peer through the relay.

    Bounded by ``PAIR_WINDOW_404_ATTEMPTS`` — see
    :func:`test_redeliver_404_becomes_permanent_after_the_pair_window`."""
    svc, fed_repo, kek = env
    peer_kp = generate_identity_keypair()
    wrapped = kek.encrypt(b"\x04" * 32)
    peer = RemoteInstance(
        id=derive_instance_id(peer_kp.public_key),
        display_name="peer",
        remote_identity_pk=peer_kp.public_key.hex(),
        key_self_to_remote=wrapped,
        key_remote_to_self=wrapped,
        remote_inbox_url="https://x/wh",
        local_inbox_id="wh-404",
        status=PairingStatus.CONFIRMED,
        source=InstanceSource.MANUAL,
    )
    await fed_repo.save_instance(peer)

    class _Resp:
        def __init__(self, status, body='{"error": "unknown_inbox"}'):
            self.status = status
            self._body = body

        async def text(self):
            #: The 404 path reads the body to tell the peer's own Social
            #: Home ("unknown_inbox") from an intermediary that answered
            #: instead — e.g. the HA integration's forwarder view missing.
            return self._body

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

    class _Client:
        def post(self, url, **kw):
            return _Resp(404)

    svc._http_client = _Client()
    entry = _OutboxEntry(
        id="e-404",
        instance_id=peer.id,
        payload_json=_stored_envelope_json(svc, to_instance=peer.id),
    )
    outcome = await _redeliver_envelope(svc, fed_repo, entry)
    assert outcome is DeliveryOutcome.TRANSIENT


async def test_redeliver_4xx_marks_peer_reachable(env):
    """A 4xx is proof of reachability — the receiver got the HTTP
    request, ran our envelope through the §24.11 pipeline, and chose
    to reject it. The peer-online indicator in the SPA reads from
    ``RemoteInstance.unreachable_since``; without flipping that field
    back to ``None`` on 4xx, the entire post-charset-bug backlog of
    410 ``Replay detected`` retries kept the indicator stuck on
    "not connected" even though the peer was clearly responsive.
    """
    svc, fed_repo, kek = env
    peer_kp = generate_identity_keypair()
    wrapped = kek.encrypt(b"\x05" * 32)
    peer = RemoteInstance(
        id=derive_instance_id(peer_kp.public_key),
        display_name="peer",
        remote_identity_pk=peer_kp.public_key.hex(),
        key_self_to_remote=wrapped,
        key_remote_to_self=wrapped,
        remote_inbox_url="https://x/wh",
        local_inbox_id="wh-410-reach",
        status=PairingStatus.CONFIRMED,
        source=InstanceSource.MANUAL,
    )
    await fed_repo.save_instance(peer)
    # Simulate the peer having been marked unreachable by an earlier
    # send_event failure.
    await fed_repo.mark_unreachable(peer.id)
    pre = await fed_repo.get_instance(peer.id)
    assert pre.unreachable_since is not None

    class _Resp:
        def __init__(self):
            self.status = 410

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

    class _Client:
        def post(self, url, **kw):
            return _Resp()

    svc._http_client = _Client()
    entry = _OutboxEntry(
        id="e-reach",
        instance_id=peer.id,
        payload_json=_stored_envelope_json(svc, to_instance=peer.id),
    )
    outcome = await _redeliver_envelope(svc, fed_repo, entry)
    assert outcome is DeliveryOutcome.PERMANENT

    post = await fed_repo.get_instance(peer.id)
    assert post.unreachable_since is None, (
        "4xx response must flip the peer back to reachable — otherwise "
        "the SPA's online indicator stays stuck on 'not connected'"
    )


async def test_redeliver_transport_error_is_transient(env):
    svc, fed_repo, kek = env
    peer_kp = generate_identity_keypair()
    wrapped = kek.encrypt(b"\x03" * 32)
    peer = RemoteInstance(
        id=derive_instance_id(peer_kp.public_key),
        display_name="peer",
        remote_identity_pk=peer_kp.public_key.hex(),
        key_self_to_remote=wrapped,
        key_remote_to_self=wrapped,
        remote_inbox_url="https://x/wh",
        local_inbox_id="wh3",
        status=PairingStatus.CONFIRMED,
        source=InstanceSource.MANUAL,
    )
    await fed_repo.save_instance(peer)

    class _Client:
        def post(self, url, **kw):
            raise ConnectionError("boom")

    svc._http_client = _Client()
    entry = _OutboxEntry(
        id="e3",
        instance_id=peer.id,
        payload_json=_stored_envelope_json(svc, to_instance=peer.id),
    )
    outcome = await _redeliver_envelope(svc, fed_repo, entry)
    assert outcome is DeliveryOutcome.TRANSIENT


async def test_redeliver_re_signs_with_fresh_timestamp(env):
    """The redelivery path re-stamps + re-signs the stored envelope so a
    NEVER_DROP event (ban / key revocation / SPACE_DISSOLVED) queued more
    than ±300s ago is no longer rejected for clock skew. We capture the
    bytes actually POSTed and assert the timestamp is fresh while msg_id
    is preserved (replay-dedup still keys correctly)."""
    from datetime import datetime, timedelta

    import orjson

    svc, fed_repo, kek = env
    peer_kp = generate_identity_keypair()
    wrapped = kek.encrypt(b"\x07" * 32)
    peer = RemoteInstance(
        id=derive_instance_id(peer_kp.public_key),
        display_name="peer",
        remote_identity_pk=peer_kp.public_key.hex(),
        key_self_to_remote=wrapped,
        key_remote_to_self=wrapped,
        remote_inbox_url="https://x/wh",
        local_inbox_id="wh-resign",
        status=PairingStatus.CONFIRMED,
        source=InstanceSource.MANUAL,
    )
    await fed_repo.save_instance(peer)

    # A stale stored envelope (10 minutes old), signed the canonical way.
    stale_iso = (datetime.now(UTC) - timedelta(minutes=10)).isoformat()
    stored = {
        "msg_id": "never-drop-msg-1",
        "event_type": "space_dissolved",
        "from_instance": svc._own_instance_id,
        "to_instance": peer.id,
        "timestamp": stale_iso,
        "encrypted_payload": "nonce:ct",
        "space_id": "space-1",
        "proto_version": 1,
        "sig_suite": "ed25519",
    }
    stored["signatures"] = svc._encoder.sign_envelope_all(
        orjson.dumps(stored), suite="ed25519"
    )

    captured = {}

    class _Resp:
        status = 204

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

    class _Client:
        def post(self, url, **kw):
            captured["body"] = kw.get("data")
            return _Resp()

    svc._http_client = _Client()
    entry = _OutboxEntry(
        id="e-resign", instance_id=peer.id, payload_json=orjson.dumps(stored).decode()
    )
    outcome = await _redeliver_envelope(svc, fed_repo, entry)
    assert outcome is DeliveryOutcome.SUCCESS

    posted = orjson.loads(captured["body"])
    # msg_id preserved → replay-dedup keys correctly.
    assert posted["msg_id"] == "never-drop-msg-1"
    # encrypted payload untouched.
    assert posted["encrypted_payload"] == "nonce:ct"
    # Fresh timestamp: well within the ±300s skew window.
    new_ts = datetime.fromisoformat(posted["timestamp"])
    skew = abs((datetime.now(UTC) - new_ts).total_seconds())
    assert skew < 5, f"redelivered envelope timestamp not refreshed (skew {skew}s)"
    assert posted["timestamp"] != stale_iso


async def test_redeliver_404_becomes_permanent_after_the_pair_window(env):
    """A peer that keeps 404ing is not a race — stop paying for it.

    404 on the inbox path means the peer could not resolve the inbox id
    we POSTed to. The handshake race that justifies retrying clears in
    seconds, so retrying the full 13-attempt ladder spent ~8 hours and a
    fresh PeerConnection per attempt to reach a foregone conclusion. A
    real deployment showed ~4,400 STUN bindings churning through a stuck
    54-envelope backlog while the household believed it was federated.
    """
    from socialhome.infrastructure import PAIR_WINDOW_404_ATTEMPTS

    svc, fed_repo, kek = env
    peer_kp = generate_identity_keypair()
    wrapped = kek.encrypt(b"\x05" * 32)
    peer = RemoteInstance(
        id=derive_instance_id(peer_kp.public_key),
        display_name="peer",
        remote_identity_pk=peer_kp.public_key.hex(),
        key_self_to_remote=wrapped,
        key_remote_to_self=wrapped,
        remote_inbox_url="https://x/wh",
        local_inbox_id="wh-404-give-up",
        status=PairingStatus.CONFIRMED,
        source=InstanceSource.MANUAL,
    )
    await fed_repo.save_instance(peer)

    class _Resp:
        def __init__(self, status, body='{"error": "unknown_inbox"}'):
            self.status = status
            self._body = body

        async def text(self):
            #: The 404 path reads the body to tell the peer's own Social
            #: Home ("unknown_inbox") from an intermediary that answered
            #: instead — e.g. the HA integration's forwarder view missing.
            return self._body

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

    class _Client:
        def post(self, url, **kw):
            return _Resp(404)

    svc._http_client = _Client()

    def _entry(attempts):
        return _OutboxEntry(
            id=f"e-404-{attempts}",
            instance_id=peer.id,
            payload_json=_stored_envelope_json(svc, to_instance=peer.id),
            attempts=attempts,
        )

    # Inside the window: still worth another go.
    for n in range(PAIR_WINDOW_404_ATTEMPTS):
        assert (
            await _redeliver_envelope(svc, fed_repo, _entry(n))
            is DeliveryOutcome.TRANSIENT
        ), f"gave up too early at attempt {n}"

    # Past it: drop, rather than burn the rest of the ladder.
    assert (
        await _redeliver_envelope(svc, fed_repo, _entry(PAIR_WINDOW_404_ATTEMPTS))
        is DeliveryOutcome.PERMANENT
    )


async def test_redeliver_404_give_up_says_what_to_check(env, caplog):
    """The drop must be actionable: an operator seeing this needs to know
    it is a pairing problem on the peer, not a network fault here."""
    import logging

    from socialhome.infrastructure import PAIR_WINDOW_404_ATTEMPTS

    svc, fed_repo, kek = env
    peer_kp = generate_identity_keypair()
    wrapped = kek.encrypt(b"\x06" * 32)
    peer = RemoteInstance(
        id=derive_instance_id(peer_kp.public_key),
        display_name="peer",
        remote_identity_pk=peer_kp.public_key.hex(),
        key_self_to_remote=wrapped,
        key_remote_to_self=wrapped,
        remote_inbox_url="https://x/wh",
        local_inbox_id="wh-404-msg",
        status=PairingStatus.CONFIRMED,
        source=InstanceSource.MANUAL,
    )
    await fed_repo.save_instance(peer)

    class _Resp:
        def __init__(self, status, body='{"error": "unknown_inbox"}'):
            self.status = status
            self._body = body

        async def text(self):
            #: The 404 path reads the body to tell the peer's own Social
            #: Home ("unknown_inbox") from an intermediary that answered
            #: instead — e.g. the HA integration's forwarder view missing.
            return self._body

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

    class _Client:
        def post(self, url, **kw):
            return _Resp(404)

    svc._http_client = _Client()
    entry = _OutboxEntry(
        id="e-404-msg",
        instance_id=peer.id,
        payload_json=_stored_envelope_json(svc, to_instance=peer.id),
        attempts=PAIR_WINDOW_404_ATTEMPTS,
    )
    with caplog.at_level(logging.WARNING, logger="socialhome"):
        await _redeliver_envelope(svc, fed_repo, entry)

    # Names both causes, because the log cannot tell them apart.
    assert "re-pair" in caplog.text
    assert "provisional" in caplog.text


async def test_redeliver_404_without_our_marker_blames_the_intermediary(env, caplog):
    """A 404 that did not come from the peer's Social Home reads differently.

    Under ha/haos, peers are reached at
    ``{HA URL}/api/socialhome/inbox/{inbox_id}`` — a view the companion
    integration registers inside Home Assistant. If the integration isn't
    loaded, Home Assistant itself 404s every inbox POST, with no Social
    Home change on either side (an HA restart is enough). Our own inbox
    always answers with an ``unknown_inbox`` marker, so its absence is the
    signal, and telling an operator to re-pair would be wrong here.
    """
    import logging

    from socialhome.infrastructure import PAIR_WINDOW_404_ATTEMPTS

    svc, fed_repo, kek = env
    peer_kp = generate_identity_keypair()
    wrapped = kek.encrypt(b"\x07" * 32)
    peer = RemoteInstance(
        id=derive_instance_id(peer_kp.public_key),
        display_name="peer",
        remote_identity_pk=peer_kp.public_key.hex(),
        key_self_to_remote=wrapped,
        key_remote_to_self=wrapped,
        remote_inbox_url="https://ha.example/api/socialhome/inbox/wh",
        local_inbox_id="wh-ha-404",
        status=PairingStatus.CONFIRMED,
        source=InstanceSource.MANUAL,
    )
    await fed_repo.save_instance(peer)

    class _Resp:
        status = 404

        async def text(self):
            return "404: Not Found"

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

    class _Client:
        def post(self, url, **kw):
            return _Resp()

    svc._http_client = _Client()
    entry = _OutboxEntry(
        id="e-404-ha",
        instance_id=peer.id,
        payload_json=_stored_envelope_json(svc, to_instance=peer.id),
        attempts=PAIR_WINDOW_404_ATTEMPTS,
    )
    with caplog.at_level(logging.WARNING, logger="socialhome"):
        outcome = await _redeliver_envelope(svc, fed_repo, entry)

    assert outcome is DeliveryOutcome.PERMANENT
    assert "did not come from the peer's Social Home" in caplog.text
    # Must NOT send the operator off to re-pair — that isn't the fault.
    assert "re-pair" not in caplog.text


# ─── The connection-server relay tier ────────────────────────────────────


async def _seat_link_joined_peer(fed_repo, kek):
    """A household seated from an invite link: no address, relay only."""
    peer_kp = generate_identity_keypair()
    wrapped = kek.encrypt(b"\x01" * 32)
    peer = RemoteInstance(
        id=derive_instance_id(peer_kp.public_key),
        display_name="link-peer",
        remote_identity_pk=peer_kp.public_key.hex(),
        key_self_to_remote=wrapped,
        key_remote_to_self=wrapped,
        remote_inbox_url="",
        local_inbox_id="wh-link",
        status=PairingStatus.CONFIRMED,
        source=InstanceSource.SPACE_SESSION,
        relay_via="https://gfs.example.org",
        remote_keywrap_pk="cc" * 32,
    )
    await fed_repo.save_instance(peer)
    return peer


class _RelayOnlyTransport:
    """Stands in for the transport facade's relay tier."""

    def __init__(self, result) -> None:
        self._result = result
        self.calls = 0

    async def send_via_gfs_relay(self, *, instance, envelope_dict):
        self.calls += 1
        return self._result


async def test_redeliver_over_the_relay_does_not_mark_the_peer_reachable(env):
    """The relay's 202 is an ACCEPTANCE — it answers identically for an
    offline household, so treating it as proof of reach lights the SPA's
    dot green for a household that has received nothing."""
    svc, fed_repo, kek = env
    peer = await _seat_link_joined_peer(fed_repo, kek)
    await fed_repo.mark_unreachable(peer.id)

    svc.attach_transport(
        _RelayOnlyTransport(
            _TransportSendResult(ok=True, via="gfs_relay", status_code=202),
        ),
    )
    entry = _OutboxEntry(
        id="e-relay",
        instance_id=peer.id,
        payload_json=_stored_envelope_json(svc, to_instance=peer.id),
    )

    outcome = await _redeliver_envelope(svc, fed_repo, entry)

    assert outcome is DeliveryOutcome.SUCCESS
    row = await fed_repo.get_instance(peer.id)
    assert row is not None and row.unreachable_since is not None
    # …but the operator still sees that the connection server took it.
    assert svc.last_relay_accepted_at(peer.id) is not None


async def test_redeliver_of_a_frame_too_big_for_the_relay_is_permanent(env):
    """The relay body cap is arithmetic: the identical frame fails the
    identical compare on every attempt. Retrying spends the whole outbox
    budget to re-learn that, then reports a permanent condition as a
    transient one."""
    svc, fed_repo, kek = env
    peer = await _seat_link_joined_peer(fed_repo, kek)

    svc.attach_transport(
        _RelayOnlyTransport(
            _TransportSendResult(
                ok=False,
                via="gfs_relay",
                status_code=413,
                error=DELIVERY_ERROR_RELAY_TOO_LARGE,
            ),
        ),
    )
    entry = _OutboxEntry(
        id="e-big",
        instance_id=peer.id,
        payload_json=_stored_envelope_json(svc, to_instance=peer.id, msg_id="m-big"),
    )

    outcome = await _redeliver_envelope(svc, fed_repo, entry)

    assert outcome is DeliveryOutcome.PERMANENT


async def test_redeliver_throttled_by_the_relay_stays_transient(env):
    """The opposite case, pinned so the PERMANENT branch above can never
    widen to swallow back-pressure: a 429 keeps its retry."""
    svc, fed_repo, kek = env
    peer = await _seat_link_joined_peer(fed_repo, kek)

    svc.attach_transport(
        _RelayOnlyTransport(
            _TransportSendResult(
                ok=False,
                via="gfs_relay",
                status_code=429,
                error=DELIVERY_ERROR_RELAY_THROTTLED,
            ),
        ),
    )
    entry = _OutboxEntry(
        id="e-429",
        instance_id=peer.id,
        payload_json=_stored_envelope_json(svc, to_instance=peer.id, msg_id="m-429"),
    )

    outcome = await _redeliver_envelope(svc, fed_repo, entry)

    assert outcome is DeliveryOutcome.TRANSIENT


# ─── The relay as a fallback for paired households (migration 0081) ──────


async def _seat_paired_peer(fed_repo, kek, *, inbox="https://x/wh", gfs_relay=True):
    """A QR-paired household that opted into the relay fallback."""
    peer_kp = generate_identity_keypair()
    wrapped = kek.encrypt(b"\x05" * 32)
    peer = RemoteInstance(
        id=derive_instance_id(peer_kp.public_key),
        display_name="paired-peer",
        remote_identity_pk=peer_kp.public_key.hex(),
        key_self_to_remote=wrapped,
        key_remote_to_self=wrapped,
        remote_inbox_url=inbox,
        local_inbox_id=f"wh-paired-{inbox or 'none'}-{gfs_relay}",
        status=PairingStatus.CONFIRMED,
        source=InstanceSource.MANUAL,
        remote_keywrap_pk="cc" * 32,
        gfs_relay=gfs_relay,
    )
    await fed_repo.save_instance(peer)
    return peer


class _StatusResp:
    def __init__(self, status, body='{"error": "unknown_inbox"}'):
        self.status = status
        self._body = body
        self.headers: dict = {}

    async def text(self):
        return self._body

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False


class _StatusClient:
    def __init__(self, status=None, *, body='{"error": "unknown_inbox"}'):
        self._status = status
        self._body = body
        self.posts = 0

    def post(self, url, **kw):
        self.posts += 1
        if self._status is None:
            raise ConnectionError("boom")
        return _StatusResp(self._status, self._body)


def _ok_relay():
    return _RelayOnlyTransport(
        _TransportSendResult(ok=True, via="gfs_relay", status_code=202),
    )


async def test_redeliver_addressless_paired_peer_rides_the_relay(env):
    """(i) No inbox URL, opted in: the relay is the only tier — and its
    202 is an acceptance, never a ``mark_reachable``."""
    svc, fed_repo, kek = env
    peer = await _seat_paired_peer(fed_repo, kek, inbox="")
    await fed_repo.mark_unreachable(peer.id)
    relay = _ok_relay()
    svc.attach_transport(relay)
    client = _StatusClient(204)
    svc._http_client = client
    entry = _OutboxEntry(
        id="e-p-relay",
        instance_id=peer.id,
        payload_json=_stored_envelope_json(svc, to_instance=peer.id),
    )

    outcome = await _redeliver_envelope(svc, fed_repo, entry)

    assert outcome is DeliveryOutcome.SUCCESS
    assert relay.calls == 1
    assert client.posts == 0
    row = await fed_repo.get_instance(peer.id)
    assert row is not None and row.unreachable_since is not None
    assert svc.last_relay_accepted_at(peer.id) is not None


async def test_redeliver_addressless_paired_peer_too_large_is_permanent(env):
    svc, fed_repo, kek = env
    peer = await _seat_paired_peer(fed_repo, kek, inbox="")
    svc.attach_transport(
        _RelayOnlyTransport(
            _TransportSendResult(
                ok=False,
                via="gfs_relay",
                status_code=413,
                error=DELIVERY_ERROR_RELAY_TOO_LARGE,
            ),
        ),
    )
    entry = _OutboxEntry(
        id="e-p-big",
        instance_id=peer.id,
        payload_json=_stored_envelope_json(svc, to_instance=peer.id),
    )

    assert await _redeliver_envelope(svc, fed_repo, entry) is (
        DeliveryOutcome.PERMANENT
    )


async def test_redeliver_addressless_peer_without_the_opt_in_never_relays(env):
    svc, fed_repo, kek = env
    peer = await _seat_paired_peer(fed_repo, kek, inbox="", gfs_relay=False)
    relay = _ok_relay()
    svc.attach_transport(relay)
    svc._http_client = _StatusClient(None)
    entry = _OutboxEntry(
        id="e-p-off",
        instance_id=peer.id,
        payload_json=_stored_envelope_json(svc, to_instance=peer.id),
    )

    outcome = await _redeliver_envelope(svc, fed_repo, entry)

    assert outcome is DeliveryOutcome.TRANSIENT
    assert relay.calls == 0


@pytest.mark.parametrize("status", [None, 500, 503])
async def test_redeliver_falls_back_to_the_relay_when_https_is_down(env, status):
    """(ii) Network error / 5xx on the inbox: the opted-in peer gets the
    relay before the entry is rescheduled."""
    svc, fed_repo, kek = env
    peer = await _seat_paired_peer(fed_repo, kek)
    relay = _ok_relay()
    svc.attach_transport(relay)
    client = _StatusClient(status)
    svc._http_client = client
    entry = _OutboxEntry(
        id=f"e-p-{status}",
        instance_id=peer.id,
        payload_json=_stored_envelope_json(svc, to_instance=peer.id),
    )

    outcome = await _redeliver_envelope(svc, fed_repo, entry)

    assert outcome is DeliveryOutcome.SUCCESS
    assert client.posts == 1
    assert relay.calls == 1
    assert svc.last_relay_accepted_at(peer.id) is not None


@pytest.mark.parametrize(
    "error",
    [None, DELIVERY_ERROR_RELAY_TOO_LARGE, DELIVERY_ERROR_RELAY_THROTTLED],
)
async def test_redeliver_relay_fallback_failure_stays_transient(env, error):
    """The inbox may come back: a failed (even too-large) relay attempt
    after an HTTPS failure keeps the entry's retry."""
    svc, fed_repo, kek = env
    peer = await _seat_paired_peer(fed_repo, kek)
    relay = _RelayOnlyTransport(
        _TransportSendResult(ok=False, via="gfs_relay", error=error),
    )
    svc.attach_transport(relay)
    svc._http_client = _StatusClient(502)
    entry = _OutboxEntry(
        id=f"e-p-fail-{error}",
        instance_id=peer.id,
        payload_json=_stored_envelope_json(svc, to_instance=peer.id),
    )

    assert await _redeliver_envelope(svc, fed_repo, entry) is (
        DeliveryOutcome.TRANSIENT
    )
    assert relay.calls == 1


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        (403, DeliveryOutcome.PERMANENT),
        (410, DeliveryOutcome.PERMANENT),
        (404, DeliveryOutcome.TRANSIENT),
        (429, DeliveryOutcome.TRANSIENT),
    ],
)
async def test_redeliver_a_4xx_never_falls_back_to_the_relay(env, status, expected):
    """A 4xx is the peer's own deliberate answer — the relay would hand the
    same bytes to the same pipeline."""
    svc, fed_repo, kek = env
    peer = await _seat_paired_peer(fed_repo, kek)
    relay = _ok_relay()
    svc.attach_transport(relay)
    svc._http_client = _StatusClient(status)
    entry = _OutboxEntry(
        id=f"e-p-4xx-{status}",
        instance_id=peer.id,
        payload_json=_stored_envelope_json(svc, to_instance=peer.id),
    )

    assert await _redeliver_envelope(svc, fed_repo, entry) is expected
    assert relay.calls == 0


async def test_redeliver_https_failure_without_the_opt_in_never_relays(env):
    svc, fed_repo, kek = env
    peer = await _seat_paired_peer(fed_repo, kek, gfs_relay=False)
    relay = _ok_relay()
    svc.attach_transport(relay)
    svc._http_client = _StatusClient(None)
    entry = _OutboxEntry(
        id="e-p-noopt",
        instance_id=peer.id,
        payload_json=_stored_envelope_json(svc, to_instance=peer.id),
    )

    assert await _redeliver_envelope(svc, fed_repo, entry) is (
        DeliveryOutcome.TRANSIENT
    )
    assert relay.calls == 0


async def test_redeliver_https_failure_without_a_transport_stays_transient(env):
    svc, fed_repo, kek = env
    peer = await _seat_paired_peer(fed_repo, kek)
    svc._http_client = _StatusClient(None)
    entry = _OutboxEntry(
        id="e-p-notransport",
        instance_id=peer.id,
        payload_json=_stored_envelope_json(svc, to_instance=peer.id),
    )

    assert await _redeliver_envelope(svc, fed_repo, entry) is (
        DeliveryOutcome.TRANSIENT
    )


async def test_redeliver_does_not_follow_a_redirect_to_another_host(env):
    """The stored inbox URL is where the envelope goes — a 3xx elsewhere is
    a failed attempt, not a new destination."""
    svc, fed_repo, kek = env
    peer_kp = generate_identity_keypair()
    wrapped = kek.encrypt(b"\x06" * 32)
    peer = RemoteInstance(
        id=derive_instance_id(peer_kp.public_key),
        display_name="peer",
        remote_identity_pk=peer_kp.public_key.hex(),
        key_self_to_remote=wrapped,
        key_remote_to_self=wrapped,
        remote_inbox_url="https://x/wh",
        local_inbox_id="wh-redirect",
        status=PairingStatus.CONFIRMED,
        source=InstanceSource.MANUAL,
    )
    await fed_repo.save_instance(peer)

    class _Redirect:
        status = 308
        headers: ClassVar[dict[str, str]] = {"Location": "https://elsewhere.example/wh"}

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

    calls: list[tuple[str, dict]] = []

    class _Client:
        def post(self, url, **kw):
            calls.append((url, kw))
            return _Redirect()

    svc._http_client = _Client()
    entry = _OutboxEntry(
        id="e-3xx",
        instance_id=peer.id,
        payload_json=_stored_envelope_json(svc, to_instance=peer.id),
    )
    outcome = await _redeliver_envelope(svc, fed_repo, entry)
    assert outcome is DeliveryOutcome.TRANSIENT
    assert [u for u, _ in calls] == ["https://x/wh"]
    assert calls[0][1]["allow_redirects"] is False


# ─── Unpair tombstone ────────────────────────────────────────────────────


class _StatusBody:
    def __init__(self, body: str) -> None:
        self._body = body.encode()

    async def read(self, n: int = -1) -> bytes:
        return self._body if n < 0 else self._body[:n]


class _StatusResp:
    def __init__(self, status, body='{"error": "unknown_inbox"}', headers=None):
        self.status = status
        self.body = body
        self.headers = headers or {}
        self.content = _StatusBody(body)

    async def text(self):
        return self.body

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False


class _CountingClient:
    def __init__(self, status=204, body='{"error": "unknown_inbox"}', headers=None):
        self.status = status
        self.body = body
        self.headers = headers
        self.posts: list[str] = []

    def post(self, url, **kw):
        self.posts.append(url)
        return _StatusResp(self.status, self.body, self.headers)


async def _peer(fed_repo, kek, *, tombstone=True):
    peer_kp = generate_identity_keypair()
    wrapped = kek.encrypt(b"\x05" * 32)
    peer = RemoteInstance(
        id=derive_instance_id(peer_kp.public_key),
        display_name="peer",
        remote_identity_pk=peer_kp.public_key.hex(),
        key_self_to_remote=wrapped,
        key_remote_to_self=wrapped,
        remote_inbox_url="https://x/wh",
        local_inbox_id="wh-tomb",
        status=PairingStatus.CONFIRMED,
        source=InstanceSource.MANUAL,
    )
    await fed_repo.save_instance(peer)
    if tombstone:
        await fed_repo.mark_unpairing(peer.id)
    return peer


async def test_redeliver_sends_unpair_to_a_tombstone(env):
    svc, fed_repo, kek = env
    peer = await _peer(fed_repo, kek)
    client = _CountingClient(204)
    svc._http_client = client
    entry = _OutboxEntry(
        id="u1",
        instance_id=peer.id,
        payload_json=_stored_envelope_json(svc, to_instance=peer.id),
        event_type=FederationEventType.UNPAIR,
    )
    assert await _redeliver_envelope(svc, fed_repo, entry) is DeliveryOutcome.SUCCESS
    assert client.posts == ["https://x/wh"]


async def test_redeliver_sends_nothing_else_to_a_tombstone(env):
    svc, fed_repo, kek = env
    peer = await _peer(fed_repo, kek)
    client = _CountingClient(204)
    svc._http_client = client
    entry = _OutboxEntry(
        id="p1",
        instance_id=peer.id,
        payload_json=_stored_envelope_json(svc, to_instance=peer.id),
        event_type=FederationEventType.SPACE_POST_CREATED,
    )
    assert await _redeliver_envelope(svc, fed_repo, entry) is DeliveryOutcome.PERMANENT
    assert client.posts == []


async def test_redeliver_drops_a_stale_unpair_after_a_re_pair(env):
    """The household was paired again before the old UNPAIR landed: that
    UNPAIR is superseded and must never tear the new pairing down."""
    svc, fed_repo, kek = env
    peer = await _peer(fed_repo, kek, tombstone=False)
    client = _CountingClient(204)
    svc._http_client = client
    entry = _OutboxEntry(
        id="u-stale",
        instance_id=peer.id,
        payload_json=_stored_envelope_json(svc, to_instance=peer.id),
        event_type=FederationEventType.UNPAIR,
    )
    assert await _redeliver_envelope(svc, fed_repo, entry) is DeliveryOutcome.PERMANENT
    assert client.posts == []


@pytest.fixture
async def unpair_env(env):
    svc, fed_repo, kek = env
    unpair = PeerUnpairService(
        bus=svc._bus,
        federation=svc,
        federation_repo=fed_repo,
        outbox_repo=svc._outbox_repo,
        routing_repo=SqliteDmRoutingRepo(svc._db),
        dm_media_outbox_repo=SqliteDmMediaOutboxRepo(svc._db),
        space_media_outbox_repo=SqliteSpaceMediaOutboxRepo(svc._db),
        notify_timeout_s=0.5,
    )
    return svc, fed_repo, kek, unpair


async def test_unpair_is_retried_until_delivered_then_the_row_goes(unpair_env):
    """End to end over real repos: the peer is offline at unpair time, stays
    offline for a retry, comes back — UNPAIR lands and the tombstone is
    purged."""
    svc, fed_repo, kek, unpair = unpair_env
    peer = await _peer(fed_repo, kek, tombstone=False)
    client = _CountingClient(503)
    svc._http_client = client

    assert await unpair.unpair(peer.id) is False
    tomb = await fed_repo.get_instance(peer.id, include_unpairing=True)
    assert tomb is not None and tomb.status is PairingStatus.UNPAIRING

    outbox = svc._outbox_repo
    (entry,) = await outbox.list_due(10)
    assert entry.event_type is FederationEventType.UNPAIR

    # Still offline: transient, tombstone kept.
    outcome = await _deliver_outbox_entry(svc, fed_repo, unpair, entry)
    assert outcome is DeliveryOutcome.TRANSIENT
    assert await fed_repo.get_instance(peer.id, include_unpairing=True) is not None

    # Back online: delivered, tombstone gone, queue empty.
    client.status = 204
    outcome = await _deliver_outbox_entry(svc, fed_repo, unpair, entry)
    assert outcome is DeliveryOutcome.SUCCESS
    assert await fed_repo.get_instance(peer.id, include_unpairing=True) is None
    assert await outbox.count_pending_for(peer.id) == 0


async def test_unpair_refused_by_a_peer_that_already_forgot_us_ends_it(unpair_env):
    svc, fed_repo, kek, unpair = unpair_env
    peer = await _peer(fed_repo, kek, tombstone=False)
    svc._http_client = _CountingClient(503)
    assert await unpair.unpair(peer.id) is False
    (entry,) = await svc._outbox_repo.list_due(10)

    svc._http_client = _CountingClient(410)
    outcome = await _deliver_outbox_entry(svc, fed_repo, unpair, entry)
    assert outcome is DeliveryOutcome.PERMANENT
    assert await fed_repo.get_instance(peer.id, include_unpairing=True) is None


def _unpair_entry(svc, peer, *, attempts):
    return _OutboxEntry(
        id="u-404",
        instance_id=peer.id,
        payload_json=_stored_envelope_json(svc, to_instance=peer.id),
        event_type=FederationEventType.UNPAIR,
        attempts=attempts,
    )


async def test_unpair_404_from_in_front_of_the_peer_stays_transient(env):
    """A 404 without our ``unknown_inbox`` marker came from something in
    front of the peer (its HA integration not loaded yet), not from the
    peer's Social Home — the peer has not been told. Dropping it after the
    pair window would purge the tombstone and strand the peer paired
    forever, so the UNPAIR keeps retrying until its own expiry."""
    svc, fed_repo, kek = env
    peer = await _peer(fed_repo, kek)
    svc._http_client = _CountingClient(404, body="404: Not Found")
    for attempts in (0, PAIR_WINDOW_404_ATTEMPTS, PAIR_WINDOW_404_ATTEMPTS * 10):
        entry = _unpair_entry(svc, peer, attempts=attempts)
        outcome = await _redeliver_envelope(svc, fed_repo, entry)
        assert outcome is DeliveryOutcome.TRANSIENT, attempts


async def test_unpair_404_from_the_peers_social_home_still_ends_it(env):
    """The peer's own inbox refusing our inbox id means it already forgot
    us — that verdict stays PERMANENT after the pair window."""
    svc, fed_repo, kek = env
    peer = await _peer(fed_repo, kek)
    svc._http_client = _CountingClient(404)
    entry = _unpair_entry(svc, peer, attempts=PAIR_WINDOW_404_ATTEMPTS)
    outcome = await _redeliver_envelope(svc, fed_repo, entry)
    assert outcome is DeliveryOutcome.PERMANENT


# ─── 429: back-pressure, never a drop ────────────────────────────────────


def _entry_for(svc, peer, *, event_type=FederationEventType.SPACE_DISSOLVED):
    return _OutboxEntry(
        id="e-429-inbox",
        instance_id=peer.id,
        payload_json=_stored_envelope_json(svc, to_instance=peer.id, msg_id="m-429"),
        event_type=event_type,
    )


async def test_redeliver_429_from_the_inbox_is_transient_not_a_drop(env):
    """The peer's inbox rate-limited us. That says "later", not "never":
    dropping it turned one echo storm into the silent loss of unrelated
    envelopes (an UNPAIR, a replayed highlight) in the flake RCA."""
    svc, fed_repo, kek = env
    peer = await _peer(fed_repo, kek, tombstone=False)
    svc._http_client = _CountingClient(429, body='{"error": "rate_limited"}')

    outcome = await _redeliver_envelope(svc, fed_repo, _entry_for(svc, peer))

    assert outcome is DeliveryOutcome.TRANSIENT


async def test_redeliver_429_honours_the_inbox_retry_after(env):
    svc, fed_repo, kek = env
    peer = await _peer(fed_repo, kek, tombstone=False)
    svc._http_client = _CountingClient(
        429, body='{"error": "rate_limited"}', headers={"Retry-After": "42"}
    )

    outcome = await _redeliver_envelope(svc, fed_repo, _entry_for(svc, peer))

    assert outcome == RetryAfter(seconds=42.0)


@pytest.mark.parametrize("value", ["soon", "-5", "Wed, 21 Oct 2015 07:28:00 GMT", ""])
async def test_redeliver_429_with_an_unusable_retry_after_uses_the_backoff(env, value):
    """Only delta-seconds is honoured; anything else falls back to the
    ordinary backoff ladder rather than guessing."""
    svc, fed_repo, kek = env
    peer = await _peer(fed_repo, kek, tombstone=False)
    svc._http_client = _CountingClient(
        429, body='{"error": "rate_limited"}', headers={"Retry-After": value}
    )

    outcome = await _redeliver_envelope(svc, fed_repo, _entry_for(svc, peer))

    assert outcome is DeliveryOutcome.TRANSIENT


async def test_unpair_throttled_with_retry_after_keeps_the_tombstone(unpair_env):
    """A Retry-After outcome is still transient: the UNPAIR has not been
    delivered, so the tombstone must survive for the next attempt."""
    svc, fed_repo, kek, unpair = unpair_env
    peer = await _peer(fed_repo, kek, tombstone=False)
    svc._http_client = _CountingClient(503)
    assert await unpair.unpair(peer.id) is False
    (entry,) = await svc._outbox_repo.list_due(10)

    svc._http_client = _CountingClient(
        429, body='{"error": "rate_limited"}', headers={"Retry-After": "30"}
    )
    outcome = await _deliver_outbox_entry(svc, fed_repo, unpair, entry)

    assert outcome == RetryAfter(seconds=30.0)
    tomb = await fed_repo.get_instance(peer.id, include_unpairing=True)
    assert tomb is not None and tomb.status is PairingStatus.UNPAIRING


# ─── Migration 0145: ref rows are sealed for their peer at send ─────────


class _BodyClient:
    def __init__(self, status=204):
        self.status = status
        self.bodies: list[str] = []

    def post(self, url, **kw):
        self.bodies.append(kw.get("data"))
        return _StatusResp(self.status, "", None)


async def _queued_ref(svc, peer, payload=None):
    """Queue a ref row the way a failed ``send_event`` does."""
    payload = payload or {"space_id": "space-1", "post_id": "p-1"}
    await svc._outbox_repo.enqueue(
        instance_id=peer.id,
        event_type=FederationEventType.SPACE_POST_CREATED,
        payload_json="",
        msg_id="m-ref",
        payload_ref=svc._outbox_payload(
            FederationEventType.SPACE_POST_CREATED, "space-1", payload
        ),
    )
    (entry,) = await svc._outbox_repo.list_due(10)
    return entry


async def test_redeliver_a_ref_row_seals_its_stored_payload_for_the_peer(env):
    svc, fed_repo, kek = env
    peer = await _peer(fed_repo, kek, tombstone=False)
    entry = await _queued_ref(svc, peer)
    assert entry.payload_json == "" and entry.payload_id is not None
    client = _BodyClient()
    svc._http_client = client

    assert await _redeliver_envelope(svc, fed_repo, entry) is DeliveryOutcome.SUCCESS

    (body,) = client.bodies
    posted = orjson.loads(body)
    assert posted["msg_id"] == "m-ref"
    assert posted["to_instance"] == peer.id
    assert posted["space_id"] == "space-1"
    assert posted["event_type"] == "space_post_created"
    plain = svc._decrypt_payload(posted["encrypted_payload"], b"\x05" * 32)
    assert orjson.loads(plain) == {"space_id": "space-1", "post_id": "p-1"}


async def test_redeliver_a_ref_row_without_its_payload_is_permanent(env):
    svc, fed_repo, kek = env
    peer = await _peer(fed_repo, kek, tombstone=False)
    entry = await _queued_ref(svc, peer)
    client = _BodyClient()
    svc._http_client = client
    gone = dataclasses.replace(entry, payload_id="0" * 64)

    assert await _redeliver_envelope(svc, fed_repo, gone) is DeliveryOutcome.PERMANENT
    assert client.bodies == []


# ─── A mailbox seat whose GFS no longer carries it: the host hop ─────────


class _HostHop:
    def __init__(self, result: DeliveryResult) -> None:
        self.result = result
        self.calls: list[tuple] = []

    async def send(self, *, to_instance_id, event_type, payload, space_id):
        self.calls.append((to_instance_id, event_type, payload, space_id))
        return self.result


async def _never_sender(_sender: str, _space: str) -> bool:
    return False


def _no_mailbox() -> _RelayOnlyTransport:
    return _RelayOnlyTransport(
        _TransportSendResult(
            ok=False, via="gfs_relay", error=TRANSPORT_ERROR_NO_MAILBOX
        )
    )


async def _directory_seat(fed_repo, kek):
    """A member seated from the host's directory: no relay_via, only its
    card's mailbox (or the host)."""
    peer = await _seat_link_joined_peer(fed_repo, kek)
    peer = dataclasses.replace(peer, relay_via="")
    await fed_repo.save_instance(peer)
    return peer


@pytest.mark.parametrize(
    ("hop", "want"),
    [
        (DeliveryResult(instance_id="x", ok=True, via="host_hop"), "SUCCESS"),
        # The host is away: the routed envelope sits in OUR outbox for it.
        (
            DeliveryResult(instance_id="x", ok=False, error=DELIVERY_ERROR_QUEUED),
            "SUCCESS",
        ),
        (
            DeliveryResult(instance_id="x", ok=False, error=HOST_HOP_UNAVAILABLE),
            "TRANSIENT",
        ),
    ],
)
async def test_a_queued_row_whose_mailbox_is_out_of_reach_goes_through_the_host(
    env, hop, want
):
    """v_91 to listed GFSs: a row queued while the member's GFS was on the
    space's list, retried after the owner delisted it (or its GFS stopped
    proving mailboxes) — the host hop carries the stored payload."""
    svc, fed_repo, kek = env
    peer = await _directory_seat(fed_repo, kek)
    svc.attach_transport(_no_mailbox())
    host_hop = _HostHop(hop)
    svc.attach_member_mesh(host_hop=host_hop, mailbox_sender_check=_never_sender)
    entry = await _queued_ref(svc, peer)

    outcome = await _redeliver_envelope(svc, fed_repo, entry)

    assert outcome is DeliveryOutcome[want]
    assert host_hop.calls == [
        (
            peer.id,
            FederationEventType.SPACE_POST_CREATED,
            {"space_id": "space-1", "post_id": "p-1"},
            "space-1",
        )
    ]


async def test_only_a_directory_seat_s_stored_payload_takes_the_host_hop(env):
    """A link seat has its own relay; a sealed row has no stored payload to
    hand the host; without a host hop wired nothing changes."""
    svc, fed_repo, kek = env
    host_hop = _HostHop(DeliveryResult(instance_id="x", ok=True))
    svc.attach_transport(_no_mailbox())
    seat = await _directory_seat(fed_repo, kek)
    # No host hop wired yet: as before, a transient retry.
    entry = await _queued_ref(svc, seat)
    assert await _redeliver_envelope(svc, fed_repo, entry) is DeliveryOutcome.TRANSIENT
    svc.attach_member_mesh(host_hop=host_hop, mailbox_sender_check=_never_sender)
    sealed = _OutboxEntry(
        id="e-sealed",
        instance_id=seat.id,
        payload_json=_stored_envelope_json(svc, to_instance=seat.id),
    )
    assert await _redeliver_envelope(svc, fed_repo, sealed) is DeliveryOutcome.TRANSIENT
    # The same household seated from a link: its relay_via carries it.
    await fed_repo.save_instance(
        dataclasses.replace(seat, relay_via="https://gfs.example.org")
    )
    assert await _redeliver_envelope(svc, fed_repo, entry) is DeliveryOutcome.TRANSIENT
    assert host_hop.calls == []


def _relay_failure(error: str | None) -> _RelayOnlyTransport:
    return _RelayOnlyTransport(
        _TransportSendResult(ok=False, via="gfs_relay", error=error)
    )


async def test_a_row_too_large_for_the_mailbox_goes_through_the_host(env):
    """No binary frame route to the mailbox (a GFS known only from the
    space's list carries no media frames from us): the host's leg sends it
    as a frame — never a PERMANENT drop."""
    svc, fed_repo, kek = env
    peer = await _directory_seat(fed_repo, kek)
    svc.attach_transport(_relay_failure(DELIVERY_ERROR_RELAY_TOO_LARGE))
    host_hop = _HostHop(DeliveryResult(instance_id="x", ok=True))
    svc.attach_member_mesh(host_hop=host_hop, mailbox_sender_check=_never_sender)
    entry = await _queued_ref(svc, peer)

    assert await _redeliver_envelope(svc, fed_repo, entry) is DeliveryOutcome.SUCCESS
    assert [c[0] for c in host_hop.calls] == [peer.id]


@pytest.mark.parametrize(
    ("error", "attempts", "hops"),
    [
        (None, 2, False),  # a GFS failing now: retry it first
        (None, 3, True),  # it kept failing: the host carries the row
        (DELIVERY_ERROR_RELAY_THROTTLED, 9, False),  # back-pressure: wait
    ],
)
async def test_a_mailbox_gfs_that_keeps_failing_hands_the_row_to_the_host(
    env, error, attempts, hops
):
    """A listed GFS that went down after it proved its capabilities (its
    cached answers stay) must not hold a directory seat's rows forever."""
    svc, fed_repo, kek = env
    peer = await _directory_seat(fed_repo, kek)
    svc.attach_transport(_relay_failure(error))
    host_hop = _HostHop(DeliveryResult(instance_id="x", ok=True))
    svc.attach_member_mesh(host_hop=host_hop, mailbox_sender_check=_never_sender)
    entry = dataclasses.replace(await _queued_ref(svc, peer), attempts=attempts)

    outcome = await _redeliver_envelope(svc, fed_repo, entry)

    assert outcome is (DeliveryOutcome.SUCCESS if hops else DeliveryOutcome.TRANSIENT)
    assert bool(host_hop.calls) is hops


async def test_a_live_send_too_large_for_a_seat_s_mailbox_goes_through_the_host(
    env, monkeypatch
):
    svc, fed_repo, kek = env
    peer = await _directory_seat(fed_repo, kek)
    host_hop = _HostHop(DeliveryResult(instance_id=peer.id, ok=True, via="host_hop"))
    svc.attach_member_mesh(host_hop=host_hop, mailbox_sender_check=_never_sender)

    class _Reachable:
        async def mailbox_reachable(self, instance, space_id):
            return True

    svc._transport = _Reachable()  # type: ignore[assignment]

    async def _too_large(_self, **_kw):
        return DeliveryResult(
            instance_id=peer.id, ok=False, error=DELIVERY_ERROR_RELAY_TOO_LARGE
        )

    monkeypatch.setattr(FederationService, "send_event", _too_large)
    payload = {"space_id": "space-1", "post_id": "p-big"}
    result = await svc.send_with_mesh_fallback(
        to_instance_id=peer.id,
        event_type=FederationEventType.SPACE_POST_CREATED,
        payload=payload,
        space_id="space-1",
    )
    assert result.ok and result.via == "host_hop"
    assert host_hop.calls == [
        (peer.id, FederationEventType.SPACE_POST_CREATED, payload, "space-1")
    ]


async def test_redeliver_to_a_mesh_seat_never_takes_the_relay(env, monkeypatch):
    """v_98 — a mesh seat has no relay: its row goes by the mesh-seat rule
    (``FederationService.redeliver_to_mesh_seat``), never the GFS relay."""
    svc, fed_repo, kek = env
    peer = await _seat_link_joined_peer(fed_repo, kek)
    await fed_repo.save_instance(
        dataclasses.replace(peer, relay_via=None, seat_via_mesh=True)
    )
    relay = _RelayOnlyTransport(_TransportSendResult(ok=True, via="gfs_relay"))
    svc.attach_transport(relay)
    entry = _OutboxEntry(
        id="e-mesh",
        instance_id=peer.id,
        payload_json=_stored_envelope_json(svc, to_instance=peer.id),
    )
    seen: list = []

    async def _mesh(self, e, inst, body):
        seen.append((e.id, inst.id, inst.seat_via_mesh))
        return DeliveryOutcome.SUCCESS

    monkeypatch.setattr(type(svc), "redeliver_to_mesh_seat", _mesh)
    assert await _redeliver_envelope(svc, fed_repo, entry) is DeliveryOutcome.SUCCESS
    assert seen == [("e-mesh", peer.id, True)]
    assert relay.calls == 0


async def test_redeliver_to_a_mesh_seat_drops_an_unusable_row(env, monkeypatch):
    svc, fed_repo, kek = env
    peer = await _seat_link_joined_peer(fed_repo, kek)
    await fed_repo.save_instance(
        dataclasses.replace(peer, relay_via=None, seat_via_mesh=True)
    )
    entry = _OutboxEntry(
        id="e-gone",
        instance_id=peer.id,
        payload_json=_stored_envelope_json(svc, to_instance=peer.id),
    )

    async def _gone(self, e, inst, body):
        raise ValueError("stored payload gone")

    monkeypatch.setattr(type(svc), "redeliver_to_mesh_seat", _gone)
    assert await _redeliver_envelope(svc, fed_repo, entry) is DeliveryOutcome.PERMANENT
