"""LockedSends — sends that never leave under a lock."""

from __future__ import annotations

import asyncio
import logging

import pytest

from socialhome.services.locked_sends import LockedSends


class _Owner:
    """A service's lock getter and task set."""

    def __init__(self) -> None:
        self.locks: dict[str, asyncio.Lock] = {}
        self.tasks: set[asyncio.Task] = set()
        self.sends = LockedSends(lock=self.lock, tasks=self.tasks)

    def lock(self, key: str) -> asyncio.Lock:
        return self.locks.setdefault(key, asyncio.Lock())

    async def settle(self) -> None:
        await self.sends.drain()


def _recorder(owner: _Owner, key: str, sent: list[str]):
    def send(name: str):
        async def go() -> None:
            assert not owner.lock(key).locked(), "sent under the lock"
            sent.append(name)

        return go

    return send


async def test_outside_a_section_nothing_is_deferred():
    assert LockedSends.defer(_never) is False


async def _never() -> None:  # pragma: no cover — never called
    raise AssertionError


async def test_sends_leave_after_the_section_in_order():
    owner, sent = _Owner(), []
    send = _recorder(owner, "t", sent)
    async with owner.sends.section("t"):
        assert owner.sends.defer(send("a"))
        assert owner.sends.defer(send("b"))
        assert sent == []
    async with owner.sends.section("t"):
        owner.sends.defer(send("c"))
    await owner.settle()
    assert sent == ["a", "b", "c"]


async def test_a_section_that_fails_still_sends_what_it_deferred():
    owner, sent = _Owner(), []
    send = _recorder(owner, "t", sent)
    with pytest.raises(ValueError):
        async with owner.sends.section("t"):
            owner.sends.defer(send("a"))
            raise ValueError
    await owner.settle()
    assert sent == ["a"]


async def test_a_cancelled_section_still_sends_what_it_deferred():
    owner, sent = _Owner(), []
    send = _recorder(owner, "t", sent)
    entered = asyncio.Event()

    async def section() -> None:
        async with owner.sends.section("t"):
            owner.sends.defer(send("a"))
            entered.set()
            await asyncio.Event().wait()

    task = asyncio.create_task(section())
    await entered.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await owner.settle()
    assert sent == ["a"]


async def test_a_spawned_task_sends_at_once_not_into_the_section():
    owner, sent = _Owner(), []
    done = asyncio.Event()

    async def task_body() -> None:
        # Outside any section of its own: nothing deferred.
        assert owner.sends.defer(_never) is False
        done.set()

    async with owner.sends.section("t"):
        owner.sends.spawn(task_body())
    await owner.settle()
    assert done.is_set() and sent == []


async def test_a_failing_send_is_logged_and_the_rest_still_leave(caplog):
    owner, sent = _Owner(), []
    send = _recorder(owner, "t", sent)

    async def boom() -> None:
        raise RuntimeError("no")

    caplog.set_level(logging.ERROR, logger="socialhome.services.locked_sends")
    async with owner.sends.section("t"):
        owner.sends.defer(boom)
        owner.sends.defer(send("after"))
    async with owner.sends.section("t"):
        owner.sends.defer(send("next"))
    await owner.settle()
    assert "a send for t failed" in caplog.text
    assert sent == ["after", "next"]


async def test_drain_waits_for_the_tasks_the_sends_start():
    owner, sent = _Owner(), []

    async def later() -> None:
        await asyncio.sleep(0)
        sent.append("later")

    async def starts_another() -> None:
        owner.sends.spawn(later())

    async with owner.sends.section("t"):
        owner.sends.defer(starts_another)
    await owner.sends.drain()
    assert sent == ["later"] and all(t.done() for t in owner.tasks)
