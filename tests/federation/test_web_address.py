"""A household's web address announced to a household met through a GFS
(owner 2026-11-28, decision C) — every SSRF guard has a test here."""

from __future__ import annotations

import socket

import pytest

from socialhome.federation import web_address as mod
from socialhome.federation.web_address import (
    PublicOnlyResolver,
    WebAddresses,
    check_web_address,
    is_public_ip,
)
from socialhome.peer_url import InvalidPeerUrlError

pytestmark = pytest.mark.security

GOOD = "https://home.example.org/federation/inbox/abc123"


def test_a_public_https_address_is_taken():
    assert check_web_address(GOOD) == GOOD
    assert check_web_address("https://93.184.216.34/federation/inbox/x")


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
        "https://224.0.0.1/federation/inbox/x",  # multicast
        "https://240.0.0.1/federation/inbox/x",  # reserved
        "https://0.0.0.0/federation/inbox/x",  # unspecified
        "https://100.64.0.1/federation/inbox/x",  # shared address space (CGNAT)
        "https://home.local/federation/inbox/x",  # mDNS: a LAN name
        "https://router/federation/inbox/x",  # a single-label name
        "https://home.example.org/x\n",  # control characters
        "https://home.example.org/" + "a" * 600,  # too long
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
        self.closed = False

    async def resolve(self, host, port=0, family=socket.AF_INET):
        return [
            {
                "hostname": host,
                "host": h,
                "port": port,
                "family": socket.AF_INET,
                "proto": 0,
                "flags": 0,
            }
            for h in self.hosts
        ]

    async def close(self):
        self.closed = True


async def test_the_resolver_hands_out_public_addresses_only():
    resolver = PublicOnlyResolver(_Inner(["93.184.216.34"]))
    got = await resolver.resolve("home.example.org", 443)
    assert [r["host"] for r in got] == ["93.184.216.34"]


@pytest.mark.parametrize(
    "hosts",
    [["10.0.0.1"], ["93.184.216.34", "127.0.0.1"], ["169.254.169.254"], []],
)
async def test_the_resolver_refuses_a_name_with_any_private_answer(hosts):
    """DNS rebinding: a name that answers with ANY private, loopback,
    link-local, multicast or reserved address is refused whole — at every
    connection (redirects included), not only when it was announced."""
    with pytest.raises(OSError):
        await PublicOnlyResolver(_Inner(hosts)).resolve("evil.example", 443)


async def test_the_resolver_closes_its_inner_resolver():
    inner = _Inner(["93.184.216.34"])
    await PublicOnlyResolver(inner).close()
    assert inner.closed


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


def test_forget_drops_an_address():
    store = WebAddresses(clock=lambda: 0.0)
    store.note("seat-a", GOOD)
    store.forget("seat-a")
    assert store.get("seat-a") is None
