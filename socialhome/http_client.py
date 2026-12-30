"""The one place Social Home builds an outbound HTTP client (wirehawk).

Every :class:`~wirehawk.client.AsyncClient` the household or the connection
server opens goes through :func:`new_client`, so the defaults Social Home
needs that are not wirehawk's own are set once:

* **No proxy from the environment** (``trust_env=False``). wirehawk honours
  ``HTTPS_PROXY`` by default; a household's federation traffic must not
  silently flow through a proxy an add-on host happens to export.
* **A default budget** (:data:`DEFAULT_TIMEOUT`): five minutes for the
  whole request and 30 s to connect, no per-read limit. wirehawk's own
  default has no total deadline but a 30 s read gap.
* **No redirect further inside** (:data:`REDIRECTS`): a server on the
  internet can't send a request on to a private or loopback address, nor a
  LAN server to this machine. A local address the caller asked for itself
  is fine.
* **nbjson for ``json=`` bodies** (:data:`JSON_CODEC`), with non-``str``
  keys turned into strings. Bytes a signature covers never go through it:
  callers pass those as ``content=``.

:func:`total_timeout` is one deadline for the whole request and no
per-phase limit. :func:`response_json` parses only an answer whose
``Content-Type`` says JSON (:class:`UnexpectedContentType` otherwise) and
reads an empty body as ``None``.

:func:`read_capped` is the one capped read of a streamed body (with
:func:`declared_length` as its early out). :func:`parse_dialled_url` is the
one URL parser an outbound guard checks a URL from outside with: the
client's own (WHATWG) parser, so the host and port a guard vets are the
ones the client dials.
"""

from __future__ import annotations

import re
from collections.abc import AsyncIterable
from typing import Any, Unpack

import nbjson
from wirehawk import URL, InvalidURL, WirehawkError
from wirehawk.client import (
    AsyncClient,
    ClientOptions,
    RedirectConfig,
    RedirectZones,
    Response,
    Timeout,
)
from wirehawk.json import JSONCodec

#: ``json=`` bodies: compact nbjson, non-``str`` dict keys as strings.
JSON_CODEC: JSONCodec = JSONCodec(option=nbjson.OPT_NON_STR_KEYS)

#: Five minutes for the whole request, 30 s to connect, no per-read limit.
DEFAULT_TIMEOUT: Timeout = Timeout(
    connect=30.0, read=None, write=None, pool=None, total=300.0
)


#: A redirect leads to a server as public as the one that sent it, or more;
#: the next host's resolved, pinned address is what counts. Otherwise the
#: request fails with :class:`~wirehawk.AddressBlockedError` and connects to
#: nothing.
REDIRECTS: RedirectConfig = RedirectConfig(zones=RedirectZones.NO_MORE_PRIVATE)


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
    whatever the type); ``None`` for an empty body; ``ValueError`` for a
    body that does not parse. A streamed response is ``await resp.read()``
    first."""
    ctype = resp.headers.get("Content-Type", "").lower()
    if check_type and not _JSON_TYPE.match(ctype):
        raise UnexpectedContentType(resp.status_code, ctype)
    body = resp.content.strip()
    if not body:
        return None
    return nbjson.loads(body)


#: Schemes an outbound request goes over.
WEB_SCHEMES: frozenset[str] = frozenset({"http", "https"})


class UnsafeUrlError(ValueError):
    """A URL from outside that :func:`parse_dialled_url` refuses.

    ``reason`` is one of ``"malformed"``, ``"scheme"``, ``"no_host"``,
    ``"port"``, ``"userinfo"``."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


#: ``InvalidURL.error`` → :attr:`UnsafeUrlError.reason`; the others are
#: ``"malformed"``.
_REFUSED_AS: dict[str | None, str] = {
    "missing-scheme-non-relative-URL": "scheme",
    "unsupported-scheme": "scheme",
    "special-scheme-missing-following-solidus": "no_host",
    "host-missing": "no_host",
    "port-invalid": "port",
    "port-not-canonical": "port",
    "port-out-of-range": "port",
    "invalid-credentials": "userinfo",
}


def parse_dialled_url(url: str, *, schemes: frozenset[str] = WEB_SCHEMES) -> URL:
    """*url* parsed ONCE, by the parser the client dials with, for a guard
    to vet: scheme, ``host`` and ``effective_port`` of the result are what
    the request goes to.

    ``URL.parse(strict=True)`` leaves no room for two parsers to disagree: no
    backslash before the query, no whitespace / control character, no
    user-info (an empty ``@`` too), ``//`` and a host after the scheme, and
    host and port in their plain spelling (not ``127.1``, ``0x7f.1``,
    ``:080``). An internationalised name is fine and comes back in its IDNA
    form. *schemes* are the allowed ones. Raises :class:`UnsafeUrlError`
    otherwise.
    """
    try:
        parsed = URL.parse(url, strict=True)
    except InvalidURL as exc:
        raise UnsafeUrlError(_REFUSED_AS.get(exc.error, "malformed")) from exc
    if parsed.scheme not in schemes:
        raise UnsafeUrlError("scheme")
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
    # The defaults come first: wirehawk applies the options in their order, and
    # a ``redirects=`` after a caller's ``follow_redirects=False`` undoes it.
    merged: ClientOptions = {
        "trust_env": False,
        "timeout": DEFAULT_TIMEOUT,
        "json": JSON_CODEC,
        "redirects": REDIRECTS,
        **options,
    }
    return AsyncClient(**merged)


__all__ = [
    "DEFAULT_TIMEOUT",
    "JSON_CODEC",
    "REDIRECTS",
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
