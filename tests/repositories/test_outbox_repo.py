"""Tests for socialhome.repositories.outbox_repo and infrastructure.outbox_processor."""

from __future__ import annotations

import asyncio
import dataclasses
import time
from datetime import UTC, datetime, timedelta

import pytest

import socialhome.repositories.outbox_repo as outbox_mod
from socialhome.domain import federation_retention as fr
from socialhome.domain.federation import FederationEventType
from socialhome.domain.federation_retention import (
    CAPPED_DELETE_KEY_PREFIX,
    capped_delete_key,
    moment_delete_key,
    relayed_delete_prefix,
    relayed_moment_key,
    relayed_route_key,
)
from socialhome.domain.outbox import OutboxPayload, RelayedRowDropped
from socialhome.infrastructure.outbox_processor import (
    BACKOFF_SECONDS,
    MAX_ATTEMPTS,
    DeliveryOutcome,
    OutboxProcessor,
)
from socialhome.repositories.outbox_repo import SqliteOutboxRepo

POST_CREATED = FederationEventType.SPACE_POST_CREATED


async def _seed_peer(db, instance_id: str, *, status: str = "confirmed") -> None:
    """A minimal ``remote_instances`` row the outbox can queue against."""
    await db.enqueue(
        "INSERT INTO remote_instances(id, display_name, remote_identity_pk,"
        " key_self_to_remote, key_remote_to_self, remote_inbox_url,"
        " local_inbox_id, status) VALUES(?,?,?,?,?,?,?,?)",
        (
            instance_id,
            instance_id,
            "00" * 32,
            "k1",
            "k2",
            f"https://{instance_id}.invalid/inbox",
            f"inbox-{instance_id}",
            status,
        ),
    )


@pytest.fixture
async def env(tmp_dir):
    """Minimal env with an outbox repo over a real SQLite database."""
    from socialhome.crypto import derive_instance_id, generate_identity_keypair
    from socialhome.db.database import AsyncDatabase

    kp = generate_identity_keypair()
    iid = derive_instance_id(kp.public_key)
    db = AsyncDatabase(tmp_dir / "test.db", batch_timeout_ms=10)
    await db.startup()
    await db.enqueue(
        "INSERT INTO instance_identity(instance_id, identity_private_key,"
        " identity_public_key, routing_secret) VALUES(?,?,?,?)",
        (iid, kp.private_key.hex(), kp.public_key.hex(), "aa" * 32),
    )

    # The outbox only queues for a household we still hold a
    # ``remote_instances`` row for — seed the peers these tests address.
    for peer in ("peer", "gone", "kept", "other-peer", "peer-a", "peer-b", "peer-x"):
        await _seed_peer(db, peer)

    class Env:
        pass

    e = Env()
    e.db = db
    e.outbox_repo = SqliteOutboxRepo(db)
    yield e
    await db.shutdown()


async def test_outbox_full_cycle(env):
    """Enqueued entry appears in list_due; marking delivered DELETEs the row."""
    eid = await env.outbox_repo.enqueue(
        instance_id="peer",
        event_type=FederationEventType.SPACE_POST_CREATED,
        payload_json="{}",
    )
    due = await env.outbox_repo.list_due()
    assert len(due) == 1
    await env.outbox_repo.mark_delivered(eid)
    assert await env.outbox_repo.list_due() == []
    # mark_delivered now DELETEs the row outright — no 'delivered' tombstone
    # is left behind (nothing reads it; at-least-once is the receiver's 2xx).
    rows = await env.db.fetchall("SELECT id FROM federation_outbox WHERE id=?", (eid,))
    assert rows == []


async def test_outbox_processor_backoff(env):
    """Backoff schedule starts at 5s and caps at 4 hours."""
    assert BACKOFF_SECONDS[0] == 5
    assert BACKOFF_SECONDS[1] == 10
    assert BACKOFF_SECONDS[-1] == 14400


async def test_outbox_processor_max_attempts(env):
    """Entry transitions to 'failed' after MAX_ATTEMPTS delivery failures."""
    eid = await env.outbox_repo.enqueue(
        instance_id="peer-x",
        event_type=FederationEventType.DM_MESSAGE,
        payload_json="{}",
    )
    await env.db.enqueue(
        "UPDATE federation_outbox SET attempts=? WHERE id=?",
        (MAX_ATTEMPTS - 1, eid),
    )

    async def always_fail(entry):
        return DeliveryOutcome.TRANSIENT

    proc = OutboxProcessor(env.outbox_repo, always_fail, rng=lambda: 0.5)
    await proc.drain_once()

    rows = await env.db.fetchall(
        "SELECT status FROM federation_outbox WHERE id=?", (eid,)
    )
    assert rows[0]["status"] == "failed"


async def test_outbox_processor_exception_retry(env):
    """A delivery callback that raises is treated as a retry, not a crash."""
    eid = await env.outbox_repo.enqueue(
        instance_id="peer-x",
        event_type=FederationEventType.DM_MESSAGE,
        payload_json="{}",
    )

    async def raise_always(entry):
        raise RuntimeError("network error")

    proc = OutboxProcessor(env.outbox_repo, raise_always, rng=lambda: 0.5)
    count = await proc.drain_once()
    assert count == 1

    rows = await env.db.fetchall(
        "SELECT status, attempts FROM federation_outbox WHERE id=?", (eid,)
    )
    assert rows[0]["status"] == "pending"
    assert int(rows[0]["attempts"]) == 1


async def test_outbox_processor_lifecycle(env):
    """OutboxProcessor start and stop do not raise."""

    async def noop(entry):
        return DeliveryOutcome.SUCCESS

    proc = OutboxProcessor(
        env.outbox_repo,
        noop,
        poll_interval_seconds=0.01,
        rng=lambda: 0.5,
    )
    await proc.start()
    await asyncio.sleep(0.05)
    await proc.stop()


async def test_outbox_processor_drain(env):
    """drain_once delivers a pending entry and calls the callback exactly once."""
    eid = await env.outbox_repo.enqueue(
        instance_id="peer",
        event_type=FederationEventType.DM_MESSAGE,
        payload_json="{}",
    )
    delivered = []

    async def deliver(entry):
        delivered.append(entry.id)
        return DeliveryOutcome.SUCCESS

    proc = OutboxProcessor(env.outbox_repo, deliver, rng=lambda: 0.5)
    count = await proc.drain_once()
    assert count == 1 and delivered == [eid]


# ── §4.4.7 retention: default expires_at at enqueue ──────────────────────────


async def _expires_at(env, eid: str) -> str | None:
    rows = await env.db.fetchall(
        "SELECT expires_at FROM federation_outbox WHERE id=?", (eid,)
    )
    return rows[0]["expires_at"]


async def test_enqueue_never_drop_event_has_null_expiry(env):
    """A NEVER_DROP event (e.g. SPACE_MEMBER_BANNED) enqueues with NULL TTL."""
    eid = await env.outbox_repo.enqueue(
        instance_id="peer",
        event_type=FederationEventType.SPACE_MEMBER_BANNED,
        payload_json="{}",
    )
    assert await _expires_at(env, eid) is None


async def test_enqueue_ordinary_event_gets_seven_day_ttl(env):
    """An ordinary event enqueues with a ~7-day retention deadline."""
    now = datetime.now(UTC)
    eid = await env.outbox_repo.enqueue(
        instance_id="peer",
        event_type=FederationEventType.SPACE_POST_CREATED,
        payload_json="{}",
    )
    iso = await _expires_at(env, eid)
    assert iso is not None
    parsed = datetime.fromisoformat(iso)
    assert now + timedelta(days=6) < parsed < now + timedelta(days=8)


async def test_enqueue_explicit_expires_at_is_respected(env):
    """An explicit expires_at from the caller overrides the default policy."""
    eid = await env.outbox_repo.enqueue(
        instance_id="peer",
        event_type=FederationEventType.SPACE_POST_CREATED,
        payload_json="{}",
        expires_at="2030-01-01T00:00:00+00:00",
    )
    assert await _expires_at(env, eid) == "2030-01-01T00:00:00+00:00"


# ── §4.4.7 retention: expire_past_retention sweep ────────────────────────────


async def test_expire_past_retention_marks_expired_failed(env):
    """A pending row whose expires_at has passed is marked failed."""
    eid = await env.outbox_repo.enqueue(
        instance_id="peer",
        event_type=FederationEventType.SPACE_POST_CREATED,
        payload_json="{}",
        expires_at="2000-01-01T00:00:00+00:00",
    )
    count = await env.outbox_repo.expire_past_retention("2026-01-01T00:00:00+00:00")
    assert count == 1
    rows = await env.db.fetchall(
        "SELECT status FROM federation_outbox WHERE id=?", (eid,)
    )
    assert rows[0]["status"] == "failed"


async def test_expire_past_retention_skips_null_expiry(env):
    """A NEVER_DROP (NULL-expires) row is untouched even if ancient."""
    eid = await env.outbox_repo.enqueue(
        instance_id="peer",
        event_type=FederationEventType.SPACE_MEMBER_BANNED,
        payload_json="{}",
    )
    # Backdate created_at to prove age is irrelevant for NULL-expires rows.
    await env.db.enqueue(
        "UPDATE federation_outbox SET created_at='2000-01-01 00:00:00' WHERE id=?",
        (eid,),
    )
    count = await env.outbox_repo.expire_past_retention("2026-01-01T00:00:00+00:00")
    assert count == 0
    rows = await env.db.fetchall(
        "SELECT status FROM federation_outbox WHERE id=?", (eid,)
    )
    assert rows[0]["status"] == "pending"


# ── §4.4.7 retention: purge_terminal sweep ──────────────────────────────────


async def _seed_terminal(env, eid, *, status, stamp_col, stamp):
    """Insert a row directly in a terminal state with a deterministic
    terminal timestamp so the cutoff comparison doesn't rely on wall-clock."""
    await env.db.enqueue(
        "INSERT INTO federation_outbox(id, instance_id, event_type,"
        " payload_json, status, created_at) VALUES(?,?,?,?,?,?)",
        (eid, "peer", "SPACE_POST_CREATED", "{}", status, stamp),
    )
    await env.db.enqueue(
        f"UPDATE federation_outbox SET {stamp_col}=? WHERE id=?",
        (stamp, eid),
    )


async def test_purge_terminal_deletes_old_failed_keeps_new(env):
    """A failed row older than cutoff is purged; a newer one is kept."""
    await _seed_terminal(
        env,
        "old",
        status="failed",
        stamp_col="failed_at",
        stamp="2000-01-01T00:00:00+00:00",
    )
    await _seed_terminal(
        env,
        "new",
        status="failed",
        stamp_col="failed_at",
        stamp="2030-01-01T00:00:00+00:00",
    )
    n = await env.outbox_repo.purge_terminal("2026-01-01T00:00:00+00:00")
    assert n == 1
    ids = {r["id"] for r in await env.db.fetchall("SELECT id FROM federation_outbox")}
    assert ids == {"new"}


async def test_purge_terminal_reclaims_legacy_delivered(env):
    """A legacy 'delivered' row (pre-change backlog) past cutoff is reclaimed."""
    await _seed_terminal(
        env,
        "leg",
        status="delivered",
        stamp_col="delivered_at",
        stamp="2000-01-01T00:00:00+00:00",
    )
    n = await env.outbox_repo.purge_terminal("2026-01-01T00:00:00+00:00")
    assert n == 1
    rows = await env.db.fetchall("SELECT id FROM federation_outbox WHERE id='leg'")
    assert rows == []


async def test_purge_terminal_never_touches_pending(env):
    """A pending row is never purged, however old."""
    eid = await env.outbox_repo.enqueue(
        instance_id="peer",
        event_type=FederationEventType.SPACE_POST_CREATED,
        payload_json="{}",
    )
    await env.db.enqueue(
        "UPDATE federation_outbox SET created_at='2000-01-01T00:00:00+00:00'"
        " WHERE id=?",
        (eid,),
    )
    n = await env.outbox_repo.purge_terminal("2026-01-01T00:00:00+00:00")
    assert n == 0
    rows = await env.db.fetchall(
        "SELECT status FROM federation_outbox WHERE id=?", (eid,)
    )
    assert rows[0]["status"] == "pending"


async def test_purge_terminal_respects_limit(env):
    """With more eligible rows than ``limit``, only ``limit`` are deleted."""
    for i in range(5):
        await _seed_terminal(
            env,
            f"f{i}",
            status="failed",
            stamp_col="failed_at",
            stamp="2000-01-01T00:00:00+00:00",
        )
    n = await env.outbox_repo.purge_terminal("2026-01-01T00:00:00+00:00", limit=3)
    assert n == 3
    remaining = await env.db.fetchall("SELECT id FROM federation_outbox")
    assert len(remaining) == 2


# ── §4.4.7 back-pressure: per-peer pending cap + droppable eviction ──────────


async def _seed_pending(env, eid, *, instance_id, event_type, created_at):
    """Insert a pending outbox row with a deterministic created_at so eviction
    order (oldest-first) doesn't rely on wall-clock."""
    await env.db.enqueue(
        "INSERT INTO federation_outbox(id, instance_id, event_type,"
        " payload_json, status, created_at) VALUES(?,?,?,?,'pending',?)",
        (eid, instance_id, event_type.value, "{}", created_at),
    )


async def _pending_ids(env, instance_id):
    rows = await env.db.fetchall(
        "SELECT id FROM federation_outbox WHERE instance_id=? AND status='pending'",
        (instance_id,),
    )
    return {r["id"] for r in rows}


async def test_evict_oldest_droppable_removes_oldest_ordinary(env):
    """With three ordinary pending rows, the oldest is evicted first."""
    await _seed_pending(
        env,
        "o1",
        instance_id="peer",
        event_type=FederationEventType.SPACE_POST_CREATED,
        created_at="2026-01-01T00:00:00+00:00",
    )
    await _seed_pending(
        env,
        "o2",
        instance_id="peer",
        event_type=FederationEventType.SPACE_POST_CREATED,
        created_at="2026-01-02T00:00:00+00:00",
    )
    await _seed_pending(
        env,
        "o3",
        instance_id="peer",
        event_type=FederationEventType.SPACE_POST_CREATED,
        created_at="2026-01-03T00:00:00+00:00",
    )
    assert await env.outbox_repo.evict_oldest_droppable("peer") is True
    assert await _pending_ids(env, "peer") == {"o2", "o3"}
    # A 2nd call evicts the next-oldest.
    assert await env.outbox_repo.evict_oldest_droppable("peer") is True
    assert await _pending_ids(env, "peer") == {"o3"}


async def test_evict_oldest_droppable_skips_all_never_drop(env):
    """With only NEVER_DROP pending rows, nothing is evicted."""
    await _seed_pending(
        env,
        "n1",
        instance_id="peer",
        event_type=FederationEventType.SPACE_MEMBER_BANNED,
        created_at="2026-01-01T00:00:00+00:00",
    )
    await _seed_pending(
        env,
        "n2",
        instance_id="peer",
        event_type=FederationEventType.UNPAIR,
        created_at="2026-01-02T00:00:00+00:00",
    )
    assert await env.outbox_repo.evict_oldest_droppable("peer") is False
    assert await _pending_ids(env, "peer") == {"n1", "n2"}


async def test_evict_oldest_droppable_never_touches_never_drop(env):
    """In a mix, only the oldest *ordinary* row is evicted; NEVER_DROP survive
    even when they are older than the evicted ordinary row."""
    await _seed_pending(
        env,
        "n_old",
        instance_id="peer",
        event_type=FederationEventType.SPACE_MEMBER_BANNED,
        created_at="2026-01-01T00:00:00+00:00",
    )
    await _seed_pending(
        env,
        "o_mid",
        instance_id="peer",
        event_type=FederationEventType.SPACE_POST_CREATED,
        created_at="2026-01-02T00:00:00+00:00",
    )
    await _seed_pending(
        env,
        "o_new",
        instance_id="peer",
        event_type=FederationEventType.SPACE_POST_CREATED,
        created_at="2026-01-03T00:00:00+00:00",
    )
    assert await env.outbox_repo.evict_oldest_droppable("peer") is True
    # The older NEVER_DROP row is untouched; the oldest ordinary one is gone.
    assert await _pending_ids(env, "peer") == {"n_old", "o_new"}


async def test_evict_oldest_droppable_no_rows(env):
    """No pending rows ⇒ nothing evicted, returns False."""
    assert await env.outbox_repo.evict_oldest_droppable("peer") is False


async def test_enqueue_evicts_oldest_when_over_cap(env, monkeypatch):
    """At the per-peer cap, enqueue evicts the oldest droppable row and the
    newest is kept; count stays at the cap."""
    import socialhome.repositories.outbox_repo as outbox_mod

    monkeypatch.setattr(outbox_mod, "MAX_PENDING_PER_PEER", 3)

    ids = []
    for i in range(3):
        eid = await env.outbox_repo.enqueue(
            instance_id="peer",
            event_type=FederationEventType.SPACE_POST_CREATED,
            payload_json="{}",
            msg_id=f"e{i}",
        )
        ids.append(eid)
        # Deterministic ascending created_at so e0 is the oldest.
        await env.db.enqueue(
            "UPDATE federation_outbox SET created_at=? WHERE id=?",
            (f"2026-01-0{i + 1}T00:00:00+00:00", eid),
        )
    assert await env.outbox_repo.count_pending_for("peer") == 3

    newest = await env.outbox_repo.enqueue(
        instance_id="peer",
        event_type=FederationEventType.SPACE_POST_CREATED,
        payload_json="{}",
        msg_id="e_new",
    )
    # Stayed at the cap: oldest evicted, newest present.
    assert await env.outbox_repo.count_pending_for("peer") == 3
    pending = await _pending_ids(env, "peer")
    assert newest in pending
    assert "e0" not in pending  # oldest evicted


async def test_enqueue_cap_is_per_peer(env, monkeypatch):
    """A different peer's backlog is unaffected by another peer's cap."""
    import socialhome.repositories.outbox_repo as outbox_mod

    monkeypatch.setattr(outbox_mod, "MAX_PENDING_PER_PEER", 2)

    for i in range(2):
        await env.outbox_repo.enqueue(
            instance_id="peer-a",
            event_type=FederationEventType.SPACE_POST_CREATED,
            payload_json="{}",
            msg_id=f"a{i}",
        )
    # peer-b is independent.
    await env.outbox_repo.enqueue(
        instance_id="peer-b",
        event_type=FederationEventType.SPACE_POST_CREATED,
        payload_json="{}",
        msg_id="b0",
    )
    # Over cap for peer-a evicts only from peer-a.
    await env.outbox_repo.enqueue(
        instance_id="peer-a",
        event_type=FederationEventType.SPACE_POST_CREATED,
        payload_json="{}",
        msg_id="a2",
    )
    assert await env.outbox_repo.count_pending_for("peer-a") == 2
    assert await env.outbox_repo.count_pending_for("peer-b") == 1


async def test_enqueue_never_drop_inserted_even_over_cap(env, monkeypatch):
    """A NEVER_DROP enqueue when the backlog is entirely NEVER_DROP is still
    inserted (count exceeds the cap rather than dropping a security event)."""
    import socialhome.repositories.outbox_repo as outbox_mod

    monkeypatch.setattr(outbox_mod, "MAX_PENDING_PER_PEER", 2)

    for i in range(2):
        await env.outbox_repo.enqueue(
            instance_id="peer",
            event_type=FederationEventType.SPACE_MEMBER_BANNED,
            payload_json="{}",
            msg_id=f"n{i}",
        )
    assert await env.outbox_repo.count_pending_for("peer") == 2

    nid = await env.outbox_repo.enqueue(
        instance_id="peer",
        event_type=FederationEventType.UNPAIR,
        payload_json="{}",
        msg_id="n_new",
    )
    # Nothing droppable ⇒ the new NEVER_DROP row goes in over the cap.
    assert await env.outbox_repo.count_pending_for("peer") == 3
    assert nid in await _pending_ids(env, "peer")


async def test_enqueue_at_cap_with_ordinary_evicts_ordinary_for_never_drop(
    env, monkeypatch
):
    """A NEVER_DROP enqueue at cap with droppable rows present evicts the
    oldest ordinary row to make room (and is itself inserted)."""
    import socialhome.repositories.outbox_repo as outbox_mod

    monkeypatch.setattr(outbox_mod, "MAX_PENDING_PER_PEER", 2)

    for i in range(2):
        eid = await env.outbox_repo.enqueue(
            instance_id="peer",
            event_type=FederationEventType.SPACE_POST_CREATED,
            payload_json="{}",
            msg_id=f"o{i}",
        )
        await env.db.enqueue(
            "UPDATE federation_outbox SET created_at=? WHERE id=?",
            (f"2026-01-0{i + 1}T00:00:00+00:00", eid),
        )
    nid = await env.outbox_repo.enqueue(
        instance_id="peer",
        event_type=FederationEventType.SPACE_DISSOLVED,
        payload_json="{}",
        msg_id="n_new",
    )
    assert await env.outbox_repo.count_pending_for("peer") == 2
    pending = await _pending_ids(env, "peer")
    assert "o0" not in pending  # oldest ordinary evicted
    assert nid in pending


# ─── count_failed_for ──────────────────────────────────────────────────────


async def test_count_failed_for_is_zero_when_empty(env):
    """No rows at all ⇒ 0, not None."""
    assert await env.outbox_repo.count_failed_for("peer") == 0


async def test_count_failed_for_counts_only_failed_rows(env):
    """Only ``status='failed'`` rows count — pending is a different number.

    ``failed`` means permanently given up on (PERMANENT rejection or
    MAX_ATTEMPTS exhausted); those envelopes are never retried, which is
    exactly why the admin surface reports them apart from the backlog.
    """
    for i in range(3):
        await env.outbox_repo.enqueue(
            instance_id="peer",
            event_type=FederationEventType.SPACE_POST_CREATED,
            payload_json="{}",
            msg_id=f"f{i}",
        )
    await env.outbox_repo.enqueue(
        instance_id="peer",
        event_type=FederationEventType.SPACE_POST_CREATED,
        payload_json="{}",
        msg_id="p0",
    )
    for i in range(3):
        await env.outbox_repo.mark_failed(f"f{i}")

    assert await env.outbox_repo.count_failed_for("peer") == 3
    assert await env.outbox_repo.count_pending_for("peer") == 1


async def test_count_failed_for_is_per_instance(env):
    """Another peer's failures are not this peer's."""
    for iid in ("peer-a", "peer-b"):
        eid = await env.outbox_repo.enqueue(
            instance_id=iid,
            event_type=FederationEventType.SPACE_POST_CREATED,
            payload_json="{}",
            msg_id=f"{iid}-1",
        )
        await env.outbox_repo.mark_failed(eid)
    await env.outbox_repo.mark_failed(
        await env.outbox_repo.enqueue(
            instance_id="peer-a",
            event_type=FederationEventType.SPACE_POST_CREATED,
            payload_json="{}",
            msg_id="peer-a-2",
        )
    )

    assert await env.outbox_repo.count_failed_for("peer-a") == 2
    assert await env.outbox_repo.count_failed_for("peer-b") == 1


async def test_count_failed_for_ignores_delivered_rows(env):
    """A delivered row is DELETEd, so it can never inflate the failed count."""
    eid = await env.outbox_repo.enqueue(
        instance_id="peer",
        event_type=FederationEventType.SPACE_POST_CREATED,
        payload_json="{}",
    )
    await env.outbox_repo.mark_delivered(eid)
    assert await env.outbox_repo.count_failed_for("peer") == 0


async def test_delete_for_instance_purges_every_row_for_that_peer(env):
    """Unpair: rows for the peer can never be redelivered (the outbox needs
    its ``remote_instances`` row), NEVER_DROP included — and other peers'
    rows are untouched."""
    await env.outbox_repo.enqueue(
        instance_id="gone",
        event_type=FederationEventType.SPACE_POST_CREATED,
        payload_json="{}",
    )
    failed = await env.outbox_repo.enqueue(
        instance_id="gone",
        event_type=FederationEventType.UNPAIR,
        payload_json="{}",
    )
    await env.outbox_repo.mark_failed(failed)
    kept = await env.outbox_repo.enqueue(
        instance_id="kept",
        event_type=FederationEventType.SPACE_POST_CREATED,
        payload_json="{}",
    )
    await env.outbox_repo.delete_for_instance("gone")
    rows = await env.db.fetchall("SELECT id FROM federation_outbox")
    assert [r["id"] for r in rows] == [kept]


async def test_expedite_pulls_only_pending_rows_of_that_type_forward(env):
    """A tombstoned peer that just contacted us is back — its queued UNPAIR
    goes out on the next tick instead of waiting out a multi-hour backoff."""
    far = "2999-01-01T00:00:00+00:00"
    repo = env.outbox_repo
    unpair = await repo.enqueue(
        instance_id="peer",
        event_type=FederationEventType.UNPAIR,
        payload_json="{}",
    )
    other = await repo.enqueue(
        instance_id="peer",
        event_type=FederationEventType.SPACE_POST_CREATED,
        payload_json="{}",
    )
    elsewhere = await repo.enqueue(
        instance_id="other-peer",
        event_type=FederationEventType.UNPAIR,
        payload_json="{}",
    )
    for eid in (unpair, other, elsewhere):
        await repo.reschedule(eid, far, attempts=9)

    assert await repo.expedite("peer", FederationEventType.UNPAIR) is True

    due = {e.id for e in await repo.list_due(10)}
    assert due == {unpair}


async def test_expedite_is_a_no_op_once_the_row_is_already_due(env):
    """Debounce: a hostile ex-peer hammering our inbox must not turn every
    refused envelope into a DB write. Once the UNPAIR is due, a repeat
    nudge reads, finds nothing parked in the future, and writes nothing."""
    repo = env.outbox_repo
    eid = await repo.enqueue(
        instance_id="peer",
        event_type=FederationEventType.UNPAIR,
        payload_json="{}",
    )
    # Freshly queued = due now: nothing to pull forward.
    assert await repo.expedite("peer", FederationEventType.UNPAIR) is False
    await repo.reschedule(eid, "2999-01-01T00:00:00+00:00", attempts=3)
    assert await repo.expedite("peer", FederationEventType.UNPAIR) is True
    writes: list[str] = []
    real_enqueue = env.db.enqueue

    async def _spy(sql, *a, **kw):
        writes.append(sql)
        return await real_enqueue(sql, *a, **kw)

    env.db.enqueue = _spy
    try:
        assert await repo.expedite("peer", FederationEventType.UNPAIR) is False
    finally:
        env.db.enqueue = real_enqueue
    assert writes == []


async def test_enqueue_refuses_a_peer_that_is_gone(env):
    """Regression (unpair race): a send that looked the peer up, then
    awaited its transport while the admin unpaired it, must not leave a row
    behind once :meth:`delete_for_instance` + the ``remote_instances``
    delete have run. The outbox queues only for a household we still hold."""
    await env.db.enqueue("DELETE FROM remote_instances WHERE id='gone'")
    queued = await env.outbox_repo.enqueue(
        instance_id="gone",
        event_type=FederationEventType.SPACE_SYNC_OFFER,
        payload_json="{}",
    )
    assert queued is None
    rows = await env.db.fetchall(
        "SELECT id FROM federation_outbox WHERE instance_id='gone'"
    )
    assert rows == []


async def test_enqueue_to_unpair_tombstone_takes_only_the_unpair(env):
    """A tombstone (``status='unpairing'``) gets our UNPAIR and nothing
    else: an in-flight send that enqueues after the tombstone was built must
    not land a row the redelivery gate would only fail."""
    await _seed_peer(env.db, "tomb", status="unpairing")
    refused = await env.outbox_repo.enqueue(
        instance_id="tomb",
        event_type=FederationEventType.SPACE_SYNC_ICE,
        payload_json="{}",
    )
    unpair = await env.outbox_repo.enqueue(
        instance_id="tomb",
        event_type=FederationEventType.UNPAIR,
        payload_json="{}",
    )
    assert refused is None
    assert unpair is not None
    rows = await env.db.fetchall(
        "SELECT event_type FROM federation_outbox WHERE instance_id='tomb'"
    )
    assert [r["event_type"] for r in rows] == ["unpair"]


async def test_purge_orphaned_drops_rows_of_households_that_are_gone(env):
    """A crash between the ``remote_instances`` delete and the outbox purge
    leaves rows addressed to nobody: the sweep deletes them (any status),
    but keeps a tombstone's UNPAIR and every live peer's rows."""
    await _seed_peer(env.db, "tomb", status="unpairing")
    stranded = await env.outbox_repo.enqueue(
        instance_id="gone",
        event_type=FederationEventType.SPACE_POST_CREATED,
        payload_json="{}",
    )
    failed = await env.outbox_repo.enqueue(
        instance_id="gone",
        event_type=FederationEventType.SPACE_SYNC_OFFER,
        payload_json="{}",
    )
    await env.outbox_repo.mark_failed(failed)
    unpair = await env.outbox_repo.enqueue(
        instance_id="tomb",
        event_type=FederationEventType.UNPAIR,
        payload_json="{}",
    )
    kept = await env.outbox_repo.enqueue(
        instance_id="kept",
        event_type=FederationEventType.SPACE_POST_CREATED,
        payload_json="{}",
    )
    assert stranded and failed
    await env.db.enqueue("DELETE FROM remote_instances WHERE id='gone'")

    assert await env.outbox_repo.purge_orphaned() == 2
    rows = await env.db.fetchall("SELECT id FROM federation_outbox ORDER BY id")
    assert sorted(r["id"] for r in rows) == sorted([unpair, kept])
    assert await env.outbox_repo.purge_orphaned() == 0


async def test_delete_pending_of_types_drops_only_those_pending_rows(env):
    """§CP.F2: a guardian block supersedes queued profile / status envelopes
    for one household — other types, other peers and failed rows stay."""
    repo = env.outbox_repo
    stale = await repo.enqueue(
        instance_id="gone",
        event_type=FederationEventType.USER_UPDATED,
        payload_json="{}",
    )
    other_type = await repo.enqueue(
        instance_id="gone",
        event_type=FederationEventType.SPACE_POST_CREATED,
        payload_json="{}",
    )
    failed = await repo.enqueue(
        instance_id="gone",
        event_type=FederationEventType.USER_STATUS_UPDATED,
        payload_json="{}",
    )
    await repo.mark_failed(failed)
    other_peer = await repo.enqueue(
        instance_id="kept",
        event_type=FederationEventType.USER_UPDATED,
        payload_json="{}",
    )
    dropped = await repo.delete_pending_of_types(
        "gone",
        frozenset(
            {
                FederationEventType.USER_UPDATED,
                FederationEventType.USER_STATUS_UPDATED,
            }
        ),
    )
    assert dropped == 1
    rows = await env.db.fetchall("SELECT id FROM federation_outbox ORDER BY id")
    ids = {r["id"] for r in rows}
    assert stale not in ids
    assert {other_type, failed, other_peer} <= ids


async def test_delete_pending_of_no_types_is_a_noop(env):
    await env.outbox_repo.enqueue(
        instance_id="gone",
        event_type=FederationEventType.USER_UPDATED,
        payload_json="{}",
    )
    assert await env.outbox_repo.delete_pending_of_types("gone", frozenset()) == 0


# ── Latest-only state (supersede_key) ──────────────────────────────────────


async def test_supersede_key_keeps_only_the_latest_pending_row(env):
    """A peer offline while a person's location moves: before, one row per
    update (each later delivered, oldest first); now one — the latest."""
    repo = env.outbox_repo
    last = None
    for i in range(50):
        last = await repo.enqueue(
            instance_id="peer",
            event_type=FederationEventType.SPACE_LOCATION_UPDATED,
            payload_json=f'{{"n":{i}}}',
            supersede_key="location:s1:u1",
        )
    rows = await env.db.fetchall(
        "SELECT id, payload_json FROM federation_outbox WHERE instance_id='peer'"
    )
    assert [r["id"] for r in rows] == [last]
    assert rows[0]["payload_json"] == '{"n":49}'


async def test_supersede_key_is_per_key_and_per_peer(env):
    repo = env.outbox_repo
    for key in ("location:s1:u1", "location:s1:u2", "location:s2:u1"):
        for peer in ("peer-a", "peer-b"):
            for _ in range(3):
                await repo.enqueue(
                    instance_id=peer,
                    event_type=FederationEventType.SPACE_LOCATION_UPDATED,
                    payload_json="{}",
                    supersede_key=key,
                )
    assert await repo.count_pending_for("peer-a") == 3
    assert await repo.count_pending_for("peer-b") == 3


async def test_supersede_key_never_touches_unkeyed_or_failed_rows(env):
    repo = env.outbox_repo
    dm = await repo.enqueue(
        instance_id="peer",
        event_type=FederationEventType.DM_MESSAGE,
        payload_json="{}",
    )
    failed = await repo.enqueue(
        instance_id="peer",
        event_type=FederationEventType.USER_ONLINE,
        payload_json="{}",
        supersede_key="online:u1",
    )
    await repo.mark_failed(failed)
    newest = await repo.enqueue(
        instance_id="peer",
        event_type=FederationEventType.USER_OFFLINE,
        payload_json="{}",
        supersede_key="online:u1",
    )
    ids = {r["id"] for r in await env.db.fetchall("SELECT id FROM federation_outbox")}
    assert ids == {dm, failed, newest}


async def test_a_replaced_row_never_costs_a_dm_its_slot_at_the_cap(env, monkeypatch):
    """At the per-peer cap, a fresh location replaces its own stale row
    instead of evicting the oldest droppable row — a DM."""
    import socialhome.repositories.outbox_repo as outbox_mod

    monkeypatch.setattr(outbox_mod, "MAX_PENDING_PER_PEER", 2)
    repo = env.outbox_repo
    dm = await repo.enqueue(
        instance_id="peer",
        event_type=FederationEventType.DM_MESSAGE,
        payload_json="{}",
        msg_id="dm",
    )
    await env.db.enqueue(
        "UPDATE federation_outbox SET created_at='2026-01-01T00:00:00+00:00'"
        " WHERE id='dm'"
    )
    for _ in range(6):
        await repo.enqueue(
            instance_id="peer",
            event_type=FederationEventType.SPACE_LOCATION_UPDATED,
            payload_json="{}",
            supersede_key="location:s1:u1",
        )
    assert dm in await _pending_ids(env, "peer")
    assert await repo.count_pending_for("peer") == 2


async def test_queued_call_negotiation_expires_in_two_minutes(env):
    """Every ICE candidate is kept (each one is needed) — but none waits
    past the ringing window: before, 7 days each."""
    before = datetime.now(UTC)
    for i in range(5):
        await env.outbox_repo.enqueue(
            instance_id="peer",
            event_type=FederationEventType.CALL_ICE_CANDIDATE,
            payload_json="{}",
            msg_id=f"ice{i}",
        )
    rows = await env.db.fetchall(
        "SELECT expires_at FROM federation_outbox WHERE instance_id='peer'"
    )
    assert len(rows) == 5
    for r in rows:
        expires = datetime.fromisoformat(r["expires_at"])
        assert expires <= before + timedelta(minutes=2, seconds=5)


async def test_drop_superseded_removes_the_queued_older_state(env):
    """A newer state delivered directly makes the queued older one wrong —
    delivered later, it would overwrite the newer one at the peer."""
    repo = env.outbox_repo
    await repo.enqueue(
        instance_id="peer",
        event_type=FederationEventType.SPACE_LOCATION_UPDATED,
        payload_json="{}",
        supersede_key="location:s1:u1",
    )
    other = await repo.enqueue(
        instance_id="peer",
        event_type=FederationEventType.SPACE_LOCATION_UPDATED,
        payload_json="{}",
        supersede_key="location:s1:u2",
    )
    assert await repo.drop_superseded("peer", "location:s1:u1") == 1
    assert await repo.drop_superseded("peer", "location:s1:u1") == 0
    assert await _pending_ids(env, "peer") == {other}


async def _seed_keyed(env, eid, *, key, created_at, event_type=None):
    await env.db.enqueue(
        "INSERT INTO federation_outbox(id, instance_id, event_type,"
        " payload_json, status, created_at, supersede_key)"
        " VALUES(?,?,?,?,'pending',?,?)",
        (
            eid,
            "peer",
            (event_type or FederationEventType.MOMENT_DELETED).value,
            "{}",
            created_at,
            key,
        ),
    )


async def test_pending_rows_are_counted_by_key_prefix(env):
    MD = FederationEventType.MOMENT_DELETED
    for i, origin in enumerate(("x", "x", "y", "xy")):
        key = moment_delete_key(
            MD,
            {"moment_id": f"m{i}", "origin_instance_id": origin},
            own_instance_id="me",
        )
        await _seed_keyed(env, f"r{i}", key=key, created_at="2026-01-01T00:00:00+00:00")
    count = env.outbox_repo.count_pending_with_key_prefix
    assert await count("peer", relayed_delete_prefix("x")) == 2
    assert await count("peer", relayed_delete_prefix("y")) == 1
    assert await count("other-peer", relayed_delete_prefix("x")) == 0


async def test_eviction_takes_a_relayed_delete_before_our_own_events(env):
    """Adversarial review F2: at the per-peer cap, a delete we only relay goes
    before anything of our own — even an older one of ours."""
    MD = FederationEventType.MOMENT_DELETED
    await _seed_pending(
        env,
        "ours-old",
        instance_id="peer",
        event_type=FederationEventType.SPACE_POST_CREATED,
        created_at="2025-12-31T00:00:00+00:00",
    )
    await _seed_keyed(
        env,
        "our-delete",
        key=moment_delete_key(
            MD, {"moment_id": "m0", "origin_instance_id": "me"}, own_instance_id="me"
        ),
        created_at="2026-01-01T00:00:00+00:00",
    )
    await _seed_keyed(
        env,
        "relayed",
        key=moment_delete_key(
            MD, {"moment_id": "m1", "origin_instance_id": "x"}, own_instance_id="me"
        ),
        created_at="2026-01-03T00:00:00+00:00",
    )
    await _seed_keyed(
        env,
        "relayed-capped",
        key=capped_delete_key("x", "m2"),
        created_at="2026-01-02T00:00:00+00:00",
    )
    assert await env.outbox_repo.evict_oldest_droppable("peer") is True
    assert await env.outbox_repo.evict_oldest_droppable("peer") is True
    assert await _pending_ids(env, "peer") == {"ours-old", "our-delete"}
    assert await env.outbox_repo.evict_oldest_droppable("peer") is True
    assert await _pending_ids(env, "peer") == {"our-delete"}


async def test_eviction_takes_relayed_creates_and_totals_first_too(env):
    """v_96 (F5): strangers' moments and totals we only relay go before our
    own events, like relayed deletes — oldest of them first."""
    await _seed_pending(
        env,
        "ours-old",
        instance_id="peer",
        event_type=FederationEventType.SPACE_POST_CREATED,
        created_at="2025-12-31T00:00:00+00:00",
    )
    await _seed_keyed(
        env,
        "our-counts",
        key="moment-counts:m0",
        event_type=FederationEventType.MOMENT_REACTIONS_COUNTED,
        created_at="2025-12-30T00:00:00+00:00",
    )
    await _seed_keyed(
        env,
        "relayed-create",
        key=relayed_moment_key("create", "x", "m1"),
        event_type=FederationEventType.MOMENT_CREATED,
        created_at="2026-01-03T00:00:00+00:00",
    )
    await _seed_keyed(
        env,
        "relayed-totals",
        key=relayed_moment_key("counts", "x", "m1"),
        event_type=FederationEventType.MOMENT_REACTIONS_COUNTED,
        created_at="2026-01-04T00:00:00+00:00",
    )
    await _seed_keyed(
        env,
        "relayed-delete",
        key=moment_delete_key(
            FederationEventType.MOMENT_DELETED,
            {"moment_id": "m2", "origin_instance_id": "x"},
            own_instance_id="me",
        ),
        created_at="2026-01-02T00:00:00+00:00",
    )
    for left in (
        {"ours-old", "our-counts", "relayed-create", "relayed-totals"},
        {"ours-old", "our-counts", "relayed-totals"},
        {"ours-old", "our-counts"},
        {"ours-old"},
    ):
        assert await env.outbox_repo.evict_oldest_droppable("peer") is True
        assert await _pending_ids(env, "peer") == left


async def test_a_multi_enqueue_at_the_cap_evicts_a_relayed_moment_first(
    env, monkeypatch
):
    monkeypatch.setattr(outbox_mod, "MAX_PENDING_PER_PEER", 2)
    await _seed_pending(
        env,
        "ours-old",
        instance_id="peer",
        event_type=FederationEventType.SPACE_POST_CREATED,
        created_at="2025-12-31T00:00:00+00:00",
    )
    await _seed_keyed(
        env,
        "relayed-create",
        key=relayed_moment_key("create", "x", "m1"),
        event_type=FederationEventType.MOMENT_CREATED,
        created_at="2026-01-03T00:00:00+00:00",
    )
    await env.outbox_repo.enqueue_refs(
        instance_ids=["peer"],
        event_type=POST_CREATED,
        supersede_key=None,
        payload_ref=OutboxPayload(
            id="p-new",
            event_type=POST_CREATED,
            space_id="sp",
            payload_enc="x",
            msg_id="msg-new",
        ),
    )
    assert "relayed-create" not in await _pending_ids(env, "peer")
    assert "ours-old" in await _pending_ids(env, "peer")


async def _two_own_rows(env) -> None:
    for i in range(2):
        await _seed_pending(
            env,
            f"ours-{i}",
            instance_id="peer",
            event_type=FederationEventType.SPACE_POST_CREATED,
            created_at=f"2025-12-3{i}T00:00:00+00:00",
        )


@pytest.mark.parametrize(
    ("event_type", "key"),
    [
        (FederationEventType.MOMENT_CREATED, relayed_moment_key("create", "x", "m1")),
        (
            FederationEventType.MOMENT_REACTIONS_COUNTED,
            relayed_moment_key("counts", "x", "m1"),
        ),
    ],
)
async def test_a_relayed_row_never_evicts_one_of_our_own(
    env, monkeypatch, event_type, key
):
    """D: at the cap with only our own rows queued, a create or totals row we
    merely relay is dropped instead (``RelayedRowDropped``) — it may push out
    other relayed rows, never ours."""
    monkeypatch.setattr(outbox_mod, "MAX_PENDING_PER_PEER", 2)
    await _two_own_rows(env)
    with pytest.raises(RelayedRowDropped):
        await env.outbox_repo.enqueue(
            instance_id="peer",
            event_type=event_type,
            payload_json="{}",
            supersede_key=key,
        )
    assert await _pending_ids(env, "peer") == {"ours-0", "ours-1"}


async def test_a_relayed_delete_still_makes_room_at_the_cap(env, monkeypatch):
    """A relayed delete is content-free and already capped per origin
    (``MAX_LONG_LIVED_RELAYED_PER_ORIGIN``): it is never dropped for good —
    it still evicts the oldest row, as before."""
    monkeypatch.setattr(outbox_mod, "MAX_PENDING_PER_PEER", 2)
    await _two_own_rows(env)
    queued = await env.outbox_repo.enqueue(
        instance_id="peer",
        event_type=FederationEventType.MOMENT_DELETED,
        payload_json="{}",
        supersede_key=moment_delete_key(
            FederationEventType.MOMENT_DELETED,
            {"moment_id": "m1", "origin_instance_id": "x"},
            own_instance_id="me",
        ),
    )
    assert queued is not None
    assert await _pending_ids(env, "peer") == {"ours-1", queued}


async def test_a_relayed_row_evicts_an_older_relayed_one_at_the_cap(env, monkeypatch):
    monkeypatch.setattr(outbox_mod, "MAX_PENDING_PER_PEER", 2)
    await _seed_pending(
        env,
        "ours-0",
        instance_id="peer",
        event_type=FederationEventType.SPACE_POST_CREATED,
        created_at="2025-12-30T00:00:00+00:00",
    )
    await _seed_keyed(
        env,
        "relayed-old",
        key=relayed_moment_key("create", "x", "m0"),
        event_type=FederationEventType.MOMENT_CREATED,
        created_at="2026-01-03T00:00:00+00:00",
    )
    queued = await env.outbox_repo.enqueue(
        instance_id="peer",
        event_type=FederationEventType.MOMENT_CREATED,
        payload_json="{}",
        supersede_key=relayed_moment_key("create", "x", "m1"),
    )
    assert queued is not None
    assert await _pending_ids(env, "peer") == {"ours-0", queued}


async def test_a_relayed_multi_row_never_evicts_one_of_our_own(env, monkeypatch):
    monkeypatch.setattr(outbox_mod, "MAX_PENDING_PER_PEER", 2)
    await _two_own_rows(env)
    written = await env.outbox_repo.enqueue_refs(
        instance_ids=["peer", "peer-a"],
        event_type=POST_CREATED,
        supersede_key=relayed_moment_key("create", "x", "m1"),
        payload_ref=OutboxPayload(
            id="p-relayed",
            event_type=POST_CREATED,
            space_id="sp",
            payload_enc="x",
            msg_id="msg-relayed",
        ),
    )
    assert set(written) == {"peer-a"}  # not at the cap: queued
    assert await _pending_ids(env, "peer") == {"ours-0", "ours-1"}


async def test_relayed_deletes_past_an_origins_cap_are_queued_ordinary(
    env, monkeypatch
):
    """Adversarial review F2: a paired household signing deletes for made-up
    ids under its own origin gets at most MAX_LONG_LIVED_RELAYED_PER_ORIGIN of
    them queued 30 days for one peer — the rest in the ordinary class (7 days,
    given up at MAX_ATTEMPTS). Our own deletes stay long-lived past it."""
    monkeypatch.setattr(fr, "MAX_LONG_LIVED_RELAYED_PER_ORIGIN", 3)
    MD = FederationEventType.MOMENT_DELETED
    for i in range(5):
        for origin in ("mallory", "me"):
            await env.outbox_repo.enqueue(
                instance_id="peer",
                event_type=MD,
                payload_json="{}",
                supersede_key=moment_delete_key(
                    MD,
                    {"moment_id": f"m{i}", "origin_instance_id": origin},
                    own_instance_id="me",
                ),
            )
    rows = await env.db.fetchall(
        "SELECT supersede_key, expires_at FROM federation_outbox"
    )
    by_kind: dict[str, list[datetime]] = {}
    for r in rows:
        key = r["supersede_key"]
        kind = (
            "capped"
            if key.startswith(CAPPED_DELETE_KEY_PREFIX)
            else "relayed"
            if key.startswith(relayed_delete_prefix("mallory"))
            else "ours"
        )
        left = datetime.fromisoformat(r["expires_at"]) - datetime.now(UTC)
        by_kind.setdefault(kind, []).append(left)
    assert {k: len(v) for k, v in by_kind.items()} == {
        "relayed": 3,
        "capped": 2,
        "ours": 5,
    }
    for left in by_kind["relayed"] + by_kind["ours"]:
        assert left > timedelta(days=29)
    for left in by_kind["capped"]:
        assert timedelta(days=6) < left <= timedelta(days=7)


async def test_pending_rows_are_dropped_by_key_prefix(env):
    """A highlight's removal drops every envelope still queued for that
    highlight to that peer — every frame, any earlier removal — and nothing
    of another highlight, another peer, or an already-delivered row."""
    repo = env.outbox_repo
    HC = FederationEventType.HIGHLIGHT_CREATED
    HA = FederationEventType.HIGHLIGHT_FRAME_APPENDED
    for eid, key, ev in (
        ("f1", "highlight:h1:frame:f1", HC),
        ("f2", "highlight:h1:frame:f2", HA),
        ("rm", "highlight:h1:removed", FederationEventType.HIGHLIGHT_DELETED),
        ("done", "highlight:h1:frame:f3", HA),
        ("other", "highlight:h10:frame:f9", HA),
    ):
        await _seed_keyed(
            env, eid, key=key, created_at="2026-01-01T00:00:00+00:00", event_type=ev
        )
    await env.db.enqueue(
        "UPDATE federation_outbox SET status='delivered' WHERE id='done'"
    )
    assert await repo.drop_pending_with_key_prefix("peer", "highlight:h1:") == 3
    assert await repo.drop_pending_with_key_prefix("peer", "highlight:h1:") == 0
    assert await repo.drop_pending_with_key_prefix("other-peer", "highlight:h") == 0
    assert await _pending_ids(env, "peer") == {"other"}


# ── Migration 0145: one stored payload, per-recipient ref rows ─────────────


def _stored(pid: str = "p-1") -> OutboxPayload:
    return OutboxPayload(
        id=pid,
        event_type=FederationEventType.SPACE_POST_CREATED,
        space_id="sp-1",
        payload_enc="nonce:ciphertext",
    )


async def _enqueue_ref(env, peer: str, msg_id: str, pid: str = "p-1"):
    return await env.outbox_repo.enqueue(
        instance_id=peer,
        event_type=FederationEventType.SPACE_POST_CREATED,
        payload_json="",
        msg_id=msg_id,
        payload_ref=_stored(pid),
    )


async def _payload_ids(env) -> list[str]:
    rows = await env.db.fetchall("SELECT id FROM federation_outbox_payloads")
    return sorted(r["id"] for r in rows)


async def test_n_refs_share_one_stored_payload(env):
    for i, peer in enumerate(("peer-a", "peer-b", "peer-x")):
        assert await _enqueue_ref(env, peer, f"m-{i}") == f"m-{i}"
    assert await _payload_ids(env) == ["p-1"]
    due = await env.outbox_repo.list_due()
    assert {(e.instance_id, e.payload_id, e.space_id, e.payload_json) for e in due} == {
        ("peer-a", "p-1", "sp-1", ""),
        ("peer-b", "p-1", "sp-1", ""),
        ("peer-x", "p-1", "sp-1", ""),
    }
    assert await env.outbox_repo.get_payload("p-1") == _stored()
    assert await env.outbox_repo.get_payload("nope") is None


async def test_the_payload_goes_when_its_last_ref_is_delivered(env):
    await _enqueue_ref(env, "peer-a", "m-a")
    await _enqueue_ref(env, "peer-b", "m-b")
    await env.outbox_repo.mark_delivered("m-a")
    assert await _payload_ids(env) == ["p-1"]
    await env.outbox_repo.mark_delivered("m-b")
    assert await _payload_ids(env) == []


async def test_the_payload_goes_when_its_refs_are_purged(env):
    await _enqueue_ref(env, "peer-a", "m-a")
    await env.outbox_repo.mark_failed("m-a")
    assert await _payload_ids(env) == ["p-1"]  # kept for the 24 h grace
    future = (datetime.now(UTC) + timedelta(days=2)).isoformat()
    assert await env.outbox_repo.purge_terminal(future) == 1
    assert await _payload_ids(env) == []


async def test_the_payload_goes_when_its_peer_is_deleted(env):
    await _enqueue_ref(env, "peer-a", "m-a")
    await _enqueue_ref(env, "gone", "m-g", pid="p-2")
    await env.outbox_repo.delete_for_instance("peer-a")
    await env.db.enqueue("DELETE FROM remote_instances WHERE id='gone'")
    assert await env.outbox_repo.purge_orphaned() == 1
    assert await _payload_ids(env) == []


async def test_a_ref_refused_for_an_unpaired_peer_stores_no_payload(env):
    assert await _enqueue_ref(env, "never-paired", "m-n") is None
    assert await _payload_ids(env) == []


async def test_a_legacy_envelope_row_still_lists(env):
    await env.outbox_repo.enqueue(
        instance_id="peer",
        event_type=FederationEventType.DM_MESSAGE,
        payload_json='{"msg_id":"legacy"}',
        msg_id="legacy",
    )
    [entry] = await env.outbox_repo.list_due()
    assert entry.payload_id is None and entry.space_id is None
    assert entry.payload_json == '{"msg_id":"legacy"}'


async def test_a_multi_payload_and_its_refs_go_in_together(env):
    """v_91: a broadcast's multi payload — stored once with its ``msg_id``,
    one ref row per household still paired, in one transaction."""
    multi = dataclasses.replace(_stored("p-m"), msg_id="wire-1")
    written = await env.outbox_repo.enqueue_refs(
        instance_ids=["peer-a", "never-paired", "peer-b"],
        event_type=FederationEventType.SPACE_POST_CREATED,
        supersede_key=None,
        payload_ref=multi,
    )
    assert sorted(written) == ["peer-a", "peer-b"]
    assert await env.outbox_repo.get_payload("p-m") == multi
    due = await env.outbox_repo.list_due()
    assert {(e.id, e.instance_id, e.msg_id) for e in due} == {
        (written["peer-a"], "peer-a", "wire-1"),
        (written["peer-b"], "peer-b", "wire-1"),
    }


async def test_a_multi_payload_nobody_can_take_is_not_kept(env):
    written = await env.outbox_repo.enqueue_refs(
        instance_ids=["never-paired"],
        event_type=FederationEventType.SPACE_POST_CREATED,
        supersede_key=None,
        payload_ref=_stored("p-m"),
    )
    assert written == {}
    assert await _payload_ids(env) == []


async def test_list_due_leaves_out_busy_households(env):
    """The processor's busy recipients never fill a batch with their
    backlog: their rows are left out in SQL, not after the LIMIT."""
    for i in range(3):
        await _enqueue_ref(env, "peer-a", f"a-{i}")
    await _enqueue_ref(env, "peer-b", "b-0")
    due = await env.outbox_repo.list_due(1, exclude=frozenset({"peer-a"}))
    assert [e.id for e in due] == ["b-0"]
    assert len(await env.outbox_repo.list_due(10)) == 4


async def test_due_rows_tie_break_on_creation(env):
    """Rows due at the same instant come out oldest first, then in insert
    order — never in whatever order SQLite happens to scan."""
    for eid in ("x1", "x2", "x3"):
        await _enqueue_ref(env, "peer-a", eid)
    await env.db.enqueue(
        "UPDATE federation_outbox SET next_attempt_at='2000-01-01T00:00:00+00:00',"
        " created_at=CASE id WHEN 'x3' THEN '1999-01-01 00:00:00'"
        " ELSE '1999-06-01 00:00:00' END"
    )
    assert [e.id for e in await env.outbox_repo.list_due()] == ["x3", "x1", "x2"]


async def test_an_ungrouped_payload_lists_without_its_multi_id(env):
    """A multi payload the GFS refused goes per row: its rows list with no
    ``msg_id`` (never grouped again), while the stored payload keeps it for
    every per-row envelope and the FIFO."""
    written = await env.outbox_repo.enqueue_refs(
        instance_ids=["peer-a", "peer-b"],
        event_type=FederationEventType.SPACE_POST_CREATED,
        supersede_key=None,
        payload_ref=dataclasses.replace(_stored("p-m"), msg_id="wire-1"),
    )
    await env.outbox_repo.ungroup_payload("p-m")
    assert {e.msg_id for e in await env.outbox_repo.list_due()} == {None}
    assert (await env.outbox_repo.get_payload("p-m")).msg_id == "wire-1"
    assert sorted(written) == ["peer-a", "peer-b"]


# ── The v_91 ordering gate (list_due): one rule ─────────────────────────────
#
# A multi-event-type row to a space_session seat waits behind ANY older
# pending, unexpired row of that household; nothing else is ever gated.


async def _seat(env, *seats: str) -> None:
    for seat in seats:
        await _seed_peer(env.db, seat)
        await env.db.enqueue(
            "UPDATE remote_instances SET source='space_session' WHERE id=?", (seat,)
        )


async def _row(
    env,
    peer: str,
    eid: str,
    event_type: FederationEventType = FederationEventType.SPACE_POST_CREATED,
    **kw,
) -> str:
    """One per-row (single) outbox row of *event_type* to *peer*."""
    return await env.outbox_repo.enqueue(
        instance_id=peer,
        event_type=event_type,
        payload_json="{}",
        msg_id=eid,
        **kw,
    )


async def _multi(env, seats, pid: str, event_type) -> dict[str, str]:
    return await env.outbox_repo.enqueue_refs(
        instance_ids=list(seats),
        event_type=event_type,
        supersede_key=None,
        payload_ref=dataclasses.replace(
            _stored(pid), event_type=event_type, msg_id=f"wire-{pid}"
        ),
    )


async def _backoff(env, eid: str, minutes: int = 5) -> None:
    later = datetime.now(UTC) + timedelta(minutes=minutes)
    await env.outbox_repo.reschedule(eid, later.isoformat(), 1)


async def _due_ids(env) -> set[str]:
    return {e.id for e in await env.outbox_repo.list_due(1000)}


async def test_sync_and_key_exchange_rows_to_a_seat_are_never_held(env):
    """Matrix 1: rows outside MULTI_EVENT_TYPES never wait — a newcomer's
    catch-up chunk and a key exchange pass an older multi row in backoff."""
    await _seat(env, "seat-a", "seat-b")
    older = await _multi(env, ["seat-a", "seat-b"], "p-m", POST_CREATED)
    await _backoff(env, older["seat-a"])
    chunk = await _row(env, "seat-a", "chunk", FederationEventType.SPACE_SYNC_CHUNK)
    kex = await _row(env, "seat-a", "kex", FederationEventType.SPACE_KEY_EXCHANGE)
    assert await _due_ids(env) == {older["seat-b"], chunk, kex}


@pytest.mark.parametrize(
    "later_type",
    [FederationEventType.SPACE_POST_DELETED, FederationEventType.SPACE_POST_UPDATED],
)
async def test_a_multi_row_waits_behind_an_older_single_row_in_backoff(env, later_type):
    """Matrix 2: a delete (or update) never reaches a seat before its create,
    even when the create is a single row waiting out its backoff."""
    await _seat(env, "seat-a", "seat-b")
    create = await _row(env, "seat-a", "create")
    await _backoff(env, create)
    later = await _multi(env, ["seat-a", "seat-b"], "p-later", later_type)
    assert await _due_ids(env) == {later["seat-b"]}
    await env.outbox_repo.mark_delivered(create)
    assert await _due_ids(env) == set(later.values())


async def test_a_newer_multi_row_waits_behind_an_older_multi_row(env):
    await _seat(env, "seat-a", "seat-b")
    seats = ["seat-a", "seat-b"]
    create = await _multi(env, seats, "p-c", POST_CREATED)
    update = await _multi(env, seats, "p-u", FederationEventType.SPACE_POST_UPDATED)
    await _backoff(env, create["seat-a"])
    await env.outbox_repo.mark_delivered(create["seat-b"])
    assert await _due_ids(env) == {update["seat-b"]}


async def test_an_expired_older_row_does_not_gate(env):
    """Matrix 4: a row past its retention is gone for the gate too — the
    sweep will fail it, and nothing may wait on it until then."""
    await _seat(env, "seat-a", "seat-b")
    past = (datetime.now(UTC) - timedelta(minutes=1)).isoformat()
    await _row(env, "seat-a", "stale-single", expires_at=past)
    stale = await _multi(env, ["seat-a", "seat-b"], "p-old", POST_CREATED)
    await env.db.enqueue(
        "UPDATE federation_outbox SET expires_at=? WHERE id=?",
        (past, stale["seat-a"]),
    )
    fresh = await _row(env, "seat-a", "fresh", FederationEventType.SPACE_POST_UPDATED)
    assert await _due_ids(env) == {stale["seat-b"], fresh}


async def test_rows_to_a_paired_peer_are_never_gated(env):
    """Matrix 5: a paired peer's rows are never held, whatever older row it
    has pending."""
    create = await _multi(env, ["peer-a", "peer-b"], "p-c", POST_CREATED)
    await _backoff(env, create["peer-a"])
    single = await _row(env, "peer-a", "single-old")
    await _backoff(env, single)
    update = await _row(env, "peer-a", "update", FederationEventType.SPACE_POST_UPDATED)
    assert await _due_ids(env) == {create["peer-b"], update}


async def test_a_seat_s_oldest_row_is_always_handed_out(env):
    """Matrix 6: with every row due, a seat's oldest row goes, its later
    content rows wait, and each delivery frees the next — the gate can never
    deadlock."""
    await _seat(env, "seat-a")
    ids = [await _row(env, "seat-a", f"c{i}") for i in range(4)]
    for eid in ids:
        assert await _due_ids(env) == {eid}
        await env.outbox_repo.mark_delivered(eid)
    assert await _due_ids(env) == set()


async def test_a_pinned_never_drop_row_past_max_attempts_does_not_hold_the_seat(env):
    """A key exchange failing transient past MAX_ATTEMPTS is pinned at the
    ceiling backoff forever: it must not stay the seat's head, or every
    newer content row waits until it expires (7 days) and is lost."""
    await _seat(env, "seat-a")
    kex = await _row(env, "seat-a", "kex", FederationEventType.SPACE_KEY_EXCHANGE)
    later = datetime.now(UTC) + timedelta(hours=4)
    await env.outbox_repo.reschedule(kex, later.isoformat(), MAX_ATTEMPTS)
    assert not await env.outbox_repo.has_pending_row("seat-a")  # live goes live
    post = await _row(env, "seat-a", "post")
    assert await _due_ids(env) == {post}


async def test_a_pinned_multi_type_row_is_handed_out_behind_newer_rows(env):
    """A pinned NEVER_DROP multi type (a ban) left out of the heads is never
    held either — out of the ordering both ways, so it cannot deadlock."""
    await _seat(env, "seat-a")
    ban = await _row(env, "seat-a", "ban", FederationEventType.SPACE_MEMBER_BANNED)
    await env.outbox_repo.reschedule(
        ban, datetime.now(UTC).isoformat(), MAX_ATTEMPTS + 2
    )
    post = await _row(env, "seat-a", "post")
    assert await _due_ids(env) == {ban, post}


async def test_has_pending_row_counts_any_pending_unexpired_row(env):
    """The live path's half of the rule: a seat with any pending, unexpired
    row makes a live content send queue behind it."""
    await _seat(env, "seat-a")
    assert not await env.outbox_repo.has_pending_row("seat-a")
    past = (datetime.now(UTC) - timedelta(minutes=1)).isoformat()
    await _row(env, "seat-a", "stale", expires_at=past)
    assert not await env.outbox_repo.has_pending_row("seat-a")
    chunk = await _row(env, "seat-a", "chunk", FederationEventType.SPACE_SYNC_CHUNK)
    assert await env.outbox_repo.has_pending_row("seat-a")
    await env.outbox_repo.mark_delivered(chunk)
    assert not await env.outbox_repo.has_pending_row("seat-a")


async def test_list_due_cost_is_bounded_at_10_seats_by_1000_rows(env):
    """Matrix 6 (cost): each seat's oldest row is found once, through an
    index — not a NOT EXISTS per row. 10 seats × 1000 due rows list well
    under 0.5 s (≈ 5 ms measured)."""
    seats = [f"seat-{i}" for i in range(10)]
    await _seat(env, *seats)
    await env.db.transact(
        lambda conn: conn.executemany(
            "INSERT INTO federation_outbox(id, instance_id, event_type,"
            " payload_json, next_attempt_at) VALUES(?,?,?,?,?)",
            [
                (
                    f"{s}-{n}",
                    s,
                    POST_CREATED.value,
                    "{}",
                    "2000-01-01T00:00:00+00:00",
                )
                for s in seats
                for n in range(1000)
            ],
        )
    )
    started = time.perf_counter()
    due = await env.outbox_repo.list_due(500)
    elapsed = time.perf_counter() - started
    assert {e.id for e in due} == {f"{s}-0" for s in seats}
    assert elapsed < 0.5, f"list_due took {elapsed:.3f}s"
    plan = " | ".join(
        str(r[-1])
        for r in await env.db.fetchall(
            "EXPLAIN QUERY PLAN " + outbox_mod.LIST_DUE_SQL,
            outbox_mod.list_due_params(500, ()),
        )
    )
    # The heads are materialized once; the only correlated lookup is each
    # seat's head, an index search — none runs per outbox row.
    assert "MATERIALIZE heads" in plan, plan
    assert plan.count("CORRELATED") == 1, plan
    assert "SEARCH x USING INDEX idx_federation_outbox_instance" in plan, plan


async def test_a_500_seat_multi_enqueue_is_one_write_transaction(env):
    """v_91: room for 500 ref rows (supersede, per-peer cap) is made in the
    same one transaction that writes them — no read or write round trip per
    seat."""
    seats = [f"seat-{i:03d}" for i in range(500)]
    await env.db.transact(
        lambda conn: conn.executemany(
            "INSERT INTO remote_instances(id, display_name, remote_identity_pk,"
            " key_self_to_remote, key_remote_to_self, remote_inbox_url,"
            " local_inbox_id, status) VALUES(?,?,?,?,?,?,?, 'confirmed')",
            [(s, s, "00" * 32, "k1", "k2", "", f"inbox-{s}") for s in seats],
        )
    )
    writes: list[str] = []
    for name in (
        "enqueue",
        "enqueue_rowcount",
        "transact",
        "fetchone",
        "fetchall",
        "fetchval",
    ):
        real = getattr(env.db, name)

        def _counted(*a, _real=real, _name=name, **kw):
            writes.append(_name)
            return _real(*a, **kw)

        setattr(env.db, name, _counted)
    written = await env.outbox_repo.enqueue_refs(
        instance_ids=seats,
        event_type=FederationEventType.SPACE_LOCATION_UPDATED,
        supersede_key="location:s1:u1",
        payload_ref=dataclasses.replace(_stored("p-m"), msg_id="wire-1"),
    )
    assert len(written) == 500
    assert writes == ["transact"]


async def test_a_multi_enqueue_supersedes_and_makes_room_per_seat(env, monkeypatch):
    """The same room-making as :meth:`enqueue`, per seat: a seat's row of
    the same latest-only key is replaced; a seat at the cap loses its oldest
    droppable row; a seat whose backlog is all NEVER_DROP goes over it."""
    import socialhome.repositories.outbox_repo as outbox_mod

    monkeypatch.setattr(outbox_mod, "MAX_PENDING_PER_PEER", 2)
    repo = env.outbox_repo
    key = "location:s1:u1"
    stale = await repo.enqueue(
        instance_id="peer-x",
        event_type=FederationEventType.SPACE_LOCATION_UPDATED,
        payload_json="{}",
        supersede_key=key,
    )
    for i in range(2):
        await repo.enqueue(
            instance_id="peer-a",
            event_type=FederationEventType.SPACE_POST_CREATED,
            payload_json="{}",
            msg_id=f"a{i}",
        )
        await env.db.enqueue(
            "UPDATE federation_outbox SET created_at=? WHERE id=?",
            (f"2026-01-0{i + 1}T00:00:00+00:00", f"a{i}"),
        )
        await repo.enqueue(
            instance_id="peer-b",
            event_type=FederationEventType.SPACE_MEMBER_BANNED,
            payload_json="{}",
            msg_id=f"b{i}",
        )
    written = await repo.enqueue_refs(
        instance_ids=["peer-a", "peer-b", "peer-x"],
        event_type=FederationEventType.SPACE_LOCATION_UPDATED,
        supersede_key=key,
        payload_ref=dataclasses.replace(_stored("p-m"), msg_id="wire-1"),
    )
    assert stale not in await _pending_ids(env, "peer-x")
    assert await _pending_ids(env, "peer-x") == {written["peer-x"]}
    assert await _pending_ids(env, "peer-a") == {"a1", written["peer-a"]}
    assert await _pending_ids(env, "peer-b") == {"b0", "b1", written["peer-b"]}


# ── Sync status: what of a space still waits to go out (migration 0145) ────


async def test_count_pending_for_space_counts_each_item_once(env):
    repo = env.outbox_repo
    assert await repo.count_pending_for_space("sp-1") == 0
    # One post failed to reach three households: one item waiting.
    for peer in ("peer-a", "peer-b", "peer-x"):
        await _enqueue_ref(env, peer, f"m-{peer}")
    await _enqueue_ref(env, "peer-a", "m-2", pid="p-2")
    assert await repo.count_pending_for_space("sp-1") == 2
    assert await repo.count_pending_for_space("other-space") == 0
    # Delivered everywhere → no longer waiting.
    await repo.mark_delivered("m-2")
    assert await repo.count_pending_for_space("sp-1") == 1
    for peer in ("peer-a", "peer-b", "peer-x"):
        await repo.mark_failed(f"m-{peer}")
    assert await repo.count_pending_for_space("sp-1") == 0


async def test_count_pending_for_space_counts_content_only(env):
    """A queued SPACE_SYNC_BEGIN (and any other control traffic of the
    space — config, roster, keys) is no item of ours "waiting to send":
    while the host is offline one more would pile up every round."""
    repo = env.outbox_repo
    for i, event_type in enumerate(
        (
            FederationEventType.SPACE_SYNC_BEGIN,
            FederationEventType.SPACE_CONFIG_CHANGED,
        )
    ):
        await repo.enqueue(
            instance_id="peer-a",
            event_type=event_type,
            payload_json="",
            msg_id=f"ctl-{i}",
            payload_ref=OutboxPayload(
                id=f"ctl-{i}",
                event_type=event_type,
                space_id="sp-1",
                payload_enc="nonce:ciphertext",
            ),
        )
    assert await repo.count_pending_for_space("sp-1") == 0
    await _enqueue_ref(env, "peer-a", "m-post")
    assert await repo.count_pending_for_space("sp-1") == 1


async def test_a_post_with_its_picture_chunks_counts_once(env):
    """A picture post's bytes go as SPACE_MEDIA_BLOB chunks, each its own
    payload: the post counts once, through its post event, never per
    chunk."""
    repo = env.outbox_repo
    await _enqueue_ref(env, "peer-a", "m-post")
    for i in range(5):
        await repo.enqueue(
            instance_id="peer-a",
            event_type=FederationEventType.SPACE_MEDIA_BLOB,
            payload_json="",
            msg_id=f"blob-{i}",
            payload_ref=OutboxPayload(
                id=f"blob-{i}",
                event_type=FederationEventType.SPACE_MEDIA_BLOB,
                space_id="sp-1",
                payload_enc="nonce:ciphertext",
            ),
        )
    assert await repo.count_pending_for_space("sp-1") == 1


# ── "Not sent yet": which households still wait for each stored payload ────


async def _targets(env, space_id="sp-1", event_type=None, **kw):
    return {
        p.id: households
        for p, households in await env.outbox_repo.pending_targets_for_space(
            space_id,
            event_type or FederationEventType.SPACE_POST_CREATED,
            **kw,
        )
    }


async def test_pending_targets_for_space_lists_each_payload_with_its_households(env):
    repo = env.outbox_repo
    assert await _targets(env) == {}
    for peer in ("peer-a", "peer-b"):
        await _enqueue_ref(env, peer, f"m-{peer}")
    await _enqueue_ref(env, "peer-a", "m-2", pid="p-2")
    assert await _targets(env) == {
        "p-1": frozenset({"peer-a", "peer-b"}),
        "p-2": frozenset({"peer-a"}),
    }
    # A delivered row leaves: that household has the item.
    await repo.mark_delivered("m-peer-b")
    assert (await _targets(env))["p-1"] == frozenset({"peer-a"})
    # Another space or event type: not listed; a failed row is no wait.
    assert await _targets(env, "other-space") == {}
    assert (
        await _targets(env, event_type=FederationEventType.SPACE_COMMENT_CREATED) == {}
    )
    await repo.mark_failed("m-2")
    assert set(await _targets(env)) == {"p-1"}


async def test_pending_targets_for_space_is_bounded(env):
    for i in range(5):
        await _enqueue_ref(env, "peer-a", f"m-{i}", pid=f"p-{i}")
    assert len(await _targets(env, limit=3)) == 3


async def test_count_pending_for_leaves_out_the_types_asked(env):
    for et in (
        FederationEventType.SPACE_INSTANCE_LEFT,
        FederationEventType.INSTANCE_CAPABILITIES_UPDATED,
    ):
        await env.outbox_repo.enqueue(
            instance_id="peer", event_type=et, payload_json="{}"
        )
    caps = FederationEventType.INSTANCE_CAPABILITIES_UPDATED.value
    left = FederationEventType.SPACE_INSTANCE_LEFT.value
    assert await env.outbox_repo.count_pending_for("peer") == 2
    assert (
        await env.outbox_repo.count_pending_for("peer", except_types=frozenset()) == 2
    )
    assert (
        await env.outbox_repo.count_pending_for("peer", except_types=frozenset({caps}))
        == 1
    )
    assert (
        await env.outbox_repo.count_pending_for(
            "peer", except_types=frozenset({caps, left})
        )
        == 0
    )


async def test_at_the_cap_a_relayed_route_leg_goes_before_our_own_rows(
    env, monkeypatch
):
    """A ``SPACE_ROUTED`` / ``SPACE_ROUTE_STALE`` leg we only pass on for
    another origin is keyed under the relayed-route prefix, so at the
    per-peer cap it is evicted before any row of our own — even an older
    one — on the single-row and the multi-row path alike."""
    monkeypatch.setattr(outbox_mod, "MAX_PENDING_PER_PEER", 3)
    await _seed_pending(
        env,
        "ours-old",
        instance_id="peer",
        event_type=FederationEventType.SPACE_POST_CREATED,
        created_at="2025-12-31T00:00:00+00:00",
    )
    await _seed_keyed(
        env,
        "relayed-leg",
        key=relayed_route_key("leg-1"),
        event_type=FederationEventType.SPACE_ROUTED,
        created_at="2026-01-02T00:00:00+00:00",
    )
    await _seed_pending(
        env,
        "ours-new",
        instance_id="peer",
        event_type=FederationEventType.SPACE_POST_CREATED,
        created_at="2026-01-03T00:00:00+00:00",
    )
    newest = await env.outbox_repo.enqueue(
        instance_id="peer",
        event_type=FederationEventType.SPACE_POST_CREATED,
        payload_json="{}",
        msg_id="ours-newest",
    )
    assert await _pending_ids(env, "peer") == {"ours-old", "ours-new", newest}
    # A transit leg at the cap with no relayed row left is refused, never
    # evicting one of our own rows (the relay then hop_down-nacks it, so its
    # origin re-routes). Only pure transit carries this key: a leg of a space
    # we are in (members are equal on any path) is an ordinary row.
    with pytest.raises(RelayedRowDropped):
        await env.outbox_repo.enqueue(
            instance_id="peer",
            event_type=FederationEventType.SPACE_ROUTED,
            payload_json="{}",
            msg_id="relayed-leg-2",
            supersede_key=relayed_route_key("leg-2"),
        )
    assert await _pending_ids(env, "peer") == {"ours-old", "ours-new", newest}


async def test_at_the_cap_our_multi_row_send_evicts_a_newer_transit_leg_first(
    env, monkeypatch
):
    """The multi-row path (``enqueue_refs`` → ``_make_room_for``): our own
    row at the cap evicts a relayed route leg — even the NEWEST row —
    before an older row of our own."""
    monkeypatch.setattr(outbox_mod, "MAX_PENDING_PER_PEER", 2)
    await _seed_pending(
        env,
        "ours-old",
        instance_id="peer",
        event_type=FederationEventType.SPACE_POST_CREATED,
        created_at="2025-12-31T00:00:00+00:00",
    )
    await _seed_keyed(
        env,
        "relayed-leg",
        key=relayed_route_key("leg-1"),
        event_type=FederationEventType.SPACE_ROUTED,
        created_at="2026-01-02T00:00:00+00:00",
    )
    written = await env.outbox_repo.enqueue_refs(
        instance_ids=["peer"],
        event_type=FederationEventType.SPACE_POST_CREATED,
        supersede_key=None,
        payload_ref=_stored("p-ours"),
    )
    assert await _pending_ids(env, "peer") == {"ours-old", written["peer"]}


def test_two_relayed_route_legs_never_share_a_key():
    """A key is latest-only per peer: two legs must never collapse."""
    assert relayed_route_key("a") != relayed_route_key("b")
    assert relayed_route_key("a").startswith(fr.EVICT_FIRST_KEY_PREFIXES)
