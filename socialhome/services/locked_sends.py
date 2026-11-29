"""Sends that never leave under a lock.

A service that changes a table (or any shared record) one change at a
time takes a per-key :class:`asyncio.Lock` — read, change, save. Sending
to another household while holding it is a deadlock waiting to happen:
over the HTTPS inbox the receiver handles an event *before* it answers, so
the send waits for the receiver's handler — and if that handler sends back
to us (a reply, a leave, the next step), it waits for our lock, held by the
send waiting for it. The two households wait on each other until the 10 s
HTTPS timeout.

:class:`LockedSends` is the one way around it: inside
:meth:`LockedSends.section` a send is :meth:`deferred <LockedSends.defer>`,
and when the section ends (the lock released) its sends leave from a task
of their own, in order — one section's after another's, since the flush
takes a per-key send lock in the order the sections ended. No handler or
request waits for the sends it set off, and nothing is ever sent under the
lock. Used by :class:`~socialhome.services.app_group_service.AppGroupService`
and :class:`~socialhome.app_engines.draw.AppDrawService`.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator, Awaitable, Callable, Coroutine
from contextlib import asynccontextmanager
from contextvars import ContextVar, copy_context
from typing import Any

log = logging.getLogger(__name__)

#: A deferred send: called (and awaited) once the section's lock is released.
Send = Callable[[], Awaitable[None]]

#: The sends the current section deferred (``None`` outside one).
_QUEUE: ContextVar[list[Send] | None] = ContextVar("locked_sends_queue", default=None)


class LockedSends:
    """Sections under a service's per-key locks whose sends leave after
    the lock is released, in order. *lock* is the service's own lock getter
    (so a section and the service's other code share the same locks);
    *tasks* is the set the service keeps its tasks in (its ``stop`` waits
    for them)."""

    __slots__ = ("_lock", "_tasks")

    def __init__(
        self, *, lock: Callable[[str], asyncio.Lock], tasks: set[asyncio.Task]
    ) -> None:
        self._lock = lock
        self._tasks = tasks

    @staticmethod
    def defer(send: Send) -> bool:
        """Queue *send* for after the current section — ``False`` (nothing
        queued) outside one: the caller sends now."""
        queue = _QUEUE.get()
        if queue is None:
            return False
        queue.append(send)
        return True

    @asynccontextmanager
    async def section(self, key: str) -> AsyncIterator[None]:
        """*key*'s lock; what the section defers leaves after it, also
        when it fails or is cancelled part-way (what it said before stands —
        save before you defer; handing the sends to their task awaits
        nothing). Never nested."""
        queue: list[Send] = []
        token = _QUEUE.set(queue)
        try:
            async with self._lock(key):
                yield
        finally:
            _QUEUE.reset(token)
            if queue:
                self.spawn(self._flush(key, queue))

    async def _flush(self, key: str, queue: list[Send]) -> None:
        async with self._lock(f"send:{key}"):
            for send in queue:
                try:
                    await send()
                except Exception:
                    # One send failing never costs the ones after it.
                    log.exception("locked_sends: a send for %s failed", key)

    def spawn(self, coro: Coroutine[Any, Any, None]) -> asyncio.Task:
        """*coro* in a task of its own, kept in the service's tasks — never
        inside the caller's section: what the task sends goes out at once
        (or after its own section), not into a queue already sent."""
        ctx = copy_context()
        ctx.run(_QUEUE.set, None)
        task = asyncio.get_running_loop().create_task(coro, context=ctx)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    async def drain(self) -> None:
        """Wait for the service's tasks — and the ones they start (a
        section's sends, what those queue) — until none is left."""
        # Only the pending ones: a task already done leaves the set from a
        # callback, and awaiting done tasks alone never yields to run it.
        while pending := [t for t in self._tasks if not t.done()]:
            await asyncio.gather(*pending, return_exceptions=True)
