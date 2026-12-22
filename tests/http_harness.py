"""The test client and server for socialhome's own servers.

wirehawk's :class:`~wirehawk.testing.AsyncTestServer` as it is, its
:class:`~wirehawk.testing.AsyncTestClient` kept off ``HTTP(S)_PROXY``, and
:func:`mime`.
"""

from __future__ import annotations

from typing import Any

from wirehawk import testing, web
from wirehawk.client import AsyncResponse
from wirehawk.testing import AsyncTestServer

__all__ = [
    "AsyncTestClient",
    "AsyncTestServer",
    "mime",
]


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
