"""HTTP/WebSocket tests for /api/stt/stream."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterable, AsyncIterator
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest
from wirehawk import WebSocketClosed, web

from socialhome.app_keys import stt_service_key
from socialhome.http_client import new_client, total_timeout
from socialhome.platform.ha import client as ha_client_module
from socialhome.platform.ha.client import HaClient
from socialhome.platform.ha.providers import HaSTTProvider
from socialhome.services.stt_service import SttService


class _FakeSttService:
    """Stand-in for SttService that records audio and returns a preset result."""

    def __init__(
        self,
        *,
        supported: bool = True,
        text: str = "hello world",
        raise_exc: Exception | None = None,
    ) -> None:
        self.supported = supported
        self._text = text
        self._raise = raise_exc
        self.received: list[bytes] = []
        self.kwargs: dict = {}
        self.done = asyncio.Event()

    async def transcribe_stream(
        self,
        audio_stream: AsyncIterable[bytes],
        *,
        language: str = "en",
        sample_rate: int = 16000,
        channels: int = 1,
    ) -> str:
        self.kwargs = {
            "language": language,
            "sample_rate": sample_rate,
            "channels": channels,
        }
        async for chunk in audio_stream:
            self.received.append(chunk)
        self.done.set()
        if self._raise is not None:
            raise self._raise
        return self._text


async def test_requires_auth(client):
    """Unauthenticated WS handshake is rejected before upgrade."""
    r = await client.get("/api/stt/stream")
    assert r.status_code == 401


async def test_unsupported_closes_with_error_frame(make_client):
    """When the adapter does not support STT, server sends error and closes."""
    client = await make_client({stt_service_key: _FakeSttService(supported=False)})
    ws = await client.websocket(f"/api/stt/stream?token={client._tok}")
    try:
        msg = await asyncio.wait_for(ws.receive(), timeout=2.0)
        payload = json.loads(msg.data)
        assert payload["type"] == "error"
        assert "not configured" in payload["detail"].lower()
    finally:
        await ws.close()


async def test_happy_path_streams_audio_and_returns_final(make_client):
    """Full start → binary → end → final exchange."""
    fake = _FakeSttService(text="transcribed sentence")
    client = await make_client({stt_service_key: fake})

    ws = await client.websocket(f"/api/stt/stream?token={client._tok}")
    try:
        await ws.send_text(
            json.dumps(
                {
                    "type": "start",
                    "language": "de",
                    "sample_rate": 22050,
                    "channels": 1,
                }
            )
        )
        await ws.send_bytes(b"PCMFRAME1")
        await ws.send_bytes(b"PCMFRAME2")
        await ws.send_text(json.dumps({"type": "end"}))

        msg = await asyncio.wait_for(ws.receive(), timeout=2.0)
        payload = json.loads(msg.data)
    finally:
        await ws.close()

    assert payload == {"type": "final", "text": "transcribed sentence"}
    assert fake.received == [b"PCMFRAME1", b"PCMFRAME2"]
    assert fake.kwargs == {"language": "de", "sample_rate": 22050, "channels": 1}


async def test_missing_start_frame_errors(make_client):
    """An initial binary frame (not start JSON) is rejected."""
    client = await make_client({stt_service_key: _FakeSttService()})
    ws = await client.websocket(f"/api/stt/stream?token={client._tok}")
    try:
        await ws.send_bytes(b"bytes-before-start")
        msg = await asyncio.wait_for(ws.receive(), timeout=2.0)
        payload = json.loads(msg.data)
        assert payload["type"] == "error"
    finally:
        await ws.close()


async def test_bad_start_json_errors(make_client):
    """Malformed start frame closes with error."""
    client = await make_client({stt_service_key: _FakeSttService()})
    ws = await client.websocket(f"/api/stt/stream?token={client._tok}")
    try:
        await ws.send_text("not json at all")
        msg = await asyncio.wait_for(ws.receive(), timeout=2.0)
        payload = json.loads(msg.data)
        assert payload["type"] == "error"
    finally:
        await ws.close()


async def test_adapter_failure_sends_error_frame(make_client):
    """An exception from the adapter surfaces as an error frame."""
    fake = _FakeSttService(raise_exc=RuntimeError("engine crashed"))
    client = await make_client({stt_service_key: fake})

    ws = await client.websocket(f"/api/stt/stream?token={client._tok}")
    try:
        await ws.send_text(json.dumps({"type": "start"}))
        await ws.send_bytes(b"x")
        await ws.send_text(json.dumps({"type": "end"}))
        msg = await asyncio.wait_for(ws.receive(), timeout=2.0)
        payload = json.loads(msg.data)
        assert payload["type"] == "error"
    finally:
        await ws.close()


# ── Against a Home Assistant that answers when it likes ──────────────────


class _HaStt:
    """The STT endpoint of a fake Home Assistant.

    ``mode``: ``refuse`` answers 404 without reading the body, ``hang``
    reads nothing and never answers, ``listen`` reads it all and then
    answers, ``think`` reads it all and never answers.
    """

    def __init__(self) -> None:
        self.mode = "listen"
        self.body = b""
        self.heard = asyncio.Event()
        self.over = asyncio.Event()

    async def __call__(self, request: web.AsyncRequest) -> web.Response:
        if self.mode == "refuse":
            return web.Response(status=404)
        if self.mode != "hang":
            async for chunk in request.iter_chunks():
                self.body += chunk
                self.heard.set()
        if self.mode != "listen":
            await self.over.wait()
        return web.json_response({"result": "success", "text": "hello from ha"})


class _RecordingSttService(SttService):
    """The real service; remembers its calls to see how they ended."""

    __slots__ = ("calls",)

    def __init__(self, adapter) -> None:
        super().__init__(adapter)
        self.calls: list[tuple[asyncio.Task, AsyncIterable[bytes]]] = []

    async def transcribe_stream(self, audio_stream, **kw) -> str:
        self.calls.append((asyncio.current_task(), audio_stream))
        return await super().transcribe_stream(audio_stream, **kw)


@pytest.fixture
async def ha_stt(wirehawk_async_server):
    """``(fake HA endpoint, SttService on the real HA client)``."""
    endpoint = _HaStt()
    ha = web.Application()
    ha.add_route("POST", "/api/stt/{entity_id}", endpoint)
    server = await wirehawk_async_server(ha)
    async with new_client() as session:
        client = HaClient(session, str(server.base_url).rstrip("/"), "tok")
        provider = HaSTTProvider(
            SimpleNamespace(_client=client, _options={"stt_entity_id": "stt.x"})
        )
        adapter = SimpleNamespace(
            supports_stt=True, stream_transcribe_audio=provider.stream_transcribe
        )
        yield endpoint, _RecordingSttService(adapter)
        endpoint.over.set()


@asynccontextmanager
async def _dictation(client) -> AsyncIterator:
    """A started dictation; the connection is dropped at the end."""
    ws = await client.websocket(f"/api/stt/stream?token={client._tok}")
    try:
        await ws.send_text(json.dumps({"type": "start"}))
        yield ws
    finally:
        ws.abort()


async def _keep_talking(ws) -> None:
    """A browser whose user holds the button: audio until the socket ends."""
    try:
        while True:
            await ws.send_bytes(b"\x00" * 640)
            await asyncio.sleep(0.001)
    except WebSocketClosed:
        pass


async def _assert_nothing_left(service: _RecordingSttService) -> None:
    """The one transcription ended and its audio source is closed, and so is
    every task the route started."""
    [(task, audio)] = service.calls
    async with asyncio.timeout(5):
        while not task.done() or audio.ag_frame is not None or _stt_tasks():
            await asyncio.sleep(0.01)


def _stt_tasks() -> list[asyncio.Task]:
    return [
        t
        for t in asyncio.all_tasks()
        if "routes/stt.py" in str(t.get_stack(limit=1))
        or "transcribe" in str(t.get_coro())
    ]


@pytest.mark.parametrize("mode", ["refuse", "hang"])
async def test_ha_ends_first_while_the_browser_keeps_sending(
    make_client, ha_stt, monkeypatch, mode
):
    """HA refuses at once, or never answers and the call times out, while the
    user is still talking: they get the error, not a dead microphone."""
    endpoint, service = ha_stt
    endpoint.mode = mode
    monkeypatch.setattr(ha_client_module, "_STT_TIMEOUT", total_timeout(0.5))
    client = await make_client({stt_service_key: service})
    async with _dictation(client) as ws:
        talking = asyncio.create_task(_keep_talking(ws))
        try:
            msg = await asyncio.wait_for(ws.receive(), timeout=5.0)
            assert json.loads(msg.data) == {
                "type": "error",
                "detail": "Transcription failed.",
            }
            msg = await asyncio.wait_for(ws.receive(), timeout=5.0)
            assert msg.type is web.WSMsgType.CLOSE
        finally:
            talking.cancel()
            await asyncio.gather(talking, return_exceptions=True)
        await _assert_nothing_left(service)


@pytest.mark.parametrize("orderly", [True, False])
@pytest.mark.parametrize("ended", [True, False])
async def test_the_browser_leaves_before_the_result(
    make_client, ha_stt, orderly, ended
):
    """A closed tab or a lost connection, mid-sentence or while waiting for
    the text, ends the call to HA too."""
    endpoint, service = ha_stt
    endpoint.mode = "think"
    client = await make_client({stt_service_key: service})
    async with _dictation(client) as ws:
        await ws.send_bytes(b"PCM")
        await asyncio.wait_for(endpoint.heard.wait(), 5.0)
        if ended:
            await ws.send_text(json.dumps({"type": "end"}))
        if orderly:
            await ws.close()
        else:
            ws.abort()
        await _assert_nothing_left(service)
    assert service.calls[0][0].cancelled()


async def test_a_dictation_through_ha(make_client, ha_stt):
    """More audio than the queue holds arrives whole and in order."""
    endpoint, service = ha_stt
    client = await make_client({stt_service_key: service})
    chunks = [bytes([i]) * 640 for i in range(200)]
    async with _dictation(client) as ws:
        for chunk in chunks:
            await ws.send_bytes(chunk)
        await ws.send_text(json.dumps({"type": "end"}))
        msg = await asyncio.wait_for(ws.receive(), timeout=5.0)
        assert json.loads(msg.data) == {"type": "final", "text": "hello from ha"}
        await _assert_nothing_left(service)
    assert endpoint.body == b"".join(chunks)
