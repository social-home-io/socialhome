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

:func:`read_capped` is the one capped read of a streamed body (with
:func:`declared_length` as its early out). :func:`parse_dialled_url` is the one URL parser an outbound guard checks a
URL from outside with: the client's own (WHATWG) parser, so the host and
port a guard vets are the ones the client dials.
"""

from __future__ import annotations

import re
from collections.abc import AsyncIterable
from typing import Any, Unpack

import nbjson
from wirehawk import URL, WirehawkError
from wirehawk.client import AsyncClient, ClientOptions, Response, Timeout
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


#: Never in a URL from outside: whitespace, control characters, and the
#: backslash (``urlsplit`` reads it as host text, WHATWG as ``/``).
URL_FORBIDDEN = re.compile(r"[\x00-\x20\x7f\\]")

#: ``scheme:`` at the start of a URL.
_URL_SCHEME = re.compile(r"[A-Za-z][A-Za-z0-9+.-]*:")

#: Where a URL's authority ends.
_AUTHORITY_END = re.compile(r"[/?#]")

#: Schemes an outbound request goes over.
WEB_SCHEMES: frozenset[str] = frozenset({"http", "https"})


class UnsafeUrlError(ValueError):
    """A URL from outside that :func:`parse_dialled_url` refuses.

    ``reason`` is one of ``"malformed"``, ``"scheme"``, ``"no_host"``,
    ``"port"``, ``"userinfo"``."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def parse_dialled_url(url: str, *, schemes: frozenset[str] = WEB_SCHEMES) -> URL:
    """*url* parsed ONCE, by the parser the client dials with, for a guard
    to vet: scheme, ``host`` and ``effective_port`` of the result are what
    the request goes to.

    Only the plain ``scheme://host[:port]/…`` shape is accepted, with no
    room for two parsers to disagree: no backslash anywhere, no
    whitespace / control character, no user-info (an empty ``@`` too), a
    scheme in *schemes* followed by ``//`` and a non-empty host. Raises
    :class:`UnsafeUrlError` otherwise.
    """
    if URL_FORBIDDEN.search(url):
        raise UnsafeUrlError("malformed")
    match = _URL_SCHEME.match(url)
    if match is None or match.group()[:-1].lower() not in schemes:
        raise UnsafeUrlError("scheme")
    rest = url[match.end() :]
    if not rest.startswith("//"):
        raise UnsafeUrlError("no_host")
    authority = _AUTHORITY_END.split(rest[2:], maxsplit=1)[0]
    if "@" in authority:
        raise UnsafeUrlError("userinfo")
    if authority.startswith("["):
        host, _, port = authority.partition("]")
        port = port.removeprefix(":")
    else:
        host, _, port = authority.partition(":")
    if not host:
        raise UnsafeUrlError("no_host")
    if port and (not port.isdigit() or int(port) > 65535):
        raise UnsafeUrlError("port")
    try:
        parsed = URL.parse(url)
    except ValueError as exc:
        raise UnsafeUrlError("malformed") from exc
    if not parsed.host:
        raise UnsafeUrlError("no_host")
    if parsed.username or parsed.password:
        raise UnsafeUrlError("userinfo")
    return parsed


def declared_length(response: Response) -> int | None:
    """*response*'s ``Content-Length`` as a number, or ``None`` when it has
    none (or an unreadable one) — sender-supplied, so only an early out
    before :func:`read_capped`, never a substitute for it."""
    raw = response.headers.get("Content-Length")
    if raw is None:
        return None
    try:
        return int(raw)
    except ValueError:
        return None


async def read_capped(
    chunks: AsyncIterable[bytes],
    max_bytes: int,
    *,
    stop_after: bytes | None = None,
) -> tuple[bytes, bool]:
    """The one capped read of a streamed body (``response.iter_bytes()``):
    ``(body, cut)``.

    Reads to the end of a body of at most *max_bytes* (``cut`` is
    ``False``). Past the cap it stops at the chunk that crossed it —
    nothing after it is pulled off the socket, nothing more than that one
    chunk is held — and returns the first *max_bytes* bytes with ``cut``
    ``True``; the caller decides whether that is a truncation or a refusal.
    With ``stop_after`` (lower-case), it also stops right after the first
    case-insensitive occurrence of that marker within the cap (``cut``
    ``True``), searched only in the new chunk plus a marker-long overlap,
    so the scan stays linear.
    """
    buf = bytearray()
    async for chunk in chunks:
        if not chunk:
            continue
        start = max(0, len(buf) - len(stop_after) + 1) if stop_after else 0
        buf.extend(chunk)
        if stop_after:
            at = bytes(buf[start:]).lower().find(stop_after)
            if at != -1:
                end = start + at + len(stop_after)
                if end <= max_bytes:
                    return bytes(buf[:end]), True
        if len(buf) > max_bytes:
            return bytes(buf[:max_bytes]), True
    return bytes(buf), False


def new_client(**options: Unpack[ClientOptions]) -> AsyncClient:
    """An :class:`AsyncClient` with Social Home's defaults (module docstring);
    any keyword overrides them. The keywords are ``AsyncClient``'s own
    (:class:`~wirehawk.client.ClientOptions`), so a caller's options are
    type-checked exactly as on ``AsyncClient(...)``."""
    options.setdefault("trust_env", False)
    options.setdefault("timeout", DEFAULT_TIMEOUT)
    options.setdefault("json", JSON_CODEC)
    return AsyncClient(**options)


__all__ = [
    "DEFAULT_TIMEOUT",
    "JSON_CODEC",
    "URL_FORBIDDEN",
    "WEB_SCHEMES",
    "UnexpectedContentType",
    "UnsafeUrlError",
    "declared_length",
    "new_client",
    "parse_dialled_url",
    "read_capped",
    "response_json",
    "total_timeout",
]
