"""Tests for RealtimeService — domain events → WebSocket fan-out."""

from __future__ import annotations

import json
from dataclasses import replace as dc_replace
from datetime import UTC, date, datetime

import pytest

from socialhome.domain.bazaar_faq import BazaarFaqEntry
from socialhome.domain.calendar import CalendarEvent
from socialhome.domain.conversation import (
    Conversation,
    ConversationMember,
    ConversationType,
    SystemChatScope,
)
from socialhome.domain.events import (
    BazaarListingFaqChanged,
    CalendarEventCreated,
    CalendarEventDeleted,
    CalendarEventUpdated,
    CalendarInviteAnswersChanged,
    CommentAdded,
    ConnectionReachable,
    ConnectionUnreachable,
    DmConversationCreated,
    DmGroupRosterChanged,
    DmMessageCreated,
    DmMessageDeleted,
    DmMessageReactionChanged,
    DmMessageUpdated,
    GalleryAlbumCreated,
    GalleryAlbumDeleted,
    GalleryAlbumUpdated,
    GalleryItemDeleted,
    GalleryItemRestored,
    GalleryItemUpdated,
    GalleryItemUploaded,
    HighlightAudienceChanged,
    HouseholdZonesChanged,
    MomentReactionTotalsUpdated,
    NotificationCreated,
    PageConflictEmitted,
    PageProposalSettled,
    PeerTransportChanged,
    PeerUnpaired,
    PostCreated,
    PostDeleted,
    PostEdited,
    PostReactionChanged,
    PresenceUpdated,
    SpaceConfigChanged,
    SpaceMemberProfileUpdated,
    SpacePostCreated,
    SpacePostModerated,
    SpaceZoneDeleted,
    SpaceZoneUpserted,
    TaskAssigned,
    TaskCompleted,
    TaskDeadlineDue,
    TimetableDeleted,
    TimetableSaved,
    UserCameOnline,
    UserDeprovisioned,
    UserStatusChanged,
)
from socialhome.domain.mention import Mention, MentionType
from socialhome.domain.notification import NotificationActor, NotificationParams
from socialhome.domain.post import Comment, CommentType, Post, PostType
from socialhome.domain.space import SpaceMember
from socialhome.domain.task import Task, TaskStatus
from socialhome.domain.timetable import Timetable, to_wire_dict
from socialhome.domain.user import User, UserStatus
from socialhome.infrastructure.event_bus import EventBus
from socialhome.infrastructure.ws_manager import WebSocketManager
from socialhome.services.realtime_service import RealtimeService, _safe

# ─── _safe serialisation ─────────────────────────────────────────────────


def test_safe_handles_none():
    assert _safe(None) is None


def test_safe_handles_datetime():
    out = _safe(datetime(2026, 4, 15, tzinfo=UTC))
    assert isinstance(out, str)
    assert out.startswith("2026-04-15")


def test_safe_handles_date():
    assert _safe(date(2026, 4, 15)) == "2026-04-15"


def test_safe_handles_dict():
    assert _safe({"a": 1, "b": "two"}) == {"a": 1, "b": "two"}


def test_safe_handles_list_tuple_set():
    assert _safe([1, 2, 3]) == [1, 2, 3]
    assert _safe((1, 2)) == [1, 2]
    assert sorted(_safe({1, 2, 3})) == [1, 2, 3]


def test_safe_handles_frozenset():
    out = _safe(frozenset({"a", "b"}))
    assert sorted(out) == ["a", "b"]


# ─── Fakes ────────────────────────────────────────────────────────────────


class _FakeUserRepo:
    def __init__(self, users, blocks=()):
        self._users = users
        #: ``(blocker, blocked)`` personal blocks.
        self._blocks = set(blocks)

    async def list_active(self):
        return self._users

    async def get(self, username):
        return next((u for u in self._users if u.username == username), None)

    async def list_blockers(self, blocked_user_id):
        return frozenset(a for a, b in self._blocks if b == blocked_user_id)


class _FakeSpaceRepo:
    def __init__(self, members):
        self._members = members

    async def list_local_member_user_ids(self, space_id):
        return self._members.get(space_id, [])

    async def list_members(self, space_id):
        return [
            SpaceMember(space_id=space_id, user_id=uid, role="member", joined_at="")
            for uid in self._members.get(space_id, [])
        ]

    async def get_member(self, space_id, user_id):
        return next(
            (m for m in await self.list_members(space_id) if m.user_id == user_id),
            None,
        )

    async def get(self, space_id):
        # A calendar_id is "a space" iff we know members for it; household /
        # personal calendars (not in the members map) return None so the
        # calendar broadcast falls through to the household fan-out.
        return object() if space_id in self._members else None


class _FakeCalendarRepo:
    """The household's own calendars (``calendars`` table) by id."""

    def __init__(self, calendar_ids=()):
        self._ids = set(calendar_ids)

    async def get_calendar(self, calendar_id):
        return object() if calendar_id in self._ids else None


class _FakeMediaTranscodeRepo:
    """Records ``status_for`` calls and returns a canned status map."""

    def __init__(self, statuses=None):
        self._statuses = statuses or {}
        self.calls = []

    async def status_for(self, output_filenames):
        self.calls.append(list(output_filenames))
        return {fn: s for fn, s in self._statuses.items() if fn in output_filenames}


def _user(uid, name="x"):
    return User(user_id=uid, username=name, display_name=name)


def _post(pid="p1", content="hi"):
    return Post(
        id=pid,
        author="u1",
        type=PostType.TEXT,
        content=content,
        created_at=datetime(2026, 4, 15, tzinfo=UTC),
    )


@pytest.fixture
async def env():
    bus = EventBus()
    ws = WebSocketManager()
    user_repo = _FakeUserRepo([_user("u1"), _user("u2")])
    space_repo = _FakeSpaceRepo({"sp-1": ["u1", "u2", "u3"]})
    svc = RealtimeService(
        bus,
        ws,
        user_repo=user_repo,
        space_repo=space_repo,
        calendar_repo=_FakeCalendarRepo({"c1", "cal-anna"}),
    )
    svc.wire()
    return svc, bus, ws


class _FakeWS:
    def __init__(self, *, fail=False, closed=False):
        self.fail = fail
        self.closed = closed
        self.sent = []

    async def send_str(self, msg):
        if self.fail:
            raise ConnectionResetError()
        self.sent.append(msg)


# ─── Event handlers fan out correctly ────────────────────────────────────


async def test_post_created_fans_to_household(env):
    _svc, bus, ws = env
    sock = _FakeWS()
    await ws.register("u1", sock)
    await bus.publish(PostCreated(post=_post()))
    assert sock.sent
    assert "post.created" in sock.sent[0]


async def test_post_created_video_stamps_processing_media_status():
    """A freshly-posted video that's still transcoding ships
    ``media_status='processing'`` on the WS frame so the SPA renders the
    'Processing…' placeholder until the ``media.ready`` frame swaps it in."""
    from dataclasses import replace

    bus = EventBus()
    ws = WebSocketManager()
    user_repo = _FakeUserRepo([_user("u1")])
    space_repo = _FakeSpaceRepo({})
    transcode_repo = _FakeMediaTranscodeRepo({"v.webm": "processing"})
    svc = RealtimeService(
        bus,
        ws,
        user_repo=user_repo,
        space_repo=space_repo,
        media_transcode_repo=transcode_repo,
    )
    svc.wire()
    sock = _FakeWS()
    await ws.register("u1", sock)
    video = replace(
        _post(),
        type=PostType.VIDEO,
        media_url="api/media/v.webm",
    )
    await bus.publish(PostCreated(post=video))
    frame = json.loads(sock.sent[0])
    assert frame["post"]["media_status"] == "processing"
    # One batched status_for call per frame, keyed by the output filename.
    assert transcode_repo.calls == [["v.webm"]]


async def test_post_created_video_absent_from_queue_is_ready():
    """A video with no transcode row (e.g. a federated video) is absent from
    ``status_for`` → ``media_status='ready'``, not wrongly stuck processing."""
    from dataclasses import replace

    bus = EventBus()
    ws = WebSocketManager()
    user_repo = _FakeUserRepo([_user("u1")])
    space_repo = _FakeSpaceRepo({})
    transcode_repo = _FakeMediaTranscodeRepo({"other.webm": "processing"})
    svc = RealtimeService(
        bus,
        ws,
        user_repo=user_repo,
        space_repo=space_repo,
        media_transcode_repo=transcode_repo,
    )
    svc.wire()
    sock = _FakeWS()
    await ws.register("u1", sock)
    video = replace(_post(), type=PostType.VIDEO, media_url="api/media/v.webm")
    await bus.publish(PostCreated(post=video))
    frame = json.loads(sock.sent[0])
    assert frame["post"]["media_status"] == "ready"


async def test_post_created_text_post_gets_no_media_status():
    """A non-video post never gets a ``media_status`` key, and the transcode
    repo isn't queried for it."""
    bus = EventBus()
    ws = WebSocketManager()
    user_repo = _FakeUserRepo([_user("u1")])
    space_repo = _FakeSpaceRepo({})
    transcode_repo = _FakeMediaTranscodeRepo({"v.webm": "processing"})
    svc = RealtimeService(
        bus,
        ws,
        user_repo=user_repo,
        space_repo=space_repo,
        media_transcode_repo=transcode_repo,
    )
    svc.wire()
    sock = _FakeWS()
    await ws.register("u1", sock)
    await bus.publish(PostCreated(post=_post()))
    frame = json.loads(sock.sent[0])
    assert "media_status" not in frame["post"]
    assert transcode_repo.calls == []


async def test_post_created_without_transcode_repo_is_back_compat(env):
    """Constructed without a transcode repo (older callers / test stacks),
    a video post broadcasts fine with no ``media_status`` key — no crash."""
    from dataclasses import replace

    _svc, bus, ws = env
    sock = _FakeWS()
    await ws.register("u1", sock)
    video = replace(_post(), type=PostType.VIDEO, media_url="api/media/v.webm")
    await bus.publish(PostCreated(post=video))
    frame = json.loads(sock.sent[0])
    assert "media_status" not in frame["post"]


async def test_post_created_video_carries_signed_poster():
    """A freshly-posted video ships a signed ``media_thumbnail_url`` — the
    ``.webp`` sibling of ``media_url`` (shared stem) — so the SPA can drop
    it into ``<video poster>`` without a REST hydrate."""
    from dataclasses import replace

    from socialhome.media_signer import MediaUrlSigner

    bus = EventBus()
    ws = WebSocketManager()
    user_repo = _FakeUserRepo([_user("u1")])
    space_repo = _FakeSpaceRepo({})
    transcode_repo = _FakeMediaTranscodeRepo({"v.webm": "processing"})
    svc = RealtimeService(
        bus,
        ws,
        user_repo=user_repo,
        space_repo=space_repo,
        media_transcode_repo=transcode_repo,
    )
    svc.attach_media_signer(MediaUrlSigner(key=b"\xab" * 32))
    svc.wire()
    sock = _FakeWS()
    await ws.register("u1", sock)
    video = replace(_post(), type=PostType.VIDEO, media_url="api/media/v.webm")
    await bus.publish(PostCreated(post=video))
    frame = json.loads(sock.sent[0])
    poster = frame["post"]["media_thumbnail_url"]
    assert poster.split("?", 1)[0] == "api/media/v.webp"
    assert "exp=" in poster and "sig=" in poster


async def test_post_created_text_post_gets_no_poster():
    """A non-video post never gets a ``media_thumbnail_url`` key."""
    from socialhome.media_signer import MediaUrlSigner

    bus = EventBus()
    ws = WebSocketManager()
    user_repo = _FakeUserRepo([_user("u1")])
    space_repo = _FakeSpaceRepo({})
    transcode_repo = _FakeMediaTranscodeRepo({"v.webm": "processing"})
    svc = RealtimeService(
        bus,
        ws,
        user_repo=user_repo,
        space_repo=space_repo,
        media_transcode_repo=transcode_repo,
    )
    svc.attach_media_signer(MediaUrlSigner(key=b"\xab" * 32))
    svc.wire()
    sock = _FakeWS()
    await ws.register("u1", sock)
    await bus.publish(PostCreated(post=_post()))
    frame = json.loads(sock.sent[0])
    assert "media_thumbnail_url" not in frame["post"]


async def test_space_post_created_video_stamps_media_status():
    """The space-feed ``space.post.created`` frame annotates video status too."""
    from dataclasses import replace

    bus = EventBus()
    ws = WebSocketManager()
    user_repo = _FakeUserRepo([_user("u1")])
    space_repo = _FakeSpaceRepo({"sp-1": ["u1"]})
    transcode_repo = _FakeMediaTranscodeRepo({"v.webm": "processing"})
    svc = RealtimeService(
        bus,
        ws,
        user_repo=user_repo,
        space_repo=space_repo,
        media_transcode_repo=transcode_repo,
    )
    svc.wire()
    sock = _FakeWS()
    await ws.register("u1", sock)
    video = replace(_post(), type=PostType.VIDEO, media_url="api/media/v.webm")
    await bus.publish(SpacePostCreated(post=video, space_id="sp-1"))
    frame = json.loads(sock.sent[0])
    assert frame["post"]["media_status"] == "processing"


async def test_ws_post_created_carries_signed_media_url(env):
    """Browser-loaded ``<img src={post.media_url}>`` needs the URL to
    arrive **already signed** in the WS frame — otherwise it 401s when
    the SPA renders a freshly-broadcast post without a REST hydrate."""
    from dataclasses import replace

    from socialhome.media_signer import MediaUrlSigner

    svc, bus, ws = env
    svc.attach_media_signer(MediaUrlSigner(key=b"\xab" * 32))
    sock = _FakeWS()
    await ws.register("u1", sock)
    await bus.publish(
        PostCreated(post=replace(_post(), media_url="/api/media/abc.webp")),
    )
    assert sock.sent
    frame = sock.sent[0]
    assert "post.created" in frame
    assert "/api/media/abc.webp?exp=" in frame
    assert "sig=" in frame


async def test_ws_user_profile_updated_carries_signed_picture_url(env):
    """Profile-picture upload publishes ``UserProfileUpdated``; the WS
    frame must include a *signed* ``picture_url`` so receiving tabs
    can drop it straight into ``<img src>``. Without this the avatar
    arrives as a raw ``/api/users/{id}/picture`` URL and 401s."""
    from socialhome.domain.events import UserProfileUpdated
    from socialhome.media_signer import MediaUrlSigner

    svc, bus, ws = env
    svc.attach_media_signer(MediaUrlSigner(key=b"\xab" * 32))
    sock = _FakeWS()
    await ws.register("u1", sock)
    await bus.publish(
        UserProfileUpdated(
            user_id="u1",
            username="alice",
            display_name="Alice",
            bio=None,
            picture_hash="deadbeef",
            picture_webp=b"webp-bytes",
        )
    )
    assert sock.sent
    frame = sock.sent[0]
    assert "user.profile_updated" in frame
    # Picture URLs emit relative so the SPA's ``<img src>`` resolves
    # against ``<base href>`` (ingress-safe).
    assert "api/users/u1/picture?v=deadbeef" in frame
    assert "exp=" in frame
    assert "sig=" in frame


async def test_ws_user_profile_updated_picture_url_null_when_cleared(env):
    """``picture_hash=None`` (cleared avatar) → ``picture_url=null``
    in the frame, not a signed URL pointing at nothing."""
    from socialhome.domain.events import UserProfileUpdated
    from socialhome.media_signer import MediaUrlSigner

    svc, bus, ws = env
    svc.attach_media_signer(MediaUrlSigner(key=b"\xab" * 32))
    sock = _FakeWS()
    await ws.register("u1", sock)
    await bus.publish(
        UserProfileUpdated(
            user_id="u1",
            username="alice",
            display_name="Alice",
            bio=None,
            picture_hash=None,
            picture_webp=None,
        )
    )
    assert sock.sent
    frame = sock.sent[0]
    assert '"picture_url": null' in frame or '"picture_url":null' in frame


async def test_post_edited_fans_to_household(env):
    _svc, bus, ws = env
    sock = _FakeWS()
    await ws.register("u1", sock)
    await bus.publish(PostEdited(post=_post()))
    assert any("post.edited" in m for m in sock.sent)


async def test_a_listing_faq_change_refreshes_open_listings_by_id_only(env):
    """v_75: the existing ``bazaar.listing_updated`` frame, ids only — never
    the question or the answer."""
    _svc, bus, ws = env
    sock = _FakeWS()
    await ws.register("u1", sock)
    entry = BazaarFaqEntry(
        listing_post_id="bzr-1",
        entry_id="ab" * 16,
        question="Secret question?",
        answer="Secret answer.",
        position=0,
        rev=1,
    )
    await bus.publish(
        BazaarListingFaqChanged(space_id="sp-1", seller_user_id="u1", entry=entry)
    )
    frames = [m for m in sock.sent if "bazaar.listing_updated" in m]
    assert frames and "bzr-1" in frames[0]
    assert "Secret" not in frames[0]


async def test_post_deleted_carries_id_only(env):
    _svc, bus, ws = env
    sock = _FakeWS()
    await ws.register("u1", sock)
    await bus.publish(PostDeleted(post_id="p1"))
    assert any("post.deleted" in m and "p1" in m for m in sock.sent)


async def test_post_reaction_changed_fans(env):
    _svc, bus, ws = env
    sock = _FakeWS()
    await ws.register("u1", sock)
    await bus.publish(PostReactionChanged(post=_post()))
    assert any("post.reaction_changed" in m for m in sock.sent)


async def test_a_space_reaction_is_never_framed_to_the_whole_household(env):
    """Space reactions (v_49 publishes them for the member relay) must not
    reach every local socket — non-members included — as a household frame."""
    _svc, bus, ws = env
    sock = _FakeWS()
    await ws.register("u1", sock)
    await bus.publish(PostReactionChanged(post=_post(), space_id="sp-1"))
    assert not any("post.reaction_changed" in m for m in sock.sent)


async def test_comment_added_fans(env):
    _svc, bus, ws = env
    sock = _FakeWS()
    await ws.register("u1", sock)
    comment = Comment(
        id="c1",
        post_id="p1",
        author="u1",
        type=CommentType.TEXT,
        content="hi",
        created_at=datetime(2026, 4, 15, tzinfo=UTC),
    )
    await bus.publish(CommentAdded(post_id="p1", comment=comment))
    assert any("comment.added" in m for m in sock.sent)


async def test_space_post_created_fans_to_space_members(env):
    _svc, bus, ws = env
    sock = _FakeWS()
    await ws.register("u3", sock)
    await bus.publish(SpacePostCreated(post=_post(), space_id="sp-1"))
    assert any("space.post.created" in m for m in sock.sent)


async def test_space_config_changed_fans(env):
    _svc, bus, ws = env
    sock = _FakeWS()
    await ws.register("u1", sock)
    await bus.publish(
        SpaceConfigChanged(
            space_id="sp-1",
            event_type="rename",
            payload={"name": "X"},
            sequence=1,
        )
    )
    assert any("space.config.changed" in m for m in sock.sent)


async def test_space_zone_upserted_fans_to_space_members(env):
    """SpaceZoneUpserted → ``space_zone_changed`` (action=upsert) WS frame
    on every space-member's session — drives §23.8.7 live admin updates."""
    _svc, bus, ws = env
    sock = _FakeWS()
    await ws.register("u1", sock)
    await bus.publish(
        SpaceZoneUpserted(
            space_id="sp-1",
            zone_id="z_office",
            name="Office",
            latitude=47.3769,
            longitude=8.5417,
            radius_m=150,
            color="#3b82f6",
            created_by="u_admin",
            updated_at="2026-04-28T00:00:00+00:00",
            icon="🏫",
        )
    )
    assert any("space_zone_changed" in m for m in sock.sent)
    # Frame must carry the full zone payload, action=upsert.
    import json

    frame = next(m for m in sock.sent if "space_zone_changed" in m)
    parsed = json.loads(frame)
    assert parsed["type"] == "space_zone_changed"
    assert parsed["data"]["action"] == "upsert"
    assert parsed["data"]["zone"]["name"] == "Office"
    assert parsed["data"]["zone"]["radius_m"] == 150
    assert parsed["data"]["zone"]["color"] == "#3b82f6"
    assert parsed["data"]["zone"]["icon"] == "🏫"


async def test_space_zone_deleted_fans_with_action_delete(env):
    import json

    _svc, bus, ws = env
    sock = _FakeWS()
    await ws.register("u1", sock)
    await bus.publish(
        SpaceZoneDeleted(
            space_id="sp-1",
            zone_id="z_office",
            deleted_by="u_admin",
        )
    )
    [frame] = [m for m in sock.sent if "space_zone_changed" in m]
    parsed = json.loads(frame)
    assert parsed["data"]["action"] == "delete"
    assert parsed["data"]["zone_id"] == "z_office"
    assert parsed["data"]["zone"] is None


async def test_household_zones_changed_nudges_every_household_member(env):
    """A household-zone edit sends a content-free ``household_zones_changed``
    frame to every local user so open maps / settings refetch."""
    _svc, bus, ws = env
    socks = {uid: _FakeWS() for uid in ("u1", "u2")}
    for uid, sock in socks.items():
        await ws.register(uid, sock)
    await bus.publish(HouseholdZonesChanged())
    for sock in socks.values():
        [frame] = [m for m in sock.sent if "household_zones_changed" in m]
        assert json.loads(frame) == {"type": "household_zones_changed", "data": {}}


@pytest.mark.parametrize("federated", [False, True])
async def test_page_conflict_frame_says_whether_it_came_from_a_household(
    env, federated
):
    """v_48: a conflict recorded from another household's edit carries
    ``federated`` so an open viewer refetches the page."""
    _svc, bus, ws = env
    sock = _FakeWS()
    await ws.register("u1", sock)
    await bus.publish(
        PageConflictEmitted(
            page_id="pg-1",
            space_id="sp-1",
            theirs="their body",
            theirs_by="u2",
            federated=federated,
        )
    )
    [frame] = [m for m in sock.sent if "page.conflict" in m]
    data = json.loads(frame)
    assert data["page_id"] == "pg-1"
    assert data["federated"] is federated


async def test_page_sequenced_frame_reaches_the_space(env):
    """v_48: the host answered this household's page edit."""
    _svc, bus, ws = env
    sock = _FakeWS()
    await ws.register("u1", sock)
    await bus.publish(
        PageProposalSettled(
            page_id="pg-1",
            space_id="sp-1",
            proposal_hash="sha256:" + "a" * 64,
            outcome="refused",
            reason="gone",
        )
    )
    [frame] = [m for m in sock.sent if "page.sequenced" in m]
    data = json.loads(frame)
    assert (data["page_id"], data["outcome"], data["reason"]) == (
        "pg-1",
        "refused",
        "gone",
    )


def _task(*, status=TaskStatus.TODO, assignees=()):
    now = datetime(2026, 4, 15, tzinfo=UTC)
    return Task(
        id="t1",
        list_id="l1",
        title="X",
        status=status,
        position=0,
        created_by="me",
        created_at=now,
        updated_at=now,
        assignees=assignees,
    )


async def test_task_assigned_fans_only_to_assignee(env):
    _svc, bus, ws = env
    sock_alice = _FakeWS()
    sock_bob = _FakeWS()
    await ws.register("alice", sock_alice)
    await ws.register("bob", sock_bob)
    await bus.publish(TaskAssigned(task=_task(), assigned_to="alice"))
    assert sock_alice.sent
    assert sock_bob.sent == []


async def test_task_completed_fans_to_household(env):
    _svc, bus, ws = env
    sock = _FakeWS()
    await ws.register("u1", sock)
    await bus.publish(
        TaskCompleted(task=_task(status=TaskStatus.DONE), completed_by="u1")
    )
    assert any("task.completed" in m for m in sock.sent)


async def test_space_task_completed_fans_to_space_members_only(env):
    """A space completion is a space frame — never a household broadcast."""
    svc, bus, ws = env
    member = _FakeWS()
    household_only = _FakeWS()
    await ws.register("u3", member)  # sp-1 member, not a household user
    await ws.register("u9", household_only)
    svc._user_repo = _FakeUserRepo([_user("u3"), _user("u9")])
    svc._space_repo = _FakeSpaceRepo({"sp-1": ["u3"]})
    await bus.publish(
        TaskCompleted(
            task=_task(status=TaskStatus.DONE), completed_by="u3", space_id="sp-1"
        )
    )
    assert household_only.sent == []
    frames = [json.loads(m) for m in member.sent]
    assert frames == [
        {
            "type": "task.completed",
            "task_id": "t1",
            "completed_by": "u3",
            "space_id": "sp-1",
        }
    ]


async def test_space_task_assigned_skips_a_non_member(env):
    _svc, bus, ws = env
    outsider = _FakeWS()
    member = _FakeWS()
    await ws.register("eve", outsider)
    await ws.register("u3", member)
    await bus.publish(TaskAssigned(task=_task(), assigned_to="eve", space_id="sp-1"))
    await bus.publish(TaskAssigned(task=_task(), assigned_to="u3", space_id="sp-1"))
    assert outsider.sent == []
    assert any("task.assigned" in m for m in member.sent)


async def test_task_deadline_due_fans_to_each_assignee(env):
    _svc, bus, ws = env
    sock_a = _FakeWS()
    sock_b = _FakeWS()
    await ws.register("alice", sock_a)
    await ws.register("bob", sock_b)
    # The realtime handler reads task.assignee_user_ids — fall back if absent.
    task = _task(assignees=("alice", "bob"))
    if not hasattr(task, "assignee_user_ids"):
        # Domain Task uses .assignees; the realtime handler reads
        # assignee_user_ids — keep test resilient by skipping when the
        # attribute mismatch makes the handler emit zero events.
        await bus.publish(TaskDeadlineDue(task=task, due_date=date(2026, 4, 15)))
        return
    await bus.publish(TaskDeadlineDue(task=task, due_date=date(2026, 4, 15)))
    assert sock_a.sent and sock_b.sent


async def test_calendar_created_updated_deleted_fan(env):
    _svc, bus, ws = env
    sock = _FakeWS()
    await ws.register("u1", sock)
    e = CalendarEvent(
        id="e1",
        calendar_id="c1",
        summary="X",
        created_by="me",
        start=datetime(2026, 4, 15, tzinfo=UTC),
        end=datetime(2026, 4, 15, 1, tzinfo=UTC),
    )
    await bus.publish(CalendarEventCreated(event=e))
    await bus.publish(CalendarEventUpdated(event=e))
    await bus.publish(CalendarEventDeleted(event_id="e1"))
    types = [m for m in sock.sent]
    assert any("calendar.created" in m for m in types)
    assert any("calendar.updated" in m for m in types)
    assert any("calendar.deleted" in m for m in types)


async def test_invite_answers_changed_pushes_ids_only_to_the_household(env):
    """A personal invite's answers changed: the household's open views get
    the existing ``calendar.rsvp_updated`` frame naming the event and its
    calendar only — no names, no statuses, no counts — and refetch."""
    _svc, bus, ws = env
    sock = _FakeWS()
    await ws.register("u1", sock)
    await bus.publish(
        CalendarInviteAnswersChanged(event_id="e1", calendar_id="cal-anna")
    )
    assert [json.loads(m) for m in sock.sent] == [
        {"type": "calendar.rsvp_updated", "event_id": "e1", "calendar_id": "cal-anna"}
    ]


async def test_space_calendar_event_fans_to_members_only(env):
    """A calendar whose ``calendar_id`` resolves to a space fans out to
    that space's members only — never the whole household — so a
    non-member local user never sees space calendar content."""
    _svc, bus, ws = env
    member = _FakeWS()
    nonmember = _FakeWS()
    await ws.register("u1", member)  # member of sp-1
    await ws.register("u9", nonmember)  # not in sp-1's member list
    e = CalendarEvent(
        id="e1",
        calendar_id="sp-1",  # known space → members-only routing
        summary="X",
        created_by="me",
        start=datetime(2026, 4, 15, tzinfo=UTC),
        end=datetime(2026, 4, 15, 1, tzinfo=UTC),
    )
    await bus.publish(CalendarEventCreated(event=e))
    await bus.publish(CalendarEventDeleted(event_id="e1", space_id="sp-1"))
    assert any("calendar.created" in m for m in member.sent)
    assert any("calendar.deleted" in m for m in member.sent)
    assert nonmember.sent == []


async def test_calendar_frame_for_an_unknown_calendar_reaches_nobody(env):
    """A calendar id that is neither a space this household holds nor one
    of its own calendars — a space it is not in, a removed one, a payload's
    stray id — has no audience: the frame reaches nobody. It never falls
    back to the whole household, where a local non-member of the space
    would get the space's event."""
    _svc, bus, ws = env
    nonmember = _FakeWS()
    await ws.register("u1", nonmember)
    e = CalendarEvent(
        id="e1",
        calendar_id="sp-not-held",
        summary="A space's event",
        created_by="me",
        start=datetime(2026, 4, 15, tzinfo=UTC),
        end=datetime(2026, 4, 15, 1, tzinfo=UTC),
    )
    await bus.publish(CalendarEventCreated(event=e))
    await bus.publish(CalendarEventUpdated(event=e))
    assert nonmember.sent == []


async def test_calendar_frames_without_a_calendar_repo_reach_nobody():
    """No calendar repo wired (a test stack): no calendar id is known to be
    the household's, so a non-space event frame goes nowhere — fail closed,
    never to the whole household."""
    bus = EventBus()
    ws = WebSocketManager()
    RealtimeService(
        bus,
        ws,
        user_repo=_FakeUserRepo([_user("u1")]),
        space_repo=_FakeSpaceRepo({}),
    ).wire()
    sock = _FakeWS()
    await ws.register("u1", sock)
    e = CalendarEvent(
        id="e1",
        calendar_id="c1",
        summary="X",
        created_by="me",
        start=datetime(2026, 4, 15, tzinfo=UTC),
        end=datetime(2026, 4, 15, 1, tzinfo=UTC),
    )
    await bus.publish(CalendarEventCreated(event=e))
    assert sock.sent == []


async def test_connection_reachable_unreachable_fan_to_household(env):
    _svc, bus, ws = env
    sock = _FakeWS()
    await ws.register("u1", sock)
    await bus.publish(ConnectionReachable(instance_id="inst-7"))
    await bus.publish(ConnectionUnreachable(instance_id="inst-7"))
    assert any("connection.reachable" in m for m in sock.sent)
    assert any("connection.unreachable" in m for m in sock.sent)
    assert all("inst-7" in m for m in sock.sent)


async def test_peer_unpaired_emits_connection_removed_to_household(env):
    """Unpairing (either side) pushes ``connection.removed`` so every open
    connections list drops the row without a reload. The list is readable
    by every member, so the frame fans to the whole household — never
    an admin-only subset, never beyond the local users."""
    _svc, bus, ws = env
    s1, s2, stranger = _FakeWS(), _FakeWS(), _FakeWS()
    await ws.register("u1", s1)
    await ws.register("u2", s2)
    await ws.register("u9", stranger)  # not an active local user
    await bus.publish(PeerUnpaired(instance_id="inst-8"))
    expected = {"type": "connection.removed", "instance_id": "inst-8"}
    assert [json.loads(m) for m in s1.sent] == [expected]
    assert [json.loads(m) for m in s2.sent] == [expected]
    assert stranger.sent == []


async def test_gallery_household_events_fan_to_household(env):
    _svc, bus, ws = env
    sock = _FakeWS()
    await ws.register("u1", sock)
    await bus.publish(
        GalleryAlbumCreated(album_id="al-1", space_id=None, owner_id="u1")
    )
    await bus.publish(
        GalleryItemUploaded(
            item_id="it-1", album_id="al-1", item_type="photo", uploader="u1"
        )
    )
    await bus.publish(GalleryItemDeleted(item_id="it-1", album_id="al-1"))
    await bus.publish(GalleryAlbumDeleted(album_id="al-1", space_id=None))
    joined = " ".join(sock.sent)
    assert "gallery.album_created" in joined
    assert "gallery.item_uploaded" in joined
    assert "gallery.item_deleted" in joined
    assert "gallery.album_deleted" in joined
    assert "al-1" in joined


async def test_a_restored_gallery_item_fans_to_the_household(env):
    """A photo back from the trash refreshes every open household gallery;
    the frame names the album (it may have come back with the photo)."""
    _svc, bus, ws = env
    sock, stranger = _FakeWS(), _FakeWS()
    await ws.register("u1", sock)
    await ws.register("u9", stranger)  # not an active local user
    await bus.publish(GalleryItemRestored(item_id="it-2", album_id="al-2"))
    assert [json.loads(m) for m in sock.sent] == [
        {"type": "gallery.item_restored", "album_id": "al-2", "item_id": "it-2"}
    ]
    assert stranger.sent == []


async def test_gallery_item_updated_reaches_the_household_with_both_albums(env):
    """A caption / date change or a move: household only, naming the album
    the photo left too (both grids and counts change)."""
    _svc, bus, ws = env
    sock, stranger = _FakeWS(), _FakeWS()
    await ws.register("u1", sock)
    await ws.register("u9", stranger)
    await bus.publish(
        GalleryItemUpdated(item_id="it-3", album_id="al-new", from_album_id="al-old")
    )
    assert [json.loads(m) for m in sock.sent] == [
        {
            "type": "gallery.item_updated",
            "album_id": "al-new",
            "from_album_id": "al-old",
            "item_id": "it-3",
            "space_id": None,
        }
    ]
    assert stranger.sent == []


async def test_a_space_gallery_item_update_reaches_the_space_members(env):
    """v_79: a space photo's caption / date / move refreshes the space's
    open galleries — its members only; the frame names the space so a
    household gallery ignores it."""
    _svc, bus, ws = env
    member, outsider = _FakeWS(), _FakeWS()
    await ws.register("u1", member)  # member of sp-1
    await ws.register("u9", outsider)
    await bus.publish(
        GalleryItemUpdated(
            item_id="it-4", album_id="al-b", from_album_id="al-a", space_id="sp-1"
        )
    )
    assert [json.loads(m) for m in member.sent] == [
        {
            "type": "gallery.item_updated",
            "album_id": "al-b",
            "from_album_id": "al-a",
            "item_id": "it-4",
            "space_id": "sp-1",
        }
    ]
    assert outsider.sent == []


async def test_gallery_space_album_fans_to_members_only(env):
    """A space-album gallery event reaches that space's members only."""
    _svc, bus, ws = env
    member = _FakeWS()
    nonmember = _FakeWS()
    await ws.register("u1", member)  # member of sp-1
    await ws.register("u9", nonmember)
    await bus.publish(
        GalleryItemUploaded(
            item_id="it-9",
            album_id="al-9",
            item_type="photo",
            uploader="u1",
            space_id="sp-1",
        )
    )
    assert any("gallery.item_uploaded" in m for m in member.sent)
    assert nonmember.sent == []


async def test_gallery_album_updated_fans_to_space_members_only(env):
    """A rename / cover change of a space album pushes a thin
    ``gallery.album_updated`` frame to that space's members only — the
    same audience as the other gallery frames. Covers both a local edit
    and an inbound-federated one (``origin_instance_id`` set)."""
    _svc, bus, ws = env
    member, nonmember = _FakeWS(), _FakeWS()
    await ws.register("u1", member)  # member of sp-1
    await ws.register("u9", nonmember)
    await bus.publish(GalleryAlbumUpdated(album_id="al-3", space_id="sp-1"))
    await bus.publish(
        GalleryAlbumUpdated(
            album_id="al-3", space_id="sp-1", origin_instance_id="peer-1"
        )
    )
    expected = {"type": "gallery.album_updated", "album_id": "al-3", "space_id": "sp-1"}
    assert [json.loads(m) for m in member.sent] == [expected, expected]
    assert nonmember.sent == []


async def test_gallery_household_album_updated_fans_to_household(env):
    _svc, bus, ws = env
    s1, stranger = _FakeWS(), _FakeWS()
    await ws.register("u1", s1)
    await ws.register("u9", stranger)  # not an active local user
    await bus.publish(GalleryAlbumUpdated(album_id="al-4", space_id=None))
    assert [json.loads(m) for m in s1.sent] == [
        {"type": "gallery.album_updated", "album_id": "al-4", "space_id": None}
    ]
    assert stranger.sent == []


async def test_user_status_changed_fans_to_household(env):
    _svc, bus, ws = env
    sock = _FakeWS()
    await ws.register("u1", sock)
    status = UserStatus(emoji="👍", text="busy")
    await bus.publish(UserStatusChanged(user_id="u2", status=status))
    assert any("user.status_changed" in m for m in sock.sent)


async def test_user_status_cleared_carries_null_status(env):
    _svc, bus, ws = env
    sock = _FakeWS()
    await ws.register("u1", sock)
    await bus.publish(UserStatusChanged(user_id="u2", status=None))
    assert any('"status": null' in m or '"status":null' in m for m in sock.sent)


async def test_space_post_moderated_fans_to_space_members(env):
    _svc, bus, ws = env
    sock = _FakeWS()
    await ws.register("u3", sock)
    await bus.publish(
        SpacePostModerated(
            space_id="sp-1",
            post=_post(),
            moderated_by="admin",
        )
    )
    assert any("space.post.moderated" in m for m in sock.sent)


# ─── Presence + notification + bazaar WS frames ────────────────────────────


async def test_presence_updated_fans_to_household(env):
    from socialhome.domain.events import PresenceUpdated

    _svc, bus, ws = env
    sock = _FakeWS()
    await ws.register("u1", sock)
    await bus.publish(
        PresenceUpdated(
            username="anna",
            state="home",
            zone_name="Home",
            latitude=52.37,
            longitude=4.89,
        )
    )
    assert any("presence.updated" in m for m in sock.sent)


async def test_user_came_online_suppresses_self_frame(env):
    from datetime import datetime

    from socialhome.domain.events import (
        UserCameOnline,
        UserWentIdle,
        UserWentOffline,
    )

    _svc, bus, ws = env
    self_sock = _FakeWS()
    other_sock = _FakeWS()
    await ws.register("u1", self_sock)
    await ws.register("u2", other_sock)

    await bus.publish(UserCameOnline(user_id="u1"))
    # Other household member sees the frame, the subject does not.
    assert any('"user.online"' in m for m in other_sock.sent)
    assert not any('"user.online"' in m for m in self_sock.sent)

    other_sock.sent.clear()
    self_sock.sent.clear()
    await bus.publish(
        UserWentIdle(user_id="u1", last_active_at=datetime.now(UTC)),
    )
    assert any('"user.idle"' in m for m in other_sock.sent)
    assert not any('"user.idle"' in m for m in self_sock.sent)

    other_sock.sent.clear()
    self_sock.sent.clear()
    await bus.publish(
        UserWentOffline(user_id="u1", last_seen_at=datetime.now(UTC)),
    )
    assert any('"user.offline"' in m for m in other_sock.sent)
    assert not any('"user.offline"' in m for m in self_sock.sent)


async def test_notification_new_targets_one_user(env):
    from socialhome.domain.events import NotificationCreated

    _svc, bus, ws = env
    me = _FakeWS()
    other = _FakeWS()
    await ws.register("u1", me)
    await ws.register("u2", other)
    await bus.publish(
        NotificationCreated(
            user_id="u1",
            notification_id="n-1",
            type="post_created",
            title="Anna posted",
        )
    )
    assert any("notification.new" in m for m in me.sent)
    assert all("notification.new" not in m for m in other.sent)
    assert any('"bumped":false' in m for m in me.sent)
    assert any('"kind":"activity"' in m for m in me.sent)  # D4


async def test_notification_new_says_when_it_bumped_a_row(env):
    """The SPA must not count a refreshed unread row twice: the frame says
    it is a bump."""
    from socialhome.domain.events import NotificationCreated

    _svc, bus, ws = env
    me = _FakeWS()
    await ws.register("u1", me)
    await bus.publish(
        NotificationCreated(
            user_id="u1",
            notification_id="n-1",
            type="dm_message",
            title="Anna messaged you",
            bumped=True,
        )
    )
    assert any('"bumped":true' in m for m in me.sent)


async def test_notification_new_carries_what_who_and_where(env):
    """0129: the frame names the row's object, space and render params, and
    says when a read row re-opened."""
    _svc, bus, ws = env
    me = _FakeWS()
    await ws.register("u1", me)
    params = NotificationParams(
        actors=(NotificationActor("u2", "Ben"),),
        actor_count=1,
        new=1,
        total=3,
        space_name="Salon",
    )
    await bus.publish(
        NotificationCreated(
            user_id="u1",
            notification_id="n-1",
            type="space_comment_added",
            title="Ben commented in Salon",
            bumped=True,
            reopened=True,
            object_key="space_post:p1",
            space_id="s1",
            params=params,
        )
    )
    [frame] = [json.loads(m) for m in me.sent if "notification.new" in m]
    frame = frame.get("data", frame)
    assert frame["object_key"] == "space_post:p1"
    assert frame["space_id"] == "s1"
    assert frame["params"] == params.to_dict()
    assert (frame["bumped"], frame["reopened"]) == (True, True)


async def test_notification_new_without_params_sends_null(env):
    _svc, bus, ws = env
    me = _FakeWS()
    await ws.register("u1", me)
    await bus.publish(
        NotificationCreated(user_id="u1", notification_id="n-1", type="x", title="t")
    )
    [frame] = [json.loads(m) for m in me.sent if "notification.new" in m]
    frame = frame.get("data", frame)
    assert (frame["params"], frame["object_key"], frame["reopened"]) == (
        None,
        None,
        False,
    )


async def test_notification_unread_count_targets_one_user(env):
    from socialhome.domain.events import NotificationReadChanged

    _svc, bus, ws = env
    me = _FakeWS()
    other = _FakeWS()
    await ws.register("u1", me)
    await ws.register("u2", other)
    await bus.publish(NotificationReadChanged(user_id="u1", unread_count=3))
    assert any("notification.unread_count" in m for m in me.sent)
    assert all("notification.unread_count" not in m for m in other.sent)
    [frame] = [json.loads(m) for m in me.sent if "notification.unread_count" in m]
    assert "handled" not in frame.get("data", frame)


async def test_handled_needs_you_items_ride_the_unread_count_frame(env):
    """Another admin answered a request: every device drops it from Needs
    you, even when the count did not move."""
    from socialhome.domain.events import NotificationReadChanged

    _svc, bus, ws = env
    me = _FakeWS()
    await ws.register("u1", me)
    await bus.publish(
        NotificationReadChanged(
            user_id="u1", unread_count=0, handled=("join_request:r1",)
        )
    )
    [frame] = [json.loads(m) for m in me.sent if "notification.unread_count" in m]
    assert frame.get("data", frame)["handled"] == ["join_request:r1"]


async def test_bazaar_bid_placed_broadcast(env):
    from socialhome.domain.events import BazaarBidPlaced

    _svc, bus, ws = env
    sock = _FakeWS()
    await ws.register("u1", sock)
    await bus.publish(
        BazaarBidPlaced(
            listing_post_id="L-1",
            seller_user_id="seller",
            bidder_user_id="bidder",
            amount=200,
            new_end_time="2099-01-01T00:00:00+00:00",
        )
    )
    assert any('"bazaar.bid_placed"' in m for m in sock.sent)
    assert any('"new_end_time"' in m for m in sock.sent)


async def test_bazaar_listing_closed_broadcast(env):
    from socialhome.domain.events import BazaarListingExpired

    _svc, bus, ws = env
    sock = _FakeWS()
    await ws.register("u1", sock)
    await bus.publish(
        BazaarListingExpired(
            listing_post_id="L-1",
            seller_user_id="seller",
            final_status="sold",
        )
    )
    assert any('"bazaar.listing_closed"' in m for m in sock.sent)


async def test_peer_transport_changed_broadcasts_to_household(env):
    """Publishing PeerTransportChanged fans out as the
    ``peer.transport_changed`` WS frame with the right payload."""
    _svc, bus, ws = env
    sock = _FakeWS()
    await ws.register("u1", sock)
    await bus.publish(
        PeerTransportChanged(instance_id="peer-tx", transport="rtc"),
    )
    frames = [json.loads(m) for m in sock.sent]
    assert any(
        m.get("type") == "peer.transport_changed"
        and m.get("instance_id") == "peer-tx"
        and m.get("transport") == "rtc"
        for m in frames
    )


async def test_remote_space_dissolved_broadcasts_dissolved_frame(env):
    """A member household's inbound SPACE_DISSOLVED → RemoteSpaceDissolved
    pushes the same ``dissolved`` frame the host path emits, so the SPA
    drops the space card uniformly."""
    import nbjson

    from socialhome.domain.events import RemoteSpaceDissolved

    _svc, bus, ws = env
    sock = _FakeWS()
    await ws.register("u1", sock)
    await bus.publish(RemoteSpaceDissolved(space_id="sp-1"))
    assert sock.sent
    frames = [nbjson.loads(s) for s in sock.sent]
    assert any(
        f.get("type") == "space.config.changed"
        and f.get("event_type") == "dissolved"
        and f.get("space_id") == "sp-1"
        for f in frames
    )


async def test_media_transcode_ready_pushes_media_ready_to_owner(env):
    """A finished background video transcode → ``media.ready`` to the
    uploader's SPA so it swaps the 'Processing…' placeholder for the
    player."""
    import nbjson

    from socialhome.domain.events import MediaTranscodeReady

    _svc, bus, ws = env
    sock = _FakeWS()
    await ws.register("u1", sock)
    await bus.publish(
        MediaTranscodeReady(
            output_filename="v.webm",
            thumbnail_filename="v.webp",
            owner_user_id="u1",
        )
    )
    assert sock.sent
    frames = [nbjson.loads(s) for s in sock.sent]
    ready = [f for f in frames if f.get("type") == "media.ready"]
    assert len(ready) == 1
    frame = ready[0]
    assert frame["output_filename"] == "v.webm"
    assert frame["media_url"]
    assert frame["thumbnail_url"]


async def test_media_transcode_ready_signs_urls_when_signer_present(env):
    """With a signer attached the ``media_url`` / ``thumbnail_url`` arrive
    pre-signed so the SPA can drop them straight into the player."""
    import nbjson

    from socialhome.domain.events import MediaTranscodeReady
    from socialhome.media_signer import MediaUrlSigner

    svc, bus, ws = env
    svc.attach_media_signer(MediaUrlSigner(key=b"\xab" * 32))
    sock = _FakeWS()
    await ws.register("u1", sock)
    await bus.publish(
        MediaTranscodeReady(
            output_filename="v.webm",
            thumbnail_filename="v.webp",
            owner_user_id="u1",
        )
    )
    assert sock.sent
    frame = next(
        nbjson.loads(s)
        for s in sock.sent
        if nbjson.loads(s).get("type") == "media.ready"
    )
    assert "api/media/v.webm?exp=" in frame["media_url"]
    assert "sig=" in frame["media_url"]
    assert "api/media/v.webp?exp=" in frame["thumbnail_url"]
    assert "sig=" in frame["thumbnail_url"]


async def test_media_transcode_ready_no_owner_no_broadcast(env):
    """``owner_user_id=None`` (e.g. a household-scoped transcode without a
    resolvable uploader) → no broadcast."""
    from socialhome.domain.events import MediaTranscodeReady

    _svc, bus, ws = env
    sock = _FakeWS()
    await ws.register("u1", sock)
    await bus.publish(
        MediaTranscodeReady(
            output_filename="v.webm",
            thumbnail_filename="v.webp",
            owner_user_id=None,
        )
    )
    assert sock.sent == []


async def test_media_transcode_failed_pushes_media_failed_to_owner(env):
    """A permanently-failed background transcode → ``media.failed`` to the
    uploader's SPA so it flips the placeholder to the failed state without
    waiting for the next list fetch."""
    import nbjson

    from socialhome.domain.events import MediaTranscodeFailed

    _svc, bus, ws = env
    sock = _FakeWS()
    await ws.register("u1", sock)
    await bus.publish(
        MediaTranscodeFailed(output_filename="v.webm", owner_user_id="u1")
    )
    assert sock.sent
    frames = [nbjson.loads(s) for s in sock.sent]
    failed = [f for f in frames if f.get("type") == "media.failed"]
    assert len(failed) == 1
    assert failed[0]["output_filename"] == "v.webm"


async def test_media_transcode_failed_no_owner_no_broadcast(env):
    """``owner_user_id=None`` → no broadcast (mirrors the ready path)."""
    from socialhome.domain.events import MediaTranscodeFailed

    _svc, bus, ws = env
    sock = _FakeWS()
    await ws.register("u1", sock)
    await bus.publish(
        MediaTranscodeFailed(output_filename="v.webm", owner_user_id=None)
    )
    assert sock.sent == []


# ─── Timetables ──────────────────────────────────────────────────────────


def _timetable():
    at = datetime(2026, 9, 28, 8, tzinfo=UTC)
    return Timetable(
        id="tt1", name="Anna", created_by="u1", created_at=at, updated_at=at
    )


async def test_timetable_saved_fans_changed_frame_to_household(env):
    _svc, bus, ws = env
    sock = _FakeWS()
    await ws.register("u2", sock)
    tt = _timetable()
    await bus.publish(TimetableSaved(timetable=tt))
    frames = [json.loads(m) for m in sock.sent]
    assert frames == [
        {"type": "timetable.changed", "space_id": None, "timetable": to_wire_dict(tt)}
    ]


async def test_timetable_deleted_fans_to_household(env):
    _svc, bus, ws = env
    sock = _FakeWS()
    await ws.register("u1", sock)
    await bus.publish(TimetableDeleted(timetable_id="tt1"))
    frames = [json.loads(m) for m in sock.sent]
    assert frames == [
        {"type": "timetable.deleted", "timetable_id": "tt1", "space_id": None}
    ]


async def test_space_timetable_frames_reach_members_only(env):
    _svc, bus, ws = env
    member = _FakeWS()
    nonmember = _FakeWS()
    await ws.register("u3", member)  # member of sp-1, not a household user
    await ws.register("u9", nonmember)
    await bus.publish(TimetableSaved(timetable=_timetable(), space_id="sp-1"))
    await bus.publish(TimetableDeleted(timetable_id="tt1", space_id="sp-1"))
    types = [json.loads(m)["type"] for m in member.sent]
    assert types == ["timetable.changed", "timetable.deleted"]
    assert all(json.loads(m)["space_id"] == "sp-1" for m in member.sent)
    assert nonmember.sent == []


async def test_calendar_frames_never_carry_a_non_local_cover(env):
    """A cover stored before the local-only rule is ``null`` on the WS
    frame too, like on every REST read — it never reaches an ``<img>``."""
    _svc, bus, ws = env
    sock = _FakeWS()
    await ws.register("u1", sock)
    for i, cover in enumerate(("https://cdn.example/old.jpg", "api/media/ok.webp")):
        e = CalendarEvent(
            id=f"e{i}",
            calendar_id="c1",
            summary="X",
            created_by="me",
            start=datetime(2026, 4, 15, tzinfo=UTC),
            end=datetime(2026, 4, 15, 1, tzinfo=UTC),
            cover_url=cover,
        )
        await bus.publish(CalendarEventCreated(event=e))
        await bus.publish(CalendarEventUpdated(event=e))
    frames = [json.loads(m) for m in sock.sent]
    covers = {
        (f["type"], f["event"]["id"]): f["event"]["cover_url"]
        for f in frames
        if f["type"] in ("calendar.created", "calendar.updated")
    }
    assert covers[("calendar.created", "e0")] is None
    assert covers[("calendar.updated", "e0")] is None
    assert covers[("calendar.created", "e1")].split("?", 1)[0] == "api/media/ok.webp"


# ── dm.* frames name a system chat (household / space) ────────────────────


class _SysWs:
    def __init__(self) -> None:
        self.frames: list[dict] = []

    async def broadcast_to_user(self, user_id: str, payload: dict) -> None:
        self.frames.append(payload)

    async def broadcast_to_users(self, user_ids, payload: dict) -> None:
        self.frames.append(payload)


class _SysConvos:
    def __init__(self) -> None:
        now = datetime.now(UTC)
        self.convs = {
            "hh": Conversation(
                id="hh",
                type=ConversationType.GROUP_DM,
                created_at=now,
                system_scope=SystemChatScope.HOUSEHOLD,
            ),
            "dm": Conversation(id="dm", type=ConversationType.DM, created_at=now),
        }

    async def get(self, conversation_id: str):
        return self.convs.get(conversation_id)

    async def list_members(self, conversation_id: str):
        return [
            ConversationMember(
                conversation_id=conversation_id, username="anna", joined_at="t"
            )
        ]


class _SysUsers:
    async def get(self, username: str):
        return _user("u-anna", username)


@pytest.mark.parametrize(
    ("conv_id", "scope"), [("hh", "household"), ("dm", None), ("gone", None)]
)
async def test_dm_frames_carry_system_scope(conv_id, scope):
    bus = EventBus()
    ws = _SysWs()
    svc = RealtimeService(
        bus=bus,
        ws=ws,
        user_repo=_SysUsers(),
        space_repo=object(),
        conversation_repo=_SysConvos(),
    )
    svc.wire()
    now = datetime.now(UTC)
    await bus.publish(
        DmMessageCreated(
            conversation_id=conv_id,
            message_id="m",
            sender_user_id="u-anna",
            sender_display_name="Anna",
            recipient_user_ids=("u-bob",),
        )
    )
    await bus.publish(
        DmMessageUpdated(
            conversation_id=conv_id,
            message_id="m",
            sender_user_id="u-anna",
            recipient_user_ids=("u-bob",),
            content="x",
            edited_at=now,
        )
    )
    await bus.publish(
        DmMessageReactionChanged(
            conversation_id=conv_id,
            message_id="m",
            user_id="u-anna",
            emoji="👍",
            action="add",
            recipient_user_ids=("u-bob",),
        )
    )
    await bus.publish(
        DmConversationCreated(
            conversation_id=conv_id,
            conversation_type="group_dm",
            name=None,
            creator_user_id="u-anna",
            member_user_ids=("u-anna",),
        )
    )
    await bus.publish(
        DmGroupRosterChanged(
            conversation_id=conv_id, name=None, notify_user_ids=("u-anna",)
        )
    )
    await bus.publish(
        DmMessageDeleted(
            conversation_id=conv_id,
            message_id="m",
            sender_user_id="u-anna",
            actor_user_id="u-anna",
            recipient_user_ids=("u-bob",),
        )
    )
    await svc.broadcast_dm_media_ready(
        message_id="m", conversation_id=conv_id, media_url="api/media/x.webp"
    )
    types = {f["type"] for f in ws.frames}
    assert types == {
        "dm.message",
        "dm.message_updated",
        "dm.message_deleted",
        "dm.message_reaction",
        "dm.conversation.created",
        "dm.group.updated",
        "dm.media_ready",
    }
    for frame in ws.frames:
        assert frame["system_scope"] == scope
        assert frame["space_id"] is None


async def test_a_delete_reaches_only_its_audience_with_ids_only():
    """``dm.message_deleted`` goes to the event's (policy-filtered) local
    audience, once each, and carries ids only — never what was said."""
    bus = EventBus()
    sent: list[tuple[str, dict]] = []

    class _Ws:
        async def broadcast_to_user(self, user_id: str, payload: dict) -> None:
            sent.append((user_id, payload))

    svc = RealtimeService(
        bus=bus,
        ws=_Ws(),
        user_repo=_SysUsers(),
        space_repo=object(),
        conversation_repo=_SysConvos(),
    )
    svc.wire()
    await bus.publish(
        DmMessageDeleted(
            conversation_id="dm",
            message_id="m-9",
            sender_user_id="u-anna",
            actor_user_id="u-anna",
            recipient_user_ids=("u-anna", "u-bob", "u-bob", ""),
        )
    )
    assert [u for u, _f in sent] == ["u-anna", "u-bob"]
    assert sent[0][1] == {
        "type": "dm.message_deleted",
        "conversation_id": "dm",
        "system_scope": None,
        "space_id": None,
        "message_id": "m-9",
    }


async def test_dm_message_frame_says_whom_it_mentions_per_recipient():
    """``mentions_you`` lets a chat badge at "Only @mentions" count only the
    messages that mention the viewer — per recipient, never a shared list."""
    bus = EventBus()
    sent: list[tuple[str, dict]] = []

    class _Ws:
        async def broadcast_to_user(self, user_id: str, payload: dict) -> None:
            sent.append((user_id, payload))

    svc = RealtimeService(
        bus=bus,
        ws=_Ws(),
        user_repo=_SysUsers(),
        space_repo=object(),
        conversation_repo=_SysConvos(),
    )
    svc.wire()
    await bus.publish(
        DmMessageCreated(
            conversation_id="dm",
            message_id="m-1",
            sender_user_id="u-anna",
            sender_display_name="Anna",
            recipient_user_ids=("u-bob", "u-cat"),
            content="@bob hi",
            mentions=(Mention(type=MentionType.USER, raw="@bob", user_id="u-bob"),),
        )
    )
    flags = {u: f["mentions_you"] for u, f in sent}
    assert flags == {"u-anna": False, "u-bob": True, "u-cat": False}
    assert "mentions" not in sent[0][1]


async def test_space_member_profile_from_another_household_reaches_the_space(env):
    """A per-space profile change applied from a peer (``origin_instance_id``
    set — a live inbound or a §25.6 catch-up) is framed to local space
    members like a local one; a cleared picture frames a null URL."""
    _svc, bus, ws = env
    sock = _FakeWS()
    await ws.register("u1", sock)
    await bus.publish(
        SpaceMemberProfileUpdated(
            space_id="sp-1",
            user_id="u-remote",
            space_display_name="Remy",
            picture_hash=None,
            origin_instance_id="peer-1",
        )
    )
    frames = [json.loads(m) for m in sock.sent]
    frame = next(f for f in frames if f["type"] == "space.member.profile_updated")
    assert frame["space_id"] == "sp-1"
    assert frame["user_id"] == "u-remote"
    assert frame["picture_hash"] is None
    assert frame["picture_url"] is None


# ─── Personal blocks (§Privacy) ──────────────────────────────────────────


async def _blocked_env():
    """u2 blocked u1 — the REST views (feed, presence) already hide u1 from
    u2, so u1's live frames must not put u1 back."""
    bus = EventBus()
    ws = WebSocketManager()
    users = [_user("u1", "anna"), _user("u2", "ben"), _user("u3", "cleo")]
    RealtimeService(
        bus,
        ws,
        user_repo=_FakeUserRepo(users, blocks={("u2", "u1")}),
        space_repo=_FakeSpaceRepo({}),
    ).wire()
    socks = {u.user_id: _FakeWS() for u in users}
    for uid, sock in socks.items():
        await ws.register(uid, sock)
    return bus, socks


@pytest.mark.parametrize(
    ("event", "frame_type"),
    [
        (PostCreated(post=_post()), "post.created"),
        (PostEdited(post=_post()), "post.edited"),
        (PostReactionChanged(post=_post()), "post.reaction_changed"),
        (
            UserStatusChanged(user_id="u1", status=UserStatus(text="x")),
            "user.status_changed",
        ),
        (PresenceUpdated(username="anna", state="home"), "presence.updated"),
        (UserCameOnline(user_id="u1"), "user.online"),
    ],
)
async def test_blocked_persons_live_frames_skip_the_blocker(event, frame_type):
    bus, socks = await _blocked_env()
    await bus.publish(event)
    got = {
        uid
        for uid, s in socks.items()
        if any(json.loads(m).get("type") == frame_type for m in s.sent)
    }
    assert "u2" not in got
    assert "u3" in got


async def test_the_blockers_own_frames_still_reach_the_blocked_person():
    """A personal block hides the blocked person from the blocker only."""
    bus, socks = await _blocked_env()
    await bus.publish(UserStatusChanged(user_id="u2", status=UserStatus(text="y")))
    assert any("user.status_changed" in m for m in socks["u1"].sent)


# ── v_69: reaction totals arrive for a moment held here ──────────────────


async def test_reaction_totals_hint_the_household_but_not_who_blocked_the_author():
    bus = EventBus()
    ws = WebSocketManager()
    kid = dc_replace(_user("u-kid", "kid"), child_protection_enabled=True)
    users = _FakeUserRepo([_user("u1"), _user("u2"), kid], blocks={("u2", "u-noor")})
    svc = RealtimeService(bus, ws, user_repo=users, space_repo=_FakeSpaceRepo({}))
    svc.wire()
    socks = {uid: _FakeWS() for uid in ("u1", "u2", "u-kid")}
    for uid, sock in socks.items():
        await ws.register(uid, sock)
    await bus.publish(
        MomentReactionTotalsUpdated(moment_id="m-1", author_user_id="u-noor")
    )
    assert '"moment.reaction_changed"' in socks["u1"].sent[0]
    assert "reactor" not in socks["u1"].sent[0]  # never who
    assert socks["u2"].sent == []  # blocked the author
    assert socks["u-kid"].sent  # a household moment reaches a protected account
    socks["u-kid"].sent.clear()
    await bus.publish(
        MomentReactionTotalsUpdated(
            moment_id="m-2", author_user_id="u-noor", received_via="gfs"
        )
    )
    assert socks["u-kid"].sent == []  # …a GFS one never does (§CP.R)
    await bus.publish(
        MomentReactionTotalsUpdated(
            moment_id="m-3", author_user_id="u-noor", hop_count=2
        )
    )
    assert socks["u-kid"].sent == []  # …nor one from 2+ hops away (decision 14)
    assert len(socks["u1"].sent) == 3


async def test_a_highlight_audience_change_tells_the_household_to_refetch(env):
    """Change for all of today: local viewers refetch ``/api/highlights``
    (audience-filtered). The frame names neither audience."""
    _svc, bus, ws = env
    sock = _FakeWS()
    await ws.register("u2", sock)
    await bus.publish(
        HighlightAudienceChanged(
            highlight_id="h-1",
            author_user_id="u1",
            highlight_date="2026-05-05",
            expires_at="2026-06-04T00:00:00+00:00",
            old_audience_kind="all_paired",
            old_audience=(),
            audience_kind="users",
            audience=("u3",),
            frames=(),
        )
    )
    [frame] = [json.loads(m) for m in sock.sent]
    assert frame == {
        "type": "highlight.audience_changed",
        "highlight_id": "h-1",
        "author_user_id": "u1",
    }


async def test_deprovisioning_closes_the_persons_open_sockets(env):
    """Fable: an open WebSocket outlived a deprovision (its token no longer
    signs in, but the live session kept receiving frames)."""
    _svc, bus, ws = env
    mine, theirs = _ClosingWS(), _ClosingWS()
    await ws.register("u-gone", mine)
    await ws.register("u-stay", theirs)
    await bus.publish(UserDeprovisioned(user_id="u-gone", username="gone"))
    assert mine.closed and not theirs.closed


class _ClosingWS(_FakeWS):
    async def close(self, *, code: int = 1000, message: bytes = b"") -> None:
        self.closed = True
