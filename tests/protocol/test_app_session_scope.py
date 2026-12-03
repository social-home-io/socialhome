"""Release-blocker protocol tests: an app session belongs to the household that opened it.

Marked ``@pytest.mark.security``.

``APP_SESSION`` / ``APP_MESSAGE`` carry a bare ``session_id``. The rule
these tests encode, against the real application registry and SQLite:

    A per-user invite names a user of the sending household. A pending
    invite is only ever refreshed by the household that opened it, and a
    household cannot suppress another household's invite by sending the
    same session id first. A household that addresses people (v_18+) never
    falls back to the whole-household fan-out, an unresolvable addressee
    reaches nobody, and the fan-out left for older peers honours blocks.
"""

from __future__ import annotations

from datetime import UTC, datetime
from types import MappingProxyType

import pytest

from socialhome.app import create_app
from socialhome.app_keys import (
    app_federation_service_key,
    db_key,
    federation_service_key,
    notification_delivery_key,
)
from socialhome.config import Config
from socialhome.domain.apps import AppContactNotFoundError, AppManifest, InstalledApp
from socialhome.domain.federation import FederationEvent, FederationEventType
from socialhome.infrastructure.ws_manager import WebSocketManager
from socialhome.repositories.app_repo import SqliteAppRepo

pytestmark = pytest.mark.security

FET = FederationEventType

PEER = "peer-alice"
OTHER = "peer-eve"
LEGACY = "peer-old"  # an older household: household-addressed app traffic


def _config(tmp_dir) -> Config:
    return Config(
        data_dir=str(tmp_dir),
        db_path=str(tmp_dir / "apps.db"),
        media_path=str(tmp_dir / "media"),
        apps_path=str(tmp_dir / "apps"),
        mode="standalone",
        log_level="ERROR",
        db_write_batch_timeout_ms=10,
        platform_options=MappingProxyType(
            {"standalone": MappingProxyType({"external_url": "https://test.example"})},
        ),
    )


async def _seed_peer(
    db, instance_id: str, user_id: str, username: str, proto_version: int = 33
) -> None:
    await db.enqueue(
        "INSERT INTO remote_instances(id, display_name, remote_identity_pk,"
        " key_self_to_remote, key_remote_to_self, remote_inbox_url,"
        " local_inbox_id, status, source, proto_version)"
        " VALUES(?,?,?,?,?,?,?,?,?,?)",
        (
            instance_id,
            instance_id,
            "00" * 32,
            "k1",
            "k2",
            f"https://{instance_id}/wh",
            f"wh-{instance_id}",
            "confirmed",
            "manual",
            proto_version,
        ),
    )
    await db.enqueue(
        "INSERT INTO remote_users(user_id, instance_id, remote_username,"
        " display_name) VALUES(?,?,?,?)",
        (user_id, instance_id, username, username),
    )


@pytest.fixture
async def env(aiohttp_client, tmp_dir, monkeypatch):
    app = create_app(_config(tmp_dir))
    await aiohttp_client(app)
    db = app[db_key]
    await db.enqueue(
        "INSERT INTO users(username, user_id, display_name) VALUES(?,?,?)",
        ("bob", "u-bob", "Bob"),
    )
    await _seed_peer(db, PEER, "u-alice", "alice")
    await _seed_peer(db, OTHER, "u-eve", "eve")
    await _seed_peer(db, LEGACY, "u-olga", "olga", proto_version=1)
    await db.enqueue(
        "INSERT INTO users(username, user_id, display_name) VALUES(?,?,?)",
        ("carl", "u-carl", "Carl"),
    )
    # Carl blocked Olga.
    await db.enqueue(
        "INSERT INTO user_blocks(blocker_user_id, blocked_user_id) VALUES(?,?)",
        ("u-carl", "u-olga"),
    )
    await SqliteAppRepo(db).install(
        InstalledApp(
            app_id="chess",
            name="Chess",
            version="1.0.0",
            enabled=True,
            manifest=AppManifest(
                entry="index.html", icon=None, capabilities=("storage", "federation")
            ),
            bundle_path="apps/chess/1.0.0",
            bundle_sha256="ab" * 32,
            source_url="https://example/chess.tgz",
            installed_by=None,
            installed_at="2026-06-02T00:00:00+00:00",
        )
    )
    frames.clear()

    async def _to_user(_self, user_id, payload):
        frames.append(user_id)
        return 1

    async def _to_users(_self, user_ids, payload):
        frames.extend(user_ids)
        return len(user_ids)

    monkeypatch.setattr(WebSocketManager, "broadcast_to_user", _to_user)
    monkeypatch.setattr(WebSocketManager, "broadcast_to_users", _to_users)
    return app, db


#: Local users an ``app.message`` frame was delivered to, in order.
frames: list[str] = []


async def _pending(db) -> list[tuple]:
    rows = await db.fetchall(
        "SELECT session_id, user_id, from_instance, from_user"
        " FROM app_pending_sessions ORDER BY 1, 3",
        (),
    )
    return [tuple(r) for r in rows]


async def _open(
    app, *, sender, from_user, session_id="sess-1", verb="open", reason=None
) -> None:
    payload = {
        "app_id": "chess",
        "session_id": session_id,
        "verb": verb,
        "to_user": "bob",
    }
    if reason is not None:
        payload["reason"] = reason
    if from_user is not None:
        payload["from_user"] = from_user
    handlers = app[federation_service_key]._event_registry.handlers_for(FET.APP_SESSION)
    assert handlers
    for handler in handlers:
        await handler(
            FederationEvent(
                msg_id=f"m-{sender}-{session_id}",
                event_type=FET.APP_SESSION,
                from_instance=sender,
                to_instance="us",
                timestamp=datetime.now(UTC).isoformat(),
                payload=payload,
            )
        )


@pytest.mark.parametrize(
    "from_user",
    [
        pytest.param(None, id="no initiator"),
        pytest.param("eve", id="another household's user"),
        pytest.param("bob", id="a local member"),
    ],
)
async def test_per_user_invite_must_name_a_user_of_the_sender(env, from_user):
    app, db = env
    await _open(app, sender=PEER, from_user=from_user)
    assert await _pending(db) == []


async def test_another_household_cannot_take_over_a_pending_invite(env):
    app, db = env
    await _open(app, sender=PEER, from_user="alice")
    before = await _pending(db)
    assert before == [("sess-1", "u-bob", PEER, "alice")]
    await _open(app, sender=OTHER, from_user="eve")
    assert await _pending(db) == before


async def test_an_early_copy_from_another_household_does_not_suppress_the_invite(
    env,
):
    app, db = env
    await _open(app, sender=OTHER, from_user="alice")  # not OTHER's user: refused
    await _open(app, sender=PEER, from_user="alice")
    assert await _pending(db) == [("sess-1", "u-bob", PEER, "alice")]


async def test_another_household_cannot_withdraw_a_pending_invite(env):
    """A close only withdraws an invite for the household and person that
    opened it — another household naming the same session changes nothing."""
    app, db = env
    await _open(app, sender=PEER, from_user="alice")
    await _open(app, sender=OTHER, from_user="eve", verb="close")
    await _open(app, sender=OTHER, from_user="alice", verb="close")  # not OTHER's
    assert await _pending(db) == [("sess-1", "u-bob", PEER, "alice")]
    await _open(app, sender=PEER, from_user="alice", verb="close")
    assert await _pending(db) == []


async def _message(app, *, sender, **fields) -> None:
    payload = {"app_id": "chess", "session_id": "sess-1", "data": {"m": 1}, **fields}
    handlers = app[federation_service_key]._event_registry.handlers_for(FET.APP_MESSAGE)
    for handler in handlers:
        await handler(
            FederationEvent(
                msg_id=f"msg-{sender}",
                event_type=FET.APP_MESSAGE,
                from_instance=sender,
                to_instance="us",
                timestamp=datetime.now(UTC).isoformat(),
                payload=payload,
            )
        )


async def test_an_addressing_household_never_reaches_the_whole_household(env):
    app, _ = env
    await _message(app, sender=PEER, from_user="alice")
    assert frames == []


async def test_an_unresolvable_addressee_reaches_nobody(env):
    app, _ = env
    await _message(app, sender=PEER, from_user="alice", to_user="ghost")
    assert frames == []


async def test_the_older_household_fan_out_honours_blocks(env):
    app, _ = env
    await _message(app, sender=LEGACY, from_user="olga")
    assert "u-carl" not in frames
    assert "u-bob" in frames


async def test_an_addressed_message_reaches_its_user_only_in_a_game_they_play(env):
    """D3: a move reaches the person's app only in a session this household
    knows they play with that very sender — never a made-up one."""
    app, _ = env
    await _message(app, sender=PEER, from_user="alice", to_user="bob")
    assert frames == []
    svc = app[app_federation_service_key]
    target = {"instance_id": PEER, "user_ref": "alice", "is_local": False}
    await svc._know_game("chess", "u-bob", "sess-1", PEER, target)
    await _message(app, sender=PEER, from_user="alice", to_user="bob")
    assert frames == ["u-bob"]
    # Someone else of that household on the same session id: nothing.
    frames.clear()
    await _message(app, sender=OTHER, from_user="eve", to_user="bob")
    assert frames == []


async def _guardian_block_bob_from_alice(db) -> None:
    await db.enqueue(
        "UPDATE users SET child_protection_enabled=1, is_minor=1, declared_age=12"
        " WHERE user_id='u-bob'",
        (),
    )
    # A protected account is hidden until an admin allows it (owner
    # 2026-12-02): Bob is allowed on every paired household.
    await db.enqueue(
        "INSERT OR REPLACE INTO peer_user_visibility(instance_id, user_id, visible)"
        " SELECT id, 'u-bob', 1 FROM remote_instances"
    )
    await db.enqueue(
        "INSERT INTO cp_minor_blocks(minor_user_id, blocked_user_id, blocked_by)"
        " VALUES(?,?,?)",
        ("u-bob", "u-alice", "u-carl"),
    )


async def test_a_guardian_blocked_household_user_never_reaches_the_protected_minor(
    env,
):
    """§CP.F2 on the real wiring: a guardian-blocked remote adult's invite and
    moves reach the protected minor through no path — no frame, no pending
    invite — while an unblocked sender still gets through."""
    app, db = env
    await _guardian_block_bob_from_alice(db)
    await _open(app, sender=PEER, from_user="alice")
    await _message(app, sender=PEER, from_user="alice", to_user="bob")
    assert frames == []
    assert await _pending(db) == []
    await _open(app, sender=OTHER, from_user="eve", session_id="sess-2")
    assert await _pending(db) == [("sess-2", "u-bob", OTHER, "eve")]


async def test_a_protected_minor_cannot_open_or_message_a_guardian_blocked_user(
    env,
):
    """Outbound: the protected minor's contact list drops the blocked adult
    and a crafted target to them is refused before anything is sent."""
    app, db = env
    await _guardian_block_bob_from_alice(db)
    svc = app[app_federation_service_key]
    refs = {
        c["user_ref"]
        for c in await svc.list_invitable(app_id="chess", self_user_id="u-bob")
    }
    assert "alice" not in refs and "eve" in refs
    target = {"instance_id": PEER, "user_ref": "alice", "is_local": False}
    with pytest.raises(AppContactNotFoundError):
        await svc.open_session(app_id="chess", target=target, actor_user_id="u-bob")
    # Not even in a game from before the block.
    await svc._know_game("chess", "u-bob", "s", PEER, target)
    with pytest.raises(AppContactNotFoundError):
        await svc.send_message(
            app_id="chess",
            target=target,
            session_id="s",
            payload={},
            actor_user_id="u-bob",
        )


# ─── The mailbox (D11): only a session's other side fills it ─────────────


async def _held(db) -> list[tuple]:
    rows = await db.fetchall(
        "SELECT session_id, user_id, held_json FROM app_pending_sessions"
        " WHERE held_json IS NOT NULL ORDER BY 1",
        (),
    )
    return [tuple(r) for r in rows]


async def _bells(db, ntype: str) -> int:
    return int(
        await db.fetchval(
            "SELECT COUNT(*) FROM notifications WHERE type = ?", (ntype,), default=0
        )
    )


async def test_only_the_other_side_of_a_known_session_fills_the_mailbox(env):
    """A message is kept for a closed app only in a session this household
    knows for the addressee, and only from the household and person on
    its other side — another household (or another person) naming the
    session id, or a made-up session, stores nothing."""
    app, db = env
    await _open(app, sender=PEER, from_user="alice")
    await _message(app, sender=OTHER, from_user="eve", to_user="bob")
    await _message(app, sender=PEER, from_user="alice", to_user="bob", session_id="x")
    assert await _held(db) == []
    await _message(app, sender=PEER, from_user="alice", to_user="bob")
    assert [(s, u) for s, u, _ in await _held(db)] == [("sess-1", "u-bob")]


async def test_another_household_cannot_fake_a_decline(env):
    """A decline rings the challenger's bell only from the person they
    invited: anyone else's "declined" close is neither kept nor shown."""
    app, db = env
    sid = await app[app_federation_service_key].open_session(
        app_id="chess",
        target={"instance_id": PEER, "user_ref": "alice", "is_local": False},
        actor_user_id="u-bob",
    )
    for sender, user in ((OTHER, "eve"), (OTHER, "alice"), (PEER, "eve")):
        await _open(
            app,
            sender=sender,
            from_user=user,
            session_id=sid,
            verb="close",
            reason="declined",
        )
    assert await _held(db) == []
    assert await _bells(db, "app_challenge_declined") == 0
    # The person Bob invited: kept for his app.
    await _open(
        app,
        sender=PEER,
        from_user="alice",
        session_id=sid,
        verb="close",
        reason="declined",
    )
    assert [(s, u) for s, u, _ in await _held(db)] == [(sid, "u-bob")]


async def test_a_guardian_blocked_sender_never_fills_the_mailbox(env):
    app, db = env
    await _open(app, sender=PEER, from_user="alice")
    await _guardian_block_bob_from_alice(db)
    await _message(app, sender=PEER, from_user="alice", to_user="bob")
    assert await _held(db) == []


async def _ended(app, *, sender: str, entries: list[dict]) -> None:
    """An inbound ``APP_SESSION {verb: "close", reason: "ended"}`` (v_72)."""
    handlers = app[federation_service_key]._event_registry.handlers_for(FET.APP_SESSION)
    for handler in handlers:
        await handler(
            FederationEvent(
                msg_id=f"m-ended-{sender}-{len(entries)}",
                event_type=FET.APP_SESSION,
                from_instance=sender,
                to_instance="us",
                timestamp=datetime.now(UTC).isoformat(),
                payload={
                    "app_id": "chess",
                    "verb": "close",
                    "reason": "ended",
                    "sessions": entries,
                },
            )
        )


async def test_only_the_other_side_can_end_a_game(env):
    """D9 (v_72): an "ended" close ends a game only from the household and
    person on its other side. Another household — or another person of the
    right one, or an entry addressed to someone who doesn't play it —
    holds nothing, rings no bell and leaves the game as it was."""
    app, db = env
    sid = await app[app_federation_service_key].open_session(
        app_id="chess",
        target={"instance_id": PEER, "user_ref": "alice", "is_local": False},
        actor_user_id="u-bob",
    )
    for sender, user, to_user in (
        (OTHER, "eve", "bob"),
        (OTHER, "alice", "bob"),
        (PEER, "eve", "bob"),
        (PEER, "alice", "carl"),
    ):
        await _ended(
            app,
            sender=sender,
            entries=[{"session_id": sid, "to_user": to_user, "from_user": user}],
        )
    assert await _held(db) == []
    assert await _bells(db, "app_game_ended") == 0
    rows = await db.fetchall(
        "SELECT user_id, state FROM app_pending_sessions WHERE session_id = ?", (sid,)
    )
    assert [tuple(r) for r in rows] == [("u-bob", "active")]
    # Alice's household removed Chess: Bob's game ends, and he is told once.
    await _ended(
        app,
        sender=PEER,
        entries=[{"session_id": sid, "to_user": "bob", "from_user": "alice"}],
    )
    held = await _held(db)
    assert [(s, u) for s, u, _ in held] == [(sid, "u-bob")]
    await app[notification_delivery_key].drain()
    assert await _bells(db, "app_game_ended") == 1
