"""Domain events (§5.2 pattern ①).

Services persist state, publish a :class:`DomainEvent`, and return. The
``EventBus`` delivers events to subscribers — notification service, WebSocket
manager, federation broadcaster — which react *synchronously* under the same
asyncio event loop.

Events are frozen dataclasses. They carry enough context for any subscriber
to act without reaching back into repositories. When a subscriber needs more
than the event carries, the correct answer is to extend the event, not to
add a repository reference to the subscriber.

Only the widely-used events are defined here. UI-specific or operational
events live next to the service that publishes them.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from typing import TYPE_CHECKING, Literal

from .moment import MOMENT_DEFAULT_REACH

if TYPE_CHECKING:
    from .bazaar_faq import BazaarFaqEntry
    from .calendar import CalendarEvent
    from .highlight import HighlightFrame
    from .mention import Mention
    from .notification import NotificationParams
    from .post import Comment, Post
    from .space import SpaceModerationItem
    from .task import Task
    from .timetable import Timetable
    from .user import UserStatus


def _now() -> datetime:
    return datetime.now(UTC)


class DomainEvent:
    """Marker base class. All events are ``@dataclass(slots=True, frozen=True)``
    subclasses; this class carries no fields of its own.
    """


# ─── Posts + comments ─────────────────────────────────────────────────────


@dataclass(slots=True, frozen=True)
class PostCreated(DomainEvent):
    post: Post
    occurred_at: datetime = field(default_factory=_now)


@dataclass(slots=True, frozen=True)
class PostEdited(DomainEvent):
    post: Post
    occurred_at: datetime = field(default_factory=_now)
    #: ``None`` when the post lives in the household feed; the
    #: containing ``space_id`` when it's a space post. The outbound
    #: federation bridge in :mod:`socialhome.services.space_post_outbound`
    #: gates broadcast on this field — without it we couldn't tell
    #: whether to fan SPACE_POST_UPDATED to space members or do
    #: nothing (household-only edits stay local).
    space_id: str | None = None
    #: ``None`` on local origination; set to the originating peer's
    #: instance_id when ``federation_inbound_service`` re-publishes
    #: after receiving SPACE_POST_UPDATED. See ``SpacePostCreated``
    #: for the loop-prevention rationale.
    origin_instance_id: str | None = None
    #: The user who made this write (v_42) — federated inside the sealed
    #: payload so receivers judge it against the space's access level.
    #: Empty for a write applied from a peer, or one nobody made.
    actor_user_id: str = ""
    #: Space posts only: the @-mentions this edit newly ADDS (in the new
    #: content, not in the old — :func:`~socialhome.domain.mention.mentions_added`),
    #: resolved on this household's own member view. Only these people are
    #: notified about an edit. Never on the wire.
    new_mentions: tuple[Mention, ...] = ()


@dataclass(slots=True, frozen=True)
class PostDeleted(DomainEvent):
    """Soft-delete — content cleared, node retained."""

    post_id: str
    #: The user who made this write (v_42) — federated inside the sealed
    #: payload so receivers judge it against the space's access level.
    #: Empty for a write applied from a peer, or one nobody made.
    actor_user_id: str = ""
    occurred_at: datetime = field(default_factory=_now)
    #: ``None`` for household-feed deletes, ``space_id`` for space
    #: post deletes — same gate as :class:`PostEdited`.
    space_id: str | None = None
    origin_instance_id: str | None = None
    #: The deleted post's author (space posts) — the member-publish bridge
    #: relays only an author's own delete (v_49). Empty when not known.
    author_user_id: str = ""


@dataclass(slots=True, frozen=True)
class PostReactionChanged(DomainEvent):
    post: Post
    occurred_at: datetime = field(default_factory=_now)
    #: ``None`` for a household-feed post; the space for a space post (v_49:
    #: the member-publish bridge relays a local user's space reaction).
    space_id: str | None = None
    origin_instance_id: str | None = None
    #: Who reacted, with which emoji, added or removed (household and space
    #: posts).
    reactor_user_id: str = ""
    emoji: str = ""
    added: bool = True


@dataclass(slots=True, frozen=True)
class CommentAdded(DomainEvent):
    post_id: str
    comment: Comment
    space_id: str | None = None
    occurred_at: datetime = field(default_factory=_now)
    #: ``None`` when local-origination; set on inbound replay — see
    #: :class:`SpacePostCreated` for the loop-prevention rationale.
    origin_instance_id: str | None = None
    #: Space comments only: @-mentions resolved against the space's members
    #: by :class:`~socialhome.services.space_mentions.SpaceMentionResolver`.
    #: Empty for household-feed comments.
    mentions: tuple[Mention, ...] = ()


@dataclass(slots=True, frozen=True)
class CommentUpdated(DomainEvent):
    """Comment body edited. Broadcast as ``comment.updated`` WS frame."""

    post_id: str
    comment: Comment
    space_id: str | None = None
    occurred_at: datetime = field(default_factory=_now)
    origin_instance_id: str | None = None
    #: Space comments only: the @-mentions this edit newly adds (see
    #: :attr:`PostEdited.new_mentions`).
    new_mentions: tuple[Mention, ...] = ()
    #: The user who made the edit (the author, or a moderator). Empty for an
    #: edit applied from a peer.
    actor_user_id: str = ""


@dataclass(slots=True, frozen=True)
class CommentDeleted(DomainEvent):
    """Comment removed. Broadcast as ``comment.deleted`` WS frame."""

    post_id: str
    comment_id: str
    space_id: str | None = None
    occurred_at: datetime = field(default_factory=_now)
    origin_instance_id: str | None = None
    #: The user who deleted it, and the comment's author (v_49: the
    #: member-publish bridge relays only an author's own delete). Empty for
    #: a delete applied from a peer.
    actor_user_id: str = ""
    author_user_id: str = ""


# ─── Spaces ───────────────────────────────────────────────────────────────


@dataclass(slots=True, frozen=True)
class SpacePostCreated(DomainEvent):
    post: Post
    space_id: str
    #: @-mentions in ``post.content``, resolved against the space's members
    #: by each household on its own member view
    #: (:class:`~socialhome.services.space_mentions.SpaceMentionResolver`).
    #: Never on the wire. May include one ``MentionType.HERE`` entry — only
    #: when the space allows @here and the author is owner/admin by this
    #: household's roster (the resolver drops it otherwise).
    mentions: tuple[Mention, ...] = ()
    approved_by: str | None = None
    occurred_at: datetime = field(default_factory=_now)
    #: ``None`` when the post was created locally (via the SPA's
    #: ``POST /api/spaces/{id}/posts``). Set to the originating
    #: peer's instance_id when the post arrived via federation —
    #: outbound federation bridges check this so an inbound-driven
    #: publish doesn't fan back out as a loop. Existing local
    #: subscribers (realtime WS, search index, HA bridge) ignore
    #: this field and broadcast for every event regardless.
    origin_instance_id: str | None = None
    #: For a public/global space post received from another member household,
    #: the author-household's pre-signed Phase-5a inner payload (see
    #: space_public_author.build_signed_author_inner). A seed-holding receiver
    #: relays it verbatim to the GFS so the post reaches subscribers even when
    #: the owner is offline. None for local posts and private-space posts —
    #: except a remote member's post released from the moderation queue: then
    #: it is the submitter's signed copy the queue kept, which a seed holder
    #: relays marked ``approved_post``.
    public_relay: dict | None = None


@dataclass(slots=True, frozen=True)
class SpacePostSynced(DomainEvent):
    """A space post was stored (or updated) by a §25.6 sync stream.

    Not :class:`SpacePostCreated`: a catch-up row is history — nothing
    notifies, broadcasts or fans it back out. Only derived local state
    follows it: the space's system ("Posts") album mirrors its media
    (:class:`~socialhome.services.system_album_bridge.SystemAlbumBridge`),
    as every household rebuilds its own from the posts."""

    post: Post
    space_id: str
    occurred_at: datetime = field(default_factory=_now)


@dataclass(slots=True, frozen=True)
class SpaceCommentSynced(DomainEvent):
    """A live space comment was stored by a §25.6 sync stream.

    Not :class:`CommentAdded`: catch-up history notifies, broadcasts and
    fans out nothing. Its one consumer is the parent-wait buffer
    (:class:`~socialhome.federation.pending_parent_buffer.PendingParentBuffer`),
    which replays replies held for this comment."""

    comment: Comment
    space_id: str
    occurred_at: datetime = field(default_factory=_now)


@dataclass(slots=True, frozen=True)
class SpacePostModerated(DomainEvent):
    """An admin removed a post as a moderation action.

    Triggers federation broadcast (``SPACE_POST_DELETED``) to member
    instances. The ``post`` value carries ``moderated=True`` and ``content``
    cleared.
    """

    space_id: str
    post: Post
    moderated_by: str
    occurred_at: datetime = field(default_factory=_now)


@dataclass(slots=True, frozen=True)
class SpaceModerationQueued(DomainEvent):
    item: SpaceModerationItem
    occurred_at: datetime = field(default_factory=_now)


@dataclass(slots=True, frozen=True)
class SpaceModerationApproved(DomainEvent):
    item: SpaceModerationItem
    occurred_at: datetime = field(default_factory=_now)


@dataclass(slots=True, frozen=True)
class SpaceModerationRejected(DomainEvent):
    item: SpaceModerationItem
    occurred_at: datetime = field(default_factory=_now)


@dataclass(slots=True, frozen=True)
class SpaceModerationExpired(DomainEvent):
    """A queued item nobody decided within its review window (7 days)."""

    item: SpaceModerationItem
    occurred_at: datetime = field(default_factory=_now)


@dataclass(slots=True, frozen=True)
class ReportFiled(DomainEvent):
    """A user filed a report (``ReportTargetType`` value as ``target_type``).

    ``space_id`` is set for a space-scoped report — its content authority
    triages it — and ``None`` for a household-level one.
    """

    report_id: str
    target_type: str
    target_id: str
    category: str
    reporter_user_id: str
    space_id: str | None = None
    #: Whom the report is about — the reported member, or the item's
    #: author — so they are never asked to triage it (``None``: unknown).
    subject_user_id: str | None = None
    occurred_at: datetime = field(default_factory=_now)


@dataclass(slots=True, frozen=True)
class ReportResolved(DomainEvent):
    report_id: str
    resolved_by: str
    space_id: str | None = None
    occurred_at: datetime = field(default_factory=_now)


@dataclass(slots=True, frozen=True)
class SpaceConfigChanged(DomainEvent):
    space_id: str
    event_type: str
    payload: dict
    sequence: int
    occurred_at: datetime = field(default_factory=_now)


@dataclass(slots=True, frozen=True)
class SpaceLocalAreaChanged(DomainEvent):
    """A public space hosted here was made a local community, had its area
    moved, or stopped being one (``spaces.lat`` / ``lon`` / ``radius_km``).

    Host-local state, so no ``config_sequence`` bump and no
    ``SpaceConfigChanged``: the paired-household directory
    (``SPACE_DIRECTORY_SYNC``) is re-sent so peers see the new area."""

    space_id: str
    occurred_at: datetime = field(default_factory=_now)


@dataclass(slots=True, frozen=True)
class SpaceFeaturesApplied(DomainEvent):
    """An inbound ``SPACE_CONFIG_CHANGED`` (or the owner's rotation bundle)
    passed every gate and was saved: the STORED space now holds the
    owner's validated, pinned config.
    Followers of a space's settings (e.g. the GFS channel service following
    ``private_gfs``) re-read the stored row — never the wire payload."""

    space_id: str
    occurred_at: datetime = field(default_factory=_now)


@dataclass(slots=True, frozen=True)
class SpaceProposalUpdated(DomainEvent):
    """A critical-action approval proposal was opened / voted / resolved.

    Drives the local realtime ``space.proposal.updated`` WS frame and, on
    the host, the ``SPACE_ADMIN_PROPOSAL_UPDATED`` federation broadcast that
    mirrors the proposal + tally onto admin households so their SPA can
    render it and vote. ``view`` is the SPA-facing snapshot built by
    :class:`SpaceApprovalService` (id, action, tally, status, …).
    """

    space_id: str
    proposal_id: str
    view: dict
    occurred_at: datetime = field(default_factory=_now)


@dataclass(slots=True, frozen=True)
class SpaceMemberLocationOptedIn(DomainEvent):
    """A member just enabled location_share_enabled for a space.

    :class:`SpaceLocationOutbound` subscribes and re-fires the
    member's current household presence for this one space so a
    fresh opt-in produces an immediate pin instead of waiting for
    the next HA push (could be minutes).
    """

    space_id: str
    user_id: str
    occurred_at: datetime = field(default_factory=_now)


@dataclass(slots=True, frozen=True)
class SpaceMemberLocationOptedOut(DomainEvent):
    """A member just turned location_share_enabled off for a space.

    :class:`SpaceLocationOutbound` tells the space's member households to
    drop the pin (``SPACE_LOCATION_UPDATED`` with ``mode: "off"``): a pin
    goes out only on change, so without it every map kept the last one.
    """

    space_id: str
    user_id: str
    occurred_at: datetime = field(default_factory=_now)


@dataclass(slots=True, frozen=True)
class SpaceLocationModeChanged(DomainEvent):
    """Admin flipped a space's ``features.location_mode`` (§23.8.6).

    Picked up by :class:`SpaceLocationOutbound` to refire the latest
    presence for every opted-in member of *this one space* — so
    receivers see the new mode (GPS pin → zone label, or vice versa)
    within seconds, rather than waiting for the next HA push.
    """

    space_id: str
    new_mode: str  # "gps" | "zone_only"
    occurred_at: datetime = field(default_factory=_now)


@dataclass(slots=True, frozen=True)
class RemoteSpaceLocationRemoved(DomainEvent):
    """A remote member stopped sharing their location in a space (inbound
    ``SPACE_LOCATION_UPDATED`` with ``mode: "off"``); their pin was deleted.
    :class:`SpaceLocationOutbound` turns it into the local
    ``space_location_removed`` frame so open Map tabs drop the pin at once.
    Local-only: never re-federated.
    """

    space_id: str
    instance_id: str
    user_id: str
    occurred_at: datetime = field(default_factory=_now)


@dataclass(slots=True, frozen=True)
class RemoteSpaceLocationUpdated(DomainEvent):
    """A remote member's space-map pin was stored (§23.8.6).

    Published by the inbound ``SPACE_LOCATION_UPDATED`` handler after the
    ``space_remote_member_locations`` upsert, with coordinates already
    truncated to 4 decimals. :class:`SpaceLocationOutbound` turns it into
    the same local ``space_location_updated`` frame a local member's move
    produces, so remote pins move live instead of on the Map tab's poll.
    Local-only: never re-federated.
    """

    space_id: str
    instance_id: str
    user_id: str
    mode: str  # "gps" | "zone_only"
    latitude: float | None = None
    longitude: float | None = None
    accuracy_m: float | None = None
    zone_id: str | None = None
    zone_name: str | None = None
    updated_at: str | None = None
    occurred_at: datetime = field(default_factory=_now)


@dataclass(slots=True, frozen=True)
class SpaceLocationFeatureEnabled(DomainEvent):
    """Admin flipped ``feature_location`` from OFF to ON (§23.8.6).

    Published by :class:`SpaceService.update_config` only on the
    OFF→ON transition (not on idempotent re-enables or other feature
    toggles). :class:`NotificationService` subscribes and nudges
    every space member — except the actor — to visit Personal
    Settings → Privacy → Space location sharing to opt in.
    """

    space_id: str
    space_name: str
    actor_user_id: str
    occurred_at: datetime = field(default_factory=_now)


@dataclass(slots=True, frozen=True)
class SpaceZoneUpserted(DomainEvent):
    """A per-space display zone was created or modified (§23.8.7).

    Picked up by ``SpaceZoneOutboundService`` (federation fan-out)
    and ``RealtimeService`` (local WS ``space_zone_changed`` frame).
    ``origin_instance_id`` is set when the upsert was applied from another
    household — the realtime frame still goes out, the fan-out skips it.
    """

    space_id: str
    zone_id: str
    name: str
    latitude: float
    longitude: float
    radius_m: int
    color: str | None
    created_by: str
    updated_at: str
    occurred_at: datetime = field(default_factory=_now)
    icon: str | None = None
    origin_instance_id: str | None = None


@dataclass(slots=True, frozen=True)
class SpaceZoneDeleted(DomainEvent):
    """A per-space display zone was deleted (§23.8.7)."""

    space_id: str
    zone_id: str
    deleted_by: str
    occurred_at: datetime = field(default_factory=_now)
    origin_instance_id: str | None = None


@dataclass(slots=True, frozen=True)
class HouseholdZonesChanged(DomainEvent):
    """The household's zone list changed (created / edited / deleted /
    re-synced). A content-free nudge: household zones are local-only and
    never federated, so the only consumer is the WS
    ``household_zones_changed`` frame that makes clients refetch."""

    occurred_at: datetime = field(default_factory=_now)


# ─── Tasks ────────────────────────────────────────────────────────────────


@dataclass(slots=True, frozen=True)
class TaskAssigned(DomainEvent):
    task: Task
    assigned_to: str  # user_id
    #: Set for a space task — consumers gate delivery on membership.
    space_id: str | None = None
    occurred_at: datetime = field(default_factory=_now)
    #: Who assigned them (the creator on create, the editor on update) — a
    #: recipient who blocked them hears nothing. ``None``: the creator.
    assigned_by: str | None = None


@dataclass(slots=True, frozen=True)
class TaskCompleted(DomainEvent):
    task: Task
    completed_by: str  # user_id
    spawned_next: Task | None = None
    #: Set for a space task — fans out to the space, not the household.
    space_id: str | None = None
    occurred_at: datetime = field(default_factory=_now)


@dataclass(slots=True, frozen=True)
class TaskDeadlineDue(DomainEvent):
    """Published at 08:00 local time on a task's due-date. One event per
    (task, due_date) — the notification service fans out to all assignees.
    """

    task: Task
    due_date: date
    occurred_at: datetime = field(default_factory=_now)


@dataclass(slots=True, frozen=True)
class TaskCreated(DomainEvent):
    """Any new task is created. :class:`RealtimeService` broadcasts
    this as ``task.created`` so co-members see the row appear live
    (household scope — space scope fan-out is tighter).

    ``origin_instance_id`` is set by federation inbound so the outbound
    bridge can skip echoing a peer's own edit back to it."""

    task: Task
    space_id: str | None = None
    origin_instance_id: str | None = None
    #: The user who made this write (v_42) — federated inside the sealed
    #: payload so receivers judge it against the space's access level.
    #: Empty for a write applied from a peer, or one nobody made.
    actor_user_id: str = ""
    occurred_at: datetime = field(default_factory=_now)


@dataclass(slots=True, frozen=True)
class TaskUpdated(DomainEvent):
    """Title / description / due / status / position / assignees
    / priority / labels change. Broadcast as ``task.updated``.
    ``origin_instance_id`` as on :class:`TaskCreated`."""

    task: Task
    space_id: str | None = None
    origin_instance_id: str | None = None
    #: The user who made this write (v_42) — federated inside the sealed
    #: payload so receivers judge it against the space's access level.
    #: Empty for a write applied from a peer, or one nobody made.
    actor_user_id: str = ""
    occurred_at: datetime = field(default_factory=_now)


@dataclass(slots=True, frozen=True)
class TaskDeleted(DomainEvent):
    """Task row removed. Broadcast as ``task.deleted``.
    ``origin_instance_id`` as on :class:`TaskCreated`."""

    task_id: str
    list_id: str
    space_id: str | None = None
    origin_instance_id: str | None = None
    #: The user who made this write (v_42) — federated inside the sealed
    #: payload so receivers judge it against the space's access level.
    #: Empty for a write applied from a peer, or one nobody made.
    actor_user_id: str = ""
    occurred_at: datetime = field(default_factory=_now)


@dataclass(slots=True, frozen=True)
class TimetableSaved(DomainEvent):
    """A timetable was created or edited (the full new state).

    Broadcast as ``timetable.changed`` — household scope when
    ``space_id`` is ``None``, else to the space's local members.
    ``origin_instance_id`` is set by federation inbound so the outbound
    bridge can skip echoing a peer's own edit back to it.
    """

    timetable: Timetable
    space_id: str | None = None
    origin_instance_id: str | None = None
    occurred_at: datetime = field(default_factory=_now)


@dataclass(slots=True, frozen=True)
class TimetableDeleted(DomainEvent):
    """A timetable was deleted. Broadcast as ``timetable.deleted``.

    ``deleted_by`` names the space admin who deleted a space timetable and
    ``created_by`` its creator — the federated delete carries both, so a
    receiver binds the admin to the sending household and tombstones an id
    it never held only when that id commits to ``created_by`` in the space.
    """

    timetable_id: str
    space_id: str | None = None
    origin_instance_id: str | None = None
    deleted_by: str | None = None
    created_by: str | None = None
    occurred_at: datetime = field(default_factory=_now)


@dataclass(slots=True, frozen=True)
class TaskListCreated(DomainEvent):
    """New task list. Broadcast as ``task_list.created`` so sidebars
    refresh live when another tab adds a list.

    ``created_by`` names the creator (a space list's id is owner-bound to
    it); ``origin_instance_id`` is set by federation inbound so the
    outbound bridge skips echoing a peer's own change back."""

    list_id: str
    name: str
    space_id: str | None = None
    created_by: str = ""
    origin_instance_id: str | None = None
    #: The user who made this write (v_42) — federated inside the sealed
    #: payload so receivers judge it against the space's access level.
    #: Empty for a write applied from a peer, or one nobody made.
    actor_user_id: str = ""
    occurred_at: datetime = field(default_factory=_now)


@dataclass(slots=True, frozen=True)
class TaskListUpdated(DomainEvent):
    """Task-list rename / colour / emoji. ``origin_instance_id`` as on
    :class:`TaskListCreated`."""

    list_id: str
    name: str
    space_id: str | None = None
    origin_instance_id: str | None = None
    #: The user who made this write (v_42) — federated inside the sealed
    #: payload so receivers judge it against the space's access level.
    #: Empty for a write applied from a peer, or one nobody made.
    actor_user_id: str = ""
    occurred_at: datetime = field(default_factory=_now)


@dataclass(slots=True, frozen=True)
class TaskListDeleted(DomainEvent):
    """Task-list removed (cascades to tasks via DB FK).
    ``origin_instance_id`` as on :class:`TaskListCreated`."""

    list_id: str
    space_id: str | None = None
    origin_instance_id: str | None = None
    #: The user who made this write (v_42) — federated inside the sealed
    #: payload so receivers judge it against the space's access level.
    #: Empty for a write applied from a peer, or one nobody made.
    actor_user_id: str = ""
    occurred_at: datetime = field(default_factory=_now)


# ─── Schedule polls (§9) ─────────────────────────────────────────────────


@dataclass(slots=True, frozen=True)
class SchedulePollCreated(DomainEvent):
    """A schedule poll (slot definitions + title + deadline) was just
    persisted alongside its wrapper :class:`PostType.SCHEDULE` post.

    Picked up by :class:`ScheduleFederationOutbound` (F5) so the slot
    definitions reach remote member households — without this the
    wrapper post federates as text-only and the remote SPA renders
    an empty slot picker.
    """

    post_id: str
    title: str
    deadline: str | None
    #: Frozen tuple of slot dicts ``{"id", "slot_date", "start_time",
    #: "end_time", "position"}`` — same shape the repo's
    #: ``create_schedule_poll`` accepts.
    slots: tuple[dict, ...]
    space_id: str | None = None
    occurred_at: datetime = field(default_factory=_now)


@dataclass(slots=True, frozen=True)
class SchedulePollResponded(DomainEvent):
    """A member voted / changed / retracted their availability.

    ``response`` is ``"yes"`` / ``"maybe"`` / ``"no"`` / ``"retracted"``
    so consumers can update aggregate counts without a full summary
    fetch.
    """

    post_id: str
    slot_id: str
    user_id: str
    response: str
    space_id: str | None = None
    occurred_at: datetime = field(default_factory=_now)


@dataclass(slots=True, frozen=True)
class PollCreated(DomainEvent):
    """A reply poll was attached to a post (§9).

    ``options`` (``{id, text}`` in display order) and ``closes_at`` are the
    rest of the definition: a space poll's goes to the member households
    whole (``SPACE_POLL_CREATED``), so every household holds the same
    option ids. ``origin_instance_id`` is set when the poll came from a
    peer: the outbound bridge does not echo it back.
    """

    post_id: str
    question: str
    allow_multiple: bool
    space_id: str | None = None
    options: tuple[dict, ...] = ()
    closes_at: str | None = None
    origin_instance_id: str | None = None
    occurred_at: datetime = field(default_factory=_now)


@dataclass(slots=True, frozen=True)
class PollVoted(DomainEvent):
    """A user cast or retracted a vote. ``option_ids`` is the full set
    after the change (empty = retracted). ``origin_instance_id`` is set
    when the vote came from a peer (``SPACE_POLL_VOTE_CAST``): the outbound
    bridge does not echo it back. ``at`` is the stamp the voter's household
    wrote with a space poll's selection (tz-aware ISO 8601) — what every
    other household orders it by (v_94)."""

    post_id: str
    voter_user_id: str
    option_ids: tuple[str, ...]
    space_id: str | None = None
    origin_instance_id: str | None = None
    at: str | None = None
    occurred_at: datetime = field(default_factory=_now)


@dataclass(slots=True, frozen=True)
class PollClosed(DomainEvent):
    """The poll closed — no more votes accepted.

    ``actor_user_id`` is the author (empty when unknown). ``at_deadline``
    is set when nobody closed it: its ``closes_at`` passed and the author's
    household's :class:`PollDeadlineScheduler` (or, on a member household,
    the peer's ``SPACE_POLL_CLOSED`` for a poll past its deadline) closed
    it. ``origin_instance_id`` is set when the close came from a peer
    (``SPACE_POLL_CLOSED``): the outbound bridge does not echo it back.
    """

    post_id: str
    space_id: str | None = None
    actor_user_id: str = ""
    origin_instance_id: str | None = None
    at_deadline: bool = False
    occurred_at: datetime = field(default_factory=_now)


@dataclass(slots=True, frozen=True)
class SchedulePollFinalized(DomainEvent):
    """Author locked in the winning slot.

    Space-scoped polls trigger the calendar auto-create (§17.2 /
    §23.53) when the space's ``calendar`` feature is enabled.
    """

    post_id: str
    slot_id: str
    slot_date: str
    start_time: str | None
    end_time: str | None
    title: str
    finalized_by: str
    space_id: str | None = None
    occurred_at: datetime = field(default_factory=_now)


@dataclass(slots=True, frozen=True)
class RemoteSchedulePollFinalized(DomainEvent):
    """A peer finalised a space schedule poll (``SPACE_SCHEDULE_FINALIZED``).

    Local only, and deliberately not :class:`SchedulePollFinalized`: that
    one creates the space calendar entry (``ScheduleCalendarBridge``) and
    federates, both of which the organiser's household already did. This
    one only tells this household's people who answered
    (``poll_scheduled``).
    """

    post_id: str
    space_id: str
    finalized_by: str
    origin_instance_id: str
    occurred_at: datetime = field(default_factory=_now)


# ─── Calendar ─────────────────────────────────────────────────────────────


@dataclass(slots=True, frozen=True)
class CalendarEventCreated(DomainEvent):
    event: CalendarEvent
    occurred_at: datetime = field(default_factory=_now)
    #: The event was first learned by §25.6 sync (catching up), not created
    #: or delivered live: it gets this household's feed card and refreshes
    #: open calendars, but rings no bell and fires no HA event — as a post
    #: learned by sync (``SpacePostSynced``) notifies nobody.
    synced: bool = False


@dataclass(slots=True, frozen=True)
class CalendarEventUpdated(DomainEvent):
    event: CalendarEvent
    #: Phase D: names of *material* fields that changed in this update
    #: (start / end / summary / capacity-down). Empty tuple means the
    #: update was cosmetic-only (e.g. attendees list reorder) — push
    #: notifications skip it.
    material_changes: tuple[str, ...] = ()
    #: Who made the change — never told about it themselves. ``None`` when
    #: the path doesn't know (a personal-calendar edit, an older peer).
    actor_user_id: str | None = None
    occurred_at: datetime = field(default_factory=_now)


@dataclass(slots=True, frozen=True)
class CalendarEventDeleted(DomainEvent):
    event_id: str
    #: Phase D: snapshot the event so the cancellation push handler can
    #: still produce a meaningful title even though the row is now gone.
    #: ``None`` when the deletion path doesn't have the prior event in
    #: hand (e.g. inbound federation only carries the id).
    summary: str | None = None
    space_id: str | None = None
    #: Phase D: user_ids to notify (RSVPed `going` / `maybe` / `waitlist` /
    #: `requested` at deletion time — :data:`RSVPStatus.STILL_COMING`).
    #: Captured pre-delete since the ``ON DELETE CASCADE`` FK on
    #: `space_calendar_rsvps` wipes the rows before subscribers run. Every
    #: household's answers are in it; only this household's people are told.
    notify_user_ids: tuple[str, ...] = ()
    #: Who cancelled it — never told about it themselves.
    actor_user_id: str | None = None
    occurred_at: datetime = field(default_factory=_now)


@dataclass(slots=True, frozen=True)
class CalendarInviteAnswersChanged(DomainEvent):
    """An answer to a personal-calendar invite (§23.60) was stored or
    removed on this household — the organiser's event or an invitee's own
    copy. Carries ids only (no names, no statuses): the household's open
    views refetch the answers (``calendar.rsvp_updated``). Published only
    when something changed."""

    event_id: str
    calendar_id: str
    occurred_at: datetime = field(default_factory=_now)


@dataclass(slots=True, frozen=True)
class SpaceRsvpChanged(DomainEvent):
    """A user's RSVP on a space calendar event was set, changed, or
    cleared (§23.7). Carries the new effective status; ``None`` means
    "RSVP removed". Used by :class:`SpaceRsvpMirrorBridge` to keep a
    mirror of going-events on the user's personal calendar in sync —
    accepting an RSVP drops the event onto your own calendar so it
    shows up alongside household events without flipping back to the
    space surface.
    """

    event_id: str
    space_id: str
    user_id: str
    occurrence_at: str
    status: str | None  # None ⇒ removed
    occurred_at: datetime = field(default_factory=_now)


@dataclass(slots=True, frozen=True)
class EventReminderDue(DomainEvent):
    """Phase D: scheduler emits this when a reminder window comes due.

    The notification service subscribes and produces a push + an in-app
    notification row. ``minutes_before`` is the user's configured offset
    (carried for analytics + the UI badge — "in 1 hour: …").
    """

    event_id: str
    user_id: str
    occurrence_at: str
    minutes_before: int
    summary: str
    space_id: str
    occurred_at: datetime = field(default_factory=_now)


# ─── Users ────────────────────────────────────────────────────────────────


@dataclass(slots=True, frozen=True)
class UserStatusChanged(DomainEvent):
    user_id: str
    status: UserStatus | None  # None = status cleared
    occurred_at: datetime = field(default_factory=_now)


@dataclass(slots=True, frozen=True)
class UserProvisioned(DomainEvent):
    user_id: str
    username: str
    is_admin: bool
    occurred_at: datetime = field(default_factory=_now)


@dataclass(slots=True, frozen=True)
class UserDeprovisioned(DomainEvent):
    user_id: str
    username: str
    occurred_at: datetime = field(default_factory=_now)


# ─── Online status (session presence) ─────────────────────────────────────
#
# Orthogonal to physical :class:`PresenceUpdated`: a user can be ``home``
# but offline (no WS session) or ``away`` but online (using the app on the
# go). These events are local-only — never federated — and drive the green
# / amber dot on member avatars.


@dataclass(slots=True, frozen=True)
class UserCameOnline(DomainEvent):
    """First WS session for ``user_id`` opened (was offline → online)."""

    user_id: str
    occurred_at: datetime = field(default_factory=_now)


@dataclass(slots=True, frozen=True)
class UserWentIdle(DomainEvent):
    """Every open session has been idle ≥ ``IDLE_AFTER`` (online → idle)."""

    user_id: str
    last_active_at: datetime
    occurred_at: datetime = field(default_factory=_now)


@dataclass(slots=True, frozen=True)
class UserResumedActive(DomainEvent):
    """At least one session became active again (idle → online)."""

    user_id: str
    occurred_at: datetime = field(default_factory=_now)


@dataclass(slots=True, frozen=True)
class UserWentOffline(DomainEvent):
    """Last WS session for ``user_id`` closed (online/idle → offline).

    ``last_seen_at`` is the timestamp persisted to ``users.last_seen_at``
    so the UI can render "Last seen 2 h ago" after a server restart.
    """

    user_id: str
    last_seen_at: datetime
    occurred_at: datetime = field(default_factory=_now)


@dataclass(slots=True, frozen=True)
class UserProfileUpdated(DomainEvent):
    """Display-name / bio / picture edit on a local user (§23 profile).

    ``picture_hash`` is the new cache-busting digest (None when the
    picture was cleared). ``picture_webp`` carries the bytes so the
    federation-outbound layer can fan them to paired peers; WS
    broadcasts drop it and send only the hash so the frame stays small.

    ``handle`` carries the public @handle so a ``set_handle`` edit can
    federate via USER_UPDATED like any other profile change. Defaulted
    ``None`` so the other publishers (display_name/bio/picture edits,
    renames) that don't touch the handle still construct unchanged.
    """

    user_id: str
    username: str
    display_name: str
    bio: str | None
    picture_hash: str | None
    picture_webp: bytes | None = None
    handle: str | None = None
    occurred_at: datetime = field(default_factory=_now)


@dataclass(slots=True, frozen=True)
class SpaceMemberProfileUpdated(DomainEvent):
    """Per-space override changed (display_name or picture; §4.1.6).

    Same ``picture_webp`` discipline as :class:`UserProfileUpdated`.
    """

    space_id: str
    user_id: str
    space_display_name: str | None
    picture_hash: str | None
    picture_webp: bytes | None = None
    occurred_at: datetime = field(default_factory=_now)
    #: ``None`` on local origination; the sending household's instance id
    #: when a change applied from another household (live
    #: ``SPACE_MEMBER_PROFILE_UPDATED`` inbound, or a §25.6 catch-up) is
    #: re-published so local clients hear about it — the federation
    #: outbound never fans those back out.
    origin_instance_id: str | None = None


# ─── Gallery (§23.119) ────────────────────────────────────────────────────


@dataclass(slots=True, frozen=True)
class GalleryAlbumCreated(DomainEvent):
    album_id: str
    space_id: str | None
    owner_id: str
    occurred_at: datetime = field(default_factory=_now)
    #: ``None`` on local origination; the sending household's instance
    #: id when a federation inbound handler re-publishes a change it
    #: applied — the outbound bridge never federates those back.
    origin_instance_id: str | None = None


@dataclass(slots=True, frozen=True)
class GalleryAlbumUpdated(DomainEvent):
    """An album's name / description / cover changed."""

    album_id: str
    space_id: str | None
    occurred_at: datetime = field(default_factory=_now)
    #: ``None`` on local origination; the sending household's instance
    #: id when a federation inbound handler re-publishes a change it
    #: applied — the outbound bridge never federates those back.
    origin_instance_id: str | None = None


@dataclass(slots=True, frozen=True)
class GalleryAlbumDeleted(DomainEvent):
    album_id: str
    space_id: str | None
    occurred_at: datetime = field(default_factory=_now)
    #: The deleted album's owner — lets a receiver that does not hold the
    #: album yet check an owner-bound id's delete came from its owner.
    owner_id: str | None = None
    #: ``None`` on local origination; the sending household's instance
    #: id when a federation inbound handler re-publishes a change it
    #: applied — the outbound bridge never federates those back.
    origin_instance_id: str | None = None


@dataclass(slots=True, frozen=True)
class GalleryItemUploaded(DomainEvent):
    item_id: str
    album_id: str
    item_type: str  # 'photo' | 'video'
    uploader: str
    #: Scope for realtime fan-out: the space id for a space album, else
    #: None (household album). Lets the WS layer route to space members
    #: only, never the whole household.
    space_id: str | None = None
    occurred_at: datetime = field(default_factory=_now)
    #: ``None`` on local origination; the sending household's instance
    #: id when a federation inbound handler re-publishes a change it
    #: applied — the outbound bridge never federates those back.
    origin_instance_id: str | None = None


@dataclass(slots=True, frozen=True)
class GalleryItemSynced(DomainEvent):
    """A space gallery item was inserted by a §25.6 sync stream.

    Not :class:`GalleryItemUploaded`: catch-up history notifies, broadcasts
    and fans out nothing. Its one consumer is the parent-wait buffer
    (:class:`~socialhome.federation.pending_parent_buffer.PendingParentBuffer`),
    which replays the edits and deletes held for this item. Published only
    when the row was really inserted — never for a redelivered item."""

    item_id: str
    album_id: str
    space_id: str
    occurred_at: datetime = field(default_factory=_now)


@dataclass(slots=True, frozen=True)
class GalleryItemsAdded(DomainEvent):
    """One upload batch (D9): someone added ``photos`` photos and
    ``videos`` videos to one album, then went quiet.

    Never published by a request: :class:`~socialhome.services.
    gallery_upload_batcher.GalleryUploadBatcher` coalesces the
    :class:`GalleryItemUploaded` events of the same uploader and album
    on the server, so a holiday of 80 photos is one event — and one
    notification row — not 80. Local only: it never federates (a member
    household batches its own copy of a space upload)."""

    album_id: str
    uploader: str
    photos: int
    videos: int
    #: The space id for a space album, else None (household album).
    space_id: str | None = None
    occurred_at: datetime = field(default_factory=_now)

    @property
    def count(self) -> int:
        return self.photos + self.videos


@dataclass(slots=True, frozen=True)
class GalleryItemsShared(DomainEvent):
    """Someone shared a copy of ``photos`` + ``videos`` of *uploader*'s
    household photos (gallery D8) — one event per share action and
    uploader, never for the sharer's own photos.

    ``target`` is ``feed`` / ``space`` / ``chat``; ``space_id`` names the
    space for ``space``. ``album_id`` is the household album of the first
    shared photo (where the row opens). Local only: it never federates,
    and it never names a private album (only its uploader shares from
    one, so it never raises this)."""

    share_id: str
    sharer: str
    uploader: str
    photos: int
    videos: int
    target: str
    album_id: str
    space_id: str | None = None
    occurred_at: datetime = field(default_factory=_now)

    @property
    def count(self) -> int:
        return self.photos + self.videos


@dataclass(slots=True, frozen=True)
class GalleryPrivateAlbumTrashed(DomainEvent):
    """A household admin put someone's private album (D7) in the trash —
    its owner is told ("An admin put your private album in the trash"),
    so a teen knows. ``count`` is how many photos and videos went with it;
    the owner may bring it back for 30 days. Local only: never federates."""

    album_id: str
    owner_id: str
    admin_user_id: str
    count: int
    occurred_at: datetime = field(default_factory=_now)


@dataclass(slots=True, frozen=True)
class GalleryItemDeleted(DomainEvent):
    item_id: str
    album_id: str
    space_id: str | None = None
    occurred_at: datetime = field(default_factory=_now)
    #: ``None`` on local origination; the sending household's instance
    #: id when a federation inbound handler re-publishes a change it
    #: applied — the outbound bridge never federates those back.
    origin_instance_id: str | None = None


@dataclass(slots=True, frozen=True)
class GalleryItemRestored(DomainEvent):
    """A household photo or video came back from the trash (migration
    0139) — by a restore, or by uploading the same file again. Household
    only: a space item has no trash."""

    item_id: str
    album_id: str
    occurred_at: datetime = field(default_factory=_now)


@dataclass(slots=True, frozen=True)
class GalleryItemUpdated(DomainEvent):
    """A photo or video got a new caption or date, or moved to another
    album (``from_album_id`` is the album it left; ``None`` when it
    stayed). A household item, or (v_79) a space item — ``space_id`` set —
    moved only between albums of its own space."""

    item_id: str
    album_id: str
    from_album_id: str | None = None
    occurred_at: datetime = field(default_factory=_now)
    space_id: str | None = None
    #: Who made the change — named as ``actor_user_id`` on the
    #: ``SPACE_GALLERY_ITEM_UPDATED`` it federates as.
    actor_user_id: str | None = None
    #: ``None`` on local origination; the sending household's instance id
    #: when a federation inbound handler re-publishes a change it applied —
    #: the outbound bridge never federates those back.
    origin_instance_id: str | None = None


# ─── Bazaar events (§9, §23.15) ──────────────────────────────────────────


@dataclass(slots=True, frozen=True)
class BazaarBidPlaced(DomainEvent):
    """A bidder placed (or updated) a bid on a listing.

    ``new_end_time`` is the listing's ``end_time`` after any anti-snipe
    extension has been applied — the WS broadcast carries it so the
    countdown UI updates immediately.
    """

    listing_post_id: str
    seller_user_id: str
    bidder_user_id: str
    amount: int
    new_end_time: str
    #: Bid row id — minted by the bidder's instance and federated as-is
    #: so all members converge on a single canonical id per bid (F7).
    bid_id: str = ""
    space_id: str | None = None
    message: str | None = None
    #: Set instead of ``bid_id`` for an offer on a fixed-price / negotiable
    #: listing (``bazaar_offers``, v_73) — it goes to the seller's household
    #: only, never to the whole space like a bid.
    offer_id: str = ""
    #: Set when federation inbound applied it, so the outbound bridge does
    #: not echo the peer's own bid / offer back.
    origin_instance_id: str | None = None
    occurred_at: datetime = field(default_factory=_now)


@dataclass(slots=True, frozen=True)
class BazaarOfferAccepted(DomainEvent):
    """A seller accepted an offer (or auction closed with a winner)."""

    listing_post_id: str
    seller_user_id: str
    buyer_user_id: str
    price: int
    #: Bid row id that was accepted (F7) — receivers mirror the same
    #: accepted=True flag onto their local row.
    bid_id: str = ""
    space_id: str | None = None
    #: The accepted ``bazaar_offers`` row (v_73), instead of ``bid_id``.
    offer_id: str = ""
    #: Set by federation inbound — the outbound bridge never echoes it.
    origin_instance_id: str | None = None
    occurred_at: datetime = field(default_factory=_now)


@dataclass(slots=True, frozen=True)
class BazaarListingExpired(DomainEvent):
    """An auction passed its ``end_time`` and was closed."""

    listing_post_id: str
    seller_user_id: str
    final_status: str  # "sold" | "expired"
    occurred_at: datetime = field(default_factory=_now)


@dataclass(slots=True, frozen=True)
class BazaarListingCreated(DomainEvent):
    """A new listing + parent space post were just persisted together."""

    listing_post_id: str
    space_id: str
    seller_user_id: str
    mode: str
    title: str
    occurred_at: datetime = field(default_factory=_now)


@dataclass(slots=True, frozen=True)
class BazaarListingUpdated(DomainEvent):
    """Seller edited a mutable field (title, description, end_time, …)."""

    listing_post_id: str
    seller_user_id: str
    occurred_at: datetime = field(default_factory=_now)


@dataclass(slots=True, frozen=True)
class BazaarListingFaqChanged(DomainEvent):
    """One entry of a listing's questions and answers was added, edited or
    removed (v_75) — by this household's seller, or taken from the
    seller's household (``origin_instance_id`` set, never sent on)."""

    space_id: str
    seller_user_id: str
    entry: BazaarFaqEntry
    origin_instance_id: str | None = None
    occurred_at: datetime = field(default_factory=_now)


@dataclass(slots=True, frozen=True)
class BazaarListingCancelled(DomainEvent):
    """Seller pulled the listing before any terminal resolution."""

    listing_post_id: str
    seller_user_id: str
    occurred_at: datetime = field(default_factory=_now)


@dataclass(slots=True, frozen=True)
class BazaarOfferRejected(DomainEvent):
    """Seller explicitly declined a bid or an offer."""

    listing_post_id: str
    seller_user_id: str
    bidder_user_id: str
    bid_id: str
    #: The seller's words (≤ 280 characters) — for the bidder / offerer
    #: only: it crosses households to theirs alone, sealed. Never in a push.
    reason: str | None = None
    space_id: str | None = None
    #: The rejected ``bazaar_offers`` row (v_73); empty for a bid.
    offer_id: str = ""
    #: Set by federation inbound — the outbound bridge never echoes it.
    origin_instance_id: str | None = None
    occurred_at: datetime = field(default_factory=_now)


@dataclass(slots=True, frozen=True)
class BazaarBidWithdrawn(DomainEvent):
    """Bidder withdrew a pending OFFER (or non-winning auction bid)."""

    listing_post_id: str
    seller_user_id: str
    bidder_user_id: str
    bid_id: str
    space_id: str | None = None
    #: The withdrawn ``bazaar_offers`` row (v_73); empty for a bid.
    offer_id: str = ""
    #: Set by federation inbound — the outbound bridge never echoes it.
    origin_instance_id: str | None = None
    occurred_at: datetime = field(default_factory=_now)


# ─── Shopping list (§23.120) — local household only, no federation ─────
#
# The shopping list is intentionally a local-household feature:
# short-lived, low-signal items that don't benefit from cross-household
# sync. These events feed the WebSocket fan-out only.


@dataclass(slots=True, frozen=True)
class ShoppingItemAdded(DomainEvent):
    """Someone added a new item to the household shopping list."""

    item_id: str
    text: str
    created_by: str
    created_at: str
    store: str | None = None
    occurred_at: datetime = field(default_factory=_now)


@dataclass(slots=True, frozen=True)
class ShoppingItemToggled(DomainEvent):
    """An item's completed state flipped (check / uncheck)."""

    item_id: str
    completed: bool
    occurred_at: datetime = field(default_factory=_now)


@dataclass(slots=True, frozen=True)
class ShoppingItemUpdated(DomainEvent):
    """An item's text or store was edited (inline-edit / wizard).

    Carries the full post-edit values so the SPA / paired tabs can
    patch their cached row without re-querying.
    """

    item_id: str
    text: str
    store: str | None
    occurred_at: datetime = field(default_factory=_now)


@dataclass(slots=True, frozen=True)
class ShoppingItemRemoved(DomainEvent):
    """An item was deleted from the list."""

    item_id: str
    occurred_at: datetime = field(default_factory=_now)


@dataclass(slots=True, frozen=True)
class ShoppingItemsCleared(DomainEvent):
    """All completed items were bulk-cleared; carries the count removed."""

    count: int
    occurred_at: datetime = field(default_factory=_now)


@dataclass(slots=True, frozen=True)
class ShoppingStoresReordered(DomainEvent):
    """The household drag-reordered the shopping-store catalogue.

    ``order`` is the canonical sequence of store names — every other
    SPA tab patches its local store ordering to match.
    """

    order: tuple[str, ...]
    occurred_at: datetime = field(default_factory=_now)


@dataclass(slots=True, frozen=True)
class ShoppingStoreRenamed(DomainEvent):
    """A store row was renamed in the catalogue.

    The rename cascades to every item that referenced ``old_name``;
    receivers should patch both their catalogue and their items'
    ``store`` field in one pass.
    """

    old_name: str
    new_name: str
    occurred_at: datetime = field(default_factory=_now)


@dataclass(slots=True, frozen=True)
class ShoppingStoreDeleted(DomainEvent):
    """A store row was removed from the catalogue.

    All items that referenced this store have already had their
    ``store`` field cleared to ``NULL``; the SPA should mirror that
    locally so the row drops into the "No store" bucket without
    waiting for a re-fetch.
    """

    name: str
    occurred_at: datetime = field(default_factory=_now)


# ─── Presence + notification real-time events (§21, §22) ────────────────


@dataclass(slots=True, frozen=True)
class PresenceUpdated(DomainEvent):
    """A household member's presence changed (state / zone / location).

    Carries only the fields the WS layer needs to fan out — coordinates
    are already 4-dp-truncated by :class:`PresenceService` per §25 GPS
    rule before this event is published.

    ``user_id`` and ``gps_accuracy_m`` are carried alongside the
    household-only ``zone_name`` so the per-space outbound service
    (:mod:`space_location_outbound`) can build a GPS-only payload
    without a second DB hit. Subscribers that target the space-bound
    channel must drop ``zone_name`` — HA zones are household-only data
    (§7.3, §23.8.6).
    """

    username: str
    state: str  # "home" | "away" | "zone" | "unavailable"
    zone_name: str | None = None
    latitude: float | None = None
    longitude: float | None = None
    user_id: str | None = None
    gps_accuracy_m: float | None = None
    updated_at: str | None = None
    #: When the member's place last changed (``presence.located_since``).
    located_since: str | None = None
    occurred_at: datetime = field(default_factory=_now)


@dataclass(slots=True, frozen=True)
class NotificationCreated(DomainEvent):
    """A new notification row exists for ``user_id``.

    The frontend bell uses this to bump its unread badge without
    re-polling. ``link_url`` rides along so the WS frame can render a
    clickable item in the bell panel without a follow-up fetch.

    One row per (user, type, object) while it stays active (D7):
    ``bumped`` is set when the event refreshed an existing row instead of
    adding one — it moves to the top and a client never counts it again.
    ``reopened`` (always with ``bumped``) means that row had been read
    and is unread again: the unread count grew by one, and a
    :class:`NotificationReadChanged` with the new count follows.
    ``silent`` means no push went out and the Home Assistant event bus is
    not told (a chat burst refreshing its unread row).

    ``object_key`` / ``space_id`` / ``params`` are the row's subject and
    render params (0129) — ``params`` is a
    :class:`~socialhome.domain.notification.NotificationParams`.
    """

    user_id: str
    notification_id: str
    type: str
    title: str
    link_url: str | None = None
    bumped: bool = False
    reopened: bool = False
    silent: bool = False
    object_key: str | None = None
    space_id: str | None = None
    params: NotificationParams | None = None
    occurred_at: datetime = field(default_factory=_now)


@dataclass(slots=True, frozen=True)
class NotificationReadChanged(DomainEvent):
    """``user_id``'s unread count changed (read / mark-read / dismiss).

    ``handled`` names the "Needs you" items (their ``object_key``) that
    someone just handled, so every device of ``user_id`` drops them from
    the section — even when the count did not move (the row was read)."""

    user_id: str
    unread_count: int
    occurred_at: datetime = field(default_factory=_now)
    handled: tuple[str, ...] = ()


# ─── Pairing events (§11.9) ──────────────────────────────────────────────


@dataclass(slots=True, frozen=True)
class PairingIntroRelayReceived(DomainEvent):
    """A paired peer asked us to introduce them to ``target_instance_id``."""

    from_instance: str
    target_instance_id: str
    message: str = ""
    occurred_at: datetime = field(default_factory=_now)


@dataclass(slots=True, frozen=True)
class SpaceSyncComplete(DomainEvent):
    """A direct-peer sync session finished streaming (§25.6). ``sync_id``
    names the session, so both sides can free it."""

    space_id: str
    from_instance: str
    sync_id: str = ""
    #: Every chunk the provider counted arrived and applied here
    #: (:class:`~socialhome.federation.sync.space.stream_health.StreamHealth`) —
    #: sent back as ``SPACE_SYNC_COMPLETE {clean}`` so only a clean stream
    #: advances the provider's incremental-sync watermark.
    clean: bool = False
    occurred_at: datetime = field(default_factory=_now)


@dataclass(slots=True, frozen=True)
class SpaceSyncDeferred(DomainEvent):
    """A sync we asked a provider for was not served and must be asked for
    again: the provider refused our ``SPACE_SYNC_BEGIN`` (``reason``: its
    ``too_many_sessions`` / ``node_capacity`` / ``rate_limited``, §25.6
    S-6 / S-8 — only a capacity refusal is asked again shortly), or its
    stream broke off before the end-of-stream sentinel (the
    DataChannel closed under it — the provider restarted; ``reason``
    ``"interrupted"``).

    ``sync_mode`` is what the BEGIN asked for, so a periodic
    (``"incremental"``) sync is asked again as one — never as an
    ``"initial"`` full stream with every media blob. ``sync_id`` names the
    request (the requester's in-flight slot for it is free)."""

    space_id: str
    provider_instance_id: str
    sync_mode: str = "initial"
    sync_id: str = ""
    #: The provider's refusal, or ``"interrupted"`` (cut mid-stream, noticed
    #: on our side — not an answer from the provider).
    reason: str = "too_many_sessions"
    occurred_at: datetime = field(default_factory=_now)


@dataclass(slots=True, frozen=True)
class SpaceChannelActivity(DomainEvent):
    """v_97 — a GFS space's channel ring holds ``unread`` items this
    household has not fetched yet (a heads ping above its cursor; ``0``
    once it caught up). Local only: the realtime layer sends the space's
    members a ``space.activity`` frame (the badge), and the first activity
    after a quiet spell is one contentless "New activity in {space}"
    notification (owner F6)."""

    space_id: str
    unread: int
    occurred_at: datetime = field(default_factory=_now)


@dataclass(slots=True, frozen=True)
class SpaceSyncStateChanged(DomainEvent):
    """What a member sees about a space it does not host changed (up to
    date, catching up, behind, host offline, never — read-time
    ``SpaceSyncStatusService``). Local only: the realtime layer sends the
    space's members a ``space.sync_state`` frame. ``sync`` is the wire
    shape of ``GET /api/spaces/{id}`` ``sync``: ``{state, last_ok_at,
    waiting_to_send, may_be_missing, unsent_posts, page?}``."""

    space_id: str
    sync: dict = field(default_factory=dict)
    occurred_at: datetime = field(default_factory=_now)


@dataclass(slots=True, frozen=True)
class DmHistorySyncComplete(DomainEvent):
    """A peer finished streaming missed DM history for one conversation."""

    conversation_id: str
    from_instance: str
    chunks_received: int = 0
    occurred_at: datetime = field(default_factory=_now)


@dataclass(slots=True, frozen=True)
class ConnectionReachable(DomainEvent):
    """A previously-unreachable peer is answering again.

    Emitted by :class:`AbstractFederationRepo.mark_reachable` only on the
    transition from unreachable → reachable — no noise on every successful
    send.
    """

    instance_id: str
    occurred_at: datetime = field(default_factory=_now)


@dataclass(slots=True, frozen=True)
class ConnectionUnreachable(DomainEvent):
    """A previously-reachable peer just failed to answer.

    Published on the reachable → unreachable transition only (mirrors
    :class:`ConnectionReachable`), so the SPA can flip the peer's dot
    red live instead of waiting for a manual refresh.
    """

    instance_id: str
    occurred_at: datetime = field(default_factory=_now)


@dataclass(slots=True, frozen=True)
class PeerTransportChanged(DomainEvent):
    """A paired peer's federation transport flipped between WebRTC
    DataChannel and HTTPS inbox.

    Published from :class:`socialhome.federation.transport._RtcPeer`
    on every open/close edge. The realtime service re-emits this as
    the ``peer.transport_changed`` WS frame so the Connections page
    can patch the row in place without a refetch.

    ``transport`` is the new effective transport from the perspective
    of outbound delivery — ``"rtc"`` when the DataChannel just opened,
    ``"https"`` when it just closed (the peer remains reachable via
    HTTPS inbox).
    """

    instance_id: str
    transport: Literal["rtc", "https"]
    occurred_at: datetime = field(default_factory=_now)


@dataclass(slots=True, frozen=True)
class LocalHomeLocationUpdated(DomainEvent):
    """The local instance's home GPS coordinates changed.

    Published by :class:`HaAdapter` / :class:`HaosAdapter` on
    startup when the value read from HA Core's ``/api/config``
    differs from the previously-stored value (or on first boot of
    a fresh instance). The federation service subscribes and fans
    out :data:`FederationEventType.LOCAL_HOME_LOCATION_CHANGED` to
    every confirmed peer (gated on
    :data:`FederationCapability.MIN_FOR_HOME_LOCATION_BROADCAST`).
    """

    latitude: float | None
    longitude: float | None
    occurred_at: datetime = field(default_factory=_now)


@dataclass(slots=True, frozen=True)
class PeerHomeChanged(DomainEvent):
    """A confirmed peer's home GPS coordinates changed.

    Published by the inbound handler for
    :data:`FederationEventType.LOCAL_HOME_LOCATION_CHANGED` after
    the :class:`RemoteInstance` row has been updated. The realtime
    service subscribes and re-emits as the ``peer.home_changed`` WS
    frame so the SPA's federation map can patch the pin in place.

    Both ``latitude`` and ``longitude`` are ``None`` when the peer
    has revoked its location (sent a both-null payload) — the SPA
    should clear the pin for that peer in this case.
    """

    instance_id: str
    latitude: float | None
    longitude: float | None
    occurred_at: datetime = field(default_factory=_now)


@dataclass(slots=True, frozen=True)
class PairingIntroReceived(DomainEvent):
    """Target side of §11.9 — a peer has introduced us to a new instance."""

    from_instance: str  # the introducer
    via_instance_id: str  # intermediary
    message: str = ""
    occurred_at: datetime = field(default_factory=_now)


@dataclass(slots=True, frozen=True)
class PairingAcceptReceived(DomainEvent):
    """Initiator side of §11 — peer accepted our QR invite."""

    from_instance: str
    token: str
    verification_code: str = ""
    occurred_at: datetime = field(default_factory=_now)


@dataclass(slots=True, frozen=True)
class PairingConfirmed(DomainEvent):
    """Either side — peer confirmed the SAS; pair is live."""

    instance_id: str
    occurred_at: datetime = field(default_factory=_now)


@dataclass(slots=True, frozen=True)
class PairingAborted(DomainEvent):
    """Either side — peer aborted an in-progress handshake."""

    instance_id: str
    reason: str = ""
    occurred_at: datetime = field(default_factory=_now)


@dataclass(slots=True, frozen=True)
class AutoPairRequestIncoming(DomainEvent):
    """C side of the transitive auto-pair flow (§11 extension).

    The vouching peer's signature has been verified and the envelope
    is queued in :class:`AutoPairInbox`. Admin clicks approve/decline
    — approve completes the pair instantly (no QR/SAS) because B's
    vouch replaces the out-of-band verification step.
    """

    request_id: str
    from_a_id: str
    via_b_id: str
    from_a_display: str
    via_b_display: str
    occurred_at: datetime = field(default_factory=_now)


@dataclass(slots=True, frozen=True)
class AutoPairRequestAnswered(DomainEvent):
    """An admin approved or declined an :class:`AutoPairRequestIncoming`
    (``by_user_id``: who, when known) — it left every admin's "Needs
    you"."""

    request_id: str
    approved: bool
    by_user_id: str | None = None
    occurred_at: datetime = field(default_factory=_now)


@dataclass(slots=True, frozen=True)
class PeerUnpaired(DomainEvent):
    """A pairing was torn down — by the peer (inbound ``UNPAIR``) or by
    our own admin (``DELETE /api/pairing/connections/{id}``) — or our admin
    cancelled a pending one (``DELETE /api/pairing/pending/{id}``)."""

    instance_id: str
    occurred_at: datetime = field(default_factory=_now)


# ─── Remote space-membership events (drive admin UI) ─────────────────────


@dataclass(slots=True, frozen=True)
class RemoteSpaceCreated(DomainEvent):
    """A paired peer created a space; mirrors locally (§13)."""

    space_id: str
    from_instance: str
    occurred_at: datetime = field(default_factory=_now)


@dataclass(slots=True, frozen=True)
class RemoteSpaceDissolved(DomainEvent):
    space_id: str
    occurred_at: datetime = field(default_factory=_now)


@dataclass(slots=True, frozen=True)
class RemoteSpaceMemberBanned(DomainEvent):
    space_id: str
    user_id: str
    banned_by: str | None = None
    occurred_at: datetime = field(default_factory=_now)


@dataclass(slots=True, frozen=True)
class RemoteSpaceInviteReceived(DomainEvent):
    """A peer invited a local user to a remote space (§11.2).

    ``inviter_instance_id`` is the household the invite came from (its
    push names the space only when that household is paired with this
    one, D11); ``space_name`` the name the invite carried, if any."""

    space_id: str
    inviter_user_id: str
    invitee_user_id: str
    occurred_at: datetime = field(default_factory=_now)
    inviter_instance_id: str = ""
    space_name: str | None = None


@dataclass(slots=True, frozen=True)
class SpaceInviteAnswered(DomainEvent):
    """``user_id`` accepted or declined their invite to ``space_id`` (a
    same-household or a cross-household one) — the invite left their
    "Needs you"."""

    space_id: str
    user_id: str
    accepted: bool
    occurred_at: datetime = field(default_factory=_now)


@dataclass(slots=True, frozen=True)
class LocalSpaceInviteCreated(DomainEvent):
    """An admin invited a same-household user to a space — they have
    to accept before they're seated. Pascal asked for parity with the
    cross-household flow ("they should receive a join request like
    all others"); this is the bus signal :class:`RealtimeService`
    listens on to push a ``space.local_invite_received`` WS frame to
    the invitee's session so the inbox banner appears immediately."""

    space_id: str
    invitation_id: str
    invited_user_id: str
    invited_by: str
    occurred_at: datetime = field(default_factory=_now)


@dataclass(slots=True, frozen=True)
class RemoteJoinRequestApproved(DomainEvent):
    """§D2 — applicant side: our remote join-request was approved. The
    applicant-side federation handler publishes this so the space
    service can auto-consume the attached invite token + seat the user.
    """

    request_id: str
    space_id: str
    invite_token: str
    occurred_at: datetime = field(default_factory=_now)


@dataclass(slots=True, frozen=True)
class RemoteJoinRequestDenied(DomainEvent):
    request_id: str
    space_id: str
    occurred_at: datetime = field(default_factory=_now)


@dataclass(slots=True, frozen=True)
class RemoteJoinRequestBusy(DomainEvent):
    """The host of a global space we asked to join through the GFS refused
    the request for capacity — too many requests waiting or arriving — and
    said so ("busy, try again later"). No admin saw it; the person may ask
    again."""

    request_id: str
    space_id: str
    occurred_at: datetime = field(default_factory=_now)


@dataclass(slots=True, frozen=True)
class RemoteSpaceInviteAccepted(DomainEvent):
    """Local record that a remote user accepted our private-space invite
    (§D1b). Drives notifications + UI refresh on the host.

    ``inviter_user_id`` is the local admin who sent the invitation (the
    invitation row's ``invited_by``) — the only person the bell goes to.
    ``invitee_display_name`` is the name the accept carried, if any."""

    space_id: str
    instance_id: str
    invitee_user_id: str
    occurred_at: datetime = field(default_factory=_now)
    inviter_user_id: str = ""
    invitee_display_name: str | None = None


@dataclass(slots=True, frozen=True)
class PeerProtoVersionRaised(DomainEvent):
    """A paired household advertised a higher ``proto_version`` than the
    one we had on file (``INSTANCE_CAPABILITIES_UPDATED``). Lets senders
    catch that household up on what it could not receive before — e.g. the
    host's roster snapshot (v_32)."""

    instance_id: str
    old_version: int
    new_version: int
    occurred_at: datetime = field(default_factory=_now)


@dataclass(slots=True, frozen=True)
class PeerCapabilitiesAdvertised(DomainEvent):
    """A paired household (re-)advertised its capabilities
    (``INSTANCE_CAPABILITIES_UPDATED``) — which it does on every startup, so
    this is the "that household is back" signal. A private-space member that
    gets the link-joined members' items from the host only by catch-up sync
    (v_51) asks for one when its host is back.

    ``keywrap_learned`` (v_54) is ``True`` when this very announcement
    carried a key-wrap key we did not hold yet and it verified bound to the
    household's identity key: the GFS fallback switch then probes for
    shared GFSes at once, instead of waiting for the next discovery round."""

    instance_id: str
    keywrap_learned: bool = False
    #: The household's own GFS fallback switch as it announced it (v_54):
    #: ``False`` — it switched off, so our relay routes to it lead into a
    #: closed gate and are dropped; ``None`` — it did not say (older build,
    #: or not a directly paired household).
    peer_gfs_relay: bool | None = None
    occurred_at: datetime = field(default_factory=_now)


@dataclass(slots=True, frozen=True)
class SpaceRemoteSeatEnded(DomainEvent):
    """A remote member's seat in this household's roster mirror just ended
    — removed by the host here (``remove_remote_member``) or tombstoned by
    authority-signed roster gossip (they left, or were removed). The game
    tables this household hosts in the space take them out (v_77)."""

    space_id: str
    instance_id: str
    user_id: str
    occurred_at: datetime = field(default_factory=_now)


@dataclass(slots=True, frozen=True)
class SpaceRemoteSeatLive(DomainEvent):
    """A remote member's seat just became live in this household's roster
    mirror (``space_remote_members``) — seated by an accept / redeem, or
    learned from authority-signed roster gossip or snapshot.

    Releases the space writes held for that user or that household while
    their seat had not reached us (:class:`~socialhome.federation
    .pending_seat_buffer.PendingSeatBuffer`)."""

    space_id: str
    instance_id: str
    user_id: str
    occurred_at: datetime = field(default_factory=_now)


@dataclass(slots=True, frozen=True)
class SpaceAdminAuthorityRevoked(DomainEvent):
    """On the household that HOSTS a space: someone's ability to sign for
    the space as an admin may just have ended (v_44).

    ``instance_id`` names a household whose admin seat was just demoted,
    removed, banned or tombstoned by roster gossip — the rotation service
    re-checks whether it still holds any admin seat and, if not (and
    delegation is on), rotates the space authority key. ``None`` means
    ``delegated_admin_authority`` was just turned OFF: every seed ever
    shared is now unauthorized, so the key rotates unconditionally."""

    space_id: str
    instance_id: str | None = None
    occurred_at: datetime = field(default_factory=_now)


@dataclass(slots=True, frozen=True)
class SpaceAdminSeedStored(DomainEvent):
    """On a household that does NOT host the space: the owner's (or an
    inviting delegated admin's) ``SPACE_ADMIN_KEY_SHARE`` was accepted and
    the space's signing seed stored — this household can now stand in for
    the host. Local only; the GFS-needed bell
    (:class:`~socialhome.services.space_gfs_needed_service.SpaceGfsNeededService`)
    re-checks the space's GFSs on it."""

    space_id: str
    occurred_at: datetime = field(default_factory=_now)


@dataclass(slots=True, frozen=True)
class SpaceAdminSeedsRetiredAfterRestore(DomainEvent):
    """The owner household was restored from a backup or Recovery Kit and a
    space it hosts rotated its authority key WITHOUT re-sharing the new
    seed (v_44). The restored roster may name admins that were revoked since
    the backup, so delegated authority comes back only when the owner
    re-confirms its admins (the next promote or delegation toggle shares)."""

    space_id: str
    occurred_at: datetime = field(default_factory=_now)


@dataclass(slots=True, frozen=True)
class SpaceDelegationBlocked(DomainEvent):
    """No admin household of a space this household owns can get the
    space's signing seed right now (D1, owner decision 2026-11-15): a GFS the
    space is listed on can't take a new space key, or couldn't be reached to
    prove it can. Told to the owner so delegated admin never fails silently;
    the next share after that GFS proves it goes out as usual."""

    space_id: str
    occurred_at: datetime = field(default_factory=_now)


@dataclass(slots=True, frozen=True)
class SpaceAuthorityEchoDue(DomainEvent):
    """A member household just learned something its space owner must hear
    now rather than on the next periodic sync (v_46): the owner's
    post-restore bundle replaced an epoch BELOW the one this household held,
    so the owner forgot a rotation. The sync scheduler answers with a
    ``SPACE_SYNC_BEGIN`` to the owner carrying the authority epoch echo."""

    space_id: str
    owner_instance_id: str
    occurred_at: datetime = field(default_factory=_now)


@dataclass(slots=True, frozen=True)
class SpaceInviterReproofDue(DomainEvent):
    """A member household a delegated admin invited just took the owner's
    rotation of the space key: that admin proved the seed of the OLD key,
    so it stops acting as host here (``federation/host_equivalence.py``)
    until its §25.6 sentinel carries a proof for the new one. The sync
    scheduler answers with an incremental ``SPACE_SYNC_BEGIN`` to it now
    rather than at the next periodic tick."""

    space_id: str
    inviter_instance_id: str
    occurred_at: datetime = field(default_factory=_now)


@dataclass(slots=True, frozen=True)
class RemoteSpaceInviteDeclined(DomainEvent):
    """Mirror of :class:`RemoteSpaceInviteAccepted` for the decline path."""

    space_id: str
    instance_id: str
    invitee_user_id: str
    occurred_at: datetime = field(default_factory=_now)
    inviter_user_id: str = ""


@dataclass(slots=True, frozen=True)
class RemoteSpaceMemberRemoved(DomainEvent):
    """The host removed us from a remote private space (§D1b)."""

    space_id: str
    instance_id: str
    user_id: str
    occurred_at: datetime = field(default_factory=_now)


# ─── DM events (drive push notifications + WS fan-out) ──────────────────


@dataclass(slots=True, frozen=True)
class DmMessageCreated(DomainEvent):
    """A new DM landed in a conversation.

    ``recipient_user_ids`` lists every participant except the sender —
    the push service iterates over them, applying the §25.3 redaction
    rule (title only, body omitted).

    ``content`` is the plaintext body — local-only (§25.3 only applies
    to push payloads and federation envelopes; the in-process event bus
    is trusted). The search service uses it for FTS5 indexing; the
    push service ignores it.
    """

    conversation_id: str
    message_id: str
    sender_user_id: str
    sender_display_name: str
    recipient_user_ids: tuple[str, ...]
    content: str = ""
    message_type: str = "text"
    media_url: str | None = None
    #: v_3 media metadata. Populated for ``image`` / ``video`` /
    #: ``file`` messages; ``None`` everywhere else. The realtime
    #: layer surfaces these on the ``dm.message`` WS frame so the
    #: optimistic-bubble reconcile keeps the filename + size on
    #: the receiver's bubble (the bubble's render branches on
    #: ``mime_type`` / ``file_name``).
    file_name: str | None = None
    mime_type: str | None = None
    file_size_bytes: int | None = None
    reply_to_id: str | None = None
    occurred_at: datetime = field(default_factory=_now)
    #: @-mentions in ``content`` resolved against the conversation's seats
    #: on this household
    #: (:class:`~socialhome.services.dm_mentions.DmMentionResolver`).
    #: Drives the ``dm_mention`` bell and the group ``mentions`` level.
    #: Never on the wire; never contains ``@here``.
    mentions: tuple[Mention, ...] = ()
    #: Set (``"household"`` / ``"space"``) when the conversation is a
    #: system chat — not a DM, so DM-only consumers (the HA
    #: ``socialhome.dm_received`` event) skip it. ``None`` for a DM.
    system_scope: str | None = None
    #: The household a space-chat message arrived from (inbound
    #: ``SPACE_CHAT_MESSAGE_CREATED`` / catch-up); ``None`` when it was
    #: written here. The space-chat outbound never re-broadcasts an event
    #: that carries it (echo guard).
    origin_instance_id: str | None = None


@dataclass(slots=True, frozen=True)
class DmMessageUpdated(DomainEvent):
    """A DM's ``content`` was updated in place.

    Fires for voice-note transcripts and for a sender's text edit
    (:meth:`DmService.edit_message` locally, a re-fanned ``DM_MESSAGE``
    carrying ``edited_at`` inbound). The transcript paths:

    1. **Sender-side STT patch.** Right after the audio bubble is
       persisted with empty ``content``, the dm service runs the
       sender's ``adapter.stt`` on the blob; when the transcript is
       ready it patches the row and emits this event. The recipient's
       open thread tab swaps the "Transcribing…" placeholder for the
       transcript line.
    2. **Receiver-side fallback.** If a remote sender shipped audio
       without a transcript (their STT failed or wasn't configured),
       the local ``AudioTranscriptScheduler`` runs the recipient's own
       STT and patches the row the same way.

    ``recipient_user_ids`` covers every other participant in the
    conversation — the realtime layer fans the
    ``dm.message_updated`` WS frame out to all of them.
    """

    conversation_id: str
    message_id: str
    sender_user_id: str
    recipient_user_ids: tuple[str, ...]
    content: str
    edited_at: datetime
    occurred_at: datetime = field(default_factory=_now)
    #: A sender's edit: the @-mentions it newly adds (see
    #: :attr:`PostEdited.new_mentions`). Empty for transcript patches.
    new_mentions: tuple[Mention, ...] = ()
    #: The sender's name for a mention bell ("{name} mentioned you …").
    sender_display_name: str | None = None
    #: Inbound space-chat edit: the household it came from (echo guard,
    #: see :attr:`DmMessageCreated.origin_instance_id`). ``None`` locally.
    origin_instance_id: str | None = None
    #: ``True`` for a sender's edit (not a transcript patch) — the only
    #: kind the space-chat outbound federates.
    is_edit: bool = False


@dataclass(slots=True, frozen=True)
class DmMessageDeleted(DomainEvent):
    """A conversation message was deleted (soft: content cleared).

    Published by :meth:`DmService.delete_message` and by the inbound
    space-chat delete. The space-chat outbound federates a local one as
    ``SPACE_CHAT_MESSAGE_DELETED``; ``actor_user_id`` differs from
    ``sender_user_id`` for a moderator's delete.
    """

    conversation_id: str
    message_id: str
    sender_user_id: str
    actor_user_id: str
    system_scope: str | None = None
    #: Inbound: the household it came from (echo guard). ``None`` locally.
    origin_instance_id: str | None = None
    #: Local members whose open threads drop the bubble (``dm.message_deleted``)
    #: and whose bell clears when nothing unread is left — the actor's own
    #: other sessions included.
    recipient_user_ids: tuple[str, ...] = ()
    occurred_at: datetime = field(default_factory=_now)


@dataclass(slots=True, frozen=True)
class DmMessageReactionChanged(DomainEvent):
    """A reaction was added or removed on a DM message.

    Fans out a ``dm.message_reaction`` WS frame to every member of
    the conversation so open threads update their reaction strip
    in lockstep. The federation outbound path is handled separately
    in :meth:`DmService.add_reaction` / :meth:`DmService.remove_reaction`
    via ``DM_MESSAGE_REACTION`` envelopes.
    """

    conversation_id: str
    message_id: str
    user_id: str
    emoji: str
    action: str  # "add" | "remove"
    recipient_user_ids: tuple[str, ...]
    occurred_at: datetime = field(default_factory=_now)
    #: Inbound space-chat reaction: the household it came from (echo
    #: guard). ``None`` locally.
    origin_instance_id: str | None = None


@dataclass(slots=True, frozen=True)
class DmConversationCreated(DomainEvent):
    """A new DM / group DM was created.

    Drives WS fan-out so every participant's open inbox tab refreshes
    immediately — without it, a brand-new DM stays invisible to the
    recipient until they reload the page.

    ``member_user_ids`` covers everyone, *including* the creator: their
    other open sessions need the frame too (mobile + desktop on the
    same account is a routine pattern in the household OS).

    For a group it also fires when people are added later: then
    ``member_user_ids`` are the people just added and ``creator_user_id``
    is who added them (empty when the roster came from the group's
    authority household, which does not say who).
    """

    conversation_id: str
    conversation_type: str  # "dm" | "group_dm"
    name: str | None
    creator_user_id: str
    member_user_ids: tuple[str, ...]
    occurred_at: datetime = field(default_factory=_now)


@dataclass(slots=True, frozen=True)
class DmGroupRosterChanged(DomainEvent):
    """A group conversation's member list or name changed here (v_37).

    Emitted after a membership snapshot was applied — locally by the
    authority household, or from its ``DM_GROUP_ROSTER``. Drives a
    ``dm.group.updated`` WS frame so open threads refresh their roster.
    ``notify_user_ids`` holds the local members before *and* after the
    change, so a removed member's open tab learns it is out.
    """

    conversation_id: str
    name: str | None
    notify_user_ids: tuple[str, ...]
    occurred_at: datetime = field(default_factory=_now)


# ─── Calls (§26) — local only, never federated ──────────────────────────


@dataclass(slots=True, frozen=True)
class CallRinging(DomainEvent):
    """A call started ringing for local people here (§26.2): a call placed
    on this household, or a ``CALL_OFFER`` from a peer. Drives the
    ``call_incoming`` push (no Notifications row)."""

    call_id: str
    conversation_id: str
    caller_user_id: str
    callee_user_ids: tuple[str, ...]
    call_type: str = "audio"
    occurred_at: datetime = field(default_factory=_now)


@dataclass(slots=True, frozen=True)
class CallMissed(DomainEvent):
    """Nobody picked up (§26.8): it rang out (the stale-call sweep) or the
    caller hung up before anyone answered. ``callee_user_ids`` are the
    people it rang for who neither answered nor declined. Drives the
    ``call_missed`` row + push."""

    call_id: str
    conversation_id: str
    caller_user_id: str
    callee_user_ids: tuple[str, ...]
    occurred_at: datetime = field(default_factory=_now)


@dataclass(slots=True, frozen=True)
class CallRingStopped(DomainEvent):
    """A call stopped ringing for these people **without** being missed:
    they answered it, declined it, or the caller withdrew their invite
    after someone else picked up. Drives withdrawing the ringing push from
    their devices (a missed call replaces it via :class:`CallMissed`
    instead)."""

    call_id: str
    conversation_id: str
    user_ids: tuple[str, ...]
    occurred_at: datetime = field(default_factory=_now)


# ─── Page events (drive FTS5 indexing + conflict bookkeeping) ────────────


@dataclass(slots=True, frozen=True)
class PageCreated(DomainEvent):
    page_id: str
    space_id: str | None
    title: str
    content: str
    #: The user who made this write (v_42) — federated inside the sealed
    #: payload so receivers judge it against the space's access level.
    #: Empty for a write applied from a peer, or one nobody made.
    actor_user_id: str = ""
    #: v_48: the host's canonical-version fields (``seq``, ``version_hash``,
    #: ``conflict``, ``sequenced`` …) — set only by the space's host; the
    #: outbound broadcasts them to v_48 members.
    canonical: dict | None = None
    #: v_48: a member's local draft, sent to the host as a proposal by the
    #: forwarder — never broadcast.
    proposal: bool = False
    #: v_48: a last-write-wins create from a household that does not (yet)
    #: see its host as v_48 still says it is a create (``base_seq: 0``), so
    #: a v_48 host sequences it as one.
    base: dict | None = None
    #: v_82, the host only: the files (``api/media/…``) the page showed
    #: before this version — the outbound ships only the new ones. Never on
    #: the wire.
    shown_before: tuple[str, ...] = ()
    occurred_at: datetime = field(default_factory=_now)


@dataclass(slots=True, frozen=True)
class PageUpdated(DomainEvent):
    page_id: str
    space_id: str | None
    title: str
    content: str
    #: The user who made this write (v_42) — federated inside the sealed
    #: payload so receivers judge it against the space's access level.
    #: Empty for a write applied from a peer, or one nobody made.
    actor_user_id: str = ""
    #: v_48: the host's canonical-version fields (``seq``, ``version_hash``,
    #: ``conflict``, ``sequenced`` …) — set only by the space's host; the
    #: outbound broadcasts them to v_48 members.
    canonical: dict | None = None
    #: v_48: a member's local draft, sent to the host as a proposal by the
    #: forwarder — never broadcast.
    proposal: bool = False
    #: v_48: a last-write-wins update from a household that does not (yet)
    #: see its host as v_48 still names the version it was made from
    #: (``base_seq`` / ``base_hash``), so a v_48 host merges it instead of
    #: letting a delayed copy overwrite newer edits.
    base: dict | None = None
    #: v_82, the host only: the files (``api/media/…``) the page showed
    #: before this version — the outbound ships only the new ones. Never on
    #: the wire.
    shown_before: tuple[str, ...] = ()
    occurred_at: datetime = field(default_factory=_now)


@dataclass(slots=True, frozen=True)
class PageProposalSettled(DomainEvent):
    """The host answered one of this household's page proposals (v_48):
    ``applied`` (sequenced — merged, fast-forwarded or kept as a conflict
    side) or ``refused`` with a ``reason`` (``access`` / ``archived`` /
    ``gone`` / ``rate_limited`` / ``bad_base``). The forwarder sends the
    next draft; the WS ``page.sequenced`` frame updates an open viewer."""

    page_id: str
    space_id: str
    proposal_hash: str
    outcome: str
    reason: str | None = None
    #: The host's ``seq`` that answered it (0: unknown).
    seq: int = 0
    occurred_at: datetime = field(default_factory=_now)


@dataclass(slots=True, frozen=True)
class PageDeleted(DomainEvent):
    page_id: str
    space_id: str | None = None
    #: The user who made this write (v_42) — federated inside the sealed
    #: payload so receivers judge it against the space's access level.
    #: Empty for a write applied from a peer, or one nobody made.
    actor_user_id: str = ""
    occurred_at: datetime = field(default_factory=_now)


@dataclass(slots=True, frozen=True)
class PageEditLockAcquired(DomainEvent):
    """Fired when an editor takes an edit lock (§23.72).

    ``RealtimeService`` broadcasts this to the household (or space
    members, if the page is space-scoped) as a ``page.editing`` WS
    event so every open Pages viewer can disable its "Edit" button.
    """

    page_id: str
    space_id: str | None
    locked_by: str
    lock_expires_at: str
    occurred_at: datetime = field(default_factory=_now)


@dataclass(slots=True, frozen=True)
class PageEditLockReleased(DomainEvent):
    """Fired when the lock is released or expires (§23.72)."""

    page_id: str
    space_id: str | None
    occurred_at: datetime = field(default_factory=_now)


@dataclass(slots=True, frozen=True)
class PageConflictEmitted(DomainEvent):
    """Fired when a save collides with a concurrent edit (§4.4.4.1).

    Broadcast as a ``page.conflict`` WS event so the editor that's
    about to save sees the opposing body in real time rather than on
    the next PATCH round-trip.
    """

    page_id: str
    space_id: str | None
    theirs: str
    theirs_by: str
    #: Recorded from another household's concurrent edit (v_48) — the page
    #: now holds an open conflict; an open viewer refetches it.
    federated: bool = False
    occurred_at: datetime = field(default_factory=_now)


# ─── Sticky notes (§19) ──────────────────────────────────────────────────


@dataclass(slots=True, frozen=True)
class StickyCreated(DomainEvent):
    """A new sticky note was added (household or space-scoped).

    :class:`RealtimeService` broadcasts this as a ``sticky.created`` WS
    event — scoped to ``space_id`` members when set, household-wide
    otherwise.
    """

    sticky_id: str
    space_id: str | None
    author: str
    content: str
    color: str
    position_x: float
    position_y: float
    #: The user who made this write (v_42) — federated inside the sealed
    #: payload so receivers judge it against the space's access level.
    #: Empty for a write applied from a peer, or one nobody made.
    actor_user_id: str = ""
    occurred_at: datetime = field(default_factory=_now)


@dataclass(slots=True, frozen=True)
class StickyUpdated(DomainEvent):
    """Content / position / color change on a sticky."""

    sticky_id: str
    space_id: str | None
    content: str
    color: str
    position_x: float
    position_y: float
    #: The user who made this write (v_42) — federated inside the sealed
    #: payload so receivers judge it against the space's access level.
    #: Empty for a write applied from a peer, or one nobody made.
    actor_user_id: str = ""
    occurred_at: datetime = field(default_factory=_now)


@dataclass(slots=True, frozen=True)
class StickyDeleted(DomainEvent):
    """A sticky was removed. Only ``sticky_id`` + ``space_id`` travel —
    peers clear the row locally."""

    sticky_id: str
    space_id: str | None
    #: The user who made this write (v_42) — federated inside the sealed
    #: payload so receivers judge it against the space's access level.
    #: Empty for a write applied from a peer, or one nobody made.
    actor_user_id: str = ""
    occurred_at: datetime = field(default_factory=_now)


# ─── Space membership (§23.48 / §23.52) ──────────────────────────────────


@dataclass(slots=True, frozen=True)
class SpaceMemberJoined(DomainEvent):
    """A user is now a member (via invite accept, join approval, or add)."""

    space_id: str
    user_id: str
    role: str = "member"
    occurred_at: datetime = field(default_factory=_now)
    #: Seated automatically as a member of the household (a household-tier
    #: space seats every local user) rather than by joining. Subscribers
    #: that announce a join ("X joined") skip it — creating a household
    #: space for N people must not send N² notifications.
    automatic: bool = False


@dataclass(slots=True, frozen=True)
class SpaceMemberLeft(DomainEvent):
    """A user left the space or was removed (not banned)."""

    space_id: str
    user_id: str
    occurred_at: datetime = field(default_factory=_now)
    #: The seat's role before it went — a follower's leaving is news to the
    #: members only (owner decision 13). ``None`` (unknown) is treated as a
    #: follower's: fail closed.
    role: str | None = None


@dataclass(slots=True, frozen=True)
class SpaceContentKeyImported(DomainEvent):
    """A new space content key landed in ``space_keys`` (#122).

    Fires from :meth:`SpaceContentEncryption.import_key` so the
    :class:`PendingDecryptsCache` can drain any sync chunks /
    SEALED-sender envelopes that arrived ahead of their key. The
    classic case is a §25.6 sync chunk that landed while the §D1b
    accept was still in flight — the chunk's epoch isn't known yet,
    decrypt fails, the chunk gets stashed; this event fires when
    the matching ``apply_space_content_key_from_metadata`` runs and
    the stashed chunk is replayed.
    """

    space_id: str
    epoch: int
    occurred_at: datetime = field(default_factory=_now)


@dataclass(slots=True, frozen=True)
class SpaceJoinRequested(DomainEvent):
    """A user submitted a request to join a ``join_mode='request'`` space."""

    space_id: str
    user_id: str
    request_id: str
    message: str | None = None
    occurred_at: datetime = field(default_factory=_now)


@dataclass(slots=True, frozen=True)
class SpaceJoinApproved(DomainEvent):
    """An admin approved a pending join request."""

    space_id: str
    user_id: str
    request_id: str
    approved_by: str
    occurred_at: datetime = field(default_factory=_now)


@dataclass(slots=True, frozen=True)
class SpaceJoinDenied(DomainEvent):
    space_id: str
    user_id: str
    request_id: str
    denied_by: str
    occurred_at: datetime = field(default_factory=_now)


# ─── Child Protection (§CP / §23.107) ────────────────────────────────────


@dataclass(slots=True, frozen=True)
class CpProtectionEnabled(DomainEvent):
    minor_username: str
    declared_age: int
    occurred_at: datetime = field(default_factory=_now)


@dataclass(slots=True, frozen=True)
class CpProtectionDisabled(DomainEvent):
    minor_username: str
    occurred_at: datetime = field(default_factory=_now)


@dataclass(slots=True, frozen=True)
class CpGuardianAdded(DomainEvent):
    minor_user_id: str
    guardian_user_id: str
    occurred_at: datetime = field(default_factory=_now)


@dataclass(slots=True, frozen=True)
class CpGuardianRemoved(DomainEvent):
    minor_user_id: str
    guardian_user_id: str
    occurred_at: datetime = field(default_factory=_now)


@dataclass(slots=True, frozen=True)
class CpBlockAdded(DomainEvent):
    minor_user_id: str
    blocked_user_id: str
    occurred_at: datetime = field(default_factory=_now)


@dataclass(slots=True, frozen=True)
class CpBlockRemoved(DomainEvent):
    minor_user_id: str
    blocked_user_id: str
    occurred_at: datetime = field(default_factory=_now)


@dataclass(slots=True, frozen=True)
class CpSpaceAgeGateChanged(DomainEvent):
    space_id: str
    min_age: int
    occurred_at: datetime = field(default_factory=_now)


# ─── Highlights (§Highlights) ──────────────────────────────────────────────────


@dataclass(slots=True, frozen=True)
class HighlightFrameAdded(DomainEvent):
    """A frame was created or appended on the author's instance.

    Carries enough for federation outbound to fan out the encrypted
    payload (audience, frame body) and for :class:`RealtimeService` to
    push a ``highlight.frame_added`` WS event to local viewers in the
    audience.
    """

    highlight_id: str
    frame_id: str
    author_user_id: str
    highlight_date: str
    sequence: int
    is_first_frame: bool
    audience_kind: str  # 'all_paired' | 'households' | 'users'
    audience: tuple[str, ...]  # peer instance_ids or user_ids
    frame_type: str  # 'image' | 'video'
    media_url: str
    caption_text: str | None
    caption_emoji: str | None
    duration_ms: int | None
    expires_at: str
    occurred_at: datetime = field(default_factory=_now)


@dataclass(slots=True, frozen=True)
class HighlightFrameRemoved(DomainEvent):
    highlight_id: str
    frame_id: str
    author_user_id: str
    audience_kind: str
    audience: tuple[str, ...]
    occurred_at: datetime = field(default_factory=_now)


@dataclass(slots=True, frozen=True)
class HighlightRemoved(DomainEvent):
    highlight_id: str
    author_user_id: str
    audience_kind: str
    audience: tuple[str, ...]
    occurred_at: datetime = field(default_factory=_now)


@dataclass(slots=True, frozen=True)
class HighlightAudienceChanged(DomainEvent):
    """The author changed who sees today's highlight — every frame of it.

    Carries the audience before and after, plus the day's frames, so the
    federation outbound can tell each household what changed for it
    (removed, re-gated, or the whole day for the first time) without a
    repo read, and :class:`RealtimeService` can tell local viewers to
    refetch.
    """

    highlight_id: str
    author_user_id: str
    highlight_date: str
    expires_at: str
    old_audience_kind: str
    old_audience: tuple[str, ...]
    audience_kind: str
    audience: tuple[str, ...]
    #: Today's frames in ``sequence`` order (≤ ``MAX_FRAMES_PER_HIGHLIGHT``).
    frames: tuple[HighlightFrame, ...]
    occurred_at: datetime = field(default_factory=_now)


@dataclass(slots=True, frozen=True)
class HighlightFrameViewed(DomainEvent):
    """A viewer marked a frame as seen — federates back to the author."""

    highlight_id: str
    frame_id: str
    viewer_user_id: str
    author_user_id: str
    occurred_at: datetime = field(default_factory=_now)


@dataclass(slots=True, frozen=True)
class HighlightFrameReactionChanged(DomainEvent):
    """Reaction set, changed, or cleared.

    ``emoji is None`` ⇒ cleared. Federates back to the author so they
    see the reaction-counter update.
    """

    highlight_id: str
    frame_id: str
    reactor_user_id: str
    author_user_id: str
    emoji: str | None
    occurred_at: datetime = field(default_factory=_now)


# ─── Household feature toggles (§18 / §23.13) ────────────────────────────


@dataclass(slots=True, frozen=True)
class HouseholdConfigChanged(DomainEvent):
    """Emitted when an admin edits household toggles / name.

    ``changed`` is a sparse ``{key: new_value}`` dict — only fields that
    actually changed are included. Subscribers fan this out to every WS
    session so the client can refresh its nav + post-type allowlist
    without a page reload.
    """

    changed: dict
    occurred_at: datetime = field(default_factory=_now)


@dataclass(slots=True, frozen=True)
class UserPreferencesChanged(DomainEvent):
    """A user's row in ``preferences`` was mutated.

    ``changed`` is a sparse ``{key: new_value}`` dict — only fields that
    actually changed are included. Fired only to that user's WS session(s)
    so they can refresh surfaces they have personalised (highlights tab,
    momentum strip, bazaar pill).
    """

    user_id: str
    changed: dict
    occurred_at: datetime = field(default_factory=_now)


@dataclass(slots=True, frozen=True)
class UserPreferencesPatched(DomainEvent):
    """A user's ``users.preferences_json`` blob was patched (``PATCH
    /api/me``) — a different store from the ``preferences`` row of
    :class:`UserPreferencesChanged`. ``keys`` are the top-level keys the
    patch carried (set or removed). Local only: e.g. a ``moments`` patch
    may change how far this household looks for moments (v_96).
    """

    user_id: str
    keys: frozenset[str]
    occurred_at: datetime = field(default_factory=_now)


# ─── Personal user blocks (§Privacy) ──────────────────────────────────────


@dataclass(slots=True, frozen=True)
class UserBlocked(DomainEvent):
    """A local user added another user to their personal block list.

    Distinct from the parent-driven :class:`CpBlockAdded` (CP/§child-protection):
    this is the adult-to-adult voluntary mute that hides highlights, posts,
    DMs, presence and notifications surfacing the blocked user.
    """

    blocker_user_id: str
    blocked_user_id: str
    occurred_at: datetime = field(default_factory=_now)


@dataclass(slots=True, frozen=True)
class UserUnblocked(DomainEvent):
    """A local user removed another user from their personal block list."""

    blocker_user_id: str
    blocked_user_id: str
    occurred_at: datetime = field(default_factory=_now)


# ─── Apps (§Social Home Apps) ────────────────────────────────────────────────


@dataclass(slots=True, frozen=True)
class AppInstalled(DomainEvent):
    """An app bundle was downloaded, verified, unpacked, and recorded.

    Published by :class:`AppService.install` after the repo row is committed
    so subscribers can react to a new app being available: the household
    hears about it ("Anna added Chess") and open Apps pages refresh.
    ``installed_by`` is the admin who installed it; ``min_age`` the app's
    age gate — nobody it keeps out learns of the app.
    """

    app_id: str
    name: str
    installed_by: str = ""
    min_age: int = 0
    occurred_at: datetime = field(default_factory=_now)


@dataclass(slots=True, frozen=True)
class AppUninstalled(DomainEvent):
    """An installed app was removed from disk and the registry.

    Published by :class:`AppService.uninstall` after the repo row and bundle
    directory are gone. ``min_age`` is the gate it had (who was told of it).
    """

    app_id: str
    min_age: int = 0
    occurred_at: datetime = field(default_factory=_now)


@dataclass(slots=True, frozen=True)
class GfsConnectionAsked(DomainEvent):
    """Owner 2026-11-28 — a person who can't connect the household asked
    its admins to ("Ask an admin of your household"): joining or following
    *space_id* needs a GFS connection the household lacks. Published by
    :meth:`SpaceService.ask_admins_to_connect`; each of ``recipients`` (the
    household's admins) gets one "Needs you" row per space, opening the
    Connect flow (``gfs_url``, the GFS to connect, when one is known).
    Local only — nothing leaves the household."""

    space_id: str
    space_name: str
    requested_by: str
    #: ``join`` or ``follow`` — what the person wants to do.
    action: str = "join"
    #: The GFS to connect: its host name for the words, its address for
    #: the Connect flow (both empty when none is known — the admin picks).
    gfs: str = ""
    gfs_url: str = ""
    recipients: tuple[str, ...] = ()
    occurred_at: datetime = field(default_factory=_now)


@dataclass(slots=True, frozen=True)
class AppRequested(DomainEvent):
    """A member asked for an app from the catalog ("Ask an admin", D4).

    Published by :class:`AppService.request_app`. ``recipients`` are who
    decides: the household's admins, or a protected account's guardians.
    The request lives only as their "Needs you" row (``app_request``,
    about ``app:<id>``, grouped per app) — no table; adding the app or
    "Not now" (:class:`AppRequestDismissed`) resolves it."""

    app_id: str
    name: str
    requested_by: str
    recipients: tuple[str, ...] = ()
    occurred_at: datetime = field(default_factory=_now)


@dataclass(slots=True, frozen=True)
class AppRequestDismissed(DomainEvent):
    """An admin answered the requests for an app with "Not now"."""

    app_id: str
    dismissed_by: str
    occurred_at: datetime = field(default_factory=_now)


@dataclass(slots=True, frozen=True)
class AppEnabledChanged(DomainEvent):
    """An admin turned an installed app on or off.

    Published by :class:`AppService.set_enabled` when the switch actually
    moved, so open Apps pages refresh and an open app tab shows "turned
    off" instead of breaking silently."""

    app_id: str
    enabled: bool
    min_age: int = 0
    occurred_at: datetime = field(default_factory=_now)


@dataclass(slots=True, frozen=True)
class AppUpdated(DomainEvent):
    """An installed app was updated to a newer version from the catalog.

    Published by :class:`AppService.update_app` after the new bundle is
    unpacked, the repo row is updated, and the old bundle directory is removed.
    """

    app_id: str
    name: str
    old_version: str
    new_version: str
    min_age: int = 0
    #: The admin who updated it ("Handled by Anna" on the other admins'
    #: update rows); ``None`` when not known.
    updated_by: str | None = None
    occurred_at: datetime = field(default_factory=_now)


@dataclass(slots=True, frozen=True)
class AppUpdateAvailable(DomainEvent):
    """The daily check found a newer, compatible version of an installed
    app (D7). Published by :meth:`AppService.check_for_updates` on every
    check while the update waits; ``recipients`` are the household's
    admins. The notification service keeps **one** "Needs you" row per
    admin per app (``app_update`` about ``app:<id>``): a repeat for the
    same ``version`` adds nothing, an even newer one re-opens the row.
    Nothing updates on its own."""

    app_id: str
    name: str
    version: str
    recipients: tuple[str, ...] = ()
    occurred_at: datetime = field(default_factory=_now)


@dataclass(slots=True, frozen=True)
class AppUpdateGone(DomainEvent):
    """The daily check found no compatible update for an installed app
    any more (the catalog dropped it, or it now needs a newer Social
    Home): its update rows are resolved for every admin."""

    app_id: str
    occurred_at: datetime = field(default_factory=_now)


@dataclass(slots=True, frozen=True)
class AppChallengeReceived(DomainEvent):
    """A Social Home App session invite ("challenge") arrived for a local user.

    Published by :class:`AppFederationService` when an ``APP_SESSION`` *open*
    resolves to a specific local recipient (local loopback or remote-routed).
    Consumed by the notification service to raise a bell row + push.
    ``from_display`` is a human label only — never a stable cross-household id.
    """

    app_id: str
    session_id: str
    to_user_id: str
    from_display: str
    #: The challenger's user id — never shown, only checked against the
    #: recipient's personal and guardian blocks (``None``: not known).
    from_user_id: str | None = None
    #: A "continue game" (an old game picked up again through the sheet),
    #: not a new invite — "Ben wants to continue your Chess game".
    continued: bool = False
    #: An invite to a group game (v_76): how many people besides the
    #: invitee were asked ("Anna invited you and 3 others to play Quiz";
    #: the hub's count, bounded by the receiver). ``None`` for a 1:1 game.
    others: int | None = None


@dataclass(slots=True, frozen=True)
class AppChallengeWaiting(DomainEvent):
    """A game invite arrived for an app this household doesn't have
    (``reason`` ``app_missing``) or turned off (``app_off``) — D10.

    Published by :class:`AppFederationService` after every receiver rule
    passed (a known sender, no block, a household a protected invitee may
    message, the app's age gate). The notification service keeps it as
    the invitee's "Needs you" row ("Ben invited you to play Chess", with
    "Ask an admin"); nothing goes back to the sender. ``app_name`` is the
    household's own name for the app (its catalog or its install), never
    text from the invite. Once the app is added or turned on, the row
    becomes a normal invite (:class:`AppChallengeReceived`).
    """

    app_id: str
    session_id: str
    to_user_id: str
    from_display: str
    from_user_id: str
    app_name: str
    reason: str
    #: A group game's invite (v_76): how many others were asked; ``None``
    #: for a 1:1 game. A group invite keeps a row of its own (it never
    #: joins the sender's 1:1 row) and, once the app is here, becomes a
    #: group invite (Join), not a 1:1 one.
    others: int | None = None


@dataclass(slots=True, frozen=True)
class AppChallengeEnded(DomainEvent):
    """Game invites stopped waiting for their invitee ``user_id``.

    ``outcome`` (a :data:`~socialhome.domain.notification.HANDLED_OUTCOMES`
    value): ``accepted`` — the invitee opened the app, which took the
    invites in; ``declined`` — the invitee declined; ``withdrawn`` — the
    challenger cancelled. Published by :class:`AppFederationService`.
    """

    app_id: str
    user_id: str
    session_ids: tuple[str, ...]
    outcome: str


@dataclass(slots=True, frozen=True)
class AppChallengeDeclined(DomainEvent):
    """The invitee declined a game invite ``to_user_id`` (a local user) sent.

    Published by :class:`AppFederationService` when the decline
    (``{verb: "close", reason: "declined"}``) reaches the challenger's
    mailbox — a session this household knows they opened with exactly that
    person. Consumed by the notification service: a bell row, so the
    challenger learns it even if they never open the app (D11).
    ``from_display`` is a label only.
    """

    app_id: str
    session_id: str
    to_user_id: str
    from_display: str
    #: The decliner's user id — never shown, only checked against the
    #: recipient's personal and guardian blocks.
    from_user_id: str | None = None


@dataclass(slots=True, frozen=True)
class AppGameEnded(DomainEvent):
    """A game ``to_user_id`` (a local user) played ended because the other
    household uninstalled the app (D9, v_72).

    Published by :class:`AppFederationService` when an ``APP_SESSION
    {verb: "close", reason: "ended"}`` reaches the player's mailbox — a
    game this household knows they play with exactly that person; once per
    opponent per message, however many games with them ended. Consumed by
    the notification service: a bell row ("Ben no longer has Chess, so your
    game ended"), so they learn why the game is gone even if they don't
    open the app for weeks. ``from_display`` is a label only.
    """

    app_id: str
    session_id: str
    to_user_id: str
    from_display: str
    #: The opponent's user id — never shown, only checked against the
    #: recipient's personal and guardian blocks.
    from_user_id: str | None = None


@dataclass(slots=True, frozen=True)
class AppTurn(DomainEvent):
    """A move that hands ``to_user_id`` (a local user) the turn reached
    their mailbox (owner decision 2026-10-30).

    Published by :class:`AppFederationService` when an app message the
    sending app flagged ``turn: true`` is kept for the person (the mailbox,
    D11) — only for a game this household knows they play with exactly
    that sender, past the block, guardian-block, protected-account and age
    checks. Consumed by the notification service: one "Your turn with Ben
    in Chess" row per game, unless the person has the app open right now.
    ``from_display`` is a label only (``None``: the service looks the
    sender's name up — a person in this household).
    """

    app_id: str
    session_id: str
    to_user_id: str
    #: Who moved — ``None`` for a player at a group table whose household
    #: this one doesn't know (then ``from_display`` names them).
    from_user_id: str | None
    from_display: str | None = None


@dataclass(slots=True, frozen=True)
class AppTableAnnounced(DomainEvent):
    """Someone opened a game table in a space and ticked "Let everyone
    know" (group play D5, v_77): one in-app row for ``to_user_id`` (a
    member with a writing seat here) — "Anna started a game of Chess in
    Lakeside". Published by :class:`SpaceTableService` at most once per
    opener per space per day; no push. ``host_display`` / ``space_name``
    are labels only; ``host_user_id`` is checked against blocks."""

    app_id: str
    session_id: str
    space_id: str
    to_user_id: str
    host_display: str
    space_name: str
    host_user_id: str | None = None


@dataclass(slots=True, frozen=True)
class AppTableClosed(DomainEvent):
    """A space table ``to_user_id`` had a place at ended for a reason the
    host person didn't choose (v_77): a moderator closed it
    (``closed_by_moderator``), or its app left the space's games list
    (``app_removed``). One About-you row, no push."""

    app_id: str
    session_id: str
    space_id: str
    to_user_id: str
    reason: str
    space_name: str


@dataclass(slots=True, frozen=True)
class AppTableJoined(DomainEvent):
    """Someone took a seat at a group game a local person started (v_76,
    design 3.7) — published by :class:`AppGroupService` on the hub, for the
    host person (``to_user_id``, a local user).

    Consumed by the notification service: ONE row per game, moved on with
    each joiner ("Ben and 2 others joined your Quiz game"); ``can_start``
    — enough players are in to start ("You can start now"). ``others`` is
    how many besides the newest joiner (``from_display``) hold a seat now,
    the host not counted. ``from_display`` is a label only."""

    app_id: str
    session_id: str
    to_user_id: str
    from_display: str
    #: The joiner's local or ``remote_users`` id — never shown, only
    #: checked against the host's blocks (``None``: not known here).
    from_user_id: str | None
    others: int
    can_start: bool = False


@dataclass(slots=True, frozen=True)
class AppTableCanStart(DomainEvent):
    """A group game a local person started has just reached the app's
    fewest players (v_76, design 3.7) — published by
    :class:`AppGroupService` on the hub, for the host person
    (``to_user_id``), when a join brings the seats up to ``min`` (again
    after someone left).

    Consumed by the notification service: "Your Quiz game can start" — one
    row per game, re-opened each time it reaches its minimum again; Games
    kind (in the app unless the person set Games to Push)."""

    app_id: str
    session_id: str
    to_user_id: str


@dataclass(slots=True, frozen=True)
class AppTableStarted(DomainEvent):
    """A group game a local person sits at started (v_76, design 3.7) —
    published by :class:`AppGroupService` for each local player seated
    when it went from waiting to playing, except the person who started
    it (on the hub when Start is pressed, on another household when the
    hub's ``group_start`` arrives).

    Consumed by the notification service: "Your Quiz game with Anna and 3
    others started" — ``from_display`` the person who started it,
    ``others`` the other players besides the reader and them."""

    app_id: str
    session_id: str
    to_user_id: str
    from_display: str
    #: Who started it — local or ``remote_users`` id, never shown (``None``:
    #: not known here).
    from_user_id: str | None
    others: int


@dataclass(slots=True, frozen=True)
class AppDrawChanged(DomainEvent):
    """The gift draw at a table has news for ``to_user_id`` (v_78), one row
    each: ``ready`` ("Your gift draw is ready — see who you're giving
    to"), ``again`` (the organiser drew names again; ``gen`` says which
    draw), ``handover`` (the person they gave to left — they now give to
    someone else) or ``wish`` (their recipient changed their wish list).
    Never names anyone they give or gave to (the row is stored in plain
    text): only Social Home's own result sheet does. Published by the gift
    draw engine."""

    app_id: str
    session_id: str
    to_user_id: str
    change: str
    gen: int = 1


@dataclass(slots=True, frozen=True)
class AppTurnsSeen(DomainEvent):
    """``user_id``'s app opened and took its held messages (``POST
    …/held``): the games in ``session_ids`` are in front of them, so their
    "Your turn" rows read as read. Published by :class:`AppFederationService`."""

    app_id: str
    user_id: str
    session_ids: tuple[str, ...]


# ─── Momentum (§Momentum) ─────────────────────────────────────────────────


@dataclass(slots=True, frozen=True)
class MomentCreated(DomainEvent):
    """A moment was created — locally posted or federated in.

    Carries enough for federation outbound to fan to peers and for
    :class:`RealtimeService` to broadcast the ``moment.created`` WS
    frame. Replies set ``parent_moment_id`` to the parent moment id;
    otherwise it's ``None``.
    """

    moment_id: str
    author_user_id: str
    content: str
    media_url: str | None
    media_type: str | None
    duration_ms: int | None
    parent_moment_id: str | None
    #: The author of the parent moment when this is a reply, otherwise
    #: ``None``. Carried on the event so :class:`NotificationService`
    #: can ping the parent author without a repo lookup.
    parent_author_user_id: str | None
    origin_instance_id: str
    expires_at: str
    occurred_at: datetime = field(default_factory=_now)
    #: ``"gfs"`` for a stranger's public moment that arrived through a GFS
    #: — protected accounts never get its frame (§CP.R). ``None`` otherwise.
    received_via: str | None = None
    #: How far away it was written: 1 here or on a paired household, 2–3
    #: when relayed. A protected account gets no frame (nor a reply
    #: notification) for one from 2+ hops away (§CP.R, decision 14).
    hop_count: int = 1
    #: v_96 — how many hops the moment goes (1–5, the row's ``reach``).
    reach: int = MOMENT_DEFAULT_REACH


@dataclass(slots=True, frozen=True)
class MomentDeleted(DomainEvent):
    """A moment was deleted (by author or admin).

    ``is_public`` — whether it was a public moment. Only then does any GFS
    hear of the delete (v_66): a moment no GFS ever carried is not named to
    one when it goes."""

    moment_id: str
    author_user_id: str
    origin_instance_id: str
    occurred_at: datetime = field(default_factory=_now)
    is_public: bool = False
    #: v_96 — the deleted moment's reach (its row's): the delete goes as far
    #: as the moment did, under the same signed mark. ``None``: a row written
    #: before v_96 — the delete goes unmarked, as it did then.
    reach: int | None = None


@dataclass(slots=True, frozen=True)
class MomentReactionChanged(DomainEvent):
    """Reaction set, changed, or cleared.

    ``emoji is None`` ⇒ cleared. The reactor's home instance federates
    this back to the author's instance for the live counter update.

    ``received_via`` / ``hop_count`` say how far the reaction came, like
    :class:`MomentCreated`: ``None`` / 1 for this household, ``household``
    / 1 for a paired one, ``household`` / ≥ 2 for one relayed over the
    mesh, ``gfs`` for one a GFS carried. §CP.R: a protected author hears
    only of reactions from its own circle.
    """

    moment_id: str
    reactor_user_id: str
    author_user_id: str
    emoji: str | None
    occurred_at: datetime = field(default_factory=_now)
    received_via: str | None = None
    hop_count: int = 1


@dataclass(slots=True, frozen=True)
class MomentReactionTotalsUpdated(DomainEvent):
    """v_69 — the author's household sent newer reaction totals for a moment
    held here (``moments.reaction_summary``). Counts only, never who: the
    realtime layer tells the household's open views to refresh."""

    moment_id: str
    author_user_id: str
    #: How the moment landed here (``household`` / ``gfs``).
    received_via: str = "household"
    #: The held row's ``hop_count`` — no protected account is hinted about
    #: one from 2+ hops away (§CP.R).
    hop_count: int = 1
    occurred_at: datetime = field(default_factory=_now)


@dataclass(slots=True, frozen=True)
class UserFollowed(DomainEvent):
    follower_user_id: str
    followed_user_id: str
    occurred_at: datetime = field(default_factory=_now)


# ─── Media transcode (async video transcode) ─────────────────────────────


@dataclass(slots=True, frozen=True)
class MediaTranscodeReady(DomainEvent):
    """A background video transcode finished — the ``.webm`` + poster
    are now on disk under the media root.

    Published by :class:`MediaTranscodeService.flush_once` on success
    only (a failed-frame event is a documented follow-up). Subscribers
    (realtime WS fan-out) can surface a "your video is ready" signal so
    the SPA swaps its "processing" placeholder for the playable clip.
    ``owner_user_id`` is ``None`` when the source row carried no owner.
    """

    output_filename: str
    thumbnail_filename: str
    owner_user_id: str | None


@dataclass(slots=True, frozen=True)
class MediaTranscodeFailed(DomainEvent):
    """A background video transcode permanently failed — the worker hit
    :data:`MediaTranscodeService.MAX_ATTEMPTS` and flipped the row to
    ``status='failed'``.

    Published by :class:`MediaTranscodeService._fail` on the terminal /
    attempt-cap branch only (a reschedule never emits it). The realtime
    WS fan-out re-emits it as a ``media.failed`` frame to the uploader so
    the SPA flips its "Processing…" placeholder to the failed state
    immediately, instead of surfacing ``media_status:'failed'`` only on
    the next list fetch. ``owner_user_id`` is ``None`` when the source
    row carried no owner.
    """

    output_filename: str
    owner_user_id: str | None


@dataclass(slots=True, frozen=True)
class UserUnfollowed(DomainEvent):
    follower_user_id: str
    followed_user_id: str
    occurred_at: datetime = field(default_factory=_now)
