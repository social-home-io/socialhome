"""The test client and server for socialhome's own servers and for the
fake peers its clients talk to.

wirehawk's :class:`~wirehawk.testing.AsyncTestServer` as it is, its
:class:`~wirehawk.testing.AsyncTestClient` kept off ``HTTP(S)_PROXY``, and
:func:`mime`, :func:`raw_exchange` and :func:`refuse_client_requests`.
"""

from __future__ import annotations

import asyncio
from typing import Any
from urllib.parse import urlsplit

import pytest
from wirehawk import testing, web
from wirehawk.client import AsyncClient, AsyncResponse
from wirehawk.testing import AsyncTestServer

__all__ = [
    "AsyncTestClient",
    "AsyncTestServer",
    "mime",
    "raw_exchange",
    "refuse_client_requests",
]


#: ``hardening.SECURITY_HEADERS`` as a client sees them.
SENT_SECURITY_HEADERS = {
    "X-Frame-Options": "SAMEORIGIN",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "strict-origin-when-cross-origin",
    "Permissions-Policy": "camera=(self), microphone=(self), geolocation=(self)",
    "X-XSS-Protection": "0",
}

#: ``hardening.GFS_SECURITY_HEADERS`` as a client sees them.
SENT_GFS_SECURITY_HEADERS = SENT_SECURITY_HEADERS | {
    "Permissions-Policy": "camera=(), microphone=(), geolocation=()",
}


def mime(response: AsyncResponse) -> str:
    """The media type of *response* (its ``Content-Type`` without parameters)."""
    return response.headers["Content-Type"].split(";")[0]


class AsyncTestClient(testing.AsyncTestClient):
    """wirehawk's test client, never through a proxy from the environment."""

    __test__ = False  # not a pytest test class

    def __init__(
        self, server: AsyncTestServer | web.Application, **kwargs: Any
    ) -> None:
        kwargs.setdefault("trust_env", False)
        super().__init__(server, **kwargs)


def refuse_client_requests(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Every request or WebSocket a wirehawk client opens from now on raises
    ``AssertionError``; returns the list they are noted in
    (``"METHOD url"``)."""
    calls: list[str] = []

    async def _send(_self: AsyncClient, request: Any, **_kw: Any) -> None:
        calls.append(f"{request.method} {request.url}")
        raise AssertionError(f"unexpected HTTP request: {calls[-1]}")

    async def _websocket(_self: AsyncClient, url: Any, **_kw: Any) -> None:
        calls.append(f"WEBSOCKET {url}")
        raise AssertionError(f"unexpected WebSocket: {url}")

    monkeypatch.setattr(AsyncClient, "send", _send)
    monkeypatch.setattr(AsyncClient, "websocket", _websocket)
    return calls


async def raw_exchange(
    target: AsyncTestClient | AsyncTestServer, data: bytes, *, wait: float = 5.0
) -> bytes:
    """Send *data* on a fresh connection to *target* and return what the
    server answers until it closes, or until *wait* passes. For requests a
    client would normalise or refuse to send."""
    url = urlsplit(target.url("/"))
    reader, writer = await asyncio.open_connection(url.hostname, url.port)
    got = bytearray()
    try:
        writer.write(data)
        await writer.drain()
        async with asyncio.timeout(wait):
            while chunk := await reader.read(65536):
                got += chunk
    except TimeoutError, ConnectionError:
        pass
    finally:
        writer.close()
    return bytes(got)
