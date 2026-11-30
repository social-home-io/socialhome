"""Coverage fill for :class:`FederationInboundService`.

Exercises handlers that end-to-end tests leave untouched: comment
updated/deleted, member-profile updated, USER_* events, SPACE_REPORT
fallback. Each test calls the handler directly with a mock repo stack.
"""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from socialhome.domain.conversation import ConversationType
from socialhome.domain.events import (
    CommentDeleted,
    CommentUpdated,
    SpaceMemberProfileUpdated,
    UserStatusChanged,
)
from socialhome.domain.federation import FederationEventType
from socialhome.domain.post import Comment, CommentType, Post, PostType
from socialhome.domain.space import SpaceFeatures, SpaceMember
from socialhome.services.federation_inbound_service import FederationInboundService


class _RecordingBus:
    def __init__(self) -> None:
        self.events: list = []

    async def publish(self, event) -> None:
        self.events.append(event)


def _evt(
    event_type: str,
    payload: dict,
    *,
    from_instance: str = "peer-1",
    space_id: str | None = None,
):
    return SimpleNamespace(
        event_type=event_type,
        payload=payload,
        from_instance=from_instance,
        space_id=space_id,
        timestamp=None,
    )


@pytest.fixture
def svc():
    bus = _RecordingBus()
    convo = AsyncMock()
    # The inbound DM handler now calls
    # ``save_message_returning_created`` (race-safe insert detection).
    # AsyncMock's default return shape is a MagicMock, which won't
    # unpack — give it a real 2-tuple so the handler sees ``created=
    # True`` and publishes ``DmMessageCreated`` as the old peek-then-
    # save path used to.
    convo.save_message_returning_created.return_value = (object(), True)
    # A plain DM conversation — never a system chat (household / space),
    # which every DM handler refuses.
    convo.get.return_value = SimpleNamespace(
        is_system=False, federates_as_dm=True, type=ConversationType.DM, id="c"
    )
    sp_post = AsyncMock()
    # A live post / comment by ``u`` in ``sp`` — the §24.11 authorship
    # pre-read resolves the row's owner before any edit or delete.
    sp_post.get.return_value = (
        "sp",
        Post(id="p", author="u", type=PostType.TEXT, created_at=None, content="x"),
    )
    sp_post.get_comment.return_value = Comment(
        id="c", post_id="p", author="u", type=CommentType.TEXT, created_at=None
    )
    sp_repo = AsyncMock()
    user_repo = AsyncMock()
    user_repo.get_by_user_id.return_value = None
    # Every user the tests name is homed on the sending household.
    user_repo.get_instance_for_user.return_value = "peer-1"
    report_svc = AsyncMock()
    # ``u`` holds a live seat on the sending household.
    seats = AsyncMock()
    seats.get.return_value = SimpleNamespace(role="member", tombstoned=False)
    seats.list_for_instance.return_value = []
    # ...and under no other household.
    seats.list_live_instances_of_user.return_value = {"peer-1"}
    s = FederationInboundService(
        bus=bus,  # type: ignore[arg-type]
        conversation_repo=convo,
        space_post_repo=sp_post,
        space_repo=sp_repo,
        user_repo=user_repo,
        report_service=report_svc,
        space_remote_member_repo=seats,
    )
    return SimpleNamespace(
        svc=s,
        bus=bus,
        convo=convo,
        sp_post=sp_post,
        sp_repo=sp_repo,
        user_repo=user_repo,
        report_svc=report_svc,
    )


# ── DM ──────────────────────────────────────────────────────────────


def _seat_dm_sender(svc) -> None:
    """``u`` is user ``u`` of ``peer-1``, seated in conversation ``c``."""
    svc.user_repo.get_instance_for_user.return_value = "peer-1"
    svc.user_repo.get_remote.return_value = SimpleNamespace(
        instance_id="peer-1", remote_username="u"
    )
    svc.convo.list_remote_members.return_value = [
        SimpleNamespace(instance_id="peer-1", remote_username="u", user_id=None)
    ]
    svc.convo.get_message.return_value = SimpleNamespace(
        conversation_id="c", sender_user_id="u"
    )


async def test_dm_message_missing_fields_noops(svc):
    await svc.svc._on_dm_message(_evt("DM_MESSAGE", {}))
    svc.convo.save_message_returning_created.assert_not_awaited()
    assert svc.bus.events == []


async def test_dm_message_bad_type_falls_back_to_text(svc):
    _seat_dm_sender(svc)
    svc.convo.get_message.return_value = None
    await svc.svc._on_dm_message(
        _evt(
            "DM_MESSAGE",
            {
                "conversation_id": "c",
                "message_id": "m",
                "sender_user_id": "u",
                "content": "hi",
                "type": "bogus",
                "recipient_user_ids": ["r1"],
            },
        ),
    )
    svc.convo.save_message_returning_created.assert_awaited_once()


async def test_dm_deleted_missing_id_noops(svc):
    await svc.svc._on_dm_deleted(_evt("DM_MESSAGE_DELETED", {}))
    svc.convo.soft_delete_message.assert_not_awaited()


async def test_dm_deleted_happy_path(svc):
    _seat_dm_sender(svc)
    await svc.svc._on_dm_deleted(
        _evt("DM_MESSAGE_DELETED", {"message_id": "m"}),
    )
    svc.convo.soft_delete_message.assert_awaited_once_with("m")


async def test_dm_reaction_missing_fields(svc):
    await svc.svc._on_dm_reaction(_evt("DM_MESSAGE_REACTION", {}))
    svc.convo.add_reaction.assert_not_awaited()


async def test_dm_reaction_add_and_remove(svc):
    _seat_dm_sender(svc)
    await svc.svc._on_dm_reaction(
        _evt(
            "DM_MESSAGE_REACTION",
            {"message_id": "m", "user_id": "u", "emoji": "🎉"},
        ),
    )
    svc.convo.add_reaction.assert_awaited_once()
    await svc.svc._on_dm_reaction(
        _evt(
            "DM_MESSAGE_REACTION",
            {
                "message_id": "m",
                "user_id": "u",
                "emoji": "🎉",
                "action": "remove",
            },
        ),
    )
    svc.convo.remove_reaction.assert_awaited_once()


# ── Space post ──────────────────────────────────────────────────────


async def test_space_post_created_missing_space_noops(svc):
    await svc.svc._on_space_post_created(_evt("SPACE_POST_CREATED", {}))
    svc.sp_post.save.assert_not_awaited()


async def test_space_post_created_missing_author_noops(svc):
    await svc.svc._on_space_post_created(
        _evt("SPACE_POST_CREATED", {"id": "p"}, space_id="sp"),
    )
    svc.sp_post.save.assert_not_awaited()


async def test_space_post_updated_missing_id(svc):
    await svc.svc._on_space_post_updated(
        _evt(FederationEventType.SPACE_POST_UPDATED, {})
    )
    svc.sp_post.edit.assert_not_awaited()


async def test_space_post_deleted_missing_id(svc):
    await svc.svc._on_space_post_deleted(
        _evt(FederationEventType.SPACE_POST_DELETED, {})
    )
    svc.sp_post.soft_delete.assert_not_awaited()


async def test_space_post_deleted_happy_path(svc):
    # An OPEN space: the delete is judged by authorship alone.
    svc.sp_repo.get.return_value = SimpleNamespace(
        owner_instance_id="host", features=SpaceFeatures()
    )
    await svc.svc._on_space_post_deleted(
        _evt(
            FederationEventType.SPACE_POST_DELETED,
            {"post_id": "p", "moderated_by": "admin"},
            space_id="sp",
        ),
    )
    svc.sp_post.soft_delete.assert_awaited_once()


async def test_a_post_delete_naming_two_rows_deletes_neither(svc):
    """``content_row_id``: the delete read ``post_id`` first and the edit
    ``id`` first, so ``{id: A, post_id: B}`` edited A but deleted B."""
    svc.sp_repo.get.return_value = SimpleNamespace(
        owner_instance_id="host", features=SpaceFeatures()
    )
    for payload in ({"id": "p-A", "post_id": "p-B"}, {"post_id": 7}):
        await svc.svc._on_space_post_deleted(
            _evt(FederationEventType.SPACE_POST_DELETED, payload, space_id="sp"),
        )
        await svc.svc._on_space_post_updated(
            _evt(
                FederationEventType.SPACE_POST_UPDATED,
                {**payload, "content": "x"},
                space_id="sp",
            ),
        )
    svc.sp_post.soft_delete.assert_not_awaited()
    svc.sp_post.edit.assert_not_awaited()


@pytest.mark.parametrize(
    ("first", "alias"),
    [("c-A", "c-B"), (7, "c")],
)
async def test_a_comment_naming_two_rows_writes_neither(svc, first, alias):
    """Created read ``comment_id`` first, updated ``id`` first. The held
    comment is there (an edit / delete of it would pass), so only the row
    id decides — and the honest shape still goes through."""
    held = Comment(
        id="c",
        post_id="p",
        author="u",
        type=CommentType.TEXT,
        created_at=datetime.now(UTC),
        content="hi",
    )
    svc.sp_repo.get.return_value = SimpleNamespace(
        owner_instance_id="host", features=SpaceFeatures()
    )
    body = {"post_id": "p", "content": "x", "author": "u"}

    async def _run(ids: dict) -> None:
        svc.sp_post.get_comment.return_value = None
        await svc.svc._on_space_comment_added(
            _evt(
                FederationEventType.SPACE_COMMENT_CREATED,
                {**body, **ids},
                space_id="sp",
            )
        )
        svc.sp_post.get_comment.return_value = held
        await svc.svc._on_space_comment_updated(
            _evt(
                FederationEventType.SPACE_COMMENT_UPDATED,
                {**body, **ids},
                space_id="sp",
            )
        )
        await svc.svc._on_space_comment_deleted(
            _evt(
                FederationEventType.SPACE_COMMENT_DELETED,
                {**body, **ids},
                space_id="sp",
            )
        )

    await _run({"id": first, "comment_id": alias})
    svc.sp_post.add_comment.assert_not_awaited()
    svc.sp_post.edit_comment.assert_not_awaited()
    svc.sp_post.soft_delete_comment.assert_not_awaited()
    # The honest shape: both keys name the one comment.
    await _run({"id": "c", "comment_id": "c"})
    svc.sp_post.add_comment.assert_awaited_once()
    svc.sp_post.edit_comment.assert_awaited_once()
    svc.sp_post.soft_delete_comment.assert_awaited_once()


async def test_space_comment_added_missing_fields(svc):
    await svc.svc._on_space_comment_added(
        _evt(FederationEventType.SPACE_COMMENT_CREATED, {})
    )
    svc.sp_post.add_comment.assert_not_awaited()


async def test_space_comment_added_bad_type_falls_back(svc):
    svc.sp_post.get_comment.return_value = None  # not held yet
    await svc.svc._on_space_comment_added(
        _evt(
            FederationEventType.SPACE_COMMENT_CREATED,
            {
                "post_id": "p",
                "comment_id": "c",
                "author": "u",
                "type": "bogus",
                "content": "hi",
            },
            space_id="sp",
        ),
    )
    svc.sp_post.add_comment.assert_awaited_once()


async def test_space_comment_updated_missing_fields(svc):
    await svc.svc._on_space_comment_updated(
        _evt(FederationEventType.SPACE_COMMENT_UPDATED, {})
    )
    svc.sp_post.edit_comment.assert_not_awaited()


async def test_space_comment_updated_happy_path(svc):
    from datetime import datetime

    fake_comment = Comment(
        id="c",
        post_id="p",
        author="u",
        type=CommentType.TEXT,
        created_at=datetime.now(UTC),
        content="hi",
    )
    svc.sp_post.get_comment.return_value = fake_comment
    await svc.svc._on_space_comment_updated(
        _evt(
            FederationEventType.SPACE_COMMENT_UPDATED,
            {"comment_id": "c", "content": "new"},
            space_id="sp",
        ),
    )
    svc.sp_post.edit_comment.assert_awaited_once_with(
        "c", "new", space_id="sp", edited_at=None
    )
    assert any(isinstance(e, CommentUpdated) for e in svc.bus.events)


async def test_space_comment_updated_missing_refreshed_noops(svc):
    svc.sp_post.get_comment.return_value = None
    await svc.svc._on_space_comment_updated(
        _evt(
            FederationEventType.SPACE_COMMENT_UPDATED,
            {"comment_id": "c", "content": "x"},
        ),
    )
    assert svc.bus.events == []


async def test_space_comment_deleted_missing_fields(svc):
    await svc.svc._on_space_comment_deleted(
        _evt(FederationEventType.SPACE_COMMENT_DELETED, {})
    )
    svc.sp_post.soft_delete_comment.assert_not_awaited()


async def test_space_comment_deleted_happy_path(svc):
    await svc.svc._on_space_comment_deleted(
        _evt(
            FederationEventType.SPACE_COMMENT_DELETED,
            {"post_id": "p", "comment_id": "c"},
            space_id="sp",
        ),
    )
    svc.sp_post.soft_delete_comment.assert_awaited_once()
    svc.sp_post.decrement_comment_count.assert_awaited_once()
    assert any(isinstance(e, CommentDeleted) for e in svc.bus.events)


# ── Space report ────────────────────────────────────────────────────


async def test_space_report_no_service_noops():
    """When report_service is None, handler logs and returns."""
    bus = _RecordingBus()
    s = FederationInboundService(
        bus=bus,  # type: ignore[arg-type]
        conversation_repo=AsyncMock(),
        space_post_repo=AsyncMock(),
        space_repo=AsyncMock(),
        user_repo=AsyncMock(),
        report_service=None,
    )
    await s._on_space_report(
        _evt("SPACE_REPORT", {"target_type": "post"}),
    )


async def test_space_report_with_service(svc):
    await svc.svc._on_space_report(
        _evt(
            "SPACE_REPORT",
            {
                "reporter_user_id": "r",
                "target_type": "post",
                "target_id": "p",
                "category": "spam",
                "notes": "x",
            },
        ),
    )
    svc.report_svc.create_report_from_remote.assert_awaited_once()


async def test_space_report_passes_the_routing_space(svc):
    await svc.svc._on_space_report(
        _evt(
            "SPACE_REPORT",
            {
                "reporter_user_id": "r",
                "target_type": "post",
                "target_id": "p",
                "category": "spam",
                "notes": 5,  # not a string → dropped
                "space_id": "sp1",
                "reporter_instance_id": "",
            },
            space_id="sp1",
        ),
    )
    kw = svc.report_svc.create_report_from_remote.await_args.kwargs
    assert kw["space_id"] == "sp1"
    assert kw["notes"] is None
    assert kw["origin_instance_id"] is None


async def test_space_report_routing_payload_space_mismatch_dropped(svc):
    await svc.svc._on_space_report(
        _evt(
            "SPACE_REPORT",
            {
                "reporter_user_id": "r",
                "target_type": "post",
                "target_id": "p",
                "category": "spam",
                "space_id": "sp-other",
            },
            space_id="sp1",
        ),
    )
    svc.report_svc.create_report_from_remote.assert_not_awaited()


def _decided(**over):
    p = {
        "space_id": "sp1",
        "target_type": "post",
        "target_id": "p",
        "reporter_user_id": "r",
        "decision": "resolved",
        "decided_by": "mod",
    }
    p.update(over)
    return _evt("SPACE_REPORT_DECIDED", p, space_id="sp1")


async def test_report_decided_from_content_authority_is_applied(svc, monkeypatch):
    a = svc.svc._authorship
    monkeypatch.setattr(type(a), "has_content_authority", AsyncMock(return_value=True))
    monkeypatch.setattr(type(a), "moderates_as", AsyncMock(return_value=True))
    await svc.svc._on_space_report_decided(_decided())
    kw = svc.report_svc.apply_remote_decision.await_args.kwargs
    assert kw == {
        "space_id": "sp1",
        "target_type": "post",
        "target_id": "p",
        "reporter_user_id": "r",
        "decision": "resolved",
        "decided_by": "mod",
    }


async def test_report_decided_without_authority_is_refused(svc, monkeypatch):
    a = svc.svc._authorship
    monkeypatch.setattr(type(a), "has_content_authority", AsyncMock(return_value=True))
    monkeypatch.setattr(type(a), "moderates_as", AsyncMock(return_value=False))
    await svc.svc._on_space_report_decided(_decided())
    monkeypatch.setattr(type(a), "has_content_authority", AsyncMock(return_value=False))
    await svc.svc._on_space_report_decided(_decided())
    # No decider / no space: dropped before any lookup.
    await svc.svc._on_space_report_decided(_decided(decided_by=""))
    await svc.svc._on_space_report_decided(
        _evt("SPACE_REPORT_DECIDED", {"decided_by": "m"})
    )
    svc.report_svc.apply_remote_decision.assert_not_awaited()


async def test_report_decided_without_report_service_or_roster_noops():
    s = FederationInboundService(
        bus=_RecordingBus(),  # type: ignore[arg-type]
        conversation_repo=AsyncMock(),
        space_post_repo=AsyncMock(),
        space_repo=AsyncMock(),
        user_repo=AsyncMock(),
        report_service=None,
    )
    await s._on_space_report_decided(_decided())
    report_svc = AsyncMock()
    s2 = FederationInboundService(
        bus=_RecordingBus(),  # type: ignore[arg-type]
        conversation_repo=AsyncMock(),
        space_post_repo=AsyncMock(),
        space_repo=AsyncMock(),
        user_repo=AsyncMock(),
        report_service=report_svc,
    )
    await s2._on_space_report_decided(_decided())  # no roster mirror: fail closed
    report_svc.apply_remote_decision.assert_not_awaited()


def _answered(**over):
    p = {
        "space_id": "sp1",
        "target_type": "post",
        "target_id": "p",
        "reporter_user_id": "r",
    }
    p.update(over)
    return _evt("SPACE_REPORT_ANSWERED", p, space_id="sp1", from_instance="host-1")


async def test_report_answered_passes_the_sender_and_the_key(svc):
    """v_71 — the handler hands the AUTHENTICATED sender to the service,
    which admits only the space's host (``apply_report_answer``)."""
    await svc.svc._on_space_report_answered(_answered())
    kw = svc.report_svc.apply_report_answer.await_args.kwargs
    assert kw == {
        "sender": "host-1",
        "space_id": "sp1",
        "target_type": "post",
        "target_id": "p",
        "reporter_user_id": "r",
    }


async def test_report_answered_without_a_space_or_service_is_dropped(svc):
    # Routing / payload space disagree, or no space at all.
    await svc.svc._on_space_report_answered(_answered(space_id="sp-other"))
    await svc.svc._on_space_report_answered(
        _evt("SPACE_REPORT_ANSWERED", {"target_id": "p"})
    )
    svc.report_svc.apply_report_answer.assert_not_awaited()
    s = FederationInboundService(
        bus=_RecordingBus(),  # type: ignore[arg-type]
        conversation_repo=AsyncMock(),
        space_post_repo=AsyncMock(),
        space_repo=AsyncMock(),
        user_repo=AsyncMock(),
        report_service=None,
    )
    await s._on_space_report_answered(_answered())  # no service: no-op


# ── Space membership ────────────────────────────────────────────────


# NOTE: SPACE_MEMBER_JOINED / SPACE_MEMBER_LEFT no longer have a handler on
# FederationInboundService — the authority-verifying gossip handler in
# PrivateSpaceInviteHandler is the SOLE handler (it drops any event not signed
# by the space seed). The old unsigned-add tests were removed; the
# unsigned-injection regression lives in
# tests/federation/test_space_roster_gossip.py.


def _wire_profile_gate(svc, *, seated=True):
    """Wire the member-profile gate's remote-member mirror.

    The gate looks the member's seat up under the authenticated
    ``from_instance``; ``seated=False`` models "no seat on that household".
    """
    remote_repo = AsyncMock()
    remote_repo.get.return_value = (
        SimpleNamespace(instance_id="peer-1") if seated else None
    )
    svc.svc._space_remote_member_repo = remote_repo
    return remote_repo


async def test_space_member_profile_updated_missing_fields(svc):
    await svc.svc._on_space_member_profile_updated(
        _evt("SPACE_MEMBER_PROFILE_UPDATED", {}),
    )
    svc.sp_repo.set_member_profile.assert_not_awaited()


async def test_space_member_profile_updated_unknown_member_noops(svc):
    _wire_profile_gate(svc)
    svc.sp_repo.get_member.return_value = None
    await svc.svc._on_space_member_profile_updated(
        _evt(
            "SPACE_MEMBER_PROFILE_UPDATED",
            {"user_id": "u", "space_display_name": "X"},
            from_instance="peer-1",
            space_id="sp",
        ),
    )
    svc.sp_repo.set_member_profile.assert_not_awaited()


async def test_space_member_profile_updated_happy(svc):
    # The member is seated on the sending household — applied.
    remote_repo = _wire_profile_gate(svc)
    svc.sp_repo.get_member.return_value = SpaceMember(
        space_id="sp",
        user_id="u",
        role="member",
        joined_at="2020-01-01",
    )
    await svc.svc._on_space_member_profile_updated(
        _evt(
            "SPACE_MEMBER_PROFILE_UPDATED",
            {
                "user_id": "u",
                "space_display_name": "Alt",
                "picture_hash": "abcd",
            },
            from_instance="peer-1",
            space_id="sp",
        ),
    )
    # The seat is keyed on the authenticated sender, not a payload field.
    remote_repo.get.assert_awaited_once_with("sp", "peer-1", "u")
    svc.sp_repo.set_member_profile.assert_awaited_once()
    assert any(isinstance(e, SpaceMemberProfileUpdated) for e in svc.bus.events)


async def test_space_member_profile_updated_no_seat_on_sender_dropped(svc):
    """SECURITY: no seat for the member on the sending household → dropped."""
    _wire_profile_gate(svc, seated=False)
    svc.sp_repo.get_member.return_value = SpaceMember(
        space_id="sp",
        user_id="u",
        role="member",
        joined_at="2020-01-01",
    )
    await svc.svc._on_space_member_profile_updated(
        _evt(
            "SPACE_MEMBER_PROFILE_UPDATED",
            {"user_id": "u", "space_display_name": "Other"},
            from_instance="other-instance",
            space_id="sp",
        ),
    )
    svc.sp_repo.set_member_profile.assert_not_awaited()
    svc.sp_repo.get_member.assert_not_awaited()


async def test_space_member_profile_updated_without_roster_repo_dropped(svc):
    """Fail closed when the remote-member mirror isn't wired."""
    svc.svc._space_remote_member_repo = None
    await svc.svc._on_space_member_profile_updated(
        _evt(
            "SPACE_MEMBER_PROFILE_UPDATED",
            {"user_id": "u", "space_display_name": "Other"},
            from_instance="peer-1",
            space_id="sp",
        ),
    )
    svc.sp_repo.set_member_profile.assert_not_awaited()


# ── User events ─────────────────────────────────────────────────────


async def test_users_sync_non_list_noops(svc):
    await svc.svc._on_users_sync(
        _evt("USERS_SYNC", {"users": "not-a-list"}),
    )
    svc.user_repo.upsert_remote.assert_not_awaited()


async def test_users_sync_happy(svc):
    await svc.svc._on_users_sync(
        _evt(
            "USERS_SYNC",
            {
                "users": [
                    {"user_id": "u1", "username": "u1", "display_name": "U1"},
                    {"user_id": "u2", "username": "u2"},
                ]
            },
        ),
    )
    assert svc.user_repo.upsert_remote.await_count == 2


async def test_user_updated_missing_fields_noops(svc):
    # No user_id / username → _upsert_remote_user early-returns.
    await svc.svc._on_user_updated(_evt("USER_UPDATED", {}))
    svc.user_repo.upsert_remote.assert_not_awaited()


async def test_user_updated_happy(svc):
    await svc.svc._on_user_updated(
        _evt(
            "USER_UPDATED",
            {
                "user_id": "u",
                "username": "user",
                "display_name": "User",
                "bio": "hi",
                "public_key": "pk",
            },
        ),
    )
    svc.user_repo.upsert_remote.assert_awaited_once()


async def test_user_removed_missing_id_noops(svc):
    await svc.svc._on_user_removed(_evt("USER_REMOVED", {}))
    svc.user_repo.mark_remote_deprovisioned.assert_not_awaited()


async def test_user_removed_happy(svc):
    await svc.svc._on_user_removed(
        _evt("USER_REMOVED", {"user_id": "u"}),
    )
    svc.user_repo.mark_remote_deprovisioned.assert_awaited_once_with("u")


async def test_user_status_missing_id_noops(svc):
    await svc.svc._on_user_status_updated(_evt("USER_STATUS_UPDATED", {}))
    assert svc.bus.events == []


async def test_user_status_cleared(svc):
    await svc.svc._on_user_status_updated(
        _evt(
            "USER_STATUS_UPDATED",
            {"user_id": "u", "status_cleared": True},
        ),
    )
    assert any(
        isinstance(e, UserStatusChanged) and e.status is None for e in svc.bus.events
    )


async def test_user_status_all_nil_emits_none(svc):
    # No emoji, no text, no cleared flag → status is None.
    await svc.svc._on_user_status_updated(
        _evt("USER_STATUS_UPDATED", {"user_id": "u"}),
    )
    assert any(
        isinstance(e, UserStatusChanged) and e.status is None for e in svc.bus.events
    )


async def test_user_status_populated(svc):
    await svc.svc._on_user_status_updated(
        _evt(
            "USER_STATUS_UPDATED",
            {
                "user_id": "u",
                "emoji": "🎉",
                "text": "Party",
                "expires_at": "2026-12-31T00:00:00Z",
            },
        ),
    )
    match = [e for e in svc.bus.events if isinstance(e, UserStatusChanged)]
    assert match and match[0].status is not None
    assert match[0].status.emoji == "🎉"
    svc.user_repo.set_remote_status.assert_awaited_once()
    assert svc.user_repo.set_remote_status.await_args.args[0] == "u"


async def test_attach_to_registers_many_handlers(svc):
    """`attach_to` wires >= 16 event-type → handler bindings."""

    class _FakeRegistry:
        def __init__(self) -> None:
            self.bindings: dict = {}

        def register(self, event_type, handler):
            self.bindings[event_type] = handler

    class _FakeFedSvc:
        def __init__(self) -> None:
            self._event_registry = _FakeRegistry()

    fed = _FakeFedSvc()
    svc.svc.attach_to(fed)  # type: ignore[arg-type]
    assert len(fed._event_registry.bindings) >= 16
