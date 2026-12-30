"""In-memory sliding-window rate limiter (§5.2).

Per-process, household scale. Buckets are keyed on ``(user_id, path_prefix)``
so that two endpoints under the same top-level path share a quota.

The data structure is a ``dict[bucket_key, list[float]]`` of monotonic
timestamps. Old entries are garbage-collected lazily on every ``check()`` —
no background cleanup task is required.
"""

from __future__ import annotations

import ipaddress
import math
import time
from collections import OrderedDict
from collections.abc import Callable

from wirehawk import web

#: Prefix length an IPv6 client is bucketed by. One subscriber (a home, a
#: VPS) is routinely handed a whole /64 and can source requests from any of
#: its 2^64 addresses, so a per-address key gives it unlimited buckets.
IPV6_BUCKET_PREFIX: int = 64


def client_bucket(raw: str | None) -> str:
    """The per-client rate-limit key for the address ``raw``.

    IPv4 stays the exact address; IPv6 collapses to its /64 network
    (``2001:db8:1:2::/64``); an IPv4-mapped IPv6 address (``::ffff:a.b.c.d``)
    is the IPv4 host it names; an IPv6 zone (``%eth0``) is dropped. A missing
    address is ``"unknown"`` (one shared bucket, never unlimited), and a
    non-address peer string (e.g. a unix socket) is passed through as-is.

    The ONE derivation every per-address limiter uses — the household's
    unauthenticated routes and the GFS's limiters alike — so a client can't
    find a limiter that buckets it more finely than the rest.
    """
    if not raw:
        return "unknown"
    text = raw.strip().split("%", 1)[0]
    try:
        addr = ipaddress.ip_address(text)
    except ValueError:
        return raw
    if isinstance(addr, ipaddress.IPv6Address):
        if addr.ipv4_mapped is not None:
            return str(addr.ipv4_mapped)
        return str(ipaddress.IPv6Network((addr, IPV6_BUCKET_PREFIX), strict=False))
    return str(addr)


def address_client_key(request: web.AsyncRequest) -> str:
    """The per-client key of a signed-URL request: its address bucket."""
    return client_bucket(request.remote_address.host)


def ingress_client_key(request: web.AsyncRequest) -> str:
    """The per-client key of a signed-URL request behind HA ingress.

    Every browser reaches the app through the Supervisor, so every request
    has the Supervisor's address and an address bucket is one bucket for the
    whole household. The Supervisor stamps the session user on every proxied
    request (``X-Remote-User-Id``, set after it drops any client-supplied
    ``X-Remote-User-*`` header — ``supervisor/api/ingress.py``
    ``_init_header``), and HA Core sets ``X-Hass-Source: core.ingress``
    (``homeassistant/components/hassio/ingress.py``), so behind ingress the
    user id is the honest per-client key. A request without them falls back
    to the address. Only wire this where the adapter has
    ``Capability.INGRESS``: anywhere else the headers are the client's own.
    """
    if request.headers.get("X-Hass-Source") == "core.ingress":
        ha_user = request.headers.get("X-Remote-User-Id")
        if ha_user:
            return f"ha-user:{ha_user}"
    return address_client_key(request)


class RateLimiter:
    """A trivially simple sliding-window rate limiter.

    Usage::

        limiter = RateLimiter()
        allowed = await limiter.check(user_id, path, limit=60, window_s=60)
        if not allowed:
            return error_response(429, "RATE_LIMITED")

    The first two path segments define the bucket, so e.g.
    ``/api/posts/123/comments`` and ``/api/posts/456/comments`` share a
    bucket — a user hammering either still hits the same quota.
    """

    __slots__ = ("_max_keys", "_monotonic", "_windows")

    def __init__(
        self,
        *,
        monotonic: Callable[[], float] = time.monotonic,
        max_keys: int | None = None,
    ) -> None:
        """``max_keys`` bounds a limiter keyed on identities a peer can mint
        (e.g. author ids): past it the key touched longest ago is dropped —
        its budget starts afresh, the only cost. A key being refused is
        touched by every refusal, so ordinary traffic doesn't evict it (a
        flood of ``max_keys`` new keys can). ``None``: unbounded."""
        self._windows: OrderedDict[str, list[float]] = OrderedDict()
        self._monotonic = monotonic
        self._max_keys = max_keys

    async def check(self, user_id: str, path: str, limit: int, window_s: int) -> bool:
        """Return ``True`` if the request is allowed, ``False`` if not."""
        return self.is_allowed(
            self.bucket_key(user_id, path), limit=limit, window_s=window_s
        )

    def is_allowed(self, key: str, *, limit: int, window_s: int) -> bool:
        """Synchronous variant keyed on an arbitrary string.

        Useful in places where ``check()`` would require contriving a
        ``path`` — e.g. background workers. Returns the same semantics.
        """
        now = self._monotonic()
        cutoff = now - window_s
        times = [t for t in self._windows.get(key, ()) if t > cutoff]
        allowed = len(times) < limit
        if allowed:
            times.append(now)
        self._store(key, times)
        return allowed

    def _store(self, key: str, times: list[float]) -> None:
        self._windows[key] = times
        if self._max_keys is None:
            return
        # Least recently touched first.
        self._windows.move_to_end(key)
        while len(self._windows) > self._max_keys:
            self._windows.popitem(last=False)

    def has_room(self, key: str, *, limit: int, window_s: int) -> bool:
        """Whether :meth:`is_allowed` would allow ``key`` now. Pure read:
        records nothing — for a caller that charges (``is_allowed``) only
        once the work turned out to count."""
        cutoff = self._monotonic() - window_s
        return sum(1 for t in self._windows.get(key, ()) if t > cutoff) < limit

    def retry_after_s(self, key: str, *, window_s: int) -> int:
        """Whole seconds until ``key``'s oldest request leaves the window.

        That is the first moment a refused caller can be allowed again —
        what an HTTP ``Retry-After`` should say. Rounded up and never below
        ``1`` for a bucket that holds anything (``0`` for an empty one), so
        a caller that honours it does not come back a fraction early. Pure
        read: records nothing.
        """
        times = self._windows.get(key)
        if not times:
            return 0
        remaining = times[0] + window_s - self._monotonic()
        return max(1, math.ceil(remaining))

    def prune(self, *, window_s: int, prefix: str = "") -> None:
        """Forget every key with no hit in the last ``window_s`` seconds —
        for limiters keyed on client addresses, which never repeat.

        ``prefix`` limits the sweep to keys starting with it, so a shared
        limiter can drop its short-window per-address keys without
        forgetting a longer-window bucket that uses another prefix."""
        cutoff = self._monotonic() - window_s
        for key in [
            k
            for k, t in self._windows.items()
            if k.startswith(prefix) and (not t or t[-1] <= cutoff)
        ]:
            del self._windows[key]

    @property
    def now(self) -> float:
        """The limiter's monotonic clock reading."""
        return self._monotonic()

    @property
    def key_count(self) -> int:
        return len(self._windows)

    def reset(self, bucket_or_key: str | None = None) -> None:
        """Reset a single bucket (or the whole limiter when ``None``)."""
        if bucket_or_key is None:
            self._windows.clear()
        else:
            self._windows.pop(bucket_or_key, None)

    @staticmethod
    def bucket_key(user_id: str, path: str) -> str:
        """The key :meth:`check` counts *path* under for *user_id* (its first
        two path segments) — for :meth:`retry_after_s` on a refusal."""
        parts = path.strip("/").split("/")[:2]
        return f"{user_id}:{'/'.join(parts)}"
