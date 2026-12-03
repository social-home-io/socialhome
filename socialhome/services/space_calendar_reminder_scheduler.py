"""Per-user calendar reminder scheduler (Phase D).

Polls ``space_calendar_rsvp_reminders`` on a fixed cadence (default 30 s)
for rows whose ``fire_at`` window has come due. For each, emits an
:class:`EventReminderDue` bus event and marks the row as sent. The
notification service subscribes to that event and delivers the push +
in-app notification.

It also clears the federated RSVP buffer (``pending_federated_rsvps``) once
an hour: an answer that waited a week for its event is dropped
(:data:`BUFFER_KEPT_FOR`).

Follows the standard scheduler template (``_stop: asyncio.Event``,
``while not self._stop.is_set()`` body, idempotent ``start`` / ``stop``).
"""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

from ..domain.events import EventReminderDue
from ..infrastructure.event_bus import EventBus

if TYPE_CHECKING:
    from ..repositories.calendar_repo import AbstractSpaceCalendarRepo

log = logging.getLogger(__name__)

#: How long a federated answer waits in ``pending_federated_rsvps`` for its
#: event. An out-of-order answer overtakes its event by seconds to minutes,
#: and a household that was away gets the event — with the host's answers —
#: by its next sync anyway, so a week is generous; it is well past the day a
#: refused answer may wait for its rule edit (``_REFUSED_KEPT_FOR``). Rows
#: no flush ever drains (another space's, a legacy NULL space) go too.
BUFFER_KEPT_FOR = timedelta(days=7)

#: How often the buffer clean-up runs: one DELETE an hour is
#: plenty for a table bounded per person and event.
GC_EVERY = timedelta(hours=1)


class SpaceCalendarReminderScheduler:
    """Periodic scheduler for due space-event RSVP reminders.

    Distinct from :class:`infrastructure.CalendarReminderScheduler`,
    which fires for personal calendars on a hardcoded 10-minute sweep.
    This scheduler is driven by user-configured per-event, per-occurrence
    reminders stored in ``space_calendar_rsvp_reminders``.
    """

    __slots__ = (
        "_batch",
        "_bus",
        "_gc_every",
        "_interval",
        "_next_gc",
        "_repo",
        "_stop",
        "_task",
    )

    def __init__(
        self,
        *,
        calendar_repo: AbstractSpaceCalendarRepo,
        bus: EventBus,
        interval_seconds: float = 30.0,
        batch_size: int = 100,
        gc_every: timedelta = GC_EVERY,
    ) -> None:
        self._repo = calendar_repo
        self._bus = bus
        self._interval = interval_seconds
        self._batch = batch_size
        self._gc_every = gc_every
        self._next_gc: datetime | None = None
        self._task: asyncio.Task | None = None
        self._stop = asyncio.Event()

    async def start(self) -> None:
        if self._task is not None and not self._task.done():
            return
        self._stop.clear()
        self._task = asyncio.create_task(self._loop())

    async def stop(self) -> None:
        self._stop.set()
        if self._task is not None:
            try:
                await asyncio.wait_for(self._task, timeout=5.0)
            except TimeoutError, asyncio.CancelledError:
                self._task.cancel()
            self._task = None

    async def tick_once(self) -> int:
        """Fire any due reminders. Returns the number processed.

        Exposed for tests so we can drive the scheduler synchronously
        without sleeping.
        """
        now_iso = datetime.now(UTC).isoformat()
        due = await self._repo.list_due_reminders(
            now_iso=now_iso,
            limit=self._batch,
        )
        if not due:
            return 0
        for r in due:
            evt = await self._repo.get_event(r.event_id)
            if evt is None:
                # Event vanished (deleted upstream) — drop the reminder.
                await self._repo.mark_reminder_sent(
                    event_id=r.event_id,
                    user_id=r.user_id,
                    occurrence_at=r.occurrence_at,
                    minutes_before=r.minutes_before,
                    sent_at=now_iso,
                )
                continue
            space_id, event = evt
            await self._bus.publish(
                EventReminderDue(
                    event_id=r.event_id,
                    user_id=r.user_id,
                    occurrence_at=r.occurrence_at,
                    minutes_before=r.minutes_before,
                    summary=event.summary,
                    space_id=space_id,
                )
            )
            await self._repo.mark_reminder_sent(
                event_id=r.event_id,
                user_id=r.user_id,
                occurrence_at=r.occurrence_at,
                minutes_before=r.minutes_before,
                sent_at=now_iso,
            )
        return len(due)

    async def gc_buffer_if_due(self, *, now: datetime | None = None) -> int:
        """Drop federated RSVPs buffered longer than :data:`BUFFER_KEPT_FOR`,
        at most once per ``gc_every``. Returns the rows dropped.

        The next run is booked before the delete, so a failing clean-up is
        retried an hour later, not on every tick."""
        now = now or datetime.now(UTC)
        if self._next_gc is not None and now < self._next_gc:
            return 0
        self._next_gc = now + self._gc_every
        return await self._repo.gc_pending_rsvps(received_before=now - BUFFER_KEPT_FOR)

    async def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                await self.tick_once()
            except Exception:
                log.exception("calendar reminder scheduler tick failed")
            # Separately: a failing clean-up never stops the reminders.
            try:
                await self.gc_buffer_if_due()
            except Exception:
                log.exception("calendar RSVP buffer clean-up failed")
            try:
                await asyncio.wait_for(
                    self._stop.wait(),
                    timeout=self._interval,
                )
            except TimeoutError:
                continue
