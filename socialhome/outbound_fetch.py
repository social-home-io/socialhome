"""Fetch a URL a *user* typed — without letting it reach the household's LAN.

Every other outbound request this household makes goes to an address it
chose (Home Assistant, a paired peer, a connection server, the map tile
server). A link preview is different: the URL comes from whatever a member
pasted into a post, and the request leaves from inside the household's
network. Without a guard, ``http://192.168.1.1/`` or
``http://homeassistant.local:8123/api/`` would turn the preview feature into
a way to read the router's admin page (SSRF).

:class:`OutboundFetcher` refuses anything that is not a plain public web
page, and checks it at the moment the socket opens, not only when the URL
was parsed:

* **Scheme / shape.** The URL is parsed once, by the client's own (WHATWG)
  parser (:func:`~socialhome.http_client.parse_dialled_url`), so the host
  and port checked are the ones dialled; a spelling two parsers may read
  differently (a backslash, ``127.1``) is refused. ``http`` and ``https``
  only (never ``file:``, ``data:``, ``ftp:``, …); a host is required; user-info
  (``user:pass@host``, even an empty ``@``) is refused; the port must be
  in :data:`ALLOWED_PORTS` (80 / 443).
* **Address.** The host is resolved *here*, and every address it resolves
  to must be globally routable (:func:`is_public_address`) — loopback,
  RFC 1918, link-local, CGNAT (100.64/10), multicast, unspecified,
  reserved, IPv6 ULA / link-local / site-local, and IPv4 embedded in IPv6
  (``::ffff:10.0.0.1``, 6to4, Teredo) are all refused. A host written as a
  bare number (``2130706433``, ``0x7f.1``, ``0177.0.0.1``) is parsed the way
  the C resolver would parse it and vetted as the address it names.
* **Pinning.** The connection is made to the vetted address through a
  resolver that knows only that answer (:class:`_PinnedResolver`), so a DNS
  server that answers "public" to the check and "private" to the connect
  (DNS rebinding) never gets the second question. The client's
  ``address_filter`` (:meth:`_PinnedResolver.allows`) then admits only a
  pinned, public address for every connect — an IP-literal URL, which no
  resolver is asked about, included. TLS still verifies the certificate
  against the host name.
* **Redirects** are followed by hand, at most :data:`MAX_REDIRECTS`, and
  every hop is put through the same scheme / port / resolve / vet / pin
  steps as the first.
* **Budget.** One wall-clock deadline covers every hop, DNS included
  (:data:`TOTAL_TIMEOUT_S`); connect and each read have their own shorter
  timeouts, so a server that drips one byte a second (slow-loris) is cut
  off. The body is read in chunks and never past ``max_bytes``.
* **Anonymous.** No cookie jar, no ``Authorization``, no proxy from the
  environment, and a generic ``User-Agent`` — the request says nothing
  about the household.

Failures raise :class:`OutboundFetchRefused` with a short machine-readable
``reason``; callers treat every refusal the same way (no preview). Logs
carry the host name only — never the path or query, which may hold tokens.

Top level beside :mod:`socialhome.peer_http` (same discipline: standard
library + the HTTP client only).
"""

from __future__ import annotations

import asyncio
import ipaddress
import logging
import re
import socket
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Unpack
from urllib.parse import urlsplit

from wirehawk import URL, WirehawkError
from wirehawk.client import AsyncClient, ClientOptions, Limits, Response, Timeout
from wirehawk.client.addresses import normalize_address

from .http_client import (
    UnsafeUrlError,
    declared_length,
    new_client,
    parse_dialled_url,
    read_capped,
)

log = logging.getLogger(__name__)

#: Only the default web ports. A preview of ``host:8123`` is how an SSRF
#: probe of a LAN service looks; a real public page lives on 80 / 443.
ALLOWED_PORTS: frozenset[int] = frozenset({80, 443})

#: Schemes a user link may be fetched over.
ALLOWED_SCHEMES: frozenset[str] = frozenset({"http", "https"})

#: Redirect hops followed after the first request.
MAX_REDIRECTS: int = 3

#: Wall-clock budget for one :meth:`OutboundFetcher.fetch`, every hop and
#: DNS lookup included.
TOTAL_TIMEOUT_S: float = 5.0

#: Budget for opening one TCP (+ TLS) connection.
CONNECT_TIMEOUT_S: float = 3.0

#: Longest gap allowed between two reads of the response.
READ_TIMEOUT_S: float = 3.0

#: A User-Agent that names the software class, not the household.
USER_AGENT: str = "Mozilla/5.0 (compatible; SocialHomeLinkPreview/1.0)"

_REDIRECT_STATUSES: frozenset[int] = frozenset({301, 302, 303, 307, 308})

#: Resolves ``(host, port)`` to the IP address strings it names.
type HostResolver = Callable[[str, int], Awaitable[list[str]]]


class OutboundFetchRefused(Exception):
    """The URL was not fetched (or its answer not used).

    ``reason`` is a short token (``"scheme"``, ``"private_address"``,
    ``"too_large"``, ``"timeout"``, …) for logs and tests.
    """

    def __init__(self, reason: str, detail: str = "") -> None:
        super().__init__(f"{reason}: {detail}" if detail else reason)
        self.reason = reason


@dataclass(slots=True, frozen=True)
class FetchResult:
    """One successful fetch."""

    #: The URL that answered (after any redirects).
    url: str
    #: Lower-cased media type without parameters (``text/html``).
    content_type: str
    #: The ``charset`` parameter of ``Content-Type``, if any.
    charset: str | None
    body: bytes
    #: ``True`` when the body was cut at ``max_bytes`` (``truncate=True``).
    truncated: bool


def _host_for_log(url: str) -> str:
    try:
        return urlsplit(url).hostname or "?"
    except ValueError:
        return "?"


def _embedded_ipv4(ip: ipaddress.IPv6Address) -> ipaddress.IPv4Address | None:
    """The IPv4 address an IPv6 address carries, if it is one of the
    transition forms that route to it (mapped, 6to4, Teredo client)."""
    if ip.ipv4_mapped is not None:
        return ip.ipv4_mapped
    if ip.sixtofour is not None:
        return ip.sixtofour
    if ip.teredo is not None:
        return ip.teredo[1]
    return None


def is_public_address(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """``True`` only for a globally routable unicast address.

    ``is_global`` already excludes private, loopback, link-local, CGNAT,
    reserved, documentation and ULA ranges; multicast and unspecified are
    excluded explicitly (some multicast scopes count as global). An IPv6
    address that embeds an IPv4 one is judged by the embedded address too.
    """
    if ip.is_multicast or ip.is_unspecified or ip.is_loopback or ip.is_link_local:
        return False
    if ip.is_private or ip.is_reserved or not ip.is_global:
        return False
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.is_site_local:
            return False
        inner = _embedded_ipv4(ip)
        if inner is not None and not is_public_address(inner):
            return False
    return True


def parse_ip_literal(
    host: str,
) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    """The address *host* names when it is written as an address.

    Besides the canonical forms, accepts the legacy IPv4 spellings the C
    resolver (``inet_aton``) accepts — ``2130706433``, ``0x7f000001``,
    ``0177.0.0.1``, ``127.1`` — so they are vetted as the address they
    really are rather than handed to DNS. ``None`` for a host name.
    """
    bare = host.strip("[]")
    try:
        return ipaddress.ip_address(bare)
    except ValueError:
        pass
    # ``inet_aton`` only ever accepts digits, dots and hex letters/x.
    if bare and all(c in "0123456789abcdefxABCDEFX." for c in bare):
        try:
            return ipaddress.IPv4Address(socket.inet_aton(bare))
        except OSError:
            return None
    return None


async def system_resolve(host: str, port: int) -> list[str]:
    """Resolve *host* through the operating system's resolver."""
    loop = asyncio.get_running_loop()
    infos = await loop.getaddrinfo(
        host, port, type=socket.SOCK_STREAM, proto=socket.IPPROTO_TCP
    )
    return [str(info[4][0]) for info in infos]


class _PinnedResolver:
    """Answers only the one host it was built for, with the addresses that
    were already vetted — the connection never asks DNS again.

    :meth:`allows` is the client's ``address_filter``: only a pinned address
    that is (still) public is ever dialled."""

    __slots__ = ("_addresses", "_host", "_pinned")

    def __init__(self, host: str, addresses: list[str]) -> None:
        self._host = host.lower()
        self._addresses = list(addresses)
        # The client normalises an address before the filter sees it
        # (``::ffff:a.b.c.d`` → ``a.b.c.d``): pin that form.
        self._pinned = frozenset(normalize_address(a) for a in addresses)

    async def __call__(self, host: str, port: int) -> list[str]:
        if host.lower() != self._host:
            raise OSError(f"unpinned host {host!r}")
        return list(self._addresses)

    def allows(
        self,
        host: str,
        address: ipaddress.IPv4Address | ipaddress.IPv6Address,
        port: int,
    ) -> bool:
        return address in self._pinned and is_public_address(address)


def _pinned_client(target: _Target, **options: Unpack[ClientOptions]) -> AsyncClient:
    """A client that can only reach *target*'s vetted addresses and sends no
    cookie (:func:`~socialhome.http_client.new_client` already takes no
    proxy from the environment)."""
    pin = _PinnedResolver(target.host, target.addresses)
    # Set last: the pin, the filter and the cookie-less jar are never a
    # caller's to override.
    options["resolver"] = pin
    options["address_filter"] = pin.allows
    options["cookie_jar"] = False
    options["dns_cache_ttl"] = None
    return new_client(**options)


def _media_type(response: Response) -> tuple[str, str | None]:
    """``(media type, charset)`` of *response*'s ``Content-Type`` — the
    media type lower-cased without parameters
    (``application/octet-stream`` when the header is absent, as HTTP says),
    the charset ``None`` when not given."""
    raw = response.headers.get("Content-Type")
    if not raw:
        return "application/octet-stream", None
    mime, *params = raw.split(";")
    charset: str | None = None
    for param in params:
        name, _, value = param.partition("=")
        if name.strip().lower() == "charset":
            charset = value.strip().strip('"') or None
    return mime.strip().lower(), charset


@dataclass(slots=True, frozen=True)
class _Target:
    #: The URL exactly as the client will request it (already IDNA-encoded).
    url: URL
    #: ``url.host`` — the host the client connects to and asks the
    #: resolver for, never the Unicode spelling ``urlsplit`` returns.
    host: str
    port: int
    addresses: list[str]


#: Never in a ``Location``: whitespace, control characters and the backslash,
#: which the join would drop or read as ``/``.
_LOCATION_FORBIDDEN = re.compile(r"[\x00-\x20\x7f\\]")

_SHAPE_REASONS: dict[str, str] = {"scheme": "scheme", "userinfo": "userinfo"}


def _parse_shape(url: str, *, allowed_ports: frozenset[int] | None) -> URL:
    """*url* parsed once by the client's own parser
    (:func:`~socialhome.http_client.parse_dialled_url`) and checked: the
    scheme, host and port vetted here are the ones the client dials."""
    if not isinstance(url, str) or not url or len(url) > 2048:
        raise OutboundFetchRefused("malformed")
    try:
        parsed = parse_dialled_url(url, schemes=ALLOWED_SCHEMES)
    except UnsafeUrlError as exc:
        reason = _SHAPE_REASONS.get(exc.reason, "malformed")
        detail = "no host" if exc.reason == "no_host" else ""
        raise OutboundFetchRefused(reason, detail) from exc
    port = parsed.effective_port
    if allowed_ports is not None and port not in allowed_ports:
        raise OutboundFetchRefused("port", str(port))
    return parsed


def check_url_shape(
    url: str, *, allowed_ports: frozenset[int] | None = ALLOWED_PORTS
) -> tuple[str, str, int]:
    """Validate scheme / host / user-info / port; return ``(scheme, host, port)``
    as the client will dial them.

    ``allowed_ports=None`` accepts any port (a connection server may listen
    on one of its own; the address check is what keeps it off the LAN).
    Raises :class:`OutboundFetchRefused` on any violation.
    """
    parsed = _parse_shape(url, allowed_ports=allowed_ports)
    return parsed.scheme, parsed.host, parsed.effective_port


async def _vet_target(
    url: str, resolve: HostResolver, *, allowed_ports: frozenset[int] | None
) -> _Target:
    """Check *url*'s shape, resolve its host HERE and refuse it unless every
    address is public (see the module docstring)."""
    # ONE parse, by the client's own parser: a second parser (``urlsplit``)
    # disagrees with WHATWG on backslashes, UTS46 mapping (U+1FBF1 is ASCII
    # ``1`` to WHATWG only) and IPv4 shorthand, and every disagreement is a
    # host or port vetted here but not the one dialled.
    parsed = _parse_shape(url, allowed_ports=allowed_ports)
    host = parsed.host
    port = parsed.effective_port
    literal = parse_ip_literal(host)
    if literal is None and (":" in host or host.replace(".", "").isdigit()):
        # The client skips the resolver for anything it reads as an IP,
        # so it MUST be a parseable address.
        raise OutboundFetchRefused("malformed", "ambiguous address")
    if literal is not None:
        if not is_public_address(literal):
            raise OutboundFetchRefused("private_address", host)
        return _Target(url=parsed, host=host, port=port, addresses=[str(literal)])
    try:
        raw = await resolve(host, port)
    except (OSError, UnicodeError, ValueError) as exc:
        raise OutboundFetchRefused("dns", host) from exc
    if not raw:
        raise OutboundFetchRefused("dns", host)
    addresses: list[str] = []
    for value in raw:
        try:
            ip = ipaddress.ip_address(value.split("%", 1)[0])
        except ValueError as exc:
            raise OutboundFetchRefused("dns", host) from exc
        # One private answer is enough to refuse: a name that resolves
        # to both a public and a LAN address is the rebinding setup.
        if not is_public_address(ip):
            raise OutboundFetchRefused("private_address", host)
        addresses.append(str(ip))
    return _Target(url=parsed, host=host, port=port, addresses=addresses)


class OutboundFetcher:
    """Guarded GET for user-supplied URLs (see the module docstring)."""

    __slots__ = ("_resolve", "_total_timeout", "_verify")

    def __init__(
        self,
        *,
        resolver: HostResolver = system_resolve,
        total_timeout_s: float = TOTAL_TIMEOUT_S,
        verify: bool = True,
    ) -> None:
        self._resolve = resolver
        self._total_timeout = total_timeout_s
        self._verify = verify

    async def _vet(self, url: str) -> _Target:
        return await _vet_target(url, self._resolve, allowed_ports=ALLOWED_PORTS)

    async def fetch(
        self,
        url: str,
        *,
        accept: frozenset[str],
        max_bytes: int,
        truncate: bool = False,
        timeout_s: float | None = None,
        stop_after: bytes | None = None,
    ) -> FetchResult:
        """GET *url* under every rule in the module docstring.

        ``accept`` lists the media types the answer may carry (anything
        else is refused). A body longer than ``max_bytes`` is refused, or —
        with ``truncate=True`` (HTML, whose ``<head>`` comes first) — cut
        at ``max_bytes`` and returned. ``stop_after`` (``truncate=True``
        only) ends the read right after the first case-insensitive
        occurrence of that marker — the rest of the body is never
        downloaded, and the result counts as ``truncated``. ``timeout_s`` can only shorten the fetcher's
        total deadline (a caller sharing one budget across fetches).
        """
        if stop_after is not None and (not truncate or not stop_after):
            raise ValueError("stop_after needs truncate=True and a marker")
        if stop_after is not None:
            stop_after = stop_after.lower()
        budget = self._total_timeout
        if timeout_s is not None:
            budget = min(budget, timeout_s)
        if budget <= 0:
            raise OutboundFetchRefused("timeout")
        try:
            async with asyncio.timeout(budget):
                return await self._fetch_hops(
                    url,
                    accept=accept,
                    max_bytes=max_bytes,
                    truncate=truncate,
                    stop_after=stop_after,
                )
        except TimeoutError as exc:
            log.info("link fetch timed out (host=%s)", _host_for_log(url))
            raise OutboundFetchRefused("timeout") from exc

    async def _fetch_hops(
        self,
        url: str,
        *,
        accept: frozenset[str],
        max_bytes: int,
        truncate: bool,
        stop_after: bytes | None,
    ) -> FetchResult:
        current = url
        for _hop in range(MAX_REDIRECTS + 1):
            target = await self._vet(current)
            outcome = await self._get_once(
                target,
                accept=accept,
                max_bytes=max_bytes,
                truncate=truncate,
                stop_after=stop_after,
            )
            if isinstance(outcome, FetchResult):
                return outcome
            # A redirect: resolved against the current URL by the client's
            # parser, then re-vetted on the next pass exactly like the first
            # URL. A ``Location`` with a backslash is refused before the
            # join could normalise it away.
            if _LOCATION_FORBIDDEN.search(outcome):
                raise OutboundFetchRefused("malformed", "redirect")
            try:
                current = str(URL.parse(current).join(outcome))
            except ValueError as exc:
                raise OutboundFetchRefused("bad_redirect") from exc
        raise OutboundFetchRefused("too_many_redirects")

    async def _get_once(
        self,
        target: _Target,
        *,
        accept: frozenset[str],
        max_bytes: int,
        truncate: bool,
        stop_after: bytes | None,
    ) -> FetchResult | str:
        """One request. Returns the result, or the ``Location`` to follow."""
        headers = {
            "User-Agent": USER_AGENT,
            "Accept": ", ".join(sorted(accept)) + ", */*;q=0.1",
            "Accept-Language": "en",
        }
        client = _pinned_client(
            target,
            timeout=Timeout(
                connect=CONNECT_TIMEOUT_S,
                read=READ_TIMEOUT_S,
                write=READ_TIMEOUT_S,
                pool=CONNECT_TIMEOUT_S,
            ),
            limits=Limits(keepalive=False),
            follow_redirects=False,
            headers=headers,
            user_agent=USER_AGENT,
            verify=self._verify,
        )
        try:
            async with client.stream("GET", target.url) as resp:
                if resp.status_code in _REDIRECT_STATUSES:
                    location = resp.headers.get("Location")
                    if not location:
                        raise OutboundFetchRefused("bad_redirect")
                    return location
                if resp.status_code != 200:
                    raise OutboundFetchRefused("status", str(resp.status_code))
                ctype, charset = _media_type(resp)
                if ctype not in accept:
                    raise OutboundFetchRefused("content_type", ctype)
                declared = declared_length(resp)
                if declared is not None and declared > max_bytes and not truncate:
                    raise OutboundFetchRefused("too_large")
                body, cut = await read_capped(
                    resp.iter_bytes(), max_bytes, stop_after=stop_after
                )
                if cut and not truncate:
                    raise OutboundFetchRefused("too_large")
                return FetchResult(
                    url=str(resp.url),
                    content_type=ctype,
                    charset=charset,
                    body=body,
                    truncated=cut,
                )
        except OutboundFetchRefused:
            raise
        except (WirehawkError, OSError, ValueError) as exc:
            log.info(
                "link fetch failed (host=%s): %s",
                target.host,
                type(exc).__name__,
            )
            raise OutboundFetchRefused("network", type(exc).__name__) from exc
        finally:
            await client.close()


#: The ``User-Agent`` of a :func:`open_pinned_session` request: the software
#: name only — no version, no platform, nothing that splits households.
PINNED_SESSION_USER_AGENT: str = "SocialHome"

#: Default budget of a :func:`open_pinned_session` request.
PINNED_SESSION_TIMEOUT = Timeout(
    connect=CONNECT_TIMEOUT_S, read=None, write=None, pool=None, total=15
)


async def open_pinned_session(
    url: str,
    *,
    resolver: HostResolver = system_resolve,
    verify: bool = True,
    timeout: Timeout = PINNED_SESSION_TIMEOUT,
) -> AsyncClient:
    """A session for requests to the origin of *url* — an address ANOTHER
    household handed us (a connection server on a space owner's signed list,
    v_57) — that can only ever reach what *url*'s host resolves to right now,
    and only when every one of those addresses is public.

    The same scheme / user-info / resolve / vet / pin rules as
    :meth:`OutboundFetcher.fetch`, minus the port allow-list (a GFS may
    listen on a port of its own) and minus redirect-following: the caller
    sends with ``follow_redirects=False``, a request to any other host
    fails in the pinned resolver, and the client's address filter dials
    nothing but a vetted public address. Anonymous like every request here — no
    cookie jar, no proxy from the environment, and a neutral ``User-Agent``
    (:data:`PINNED_SESSION_USER_AGENT`). The caller closes it.

    Raises :class:`OutboundFetchRefused` (``reason`` ``"dns"`` for a name
    that does not resolve now, ``"private_address"`` for one that resolves
    into a private range, ``"malformed"`` / ``"scheme"`` / ``"userinfo"``
    for a bad URL).
    """
    target = await _vet_target(url, resolver, allowed_ports=None)
    return _pinned_client(
        target,
        timeout=timeout,
        user_agent=PINNED_SESSION_USER_AGENT,
        verify=verify,
    )
