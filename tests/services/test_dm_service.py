"""Tests for socialhome.services.dm_service."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime

import pytest

from socialhome.crypto import derive_instance_id, generate_identity_keypair
from socialhome.db.database import AsyncDatabase
from socialhome.domain.conversation import (
    MUTED_FOREVER,
    ConversationMessage,
    ConversationType,
    SystemChatScope,
)
from socialhome.domain.errors import InvalidMediaRefError
from socialhome.domain.events import (
    DmMessageCreated,
    DmMessageReactionChanged,
    DmMessageUpdated,
)
from socialhome.domain.federation import FederationEventType
from socialhome.domain.household_dashboard import ACK_EMOJI
from socialhome.domain.user import DASHBOARD_AUTHOR
from socialhome.infrastructure.event_bus import EventBus
from socialhome.repositories.conversation_repo import SqliteConversationRepo
from socialhome.repositories.media_reference_repo import SqliteMediaReferenceRepo
from socialhome.repositories.user_repo import SqliteUserRepo
from socialhome.services.dm_service import DmService
from socialhome.services.user_service import UserService


@pytest.fixture
async def stack(tmp_dir):
    """Full service stack for DM service tests."""
    kp = generate_identity_keypair()
    iid = derive_instance_id(kp.public_key)
    db = AsyncDatabase(tmp_dir / "test.db", batch_timeout_ms=10)
    await db.startup()
    await db.enqueue(
        """INSERT INTO instance_identity(instance_id, identity_private_key,
           identity_public_key, routing_secret) VALUES(?,?,?,?)""",
        (iid, kp.private_key.hex(), kp.public_key.hex(), "aa" * 32),
    )
    bus = EventBus()
    user_repo = SqliteUserRepo(db)
    conv_repo = SqliteConversationRepo(db)
    user_svc = UserService(user_repo, bus, own_instance_public_key=kp.public_key)
    dm_svc = DmService(conv_repo, user_repo, bus, own_instance_id=iid)

    class Stack:
        pass

    s = Stack()
    s.db = db
    s.bus = bus
    s.user_svc = user_svc
    s.dm_svc = dm_svc

    async def provision_user(username, **kw):
        return await user_svc.provision(username=username, display_name=username, **kw)

    s.provision_user = provision_user
    yield s
    await db.shutdown()


async def test_1to1_dm(stack):
    """Creating a DM between two users is idempotent."""
    await stack.provision_user("anna")
    await stack.provision_user("bob")
    dm = await stack.dm_svc.create_dm(creator_username="anna", other_username="bob")
    assert dm.type is ConversationType.DM
    dm2 = await stack.dm_svc.create_dm(creator_username="bob", other_username="anna")
    assert dm2.id == dm.id


async def test_send_and_list(stack):
    """Messages sent to a DM are retrievable via list_messages."""
    await stack.provision_user("anna")
    await stack.provision_user("bob")
    dm = await stack.dm_svc.create_dm(creator_username="anna", other_username="bob")
    await stack.dm_svc.send_message(dm.id, sender_username="anna", content="hi")
    msgs = await stack.dm_svc.list_messages(dm.id, reader_username="anna")
    assert len(msgs) == 1 and msgs[0].content == "hi"


async def test_unread_and_mark_read(stack):
    """count_unread increments on new message; mark_read resets it to 0."""
    await stack.provision_user("anna")
    await stack.provision_user("bob")
    dm = await stack.dm_svc.create_dm(creator_username="anna", other_username="bob")
    await stack.dm_svc.send_message(dm.id, sender_username="anna", content="hi")
    assert await stack.dm_svc.count_unread(dm.id, username="bob") == 1
    await stack.dm_svc.mark_read(dm.id, username="bob")
    assert await stack.dm_svc.count_unread(dm.id, username="bob") == 0


async def test_mark_read_without_receipt_moves_only_the_watermark(stack):
    """Read receipts off: the reader's own unread clears, but the sender
    sees no read tick (no ``read`` delivery state)."""
    await stack.provision_user("anna")
    await stack.provision_user("bob")
    dm = await stack.dm_svc.create_dm(creator_username="anna", other_username="bob")
    await stack.dm_svc.send_message(dm.id, sender_username="anna", content="hi")
    marked = await stack.dm_svc.mark_read(dm.id, username="bob", receipt=False)
    assert marked == 0
    assert await stack.dm_svc.count_unread(dm.id, username="bob") == 0
    states = await stack.dm_svc.list_delivery_states(dm.id, username="anna")
    assert [s for s in states if s["state"] == "read"] == []
    # With the receipt (the default) the tick appears.
    await stack.dm_svc.send_message(dm.id, sender_username="anna", content="again")
    assert await stack.dm_svc.mark_read(dm.id, username="bob") >= 1
    states = await stack.dm_svc.list_delivery_states(dm.id, username="anna")
    assert any(s["state"] == "read" for s in states)


async def _mute_of(stack, conv_id: str, username: str) -> str | None:
    members = await stack.dm_svc._convos.list_members(conv_id)
    return next(m.muted_until for m in members if m.username == username)


async def test_mute_and_unmute_own_seat_only(stack):
    """Muting stamps the caller's seat only; unread still counts; unmute clears."""
    await stack.provision_user("anna")
    await stack.provision_user("bob")
    dm = await stack.dm_svc.create_dm(creator_username="anna", other_username="bob")
    now = datetime(2026, 9, 29, 10, 0, tzinfo=UTC)
    until = await stack.dm_svc.mute(dm.id, username="bob", duration="8h", now=now)
    assert until == "2026-09-29T18:00:00+00:00"
    assert await _mute_of(stack, dm.id, "bob") == until
    assert await _mute_of(stack, dm.id, "anna") is None

    await stack.dm_svc.send_message(dm.id, sender_username="anna", content="hi")
    assert await stack.dm_svc.count_unread(dm.id, username="bob") == 1

    await stack.dm_svc.unmute(dm.id, username="bob")
    assert await _mute_of(stack, dm.id, "bob") is None


async def test_mute_forever_uses_sentinel(stack):
    await stack.provision_user("anna")
    await stack.provision_user("bob")
    dm = await stack.dm_svc.create_dm(creator_username="anna", other_username="bob")
    until = await stack.dm_svc.mute(dm.id, username="anna", duration="forever")
    assert until == MUTED_FOREVER


async def test_mute_rejects_unknown_duration(stack):
    await stack.provision_user("anna")
    await stack.provision_user("bob")
    dm = await stack.dm_svc.create_dm(creator_username="anna", other_username="bob")
    with pytest.raises(ValueError):
        await stack.dm_svc.mute(dm.id, username="anna", duration="3d")
    assert await _mute_of(stack, dm.id, "anna") is None


async def test_group_notif_level_round_trip(stack):
    """A member sets their own group level; others keep ``all``."""
    for u in ("anna", "bob", "carl"):
        await stack.provision_user(u)
    g = await stack.dm_svc.create_group_dm(
        creator_username="anna", member_usernames=["bob", "carl"], name="Team"
    )
    assert (
        await stack.dm_svc.set_notif_level(g.id, username="bob", level="mentions")
        == "mentions"
    )
    levels = {
        m.username: m.notif_level for m in await stack.dm_svc._convos.list_members(g.id)
    }
    assert levels == {"anna": "all", "bob": "mentions", "carl": "all"}
    await stack.dm_svc.set_notif_level(g.id, username="bob", level="all")
    levels = {
        m.username: m.notif_level for m in await stack.dm_svc._convos.list_members(g.id)
    }
    assert levels["bob"] == "all"


async def test_notif_level_rejects_bad_level_one_to_one_and_outsiders(stack):
    for u in ("anna", "bob", "carl", "dora"):
        await stack.provision_user(u)
    g = await stack.dm_svc.create_group_dm(
        creator_username="anna", member_usernames=["bob", "dora"], name="G"
    )
    dm = await stack.dm_svc.create_dm(creator_username="anna", other_username="bob")
    with pytest.raises(ValueError):
        await stack.dm_svc.set_notif_level(g.id, username="bob", level="muted")
    with pytest.raises(ValueError):
        # A 1:1 has one other person — every message is "for you".
        await stack.dm_svc.set_notif_level(dm.id, username="bob", level="mentions")
    with pytest.raises(PermissionError):
        await stack.dm_svc.set_notif_level(g.id, username="carl", level="mentions")


async def test_send_message_carries_resolved_mentions(stack):
    """``DmMessageCreated.mentions`` lists seated members only."""
    for u in ("anna", "bob", "carl", "dave"):
        await stack.provision_user(u)
    g = await stack.dm_svc.create_group_dm(
        creator_username="anna", member_usernames=["bob", "carl"], name="G"
    )
    seen: list[DmMessageCreated] = []

    async def _grab(ev: DmMessageCreated) -> None:
        seen.append(ev)

    stack.dm_svc._bus.subscribe(DmMessageCreated, _grab)
    await stack.dm_svc.send_message(
        g.id, sender_username="anna", content="@bob and @dave, lunch?"
    )
    bob = await stack.dm_svc._users.get("bob")
    assert [m.user_id for m in seen[-1].mentions] == [bob.user_id]
    # Location pins are structured JSON, never parsed for mentions.
    assert seen[-1].message_type == "text"


async def test_edit_message_publishes_only_newly_added_mentions(stack):
    for u in ("anna", "bob", "carl"):
        await stack.provision_user(u)
    g = await stack.dm_svc.create_group_dm(
        creator_username="anna", member_usernames=["bob", "carl"], name="G"
    )
    msg = await stack.dm_svc.send_message(
        g.id, sender_username="anna", content="hey @bob"
    )
    seen: list[DmMessageUpdated] = []

    async def _grab(ev: DmMessageUpdated) -> None:
        seen.append(ev)

    stack.dm_svc._bus.subscribe(DmMessageUpdated, _grab)
    await stack.dm_svc.edit_message(
        msg.id, editor_username="anna", new_content="hey @bob and @carl"
    )
    carl = await stack.dm_svc._users.get("carl")
    assert len(seen) == 1
    assert [m.user_id for m in seen[0].new_mentions] == [carl.user_id]
    assert seen[0].content == "hey @bob and @carl"
    assert seen[0].sender_display_name == "anna"
    bob = await stack.dm_svc._users.get("bob")
    assert set(seen[0].recipient_user_ids) == {bob.user_id, carl.user_id}


async def test_mute_is_members_only(stack):
    await stack.provision_user("anna")
    await stack.provision_user("bob")
    await stack.provision_user("carl")
    dm = await stack.dm_svc.create_dm(creator_username="anna", other_username="bob")
    with pytest.raises(PermissionError):
        await stack.dm_svc.mute(dm.id, username="carl", duration="1h")
    with pytest.raises(PermissionError):
        await stack.dm_svc.unmute(dm.id, username="carl")


async def test_edit_delete_sender_only(stack):
    """Only the sender can edit or delete their message."""
    await stack.provision_user("anna")
    await stack.provision_user("bob")
    dm = await stack.dm_svc.create_dm(creator_username="anna", other_username="bob")
    m = await stack.dm_svc.send_message(dm.id, sender_username="anna", content="hi")
    await stack.dm_svc.edit_message(m.id, editor_username="anna", new_content="hey")
    with pytest.raises(PermissionError):
        await stack.dm_svc.edit_message(m.id, editor_username="bob", new_content="x")
    await stack.dm_svc.delete_message(m.id, actor_username="anna")
    with pytest.raises(PermissionError):
        await stack.dm_svc.delete_message(m.id, actor_username="bob")


async def test_delete_message_removes_media_file(stack, tmp_dir):
    """Deleting an image DM unlinks its backing media file from disk."""
    media_dir = tmp_dir / "media"
    media_dir.mkdir(parents=True, exist_ok=True)
    (media_dir / "del.webp").write_bytes(b"bytes")
    dm_svc = DmService(
        SqliteConversationRepo(stack.db),
        SqliteUserRepo(stack.db),
        EventBus(),
        media_dir=media_dir,
        media_refs=SqliteMediaReferenceRepo(stack.db),
    )
    await stack.provision_user("anna")
    await stack.provision_user("bob")
    dm = await dm_svc.create_dm(creator_username="anna", other_username="bob")
    msg = await dm_svc.send_message(
        dm.id,
        sender_username="anna",
        content="",
        type="image",
        media_url="api/media/del.webp",
        file_name="del.webp",
        mime_type="image/webp",
        file_size_bytes=5,
    )
    assert (media_dir / "del.webp").exists()
    await dm_svc.delete_message(msg.id, actor_username="anna")
    assert not (media_dir / "del.webp").exists()


async def test_group_dm(stack):
    """Creating a group DM produces a GROUP_DM conversation."""
    for name in ["anna", "bob", "carl"]:
        await stack.provision_user(name)
    gdm = await stack.dm_svc.create_group_dm(
        creator_username="anna",
        member_usernames=["bob", "carl"],
        name="Crew",
    )
    assert gdm.type is ConversationType.GROUP_DM


async def test_leave(stack):
    """Leaving a DM removes it from the user's conversation list."""
    await stack.provision_user("anna")
    await stack.provision_user("bob")
    dm = await stack.dm_svc.create_dm(creator_username="anna", other_username="bob")
    await stack.dm_svc.leave(dm.id, username="anna")
    convos = await stack.dm_svc.list_conversations("anna")
    assert dm.id not in {c.id for c in convos}


async def test_create_dm_rejected_when_recipient_blocked_sender(stack):
    """Recipient → sender block rejects new 1:1 DM creation."""
    from socialhome.services.dm_service import RecipientBlockedError

    a = await stack.provision_user("anna")
    await stack.provision_user("bob")
    await stack.user_svc.block("bob", a.user_id)
    with pytest.raises(RecipientBlockedError):
        await stack.dm_svc.create_dm(creator_username="anna", other_username="bob")


async def test_create_dm_rejected_when_sender_blocked_recipient(stack):
    """Sender → recipient block rejects new 1:1 DM creation."""
    from socialhome.services.dm_service import RecipientBlockedError

    await stack.provision_user("anna")
    b = await stack.provision_user("bob")
    await stack.user_svc.block("anna", b.user_id)
    with pytest.raises(RecipientBlockedError):
        await stack.dm_svc.create_dm(creator_username="anna", other_username="bob")


async def test_send_message_rejected_when_recipient_blocked_sender(stack):
    """A block on an *existing* 1:1 DM rejects sends on both sides.

    Symmetric write gate: once bob blocks anna, neither can post in the
    DM — this matches WhatsApp's expectation that you cannot talk to
    someone you blocked.
    """
    from socialhome.services.dm_service import RecipientBlockedError

    a = await stack.provision_user("anna")
    await stack.provision_user("bob")
    dm = await stack.dm_svc.create_dm(creator_username="anna", other_username="bob")
    await stack.user_svc.block("bob", a.user_id)
    with pytest.raises(RecipientBlockedError):
        await stack.dm_svc.send_message(dm.id, sender_username="anna", content="hi")
    with pytest.raises(RecipientBlockedError):
        await stack.dm_svc.send_message(dm.id, sender_username="bob", content="bye")


async def test_group_dm_send_ignores_personal_block(stack):
    """Group DMs are not gated by personal block in v1 — see read-side note."""
    a = await stack.provision_user("anna")
    await stack.provision_user("bob")
    await stack.provision_user("carol")
    g = await stack.dm_svc.create_group_dm(
        creator_username="anna",
        member_usernames=["bob", "carol"],
    )
    # bob blocks anna; anna's group send still goes through.
    await stack.user_svc.block("bob", a.user_id)
    msg = await stack.dm_svc.send_message(g.id, sender_username="anna", content="hi")
    assert msg.content == "hi"


async def test_self_dm_rejected(stack):
    """Creating a DM to yourself raises ValueError."""
    await stack.provision_user("a")
    with pytest.raises(ValueError, match="yourself"):
        await stack.dm_svc.create_dm(creator_username="a", other_username="a")


async def test_send_bad_type(stack):
    """Sending with invalid message type raises ValueError."""
    await stack.provision_user("a")
    await stack.provision_user("b")
    dm = await stack.dm_svc.create_dm(creator_username="a", other_username="b")
    with pytest.raises(ValueError, match="invalid"):
        await stack.dm_svc.send_message(
            dm.id, sender_username="a", content="x", type="bogus"
        )


async def test_non_member_cannot_send(stack):
    """Non-member sending a message raises PermissionError."""
    await stack.provision_user("a")
    await stack.provision_user("b")
    await stack.provision_user("c")
    dm = await stack.dm_svc.create_dm(creator_username="a", other_username="b")
    with pytest.raises(PermissionError):
        await stack.dm_svc.send_message(dm.id, sender_username="c", content="x")


async def test_send_image_same_household(stack):
    """An image message in a same-household DM rides through fine.

    Same-household means no remote members; the relay-only gate is a
    no-op for this case and the row gets stored with the full media
    metadata triple.
    """
    await stack.provision_user("anna")
    await stack.provision_user("bob")
    dm = await stack.dm_svc.create_dm(creator_username="anna", other_username="bob")
    msg = await stack.dm_svc.send_message(
        dm.id,
        sender_username="anna",
        content="",
        type="image",
        media_url="api/media/cat.webp",
        file_name="cat.jpg",
        mime_type="image/jpeg",
        file_size_bytes=1234,
    )
    assert msg.type == "image"
    assert msg.media_url == "api/media/cat.webp"
    assert msg.file_name == "cat.jpg"
    assert msg.mime_type == "image/jpeg"
    assert msg.file_size_bytes == 1234


async def test_send_file_same_household(stack):
    """``type='file'`` works the same way — generic attachments are in scope."""
    await stack.provision_user("anna")
    await stack.provision_user("bob")
    dm = await stack.dm_svc.create_dm(creator_username="anna", other_username="bob")
    msg = await stack.dm_svc.send_message(
        dm.id,
        sender_username="anna",
        content="",
        type="file",
        media_url="api/media/invoice.pdf",
        file_name="invoice.pdf",
        mime_type="application/pdf",
        file_size_bytes=99_000,
    )
    assert msg.type == "file"
    assert msg.file_name == "invoice.pdf"


async def test_send_image_rejects_empty_media_url(stack):
    """An image message without ``media_url`` is a developer error."""
    await stack.provision_user("anna")
    await stack.provision_user("bob")
    dm = await stack.dm_svc.create_dm(creator_username="anna", other_username="bob")
    with pytest.raises(ValueError, match="media_url"):
        await stack.dm_svc.send_message(
            dm.id,
            sender_username="anna",
            content="",
            type="image",
            media_url=None,
        )


async def test_send_image_allows_empty_caption(stack):
    """A picture-only DM (no caption) is a valid send.

    Empty ``content`` is a hard error for ``type='text'`` but fine for
    media types — most photo messages have no caption at all.
    """
    await stack.provision_user("anna")
    await stack.provision_user("bob")
    dm = await stack.dm_svc.create_dm(creator_username="anna", other_username="bob")
    msg = await stack.dm_svc.send_message(
        dm.id,
        sender_username="anna",
        content="",
        type="image",
        media_url="api/media/cat.webp",
    )
    assert msg.content == ""
    assert msg.type == "image"


@pytest.mark.parametrize(
    "media_url",
    [
        "javascript:alert(document.domain)",
        "https://tracker.example/pixel.png",
        "//evil.example/x.png",
        "media/cat.webp",
        "api/media/../../etc/passwd",
        "api/media/",
    ],
)
async def test_send_message_rejects_non_local_media_url(stack, media_url):
    """F5: ``media_url`` is only ever a local upload (``api/media/<name>``).

    A ``javascript:`` URL here became an "Open in new tab" XSS for every
    member of the chat; a remote URL leaks their IPs. Refused with the
    coded :class:`InvalidMediaRefError` (422 ``INVALID_MEDIA_URL``).
    """
    await stack.provision_user("anna")
    await stack.provision_user("bob")
    dm = await stack.dm_svc.create_dm(creator_username="anna", other_username="bob")
    with pytest.raises(InvalidMediaRefError):
        await stack.dm_svc.send_message(
            dm.id,
            sender_username="anna",
            content="",
            type="file",
            media_url=media_url,
            file_name="evil.pdf",
        )
    assert await stack.dm_svc.list_messages(dm.id, reader_username="anna") == []


async def test_send_message_normalises_local_media_url(stack):
    """A leading ``/`` on a local ref is stored in the canonical shape."""
    await stack.provision_user("anna")
    await stack.provision_user("bob")
    dm = await stack.dm_svc.create_dm(creator_username="anna", other_username="bob")
    msg = await stack.dm_svc.send_message(
        dm.id,
        sender_username="anna",
        content="",
        type="image",
        media_url="/api/media/cat.webp",
    )
    assert msg.media_url == "api/media/cat.webp"


async def test_add_to_1on1_rejected(stack):
    """Adding a member to a 1:1 DM raises ValueError."""
    await stack.provision_user("a")
    await stack.provision_user("b")
    await stack.provision_user("c")
    dm = await stack.dm_svc.create_dm(creator_username="a", other_username="b")
    with pytest.raises(ValueError, match="1:1"):
        await stack.dm_svc.add_group_member(dm.id, actor_username="a", new_username="c")


async def test_edit_empty_content(stack):
    """Editing a message to empty content raises ValueError."""
    await stack.provision_user("a")
    await stack.provision_user("b")
    dm = await stack.dm_svc.create_dm(creator_username="a", other_username="b")
    m = await stack.dm_svc.send_message(dm.id, sender_username="a", content="hi")
    with pytest.raises(ValueError):
        await stack.dm_svc.edit_message(m.id, editor_username="a", new_content="")


# ─── §23.47 length cap ────────────────────────────────────────────────────


async def test_send_message_rejects_over_max_length(stack):
    from socialhome.services.dm_service import MAX_DM_LENGTH

    await stack.provision_user("a")
    await stack.provision_user("b")
    dm = await stack.dm_svc.create_dm(creator_username="a", other_username="b")
    too_long = "x" * (MAX_DM_LENGTH + 1)
    with pytest.raises(ValueError, match="exceeds"):
        await stack.dm_svc.send_message(
            dm.id,
            sender_username="a",
            content=too_long,
        )


async def test_send_message_at_max_length_succeeds(stack):
    from socialhome.services.dm_service import MAX_DM_LENGTH

    await stack.provision_user("a")
    await stack.provision_user("b")
    dm = await stack.dm_svc.create_dm(creator_username="a", other_username="b")
    msg = await stack.dm_svc.send_message(
        dm.id,
        sender_username="a",
        content="x" * MAX_DM_LENGTH,
    )
    assert len(msg.content) == MAX_DM_LENGTH


async def test_edit_message_rejects_over_max_length(stack):
    from socialhome.services.dm_service import MAX_DM_LENGTH

    await stack.provision_user("a")
    await stack.provision_user("b")
    dm = await stack.dm_svc.create_dm(creator_username="a", other_username="b")
    msg = await stack.dm_svc.send_message(
        dm.id,
        sender_username="a",
        content="hi",
    )
    with pytest.raises(ValueError, match="exceeds"):
        await stack.dm_svc.edit_message(
            msg.id,
            editor_username="a",
            new_content="x" * (MAX_DM_LENGTH + 1),
        )


# ─── §11/§13 outbound federation fan-out ──────────────────────────────────


class _FakeFederationService:
    """Collects send_event calls for outbound DM assertions."""

    def __init__(self) -> None:
        self.sent: list[dict] = []

    async def send_event(self, *, to_instance_id, event_type, payload, space_id=None):
        self.sent.append(
            {
                "to": to_instance_id,
                "type": event_type,
                "payload": payload,
            }
        )


class _FakeFederationRepo:
    """Stand-in for AbstractFederationRepo — returns confirmed peers by id."""

    def __init__(self, peers):
        self._peers = peers

    async def get_instance(self, instance_id):
        return self._peers.get(instance_id)


def _confirmed_peer(instance_id: str):
    from types import SimpleNamespace

    from socialhome.domain.federation import PairingStatus

    return SimpleNamespace(id=instance_id, status=PairingStatus.CONFIRMED)


def _unconfirmed_peer(instance_id: str):
    from types import SimpleNamespace

    from socialhome.domain.federation import PairingStatus

    return SimpleNamespace(id=instance_id, status=PairingStatus.PENDING_SENT)


def _space_session_peer(instance_id: str):
    """CONFIRMED, but reached through a §D2b invite link — a household we
    share a space with, never a DM peer."""
    from types import SimpleNamespace

    from socialhome.domain.federation import InstanceSource, PairingStatus

    return SimpleNamespace(
        id=instance_id,
        status=PairingStatus.CONFIRMED,
        source=InstanceSource.SPACE_SESSION,
    )


async def _attach_remote_member(stack, *, conversation_id, instance_id, username):
    from datetime import datetime

    from socialhome.domain.conversation import RemoteConversationMember

    await stack.dm_svc._convos.add_remote_member(
        RemoteConversationMember(
            conversation_id=conversation_id,
            instance_id=instance_id,
            remote_username=username,
            joined_at=datetime.now(UTC).isoformat(),
        ),
    )


async def test_send_federates_to_confirmed_peer(stack):
    fed = _FakeFederationService()
    repo = _FakeFederationRepo({"peer-a": _confirmed_peer("peer-a")})
    stack.dm_svc.attach_federation(fed, repo, own_instance_id="self")

    await stack.provision_user("anna")
    await stack.provision_user("bob")
    dm = await stack.dm_svc.create_dm(creator_username="anna", other_username="bob")
    await _attach_remote_member(
        stack,
        conversation_id=dm.id,
        instance_id="peer-a",
        username="bob",
    )
    await stack.dm_svc.send_message(dm.id, sender_username="anna", content="hi")

    from socialhome.domain.federation import FederationEventType

    sent = [s for s in fed.sent if s["type"] == FederationEventType.DM_MESSAGE]
    assert len(sent) == 1
    assert sent[0]["to"] == "peer-a"
    assert sent[0]["payload"]["content"] == "hi"
    assert sent[0]["payload"]["conversation_id"] == dm.id


async def test_send_skips_unconfirmed_peer(stack):
    fed = _FakeFederationService()
    repo = _FakeFederationRepo({"peer-a": _unconfirmed_peer("peer-a")})
    stack.dm_svc.attach_federation(fed, repo, own_instance_id="self")
    await stack.provision_user("anna")
    await stack.provision_user("bob")
    dm = await stack.dm_svc.create_dm(creator_username="anna", other_username="bob")
    await _attach_remote_member(
        stack,
        conversation_id=dm.id,
        instance_id="peer-a",
        username="bob",
    )
    await stack.dm_svc.send_message(dm.id, sender_username="anna", content="hi")
    assert fed.sent == []


async def test_send_skips_own_instance(stack):
    fed = _FakeFederationService()
    repo = _FakeFederationRepo({"self": _confirmed_peer("self")})
    stack.dm_svc.attach_federation(fed, repo, own_instance_id="self")
    await stack.provision_user("anna")
    await stack.provision_user("bob")
    dm = await stack.dm_svc.create_dm(creator_username="anna", other_username="bob")
    await _attach_remote_member(
        stack,
        conversation_id=dm.id,
        instance_id="self",
        username="bob",
    )
    await stack.dm_svc.send_message(dm.id, sender_username="anna", content="hi")
    assert fed.sent == []


async def test_edit_resends_dm_message_with_edited_at(stack):
    fed = _FakeFederationService()
    repo = _FakeFederationRepo({"peer-a": _confirmed_peer("peer-a")})
    stack.dm_svc.attach_federation(fed, repo, own_instance_id="self")
    await stack.provision_user("anna")
    await stack.provision_user("bob")
    dm = await stack.dm_svc.create_dm(creator_username="anna", other_username="bob")
    await _attach_remote_member(
        stack,
        conversation_id=dm.id,
        instance_id="peer-a",
        username="bob",
    )
    msg = await stack.dm_svc.send_message(dm.id, sender_username="anna", content="hi")
    fed.sent.clear()
    await stack.dm_svc.edit_message(msg.id, editor_username="anna", new_content="hey")
    assert len(fed.sent) == 1
    assert fed.sent[0]["payload"]["content"] == "hey"
    assert fed.sent[0]["payload"].get("edited_at")


async def test_delete_federates_deletion(stack):
    from socialhome.domain.federation import FederationEventType

    fed = _FakeFederationService()
    repo = _FakeFederationRepo({"peer-a": _confirmed_peer("peer-a")})
    stack.dm_svc.attach_federation(fed, repo, own_instance_id="self")
    await stack.provision_user("anna")
    await stack.provision_user("bob")
    dm = await stack.dm_svc.create_dm(creator_username="anna", other_username="bob")
    await _attach_remote_member(
        stack,
        conversation_id=dm.id,
        instance_id="peer-a",
        username="bob",
    )
    msg = await stack.dm_svc.send_message(dm.id, sender_username="anna", content="hi")
    fed.sent.clear()
    await stack.dm_svc.delete_message(msg.id, actor_username="anna")
    dels = [s for s in fed.sent if s["type"] == FederationEventType.DM_MESSAGE_DELETED]
    assert len(dels) == 1
    assert dels[0]["payload"]["message_id"] == msg.id


async def test_reactions_federate_add_and_remove(stack):
    from socialhome.domain.federation import FederationEventType

    fed = _FakeFederationService()
    repo = _FakeFederationRepo({"peer-a": _confirmed_peer("peer-a")})
    stack.dm_svc.attach_federation(fed, repo, own_instance_id="self")
    await stack.provision_user("anna")
    await stack.provision_user("bob")
    dm = await stack.dm_svc.create_dm(creator_username="anna", other_username="bob")
    await _attach_remote_member(
        stack,
        conversation_id=dm.id,
        instance_id="peer-a",
        username="bob",
    )
    msg = await stack.dm_svc.send_message(dm.id, sender_username="anna", content="hi")
    fed.sent.clear()
    await stack.dm_svc.add_reaction(msg.id, username="anna", emoji="👍")
    await stack.dm_svc.remove_reaction(msg.id, username="anna", emoji="👍")
    reacts = [
        s for s in fed.sent if s["type"] == FederationEventType.DM_MESSAGE_REACTION
    ]
    assert [s["payload"]["action"] for s in reacts] == ["add", "remove"]
    assert all(s["payload"]["emoji"] == "👍" for s in reacts)


async def test_send_without_federation_attached_is_noop(stack):
    """DmService with no federation attached must still work locally."""
    await stack.provision_user("anna")
    await stack.provision_user("bob")
    dm = await stack.dm_svc.create_dm(creator_username="anna", other_username="bob")
    # No remote member → no fan-out needed; and no federation service attached.
    msg = await stack.dm_svc.send_message(dm.id, sender_username="anna", content="hi")
    assert msg.content == "hi"


async def test_fan_out_mixes_confirmed_and_unconfirmed_peers(stack):
    """One confirmed + one unconfirmed peer → only the confirmed gets send_event."""
    fed = _FakeFederationService()
    repo = _FakeFederationRepo(
        {
            "peer-ok": _confirmed_peer("peer-ok"),
            "peer-new": _unconfirmed_peer("peer-new"),
        }
    )
    stack.dm_svc.attach_federation(fed, repo, own_instance_id="self")
    await stack.provision_user("anna")
    await stack.provision_user("bob")
    await stack.provision_user("carl")
    gdm = await stack.dm_svc.create_group_dm(
        creator_username="anna",
        member_usernames=["bob", "carl"],
        name="Crew",
    )
    await _attach_remote_member(
        stack,
        conversation_id=gdm.id,
        instance_id="peer-ok",
        username="bob-ok",
    )
    await _attach_remote_member(
        stack,
        conversation_id=gdm.id,
        instance_id="peer-new",
        username="carl-new",
    )
    await stack.dm_svc.send_message(gdm.id, sender_username="anna", content="hi")
    from socialhome.domain.federation import FederationEventType

    sent = [s for s in fed.sent if s["type"] == FederationEventType.DM_MESSAGE]
    # Only the confirmed peer received the event. peer-new takes the DM
    # history sync path when it becomes reachable.
    assert {s["to"] for s in sent} == {"peer-ok"}


async def test_fan_out_deduplicates_same_instance(stack):
    """Two remote members on the same instance → one send_event call."""
    fed = _FakeFederationService()
    repo = _FakeFederationRepo({"peer-a": _confirmed_peer("peer-a")})
    stack.dm_svc.attach_federation(fed, repo, own_instance_id="self")
    await stack.provision_user("anna")
    await stack.provision_user("bob")
    await stack.provision_user("carl")
    gdm = await stack.dm_svc.create_group_dm(
        creator_username="anna",
        member_usernames=["bob", "carl"],
        name="Crew",
    )
    await _attach_remote_member(
        stack,
        conversation_id=gdm.id,
        instance_id="peer-a",
        username="bob-remote",
    )
    await _attach_remote_member(
        stack,
        conversation_id=gdm.id,
        instance_id="peer-a",
        username="carl-remote",
    )
    await stack.dm_svc.send_message(gdm.id, sender_username="anna", content="hi")
    from socialhome.domain.federation import FederationEventType

    sent = [s for s in fed.sent if s["type"] == FederationEventType.DM_MESSAGE]
    assert len(sent) == 1
    assert sent[0]["to"] == "peer-a"


# ─── §task-5 per-pair user-visibility gate on DM fan-out ─────────────────────


class _FakeVisibilityRepo:
    """Per-peer hide list — Protocol-shape fake. Matches the
    ``AbstractPeerUserVisibilityRepo.hidden_user_ids_for_peer``
    signature exactly."""

    def __init__(self) -> None:
        self._hidden: dict[str, set[str]] = {}

    def hide(self, peer: str, user_id: str) -> None:
        self._hidden.setdefault(peer, set()).add(user_id)

    async def hidden_user_ids_for_peer(self, peer: str) -> frozenset[str]:
        return frozenset(self._hidden.get(peer, set()))


async def test_dm_message_outbound_skips_peers_where_sender_is_hidden(stack):
    """When the sender is hidden from a peer, DM_MESSAGE must NOT be sent to
    that peer, but the local message row is still created (forward-only).

    Setup: two remote peers — peer-ok and peer-hidden. The sender (anna)
    is hidden from peer-hidden but not from peer-ok.

    Expected:
    - peer-ok receives DM_MESSAGE
    - peer-hidden does NOT receive DM_MESSAGE
    - The message row was created locally (list_messages returns it)
    """
    from socialhome.domain.federation import FederationEventType

    fed = _FakeFederationService()
    fed_repo = _FakeFederationRepo(
        {
            "peer-ok": _confirmed_peer("peer-ok"),
            "peer-hidden": _confirmed_peer("peer-hidden"),
        }
    )
    vis_repo = _FakeVisibilityRepo()

    anna = await stack.provision_user("anna")
    await stack.provision_user("bob")
    await stack.provision_user("carl")
    gdm = await stack.dm_svc.create_group_dm(
        creator_username="anna",
        member_usernames=["bob", "carl"],
        name="cross-hh",
    )
    # Hide anna from peer-hidden (not from peer-ok).
    vis_repo.hide("peer-hidden", anna.user_id)

    # Re-construct with visibility_repo wired.
    from socialhome.services.dm_service import DmService

    stack.dm_svc = DmService(
        stack.dm_svc._convos,
        stack.dm_svc._users,
        stack.dm_svc._bus,
        visibility_repo=vis_repo,
    )
    stack.dm_svc.attach_federation(fed, fed_repo, own_instance_id="self")

    await _attach_remote_member(
        stack, conversation_id=gdm.id, instance_id="peer-ok", username="bob-ok"
    )
    await _attach_remote_member(
        stack, conversation_id=gdm.id, instance_id="peer-hidden", username="bob-hidden"
    )

    await stack.dm_svc.send_message(gdm.id, sender_username="anna", content="secret")

    sent = [s for s in fed.sent if s["type"] == FederationEventType.DM_MESSAGE]
    assert {s["to"] for s in sent} == {"peer-ok"}, (
        f"expected only peer-ok to receive; got {[s['to'] for s in sent]}"
    )
    # Local row still created (forward-only semantics).
    msgs = await stack.dm_svc.list_messages(gdm.id, reader_username="anna")
    assert len(msgs) == 1
    assert msgs[0].content == "secret"


async def test_a_dm_delete_reaches_a_peer_the_sender_was_hidden_from_since(stack):
    """A delete follows the message, not today's visibility (review B1): a
    message sent before the sender was hidden (or became protected, hidden
    until allowed) must not stay there. The envelope carries ids only."""
    from socialhome.domain.federation import FederationEventType
    from socialhome.services.dm_service import DmService

    fed = _FakeFederationService()
    fed_repo = _FakeFederationRepo({"peer-hidden": _confirmed_peer("peer-hidden")})
    vis_repo = _FakeVisibilityRepo()
    anna = await stack.provision_user("anna")
    await stack.provision_user("bob")
    await stack.provision_user("carl")
    gdm = await stack.dm_svc.create_group_dm(
        creator_username="anna", member_usernames=["bob", "carl"], name="cross-hh"
    )
    stack.dm_svc = DmService(
        stack.dm_svc._convos,
        stack.dm_svc._users,
        stack.dm_svc._bus,
        visibility_repo=vis_repo,
    )
    stack.dm_svc.attach_federation(fed, fed_repo, own_instance_id="self")
    await _attach_remote_member(
        stack, conversation_id=gdm.id, instance_id="peer-hidden", username="dora"
    )
    msg = await stack.dm_svc.send_message(gdm.id, sender_username="anna", content="hi")
    vis_repo.hide("peer-hidden", anna.user_id)
    await stack.dm_svc.delete_message(msg.id, actor_username="anna")
    [sent] = [
        s for s in fed.sent if s["type"] == FederationEventType.DM_MESSAGE_DELETED
    ]
    assert sent["to"] == "peer-hidden"


async def test_dm_message_outbound_no_repo_fans_to_every_peer(stack):
    """Without a visibility_repo (default None), all confirmed peers receive."""
    from socialhome.domain.federation import FederationEventType

    fed = _FakeFederationService()
    fed_repo = _FakeFederationRepo(
        {
            "peer-a": _confirmed_peer("peer-a"),
            "peer-b": _confirmed_peer("peer-b"),
        }
    )
    # No visibility_repo — default None means "no filter".
    stack.dm_svc.attach_federation(fed, fed_repo, own_instance_id="self")

    await stack.provision_user("anna")
    await stack.provision_user("bob")
    await stack.provision_user("carl")
    gdm = await stack.dm_svc.create_group_dm(
        creator_username="anna",
        member_usernames=["bob", "carl"],
        name="cross-hh",
    )
    await _attach_remote_member(
        stack, conversation_id=gdm.id, instance_id="peer-a", username="bob-a"
    )
    await _attach_remote_member(
        stack, conversation_id=gdm.id, instance_id="peer-b", username="bob-b"
    )

    await stack.dm_svc.send_message(gdm.id, sender_username="anna", content="hello")

    sent = [s for s in fed.sent if s["type"] == FederationEventType.DM_MESSAGE]
    assert {s["to"] for s in sent} == {"peer-a", "peer-b"}


async def test_send_skips_space_session_peer(stack):
    """§D2b — sharing a space via an invite link does not open a DM
    channel. The row is CONFIRMED, so only the ``source`` check keeps
    the message from federating."""
    fed = _FakeFederationService()
    repo = _FakeFederationRepo({"peer-a": _space_session_peer("peer-a")})
    stack.dm_svc.attach_federation(fed, repo, own_instance_id="self")

    await stack.provision_user("anna")
    await stack.provision_user("bob")
    dm = await stack.dm_svc.create_dm(creator_username="anna", other_username="bob")
    await _attach_remote_member(
        stack,
        conversation_id=dm.id,
        instance_id="peer-a",
        username="bob",
    )
    await stack.dm_svc.send_message(dm.id, sender_username="anna", content="hi")

    from socialhome.domain.federation import FederationEventType

    assert [s for s in fed.sent if s["type"] == FederationEventType.DM_MESSAGE] == []


# ── Location messages ─────────────────────────────────────────────────────


async def test_send_location_rounds_before_storing(stack):
    """A location message is stored with 4-dp coords + a coarse accuracy."""
    await stack.provision_user("anna")
    await stack.provision_user("bob")
    dm = await stack.dm_svc.create_dm(creator_username="anna", other_username="bob")
    msg = await stack.dm_svc.send_message(
        dm.id,
        sender_username="anna",
        type="location",
        content=json.dumps(
            {
                "lat": 52.370216789,
                "lon": 4.895167912,
                "accuracy_m": 7.3,
                "label": " Dam ",
            },
        ),
    )
    assert json.loads(msg.content) == {
        "lat": 52.3702,
        "lon": 4.8952,
        "label": "Dam",
        "accuracy_m": 25,
    }
    rows = await stack.dm_svc.list_messages(dm.id, reader_username="bob")
    assert rows[0].content == msg.content
    assert "52.370216789" not in rows[0].content


async def test_send_location_rejects_malformed(stack):
    await stack.provision_user("anna")
    await stack.provision_user("bob")
    dm = await stack.dm_svc.create_dm(creator_username="anna", other_username="bob")
    for bad in ("", "somewhere", '{"lat": 91, "lon": 0}'):
        with pytest.raises(ValueError):
            await stack.dm_svc.send_message(
                dm.id, sender_username="anna", type="location", content=bad
            )
    assert await stack.dm_svc.list_messages(dm.id, reader_username="anna") == []


async def test_location_notification_event_carries_rounded_content(stack):
    """The bus event every consumer (WS, notifications) reads is rounded."""
    await stack.provision_user("anna")
    await stack.provision_user("bob")
    seen: list[DmMessageCreated] = []

    async def _grab(ev: DmMessageCreated) -> None:
        seen.append(ev)

    stack.dm_svc._bus.subscribe(DmMessageCreated, _grab)
    dm = await stack.dm_svc.create_dm(creator_username="anna", other_username="bob")
    await stack.dm_svc.send_message(
        dm.id,
        sender_username="anna",
        type="location",
        content='{"lat": 1.123456789, "lon": 2.987654321}',
    )
    assert seen and seen[0].message_type == "location"
    assert json.loads(seen[0].content)["lat"] == 1.1235
    assert "1.123456789" not in seen[0].content


async def test_edit_location_rounds_and_rejects_malformed(stack):
    await stack.provision_user("anna")
    await stack.provision_user("bob")
    dm = await stack.dm_svc.create_dm(creator_username="anna", other_username="bob")
    m = await stack.dm_svc.send_message(
        dm.id,
        sender_username="anna",
        type="location",
        content='{"lat": 1, "lon": 2}',
    )
    await stack.dm_svc.edit_message(
        m.id,
        editor_username="anna",
        new_content='{"lat": 10.123456, "lon": 20.987654}',
    )
    rows = await stack.dm_svc.list_messages(dm.id, reader_username="anna")
    assert json.loads(rows[0].content)["lat"] == 10.1235
    assert "10.123456" not in rows[0].content
    with pytest.raises(ValueError):
        await stack.dm_svc.edit_message(
            m.id, editor_username="anna", new_content="plain text"
        )


async def test_edit_message_guards(stack):
    """Edits: wrong conversation → KeyError, deleted / voice note → ValueError,
    and the new ``edited_at`` comes back."""
    await stack.provision_user("anna")
    await stack.provision_user("bob")
    dm = await stack.dm_svc.create_dm(creator_username="anna", other_username="bob")
    msg = await stack.dm_svc.send_message(dm.id, sender_username="anna", content="a")
    at = await stack.dm_svc.edit_message(
        msg.id, editor_username="anna", new_content="b", conversation_id=dm.id
    )
    assert at.tzinfo is not None
    with pytest.raises(KeyError):
        await stack.dm_svc.edit_message(
            msg.id, editor_username="anna", new_content="c", conversation_id="other"
        )
    voice = await stack.dm_svc.send_message(
        dm.id,
        sender_username="anna",
        content="",
        type="audio",
        media_url="/api/media/x.opus",
    )
    with pytest.raises(ValueError):
        await stack.dm_svc.edit_message(
            voice.id, editor_username="anna", new_content="fake transcript"
        )
    await stack.dm_svc.delete_message(
        msg.id, actor_username="anna", conversation_id=dm.id
    )
    with pytest.raises(ValueError):
        await stack.dm_svc.edit_message(msg.id, editor_username="anna", new_content="d")


# ── Household dashboard acknowledgement ───────────────────────────────────


async def _household_chat_with_message(stack, *, content="@here dinner!"):
    convos = SqliteConversationRepo(stack.db)
    anna = await stack.provision_user("anna")
    await stack.provision_user("bob")
    chat = await convos.create_system_chat(SystemChatScope.HOUSEHOLD)
    for name in ("anna", "bob"):
        await convos.upsert_seat(chat.id, name, notif_level="all")
    msg = ConversationMessage(
        id="hh-msg-1",
        conversation_id=chat.id,
        sender_user_id=anna.user_id,
        content=content,
        created_at=datetime.now(UTC),
    )
    await convos.save_message(msg)
    return convos, chat, msg, anna


async def test_dashboard_ack_reacts_publishes_and_never_federates(stack):
    convos, _chat, msg, anna = await _household_chat_with_message(stack)
    fed = _FakeFederationService()
    repo = _FakeFederationRepo({"peer-a": _confirmed_peer("peer-a")})
    stack.dm_svc.attach_federation(fed, repo, own_instance_id="self")
    seen: list[DmMessageReactionChanged] = []

    async def grab(event):
        seen.append(event)

    stack.bus.subscribe(DmMessageReactionChanged, grab)
    await stack.dm_svc.acknowledge_on_dashboard(msg.id, as_user_id=DASHBOARD_AUTHOR)
    # Idempotent: a second tap on another tablet changes nothing.
    await stack.dm_svc.acknowledge_on_dashboard(msg.id, as_user_id=DASHBOARD_AUTHOR)
    reactions = await convos.list_reactions(msg.id)
    assert [(r.user_id, r.emoji) for r in reactions] == [(DASHBOARD_AUTHOR, ACK_EMOJI)]
    assert seen and seen[0].message_id == msg.id
    assert seen[0].emoji == ACK_EMOJI and seen[0].action == "add"
    assert seen[0].user_id == DASHBOARD_AUTHOR
    assert anna.user_id in seen[0].recipient_user_ids
    assert [
        s for s in fed.sent if s["type"] is FederationEventType.DM_MESSAGE_REACTION
    ] == []
    assert fed.sent == []


async def test_parallel_dashboard_acks_publish_once(stack):
    """Five tablets tapping "Got it" at once: one row, one live event."""
    convos, _chat, msg, _anna = await _household_chat_with_message(stack)
    seen: list[DmMessageReactionChanged] = []

    async def grab(event):
        seen.append(event)

    stack.bus.subscribe(DmMessageReactionChanged, grab)
    await asyncio.gather(
        *(
            stack.dm_svc.acknowledge_on_dashboard(msg.id, as_user_id=DASHBOARD_AUTHOR)
            for _ in range(5)
        )
    )
    assert len(await convos.list_reactions(msg.id)) == 1
    assert len(seen) == 1


async def test_dashboard_ack_credits_a_person(stack):
    convos, _chat, msg, _anna = await _household_chat_with_message(stack)
    bob = await stack.user_svc.get("bob")
    await stack.dm_svc.acknowledge_on_dashboard(msg.id, as_user_id=bob.user_id)
    assert [r.user_id for r in await convos.list_reactions(msg.id)] == [bob.user_id]


async def test_dashboard_ack_refuses_anything_but_a_live_household_message(stack):
    convos, _chat, msg, _anna = await _household_chat_with_message(stack)
    with pytest.raises(KeyError):
        await stack.dm_svc.acknowledge_on_dashboard("nope", as_user_id=DASHBOARD_AUTHOR)
    dm = await stack.dm_svc.create_dm(creator_username="anna", other_username="bob")
    dm_msg = await stack.dm_svc.send_message(
        dm.id, sender_username="anna", content="hi"
    )
    with pytest.raises(KeyError):
        await stack.dm_svc.acknowledge_on_dashboard(
            dm_msg.id, as_user_id=DASHBOARD_AUTHOR
        )
    assert await convos.list_reactions(dm_msg.id) == []
    await convos.soft_delete_message(msg.id)
    with pytest.raises(KeyError):
        await stack.dm_svc.acknowledge_on_dashboard(msg.id, as_user_id=DASHBOARD_AUTHOR)
    assert await convos.list_reactions(msg.id) == []


# ── §CP.F2: reactions on the REST read paths ─────────────────────────────


class _FakeGuardianBlocks:
    """A ``ChildProtectionService`` stand-in: the given guardian-block
    counterparts per user. Counts the counterpart reads."""

    def __init__(self, pairs: dict[str, frozenset[str]], *, fail: bool = False):
        self._pairs = pairs
        self._fail = fail
        self.reads = 0

    def register_gate(self, gate) -> None:
        pass

    async def is_protected(self, user_id: str) -> bool:
        return False

    async def guardian_block_counterparts(self, user_id: str) -> frozenset[str]:
        self.reads += 1
        if self._fail:
            raise RuntimeError("cp lookup down")
        return self._pairs.get(user_id, frozenset())


def _kid_bob_block(ids: dict[str, str]) -> _FakeGuardianBlocks:
    return _FakeGuardianBlocks(
        {
            ids["kid"]: frozenset({ids["bob"]}),
            ids["bob"]: frozenset({ids["kid"]}),
        }
    )


async def _group_with_reactions(stack):
    """A group anna + bob + kid + carl seated before any block (as a remote
    roster may), one message from anna with a 👍 from each of the four —
    then a guardian block separates kid and bob."""
    ids = {}
    for name in ("anna", "bob", "kid", "carl"):
        ids[name] = (await stack.provision_user(name)).user_id
    gdm = await stack.dm_svc.create_group_dm(
        creator_username="anna",
        member_usernames=["bob", "kid", "carl"],
        name="Crew",
    )
    msg = await stack.dm_svc.send_message(gdm.id, sender_username="anna", content="hi")
    for name in ("anna", "bob", "kid", "carl"):
        await stack.dm_svc.add_reaction(msg.id, username=name, emoji="👍")
    cp = _kid_bob_block(ids)
    stack.dm_svc.attach_child_protection(cp)
    return gdm, msg, ids, cp


def _reactors(reactions) -> set[str]:
    return {r.user_id for r in reactions}


_VIEWS = [("bob", "kid"), ("kid", "bob"), ("carl", None), ("anna", None)]


@pytest.mark.parametrize(("viewer", "hidden"), _VIEWS)
async def test_list_reactions_hides_a_guardian_blocked_reactor(stack, viewer, hidden):
    """§CP.F2: the roster leaves out whoever a guardian block separates from
    the viewer — the child's 👍 from the blocked adult and the reverse —
    the way the live ``dm.message_reaction`` frame does."""
    _, msg, ids, _ = await _group_with_reactions(stack)
    got = _reactors(await stack.dm_svc.list_reactions(msg.id, username=viewer))
    expected = set(ids.values()) - ({ids[hidden]} if hidden else set())
    assert got == expected


@pytest.mark.parametrize(("viewer", "hidden"), _VIEWS)
async def test_message_list_reactions_match_the_roster(stack, viewer, hidden):
    """The reactions attached to each listed message are the same set — and
    count — the single-message roster returns for that viewer."""
    gdm, msg, ids, _ = await _group_with_reactions(stack)
    rows = await stack.dm_svc.list_messages_with_reactions(
        gdm.id, reader_username=viewer
    )
    by_id = {m.id: rxs for m, rxs in rows}
    roster = await stack.dm_svc.list_reactions(msg.id, username=viewer)
    assert _reactors(by_id[msg.id]) == _reactors(roster)
    assert len(by_id[msg.id]) == len(roster) == (3 if hidden else 4)
    if hidden:
        assert ids[hidden] not in _reactors(by_id[msg.id])


async def test_message_list_reads_guardian_blocks_once_per_request(stack):
    gdm, _, _, cp = await _group_with_reactions(stack)
    stack.dm_svc._child_protection = None
    for i in range(5):
        await stack.dm_svc.send_message(gdm.id, sender_username="carl", content=f"{i}")
    stack.dm_svc.attach_child_protection(cp)
    cp.reads = 0
    rows = await stack.dm_svc.list_messages_with_reactions(
        gdm.id, reader_username="bob"
    )
    assert len(rows) == 6
    assert cp.reads == 1


async def test_message_list_hides_a_blocked_senders_message_and_its_reactions(
    stack,
):
    """A message from someone the reader is separated from is not listed, so
    neither are its reactions; its roster comes back empty for them."""
    gdm, _, ids, cp = await _group_with_reactions(stack)
    stack.dm_svc._child_protection = None
    kid_msg = await stack.dm_svc.send_message(
        gdm.id, sender_username="kid", content="from kid"
    )
    await stack.dm_svc.add_reaction(kid_msg.id, username="carl", emoji="🎉")
    stack.dm_svc.attach_child_protection(cp)
    rows = await stack.dm_svc.list_messages_with_reactions(
        gdm.id, reader_username="bob"
    )
    assert kid_msg.id not in {m.id for m, _ in rows}
    assert await stack.dm_svc.list_reactions(kid_msg.id, username="bob") == []
    carl_view = await stack.dm_svc.list_reactions(kid_msg.id, username="carl")
    assert _reactors(carl_view) == {ids["carl"]}


async def test_deleted_message_lists_no_reactions(stack):
    gdm, msg, _, _ = await _group_with_reactions(stack)
    await stack.dm_svc.delete_message(msg.id, actor_username="anna")
    rows = await stack.dm_svc.list_messages_with_reactions(
        gdm.id, reader_username="carl"
    )
    assert [rxs for m, rxs in rows if m.id == msg.id] == [[]]


async def test_reaction_reads_fail_closed_when_the_guardian_lookup_errors(stack):
    """A broken guardian lookup never falls back to the unfiltered roster."""
    gdm, msg, _, _ = await _group_with_reactions(stack)
    stack.dm_svc.attach_child_protection(_FakeGuardianBlocks({}, fail=True))
    with pytest.raises(RuntimeError):
        await stack.dm_svc.list_reactions(msg.id, username="bob")
    with pytest.raises(RuntimeError):
        await stack.dm_svc.list_messages_with_reactions(gdm.id, reader_username="bob")
