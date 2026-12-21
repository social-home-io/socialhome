"""Tests for socialhome.federation.FederationService.

All tests use in-memory stubs — no network, no real disk.
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import inspect
import json
import logging
import os
import time
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from socialhome.crypto import (
    b64url_decode,
    b64url_encode,
    derive_instance_id,
    generate_identity_keypair,
    generate_x25519_keypair,
)
from socialhome.domain import federation_retention as fr
from socialhome.domain.events import (
    ConnectionReachable,
    PairingConfirmed,
    PeerUnpaired,
)
from socialhome.domain.federation import (
    DELIVERY_ERROR_DROPPED,
    DELIVERY_ERROR_HOST_HOP,
    DELIVERY_ERROR_MESH_DEFER_FULL,
    DELIVERY_ERROR_MESH_DEFERRED,
    DELIVERY_ERROR_QUEUED,
    DELIVERY_ERROR_RELAY_THROTTLED,
    DELIVERY_ERROR_RELAY_TOO_LARGE,
    DELIVERY_ERROR_ROUTE_COOLDOWN,
    DELIVERY_ERROR_SUPERSEDED,
    BroadcastResult,
    DeliveryResult,
    FederationEvent,
    FederationEventType,
    InstanceSource,
    PairingSession,
    PairingStatus,
    RemoteInstance,
)
from socialhome.domain.federation_capabilities import OURS, FederationCapability
from socialhome.domain.federation_retention import relayed_route_key
from socialhome.domain.media_chunking import (
    FRAME_OVERHEAD_BYTES,
    HTTPS_CHUNK_BYTES,
    ROUTED_CHUNK_BYTES,
    media_chunk_bytes,
)
from socialhome.domain.outbox import OutboxEntry
from socialhome.domain.space_item import LEGACY_TWIN_FIELD, SealedItem
from socialhome.federation import FederationService, routed_crypto
from socialhome.federation import federation_service as federation_service_mod
from socialhome.federation import media_framing as _mf
from socialhome.federation import reply_keys as reply_keys_mod
from socialhome.federation import routed_crypto as routed_crypto_mod
from socialhome.federation.encoder import FederationEncoder
from socialhome.federation.federation_service import (
    UNPAIR_SEND_RACE_S,
    sends_as_item,
)
from socialhome.federation.invite_bootstrap import RELAY_THROTTLE_COOLDOWN_S
from socialhome.federation.media_envelope import (
    build_media_envelope as _build_media_envelope,
)
from socialhome.federation.media_envelope import (
    encode_media_body as _encode_media_body,
)
from socialhome.federation.media_framing import (
    MEDIA_AEAD_SUITE_AESGCM_256,
    UnsupportedMediaAeadSuite,
)
from socialhome.federation.media_https_backoff import (
    MEDIA_HTTPS_DISABLE_S,
    MEDIA_HTTPS_STRIKES,
    MediaHttpsBackoff,
    MediaPostResult,
)
from socialhome.federation.relay_pacer import RelayPacer
from socialhome.federation.routed_envelope import SpaceRoutedHandler
from socialhome.federation.transport import (
    FederationTransport,
    _TransportSendResult,
)
from socialhome.federation.web_address import (
    WEB_RECEIPT_FIELD,
    check_web_receipt,
    web_receipt,
)
from socialhome.hardening import DEFAULT_JSON_MAX_BYTES
from socialhome.infrastructure.event_bus import EventBus
from socialhome.infrastructure.key_manager import KeyManager
from socialhome.json_text import dumps_str
from tests.http_fakes import StreamFromVerbs
from tests.pairing_fakes import SavesPendingMixin

# ─── Shared fixtures & stubs ──────────────────────────────────────────────

try:
    import nbjson as _json_lib

    def _dumps(obj):
        return _json_lib.dumps(obj).decode("utf-8")

    def _loads(s):
        return _json_lib.loads(s)
except ImportError:
    import json as _json_lib

    def _dumps(obj):
        return _json_lib.dumps(obj, separators=(",", ":"))

    def _loads(s):
        return _json_lib.loads(s)


class _MockHttp(StreamFromVerbs, MagicMock):
    """A ``MagicMock`` HTTP client whose ``stream("POST", url, ...)`` is its
    scripted ``post(url, ...)`` — the tests script and inspect ``post``."""


def _make_kek_manager() -> KeyManager:
    import os

    return KeyManager(os.urandom(32))


def _make_remote_instance(
    key_manager: KeyManager,
    *,
    own_kp=None,
    peer_kp=None,
    session_key: bytes | None = None,
) -> tuple[RemoteInstance, bytes]:
    """Return (RemoteInstance, raw_session_key) for use in tests."""
    import os

    if peer_kp is None:
        peer_kp = generate_identity_keypair()
    peer_id = derive_instance_id(peer_kp.public_key)
    if session_key is None:
        session_key = os.urandom(32)

    key_self_enc = key_manager.encrypt(session_key)
    key_remote_enc = key_manager.encrypt(session_key)

    inst = RemoteInstance(
        id=peer_id,
        display_name="peer-instance",
        remote_identity_pk=peer_kp.public_key.hex(),
        key_self_to_remote=key_self_enc,
        key_remote_to_self=key_remote_enc,
        remote_inbox_url="http://peer.example.com/fed/inbox",
        local_inbox_id="local-wh-id-abc",
        status=PairingStatus.CONFIRMED,
    )
    return inst, session_key


class InMemoryFederationRepo(SavesPendingMixin):
    """Minimal in-memory federation repo for tests."""

    def __init__(self):
        self._instances: dict[str, RemoteInstance] = {}
        self._pairings: dict[str, PairingSession] = {}
        self._replay: dict[str, str] = {}
        self._bans: set[tuple[str, str]] = set()
        self._space_members: set[tuple[str, str]] = set()
        self.reachable_calls: list[str] = []
        self.unreachable_calls: list[str] = []

    def add_space_member(self, space_id: str, instance_id: str) -> None:
        """Test helper — not part of AbstractFederationRepo."""
        self._space_members.add((space_id, instance_id))

    async def get_space_member_version(self, instance_id: str):
        """A mesh-only member's claimed version (test helper store)."""
        claim = getattr(self, "mesh_claims", {}).get(instance_id)
        return (claim, None) if claim is not None else None

    async def get_instance(
        self,
        instance_id: str,
        *,
        include_unpairing: bool = False,
    ) -> RemoteInstance | None:
        inst = self._instances.get(instance_id)
        if inst is None:
            return None
        if inst.status is PairingStatus.UNPAIRING and not include_unpairing:
            return None
        return inst

    async def get_instance_by_local_inbox_id(
        self,
        local_inbox_id: str,
        *,
        include_unpairing: bool = False,
    ) -> RemoteInstance | None:
        for inst in self._instances.values():
            if inst.local_inbox_id == local_inbox_id:
                if inst.status is PairingStatus.UNPAIRING and not include_unpairing:
                    return None
                return inst
        return None

    async def save_instance(self, inst: RemoteInstance) -> RemoteInstance:
        self._instances[inst.id] = inst
        return inst

    async def list_social_instances(self):
        # Mirrors the SQLite repo: a ``space_session`` row (invite-link
        # household) is CONFIRMED but not a social peer.
        return [
            i
            for i in await self.list_instances(status="confirmed")
            if i.source is not InstanceSource.SPACE_SESSION
        ]

    async def list_instances(
        self,
        *,
        source: str | None = None,
        status: str | None = None,
    ) -> list[RemoteInstance]:
        result = list(self._instances.values())
        if status is not None:
            result = [i for i in result if i.status.value == status]
        return result

    async def list_instances_in_space(
        self,
        space_id: str,
    ) -> list[RemoteInstance]:
        out: list[RemoteInstance] = []
        for inst in self._instances.values():
            if (space_id, inst.id) not in self._space_members:
                continue
            if inst.status.value != "confirmed":
                continue
            if (space_id, inst.id) in self._bans:
                continue
            out.append(inst)
        return out

    async def list_member_instance_ids(self, space_id: str) -> list[str]:
        # Mirrors the production query: every instance in
        # ``space_instances`` for this space minus bans, no filter on
        # ``remote_instances.status`` so a mesh-only member surfaces.
        out: list[str] = []
        for sid, iid in self._space_members:
            if sid != space_id:
                continue
            if (space_id, iid) in self._bans:
                continue
            out.append(iid)
        return sorted(out)

    async def delete_instance(self, instance_id: str) -> None:
        self._instances.pop(instance_id, None)

    async def mark_reachable(self, instance_id: str) -> None:
        self.reachable_calls.append(instance_id)

    async def mark_unreachable(self, instance_id: str) -> None:
        self.unreachable_calls.append(instance_id)

    async def update_inbox(self, instance_id: str, new_url: str) -> None:
        pass

    async def update_alias(self, instance_id: str, alias: str | None) -> None:
        raise NotImplementedError(
            "update_alias not implemented in InMemoryFederationRepo"
        )

    async def set_proto_version(self, instance_id: str, proto_version: int) -> None:
        if instance_id in self._instances:
            self._instances[instance_id] = dataclasses.replace(
                self._instances[instance_id], proto_version=proto_version
            )

    async def update_instance_home(
        self,
        instance_id: str,
        *,
        latitude: float | None,
        longitude: float | None,
    ) -> None:
        if instance_id in self._instances:
            lat_db = round(float(latitude), 4) if latitude is not None else None
            lon_db = round(float(longitude), 4) if longitude is not None else None
            self._instances[instance_id] = dataclasses.replace(
                self._instances[instance_id],
                home_lat=lat_db,
                home_lon=lon_db,
            )

    async def set_share_home(
        self,
        instance_id: str,
        *,
        value: bool,
    ) -> None:
        if instance_id in self._instances:
            self._instances[instance_id] = dataclasses.replace(
                self._instances[instance_id], share_home=value
            )

    async def cleanup_expired_pairings(self) -> int:
        return 0

    async def load_replay_cache(self, within_hours: int = 1) -> list[tuple[str, str]]:
        return list(self._replay.items())

    async def insert_replay_id(self, msg_id: str) -> None:
        self._replay[msg_id] = datetime.now(UTC).isoformat()

    async def prune_replay_cache(self, cutoff_iso: str) -> int:
        return 0

    async def create_pairing(self, session: PairingSession) -> None:
        self._pairings[session.token] = session

    async def get_pairing(self, token: str) -> PairingSession | None:
        return self._pairings.get(token)

    async def update_pairing(self, session: PairingSession) -> None:
        self._pairings[session.token] = session

    async def delete_pairing(self, token: str) -> None:
        self._pairings.pop(token, None)

    async def promote_pending_instance(self, inst, *, token=None):
        """Mirrors the SQLite repo: needs the session (when named) AND a
        still-pending row, else changes nothing."""
        row = self._instances.get(inst.id)
        if token is not None and token not in self._pairings:
            return False
        if row is None or row.status.value not in ("pending_sent", "pending_received"):
            return False
        if token is not None:
            self._pairings.pop(token)
        self._instances[inst.id] = inst
        return True

    def ban(self, space_id: str, instance_id: str) -> None:
        """Test helper: a ``space_instance_bans`` row (the one writer in
        production is ``SpaceRepo.ban_household``)."""
        self._bans.add((space_id, instance_id))

    async def is_instance_banned_from_space(
        self,
        space_id: str,
        instance_id: str,
    ) -> bool:
        return (space_id, instance_id) in self._bans

    async def get_local_identity(self) -> dict | None:
        return None


class InMemoryOutboxRepo:
    """Minimal in-memory outbox repo for tests."""

    def __init__(self):
        self.enqueued: list[dict] = []
        #: Migration 0145 — stored payloads by id (``OutboxPayload``).
        self.payloads: dict = {}
        #: ``(entry_id, next_attempt_at, attempts)`` per reschedule.
        self.rescheduled: list[tuple[str, str, int]] = []
        #: Multi payloads :meth:`ungroup_payload` took out of every group.
        self.ungrouped: set[str] = set()

    async def enqueue(
        self,
        *,
        instance_id: str,
        event_type: FederationEventType,
        payload_json: str,
        msg_id: str | None = None,
        authority_json: str | None = None,
        expires_at: str | None = None,
        supersede_key: str | None = None,
        payload_ref=None,
    ) -> str:
        entry_id = msg_id or str(uuid.uuid4())
        if supersede_key is not None:
            await self.drop_superseded(instance_id, supersede_key)
        if payload_ref is not None:
            self.payloads.setdefault(payload_ref.id, payload_ref)
        self.enqueued.append(
            {
                "id": entry_id,
                "instance_id": instance_id,
                "event_type": event_type,
                "payload_json": payload_json,
                "expires_at": expires_at,
                "supersede_key": supersede_key,
                "payload_id": payload_ref.id if payload_ref is not None else None,
            }
        )
        return entry_id

    async def enqueue_refs(
        self, *, instance_ids, event_type, supersede_key, payload_ref
    ) -> dict[str, str]:
        return {
            iid: await self.enqueue(
                instance_id=iid,
                event_type=event_type,
                payload_json="",
                supersede_key=supersede_key,
                payload_ref=payload_ref,
            )
            for iid in instance_ids
        }

    async def get_payload(self, payload_id: str):
        return self.payloads.get(payload_id)

    async def pending_targets_for_space(self, space_id, event_type, *, limit=100):
        """Newest stored payload first, with the households still holding a
        row of it (a test drops a row from ``enqueued`` to deliver it)."""
        held: dict[str, set[str]] = {}
        for e in self.enqueued:
            pid = e["payload_id"]
            stored = self.payloads.get(pid) if pid is not None else None
            if (
                stored is not None
                and stored.space_id == space_id
                and stored.event_type is event_type
            ):
                held.setdefault(pid, set()).add(e["instance_id"])
        return [
            (self.payloads[pid], frozenset(households))
            for pid, households in reversed(held.items())
        ][:limit]

    def entries(self) -> list[OutboxEntry]:
        """The queued rows as ``list_due`` would return them (test helper)."""
        return [
            OutboxEntry(
                id=e["id"],
                instance_id=e["instance_id"],
                event_type=e["event_type"],
                payload_json=e["payload_json"],
                status="pending",
                attempts=0,
                next_attempt_at="",
                created_at="",
                supersede_key=e["supersede_key"],
                payload_id=e["payload_id"],
                space_id=(
                    self.payloads[e["payload_id"]].space_id
                    if e["payload_id"] is not None
                    else None
                ),
                msg_id=(
                    self.payloads[e["payload_id"]].msg_id
                    if e["payload_id"] is not None
                    and e["payload_id"] not in self.ungrouped
                    else None
                ),
            )
            for e in self.enqueued
        ]

    async def ungroup_payload(self, payload_id: str) -> None:
        self.ungrouped.add(payload_id)

    async def drop_superseded(self, instance_id: str, supersede_key: str) -> int:
        before = len(self.enqueued)
        self.enqueued = [
            e
            for e in self.enqueued
            if not (
                e["instance_id"] == instance_id
                and e.get("supersede_key") == supersede_key
            )
        ]
        return before - len(self.enqueued)

    async def drop_pending_with_key_prefix(self, instance_id: str, prefix: str) -> int:
        before = len(self.enqueued)
        self.enqueued = [
            e
            for e in self.enqueued
            if not (
                e["instance_id"] == instance_id
                and (e.get("supersede_key") or "").startswith(prefix)
            )
        ]
        return before - len(self.enqueued)

    async def list_due(self, limit: int = 50, *, exclude=()):
        return []

    async def has_pending_row(self, instance_id: str) -> bool:
        """Every queued row counts as pending and unexpired here."""
        return any(e["instance_id"] == instance_id for e in self.enqueued)

    async def delete_pending_of_types(self, instance_id, event_types) -> int:
        before = len(self.enqueued)
        self.enqueued = [
            e
            for e in self.enqueued
            if not (e["instance_id"] == instance_id and e["event_type"] in event_types)
        ]
        return before - len(self.enqueued)

    async def mark_delivered(self, entry_id: str) -> None:
        pass

    async def mark_failed(self, entry_id: str) -> None:
        pass

    async def reschedule(
        self, entry_id: str, next_attempt_at: str, attempts: int
    ) -> None:
        self.rescheduled.append((entry_id, next_attempt_at, attempts))

    async def expire_past_retention(self, now_iso: str) -> int:
        return 0

    async def purge_terminal(self, cutoff_iso: str, *, limit: int = 5000) -> int:
        return 0

    async def count_pending_for(self, instance_id: str, *, except_types=()) -> int:
        return sum(
            1
            for e in self.enqueued
            if e["instance_id"] == instance_id
            and FederationEventType(e["event_type"]).value not in except_types
        )

    async def count_failed_for(self, instance_id: str) -> int:
        return 0

    async def evict_oldest_droppable(self, instance_id: str) -> bool:
        return False


def _make_service(
    *,
    federation_repo: InMemoryFederationRepo | None = None,
    outbox_repo: InMemoryOutboxRepo | None = None,
    key_manager: KeyManager | None = None,
    bus: EventBus | None = None,
    http_client=None,
) -> tuple[FederationService, object]:
    own_kp = generate_identity_keypair()
    own_id = derive_instance_id(own_kp.public_key)
    km = key_manager or _make_kek_manager()
    svc = FederationService(
        db=MagicMock(),
        federation_repo=federation_repo or InMemoryFederationRepo(),
        outbox_repo=outbox_repo or InMemoryOutboxRepo(),
        key_manager=km,
        bus=bus or EventBus(),
        own_instance_id=own_id,
        own_identity_seed=own_kp.private_key,
        own_identity_pk=own_kp.public_key,
        http_client=http_client,
    )
    return svc, own_kp


# ─── Crypto helpers ───────────────────────────────────────────────────────


def test_encrypt_decrypt_roundtrip():
    """Encrypt then decrypt returns the original plaintext."""
    import os

    svc, _ = _make_service()
    session_key = os.urandom(32)
    original = '{"hello": "world", "num": 42}'
    encrypted = svc._encrypt_payload(original, session_key)
    # Should contain nonce:ciphertext format
    assert ":" in encrypted
    decrypted = svc._decrypt_payload(encrypted, session_key)
    assert decrypted == original


def test_sign_verify_roundtrip():
    """Sign then verify with the same key succeeds."""
    svc, own_kp = _make_service()
    message = b"test envelope bytes"
    sig = svc._sign_envelope(message)
    assert svc._verify_signature(message, sig, own_kp.public_key)


def test_tampered_signature_rejected():
    """A modified signature fails verification."""
    svc, own_kp = _make_service()
    message = b"test envelope bytes"
    sig = svc._sign_envelope(message)
    # Corrupt the signature
    sig_bytes = b64url_decode(sig)
    corrupted = bytearray(sig_bytes)
    corrupted[0] ^= 0xFF
    bad_sig = b64url_encode(bytes(corrupted))
    assert not svc._verify_signature(message, bad_sig, own_kp.public_key)


def test_wrong_key_signature_rejected():
    """Verifying with a different public key fails."""
    svc, _ = _make_service()
    message = b"test envelope bytes"
    sig = svc._sign_envelope(message)
    other_kp = generate_identity_keypair()
    assert not svc._verify_signature(message, sig, other_kp.public_key)


# ─── note_replay_id ───────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_note_replay_id_is_check_and_insert():
    """Off-pipeline callers (the §D2b invite bootstrap) share the same
    replay cache + durable table, so a nonce can be spent exactly once."""
    fed_repo = InMemoryFederationRepo()
    svc, _ = _make_service(federation_repo=fed_repo)

    assert await svc.note_replay_id("invite-bootstrap:n1") is False
    assert await svc.note_replay_id("invite-bootstrap:n1") is True
    # Persisted, so a restart can't re-open the window.
    assert "invite-bootstrap:n1" in dict(await fed_repo.load_replay_cache())
    # A different id is unaffected.
    assert await svc.note_replay_id("invite-bootstrap:n2") is False


# ─── send_event ───────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_send_event_to_peer():
    """send_event: mock HTTP POST, verify envelope structure."""
    km = _make_kek_manager()
    fed_repo = InMemoryFederationRepo()
    outbox_repo = InMemoryOutboxRepo()
    peer_kp = generate_identity_keypair()

    inst, _session_key = _make_remote_instance(km, peer_kp=peer_kp)
    await fed_repo.save_instance(inst)

    # Mock HTTP client.
    mock_resp = AsyncMock()
    mock_resp.status_code = 200
    mock_resp.__aenter__ = AsyncMock(return_value=mock_resp)
    mock_resp.__aexit__ = AsyncMock(return_value=False)

    mock_post = MagicMock(return_value=mock_resp)
    mock_http = _MockHttp()
    mock_http.post = mock_post

    svc, _own_kp = _make_service(
        federation_repo=fed_repo,
        outbox_repo=outbox_repo,
        key_manager=km,
        http_client=mock_http,
    )

    result = await svc.send_event(
        to_instance_id=inst.id,
        event_type=FederationEventType.USER_UPDATED,
        payload={"user_id": "abc123", "display_name": "Alice"},
    )

    assert result.ok is True
    assert result.instance_id == inst.id
    assert inst.id in fed_repo.reachable_calls
    assert len(outbox_repo.enqueued) == 0

    # Verify envelope structure passed to HTTP.
    call_kwargs = mock_post.call_args
    assert call_kwargs is not None
    posted_json = (
        call_kwargs.kwargs.get("json") or call_kwargs.args[1]
        if len(call_kwargs.args) > 1
        else call_kwargs.kwargs["json"]
    )
    assert "msg_id" in posted_json
    assert "sig_suite" in posted_json
    assert "signatures" in posted_json
    assert "ed25519" in posted_json["signatures"]
    assert "encrypted_payload" in posted_json
    assert posted_json["from_instance"] == svc._own_instance_id
    assert posted_json["to_instance"] == inst.id
    # event_type is stored as a string on the wire
    assert posted_json["event_type"] == FederationEventType.USER_UPDATED.value
    # Never follow a peer's redirect blindly (see socialhome/peer_http.py).
    assert call_kwargs.kwargs["follow_redirects"] is False


@pytest.mark.asyncio
async def test_send_event_failure_enqueues_outbox():
    """On HTTP failure, send_event marks unreachable and enqueues to outbox."""
    from socialhome.domain.events import ConnectionUnreachable

    km = _make_kek_manager()
    fed_repo = InMemoryFederationRepo()
    outbox_repo = InMemoryOutboxRepo()
    peer_kp = generate_identity_keypair()

    inst, _session_key = _make_remote_instance(km, peer_kp=peer_kp)
    await fed_repo.save_instance(inst)

    # Simulate HTTP error.
    mock_http = _MockHttp()
    mock_http.post = MagicMock(side_effect=Exception("connection refused"))

    bus = EventBus()
    unreachable: list[str] = []

    async def _capture(e: ConnectionUnreachable) -> None:
        unreachable.append(e.instance_id)

    bus.subscribe(ConnectionUnreachable, _capture)

    svc, _ = _make_service(
        federation_repo=fed_repo,
        outbox_repo=outbox_repo,
        key_manager=km,
        http_client=mock_http,
        bus=bus,
    )

    result = await svc.send_event(
        to_instance_id=inst.id,
        event_type=FederationEventType.USER_UPDATED,
        payload={"user_id": "abc123"},
    )

    assert result.ok is False
    assert inst.id in fed_repo.unreachable_calls
    assert len(outbox_repo.enqueued) == 1
    assert outbox_repo.enqueued[0]["instance_id"] == inst.id
    # reachable → unreachable edge fired exactly once so the SPA flips red live
    assert unreachable == [inst.id]


def _failing_http() -> MagicMock:
    mock_http = _MockHttp()
    mock_http.post = MagicMock(side_effect=Exception("connection refused"))
    return mock_http


def _ok_http() -> MagicMock:
    mock_resp = AsyncMock()
    mock_resp.status_code = 200
    mock_resp.__aenter__ = AsyncMock(return_value=mock_resp)
    mock_resp.__aexit__ = AsyncMock(return_value=False)
    mock_http = _MockHttp()
    mock_http.post = MagicMock(return_value=mock_resp)
    return mock_http


async def _offline_peer_service(http) -> tuple[FederationService, object, Any]:
    km = _make_kek_manager()
    fed_repo = InMemoryFederationRepo()
    outbox_repo = InMemoryOutboxRepo()
    inst, _ = _make_remote_instance(km)
    await fed_repo.save_instance(inst)
    svc, _ = _make_service(
        federation_repo=fed_repo,
        outbox_repo=outbox_repo,
        key_manager=km,
        http_client=http,
    )
    return svc, outbox_repo, inst


@pytest.mark.asyncio
async def test_an_offline_peer_queues_one_location_per_person_and_space():
    """§4.4.7 latest-only: 30 moves of one person in one space while the
    peer is offline used to queue 30 envelopes (each delivered later, the
    oldest first, and each one a slot a DM could lose at the cap); now the
    peer gets one — the latest. A second person keeps their own row."""
    svc, outbox_repo, inst = await _offline_peer_service(_failing_http())
    for i in range(30):
        await svc.send_event(
            to_instance_id=inst.id,
            event_type=FederationEventType.SPACE_LOCATION_UPDATED,
            payload={"user_id": "u1", "lat": 1.0 + i / 1000, "lon": 2.0},
            space_id="s1",
        )
    await svc.send_event(
        to_instance_id=inst.id,
        event_type=FederationEventType.SPACE_LOCATION_UPDATED,
        payload={"user_id": "u2", "lat": 1.0, "lon": 2.0},
        space_id="s1",
    )
    assert len(outbox_repo.enqueued) == 2


@pytest.mark.asyncio
async def test_an_offline_peer_queues_one_online_status_per_person():
    """ONLINE → IDLE → OFFLINE → ONLINE … queued for an offline peer used
    to be one envelope per flip; only the last one says anything."""
    svc, outbox_repo, inst = await _offline_peer_service(_failing_http())
    flips = (
        FederationEventType.USER_ONLINE,
        FederationEventType.USER_IDLE,
        FederationEventType.USER_OFFLINE,
    ) * 10
    for event_type in flips:
        await svc.send_event(
            to_instance_id=inst.id,
            event_type=event_type,
            payload={"user_id": "u1"},
        )
    (row,) = outbox_repo.enqueued
    assert row["event_type"] is FederationEventType.USER_OFFLINE


@pytest.mark.asyncio
async def test_an_offline_member_gets_only_the_newest_sync_page():
    """Sync pages push: the pages pushed while a member household is offline
    leave ONE queued row per space — the newest page; an older page is
    never delivered after it."""
    svc, outbox_repo, inst = await _offline_peer_service(_failing_http())
    for n in range(3):
        await svc.send_event(
            to_instance_id=inst.id,
            event_type=FederationEventType.SPACE_SYNC_PAGE,
            payload={"page_sealed": {"epoch": 1, "payload": f"page-{n}"}},
            space_id="s1",
        )
    (row,) = outbox_repo.enqueued  # each newer page replaced the older row
    assert row["supersede_key"] == "sync-page:s1"


@pytest.mark.asyncio
async def test_an_outbox_key_queues_one_routed_reaction_per_person():
    """v_67: a routed reaction's reactor is sealed, so its sender names the
    latest-only key itself — local only, never on the wire."""
    svc, outbox_repo, inst = await _offline_peer_service(_failing_http())
    for emoji in ("👏", "🔥", None):
        await svc.send_event(
            to_instance_id=inst.id,
            event_type=FederationEventType.MOMENT_REACTION_ROUTED,
            payload={"moment_id": "m", "sealed": {"emoji": emoji}},
            outbox_key="moment-reaction:m:u1",
        )
    (row,) = outbox_repo.enqueued
    assert row["supersede_key"] == "moment-reaction:m:u1"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("event_type", "key", "payloads"),
    [
        (
            FederationEventType.INSTANCE_CAPABILITIES_UPDATED,
            "capabilities",
            [{"proto_version": OURS, "moment_look_hops": n} for n in (3, 5, 4)],
        ),
        (
            FederationEventType.INSTANCE_RESYNC_REQUEST,
            "resync:capabilities",
            [{"scope": "capabilities"}] * 3,
        ),
    ],
)
async def test_capabilities_and_their_resync_request_are_latest_only(
    event_type, key, payloads
):
    """Fable #3: the keys the capabilities sender and the startup resync
    use go through the supersede path — one queued row per peer, the newest,
    so an older look never lands after a newer one."""
    svc, outbox_repo, inst = await _offline_peer_service(_failing_http())
    for payload in payloads:
        await svc.send_event(
            to_instance_id=inst.id,
            event_type=event_type,
            payload=payload,
            outbox_key=key,
        )
    (row,) = outbox_repo.enqueued
    assert row["supersede_key"] == key
    assert row["event_type"] is event_type


@pytest.mark.asyncio
async def test_a_dm_queued_for_an_offline_peer_is_never_superseded():
    svc, outbox_repo, inst = await _offline_peer_service(_failing_http())
    for i in range(3):
        await svc.send_event(
            to_instance_id=inst.id,
            event_type=FederationEventType.DM_MESSAGE,
            payload={"user_id": "u1", "text": str(i)},
        )
    assert len(outbox_repo.enqueued) == 3
    assert {r["supersede_key"] for r in outbox_repo.enqueued} == {None}


@pytest.mark.asyncio
async def test_a_delivered_state_drops_the_older_queued_one():
    """A newer location delivered directly must not be overwritten later
    by the older one still waiting in the outbox."""
    svc, outbox_repo, inst = await _offline_peer_service(_failing_http())
    await svc.send_event(
        to_instance_id=inst.id,
        event_type=FederationEventType.SPACE_LOCATION_UPDATED,
        payload={"user_id": "u1", "lat": 1.0, "lon": 2.0},
        space_id="s1",
    )
    assert len(outbox_repo.enqueued) == 1
    svc._http_client = _ok_http()
    result = await svc.send_event(
        to_instance_id=inst.id,
        event_type=FederationEventType.SPACE_LOCATION_UPDATED,
        payload={"user_id": "u1", "lat": 1.5, "lon": 2.0},
        space_id="s1",
    )
    assert result.ok is True
    assert outbox_repo.enqueued == []


class _GatedHttp(StreamFromVerbs):
    """An HTTP client whose POSTs complete in the order the test releases
    them — each with the status (or failure) it was given."""

    def __init__(self) -> None:
        self.gates: list[tuple[asyncio.Event, list]] = []

    def post(self, url, **kwargs):
        gate = asyncio.Event()
        outcome: list = []
        self.gates.append((gate, outcome))

        class _Ctx:
            async def __aenter__(self_inner):
                await gate.wait()
                if outcome[0] is None:
                    raise OSError("connection refused")
                resp = MagicMock()
                resp.status_code = outcome[0]
                return resp

            async def __aexit__(self_inner, *exc):
                return False

        return _Ctx()

    async def release(self, index: int, status: int | None) -> None:
        gate, outcome = self.gates[index]
        outcome.append(status)
        gate.set()
        for _ in range(20):
            await asyncio.sleep(0)


def _location(lat: float) -> dict:
    return {
        "to_instance_id": None,
        "event_type": FederationEventType.SPACE_LOCATION_UPDATED,
        "payload": {"user_id": "u1", "lat": lat, "lon": 2.0},
        "space_id": "s1",
    }


async def _start_two_sends(svc, inst, http):
    older = asyncio.create_task(
        svc.send_event(**{**_location(1.0), "to_instance_id": inst.id})
    )
    for _ in range(20):
        await asyncio.sleep(0)
    newer = asyncio.create_task(
        svc.send_event(**{**_location(2.0), "to_instance_id": inst.id})
    )
    for _ in range(20):
        await asyncio.sleep(0)
    assert len(http.gates) == 2
    return older, newer


@pytest.mark.asyncio
async def test_an_older_state_delivered_late_never_drops_the_newer_queued_one():
    """Two sends of one person's pin in flight: the newer fails (queued),
    then the older one lands. The queued newer state must survive."""
    http = _GatedHttp()
    svc, outbox_repo, inst = await _offline_peer_service(http)
    older, newer = await _start_two_sends(svc, inst, http)
    await http.release(1, None)
    await newer
    await http.release(0, 200)
    await older
    (row,) = outbox_repo.enqueued
    assert row["supersede_key"] == "location:s1:u1"


@pytest.mark.asyncio
async def test_an_older_state_failing_late_is_not_queued_over_the_newer():
    """The newer one is delivered; the older one fails afterwards. Queued,
    it would land later and move the pin back."""
    http = _GatedHttp()
    svc, outbox_repo, inst = await _offline_peer_service(http)
    older, newer = await _start_two_sends(svc, inst, http)
    await http.release(1, 200)
    assert (await newer).ok is True
    await http.release(0, None)
    result = await older
    assert result.ok is False
    assert result.error == DELIVERY_ERROR_SUPERSEDED
    assert outbox_repo.enqueued == []


@pytest.mark.asyncio
async def test_a_superseded_send_is_not_a_terminal_failure():
    result = BroadcastResult(
        attempted=1,
        succeeded=0,
        failed=1,
        results=(
            DeliveryResult(instance_id="p", ok=False, error=DELIVERY_ERROR_SUPERSEDED),
        ),
    )
    assert result.terminal_failures == ()


@pytest.mark.asyncio
async def test_queue_event_seals_for_a_tombstone_and_only_queues():
    """``queue_event`` is how an unpair reaches a peer that was offline: it
    must work on an ``unpairing`` row (which ``send_event`` refuses), make
    no delivery attempt, and carry the caller's retry deadline."""
    km = _make_kek_manager()
    fed_repo = InMemoryFederationRepo()
    outbox_repo = InMemoryOutboxRepo()
    inst, session_key = _make_remote_instance(km)
    await fed_repo.save_instance(
        dataclasses.replace(inst, status=PairingStatus.UNPAIRING)
    )
    mock_http = _MockHttp()
    mock_http.post = MagicMock(side_effect=AssertionError("no delivery attempt"))
    svc, _own_kp = _make_service(
        federation_repo=fed_repo,
        outbox_repo=outbox_repo,
        key_manager=km,
        http_client=mock_http,
    )

    sent = await svc.send_event(
        to_instance_id=inst.id,
        event_type=FederationEventType.UNPAIR,
        payload={},
    )
    assert sent.ok is False and sent.error == "unknown_instance"
    assert outbox_repo.enqueued == []

    msg_id = await svc.queue_event(
        to_instance_id=inst.id,
        event_type=FederationEventType.UNPAIR,
        payload={},
        expires_at="2030-01-01T00:00:00+00:00",
    )
    (row,) = outbox_repo.enqueued
    assert row["id"] == msg_id
    assert row["event_type"] is FederationEventType.UNPAIR
    assert row["expires_at"] == "2030-01-01T00:00:00+00:00"
    envelope = json.loads(row["payload_json"])
    assert envelope["event_type"] == "unpair"
    assert envelope["to_instance"] == inst.id
    assert (
        json.loads(
            svc._encoder.decrypt_payload(envelope["encrypted_payload"], session_key)
        )
        == {}
    )


async def test_send_event_to_a_tombstone_is_info_and_to_a_stranger_warning(caplog):
    """A send racing our own unpair of a household (its tombstone holds the
    queued UNPAIR) is expected: refused, at INFO. Only a household we never
    knew is the WARNING-worthy ``unknown instance`` (federation demo,
    ``unpair-offline``)."""
    km = _make_kek_manager()
    fed_repo = InMemoryFederationRepo()
    inst, _ = _make_remote_instance(km)
    await fed_repo.save_instance(
        dataclasses.replace(inst, status=PairingStatus.UNPAIRING)
    )
    svc, _ = _make_service(federation_repo=fed_repo, key_manager=km)
    with caplog.at_level(logging.INFO, logger="socialhome.federation"):
        tomb = await svc.send_event(
            to_instance_id=inst.id,
            event_type=FederationEventType.SPACE_SYNC_BEGIN,
            payload={},
        )
        stranger = await svc.send_event(
            to_instance_id="never-paired",
            event_type=FederationEventType.SPACE_SYNC_BEGIN,
            payload={},
        )
    assert tomb.error == stranger.error == "unknown_instance"
    sends = [r for r in caplog.records if r.getMessage().startswith("send_event:")]
    [about_tomb] = [r for r in sends if inst.id in r.getMessage()]
    [about_stranger] = [r for r in sends if "never-paired" in r.getMessage()]
    assert about_tomb.levelno == logging.INFO
    assert "unpaired" in about_tomb.getMessage()
    assert about_stranger.levelno == logging.WARNING
    assert "unknown instance" in about_stranger.getMessage()


async def test_send_event_racing_a_peer_initiated_unpair_is_info(caplog):
    """The peer unpaired US: its row is gone outright (no tombstone on this
    side), and a sync BEGIN already queued for it finds nothing. Within
    ``UNPAIR_SEND_RACE_S`` of the ``PeerUnpaired`` that is expected (INFO);
    after it, the same send is a WARNING again."""
    bus = EventBus()
    svc, _ = _make_service(bus=bus)
    await bus.publish(PeerUnpaired(instance_id="ex-peer"))
    with caplog.at_level(logging.INFO, logger="socialhome.federation"):
        await svc.send_event(
            to_instance_id="ex-peer",
            event_type=FederationEventType.SPACE_SYNC_BEGIN,
            payload={},
        )
        with patch(
            "socialhome.federation.federation_service.time.monotonic",
            return_value=time.monotonic() + UNPAIR_SEND_RACE_S + 1,
        ):
            await svc.send_event(
                to_instance_id="ex-peer",
                event_type=FederationEventType.SPACE_SYNC_BEGIN,
                payload={},
            )
    levels = [
        r.levelno for r in caplog.records if r.getMessage().startswith("send_event:")
    ]
    assert levels == [logging.INFO, logging.WARNING]


async def test_queue_event_for_unknown_instance_queues_nothing():
    outbox_repo = InMemoryOutboxRepo()
    svc, _ = _make_service(outbox_repo=outbox_repo)
    assert (
        await svc.queue_event(
            to_instance_id="nope",
            event_type=FederationEventType.UNPAIR,
            payload={},
        )
        is None
    )
    assert outbox_repo.enqueued == []


async def test_queue_event_with_unreadable_session_key_queues_nothing():
    km = _make_kek_manager()
    fed_repo = InMemoryFederationRepo()
    outbox_repo = InMemoryOutboxRepo()
    inst, _ = _make_remote_instance(km)
    await fed_repo.save_instance(dataclasses.replace(inst, key_self_to_remote="junk"))
    svc, _ = _make_service(
        federation_repo=fed_repo, outbox_repo=outbox_repo, key_manager=km
    )
    assert (
        await svc.queue_event(
            to_instance_id=inst.id,
            event_type=FederationEventType.UNPAIR,
            payload={},
        )
        is None
    )
    assert outbox_repo.enqueued == []


@pytest.mark.asyncio
async def test_send_event_failure_when_already_unreachable_no_duplicate_event():
    """A repeat failure against an already-unreachable peer re-marks it but
    does NOT re-publish ConnectionUnreachable (edge-triggered, no noise)."""
    from dataclasses import replace

    from socialhome.domain.events import ConnectionUnreachable

    km = _make_kek_manager()
    fed_repo = InMemoryFederationRepo()
    outbox_repo = InMemoryOutboxRepo()
    inst, _ = _make_remote_instance(km, peer_kp=generate_identity_keypair())
    # Already unreachable → no edge transition on this failure.
    await fed_repo.save_instance(replace(inst, unreachable_since="2026-05-01"))

    mock_http = _MockHttp()
    mock_http.post = MagicMock(side_effect=Exception("still down"))

    bus = EventBus()
    fired: list[str] = []

    async def _capture(e: ConnectionUnreachable) -> None:
        fired.append(e.instance_id)

    bus.subscribe(ConnectionUnreachable, _capture)

    svc, _ = _make_service(
        federation_repo=fed_repo,
        outbox_repo=outbox_repo,
        key_manager=km,
        http_client=mock_http,
        bus=bus,
    )

    result = await svc.send_event(
        to_instance_id=inst.id,
        event_type=FederationEventType.USER_UPDATED,
        payload={"user_id": "abc123"},
    )

    assert result.ok is False
    assert inst.id in fed_repo.unreachable_calls
    assert fired == []  # no duplicate edge event


@pytest.mark.asyncio
async def test_send_event_prefers_attached_transport():
    """When a FederationTransport facade is attached, send_event delegates to it.

    The inbox HTTP client is wired to raise — if send_event is
    routing through the legacy inline path it would surface an
    exception or enqueue to outbox. Instead, the facade's fake
    returns ok=True and ok bubbles up.
    """
    from socialhome.federation.transport import _TransportSendResult

    km = _make_kek_manager()
    fed_repo = InMemoryFederationRepo()
    outbox_repo = InMemoryOutboxRepo()
    peer_kp = generate_identity_keypair()
    inst, _ = _make_remote_instance(km, peer_kp=peer_kp)
    await fed_repo.save_instance(inst)

    # Legacy HTTP path would raise if consulted.
    failing_http = _MockHttp()
    failing_http.post = MagicMock(side_effect=Exception("must-not-be-called"))

    svc, _ = _make_service(
        federation_repo=fed_repo,
        outbox_repo=outbox_repo,
        key_manager=km,
        http_client=failing_http,
    )

    class _FakeTransport:
        def __init__(self):
            self.calls = []

        async def send(self, *, instance, envelope_dict):
            self.calls.append((instance.id, envelope_dict["event_type"]))
            return _TransportSendResult(ok=True, via="rtc", status_code=None)

    fake = _FakeTransport()
    svc.attach_transport(fake)

    result = await svc.send_event(
        to_instance_id=inst.id,
        event_type=FederationEventType.USER_UPDATED,
        payload={"user_id": "abc"},
    )

    assert result.ok is True
    assert fake.calls and fake.calls[0][0] == inst.id
    # Outbox was not touched; legacy HTTP client was not invoked.
    assert outbox_repo.enqueued == []
    failing_http.post.assert_not_called()


async def test_close_rtc_peer_closes_through_the_attached_transport():
    """The unpair purge closes the ex-peer's PeerConnection via the
    transport; without one attached it is a no-op."""
    svc, _ = _make_service()
    await svc.close_rtc_peer("peer-x")  # no transport: nothing to close

    closed: list[str] = []

    class _FakeTransport:
        async def close_peer(self, instance_id):
            closed.append(instance_id)

    svc.attach_transport(_FakeTransport())
    await svc.close_rtc_peer("peer-x")

    assert closed == ["peer-x"]


# ─── Inbound inbox ──────────────────────────────────────────────────────


def _make_valid_envelope(
    *,
    svc: FederationService,
    peer_kp,
    session_key: bytes,
    km: KeyManager,
    peer_inst: RemoteInstance,
    space_id: str | None = None,
    timestamp: str | None = None,
    msg_id: str | None = None,
    payload: dict | None = None,
) -> bytes:
    """Produce a valid raw JSON envelope bytes that the inbound pipeline will accept."""
    if timestamp is None:
        timestamp = datetime.now(UTC).isoformat()
    if msg_id is None:
        msg_id = str(uuid.uuid4())
    if payload is None:
        payload = {"data": "test"}

    # Encrypt payload with session key.
    from socialhome.federation.federation_service import _dumps

    payload_json = _dumps(payload)
    import os

    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    nonce = os.urandom(12)
    ct = AESGCM(session_key).encrypt(nonce, payload_json.encode(), None)
    encrypted_payload = b64url_encode(nonce) + ":" + b64url_encode(ct)

    from_instance = derive_instance_id(peer_kp.public_key)
    to_instance = svc._own_instance_id

    envelope_dict: dict = {
        "msg_id": msg_id,
        "event_type": FederationEventType.USER_UPDATED,
        "from_instance": from_instance,
        "to_instance": to_instance,
        "timestamp": timestamp,
        "encrypted_payload": encrypted_payload,
        "space_id": space_id,
        "proto_version": 1,
        "sig_suite": "ed25519",
    }

    from socialhome.crypto import sign_ed25519

    envelope_bytes = _dumps(envelope_dict).encode("utf-8")
    sig = sign_ed25519(peer_kp.private_key, envelope_bytes)
    envelope_dict["signatures"] = {"ed25519": b64url_encode(sig)}

    return _dumps(envelope_dict).encode("utf-8")


@pytest.mark.asyncio
async def test_inbound_inbox_validation():
    """A well-formed signed envelope is validated successfully."""
    km = _make_kek_manager()
    fed_repo = InMemoryFederationRepo()
    peer_kp = generate_identity_keypair()

    import os

    session_key = os.urandom(32)
    inst, _ = _make_remote_instance(km, peer_kp=peer_kp, session_key=session_key)
    await fed_repo.save_instance(inst)

    svc, _own_kp = _make_service(federation_repo=fed_repo, key_manager=km)

    raw_body = _make_valid_envelope(
        svc=svc,
        peer_kp=peer_kp,
        session_key=session_key,
        km=km,
        peer_inst=inst,
    )

    result = await svc.handle_inbound_envelope(
        inbox_id=inst.local_inbox_id,
        raw_body=raw_body,
    )
    assert result == {"status": "ok"}


async def _slow_inbox_setup(monkeypatch, *, handler_s: float, threshold_s: float):
    km = _make_kek_manager()
    fed_repo = InMemoryFederationRepo()
    peer_kp = generate_identity_keypair()
    session_key = os.urandom(32)
    inst, _ = _make_remote_instance(km, peer_kp=peer_kp, session_key=session_key)
    await fed_repo.save_instance(inst)
    svc, _ = _make_service(federation_repo=fed_repo, key_manager=km)
    monkeypatch.setattr(federation_service_mod, "INBOX_SLOW_WARN_S", threshold_s)

    async def _handler(_event) -> None:
        await asyncio.sleep(handler_s)

    svc._event_registry.register(FederationEventType.USER_UPDATED, _handler)
    raw_body = _make_valid_envelope(
        svc=svc,
        peer_kp=peer_kp,
        session_key=session_key,
        km=km,
        peer_inst=inst,
        payload={"display_name": "secret-content-xyz"},
    )
    return svc, inst, raw_body


@pytest.mark.asyncio
async def test_a_slow_inbox_request_is_a_warning_naming_its_type_and_time(
    monkeypatch, caplog
):
    """F5: an inbox request that outlasts the threshold is logged at WARNING
    with its event type, sender and how long validation and the handlers
    took — never its content or the inbox id."""
    svc, inst, raw_body = await _slow_inbox_setup(
        monkeypatch, handler_s=0.05, threshold_s=0.01
    )
    with caplog.at_level(logging.WARNING):
        await svc.handle_inbound_envelope(
            inbox_id=inst.local_inbox_id, raw_body=raw_body
        )
    slow = [r for r in caplog.records if "slow inbox" in r.getMessage()]
    assert len(slow) == 1
    assert slow[0].levelno == logging.WARNING
    text = slow[0].getMessage()
    assert "user_updated" in text
    assert inst.id in text
    assert "handlers" in text
    assert "secret-content-xyz" not in text
    assert inst.local_inbox_id not in text


@pytest.mark.asyncio
async def test_a_fast_inbox_request_logs_nothing(monkeypatch, caplog):
    svc, inst, raw_body = await _slow_inbox_setup(
        monkeypatch, handler_s=0.0, threshold_s=5.0
    )
    with caplog.at_level(logging.WARNING):
        await svc.handle_inbound_envelope(
            inbox_id=inst.local_inbox_id, raw_body=raw_body
        )
    assert not [r for r in caplog.records if "slow inbox" in r.getMessage()]


@pytest.mark.asyncio
async def test_a_slow_refused_inbox_request_is_logged_too(monkeypatch, caplog):
    """A request refused after a slow wait still names what was slow."""
    svc, inst, raw_body = await _slow_inbox_setup(
        monkeypatch, handler_s=0.0, threshold_s=0.0
    )
    await svc.handle_inbound_envelope(inbox_id=inst.local_inbox_id, raw_body=raw_body)
    caplog.clear()
    with caplog.at_level(logging.WARNING), pytest.raises(ValueError):
        await svc.handle_inbound_envelope(
            inbox_id=inst.local_inbox_id, raw_body=raw_body
        )
    slow = [r for r in caplog.records if "slow inbox" in r.getMessage()]
    assert len(slow) == 1
    assert "user_updated" in slow[0].getMessage()


@pytest.mark.asyncio
async def test_inbound_replay_rejected():
    """The same msg_id twice is rejected as a replay."""
    km = _make_kek_manager()
    fed_repo = InMemoryFederationRepo()
    peer_kp = generate_identity_keypair()

    import os

    session_key = os.urandom(32)
    inst, _ = _make_remote_instance(km, peer_kp=peer_kp, session_key=session_key)
    await fed_repo.save_instance(inst)

    svc, _ = _make_service(federation_repo=fed_repo, key_manager=km)

    msg_id = str(uuid.uuid4())
    raw_body = _make_valid_envelope(
        svc=svc,
        peer_kp=peer_kp,
        session_key=session_key,
        km=km,
        peer_inst=inst,
        msg_id=msg_id,
    )

    # First delivery.
    result = await svc.handle_inbound_envelope(
        inbox_id=inst.local_inbox_id,
        raw_body=raw_body,
    )
    assert result == {"status": "ok"}

    # Second delivery — same msg_id.
    with pytest.raises(ValueError, match="Replay detected"):
        await svc.handle_inbound_envelope(
            inbox_id=inst.local_inbox_id,
            raw_body=raw_body,
        )


@pytest.mark.asyncio
async def test_inbound_timestamp_skew_rejected():
    """An envelope with a timestamp >300s off is rejected."""
    km = _make_kek_manager()
    fed_repo = InMemoryFederationRepo()
    peer_kp = generate_identity_keypair()

    import os

    session_key = os.urandom(32)
    inst, _ = _make_remote_instance(km, peer_kp=peer_kp, session_key=session_key)
    await fed_repo.save_instance(inst)

    svc, _ = _make_service(federation_repo=fed_repo, key_manager=km)

    # Timestamp 10 minutes in the past.
    old_ts = (datetime.now(UTC) - timedelta(minutes=10)).isoformat()
    raw_body = _make_valid_envelope(
        svc=svc,
        peer_kp=peer_kp,
        session_key=session_key,
        km=km,
        peer_inst=inst,
        timestamp=old_ts,
    )

    with pytest.raises(ValueError, match="Timestamp skew"):
        await svc.handle_inbound_envelope(
            inbox_id=inst.local_inbox_id,
            raw_body=raw_body,
        )


@pytest.mark.asyncio
async def test_inbound_bad_signature_rejected():
    """An envelope with a tampered signature is rejected."""
    km = _make_kek_manager()
    fed_repo = InMemoryFederationRepo()
    peer_kp = generate_identity_keypair()

    import os

    session_key = os.urandom(32)
    inst, _ = _make_remote_instance(km, peer_kp=peer_kp, session_key=session_key)
    await fed_repo.save_instance(inst)

    svc, _ = _make_service(federation_repo=fed_repo, key_manager=km)

    raw_body = _make_valid_envelope(
        svc=svc,
        peer_kp=peer_kp,
        session_key=session_key,
        km=km,
        peer_inst=inst,
    )

    # Corrupt the ed25519 signature in the JSON.
    data = _loads(raw_body)
    sig_bytes = b64url_decode(data["signatures"]["ed25519"])
    bad_sig = bytearray(sig_bytes)
    bad_sig[0] ^= 0xFF
    data["signatures"]["ed25519"] = b64url_encode(bytes(bad_sig))

    with pytest.raises(ValueError, match="Invalid envelope signature"):
        await svc.handle_inbound_envelope(
            inbox_id=inst.local_inbox_id,
            raw_body=_dumps(data).encode("utf-8"),
        )


@pytest.mark.asyncio
async def test_inbound_unknown_inbox_rejected():
    """Inbound inbox with unknown inbox_id raises ValueError."""
    km = _make_kek_manager()
    fed_repo = InMemoryFederationRepo()
    svc, _ = _make_service(federation_repo=fed_repo, key_manager=km)

    raw_body = _dumps(
        {
            "msg_id": str(uuid.uuid4()),
            "event_type": "user_updated",
            "from_instance": "abc",
            "to_instance": svc._own_instance_id,
            "timestamp": datetime.now(UTC).isoformat(),
            "encrypted_payload": "nonce:ct",
            "sig_suite": "ed25519",
            "signatures": {"ed25519": "sig"},
        }
    ).encode("utf-8")

    with pytest.raises(ValueError, match="No instance found"):
        await svc.handle_inbound_envelope(
            inbox_id="nonexistent-inbox",
            raw_body=raw_body,
        )


# ─── Pairing ──────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_initiate_pairing():
    """initiate_pairing returns a QR payload with expected fields."""
    km = _make_kek_manager()
    fed_repo = InMemoryFederationRepo()
    svc, own_kp = _make_service(federation_repo=fed_repo, key_manager=km)

    result = await svc.initiate_pairing("http://my-instance.local/fed/inbox")

    assert "token" in result
    assert "identity_pk" in result
    assert "dh_pk" in result
    assert "inbox_url" in result
    assert "expires_at" in result

    assert result["identity_pk"] == own_kp.public_key.hex()
    # The advertised URL = base + "/" + own_local_inbox_id (generated
    # server-side). Any POST that peer later makes will hit the addon's
    # /federation/inbox/{inbox_id} route and resolve via that id.
    assert result["inbox_url"].startswith("http://my-instance.local/fed/inbox/")
    advertised_id = result["inbox_url"].rsplit("/", 1)[1]
    assert advertised_id  # non-empty

    # The pairing session should be persisted with that id.
    assert len(fed_repo._pairings) == 1
    session = fed_repo._pairings[result["token"]]
    assert session.token == result["token"]
    assert session.status == PairingStatus.PENDING_SENT
    assert session.own_local_inbox_id == advertised_id


@pytest.mark.asyncio
async def test_accept_pairing():
    """accept_pairing processes a QR payload and creates a RemoteInstance."""
    km = _make_kek_manager()
    fed_repo = InMemoryFederationRepo()
    svc, _own_kp = _make_service(federation_repo=fed_repo, key_manager=km)

    # Simulate the peer's QR payload.
    peer_kp = generate_identity_keypair()
    peer_dh = generate_x25519_keypair()
    qr_payload = {
        "token": "test-token-123",
        "identity_pk": peer_kp.public_key.hex(),
        "dh_pk": peer_dh.public_key.hex(),
        "inbox_url": "http://peer.local/fed/inbox",
    }

    result = await svc.accept_pairing(qr_payload)

    assert "verification_code" in result
    assert len(result["verification_code"]) == 6
    assert result["verification_code"].isdigit()
    assert "local_inbox_id" in result

    # A RemoteInstance should be saved in PENDING_RECEIVED state.
    peer_id = derive_instance_id(peer_kp.public_key)
    saved = fed_repo._instances.get(peer_id)
    assert saved is not None
    assert saved.status == PairingStatus.PENDING_RECEIVED


@pytest.mark.asyncio
async def test_confirm_pairing():
    """confirm_pairing with correct code moves instance to CONFIRMED."""
    km = _make_kek_manager()
    fed_repo = InMemoryFederationRepo()
    svc, _own_kp = _make_service(federation_repo=fed_repo, key_manager=km)

    peer_kp = generate_identity_keypair()
    peer_dh = generate_x25519_keypair()
    qr_payload = {
        "token": "tok-abc",
        "identity_pk": peer_kp.public_key.hex(),
        "dh_pk": peer_dh.public_key.hex(),
        "inbox_url": "http://peer.local/fed/inbox",
    }

    accept_result = await svc.accept_pairing(qr_payload)
    verification_code = accept_result["verification_code"]

    confirmed = await svc.confirm_pairing("tok-abc", verification_code)
    assert confirmed.status == PairingStatus.CONFIRMED

    # Pairing session should be cleaned up.
    assert "tok-abc" not in fed_repo._pairings


@pytest.mark.asyncio
async def test_confirm_pairing_wrong_code():
    """confirm_pairing with wrong code raises ValueError."""
    km = _make_kek_manager()
    fed_repo = InMemoryFederationRepo()
    svc, _ = _make_service(federation_repo=fed_repo, key_manager=km)

    peer_kp = generate_identity_keypair()
    peer_dh = generate_x25519_keypair()
    qr_payload = {
        "token": "tok-xyz",
        "identity_pk": peer_kp.public_key.hex(),
        "dh_pk": peer_dh.public_key.hex(),
        "inbox_url": "http://peer.local/fed/inbox",
    }

    await svc.accept_pairing(qr_payload)

    with pytest.raises(ValueError, match="Verification code mismatch"):
        await svc.confirm_pairing("tok-xyz", "000000")


# ─── broadcast_to_peers ───────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_broadcast_to_peers():
    """broadcast_to_peers sends to multiple instances and aggregates results."""
    km = _make_kek_manager()
    fed_repo = InMemoryFederationRepo()
    outbox_repo = InMemoryOutboxRepo()

    import os

    # Create two peer instances.
    peer1_kp = generate_identity_keypair()
    peer2_kp = generate_identity_keypair()
    session_key1 = os.urandom(32)
    session_key2 = os.urandom(32)
    inst1, _ = _make_remote_instance(km, peer_kp=peer1_kp, session_key=session_key1)
    inst2, _ = _make_remote_instance(km, peer_kp=peer2_kp, session_key=session_key2)
    await fed_repo.save_instance(inst1)
    await fed_repo.save_instance(inst2)

    # Mock HTTP client — both succeed.
    mock_resp = AsyncMock()
    mock_resp.status_code = 200
    mock_resp.__aenter__ = AsyncMock(return_value=mock_resp)
    mock_resp.__aexit__ = AsyncMock(return_value=False)

    mock_http = _MockHttp()
    mock_http.post = MagicMock(return_value=mock_resp)

    svc, _ = _make_service(
        federation_repo=fed_repo,
        outbox_repo=outbox_repo,
        key_manager=km,
        http_client=mock_http,
    )

    result = await svc.broadcast_to_peers(
        event_type=FederationEventType.USERS_SYNC,
        payload={"users": []},
        instance_ids=[inst1.id, inst2.id],
    )

    assert result.attempted == 2
    assert result.succeeded == 2
    assert result.failed == 0
    assert result.all_ok is True
    assert mock_http.post.call_count == 2


@pytest.mark.asyncio
async def test_broadcast_to_peers_partial_failure():
    """broadcast_to_peers captures partial failure correctly."""
    km = _make_kek_manager()
    fed_repo = InMemoryFederationRepo()
    outbox_repo = InMemoryOutboxRepo()

    import os

    peer1_kp = generate_identity_keypair()
    peer2_kp = generate_identity_keypair()
    inst1, _ = _make_remote_instance(km, peer_kp=peer1_kp, session_key=os.urandom(32))
    inst2, _ = _make_remote_instance(km, peer_kp=peer2_kp, session_key=os.urandom(32))
    await fed_repo.save_instance(inst1)
    await fed_repo.save_instance(inst2)

    call_count = 0

    class _Resp:
        def __init__(self, status):
            self.status_code = status

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            return False

    def _post(url, **kwargs):
        nonlocal call_count
        call_count += 1
        # First call succeeds, second fails.
        if call_count == 1:
            return _Resp(200)
        raise TimeoutError("timeout")

    mock_http = _MockHttp()
    mock_http.post = _post

    svc, _ = _make_service(
        federation_repo=fed_repo,
        outbox_repo=outbox_repo,
        key_manager=km,
        http_client=mock_http,
    )

    result = await svc.broadcast_to_peers(
        event_type=FederationEventType.USER_UPDATED,
        payload={"user_id": "x"},
        instance_ids=[inst1.id, inst2.id],
    )

    assert result.attempted == 2
    assert result.succeeded == 1
    assert result.failed == 1


@pytest.mark.asyncio
async def test_broadcast_to_all_confirmed_when_no_ids():
    """broadcast_to_peers with instance_ids=None sends to all confirmed peers."""
    km = _make_kek_manager()
    fed_repo = InMemoryFederationRepo()
    outbox_repo = InMemoryOutboxRepo()

    import os

    peers = [generate_identity_keypair() for _ in range(3)]
    for p in peers:
        inst, _ = _make_remote_instance(km, peer_kp=p, session_key=os.urandom(32))
        await fed_repo.save_instance(inst)

    mock_resp = AsyncMock()
    mock_resp.status_code = 200
    mock_resp.__aenter__ = AsyncMock(return_value=mock_resp)
    mock_resp.__aexit__ = AsyncMock(return_value=False)

    mock_http = _MockHttp()
    mock_http.post = MagicMock(return_value=mock_resp)

    svc, _ = _make_service(
        federation_repo=fed_repo,
        outbox_repo=outbox_repo,
        key_manager=km,
        http_client=mock_http,
    )

    result = await svc.broadcast_to_peers(
        event_type=FederationEventType.USERS_SYNC,
        payload={"users": []},
    )

    assert result.attempted == 3
    assert result.succeeded == 3


@pytest.mark.asyncio
async def test_broadcast_default_targets_social_peers_only():
    """The ``instance_ids=None`` default must pick the same safe list every
    targeted fan-out reads (``list_social_instances``): an invite-link
    household (``space_session``) shares a space, not a social
    relationship, so a directory/capability broadcast must never reach it
    — and neither may our own row."""
    km = _make_kek_manager()
    fed_repo = InMemoryFederationRepo()

    import os

    social, _ = _make_remote_instance(km, session_key=os.urandom(32))
    link, _ = _make_remote_instance(km, session_key=os.urandom(32))
    link = dataclasses.replace(link, source=InstanceSource.SPACE_SESSION)
    await fed_repo.save_instance(social)
    await fed_repo.save_instance(link)

    mock_resp = AsyncMock()
    mock_resp.status_code = 200
    mock_resp.__aenter__ = AsyncMock(return_value=mock_resp)
    mock_resp.__aexit__ = AsyncMock(return_value=False)
    mock_http = _MockHttp()
    mock_http.post = MagicMock(return_value=mock_resp)

    svc, _ = _make_service(
        federation_repo=fed_repo,
        key_manager=km,
        http_client=mock_http,
    )
    own, _ = _make_remote_instance(km, session_key=os.urandom(32))
    own = dataclasses.replace(own, id=svc.own_instance_id)
    await fed_repo.save_instance(own)

    result = await svc.broadcast_to_peers(
        event_type=FederationEventType.USERS_SYNC,
        payload={"users": []},
    )

    assert [r.instance_id for r in result.results] == [social.id]


@pytest.mark.asyncio
async def test_broadcast_to_space_members_filters_non_members():
    """Only peers that are space members receive the event."""
    km = _make_kek_manager()
    fed_repo = InMemoryFederationRepo()
    outbox_repo = InMemoryOutboxRepo()

    import os

    member_kp = generate_identity_keypair()
    outsider_kp = generate_identity_keypair()
    member_inst, _ = _make_remote_instance(
        km, peer_kp=member_kp, session_key=os.urandom(32)
    )
    outsider_inst, _ = _make_remote_instance(
        km, peer_kp=outsider_kp, session_key=os.urandom(32)
    )
    await fed_repo.save_instance(member_inst)
    await fed_repo.save_instance(outsider_inst)

    space_id = "space-x"
    fed_repo.add_space_member(space_id, member_inst.id)

    mock_resp = AsyncMock()
    mock_resp.status_code = 200
    mock_resp.__aenter__ = AsyncMock(return_value=mock_resp)
    mock_resp.__aexit__ = AsyncMock(return_value=False)
    mock_http = _MockHttp()
    mock_http.post = MagicMock(return_value=mock_resp)

    svc, _ = _make_service(
        federation_repo=fed_repo,
        outbox_repo=outbox_repo,
        key_manager=km,
        http_client=mock_http,
    )

    result = await svc.broadcast_to_space_members(
        space_id=space_id,
        event_type=FederationEventType.SPACE_POST_CREATED,
        payload={"post_id": "p1"},
    )

    assert result.attempted == 1
    assert result.succeeded == 1
    assert mock_http.post.call_count == 1


@pytest.mark.asyncio
async def test_a_real_broadcast_splits_into_one_item_and_the_legacy_event():
    """v_97 end to end through the REAL ``broadcast_to_space_members``: a
    v_97 member gets the SPACE_ITEM, an older one the event, and the split's
    own sends never split again (no recursion)."""
    import os

    km = _make_kek_manager()
    fed_repo = InMemoryFederationRepo()
    new_inst, _ = _make_remote_instance(
        km, peer_kp=generate_identity_keypair(), session_key=os.urandom(32)
    )
    old_inst, _ = _make_remote_instance(
        km, peer_kp=generate_identity_keypair(), session_key=os.urandom(32)
    )
    await fed_repo.save_instance(new_inst)
    await fed_repo.save_instance(old_inst)
    await fed_repo.set_proto_version(new_inst.id, 97)
    await fed_repo.set_proto_version(old_inst.id, 96)
    fed_repo.add_space_member("sp", new_inst.id)
    fed_repo.add_space_member("sp", old_inst.id)
    mock_resp = AsyncMock()
    mock_resp.status_code = 200
    mock_resp.__aenter__ = AsyncMock(return_value=mock_resp)
    mock_resp.__aexit__ = AsyncMock(return_value=False)
    mock_http = _MockHttp()
    mock_http.post = MagicMock(return_value=mock_resp)
    svc, _ = _make_service(
        federation_repo=fed_repo,
        outbox_repo=InMemoryOutboxRepo(),
        key_manager=km,
        http_client=mock_http,
    )
    seals: list[bool] = []

    async def seal(space_id, event_type, payload, *, whole_space):
        seals.append(whole_space)
        return SealedItem(space_id=space_id, epoch=1, item="ct")

    svc.attach_item_sealer(seal)
    real = FederationService.broadcast_to_space_members
    sent: list[tuple] = []

    async def spy(self, space_id, event_type, payload, **kw):
        sent.append((event_type, sorted(kw.get("only_instances") or [])))
        return await real(self, space_id, event_type, payload, **kw)

    with patch.object(FederationService, "broadcast_to_space_members", spy):
        result = await svc.broadcast_to_space_members(
            "sp", FederationEventType.SPACE_TASK_CREATED, {"space_id": "sp"}
        )
    assert seals == [True]
    assert sent == [
        (FederationEventType.SPACE_TASK_CREATED, []),
        (FederationEventType.SPACE_ITEM, [new_inst.id]),
        (FederationEventType.SPACE_TASK_CREATED, [old_inst.id]),
    ]
    assert (result.attempted, result.succeeded) == (2, 2)


@pytest.mark.asyncio
async def test_broadcast_to_space_members_skips_banned():
    """Banned peers are excluded even if they are space members."""
    km = _make_kek_manager()
    fed_repo = InMemoryFederationRepo()
    outbox_repo = InMemoryOutboxRepo()

    import os

    banned_kp = generate_identity_keypair()
    ok_kp = generate_identity_keypair()
    banned_inst, _ = _make_remote_instance(
        km, peer_kp=banned_kp, session_key=os.urandom(32)
    )
    ok_inst, _ = _make_remote_instance(km, peer_kp=ok_kp, session_key=os.urandom(32))
    await fed_repo.save_instance(banned_inst)
    await fed_repo.save_instance(ok_inst)

    space_id = "space-y"
    fed_repo.add_space_member(space_id, banned_inst.id)
    fed_repo.add_space_member(space_id, ok_inst.id)
    fed_repo.ban(space_id, banned_inst.id)

    mock_resp = AsyncMock()
    mock_resp.status_code = 200
    mock_resp.__aenter__ = AsyncMock(return_value=mock_resp)
    mock_resp.__aexit__ = AsyncMock(return_value=False)
    mock_http = _MockHttp()
    mock_http.post = MagicMock(return_value=mock_resp)

    svc, _ = _make_service(
        federation_repo=fed_repo,
        outbox_repo=outbox_repo,
        key_manager=km,
        http_client=mock_http,
    )

    result = await svc.broadcast_to_space_members(
        space_id=space_id,
        event_type=FederationEventType.SPACE_POST_CREATED,
        payload={"post_id": "p1"},
    )

    assert result.attempted == 1
    assert result.succeeded == 1


# ─── send_with_mesh_fallback ──────────────────────────────────────────────


def _make_mesh_pair(
    *,
    route: tuple[list[str], str] | None = None,
) -> tuple[MagicMock, MagicMock, AsyncMock, AsyncMock]:
    """Build (route_service, routed_handler, discover_route, send_routed) mocks."""
    discover_route = AsyncMock(return_value=route)
    send_routed = AsyncMock(return_value="route-id-mock")
    route_service = MagicMock()
    route_service.discover_route = discover_route
    # ``cooldown_remaining`` is a *sync* read consulted before every probe
    # (the negative-cooldown branch of ``send_with_mesh_fallback``); default
    # to "no cooldown armed" so a plain mesh pair behaves like a warm one.
    route_service.cooldown_remaining = MagicMock(return_value=0.0)
    # ``invalidate`` is awaited on the #648 paths (mesh BEGIN admission and
    # the retry after a failed routed ship), so it must be an AsyncMock —
    # a bare MagicMock attribute would return a non-awaitable.
    route_service.invalidate = AsyncMock()
    route_service.invalidate_if_eph = AsyncMock(return_value=True)
    # Pure read of the identity pk pinned at discovery; ``send_routed`` gets
    # it as ``target_identity_pk`` so a SPACE_ROUTE_STALE nack can be
    # verified against the key WE verified. Default: nothing pinned.
    route_service.cached_target_identity_pk = MagicMock(return_value=None)
    routed_handler = MagicMock()
    routed_handler.send_routed = send_routed
    return route_service, routed_handler, discover_route, send_routed


@pytest.mark.asyncio
async def test_attach_mesh_hands_the_route_service_to_the_routed_handler():
    """``attach_mesh`` is the one place that holds both halves, so it wires
    ``SpaceRoutedHandler.attach_route_service`` — no ``app.py`` change."""
    km = _make_kek_manager()
    svc, _ = _make_service(
        federation_repo=InMemoryFederationRepo(),
        outbox_repo=InMemoryOutboxRepo(),
        key_manager=km,
    )
    route_service, routed_handler, _d, _s = _make_mesh_pair()
    svc.attach_mesh(route_service=route_service, routed_handler=routed_handler)
    routed_handler.attach_route_service.assert_called_once_with(route_service)


@pytest.mark.asyncio
async def test_send_with_mesh_fallback_passes_the_pinned_target_identity_pk():
    """Both routed sends (first attempt and the post-failure retry) carry
    the pk ``cached_target_identity_pk`` returns — ``""`` when nothing is
    pinned."""
    km = _make_kek_manager()
    fed_repo = InMemoryFederationRepo()
    inst, _ = _make_remote_instance(km)
    inst = dataclasses.replace(inst, status=PairingStatus.PENDING_SENT)
    await fed_repo.save_instance(inst)
    svc, _ = _make_service(
        federation_repo=fed_repo,
        outbox_repo=InMemoryOutboxRepo(),
        key_manager=km,
    )
    path = [svc.own_instance_id, "hop", inst.id]
    route_service, routed_handler, _d, send_routed = _make_mesh_pair(
        route=(path, "eph-pk-b64"),
    )
    route_service.cached_target_identity_pk = MagicMock(return_value="ab" * 32)
    send_routed.side_effect = [RuntimeError("relay gone"), "route-id-2"]
    svc.attach_mesh(route_service=route_service, routed_handler=routed_handler)

    result = await svc.send_with_mesh_fallback(
        to_instance_id=inst.id,
        event_type=FederationEventType.SPACE_POST_CREATED,
        payload={"post_id": "p1"},
    )
    assert result.ok is True
    assert send_routed.await_count == 2
    for call in send_routed.await_args_list:
        assert call.kwargs["target_identity_pk"] == "ab" * 32
    route_service.cached_target_identity_pk.assert_called_with(inst.id)

    # Nothing pinned → empty string, never ``None``.
    route_service.cached_target_identity_pk = MagicMock(return_value=None)
    send_routed.side_effect = None
    send_routed.reset_mock()
    await svc.send_with_mesh_fallback(
        to_instance_id=inst.id,
        event_type=FederationEventType.SPACE_POST_CREATED,
        payload={"post_id": "p2"},
    )
    assert send_routed.await_args.kwargs["target_identity_pk"] == ""


@pytest.mark.asyncio
async def test_send_with_mesh_fallback_uses_direct_for_confirmed_peer():
    """A CONFIRMED peer ships via :meth:`send_event` — mesh untouched."""
    km = _make_kek_manager()
    fed_repo = InMemoryFederationRepo()
    outbox_repo = InMemoryOutboxRepo()
    inst, _ = _make_remote_instance(km)
    await fed_repo.save_instance(inst)

    mock_resp = AsyncMock()
    mock_resp.status_code = 200
    mock_resp.__aenter__ = AsyncMock(return_value=mock_resp)
    mock_resp.__aexit__ = AsyncMock(return_value=False)
    mock_http = _MockHttp()
    mock_http.post = MagicMock(return_value=mock_resp)

    svc, _ = _make_service(
        federation_repo=fed_repo,
        outbox_repo=outbox_repo,
        key_manager=km,
        http_client=mock_http,
    )
    route_service, routed_handler, discover_route, send_routed = _make_mesh_pair(
        route=(["self", inst.id], "eph-pk"),
    )
    svc.attach_mesh(route_service=route_service, routed_handler=routed_handler)

    result = await svc.send_with_mesh_fallback(
        to_instance_id=inst.id,
        event_type=FederationEventType.SPACE_POST_CREATED,
        payload={"post_id": "p1"},
    )

    assert result.ok is True
    assert result.instance_id == inst.id
    # Direct path → HTTP POST hit, mesh untouched.
    assert mock_http.post.call_count == 1
    discover_route.assert_not_awaited()
    send_routed.assert_not_awaited()


@pytest.mark.asyncio
async def test_send_with_mesh_fallback_routes_via_mesh_for_unconfirmed_peer():
    """A non-CONFIRMED peer triggers route discovery + SPACE_ROUTED."""
    km = _make_kek_manager()
    fed_repo = InMemoryFederationRepo()
    outbox_repo = InMemoryOutboxRepo()
    inst, _ = _make_remote_instance(km)
    # Flip to a non-confirmed state.
    inst = dataclasses.replace(inst, status=PairingStatus.PENDING_SENT)
    await fed_repo.save_instance(inst)

    svc, _ = _make_service(
        federation_repo=fed_repo,
        outbox_repo=outbox_repo,
        key_manager=km,
    )
    path = [svc.own_instance_id, "hop", inst.id]
    route_service, routed_handler, discover_route, send_routed = _make_mesh_pair(
        route=(path, "eph-pk-b64"),
    )
    svc.attach_mesh(route_service=route_service, routed_handler=routed_handler)

    payload = {"space_id": "sp-1", "post_id": "p1"}
    result = await svc.send_with_mesh_fallback(
        to_instance_id=inst.id,
        event_type=FederationEventType.SPACE_POST_CREATED,
        payload=payload,
    )

    assert result.ok is True
    assert result.instance_id == inst.id
    discover_route.assert_awaited_once_with(inst.id)
    send_routed.assert_awaited_once()
    call = send_routed.call_args
    assert call.kwargs["path"] == path
    assert call.kwargs["target_eph_pk_b64"] == "eph-pk-b64"
    assert call.kwargs["inner_event_type"] == FederationEventType.SPACE_POST_CREATED
    assert call.kwargs["inner_payload"] == payload


@pytest.mark.asyncio
async def test_send_with_mesh_fallback_returns_failure_when_no_route_found():
    """Discovery returning ``None`` yields ``ok=False, error='no_route'``."""
    km = _make_kek_manager()
    fed_repo = InMemoryFederationRepo()
    outbox_repo = InMemoryOutboxRepo()
    inst, _ = _make_remote_instance(km)
    inst = dataclasses.replace(inst, status=PairingStatus.PENDING_SENT)
    await fed_repo.save_instance(inst)

    svc, _ = _make_service(
        federation_repo=fed_repo,
        outbox_repo=outbox_repo,
        key_manager=km,
    )
    route_service, routed_handler, _, send_routed = _make_mesh_pair(route=None)
    svc.attach_mesh(route_service=route_service, routed_handler=routed_handler)

    result = await svc.send_with_mesh_fallback(
        to_instance_id=inst.id,
        event_type=FederationEventType.SPACE_PRIVATE_INVITE,
        payload={"x": 1},
    )

    assert result.ok is False
    assert result.error == "no_route"
    send_routed.assert_not_awaited()


@pytest.mark.asyncio
async def test_send_with_mesh_fallback_returns_failure_when_mesh_not_attached():
    """No ``attach_mesh`` call → ``ok=False, error='not_confirmed'``."""
    km = _make_kek_manager()
    fed_repo = InMemoryFederationRepo()
    outbox_repo = InMemoryOutboxRepo()
    inst, _ = _make_remote_instance(km)
    inst = dataclasses.replace(inst, status=PairingStatus.PENDING_SENT)
    await fed_repo.save_instance(inst)

    svc, _ = _make_service(
        federation_repo=fed_repo,
        outbox_repo=outbox_repo,
        key_manager=km,
    )
    # Deliberately do NOT call attach_mesh.

    result = await svc.send_with_mesh_fallback(
        to_instance_id=inst.id,
        event_type=FederationEventType.SPACE_PRIVATE_INVITE,
        payload={"x": 1},
    )

    assert result.ok is False
    assert result.error == "not_confirmed"


# ─── begin_mesh_catchup_sync ──────────────────────────────────────────────


@pytest.mark.asyncio
async def test_begin_mesh_catchup_sync_registers_session_and_sends_for_mesh_host():
    """A non-confirmed (mesh) host: register a requester HTTPS receive
    session and ship SPACE_SYNC_BEGIN(prefer_direct=False) via mesh fallback."""
    svc, _ = _make_service()
    sync_manager = MagicMock()
    sync_manager.syncing_from = MagicMock(return_value=False)  # none running
    sync_manager.register_requester_https_session = MagicMock(return_value=True)
    sync_manager.close_session = MagicMock()
    svc.attach_sync_manager(sync_manager)

    send_mock = AsyncMock(
        return_value=DeliveryResult(instance_id="host-1", ok=True),
    )
    with (
        patch.object(
            FederationService, "is_confirmed_peer", AsyncMock(return_value=False)
        ),
        patch.object(FederationService, "send_with_mesh_fallback", send_mock),
    ):
        await svc.begin_mesh_catchup_sync(space_id="sp-1", host_instance_id="host-1")

    # Registered a requester-side receive session for this sync.
    sync_manager.register_requester_https_session.assert_called_once()
    reg_kwargs = sync_manager.register_requester_https_session.call_args.kwargs
    assert reg_kwargs["space_id"] == "sp-1"
    assert reg_kwargs["requester_instance_id"] == svc._own_instance_id
    assert reg_kwargs["provider_instance_id"] == "host-1"
    sync_id = reg_kwargs["sync_id"]
    assert sync_id

    # Sent SPACE_SYNC_BEGIN with prefer_direct=False via mesh fallback.
    send_mock.assert_awaited_once()
    send_kwargs = send_mock.call_args.kwargs
    assert send_kwargs["to_instance_id"] == "host-1"
    assert send_kwargs["event_type"] is FederationEventType.SPACE_SYNC_BEGIN
    assert send_kwargs["space_id"] == "sp-1"
    assert send_kwargs["payload"]["sync_id"] == sync_id
    assert send_kwargs["payload"]["space_id"] == "sp-1"
    assert send_kwargs["payload"]["sync_mode"] == "initial"
    assert send_kwargs["payload"]["prefer_direct"] is False
    assert "authority_epoch_echo" not in send_kwargs["payload"]
    # Success → session NOT closed (the chunk replies still need it).
    sync_manager.close_session.assert_not_called()


@pytest.mark.asyncio
async def test_a_mesh_begin_to_a_member_carries_a_verified_fetch():
    """Sync pages Phase 3: the incremental BEGIN to a mesh-only member
    household carries the fetch (``buckets`` + ``rows: true`` + ``have``)
    inside the encrypted payload, and records the hint for a retry."""
    svc, _ = _make_service()
    sync_manager = MagicMock()
    sync_manager.syncing_from = MagicMock(return_value=False)
    sync_manager.register_requester_https_session = MagicMock(return_value=True)
    svc.attach_sync_manager(sync_manager)
    send_mock = AsyncMock(return_value=DeliveryResult(instance_id="m-1", ok=True))
    with (
        patch.object(
            FederationService, "is_confirmed_peer", AsyncMock(return_value=False)
        ),
        patch.object(FederationService, "send_with_mesh_fallback", send_mock),
    ):
        await svc.begin_mesh_catchup_sync(
            space_id="sp-1",
            host_instance_id="m-1",
            sync_mode="incremental",
            page_ref={"root": "r"},
            buckets=[7],
            have="AAAAAAAAAAA",
        )
    payload = send_mock.call_args.kwargs["payload"]
    assert (payload["buckets"], payload["rows"], payload["have"]) == (
        [7],
        True,
        "AAAAAAAAAAA",
    )
    recorded = sync_manager.record_sync_request.call_args.kwargs
    assert recorded["fetch_have"] == "AAAAAAAAAAA"


@pytest.mark.asyncio
async def test_begin_mesh_catchup_sync_never_cuts_off_a_running_sync():
    """Re-review: our sync of the space from that host is running (a long
    catch-up stream): a new BEGIN would make the host replace it, so none
    is sent — reported as handled, not as a transient failure."""
    svc, _ = _make_service()
    sync_manager = MagicMock()
    sync_manager.syncing_from = MagicMock(return_value=False)  # none running
    sync_manager.syncing_from = MagicMock(return_value=True)
    svc.attach_sync_manager(sync_manager)
    send_mock = AsyncMock()
    with (
        patch.object(
            FederationService, "is_confirmed_peer", AsyncMock(return_value=False)
        ),
        patch.object(FederationService, "send_with_mesh_fallback", send_mock),
    ):
        shipped = await svc.begin_mesh_catchup_sync(
            space_id="sp-1", host_instance_id="host-1"
        )
    assert shipped is True
    sync_manager.syncing_from.assert_called_once_with(
        "sp-1", svc._own_instance_id, "host-1"
    )
    sync_manager.record_sync_request.assert_not_called()
    sync_manager.register_requester_https_session.assert_not_called()
    send_mock.assert_not_awaited()


@pytest.mark.asyncio
async def test_begin_mesh_catchup_sync_carries_the_authority_echo():
    """v_46: the BEGIN to a mesh-only owner carries the echo it is given."""
    svc, _ = _make_service()
    sync_manager = MagicMock()
    sync_manager.syncing_from = MagicMock(return_value=False)  # none running
    sync_manager.register_requester_https_session = MagicMock(return_value=True)
    svc.attach_sync_manager(sync_manager)
    send_mock = AsyncMock(
        return_value=DeliveryResult(instance_id="host-1", ok=True),
    )
    with (
        patch.object(
            FederationService, "is_confirmed_peer", AsyncMock(return_value=False)
        ),
        patch.object(FederationService, "send_with_mesh_fallback", send_mock),
    ):
        await svc.begin_mesh_catchup_sync(
            space_id="sp-1", host_instance_id="host-1", extra_payload={"key_epoch": 3}
        )
    payload = send_mock.call_args.kwargs["payload"]
    assert payload["authority_epoch_echo"] == {"key_epoch": 3}
    assert "mod_held" not in payload


@pytest.mark.asyncio
async def test_begin_mesh_catchup_sync_carries_the_roster_digest():
    """Should-fix 4: a mesh-only member's BEGIN carries its roster digest,
    so its host repairs its mirror by the same rule as a paired member's;
    the digest is recorded with the request for a relay re-BEGIN."""
    svc, _ = _make_service()
    sync_manager = MagicMock()
    sync_manager.syncing_from = MagicMock(return_value=False)  # none running
    sync_manager.register_requester_https_session = MagicMock(return_value=True)
    svc.attach_sync_manager(sync_manager)
    send_mock = AsyncMock(
        return_value=DeliveryResult(instance_id="host-1", ok=True),
    )
    digest = {"suite": "rd1-sha256", "digest": "d" * 64, "cert_epoch": 2}
    with (
        patch.object(
            FederationService, "is_confirmed_peer", AsyncMock(return_value=False)
        ),
        patch.object(FederationService, "send_with_mesh_fallback", send_mock),
    ):
        await svc.begin_mesh_catchup_sync(
            space_id="sp-1", host_instance_id="host-1", roster_digest=digest
        )
    assert send_mock.call_args.kwargs["payload"]["roster_digest"] == digest
    assert sync_manager.record_sync_request.call_args.kwargs["roster_digest"] == digest


@pytest.mark.asyncio
async def test_begin_mesh_catchup_sync_carries_the_moderation_echo():
    """A reviewer household's BEGIN to a mesh-only host echoes the pending
    moderation items it holds — an empty list is an echo too."""
    svc, _ = _make_service()
    sync_manager = MagicMock()
    sync_manager.syncing_from = MagicMock(return_value=False)  # none running
    sync_manager.register_requester_https_session = MagicMock(return_value=True)
    svc.attach_sync_manager(sync_manager)
    send_mock = AsyncMock(
        return_value=DeliveryResult(instance_id="host-1", ok=True),
    )
    with (
        patch.object(
            FederationService, "is_confirmed_peer", AsyncMock(return_value=False)
        ),
        patch.object(FederationService, "send_with_mesh_fallback", send_mock),
    ):
        await svc.begin_mesh_catchup_sync(
            space_id="sp-1",
            host_instance_id="host-1",
            sync_mode="incremental",
            mod_held={},
        )
    assert send_mock.call_args.kwargs["payload"]["mod_held"] == {}


@pytest.mark.asyncio
async def test_begin_mesh_catchup_sync_noop_for_confirmed_host():
    """A CONFIRMED host is a no-op — the SpaceSyncScheduler already syncs it."""
    svc, _ = _make_service()
    sync_manager = MagicMock()
    sync_manager.syncing_from = MagicMock(return_value=False)  # none running
    sync_manager.register_requester_https_session = MagicMock(return_value=True)
    svc.attach_sync_manager(sync_manager)

    send_mock = AsyncMock()
    with (
        patch.object(
            FederationService, "is_confirmed_peer", AsyncMock(return_value=True)
        ),
        patch.object(FederationService, "send_with_mesh_fallback", send_mock),
    ):
        await svc.begin_mesh_catchup_sync(space_id="sp-1", host_instance_id="host-1")

    sync_manager.register_requester_https_session.assert_not_called()
    send_mock.assert_not_awaited()


@pytest.mark.asyncio
async def test_begin_mesh_catchup_sync_closes_session_on_send_failure():
    """If the mesh send fails, the registered receive session is closed
    (no dangling session leak) and no exception propagates."""
    svc, _ = _make_service()
    sync_manager = MagicMock()
    sync_manager.syncing_from = MagicMock(return_value=False)  # none running
    sync_manager.register_requester_https_session = MagicMock(return_value=True)
    sync_manager.close_session = MagicMock()
    svc.attach_sync_manager(sync_manager)

    send_mock = AsyncMock(
        return_value=DeliveryResult(instance_id="host-1", ok=False, error="no_route"),
    )
    with (
        patch.object(
            FederationService, "is_confirmed_peer", AsyncMock(return_value=False)
        ),
        patch.object(FederationService, "send_with_mesh_fallback", send_mock),
    ):
        await svc.begin_mesh_catchup_sync(space_id="sp-1", host_instance_id="host-1")

    sync_id = sync_manager.register_requester_https_session.call_args.kwargs["sync_id"]
    sync_manager.close_session.assert_called_once_with(sync_id)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("error", "level"),
    [
        ("no_route", logging.INFO),
        ("route_cooldown", logging.INFO),
        ("routed_send_failed", logging.WARNING),
    ],
)
async def test_begin_mesh_catchup_sync_transient_failure_is_info(caplog, error, level):
    """``no_route`` (a mesh still warming after a reboot, or the host
    offline) and the cooldown after it are retried by the scheduler, uncapped:
    INFO, not a WARNING per tick. Any other failure stays a WARNING."""
    svc, _ = _make_service()
    sync_manager = MagicMock()
    sync_manager.syncing_from = MagicMock(return_value=False)  # none running
    sync_manager.register_requester_https_session = MagicMock(return_value=True)
    svc.attach_sync_manager(sync_manager)
    send_mock = AsyncMock(
        return_value=DeliveryResult(instance_id="host-1", ok=False, error=error),
    )
    with (
        patch.object(
            FederationService, "is_confirmed_peer", AsyncMock(return_value=False)
        ),
        patch.object(FederationService, "send_with_mesh_fallback", send_mock),
        caplog.at_level(logging.INFO, logger="socialhome.federation"),
    ):
        shipped = await svc.begin_mesh_catchup_sync(
            space_id="sp-1", host_instance_id="host-1"
        )
    assert shipped is False
    [record] = [r for r in caplog.records if "mesh catch-up sync" in r.getMessage()]
    assert record.levelno == level


@pytest.mark.asyncio
async def test_begin_mesh_catchup_sync_noop_when_sync_manager_unwired():
    """No sync manager attached → no-op, no raise."""
    svc, _ = _make_service()
    assert svc._sync_manager is None
    send_mock = AsyncMock()
    with patch.object(FederationService, "send_with_mesh_fallback", send_mock):
        await svc.begin_mesh_catchup_sync(space_id="sp-1", host_instance_id="host-1")

    send_mock.assert_not_awaited()


@pytest.mark.asyncio
async def test_broadcast_to_space_members_uses_mesh_fallback(monkeypatch):
    """Every per-peer ship in ``broadcast_to_space_members`` routes
    through :meth:`send_with_mesh_fallback` — so a future widening of
    ``list_instances_in_space`` to include non-CONFIRMED members will
    light up mesh delivery without further wiring. The test seeds two
    members (one CONFIRMED, one PENDING) and asserts each lands on
    the right transport.
    """
    km = _make_kek_manager()
    fed_repo = InMemoryFederationRepo()
    outbox_repo = InMemoryOutboxRepo()
    import os

    confirmed_kp = generate_identity_keypair()
    pending_kp = generate_identity_keypair()
    confirmed_inst, _ = _make_remote_instance(
        km,
        peer_kp=confirmed_kp,
        session_key=os.urandom(32),
    )
    pending_inst, _ = _make_remote_instance(
        km,
        peer_kp=pending_kp,
        session_key=os.urandom(32),
    )
    pending_inst = dataclasses.replace(
        pending_inst,
        status=PairingStatus.PENDING_SENT,
    )
    await fed_repo.save_instance(confirmed_inst)
    await fed_repo.save_instance(pending_inst)
    space_id = "space-mesh"
    fed_repo.add_space_member(space_id, confirmed_inst.id)
    fed_repo.add_space_member(space_id, pending_inst.id)

    # The ``list_member_instance_ids`` query is the unfiltered surface
    # that ``broadcast_to_space_members`` consults — no
    # ``remote_instances.status`` filter — so the mesh branch sees
    # PENDING members too. The InMemory fake already does the right
    # thing (no status filter); just confirm by overriding to return
    # both ids deterministically here.
    async def _list_member_ids(space):
        return [confirmed_inst.id, pending_inst.id]

    monkeypatch.setattr(fed_repo, "list_member_instance_ids", _list_member_ids)

    mock_resp = AsyncMock()
    mock_resp.status_code = 200
    mock_resp.__aenter__ = AsyncMock(return_value=mock_resp)
    mock_resp.__aexit__ = AsyncMock(return_value=False)
    mock_http = _MockHttp()
    mock_http.post = MagicMock(return_value=mock_resp)

    svc, _ = _make_service(
        federation_repo=fed_repo,
        outbox_repo=outbox_repo,
        key_manager=km,
        http_client=mock_http,
    )
    route_service, routed_handler, discover_route, send_routed = _make_mesh_pair(
        route=([svc.own_instance_id, "hop", pending_inst.id], "eph-pk-b64"),
    )
    svc.attach_mesh(route_service=route_service, routed_handler=routed_handler)

    result = await svc.broadcast_to_space_members(
        space_id=space_id,
        event_type=FederationEventType.SPACE_POST_CREATED,
        payload={"post_id": "p1"},
    )

    assert result.attempted == 2
    assert result.succeeded == 2
    # CONFIRMED member shipped via HTTP, PENDING member via mesh.
    assert mock_http.post.call_count == 1
    send_routed.assert_awaited_once()
    discover_route.assert_awaited_once_with(pending_inst.id)


# ─── Dispatch event match arms ────────────────────────────────────────────


async def test_dispatch_users_sync():
    """USERS_SYNC dispatch logs without error."""
    bus = EventBus()
    svc, _ = _make_service(bus=bus)
    from socialhome.domain.federation import FederationEvent, FederationEventType

    event = FederationEvent(
        msg_id="m1",
        event_type=FederationEventType.USERS_SYNC,
        from_instance="peer",
        to_instance="test-instance",
        timestamp=datetime.now(UTC).isoformat(),
        payload={"users": [{"username": "bob"}]},
    )
    await svc._dispatch_event(event)


async def test_dispatch_user_updated():
    """USER_UPDATED dispatch logs without error."""
    bus = EventBus()
    svc, _ = _make_service(bus=bus)
    from socialhome.domain.federation import FederationEvent, FederationEventType

    event = FederationEvent(
        msg_id="m2",
        event_type=FederationEventType.USER_UPDATED,
        from_instance="peer",
        to_instance="test-instance",
        timestamp=datetime.now(UTC).isoformat(),
        payload={"user_id": "u1", "display_name": "Bob"},
    )
    await svc._dispatch_event(event)


async def test_dispatch_user_removed():
    """USER_REMOVED dispatch logs without error."""
    bus = EventBus()
    svc, _ = _make_service(bus=bus)
    from socialhome.domain.federation import FederationEvent, FederationEventType

    event = FederationEvent(
        msg_id="m3",
        event_type=FederationEventType.USER_REMOVED,
        from_instance="peer",
        to_instance="test-instance",
        timestamp=datetime.now(UTC).isoformat(),
        payload={"user_id": "u1"},
    )
    await svc._dispatch_event(event)


async def test_dispatch_space_post_created():
    """SPACE_POST_CREATED dispatch logs without error."""
    bus = EventBus()
    svc, _ = _make_service(bus=bus)
    from socialhome.domain.federation import FederationEvent, FederationEventType

    event = FederationEvent(
        msg_id="m4",
        event_type=FederationEventType.SPACE_POST_CREATED,
        from_instance="peer",
        to_instance="test-instance",
        timestamp=datetime.now(UTC).isoformat(),
        payload={"post_id": "p1"},
        space_id="s1",
    )
    await svc._dispatch_event(event)


async def test_any_dispatched_space_event_tells_the_host_contact():
    """v_92: every verified event dispatched here tells the host contact who
    sent it for which space, so a silent host that speaks again (a post, a
    config change — not only a sync answer) stops helper escalation at once.
    Events without a space tell it nothing."""
    svc, _ = _make_service(bus=EventBus())
    seen: list[tuple[str, str]] = []

    class _Contact:
        def heard_from(self, space_id: str, instance_id: str) -> None:
            seen.append((space_id, instance_id))

    svc.attach_host_contact(_Contact())
    for space_id in ("s1", None):
        await svc._dispatch_event(
            FederationEvent(
                msg_id=f"m-{space_id}",
                event_type=FederationEventType.SPACE_POST_CREATED,
                from_instance="host-hh",
                to_instance="test-instance",
                timestamp=datetime.now(UTC).isoformat(),
                payload={"post_id": "p1"},
                space_id=space_id,
            )
        )
    assert seen == [("s1", "host-hh")]


async def test_a_dispatched_space_event_has_the_spaces_files_checked():
    """Every verified event of a space (a live row, a sync chunk, a helper's
    catch-up) marks the space for the missing-file check — after its
    handlers ran, so the row is stored. File traffic itself and events
    without a space mark nothing."""
    svc, _ = _make_service(bus=EventBus())
    marked: list[str] = []
    svc.attach_space_applied(marked.append)
    for event_type, space_id in (
        (FederationEventType.SPACE_POST_CREATED, "s1"),
        (FederationEventType.SPACE_SYNC_CHUNK, "s2"),
        (FederationEventType.SPACE_MEDIA_BLOB, "s3"),
        (FederationEventType.SPACE_MEDIA_WANTED, "s4"),
        (FederationEventType.SPACE_POST_CREATED, None),
    ):
        await svc._dispatch_event(
            FederationEvent(
                msg_id=f"m-{space_id}",
                event_type=event_type,
                from_instance="peer",
                to_instance="test-instance",
                timestamp=datetime.now(UTC).isoformat(),
                payload={},
                space_id=space_id,
            )
        )
    assert marked == ["s1", "s2"]


async def test_a_failing_file_check_mark_never_costs_the_event(caplog):
    svc, _ = _make_service(bus=EventBus())

    def _boom(space_id: str) -> None:
        raise RuntimeError("boom")

    svc.attach_space_applied(_boom)
    await svc._dispatch_event(
        FederationEvent(
            msg_id="m",
            event_type=FederationEventType.SPACE_POST_CREATED,
            from_instance="peer",
            to_instance="test-instance",
            timestamp=datetime.now(UTC).isoformat(),
            payload={},
            space_id="s1",
        )
    )
    assert "marking space s1" in caplog.text


async def test_dispatch_space_member_joined():
    """SPACE_MEMBER_JOINED dispatch logs without error."""
    bus = EventBus()
    svc, _ = _make_service(bus=bus)
    from socialhome.domain.federation import FederationEvent, FederationEventType

    event = FederationEvent(
        msg_id="m5",
        event_type=FederationEventType.SPACE_MEMBER_JOINED,
        from_instance="peer",
        to_instance="test-instance",
        timestamp=datetime.now(UTC).isoformat(),
        payload={"user_id": "u1"},
        space_id="s1",
    )
    await svc._dispatch_event(event)


async def test_dispatch_space_config_changed():
    """SPACE_CONFIG_CHANGED publishes SpaceConfigChanged event."""
    bus = EventBus()
    svc, _ = _make_service(bus=bus)
    events_seen = []
    from socialhome.domain.events import SpaceConfigChanged

    async def on_config(e):
        events_seen.append(e)

    bus.subscribe(SpaceConfigChanged, on_config)

    from socialhome.domain.federation import FederationEvent, FederationEventType

    event = FederationEvent(
        msg_id="m6",
        event_type=FederationEventType.SPACE_CONFIG_CHANGED,
        from_instance="peer",
        to_instance="test-instance",
        timestamp=datetime.now(UTC).isoformat(),
        payload={"sequence": 5, "name": "Updated"},
        space_id="s1",
    )
    await svc._dispatch_event(event)
    assert len(events_seen) == 1
    assert events_seen[0].sequence == 5


async def test_dispatch_dm_message():
    """DM_MESSAGE dispatch logs without error."""
    bus = EventBus()
    svc, _ = _make_service(bus=bus)
    from socialhome.domain.federation import FederationEvent, FederationEventType

    event = FederationEvent(
        msg_id="m7",
        event_type=FederationEventType.DM_MESSAGE,
        from_instance="peer",
        to_instance="test-instance",
        timestamp=datetime.now(UTC).isoformat(),
        payload={"content": "hi"},
    )
    await svc._dispatch_event(event)


async def test_dispatch_presence_updated():
    """PRESENCE_UPDATED dispatch logs without error."""
    bus = EventBus()
    svc, _ = _make_service(bus=bus)
    from socialhome.domain.federation import FederationEvent, FederationEventType

    event = FederationEvent(
        msg_id="m8",
        event_type=FederationEventType.PRESENCE_UPDATED,
        from_instance="peer",
        to_instance="test-instance",
        timestamp=datetime.now(UTC).isoformat(),
        payload={"state": "home"},
    )
    await svc._dispatch_event(event)


async def test_dispatch_pairing_event():
    """Pairing lifecycle events dispatch without error."""
    bus = EventBus()
    svc, _ = _make_service(bus=bus)
    from socialhome.domain.federation import FederationEvent, FederationEventType

    for etype in [
        FederationEventType.PAIRING_INTRO,
        FederationEventType.PAIRING_ACCEPT,
        FederationEventType.PAIRING_CONFIRM,
        FederationEventType.UNPAIR,
    ]:
        event = FederationEvent(
            msg_id=f"pair-{etype.value}",
            event_type=etype,
            from_instance="peer",
            to_instance="test-instance",
            timestamp=datetime.now(UTC).isoformat(),
            payload={},
        )
        await svc._dispatch_event(event)


async def test_dispatch_unknown_event():
    """Unknown event type is logged but doesn't crash."""
    bus = EventBus()
    svc, _ = _make_service(bus=bus)
    from socialhome.domain.federation import FederationEvent, FederationEventType

    event = FederationEvent(
        msg_id="m-unknown",
        event_type=FederationEventType.NETWORK_SYNC,
        from_instance="peer",
        to_instance="test-instance",
        timestamp=datetime.now(UTC).isoformat(),
        payload={},
    )
    await svc._dispatch_event(event)


# ─── Binary media channel (fed-media-v1) ───────────────────────────────────
#
# These exercise send_media_chunk (sender) + handle_inbound_media_frame
# (receiver) end-to-end across two services A→B that share a session key,
# plus the §24.11 + per-chunk-binding negative paths.

import hashlib
import types

import nbjson

from socialhome.crypto import b64url_encode as _b64url_encode


class _CaptureMediaTransport:
    """Stub transport: records the binary media frame and the JSON
    fallback envelope so a test can see which path the sender chose."""

    def __init__(self) -> None:
        self.media: tuple[dict, bytes] | None = None
        self.json_envelopes: list[dict] = []
        self.media_ready = True
        self.media_returns = True
        self.max_message_size: int | None = None

    def is_media_ready(self, instance_id: str) -> bool:
        return self.media_ready

    def is_ready(self, instance_id: str) -> bool:
        return False  # no direct link to a rowless household here

    def media_max_message_size(self, instance_id: str) -> int | None:
        return self.max_message_size

    async def send_media(self, *, instance, header_dict, payload_bytes) -> bool:
        self.media = (header_dict, payload_bytes)
        return self.media_returns

    async def send(self, *, instance, envelope_dict):
        self.json_envelopes.append(envelope_dict)
        return types.SimpleNamespace(ok=True, via="rtc", status_code=None, error=None)

    async def wait_media_room(self, instance_id: str, *, timeout_s: float) -> bool:
        self.waited = timeout_s
        return self.media_ready and self.room

    room = True
    waited: float | None = None


def _svc_with(own_kp, repo, km) -> FederationService:
    return FederationService(
        db=MagicMock(),
        federation_repo=repo,
        outbox_repo=InMemoryOutboxRepo(),
        key_manager=km,
        bus=EventBus(),
        own_instance_id=derive_instance_id(own_kp.public_key),
        own_identity_seed=own_kp.private_key,
        own_identity_pk=own_kp.public_key,
        http_client=None,
    )


def _paired(*, peer_proto_version: int = FederationCapability.MIN_FOR_MEDIA_CHANNEL):
    """Two services A and B that share a session key and each list the
    other as a CONFIRMED peer. A's transport is a capture stub."""
    import os

    a_kp = generate_identity_keypair()
    b_kp = generate_identity_keypair()
    a_id = derive_instance_id(a_kp.public_key)
    b_id = derive_instance_id(b_kp.public_key)
    session = os.urandom(32)
    km_a = _make_kek_manager()
    km_b = _make_kek_manager()
    repo_a = InMemoryFederationRepo()
    repo_b = InMemoryFederationRepo()

    inst_b_for_a, _ = _make_remote_instance(km_a, peer_kp=b_kp, session_key=session)
    repo_a._instances[b_id] = dataclasses.replace(
        inst_b_for_a, proto_version=peer_proto_version
    )
    inst_a_for_b, _ = _make_remote_instance(km_b, peer_kp=a_kp, session_key=session)
    repo_b._instances[a_id] = inst_a_for_b

    svc_a = _svc_with(a_kp, repo_a, km_a)
    svc_b = _svc_with(b_kp, repo_b, km_b)
    cap = _CaptureMediaTransport()
    svc_a.attach_transport(cap)

    captured: list = []

    async def _record(event):
        captured.append(event)

    svc_b._event_registry.register(FederationEventType.DM_MEDIA_BLOB, _record)
    svc_b._event_registry.register(FederationEventType.SPACE_MEDIA_BLOB, _record)

    return types.SimpleNamespace(
        a_kp=a_kp,
        b_kp=b_kp,
        a_id=a_id,
        b_id=b_id,
        session=session,
        svc_a=svc_a,
        svc_b=svc_b,
        repo_a=repo_a,
        repo_b=repo_b,
        cap=cap,
        received=captured,
    )


def _make_frame(
    p,
    *,
    event_type=FederationEventType.DM_MEDIA_BLOB,
    payload=None,
    raw=b"the full media bytes",
    suite=MEDIA_AEAD_SUITE_AESGCM_256,
    sha_override=None,
    corrupt_sig=False,
    space_id=None,
) -> tuple[bytes, bytes]:
    """Build a media frame (header_bytes, payload_bytes) signed by A, the
    way the production sender would, with knobs for the negative paths."""
    enc_a = FederationEncoder(p.a_kp.private_key)
    sha = sha_override or _b64url_encode(hashlib.sha256(raw).digest())
    meta = {**(payload or {"media_blob_id": "m1", "message_id": "m1"})}
    meta["chunk_sha256"] = sha
    meta["media_aead_suite"] = suite
    encrypted_payload = enc_a.encrypt_payload(nbjson.dumps(meta).decode(), p.session)
    envelope = {
        "msg_id": str(uuid.uuid4()),
        "event_type": event_type.value,
        "from_instance": p.a_id,
        "to_instance": p.b_id,
        "timestamp": datetime.now(UTC).isoformat(),
        "encrypted_payload": encrypted_payload,
        "space_id": space_id,
        "proto_version": 1,
        "sig_suite": "ed25519",
    }
    envelope_bytes = nbjson.dumps(envelope)
    envelope["signatures"] = enc_a.sign_envelope_all(envelope_bytes, suite="ed25519")
    if corrupt_sig:
        envelope["signatures"]["ed25519"] = b64url_encode(b"\x00" * 64)
    payload_bytes = enc_a.encrypt_bytes(raw, p.session)
    return nbjson.dumps(envelope), payload_bytes


@pytest.mark.asyncio
async def test_send_media_chunk_uses_binary_when_peer_supports():
    """CONFIRMED v_14 peer with an open channel → binary frame, no base64."""
    p = _paired()
    raw = b"\x89PNG\r\n" + b"binary-payload" * 50
    result = await p.svc_a.send_media_chunk(
        to_instance_id=p.b_id,
        event_type=FederationEventType.DM_MEDIA_BLOB,
        payload={
            "media_blob_id": "m1",
            "message_id": "m1",
            "chunk_index": 0,
            "chunk_count": 1,
            "final": True,
        },
        raw_chunk=raw,
    )
    assert result.ok
    assert p.cap.json_envelopes == []  # JSON path NOT used
    assert p.cap.media is not None
    header, payload_bytes = p.cap.media
    # Payload is raw AEAD bytes (nonce+ct+tag), not base64.
    assert len(payload_bytes) == 12 + len(raw) + 16
    assert p.svc_b._encoder.decrypt_bytes(payload_bytes, p.session) == raw
    # Header is a normal signed envelope; metadata carries the binding +
    # suite and NOT the bytes.
    assert header["event_type"] == "dm_media_blob"
    assert header["from_instance"] == p.a_id
    assert header["proto_version"] == 1
    assert "signatures" in header
    meta = nbjson.loads(
        p.svc_b._encoder.decrypt_payload(header["encrypted_payload"], p.session)
    )
    assert "bytes_b64" not in meta
    assert meta["media_aead_suite"] == MEDIA_AEAD_SUITE_AESGCM_256
    assert meta["chunk_sha256"] == _b64url_encode(hashlib.sha256(raw).digest())


_PIECE_META = {
    "space_id": "sp",
    "piece": {"blob": "a" * 64, "proof": "p"},
    "chunk_index": 0,
    "chunk_count": 1,
    "final": True,
}


class _DirectTransport(_CaptureMediaTransport):
    """Every leg of a direct exchange, recorded: the channel, the HTTPS
    inbox (a paired URL or an announced web address) and the GFS relay."""

    def __init__(self) -> None:
        super().__init__()
        self.https: list[tuple[str, str | None]] = []
        self.https_ok = True
        self.relayed: list[str] = []
        self.relay_ok = True
        #: The receiving household's key: the inbox's receipt (I3).
        self.prove: bytes | None = None
        #: Relay answers in order before ``relay_ok`` (I4).
        self.relay_answers: list[tuple[bool, int | None]] = []
        #: A failed HTTPS answer's status (default 503).
        self.https_fail_status: int | None = 503
        #: Probes sent to an announced web address (round 6), and the
        #: envelopes they carried.
        self.probes: list[str] = []
        self.probe_envelopes: list[dict] = []
        #: Held until set (``None``: answered at once).
        self.probe_gate: asyncio.Event | None = None

    async def send_web_probe(self, *, instance, envelope_dict, web_address):
        self.probes.append(web_address)
        self.probe_envelopes.append(envelope_dict)
        if self.probe_gate is not None:
            await self.probe_gate.wait()
        receipt = None
        if self.prove is not None:
            receipt = web_receipt(self.prove, envelope_dict["msg_id"])
        return MediaPostResult(
            ok=self.https_ok,
            status_code=200 if self.https_ok else self.https_fail_status,
            receipt=receipt,
        )

    async def send_media_https(
        self, *, instance, header_dict, payload_bytes, web_address=None
    ):
        self.https.append((instance.remote_inbox_url, web_address))
        receipt = None
        if self.prove is not None:
            receipt = web_receipt(self.prove, header_dict["msg_id"])
        return MediaPostResult(
            ok=self.https_ok,
            status_code=200 if self.https_ok else self.https_fail_status,
            receipt=receipt,
        )

    async def relay_media_ready(self, instance):
        return True

    async def send_media_relay(self, *, instance, header_dict, payload_bytes):
        self.relayed.append(instance.id)
        if self.relay_answers:
            return self.relay_answers.pop(0)
        return self.relay_ok, 202 if self.relay_ok else 503


def _direct_pair(*, seat=False, channel=True):
    p = _paired(peer_proto_version=OURS)
    cap = _DirectTransport()
    cap.media_ready = channel
    p.svc_a.attach_transport(cap)
    p.cap = cap
    if seat:
        p.repo_a._instances[p.b_id] = dataclasses.replace(
            p.repo_a._instances[p.b_id],
            source=InstanceSource.SPACE_SESSION,
            remote_inbox_url="",
            relay_via="https://gfs.example.org",
        )
    return p


async def _direct_send(p, raw=b"sealed-piece" * 40, *, relay_wait_s=None):
    return await p.svc_a.send_media_direct(
        to_instance_id=p.b_id,
        event_type=FederationEventType.SPACE_MEDIA_BLOB,
        payload=_PIECE_META,
        raw_chunk=raw,
        space_id="sp",
        timeout_s=7.0,
        relay_wait_s=relay_wait_s,
    )


@pytest.mark.asyncio
async def test_a_throttled_relay_chunk_is_waited_out_within_its_budget(monkeypatch):
    """Fable round 3, I4: a GFS 429 on the relay leg of a direct exchange
    is waited out in short steps within the chunk's budget — the piece is
    not cut mid-way."""
    monkeypatch.setattr(federation_service_mod, "RELAY_THROTTLE_RETRY_S", 0.01)
    p = _direct_pair(seat=True, channel=False)
    p.cap.relay_answers = [(False, 429), (False, 429)]
    assert await _direct_send(p, relay_wait_s=1.0) == "gfs_relay"
    assert p.cap.relayed == [p.b_id] * 3


@pytest.mark.asyncio
async def test_a_throttled_chunk_reserves_the_pacer_once(monkeypatch):
    """Round-4 M7: the chunk's bytes are reserved once — its 429 retries
    do not push every later chunk further back."""
    monkeypatch.setattr(federation_service_mod, "RELAY_THROTTLE_RETRY_S", 0.01)
    p = _direct_pair(seat=True, channel=False)
    reserved: list[int] = []

    class _CountingPacer(RelayPacer):
        __slots__ = ()

        def reserve(self, size: int, *, max_wait_s: float) -> float | None:
            reserved.append(size)
            return 0.0

    p.svc_a._relay_pacer = _CountingPacer()
    p.cap.relay_answers = [(False, 429), (False, 429)]
    assert await _direct_send(p, relay_wait_s=1.0) == "gfs_relay"
    assert p.cap.relayed == [p.b_id] * 3
    assert len(reserved) == 1


@pytest.mark.asyncio
async def test_a_relay_that_stays_throttled_gives_up_at_the_budget(monkeypatch):
    monkeypatch.setattr(federation_service_mod, "RELAY_THROTTLE_RETRY_S", 0.01)
    p = _direct_pair(seat=True, channel=False)
    p.cap.relay_ok = False
    p.cap.relay_answers = [(False, 429)] * 1000
    assert await _direct_send(p, relay_wait_s=0.05) is None
    assert 1 < len(p.cap.relayed) < 1000
    # Without a budget (the outbox's own sends) a 429 is answered at once.
    q = _direct_pair(seat=True, channel=False)
    q.cap.relay_answers = [(False, 429)]
    assert await _direct_send(q) is None
    assert q.cap.relayed == [q.b_id]


@pytest.mark.asyncio
async def test_the_relay_leg_is_paced_to_the_gfs_media_budget():
    """The relay leg reserves its bytes first: a chunk that would wait
    longer than its budget is not sent at all."""
    p = _direct_pair(seat=True, channel=False)
    p.svc_a._relay_pacer = RelayPacer(bytes_per_s=1024)
    raw = b"x" * 4096
    assert await _direct_send(p, raw=raw, relay_wait_s=0.5) == "gfs_relay"
    assert await _direct_send(p, raw=raw, relay_wait_s=0.5) is None
    assert p.cap.relayed == [p.b_id]


ANNOUNCED = "https://b.example.org/federation/inbox/seat-b"


@pytest.mark.asyncio
@pytest.mark.security
async def test_send_media_direct_takes_the_link_first():
    """Owner 2026-11-28 (decision B): (1) the direct WebRTC link — waiting
    for room on its media channel — and nothing else when it takes it."""
    p = _direct_pair()
    assert await _direct_send(p) == "rtc"
    assert p.cap.media is not None and p.cap.waited == 7.0
    assert p.cap.https == [] and p.cap.relayed == [] and p.cap.json_envelopes == []


@pytest.mark.asyncio
@pytest.mark.security
async def test_send_media_direct_then_a_paired_households_web_address():
    """(2) no link: the paired household's own inbox URL, binary over HTTPS
    — never a JSON chunk."""
    p = _direct_pair(channel=False)
    assert await _direct_send(p) == "https"
    assert p.cap.https == [("http://peer.example.com/fed/inbox", None)]
    assert p.cap.json_envelopes == [] and p.cap.relayed == []


@pytest.mark.asyncio
@pytest.mark.security
async def test_send_media_direct_to_a_seat_takes_its_announced_address():
    """(2) for a household met through a GFS: the web address it announced
    for itself (decision C), before the relay."""
    p = _direct_pair(seat=True, channel=False)
    p.cap.prove = p.session
    assert await p.svc_a.note_web_address(p.b_id, ANNOUNCED)
    assert await _direct_send(p) == "https"
    # Round 6: one probe proved it first — a small sealed capabilities
    # envelope, never the media.
    assert p.cap.probes == [ANNOUNCED]
    probe = p.cap.probe_envelopes[0]
    assert probe["event_type"] == "instance_capabilities_updated"
    assert probe["to_instance"] == p.b_id and "signatures" in probe
    assert p.cap.https == [("", ANNOUNCED)]
    assert p.cap.relayed == [] and p.cap.json_envelopes == []
    # Proven: the next chunk goes straight there.
    assert await _direct_send(p) == "https"
    assert p.cap.probes == [ANNOUNCED] and len(p.cap.https) == 2


@pytest.mark.asyncio
@pytest.mark.security
async def test_concurrent_chunks_wait_for_one_probe_and_no_media_goes_first():
    """Round-6 M-a: chunks racing for an unproven address share ONE probe;
    not one media POST goes there before the receipt checked."""
    p = _direct_pair(seat=True, channel=False)
    p.cap.prove = p.session
    p.cap.probe_gate = asyncio.Event()
    assert await p.svc_a.note_web_address(p.b_id, ANNOUNCED)
    sends = [asyncio.create_task(_direct_send(p)) for _ in range(8)]
    for _ in range(5):
        await asyncio.sleep(0)
    assert p.cap.probes == [ANNOUNCED]
    assert p.cap.https == [] and p.cap.relayed == []
    p.cap.probe_gate.set()
    assert await asyncio.gather(*sends) == ["https"] * 8
    assert p.cap.probes == [ANNOUNCED] and len(p.cap.https) == 8


@pytest.mark.asyncio
@pytest.mark.security
async def test_a_proven_address_answering_without_a_receipt_is_refused():
    """I3 still holds after the proof: a media answer without a valid
    receipt refuses the address."""
    p = _direct_pair(seat=True, channel=False)
    p.cap.prove = p.session
    assert await p.svc_a.note_web_address(p.b_id, ANNOUNCED)
    assert await _direct_send(p) == "https"
    p.cap.prove = b"k" * 32
    assert await _direct_send(p) == "gfs_relay"
    assert p.svc_a._web_addresses.get(p.b_id) is None
    assert not await p.svc_a.note_web_address(p.b_id, ANNOUNCED)


@pytest.mark.asyncio
@pytest.mark.security
@pytest.mark.parametrize("prove", [None, b"k" * 32], ids=["no-receipt", "wrong-key"])
async def test_an_announced_address_that_cannot_prove_the_household_is_refused(
    prove,
):
    """Fable round 3, I3: any endpoint answering 2xx (a reflector, another
    service) is not the household's — without a receipt under the pair's
    session key the chunk goes over the relay, the address is refused for
    that household, and nothing marks the household reachable."""
    p = _direct_pair(seat=True, channel=False)
    p.cap.prove = prove
    assert await p.svc_a.note_web_address(p.b_id, ANNOUNCED)
    assert await _direct_send(p) == "gfs_relay"
    # Round 6: only the probe went there — no media byte.
    assert p.cap.probes == [ANNOUNCED] and p.cap.https == []
    assert p.cap.relayed == [p.b_id]
    assert p.b_id not in p.repo_a.reachable_calls
    # Never POSTed there again — and not taken again when re-announced.
    assert await _direct_send(p) == "gfs_relay"
    assert len(p.cap.probes) == 1
    assert not await p.svc_a.note_web_address(p.b_id, ANNOUNCED)


@pytest.mark.asyncio
@pytest.mark.security
@pytest.mark.parametrize("status", [400, 401, 403, 404, 405, 413])
async def test_an_announced_address_that_refuses_the_body_is_refused(status):
    """Round-4 M2: an endpoint that is not an inbox (another service the
    announcement aimed us at) mostly answers 4xx, not 2xx — that proves
    nothing either: the address is refused for the household like a 2xx
    without a receipt — once proven (round 6), a 4xx refuses it too."""
    p = _direct_pair(seat=True, channel=False)
    p.cap.prove = p.session
    assert await p.svc_a.note_web_address(p.b_id, ANNOUNCED)
    assert await _direct_send(p) == "https"
    p.cap.https_ok, p.cap.https_fail_status = False, status
    assert await _direct_send(p) == "gfs_relay"
    assert await _direct_send(p) == "gfs_relay"
    assert len(p.cap.https) == 2
    assert not await p.svc_a.note_web_address(p.b_id, ANNOUNCED)


@pytest.mark.asyncio
@pytest.mark.security
@pytest.mark.parametrize("status", [429, 500, 503, None])
async def test_an_unproven_address_is_refused_on_any_answer_without_a_receipt(
    status,
):
    """Round-5 I1: until an address has proven the household once, any
    answer but a valid receipt refuses it — a third party answering 429 or
    5xx would otherwise be POSTed again on every backoff round."""
    p = _direct_pair(seat=True, channel=False)
    p.cap.https_ok, p.cap.https_fail_status = False, status
    assert await p.svc_a.note_web_address(p.b_id, ANNOUNCED)
    assert await _direct_send(p) == "gfs_relay"
    assert p.svc_a._web_addresses.get(p.b_id) is None
    assert await _direct_send(p) == "gfs_relay"
    assert p.cap.probes == [ANNOUNCED] and p.cap.https == []


@pytest.mark.asyncio
@pytest.mark.security
@pytest.mark.parametrize("status", [429, 500, 503, None])
async def test_a_proven_inbox_that_is_busy_or_down_keeps_its_address(status):
    """Once its receipt checked, a busy (429) or down (5xx / no answer)
    inbox is backed off, not refused."""
    p = _direct_pair(seat=True, channel=False)
    p.cap.prove = p.session
    assert await p.svc_a.note_web_address(p.b_id, ANNOUNCED)
    assert await _direct_send(p) == "https"
    p.cap.https_ok, p.cap.https_fail_status = False, status
    assert await _direct_send(p) == "gfs_relay"
    assert p.svc_a._web_addresses.get(p.b_id) == ANNOUNCED
    assert p.svc_a._web_addresses.proven(p.b_id, ANNOUNCED)


@pytest.mark.asyncio
@pytest.mark.security
async def test_a_household_that_pairs_later_drops_its_announced_address():
    """M3: the announced address is a seat's only — checked at use, so a
    household that is paired by now takes its pairing's inbox URL."""
    p = _direct_pair(seat=True, channel=False)
    p.cap.prove = p.session
    assert await p.svc_a.note_web_address(p.b_id, ANNOUNCED)
    p.repo_a._instances[p.b_id] = dataclasses.replace(
        p.repo_a._instances[p.b_id],
        source=InstanceSource.MANUAL,
        remote_inbox_url="http://peer.example.com/fed/inbox",
    )
    assert await _direct_send(p) == "https"
    assert p.cap.https == [("http://peer.example.com/fed/inbox", None)]


@pytest.mark.asyncio
@pytest.mark.security
async def test_send_media_direct_to_a_seat_without_an_address_takes_the_relay():
    """(3) no link and no web address: one binary frame through the GFS
    relay (v_87) — never JSON."""
    p = _direct_pair(seat=True, channel=False)
    assert await _direct_send(p) == "gfs_relay"
    assert p.cap.https == [] and p.cap.relayed == [p.b_id]
    assert p.cap.json_envelopes == []


@pytest.mark.asyncio
@pytest.mark.security
async def test_send_media_direct_falls_from_a_dead_address_to_the_relay():
    p = _direct_pair(seat=True, channel=False)
    await p.svc_a.note_web_address(p.b_id, ANNOUNCED)
    p.cap.https_ok = False
    assert await _direct_send(p)
    assert p.cap.probes == [ANNOUNCED] and p.cap.https == []
    assert p.cap.relayed == [p.b_id]


@pytest.mark.asyncio
@pytest.mark.security
async def test_send_media_direct_reports_a_chunk_no_leg_took():
    """Nothing took it (relay refused): ``False`` — the caller stops; no
    JSON chunk is ever tried."""
    p = _direct_pair(seat=True, channel=False)
    p.cap.relay_ok = False
    assert not await _direct_send(p)
    assert p.cap.json_envelopes == []


@pytest.mark.asyncio
@pytest.mark.security
async def test_a_full_link_goes_on_to_the_next_leg():
    p = _direct_pair()
    p.cap.room = False
    p.cap.media_returns = False
    assert await _direct_send(p)
    assert p.cap.https == [("http://peer.example.com/fed/inbox", None)]


@pytest.mark.asyncio
@pytest.mark.security
async def test_a_web_address_is_kept_for_a_seat_only():
    """Decision C: only a confirmed seat's own announcement is kept — a
    paired household's address is its row's inbox URL, never replaced by
    an announcement; a bad address is never kept."""
    p = _direct_pair()
    assert not await p.svc_a.note_web_address(p.b_id, ANNOUNCED)
    assert not await p.svc_a.note_web_address("stranger", ANNOUNCED)
    seat = _direct_pair(seat=True)
    assert not await seat.svc_a.note_web_address(
        seat.b_id, "https://10.0.0.2/federation/inbox/x"
    )
    assert not await seat.svc_a.note_web_address(seat.b_id, None)
    assert await seat.svc_a.note_web_address(seat.b_id, ANNOUNCED)


@pytest.mark.asyncio
@pytest.mark.security
async def test_our_web_address_goes_to_a_seat_only_and_only_a_public_https_one():
    p = _direct_pair(seat=True)

    async def _base():
        return "https://a.example.org/federation/inbox"

    assert await p.svc_a.own_web_address(p.b_id) is None  # no base wired
    p.svc_a.attach_web_base(_base)
    seat_inbox = p.repo_a._instances[p.b_id].local_inbox_id
    assert (
        await p.svc_a.own_web_address(p.b_id)
        == f"https://a.example.org/federation/inbox/{seat_inbox}"
    )
    assert await p.svc_a.own_web_address("stranger") is None
    paired = _direct_pair()
    paired.svc_a.attach_web_base(_base)
    assert await paired.svc_a.own_web_address(paired.b_id) is None

    async def _lan():
        return "http://192.168.1.5:8099/federation/inbox"

    p.svc_a.attach_web_base(_lan)
    assert await p.svc_a.own_web_address(p.b_id) is None

    async def _idn():
        return "https://bücher.example/federation/inbox"

    p.svc_a.attach_web_base(_idn)
    assert (
        await p.svc_a.own_web_address(p.b_id)
        == f"https://xn--bcher-kva.example/federation/inbox/{seat_inbox}"
    )


@pytest.mark.asyncio
async def test_media_frame_round_trip_dispatches_with_raw_bytes():
    """A's binary frame validates on B and dispatches with media_bytes set."""
    p = _paired()
    raw = b"round-trip-bytes" * 64
    await p.svc_a.send_media_chunk(
        to_instance_id=p.b_id,
        event_type=FederationEventType.DM_MEDIA_BLOB,
        payload={"media_blob_id": "m1", "message_id": "m1"},
        raw_chunk=raw,
    )
    header, payload_bytes = p.cap.media
    res = await p.svc_b.handle_inbound_media_frame(
        p.a_id, nbjson.dumps(header), payload_bytes
    )
    assert res == {"status": "ok"}
    assert len(p.received) == 1
    event = p.received[0]
    assert event.event_type is FederationEventType.DM_MEDIA_BLOB
    assert event.media_bytes == raw
    assert event.payload["media_blob_id"] == "m1"


@pytest.mark.asyncio
async def test_space_media_frame_round_trip():
    """SPACE_MEDIA_BLOB rides the same binary path."""
    p = _paired()
    raw = b"space-media" * 32
    await p.svc_a.send_media_chunk(
        to_instance_id=p.b_id,
        event_type=FederationEventType.SPACE_MEDIA_BLOB,
        payload={"filename": "img.webp", "transfer_id": "t1"},
        raw_chunk=raw,
    )
    header, payload_bytes = p.cap.media
    await p.svc_b.handle_inbound_media_frame(
        p.a_id, nbjson.dumps(header), payload_bytes
    )
    assert len(p.received) == 1
    assert p.received[0].event_type is FederationEventType.SPACE_MEDIA_BLOB
    assert p.received[0].media_bytes == raw


@pytest.mark.asyncio
async def test_send_media_chunk_falls_back_when_peer_unsupported():
    """Sub-v_14 peer → JSON send_event path with a base64 bytes_b64."""
    p = _paired(peer_proto_version=1)
    raw = b"fallback-bytes"
    result = await p.svc_a.send_media_chunk(
        to_instance_id=p.b_id,
        event_type=FederationEventType.DM_MEDIA_BLOB,
        payload={"media_blob_id": "m1", "message_id": "m1"},
        raw_chunk=raw,
    )
    assert result.ok
    assert p.cap.media is None  # binary channel NOT used
    assert len(p.cap.json_envelopes) == 1
    # The JSON envelope's encrypted payload carries the base64 bytes.
    env = p.cap.json_envelopes[0]
    meta = nbjson.loads(
        p.svc_b._encoder.decrypt_payload(env["encrypted_payload"], p.session)
    )
    assert base64_b64decode_eq(meta["bytes_b64"], raw)


def base64_b64decode_eq(b64: str, raw: bytes) -> bool:
    import base64 as _b64

    return _b64.b64decode(b64) == raw


@pytest.mark.asyncio
async def test_send_media_chunk_falls_back_when_channel_not_ready():
    """Channel down → JSON path even though the peer supports v_14."""
    p = _paired()
    p.cap.media_ready = False
    result = await p.svc_a.send_media_chunk(
        to_instance_id=p.b_id,
        event_type=FederationEventType.DM_MEDIA_BLOB,
        payload={"media_blob_id": "m1", "message_id": "m1"},
        raw_chunk=b"x",
    )
    assert result.ok
    assert p.cap.media is None
    assert len(p.cap.json_envelopes) == 1


@pytest.mark.asyncio
async def test_media_frame_rejects_sha256_mismatch():
    """Valid GCM payload whose plaintext hash ≠ committed sha256 → reject."""
    p = _paired()
    raw = b"the committed bytes"
    header, _ = _make_frame(p, raw=raw, payload={"media_blob_id": "m1"})
    # Re-encrypt DIFFERENT bytes under the session key — GCM tag is valid
    # but the plaintext no longer matches the signed chunk_sha256.
    other = p.svc_b._encoder.encrypt_bytes(b"tampered different bytes", p.session)
    with pytest.raises(ValueError, match="sha256 mismatch"):
        await p.svc_b.handle_inbound_media_frame(p.a_id, header, other)
    assert p.received == []


@pytest.mark.asyncio
async def test_media_frame_rejects_bad_signature():
    p = _paired()
    header, payload_bytes = _make_frame(p, corrupt_sig=True)
    with pytest.raises(ValueError, match="signature"):
        await p.svc_b.handle_inbound_media_frame(p.a_id, header, payload_bytes)
    assert p.received == []


@pytest.mark.asyncio
async def test_media_frame_rejects_replay():
    p = _paired()
    header, payload_bytes = _make_frame(p, raw=b"once")
    await p.svc_b.handle_inbound_media_frame(p.a_id, header, payload_bytes)
    assert len(p.received) == 1
    with pytest.raises(ValueError, match="[Rr]eplay"):
        await p.svc_b.handle_inbound_media_frame(p.a_id, header, payload_bytes)
    assert len(p.received) == 1  # not dispatched twice


@pytest.mark.asyncio
async def test_media_frame_rejects_unknown_aead_suite():
    p = _paired()
    header, payload_bytes = _make_frame(p, suite="chacha-bogus")
    with pytest.raises(UnsupportedMediaAeadSuite):
        await p.svc_b.handle_inbound_media_frame(p.a_id, header, payload_bytes)
    assert p.received == []


@pytest.mark.asyncio
async def test_send_media_chunk_space_non_confirmed_uses_mesh_fallback():
    """A non-CONFIRMED space target never uses the binary channel; with no
    mesh attached it surfaces not_confirmed (the mesh-fallback path)."""
    p = _paired()
    # Demote the peer to non-CONFIRMED in A's repo.
    p.repo_a._instances[p.b_id] = dataclasses.replace(
        p.repo_a._instances[p.b_id], status=PairingStatus.PENDING_SENT
    )
    result = await p.svc_a.send_media_chunk(
        to_instance_id=p.b_id,
        event_type=FederationEventType.SPACE_MEDIA_BLOB,
        payload={"filename": "f.webp", "transfer_id": "t1"},
        raw_chunk=b"x",
        mesh_fallback=True,
    )
    assert p.cap.media is None  # binary channel never used for non-CONFIRMED
    assert not result.ok
    assert result.error == "not_confirmed"


@pytest.mark.asyncio
async def test_send_media_chunk_too_big_for_the_channel_goes_over_https():
    """Regression: a household advertising a tiny ``a=max-message-size``
    gets inbox-sized chunks (``media_chunk_bytes`` floor); those must go
    over the JSON path, never be attempted as a channel frame."""
    p = _paired()
    p.cap.max_message_size = 16384
    result = await p.svc_a.send_media_chunk(
        to_instance_id=p.b_id,
        event_type=FederationEventType.DM_MEDIA_BLOB,
        payload={"media_blob_id": "m1", "message_id": "m1"},
        raw_chunk=b"x" * HTTPS_CHUNK_BYTES,
    )
    assert result.ok
    assert p.cap.media is None  # the channel was not tried
    assert len(p.cap.json_envelopes) == 1


async def _routed_media_envelope_bytes(chunk_len: int) -> int:
    """Send one ``SPACE_MEDIA_BLOB`` chunk to a mesh-only member through
    the real ``SpaceRoutedHandler`` (real seal + real outer envelope) and
    return the size of the ``SPACE_ROUTED`` body the first hop receives."""
    p = _paired()  # A ↔ B CONFIRMED: B is the first hop.
    target = derive_instance_id(generate_identity_keypair().public_key)
    _priv, target_eph_pub = routed_crypto.generate_ephemeral_keypair()
    route_service, _rh, _d, _s = _make_mesh_pair(
        route=([p.a_id, p.b_id, target], target_eph_pub)
    )
    handler = SpaceRoutedHandler(
        federation_service=p.svc_a,
        federation_repo=p.repo_a,
        event_dispatcher=MagicMock(),
        target_eph_lookup=MagicMock(),
    )
    p.svc_a.attach_mesh(route_service=route_service, routed_handler=handler)
    blob_id = f"{uuid.uuid4().hex}.webp"
    result = await p.svc_a.send_media_chunk(
        to_instance_id=target,
        event_type=FederationEventType.SPACE_MEDIA_BLOB,
        payload={
            "post_id": uuid.uuid4().hex,
            "correlation_id": uuid.uuid4().hex,
            "space_id": uuid.uuid4().hex,
            "blob_id": blob_id,
            "transfer_id": f"{blob_id}:{target}",
            "filename": blob_id,
            "file_size_bytes": 200 * 1024 * 1024,
            "chunk_index": 533,
            "chunk_count": 534,
            "final": False,
        },
        raw_chunk=os.urandom(chunk_len),
        mesh_fallback=True,
    )
    assert result.ok
    assert p.cap.media is None  # a mesh-only member never gets a frame
    [envelope] = p.cap.json_envelopes
    assert envelope["event_type"] == FederationEventType.SPACE_ROUTED.value
    assert envelope["to_instance"] == p.b_id
    return len(dumps_str(envelope).encode())


@pytest.mark.asyncio
async def test_a_routed_media_chunk_fits_the_first_hops_inbox():
    """Regression: a mesh-only space member got 512 KiB chunks; sealed
    inside ``SPACE_ROUTED`` (base64 → seal → base64 → encrypt → base64)
    the envelope was ~1.24 MB, over the first hop's 1 MiB inbox — on
    HTTPS and on the data channel — so pictures never arrived."""
    size = await _routed_media_envelope_bytes(ROUTED_CHUNK_BYTES)
    assert size <= DEFAULT_JSON_MAX_BYTES


@pytest.mark.asyncio
async def test_a_direct_sized_chunk_does_not_fit_when_routed():
    size = await _routed_media_envelope_bytes(HTTPS_CHUNK_BYTES)
    assert size > DEFAULT_JSON_MAX_BYTES


@pytest.mark.asyncio
async def test_mesh_media_chunk_bytes_is_the_routed_size_for_a_mesh_only_member():
    """A target that isn't a CONFIRMED direct peer is reached through
    ``SPACE_ROUTED`` (``send_with_mesh_fallback``), so its chunks are
    routed-sized; a CONFIRMED peer keeps the direct size."""
    p = _paired()
    assert (
        await p.svc_a.mesh_media_chunk_bytes(p.b_id, file_size_bytes=10)
        == HTTPS_CHUNK_BYTES
    )
    p.cap.max_message_size = 262144
    assert (
        await p.svc_a.mesh_media_chunk_bytes(p.b_id, file_size_bytes=10)
        == 262144 - FRAME_OVERHEAD_BYTES
    )
    assert (
        await p.svc_a.mesh_media_chunk_bytes("unknown", file_size_bytes=10)
        == ROUTED_CHUNK_BYTES
    )
    p.repo_a._instances[p.b_id] = dataclasses.replace(
        p.repo_a._instances[p.b_id], status=PairingStatus.PENDING_SENT
    )
    assert (
        await p.svc_a.mesh_media_chunk_bytes(p.b_id, file_size_bytes=10)
        == ROUTED_CHUNK_BYTES
    )
    with pytest.raises(TypeError):
        await p.svc_a.mesh_media_chunk_bytes(p.b_id)  # type: ignore[call-arg]


@pytest.mark.asyncio
async def test_send_media_chunk_that_fits_the_channel_still_uses_it():
    p = _paired()
    p.cap.max_message_size = 262144
    result = await p.svc_a.send_media_chunk(
        to_instance_id=p.b_id,
        event_type=FederationEventType.DM_MEDIA_BLOB,
        payload={"media_blob_id": "m1", "message_id": "m1"},
        raw_chunk=b"x" * (262144 - FRAME_OVERHEAD_BYTES),
    )
    assert result.ok
    assert p.cap.media is not None
    assert p.cap.json_envelopes == []


@pytest.mark.asyncio
async def test_send_media_chunk_falls_back_when_binary_send_returns_false():
    """transport.send_media returns False (channel raced closed / over HWM)
    → transparent JSON fallback."""
    p = _paired()
    p.cap.media_returns = False
    result = await p.svc_a.send_media_chunk(
        to_instance_id=p.b_id,
        event_type=FederationEventType.DM_MEDIA_BLOB,
        payload={"media_blob_id": "m1", "message_id": "m1"},
        raw_chunk=b"bytes",
    )
    assert result.ok
    assert p.cap.media is not None  # binary was attempted
    assert len(p.cap.json_envelopes) == 1  # then fell back to JSON


@pytest.mark.asyncio
async def test_send_media_chunk_falls_back_when_session_key_undecryptable():
    """A corrupt stored session key → binary build fails → JSON fallback
    (which then also fails the key decrypt and reports it)."""
    p = _paired()
    p.repo_a._instances[p.b_id] = dataclasses.replace(
        p.repo_a._instances[p.b_id], key_self_to_remote="not-a-valid-encrypted-key"
    )
    result = await p.svc_a.send_media_chunk(
        to_instance_id=p.b_id,
        event_type=FederationEventType.DM_MEDIA_BLOB,
        payload={"media_blob_id": "m1", "message_id": "m1"},
        raw_chunk=b"bytes",
    )
    assert p.cap.media is None  # binary never shipped a frame
    assert not result.ok
    assert result.error == "key_decrypt_error"


@pytest.mark.asyncio
async def test_handle_inbound_rtc_dispatches_validated_event():
    """The (non-media) RTC entry point validates + dispatches."""
    p = _paired()
    header, _payload = _make_frame(p, payload={"media_blob_id": "m1"})
    res = await p.svc_b.handle_inbound_rtc(p.a_id, header)
    assert res == {"status": "ok"}
    assert len(p.received) == 1


@pytest.mark.asyncio
async def test_media_frame_rejects_corrupt_payload():
    """A payload whose GCM tag fails (tampered ciphertext) → reject."""
    p = _paired()
    header, payload_bytes = _make_frame(p, raw=b"good bytes")
    corrupt = bytearray(payload_bytes)
    corrupt[-1] ^= 0x01  # break the GCM tag
    with pytest.raises(ValueError, match="decrypt media chunk"):
        await p.svc_b.handle_inbound_media_frame(p.a_id, header, bytes(corrupt))
    assert p.received == []


@pytest.mark.asyncio
async def test_media_frame_idempotency_short_circuits_before_assembly():
    """Two frames sharing an idempotency_key: the second is deduped by the
    pipeline (early_response) and never re-dispatched."""
    from socialhome.infrastructure.idempotency import IdempotencyCache

    p = _paired()
    p.svc_b.attach_idempotency_cache(IdempotencyCache(ttl_seconds=60))
    payload = {"media_blob_id": "m1", "idempotency_key": "dedup-key-1"}
    h1, pl1 = _make_frame(p, payload=dict(payload), raw=b"first")
    h2, pl2 = _make_frame(p, payload=dict(payload), raw=b"second")
    r1 = await p.svc_b.handle_inbound_media_frame(p.a_id, h1, pl1)
    r2 = await p.svc_b.handle_inbound_media_frame(p.a_id, h2, pl2)
    assert r1 == {"status": "ok"}
    # Same generic answer as a dispatched frame — the dedupe is not echoed.
    assert r2 == {"status": "ok"}
    assert len(p.received) == 1  # only the first dispatched


# ─── Binary app channel (fed-app-v1) ───────────────────────────────────────────
#
# These exercise send_app_message (sender) + _app_inbound_handler
# (receiver) end-to-end, plus the gating logic (binary vs JSON fallback).


import types as _types


class _CaptureAppTransport(_CaptureMediaTransport):
    """Extends the media stub to also capture app frames."""

    def __init__(self) -> None:
        super().__init__()
        self.app: tuple[dict, bytes] | None = None
        self.app_ready = True
        self.app_returns = True

    def is_app_ready(self, instance_id: str) -> bool:
        return self.app_ready

    async def send_app(self, *, instance, header_dict, payload_bytes) -> bool:
        self.app = (header_dict, payload_bytes)
        return self.app_returns


def _paired_app(*, peer_proto_version: int = FederationCapability.MIN_FOR_APP_CHANNEL):
    """Two services A and B paired for the app-channel tests."""
    import os

    a_kp = generate_identity_keypair()
    b_kp = generate_identity_keypair()
    a_id = derive_instance_id(a_kp.public_key)
    b_id = derive_instance_id(b_kp.public_key)
    session = os.urandom(32)
    km_a = _make_kek_manager()
    km_b = _make_kek_manager()
    repo_a = InMemoryFederationRepo()
    repo_b = InMemoryFederationRepo()

    inst_b_for_a, _ = _make_remote_instance(km_a, peer_kp=b_kp, session_key=session)
    repo_a._instances[b_id] = dataclasses.replace(
        inst_b_for_a, proto_version=peer_proto_version
    )
    inst_a_for_b, _ = _make_remote_instance(km_b, peer_kp=a_kp, session_key=session)
    repo_b._instances[a_id] = inst_a_for_b

    svc_a = _svc_with(a_kp, repo_a, km_a)
    svc_b = _svc_with(b_kp, repo_b, km_b)
    cap = _CaptureAppTransport()
    svc_a.attach_transport(cap)

    captured: list = []

    async def _record(event):
        captured.append(event)

    svc_b._event_registry.register(FederationEventType.APP_MESSAGE, _record)
    svc_b._event_registry.register(FederationEventType.APP_SESSION, _record)

    return _types.SimpleNamespace(
        a_kp=a_kp,
        b_kp=b_kp,
        a_id=a_id,
        b_id=b_id,
        session=session,
        svc_a=svc_a,
        svc_b=svc_b,
        repo_a=repo_a,
        repo_b=repo_b,
        cap=cap,
        received=captured,
    )


from socialhome.federation.app_framing import (
    APP_AEAD_SUITE_AESGCM_256,
    UnsupportedAppAeadSuite,
)


@pytest.mark.asyncio
async def test_send_app_message_uses_binary_when_peer_supports():
    """CONFIRMED v_17 peer with an open app channel → binary frame, not JSON."""
    p = _paired_app()
    app_payload = {"move": "e2e4", "clock": 90}
    result = await p.svc_a.send_app_message(
        to_instance_id=p.b_id,
        app_id="chess",
        session_id="sess-1",
        payload=app_payload,
    )
    assert result.ok
    # JSON path NOT used.
    assert p.cap.json_envelopes == []
    # Binary path was used.
    assert p.cap.app is not None
    header, payload_bytes = p.cap.app
    assert header["event_type"] == "app_message"
    assert header["from_instance"] == p.a_id
    assert header["proto_version"] == 1
    assert "signatures" in header
    # Decrypt the metadata — should have app_id / session_id / aead_suite /
    # payload_sha256 (integrity binding — FIX-I1).
    meta = nbjson.loads(
        p.svc_b._encoder.decrypt_payload(header["encrypted_payload"], p.session)
    )
    assert meta["app_id"] == "chess"
    assert meta["session_id"] == "sess-1"
    assert meta["app_aead_suite"] == APP_AEAD_SUITE_AESGCM_256
    # payload_sha256 must be present and match the decrypted plaintext.
    assert "payload_sha256" in meta
    # Application payload is sealed — decrypt binary payload.
    raw = p.svc_b._encoder.decrypt_bytes(payload_bytes, p.session)
    assert nbjson.loads(raw) == app_payload
    # Verify the sha256 binding.
    import base64 as _b64
    import hashlib as _hashlib

    expected_sha = (
        _b64.urlsafe_b64encode(_hashlib.sha256(raw).digest()).rstrip(b"=").decode()
    )
    assert meta["payload_sha256"] == expected_sha


@pytest.mark.asyncio
async def test_send_app_message_falls_back_to_json_when_peer_unsupported():
    """Sub-v_17 peer → JSON APP_MESSAGE event, payload nested under 'data'."""
    p = _paired_app(peer_proto_version=1)
    app_payload = {"move": "d7d5"}
    result = await p.svc_a.send_app_message(
        to_instance_id=p.b_id,
        app_id="chess",
        session_id="sess-2",
        payload=app_payload,
    )
    assert result.ok
    # Binary path NOT used.
    assert p.cap.app is None
    # JSON path used.
    assert len(p.cap.json_envelopes) == 1
    env = p.cap.json_envelopes[0]
    assert env["event_type"] == "app_message"
    # Decrypt the envelope payload — must contain app_id + session_id + data.
    meta = nbjson.loads(
        p.svc_b._encoder.decrypt_payload(env["encrypted_payload"], p.session)
    )
    assert meta["app_id"] == "chess"
    assert meta["session_id"] == "sess-2"
    assert meta["data"] == app_payload
    # ENCRYPTION-FIRST: the raw payload dict must NOT appear in plaintext in
    # the envelope dict itself.
    # Compare against the whole plaintext payload, not a short word: a short
    # marker turns up by chance in base64 ciphertext and flakes.
    assert nbjson.dumps(app_payload).decode() not in str(
        env.get("encrypted_payload", "")
    )
    # The key fields that the caller passed must not be in any top-level field
    # of the envelope (they should only be inside the ciphertext).
    assert env.get("app_id") is None
    assert env.get("data") is None


@pytest.mark.asyncio
async def test_send_app_message_json_carries_to_user_from_user_routing():
    """to_user/from_user ride the JSON APP_MESSAGE path (binary has no slot)."""
    p = _paired_app(peer_proto_version=1)  # forces JSON path
    result = await p.svc_a.send_app_message(
        to_instance_id=p.b_id,
        app_id="chess",
        session_id="sess-r",
        payload={"move": "e7e5"},
        to_user="bob",
        from_user="alice",
    )
    assert result.ok
    assert p.cap.app is None
    assert len(p.cap.json_envelopes) == 1
    env = p.cap.json_envelopes[0]
    meta = nbjson.loads(
        p.svc_b._encoder.decrypt_payload(env["encrypted_payload"], p.session)
    )
    assert meta["to_user"] == "bob"
    assert meta["from_user"] == "alice"


@pytest.mark.asyncio
async def test_send_app_message_json_omits_routing_when_none():
    """No to_user/from_user supplied → those keys absent from the JSON payload."""
    p = _paired_app(peer_proto_version=1)
    await p.svc_a.send_app_message(
        to_instance_id=p.b_id,
        app_id="chess",
        session_id="sess-r2",
        payload={"move": "e7e5"},
    )
    env = p.cap.json_envelopes[0]
    meta = nbjson.loads(
        p.svc_b._encoder.decrypt_payload(env["encrypted_payload"], p.session)
    )
    assert "to_user" not in meta
    assert "from_user" not in meta
    assert "turn" not in meta


@pytest.mark.asyncio
async def test_send_app_message_json_seals_the_turn_flag():
    """``turn`` (the app says the move hands over the turn) rides the
    sealed APP_MESSAGE payload beside ``to_user`` — never in plaintext."""
    p = _paired_app(peer_proto_version=1)  # forces JSON path
    await p.svc_a.send_app_message(
        to_instance_id=p.b_id,
        app_id="chess",
        session_id="sess-t",
        payload={"move": "e7e5"},
        to_user="bob",
        from_user="alice",
        turn=True,
    )
    env = p.cap.json_envelopes[0]
    assert "turn" not in nbjson.dumps(env).decode()
    meta = nbjson.loads(
        p.svc_b._encoder.decrypt_payload(env["encrypted_payload"], p.session)
    )
    assert meta["turn"] is True


@pytest.mark.asyncio
async def test_app_binary_frame_seals_the_turn_flag():
    """``turn`` rides the binary frame's sealed metadata and reaches the
    receiver; a frame without it reads ``turn=False``."""
    p = _paired_app()
    routings: list[dict] = []

    class _FakeAppFed:
        async def on_inbound_message(
            self, instance_id, app_id, session_id, payload, **routing
        ):
            routings.append(routing)

    p.svc_b.attach_apps(_FakeAppFed())
    await p.svc_a.send_app_message(
        to_instance_id=p.b_id,
        app_id="chess",
        session_id="sess-bin",
        payload={"move": "g1f3"},
        to_user="bob",
        from_user="alice",
        turn=True,
    )
    assert p.cap.json_envelopes == []
    header, payload_bytes = p.cap.app
    # The clear header's keys, not its text: its values hold random base64
    # (signature, nonce) that can spell "turn" by chance.
    assert "turn" not in _all_keys(header)
    meta = nbjson.loads(
        p.svc_b._encoder.decrypt_payload(header["encrypted_payload"], p.session)
    )
    assert meta["turn"] is True
    await p.svc_b._app_inbound_handler(p.a_id, nbjson.dumps(header), payload_bytes)
    assert routings == [{"to_user": "bob", "from_user": "alice", "turn": True}]


@pytest.mark.asyncio
async def test_send_app_message_falls_back_when_channel_not_ready():
    """Channel down → JSON fallback even though peer supports v_17."""
    p = _paired_app()
    p.cap.app_ready = False
    result = await p.svc_a.send_app_message(
        to_instance_id=p.b_id,
        app_id="chess",
        session_id="sess-3",
        payload={"move": "f4"},
    )
    assert result.ok
    assert p.cap.app is None  # binary not attempted
    assert len(p.cap.json_envelopes) == 1


@pytest.mark.asyncio
async def test_send_app_message_falls_back_when_binary_send_returns_false():
    """transport.send_app returns False → JSON fallback."""
    p = _paired_app()
    p.cap.app_returns = False
    result = await p.svc_a.send_app_message(
        to_instance_id=p.b_id,
        app_id="chess",
        session_id="sess-4",
        payload={"x": 1},
    )
    assert result.ok
    assert p.cap.app is not None  # binary was attempted
    assert len(p.cap.json_envelopes) == 1  # then fell back


@pytest.mark.asyncio
async def test_app_inbound_handler_dispatches_to_app_fed():
    """_app_inbound_handler: valid binary frame → on_inbound_message called."""
    import nbjson as _nbjson

    p = _paired_app()

    # Set up a fake app_fed attached to svc_b.
    inbound_calls: list[tuple] = []

    class _FakeAppFed:
        async def on_inbound_message(
            self, instance_id, app_id, session_id, payload, **routing
        ):
            inbound_calls.append((instance_id, app_id, session_id, payload))
            routings.append(routing)

    routings: list[dict] = []
    p.svc_b.attach_apps(_FakeAppFed())

    # Build a valid binary-channel frame from A's perspective.
    await p.svc_a.send_app_message(
        to_instance_id=p.b_id,
        app_id="chess",
        session_id="sess-bin",
        payload={"move": "g1f3"},
    )
    assert p.cap.app is not None
    header, payload_bytes = p.cap.app

    # Feed to svc_b's binary inbound handler.
    await p.svc_b._app_inbound_handler(p.a_id, _nbjson.dumps(header), payload_bytes)
    assert len(inbound_calls) == 1
    inst_id, app_id, session_id, payload = inbound_calls[0]
    assert inst_id == p.a_id
    assert app_id == "chess"
    assert session_id == "sess-bin"
    assert payload == {"move": "g1f3"}
    # No person named by the sender (older shape): household-addressed.
    assert routings == [{"to_user": None, "from_user": None, "turn": False}]


_TO_USER = "bob@binary-frame-test"
_FROM_USER = "alice@binary-frame-test"


def _all_keys(obj: object) -> set[str]:
    """Every dict key in *obj*, recursively — for "this field is not in the
    clear" checks that must not match random base64 in the values."""
    if isinstance(obj, dict):
        out = set(obj)
        for v in obj.values():
            out |= _all_keys(v)
        return out
    if isinstance(obj, list):
        return set().union(*(_all_keys(v) for v in obj)) if obj else set()
    return set()


@pytest.mark.asyncio
async def test_app_binary_frame_carries_the_people_it_is_between():
    """to_user / from_user ride the binary frame's sealed metadata.

    They sit inside the signed + encrypted envelope metadata (never in a
    plaintext field), so the receiver can deliver to the addressed person
    and tell the app who sent the move — same as the JSON path. A receiver
    that predates them reads the metadata with ``.get`` and ignores them.
    """
    p = _paired_app()
    routings: list[dict] = []

    class _FakeAppFed:
        async def on_inbound_message(
            self, instance_id, app_id, session_id, payload, **routing
        ):
            routings.append(routing)

    p.svc_b.attach_apps(_FakeAppFed())
    await p.svc_a.send_app_message(
        to_instance_id=p.b_id,
        app_id="chess",
        session_id="sess-bin",
        payload={"move": "g1f3"},
        to_user=_TO_USER,
        from_user=_FROM_USER,
    )
    assert p.cap.app is not None
    assert p.cap.json_envelopes == []  # the binary path carried it
    header, payload_bytes = p.cap.app
    clear = nbjson.dumps(header).decode()
    # The names carry "@", which base64 never holds, so the random signature
    # and nonce bytes in the clear header can never spell them by chance.
    assert _TO_USER not in clear and _FROM_USER not in clear
    meta = nbjson.loads(
        p.svc_b._encoder.decrypt_payload(header["encrypted_payload"], p.session)
    )
    assert (meta["to_user"], meta["from_user"]) == (_TO_USER, _FROM_USER)

    await p.svc_b._app_inbound_handler(p.a_id, nbjson.dumps(header), payload_bytes)
    assert routings == [{"to_user": _TO_USER, "from_user": _FROM_USER, "turn": False}]


@pytest.mark.asyncio
async def test_app_inbound_handler_rejects_unknown_aead_suite():
    """_app_inbound_handler raises UnsupportedAppAeadSuite for unknown suite."""
    import nbjson as _nbjson

    p = _paired_app()

    class _FakeAppFed:
        async def on_inbound_message(self, *args): ...

    p.svc_b.attach_apps(_FakeAppFed())

    # Build a frame with a bogus suite directly (bypass the normal sender).
    # Reuse the media _make_frame helper structure but for app messages.
    from socialhome.federation.encoder import FederationEncoder

    enc_a = FederationEncoder(p.a_kp.private_key)
    bad_meta = {
        "app_id": "chess",
        "session_id": "s",
        "app_aead_suite": "chacha-bogus",
    }
    encrypted_payload = enc_a.encrypt_payload(
        _nbjson.dumps(bad_meta).decode(), p.session
    )
    envelope = {
        "msg_id": str(uuid.uuid4()),
        "event_type": FederationEventType.APP_MESSAGE.value,
        "from_instance": p.a_id,
        "to_instance": p.b_id,
        "timestamp": datetime.now(UTC).isoformat(),
        "encrypted_payload": encrypted_payload,
        "space_id": None,
        "proto_version": 1,
        "sig_suite": "ed25519",
    }
    env_bytes = nbjson.dumps(envelope)
    envelope["signatures"] = enc_a.sign_envelope_all(env_bytes, suite="ed25519")

    payload_bytes = enc_a.encrypt_bytes(b"{}", p.session)
    with pytest.raises(UnsupportedAppAeadSuite):
        await p.svc_b._app_inbound_handler(
            p.a_id, nbjson.dumps(envelope), payload_bytes
        )


@pytest.mark.asyncio
async def test_app_inbound_handler_rejects_tampered_payload():
    """_app_inbound_handler drops frames whose payload doesn't match payload_sha256.

    This verifies FIX-I1: a relay that splices payload_2 under header_1 is
    rejected because sha256(tampered_payload) != payload_sha256 in the
    signed+encrypted metadata.  The handler logs a warning and returns without
    calling on_inbound_message (i.e. the frame is silently dropped).
    """
    import nbjson as _nbjson

    p = _paired_app()

    inbound_calls: list[tuple] = []

    class _FakeAppFed:
        async def on_inbound_message(
            self, instance_id, app_id, session_id, payload, **routing
        ):
            inbound_calls.append((instance_id, app_id, session_id, payload))

    p.svc_b.attach_apps(_FakeAppFed())

    # Send a legitimate frame from A so we get a valid signed header.
    await p.svc_a.send_app_message(
        to_instance_id=p.b_id,
        app_id="chess",
        session_id="sess-tamper",
        payload={"move": "e2e4"},
    )
    assert p.cap.app is not None
    header, _orig_payload_bytes = p.cap.app

    # Tamper: encrypt a DIFFERENT payload using the same session key, but feed
    # it together with the original signed header whose payload_sha256 binds the
    # original plaintext.  The sha256 of the tampered payload won't match.
    from socialhome.federation.encoder import FederationEncoder

    enc_a = FederationEncoder(p.a_kp.private_key)
    tampered_plaintext = b'{"move": "INJECTED"}'
    tampered_payload_bytes = enc_a.encrypt_bytes(tampered_plaintext, p.session)

    # Feed tampered frame to svc_b — must NOT reach on_inbound_message.
    await p.svc_b._app_inbound_handler(
        p.a_id, _nbjson.dumps(header), tampered_payload_bytes
    )
    assert inbound_calls == [], "tampered payload must be dropped, not delivered"


@pytest.mark.asyncio
async def test_attach_apps_registers_event_handlers():
    """attach_apps registers APP_SESSION + APP_MESSAGE in the event registry."""
    svc, _ = _make_service()

    dispatched: list = []

    class _FakeAppFed:
        async def on_inbound_event(self, event):
            dispatched.append(event)

    svc.attach_apps(_FakeAppFed())

    # Fire a synthetic APP_MESSAGE via _dispatch_event — it should reach app_fed.
    fake_event = MagicMock()
    fake_event.event_type = FederationEventType.APP_MESSAGE
    await svc._event_registry.dispatch(fake_event)
    assert len(dispatched) == 1

    # Fire APP_SESSION.
    fake_event2 = MagicMock()
    fake_event2.event_type = FederationEventType.APP_SESSION
    await svc._event_registry.dispatch(fake_event2)
    assert len(dispatched) == 2


@pytest.mark.asyncio
async def test_app_inbound_handler_no_op_when_no_app_fed_attached():
    """_app_inbound_handler is a no-op when app_fed is not attached."""
    p = _paired_app()
    # svc_b has no attach_apps called
    # Should complete without error.
    await p.svc_b._app_inbound_handler(p.a_id, b"{}", b"")
    # No dispatch raised


# ─── resign_for_redelivery (outbox redelivery re-stamp/re-sign) ────────────


def _build_stored_envelope(svc, peer_kp, *, timestamp_iso, msg_id="msg-fixed-1"):
    """Build a fully-signed stored envelope the way send_event would,
    but with a caller-chosen timestamp so a test can age it.

    Mirrors the canonical verifier field order so the produced
    signature verifies against ``make_verify_signature``.
    """
    import nbjson

    envelope_dict = {
        "msg_id": msg_id,
        "event_type": FederationEventType.SPACE_DISSOLVED.value,
        "from_instance": svc._own_instance_id,
        "to_instance": derive_instance_id(peer_kp.public_key),
        "timestamp": timestamp_iso,
        "encrypted_payload": "nonce123:ciphertextABC",
        "space_id": "space-xyz",
        "proto_version": 1,
        "sig_suite": "ed25519",
    }
    envelope_bytes = nbjson.dumps(envelope_dict)
    envelope_dict["signatures"] = svc._encoder.sign_envelope_all(
        envelope_bytes, suite="ed25519"
    )
    return envelope_dict


def test_resign_for_redelivery_refreshes_timestamp_keeps_identity():
    """resign_for_redelivery: fresh timestamp, same msg_id /
    encrypted_payload / sig_suite / space_id, non-empty signatures."""
    svc, _own_kp = _make_service()
    peer_kp = generate_identity_keypair()
    stale_iso = (datetime.now(UTC) - timedelta(minutes=10)).isoformat()
    stored = _build_stored_envelope(svc, peer_kp, timestamp_iso=stale_iso)
    payload_json = _dumps(stored)

    out = svc.resign_for_redelivery(payload_json)
    parsed = _loads(out)

    # msg_id / encrypted_payload / sig_suite / space_id preserved.
    assert parsed["msg_id"] == stored["msg_id"]
    assert parsed["encrypted_payload"] == stored["encrypted_payload"]
    assert parsed["sig_suite"] == stored["sig_suite"]
    assert parsed["space_id"] == stored["space_id"]
    assert parsed["event_type"] == stored["event_type"]
    assert parsed["from_instance"] == stored["from_instance"]
    assert parsed["to_instance"] == stored["to_instance"]

    # Fresh timestamp: within a couple of seconds of now.
    new_ts = datetime.fromisoformat(parsed["timestamp"])
    skew = abs((datetime.now(UTC) - new_ts).total_seconds())
    assert skew < 5, f"expected fresh timestamp, skew was {skew}s"

    # Non-empty signatures map with the ed25519 entry.
    assert parsed["signatures"]
    assert "ed25519" in parsed["signatures"]
    # And the timestamp actually changed.
    assert parsed["timestamp"] != stored["timestamp"]


def test_resign_for_redelivery_preserves_msg_id_for_replay_dedup():
    """The re-signed envelope keeps the exact original msg_id so the
    receiver's replay cache still dedupes a genuinely-redelivered event."""
    svc, _ = _make_service()
    peer_kp = generate_identity_keypair()
    stale_iso = (datetime.now(UTC) - timedelta(minutes=10)).isoformat()
    stored = _build_stored_envelope(
        svc, peer_kp, timestamp_iso=stale_iso, msg_id="unique-msg-id-42"
    )
    out = svc.resign_for_redelivery(_dumps(stored))
    assert _loads(out)["msg_id"] == "unique-msg-id-42"


@pytest.mark.asyncio
async def test_resign_for_redelivery_passes_real_inbound_timestamp_and_sig():
    """END-TO-END guarantee: a stale stored envelope is rejected by the
    real §24.11 timestamp step (proving the bug), and after
    resign_for_redelivery it passes BOTH the real timestamp step AND the
    real signature-verify step in the verifier's canonical field order.

    This is the canonicalization tripwire: if resign_for_redelivery's
    field order drifts from inbound_validator's envelope_for_verify, the
    signature verification below fails.
    """
    import nbjson

    from socialhome.federation.inbound_validator import (
        InboundContext,
        make_check_timestamp,
        make_verify_signature,
    )

    svc, own_kp = _make_service()
    peer_kp = generate_identity_keypair()

    # Build a stale (10-minute-old) signed envelope exactly as the outbox
    # would have stored it from the original send_event call.
    stale_iso = (datetime.now(UTC) - timedelta(minutes=10)).isoformat()
    stored = _build_stored_envelope(svc, peer_kp, timestamp_iso=stale_iso)
    payload_json = _dumps(stored)

    ts_step = make_check_timestamp()

    # (a) The STALE original is rejected by the real timestamp step.
    stale_ctx = InboundContext()
    stale_ctx.envelope = stored
    with pytest.raises(ValueError, match="Timestamp skew"):
        await ts_step(stale_ctx)

    # Re-stamp + re-sign for redelivery.
    resigned_json = svc.resign_for_redelivery(payload_json)
    resigned = _loads(resigned_json)

    # (b1) The re-signed envelope passes the real timestamp step.
    fresh_ctx = InboundContext()
    fresh_ctx.envelope = resigned
    await ts_step(fresh_ctx)  # must not raise

    # (b2) The re-signed envelope passes the real signature-verify step
    # against the signer's (our) public key, in the verifier's canonical
    # field order. We use a verifier-side encoder + an _InboxInstance-like
    # wrapper carrying the signer's from_instance + public key.
    class _SignerInstance:
        from_instance = svc._own_instance_id
        remote_identity_pk = own_kp.public_key.hex()
        remote_pq_identity_pk = None

    verifier_encoder = FederationEncoder(generate_identity_keypair().private_key)
    sig_step = make_verify_signature(encoder=verifier_encoder)
    sig_ctx = InboundContext()
    sig_ctx.envelope = resigned
    sig_ctx.instance = _SignerInstance()
    await sig_step(sig_ctx)  # must not raise → signature valid in canonical order

    # Sanity: the canonical bytes the verifier reconstructs match what we
    # signed (independent cross-check of field order).
    envelope_for_verify = {
        "msg_id": resigned["msg_id"],
        "event_type": resigned["event_type"],
        "from_instance": resigned["from_instance"],
        "to_instance": resigned["to_instance"],
        "timestamp": resigned["timestamp"],
        "encrypted_payload": resigned["encrypted_payload"],
        "space_id": resigned.get("space_id"),
        "proto_version": resigned.get("proto_version", 1),
        "sig_suite": resigned["sig_suite"],
    }
    assert verifier_encoder.verify_signatures_all(
        nbjson.dumps(envelope_for_verify),
        suite=resigned["sig_suite"],
        signatures=resigned["signatures"],
        ed_public_key=own_kp.public_key,
        pq_public_key=None,
    )


async def test_peer_identity_public_key_returns_pinned_bytes():
    """``peer_identity_public_key`` decodes the pinned ``remote_identity_pk``
    of a known peer to raw Ed25519 bytes — the key inbound handlers verify a
    relayed user-identity binding against."""
    own_kp = generate_identity_keypair()
    peer_kp = generate_identity_keypair()
    km = _make_kek_manager()
    repo = InMemoryFederationRepo()
    inst, _ = _make_remote_instance(km, peer_kp=peer_kp)
    repo._instances[inst.id] = inst
    svc = _svc_with(own_kp, repo, km)

    got = await svc.peer_identity_public_key(inst.id)
    assert got == peer_kp.public_key


async def test_peer_identity_public_key_unknown_peer_returns_none():
    """An unknown / unpaired peer yields ``None`` (fail-soft, no raise)."""
    own_kp = generate_identity_keypair()
    km = _make_kek_manager()
    svc = _svc_with(own_kp, InMemoryFederationRepo(), km)
    assert await svc.peer_identity_public_key("nope") is None
    assert await svc.peer_identity_public_key("") is None


async def test_is_confirmed_peer_true_for_confirmed_instance():
    """A CONFIRMED ``remote_instances`` row reads as a confirmed peer."""
    own_kp = generate_identity_keypair()
    km = _make_kek_manager()
    repo = InMemoryFederationRepo()
    inst, _ = _make_remote_instance(km)  # status defaults to CONFIRMED
    repo._instances[inst.id] = inst
    svc = _svc_with(own_kp, repo, km)

    assert await svc.is_confirmed_peer(inst.id) is True


async def test_is_confirmed_peer_false_for_pending_or_unknown():
    """A pending/unpairing peer, an unknown peer, and an empty id all read False."""
    own_kp = generate_identity_keypair()
    km = _make_kek_manager()
    repo = InMemoryFederationRepo()
    pending, _ = _make_remote_instance(km)
    pending = dataclasses.replace(pending, status=PairingStatus.PENDING_SENT)
    repo._instances[pending.id] = pending
    svc = _svc_with(own_kp, repo, km)

    assert await svc.is_confirmed_peer(pending.id) is False
    assert await svc.is_confirmed_peer("nope") is False
    assert await svc.is_confirmed_peer("") is False


# ── #648: a failed routed ship re-probes once ─────────────────────────


@pytest.mark.asyncio
async def test_routed_ship_failure_invalidates_and_retries_once():
    """A failed routed ship drops the cached path and retries on a fresh one.

    ``discover_route`` is cache-first, so a bare retry would re-use the
    same dead chain — the ``invalidate`` is what makes the retry mean
    anything. This is that method's first production caller.
    """
    km = _make_kek_manager()
    fed_repo = InMemoryFederationRepo()
    outbox_repo = InMemoryOutboxRepo()
    inst, _ = _make_remote_instance(km)
    inst = dataclasses.replace(inst, status=PairingStatus.PENDING_SENT)
    await fed_repo.save_instance(inst)

    svc, _ = _make_service(
        federation_repo=fed_repo,
        outbox_repo=outbox_repo,
        key_manager=km,
    )
    dead_path = [svc.own_instance_id, "dead-hop", inst.id]
    live_path = [svc.own_instance_id, "live-hop", inst.id]
    route_service, routed_handler, discover_route, send_routed = _make_mesh_pair(
        route=(dead_path, "dead-eph"),
    )
    # First discovery hands back the dead path, the retry a fresh one.
    discover_route.side_effect = [
        (dead_path, "dead-eph"),
        (live_path, "live-eph"),
    ]
    # First ship raises (relay gone), the retry succeeds.
    send_routed.side_effect = [RuntimeError("relay unreachable"), "route-id"]
    svc.attach_mesh(route_service=route_service, routed_handler=routed_handler)

    result = await svc.send_with_mesh_fallback(
        to_instance_id=inst.id,
        event_type=FederationEventType.SPACE_SYNC_CHUNK,
        payload={"sync_id": "s1", "chunk": "{}"},
    )

    assert result.ok is True
    route_service.invalidate_if_eph.assert_awaited_once_with(
        inst.id, target_eph_pk="dead-eph"
    )
    assert discover_route.await_count == 2
    assert send_routed.await_count == 2
    # The retry went out on the freshly-discovered path, not the dead one.
    assert send_routed.await_args.kwargs["path"] == live_path
    assert send_routed.await_args.kwargs["target_eph_pk_b64"] == "live-eph"


@pytest.mark.asyncio
async def test_routed_ship_failure_gives_up_after_one_retry():
    """The retry is non-recursive — two failures end it.

    A recursive retry would let one persistently-broken target amplify a
    single send into an unbounded probe storm across the mesh.
    """
    km = _make_kek_manager()
    fed_repo = InMemoryFederationRepo()
    outbox_repo = InMemoryOutboxRepo()
    inst, _ = _make_remote_instance(km)
    inst = dataclasses.replace(inst, status=PairingStatus.PENDING_SENT)
    await fed_repo.save_instance(inst)

    svc, _ = _make_service(
        federation_repo=fed_repo,
        outbox_repo=outbox_repo,
        key_manager=km,
    )
    path = [svc.own_instance_id, "hop", inst.id]
    route_service, routed_handler, _discover_route, send_routed = _make_mesh_pair(
        route=(path, "eph"),
    )
    send_routed.side_effect = RuntimeError("still broken")
    svc.attach_mesh(route_service=route_service, routed_handler=routed_handler)

    result = await svc.send_with_mesh_fallback(
        to_instance_id=inst.id,
        event_type=FederationEventType.SPACE_SYNC_CHUNK,
        payload={"sync_id": "s1", "chunk": "{}"},
    )

    assert result.ok is False
    assert result.error == "routed_send_failed"
    assert send_routed.await_count == 2, "retried more than once"
    route_service.invalidate_if_eph.assert_awaited_once_with(
        inst.id, target_eph_pk="eph"
    )


@pytest.mark.asyncio
async def test_routed_ship_failure_reports_no_route_when_rediscovery_fails():
    """If the forced re-discovery finds nothing, say so rather than retrying."""
    km = _make_kek_manager()
    fed_repo = InMemoryFederationRepo()
    outbox_repo = InMemoryOutboxRepo()
    inst, _ = _make_remote_instance(km)
    inst = dataclasses.replace(inst, status=PairingStatus.PENDING_SENT)
    await fed_repo.save_instance(inst)

    svc, _ = _make_service(
        federation_repo=fed_repo,
        outbox_repo=outbox_repo,
        key_manager=km,
    )
    path = [svc.own_instance_id, "hop", inst.id]
    route_service, routed_handler, discover_route, send_routed = _make_mesh_pair(
        route=(path, "eph"),
    )
    discover_route.side_effect = [(path, "eph"), None]
    send_routed.side_effect = RuntimeError("relay unreachable")
    svc.attach_mesh(route_service=route_service, routed_handler=routed_handler)

    result = await svc.send_with_mesh_fallback(
        to_instance_id=inst.id,
        event_type=FederationEventType.SPACE_SYNC_CHUNK,
        payload={"sync_id": "s1", "chunk": "{}"},
    )

    assert result.ok is False
    assert result.error == "no_route"
    assert send_routed.await_count == 1


def _first_legs(*oks: bool):
    """A ``send_routed`` side effect whose n-th call reports a first leg
    that was (``True``) or was not (``False``) taken — a hop that is down
    takes nothing and keeps no copy (``DELIVERY_ERROR_DROPPED``)."""
    results = iter(oks)

    async def _send(**kwargs):
        ok = next(results)
        leg = kwargs.get("first_leg")
        if leg is not None:
            leg.append(
                DeliveryResult(
                    instance_id=kwargs["path"][1],
                    ok=ok,
                    error=None if ok else DELIVERY_ERROR_DROPPED,
                )
            )
        return "route-id"

    return _send


@pytest.mark.asyncio
async def test_a_route_whose_first_hop_is_down_is_dropped_and_rediscovered():
    """Regression (demo ``mesh-direct``): the cached route went through a
    household that has since gone down. Its first leg does not raise — the
    envelope lands in our outbox for that hop — so the send was reported as
    sent and every later one took the same dead route until the route cache
    lapsed (~5 min). A first leg that was not taken now drops that route
    (only while the cache still holds it) and the send goes once more over
    a freshly discovered one."""
    km = _make_kek_manager()
    fed_repo = InMemoryFederationRepo()
    svc, _ = _make_service(
        federation_repo=fed_repo, outbox_repo=InMemoryOutboxRepo(), key_manager=km
    )
    dead_path = [svc.own_instance_id, "down-hop", "mesh-peer"]
    live_path = [svc.own_instance_id, "live-hop", "mesh-peer"]
    route_service, routed_handler, discover_route, send_routed = _make_mesh_pair()
    discover_route.side_effect = [(dead_path, "dead-eph"), (live_path, "live-eph")]
    send_routed.side_effect = _first_legs(False, True)
    svc.attach_mesh(route_service=route_service, routed_handler=routed_handler)

    result = await svc.send_with_mesh_fallback(
        to_instance_id="mesh-peer",
        event_type=FederationEventType.SPACE_MEDIA_WANTED,
        payload={"space_id": "sp", "files": []},
    )

    assert result.ok is True
    route_service.invalidate_if_eph.assert_awaited_once_with(
        "mesh-peer", target_eph_pk="dead-eph"
    )
    assert [c.kwargs["path"] for c in send_routed.await_args_list] == [
        dead_path,
        live_path,
    ]
    assert send_routed.await_args.kwargs["target_eph_pk_b64"] == "live-eph"


@pytest.mark.asyncio
async def test_a_first_hop_down_twice_is_reported_not_sent():
    """One rediscovery, one retry (no probe storm): a second first leg not
    taken reports ``routed_send_failed`` — never ``ok`` — so a broadcast
    defers it to its bounded mesh retry instead of counting it delivered."""
    km = _make_kek_manager()
    svc, _ = _make_service(
        federation_repo=InMemoryFederationRepo(),
        outbox_repo=InMemoryOutboxRepo(),
        key_manager=km,
    )
    path = [svc.own_instance_id, "down-hop", "mesh-peer"]
    route_service, routed_handler, discover_route, send_routed = _make_mesh_pair(
        route=(path, "eph"),
    )
    send_routed.side_effect = _first_legs(False, False)
    svc.attach_mesh(route_service=route_service, routed_handler=routed_handler)

    result = await svc.send_with_mesh_fallback(
        to_instance_id="mesh-peer",
        event_type=FederationEventType.SPACE_MEDIA_WANTED,
        payload={"space_id": "sp", "files": []},
    )

    assert result.ok is False
    assert result.error == "routed_send_failed"
    assert send_routed.await_count == 2
    assert discover_route.await_count == 2


# ─── Mesh: cooldown reason + visible broadcast failures ───────────────


@pytest.mark.asyncio
async def test_send_with_mesh_fallback_reports_the_route_cooldown_distinctly():
    """A send that failed *because route discovery is in its negative
    cooldown* must be distinguishable from one that probed and found
    nothing.

    ``discover_route`` returns ``None`` for both, but only the first is a
    transient race the caller can wait out — the chunk loop uses the
    distinction to retry instead of burning its failure budget.
    """
    km = _make_kek_manager()
    fed_repo = InMemoryFederationRepo()
    svc, _ = _make_service(federation_repo=fed_repo, key_manager=km)
    route_service, routed_handler, discover_route, send_routed = _make_mesh_pair(
        route=None,
    )
    route_service.cooldown_remaining = MagicMock(return_value=12.5)
    svc.attach_mesh(route_service=route_service, routed_handler=routed_handler)

    result = await svc.send_with_mesh_fallback(
        to_instance_id="mesh-only-peer",
        event_type=FederationEventType.SPACE_POST_CREATED,
        payload={"post_id": "p1"},
    )

    assert result.ok is False
    assert result.error == DELIVERY_ERROR_ROUTE_COOLDOWN
    assert result.retry_after_s == 12.5
    # The cooldown branch must not probe — that's the anti-flood property.
    discover_route.assert_not_awaited()
    send_routed.assert_not_awaited()


@pytest.mark.asyncio
async def test_send_with_mesh_fallback_no_route_when_not_in_cooldown():
    """No cooldown → we actually probed, so the generic reason stands."""
    km = _make_kek_manager()
    fed_repo = InMemoryFederationRepo()
    svc, _ = _make_service(federation_repo=fed_repo, key_manager=km)
    route_service, routed_handler, discover_route, _send_routed = _make_mesh_pair(
        route=None,
    )
    route_service.cooldown_remaining = MagicMock(return_value=0.0)
    svc.attach_mesh(route_service=route_service, routed_handler=routed_handler)

    result = await svc.send_with_mesh_fallback(
        to_instance_id="mesh-only-peer",
        event_type=FederationEventType.SPACE_POST_CREATED,
        payload={"post_id": "p1"},
    )

    assert result.ok is False
    assert result.error == "no_route"
    discover_route.assert_awaited_once()


def test_broadcast_to_space_members_has_no_relay_variant():
    """Owner decision 2026-11-15: every member gets the same payload — the
    ``relay_payload`` special case for households seated from an invite link
    is gone (the one image cap fits the relay)."""
    params = inspect.signature(FederationService.broadcast_to_space_members).parameters
    assert "relay_payload" not in params


@pytest.mark.asyncio
async def test_broadcast_to_space_members_sends_the_legacy_payload_below_a_version(
    monkeypatch,
):
    """``legacy_payload`` goes INSTEAD of ``payload`` to every member
    household whose ``proto_version`` is below ``legacy_below`` — or that
    has not advertised one at all (the conservative default). The v_41
    moderator role uses it so a v_40 household gets ``role: member``
    rather than dropping a role it does not know."""
    km = _make_kek_manager()
    fed_repo = InMemoryFederationRepo()
    new, _ = _make_remote_instance(km)
    old, _ = _make_remote_instance(km)
    new = dataclasses.replace(new, proto_version=41)
    old = dataclasses.replace(old, proto_version=40)
    await fed_repo.save_instance(new)
    await fed_repo.save_instance(old)
    space_id = "space-legacy-variant"
    fed_repo.add_space_member(space_id, new.id)
    fed_repo.add_space_member(space_id, old.id)
    fed_repo.add_space_member(space_id, "mesh-only-unknown")
    svc, _ = _make_service(federation_repo=fed_repo, key_manager=km)
    sent: dict[str, dict] = {}

    async def _send(_self, *, to_instance_id, event_type, payload, space_id=None):
        sent[to_instance_id] = payload
        return MagicMock(ok=True)

    monkeypatch.setattr(FederationService, "send_with_mesh_fallback", _send)
    await svc.broadcast_to_space_members(
        space_id,
        FederationEventType.SPACE_MEMBER_ROLE_CHANGED,
        {"role": "moderator"},
        legacy_payload={"role": "member"},
        legacy_below=41,
    )
    assert sent == {
        new.id: {"role": "moderator"},
        old.id: {"role": "member"},
        "mesh-only-unknown": {"role": "member"},
    }


@pytest.mark.asyncio
async def test_a_mesh_only_member_is_judged_by_its_claim_for_the_legacy_variant(
    monkeypatch,
):
    """A space broadcast picks the variant by the member's space version —
    a mesh-only member (no ``remote_instances`` row) by the version it
    claimed over the mesh — not by the paired-peer row alone, which would
    send every mesh-only member the legacy shape."""
    km = _make_kek_manager()
    fed_repo = InMemoryFederationRepo()
    fed_repo.mesh_claims = {"mesh-new": 56, "mesh-old": 55}
    for iid in ("mesh-new", "mesh-old", "mesh-unknown"):
        fed_repo.add_space_member("sp", iid)
    svc, _ = _make_service(federation_repo=fed_repo, key_manager=km)
    sent: dict[str, dict] = {}

    async def _send(_self, *, to_instance_id, event_type, payload, space_id=None):
        sent[to_instance_id] = payload
        return MagicMock(ok=True)

    monkeypatch.setattr(FederationService, "send_with_mesh_fallback", _send)
    await svc.broadcast_to_space_members(
        "sp",
        FederationEventType.SPACE_CALENDAR_EVENT_CREATED,
        {"v": "new"},
        legacy_payload={"v": "old"},
        legacy_below=56,
    )
    assert sent == {
        "mesh-new": {"v": "new"},
        "mesh-old": {"v": "old"},
        "mesh-unknown": {"v": "old"},
    }


@pytest.mark.asyncio
async def test_broadcast_to_space_members_per_peer_hook_decorates_each_copy(
    monkeypatch,
):
    """``per_peer`` (v_49 writer certs) lets a caller put something meant
    for ONE household — its own writer cert — into that household's copy
    only. It runs after the legacy / relay variant is picked."""
    km = _make_kek_manager()
    fed_repo = InMemoryFederationRepo()
    a, _ = _make_remote_instance(km)
    b, _ = _make_remote_instance(km)
    a = dataclasses.replace(a, proto_version=41)
    b = dataclasses.replace(b, proto_version=40)
    await fed_repo.save_instance(a)
    await fed_repo.save_instance(b)
    fed_repo.add_space_member("sp", a.id)
    fed_repo.add_space_member("sp", b.id)
    svc, _ = _make_service(federation_repo=fed_repo, key_manager=km)
    sent: dict[str, dict] = {}

    async def _send(_self, *, to_instance_id, event_type, payload, space_id=None):
        sent[to_instance_id] = payload
        return MagicMock(ok=True)

    async def _hook(instance_id: str, payload: dict) -> dict:
        return {**payload, "for": instance_id}

    monkeypatch.setattr(FederationService, "send_with_mesh_fallback", _send)
    base = {"v": "new"}
    await svc.broadcast_to_space_members(
        "sp",
        FederationEventType.SPACE_KEY_EXCHANGE_REKEY,
        base,
        legacy_payload={"v": "old"},
        legacy_below=41,
        per_peer=_hook,
    )
    assert sent == {
        a.id: {"v": "new", "for": a.id},
        b.id: {"v": "old", "for": b.id},
    }
    assert base == {"v": "new"}


@pytest.mark.asyncio
async def test_broadcast_to_space_members_without_a_legacy_payload_sends_one_shape(
    monkeypatch,
):
    km = _make_kek_manager()
    fed_repo = InMemoryFederationRepo()
    old, _ = _make_remote_instance(km)
    old = dataclasses.replace(old, proto_version=40)
    await fed_repo.save_instance(old)
    fed_repo.add_space_member("sp", old.id)
    svc, _ = _make_service(federation_repo=fed_repo, key_manager=km)
    sent: dict[str, dict] = {}

    async def _send(_self, *, to_instance_id, event_type, payload, space_id=None):
        sent[to_instance_id] = payload
        return MagicMock(ok=True)

    monkeypatch.setattr(FederationService, "send_with_mesh_fallback", _send)
    await svc.broadcast_to_space_members(
        "sp",
        FederationEventType.SPACE_MEMBER_ROLE_CHANGED,
        {"role": "admin"},
        legacy_payload=None,
        legacy_below=41,
    )
    assert sent == {old.id: {"role": "admin"}}


async def test_broadcast_to_space_members_warns_about_failed_targets(caplog, no_margin):
    """The mesh fan-out has no outbox: a ``no_route`` member is retried, and
    once the retries are spent the loss is a diagnosable WARNING naming the
    space, the event type, the instance and the reason."""
    km = _make_kek_manager()
    fed_repo = InMemoryFederationRepo()
    svc, _ = _make_service(federation_repo=fed_repo, key_manager=km)
    space_id = "space-warn"
    fed_repo.add_space_member(space_id, "mesh-only-peer")
    route_service, routed_handler, _discover, _send_routed = _make_mesh_pair(
        route=None,
    )
    route_service.cooldown_remaining = MagicMock(return_value=0.0)
    svc.attach_mesh(route_service=route_service, routed_handler=routed_handler)

    with caplog.at_level(logging.WARNING, logger="socialhome"):
        result = await svc.broadcast_to_space_members(
            space_id=space_id,
            event_type=FederationEventType.SPACE_MEMBER_ROLE_CHANGED,
            payload={"space_id": space_id, "role": "admin"},
        )
        await _drain_deferred(svc)

    assert result.failed == 1
    assert "giving up" in caplog.text
    assert "space_member_role_changed" in caplog.text
    assert "mesh-only-peer" in caplog.text
    assert space_id in caplog.text
    assert "no_route" in caplog.text


@pytest.mark.asyncio
async def test_broadcast_to_space_members_all_ok_logs_no_warning(caplog):
    """No warning spam on the happy path."""
    km = _make_kek_manager()
    fed_repo = InMemoryFederationRepo()
    svc, _ = _make_service(federation_repo=fed_repo, key_manager=km)
    space_id = "space-quiet"
    fed_repo.add_space_member(space_id, "mesh-only-peer")
    route_service, routed_handler, _discover, _send_routed = _make_mesh_pair(
        route=[svc.own_instance_id, "hop", "mesh-only-peer"],
    )
    route_service.discover_route = AsyncMock(
        return_value=([svc.own_instance_id, "hop", "mesh-only-peer"], "eph-pk"),
    )
    route_service.cooldown_remaining = MagicMock(return_value=0.0)
    svc.attach_mesh(route_service=route_service, routed_handler=routed_handler)

    with caplog.at_level(logging.WARNING, logger="socialhome"):
        result = await svc.broadcast_to_space_members(
            space_id=space_id,
            event_type=FederationEventType.SPACE_MEMBER_ROLE_CHANGED,
            payload={"space_id": space_id, "role": "admin"},
        )

    assert result.all_ok is True
    assert caplog.text == ""


def _broadcast_svc_with_per_peer_results(
    results_by_peer: dict[str, DeliveryResult],
) -> tuple[FederationService, str, Any]:
    """Service + a ``patch.object`` that makes ``send_with_mesh_fallback``
    answer per target from ``results_by_peer`` — lets a broadcast test mix
    direct-path (outbox-queued) and mesh-path (terminal) outcomes without a
    live transport. The service is slotted, so the class attribute is
    patched (an ``AsyncMock`` is not a descriptor: no ``self`` is passed)."""
    km = _make_kek_manager()
    fed_repo = InMemoryFederationRepo()
    svc, _ = _make_service(federation_repo=fed_repo, key_manager=km)
    space_id = "space-mixed"
    for iid in results_by_peer:
        fed_repo.add_space_member(space_id, iid)

    async def _fake_send(*, to_instance_id: str, **_kw: Any) -> DeliveryResult:
        return results_by_peer[to_instance_id]

    patcher = patch.object(
        FederationService,
        "send_with_mesh_fallback",
        AsyncMock(side_effect=_fake_send),
    )
    return svc, space_id, patcher


@pytest.mark.asyncio
async def test_broadcast_to_space_members_queued_failure_logs_no_warning(caplog):
    """A direct-peer ``send_event`` failure is enqueued to the durable outbox
    BEFORE it returns ``ok=False, error=DELIVERY_ERROR_QUEUED`` — the outbox
    redelivers, so it is "queued for retry", not "lost". Warning "did not
    reach" for it is false and noisy (the demo audit flagged exactly this
    during the pair-settle window while every content assertion passed)."""
    svc, space_id, patcher = _broadcast_svc_with_per_peer_results(
        {
            "direct-peer": DeliveryResult(
                instance_id="direct-peer", ok=False, error=DELIVERY_ERROR_QUEUED
            ),
        }
    )

    with patcher, caplog.at_level(logging.WARNING, logger="socialhome"):
        result = await svc.broadcast_to_space_members(
            space_id=space_id,
            event_type=FederationEventType.SPACE_POST_CREATED,
            payload={"space_id": space_id, "post_id": "p1"},
        )

    # ``failed`` still counts every ok=False — only the WARNING is gated.
    assert result.failed == 1
    assert result.terminal_failures == ()
    assert "broadcast_to_space_members" not in caplog.text
    assert "did not reach" not in caplog.text


@pytest.mark.asyncio
async def test_broadcast_to_space_members_mesh_failure_still_warns(caplog):
    """The mesh path has no outbox: a mesh miss that is not worth retrying
    (``not_confirmed`` — no mesh wired at all) is a permanent loss and MUST
    stay diagnosable."""
    svc, space_id, patcher = _broadcast_svc_with_per_peer_results(
        {
            "mesh-only-peer": DeliveryResult(
                instance_id="mesh-only-peer", ok=False, error="not_confirmed"
            ),
        }
    )

    with patcher, caplog.at_level(logging.WARNING, logger="socialhome"):
        result = await svc.broadcast_to_space_members(
            space_id=space_id,
            event_type=FederationEventType.SPACE_POST_CREATED,
            payload={"space_id": space_id, "post_id": "p1"},
        )

    assert result.failed == 1
    assert len(result.terminal_failures) == 1
    assert "broadcast_to_space_members" in caplog.text
    assert "mesh-only-peer=not_confirmed" in caplog.text
    assert space_id in caplog.text


@pytest.mark.asyncio
async def test_broadcast_to_space_members_mixed_names_only_terminal_peer(caplog):
    """One outbox-queued direct peer + one terminal mesh peer: the
    WARNING names ONLY the mesh peer, and counts 1 (not 2) as unreached."""
    svc, space_id, patcher = _broadcast_svc_with_per_peer_results(
        {
            "direct-peer": DeliveryResult(
                instance_id="direct-peer", ok=False, error=DELIVERY_ERROR_QUEUED
            ),
            "mesh-only-peer": DeliveryResult(
                instance_id="mesh-only-peer", ok=False, error="not_confirmed"
            ),
            "happy-peer": DeliveryResult(instance_id="happy-peer", ok=True),
        }
    )

    with patcher, caplog.at_level(logging.WARNING, logger="socialhome"):
        result = await svc.broadcast_to_space_members(
            space_id=space_id,
            event_type=FederationEventType.SPACE_POST_CREATED,
            payload={"space_id": space_id, "post_id": "p1"},
        )

    assert result.attempted == 3
    assert result.succeeded == 1
    assert result.failed == 2
    assert [r.instance_id for r in result.terminal_failures] == ["mesh-only-peer"]
    assert "mesh-only-peer=not_confirmed" in caplog.text
    assert "direct-peer" not in caplog.text
    assert "did not reach 1/3" in caplog.text


def _broadcast_svc_with_scripted_results(
    script: dict[str, list[Any]],
) -> tuple[FederationService, str, Any, list[tuple[str, str, dict]]]:
    """Like :func:`_broadcast_svc_with_per_peer_results`, but each target
    answers from a script, one entry per call (a ``DeliveryResult``, or an
    exception to raise) — so a test sees what a deferred re-send of the same
    target gets. Returns the call log: ``(target, event_type, payload)``."""
    km = _make_kek_manager()
    fed_repo = InMemoryFederationRepo()
    svc, _ = _make_service(federation_repo=fed_repo, key_manager=km)
    space_id = "space-deferred"
    for iid in script:
        fed_repo.add_space_member(space_id, iid)
    calls: list[tuple[str, str, dict]] = []

    async def _fake_send(
        *, to_instance_id: str, event_type, payload, **_kw: Any
    ) -> DeliveryResult:
        calls.append((to_instance_id, event_type.value, payload))
        nxt = script[to_instance_id].pop(0)
        if isinstance(nxt, Exception):
            raise nxt
        return nxt

    patcher = patch.object(
        FederationService,
        "send_with_mesh_fallback",
        AsyncMock(side_effect=_fake_send),
    )
    return svc, space_id, patcher, calls


def _cooldown(iid: str = "mesh-only-peer", after: float = 0.01) -> DeliveryResult:
    return DeliveryResult(
        instance_id=iid,
        ok=False,
        error=DELIVERY_ERROR_ROUTE_COOLDOWN,
        retry_after_s=after,
    )


async def _drain_deferred(svc: FederationService) -> None:
    for _ in range(100):
        if not svc._deferred_mesh_tasks:
            return
        await asyncio.sleep(0.01)
    raise AssertionError("deferred mesh send never finished")


@pytest.fixture
def no_margin(monkeypatch):
    monkeypatch.setattr(federation_service_mod, "MESH_DEFERRED_SEND_MARGIN_S", 0.0)
    monkeypatch.setattr(
        federation_service_mod, "MESH_DEFERRED_RETRY_BACKOFF_S", (0.0, 0.0, 0.0, 0.0)
    )


def _no_route(iid: str = "mesh-only-peer") -> DeliveryResult:
    return DeliveryResult(instance_id=iid, ok=False, error="no_route")


class _CooldownRouteService:
    """Real-shaped route discovery with a scripted clock: the negative
    cooldown reads ``cooldown_s`` on the first look and has lifted on every
    later one — no wall-clock countdown to race. Drives the unmocked
    ``send_with_mesh_fallback`` mesh branch."""

    def __init__(self, cooldown_s: float) -> None:
        self._remaining = [cooldown_s]
        self.discoveries = 0

    def cooldown_remaining(self, target: str) -> float:
        return self._remaining.pop(0) if self._remaining else 0.0

    async def discover_route(self, target: str):
        self.discoveries += 1
        return ["self", "relay", target], "eph-pk"

    def cached_target_identity_pk(self, target: str) -> str:
        return "aa" * 32

    async def invalidate(self, target: str) -> None:  # pragma: no cover
        return None


class _RecordingRoutedHandler:
    def __init__(self) -> None:
        self.sent: list[tuple[list[str], str, dict]] = []

    async def send_routed(
        self, *, path, target_eph_pk_b64, inner_event_type, inner_payload, **_kw
    ) -> str:
        self.sent.append((path, inner_event_type.value, inner_payload))
        return "route-id"


@pytest.mark.asyncio
async def test_a_post_in_route_cooldown_reaches_the_mesh_member_after_it(
    caplog, no_margin
):
    """End to end through the real ``send_with_mesh_fallback``: the member
    has no direct pairing, discovery is in its negative cooldown, so the
    first attempt never reaches the wire (the demo flake where d's post
    never reached c). The broadcast queues it, waits ``retry_after_s`` out,
    and ships it over SPACE_ROUTED once the cooldown lifts."""
    fed_repo = InMemoryFederationRepo()
    svc, _ = _make_service(federation_repo=fed_repo)
    fed_repo.add_space_member("space-1", "mesh-only-peer")
    route = _CooldownRouteService(cooldown_s=0.01)
    routed = _RecordingRoutedHandler()
    svc._route_service = route
    svc._routed_handler = routed

    with caplog.at_level(logging.INFO, logger="socialhome"):
        result = await svc.broadcast_to_space_members(
            "space-1",
            FederationEventType.SPACE_POST_CREATED,
            {"space_id": "space-1", "post_id": "p1"},
        )
        (only,) = result.results
        assert only.error == DELIVERY_ERROR_MESH_DEFERRED
        assert only.retry_after_s == 0.01
        assert result.terminal_failures == ()
        assert routed.sent == [] and route.discoveries == 0
        await _drain_deferred(svc)

    assert routed.sent == [
        (
            ["self", "relay", "mesh-only-peer"],
            "space_post_created",
            {"space_id": "space-1", "post_id": "p1"},
        )
    ]
    assert "did not reach" not in caplog.text


@pytest.mark.asyncio
async def test_concurrent_broadcasts_into_one_cooldown_lose_nothing(no_margin):
    """Two broadcasts to the same mesh member run concurrently (``gather``)
    and both hit the cooldown across an ``await``. The second used to
    overwrite the first's queue and task — an orphaned drain then popped the
    live entries — so one post was lost. Both must reach the member, in
    broadcast order, through ONE drain task."""
    fed_repo = InMemoryFederationRepo()
    svc, _ = _make_service(federation_repo=fed_repo, key_manager=_make_kek_manager())
    fed_repo.add_space_member("s", "peer")
    sent: list[str] = []
    cooldowns_left = [2]

    async def _fake_send(*, to_instance_id, event_type, payload, **_kw):
        await asyncio.sleep(0)  # a real send awaits a DB read first
        if cooldowns_left[0]:
            cooldowns_left[0] -= 1
            return _cooldown("peer", after=0.01)
        sent.append(payload["post_id"])
        return DeliveryResult(instance_id="peer", ok=True)

    with patch.object(
        FederationService,
        "send_with_mesh_fallback",
        AsyncMock(side_effect=_fake_send),
    ):
        results = await asyncio.gather(
            *(
                svc.broadcast_to_space_members(
                    "s",
                    FederationEventType.SPACE_POST_CREATED,
                    {"space_id": "s", "post_id": post},
                )
                for post in ("p1", "p2")
            )
        )
        assert [r.results[0].error for r in results] == [
            DELIVERY_ERROR_MESH_DEFERRED,
            DELIVERY_ERROR_MESH_DEFERRED,
        ]
        assert len(svc._deferred_mesh_tasks) == 1
        named = [t for t in asyncio.all_tasks() if t.get_name().startswith("fed-mesh")]
        assert len(named) == 1
        await _drain_deferred(svc)

    assert sent == ["p1", "p2"]


@pytest.mark.asyncio
async def test_a_deferred_mesh_send_that_misses_again_is_retried(no_margin):
    """A re-send that still finds no route is not the end: the target's
    queue backs off and tries again."""
    svc, space_id, patcher, calls = _broadcast_svc_with_scripted_results(
        {
            "mesh-only-peer": [
                _cooldown(),
                _no_route(),
                DeliveryResult(instance_id="mesh-only-peer", ok=True),
            ],
        }
    )
    with patcher:
        await svc.broadcast_to_space_members(
            space_id=space_id,
            event_type=FederationEventType.SPACE_POST_CREATED,
            payload={"space_id": space_id, "post_id": "p1"},
        )
        await _drain_deferred(svc)

    assert [c[0] for c in calls] == ["mesh-only-peer"] * 3


@pytest.mark.asyncio
async def test_a_deferred_mesh_send_that_raises_warns_and_keeps_draining(
    caplog, no_margin
):
    """An exception costs only that item; the next one still goes out."""
    svc, space_id, patcher, calls = _broadcast_svc_with_scripted_results(
        {
            "mesh-only-peer": [
                _cooldown(),
                RuntimeError("boom"),
                DeliveryResult(instance_id="mesh-only-peer", ok=True),
            ],
        }
    )
    with patcher, caplog.at_level(logging.WARNING, logger="socialhome"):
        for post in ("A", "B"):
            await svc.broadcast_to_space_members(
                space_id=space_id,
                event_type=FederationEventType.SPACE_POST_CREATED,
                payload={"space_id": space_id, "post_id": post},
            )
        await _drain_deferred(svc)

    assert [c[2]["post_id"] for c in calls] == ["A", "A", "B"]
    assert "deferred re-send to mesh-only-peer failed" in caplog.text


@pytest.mark.asyncio
async def test_a_deferred_mesh_send_that_lands_in_the_outbox_is_not_a_loss(
    caplog, no_margin
):
    """The member paired directly meanwhile: the re-send went to the durable
    outbox (QUEUED), which owns it now — no WARNING."""
    svc, space_id, patcher, _calls = _broadcast_svc_with_scripted_results(
        {
            "mesh-only-peer": [
                _cooldown(),
                DeliveryResult(
                    instance_id="mesh-only-peer",
                    ok=False,
                    error=DELIVERY_ERROR_QUEUED,
                ),
            ],
        }
    )
    with patcher, caplog.at_level(logging.WARNING, logger="socialhome"):
        await svc.broadcast_to_space_members(
            space_id=space_id,
            event_type=FederationEventType.SPACE_POST_CREATED,
            payload={"space_id": space_id, "post_id": "p1"},
        )
        await _drain_deferred(svc)

    assert caplog.records == []


@pytest.mark.asyncio
async def test_the_deferred_re_send_carries_the_legacy_variant_the_peer_got(
    no_margin,
):
    """A member below ``legacy_below`` was sent ``legacy_payload``; the
    re-send must be that same variant, not the modern payload."""
    svc, space_id, patcher, calls = _broadcast_svc_with_scripted_results(
        {
            "mesh-only-peer": [
                _cooldown(),
                DeliveryResult(instance_id="mesh-only-peer", ok=True),
            ],
        }
    )
    with patcher:
        await svc.broadcast_to_space_members(
            space_id,
            FederationEventType.SPACE_MEMBER_ROLE_CHANGED,
            {"space_id": space_id, "role": "moderator"},
            legacy_payload={"space_id": space_id, "role": "member"},
            legacy_below=FederationCapability.MIN_FOR_SPACE_MODERATOR_ROLE,
        )
        await _drain_deferred(svc)

    assert [c[2]["role"] for c in calls] == ["member", "member"]


@pytest.mark.asyncio
async def test_deferred_sends_keep_broadcast_order_per_target(no_margin):
    """While a deferred send to a target is pending, a later broadcast to it
    queues behind (it does not overtake on a route that just came back):
    A is delivered before B."""
    svc, space_id, patcher, calls = _broadcast_svc_with_scripted_results(
        {
            "mesh-only-peer": [
                _cooldown(after=0.05),
                DeliveryResult(instance_id="mesh-only-peer", ok=True),
                DeliveryResult(instance_id="mesh-only-peer", ok=True),
            ],
        }
    )
    with patcher:
        first = await svc.broadcast_to_space_members(
            space_id=space_id,
            event_type=FederationEventType.SPACE_POST_CREATED,
            payload={"space_id": space_id, "post_id": "A"},
        )
        second = await svc.broadcast_to_space_members(
            space_id=space_id,
            event_type=FederationEventType.SPACE_POST_UPDATED,
            payload={"space_id": space_id, "post_id": "B"},
        )
        # B was queued without a send of its own.
        assert len(calls) == 1
        assert first.results[0].error == DELIVERY_ERROR_MESH_DEFERRED
        assert second.results[0].error == DELIVERY_ERROR_MESH_DEFERRED
        assert len(svc._deferred_mesh_tasks) == 1  # one task per target
        await _drain_deferred(svc)

    assert [(c[1], c[2]["post_id"]) for c in calls] == [
        ("space_post_created", "A"),
        ("space_post_created", "A"),
        ("space_post_updated", "B"),
    ]


@pytest.mark.asyncio
async def test_a_deferred_send_skips_a_household_that_left_the_space(caplog, no_margin):
    """Space content goes to members only: a household that stopped being a
    member while the retry waited does not get the post — and the drop is a
    WARNING, not a silent INFO."""
    svc, space_id, patcher, calls = _broadcast_svc_with_scripted_results(
        {"mesh-only-peer": [_cooldown(after=0.05)]}
    )
    with patcher, caplog.at_level(logging.WARNING, logger="socialhome"):
        await svc.broadcast_to_space_members(
            space_id=space_id,
            event_type=FederationEventType.SPACE_POST_CREATED,
            payload={"space_id": space_id, "post_id": "p1"},
        )
        svc._federation_repo._space_members.discard((space_id, "mesh-only-peer"))
        await _drain_deferred(svc)

    assert len(calls) == 1
    assert "no longer a member" in caplog.text


@pytest.mark.asyncio
async def test_a_deferred_space_dissolved_still_reaches_the_purged_member(
    no_margin,
):
    """``dissolve_space`` purges ``space_instances`` right after its
    broadcast, so a membership re-read would find nobody and silently lose
    the one event that tells the member the space is gone. Structural
    removal events are delivered to the members as they were at broadcast
    time."""
    svc, space_id, patcher, calls = _broadcast_svc_with_scripted_results(
        {
            "mesh-only-peer": [
                _cooldown(after=0.05),
                DeliveryResult(instance_id="mesh-only-peer", ok=True),
            ],
        }
    )
    with patcher:
        await svc.broadcast_to_space_members(
            space_id=space_id,
            event_type=FederationEventType.SPACE_DISSOLVED,
            payload={"space_id": space_id},
        )
        # What dissolve_space's purge does next.
        svc._federation_repo._space_members.clear()
        await _drain_deferred(svc)

    assert [c[1] for c in calls] == ["space_dissolved", "space_dissolved"]


def test_snapshot_events_are_the_broadcast_removals():
    """Only events that ride ``broadcast_to_space_members`` AND take their
    recipient out of ``space_instances`` skip the membership re-read."""
    assert federation_service_mod.DEFERRED_SEND_SNAPSHOT_EVENTS == {
        FederationEventType.SPACE_DISSOLVED,
        FederationEventType.SPACE_MEMBER_LEFT,
    }


@pytest.mark.asyncio
async def test_a_deferred_snapshot_event_skips_a_household_banned_meanwhile(
    caplog, no_margin
):
    """Snapshot delivery is "members as of broadcast time" — minus anyone the
    space has banned since."""
    svc, space_id, patcher, calls = _broadcast_svc_with_scripted_results(
        {"mesh-only-peer": [_cooldown(after=0.05)]}
    )
    with patcher, caplog.at_level(logging.WARNING, logger="socialhome"):
        await svc.broadcast_to_space_members(
            space_id=space_id,
            event_type=FederationEventType.SPACE_DISSOLVED,
            payload={"space_id": space_id},
        )
        svc._federation_repo.ban(space_id, "mesh-only-peer")
        await _drain_deferred(svc)

    assert len(calls) == 1
    assert "banned meanwhile" in caplog.text


@pytest.mark.asyncio
async def test_giving_up_on_a_queue_names_what_was_lost(caplog, no_margin):
    """Once the retry budget is spent the target's whole queue is dropped;
    the WARNING names each lost event and its space, not just a count."""
    budget = len(federation_service_mod.MESH_DEFERRED_RETRY_BACKOFF_S)
    svc, space_id, patcher, calls = _broadcast_svc_with_scripted_results(
        {"mesh-only-peer": [_cooldown(after=0.05)] + [_no_route()] * budget}
    )
    with patcher, caplog.at_level(logging.WARNING, logger="socialhome"):
        for event_type in (
            FederationEventType.SPACE_POST_CREATED,
            FederationEventType.SPACE_POST_UPDATED,
            FederationEventType.SPACE_COMMENT_CREATED,
        ):
            await svc.broadcast_to_space_members(
                space_id=space_id,
                event_type=event_type,
                payload={"space_id": space_id, "post_id": "p1"},
            )
        await _drain_deferred(svc)

    # The first send, then ``budget`` re-sends of the head item, all missed.
    assert len(calls) == 1 + budget
    assert "giving up on 3 deferred send(s) to mesh-only-peer" in caplog.text
    assert f"space_post_created@{space_id}" in caplog.text
    assert f"space_post_updated@{space_id}" in caplog.text
    assert f"space_comment_created@{space_id}" in caplog.text


@pytest.mark.asyncio
async def test_the_deferred_payload_is_a_private_copy(no_margin):
    """The caller's dict may be reused or mutated after the broadcast
    returns; the queued re-send must ship what was broadcast."""
    svc, space_id, patcher, calls = _broadcast_svc_with_scripted_results(
        {
            "mesh-only-peer": [
                _cooldown(after=0.05),
                DeliveryResult(instance_id="mesh-only-peer", ok=True),
            ],
        }
    )
    payload = {"space_id": space_id, "post_id": "p1", "tags": ["a"]}
    with patcher:
        await svc.broadcast_to_space_members(
            space_id=space_id,
            event_type=FederationEventType.SPACE_POST_CREATED,
            payload=payload,
        )
        payload["post_id"] = "mutated"
        payload["tags"].append("b")
        await _drain_deferred(svc)

    assert calls[-1][2] == {"space_id": space_id, "post_id": "p1", "tags": ["a"]}


@pytest.mark.asyncio
async def test_stop_cancels_pending_deferred_sends_and_refuses_new_ones():
    svc, space_id, patcher, calls = _broadcast_svc_with_scripted_results(
        {"mesh-only-peer": [_cooldown(after=30.0), _cooldown(after=30.0)]}
    )
    with patcher:
        await svc.broadcast_to_space_members(
            space_id=space_id,
            event_type=FederationEventType.SPACE_POST_CREATED,
            payload={"space_id": space_id, "post_id": "p1"},
        )
        assert len(svc._deferred_mesh_tasks) == 1
        await svc.stop()
        assert svc._deferred_mesh_tasks == {}
        assert svc._deferred_mesh_queues == {}
        # After stop nothing new is armed: the miss is reported as terminal.
        late = await svc.broadcast_to_space_members(
            space_id=space_id,
            event_type=FederationEventType.SPACE_POST_CREATED,
            payload={"space_id": space_id, "post_id": "p2"},
        )
        assert svc._deferred_mesh_tasks == {}
        assert [r.error for r in late.terminal_failures] == [
            DELIVERY_ERROR_ROUTE_COOLDOWN
        ]
        await svc.stop()  # idempotent

    assert len(calls) == 2


@pytest.mark.asyncio
async def test_a_full_deferred_queue_is_a_terminal_miss_logged_once(
    caplog, monkeypatch
):
    """A long cooldown plus a busy space cannot park unbounded work: past the
    per-target cap the broadcast is reported as a terminal miss, and the
    overflow is logged once for that target, not per broadcast."""
    monkeypatch.setattr(federation_service_mod, "MAX_DEFERRED_MESH_SENDS_PER_TARGET", 1)
    svc, space_id, patcher, calls = _broadcast_svc_with_scripted_results(
        {"mesh-only-peer": [_cooldown(after=30.0)]}
    )
    with patcher, caplog.at_level(logging.WARNING, logger="socialhome"):
        results = [
            await svc.broadcast_to_space_members(
                space_id=space_id,
                event_type=FederationEventType.SPACE_POST_CREATED,
                payload={"space_id": space_id, "post_id": f"p{i}"},
            )
            for i in range(3)
        ]
        await svc.stop()

    assert len(calls) == 1
    assert results[0].terminal_failures == ()
    for later in results[1:]:
        assert [r.error for r in later.terminal_failures] == [
            DELIVERY_ERROR_MESH_DEFER_FULL
        ]
    assert caplog.text.count("not deferring more sends to mesh-only-peer") == 1


@pytest.mark.asyncio
async def test_the_deferred_target_ceiling_is_a_terminal_miss(caplog, monkeypatch):
    monkeypatch.setattr(federation_service_mod, "MAX_DEFERRED_MESH_TARGETS", 1)
    svc, space_id, patcher, _calls = _broadcast_svc_with_scripted_results(
        {
            "peer-a": [_cooldown("peer-a", after=30.0)],
            "peer-b": [_cooldown("peer-b", after=30.0)],
        }
    )
    with patcher, caplog.at_level(logging.WARNING, logger="socialhome"):
        result = await svc.broadcast_to_space_members(
            space_id=space_id,
            event_type=FederationEventType.SPACE_POST_CREATED,
            payload={"space_id": space_id, "post_id": "p1"},
        )
        await svc.stop()

    assert len(result.terminal_failures) == 1
    assert result.terminal_failures[0].error == DELIVERY_ERROR_ROUTE_COOLDOWN
    assert "deferred-target ceiling is full" in caplog.text


@pytest.mark.asyncio
async def test_broadcast_to_space_members_skips_own_instance(caplog):
    """``create_space`` adds the host's OWN row to ``space_instances``, so
    ``list_member_instance_ids`` returns the sender itself. Sending to self
    has no ``remote_instances`` row → mesh branch → ``discover_route(self)``
    floods peers for a route to the sender → ``no_route`` (and a 30 s
    negative cooldown keyed on self). The demo audit's four "did not reach"
    warnings all named the sender. Self must be skipped at the loop and
    must not count in ``attempted`` / ``failed`` / ``results``."""
    km = _make_kek_manager()
    fed_repo = InMemoryFederationRepo()
    svc, _ = _make_service(federation_repo=fed_repo, key_manager=km)
    space_id = "space-self"
    fed_repo.add_space_member(space_id, svc.own_instance_id)
    fed_repo.add_space_member(space_id, "happy-peer")
    sent_to: list[str] = []

    async def _fake_send(*, to_instance_id: str, **_kw: Any) -> DeliveryResult:
        sent_to.append(to_instance_id)
        return DeliveryResult(instance_id=to_instance_id, ok=True)

    patcher = patch.object(
        FederationService,
        "send_with_mesh_fallback",
        AsyncMock(side_effect=_fake_send),
    )
    route_service, routed_handler, discover_route, _send_routed = _make_mesh_pair()
    svc.attach_mesh(route_service=route_service, routed_handler=routed_handler)

    with patcher, caplog.at_level(logging.WARNING, logger="socialhome"):
        result = await svc.broadcast_to_space_members(
            space_id=space_id,
            event_type=FederationEventType.SPACE_POST_CREATED,
            payload={"space_id": space_id, "post_id": "p1"},
        )

    assert sent_to == ["happy-peer"]
    assert result.attempted == 1  # len(instances) - 1: self is not a target
    assert result.succeeded == 1
    assert result.failed == 0
    assert [r.instance_id for r in result.results] == ["happy-peer"]
    assert result.all_ok is True
    discover_route.assert_not_awaited()
    assert caplog.text == ""


@pytest.mark.asyncio
async def test_a_mesh_only_member_is_judged_by_its_claim_for_the_version_floor(
    monkeypatch,
):
    """``min_proto_version`` gates a space broadcast on the member's space
    version: a mesh-only member (no ``remote_instances`` row, e.g. a member
    household its seller never paired with) by the version it claimed over
    the mesh. Judging it by the paired-peer row alone skipped every
    mesh-only member, so a gated event (a bazaar listing, its questions
    and answers) never reached an unpaired member household."""
    km = _make_kek_manager()
    fed_repo = InMemoryFederationRepo()
    paired, _ = _make_remote_instance(km)
    paired_old, _ = _make_remote_instance(km)
    await fed_repo.save_instance(dataclasses.replace(paired, proto_version=75))
    await fed_repo.save_instance(dataclasses.replace(paired_old, proto_version=74))
    fed_repo.mesh_claims = {"mesh-new": 75, "mesh-old": 74}
    for iid in (paired.id, paired_old.id, "mesh-new", "mesh-old", "mesh-unknown"):
        fed_repo.add_space_member("sp", iid)
    svc, _ = _make_service(federation_repo=fed_repo, key_manager=km)
    sent: list[str] = []

    async def _send(_self, *, to_instance_id, event_type, payload, space_id=None):
        sent.append(to_instance_id)
        return MagicMock(ok=True)

    monkeypatch.setattr(FederationService, "send_with_mesh_fallback", _send)
    await svc.broadcast_to_space_members(
        "sp",
        FederationEventType.BAZAAR_LISTING_FAQ_UPDATED,
        {"v": 1},
        min_proto_version=75,
    )
    # The paired v_75 member and the mesh-only one that claimed v_75; never
    # an older or an unknown household (fail closed).
    assert sorted(sent) == sorted([paired.id, "mesh-new"])


@pytest.mark.asyncio
async def test_broadcast_reaches_a_member_with_no_remote_instances_row():
    """A mesh-only member — seated via a routed invite, so it has a
    ``space_instances`` row but NO ``remote_instances`` row at all — must
    still receive space-content broadcasts over SPACE_ROUTED.

    ``list_member_instance_ids`` deliberately omits the CONFIRMED join for
    exactly this case; the regression this guards is the fan-out silently
    skipping such a member (a role change that never lands, with a 200 at
    the API).
    """
    km = _make_kek_manager()
    fed_repo = InMemoryFederationRepo()
    svc, _ = _make_service(federation_repo=fed_repo, key_manager=km)
    space_id = "space-mesh-only"
    mesh_only = "m" * 52
    fed_repo.add_space_member(space_id, mesh_only)
    # The defining property of the fixture: no pairing row whatsoever.
    assert await fed_repo.get_instance(mesh_only) is None

    path = [svc.own_instance_id, "relay-hop", mesh_only]
    route_service, routed_handler, discover_route, send_routed = _make_mesh_pair(
        route=(path, "target-eph-pk"),
    )
    route_service.cooldown_remaining = MagicMock(return_value=0.0)
    svc.attach_mesh(route_service=route_service, routed_handler=routed_handler)

    payload = {
        "space_id": space_id,
        "user_id": "u-1",
        "instance_id": mesh_only,
        "role": "admin",
    }
    result = await svc.broadcast_to_space_members(
        space_id=space_id,
        event_type=FederationEventType.SPACE_MEMBER_ROLE_CHANGED,
        payload=payload,
    )

    assert result.attempted == 1
    assert result.succeeded == 1
    discover_route.assert_awaited_once_with(mesh_only)
    send_routed.assert_awaited_once()
    kwargs = send_routed.await_args.kwargs
    assert kwargs["path"] == path
    assert kwargs["target_eph_pk_b64"] == "target-eph-pk"
    assert kwargs["inner_event_type"] is FederationEventType.SPACE_MEMBER_ROLE_CHANGED
    assert kwargs["inner_payload"] == payload


# ─── The connection-server relay tier: acceptance is not delivery ─────────


class _RelayResultTransport:
    """A transport facade that always answers as the ``gfs_relay`` tier."""

    def __init__(self, result) -> None:
        self._result = result
        self.calls: list[str] = []

    async def send(self, *, instance, envelope_dict):
        self.calls.append(instance.id)
        return self._result


@pytest.mark.asyncio
async def test_a_relay_acceptance_never_marks_the_peer_reachable():
    """The relay answers a uniform 202 whether the household is online,
    offline or not even a client of that server — any other answer would
    be a presence oracle. Reading that 202 as reachability turns the
    SPA's dot green for a household that has received nothing, and fires
    ConnectionReachable (which wakes resyncs) on no evidence at all."""
    km = _make_kek_manager()
    fed_repo = InMemoryFederationRepo()
    peer_kp = generate_identity_keypair()
    inst, _ = _make_remote_instance(km, peer_kp=peer_kp)
    inst = dataclasses.replace(inst, unreachable_since="2026-09-18T00:00:00+00:00")
    await fed_repo.save_instance(inst)

    bus = EventBus()
    seen: list = []

    async def _record(event):
        seen.append(event)

    bus.subscribe(ConnectionReachable, _record)

    svc, _ = _make_service(federation_repo=fed_repo, key_manager=km, bus=bus)
    svc.attach_transport(
        _RelayResultTransport(
            _TransportSendResult(ok=True, via="gfs_relay", status_code=202),
        ),
    )

    result = await svc.send_event(
        to_instance_id=inst.id,
        event_type=FederationEventType.USER_UPDATED,
        payload={"user_id": "abc"},
    )

    assert result.ok is True
    assert result.via == "gfs_relay"
    assert fed_repo.reachable_calls == []
    assert seen == []


class _DownInbox:
    """An HTTPS inbox nobody answers (network error)."""

    async def send(self, *, instance, envelope_dict):
        return False, None


class _AcceptingRelay:
    def __init__(self) -> None:
        self.urls: list[str | None] = []

    async def send(self, *, instance, envelope_dict, gfs_url=None):
        self.urls.append(gfs_url)
        return True, 202


@pytest.mark.asyncio
async def test_a_paired_peer_reached_only_through_the_relay_is_not_marked_reachable():
    """The relay fallback for an opted-in PAIRED peer goes through the same
    acceptance-is-not-delivery rule as a link-joined one: the HTTPS inbox
    failed, the relay took it — ``note_relay_accepted``, never
    ``mark_reachable``."""
    km = _make_kek_manager()
    fed_repo = InMemoryFederationRepo()
    inst, _ = _make_remote_instance(km)
    inst = dataclasses.replace(
        inst,
        source=InstanceSource.MANUAL,
        gfs_relay=True,
        remote_keywrap_pk="cc" * 32,
        unreachable_since="2026-09-18T00:00:00+00:00",
    )
    await fed_repo.save_instance(inst)

    svc, _ = _make_service(federation_repo=fed_repo, key_manager=km)
    relay = _AcceptingRelay()

    async def _routes(_instance_id: str) -> list[str]:
        return ["https://gfs.example.org"]

    async def _no_signal(*_a, **_kw):
        return None

    transport = FederationTransport(
        own_instance_id=svc.own_instance_id,
        https_inbox=_DownInbox(),
        gfs_relay=relay,
        gfs_routes=_routes,
        signaling_send=_no_signal,
    )
    transport.mark_ice_primed()
    # No RTC in this test — the handshake path is covered elsewhere.
    transport._rtc_suppressed_until[inst.id] = float("inf")
    svc.attach_transport(transport)

    result = await svc.send_event(
        to_instance_id=inst.id,
        event_type=FederationEventType.USER_UPDATED,
        payload={"user_id": "abc"},
    )

    assert result.ok is True
    assert result.via == "gfs_relay"
    assert relay.urls == ["https://gfs.example.org"]
    assert fed_repo.reachable_calls == []
    assert svc.last_relay_accepted_at(inst.id) is not None


class _TooLargeRelay:
    async def send(self, *, instance, envelope_dict, gfs_url=None):
        return False, 413


@pytest.mark.asyncio
async def test_a_too_large_fallback_relay_still_queues_the_envelope():
    """Review fix: inbox down (network error) + relay refuses the frame as
    too large → the envelope must be QUEUED for HTTPS retry, and the peer
    marked unreachable, exactly as before the relay tier existed. Too-large
    is permanent only when the relay is the peer's sole tier."""
    km = _make_kek_manager()
    fed_repo = InMemoryFederationRepo()
    inst, _ = _make_remote_instance(km)
    inst = dataclasses.replace(
        inst,
        source=InstanceSource.MANUAL,
        gfs_relay=True,
        remote_keywrap_pk="cc" * 32,
    )
    await fed_repo.save_instance(inst)
    outbox = InMemoryOutboxRepo()
    svc, _ = _make_service(
        federation_repo=fed_repo,
        outbox_repo=outbox,
        key_manager=km,
    )

    async def _routes(_instance_id: str) -> list[str]:
        return ["https://gfs.example.org"]

    async def _no_signal(*_a, **_kw):
        return None

    transport = FederationTransport(
        own_instance_id=svc.own_instance_id,
        https_inbox=_DownInbox(),
        gfs_relay=_TooLargeRelay(),
        gfs_routes=_routes,
        signaling_send=_no_signal,
    )
    transport.mark_ice_primed()
    transport._rtc_suppressed_until[inst.id] = float("inf")
    svc.attach_transport(transport)

    result = await svc.send_event(
        to_instance_id=inst.id,
        event_type=FederationEventType.USER_UPDATED,
        payload={"user_id": "abc"},
    )

    assert result.ok is False
    assert result.error == DELIVERY_ERROR_QUEUED
    assert fed_repo.unreachable_calls == [inst.id]
    assert [e["instance_id"] for e in outbox.enqueued] == [inst.id]


@pytest.mark.asyncio
async def test_a_relay_acceptance_is_remembered_for_the_operator():
    """Acceptance is not delivery, but it is not nothing either: the
    operator needs to see "the connection server took it at T" beside
    "last connected", or a relay-only household is indistinguishable
    from one we never send to. Kept in memory, same UTC shape as the
    ``last_reachable_at`` column so the two compare directly."""
    km = _make_kek_manager()
    fed_repo = InMemoryFederationRepo()
    inst, _ = _make_remote_instance(km)
    await fed_repo.save_instance(inst)

    svc, _ = _make_service(federation_repo=fed_repo, key_manager=km)
    assert svc.last_relay_accepted_at(inst.id) is None
    svc.attach_transport(
        _RelayResultTransport(
            _TransportSendResult(ok=True, via="gfs_relay", status_code=202),
        ),
    )

    await svc.send_event(
        to_instance_id=inst.id,
        event_type=FederationEventType.USER_UPDATED,
        payload={"user_id": "abc"},
    )

    ts = svc.last_relay_accepted_at(inst.id)
    assert ts is not None
    # Naive UTC "YYYY-MM-DD HH:MM:SS" — SQLite ``datetime('now')`` shape.
    parsed = datetime.strptime(ts, "%Y-%m-%d %H:%M:%S")
    now = datetime.now(UTC).replace(tzinfo=None)
    assert abs((now - parsed).total_seconds()) < 5


@pytest.mark.asyncio
async def test_a_failed_relay_send_or_a_direct_delivery_is_not_a_relay_acceptance():
    km = _make_kek_manager()
    fed_repo = InMemoryFederationRepo()
    inst, _ = _make_remote_instance(km)
    await fed_repo.save_instance(inst)
    svc, _ = _make_service(federation_repo=fed_repo, key_manager=km)

    for result in (
        _TransportSendResult(ok=True, via="rtc"),
        _TransportSendResult(
            ok=False,
            via="gfs_relay",
            status_code=429,
            error=DELIVERY_ERROR_RELAY_THROTTLED,
        ),
    ):
        svc.attach_transport(_RelayResultTransport(result))
        await svc.send_event(
            to_instance_id=inst.id,
            event_type=FederationEventType.USER_UPDATED,
            payload={"user_id": "abc"},
        )

    assert svc.last_relay_accepted_at(inst.id) is None


@pytest.mark.asyncio
async def test_an_rtc_success_still_marks_the_peer_reachable():
    """Guard on the other side of the same branch — the relay carve-out
    must not quietly stop a real delivery from proving reachability."""
    km = _make_kek_manager()
    fed_repo = InMemoryFederationRepo()
    peer_kp = generate_identity_keypair()
    inst, _ = _make_remote_instance(km, peer_kp=peer_kp)
    inst = dataclasses.replace(inst, unreachable_since="2026-09-18T00:00:00+00:00")
    await fed_repo.save_instance(inst)

    bus = EventBus()
    seen: list = []

    async def _record(event):
        seen.append(event)

    bus.subscribe(ConnectionReachable, _record)

    svc, _ = _make_service(federation_repo=fed_repo, key_manager=km, bus=bus)
    svc.attach_transport(
        _RelayResultTransport(_TransportSendResult(ok=True, via="rtc")),
    )

    await svc.send_event(
        to_instance_id=inst.id,
        event_type=FederationEventType.USER_UPDATED,
        payload={"user_id": "abc"},
    )

    assert fed_repo.reachable_calls == [inst.id]
    assert [type(e) for e in seen] == [ConnectionReachable]


@pytest.mark.asyncio
async def test_a_relay_throttle_queues_the_event_but_does_not_condemn_the_peer():
    """429 is back-pressure on us, not evidence about them: the envelope
    is still durable, the household is not painted unreachable, and the
    caller is told the window is waitable."""
    km = _make_kek_manager()
    fed_repo = InMemoryFederationRepo()
    outbox_repo = InMemoryOutboxRepo()
    peer_kp = generate_identity_keypair()
    inst, _ = _make_remote_instance(km, peer_kp=peer_kp)
    await fed_repo.save_instance(inst)

    svc, _ = _make_service(
        federation_repo=fed_repo,
        outbox_repo=outbox_repo,
        key_manager=km,
    )
    svc.attach_transport(
        _RelayResultTransport(
            _TransportSendResult(
                ok=False,
                via="gfs_relay",
                status_code=429,
                error=DELIVERY_ERROR_RELAY_THROTTLED,
            ),
        ),
    )

    result = await svc.send_event(
        to_instance_id=inst.id,
        event_type=FederationEventType.USER_UPDATED,
        payload={"user_id": "abc"},
    )

    assert result.ok is False
    assert result.error == DELIVERY_ERROR_RELAY_THROTTLED
    assert result.retry_after_s == RELAY_THROTTLE_COOLDOWN_S
    # Durable — a throttle costs a delay, never an event.
    assert len(outbox_repo.enqueued) == 1
    # …and the household keeps its reachability state.
    assert fed_repo.unreachable_calls == []


@pytest.mark.asyncio
async def test_a_peer_inbox_429_queues_the_event_but_does_not_condemn_the_peer():
    """The peer's own inbox rate-limiting us (HTTP 429 over HTTPS) is the
    same back-pressure as a relay 429: the peer answered, so it is up. The
    envelope is parked in the outbox, and the household is not painted
    unreachable over a busy minute."""
    km = _make_kek_manager()
    fed_repo = InMemoryFederationRepo()
    outbox_repo = InMemoryOutboxRepo()
    peer_kp = generate_identity_keypair()
    inst, _ = _make_remote_instance(km, peer_kp=peer_kp)
    await fed_repo.save_instance(inst)

    svc, _ = _make_service(
        federation_repo=fed_repo,
        outbox_repo=outbox_repo,
        key_manager=km,
    )
    svc.attach_transport(
        _RelayResultTransport(
            _TransportSendResult(ok=False, via="https", status_code=429),
        ),
    )

    result = await svc.send_event(
        to_instance_id=inst.id,
        event_type=FederationEventType.USER_UPDATED,
        payload={"user_id": "abc"},
    )

    assert result.ok is False
    assert result.error == DELIVERY_ERROR_QUEUED
    assert len(outbox_repo.enqueued) == 1
    assert fed_repo.unreachable_calls == []


@pytest.mark.asyncio
async def test_a_frame_too_big_for_the_relay_is_not_queued_for_retry():
    """The cap is arithmetic, not weather: five retries re-derive the
    same refusal and then report it as a transient loss."""
    km = _make_kek_manager()
    fed_repo = InMemoryFederationRepo()
    outbox_repo = InMemoryOutboxRepo()
    peer_kp = generate_identity_keypair()
    inst, _ = _make_remote_instance(km, peer_kp=peer_kp)
    await fed_repo.save_instance(inst)

    svc, _ = _make_service(
        federation_repo=fed_repo,
        outbox_repo=outbox_repo,
        key_manager=km,
    )
    svc.attach_transport(
        _RelayResultTransport(
            _TransportSendResult(
                ok=False,
                via="gfs_relay",
                status_code=413,
                error=DELIVERY_ERROR_RELAY_TOO_LARGE,
            ),
        ),
    )

    result = await svc.send_event(
        to_instance_id=inst.id,
        event_type=FederationEventType.SPACE_MEDIA_BLOB,
        payload={"blob_id": "b1"},
    )

    assert result.ok is False
    assert result.error == DELIVERY_ERROR_RELAY_TOO_LARGE
    assert outbox_repo.enqueued == []
    assert fed_repo.unreachable_calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("transport_result", "queued"),
    [
        # Down: not queued, reported dropped (the caller re-routes).
        (_TransportSendResult(ok=False, via="https", error="connect refused"), False),
        # Back-pressure: the peer is up — queued as ever.
        (_TransportSendResult(ok=False, via="https", status_code=429), True),
    ],
)
async def test_a_send_that_must_not_queue_drops_a_failure_but_queues_back_pressure(
    transport_result, queued
):
    """``queue=False`` (a mesh route's first leg): a hop that is down keeps
    no copy in our outbox — sealed to a key the target drops within minutes,
    it would only land after the sends re-routed meanwhile. A 429 is the hop
    pushing back, not gone: that envelope is queued and goes shortly."""
    km = _make_kek_manager()
    fed_repo = InMemoryFederationRepo()
    outbox_repo = InMemoryOutboxRepo()
    inst, _ = _make_remote_instance(km)
    await fed_repo.save_instance(inst)
    svc, _ = _make_service(
        federation_repo=fed_repo, outbox_repo=outbox_repo, key_manager=km
    )
    svc.attach_transport(_RelayResultTransport(transport_result))

    result = await svc.send_event(
        to_instance_id=inst.id,
        event_type=FederationEventType.SPACE_ROUTED,
        payload={"route_id": "r"},
        queue=False,
    )

    assert result.ok is False
    assert bool(outbox_repo.enqueued) is queued
    if not queued:
        assert result.error == DELIVERY_ERROR_DROPPED
        assert fed_repo.unreachable_calls, "a hop that is down is still marked"


@pytest.mark.asyncio
async def test_a_first_hop_pushing_back_is_not_taken_for_a_dead_route():
    """A first hop that answers 429 is up: its queued envelope goes shortly,
    so the route stays and nothing is re-discovered (a flood under
    back-pressure would only add load where there is too much)."""
    km = _make_kek_manager()
    svc, _ = _make_service(
        federation_repo=InMemoryFederationRepo(),
        outbox_repo=InMemoryOutboxRepo(),
        key_manager=km,
    )
    path = [svc.own_instance_id, "busy-hop", "mesh-peer"]
    route_service, routed_handler, discover_route, send_routed = _make_mesh_pair(
        route=(path, "eph"),
    )

    async def _throttled(**kwargs):
        kwargs["first_leg"].append(
            DeliveryResult(
                instance_id="busy-hop",
                ok=False,
                status_code=429,
                error=DELIVERY_ERROR_QUEUED,
            )
        )
        return "route-id"

    send_routed.side_effect = _throttled
    svc.attach_mesh(route_service=route_service, routed_handler=routed_handler)

    result = await svc.send_with_mesh_fallback(
        to_instance_id="mesh-peer",
        event_type=FederationEventType.SPACE_SYNC_CHUNK,
        payload={"sync_id": "s1", "chunk": "{}"},
    )

    assert result.ok is True
    route_service.invalidate_if_eph.assert_not_awaited()
    assert discover_route.await_count == 1
    assert send_routed.await_args.kwargs["queue_first_leg"] is False


# ─── no_route mesh sends are retried (same deferred FIFO as the cooldown) ──


class _NoRouteUntilLearnedRouteService:
    """Route discovery that finds nothing until ``learn()`` — then the route
    is cached and every look hits it. No cooldown, so only the deferral's
    own timing decides when a re-send happens."""

    def __init__(self) -> None:
        self.known = False
        self.discoveries = 0

    def cooldown_remaining(self, target: str) -> float:
        return 0.0

    async def discover_route(self, target: str):
        self.discoveries += 1
        if not self.known:
            return None
        return ["self", "relay", target], "eph-pk"

    def cached_target_identity_pk(self, target: str) -> str:
        return "aa" * 32

    async def invalidate(self, target: str) -> None:  # pragma: no cover
        return None


def _mesh_svc_with_route(route) -> tuple[FederationService, Any, Any]:
    fed_repo = InMemoryFederationRepo()
    svc, _ = _make_service(federation_repo=fed_repo)
    fed_repo.add_space_member("space-1", "mesh-only-peer")
    routed = _RecordingRoutedHandler()
    svc._route_service = route
    svc._routed_handler = routed
    return svc, fed_repo, routed


@pytest.mark.asyncio
async def test_a_no_route_post_reaches_the_member_once_a_route_is_learned(
    monkeypatch,
):
    """End to end through the real ``send_with_mesh_fallback``: discovery
    finds no route, so the post is queued instead of lost. When a route to
    that member is learned, the queue drains at once — it does not sit out
    its (long) backoff."""
    monkeypatch.setattr(federation_service_mod, "MESH_DEFERRED_SEND_MARGIN_S", 600.0)
    route = _NoRouteUntilLearnedRouteService()
    svc, _repo, routed = _mesh_svc_with_route(route)

    result = await svc.broadcast_to_space_members(
        "space-1",
        FederationEventType.SPACE_POST_CREATED,
        {"space_id": "space-1", "post_id": "p1"},
    )
    (only,) = result.results
    assert only.error == DELIVERY_ERROR_MESH_DEFERRED
    assert result.terminal_failures == ()
    assert routed.sent == []

    route.known = True
    svc.on_route_learned("someone-else")  # another target: no effect
    await asyncio.sleep(0.02)
    assert routed.sent == []
    svc.on_route_learned("mesh-only-peer")
    await _drain_deferred(svc)

    assert routed.sent == [
        (
            ["self", "relay", "mesh-only-peer"],
            "space_post_created",
            {"space_id": "space-1", "post_id": "p1"},
        )
    ]


@pytest.mark.asyncio
async def test_a_no_route_post_is_delivered_on_a_timed_retry(no_margin):
    """No route event at all: the backoff alone re-discovers, and the
    second look finds the route."""
    route = _NoRouteUntilLearnedRouteService()
    svc, _repo, routed = _mesh_svc_with_route(route)
    discoveries_seen: list[int] = []

    original = route.discover_route

    async def _learn_on_second_look(target: str):
        discoveries_seen.append(route.discoveries)
        if route.discoveries >= 1:
            route.known = True
        return await original(target)

    route.discover_route = _learn_on_second_look  # type: ignore[method-assign]
    await svc.broadcast_to_space_members(
        "space-1",
        FederationEventType.SPACE_POST_CREATED,
        {"space_id": "space-1", "post_id": "p1"},
    )
    await _drain_deferred(svc)

    assert route.discoveries == 2
    assert [s[1] for s in routed.sent] == ["space_post_created"]


@pytest.mark.asyncio
async def test_a_no_route_queue_gives_up_after_its_budget(caplog, no_margin):
    """A member that stays unreachable is not retried forever: after the
    budget, one WARNING names the event types and spaces given up on."""
    budget = len(federation_service_mod.MESH_DEFERRED_RETRY_BACKOFF_S)
    svc, space_id, patcher, calls = _broadcast_svc_with_scripted_results(
        {"mesh-only-peer": [_no_route()] * (1 + budget)}
    )
    with patcher, caplog.at_level(logging.WARNING, logger="socialhome"):
        first = await svc.broadcast_to_space_members(
            space_id=space_id,
            event_type=FederationEventType.SPACE_POST_CREATED,
            payload={"space_id": space_id, "post_id": "p1"},
        )
        await svc.broadcast_to_space_members(
            space_id=space_id,
            event_type=FederationEventType.SPACE_TASK_CREATED,
            payload={"space_id": space_id, "task_id": "t1"},
        )
        await _drain_deferred(svc)

    assert first.results[0].error == DELIVERY_ERROR_MESH_DEFERRED
    assert len(calls) == 1 + budget
    assert svc._deferred_mesh_queues == {}
    assert "giving up on 2 deferred send(s) to mesh-only-peer" in caplog.text
    assert f"space_post_created@{space_id}" in caplog.text
    assert f"space_task_created@{space_id}" in caplog.text


@pytest.mark.asyncio
async def test_no_route_and_cooldown_deferrals_share_one_ordered_queue(no_margin):
    """A broadcast in route cooldown, then one that would find no route, go
    to the same member: both wait in ONE FIFO, and a no_route miss on the
    head keeps the head first — A is delivered before B, never overtaken."""
    svc, space_id, patcher, calls = _broadcast_svc_with_scripted_results(
        {
            "mesh-only-peer": [
                _cooldown(after=0.02),
                _no_route(),
                DeliveryResult(instance_id="mesh-only-peer", ok=True),
                DeliveryResult(instance_id="mesh-only-peer", ok=True),
            ],
        }
    )
    with patcher:
        await svc.broadcast_to_space_members(
            space_id=space_id,
            event_type=FederationEventType.SPACE_POST_CREATED,
            payload={"space_id": space_id, "post_id": "A"},
        )
        await svc.broadcast_to_space_members(
            space_id=space_id,
            event_type=FederationEventType.SPACE_POST_UPDATED,
            payload={"space_id": space_id, "post_id": "B"},
        )
        assert len(svc._deferred_mesh_tasks) == 1
        await _drain_deferred(svc)

    assert [c[2]["post_id"] for c in calls] == ["A", "A", "A", "B"]


@pytest.mark.asyncio
async def test_a_no_route_retry_skips_a_household_removed_meanwhile(
    caplog, no_margin, monkeypatch
):
    """Members only: a household removed from the space while its no_route
    retry waits gets nothing — membership is re-read before every re-send."""
    monkeypatch.setattr(
        federation_service_mod, "MESH_DEFERRED_RETRY_BACKOFF_S", (0.05, 0.0, 0.0)
    )
    svc, space_id, patcher, calls = _broadcast_svc_with_scripted_results(
        {"mesh-only-peer": [_no_route()]}
    )
    with patcher, caplog.at_level(logging.WARNING, logger="socialhome"):
        await svc.broadcast_to_space_members(
            space_id=space_id,
            event_type=FederationEventType.SPACE_POST_CREATED,
            payload={"space_id": space_id, "post_id": "p1"},
        )
        svc._federation_repo._space_members.discard((space_id, "mesh-only-peer"))
        await _drain_deferred(svc)

    assert len(calls) == 1
    assert "no longer a member" in caplog.text


@pytest.mark.asyncio
async def test_a_permanent_mesh_miss_on_a_re_send_costs_only_that_item(
    caplog, no_margin
):
    """A re-send that fails for a reason a retry cannot fix (no mesh wired
    any more) loses that item with a WARNING; the queue moves on."""
    svc, space_id, patcher, calls = _broadcast_svc_with_scripted_results(
        {
            "mesh-only-peer": [
                _no_route(),
                DeliveryResult(
                    instance_id="mesh-only-peer", ok=False, error="not_confirmed"
                ),
                DeliveryResult(instance_id="mesh-only-peer", ok=True),
            ],
        }
    )
    with patcher, caplog.at_level(logging.WARNING, logger="socialhome"):
        for post in ("A", "B"):
            await svc.broadcast_to_space_members(
                space_id=space_id,
                event_type=FederationEventType.SPACE_POST_CREATED,
                payload={"space_id": space_id, "post_id": post},
            )
        await _drain_deferred(svc)

    assert [c[2]["post_id"] for c in calls] == ["A", "A", "B"]
    assert "not_confirmed" in caplog.text


def test_attach_mesh_subscribes_to_learned_routes():
    svc, _ = _make_service()
    route = MagicMock()
    svc.attach_mesh(route_service=route, routed_handler=MagicMock())
    route.add_route_learned_listener.assert_called_once_with(svc.on_route_learned)


@pytest.mark.asyncio
async def test_a_member_coming_back_online_drains_its_deferred_queue(monkeypatch):
    """``ConnectionReachable`` for a member with a deferred queue (it became
    a direct peer and answered again) re-sends at once instead of after the
    backoff. The event for another household wakes nothing."""
    monkeypatch.setattr(federation_service_mod, "MESH_DEFERRED_SEND_MARGIN_S", 600.0)
    route = _NoRouteUntilLearnedRouteService()
    svc, _repo, routed = _mesh_svc_with_route(route)
    await svc.broadcast_to_space_members(
        "space-1",
        FederationEventType.SPACE_POST_CREATED,
        {"space_id": "space-1", "post_id": "p1"},
    )
    assert svc._deferred_mesh_tasks

    route.known = True
    await svc._bus.publish(ConnectionReachable(instance_id="someone-else"))
    await asyncio.sleep(0.02)
    assert routed.sent == []
    await svc._bus.publish(ConnectionReachable(instance_id="mesh-only-peer"))
    await _drain_deferred(svc)

    assert [s[1] for s in routed.sent] == ["space_post_created"]


# ─── Review regressions: self-wake, byte budget ──────────────────────────


class _FloodingRouteService:
    """Every fresh discovery floods, caches a route and fires the
    route-learned listeners — what ``RouteDiscoveryService._cache_route``
    does. ``invalidate`` drops the cache, as after a failed routed send."""

    def __init__(self) -> None:
        self.listeners: list = []
        self.cached = False
        self.floods = 0

    def add_route_learned_listener(self, listener) -> None:
        self.listeners.append(listener)

    def cooldown_remaining(self, target: str) -> float:
        return 0.0

    async def discover_route(self, target: str):
        if not self.cached:
            self.floods += 1
            self.cached = True
            for listener in self.listeners:
                listener(target)
        return ["self", "relay", target], "eph"

    async def invalidate(self, target: str) -> None:
        self.cached = False

    async def invalidate_if_eph(self, target: str, *, target_eph_pk: str) -> bool:
        dropped, self.cached = self.cached, False
        return dropped

    def cached_target_identity_pk(self, target: str) -> str:
        return "aa" * 32


class _AlwaysFailingRoutedHandler:
    async def send_routed(self, **_kw) -> None:
        raise RuntimeError("relay gone")


@pytest.mark.asyncio
async def test_a_drain_does_not_wake_itself_and_burn_its_backoff(monkeypatch):
    """A ``routed_send_failed`` re-send re-discovers, and the route it caches
    fires ``on_route_learned`` for the very target being drained. That wake
    must not cut the drain's own next wait short — the budget takes the full
    backoff, with one discovery round per re-send, not a flood per tick."""
    backoff = (0.0, 0.15, 0.15, 0.15)
    monkeypatch.setattr(federation_service_mod, "MESH_DEFERRED_SEND_MARGIN_S", 0.0)
    monkeypatch.setattr(
        federation_service_mod, "MESH_DEFERRED_RETRY_BACKOFF_S", backoff
    )
    fed_repo = InMemoryFederationRepo()
    svc, _ = _make_service(federation_repo=fed_repo)
    fed_repo.add_space_member("s", "peer")
    route = _FloodingRouteService()
    svc._route_service = route
    svc._routed_handler = _AlwaysFailingRoutedHandler()
    route.add_route_learned_listener(svc.on_route_learned)

    started = time.monotonic()
    result = await svc.broadcast_to_space_members(
        "s",
        FederationEventType.SPACE_POST_CREATED,
        {"space_id": "s", "post_id": "p"},
    )
    assert result.results[0].error == DELIVERY_ERROR_MESH_DEFERRED
    for _ in range(300):
        if not svc._deferred_mesh_tasks:
            break
        await asyncio.sleep(0.01)
    elapsed = time.monotonic() - started
    await svc.stop()

    assert not svc._deferred_mesh_tasks
    assert elapsed >= sum(backoff)
    # The first send floods twice (cold cache, then the forced re-discovery
    # after its failure); every re-send reuses that cache and floods once.
    assert route.floods == 2 + len(backoff)


@pytest.mark.asyncio
async def test_an_oversized_payload_is_not_deferred(caplog, monkeypatch, no_margin):
    monkeypatch.setattr(federation_service_mod, "MAX_DEFERRED_MESH_PAYLOAD_BYTES", 64)
    svc, space_id, patcher, _calls = _broadcast_svc_with_scripted_results(
        {"mesh-only-peer": [_no_route()]}
    )
    with patcher, caplog.at_level(logging.WARNING, logger="socialhome"):
        result = await svc.broadcast_to_space_members(
            space_id=space_id,
            event_type=FederationEventType.SPACE_POST_CREATED,
            payload={"space_id": space_id, "blob": "x" * 200},
        )
        await svc.stop()
    assert [r.error for r in result.terminal_failures] == [
        DELIVERY_ERROR_MESH_DEFER_FULL
    ]
    assert svc._deferred_mesh_bytes == 0
    assert "too large to defer" in caplog.text


@pytest.mark.asyncio
async def test_the_deferred_byte_budget_is_a_terminal_miss(caplog, monkeypatch):
    """Past the total byte budget nothing more is queued (WARNING, once per
    target); draining or stopping returns the bytes."""
    monkeypatch.setattr(federation_service_mod, "MAX_DEFERRED_MESH_BYTES", 150)
    svc, space_id, patcher, _calls = _broadcast_svc_with_scripted_results(
        {"mesh-only-peer": [_cooldown(after=30.0)]}
    )
    with patcher, caplog.at_level(logging.WARNING, logger="socialhome"):
        results = [
            await svc.broadcast_to_space_members(
                space_id=space_id,
                event_type=FederationEventType.SPACE_POST_CREATED,
                payload={"space_id": space_id, "post_id": f"p{i}", "pad": "y" * 40},
            )
            for i in range(3)
        ]
        assert 0 < svc._deferred_mesh_bytes <= 150
        await svc.stop()
    assert results[0].terminal_failures == ()
    assert [r.error for r in results[-1].terminal_failures] == [
        DELIVERY_ERROR_MESH_DEFER_FULL
    ]
    assert "byte budget" in caplog.text
    assert svc._deferred_mesh_bytes == 0


@pytest.mark.asyncio
async def test_delivered_and_given_up_items_return_their_bytes(no_margin):
    budget = len(federation_service_mod.MESH_DEFERRED_RETRY_BACKOFF_S)
    svc, space_id, patcher, _calls = _broadcast_svc_with_scripted_results(
        {
            "mesh-only-peer": [_no_route()] * (1 + budget),
            "other-peer": [
                _no_route("other-peer"),
                DeliveryResult(instance_id="other-peer", ok=True),
            ],
        }
    )
    with patcher:
        await svc.broadcast_to_space_members(
            space_id=space_id,
            event_type=FederationEventType.SPACE_POST_CREATED,
            payload={"space_id": space_id, "post_id": "p1"},
        )
        assert svc._deferred_mesh_bytes > 0
        await _drain_deferred(svc)
    assert svc._deferred_mesh_bytes == 0


# ─── send_event_via_gfs — one named connection server (v_53) ─────────────


class _OneServerRelay:
    def __init__(self, result: tuple[bool, int | None] = (True, 202)) -> None:
        self.result = result
        self.calls: list[tuple[str | None, dict]] = []

    async def send(self, *, instance, envelope_dict, gfs_url=None):
        self.calls.append((gfs_url, envelope_dict))
        return self.result


async def _svc_for_one_server(relay):
    km = _make_kek_manager()
    fed_repo = InMemoryFederationRepo()
    inst, session_key = _make_remote_instance(km)
    inst = dataclasses.replace(
        inst,
        source=InstanceSource.MANUAL,
        gfs_relay=True,
        remote_keywrap_pk="cc" * 32,
    )
    await fed_repo.save_instance(inst)
    outbox = InMemoryOutboxRepo()
    svc, _ = _make_service(federation_repo=fed_repo, outbox_repo=outbox, key_manager=km)

    async def _no_signal(*_a, **_kw):
        return None

    async def _routes(_iid: str) -> list[str]:
        return ["https://round-robin.example"]

    transport = FederationTransport(
        own_instance_id=svc.own_instance_id,
        https_inbox=_DownInbox(),
        gfs_relay=relay,
        gfs_routes=_routes,
        signaling_send=_no_signal,
    )
    transport.mark_ice_primed()
    svc.attach_transport(transport)
    return svc, inst, session_key, fed_repo, outbox


@pytest.mark.asyncio
async def test_send_event_via_gfs_seals_like_send_event_and_uses_only_that_server():
    relay = _OneServerRelay()
    svc, inst, session_key, fed_repo, outbox = await _svc_for_one_server(relay)

    result = await svc.send_event_via_gfs(
        to_instance_id=inst.id,
        event_type=FederationEventType.GFS_RELAY_PROBE,
        payload={"nonce": "n" * 22},
        gfs_url="https://chosen.example",
    )

    assert result.ok is True and result.via == "gfs_relay"
    [(url, env)] = relay.calls
    assert url == "https://chosen.example"
    assert env["event_type"] == "gfs_relay_probe"
    assert env["to_instance"] == inst.id
    assert env["space_id"] is None
    assert "signatures" in env
    plain = svc._decrypt_payload(env["encrypted_payload"], session_key)
    assert json.loads(plain) == {"nonce": "n" * 22}
    # Acceptance is not delivery; nothing queued, reachability untouched.
    # And a probe's 202 is not traffic: every GFS answers 202 to every
    # probe, so recording it would paint a healthy direct peer "relay only"
    # after each discovery round.
    assert svc.last_relay_accepted_at(inst.id) is None
    assert fed_repo.reachable_calls == [] and fed_repo.unreachable_calls == []
    assert outbox.enqueued == []


@pytest.mark.asyncio
async def test_send_event_via_gfs_failure_is_best_effort():
    relay = _OneServerRelay((False, None))
    svc, inst, _key, fed_repo, outbox = await _svc_for_one_server(relay)

    result = await svc.send_event_via_gfs(
        to_instance_id=inst.id,
        event_type=FederationEventType.GFS_RELAY_PROBE_ACK,
        payload={"nonce": "n" * 22},
        gfs_url="https://chosen.example",
    )

    assert result.ok is False and result.error == "gfs_relay_failed"
    assert outbox.enqueued == []
    assert fed_repo.unreachable_calls == []
    assert svc.last_relay_accepted_at(inst.id) is None


@pytest.mark.asyncio
async def test_send_event_via_gfs_unknown_peer_no_transport_and_bad_key():
    svc, _ = _make_service()
    result = await svc.send_event_via_gfs(
        to_instance_id="nobody",
        event_type=FederationEventType.GFS_RELAY_PROBE,
        payload={"nonce": "n" * 22},
        gfs_url="https://x",
    )
    assert result.error == "unknown_instance"

    km = _make_kek_manager()
    fed_repo = InMemoryFederationRepo()
    inst, _ = _make_remote_instance(km)
    await fed_repo.save_instance(inst)
    svc, _ = _make_service(federation_repo=fed_repo, key_manager=km)
    result = await svc.send_event_via_gfs(
        to_instance_id=inst.id,
        event_type=FederationEventType.GFS_RELAY_PROBE,
        payload={"nonce": "n" * 22},
        gfs_url="https://x",
    )
    assert result.error == "gfs_relay_unavailable"

    relay = _OneServerRelay()
    svc, inst, _k, fed_repo, _o = await _svc_for_one_server(relay)
    await fed_repo.save_instance(
        dataclasses.replace(inst, key_self_to_remote="not-a-ciphertext")
    )
    result = await svc.send_event_via_gfs(
        to_instance_id=inst.id,
        event_type=FederationEventType.GFS_RELAY_PROBE,
        payload={"nonce": "n" * 22},
        gfs_url="https://x",
    )
    assert result.error == "key_decrypt_error"
    assert relay.calls == []


@pytest.mark.asyncio
async def test_broadcast_to_space_members_only_instances_narrows_never_widens(
    monkeypatch,
):
    """``only_instances`` (v_55 space chat) keeps the fan-out to the member
    households it names — a follower-only household is skipped — and never
    adds a household that is not a member of the space."""
    km = _make_kek_manager()
    fed_repo = InMemoryFederationRepo()
    writer, _ = _make_remote_instance(km)
    follower, _ = _make_remote_instance(km)
    outsider, _ = _make_remote_instance(km)
    for inst in (writer, follower, outsider):
        await fed_repo.save_instance(inst)
    fed_repo.add_space_member("sp", writer.id)
    fed_repo.add_space_member("sp", follower.id)
    svc, _ = _make_service(federation_repo=fed_repo, key_manager=km)
    sent: list[str] = []

    async def _send(_self, *, to_instance_id, event_type, payload, space_id=None):
        sent.append(to_instance_id)
        return MagicMock(ok=True)

    monkeypatch.setattr(FederationService, "send_with_mesh_fallback", _send)
    result = await svc.broadcast_to_space_members(
        "sp",
        FederationEventType.SPACE_CHAT_MESSAGE_CREATED,
        {"content": "hi"},
        only_instances={writer.id, outsider.id},
    )
    assert sent == [writer.id]
    assert result.attempted == 1


# ── send_event_once — one attempt to a row we no longer hold ───────────


def _ok_http(status: int = 200):
    resp = AsyncMock()
    resp.status_code = status
    resp.__aenter__ = AsyncMock(return_value=resp)
    resp.__aexit__ = AsyncMock(return_value=False)
    http = _MockHttp()
    http.post = MagicMock(return_value=resp)
    return http


@pytest.mark.asyncio
async def test_send_event_once_seals_with_the_given_row_not_the_repo():
    """The pairing-cancel abort: the row is already gone from the repo, so
    the envelope is sealed with the captured instance and POSTed to its
    inbox — nothing is looked up, marked or queued."""
    km = _make_kek_manager()
    fed_repo = InMemoryFederationRepo()  # empty: the row was removed
    outbox_repo = InMemoryOutboxRepo()
    inst, _key = _make_remote_instance(km, peer_kp=generate_identity_keypair())
    http = _ok_http()
    svc, _ = _make_service(
        federation_repo=fed_repo,
        outbox_repo=outbox_repo,
        key_manager=km,
        http_client=http,
    )

    result = await svc.send_event_once(
        instance=inst,
        event_type=FederationEventType.PAIRING_ABORT,
        payload={"reason": "cancelled"},
    )

    assert result.ok is True
    posted = http.post.call_args
    assert posted.args[0] == inst.remote_inbox_url
    envelope = posted.kwargs["json"]
    assert envelope["event_type"] == FederationEventType.PAIRING_ABORT.value
    assert envelope["to_instance"] == inst.id
    assert "reason" not in str(envelope)  # encrypted, never plaintext
    assert outbox_repo.enqueued == []
    assert fed_repo.reachable_calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["status", "raise"])
async def test_send_event_once_failure_is_never_queued(failure):
    km = _make_kek_manager()
    fed_repo = InMemoryFederationRepo()
    outbox_repo = InMemoryOutboxRepo()
    inst, _key = _make_remote_instance(km, peer_kp=generate_identity_keypair())
    if failure == "status":
        http = _ok_http(503)
    else:
        http = _MockHttp()
        http.post = MagicMock(side_effect=Exception("connection refused"))
    svc, _ = _make_service(
        federation_repo=fed_repo,
        outbox_repo=outbox_repo,
        key_manager=km,
        http_client=http,
    )

    result = await svc.send_event_once(
        instance=inst,
        event_type=FederationEventType.PAIRING_ABORT,
        payload={},
    )

    assert result.ok is False
    assert outbox_repo.enqueued == []
    assert fed_repo.unreachable_calls == []


@pytest.mark.asyncio
async def test_send_event_once_without_an_inbox_sends_nothing():
    km = _make_kek_manager()
    inst, _key = _make_remote_instance(km, peer_kp=generate_identity_keypair())
    http = _ok_http()
    svc, _ = _make_service(
        federation_repo=InMemoryFederationRepo(),
        outbox_repo=InMemoryOutboxRepo(),
        key_manager=km,
        http_client=http,
    )
    result = await svc.send_event_once(
        instance=dataclasses.replace(inst, remote_inbox_url=""),
        event_type=FederationEventType.PAIRING_ABORT,
        payload={},
    )
    assert result.ok is False and result.error == "no_inbox_url"
    http.post.assert_not_called()


@pytest.mark.asyncio
async def test_send_event_once_with_an_unreadable_key_sends_nothing():
    km = _make_kek_manager()
    inst, _key = _make_remote_instance(km, peer_kp=generate_identity_keypair())
    http = _ok_http()
    svc, _ = _make_service(
        federation_repo=InMemoryFederationRepo(),
        outbox_repo=InMemoryOutboxRepo(),
        key_manager=km,
        http_client=http,
    )
    result = await svc.send_event_once(
        instance=dataclasses.replace(inst, key_self_to_remote="garbage"),
        event_type=FederationEventType.PAIRING_ABORT,
        payload={},
    )
    assert result.ok is False and result.error == "key_decrypt_error"
    http.post.assert_not_called()


# ── An approved trust-relay pair confirms on the requester's first word ──


async def _approval_row_service(status=PairingStatus.PENDING_SENT, *, keyed=True):
    km = _make_kek_manager()
    fed_repo = InMemoryFederationRepo()
    peer_kp = generate_identity_keypair()
    session_key = os.urandom(32)
    inst, _ = _make_remote_instance(km, peer_kp=peer_kp, session_key=session_key)
    inst = dataclasses.replace(inst, status=status, relay_via="peer-b")
    if not keyed:
        inst = dataclasses.replace(inst, remote_identity_pk="", key_self_to_remote="")
    await fed_repo.save_instance(inst)
    bus = EventBus()
    confirmed: list[PairingConfirmed] = []
    bus.subscribe(PairingConfirmed, confirmed.append)
    svc, _ = _make_service(federation_repo=fed_repo, key_manager=km, bus=bus)
    return svc, fed_repo, inst, peer_kp, session_key, km, confirmed


@pytest.mark.asyncio
async def test_first_envelope_from_an_approved_requester_confirms_the_pair():
    svc, repo, inst, peer_kp, key, km, confirmed = await _approval_row_service()
    seen_status: list[PairingStatus] = []

    async def _handler(event):
        seen_status.append((await repo.get_instance(inst.id)).status)

    svc._event_registry.register(FederationEventType.USER_UPDATED, _handler)
    raw = _make_valid_envelope(
        svc=svc, peer_kp=peer_kp, session_key=key, km=km, peer_inst=inst
    )

    assert await svc.handle_inbound_envelope(
        inbox_id=inst.local_inbox_id, raw_body=raw
    ) == {"status": "ok"}

    assert (await repo.get_instance(inst.id)).status is PairingStatus.CONFIRMED
    assert [e.instance_id for e in confirmed] == [inst.id]
    # Confirmed before the event reached its handler.
    assert seen_status == [PairingStatus.CONFIRMED]


@pytest.mark.asyncio
async def test_a_forged_envelope_never_confirms_an_approval():
    """Signed by someone else → refused before the step; row stays."""
    svc, repo, inst, _peer_kp, key, km, confirmed = await _approval_row_service()
    raw = _make_valid_envelope(
        svc=svc,
        peer_kp=generate_identity_keypair(),
        session_key=key,
        km=km,
        peer_inst=inst,
    )
    with pytest.raises(ValueError):
        await svc.handle_inbound_envelope(inbox_id=inst.local_inbox_id, raw_body=raw)
    assert (await repo.get_instance(inst.id)).status is PairingStatus.PENDING_SENT
    assert confirmed == []


@pytest.mark.asyncio
async def test_a_pairing_code_half_pair_is_never_confirmed_by_the_peer():
    svc, repo, inst, peer_kp, key, km, confirmed = await _approval_row_service(
        PairingStatus.PENDING_RECEIVED
    )
    raw = _make_valid_envelope(
        svc=svc, peer_kp=peer_kp, session_key=key, km=km, peer_inst=inst
    )
    await svc.handle_inbound_envelope(inbox_id=inst.local_inbox_id, raw_body=raw)
    assert (await repo.get_instance(inst.id)).status is PairingStatus.PENDING_RECEIVED
    assert confirmed == []


@pytest.mark.asyncio
async def test_relay_approval_contact_ignores_a_request_row():
    """Our own provisional request (no key) is confirmed only by the ack."""
    svc, repo, inst, *_rest, confirmed = await _approval_row_service(keyed=False)
    await svc._on_relay_approval_contact(inst.id)
    assert (await repo.get_instance(inst.id)).status is PairingStatus.PENDING_SENT
    assert confirmed == []


@pytest.mark.asyncio
async def test_relay_approval_contact_after_a_cancel_is_a_no_op():
    svc, repo, inst, *_rest, confirmed = await _approval_row_service()
    repo._instances.pop(inst.id)
    await svc._on_relay_approval_contact(inst.id)
    assert await repo.get_instance(inst.id) is None
    assert confirmed == []


async def test_drop_queued_drops_only_that_households_envelopes_of_those_types():
    """§CP.F2: a queued envelope was sealed under the rules of its time —
    a guardian block lets the caller drop it and re-send the current state."""
    outbox = InMemoryOutboxRepo()
    svc, _ = _make_service(outbox_repo=outbox)
    for inst, et in (
        ("peer-b", FederationEventType.USER_UPDATED),
        ("peer-b", FederationEventType.SPACE_POST_CREATED),
        ("peer-c", FederationEventType.USER_UPDATED),
    ):
        await outbox.enqueue(instance_id=inst, event_type=et, payload_json="{}")
    dropped = await svc.drop_queued(
        "peer-b", frozenset({FederationEventType.USER_UPDATED})
    )
    assert dropped == 1
    assert [(e["instance_id"], e["event_type"]) for e in outbox.enqueued] == [
        ("peer-b", FederationEventType.SPACE_POST_CREATED),
        ("peer-c", FederationEventType.USER_UPDATED),
    ]


async def test_has_queued_for_answers_per_household():
    """A seat with an envelope still queued must not be purged with it."""
    outbox = InMemoryOutboxRepo()
    svc, _ = _make_service(outbox_repo=outbox)
    await outbox.enqueue(
        instance_id="peer-b",
        event_type=FederationEventType.SPACE_INSTANCE_LEFT,
        payload_json="{}",
    )
    await outbox.enqueue(
        instance_id="peer-c",
        event_type=FederationEventType.INSTANCE_CAPABILITIES_UPDATED,
        payload_json="{}",
    )
    assert await svc.has_queued_for("peer-b") is True
    # The start-up capabilities announce keeps no seat alive.
    assert await svc.has_queued_for("peer-c") is False


async def test_drop_queued_with_key_prefix_drops_only_that_households_keyed_rows():
    """A highlight's removal drops what is still queued for the highlight
    to that household (outbox key prefix) — nothing else."""
    outbox = InMemoryOutboxRepo()
    svc, _ = _make_service(outbox_repo=outbox)
    HA = FederationEventType.HIGHLIGHT_FRAME_APPENDED
    for inst, key in (
        ("peer-b", "highlight:h1:frame:f1"),
        ("peer-b", "highlight:h1:frame:f2"),
        ("peer-b", "highlight:h2:frame:f3"),
        ("peer-b", None),
        ("peer-c", "highlight:h1:frame:f1"),
    ):
        await outbox.enqueue(
            instance_id=inst, event_type=HA, payload_json="{}", supersede_key=key
        )
    assert await svc.drop_queued_with_key_prefix("peer-b", "highlight:h1:") == 2
    assert [(e["instance_id"], e["supersede_key"]) for e in outbox.enqueued] == [
        ("peer-b", "highlight:h2:frame:f3"),
        ("peer-b", None),
        ("peer-c", "highlight:h1:frame:f1"),
    ]


@pytest.mark.asyncio
async def test_a_queued_delete_is_keyed_by_who_signed_it():
    """Adversarial review F2: a delete queued for an offline peer carries its
    origin in the outbox key — ours apart from relayed ones, relayed ones per
    origin — so the outbox can cap how many relayed ones stay 30 days."""
    svc, outbox_repo, inst = await _offline_peer_service(_failing_http())
    for moment_id, origin in (
        ("fake-1", "inst-mallory"),
        ("ours-1", svc.own_instance_id),
    ):
        await svc.send_event(
            to_instance_id=inst.id,
            event_type=FederationEventType.MOMENT_DELETED,
            payload={
                "moment_id": moment_id,
                "author_user_id": "u",
                "origin_instance_id": origin,
            },
        )
    assert [r["supersede_key"] for r in outbox_repo.enqueued] == [
        f"{fr.relayed_delete_prefix('inst-mallory')}fake-1",
        f"{fr.OWN_DELETE_KEY_PREFIX}ours-1",
    ]


def test_media_chunk_bytes_follows_the_peers_media_channel():
    """Chunks fit the household's channel (negotiated limit), and the
    HTTPS inbox when there is no channel."""
    from types import SimpleNamespace

    kp = generate_identity_keypair()
    svc = _svc_with(kp, MagicMock(), MagicMock())
    assert (
        svc.media_chunk_bytes("peer-x", file_size_bytes=0) == HTTPS_CHUNK_BYTES
    )  # no transport
    limits = {"old": 262144, "new": 1024 * 1024}
    svc.attach_transport(SimpleNamespace(media_max_message_size=limits.get))
    assert svc.media_chunk_bytes("none", file_size_bytes=0) == HTTPS_CHUNK_BYTES
    assert (
        svc.media_chunk_bytes("old", file_size_bytes=0) == 262144 - FRAME_OVERHEAD_BYTES
    )
    assert svc.media_chunk_bytes("new", file_size_bytes=0) == media_chunk_bytes(
        1024 * 1024, file_size_bytes=0
    )
    # A tiny channel, or one too small for this file in 4096 chunks →
    # the inbox size (which the sender then routes over HTTPS).
    limits["tiny"] = 1
    assert svc.media_chunk_bytes("tiny", file_size_bytes=0) == HTTPS_CHUNK_BYTES
    limits["floor"] = 80 * 1024
    assert svc.media_chunk_bytes("floor", file_size_bytes=0) == 64 * 1024
    assert (
        svc.media_chunk_bytes("floor", file_size_bytes=300 * 1024 * 1024)
        == HTTPS_CHUNK_BYTES
    )
    with pytest.raises(TypeError):
        svc.media_chunk_bytes("floor")  # type: ignore[call-arg]


# ─── Binary media over HTTPS (v_81, a binary body on the same inbox) ───────
#
# Sender: a CONFIRMED v_81 peer with no open media channel gets the chunk as
# one binary body on its inbox URL (no base64); older peers keep the JSON
# path. Receiver: the body runs the SAME §24.11 inbox pipeline, then the
# shared media tail (frame suite, AEAD suite, decrypt, chunk_sha256 binding).


class _CaptureHttpsMediaTransport(_CaptureMediaTransport):
    """Adds the HTTPS binary media leg; the channel is down by default."""

    def __init__(self) -> None:
        super().__init__()
        self.media_ready = False
        self.https_media: list[tuple[dict, bytes]] = []
        self.https_result = MediaPostResult(ok=True, status_code=200)

    async def send_media_https(
        self, *, instance, header_dict, payload_bytes, web_address=None
    ):
        self.https_media.append((header_dict, payload_bytes))
        return self.https_result


def _paired_https(*, peer_proto_version: int | None = None):
    p = _paired(
        peer_proto_version=(
            FederationCapability.MIN_FOR_MEDIA_HTTPS
            if peer_proto_version is None
            else peer_proto_version
        )
    )
    p.cap = _CaptureHttpsMediaTransport()
    p.svc_a.attach_transport(p.cap)
    p.inbox_id = p.repo_b._instances[p.a_id].local_inbox_id
    return p


def _frame_from(p, *, raw=b"chunk", meta_extra=None, drop_frame_suite=False):
    """A frame built with the production builder, with metadata knobs."""
    enc_a = FederationEncoder(p.a_kp.private_key)
    header, sealed = _build_media_envelope(
        encoder=enc_a,
        session_key=p.session,
        from_instance=p.a_id,
        to_instance=p.b_id,
        sig_suite="ed25519",
        event_type=FederationEventType.DM_MEDIA_BLOB,
        payload={"media_blob_id": "m1", "message_id": "m1"},
        raw_chunk=raw,
        space_id=None,
    )
    if meta_extra is not None or drop_frame_suite:
        # Re-seal the metadata with the knob applied, then re-sign.
        meta = nbjson.loads(
            enc_a.decrypt_payload(header["encrypted_payload"], p.session)
        )
        meta.update(meta_extra or {})
        if drop_frame_suite:
            meta.pop("media_frame_suite")
        header.pop("signatures")
        header["encrypted_payload"] = enc_a.encrypt_payload(
            nbjson.dumps(meta).decode(), p.session
        )
        header["signatures"] = enc_a.sign_envelope_all(
            nbjson.dumps(header), suite="ed25519"
        )
    return header, sealed


def _resign(p, header: dict) -> dict:
    header.pop("signatures", None)
    enc_a = FederationEncoder(p.a_kp.private_key)
    header["signatures"] = enc_a.sign_envelope_all(
        nbjson.dumps(header), suite="ed25519"
    )
    return header


@pytest.mark.asyncio
async def test_media_https_capability_is_the_current_version():
    assert (
        FederationCapability.MIN_FOR_MEDIA_HTTPS
        > FederationCapability.MIN_FOR_SPACE_MEDIA_REFS
    )
    assert OURS >= FederationCapability.MIN_FOR_MEDIA_HTTPS


@pytest.mark.asyncio
async def test_v_n_peer_without_a_media_channel_gets_a_binary_https_frame():
    p = _paired_https()
    raw = os.urandom(HTTPS_CHUNK_BYTES)
    result = await p.svc_a.send_media_chunk(
        to_instance_id=p.b_id,
        event_type=FederationEventType.DM_MEDIA_BLOB,
        payload={"media_blob_id": "m1", "message_id": "m1"},
        raw_chunk=raw,
    )
    assert result.ok
    assert p.cap.json_envelopes == []  # no base64 JSON envelope
    assert p.cap.media is None  # not the channel
    [(header, sealed)] = p.cap.https_media
    assert len(sealed) == 12 + len(raw) + 16  # raw AEAD, no base64
    body = _encode_media_body(header, sealed)
    # A full 512 KiB chunk fits the route's cap with room to spare.
    assert len(body) <= _mf.HTTPS_MEDIA_MAX_BODY_BYTES
    meta = nbjson.loads(
        p.svc_b._encoder.decrypt_payload(header["encrypted_payload"], p.session)
    )
    assert meta["media_frame_suite"] == _mf.MEDIA_FRAME_SUITE_V1
    assert "bytes_b64" not in meta


@pytest.mark.asyncio
async def test_an_older_peer_keeps_the_json_path():
    p = _paired_https(peer_proto_version=FederationCapability.MIN_FOR_MEDIA_HTTPS - 1)
    result = await p.svc_a.send_media_chunk(
        to_instance_id=p.b_id,
        event_type=FederationEventType.DM_MEDIA_BLOB,
        payload={"media_blob_id": "m1", "message_id": "m1"},
        raw_chunk=b"bytes",
    )
    assert result.ok
    assert p.cap.https_media == []
    assert len(p.cap.json_envelopes) == 1


@pytest.mark.asyncio
async def test_open_media_channel_still_wins_over_https():
    p = _paired_https()
    p.cap.media_ready = True
    await p.svc_a.send_media_chunk(
        to_instance_id=p.b_id,
        event_type=FederationEventType.DM_MEDIA_BLOB,
        payload={"media_blob_id": "m1", "message_id": "m1"},
        raw_chunk=b"bytes",
    )
    assert p.cap.media is not None
    assert p.cap.https_media == []


@pytest.mark.asyncio
async def test_failed_https_frame_falls_back_to_json():
    p = _paired_https()
    p.cap.https_result = MediaPostResult(ok=False, status_code=503)
    result = await p.svc_a.send_media_chunk(
        to_instance_id=p.b_id,
        event_type=FederationEventType.DM_MEDIA_BLOB,
        payload={"media_blob_id": "m1", "message_id": "m1"},
        raw_chunk=b"bytes",
    )
    assert result.ok
    assert len(p.cap.https_media) == 1
    assert len(p.cap.json_envelopes) == 1


@pytest.mark.asyncio
async def test_a_chunk_over_the_route_cap_goes_json():
    """Never POST a body the receiver's cap would refuse."""
    p = _paired_https()
    await p.svc_a.send_media_chunk(
        to_instance_id=p.b_id,
        event_type=FederationEventType.DM_MEDIA_BLOB,
        payload={"media_blob_id": "m1", "message_id": "m1"},
        raw_chunk=b"x" * _mf.HTTPS_MEDIA_MAX_BODY_BYTES,
    )
    assert p.cap.https_media == []
    assert len(p.cap.json_envelopes) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "change",
    [
        # A seat that somehow holds an address still gets no direct POST:
        # households met through a GFS never talk directly.
        {"source": InstanceSource.SPACE_SESSION},
        {"remote_inbox_url": ""},
        {"status": PairingStatus.PENDING_SENT},
    ],
    ids=["link-seated", "no-inbox-url", "not-confirmed"],
)
async def test_no_https_frame_without_a_direct_inbox(change):
    p = _paired_https()
    p.repo_a._instances[p.b_id] = dataclasses.replace(
        p.repo_a._instances[p.b_id], **change
    )
    await p.svc_a.send_media_chunk(
        to_instance_id=p.b_id,
        event_type=FederationEventType.SPACE_MEDIA_BLOB,
        payload={"filename": "f.webp", "transfer_id": "t1"},
        raw_chunk=b"x",
        mesh_fallback=True,
    )
    assert p.cap.https_media == []


@pytest.mark.asyncio
async def test_https_frame_round_trips_through_the_inbox_pipeline():
    p = _paired_https()
    raw = os.urandom(70_000)
    await p.svc_a.send_media_chunk(
        to_instance_id=p.b_id,
        event_type=FederationEventType.SPACE_MEDIA_BLOB,
        payload={"filename": "img.webp", "transfer_id": "t1"},
        raw_chunk=raw,
        space_id="sp1",
    )
    [(header, sealed)] = p.cap.https_media
    res = await p.svc_b.handle_inbound_media_https(
        p.inbox_id, _encode_media_body(header, sealed)
    )
    assert res["status"] == "ok"
    # I3: the answer proves the inbox holds the pair's key for this envelope.
    assert check_web_receipt(p.session, header["msg_id"], res["web_receipt"])
    [event] = p.received
    assert event.event_type is FederationEventType.SPACE_MEDIA_BLOB
    assert event.media_bytes == raw
    assert event.payload["filename"] == "img.webp"


@pytest.mark.asyncio
async def test_https_frame_with_a_tampered_body_is_refused():
    p = _paired_https()
    header, sealed = _frame_from(p, raw=b"good bytes")
    body = bytearray(_encode_media_body(header, sealed))
    body[-1] ^= 0x01  # GCM tag of the sealed chunk
    with pytest.raises(ValueError, match="decrypt media chunk"):
        await p.svc_b.handle_inbound_media_https(p.inbox_id, bytes(body))
    assert p.received == []


@pytest.mark.asyncio
async def test_https_frame_with_a_swapped_chunk_is_refused():
    """A validly sealed but different chunk fails the signed sha256."""
    p = _paired_https()
    header, _ = _frame_from(p, raw=b"committed")
    other = p.svc_b._encoder.encrypt_bytes(b"swapped", p.session)
    with pytest.raises(ValueError, match="sha256 mismatch"):
        await p.svc_b.handle_inbound_media_https(
            p.inbox_id, _encode_media_body(header, other)
        )
    assert p.received == []


@pytest.mark.asyncio
async def test_https_frame_with_a_tampered_header_is_refused():
    p = _paired_https()
    header, sealed = _frame_from(p)
    header["space_id"] = "another-space"  # a signed routing field
    with pytest.raises(ValueError, match="signature"):
        await p.svc_b.handle_inbound_media_https(
            p.inbox_id, _encode_media_body(header, sealed)
        )
    assert p.received == []


@pytest.mark.asyncio
async def test_https_frame_with_a_bad_signature_is_refused():
    p = _paired_https()
    header, sealed = _make_frame(p, corrupt_sig=True)
    with pytest.raises(ValueError, match="signature"):
        await p.svc_b.handle_inbound_media_https(
            p.inbox_id, _mf.encode_body(header, sealed)
        )
    assert p.received == []


@pytest.mark.asyncio
async def test_https_frame_replay_is_refused():
    p = _paired_https()
    header, sealed = _frame_from(p)
    body = _encode_media_body(header, sealed)
    await p.svc_b.handle_inbound_media_https(p.inbox_id, body)
    with pytest.raises(ValueError, match="Replay detected"):
        await p.svc_b.handle_inbound_media_https(p.inbox_id, body)
    assert len(p.received) == 1


@pytest.mark.asyncio
async def test_https_frame_replayed_from_the_channel_is_refused():
    """One replay cache across both binary transports."""
    p = _paired_https()
    header, sealed = _frame_from(p)
    await p.svc_b.handle_inbound_media_frame(p.a_id, nbjson.dumps(header), sealed)
    with pytest.raises(ValueError, match="Replay detected"):
        await p.svc_b.handle_inbound_media_https(
            p.inbox_id, _encode_media_body(header, sealed)
        )
    assert len(p.received) == 1


@pytest.mark.asyncio
async def test_https_frame_with_an_unknown_frame_suite_is_refused():
    p = _paired_https()
    header, sealed = _frame_from(p, meta_extra={"media_frame_suite": "fed-media-v9"})
    with pytest.raises(_mf.UnsupportedMediaFrameSuite):
        await p.svc_b.handle_inbound_media_https(
            p.inbox_id, _encode_media_body(header, sealed)
        )
    assert p.received == []


@pytest.mark.asyncio
async def test_https_frame_without_a_frame_suite_is_refused():
    """A new surface: no default-on-missing over HTTPS."""
    p = _paired_https()
    header, sealed = _frame_from(p, drop_frame_suite=True)
    with pytest.raises(_mf.UnsupportedMediaFrameSuite):
        await p.svc_b.handle_inbound_media_https(
            p.inbox_id, _encode_media_body(header, sealed)
        )
    assert p.received == []


@pytest.mark.asyncio
async def test_channel_frame_without_a_frame_suite_defaults_to_v1():
    """A v_14..v_80 sender never sent the field on the channel."""
    p = _paired_https()
    header, sealed = _frame_from(p, drop_frame_suite=True)
    await p.svc_b.handle_inbound_media_frame(p.a_id, nbjson.dumps(header), sealed)
    assert len(p.received) == 1


@pytest.mark.asyncio
async def test_channel_frame_with_an_unknown_frame_suite_is_refused():
    p = _paired_https()
    header, sealed = _frame_from(p, meta_extra={"media_frame_suite": "nope"})
    with pytest.raises(_mf.UnsupportedMediaFrameSuite):
        await p.svc_b.handle_inbound_media_frame(p.a_id, nbjson.dumps(header), sealed)
    assert p.received == []


@pytest.mark.asyncio
async def test_https_frame_with_an_unknown_aead_suite_is_refused():
    p = _paired_https()
    header, sealed = _frame_from(p, meta_extra={"media_aead_suite": "chacha-bogus"})
    with pytest.raises(UnsupportedMediaAeadSuite):
        await p.svc_b.handle_inbound_media_https(
            p.inbox_id, _encode_media_body(header, sealed)
        )
    assert p.received == []


@pytest.mark.asyncio
async def test_https_frame_for_an_unknown_inbox_is_refused():
    p = _paired_https()
    header, sealed = _frame_from(p)
    with pytest.raises(ValueError, match="No instance found"):
        await p.svc_b.handle_inbound_media_https(
            "no-such-inbox", _encode_media_body(header, sealed)
        )
    assert p.received == []


@pytest.mark.asyncio
async def test_https_frame_from_a_banned_household_is_dropped():
    p = _paired_https()
    p.repo_b.ban("sp1", p.a_id)
    header, sealed = _make_frame(
        p,
        event_type=FederationEventType.SPACE_MEDIA_BLOB,
        payload={"filename": "f.webp", "transfer_id": "t1"},
        space_id="sp1",
    )
    res = await p.svc_b.handle_inbound_media_https(
        p.inbox_id, _mf.encode_body(header, sealed)
    )
    # The uniform answer, no ban oracle: the same receipt every validated
    # body gets (I3).
    assert res["status"] == "ok" and set(res) == {"status", "web_receipt"}
    msg_id = nbjson.loads(header)["msg_id"]
    assert check_web_receipt(p.session, msg_id, res["web_receipt"])
    assert p.received == []


@pytest.mark.asyncio
async def test_https_frame_with_a_stale_timestamp_is_refused():
    p = _paired_https()
    header, sealed = _frame_from(p)
    header["timestamp"] = (datetime.now(UTC) - timedelta(seconds=600)).isoformat()
    _resign(p, header)
    with pytest.raises(ValueError, match="Timestamp skew"):
        await p.svc_b.handle_inbound_media_https(
            p.inbox_id, _encode_media_body(header, sealed)
        )
    assert p.received == []


@pytest.mark.asyncio
async def test_https_frame_must_carry_a_media_event():
    """The media route is for media chunks only — a signed DM_MESSAGE is
    refused before any crypto."""
    p = _paired_https()
    header, sealed = _make_frame(
        p, event_type=FederationEventType.DM_MESSAGE, payload={"x": 1}
    )
    with pytest.raises(ValueError, match="Event type not allowed"):
        await p.svc_b.handle_inbound_media_https(
            p.inbox_id, _mf.encode_body(header, sealed)
        )
    assert p.received == []


def _trailing(b: bytes) -> bytes:
    return b + b"x"


def _truncated(b: bytes) -> bytes:
    return b[:-1]


def _empty(b: bytes) -> bytes:
    return b""


def _unknown_type(b: bytes) -> bytes:
    at = len(_mf.MEDIA_BODY_MAGIC) + 1  # the frame_type byte
    return b[:at] + bytes([9]) + b[at + 1 :]


def _no_magic(b: bytes) -> bytes:
    return b[len(_mf.MEDIA_BODY_MAGIC) + 1 :]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "mangle", [_trailing, _truncated, _empty, _unknown_type, _no_magic]
)
async def test_malformed_https_bodies_are_refused(mangle):
    p = _paired_https()
    header, sealed = _frame_from(p)
    with pytest.raises(ValueError, match="Invalid media frame"):
        await p.svc_b.handle_inbound_media_https(
            p.inbox_id, mangle(_encode_media_body(header, sealed))
        )
    assert p.received == []


@pytest.mark.asyncio
async def test_https_body_with_an_unknown_suite_byte_is_refused():
    p = _paired_https()
    header, sealed = _frame_from(p)
    body = bytearray(_encode_media_body(header, sealed))
    body[len(_mf.MEDIA_BODY_MAGIC)] = 0x7F
    with pytest.raises(_mf.UnsupportedMediaFrameSuite):
        await p.svc_b.handle_inbound_media_https(p.inbox_id, bytes(body))
    assert p.received == []


@pytest.mark.asyncio
async def test_signed_frame_suite_must_match_the_suite_byte(monkeypatch):
    """The suite byte is not signed — the signed ``media_frame_suite``
    binds it. A body whose byte names another (supported) suite than the
    signed metadata is refused."""
    p = _paired_https()
    monkeypatch.setitem(_mf.MEDIA_FRAME_SUITE_IDS, 0x02, "fed-media-v2")
    monkeypatch.setattr(
        _mf,
        "SUPPORTED_MEDIA_FRAME_SUITES",
        frozenset({_mf.MEDIA_FRAME_SUITE_V1, "fed-media-v2"}),
    )
    monkeypatch.setattr(
        federation_service_mod,
        "SUPPORTED_MEDIA_FRAME_SUITES",
        _mf.SUPPORTED_MEDIA_FRAME_SUITES,
    )
    header, sealed = _frame_from(p)
    body = bytearray(_encode_media_body(header, sealed))
    body[len(_mf.MEDIA_BODY_MAGIC)] = 0x02
    with pytest.raises(_mf.UnsupportedMediaFrameSuite, match="does not match"):
        await p.svc_b.handle_inbound_media_https(p.inbox_id, bytes(body))
    assert p.received == []


@pytest.mark.asyncio
async def test_a_peer_known_to_be_away_skips_the_https_leg():
    """One timed-out POST per chunk, not two: a peer marked unreachable
    gets the JSON leg (relay / outbox) straight away."""
    p = _paired_https()
    p.repo_a._instances[p.b_id] = dataclasses.replace(
        p.repo_a._instances[p.b_id], unreachable_since="2026-11-07T00:00:00+00:00"
    )
    await p.svc_a.send_media_chunk(
        to_instance_id=p.b_id,
        event_type=FederationEventType.DM_MEDIA_BLOB,
        payload={"media_blob_id": "m1", "message_id": "m1"},
        raw_chunk=b"bytes",
    )
    assert p.cap.https_media == []
    assert len(p.cap.json_envelopes) == 1


@pytest.mark.asyncio
async def test_a_binary_chunk_to_a_returning_peer_fires_the_reachable_edge():
    """Like ``send_event``: the first thing that reaches a household that
    was away publishes ``ConnectionReachable`` (SPA dot, DM resync)."""
    p = _paired_https()
    p.cap.media_ready = True
    p.repo_a._instances[p.b_id] = dataclasses.replace(
        p.repo_a._instances[p.b_id], unreachable_since="2026-11-07T00:00:00+00:00"
    )
    seen: list = []

    async def _record(event):
        seen.append(event)

    p.svc_a._bus.subscribe(ConnectionReachable, _record)
    result = await p.svc_a.send_media_chunk(
        to_instance_id=p.b_id,
        event_type=FederationEventType.DM_MEDIA_BLOB,
        payload={"media_blob_id": "m1", "message_id": "m1"},
        raw_chunk=b"bytes",
    )
    assert result.ok
    assert [e.instance_id for e in seen] == [p.b_id]


@pytest.mark.asyncio
async def test_a_binary_chunk_to_a_reachable_peer_fires_no_edge():
    p = _paired_https()
    seen: list = []

    async def _record(event):
        seen.append(event)

    p.svc_a._bus.subscribe(ConnectionReachable, _record)
    await p.svc_a.send_media_chunk(
        to_instance_id=p.b_id,
        event_type=FederationEventType.DM_MEDIA_BLOB,
        payload={"media_blob_id": "m1", "message_id": "m1"},
        raw_chunk=b"bytes",
    )
    assert len(p.cap.https_media) == 1
    assert seen == []


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", ["é" * 43, "ü", 12345, None, ""])
async def test_a_malformed_chunk_sha256_is_a_clean_refusal_over_https(bad):
    """A non-ASCII (or non-string) ``chunk_sha256`` is refused like any
    mismatch — never a ``TypeError`` out of ``hmac.compare_digest`` (a 500)."""
    p = _paired_https()
    header, sealed = _frame_from(p, meta_extra={"chunk_sha256": bad})
    with pytest.raises(ValueError, match="sha256 mismatch"):
        await p.svc_b.handle_inbound_media_https(
            p.inbox_id, _encode_media_body(header, sealed)
        )
    assert p.received == []


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", ["é" * 43, 12345])
async def test_a_malformed_chunk_sha256_is_a_clean_refusal_on_the_channel(bad):
    p = _paired_https()
    header, sealed = _frame_from(p, meta_extra={"chunk_sha256": bad})
    with pytest.raises(ValueError, match="sha256 mismatch"):
        await p.svc_b.handle_inbound_media_frame(p.a_id, nbjson.dumps(header), sealed)
    assert p.received == []


@pytest.mark.asyncio
async def test_app_frame_with_a_non_ascii_payload_sha256_is_dropped_cleanly():
    """Same hardening as ``chunk_sha256``: a non-ASCII ``payload_sha256``
    is a mismatch (dropped), never a ``TypeError`` out of ``compare_digest``."""
    p = _paired_app()
    inbound_calls: list = []

    class _FakeAppFed:
        async def on_inbound_message(
            self, instance_id, app_id, session_id, payload, **routing
        ):
            inbound_calls.append(payload)

    p.svc_b.attach_apps(_FakeAppFed())
    await p.svc_a.send_app_message(
        to_instance_id=p.b_id, app_id="chess", session_id="s1", payload={"m": 1}
    )
    header, payload_bytes = p.cap.app
    enc_a = FederationEncoder(p.a_kp.private_key)
    meta = nbjson.loads(enc_a.decrypt_payload(header["encrypted_payload"], p.session))
    meta["payload_sha256"] = "é" * 43
    header.pop("signatures")
    header["encrypted_payload"] = enc_a.encrypt_payload(
        nbjson.dumps(meta).decode(), p.session
    )
    header["signatures"] = enc_a.sign_envelope_all(
        nbjson.dumps(header), suite=header["sig_suite"]
    )
    await p.svc_b._app_inbound_handler(p.a_id, nbjson.dumps(header), payload_bytes)
    assert inbound_calls == []


# ─── Per-peer memory of the binary HTTPS leg ──────────────────────────────


class _Clock:
    def __init__(self) -> None:
        self.now = 5000.0

    def __call__(self) -> float:
        return self.now


async def _send_dm_chunk(p) -> None:
    await p.svc_a.send_media_chunk(
        to_instance_id=p.b_id,
        event_type=FederationEventType.DM_MEDIA_BLOB,
        payload={"media_blob_id": "m1", "message_id": "m1"},
        raw_chunk=b"bytes",
    )


@pytest.mark.asyncio
async def test_a_peer_that_keeps_refusing_binary_bodies_gets_json_only():
    """A proxy that blocks binary bodies (or a bug) must not cost a wasted
    binary POST before every JSON chunk forever: after N strikes the leg
    is skipped, and probed again once the window has passed."""
    p = _paired_https()
    clock = _Clock()
    p.svc_a._media_https_backoff = MediaHttpsBackoff(clock=clock)
    p.cap.https_result = MediaPostResult(ok=False, status_code=502)
    for _ in range(MEDIA_HTTPS_STRIKES):
        await _send_dm_chunk(p)
    assert len(p.cap.https_media) == MEDIA_HTTPS_STRIKES
    await _send_dm_chunk(p)
    await _send_dm_chunk(p)
    assert len(p.cap.https_media) == MEDIA_HTTPS_STRIKES  # leg skipped
    assert len(p.cap.json_envelopes) == MEDIA_HTTPS_STRIKES + 2  # still delivered
    clock.now += MEDIA_HTTPS_DISABLE_S
    p.cap.https_result = MediaPostResult(ok=True, status_code=200)
    await _send_dm_chunk(p)
    assert len(p.cap.https_media) == MEDIA_HTTPS_STRIKES + 1  # probed again


@pytest.mark.asyncio
async def test_a_413_turns_the_binary_leg_off_at_once():
    p = _paired_https()
    p.svc_a._media_https_backoff = MediaHttpsBackoff(clock=_Clock())
    p.cap.https_result = MediaPostResult(ok=False, status_code=413)
    await _send_dm_chunk(p)
    await _send_dm_chunk(p)
    assert len(p.cap.https_media) == 1
    assert len(p.cap.json_envelopes) == 2


@pytest.mark.asyncio
async def test_a_429_backs_the_binary_leg_off_for_its_retry_after():
    p = _paired_https()
    clock = _Clock()
    p.svc_a._media_https_backoff = MediaHttpsBackoff(clock=clock)
    p.cap.https_result = MediaPostResult(ok=False, status_code=429, retry_after_s=20)
    await _send_dm_chunk(p)
    await _send_dm_chunk(p)
    assert len(p.cap.https_media) == 1  # backing off
    clock.now += 20
    p.cap.https_result = MediaPostResult(ok=True, status_code=200)
    await _send_dm_chunk(p)
    assert len(p.cap.https_media) == 2  # binary again after Retry-After


@pytest.mark.asyncio
async def test_the_files_hash_map_reaches_only_v85_households(monkeypatch):
    """v_85: ``files`` / ``files_suite`` ride a space item only to a
    household that reads them — an older one's fail-closed moderation
    release check would refuse the unknown keys."""
    km = _make_kek_manager()
    fed_repo = InMemoryFederationRepo()
    new, _ = _make_remote_instance(km)
    old, _ = _make_remote_instance(km)
    new = dataclasses.replace(new, proto_version=85)
    old = dataclasses.replace(old, proto_version=84)
    await fed_repo.save_instance(new)
    await fed_repo.save_instance(old)
    fed_repo.add_space_member("sp-h", new.id)
    fed_repo.add_space_member("sp-h", old.id)
    svc, _ = _make_service(federation_repo=fed_repo, key_manager=km)
    sent: dict[str, dict] = {}

    async def _send(_self, *, to_instance_id, event_type, payload, space_id=None):
        sent[to_instance_id] = payload
        return MagicMock(ok=True)

    monkeypatch.setattr(FederationService, "send_with_mesh_fallback", _send)
    files = {"a.webp": {"h": "a" * 64}}
    await svc.broadcast_to_space_members(
        "sp-h",
        FederationEventType.SPACE_POST_CREATED,
        {"id": "p", "files": files, "files_suite": "sha256"},
    )
    assert sent == {
        new.id: {"id": "p", "files": files, "files_suite": "sha256"},
        old.id: {"id": "p"},
    }


class _Seats:
    """The roster mirror as the fan-out sees it: who holds a writer seat."""

    def __init__(self, writers: set[str]) -> None:
        self.writers = writers

    async def list_instances_with_roles(self, space_id, roles):
        return sorted(self.writers)


class _ChannelSpaces:
    """The space repo as the fan-out sees it: a channel or not, and who
    hosts the space (``host``; ``None`` — hosted here)."""

    def __init__(self, channel: bool, host: str | None = None) -> None:
        self.channel = channel
        self.host = host

    async def get(self, space_id):
        return types.SimpleNamespace(id=space_id, owner_instance_id=self.host)

    async def get_invited_by(self, space_id):
        return None

    async def get_gfs_channel(self, space_id):
        return ("c" * 32, "pk") if self.channel else None


async def _fan_out(
    monkeypatch,
    *,
    channel: bool,
    event_type=FederationEventType.SPACE_POST_CREATED,
    host: str | None = None,
    rows: tuple[str, ...] = (),
    targets: tuple[str, ...] = ("gfs-follower", "gfs-member", "mesh-follower"),
    claims: dict[str, int] | None = None,
) -> tuple[list[str], BroadcastResult]:
    """Fan out over *targets* (none with a row of ours unless in *rows*;
    ``mesh-follower`` claimed a version over the mesh by default); returns
    the households tried, in order, and the broadcast result."""
    km = _make_kek_manager()
    fed_repo = InMemoryFederationRepo()
    fed_repo.mesh_claims = {"mesh-follower": 96} if claims is None else claims
    for iid in rows:
        row, _ = _make_remote_instance(km)
        await fed_repo.save_instance(dataclasses.replace(row, id=iid))
    for iid in targets:
        fed_repo.add_space_member("sp", iid)
    svc, _ = _make_service(federation_repo=fed_repo)
    svc.attach_space_write_gate(
        _ChannelSpaces(channel, host=host),
        _Seats({"gfs-member", "row-member"}),
    )
    tried: list[str] = []

    async def _send(self, *, to_instance_id, **_kw):
        tried.append(to_instance_id)
        return DeliveryResult(instance_id=to_instance_id, ok=True)

    monkeypatch.setattr(type(svc), "send_with_mesh_fallback", _send)
    result = await svc.broadcast_to_space_members("sp", event_type, {"space_id": "sp"})
    return tried, result


@pytest.mark.parametrize(
    "event_type",
    [
        FederationEventType.SPACE_POST_CREATED,
        FederationEventType.SPACE_CHAT_MESSAGE_CREATED,
        FederationEventType.SPACE_LOCATION_UPDATED,
        FederationEventType.SPACE_KEY_EXCHANGE_REKEY,
        FederationEventType.SPACE_MEMBER_JOINED,
    ],
)
@pytest.mark.parametrize("channel", [True, False])
async def test_a_household_with_no_path_is_left_to_the_host_member_or_follower(
    monkeypatch, event_type, channel
):
    """P10 H1 (role-neutral): in a space another household hosts, a
    household we hold no row for that never claimed a version over the mesh
    is not tried — no route discovery flood — the host holds its seat and
    serves its catch-up; a member there exactly like a follower. One that
    claimed over the mesh is tried. Not a loss: nothing terminal."""
    tried, result = await _fan_out(
        monkeypatch, channel=channel, host="host-x", event_type=event_type
    )
    assert tried == ["mesh-follower"]
    skipped = {r.instance_id: r.error for r in result.results if not r.ok}
    assert skipped == {
        "gfs-follower": DELIVERY_ERROR_HOST_HOP,
        "gfs-member": DELIVERY_ERROR_HOST_HOP,
    }
    assert result.terminal_failures == ()


@pytest.mark.parametrize("channel", [True, False])
async def test_the_host_tries_every_household(monkeypatch, channel):
    """Hosted here (a channel or not — the channel carries posts only):
    nobody else reaches them, so every household is tried, row or not."""
    tried, _ = await _fan_out(monkeypatch, channel=channel, host=None)
    assert sorted(tried) == ["gfs-follower", "gfs-member", "mesh-follower"]


async def test_the_host_itself_is_never_left_out(monkeypatch):
    """Fable round 2 (H-1): the host is the one everyone relies on — a
    member that has no row and no claim for it yet still sends to it."""
    tried, result = await _fan_out(
        monkeypatch,
        channel=False,
        host="host-x",
        targets=("host-x", "gfs-follower"),
        claims={},
    )
    assert tried == ["host-x"]
    assert {r.instance_id: r.error for r in result.results if not r.ok} == {
        "gfs-follower": DELIVERY_ERROR_HOST_HOP
    }


async def test_a_delegated_admin_serving_as_host_tries_everyone(monkeypatch):
    """Fable round 3 (L-B): a household serving as the space's host (a
    delegated admin holding the seed) leaves nobody to another host."""

    async def _serves(*_a, **_kw):
        return True

    monkeypatch.setattr(federation_service_mod, "serves_as_host", _serves)
    tried, _ = await _fan_out(monkeypatch, channel=False, host="host-x")
    assert sorted(tried) == ["gfs-follower", "gfs-member", "mesh-follower"]


class _HeldSpaces:
    """A space repo holding the rows in *held* (``raises`` — every lookup
    fails)."""

    def __init__(self, held: set[str], *, raises: bool = False) -> None:
        self.held = held
        self.raises = raises

    async def get(self, space_id):
        if self.raises:
            raise RuntimeError("db gone")
        if space_id not in self.held:
            return None
        return types.SimpleNamespace(id=space_id)


@pytest.mark.asyncio
async def test_holds_space_is_true_only_for_a_space_we_hold_and_fails_toward_true():
    """A route leg is pure transit (evicted first) only for a space we hold
    no row for; anything we cannot decide reads as held (ordinary row)."""
    km = _make_kek_manager()
    svc, _ = _make_service(federation_repo=InMemoryFederationRepo(), key_manager=km)
    assert await svc.holds_space("sp") is True  # no space store wired
    svc.attach_space_write_gate(_HeldSpaces({"sp"}), _Seats(set()))
    assert await svc.holds_space("sp") is True
    assert await svc.holds_space("other") is False
    svc.attach_space_write_gate(_HeldSpaces(set(), raises=True), _Seats(set()))
    assert await svc.holds_space("other") is True


@pytest.mark.parametrize(
    ("host", "row_source", "claim", "want"),
    [
        (None, None, None, True),  # we host it
        ("host-x", InstanceSource.MANUAL, None, True),  # paired with the host
        ("host-x", None, {"host-x": 96}, True),  # the host claimed over the mesh
        ("host-x", InstanceSource.SPACE_SESSION, None, False),  # only a GFS seat
        ("host-x", None, None, False),  # no path of our own at all
    ],
)
async def test_reaches_host_directly_is_decided_by_path(host, row_source, claim, want):
    """P10 (coordinator 2026-11-27): the media fetch path is decided by the
    path to the host — paired or mesh → ask the host; only a GFS seat →
    the GFS on-demand fetch — never by role."""
    km = _make_kek_manager()
    fed_repo = InMemoryFederationRepo()
    fed_repo.mesh_claims = claim or {}
    if row_source is not None:
        row, _ = _make_remote_instance(km)
        await fed_repo.save_instance(
            dataclasses.replace(row, id="host-x", source=row_source)
        )
    svc, _ = _make_service(federation_repo=fed_repo, key_manager=km)
    svc.attach_space_write_gate(_ChannelSpaces(True, host=host), _Seats(set()))
    assert await svc.reaches_host_directly("sp") is want


async def test_households_with_a_row_go_before_mesh_discoveries(monkeypatch):
    """P10 H1: the households we hold a row for are sent to first; the
    ones that need a mesh discovery come after, whatever their ids."""
    tried, _ = await _fan_out(
        monkeypatch,
        channel=False,
        targets=("a-mesh", "z-row"),
        rows=("z-row",),
        claims={"a-mesh": 96},
    )
    assert tried == ["z-row", "a-mesh"]


async def test_mesh_discoveries_per_broadcast_are_capped(monkeypatch):
    """P10 H1: at most MAX_MESH_DISCOVERIES_PER_BROADCAST row-less
    households are tried in one broadcast; the rest wait in their deferred
    queue (not a loss)."""
    monkeypatch.setattr(federation_service_mod, "MAX_MESH_DISCOVERIES_PER_BROADCAST", 1)
    tried, result = await _fan_out(
        monkeypatch,
        channel=False,
        targets=("m-1", "m-2"),
        claims={"m-1": 96, "m-2": 96},
    )
    assert len(tried) == 1
    other = ({"m-1", "m-2"} - set(tried)).pop()
    deferred = [r for r in result.results if r.instance_id == other]
    assert deferred and deferred[0].error == DELIVERY_ERROR_MESH_DEFERRED
    assert result.terminal_failures == ()


async def test_the_cap_window_moves_on_each_broadcast(monkeypatch):
    """Fable round 2 (M-2): the cap's window starts elsewhere on the next
    broadcast, so the same household is never always past it."""
    monkeypatch.setattr(federation_service_mod, "MAX_MESH_DISCOVERIES_PER_BROADCAST", 1)
    km = _make_kek_manager()
    fed_repo = InMemoryFederationRepo()
    fed_repo.mesh_claims = {"m-1": 96, "m-2": 96}
    for iid in ("m-1", "m-2"):
        fed_repo.add_space_member("sp", iid)
    svc, _ = _make_service(federation_repo=fed_repo, key_manager=km)
    svc.attach_space_write_gate(_ChannelSpaces(False), _Seats(set()))
    tried: list[str] = []

    async def _send(self, *, to_instance_id, **_kw):
        tried.append(to_instance_id)
        return DeliveryResult(instance_id=to_instance_id, ok=True)

    def _defer(self, result, **_kw):
        return result

    monkeypatch.setattr(type(svc), "send_with_mesh_fallback", _send)
    monkeypatch.setattr(type(svc), "_defer_mesh_send", _defer)
    for _ in range(2):
        await svc.broadcast_to_space_members(
            "sp", FederationEventType.SPACE_POST_CREATED, {"space_id": "sp"}
        )
    assert sorted(tried) == ["m-1", "m-2"]


async def test_gfs_reached_followers_names_follower_only_seat_households():
    """v_96 (P5) — the households only the owner reaches (it holds their
    space-session row): follower-only ones seated through a GFS. A paired
    follower, a seat household holding a writer seat, one we hold no row
    for, and ourselves are not in it."""
    km = _make_kek_manager()
    fed_repo = InMemoryFederationRepo()
    rows = {}
    for name in ("gfs-fan", "gfs-writer", "paired-fan"):
        row, _ = _make_remote_instance(km, session_key=b"\x01" * 32)
        if name != "paired-fan":
            row = dataclasses.replace(row, source=InstanceSource.SPACE_SESSION)
        await fed_repo.save_instance(row)
        rows[name] = row.id
    svc, _ = _make_service(federation_repo=fed_repo)
    svc.attach_space_write_gate(_ChannelSpaces(False), _Seats({rows["gfs-writer"]}))
    got = await svc.gfs_reached_followers(
        "sp", [*rows.values(), "unknown-house", svc.own_instance_id]
    )
    assert got == frozenset({rows["gfs-fan"]})


# ─── peer moment look (v_96 decision C, in memory) ────────────────────────


@pytest.mark.asyncio
async def test_peer_moment_look_is_kept_in_memory_and_forgotten_on_unpair():
    """How far a peer's people look for moments lives in memory only: not
    heard → ``None``; set → kept per peer; an unpair forgets it, so a
    re-paired household gets no hop-4–5 copy until it says again."""
    svc, _ = _make_service()
    assert svc.peer_moment_look_hops("peer-a") is None
    svc.set_peer_moment_look_hops("peer-a", 5)
    svc.set_peer_moment_look_hops("peer-b", 4)
    assert svc.peer_moment_look_hops("peer-a") == 5
    svc.note_unpaired("peer-a")
    assert svc.peer_moment_look_hops("peer-a") is None
    assert svc.peer_moment_look_hops("peer-b") == 4


@pytest.mark.asyncio
async def test_peer_moment_look_high_keeps_the_farthest_look_since_our_start():
    """A delete must reach a peer that may still hold the moment: one whose
    people looked further once since our start (adversarial review F1). The
    high-water mark only goes up, is per peer, and is forgotten with the
    look on unpair."""
    svc, _ = _make_service()
    assert svc.peer_moment_look_high("peer-a") is None
    svc.set_peer_moment_look_hops("peer-a", 5)
    svc.set_peer_moment_look_hops("peer-a", 3)
    svc.set_peer_moment_look_hops("peer-b", 4)
    assert svc.peer_moment_look_hops("peer-a") == 3
    assert svc.peer_moment_look_high("peer-a") == 5
    assert svc.peer_moment_look_high("peer-b") == 4
    svc.set_peer_moment_look_hops("peer-b", 5)
    assert svc.peer_moment_look_high("peer-b") == 5
    svc.note_unpaired("peer-a")
    assert svc.peer_moment_look_high("peer-a") is None
    assert svc.peer_moment_look_hops("peer-a") is None


# ── v_97: a mesh space's change as one space item ────────────────────────


def test_only_a_person_change_the_same_for_everyone_goes_as_an_item():
    E = FederationEventType
    assert sends_as_item(E.SPACE_TASK_CREATED)
    assert sends_as_item(E.SPACE_CHAT_MESSAGE_CREATED)
    # A per-peer payload stays the event.
    assert not sends_as_item(E.SPACE_TASK_CREATED, per_peer=lambda *a: None)
    # Control never does (owner 2026-11-27): host statements stay on the
    # per-household guaranteed path; neither do secrets or media.
    for control in (
        E.SPACE_MEMBER_BANNED,
        E.SPACE_MEMBER_ROLE_CHANGED,
        E.SPACE_DISSOLVED,
        E.SPACE_CONFIG_CHANGED,
        E.SPACE_MEMBER_JOINED,
    ):
        assert not sends_as_item(control)
    assert not sends_as_item(E.SPACE_KEY_EXCHANGE_REKEY)
    assert not sends_as_item(E.SPACE_MEDIA_BLOB)


class _ItemFed:
    """Just enough of FederationService for ``_broadcast_as_item``."""

    _broadcast_as_item = FederationService._broadcast_as_item

    def __init__(self, members, v97, sealed) -> None:
        self._own_instance_id = "me"
        self._members = members
        self._v97 = v97
        self.calls: list[tuple] = []

        self.whole: list[bool] = []

        async def seal(space_id, event_type, payload, *, whole_space):
            self.whole.append(whole_space)
            return sealed

        self._item_sealer = seal

        class _Repo:
            async def list_member_instance_ids(_self, space_id):
                return list(members)

        self._federation_repo = _Repo()

    async def space_member_supports(self, iid, *, min_version):
        assert min_version == 97
        return iid in self._v97

    async def broadcast_to_space_members(self, space_id, event_type, payload, **kw):
        self.calls.append((event_type, payload, kw))
        ok = [DeliveryResult(instance_id=i, ok=True) for i in kw["only_instances"]]
        return BroadcastResult(
            attempted=len(ok), succeeded=len(ok), failed=0, results=tuple(ok)
        )


async def test_v97_members_get_one_item_and_older_ones_the_event():
    sealed = SealedItem(space_id="sp", epoch=3, item="ct")
    fed = _ItemFed(["me", "a97", "b96", "c97"], {"a97", "c97"}, sealed)
    payload = {"space_id": "sp", "task_id": "t"}
    result = await fed._broadcast_as_item(
        "sp",
        FederationEventType.SPACE_TASK_CREATED,
        payload,
        min_proto_version=None,
        legacy_payload={"old": 1},
        legacy_below=50,
    )
    (item_call, legacy_call) = fed.calls
    assert item_call == (
        FederationEventType.SPACE_ITEM,
        sealed.wire(),
        {"only_instances": ["a97", "c97"], "as_item": False},
    )
    assert fed.whole == [True]
    assert legacy_call[0] is FederationEventType.SPACE_TASK_CREATED
    assert legacy_call[1] == payload
    assert legacy_call[2]["only_instances"] == ["b96"]
    assert legacy_call[2]["legacy_payload"] == {"old": 1}
    assert (result.attempted, result.succeeded) == (3, 3)


@pytest.mark.security
async def test_a_sealer_that_raises_never_falls_back_to_the_legacy_fan_out():
    """Owner 2026-11-27: no legacy fan-out for GFS-space content — the
    sealer handles its own failures (the author is told); a raise is a bug
    that surfaces, never a send of the event to every household."""
    fed = _ItemFed(["a97"], {"a97"}, None)

    async def boom(*a, **kw):
        raise ValueError("unserialisable payload")

    fed._item_sealer = boom
    with pytest.raises(ValueError):
        await fed._broadcast_as_item(
            "sp",
            FederationEventType.SPACE_TASK_CREATED,
            {},
            min_proto_version=None,
            legacy_payload=None,
            legacy_below=None,
        )
    assert fed.calls == []


@pytest.mark.security
async def test_a_gfs_space_item_that_failed_goes_to_no_v97_household():
    """The sealer could not seal or store it (its author was told): only the
    members below v_97 get the event, as always — no v_97 household does."""
    sealed = SealedItem(space_id="sp", epoch=0, item="", via_channel=True)
    fed = await _gfs_broadcast(sealed)
    ((event_type, _payload, kw),) = fed.calls
    assert event_type is FederationEventType.SPACE_TASK_CREATED
    assert kw["only_instances"] == ["b96"]


async def test_without_a_seal_the_caller_sends_the_event_to_everyone():
    fed = _ItemFed(["a97"], {"a97"}, None)
    assert (
        await fed._broadcast_as_item(
            "sp",
            FederationEventType.SPACE_TASK_CREATED,
            {},
            min_proto_version=None,
            legacy_payload=None,
            legacy_below=None,
        )
        is None
    )
    assert fed.calls == []


async def _gfs_broadcast(sealed, *, only=None):
    fed = _ItemFed(["me", "a97", "b96", "c97"], {"a97", "c97"}, sealed)
    await fed._broadcast_as_item(
        "sp",
        FederationEventType.SPACE_TASK_CREATED,
        {"space_id": "sp"},
        min_proto_version=None,
        legacy_payload=None,
        legacy_below=None,
        only_instances=only,
        whole_space=only is None,
    )
    return fed


async def test_a_gfs_space_item_rides_its_channel_and_only_old_members_get_the_event():
    sealed = SealedItem(space_id="sp", epoch=3, item="ct", via_channel=True)
    fed = await _gfs_broadcast(sealed)
    ((event_type, _payload, kw),) = fed.calls
    assert event_type is FederationEventType.SPACE_TASK_CREATED
    assert kw["only_instances"] == ["b96"]


async def test_in_the_legacy_window_every_member_also_gets_the_event():
    sealed = SealedItem(
        space_id="sp", epoch=3, item="ct", via_channel=True, legacy_window=True
    )
    fed = await _gfs_broadcast(sealed)
    ((_t, _p, kw),) = fed.calls
    assert kw["only_instances"] == ["a97", "b96", "c97"]


async def test_in_the_legacy_window_a_v97_member_gets_the_items_id_to_dedupe():
    """M10 — the event a v_97 member also gets in the window names the item
    (so the receiver applies one of the two); a v_96 member's event is as
    always, without the field."""
    sealed = SealedItem(
        space_id="sp",
        epoch=3,
        item="ct",
        via_channel=True,
        legacy_window=True,
        item_id="ab" * 16,
    )
    fed = await _gfs_broadcast(sealed)
    by_target = {tuple(kw["only_instances"]): payload for _t, payload, kw in fed.calls}
    assert by_target[("b96",)] == {"space_id": "sp"}
    assert by_target[("a97", "c97")] == {
        "space_id": "sp",
        LEGACY_TWIN_FIELD: "ab" * 16,
    }


async def test_mention_notes_go_to_v97_mentioned_households_only():
    note = {"space_id": "sp", "epoch": 3, "item": "ct"}
    sealed = SealedItem(
        space_id="sp",
        epoch=3,
        item="ct",
        via_channel=True,
        notes=(("a97", note), ("b96", note)),
    )
    fed = await _gfs_broadcast(sealed)
    notes = [c for c in fed.calls if c[0] is FederationEventType.SPACE_MENTION_NOTE]
    assert notes == [
        (
            FederationEventType.SPACE_MENTION_NOTE,
            note,
            {"only_instances": ["a97"], "as_item": False},
        )
    ]


async def test_a_narrowed_audience_is_never_the_whole_space():
    fed = await _gfs_broadcast(
        SealedItem(space_id="sp", epoch=3, item="ct"), only=["a97"]
    )
    assert fed.whole == [False]
    ((event_type, _p, kw),) = fed.calls
    assert event_type is FederationEventType.SPACE_ITEM
    assert kw["only_instances"] == ["a97"]


async def test_note_replay_id_takes_only_reserved_namespaces():
    """A key an envelope ``msg_id`` could also be is refused outright."""
    svc = object.__new__(FederationService)
    with pytest.raises(ValueError):
        await FederationService.note_replay_id(svc, "plain-uuid-like-id")


@pytest.mark.asyncio
async def test_n2_a_failed_ice_candidate_is_dropped_never_queued_or_held_against():
    """N2: a trickled ICE candidate that does not go through at once is
    dropped — no outbox row, and the paired household is NOT marked
    unreachable (its red dot stays off for a lost candidate)."""
    km = _make_kek_manager()
    fed_repo = InMemoryFederationRepo()
    outbox_repo = InMemoryOutboxRepo()
    inst, _session_key = _make_remote_instance(km, peer_kp=generate_identity_keypair())
    await fed_repo.save_instance(inst)
    mock_http = _MockHttp()
    mock_http.post = MagicMock(side_effect=Exception("connection refused"))
    svc, _ = _make_service(
        federation_repo=fed_repo,
        outbox_repo=outbox_repo,
        key_manager=km,
        http_client=mock_http,
    )
    result = await svc.send_event(
        to_instance_id=inst.id,
        event_type=FederationEventType.FEDERATION_RTC_ICE,
        payload={"candidate": "c", "sdp_mid": "0"},
    )
    assert result.ok is False and result.error == DELIVERY_ERROR_DROPPED
    assert inst.id not in fed_repo.unreachable_calls
    assert outbox_repo.enqueued == []
    # I7: nor an OFFER / ANSWER — the dialler aborts and dials again.
    for et in (
        FederationEventType.FEDERATION_RTC_OFFER,
        FederationEventType.FEDERATION_RTC_ANSWER,
    ):
        result = await svc.send_event(
            to_instance_id=inst.id,
            event_type=et,
            payload={"sdp": "v=0", "sdp_type": "offer"},
        )
        assert result.ok is False and result.error == DELIVERY_ERROR_DROPPED
    assert outbox_repo.enqueued == []


# ── v_98: a direct answer to a household we hold no row for (reply key) ──


def _rowless_media_pair():
    """Holder A and reader B, members that hold NO row for each other: B's
    request carried a reply key A noted. A's transport is a capture stub."""
    p = _paired()
    p.svc_a._federation_repo._instances.clear()
    p.svc_b._federation_repo._instances.clear()
    field = p.svc_b._reply_keys.mint(p.a_id)
    assert field is not None
    p.field = field
    return p


async def _noted(p) -> None:
    assert await p.svc_a.note_reply_key(p.b_id, p.field)


@pytest.mark.asyncio
async def test_a_rowless_reader_gets_its_file_over_the_link_under_its_reply_key():
    """One path, two key sources: the same binary frame on the same leg,
    sealed under the reader's per-request reply key; the reader's §24.11
    chain takes it through the transient row of its own request."""
    p = _rowless_media_pair()
    await _noted(p)
    raw = b"rowless-bytes" * 64
    leg = await p.svc_a.send_media_direct(
        to_instance_id=p.b_id,
        event_type=FederationEventType.SPACE_MEDIA_BLOB,
        payload={"space_id": "sp", "filename": "f.webp", "post_id": "p1"},
        raw_chunk=raw,
        timeout_s=0.0,
    )
    assert leg == "rtc"
    header, sealed = p.cap.media
    assert header["reply_to"] == p.field["inbox"]
    assert header["identity_pk"] == p.a_kp.public_key.hex()
    res = await p.svc_b.handle_inbound_media_frame(p.a_id, nbjson.dumps(header), sealed)
    assert res == {"status": "ok"}
    assert [e.media_bytes for e in p.received] == [raw]
    # The same frame again is a replay (the persisted msg_id cache).
    with pytest.raises(ValueError, match="Replay"):
        await p.svc_b.handle_inbound_media_frame(p.a_id, nbjson.dumps(header), sealed)
    assert len(p.received) == 1


@pytest.mark.asyncio
async def test_no_reply_key_means_no_direct_answer_to_a_rowless_reader():
    p = _rowless_media_pair()
    leg = await p.svc_a.send_media_direct(
        to_instance_id=p.b_id,
        event_type=FederationEventType.SPACE_MEDIA_BLOB,
        payload={"space_id": "sp"},
        raw_chunk=b"x",
        timeout_s=0.0,
    )
    assert leg is None and p.cap.media is None


@pytest.mark.parametrize(
    "forge",
    ["reply_to", "identity_pk", "other_holder", "event_type", "expired", "eph"],
)
@pytest.mark.asyncio
async def test_a_forged_reply_key_answer_opens_nothing(forge, monkeypatch):
    """Fable focus: a forged reply_to, an identity key that does not derive
    to the sender, a holder we did not ask, another event type, a request
    that lapsed, another ephemeral key — each is refused before dispatch."""
    p = _rowless_media_pair()
    await _noted(p)
    await p.svc_a.send_media_direct(
        to_instance_id=p.b_id,
        event_type=FederationEventType.SPACE_MEDIA_BLOB,
        payload={"space_id": "sp"},
        raw_chunk=b"x" * 32,
        timeout_s=0.0,
    )
    header, sealed = p.cap.media
    header = dict(header)
    link = p.a_id
    if forge == "reply_to":
        header["reply_to"] = "0" * 32
    elif forge == "identity_pk":
        header["identity_pk"] = generate_identity_keypair().public_key.hex()
    elif forge == "other_holder":
        link = "someone-else"
        header["from_instance"] = link
    elif forge == "event_type":
        header["event_type"] = FederationEventType.DM_MEDIA_BLOB.value
    elif forge == "expired":
        monkeypatch.setattr(
            reply_keys_mod.time,
            "monotonic",
            lambda: 10**9,
        )
    else:
        _priv, other = routed_crypto_mod.generate_ephemeral_keypair()
        header["reply_eph_pk"] = other
    with contextlib.suppress(Exception):
        await p.svc_b.handle_inbound_media_frame(link, nbjson.dumps(header), sealed)
    assert p.received == []


@pytest.mark.asyncio
async def test_a_reply_key_from_a_household_we_hold_a_row_for_is_ignored():
    """A paired or seated household answers under its pair key: a reply key
    from it is never kept (no second key source for it)."""
    p = _paired()
    field = {"suite": "x25519-hkdf-sha256-v1", "pk": "A" * 43, "inbox": "a" * 32}
    assert not await p.svc_a.note_reply_key(p.b_id, field)


@pytest.mark.asyncio
async def test_an_unknown_reply_key_suite_is_refused_never_defaulted():
    p = _rowless_media_pair()
    bad = {**p.field, "suite": "x25519-hkdf-sha512-v9"}
    assert not await p.svc_a.note_reply_key(p.b_id, bad)
    assert p.svc_a._reply_keys.answer_key(p.b_id) is None


@pytest.mark.asyncio
async def test_a_rowless_holder_at_v98_is_sent_a_reply_key_and_our_address(
    monkeypatch,
):
    p = _rowless_media_pair()

    async def supports(self, iid, *, min_version):
        return True

    monkeypatch.setattr(FederationService, "space_member_supports", supports)

    async def _base():
        return "https://home.example.org/federation/inbox"

    p.svc_b.attach_web_base(_base)
    fields = await p.svc_b.direct_request_fields(p.a_id)
    inbox = fields["reply_key"]["inbox"]
    assert fields["reply_key"]["suite"] == "x25519-hkdf-sha256-v1"
    assert fields["web_address"] == f"https://home.example.org/federation/inbox/{inbox}"


@pytest.mark.asyncio
async def test_an_older_rowless_holder_gets_no_reply_key(monkeypatch):
    p = _rowless_media_pair()

    async def supports(self, iid, *, min_version):
        return False

    monkeypatch.setattr(FederationService, "space_member_supports", supports)
    assert await p.svc_b.direct_request_fields(p.a_id) == {}


@pytest.mark.asyncio
@pytest.mark.security
async def test_a_rowless_readers_web_address_proves_itself_then_gets_the_file():
    """#1441 on the reply-key path: the holder sends one small probe to the
    address the reader announced for this request; the reader's inbox
    answers with a receipt under the reply key (only it can make one);
    only then does the media go there — and the reader takes it."""
    p = _direct_pair(channel=False)
    p.repo_a._instances.clear()
    p.repo_b._instances.clear()
    field = p.svc_b._reply_keys.mint(p.a_id)
    inbox = field["inbox"]
    address = f"https://b.example.org/federation/inbox/{inbox}"
    assert await p.svc_a.note_reply_key(p.b_id, field)
    assert await p.svc_a.note_web_address(p.b_id, address)

    async def probe(*, instance, envelope_dict, web_address):
        p.cap.probes.append(web_address)
        answer = await p.svc_b.handle_inbound_envelope(
            inbox, nbjson.dumps(envelope_dict)
        )
        return MediaPostResult(
            ok=True, status_code=200, receipt=answer.get(WEB_RECEIPT_FIELD)
        )

    async def media_post(*, instance, header_dict, payload_bytes, web_address=None):
        p.cap.https.append(("", web_address))
        answer = await p.svc_b.handle_inbound_media_https(
            inbox, _encode_media_body(header_dict, payload_bytes)
        )
        return MediaPostResult(
            ok=True, status_code=200, receipt=answer.get(WEB_RECEIPT_FIELD)
        )

    p.cap.send_web_probe = probe
    p.cap.send_media_https = media_post
    raw = b"over-https" * 40
    assert await _direct_send(p, raw=raw) == "https"
    assert p.cap.probes == [address]
    # The media body went to the proven address and the reader opened it
    # (its receipt, under the reply key, kept the address proven).
    assert p.cap.https == [("", address)]
    assert [e.media_bytes for e in p.received] == [raw]


@pytest.mark.asyncio
@pytest.mark.security
async def test_an_address_that_cannot_prove_the_reply_key_gets_no_media():
    """A web address that answers without a receipt under the reply key —
    any server, or the wrong household — is refused before any media."""
    p = _direct_pair(channel=False)
    p.repo_a._instances.clear()
    field = {**p.svc_b._reply_keys.mint(p.a_id)}
    assert await p.svc_a.note_reply_key(p.b_id, field)
    assert await p.svc_a.note_web_address(p.b_id, ANNOUNCED)
    p.cap.prove = p.session  # a receipt under some other key
    assert await _direct_send(p) is None
    assert p.cap.https == []


@pytest.mark.asyncio
async def test_a_whole_file_push_to_a_rowless_reader_takes_the_link_first():
    """The outbox push (``send_media_chunk(mesh_fallback=True)``) to a member
    we hold no row for that asked with a reply key: the link, not the
    JSON mesh chunk."""
    p = _rowless_media_pair()
    await _noted(p)
    result = await p.svc_a.send_media_chunk(
        to_instance_id=p.b_id,
        event_type=FederationEventType.SPACE_MEDIA_BLOB,
        payload={"space_id": "sp", "filename": "f.webp", "post_id": "p1"},
        raw_chunk=b"whole" * 50,
        mesh_fallback=True,
        space_id="sp",
    )
    assert result.ok and p.cap.media is not None
    assert p.cap.json_envelopes == []


@pytest.mark.asyncio
async def test_a_full_reply_key_table_sends_the_request_without_one(monkeypatch):
    p = _rowless_media_pair()

    async def supports(self, iid, *, min_version):
        return True

    monkeypatch.setattr(FederationService, "space_member_supports", supports)
    monkeypatch.setattr(reply_keys_mod, "MAX_PENDING", 1)
    assert await p.svc_b.direct_request_fields("another-holder") == {}


@pytest.mark.asyncio
async def test_a_lan_address_is_never_announced_with_a_reply_key(monkeypatch):
    p = _rowless_media_pair()

    async def supports(self, iid, *, min_version):
        return True

    monkeypatch.setattr(FederationService, "space_member_supports", supports)

    async def _lan():
        return "http://192.168.1.5:8099/federation/inbox"

    p.svc_b.attach_web_base(_lan)
    fields = await p.svc_b.direct_request_fields(p.a_id)
    assert "reply_key" in fields and "web_address" not in fields


@pytest.mark.asyncio
async def test_a_relayed_leg_is_queued_as_a_payload_ref_row():
    """F5 (Fable N1): a relay's leg handed to the outbox is a payload-ref row,
    sealed only when it goes — like a failed live send — so the outbox can
    send a large leg to a GFS-seated hop as a binary frame
    (``relay_outbox_frame`` needs ``payload_id``), and its routing
    ``space_id`` is kept with the payload."""
    km = _make_kek_manager()
    fed_repo = InMemoryFederationRepo()
    outbox_repo = InMemoryOutboxRepo()
    inst, _session_key = _make_remote_instance(km)
    await fed_repo.save_instance(inst)
    svc, _own_kp = _make_service(
        federation_repo=fed_repo, outbox_repo=outbox_repo, key_manager=km
    )
    woken: list[bool] = []
    svc._outbox_wake = lambda: woken.append(True)
    assert await svc.queue_relayed(
        inst.id,
        event_type=FederationEventType.SPACE_ROUTED,
        payload={"route_id": "r"},
        space_id="sp-1",
        row_key=relayed_route_key("leg-1"),
    )
    (row,) = outbox_repo.enqueued
    assert row["payload_json"] == "" and row["payload_id"] is not None
    # Evicted before our own rows at the per-peer cap (its own key: a
    # key is latest-only per peer, so no two legs share one).
    assert row["supersede_key"] == relayed_route_key("leg-1")
    assert outbox_repo.payloads[row["payload_id"]].space_id == "sp-1"
    assert woken == [True]


@pytest.mark.asyncio
async def test_a_relayed_leg_to_a_household_without_a_live_row_is_not_queued():
    km = _make_kek_manager()
    fed_repo = InMemoryFederationRepo()
    outbox_repo = InMemoryOutboxRepo()
    inst, _session_key = _make_remote_instance(km)
    await fed_repo.save_instance(
        dataclasses.replace(inst, status=PairingStatus.UNPAIRING)
    )
    svc, _own_kp = _make_service(
        federation_repo=fed_repo, outbox_repo=outbox_repo, key_manager=km
    )
    for target in (inst.id, "nobody"):
        assert not await svc.queue_relayed(
            target,
            event_type=FederationEventType.SPACE_ROUTED,
            payload={"route_id": "r"},
            space_id=None,
            row_key=relayed_route_key("leg"),
        )
    assert outbox_repo.enqueued == []


def test_the_slow_inbox_warning_survives_a_routed_payload_that_is_no_dict(
    monkeypatch, caplog
):
    """Fable m6: the WARNING runs in a ``finally`` — it must never raise."""
    monkeypatch.setattr(federation_service_mod, "INBOX_SLOW_WARN_S", 0.0)
    ctx = federation_service_mod.InboundContext()
    ctx.event = FederationEvent(
        msg_id="m",
        event_type=FederationEventType.SPACE_ROUTED,
        from_instance="peer",
        to_instance="me",
        timestamp="2026-05-22T00:00:00Z",
        payload=["not", "a", "dict"],  # type: ignore[arg-type]
    )
    with caplog.at_level(logging.WARNING):
        federation_service_mod._warn_if_slow_inbox(ctx, time.monotonic(), None)
    assert any("space_routed" in r.getMessage() for r in caplog.records)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "event_type",
    [FederationEventType.SPACE_ROUTED, FederationEventType.SPACE_ROUTE_STALE],
)
async def test_a_queued_routed_leg_never_goes_through_the_host_hop(event_type):
    """Fable round-3 M1: a relayed leg queued for a directory-seated member
    whose mailbox is out of reach was wrapped into a host hop, which the
    host refuses ("not seat vocabulary") — and the row counted as delivered.
    A leg is already a route: the host hop does not apply (``None``), so
    the caller keeps its own outcome and retries."""
    km = _make_kek_manager()
    fed_repo = InMemoryFederationRepo()
    outbox_repo = InMemoryOutboxRepo()
    inst, _session_key = _make_remote_instance(km)
    inst = dataclasses.replace(
        inst, source=InstanceSource.SPACE_SESSION, relay_via=None
    )
    await fed_repo.save_instance(inst)
    svc, _own_kp = _make_service(
        federation_repo=fed_repo, outbox_repo=outbox_repo, key_manager=km
    )
    hop = MagicMock()
    hop.send = AsyncMock(side_effect=AssertionError("no host hop for a leg"))
    svc._host_hop = hop
    assert await svc.queue_relayed(
        inst.id,
        event_type=event_type,
        payload={"route_id": "r"},
        space_id="sp-1",
        row_key=relayed_route_key("leg"),
    )
    (row,) = outbox_repo.enqueued
    entry = OutboxEntry(
        id=row["id"],
        instance_id=inst.id,
        event_type=event_type,
        payload_json="",
        status="pending",
        attempts=3,
        next_attempt_at="2026-01-01T00:00:00+00:00",
        created_at="2026-01-01T00:00:00+00:00",
        payload_id=row["payload_id"],
        space_id="sp-1",
    )
    assert await svc.host_hop_outbox_entry(entry, inst) is None
    hop.send.assert_not_called()


def _routed_leg(svc, inst, http=None, **kwargs):
    if http is not None:
        svc._http_client = http
    return svc.send_event(
        to_instance_id=inst.id,
        event_type=FederationEventType.SPACE_ROUTED,
        payload={"route_id": "r"},
        space_id="sp-1",
        row_key=relayed_route_key("leg-1"),
        **kwargs,
    )


@pytest.mark.asyncio
async def test_a_relay_legs_row_key_takes_no_part_in_latest_only_state():
    """A relay leg's ``row_key`` only labels the outbox row its failed
    live send leaves: a delivered leg claims no latest-only state (no
    ``drop_superseded`` read per relayed leg) and a send cut off after
    the claim (cancelled) leaves no ``_state_sends`` entry behind."""
    svc, outbox_repo, inst = await _offline_peer_service(_ok_http())
    outbox_repo.drop_superseded = AsyncMock(side_effect=AssertionError("no"))
    assert (await _routed_leg(svc, inst)).ok
    cancelled = _MockHttp()
    cancelled.post = MagicMock(side_effect=asyncio.CancelledError())
    with pytest.raises(asyncio.CancelledError):
        await _routed_leg(svc, inst, http=cancelled)
    assert svc._state_sends == {}
    assert outbox_repo.enqueued == []


@pytest.mark.asyncio
async def test_a_relay_legs_failed_live_send_queues_one_row_under_its_key():
    """The failed live send queues the leg under its routed-relay key
    (evicted before our own rows at the cap); the stop path queueing the
    same leg again replaces that row — one row, never two."""
    svc, outbox_repo, inst = await _offline_peer_service(_failing_http())
    result = await _routed_leg(svc, inst)
    assert result.error == DELIVERY_ERROR_QUEUED
    assert svc._state_sends == {}
    assert await svc.queue_relayed(
        inst.id,
        event_type=FederationEventType.SPACE_ROUTED,
        payload={"route_id": "r"},
        space_id="sp-1",
        row_key=relayed_route_key("leg-1"),
    )
    (row,) = outbox_repo.enqueued
    assert row["supersede_key"] == relayed_route_key("leg-1")
