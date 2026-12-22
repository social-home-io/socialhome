"""HTTP tests for /federation/inbox/{id} — verify the inbound pipeline runs."""

from __future__ import annotations

import json
import os
from datetime import UTC
from typing import Any

import pytest
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from socialhome.crypto import (
    b64url_encode,
    derive_instance_id,
    generate_identity_keypair,
    sign_ed25519,
)
from socialhome.domain.federation import (
    FederationEventType,
    InstanceSource,
    PairingStatus,
    RemoteInstance,
)
from socialhome.federation.inbox_reply import inbox_holds_envelope
from tests.http_fakes import FakeResponse


async def _buffered(resp: Any) -> FakeResponse:
    """The aiohttp test-client answer as the wirehawk-shaped response the
    production reader takes."""
    return FakeResponse(
        resp.status_code, content=resp.content, headers=dict(resp.headers)
    )


def _build_envelope(
    *,
    own_iid: str,
    peer_kp,
    session_key: bytes,
    payload: dict,
    msg_id: str = "msg-1",
    event_type: FederationEventType = FederationEventType.PRESENCE_UPDATED,
    timestamp: str | None = None,
) -> bytes:
    from datetime import datetime

    aead = AESGCM(session_key)
    nonce = os.urandom(12)
    pj = json.dumps(payload, separators=(",", ":"))
    ct = aead.encrypt(nonce, pj.encode("utf-8"), None)
    encrypted = b64url_encode(nonce) + ":" + b64url_encode(ct)

    envelope: dict = {
        "msg_id": msg_id,
        "event_type": event_type.value,
        "from_instance": derive_instance_id(peer_kp.public_key),
        "to_instance": own_iid,
        "timestamp": timestamp or datetime.now(UTC).isoformat(),
        "encrypted_payload": encrypted,
        "space_id": None,
        "proto_version": 1,
        "sig_suite": "ed25519",
    }
    sig = sign_ed25519(
        peer_kp.private_key,
        json.dumps(envelope, separators=(",", ":")).encode("utf-8"),
    )
    envelope["signatures"] = {"ed25519": b64url_encode(sig)}
    return json.dumps(envelope).encode("utf-8")


@pytest.fixture
async def env(client):
    """Add a paired peer to the route-conftest client + return the keys."""
    from socialhome.app_keys import (
        federation_repo_key,
        federation_service_key,
        key_manager_key,
    )

    db = client._db
    iid_row = await db.fetchone(
        "SELECT instance_id FROM instance_identity WHERE id='self'",
    )
    own_iid = iid_row["instance_id"]
    fed_repo = client.server.app[federation_repo_key]
    kek = client.server.app[key_manager_key]
    fed_svc = client.server.app[federation_service_key]

    peer_kp = generate_identity_keypair()
    session_key = b"\x07" * 32
    wrapped = kek.encrypt(session_key)
    peer = RemoteInstance(
        id=derive_instance_id(peer_kp.public_key),
        display_name="peer",
        remote_identity_pk=peer_kp.public_key.hex(),
        key_self_to_remote=wrapped,
        key_remote_to_self=wrapped,
        remote_inbox_url="https://x/wh",
        local_inbox_id="wh-test",
        status=PairingStatus.CONFIRMED,
        source=InstanceSource.MANUAL,
    )
    await fed_repo.save_instance(peer)
    return {
        "own_iid": own_iid,
        "peer_kp": peer_kp,
        "session_key": session_key,
        "peer": peer,
        "fed_svc": fed_svc,
    }


# ─── Happy path ──────────────────────────────────────────────────────────


async def test_inbound_valid_envelope_returns_ok(client, env):
    body = _build_envelope(
        own_iid=env["own_iid"],
        peer_kp=env["peer_kp"],
        session_key=env["session_key"],
        payload={"user_id": "alice", "state": "home"},
    )
    r = await client.post("/federation/inbox/wh-test", content=body)
    assert r.status_code == 200
    assert r.json()["status"] == "ok"


# ─── Validation rejections ──────────────────────────────────────────────


async def test_inbound_unknown_inbox_404(client, env):
    body = _build_envelope(
        own_iid=env["own_iid"],
        peer_kp=env["peer_kp"],
        session_key=env["session_key"],
        payload={},
    )
    r = await client.post("/federation/inbox/nonexistent", content=body)
    assert r.status_code == 404


async def test_inbound_invalid_json_400(client):
    r = await client.post("/federation/inbox/wh-test", content=b"not json")
    assert r.status_code == 400


async def test_inbound_missing_fields_400(client):
    r = await client.post("/federation/inbox/wh-test", content=b'{"msg_id":"x"}')
    assert r.status_code == 400


async def test_inbound_oversized_envelope_rejected(client):
    """aiohttp may return 400 (its own client-max-size guard) or 413
    (our route's explicit 1 MiB check) — both indicate proper rejection."""
    big = b"x" * (2 * 1024 * 1024)
    r = await client.post("/federation/inbox/wh-test", content=big)
    assert r.status_code in (400, 413)


async def test_inbound_unknown_event_type_400(client, env):
    body_dict = {
        "msg_id": "x",
        "event_type": "totally_made_up_event",
        "from_instance": "a",
        "to_instance": "b",
        "timestamp": "2026-01-01T00:00:00+00:00",
        "encrypted_payload": "x:y",
        "sig_suite": "ed25519",
        "signatures": {"ed25519": "z"},
    }
    r = await client.post(
        "/federation/inbox/wh-test",
        content=json.dumps(body_dict).encode(),
    )
    assert r.status_code == 400


async def test_inbound_old_timestamp_410(client, env):
    """Timestamp >5min skew → 410 (gone)."""
    body = _build_envelope(
        own_iid=env["own_iid"],
        peer_kp=env["peer_kp"],
        session_key=env["session_key"],
        payload={},
        timestamp="2020-01-01T00:00:00+00:00",
    )
    r = await client.post("/federation/inbox/wh-test", content=body)
    assert r.status_code == 410
    # Not a duplicate: nothing here tells a sender "you may stop".
    assert r.json() == {"error": "gone"}
    again = await client.post("/federation/inbox/wh-test", content=body)
    assert again.status_code == 410
    assert not await inbox_holds_envelope(await _buffered(again))


async def test_inbound_bad_signature_403(client, env):
    """Tampering the envelope → 403."""
    body = _build_envelope(
        own_iid=env["own_iid"],
        peer_kp=env["peer_kp"],
        session_key=env["session_key"],
        payload={},
    )
    # Mutate one byte of the encrypted_payload → signature mismatch.
    obj = json.loads(body)
    obj["encrypted_payload"] = "AA" + obj["encrypted_payload"][2:]
    r = await client.post(
        "/federation/inbox/wh-test",
        content=json.dumps(obj).encode(),
    )
    assert r.status_code == 403


async def test_inbound_replay_410(client, env):
    """Same msg_id twice → second returns 410 (gone)."""
    body = _build_envelope(
        own_iid=env["own_iid"],
        peer_kp=env["peer_kp"],
        session_key=env["session_key"],
        payload={"x": 1},
        msg_id="dup-msg-1",
    )
    r1 = await client.post("/federation/inbox/wh-test", content=body)
    assert r1.status_code == 200
    r2 = await client.post("/federation/inbox/wh-test", content=body)
    assert r2.status_code == 410
    # The sender reads the code: this household already holds the
    # envelope, so the sender's outbox counts it as delivered.
    assert r2.json() == {"error": "gone", "code": "REPLAY"}
    # Both ends of the wire shape: the sender's own reading of this answer
    # (a fresh response — it reads the body off the socket itself).
    r3 = await client.post("/federation/inbox/wh-test", content=body)
    assert await inbox_holds_envelope(await _buffered(r3))
    assert not await inbox_holds_envelope(await _buffered(r1))


async def test_a_seen_msg_id_without_a_valid_signature_gets_no_duplicate_code(
    client, env
):
    """No oracle: the code is only for an envelope the pinned key signed.
    A tampered copy of an id this household holds is refused at the
    signature step, like any other."""
    body = _build_envelope(
        own_iid=env["own_iid"],
        peer_kp=env["peer_kp"],
        session_key=env["session_key"],
        payload={"x": 1},
        msg_id="dup-forged-1",
    )
    r1 = await client.post("/federation/inbox/wh-test", content=body)
    assert r1.status_code == 200
    obj = json.loads(body)
    obj["encrypted_payload"] = "AA" + obj["encrypted_payload"][2:]
    r2 = await client.post(
        "/federation/inbox/wh-test", content=json.dumps(obj).encode()
    )
    assert r2.status_code == 403
    assert r2.json() == {"error": "forbidden"}


async def test_a_retry_after_an_internal_error_is_taken_not_called_a_duplicate(
    client, env, monkeypatch
):
    """The first attempt dies inside this household before its id is
    persisted (500 — the sender retries the same ``msg_id``). The retry is
    processed: answering it "already held" would have the sender count an
    envelope as delivered that was never applied."""
    repo = env["fed_svc"]._federation_repo
    real = repo.insert_replay_id
    calls = []

    async def _fails_once(msg_id):
        calls.append(msg_id)
        if len(calls) == 1:
            raise RuntimeError("database is locked")
        return await real(msg_id)

    monkeypatch.setattr(repo, "insert_replay_id", _fails_once)
    body = _build_envelope(
        own_iid=env["own_iid"],
        peer_kp=env["peer_kp"],
        session_key=env["session_key"],
        payload={"x": 1},
        msg_id="retry-after-500",
    )
    r1 = await client.post("/federation/inbox/wh-test", content=body)
    assert r1.status_code == 500
    r2 = await client.post("/federation/inbox/wh-test", content=body)
    assert r2.status_code == 200
    # …and from then on it is held.
    r3 = await client.post("/federation/inbox/wh-test", content=body)
    assert await inbox_holds_envelope(await _buffered(r3))


async def test_inbound_replay_logs_info_for_ephemeral_event(client, env, caplog):
    """A replayed ephemeral event (capabilities / presence / RTC
    signaling / …) is the DataChannel → HTTPS-inbox failover doing its
    job — log it at INFO so the noise doesn't crowd out real WARNING
    signals. Content events too; see the test below."""
    import logging as _logging

    body = _build_envelope(
        own_iid=env["own_iid"],
        peer_kp=env["peer_kp"],
        session_key=env["session_key"],
        payload={"x": 1},
        msg_id="dup-ephemeral-1",
        event_type=FederationEventType.PRESENCE_UPDATED,
    )
    r1 = await client.post("/federation/inbox/wh-test", content=body)
    assert r1.status_code == 200

    caplog.clear()
    with caplog.at_level(_logging.INFO, logger="socialhome.routes.federation"):
        r2 = await client.post("/federation/inbox/wh-test", content=body)
    assert r2.status_code == 410

    # No WARNING — the replay is expected noise on this event type.
    warnings = [
        rec
        for rec in caplog.records
        if rec.levelno == _logging.WARNING
        and rec.name == "socialhome.routes.federation"
    ]
    assert not warnings, [r.getMessage() for r in warnings]
    # One INFO line instead.
    infos = [
        rec
        for rec in caplog.records
        if rec.levelno == _logging.INFO
        and rec.name == "socialhome.routes.federation"
        and "duplicate" in rec.getMessage()
    ]
    assert len(infos) == 1, [r.getMessage() for r in caplog.records]


async def test_inbound_unpair_tombstone_404_logs_no_warning(client, env, caplog):
    """A household we unpaired while it was offline keeps sending as if
    paired. Each envelope is refused 404 ``unknown_inbox`` — on the wire
    exactly what a stranger gets — but the pipeline step already logged the
    refusal, so the route must not log every one again at WARNING (the
    federation demo's ``unpair-offline`` step tripped verify's log audit on
    exactly these)."""
    import dataclasses
    import logging as _logging

    from socialhome.app_keys import federation_repo_key

    fed_repo = client.server.app[federation_repo_key]
    await fed_repo.save_instance(
        dataclasses.replace(env["peer"], status=PairingStatus.UNPAIRING),
    )
    body = _build_envelope(
        own_iid=env["own_iid"],
        peer_kp=env["peer_kp"],
        session_key=env["session_key"],
        payload={"user_id": "alice", "state": "home"},
        msg_id="tombstone-1",
    )
    caplog.clear()
    with caplog.at_level(_logging.DEBUG, logger="socialhome.routes.federation"):
        r = await client.post("/federation/inbox/wh-test", content=body)
    assert r.status_code == 404
    assert r.json() == {"error": "unknown_inbox"}
    route = [
        rec for rec in caplog.records if rec.name == "socialhome.routes.federation"
    ]
    assert not [rec for rec in route if rec.levelno >= _logging.WARNING], [
        rec.getMessage() for rec in route
    ]
    assert any("refused unpaired peer" in rec.getMessage() for rec in route)


async def test_inbound_unknown_inbox_still_logs_warning(client, env, caplog):
    """A genuinely unknown inbox id (no tombstone) keeps its WARNING."""
    import logging as _logging

    body = _build_envelope(
        own_iid=env["own_iid"],
        peer_kp=env["peer_kp"],
        session_key=env["session_key"],
        payload={},
        msg_id="stranger-1",
    )
    caplog.clear()
    with caplog.at_level(_logging.INFO, logger="socialhome.routes.federation"):
        r = await client.post("/federation/inbox/nonexistent", content=body)
    assert r.status_code == 404
    assert any(
        rec.levelno == _logging.WARNING and "rejected" in rec.getMessage()
        for rec in caplog.records
        if rec.name == "socialhome.routes.federation"
    )


async def test_inbound_replay_of_a_content_event_is_not_a_warning(client, env, caplog):
    """A duplicate of a content event (DM / post / moment / …) is refused
    and logged at INFO, like any other. It is what a sender's retry looks
    like after its POST timed out while this household was still working
    on the envelope: nothing is wrong, and nothing is applied twice. (It
    used to be a WARNING per retry.)"""
    import logging as _logging

    body = _build_envelope(
        own_iid=env["own_iid"],
        peer_kp=env["peer_kp"],
        session_key=env["session_key"],
        payload={"content": "hi"},
        msg_id="dup-content-1",
        event_type=FederationEventType.DM_MESSAGE,
    )
    r1 = await client.post("/federation/inbox/wh-test", content=body)
    assert r1.status_code == 200

    caplog.clear()
    with caplog.at_level(_logging.INFO, logger="socialhome.routes.federation"):
        r2 = await client.post("/federation/inbox/wh-test", content=body)
    assert r2.status_code == 410
    assert r2.json() == {"error": "gone", "code": "REPLAY"}

    records = [r for r in caplog.records if r.name == "socialhome.routes.federation"]
    assert not [r for r in records if r.levelno >= _logging.WARNING], [
        r.getMessage() for r in records
    ]
    assert [r for r in records if "duplicate" in r.getMessage()]


# ─── Public path / no auth required ─────────────────────────────────────


async def test_inbound_does_not_require_bearer_token(client, env):
    """The inbox is in _DEFAULT_PUBLIC_PATHS — no Authorization needed."""
    body = _build_envelope(
        own_iid=env["own_iid"],
        peer_kp=env["peer_kp"],
        session_key=env["session_key"],
        payload={"user_id": "alice"},
        msg_id="no-auth-msg",
    )
    # No headers — auth middleware must let this through.
    r = await client.post("/federation/inbox/wh-test", content=body)
    assert r.status_code == 200


async def test_inbound_rate_limit_per_ip(client, env):
    """§Audit #4: a flood from one remote IP gets 429'd. We exercise the
    limiter directly rather than firing 1000 real HTTP requests so the
    test stays fast and deterministic. The route consults
    ``rate_limiter_key`` with ``federation-inbox:{client_ip}`` —
    pre-saturating that bucket forces the *next* POST to 429."""
    from socialhome.app_keys import rate_limiter_key
    from socialhome.routes.federation import (
        INBOX_RATE_LIMIT,
        INBOX_RATE_WINDOW_S,
    )

    limiter = client.server.app[rate_limiter_key]
    # The TestClient uses 127.0.0.1 — match what the route sees so the
    # bucket key collides.
    bucket = "federation-inbox:127.0.0.1"
    for _ in range(INBOX_RATE_LIMIT):
        assert limiter.is_allowed(
            bucket,
            limit=INBOX_RATE_LIMIT,
            window_s=INBOX_RATE_WINDOW_S,
        )

    body = _build_envelope(
        own_iid=env["own_iid"],
        peer_kp=env["peer_kp"],
        session_key=env["session_key"],
        payload={"user_id": "alice"},
        msg_id="rate-msg",
    )
    r = await client.post("/federation/inbox/wh-test", content=body)
    assert r.status_code == 429
    body_json = r.json()
    assert body_json["error"] == "rate_limited"
    # The sender's outbox reads this to wait the window out instead of
    # dropping the envelope (a 429 is back-pressure, not a refusal).
    retry_after = int(r.headers["Retry-After"])
    assert 1 <= retry_after <= INBOX_RATE_WINDOW_S


async def test_the_inbox_backstop_is_sized_for_many_households_on_one_address():
    """Behind Home Assistant's inbox relay (and any reverse proxy) every
    peer household arrives from ONE address, so the per-address bucket is a
    backstop for ten households at their full per-household budget, not a
    per-peer limit."""
    from socialhome.federation.inbound_validator import (
        INSTANCE_INBOUND_LIMIT,
        INSTANCE_MEDIA_INBOUND_LIMIT,
    )
    from socialhome.routes.federation import (
        INBOX_RATE_LIMIT,
        MEDIA_INBOX_RATE_LIMIT,
    )

    assert INBOX_RATE_LIMIT == 6000
    assert INBOX_RATE_LIMIT == 10 * INSTANCE_INBOUND_LIMIT
    assert MEDIA_INBOX_RATE_LIMIT == 6 * INSTANCE_MEDIA_INBOUND_LIMIT


def _saturate_household(env) -> str:
    from socialhome.federation.inbound_validator import (
        INSTANCE_INBOUND_LIMIT,
        INSTANCE_INBOUND_WINDOW_S,
        instance_bucket,
    )

    limiter = env["fed_svc"].inbound_limiter
    bucket = instance_bucket(env["peer"].id, media=False)
    for _ in range(INSTANCE_INBOUND_LIMIT):
        assert limiter.is_allowed(
            bucket, limit=INSTANCE_INBOUND_LIMIT, window_s=INSTANCE_INBOUND_WINDOW_S
        )
    return bucket


async def test_a_household_over_its_budget_gets_429_with_retry_after(client, env):
    from socialhome.federation.inbound_validator import INSTANCE_INBOUND_WINDOW_S

    bucket = _saturate_household(env)
    body = _build_envelope(
        own_iid=env["own_iid"],
        peer_kp=env["peer_kp"],
        session_key=env["session_key"],
        payload={"user_id": "alice", "state": "home"},
        msg_id="over-budget",
    )
    r = await client.post("/federation/inbox/wh-test", content=body)
    assert r.status_code == 429
    assert r.json()["error"] == "rate_limited"
    assert 1 <= int(r.headers["Retry-After"]) <= INSTANCE_INBOUND_WINDOW_S

    # Nothing about the refused envelope was kept: once the window frees,
    # the sender's outbox redelivers the SAME msg_id and it is taken — not
    # answered as a replay of an envelope that was never applied.
    env["fed_svc"].inbound_limiter.reset(bucket)
    r = await client.post("/federation/inbox/wh-test", content=body)
    assert r.status_code == 200
    assert r.json()["status"] == "ok"


async def test_a_replayed_envelope_never_spends_a_households_budget(client, env):
    """A captured genuine envelope pushed again verifies — but the replay
    step refuses it before the budget is charged."""
    from socialhome.federation.inbound_validator import (
        INSTANCE_INBOUND_WINDOW_S,
        instance_bucket,
    )

    body = _build_envelope(
        own_iid=env["own_iid"],
        peer_kp=env["peer_kp"],
        session_key=env["session_key"],
        payload={"user_id": "alice", "state": "home"},
        msg_id="captured",
    )
    assert (
        await client.post("/federation/inbox/wh-test", content=body)
    ).status_code == 200
    for _ in range(5):
        r = await client.post("/federation/inbox/wh-test", content=body)
        assert r.status_code == 410
    limiter = env["fed_svc"].inbound_limiter
    bucket = instance_bucket(env["peer"].id, media=False)
    assert len(limiter._windows[bucket]) == 1
    assert limiter.retry_after_s(bucket, window_s=INSTANCE_INBOUND_WINDOW_S) > 0


async def test_a_forged_envelope_never_spends_a_households_budget(client, env):
    """The budget is counted after the signature step: an envelope naming a
    real household but signed by someone else is refused (403) and leaves
    that household's budget untouched."""
    from socialhome.federation.inbound_validator import instance_bucket

    forger = generate_identity_keypair()
    for i in range(5):
        body = json.loads(
            _build_envelope(
                own_iid=env["own_iid"],
                peer_kp=forger,
                session_key=env["session_key"],
                payload={"user_id": "mallory"},
                msg_id=f"forged-{i}",
            )
        )
        body["from_instance"] = env["peer"].id
        r = await client.post(
            "/federation/inbox/wh-test", content=json.dumps(body).encode()
        )
        assert r.status_code == 403
    limiter = env["fed_svc"].inbound_limiter
    assert (
        limiter.retry_after_s(instance_bucket(env["peer"].id, media=False), window_s=60)
        == 0
    )


async def test_inbound_error_does_not_leak_exception_text(client, env):
    """§Audit #7: validation rejections must NOT echo the underlying
    ``ValueError`` text to the wire — that exposes ban-list / replay
    cache state to an attacker probing inbox IDs."""
    # Replay the same msg_id twice — the second response should be 410
    # but with a generic body (no "Replay detected: msg_id=…").
    body = _build_envelope(
        own_iid=env["own_iid"],
        peer_kp=env["peer_kp"],
        session_key=env["session_key"],
        payload={"x": 1},
        msg_id="leak-test-1",
    )
    r1 = await client.post("/federation/inbox/wh-test", content=body)
    assert r1.status_code == 200
    r2 = await client.post("/federation/inbox/wh-test", content=body)
    assert r2.status_code == 410
    body_json = r2.json()
    # The fixed code only — and only to a sender whose signature verified
    # (the replay step runs after it), never to somebody probing inbox ids.
    assert body_json == {"error": "gone", "code": "REPLAY"}
    assert "msg_id" not in str(body_json)
    assert "Replay" not in str(body_json)


# ─── Early drops answer like an accepted envelope (no oracle) ───────────


async def _save_space(client, sid: str, *, owner: str, archived: bool) -> None:
    from socialhome.app_keys import space_repo_key
    from socialhome.domain.space import JoinMode, Space, SpaceFeatures, SpaceType

    await client.server.app[space_repo_key].save(
        Space(
            id=sid,
            name=sid,
            owner_instance_id=owner,
            owner_username="admin",
            identity_public_key="aabb" * 16,
            config_sequence=0,
            features=SpaceFeatures(),
            space_type=SpaceType.PRIVATE,
            join_mode=JoinMode.INVITE_ONLY,
            archived=archived,
        )
    )


async def _post_write(client, env, space_id: str, msg_id: str) -> tuple[int, bytes]:
    """A signed, well-formed SPACE_POST_CREATED from a paired NON-member."""
    raw = json.loads(
        _build_envelope(
            own_iid=env["own_iid"],
            peer_kp=env["peer_kp"],
            session_key=env["session_key"],
            payload={
                "space_id": space_id,
                "id": f"post-{msg_id}",
                "author": "mallory",
                "type": "text",
                "content": "probe",
            },
            msg_id=msg_id,
            event_type=FederationEventType.SPACE_POST_CREATED,
        )
    )
    # Re-sign with the routing space_id set, as every real writer does.
    raw.pop("signatures")
    raw["space_id"] = space_id
    sig = sign_ed25519(
        env["peer_kp"].private_key,
        json.dumps(raw, separators=(",", ":")).encode("utf-8"),
    )
    raw["signatures"] = {"ed25519": b64url_encode(sig)}
    r = await client.post("/federation/inbox/wh-test", content=json.dumps(raw))
    return r.status_code, r.content


@pytest.mark.security
async def test_a_dropped_write_is_indistinguishable_across_space_states(client, env):
    """A signed sender that is NOT a member must not learn from the inbox
    answer whether a space exists, is hosted here, is archived, or has
    banned it. Archived / unknown / live-not-a-member / banned all answer
    byte-for-byte what an accepted envelope gets — the reason stays in the
    server log only."""
    from socialhome.app_keys import space_repo_key

    await _save_space(client, "sp-archived", owner=env["own_iid"], archived=True)
    await _save_space(client, "sp-live", owner=env["own_iid"], archived=False)
    await _save_space(client, "sp-banned", owner=env["own_iid"], archived=False)
    await client.server.app[space_repo_key].ban_household(
        "sp-banned", env["peer"].id, reason="test"
    )

    accepted = await client.post(
        "/federation/inbox/wh-test",
        content=_build_envelope(
            own_iid=env["own_iid"],
            peer_kp=env["peer_kp"],
            session_key=env["session_key"],
            payload={"user_id": "alice", "state": "home"},
            msg_id="baseline",
        ),
    )
    baseline = (accepted.status_code, accepted.content)

    answers = {
        label: await _post_write(client, env, sid, msg_id=label)
        for label, sid in (
            ("archived", "sp-archived"),
            ("unknown", "sp-does-not-exist"),
            ("live-not-member", "sp-live"),
            ("banned", "sp-banned"),
        )
    }

    assert baseline[0] == 200
    assert json.loads(baseline[1]) == {"status": "ok"}
    for label, answer in answers.items():
        assert answer == baseline, label


async def test_refusals_before_the_signature_spend_a_tight_per_address_budget(
    client, env
):
    """The 6000 / min backstop is for many genuine households behind one
    address. What never proved a household — malformed JSON, an unknown
    inbox, a bad signature — spends a far smaller per-address budget, so a
    stranger on a directly reachable household gets 429'd long before
    6000 bodies of unauthenticated parsing a minute."""
    from socialhome.app_keys import rate_limiter_key
    from socialhome.routes.federation import (
        INBOX_JUNK_RATE_LIMIT,
        INBOX_RATE_WINDOW_S,
    )

    assert INBOX_JUNK_RATE_LIMIT == 600
    limiter = client.server.app[rate_limiter_key]
    bucket = "federation-inbox-junk:127.0.0.1"
    good = _build_envelope(
        own_iid=env["own_iid"],
        peer_kp=env["peer_kp"],
        session_key=env["session_key"],
        payload={"user_id": "alice"},
        msg_id="good-1",
    )
    assert (
        await client.post("/federation/inbox/wh-test", content=good)
    ).status_code == 200
    assert (
        await client.post("/federation/inbox/nope", content=good)
    ).status_code == 404
    assert (
        await client.post("/federation/inbox/wh-test", content=b"junk")
    ).status_code == 400
    # Only the two refusals were charged; the accepted envelope and its
    # replay (a genuine household's retry) were not.
    assert (
        await client.post("/federation/inbox/wh-test", content=good)
    ).status_code == 410
    assert len(limiter._windows[bucket]) == 2

    for _ in range(INBOX_JUNK_RATE_LIMIT - 2):
        limiter.is_allowed(bucket, limit=INBOX_JUNK_RATE_LIMIT, window_s=60)
    r = await client.post("/federation/inbox/wh-test", content=good)
    assert r.status_code == 429
    assert 1 <= int(r.headers["Retry-After"]) <= INBOX_RATE_WINDOW_S
