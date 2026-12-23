"""Hand-rolled stand-ins for a wirehawk ``AsyncClient`` and its responses.

Production code reads an answer two ways: buffered
(``resp = await client.get(...)``) and streamed
(``async with client.stream("GET", ...) as resp``). :class:`FakeResponse`
serves both — it is awaitable *and* an async context manager — and carries
the wirehawk response surface the code under test touches (``status_code``,
``headers``, ``content``, ``text``, ``json()``, ``read()``,
``iter_bytes()``). :class:`StreamFromVerbs` gives a stub client with
``get`` / ``post`` / … methods the matching ``stream(method, url, **kw)``.

Prefer the ``wirehawk_mock`` fixture (a real client against canned routes)
for new tests; these are for the stubs that script many answers by hand.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Generator, Mapping
from typing import Any, Self

import nbjson
from wirehawk import Headers
from wirehawk.client import HTTPStatusError

_UNSET: Any = object()


class FakeResponse:
    """A wirehawk-shaped answer. ``json=`` sets the body (and a JSON
    ``Content-Type``), ``text=`` / ``content=`` set it raw."""

    def __init__(
        self,
        status_code: int = 200,
        *,
        json: Any = _UNSET,
        text: str | None = None,
        content: bytes | None = None,
        headers: Mapping[str, str] | None = None,
        chunk_size: int = 65536,
    ) -> None:
        self.status_code = status_code
        self.headers = Headers(headers or {})
        if json is not _UNSET:
            self.content = nbjson.dumps(json)
            self.headers.setdefault("Content-Type", "application/json")
        elif text is not None:
            self.content = text.encode()
            self.headers.setdefault("Content-Type", "text/plain; charset=utf-8")
        else:
            self.content = content or b""
        self._chunk_size = chunk_size
        self.closed = False

    @property
    def text(self) -> str:
        return self.content.decode("utf-8", "replace")

    def json(self) -> Any:
        return nbjson.loads(self.content)

    def raise_for_status(self) -> FakeResponse:
        if self.status_code >= 400:
            raise HTTPStatusError(
                f"HTTP {self.status_code}", request=None, response=self
            )  # type: ignore[arg-type]
        return self

    async def read(self) -> bytes:
        return self.content

    async def iter_bytes(self) -> AsyncIterator[bytes]:
        for i in range(0, len(self.content), self._chunk_size):
            yield self.content[i : i + self._chunk_size]

    def __await__(self) -> Generator[Any, None, Self]:
        if False:  # pragma: no cover — makes this a generator
            yield
        return self

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *exc: object) -> None:
        self.closed = True


class _Answer:
    """An answer still to come: awaitable (buffered) and an async context
    manager (streamed), like a wirehawk request."""

    def __init__(self, fetch: Awaitable[Any]) -> None:
        self._fetch = fetch

    def __await__(self) -> Generator[Any, None, Any]:
        return self._fetch.__await__()

    async def __aenter__(self) -> Any:
        return await self._fetch

    async def __aexit__(self, *exc: object) -> None:
        return None


def via_test_client(request: Awaitable[Any]) -> _Answer:
    """Route a wirehawk-shaped call through the server test client
    (:mod:`tests.http_harness`; *request* is e.g. ``tc.post(path, json=...)``):
    awaitable and an async context manager, like a real wirehawk request."""
    return _Answer(request)


class StreamFromVerbs:
    """Mixin: ``stream(method, url, **kw)`` calls the stub's own verb method
    (``get`` / ``post`` / ``put`` / ``patch`` / ``delete``)."""

    __slots__ = ()

    def stream(self, method: str, url: str, **kw: Any) -> Any:
        return getattr(self, method.lower())(url, **kw)


__all__ = ["FakeResponse", "StreamFromVerbs", "via_test_client"]
