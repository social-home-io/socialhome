"""The test client for socialhome's own servers, shaped as wirehawk's.

The household app, the GFS and the wall dashboard still run on aiohttp's
server; they move to ``wirehawk.web`` later. Tests talk to them through
:class:`AsyncTestClient` / :class:`AsyncTestServer` here, whose surface is
a subset of ``wirehawk.testing.AsyncTestClient`` / ``AsyncTestServer``
(same names, same signatures), so that move swaps this module's
implementation and leaves the test bodies alone.

The client is wirehawk's real :class:`~wirehawk.client.AsyncClient` — the
responses (``status_code``, ``json()``, ``text``, ``content``,
``headers.get_all()``, ...), the websockets (``send_text``,
``receive(timeout=)``, ``close_code``, ...) and the errors are wirehawk's
own. Only the server under it is aiohttp's ``TestServer``, run with the
settings production uses (handlers are not cancelled when the client hangs
up, which is also what the wirehawk server does).

The one addition wirehawk does not have yet is ``response.cookies``
(:class:`CookieResponse`), until wirehawk #72 ships.
"""

from __future__ import annotations

from collections.abc import AsyncIterable, Mapping
from dataclasses import dataclass
from http.cookies import SimpleCookie
from types import TracebackType
from typing import Any, Self

import aiohttp
import nbjson
from aiohttp import web
from aiohttp.test_utils import BaseTestServer
from wirehawk import Headers
from wirehawk.client import AsyncClient, AsyncResponse, Request
from wirehawk.http import URL

from tests.app_overrides import ProductionLikeTestServer

__all__ = [
    "AsyncTestClient",
    "AsyncTestServer",
    "CookieResponse",
    "StreamedResponse",
    "post_streamed",
    "response_cookies",
    "serve",
]


class CookieResponse(AsyncResponse):
    """A wirehawk ``AsyncResponse`` plus ``cookies``.

    Stop-gap until wirehawk #72 adds ``Response.cookies``: the cookies the
    response set, a mapping of name to :class:`http.cookies.Morsel` built
    from its ``Set-Cookie`` headers (what aiohttp's ``resp.cookies`` gave).
    Delete this class, and the ``send`` override below, once wirehawk has it.
    """

    __slots__ = ()

    @property
    def cookies(self) -> SimpleCookie:
        return response_cookies(self)


def response_cookies(response: AsyncResponse) -> SimpleCookie:
    """The cookies *response* set (its ``Set-Cookie`` headers), for a
    response of any wirehawk client — wirehawk #72 stop-gap, like
    :class:`CookieResponse`."""
    jar: SimpleCookie = SimpleCookie()
    for header in response.headers.get_all("set-cookie"):
        jar.load(header)
    return jar


class AsyncTestServer:
    """``wirehawk.testing.AsyncTestServer``'s surface over aiohttp's test server.

    Serves ``app`` on ``host`` (default ``127.0.0.1``) and a free port.
    """

    __test__ = False  # not a pytest test class

    def __init__(
        self,
        app: web.Application,
        *,
        host: str = "127.0.0.1",
        port: int = 0,
    ) -> None:
        self.app = app
        self._server: BaseTestServer = ProductionLikeTestServer(
            app, host=host, port=port
        )
        self._started = False

    @classmethod
    def _wrap(cls, server: BaseTestServer) -> AsyncTestServer:
        """Adopt an aiohttp test server a test built itself."""
        self = cls.__new__(cls)
        self.app = getattr(server, "app", None)
        self._server = server
        self._started = server.port is not None
        return self

    @property
    def started(self) -> bool:
        return self._started

    @property
    def host(self) -> str:
        return self._server.host

    @property
    def port(self) -> int:
        if self._server.port is None:
            raise RuntimeError(f"{type(self).__name__} is not started")
        return self._server.port

    @property
    def scheme(self) -> str:
        return self._server.scheme

    @property
    def base_url(self) -> str:
        """``scheme://host:port`` of the running server."""
        return f"{self.scheme}://{self.host}:{self.port}"

    def url(self, path: str = "") -> str:
        """Absolute URL for ``path`` on this server."""
        if path and not path.startswith("/"):
            path = "/" + path
        return self.base_url + path

    async def start(self) -> None:
        if self._started:
            raise RuntimeError(f"{type(self).__name__} already started")
        await self._server.start_server()
        self._started = True

    async def close(self) -> None:
        """Stop the server (idempotent)."""
        if self._started:
            self._started = False
            await self._server.close()

    async def __aenter__(self) -> Self:
        await self.start()
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        await self.close()


class AsyncTestClient(AsyncClient):
    """``wirehawk.testing.AsyncTestClient``: a wirehawk ``AsyncClient`` bound
    to an :class:`AsyncTestServer`.

    Relative URLs go to the server; keyword arguments are ``AsyncClient``
    options (``cookie_jar=False``, ``follow_redirects=False``, ...).
    :meth:`start` starts the server unless it runs already; :meth:`close`
    stops it if :meth:`start` started it.
    """

    __test__ = False  # not a pytest test class

    def __init__(
        self,
        server: AsyncTestServer | web.Application,
        *,
        cookies: Mapping[str, str] | None = None,
        **kwargs: Any,
    ) -> None:
        if isinstance(server, web.Application):
            server = AsyncTestServer(server)
        elif isinstance(server, BaseTestServer):
            # Transitional: an aiohttp test server a test configured itself.
            server = AsyncTestServer._wrap(server)
        kwargs.setdefault("trust_env", False)  # never via HTTP(S)_PROXY
        super().__init__(cookies=cookies, **kwargs)
        self.server = server
        self._owns_server = False

    @property
    def app(self) -> web.Application:
        return self.server.app

    def url(self, path: str = "") -> str:
        return self.server.url(path)

    async def start(self) -> None:
        if not self.server.started:
            await self.server.start()
            self._owns_server = True
        self.base_url = URL.parse(self.server.base_url)

    async def close(self) -> None:
        """Close the connections, then stop the server if :meth:`start` started it."""
        await super().close()
        if self._owns_server:
            self._owns_server = False
            await self.server.close()

    async def send(self, request: Request, **kwargs: Any) -> AsyncResponse:
        # wirehawk #72 stop-gap: see CookieResponse.
        response = await super().send(request, **kwargs)
        response.__class__ = CookieResponse
        return response

    async def __aenter__(self) -> Self:
        await self.start()
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.close()


def serve(app: web.Application | AsyncTestServer, **kwargs: Any) -> AsyncTestClient:
    """``async with serve(app) as client:`` — start ``app``, hand back its
    client, stop both on exit (``AsyncTestClient(app)`` in wirehawk)."""
    return AsyncTestClient(app, **kwargs)


# --- wirehawk #61: streamed uploads -----------------------------------------
# wirehawk's client takes a request body as bytes only, so a chunked upload
# (no Content-Length, the body an async iterator) still goes through a raw
# aiohttp session. Replace with ``client.post(..., content=gen())`` once
# wirehawk streams request bodies.


@dataclass(frozen=True, slots=True)
class StreamedResponse:
    """The answer to :func:`post_streamed`, read the wirehawk way."""

    status_code: int
    headers: Headers
    content: bytes

    @property
    def text(self) -> str:
        return self.content.decode()

    def json(self) -> Any:
        return nbjson.loads(self.content)


async def post_streamed(
    client: AsyncTestClient,
    path: str,
    body: AsyncIterable[bytes],
    *,
    headers: Mapping[str, str] | None = None,
) -> StreamedResponse:
    """POST ``body`` chunked (no Content-Length) to ``path`` on ``client``'s server."""
    async with (
        aiohttp.ClientSession(trust_env=False) as session,
        session.post(client.url(path), data=body, headers=headers) as resp,
    ):
        return StreamedResponse(
            resp.status, Headers(list(resp.headers.items())), await resp.read()
        )
