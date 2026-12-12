"""Tests for the §24.11 inbound validation middleware chain.

Each step is tested in isolation so a failure pinpoints the exact
validation phase.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import nbjson
import pytest

from socialhome.crypto import REPLAY_CACHE_WINDOW, ReplayCache
from socialhome.domain.federation import (
    SPACE_SESSION_ALLOWED_EVENT_TYPES,
    FederationEvent,
    FederationEventType,
    InstanceSource,
    PairingStatus,
)
from socialhome.domain.space import JoinMode, Space, SpaceFeatures, SpaceType
from socialhome.domain.space_item import LEGACY_TWIN_FIELD, item_replay_key
from socialhome.federation.encoder import FederationEncoder
from socialhome.federation.federation_service import FederationService
from socialhome.federation.inbound_validator import (
    DROP_DEDUPED,
    INSTANCE_INBOUND_LIMIT,
    INSTANCE_INBOUND_WINDOW_S,
    INSTANCE_MEDIA_INBOUND_LIMIT,
    RELAY_QUEUE_TTL_SECONDS,
    RELAY_TIMESTAMP_SKEW_SECONDS,
    RELAY_TRANSPORTS,
    TRANSPORT_GFS_MAILBOX,
    TRANSPORT_GFS_RELAY,
    InboundContext,
    InboundPipeline,
    InboundRateLimitedError,
    ReplayDetectedError,
    UnpairedPeerRefusedError,
    make_ban_check,
    make_check_deprovisioned_author,
    make_check_event_types,
    make_check_instance_rate,
    make_check_mailbox_sender,
    make_check_multi_recipient,
    make_check_peer_class,
    make_check_relay_opt_in,
    make_check_replay,
    make_check_space_archived,
    make_check_space_writer,
    make_check_staged_half,
    make_check_timestamp,
    make_check_unpairing,
    make_claim_item_twin,
    make_confirm_relay_approval,
    make_decrypt_and_parse,
    make_idempotency_check,
    make_lookup_instance,
    make_lookup_instance_by_id,
    make_parse_json,
    make_persist_replay,
    make_verify_signature,
    run_post_decrypt_gates,
)
from socialhome.federation.multi_recipient import (
    MULTI_TO_INSTANCE,
    multi_to_instance,
)
from socialhome.rate_limiter import RateLimiter

# ─── Helpers ─────────────────────────────────────────────────────────────


def _loads(raw):
    return nbjson.loads(raw)


def _minimal_envelope(**overrides) -> dict:
    base = {
        "msg_id": "m1",
        "event_type": "space_post_created",
        "from_instance": "remote-iid",
        "to_instance": "self-iid",
        "timestamp": datetime.now(UTC).isoformat(),
        "encrypted_payload": "nonce:ciphertext",
        "sig_suite": "ed25519",
        "signatures": {"ed25519": "sig"},
    }
    base.update(overrides)
    return base


# ─── Step 1: parse_json ──────────────────────────────────────────────────


async def test_parse_json_success():
    step = make_parse_json(loads=_loads)
    ctx = InboundContext(
        raw_body=nbjson.dumps(_minimal_envelope()),
    )
    await step(ctx)
    assert ctx.envelope["msg_id"] == "m1"


async def test_parse_json_rejects_garbage():
    step = make_parse_json(loads=_loads)
    ctx = InboundContext(raw_body=b"not json")
    with pytest.raises(ValueError, match="Invalid JSON"):
        await step(ctx)


async def test_parse_json_rejects_missing_fields():
    step = make_parse_json(loads=_loads)
    ctx = InboundContext(raw_body=nbjson.dumps({"msg_id": "m1"}))
    with pytest.raises(ValueError, match="Missing required fields"):
        await step(ctx)


async def test_parse_json_rejects_unknown_event_type():
    step = make_parse_json(loads=_loads)
    ctx = InboundContext(
        raw_body=nbjson.dumps(_minimal_envelope(event_type="not_a_real_event")),
    )
    with pytest.raises(ValueError, match="Unknown event_type"):
        await step(ctx)


async def test_parse_json_rejects_the_retired_subscriber_key_handoff():
    """v_96 retired ``space_subscriber_key_handoff`` (a follower is a member
    and gets the key by federation). An envelope still naming it — an old
    queued row, a hostile peer — is refused at the parse step like any
    unknown type: a clean ``ValueError``, never a crash further in."""
    step = make_parse_json(loads=_loads)
    ctx = InboundContext(
        raw_body=nbjson.dumps(
            _minimal_envelope(event_type="space_subscriber_key_handoff")
        ),
    )
    with pytest.raises(ValueError, match="Unknown event_type"):
        await step(ctx)


async def test_parse_json_accepts_space_route_stale():
    """The route-stale nack is a first-class ``FederationEventType`` —
    the §24.11 parse step must let it through to instance lookup /
    signature verify rather than rejecting it as unknown."""
    step = make_parse_json(loads=_loads)
    ctx = InboundContext(
        raw_body=nbjson.dumps(_minimal_envelope(event_type="space_route_stale")),
    )
    await step(ctx)
    assert ctx.envelope["event_type"] == FederationEventType.SPACE_ROUTE_STALE


# ─── Step 2: lookup_instance ─────────────────────────────────────────────


class _FakeInstance:
    remote_identity_pk = "aa" * 32
    key_remote_to_self = "enc"
    from_instance = "remote-iid"


async def test_lookup_instance_resolves():
    async def _lookup(repo, wh_id):
        return _FakeInstance() if wh_id == "wh-1" else None

    step = make_lookup_instance(repo=None, lookup_fn=_lookup)
    ctx = InboundContext(inbox_id="wh-1")
    await step(ctx)
    assert ctx.instance is not None


async def test_lookup_instance_rejects_unknown():
    async def _lookup(repo, wh_id):
        return None

    step = make_lookup_instance(repo=None, lookup_fn=_lookup)
    ctx = InboundContext(inbox_id="unknown")
    with pytest.raises(ValueError, match="No instance found"):
        await step(ctx)


async def test_lookup_instance_rejects_provisional_row():
    """``AutoPairCoordinator.request_via`` plants a provisional row with
    an empty ``remote_identity_pk`` before the relay ack lands. If the
    other side's first envelope arrives during that window, the inbox
    lookup must surface a 404-equivalent so the outbox retries —
    otherwise sig verify runs against an empty pk and 403s, and the
    outbox drops the row terminally."""

    class _Provisional:
        # A row that exists (lookup succeeded) but isn't ready to
        # validate against yet.
        remote_identity_pk = ""
        key_remote_to_self = ""
        from_instance = "remote-iid"

    async def _lookup(repo, wh_id):
        return _Provisional() if wh_id == "wh-prov" else None

    step = make_lookup_instance(repo=None, lookup_fn=_lookup)
    ctx = InboundContext(inbox_id="wh-prov")
    with pytest.raises(ValueError, match="No instance found"):
        await step(ctx)


class _EmptyRepo:
    async def get_instance(self, instance_id, *, include_unpairing=False):
        return None


@pytest.mark.parametrize("callback", [None, lambda iid: False])
async def test_lookup_by_id_rejects_unknown_as_stranger(callback):
    step = make_lookup_instance_by_id(repo=_EmptyRepo(), unpaired_recently=callback)
    ctx = InboundContext(instance_id="nobody")
    ctx.envelope = _minimal_envelope()
    with pytest.raises(ValueError, match="No instance found") as info:
        await step(ctx)
    assert not isinstance(info.value, UnpairedPeerRefusedError)


async def test_lookup_by_id_refuses_just_unpaired_peer_quietly():
    """A DataChannel frame the ex-peer sealed before it learned of the
    unpair: same wire text, but typed so it is not logged at WARNING."""
    step = make_lookup_instance_by_id(
        repo=_EmptyRepo(), unpaired_recently=lambda iid: iid == "ex-peer"
    )
    ctx = InboundContext(instance_id="ex-peer")
    ctx.envelope = _minimal_envelope()
    with pytest.raises(UnpairedPeerRefusedError, match="No instance found"):
        await step(ctx)


# ─── Step 3: check_timestamp ─────────────────────────────────────────────


async def test_check_timestamp_passes_for_recent():
    step = make_check_timestamp()
    ctx = InboundContext()
    ctx.envelope = _minimal_envelope()
    await step(ctx)  # should not raise


async def test_check_timestamp_rejects_stale():
    step = make_check_timestamp()
    ctx = InboundContext()
    ctx.envelope = _minimal_envelope(timestamp="2000-01-01T00:00:00+00:00")
    with pytest.raises(ValueError, match="Timestamp skew"):
        await step(ctx)


async def test_check_timestamp_rejects_garbage():
    step = make_check_timestamp()
    ctx = InboundContext()
    ctx.envelope = _minimal_envelope(timestamp="not-a-date")
    with pytest.raises(ValueError, match="Unparseable"):
        await step(ctx)


# ─── Step 5: check_replay ────────────────────────────────────────────────


class _FakeReplayCache:
    def __init__(self, *, already_seen=False):
        self._seen = already_seen

    def seen(self, msg_id, *, from_instance="", now=None):
        return self._seen


async def test_replay_passes_fresh():
    step = make_check_replay(replay_cache=_FakeReplayCache())
    ctx = InboundContext()
    ctx.envelope = _minimal_envelope()
    await step(ctx)  # no raise


async def test_replay_rejects_duplicate():
    step = make_check_replay(replay_cache=_FakeReplayCache(already_seen=True))
    ctx = InboundContext()
    ctx.envelope = _minimal_envelope()
    with pytest.raises(ReplayDetectedError, match="Replay detected"):
        await step(ctx)
    assert ctx.replay_undo is None


async def _replay_then(step_after, cache: ReplayCache) -> InboundContext:
    ctx = InboundContext()
    ctx.envelope = _minimal_envelope()
    pipeline = InboundPipeline([make_check_replay(replay_cache=cache), step_after])
    await pipeline.run(ctx)
    return ctx


async def test_an_internal_error_before_the_id_is_persisted_forgets_the_id():
    """The sender is answered 5xx and retries the same ``msg_id``: that
    retry must be taken, not refused as a replay of an envelope that was
    never applied."""
    cache = ReplayCache()

    async def _db_down(ctx: InboundContext) -> None:
        raise RuntimeError("database is locked")

    with pytest.raises(RuntimeError):
        await _replay_then(_db_down, cache)

    async def _fine(ctx: InboundContext) -> None:
        return None

    ctx = await _replay_then(_fine, cache)  # the retry: no ReplayDetectedError
    assert ctx.replay_undo is not None


async def test_a_refusal_after_the_replay_step_keeps_the_id():
    """A refusal is final for that envelope: its copy is a replay."""
    cache = ReplayCache()

    async def _refuse(ctx: InboundContext) -> None:
        raise ValueError("Failed to decrypt payload")

    with pytest.raises(ValueError, match="decrypt"):
        await _replay_then(_refuse, cache)
    with pytest.raises(ReplayDetectedError):
        await _replay_then(_refuse, cache)


async def test_a_persisted_id_is_never_forgotten():
    class _Repo:
        async def insert_replay_id(self, msg_id: str) -> None:
            return None

    cache = ReplayCache()
    ctx = InboundContext()
    ctx.envelope = _minimal_envelope()

    async def _late_crash(ctx: InboundContext) -> None:
        raise RuntimeError("after the id was persisted")

    pipeline = InboundPipeline(
        [
            make_check_replay(replay_cache=cache),
            make_persist_replay(federation_repo=_Repo()),
            _late_crash,
        ]
    )
    with pytest.raises(RuntimeError):
        await pipeline.run(ctx)
    assert ctx.replay_undo is None
    with pytest.raises(ReplayDetectedError):
        await _replay_then(_late_crash, cache)


# ─── Step 8: idempotency ─────────────────────────────────────────────────


class _FakeIdempotencyCache:
    def __init__(self, *, accept=True):
        self._accept = accept

    def check_and_mark(self, key):
        return self._accept


async def test_idempotency_no_key_passes():
    step = make_idempotency_check(
        cache_holder=lambda: _FakeIdempotencyCache(),
    )
    ctx = InboundContext()
    ctx.event = FederationEvent(
        msg_id="m1",
        event_type=FederationEventType.SPACE_POST_CREATED,
        from_instance="r",
        to_instance="s",
        timestamp="t",
        payload={"content": "hi"},
    )
    await step(ctx)
    assert ctx.early_response is None


async def test_idempotency_duplicate_short_circuits():
    step = make_idempotency_check(
        cache_holder=lambda: _FakeIdempotencyCache(accept=False),
    )
    ctx = InboundContext()
    ctx.event = FederationEvent(
        msg_id="m1",
        event_type=FederationEventType.SPACE_POST_CREATED,
        from_instance="r",
        to_instance="s",
        timestamp="t",
        payload={"idempotency_key": "ik-1"},
    )
    await step(ctx)
    assert ctx.drop_reason == "deduped"
    assert ctx.early_response == {"status": "ok"}


# ─── Step 9: ban_check ──────────────────────────────────────────────────


class _FakeBanRepo:
    def __init__(self, banned_combos=None):
        self._banned = set(banned_combos or [])

    async def is_instance_banned_from_space(self, space_id, instance_id):
        return (space_id, instance_id) in self._banned


async def test_ban_check_passes_non_space_event():
    step = make_ban_check(federation_repo=_FakeBanRepo())
    ctx = InboundContext()
    ctx.envelope = _minimal_envelope()
    await step(ctx)  # no space_id → skip


async def test_ban_check_passes_allowed():
    step = make_ban_check(federation_repo=_FakeBanRepo())
    ctx = InboundContext()
    ctx.envelope = _minimal_envelope(space_id="sp-1")
    await step(ctx)  # not banned


async def test_ban_check_drops_banned_with_the_generic_answer():
    """A ban is a drop like every other gate: the sender gets the same
    ``ok`` an accepted envelope gets, not a ``403`` naming the ban."""
    step = make_ban_check(
        federation_repo=_FakeBanRepo(
            banned_combos=[("sp-1", "remote-iid")],
        ),
    )
    ctx = InboundContext()
    ctx.envelope = _minimal_envelope(space_id="sp-1")
    await step(ctx)
    assert ctx.drop_reason == "banned-from-space"
    assert ctx.early_response == {"status": "ok"}


async def test_ban_check_judges_the_payload_space_when_routing_is_absent():
    """Handlers fall back to ``payload["space_id"]``, so the ban check must
    too — dropping the routing field cannot dodge a ban."""
    step = make_ban_check(
        federation_repo=_FakeBanRepo(banned_combos=[("sp-1", "remote-iid")]),
    )
    ctx = InboundContext()
    ctx.envelope = _minimal_envelope()
    ctx.event = SimpleNamespace(payload={"space_id": "sp-1"})
    await step(ctx)
    assert ctx.drop_reason == "banned-from-space"


async def test_ban_check_judges_both_spaces_when_they_differ():
    step = make_ban_check(
        federation_repo=_FakeBanRepo(banned_combos=[("sp-2", "remote-iid")]),
    )
    ctx = InboundContext()
    ctx.envelope = _minimal_envelope(space_id="sp-1")
    ctx.event = SimpleNamespace(payload={"space_id": "sp-2"})
    await step(ctx)
    assert ctx.drop_reason == "banned-from-space"


async def test_ban_check_passes_unbanned_payload_space():
    step = make_ban_check(federation_repo=_FakeBanRepo())
    ctx = InboundContext()
    ctx.envelope = _minimal_envelope(space_id="sp-1")
    ctx.event = SimpleNamespace(payload={"space_id": "sp-1"})
    await step(ctx)


# ─── Step 10: persist_replay ─────────────────────────────────────────────


class _FakePersistRepo:
    def __init__(self):
        self.inserted: list[str] = []

    async def insert_replay_id(self, msg_id):
        self.inserted.append(msg_id)


async def test_persist_replay_inserts():
    repo = _FakePersistRepo()
    step = make_persist_replay(federation_repo=repo)
    ctx = InboundContext()
    ctx.envelope = _minimal_envelope()
    await step(ctx)
    assert "m1" in repo.inserted


# ─── Step 11: check_deprovisioned_author ─────────────────────────────────


class _FakeRemoteUser:
    """Stand-in for :class:`RemoteUser` — only ``deprovisioned_at`` is
    read by the filter."""

    def __init__(self, deprovisioned_at: str | None) -> None:
        self.deprovisioned_at = deprovisioned_at


class _FakeUserRepo:
    def __init__(self, by_user_id: dict[str, _FakeRemoteUser]) -> None:
        self._by_user_id = by_user_id

    async def get_remote(self, user_id: str):
        return self._by_user_id.get(user_id)


def _event(event_type: FederationEventType, payload: dict) -> FederationEvent:
    return FederationEvent(
        msg_id="m1",
        event_type=event_type,
        from_instance="peer-x",
        to_instance="self",
        timestamp=datetime.now(UTC).isoformat(),
        payload=payload,
    )


async def test_deprovisioned_author_drops_user_scoped_event():
    """A MOMENT_CREATED whose ``author_user_id`` is a deprovisioned
    remote user is dropped — the pipeline's early-response is set so
    the dispatch handler never sees it."""
    user_repo = _FakeUserRepo(
        {"u-hidden": _FakeRemoteUser(deprovisioned_at="2026-05-19 16:48:41")},
    )
    step = make_check_deprovisioned_author(user_repo=user_repo)
    ctx = InboundContext()
    ctx.event = _event(
        FederationEventType.MOMENT_CREATED,
        {"author_user_id": "u-hidden", "content": "should be dropped"},
    )
    await step(ctx)
    assert ctx.drop_reason == "deprovisioned-author"
    assert ctx.early_response == {"status": "ok"}


async def test_deprovisioned_author_passes_active_user():
    """Author with no ``deprovisioned_at`` (active remote user) passes
    the filter — the dispatch handler still gets the event."""
    user_repo = _FakeUserRepo(
        {"u-alive": _FakeRemoteUser(deprovisioned_at=None)},
    )
    step = make_check_deprovisioned_author(user_repo=user_repo)
    ctx = InboundContext()
    ctx.event = _event(
        FederationEventType.MOMENT_CREATED,
        {"author_user_id": "u-alive"},
    )
    await step(ctx)
    assert ctx.early_response is None


async def test_deprovisioned_author_passes_when_no_remote_user_row():
    """A user we've never heard of (no ``remote_users`` row) passes
    through. The USER_UPDATED upsert path mints the row later — we
    don't preemptively block strangers."""
    user_repo = _FakeUserRepo({})
    step = make_check_deprovisioned_author(user_repo=user_repo)
    ctx = InboundContext()
    ctx.event = _event(
        FederationEventType.MOMENT_CREATED,
        {"author_user_id": "u-stranger"},
    )
    await step(ctx)
    assert ctx.early_response is None


async def test_deprovisioned_author_skips_unmapped_event_types():
    """Space-scoped / routing-only events are not in the author-field
    map and pass through unchanged. ``space_post_created`` is the
    representative — its routing is via space_id, not author."""
    user_repo = _FakeUserRepo(
        {"u-hidden": _FakeRemoteUser(deprovisioned_at="2026-05-19 16:48:41")},
    )
    step = make_check_deprovisioned_author(user_repo=user_repo)
    ctx = InboundContext()
    ctx.event = _event(
        FederationEventType.SPACE_POST_CREATED,
        {"author_user_id": "u-hidden"},  # field present but type unmapped
    )
    await step(ctx)
    assert ctx.early_response is None


async def test_deprovisioned_author_does_not_drop_user_updated():
    """USER_UPDATED is the un-hide signal — the sender re-publishing
    a profile clears ``deprovisioned_at`` on our side via
    ``upsert_remote``. Filtering it would lock the user in the
    deprovisioned state forever and break the visibility-toggle
    round-trip. Must pass through unconditionally."""
    user_repo = _FakeUserRepo(
        {"u-hidden": _FakeRemoteUser(deprovisioned_at="2026-05-19 16:48:41")},
    )
    step = make_check_deprovisioned_author(user_repo=user_repo)
    ctx = InboundContext()
    ctx.event = _event(
        FederationEventType.USER_UPDATED,
        {"user_id": "u-hidden", "display_name": "Ada"},
    )
    await step(ctx)
    assert ctx.early_response is None


async def test_deprovisioned_author_uses_per_event_field_name():
    """``HIGHLIGHT_FRAME_VIEWED`` keys off ``viewer_user_id``, not
    ``author_user_id`` — the receipt's actor is the viewer. A
    deprovisioned viewer means the local user that's hidden from the
    author's home instance; we should still drop it (the author would
    otherwise see a view-receipt from someone they shouldn't be
    receiving anything from)."""
    user_repo = _FakeUserRepo(
        {"u-hidden": _FakeRemoteUser(deprovisioned_at="2026-05-19 16:48:41")},
    )
    step = make_check_deprovisioned_author(user_repo=user_repo)
    ctx = InboundContext()
    ctx.event = _event(
        FederationEventType.HIGHLIGHT_FRAME_VIEWED,
        {
            "viewer_user_id": "u-hidden",
            "author_user_id": "u-author",  # not what's checked here
        },
    )
    await step(ctx)
    assert ctx.early_response is not None


# ─── Pipeline composition ────────────────────────────────────────────────


async def test_pipeline_stops_on_error():
    called: list[str] = []

    async def step_a(ctx):
        called.append("a")

    async def step_b(ctx):
        called.append("b")
        raise ValueError("boom")

    async def step_c(ctx):
        called.append("c")

    pipeline = InboundPipeline([step_a, step_b, step_c])
    ctx = InboundContext()
    with pytest.raises(ValueError, match="boom"):
        await pipeline.run(ctx)
    assert called == ["a", "b"]


async def test_pipeline_stops_on_early_response():
    async def short_circuit(ctx):
        ctx.early_response = {"status": "ok", "deduped": True}

    async def unreachable(ctx):
        raise AssertionError("should not be called")

    pipeline = InboundPipeline([short_circuit, unreachable])
    ctx = InboundContext()
    result = await pipeline.run(ctx)
    assert result == {"status": "ok", "deduped": True}


# ─── Peer-class gate: what a space-scoped peer may send (§D2b) ───────────


class _SourcedInstance:
    """Minimal stand-in exposing the one attribute the gate reads."""

    def __init__(self, source):
        self.source = source
        self.from_instance = "remote-iid"


async def test_peer_class_gate_passes_every_type_for_a_manual_peer():
    """A QR-paired household is a social peer — nothing is filtered."""
    step = make_check_peer_class()
    for event_type in FederationEventType:
        ctx = InboundContext(
            envelope=_minimal_envelope(event_type=event_type.value),
            instance=_SourcedInstance(InstanceSource.MANUAL),
        )
        await step(ctx)


async def test_peer_class_gate_allows_the_space_families_from_a_link_joined_peer():
    step = make_check_peer_class()
    for event_type in SPACE_SESSION_ALLOWED_EVENT_TYPES:
        ctx = InboundContext(
            envelope=_minimal_envelope(event_type=event_type.value),
            instance=_SourcedInstance(InstanceSource.SPACE_SESSION),
        )
        await step(ctx)


async def test_peer_class_gate_rejects_every_unclassified_type_by_default():
    """Deny-by-default over the WHOLE enum.

    Enumerating ``set(FederationEventType)`` rather than a hand-written
    list is the point: a federation type added tomorrow is refused from a
    space-scoped peer until somebody puts it in the allow-list on
    purpose.
    """
    step = make_check_peer_class()
    denied = set(FederationEventType) - SPACE_SESSION_ALLOWED_EVENT_TYPES
    assert denied, "the allow-list must not swallow the whole enum"
    for event_type in denied:
        ctx = InboundContext(
            envelope=_minimal_envelope(event_type=event_type.value),
            instance=_SourcedInstance(InstanceSource.SPACE_SESSION),
        )
        with pytest.raises(ValueError, match="not permitted"):
            await step(ctx)


@pytest.mark.parametrize(
    "event_type",
    [
        FederationEventType.SPACE_FIND_ROUTE,
        FederationEventType.SPACE_ROUTE_FOUND,
        # SPACE_ROUTED passes this gate since v_89 — only in the host-hop
        # shape, which ``SpaceRoutedHandler`` enforces (test_host_hop.py).
        FederationEventType.SPACE_JOIN_REQUEST,
        FederationEventType.SPACE_JOIN_REQUEST_VIA,
        FederationEventType.DM_MESSAGE,
        FederationEventType.USERS_SYNC,
        FederationEventType.USER_IDENTITY_RESOLVE,
        FederationEventType.CALL_OFFER,
        FederationEventType.PRESENCE_UPDATED,
        FederationEventType.MOMENT_CREATED,
        FederationEventType.NETWORK_SYNC,
        FederationEventType.URL_UPDATED,
    ],
)
async def test_peer_class_gate_names_the_types_the_review_probed(event_type):
    """The specific types an adversarial reviewer pushed through."""
    step = make_check_peer_class()
    ctx = InboundContext(
        envelope=_minimal_envelope(event_type=event_type.value),
        instance=_SourcedInstance(InstanceSource.SPACE_SESSION),
    )
    with pytest.raises(ValueError, match="not permitted"):
        await step(ctx)


async def test_peer_class_gate_lets_the_seed_share_reach_a_gfs_only_admin():
    """Every space admin is equal on every path (owner decision
    2026-11-15): the seed share passes the class gate; the handler decides
    (acting host, delegation, live admin seat, seed matches the pin)."""
    step = make_check_peer_class()
    ctx = InboundContext(
        envelope=_minimal_envelope(
            event_type=FederationEventType.SPACE_ADMIN_KEY_SHARE.value
        ),
        instance=_SourcedInstance(InstanceSource.SPACE_SESSION),
    )
    await step(ctx)


async def test_peer_class_gate_logs_type_and_instance_but_never_payload(caplog):
    step = make_check_peer_class()
    ctx = InboundContext(
        envelope=_minimal_envelope(
            event_type=FederationEventType.DM_MESSAGE.value,
            encrypted_payload="secret-ciphertext-marker",
        ),
        instance=_SourcedInstance(InstanceSource.SPACE_SESSION),
    )
    with caplog.at_level("INFO"), pytest.raises(ValueError):
        await step(ctx)
    text = caplog.text
    assert "dm_message" in text
    assert "remote-iid" in text
    assert "secret-ciphertext-marker" not in text


async def test_peer_class_gate_is_a_step_in_both_shipped_pipelines():
    """Mutation guard: the gate has to be IN the chain, not merely exist."""
    from socialhome.federation.federation_service import FederationService

    svc = FederationService.__new__(FederationService)
    steps = FederationService._common_pipeline_steps(
        _StubPipelineOwner(),
        lookup_step=_noop_step,
    )
    names = [getattr(s, "__name__", "") for s in steps]
    assert "check_peer_class" in names
    # Runs AFTER the instance lookup — it reads ``ctx.instance.source``.
    assert names.index("check_peer_class") > names.index("_noop_step")
    assert svc is not None


# ─── Relay opt-in gate (paired peers over the GFS relay) ────────────────


class _RelayInstance:
    def __init__(self, source, *, gfs_relay):
        self.source = source
        self.gfs_relay = gfs_relay
        self.from_instance = "remote-iid"
        #: A link-joined (sealed-redeem) seat carries its relay.
        self.relay_via: str | None = "https://gfs.example.org"


async def test_relay_gate_rejects_a_paired_peer_we_never_opted_in_with(caplog):
    step = make_check_relay_opt_in()
    ctx = InboundContext(
        envelope=_minimal_envelope(
            event_type=FederationEventType.DM_MESSAGE.value,
            encrypted_payload="secret-ciphertext-marker",
        ),
        instance=_RelayInstance(InstanceSource.MANUAL, gfs_relay=False),
        transport=TRANSPORT_GFS_RELAY,
    )
    with caplog.at_level("INFO"), pytest.raises(ValueError, match="relay"):
        await step(ctx)
    assert "remote-iid" in caplog.text
    assert "secret-ciphertext-marker" not in caplog.text


async def test_relay_gate_admits_an_opted_in_paired_peer():
    step = make_check_relay_opt_in()
    await step(
        InboundContext(
            envelope=_minimal_envelope(),
            instance=_RelayInstance(InstanceSource.MANUAL, gfs_relay=True),
            transport=TRANSPORT_GFS_RELAY,
        )
    )


async def test_relay_gate_ignores_live_wires():
    """RTC / HTTPS inbox from a non-opted-in peer is ordinary traffic."""
    step = make_check_relay_opt_in()
    await step(
        InboundContext(
            envelope=_minimal_envelope(),
            instance=_RelayInstance(InstanceSource.MANUAL, gfs_relay=False),
        )
    )


async def test_relay_gate_leaves_link_joined_peers_alone():
    """A household seated from an invite link is relay-only by design."""
    step = make_check_relay_opt_in()
    await step(
        InboundContext(
            envelope=_minimal_envelope(),
            instance=_RelayInstance(InstanceSource.SPACE_SESSION, gfs_relay=False),
            transport=TRANSPORT_GFS_RELAY,
        )
    )


async def test_relay_gate_treats_a_row_without_the_flag_as_not_opted_in():
    step = make_check_relay_opt_in()
    with pytest.raises(ValueError):
        await step(
            InboundContext(
                envelope=_minimal_envelope(),
                instance=_SourcedInstance(InstanceSource.MANUAL),
                transport=TRANSPORT_GFS_RELAY,
            )
        )


@pytest.mark.parametrize("source", [None, "manual", "something-new"])
async def test_relay_gate_fails_closed_for_any_source_but_space_session(source):
    """Only a link-joined row is exempt; a row of any other (or unknown)
    class needs the explicit opt-in."""
    step = make_check_relay_opt_in()
    with pytest.raises(ValueError):
        await step(
            InboundContext(
                envelope=_minimal_envelope(),
                instance=_RelayInstance(source, gfs_relay=False),
                transport=TRANSPORT_GFS_RELAY,
            )
        )


async def test_relay_gate_runs_after_the_lookup_and_before_any_crypto():
    """Mutation guard: the gate has to be IN the chain, where it can read
    the row and before the signature work it saves."""
    steps = FederationService._common_pipeline_steps(
        _StubPipelineOwner(),  # type: ignore[arg-type]
        lookup_step=_noop_step,
    )
    names = [getattr(s, "__name__", "") for s in steps]
    assert names.index("_noop_step") < names.index("check_relay_opt_in")
    assert names.index("check_relay_opt_in") < names.index("verify_signature")


# ─── v_89: the sender gate of our GFS mailbox ─────────────────────────────


def _mailbox_ctx(space_id, *, event_type=None, sender="remote-iid"):
    env = _minimal_envelope(from_instance=sender)
    if event_type is not None:
        env["event_type"] = event_type
    env["space_id"] = space_id
    return InboundContext(envelope=env, transport=TRANSPORT_GFS_MAILBOX)


def _carded(*pairs):
    """A directory check that knows the (sender, space) cards in *pairs*."""
    seen: list[tuple[str, str]] = []

    async def check(sender, space_id):
        seen.append((sender, space_id))
        return (sender, space_id) in pairs

    return check, seen


async def test_a_space_less_space_event_is_refused_on_a_mailbox():
    """A ``SPACE_*`` event must name its space to ride our mailbox (senders
    send a space-less one instance-addressed)."""
    check, _ = _carded(("remote-iid", "sp-1"))
    step = make_check_mailbox_sender(lambda: check)
    for space_id in (None, ""):
        with pytest.raises(ValueError, match="space"):
            await step(_mailbox_ctx(space_id))
    with pytest.raises(ValueError):
        await step(_mailbox_ctx(None, event_type="space_invite_token_redeem_ack"))


async def test_a_carded_sender_of_its_space_and_space_less_non_space_events_pass():
    check, seen = _carded(("remote-iid", "sp-1"))
    step = make_check_mailbox_sender(lambda: check)
    await step(_mailbox_ctx("sp-1"))
    assert seen == [("remote-iid", "sp-1")]
    await step(_mailbox_ctx(None, event_type="instance_capabilities_updated"))
    await step(_mailbox_ctx("", event_type="instance_capabilities_updated"))


async def test_a_sender_without_a_card_for_that_space_is_refused_quietly(caplog):
    """One mailbox serves all our spaces: knowing the address authorizes
    nothing — a card for THAT space does. The log names neither."""
    check, _ = _carded(("remote-iid", "sp-1"))
    step = make_check_mailbox_sender(lambda: check)
    with caplog.at_level("DEBUG"), pytest.raises(ValueError, match="card"):
        await step(_mailbox_ctx("sp-other"))
    with pytest.raises(ValueError, match="card"):
        await step(_mailbox_ctx("sp-1", sender="stranger-iid"))
    assert "sp-other" not in caplog.text and "sp-1" not in caplog.text


async def test_the_mailbox_sender_gate_fails_closed_unwired():
    step = make_check_mailbox_sender(lambda: None)
    with pytest.raises(ValueError):
        await step(_mailbox_ctx("sp-1"))


async def test_the_mailbox_sender_gate_ignores_every_other_transport():
    step = make_check_mailbox_sender(lambda: None)
    env = _minimal_envelope()
    env["space_id"] = "sp-other"
    for transport in ("", TRANSPORT_GFS_RELAY):
        await step(InboundContext(envelope=env, transport=transport))


async def test_a_directory_seat_gets_the_card_check_on_the_instance_relay():
    """Review round 1 (#1336): a household seated from a host's directory
    (``space_session``, no relay of its own) must not skip the card gate by
    addressing our instance id on the GFS relay instead of our mailbox. Its
    space envelope there needs the card for that space; a space-less one is
    left to the seat vocabulary; a sealed-redeem seat (with its relay) is
    not affected."""
    check, seen = _carded(("remote-iid", "sp-1"))
    step = make_check_mailbox_sender(lambda: check)
    directory_seat = _RelayInstance(InstanceSource.SPACE_SESSION, gfs_relay=False)
    directory_seat.relay_via = None

    def _ctx(space_id, instance, event_type=None):
        env = _minimal_envelope()
        env["space_id"] = space_id
        if event_type:
            env["event_type"] = event_type
        return InboundContext(
            envelope=env, instance=instance, transport=TRANSPORT_GFS_RELAY
        )

    with pytest.raises(ValueError, match="card"):
        await step(_ctx("sp-other", directory_seat))
    await step(_ctx("sp-1", directory_seat))
    await step(_ctx(None, directory_seat, "space_session_cleanup"))
    redeem_seat = _RelayInstance(InstanceSource.SPACE_SESSION, gfs_relay=False)
    seen.clear()
    await step(_ctx("sp-other", redeem_seat))
    assert seen == []  # not judged here at all


async def test_mailbox_transport_gets_the_relay_gates_and_window():
    """A mailbox is the relay: a paired peer we never opted in with is
    refused on it too, and its frames get the relay's (queued) window."""
    assert TRANSPORT_GFS_MAILBOX in RELAY_TRANSPORTS
    step = make_check_relay_opt_in()
    with pytest.raises(ValueError):
        await step(
            InboundContext(
                envelope=_minimal_envelope(),
                instance=_RelayInstance(InstanceSource.MANUAL, gfs_relay=False),
                transport=TRANSPORT_GFS_MAILBOX,
            )
        )
    old = (datetime.now(UTC) - timedelta(hours=6)).isoformat()
    env = {**_minimal_envelope(), "timestamp": old}
    await make_check_timestamp()(
        InboundContext(envelope=env, transport=TRANSPORT_GFS_MAILBOX)
    )


async def test_mailbox_sender_gate_runs_right_after_the_lookup():
    steps = FederationService._common_pipeline_steps(
        _StubPipelineOwner(),  # type: ignore[arg-type]
        lookup_step=_noop_step,
    )
    names = [getattr(s, "__name__", "") for s in steps]
    # Right after the lookup (it reads the sender's row), before any crypto.
    assert names.index("_noop_step") < names.index("check_mailbox_sender")
    assert names.index("check_mailbox_sender") < names.index("verify_signature")


async def test_unpairing_gate_sits_between_signature_and_replay():
    """Mutation guard: after the signature (the nudge must be authentic),
    before the replay-id is recorded (a refused envelope is not "seen")."""
    steps = FederationService._common_pipeline_steps(
        _StubPipelineOwner(),  # type: ignore[arg-type]
        lookup_step=_noop_step,
    )
    names = [getattr(s, "__name__", "") for s in steps]
    assert names.index("verify_signature") < names.index("check_unpairing")
    assert names.index("check_unpairing") < names.index("check_replay")


async def test_instance_rate_gate_sits_between_replay_and_decrypt():
    """Mutation guard: counted only once the signature proved the sender (a
    forged envelope never spends a real household's budget) AND the replay
    step let it through (a captured genuine envelope pushed again — by a
    space member re-wrapping a multi frame, or a GFS re-pushing a stored one
    — is refused as a replay and never spends the real sender's budget).
    A refusal takes the id back out of the replay cache, so the 429'd
    envelope is taken when it comes back."""
    steps = FederationService._common_pipeline_steps(
        _StubPipelineOwner(),  # type: ignore[arg-type]
        lookup_step=_noop_step,
    )
    names = [getattr(s, "__name__", "") for s in steps]
    assert names.count("check_instance_rate") == 1
    assert names.index("verify_signature") < names.index("check_instance_rate")
    assert names.index("check_replay") < names.index("check_instance_rate")
    assert names.index("check_instance_rate") < names.index("decrypt_and_parse")


# ─── Per-household inbound budget (after the signature) ─────────────────


def _rate_ctx(*, transport: str = "", inbox_id: str = "", **env) -> InboundContext:
    return InboundContext(
        envelope=_minimal_envelope(**env),
        inbox_id=inbox_id,
        instance_id="" if inbox_id else "remote-iid",
        transport=transport,
    )


def _media_types() -> frozenset[FederationEventType]:
    return frozenset({FederationEventType.SPACE_MEDIA_BLOB})


async def test_instance_rate_takes_up_to_the_limit_then_refuses_with_retry_after():
    limiter = RateLimiter()
    step = make_check_instance_rate(limiter=limiter, media_event_types=_media_types())
    for _ in range(INSTANCE_INBOUND_LIMIT):
        await step(_rate_ctx(inbox_id="inbox-1"))
    with pytest.raises(InboundRateLimitedError) as caught:
        await step(_rate_ctx(inbox_id="inbox-1"))
    exc = caught.value
    # A ValueError, so every caller that drops a refusal still does — but
    # one the inbox answers 429 + Retry-After, never a drop.
    assert isinstance(exc, ValueError)
    assert 1 <= exc.retry_after_s <= INSTANCE_INBOUND_WINDOW_S
    assert exc.bucket.endswith("remote-iid")
    # Another household has its own budget.
    await step(_rate_ctx(inbox_id="inbox-2", from_instance="other-iid"))


async def test_instance_rate_keys_on_the_signed_sender_not_the_inbox():
    """One budget per household, whichever transport or inbox it used."""
    limiter = RateLimiter()
    step = make_check_instance_rate(limiter=limiter, media_event_types=_media_types())
    for i in range(INSTANCE_INBOUND_LIMIT):
        transport = TRANSPORT_GFS_RELAY if i % 2 else TRANSPORT_GFS_MAILBOX
        await step(_rate_ctx(transport=transport))
    with pytest.raises(InboundRateLimitedError):
        await step(_rate_ctx(inbox_id="inbox-1"))


async def test_instance_rate_never_charges_a_datachannel_frame():
    """A DataChannel frame has no redelivery: a refusal would lose it, and
    the channel is read one frame at a time (its own backpressure). It is
    neither refused nor charged, so it cannot push the household's HTTPS
    or relay traffic into 429s either."""
    limiter = RateLimiter()
    step = make_check_instance_rate(limiter=limiter, media_event_types=_media_types())
    for _ in range(INSTANCE_INBOUND_LIMIT + 5):
        await step(_rate_ctx())  # no inbox id, no relay transport
    assert limiter.key_count == 0


async def test_instance_rate_gives_media_chunks_their_own_budget():
    limiter = RateLimiter()
    step = make_check_instance_rate(limiter=limiter, media_event_types=_media_types())
    for _ in range(INSTANCE_MEDIA_INBOUND_LIMIT):
        await step(
            _rate_ctx(
                inbox_id="inbox-1",
                event_type=FederationEventType.SPACE_MEDIA_BLOB.value,
            )
        )
    with pytest.raises(InboundRateLimitedError):
        await step(
            _rate_ctx(
                inbox_id="inbox-1",
                event_type=FederationEventType.SPACE_MEDIA_BLOB.value,
            )
        )
    # …and the envelope budget is untouched.
    await step(_rate_ctx(inbox_id="inbox-1"))


async def test_instance_rate_is_a_no_op_without_a_limiter():
    step = make_check_instance_rate(limiter=None, media_event_types=_media_types())
    await step(_rate_ctx(inbox_id="inbox-1"))


# ─── Unpair tombstone gate ───────────────────────────────────────────────


class _StatusInstance:
    def __init__(self, status):
        self.status = status
        self.from_instance = "remote-iid"


async def test_unpairing_gate_passes_every_type_for_a_live_peer():
    step = make_check_unpairing()
    for status in (PairingStatus.CONFIRMED, PairingStatus.PENDING_RECEIVED):
        for event_type in FederationEventType:
            await step(
                InboundContext(
                    envelope=_minimal_envelope(event_type=event_type.value),
                    instance=_StatusInstance(status),
                )
            )


async def test_unpairing_gate_lets_only_unpair_through_from_a_tombstone():
    refused: list[str] = []

    async def _nudge(iid: str) -> None:
        refused.append(iid)

    step = make_check_unpairing(on_refused=_nudge)
    await step(
        InboundContext(
            envelope=_minimal_envelope(event_type=FederationEventType.UNPAIR.value),
            instance=_StatusInstance(PairingStatus.UNPAIRING),
        )
    )
    assert refused == []
    for event_type in FederationEventType:
        if event_type is FederationEventType.UNPAIR:
            continue
        with pytest.raises(UnpairedPeerRefusedError, match="No instance found"):
            await step(
                InboundContext(
                    inbox_id="wh-x",
                    envelope=_minimal_envelope(event_type=event_type.value),
                    instance=_StatusInstance(PairingStatus.UNPAIRING),
                )
            )
    assert set(refused) == {"remote-iid"}


async def test_unpairing_gate_refuses_even_when_the_nudge_fails():
    async def _boom(iid: str, _inbox: str = "") -> None:
        raise RuntimeError("db down")

    step = make_check_unpairing(on_refused=_boom)
    with pytest.raises(ValueError, match="No instance found"):
        await step(
            InboundContext(
                instance_id="remote-iid",
                envelope=_minimal_envelope(
                    event_type=FederationEventType.PRESENCE_UPDATED.value
                ),
                instance=_StatusInstance(PairingStatus.UNPAIRING),
            )
        )


async def test_unpairing_gate_logs_info_only_when_it_pulled_the_unpair_forward(
    caplog,
):
    """A hostile ex-peer can send envelopes as fast as it likes; only the
    refusal that actually expedited the UNPAIR logs at INFO, every repeat
    (the nudge found nothing parked) drops to DEBUG."""
    results = iter([True, False, False])

    async def _nudge(iid: str) -> bool:
        return next(results)

    step = make_check_unpairing(on_refused=_nudge)

    def _refuse():
        return step(
            InboundContext(
                envelope=_minimal_envelope(
                    event_type=FederationEventType.PRESENCE_UPDATED.value
                ),
                instance=_StatusInstance(PairingStatus.UNPAIRING),
            )
        )

    with caplog.at_level("DEBUG", logger="socialhome.federation.inbound_validator"):
        for _ in range(3):
            with pytest.raises(ValueError, match="No instance found"):
                await _refuse()
    levels = [r.levelname for r in caplog.records if "UNPAIR" in r.getMessage()]
    assert levels == ["INFO", "DEBUG", "DEBUG"]


async def test_the_space_writer_gate_is_a_step_in_the_shipped_pipeline():
    """Mutation guard: the Follower gate has to be IN the chain — and
    LAST, so the replay-id is persisted whether or not the write is kept
    (otherwise the sender's outbox redelivers the refused envelope
    forever)."""
    owner = _StubPipelineOwner()
    owner._space_repo = object()  # type: ignore[assignment]
    owner._space_remote_member_repo = object()  # type: ignore[assignment]
    from socialhome.federation.federation_service import FederationService

    steps = FederationService._common_pipeline_steps(
        owner,  # type: ignore[arg-type]
        lookup_step=_noop_step,
    )
    names = [getattr(s, "__name__", "") for s in steps]
    assert names[-3:] == [
        "check_space_archived",
        "check_space_writer",
        "claim_item_twin",
    ]
    assert names.index("persist_replay") < names.index("check_space_archived")


async def test_the_mesh_gate_set_carries_both_the_ban_and_writer_checks():
    """Mutation guard for the routed path: the inner event of a
    SPACE_ROUTED is judged by the SAME steps, ban check included (the
    pipeline only ever saw the relay's envelope)."""
    owner = _StubPipelineOwner()
    owner._space_repo = object()  # type: ignore[assignment]
    owner._space_remote_member_repo = object()  # type: ignore[assignment]
    names = [
        getattr(s, "__name__", "")
        for s in owner.post_decrypt_gate_steps(include_ban_check=True)
    ]
    assert names == [
        "ban_check",
        "check_space_archived",
        "check_space_writer",
        "claim_item_twin",
    ]


async def _noop_step(ctx):
    return None


class _StubPipelineOwner:
    """Just enough of :class:`FederationService` for the step builder."""

    _encoder = None
    _replay_cache = None
    _key_manager = None
    _federation_repo = None
    _idempotency_cache = None
    _user_repo = None
    _space_repo = None
    _space_remote_member_repo = None
    _pending_seat_buffer = None
    _on_tombstone_contact = None
    _on_relay_approval_contact = None
    _on_staged_approval_cancelled = None
    _own_instance_id = "own-1"
    _inbound_limiter = None

    class _pending_pairings:
        @staticmethod
        def has_code_half(instance_id: str) -> bool:
            return False

    async def _notify_archived_write(self, event, space) -> None:
        return None

    async def note_replay_id(self, msg_id: str) -> bool:
        return False

    async def claim_routed(self, origin: str, route_id: str) -> bool:
        # v_98 replay fix (per origin, v_99): the durable claim, in memory.
        claimed = self.__dict__.setdefault("_claimed_routes", set())
        if (origin, route_id) in claimed:
            return False
        claimed.add((origin, route_id))
        return True

    def space_write_gates(self, *, hold_for_seat: bool = True) -> list:
        # The real composition, so a change to it is seen here.
        from socialhome.federation.federation_service import FederationService

        return FederationService.space_write_gates(
            self,  # type: ignore[arg-type]
            hold_for_seat=hold_for_seat,
        )

    def post_decrypt_gate_steps(
        self, *, include_ban_check: bool = False, hold_for_seat: bool = True
    ):
        # The real method, so the mutation guards below exercise the
        # actual composition rather than a stand-in.
        from socialhome.federation.federation_service import FederationService

        return FederationService.post_decrypt_gate_steps(
            self,  # type: ignore[arg-type]
            include_ban_check=include_ban_check,
            hold_for_seat=hold_for_seat,
        )


# ─── Step 12: check_space_writer (the read-only Follower gate) ───────────
#
# The rule under test, in one line: a household that holds only Follower
# seats in a space — or only tombstoned ones — has every space-content
# write refused, on EVERY receiving household, keyed on the signed
# ``from_instance`` and never on a sender-written author field.


class _FakeFeatures:
    def __init__(
        self,
        allow_subscriber_comment: bool = False,
        allow_subscriber_react: bool = False,
    ) -> None:
        self.allow_subscriber_comment = allow_subscriber_comment
        self.allow_subscriber_react = allow_subscriber_react


class _FakeSpace:
    def __init__(
        self,
        owner_instance_id: str,
        *,
        allow_comment: bool = False,
        allow_react: bool = False,
    ) -> None:
        self.owner_instance_id = owner_instance_id
        self.features = _FakeFeatures(allow_comment, allow_react)


class _FakeSpaceRepo:
    def __init__(self, by_id: dict) -> None:
        self._by_id = by_id

    async def get(self, space_id: str):
        return self._by_id.get(space_id)


class _FakeSeat:
    def __init__(
        self,
        role: str,
        *,
        user_id: str = "u-follower",
        tombstoned: bool = False,
    ) -> None:
        self.role = role
        self.user_id = user_id
        self.tombstoned = tombstoned


class _FakeRemoteMemberRepo:
    def __init__(self, seats: dict) -> None:
        self._seats = seats

    async def list_for_instance(
        self,
        space_id,
        instance_id,
        *,
        include_tombstoned: bool = True,
    ):
        rows = self._seats.get((space_id, instance_id), [])
        if include_tombstoned:
            return list(rows)
        return [r for r in rows if not r.tombstoned]


OWN = "own-instance"

#: Every content family the gate covers, one representative each, so a
#: type dropped from ``SPACE_WRITE_EVENT_TYPES`` fails a named test and
#: not only the domain tripwire.
_WRITE_SAMPLES = [
    (FederationEventType.SPACE_POST_CREATED, {"author": "u-follower"}),
    (FederationEventType.SPACE_POST_UPDATED, {"id": "p1"}),
    (FederationEventType.SPACE_POST_DELETED, {"post_id": "p1"}),
    (FederationEventType.SPACE_MEDIA_BLOB, {"blob_id": "b1"}),
    (FederationEventType.SPACE_COMMENT_UPDATED, {"comment_id": "c1"}),
    (FederationEventType.SPACE_COMMENT_DELETED, {"comment_id": "c1"}),
    (FederationEventType.SPACE_PAGE_CREATED, {"id": "pg1"}),
    (FederationEventType.SPACE_TASK_CREATED, {"id": "t1"}),
    (FederationEventType.SPACE_TASK_DELETED, {"id": "t1"}),
    (FederationEventType.SPACE_POLL_VOTE_CAST, {"post_id": "p1"}),
    (FederationEventType.SPACE_POLL_CLOSED, {"post_id": "p1"}),
    (FederationEventType.SPACE_STICKY_CREATED, {"id": "s1"}),
    (FederationEventType.SPACE_CALENDAR_EVENT_CREATED, {"event_id": "e1"}),
    (FederationEventType.SPACE_CALENDAR_EVENT_DELETED, {"event_id": "e1"}),
    (FederationEventType.SPACE_RSVP_UPDATED, {"event_id": "e1"}),
    (FederationEventType.SPACE_SCHEDULE_FINALIZED, {"post_id": "p1"}),
    (FederationEventType.SPACE_GALLERY_ITEM_CREATED, {"id": "g1"}),
    (FederationEventType.SPACE_GALLERY_ITEM_DELETED, {"id": "g1"}),
    (FederationEventType.BAZAAR_LISTING_CREATED, {"post_id": "p1"}),
    (FederationEventType.BAZAAR_BID_PLACED, {"bid_id": "b1"}),
    (FederationEventType.BAZAAR_OFFER_ACCEPTED, {"bid_id": "b1"}),
    (FederationEventType.SPACE_LOCATION_UPDATED, {"user_id": "u-follower"}),
    (FederationEventType.SPACE_ZONE_UPSERTED, {"id": "z1"}),
    (FederationEventType.SPACE_ZONE_DELETED, {"id": "z1"}),
]

REFUSED = "subscriber-write"


def _writer_step(
    *,
    owner=OWN,
    seats=None,
    allow_comment=False,
    allow_react=False,
    space_id="sp-1",
):
    if seats is None:
        seats = [_FakeSeat("subscriber")]
    return make_check_space_writer(
        space_repo=_FakeSpaceRepo(
            {
                space_id: _FakeSpace(
                    owner, allow_comment=allow_comment, allow_react=allow_react
                )
            }
        ),
        remote_member_repo=_FakeRemoteMemberRepo({(space_id, "peer-x"): seats}),
    )


def _space_event(event_type, payload, *, space_id="sp-1"):
    """A write envelope with the ROUTING ``space_id`` set — what every
    sender we ship produces on the direct path."""
    return FederationEvent(
        msg_id="m1",
        event_type=event_type,
        from_instance="peer-x",
        to_instance="self",
        timestamp=datetime.now(UTC).isoformat(),
        payload=payload,
        space_id=space_id,
    )


async def _run(step, event_type, payload, *, space_id="sp-1"):
    ctx = InboundContext()
    ctx.event = _space_event(event_type, payload, space_id=space_id)
    await step(ctx)
    return ctx


@pytest.mark.parametrize("event_type,payload", _WRITE_SAMPLES)
async def test_space_writer_refuses_every_write_family_from_a_follower(
    event_type,
    payload,
):
    """The whole content vocabulary, not just posts and comments.

    A Follower household holds the epoch content key, so it can produce a
    perfectly valid, correctly-signed envelope of ANY of these types — and
    the handlers persist them with no membership check of their own. This
    is the parametrisation that closes that: tasks, stickies, calendar
    events, poll votes, bazaar bids, zones, media bytes and every
    ``*_UPDATED`` / ``*_DELETED`` sibling are refused exactly like a post.
    """
    ctx = await _run(_writer_step(), event_type, payload)
    assert ctx.drop_reason == REFUSED


@pytest.mark.parametrize("role", ["member", "moderator", "admin"])
async def test_space_writer_admits_every_writer_seat(role):
    """A ``moderator`` seat (v_41) writes like a member — the gate must not
    drop a moderator household's posts as follower writes."""
    ctx = await _run(
        _writer_step(seats=[_FakeSeat(role)]),
        FederationEventType.SPACE_POST_CREATED,
        {"author": "u-x", "content": "hi"},
    )
    assert ctx.early_response is None


async def test_space_writer_refuses_a_spoofed_author():
    """The decision is keyed on the SIGNED ``from_instance``, never on the
    payload's author field, which the sender writes.

    The first cut of this gate looked the author up as a seat and passed
    when it found none — so ``author="anybody"`` walked straight through.
    A household is a Follower or it is not; who it claims to be writing as
    changes nothing.
    """
    ctx = await _run(
        _writer_step(),
        FederationEventType.SPACE_POST_CREATED,
        {"author": "u-nobody-has-ever-heard-of", "content": "hi"},
    )
    assert ctx.drop_reason == REFUSED


async def test_space_writer_refuses_an_unresolvable_space():
    """No routing ``space_id`` and none in the payload → refuse.

    Every writer we ship sets the routing ``space_id``
    (``broadcast_to_space_members`` passes it per peer) or carries it in
    the payload, so an envelope with neither is a sender that removed it.
    Passing it would be the C3 hole: a handler that keys on a row id alone
    (a comment, an RSVP, a calendar delete) would then apply the write to
    whatever space that row lives in.
    """
    ctx = InboundContext()
    ctx.event = _event(
        FederationEventType.SPACE_COMMENT_CREATED,
        {"author": "u-follower", "post_id": "p1"},
    )
    await _writer_step()(ctx)
    assert ctx.drop_reason == REFUSED


async def test_space_writer_reads_the_space_id_out_of_the_payload():
    """Mesh-routed envelopes carry no plaintext routing ``space_id`` (the
    relay must not learn which space), so the payload's copy is the one
    the gate reads there."""
    ctx = InboundContext()
    ctx.event = _event(
        FederationEventType.SPACE_POST_CREATED,
        {"space_id": "sp-1", "author": "u-follower"},
    )
    await _writer_step()(ctx)
    assert ctx.drop_reason == REFUSED


async def test_space_writer_refuses_a_household_with_only_tombstoned_seats():
    """A kicked household must not read like a household we never met.

    ``get`` / ``list_for_space`` filter tombstones, so a removed follower
    used to read as "no row" — and "no row" is the one answer this gate is
    lenient about. The gate reads tombstones deliberately.
    """
    ctx = await _run(
        _writer_step(seats=[_FakeSeat("member", tombstoned=True)]),
        FederationEventType.SPACE_POST_CREATED,
        {"author": "u-follower"},
    )
    assert ctx.drop_reason == REFUSED


async def test_space_writer_passes_a_household_holding_one_live_member():
    """The unit is the HOUSEHOLD: a mixed household (a Follower seat and a
    real member seat) may write, because a real member of it may."""
    ctx = await _run(
        _writer_step(
            seats=[
                _FakeSeat("subscriber", user_id="u-follower"),
                _FakeSeat("member", user_id="u-real"),
            ]
        ),
        FederationEventType.SPACE_POST_CREATED,
        {"author": "u-follower"},
    )
    assert ctx.early_response is None


async def test_space_writer_passes_an_admin_seat():
    ctx = await _run(
        _writer_step(seats=[_FakeSeat("admin")]),
        FederationEventType.SPACE_TASK_CREATED,
        {"id": "t1"},
    )
    assert ctx.early_response is None


async def test_space_writer_refuses_a_household_we_hold_no_row_for():
    """No seat at all is no writer — the old roster-convergence leniency is
    gone. Every content handler binds the named author to a live seat of
    the sender, so a seatless household could not author a row anyway; the
    leniency only still let through the writes that name nobody (media
    bytes)."""
    ctx = await _run(
        _writer_step(seats=[]),
        FederationEventType.SPACE_POST_CREATED,
        {"author": "u-follower"},
    )
    assert ctx.drop_reason == REFUSED


async def test_space_writer_refuses_a_seatless_media_blob():
    ctx = await _run(
        _writer_step(seats=[]),
        FederationEventType.SPACE_MEDIA_BLOB,
        {"filename": "x.webp"},
    )
    assert ctx.drop_reason == REFUSED


async def test_space_writer_passes_the_host_without_a_mirrored_seat():
    """The host is the roster authority; a member stub written before roster
    mirroring can hold no row for it. Its content is still author-bound by
    the handlers."""
    ctx = await _run(
        _writer_step(owner="peer-x", seats=[]),
        FederationEventType.SPACE_POST_CREATED,
        {"author": "u-host"},
    )
    assert ctx.early_response is None


async def test_space_writer_refuses_when_the_host_lookup_fails():
    class _Boom:
        async def get(self, space_id):
            raise RuntimeError("db down")

    step = make_check_space_writer(
        space_repo=_Boom(),
        remote_member_repo=_FakeRemoteMemberRepo({("sp-1", "peer-x"): []}),
    )
    ctx = await _run(step, FederationEventType.SPACE_POST_CREATED, {"author": "u"})
    assert ctx.drop_reason == REFUSED


async def test_space_writer_enforces_on_a_household_that_does_not_host():
    """Space content fans out peer-to-peer from the ORIGINATING household
    (``broadcast_to_space_members``), so a member household receives a
    Follower's writes directly and is a first-class enforcement point. The
    first cut only enforced on the host, which the follower could simply
    route around — it learns every member household's instance id from the
    roster snapshot in its own redeem ACK.
    """
    ctx = await _run(
        _writer_step(owner="some-other-host"),
        FederationEventType.SPACE_POST_CREATED,
        {"author": "u-follower"},
    )
    assert ctx.drop_reason == REFUSED


async def test_space_writer_allows_a_comment_only_with_the_opt_in():
    """``allow_subscriber_comment`` is the one opt-in, and it is the same
    admin toggle that governs a LOCAL subscriber."""
    blocked = await _run(
        _writer_step(allow_comment=False),
        FederationEventType.SPACE_COMMENT_CREATED,
        {"author": "u-follower", "content": "nice"},
    )
    assert blocked.drop_reason == REFUSED

    allowed = await _run(
        _writer_step(allow_comment=True),
        FederationEventType.SPACE_COMMENT_CREATED,
        {"author": "u-follower", "content": "nice"},
    )
    assert allowed.early_response is None


_OWN_COMMENT = {
    "id": "c-1",
    "comment_id": "c-1",
    "post_id": "p1",
    "author": "u-follower",
}


async def test_a_follower_edits_its_comment_only_with_the_opt_in():
    """S2 (#1375 review): a follower's own comment edit follows the comment
    switch exactly like its create, on the direct path as on the GFS path —
    refused with the switch off, allowed with it on (the handler still
    checks the comment is the sender household's own)."""
    event_type = FederationEventType.SPACE_COMMENT_UPDATED
    blocked = await _run(_writer_step(allow_comment=False), event_type, _OWN_COMMENT)
    assert blocked.drop_reason == REFUSED
    allowed = await _run(_writer_step(allow_comment=True), event_type, _OWN_COMMENT)
    assert allowed.early_response is None


@pytest.mark.parametrize("allow_comment", [False, True])
@pytest.mark.parametrize("allow_react", [False, True])
async def test_a_followers_own_comment_delete_follows_the_comment_switch(
    allow_comment, allow_react
):
    """Owner 2026-11-28 (replacing F6): "If comments get disabled for
    followers, they also can't remove it anymore." The gate admits a
    follower's own delete only while the comment switch is on, and binds the
    named author to a live follower seat of the sender; the handler checks
    the stored comment is that author's (authorship proof)."""
    got = await _run(
        _writer_step(allow_comment=allow_comment, allow_react=allow_react),
        FederationEventType.SPACE_COMMENT_DELETED,
        _OWN_COMMENT,
    )
    if allow_comment:
        assert got.early_response is None
    else:
        assert got.drop_reason == REFUSED
    spoof = await _run(
        _writer_step(allow_comment=allow_comment, allow_react=allow_react),
        FederationEventType.SPACE_COMMENT_DELETED,
        {**_OWN_COMMENT, "author": "u-somebody-else"},
    )
    assert spoof.drop_reason == REFUSED


async def test_space_writer_binds_the_comment_opt_in_to_a_real_seat():
    """Even under the opt-in the author must name a LIVE ``subscriber``
    seat of that same household — otherwise the exception would be the
    author-spoof hole again, wearing a feature flag."""
    ctx = await _run(
        _writer_step(allow_comment=True),
        FederationEventType.SPACE_COMMENT_CREATED,
        {"author": "u-somebody-else", "content": "nice"},
    )
    assert ctx.drop_reason == REFUSED


_REACTION = {"user_id": "u-follower", "post_id": "p1", "emoji": "👍", "action": "add"}


async def test_space_writer_allows_a_follower_reaction_only_with_the_opt_in():
    """v_93 — ``allow_subscriber_react`` is the second opt-in: a follower-only
    household's ``SPACE_POST_REACTION`` passes only while the space lets
    followers react, and only for a reactor that IS a live follower seat of
    that household. The comment opt-in never covers it."""
    FET = FederationEventType
    blocked = await _run(_writer_step(), FET.SPACE_POST_REACTION, _REACTION)
    assert blocked.drop_reason == REFUSED
    comment_only = await _run(
        _writer_step(allow_comment=True), FET.SPACE_POST_REACTION, _REACTION
    )
    assert comment_only.drop_reason == REFUSED
    allowed = await _run(
        _writer_step(allow_react=True), FET.SPACE_POST_REACTION, _REACTION
    )
    assert allowed.early_response is None
    spoof = await _run(
        _writer_step(allow_react=True),
        FET.SPACE_POST_REACTION,
        {**_REACTION, "user_id": "u-somebody-else"},
    )
    assert spoof.drop_reason == REFUSED
    # The react opt-in never lets a follower comment.
    comment = await _run(
        _writer_step(allow_react=True),
        FET.SPACE_COMMENT_CREATED,
        {"author": "u-follower", "content": "nice"},
    )
    assert comment.drop_reason == REFUSED


async def test_space_writer_never_extends_the_comment_opt_in_to_a_post():
    """The opt-in is per action: a space that lets followers comment still
    never lets them post."""
    ctx = await _run(
        _writer_step(allow_comment=True),
        FederationEventType.SPACE_POST_CREATED,
        {"author": "u-follower"},
    )
    assert ctx.drop_reason == REFUSED


async def test_space_writer_refuses_a_comment_opt_in_on_an_unknown_space():
    """The exception needs the space's features to exist. A space we hold
    no row for cannot have opted in, so the refusal stands."""
    step = make_check_space_writer(
        space_repo=_FakeSpaceRepo({}),
        remote_member_repo=_FakeRemoteMemberRepo(
            {("sp-1", "peer-x"): [_FakeSeat("subscriber")]}
        ),
    )
    ctx = await _run(
        step,
        FederationEventType.SPACE_COMMENT_CREATED,
        {"author": "u-follower"},
    )
    assert ctx.drop_reason == REFUSED


async def test_space_writer_skips_reader_event_types():
    """A Follower is a real participant: roster, sync, key-exchange and
    report traffic passes untouched."""
    for event_type in (
        FederationEventType.SPACE_MEMBER_JOINED,
        FederationEventType.SPACE_REPORT,
        FederationEventType.SPACE_SYNC_BEGIN,
        FederationEventType.SPACE_KEY_EXCHANGE,
        FederationEventType.SPACE_INSTANCE_LEFT,
    ):
        ctx = await _run(_writer_step(), event_type, {"author": "u-follower"})
        assert ctx.early_response is None, event_type


async def test_space_writer_refuses_an_authorless_comment_under_the_opt_in():
    """No author field, nothing to bind the opt-in to — refuse."""
    ctx = await _run(
        _writer_step(allow_comment=True),
        FederationEventType.SPACE_COMMENT_CREATED,
        {"content": "nice"},
    )
    assert ctx.drop_reason == REFUSED


async def test_space_writer_keeps_the_refusal_when_the_features_read_fails():
    """The inverse of the seat lookup's fail-soft: the opt-in is an
    exception to a "no", so an unreadable flag leaves the "no"."""

    class _Exploding:
        async def get(self, *a, **kw):
            raise RuntimeError("db is having a day")

    step = make_check_space_writer(
        space_repo=_Exploding(),
        remote_member_repo=_FakeRemoteMemberRepo(
            {("sp-1", "peer-x"): [_FakeSeat("subscriber")]}
        ),
    )
    ctx = await _run(
        step,
        FederationEventType.SPACE_COMMENT_CREATED,
        {"author": "u-follower"},
    )
    assert ctx.drop_reason == REFUSED


async def test_post_decrypt_gates_treat_a_raising_step_as_a_refusal():
    """A step that rejects by raising ``ValueError`` must read as "drop" at
    the mesh seam, not escape into the unwrap."""

    async def _ban(ctx):
        raise ValueError("Instance 'peer-x' is banned from space 'sp-1'")

    allowed = await run_post_decrypt_gates(InboundContext(), steps=[_ban])
    assert allowed is False


async def test_post_decrypt_gates_stop_at_the_first_early_response():
    """A step that sets ``early_response`` (the writer gate's refusal)
    short-circuits the rest, exactly as the pipeline runner does."""
    calls: list[str] = []

    async def _refuse(ctx):
        calls.append("refuse")
        ctx.early_response = {"status": "ok", "dropped": "subscriber-write"}

    async def _never(ctx):  # pragma: no cover — must not run
        calls.append("never")

    allowed = await run_post_decrypt_gates(
        InboundContext(),
        steps=[_refuse, _never],
    )
    assert allowed is False
    assert calls == ["refuse"]


async def test_post_decrypt_gates_pass_an_event_no_step_objects_to():
    calls: list[str] = []

    async def _ok(ctx):
        calls.append("ran")

    allowed = await run_post_decrypt_gates(InboundContext(), steps=[_ok, _ok])
    assert allowed is True
    assert calls == ["ran", "ran"]


async def test_space_writer_fails_soft_on_a_seat_lookup_error():
    """A transient DB hiccup must not start dropping legitimate space
    content — the seat is durable, so the next envelope is gated again.
    The lookup RETURNING nothing is a different thing entirely and is
    never a pass for a household that has rows."""

    class _Exploding:
        async def list_for_instance(self, *a, **kw):
            raise RuntimeError("db is having a day")

    step = make_check_space_writer(
        space_repo=_FakeSpaceRepo({}),
        remote_member_repo=_Exploding(),
    )
    ctx = await _run(
        step,
        FederationEventType.SPACE_POST_CREATED,
        {"author": "u-follower"},
    )
    assert ctx.early_response is None


# ─── Relay-carried envelopes: the wider skew window (§D2b) ───────────────


async def test_timestamp_step_keeps_the_300s_window_on_a_live_wire():
    step = make_check_timestamp()
    stale = datetime.now(UTC) - timedelta(seconds=400)
    ctx = InboundContext(envelope=_minimal_envelope(timestamp=stale.isoformat()))
    with pytest.raises(ValueError, match="Timestamp skew too large"):
        await step(ctx)


async def test_timestamp_step_accepts_a_20h_old_relay_queued_envelope():
    """The relay holds an envelope for a sleeping household for up to its
    TTL and answers ``202`` to the sender either way — so the sender never
    used the outbox. Judging the drained bytes against the live-wire
    window loses the event outright."""
    step = make_check_timestamp()
    queued = datetime.now(UTC) - timedelta(hours=20)
    ctx = InboundContext(
        envelope=_minimal_envelope(timestamp=queued.isoformat()),
        transport=TRANSPORT_GFS_RELAY,
    )
    await step(ctx)


async def test_the_relay_window_still_has_an_upper_bound():
    step = make_check_timestamp()
    ancient = datetime.now(UTC) - timedelta(hours=30)
    ctx = InboundContext(
        envelope=_minimal_envelope(timestamp=ancient.isoformat()),
        transport=TRANSPORT_GFS_RELAY,
    )
    with pytest.raises(ValueError, match="Timestamp skew too large"):
        await step(ctx)


def test_the_relay_ttl_constant_matches_the_connection_servers():
    from socialhome.global_server.envelope_relay import ENVELOPE_QUEUE_TTL_SECONDS

    assert RELAY_QUEUE_TTL_SECONDS == ENVELOPE_QUEUE_TTL_SECONDS


def test_replay_retention_covers_the_whole_relay_skew_window():
    """The invariant that pays for the wider window.

    A timestamp window is only as safe as the replay memory behind it: if
    the durable ``federation_replay_cache`` forgot a ``msg_id`` while the
    timestamp step would still accept it, a captured relay envelope could
    be replayed into the gap. Shrinking ``REPLAY_CACHE_WINDOW`` back to
    24 h fails here.
    """
    assert REPLAY_CACHE_WINDOW.total_seconds() > RELAY_TIMESTAMP_SKEW_SECONDS, (
        "replay retention must outlast the relay timestamp window"
    )


def test_a_relay_envelope_replayed_10h_later_is_still_remembered():
    """The in-memory cache (sized by the same window) rejects it."""
    cache = ReplayCache(window=REPLAY_CACHE_WINDOW)
    t0 = datetime.now(UTC) - timedelta(hours=20)
    assert cache.seen("relayed-msg", from_instance="b", now=t0) is False
    later = t0 + timedelta(hours=10)
    assert cache.seen("relayed-msg", from_instance="b", now=later) is True


# ─── The mesh path runs the same gates the pipeline does ─────────────


def test_the_deprovisioned_author_gate_is_one_of_the_shared_post_decrypt_gates():
    """``make_check_deprovisioned_author``'s own docstring names mesh
    envelopes as its reason to exist, but it was appended to the pipeline
    step list directly — so a ``SPACE_ROUTED`` unwrap, which composes
    ``post_decrypt_gate_steps`` instead of running the pipeline, skipped
    it. Both paths now get it from the same place."""
    svc = FederationService.__new__(FederationService)
    svc._federation_repo = object()
    svc._user_repo = object()
    svc._space_repo = None
    svc._space_remote_member_repo = None
    names = [getattr(s, "__name__", "") for s in svc.post_decrypt_gate_steps()]
    assert "check_deprovisioned_author" in names


async def test_space_writer_holds_a_seatless_write_when_a_buffer_is_wired():
    """A household we hold no row for may have joined before its seat's
    gossip reached us: its write is held (replayed when the seat lands),
    not dropped — but only while the buffer takes it."""
    from socialhome.federation.pending_seat_buffer import PendingSeatBuffer

    buf = PendingSeatBuffer(max_entries=1)
    step = make_check_space_writer(
        space_repo=_FakeSpaceRepo({"sp-1": _FakeSpace(OWN)}),
        remote_member_repo=_FakeRemoteMemberRepo({("sp-1", "peer-x"): []}),
        pending=buf,
    )
    held = await _run(step, FederationEventType.SPACE_POST_CREATED, {"author": "u"})
    assert held.drop_reason == "awaiting-seat"
    assert len(buf) == 1
    full = await _run(step, FederationEventType.SPACE_POST_CREATED, {"author": "u"})
    assert full.drop_reason == REFUSED
    blob = await _run(step, FederationEventType.SPACE_MEDIA_BLOB, {"filename": "f"})
    assert blob.drop_reason == REFUSED


# ─── Step 12a: check_space_archived (an archived space is read-only) ─────


class _ArchiveSpaceRepo:
    def __init__(self, space=None, *, raises: bool = False) -> None:
        self._space = space
        self._raises = raises

    async def get(self, space_id):
        if self._raises:
            raise RuntimeError("db down")
        return self._space


def _archived_space(*, archived=True, reason=None, dissolved=False):
    return Space(
        id="sp-1",
        name="S",
        owner_instance_id="host-1",
        owner_username="anna",
        identity_public_key="00" * 32,
        config_sequence=0,
        features=SpaceFeatures(),
        space_type=SpaceType.PRIVATE,
        join_mode=JoinMode.INVITE_ONLY,
        archived=archived,
        archived_reason=reason,
        dissolved=dissolved,
    )


def _archived_ctx(event_type=FederationEventType.SPACE_POST_CREATED, **kw):
    ctx = InboundContext()
    ctx.event = FederationEvent(
        msg_id="m1",
        event_type=event_type,
        from_instance=kw.get("sender", "peer-1"),
        to_instance="us",
        timestamp="2026-01-01T00:00:00+00:00",
        payload=kw.get("payload", {}),
        space_id=kw.get("space_id", "sp-1"),
    )
    return ctx


async def test_archived_gate_refuses_a_write_into_an_archived_space():
    step = make_check_space_archived(space_repo=_ArchiveSpaceRepo(_archived_space()))
    ctx = _archived_ctx()
    await step(ctx)
    assert ctx.drop_reason == "archived-space"
    assert ctx.early_response == {"status": "ok"}


async def test_archived_gate_reads_the_payload_space_id_when_unrouted():
    step = make_check_space_archived(space_repo=_ArchiveSpaceRepo(_archived_space()))
    ctx = _archived_ctx(space_id=None, payload={"space_id": "sp-1"})
    await step(ctx)
    assert ctx.early_response is not None


async def test_archived_gate_ignores_non_write_types():
    step = make_check_space_archived(space_repo=_ArchiveSpaceRepo(_archived_space()))
    ctx = _archived_ctx(FederationEventType.SPACE_CONFIG_CHANGED)
    await step(ctx)
    assert ctx.early_response is None


async def test_archived_gate_passes_a_live_or_unknown_space():
    for repo in (
        _ArchiveSpaceRepo(_archived_space(archived=False)),
        _ArchiveSpaceRepo(),
    ):
        ctx = _archived_ctx()
        await make_check_space_archived(space_repo=repo)(ctx)
        assert ctx.early_response is None


async def test_archived_gate_leaves_an_unattributable_write_to_the_writer_step():
    step = make_check_space_archived(space_repo=_ArchiveSpaceRepo(_archived_space()))
    ctx = _archived_ctx(space_id=None)
    await step(ctx)
    assert ctx.early_response is None


async def test_archived_gate_fails_soft_on_a_lookup_error(caplog):
    step = make_check_space_archived(space_repo=_ArchiveSpaceRepo(raises=True))
    ctx = _archived_ctx()
    with caplog.at_level("WARNING"):
        await step(ctx)
    assert ctx.early_response is None
    assert "archived-space lookup failed" in caplog.text


async def test_archived_gate_ignores_a_missing_event():
    step = make_check_space_archived(space_repo=_ArchiveSpaceRepo(_archived_space()))
    ctx = InboundContext()
    await step(ctx)
    assert ctx.early_response is None


# ─── An approved trust-relay pair confirms on the requester's first word ──


class _KeyedStatusInstance(_StatusInstance):
    def __init__(self, status, *, identity_pk: str = "aa" * 32):
        super().__init__(status)
        self.remote_identity_pk = identity_pk


async def test_relay_approval_step_confirms_on_the_requesters_first_envelope():
    seen: list[str] = []

    async def _confirm(iid: str, _inbox: str = "") -> None:
        seen.append(iid)

    step = make_confirm_relay_approval(on_contact=_confirm)
    await step(
        InboundContext(
            envelope=_minimal_envelope(
                event_type=FederationEventType.INSTANCE_CAPABILITIES_UPDATED.value
            ),
            instance=_KeyedStatusInstance(PairingStatus.PENDING_SENT),
        )
    )
    assert seen == ["remote-iid"]


@pytest.mark.parametrize(
    "status",
    [
        PairingStatus.CONFIRMED,
        # A pairing code (QR) half-pair: only our own verification step
        # confirms it — never anything the pending peer sends.
        PairingStatus.PENDING_RECEIVED,
    ],
)
async def test_relay_approval_step_ignores_every_other_row(status):
    seen: list[str] = []

    async def _confirm(iid: str, _inbox: str = "") -> None:
        seen.append(iid)

    step = make_confirm_relay_approval(on_contact=_confirm)
    await step(
        InboundContext(
            envelope=_minimal_envelope(),
            instance=_KeyedStatusInstance(status),
        )
    )
    assert seen == []


async def test_relay_approval_step_never_rejects_the_envelope():
    """Fail-soft: a promotion that blows up leaves the envelope alone."""

    async def _boom(iid: str, _inbox: str = "") -> None:
        raise RuntimeError("db down")

    step = make_confirm_relay_approval(on_contact=_boom)
    ctx = InboundContext(
        envelope=_minimal_envelope(),
        instance=_KeyedStatusInstance(PairingStatus.PENDING_SENT),
    )
    await step(ctx)
    assert ctx.early_response is None


class _StagedApproval(_KeyedStatusInstance):
    """An approval kept beside a space seat (``_InboxInstance.staged``)."""

    staged = True


class _StagedHalf:
    """What ``_lookup_inbox`` resolves a staged half to."""

    staged = True

    def __init__(self, kind) -> None:
        self.pending_kind = kind


async def _staged_gate(kind, event_type) -> None:
    await make_check_staged_half()(
        InboundContext(
            envelope=_minimal_envelope(event_type=event_type.value),
            inbox_id="pair-inbox",
            instance=_StagedHalf(kind),
        )
    )


@pytest.mark.parametrize(
    "event_type",
    [
        FederationEventType.INSTANCE_CAPABILITIES_UPDATED,
        FederationEventType.SPACE_POST_CREATED,
        FederationEventType.PAIRING_ABORT,
    ],
)
async def test_a_staged_approval_takes_the_requesters_envelope(event_type):
    await _staged_gate("approval", event_type)


@pytest.mark.parametrize(
    "event_type",
    [
        FederationEventType.SPACE_POST_CREATED,
        FederationEventType.INSTANCE_CAPABILITIES_UPDATED,
        FederationEventType.UNPAIR,
        FederationEventType.PAIRING_ABORT,
        FederationEventType.PAIRING_CONFIRM,
        FederationEventType.PAIRING_INTRO_AUTO,
    ],
)
async def test_a_staged_pairing_code_takes_nothing(event_type):
    """Nobody verified the code yet, and the household's row says
    "confirmed" (its seat): nothing under the code's keys is read — its
    cancel arrives as the seat's own traffic instead."""
    with pytest.raises(ValueError, match="No instance found"):
        await _staged_gate("code", event_type)


@pytest.mark.parametrize("kind", ["request", None, "something-new"])
async def test_any_other_staged_half_takes_nothing(kind):
    """Fail closed for a kind this gate does not know."""
    with pytest.raises(ValueError, match="No instance found"):
        await _staged_gate(kind, FederationEventType.PAIRING_ABORT)


async def test_the_staged_gate_leaves_every_row_alone():
    for status in PairingStatus:
        await make_check_staged_half()(
            InboundContext(
                envelope=_minimal_envelope(),
                instance=_KeyedStatusInstance(status),
            )
        )


async def test_the_staged_gate_runs_before_any_crypto():
    steps = FederationService._common_pipeline_steps(
        _StubPipelineOwner(),  # type: ignore[arg-type]
        lookup_step=_noop_step,
    )
    names = [getattr(s, "__name__", "") for s in steps]
    assert names.index("check_staged_half") < names.index("verify_signature")
    assert names.index("check_staged_half") < names.index("decrypt_and_parse")


async def test_a_staged_approval_that_confirms_lets_the_envelope_through():
    async def _confirm(iid: str, _inbox: str = "") -> bool:
        return True

    step = make_confirm_relay_approval(on_contact=_confirm)
    ctx = InboundContext(
        envelope=_minimal_envelope(),
        instance=_StagedApproval(PairingStatus.PENDING_SENT),
    )
    await step(ctx)
    assert ctx.early_response is None


async def test_a_staged_approval_that_does_not_confirm_refuses_the_envelope():
    """Fail closed. The row for this household is still its space seat, so
    a handler would take the sender for a confirmed household and its
    envelope — sealed under keys of a pairing that did not happen — for
    trusted. It is refused like an unknown inbox; the sender retries."""

    async def _refuse(iid: str, _inbox: str = "") -> bool:
        return False

    step = make_confirm_relay_approval(on_contact=_refuse)
    ctx = InboundContext(
        envelope=_minimal_envelope(),
        inbox_id="appr-inbox",
        instance=_StagedApproval(PairingStatus.PENDING_SENT),
    )
    with pytest.raises(ValueError, match="No instance found"):
        await step(ctx)


async def test_a_staged_approval_whose_promotion_fails_refuses_the_envelope():
    async def _boom(iid: str, _inbox: str = "") -> bool:
        raise RuntimeError("db down")

    step = make_confirm_relay_approval(on_contact=_boom)
    ctx = InboundContext(
        envelope=_minimal_envelope(),
        inbox_id="appr-inbox",
        instance=_StagedApproval(PairingStatus.PENDING_SENT),
    )
    with pytest.raises(ValueError, match="No instance found"):
        await step(ctx)


async def test_a_row_approval_that_does_not_confirm_still_proceeds():
    """Unchanged for an approval stored in the row (no seat): the row
    itself says ``pending_sent`` to every handler."""

    async def _refuse(iid: str, _inbox: str = "") -> bool:
        return False

    step = make_confirm_relay_approval(on_contact=_refuse)
    ctx = InboundContext(
        envelope=_minimal_envelope(),
        instance=_KeyedStatusInstance(PairingStatus.PENDING_SENT),
    )
    await step(ctx)
    assert ctx.early_response is None


async def test_relay_approval_step_runs_after_decrypt_and_before_dispatch():
    """Mutation guard: only an envelope that verified AND decrypted under
    the session key may confirm an approval."""
    steps = FederationService._common_pipeline_steps(
        _StubPipelineOwner(),  # type: ignore[arg-type]
        lookup_step=_noop_step,
    )
    names = [getattr(s, "__name__", "") for s in steps]
    assert names.index("verify_signature") < names.index("confirm_relay_approval")
    assert names.index("decrypt_and_parse") < names.index("confirm_relay_approval")


# ─── Event-type gate (binary media route) ────────────────────────────────


async def test_check_event_types_passes_an_allowed_type():
    step = make_check_event_types(
        frozenset({FederationEventType.DM_MEDIA_BLOB}),
    )
    ctx = InboundContext(envelope=_minimal_envelope(event_type="dm_media_blob"))
    await step(ctx)
    assert ctx.early_response is None


async def test_check_event_types_refuses_any_other_type():
    step = make_check_event_types(
        frozenset({FederationEventType.DM_MEDIA_BLOB}),
    )
    ctx = InboundContext(envelope=_minimal_envelope(event_type="dm_message"))
    with pytest.raises(ValueError, match="Event type not allowed"):
        await step(ctx)


# ─── v_91: multi-recipient mailbox frames ────────────────────────────────


_SELF = "self-iid"


def _multi_ctx(
    *,
    transport=TRANSPORT_GFS_MAILBOX,
    multi: bool = True,
    audience=(_SELF, "other-iid"),
    **env,
):
    ctx = InboundContext(
        envelope=_minimal_envelope(
            **{
                "to_instance": multi_to_instance(audience),
                "space_id": "sp-1",
                **env,
            }
        ),
        transport=transport,
    )
    ctx.multi_frame = multi
    return ctx


def _multi_step():
    return make_check_multi_recipient(own_instance_id=_SELF)


async def test_multi_recipient_step_takes_a_matching_multi_frame():
    await _multi_step()(_multi_ctx())


async def test_a_star_envelope_without_a_multi_context_is_refused():
    """``to_instance`` starting with ``"*"`` only ever arrives inside a multi
    frame — on any other path (RTC, HTTPS, an ordinary relay/mailbox frame)
    it is refused, whatever follows the star."""
    step = _multi_step()
    for transport in ("", TRANSPORT_GFS_RELAY, TRANSPORT_GFS_MAILBOX):
        with pytest.raises(ValueError, match="multi-recipient"):
            await step(_multi_ctx(transport=transport, multi=False))
        for to in (MULTI_TO_INSTANCE, "*x", "*:"):
            with pytest.raises(ValueError, match="multi-recipient"):
                await step(
                    InboundContext(
                        envelope=_minimal_envelope(to_instance=to),
                        transport=transport,
                    )
                )
    # An ordinary addressed envelope passes untouched.
    await step(InboundContext(envelope=_minimal_envelope()))


@pytest.mark.parametrize(
    "ctx_kwargs",
    [
        {"transport": TRANSPORT_GFS_RELAY},
        {"transport": ""},
        {"to_instance": "self-iid"},
        {"to_instance": MULTI_TO_INSTANCE},
        {"space_id": ""},
        {"space_id": None},
        {"space_id": 5},
    ],
)
async def test_a_multi_frame_must_be_a_mailbox_star_envelope_naming_a_space(
    ctx_kwargs,
):
    with pytest.raises(ValueError):
        await _multi_step()(_multi_ctx(**ctx_kwargs))


async def test_a_multi_frame_re_pushed_to_a_household_it_does_not_list_is_refused():
    """A recipient re-pushing a captured frame to a mailbox the sender left
    out: our tag is not in the signed audience."""
    with pytest.raises(ValueError, match="not addressed to us"):
        await _multi_step()(_multi_ctx(audience=("member-1", "member-2")))
    # Listed: taken.
    await _multi_step()(_multi_ctx(audience=("member-1", _SELF)))


@pytest.mark.parametrize("to", ["*:", "*:short", "*:" + "!" * 11, "*:A"])
async def test_a_multi_frame_with_a_malformed_audience_is_refused(to):
    with pytest.raises(ValueError, match="not addressed to us"):
        await _multi_step()(_multi_ctx(to_instance=to))


@pytest.mark.parametrize(
    "event_type",
    [
        FederationEventType.SPACE_MEMBER_CARD.value,
        FederationEventType.SPACE_MAILBOX_DIRECTORY.value,
        FederationEventType.SPACE_KEY_EXCHANGE_REKEY.value,
        FederationEventType.SPACE_ROUTED.value,
        FederationEventType.DM_MESSAGE.value,
        "not-a-type",
    ],
)
async def test_a_multi_frame_of_an_excluded_type_is_refused(event_type):
    with pytest.raises(ValueError, match="multi-recipient"):
        await _multi_step()(_multi_ctx(event_type=event_type))


async def test_decrypt_and_parse_takes_a_multi_frame_s_payload_as_is():
    """A multi frame's payload rides inside the body sealed under K, so it
    is taken as-is — never under the pair's session key (the sender row may
    have none we share)."""

    class _NoSessionKey:
        def decrypt(self, *_a, **_kw):
            raise AssertionError("the session key must not be used")

    step = make_decrypt_and_parse(
        key_manager=_NoSessionKey(),
        encoder=FederationEncoder(b"\x02" * 32),
        loads=_loads,
    )
    ctx = _multi_ctx(encrypted_payload='{"x": 1}')
    ctx.instance = SimpleNamespace(key_remote_to_self="unused")
    await step(ctx)
    assert ctx.event is not None and ctx.event.payload == {"x": 1}
    assert ctx.event.space_id == "sp-1"
    with pytest.raises(ValueError, match="not a JSON string"):
        await step(_multi_ctx(encrypted_payload={"x": 1}))


async def test_an_unencrypted_payload_is_refused_outside_a_multi_frame():
    """Only the multi mailbox path takes a payload as-is: the same plaintext
    on any other envelope must open under the pair's session key, and does
    not."""

    class _SessionKey:
        def decrypt(self, *_a, **_kw):
            return b"\x01" * 32

    step = make_decrypt_and_parse(
        key_manager=_SessionKey(),
        encoder=FederationEncoder(b"\x02" * 32),
        loads=_loads,
    )
    ctx = _multi_ctx(encrypted_payload='{"x": 1}', multi=False)
    ctx.instance = SimpleNamespace(key_remote_to_self="wrapped")
    with pytest.raises(ValueError, match="Failed to decrypt payload"):
        await step(ctx)


async def test_a_multi_payload_naming_another_space_is_refused():
    """The payload of a multi frame names the envelope's space, or none — a
    payload pointing at another space is refused after decrypt."""
    step = make_decrypt_and_parse(
        key_manager=None,
        encoder=FederationEncoder(b"\x02" * 32),
        loads=_loads,
    )
    for payload, ok in (
        ('{"space_id": "sp-1", "x": 1}', True),
        ('{"x": 1}', True),
        ('{"space_id": "sp-other"}', False),
    ):
        ctx = _multi_ctx(encrypted_payload=payload)
        if ok:
            await step(ctx)
            assert ctx.event is not None
        else:
            with pytest.raises(ValueError, match="another space"):
                await step(ctx)


async def test_a_seed_share_inside_a_multi_frame_is_refused():
    """The signing seed is for ONE admin household: a multi frame (whose body
    every listed household can read) carrying it is refused before any
    decrypt."""
    with pytest.raises(ValueError, match="never rides a multi-recipient frame"):
        await _multi_step()(
            _multi_ctx(event_type=FederationEventType.SPACE_ADMIN_KEY_SHARE.value)
        )


# ── A seat with a pending pairing beside it ───────────────────────────────


class _SeatRow:
    """A seat as ``make_lookup_instance_by_id`` wraps it."""

    source = InstanceSource.SPACE_SESSION
    status = PairingStatus.CONFIRMED
    from_instance = "remote-iid"
    key_remote_to_self = "seat-key"
    gfs_relay = False


class _ApprovedHalf:
    staged = True
    pending_kind = "approval"
    source = InstanceSource.MANUAL
    status = PairingStatus.PENDING_SENT
    from_instance = "remote-iid"
    key_remote_to_self = "pair-key"

    def __init__(self, *, gfs_relay: bool = True) -> None:
        self.gfs_relay = gfs_relay


def _seat_ctx(event_type, *, alt=None, transport: str = "") -> InboundContext:
    return InboundContext(
        envelope={
            **_minimal_envelope(event_type=event_type.value),
            "encrypted_payload": "ct",
        },
        instance=_SeatRow(),
        staged_alt=alt,
        transport=transport,
    )


async def test_a_seat_may_abort_only_while_a_pairing_code_waits_beside_it():
    asked: list[str] = []

    def _has_code(instance_id: str) -> bool:
        asked.append(instance_id)
        return instance_id == "remote-iid"

    ctx = _seat_ctx(FederationEventType.PAIRING_ABORT)
    await make_check_peer_class(may_abort=_has_code)(ctx)
    # Still the seat: its keys, its route — the handler binds the token.
    assert isinstance(ctx.instance, _SeatRow) and asked == ["remote-iid"]

    with pytest.raises(ValueError, match="not permitted from a space-scoped peer"):
        await make_check_peer_class(may_abort=lambda _i: False)(
            _seat_ctx(FederationEventType.PAIRING_ABORT)
        )
    with pytest.raises(ValueError, match="not permitted from a space-scoped peer"):
        await make_check_peer_class()(_seat_ctx(FederationEventType.PAIRING_ABORT))


@pytest.mark.parametrize(
    "event_type",
    [FederationEventType.UNPAIR, FederationEventType.DM_MESSAGE],
)
async def test_a_code_half_lets_a_seat_send_nothing_but_the_abort(event_type):
    with pytest.raises(ValueError, match="not permitted from a space-scoped peer"):
        await make_check_peer_class(may_abort=lambda _i: True)(_seat_ctx(event_type))


async def test_an_event_a_seat_may_not_send_is_the_approved_pairings():
    """On a transport that knows the sender only by its id, an event
    outside the space vocabulary from a seat with an APPROVED pairing
    beside it can only be that pairing's: it goes on under the half (whose
    keys and the confirm step decide)."""
    half = _ApprovedHalf()
    ctx = _seat_ctx(FederationEventType.DM_MESSAGE, alt=half)
    await make_check_peer_class()(ctx)
    assert ctx.instance is half and ctx.staged_alt is None


async def test_a_pairing_without_a_gfs_reach_is_not_read_off_the_relay():
    """Over the GFS relay the pairing must be a relay pairing — our half
    holds the opt-in only when its code had a GFS reach."""
    ctx = _seat_ctx(
        FederationEventType.DM_MESSAGE,
        alt=_ApprovedHalf(gfs_relay=False),
        transport=TRANSPORT_GFS_RELAY,
    )
    with pytest.raises(ValueError, match="GFS relay is not enabled"):
        await make_check_peer_class()(ctx)


class _KeyRing:
    def decrypt(self, key):
        return key


class _OneKeyEncoder:
    """Opens the payload only under ``pair-key``."""

    def decrypt_payload(self, payload, key):
        if key != "pair-key":
            raise ValueError("bad tag")
        return '{"hello": 1}'


async def test_a_payload_the_seat_keys_do_not_open_is_read_under_the_approved_half():
    """The scanner's first envelope after it confirmed a GFS-reach code:
    in the seat's vocabulary (its capabilities, a space post), through the
    relay, under the PAIRING's keys."""
    half = _ApprovedHalf()
    ctx = _seat_ctx(
        FederationEventType.INSTANCE_CAPABILITIES_UPDATED,
        alt=half,
        transport=TRANSPORT_GFS_RELAY,
    )
    step = make_decrypt_and_parse(
        key_manager=_KeyRing(), encoder=_OneKeyEncoder(), loads=nbjson.loads
    )
    await step(ctx)
    assert ctx.instance is half and ctx.event.payload == {"hello": 1}


async def test_a_payload_neither_key_opens_is_refused():
    class _NoKeyEncoder:
        def decrypt_payload(self, payload, key):
            raise ValueError("bad tag")

    ctx = _seat_ctx(FederationEventType.SPACE_POST_CREATED, alt=_ApprovedHalf())
    step = make_decrypt_and_parse(
        key_manager=_KeyRing(), encoder=_NoKeyEncoder(), loads=nbjson.loads
    )
    with pytest.raises(ValueError, match="Failed to decrypt payload"):
        await step(ctx)
    assert isinstance(ctx.instance, _SeatRow)


async def test_the_seats_own_traffic_stays_the_seats():
    """Opens under the seat's keys: the approved half is not consulted."""

    class _SeatKeyEncoder:
        def decrypt_payload(self, payload, key):
            assert key == "seat-key"
            return "{}"

    ctx = _seat_ctx(FederationEventType.SPACE_POST_CREATED, alt=_ApprovedHalf())
    await make_decrypt_and_parse(
        key_manager=_KeyRing(), encoder=_SeatKeyEncoder(), loads=nbjson.loads
    )(ctx)
    assert isinstance(ctx.instance, _SeatRow)


# ── What confirms a waiting pairing, and what ends it ─────────────────────


def _approval_ctx(event_type, *, staged: bool) -> InboundContext:
    inst = (_StagedApproval if staged else _KeyedStatusInstance)(
        PairingStatus.PENDING_SENT
    )
    inst.local_inbox_id = "appr-inbox"
    return InboundContext(
        envelope=_minimal_envelope(event_type=event_type.value),
        inbox_id="appr-inbox",
        instance=inst,
    )


@pytest.mark.parametrize("staged", [True, False])
@pytest.mark.parametrize(
    "event_type", [FederationEventType.PAIRING_ABORT, FederationEventType.UNPAIR]
)
async def test_a_cancel_never_confirms_an_approval(event_type, staged):
    """The peer's first envelope proves it confirmed — unless that envelope
    says the opposite. A staged approval is cancelled and the envelope
    answered (nothing is dispatched: the row is the seat); a row approval
    is left to the event's own handler, unconfirmed."""
    confirmed: list[str] = []
    cancelled: list[tuple[str, str]] = []

    async def _confirm(iid: str, inbox_id: str = "") -> bool:
        confirmed.append(iid)
        return True

    async def _cancel(iid: str, inbox_id: str) -> None:
        cancelled.append((iid, inbox_id))

    ctx = _approval_ctx(event_type, staged=staged)
    await make_confirm_relay_approval(on_contact=_confirm, on_cancel=_cancel)(ctx)

    assert confirmed == []
    if staged:
        assert cancelled == [("remote-iid", "appr-inbox")]
        assert ctx.early_response == {"status": "ok"}
    else:
        assert cancelled == [] and ctx.early_response is None


async def test_the_confirm_step_names_the_half_the_envelope_was_read_under():
    seen: list[tuple[str, str]] = []

    async def _confirm(iid: str, inbox_id: str = "") -> bool:
        seen.append((iid, inbox_id))
        return True

    await make_confirm_relay_approval(on_contact=_confirm)(
        _approval_ctx(FederationEventType.SPACE_POST_CREATED, staged=True)
    )
    assert seen == [("remote-iid", "appr-inbox")]


class _HybridOnlyEncoder:
    """Verifies only with the PQ key — a hybrid-suite envelope."""

    def verify_signatures_all(
        self, _bytes, *, suite, signatures, ed_public_key, pq_public_key
    ):
        return pq_public_key == bytes.fromhex("cd" * 4)


def _signed_ctx(*, alt) -> InboundContext:
    seat = _SeatRow()
    seat.remote_identity_pk = "ab" * 32
    seat.remote_pq_identity_pk = None  # a seat holds no PQ key
    return InboundContext(
        envelope={
            **_minimal_envelope(),
            "from_instance": "remote-iid",
            "to_instance": "own-1",
            "msg_id": "m1",
            "timestamp": "2026-01-01T00:00:00+00:00",
            "encrypted_payload": "ct",
            "sig_suite": "ed25519+mldsa65",
            "signatures": {},
        },
        instance=seat,
        staged_alt=alt,
    )


async def test_a_hybrid_signature_is_verified_under_the_approved_half():
    """A GFS-reach pairing negotiated a hybrid suite; its first envelope
    arrives on a by-id transport, where the lookup found the SEAT row —
    which holds no PQ key. The signature is checked against the approved
    half's keys, and the envelope goes on under the half."""
    half = _ApprovedHalf()
    half.remote_identity_pk = "ab" * 32
    half.remote_pq_identity_pk = "cd" * 4
    ctx = _signed_ctx(alt=half)
    await make_verify_signature(encoder=_HybridOnlyEncoder())(ctx)
    assert ctx.instance is half and ctx.staged_alt is None


async def test_a_signature_neither_key_set_verifies_is_refused():
    half = _ApprovedHalf()
    half.remote_identity_pk = "ab" * 32
    half.remote_pq_identity_pk = "ee" * 4
    ctx = _signed_ctx(alt=half)
    with pytest.raises(ValueError, match="Invalid envelope signature"):
        await make_verify_signature(encoder=_HybridOnlyEncoder())(ctx)
    with pytest.raises(ValueError, match="Invalid envelope signature"):
        await make_verify_signature(encoder=_HybridOnlyEncoder())(_signed_ctx(alt=None))


@pytest.mark.parametrize("staged", [True, False])
@pytest.mark.parametrize(
    "event_type",
    [
        FederationEventType.PAIRING_CONFIRM,
        FederationEventType.PAIRING_INTRO_AUTO,
        FederationEventType.PAIRING_PEER_CONFIRM,
    ],
)
async def test_only_listed_events_confirm_an_approval(event_type, staged):
    """Fail closed: the confirm step promotes on an explicit list
    (``CONFIRMS_PAIRING_EVENT_TYPES``) — a handshake message, or a type
    nobody classified yet, confirms nothing. A staged approval then
    refuses the envelope (its row is the seat); a row approval lets it go
    on unconfirmed."""
    confirmed: list[str] = []

    async def _confirm(iid: str, inbox_id: str = "") -> bool:
        confirmed.append(iid)
        return True

    step = make_confirm_relay_approval(on_contact=_confirm)
    ctx = _approval_ctx(event_type, staged=staged)
    if staged:
        with pytest.raises(ValueError, match="No instance found"):
            await step(ctx)
    else:
        await step(ctx)
        assert ctx.early_response is None
    assert confirmed == []


async def test_an_unknown_event_type_confirms_nothing():
    confirmed: list[str] = []

    async def _confirm(iid: str, inbox_id: str = "") -> bool:
        confirmed.append(iid)
        return True

    ctx = _approval_ctx(FederationEventType.SPACE_POST_CREATED, staged=False)
    ctx.envelope["event_type"] = "something_new"
    await make_confirm_relay_approval(on_contact=_confirm)(ctx)
    assert confirmed == []


async def test_instance_rate_refusal_takes_the_id_back_out_of_the_replay_cache():
    """The step runs after the replay check; a refusal must not leave the
    envelope's id there, or its redelivery would be refused as a replay."""
    cache = ReplayCache()
    limiter = RateLimiter()
    for _ in range(INSTANCE_INBOUND_LIMIT):
        limiter.is_allowed(
            "fed-instance:remote-iid",
            limit=INSTANCE_INBOUND_LIMIT,
            window_s=INSTANCE_INBOUND_WINDOW_S,
        )
    replay = make_check_replay(replay_cache=cache)
    rate = make_check_instance_rate(limiter=limiter, media_event_types=_media_types())
    ctx = _rate_ctx(inbox_id="inbox-1")
    await replay(ctx)
    with pytest.raises(InboundRateLimitedError):
        await rate(ctx)
    assert ctx.replay_undo is None
    again = _rate_ctx(inbox_id="inbox-1")
    await replay(again)  # not a replay: the id was forgotten


# ── M10: an item's legacy twin in the 14-day window ─────────────────────


class _Replay:
    def __init__(self) -> None:
        self.seen: set[str] = set()

    async def note(self, key: str) -> bool:
        if key in self.seen:
            return True
        self.seen.add(key)
        return False


def _twin_event(payload: dict, *, event_type=FederationEventType.SPACE_TASK_CREATED):
    return FederationEvent(
        msg_id="m-legacy",
        event_type=event_type,
        from_instance="origin-a",
        to_instance="me",
        timestamp="t",
        payload=payload,
        space_id="sp",
    )


async def test_a_legacy_twin_claims_its_items_id_and_a_second_copy_drops():
    replay = _Replay()
    step = make_claim_item_twin(note_replay_id=replay.note)
    ctx = InboundContext()
    ctx.event = _twin_event({"space_id": "sp", LEGACY_TWIN_FIELD: "ab" * 16})
    await step(ctx)
    assert ctx.drop_reason is None
    # The handler never sees the field.
    assert LEGACY_TWIN_FIELD not in ctx.event.payload
    # The item (same origin, same id) is then a copy — and the other way round.
    assert replay.seen == {item_replay_key("origin-a", "ab" * 16)}
    ctx2 = InboundContext()
    ctx2.event = _twin_event({"space_id": "sp", LEGACY_TWIN_FIELD: "ab" * 16})
    await step(ctx2)
    assert ctx2.drop_reason == DROP_DEDUPED


@pytest.mark.parametrize("value", [None, 7, "", "x" * 65, "not hex!", ["ab"]])
async def test_a_bad_twin_field_is_stripped_and_claims_nothing(value):
    replay = _Replay()
    step = make_claim_item_twin(note_replay_id=replay.note)
    ctx = InboundContext()
    ctx.event = _twin_event({"space_id": "sp", LEGACY_TWIN_FIELD: value})
    await step(ctx)
    assert ctx.drop_reason is None
    assert LEGACY_TWIN_FIELD not in ctx.event.payload
    assert replay.seen == set()


async def test_a_type_that_is_no_item_claims_nothing():
    replay = _Replay()
    step = make_claim_item_twin(note_replay_id=replay.note)
    ctx = InboundContext()
    ctx.event = _twin_event(
        {LEGACY_TWIN_FIELD: "ab" * 16},
        event_type=FederationEventType.SPACE_MEMBER_JOINED,
    )
    await step(ctx)
    assert replay.seen == set()


@pytest.mark.security
@pytest.mark.parametrize(
    "msg_id",
    [
        item_replay_key("origin-b", "ab" * 16),
        "gfs-join:nonce",
        "invite-bootstrap:nonce",
    ],
)
async def test_an_envelope_id_in_a_reserved_replay_namespace_is_refused(msg_id):
    """REGRESSION (Fable round 2): the replay cache is keyed by the raw
    string, so an envelope whose ``msg_id`` is another household's item key
    would make every receiver drop that item (and its legacy twin)."""
    ctx = InboundContext(raw_body=nbjson.dumps(_minimal_envelope(msg_id=msg_id)))
    with pytest.raises(ValueError, match="reserved"):
        await make_parse_json(loads=_loads)(ctx)


def test_the_twin_claim_is_the_last_shared_gate():
    """M10 — the twin claim runs on every door (pipeline, SPACE_ROUTED
    unwrap, held-event replay) and only after every gate passed."""
    steps = FederationService.space_write_gates(_StubPipelineOwner())
    assert steps[-1].__name__ == "claim_item_twin"
