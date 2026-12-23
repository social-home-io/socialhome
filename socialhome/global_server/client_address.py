"""Who a request to the GFS comes from — the one answer every reader uses.

``X-Forwarded-For`` is client-supplied. wirehawk believes it only when the
TCP peer is in ``[server] trusted_proxies``, and with ``proxy_hops=1``
(:func:`~socialhome.global_server.server.gfs_server_config`) it reads only the
LAST entry, the hop that proxy appended. Everything to its left was written by
the client. A second reader anywhere else would re-open the spoof: a fresh
rate-limit bucket per request, or a forged ``admin_ip`` in the audit log.

Two limits, both described in ``docs/api.md``:

* **Single hop.** Behind a chain of proxies the last entry is the outer
  proxy, so every client behind the chain shares one bucket.
* **The proxy must OVERWRITE the header.** One that passes the client's own
  header through (an L4/TCP proxy) lets the client choose the last entry.
  Behind such a front end the only safe setting is ``trusted_proxies = []``.
"""

from __future__ import annotations

from wirehawk import web

from ..rate_limiter import client_bucket

__all__ = ["client_ip", "client_key"]


def client_ip(request: web.Request) -> str:
    """The exact client address — for the audit trail and logs, never as a
    rate-limit key."""
    return str(request.client_ip)


def client_key(request: web.Request) -> str:
    """The rate-limit key of this request's client: :func:`client_ip`, an
    IPv6 address by its /64 (:func:`socialhome.rate_limiter.client_bucket`),
    so rotating through one subscriber's prefix can't mint fresh buckets."""
    return client_bucket(client_ip(request))
