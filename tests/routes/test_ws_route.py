"""HTTP/WebSocket tests for /api/ws."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging

import pytest
from wirehawk import WebSocketHandshakeError, WirehawkError, WSMsgType

from socialhome.app_keys import user_service_key, ws_manager_key
from socialhome.repositories.user_repo import SqliteUserRepo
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


async def _ended(ws) -> tuple[int, str]:
    """The close *ws* gets; frames before it are skipped."""
    try:
        while True:
            msg = await asyncio.wait_for(ws.receive(), timeout=2.0)
            if msg.type is not WSMsgType.TEXT:
                return ws.close_code, ws.close_reason
    finally:
        await ws.close()


async def _add_other_admin(client) -> None:
    """Another admin, so a deprovision isn't refused as the last one's."""
    await client._db.enqueue(
        "INSERT INTO users(username, user_id, display_name, is_admin)"
        " VALUES('other', 'other-id', 'Other', 1)"
    )


async def _mint(client) -> tuple[str, str]:
    """A second token of the signed-in person: its id and the token."""
    resp = await client.post(
        "/api/me/tokens", json={"label": "tablet"}, headers=_auth(client._tok)
    )
    assert resp.status_code == 201
    body = resp.json()
    return body["token_id"], body["token"]


def _auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


async def test_deprovisioning_closes_the_persons_open_sockets(client):
    """Fable: an open WebSocket outlived a deprovision (its token no longer
    signs in, but the live session kept receiving frames)."""
    await _add_other_admin(client)
    ws = await client.websocket(f"/api/ws?token={client._tok}")
    await client.server.app[user_service_key].deprovision("admin")
    assert await _ended(ws) == (1008, "signed out")


async def test_a_socket_opened_as_its_person_is_deprovisioned_is_closed(
    client, monkeypatch
):
    """Fable 4: a deprovision landing after the handshake's token lookup and
    before the socket is open still ends it."""
    await _add_other_admin(client)
    real = SqliteUserRepo.get_user_by_token_hash

    async def lookup_then_deprovision(self, token_hash):
        user = await real(self, token_hash)
        monkeypatch.setattr(SqliteUserRepo, "get_user_by_token_hash", real)
        await client.server.app[user_service_key].deprovision("admin")
        return user

    monkeypatch.setattr(
        SqliteUserRepo, "get_user_by_token_hash", lookup_then_deprovision
    )
    with contextlib.suppress(WirehawkError):  # ended before or after the 101
        ws = await client.websocket(f"/api/ws?token={client._tok}")
        assert await _ended(ws) == (1008, "signed out")
    assert client.server.app[ws_manager_key].connection_count() == 0


@pytest.mark.parametrize("path", ["/api/me/tokens/{}", "/api/admin/tokens/{}"])
async def test_revoking_a_token_closes_its_sockets_only(client, path):
    token_id, token = await _mint(client)
    theirs = await client.websocket(f"/api/ws?token={token}")
    mine = await client.websocket(f"/api/ws?token={client._tok}")
    resp = await client.delete(path.format(token_id), headers=_auth(client._tok))
    assert resp.status_code == 204
    assert await _ended(theirs) == (1008, "signed out")
    await mine.send_text("ping")
    assert (await asyncio.wait_for(mine.receive(), 2.0)).data == "pong"
    await mine.close()


async def test_revoking_the_token_of_the_request_still_answers_it(client):
    token_id, token = await _mint(client)
    ws = await client.websocket(f"/api/ws?token={token}")
    resp = await client.delete(f"/api/me/tokens/{token_id}", headers=_auth(token))
    assert resp.status_code == 204
    assert await _ended(ws) == (1008, "signed out")
    assert (await client.get("/api/me", headers=_auth(token))).status_code == 401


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
