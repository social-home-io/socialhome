"""Tests for socialhome.services.notification_service."""

from __future__ import annotations

import copy
from collections import Counter
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace

import pytest

from socialhome.crypto import derive_instance_id, generate_identity_keypair
from socialhome.db.database import AsyncDatabase
from socialhome.domain.apps import AppCatalogEntry, AppManifest, InstalledApp
from socialhome.domain.calendar import Calendar, CalendarEvent
from socialhome.domain.conversation import (
    MUTED_FOREVER,
    Conversation,
    ConversationMember,
    ConversationType,
    SystemChatScope,
)
from socialhome.domain.events import (
    AppChallengeDeclined,
    AppChallengeEnded,
    AppChallengeReceived,
    AppChallengeWaiting,
    AppDrawChanged,
    AppEnabledChanged,
    AppGameEnded,
    AppInstalled,
    AppRequestDismissed,
    AppRequested,
    AppTableAnnounced,
    AppTableCanStart,
    AppTableClosed,
    AppTableJoined,
    AppTableStarted,
    AppTurn,
    AppTurnsSeen,
    AppUninstalled,
    AppUpdateAvailable,
    AppUpdated,
    AppUpdateGone,
    BazaarBidPlaced,
    BazaarListingExpired,
    BazaarOfferAccepted,
    BazaarOfferRejected,
    CalendarEventCreated,
    CalendarEventDeleted,
    CalendarEventUpdated,
    CommentAdded,
    CommentUpdated,
    DmMessageCreated,
    DmMessageDeleted,
    DmMessageUpdated,
    EventReminderDue,
    GfsConnectionAsked,
    HighlightFrameReactionChanged,
    MomentCreated,
    MomentReactionChanged,
    NotificationReadChanged,
    PostEdited,
    RemoteSpaceInviteDeclined,
    SpaceAdminSeedsRetiredAfterRestore,
    SpaceChannelActivity,
    SpaceConfigChanged,
    SpaceDelegationBlocked,
    SpaceJoinApproved,
    SpaceJoinDenied,
    SpaceJoinRequested,
    SpaceLocationFeatureEnabled,
    SpaceMemberJoined,
    SpacePostCreated,
    SpaceRemoteSeatLive,
    TaskAssigned,
    TaskCompleted,
    TaskDeadlineDue,
)
from socialhome.domain.mention import Mention, MentionType
from socialhome.domain.notification import NotificationSubject
from socialhome.domain.notification_kinds import NotifKind, notif_kind
from socialhome.domain.post import Comment, CommentType, Post, PostType
from socialhome.domain.space import (
    ContentAction,
    ContentQueuedForReview,
    SpaceFeatureAccess,
    SpaceFeatures,
    SpaceMember,
)
from socialhome.domain.task import Task, TaskStatus
from socialhome.domain.user import RemoteUser
from socialhome.infrastructure.event_bus import EventBus
from socialhome.infrastructure.key_manager import KeyManager
from socialhome.repositories.calendar_repo import SqliteCalendarRepo
from socialhome.repositories.conversation_repo import SqliteConversationRepo
from socialhome.repositories.notification_repo import (
    SqliteNotificationRepo,
    new_notification,
)
from socialhome.repositories.post_repo import SqlitePostRepo
from socialhome.repositories.space_post_repo import SqliteSpacePostRepo
from socialhome.repositories.space_remote_member_repo import (
    SqliteSpaceRemoteMemberRepo,
)
from socialhome.repositories.space_repo import SqliteSpaceRepo
from socialhome.repositories.user_repo import SqliteUserRepo
from socialhome.services.app_service import AppService
from socialhome.services.feed_service import FeedService
from socialhome.services.notification_service import NotificationService
from socialhome.services.space_moderation_service import SpaceModerationService
from socialhome.services.space_post_moderation import PostModerationHandler
from socialhome.services.space_service import SpaceService
from socialhome.services.user_service import UserService


def _space_repo(db):
    """Test space repo wired with a fixed KEK for at-rest seed wrapping."""
    return SqliteSpaceRepo(db, key_manager=KeyManager(b"\x0c" * 32))


@pytest.fixture
async def stack(tmp_dir):
    """Full service stack for notification service tests."""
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
    post_repo = SqlitePostRepo(db)
    space_repo = _space_repo(db)
    notif_repo = SqliteNotificationRepo(db, max_per_user=50)
    calendar_repo = SqliteCalendarRepo(db)
    user_svc = UserService(user_repo, bus, own_instance_public_key=kp.public_key)
    feed_svc = FeedService(post_repo, user_repo, bus)
    conv_repo = SqliteConversationRepo(db)
    notif_svc = NotificationService(
        notif_repo, user_repo, space_repo, bus, conversation_repo=conv_repo
    )
    notif_svc.attach_personal_calendar_repo(calendar_repo)
    notif_svc.wire()

    class Stack:
        pass

    s = Stack()
    s.db = db
    s.user_svc = user_svc
    s.feed_svc = feed_svc
    s.notif_svc = notif_svc
    s.notif_repo = notif_repo
    s.space_repo = space_repo
    s.calendar_repo = calendar_repo
    s.conv_repo = conv_repo
    s.bus = bus

    async def provision_user(username, **kw):
        return await user_svc.provision(username=username, display_name=username, **kw)

    s.provision_user = provision_user
    yield s
    await db.shutdown()


async def test_post_created_notifies_others(stack):
    """Creating a feed post sends a notification to other users, not the author."""
    a = await stack.provision_user("anna")
    b = await stack.provision_user("bob")
    await stack.feed_svc.create_post(
        author_user_id=a.user_id,
        type=PostType.TEXT,
        content="hi",
    )
    bob_n = await stack.notif_repo.list(b.user_id, limit=10)
    anna_n = await stack.notif_repo.list(a.user_id, limit=10)
    assert len(bob_n) >= 1
    assert len(anna_n) == 0


async def test_task_assigned(stack):
    """TaskAssigned event generates a notification for the assignee."""
    a = await stack.provision_user("anna")
    b = await stack.provision_user("bob")
    now = datetime.now(UTC)
    evt = TaskAssigned(
        task=Task(
            id="t1",
            list_id="l1",
            title="Buy milk",
            status=TaskStatus.TODO,
            position=0,
            created_by=a.user_id,
            created_at=now,
            updated_at=now,
        ),
        assigned_to=b.user_id,
    )
    await stack.bus.publish(evt)
    bob_n = await stack.notif_repo.list(b.user_id, limit=10)
    assert any("Buy milk" in n.title for n in bob_n)


async def test_self_assign_no_notification(stack):
    """Assigning a task to yourself does not generate a notification."""
    a = await stack.provision_user("anna")
    now = datetime.now(UTC)
    evt = TaskAssigned(
        task=Task(
            id="t1",
            list_id="l1",
            title="Self",
            status=TaskStatus.TODO,
            position=0,
            created_by=a.user_id,
            created_at=now,
            updated_at=now,
        ),
        assigned_to=a.user_id,
    )
    pre = len(await stack.notif_repo.list(a.user_id, limit=50))
    await stack.bus.publish(evt)
    post = len(await stack.notif_repo.list(a.user_id, limit=50))
    assert post == pre


async def test_comment_notifies_others(stack):
    """CommentAdded notifies all household members except the commenter."""
    a = await stack.provision_user("anna")
    b = await stack.provision_user("bob")
    c = await stack.provision_user("carl")
    post = await stack.feed_svc.create_post(
        author_user_id=a.user_id, type=PostType.TEXT, content="hi"
    )
    # Clear notifications from post creation
    for u in [a, b, c]:
        await stack.notif_repo.mark_all_read(u.user_id)
    # Bob comments
    await stack.feed_svc.add_comment(post.id, author_user_id=b.user_id, content="nice")
    # Anna and Carl should get a comment notification, not Bob
    anna_n = await stack.notif_repo.list(a.user_id, limit=50)
    carl_n = await stack.notif_repo.list(c.user_id, limit=50)
    bob_n = await stack.notif_repo.list(b.user_id, limit=50)
    assert any("commented" in n.title for n in anna_n)
    assert any("commented" in n.title for n in carl_n)
    assert not any("commented" in n.title and n.read_at is None for n in bob_n)


async def test_space_post_notifies_members(stack):
    """SpacePostCreated notifies space members except the author."""
    from socialhome.repositories.space_post_repo import SqliteSpacePostRepo
    from socialhome.services.space_service import SpaceService

    a = await stack.provision_user("anna")
    b = await stack.provision_user("bob")
    space_repo = _space_repo(stack.db)
    spost_repo = SqliteSpacePostRepo(stack.db)
    space_svc = SpaceService(
        space_repo,
        spost_repo,
        SqliteUserRepo(stack.db),
        stack.bus,
        own_instance_id="iid",
    )
    space = await space_svc.create_space(owner_username="anna", name="S")
    await space_svc.add_member(space.id, actor_username="anna", user_id=b.user_id)
    await space_svc.create_post(
        space.id, author_user_id=a.user_id, type=PostType.TEXT, content="space hello"
    )
    bob_n = await stack.notif_repo.list(b.user_id, limit=50)
    assert any("posted in S" in n.title for n in bob_n)


async def test_space_post_respects_muted_notif_pref(stack):
    """Members with level='muted' receive no space-post notification."""
    from socialhome.repositories.space_post_repo import SqliteSpacePostRepo
    from socialhome.services.space_service import SpaceService

    a = await stack.provision_user("anna")
    b = await stack.provision_user("bob")
    space_repo = _space_repo(stack.db)
    spost_repo = SqliteSpacePostRepo(stack.db)
    space_svc = SpaceService(
        space_repo,
        spost_repo,
        SqliteUserRepo(stack.db),
        stack.bus,
        own_instance_id="iid",
    )
    space = await space_svc.create_space(owner_username="anna", name="Quiet")
    await space_svc.add_member(space.id, actor_username="anna", user_id=b.user_id)
    await stack.notif_repo.set_space_notif_level(
        user_id=b.user_id,
        space_id=space.id,
        level="muted",
    )
    await space_svc.create_post(
        space.id, author_user_id=a.user_id, type=PostType.TEXT, content="shhh"
    )
    bob_n = await stack.notif_repo.list(b.user_id, limit=50)
    assert not any("posted in Quiet" in n.title for n in bob_n)


async def _mention_space(stack, *members, name="M", levels=None):
    """Space owned by ``anna`` with *members* seated; returns
    ``(space_svc, space, users_by_name)``. ``levels`` maps username →
    notif level."""

    users = {"anna": await stack.provision_user("anna")}
    for m in members:
        users[m] = await stack.provision_user(m)
    space_svc = SpaceService(
        _space_repo(stack.db),
        SqliteSpacePostRepo(stack.db),
        SqliteUserRepo(stack.db),
        stack.bus,
        own_instance_id="iid",
    )
    space = await space_svc.create_space(owner_username="anna", name=name)
    for m in members:
        await space_svc.add_member(
            space.id, actor_username="anna", user_id=users[m].user_id
        )
    for uname, level in (levels or {}).items():
        await stack.notif_repo.set_space_notif_level(
            user_id=users[uname].user_id, space_id=space.id, level=level
        )
    return space_svc, space, users


def _with_queue(stack, space_svc):
    """Wire the posts moderation queue onto ``space_svc``."""
    mod = SpaceModerationService(
        _space_repo(stack.db),
        user_repo=SqliteUserRepo(stack.db),
        bus=stack.bus,
        own_instance_id="iid",
    )
    space_svc.attach_moderation(mod)
    mod.register("posts", ContentAction.CREATE, PostModerationHandler(space_svc))
    return mod


_CONTENT_TYPES = {"space_mention", "space_post_created", "space_comment_added"}


async def _types(stack, user):
    """Content-bell types for *user* (ignores roster bells like
    ``space_member_joined`` the setup itself produces), oldest first."""
    notes = await stack.notif_repo.list(user.user_id, limit=50)
    return [n.type for n in reversed(notes) if n.type in _CONTENT_TYPES]


async def test_space_post_mentions_only_level_end_to_end(stack):
    """level='mentions' — a real post via SpaceService: no bell for a plain
    post, a "mentioned you" bell once the post @-mentions the member."""
    space_svc, space, u = await _mention_space(stack, "bob", levels={"bob": "mentions"})
    await space_svc.create_post(
        space.id,
        author_user_id=u["anna"].user_id,
        type=PostType.TEXT,
        content="hi all",
    )
    assert await _types(stack, u["bob"]) == []
    await space_svc.create_post(
        space.id,
        author_user_id=u["anna"].user_id,
        type=PostType.TEXT,
        content="lunch, @bob?",
    )
    notes = [
        n
        for n in await stack.notif_repo.list(u["bob"].user_id, limit=50)
        if n.type in _CONTENT_TYPES
    ]
    assert [n.type for n in notes] == ["space_mention"]
    assert notes[0].title == "anna mentioned you in M"
    post = (await space_svc.list_feed(space.id, viewer_user_id=u["anna"].user_id))[0]
    assert notes[0].link_url == f"/spaces/{space.id}?post={post.id}"


async def test_space_post_mention_replaces_generic_for_level_all(stack):
    """A mentioned member at level 'all' gets one distinct mention bell,
    not a generic one on top; unmentioned members get the generic one."""
    space_svc, space, u = await _mention_space(stack, "bob", "carl")
    await space_svc.create_post(
        space.id,
        author_user_id=u["anna"].user_id,
        type=PostType.TEXT,
        content="@bob see this",
    )
    assert await _types(stack, u["bob"]) == ["space_mention"]
    assert await _types(stack, u["carl"]) == ["space_post_created"]


async def test_space_post_mention_muted_self_and_non_member(stack):
    """Muted gets nothing even when mentioned; the author never notifies
    themself; a household user outside the space is never reached."""
    space_svc, space, u = await _mention_space(stack, "bob", levels={"bob": "muted"})
    dave = await stack.provision_user("dave")  # not a member
    await space_svc.create_post(
        space.id,
        author_user_id=u["anna"].user_id,
        type=PostType.TEXT,
        content="@bob @anna @dave",
    )
    assert await _types(stack, u["bob"]) == []
    assert await _types(stack, u["anna"]) == []
    assert await _types(stack, dave) == []


async def test_space_post_at_here_does_not_notify_mentions_level(stack):
    """@here does nothing while the space's ``allow_here_mention`` is off
    (the default), even from the owner."""
    space_svc, space, u = await _mention_space(stack, "bob", levels={"bob": "mentions"})
    await space_svc.create_post(
        space.id,
        author_user_id=u["anna"].user_id,
        type=PostType.TEXT,
        content="@here standup",
    )
    assert await _types(stack, u["bob"]) == []


async def test_space_mention_push_is_title_only(stack):
    """§25.3 — the push for a mention carries the title, never the body."""
    space_svc, space, u = await _mention_space(stack, "bob")
    sent = []

    class _Push:
        async def push_to_user(self, user_id, payload):
            sent.append((user_id, payload))

    stack.notif_svc.attach_push_service(_Push())
    await space_svc.create_post(
        space.id,
        author_user_id=u["anna"].user_id,
        type=PostType.TEXT,
        content="@bob secret plans",
    )
    assert len(sent) == 1
    user_id, payload = sent[0]
    assert user_id == u["bob"].user_id
    assert payload.title == "anna mentioned you in M"
    assert "secret" not in payload.to_json()


async def test_moderated_post_mentions_notify_on_approval(stack):
    """A queued post's mentions fire when an admin approves it (same
    ``_persist_post`` path), attributed to the submitter."""

    space_svc, space, u = await _mention_space(stack, "bob", "carl")
    await space_svc.update_config(
        space.id,
        actor_username="anna",
        features=SpaceFeatures(posts_access=SpaceFeatureAccess.MODERATED),
    )
    mod = _with_queue(stack, space_svc)
    with pytest.raises(ContentQueuedForReview) as exc:
        await space_svc.create_post(
            space.id,
            author_user_id=u["bob"].user_id,
            type=PostType.TEXT,
            content="@carl hello",
        )
    # Nobody is mentioned while the post waits.
    notes = await stack.notif_repo.list(u["carl"].user_id, limit=50)
    assert not [n for n in notes if n.type == "space_mention"]
    await mod.approve(space.id, exc.value.item.id, actor_user_id=u["anna"].user_id)
    notes = await stack.notif_repo.list(u["carl"].user_id, limit=50)
    assert [n.title for n in notes if n.type == "space_mention"] == [
        "bob mentioned you in M"
    ]


async def test_space_comment_mentions_and_member_scope(stack):
    """Space comments notify space members only (not the whole household),
    honour the level, and a mention gets its own bell."""
    space_svc, space, u = await _mention_space(
        stack, "bob", "carl", "erin", levels={"carl": "mentions", "erin": "muted"}
    )
    dave = await stack.provision_user("dave")  # household, not in the space
    post = await space_svc.create_post(
        space.id,
        author_user_id=u["anna"].user_id,
        type=PostType.TEXT,
        content="plain",
    )
    before = {k: await _types(stack, v) for k, v in u.items()}
    await space_svc.add_comment(
        post.id, author_user_id=u["bob"].user_id, content="agree @carl @erin"
    )
    # anna (level all, not mentioned) → generic comment bell.
    assert (await _types(stack, u["anna"]))[len(before["anna"]) :] == [
        "space_comment_added"
    ]
    # carl (level mentions, mentioned) → mention bell only.
    carl = [
        n
        for n in await stack.notif_repo.list(u["carl"].user_id, limit=50)
        if n.type in _CONTENT_TYPES
    ]
    assert [n.type for n in carl] == ["space_mention"]
    assert carl[0].title == "bob mentioned you in a comment in M"
    # The mention is about the comment, the generic bell about the post —
    # both in the space, its name and the commenter remembered (0129).
    [anna_row] = [
        n
        for n in await stack.notif_repo.list(u["anna"].user_id, limit=50)
        if n.type == "space_comment_added"
    ]
    assert carl[0].object_key.startswith("space_comment:")
    assert anna_row.object_key == f"space_post:{post.id}"
    assert {carl[0].space_id, anna_row.space_id} == {space.id}
    assert anna_row.params.space_name == "M"
    assert [a.id for a in anna_row.params.actors] == [u["bob"].user_id]
    # erin muted, bob is the commenter, dave outside the space.
    assert await _types(stack, u["erin"]) == []
    assert (await _types(stack, u["bob"])) == before["bob"]
    assert await _types(stack, dave) == []
    # A plain comment skips the mentions-level member.
    await space_svc.add_comment(post.id, author_user_id=u["bob"].user_id, content="k")
    assert await _types(stack, u["carl"]) == ["space_mention"]


async def test_space_comment_in_missing_space_is_silent(stack):
    """A CommentAdded for a space this household no longer has → no-op."""

    b = await stack.provision_user("bob")
    await stack.bus.publish(
        CommentAdded(
            post_id="p1",
            comment=Comment(
                id="c1",
                post_id="p1",
                author="x",
                type=CommentType.TEXT,
                created_at=datetime.now(UTC),
                content="hi",
            ),
            space_id="gone",
        )
    )
    assert await _types(stack, b) == []


async def test_moderation_queued_notifies_admins(stack):
    """SpaceModerationQueued notifies space admins."""
    from socialhome.domain.space import SpaceFeatureAccess, SpaceFeatures
    from socialhome.repositories.space_post_repo import SqliteSpacePostRepo
    from socialhome.services.space_service import SpaceService

    a = await stack.provision_user("anna")
    b = await stack.provision_user("bob")
    space_repo = _space_repo(stack.db)
    spost_repo = SqliteSpacePostRepo(stack.db)
    space_svc = SpaceService(
        space_repo,
        spost_repo,
        SqliteUserRepo(stack.db),
        stack.bus,
        own_instance_id="iid",
    )
    space = await space_svc.create_space(owner_username="anna", name="Mod")
    await space_svc.add_member(space.id, actor_username="anna", user_id=b.user_id)
    await space_svc.update_config(
        space.id,
        actor_username="anna",
        features=SpaceFeatures(posts_access=SpaceFeatureAccess.MODERATED),
    )
    # Bob is regular member — post goes to queue → admin (anna) gets notification
    _with_queue(stack, space_svc)
    with pytest.raises(ContentQueuedForReview):
        await space_svc.create_post(
            space.id, author_user_id=b.user_id, type=PostType.TEXT, content="pending"
        )
    anna_n = await stack.notif_repo.list(a.user_id, limit=50)
    assert any("pending review" in n.title for n in anna_n)


async def test_moderation_queued_notifies_moderators_but_not_members(stack):
    """v_41 — moderators work the queue, so they are told about it; a plain
    member is not."""
    from socialhome.domain.space import SpaceFeatureAccess, SpaceFeatures
    from socialhome.repositories.space_post_repo import SqliteSpacePostRepo
    from socialhome.services.space_service import SpaceService

    await stack.provision_user("anna")
    mo = await stack.provision_user("mo")
    b = await stack.provision_user("bob")
    c = await stack.provision_user("cara")
    space_svc = SpaceService(
        _space_repo(stack.db),
        SqliteSpacePostRepo(stack.db),
        SqliteUserRepo(stack.db),
        stack.bus,
        own_instance_id="iid",
    )
    space = await space_svc.create_space(owner_username="anna", name="Mod")
    for u in (mo, b, c):
        await space_svc.add_member(space.id, actor_username="anna", user_id=u.user_id)
    await space_svc.set_role(
        space.id, actor_username="anna", user_id=mo.user_id, role="moderator"
    )
    await space_svc.update_config(
        space.id,
        actor_username="anna",
        features=SpaceFeatures(posts_access=SpaceFeatureAccess.MODERATED),
    )
    _with_queue(stack, space_svc)
    with pytest.raises(ContentQueuedForReview):
        await space_svc.create_post(
            space.id, author_user_id=b.user_id, type=PostType.TEXT, content="pending"
        )
    mo_n = await stack.notif_repo.list(mo.user_id, limit=50)
    cara_n = await stack.notif_repo.list(c.user_id, limit=50)
    assert any("pending review" in n.title for n in mo_n)
    assert not any("pending review" in n.title for n in cara_n)


async def test_task_deadline_notifies_assignees(stack):
    """TaskDeadlineDue notifies all assignees."""
    from datetime import date

    from socialhome.domain.events import TaskDeadlineDue

    a = await stack.provision_user("anna")
    b = await stack.provision_user("bob")
    now = datetime.now(UTC)
    evt = TaskDeadlineDue(
        task=Task(
            id="t1",
            list_id="l1",
            title="Deadline task",
            status=TaskStatus.TODO,
            position=0,
            created_by="other",
            created_at=now,
            updated_at=now,
            assignees=(a.user_id, b.user_id),
        ),
        due_date=date.today(),
    )
    await stack.bus.publish(evt)
    anna_n = await stack.notif_repo.list(a.user_id, limit=50)
    bob_n = await stack.notif_repo.list(b.user_id, limit=50)
    assert any("due today" in n.title for n in anna_n)
    assert any("due today" in n.title for n in bob_n)


# ─── Push fan-out (§25.3) ─────────────────────────────────────────────────


class _CapturingPush:
    """Fake PushService for assert-pushed tests.

    Captures both fan-out shapes:
    * ``push_to_users(ids, payload)`` — the bulk shape (missed calls).
    * ``push_to_user(id, payload)``  — used by ``_save_notif`` for
      the per-row Web Push fan-out.

    The combined ``calls`` log preserves the order so a single test
    can assert across both code paths.
    """

    def __init__(self):
        self.calls: list[tuple[list[str], object]] = []

    async def push_to_users(self, user_ids, payload):
        self.calls.append((list(user_ids), payload))
        return len(user_ids)

    async def push_to_user(self, user_id, payload):
        self.calls.append(([user_id], payload))
        return 1


async def _group(stack, conv_id: str, *users) -> None:
    await stack.conv_repo.create(
        Conversation(
            id=conv_id,
            type=ConversationType.GROUP_DM,
            created_at=datetime.now(UTC),
        )
    )
    for u in users:
        await stack.conv_repo.add_member(
            ConversationMember(
                conversation_id=conv_id,
                username=u.username,
                joined_at=datetime.now(UTC).isoformat(),
            )
        )


async def test_dm_to_a_muted_recipient_makes_no_row_and_no_push(stack):
    """Bob muted the conversation: no bell row and no push for him, while
    Carol (not muted) is notified as usual."""
    anna = await stack.provision_user("anna-m")
    bob = await stack.provision_user("bob-m")
    carol = await stack.provision_user("carol-m")
    await _group(stack, "c-muted", anna, bob, carol)
    await stack.conv_repo.set_muted_until("c-muted", bob.username, MUTED_FOREVER)
    push = _CapturingPush()
    stack.notif_svc.attach_push_service(push)

    await stack.bus.publish(
        DmMessageCreated(
            conversation_id="c-muted",
            message_id="m-1",
            sender_user_id=anna.user_id,
            sender_display_name="Anna",
            recipient_user_ids=(bob.user_id, carol.user_id),
        )
    )
    assert await stack.notif_repo.list(bob.user_id) == []
    # D3: a chat message pushes, it never makes a Notifications row.
    assert await stack.notif_repo.list(carol.user_id) == []
    pushed_to = [uid for ids, _ in push.calls for uid in ids]
    assert pushed_to == [carol.user_id]


async def test_dm_after_the_mute_ran_out_notifies_again(stack):
    """A ``muted_until`` in the past reads as unmuted — no scheduler."""
    anna = await stack.provision_user("anna-x")
    bob = await stack.provision_user("bob-x")
    await _group(stack, "c-expired", anna, bob)
    await stack.conv_repo.set_muted_until(
        "c-expired", bob.username, "2020-01-01T00:00:00+00:00"
    )
    push = _CapturingPush()
    stack.notif_svc.attach_push_service(push)

    await stack.bus.publish(
        DmMessageCreated(
            conversation_id="c-expired",
            message_id="m-1",
            sender_user_id=anna.user_id,
            sender_display_name="Anna",
            recipient_user_ids=(bob.user_id,),
        )
    )
    assert [ids for ids, _ in push.calls] == [[bob.user_id]]


async def test_dm_without_a_conversation_repo_never_reads_as_muted(stack):
    """No repo wired (older stacks): every recipient is notified."""
    anna = await stack.provision_user("anna-n")
    bob = await stack.provision_user("bob-n")
    await _group(stack, "c-norepo", anna, bob)
    await stack.conv_repo.set_muted_until("c-norepo", bob.username, MUTED_FOREVER)
    svc = NotificationService(
        stack.notif_repo, stack.notif_svc._users, stack.space_repo, EventBus()
    )
    push = _CapturingPush()
    svc.attach_push_service(push)
    await svc.on_dm_message_created(
        DmMessageCreated(
            conversation_id="c-norepo",
            message_id="m-1",
            sender_user_id=anna.user_id,
            sender_display_name="Anna",
            recipient_user_ids=(bob.user_id,),
        )
    )
    assert [ids for ids, _ in push.calls] == [[bob.user_id]]


def _m(user) -> Mention:
    return Mention(type=MentionType.USER, raw=f"@{user.username}", user_id=user.user_id)


async def _named_group(stack, conv_id: str, name: str | None, *users) -> None:
    await stack.conv_repo.create(
        Conversation(
            id=conv_id,
            type=ConversationType.GROUP_DM,
            created_at=datetime.now(UTC),
            name=name,
        )
    )
    for u in users:
        await stack.conv_repo.add_member(
            ConversationMember(
                conversation_id=conv_id,
                username=u.username,
                joined_at=datetime.now(UTC).isoformat(),
            )
        )


def _dm_event(conv_id, sender, recipients, *, mentions=(), mid="m-1"):
    return DmMessageCreated(
        conversation_id=conv_id,
        message_id=mid,
        sender_user_id=sender.user_id,
        sender_display_name=sender.display_name,
        recipient_user_ids=tuple(r.user_id for r in recipients),
        content="x",
        mentions=tuple(mentions),
    )


async def test_group_mentions_level_only_rings_for_a_mention(stack):
    """level='mentions': a plain message rings nothing; a message that
    @-mentions the member gives one distinct ``dm_mention`` bell."""
    anna = await stack.provision_user("anna-l")
    bob = await stack.provision_user("bob-l")
    await _named_group(stack, "g-lvl", "Team", anna, bob)
    await stack.conv_repo.set_notif_level("g-lvl", bob.username, "mentions")
    await stack.bus.publish(_dm_event("g-lvl", anna, [bob]))
    assert await stack.notif_repo.list(bob.user_id) == []
    await stack.bus.publish(
        _dm_event("g-lvl", anna, [bob], mentions=[_m(bob)], mid="m-2")
    )
    notes = await stack.notif_repo.list(bob.user_id)
    assert [(n.type, n.title, n.link_url) for n in notes] == [
        ("dm_mention", "anna-l mentioned you in Team", "/dms/g-lvl")
    ]


async def test_group_mention_at_level_all_replaces_the_message_bell(stack):
    """Level 'all' + mentioned → the mention row only, never both; an
    unmentioned member gets the ordinary message push and no row (D3)."""
    anna = await stack.provision_user("anna-a")
    bob = await stack.provision_user("bob-a")
    carl = await stack.provision_user("carl-a")
    await _named_group(stack, "g-all", None, anna, bob, carl)
    push = _CapturingPush()
    stack.notif_svc.attach_push_service(push)
    await stack.bus.publish(_dm_event("g-all", anna, [bob, carl], mentions=[_m(bob)]))
    assert [n.type for n in await stack.notif_repo.list(bob.user_id)] == ["dm_mention"]
    assert (await stack.notif_repo.list(bob.user_id))[0].title == (
        "anna-a mentioned you in a group chat"
    )
    assert await stack.notif_repo.list(carl.user_id) == []
    assert [ids for ids, _ in push.calls] == [[bob.user_id], [carl.user_id]]
    # §25.3: the push carries the title only.
    for _ids, payload in push.calls:
        assert not getattr(payload, "body", None)
        assert "x" != payload.title


async def test_group_mention_of_a_muted_member_or_self_is_silent(stack):
    anna = await stack.provision_user("anna-q")
    bob = await stack.provision_user("bob-q")
    await _named_group(stack, "g-mute", "G", anna, bob)
    await stack.conv_repo.set_muted_until("g-mute", bob.username, MUTED_FOREVER)
    await stack.bus.publish(
        _dm_event("g-mute", anna, [bob], mentions=[_m(bob), _m(anna)])
    )
    assert await stack.notif_repo.list(bob.user_id) == []
    assert await stack.notif_repo.list(anna.user_id) == []


async def test_one_to_one_mention_is_an_ordinary_message_bell(stack):
    """In a 1:1 every message is for the other person — no mention row, just
    the message push (D3: no row)."""
    anna = await stack.provision_user("anna-o")
    bob = await stack.provision_user("bob-o")
    await stack.conv_repo.create(
        Conversation(id="d-1", type=ConversationType.DM, created_at=datetime.now(UTC))
    )
    for u in (anna, bob):
        await stack.conv_repo.add_member(
            ConversationMember(
                conversation_id="d-1",
                username=u.username,
                joined_at=datetime.now(UTC).isoformat(),
            )
        )
    push = _CapturingPush()
    stack.notif_svc.attach_push_service(push)
    await stack.bus.publish(_dm_event("d-1", anna, [bob], mentions=[_m(bob)]))
    assert await stack.notif_repo.list(bob.user_id) == []
    assert [ids for ids, _ in push.calls] == [[bob.user_id]]


async def test_dm_edit_notifies_only_the_newly_mentioned(stack):
    """An edit rings only the members it newly mentions (dm_mention), even at
    level 'mentions'; muted members and the sender stay silent."""
    anna = await stack.provision_user("anna-e")
    bob = await stack.provision_user("bob-e")
    carl = await stack.provision_user("carl-e")
    dora = await stack.provision_user("dora-e")
    await _named_group(stack, "g-edit", "Team", anna, bob, carl, dora)
    await stack.conv_repo.set_notif_level("g-edit", carl.username, "mentions")
    await stack.conv_repo.set_muted_until("g-edit", dora.username, MUTED_FOREVER)
    await stack.bus.publish(
        DmMessageUpdated(
            conversation_id="g-edit",
            message_id="m-1",
            sender_user_id=anna.user_id,
            recipient_user_ids=(bob.user_id, carl.user_id, dora.user_id),
            content="now @carl-e and @dora-e",
            edited_at=datetime.now(UTC),
            new_mentions=(_m(carl), _m(dora), _m(anna)),
            sender_display_name="Anna",
        )
    )
    assert await stack.notif_repo.list(bob.user_id) == []
    notes = await stack.notif_repo.list(carl.user_id)
    assert [(n.type, n.title) for n in notes] == [
        ("dm_mention", "Anna mentioned you in Team")
    ]
    assert await stack.notif_repo.list(dora.user_id) == []
    assert await stack.notif_repo.list(anna.user_id) == []


async def test_dm_edit_without_new_mentions_is_silent(stack):
    anna = await stack.provision_user("anna-s")
    bob = await stack.provision_user("bob-s")
    await _named_group(stack, "g-s", "S", anna, bob)
    await stack.bus.publish(
        DmMessageUpdated(
            conversation_id="g-s",
            message_id="m-1",
            sender_user_id=anna.user_id,
            recipient_user_ids=(bob.user_id,),
            content="typo fixed",
            edited_at=datetime.now(UTC),
        )
    )
    assert await stack.notif_repo.list(bob.user_id) == []


async def test_mark_read_for_dm_also_clears_mention_rows(stack):
    anna = await stack.provision_user("anna-r")
    bob = await stack.provision_user("bob-r")
    await _named_group(stack, "g-r", "R", anna, bob)
    await stack.bus.publish(_dm_event("g-r", anna, [bob], mentions=[_m(bob)]))
    assert await stack.notif_repo.count_unread(bob.user_id) == 1
    await stack.notif_svc.mark_read_for_dm(bob.user_id, "g-r")
    assert await stack.notif_repo.count_unread(bob.user_id) == 0


async def test_d3_dm_message_pushes_without_a_row(stack):
    """D3: a new DM pushes (title only, §25.3) but makes no Notifications
    row — Chats keeps its own unread badge, so it never counts twice."""
    a = await stack.provision_user("anna")
    b = await stack.provision_user("bob")
    fake = _CapturingPush()
    stack.notif_svc.attach_push_service(fake)

    await stack.bus.publish(
        DmMessageCreated(
            conversation_id="c-1",
            message_id="m-1",
            sender_user_id=a.user_id,
            sender_display_name="Anna",
            recipient_user_ids=(b.user_id,),
        )
    )

    assert await stack.notif_repo.list(b.user_id) == []
    assert fake.calls, "push fan-out was not triggered"
    ids, payload = fake.calls[0]
    assert ids == [b.user_id]
    assert payload.title == "Anna messaged you"
    assert payload.click_url == "/dms/c-1"
    assert payload.tag == "dm_message:/dms/c-1"
    # §25.3: the PushPayload struct has no body field at all.
    assert not hasattr(payload, "body")


async def test_dm_location_message_title_only_no_coordinates(stack):
    """A shared location pushes as "X shared a location" — title only, and
    no coordinate or label ever reaches the push (or a row: D3)."""
    a = await stack.provision_user("anna")
    b = await stack.provision_user("bob")
    fake = _CapturingPush()
    stack.notif_svc.attach_push_service(fake)

    await stack.bus.publish(
        DmMessageCreated(
            conversation_id="c-loc",
            message_id="m-loc",
            sender_user_id=a.user_id,
            sender_display_name="Anna",
            recipient_user_ids=(b.user_id,),
            content='{"lat":52.3702,"lon":4.8952,"label":"Secret spot","accuracy_m":25}',
            message_type="location",
        )
    )

    assert await stack.notif_repo.list(b.user_id) == []
    assert fake.calls
    _, payload = fake.calls[0]
    assert payload.title == "Anna shared a location"
    assert not hasattr(payload, "body")
    for leak in ("52.3702", "4.8952", "Secret spot"):
        assert leak not in repr(payload)


async def test_dm_message_pushes_each_recipient(stack):
    """Group DMs push every recipient on their own."""
    sender = await stack.provision_user("anna")
    bob = await stack.provision_user("bob")
    carol = await stack.provision_user("carol")
    push = _CapturingPush()
    stack.notif_svc.attach_push_service(push)

    await stack.bus.publish(
        DmMessageCreated(
            conversation_id="c-group",
            message_id="m-1",
            sender_user_id=sender.user_id,
            sender_display_name="Anna",
            recipient_user_ids=(bob.user_id, carol.user_id),
        )
    )
    assert [ids for ids, _ in push.calls] == [[bob.user_id], [carol.user_id]]
    assert {p.click_url for _, p in push.calls} == {"/dms/c-group"}


async def test_dm_message_skipped_when_recipient_viewing_thread(stack):
    """When the recipient has the DM thread open in any of their tabs
    (SPA emits ``dm.active`` over WS), the notification service skips the
    push. The message itself still renders via the regular DM broadcast
    path; only the notification noise is suppressed.
    """

    class _FakeWsMgr:
        def __init__(self, active_conv: dict[str, str | None]) -> None:
            self._active = active_conv

        def is_user_active_in_conversation(
            self, user_id: str, conversation_id: str
        ) -> bool:
            return self._active.get(user_id) == conversation_id

    sender = await stack.provision_user("anna-av")
    bob = await stack.provision_user("bob-av")
    carol = await stack.provision_user("carol-av")

    push = _CapturingPush()
    stack.notif_svc.attach_push_service(push)
    # Bob is on the thread; Carol is not.
    stack.notif_svc.attach_ws_manager(
        _FakeWsMgr({bob.user_id: "c-av", carol.user_id: None})
    )

    await stack.bus.publish(
        DmMessageCreated(
            conversation_id="c-av",
            message_id="m-av-1",
            sender_user_id=sender.user_id,
            sender_display_name="Anna",
            recipient_user_ids=(bob.user_id, carol.user_id),
        )
    )

    pushed_to = {uid for user_ids, _ in push.calls for uid in user_ids}
    assert bob.user_id not in pushed_to, (
        "push fired for bob even though he had the thread open"
    )
    assert carol.user_id in pushed_to, "push did not fire for carol who wasn't viewing"


async def test_mark_read_for_dm_clears_unread_mention_rows(stack):
    """``mark_read_for_dm`` flips the conversation's (collapsed)
    ``dm_mention`` row to read — opening the thread clears it in step with
    the read-receipt update; another conversation's row stays unread."""
    anna = await stack.provision_user("anna")
    bob = await stack.provision_user("bob")
    for cid in ("g-1", "g-2"):
        await _named_group(stack, cid, cid, anna, bob)
    for cid, mid in (("g-1", "m-1"), ("g-1", "m-2"), ("g-2", "m-3")):
        await stack.bus.publish(
            _dm_event(cid, anna, [bob], mentions=[_m(bob)], mid=mid)
        )
    assert await stack.notif_repo.count_unread(bob.user_id) == 2

    assert await stack.notif_svc.mark_read_for_dm(bob.user_id, "g-1") == 1
    assert await stack.notif_repo.count_unread(bob.user_id) == 1


async def test_dm_message_with_no_recipients_skips_push(stack):
    from socialhome.domain.events import DmMessageCreated

    a = await stack.provision_user("anna")
    fake = _CapturingPush()
    stack.notif_svc.attach_push_service(fake)

    await stack.bus.publish(
        DmMessageCreated(
            conversation_id="c-1",
            message_id="m-1",
            sender_user_id=a.user_id,
            sender_display_name="Anna",
            recipient_user_ids=(),
        )
    )
    assert fake.calls == []


async def test_task_deadline_triggers_push(stack):
    from datetime import date

    from socialhome.domain.events import TaskDeadlineDue

    a = await stack.provision_user("anna")
    fake = _CapturingPush()
    stack.notif_svc.attach_push_service(fake)
    now = datetime.now(UTC)
    evt = TaskDeadlineDue(
        task=Task(
            id="t1",
            list_id="l1",
            title="Pay bills",
            status=TaskStatus.TODO,
            position=0,
            created_by="other",
            created_at=now,
            updated_at=now,
            assignees=(a.user_id,),
        ),
        due_date=date.today(),
    )
    await stack.bus.publish(evt)
    assert fake.calls
    _, payload = fake.calls[-1]
    # §25.3: the task title stays on the bell row, never on the push.
    assert "Pay bills" not in payload.title
    assert payload.title == "A task is due today"


# ─── Bazaar handlers ─────────────────────────────────────────────────────


async def test_bazaar_bid_placed_notifies_seller(stack):
    from socialhome.domain.events import BazaarBidPlaced

    seller = await stack.provision_user("seller")
    bidder = await stack.provision_user("bidder")
    fake = _CapturingPush()
    stack.notif_svc.attach_push_service(fake)
    await stack.bus.publish(
        BazaarBidPlaced(
            listing_post_id="L-1",
            seller_user_id=seller.user_id,
            bidder_user_id=bidder.user_id,
            amount=200,
            new_end_time="2099-01-01T00:00:00+00:00",
        )
    )
    notifs = await stack.notif_repo.list(seller.user_id, limit=10)
    assert any(n.type == "bazaar_bid_placed" for n in notifs)
    assert fake.calls
    assert fake.calls[-1][0] == [seller.user_id]


async def test_bazaar_self_bid_does_not_notify(stack):
    from socialhome.domain.events import BazaarBidPlaced

    seller = await stack.provision_user("seller")
    fake = _CapturingPush()
    stack.notif_svc.attach_push_service(fake)
    await stack.bus.publish(
        BazaarBidPlaced(
            listing_post_id="L-1",
            seller_user_id=seller.user_id,
            bidder_user_id=seller.user_id,
            amount=200,
            new_end_time="2099-01-01T00:00:00+00:00",
        )
    )
    notifs = await stack.notif_repo.list(seller.user_id, limit=10)
    assert all(n.type != "bazaar_bid_placed" for n in notifs)
    assert fake.calls == []


async def test_bazaar_offer_accepted_notifies_buyer(stack):
    from socialhome.domain.events import BazaarOfferAccepted

    seller = await stack.provision_user("seller")
    buyer = await stack.provision_user("buyer")
    fake = _CapturingPush()
    stack.notif_svc.attach_push_service(fake)
    await stack.bus.publish(
        BazaarOfferAccepted(
            listing_post_id="L-1",
            seller_user_id=seller.user_id,
            buyer_user_id=buyer.user_id,
            price=200,
        )
    )
    notifs = await stack.notif_repo.list(buyer.user_id, limit=10)
    assert any(n.type == "bazaar_offer_accepted" for n in notifs)


# ─── CalendarEventCreated handler ──────────────────────────────────────


async def test_calendar_event_created_on_personal_calendar_notifies_owner_only(stack):
    """When someone adds an event to a user's personal calendar, only
    that calendar's owner should get a bell — not every household
    member. The creator themselves is excluded."""
    from socialhome.domain.calendar import Calendar, CalendarEvent
    from socialhome.domain.events import CalendarEventCreated

    alice = await stack.provision_user("alice-cal")
    bob = await stack.provision_user("bob-cal")
    carol = await stack.provision_user("carol-cal")
    # Bob's personal calendar; Alice adds an event onto it (could be a
    # household "this is on your calendar" obligation).
    bobs_cal = Calendar(
        id="cal-bob",
        name="Bob",
        color="#4A90E2",
        owner_username=bob.username,
        calendar_type="personal",
    )
    await stack.calendar_repo.save_calendar(bobs_cal)
    event = CalendarEvent(
        id="e1",
        calendar_id="cal-bob",
        summary="Dentist appointment",
        created_by=alice.user_id,
        start=datetime(2026, 5, 1, 10, tzinfo=UTC),
        end=datetime(2026, 5, 1, 11, tzinfo=UTC),
    )
    await stack.bus.publish(CalendarEventCreated(event=event))
    # Owner gets the bell.
    assert any(
        n.type == "calendar_event_created"
        for n in await stack.notif_repo.list(bob.user_id, limit=10)
    )
    # Creator does not.
    assert not any(
        n.type == "calendar_event_created"
        for n in await stack.notif_repo.list(alice.user_id, limit=10)
    )
    # Unrelated household member does not.
    assert not any(
        n.type == "calendar_event_created"
        for n in await stack.notif_repo.list(carol.user_id, limit=10)
    )


async def test_calendar_event_created_on_own_calendar_notifies_nobody(stack):
    """Adding an event to your own personal calendar must not
    self-notify."""
    from socialhome.domain.calendar import Calendar, CalendarEvent
    from socialhome.domain.events import CalendarEventCreated

    alice = await stack.provision_user("alice-self")
    bob = await stack.provision_user("bob-self")
    cal = Calendar(
        id="cal-alice",
        name="Alice",
        color="#4A90E2",
        owner_username=alice.username,
        calendar_type="personal",
    )
    await stack.calendar_repo.save_calendar(cal)
    event = CalendarEvent(
        id="e-self",
        calendar_id="cal-alice",
        summary="Lift weights",
        created_by=alice.user_id,
        start=datetime(2026, 5, 1, 7, tzinfo=UTC),
        end=datetime(2026, 5, 1, 8, tzinfo=UTC),
    )
    await stack.bus.publish(CalendarEventCreated(event=event))
    assert not any(
        n.type == "calendar_event_created"
        for n in await stack.notif_repo.list(alice.user_id, limit=10)
    )
    assert not any(
        n.type == "calendar_event_created"
        for n in await stack.notif_repo.list(bob.user_id, limit=10)
    )


async def test_calendar_event_created_on_space_calendar_notifies_members(stack):
    """A space calendar event has no row in ``calendars`` — the
    ``calendar_id`` is the space_id directly. Recipients are the
    space's members (except the creator)."""
    from socialhome.domain.calendar import CalendarEvent
    from socialhome.domain.events import CalendarEventCreated
    from socialhome.repositories.space_post_repo import SqliteSpacePostRepo
    from socialhome.services.space_service import SpaceService

    alice = await stack.provision_user("alice-sp")
    bob = await stack.provision_user("bob-sp")
    carol = await stack.provision_user("carol-sp")  # not a space member
    spost_repo = SqliteSpacePostRepo(stack.db)
    space_svc = SpaceService(
        stack.space_repo,
        spost_repo,
        SqliteUserRepo(stack.db),
        stack.bus,
        own_instance_id="iid",
    )
    space = await space_svc.create_space(owner_username="alice-sp", name="Crew")
    await space_svc.add_member(space.id, actor_username="alice-sp", user_id=bob.user_id)
    event = CalendarEvent(
        id="se1",
        calendar_id=space.id,
        summary="Saturday ride",
        created_by=alice.user_id,
        start=datetime(2026, 5, 1, 9, tzinfo=UTC),
        end=datetime(2026, 5, 1, 12, tzinfo=UTC),
    )
    await stack.bus.publish(CalendarEventCreated(event=event))
    # Member gets it.
    assert any(
        n.type == "calendar_event_created"
        for n in await stack.notif_repo.list(bob.user_id, limit=10)
    )
    # Creator (also a member) does not.
    assert not any(
        n.type == "calendar_event_created"
        for n in await stack.notif_repo.list(alice.user_id, limit=10)
    )
    # Non-member doesn't either.
    assert not any(
        n.type == "calendar_event_created"
        for n in await stack.notif_repo.list(carol.user_id, limit=10)
    )


async def test_calendar_event_first_learned_by_sync_rings_no_bell(stack):
    """An event this household catches up on by §25.6 sync gets its feed
    card, but no bell — as for a post learned by sync."""
    from socialhome.domain.calendar import CalendarEvent
    from socialhome.domain.events import CalendarEventCreated
    from socialhome.repositories.space_post_repo import SqliteSpacePostRepo
    from socialhome.services.space_service import SpaceService

    alice = await stack.provision_user("alice-sync")
    bob = await stack.provision_user("bob-sync")
    space_svc = SpaceService(
        stack.space_repo,
        SqliteSpacePostRepo(stack.db),
        SqliteUserRepo(stack.db),
        stack.bus,
        own_instance_id="iid",
    )
    space = await space_svc.create_space(owner_username="alice-sync", name="Crew")
    await space_svc.add_member(
        space.id, actor_username="alice-sync", user_id=bob.user_id
    )
    event = CalendarEvent(
        id="se-sync",
        calendar_id=space.id,
        summary="Saturday ride",
        created_by=alice.user_id,
        start=datetime(2026, 5, 1, 9, tzinfo=UTC),
        end=datetime(2026, 5, 1, 12, tzinfo=UTC),
    )
    await stack.bus.publish(CalendarEventCreated(event=event, synced=True))
    assert not any(
        n.type == "calendar_event_created"
        for n in await stack.notif_repo.list(bob.user_id, limit=10)
    )


async def test_remote_space_dissolved_notifies_each_member(stack):
    """A remote SPACE_DISSOLVED archived the space read-only; every local
    member gets a one-time ``space_dissolved`` notification (the space is
    still viewable as an archive)."""
    from socialhome.domain.events import RemoteSpaceDissolved
    from socialhome.repositories.space_post_repo import SqliteSpacePostRepo
    from socialhome.services.space_service import SpaceService

    alice = await stack.provision_user("alice-rd")
    bob = await stack.provision_user("bob-rd")
    spost_repo = SqliteSpacePostRepo(stack.db)
    space_svc = SpaceService(
        stack.space_repo,
        spost_repo,
        SqliteUserRepo(stack.db),
        stack.bus,
        own_instance_id="iid",
    )
    space = await space_svc.create_space(owner_username="alice-rd", name="Crew")
    await space_svc.add_member(space.id, actor_username="alice-rd", user_id=bob.user_id)
    # An earlier row about the space's content goes with it (0129).
    await stack.notif_svc._save_notif(
        new_notification(user_id=bob.user_id, type="space_post_created", title="t"),
        about=NotificationSubject("space_post:p1", space.id),
        actor_user_id=alice.user_id,
    )

    await stack.bus.publish(RemoteSpaceDissolved(space_id=space.id))

    for user in (alice, bob):
        notes = await stack.notif_repo.list(user.user_id, limit=10)
        assert [n.type for n in notes] == ["space_dissolved"], user.user_id
        dissolved = [n for n in notes if n.type == "space_dissolved"]
        assert len(dissolved) == 1, user.user_id
        assert dissolved[0].object_key == f"space:{space.id}"
        assert space.name in dissolved[0].title
        assert dissolved[0].link_url == f"/spaces/{space.id}"


async def test_remote_space_dissolved_rebroadcast_dedupes(stack):
    """A re-broadcast of SPACE_DISSOLVED (fresh msg_id) must not re-notify
    every member. Publishing ``RemoteSpaceDissolved`` twice for the same
    space yields ONE unread ``space_dissolved`` row per member, not two."""
    from socialhome.domain.events import RemoteSpaceDissolved
    from socialhome.repositories.space_post_repo import SqliteSpacePostRepo
    from socialhome.services.space_service import SpaceService

    alice = await stack.provision_user("alice-rdd")
    bob = await stack.provision_user("bob-rdd")
    spost_repo = SqliteSpacePostRepo(stack.db)
    space_svc = SpaceService(
        stack.space_repo,
        spost_repo,
        SqliteUserRepo(stack.db),
        stack.bus,
        own_instance_id="iid",
    )
    space = await space_svc.create_space(owner_username="alice-rdd", name="Crew")
    await space_svc.add_member(
        space.id, actor_username="alice-rdd", user_id=bob.user_id
    )

    await stack.bus.publish(RemoteSpaceDissolved(space_id=space.id))
    await stack.bus.publish(RemoteSpaceDissolved(space_id=space.id))  # re-broadcast

    for user in (alice, bob):
        notes = await stack.notif_repo.list(user.user_id, limit=10)
        dissolved = [
            n for n in notes if n.type == "space_dissolved" and n.read_at is None
        ]
        assert len(dissolved) == 1, user.user_id


async def test_remote_space_dissolved_unknown_space_is_noop(stack):
    from socialhome.domain.events import RemoteSpaceDissolved

    await stack.bus.publish(RemoteSpaceDissolved(space_id="nope"))  # no raise


async def test_remote_space_dissolved_reason_dissolved_keeps_was_dissolved(stack):
    """When the space's archived_reason is 'dissolved', the notice keeps the
    'was dissolved' wording."""
    from socialhome.domain.events import RemoteSpaceDissolved
    from socialhome.repositories.space_post_repo import SqliteSpacePostRepo
    from socialhome.services.space_service import SpaceService

    alice = await stack.provision_user("alice-rdis")
    spost_repo = SqliteSpacePostRepo(stack.db)
    space_svc = SpaceService(
        stack.space_repo,
        spost_repo,
        SqliteUserRepo(stack.db),
        stack.bus,
        own_instance_id="iid",
    )
    space = await space_svc.create_space(owner_username="alice-rdis", name="Crew")
    await stack.space_repo.set_archived(space.id, True, reason="dissolved")

    await stack.bus.publish(RemoteSpaceDissolved(space_id=space.id))

    notes = await stack.notif_repo.list(alice.user_id, limit=10)
    dissolved = [n for n in notes if n.type == "space_dissolved"]
    assert len(dissolved) == 1
    assert "was dissolved" in dissolved[0].title
    assert space.name in dissolved[0].title


async def test_remote_space_dissolved_reason_removed_says_no_longer_member(stack):
    """When the space's archived_reason is 'removed' (we were removed from a
    still-existing space), the notice reads 'no longer a member'."""
    from socialhome.domain.events import RemoteSpaceDissolved
    from socialhome.repositories.space_post_repo import SqliteSpacePostRepo
    from socialhome.services.space_service import SpaceService

    alice = await stack.provision_user("alice-rrem")
    spost_repo = SqliteSpacePostRepo(stack.db)
    space_svc = SpaceService(
        stack.space_repo,
        spost_repo,
        SqliteUserRepo(stack.db),
        stack.bus,
        own_instance_id="iid",
    )
    space = await space_svc.create_space(owner_username="alice-rrem", name="Crew")
    await stack.space_repo.set_archived(space.id, True, reason="removed")

    await stack.bus.publish(RemoteSpaceDissolved(space_id=space.id))

    notes = await stack.notif_repo.list(alice.user_id, limit=10)
    removed = [n for n in notes if n.type == "space_dissolved"]
    assert len(removed) == 1
    assert "no longer a member" in removed[0].title
    assert space.name in removed[0].title
    assert removed[0].link_url == f"/spaces/{space.id}"


# ─── TaskCompleted handler ─────────────────────────────────────────────


async def test_task_completed_notifies_assignees(stack):
    from socialhome.domain.events import TaskCompleted

    alice = await stack.provision_user("alice-tc")
    bob = await stack.provision_user("bob-tc")
    now = datetime(2026, 5, 1, tzinfo=UTC)
    task = Task(
        id="t1",
        list_id="l1",
        title="Buy milk",
        status=TaskStatus.DONE,
        position=0,
        created_by="me",
        created_at=now,
        updated_at=now,
        assignees=(bob.user_id,),
    )
    await stack.bus.publish(
        TaskCompleted(
            task=task,
            completed_by=alice.user_id,
        )
    )
    notifs = await stack.notif_repo.list(bob.user_id, limit=10)
    assert any(n.type == "task_completed" for n in notifs)


async def _space_task_env(stack, sid: str, member_ids: list[str]) -> None:
    owner = await stack.provision_user(f"owner-{sid}")
    await stack.db.enqueue(
        "INSERT INTO spaces(id, name, owner_instance_id, owner_username,"
        " identity_public_key) VALUES(?, 'S', 'inst', ?, ?)",
        (sid, owner.username, "ab" * 32),
    )
    for uid in member_ids:
        await stack.db.enqueue(
            "INSERT INTO space_members(space_id, user_id, role) VALUES(?, ?, 'member')",
            (sid, uid),
        )


def _space_task(*, assignees=(), status=TaskStatus.TODO) -> Task:
    now = datetime(2026, 5, 1, tzinfo=UTC)
    return Task(
        id="st1",
        list_id="sl1",
        title="Space secret",
        status=status,
        position=0,
        created_by="me",
        created_at=now,
        updated_at=now,
        assignees=assignees,
    )


async def test_space_task_assigned_skips_a_non_member(stack):
    from socialhome.domain.events import TaskAssigned

    member = await stack.provision_user("member-ta")
    outsider = await stack.provision_user("outsider-ta")
    await _space_task_env(stack, "sp-ta", [member.user_id])
    for uid in (member.user_id, outsider.user_id):
        await stack.bus.publish(
            TaskAssigned(task=_space_task(), assigned_to=uid, space_id="sp-ta")
        )
    assert await stack.notif_repo.list(outsider.user_id, limit=10) == []
    got = await stack.notif_repo.list(member.user_id, limit=10)
    assert [n.type for n in got] == ["task_assigned"]


async def test_space_task_completed_links_to_the_task_in_the_space(stack):
    from socialhome.domain.events import TaskCompleted

    alice = await stack.provision_user("alice-stc")
    bob = await stack.provision_user("bob-stc")
    outsider = await stack.provision_user("outsider-stc")
    await _space_task_env(stack, "sp-tc", [alice.user_id, bob.user_id])
    await stack.bus.publish(
        TaskCompleted(
            task=_space_task(
                assignees=(bob.user_id, outsider.user_id), status=TaskStatus.DONE
            ),
            completed_by=alice.user_id,
            space_id="sp-tc",
        )
    )
    notifs = await stack.notif_repo.list(bob.user_id, limit=10)
    assert [n.link_url for n in notifs] == ["/spaces/sp-tc/tasks?list=sl1&task=st1"]
    assert await stack.notif_repo.list(outsider.user_id, limit=10) == []


async def test_household_task_completed_links_to_the_task_in_organize(stack):
    from socialhome.domain.events import TaskCompleted

    alice = await stack.provision_user("alice-htc")
    bob = await stack.provision_user("bob-htc")
    await stack.bus.publish(
        TaskCompleted(
            task=_space_task(assignees=(bob.user_id,), status=TaskStatus.DONE),
            completed_by=alice.user_id,
        )
    )
    notifs = await stack.notif_repo.list(bob.user_id, limit=10)
    assert [n.link_url for n in notifs] == ["/organize?list=sl1&task=st1"]


# ─── SpacePostModerated handler ───────────────────────────────────────


async def test_space_post_moderated_notifies_author(stack):
    from socialhome.domain.events import SpacePostModerated
    from socialhome.domain.post import Post, PostType

    author = await stack.provision_user("author-mod")
    post = Post(
        id="p-mod",
        author=author.user_id,
        type=PostType.TEXT,
        content="test",
        created_at=datetime(2026, 5, 1, tzinfo=UTC),
    )
    await stack.bus.publish(
        SpacePostModerated(
            space_id="sp-1",
            post=post,
            moderated_by="admin",
        )
    )
    notifs = await stack.notif_repo.list(author.user_id, limit=10)
    assert any(n.type == "post_moderated" for n in notifs)


# ── Momentum (§Momentum) ──────────────────────────────────────────────


async def test_moment_reaction_notifies_author(stack):
    from socialhome.domain.events import MomentReactionChanged

    a = await stack.provision_user("anna")
    b = await stack.provision_user("bob")
    await stack.bus.publish(
        MomentReactionChanged(
            moment_id="m-1",
            reactor_user_id=b.user_id,
            author_user_id=a.user_id,
            emoji="🔥",
        )
    )
    notifs = await stack.notif_repo.list(a.user_id, limit=10)
    assert any(n.type == "moment_reacted" and "🔥" in n.title for n in notifs)
    # bob (the reactor) gets nothing.
    assert await stack.notif_repo.list(b.user_id, limit=10) == []


async def test_moment_self_react_silent(stack):
    from socialhome.domain.events import MomentReactionChanged

    a = await stack.provision_user("anna")
    await stack.bus.publish(
        MomentReactionChanged(
            moment_id="m-1",
            reactor_user_id=a.user_id,
            author_user_id=a.user_id,
            emoji="❤️",
        )
    )
    assert await stack.notif_repo.list(a.user_id, limit=10) == []


async def test_moment_clear_reaction_silent(stack):
    """Clearing your reaction shouldn't ping the author again."""
    from socialhome.domain.events import MomentReactionChanged

    a = await stack.provision_user("anna")
    b = await stack.provision_user("bob")
    await stack.bus.publish(
        MomentReactionChanged(
            moment_id="m-1",
            reactor_user_id=b.user_id,
            author_user_id=a.user_id,
            emoji=None,
        )
    )
    assert await stack.notif_repo.list(a.user_id, limit=10) == []


async def test_moment_reply_notifies_parent_author(stack):
    a = await stack.provision_user("anna")
    b = await stack.provision_user("bob")
    # Top-level moment from anna — does NOT notify anyone.
    await stack.bus.publish(
        MomentCreated(
            moment_id="m-root",
            author_user_id=a.user_id,
            content="root",
            media_url=None,
            media_type=None,
            duration_ms=None,
            parent_moment_id=None,
            parent_author_user_id=None,
            origin_instance_id="self",
            expires_at="2026-12-01T00:00:00+00:00",
        )
    )
    assert await stack.notif_repo.list(a.user_id, limit=10) == []
    # bob replies — anna gets the ping.
    await stack.bus.publish(
        MomentCreated(
            moment_id="m-reply",
            author_user_id=b.user_id,
            content="hey",
            media_url=None,
            media_type=None,
            duration_ms=None,
            parent_moment_id="m-root",
            parent_author_user_id=a.user_id,
            origin_instance_id="self",
            expires_at="2026-12-01T00:00:00+00:00",
        )
    )
    notifs = await stack.notif_repo.list(a.user_id, limit=10)
    assert any(n.type == "moment_replied" for n in notifs)
    # The link opens the parent with this reply picked out (UX r3 PR 10).
    (replied,) = [n for n in notifs if n.type == "moment_replied"]
    assert replied.link_url == "/momentum/m-root?reply=m-reply"


@pytest.mark.parametrize(
    ("hop_count", "received_via", "notified"),
    [(1, None, True), (2, None, False), (3, None, False), (1, "gfs", False)],
    ids=["paired", "2 hops", "3 hops", "gfs"],
)
async def test_a_protected_author_hears_of_replies_from_its_circle_only(
    stack, hop_count, received_via, notified
):
    """§CP.R (decision 14): a protected account sees moments from its
    household and paired households only — a reply from further away must
    not reach it as a notification naming a stranger either."""
    kid = await stack.provision_user("kid")
    await stack.db.enqueue(
        "UPDATE users SET child_protection_enabled=1 WHERE user_id=?", (kid.user_id,)
    )
    await stack.bus.publish(
        MomentCreated(
            moment_id="m-reply",
            author_user_id="u-remote",
            content="hey",
            media_url=None,
            media_type=None,
            duration_ms=None,
            parent_moment_id="m-root",
            parent_author_user_id=kid.user_id,
            origin_instance_id="inst-far",
            expires_at="2099-12-01T00:00:00+00:00",
            received_via=received_via,
            hop_count=hop_count,
        )
    )
    notifs = await stack.notif_repo.list(kid.user_id, limit=10)
    assert any(n.type == "moment_replied" for n in notifs) is notified


async def test_user_followed_notifies_recipient(stack):
    from socialhome.domain.events import UserFollowed

    a = await stack.provision_user("anna")
    b = await stack.provision_user("bob")
    await stack.bus.publish(
        UserFollowed(
            follower_user_id=b.user_id,
            followed_user_id=a.user_id,
        )
    )
    notifs = await stack.notif_repo.list(a.user_id, limit=10)
    assert any(n.type == "user_followed" for n in notifs)


async def test_user_self_follow_silent(stack):
    """Belt + braces — service-layer self-follow check is in user_service.
    The notification handler also short-circuits on self."""
    from socialhome.domain.events import UserFollowed

    a = await stack.provision_user("anna")
    await stack.bus.publish(
        UserFollowed(
            follower_user_id=a.user_id,
            followed_user_id=a.user_id,
        )
    )
    assert await stack.notif_repo.list(a.user_id, limit=10) == []


async def test_moment_reaction_remote_author_silent(stack):
    """Reactions for an author who lives on a peer instance get
    notified on the *peer's* side, not on this instance."""
    from socialhome.domain.events import MomentReactionChanged

    b = await stack.provision_user("bob")
    await stack.bus.publish(
        MomentReactionChanged(
            moment_id="m-1",
            reactor_user_id=b.user_id,
            author_user_id="uid-remote",  # lives on a peer
            emoji="🔥",
        )
    )
    # No local user has an unfilled bell — the reactor (bob) doesn't
    # get a self-ping, and the remote author has no local row.
    assert await stack.notif_repo.list(b.user_id, limit=10) == []


def _hl_reaction(reactor: str, author: str, emoji: str | None):
    return HighlightFrameReactionChanged(
        highlight_id="h-1",
        frame_id="f-1",
        reactor_user_id=reactor,
        author_user_id=author,
        emoji=emoji,
    )


async def test_highlight_reaction_notifies_the_author(stack):
    """A reaction on your highlight — a household member's, or one that
    arrived from a paired household (the same local event) — pings you
    once, linked to the highlight."""
    a = await stack.provision_user("anna")
    b = await stack.provision_user("bob")
    await stack.bus.publish(_hl_reaction(b.user_id, a.user_id, "❤️"))
    notifs = await stack.notif_repo.list(a.user_id, limit=10)
    assert [(n.type, n.link_url) for n in notifs] == [
        ("highlight_reacted", "/highlights/h-1")
    ]
    assert "❤️" in notifs[0].title
    assert await stack.notif_repo.list(b.user_id, limit=10) == []


async def test_highlight_reaction_quiet_cases(stack):
    """Your own reaction, a cleared one, a remote author (their household
    notifies them) and a blocked reactor send nothing."""
    a = await stack.provision_user("anna")
    b = await stack.provision_user("bob")
    await stack.bus.publish(_hl_reaction(a.user_id, a.user_id, "🔥"))
    await stack.bus.publish(_hl_reaction(b.user_id, a.user_id, None))
    await stack.bus.publish(_hl_reaction(b.user_id, "uid-remote", "🔥"))
    assert await stack.notif_repo.list(a.user_id, limit=10) == []
    assert await stack.notif_repo.list(b.user_id, limit=10) == []

    await SqliteUserRepo(stack.db).block(a.user_id, b.user_id)
    await stack.bus.publish(_hl_reaction(b.user_id, a.user_id, "🔥"))
    assert await stack.notif_repo.list(a.user_id, limit=10) == []


async def test_moment_top_level_no_notification(stack):
    """Top-level posts don't fire a notification — broadcast only."""
    from socialhome.domain.events import MomentCreated

    a = await stack.provision_user("anna")
    await stack.bus.publish(
        MomentCreated(
            moment_id="m-1",
            author_user_id=a.user_id,
            content="hi",
            media_url=None,
            media_type=None,
            duration_ms=None,
            parent_moment_id=None,
            parent_author_user_id=None,
            origin_instance_id="self",
            expires_at="2026-12-01T00:00:00+00:00",
        )
    )
    assert await stack.notif_repo.list(a.user_id, limit=10) == []


async def test_moment_self_reply_silent(stack):
    """Replying to your own thread shouldn't ping yourself."""
    from socialhome.domain.events import MomentCreated

    a = await stack.provision_user("anna")
    await stack.bus.publish(
        MomentCreated(
            moment_id="m-2",
            author_user_id=a.user_id,
            content="self reply",
            media_url=None,
            media_type=None,
            duration_ms=None,
            parent_moment_id="m-root",
            parent_author_user_id=a.user_id,
            origin_instance_id="self",
            expires_at="2026-12-01T00:00:00+00:00",
        )
    )
    assert await stack.notif_repo.list(a.user_id, limit=10) == []


async def test_moment_reply_remote_parent_silent(stack):
    """Reply to a parent whose author lives on a peer — no local notif."""
    from socialhome.domain.events import MomentCreated

    b = await stack.provision_user("bob")
    await stack.bus.publish(
        MomentCreated(
            moment_id="m-3",
            author_user_id=b.user_id,
            content="hey",
            media_url=None,
            media_type=None,
            duration_ms=None,
            parent_moment_id="m-root",
            parent_author_user_id="uid-remote",
            origin_instance_id="self",
            expires_at="2026-12-01T00:00:00+00:00",
        )
    )
    assert await stack.notif_repo.list(b.user_id, limit=10) == []


async def test_moment_reply_without_parent_author_silent(stack):
    """Defensive: empty parent_author_user_id short-circuits the handler."""
    from socialhome.domain.events import MomentCreated

    b = await stack.provision_user("bob")
    await stack.bus.publish(
        MomentCreated(
            moment_id="m-4",
            author_user_id=b.user_id,
            content="hey",
            media_url=None,
            media_type=None,
            duration_ms=None,
            parent_moment_id="m-root",
            parent_author_user_id=None,
            origin_instance_id="self",
            expires_at="2026-12-01T00:00:00+00:00",
        )
    )
    assert await stack.notif_repo.list(b.user_id, limit=10) == []


async def test_user_followed_remote_recipient_silent(stack):
    """Following a remote user fires no local notification — the
    notification belongs to the followed user's home instance."""
    from socialhome.domain.events import UserFollowed

    a = await stack.provision_user("anna")
    await stack.bus.publish(
        UserFollowed(
            follower_user_id=a.user_id,
            followed_user_id="uid-remote",  # not local
        )
    )
    assert await stack.notif_repo.list(a.user_id, limit=10) == []


async def test_space_location_feature_enabled_notifies_non_actor_members(stack):
    """Enabling feature_location creates a notification for every member
    except the actor who flipped the toggle."""
    from socialhome.crypto import derive_instance_id, generate_identity_keypair
    from socialhome.domain.events import SpaceLocationFeatureEnabled
    from socialhome.repositories.space_post_repo import SqliteSpacePostRepo
    from socialhome.services.space_service import SpaceService

    # Need a space service to create a proper space with members.
    kp = generate_identity_keypair()
    iid = derive_instance_id(kp.public_key)

    space_repo = _space_repo(stack.db)
    space_post_repo = SqliteSpacePostRepo(stack.db)
    space_svc = SpaceService(
        space_repo,
        space_post_repo,
        stack.notif_svc._users,
        stack.bus,
        own_instance_id=iid,
    )

    anna = await stack.provision_user("anna", is_admin=True)
    bob = await stack.provision_user("bob")
    carol = await stack.provision_user("carol")

    space = await space_svc.create_space(owner_username="anna", name="FamSpace")
    await space_svc.add_member(space.id, actor_username="anna", user_id=bob.user_id)
    await space_svc.add_member(space.id, actor_username="anna", user_id=carol.user_id)

    await stack.bus.publish(
        SpaceLocationFeatureEnabled(
            space_id=space.id,
            space_name="FamSpace",
            actor_user_id=anna.user_id,
        )
    )

    # Actor (anna) should NOT get a notification.
    anna_notifs = await stack.notif_repo.list(anna.user_id, limit=10)
    assert all(n.type != "space_location_enabled" for n in anna_notifs)

    # bob and carol SHOULD each get one.
    bob_notifs = await stack.notif_repo.list(bob.user_id, limit=10)
    assert any(n.type == "space_location_enabled" for n in bob_notifs)

    carol_notifs = await stack.notif_repo.list(carol.user_id, limit=10)
    assert any(n.type == "space_location_enabled" for n in carol_notifs)

    # Verify the notification body points at the settings page.
    loc_notif = next(n for n in bob_notifs if n.type == "space_location_enabled")
    assert "FamSpace" in loc_notif.title
    assert loc_notif.link_url == "/settings#privacy"


# ─── AppChallengeReceived handler (Task 7) ─────────────────────────────────


async def test_on_app_challenge_received_creates_row_for_target(stack):
    """An app challenge raises a bell row for the target, titled with the
    challenger's display name."""
    from socialhome.domain.events import AppChallengeReceived

    target = await stack.provision_user("target")
    await stack.bus.publish(
        AppChallengeReceived(
            app_id="chess",
            session_id="sess-xyz",
            to_user_id=target.user_id,
            from_display="Magnus",
        )
    )
    notifs = await stack.notif_repo.list(target.user_id, limit=10)
    rows = [n for n in notifs if n.type == "app_challenge"]
    assert len(rows) == 1
    assert rows[0].user_id == target.user_id
    assert "Magnus" in rows[0].title


async def test_on_app_challenge_received_push_is_title_only(stack):
    """The challenge push carries only a title — no body / UGC payload."""
    from socialhome.domain.events import AppChallengeReceived

    target = await stack.provision_user("target")
    push = _CapturingPush()
    stack.notif_svc.attach_push_service(push)
    await stack.bus.publish(
        AppChallengeReceived(
            app_id="chess",
            session_id="sess-xyz",
            to_user_id=target.user_id,
            from_display="Magnus",
        )
    )
    assert push.calls
    payload = push.calls[-1][1]
    assert "Magnus" in payload.title
    # PushPayload has no body field — title-only is structural (§25.3).
    assert not hasattr(payload, "body")


async def test_a_continued_game_is_its_own_needs_you_row(stack):
    """An old game picked up again reads "… wants to continue your … game"
    and files as ``app_challenge_continue`` (Play / Decline as an invite)."""
    from socialhome.domain.events import AppChallengeReceived

    target = await stack.provision_user("target")
    await stack.bus.publish(
        AppChallengeReceived(
            app_id="chess",
            session_id="old-game",
            to_user_id=target.user_id,
            from_display="Magnus",
            continued=True,
        )
    )
    notifs = await stack.notif_repo.list(target.user_id, limit=10)
    (row,) = [n for n in notifs if n.type == "app_challenge_continue"]
    assert "Magnus" in row.title and "continue" in row.title
    assert row.object_key == "app_session:chess/old-game"


async def test_space_join_approved_for_a_non_local_user_saves_nothing(stack):
    """A §D2 cross-household applicant — or an admin/mod elevation of one —
    is approved with a ``user_id`` that has no local ``users`` row. The
    handler must not try to save a notification for it (the ``notifications``
    FK to ``users`` would fail and the whole SpaceJoinApproved handler would
    crash). It notifies the applicant over federation instead.
    """
    from socialhome.domain.events import SpaceJoinApproved
    from socialhome.repositories.space_post_repo import SqliteSpacePostRepo
    from socialhome.services.space_service import SpaceService

    await stack.provision_user("anna")
    space_repo = _space_repo(stack.db)
    space_svc = SpaceService(
        space_repo,
        SqliteSpacePostRepo(stack.db),
        SqliteUserRepo(stack.db),
        stack.bus,
        own_instance_id="iid",
    )
    space = await space_svc.create_space(owner_username="anna", name="S")

    # Call the handler DIRECTLY (the bus swallows handler exceptions, which
    # would hide the crash): it must return cleanly, not raise the users-FK
    # IntegrityError, and save nothing for the non-local user.
    await stack.notif_svc.on_space_join_approved(
        SpaceJoinApproved(
            space_id=space.id,
            user_id="remote-user-not-local",
            request_id="req-1",
            approved_by="uid-anna",
        )
    )
    rows = await stack.notif_repo.list("remote-user-not-local", limit=50)
    assert rows == []


async def _transfer_space(stack):
    """anna owns a space with bob in it, on the notification stack's bus."""
    await stack.provision_user("anna")
    bob = await stack.provision_user("bob")
    space_svc = SpaceService(
        stack.space_repo,
        SqliteSpacePostRepo(stack.db),
        SqliteUserRepo(stack.db),
        stack.bus,
        own_instance_id="iid",
    )
    space = await space_svc.create_space(owner_username="anna", name="Family")
    await space_svc.add_member(space.id, actor_username="anna", user_id=bob.user_id)
    return space_svc, space, bob


async def test_ownership_transfer_tells_the_new_owner(stack):
    space_svc, space, bob = await _transfer_space(stack)
    await space_svc.transfer_ownership(
        space.id, actor_username="anna", to_user_id=bob.user_id
    )
    rows = await stack.notif_repo.list(bob.user_id, limit=50)
    owned = [r for r in rows if r.type == "space_ownership_transferred"]
    assert len(owned) == 1
    assert owned[0].title == "You now own Family"
    assert owned[0].link_url == f"/spaces/{space.id}/settings"


async def test_ownership_transfer_notification_skips_non_local_and_other_changes(
    stack,
):
    """A host's transfer seen on a member household names a user who isn't
    local; any other config change is not about ownership at all."""
    _svc, space, bob = await _transfer_space(stack)
    await stack.notif_svc.on_space_ownership_transferred(
        SpaceConfigChanged(
            space_id=space.id,
            event_type="ownership_transferred",
            payload={"new_owner_user_id": "remote-user-not-local"},
            sequence=2,
        )
    )
    await stack.notif_svc.on_space_ownership_transferred(
        SpaceConfigChanged(
            space_id=space.id,
            event_type="renamed",
            payload={"new_owner_user_id": bob.user_id},
            sequence=3,
        )
    )
    await stack.notif_svc.on_space_ownership_transferred(
        SpaceConfigChanged(
            space_id=space.id,
            event_type="ownership_transferred",
            payload={},
            sequence=4,
        )
    )
    assert await stack.notif_repo.list("remote-user-not-local", limit=50) == []
    rows = await stack.notif_repo.list(bob.user_id, limit=50)
    assert [r for r in rows if r.type == "space_ownership_transferred"] == []


async def test_space_mention_from_remote_author_names_them(stack):
    """A federated post by a remote member names that member, not
    "Someone" (the author lives in ``remote_users``)."""
    _space_svc, space, u = await _mention_space(stack, "bob")
    await stack.db.enqueue(
        "INSERT INTO remote_instances(id, display_name, remote_identity_pk,"
        " key_self_to_remote, key_remote_to_self, remote_inbox_url,"
        " local_inbox_id, status, source) VALUES('peer-r', 'peer-r', ?, 'k1',"
        " 'k2', 'https://peer-r/wh', 'wh-peer-r', 'confirmed', 'manual')",
        ("00" * 32,),
    )
    await SqliteUserRepo(stack.db).upsert_remote(
        RemoteUser(
            user_id="r-zoe",
            instance_id="peer-r",
            remote_username="zoe",
            display_name="Zoe Remote",
        )
    )
    await stack.bus.publish(
        SpacePostCreated(
            post=Post(
                id="p-remote",
                author="r-zoe",
                type=PostType.TEXT,
                content="@bob hi",
                created_at=datetime.now(UTC),
            ),
            space_id=space.id,
            mentions=(
                Mention(type=MentionType.USER, raw="@bob", user_id=u["bob"].user_id),
            ),
            origin_instance_id="peer-r",
        )
    )
    notes = [
        n
        for n in await stack.notif_repo.list(u["bob"].user_id, limit=50)
        if n.type == "space_mention"
    ]
    assert [n.title for n in notes] == ["Zoe Remote mentioned you in M"]


# ─── @here ───────────────────────────────────────────────────────────────

_HERE_TYPES = _CONTENT_TYPES | {"space_here"}


async def _here_types(stack, user):
    notes = await stack.notif_repo.list(user.user_id, limit=50)
    return [n.type for n in reversed(notes) if n.type in _HERE_TYPES]


async def _here_space(stack, *, allow=True, levels=None):
    space_svc, space, u = await _mention_space(
        stack, "bob", "carl", "erin", "dan", levels=levels
    )
    await space_svc.update_config(
        space.id, actor_username="anna", allow_here_mention=allow
    )
    return space_svc, space, u


async def _post(space_svc, space, author, content):
    return await space_svc.create_post(
        space.id, author_user_id=author.user_id, type=PostType.TEXT, content=content
    )


async def test_here_notifies_all_and_mentions_levels_not_muted_or_author(stack):
    space_svc, space, u = await _here_space(
        stack, levels={"carl": "mentions", "erin": "muted"}
    )
    await _post(space_svc, space, u["anna"], "@here dinner is ready")
    notes = [
        n
        for n in await stack.notif_repo.list(u["bob"].user_id, limit=50)
        if n.type == "space_here"
    ]
    assert [n.title for n in notes] == ["anna notified everyone in M"]
    assert await _here_types(stack, u["carl"]) == ["space_here"]  # mentions level
    assert await _here_types(stack, u["erin"]) == []  # muted
    assert await _here_types(stack, u["anna"]) == []  # author


async def test_here_reaches_a_follower_too(stack):
    """P10 (owner 2026-11-27): ``@here`` pages every seat — a follower's
    included."""
    space_svc, space, u = await _here_space(stack)
    await stack.space_repo.save_member(
        SpaceMember(
            space_id=space.id, user_id=u["dan"].user_id, role="subscriber", joined_at=""
        )
    )
    await _post(space_svc, space, u["anna"], "@here dinner is ready")
    assert await _here_types(stack, u["dan"]) == ["space_here"]


async def test_here_and_direct_mention_is_one_bell(stack):
    """A member both @-mentioned and covered by @here gets the direct
    mention only — never two bells for one post."""
    space_svc, space, u = await _here_space(stack)
    await _post(space_svc, space, u["anna"], "@here and especially @bob")
    assert await _here_types(stack, u["bob"]) == ["space_mention"]
    assert await _here_types(stack, u["carl"]) == ["space_here"]


async def test_here_push_is_title_only(stack):
    space_svc, space, u = await _here_space(stack)
    sent = []

    class _Push:
        async def push_to_user(self, user_id, payload):
            sent.append((user_id, payload))

    stack.notif_svc.attach_push_service(_Push())
    await _post(space_svc, space, u["anna"], "@here secret plans")
    assert sent and all(p.title == "anna notified everyone in M" for _, p in sent)
    assert all("secret" not in p.to_json() for _, p in sent)


async def test_here_from_plain_member_is_ignored(stack):
    """Owner/admin only: a member's @here is dropped at resolve time and the
    post notifies exactly as if it had no @here."""
    space_svc, space, u = await _here_space(stack, levels={"carl": "mentions"})
    await _post(space_svc, space, u["bob"], "@here look at this")
    assert await _here_types(stack, u["carl"]) == []
    assert await _here_types(stack, u["dan"]) == ["space_post_created"]


async def test_here_ignored_when_space_toggle_off(stack):
    space_svc, space, u = await _here_space(
        stack, allow=False, levels={"carl": "mentions"}
    )
    await _post(space_svc, space, u["anna"], "@here anyone?")
    assert await _here_types(stack, u["carl"]) == []
    assert await _here_types(stack, u["bob"]) == ["space_post_created"]


async def _age_here_rows(stack, seconds: int) -> None:
    """Move every ``space_here`` row *seconds* into the past."""
    stamp = (datetime.now(UTC) - timedelta(seconds=seconds)).isoformat()
    await stack.db.enqueue(
        "UPDATE notifications SET created_at=? WHERE type='space_here'", (stamp,)
    )


async def test_here_is_rate_limited_per_space(stack):
    """One @here per space per 10 min, whoever sends it: a second one inside
    the window notifies like a plain post; after the window it pages again."""
    space_svc, space, u = await _here_space(stack, levels={"carl": "mentions"})
    await stack.db.enqueue(
        "UPDATE space_members SET role='admin' WHERE space_id=? AND user_id=?",
        (space.id, u["erin"].user_id),
    )
    await _post(space_svc, space, u["anna"], "@here one")
    await _post(space_svc, space, u["erin"], "@here two")  # another admin
    assert await _here_types(stack, u["bob"]) == ["space_here", "space_post_created"]
    assert await _here_types(stack, u["carl"]) == ["space_here"]
    await _age_here_rows(stack, 601)
    await _post(space_svc, space, u["anna"], "@here three")
    assert await _here_types(stack, u["carl"]) == ["space_here", "space_here"]


async def test_here_cooldown_survives_a_restart(stack):
    """The window is read back from the rows it wrote — a fresh service (a
    restart) still sees it; nothing is kept in memory."""
    space_svc, space, u = await _here_space(stack)
    await _post(space_svc, space, u["anna"], "@here one")
    fresh = NotificationService(
        stack.notif_repo, SqliteUserRepo(stack.db), stack.space_repo, EventBus()
    )
    assert not await fresh._here_window_open(space.id)
    await _age_here_rows(stack, 601)
    assert await fresh._here_window_open(space.id)


async def test_here_in_comment_notifies_members(stack):
    space_svc, space, u = await _here_space(stack, levels={"carl": "mentions"})
    post = await _post(space_svc, space, u["bob"], "plain")
    await space_svc.add_comment(
        post.id, author_user_id=u["anna"].user_id, content="@here see above"
    )
    notes = [
        n
        for n in await stack.notif_repo.list(u["carl"].user_id, limit=50)
        if n.type in _HERE_TYPES
    ]
    assert [(n.type, n.title) for n in notes] == [
        ("space_here", "anna notified everyone in M")
    ]


# ─── Edits that add a mention ────────────────────────────────────────────


async def test_space_post_edit_notifies_only_newly_mentioned(stack):
    """Editing a post to add @carl rings carl (mention bell); bob, already
    mentioned, is not re-notified; nobody gets a generic bell for an edit."""
    space_svc, space, u = await _mention_space(
        stack, "bob", "carl", "dan", levels={"carl": "mentions"}
    )
    post = await _post(space_svc, space, u["anna"], "hi @bob")
    before = {k: await _types(stack, v) for k, v in u.items()}
    await space_svc.edit_post(
        post.id, editor_user_id=u["anna"].user_id, new_content="hi @bob and @carl"
    )
    assert await _types(stack, u["bob"]) == before["bob"] == ["space_mention"]
    assert await _types(stack, u["carl"]) == ["space_mention"]
    assert await _types(stack, u["dan"]) == before["dan"] == ["space_post_created"]
    # A second edit keeping both mentions notifies nobody again.
    await space_svc.edit_post(
        post.id, editor_user_id=u["anna"].user_id, new_content="hi @carl, @bob!"
    )
    assert await _types(stack, u["carl"]) == ["space_mention"]


async def test_space_post_edit_by_an_admin_never_notifies(stack):
    """A moderation edit of someone else's post isn't the author speaking —
    it adds nobody's mention."""
    space_svc, space, u = await _mention_space(stack, "bob", "carl")
    post = await _post(space_svc, space, u["bob"], "hello")
    await space_svc.edit_post(
        post.id, editor_user_id=u["anna"].user_id, new_content="hello @carl"
    )
    assert await _types(stack, u["carl"]) == ["space_post_created"]


async def test_space_comment_edit_notifies_only_newly_mentioned(stack):
    space_svc, space, u = await _mention_space(
        stack, "bob", "carl", levels={"carl": "muted"}
    )
    post = await _post(space_svc, space, u["anna"], "plain")
    c = await space_svc.add_comment(
        post.id, author_user_id=u["bob"].user_id, content="nice"
    )
    await space_svc.edit_comment(
        c.id, editor_user_id=u["bob"].user_id, new_content="nice @anna @carl"
    )
    notes = [
        n
        for n in await stack.notif_repo.list(u["anna"].user_id, limit=50)
        if n.type == "space_mention"
    ]
    assert [n.title for n in notes] == ["bob mentioned you in a comment in M"]
    assert "space_mention" not in await _types(stack, u["carl"])  # muted


async def test_here_added_on_edit_pages_once_and_stays_rate_limited(stack):
    """@here newly added on edit pages everyone (owner, toggle on); an edit
    that keeps it doesn't re-page; inside the 10-min window a fresh @here
    edit on another post pages nobody."""
    space_svc, space, u = await _here_space(stack, levels={"carl": "mentions"})
    p1 = await _post(space_svc, space, u["anna"], "dinner")
    await space_svc.edit_post(
        p1.id, editor_user_id=u["anna"].user_id, new_content="@here dinner"
    )
    assert await _here_types(stack, u["carl"]) == ["space_here"]
    await space_svc.edit_post(
        p1.id, editor_user_id=u["anna"].user_id, new_content="@here dinner now"
    )
    assert await _here_types(stack, u["carl"]) == ["space_here"]
    p2 = await _post(space_svc, space, u["anna"], "later")
    await space_svc.edit_post(
        p2.id, editor_user_id=u["anna"].user_id, new_content="@here later"
    )
    assert await _here_types(stack, u["carl"]) == ["space_here"]


async def test_edit_events_without_new_mentions_are_silent(stack):
    """Bare ``PostEdited`` / ``CommentUpdated`` (household feed, or no new
    mention) never notify."""
    space_svc, space, u = await _mention_space(stack, "bob")
    post = await _post(space_svc, space, u["anna"], "x")
    before = await _types(stack, u["bob"])
    await stack.bus.publish(PostEdited(post=post, space_id=space.id))
    await stack.bus.publish(PostEdited(post=post, new_mentions=(_m(u["bob"]),)))
    c = Comment(
        id="c-x",
        post_id=post.id,
        author=u["anna"].user_id,
        type=CommentType.TEXT,
        created_at=datetime.now(UTC),
        content="y",
    )
    await stack.bus.publish(CommentUpdated(post_id=post.id, comment=c))
    assert await _types(stack, u["bob"]) == before


class _BlockingCP:
    """Child-protection stand-in: a guardian block between two users."""

    def __init__(self, a: str, b: str) -> None:
        self._pairs = {a: frozenset({b}), b: frozenset({a})}

    async def guardian_block_counterparts(self, user_id: str) -> frozenset[str]:
        return self._pairs.get(user_id, frozenset())

    async def is_guardian_blocked(self, a: str, b: str) -> bool:
        return b in self._pairs.get(a, frozenset())

    async def is_restricted(self, user_id, capability) -> bool:
        return False

    def register_gate(self, gate) -> None:
        pass


async def test_dm_edit_mention_across_a_guardian_block_is_silent(stack):
    """A guardian block between sender and a member also stops the mention
    bell an edit would add; other newly mentioned members still get it."""
    anna = await stack.provision_user("anna-gb")
    kid = await stack.provision_user("kid-gb")
    carl = await stack.provision_user("carl-gb")
    await _named_group(stack, "g-gb", "G", anna, kid, carl)
    stack.notif_svc.attach_child_protection(_BlockingCP(anna.user_id, kid.user_id))
    await stack.bus.publish(
        DmMessageUpdated(
            conversation_id="g-gb",
            message_id="m-1",
            sender_user_id=anna.user_id,
            recipient_user_ids=(kid.user_id, carl.user_id),
            content="@kid-gb @carl-gb",
            edited_at=datetime.now(UTC),
            new_mentions=(_m(kid), _m(carl)),
            sender_display_name="Anna",
        )
    )
    assert await stack.notif_repo.list(kid.user_id) == []
    assert [n.type for n in await stack.notif_repo.list(carl.user_id)] == ["dm_mention"]


async def _queued_by_bob(stack):
    """anna owns a MODERATED space; bob's post is queued. Returns
    ``(mod, space, anna, bob, item)``."""
    a = await stack.provision_user("anna")
    b = await stack.provision_user("bob")
    space_svc = SpaceService(
        _space_repo(stack.db),
        SqliteSpacePostRepo(stack.db),
        SqliteUserRepo(stack.db),
        stack.bus,
        own_instance_id="iid",
    )
    space = await space_svc.create_space(owner_username="anna", name="Mod")
    await space_svc.add_member(space.id, actor_username="anna", user_id=b.user_id)
    await space_svc.update_config(
        space.id,
        actor_username="anna",
        features=SpaceFeatures(posts_access=SpaceFeatureAccess.MODERATED),
    )
    mod = _with_queue(stack, space_svc)
    with pytest.raises(ContentQueuedForReview) as exc:
        await space_svc.create_post(
            space.id, author_user_id=b.user_id, type=PostType.TEXT, content="secret"
        )
    return mod, space, a, b, exc.value.item


@pytest.mark.parametrize("outcome", ["approved", "rejected", "expired"])
async def test_moderation_decided_notifies_the_submitter_title_only(stack, outcome):
    """The submitter learns the outcome; the bell carries neither the
    content nor the moderator's reason (§25.3)."""
    mod, space, a, b, item = await _queued_by_bob(stack)
    if outcome == "approved":
        await mod.approve(space.id, item.id, actor_user_id=a.user_id)
    elif outcome == "rejected":
        await mod.reject(
            space.id, item.id, actor_user_id=a.user_id, reason="private reason"
        )
    else:
        await mod.expire_due(datetime.now(UTC) + timedelta(days=8))
    notes = [
        n
        for n in await stack.notif_repo.list(b.user_id, limit=50)
        if n.type == "moderation_decided"
    ]
    assert len(notes) == 1
    title = notes[0].title
    assert "Mod" in title
    assert {"approved": "approved", "rejected": "not approved", "expired": "expired"}[
        outcome
    ] in title
    assert "secret" not in title and "private reason" not in title
    # The owner gets no outcome bell for someone else's item.
    anna = await stack.notif_repo.list(a.user_id, limit=50)
    assert not [n for n in anna if n.type == "moderation_decided"]


async def test_moderation_decided_skips_a_submitter_who_left(stack):
    mod, space, a, b, item = await _queued_by_bob(stack)
    await stack.db.enqueue("DELETE FROM space_members WHERE user_id=?", (b.user_id,))
    await mod.reject(space.id, item.id, actor_user_id=a.user_id)
    notes = await stack.notif_repo.list(b.user_id, limit=50)
    assert not [n for n in notes if n.type == "moderation_decided"]


# ─── A remote household joins a space with a Reviewed feature (I3b) ─────


async def _reviewed_space_with_remote(stack, *, tasks_access="moderated"):
    a = await stack.provision_user("anna")
    space_svc = SpaceService(
        _space_repo(stack.db),
        SqliteSpacePostRepo(stack.db),
        SqliteUserRepo(stack.db),
        stack.bus,
        own_instance_id="iid",
    )
    space = await space_svc.create_space(owner_username="anna", name="Club")
    await stack.db.enqueue(
        "UPDATE spaces SET tasks_access=?, stickies_access='moderated' WHERE id=?",
        (tasks_access, space.id),
    )
    remote = SqliteSpaceRemoteMemberRepo(stack.db)
    stack.notif_svc.attach_remote_member_repo(remote)
    return a, space, remote


async def _seat_remote(stack, remote, space_id, user_id, inst="inst-remote"):
    await remote.add(
        space_id=space_id,
        instance_id=inst,
        user_id=user_id,
        user_pk=None,
        display_name=user_id,
    )
    await stack.bus.publish(
        SpaceRemoteSeatLive(space_id=space_id, instance_id=inst, user_id=user_id)
    )


async def test_first_remote_member_warns_admins_once_about_reviewed_features(stack):
    a, space, remote = await _reviewed_space_with_remote(stack)
    await _seat_remote(stack, remote, space.id, "u-r1")
    await _seat_remote(stack, remote, space.id, "u-r2")  # same household
    notes = [
        n
        for n in await stack.notif_repo.list(a.user_id, limit=50)
        if n.type == "moderation_unavailable"
    ]
    assert len(notes) == 1
    title = notes[0].title
    assert "Club" in title and "Tasks" in title and "Sticky notes" in title
    assert (
        notes[0].link_url
        == f"/spaces/{space.id}/settings/members?household=inst-remote"
    )


async def test_no_warning_without_a_reviewed_non_post_feature(stack):
    a, space, remote = await _reviewed_space_with_remote(stack, tasks_access="open")
    await stack.db.enqueue(
        "UPDATE spaces SET stickies_access='open', posts_access='moderated' WHERE id=?",
        (space.id,),
    )
    await _seat_remote(stack, remote, space.id, "u-r1")
    notes = await stack.notif_repo.list(a.user_id, limit=50)
    assert not [n for n in notes if n.type == "moderation_unavailable"]


class _PushSpy:
    def __init__(self) -> None:
        self.pushed: list[tuple[str, str]] = []

    async def push_to_user(self, user_id, payload) -> None:
        self.pushed.append((user_id, payload.tag))


async def test_unavailable_warning_pushes_once_per_household(stack):
    """N5: one push per (space, household). The same household leaving and
    rejoining (first seat again) bumps the bell in-app, it does not push
    again; a different household is news and pushes."""
    a, space, remote = await _reviewed_space_with_remote(stack)
    spy = _PushSpy()
    stack.notif_svc.attach_push_service(spy)
    await _seat_remote(stack, remote, space.id, "u-r1")
    # Mark it read, then the household rejoins after everyone left.
    await stack.notif_repo.mark_all_read(a.user_id)
    await remote.remove(space.id, "inst-remote", "u-r1")
    await _seat_remote(stack, remote, space.id, "u-r1")
    await _seat_remote(stack, remote, space.id, "u-o1", inst="inst-other")
    pushes = [p for p in spy.pushed if p[1].startswith("moderation_unavailable:")]
    assert len(pushes) == 2  # inst-remote once, inst-other once
    notes = [
        n
        for n in await stack.notif_repo.list(a.user_id, limit=50)
        if n.type == "moderation_unavailable"
    ]
    # In-app the rejoin shows again (a fresh unread row — the old one was
    # read); it just doesn't push.
    assert {n.link_url for n in notes} == {
        f"/spaces/{space.id}/settings/members?household={inst}"
        for inst in ("inst-other", "inst-remote")
    }
    assert any(n.read_at is None for n in notes if "inst-remote" in n.link_url)


async def test_unavailable_warning_keeps_a_row_stored_with_the_old_link(stack):
    """A bell row stored before the link pointed at Members & joining
    (``/settings?household=…``) stays that household's key: its rejoin
    does not push again and keeps that link. (The row predates 0129, so it
    has no object to regroup on: the rejoin's row is a new one.)"""
    a, space, remote = await _reviewed_space_with_remote(stack)
    spy = _PushSpy()
    stack.notif_svc.attach_push_service(spy)
    legacy = f"/spaces/{space.id}/settings?household=inst-remote"
    await stack.notif_repo.save(
        new_notification(
            user_id=a.user_id,
            type="moderation_unavailable",
            title="Reviewed isn't available",
            link_url=legacy,
        )
    )
    await _seat_remote(stack, remote, space.id, "u-r1")
    notes = [
        n
        for n in await stack.notif_repo.list(a.user_id, limit=50)
        if n.type == "moderation_unavailable"
    ]
    assert [n.link_url for n in notes] == [legacy, legacy]
    assert notes[0].object_key == f"space_household:{space.id}/inst-remote"
    assert not [p for p in spy.pushed if p[1].startswith("moderation_unavailable:")]


class _VersionedInstances:
    def __init__(self, versions: dict[str, int]) -> None:
        self._versions = versions

    async def get_instance(self, instance_id):
        version = self._versions.get(instance_id)
        if version is None:
            return None
        return SimpleNamespace(id=instance_id, proto_version=version)


async def test_a_v43_household_joining_a_reviewed_space_warns_nobody(stack):
    """v_43: Reviewed works across households — only a household too old to
    submit for review (its members' changes are refused) warns the admins."""
    a, space, remote = await _reviewed_space_with_remote(stack)
    stack.notif_svc.attach_federation_repo(
        _VersionedInstances({"inst-new": 43, "inst-old": 42})
    )
    await _seat_remote(stack, remote, space.id, "u-n1", inst="inst-new")
    notes = await stack.notif_repo.list(a.user_id, limit=50)
    assert not [n for n in notes if n.type == "moderation_unavailable"]
    await _seat_remote(stack, remote, space.id, "u-o1", inst="inst-old")
    notes = [
        n
        for n in await stack.notif_repo.list(a.user_id, limit=50)
        if n.type == "moderation_unavailable"
    ]
    assert [n.link_url for n in notes] == [
        f"/spaces/{space.id}/settings/members?household=inst-old"
    ]


async def test_post_restore_rotation_tells_the_owner_to_reconfirm_admins(stack):
    """v_44: after a backup / Recovery Kit restore the owner's spaces rotate
    and share the new seed with NOBODY; only the owner is told to re-confirm
    its admins (turning delegation back on shares as usual)."""
    alice = await stack.provision_user("alice-rs")
    bob = await stack.provision_user("bob-rs")
    space_svc = SpaceService(
        stack.space_repo,
        SqliteSpacePostRepo(stack.db),
        SqliteUserRepo(stack.db),
        stack.bus,
        own_instance_id="iid",
    )
    space = await space_svc.create_space(owner_username="alice-rs", name="Crew")
    await space_svc.add_member(space.id, actor_username="alice-rs", user_id=bob.user_id)

    await stack.bus.publish(SpaceAdminSeedsRetiredAfterRestore(space_id=space.id))

    owner_notes = [
        n
        for n in await stack.notif_repo.list(alice.user_id, limit=10)
        if n.type == "space_admins_reconfirm"
    ]
    assert len(owner_notes) == 1
    assert "Restored from backup" in owner_notes[0].title
    assert "review space admins" in owner_notes[0].title
    assert owner_notes[0].link_url == f"/spaces/{space.id}"
    assert not [
        n
        for n in await stack.notif_repo.list(bob.user_id, limit=10)
        if n.type == "space_admins_reconfirm"
    ]


async def test_space_report_notifies_content_authority_title_only(stack):
    """A space-scoped report tells the space's owner / admins / moderators —
    not plain members, not the reporter — with a title-only push (§25.3)."""
    from socialhome.domain.events import ReportFiled
    from socialhome.repositories.space_post_repo import SqliteSpacePostRepo
    from socialhome.services.space_service import SpaceService

    anna = await stack.provision_user("anna")
    mo = await stack.provision_user("mo")
    b = await stack.provision_user("bob")
    c = await stack.provision_user("cara")
    space_svc = SpaceService(
        _space_repo(stack.db),
        SqliteSpacePostRepo(stack.db),
        SqliteUserRepo(stack.db),
        stack.bus,
        own_instance_id="iid",
    )
    space = await space_svc.create_space(owner_username="anna", name="Club")
    for u in (mo, b, c):
        await space_svc.add_member(space.id, actor_username="anna", user_id=u.user_id)
    await space_svc.set_role(
        space.id, actor_username="anna", user_id=mo.user_id, role="moderator"
    )
    sent = []

    class _Push:
        async def push_to_user(self, user_id, payload):
            sent.append((user_id, payload))

    stack.notif_svc.attach_push_service(_Push())
    await stack.bus.publish(
        ReportFiled(
            report_id="r1",
            target_type="post",
            target_id="p1",
            category="harassment",
            reporter_user_id=b.user_id,
            space_id=space.id,
        )
    )
    # Household-level reports notify nobody here.
    await stack.bus.publish(
        ReportFiled(
            report_id="r2",
            target_type="post",
            target_id="p2",
            category="spam",
            reporter_user_id=b.user_id,
        )
    )
    # Unknown space: silent.
    await stack.bus.publish(
        ReportFiled(
            report_id="r3",
            target_type="post",
            target_id="p3",
            category="spam",
            reporter_user_id=b.user_id,
            space_id="gone",
        )
    )
    told = {uid for uid, _ in sent}
    assert told == {anna.user_id, mo.user_id}
    for _, payload in sent:
        assert "Club" in payload.title
        assert "harassment" not in payload.to_json()
    for u in (b, c):
        notes = await stack.notif_repo.list(u.user_id, limit=50)
        assert not any(n.type == "space_report" for n in notes)
    mo_n = await stack.notif_repo.list(mo.user_id, limit=50)
    assert [n.link_url for n in mo_n if n.type == "space_report"] == [
        f"/spaces/{space.id}/moderation"
    ]


async def test_a_join_request_links_the_admins_to_the_moderation_section(stack):
    """Join requests are decided in the space's Moderation section
    (``/spaces/{id}/moderation``) — the bell links there, not to the old
    ``#join-requests`` anchor on the space page."""
    anna = await stack.provision_user("anna")
    bob = await stack.provision_user("bob")
    space_svc = SpaceService(
        _space_repo(stack.db),
        SqliteSpacePostRepo(stack.db),
        SqliteUserRepo(stack.db),
        stack.bus,
        own_instance_id="iid",
    )
    space = await space_svc.create_space(owner_username="anna", name="Club")
    await stack.bus.publish(
        SpaceJoinRequested(space_id=space.id, user_id=bob.user_id, request_id="jr1")
    )
    notes = [
        n
        for n in await stack.notif_repo.list(anna.user_id, limit=10)
        if n.type == "space_join_requested"
    ]
    assert [n.link_url for n in notes] == [f"/spaces/{space.id}/moderation"]


async def test_space_report_about_a_moderator_does_not_notify_them(stack):
    from socialhome.domain.events import ReportFiled
    from socialhome.repositories.space_post_repo import SqliteSpacePostRepo
    from socialhome.services.space_service import SpaceService

    anna = await stack.provision_user("anna")
    mo = await stack.provision_user("mo")
    b = await stack.provision_user("bob")
    space_svc = SpaceService(
        _space_repo(stack.db),
        SqliteSpacePostRepo(stack.db),
        SqliteUserRepo(stack.db),
        stack.bus,
        own_instance_id="iid",
    )
    space = await space_svc.create_space(owner_username="anna", name="Club")
    for u in (mo, b):
        await space_svc.add_member(space.id, actor_username="anna", user_id=u.user_id)
    await space_svc.set_role(
        space.id, actor_username="anna", user_id=mo.user_id, role="moderator"
    )
    await stack.bus.publish(
        ReportFiled(
            report_id="r1",
            target_type="user",
            target_id=mo.user_id,
            category="harassment",
            reporter_user_id=b.user_id,
            space_id=space.id,
            subject_user_id=mo.user_id,
        )
    )
    mo_n = await stack.notif_repo.list(mo.user_id, limit=50)
    anna_n = await stack.notif_repo.list(anna.user_id, limit=50)
    assert not any(n.type == "space_report" for n in mo_n)
    assert any(n.type == "space_report" for n in anna_n)


async def test_space_report_about_the_sole_owner_still_tells_them(stack):
    """The owner is the space's only content authority: they are the one
    who can dismiss it, so they are told (title only)."""
    from socialhome.domain.events import ReportFiled
    from socialhome.repositories.space_post_repo import SqliteSpacePostRepo
    from socialhome.services.space_service import SpaceService

    anna = await stack.provision_user("anna")
    b = await stack.provision_user("bob")
    space_svc = SpaceService(
        _space_repo(stack.db),
        SqliteSpacePostRepo(stack.db),
        SqliteUserRepo(stack.db),
        stack.bus,
        own_instance_id="iid",
    )
    space = await space_svc.create_space(owner_username="anna", name="Club")
    await space_svc.add_member(space.id, actor_username="anna", user_id=b.user_id)
    await stack.bus.publish(
        ReportFiled(
            report_id="r1",
            target_type="user",
            target_id=anna.user_id,
            category="harassment",
            reporter_user_id=b.user_id,
            space_id=space.id,
            subject_user_id=anna.user_id,
        )
    )
    anna_n = await stack.notif_repo.list(anna.user_id, limit=50)
    assert any(n.type == "space_report" for n in anna_n)


# ── Household chat (system chat on group-DM storage) ──────────────────────


async def _household_chat(stack, *users) -> str:
    chat = await stack.conv_repo.create_system_chat(SystemChatScope.HOUSEHOLD)
    for u in users:
        await stack.conv_repo.upsert_seat(chat.id, u.username, notif_level="all")
    return chat.id


async def test_household_chat_bell_names_the_chat_and_opens_the_chat_tab(stack):
    anna = await stack.provision_user("anna-h")
    bob = await stack.provision_user("bob-h")
    carl = await stack.provision_user("carl-h")
    chat_id = await _household_chat(stack, anna, bob, carl)
    push = _CapturingPush()
    stack.notif_svc.attach_push_service(push)
    await stack.bus.publish(_dm_event(chat_id, anna, [bob, carl], mentions=[_m(bob)]))
    # D3: the plain message pushes and makes no row.
    assert await stack.notif_repo.list(carl.user_id) == []
    assert [
        (ids, p.title, p.click_url) for ids, p in push.calls if ids == [carl.user_id]
    ] == [([carl.user_id], "anna-h in Household chat", "/?tab=chat")]
    assert [
        (n.type, n.title, n.link_url) for n in await stack.notif_repo.list(bob.user_id)
    ] == [("dm_mention", "anna-h mentioned you in Household chat", "/?tab=chat")]
    # §25.3: the push is the title only — never the message.
    for _ids, payload in push.calls:
        assert not getattr(payload, "body", None)
    # Opening the chat clears its mention row (same link).
    await stack.notif_svc.mark_read_for_dm(bob.user_id, chat_id)
    assert await stack.notif_repo.count_unread(bob.user_id) == 0


async def test_household_chat_respects_mute_and_level(stack):
    anna = await stack.provision_user("anna-hm")
    bob = await stack.provision_user("bob-hm")
    carl = await stack.provision_user("carl-hm")
    chat_id = await _household_chat(stack, anna, bob, carl)
    await stack.conv_repo.set_muted_until(chat_id, bob.username, MUTED_FOREVER)
    await stack.conv_repo.set_notif_level(chat_id, carl.username, "mentions")
    await stack.bus.publish(_dm_event(chat_id, anna, [bob, carl]))
    assert await stack.notif_repo.list(bob.user_id) == []
    assert await stack.notif_repo.list(carl.user_id) == []


async def test_household_chat_edit_mention_links_to_the_chat_tab(stack):
    anna = await stack.provision_user("anna-he")
    bob = await stack.provision_user("bob-he")
    chat_id = await _household_chat(stack, anna, bob)
    await stack.bus.publish(
        DmMessageUpdated(
            conversation_id=chat_id,
            message_id="m-1",
            sender_user_id=anna.user_id,
            recipient_user_ids=(bob.user_id,),
            content="@bob-he",
            edited_at=datetime.now(UTC),
            new_mentions=(_m(bob),),
            sender_display_name="Anna",
        )
    )
    assert [
        (n.title, n.link_url) for n in await stack.notif_repo.list(bob.user_id)
    ] == [("Anna mentioned you in Household chat", "/?tab=chat")]


# ── Space chat (system chat of a space, v_55) ─────────────────────────────


async def _space_chat(stack, *users) -> str:
    await stack.db.enqueue(
        "INSERT INTO spaces(id, name, owner_instance_id, owner_username,"
        " identity_public_key) VALUES('sp-chat', 'Choir', 'iid', 'anna', ?)",
        ("ab" * 32,),
    )
    chat = await stack.conv_repo.create_system_chat(
        SystemChatScope.SPACE, space_id="sp-chat"
    )
    for u in users:
        await stack.conv_repo.upsert_seat(chat.id, u.username, notif_level="all")
    return chat.id


async def test_space_chat_bell_names_the_space_and_opens_its_chat(stack):
    anna = await stack.provision_user("anna-s")
    bob = await stack.provision_user("bob-s")
    carl = await stack.provision_user("carl-s")
    chat_id = await _space_chat(stack, anna, bob, carl)
    push = _CapturingPush()
    stack.notif_svc.attach_push_service(push)
    await stack.bus.publish(_dm_event(chat_id, anna, [bob, carl], mentions=[_m(bob)]))
    link = "/spaces/sp-chat/chat"
    # D3: the plain message pushes and makes no row.
    assert await stack.notif_repo.list(carl.user_id) == []
    assert [
        (p.title, p.click_url) for ids, p in push.calls if ids == [carl.user_id]
    ] == [("anna-s in Choir", link)]
    assert [
        (n.type, n.title, n.link_url) for n in await stack.notif_repo.list(bob.user_id)
    ] == [("dm_mention", "anna-s mentioned you in Choir", link)]
    # §25.3: the push is the title only — never the message.
    for _ids, payload in push.calls:
        assert not getattr(payload, "body", None)
    await stack.notif_svc.mark_read_for_dm(bob.user_id, chat_id)
    assert await stack.notif_repo.count_unread(bob.user_id) == 0


async def test_space_chat_respects_the_mentions_level(stack):
    anna = await stack.provision_user("anna-sl")
    bob = await stack.provision_user("bob-sl")
    chat_id = await _space_chat(stack, anna, bob)
    await stack.conv_repo.set_notif_level(chat_id, bob.username, "mentions")
    await stack.bus.publish(_dm_event(chat_id, anna, [bob]))
    assert await stack.notif_repo.list(bob.user_id) == []
    await stack.bus.publish(_dm_event(chat_id, anna, [bob], mentions=[_m(bob)]))
    assert [n.type for n in await stack.notif_repo.list(bob.user_id)] == ["dm_mention"]


async def test_a_deleted_message_clears_the_bell_once_nothing_is_unread(stack):
    """``DmMessageDeleted``: a member with nothing left unread in the chat
    has its bell row for it marked read; one with other unread messages
    keeps it."""
    anna = await stack.provision_user("anna-d")
    bob = await stack.provision_user("bob-d")
    carl = await stack.provision_user("carl-d")
    chat_id = await _space_chat(stack, anna, bob, carl)
    await stack.bus.publish(
        _dm_event(chat_id, anna, [bob, carl], mentions=[_m(bob), _m(carl)])
    )
    assert await stack.notif_repo.count_unread(bob.user_id) == 1
    # carl still has an unread message in the chat; bob has none.
    await stack.db.enqueue(
        "INSERT INTO conversation_messages(id, conversation_id, sender_user_id,"
        " content, created_at) VALUES('m-left', ?, ?, 'still here', ?)",
        (chat_id, anna.user_id, "2999-01-01T00:00:00+00:00"),
    )
    await stack.conv_repo.set_last_read(
        chat_id, bob.username, at="2999-06-01T00:00:00+00:00"
    )
    await stack.bus.publish(
        DmMessageDeleted(
            conversation_id=chat_id,
            message_id="m-1",
            sender_user_id=anna.user_id,
            actor_user_id=anna.user_id,
            recipient_user_ids=(bob.user_id, carl.user_id, "u-remote"),
        )
    )
    assert await stack.notif_repo.count_unread(bob.user_id) == 0
    assert await stack.notif_repo.count_unread(carl.user_id) == 1


async def _member_joined_bells(stack, user):
    notes = await stack.notif_repo.list(user.user_id, limit=50)
    return [n for n in notes if n.type == "space_member_joined"]


async def test_space_member_joined_notifies_other_members(stack):
    """A real join ("Bob joined Garden") reaches the existing members."""
    anna = await stack.provision_user("anna")
    bob = await stack.provision_user("bob")
    space_svc = SpaceService(
        stack.space_repo,
        SqliteSpacePostRepo(stack.db),
        SqliteUserRepo(stack.db),
        stack.bus,
        own_instance_id="iid",
    )
    space = await space_svc.create_space(owner_username="anna", name="Garden")
    await stack.bus.publish(
        SpaceMemberJoined(space_id=space.id, user_id=bob.user_id, role="member")
    )
    bells = await _member_joined_bells(stack, anna)
    assert [n.title for n in bells] == ["bob joined Garden"]


async def test_automatic_household_seat_sends_no_joined_bell(stack):
    """Everyone in the home is a member of a household space: an automatic
    seat must not ring "X joined" for everyone else (an N² storm when a
    household space is created for N people)."""
    anna = await stack.provision_user("anna")
    bob = await stack.provision_user("bob")
    space_svc = SpaceService(
        stack.space_repo,
        SqliteSpacePostRepo(stack.db),
        SqliteUserRepo(stack.db),
        stack.bus,
        own_instance_id="iid",
    )
    space = await space_svc.create_space(owner_username="anna", name="Home")
    await stack.bus.publish(
        SpaceMemberJoined(
            space_id=space.id, user_id=bob.user_id, role="member", automatic=True
        )
    )
    assert await _member_joined_bells(stack, anna) == []


async def test_a_follower_joining_rings_every_seat(stack):
    """P10 (owner 2026-11-27): no follower subset — a new follower's "X
    joined" reaches every seat at "Everything", followers included."""
    anna = await stack.provision_user("anna")
    fern = await stack.provision_user("fern")
    gus = await stack.provision_user("gus")
    space_svc = SpaceService(
        stack.space_repo,
        SqliteSpacePostRepo(stack.db),
        SqliteUserRepo(stack.db),
        stack.bus,
        own_instance_id="iid",
    )
    space = await space_svc.create_space(owner_username="anna", name="Garden")
    await stack.space_repo.save_member(
        SpaceMember(
            space_id=space.id, user_id=fern.user_id, role="subscriber", joined_at=""
        )
    )
    await stack.bus.publish(
        SpaceMemberJoined(space_id=space.id, user_id=gus.user_id, role="subscriber")
    )
    for who in (anna, fern):
        assert [n.title for n in await _member_joined_bells(stack, who)] == [
            "gus joined Garden"
        ]


async def test_a_member_joining_reaches_a_follower_like_a_member(stack):
    """P10: a follower's level defaults like a member's ("Everything" in a
    private space), so a new member is news to them at once; at "Replies
    and mentions" it isn't."""
    await stack.provision_user("anna")
    fern = await stack.provision_user("fern")
    bob = await stack.provision_user("bob")
    space_svc = SpaceService(
        stack.space_repo,
        SqliteSpacePostRepo(stack.db),
        SqliteUserRepo(stack.db),
        stack.bus,
        own_instance_id="iid",
    )
    space = await space_svc.create_space(owner_username="anna", name="Garden")
    await stack.space_repo.save_member(
        SpaceMember(
            space_id=space.id, user_id=fern.user_id, role="subscriber", joined_at=""
        )
    )
    await stack.bus.publish(
        SpaceMemberJoined(space_id=space.id, user_id=bob.user_id, role="member")
    )
    assert [n.title for n in await _member_joined_bells(stack, fern)] == [
        "bob joined Garden"
    ]
    await stack.notif_repo.set_space_notif_level(
        user_id=fern.user_id, space_id=space.id, level="mentions"
    )
    await stack.bus.publish(
        SpaceMemberJoined(space_id=space.id, user_id=bob.user_id, role="member")
    )
    assert len(await _member_joined_bells(stack, fern)) == 1


# ─── Web Push: one push per bell, content-free titles, collapse tag ────────


class _CapturingAdapter:
    """Fake platform adapter recording the HA / standalone push title."""

    def __init__(self) -> None:
        self.sent: list[tuple[str, str]] = []
        self.data: list[dict | None] = []

    async def send_push(self, user, title, body, data=None) -> None:
        self.sent.append((user.user_id, title))
        self.data.append(data)


def _task(title: str, *assignees: str, created_by: str = "other") -> Task:
    now = datetime.now(UTC)
    return Task(
        id="t1",
        list_id="l1",
        title=title,
        status=TaskStatus.TODO,
        position=0,
        created_by=created_by,
        created_at=now,
        updated_at=now,
        assignees=assignees,
    )


async def _space_with(stack, owner: str, *members) -> str:
    kp = generate_identity_keypair()
    space_svc = SpaceService(
        _space_repo(stack.db),
        SqliteSpacePostRepo(stack.db),
        stack.notif_svc._users,
        stack.bus,
        own_instance_id=derive_instance_id(kp.public_key),
    )
    space = await space_svc.create_space(owner_username=owner, name="FamSpace")
    for m in members:
        await space_svc.add_member(space.id, actor_username=owner, user_id=m.user_id)
    return space.id


async def _fire_single_push_case(stack, push, case: str) -> set[str]:
    """Publish the event behind *case*; return who should get one push."""
    a = await stack.provision_user("anna", is_admin=True)
    b = await stack.provision_user("bob")
    match case:
        case "task_deadline":
            await stack.bus.publish(
                TaskDeadlineDue(
                    task=_task("Pay", a.user_id, b.user_id), due_date=date.today()
                )
            )
            return {a.user_id, b.user_id}
        case "app_challenge":
            await stack.bus.publish(
                AppChallengeReceived(
                    app_id="chess",
                    session_id="s1",
                    to_user_id=b.user_id,
                    from_display="anna",
                )
            )
        case "bazaar_bid_placed":
            await stack.bus.publish(
                BazaarBidPlaced(
                    listing_post_id="L-1",
                    seller_user_id=b.user_id,
                    bidder_user_id=a.user_id,
                    amount=200,
                    new_end_time="2099-01-01T00:00:00+00:00",
                )
            )
        case "bazaar_offer_accepted":
            await stack.bus.publish(
                BazaarOfferAccepted(
                    listing_post_id="L-1",
                    seller_user_id=a.user_id,
                    buyer_user_id=b.user_id,
                    price=200,
                )
            )
        case "bazaar_offer_rejected":
            await stack.bus.publish(
                BazaarOfferRejected(
                    listing_post_id="L-1",
                    seller_user_id=a.user_id,
                    bidder_user_id=b.user_id,
                    bid_id="bid-1",
                )
            )
        case "bazaar_listing_sold":
            await stack.bus.publish(
                BazaarListingExpired(
                    listing_post_id="L-1",
                    seller_user_id=b.user_id,
                    final_status="sold",
                )
            )
        case "space_location_enabled":
            c = await stack.provision_user("carol")
            space_id = await _space_with(stack, "anna", b, c)
            push.calls.clear()  # the joins above ring (and push) on their own
            await stack.bus.publish(
                SpaceLocationFeatureEnabled(
                    space_id=space_id, space_name="FamSpace", actor_user_id=a.user_id
                )
            )
            return {b.user_id, c.user_id}
    return {b.user_id}


@pytest.mark.parametrize(
    "case",
    [
        "task_deadline",
        "app_challenge",
        "bazaar_bid_placed",
        "bazaar_offer_accepted",
        "bazaar_offer_rejected",
        "bazaar_listing_sold",
        "space_location_enabled",
    ],
)
async def test_each_notification_pushes_exactly_once_per_recipient(stack, case):
    """Regression: these handlers pushed once via ``_save_notif`` and again
    via an extra fan-out, so the phone buzzed twice for one bell."""
    push = _CapturingPush()
    stack.notif_svc.attach_push_service(push)
    expected = await _fire_single_push_case(stack, push, case)
    pushed = Counter(uid for uids, _ in push.calls for uid in uids)
    assert pushed == Counter(dict.fromkeys(expected, 1))


_SECRET = "Biopsy results"


async def _fire_content_case(stack, case: str):
    """Publish an event whose bell title embeds user content (*_SECRET*).
    Returns the recipient."""
    a = await stack.provision_user("anna")
    b = await stack.provision_user("bob")
    match case:
        case "task_assigned":
            await stack.bus.publish(
                TaskAssigned(task=_task(_SECRET, b.user_id), assigned_to=b.user_id)
            )
        case "task_deadline":
            await stack.bus.publish(
                TaskDeadlineDue(task=_task(_SECRET, b.user_id), due_date=date.today())
            )
        case "task_completed":
            await stack.bus.publish(
                TaskCompleted(
                    task=_task(_SECRET, a.user_id, b.user_id), completed_by=a.user_id
                )
            )
        case "calendar_event_created":
            await stack.calendar_repo.save_calendar(
                Calendar(
                    id="cal-bob",
                    name="Bob",
                    color="#4A90E2",
                    owner_username=b.username,
                    calendar_type="personal",
                )
            )
            await stack.bus.publish(
                CalendarEventCreated(
                    event=CalendarEvent(
                        id="e1",
                        calendar_id="cal-bob",
                        summary=_SECRET,
                        created_by=a.user_id,
                        start=datetime(2026, 5, 1, 10, tzinfo=UTC),
                        end=datetime(2026, 5, 1, 11, tzinfo=UTC),
                    )
                )
            )
        case "calendar_event_updated":

            async def list_rsvps(_event_id):
                return [SimpleNamespace(user_id=b.user_id, status="going")]

            stack.notif_svc.attach_calendar_repo(SimpleNamespace(list_rsvps=list_rsvps))
            await stack.bus.publish(
                CalendarEventUpdated(
                    event=CalendarEvent(
                        id="e1",
                        calendar_id="sp-1",
                        summary=_SECRET,
                        created_by=a.user_id,
                        start=datetime(2026, 5, 1, 10, tzinfo=UTC),
                        end=datetime(2026, 5, 1, 11, tzinfo=UTC),
                    ),
                    material_changes=("start",),
                )
            )
        case "calendar_event_cancelled":
            await stack.bus.publish(
                CalendarEventDeleted(
                    event_id="e1",
                    summary=_SECRET,
                    space_id="sp-1",
                    notify_user_ids=(b.user_id,),
                )
            )
        case "calendar_reminder":
            await stack.bus.publish(
                EventReminderDue(
                    event_id="e1",
                    user_id=b.user_id,
                    occurrence_at="2026-05-01T10:00:00+00:00",
                    minutes_before=60,
                    summary=_SECRET,
                    space_id="sp-1",
                )
            )
    return b


@pytest.mark.parametrize(
    "case",
    [
        "task_assigned",
        "task_deadline",
        "task_completed",
        "calendar_event_created",
        "calendar_event_updated",
        "calendar_event_cancelled",
        "calendar_reminder",
    ],
)
async def test_push_title_never_carries_user_content(stack, case):
    """§25.3: a task title or event summary is user content. It stays on the
    in-app bell row but never rides a push (lock screen, push service)."""
    push = _CapturingPush()
    adapter = _CapturingAdapter()
    stack.notif_svc.attach_push_service(push)
    stack.notif_svc.attach_platform_adapter(adapter)
    recipient = await _fire_content_case(stack, case)
    rows = await stack.notif_repo.list(recipient.user_id, limit=10)
    assert [n.type for n in rows] == [case]
    assert _SECRET in rows[0].title  # the bell keeps the full text
    assert [uids for uids, _ in push.calls] == [[recipient.user_id]]
    web_title = push.calls[0][1].title
    assert web_title
    assert _SECRET not in web_title
    assert _SECRET not in push.calls[0][1].to_json()
    assert adapter.sent == [(recipient.user_id, web_title)]


_EMOJI = "🍆"


async def _fire_who_where_case(stack, push, adapter, case: str):
    """Publish the event behind *case* — its bell embeds *_SECRET* or
    *_EMOJI* — and return the recipient. ``anna`` is the actor, ``bob`` the
    recipient, ``FamSpace`` the space of the ``*_space`` cases."""
    a = await stack.provision_user("anna")
    b = await stack.provision_user("bob")
    space_id = None
    if case.endswith("_space"):
        space_id = await _space_with(stack, "anna", b)
        push.calls.clear()  # the join above rings on its own
        adapter.sent.clear()
    secret_task = _task(_SECRET, b.user_id, created_by=a.user_id)
    start = datetime(2026, 5, 1, 10, tzinfo=UTC)
    secret_event = CalendarEvent(
        id="e1",
        calendar_id=space_id or "cal-bob",
        summary=_SECRET,
        created_by=a.user_id,
        start=start,
        end=start + timedelta(hours=1),
    )
    match case:
        case "task_assigned" | "task_assigned_space":
            await stack.bus.publish(
                TaskAssigned(
                    task=secret_task,
                    assigned_to=b.user_id,
                    assigned_by=a.user_id,
                    space_id=space_id,
                )
            )
        case "task_assigned_by_nobody":
            await stack.bus.publish(
                TaskAssigned(
                    task=_task(_SECRET, b.user_id, created_by=""),
                    assigned_to=b.user_id,
                )
            )
        case "task_completed" | "task_completed_space":
            await stack.bus.publish(
                TaskCompleted(
                    task=_task(_SECRET, a.user_id, b.user_id),
                    completed_by=a.user_id,
                    space_id=space_id,
                )
            )
        case "calendar_event_created":
            await stack.calendar_repo.save_calendar(
                Calendar(
                    id="cal-bob",
                    name="Bob",
                    color="#4A90E2",
                    owner_username=b.username,
                    calendar_type="personal",
                )
            )
            await stack.bus.publish(CalendarEventCreated(event=secret_event))
        case "calendar_event_created_space":
            await stack.bus.publish(CalendarEventCreated(event=secret_event))
        case "calendar_event_updated":

            async def list_rsvps(_event_id):
                return [SimpleNamespace(user_id=b.user_id, status="going")]

            stack.notif_svc.attach_calendar_repo(SimpleNamespace(list_rsvps=list_rsvps))
            await stack.bus.publish(
                CalendarEventUpdated(
                    event=secret_event,
                    material_changes=("start",),
                    actor_user_id=a.user_id,
                )
            )
        case "calendar_event_cancelled":
            await stack.bus.publish(
                CalendarEventDeleted(
                    event_id="e1",
                    summary=_SECRET,
                    space_id="sp-1",
                    notify_user_ids=(b.user_id,),
                    actor_user_id=a.user_id,
                )
            )
        case "moment_reacted":
            await stack.bus.publish(
                MomentReactionChanged(
                    moment_id="m1",
                    reactor_user_id=a.user_id,
                    author_user_id=b.user_id,
                    emoji=_EMOJI,
                )
            )
        case "highlight_reacted":
            await stack.bus.publish(
                HighlightFrameReactionChanged(
                    highlight_id="h1",
                    frame_id="f1",
                    reactor_user_id=a.user_id,
                    author_user_id=b.user_id,
                    emoji=_EMOJI,
                )
            )
    return b


@pytest.mark.parametrize(
    ("case", "expected"),
    [
        ("task_assigned", "anna assigned you a task"),
        ("task_assigned_space", "anna assigned you a task in FamSpace"),
        ("task_assigned_by_nobody", "You were assigned a task"),
        ("task_completed", "anna completed a task"),
        ("task_completed_space", "anna completed a task in FamSpace"),
        ("calendar_event_created", "anna added an event to your calendar"),
        ("calendar_event_updated", "anna changed an event you're going to"),
        ("calendar_event_cancelled", "anna cancelled an event you're going to"),
    ],
)
async def test_push_title_says_who_and_where(stack, case, expected):
    """D11: a push names who did it and in which space — never the task
    title, the event name or the reaction emoji, which the bell row keeps."""
    push = _CapturingPush()
    adapter = _CapturingAdapter()
    stack.notif_svc.attach_push_service(push)
    stack.notif_svc.attach_platform_adapter(adapter)
    recipient = await _fire_who_where_case(stack, push, adapter, case)
    rows = await stack.notif_repo.list(recipient.user_id, limit=10)
    assert len(rows) == 1
    assert _SECRET in rows[0].title or _EMOJI in rows[0].title
    assert [(uids, p.title) for uids, p in push.calls] == [
        ([recipient.user_id], expected)
    ]
    assert adapter.sent == [(recipient.user_id, expected)]


@pytest.mark.parametrize(
    "case", ["calendar_event_created_space", "moment_reacted", "highlight_reacted"]
)
async def test_activity_and_reactions_are_in_app_only(stack, case):
    """D5 / D13: a new event in a space (activity) and a reaction make an
    in-app row and never push — on no surface."""
    push = _CapturingPush()
    adapter = _CapturingAdapter()
    stack.notif_svc.attach_push_service(push)
    stack.notif_svc.attach_platform_adapter(adapter)
    recipient = await _fire_who_where_case(stack, push, adapter, case)
    rows = await stack.notif_repo.list(recipient.user_id, limit=10)
    assert len(rows) == 1
    assert push.calls == []
    assert adapter.sent == []


async def test_bell_rows_without_content_push_their_own_title(stack):
    """A type whose title names only people and spaces pushes it as is."""
    push = _CapturingPush()
    stack.notif_svc.attach_push_service(push)
    a = await stack.provision_user("anna")
    b = await stack.provision_user("bob")
    await stack.bus.publish(
        AppChallengeReceived(
            app_id="chess",
            session_id="s1",
            to_user_id=b.user_id,
            from_user_id=a.user_id,
            from_display="anna",
        )
    )
    assert [p.title for _, p in push.calls] == ["anna invited you to play a game"]


async def test_an_invite_push_names_the_space_only_when_allowed(stack):
    """D11: an invite can come from a household the recipient never paired
    with, so its push names the space only when the caller passes it (this
    household's own invite or a paired household's)."""
    b = await stack.provision_user("bob")
    note = new_notification(
        user_id=b.user_id, type="space_invite", title="Zoë invited you to Salon"
    )
    title = stack.notif_svc._push_title(note, b, {"name": "Zoë", "space_name": None})
    assert title == "Zoë invited you to a space"
    title = stack.notif_svc._push_title(note, b, {"name": "Zoë", "space_name": "Salon"})
    assert title == "Zoë invited you to Salon"


async def test_an_unclassified_type_pushes_the_generic_title(stack):
    """A type in neither push table never pushes its bell text."""
    b = await stack.provision_user("bob")
    note = new_notification(user_id=b.user_id, type="brand_new", title=_SECRET)
    assert stack.notif_svc._push_title(note, b) == "New notification"
    # A who-and-where type without the names it needs falls back the same.
    note = new_notification(user_id=b.user_id, type="moment_reacted", title=_SECRET)
    assert stack.notif_svc._push_title(note, b) == "New notification"


async def test_a_cancel_without_a_name_reads_like_its_push(stack):
    """An old delete that carried no event name: the bell says who cancelled
    an event you're going to — never "(removed)"."""
    a = await stack.provision_user("anna")
    b = await stack.provision_user("bob")
    await stack.bus.publish(
        CalendarEventDeleted(
            event_id="e1",
            space_id="sp-1",
            notify_user_ids=(b.user_id,),
            actor_user_id=a.user_id,
        )
    )
    rows = await stack.notif_repo.list(b.user_id, limit=10)
    assert [n.title for n in rows] == ["anna cancelled an event you're going to"]


async def test_platform_push_carries_the_same_tag_and_link(stack):
    """The HA Companion push gets the Web Push tag too, so a repeat replaces
    itself on the phone (the HA provider maps it to Companion's ``tag``)."""
    adapter = _CapturingAdapter()
    stack.notif_svc.attach_platform_adapter(adapter)
    a = await stack.provision_user("anna")
    b = await stack.provision_user("bob")
    await stack.bus.publish(_dm_event("c-1", a, [b], mid="m-1"))
    assert adapter.data == [
        {"type": "dm_message", "url": "/dms/c-1", "tag": "dm_message:/dms/c-1"}
    ]


async def test_push_tag_collapses_repeats_of_the_same_item_only(stack):
    """The push ``tag`` is the type plus its link: a later message in the
    same chat replaces the earlier push on the device, another chat does
    not."""
    push = _CapturingPush()
    stack.notif_svc.attach_push_service(push)
    a = await stack.provision_user("anna")
    b = await stack.provision_user("bob")
    for conv, mid in (("c-1", "m-1"), ("c-1", "m-2"), ("c-2", "m-3")):
        await stack.bus.publish(_dm_event(conv, a, [b], mid=mid))
    tags = [p.tag for _, p in push.calls]
    assert tags == [
        "dm_message:/dms/c-1",
        "dm_message:/dms/c-1",
        "dm_message:/dms/c-2",
    ]
    assert [p.click_url for _, p in push.calls] == ["/dms/c-1", "/dms/c-1", "/dms/c-2"]


async def test_push_tag_without_a_link_is_per_notification(stack):
    """A bell with no link gets a tag unique to its row, so two different
    bells never silently replace each other on the device."""
    push = _CapturingPush()
    stack.notif_svc.attach_push_service(push)
    b = await stack.provision_user("bob")
    for title in ("A", "B"):
        await stack.notif_svc._save_notif(
            new_notification(
                user_id=b.user_id, type="task_assigned", title=title, link_url=None
            ),
            about=NotificationSubject("task:" + title),
            actor_user_id=None,
        )
    rows = await stack.notif_repo.list(b.user_id, limit=10)
    tags = {p.tag for _, p in push.calls}
    assert tags == {f"task_assigned:{n.id}" for n in rows}
    assert len(tags) == 2


async def test_push_tag_of_a_task_bell_names_the_task(stack):
    """A task bell links to its task, so two different tasks keep two
    pushes on the device (the tag follows the link)."""
    push = _CapturingPush()
    stack.notif_svc.attach_push_service(push)
    b = await stack.provision_user("bob")
    for tid in ("t1", "t2"):
        task = copy.replace(_task("A", b.user_id), id=tid)
        await stack.bus.publish(TaskAssigned(task=task, assigned_to=b.user_id))
    tags = {p.tag for _, p in push.calls}
    assert tags == {
        "task_assigned:/organize?list=l1&task=t1",
        "task_assigned:/organize?list=l1&task=t2",
    }


# ─── Links: every bell opens the exact thing ──────────────────────────


async def _links(stack, user, ntype: str) -> list[str | None]:
    return [
        n.link_url
        for n in await stack.notif_repo.list(user.user_id, limit=50)
        if n.type == ntype
    ]


class _Rsvps:
    """Calendar repo stub: one RSVP cohort for every event."""

    def __init__(self, *user_ids: str) -> None:
        self._rows = [SimpleNamespace(user_id=u, status="going") for u in user_ids]

    async def list_rsvps(self, _event_id: str):
        return self._rows


async def test_household_post_bell_opens_the_household_feed(stack):
    """New posts group per feed (D5): the row opens the feed itself."""
    a = await stack.provision_user("anna")
    b = await stack.provision_user("bob")
    await stack.feed_svc.create_post(
        author_user_id=a.user_id, type=PostType.TEXT, content="hi"
    )
    assert await _links(stack, b, "post_created") == ["/feed"]


async def test_household_comment_bell_opens_the_post_with_the_comment(stack):
    a = await stack.provision_user("anna")
    b = await stack.provision_user("bob")
    post = await stack.feed_svc.create_post(
        author_user_id=a.user_id, type=PostType.TEXT, content="hi"
    )
    comment = await stack.feed_svc.add_comment(
        post.id, author_user_id=b.user_id, content="yes"
    )
    assert await _links(stack, a, "comment_added") == [
        f"/post/{post.id}?comment={comment.id}"
    ]


async def test_space_post_bell_opens_the_space_feed(stack):
    """New posts group per feed (D5): the row opens the space's feed."""
    space_svc, space, u = await _mention_space(stack, "bob")
    await space_svc.create_post(
        space.id, author_user_id=u["anna"].user_id, type=PostType.TEXT, content="hi"
    )
    assert await _links(stack, u["bob"], "space_post_created") == [
        f"/spaces/{space.id}"
    ]


async def test_space_comment_bell_opens_the_post_with_the_comment(stack):
    space_svc, space, u = await _mention_space(stack, "bob")
    post = await space_svc.create_post(
        space.id, author_user_id=u["bob"].user_id, type=PostType.TEXT, content="hi"
    )
    comment = await space_svc.add_comment(
        post.id, author_user_id=u["anna"].user_id, content="nice"
    )
    assert await _links(stack, u["bob"], "space_comment_added") == [
        f"/spaces/{space.id}?post={post.id}&comment={comment.id}"
    ]


async def test_space_mention_bell_opens_the_post(stack):
    space_svc, space, u = await _mention_space(stack, "bob")
    post = await space_svc.create_post(
        space.id,
        author_user_id=u["anna"].user_id,
        type=PostType.TEXT,
        content="lunch, @bob?",
    )
    assert await _links(stack, u["bob"], "space_mention") == [
        f"/spaces/{space.id}?post={post.id}"
    ]


async def test_calendar_feed_card_rings_no_second_bell(stack):
    """The feed card the calendar bridge mints for a space event is a
    post, but the event already rang ``calendar_event_created``: the
    card rings nobody (one bell per event)."""
    _space_svc, space, u = await _mention_space(stack, "bob")
    event = CalendarEvent(
        id="ev-card",
        calendar_id=space.id,
        summary="Ride",
        created_by=u["anna"].user_id,
        start=datetime(2026, 5, 1, 9, tzinfo=UTC),
        end=datetime(2026, 5, 1, 12, tzinfo=UTC),
    )
    await stack.bus.publish(CalendarEventCreated(event=event))
    card = Post(
        id="card-1",
        author=u["anna"].user_id,
        type=PostType.EVENT,
        created_at=datetime.now(UTC),
        content="Ride",
        linked_event_id="ev-card",
    )
    await stack.bus.publish(SpacePostCreated(space_id=space.id, post=card))
    bells = await stack.notif_repo.list(u["bob"].user_id, limit=50)
    kinds = _CONTENT_TYPES | {"calendar_event_created"}
    assert [(n.type, n.link_url) for n in bells if n.type in kinds] == [
        ("calendar_event_created", f"/spaces/{space.id}/calendar")
    ]


async def test_task_assigned_bell_opens_the_task(stack):
    b = await stack.provision_user("bob")
    await stack.bus.publish(
        TaskAssigned(task=_task("Bins", b.user_id), assigned_to=b.user_id)
    )
    assert await _links(stack, b, "task_assigned") == ["/organize?list=l1&task=t1"]


async def test_space_task_assigned_bell_opens_the_task_in_the_space(stack):
    member = await stack.provision_user("member-tl")
    await _space_task_env(stack, "sp-tl", [member.user_id])
    await stack.bus.publish(
        TaskAssigned(task=_space_task(), assigned_to=member.user_id, space_id="sp-tl")
    )
    assert await _links(stack, member, "task_assigned") == [
        "/spaces/sp-tl/tasks?list=sl1&task=st1"
    ]


async def test_task_deadline_bell_opens_the_task(stack):
    b = await stack.provision_user("bob")
    await stack.bus.publish(
        TaskDeadlineDue(task=_task("Bins", b.user_id), due_date=date(2026, 5, 1))
    )
    assert await _links(stack, b, "task_deadline") == ["/organize?list=l1&task=t1"]


def _bid(s: str, b: str):
    return BazaarBidPlaced(
        listing_post_id="L-1",
        seller_user_id=s,
        bidder_user_id=b,
        amount=1,
        new_end_time="2099-01-01T00:00:00+00:00",
    )


def _accepted(s: str, b: str):
    return BazaarOfferAccepted(
        listing_post_id="L-1", seller_user_id=b, buyer_user_id=s, price=1
    )


def _rejected(s: str, b: str):
    return BazaarOfferRejected(
        listing_post_id="L-1", seller_user_id=b, bidder_user_id=s, bid_id="x"
    )


def _sold(s: str, _b: str):
    return BazaarListingExpired(
        listing_post_id="L-1", seller_user_id=s, final_status="sold"
    )


@pytest.mark.parametrize("make", [_bid, _accepted, _rejected, _sold])
async def test_bazaar_bells_open_the_listing(stack, make):
    s = await stack.provision_user("sam")
    b = await stack.provision_user("bea")
    await stack.bus.publish(make(s.user_id, b.user_id))
    rows = await stack.notif_repo.list(s.user_id, limit=10)
    assert [n.link_url for n in rows] == ["/bazaar?listing=L-1"]


async def test_space_calendar_bells_open_the_space_calendar(stack):
    """Created / updated / reminder bells of a space event open the
    space's Calendar, never the household one."""
    _space_svc, space, u = await _mention_space(stack, "bob")
    stack.notif_svc.attach_calendar_repo(_Rsvps(u["bob"].user_id))
    event = CalendarEvent(
        id="ev-up",
        calendar_id=space.id,
        summary="Ride",
        created_by=u["anna"].user_id,
        start=datetime(2026, 5, 1, 9, tzinfo=UTC),
        end=datetime(2026, 5, 1, 12, tzinfo=UTC),
    )
    await stack.bus.publish(CalendarEventCreated(event=event))
    await stack.bus.publish(
        CalendarEventUpdated(event=event, material_changes=("start",))
    )
    await stack.bus.publish(
        EventReminderDue(
            event_id="ev-up",
            user_id=u["bob"].user_id,
            occurrence_at="2026-05-01T09:00:00+00:00",
            minutes_before=30,
            summary="Ride",
            space_id=space.id,
        )
    )
    link = f"/spaces/{space.id}/calendar"
    for ntype in (
        "calendar_event_created",
        "calendar_event_updated",
        "calendar_reminder",
    ):
        assert await _links(stack, u["bob"], ntype) == [link], ntype
    await stack.bus.publish(
        CalendarEventDeleted(
            event_id="ev-up",
            summary="Ride",
            space_id=space.id,
            notify_user_ids=(u["bob"].user_id,),
        )
    )
    assert await _links(stack, u["bob"], "calendar_event_cancelled") == [link]


async def test_personal_calendar_update_bell_opens_the_household_calendar(stack):
    b = await stack.provision_user("bob")
    stack.notif_svc.attach_calendar_repo(_Rsvps(b.user_id))
    event = CalendarEvent(
        id="ev-p",
        calendar_id="cal-personal",
        summary="Dentist",
        created_by="someone",
        start=datetime(2026, 5, 1, 9, tzinfo=UTC),
        end=datetime(2026, 5, 1, 10, tzinfo=UTC),
    )
    await stack.bus.publish(
        CalendarEventUpdated(event=event, material_changes=("start",))
    )
    assert await _links(stack, b, "calendar_event_updated") == ["/calendar"]


async def test_join_denied_bell_opens_the_space_landing(stack):
    b = await stack.provision_user("bob")
    await stack.bus.publish(
        SpaceJoinDenied(
            space_id="sp-x", user_id=b.user_id, request_id="r1", denied_by="anna"
        )
    )
    assert await _links(stack, b, "space_join_denied") == ["/spaces/sp-x/about"]


async def test_another_households_request_under_a_local_user_id_is_not_that_user(stack):
    """A remote ``user_id`` is whatever the other household sends. A request
    another household filed under a LOCAL person's user id (a leaked admin
    link redeemed under it) is not that person's: the admins' bell does not
    name them, and the answer to it is not sent to them."""
    anna = await stack.provision_user("anna")
    bob = await stack.provision_user("bob")
    repo = _space_repo(stack.db)
    space_svc = SpaceService(
        repo,
        SqliteSpacePostRepo(stack.db),
        SqliteUserRepo(stack.db),
        stack.bus,
        own_instance_id="iid",
    )
    space = await space_svc.create_space(owner_username="anna", name="Club")
    # One pending elevation per household (migration 0148): two households.
    for rid, household in (("jr-a", "peer-far"), ("jr-b", "peer-near")):
        await repo.save_join_request(
            space.id,
            bob.user_id,
            request_id=rid,
            requested_role="admin",
            remote_applicant_instance_id=household,
        )
    await stack.bus.publish(
        SpaceJoinRequested(space_id=space.id, user_id=bob.user_id, request_id="jr-a")
    )
    asked = [
        n
        for n in await stack.notif_repo.list(anna.user_id, limit=10)
        if n.type == "space_join_requested"
    ]
    assert len(asked) == 1
    assert "bob" not in asked[0].title.lower()

    await stack.bus.publish(
        SpaceJoinDenied(
            space_id=space.id, user_id=bob.user_id, request_id="jr-a", denied_by="x"
        )
    )
    await stack.bus.publish(
        SpaceJoinApproved(
            space_id=space.id, user_id=bob.user_id, request_id="jr-b", approved_by="x"
        )
    )
    mine = {n.type for n in await stack.notif_repo.list(bob.user_id, limit=10)}
    assert not mine & {"space_join_denied", "space_join_approved"}


async def test_invite_declined_bell_opens_the_members_settings(stack):
    _space_svc, space, u = await _mention_space(stack)
    await stack.bus.publish(
        RemoteSpaceInviteDeclined(
            space_id=space.id,
            instance_id="inst-r",
            invitee_user_id="u-r",
            inviter_user_id=u["anna"].user_id,
        )
    )
    assert await _links(stack, u["anna"], "space_remote_invite_declined") == [
        f"/spaces/{space.id}/settings/members"
    ]


# ─── Event moved / cancelled: the people coming, never the actor ────────


def _moved_event(created_by: str) -> CalendarEvent:
    return CalendarEvent(
        id="e-moved",
        calendar_id="sp-1",
        summary="Flea market",
        created_by=created_by,
        start=datetime(2026, 5, 1, 10, tzinfo=UTC),
        end=datetime(2026, 5, 1, 11, tzinfo=UTC),
    )


async def _change_cohort(stack):
    """anna changes the event; bob is going (two occurrences), carl maybe,
    dora declined, eve never answered, and a remote member is going too."""
    users = {
        n: await stack.provision_user(n) for n in ("anna", "bob", "carl", "dora", "eve")
    }
    rsvps = [
        SimpleNamespace(user_id=users["anna"].user_id, status="going"),
        SimpleNamespace(user_id=users["bob"].user_id, status="going"),
        SimpleNamespace(user_id=users["bob"].user_id, status="going"),
        SimpleNamespace(user_id=users["carl"].user_id, status="maybe"),
        SimpleNamespace(user_id=users["dora"].user_id, status="declined"),
        SimpleNamespace(user_id="u-remote", status="going"),
    ]

    async def list_rsvps(_event_id):
        return rsvps

    stack.notif_svc.attach_calendar_repo(SimpleNamespace(list_rsvps=list_rsvps))
    return users, rsvps


async def _bell_counts(stack, users, ntype: str) -> dict[str, int]:
    out = {}
    for name, u in users.items():
        rows = await stack.notif_repo.list(u.user_id, limit=50)
        n = sum(1 for row in rows if row.type == ntype)
        if n:
            out[name] = n
    return out


async def test_event_moved_tells_going_and_maybe_never_the_person_who_moved_it(stack):
    """Regression (live finding #3): the mover got "Event updated" about
    their own change. The going / maybe people hear once each; declined,
    unanswered and another household's people are not told here."""
    users, _ = await _change_cohort(stack)
    await stack.bus.publish(
        CalendarEventUpdated(
            event=_moved_event(users["anna"].user_id),
            material_changes=("start",),
            actor_user_id=users["anna"].user_id,
        )
    )
    assert await _bell_counts(stack, users, "calendar_event_updated") == {
        "bob": 1,
        "carl": 1,
    }


async def test_event_cancelled_tells_going_and_maybe_never_the_person_who_cancelled(
    stack,
):
    """Regression (live finding #3): the canceller got "Event cancelled"
    about their own change."""
    users, rsvps = await _change_cohort(stack)
    await stack.bus.publish(
        CalendarEventDeleted(
            event_id="e-moved",
            summary="Flea market",
            space_id="sp-1",
            notify_user_ids=tuple(
                r.user_id for r in rsvps if r.status in ("going", "maybe")
            ),
            actor_user_id=users["anna"].user_id,
        )
    )
    assert await _bell_counts(stack, users, "calendar_event_cancelled") == {
        "bob": 1,
        "carl": 1,
    }


async def test_event_change_skips_someone_who_blocked_the_actor(stack):
    users, _ = await _change_cohort(stack)
    await stack.notif_svc._users.block(users["bob"].user_id, users["anna"].user_id)
    await stack.bus.publish(
        CalendarEventUpdated(
            event=_moved_event(users["anna"].user_id),
            material_changes=("summary",),
            actor_user_id=users["anna"].user_id,
        )
    )
    assert await _bell_counts(stack, users, "calendar_event_updated") == {"carl": 1}
    await stack.bus.publish(
        CalendarEventDeleted(
            event_id="e-moved",
            summary="Flea market",
            space_id="sp-1",
            notify_user_ids=(users["bob"].user_id, users["carl"].user_id),
            actor_user_id=users["anna"].user_id,
        )
    )
    # The cancellation replaces the event's earlier rows.
    assert await _bell_counts(stack, users, "calendar_event_updated") == {}
    assert await _bell_counts(stack, users, "calendar_event_cancelled") == {"carl": 1}


async def test_event_change_skips_a_guardian_block_on_the_actor(stack):
    users, _ = await _change_cohort(stack)
    anna = users["anna"].user_id
    stack.notif_svc.attach_child_protection(_BlockingCP(anna, users["carl"].user_id))
    await stack.bus.publish(
        CalendarEventUpdated(
            event=_moved_event(anna), material_changes=("end",), actor_user_id=anna
        )
    )
    assert await _bell_counts(stack, users, "calendar_event_updated") == {"bob": 1}


async def test_event_change_without_a_known_actor_tells_the_whole_cohort(stack):
    """A path that names no actor still tells everyone coming."""
    users, _ = await _change_cohort(stack)
    await stack.bus.publish(
        CalendarEventUpdated(
            event=_moved_event(users["anna"].user_id), material_changes=("start",)
        )
    )
    assert await _bell_counts(stack, users, "calendar_event_updated") == {
        "anna": 1,
        "bob": 1,
        "carl": 1,
    }


# ─── Game invites name the app (any app, not just chess) ────────────────────


def _app_row(
    app_id: str,
    name: str,
    *,
    enabled: bool = True,
    version: str = "1",
    names: tuple[tuple[str, str], ...] = (),
) -> InstalledApp:
    """An installed app row; *names* are its bundle's own ``i18n`` names."""
    return InstalledApp(
        app_id=app_id,
        name=name,
        version=version,
        enabled=enabled,
        manifest=AppManifest(
            entry="index.html", icon=None, capabilities=(), names=names
        ),
        bundle_path=f"{app_id}/{version}",
        bundle_sha256="ab" * 32,
        source_url=f"https://example.com/{app_id}.tgz",
        installed_by=None,
        installed_at="2026-10-21T09:00:00+00:00",
    )


class _AppRegistry:
    """The app registry the notification service reads an app's name from."""

    def __init__(
        self,
        names: dict[str, str],
        i18n: dict[str, tuple[tuple[str, str], ...]] | None = None,
    ) -> None:
        self._names = names
        self._i18n = i18n or {}

    async def get(self, app_id: str):
        name = self._names.get(app_id)
        if not name:
            return None
        return _app_row(app_id, name, names=self._i18n.get(app_id, ()))


async def test_a_game_invite_names_the_installed_app(stack):
    push = _CapturingPush()
    stack.notif_svc.attach_push_service(push)
    stack.notif_svc.attach_app_repo(_AppRegistry({"checkers": "Checkers"}))
    a = await stack.provision_user("anna")
    b = await stack.provision_user("bob")
    await stack.bus.publish(
        AppChallengeReceived(
            app_id="checkers",
            session_id="s1",
            to_user_id=b.user_id,
            from_user_id=a.user_id,
            from_display="Anna · Familie Okafor",
        )
    )
    (row,) = [
        n
        for n in await stack.notif_repo.list(b.user_id, limit=10)
        if n.type == "app_challenge"
    ]
    assert row.title == "Anna · Familie Okafor invited you to play Checkers"
    # The client builds the same sentence: the app is the row's place.
    assert row.params is not None
    assert row.params.space_name == "Checkers"
    # D11: who and which app — a label, not user content — and no body.
    assert [p.title for _, p in push.calls] == [
        "Anna · Familie Okafor invited you to play Checkers"
    ]


async def test_a_game_invite_for_an_app_the_registry_lacks_reads_generic(stack):
    stack.notif_svc.attach_app_repo(_AppRegistry({}))
    b = await stack.provision_user("bob")
    await stack.bus.publish(
        AppChallengeReceived(
            app_id="gone", session_id="s1", to_user_id=b.user_id, from_display="Anna"
        )
    )
    (row,) = [
        n
        for n in await stack.notif_repo.list(b.user_id, limit=10)
        if n.type == "app_challenge"
    ]
    assert row.title == "Anna invited you to play a game"
    assert row.params is not None
    assert row.params.space_name is None


# ─── AppInstalled: "Anna added Chess" (D13) ────────────────────────────────


async def _protect(stack, user_id: str, age: int) -> None:
    await stack.db.enqueue(
        "UPDATE users SET child_protection_enabled=1, is_minor=1, declared_age=?"
        " WHERE user_id=?",
        (age, user_id),
    )


def _installed(installer_id: str, *, min_age: int = 0) -> AppInstalled:
    return AppInstalled(
        app_id="chess", name="Chess", installed_by=installer_id, min_age=min_age
    )


async def _app_rows(stack, user_id: str):
    return [
        n
        for n in await stack.notif_repo.list(user_id, limit=20)
        if n.type == "app_added"
    ]


async def test_app_installed_tells_each_member_but_not_the_installer(stack):
    anna = await stack.provision_user("anna", is_admin=True)
    bob = await stack.provision_user("bob")
    cleo = await stack.provision_user("cleo")
    await stack.bus.publish(_installed(anna.user_id))

    assert await _app_rows(stack, anna.user_id) == []
    for member in (bob, cleo):
        [row] = await _app_rows(stack, member.user_id)
        assert row.title == "anna added Chess"
        assert row.object_key == "app:chess"
        assert row.link_url == "/apps?app=chess"
        assert row.params is not None
        assert [a.id for a in row.params.actors] == [anna.user_id]
        # The client builds the same sentence: the app is the row's place.
        assert row.params.space_name == "Chess"


async def test_app_installed_is_never_pushed_by_default(stack):
    """Household activity (Activity kind, In app by default): a row, no buzz."""
    anna = await stack.provision_user("anna", is_admin=True)
    bob = await stack.provision_user("bob")
    push = _CapturingPush()
    stack.notif_svc.attach_push_service(push)
    await stack.bus.publish(_installed(anna.user_id))
    assert len(await _app_rows(stack, bob.user_id)) == 1
    assert push.calls == []


async def test_app_installed_skips_members_the_age_gate_keeps_out(stack):
    """A protected account below the app's min_age never learns of it; one
    at or above it, and an unprotected one, do."""
    anna = await stack.provision_user("anna", is_admin=True)
    kid = await stack.provision_user("kid")
    teen = await stack.provision_user("teen")
    bob = await stack.provision_user("bob")
    await _protect(stack, kid.user_id, 9)
    await _protect(stack, teen.user_id, 16)
    await stack.bus.publish(_installed(anna.user_id, min_age=13))

    assert await _app_rows(stack, kid.user_id) == []
    assert len(await _app_rows(stack, teen.user_id)) == 1
    assert len(await _app_rows(stack, bob.user_id)) == 1


async def test_app_installed_without_an_age_gate_reaches_protected_accounts(stack):
    anna = await stack.provision_user("anna", is_admin=True)
    kid = await stack.provision_user("kid")
    await _protect(stack, kid.user_id, 9)
    await stack.bus.publish(_installed(anna.user_id))
    assert len(await _app_rows(stack, kid.user_id)) == 1


async def test_app_installed_is_announced_once_a_day(stack):
    """Uninstalled and installed again the same day — by another admin too —
    adds nothing: the row the member already read stays read."""
    anna = await stack.provision_user("anna", is_admin=True)
    ben = await stack.provision_user("ben", is_admin=True)
    bob = await stack.provision_user("bob")
    await stack.bus.publish(_installed(anna.user_id))
    [row] = await _app_rows(stack, bob.user_id)
    await stack.notif_svc.mark_read(bob.user_id, row.id)

    await stack.bus.publish(_installed(ben.user_id))

    [again] = await _app_rows(stack, bob.user_id)
    assert again.id == row.id
    assert again.is_read
    assert again.params is not None
    assert [a.id for a in again.params.actors] == [anna.user_id]
    # Ben installed it the second time: Anna hears of it now.
    assert len(await _app_rows(stack, anna.user_id)) == 1


async def test_app_installed_a_day_later_joins_the_row(stack):
    """Past the quiet day the row takes the new install like any group (D7)."""
    anna = await stack.provision_user("anna", is_admin=True)
    ben = await stack.provision_user("ben", is_admin=True)
    bob = await stack.provision_user("bob")
    await stack.bus.publish(_installed(anna.user_id))
    two_days_ago = (datetime.now(UTC) - timedelta(days=2)).isoformat()
    await stack.db.enqueue(
        "UPDATE notifications SET created_at=? WHERE type='app_added'",
        (two_days_ago,),
    )
    await stack.bus.publish(_installed(ben.user_id))

    [row] = await _app_rows(stack, bob.user_id)
    assert row.params is not None
    assert [a.id for a in row.params.actors] == [ben.user_id, anna.user_id]


async def test_app_installed_respects_a_block_on_the_installer(stack):
    anna = await stack.provision_user("anna", is_admin=True)
    bob = await stack.provision_user("bob")
    await stack.user_svc.block(bob.username, anna.user_id)
    await stack.bus.publish(_installed(anna.user_id))
    assert await _app_rows(stack, bob.user_id) == []


async def test_app_installed_by_nobody_known_still_names_the_app(stack):
    bob = await stack.provision_user("bob")
    await stack.bus.publish(AppInstalled(app_id="chess", name="Chess"))
    [row] = await _app_rows(stack, bob.user_id)
    assert row.title == "Someone added Chess"


def test_app_added_is_filed_under_activity():
    """Not "About you" (nothing about the member) nor "Needs you" (nothing
    to do): household activity, In app unless the member chose Push."""
    from socialhome.domain.notification_kinds import (
        KIND_DEFAULTS,
        NotifDelivery,
        NotifKind,
        notif_kind,
    )

    assert notif_kind("app_added") is NotifKind.ACTIVITY
    assert KIND_DEFAULTS[NotifKind.ACTIVITY] is NotifDelivery.IN_APP


# ─── AppChallengeDeclined: "Ben declined your Chess game" (D11) ───────────


async def test_a_declined_game_tells_the_challenger_without_a_push(stack):
    push = _CapturingPush()
    stack.notif_svc.attach_push_service(push)
    stack.notif_svc.attach_app_repo(_AppRegistry({"chess": "Chess"}))
    a = await stack.provision_user("anna")
    b = await stack.provision_user("bob")
    await stack.bus.publish(
        AppChallengeDeclined(
            app_id="chess",
            session_id="s1",
            to_user_id=a.user_id,
            from_user_id=b.user_id,
            from_display="Bob · Familie Okafor",
        )
    )
    (row,) = [
        n
        for n in await stack.notif_repo.list(a.user_id, limit=10)
        if n.type == "app_challenge_declined"
    ]
    assert row.title == "Bob · Familie Okafor declined your Chess game"
    assert row.link_url == "/apps/chess"
    assert row.params is not None and row.params.space_name == "Chess"
    # A row only: nothing waits on the challenger.
    assert push.calls == []


async def test_a_declined_game_for_an_unknown_app_reads_generic(stack):
    stack.notif_svc.attach_app_repo(_AppRegistry({}))
    a = await stack.provision_user("anna")
    await stack.bus.publish(
        AppChallengeDeclined(
            app_id="gone", session_id="s1", to_user_id=a.user_id, from_display="Bob"
        )
    )
    (row,) = [
        n
        for n in await stack.notif_repo.list(a.user_id, limit=10)
        if n.type == "app_challenge_declined"
    ]
    assert row.title == "Bob declined your game"


# ─── AppGameEnded: "Ben no longer has Chess, so your game ended" (D9) ───────


async def test_an_ended_game_tells_the_player_about_them_without_a_push(stack):
    push = _CapturingPush()
    stack.notif_svc.attach_push_service(push)
    stack.notif_svc.attach_app_repo(_AppRegistry({"chess": "Chess"}))
    a = await stack.provision_user("anna")
    b = await stack.provision_user("bob")
    await stack.bus.publish(
        AppGameEnded(
            app_id="chess",
            session_id="s1",
            to_user_id=a.user_id,
            from_user_id=b.user_id,
            from_display="Bob · Familie Okafor",
        )
    )
    (row,) = [
        n
        for n in await stack.notif_repo.list(a.user_id, limit=10)
        if n.type == "app_game_ended"
    ]
    assert row.title == "Bob · Familie Okafor no longer has Chess, so your game ended"
    assert row.link_url == "/apps/chess"
    assert row.params is not None and row.params.space_name == "Chess"
    assert notif_kind("app_game_ended") is NotifKind.ABOUT_YOU
    # A row only: nothing waits on the player, nothing can be done.
    assert push.calls == []


async def test_an_ended_game_for_an_unknown_app_reads_generic(stack):
    stack.notif_svc.attach_app_repo(_AppRegistry({}))
    a = await stack.provision_user("anna")
    await stack.bus.publish(
        AppGameEnded(
            app_id="gone", session_id="s1", to_user_id=a.user_id, from_display="Bob"
        )
    )
    (row,) = [
        n
        for n in await stack.notif_repo.list(a.user_id, limit=10)
        if n.type == "app_game_ended"
    ]
    assert row.title == "Bob no longer has the app, so your game ended"


# ─── AppTurn: "Your turn with Ben in Chess" (owner decision 2026-10-30) ────


class _HeldCatalog:
    """The held catalog copy the service names an app from."""

    def __init__(self, *entries: AppCatalogEntry) -> None:
        self._entries = {e.app_id: e for e in entries}

    def cached_entry(self, app_id: str) -> AppCatalogEntry | None:
        return self._entries.get(app_id)


class _AppOpen:
    """WebSocket manager stand-in: who has which app on screen."""

    def __init__(self, open_: dict[str, str]) -> None:
        self._open = open_

    def is_user_active_in_conversation(self, user_id: str, key: str) -> bool:
        return self._open.get(user_id) == key


def _turn(to, by, session: str = "s1", app: str = "chess", **kw) -> AppTurn:
    return AppTurn(
        app_id=app,
        session_id=session,
        to_user_id=to.user_id,
        from_user_id=by.user_id,
        **kw,
    )


async def _turn_rows(stack, user):
    return [
        n
        for n in await stack.notif_repo.list(user.user_id, limit=20)
        if n.type == "app_turn"
    ]


async def test_your_turn_is_one_quiet_row_per_game(stack):
    push = _CapturingPush()
    stack.notif_svc.attach_push_service(push)
    stack.notif_svc.attach_app_repo(_AppRegistry({"chess": "Chess"}))
    a = await stack.provision_user("anna")
    b = await stack.provision_user("bob")
    await stack.bus.publish(_turn(a, b, from_display="Bob · Familie Okafor"))
    (row,) = await _turn_rows(stack, a)
    assert row.title == "Your turn with Bob · Familie Okafor in Chess"
    assert row.link_url == "/apps/chess"
    assert row.object_key == "app_session:chess/s1"
    assert row.params is not None and row.params.space_name == "Chess"
    assert [x.id for x in row.params.actors] == [b.user_id]
    assert notif_kind("app_turn") is NotifKind.GAMES
    # In app by default: a row, never a buzz.
    assert push.calls == []
    # The next turn in the same game moves the same row on (D7) …
    await stack.bus.publish(_turn(a, b, from_display="Bob · Familie Okafor"))
    assert len(await _turn_rows(stack, a)) == 1
    # … another game is its own row.
    await stack.bus.publish(_turn(a, b, session="s2", from_display="Bob"))
    assert len(await _turn_rows(stack, a)) == 2


async def test_your_turn_at_a_group_table_from_someone_unknown_here(stack):
    """A player at a group table whose household this one doesn't know
    (v_76): no actor id, the hub's name for them."""
    stack.notif_svc.attach_app_repo(_AppRegistry({"quiz": "Quiz"}))
    a = await stack.provision_user("anna")
    await stack.bus.publish(
        AppTurn(
            app_id="quiz",
            session_id="t1",
            to_user_id=a.user_id,
            from_user_id=None,
            from_display="Cleo · Home c",
        )
    )
    (row,) = await _turn_rows(stack, a)
    assert row.title == "Your turn with Cleo · Home c in Quiz"
    await stack.bus.publish(
        AppTurn(app_id="quiz", session_id="t2", to_user_id=a.user_id, from_user_id=None)
    )
    rows = await _turn_rows(stack, a)
    assert len(rows) == 2 and any("Someone" in r.title for r in rows)


async def test_your_turn_pushes_only_when_games_is_set_to_push(stack):
    push = _CapturingPush()
    stack.notif_svc.attach_push_service(push)
    stack.notif_svc.attach_app_repo(_AppRegistry({"chess": "Chess"}))
    a = await stack.provision_user("anna")
    b = await stack.provision_user("bob")
    await stack.user_svc.patch_preferences("anna", {"notif_kinds": {"games": "push"}})
    await stack.bus.publish(_turn(a, b, from_display="Bob"))
    (row,) = await _turn_rows(stack, a)
    # D11: who and where only — the person and the app, never the move.
    assert [p.title for _, p in push.calls] == ["Your turn with Bob in Chess"]
    assert row.title == "Your turn with Bob in Chess"
    # A repeat on the still-unread row is silent (D8).
    await stack.bus.publish(_turn(a, b, from_display="Bob"))
    assert len(push.calls) == 1


async def test_your_turn_off_blocked_or_with_the_app_open_makes_no_row(stack):
    stack.notif_svc.attach_app_repo(_AppRegistry({"chess": "Chess"}))
    a = await stack.provision_user("anna")
    b = await stack.provision_user("bob")
    c = await stack.provision_user("carol")
    d = await stack.provision_user("dan")
    await stack.user_svc.patch_preferences("anna", {"notif_kinds": {"games": "off"}})
    await stack.bus.publish(_turn(a, b))
    assert await _turn_rows(stack, a) == []
    # Carol blocked Bob: his turns never reach her.
    await SqliteUserRepo(stack.db).block(c.user_id, b.user_id)
    await stack.bus.publish(_turn(c, b))
    assert await _turn_rows(stack, c) == []
    # Dan has Chess on screen: the move is in front of him already.
    stack.notif_svc.attach_ws_manager(_AppOpen({d.user_id: "app:chess"}))
    await stack.bus.publish(_turn(d, b))
    assert await _turn_rows(stack, d) == []
    # Another app open doesn't count.
    await stack.bus.publish(_turn(d, b, app="go"))
    assert len(await _turn_rows(stack, d)) == 1


async def test_your_turn_names_the_app_in_the_readers_language(stack):
    stack.notif_svc.attach_app_repo(_AppRegistry({"battleships": "Battleships"}))
    stack.notif_svc.attach_app_catalog(
        _HeldCatalog(
            AppCatalogEntry.from_dict(
                {
                    "app_id": "battleships",
                    "name": "Battleships",
                    "latest_version": "1",
                    "description": "x",
                    "bundle_url": "https://example/b.tgz",
                    "bundle_sha256": "ab" * 32,
                    "i18n": {"de": {"name": "Schiffe versenken"}},
                }
            )
        )
    )
    a = await stack.provision_user("anna")
    b = await stack.provision_user("bob")
    await stack.user_svc.patch_preferences("anna", {"locale": "de"})
    await stack.bus.publish(_turn(a, b, app="battleships", from_display="Bob"))
    (row,) = await _turn_rows(stack, a)
    assert row.params is not None
    assert row.params.space_name == "Schiffe versenken"
    # Bob reads English: the catalog's own name.
    await stack.bus.publish(_turn(b, a, app="battleships", from_display="Anna"))
    (row,) = await _turn_rows(stack, b)
    assert row.params is not None and row.params.space_name == "Battleships"


async def test_your_turn_for_an_unknown_app_reads_generic(stack):
    stack.notif_svc.attach_app_repo(_AppRegistry({}))
    a = await stack.provision_user("anna")
    b = await stack.provision_user("bob")
    await stack.bus.publish(_turn(a, b, app="gone", from_display="Bob"))
    (row,) = await _turn_rows(stack, a)
    assert row.title == "Your turn with Bob"


async def test_your_turn_from_a_guardian_blocked_sender_makes_no_row(stack):
    """§CP.F2: a guardian block between the player and the sender keeps
    the turn row away (the gate every row passes)."""
    stack.notif_svc.attach_app_repo(_AppRegistry({"chess": "Chess"}))
    kid = await stack.provision_user("kid")
    ben = await stack.provision_user("ben")
    ann = await stack.provision_user("ann")
    stack.notif_svc.attach_child_protection(_BlockingCP(kid.user_id, ben.user_id))
    await stack.bus.publish(_turn(kid, ben, from_display="Ben"))
    assert await _turn_rows(stack, kid) == []
    # Someone else's turn still reaches the kid.
    await stack.bus.publish(_turn(kid, ann, session="s2", from_display="Ann"))
    assert len(await _turn_rows(stack, kid)) == 1


def _battleships_catalog() -> _HeldCatalog:
    return _HeldCatalog(
        AppCatalogEntry.from_dict(
            {
                "app_id": "battleships",
                "name": "Battleships",
                "latest_version": "2",
                "description": "x",
                "bundle_url": "https://example/b.tgz",
                "bundle_sha256": "ab" * 32,
                "i18n": {"de": {"name": "Schiffe versenken"}},
            }
        )
    )


async def _every_game_row(stack, to, by) -> None:
    """One of each app row for *to*, about Battleships, sent by *by*."""
    app = "battleships"
    for event in (
        AppChallengeReceived(
            app_id=app,
            session_id="s1",
            to_user_id=to.user_id,
            from_display="Ben",
            from_user_id=by.user_id,
        ),
        AppChallengeReceived(
            app_id=app,
            session_id="s2",
            to_user_id=to.user_id,
            from_display="Ben",
            from_user_id=by.user_id,
            continued=True,
        ),
        AppChallengeWaiting(
            app_id=app,
            session_id="s3",
            to_user_id=to.user_id,
            from_display="Ben",
            from_user_id=by.user_id,
            app_name="Battleships",
            reason="app_off",
        ),
        AppChallengeDeclined(
            app_id=app,
            session_id="s4",
            to_user_id=to.user_id,
            from_display="Ben",
            from_user_id=by.user_id,
        ),
        AppGameEnded(
            app_id=app,
            session_id="s5",
            to_user_id=to.user_id,
            from_display="Ben",
            from_user_id=by.user_id,
        ),
        _turn(to, by, session="s6", app=app, from_display="Ben"),
        AppRequested(
            app_id=app,
            name="Battleships",
            requested_by=by.user_id,
            recipients=(to.user_id,),
        ),
        AppUpdateAvailable(
            app_id=app, name="Battleships", version="2", recipients=(to.user_id,)
        ),
        AppInstalled(app_id=app, name="Battleships", installed_by=by.user_id),
    ):
        await stack.bus.publish(event)


_GAME_ROWS = {
    "app_challenge",
    "app_challenge_continue",
    "app_challenge_waiting",
    "app_challenge_declined",
    "app_game_ended",
    "app_turn",
    "app_request",
    "app_update",
    "app_added",
}


async def _game_rows(stack, user):
    return [
        n
        for n in await stack.notif_repo.list(user.user_id, limit=50)
        if n.type in _GAME_ROWS
    ]


async def test_every_game_row_names_the_app_in_the_readers_language(stack):
    """Invite, continue, waiting, declined, ended, turn, asked, update and
    added all name the app as the turn row does: the held catalog's name
    in the reader's language, in the title and as the row's place (the
    client builds its sentence from that)."""
    stack.notif_svc.attach_app_repo(_AppRegistry({"battleships": "Battleships"}))
    stack.notif_svc.attach_app_catalog(_battleships_catalog())
    anna = await stack.provision_user("anna", is_admin=True)
    ben = await stack.provision_user("ben")
    await stack.user_svc.patch_preferences("anna", {"locale": "de"})
    await _every_game_row(stack, anna, ben)
    rows = await _game_rows(stack, anna)
    assert {n.type for n in rows} == _GAME_ROWS
    for row in rows:
        assert row.params is not None
        assert row.params.space_name == "Schiffe versenken", row.type
        assert "Schiffe versenken" in row.title, row.type
        assert "Battleships" not in row.title, row.type


async def test_game_rows_use_the_bundles_own_name_before_the_catalog_answers(
    stack,
):
    """Right after a restart the catalog's copy isn't held yet: the
    installed bundle's own ``i18n`` names the app in the reader's
    language; someone reading another language gets the installed name."""
    stack.notif_svc.attach_app_repo(
        _AppRegistry(
            {"battleships": "Battleships"},
            i18n={"battleships": (("de", "Schiffe versenken"),)},
        )
    )
    anna = await stack.provision_user("anna", is_admin=True)
    ben = await stack.provision_user("ben", is_admin=True)
    await stack.user_svc.patch_preferences("anna", {"locale": "de-AT"})
    await _every_game_row(stack, anna, ben)
    await _every_game_row(stack, ben, anna)
    for user, name in ((anna, "Schiffe versenken"), (ben, "Battleships")):
        rows = await _game_rows(stack, user)
        assert {n.type for n in rows} == _GAME_ROWS
        for row in rows:
            assert row.params is not None
            assert row.params.space_name == name, (user.username, row.type)


async def test_a_waiting_invite_for_an_app_not_here_uses_the_catalog_name(stack):
    """The app isn't installed: the held catalog still names it in the
    reader's language; without it, the name the event carries."""
    stack.notif_svc.attach_app_repo(_AppRegistry({}))
    anna = await stack.provision_user("anna")
    await stack.user_svc.patch_preferences("anna", {"locale": "de"})
    waiting = AppChallengeWaiting(
        app_id="battleships",
        session_id="s1",
        to_user_id=anna.user_id,
        from_display="Ben",
        from_user_id="r-ben",
        app_name="Battleships",
        reason="app_missing",
    )
    await stack.bus.publish(waiting)
    [row] = await _rows_of(stack, anna.user_id, "app_challenge_waiting")
    assert row.params is not None and row.params.space_name == "Battleships"
    stack.notif_svc.attach_app_catalog(_battleships_catalog())
    await stack.bus.publish(replace(waiting, session_id="s2", from_user_id="r-cleo"))
    rows = await _rows_of(stack, anna.user_id, "app_challenge_waiting")
    assert {r.params.space_name for r in rows if r.params} == {
        "Battleships",
        "Schiffe versenken",
    }


async def test_opening_the_app_reads_its_turn_rows_and_the_next_turn_reopens(stack):
    stack.notif_svc.attach_app_repo(_AppRegistry({"chess": "Chess"}))
    a = await stack.provision_user("anna")
    b = await stack.provision_user("bob")
    await stack.bus.publish(_turn(a, b, session="s1", from_display="Bob"))
    await stack.bus.publish(_turn(a, b, session="s2", from_display="Bob"))
    changed: list[NotificationReadChanged] = []

    async def _seen(e: NotificationReadChanged) -> None:
        changed.append(e)

    stack.bus.subscribe(NotificationReadChanged, _seen)
    await stack.bus.publish(
        AppTurnsSeen(app_id="chess", user_id=a.user_id, session_ids=("s1",))
    )
    rows = {n.object_key: n for n in await _turn_rows(stack, a)}
    assert rows["app_session:chess/s1"].is_read
    assert not rows["app_session:chess/s2"].is_read
    assert changed and changed[-1].unread_count == 1
    # Bob moves again: the read row comes back unread (D7).
    await stack.bus.publish(_turn(a, b, session="s1", from_display="Bob"))
    rows = {n.object_key: n for n in await _turn_rows(stack, a)}
    assert len(rows) == 2
    assert not rows["app_session:chess/s1"].is_read


# ─── AppRequested: "Milo asked for Chess" ("Ask an admin", D4) ─────────────


async def _request_rows(stack, user_id: str):
    return [
        n
        for n in await stack.notif_repo.list(user_id, limit=20)
        if n.type == "app_request"
    ]


def _asked(user_id: str, *recipients: str) -> AppRequested:
    return AppRequested(
        app_id="chess", name="Chess", requested_by=user_id, recipients=recipients
    )


async def test_an_app_request_is_a_needs_you_row_for_each_decider(stack):
    anna = await stack.provision_user("anna", is_admin=True)
    ben = await stack.provision_user("ben", is_admin=True)
    milo = await stack.provision_user("milo")
    await stack.bus.publish(_asked(milo.user_id, anna.user_id, ben.user_id))

    for admin in (anna, ben):
        [row] = await _request_rows(stack, admin.user_id)
        assert row.title == "milo asked for Chess"
        assert row.object_key == "app:chess"
        assert row.link_url == "/apps/chess/about"
        assert row.is_pending_action
        assert row.params is not None
        assert row.params.space_name == "Chess"
        [pending] = await stack.notif_svc.pending_actions(admin.user_id)
        assert pending.id == row.id
    assert await _request_rows(stack, milo.user_id) == []
    assert await stack.notif_svc.pending_app_requests(milo.user_id) == {"chess"}


async def test_asks_for_one_app_join_one_row(stack):
    """ "Milo and Kiki asked for Chess": one row per app, never one per ask."""
    anna = await stack.provision_user("anna", is_admin=True)
    milo = await stack.provision_user("milo")
    kiki = await stack.provision_user("kiki")
    await stack.bus.publish(_asked(milo.user_id, anna.user_id))
    await stack.bus.publish(_asked(kiki.user_id, anna.user_id))
    await stack.bus.publish(_asked(milo.user_id, anna.user_id))

    [row] = await _request_rows(stack, anna.user_id)
    assert row.params is not None
    assert [a.id for a in row.params.actors] == [milo.user_id, kiki.user_id]
    assert row.params.actor_count == 2


async def test_adding_the_app_answers_the_request_for_every_decider(stack):
    anna = await stack.provision_user("anna", is_admin=True)
    ben = await stack.provision_user("ben", is_admin=True)
    milo = await stack.provision_user("milo")
    await stack.bus.publish(_asked(milo.user_id, anna.user_id, ben.user_id))
    await stack.bus.publish(_installed(ben.user_id))

    for admin in (anna, ben):
        [row] = await _request_rows(stack, admin.user_id)
        assert row.params is not None and row.params.handled is not None
        assert row.params.handled.outcome == "approved"
        assert row.params.handled.by is not None
        assert row.params.handled.by.id == ben.user_id
        assert await stack.notif_svc.pending_actions(admin.user_id) == []
    assert await stack.notif_svc.pending_app_requests(milo.user_id) == frozenset()


async def test_not_now_declines_the_request(stack):
    anna = await stack.provision_user("anna", is_admin=True)
    milo = await stack.provision_user("milo")
    await stack.bus.publish(_asked(milo.user_id, anna.user_id))
    await stack.bus.publish(
        AppRequestDismissed(app_id="chess", dismissed_by=anna.user_id)
    )
    [row] = await _request_rows(stack, anna.user_id)
    assert row.params is not None and row.params.handled is not None
    assert row.params.handled.outcome == "declined"
    # Asking again opens it again.
    await stack.bus.publish(_asked(milo.user_id, anna.user_id))
    [row] = await _request_rows(stack, anna.user_id)
    assert row.is_pending_action


async def test_an_app_request_from_someone_unknown_is_dropped(stack):
    anna = await stack.provision_user("anna", is_admin=True)
    await stack.bus.publish(_asked("ghost", anna.user_id))
    assert await _request_rows(stack, anna.user_id) == []


async def test_an_app_request_skips_a_decider_who_is_gone(stack):
    milo = await stack.provision_user("milo")
    await stack.bus.publish(_asked(milo.user_id, "ghost"))
    assert await stack.notif_svc.pending_app_requests(milo.user_id) == frozenset()


def test_app_request_is_filed_under_needs_you():
    assert notif_kind("app_request") is NotifKind.NEEDS_YOU


class _OffApp:
    """An app registry where Chess is installed but turned off."""

    def __init__(self) -> None:
        self.enabled = False

    async def get(self, app_id: str):
        return _app_row("chess", "Chess", enabled=self.enabled)


async def test_an_ask_to_turn_an_app_on_waits_until_it_is_on(stack):
    """D10: "Ask to turn it on" — the request waits while the app is off,
    and turning it on answers it for every decider."""
    registry = _OffApp()
    stack.notif_svc.attach_app_repo(registry)
    anna = await stack.provision_user("anna", is_admin=True)
    milo = await stack.provision_user("milo")
    await stack.bus.publish(_asked(milo.user_id, anna.user_id))
    [pending] = await stack.notif_svc.pending_actions(anna.user_id)
    assert pending.type == "app_request"
    # Turning it off again changes nothing.
    await stack.bus.publish(AppEnabledChanged(app_id="chess", enabled=False))
    assert len(await stack.notif_svc.pending_actions(anna.user_id)) == 1
    registry.enabled = True
    await stack.bus.publish(AppEnabledChanged(app_id="chess", enabled=True))
    [row] = await _request_rows(stack, anna.user_id)
    assert row.params is not None and row.params.handled is not None
    assert row.params.handled.outcome == "approved"
    assert await stack.notif_svc.pending_actions(anna.user_id) == []


# ─── D10: a game invite that waits for its app ─────────────────────────────


def _waiting(
    to_user_id: str,
    *,
    reason: str = "app_missing",
    sid: str = "s1",
    sender: str = "r-ben",
):
    return AppChallengeWaiting(
        app_id="chess",
        session_id=sid,
        to_user_id=to_user_id,
        from_display="Ben · Lakeside",
        from_user_id=sender,
        app_name="Chess",
        reason=reason,
    )


async def _rows_of(stack, user_id: str, type: str):
    return [n for n in await stack.notif_repo.list(user_id, limit=20) if n.type == type]


async def test_a_waiting_invite_is_a_needs_you_row_with_its_reason(stack):
    push = _CapturingPush()
    stack.notif_svc.attach_push_service(push)
    milo = await stack.provision_user("milo")
    await stack.bus.publish(_waiting(milo.user_id))
    [row] = await _rows_of(stack, milo.user_id, "app_challenge_waiting")
    assert row.title == "Ben · Lakeside invited you to play Chess"
    assert row.object_key == "app_session:chess/s1"
    assert row.link_url == "/apps/chess/about"
    assert row.body is None
    assert row.params is not None
    assert row.params.flags == ("app_missing",)
    assert row.params.space_name == "Chess"
    assert [a.id for a in row.params.actors] == ["r-ben"]
    [pending] = await stack.notif_svc.pending_actions(milo.user_id)
    assert pending.id == row.id
    # Needs you → a push by default; title only (§25.3).
    assert push.calls
    assert "Chess" in push.calls[-1][1].title


async def test_a_waiting_invite_for_a_turned_off_app_says_so(stack):
    milo = await stack.provision_user("milo")
    await stack.bus.publish(_waiting(milo.user_id, reason="app_off"))
    [row] = await _rows_of(stack, milo.user_id, "app_challenge_waiting")
    assert row.params is not None and row.params.flags == ("app_off",)


async def test_a_waiting_invite_becomes_a_playable_one(stack):
    """The app arrived: the waiting row makes way for a normal invite — a
    fresh row (so it buzzes), Play / Decline."""
    push = _CapturingPush()
    stack.notif_svc.attach_push_service(push)
    milo = await stack.provision_user("milo")
    await stack.bus.publish(_waiting(milo.user_id))
    before = len(push.calls)
    await stack.bus.publish(
        AppChallengeReceived(
            app_id="chess",
            session_id="s1",
            to_user_id=milo.user_id,
            from_display="Ben · Lakeside",
            from_user_id="r-ben",
        )
    )
    [waiting] = await _rows_of(stack, milo.user_id, "app_challenge_waiting")
    assert waiting.params is not None and waiting.params.handled is not None
    assert waiting.params.handled.outcome == "done"
    [invite] = await _rows_of(stack, milo.user_id, "app_challenge")
    assert invite.object_key == "app_session:chess/s1"
    assert [n.id for n in await stack.notif_svc.pending_actions(milo.user_id)] == [
        invite.id
    ]
    assert len(push.calls) == before + 1


async def test_a_declined_or_withdrawn_waiting_invite_leaves_needs_you(stack):
    milo = await stack.provision_user("milo")
    await stack.bus.publish(_waiting(milo.user_id, sid="s1"))
    await stack.bus.publish(_waiting(milo.user_id, sid="s2", sender="r-eve"))
    for sid, outcome in (("s1", "declined"), ("s2", "withdrawn")):
        await stack.bus.publish(
            AppChallengeEnded(
                app_id="chess",
                user_id=milo.user_id,
                session_ids=(sid,),
                outcome=outcome,
            )
        )
    rows = await _rows_of(stack, milo.user_id, "app_challenge_waiting")
    assert sorted(
        n.params.handled.outcome
        for n in rows
        if n.params is not None and n.params.handled is not None
    ) == ["declined", "withdrawn"]
    assert await stack.notif_svc.pending_actions(milo.user_id) == []


async def test_a_waiting_invite_runs_out_like_any_invite(stack):
    milo = await stack.provision_user("milo")
    await stack.bus.publish(_waiting(milo.user_id))
    [row] = await _rows_of(stack, milo.user_id, "app_challenge_waiting")
    old = (datetime.now(UTC) - timedelta(days=15)).isoformat()
    await stack.db.enqueue(
        "UPDATE notifications SET created_at=? WHERE id=?", (old, row.id)
    )
    assert await stack.notif_svc.pending_actions(milo.user_id) == []
    [row] = await _rows_of(stack, milo.user_id, "app_challenge_waiting")
    assert row.params is not None and row.params.handled is not None
    assert row.params.handled.outcome == "expired"


def test_a_waiting_invite_is_filed_under_needs_you():
    assert notif_kind("app_challenge_waiting") is NotifKind.NEEDS_YOU


# ─── AppUpdateAvailable: one "Needs you" row per app for admins (D7) ───────


class _InstalledVersions:
    """The app registry with each app's installed version."""

    def __init__(self, versions: dict[str, str]) -> None:
        self.versions = versions

    async def get(self, app_id: str):
        version = self.versions.get(app_id)
        if version is None:
            return None
        return _app_row(app_id, app_id.title(), version=version)


async def _update_rows(stack, user_id: str):
    return [
        n
        for n in await stack.notif_repo.list(user_id, limit=20)
        if n.type == "app_update"
    ]


def _available(version: str, *recipients: str) -> AppUpdateAvailable:
    return AppUpdateAvailable(
        app_id="chess", name="Chess", version=version, recipients=recipients
    )


def _pushes_to(push: _CapturingPush, user_id: str) -> int:
    return sum(1 for ids, _ in push.calls if ids == [user_id])


async def test_an_update_is_one_needs_you_row_per_admin(stack):
    push = _CapturingPush()
    stack.notif_svc.attach_push_service(push)
    stack.notif_svc.attach_app_repo(_InstalledVersions({"chess": "2026.10.21"}))
    anna = await stack.provision_user("anna", is_admin=True)
    ben = await stack.provision_user("ben", is_admin=True)
    milo = await stack.provision_user("milo")
    await stack.bus.publish(
        _available("2026.10.28", anna.user_id, ben.user_id, milo.user_id)
    )

    for admin in (anna, ben):
        [row] = await _update_rows(stack, admin.user_id)
        assert row.title == "Chess has an update"
        assert row.object_key == "app:chess"
        assert row.link_url == "/apps/chess/about"
        assert row.body == "2026.10.28"
        assert row.is_pending_action
        assert row.params is not None and row.params.space_name == "Chess"
        assert row.params.actors == ()
        [pending] = await stack.notif_svc.pending_actions(admin.user_id)
        assert pending.id == row.id
        # "Needs you" pushes by default.
        assert _pushes_to(push, admin.user_id) == 1
    # Never a member, even one named by mistake.
    assert await _update_rows(stack, milo.user_id) == []


async def test_the_daily_check_repeating_adds_nothing(stack):
    """The same version again (tomorrow's check, read or not): no second
    row, no second push."""
    push = _CapturingPush()
    stack.notif_svc.attach_push_service(push)
    stack.notif_svc.attach_app_repo(_InstalledVersions({"chess": "2026.10.21"}))
    anna = await stack.provision_user("anna", is_admin=True)
    await stack.bus.publish(_available("2026.10.28", anna.user_id))
    [row] = await _update_rows(stack, anna.user_id)
    await stack.notif_repo.mark_read(row.id, anna.user_id)
    await stack.bus.publish(_available("2026.10.28", anna.user_id))
    await stack.bus.publish(_available("2026.10.28", anna.user_id))

    [again] = await _update_rows(stack, anna.user_id)
    assert again.id == row.id
    assert again.is_read
    assert _pushes_to(push, anna.user_id) == 1


async def test_an_admin_added_later_gets_the_row_too(stack):
    stack.notif_svc.attach_app_repo(_InstalledVersions({"chess": "2026.10.21"}))
    anna = await stack.provision_user("anna", is_admin=True)
    await stack.bus.publish(_available("2026.10.28", anna.user_id))
    ben = await stack.provision_user("ben", is_admin=True)
    await stack.bus.publish(_available("2026.10.28", anna.user_id, ben.user_id))
    assert len(await _update_rows(stack, anna.user_id)) == 1
    assert len(await _update_rows(stack, ben.user_id)) == 1


async def test_an_even_newer_version_reopens_the_row(stack):
    push = _CapturingPush()
    stack.notif_svc.attach_push_service(push)
    stack.notif_svc.attach_app_repo(_InstalledVersions({"chess": "2026.10.21"}))
    anna = await stack.provision_user("anna", is_admin=True)
    await stack.bus.publish(_available("2026.10.28", anna.user_id))
    [row] = await _update_rows(stack, anna.user_id)
    await stack.notif_repo.mark_read(row.id, anna.user_id)
    await stack.bus.publish(_available("2026.10.28.1", anna.user_id))

    [again] = await _update_rows(stack, anna.user_id)
    assert again.id == row.id  # re-opened, never a second row
    assert again.body == "2026.10.28.1"
    assert not again.is_read
    assert again.is_pending_action
    assert _pushes_to(push, anna.user_id) == 2


async def test_updating_resolves_the_row_for_every_admin(stack):
    stack.notif_svc.attach_app_repo(_InstalledVersions({"chess": "2026.10.21"}))
    anna = await stack.provision_user("anna", is_admin=True)
    ben = await stack.provision_user("ben", is_admin=True)
    await stack.bus.publish(_available("2026.10.28", anna.user_id, ben.user_id))
    await stack.bus.publish(
        AppUpdated(
            app_id="chess",
            name="Chess",
            old_version="2026.10.21",
            new_version="2026.10.28",
            updated_by=ben.user_id,
        )
    )
    for admin in (anna, ben):
        [row] = await _update_rows(stack, admin.user_id)
        assert row.params is not None and row.params.handled is not None
        assert row.params.handled.outcome == "done"
        assert row.params.handled.by is not None
        assert row.params.handled.by.id == ben.user_id
        assert await stack.notif_svc.pending_actions(admin.user_id) == []


@pytest.mark.parametrize("gone", ["update_gone", "uninstalled"])
async def test_the_update_going_away_resolves_the_row(stack, gone):
    stack.notif_svc.attach_app_repo(_InstalledVersions({"chess": "2026.10.21"}))
    anna = await stack.provision_user("anna", is_admin=True)
    await stack.bus.publish(_available("2026.10.28", anna.user_id))
    await stack.bus.publish(
        AppUpdateGone(app_id="chess")
        if gone == "update_gone"
        else AppUninstalled(app_id="chess")
    )
    [row] = await _update_rows(stack, anna.user_id)
    assert row.params is not None and row.params.handled is not None
    assert row.params.handled.by is None
    assert await stack.notif_svc.pending_actions(anna.user_id) == []


async def test_a_row_the_events_missed_resolves_when_read(stack):
    """An update made while the event was missed (a restart), or an admin
    who is no longer one: Needs you drops the row on its next read."""
    apps = _InstalledVersions({"chess": "2026.10.21"})
    stack.notif_svc.attach_app_repo(apps)
    anna = await stack.provision_user("anna", is_admin=True)
    await stack.bus.publish(_available("2026.10.28", anna.user_id))
    assert len(await stack.notif_svc.pending_actions(anna.user_id)) == 1
    apps.versions["chess"] = "2026.10.28"
    assert await stack.notif_svc.pending_actions(anna.user_id) == []
    [row] = await _update_rows(stack, anna.user_id)
    assert row.params is not None and row.params.handled is not None
    assert row.params.handled.outcome == "done"


def test_app_update_is_filed_under_needs_you():
    assert notif_kind("app_update") is NotifKind.NEEDS_YOU


# ─── The daily check end to end (AppService → bus → rows) ──────────────────


class _Catalog:
    def __init__(self, entry) -> None:
        self.entry = entry
        self.status = SimpleNamespace(checked_at=None, stale=False)

    async def fetch_catalog(self, *, force: bool = False):
        return [self.entry]


def _chess_entry(version: str, *, min_core_version: str | None = None):
    return AppCatalogEntry(
        app_id="chess",
        name="Chess",
        latest_version=version,
        description="d",
        icon_url=None,
        capabilities=("storage",),
        bundle_url="https://example.com/chess.tgz",
        bundle_sha256="ab" * 32,
        permissions=("storage",),
        min_core_version=min_core_version,
    )


class _OneApp:
    """``AbstractAppRepo`` slice: chess at a version."""

    def __init__(self, version: str) -> None:
        self.app = InstalledApp(
            app_id="chess",
            name="Chess",
            version=version,
            enabled=True,
            manifest=AppManifest(
                entry="index.html", icon=None, capabilities=("storage",)
            ),
            bundle_path=f"chess/{version}",
            bundle_sha256="ab" * 32,
            source_url="https://example.com/chess.tgz",
            installed_by=None,
            installed_at="2026-10-21T09:00:00+00:00",
        )

    async def list_installed(self):
        return [self.app]

    async def get(self, app_id: str):
        return self.app if app_id == "chess" else None


async def _checker(stack, tmp_dir, catalog, repo) -> AppService:
    stack.notif_svc.attach_app_repo(repo)

    async def downloader(url: str) -> bytes:  # pragma: no cover - never called
        raise AssertionError("the check must not download anything")

    return AppService(
        repo=repo,  # type: ignore[arg-type]
        catalog=catalog,  # type: ignore[arg-type]
        apps_path=tmp_dir,
        downloader=downloader,
        bus=stack.bus,
        core_version="2026.10.29",
        users=SqliteUserRepo(stack.db),
    )


async def test_the_daily_check_writes_one_row_per_app(stack, tmp_dir):
    anna = await stack.provision_user("anna", is_admin=True)
    milo = await stack.provision_user("milo")
    catalog = _Catalog(_chess_entry("2026.10.28"))
    svc = await _checker(stack, tmp_dir, catalog, _OneApp("2026.10.21"))
    await svc.check_for_updates()
    await svc.check_for_updates()
    [row] = await _update_rows(stack, anna.user_id)
    assert row.body == "2026.10.28"
    assert await _update_rows(stack, milo.user_id) == []
    # A newer version re-opens the same row.
    catalog.entry = _chess_entry("2026.11.2")
    await svc.check_for_updates()
    [again] = await _update_rows(stack, anna.user_id)
    assert (again.id, again.body) == (row.id, "2026.11.2")
    assert again.is_pending_action


async def test_the_daily_check_says_nothing_for_an_incompatible_or_stale_catalog(
    stack, tmp_dir
):
    anna = await stack.provision_user("anna", is_admin=True)
    catalog = _Catalog(_chess_entry("2026.10.28", min_core_version="2099.1.1"))
    svc = await _checker(stack, tmp_dir, catalog, _OneApp("2026.10.21"))
    await svc.check_for_updates()
    assert await _update_rows(stack, anna.user_id) == []
    catalog.entry = _chess_entry("2026.10.28")
    catalog.status = SimpleNamespace(checked_at="2026-10-28T00:00:00+00:00", stale=True)
    await svc.check_for_updates()
    assert await _update_rows(stack, anna.user_id) == []
    # The catalog answers again: now it is said.
    catalog.status = SimpleNamespace(
        checked_at="2026-10-29T00:00:00+00:00", stale=False
    )
    await svc.check_for_updates()
    assert len(await _update_rows(stack, anna.user_id)) == 1
    # The update needs a newer Social Home after all: the row goes.
    catalog.entry = _chess_entry("2026.10.28", min_core_version="2099.1.1")
    await svc.check_for_updates()
    assert await stack.notif_svc.pending_actions(anna.user_id) == []


async def test_a_repeat_invite_from_the_same_sender_joins_their_row(stack):
    """D10 bound: one waiting row per (invitee, app, sender person). A
    further invite moves the row on to the newest session, counts it and
    doesn't buzz again."""
    push = _CapturingPush()
    stack.notif_svc.attach_push_service(push)
    milo = await stack.provision_user("milo")
    await stack.bus.publish(_waiting(milo.user_id, sid="s1"))
    pushes = len(push.calls)
    await stack.bus.publish(_waiting(milo.user_id, sid="s2"))
    await stack.bus.publish(_waiting(milo.user_id, sid="s3"))
    [row] = await _rows_of(stack, milo.user_id, "app_challenge_waiting")
    assert row.object_key == "app_session:chess/s3"
    assert row.params is not None and row.params.total == 3
    assert len(push.calls) == pushes
    # The same invite again changes nothing.
    await stack.bus.publish(_waiting(milo.user_id, sid="s3"))
    [row] = await _rows_of(stack, milo.user_id, "app_challenge_waiting")
    assert row.params is not None and row.params.total == 3
    # Another sender gets their own row.
    await stack.bus.publish(
        AppChallengeWaiting(
            app_id="chess",
            session_id="e1",
            to_user_id=milo.user_id,
            from_display="Eve",
            from_user_id="r-eve",
            app_name="Chess",
            reason="app_missing",
        )
    )
    assert len(await _rows_of(stack, milo.user_id, "app_challenge_waiting")) == 2


# ─── Games in a space (v_77): "Let everyone know", closed for you ─────────


async def test_let_everyone_know_is_one_in_app_row_never_a_push(stack):
    push = _CapturingPush()
    stack.notif_svc.attach_push_service(push)
    stack.notif_svc.attach_app_repo(_AppRegistry({"chess": "Chess"}))
    a = await stack.provision_user("anna")
    b = await stack.provision_user("bob")
    await stack.bus.publish(
        AppTableAnnounced(
            app_id="chess",
            session_id="t1",
            space_id="sp1",
            to_user_id=a.user_id,
            host_display="Bob",
            space_name="Lakeside",
            host_user_id=b.user_id,
        )
    )
    (row,) = [
        n
        for n in await stack.notif_repo.list(a.user_id, limit=10)
        if n.type == "app_table_announced"
    ]
    assert row.title == "Bob started a game of Chess in Lakeside"
    assert row.link_url == "/spaces/sp1/games"
    assert notif_kind("app_table_announced") is NotifKind.GAMES
    assert push.calls == []
    # Someone Anna blocked gets no row.
    await SqliteUserRepo(stack.db).block(a.user_id, b.user_id)
    await stack.bus.publish(
        AppTableAnnounced(
            app_id="chess",
            session_id="t2",
            space_id="sp1",
            to_user_id=a.user_id,
            host_display="Bob",
            space_name="Lakeside",
            host_user_id=b.user_id,
        )
    )
    rows = [
        n
        for n in await stack.notif_repo.list(a.user_id, limit=10)
        if n.type == "app_table_announced"
    ]
    assert len(rows) == 1


async def test_a_space_game_closed_for_you_says_why(stack):
    push = _CapturingPush()
    stack.notif_svc.attach_push_service(push)
    stack.notif_svc.attach_app_repo(_AppRegistry({"chess": "Chess"}))
    a = await stack.provision_user("anna")
    for sid, reason in (("t1", "closed_by_moderator"), ("t2", "app_removed")):
        await stack.bus.publish(
            AppTableClosed(
                app_id="chess",
                session_id=sid,
                space_id="sp1",
                to_user_id=a.user_id,
                reason=reason,
                space_name="Lakeside",
            )
        )
    await stack.bus.publish(
        AppTableClosed(
            app_id="gone",
            session_id="t3",
            space_id="sp1",
            to_user_id=a.user_id,
            reason="closed_by_moderator",
            space_name="Lakeside",
        )
    )
    titles = sorted(
        n.title
        for n in await stack.notif_repo.list(a.user_id, limit=10)
        if n.type == "app_table_closed"
    )
    assert titles == [
        "A moderator closed a game in Lakeside",
        "A moderator closed the Chess game in Lakeside",
        "Chess is no longer allowed in Lakeside",
    ]
    assert notif_kind("app_table_closed") is NotifKind.ABOUT_YOU
    assert push.calls == []


# ─── Group games (v_76): invites to a group, "joined", "started" ──────────


def _group_invite(to, *, others: int | None, sid: str = "t1") -> AppChallengeReceived:
    return AppChallengeReceived(
        app_id="quiz",
        session_id=sid,
        to_user_id=to.user_id,
        from_display="Anna · Home hub",
        from_user_id="r-anna",
        others=others,
    )


async def test_a_group_invite_names_how_many_others_and_opens_whos_in(stack):
    push = _CapturingPush()
    stack.notif_svc.attach_push_service(push)
    stack.notif_svc.attach_app_repo(_AppRegistry({"quiz": "Quiz"}))
    ben = await stack.provision_user("ben")
    await stack.bus.publish(_group_invite(ben, others=3))
    [row] = await _rows_of(stack, ben.user_id, "app_challenge")
    assert row.title == "Anna · Home hub invited you and 3 others to play Quiz"
    assert row.link_url == "/apps/quiz/tables/t1"
    assert row.object_key == "app_session:quiz/t1"
    assert row.params is not None
    assert row.params.flags == ("group",) and row.params.others == 3
    # Title only on the push (§25.3): who and which app.
    assert [p.title for _, p in push.calls] == [row.title]
    await stack.bus.publish(_group_invite(ben, others=1, sid="t2"))
    await stack.bus.publish(_group_invite(ben, others=0, sid="t3"))
    titles = {
        r.object_key: r.title
        for r in await _rows_of(stack, ben.user_id, "app_challenge")
    }
    assert titles["app_session:quiz/t2"] == (
        "Anna · Home hub invited you and 1 other to play Quiz"
    )
    assert titles["app_session:quiz/t3"] == "Anna · Home hub invited you to play Quiz"


async def test_a_one_to_one_invite_has_no_group_params(stack):
    stack.notif_svc.attach_app_repo(_AppRegistry({"quiz": "Quiz"}))
    ben = await stack.provision_user("ben")
    await stack.bus.publish(_group_invite(ben, others=None))
    [row] = await _rows_of(stack, ben.user_id, "app_challenge")
    assert row.link_url == "/apps/quiz"
    assert row.params is not None
    assert row.params.flags == () and row.params.others is None


async def test_a_group_invite_for_an_app_the_registry_lacks_reads_generic(stack):
    stack.notif_svc.attach_app_repo(_AppRegistry({}))
    ben = await stack.provision_user("ben")
    await stack.bus.publish(_group_invite(ben, others=2))
    await stack.bus.publish(_group_invite(ben, others=1, sid="t2"))
    titles = sorted(
        r.title for r in await _rows_of(stack, ben.user_id, "app_challenge")
    )
    assert titles == [
        "Anna · Home hub invited you and 1 other to play a game",
        "Anna · Home hub invited you and 2 others to play a game",
    ]


async def test_a_waiting_group_invite_keeps_a_row_of_its_own(stack):
    milo = await stack.provision_user("milo")
    await stack.bus.publish(_waiting(milo.user_id))  # a 1:1 invite from Ben
    group = AppChallengeWaiting(
        app_id="chess",
        session_id="g1",
        to_user_id=milo.user_id,
        from_display="Ben · Lakeside",
        from_user_id="r-ben",
        app_name="Chess",
        reason="app_missing",
        others=4,
    )
    await stack.bus.publish(group)
    rows = await _rows_of(stack, milo.user_id, "app_challenge_waiting")
    assert len(rows) == 2
    [g] = [r for r in rows if r.object_key == "app_session:chess/g1"]
    assert g.title == "Ben · Lakeside invited you and 4 others to play Chess"
    assert g.params is not None
    assert g.params.flags == ("app_missing", "group") and g.params.others == 4
    assert g.link_url == "/apps/chess/about"
    # A further 1:1 invite from Ben joins his 1:1 row, never the group's.
    await stack.bus.publish(_waiting(milo.user_id, sid="s2"))
    rows = await _rows_of(stack, milo.user_id, "app_challenge_waiting")
    assert sorted(r.object_key for r in rows) == [
        "app_session:chess/g1",
        "app_session:chess/s2",
    ]
    # The same group invite again changes nothing.
    await stack.bus.publish(group)
    assert len(await _rows_of(stack, milo.user_id, "app_challenge_waiting")) == 2


def _joined(to, *, by: str, others: int, can_start: bool = False) -> AppTableJoined:
    return AppTableJoined(
        app_id="quiz",
        session_id="t1",
        to_user_id=to.user_id,
        from_display=by,
        from_user_id=f"r-{by.lower()}",
        others=others,
        can_start=can_start,
    )


async def test_joined_your_game_is_one_row_per_game(stack):
    push = _CapturingPush()
    stack.notif_svc.attach_push_service(push)
    stack.notif_svc.attach_app_repo(_AppRegistry({"quiz": "Quiz"}))
    anna = await stack.provision_user("anna")
    await stack.bus.publish(_joined(anna, by="Ben", others=0))
    [row] = await _rows_of(stack, anna.user_id, "app_table_joined")
    assert row.title == "Ben joined your Quiz game"
    assert row.link_url == "/apps/quiz/tables/t1"
    assert row.object_key == "app_session:quiz/t1"
    assert row.params is not None and row.params.others == 0
    assert notif_kind("app_table_joined") is NotifKind.GAMES
    assert push.calls == []  # Games: in app by default
    await stack.bus.publish(_joined(anna, by="Cleo", others=1))
    [row] = await _rows_of(stack, anna.user_id, "app_table_joined")
    assert row.title == "Cleo and 1 other joined your Quiz game"
    assert row.params is not None and row.params.flags == ()
    await stack.bus.publish(_joined(anna, by="Dan", others=2, can_start=True))
    [row] = await _rows_of(stack, anna.user_id, "app_table_joined")
    assert row.title == "Dan and 2 others joined your Quiz game"
    assert row.params is not None
    assert row.params.flags == ("can_start",) and row.params.others == 2
    assert [a.name for a in row.params.actors] == ["Dan", "Cleo", "Ben"]


async def test_joined_your_game_pushes_when_games_is_set_to_push(stack):
    push = _CapturingPush()
    stack.notif_svc.attach_push_service(push)
    stack.notif_svc.attach_app_repo(_AppRegistry({"quiz": "Quiz"}))
    anna = await stack.provision_user("anna")
    await stack.user_svc.patch_preferences("anna", {"notif_kinds": {"games": "push"}})
    await stack.bus.publish(_joined(anna, by="Ben", others=0))
    assert [p.title for _, p in push.calls] == ["Ben joined your Quiz game"]


async def test_your_game_can_start_is_one_row_per_game_reopened(stack):
    push = _CapturingPush()
    stack.notif_svc.attach_push_service(push)
    stack.notif_svc.attach_app_repo(_AppRegistry({"quiz": "Quiz"}))
    anna = await stack.provision_user("anna")
    can = AppTableCanStart(app_id="quiz", session_id="t1", to_user_id=anna.user_id)
    await stack.bus.publish(can)
    [row] = await _rows_of(stack, anna.user_id, "app_table_can_start")
    assert row.title == "Your Quiz game can start"
    assert row.link_url == "/apps/quiz/tables/t1"
    assert row.object_key == "app_session:quiz/t1"
    assert row.params is not None and row.params.actors == ()
    assert notif_kind("app_table_can_start") is NotifKind.GAMES
    assert push.calls == []  # Games: in app by default
    # Read, then the game reaches its minimum again: the same row re-opens.
    await stack.notif_svc.mark_read(anna.user_id, row.id)
    [read] = await _rows_of(stack, anna.user_id, "app_table_can_start")
    assert read.read_at is not None
    await stack.bus.publish(can)
    [again] = await _rows_of(stack, anna.user_id, "app_table_can_start")
    assert again.id == row.id and again.read_at is None
    # Its own row, next to the joined one.
    await stack.bus.publish(_joined(anna, by="Ben", others=1, can_start=True))
    assert len(await _rows_of(stack, anna.user_id, "app_table_joined")) == 1
    # Someone who set Games to Push gets the push; an app with no name here
    # reads "Your game".
    await stack.user_svc.patch_preferences("anna", {"notif_kinds": {"games": "push"}})
    await stack.bus.publish(
        AppTableCanStart(app_id="other", session_id="t2", to_user_id=anna.user_id)
    )
    assert [p.title for _, p in push.calls] == ["Your game can start"]


def _started(to, *, others: int, sid: str = "t1") -> AppTableStarted:
    return AppTableStarted(
        app_id="quiz",
        session_id=sid,
        to_user_id=to.user_id,
        from_display="Anna · Home hub",
        from_user_id="r-anna",
        others=others,
    )


async def test_a_group_game_started(stack):
    push = _CapturingPush()
    stack.notif_svc.attach_push_service(push)
    stack.notif_svc.attach_app_repo(_AppRegistry({"quiz": "Quiz"}))
    ben = await stack.provision_user("ben")
    await stack.bus.publish(_started(ben, others=2))
    [row] = await _rows_of(stack, ben.user_id, "app_table_started")
    assert row.title == "Your Quiz game with Anna · Home hub and 2 others started"
    assert row.link_url == "/apps/quiz?session=t1"
    assert row.params is not None and row.params.others == 2
    assert notif_kind("app_table_started") is NotifKind.GAMES
    assert push.calls == []
    await stack.bus.publish(_started(ben, others=1, sid="t2"))
    await stack.bus.publish(_started(ben, others=0, sid="t3"))
    titles = {
        r.object_key: r.title
        for r in await _rows_of(stack, ben.user_id, "app_table_started")
    }
    assert titles["app_session:quiz/t2"] == (
        "Your Quiz game with Anna · Home hub and 1 other started"
    )
    assert titles["app_session:quiz/t3"] == (
        "Your Quiz game with Anna · Home hub started"
    )


async def test_a_group_game_row_for_an_unknown_app_reads_generic(stack):
    stack.notif_svc.attach_app_repo(_AppRegistry({}))
    ben = await stack.provision_user("ben")
    await stack.bus.publish(_started(ben, others=2))
    await stack.bus.publish(_joined(ben, by="Cleo", others=0))
    [started] = await _rows_of(stack, ben.user_id, "app_table_started")
    assert started.title == "Your game with Anna · Home hub and 2 others started"
    [joined] = await _rows_of(stack, ben.user_id, "app_table_joined")
    assert joined.title == "Cleo joined your game"


async def test_a_group_game_row_from_someone_blocked_makes_no_row(stack):
    stack.notif_svc.attach_app_repo(_AppRegistry({"quiz": "Quiz"}))
    anna = await stack.provision_user("anna")
    ben = await stack.provision_user("ben")
    await SqliteUserRepo(stack.db).block(anna.user_id, ben.user_id)
    await stack.bus.publish(
        AppTableJoined(
            app_id="quiz",
            session_id="t1",
            to_user_id=anna.user_id,
            from_display="Ben",
            from_user_id=ben.user_id,
            others=0,
        )
    )
    assert await _rows_of(stack, anna.user_id, "app_table_joined") == []


async def test_gift_draw_rows_never_name_whom_you_give_to(stack):
    """v_78: "Your gift draw is ready" (pushed, title only), drawn again,
    a hand-over and a wish-list change — each a row into Social Home's own
    result sheet, none naming the person drawn."""
    push = _CapturingPush()
    stack.notif_svc.attach_push_service(push)
    a = await stack.provision_user("anna")
    expected = {
        "ready": (
            "app_draw_ready",
            "Your gift draw is ready — see who you're giving to",
        ),
        "again": (
            "app_draw_ready",
            "The names were drawn again — see who you're giving to now",
        ),
        "handover": (
            "app_draw_changed",
            "The person you were giving to left the gift draw — see who you're giving to now",
        ),
        "wish": (
            "app_draw_changed",
            "The person you're giving to changed their wish list",
        ),
    }
    for i, (change, (kind, title)) in enumerate(expected.items()):
        await stack.bus.publish(
            AppDrawChanged(
                app_id="gift-draw",
                session_id=f"t{i}",
                to_user_id=a.user_id,
                change=change,
                gen=2 if change == "again" else 1,
            )
        )
        rows = [
            n
            for n in await stack.notif_repo.list(a.user_id, limit=10)
            if n.link_url == f"/apps/gift-draw/draw/t{i}"
        ]
        assert [(n.type, n.title) for n in rows] == [(kind, title)]
    assert notif_kind("app_draw_ready") is NotifKind.ABOUT_YOU
    assert notif_kind("app_draw_changed") is NotifKind.ABOUT_YOU
    # A new name is pushed (title only); a hand-over or wish list is not.
    assert len(push.calls) == 2
    await stack.bus.publish(
        AppDrawChanged(
            app_id="gift-draw", session_id="t9", to_user_id="nobody", change="ready"
        )
    )
    assert len(push.calls) == 2


async def test_a_blocked_delegation_tells_the_owner_only(stack):
    """D1 liveness (SF3): when a GFS the space is listed on can't take a new
    space key (or can't be reached to prove it), no admin gets the seed —
    the owner (only) is told why, so delegation never fails silently."""
    alice = await stack.provision_user("alice-db")
    bob = await stack.provision_user("bob-db")
    space_svc = SpaceService(
        stack.space_repo,
        SqliteSpacePostRepo(stack.db),
        SqliteUserRepo(stack.db),
        stack.bus,
        own_instance_id="iid",
    )
    space = await space_svc.create_space(owner_username="alice-db", name="Crew")
    await space_svc.add_member(space.id, actor_username="alice-db", user_id=bob.user_id)

    await stack.bus.publish(SpaceDelegationBlocked(space_id=space.id))

    owner_notes = [
        n
        for n in await stack.notif_repo.list(alice.user_id, limit=10)
        if n.type == "space_delegation_blocked"
    ]
    assert len(owner_notes) == 1
    assert "GFS" in owner_notes[0].title
    assert owner_notes[0].link_url == f"/spaces/{space.id}"
    assert not [
        n
        for n in await stack.notif_repo.list(bob.user_id, limit=10)
        if n.type == "space_delegation_blocked"
    ]


async def test_channel_activity_rings_one_contentless_feed_row(stack):
    """v_97 (owner F6): a GFS space's ring holding unfetched items is one
    "New activity in {space}" row at "Everything", about the space's feed,
    naming nothing else; catching up (``unread`` 0) says nothing."""
    _space_svc, space, u = await _mention_space(stack, "bob")
    await stack.bus.publish(SpaceChannelActivity(space_id=space.id, unread=0))
    assert await _links(stack, u["bob"], "space_activity") == []
    await stack.bus.publish(SpaceChannelActivity(space_id=space.id, unread=4))
    assert await _links(stack, u["bob"], "space_activity") == [f"/spaces/{space.id}"]
    (row,) = [
        n
        for n in await stack.notif_repo.list(u["bob"].user_id, limit=50)
        if n.type == "space_activity"
    ]
    assert row.title == f"New activity in {space.name}"
    await stack.bus.publish(SpaceChannelActivity(space_id="nope", unread=4))


async def test_channel_activity_respects_a_quieter_level(stack):
    _space_svc, space, u = await _mention_space(
        stack, "bob", levels={"bob": "mentions"}
    )
    await stack.bus.publish(SpaceChannelActivity(space_id=space.id, unread=4))
    assert await _links(stack, u["bob"], "space_activity") == []


# ─── GfsConnectionAsked: "Milo wants to join Garden, which needs a connection to gfs.example" ─


async def _gfs_asked_rows(stack, user_id: str):
    return [
        n
        for n in await stack.notif_repo.list(user_id, limit=20)
        if n.type == "space_gfs_asked"
    ]


async def test_asking_to_connect_is_one_row_per_admin_opening_the_connect_flow(
    stack,
):
    """Owner 2026-11-28 — "Ask an admin of your household": each admin gets
    one "Needs you" row about the space, naming who asked, the space and
    the GFS, opening the Connect flow aimed at that GFS; asking again joins
    the same row (silent while unread)."""
    anna = await stack.provision_user("anna", is_admin=True)
    milo = await stack.provision_user("milo")
    event = GfsConnectionAsked(
        space_id="sp-g",
        space_name="Garden",
        requested_by=milo.user_id,
        action="follow",
        gfs="gfs.example",
        gfs_url="https://gfs.example",
        recipients=(anna.user_id,),
    )
    await stack.bus.publish(event)
    await stack.bus.publish(event)
    [row] = await _gfs_asked_rows(stack, anna.user_id)
    assert row.title == (
        "milo wants to follow Garden, which needs a connection to gfs.example"
    )
    assert row.object_key == "space:sp-g"
    assert row.link_url == "/connections?connect_gfs=https%3A%2F%2Fgfs.example"
    assert await _gfs_asked_rows(stack, milo.user_id) == []


async def test_asking_to_connect_without_a_known_gfs_opens_connections(stack):
    anna = await stack.provision_user("anna", is_admin=True)
    milo = await stack.provision_user("milo")
    await stack.bus.publish(
        GfsConnectionAsked(
            space_id="sp-g",
            space_name="Garden",
            requested_by=milo.user_id,
            recipients=(anna.user_id,),
        )
    )
    [row] = await _gfs_asked_rows(stack, anna.user_id)
    assert row.title == "milo wants to join Garden, which needs a GFS connection"
    assert row.link_url == "/connections"
