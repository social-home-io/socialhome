"""HTTP/WebSocket tests for /api/ws."""

from __future__ import annotations

import asyncio
import json
import logging

import pytest
from wirehawk import WebSocketHandshakeError, WSMsgType

from socialhome.routes import ws as ws_route


async def test_ws_requires_auth(client):
    """Unauthenticated WebSocket handshake must be rejected."""
    r = await client.get("/api/ws")
    # Without auth → 401 (the handler returns json_response before upgrade).
    assert r.status_code == 401


async def test_ws_upgrade_succeeds_with_token(client):
    """Authenticated WS upgrade and registration."""
    ws = await client.websocket(f"/api/ws?token={client._tok}")
    try:
        # Send ping → expect pong.
        await ws.send_text("ping")
        msg = await asyncio.wait_for(ws.receive(), timeout=2.0)
        assert msg.data == "pong"
    finally:
        await ws.close()


async def test_ws_rejects_disallowed_origin(client):
    """§Audit #5: a cross-origin browser page (Origin: evil.com) MUST
    be rejected at the WS upgrade — the CORS-deny middleware already
    does this for plain HTTP, the WS route enforces the same allow-list."""
    with pytest.raises(WebSocketHandshakeError) as exc:
        await client.websocket(
            f"/api/ws?token={client._tok}",
            headers={"Origin": "https://evil.example"},
        )
    assert exc.value.status_code == 403


async def test_ws_accepts_same_origin(client):
    """A same-origin Origin header (Host = test client's host) is allowed."""
    # The test client talks to 127.0.0.1; matching on
    # netloc means any "http://127.0.0.1:<port>" passes.
    host = client.server.host
    port = client.server.port
    ws = await client.websocket(
        f"/api/ws?token={client._tok}",
        headers={"Origin": f"http://{host}:{port}"},
    )
    try:
        await ws.send_text("ping")
        msg = await asyncio.wait_for(ws.receive(), timeout=2.0)
        assert msg.data == "pong"
    finally:
        await ws.close()


async def test_ws_receives_realtime_post_event(client):
    """Creating a post should fan out a post.created frame to the user's WS."""
    from socialhome.app_keys import ws_manager_key

    ws = await client.websocket(f"/api/ws?token={client._tok}")
    try:
        # Wait until the manager actually has the registration.
        manager = client.server.app[ws_manager_key]
        for _ in range(20):
            if manager.connection_count() >= 1:
                break
            await asyncio.sleep(0.05)
        # Create a post via REST.
        r = await client.post(
            "/api/feed/posts",
            json={"type": "text", "content": "live update"},
            headers={"Authorization": f"Bearer {client._tok}"},
        )
        assert r.status_code == 201
        # Receive the WS frame (skip any non-text noise).
        for _ in range(5):
            msg = await asyncio.wait_for(ws.receive(), timeout=2.0)
            if msg.data and msg.data != "pong":
                payload = json.loads(msg.data)
                if payload.get("type") == "post.created":
                    assert payload["post"]["content"] == "live update"
                    return
        pytest.fail("did not receive post.created frame")
    finally:
        await ws.close()


async def test_a_socket_opened_as_its_person_is_deprovisioned_is_closed(
    client, monkeypatch
):
    """Fable 4: a deprovision landing between the handshake's auth and the
    socket's registration missed the close-on-deprovision; the handler
    re-checks the person once the socket is registered."""
    from socialhome.infrastructure.ws_manager import WebSocketManager
    from socialhome.repositories.user_repo import SqliteUserRepo

    # Another admin, so the deprovision isn't refused as the last one's.
    await client._db.enqueue(
        "INSERT INTO users(username, user_id, display_name, is_admin)"
        " VALUES('other', 'other-id', 'Other', 1)"
    )
    real = WebSocketManager.register

    async def register_late(self, user_id, ws):
        await SqliteUserRepo(client._db).soft_delete("admin")
        await real(self, user_id, ws)

    monkeypatch.setattr(WebSocketManager, "register", register_late)
    ws = await client.websocket(f"/api/ws?token={client._tok}")
    try:
        msg = await asyncio.wait_for(ws.receive(), timeout=2.0)
        assert msg.type in (WSMsgType.CLOSE, WSMsgType.CLOSED, WSMsgType.CLOSING)
    finally:
        await ws.close()


async def test_a_device_that_stops_answering_pings_is_no_warning(
    client, monkeypatch, caplog
):
    """A sleeping phone ends as 1011 (keepalive timeout): routine, DEBUG."""
    monkeypatch.setattr(
        ws_route,
        "WS_CONFIG",
        ws_route.WebSocketConfig(ping_interval=0.1, ping_timeout=0.1),
    )
    caplog.set_level(logging.DEBUG, logger=ws_route.log.name)
    reader, writer = await asyncio.open_connection(
        client.server.host, client.server.port
    )
    writer.write(
        f"GET /api/ws?token={client._tok} HTTP/1.1\r\nHost: h\r\n"
        "Connection: Upgrade\r\nUpgrade: websocket\r\n"
        "Sec-WebSocket-Version: 13\r\n"
        "Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\n\r\n".encode()
    )
    assert b" 101 " in await reader.readline()
    async with asyncio.timeout(5):
        while "ws error" not in caplog.text:
            await asyncio.sleep(0.02)
    writer.close()
    [record] = [r for r in caplog.records if "ws error" in r.getMessage()]
    assert "1011" in record.getMessage()
    assert record.levelno == logging.DEBUG
