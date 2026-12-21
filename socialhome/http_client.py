"""The one place Social Home builds an outbound HTTP client (wirehawk).

Every :class:`~wirehawk.client.AsyncClient` the household or the connection
server opens goes through :func:`new_client`, so the defaults that differ
between wirehawk and the aiohttp client this replaced are pinned once:

* **No proxy from the environment** (``trust_env=False``). wirehawk honours
  ``HTTPS_PROXY`` by default; aiohttp did not, and a household's federation
  traffic must not silently start flowing through a proxy an add-on host
  happens to export.
* **aiohttp's default budget** (:data:`DEFAULT_TIMEOUT`): five minutes for
  the whole request and 30 s to connect, no per-read limit. wirehawk's own
  default has no total deadline but a 30 s read gap.
* **nbjson for ``json=`` bodies** (:data:`JSON_CODEC`), with non-``str``
  keys turned into strings — the same text :func:`socialhome.json_text.
  dumps_str` produced for aiohttp's ``json_serialize``. Bytes a signature
  covers never go through it: callers pass those as ``content=``.

:func:`total_timeout` is aiohttp's ``ClientTimeout(total=…)``: one deadline
for the whole request and no per-phase limit. :func:`response_json` is
aiohttp's ``await resp.json()``: it parses only an answer whose
``Content-Type`` says JSON (:class:`UnexpectedContentType` otherwise) and
reads an empty body as ``None``.
"""

from __future__ import annotations

import re
from typing import Any

import nbjson
from wirehawk import WirehawkError
from wirehawk.client import AsyncClient, Response, Timeout
from wirehawk.json import JSONCodec

#: ``json=`` bodies: compact nbjson, non-``str`` dict keys as strings.
JSON_CODEC: JSONCodec = JSONCodec(option=nbjson.OPT_NON_STR_KEYS)

#: aiohttp's ``ClientSession`` default (``total=300, sock_connect=30``).
DEFAULT_TIMEOUT: Timeout = Timeout(
    connect=30.0, read=None, write=None, pool=None, total=300.0
)


def total_timeout(seconds: float) -> Timeout:
    """One deadline of *seconds* for the whole request — connect, upload,
    redirects and body included — and no per-phase limit."""
    return Timeout(connect=None, read=None, write=None, pool=None, total=seconds)


#: A JSON media type (``application/json``, ``application/problem+json``).
_JSON_TYPE = re.compile(r"^application/(?:[\w.+-]+?\+)?json")


class UnexpectedContentType(WirehawkError):
    """The answer's ``Content-Type`` is not JSON, so it is not parsed as
    JSON — whatever the body looks like (a proxy's HTML error page, a
    captive portal). A :class:`~wirehawk.WirehawkError`, like any other
    failed exchange."""

    def __init__(self, status: int, content_type: str) -> None:
        super().__init__(
            f"Attempt to decode JSON with unexpected mimetype: {content_type!r}"
            f" (HTTP {status})"
        )
        self.status = status
        self.content_type = content_type


def response_json(resp: Response, *, check_type: bool = True) -> Any:
    """*resp*'s body as JSON — only when its ``Content-Type`` is a JSON
    type (else :class:`UnexpectedContentType`; ``check_type=False`` parses
    whatever the type, like aiohttp's ``json(content_type=None)``); ``None``
    for an empty body; ``ValueError`` for a body that does not parse. A
    streamed response is ``await resp.read()`` first."""
    ctype = resp.headers.get("Content-Type", "").lower()
    if check_type and not _JSON_TYPE.match(ctype):
        raise UnexpectedContentType(resp.status_code, ctype)
    body = resp.content.strip()
    if not body:
        return None
    return nbjson.loads(body)


def new_client(**options: Any) -> AsyncClient:
    """An :class:`AsyncClient` with Social Home's defaults (module docstring);
    any keyword overrides them (``AsyncClient`` options)."""
    options.setdefault("trust_env", False)
    options.setdefault("timeout", DEFAULT_TIMEOUT)
    options.setdefault("json", JSON_CODEC)
    return AsyncClient(**options)


__all__ = [
    "DEFAULT_TIMEOUT",
    "JSON_CODEC",
    "UnexpectedContentType",
    "new_client",
    "response_json",
    "total_timeout",
]
