"""Tests for DashboardServer — the dashboard's own listener lifecycle."""

from __future__ import annotations

import socket
from dataclasses import replace

import pytest
from wirehawk import web
from wirehawk.client import AsyncClient
from wirehawk.exceptions import ConnectError

from socialhome.dashboard.server import DashboardServer
from socialhome.domain.household_dashboard import (
    DashboardPortInUseError,
    DashboardSettings,
)

HOST = "127.0.0.1"


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind((HOST, 0))
        return s.getsockname()[1]


def _build(_address: str | None = None) -> web.Application:
    async def hello(_request: web.AsyncRequest) -> web.Response:
        return web.Response(text="hi")

    app = web.Application()
    app.router.add_route("GET", "/", hello)
    return app


async def _get(port: int) -> str:
    async with AsyncClient(trust_env=False) as session:
        return (await session.get(f"http://{HOST}:{port}/")).text


@pytest.fixture
async def server():
    srv = DashboardServer(_build, HOST)
    yield srv
    await srv.stop()


async def test_start_serves_and_stop(server):
    port = _free_port()
    assert server.running_port is None
    await server.start(port)
    assert server.running_port == port
    assert await _get(port) == "hi"
    await server.stop()
    assert server.running_port is None
    with pytest.raises(ConnectError):
        await _get(port)


async def test_stop_is_idempotent(server):
    await server.stop()
    await server.start(_free_port())
    await server.stop()
    await server.stop()
    assert server.running_port is None


async def test_port_in_use(server):
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as blocker:
        blocker.bind((HOST, 0))
        blocker.listen()
        port = blocker.getsockname()[1]
        with pytest.raises(DashboardPortInUseError) as exc:
            await server.start(port)
    assert exc.value.status == 409
    assert exc.value.code == "DASHBOARD_PORT_IN_USE"
    assert exc.value.params == {"port": port}
    assert server.running_port is None


async def test_a_host_name_nobody_knows_is_refused_like_a_taken_port():
    server = DashboardServer(_build, "nowhere.invalid")
    with pytest.raises(DashboardPortInUseError):
        await server.start(_free_port())
    assert server.running_port is None


async def test_a_host_may_be_a_name():
    server = DashboardServer(_build, "localhost")
    port = _free_port()
    await server.start(port)
    try:
        assert await _get(port)
    finally:
        await server.stop()


async def test_apply_transitions(server):
    p1, p2 = _free_port(), _free_port()
    await server.apply(DashboardSettings(enabled=False, port=p1))
    assert server.running_port is None

    await server.apply(DashboardSettings(enabled=True, port=p1))
    assert server.running_port == p1
    listener = server._server

    # Same port → no-op (the listener is untouched).
    await server.apply(DashboardSettings(enabled=True, port=p1))
    assert server._server is listener

    await server.apply(DashboardSettings(enabled=True, port=p2))
    assert server.running_port == p2
    assert await _get(p2) == "hi"
    with pytest.raises(ConnectError):
        await _get(p1)

    await server.apply(DashboardSettings(enabled=False, port=p2))
    assert server.running_port is None


async def test_start_while_running_restarts(server):
    p1, p2 = _free_port(), _free_port()
    await server.start(p1)
    await server.start(p2)
    assert server.running_port == p2
    with pytest.raises(ConnectError):
        await _get(p1)


async def test_failed_port_change_keeps_the_old_port(server):
    p1 = _free_port()
    await server.apply(DashboardSettings(enabled=True, port=p1))
    listener = server._server
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as blocker:
        blocker.bind((HOST, 0))
        blocker.listen()
        taken = blocker.getsockname()[1]
        with pytest.raises(DashboardPortInUseError) as exc:
            await server.apply(DashboardSettings(enabled=True, port=taken))
    assert exc.value.params == {"port": taken}
    assert server.running_port == p1
    assert server._server is listener
    assert await _get(p1) == "hi"


async def test_failed_start_while_running_keeps_the_old_port(server):
    p1 = _free_port()
    await server.start(p1)
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as blocker:
        blocker.bind((HOST, 0))
        blocker.listen()
        with pytest.raises(DashboardPortInUseError):
            await server.start(blocker.getsockname()[1])
    assert server.running_port == p1
    assert await _get(p1) == "hi"


async def test_start_on_the_running_port_restarts(server):
    p1 = _free_port()
    await server.start(p1)
    listener = server._server
    await server.start(p1)
    assert server.running_port == p1
    assert server._server is not listener
    assert await _get(p1) == "hi"


class RecordingAdvertiser:
    """Records the advertise / withdraw calls the server makes."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, int | None]] = []

    async def advertise(self, port: int) -> None:
        self.calls.append(("advertise", port))

    async def withdraw(self) -> None:
        self.calls.append(("withdraw", None))


async def test_apply_drives_the_advertiser():
    adv = RecordingAdvertiser()
    srv = DashboardServer(_build, HOST, advertiser=adv)
    p1, p2 = _free_port(), _free_port()
    try:
        await srv.apply(DashboardSettings(enabled=True, port=p1))
        await srv.apply(DashboardSettings(enabled=True, port=p1))  # no-op
        await srv.apply(DashboardSettings(enabled=True, port=p2))  # rebind
        await srv.apply(DashboardSettings(enabled=False, port=p2))
        await srv.apply(DashboardSettings(enabled=False, port=p2))  # already off
    finally:
        await srv.stop()
    assert adv.calls == [
        ("advertise", p1),
        ("advertise", p2),
        ("withdraw", None),
    ]


async def test_failed_bind_does_not_touch_the_advertiser():
    adv = RecordingAdvertiser()
    srv = DashboardServer(_build, HOST, advertiser=adv)
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as blocker:
            blocker.bind((HOST, 0))
            blocker.listen()
            with pytest.raises(DashboardPortInUseError):
                await srv.start(blocker.getsockname()[1])
    finally:
        await srv.stop()
    assert adv.calls == []


async def test_restart_on_same_port_reannounces():
    adv = RecordingAdvertiser()
    srv = DashboardServer(_build, HOST, advertiser=adv)
    p1 = _free_port()
    try:
        await srv.start(p1)
        await srv.start(p1)
    finally:
        await srv.stop()
    assert adv.calls == [
        ("advertise", p1),
        ("withdraw", None),
        ("advertise", p1),
        ("withdraw", None),
    ]


async def test_a_new_address_restarts_it_on_the_same_port():
    """The hosts a server answers to are fixed while it runs."""
    built: list[str | None] = []

    def build(address: str | None) -> web.Application:
        built.append(address)
        return _build()

    srv = DashboardServer(build, HOST)
    port = _free_port()
    settings = DashboardSettings(enabled=True, port=port)
    try:
        await srv.apply(settings)
        await srv.apply(settings)  # nothing new: it keeps running
        assert built == [None]
        moved = replace(settings, address="https://dash.example.com")
        await srv.apply(moved)
        await srv.apply(moved)
        assert built == [None, "https://dash.example.com"]
        assert srv.running_port == port
        assert await _get(port) == "hi"
    finally:
        await srv.stop()
