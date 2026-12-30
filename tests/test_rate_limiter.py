"""Tests for socialhome.rate_limiter."""

from __future__ import annotations

import pytest
from wirehawk.testing import make_mocked_async_request

from socialhome.rate_limiter import (
    RateLimiter,
    address_client_key,
    client_bucket,
    ingress_client_key,
)


async def test_allows_within_limit():
    """Requests within the rate limit are all permitted."""
    times = iter([0.0, 0.1, 0.2])
    rl = RateLimiter(monotonic=lambda: next(times))
    assert await rl.check("u1", "/api/x", limit=3, window_s=1) is True
    assert await rl.check("u1", "/api/x", limit=3, window_s=1) is True
    assert await rl.check("u1", "/api/x", limit=3, window_s=1) is True


async def test_blocks_over_limit():
    """The request exceeding the limit is denied."""
    times = iter([0.0, 0.1, 0.2, 0.3])
    rl = RateLimiter(monotonic=lambda: next(times))
    for _ in range(3):
        await rl.check("u1", "/api/x", limit=3, window_s=1)
    assert await rl.check("u1", "/api/x", limit=3, window_s=1) is False


async def test_different_users_independent():
    """Rate limits are per-user; u2 is not affected by u1 hitting the limit."""
    times = iter([0.0, 0.1, 0.2, 0.3, 0.4])
    rl = RateLimiter(monotonic=lambda: next(times))
    for _ in range(3):
        await rl.check("u1", "/api/x", limit=3, window_s=1)
    assert await rl.check("u1", "/api/x", limit=3, window_s=1) is False
    assert await rl.check("u2", "/api/x", limit=3, window_s=1) is True


def test_sync_is_allowed():
    """Synchronous is_allowed helper works without awaiting."""
    t = [0.0]
    rl = RateLimiter(monotonic=lambda: t[0])
    assert rl.is_allowed("key", limit=2, window_s=1) is True
    assert rl.is_allowed("key", limit=2, window_s=1) is True
    assert rl.is_allowed("key", limit=2, window_s=1) is False


def test_reset_clears_all_buckets():
    """reset() with no key empties every bucket."""
    rl = RateLimiter()
    rl.is_allowed("k", limit=1, window_s=60)
    rl.reset()
    assert rl.is_allowed("k", limit=1, window_s=60) is True


def test_reset_clears_single_bucket():
    """reset(key) clears only that one bucket, leaving others intact."""
    t = [0.0]
    rl = RateLimiter(monotonic=lambda: t[0])
    rl.is_allowed("a", limit=1, window_s=60)
    rl.is_allowed("b", limit=1, window_s=60)
    rl.reset("a")
    assert rl.is_allowed("a", limit=1, window_s=60) is True
    assert rl.is_allowed("b", limit=1, window_s=60) is False


async def test_check_uses_first_two_path_segments_as_bucket():
    """check() buckets by /segment-1/segment-2 regardless of trailing path."""
    rl = RateLimiter()
    assert (
        await rl.check(
            "u1",
            "/api/feed/posts/123/comments",
            limit=100,
            window_s=60,
        )
        is True
    )


def test_retry_after_s_counts_down_to_the_oldest_stamp_leaving_the_window():
    """``Retry-After`` for a full sliding-window bucket is the time until
    its oldest request ages out — the first moment a new one is allowed."""
    now = [100.0]
    rl = RateLimiter(monotonic=lambda: now[0])
    assert rl.is_allowed("k", limit=2, window_s=60)
    now[0] = 110.0
    assert rl.is_allowed("k", limit=2, window_s=60)
    assert not rl.is_allowed("k", limit=2, window_s=60)
    now[0] = 120.0
    # Oldest stamp (100) leaves the 60 s window at 160 → 40 s from now.
    assert rl.retry_after_s("k", window_s=60) == 40
    now[0] = 159.5
    assert rl.retry_after_s("k", window_s=60) == 1  # rounded up, never 0


def test_has_room_reads_without_recording():
    """``has_room`` answers what ``is_allowed`` would, and records nothing —
    for a caller that charges only once the work turned out to count."""
    now = [100.0]
    rl = RateLimiter(monotonic=lambda: now[0])
    assert rl.has_room("k", limit=1, window_s=60)
    assert rl.has_room("k", limit=1, window_s=60)
    assert rl.is_allowed("k", limit=1, window_s=60)
    assert not rl.has_room("k", limit=1, window_s=60)
    now[0] = 161.0
    assert rl.has_room("k", limit=1, window_s=60)


def test_retry_after_s_is_zero_for_an_empty_bucket():
    rl = RateLimiter()
    assert rl.retry_after_s("never-seen", window_s=60) == 0


def test_client_bucket_keeps_ipv4_as_is():
    assert client_bucket("203.0.113.9") == "203.0.113.9"


def test_client_bucket_collapses_ipv6_to_its_64():
    """One IPv6 subscriber owns a whole /64 and can rotate through 2^64
    addresses — keying on the full address hands it a fresh bucket each
    time. Every address in the /64 shares one bucket."""
    a = client_bucket("2001:db8:1:2::1")
    b = client_bucket("2001:db8:1:2:ffff:ffff:ffff:fffe")
    assert a == b == "2001:db8:1:2::/64"


def test_client_bucket_separates_different_64s():
    assert client_bucket("2001:db8:1:2::1") != client_bucket("2001:db8:1:3::1")


def test_client_bucket_unmaps_ipv4_mapped_ipv6():
    assert client_bucket("::ffff:198.51.100.7") == "198.51.100.7"


def test_client_bucket_strips_zone_id():
    assert client_bucket("fe80::1%eth0") == client_bucket("fe80::2%eth1")


def test_client_bucket_missing_or_unparseable():
    assert client_bucket(None) == "unknown"
    assert client_bucket("") == "unknown"
    # Not an address (e.g. a unix-socket peer) — passed through, still a key.
    assert client_bucket("not-an-ip") == "not-an-ip"


def test_prune_drops_keys_with_no_hit_in_the_window():
    now = [1000.0]
    rl = RateLimiter(monotonic=lambda: now[0])
    assert rl.is_allowed("a", limit=5, window_s=60)
    now[0] += 30
    assert rl.is_allowed("b", limit=5, window_s=60)
    now[0] += 40
    rl.prune(window_s=60)
    assert rl.key_count == 1
    assert rl.is_allowed("b", limit=1, window_s=60) is False


def test_max_keys_drops_the_least_recently_used_key():
    """A limiter keyed on identities a peer can mint (author ids) is bounded:
    past ``max_keys`` the key touched longest ago goes first."""
    limiter = RateLimiter(max_keys=2)
    limiter.is_allowed("a", limit=5, window_s=60)
    limiter.is_allowed("b", limit=5, window_s=60)
    limiter.is_allowed("a", limit=5, window_s=60)  # a is now the newest
    limiter.is_allowed("c", limit=5, window_s=60)
    assert limiter.key_count == 2
    assert limiter.has_room("b", limit=1, window_s=60)  # b was dropped
    assert not limiter.has_room("a", limit=2, window_s=60)  # a kept its 2


def test_max_keys_keeps_a_refused_key_that_stays_busy():
    """A key held at its limit stays in the map while it is being refused
    (each refusal touches it), so new keys can't wipe its budget."""
    limiter = RateLimiter(max_keys=2)
    assert limiter.is_allowed("flood", limit=1, window_s=60)
    limiter.is_allowed("x", limit=5, window_s=60)
    assert not limiter.is_allowed("flood", limit=1, window_s=60)
    limiter.is_allowed("y", limit=5, window_s=60)
    assert not limiter.is_allowed("flood", limit=1, window_s=60)


async def test_check_honours_max_keys():
    limiter = RateLimiter(max_keys=1)
    await limiter.check("u1", "/api/a", 5, 60)
    await limiter.check("u2", "/api/a", 5, 60)
    assert limiter.key_count == 1


def test_no_max_keys_keeps_every_key():
    limiter = RateLimiter()
    for i in range(100):
        limiter.is_allowed(f"k{i}", limit=1, window_s=60)
    assert limiter.key_count == 100


def _keyed_request(headers: dict[str, str], ip: str = "172.30.32.2"):
    return make_mocked_async_request(
        "GET", "/api/users/u1/picture", headers=headers, remote=ip
    )


def test_address_client_key_is_the_address_bucket():
    assert address_client_key(_keyed_request({})) == "172.30.32.2"


def test_ingress_client_key_uses_the_supervisor_stamped_user():
    req = _keyed_request({"X-Hass-Source": "core.ingress", "X-Remote-User-Id": "abc"})
    assert ingress_client_key(req) == "ha-user:abc"


@pytest.mark.parametrize(
    "headers",
    [
        {},
        {"X-Remote-User-Id": "abc"},  # not through HA Core's ingress
        {"X-Hass-Source": "core.ingress"},  # no session user stamped
    ],
)
def test_ingress_client_key_falls_back_to_the_address(headers):
    assert ingress_client_key(_keyed_request(headers)) == "172.30.32.2"
