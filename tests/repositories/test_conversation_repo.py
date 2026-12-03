"""Tests for SqliteConversationRepo — conversations, members, messages, reactions."""

from __future__ import annotations

import dataclasses
import sqlite3
from datetime import UTC, datetime, timedelta

import pytest

from socialhome.domain.conversation import (
    Conversation,
    ConversationMember,
    ConversationMessage,
    ConversationType,
    RemoteConversationMember,
    SystemChatScope,
)
from socialhome.repositories.conversation_repo import SqliteConversationRepo
from tests.repositories.sync_page_plans import query_plans, set_statistics


@pytest.fixture
async def env(tmp_dir):
    """Env with a conversation repo and seeded users."""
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
    await db.enqueue(
        "INSERT INTO users(username, user_id, display_name) VALUES(?,?,?)",
        ("alice", "uid-alice", "Alice"),
    )
    await db.enqueue(
        "INSERT INTO users(username, user_id, display_name) VALUES(?,?,?)",
        ("bob", "uid-bob", "Bob"),
    )

    class E:
        pass

    e = E()
    e.db = db
    e.repo = SqliteConversationRepo(db)
    yield e
    await db.shutdown()


def _conv(
    conv_id: str = "c1", type: ConversationType = ConversationType.DM
) -> Conversation:
    return Conversation(id=conv_id, type=type, created_at=datetime.now(UTC))


def _member(conv_id: str, username: str) -> ConversationMember:
    return ConversationMember(
        conversation_id=conv_id,
        username=username,
        joined_at=datetime.now(UTC).isoformat(),
    )


def _message(
    msg_id: str, conv_id: str, sender: str = "uid-alice", content: str = "Hi"
) -> ConversationMessage:
    return ConversationMessage(
        id=msg_id,
        conversation_id=conv_id,
        sender_user_id=sender,
        content=content,
        created_at=datetime.now(UTC),
    )


# ── Conversations ──────────────────────────────────────────────────────────


async def test_create_and_get_conversation(env):
    """create persists a conversation; get retrieves it."""
    conv = _conv("conv-1")
    await env.repo.create(conv)
    fetched = await env.repo.get("conv-1")
    assert fetched is not None
    assert fetched.id == "conv-1"
    assert fetched.type == ConversationType.DM


async def test_get_missing_conversation(env):
    """get returns None for an unknown conversation id."""
    assert await env.repo.get("no-such-conv") is None


async def test_list_for_user(env):
    """list_for_user returns conversations the user is an active member of."""
    conv = _conv("conv-lu")
    await env.repo.create(conv)
    await env.repo.add_member(_member("conv-lu", "alice"))
    result = await env.repo.list_for_user("alice")
    assert any(c.id == "conv-lu" for c in result)


async def test_list_for_user_excludes_left(env):
    """list_for_user excludes conversations the user has soft-left."""
    conv = _conv("conv-left")
    await env.repo.create(conv)
    await env.repo.add_member(_member("conv-left", "alice"))
    await env.repo.soft_leave("conv-left", "alice")
    result = await env.repo.list_for_user("alice")
    assert not any(c.id == "conv-left" for c in result)


async def test_list_for_user_drops_dm_with_blocked_peer(env):
    """list_for_user hides DMs whose other peer the viewer has blocked."""
    conv = _conv("conv-dm-blocked")
    await env.repo.create(conv)
    await env.repo.add_member(_member("conv-dm-blocked", "alice"))
    await env.repo.add_member(_member("conv-dm-blocked", "bob"))

    # Without a block alice sees the DM.
    result = await env.repo.list_for_user("alice")
    assert any(c.id == "conv-dm-blocked" for c in result)

    # After alice blocks bob, the DM is hidden from her thread list.
    await env.db.enqueue(
        "INSERT INTO user_blocks(blocker_user_id, blocked_user_id) VALUES(?, ?)",
        ("uid-alice", "uid-bob"),
    )
    result = await env.repo.list_for_user("alice")
    assert not any(c.id == "conv-dm-blocked" for c in result)
    # bob still sees the thread — block is asymmetric.
    result = await env.repo.list_for_user("bob")
    assert any(c.id == "conv-dm-blocked" for c in result)


async def test_list_for_user_keeps_groups_with_blocked_member(env):
    """Group DMs stay visible even if one member is blocked — v1 limitation."""
    await env.db.enqueue(
        "INSERT INTO users(username, user_id, display_name) VALUES(?,?,?)",
        ("carol", "uid-carol", "Carol"),
    )
    conv = _conv("conv-grp", type=ConversationType.GROUP_DM)
    await env.repo.create(conv)
    await env.repo.add_member(_member("conv-grp", "alice"))
    await env.repo.add_member(_member("conv-grp", "bob"))
    await env.repo.add_member(_member("conv-grp", "carol"))
    await env.db.enqueue(
        "INSERT INTO user_blocks(blocker_user_id, blocked_user_id) VALUES(?, ?)",
        ("uid-alice", "uid-bob"),
    )
    result = await env.repo.list_for_user("alice")
    assert any(c.id == "conv-grp" for c in result)


async def test_touch_last_message(env):
    """touch_last_message updates the last_message_at on the conversation."""
    conv = _conv("conv-touch")
    await env.repo.create(conv)
    ts = "2025-06-01T12:00:00"
    await env.repo.touch_last_message("conv-touch", at=ts)
    fetched = await env.repo.get("conv-touch")
    assert fetched.last_message_at is not None


# ── Members ────────────────────────────────────────────────────────────────


async def test_add_and_list_members(env):
    """add_member adds a member; list_members returns them."""
    conv = _conv("conv-m")
    await env.repo.create(conv)
    await env.repo.add_member(_member("conv-m", "alice"))
    await env.repo.add_member(_member("conv-m", "bob"))
    members = await env.repo.list_members("conv-m")
    usernames = {m.username for m in members}
    assert usernames == {"alice", "bob"}


async def test_add_and_list_remote_members(env):
    """add_remote_member persists; list_remote_members retrieves remote participants."""
    conv = _conv("conv-remote")
    await env.repo.create(conv)
    remote = RemoteConversationMember(
        conversation_id="conv-remote",
        instance_id="inst-far",
        remote_username="carol",
        joined_at=datetime.now(UTC).isoformat(),
    )
    await env.repo.add_remote_member(remote)
    remotes = await env.repo.list_remote_members("conv-remote")
    assert len(remotes) == 1
    assert remotes[0].remote_username == "carol"


async def test_set_last_read(env):
    """set_last_read updates the member's last_read_at."""
    conv = _conv("conv-read")
    await env.repo.create(conv)
    await env.repo.add_member(_member("conv-read", "alice"))
    await env.repo.set_last_read("conv-read", "alice", at="2025-06-01T12:00:00")
    members = await env.repo.list_members("conv-read")
    alice = next(m for m in members if m.username == "alice")
    assert alice.last_read_at is not None


async def test_set_muted_until_is_per_member_and_clears(env):
    """A mute lands on one member's row only, survives a 1:1 re-open
    (``add_member`` upsert) and clears with ``None``."""
    await env.repo.create(_conv("conv-mute"))
    await env.repo.add_member(_member("conv-mute", "alice"))
    await env.repo.add_member(_member("conv-mute", "bob"))
    await env.repo.set_muted_until("conv-mute", "alice", "2026-09-29T11:00:00+00:00")
    by_name = {m.username: m for m in await env.repo.list_members("conv-mute")}
    assert by_name["alice"].muted_until == "2026-09-29T11:00:00+00:00"
    assert by_name["bob"].muted_until is None

    await env.repo.add_member(_member("conv-mute", "alice"))
    by_name = {m.username: m for m in await env.repo.list_members("conv-mute")}
    assert by_name["alice"].muted_until == "2026-09-29T11:00:00+00:00"

    await env.repo.set_muted_until("conv-mute", "alice", None)
    by_name = {m.username: m for m in await env.repo.list_members("conv-mute")}
    assert by_name["alice"].muted_until is None


async def test_notif_level_defaults_to_all_and_is_per_member(env):
    """``notif_level`` starts at ``all``; a change lands on one seat, survives
    the ``add_member`` upsert, and the column CHECK refuses anything else."""
    await env.repo.create(_conv("conv-lvl"))
    await env.repo.add_member(_member("conv-lvl", "alice"))
    await env.repo.add_member(_member("conv-lvl", "bob"))
    by_name = {m.username: m for m in await env.repo.list_members("conv-lvl")}
    assert by_name["alice"].notif_level == "all"

    await env.repo.set_notif_level("conv-lvl", "alice", "mentions")
    await env.repo.add_member(_member("conv-lvl", "alice"))
    by_name = {m.username: m for m in await env.repo.list_members("conv-lvl")}
    assert by_name["alice"].notif_level == "mentions"
    assert by_name["bob"].notif_level == "all"

    with pytest.raises(sqlite3.IntegrityError):
        await env.repo.set_notif_level("conv-lvl", "bob", "loud")


# ── Messages ───────────────────────────────────────────────────────────────


async def test_save_and_get_message(env):
    """save_message persists; get_message retrieves a message."""
    conv = _conv("conv-msg")
    await env.repo.create(conv)
    msg = _message("msg-1", "conv-msg", content="Hello!")
    await env.repo.save_message(msg)
    fetched = await env.repo.get_message("msg-1")
    assert fetched is not None
    assert fetched.content == "Hello!"


async def test_get_missing_message(env):
    """get_message returns None for an unknown message id."""
    assert await env.repo.get_message("nope") is None


async def test_list_messages(env):
    """list_messages returns messages for the conversation in reverse chronological order."""
    conv = _conv("conv-list")
    await env.repo.create(conv)
    for i in range(3):
        await env.repo.save_message(_message(f"lmsg-{i}", "conv-list", content=f"m{i}"))
    msgs = await env.repo.list_messages("conv-list")
    assert len(msgs) == 3


async def test_soft_delete_message(env):
    """soft_delete_message marks a message deleted with empty content."""
    conv = _conv("conv-del")
    await env.repo.create(conv)
    await env.repo.save_message(_message("dmsg-1", "conv-del", content="bye"))
    await env.repo.soft_delete_message("dmsg-1")
    fetched = await env.repo.get_message("dmsg-1")
    assert fetched.deleted is True
    assert fetched.content == ""


async def test_edit_message(env):
    """edit_message updates the message content and sets edited_at."""
    conv = _conv("conv-edit")
    await env.repo.create(conv)
    await env.repo.save_message(_message("emsg-1", "conv-edit", content="old"))
    await env.repo.edit_message("emsg-1", "new content")
    fetched = await env.repo.get_message("emsg-1")
    assert fetched.content == "new content"
    assert fetched.edited_at is not None


async def test_count_unread(env):
    """count_unread returns the number of messages newer than last_read_at."""
    conv = _conv("conv-unread")
    await env.repo.create(conv)
    await env.repo.add_member(_member("conv-unread", "bob"))
    # Alice sends 2 messages — bob hasn't read them
    for i in range(2):
        await env.repo.save_message(
            _message(f"urmsg-{i}", "conv-unread", sender="uid-alice")
        )
    count = await env.repo.count_unread("conv-unread", "bob")
    assert count == 2


async def test_count_unread_leaves_out_the_excluded_senders(env):
    """``exclude_senders`` — the senders the caller's read path hides (the
    DM rule, §CP.F3) — are not counted; ``list_unread_sender_ids`` names
    everyone with a live message newer than the member's read mark."""
    await env.repo.create(_conv("conv-ex"))
    await env.repo.add_member(_member("conv-ex", "bob"))
    await env.repo.save_message(_message("ex-1", "conv-ex", sender="uid-alice"))
    await env.repo.save_message(_message("ex-2", "conv-ex", sender="uid-anna"))
    await env.repo.save_message(_message("ex-3", "conv-ex", sender="uid-anna"))
    assert await env.repo.list_unread_sender_ids("conv-ex", "bob") == {
        "uid-alice",
        "uid-anna",
    }
    assert await env.repo.count_unread("conv-ex", "bob") == 3
    assert (
        await env.repo.count_unread(
            "conv-ex", "bob", exclude_senders=frozenset({"uid-anna"})
        )
        == 1
    )
    assert (
        await env.repo.count_unread(
            "conv-ex", "bob", exclude_senders=frozenset({"uid-anna", "uid-alice"})
        )
        == 0
    )
    # Read up to now: nobody is unread any more.
    await env.repo.set_last_read("conv-ex", "bob", at="9999-01-01T00:00:00+00:00")
    assert await env.repo.list_unread_sender_ids("conv-ex", "bob") == frozenset()


async def test_list_unread_contents_matches_count_unread_by_type(env):
    """The texts an @-mention count parses: the unread messages
    ``count_unread`` counts, of the asked types only, newest first."""
    await env.repo.create(_conv("conv-uc"))
    await env.repo.add_member(_member("conv-uc", "bob"))
    await env.repo.save_message(_message("uc-1", "conv-uc", content="@bob one"))
    await env.repo.save_message(
        dataclasses.replace(_message("uc-2", "conv-uc", content="{}"), type="location")
    )
    texts = await env.repo.list_unread_contents(
        "conv-uc", "bob", types=frozenset({"text"})
    )
    assert texts == ["@bob one"]
    assert (
        await env.repo.list_unread_contents("conv-uc", "bob", types=frozenset()) == []
    )
    await env.repo.set_last_read("conv-uc", "bob", at="9999-12-31 00:00:00")
    assert (
        await env.repo.list_unread_contents("conv-uc", "bob", types=frozenset({"text"}))
        == []
    )


# ── Reactions ─────────────────────────────────────────────────────────────


async def test_add_and_list_reactions(env):
    """add_reaction persists; list_reactions retrieves reactions for a message."""
    conv = _conv("conv-react")
    await env.repo.create(conv)
    await env.repo.save_message(_message("rmsg-1", "conv-react"))
    await env.repo.add_reaction("rmsg-1", "uid-alice", "👍")
    await env.repo.add_reaction("rmsg-1", "uid-bob", "👍")
    reactions = await env.repo.list_reactions("rmsg-1")
    assert len(reactions) == 2


async def test_add_reaction_says_whether_it_inserted(env):
    await env.repo.create(_conv("conv-react-new"))
    await env.repo.save_message(_message("rnew-1", "conv-react-new"))
    assert await env.repo.add_reaction("rnew-1", "uid-alice", "✅") is True
    assert await env.repo.add_reaction("rnew-1", "uid-alice", "✅") is False
    assert len(await env.repo.list_reactions("rnew-1")) == 1


async def test_remove_reaction(env):
    """remove_reaction deletes the specified user's reaction."""
    conv = _conv("conv-rm-react")
    await env.repo.create(conv)
    await env.repo.save_message(_message("rmmsg-1", "conv-rm-react"))
    await env.repo.add_reaction("rmmsg-1", "uid-alice", "❤️")
    await env.repo.remove_reaction("rmmsg-1", "uid-alice", "❤️")
    reactions = await env.repo.list_reactions("rmmsg-1")
    assert reactions == []


async def test_list_reactions_with_emoji_reads_many_messages_at_once(env):
    """One query for many messages; only the asked emoji; unknown ids skip."""
    await env.repo.create(_conv("conv-ack"))
    await env.repo.save_message(_message("ack-1", "conv-ack"))
    await env.repo.save_message(_message("ack-2", "conv-ack"))
    await env.repo.save_message(_message("ack-3", "conv-ack"))
    await env.repo.add_reaction("ack-1", "uid-alice", "✅")
    await env.repo.add_reaction("ack-1", "household-dashboard", "✅")
    await env.repo.add_reaction("ack-2", "uid-bob", "👍")
    await env.repo.add_reaction("ack-3", "uid-bob", "✅")
    rows = await env.repo.list_reactions_with_emoji(
        ["ack-1", "ack-2", "ack-3", "nope"], "✅"
    )
    assert sorted((r.message_id, r.user_id) for r in rows) == [
        ("ack-1", "household-dashboard"),
        ("ack-1", "uid-alice"),
        ("ack-3", "uid-bob"),
    ]
    assert all(r.emoji == "✅" for r in rows)
    assert await env.repo.list_reactions_with_emoji([], "✅") == []


# ── DM history sync helpers ──────────────────────────────────────────────


async def test_list_messages_since_returns_ascending_after_cursor(env):
    conv = _conv("conv-hist")
    await env.repo.create(conv)
    # Seed three messages with explicit timestamps.
    for i, stamp in enumerate(
        [
            "2026-04-01T00:00:00+00:00",
            "2026-04-01T00:01:00+00:00",
            "2026-04-01T00:02:00+00:00",
        ]
    ):
        msg = ConversationMessage(
            id=f"h-{i}",
            conversation_id="conv-hist",
            sender_user_id="uid-alice",
            content=f"msg {i}",
            created_at=datetime.fromisoformat(stamp),
        )
        await env.repo.save_message(msg)
    result = await env.repo.list_messages_since(
        "conv-hist",
        "2026-04-01T00:00:00+00:00",
    )
    assert [m.id for m in result] == ["h-1", "h-2"]


async def test_list_messages_since_none_returns_everything(env):
    conv = _conv("conv-hist-all")
    await env.repo.create(conv)
    await env.repo.save_message(_message("h-a", "conv-hist-all"))
    await env.repo.save_message(_message("h-b", "conv-hist-all"))
    result = await env.repo.list_messages_since("conv-hist-all", None)
    assert {m.id for m in result} == {"h-a", "h-b"}


async def test_list_conversations_with_remote_member(env):
    conv_a = _conv("conv-a")
    conv_b = _conv("conv-b")
    await env.repo.create(conv_a)
    await env.repo.create(conv_b)
    await env.repo.add_remote_member(
        RemoteConversationMember(
            conversation_id="conv-a",
            instance_id="peer-x",
            remote_username="x1",
            joined_at=datetime.now(UTC).isoformat(),
        )
    )
    await env.repo.add_remote_member(
        RemoteConversationMember(
            conversation_id="conv-a",
            instance_id="peer-x",
            remote_username="x2",
            joined_at=datetime.now(UTC).isoformat(),
        )
    )
    await env.repo.add_remote_member(
        RemoteConversationMember(
            conversation_id="conv-b",
            instance_id="peer-y",
            remote_username="y1",
            joined_at=datetime.now(UTC).isoformat(),
        )
    )
    result = await env.repo.list_conversations_with_remote_member("peer-x")
    assert result == ["conv-a"]


# ── Delivery state (§12.5) ────────────────────────────────────────────────


async def _seed_conv_with_msg(env, *, conv_id="c1", msg_id="m1"):
    await env.repo.create(_conv(conv_id))
    msg = ConversationMessage(
        id=msg_id,
        conversation_id=conv_id,
        sender_user_id="uid-alice",
        content="hi",
        created_at=datetime.now(UTC),
    )
    await env.repo.save_message(msg)


async def test_upsert_delivery_state_delivered_then_read(env):
    await _seed_conv_with_msg(env)
    await env.repo.upsert_delivery_state(
        conversation_id="c1",
        message_id="m1",
        user_id="uid-bob",
        state="delivered",
    )
    rows = await env.repo.list_delivery_states("c1")
    assert len(rows) == 1
    assert rows[0]["state"] == "delivered"

    await env.repo.upsert_delivery_state(
        conversation_id="c1",
        message_id="m1",
        user_id="uid-bob",
        state="read",
    )
    rows = await env.repo.list_delivery_states("c1")
    assert rows[0]["state"] == "read"


async def test_read_does_not_downgrade_to_delivered(env):
    await _seed_conv_with_msg(env)
    await env.repo.upsert_delivery_state(
        conversation_id="c1",
        message_id="m1",
        user_id="uid-bob",
        state="read",
    )
    # Delayed ``delivered`` ack arriving after the user already opened
    # the conversation must not flip the state back.
    await env.repo.upsert_delivery_state(
        conversation_id="c1",
        message_id="m1",
        user_id="uid-bob",
        state="delivered",
    )
    rows = await env.repo.list_delivery_states("c1")
    assert rows[0]["state"] == "read"


async def test_list_delivery_states_filters_by_message_ids(env):
    await _seed_conv_with_msg(env, msg_id="m1")
    await env.repo.save_message(
        ConversationMessage(
            id="m2",
            conversation_id="c1",
            sender_user_id="uid-alice",
            content="hi2",
            created_at=datetime.now(UTC),
        )
    )
    await env.repo.upsert_delivery_state(
        conversation_id="c1", message_id="m1", user_id="uid-bob", state="read"
    )
    await env.repo.upsert_delivery_state(
        conversation_id="c1", message_id="m2", user_id="uid-bob", state="delivered"
    )
    rows = await env.repo.list_delivery_states("c1", message_ids=["m2"])
    assert len(rows) == 1
    assert rows[0]["message_id"] == "m2"
    # Empty list short-circuits to [].
    assert await env.repo.list_delivery_states("c1", message_ids=[]) == []


async def test_mark_conversation_read_skips_own_messages(env):
    await env.repo.create(_conv("c1"))
    # Alice (self) sends one, bob sends two.
    for msg_id, sender in (
        ("m-own", "uid-alice"),
        ("m-b1", "uid-bob"),
        ("m-b2", "uid-bob"),
    ):
        await env.repo.save_message(
            ConversationMessage(
                id=msg_id,
                conversation_id="c1",
                sender_user_id=sender,
                content="x",
                created_at=datetime.now(UTC),
            )
        )
    up_to = datetime.now(UTC).isoformat()
    marked = await env.repo.mark_conversation_read(
        conversation_id="c1", user_id="uid-alice", up_to_at=up_to
    )
    # Only bob's two messages get flipped — not alice's own.
    assert marked == 2
    rows = await env.repo.list_delivery_states("c1")
    assert all(r["state"] == "read" for r in rows)
    assert {r["message_id"] for r in rows} == {"m-b1", "m-b2"}


async def test_upsert_delivery_state_rejects_invalid_state(env):
    await _seed_conv_with_msg(env)
    with pytest.raises(ValueError):
        await env.repo.upsert_delivery_state(
            conversation_id="c1",
            message_id="m1",
            user_id="uid-bob",
            state="seen",
        )


# ── Race-safe save_message_returning_created ──────────────────────────────


async def test_save_message_returning_created_reports_insert_then_update(env):
    """First call inserts → True; second call to the same id is an
    update → False. Used by the federation inbound DM handler to
    distinguish a brand-new message from a redelivered envelope so
    the notification only fires once."""
    await env.repo.create(_conv("conv-rc"))
    msg = _message("m-rc-1", "conv-rc", content="hi")
    _, created = await env.repo.save_message_returning_created(msg)
    assert created is True

    # Same id, different content (e.g. an edit / voice-note transcript).
    msg2 = _message("m-rc-1", "conv-rc", content="hi (edited)")
    _, created2 = await env.repo.save_message_returning_created(msg2)
    assert created2 is False

    # The UPDATE path applied — content was patched.
    fetched = await env.repo.get_message("m-rc-1")
    assert fetched is not None
    assert fetched.content == "hi (edited)"


async def test_save_message_returning_created_is_race_safe(env):
    """Two concurrent transports (perfect-negotiation WebRTC +
    HTTPS-inbox failover) racing the same DM_MESSAGE envelope: only
    one call returns ``created=True``. Without ``BEGIN IMMEDIATE``
    around INSERT OR IGNORE + UPDATE, both could see "no existing
    row" and both publish DmMessageCreated → user gets two
    notifications for one message."""
    import asyncio

    await env.repo.create(_conv("conv-race"))

    # Schedule N concurrent saves of the same message id.
    results = await asyncio.gather(
        *[
            env.repo.save_message_returning_created(
                _message("m-race-1", "conv-race", content="hello")
            )
            for _ in range(5)
        ]
    )
    created_flags = [created for _, created in results]
    assert sum(created_flags) == 1, (
        f"expected exactly one INSERT, got {sum(created_flags)} "
        f"out of {len(created_flags)} concurrent saves"
    )


# ── Insert-only catch-up write ────────────────────────────────────────────


async def test_insert_message_if_absent_never_rewrites_an_existing_row(env):
    await env.repo.create(_conv("conv-io"))
    first = _message("m-io-1", "conv-io", content="original")
    assert await env.repo.insert_message_if_absent(first) is True
    again = _message("m-io-1", "conv-io", content="rewritten")
    assert await env.repo.insert_message_if_absent(again) is False
    fetched = await env.repo.get_message("m-io-1")
    assert fetched is not None
    assert fetched.content == "original"


# ── Group roster snapshots (v_37) ─────────────────────────────────────────


def _group(version: int, name: str | None = "Crew") -> Conversation:
    return Conversation(
        id="g1",
        type=ConversationType.GROUP_DM,
        name=name,
        created_at=datetime.now(UTC),
        membership_version=version,
    )


def _seat(instance_id: str, username: str, user_id: str) -> RemoteConversationMember:
    return RemoteConversationMember(
        conversation_id="g1",
        instance_id=instance_id,
        remote_username=username,
        joined_at="2026-09-01T00:00:00+00:00",
        user_id=user_id,
        display_name=username.title(),
    )


async def test_apply_group_roster_creates_the_group_with_its_seats(env):
    change = await env.repo.apply_group_roster(
        _group(1),
        local_usernames=["alice"],
        remote_members=[_seat("inst-c", "carol", "u-carol")],
        at="2026-09-01T00:00:00+00:00",
    )
    assert change is not None
    assert change.created is True
    assert change.added_local == ("alice",)
    conv = await env.repo.get("g1")
    assert conv.type is ConversationType.GROUP_DM
    assert conv.membership_version == 1
    assert conv.name == "Crew"
    seats = await env.repo.list_remote_members("g1")
    assert [
        (s.instance_id, s.remote_username, s.user_id, s.display_name) for s in seats
    ] == [("inst-c", "carol", "u-carol", "Carol")]


async def test_apply_group_roster_refuses_a_stale_or_replayed_version(env):
    await env.repo.apply_group_roster(
        _group(3),
        local_usernames=["alice", "bob"],
        remote_members=[],
        at="t",
    )
    for stale in (3, 2):
        assert (
            await env.repo.apply_group_roster(
                _group(stale, name="Old"),
                local_usernames=["alice"],
                remote_members=[_seat("inst-c", "carol", "u-carol")],
                at="t",
            )
            is None
        )
    conv = await env.repo.get("g1")
    assert conv.membership_version == 3 and conv.name == "Crew"
    active = [m.username for m in await env.repo.list_members("g1") if not m.deleted_at]
    assert sorted(active) == ["alice", "bob"]
    assert await env.repo.list_remote_members("g1") == []


async def test_apply_group_roster_removes_and_brings_back_members(env):
    await env.repo.apply_group_roster(
        _group(1),
        local_usernames=["alice", "bob"],
        remote_members=[_seat("inst-c", "carol", "u-carol")],
        at="t1",
    )
    await env.repo.set_last_read("g1", "alice", at="2026-09-02T00:00:00+00:00")
    change = await env.repo.apply_group_roster(
        _group(2, name="Renamed"),
        local_usernames=["alice"],
        remote_members=[],
        at="t2",
    )
    assert change.removed_local == ("bob",)
    assert change.removed_remote == (("inst-c", "carol"),)
    members = {m.username: m for m in await env.repo.list_members("g1")}
    assert members["bob"].deleted_at == "t2"
    # The watermark of a member who stays is untouched.
    assert members["alice"].last_read_at == "2026-09-02T00:00:00+00:00"
    assert await env.repo.list_remote_members("g1") == []
    assert (await env.repo.get("g1")).name == "Renamed"
    back = await env.repo.apply_group_roster(
        _group(3), local_usernames=["alice", "bob"], remote_members=[], at="t3"
    )
    assert back.added_local == ("bob",)
    members = {m.username: m for m in await env.repo.list_members("g1")}
    assert members["bob"].deleted_at is None


async def test_add_remote_member_keeps_roster_identity_on_a_plain_upsert(env):
    await env.repo.create(_conv("c9"))
    await env.repo.add_remote_member(
        RemoteConversationMember(
            conversation_id="c9",
            instance_id="inst-c",
            remote_username="carol",
            joined_at="t",
            user_id="u-carol",
            display_name="Carol",
        )
    )
    await env.repo.add_remote_member(
        RemoteConversationMember(
            conversation_id="c9",
            instance_id="inst-c",
            remote_username="carol",
            joined_at="t",
        )
    )
    (seat,) = await env.repo.list_remote_members("c9")
    assert (seat.user_id, seat.display_name) == ("u-carol", "Carol")


async def test_soft_delete_messages_by_sender_clears_only_theirs(env):
    await env.repo.create(_conv("c5", ConversationType.GROUP_DM))
    await env.repo.create(_conv("c6"))
    for msg in (
        _message("m1", "c5", sender="u-gone"),
        _message("m2", "c5", sender="u-gone"),
        _message("m3", "c5", sender="uid-alice"),
        _message("m4", "c6", sender="u-gone"),
    ):
        await env.repo.save_message(msg)
    assert await env.repo.soft_delete_messages_by_sender("c5", "u-gone") == 2
    assert await env.repo.soft_delete_messages_by_sender("c5", "u-gone") == 0
    by_id = {m.id: m for m in await env.repo.list_messages("c5")}
    assert by_id["m1"].deleted and by_id["m1"].content == ""
    assert not by_id["m3"].deleted
    assert not (await env.repo.get_message("m4")).deleted


async def test_roster_seats_carry_the_version_they_joined_at(env):
    await env.repo.apply_group_roster(
        _group(1),
        local_usernames=["alice"],
        remote_members=[_seat("i", "c", "u-c")],
        at="t",
    )
    await env.repo.soft_leave("g1", "alice", left_version=1)
    (alice,) = await env.repo.list_members("g1")
    assert (alice.joined_version, alice.left_version) == (1, 1)
    await env.repo.apply_group_roster(
        _group(4),
        local_usernames=["alice", "bob"],
        remote_members=[_seat("i", "c", "u-c")],
        at="t",
    )
    members = {m.username: m for m in await env.repo.list_members("g1")}
    assert (members["alice"].joined_version, members["alice"].left_version) == (4, None)
    assert members["bob"].joined_version == 4
    (seat,) = await env.repo.list_remote_members("g1")
    assert seat.joined_version == 1  # still the same seat since v1


# ── System chats (migration 0082) ─────────────────────────────────────────


async def test_create_system_chat_is_idempotent(env):
    assert await env.repo.get_household_chat() is None
    first = await env.repo.create_system_chat(SystemChatScope.HOUSEHOLD)
    again = await env.repo.create_system_chat(SystemChatScope.HOUSEHOLD)
    assert first.id == again.id
    assert first.type is ConversationType.GROUP_DM
    assert first.system_scope is SystemChatScope.HOUSEHOLD
    assert first.is_system and first.space_id is None
    stored = await env.repo.get_household_chat()
    assert stored is not None and stored.id == first.id


async def test_create_system_chat_space_needs_a_space_id(env):
    with pytest.raises(ValueError):
        await env.repo.create_system_chat(SystemChatScope.SPACE)
    with pytest.raises(ValueError):
        await env.repo.create_system_chat(SystemChatScope.HOUSEHOLD, space_id="sp")


async def test_space_chat_round_trips_its_space(env):
    await env.db.enqueue(
        "INSERT INTO spaces(id, name, owner_instance_id, owner_username,"
        " identity_public_key) VALUES('sp1','S','host','alice','ab')"
    )
    chat = await env.repo.create_system_chat(SystemChatScope.SPACE, space_id="sp1")
    again = await env.repo.create_system_chat(SystemChatScope.SPACE, space_id="sp1")
    assert chat.id == again.id
    got = await env.repo.get(chat.id)
    assert got is not None
    assert got.system_scope is SystemChatScope.SPACE and got.space_id == "sp1"


async def test_get_space_chat_finds_only_that_spaces_chat(env):
    for sid in ("sp1", "sp2"):
        await env.db.enqueue(
            "INSERT INTO spaces(id, name, owner_instance_id, owner_username,"
            " identity_public_key) VALUES(?,'S','host','alice','ab')",
            (sid,),
        )
    assert await env.repo.get_space_chat("sp1") is None
    chat = await env.repo.create_system_chat(SystemChatScope.SPACE, space_id="sp1")
    got = await env.repo.get_space_chat("sp1")
    assert got is not None and got.id == chat.id
    assert await env.repo.get_space_chat("sp2") is None
    # The space's chat goes with the space.
    await env.db.enqueue("DELETE FROM spaces WHERE id='sp1'")
    assert await env.repo.get_space_chat("sp1") is None


async def test_list_messages_sync_page_pages_the_live_chat_oldest_first(env):
    await env.repo.create(_conv("c-live", ConversationType.GROUP_DM))
    for i in range(5):
        await env.repo.save_message(
            ConversationMessage(
                id=f"m{i}",
                conversation_id="c-live",
                sender_user_id="uid-alice",
                content=f"hi {i}",
                created_at=datetime(2026, 1, 1, 0, i, tzinfo=UTC),
            )
        )
    await env.repo.soft_delete_message("m3")
    # No fixed window: every live message, page by page, none twice.
    seen: list[str] = []
    cursor = None
    while True:
        page, cursor = await env.repo.list_messages_sync_page(
            "c-live", cursor=cursor, limit=2
        )
        seen.extend(m.id for m in page)
        if cursor is None:
            break
    assert seen == ["m0", "m1", "m2", "m4"]
    gone, _ = await env.repo.list_messages_sync_page("c-live", deleted=True)
    assert [m.id for m in gone] == ["m3"]
    # The retention window: only what is newer than the cutoff.
    recent, _ = await env.repo.list_messages_sync_page(
        "c-live", cutoff="2026-01-01 00:02:00"
    )
    assert [m.id for m in recent] == ["m2", "m4"]


async def test_create_round_trips_system_columns(env):
    conv = Conversation(
        id="c-sys",
        type=ConversationType.GROUP_DM,
        created_at=datetime.now(UTC),
        system_scope=SystemChatScope.HOUSEHOLD,
    )
    await env.repo.create(conv)
    got = await env.repo.get("c-sys")
    assert got is not None and got.system_scope is SystemChatScope.HOUSEHOLD
    plain = await env.repo.create(_conv("c-plain"))
    stored = await env.repo.get(plain.id)
    assert stored is not None and stored.system_scope is None
    assert not stored.is_system


async def test_system_chats_are_not_listed_or_swept(env):
    chat = await env.repo.create_system_chat(SystemChatScope.HOUSEHOLD)
    await env.repo.upsert_seat(chat.id, "alice", notif_level="all")
    await env.repo.create(_conv("c-dm"))
    await env.repo.add_member(_member("c-dm", "alice"))
    assert [c.id for c in await env.repo.list_for_user("alice")] == ["c-dm"]
    # Nobody seated any more: a DM would be swept, the household chat stays.
    await env.repo.remove_seat(chat.id, "alice")
    assert chat.id not in await env.repo.list_fully_left_conversation_ids()


async def test_upsert_seat_seats_reactivates_and_keeps_own_settings(env):
    chat = await env.repo.create_system_chat(SystemChatScope.HOUSEHOLD)
    await env.repo.upsert_seat(
        chat.id, "alice", notif_level="mentions", at="2026-01-01T00:00:00+00:00"
    )
    (seat,) = await env.repo.list_members(chat.id)
    assert seat.notif_level == "mentions"
    assert seat.last_read_at == "2026-01-01T00:00:00+00:00"
    assert seat.deleted_at is None
    # An active seat is left alone (watermark not reset).
    await env.repo.upsert_seat(
        chat.id, "alice", notif_level="all", at="2026-02-01T00:00:00+00:00"
    )
    (seat,) = await env.repo.list_members(chat.id)
    assert seat.last_read_at == "2026-01-01T00:00:00+00:00"
    assert seat.notif_level == "mentions"
    # Removed, then back: watermark moves to the return, own level kept.
    await env.repo.remove_seat(chat.id, "alice")
    (seat,) = await env.repo.list_members(chat.id)
    assert seat.deleted_at is not None
    await env.repo.upsert_seat(
        chat.id, "alice", notif_level="all", at="2026-03-01T00:00:00+00:00"
    )
    (seat,) = await env.repo.list_members(chat.id)
    assert seat.deleted_at is None
    assert seat.last_read_at == "2026-03-01T00:00:00+00:00"
    assert seat.notif_level == "mentions"


async def test_a_tombstone_is_deleted_invisible_and_blocks_its_id(env):
    await env.repo.create(_conv("c-tomb", ConversationType.GROUP_DM))
    await env.repo.touch_last_message("c-tomb", at="2026-01-01T00:00:00+00:00")
    assert await env.repo.insert_tombstone("c-tomb", "m-t", sender_user_id="u-x")
    assert not await env.repo.insert_tombstone("c-tomb", "m-t", sender_user_id="u-y")
    got = await env.repo.get_message("m-t")
    assert got is not None and got.deleted and got.type == "tombstone"
    assert got.sender_user_id == "u-x" and got.content == ""
    assert await env.repo.list_messages("c-tomb") == []
    assert await env.repo.list_messages("c-tomb", before="9999") == []
    assert await env.repo.list_messages_since("c-tomb", None) == []
    assert await env.repo.list_messages_since("c-tomb", "2000-01-01") == []
    assert await env.repo.count_unread("c-tomb", "alice") == 0
    # A late create of the id never lands.
    assert not await env.repo.insert_message_if_absent(
        ConversationMessage(
            id="m-t",
            conversation_id="c-tomb",
            sender_user_id="u-x",
            content="back",
            created_at=datetime.now(UTC),
        )
    )
    # It does not bump the conversation's last activity.
    conv = await env.repo.get("c-tomb")
    assert conv is not None and conv.last_message_at is not None
    assert conv.last_message_at.year == 2026 and conv.last_message_at.month == 1
    gone, _ = await env.repo.list_messages_sync_page("c-tomb", deleted=True)
    assert [m.id for m in gone] == ["m-t"]


async def test_prune_space_chat_messages_clears_only_expired_chat_rows(env):
    await env.db.enqueue(
        "INSERT INTO spaces(id, name, owner_instance_id, owner_username,"
        " identity_public_key, retention_days) VALUES('sp-r','S','h','a','ab',7)"
    )
    chat = await env.repo.create_system_chat(SystemChatScope.SPACE, space_id="sp-r")
    now = datetime(2026, 6, 30, tzinfo=UTC)
    for mid, day in (("old", 1), ("new", 29)):
        await env.repo.save_message(
            ConversationMessage(
                id=mid,
                conversation_id=chat.id,
                sender_user_id="uid-alice",
                content="hi",
                created_at=datetime(2026, 6, day, tzinfo=UTC),
            )
        )
    assert await env.repo.prune_space_chat_messages(now=now) == ["old"]
    old = await env.repo.get_message("old")
    assert old is not None and old.deleted and old.content == ""
    assert await env.repo.prune_space_chat_messages(now=now) == []


_WRITERS = frozenset({"owner", "admin", "moderator", "member"})


async def _space_with_chat(env, sid: str, *, bob_role: str = "member") -> str:
    await env.db.enqueue(
        "INSERT INTO spaces(id, name, owner_instance_id, owner_username,"
        " identity_public_key) VALUES(?,'S','host','alice','ab')",
        (sid,),
    )
    await env.db.enqueue(
        "INSERT INTO space_members(space_id, user_id, role) VALUES(?,?,?)",
        (sid, "uid-bob", bob_role),
    )
    chat = await env.repo.create_system_chat(SystemChatScope.SPACE, space_id=sid)
    await env.repo.upsert_seat(
        chat.id, "bob", notif_level="mentions", at="2000-01-01T00:00:00+00:00"
    )
    return chat.id


async def test_list_space_chat_unread_one_row_per_live_seat(env):
    one = await _space_with_chat(env, "sp1")
    two = await _space_with_chat(env, "sp2")
    for i in range(3):
        await env.repo.save_message(_message(f"s1-{i}", one))
    await env.repo.save_message(_message("s1-own", one, sender="uid-bob"))
    await env.repo.save_message(_message("s2-0", two))
    await env.repo.set_last_read(two, "bob", at=datetime.now(UTC).isoformat())
    rows = await env.repo.list_space_chat_unread("bob", roles=_WRITERS)
    assert [(r.space_id, r.conversation_id, r.unread) for r in rows] == [
        ("sp1", one, 3),
        ("sp2", two, 0),
    ]
    assert rows[0].notif_level == "mentions" and rows[0].muted_until is None
    # Nobody else has a seat; no roles → nothing.
    assert await env.repo.list_space_chat_unread("alice", roles=_WRITERS) == []
    assert await env.repo.list_space_chat_unread("bob", roles=frozenset()) == []


@pytest.mark.parametrize(
    "spoil",
    [
        "UPDATE spaces SET feature_chat=0 WHERE id='sp1'",
        "UPDATE spaces SET dissolved=1 WHERE id='sp1'",
        "UPDATE space_members SET role='subscriber' WHERE space_id='sp1'",
        "DELETE FROM space_members WHERE space_id='sp1'",
        (
            "INSERT INTO space_bans(space_id, user_id, banned_by) "
            "VALUES('sp1','uid-bob','uid-alice')"
        ),
        "UPDATE conversation_members SET deleted_at=datetime('now')",
    ],
)
async def test_list_space_chat_unread_skips_seats_access_refuses(env, spoil):
    chat = await _space_with_chat(env, "sp1")
    await env.repo.save_message(_message("m1", chat))
    assert len(await env.repo.list_space_chat_unread("bob", roles=_WRITERS))
    await env.db.enqueue(spoil)
    assert await env.repo.list_space_chat_unread("bob", roles=_WRITERS) == []


async def test_list_messages_sync_page_since_a_stamp(env):
    await env.repo.create(_conv("c-inc", ConversationType.GROUP_DM))
    for i in range(3):
        await env.repo.save_message(
            ConversationMessage(
                id=f"i{i}",
                conversation_id="c-inc",
                sender_user_id="uid-alice",
                content=f"hi {i}",
                created_at=datetime(2026, 1, 1, 0, i, tzinfo=UTC),
            )
        )
    row = await env.db.fetchone("SELECT seq FROM sync_seq_counter WHERE id=1")
    mark = int(row["seq"])
    await env.repo.soft_delete_message("i1")
    await env.db.enqueue("UPDATE conversation_messages SET content='x' WHERE id='i2'")
    # A local download-state change is not a change to the message.
    await env.db.enqueue(
        "UPDATE conversation_messages SET media_sync_status='pending' WHERE id='i0'"
    )
    live, _ = await env.repo.list_messages_sync_page("c-inc", since=mark)
    assert [m.id for m in live] == ["i2"]
    gone, _ = await env.repo.list_messages_sync_page("c-inc", deleted=True, since=mark)
    assert [m.id for m in gone] == ["i1"]


# ── Recent messages (the household dashboard's read-only glance) ──────────

_NOW = datetime(2026, 10, 11, 12, 0, tzinfo=UTC)
_UNTIL = _NOW + timedelta(minutes=2)


def _glance(mid, minutes_ago, **kw):
    kw.setdefault("sender_user_id", "uid-alice")
    kw.setdefault("conversation_id", "c1")
    return ConversationMessage(
        id=mid,
        content=kw.pop("content", mid),
        created_at=_NOW - timedelta(minutes=minutes_ago),
        **kw,
    )


async def test_list_recent_messages_filters_and_orders(env):
    await env.repo.create(_conv("c1", ConversationType.GROUP_DM))
    await env.repo.create(_conv("c2", ConversationType.GROUP_DM))
    for m in (
        _glance("old", 7 * 60),
        _glance("a", 30),
        _glance("b", 20, type="image"),
        _glance("c", 10, sender_user_id="uid-bob"),
        _glance("loc", 5, type="location"),
        _glance("gone", 4, deleted=True),
        _glance("other-chat", 3, conversation_id="c2"),
        _glance("d", 2),
        _glance("future", -10),  # a sender clock far ahead
        _glance("skew", -1),  # a little ahead: still fine
    ):
        await env.repo.save_message(m)
    # A naive ``datetime('now')``-shaped stamp still compares as an instant.
    await env.db.enqueue(
        "UPDATE conversation_messages SET created_at=? WHERE id='a'",
        ("2026-10-11 11:30:00",),
    )

    def ids(rows):
        return [m.id for m in rows]

    since = _NOW - timedelta(hours=6)
    rows = await env.repo.list_recent_messages(
        "c1",
        since=since,
        until=_UNTIL,
        types={"text", "image"},
        senders={"uid-alice", "uid-bob"},
        limit=10,
    )
    assert ids(rows) == ["skew", "d", "c", "b", "a"]
    rows = await env.repo.list_recent_messages(
        "c1",
        since=since,
        until=_UNTIL,
        types={"text", "image"},
        senders={"uid-alice"},
        limit=3,
    )
    assert ids(rows) == ["skew", "d", "b"]
    # A naive ``since`` / ``until`` is UTC.
    rows = await env.repo.list_recent_messages(
        "c1",
        since=datetime(2026, 10, 11, 11, 45),
        until=datetime(2026, 10, 11, 12, 0),
        types={"text"},
        senders={"uid-alice", "uid-bob"},
        limit=10,
    )
    assert ids(rows) == ["d", "c"]


async def test_list_recent_messages_containing_filters_before_the_limit(env):
    """``containing`` narrows in SQL before ``LIMIT``: chatter can't push
    an older mention out, and LIKE wildcards in the needle are literal."""
    await env.repo.create(_conv("c1", ConversationType.GROUP_DM))
    await env.repo.save_message(_glance("here", 50, content="@here dinner"))
    for n in range(20):
        await env.repo.save_message(_glance(f"chat-{n}", 40 - n, content="hi"))
    await env.repo.save_message(_glance("pct", 1, content="100% sure"))
    common = {
        "since": _NOW - timedelta(hours=1),
        "until": _UNTIL,
        "types": {"text"},
        "senders": {"uid-alice"},
        "limit": 5,
    }
    rows = await env.repo.list_recent_messages("c1", containing="@", **common)
    assert [m.id for m in rows] == ["here"]
    rows = await env.repo.list_recent_messages("c1", containing="%", **common)
    assert [m.id for m in rows] == ["pct"]
    # Without it: the five newest, the mention long gone.
    rows = await env.repo.list_recent_messages("c1", **common)
    assert "here" not in [m.id for m in rows]


async def test_list_recent_messages_skips_blank_text(env):
    """A blank text or dictated message never eats one of the few slots."""
    await env.repo.create(_conv("c1", ConversationType.GROUP_DM))
    for m in (
        _glance("words", 10),
        _glance("blank", 3, content="   "),
        _glance("dictated-blank", 2, type="transcript", content=""),
        _glance("photo", 1, type="image", content=""),  # media need no text
    ):
        await env.repo.save_message(m)
    rows = await env.repo.list_recent_messages(
        "c1",
        since=_NOW - timedelta(hours=6),
        until=_UNTIL,
        types={"text", "transcript", "image"},
        senders={"uid-alice"},
        limit=2,
    )
    assert [m.id for m in rows] == ["photo", "words"]


async def test_list_recent_messages_uses_the_created_at_index(env):
    await env.repo.create(_conv("c1", ConversationType.GROUP_DM))
    seen: list[tuple[str, tuple]] = []
    real = env.db.fetchall

    async def spy(sql, params=()):
        seen.append((sql, params))
        return await real(sql, params)

    env.db.fetchall = spy
    await env.repo.list_recent_messages(
        "c1",
        since=_NOW - timedelta(hours=6),
        until=_UNTIL,
        types={"text"},
        senders={"uid-alice"},
        limit=3,
    )
    env.db.fetchall = real
    (sql, params) = seen[-1]
    plan = " ".join(
        str(tuple(r))
        for r in await env.db.fetchall("EXPLAIN QUERY PLAN " + sql, params)
    )
    assert "idx_conversation_messages_conv_created" in plan
    assert "created_at>?" in plan.replace(" ", "")


@pytest.mark.parametrize(
    ("types", "senders", "limit"),
    [(set(), {"uid-alice"}, 3), ({"text"}, set(), 3), ({"text"}, {"uid-alice"}, 0)],
)
async def test_list_recent_messages_reads_nothing_for_empty_filters(
    env, types, senders, limit
):
    await env.repo.create(_conv("c1", ConversationType.GROUP_DM))
    await env.repo.save_message(_message("m1", "c1"))
    rows = await env.repo.list_recent_messages(
        "c1",
        since=datetime(2000, 1, 1, tzinfo=UTC),
        until=datetime(2100, 1, 1, tzinfo=UTC),
        types=types,
        senders=senders,
        limit=limit,
    )
    assert rows == []


@pytest.mark.parametrize("seat_user_id", [True, False])
async def test_list_for_user_drops_dm_with_blocked_remote_peer(env, seat_user_id):
    """A 1:1 with someone on another household drops out of the blocker's
    list too — whether the remote seat names its ``user_id`` or only
    ``(instance, username)`` resolved through ``remote_users``."""
    await env.db.enqueue(
        "INSERT INTO remote_instances(id, display_name, remote_identity_pk,"
        " key_self_to_remote, key_remote_to_self, remote_inbox_url,"
        " local_inbox_id, status, source) VALUES(?,?,?,?,?,?,?,?,?)",
        (
            "peer-rex",
            "Rex",
            "00" * 32,
            "k1",
            "k2",
            "https://rex/wh",
            "wh-rex",
            "confirmed",
            "manual",
        ),
    )
    await env.db.enqueue(
        "INSERT INTO remote_users(user_id, instance_id, remote_username,"
        " display_name) VALUES(?,?,?,?)",
        ("ru-rex", "peer-rex", "rex", "Rex"),
    )
    conv = _conv("conv-dm-remote")
    await env.repo.create(conv)
    await env.repo.add_member(_member("conv-dm-remote", "alice"))
    await env.db.enqueue(
        "INSERT INTO conversation_remote_members(conversation_id, instance_id,"
        " remote_username, user_id) VALUES(?,?,?,?)",
        ("conv-dm-remote", "peer-rex", "rex", "ru-rex" if seat_user_id else None),
    )
    assert any(c.id == "conv-dm-remote" for c in await env.repo.list_for_user("alice"))
    await env.db.enqueue(
        "INSERT INTO user_blocks(blocker_user_id, blocked_user_id) VALUES(?, ?)",
        ("uid-alice", "ru-rex"),
    )
    result = await env.repo.list_for_user("alice")
    assert not any(c.id == "conv-dm-remote" for c in result)


async def test_list_notif_seats_lists_seats_off_the_default(env):
    """Muted and changed: a muted seat, a seat at ``mentions`` and every
    system-chat seat; a plain seat and a left one are not listed."""
    await env.repo.create(_conv("c-muted"))
    await env.repo.create(_conv("c-plain"))
    await env.repo.create(_conv("c-left"))
    await env.repo.create(_conv("g-lvl", ConversationType.GROUP_DM))
    for cid in ("c-muted", "c-plain", "c-left", "g-lvl"):
        await env.repo.add_member(_member(cid, "alice"))
    await env.repo.set_muted_until("c-muted", "alice", "2026-09-29T11:00:00+00:00")
    await env.repo.set_muted_until("c-left", "alice", "2026-09-29T11:00:00+00:00")
    await env.repo.soft_leave("c-left", "alice")
    await env.repo.set_notif_level("g-lvl", "alice", "mentions")
    seats = await env.repo.list_notif_seats("alice")
    assert [(c.id, until, level) for c, until, level in seats] == [
        ("c-muted", "2026-09-29T11:00:00+00:00", "all"),
        ("g-lvl", None, "mentions"),
    ]
    assert await env.repo.list_notif_seats("bob") == []


async def test_remote_member_display_name_is_the_newest_named_seat(env):
    """A group-chat seat names a remote person no other record names."""
    for cid, name, at in (("g1", "Carol", "2026-01-01"), ("g2", "Caro", "2026-02-01")):
        await env.repo.create(_conv(cid, ConversationType.GROUP_DM))
        await env.repo.add_remote_member(
            RemoteConversationMember(
                conversation_id=cid,
                instance_id="inst-far",
                remote_username="carol",
                joined_at=at,
                user_id="u-carol",
                display_name=name,
            )
        )
    await env.repo.create(_conv("g3", ConversationType.GROUP_DM))
    await env.repo.add_remote_member(
        RemoteConversationMember(
            conversation_id="g3",
            instance_id="inst-far",
            remote_username="carol",
            joined_at="2026-03-01",
            user_id="u-carol",
        )
    )
    assert await env.repo.remote_member_display_name("u-carol") == "Caro"
    assert await env.repo.remote_member_display_name("u-nobody") is None


# ── "Ask the seller" threads (v_74, migration 0134) ──────────────────────


async def _seed_listing(db, post_id: str = "post-bike") -> None:
    await db.enqueue(
        "INSERT OR IGNORE INTO spaces(id, name, owner_instance_id, owner_username,"
        " identity_public_key) VALUES('sp', 'S', 'h', 'h', ?)",
        ("ab" * 32,),
    )
    await db.enqueue(
        "INSERT INTO space_posts(id, space_id, author, type, content)"
        " VALUES(?, 'sp', 'u-sam', 'bazaar', 'x')",
        (post_id,),
    )
    await db.enqueue(
        "INSERT INTO bazaar_listings(post_id, space_id, seller_user_id, mode,"
        " title, end_time, currency) VALUES(?, 'sp', 'u-sam', 'fixed', 'Bike',"
        " '2099-01-01T00:00:00+00:00', 'EUR')",
        (post_id,),
    )


async def _open(repo, conv_id="bzt-1", username="alice", name="Sam", seat_at=None):
    return await repo.open_listing_thread(
        conversation_id=conv_id,
        listing_post_id="post-bike",
        username=username,
        remote_instance_id="house-s",
        remote_user_id="u-sam",
        remote_display_name=name,
        seat_at=seat_at,
    )


async def test_open_listing_thread_is_idempotent_and_reopens(env):
    await _seed_listing(env.db)
    conv = await _open(env.repo, seat_at="2026-01-01T00:00:00+00:00")
    assert conv.bazaar_listing_id == "post-bike" and conv.is_listing_thread
    assert not conv.federates_as_dm and conv.type is ConversationType.DM
    [member] = await env.repo.list_members(conv.id)
    assert member.joined_at == "2026-01-01T00:00:00+00:00"
    # Hidden by alice, then reopened by the next message — with the seat's
    # name refreshed and no second seat.
    await env.db.enqueue(
        "UPDATE conversation_members SET deleted_at=datetime('now')"
        " WHERE conversation_id=?",
        (conv.id,),
    )
    assert await env.repo.list_listing_threads("post-bike", "alice") == []
    again = await _open(env.repo, name="Sam B.")
    assert again.id == conv.id
    [seat] = await env.repo.list_remote_members(conv.id)
    assert (seat.user_id, seat.remote_username, seat.display_name) == (
        "u-sam",
        "u-sam",
        "Sam B.",
    )
    threads = await env.repo.list_listing_threads("post-bike", "alice")
    assert [c.id for c in threads] == [conv.id]
    # Listing threads are conversations of yours: in the inbox too.
    assert conv.id in {c.id for c in await env.repo.list_for_user("alice")}
    # Only the people seated see it in the listing's list.
    assert await env.repo.list_listing_threads("post-bike", "bob") == []


async def test_open_listing_thread_refuses_an_id_taken_by_a_dm(env):
    await _seed_listing(env.db)
    await env.repo.create(_conv("bzt-taken"))
    with pytest.raises(ValueError):
        await _open(env.repo, conv_id="bzt-taken")
    # Nobody was seated in the DM that owns the id.
    assert await env.repo.list_remote_members("bzt-taken") == []
    assert await env.repo.list_members("bzt-taken") == []


async def test_count_messages_since_counts_one_sender_in_one_window(env):
    """The Ask-the-seller rate cap counts one person's messages in one
    thread since a moment — whatever shape the stamp was stored in."""
    await env.repo.create(_conv("c-cap"))
    await env.repo.create(_conv("c-other"))
    now = datetime.now(UTC)
    for i, (conv, sender, age) in enumerate(
        [
            ("c-cap", "uid-alice", timedelta(minutes=5)),
            ("c-cap", "uid-alice", timedelta(minutes=50)),
            ("c-cap", "uid-alice", timedelta(hours=2)),  # outside the hour
            ("c-cap", "uid-bob", timedelta(minutes=1)),  # someone else
            ("c-other", "uid-alice", timedelta(minutes=1)),  # another thread
        ]
    ):
        msg = _message(f"cap-{i}", conv, sender=sender)
        await env.repo.save_message(dataclasses.replace(msg, created_at=now - age))
    # A naive SQLite-shaped stamp counts as UTC too.
    await env.db.enqueue(
        "INSERT INTO conversation_messages(id, conversation_id, sender_user_id,"
        " content, created_at) VALUES('cap-naive','c-cap','uid-alice','x',"
        " datetime('now','-10 minutes'))"
    )
    since = now - timedelta(hours=1)
    assert await env.repo.count_messages_since("c-cap", "uid-alice", since) == 3
    assert await env.repo.count_messages_since("c-cap", "uid-bob", since) == 1
    assert await env.repo.count_messages_since("c-none", "uid-alice", since) == 0


async def _remote_sender(env, user_id: str = "ru-bob", instance: str = "peer-bob"):
    await env.db.enqueue(
        "INSERT OR IGNORE INTO remote_instances(id, display_name,"
        " remote_identity_pk, key_self_to_remote, key_remote_to_self,"
        " remote_inbox_url, local_inbox_id, status, source)"
        " VALUES(?,?,?,?,?,?,?,?,?)",
        (
            instance,
            instance,
            "00" * 32,
            "k1",
            "k2",
            f"https://{instance}/wh",
            f"wh-{instance}",
            "confirmed",
            "manual",
        ),
    )
    await env.db.enqueue(
        "INSERT INTO remote_users(user_id, instance_id, remote_username,"
        " display_name) VALUES(?,?,?,?)",
        (user_id, instance, user_id, user_id),
    )


async def _pending_media_row(env, *, deleted: int = 0) -> None:
    await env.repo.create(_conv())
    await _remote_sender(env)
    await env.db.enqueue(
        "INSERT INTO conversation_messages(id, conversation_id, sender_user_id,"
        " content, type, media_blob_id, media_url, media_sync_status, deleted,"
        " created_at) VALUES('m1', 'c1', 'ru-bob', '', 'image', 'm1',"
        " 'api/media/m1.preview.webp', 'pending', ?, datetime('now'))",
        (deleted,),
    )


def _adopt(env, *, message_id="m1", blob="m1", instance="peer-bob"):
    return env.repo.adopt_media_file(
        message_id=message_id,
        status=None,
        media_url="api/media/m1.webp",
        media_blob_id=blob,
        from_instance=instance,
    )


async def test_adopt_media_file_changes_a_waiting_row_once(env):
    """The receiver's adoption is conditional: a row still awaiting the
    file changes (``True``); doing it again changes nothing (``False``)."""
    await _pending_media_row(env)
    assert await _adopt(env)
    msg = await env.repo.get_message("m1")
    assert msg.media_url == "api/media/m1.webp" and msg.media_sync_status is None
    assert not await _adopt(env)
    assert not await _adopt(env, message_id="nope")


async def test_adopt_media_file_never_touches_a_deleted_message(env):
    """A soft-deleted message never gets media adopted, even one still
    marked ``pending`` (its bytes may arrive after the delete)."""
    await _pending_media_row(env, deleted=1)
    assert not await _adopt(env)
    msg = await env.db.fetchone(
        "SELECT media_url, media_sync_status FROM conversation_messages WHERE id='m1'"
    )
    assert msg["media_url"] == "api/media/m1.preview.webp"
    assert msg["media_sync_status"] == "pending"


@pytest.mark.parametrize(
    ("blob", "instance"),
    [("m1", "peer-evil"), ("other-blob", "peer-bob"), ("m1", "")],
)
async def test_adopt_media_file_is_bound_to_the_rows_sender_and_blob(
    env, blob, instance
):
    """Atomic sender binding (adversarial review F1): the row only adopts a
    file its own sender's household delivered under the blob id it
    announced — whatever a scope check saw before the row existed."""
    await _pending_media_row(env)
    await _remote_sender(env, "ru-evil", "peer-evil")
    assert not await _adopt(env, blob=blob, instance=instance)
    msg = await env.repo.get_message("m1")
    assert msg.media_sync_status == "pending"


# ── §25.6 chat pages: the first-changed-page rule ────────────────────────

_OLD_CHAT_PAGE = (
    "SELECT rowid AS sync_rowid, id FROM conversation_messages"
    " WHERE conversation_id=? AND deleted=? AND sync_seq > ?"
    " AND rowid > ? ORDER BY rowid LIMIT ?"
)


async def _seed_chat(env, n: int) -> None:
    """``n`` messages alternating between chats c-a and c-b, every 5th
    deleted."""
    for cid in ("c-a", "c-b"):
        await env.repo.create(_conv(cid, ConversationType.GROUP_DM))

    def _fill(conn):
        conn.executemany(
            "INSERT INTO conversation_messages(id, conversation_id,"
            " sender_user_id, content, created_at, deleted) VALUES(?,?,?,?,?,?)",
            [
                (
                    f"km-{i}",
                    "c-a" if i % 3 else "c-b",
                    "uid-alice",
                    "hi",
                    "2026-01-01 00:00:00",
                    int(i % 5 == 0),
                )
                for i in range(n)
            ],
        )

    await env.db.transact(_fill)


@pytest.mark.parametrize("deleted", [False, True], ids=["live", "deleted"])
async def test_an_incremental_chat_run_pages_exactly_like_one_query(env, deleted):
    await _seed_chat(env, 150)
    mark = await env.db.fetchval(
        "SELECT sync_seq FROM conversation_messages WHERE id='km-30'"
    )
    old, cursor = [], None
    while True:
        rows = await env.db.fetchall(
            _OLD_CHAT_PAGE, ("c-a", int(deleted), mark, cursor or 0, 3)
        )
        old.append([r["id"] for r in rows])
        if len(rows) < 3:
            break
        cursor = rows[-1]["sync_rowid"]
    new, cursor = [], None
    while True:
        page, cursor = await env.repo.list_messages_sync_page(
            "c-a", deleted=deleted, since=mark, cursor=cursor, limit=3
        )
        new.append([m.id for m in page])
        if cursor is None:
            break
    assert len(new) >= 3
    assert new == old


@pytest.mark.parametrize("stats", [False, True], ids=["no-stats", "optimized"])
async def test_a_quiet_chat_check_reads_the_change_stamps(env, stats):
    """First incremental page — all a quiet check reads: only the changed
    messages, never a rowid walk of every chat's messages (~1.7 ms per 30k
    with statistics)."""
    await _seed_chat(env, 3000)
    await set_statistics(env.db, on=stats)
    mark = await env.db.fetchval("SELECT max(sync_seq) FROM conversation_messages")
    for plan in await query_plans(
        env.db, lambda: env.repo.list_messages_sync_page("c-a", since=mark)
    ):
        assert (
            "idx_conversation_messages_sync_seq (conversation_id=? AND sync_seq>?)"
            in plan
        ), plan
    for plan in await query_plans(
        env.db, lambda: env.repo.list_messages_sync_page("c-a", since=0, cursor=1)
    ):
        # No ``sync_seq>?`` range: it would re-sort every changed message
        # for every page. (Without statistics SQLite may still use the
        # index's ``conversation_id`` prefix — the plain full-export plan.)
        assert "sync_seq>?" not in plan, plan
