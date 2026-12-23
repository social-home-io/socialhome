"""A household's web address, announced to a household seated with it in a
shared space (owner 2026-11-28, decision C; v_98 — however they met).

Two households seated in a shared space through a GFS (``space_session``
rows), or members that hold no row for each other at all (reached only
over the mesh, v_98: the address is per request, ``<base>/<inbox>``, and
the receipt is made under that request's reply key —
:mod:`socialhome.federation.reply_keys`), hold no address for each other
by default. For a direct file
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
  connect time too. Last, the client's address filter
  (:func:`public_address_filter`) refuses to dial any non-public address
  — an IP literal, which no resolver is asked about, and every redirect
  hop included — so nothing can skip the resolver. Redirects are followed at most once and only on the
  same host (:func:`~socialhome.peer_http.post_to_peer`).
* **Proven before any media byte** (round 6). Answering 2xx proves
  nothing (any web server does): the inbox answers a binary media body —
  and a JSON envelope from a household met through a GFS — with a
  :func:`web_receipt`, a MAC over the envelope's ``msg_id`` under the
  pair's session key, suite tagged (:func:`check_web_receipt`). The first
  contact is ONE small probe (a sealed ``INSTANCE_CAPABILITIES_UPDATED``
  envelope) shared by every chunk meanwhile
  (:meth:`WebAddresses.ensure_proven`); only a valid receipt within
  :data:`WEB_PROBE_TIMEOUT_S` proves the address, anything else refuses
  it. A proven one is refused on a 2xx without a valid receipt or a 4xx
  other than 429; a 429, a 5xx or nothing is a busy or down inbox: backed
  off (``MediaHttpsBackoff``), not refused. A refusal is kept by HOST for
  :data:`WEB_ADDRESS_TTL_S`, at most :data:`MAX_REFUSED_PER_HOUSEHOLD` per
  household — a full list refuses every new address (fail closed) — and
  no other address is taken from that household for
  :data:`WEB_ADDRESS_MIN_CHANGE_S`; nothing marks the household reachable.
  Holder-wide: one unproven probe in flight per host,
  :data:`MAX_PROBES_PER_HOUR` an hour (:data:`MAX_PROBES_PER_HOUSEHOLD_HOUR`
  for one household), and no probe to a host that could
  not prove :data:`HOST_REFUSED_HOUSEHOLDS` households.
* **Bounded.** The POST has the inbox timeout and the media body cap
  (``HTTPS_MEDIA_MAX_BODY_BYTES``); a household may change its address at
  most once per :data:`WEB_ADDRESS_MIN_CHANGE_S`; at most
  :data:`MAX_WEB_ADDRESSES` are kept (the oldest goes first).
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import hashlib
import hmac
import ipaddress
import logging
import re
import socket
import time
from collections import OrderedDict, deque
from collections.abc import Awaitable, Callable
from typing import Any
from urllib.parse import unquote, urlsplit

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from wirehawk.client import AsyncClient, IPAddress

from ..http_client import UnsafeUrlError, new_client, parse_dialled_url
from ..outbound_fetch import HostResolver, system_resolve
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
#: Hosts kept refused per household (round 6: when full, every new address
#: from that household is refused until one expires — fail closed).
MAX_REFUSED_PER_HOUSEHOLD: int = 8
#: One POST to an announced address may take this long.
WEB_ADDRESS_TIMEOUT_S: float = 15.0
#: The probe that proves an address must answer within this (round 6).
WEB_PROBE_TIMEOUT_S: float = 10.0
#: The window the probe caps count over.
PROBE_WINDOW_S: float = 3600.0
#: Unproven probes this household sends per :data:`PROBE_WINDOW_S`, across
#: every household…
MAX_PROBES_PER_HOUR: int = 60
#: …and for any one household (an address change starts a new probe).
MAX_PROBES_PER_HOUSEHOLD_HOUR: int = 4
#: A host that could not prove this many households is not probed for any
#: other unproven household for :data:`WEB_ADDRESS_TTL_S`.
HOST_REFUSED_HOUSEHOLDS: int = 2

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
    """What an inbox answers a binary media body — and a JSON envelope from
    a household met through a GFS — with once it validated and opened it (Fable round 3, I3): a MAC over the envelope's *msg_id*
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


def _ip_literal(host: str) -> IPAddress | None:
    """*host* as an IP address, ``None`` for a name."""
    try:
        return ipaddress.ip_address(host.strip("[]"))
    except ValueError:
        return None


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
    IP literal AFTER this check, and the client skips the resolver for a
    literal (Fable round 3, I1). The address filter
    (:func:`public_address_filter`) refuses a non-public address at connect
    time whatever the parser did."""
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
        dialled = parse_dialled_url(url, schemes=frozenset({"https"}))
    except UnsafeUrlError as exc:
        raise _refuse("it cannot be parsed") from exc
    # Re-review M5: judged in the form the client sends too (``%2e%2e`` is a
    # dot segment the client resolves away).
    try:
        path = unquote(parts.path, errors="strict")
        sent_path = unquote(dialled.path, errors="strict")
    except UnicodeDecodeError as exc:
        raise _refuse("unreadable path") from exc
    if any(
        seg in (".", "..")
        for form in (parts.path, path, sent_path)
        for seg in form.split("/")
    ) or sent_path.rstrip("/") != path.rstrip("/"):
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
    host = dialled.host.strip("[]").rstrip(".").lower()
    if host != (parts.hostname or "").rstrip(".").lower():
        raise _refuse("the host is not in its canonical form")
    literal = _ip_literal(host)
    if literal is not None:
        if getattr(literal, "ipv4_mapped", None) is not None:
            raise _refuse("an IPv4 address must be written as one")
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
    name); a plain ASCII one is unchanged. ``ValueError`` when it cannot be
    parsed or its Unicode host is an IP address in disguise."""
    if url.isascii():
        return url
    parsed = parse_dialled_url(url)
    if _ip_literal(parsed.host) is not None:
        raise _refuse("the host is not in its canonical form")
    return str(parsed)


def public_address_filter(host: str, address: IPAddress, port: int) -> bool:
    """The client's ``address_filter`` for announced addresses: dial only a
    public address (:func:`is_public_ip`) — whatever the URL parser or the
    resolver produced, an IP literal and every redirect hop included."""
    if is_public_ip(str(address)):
        return True
    log.warning("web address: refusing to connect to non-public %s", address)
    return False


class PublicOnlyResolver:
    """Resolve through *inner*; refuse the whole name if any answer is not
    a public address (:func:`is_public_ip`) — at every connection."""

    __slots__ = ("_inner",)

    def __init__(self, inner: HostResolver = system_resolve) -> None:
        self._inner = inner

    async def __call__(self, host: str, port: int) -> list[str]:
        answers = await self._inner(host, port)
        if not answers or any(not is_public_ip(a) for a in answers):
            log.warning(
                "web address %s: resolves to a non-public address — refused", host
            )
            raise OSError(f"{host} does not resolve to public addresses only")
        return answers


class WebAddressSession:
    """The one HTTP client for announced web addresses: it resolves through
    :class:`PublicOnlyResolver` and dials through
    :func:`public_address_filter`. No proxy from the environment and no
    cookie jar (household-to-household traffic only). Built on first use."""

    __slots__ = ("_client",)

    def __init__(self) -> None:
        self._client: AsyncClient | None = None

    async def get(self) -> AsyncClient:
        if self._client is None or self._client.is_closed:
            self._client = new_client(
                resolver=PublicOnlyResolver(),
                address_filter=public_address_filter,
                dns_cache_ttl=None,
                cookie_jar=False,
                trust_env=False,
            )
        return self._client

    async def close(self) -> None:
        if self._client is not None and not self._client.is_closed:
            await self._client.close()
        self._client = None


def web_host(address: str) -> str:
    """The host a refusal of *address* is kept under (round 6): its name,
    lower case, without a trailing dot — another path, port or inbox id on
    the same host is the same target."""
    return (urlsplit(address).hostname or "").rstrip(".").lower()


class WebAddresses:
    """Web addresses households announced for themselves, in memory, and
    the probes that prove them (round 6: no media byte goes to an address
    before its probe answered with a valid receipt)."""

    __slots__ = (
        "_clock",
        "_entries",
        "_host_refused",
        "_probe_times",
        "_probes",
        "_probing_hosts",
        "_refused",
    )

    def __init__(self, *, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        #: household → [address, announced at, last changed at, proven] —
        #: proven once a receipt from that address checked (round-5 I1).
        self._entries: OrderedDict[str, list[Any]] = OrderedDict()
        #: household → {host that could not prove it: refused at} — I3,
        #: keyed by host (round 6); each stays refused for
        #: :data:`WEB_ADDRESS_TTL_S`.
        self._refused: OrderedDict[str, OrderedDict[str, float]] = OrderedDict()
        #: host → {household it could not prove: refused at} — holder-wide.
        self._host_refused: OrderedDict[str, dict[str, float]] = OrderedDict()
        #: (household, address) → the one probe in flight for it.
        self._probes: dict[tuple[str, str], asyncio.Future[bool]] = {}
        #: Hosts with an unproven probe in flight (at most one each).
        self._probing_hosts: set[str] = set()
        #: (started at, household) of the probes of the last hour.
        self._probe_times: deque[tuple[float, str]] = deque()

    def _live_refused(self, instance_id: str, now: float) -> dict[str, float]:
        """*instance_id*'s refused hosts still within their lifetime."""
        refused = self._refused.get(instance_id)
        if refused is None:
            return {}
        for host, at in list(refused.items()):
            if now - at > WEB_ADDRESS_TTL_S:
                del refused[host]
        if not refused:
            self._refused.pop(instance_id, None)
        return refused

    def note(self, instance_id: str, url: object) -> bool:
        """Keep *url* as *instance_id*'s web address — the caller proved the
        announcement came from that household. ``False`` when refused (bad
        address, a host refused for that household, a full refused list, or
        a change sooner than :data:`WEB_ADDRESS_MIN_CHANGE_S`)."""
        try:
            address = check_web_address(url)
        except InvalidPeerUrlError as exc:
            log.info("web address from %s refused: %s", instance_id, exc)
            return False
        now = self._clock()
        entry = self._entries.get(instance_id)
        if entry is not None and entry[0] == address:
            # The household's current address again: only its lifetime.
            entry[1] = now
            self._entries.move_to_end(instance_id)
            return True
        refused = self._live_refused(instance_id, now)
        if refused and (
            web_host(address) in refused
            or now - max(refused.values()) < WEB_ADDRESS_MIN_CHANGE_S
            # Fail closed (round 6): a full list takes no new address until
            # an entry expires — a refusal is never dropped for a new target.
            or len(refused) >= MAX_REFUSED_PER_HOUSEHOLD
        ):
            log.info(
                "web address from %s: refused (an address of it could "
                "not prove the household)",
                instance_id,
            )
            return False
        if entry is not None and now - entry[2] < WEB_ADDRESS_MIN_CHANGE_S:
            log.info(
                "web address from %s: changed too soon — the old one stays",
                instance_id,
            )
            return False
        self._entries[instance_id] = [address, now, now, False]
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
        """Whether *address* — still *instance_id*'s current address — has
        answered with a valid receipt (round-5 I1; re-review M1: a late
        answer from an old address is judged by that address)."""
        entry = self._entries.get(instance_id)
        return entry is not None and entry[0] == address and bool(entry[3])

    async def ensure_proven(
        self,
        instance_id: str,
        address: str,
        probe: Callable[[], Awaitable[bool | None]],
    ) -> bool:
        """Whether media may go to *address* for *instance_id*: only once it
        proved the household (round 6). An unproven address gets ONE
        *probe* — a small sealed envelope whose answer must carry a valid
        receipt — shared by every chunk that asks meanwhile. Within
        :data:`WEB_PROBE_TIMEOUT_S` a ``True`` proves it; anything else
        refuses it, except ``None`` (the probe never left this household:
        nothing to judge the address by). The caps (:meth:`_may_probe`)
        decline a probe — the chunk takes the next leg — without refusing
        anything."""
        if self.get(instance_id) != address:
            return False
        if self.proven(instance_id, address):
            return True
        key = (instance_id, address)
        pending = self._probes.get(key)
        if pending is not None:
            return await asyncio.shield(pending)
        host = web_host(address)
        if host in self._live_refused(instance_id, self._clock()):
            # Taken while a probe of the same host was in flight, which
            # then failed: refused with it, never probed a second time.
            self.forget(instance_id)
            return False
        if not self._may_probe(instance_id, host):
            return False
        future: asyncio.Future[bool] = asyncio.get_running_loop().create_future()
        self._probes[key] = future
        self._probing_hosts.add(host)
        slot = (self._clock(), instance_id)
        self._probe_times.append(slot)
        ok = False
        settled = False
        try:
            async with asyncio.timeout(WEB_PROBE_TIMEOUT_S):
                outcome = await probe()
            ok = outcome is True
            settled = outcome is not None
            if not settled:
                # Never sent: it spent nothing anyone would count.
                self._probe_times.remove(slot)
        except TimeoutError:
            settled = True
            log.info("web address of %s: the probe timed out", instance_id)
        except Exception:
            settled = True
            log.info("web address of %s: the probe failed", instance_id, exc_info=True)
        finally:
            # Settled before the waiters wake, so they see the outcome. A
            # probe cancelled from outside (shutdown) refuses nothing.
            if ok:
                self.prove(instance_id, address)
            elif settled:
                log.warning(
                    "web address of %s did not prove the household — refused "
                    "for an hour, its media takes the next leg",
                    instance_id,
                )
                self.refuse(instance_id, address)
            self._probes.pop(key, None)
            self._probing_hosts.discard(host)
            if not future.done():
                future.set_result(ok)
        return ok

    def _may_probe(self, instance_id: str, host: str) -> bool:
        """The caps on unproven probes: one in flight per host,
        :data:`MAX_PROBES_PER_HOUR` across every household and
        :data:`MAX_PROBES_PER_HOUSEHOLD_HOUR` for one (so one household
        rotating addresses cannot spend everyone's budget), and none to a
        host that could not prove :data:`HOST_REFUSED_HOUSEHOLDS` households
        within :data:`WEB_ADDRESS_TTL_S`."""
        now = self._clock()
        while self._probe_times and now - self._probe_times[0][0] > PROBE_WINDOW_S:
            self._probe_times.popleft()
        if host in self._probing_hosts:
            reason = "a probe to that host is in flight"
        elif len(self._probe_times) >= MAX_PROBES_PER_HOUR:
            reason = "the hourly probe budget is spent"
        elif (
            sum(1 for _at, who in self._probe_times if who == instance_id)
            >= MAX_PROBES_PER_HOUSEHOLD_HOUR
        ):
            reason = "its hourly probe budget is spent"
        elif len(self._host_refusals(host, now)) >= HOST_REFUSED_HOUSEHOLDS:
            reason = "its host could not prove other households"
        else:
            return True
        log.info("web address of %s not probed: %s", instance_id, reason)
        return False

    def _host_refusals(self, host: str, now: float) -> dict[str, float]:
        """The households *host* could not prove within their lifetime."""
        households = self._host_refused.get(host)
        if households is None:
            return {}
        for household, at in list(households.items()):
            if now - at > WEB_ADDRESS_TTL_S:
                del households[household]
        if not households:
            self._host_refused.pop(host, None)
        return households

    def prove(self, instance_id: str, address: str) -> None:
        """*address* answered with a valid receipt for *instance_id*. The
        receipt is the proof, so it also lifts a refusal of that host a
        concurrent send's failure just recorded (re-review M3); the address
        is marked proven if it is still that household's."""
        host = web_host(address)
        refused = self._refused.get(instance_id)
        if refused is not None:
            refused.pop(host, None)
            if not refused:
                self._refused.pop(instance_id, None)
        households = self._host_refused.get(host)
        if households is not None:
            households.pop(instance_id, None)
            if not households:
                self._host_refused.pop(host, None)
        entry = self._entries.get(instance_id)
        if entry is not None and entry[0] == address:
            entry[3] = True

    def forget(self, instance_id: str) -> None:
        self._entries.pop(instance_id, None)

    def refuse(self, instance_id: str, address: str) -> None:
        """*address* answered without proving it is *instance_id*'s inbox
        (no valid :func:`web_receipt`): drop it, refuse its HOST for that
        household for :data:`WEB_ADDRESS_TTL_S` (and count the household
        against the host holder-wide), and take no other address from that
        household for :data:`WEB_ADDRESS_MIN_CHANGE_S`."""
        entry = self._entries.get(instance_id)
        if entry is not None and entry[0] == address:
            # Re-review M2: a late failure of an old address leaves the
            # household's current one alone.
            self._entries.pop(instance_id, None)
        now = self._clock()
        host = web_host(address)
        refused = self._refused.setdefault(instance_id, OrderedDict())
        refused.pop(host, None)
        refused[host] = now
        # Never dropped before its hour (fail closed): a full list already
        # refuses every new address (:meth:`note`), so it can grow past the
        # cap only by the few late refusals of addresses taken before it
        # filled (re-review M2) — at most one per address it once took.
        self._refused.move_to_end(instance_id)
        while len(self._refused) > MAX_WEB_ADDRESSES:
            self._refused.popitem(last=False)
        households = self._host_refused.setdefault(host, {})
        households[instance_id] = now
        self._host_refused.move_to_end(host)
        while len(self._host_refused) > MAX_WEB_ADDRESSES:
            self._host_refused.popitem(last=False)


__all__ = [
    "HOST_REFUSED_HOUSEHOLDS",
    "MAX_PROBES_PER_HOUR",
    "MAX_PROBES_PER_HOUSEHOLD_HOUR",
    "MAX_REFUSED_PER_HOUSEHOLD",
    "MAX_WEB_ADDRESSES",
    "MAX_WEB_ADDRESS_CHARS",
    "PROBE_WINDOW_S",
    "RECEIPT_SUITE_HMAC_SHA256",
    "SUPPORTED_RECEIPT_SUITES",
    "WEB_ADDRESS_FIELD",
    "WEB_ADDRESS_MIN_CHANGE_S",
    "WEB_ADDRESS_TIMEOUT_S",
    "WEB_ADDRESS_TTL_S",
    "WEB_PROBE_TIMEOUT_S",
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
    "public_address_filter",
    "web_host",
    "web_receipt",
]
