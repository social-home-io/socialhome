"""The test client for socialhome's own servers, shaped as wirehawk's.

The GFS serves with ``wirehawk.web``; the household app and the wall
dashboard still run on aiohttp's server until they move too. Tests talk to
all of them through :class:`AsyncTestClient` / :class:`AsyncTestServer`
here, whose surface is a subset of ``wirehawk.testing.AsyncTestClient`` /
``AsyncTestServer`` (same names, same signatures). Given a
``wirehawk.web.Application`` (or a ``wirehawk.testing.AsyncTestServer``),
both hand back wirehawk's own test server and client; the aiohttp branch
below goes when the last aiohttp app moves (it is only that branch).

The client is wirehawk's real :class:`~wirehawk.client.AsyncClient` — the
responses (``status_code``, ``json()``, ``text``, ``content``,
``headers.get_all()``, ...), the websockets (``send_text``,
``receive(timeout=)``, ``close_code``, ...) and the errors are wirehawk's
own. Only the server under it is aiohttp's ``TestServer``, run with the
settings production uses (handlers are not cancelled when the client hangs
up, which is also what the wirehawk server does).

Two helpers wirehawk does not have: :func:`response_cookies` (until
wirehawk #72 gives responses ``cookies``) and :func:`mime`.
"""

from __future__ import annotations

from collections.abc import Mapping
from http.cookies import SimpleCookie
from types import TracebackType
from typing import Any, Self

from aiohttp import web
from aiohttp.test_utils import BaseTestServer
from wirehawk import testing as wh_testing
from wirehawk import web as wh_web
from wirehawk.client import AsyncClient, AsyncResponse
from wirehawk.http import URL

from tests.app_overrides import ProductionLikeTestServer

__all__ = [
    "AsyncTestClient",
    "AsyncTestServer",
    "mime",
    "response_cookies",
]


def response_cookies(response: AsyncResponse) -> SimpleCookie:
    """The cookies *response* set: a mapping of name to
    :class:`http.cookies.Morsel` built from its ``Set-Cookie`` headers (what
    aiohttp's ``resp.cookies`` gave).

    Stop-gap until wirehawk #72 adds ``Response.cookies``; delete this
    helper once wirehawk has it.
    """
    jar: SimpleCookie = SimpleCookie()
    for header in response.headers.get_all("set-cookie"):
        jar.load(header)
    return jar


def mime(response: AsyncResponse) -> str:
    """The media type of *response* (its ``Content-Type`` without parameters)."""
    return response.headers["Content-Type"].split(";")[0]


class AsyncTestServer:
    """``wirehawk.testing.AsyncTestServer``'s surface over aiohttp's test server.

    Serves ``app`` on ``host`` (default ``127.0.0.1``) and a free port.
    """

    __test__ = False  # not a pytest test class

    def __new__(cls, app: Any, *args: Any, **kwargs: Any) -> Any:
        if isinstance(app, wh_web.Application):
            # A wirehawk app: wirehawk's own test server.
            return wh_testing.AsyncTestServer(app, *args, **kwargs)
        # aiohttp branch — removed once no server is aiohttp any more.
        return super().__new__(cls)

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

    def __new__(cls, server: Any, *args: Any, **kwargs: Any) -> Any:
        if isinstance(server, wh_web.Application | wh_testing.AsyncTestServer):
            # A wirehawk app or server: wirehawk's own test client, never
            # through HTTP(S)_PROXY (as below).
            kwargs.setdefault("trust_env", False)
            return wh_testing.AsyncTestClient(server, *args, **kwargs)
        # aiohttp branch — removed once no server is aiohttp any more.
        return super().__new__(cls)

    def __init__(
        self,
        server: AsyncTestServer | web.Application,
        *,
        cookies: Mapping[str, str] | None = None,
        **kwargs: Any,
    ) -> None:
        if isinstance(server, web.Application):
            server = AsyncTestServer(server)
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

    async def __aenter__(self) -> Self:
        await self.start()
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.close()
