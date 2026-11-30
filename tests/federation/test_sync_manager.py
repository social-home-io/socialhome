"""Tests for SyncSessionManager (§25.6.2 audit fixes S-6/7/8/12/15/16/17)."""

from __future__ import annotations

import asyncio
import time
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from socialhome.domain.federation import (
    FederationEventType,
    InstanceSource,
    PairingStatus,
    RemoteInstance,
)
from socialhome.federation.sync_manager import (
    ALLOWED_RESOURCES,
    MAX_ACTIVE_SESSIONS_PER_INSTANCE,
    MAX_INSTANCE_SYNC_STATUS_SPACES,
    MAX_PENDING_REQUESTS,
    PENDING_REQUEST_TTL_SECONDS,
    RECEIVING_IDLE_S,
    SYNC_BEGIN_RATE_LIMIT_PER_HOUR,
    SYNC_REJECT_NOT_SEATED,
    PendingSyncRequest,
    SyncSessionManager,
    new_sync_id,
)

# ─── Fakes ────────────────────────────────────────────────────────────────


class _FakeFedRepo:
    def __init__(self) -> None:
        self.instances: dict[str, RemoteInstance] = {}

    async def get_instance(self, iid: str):
        return self.instances.get(iid)


def _make_remote(
    iid: str, status: PairingStatus = PairingStatus.CONFIRMED
) -> RemoteInstance:
    return RemoteInstance(
        id=iid,
        display_name=iid,
        remote_identity_pk="aa" * 32,
        key_self_to_remote="enc",
        key_remote_to_self="enc",
        remote_inbox_url="https://x/wh",
        local_inbox_id="wh",
        status=status,
        source=InstanceSource.MANUAL,
    )


# ─── new_sync_id ──────────────────────────────────────────────────────────


def test_new_sync_id_high_entropy_s2():
    """S-2: 128-bit URL-safe token. Should not collide in 1000 samples."""
    samples = {new_sync_id() for _ in range(1000)}
    assert len(samples) == 1000


# ─── S-6 rate limit ──────────────────────────────────────────────────────


def test_rate_limit_allows_first_n_then_blocks():
    """S-6 part 1: 5 SPACE_SYNC_BEGIN per (instance, space) per hour."""
    mgr = SyncSessionManager(_FakeFedRepo())
    for i in range(SYNC_BEGIN_RATE_LIMIT_PER_HOUR):
        assert mgr.check_sync_begin_rate("alice", "sp-1", now=100 + i) is True
    # Sixth attempt within the hour is blocked.
    assert mgr.check_sync_begin_rate("alice", "sp-1", now=110) is False


def test_rate_limit_per_space_isolated():
    mgr = SyncSessionManager(_FakeFedRepo())
    for i in range(SYNC_BEGIN_RATE_LIMIT_PER_HOUR):
        assert mgr.check_sync_begin_rate("alice", "sp-1", now=100 + i) is True
    # Different space — full quota available.
    assert mgr.check_sync_begin_rate("alice", "sp-2", now=110) is True


def test_rate_limit_per_instance_isolated():
    mgr = SyncSessionManager(_FakeFedRepo())
    for i in range(SYNC_BEGIN_RATE_LIMIT_PER_HOUR):
        assert mgr.check_sync_begin_rate("alice", "sp-1", now=100 + i) is True
    assert mgr.check_sync_begin_rate("bob", "sp-1", now=110) is True


def test_rate_limit_window_slides_after_3600_s():
    """Once the bucket entries are >1h old, new attempts are accepted again."""
    mgr = SyncSessionManager(_FakeFedRepo())
    for i in range(SYNC_BEGIN_RATE_LIMIT_PER_HOUR):
        assert mgr.check_sync_begin_rate("alice", "sp-1", now=100 + i) is True
    # 4000 s later — bucket entries pruned.
    assert mgr.check_sync_begin_rate("alice", "sp-1", now=4100) is True


# ─── S-7 ICE candidate validation ─────────────────────────────────────────


def test_ice_candidate_must_start_with_candidate_prefix_s7():
    assert (
        SyncSessionManager.validate_ice_candidate(
            "candidate:1 1 UDP 2 1.2.3.4 1234 typ host"
        )
        is True
    )
    assert SyncSessionManager.validate_ice_candidate("not a candidate") is False
    assert SyncSessionManager.validate_ice_candidate("") is False


def test_ice_candidate_size_capped_at_2kb_s7():
    big = "candidate:" + ("x" * 2050)
    assert SyncSessionManager.validate_ice_candidate(big) is False


def test_ice_candidate_rejects_non_string():
    assert SyncSessionManager.validate_ice_candidate(b"bytes-not-str") is False  # type: ignore[arg-type]


# ─── S-12 request_more bounds ─────────────────────────────────────────────


async def test_clamp_request_more_drops_unknown_resource_s12():
    mgr = SyncSessionManager(_FakeFedRepo())
    out = await mgr.clamp_request_more(
        {
            "space_id": "sp-1",
            "resource": "secret_admin_dump",
            "before_seq": 5,
        }
    )
    assert out is None


async def test_clamp_request_more_clamps_before_seq_s12():
    async def get_max_seq(space_id):
        return 100

    mgr = SyncSessionManager(_FakeFedRepo(), get_max_seq=get_max_seq)
    out = await mgr.clamp_request_more(
        {
            "space_id": "sp-1",
            "resource": "posts",
            "before_seq": 10**9,
            "limit": 75,
        }
    )
    assert out is not None
    assert out["before_seq"] == 100
    assert out["limit"] == 75


async def test_clamp_request_more_clamps_limit_to_200():
    mgr = SyncSessionManager(_FakeFedRepo())
    out = await mgr.clamp_request_more(
        {
            "space_id": "sp-1",
            "resource": "posts",
            "limit": 9999,
        }
    )
    assert out is not None
    assert out["limit"] == 200


async def test_clamp_request_more_rejects_missing_space_id():
    mgr = SyncSessionManager(_FakeFedRepo())
    assert await mgr.clamp_request_more({"resource": "posts"}) is None


async def test_clamp_request_more_handles_bad_int():
    mgr = SyncSessionManager(_FakeFedRepo())
    assert (
        await mgr.clamp_request_more(
            {
                "space_id": "sp-1",
                "resource": "posts",
                "before_seq": "not-a-number",
            }
        )
        is None
    )


def test_allowed_resources_locked_down():
    """The allowlist should be small and explicit (S-12)."""
    assert "posts" in ALLOWED_RESOURCES
    assert "page_body" in ALLOWED_RESOURCES
    assert "everything" not in ALLOWED_RESOURCES


# ─── S-6 part 2 + S-8: session admission ──────────────────────────────────


async def test_begin_session_blocks_when_rate_limited_s6():
    """5 SPACE_SYNC_BEGIN per (instance, space) per hour, then DIRECT_FAILED."""
    mgr = SyncSessionManager(_FakeFedRepo())
    sids: list[str] = []
    for _ in range(SYNC_BEGIN_RATE_LIMIT_PER_HOUR):
        sid = new_sync_id()
        d = await mgr.begin_session(
            sync_id=sid,
            space_id="sp-1",
            requester_instance_id="alice",
            provider_instance_id="me",
        )
        assert d.accepted is True
        # Close before next begin so the concurrent-session cap doesn't trip first.
        mgr.close_session(sid)
        sids.append(sid)

    decision = await mgr.begin_session(
        sync_id=new_sync_id(),
        space_id="sp-1",
        requester_instance_id="alice",
        provider_instance_id="me",
    )
    assert decision.accepted is False
    assert decision.reason == "rate_limited"
    assert decision.next_event == FederationEventType.SPACE_SYNC_DIRECT_FAILED
    assert decision.next_payload["reason"] == "rate_limited"


async def test_a_new_begin_replaces_the_requesters_session_of_that_space():
    """Phase 3 finding: a requester that restarted mid-session left its
    sessions here until the 30-min reaper, and its next BEGINs were refused
    ``too_many_sessions``. A household runs one sync of a space with us at a
    time, so its new BEGIN for that space replaces the old session — for
    every kind of sync, before the cap is counted."""
    mgr = SyncSessionManager(_FakeFedRepo())
    for i in range(MAX_ACTIVE_SESSIONS_PER_INSTANCE):
        d = await mgr.begin_session(
            sync_id=f"old-{i}",
            space_id=f"sp-{i}",
            requester_instance_id="alice",
            provider_instance_id="me",
            sync_mode="incremental",
        )
        assert d.accepted
    again = await mgr.begin_session(
        sync_id="new-0",
        space_id="sp-0",
        requester_instance_id="alice",
        provider_instance_id="me",
        sync_mode="incremental",
    )
    assert again.accepted is True
    assert mgr.get_session("old-0") is None
    assert mgr.get_session("old-1") is not None  # other spaces untouched
    # Another household's session of the same space is never touched.
    await mgr.begin_session(
        sync_id="bob-0",
        space_id="sp-0",
        requester_instance_id="bob",
        provider_instance_id="me",
    )
    assert mgr.get_session("new-0") is not None
    # A fourth space is still refused: the cap stands.
    blocked = await mgr.begin_session(
        sync_id="new-9",
        space_id="sp-9",
        requester_instance_id="alice",
        provider_instance_id="me",
    )
    assert blocked.reason == "too_many_sessions"


async def test_a_refused_begin_never_kills_the_live_session():
    """Review A1/B2: the replacement runs only once the new BEGIN is
    admitted — one refused by the hourly budget or the member check leaves
    the session it would have replaced streaming."""
    mgr = SyncSessionManager(_FakeFedRepo())
    for i in range(SYNC_BEGIN_RATE_LIMIT_PER_HOUR):
        d = await mgr.begin_session(
            sync_id=f"s-{i}",
            space_id="sp-0",
            requester_instance_id="alice",
            provider_instance_id="me",
            sync_mode="incremental",
        )
        assert d.accepted
    live = f"s-{SYNC_BEGIN_RATE_LIMIT_PER_HOUR - 1}"
    refused = await mgr.begin_session(
        sync_id="s-over",
        space_id="sp-0",
        requester_instance_id="alice",
        provider_instance_id="me",
        sync_mode="incremental",
    )
    assert refused.reason == "rate_limited"
    assert mgr.get_session(live) is not None
    assert not mgr.get_session(live).closed

    member = SyncSessionManager(
        _FakeFedRepo(), check_member=AsyncMock(return_value=True)
    )
    assert (
        await member.begin_session(
            sync_id="m-1",
            space_id="sp-0",
            requester_instance_id="alice",
            provider_instance_id="me",
        )
    ).accepted
    member._check_member = AsyncMock(return_value=False)
    gone = await member.begin_session(
        sync_id="m-2",
        space_id="sp-0",
        requester_instance_id="alice",
        provider_instance_id="me",
    )
    assert gone.accepted is False
    assert member.get_session("m-1") is not None


async def test_a_replaced_session_is_marked_closed_so_its_stream_stops():
    mgr = SyncSessionManager(_FakeFedRepo())
    await mgr.begin_session(
        sync_id="old",
        space_id="sp-0",
        requester_instance_id="alice",
        provider_instance_id="me",
    )
    old = mgr.get_session("old")
    assert old is not None and old.closed is False
    await mgr.begin_session(
        sync_id="new",
        space_id="sp-0",
        requester_instance_id="alice",
        provider_instance_id="me",
    )
    assert old.closed is True and mgr.get_session("old") is None


async def test_begin_session_blocks_at_concurrent_cap_s6():
    """3 active sessions per instance."""
    mgr = SyncSessionManager(_FakeFedRepo())
    for i in range(MAX_ACTIVE_SESSIONS_PER_INSTANCE):
        d = await mgr.begin_session(
            sync_id=f"s{i}",
            space_id=f"sp-{i}",
            requester_instance_id="alice",
            provider_instance_id="me",
        )
        assert d.accepted, f"session {i} should be accepted"
    blocked = await mgr.begin_session(
        sync_id="s99",
        space_id="sp-99",
        requester_instance_id="alice",
        provider_instance_id="me",
    )
    assert blocked.accepted is False
    assert blocked.reason == "too_many_sessions"


@pytest.mark.parametrize("have_seq", [None, 0, 17])
async def test_begin_session_records_the_requesters_have_seq(have_seq):
    """§25.6 (migration 0087): the requester's echo rides the session to
    the provider's watermark decision."""
    mgr = SyncSessionManager(_FakeFedRepo())
    d = await mgr.begin_session(
        sync_id="s-have",
        space_id="sp-1",
        requester_instance_id="alice",
        provider_instance_id="me",
        sync_mode="incremental",
        have_seq=have_seq,
    )
    assert d.accepted is True
    assert mgr.get_session("s-have").have_seq == have_seq


async def test_begin_session_threads_ice_servers_with_turn():
    """The same ``ice_servers`` list the federation transport uses
    (built via :func:`socialhome.webrtc_ice.build_ice_servers` →
    STUN entry + optional TURN entry) MUST also flow into the
    ``SyncRtcSession`` for §25.6 syncs. Pascal asked: "is sync
    also using TURN as STUN fallback". Yes — provided the operator
    has ``webrtc_turn_url`` set in config, the sync layer picks it
    up automatically because it shares the federation service's
    ``_ice_servers`` slot."""
    mgr = SyncSessionManager(_FakeFedRepo())
    turn_servers = [
        {"urls": ["stun:stun.l.google.com:19302"]},
        {
            "urls": ["turn:turn.example.com:3478"],
            "username": "u",
            "credential": "c",
        },
    ]
    d = await mgr.begin_session(
        sync_id="s-turn",
        space_id="sp-1",
        requester_instance_id="alice",
        provider_instance_id="me",
        ice_servers=turn_servers,
    )
    assert d.accepted is True
    record = mgr.get_session("s-turn")
    assert record is not None
    assert record.rtc is not None
    # ``SyncRtcSession`` stores the list verbatim and feeds it into
    # ``_build_rtc_config`` — no filtering, so a TURN entry survives.
    assert record.rtc._ice_servers == turn_servers


async def test_begin_session_silently_drops_non_member_s1():
    """S-1: a non-member's request is silently dropped (no response event)."""

    async def check_member(space_id, instance_id):
        return False

    mgr = SyncSessionManager(_FakeFedRepo(), check_member=check_member)
    d = await mgr.begin_session(
        sync_id="s1",
        space_id="sp-1",
        requester_instance_id="hostile",
        provider_instance_id="me",
    )
    assert d.accepted is False
    assert d.reason == "not_a_member"
    assert d.next_event is None


async def test_begin_session_rejects_non_member_dissolved_with_reason():
    """S-1 backstop: a non-member with a ``reject_reason`` classifier
    returning ``"dissolved"`` gets a SPACE_SYNC_REJECTED follow-up so
    the member can archive its orphaned stub."""

    async def check_member(space_id, instance_id):
        return False

    async def reject_reason(space_id, requester_instance_id):
        return "dissolved"

    mgr = SyncSessionManager(
        _FakeFedRepo(),
        check_member=check_member,
        reject_reason=reject_reason,
    )
    d = await mgr.begin_session(
        sync_id="sid-1",
        space_id="sp-1",
        requester_instance_id="ex-member",
        provider_instance_id="me",
    )
    assert d.accepted is False
    assert d.reason == "not_a_member"
    assert d.next_event is FederationEventType.SPACE_SYNC_REJECTED
    assert d.next_payload == {
        "sync_id": "sid-1",
        "space_id": "sp-1",
        "reason": "dissolved",
    }


async def test_begin_session_rejects_non_member_removed_with_reason():
    """Same backstop, but the space row still exists → ``"removed"``."""

    async def check_member(space_id, instance_id):
        return False

    async def reject_reason(space_id, requester_instance_id):
        return "removed"

    mgr = SyncSessionManager(
        _FakeFedRepo(),
        check_member=check_member,
        reject_reason=reject_reason,
    )
    d = await mgr.begin_session(
        sync_id="sid-2",
        space_id="sp-2",
        requester_instance_id="ex-member",
        provider_instance_id="me",
    )
    assert d.accepted is False
    assert d.next_event is FederationEventType.SPACE_SYNC_REJECTED
    assert d.next_payload["reason"] == "removed"
    assert d.next_payload["sync_id"] == "sid-2"
    assert d.next_payload["space_id"] == "sp-2"


async def test_begin_session_never_seated_household_gets_no_terminal_reject():
    """A household the host has no record of (``reject_reason`` → ``None``)
    — e.g. one a delegated admin invited before the host's roster learned of
    it — is dropped silently: a terminal reject would make it archive the
    space it is joining. The classifier sees who is asking."""
    asked: list[tuple[str, str]] = []

    async def check_member(space_id, instance_id):
        return False

    async def reject_reason(space_id, requester_instance_id):
        asked.append((space_id, requester_instance_id))

    mgr = SyncSessionManager(
        _FakeFedRepo(), check_member=check_member, reject_reason=reject_reason
    )
    d = await mgr.begin_session(
        sync_id="sid-n",
        space_id="sp-n",
        requester_instance_id="joining-hh",
        provider_instance_id="me",
    )
    assert d.accepted is False
    assert d.reason == "not_a_member"
    assert d.next_event is None
    assert asked == [("sp-n", "joining-hh")]


async def test_begin_session_non_member_silent_without_classifier():
    """Backward compat: ``check_member`` but NO ``reject_reason`` keeps
    the original S-1 silent drop (no follow-up event)."""

    async def check_member(space_id, instance_id):
        return False

    mgr = SyncSessionManager(_FakeFedRepo(), check_member=check_member)
    d = await mgr.begin_session(
        sync_id="sid-3",
        space_id="sp-3",
        requester_instance_id="hostile",
        provider_instance_id="me",
    )
    assert d.accepted is False
    assert d.reason == "not_a_member"
    assert d.next_event is None


async def test_begin_session_rate_limit_fires_before_member_check():
    """S-6 anti-probe: a rate-limited non-member gets
    SPACE_SYNC_DIRECT_FAILED (rate_limited), never SPACE_SYNC_REJECTED —
    the rate check runs BEFORE the membership classifier."""

    async def check_member(space_id, instance_id):
        return False

    async def reject_reason(space_id, requester_instance_id):
        return "removed"

    mgr = SyncSessionManager(
        _FakeFedRepo(),
        check_member=check_member,
        reject_reason=reject_reason,
    )
    # Burn the per-(instance, space) hourly bucket.
    for _ in range(SYNC_BEGIN_RATE_LIMIT_PER_HOUR):
        sid = new_sync_id()
        await mgr.begin_session(
            sync_id=sid,
            space_id="sp-rl",
            requester_instance_id="prober",
            provider_instance_id="me",
        )
        mgr.close_session(sid)

    blocked = await mgr.begin_session(
        sync_id=new_sync_id(),
        space_id="sp-rl",
        requester_instance_id="prober",
        provider_instance_id="me",
    )
    assert blocked.accepted is False
    assert blocked.reason == "rate_limited"
    assert blocked.next_event is FederationEventType.SPACE_SYNC_DIRECT_FAILED
    assert blocked.next_payload["reason"] == "rate_limited"


async def test_apply_answer_rejects_wrong_origin_s14():
    """S-14: the answer must come from the original requester."""
    mgr = SyncSessionManager(_FakeFedRepo())
    await mgr.begin_session(
        sync_id="s1",
        space_id="sp-1",
        requester_instance_id="alice",
        provider_instance_id="me",
    )
    ok = await mgr.apply_answer(
        sync_id="s1", sdp_answer="v=0\r\n", from_instance="hostile"
    )
    assert ok is False


async def test_apply_answer_accepts_correct_origin_s14():
    mgr = SyncSessionManager(_FakeFedRepo())
    await mgr.begin_session(
        sync_id="s1",
        space_id="sp-1",
        requester_instance_id="alice",
        provider_instance_id="me",
    )
    ok = await mgr.apply_answer(
        sync_id="s1", sdp_answer="v=0\r\n", from_instance="alice"
    )
    assert ok is True


# ─── S-15: relay fallback ─────────────────────────────────────────────────


async def test_trigger_relay_sync_returns_new_begin_for_initial_mode_s15():
    mgr = SyncSessionManager(_FakeFedRepo())
    await mgr.begin_session(
        sync_id="s1",
        space_id="sp-1",
        requester_instance_id="alice",
        provider_instance_id="me",
        sync_mode="initial",
    )
    decision = await mgr.trigger_relay_sync("s1")
    assert decision.accepted is True
    assert decision.next_event == FederationEventType.SPACE_SYNC_BEGIN
    assert decision.next_payload["prefer_direct"] is False
    assert decision.next_payload["space_id"] == "sp-1"


async def test_a_relay_retry_is_recorded_and_its_receive_session_opened():
    """Re-review (pre-existing): the relay re-BEGIN after an ICE timeout
    minted a fresh sync id that nothing recorded — its chunks were dropped
    as an unknown id (no session, no pending request for the quiet-relay
    path) and its listings as unasked. It is a BEGIN of ours like any
    other: recorded with what it asks, its HTTPS receive session open."""
    mgr = _mgr()
    mgr.record_sync_request(
        sync_id="s1",
        space_id="sp",
        provider_instance_id="host",
        sync_mode="incremental",
        page_ref={"root": "r"},
        buckets=[3],
    )
    with patch(
        "socialhome.federation.sync_manager.SyncRtcSession",
        MagicMock(return_value=MagicMock(create_answer=AsyncMock(return_value="a"))),
    ):
        await mgr.apply_offer(
            sync_id="s1",
            sdp_offer="o",
            requester_instance_id="us",
            provider_instance_id="host",
            space_id="sp",
            sync_mode="incremental",
            page_ref={"root": "r"},
            buckets=[3],
        )
    decision = await mgr.trigger_relay_sync("s1")
    new_id = decision.next_payload["sync_id"]
    assert mgr.get_session("s1") is None
    request = mgr.pending_sync_request(new_id)
    assert request is not None
    assert (request.provider_instance_id, request.sync_mode) == ("host", "incremental")
    assert (request.page_ref, request.buckets) == ({"root": "r"}, [3])
    session = mgr.get_session(new_id)
    assert session is not None and session.transport_mode == "https"
    assert (session.requester_instance_id, session.provider_instance_id) == (
        "us",
        "host",
    )


async def test_syncing_from_sees_a_live_sync_of_ours_only():
    mgr = _mgr()
    mgr.register_requester_https_session(
        sync_id="r1",
        space_id="sp",
        requester_instance_id="us",
        provider_instance_id="host",
    )
    now = time.time()
    assert mgr.syncing_from("sp", "us", "host", now=now)
    assert not mgr.syncing_from("sp", "us", "other", now=now)
    assert not mgr.syncing_from("sp-2", "us", "host", now=now)
    # Idle past RECEIVING_IDLE_S (an offline host): no longer running.
    assert not mgr.syncing_from("sp", "us", "host", now=now + RECEIVING_IDLE_S + 1)
    mgr.get_session("r1").sentinel_landed = True
    assert not mgr.syncing_from("sp", "us", "host", now=now)


async def test_trigger_relay_sync_aborts_tier3_per_25_8_18():
    """§25.8.18: full sync MUST NOT fall back to relay."""
    mgr = SyncSessionManager(_FakeFedRepo())
    await mgr.begin_session(
        sync_id="s1",
        space_id="sp-1",
        requester_instance_id="alice",
        provider_instance_id="me",
        sync_mode="full",
    )
    decision = await mgr.trigger_relay_sync("s1")
    assert decision.accepted is False
    assert decision.reason == "tier3_abort"


async def test_trigger_relay_sync_with_unknown_id():
    mgr = SyncSessionManager(_FakeFedRepo())
    decision = await mgr.trigger_relay_sync("nope")
    assert decision.accepted is False


# ─── S-17: instance_sync_status guard ─────────────────────────────────────


async def test_instance_sync_status_rejects_unknown_sender_s17():
    mgr = SyncSessionManager(_FakeFedRepo())
    spaces = await mgr.validate_instance_sync_status(
        from_instance="hostile",
        payload={"spaces": ["sp-1", "sp-2"]},
    )
    assert spaces == []


async def test_instance_sync_status_rejects_pending_pair_s17():
    repo = _FakeFedRepo()
    repo.instances["alice"] = _make_remote("alice", PairingStatus.PENDING_RECEIVED)
    mgr = SyncSessionManager(repo)
    spaces = await mgr.validate_instance_sync_status(
        from_instance="alice",
        payload={"spaces": ["sp-1"]},
    )
    assert spaces == []


async def test_instance_sync_status_caps_space_count_s17():
    repo = _FakeFedRepo()
    repo.instances["alice"] = _make_remote("alice")
    mgr = SyncSessionManager(repo)
    huge = [f"sp-{i}" for i in range(MAX_INSTANCE_SYNC_STATUS_SPACES + 1)]
    spaces = await mgr.validate_instance_sync_status(
        from_instance="alice",
        payload={"spaces": huge},
    )
    assert spaces == []


async def test_instance_sync_status_accepts_known_active_peer():
    repo = _FakeFedRepo()
    repo.instances["alice"] = _make_remote("alice")
    mgr = SyncSessionManager(repo)
    spaces = await mgr.validate_instance_sync_status(
        from_instance="alice",
        payload={"spaces": ["sp-1", "sp-2"]},
    )
    assert spaces == ["sp-1", "sp-2"]


async def test_instance_sync_status_extracts_space_ids_from_dicts():
    repo = _FakeFedRepo()
    repo.instances["alice"] = _make_remote("alice")
    mgr = SyncSessionManager(repo)
    spaces = await mgr.validate_instance_sync_status(
        from_instance="alice",
        payload={"spaces": [{"space_id": "sp-1"}, {"space_id": "sp-2"}, {"junk": "x"}]},
    )
    assert spaces == ["sp-1", "sp-2"]


# ─── register_requester_https_session (HTTPS/mesh receive session) ─────────


def test_register_requester_https_session_creates_https_receive_session():
    """A mesh requester registers an HTTPS receive-session up front so the
    inbound SPACE_SYNC_CHUNK handler finds it instead of dropping chunks."""
    mgr = SyncSessionManager(_FakeFedRepo())
    ok = mgr.register_requester_https_session(
        sync_id="sync-1",
        space_id="sp-1",
        requester_instance_id="me",
        provider_instance_id="host",
    )
    assert ok is True
    rec = mgr.get_session("sync-1")
    assert rec is not None
    assert rec.transport_mode == "https"
    assert rec.provider_instance_id == "host"
    assert rec.requester_instance_id == "me"
    assert rec.space_id == "sp-1"
    assert rec.sync_mode == "initial"
    assert rec.rtc is None
    assert rec.created_at > 0


def test_register_requester_https_session_does_not_clobber_existing():
    """Second call with the same sync_id returns False and keeps the first
    record intact."""
    mgr = SyncSessionManager(_FakeFedRepo())
    first = mgr.register_requester_https_session(
        sync_id="sync-1",
        space_id="sp-1",
        requester_instance_id="me",
        provider_instance_id="host",
    )
    assert first is True
    again = mgr.register_requester_https_session(
        sync_id="sync-1",
        space_id="sp-OTHER",
        requester_instance_id="someone-else",
        provider_instance_id="other-host",
    )
    assert again is False
    rec = mgr.get_session("sync-1")
    assert rec is not None
    # Unchanged from the first registration.
    assert rec.space_id == "sp-1"
    assert rec.provider_instance_id == "host"
    assert rec.requester_instance_id == "me"


def test_register_requester_https_session_fresh_id_returns_true():
    mgr = SyncSessionManager(_FakeFedRepo())
    assert (
        mgr.register_requester_https_session(
            sync_id="fresh",
            space_id="sp-1",
            requester_instance_id="me",
            provider_instance_id="host",
        )
        is True
    )


# ─── reap_stale (TTL backstop for leaked sessions) ─────────────────────────


def test_reap_stale_closes_session_older_than_ttl():
    """A session whose created_at predates the TTL is reaped."""
    mgr = SyncSessionManager(_FakeFedRepo())
    mgr.register_requester_https_session(
        sync_id="old",
        space_id="sp-1",
        requester_instance_id="me",
        provider_instance_id="host",
    )
    rec = mgr.get_session("old")
    assert rec is not None
    ttl = 1800.0
    created = time.time() - ttl - 1
    rec.created_at = created
    rec.last_activity = created  # idle since it began
    n = mgr.reap_stale(ttl)
    assert n == 1
    assert mgr.get_session("old") is None


def test_reap_stale_keeps_a_long_stream_that_is_still_moving():
    """A big stream outlives the TTL as long as chunks keep flowing: the
    reaper looks at the last activity, not at when the session began."""
    mgr = SyncSessionManager(_FakeFedRepo())
    mgr.register_requester_https_session(
        sync_id="long",
        space_id="sp-1",
        requester_instance_id="me",
        provider_instance_id="host",
    )
    rec = mgr.get_session("long")
    assert rec is not None
    ttl = 1800.0
    rec.created_at = time.time() - 3 * ttl
    rec.touch()
    assert mgr.reap_stale(ttl) == 0
    assert mgr.get_session("long") is not None
    # Idle for longer than the TTL since its last chunk → reaped.
    assert mgr.reap_stale(ttl, now=rec.last_activity + ttl + 1) == 1
    assert mgr.get_session("long") is None


def test_touch_session_marks_activity_and_ignores_unknown_ids():
    mgr = SyncSessionManager(_FakeFedRepo())
    mgr.register_requester_https_session(
        sync_id="s",
        space_id="sp-1",
        requester_instance_id="me",
        provider_instance_id="host",
    )
    rec = mgr.get_session("s")
    assert rec is not None and rec.last_activity == rec.created_at
    mgr.touch_session("s", now=rec.created_at + 5)
    assert rec.last_activity == rec.created_at + 5
    mgr.touch_session("nope")  # no error


def test_reap_stale_keeps_fresh_session_within_ttl():
    """A session created within the TTL window survives the reap."""
    mgr = SyncSessionManager(_FakeFedRepo())
    mgr.register_requester_https_session(
        sync_id="fresh",
        space_id="sp-1",
        requester_instance_id="me",
        provider_instance_id="host",
    )
    n = mgr.reap_stale(1800.0)
    assert n == 0
    assert mgr.get_session("fresh") is not None


def test_reap_stale_tears_down_rtc_handle_via_close_session():
    """Reaping goes through close_session, so an rtc handle is closed
    (not just dropped from the dict)."""
    mgr = SyncSessionManager(_FakeFedRepo())
    mgr.register_requester_https_session(
        sync_id="with-rtc",
        space_id="sp-1",
        requester_instance_id="me",
        provider_instance_id="host",
    )
    rec = mgr.get_session("with-rtc")
    assert rec is not None
    fake_rtc = MagicMock()
    rec.rtc = fake_rtc
    n = mgr.reap_stale(1800.0, now=rec.created_at + 1800.0 + 1)
    assert n == 1
    fake_rtc.close.assert_called_once()
    assert mgr.get_session("with-rtc") is None


# ─── F3: only a sync WE asked for may be offered to us ────────────────


def _mgr():
    return SyncSessionManager(_FakeFedRepo())


def test_pending_sync_request_is_unknown_until_we_record_one():
    mgr = _mgr()
    assert mgr.pending_sync_request("s1") is None


def test_record_sync_request_pins_the_provider_and_space():
    """``sync_id`` is the only thing addressing a session, and until now
    the requester kept no record of the ones it issued — so any peer's
    ``SPACE_SYNC_OFFER`` minted one."""
    mgr = _mgr()
    mgr.record_sync_request(sync_id="s1", space_id="sp", provider_instance_id="host")
    pending = mgr.pending_sync_request("s1")
    assert pending is not None
    assert pending.space_id == "sp"
    assert pending.provider_instance_id == "host"


def test_pending_sync_requests_expire():
    """A request the provider never answered must not sit there for the
    process's lifetime waiting to be claimed."""
    mgr = _mgr()
    mgr.record_sync_request(sync_id="s1", space_id="sp", provider_instance_id="host")
    mgr._requests["s1"] = PendingSyncRequest(
        sync_id="s1",
        space_id="sp",
        provider_instance_id="host",
        created_at=time.time() - PENDING_REQUEST_TTL_SECONDS - 1,
    )
    assert mgr.pending_sync_request("s1") is None


def test_pending_sync_requests_are_capped():
    """Bounded like every other in-memory table here — the oldest entries
    are evicted rather than letting a retry storm grow it without end."""
    mgr = _mgr()
    for i in range(MAX_PENDING_REQUESTS + 10):
        mgr.record_sync_request(
            sync_id=f"s{i}", space_id="sp", provider_instance_id="host"
        )
    assert len(mgr._requests) <= MAX_PENDING_REQUESTS
    assert mgr.pending_sync_request(f"s{MAX_PENDING_REQUESTS + 9}") is not None


async def test_apply_offer_records_the_provider_on_a_fresh_session():
    """The requester-side session used to be minted with
    ``provider_instance_id=""`` — the empty string the chunk handler's
    origin pin skipped over."""
    mgr = _mgr()
    with patch(
        "socialhome.federation.sync_manager.SyncRtcSession",
        MagicMock(return_value=MagicMock(create_answer=AsyncMock(return_value="a"))),
    ):
        await mgr.apply_offer(
            sync_id="s1",
            sdp_offer="o",
            requester_instance_id="us",
            provider_instance_id="host",
            space_id="sp",
        )
    assert mgr.get_session("s1").provider_instance_id == "host"


async def test_a_periodic_sync_keeps_its_mode_and_echo_through_the_relay_retry():
    """The requester notes what its BEGIN asked for; the OFFER's session
    carries it, and the relay re-BEGIN after an ICE timeout asks for the
    same incremental stream (with the same ``have_seq``) instead of
    turning every periodic sync behind a NAT into a full one."""
    mgr = _mgr()
    mgr.record_sync_request(
        sync_id="s1",
        space_id="sp",
        provider_instance_id="host",
        sync_mode="incremental",
        have_seq=41,
    )
    pending = mgr.pending_sync_request("s1")
    assert (pending.sync_mode, pending.have_seq) == ("incremental", 41)
    with patch(
        "socialhome.federation.sync_manager.SyncRtcSession",
        MagicMock(return_value=MagicMock(create_answer=AsyncMock(return_value="a"))),
    ):
        await mgr.apply_offer(
            sync_id="s1",
            sdp_offer="o",
            requester_instance_id="us",
            provider_instance_id="host",
            space_id="sp",
            sync_mode=pending.sync_mode,
            have_seq=pending.have_seq,
        )
    record = mgr.get_session("s1")
    assert (record.sync_mode, record.have_seq) == ("incremental", 41)
    decision = await mgr.trigger_relay_sync("s1")
    assert decision.next_payload["sync_mode"] == "incremental"
    assert decision.next_payload["have_seq"] == 41
    assert decision.next_payload["prefer_direct"] is False


async def test_a_relay_retry_without_an_echo_sends_none():
    mgr = _mgr()
    mgr.record_sync_request(sync_id="s1", space_id="sp", provider_instance_id="host")
    pending = mgr.pending_sync_request("s1")
    assert (pending.sync_mode, pending.have_seq) == ("initial", None)
    with patch(
        "socialhome.federation.sync_manager.SyncRtcSession",
        MagicMock(return_value=MagicMock(create_answer=AsyncMock(return_value="a"))),
    ):
        await mgr.apply_offer(
            sync_id="s1",
            sdp_offer="o",
            requester_instance_id="us",
            provider_instance_id="host",
            space_id="sp",
            sync_mode="incremental",
        )
    decision = await mgr.trigger_relay_sync("s1")
    assert decision.next_payload["sync_mode"] == "incremental"
    assert "have_seq" not in decision.next_payload


async def test_a_capacity_refusal_does_not_spend_the_hourly_budget():
    """A BEGIN refused for ``too_many_sessions`` was never served: it must
    not eat the requester's 5 / h for that space, or a household that
    asks for more spaces than the cap at once (a restart) would be locked
    out of the very retry that catches it up."""
    mgr = SyncSessionManager(_FakeFedRepo())
    for i in range(MAX_ACTIVE_SESSIONS_PER_INSTANCE):
        assert (
            await mgr.begin_session(
                sync_id=f"s{i}",
                space_id=f"sp-{i}",
                requester_instance_id="alice",
                provider_instance_id="me",
            )
        ).accepted
    for j in range(SYNC_BEGIN_RATE_LIMIT_PER_HOUR + 1):
        refused = await mgr.begin_session(
            sync_id=f"x{j}",
            space_id="sp-late",
            requester_instance_id="alice",
            provider_instance_id="me",
        )
        assert refused.reason == "too_many_sessions"
    mgr.close_session("s0")
    late = await mgr.begin_session(
        sync_id="late",
        space_id="sp-late",
        requester_instance_id="alice",
        provider_instance_id="me",
    )
    assert late.accepted, late.reason


@pytest.mark.parametrize("statement", [{"owner_statement_sig": "x"}, None])
async def test_begin_session_not_seated_answers_with_the_owner_statement(statement):
    """Migration 0093: a household never seated here gets a NON-terminal
    reject carrying the owner's statement — or the silent drop when there is
    none to give."""

    async def check_member(space_id, instance_id):
        return False

    async def reject_reason(space_id, requester_instance_id):
        return SYNC_REJECT_NOT_SEATED

    async def owner_statement_for(space_id):
        return statement

    mgr = SyncSessionManager(
        _FakeFedRepo(),
        check_member=check_member,
        reject_reason=reject_reason,
        owner_statement_for=owner_statement_for,
    )
    d = await mgr.begin_session(
        sync_id="sid-ns",
        space_id="sp-ns",
        requester_instance_id="joining-hh",
        provider_instance_id="me",
    )
    assert d.accepted is False
    if statement is None:
        assert d.next_event is None
    else:
        assert d.next_event is FederationEventType.SPACE_SYNC_REJECTED
        assert d.next_payload == {
            "sync_id": "sid-ns",
            "space_id": "sp-ns",
            "reason": SYNC_REJECT_NOT_SEATED,
            "owner_statement": statement,
        }


async def test_begin_session_removed_carries_the_tombstone_time():
    """Migration 0093: a classifier may add fields to the reject — the time
    of the newest tombstone rides with ``removed``."""

    async def check_member(space_id, instance_id):
        return False

    async def reject_reason(space_id, requester_instance_id):
        return ("removed", {"removed_at": "2026-10-10 11:00:00"})

    mgr = SyncSessionManager(
        _FakeFedRepo(), check_member=check_member, reject_reason=reject_reason
    )
    d = await mgr.begin_session(
        sync_id="sid-r",
        space_id="sp-r",
        requester_instance_id="ex",
        provider_instance_id="me",
    )
    assert d.next_payload == {
        "sync_id": "sid-r",
        "space_id": "sp-r",
        "reason": "removed",
        "removed_at": "2026-10-10 11:00:00",
    }


def test_restarted_recently_covers_the_pending_request_horizon():
    """For as long as a pre-restart BEGIN could still have been answered
    (the pending-request TTL), an unknown OFFER may be such an answer."""
    mgr = SyncSessionManager(federation_repo=MagicMock())
    assert mgr.restarted_recently() is True
    with patch(
        "socialhome.federation.sync_manager.time.time",
        return_value=time.time() + PENDING_REQUEST_TTL_SECONDS + 1,
    ):
        assert mgr.restarted_recently() is False


async def test_the_relay_retry_carries_the_roster_digest_of_its_begin():
    """The host repairs a roster mirror only on a digest mismatch, and a
    BEGIN WITHOUT a digest is treated as an older household's: the relay
    re-BEGIN after an ICE timeout carries the digest the first BEGIN did."""
    digest = {"suite": "rd1-sha256", "digest": "c" * 64, "cert_epoch": None}
    mgr = _mgr()
    mgr.record_sync_request(
        sync_id="s1",
        space_id="sp",
        provider_instance_id="host",
        sync_mode="incremental",
        roster_digest=digest,
    )
    pending = mgr.pending_sync_request("s1")
    assert pending.roster_digest == digest
    with patch(
        "socialhome.federation.sync_manager.SyncRtcSession",
        MagicMock(return_value=MagicMock(create_answer=AsyncMock(return_value="a"))),
    ):
        await mgr.apply_offer(
            sync_id="s1",
            sdp_offer="o",
            requester_instance_id="us",
            provider_instance_id="host",
            space_id="sp",
            sync_mode=pending.sync_mode,
            roster_digest=pending.roster_digest,
        )
    decision = await mgr.trigger_relay_sync("s1")
    assert decision.next_payload["roster_digest"] == digest


async def test_the_relay_retry_carries_the_sync_page_of_its_begin():
    """v_95: the relay re-BEGIN names the same sync page the first BEGIN
    did, so the provider sends its page only when newer."""
    ref = {"signer": "host", "epoch": 1, "seq": 4, "issued_at": 9, "root": "r"}
    mgr = _mgr()
    mgr.record_sync_request(
        sync_id="s1",
        space_id="sp",
        provider_instance_id="host",
        sync_mode="incremental",
        page_ref=ref,
    )
    pending = mgr.pending_sync_request("s1")
    assert pending.page_ref == ref
    with patch(
        "socialhome.federation.sync_manager.SyncRtcSession",
        MagicMock(return_value=MagicMock(create_answer=AsyncMock(return_value="a"))),
    ):
        await mgr.apply_offer(
            sync_id="s1",
            sdp_offer="o",
            requester_instance_id="us",
            provider_instance_id="host",
            space_id="sp",
            sync_mode=pending.sync_mode,
            page_ref=pending.page_ref,
        )
    decision = await mgr.trigger_relay_sync("s1")
    assert decision.next_payload["page"] == ref


async def test_begin_session_records_the_requesters_sync_page():
    mgr = SyncSessionManager(_FakeFedRepo())
    ref = {"signer": "h", "epoch": 1, "seq": 2, "issued_at": 3, "root": b"\x00" * 32}
    d = await mgr.begin_session(
        sync_id="s-page",
        space_id="sp-1",
        requester_instance_id="alice",
        provider_instance_id="me",
        sync_mode="incremental",
        page_ref=ref,
    )
    assert d.accepted is True
    assert mgr.get_session("s-page").page_ref == ref


async def test_begin_session_records_the_asked_buckets():
    mgr = SyncSessionManager(_FakeFedRepo())
    await mgr.begin_session(
        sync_id="s-b",
        space_id="sp-1",
        requester_instance_id="alice",
        provider_instance_id="me",
        sync_mode="incremental",
        buckets=[3, 9],
    )
    assert mgr.get_session("s-b").buckets == [3, 9]


async def test_the_relay_retry_carries_the_asked_buckets():
    """v_95: the relay re-BEGIN after an ICE timeout asks for the same
    bucket listings the first BEGIN did."""
    mgr = _mgr()
    mgr.record_sync_request(
        sync_id="s1",
        space_id="sp",
        provider_instance_id="host",
        sync_mode="incremental",
        buckets=[5, 2],
    )
    pending = mgr.pending_sync_request("s1")
    assert pending.buckets == [5, 2]
    with patch(
        "socialhome.federation.sync_manager.SyncRtcSession",
        MagicMock(return_value=MagicMock(create_answer=AsyncMock(return_value="a"))),
    ):
        await mgr.apply_offer(
            sync_id="s1",
            sdp_offer="o",
            requester_instance_id="us",
            provider_instance_id="host",
            space_id="sp",
            sync_mode=pending.sync_mode,
            buckets=pending.buckets,
        )
    decision = await mgr.trigger_relay_sync("s1")
    assert decision.next_payload["buckets"] == [5, 2]
    assert "rows" not in decision.next_payload


async def test_the_relay_retry_carries_a_verified_fetch():
    """Sync pages Phase 3: the relay re-BEGIN asks the member household for
    the same rows (``rows: true`` + the ``have`` hint) as the first BEGIN,
    and records them for its own retry."""
    mgr = _mgr()
    mgr.record_sync_request(
        sync_id="s1",
        space_id="sp",
        provider_instance_id="member",
        sync_mode="incremental",
        buckets=[5],
        fetch_have="AAAAAAAAAAA",
    )
    pending = mgr.pending_sync_request("s1")
    assert pending.fetch_have == "AAAAAAAAAAA"
    with patch(
        "socialhome.federation.sync_manager.SyncRtcSession",
        MagicMock(return_value=MagicMock(create_answer=AsyncMock(return_value="a"))),
    ):
        await mgr.apply_offer(
            sync_id="s1",
            sdp_offer="o",
            requester_instance_id="us",
            provider_instance_id="member",
            space_id="sp",
            sync_mode=pending.sync_mode,
            buckets=pending.buckets,
            fetch_have=pending.fetch_have,
        )
    decision = await mgr.trigger_relay_sync("s1")
    payload = decision.next_payload
    assert (payload["buckets"], payload["rows"], payload["have"]) == (
        [5],
        True,
        "AAAAAAAAAAA",
    )
    retry = mgr.pending_sync_request(payload["sync_id"])
    assert retry is not None and retry.fetch_have == "AAAAAAAAAAA"


# ─── Sync status: is a stream of a space arriving? ─────────────────────────


def test_receiving_needs_a_chunk_that_moved_lately():
    mgr = SyncSessionManager(_FakeFedRepo())
    mgr.register_requester_https_session(
        sync_id="s1",
        space_id="sp",
        requester_instance_id="me",
        provider_instance_id="h",
    )
    now = mgr.get_session("s1").created_at + 1
    hosts = ["h"]
    # Registered before the BEGIN (a mesh host): no chunk yet, not running.
    assert not mgr.receiving("sp", "me", hosts, now=now)
    mgr.touch_session("s1", now=now)
    assert mgr.receiving("sp", "me", hosts, now=now + 10)
    assert not mgr.receiving("other", "me", hosts, now=now + 10)
    assert not mgr.receiving("sp", "someone-else", hosts, now=now + 10)
    assert not mgr.receiving("sp", "me", hosts, ignore_sync_id="s1", now=now + 10)
    # Idle past the window: no longer running.
    assert not mgr.receiving("sp", "me", hosts, now=now + RECEIVING_IDLE_S + 1)
    # The sentinel landed: the stream is over.
    mgr.get_session("s1").sentinel_landed = True
    assert not mgr.receiving("sp", "me", hosts, now=now + 10)


def test_receiving_counts_only_a_stream_from_an_acting_host():
    """A paired co-member's stream of the space is no "catching up": only
    a stream from a household acting as the space's host counts."""
    mgr = SyncSessionManager(_FakeFedRepo())
    mgr.register_requester_https_session(
        sync_id="s1",
        space_id="sp",
        requester_instance_id="me",
        provider_instance_id="co-member",
    )
    now = mgr.get_session("s1").created_at + 1
    mgr.touch_session("s1", now=now)
    assert not mgr.receiving("sp", "me", ["owner", "admin"], now=now + 10)
    assert mgr.receiving("sp", "me", ["owner", "co-member"], now=now + 10)
    assert not mgr.receiving("sp", "me", [], now=now + 10)


@pytest.mark.parametrize("sync_id", ["page:push", "a b", "", "x" * 129, "s/1"])
async def test_a_malformed_sync_id_is_refused(sync_id):
    """Security check 2, L4: a session id is the requester's word inside the
    content key's AAD; only letters, digits, ``_`` and ``-`` (≤ 128) — so it
    never takes a label another use seals under (``page:push``)."""
    mgr = SyncSessionManager(_FakeFedRepo())
    decision = await mgr.begin_session(
        sync_id=sync_id,
        space_id="sp",
        requester_instance_id="peer",
        provider_instance_id="me",
    )
    assert not decision.accepted and decision.reason == "malformed_sync_id"


async def test_close_all_closes_every_session_and_hands_back_its_drains():
    """F8 review: shutdown closes every sync session — the requester's
    chunk drain (``rtc_watcher``) is cancelled and returned to be awaited
    before the database it writes to closes."""
    mgr = SyncSessionManager(_FakeFedRepo())
    mgr.register_requester_https_session(
        sync_id="r1",
        space_id="sp",
        requester_instance_id="us",
        provider_instance_id="host",
    )
    mgr.register_requester_https_session(
        sync_id="r2",
        space_id="sp2",
        requester_instance_id="us",
        provider_instance_id="host",
    )
    drain = asyncio.create_task(asyncio.Event().wait())
    mgr.get_session("r1").rtc_watcher = drain
    watchers = mgr.close_all()
    assert watchers == [drain]
    await asyncio.gather(*watchers, return_exceptions=True)
    assert drain.cancelled()
    assert mgr.active_session_count() == 0
