"""The household dashboard's own listener — start, stop, follow settings.

The dashboard is a separate :class:`wirehawk.web.Application` on its own
port (a wall tablet talks to it, not to the main app). This class owns
that app's :class:`~wirehawk.web.AsyncServer` and moves it between "off"
and "listening on port N" as the admin changes the settings.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from dataclasses import replace
from typing import Protocol

from wirehawk import web

from ..domain.household_dashboard import DashboardPortInUseError, DashboardSettings

log = logging.getLogger(__name__)

__all__ = ["DashboardServer", "PortAdvertiser"]


class PortAdvertiser(Protocol):
    """Announces the listening port on the network
    (:class:`~socialhome.dashboard.advertiser.DisplayAdvertiser`).

    Both methods are fail-soft: they never raise, so a broken multicast
    setup can't take the dashboard down with it. ``advertise`` returns at
    once (the announcement runs in the background, so the listener lock
    never waits for a name probe); ``withdraw`` returns once announcing
    has stopped, after anything still in flight.
    """

    async def advertise(self, port: int) -> None: ...

    async def withdraw(self) -> None: ...


class DashboardServer:
    """Runs the dashboard app on one port at a time.

    ``build_app`` gets the admin-set address, whose host name the app answers
    to. It is called inside the async start path, so it must do no
    blocking work (no filesystem reads) — pass it a pre-built
    :class:`~socialhome.dashboard.render.DashboardRenderer`.

    ``advertiser`` (when the platform can announce on the LAN) follows the
    listener: announced on every successful bind, withdrawn on stop.
    """

    __slots__ = (
        "_address",
        "_advertiser",
        "_build_app",
        "_host",
        "_lock",
        "_port",
        "_server",
    )

    def __init__(
        self,
        build_app: Callable[[str | None], web.Application],
        host: str,
        *,
        advertiser: PortAdvertiser | None = None,
    ) -> None:
        self._build_app = build_app
        self._host = host
        self._advertiser = advertiser
        self._server: web.AsyncServer | None = None
        self._port: int | None = None
        self._address: str | None = None
        # Serialises start / stop / apply so two settings changes can't
        # interleave a bind with a cleanup.
        self._lock = asyncio.Lock()

    @property
    def running_port(self) -> int | None:
        """The port the dashboard listens on, or ``None`` when stopped."""
        return self._port

    async def start(self, port: int) -> None:
        """Listen on ``port``, moving off the current port if running.

        Raises :class:`DashboardPortInUseError` when ``port`` can't be
        bound; a dashboard that was already running keeps serving on
        its old port.
        """
        async with self._lock:
            await self._listen_unlocked(port)

    async def stop(self) -> None:
        """Stop listening. Safe to call when already stopped."""
        async with self._lock:
            await self._stop_unlocked()

    async def apply(self, settings: DashboardSettings) -> None:
        """Bring the listener in line with ``settings``.

        A port change binds the new port first, so a failed change (port
        taken) leaves the dashboard serving on the old one. A new address
        restarts it on the same port: the hosts it answers to are fixed
        while it runs. Tablets poll and their sessions live outside of it,
        so they only see the next poll fail.
        """
        async with self._lock:
            if not settings.enabled:
                await self._stop_unlocked()
            elif (self._port, self._address) != (settings.port, settings.address):
                await self._listen_unlocked(settings.port, settings.address)

    async def _listen_unlocked(self, port: int, address: str | None = None) -> None:
        if self._port == port:
            # Same port: it can't be bound twice, so release it first.
            await self._stop_unlocked()
        server = await self._bind(port, address)
        old, self._server, self._port = self._server, server, port
        self._address = address
        if old is not None:
            await old.stop()
        log.info("household dashboard listening on %s:%d", self._host, port)
        if self._advertiser is not None:
            await self._advertiser.advertise(port)

    async def _bind(self, port: int, address: str | None) -> web.AsyncServer:
        """A server listening on ``port``; nothing changes on failure."""
        app = self._build_app(address)
        listen = web.ListenConfig(host=self._host, port=port)
        server = web.AsyncServer(app, replace(app.config, listen=(listen,)))
        try:
            await server.start()
        # A taken port, or a host name nobody knows. A failed start cleaned
        # the app up itself.
        except OSError as exc:
            log.warning(
                "household dashboard could not listen on %s:%d: %s",
                self._host,
                port,
                exc,
            )
            raise DashboardPortInUseError(port) from exc
        return server

    async def _stop_unlocked(self) -> None:
        server, self._server, self._port = self._server, None, None
        if server is not None:
            if self._advertiser is not None:
                await self._advertiser.withdraw()
            await server.stop()
            log.info("household dashboard stopped")
