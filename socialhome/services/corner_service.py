"""My Corner — personal dashboard aggregator (§23).

Bundles the slices a signed-in user's landing page needs into a single
payload so the frontend renders with one round-trip instead of 4-6
parallel calls.

No state of its own: every slice delegates to the owning service/repo
(notifications, DMs, calendar, presence, tasks, bazaar). If a slice
fails, the error is logged and the field becomes an empty list/zero —
a single widget failure never fails the whole dashboard.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

import orjson

from ..domain.calendar import CalendarEvent, all_day_covers
from ..domain.post import BazaarStatus
from ..domain.presence import PersonPresence
from ..domain.task import Task
from ..domain.timetable import Timetable, TodayTimetable
from ..utils.timezones import DEFAULT_TZ, local_date, local_day_bounds
from .protection_gate import ProtectionGateMixin
from .user_preferences import parse_timetable_home_pins

if TYPE_CHECKING:
    from ..repositories.bazaar_repo import AbstractBazaarRepo
    from ..repositories.calendar_repo import AbstractCalendarRepo
    from ..repositories.conversation_repo import AbstractConversationRepo
    from ..repositories.notification_repo import AbstractNotificationRepo
    from ..repositories.space_post_repo import AbstractSpacePostRepo
    from ..repositories.space_repo import AbstractSpaceRepo
    from ..repositories.task_repo import AbstractTaskRepo
    from ..repositories.user_repo import AbstractUserRepo
    from ..services.preferences_service import PreferencesService
    from ..services.presence_service import PresenceService
    from ..services.timetable_service import (
        SpaceTimetableService,
        TimetableService,
    )

log = logging.getLogger(__name__)


#: Cap the per-slice list sizes so a power-user's dashboard stays light.
MAX_EVENTS = 8
#: Events on today's merged schedule (from local midnight, not from now).
MAX_TODAY_EVENTS = 20
MAX_TASKS = 8
UPCOMING_DAYS = 7

#: Followed-spaces widget caps — see the plan. 10 spaces × 5 posts each,
#: trimmed to the newest 15 globally.
MAX_FOLLOWED_SPACES = 10
POSTS_PER_FOLLOWED = 5
MAX_FOLLOWED_POSTS = 15


@dataclass(slots=True, frozen=True)
class BazaarCornerSummary:
    """Seller-side snapshot for the dashboard bazaar widget."""

    active_listings: int
    pending_offers: int  # bids awaiting accept/reject on my listings
    ending_soon: int  # my active listings closing within 24 h


@dataclass(slots=True, frozen=True)
class FollowedSpacePost:
    """One row for the "Spaces you follow" widget.

    A slim projection of :class:`Post` + its parent space's display
    metadata, so the frontend can render a chip + one-line snippet
    without an extra round-trip.
    """

    post_id: str
    space_id: str
    space_name: str
    space_emoji: str | None
    author: str
    type: str
    content: str | None
    created_at: str  # ISO string; already timezone-aware


@dataclass(slots=True, frozen=True)
class CornerBundle:
    """Personal dashboard payload — everything :mod:`DashboardPage` needs."""

    unread_notifications: int
    unread_conversations: int
    upcoming_events: tuple[CalendarEvent, ...]
    presence: tuple[PersonPresence, ...]
    tasks_due_today: tuple[Task, ...]
    bazaar: BazaarCornerSummary
    followed_space_ids: tuple[str, ...]
    followed_spaces_feed: tuple[FollowedSpacePost, ...]
    #: Today's lessons of the caller's timetables in effect today.
    today_timetable: tuple[TodayTimetable, ...] = ()
    #: The caller's events overlapping today (household-tz day bounds) —
    #: unlike ``upcoming_events`` this includes this morning's.
    today_events: tuple[CalendarEvent, ...] = ()
    #: Live (set, unexpired) ``{emoji, text, expires_at}`` status per
    #: ``presence`` row, keyed by ``user_id``; people without one are
    #: absent. Only covers the already-filtered ``presence`` rows, so a
    #: blocked member's status never reaches the viewer.
    statuses: dict[str, dict] = field(default_factory=dict)


class CornerService(ProtectionGateMixin):
    """Assemble a :class:`CornerBundle` for the caller."""

    __slots__ = (
        "_bazaar",
        "_calendar",
        "_child_protection",
        "_conversations",
        "_notifications",
        "_preferences",
        "_presence",
        "_space_posts",
        "_space_timetables",
        "_spaces",
        "_tasks",
        "_timetables",
        "_users",
    )

    def __init__(
        self,
        *,
        notification_repo: AbstractNotificationRepo,
        conversation_repo: AbstractConversationRepo,
        calendar_repo: AbstractCalendarRepo,
        presence_service: PresenceService,
        task_repo: AbstractTaskRepo,
        bazaar_repo: AbstractBazaarRepo,
        user_repo: AbstractUserRepo,
        space_repo: AbstractSpaceRepo,
        space_post_repo: AbstractSpacePostRepo,
        timetable_service: TimetableService | None = None,
        preferences_service: PreferencesService | None = None,
        space_timetable_service: SpaceTimetableService | None = None,
    ) -> None:
        self._notifications = notification_repo
        self._conversations = conversation_repo
        self._calendar = calendar_repo
        self._presence = presence_service
        self._tasks = tasks_or_none(task_repo)
        self._bazaar = bazaar_repo
        self._users = user_repo
        self._spaces = space_repo
        self._space_posts = space_post_repo
        self._timetables = timetable_service
        self._space_timetables = space_timetable_service
        self._preferences = preferences_service
        self._child_protection = None

    async def build(
        self,
        *,
        user_id: str,
        username: str,
        now: datetime | None = None,
    ) -> CornerBundle:
        now = now or datetime.now(UTC)
        unread_notifications = await _safe_int(
            "notifications.count_unread",
            self._notifications.count_unread(user_id),
        )
        unread_conversations = await self._count_unread_dms(username, user_id)
        upcoming_events = await self._upcoming_events(username, now)
        presence = await self._presence_list(user_id)
        statuses = await self._presence_statuses(presence, now)
        tasks_due = await self._tasks_due_today(user_id, now)
        bazaar_summary = await self._bazaar_summary(user_id)
        followed_ids, followed_feed = await self._followed_spaces_feed(
            username, user_id
        )
        # Two different "todays", on purpose: each timetable's lessons are
        # for today in *that timetable's* tz (a Berlin school plan seen
        # from a UTC household is still Monday's plan at 00:30 Berlin),
        # while ``today_events`` and ``tasks_due_today`` are today in the
        # *household* tz — the same local day the calendar views use.
        today_timetable = await self._today_timetable(user_id, now)
        today_events = await self._today_events(username, now)
        return CornerBundle(
            unread_notifications=unread_notifications,
            unread_conversations=unread_conversations,
            upcoming_events=upcoming_events,
            presence=presence,
            tasks_due_today=tasks_due,
            bazaar=bazaar_summary,
            followed_space_ids=followed_ids,
            followed_spaces_feed=followed_feed,
            today_timetable=today_timetable,
            today_events=today_events,
            statuses=statuses,
        )

    # ── Per-slice helpers ──────────────────────────────────────────────

    async def _count_unread_dms(self, username: str, user_id: str) -> int:
        try:
            convos = await self._conversations.list_for_user(username)
        except Exception as exc:  # pragma: no cover — defensive
            log.debug("corner: list DMs failed: %s", exc, exc_info=True)
            return 0
        if not convos:
            return 0
        # One protection read for every row (an adult's rows cost none).
        protected = await self._is_protected(user_id)
        total = 0
        for c in convos:
            try:
                total += await self._dm_unread(
                    self._conversations,
                    c.id,
                    username=username,
                    user_id=user_id,
                    protected=protected,
                )
            except Exception:  # pragma: no cover — defensive
                log.debug("corner: unread count for %s failed", c.id, exc_info=True)
                continue
        return total

    async def _upcoming_events(
        self,
        username: str,
        now: datetime,
    ) -> tuple[CalendarEvent, ...]:
        window_end = now + timedelta(days=UPCOMING_DAYS)
        try:
            events = await self._calendar.list_events_for_user_in_range(
                username,
                start=now,
                end=window_end,
            )
        except Exception as exc:  # pragma: no cover — defensive
            log.debug("corner: upcoming events failed: %s", exc, exc_info=True)
            return ()
        events.sort(key=lambda e: e.start)
        return tuple(events[:MAX_EVENTS])

    async def _household_tz(self) -> str:
        if self._preferences is None:
            return DEFAULT_TZ
        try:
            return (await self._preferences.get_household()).tz
        except Exception as exc:  # defensive — fall back to UTC
            log.warning("corner: household tz failed: %s", exc, exc_info=True)
            return DEFAULT_TZ

    async def _today_timetable(
        self,
        user_id: str,
        now: datetime,
    ) -> tuple[TodayTimetable, ...]:
        if self._timetables is None:
            return ()
        pinned = await self._pinned_space_timetables(user_id)
        try:
            return await self._timetables.today_for_user(user_id, now, extra=pinned)
        except Exception as exc:  # defensive — one widget never fails the page
            log.warning("corner: today's timetable failed: %s", exc, exc_info=True)
            return ()

    async def _pinned_space_timetables(self, user_id: str) -> list[Timetable]:
        """Space timetables the user pinned to their Home
        (``preferences_json.timetable_home_pins``) and may still read —
        pins into a space they left, or whose timetable feature is off,
        are dropped by :meth:`SpaceTimetableService.pinned_for_user`."""
        if self._space_timetables is None:
            return []
        try:
            user = await self._users.get_by_user_id(user_id)
            pins = parse_timetable_home_pins(
                user.preferences_json if user is not None else None
            )
            if not pins:
                return []
            return await self._space_timetables.pinned_for_user(user_id, pins)
        except Exception as exc:  # defensive — pins never fail the page
            log.warning(
                "corner: pinned space timetables failed: %s", exc, exc_info=True
            )
            return []

    async def _today_events(
        self,
        username: str,
        now: datetime,
    ) -> tuple[CalendarEvent, ...]:
        """The caller's events overlapping today in the household tz.

        Same repo read (and so the same visibility) as
        :meth:`_upcoming_events`, but the window opens at local midnight
        so this morning's events stay on the merged schedule.
        """
        tz = await self._household_tz()
        today = local_date(now, tz)
        start, end = local_day_bounds(today, tz)
        try:
            events = await self._calendar.list_events_for_user_in_range(
                username,
                start=start,
                end=end,
            )
        except Exception as exc:  # defensive
            log.warning("corner: today's events failed: %s", exc, exc_info=True)
            return ()
        # An all-day row overlapping the window may still be another
        # day's (an ICS midnight-UTC day seen from Berlin / Bogotá).
        events = [e for e in events if not e.all_day or all_day_covers(e, today, tz)]
        events.sort(key=lambda e: e.start)
        return tuple(events[:MAX_TODAY_EVENTS])

    async def _presence_list(self, user_id: str) -> tuple[PersonPresence, ...]:
        """The household's whereabouts, minus whoever ``GET /api/presence``
        leaves out for this viewer: their personal blocks and everyone a
        guardian block (§CP.F2) separates them from, either way."""
        try:
            rows = await self._presence.list_presence()
            hidden = {uid for uid, _ in await self._users.list_blocked(user_id)}
            hidden |= await self._guardian_block_counterparts(user_id)
        except Exception as exc:  # pragma: no cover — defensive
            # Fails closed: no whereabouts rather than unfiltered ones.
            log.warning("corner: presence failed: %s", exc, exc_info=True)
            return ()
        return tuple(p for p in rows if p.user_id not in hidden)

    async def _presence_statuses(
        self, presence: tuple[PersonPresence, ...], now: datetime
    ) -> dict[str, dict]:
        """Each listed person's live status — the same set-and-unexpired
        rule ``GET /api/presence`` applies. Fails soft to no statuses."""
        if not presence:
            return {}
        try:
            users = await self._users.list_by_ids({p.user_id for p in presence})
        except Exception as exc:
            log.warning("corner: statuses failed: %s", exc, exc_info=True)
            return {}
        return {
            u.user_id: live
            for u in users
            if (live := u.status.visible_dict(now)) is not None
        }

    async def _tasks_due_today(self, user_id: str, now: datetime) -> tuple[Task, ...]:
        """Open tasks due on or before today in the household tz."""
        if self._tasks is None:
            return ()
        try:
            tasks = await self._tasks.list_by_assignee(user_id)
        except Exception as exc:  # pragma: no cover — defensive
            log.debug("corner: tasks failed: %s", exc, exc_info=True)
            return ()
        today = local_date(now, await self._household_tz())
        relevant = [
            t
            for t in tasks
            if t.status != "done" and t.due_date is not None and t.due_date <= today
        ]
        relevant.sort(key=lambda t: (t.due_date, t.position))
        return tuple(relevant[:MAX_TASKS])

    async def _followed_spaces_feed(
        self,
        username: str,
        user_id: str,
    ) -> tuple[tuple[str, ...], tuple[FollowedSpacePost, ...]]:
        """Merge recent posts from spaces the user has asked to follow.

        Silently filters spaces the user is no longer a member of —
        a stale preference never breaks the dashboard. Capped at
        :data:`MAX_FOLLOWED_POSTS` globally; per-space pull is
        :data:`POSTS_PER_FOLLOWED`.
        """
        try:
            user = await self._users.get(username)
        except Exception as exc:  # pragma: no cover — defensive
            log.debug("corner: user lookup failed: %s", exc, exc_info=True)
            return (), ()
        if user is None:
            return (), ()

        try:
            prefs = orjson.loads(user.preferences_json or "{}")
        except orjson.JSONDecodeError:
            prefs = {}
        raw_ids = prefs.get("followed_space_ids", [])
        if not isinstance(raw_ids, list):
            return (), ()
        # Preserve the user's stated order; cap to MAX_FOLLOWED_SPACES.
        wanted_ids = tuple(
            str(s) for s in raw_ids[:MAX_FOLLOWED_SPACES] if isinstance(s, str)
        )
        if not wanted_ids:
            return (), ()

        rows: list[FollowedSpacePost] = []
        for space_id in wanted_ids:
            try:
                member = await self._spaces.get_member(space_id, user_id)
            except Exception:  # pragma: no cover — defensive
                log.debug(
                    "CornerService._followed_spaces_feed: fail-soft error ignored",
                    exc_info=True,
                )
                member = None
            if member is None:
                # Stale preference — user left or was removed.
                continue
            try:
                space = await self._spaces.get(space_id)
            except Exception:  # pragma: no cover — defensive
                log.debug(
                    "CornerService._followed_spaces_feed: fail-soft error ignored",
                    exc_info=True,
                )
                space = None
            if space is None:
                continue
            try:
                posts = await self._space_posts.list_feed(
                    space_id,
                    limit=POSTS_PER_FOLLOWED,
                )
            except Exception as exc:  # pragma: no cover — defensive
                log.debug(
                    "corner: list_feed(%s) failed: %s",
                    space_id,
                    exc,
                    exc_info=True,
                )
                continue
            for p in posts:
                if p.deleted:
                    continue
                rows.append(
                    FollowedSpacePost(
                        post_id=p.id,
                        space_id=space_id,
                        space_name=space.name,
                        space_emoji=space.emoji,
                        author=p.author,
                        type=p.type.value if hasattr(p.type, "value") else str(p.type),
                        content=p.content,
                        created_at=(
                            p.created_at.isoformat()
                            if hasattr(p.created_at, "isoformat")
                            else str(p.created_at)
                        ),
                    )
                )

        # Global newest-first sort + cap.
        rows.sort(key=lambda r: r.created_at, reverse=True)
        return wanted_ids, tuple(rows[:MAX_FOLLOWED_POSTS])

    async def _bazaar_summary(self, user_id: str) -> BazaarCornerSummary:
        try:
            mine = await self._bazaar.list_by_seller(user_id)
        except Exception as exc:  # pragma: no cover — defensive
            log.debug("corner: bazaar list failed: %s", exc, exc_info=True)
            return BazaarCornerSummary(0, 0, 0)

        active = [lst for lst in mine if lst.status is BazaarStatus.ACTIVE]
        ending_soon_cutoff = datetime.now(UTC) + timedelta(hours=24)
        ending_soon = 0
        pending_offers = 0
        for lst in active:
            try:
                end = datetime.fromisoformat(
                    lst.end_time,
                )
                if end.tzinfo is None:
                    end = end.replace(tzinfo=UTC)
                if end <= ending_soon_cutoff:
                    ending_soon += 1
            except ValueError, AttributeError:
                pass
            try:
                bids = await self._bazaar.list_bids(lst.post_id)
            except Exception:  # pragma: no cover — defensive
                log.debug(
                    "CornerService._bazaar_summary: fail-soft error ignored",
                    exc_info=True,
                )
                bids = []
            pending_offers += sum(
                1 for b in bids if not b.accepted and not b.rejected and not b.withdrawn
            )
        return BazaarCornerSummary(
            active_listings=len(active),
            pending_offers=pending_offers,
            ending_soon=ending_soon,
        )


async def _safe_int(label: str, coro) -> int:
    try:
        return int(await coro)
    except Exception as exc:  # pragma: no cover — defensive
        log.debug("corner: %s failed: %s", label, exc, exc_info=True)
        return 0


def tasks_or_none(repo):
    """Allow ``CornerService`` to be constructed before the task repo is
    wired (e.g. in unit tests). Returns the repo as-is in production."""
    return repo
