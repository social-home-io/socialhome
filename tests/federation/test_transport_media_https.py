"""The HTTPS leg of binary media (proto v_81): one ``fed-media-v1`` body
POSTed to the peer's own inbox URL as raw bytes — no JSON, no base64, no
new path (Home Assistant's inbox relay forwards it unchanged)."""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, patch

import nbjson
import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer
from wirehawk import ConnectError

from socialhome.domain.federation import (
    DeliveryResult,
    InstanceSource,
    PairingStatus,
    RemoteInstance,
)
from socialhome.federation import media_framing as mf
from socialhome.federation.media_https_backoff import MediaPostResult
from socialhome.federation.transport import FederationTransport, HttpsInboxTransport
from socialhome.http_client import new_client
from tests.http_fakes import StreamFromVerbs


def _instance(url: str) -> RemoteInstance:
    return RemoteInstance(
        id="peer",
        display_name="peer",
        remote_identity_pk="aa" * 32,
        key_self_to_remote="enc",
        key_remote_to_self="enc",
        remote_inbox_url=url,
        local_inbox_id="wh-peer",
        status=PairingStatus.CONFIRMED,
        source=InstanceSource.MANUAL,
    )


@pytest.fixture
async def media_server():
    hits: list[tuple[str, str, bytes]] = []
    status: dict = {"code": 200, "headers": {}, "answer": {"status": "ok"}}

    async def media(request: web.Request) -> web.Response:
        hits.append(
            (request.path, request.content_type, await request.read()),
        )
        if isinstance(status["answer"], list):
            # The answer in fragments, each flushed on its own — what a slow
            # link or a relay that streams the body delivers.
            resp = web.StreamResponse(status=status["code"])
            resp.content_type = "application/json"
            await resp.prepare(request)
            for part in status["answer"]:
                await resp.write(part)
                await asyncio.sleep(0.05)
            await resp.write_eof()
            return resp
        if isinstance(status["answer"], bytes):
            return web.Response(body=status["answer"], status=status["code"])
        return web.json_response(
            status["answer"], status=status["code"], headers=status["headers"]
        )

    app = web.Application()
    app.router.add_post("/federation/inbox/{inbox_id}", media)
    srv = TestServer(app, host="127.0.0.1")
    await srv.start_server()
    async with new_client() as session:

        async def _factory():
            return session

        yield srv, HttpsInboxTransport(client_factory=_factory), hits, status
    await srv.close()


async def _signal(*_a) -> DeliveryResult:  # pragma: no cover — never signalled
    raise AssertionError("no signalling on the media HTTPS leg")


async def test_send_media_posts_raw_bytes_to_the_inbox_url_itself(media_server):
    srv, wt, hits, _ = media_server
    inst = _instance(f"http://127.0.0.1:{srv.port}/federation/inbox/abc")
    body = mf.encode_body(b'{"h":1}', bytes(range(20)))
    res = await wt.send_media(instance=inst, body=body)
    assert res == MediaPostResult(ok=True, status_code=200)
    assert hits == [
        ("/federation/inbox/abc", "application/octet-stream", body),
    ]


async def test_send_media_reads_the_answers_receipt_when_asked(media_server):
    """I3: the inbox's ``web_receipt`` comes back for an announced address."""
    srv, wt, _hits, status = media_server
    status["answer"] = {"status": "ok", "web_receipt": {"suite": "s", "mac": "m"}}
    inst = _instance(f"http://127.0.0.1:{srv.port}/federation/inbox/abc")
    res = await wt.send_media(instance=inst, body=b"x", want_receipt=True)
    assert res.ok and res.receipt == {"suite": "s", "mac": "m"}
    # Not asked: not read.
    assert (await wt.send_media(instance=inst, body=b"x")).receipt is None


async def test_a_probe_posts_the_json_envelope_and_reads_its_receipt(media_server):
    """Round 6: the probe that proves an announced address is an ordinary
    JSON envelope on the inbox URL; the answer's receipt comes back."""
    srv, wt, hits, status = media_server
    status["answer"] = {"status": "ok", "web_receipt": {"suite": "s", "mac": "m"}}
    inst = _instance(f"http://127.0.0.1:{srv.port}/federation/inbox/abc")
    res = await wt.send_probe(instance=inst, envelope_dict={"msg_id": "m1"})
    assert res.ok and res.status_code == 200
    assert res.receipt == {"suite": "s", "mac": "m"}
    assert [(path, nbjson.loads(body)) for path, _ct, body in hits] == [
        ("/federation/inbox/abc", {"msg_id": "m1"})
    ]
    status["code"] = 503
    res = await wt.send_probe(instance=inst, envelope_dict={"msg_id": "m2"})
    assert not res.ok and res.status_code == 503 and res.receipt is None


async def test_an_answer_in_fragments_is_read_to_its_end(media_server):
    """Round-4 I4: ``read(n)`` returns what has ARRIVED — the receipt of an
    answer split over several network chunks is still read whole."""
    srv, wt, _hits, status = media_server
    body = nbjson.dumps({"status": "ok", "web_receipt": {"suite": "s", "mac": "m"}})
    status["answer"] = [body[:9], body[9:20], body[20:]]
    inst = _instance(f"http://127.0.0.1:{srv.port}/federation/inbox/abc")
    res = await wt.send_media(instance=inst, body=b"x", want_receipt=True)
    assert res.ok and res.receipt == {"suite": "s", "mac": "m"}


async def test_an_answer_past_the_cap_in_fragments_carries_no_receipt(media_server):
    srv, wt, _hits, status = media_server
    body = nbjson.dumps(
        {"status": "ok", "pad": "x" * 5000, "web_receipt": {"suite": "s", "mac": "m"}}
    )
    status["answer"] = [body[:2000], body[2000:]]
    inst = _instance(f"http://127.0.0.1:{srv.port}/federation/inbox/abc")
    res = await wt.send_media(instance=inst, body=b"x", want_receipt=True)
    assert res.ok and res.receipt is None


@pytest.mark.parametrize("answer", [b"not json", b"[1, 2]", b"x" * 10_000])
async def test_a_garbled_answer_carries_no_receipt(media_server, answer):
    srv, wt, _hits, status = media_server
    status["answer"] = answer
    inst = _instance(f"http://127.0.0.1:{srv.port}/federation/inbox/abc")
    res = await wt.send_media(instance=inst, body=b"x", want_receipt=True)
    assert res.ok and res.receipt is None


async def test_send_media_non_2xx_is_a_failure(media_server):
    srv, wt, _hits, status = media_server
    status["code"] = 404
    inst = _instance(f"http://127.0.0.1:{srv.port}/federation/inbox/abc")
    res = await wt.send_media(instance=inst, body=b"x")
    assert res == MediaPostResult(ok=False, status_code=404)


async def test_send_media_reports_a_429s_retry_after(media_server):
    srv, wt, _hits, status = media_server
    status["code"] = 429
    status["headers"] = {"Retry-After": "17"}
    inst = _instance(f"http://127.0.0.1:{srv.port}/federation/inbox/abc")
    res = await wt.send_media(instance=inst, body=b"x")
    assert res == MediaPostResult(ok=False, status_code=429, retry_after_s=17.0)


@pytest.mark.parametrize("value", ["soon", "-5", ""])
async def test_send_media_ignores_a_retry_after_it_cannot_read(media_server, value):
    srv, wt, _hits, status = media_server
    status["code"] = 429
    status["headers"] = {"Retry-After": value}
    inst = _instance(f"http://127.0.0.1:{srv.port}/federation/inbox/abc")
    res = await wt.send_media(instance=inst, body=b"x")
    assert res == MediaPostResult(ok=False, status_code=429, retry_after_s=None)


async def test_send_media_unreachable_peer_is_a_failure():
    async def _factory():
        class _Raising(StreamFromVerbs):
            def post(self, *a, **kw):
                raise ConnectError()

        return _Raising()

    wt = HttpsInboxTransport(client_factory=_factory)
    res = await wt.send_media(instance=_instance("https://p/wh"), body=b"x")
    assert res == MediaPostResult(ok=False, status_code=None)


@pytest.fixture(autouse=True)
def no_handshake():
    """The lazy RTC handshake the media leg kicks — stubbed here (its own
    tests live with the transport); exposed for the tests that check it."""
    with patch.object(
        FederationTransport, "_ensure_handshake", new_callable=AsyncMock
    ) as kick:
        yield kick


async def test_facade_frames_the_header_and_sealed_chunk(media_server):
    srv, wt, hits, _ = media_server
    t = FederationTransport(
        own_instance_id="self",
        https_inbox=wt,
        signaling_send=_signal,
    )
    inst = _instance(f"http://127.0.0.1:{srv.port}/federation/inbox/abc")
    header = {"msg_id": "m1", "signatures": {"ed25519": "s"}}
    res = await t.send_media_https(
        instance=inst, header_dict=header, payload_bytes=b"sealed"
    )
    assert res.ok
    [(_path, _ctype, body)] = hits
    suite, frame = mf.decode_body(body)
    assert suite == mf.MEDIA_FRAME_SUITE_V1
    assert frame.header == nbjson.dumps(header)  # signed bytes verbatim
    assert frame.payload == b"sealed"


async def test_facade_reports_a_refused_frame(media_server):
    srv, wt, _hits, status = media_server
    status["code"] = 429
    status["headers"] = {"Retry-After": "3"}
    t = FederationTransport(
        own_instance_id="self",
        https_inbox=wt,
        signaling_send=_signal,
    )
    inst = _instance(f"http://127.0.0.1:{srv.port}/federation/inbox/abc")
    res = await t.send_media_https(
        instance=inst, header_dict={"msg_id": "m"}, payload_bytes=b"x"
    )
    assert res == MediaPostResult(ok=False, status_code=429, retry_after_s=3.0)


async def test_facade_kicks_the_handshake_for_a_peer_without_a_connection(
    media_server, no_handshake
):
    """Media-only traffic still brings the channel up, as ``send`` does."""
    srv, wt, _hits, _ = media_server
    t = FederationTransport(
        own_instance_id="self", https_inbox=wt, signaling_send=_signal
    )
    inst = _instance(f"http://127.0.0.1:{srv.port}/federation/inbox/abc")
    await t.send_media_https(instance=inst, header_dict={"m": 1}, payload_bytes=b"x")
    no_handshake.assert_awaited_once_with(inst.id)


async def test_facade_respects_the_rtc_backoff(media_server, no_handshake):
    srv, wt, _hits, _ = media_server
    t = FederationTransport(
        own_instance_id="self", https_inbox=wt, signaling_send=_signal
    )
    inst = _instance(f"http://127.0.0.1:{srv.port}/federation/inbox/abc")
    with patch.object(FederationTransport, "_rtc_suppressed", return_value=True):
        await t.send_media_https(
            instance=inst, header_dict={"m": 1}, payload_bytes=b"x"
        )
    no_handshake.assert_not_awaited()


async def test_facade_never_posts_a_body_over_the_receivers_cap(media_server):
    srv, wt, hits, _ = media_server
    t = FederationTransport(
        own_instance_id="self", https_inbox=wt, signaling_send=_signal
    )
    inst = _instance(f"http://127.0.0.1:{srv.port}/federation/inbox/abc")
    res = await t.send_media_https(
        instance=inst,
        header_dict={"m": 1},
        payload_bytes=bytes(mf.HTTPS_MEDIA_MAX_BODY_BYTES),
    )
    # Reported as the 413 the receiver would answer, so the sender's
    # backoff turns the leg off for this peer instead of retrying it.
    assert res == MediaPostResult(ok=False, status_code=413)
    assert hits == []
