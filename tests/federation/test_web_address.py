"""A household's web address announced to a household met through a GFS
(owner 2026-11-28, decision C) — every SSRF guard has a test here."""

from __future__ import annotations

import asyncio
import ipaddress

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer
from wirehawk import AddressBlockedError, ConnectError

from socialhome.federation import web_address as mod
from socialhome.federation.web_address import (
    RECEIPT_SUITE_HMAC_SHA256,
    SUPPORTED_RECEIPT_SUITES,
    PublicOnlyResolver,
    UnsupportedReceiptSuite,
    WebAddresses,
    check_web_address,
    check_web_receipt,
    is_public_ip,
    parse_web_receipt,
    web_receipt,
)
from socialhome.peer_url import InvalidPeerUrlError

pytestmark = pytest.mark.security

GOOD = "https://home.example.org/federation/inbox/abc123"


def test_a_public_https_address_is_taken():
    assert check_web_address(GOOD) == GOOD
    assert check_web_address("https://93.184.216.34/federation/inbox/x")


@pytest.mark.parametrize("port", [443, 1024, 8443, 65535])
def test_the_https_port_or_an_unprivileged_one_is_taken(port):
    url = f"https://home.example.org:{port}/federation/inbox/x"
    assert check_web_address(url) == url


@pytest.mark.parametrize(
    "url",
    [
        "http://home.example.org/federation/inbox/x",  # not https
        "ftp://home.example.org/x",
        "https://user:pw@home.example.org/x",  # credentials
        "https://home.example.org",  # no inbox path
        "https://home.example.org/",
        "https://localhost/federation/inbox/x",
        "https://127.0.0.1/federation/inbox/x",
        "https://10.0.0.5/federation/inbox/x",
        "https://192.168.1.2/federation/inbox/x",
        "https://169.254.169.254/latest/meta-data",  # link-local (cloud metadata)
        "https://[::1]/federation/inbox/x",
        "https://[fe80::1]/federation/inbox/x",
        "https://[::ffff:127.0.0.1]/federation/inbox/x",  # v4-mapped loopback
        # A public address in the IPv4-mapped form, however it is spelled.
        "https://[::ffff:5db8:d822]/federation/inbox/x",
        "https://[::ffff:93.184.216.34]/federation/inbox/x",
        "https://224.0.0.1/federation/inbox/x",  # multicast
        "https://240.0.0.1/federation/inbox/x",  # reserved
        "https://0.0.0.0/federation/inbox/x",  # unspecified
        "https://100.64.0.1/federation/inbox/x",  # shared address space (CGNAT)
        "https://home.local/federation/inbox/x",  # mDNS: a LAN name
        "https://router/federation/inbox/x",  # a single-label name
        "https://home.example.org/x\n",  # control characters
        "https://home.example.org/" + "a" * 600,  # too long
        # Round-4 M3: a well-known service port (SMTP, SSH, Redis on a
        # privileged one…) is never an inbox; neither is a fragment.
        "https://home.example.org:25/federation/inbox/x",
        "https://home.example.org:22/federation/inbox/x",
        "https://home.example.org:80/federation/inbox/x",
        "https://home.example.org:1023/federation/inbox/x",
        "https://home.example.org/federation/inbox/x#frag",
        "https://home.example.org/federation/inbox/x#",
        # Round-5 M-c: no query, no dot segments.
        "https://home.example.org/federation/inbox/x?a=b",
        "https://home.example.org/x/../../admin",
        "https://home.example.org/federation/./inbox/x",
        # Round-5 re-review M5: dot segments in the form the client sends.
        "https://home.example.org/x/%2e%2e/%2E%2e/admin",
        "https://home.example.org/a/%2e/b/inbox",
        "https://home.example.org/x%2F..%2Fadmin",  # encoded slashes too
        # Percent-encoding that is no UTF-8: two parsers may read it apart.
        "https://home.example.org/x%ff",
        "https://home.example.org/x/%c0%ae%c0%ae/admin",
        # A percent-encoded host, credentials (an empty ``@`` too), a
        # backslash the client reads as a slash, no ``//``.
        "https://home%2eexample.org/federation/inbox/x",
        "https://127%2e0%2e0%2e1/federation/inbox/x",
        "https://home.example.org@127.0.0.1/federation/inbox/x",
        "https://@home.example.org/federation/inbox/x",
        "https://127.0.0.1\\.example.org/federation/inbox/x",
        "https:/home.example.org/federation/inbox/x",
        "https:///home.example.org/federation/inbox/x",
        # A zone id, and a non-canonical spelling of a public IPv6 address.
        "https://[2606:2800::1%25eth0]/federation/inbox/x",
        "https://[2606:2800:0220::1]/federation/inbox/x",
        # Round-5 M-d: deprecated IPv6 site-local.
        "https://[fec0::1]/federation/inbox/x",
        "",
        None,
        42,
    ],
)
def test_anything_else_is_refused(url):
    with pytest.raises(InvalidPeerUrlError):
        check_web_address(url)


@pytest.mark.parametrize(
    ("ip", "public"),
    [
        ("93.184.216.34", True),
        ("2606:2800:220:1:248:1893:25c8:1946", True),
        ("127.0.0.1", False),
        ("10.1.2.3", False),
        ("172.16.0.1", False),
        ("192.168.0.1", False),
        ("169.254.1.1", False),
        ("100.64.1.1", False),
        ("224.0.0.251", False),
        ("255.255.255.255", False),
        ("0.0.0.0", False),
        ("::1", False),
        ("fc00::1", False),
        ("fe80::1", False),
        ("ff02::1", False),
        ("::ffff:10.0.0.1", False),
        ("64:ff9b::7f00:1", False),  # NAT64 of 127.0.0.1
        ("not-an-ip", False),
    ],
)
def test_is_public_ip(ip, public):
    assert is_public_ip(ip) is public


class _Inner:
    def __init__(self, hosts):
        self.hosts = hosts
        self.calls: list[str] = []

    async def __call__(self, host, port):
        self.calls.append(host)
        return list(self.hosts)


async def test_the_resolver_hands_out_public_addresses_only():
    resolver = PublicOnlyResolver(_Inner(["93.184.216.34"]))
    assert await resolver("home.example.org", 443) == ["93.184.216.34"]


@pytest.mark.parametrize(
    "hosts",
    [["10.0.0.1"], ["93.184.216.34", "127.0.0.1"], ["169.254.169.254"], []],
)
async def test_the_resolver_refuses_a_name_with_any_private_answer(hosts):
    """DNS rebinding: a name that answers with ANY private, loopback,
    link-local, multicast or reserved address is refused whole — at every
    connection (redirects included), not only when it was announced."""
    with pytest.raises(OSError):
        await PublicOnlyResolver(_Inner(hosts))("evil.example", 443)


# ── The store: only what that household announced, bounded, rate-limited ──


def test_an_announced_address_is_kept_for_that_household_only():
    now = [0.0]
    store = WebAddresses(clock=lambda: now[0])
    assert store.note("seat-a", GOOD)
    assert store.get("seat-a") == GOOD
    assert store.get("seat-b") is None


def test_a_bad_address_is_never_kept():
    store = WebAddresses(clock=lambda: 0.0)
    assert not store.note("seat-a", "https://127.0.0.1/federation/inbox/x")
    assert store.get("seat-a") is None


def test_an_address_expires():
    now = [0.0]
    store = WebAddresses(clock=lambda: now[0])
    store.note("seat-a", GOOD)
    now[0] += mod.WEB_ADDRESS_TTL_S + 1
    assert store.get("seat-a") is None


def test_a_household_changes_its_address_at_most_once_a_minute():
    now = [0.0]
    store = WebAddresses(clock=lambda: now[0])
    other = "https://other.example.org/federation/inbox/x"
    assert store.note("seat-a", GOOD)
    assert not store.note("seat-a", other)  # too soon
    assert store.get("seat-a") == GOOD
    # The same address again only refreshes its lifetime.
    now[0] += 10
    assert store.note("seat-a", GOOD)
    now[0] += mod.WEB_ADDRESS_MIN_CHANGE_S
    assert store.note("seat-a", other)
    assert store.get("seat-a") == other


def test_the_store_is_bounded(monkeypatch):
    monkeypatch.setattr(mod, "MAX_WEB_ADDRESSES", 2)
    store = WebAddresses(clock=lambda: 0.0)
    for name in ("a", "b", "c"):
        store.note(name, GOOD)
    assert store.get("a") is None
    assert store.get("c") == GOOD


@pytest.mark.parametrize(
    "url",
    [
        # Unicode that IDNA normalises into an IP literal: the client then
        # skips the resolver, so the check must see the normalised host.
        "https://１２７.0.0.1/federation/inbox/x",  # full-width digits
        "https://①②⑦.0.0.1/federation/inbox/x",  # circled digits
        "https://127。0。0。1/federation/inbox/x",  # ideographic full stops
        "https://１０.0.0.5/federation/inbox/x",
        "https://９３.184.216.34/federation/inbox/x",  # even a public one
        "https://bücher.example/federation/inbox/x",  # send the IDNA form
        # Numeric shorthands the C resolver reads as an IPv4 address.
        "https://127.1/federation/inbox/x",
        "https://0x7f.0.0.1/federation/inbox/x",
        "https://0177.0.0.1/federation/inbox/x",
        "https://2130706433/federation/inbox/x",
        "https://93.184.216.034/federation/inbox/x",
        "https://home.example.123/federation/inbox/x",  # numeric last label
        "https://home.example.0x7f/federation/inbox/x",
    ],
)
def test_a_host_that_normalises_to_an_address_is_refused(url):
    """Fable round 3, I1: the host is canonicalised (ASCII only, the form
    the client connects to) BEFORE the public-address check."""
    with pytest.raises(InvalidPeerUrlError):
        check_web_address(url)


def test_our_own_address_is_announced_in_its_ascii_form():
    canonical = mod.canonical_web_address
    url = "https://bücher.example/federation/inbox/x"
    assert canonical(url) == "https://xn--bcher-kva.example/federation/inbox/x"
    assert canonical(GOOD) == GOOD
    # Unicode digits never turn into an address, and a shorthand is not
    # written out for the check.
    for bad in ("https://９３.184.216.34/x", "https://１２７.1/x", "https://ü\\x/y"):
        with pytest.raises(ValueError):
            canonical(bad)
    assert canonical("https://2130706433/x") == "https://2130706433/x"


def test_an_idna_name_is_taken():
    url = "https://xn--bcher-kva.example/federation/inbox/x"
    assert check_web_address(url) == url


@pytest.mark.parametrize(
    "addr",
    ["127.0.0.1", "10.0.0.1", "169.254.169.254", "::1", "::ffff:127.0.0.1"],
)
def test_the_address_filter_refuses_a_non_public_address(addr):
    """The last line: whatever the URL parser or the resolver did, the
    client never dials a non-public address."""
    ip = ipaddress.ip_address(addr)
    assert mod.public_address_filter("h.example", ip, 443) is False


def test_the_address_filter_admits_a_public_one():
    ip = ipaddress.ip_address("93.184.216.34")
    assert mod.public_address_filter("h.example", ip, 443) is True


async def test_the_session_never_skips_the_guards():
    """An IP literal skips the resolver; the client's address filter still
    judges it. No proxy, no cookie jar."""
    holder = mod.WebAddressSession()
    try:
        client = await holder.get()
        assert isinstance(client.config.resolver, PublicOnlyResolver)
        assert client.config.address_filter is mod.public_address_filter
        assert client.config.trust_env is False  # no proxy from the environment
        assert client.config.cookie_jar is False
        assert await holder.get() is client
    finally:
        await holder.close()
    assert client.is_closed


async def _listener(host: str) -> tuple[asyncio.Server, int, list[int]]:
    seen: list[int] = []

    async def _accept(reader, writer):
        seen.append(1)
        writer.close()

    server = await asyncio.start_server(_accept, host, 0)
    return server, server.sockets[0].getsockname()[1], seen


async def test_a_post_to_loopback_through_the_session_never_connects():
    """A listener on loopback sees no connection at all."""
    server, port, seen = await _listener("127.0.0.1")
    holder = mod.WebAddressSession()
    try:
        client = await holder.get()
        with pytest.raises(AddressBlockedError):
            await client.post(f"https://127.0.0.1:{port}/x", content=b"x")
        with pytest.raises(AddressBlockedError):
            await client.post("https://10.1.2.3/x", content=b"x")
        await asyncio.sleep(0.05)
        assert seen == []
    finally:
        await holder.close()
        server.close()
        await server.wait_closed()


async def test_a_name_resolving_to_loopback_never_connects():
    """``localhost`` resolves to a loopback address: the whole name is
    refused before any socket opens."""
    server, port, seen = await _listener("127.0.0.1")
    holder = mod.WebAddressSession()
    try:
        client = await holder.get()
        with pytest.raises(ConnectError):
            await client.post(f"http://localhost:{port}/x", content=b"x")
        await asyncio.sleep(0.05)
        assert seen == []
    finally:
        await holder.close()
        server.close()
        await server.wait_closed()


async def test_a_redirect_to_a_private_address_never_connects(monkeypatch):
    """Every hop is filtered: with 127.0.0.1 treated as public, a redirect
    from it onto 127.0.0.2 (private) is refused and never dialled."""
    monkeypatch.setattr(mod, "is_public_ip", lambda value: value == "127.0.0.1")
    private, port2, seen = await _listener("127.0.0.2")

    async def hop(request: web.Request) -> web.Response:
        return web.Response(
            status=307, headers={"Location": f"http://127.0.0.2:{port2}/x"}
        )

    app = web.Application()
    app.router.add_post("/x", hop)
    origin = TestServer(app, host="127.0.0.1")
    await origin.start_server()
    holder = mod.WebAddressSession()
    try:
        client = await holder.get()
        with pytest.raises(AddressBlockedError):
            await client.post(
                f"http://127.0.0.1:{origin.port}/x",
                content=b"x",
                follow_redirects=True,
            )
        await asyncio.sleep(0.05)
        assert seen == []
    finally:
        await holder.close()
        await origin.close()
        private.close()
        await private.wait_closed()


def test_forget_drops_an_address():
    store = WebAddresses(clock=lambda: 0.0)
    store.note("seat-a", GOOD)
    store.forget("seat-a")
    assert store.get("seat-a") is None


# ── Ownership proof (Fable round 3, I3) ─────────────────────────────────

KEY = bytes(range(32))


def test_a_receipt_proves_the_pair_key_over_that_envelope():
    receipt = web_receipt(KEY, "msg-1")
    assert receipt["suite"] == RECEIPT_SUITE_HMAC_SHA256
    assert RECEIPT_SUITE_HMAC_SHA256 in SUPPORTED_RECEIPT_SUITES
    assert check_web_receipt(KEY, "msg-1", receipt)


@pytest.mark.parametrize(
    "answer",
    [
        None,
        {},
        "yes",
        {"suite": RECEIPT_SUITE_HMAC_SHA256},
        {"suite": RECEIPT_SUITE_HMAC_SHA256, "mac": 42},
        {"suite": RECEIPT_SUITE_HMAC_SHA256, "mac": "not-base64!"},
        {"mac": "AAAA"},  # no suite: never a default
    ],
)
def test_anything_but_a_receipt_proves_nothing(answer):
    assert not check_web_receipt(KEY, "msg-1", answer)


def test_a_receipt_for_another_key_or_envelope_proves_nothing():
    receipt = web_receipt(KEY, "msg-1")
    assert not check_web_receipt(bytes(32), "msg-1", receipt)
    assert not check_web_receipt(KEY, "msg-2", receipt)


def test_an_unknown_receipt_suite_is_refused():
    receipt = {**web_receipt(KEY, "msg-1"), "suite": "hmac-sha3"}
    with pytest.raises(UnsupportedReceiptSuite):
        parse_web_receipt(receipt)
    assert not check_web_receipt(KEY, "msg-1", receipt)


def test_a_refused_address_is_not_taken_again_and_bounds_changes():
    """An address that answered without proof is refused for that
    household for the address's lifetime, and a new one waits the change
    gap."""
    now = [0.0]
    store = WebAddresses(clock=lambda: now[0])
    assert store.note("seat-a", GOOD)
    store.refuse("seat-a", GOOD)
    assert store.get("seat-a") is None
    assert not store.note("seat-a", GOOD)
    other = "https://other.example.org/federation/inbox/x"
    assert not store.note("seat-a", other)
    now[0] += mod.WEB_ADDRESS_MIN_CHANGE_S
    assert store.note("seat-a", other)
    assert not store.note("seat-b", "x") and store.note("seat-b", GOOD)
    now[0] += mod.WEB_ADDRESS_TTL_S
    store.refuse("seat-a", other)
    now[0] += mod.WEB_ADDRESS_TTL_S + 1
    assert store.note("seat-a", other)


def test_alternating_addresses_stay_refused_for_their_lifetime():
    """Round-4 M1: every address a household could not prove stays refused
    for :data:`WEB_ADDRESS_TTL_S` — alternating two of them does not clear
    the first."""
    now = [0.0]
    store = WebAddresses(clock=lambda: now[0])
    other = "https://other.example.org/federation/inbox/x"
    assert store.note("seat-a", GOOD)
    store.refuse("seat-a", GOOD)
    now[0] += mod.WEB_ADDRESS_MIN_CHANGE_S
    assert store.note("seat-a", other)
    store.refuse("seat-a", other)
    now[0] += mod.WEB_ADDRESS_MIN_CHANGE_S
    assert not store.note("seat-a", GOOD)
    assert not store.note("seat-a", other)
    now[0] += mod.WEB_ADDRESS_TTL_S
    assert store.note("seat-a", GOOD)


def test_a_full_refused_list_refuses_every_new_address(monkeypatch):
    """Round-6 M-b: at most :data:`MAX_REFUSED_PER_HOUSEHOLD` refused hosts
    per household — and once that list is full, every NEW address from
    that household is refused until an entry expires (fail closed): the
    oldest refusal is never dropped to make room for another target."""
    monkeypatch.setattr(mod, "MAX_REFUSED_PER_HOUSEHOLD", 2)
    now = [0.0]
    store = WebAddresses(clock=lambda: now[0])
    urls = [f"https://h{i}.example.org/federation/inbox/x" for i in range(3)]
    for url in urls[:2]:
        assert store.note("seat-a", url)
        store.refuse("seat-a", url)
        now[0] += mod.WEB_ADDRESS_MIN_CHANGE_S
    assert not store.note("seat-a", urls[2])
    assert not store.note("seat-a", urls[0])
    # Another household is not held to seat-a's list.
    assert store.note("seat-b", urls[2])
    # Once the oldest refusal expires there is room again.
    now[0] = mod.WEB_ADDRESS_TTL_S + 1
    assert store.note("seat-a", urls[2])


def test_a_late_refusal_past_the_cap_drops_no_older_one(monkeypatch):
    """Fail closed holds when a late refusal of an old address takes the
    list past the cap: no refusal leaves before its hour."""
    monkeypatch.setattr(mod, "MAX_REFUSED_PER_HOUSEHOLD", 2)
    now = [0.0]
    store = WebAddresses(clock=lambda: now[0])
    urls = [f"https://h{i}.example.org/federation/inbox/x" for i in range(3)]
    assert store.note("seat-a", urls[0])
    store.refuse("seat-a", urls[0])
    now[0] += mod.WEB_ADDRESS_MIN_CHANGE_S
    assert store.note("seat-a", urls[1])
    now[0] += mod.WEB_ADDRESS_MIN_CHANGE_S
    store.refuse("seat-a", urls[1])
    # A late refusal of an address taken before the list filled.
    store.refuse("seat-a", urls[2])
    now[0] += mod.WEB_ADDRESS_MIN_CHANGE_S
    for url in urls:
        assert not store.note("seat-a", url)


def test_refusals_are_kept_per_host():
    """Round-6 M-b: a refusal is keyed by the HOST — another path, port or
    inbox id on the same host is refused with it."""
    now = [0.0]
    store = WebAddresses(clock=lambda: now[0])
    assert store.note("seat-a", "https://victim.example.org/a")
    store.refuse("seat-a", "https://victim.example.org/a")
    now[0] += mod.WEB_ADDRESS_MIN_CHANGE_S
    assert not store.note("seat-a", "https://victim.example.org/b")
    assert not store.note("seat-a", "https://victim.example.org:8443/a")
    assert not store.note("seat-a", "https://VICTIM.example.org./c")
    assert store.note("seat-a", "https://other.example.org/a")


# ── Proof before any media byte (round-6 M-a / M-b) ──


def _probe_store(now):
    return WebAddresses(clock=lambda: now[0])


async def test_concurrent_chunks_share_one_probe():
    """Round-6 M-a: N chunks racing for an unproven address wait on ONE
    probe — and none of them goes before it proved the address."""
    now = [0.0]
    store = _probe_store(now)
    assert store.note("seat-a", GOOD)
    calls = 0
    gate = asyncio.Event()

    async def probe() -> bool:
        nonlocal calls
        calls += 1
        await gate.wait()
        return True

    waiting = [
        asyncio.create_task(store.ensure_proven("seat-a", GOOD, probe))
        for _ in range(10)
    ]
    await asyncio.sleep(0)
    assert calls == 1 and not any(t.done() for t in waiting)
    gate.set()
    assert await asyncio.gather(*waiting) == [True] * 10
    assert calls == 1 and store.proven("seat-a", GOOD)
    # Proven: no probe again.
    assert await store.ensure_proven("seat-a", GOOD, probe)
    assert calls == 1


@pytest.mark.parametrize("outcome", ["false", "raise", "timeout"])
async def test_a_probe_that_does_not_prove_refuses_the_host(monkeypatch, outcome):
    monkeypatch.setattr(mod, "WEB_PROBE_TIMEOUT_S", 0.01)
    now = [0.0]
    store = _probe_store(now)
    assert store.note("seat-a", GOOD)

    async def probe() -> bool:
        if outcome == "raise":
            raise OSError("down")
        if outcome == "timeout":
            await asyncio.sleep(1)
        return False

    assert not await store.ensure_proven("seat-a", GOOD, probe)
    assert store.get("seat-a") is None
    assert not store.note("seat-a", GOOD)


async def test_an_address_no_longer_announced_is_not_probed():
    store = _probe_store([0.0])

    async def probe() -> bool:  # pragma: no cover — must not run
        raise AssertionError("probed")

    assert not await store.ensure_proven("seat-a", GOOD, probe)


async def test_one_unproven_probe_in_flight_per_host():
    """Holder-wide: two households naming the same host get one probe at a
    time — the second is declined (its chunk takes the next leg), not
    queued, and not refused."""
    now = [0.0]
    store = _probe_store(now)
    a = "https://victim.example.org/federation/inbox/a"
    b = "https://victim.example.org/federation/inbox/b"
    assert store.note("seat-a", a) and store.note("seat-b", b)
    gate = asyncio.Event()

    async def slow() -> bool:
        await gate.wait()
        return True

    first = asyncio.create_task(store.ensure_proven("seat-a", a, slow))
    await asyncio.sleep(0)

    calls: list[str] = []

    async def never() -> bool:  # pragma: no cover — must not run
        calls.append("probed")
        return False

    assert not await store.ensure_proven("seat-b", b, never)
    assert calls == []
    assert store.get("seat-b") == b  # declined, not refused
    gate.set()
    assert await first


async def test_the_hourly_probe_budget_is_holder_wide(monkeypatch):
    monkeypatch.setattr(mod, "MAX_PROBES_PER_HOUR", 3)
    now = [0.0]
    store = _probe_store(now)
    probes = 0

    async def probe() -> bool:
        nonlocal probes
        probes += 1
        return True

    for i in range(4):
        url = f"https://h{i}.example.org/federation/inbox/x"
        assert store.note(f"seat-{i}", url)
        assert await store.ensure_proven(f"seat-{i}", url, probe) is (i < 3)
    assert probes == 3
    assert store.get("seat-3") is not None  # declined, not refused
    now[0] += 3600 + 1
    assert store.note("seat-3", "https://h3.example.org/federation/inbox/x")
    assert await store.ensure_proven(
        "seat-3", "https://h3.example.org/federation/inbox/x", probe
    )


async def test_a_host_refused_for_two_households_is_refused_for_all_unproven():
    """Holder-wide: a host that could not prove two households is not
    probed for any other unproven household for an hour — a household
    already proven at that host keeps working."""
    now = [0.0]
    store = _probe_store(now)
    host = "victim.example.org"
    proven = f"https://{host}/federation/inbox/real"
    assert store.note("seat-ok", proven)

    async def yes() -> bool:
        return True

    async def no() -> bool:
        return False

    assert await store.ensure_proven("seat-ok", proven, yes)
    for name in ("seat-a", "seat-b"):
        url = f"https://{host}/federation/inbox/{name}"
        assert store.note(name, url)
        assert not await store.ensure_proven(name, url, no)
    url = f"https://{host}/federation/inbox/seat-c"
    assert store.note("seat-c", url)

    calls: list[str] = []

    async def never() -> bool:  # pragma: no cover — must not run
        calls.append("probed")
        return False

    assert not await store.ensure_proven("seat-c", url, never)
    assert calls == []
    # The proven household is not blocked.
    assert await store.ensure_proven("seat-ok", proven, never)
    now[0] += mod.WEB_ADDRESS_TTL_S + 1
    assert store.note("seat-c", url)
    assert await store.ensure_proven("seat-c", url, yes)


def test_an_address_is_proven_until_it_changes():
    """Round-5 I1: the store remembers that an address proved the household
    once; re-announcing it keeps that, a new address starts unproven."""
    now = [0.0]
    store = WebAddresses(clock=lambda: now[0])
    assert store.note("seat-a", GOOD)
    assert not store.proven("seat-a", GOOD)
    store.prove("seat-a", GOOD)
    assert store.proven("seat-a", GOOD)
    assert store.note("seat-a", GOOD) and store.proven("seat-a", GOOD)
    # A proof for an address that is no longer the household's counts nothing.
    now[0] += mod.WEB_ADDRESS_MIN_CHANGE_S
    other = "https://other.example.org/federation/inbox/x"
    assert store.note("seat-a", other)
    assert not store.proven("seat-a", other)
    store.prove("seat-a", GOOD)
    assert not store.proven("seat-a", other)


def test_proven_is_judged_for_the_address_that_answered():
    """Round-5 re-review M1: a late answer from an old address is judged by
    that address, not by the household's newer, proven one."""
    now = [0.0]
    store = WebAddresses(clock=lambda: now[0])
    other = "https://other.example.org/federation/inbox/x"
    assert store.note("seat-a", GOOD)
    now[0] += mod.WEB_ADDRESS_MIN_CHANGE_S
    assert store.note("seat-a", other)
    store.prove("seat-a", other)
    assert store.proven("seat-a", other)
    assert not store.proven("seat-a", GOOD)


def test_a_late_refusal_of_an_old_address_keeps_the_current_one():
    """Round-5 re-review M2."""
    now = [0.0]
    store = WebAddresses(clock=lambda: now[0])
    other = "https://other.example.org/federation/inbox/x"
    assert store.note("seat-a", GOOD)
    now[0] += mod.WEB_ADDRESS_MIN_CHANGE_S
    assert store.note("seat-a", other)
    store.prove("seat-a", other)
    store.refuse("seat-a", GOOD)
    assert store.get("seat-a") == other
    assert not store.note("seat-a", GOOD)


def test_a_valid_receipt_lifts_a_refusal_of_that_address():
    """Round-5 re-review M3: a concurrent send refused the address, then a
    receipt from it lands — the receipt is the proof."""
    store = WebAddresses(clock=lambda: 0.0)
    assert store.note("seat-a", GOOD)
    store.refuse("seat-a", GOOD)
    store.prove("seat-a", GOOD)
    # Taken again at the household's next announcement (every direct
    # request carries it), not refused for an hour.
    assert store.note("seat-a", GOOD)


async def test_one_household_cannot_spend_the_holders_probe_budget():
    """Fable round 6 (I1): a household rotating paths on its own host gets
    at most :data:`MAX_PROBES_PER_HOUSEHOLD_HOUR` probes — the rest of the
    holder-wide budget stays for the others."""
    now = [0.0]
    store = _probe_store(now)
    probes: list[str] = []

    async def probe() -> bool:
        probes.append("x")
        return True

    for i in range(mod.MAX_PROBES_PER_HOUSEHOLD_HOUR + 2):
        url = f"https://attacker.example.org/federation/inbox/{i}"
        assert store.note("seat-a", url)
        await store.ensure_proven("seat-a", url, probe)
        now[0] += mod.WEB_ADDRESS_MIN_CHANGE_S + 1
    assert len(probes) == mod.MAX_PROBES_PER_HOUSEHOLD_HOUR
    assert store.note("seat-b", GOOD)
    assert await store.ensure_proven("seat-b", GOOD, probe)


async def test_an_address_on_a_host_refused_mid_probe_is_never_probed():
    """Fable round 6 (M2): /b taken while the probe of /a on the same host
    was in flight is refused with it — one probe per host per household."""
    now = [mod.WEB_ADDRESS_MIN_CHANGE_S]
    store = _probe_store(now)
    a = "https://victim.example.org/federation/inbox/a"
    b = "https://victim.example.org/federation/inbox/b"
    assert store.note("seat-a", a)
    gate = asyncio.Event()

    async def fail() -> bool:
        await gate.wait()
        return False

    first = asyncio.create_task(store.ensure_proven("seat-a", a, fail))
    await asyncio.sleep(0)
    now[0] += mod.WEB_ADDRESS_MIN_CHANGE_S
    assert store.note("seat-a", b)
    gate.set()
    assert not await first

    again: list[str] = []

    async def record() -> bool:
        again.append(b)
        return False

    assert not await store.ensure_proven("seat-a", b, record)
    assert again == [] and store.get("seat-a") is None


async def test_a_probe_that_was_never_sent_refuses_nothing():
    """Fable round 6 (M4): ``None`` — nothing could be sealed here — says
    nothing about the address."""
    store = _probe_store([0.0])
    assert store.note("seat-a", GOOD)

    async def unsent() -> None:
        return None

    assert not await store.ensure_proven("seat-a", GOOD, unsent)
    assert store.get("seat-a") == GOOD


async def test_a_cancelled_probe_refuses_nothing_and_frees_its_waiters():
    """Shutdown cancels the task running the probe: its waiters get
    ``False``, the address stays, and the next chunk probes again."""
    store = _probe_store([0.0])
    assert store.note("seat-a", GOOD)
    gate = asyncio.Event()

    async def held() -> bool:
        await gate.wait()
        return True

    running = asyncio.create_task(store.ensure_proven("seat-a", GOOD, held))
    await asyncio.sleep(0)
    waiter = asyncio.create_task(store.ensure_proven("seat-a", GOOD, held))
    await asyncio.sleep(0)
    running.cancel()
    with pytest.raises(asyncio.CancelledError):
        await running
    assert await waiter is False
    assert store.get("seat-a") == GOOD

    async def yes() -> bool:
        return True

    assert await store.ensure_proven("seat-a", GOOD, yes)


async def test_a_probe_never_sent_spends_no_budget(monkeypatch):
    monkeypatch.setattr(mod, "MAX_PROBES_PER_HOUSEHOLD_HOUR", 1)
    store = _probe_store([0.0])
    assert store.note("seat-a", GOOD)

    async def unsent() -> None:
        return None

    async def yes() -> bool:
        return True

    assert not await store.ensure_proven("seat-a", GOOD, unsent)
    assert await store.ensure_proven("seat-a", GOOD, yes)
