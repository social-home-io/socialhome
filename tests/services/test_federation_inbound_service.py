"""Tests for :class:`FederationInboundService` — §24 inbound event dispatch."""

from __future__ import annotations

import base64
import io
import logging
import random
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from PIL import Image as PILImage

from socialhome.crypto import (
    derive_instance_id,
    derive_user_id,
    ed25519_public_key,
    generate_space_keypair,
)
from socialhome.domain.calendar import CalendarEvent
from socialhome.domain.events import (
    CommentAdded,
    CommentUpdated,
    DmMessageCreated,
    DmMessageDeleted,
    DmMessageUpdated,
    PostDeleted,
    PostEdited,
    SpaceConfigChanged,
    SpaceFeaturesApplied,
    SpacePostCreated,
    UserStatusChanged,
)
from socialhome.domain.federation import FederationEvent, FederationEventType
from socialhome.domain.file_hashes import space_content_media_name
from socialhome.domain.gfs_server import GfsServer
from socialhome.domain.link_preview import LinkPreview
from socialhome.domain.media_constraints import (
    SPACE_COVER_MAX_BYTES,
    SPACE_COVER_MAX_DIMENSION,
)
from socialhome.domain.post import (
    FEED_POST_MAX_IMAGES,
    Comment,
    CommentType,
    Post,
    PostType,
)
from socialhome.domain.space import JoinMode, SpaceMember, SpaceType
from socialhome.domain.space_media_fields import SPACE_MEDIA_ITEMS
from socialhome.domain.space_media_ref import SpaceMediaLocalization
from socialhome.domain.user import UserStatus
from socialhome.federation.pending_parent_buffer import (
    DEFAULT_MAX_PER_KEY_PER_SENDER,
    PARENT_POST,
    PendingParentBuffer,
)
from socialhome.gfs_server_list_sig import sign_gfs_server_list
from socialhome.repositories import (
    SqliteConversationRepo,
    SqliteSpacePostRepo,
    SqliteSpaceRepo,
    SqliteUserRepo,
)
from socialhome.repositories.calendar_repo import SqliteSpaceCalendarRepo
from socialhome.repositories.dm_routing_repo import SqliteDmRoutingRepo
from socialhome.repositories.media_reference_repo import SqliteMediaReferenceRepo
from socialhome.repositories.space_cover_repo import SqliteSpaceCoverRepo
from socialhome.repositories.space_icon_repo import SqliteSpaceIconRepo
from socialhome.repositories.space_remote_member_repo import (
    SqliteSpaceRemoteMemberRepo,
)
from socialhome.services.federation_inbound_service import (
    FederationInboundService,
    _moment_expired,
)
from socialhome.services.inbound_media_store import (
    dm_media_name,
    media_basename,
    space_direct_media_name,
)
from tests.space_media_items import expected_urls, synthetic_object


@pytest.fixture
async def inbound(db, bus):
    service = FederationInboundService(
        bus=bus,
        conversation_repo=SqliteConversationRepo(db),
        space_post_repo=SqliteSpacePostRepo(db),
        space_repo=SqliteSpaceRepo(db),
        user_repo=SqliteUserRepo(db),
        # The roster mirror the §24.11 authorship rule binds authors to.
        # Most space tests below send from ``peer-a``, the space's host.
        space_remote_member_repo=SqliteSpaceRemoteMemberRepo(db),
    )
    return service


def _here(space_id: str, name: str, sender: str = "peer-a") -> str:
    """The reference a file ``sender`` delivers takes here."""
    return f"api/media/{space_direct_media_name(space_id, sender, name)}"


def _event(
    event_type, payload, *, from_instance="peer-a", space_id=None, media_bytes=None
):
    return FederationEvent(
        msg_id="msg-" + event_type.value,
        event_type=event_type,
        from_instance=from_instance,
        to_instance="self",
        timestamp=datetime.now(UTC).isoformat(),
        payload=payload,
        space_id=space_id,
        media_bytes=media_bytes,
    )


async def _seed_dm_people(db, remote_user_id: str = "user-remote") -> None:
    """``user-local`` lives here; ``remote_user_id`` (``remote``) on ``peer-a``."""
    await db.enqueue(
        "INSERT OR IGNORE INTO users(username, user_id, display_name) VALUES(?,?,?)",
        ("local", "user-local", "Local"),
    )
    await db.enqueue(
        "INSERT OR IGNORE INTO remote_instances(id, display_name,"
        " remote_identity_pk, key_self_to_remote, key_remote_to_self,"
        " remote_inbox_url, local_inbox_id, status, source)"
        " VALUES('peer-a', 'peer-a', ?, 'k1', 'k2', 'https://peer-a/wh',"
        " 'wh-peer-a', 'confirmed', 'manual')",
        ("00" * 32,),
    )
    await db.enqueue(
        "INSERT OR IGNORE INTO remote_users(user_id, instance_id, remote_username,"
        " display_name) VALUES(?,?,?,?)",
        (remote_user_id, "peer-a", "remote", "Remote"),
    )


async def _seed_dm(db, conv_id: str) -> None:
    """A DM between ``user-local`` and ``peer-a``'s ``user-remote``."""
    await _seed_dm_people(db)
    await db.enqueue(
        "INSERT INTO conversations(id, type, created_at) VALUES(?,?, datetime('now'))",
        (conv_id, "dm"),
    )
    await db.enqueue(
        "INSERT INTO conversation_members(conversation_id, username) VALUES(?,?)",
        (conv_id, "local"),
    )
    await db.enqueue(
        "INSERT INTO conversation_remote_members(conversation_id, instance_id,"
        " remote_username) VALUES(?,?,?)",
        (conv_id, "peer-a", "remote"),
    )


# ─── DM ──────────────────────────────────────────────────────────────────


async def test_dm_message_persists_and_publishes_event(db, bus, inbound):
    # Seed conversation row so FK is satisfied
    await _seed_dm(db, "conv-1")
    captured: list[DmMessageCreated] = []
    bus.subscribe(DmMessageCreated, captured.append)

    await inbound._on_dm_message(
        _event(
            FederationEventType.DM_MESSAGE,
            {
                "conversation_id": "conv-1",
                "message_id": "m-1",
                "sender_user_id": "user-remote",
                "sender_display_name": "Alice",
                "content": "hi",
                "recipient_user_ids": ["user-local"],
            },
        )
    )

    row = await db.fetchone(
        "SELECT id, content FROM conversation_messages WHERE id=?",
        ("m-1",),
    )
    assert row is not None
    assert row["content"] == "hi"
    assert len(captured) == 1
    assert captured[0].conversation_id == "conv-1"
    assert captured[0].recipient_user_ids == ("user-local",)


async def test_dm_message_duplicate_transport_does_not_publish_created_twice(
    db,
    bus,
    inbound,
):
    """Second arrival of the same envelope (e.g. WebRTC delivers, then
    HTTPS-inbox redelivers) must NOT republish ``DmMessageCreated`` —
    otherwise the user gets two bell rows + two pushes for one
    message. Race-safety is at the repo layer; this test pins the
    end-to-end contract that the inbound handler honours it."""
    from socialhome.domain.events import DmMessageUpdated

    await _seed_dm(db, "conv-dup")
    created: list[DmMessageCreated] = []
    updated: list[DmMessageUpdated] = []
    bus.subscribe(DmMessageCreated, created.append)
    bus.subscribe(DmMessageUpdated, updated.append)

    payload = {
        "conversation_id": "conv-dup",
        "message_id": "m-dup",
        "sender_user_id": "user-remote",
        "sender_display_name": "Alice",
        "content": "hi",
        "recipient_user_ids": ["user-local"],
    }
    await inbound._on_dm_message(_event(FederationEventType.DM_MESSAGE, payload))
    await inbound._on_dm_message(_event(FederationEventType.DM_MESSAGE, payload))

    # First arrival fired Created; second arrival is a silent no-op
    # (no Created, and no Updated either — there was no real edit).
    assert len(created) == 1
    assert len(updated) == 0


async def test_dm_message_edit_replay_publishes_updated(db, bus, inbound):
    """A genuine edit (payload carries ``edited_at``) on an existing
    row still publishes ``DmMessageUpdated`` so the SPA can patch
    the bubble in place. The audit pass that suppresses the no-op
    updated-publish for duplicate-transport replays must not also
    suppress legitimate edits."""
    from socialhome.domain.events import DmMessageUpdated

    await _seed_dm(db, "conv-edit")
    created: list[DmMessageCreated] = []
    updated: list[DmMessageUpdated] = []
    bus.subscribe(DmMessageCreated, created.append)
    bus.subscribe(DmMessageUpdated, updated.append)

    # First delivery — brand-new message.
    await inbound._on_dm_message(
        _event(
            FederationEventType.DM_MESSAGE,
            {
                "conversation_id": "conv-edit",
                "message_id": "m-edit",
                "sender_user_id": "user-remote",
                "sender_display_name": "Alice",
                "content": "original",
                "recipient_user_ids": ["user-local"],
            },
        )
    )
    # Sender re-fans the envelope with edited content + an
    # ``edited_at`` timestamp — the signal that this is a real edit.
    await inbound._on_dm_message(
        _event(
            FederationEventType.DM_MESSAGE,
            {
                "conversation_id": "conv-edit",
                "message_id": "m-edit",
                "sender_user_id": "user-remote",
                "sender_display_name": "Alice",
                "content": "edited content",
                "recipient_user_ids": ["user-local"],
                "edited_at": "2026-05-21T12:00:00+00:00",
            },
        )
    )

    assert len(created) == 1
    assert len(updated) == 1
    assert updated[0].content == "edited content"
    row = await db.fetchone(
        "SELECT content FROM conversation_messages WHERE id=?",
        ("m-edit",),
    )
    assert row is not None
    assert row["content"] == "edited content"


async def test_dm_message_missing_fields_drops(inbound):
    await inbound._on_dm_message(
        _event(
            FederationEventType.DM_MESSAGE,
            {"conversation_id": "conv-1"},  # missing message_id/sender_user_id
        )
    )
    # Nothing raised, nothing persisted — test passes when no exception


async def test_dm_message_lazy_creates_conversation_before_seq_record(db, bus):
    """Regression: DM_MESSAGE for an unknown conversation must not trip
    a FOREIGN KEY constraint on ``conversation_sender_sequences``.

    Pre-fix, ``_on_dm_message`` called ``record_received_seq`` (which
    FK-references ``conversations(id)``) *before* the
    ``_ensure_remote_dm_conversation`` lazy-create that builds the
    conversation row on the receiver. On a cross-household first send
    the receiver had no row yet → ``sqlite3.IntegrityError: FOREIGN
    KEY constraint failed`` → the handler crashed → the message never
    landed in ``/api/conversations``. Federation-demo's ``verify`` step
    surfaced this on the a→c DM check.

    After the fix: the conversation row is upserted up-front so the
    sequence record always finds its FK target.
    """
    routing_repo = SqliteDmRoutingRepo(db)
    inbound = FederationInboundService(
        bus=bus,
        conversation_repo=SqliteConversationRepo(db),
        space_post_repo=SqliteSpacePostRepo(db),
        space_repo=SqliteSpaceRepo(db),
        user_repo=SqliteUserRepo(db),
        dm_routing_repo=routing_repo,
    )

    # Deliberately do NOT pre-seed the conversation row. The handler
    # must lazy-create it.
    await _seed_dm_people(db)
    await inbound._on_dm_message(
        _event(
            FederationEventType.DM_MESSAGE,
            {
                "conversation_id": "conv-fresh",
                "message_id": "m-1",
                "sender_user_id": "user-remote",
                "content": "first contact",
                # Seq must be carried so the sequence-record path
                # (which is where the FK trips) actually runs.
                "sender_seq": 1,
                "recipient_user_ids": ["user-local"],
            },
        ),
    )

    # The conversation row was created on the receiver.
    conv_rows = await db.fetchall(
        "SELECT id FROM conversations WHERE id = ?",
        ("conv-fresh",),
    )
    assert conv_rows, "conversation row should be lazy-created by _on_dm_message"

    # The sequence row landed (no FK violation; watermark = 1).
    assert (
        await routing_repo.peek_sender_seq(
            conversation_id="conv-fresh",
            sender_user_id="user-remote",
        )
        == 1
    )


async def test_dm_message_first_inbound_sweeps_bogus_gaps(db, bus):
    """End-to-end regression for the receiver-side high-watermark fix.

    Pre-fix, the gap detector never advanced its high-watermark on the
    inbound path, so every message after the first re-tripped a bogus
    ``missing=1..N-1`` gap that landed in ``conversation_message_gaps``.
    The SPA's DmThreadPage renders those rows as a "X messages may be
    missing" banner.

    Repro shape:
      * pre-existing bogus gap rows for the (conv, sender) pair
      * ``conversation_sender_sequences`` row is empty (watermark = 0)
      * inbound ``DM_MESSAGE`` arrives with ``sender_seq=5``

    After the fix: gap rows are swept, watermark is seeded to 5, no new
    gap is inserted.
    """
    routing_repo = SqliteDmRoutingRepo(db)
    inbound = FederationInboundService(
        bus=bus,
        conversation_repo=SqliteConversationRepo(db),
        space_post_repo=SqliteSpacePostRepo(db),
        space_repo=SqliteSpaceRepo(db),
        user_repo=SqliteUserRepo(db),
        dm_routing_repo=routing_repo,
    )
    await _seed_dm(db, "conv-1")
    # Pre-seed the bogus rows the pre-fix detector would have inserted.
    await routing_repo.insert_gaps(
        conversation_id="conv-1",
        sender_user_id="user-remote",
        expected_seqs=[1, 2, 3, 4],
    )
    assert len(await routing_repo.list_open_gaps("conv-1")) == 4

    await inbound._on_dm_message(
        _event(
            FederationEventType.DM_MESSAGE,
            {
                "conversation_id": "conv-1",
                "message_id": "m-5",
                "sender_user_id": "user-remote",
                "content": "hi",
                "sender_seq": 5,
            },
        ),
    )

    # All bogus rows for (conv-1, user-remote) are gone.
    assert await routing_repo.list_open_gaps("conv-1") == []
    # Watermark seeded to the first observed seq.
    assert (
        await routing_repo.peek_sender_seq(
            conversation_id="conv-1",
            sender_user_id="user-remote",
        )
        == 5
    )

    # Follow-up message at the next seq — must NOT re-trip any gap.
    await inbound._on_dm_message(
        _event(
            FederationEventType.DM_MESSAGE,
            {
                "conversation_id": "conv-1",
                "message_id": "m-6",
                "sender_user_id": "user-remote",
                "content": "next",
                "sender_seq": 6,
            },
        ),
    )
    assert await routing_repo.list_open_gaps("conv-1") == []
    assert (
        await routing_repo.peek_sender_seq(
            conversation_id="conv-1",
            sender_user_id="user-remote",
        )
        == 6
    )


async def test_dm_message_first_inbound_does_not_disturb_other_senders_gaps(db, bus):
    """The bogus-gap sweep is scoped to (conv, sender). Other senders'
    legitimately-recorded gap rows in the same conversation survive."""
    routing_repo = SqliteDmRoutingRepo(db)
    inbound = FederationInboundService(
        bus=bus,
        conversation_repo=SqliteConversationRepo(db),
        space_post_repo=SqliteSpacePostRepo(db),
        space_repo=SqliteSpaceRepo(db),
        user_repo=SqliteUserRepo(db),
        dm_routing_repo=routing_repo,
    )
    await _seed_dm(db, "conv-1")
    # Two senders, both with rows in conversation_message_gaps.
    await routing_repo.insert_gaps(
        conversation_id="conv-1",
        sender_user_id="user-remote",
        expected_seqs=[1, 2],
    )
    await routing_repo.insert_gaps(
        conversation_id="conv-1",
        sender_user_id="user-bob",
        expected_seqs=[3],
    )

    # First inbound from alice triggers the sweep — only her rows go.
    await inbound._on_dm_message(
        _event(
            FederationEventType.DM_MESSAGE,
            {
                "conversation_id": "conv-1",
                "message_id": "m-3",
                "sender_user_id": "user-remote",
                "content": "hi",
                "sender_seq": 3,
            },
        ),
    )
    remaining = await routing_repo.list_open_gaps("conv-1")
    assert [(g["sender_user_id"], g["expected_seq"]) for g in remaining] == [
        ("user-bob", 3),
    ]


async def test_dm_message_deleted_soft_deletes(db, bus, inbound):
    await _seed_dm(db, "conv-1")
    await inbound._on_dm_message(
        _event(
            FederationEventType.DM_MESSAGE,
            {
                "conversation_id": "conv-1",
                "message_id": "m-1",
                "sender_user_id": "user-remote",
                "content": "hi",
            },
        )
    )
    await inbound._on_dm_deleted(
        _event(
            FederationEventType.DM_MESSAGE_DELETED,
            {"message_id": "m-1"},
        )
    )
    row = await db.fetchone(
        "SELECT deleted FROM conversation_messages WHERE id=?",
        ("m-1",),
    )
    assert row["deleted"] == 1


async def test_dm_message_deleted_tells_open_threads(db, bus, inbound):
    """An inbound DM delete publishes ``DmMessageDeleted`` (the
    ``dm.message_deleted`` frame and the bell clean-up ride it)."""

    seen: list = []

    async def _rec(event) -> None:
        seen.append(event)

    bus.subscribe(DmMessageDeleted, _rec)
    await _seed_dm(db, "conv-1")
    await inbound._on_dm_message(
        _event(
            FederationEventType.DM_MESSAGE,
            {
                "conversation_id": "conv-1",
                "message_id": "m-1",
                "sender_user_id": "user-remote",
                "content": "hi",
            },
        )
    )
    await inbound._on_dm_deleted(
        _event(FederationEventType.DM_MESSAGE_DELETED, {"message_id": "m-1"})
    )
    (event,) = seen
    assert (event.conversation_id, event.message_id) == ("conv-1", "m-1")
    assert event.actor_user_id == event.sender_user_id == "user-remote"
    assert event.origin_instance_id is not None


# ─── Space posts ─────────────────────────────────────────────────────────


async def test_space_post_created_persists(db, bus, inbound):
    # Seed the space row — the space_post_repo has no FK back to spaces so
    # a minimal insert suffices for the v1 schema.
    await db.enqueue(
        """INSERT INTO spaces(id, name, owner_instance_id, owner_username,
                              identity_public_key, space_type, join_mode)
           VALUES(?,?,?,?,?,?,?)""",
        (
            "sp-1",
            "Space 1",
            "peer-a",
            "owner",
            "aa" * 32,
            SpaceType.HOUSEHOLD.value,
            JoinMode.INVITE_ONLY.value,
        ),
    )
    captured: list[SpacePostCreated] = []
    bus.subscribe(SpacePostCreated, captured.append)

    await _seat(db, "sp-1", "user-remote")

    await inbound._on_space_post_created(
        _event(
            FederationEventType.SPACE_POST_CREATED,
            {
                "id": "post-1",
                "author": "user-remote",
                "type": "text",
                "content": "hello",
            },
            space_id="sp-1",
        )
    )
    row = await db.fetchone("SELECT id FROM space_posts WHERE id=?", ("post-1",))
    assert row is not None
    assert len(captured) == 1
    assert captured[0].post.id == "post-1"
    assert captured[0].space_id == "sp-1"
    # No public_relay in the payload ⇒ event carries None.
    assert captured[0].public_relay is None
    # No @-tokens ⇒ no mentions.
    assert captured[0].mentions == ()


async def _seed_mention_space(db, space_id):
    """Space hosted on peer-a with local member ``bob`` and a local
    household user ``dave`` who is NOT in the space."""
    await db.enqueue(_SEED_SPACE_SQL, _seed_space_args(space_id))
    for username in ("bob", "dave"):
        await db.enqueue(
            "INSERT INTO users(username, user_id, display_name) VALUES(?,?,?)",
            (username, f"u-{username}", username.title()),
        )
    await db.enqueue(
        "INSERT INTO space_members(space_id, user_id, role) VALUES(?,?,?)",
        (space_id, "u-bob", "member"),
    )
    await _seat(db, space_id, "user-remote")


async def test_inbound_space_post_resolves_mentions_against_members(db, bus, inbound):
    """The receiving household parses the decrypted content against its own
    member view: ``@bob`` (member) resolves, ``@dave`` (household user,
    not a member) never does."""
    await _seed_mention_space(db, "sp-m")
    captured: list[SpacePostCreated] = []
    bus.subscribe(SpacePostCreated, captured.append)
    await inbound._on_space_post_created(
        _event(
            FederationEventType.SPACE_POST_CREATED,
            {
                "id": "post-m",
                "author": "user-remote",
                "type": "text",
                "content": "hey @bob and @dave",
            },
            space_id="sp-m",
        )
    )
    assert [m.user_id for m in captured[0].mentions] == ["u-bob"]


async def test_inbound_space_comment_resolves_mentions(db, bus, inbound):
    await _seed_mention_space(db, "sp-mc")
    await SqliteSpacePostRepo(db).save(
        "sp-mc",
        Post(
            id="p-mc",
            author="user-remote",
            type=PostType.TEXT,
            created_at=datetime.now(UTC),
            content="post",
        ),
    )
    captured: list[CommentAdded] = []
    bus.subscribe(CommentAdded, captured.append)
    await inbound._on_space_comment_added(
        _event(
            FederationEventType.SPACE_COMMENT_CREATED,
            {
                "space_id": "sp-mc",
                "post_id": "p-mc",
                "comment_id": "c-mc",
                "author": "user-remote",
                "type": "text",
                "content": "@Bob agreed, @dave?",
            },
        )
    )
    assert [m.user_id for m in captured[0].mentions] == ["u-bob"]


_SEED_SPACE_SQL = """INSERT INTO spaces(id, name, owner_instance_id, owner_username,
                          identity_public_key, space_type, join_mode)
       VALUES(?,?,?,?,?,?,?)"""


async def _seat(db, space_id, user_id, instance_id="peer-a", role="member"):
    """Seat ``user_id`` on ``instance_id`` in ``space_id`` — the §24.11
    authorship rule binds a post / comment author to such a seat."""
    await db.enqueue(
        "INSERT OR IGNORE INTO space_remote_members(space_id, instance_id,"
        " user_id, role) VALUES(?,?,?,?)",
        (space_id, instance_id, user_id, role),
    )


def _seed_space_args(space_id):
    return (
        space_id,
        "Space",
        "peer-a",
        "owner",
        "aa" * 32,
        SpaceType.HOUSEHOLD.value,
        JoinMode.INVITE_ONLY.value,
    )


async def test_space_post_created_threads_public_relay(db, bus, inbound):
    """A public/global member broadcast carries the author household's
    pre-signed Phase-5a inner payload; inbound threads it verbatim onto
    the SpacePostCreated bus event (Phase 5a relay)."""
    await db.enqueue(_SEED_SPACE_SQL, _seed_space_args("sp-relay"))
    captured: list[SpacePostCreated] = []
    bus.subscribe(SpacePostCreated, captured.append)

    relay = {"signed": "inner-payload", "sig": "abc"}
    await _seat(db, "sp-relay", "user-remote")
    await inbound._on_space_post_created(
        _event(
            FederationEventType.SPACE_POST_CREATED,
            {
                "id": "post-relay",
                "author": "user-remote",
                "type": "text",
                "content": "hello",
                "public_relay": relay,
            },
            space_id="sp-relay",
        )
    )
    assert len(captured) == 1
    assert captured[0].public_relay == relay
    # public_relay must NOT leak into the persisted Post.
    assert not hasattr(captured[0].post, "public_relay")


async def test_space_post_created_no_public_relay_is_none(db, bus, inbound):
    await db.enqueue(_SEED_SPACE_SQL, _seed_space_args("sp-norelay"))
    captured: list[SpacePostCreated] = []
    bus.subscribe(SpacePostCreated, captured.append)

    await _seat(db, "sp-norelay", "user-remote")

    await inbound._on_space_post_created(
        _event(
            FederationEventType.SPACE_POST_CREATED,
            {
                "id": "post-norelay",
                "author": "user-remote",
                "type": "text",
                "content": "hello",
            },
            space_id="sp-norelay",
        )
    )
    assert len(captured) == 1
    assert captured[0].public_relay is None


async def test_space_post_created_non_dict_public_relay_coerced_to_none(
    db, bus, inbound
):
    await db.enqueue(_SEED_SPACE_SQL, _seed_space_args("sp-badrelay"))
    captured: list[SpacePostCreated] = []
    bus.subscribe(SpacePostCreated, captured.append)

    await _seat(db, "sp-badrelay", "user-remote")

    await inbound._on_space_post_created(
        _event(
            FederationEventType.SPACE_POST_CREATED,
            {
                "id": "post-badrelay",
                "author": "user-remote",
                "type": "text",
                "content": "hello",
                "public_relay": "not-a-dict",
            },
            space_id="sp-badrelay",
        )
    )
    assert len(captured) == 1
    assert captured[0].public_relay is None


async def test_space_post_created_carries_location(db, bus, inbound):
    """Location posts ride on SPACE_POST_CREATED with a `location` block
    in the payload. Inbound decodes it into a LocationData."""
    await db.enqueue(
        """INSERT INTO spaces(id, name, owner_instance_id, owner_username,
                              identity_public_key, space_type, join_mode)
           VALUES(?,?,?,?,?,?,?)""",
        (
            "sp-loc",
            "Space",
            "peer-a",
            "owner",
            "aa" * 32,
            SpaceType.HOUSEHOLD.value,
            JoinMode.INVITE_ONLY.value,
        ),
    )
    captured: list[SpacePostCreated] = []
    bus.subscribe(SpacePostCreated, captured.append)

    await _seat(db, "sp-loc", "user-remote")

    await inbound._on_space_post_created(
        _event(
            FederationEventType.SPACE_POST_CREATED,
            {
                "id": "post-loc",
                "author": "user-remote",
                "type": "location",
                "content": "Sunset",
                "location": {"lat": 52.5200, "lon": 4.0600, "label": "Marina"},
            },
            space_id="sp-loc",
        )
    )
    assert captured and captured[0].post.location is not None
    loc = captured[0].post.location
    assert loc.lat == 52.5200
    assert loc.lon == 4.0600
    assert loc.label == "Marina"


async def test_space_post_created_truncates_full_precision_gps(db, bus, inbound):
    """§25 / CLAUDE.md GPS rule: a peer can put full precision on the
    wire, but the receiver MUST truncate to 4 decimal places before
    persisting / publishing — same invariant as outbound posts. The
    persisted Post.location lat/lon should match
    ``round(raw, 4)`` exactly."""
    await db.enqueue(
        """INSERT INTO spaces(id, name, owner_instance_id, owner_username,
                              identity_public_key, space_type, join_mode)
           VALUES(?,?,?,?,?,?,?)""",
        (
            "sp-trunc",
            "Space",
            "peer-a",
            "owner",
            "aa" * 32,
            SpaceType.HOUSEHOLD.value,
            JoinMode.INVITE_ONLY.value,
        ),
    )
    captured: list[SpacePostCreated] = []
    bus.subscribe(SpacePostCreated, captured.append)

    await _seat(db, "sp-trunc", "user-remote")

    await inbound._on_space_post_created(
        _event(
            FederationEventType.SPACE_POST_CREATED,
            {
                "id": "post-trunc",
                "author": "user-remote",
                "type": "location",
                "location": {
                    "lat": 52.523456789,
                    "lon": 4.067123456,
                    "label": "Park",
                },
            },
            space_id="sp-trunc",
        )
    )
    assert captured and captured[0].post.location is not None
    loc = captured[0].post.location
    assert loc.lat == 52.5235
    assert loc.lon == 4.0671
    # Defence in depth: re-rounding the persisted value MUST be a no-op
    # (i.e. no extra decimals snuck through).
    assert round(loc.lat, 4) == loc.lat
    assert round(loc.lon, 4) == loc.lon


async def test_space_post_created_drops_malformed_location(db, bus, inbound):
    """A peer that sends a non-numeric lat shouldn't break the post —
    the location is silently dropped, the rest is preserved."""
    await db.enqueue(
        """INSERT INTO spaces(id, name, owner_instance_id, owner_username,
                              identity_public_key, space_type, join_mode)
           VALUES(?,?,?,?,?,?,?)""",
        (
            "sp-loc-bad",
            "Space",
            "peer-a",
            "owner",
            "aa" * 32,
            SpaceType.HOUSEHOLD.value,
            JoinMode.INVITE_ONLY.value,
        ),
    )
    captured: list[SpacePostCreated] = []
    bus.subscribe(SpacePostCreated, captured.append)

    await _seat(db, "sp-loc-bad", "user-remote")

    await inbound._on_space_post_created(
        _event(
            FederationEventType.SPACE_POST_CREATED,
            {
                "id": "post-loc-bad",
                "author": "user-remote",
                "type": "location",
                "location": {"lat": "not-a-number", "lon": 4.0600},
            },
            space_id="sp-loc-bad",
        )
    )
    assert captured
    assert captured[0].post.location is None


# ─── User status ─────────────────────────────────────────────────────────


async def test_user_status_updated_publishes_bus_event(db, bus, inbound):
    await _seed_dm_people(db, "u-1")
    captured: list[UserStatusChanged] = []
    bus.subscribe(UserStatusChanged, captured.append)

    await inbound._on_user_status_updated(
        _event(
            FederationEventType.USER_STATUS_UPDATED,
            {"user_id": "u-1", "emoji": "🌴", "text": "On leave"},
        )
    )
    assert len(captured) == 1
    assert captured[0].user_id == "u-1"
    assert captured[0].status is not None
    assert captured[0].status.emoji == "🌴"
    # Cached on the remote_users row so GET /api/friends shows it later.
    row = await db.fetchone("SELECT status_json FROM remote_users WHERE user_id='u-1'")
    assert UserStatus.from_json(row["status_json"]) == UserStatus(
        emoji="🌴", text="On leave"
    )


async def test_user_status_cleared_publishes_none(db, bus, inbound):
    await _seed_dm_people(db, "u-1")
    captured: list[UserStatusChanged] = []
    bus.subscribe(UserStatusChanged, captured.append)

    await db.enqueue(
        "UPDATE remote_users SET status_json=? WHERE user_id='u-1'",
        (UserStatus(text="old").to_json(),),
    )
    await inbound._on_user_status_updated(
        _event(
            FederationEventType.USER_STATUS_UPDATED,
            {"user_id": "u-1", "status_cleared": True},
        )
    )
    assert captured[0].status is None
    row = await db.fetchone("SELECT status_json FROM remote_users WHERE user_id='u-1'")
    assert row["status_json"] is None


@pytest.mark.parametrize(
    "payload",
    [
        {"text": "x" * 500},
        {"text": "multi\nline"},
        {"emoji": "not an emoji"},
    ],
)
async def test_user_status_invalid_is_refused(db, bus, inbound, payload):
    """A peer's status gets the same caps as a local ``PATCH /api/me``."""
    await _seed_dm_people(db, "u-1")
    captured: list[UserStatusChanged] = []
    bus.subscribe(UserStatusChanged, captured.append)
    await inbound._on_user_status_updated(
        _event(
            FederationEventType.USER_STATUS_UPDATED,
            {"user_id": "u-1", **payload},
        )
    )
    assert captured == []


# ─── Remote users ────────────────────────────────────────────────────────


async def test_dm_reaction_add_and_remove(db, bus, inbound):
    """DM_MESSAGE_REACTION handles both action=add and action=remove."""
    await _seed_dm(db, "conv-1")
    await inbound._on_dm_message(
        _event(
            FederationEventType.DM_MESSAGE,
            {
                "conversation_id": "conv-1",
                "message_id": "m-1",
                "sender_user_id": "user-remote",
                "content": "hi",
            },
        )
    )
    await inbound._on_dm_reaction(
        _event(
            FederationEventType.DM_MESSAGE_REACTION,
            {
                "message_id": "m-1",
                "user_id": "user-remote",
                "emoji": "👍",
                "action": "add",
            },
        )
    )
    rows = await db.fetchall(
        "SELECT emoji FROM message_reactions WHERE message_id=?",
        ("m-1",),
    )
    assert [r["emoji"] for r in rows] == ["👍"]

    await inbound._on_dm_reaction(
        _event(
            FederationEventType.DM_MESSAGE_REACTION,
            {
                "message_id": "m-1",
                "user_id": "user-remote",
                "emoji": "👍",
                "action": "remove",
            },
        )
    )
    rows = await db.fetchall(
        "SELECT emoji FROM message_reactions WHERE message_id=?",
        ("m-1",),
    )
    assert rows == []


async def test_space_post_updated_edits_content(db, bus, inbound):
    # Seed space + post
    await db.enqueue(
        """INSERT INTO spaces(id, name, owner_instance_id, owner_username,
                              identity_public_key, space_type, join_mode)
           VALUES(?,?,?,?,?,?,?)""",
        (
            "sp-1",
            "Space 1",
            "peer-a",
            "owner",
            "aa" * 32,
            SpaceType.HOUSEHOLD.value,
            JoinMode.INVITE_ONLY.value,
        ),
    )
    repo = SqliteSpacePostRepo(db)
    now = datetime.now(UTC)
    await repo.save(
        "sp-1",
        Post(
            id="p-1",
            author="u",
            type=PostType.TEXT,
            created_at=now,
            content="old content",
        ),
    )

    await inbound._on_space_post_updated(
        _event(
            FederationEventType.SPACE_POST_UPDATED,
            {"id": "p-1", "content": "new content"},
            space_id="sp-1",
        )
    )
    row = await db.fetchone("SELECT content FROM space_posts WHERE id=?", ("p-1",))
    assert row["content"] == "new content"


async def test_space_post_deleted_soft_deletes_and_publishes(db, bus, inbound):
    await db.enqueue(
        """INSERT INTO spaces(id, name, owner_instance_id, owner_username,
                              identity_public_key, space_type, join_mode)
           VALUES(?,?,?,?,?,?,?)""",
        (
            "sp-1",
            "Space 1",
            "peer-a",
            "owner",
            "aa" * 32,
            SpaceType.HOUSEHOLD.value,
            JoinMode.INVITE_ONLY.value,
        ),
    )
    repo = SqliteSpacePostRepo(db)
    await repo.save(
        "sp-1",
        Post(
            id="p-1",
            author="u",
            type=PostType.TEXT,
            created_at=datetime.now(UTC),
            content="x",
        ),
    )
    captured: list[PostDeleted] = []
    bus.subscribe(PostDeleted, captured.append)

    await inbound._on_space_post_deleted(
        _event(
            FederationEventType.SPACE_POST_DELETED,
            {"post_id": "p-1", "moderated_by": "admin-a"},
            space_id="sp-1",
        )
    )
    row = await db.fetchone("SELECT content FROM space_posts WHERE id=?", ("p-1",))
    assert row["content"] is None
    assert len(captured) == 1


async def _seed_role_space(db, *, owner="peer-a"):
    await db.enqueue(
        """INSERT INTO spaces(id, name, owner_instance_id, owner_username,
                              identity_public_key, space_type, join_mode)
           VALUES(?,?,?,?,?,?,?)""",
        (
            "sp-role",
            "Space",
            owner,
            "owner",
            "aa" * 32,
            SpaceType.HOUSEHOLD.value,
            JoinMode.INVITE_ONLY.value,
        ),
    )
    await SqliteSpaceRepo(db).save_member(
        SpaceMember(
            space_id="sp-role",
            user_id="u-1",
            role="member",
            joined_at="2026-01-01T00:00:00+00:00",
        )
    )


async def test_space_member_role_changed_promotes_local_member(db, bus, inbound):
    """A host promotion is applied to the local space_members role so admin
    guards + the SPA see it (regression: the event used to be unhandled)."""
    await _seed_role_space(db)
    captured: list = []

    async def _cap(e):
        captured.append(e)

    bus.subscribe(SpaceConfigChanged, _cap)
    await inbound._on_space_member_role_changed(
        _event(
            FederationEventType.SPACE_MEMBER_ROLE_CHANGED,
            {"user_id": "u-1", "role": "admin"},
            space_id="sp-role",
            from_instance="peer-a",  # the owner/host
        )
    )
    row = await db.fetchone(
        "SELECT role FROM space_members WHERE space_id=? AND user_id=?",
        ("sp-role", "u-1"),
    )
    assert row["role"] == "admin"
    # Publishes a local config-changed so connected tabs refresh.
    assert len(captured) == 1


@pytest.mark.parametrize("role", ["moderator", "member", "admin"])
async def test_space_member_role_changed_applies_every_assignable_role(
    db, inbound, role
):
    """v_41 — the receiver accepts {admin, moderator, member}."""
    await _seed_role_space(db)
    await inbound._on_space_member_role_changed(
        _event(
            FederationEventType.SPACE_MEMBER_ROLE_CHANGED,
            {"user_id": "u-1", "role": role},
            space_id="sp-role",
            from_instance="peer-a",
        )
    )
    row = await db.fetchone(
        "SELECT role FROM space_members WHERE space_id=? AND user_id=?",
        ("sp-role", "u-1"),
    )
    assert row["role"] == role


async def test_space_member_role_changed_names_a_moderator_change(db, bus, inbound):
    await _seed_role_space(db)
    captured: list = []

    async def _cap(e):
        captured.append(e)

    bus.subscribe(SpaceConfigChanged, _cap)
    await inbound._on_space_member_role_changed(
        _event(
            FederationEventType.SPACE_MEMBER_ROLE_CHANGED,
            {"user_id": "u-1", "role": "moderator"},
            space_id="sp-role",
            from_instance="peer-a",
        )
    )
    assert [e.event_type for e in captured] == ["role_changed"]


@pytest.mark.parametrize("role", ["owner", "subscriber", "overlord", ""])
async def test_space_member_role_changed_drops_unassignable_roles(db, inbound, role):
    await _seed_role_space(db)
    await inbound._on_space_member_role_changed(
        _event(
            FederationEventType.SPACE_MEMBER_ROLE_CHANGED,
            {"user_id": "u-1", "role": role},
            space_id="sp-role",
            from_instance="peer-a",
        )
    )
    row = await db.fetchone(
        "SELECT role FROM space_members WHERE space_id=? AND user_id=?",
        ("sp-role", "u-1"),
    )
    assert row["role"] == "member"


async def test_space_member_role_changed_rejects_non_host(db, inbound):
    """Roles are host-authoritative — a role change from anyone other than
    the owning instance is dropped (no privilege spoofing)."""
    await _seed_role_space(db, owner="peer-a")
    await inbound._on_space_member_role_changed(
        _event(
            FederationEventType.SPACE_MEMBER_ROLE_CHANGED,
            {"user_id": "u-1", "role": "admin"},
            space_id="sp-role",
            from_instance="peer-b",  # NOT the owner
        )
    )
    row = await db.fetchone(
        "SELECT role FROM space_members WHERE space_id=? AND user_id=?",
        ("sp-role", "u-1"),
    )
    assert row["role"] == "member"  # unchanged


async def test_attach_registers_handlers_on_federation_service(db, bus):
    """attach_to wires the expected event types into the dispatcher."""
    registry = MagicMock()
    fake_federation = MagicMock()
    fake_federation._event_registry = registry

    service = FederationInboundService(
        bus=bus,
        conversation_repo=None,  # type: ignore[arg-type]
        space_post_repo=None,  # type: ignore[arg-type]
        space_repo=None,  # type: ignore[arg-type]
        user_repo=None,  # type: ignore[arg-type]
    )
    service.attach_to(fake_federation)

    registered_types = {call.args[0] for call in registry.register.call_args_list}
    assert FederationEventType.DM_MESSAGE in registered_types
    assert FederationEventType.DM_MESSAGE_DELETED in registered_types
    assert FederationEventType.DM_MESSAGE_REACTION in registered_types
    assert FederationEventType.SPACE_POST_CREATED in registered_types
    assert FederationEventType.SPACE_POST_UPDATED in registered_types
    assert FederationEventType.SPACE_POST_DELETED in registered_types
    assert FederationEventType.SPACE_COMMENT_CREATED in registered_types
    assert FederationEventType.SPACE_COMMENT_DELETED in registered_types
    # v_23: SPACE_MEMBER_JOINED / SPACE_MEMBER_LEFT are intentionally NOT
    # registered here — the authority-verifying gossip handler in
    # PrivateSpaceInviteHandler is their sole handler (unsigned roster
    # mutations must never apply).
    assert FederationEventType.SPACE_MEMBER_JOINED not in registered_types
    assert FederationEventType.SPACE_MEMBER_LEFT not in registered_types
    assert FederationEventType.USERS_SYNC in registered_types
    assert FederationEventType.USER_UPDATED in registered_types
    assert FederationEventType.USER_REMOVED in registered_types
    assert FederationEventType.USER_STATUS_UPDATED in registered_types


async def test_dm_missing_conversation_is_noop(inbound):
    """Missing fields should silently drop rather than crash."""
    await inbound._on_dm_message(
        _event(
            FederationEventType.DM_MESSAGE,
            {},
        )
    )
    await inbound._on_dm_deleted(
        _event(
            FederationEventType.DM_MESSAGE_DELETED,
            {},
        )
    )
    await inbound._on_dm_reaction(
        _event(
            FederationEventType.DM_MESSAGE_REACTION,
            {},
        )
    )


async def test_user_removed_without_existing_remote_is_noop(inbound):
    """USER_REMOVED for an unknown user does not raise."""
    await inbound._on_user_removed(
        _event(
            FederationEventType.USER_REMOVED,
            {"user_id": "never-seen"},
        )
    )


async def test_user_removed_cascades_to_moments_highlights_and_dms(db, bus):
    """USER_REMOVED purges every moment, highlight, and conversation
    the deprovisioned user is involved in. Matches the "hide = remove"
    semantic the SPA copy promises in ConnectionDetail."""
    from datetime import timedelta

    from socialhome.domain.conversation import (
        Conversation,
        ConversationMessage,
        ConversationType,
    )
    from socialhome.domain.highlight import Highlight, HighlightFrame
    from socialhome.domain.moment import Moment
    from socialhome.repositories.highlight_repo import SqliteHighlightRepo
    from socialhome.repositories.moment_repo import SqliteMomentRepo

    moment_repo = SqliteMomentRepo(db)
    highlight_repo = SqliteHighlightRepo(db)
    conv_repo = SqliteConversationRepo(db)

    inbound = FederationInboundService(
        bus=bus,
        conversation_repo=conv_repo,
        space_post_repo=SqliteSpacePostRepo(db),
        space_repo=SqliteSpaceRepo(db),
        user_repo=SqliteUserRepo(db),
        highlight_repo=highlight_repo,
        moment_repo=moment_repo,
    )

    hidden_uid = "u-hidden"
    await _seed_dm_people(db, hidden_uid)
    other_uid = "u-other"
    now = datetime.now(UTC)

    # Seed: a moment from the hidden user and one from someone else.
    await moment_repo.save(
        Moment(
            id="m-hidden",
            author_user_id=hidden_uid,
            content="hidden-author moment",
            media_url=None,
            media_type=None,
            duration_ms=None,
            parent_moment_id=None,
            origin_instance_id="peer-a",
            created_at=now.isoformat(),
            expires_at=(now + timedelta(days=1)).isoformat(),
            is_public=False,
            received_via="household",
        )
    )
    await moment_repo.save(
        Moment(
            id="m-other",
            author_user_id=other_uid,
            content="other moment",
            media_url=None,
            media_type=None,
            duration_ms=None,
            parent_moment_id=None,
            origin_instance_id="peer-a",
            created_at=now.isoformat(),
            expires_at=(now + timedelta(days=1)).isoformat(),
            is_public=False,
            received_via="household",
        )
    )

    # Seed: a highlight from the hidden user + one frame.
    from socialhome.domain.highlight import (
        HighlightAudience,
        HighlightFrameType,
    )

    await highlight_repo.save_highlight(
        Highlight(
            id="h-hidden",
            author_user_id=hidden_uid,
            highlight_date=now.date().isoformat(),
            audience_kind=HighlightAudience.ALL_PAIRED,
            audience=(),
            created_at=now.isoformat(),
            expires_at=(now + timedelta(days=1)).isoformat(),
        )
    )
    await highlight_repo.save_frame(
        HighlightFrame(
            id="f-hidden",
            highlight_id="h-hidden",
            sequence=0,
            frame_type=HighlightFrameType.IMAGE,
            media_url="https://example.invalid/h.jpg",
            caption_text="hidden",
            caption_emoji=None,
            duration_ms=None,
            created_at=now.isoformat(),
        )
    )

    # Seed: a conversation with a message from the hidden user. Plus
    # a second conversation untouched by the hidden user to confirm
    # we don't over-purge.
    await conv_repo.create(
        Conversation(
            id="conv-touched",
            type=ConversationType.DM,
            created_at=now,
        )
    )
    await conv_repo.save_message(
        ConversationMessage(
            id="msg-1",
            conversation_id="conv-touched",
            sender_user_id=hidden_uid,
            content="hi from hidden",
            created_at=now,
        )
    )
    await conv_repo.create(
        Conversation(
            id="conv-clean",
            type=ConversationType.DM,
            created_at=now,
        )
    )
    await conv_repo.save_message(
        ConversationMessage(
            id="msg-2",
            conversation_id="conv-clean",
            sender_user_id=other_uid,
            content="hi from other",
            created_at=now,
        )
    )

    # Fire USER_REMOVED for the hidden user.
    await inbound._on_user_removed(
        _event(
            FederationEventType.USER_REMOVED,
            {"user_id": hidden_uid},
        )
    )

    # Hidden user's moment is gone; other user's moment survives.
    assert await moment_repo.get("m-hidden") is None
    assert await moment_repo.get("m-other") is not None

    # Hidden user's highlight is gone.
    assert await highlight_repo.get_highlight("h-hidden") is None

    # Conversation touched by the hidden user is hard-deleted; the
    # clean one survives.
    assert await conv_repo.get("conv-touched") is None
    assert await conv_repo.get("conv-clean") is not None


async def test_space_comment_created_persists_and_publishes(db, bus, inbound):
    await db.enqueue(
        """INSERT INTO spaces(id, name, owner_instance_id, owner_username,
                              identity_public_key, space_type, join_mode)
           VALUES(?,?,?,?,?,?,?)""",
        (
            "sp-1",
            "Space 1",
            "peer-a",
            "owner",
            "aa" * 32,
            SpaceType.HOUSEHOLD.value,
            JoinMode.INVITE_ONLY.value,
        ),
    )
    repo = SqliteSpacePostRepo(db)
    await repo.save(
        "sp-1",
        Post(
            id="p-1",
            author="u",
            type=PostType.TEXT,
            created_at=datetime.now(UTC),
            content="post",
        ),
    )
    captured: list[CommentAdded] = []
    bus.subscribe(CommentAdded, captured.append)

    await _seat(db, "sp-1", "u-r")

    await inbound._on_space_comment_added(
        _event(
            FederationEventType.SPACE_COMMENT_CREATED,
            {
                "space_id": "sp-1",
                "post_id": "p-1",
                "comment_id": "c-1",
                "author": "u-r",
                "type": "text",
                "content": "nice",
            },
        )
    )
    row = await db.fetchone(
        "SELECT content FROM space_post_comments WHERE id=?",
        ("c-1",),
    )
    assert row["content"] == "nice"
    assert len(captured) == 1


async def test_a_space_comment_already_held_is_not_applied_twice(db, bus, inbound):
    """v_49: the member relay usually delivers a comment before its
    federated copy (or leaves a tombstone for a delete that overtook it).
    The federated create of a held id is a no-op — never an insert error,
    never a second count, never a resurrection."""
    await db.enqueue(
        """INSERT INTO spaces(id, name, owner_instance_id, owner_username,
                              identity_public_key, space_type, join_mode)
           VALUES(?,?,?,?,?,?,?)""",
        (
            "sp-1",
            "Space 1",
            "peer-a",
            "owner",
            "aa" * 32,
            SpaceType.HOUSEHOLD.value,
            JoinMode.INVITE_ONLY.value,
        ),
    )
    repo = SqliteSpacePostRepo(db)
    await repo.save(
        "sp-1",
        Post(
            id="p-1",
            author="u",
            type=PostType.TEXT,
            created_at=datetime.now(UTC),
            content="post",
        ),
    )
    await repo.add_comment(
        Comment(
            id="c-1",
            post_id="p-1",
            author="u-r",
            type=CommentType.TEXT,
            created_at=datetime.now(UTC),
            deleted=True,
        ),
        space_id="sp-1",
    )
    captured: list[CommentAdded] = []
    bus.subscribe(CommentAdded, captured.append)
    await _seat(db, "sp-1", "u-r")
    await inbound._on_space_comment_added(
        _event(
            FederationEventType.SPACE_COMMENT_CREATED,
            {
                "space_id": "sp-1",
                "post_id": "p-1",
                "comment_id": "c-1",
                "author": "u-r",
                "type": "text",
                "content": "back from the dead",
            },
        )
    )
    held = await repo.get_comment("c-1")
    assert held.deleted and held.content is None
    assert captured == []
    assert (await repo.get("p-1"))[1].comment_count == 0


async def test_space_report_inbound_persists_remote_report(db, bus):
    """Inbound SPACE_REPORT calls through to ReportService, landing a row
    with ``reporter_instance_id = event.from_instance``.
    """
    from socialhome.repositories.report_repo import SqliteReportRepo
    from socialhome.services.report_service import ReportService

    report_repo = SqliteReportRepo(db)
    report_service = ReportService(
        report_repo=report_repo,
        user_repo=SqliteUserRepo(db),
        bus=bus,
    )
    svc = FederationInboundService(
        bus=bus,
        conversation_repo=SqliteConversationRepo(db),
        space_post_repo=SqliteSpacePostRepo(db),
        space_repo=SqliteSpaceRepo(db),
        user_repo=SqliteUserRepo(db),
        report_service=report_service,
    )
    # The reporter is a user of the sending household (bound to it).
    await db.enqueue(
        "INSERT INTO remote_instances(id, display_name, remote_identity_pk,"
        " key_self_to_remote, key_remote_to_self, remote_inbox_url,"
        " local_inbox_id, status, source) VALUES(?,?,?,?,?,?,?,?,?)",
        (
            "peer-a",
            "Peer",
            "ab" * 32,
            "00",
            "00",
            "https://p/x",
            "p",
            "confirmed",
            "manual",
        ),
    )
    await db.enqueue(
        "INSERT INTO remote_users(user_id, instance_id, remote_username, display_name)"
        " VALUES(?,?,?,?)",
        ("u-remote", "peer-a", "u", "U"),
    )
    await svc._on_space_report(
        _event(
            FederationEventType.SPACE_REPORT,
            {
                "target_type": "moment",
                "target_id": "m-remote",
                "category": "spam",
                "notes": "looks sketchy",
                "reporter_user_id": "u-remote",
            },
            from_instance="peer-a",
        )
    )
    rows = await db.fetchall(
        "SELECT reporter_user_id, reporter_instance_id, category FROM content_reports",
    )
    assert len(rows) == 1
    assert rows[0]["reporter_user_id"] == "u-remote"
    assert rows[0]["reporter_instance_id"] == "peer-a"
    assert rows[0]["category"] == "spam"


async def test_space_report_inbound_noop_without_report_service(db, bus):
    """If ReportService isn't attached, the handler logs + returns cleanly."""
    svc = FederationInboundService(
        bus=bus,
        conversation_repo=SqliteConversationRepo(db),
        space_post_repo=SqliteSpacePostRepo(db),
        space_repo=SqliteSpaceRepo(db),
        user_repo=SqliteUserRepo(db),
        report_service=None,
    )
    await svc._on_space_report(
        _event(
            FederationEventType.SPACE_REPORT,
            {
                "target_type": "post",
                "target_id": "p",
                "category": "spam",
                "reporter_user_id": "u",
            },
        )
    )
    rows = await db.fetchall("SELECT 1 FROM content_reports")
    assert rows == []


async def test_users_sync_upserts_remote_users(db, inbound):
    # remote_users has FK to remote_instances — seed the peer row first.
    await db.enqueue(
        """INSERT INTO remote_instances(
               id, display_name, remote_identity_pk,
               key_self_to_remote, key_remote_to_self,
               remote_inbox_url, local_inbox_id,
               status, source, created_at)
           VALUES(?,?,?,?,?,?,?,?,?,?)""",
        (
            "peer-a",
            "Peer A",
            "aa" * 32,
            "enc",
            "enc",
            "https://peer/wh",
            "wh-peer-a",
            "confirmed",
            "manual",
            "2026-01-01T00:00:00+00:00",
        ),
    )
    inbound._federation_service = _BindingFakeFederation({"peer-a": _PK_AA})
    r1, r2 = derive_user_id(_PK_AA, "alice"), derive_user_id(_PK_AA, "bob")
    await inbound._on_users_sync(
        _event(
            FederationEventType.USERS_SYNC,
            {
                "users": [
                    {"user_id": r1, "username": "alice", "display_name": "Alice"},
                    {"user_id": r2, "username": "bob", "display_name": "Bob"},
                ]
            },
            from_instance="peer-a",
        )
    )
    rows = await db.fetchall(
        "SELECT user_id, instance_id, remote_username FROM remote_users"
        " ORDER BY remote_username",
    )
    assert [r["user_id"] for r in rows] == [r1, r2]
    assert rows[0]["instance_id"] == "peer-a"
    assert rows[0]["remote_username"] == "alice"


async def test_users_sync_one_bad_user_does_not_drop_the_rest(
    db, inbound, caplog, monkeypatch
):
    """One failing user must not abort the tail of the envelope.

    The loop had no per-user guard, so a single raise (e.g. the UNIQUE
    ``(instance_id, remote_username)`` collision a peer's repaired user_id
    used to provoke — migration 0049) skipped every remaining user AND was
    swallowed by the dispatcher: silent, recurring data loss.
    """
    import logging

    await db.enqueue(
        """INSERT INTO remote_instances(
               id, display_name, remote_identity_pk,
               key_self_to_remote, key_remote_to_self,
               remote_inbox_url, local_inbox_id,
               status, source, created_at)
           VALUES(?,?,?,?,?,?,?,?,?,?)""",
        (
            "peer-a",
            "Peer A",
            "aa" * 32,
            "enc",
            "enc",
            "https://peer/wh",
            "wh-peer-a",
            "confirmed",
            "manual",
            "2026-01-01T00:00:00+00:00",
        ),
    )
    real = type(inbound)._upsert_remote_user

    async def flaky(self, instance_id, payload, **kw):
        if payload.get("username") == "bob":
            raise RuntimeError("boom")
        await real(self, instance_id, payload, **kw)

    monkeypatch.setattr(type(inbound), "_upsert_remote_user", flaky)
    inbound._federation_service = _BindingFakeFederation({"peer-a": _PK_AA})
    ids = {n: derive_user_id(_PK_AA, n) for n in ("alice", "bob", "carol")}
    with caplog.at_level(logging.WARNING):
        await inbound._on_users_sync(
            _event(
                FederationEventType.USERS_SYNC,
                {"users": [{"user_id": ids[n], "username": n} for n in ids]},
                from_instance="peer-a",
            )
        )

    rows = await db.fetchall(
        "SELECT remote_username FROM remote_users ORDER BY remote_username"
    )
    assert [r["remote_username"] for r in rows] == ["alice", "carol"]
    assert any("boom" in r.getMessage() for r in caplog.records)


async def _seed_sync_peer(db, peer_id: str) -> None:
    await db.enqueue(
        """INSERT INTO remote_instances(
               id, display_name, remote_identity_pk,
               key_self_to_remote, key_remote_to_self,
               remote_inbox_url, local_inbox_id,
               status, source, created_at)
           VALUES(?,?,?,?,?,?,?,?,?,?)""",
        (
            peer_id,
            peer_id,
            "aa" * 32,
            "enc",
            "enc",
            f"https://{peer_id}/wh",
            f"wh-{peer_id}",
            "confirmed",
            "manual",
            "2026-01-01T00:00:00+00:00",
        ),
    )


async def _seed_remote(
    db,
    user_id: str,
    instance_id: str,
    username: str,
    synced_at: str = "2026-01-01 00:00:00",
) -> None:
    await db.enqueue(
        "INSERT INTO remote_users(user_id, instance_id, remote_username,"
        " display_name, synced_at) VALUES(?,?,?,?,?)",
        (user_id, instance_id, username, username.title(), synced_at),
    )


async def _deprovisioned(db) -> dict[str, bool]:
    rows = await db.fetchall("SELECT user_id, deprovisioned_at FROM remote_users")
    return {r["user_id"]: r["deprovisioned_at"] is not None for r in rows}


async def _sync(inbound, users: list[str], **extra) -> None:
    await inbound._on_users_sync(
        _event(
            FederationEventType.USERS_SYNC,
            {
                "users": [
                    {"user_id": derive_user_id(_PK_AA, n), "username": n} for n in users
                ],
                **extra,
            },
            from_instance="peer-a",
        )
    )


async def test_complete_users_sync_removes_a_member_it_no_longer_names(db, inbound):
    """A ``USER_REMOVED`` missed while away heals on the next snapshot — for
    the sender's own people only, never another household's."""
    await _seed_sync_peer(db, "peer-a")
    await _seed_sync_peer(db, "peer-b")
    inbound._federation_service = _BindingFakeFederation({"peer-a": _PK_AA})
    gone = derive_user_id(_PK_AA, "sam")
    await _seed_remote(db, gone, "peer-a", "sam")
    await _seed_remote(db, "u-other", "peer-b", "olga")

    await _sync(inbound, ["alice"], complete=True, as_of=_now())

    state = await _deprovisioned(db)
    assert state[gone] is True
    assert state[derive_user_id(_PK_AA, "alice")] is False
    assert state["u-other"] is False


async def test_users_sync_without_complete_removes_nobody(db, inbound):
    """An older sender's snapshot carries no marker: never authoritative."""
    await _seed_sync_peer(db, "peer-a")
    inbound._federation_service = _BindingFakeFederation({"peer-a": _PK_AA})
    sam = derive_user_id(_PK_AA, "sam")
    await _seed_remote(db, sam, "peer-a", "sam")

    await _sync(inbound, ["alice"])
    await _sync(inbound, ["alice"], complete="yes", as_of=_now())
    await _sync(inbound, ["alice"], complete=True)  # no as_of
    await _sync(inbound, ["alice"], complete=True, as_of="not a time")

    assert (await _deprovisioned(db))[sam] is False


def _now(delta_s: float = 0) -> str:
    return (datetime.now(UTC) + timedelta(seconds=delta_s)).isoformat()


async def test_a_queued_snapshot_never_undoes_a_newer_user_updated(db, inbound):
    """A snapshot that waited in a queue while a member was created (or
    reactivated, or shown again) must not remove them: a row written from
    an envelope the sender sent after the snapshot's ``as_of`` is kept.
    ``synced_at`` holds that envelope's timestamp (the sender's clock, the
    same clock as ``as_of``)."""
    await _seed_sync_peer(db, "peer-a")
    inbound._federation_service = _BindingFakeFederation({"peer-a": _PK_AA})
    newer = derive_user_id(_PK_AA, "kid")
    await _seed_remote(db, newer, "peer-a", "kid", synced_at=_now(-30))
    older = derive_user_id(_PK_AA, "tim")
    await _seed_remote(db, older, "peer-a", "tim", synced_at=_now(-90))

    await _sync(inbound, ["alice"], complete=True, as_of=_now(-60))

    state = await _deprovisioned(db)
    assert state[newer] is False
    assert state[older] is True


async def test_synced_at_is_the_senders_envelope_time(db, inbound):
    await _seed_sync_peer(db, "peer-a")
    inbound._federation_service = _BindingFakeFederation({"peer-a": _PK_AA})
    event = _event(
        FederationEventType.USER_UPDATED,
        {"user_id": derive_user_id(_PK_AA, "kid"), "username": "kid"},
        from_instance="peer-a",
    )
    await inbound._on_user_updated(event)
    row = await db.fetchone("SELECT synced_at FROM remote_users")
    assert row["synced_at"] == event.timestamp


async def test_complete_users_sync_leaves_a_member_who_moved_out(db, inbound):
    """A moved-out member's old row is a forwarding pointer, not a member."""
    await _seed_sync_peer(db, "peer-a")
    inbound._federation_service = _BindingFakeFederation({"peer-a": _PK_AA})
    moved = derive_user_id(_PK_AA, "max")
    await _seed_remote(db, moved, "peer-a", "max")
    await db.enqueue(
        "UPDATE remote_users SET moved_to_user_id='u-new', moved_to_instance_id="
        "'peer-z', move_issued_at='2026-01-01T00:00:00+00:00', move_link='{}'"
        " WHERE user_id=?",
        (moved,),
    )

    await _sync(inbound, ["alice"], complete=True, as_of=_now())

    assert (await _deprovisioned(db))[moved] is False


# ─── USERS_SYNC — per-user identity binding (proto v_25) ──────────


#: The pinned identity key the ``"aa" * 32`` peer rows above carry.
_PK_AA = bytes.fromhex("aa" * 32)
_PK_AB = bytes.fromhex("ab" * 32)


class _BindingFakeFederation:
    """Minimal federation stub exposing the sender's pinned identity key."""

    def __init__(self, keys: dict[str, bytes]):
        self._keys = keys
        self._event_registry = MagicMock()
        self.own_instance_id = "self"

    async def peer_identity_public_key(self, instance_id: str):
        return self._keys.get(instance_id)


async def _seed_peer(db, instance_id: str, identity_pk_hex: str) -> None:
    await db.enqueue(
        """INSERT INTO remote_instances(
               id, display_name, remote_identity_pk,
               key_self_to_remote, key_remote_to_self,
               remote_inbox_url, local_inbox_id,
               status, source, created_at)
           VALUES(?,?,?,?,?,?,?,?,?,?)""",
        (
            instance_id,
            "Peer",
            identity_pk_hex,
            "enc",
            "enc",
            "https://peer/wh",
            "wh-" + instance_id,
            "confirmed",
            "manual",
            "2026-01-01T00:00:00+00:00",
        ),
    )


def _binding_entry(
    *, instance_kp, user_kp, username="alice", display="Alice", identity_anchor=None
):
    """Build a USERS_SYNC per-user entry carrying the full self-verifying
    identity binding, exactly as the outbound helper emits it.

    When ``identity_anchor`` is supplied (a uuid-anchored user, proto v_26),
    ``user_id`` derives from the anchor (not the username), the anchor is
    baked into both signatures, and the entry carries the ``identity_anchor``
    wire field — matching the v_26 outbound shape.
    """
    from datetime import datetime

    from socialhome.crypto import (
        USER_SIG_SUITE_ED25519,
        build_user_identity_assertion,
        derive_instance_id,
        derive_user_id,
    )

    iid = derive_instance_id(instance_kp.public_key)
    derivation_input = identity_anchor if identity_anchor is not None else username
    uid = derive_user_id(instance_kp.public_key, derivation_input)
    assertion = build_user_identity_assertion(
        instance_seed=instance_kp.private_key,
        user_id=uid,
        instance_id=iid,
        username=username,
        display_name=display,
        issued_at=datetime.now(UTC).isoformat(),
        user_seed=user_kp.private_key,
        user_public_key=user_kp.public_key,
        user_sig_suite=USER_SIG_SUITE_ED25519,
        identity_anchor=identity_anchor,
    )
    entry = {
        "user_id": uid,
        "username": username,
        "display_name": display,
        "user_identity_public_key": assertion.user_identity_public_key,
        "user_sig_suite": assertion.user_sig_suite,
        "user_signature": assertion.user_signature,
        "user_assertion_signature": assertion.signature,
        "user_assertion_issued_at": assertion.issued_at,
    }
    if identity_anchor is not None:
        entry["identity_anchor"] = identity_anchor
    return (iid, uid, entry)


async def test_users_sync_stores_verified_identity_binding(db, bus):
    from socialhome.crypto import generate_identity_keypair

    instance_kp = generate_identity_keypair()
    user_kp = generate_identity_keypair()
    iid, uid, entry = _binding_entry(instance_kp=instance_kp, user_kp=user_kp)
    await _seed_peer(db, iid, instance_kp.public_key.hex())

    service = FederationInboundService(
        bus=bus,
        conversation_repo=SqliteConversationRepo(db),
        space_post_repo=SqliteSpacePostRepo(db),
        space_repo=SqliteSpaceRepo(db),
        user_repo=SqliteUserRepo(db),
    )
    service._federation_service = _BindingFakeFederation({iid: instance_kp.public_key})

    await service._on_users_sync(
        _event(FederationEventType.USERS_SYNC, {"users": [entry]}, from_instance=iid)
    )

    row = await db.fetchone(
        "SELECT user_identity_public_key FROM remote_users WHERE user_id=?",
        (uid,),
    )
    assert row["user_identity_public_key"] == user_kp.public_key.hex()


async def test_users_sync_stores_identity_anchor_for_anchored_user(db, bus):
    """A v_26 binding carrying ``identity_anchor`` (for a uuid-anchored user)
    verifies against the sender's pinned key and persists BOTH the pubkey and
    the anchor on ``remote_users``."""
    from socialhome.crypto import generate_identity_keypair

    anchor = "11111111-2222-3333-4444-555555555555"
    instance_kp = generate_identity_keypair()
    user_kp = generate_identity_keypair()
    iid, uid, entry = _binding_entry(
        instance_kp=instance_kp, user_kp=user_kp, identity_anchor=anchor
    )
    await _seed_peer(db, iid, instance_kp.public_key.hex())

    service = FederationInboundService(
        bus=bus,
        conversation_repo=SqliteConversationRepo(db),
        space_post_repo=SqliteSpacePostRepo(db),
        space_repo=SqliteSpaceRepo(db),
        user_repo=SqliteUserRepo(db),
    )
    service._federation_service = _BindingFakeFederation({iid: instance_kp.public_key})

    await service._on_users_sync(
        _event(FederationEventType.USERS_SYNC, {"users": [entry]}, from_instance=iid)
    )

    row = await db.fetchone(
        "SELECT user_identity_public_key, identity_anchor FROM remote_users "
        "WHERE user_id=?",
        (uid,),
    )
    assert row["user_identity_public_key"] == user_kp.public_key.hex()
    assert row["identity_anchor"] == anchor


async def test_users_sync_forged_anchor_refuses_the_new_user(db, bus, caplog):
    """A forged anchor — one whose derivation doesn't match the asserted
    user_id — means the first-seen user can't be bound to the sender: nothing
    is stored for it at all."""
    import logging

    from socialhome.crypto import generate_identity_keypair

    real_anchor = "11111111-2222-3333-4444-555555555555"
    instance_kp = generate_identity_keypair()
    user_kp = generate_identity_keypair()
    iid, uid, entry = _binding_entry(
        instance_kp=instance_kp, user_kp=user_kp, identity_anchor=real_anchor
    )
    await _seed_peer(db, iid, instance_kp.public_key.hex())
    # Tamper: swap in a DIFFERENT anchor. user_id still derives from the real
    # anchor, so the verifier's user_id == derive(pk, forged_anchor) check fails
    # (and the instance signature committed to the real anchor anyway).
    entry["identity_anchor"] = "99999999-8888-7777-6666-555555555555"

    service = FederationInboundService(
        bus=bus,
        conversation_repo=SqliteConversationRepo(db),
        space_post_repo=SqliteSpacePostRepo(db),
        space_repo=SqliteSpaceRepo(db),
        user_repo=SqliteUserRepo(db),
    )
    service._federation_service = _BindingFakeFederation({iid: instance_kp.public_key})

    with caplog.at_level(logging.WARNING):
        await service._on_users_sync(
            _event(
                FederationEventType.USERS_SYNC, {"users": [entry]}, from_instance=iid
            )
        )

    row = await db.fetchone(
        "SELECT user_identity_public_key, identity_anchor, display_name "
        "FROM remote_users WHERE user_id=?",
        (uid,),
    )
    assert row is None
    assert any(r.levelno == logging.WARNING for r in caplog.records)


async def test_users_sync_anchor_roundtrip_outbound_to_inbound(db, bus):
    """End-to-end: the v_26 outbound helper's exact entry shape (with anchor),
    fed to the inbound handler, lands a verified pubkey + anchor."""
    from socialhome.crypto import (
        derive_instance_id,
        derive_user_id,
        generate_identity_keypair,
    )
    from socialhome.services.user_identity_binding import (
        user_identity_binding_fields,
    )

    anchor = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
    instance_kp = generate_identity_keypair()
    user_kp = generate_identity_keypair()
    iid = derive_instance_id(instance_kp.public_key)
    uid = derive_user_id(instance_kp.public_key, anchor)
    await _seed_peer(db, iid, instance_kp.public_key.hex())

    class _OutFed:
        own_identity_seed = instance_kp.private_key
        own_instance_id = iid

        async def peer_supports(self, instance_id, *, min_version):
            return True  # v_26+ peer: supports both binding + anchor

    class _OutUserRepo:
        async def get_user_identity_keypair(self, username):
            return (user_kp.public_key, user_kp.private_key)

        async def get_user_identity_anchor(self, username):
            return anchor

    binding = await user_identity_binding_fields(
        federation_service=_OutFed(),
        user_repo=_OutUserRepo(),
        peer_instance_id="anybody",
        user_id=uid,
        username="alice",
        display_name="Alice",
    )
    assert binding["identity_anchor"] == anchor
    entry = {
        "user_id": uid,
        "username": "alice",
        "display_name": "Alice",
        **binding,
    }

    service = FederationInboundService(
        bus=bus,
        conversation_repo=SqliteConversationRepo(db),
        space_post_repo=SqliteSpacePostRepo(db),
        space_repo=SqliteSpaceRepo(db),
        user_repo=SqliteUserRepo(db),
    )
    service._federation_service = _BindingFakeFederation({iid: instance_kp.public_key})

    await service._on_users_sync(
        _event(FederationEventType.USERS_SYNC, {"users": [entry]}, from_instance=iid)
    )

    row = await db.fetchone(
        "SELECT user_identity_public_key, identity_anchor FROM remote_users "
        "WHERE user_id=?",
        (uid,),
    )
    assert row["user_identity_public_key"] == user_kp.public_key.hex()
    assert row["identity_anchor"] == anchor


async def test_users_sync_tampered_user_signature_not_stored_but_upserted(
    db, bus, caplog
):
    import logging

    from socialhome.crypto import generate_identity_keypair

    instance_kp = generate_identity_keypair()
    user_kp = generate_identity_keypair()
    other_kp = generate_identity_keypair()
    iid, uid, entry = _binding_entry(instance_kp=instance_kp, user_kp=user_kp)
    await _seed_peer(db, iid, instance_kp.public_key.hex())
    # Swap in a foreign user self-signature → the binding self-sig is invalid.
    _, _, other_entry = _binding_entry(instance_kp=instance_kp, user_kp=other_kp)
    entry["user_signature"] = other_entry["user_signature"]

    service = FederationInboundService(
        bus=bus,
        conversation_repo=SqliteConversationRepo(db),
        space_post_repo=SqliteSpacePostRepo(db),
        space_repo=SqliteSpaceRepo(db),
        user_repo=SqliteUserRepo(db),
    )
    service._federation_service = _BindingFakeFederation({iid: instance_kp.public_key})

    with caplog.at_level(logging.WARNING):
        await service._on_users_sync(
            _event(
                FederationEventType.USERS_SYNC, {"users": [entry]}, from_instance=iid
            )
        )

    row = await db.fetchone(
        "SELECT user_identity_public_key, display_name FROM remote_users "
        "WHERE user_id=?",
        (uid,),
    )
    # Legacy upsert still happened; the unverified key was NOT stored.
    assert row is not None
    assert row["display_name"] == "Alice"
    assert row["user_identity_public_key"] is None
    assert any(r.levelno == logging.WARNING for r in caplog.records)


async def test_users_sync_unknown_sig_suite_not_stored(db, bus):
    from socialhome.crypto import generate_identity_keypair

    instance_kp = generate_identity_keypair()
    user_kp = generate_identity_keypair()
    iid, uid, entry = _binding_entry(instance_kp=instance_kp, user_kp=user_kp)
    await _seed_peer(db, iid, instance_kp.public_key.hex())
    entry["user_sig_suite"] = "ed25519+martian"

    service = FederationInboundService(
        bus=bus,
        conversation_repo=SqliteConversationRepo(db),
        space_post_repo=SqliteSpacePostRepo(db),
        space_repo=SqliteSpaceRepo(db),
        user_repo=SqliteUserRepo(db),
    )
    service._federation_service = _BindingFakeFederation({iid: instance_kp.public_key})

    await service._on_users_sync(
        _event(FederationEventType.USERS_SYNC, {"users": [entry]}, from_instance=iid)
    )
    row = await db.fetchone(
        "SELECT user_identity_public_key FROM remote_users WHERE user_id=?",
        (uid,),
    )
    assert row is not None
    assert row["user_identity_public_key"] is None


async def test_users_sync_instance_id_mismatch_not_stored(db, bus):
    """A peer asserting a binding whose instance_id is NOT the sender it's
    attributed to must not get its key stored (fail-soft)."""
    from socialhome.crypto import generate_identity_keypair

    instance_kp = generate_identity_keypair()  # the real issuer in the assertion
    sender_kp = generate_identity_keypair()  # the envelope sender (different)
    user_kp = generate_identity_keypair()
    _iss_iid, uid, entry = _binding_entry(instance_kp=instance_kp, user_kp=user_kp)

    from socialhome.crypto import derive_instance_id

    sender_iid = derive_instance_id(sender_kp.public_key)
    await _seed_peer(db, sender_iid, sender_kp.public_key.hex())

    service = FederationInboundService(
        bus=bus,
        conversation_repo=SqliteConversationRepo(db),
        space_post_repo=SqliteSpacePostRepo(db),
        space_repo=SqliteSpaceRepo(db),
        user_repo=SqliteUserRepo(db),
    )
    service._federation_service = _BindingFakeFederation(
        {sender_iid: sender_kp.public_key}
    )

    # Attribute the entry to the SENDER, not the issuer baked into the assertion.
    await service._on_users_sync(
        _event(
            FederationEventType.USERS_SYNC,
            {"users": [entry]},
            from_instance=sender_iid,
        )
    )
    row = await db.fetchone(
        "SELECT user_identity_public_key FROM remote_users WHERE user_id=?",
        (uid,),
    )
    # The row may not even exist (user_id is derived from the issuer key, not
    # the sender), but if it does the key must not be stored.
    if row is not None:
        assert row["user_identity_public_key"] is None


async def test_users_sync_absent_binding_stores_no_key(db, bus):
    iid = "peer-legacy"
    await _seed_peer(db, iid, "ab" * 32)
    service = FederationInboundService(
        bus=bus,
        conversation_repo=SqliteConversationRepo(db),
        space_post_repo=SqliteSpacePostRepo(db),
        space_repo=SqliteSpaceRepo(db),
        user_repo=SqliteUserRepo(db),
    )
    service._federation_service = _BindingFakeFederation({iid: _PK_AB})
    leg = derive_user_id(_PK_AB, "leg")

    await service._on_users_sync(
        _event(
            FederationEventType.USERS_SYNC,
            {"users": [{"user_id": leg, "username": "leg", "display_name": "Leg"}]},
            from_instance=iid,
        )
    )
    row = await db.fetchone(
        "SELECT user_identity_public_key FROM remote_users WHERE user_id=?",
        (leg,),
    )
    assert row is not None
    assert row["user_identity_public_key"] is None


async def test_users_sync_new_user_refused_when_federation_unattached(db, bus):
    """Without a federation handle the sender's key can't be resolved, so a
    first-seen user can't be bound to it and is not stored (no raise)."""
    from socialhome.crypto import generate_identity_keypair

    instance_kp = generate_identity_keypair()
    user_kp = generate_identity_keypair()
    iid, uid, entry = _binding_entry(instance_kp=instance_kp, user_kp=user_kp)
    await _seed_peer(db, iid, instance_kp.public_key.hex())

    service = FederationInboundService(
        bus=bus,
        conversation_repo=SqliteConversationRepo(db),
        space_post_repo=SqliteSpacePostRepo(db),
        space_repo=SqliteSpaceRepo(db),
        user_repo=SqliteUserRepo(db),
    )
    # No _federation_service attached.

    await service._on_users_sync(
        _event(FederationEventType.USERS_SYNC, {"users": [entry]}, from_instance=iid)
    )
    row = await db.fetchone(
        "SELECT user_identity_public_key FROM remote_users WHERE user_id=?",
        (uid,),
    )
    assert row is None


async def test_user_updated_stores_handle(db, bus):
    """A ``USER_UPDATED`` payload carrying ``handle='bobby'`` lands the handle
    on the user's ``remote_users`` row (single row, keyed by user_id)."""
    await _seed_peer(db, "peer-a", "ab" * 32)
    service = FederationInboundService(
        bus=bus,
        conversation_repo=SqliteConversationRepo(db),
        space_post_repo=SqliteSpacePostRepo(db),
        space_repo=SqliteSpaceRepo(db),
        user_repo=SqliteUserRepo(db),
    )
    service._federation_service = _BindingFakeFederation({"peer-a": _PK_AB})
    await service._on_user_updated(
        _event(
            FederationEventType.USER_UPDATED,
            {
                "user_id": derive_user_id(_PK_AB, "bob"),
                "username": "bob",
                "display_name": "Bob",
                "handle": "bobby",
            },
            from_instance="peer-a",
        )
    )
    rows = await db.fetchall(
        "SELECT user_id, handle FROM remote_users WHERE user_id=?",
        (derive_user_id(_PK_AB, "bob"),),
    )
    assert len(rows) == 1
    assert rows[0]["handle"] == "bobby"


async def test_user_updated_without_handle_does_not_null_existing(db, bus):
    """An older-peer ``USER_UPDATED`` (no ``handle`` field) must not overwrite a
    previously-stored handle to NULL — the handle is sticky display metadata."""
    await _seed_peer(db, "peer-a", "ab" * 32)
    service = FederationInboundService(
        bus=bus,
        conversation_repo=SqliteConversationRepo(db),
        space_post_repo=SqliteSpacePostRepo(db),
        space_repo=SqliteSpaceRepo(db),
        user_repo=SqliteUserRepo(db),
    )
    service._federation_service = _BindingFakeFederation({"peer-a": _PK_AB})
    # First a handle-bearing update lands the handle.
    await service._on_user_updated(
        _event(
            FederationEventType.USER_UPDATED,
            {
                "user_id": derive_user_id(_PK_AB, "bob"),
                "username": "bob",
                "display_name": "Bob",
                "handle": "bobby",
            },
            from_instance="peer-a",
        )
    )
    # Then an older-peer update with NO handle field arrives (e.g. a bio edit).
    await service._on_user_updated(
        _event(
            FederationEventType.USER_UPDATED,
            {
                "user_id": derive_user_id(_PK_AB, "bob"),
                "username": "bob",
                "display_name": "Bob Smith",
                "bio": "updated",
            },
            from_instance="peer-a",
        )
    )
    row = await db.fetchone(
        "SELECT handle, display_name FROM remote_users WHERE user_id=?",
        (derive_user_id(_PK_AB, "bob"),),
    )
    assert row["handle"] == "bobby"  # untouched, not nulled
    assert row["display_name"] == "Bob Smith"  # other fields still update


async def test_users_sync_new_user_refused_when_sender_key_unknown(db, bus, caplog):
    """A first-seen user from a sender whose pinned key can't be resolved is
    not stored (WARNING) — its id can't be bound to that household."""
    import logging

    from socialhome.crypto import generate_identity_keypair

    instance_kp = generate_identity_keypair()
    user_kp = generate_identity_keypair()
    iid, uid, entry = _binding_entry(instance_kp=instance_kp, user_kp=user_kp)
    await _seed_peer(db, iid, instance_kp.public_key.hex())

    service = FederationInboundService(
        bus=bus,
        conversation_repo=SqliteConversationRepo(db),
        space_post_repo=SqliteSpacePostRepo(db),
        space_repo=SqliteSpaceRepo(db),
        user_repo=SqliteUserRepo(db),
    )
    # Federation attached but it returns None for the sender's key.
    service._federation_service = _BindingFakeFederation({})

    with caplog.at_level(logging.WARNING):
        await service._on_users_sync(
            _event(
                FederationEventType.USERS_SYNC, {"users": [entry]}, from_instance=iid
            )
        )
    row = await db.fetchone(
        "SELECT user_identity_public_key, display_name FROM remote_users "
        "WHERE user_id=?",
        (uid,),
    )
    assert row is None
    assert any(r.levelno == logging.WARNING for r in caplog.records)


async def test_users_sync_binding_roundtrip_outbound_to_inbound(db, bus):
    """End-to-end: the outbound helper's exact entry shape, fed to the inbound
    handler, lands a verified user identity key on ``remote_users``."""
    from socialhome.crypto import (
        derive_instance_id,
        derive_user_id,
        generate_identity_keypair,
    )
    from socialhome.services.user_identity_binding import (
        user_identity_binding_fields,
    )

    instance_kp = generate_identity_keypair()
    user_kp = generate_identity_keypair()
    iid = derive_instance_id(instance_kp.public_key)
    uid = derive_user_id(instance_kp.public_key, "alice")
    await _seed_peer(db, iid, instance_kp.public_key.hex())

    class _OutFed:
        own_identity_seed = instance_kp.private_key
        own_instance_id = iid

        async def peer_supports(self, instance_id, *, min_version):
            return True

    class _OutUserRepo:
        async def get_user_identity_keypair(self, username):
            return (user_kp.public_key, user_kp.private_key)

    binding = await user_identity_binding_fields(
        federation_service=_OutFed(),
        user_repo=_OutUserRepo(),
        peer_instance_id="anybody",
        user_id=uid,
        username="alice",
        display_name="Alice",
    )
    entry = {
        "user_id": uid,
        "username": "alice",
        "display_name": "Alice",
        **binding,
    }

    service = FederationInboundService(
        bus=bus,
        conversation_repo=SqliteConversationRepo(db),
        space_post_repo=SqliteSpacePostRepo(db),
        space_repo=SqliteSpaceRepo(db),
        user_repo=SqliteUserRepo(db),
    )
    service._federation_service = _BindingFakeFederation({iid: instance_kp.public_key})

    await service._on_users_sync(
        _event(FederationEventType.USERS_SYNC, {"users": [entry]}, from_instance=iid)
    )
    row = await db.fetchone(
        "SELECT user_identity_public_key FROM remote_users WHERE user_id=?",
        (uid,),
    )
    assert row["user_identity_public_key"] == user_kp.public_key.hex()


# ─── SPACE_MEDIA_BLOB — write the bytes the sender shipped ─────────


async def test_space_media_blob_writes_bytes_to_local_media_dir(
    db,
    bus,
    tmp_path,
):
    """The inbound receiver writes the bytes under the SAME filename
    the sender used so the relative ``<img src>`` on the post row
    resolves on this household. Without this handler the post lands
    but the picture is broken."""
    import base64

    service = FederationInboundService(
        bus=bus,
        conversation_repo=SqliteConversationRepo(db),
        space_post_repo=SqliteSpacePostRepo(db),
        space_repo=SqliteSpaceRepo(db),
        user_repo=SqliteUserRepo(db),
        media_dir=tmp_path,
    )
    body = b"WEBP-bytes-from-the-sender"
    await service._on_space_media_blob(
        _event(
            FederationEventType.SPACE_MEDIA_BLOB,
            {
                "post_id": "post-mediated",
                "space_id": "sp-mediated",
                "filename": "abc123.webp",
                "mime_type": "image/webp",
                "bytes_base64": base64.b64encode(body).decode("ascii"),
            },
        )
    )
    local = space_direct_media_name("sp-mediated", "peer-a", "abc123.webp")
    assert (tmp_path / local).read_bytes() == body


async def test_a_calendar_cover_blob_is_checked_against_its_event(db, bus, tmp_path):
    """A blob correlated to a space calendar event lands only when the
    event lives in that space and names that file as its cover."""
    cal = SqliteSpaceCalendarRepo(db)
    start = datetime(2026, 12, 1, 18, tzinfo=UTC)
    await cal.save_event(
        CalendarEvent(
            id="ev-cover",
            calendar_id="sp-a",
            summary="Picnic",
            start=start,
            end=start + timedelta(hours=1),
            created_by="uid-a",
            cover_url="api/media/cover123.webp",
        ),
        space_id="sp-a",
    )
    service = FederationInboundService(
        bus=bus,
        conversation_repo=SqliteConversationRepo(db),
        space_post_repo=SqliteSpacePostRepo(db),
        space_repo=SqliteSpaceRepo(db),
        user_repo=SqliteUserRepo(db),
        media_dir=tmp_path,
        space_calendar_repo=cal,
    )

    async def ok(space_id: str, filename: str) -> bool:
        return (
            await service._space_media_in_scope(
                space_id=space_id, correlation_id="ev-cover", filename=filename
            )
            is None
        )

    assert await ok("sp-a", "cover123.webp")
    # Another file under the event's id, or the event's file pushed into
    # another space, is refused.
    assert not await ok("sp-a", "other.webp")
    assert not await ok("sp-b", "cover123.webp")


async def test_space_media_blob_prefers_raw_media_bytes(db, bus, tmp_path):
    """Binary ``fed-media-v1`` path: ``event.media_bytes`` is used and
    written verbatim, with NO base64 field in the payload."""
    service = FederationInboundService(
        bus=bus,
        conversation_repo=SqliteConversationRepo(db),
        space_post_repo=SqliteSpacePostRepo(db),
        space_repo=SqliteSpaceRepo(db),
        user_repo=SqliteUserRepo(db),
        media_dir=tmp_path,
    )
    body = b"\x00\x01raw-binary-no-base64\xff"
    await service._on_space_media_blob(
        _event(
            FederationEventType.SPACE_MEDIA_BLOB,
            {
                "post_id": "post-bin",
                "space_id": "sp-bin",
                "filename": "binary.webp",
                "transfer_id": "tx-1",
                "chunk_count": 1,
                "final": True,
            },
            media_bytes=body,
        )
    )
    local = space_direct_media_name("sp-bin", "peer-a", "binary.webp")
    assert (tmp_path / local).read_bytes() == body


async def test_dm_media_blob_prefers_raw_media_bytes(db, bus, tmp_path):
    """DM binary path: ``event.media_bytes`` lands as the final file and
    flips ``media_sync_status`` even with no ``bytes_b64`` present."""
    convo_repo = SqliteConversationRepo(db)
    service = FederationInboundService(
        bus=bus,
        conversation_repo=convo_repo,
        space_post_repo=SqliteSpacePostRepo(db),
        space_repo=SqliteSpaceRepo(db),
        user_repo=SqliteUserRepo(db),
        media_dir=tmp_path,
    )
    body = b"\x89PNG raw dm media bytes"
    await service._on_dm_media_blob(
        _event(
            FederationEventType.DM_MEDIA_BLOB,
            {
                "media_blob_id": "mblob-1",
                "message_id": "mblob-1",
                "conversation_id": "c-1",
                "mime_type": "image/png",
                "chunk_index": 0,
                "chunk_count": 1,
                "final": True,
            },
            media_bytes=body,
        )
    )
    # The single-chunk fast path writes the sender-bound DM name.
    written = tmp_path / dm_media_name("peer-a", "mblob-1", ".png")
    assert written.read_bytes() == body


async def test_space_media_blob_rejects_path_traversal(db, bus, tmp_path):
    """A malicious sender could ship ``filename: '../../etc/passwd'``;
    same allowlist as ``MediaServeView`` rejects ``/``, ``\\``, or
    leading ``.``."""
    import base64

    service = FederationInboundService(
        bus=bus,
        conversation_repo=SqliteConversationRepo(db),
        space_post_repo=SqliteSpacePostRepo(db),
        space_repo=SqliteSpaceRepo(db),
        user_repo=SqliteUserRepo(db),
        media_dir=tmp_path,
    )
    body = b"injection-attempt"
    for bad in ("../escape.webp", "sub/dir.webp", ".hidden.webp"):
        await service._on_space_media_blob(
            _event(
                FederationEventType.SPACE_MEDIA_BLOB,
                {
                    "post_id": "p",
                    "filename": bad,
                    "bytes_base64": base64.b64encode(body).decode("ascii"),
                },
            )
        )
    # Nothing was written outside the media dir.
    contents = list(tmp_path.iterdir())
    assert contents == [] or all(
        c.name not in ("escape.webp", "dir.webp", "hidden.webp") for c in contents
    )


async def test_space_media_blob_no_media_dir_drops(db, bus):
    """Receiver without ``media_dir`` (test stack) silently no-ops
    rather than crashing."""
    import base64

    service = FederationInboundService(
        bus=bus,
        conversation_repo=SqliteConversationRepo(db),
        space_post_repo=SqliteSpacePostRepo(db),
        space_repo=SqliteSpaceRepo(db),
        user_repo=SqliteUserRepo(db),
    )
    # Should not raise.
    await service._on_space_media_blob(
        _event(
            FederationEventType.SPACE_MEDIA_BLOB,
            {
                "filename": "x.webp",
                "bytes_base64": base64.b64encode(b"x").decode("ascii"),
            },
        )
    )


async def test_space_media_blob_assembles_chunked_transfer(db, bus, tmp_path):
    """Multi-chunk transfer: each chunk lands in a per-transfer
    partial dir; the final chunk triggers concat into the target
    filename. Mirrors :class:`SpaceMediaSyncService`'s sender shape."""
    import base64

    service = FederationInboundService(
        bus=bus,
        conversation_repo=SqliteConversationRepo(db),
        space_post_repo=SqliteSpacePostRepo(db),
        space_repo=SqliteSpaceRepo(db),
        user_repo=SqliteUserRepo(db),
        media_dir=tmp_path,
    )
    full = b"".join(bytes([i]) * 256 for i in range(8))  # 2 KiB
    # Split into 4 chunks of 512 bytes each.
    chunks = [full[i * 512 : (i + 1) * 512] for i in range(4)]
    for idx, chunk in enumerate(chunks):
        await service._on_space_media_blob(
            _event(
                FederationEventType.SPACE_MEDIA_BLOB,
                {
                    "post_id": "p",
                    "space_id": "sp-chunked",
                    "transfer_id": "tx-1",
                    "filename": "big.webm",
                    "chunk_index": idx,
                    "chunk_count": 4,
                    "file_size_bytes": len(full),
                    "final": idx == 3,
                    "bytes_b64": base64.b64encode(chunk).decode("ascii"),
                },
            )
        )
    local = space_direct_media_name("sp-chunked", "peer-a", "big.webm")
    assert (tmp_path / local).read_bytes() == full
    # Partial directory cleaned up.
    assert list((tmp_path / ".partial").iterdir()) == []


# ─── Space config sequence gate (PR follow-up to #459) ────────────────


async def _seed_space(db, *, space_id="sp-cfg", from_instance="peer-a", seq=0):
    await db.enqueue(
        """INSERT INTO spaces(id, name, owner_instance_id, owner_username,
                              identity_public_key, space_type, join_mode,
                              config_sequence)
           VALUES(?,?,?,?,?,?,?,?)""",
        (
            space_id,
            "Cfg Space",
            from_instance,
            "owner",
            "aa" * 32,
            SpaceType.PRIVATE.value,
            JoinMode.INVITE_ONLY.value,
            seq,
        ),
    )


def _cfg_event(*, space_id, from_instance, sequence, name):
    """SPACE_CONFIG_CHANGED envelope shaped like SpaceConfigOutbound (#459).

    Carries both the flat legacy fields AND ``space_meta`` (modern shape)
    plus a top-level ``sequence`` — matches the on-wire shape the
    receiver guard reads.
    """
    return _event(
        FederationEventType.SPACE_CONFIG_CHANGED,
        {
            "space_id": space_id,
            "sequence": sequence,
            "event_type": "rename",
            "name": name,
            "join_mode": "invite_only",
            "space_type": "private",
            "features": {
                "calendar": True,
                "todo": True,
                "location": False,
                "location_mode": "gps",
                "stickies": True,
                "pages": True,
                "gallery": True,
            },
            "space_meta": {
                "name": name,
                "owner_instance_id": from_instance,
                "owner_username": "owner",
                "identity_public_key": "aa" * 32,
                "config_sequence": sequence,
                "space_type": "private",
                "join_mode": "invite_only",
                "features": {
                    "calendar": True,
                    "todo": True,
                    "location": False,
                    "location_mode": "gps",
                    "stickies": True,
                    "pages": True,
                    "gallery": True,
                },
            },
        },
        from_instance=from_instance,
        space_id=space_id,
    )


async def test_space_config_changed_applies_when_sequence_advances(
    db,
    bus,
    inbound,
):
    await _seed_space(db, space_id="sp-cfg", from_instance="peer-a", seq=5)
    await inbound._on_space_config_changed(
        _cfg_event(
            space_id="sp-cfg",
            from_instance="peer-a",
            sequence=6,
            name="Renamed",
        ),
    )
    row = await db.fetchone(
        "SELECT name, config_sequence FROM spaces WHERE id=?",
        ("sp-cfg",),
    )
    assert row["name"] == "Renamed"
    assert row["config_sequence"] == 6


async def test_space_config_changed_keeps_the_home_assistant_symbol(db, bus, inbound):
    """The host's Home Assistant icon (🏠 + VS15) lands byte for byte on
    a member household, so its SPA draws the logo, not a house."""
    await _seed_space(db, space_id="sp-ha", from_instance="peer-a", seq=5)
    ev = _cfg_event(space_id="sp-ha", from_instance="peer-a", sequence=6, name="Home")
    ev.payload["emoji"] = "\U0001f3e0\ufe0e"
    ev.payload["space_meta"]["emoji"] = "\U0001f3e0\ufe0e"
    await inbound._on_space_config_changed(ev)
    row = await db.fetchone("SELECT emoji FROM spaces WHERE id='sp-ha'")
    assert row["emoji"] == "\U0001f3e0\ufe0e"


async def test_an_ownership_transfer_forgets_the_stubs_owner_seat(db, bus, inbound):
    """Migration 0070: ``owner_user_id`` names the OLD owner after a
    transfer — the host's config with a new ``owner_username`` clears it
    (the host's next roster snapshot names the new owner)."""
    await _seed_space(db, space_id="sp-own", from_instance="peer-a", seq=5)
    await db.enqueue(
        "UPDATE spaces SET owner_user_id='u-old' WHERE id='sp-own'",
    )
    same_owner = _cfg_event(
        space_id="sp-own", from_instance="peer-a", sequence=6, name="Renamed"
    )
    await inbound._on_space_config_changed(same_owner)
    row = await db.fetchone("SELECT owner_user_id FROM spaces WHERE id='sp-own'")
    assert row["owner_user_id"] == "u-old"  # a plain rename keeps it
    moved = _cfg_event(
        space_id="sp-own", from_instance="peer-a", sequence=7, name="Renamed"
    )
    moved.payload["space_meta"]["owner_username"] = "newowner"
    await inbound._on_space_config_changed(moved)
    row = await db.fetchone(
        "SELECT owner_username, owner_user_id FROM spaces WHERE id='sp-own'"
    )
    assert row["owner_username"] == "newowner"
    assert row["owner_user_id"] is None


# ─── A cover / icon change lands the new image on the member ──────────


def _real_webp(width: int = 48, height: int = 24, colour=(10, 200, 90)) -> bytes:
    out = io.BytesIO()
    PILImage.new("RGB", (width, height), colour).save(out, format="WEBP")
    return out.getvalue()


@pytest.fixture
async def image_inbound(db, bus):
    covers = SqliteSpaceCoverRepo(db)
    icons = SqliteSpaceIconRepo(db)
    service = FederationInboundService(
        bus=bus,
        conversation_repo=SqliteConversationRepo(db),
        space_post_repo=SqliteSpacePostRepo(db),
        space_repo=SqliteSpaceRepo(db),
        user_repo=SqliteUserRepo(db),
        space_remote_member_repo=SqliteSpaceRemoteMemberRepo(db),
        space_cover_repo=covers,
        space_icon_repo=icons,
    )
    return SimpleNamespace(service=service, covers=covers, icons=icons)


async def _seed_cover_space(db, image_inbound, *, seq=5):
    await _seed_space(db, space_id="sp-img", from_instance="peer-a", seq=seq)
    await db.enqueue(
        "UPDATE spaces SET cover_hash=?, icon_hash=? WHERE id=?",
        ("h-old", "i-old", "sp-img"),
    )
    old = _real_webp(colour=(0, 0, 0))
    await image_inbound.covers.set(
        "sp-img", bytes_webp=old, hash="h-old", width=0, height=0
    )
    await image_inbound.icons.set(
        "sp-img", bytes_webp=old, hash="i-old", width=0, height=0
    )
    return old


def _image_event(*, sequence=6, **meta_extra):
    ev = _cfg_event(
        space_id="sp-img",
        from_instance="peer-a",
        sequence=sequence,
        name="Cfg Space",
    )
    ev.payload["space_meta"].update(meta_extra)
    return ev


async def test_a_cover_change_lands_the_new_cover(db, image_inbound):
    await _seed_cover_space(db, image_inbound)
    new = _real_webp()
    await image_inbound.service._on_space_config_changed(
        _image_event(
            cover_hash="h-new",
            icon_hash="i-old",
            cover_webp_base64=base64.b64encode(new).decode("ascii"),
        ),
    )
    assert await image_inbound.covers.get("sp-img") == (new, "h-new")


async def test_an_icon_change_lands_the_new_icon(db, image_inbound):
    old = await _seed_cover_space(db, image_inbound)
    new = _real_webp(32, 32)
    await image_inbound.service._on_space_config_changed(
        _image_event(
            cover_hash="h-old",
            icon_hash="i-new",
            icon_webp_base64=base64.b64encode(new).decode("ascii"),
        ),
    )
    assert await image_inbound.icons.get("sp-img") == (new, "i-new")
    assert await image_inbound.covers.get("sp-img") == (old, "h-old")


async def test_a_cleared_cover_is_removed_on_the_member(db, image_inbound):
    await _seed_cover_space(db, image_inbound)
    await image_inbound.service._on_space_config_changed(
        _image_event(cover_hash=None, icon_hash="i-old"),
    )
    assert await image_inbound.covers.get("sp-img") is None


async def test_a_rename_keeps_the_stored_cover(db, image_inbound):
    """A config change that carries no bytes and an unchanged hash never
    touches the stored image."""
    old = await _seed_cover_space(db, image_inbound)
    await image_inbound.service._on_space_config_changed(
        _image_event(cover_hash="h-old", icon_hash="i-old"),
    )
    assert await image_inbound.covers.get("sp-img") == (old, "h-old")


@pytest.mark.parametrize(
    "payload",
    [
        b"definitely not an image",
        # A PNG is an image, but never what a host ships for a cover.
        b"\x89PNG\r\n\x1a\n" + b"\x00" * 64,
    ],
)
async def test_bytes_that_are_not_a_webp_are_refused(db, image_inbound, payload):
    old = await _seed_cover_space(db, image_inbound)
    await image_inbound.service._on_space_config_changed(
        _image_event(
            cover_hash="h-new",
            icon_hash="i-old",
            cover_webp_base64=base64.b64encode(payload).decode("ascii"),
        ),
    )
    assert await image_inbound.covers.get("sp-img") == (old, "h-old")


async def test_a_cover_over_the_dimension_cap_is_refused(db, image_inbound):
    old = await _seed_cover_space(db, image_inbound)
    huge = _real_webp(SPACE_COVER_MAX_DIMENSION + 1, 10)
    await image_inbound.service._on_space_config_changed(
        _image_event(
            cover_hash="h-new",
            icon_hash="i-old",
            cover_webp_base64=base64.b64encode(huge).decode("ascii"),
        ),
    )
    assert await image_inbound.covers.get("sp-img") == (old, "h-old")


def _noisy_webp(width: int, height: int) -> bytes:
    img = PILImage.frombytes(
        "RGB", (width, height), random.Random(width).randbytes(width * height * 3)
    )
    out = io.BytesIO()
    img.save(out, format="WEBP", quality=75)
    return out.getvalue()


@pytest.mark.parametrize(("version", "stored"), [(80, True), (81, False), (94, False)])
async def test_an_over_cap_cover_from_a_released_host_is_re_encoded(
    db, image_inbound, version, stored
):
    """I4 (config-change caller): a cover over the one cap from a host below
    v_95 (the released line sends paired members up to 256 KiB) is stored as
    a rendition within the cap; from a v_95 host it is refused and the held
    cover kept."""
    old = await _seed_cover_space(db, image_inbound)

    async def _supports(iid, *, min_version):
        return version >= min_version

    image_inbound.service._federation_service = SimpleNamespace(
        own_instance_id="self-iid", space_member_supports=_supports
    )
    big = _noisy_webp(700, 500)
    assert SPACE_COVER_MAX_BYTES < len(big) <= 256 * 1024
    await image_inbound.service._on_space_config_changed(
        _image_event(
            cover_hash="h-new",
            icon_hash="i-old",
            cover_webp_base64=base64.b64encode(big).decode("ascii"),
        ),
    )
    got = await image_inbound.covers.get("sp-img")
    if stored:
        assert got[1] == "h-new" and len(got[0]) <= SPACE_COVER_MAX_BYTES
        assert got[0][8:12] == b"WEBP"
    else:
        assert got == (old, "h-old")


async def test_a_stale_cover_change_never_lands(db, image_inbound):
    """The image rides the same last-writer-wins gate as the config it came
    with: an out-of-order older change cannot roll the picture back."""
    old = await _seed_cover_space(db, image_inbound, seq=9)
    await image_inbound.service._on_space_config_changed(
        _image_event(
            sequence=8,
            cover_hash="h-new",
            icon_hash="i-old",
            cover_webp_base64=base64.b64encode(_real_webp()).decode("ascii"),
        ),
    )
    assert await image_inbound.covers.get("sp-img") == (old, "h-old")


async def test_space_config_changed_dropped_on_stale_sequence(
    db,
    bus,
    inbound,
):
    """Out-of-order delivery: an older snapshot must not clobber a newer
    one. The receiver guards on ``incoming.sequence > existing``."""
    await _seed_space(db, space_id="sp-cfg", from_instance="peer-a", seq=10)
    await inbound._on_space_config_changed(
        _cfg_event(
            space_id="sp-cfg",
            from_instance="peer-a",
            sequence=7,  # stale
            name="StaleName",
        ),
    )
    row = await db.fetchone(
        "SELECT name, config_sequence FROM spaces WHERE id=?",
        ("sp-cfg",),
    )
    # No clobber.
    assert row["name"] == "Cfg Space"
    assert row["config_sequence"] == 10


async def test_space_config_changed_dropped_on_equal_sequence(
    db,
    bus,
    inbound,
):
    """Equal sequence = same state, no-op. Don't waste an UPSERT."""
    await _seed_space(db, space_id="sp-cfg", from_instance="peer-a", seq=4)
    await inbound._on_space_config_changed(
        _cfg_event(
            space_id="sp-cfg",
            from_instance="peer-a",
            sequence=4,
            name="ShouldNotApply",
        ),
    )
    row = await db.fetchone(
        "SELECT name FROM spaces WHERE id=?",
        ("sp-cfg",),
    )
    assert row["name"] == "Cfg Space"


async def test_space_config_changed_missing_sequence_falls_through(
    db,
    bus,
    inbound,
):
    """Older sender doesn't ship ``sequence`` — the guard treats this
    as "no sequence available" and applies the upsert anyway. Otherwise
    a sender's omission would silently lock the receiver out of legit
    updates.
    """
    await _seed_space(db, space_id="sp-cfg", from_instance="peer-a", seq=2)
    event = _cfg_event(
        space_id="sp-cfg",
        from_instance="peer-a",
        sequence=99,  # value here ignored — we strip the field below
        name="ShouldApply",
    )
    del event.payload["sequence"]
    del event.payload["space_meta"]["config_sequence"]
    await inbound._on_space_config_changed(event)
    row = await db.fetchone(
        "SELECT name FROM spaces WHERE id=?",
        ("sp-cfg",),
    )
    assert row["name"] == "ShouldApply"


async def test_space_config_changed_wrong_owner_drops(db, bus, inbound):
    """Defence-in-depth: only the row's owner_instance_id can update
    via this path. A second peer can't spoof a config change for
    somebody else's space."""
    await _seed_space(db, space_id="sp-cfg", from_instance="peer-a", seq=5)
    await inbound._on_space_config_changed(
        _cfg_event(
            space_id="sp-cfg",
            from_instance="peer-b",  # not the owner
            sequence=10,
            name="Spoofed",
        ),
    )
    row = await db.fetchone(
        "SELECT name FROM spaces WHERE id=?",
        ("sp-cfg",),
    )
    assert row["name"] == "Cfg Space"


async def test_space_config_changed_ignored_after_remote_dissolve(db, bus, inbound):
    """Terminal state: once the host dissolved this space (locally archived
    with ``archived_reason='dissolved'``), a LATER higher-sequence
    SPACE_CONFIG_CHANGED with ``archived=False`` must NOT revive it. The
    snapshot is ignored — the space stays archived with its dissolve reason
    intact."""
    await _seed_space(db, space_id="sp-cfg", from_instance="peer-a", seq=5)
    # Host dissolved → member archived its local copy read-only.
    await db.enqueue(
        "UPDATE spaces SET archived=1, archived_reason='dissolved' WHERE id=?",
        ("sp-cfg",),
    )
    event = _cfg_event(
        space_id="sp-cfg",
        from_instance="peer-a",
        sequence=9,  # higher than existing 5
        name="Revived",
    )
    # A revival attempt would carry archived=False in the snapshot.
    event.payload["space_meta"]["archived"] = False
    await inbound._on_space_config_changed(event)
    row = await db.fetchone(
        "SELECT name, archived, archived_reason FROM spaces WHERE id=?",
        ("sp-cfg",),
    )
    assert row["name"] == "Cfg Space"  # snapshot ignored, no rename
    assert row["archived"] == 1
    assert row["archived_reason"] == "dissolved"


# ─── v_24: authority-signed config from a non-owner delegated admin ──────


async def _seed_signed_space(db, *, space_id, owner_instance, space_pub_hex, seq=0):
    """Seed a stub whose ``identity_public_key`` is a REAL Ed25519 pub so an
    authority signature actually verifies."""
    await db.enqueue(
        """INSERT INTO spaces(id, name, owner_instance_id, owner_username,
                              identity_public_key, space_type, join_mode,
                              config_sequence)
           VALUES(?,?,?,?,?,?,?,?)""",
        (
            space_id,
            "Cfg Space",
            owner_instance,
            "owner",
            space_pub_hex,
            SpaceType.PRIVATE.value,
            JoinMode.INVITE_ONLY.value,
            seq,
        ),
    )


def _signed_cfg_event(
    *,
    space_id,
    from_instance,
    owner_instance,
    sequence,
    name,
    seed,
    author=None,
    config_hlc=None,
    tamper=False,
    bad_sig=False,
    features=None,
    extra_meta=None,
):
    """Build a SPACE_CONFIG_CHANGED whose ``space_meta`` is authority-signed
    with the space seed. ``author`` records the config_author_instance carried
    in the (signed) meta; defaults to ``from_instance``. ``config_hlc`` (when
    given) stamps the migration-0037 LWW tie-break clock into the signed meta."""
    from socialhome.services.space_crypto_service import (
        sign_authority_event,
        strip_authority_sig_fields,
    )

    author = author if author is not None else from_instance
    meta = {
        "name": name,
        "owner_instance_id": owner_instance,
        "owner_username": "owner",
        "identity_public_key": "ignored-by-stub",
        "config_sequence": sequence,
        "config_author_instance": author,
        "space_type": "private",
        "join_mode": "invite_only",
        "features": features
        if features is not None
        else {
            "calendar": True,
            "todo": True,
            "location": False,
            "location_mode": "gps",
            "stickies": True,
            "pages": True,
            "gallery": True,
        },
    }
    if config_hlc is not None:
        meta["config_hlc"] = config_hlc
    if extra_meta:
        meta.update(extra_meta)
    signed = sign_authority_event(
        event_type="space_config_changed",
        space_id=space_id,
        payload=strip_authority_sig_fields(meta),
        space_seed=seed,
    )
    meta.update(signed)
    if tamper:
        # Mutate a signed field AFTER signing → signature no longer matches.
        meta["name"] = name + " (tampered)"
    if bad_sig:
        meta["authority_sig"] = "AAAA" + meta["authority_sig"][4:]
    return _event(
        FederationEventType.SPACE_CONFIG_CHANGED,
        {
            "space_id": space_id,
            "sequence": sequence,
            "event_type": "rename",
            "space_meta": meta,
        },
        from_instance=from_instance,
        space_id=space_id,
    )


async def test_config_from_nonowner_authority_signed_applies(db, bus, inbound):
    """A delegated admin (NOT the owner) signs a config change with the space
    seed; the receiver accepts it by verifying against the space pubkey, NOT by
    checking from_instance == owner."""
    from socialhome.crypto import generate_space_keypair

    kp = generate_space_keypair()
    await _seed_signed_space(
        db,
        space_id="sp-auth",
        owner_instance="owner-i",
        space_pub_hex=kp.public_key.hex(),
        seq=5,
    )
    await inbound._on_space_config_changed(
        _signed_cfg_event(
            space_id="sp-auth",
            from_instance="admin-i",  # a delegated admin household, not owner
            owner_instance="owner-i",
            sequence=6,
            name="RenamedByAdmin",
            seed=kp.private_key,
        )
    )
    row = await db.fetchone(
        "SELECT name, config_sequence, config_author_instance FROM spaces WHERE id=?",
        ("sp-auth",),
    )
    assert row["name"] == "RenamedByAdmin"
    assert row["config_sequence"] == 6
    assert row["config_author_instance"] == "admin-i"


def _own_instance(inbound, instance_id):
    """Give the inbound service an ``own_instance_id`` the handlers can read.

    Mirrors what ``attach_to`` stashes at runtime (``_federation_service``),
    without standing up a whole FederationService."""

    inbound._federation_service = SimpleNamespace(own_instance_id=instance_id)


_OWNER_ONLY_FEATURES_ON = {
    "calendar": True,
    "todo": True,
    "location": True,
    "location_mode": "gps",
    "stickies": True,
    "pages": True,
    "gallery": True,
    "allow_subscribers": True,
    "delegated_admin_authority": True,
}


@pytest.mark.security
async def test_config_changed_cannot_flip_owner_only_flags_on_the_host(
    db, bus, inbound, caplog
):
    """F2 SECURITY: the authority-signed v_24 path accepts a whole ``features``
    block from ANY seed holder. On the household that HOSTS the space that
    would let a delegated admin expose the space publicly (``allow_subscribers``)
    or grant itself delegation — writing over the owner's own row. Both
    owner-only flags stay pinned to the stored values; every other field in the
    block still applies."""
    from socialhome.crypto import generate_space_keypair

    kp = generate_space_keypair()
    await _seed_signed_space(
        db,
        space_id="sp-host",
        owner_instance="own-i",
        space_pub_hex=kp.public_key.hex(),
        seq=5,
    )
    _own_instance(inbound, "own-i")  # we HOST this space
    with caplog.at_level(logging.INFO):
        await inbound._on_space_config_changed(
            _signed_cfg_event(
                space_id="sp-host",
                from_instance="admin-i",  # a seed-holding delegated admin
                owner_instance="own-i",
                sequence=9,
                name="RenamedByAdmin",
                seed=kp.private_key,
                features=_OWNER_ONLY_FEATURES_ON,
            )
        )
    space = await SqliteSpaceRepo(db).get("sp-host")
    assert space.features.allow_subscribers is False
    assert space.features.delegated_admin_authority is False
    # …the rest of the signed block still applied.
    assert space.name == "RenamedByAdmin"
    assert space.features.location is True
    assert space.config_sequence == 9
    assert "owner-only" in caplog.text


async def test_config_changed_applies_owner_only_flags_on_a_member_household(
    db, bus, inbound
):
    """F2 counterpart: a household that merely MIRRORS the space is not the
    authority for it — the owner's (or an authorised seed holder's) value for
    the owner-only flags is exactly what it should mirror. Pin only where we
    host."""
    from socialhome.crypto import generate_space_keypair

    kp = generate_space_keypair()
    await _seed_signed_space(
        db,
        space_id="sp-mirror",
        owner_instance="owner-i",
        space_pub_hex=kp.public_key.hex(),
        seq=5,
    )
    _own_instance(inbound, "own-i")  # we are NOT the host
    await inbound._on_space_config_changed(
        _signed_cfg_event(
            space_id="sp-mirror",
            from_instance="owner-i",
            owner_instance="owner-i",
            sequence=9,
            name="OwnerOpenedIt",
            seed=kp.private_key,
            features=_OWNER_ONLY_FEATURES_ON,
        )
    )
    space = await SqliteSpaceRepo(db).get("sp-mirror")
    assert space.features.allow_subscribers is True
    assert space.features.delegated_admin_authority is True
    assert space.name == "OwnerOpenedIt"


async def test_config_changed_ignores_a_pre_v90_gfs_publish_mode(db, bus, inbound):
    """v_90 — one mode: an older owner's config still carrying
    ``gfs_publish_mode`` applies, and the field is simply ignored."""
    kp = generate_space_keypair()
    await _seed_signed_space(
        db,
        space_id="sp-strict2",
        owner_instance="owner-i",
        space_pub_hex=kp.public_key.hex(),
        seq=5,
    )
    _own_instance(inbound, "own-i")
    await inbound._on_space_config_changed(
        _signed_cfg_event(
            space_id="sp-strict2",
            from_instance="owner-i",
            owner_instance="owner-i",
            sequence=9,
            name="OwnerRenamed",
            seed=kp.private_key,
            features={**_OWNER_ONLY_FEATURES_ON, "gfs_publish_mode": "strict"},
        )
    )
    space = await SqliteSpaceRepo(db).get("sp-strict2")
    assert space.name == "OwnerRenamed"
    assert not hasattr(space.features, "gfs_publish_mode")


@pytest.mark.security
@pytest.mark.parametrize("we_host", [True, False])
@pytest.mark.parametrize("stored", [True, False])
async def test_config_changed_never_takes_private_gfs_from_a_non_owner(
    db, bus, inbound, we_host, stored
):
    """SECURITY: whether a private space uses a connection server at all
    (``private_gfs``) is the owner's alone on EVERY household — a delegated
    admin's flip would register (or drop) the opaque channel on the host and
    reveal the member households to the server."""
    kp = generate_space_keypair()
    await _seed_signed_space(
        db,
        space_id="sp-pgfs",
        owner_instance="owner-i",
        space_pub_hex=kp.public_key.hex(),
        seq=5,
    )
    await db.enqueue(
        "UPDATE spaces SET private_gfs=? WHERE id='sp-pgfs'", (int(stored),)
    )
    _own_instance(inbound, "owner-i" if we_host else "own-i")
    await inbound._on_space_config_changed(
        _signed_cfg_event(
            space_id="sp-pgfs",
            from_instance="admin-i",
            owner_instance="owner-i",
            sequence=9,
            name="RenamedByAdmin",
            seed=kp.private_key,
            features={**_OWNER_ONLY_FEATURES_ON, "private_gfs": not stored},
        )
    )
    space = await SqliteSpaceRepo(db).get("sp-pgfs")
    assert space.features.private_gfs is stored
    assert space.name == "RenamedByAdmin"


async def test_config_changed_takes_private_gfs_from_the_owner(db, bus, inbound):
    kp = generate_space_keypair()
    await _seed_signed_space(
        db,
        space_id="sp-pgfs2",
        owner_instance="owner-i",
        space_pub_hex=kp.public_key.hex(),
        seq=5,
    )
    _own_instance(inbound, "own-i")
    await inbound._on_space_config_changed(
        _signed_cfg_event(
            space_id="sp-pgfs2",
            from_instance="owner-i",
            owner_instance="owner-i",
            sequence=9,
            name="OwnerTurnedGfsOn",
            seed=kp.private_key,
            features={**_OWNER_ONLY_FEATURES_ON, "private_gfs": True},
        )
    )
    space = await SqliteSpaceRepo(db).get("sp-pgfs2")
    assert space.features.private_gfs is True


async def _set_host_local_state(db, space_id):
    """Give a space row the host-only / runtime state a config change must
    never reset (retention, join code, geo-gate, bot toggle). The terminal
    ``archived_reason`` already short-circuits the handler, so it's not here."""
    await db.enqueue(
        "UPDATE spaces SET retention_days=30, retention_exempt_json=?,"
        " join_code='JOIN42', lat=52.37, lon=4.89, radius_km=5.0,"
        " bot_enabled=1 WHERE id=?",
        ('["poll"]', space_id),
    )


async def test_config_changed_mirror_receives_retention_from_meta(db, bus, inbound):
    """A member household mirrors the host's retention settings from the
    authority-signed ``space_meta`` so a remote admin's General tab shows the
    real values instead of "Forever"."""
    from socialhome.crypto import generate_space_keypair

    kp = generate_space_keypair()
    await _seed_signed_space(
        db,
        space_id="sp-ret",
        owner_instance="owner-i",
        space_pub_hex=kp.public_key.hex(),
        seq=5,
    )
    _own_instance(inbound, "own-i")  # a member household, not the host
    await inbound._on_space_config_changed(
        _signed_cfg_event(
            space_id="sp-ret",
            from_instance="owner-i",
            owner_instance="owner-i",
            sequence=6,
            name="Kept",
            seed=kp.private_key,
            extra_meta={
                "retention_days": 14,
                "retention_exempt_types": ["poll", "event", "new_type", "Bad!"],
            },
        )
    )
    space = await SqliteSpaceRepo(db).get("sp-ret")
    assert space.retention_days == 14
    # An unknown type stays exempt (delete less); a malformed one is dropped.
    assert space.retention_exempt_types == ("event", "new_type", "poll")


async def test_config_changed_from_older_sender_keeps_mirrored_retention(
    db, bus, inbound
):
    """An older host's meta carries no retention keys — "absent" means
    "unknown", so the mirror keeps what it already has instead of resetting
    to "Forever"."""
    from socialhome.crypto import generate_space_keypair

    kp = generate_space_keypair()
    await _seed_signed_space(
        db,
        space_id="sp-old",
        owner_instance="owner-i",
        space_pub_hex=kp.public_key.hex(),
        seq=5,
    )
    await _set_host_local_state(db, "sp-old")
    _own_instance(inbound, "own-i")
    await inbound._on_space_config_changed(
        _signed_cfg_event(
            space_id="sp-old",
            from_instance="owner-i",
            owner_instance="owner-i",
            sequence=6,
            name="Renamed",
            seed=kp.private_key,
        )
    )
    space = await SqliteSpaceRepo(db).get("sp-old")
    assert space.name == "Renamed"
    assert space.retention_days == 30
    assert space.retention_exempt_types == ("poll",)


@pytest.mark.security
async def test_config_changed_never_resets_host_local_state_on_the_host(
    db, bus, inbound
):
    """A delegated admin's authority-signed config snapshot lands on the host
    as a whole ``Space`` rebuilt from meta. The host's own state that never
    federates (join code, geo-gate, bot toggle) and its
    retention policy (the space's, which every household enforces) must survive it — even
    when the admin's possibly-stale mirror ships different retention values."""
    from socialhome.crypto import generate_space_keypair

    kp = generate_space_keypair()
    await _seed_signed_space(
        db,
        space_id="sp-h",
        owner_instance="own-i",
        space_pub_hex=kp.public_key.hex(),
        seq=5,
    )
    await _set_host_local_state(db, "sp-h")
    _own_instance(inbound, "own-i")  # we HOST this space
    await inbound._on_space_config_changed(
        _signed_cfg_event(
            space_id="sp-h",
            from_instance="admin-i",
            owner_instance="own-i",
            sequence=6,
            name="RenamedByAdmin",
            seed=kp.private_key,
            extra_meta={"retention_days": None, "retention_exempt_types": []},
        )
    )
    space = await SqliteSpaceRepo(db).get("sp-h")
    assert space.name == "RenamedByAdmin"
    assert space.retention_days == 30
    assert space.retention_exempt_types == ("poll",)
    assert space.join_code == "JOIN42"
    assert (space.lat, space.lon, space.radius_km) == (52.37, 4.89, 5.0)
    assert space.bot_enabled is True


@pytest.mark.security
async def test_config_from_nonowner_tampered_sig_drops(db, bus, inbound):
    """SECURITY: a non-owner config whose signed payload was mutated after
    signing must be DROPPED — the signature no longer verifies."""
    from socialhome.crypto import generate_space_keypair

    kp = generate_space_keypair()
    await _seed_signed_space(
        db,
        space_id="sp-auth",
        owner_instance="owner-i",
        space_pub_hex=kp.public_key.hex(),
        seq=5,
    )
    await inbound._on_space_config_changed(
        _signed_cfg_event(
            space_id="sp-auth",
            from_instance="admin-i",
            owner_instance="owner-i",
            sequence=6,
            name="Evil",
            seed=kp.private_key,
            tamper=True,
        )
    )
    row = await db.fetchone(
        "SELECT name, config_sequence FROM spaces WHERE id=?",
        ("sp-auth",),
    )
    assert row["name"] == "Cfg Space"  # dropped, no apply
    assert row["config_sequence"] == 5


@pytest.mark.security
async def test_config_from_nonowner_bad_sig_drops(db, bus, inbound):
    """SECURITY: a non-owner config with a corrupt authority_sig is DROPPED —
    a present-but-invalid sig never falls through to the owner gate."""
    from socialhome.crypto import generate_space_keypair

    kp = generate_space_keypair()
    await _seed_signed_space(
        db,
        space_id="sp-auth",
        owner_instance="owner-i",
        space_pub_hex=kp.public_key.hex(),
        seq=5,
    )
    await inbound._on_space_config_changed(
        _signed_cfg_event(
            space_id="sp-auth",
            from_instance="admin-i",
            owner_instance="owner-i",
            sequence=6,
            name="Evil",
            seed=kp.private_key,
            bad_sig=True,
        )
    )
    row = await db.fetchone(
        "SELECT name FROM spaces WHERE id=?",
        ("sp-auth",),
    )
    assert row["name"] == "Cfg Space"


async def test_config_from_nonowner_no_sig_drops(db, bus, inbound):
    """A non-owner config with NO authority signature is dropped (today's
    owner-only behaviour) — only a signature relaxes the gate."""
    await _seed_space(db, space_id="sp-cfg", from_instance="peer-a", seq=5)
    await inbound._on_space_config_changed(
        _cfg_event(
            space_id="sp-cfg",
            from_instance="peer-b",  # not owner, no sig
            sequence=10,
            name="Spoofed",
        )
    )
    row = await db.fetchone("SELECT name FROM spaces WHERE id=?", ("sp-cfg",))
    assert row["name"] == "Cfg Space"


async def test_config_from_owner_without_sig_still_applies(db, bus, inbound):
    """Back-compat: an owner-originated config with no authority signature
    still applies through the legacy from_instance == owner path."""
    await _seed_space(db, space_id="sp-cfg", from_instance="peer-a", seq=5)
    await inbound._on_space_config_changed(
        _cfg_event(
            space_id="sp-cfg",
            from_instance="peer-a",  # the owner
            sequence=6,
            name="OwnerRename",
        )
    )
    row = await db.fetchone("SELECT name FROM spaces WHERE id=?", ("sp-cfg",))
    assert row["name"] == "OwnerRename"


async def test_config_lww_same_sequence_deterministic_tiebreak(db, bus, inbound):
    """Two concurrent same-sequence edits from different admins converge to the
    SAME winner regardless of arrival order — the higher author id wins; a
    lower-(seq,author) is dropped. Run both orderings and assert identical
    final state."""
    from socialhome.crypto import generate_space_keypair

    async def _converge(first_author, second_author):
        kp = generate_space_keypair()
        sid = f"sp-lww-{first_author}-{second_author}"
        await _seed_signed_space(
            db,
            space_id=sid,
            owner_instance="owner-i",
            space_pub_hex=kp.public_key.hex(),
            seq=5,
        )
        # Both edits bump from base 5 → seq 6, different authors.
        await inbound._on_space_config_changed(
            _signed_cfg_event(
                space_id=sid,
                from_instance=first_author,
                owner_instance="owner-i",
                sequence=6,
                name=f"By-{first_author}",
                author=first_author,
                seed=kp.private_key,
            )
        )
        await inbound._on_space_config_changed(
            _signed_cfg_event(
                space_id=sid,
                from_instance=second_author,
                owner_instance="owner-i",
                sequence=6,
                name=f"By-{second_author}",
                author=second_author,
                seed=kp.private_key,
            )
        )
        row = await db.fetchone(
            "SELECT name, config_author_instance FROM spaces WHERE id=?",
            (sid,),
        )
        return row["name"], row["config_author_instance"]

    # Higher author id ("admin-z") must win in both arrival orders.
    order1 = await _converge("admin-a", "admin-z")
    order2 = await _converge("admin-z", "admin-a")
    assert order1 == order2 == ("By-admin-z", "admin-z")


async def test_config_lww_lower_author_at_equal_seq_dropped(db, bus, inbound):
    """A second edit at the same sequence but a LOWER author id is dropped."""
    from socialhome.crypto import generate_space_keypair

    kp = generate_space_keypair()
    await _seed_signed_space(
        db,
        space_id="sp-lww2",
        owner_instance="owner-i",
        space_pub_hex=kp.public_key.hex(),
        seq=5,
    )
    await inbound._on_space_config_changed(
        _signed_cfg_event(
            space_id="sp-lww2",
            from_instance="admin-z",
            owner_instance="owner-i",
            sequence=6,
            name="ByZ",
            author="admin-z",
            seed=kp.private_key,
        )
    )
    # Lower author, same seq → must NOT clobber.
    await inbound._on_space_config_changed(
        _signed_cfg_event(
            space_id="sp-lww2",
            from_instance="admin-a",
            owner_instance="owner-i",
            sequence=6,
            name="ByA",
            author="admin-a",
            seed=kp.private_key,
        )
    )
    row = await db.fetchone("SELECT name FROM spaces WHERE id=?", ("sp-lww2",))
    assert row["name"] == "ByZ"


async def test_config_lww_higher_hlc_wins_at_equal_sequence(db, bus, inbound):
    """Migration 0037 — at the SAME config_sequence the edit with the HIGHER
    config_hlc wins (later edit), REGARDLESS of author ordering: a LOWER-id
    author with a higher HLC beats a higher-id author with a lower HLC."""
    from socialhome.crypto import generate_space_keypair

    kp = generate_space_keypair()
    await _seed_signed_space(
        db,
        space_id="sp-hlc",
        owner_instance="owner-i",
        space_pub_hex=kp.public_key.hex(),
        seq=5,
    )
    # First edit: higher-id author, LOWER hlc.
    await inbound._on_space_config_changed(
        _signed_cfg_event(
            space_id="sp-hlc",
            from_instance="admin-z",
            owner_instance="owner-i",
            sequence=6,
            name="ByZ-early",
            author="admin-z",
            config_hlc="1000-0",
            seed=kp.private_key,
        )
    )
    # Second edit: LOWER-id author but a strictly HIGHER hlc → later edit wins
    # despite the author ordering that decided pre-0037.
    await inbound._on_space_config_changed(
        _signed_cfg_event(
            space_id="sp-hlc",
            from_instance="admin-a",
            owner_instance="owner-i",
            sequence=6,
            name="ByA-late",
            author="admin-a",
            config_hlc="2000-0",
            seed=kp.private_key,
        )
    )
    row = await db.fetchone(
        "SELECT name, config_hlc, config_author_instance FROM spaces WHERE id=?",
        ("sp-hlc",),
    )
    assert row["name"] == "ByA-late"
    assert row["config_hlc"] == "2000-0"
    assert row["config_author_instance"] == "admin-a"


async def test_config_lww_equal_hlc_falls_back_to_author(db, bus, inbound):
    """With EQUAL config_sequence and EQUAL config_hlc the author tie-break
    decides (unchanged): the higher-id author wins."""
    from socialhome.crypto import generate_space_keypair

    kp = generate_space_keypair()
    await _seed_signed_space(
        db,
        space_id="sp-hlc-eq",
        owner_instance="owner-i",
        space_pub_hex=kp.public_key.hex(),
        seq=5,
    )
    await inbound._on_space_config_changed(
        _signed_cfg_event(
            space_id="sp-hlc-eq",
            from_instance="admin-a",
            owner_instance="owner-i",
            sequence=6,
            name="ByA",
            author="admin-a",
            config_hlc="1000-0",
            seed=kp.private_key,
        )
    )
    # Same seq + same HLC, higher author → wins on the author tie-break.
    await inbound._on_space_config_changed(
        _signed_cfg_event(
            space_id="sp-hlc-eq",
            from_instance="admin-z",
            owner_instance="owner-i",
            sequence=6,
            name="ByZ",
            author="admin-z",
            config_hlc="1000-0",
            seed=kp.private_key,
        )
    )
    row = await db.fetchone("SELECT name FROM spaces WHERE id=?", ("sp-hlc-eq",))
    assert row["name"] == "ByZ"


async def test_config_lww_legacy_zero_hlc_falls_back_to_author(db, bus, inbound):
    """Backward-compat: a legacy incoming with NO config_hlc (→ HLC(0,0)) vs an
    existing zero-HLC row falls back to author-only ordering — behaviour-
    identical to pre-0037. Lower author at equal seq is dropped; higher wins."""
    from socialhome.crypto import generate_space_keypair

    kp = generate_space_keypair()
    await _seed_signed_space(
        db,
        space_id="sp-legacy-hlc",
        owner_instance="owner-i",
        space_pub_hex=kp.public_key.hex(),
        seq=5,
    )
    # No config_hlc on either edit → both HLC(0,0); author decides.
    await inbound._on_space_config_changed(
        _signed_cfg_event(
            space_id="sp-legacy-hlc",
            from_instance="admin-z",
            owner_instance="owner-i",
            sequence=6,
            name="ByZ",
            author="admin-z",
            seed=kp.private_key,
        )
    )
    await inbound._on_space_config_changed(
        _signed_cfg_event(
            space_id="sp-legacy-hlc",
            from_instance="admin-a",
            owner_instance="owner-i",
            sequence=6,
            name="ByA",
            author="admin-a",
            seed=kp.private_key,
        )
    )
    row = await db.fetchone("SELECT name FROM spaces WHERE id=?", ("sp-legacy-hlc",))
    assert row["name"] == "ByZ"  # higher author wins, HLC tie — unchanged


async def test_config_lww_hlc_deterministic_convergence(db, bus, inbound):
    """Two receivers given the same two concurrent edits (same seq, DIFFERENT
    HLCs) converge to the SAME winner regardless of arrival order — the higher
    HLC wins on both, even though the higher-HLC author sorts LOWER."""
    from socialhome.crypto import generate_space_keypair

    async def _converge(first, second):
        kp = generate_space_keypair()
        sid = f"sp-conv-{first}-{second}"
        await _seed_signed_space(
            db,
            space_id=sid,
            owner_instance="owner-i",
            space_pub_hex=kp.public_key.hex(),
            seq=5,
        )
        # admin-a (lower id) carries the HIGHER hlc; admin-z the lower.
        edits = {
            "a": {
                "from_instance": "admin-a",
                "author": "admin-a",
                "name": "ByA",
                "config_hlc": "2000-0",
            },
            "z": {
                "from_instance": "admin-z",
                "author": "admin-z",
                "name": "ByZ",
                "config_hlc": "1000-0",
            },
        }
        for which in (first, second):
            await inbound._on_space_config_changed(
                _signed_cfg_event(
                    space_id=sid,
                    owner_instance="owner-i",
                    sequence=6,
                    seed=kp.private_key,
                    **edits[which],
                )
            )
        row = await db.fetchone(
            "SELECT name, config_hlc FROM spaces WHERE id=?", (sid,)
        )
        return row["name"], row["config_hlc"]

    order1 = await _converge("a", "z")
    order2 = await _converge("z", "a")
    # Higher HLC ("2000-0", authored by the LOWER-id admin-a) wins both ways.
    assert order1 == order2 == ("ByA", "2000-0")


async def test_config_lww_hlc_high_then_low_drops_late_lower(db, bus, inbound):
    """Reversed-order determinism: at the SAME config_sequence, when the
    HIGH-hlc edit arrives FIRST and the LOW-hlc edit arrives SECOND, the late
    lower edit is DROPPED — convergence to the HIGH-hlc winner is identical to
    the low-then-high order (the existing convergence test)."""
    from socialhome.crypto import generate_space_keypair

    kp = generate_space_keypair()
    await _seed_signed_space(
        db,
        space_id="sp-hlc-htl",
        owner_instance="owner-i",
        space_pub_hex=kp.public_key.hex(),
        seq=5,
    )
    # HIGH hlc arrives FIRST (authored by the lower-id admin-a).
    await inbound._on_space_config_changed(
        _signed_cfg_event(
            space_id="sp-hlc-htl",
            from_instance="admin-a",
            owner_instance="owner-i",
            sequence=6,
            name="ByA-high",
            author="admin-a",
            config_hlc="2000-0",
            seed=kp.private_key,
        )
    )
    # LOW hlc arrives SECOND (higher-id admin-z) → must be dropped despite the
    # author ordering that decided pre-0037.
    await inbound._on_space_config_changed(
        _signed_cfg_event(
            space_id="sp-hlc-htl",
            from_instance="admin-z",
            owner_instance="owner-i",
            sequence=6,
            name="ByZ-low",
            author="admin-z",
            config_hlc="1000-0",
            seed=kp.private_key,
        )
    )
    row = await db.fetchone(
        "SELECT name, config_hlc, config_author_instance FROM spaces WHERE id=?",
        ("sp-hlc-htl",),
    )
    assert row["name"] == "ByA-high"  # late lower edit dropped
    assert row["config_hlc"] == "2000-0"
    assert row["config_author_instance"] == "admin-a"


async def test_config_hlc_far_future_dropped_clock_abuse_guard(db, bus, inbound):
    """SECURITY: a seed-holder can SIGN a far-future config_hlc to win every
    equal-sequence race forever. The §24.11 envelope-timestamp check bounds
    only the ENVELOPE timestamp, not the signed config_hlc field. The drift
    guard drops an edit whose signed config_hlc outruns the event's OWN signed
    envelope timestamp by more than HLC_MAX_DRIFT_MS — even though its
    (seq, hlc, author) would otherwise win."""
    from socialhome.crypto import generate_space_keypair
    from socialhome.infrastructure.hlc import HLC_MAX_DRIFT_MS

    kp = generate_space_keypair()
    await _seed_signed_space(
        db,
        space_id="sp-hlc-future",
        owner_instance="owner-i",
        space_pub_hex=kp.public_key.hex(),
        seq=5,
    )
    # An honest edit lands first (within-bound HLC near real now).
    now_ms = int(datetime.now(UTC).timestamp() * 1000)
    await inbound._on_space_config_changed(
        _signed_cfg_event(
            space_id="sp-hlc-future",
            from_instance="admin-a",
            owner_instance="owner-i",
            sequence=6,
            name="Honest",
            author="admin-a",
            config_hlc=f"{now_ms}-0",
            seed=kp.private_key,
        )
    )
    # The attacker signs a far-future config_hlc at a HIGHER sequence — its
    # (seq, hlc, author) would dominate every honest equal/lower edit forever.
    far_future = now_ms + HLC_MAX_DRIFT_MS + 10**6
    await inbound._on_space_config_changed(
        _signed_cfg_event(
            space_id="sp-hlc-future",
            from_instance="admin-z",
            owner_instance="owner-i",
            sequence=7,
            name="ClockAbuse",
            author="admin-z",
            config_hlc=f"{far_future}-0",
            seed=kp.private_key,
        )
    )
    row = await db.fetchone(
        "SELECT name, config_hlc, config_sequence FROM spaces WHERE id=?",
        ("sp-hlc-future",),
    )
    # Far-future edit DROPPED — the honest edit's state is unchanged.
    assert row["name"] == "Honest"
    assert row["config_hlc"] == f"{now_ms}-0"
    assert row["config_sequence"] == 6


async def test_config_hlc_within_drift_bound_applies(db, bus, inbound):
    """Control for the clock-abuse guard: a config_hlc within the drift bound
    (physical_ms <= envelope_ms + HLC_MAX_DRIFT_MS) at a winning sequence still
    applies normally."""
    from socialhome.crypto import generate_space_keypair
    from socialhome.infrastructure.hlc import HLC_MAX_DRIFT_MS

    kp = generate_space_keypair()
    await _seed_signed_space(
        db,
        space_id="sp-hlc-bound",
        owner_instance="owner-i",
        space_pub_hex=kp.public_key.hex(),
        seq=5,
    )
    now_ms = int(datetime.now(UTC).timestamp() * 1000)
    # Within the bound: a few seconds of skew, well under HLC_MAX_DRIFT_MS.
    within = now_ms + (HLC_MAX_DRIFT_MS // 2)
    await inbound._on_space_config_changed(
        _signed_cfg_event(
            space_id="sp-hlc-bound",
            from_instance="admin-a",
            owner_instance="owner-i",
            sequence=6,
            name="WithinBound",
            author="admin-a",
            config_hlc=f"{within}-0",
            seed=kp.private_key,
        )
    )
    row = await db.fetchone(
        "SELECT name, config_hlc, config_sequence FROM spaces WHERE id=?",
        ("sp-hlc-bound",),
    )
    assert row["name"] == "WithinBound"
    assert row["config_hlc"] == f"{within}-0"
    assert row["config_sequence"] == 6


# ─── Cross-space write refusal ────────────────────────────────────
#
# The §24.11 pipeline gates a sender against ONE space id. A handler that
# mutated a bare row id would let a household seated in space A name a row of
# space B and have the write land there. Every space content handler resolves
# the gated space and passes it down into the scoped repo mutators.


@pytest.fixture
async def two_spaces(db):
    """Spaces A and B; B holds one post + one comment the attacker names."""
    from socialhome.domain.post import Comment, CommentType

    for sid in ("sp-a", "sp-b"):
        await db.enqueue(
            "INSERT INTO spaces(id, name, owner_instance_id, owner_username,"
            " identity_public_key, space_type, join_mode) VALUES(?,?,?,?,?,?,?)",
            (
                sid,
                sid,
                "peer-a",
                "owner",
                "aa" * 32,
                SpaceType.HOUSEHOLD.value,
                JoinMode.INVITE_ONLY.value,
            ),
        )
    for sid in ("sp-a", "sp-b"):
        for uid in ("u-evil", "u-a", "u-b"):
            await _seat(db, sid, uid)
    repo = SqliteSpacePostRepo(db)
    await repo.save(
        "sp-b",
        Post(
            id="post-b",
            author="u-b",
            type=PostType.TEXT,
            created_at=datetime.now(UTC),
            content="B's post",
        ),
    )
    await repo.add_comment(
        Comment(
            id="cmt-b",
            post_id="post-b",
            author="u-b",
            type=CommentType.TEXT,
            created_at=datetime.now(UTC),
            content="B's comment",
        ),
        space_id="sp-b",
    )
    return repo


async def _post_row(db, post_id: str) -> dict:
    row = await db.fetchone("SELECT * FROM space_posts WHERE id=?", (post_id,))
    return dict(row)


async def _comment_row(db, comment_id: str) -> dict:
    row = await db.fetchone(
        "SELECT * FROM space_post_comments WHERE id=?",
        (comment_id,),
    )
    return dict(row)


async def test_cross_space_post_created_refused(db, bus, inbound, two_spaces, caplog):
    """A sender gated for A cannot overwrite B's post by naming its id."""
    before = await _post_row(db, "post-b")
    captured: list[SpacePostCreated] = []
    bus.subscribe(SpacePostCreated, captured.append)
    with caplog.at_level(logging.WARNING):
        await inbound._on_space_post_created(
            _event(
                FederationEventType.SPACE_POST_CREATED,
                {
                    "id": "post-b",
                    "author": "u-evil",
                    "type": "text",
                    "content": "pwned",
                },
                space_id="sp-a",
            )
        )
    assert await _post_row(db, "post-b") == before
    assert captured == []
    assert "is not in space sp-a" in caplog.text


async def test_cross_space_post_updated_refused(db, bus, inbound, two_spaces, caplog):
    from socialhome.domain.events import PostEdited

    before = await _post_row(db, "post-b")
    captured: list[PostEdited] = []
    bus.subscribe(PostEdited, captured.append)
    with caplog.at_level(logging.WARNING):
        await inbound._on_space_post_updated(
            _event(
                FederationEventType.SPACE_POST_UPDATED,
                {"id": "post-b", "content": "pwned"},
                space_id="sp-a",
            )
        )
    assert await _post_row(db, "post-b") == before
    assert captured == []
    assert "is not in space sp-a" in caplog.text


async def test_cross_space_post_deleted_refused(db, bus, inbound, two_spaces, caplog):
    before = await _post_row(db, "post-b")
    captured: list[PostDeleted] = []
    bus.subscribe(PostDeleted, captured.append)
    with caplog.at_level(logging.WARNING):
        await inbound._on_space_post_deleted(
            _event(
                FederationEventType.SPACE_POST_DELETED,
                {"post_id": "post-b"},
                space_id="sp-a",
            )
        )
    assert await _post_row(db, "post-b") == before
    assert captured == []
    assert "is not in space sp-a" in caplog.text


async def test_cross_space_comment_added_refused(db, bus, inbound, two_spaces, caplog):
    """No comment row lands on B's post, and the counter stays put."""
    before = await _post_row(db, "post-b")
    captured: list[CommentAdded] = []
    bus.subscribe(CommentAdded, captured.append)
    with caplog.at_level(logging.WARNING):
        await inbound._on_space_comment_added(
            _event(
                FederationEventType.SPACE_COMMENT_CREATED,
                {
                    "post_id": "post-b",
                    "comment_id": "cmt-evil",
                    "author": "u-evil",
                    "type": "text",
                    "content": "pwned",
                },
                space_id="sp-a",
            )
        )
    assert (
        await db.fetchone(
            "SELECT id FROM space_post_comments WHERE id=?",
            ("cmt-evil",),
        )
        is None
    )
    assert await _post_row(db, "post-b") == before
    assert captured == []
    assert "is not in space sp-a" in caplog.text


async def test_cross_space_comment_updated_refused(
    db, bus, inbound, two_spaces, caplog
):
    """The event carries no post id — the repo's EXISTS is the only guard."""
    from socialhome.domain.events import CommentUpdated

    before = await _comment_row(db, "cmt-b")
    captured: list[CommentUpdated] = []
    bus.subscribe(CommentUpdated, captured.append)
    with caplog.at_level(logging.WARNING):
        await inbound._on_space_comment_updated(
            _event(
                FederationEventType.SPACE_COMMENT_UPDATED,
                {"id": "cmt-b", "content": "pwned"},
                space_id="sp-a",
            )
        )
    assert await _comment_row(db, "cmt-b") == before
    assert captured == []
    assert "is not in space sp-a" in caplog.text


async def test_cross_space_comment_deleted_refused(
    db, bus, inbound, two_spaces, caplog
):
    from socialhome.domain.events import CommentDeleted

    before = await _comment_row(db, "cmt-b")
    post_before = await _post_row(db, "post-b")
    captured: list[CommentDeleted] = []
    bus.subscribe(CommentDeleted, captured.append)
    with caplog.at_level(logging.WARNING):
        await inbound._on_space_comment_deleted(
            _event(
                FederationEventType.SPACE_COMMENT_DELETED,
                {"comment_id": "cmt-b", "post_id": "post-b"},
                space_id="sp-a",
            )
        )
    assert await _comment_row(db, "cmt-b") == before
    assert await _post_row(db, "post-b") == post_before
    assert captured == []
    assert "is not in space sp-a" in caplog.text


async def test_routing_payload_space_mismatch_is_dropped(
    db, bus, inbound, two_spaces, caplog
):
    """Routing field and payload copy disagreeing is a refusal, not a
    tiebreak — the envelope was gated as one space and asks for another."""
    before = await _post_row(db, "post-b")
    captured: list[SpacePostCreated] = []
    bus.subscribe(SpacePostCreated, captured.append)
    with caplog.at_level(logging.WARNING):
        await inbound._on_space_post_created(
            _event(
                FederationEventType.SPACE_POST_CREATED,
                {
                    "space_id": "sp-b",
                    "id": "post-b",
                    "author": "u-evil",
                    "type": "text",
                    "content": "pwned",
                },
                space_id="sp-a",
            )
        )
    assert await _post_row(db, "post-b") == before
    assert captured == []
    assert "does not match payload space" in caplog.text


# ── Same-space paths still work ──────────────────────────────────────────


async def test_same_space_post_lifecycle_unchanged(db, bus, inbound, two_spaces):
    """Create → update → delete inside the gated space all land."""
    from socialhome.domain.events import PostEdited

    created: list[SpacePostCreated] = []
    edited: list[PostEdited] = []
    deleted: list[PostDeleted] = []
    bus.subscribe(SpacePostCreated, created.append)
    bus.subscribe(PostEdited, edited.append)
    bus.subscribe(PostDeleted, deleted.append)

    await inbound._on_space_post_created(
        _event(
            FederationEventType.SPACE_POST_CREATED,
            {"id": "post-a", "author": "u-a", "type": "text", "content": "hi"},
            space_id="sp-a",
        )
    )
    assert [p.post.id for p in created] == ["post-a"]
    assert (await _post_row(db, "post-a"))["space_id"] == "sp-a"

    await inbound._on_space_post_updated(
        _event(
            FederationEventType.SPACE_POST_UPDATED,
            {"id": "post-a", "content": "edited"},
            space_id="sp-a",
        )
    )
    assert (await _post_row(db, "post-a"))["content"] == "edited"
    assert len(edited) == 1

    await inbound._on_space_post_deleted(
        _event(
            FederationEventType.SPACE_POST_DELETED,
            {"post_id": "post-a"},
            space_id="sp-a",
        )
    )
    assert (await _post_row(db, "post-a"))["deleted"] == 1
    assert [e.space_id for e in deleted] == ["sp-a"]


# ── An edit that passed its gate and still wrote nothing ─────────────────


async def _edit_that_writes_nothing(db, inbound, *, then: str):
    """Seed ``post-a`` / ``cmt-a`` in sp-a, then deliver an edit of each whose
    write finds the row changed under it: ``then`` is the SQL run on the row
    at the moment of the write (the race between the gate and the edit)."""
    await inbound._on_space_post_created(
        _event(
            FederationEventType.SPACE_POST_CREATED,
            {"id": "post-a", "author": "u-a", "type": "text", "content": "hi"},
            space_id="sp-a",
        )
    )
    await inbound._on_space_comment_added(
        _event(
            FederationEventType.SPACE_COMMENT_CREATED,
            {
                "id": "cmt-a",
                "post_id": "post-a",
                "author": "u-a",
                "type": "text",
                "content": "reply",
            },
            space_id="sp-a",
        )
    )
    assert (await _comment_row(db, "cmt-a"))["post_id"] == "post-a"
    repo = inbound._space_post_repo

    async def _post_raced(post_id, *_a, **_kw):
        await db.enqueue(then.format(table="space_posts"), (post_id,))
        return False

    async def _comment_raced(comment_id, *_a, **_kw):
        await db.enqueue(then.format(table="space_post_comments"), (comment_id,))
        return False

    repo.edit = _post_raced
    repo.edit_comment = _comment_raced
    # The comment first: the post's race would otherwise take its parent.
    await inbound._on_space_comment_updated(
        _event(
            FederationEventType.SPACE_COMMENT_UPDATED,
            {"id": "cmt-a", "content": "edited"},
            space_id="sp-a",
        )
    )
    await inbound._on_space_post_updated(
        _event(
            FederationEventType.SPACE_POST_UPDATED,
            {"id": "post-a", "content": "edited"},
            space_id="sp-a",
        )
    )


async def test_an_edit_whose_row_is_gone_is_still_the_cross_space_warning(
    db, inbound, two_spaces, caplog
):
    """No row in the gated space to hold the edit: the WARNING refusal."""
    with caplog.at_level(logging.DEBUG):
        await _edit_that_writes_nothing(
            db, inbound, then="DELETE FROM {table} WHERE id=?"
        )
    warned = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert any("post post-a is not in space sp-a" in m for m in warned)
    assert any("comment cmt-a is not in space sp-a" in m for m in warned)
    assert "not applied" not in caplog.text


async def test_an_edit_of_a_row_deleted_meanwhile_says_so_at_debug(
    db, inbound, two_spaces, caplog
):
    """The row is in the gated space but was deleted between the gate and
    the write: a benign no-op, logged as what it is — not "not newer"."""
    with caplog.at_level(logging.DEBUG):
        await _edit_that_writes_nothing(
            db, inbound, then="UPDATE {table} SET deleted=1 WHERE id=?"
        )
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]
    held = [r.getMessage() for r in caplog.records if "not applied" in r.getMessage()]
    assert any("post post-a" in m and "deleted here" in m for m in held)
    assert any("comment cmt-a" in m and "deleted here" in m for m in held)
    assert "not newer" not in caplog.text


async def test_same_space_comment_lifecycle_unchanged(db, bus, inbound, two_spaces):
    """Comment add → update → delete inside B's own space all land."""
    from socialhome.domain.events import CommentDeleted, CommentUpdated

    added: list[CommentAdded] = []
    updated: list[CommentUpdated] = []
    removed: list[CommentDeleted] = []
    bus.subscribe(CommentAdded, added.append)
    bus.subscribe(CommentUpdated, updated.append)
    bus.subscribe(CommentDeleted, removed.append)

    await inbound._on_space_comment_added(
        _event(
            FederationEventType.SPACE_COMMENT_CREATED,
            {
                "post_id": "post-b",
                "comment_id": "cmt-new",
                "author": "u-b",
                "type": "text",
                "content": "nice",
            },
            space_id="sp-b",
        )
    )
    assert (await _comment_row(db, "cmt-new"))["content"] == "nice"
    assert (await _post_row(db, "post-b"))["comment_count"] == 1
    assert [c.comment.id for c in added] == ["cmt-new"]

    await inbound._on_space_comment_updated(
        _event(
            FederationEventType.SPACE_COMMENT_UPDATED,
            {"id": "cmt-new", "content": "nicer"},
            space_id="sp-b",
        )
    )
    assert (await _comment_row(db, "cmt-new"))["content"] == "nicer"
    assert [c.space_id for c in updated] == ["sp-b"]

    await inbound._on_space_comment_deleted(
        _event(
            FederationEventType.SPACE_COMMENT_DELETED,
            {"comment_id": "cmt-new", "post_id": "post-b"},
            space_id="sp-b",
        )
    )
    assert (await _comment_row(db, "cmt-new"))["deleted"] == 1
    assert (await _post_row(db, "post-b"))["comment_count"] == 0
    assert [c.comment_id for c in removed] == ["cmt-new"]


async def test_replayed_comment_delete_lowers_the_real_parent_once(
    db, inbound, two_spaces
):
    """The counter follows the comment's real post, and only once."""
    repo = two_spaces
    await repo.save(
        "sp-b",
        Post(
            id="post-b2",
            author="u-b",
            type=PostType.TEXT,
            created_at=datetime.now(UTC),
            content="other",
        ),
    )
    for pid in ("post-b", "post-b", "post-b2"):
        await repo.increment_comment_count(pid, space_id="sp-b")
    for _ in range(2):
        await inbound._on_space_comment_deleted(
            _event(
                FederationEventType.SPACE_COMMENT_DELETED,
                {"comment_id": "cmt-b", "post_id": "post-b2"},
                space_id="sp-b",
            )
        )
    assert (await _post_row(db, "post-b"))["comment_count"] == 1
    assert (await _post_row(db, "post-b2"))["comment_count"] == 1


# ─── §24.11 authorship: posts + comments ────────────────────────────────
#
# The space ``sp-auth`` is hosted by ``the-host``; ``peer-a`` seats
# ``u-a``, ``peer-b`` seats ``u-b``, ``peer-mod`` holds an admin seat.


async def _auth_space(db) -> SqliteSpacePostRepo:
    await db.enqueue(
        _SEED_SPACE_SQL,
        (
            "sp-auth",
            "Space",
            "the-host",
            "owner",
            "aa" * 32,
            SpaceType.HOUSEHOLD.value,
            JoinMode.INVITE_ONLY.value,
        ),
    )
    seats = SqliteSpaceRemoteMemberRepo(db)
    for inst, uid, role in (
        ("peer-a", "u-a", "member"),
        ("peer-b", "u-b", "member"),
        ("peer-mod", "u-mod", "admin"),
    ):
        await seats.add(
            space_id="sp-auth",
            instance_id=inst,
            user_id=uid,
            user_pk=None,
            display_name=None,
            role=role,
        )
    repo = SqliteSpacePostRepo(db)
    await repo.save(
        "sp-auth",
        Post(
            id="p-a",
            author="u-a",
            type=PostType.TEXT,
            created_at=datetime.now(UTC),
            content="A's post",
        ),
    )
    await repo.add_comment(
        Comment(
            id="c-a",
            post_id="p-a",
            author="u-a",
            type=CommentType.TEXT,
            created_at=datetime.now(UTC),
            content="A's comment",
        ),
        space_id="sp-auth",
    )
    return repo


async def test_a_post_naming_another_households_member_is_refused(
    db, bus, inbound, caplog
):
    await _auth_space(db)
    with caplog.at_level(logging.WARNING):
        await inbound._on_space_post_created(
            _event(
                FederationEventType.SPACE_POST_CREATED,
                {"id": "p-new", "author": "u-a", "type": "text", "content": "x"},
                from_instance="peer-b",
                space_id="sp-auth",
            )
        )
    assert await db.fetchone("SELECT 1 FROM space_posts WHERE id='p-new'", ()) is None
    assert "not a member of the sending household" in caplog.text


async def test_the_host_relays_a_remote_members_post(db, bus, inbound):
    await _auth_space(db)
    await inbound._on_space_post_created(
        _event(
            FederationEventType.SPACE_POST_CREATED,
            {"id": "p-new", "author": "u-a", "type": "text", "content": "x"},
            from_instance="the-host",
            space_id="sp-auth",
        )
    )
    assert await db.fetchone("SELECT 1 FROM space_posts WHERE id='p-new'", ())


async def test_a_re_create_cannot_change_a_posts_author(db, bus, inbound):
    await _auth_space(db)
    await inbound._on_space_post_created(
        _event(
            FederationEventType.SPACE_POST_CREATED,
            {"id": "p-a", "author": "u-b", "type": "text", "content": "mine"},
            from_instance="peer-b",
            space_id="sp-auth",
        )
    )
    row = await db.fetchone("SELECT content FROM space_posts WHERE id='p-a'", ())
    assert row["content"] == "A's post"


@pytest.mark.parametrize(
    ("sender", "lands"),
    [("peer-a", True), ("peer-mod", True), ("the-host", True), ("peer-b", False)],
)
async def test_a_post_edit_is_the_authors_or_a_moderators(
    db, bus, inbound, sender, lands
):
    await _auth_space(db)
    await inbound._on_space_post_updated(
        _event(
            FederationEventType.SPACE_POST_UPDATED,
            {"id": "p-a", "content": "edited"},
            from_instance=sender,
            space_id="sp-auth",
        )
    )
    row = await db.fetchone("SELECT content FROM space_posts WHERE id='p-a'", ())
    assert (row["content"] == "edited") is lands


@pytest.mark.parametrize(
    ("sender", "lands"),
    [("peer-a", True), ("peer-mod", True), ("peer-b", False)],
)
async def test_a_comment_delete_is_the_authors_or_a_moderators(
    db, bus, inbound, sender, lands
):
    await _auth_space(db)
    await inbound._on_space_comment_deleted(
        _event(
            FederationEventType.SPACE_COMMENT_DELETED,
            {"comment_id": "c-a", "post_id": "p-a"},
            from_instance=sender,
            space_id="sp-auth",
        )
    )
    row = await db.fetchone(
        "SELECT deleted FROM space_post_comments WHERE id='c-a'", ()
    )
    assert bool(row["deleted"]) is lands


async def test_a_comment_edit_from_another_household_is_refused(db, bus, inbound):
    await _auth_space(db)
    await inbound._on_space_comment_updated(
        _event(
            FederationEventType.SPACE_COMMENT_UPDATED,
            {"id": "c-a", "content": "edited"},
            from_instance="peer-b",
            space_id="sp-auth",
        )
    )
    row = await db.fetchone(
        "SELECT content FROM space_post_comments WHERE id='c-a'", ()
    )
    assert row["content"] == "A's comment"


async def test_a_comment_naming_another_households_member_is_refused(db, bus, inbound):
    await _auth_space(db)
    await inbound._on_space_comment_added(
        _event(
            FederationEventType.SPACE_COMMENT_CREATED,
            {
                "post_id": "p-a",
                "comment_id": "c-new",
                "author": "u-a",
                "type": "text",
                "content": "x",
            },
            from_instance="peer-b",
            space_id="sp-auth",
        )
    )
    assert (
        await db.fetchone("SELECT 1 FROM space_post_comments WHERE id='c-new'", ())
        is None
    )


async def test_a_replayed_delete_of_a_deleted_comment_is_debug_only(
    db, bus, inbound, caplog
):
    """A replay of a delete that already happened is delivery noise — it
    must not read like the cross-space / foreign-author refusals."""
    await _auth_space(db)
    event = _event(
        FederationEventType.SPACE_COMMENT_DELETED,
        {"comment_id": "c-a", "post_id": "p-a"},
        from_instance="peer-a",
        space_id="sp-auth",
    )
    await inbound._on_space_comment_deleted(event)
    with caplog.at_level(logging.DEBUG):
        await inbound._on_space_comment_deleted(event)
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]
    assert "already deleted" in caplog.text
    post = await db.fetchone("SELECT comment_count FROM space_posts WHERE id='p-a'", ())
    assert post["comment_count"] == 0


async def test_a_replayed_delete_of_a_deleted_post_is_debug_only(
    db, bus, inbound, caplog
):
    await _auth_space(db)
    event = _event(
        FederationEventType.SPACE_POST_DELETED,
        {"post_id": "p-a"},
        from_instance="peer-a",
        space_id="sp-auth",
    )
    await inbound._on_space_post_deleted(event)
    with caplog.at_level(logging.DEBUG):
        await inbound._on_space_post_deleted(event)
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]
    assert "already deleted" in caplog.text


async def test_an_edit_of_an_unknown_post_is_debug_only(db, bus, inbound, caplog):
    await _auth_space(db)
    with caplog.at_level(logging.DEBUG):
        await inbound._on_space_post_updated(
            _event(
                FederationEventType.SPACE_POST_UPDATED,
                {"id": "p-ghost", "content": "x"},
                from_instance="peer-a",
                space_id="sp-auth",
            )
        )
        await inbound._on_space_comment_updated(
            _event(
                FederationEventType.SPACE_COMMENT_UPDATED,
                {"id": "c-ghost", "content": "x"},
                from_instance="peer-a",
                space_id="sp-auth",
            )
        )
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]


async def test_without_a_roster_mirror_space_content_fails_closed(db, bus, caplog):
    """A stack wired without the roster mirror cannot bind an author, so
    it accepts no space post at all — never an unchecked one."""
    await _auth_space(db)
    bare = FederationInboundService(
        bus=bus,
        conversation_repo=SqliteConversationRepo(db),
        space_post_repo=SqliteSpacePostRepo(db),
        space_repo=SqliteSpaceRepo(db),
        user_repo=SqliteUserRepo(db),
    )
    with caplog.at_level(logging.WARNING):
        await bare._on_space_post_created(
            _event(
                FederationEventType.SPACE_POST_CREATED,
                {"id": "p-new", "author": "u-a", "type": "text", "content": "x"},
                from_instance="peer-a",
                space_id="sp-auth",
            )
        )
        await bare._on_space_post_deleted(
            _event(
                FederationEventType.SPACE_POST_DELETED,
                {"post_id": "p-a"},
                from_instance="peer-a",
                space_id="sp-auth",
            )
        )
        await bare._on_space_comment_added(
            _event(
                FederationEventType.SPACE_COMMENT_CREATED,
                {"post_id": "p-a", "comment_id": "c-n", "author": "u-a"},
                from_instance="peer-a",
                space_id="sp-auth",
            )
        )
        await bare._on_space_comment_deleted(
            _event(
                FederationEventType.SPACE_COMMENT_DELETED,
                {"comment_id": "c-a", "post_id": "p-a"},
                from_instance="peer-a",
                space_id="sp-auth",
            )
        )
    assert await db.fetchone("SELECT 1 FROM space_posts WHERE id='p-new'", ()) is None
    row = await db.fetchone("SELECT deleted FROM space_posts WHERE id='p-a'", ())
    assert row["deleted"] == 0
    assert "no space roster mirror wired" in caplog.text


async def test_a_moderated_comment_on_another_space_is_refused(
    db, bus, inbound, caplog
):
    await _auth_space(db)
    with caplog.at_level(logging.WARNING):
        await inbound._on_space_comment_deleted(
            _event(
                FederationEventType.SPACE_COMMENT_DELETED,
                {"comment_id": "c-a", "post_id": "p-a"},
                from_instance="peer-mod",
                space_id="sp-other",
            )
        )
    assert "is not in space sp-other" in caplog.text


async def test_space_post_created_keeps_the_image_urls(db, bus, inbound):
    """The outbound payload ships ``image_urls`` for a multi-image post; the
    receiver must keep them — the media-blob scope check looks the bytes up
    by them, and the feed renders from them. Capped at the feed maximum,
    strings only."""
    await db.enqueue(_SEED_SPACE_SQL, _seed_space_args("sp-img"))
    await _seat(db, "sp-img", "user-remote")
    await inbound._on_space_post_created(
        _event(
            FederationEventType.SPACE_POST_CREATED,
            {
                "id": "p-img",
                "author": "user-remote",
                "type": "image",
                "content": "",
                "image_urls": [
                    "api/media/a.webp",
                    7,
                    *[f"api/media/{n}.webp" for n in range(10)],
                ],
            },
            space_id="sp-img",
        )
    )
    got = await SqliteSpacePostRepo(db).get("p-img")
    assert got is not None
    urls = got[1].image_urls
    # The sender's file, by the name it takes here (``SpaceMediaNamer``).
    assert urls[0] == _here("sp-img", "a.webp")
    assert all(isinstance(u, str) for u in urls)
    assert len(urls) == FEED_POST_MAX_IMAGES


async def test_space_post_created_keeps_only_local_media_references(db, bus, inbound):
    """A received post's media references must look like a local upload
    (``api/media/<name>``); anything else is dropped before it is stored."""
    await db.enqueue(_SEED_SPACE_SQL, _seed_space_args("sp-ref"))
    await _seat(db, "sp-ref", "user-remote")
    await inbound._on_space_post_created(
        _event(
            FederationEventType.SPACE_POST_CREATED,
            {
                "id": "p-ref",
                "author": "user-remote",
                "type": "video",
                "content": "",
                "media_url": "../../outside.webm",
                "image_urls": [
                    "api/media/fine.webp",
                    "https://tracker.example/pixel.gif",
                    "api/media/.hidden",
                ],
            },
            space_id="sp-ref",
        )
    )
    got = await SqliteSpacePostRepo(db).get("p-ref")
    assert got is not None
    assert got[1].media_url is None
    assert got[1].image_urls == (_here("sp-ref", "fine.webp"),)


@pytest.mark.parametrize(
    ("value", "expired"),
    [
        (timedelta(minutes=-1), True),
        (timedelta(days=1), False),
        ("2000-01-01 00:00:00", True),  # naive → UTC
        ("2000-01-01T00:00:00Z", True),
        ("not a date", False),  # unparseable → existing handling
        ("", False),
        (None, False),
        (123, False),
    ],
)
def test_moment_expired(value, expired):
    if isinstance(value, timedelta):
        value = (datetime.now(UTC) + value).isoformat()
    assert _moment_expired(value) is expired


@pytest.mark.parametrize(
    ("new_content", "keeps"),
    [("still https://example.com/a here", True), ("link gone", False)],
)
async def test_space_post_updated_applies_the_card_rule(
    db, bus, inbound, new_content, keeps
):
    """A receiver clears the card exactly when the author's household does —
    from the content it already holds; it never re-fetches."""
    await db.enqueue(
        """INSERT INTO spaces(id, name, owner_instance_id, owner_username,
                              identity_public_key, space_type, join_mode)
           VALUES(?,?,?,?,?,?,?)""",
        (
            "sp-1",
            "Space 1",
            "peer-a",
            "owner",
            "aa" * 32,
            SpaceType.HOUSEHOLD.value,
            JoinMode.INVITE_ONLY.value,
        ),
    )
    repo = SqliteSpacePostRepo(db)
    await repo.save(
        "sp-1",
        Post(
            id="p-1",
            author="u",
            type=PostType.TEXT,
            created_at=datetime.now(UTC),
            content="see https://example.com/a",
            link_preview=LinkPreview(url="https://example.com/a", title="Card"),
        ),
    )
    await inbound._on_space_post_updated(
        _event(
            FederationEventType.SPACE_POST_UPDATED,
            {"id": "p-1", "content": new_content},
            space_id="sp-1",
        )
    )
    _, post = await repo.get("p-1")
    assert post.content == new_content
    assert (post.link_preview is not None) is keeps


# ─── Inbound edits that add a mention ────────────────────────────────────


async def _seed_mention_post(db, space_id, post_id, content):
    await _seed_mention_space(db, space_id)
    await SqliteSpacePostRepo(db).save(
        space_id,
        Post(
            id=post_id,
            author="user-remote",
            type=PostType.TEXT,
            created_at=datetime.now(UTC),
            content=content,
        ),
    )


async def test_inbound_space_post_update_carries_only_new_mentions(db, bus, inbound):
    """SPACE_POST_UPDATED: the receiving household diffs the stored body
    against the edited one on its own member view — @bob newly added
    counts; an edit that keeps him adds nobody; @dave never resolves."""
    await _seed_mention_post(db, "sp-eu", "p-eu", "hello")
    captured: list[PostEdited] = []
    bus.subscribe(PostEdited, captured.append)
    for content in ("hello @bob @dave", "hello again @bob"):
        await inbound._on_space_post_updated(
            _event(
                FederationEventType.SPACE_POST_UPDATED,
                {"id": "p-eu", "content": content},
                space_id="sp-eu",
            )
        )
    assert [[m.user_id for m in e.new_mentions] for e in captured] == [["u-bob"], []]


async def test_inbound_space_post_resend_upsert_carries_new_mentions(db, bus, inbound):
    """A SPACE_POST_CREATED re-send of an existing id is an edit — it is
    diffed against the stored body too."""
    await _seed_mention_post(db, "sp-rs", "p-rs", "plain")
    captured: list[PostEdited] = []
    bus.subscribe(PostEdited, captured.append)
    await inbound._on_space_post_created(
        _event(
            FederationEventType.SPACE_POST_CREATED,
            {
                "id": "p-rs",
                "author": "user-remote",
                "type": "text",
                "content": "plain, cc @bob",
            },
            space_id="sp-rs",
        )
    )
    assert [m.user_id for m in captured[0].new_mentions] == ["u-bob"]


async def test_inbound_space_comment_update_carries_only_new_mentions(db, bus, inbound):
    await _seed_mention_post(db, "sp-cu", "p-cu", "post")
    await SqliteSpacePostRepo(db).add_comment(
        Comment(
            id="c-cu",
            post_id="p-cu",
            author="user-remote",
            type=CommentType.TEXT,
            created_at=datetime.now(UTC),
            content="first",
        ),
        space_id="sp-cu",
    )
    captured: list[CommentUpdated] = []
    bus.subscribe(CommentUpdated, captured.append)
    await inbound._on_space_comment_updated(
        _event(
            FederationEventType.SPACE_COMMENT_UPDATED,
            {"id": "c-cu", "content": "@bob first"},
            space_id="sp-cu",
        )
    )
    await inbound._on_space_comment_updated(
        _event(
            FederationEventType.SPACE_COMMENT_UPDATED,
            {"id": "c-cu", "content": "@bob first (edited)"},
            space_id="sp-cu",
        )
    )
    assert [[m.user_id for m in e.new_mentions] for e in captured] == [["u-bob"], []]


async def test_inbound_dm_resolves_mentions_and_edit_diffs(db, bus, inbound):
    """DM_MESSAGE: mentions resolve against this household's seats; an
    ``edited_at`` re-fan carries only the mentions it newly adds."""
    await _seed_dm(db, "conv-men")
    created: list[DmMessageCreated] = []
    updated: list[DmMessageUpdated] = []
    bus.subscribe(DmMessageCreated, created.append)
    bus.subscribe(DmMessageUpdated, updated.append)
    base = {
        "conversation_id": "conv-men",
        "message_id": "m-men",
        "sender_user_id": "user-remote",
        "sender_display_name": "Alice",
        "recipient_user_ids": ["user-local"],
    }
    await inbound._on_dm_message(
        _event(FederationEventType.DM_MESSAGE, {**base, "content": "hi"})
    )
    await inbound._on_dm_message(
        _event(
            FederationEventType.DM_MESSAGE,
            {**base, "content": "hi @local", "edited_at": "2026-09-29T12:00:00+00:00"},
        )
    )
    await inbound._on_dm_message(
        _event(
            FederationEventType.DM_MESSAGE,
            {**base, "content": "hi @Local!", "edited_at": "2026-09-29T12:01:00+00:00"},
        )
    )
    assert created[0].mentions == ()
    assert [[m.user_id for m in u.new_mentions] for u in updated] == [
        ["user-local"],
        [],
    ]
    assert updated[0].sender_display_name == "Alice"

    await inbound._on_dm_message(
        _event(
            FederationEventType.DM_MESSAGE,
            {**base, "message_id": "m-men-2", "content": "@local look"},
        )
    )
    assert [m.user_id for m in created[-1].mentions] == ["user-local"]


async def test_inbound_moderator_edit_mentions_nobody(db, bus, inbound):
    """The host (a moderator) may edit a post by a member seated on another
    household, but that edit must not read as the author mentioning bob."""
    await _seed_mention_space(db, "sp-mod")
    await db.enqueue(
        "INSERT OR IGNORE INTO remote_instances(id, display_name,"
        " remote_identity_pk, key_self_to_remote, key_remote_to_self,"
        " remote_inbox_url, local_inbox_id, status, source)"
        " VALUES('peer-c', 'peer-c', ?, 'k1', 'k2', 'https://peer-c/wh',"
        " 'wh-peer-c', 'confirmed', 'manual')",
        ("00" * 32,),
    )
    await _seat(db, "sp-mod", "user-carol", instance_id="peer-c")
    await SqliteSpacePostRepo(db).save(
        "sp-mod",
        Post(
            id="p-mod",
            author="user-carol",
            type=PostType.TEXT,
            created_at=datetime.now(UTC),
            content="hello",
        ),
    )
    captured: list[PostEdited] = []
    bus.subscribe(PostEdited, captured.append)
    await inbound._on_space_post_updated(
        _event(
            FederationEventType.SPACE_POST_UPDATED,
            {"id": "p-mod", "content": "hello @bob"},
            space_id="sp-mod",
        )
    )
    assert len(captured) == 1  # the edit itself applies
    assert captured[0].post.content == "hello @bob"
    assert captured[0].new_mentions == ()


# ── v_44: an inline authority cert re-pins before the signature check ────


@pytest.mark.security
async def test_config_with_owner_cert_repins_a_lagging_member_first(db, bus, inbound):
    """A member that missed the rotation bundle still pins K1. The owner's
    next config is signed with K2 and carries the cert for K2 inside the
    signed ``space_meta``: the cert applies first, then the edit verifies."""
    from socialhome.authority_cert import sign_authority_cert
    from socialhome.crypto import derive_instance_id, generate_identity_keypair

    owner = generate_identity_keypair()
    owner_id = derive_instance_id(owner.public_key)
    k1 = generate_identity_keypair()
    k2 = generate_identity_keypair()
    await _seed_signed_space(
        db,
        space_id="sp-cert",
        owner_instance=owner_id,
        space_pub_hex=k1.public_key.hex(),
        seq=5,
    )
    _own_instance(inbound, "member-i")
    cert = sign_authority_cert(
        space_id="sp-cert",
        owner_instance_id=owner_id,
        owner_seed=owner.private_key,
        owner_pk_hex=owner.public_key.hex(),
        authority_pk_hex=k2.public_key.hex(),
        key_epoch=1,
    )
    await inbound._on_space_config_changed(
        _signed_cfg_event(
            space_id="sp-cert",
            from_instance=owner_id,
            owner_instance=owner_id,
            sequence=6,
            name="After rotation",
            seed=k2.private_key,
            extra_meta={"authority_cert": cert, "authority_key_epoch": 1},
        )
    )
    space = await SqliteSpaceRepo(db).get("sp-cert")
    assert (space.identity_public_key, space.authority_key_epoch) == (
        k2.public_key.hex(),
        1,
    )
    assert space.name == "After rotation"


@pytest.mark.security
async def test_config_with_a_forged_cert_changes_nothing(db, bus, inbound):
    from socialhome.authority_cert import sign_authority_cert
    from socialhome.crypto import derive_instance_id, generate_identity_keypair

    owner = generate_identity_keypair()
    owner_id = derive_instance_id(owner.public_key)
    k1 = generate_identity_keypair()
    evil = generate_identity_keypair()
    await _seed_signed_space(
        db,
        space_id="sp-forged",
        owner_instance=owner_id,
        space_pub_hex=k1.public_key.hex(),
        seq=5,
    )
    _own_instance(inbound, "member-i")
    forged = sign_authority_cert(
        space_id="sp-forged",
        owner_instance_id=owner_id,
        owner_seed=evil.private_key,
        owner_pk_hex=evil.public_key.hex(),
        authority_pk_hex=evil.public_key.hex(),
        key_epoch=1,
    )
    await inbound._on_space_config_changed(
        _signed_cfg_event(
            space_id="sp-forged",
            from_instance="b-i",
            owner_instance=owner_id,
            sequence=6,
            name="Hijacked",
            seed=evil.private_key,
            extra_meta={"authority_cert": forged},
        )
    )
    space = await SqliteSpaceRepo(db).get("sp-forged")
    assert space.identity_public_key == k1.public_key.hex()
    assert space.name == "Cfg Space"


async def _seeded_admin_stub(db, *, space_id, owner_instance, kp):
    from socialhome.infrastructure.key_manager import KeyManager

    await _seed_signed_space(
        db,
        space_id=space_id,
        owner_instance=owner_instance,
        space_pub_hex=kp.public_key.hex(),
        seq=5,
    )
    await db.enqueue(
        "UPDATE spaces SET delegated_admin_authority=1 WHERE id=?",
        (space_id,),
    )
    repo = SqliteSpaceRepo(db, key_manager=KeyManager(b"\x0c" * 32))
    await repo.set_space_seed(space_id, kp.private_key)
    return repo


async def test_owner_turning_delegation_off_clears_our_seed(db, bus, inbound):
    from socialhome.crypto import generate_space_keypair

    kp = generate_space_keypair()
    repo = await _seeded_admin_stub(
        db, space_id="sp-off", owner_instance="owner-i", kp=kp
    )
    inbound._space_repo = repo
    _own_instance(inbound, "admin-i")
    await inbound._on_space_config_changed(
        _signed_cfg_event(
            space_id="sp-off",
            from_instance="owner-i",
            owner_instance="owner-i",
            sequence=6,
            name="Off",
            seed=kp.private_key,
            features={"delegated_admin_authority": False},
        )
    )
    assert await repo.get_space_seed("sp-off") is None


async def test_features_applied_follows_the_dropped_seed(db, bus, inbound):
    """A follower of ``SpaceFeaturesApplied`` (the GFS-needed bell) sees the
    stored state AFTER the owner's off-flip dropped our seed — not a seat
    this household no longer holds."""
    from socialhome.crypto import generate_space_keypair

    kp = generate_space_keypair()
    repo = await _seeded_admin_stub(
        db, space_id="sp-off2", owner_instance="owner-i", kp=kp
    )
    inbound._space_repo = repo
    _own_instance(inbound, "admin-i")
    seen: list[bytes | None] = []

    async def _on_applied(event: SpaceFeaturesApplied) -> None:
        seen.append(await repo.get_space_seed(event.space_id))

    bus.subscribe(SpaceFeaturesApplied, _on_applied)
    await inbound._on_space_config_changed(
        _signed_cfg_event(
            space_id="sp-off2",
            from_instance="owner-i",
            owner_instance="owner-i",
            sequence=6,
            name="Off",
            seed=kp.private_key,
            features={"delegated_admin_authority": False},
        )
    )
    assert seen == [None]


async def test_a_co_admin_cannot_strip_our_seed_with_a_signed_off_flip(
    db, bus, inbound
):
    from socialhome.crypto import generate_space_keypair

    kp = generate_space_keypair()
    repo = await _seeded_admin_stub(
        db, space_id="sp-coadmin", owner_instance="owner-i", kp=kp
    )
    inbound._space_repo = repo
    _own_instance(inbound, "admin-i")
    await inbound._on_space_config_changed(
        _signed_cfg_event(
            space_id="sp-coadmin",
            from_instance="other-admin-i",
            owner_instance="owner-i",
            sequence=6,
            name="Off",
            seed=kp.private_key,
            features={"delegated_admin_authority": False},
        )
    )
    assert await repo.get_space_seed("sp-coadmin") == kp.private_key


async def test_config_changed_announces_the_applied_features(db, bus, inbound):
    """Followers of a space's config (e.g. the GFS channel service) react to
    the STORED result through ``SpaceFeaturesApplied`` — published only once
    the change was validated, pinned and saved."""
    kp = generate_space_keypair()
    await _seed_signed_space(
        db,
        space_id="sp-applied",
        owner_instance="owner-i",
        space_pub_hex=kp.public_key.hex(),
        seq=5,
    )
    applied: list[SpaceFeaturesApplied] = []
    bus.subscribe(SpaceFeaturesApplied, applied.append)
    _own_instance(inbound, "own-i")
    await inbound._on_space_config_changed(
        _signed_cfg_event(
            space_id="sp-applied",
            from_instance="owner-i",
            owner_instance="owner-i",
            sequence=9,
            name="Applied",
            seed=kp.private_key,
            features={**_OWNER_ONLY_FEATURES_ON},
        )
    )
    assert [e.space_id for e in applied] == ["sp-applied"]


# ── gfs_servers (migration 0093): the owner's signed GFS list ───────────────

_GS_OWNER_SEED = b"\x21" * 32
_GS_OWNER = derive_instance_id(ed25519_public_key(_GS_OWNER_SEED))


def _gfs_list(*gids: str, issued_at: int = 10, seed: bytes = _GS_OWNER_SEED):
    return sign_gfs_server_list(
        space_id="sp-gs",
        servers=tuple(
            GfsServer(
                gfs_instance_id=gid,
                inbox_url=f"https://{gid}.example",
                public_key=(gid.encode().hex() * 32)[:64],
                gfs_key_suite="ed25519",
                display_name=gid.upper(),
            )
            for gid in gids
        ),
        issued_at=issued_at,
        owner_seed=seed,
    )


async def _gs_config(db, inbound, *, from_instance, gfs_list, stored=None):
    kp = generate_space_keypair()
    await _seed_signed_space(
        db,
        space_id="sp-gs",
        owner_instance=_GS_OWNER,
        space_pub_hex=kp.public_key.hex(),
        seq=5,
    )
    if stored is not None:
        await SqliteSpaceRepo(db).set_gfs_servers("sp-gs", stored)
    _own_instance(inbound, "own-i")
    extra = {} if gfs_list is None else {"gfs_servers": gfs_list}
    await inbound._on_space_config_changed(
        _signed_cfg_event(
            space_id="sp-gs",
            from_instance=from_instance,
            owner_instance=_GS_OWNER,
            sequence=9,
            name="Changed",
            seed=kp.private_key,
            extra_meta=extra,
        )
    )
    space = await SqliteSpaceRepo(db).get("sp-gs")
    assert space.name == "Changed"  # the rest of the config applied
    return space.gfs_servers


@pytest.mark.parametrize("from_instance", [_GS_OWNER, "admin-i"])
async def test_config_changed_takes_the_owners_signed_gfs_list_from_anyone(
    db, bus, inbound, from_instance
):
    """The owner's own list applies whoever relays it — the owner, or a
    delegated admin carrying it in its signed config."""
    signed = _gfs_list("gfs-a", "gfs-b")
    got = await _gs_config(
        db, inbound, from_instance=from_instance, gfs_list=signed.to_wire()
    )
    assert got == signed


@pytest.mark.security
async def test_config_changed_ignores_a_gfs_list_signed_by_anyone_else(
    db, bus, inbound
):
    admin_list = _gfs_list("gfs-evil", seed=b"\x22" * 32)
    stored = _gfs_list("gfs-a", issued_at=5)
    got = await _gs_config(
        db,
        inbound,
        from_instance="admin-i",
        gfs_list=admin_list.to_wire(),
        stored=stored,
    )
    assert got == stored


@pytest.mark.security
async def test_config_changed_ignores_a_replayed_older_owner_list(db, bus, inbound):
    stored = _gfs_list("gfs-b", issued_at=20)
    older = _gfs_list("gfs-a", issued_at=10)
    got = await _gs_config(
        db, inbound, from_instance="admin-i", gfs_list=older.to_wire(), stored=stored
    )
    assert got == stored


@pytest.mark.parametrize(
    "bad",
    [
        "not an object",
        {"servers": []},
        {**_gfs_list("gfs-a").to_wire(), "gfs_servers_sig_suite": "future"},
        {**_gfs_list("gfs-a").to_wire(), "issued_at": 11},  # signature breaks
    ],
)
async def test_config_changed_ignores_a_malformed_gfs_list(db, bus, inbound, bad):
    stored = _gfs_list("gfs-b", issued_at=5)
    got = await _gs_config(
        db, inbound, from_instance=_GS_OWNER, gfs_list=bad, stored=stored
    )
    assert got == stored


async def test_config_changed_without_gfs_servers_keeps_the_stored_list(
    db, bus, inbound
):
    stored = _gfs_list("gfs-a")
    got = await _gs_config(
        db, inbound, from_instance=_GS_OWNER, gfs_list=None, stored=stored
    )
    assert got == stored


async def test_config_changed_owner_can_empty_the_list(db, bus, inbound):
    empty = _gfs_list(issued_at=11)
    got = await _gs_config(
        db,
        inbound,
        from_instance=_GS_OWNER,
        gfs_list=empty.to_wire(),
        stored=_gfs_list("gfs-a", issued_at=10),
    )
    assert got == empty
    assert got.servers() == ((), 0)


async def test_config_changed_ignores_an_owner_list_dated_far_ahead(db, bus, inbound):
    """A list more than a day ahead is refused, so a runaway counter can
    never make every later owner list look older."""
    far = int(datetime.now(UTC).timestamp() * 1000) + 2 * 86_400_000
    stored = _gfs_list("gfs-a", issued_at=5)
    got = await _gs_config(
        db,
        inbound,
        from_instance=_GS_OWNER,
        gfs_list=_gfs_list("gfs-b", issued_at=far).to_wire(),
        stored=stored,
    )
    assert got == stored


# ─── USER_UPDATED picture clearing (§CP.F2 name-only) ───────────────────


class _RecordingPictureRepo:
    def __init__(self) -> None:
        self.cleared: list[str] = []
        self.stored: list[str] = []

    async def set_user_picture(self, user_id, *, bytes_webp, hash, width, height):
        self.stored.append(user_id)

    async def clear_user_picture(self, user_id) -> None:
        self.cleared.append(user_id)


class _PlacingChildProtection:
    """Records ``on_remote_user_placed`` (§CP.F2)."""

    def __init__(self, *, fail: bool = False) -> None:
        self.placed: list[str] = []
        self._fail = fail

    def register_gate(self, gate) -> None:
        pass

    async def on_remote_user_placed(self, user_id: str) -> None:
        self.placed.append(user_id)
        if self._fail:
            raise RuntimeError("db down")


async def _user_updated_with(
    db, bus, extra: dict, *, cp: _PlacingChildProtection | None = None
) -> _RecordingPictureRepo:
    await _seed_peer(db, "peer-a", "ab" * 32)
    pics = _RecordingPictureRepo()
    service = FederationInboundService(
        bus=bus,
        conversation_repo=SqliteConversationRepo(db),
        space_post_repo=SqliteSpacePostRepo(db),
        space_repo=SqliteSpaceRepo(db),
        user_repo=SqliteUserRepo(db),
        profile_picture_repo=pics,
    )
    service._federation_service = _BindingFakeFederation({"peer-a": _PK_AB})
    if cp is not None:
        service.attach_child_protection(cp)  # type: ignore[arg-type]
    for _ in range(2):  # first sight, then an update of the known row
        await service._on_user_updated(
            _event(
                FederationEventType.USER_UPDATED,
                {
                    "user_id": derive_user_id(_PK_AB, "bob"),
                    "username": "bob",
                    "display_name": "Bob",
                    **extra,
                },
                from_instance="peer-a",
            )
        )
    return pics


async def test_first_sight_of_a_remote_user_tells_child_protection(db, bus):
    """§CP.F2: a guardian block on someone this household could not place
    yet starts covering their household now — once, on first sight."""
    cp = _PlacingChildProtection()
    await _user_updated_with(db, bus, {}, cp=cp)
    assert cp.placed == [derive_user_id(_PK_AB, "bob")]


async def test_user_updated_explicit_null_picture_clears_cached_bytes(db, bus):
    """A name-only ``USER_UPDATED`` (``picture_hash: null``, no bytes) drops
    the cached picture so ``/api/users/{id}/picture`` can't keep serving it."""
    pics = await _user_updated_with(db, bus, {"bio": None, "picture_hash": None})
    assert pics.cleared == [derive_user_id(_PK_AB, "bob")] * 2
    assert pics.stored == []


async def test_user_updated_without_picture_hash_key_keeps_cached_bytes(db, bus):
    """An older-shape payload that omits ``picture_hash`` says nothing about
    the picture — the cached bytes stay."""
    pics = await _user_updated_with(db, bus, {"bio": "hi"})
    assert pics.cleared == []
    assert pics.stored == []


async def test_user_updated_with_bytes_stores_them_instead_of_clearing(db, bus):
    buf = io.BytesIO()
    PILImage.new("RGB", (16, 16), color="green").save(buf, format="PNG")
    pics = await _user_updated_with(
        db,
        bus,
        {
            "picture_hash": None,
            "picture_webp_base64": base64.b64encode(buf.getvalue()).decode(),
        },
    )
    assert pics.stored == [derive_user_id(_PK_AB, "bob")] * 2
    assert pics.cleared == []


async def test_a_failing_placement_never_costs_the_upsert(db, bus):
    """The §CP.F2 placement is best effort: the user row (and the rest of the
    upsert) lands even when it raises."""
    cp = _PlacingChildProtection(fail=True)
    await _user_updated_with(db, bus, {"picture_hash": None}, cp=cp)
    row = await db.fetchone(
        "SELECT display_name FROM remote_users WHERE user_id=?",
        (derive_user_id(_PK_AB, "bob"),),
    )
    assert row["display_name"] == "Bob"
    assert cp.placed == [derive_user_id(_PK_AB, "bob")]


class _GfsMediaSink:
    """Stand-in for :class:`SpaceMediaGfsFetcher`: each described file is
    renamed ``sg-<name>`` (the reader's name); records what was localized
    and what was kept (only after the item was stored)."""

    def __init__(self):
        self.received: list[tuple] = []
        self.items: list[tuple] = []
        self.kept: list[dict] = []

    async def localize(
        self, space_id, raw_refs, media_urls, *, item_id, origin, hashes=None
    ):
        #: v_85 — the hash map the handler passed (by the author's names).
        self.hashes = hashes
        urls = [u for u in media_urls if u]
        if isinstance(raw_refs, dict):
            self.received.append((space_id, raw_refs, urls))
        self.items.append((item_id, origin))
        described = raw_refs if isinstance(raw_refs, dict) else {}
        names = {
            u.rsplit("/", 1)[-1]: "sg-" + u.rsplit("/", 1)[-1]
            for u in urls
            if u.rsplit("/", 1)[-1] in described
        }
        return SpaceMediaLocalization(names=names, refs=(object(),) if names else ())

    async def keep(self, loc, *, prefetch=True):
        self.kept.append(dict(loc.names))
        return []


async def test_space_post_media_refs_are_kept_for_a_gfs_fetch(db, bus, inbound):
    """v_80 — a post that reached a link-joined member carries ``media_refs``;
    the receiver keeps them (and prefetches) for the post's own files."""
    await db.enqueue(
        """INSERT INTO spaces(id, name, owner_instance_id, owner_username,
                              identity_public_key, space_type, join_mode)
           VALUES(?,?,?,?,?,?,?)""",
        ("sp-g", "S", "peer-a", "owner", "aa" * 32, "global", "open"),
    )
    await _seat(db, "sp-g", "user-remote")
    sink = _GfsMediaSink()
    inbound.attach_gfs_media(sink)
    refs = {"a.webp": {"blob_id": "a" * 64, "suite": "s", "epoch": 0, "size": 9}}
    await inbound._on_space_post_created(
        _event(
            FederationEventType.SPACE_POST_CREATED,
            {
                "id": "post-g",
                "author": "user-remote",
                "type": "image",
                "content": "pic",
                "image_urls": ["api/media/a.webp"],
                "media_refs": refs,
            },
            space_id="sp-g",
        )
    )
    assert sink.received == [("sp-g", refs, ["api/media/a.webp"])]
    # Named for the post and the household that delivered it (the
    # envelope's authenticated sender), and kept once the post is stored.
    assert sink.items == [("post-g", "peer-a")]
    assert sink.kept == [{"a.webp": "sg-a.webp"}]
    # #1309 re-review 1: the stored post shows the READER's name for the
    # file, so another member's item naming a.webp can never swap it.
    row = await db.fetchone(
        "SELECT image_urls_json FROM space_posts WHERE id = 'post-g'"
    )
    assert "api/media/sg-a.webp" in row["image_urls_json"]
    assert "api/media/a.webp" not in row["image_urls_json"]


async def test_a_picture_plus_link_card_post_keeps_its_media_refs(db, bus, inbound):
    """Regression (#1309 review A): the receiver allowed only the post's
    pictures, the sender described the link card's thumbnail too, and the
    larger descriptor was refused whole — all pictures lost. The receiver
    now allows exactly the files the post shows (``post_media_urls``)."""
    await db.enqueue(
        """INSERT INTO spaces(id, name, owner_instance_id, owner_username,
                              identity_public_key, space_type, join_mode)
           VALUES(?,?,?,?,?,?,?)""",
        ("sp-lc", "S", "peer-a", "owner", "aa" * 32, "global", "open"),
    )
    await _seat(db, "sp-lc", "user-remote")
    sink = _GfsMediaSink()
    inbound.attach_gfs_media(sink)
    entry = {"blob_id": "a" * 64, "suite": "s", "epoch": 0, "size": 9}
    refs = {"a.webp": entry, "card.webp": entry}
    await inbound._on_space_post_created(
        _event(
            FederationEventType.SPACE_POST_CREATED,
            {
                "id": "post-lc",
                "author": "user-remote",
                "type": "image",
                "content": "pic and a link https://example.org",
                "image_urls": ["api/media/a.webp"],
                "link_preview": {
                    "url": "https://example.org",
                    "title": "Example",
                    "thumbnail_url": "api/media/card.webp",
                },
                "media_refs": refs,
            },
            space_id="sp-lc",
        )
    )
    assert sink.received == [
        ("sp-lc", refs, ["api/media/a.webp", "api/media/card.webp"])
    ]


async def test_a_space_post_never_names_a_reserved_media_file(db, bus, inbound):
    """#1309 review B: a space post from another household naming a ``gm-``
    (moment media) or ``dm-`` (chat) file would show — and through the GFS
    cache re-publish — a file another path owns. Such references are
    dropped on receipt."""
    await db.enqueue(
        """INSERT INTO spaces(id, name, owner_instance_id, owner_username,
                              identity_public_key, space_type, join_mode)
           VALUES(?,?,?,?,?,?,?)""",
        ("sp-rs", "S", "peer-a", "owner", "aa" * 32, "global", "open"),
    )
    await _seat(db, "sp-rs", "user-remote")
    await inbound._on_space_post_created(
        _event(
            FederationEventType.SPACE_POST_CREATED,
            {
                "id": "post-rs",
                "author": "user-remote",
                "type": "image",
                "content": "pic",
                "media_url": "api/media/dm-chat.webp",
                "image_urls": ["api/media/gm-moment.webp", "api/media/a.webp"],
            },
            space_id="sp-rs",
        )
    )
    _sid, post = await SqliteSpacePostRepo(db).get("post-rs")
    assert post.media_url is None
    assert post.image_urls == (_here("sp-rs", "a.webp"),)


# ── v_85: hashed files take content names ─────────────────────────────────


def _sc_ref(space_id: str, h: str, name: str) -> str:
    return f"api/media/{space_content_media_name(space_id, h, name)}"


def _files(**hashes: str) -> dict:
    return {
        "files": {name.replace("_", "."): {"h": h} for name, h in hashes.items()},
        "files_suite": "sha256",
    }


async def _post(
    inbound, space_id, post_id, *, from_instance="peer-a", author="user-remote", **extra
):
    await inbound._on_space_post_created(
        _event(
            FederationEventType.SPACE_POST_CREATED,
            {
                "id": post_id,
                "author": author,
                "type": "image",
                "content": "",
                "image_urls": ["api/media/a.webp"],
                **extra,
            },
            space_id=space_id,
            from_instance=from_instance,
        )
    )
    got = await SqliteSpacePostRepo(db_of(inbound)).get(post_id)
    assert got is not None
    return got[1]


def db_of(inbound):
    return inbound._space_post_repo._db


async def test_a_hashed_posts_picture_takes_its_content_name(db, bus, inbound):
    await db.enqueue(_SEED_SPACE_SQL, _seed_space_args("sp-h"))
    await _seat(db, "sp-h", "user-remote")
    post = await _post(inbound, "sp-h", "p-h", **_files(a_webp="a" * 64))
    assert post.image_urls == (_sc_ref("sp-h", "a" * 64, "a.webp"),)


async def test_a_decoy_post_resolves_to_its_own_content(db, bus, inbound):
    """M's post names A's file name with M's own hash: M's post shows M's
    content name; A's post keeps A's."""
    await db.enqueue(_SEED_SPACE_SQL, _seed_space_args("sp-d"))
    await _seat(db, "sp-d", "user-remote")
    await _seat(db, "sp-d", "user-m", instance_id="peer-m")
    a_post = await _post(inbound, "sp-d", "p-a", **_files(a_webp="a" * 64))
    m_post = await _post(
        inbound,
        "sp-d",
        "p-m",
        from_instance="peer-m",
        author="user-m",
        **_files(a_webp="b" * 64),
    )
    assert a_post.image_urls == (_sc_ref("sp-d", "a" * 64, "a.webp"),)
    assert m_post.image_urls == (_sc_ref("sp-d", "b" * 64, "a.webp"),)
    held = await SqliteSpacePostRepo(db).get("p-a")
    assert held is not None and held[1].image_urls == a_post.image_urls


async def test_an_unknown_suite_falls_back_to_the_legacy_name(db, bus, inbound):
    await db.enqueue(_SEED_SPACE_SQL, _seed_space_args("sp-u"))
    await _seat(db, "sp-u", "user-remote")
    files = _files(a_webp="a" * 64)
    files["files_suite"] = "blake3"
    post = await _post(inbound, "sp-u", "p-u", **files)
    assert post.image_urls == (_here("sp-u", "a.webp"),)


async def test_a_legacy_post_keeps_its_sender_bound_name(db, bus, inbound):
    await db.enqueue(_SEED_SPACE_SQL, _seed_space_args("sp-l"))
    await _seat(db, "sp-l", "user-remote")
    post = await _post(inbound, "sp-l", "p-l")
    assert post.image_urls == (_here("sp-l", "a.webp"),)


@pytest.mark.parametrize(
    ("media_url", "files", "stored"),
    [
        # Hashed: the content name.
        (
            "api/media/c.webp",
            {"c.webp": "c" * 64},
            f"api/media/{space_content_media_name('sp-cm', 'c' * 64, 'c.webp')}",
        ),
        # Legacy: the sender's name, as before v_85.
        ("api/media/c.webp", None, "api/media/c.webp"),
        # A raw content name only a hash may produce: dropped.
        (
            f"api/media/{space_content_media_name('sp-cm', 'd' * 64, 'c.webp')}",
            None,
            None,
        ),
    ],
)
async def test_a_comments_picture_takes_its_content_name(
    db, bus, inbound, media_url, files, stored
):
    await db.enqueue(_SEED_SPACE_SQL, _seed_space_args("sp-cm"))
    await _seat(db, "sp-cm", "user-remote")
    await _post(inbound, "sp-cm", "p-cm")
    payload = {
        "space_id": "sp-cm",
        "post_id": "p-cm",
        "comment_id": "c-cm",
        "author": "user-remote",
        "type": "image",
        "content": "",
        "media_url": media_url,
    }
    if files:
        payload.update(_files(**{k.replace(".", "_"): v for k, v in files.items()}))
    await inbound._on_space_comment_added(
        _event(FederationEventType.SPACE_COMMENT_CREATED, payload)
    )
    row = await db.fetchone(
        "SELECT media_url FROM space_post_comments WHERE id=?", ("c-cm",)
    )
    assert row is not None and row["media_url"] == stored


async def test_a_space_posts_hash_map_reaches_the_gfs_namer(db, bus, inbound):
    """v_85: a hashed picture the post also describes keeps its one content
    name — the GFS namer gets the map the envelope's signature vouches for."""
    await db.enqueue(
        """INSERT INTO spaces(id, name, owner_instance_id, owner_username,
                              identity_public_key, space_type, join_mode)
           VALUES(?,?,?,?,?,?,?)""",
        ("sp-h", "S", "peer-a", "owner", "aa" * 32, "global", "open"),
    )
    await _seat(db, "sp-h", "user-remote")
    sink = _GfsMediaSink()
    inbound.attach_gfs_media(sink)
    refs = {"a.webp": {"blob_id": "a" * 64, "suite": "s", "epoch": 0, "size": 9}}
    await inbound._on_space_post_created(
        _event(
            FederationEventType.SPACE_POST_CREATED,
            {
                "id": "post-h",
                "author": "user-remote",
                "type": "image",
                "content": "pic",
                "image_urls": ["api/media/a.webp"],
                "media_refs": refs,
                "files": {"a.webp": {"h": "a" * 64}},
                "files_suite": "sha256",
            },
            space_id="sp-h",
        )
    )
    assert {n: fh.h for n, fh in sink.hashes.items()} == {"a.webp": "a" * 64}


# ─── Registry tripwire: a SPACE_MEDIA_BLOB lands for every field ─────────


class _Rows:
    """Fake repos holding one synthetic item of each space item type."""

    def __init__(self, space_id: str) -> None:
        self.space_id = space_id
        self.objects = {
            r: synthetic_object(r, item_id=f"id-{r}", space_id=space_id)
            for r in SPACE_MEDIA_ITEMS
        }
        # A bazaar listing rides a BAZAAR wrapper post of the same id.
        self.wrapper = Post(
            id="id-bazaar",
            author="u",
            type=PostType.BAZAAR,
            created_at=datetime(2026, 1, 1, tzinfo=UTC),
        )
        self.parent = Post(
            id="post-1",
            author="u",
            type=PostType.TEXT,
            created_at=datetime(2026, 1, 1, tzinfo=UTC),
        )

    async def get(self, item_id):  # posts + pages
        if item_id == "id-posts":
            return self.space_id, self.objects["posts"]
        if item_id == "id-bazaar":
            return self.space_id, self.wrapper
        if item_id == "post-1":
            return self.space_id, self.parent
        return None

    async def get_comment(self, item_id):
        return self.objects["comments"] if item_id == "id-comments" else None

    async def get_listing(self, item_id):
        return self.objects["bazaar"] if item_id == "id-bazaar" else None

    async def get_item(self, item_id):
        return self.objects["gallery"] if item_id == "id-gallery" else None

    async def get_album(self, album_id):
        return SimpleNamespace(space_id=self.space_id)

    async def get_event(self, item_id):
        if item_id == "id-calendar":
            return self.space_id, self.objects["calendar"]
        return None

    async def get_moderation_item(self, item_id):
        return None


class _Pages:
    def __init__(self, rows: _Rows) -> None:
        self._rows = rows

    async def get(self, item_id):
        return self._rows.objects["pages"] if item_id == "id-pages" else None


@pytest.mark.parametrize("resource", sorted(SPACE_MEDIA_ITEMS))
async def test_a_space_media_blob_lands_for_every_registered_field(
    bus, tmp_path, resource
):
    rows = _Rows("sp-reg")
    service = FederationInboundService(
        bus=bus,
        conversation_repo=MagicMock(),
        space_post_repo=rows,
        space_repo=rows,
        user_repo=MagicMock(),
        media_dir=tmp_path,
        gallery_repo=rows,
        bazaar_repo=rows,
        space_calendar_repo=rows,
        page_repo=_Pages(rows),
    )
    for url in expected_urls(resource, stored_only=True):
        name = media_basename(url)
        assert (
            await service._space_media_in_scope(
                space_id="sp-reg",
                correlation_id=f"id-{resource}",
                filename=name,
                known_only=True,
                sent=name,
            )
            is None
        ), url
    assert (
        await service._space_media_in_scope(
            space_id="sp-reg",
            correlation_id=f"id-{resource}",
            filename="not-shown.webp",
            known_only=True,
            sent="not-shown.webp",
        )
        is not None
    )


async def test_a_routed_write_held_for_its_parent_is_charged_to_its_origin(inbound):
    """A ``SPACE_ROUTED`` inner reaches the handlers with ``from_instance`` =
    the route's origin-signed ``path[0]`` (as ``SpaceRoutedHandler``
    synthesises it), never the mesh relay that passed it on. So the
    per-parent share (16 of 64) is charged to each origin: one relay
    carrying two members' comments for one post holds both members' 16."""
    inbound._pending_parents = PendingParentBuffer()
    inbound._federation_service = SimpleNamespace(replay_held=lambda *_a, **_k: None)

    def _routed(origin: str, n: int) -> FederationEvent:
        return FederationEvent(
            msg_id=f"m-{origin}-{n}",
            event_type=FederationEventType.SPACE_COMMENT_CREATED,
            from_instance=origin,
            to_instance="self",
            timestamp=datetime.now(UTC).isoformat(),
            payload={"id": f"c-{origin}-{n}", "post_id": "p-1"},
            space_id="sp-1",
            epoch=0,
            routed_path=[origin, "relay.home", "self"],
        )

    def _hold(origin: str, n: int) -> bool:
        return inbound._hold_for_parent(
            _routed(origin, n),
            "sp-1",
            PARENT_POST,
            "p-1",
            what="comment",
            row_id=f"c-{origin}-{n}",
        )

    for origin in ("origin-a.home", "origin-b.home"):
        assert all(_hold(origin, n) for n in range(DEFAULT_MAX_PER_KEY_PER_SENDER))
    assert len(inbound._pending_parents) == 2 * DEFAULT_MAX_PER_KEY_PER_SENDER
    # Each origin's own share is full; the relay was never charged.
    assert not _hold("origin-a.home", DEFAULT_MAX_PER_KEY_PER_SENDER)
    assert _hold("origin-c.home", 0)


# ── A remote delete frees the files the item showed ──────────────────────


async def _media_inbound(db, bus, tmp_path):
    media_dir = tmp_path / "media"
    media_dir.mkdir()
    service = FederationInboundService(
        bus=bus,
        conversation_repo=SqliteConversationRepo(db),
        space_post_repo=SqliteSpacePostRepo(db),
        space_repo=SqliteSpaceRepo(db),
        user_repo=SqliteUserRepo(db),
        space_remote_member_repo=SqliteSpaceRemoteMemberRepo(db),
        media_dir=media_dir,
    )
    service.attach_media_references(SqliteMediaReferenceRepo(db))
    return service, media_dir


async def test_a_remote_post_delete_frees_the_posts_picture_and_row(
    db, bus, two_spaces, tmp_path
):
    """A remote delete frees the post's GFS reader copy and its
    ``space_media_refs`` row right away, not at the next orphan sweep."""
    inbound, media_dir = await _media_inbound(db, bus, tmp_path)
    copy = "sg-" + "a7" * 20 + ".webp"
    (media_dir / copy).write_bytes(b"x")
    await db.enqueue(
        "UPDATE space_posts SET type='image', media_url=? WHERE id='post-b'",
        (f"api/media/{copy}",),
    )
    await db.enqueue(
        "INSERT INTO space_media_refs(local_name, filename, space_id, blob_id,"
        " suite, epoch, size, scope, addr_suite, item_id, origin) VALUES(?,"
        " 'f.webp', 'sp-b', ?, 'aesgcm-256-pad-det', 1, 10, 'space', 'sm1',"
        " 'post-b', 'o')",
        (copy, "c" * 64),
    )
    await inbound._on_space_post_deleted(
        _event(
            FederationEventType.SPACE_POST_DELETED,
            {"post_id": "post-b", "moderated_by": "u-a"},
            space_id="sp-b",
        )
    )
    assert (await _post_row(db, "post-b"))["deleted"] == 1
    assert await db.fetchall("SELECT local_name FROM space_media_refs") == []
    assert not (media_dir / copy).exists()


async def _remote_comment_delete(db, bus, tmp_path, name: str, *, described: bool):
    inbound, media_dir = await _media_inbound(db, bus, tmp_path)
    (media_dir / name).write_bytes(b"x")
    await db.enqueue(
        "UPDATE space_post_comments SET type='image', media_url=? WHERE id='cmt-b'",
        (f"api/media/{name}",),
    )
    if described:
        await db.enqueue(
            "INSERT INTO space_media_refs(local_name, filename, space_id, blob_id,"
            " suite, epoch, size, scope, addr_suite, item_id, origin) VALUES(?,"
            " 'f.webp', 'sp-b', ?, 'aesgcm-256-pad-det', 1, 10, 'space', 'sm1',"
            " 'cmt-b', 'o')",
            (name, "d" * 64),
        )
    await inbound._on_space_comment_deleted(
        _event(
            FederationEventType.SPACE_COMMENT_DELETED,
            {"comment_id": "cmt-b", "post_id": "post-b"},
            space_id="sp-b",
        )
    )
    assert (await _comment_row(db, "cmt-b"))["deleted"] == 1
    return media_dir / name


async def test_a_remote_comment_delete_frees_the_comments_gfs_copy(
    db, bus, two_spaces, tmp_path
):
    pic = await _remote_comment_delete(
        db, bus, tmp_path, "sg-" + "b8" * 20 + ".webp", described=True
    )
    assert not pic.exists()
    assert await db.fetchall("SELECT 1 FROM space_media_refs") == []


async def test_a_remote_comment_delete_never_frees_a_name_its_sender_chose(
    db, bus, two_spaces, tmp_path
):
    """A comment keeps its sender's name for its picture, so a member could
    name a file in flight here (a blob whose row has not landed) and delete
    the comment to have it removed: that file stays for the orphan sweep."""
    pic = await _remote_comment_delete(
        db, bus, tmp_path, "sd-" + "c9" * 20 + ".webp", described=False
    )
    assert pic.exists()


async def test_a_replayed_remote_post_delete_frees_nothing_again(
    db, bus, two_spaces, tmp_path
):
    """A deleted post keeps its picture list on the row; a replay of its
    delete must not run the cleanup over those names again (a file that
    landed since under the same content name would go) — the authorship
    gate drops a delete of a post already deleted."""
    inbound, media_dir = await _media_inbound(db, bus, tmp_path)
    await db.enqueue(
        "UPDATE space_posts SET type='image', deleted=1, image_urls_json=?"
        " WHERE id='post-b'",
        ('["api/media/late.webp"]',),
    )
    (media_dir / "late.webp").write_bytes(b"x")
    await inbound._on_space_post_deleted(
        _event(
            FederationEventType.SPACE_POST_DELETED,
            {"post_id": "post-b", "moderated_by": "u-a"},
            space_id="sp-b",
        )
    )
    assert (media_dir / "late.webp").exists()
