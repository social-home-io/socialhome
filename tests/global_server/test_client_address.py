"""One answer to "who is the client?" across the whole GFS process.

``X-Forwarded-For`` is client-supplied. wirehawk decides whether to believe
it, from the ``trusted_proxies`` and ``proxy_hops`` the GFS hands it
(``gfs_server_config``); :mod:`socialhome.global_server.client_address` is
what every limiter and view reads. A second reader anywhere else silently
re-opens the spoof: a fresh rate-limit bucket per request, or a forged
``admin_ip`` in the audit log.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from wirehawk import web
from wirehawk.testing import make_mocked_async_request

from socialhome.access_log import redacting_access_log_formatter
from socialhome.global_server.client_address import client_ip, client_key
from socialhome.global_server.config import DEFAULT_TRUSTED_PROXIES, GfsConfig
from socialhome.global_server.routes.base import GfsBaseView
from socialhome.global_server.server import gfs_server_config

_GFS_DIR = Path(__file__).resolve().parents[2] / "socialhome" / "global_server"

#: Matches an actual header READ (``headers.get("X-Forwarded-For")``,
#: ``headers.get_all(...)`` / ``headers["X-Forwarded-For"]``) — prose
#: mentioning the header is fine and deliberately not flagged.
_HEADER_READ = re.compile(
    r"""headers\s*(?:\.get(?:_all)?\(|\[)\s*["']X-Forwarded-For["']""", re.IGNORECASE
)


def _request(
    peer: str,
    *xff: str,
    trusted: tuple[str, ...] = DEFAULT_TRUSTED_PROXIES,
) -> web.AsyncRequest:
    """A request as the GFS sees it: its own server config, a peer address
    and one ``X-Forwarded-For`` line per entry of *xff*."""
    config = GfsConfig(
        base_url="http://gfs.test", instance_id="gfs-test", trusted_proxies=trusted
    )
    return make_mocked_async_request(
        "GET",
        "/",
        [("X-Forwarded-For", line) for line in xff],
        remote=peer,
        app=web.Application(config=gfs_server_config(config)),
    )


def test_nothing_in_the_gfs_reads_forwarded_for_itself():
    """A home-made parse of the header must not creep back in."""
    readers = [
        path.relative_to(_GFS_DIR).as_posix()
        for path in _GFS_DIR.rglob("*.py")
        if _HEADER_READ.search(path.read_text(encoding="utf-8"))
    ]
    assert readers == []


@pytest.mark.security
def test_an_untrusted_peer_cannot_name_itself():
    """A direct internet peer can rotate ``X-Forwarded-For`` freely — believing
    it would let one attacker mint an unlimited number of rate-limit buckets."""
    assert client_ip(_request("203.0.113.9", "1.2.3.4")) == "203.0.113.9"


@pytest.mark.security
@pytest.mark.parametrize(
    "lines",
    [
        ("9.9.9.9, 198.51.100.7",),
        ("evil, 198.51.100.7",),
        # The proxy appends to the last line; a second one the client sent
        # must not choose the address.
        ("9.9.9.9", "198.51.100.7"),
        ("9.9.9.9, 1.1.1.1", "203.0.113.4, 198.51.100.7"),
    ],
)
def test_behind_a_trusted_proxy_only_the_last_entry_counts(lines):
    """The last entry is the one the proxy appended — every entry to its left
    was supplied by the client and is forgeable."""
    assert client_ip(_request("127.0.0.1", *lines)) == "198.51.100.7"


@pytest.mark.security
@pytest.mark.parametrize("client", ["10.0.0.2", "172.18.0.1", "192.168.1.20"])
def test_a_client_in_a_trusted_network_cannot_name_another_address(client):
    """The default trusts every private network, and a client can be in one
    too (a LAN, Docker's NAT). It is the client, not one more proxy to skip:
    ``proxy_hops=1``. Without that bound this resolves to 9.9.9.9."""
    assert client_ip(_request("127.0.0.1", f"9.9.9.9, {client}")) == client


@pytest.mark.parametrize(
    "peer",
    ["127.0.0.1", "10.1.2.3", "172.16.4.5", "192.168.1.1", "::1", "fd00::1"],
)
def test_the_default_trusts_loopback_and_private_proxies(peer):
    """Docker / reverse-proxy deployments (proxy on the same host or private
    network) keep per-client limiting with no configuration."""
    assert client_ip(_request(peer, "1.2.3.4")) == "1.2.3.4"


@pytest.mark.parametrize("peer", ["::ffff:127.0.0.1", "::ffff:10.0.0.5"])
def test_an_ipv4_mapped_proxy_is_still_trusted(peer):
    """A dual-stack listener reports a local proxy as ``::ffff:127.0.0.1``.
    Not recognising it would put EVERY client behind it in one bucket."""
    assert client_ip(_request(peer, "1.2.3.4")) == "1.2.3.4"


def test_an_empty_trusted_list_never_honours_the_header():
    """``trusted_proxies = []`` is the internet-facing posture."""
    assert client_ip(_request("127.0.0.1", "1.2.3.4", trusted=())) == "127.0.0.1"


def test_an_explicitly_configured_proxy_is_honoured():
    # Host bits may be set, and an entry that names no network is ignored.
    trusted = ("198.51.100.1/24", "bogus-entry")
    assert client_ip(_request("198.51.100.1", "1.2.3.4", trusted=trusted)) == "1.2.3.4"
    assert (
        client_ip(_request("203.0.113.1", "1.2.3.4", trusted=trusted)) == "203.0.113.1"
    )


@pytest.mark.parametrize("entry", ["not-an-ip", "", "1.2.3.4, nonsense"])
def test_a_malformed_last_entry_falls_back_to_the_peer(entry):
    """Never key a limiter on an attacker-chosen string."""
    assert client_ip(_request("127.0.0.1", entry)) == "127.0.0.1"


@pytest.mark.parametrize(
    "entry", ["198.51.100.7", "::ffff:198.51.100.7", "198.51.100.7:51234"]
)
def test_one_host_is_one_address_however_it_is_spelled(entry):
    """Two spellings of a host must not be two budgets."""
    assert client_ip(_request("127.0.0.1", entry)) == "198.51.100.7"


@pytest.mark.parametrize("zone", ["eth0", "1", "A" * 4096])
def test_an_ipv6_zone_is_not_part_of_the_address(zone):
    """Else every zone spelling mints a fresh bucket, with a key as long as
    the attacker likes."""
    assert client_ip(_request("127.0.0.1", f"2001:db8::1%{zone}")) == "2001:db8::1"


def test_the_key_collapses_ipv6_to_its_64_and_leaves_ipv4():
    """One subscriber holds a whole /64 and could otherwise rotate past every
    limit. The audit trail keeps the exact address."""
    a = _request("127.0.0.1", "2001:db8:5:6::1")
    b = _request("127.0.0.1", "2001:db8:5:6:dead:beef::9")
    c = _request("127.0.0.1", "2001:db8:5:7::1")
    assert client_key(a) == client_key(b) == "2001:db8:5:6::/64"
    assert client_key(c) == "2001:db8:5:7::/64"
    assert client_ip(a) == "2001:db8:5:6::1"
    assert client_key(_request("203.0.113.9")) == "203.0.113.9"


@pytest.mark.security
def test_the_access_log_names_the_peer_not_the_client():
    """Behind a proxy the log must not collect who opened which page and when:
    it names the proxy, as the GFS never needs more."""
    line = redacting_access_log_formatter(
        _request("10.0.0.2", "198.51.100.7"), web.Response(status=200), 0.001
    )
    assert line is not None
    assert line.startswith('10.0.0.2 "GET / HTTP/1.1" 200 ')
    assert "198.51.100.7" not in line


def test_the_base_view_uses_them():
    view = GfsBaseView(_request("127.0.0.1", "10.0.0.1, 2001:db8:5:6::1"))
    assert view.client_ip() == "2001:db8:5:6::1"
    assert view.client_bucket() == "2001:db8:5:6::/64"
