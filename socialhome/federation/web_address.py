"""A household's web address, announced to a household met through a GFS
(owner 2026-11-28, decision C).

Two households seated in a shared space through a GFS (``space_session``
rows) hold no address for each other by default. For a direct file
exchange (``services/space_media_direct``) the order is WebRTC → the other
household's own web address → the GFS relay, so the READER announces its
inbox address inside the sealed, signed request it sends the holder
(``SPACE_MEDIA_WANTED`` ``web_address``) — the holder then POSTs the
answer's binary media frames (v_81) there instead of through the relay.

The address comes from outside and the holder will connect to it, so it
is held to strict rules (every one has a test, ``tests/federation/
test_web_address.py``):

* **Only from that household, only for that household.** It is read from a
  request that passed the §24.11 pipeline as coming from that household
  (signed, sealed under the pair's session key) and kept for that
  household alone (:class:`WebAddresses`), in memory, for
  :data:`WEB_ADDRESS_TTL_S` — never stored, never relayed, never used for
  anyone else.
* **https only**, a host name with at least one dot or a public IP literal,
  port 443 or an unprivileged one (≥ 1024), an inbox path (no query, no
  dot segments), no credentials, no fragment, at most :data:`MAX_WEB_ADDRESS_CHARS`
  (:func:`check_web_address`).
* **Canonical, ASCII host.** The host is judged in the form the client
  connects to: plain ASCII (IDNA ``xn--`` names), no numeric IPv4
  shorthand, no numeric last label — so Unicode digits or dots never
  normalise into an IP literal after the check.
* **Public addresses only.** An IP literal must be public
  (:func:`is_public_ip`: not private, loopback, link-local, CGNAT,
  multicast, reserved, unspecified — nor such an address embedded in an
  IPv4-mapped, NAT64, 6to4 or Teredo IPv6 one). A name is resolved at
  EVERY connection by :class:`PublicOnlyResolver`, which refuses the whole
  name if ANY answer is not public — so a name that rebinds to an
  internal address later, or a redirect onto another name, is refused at
  connect time too. Last, the connector's socket factory
  (:func:`public_socket`) refuses to open a socket towards any
  non-public address, so nothing can skip the resolver. Redirects are followed at most once and only on the
  same host (:func:`~socialhome.peer_http.post_to_peer`).
* **Proven.** Answering 2xx proves nothing (any web server does): the
  inbox answers a binary media body with a :func:`web_receipt` — a MAC
  over the envelope's ``msg_id`` under the pair's session key, suite
  tagged — and the holder keeps using the address only while the receipt
  checks (:func:`check_web_receipt`). Until an address has answered once
  with a valid receipt (:meth:`WebAddresses.prove`), ANY other answer —
  an error status, a timeout — refuses it (round-5 I1); a proven one is
  refused on a 2xx without a valid receipt or a 4xx other than 429. A
  refused address is refused for that household (:meth:`WebAddresses.refuse`,
  each such address for :data:`WEB_ADDRESS_TTL_S`); that chunk and the rest
  go over the relay, and nothing marks the household reachable. A proven
  address answering 429, a 5xx or nothing is a busy or down inbox: backed
  off (``MediaHttpsBackoff``), not refused. At most one POST that proved
  nothing per household per minute.
* **Bounded.** The POST has the inbox timeout and the media body cap
  (``HTTPS_MEDIA_MAX_BODY_BYTES``); a household may change its address at
  most once per :data:`WEB_ADDRESS_MIN_CHANGE_S`; at most
  :data:`MAX_WEB_ADDRESSES` are kept (the oldest goes first).
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import ipaddress
import logging
import re
import socket
import time
from collections import OrderedDict
from collections.abc import Callable
from typing import Any
from urllib.parse import unquote, urlsplit

import aiohttp
from aiohttp.abc import AbstractResolver, ResolveResult
from aiohttp.resolver import DefaultResolver
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from yarl import URL

from ..peer_url import InvalidPeerUrlError, validate_peer_url

log = logging.getLogger(__name__)

#: The request field carrying the reader's own web address.
WEB_ADDRESS_FIELD: str = "web_address"
#: Longest web address taken.
MAX_WEB_ADDRESS_CHARS: int = 512
#: How long an announced address is used after its last announcement.
WEB_ADDRESS_TTL_S: float = 3600.0
#: A household may move its address at most this often.
WEB_ADDRESS_MIN_CHANGE_S: float = 60.0
#: Households whose address is kept (the least recently announced go).
MAX_WEB_ADDRESSES: int = 1024
#: Addresses kept refused per household (round-4 M1; the oldest goes).
MAX_REFUSED_PER_HOUSEHOLD: int = 8
#: One POST to an announced address may take this long.
WEB_ADDRESS_TIMEOUT_S: float = 15.0

#: The inbox answer's field proving it holds the pair's key (I3).
WEB_RECEIPT_FIELD: str = "web_receipt"
#: HKDF-SHA256 of the pair's directional session key (the key the sender
#: seals the chunk under), then HMAC-SHA256 over the envelope's msg_id.
RECEIPT_SUITE_HMAC_SHA256: str = "hkdf-sha256+hmac-sha256"
SUPPORTED_RECEIPT_SUITES: frozenset[str] = frozenset({RECEIPT_SUITE_HMAC_SHA256})
_RECEIPT_INFO: bytes = b"socialhome/web-address-receipt/v1"

_NAT64 = ipaddress.ip_network("64:ff9b::/96")
_NAT64_LOCAL = ipaddress.ip_network("64:ff9b:1::/48")
_NUMERIC_LABEL = re.compile(r"(?:0x[0-9a-f]*|[0-9]+)", re.IGNORECASE)


class UnsupportedReceiptSuite(ValueError):
    """A web receipt names a suite this household does not know."""


def _receipt_mac(session_key: bytes, msg_id: str) -> bytes:
    subkey = HKDF(
        algorithm=hashes.SHA256(), length=32, salt=None, info=_RECEIPT_INFO
    ).derive(session_key)
    return hmac.new(subkey, msg_id.encode("utf-8"), hashlib.sha256).digest()


def web_receipt(session_key: bytes, msg_id: str) -> dict[str, str]:
    """What an inbox answers a binary media body with once it validated
    and opened it (Fable round 3, I3): a MAC over the envelope's *msg_id*
    under the pair's session key — which only the household the envelope
    was sealed for holds. The sender requires it before it trusts an
    announced web address (:func:`check_web_receipt`)."""
    mac = _receipt_mac(session_key, msg_id)
    return {
        "suite": RECEIPT_SUITE_HMAC_SHA256,
        "mac": base64.urlsafe_b64encode(mac).decode("ascii").rstrip("="),
    }


def parse_web_receipt(answer: object) -> bytes:
    """The MAC of a receipt; :class:`UnsupportedReceiptSuite` for an
    unknown or missing suite (never a default), :class:`ValueError` /
    :class:`TypeError` for anything malformed."""
    if not isinstance(answer, dict):
        raise TypeError("no receipt")
    suite = answer.get("suite")
    if suite not in SUPPORTED_RECEIPT_SUITES:
        raise UnsupportedReceiptSuite(f"receipt suite {suite!r}")
    mac = answer.get("mac")
    if not isinstance(mac, str) or len(mac) > 64:
        raise ValueError("bad receipt")
    try:
        return base64.urlsafe_b64decode(mac + "=" * (-len(mac) % 4))
    except (binascii.Error, ValueError) as exc:
        raise ValueError("bad receipt") from exc


def check_web_receipt(session_key: bytes, msg_id: str, answer: object) -> bool:
    """Whether *answer* proves the inbox that took the envelope *msg_id*
    holds *session_key* (the key the sender sealed it under)."""
    try:
        mac = parse_web_receipt(answer)
    except ValueError, TypeError:
        return False
    return hmac.compare_digest(mac, _receipt_mac(session_key, msg_id))


def _refuse(message: str) -> InvalidPeerUrlError:
    return InvalidPeerUrlError(
        f"web_address is not a usable household address: {message}",
        field="web_address",
    )


def is_public_ip(value: str) -> bool:
    """Whether *value* is an IP address on the public internet — never a
    private, loopback, link-local, shared (CGNAT), multicast, reserved or
    unspecified one, nor one of those inside an IPv4-mapped, NAT64, 6to4 or
    Teredo IPv6 address."""
    try:
        addr = ipaddress.ip_address(value.strip("[]").split("%", 1)[0])
    except ValueError:
        return False
    if isinstance(addr, ipaddress.IPv6Address):
        embedded: list[ipaddress.IPv4Address] = []
        if addr.ipv4_mapped is not None:
            embedded.append(addr.ipv4_mapped)
        if addr.sixtofour is not None:
            embedded.append(addr.sixtofour)
        if addr.teredo is not None:
            embedded.extend(addr.teredo)
        if addr in _NAT64_LOCAL:
            return False
        if addr in _NAT64:
            embedded.append(ipaddress.IPv4Address(int(addr) & 0xFFFFFFFF))
        if any(not _public(v4) for v4 in embedded):
            return False
    return _public(addr)


def _public(addr: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    return bool(
        addr.is_global
        and not addr.is_private
        and not addr.is_loopback
        and not addr.is_link_local
        and not addr.is_multicast
        and not addr.is_reserved
        and not addr.is_unspecified
        # Round-5 M-d: deprecated IPv6 site-local (fec0::/10) is no public
        # address, whatever ``is_global`` says.
        and not getattr(addr, "is_site_local", False)
    )


def _numeric_ipv4(host: str) -> bool:
    """Whether the C resolver would read *host* as an IPv4 address — a
    shorthand (``127.1``), octal / hex parts (``0177.0.0.1``,
    ``0x7f.1``), one integer (``2130706433``) — or its last label is
    numeric, which no public name has (WHATWG reads such a host as IPv4)."""
    try:
        socket.inet_aton(host)
        return True
    except OSError:
        pass
    last = host.rsplit(".", 1)[-1]
    return bool(_NUMERIC_LABEL.fullmatch(last))


def check_web_address(url: object) -> str:
    """*url* unchanged if it may be used as an announced web address, else
    :class:`~socialhome.peer_url.InvalidPeerUrlError` (see the module
    docstring).

    The host is judged in the form the HTTP client connects to: the URL
    must be plain ASCII (a name in its IDNA ``xn--`` form) — full-width or
    circled digits and ideographic dots would otherwise normalise into an
    IP literal AFTER this check, and aiohttp skips the resolver for a
    literal (Fable round 3, I1). The socket factory
    (:func:`public_socket`) refuses a non-public address at connect time
    whatever the parser did."""
    if not isinstance(url, str) or not url:
        raise _refuse("empty or not text")
    if len(url) > MAX_WEB_ADDRESS_CHARS:
        raise _refuse("too long")
    if not url.isascii():
        raise _refuse("it must be plain ASCII (a name in its IDNA form)")
    validate_peer_url(url, field="web_address")
    parts = urlsplit(url)
    if parts.scheme.lower() != "https":
        raise _refuse("it must be https")
    if "#" in url:
        raise _refuse("an inbox address has no fragment")
    if "?" in url:
        raise _refuse("an inbox address has no query")
    try:
        sent_path = URL(url).path
    except ValueError as exc:
        raise _refuse("unreadable path") from exc
    # Re-review M5: judged in the form the client sends too (``%2e%2e``
    # decodes to a dot segment that yarl resolves away).
    if any(
        seg in (".", "..")
        for path in (parts.path, sent_path)
        for seg in path.split("/")
    ) or sent_path.rstrip("/") != unquote(parts.path).rstrip("/"):
        raise _refuse("an inbox address has no dot segments")
    try:
        port = parts.port
    except ValueError as exc:
        raise _refuse("unreadable port") from exc
    if port is not None and port != 443 and port < 1024:
        # Round-4 M3: a privileged port other than https' is another
        # service (SMTP, SSH…), never an inbox.
        raise _refuse("a privileged port other than 443")
    if parts.path.strip("/") == "":
        raise _refuse("it names no inbox")
    try:
        raw_host = URL(url).raw_host or ""
    except ValueError as exc:
        raise _refuse("unreadable host") from exc
    host = raw_host.rstrip(".").lower()
    if host != (parts.hostname or "").rstrip(".").lower():
        raise _refuse("the host is not in its canonical form")
    try:
        ipaddress.ip_address(host)
        literal = True
    except ValueError:
        literal = False
    if literal:
        if not is_public_ip(host):
            raise _refuse("not a public address")
        return url
    if _numeric_ipv4(host):
        raise _refuse("a numeric address must be written out in full")
    if (
        "." not in host
        or host == "localhost"
        or host.endswith((".local", ".localhost"))
    ):
        raise _refuse("not a public name")
    return url


def canonical_web_address(url: str) -> str:
    """*url* with its host in the IDNA ASCII form :func:`check_web_address`
    asks for (this household's own base may be an internationalised
    name)."""
    return str(URL(url))


def public_socket(addr_info: tuple[Any, ...]) -> socket.socket:
    """The connector's socket factory for announced addresses: refuse to
    open a socket towards a non-public address (:func:`is_public_ip`) —
    whatever the URL parser or the resolver produced, an IP literal
    included (aiohttp does not resolve those)."""
    family, type_, proto, _canon, sockaddr = addr_info
    if not is_public_ip(str(sockaddr[0])):
        log.warning("web address: refusing to connect to non-public %s", sockaddr[0])
        raise OSError(f"{sockaddr[0]} is not a public address")
    return socket.socket(family=family, type=type_, proto=proto)


class PublicOnlyResolver(AbstractResolver):
    """Resolve through *inner*; refuse the whole name if any answer is not
    a public address (:func:`is_public_ip`) — at every connection."""

    def __init__(self, inner: AbstractResolver | Any | None = None) -> None:
        self._inner = inner if inner is not None else DefaultResolver()

    async def resolve(
        self, host: str, port: int = 0, family: socket.AddressFamily = socket.AF_INET
    ) -> list[ResolveResult]:
        answers = await self._inner.resolve(host, port, family)
        if not answers or any(not is_public_ip(str(a["host"])) for a in answers):
            log.warning(
                "web address %s: resolves to a non-public address — refused", host
            )
            raise OSError(f"{host} does not resolve to public addresses only")
        return answers

    async def close(self) -> None:
        await self._inner.close()


class WebAddressSession:
    """The one HTTP client for announced web addresses: its connector
    resolves through :class:`PublicOnlyResolver`. Built on first use."""

    __slots__ = ("_session",)

    def __init__(self) -> None:
        self._session: aiohttp.ClientSession | None = None

    async def get(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(
                connector=aiohttp.TCPConnector(
                    resolver=PublicOnlyResolver(), socket_factory=public_socket
                ),
                trust_env=False,
            )
        return self._session

    async def close(self) -> None:
        if self._session is not None and not self._session.closed:
            await self._session.close()
        self._session = None


class WebAddresses:
    """Web addresses households announced for themselves, in memory."""

    __slots__ = ("_clock", "_entries", "_refused")

    def __init__(self, *, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        #: household → [address, announced at, last changed at, proven] —
        #: proven once a receipt from that address checked (round-5 I1).
        self._entries: OrderedDict[str, list[Any]] = OrderedDict()
        #: household → {address that could not prove it: refused at} — I3;
        #: every one stays refused for its lifetime (round-4 M1).
        self._refused: OrderedDict[str, OrderedDict[str, float]] = OrderedDict()

    def note(self, instance_id: str, url: object) -> bool:
        """Keep *url* as *instance_id*'s web address — the caller proved the
        announcement came from that household. ``False`` when refused (bad
        address, or a change sooner than :data:`WEB_ADDRESS_MIN_CHANGE_S`)."""
        try:
            address = check_web_address(url)
        except InvalidPeerUrlError as exc:
            log.info("web address from %s refused: %s", instance_id, exc)
            return False
        now = self._clock()
        refused = self._refused.get(instance_id)
        if refused is not None:
            for old, at in list(refused.items()):
                if now - at > WEB_ADDRESS_TTL_S:
                    del refused[old]
            if not refused:
                self._refused.pop(instance_id, None)
            elif address in refused or (
                now - max(refused.values()) < WEB_ADDRESS_MIN_CHANGE_S
            ):
                log.info(
                    "web address from %s: refused (an address of it could "
                    "not prove the household)",
                    instance_id,
                )
                return False
        entry = self._entries.get(instance_id)
        if entry is not None and entry[0] != address:
            if now - entry[2] < WEB_ADDRESS_MIN_CHANGE_S:
                log.info(
                    "web address from %s: changed too soon — the old one stays",
                    instance_id,
                )
                return False
            entry = None
        if entry is None:
            entry = [address, now, now, False]
        else:
            entry[1] = now
        self._entries[instance_id] = entry
        self._entries.move_to_end(instance_id)
        while len(self._entries) > MAX_WEB_ADDRESSES:
            self._entries.popitem(last=False)
        return True

    def get(self, instance_id: str) -> str | None:
        """*instance_id*'s announced web address, while it lasts."""
        entry = self._entries.get(instance_id)
        if entry is None:
            return None
        if self._clock() - entry[1] > WEB_ADDRESS_TTL_S:
            self._entries.pop(instance_id, None)
            return None
        return str(entry[0])

    def proven(self, instance_id: str, address: str) -> bool:
        """Whether *address* — the one a POST went to, still *instance_id*'s
        current address — has answered with a valid receipt (round-5 I1;
        re-review M1: a late answer from an old address is judged by that
        address): only then is a busy or down answer backed off rather than
        refused."""
        entry = self._entries.get(instance_id)
        return entry is not None and entry[0] == address and bool(entry[3])

    def prove(self, instance_id: str, address: str) -> None:
        """*address* answered with a valid receipt for *instance_id*. The
        receipt is the proof, so it also lifts a refusal of that address a
        concurrent send's failure just recorded (re-review M3); the address
        is marked proven if it is still that household's."""
        refused = self._refused.get(instance_id)
        if refused is not None:
            refused.pop(address, None)
            if not refused:
                self._refused.pop(instance_id, None)
        entry = self._entries.get(instance_id)
        if entry is not None and entry[0] == address:
            entry[3] = True

    def forget(self, instance_id: str) -> None:
        self._entries.pop(instance_id, None)

    def refuse(self, instance_id: str, address: str) -> None:
        """*address* answered without proving it is *instance_id*'s inbox
        (no valid :func:`web_receipt`): drop it, refuse it for
        :data:`WEB_ADDRESS_TTL_S`, and take no other address from that
        household for :data:`WEB_ADDRESS_MIN_CHANGE_S` — so a household
        can aim at most one unproven POST a minute at someone else."""
        entry = self._entries.get(instance_id)
        if entry is not None and entry[0] == address:
            # Re-review M2: a late failure of an old address leaves the
            # household's current one alone.
            self._entries.pop(instance_id, None)
        refused = self._refused.setdefault(instance_id, OrderedDict())
        refused.pop(address, None)
        refused[address] = self._clock()
        while len(refused) > MAX_REFUSED_PER_HOUSEHOLD:
            refused.popitem(last=False)
        self._refused.move_to_end(instance_id)
        while len(self._refused) > MAX_WEB_ADDRESSES:
            self._refused.popitem(last=False)


__all__ = [
    "MAX_REFUSED_PER_HOUSEHOLD",
    "MAX_WEB_ADDRESSES",
    "MAX_WEB_ADDRESS_CHARS",
    "RECEIPT_SUITE_HMAC_SHA256",
    "SUPPORTED_RECEIPT_SUITES",
    "WEB_ADDRESS_FIELD",
    "WEB_ADDRESS_MIN_CHANGE_S",
    "WEB_ADDRESS_TIMEOUT_S",
    "WEB_ADDRESS_TTL_S",
    "WEB_RECEIPT_FIELD",
    "PublicOnlyResolver",
    "UnsupportedReceiptSuite",
    "WebAddressSession",
    "WebAddresses",
    "canonical_web_address",
    "check_web_address",
    "check_web_receipt",
    "is_public_ip",
    "parse_web_receipt",
    "public_socket",
    "web_receipt",
]
