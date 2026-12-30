"""How often one client may call a route of the GFS.

One :class:`web.RateLimit` per budget; :func:`~.routes.register_routes` puts
them on the routes, and routes with the same one share its count. They count
per client address (an IPv6 client by its /64, as
:func:`~.client_address.client_key`) before the handler runs, so a flood is
shed before any body, signature or database work.

The budgets a handler counts itself, once it knows the household or the
channel, are in the services that own them.
"""

from __future__ import annotations

from collections.abc import Callable

from wirehawk import web

from . import envelope_relay, public
from .channels import CHANNEL_ROUTE_MAX_PER_MINUTE_PER_IP
from .space_media_auth import SPACE_MEDIA_MAX_PER_MINUTE_PER_IP
from .space_media_on_demand import WANTED_MAX_PER_MINUTE_PER_IP

__all__ = ["GfsRouteLimits"]


async def _refuse(_request: web.AsyncRequest, _retry_after: int) -> web.Response:
    return _busy_json(int(public.RATE_LIMIT_WINDOW_SECONDS))


async def _refuse_viewer(_request: web.AsyncRequest, retry_after: int) -> web.Response:
    """With the real wait, which the viewer shows its visitor."""
    return _busy_json(retry_after)


async def _refuse_page(_request: web.AsyncRequest, retry_after: int) -> web.Response:
    return public.busy_page_response(retry_after)


def _busy_json(retry_after: int) -> web.Response:
    return web.json_response(
        {"error": "rate_limited"},
        status=429,
        headers={"Retry-After": str(retry_after), "Cache-Control": "no-store"},
    )


def _everyone(_request: web.Request) -> str:
    return "*"


class GfsRouteLimits:
    """The limits of one application; each holds its counts.

    *nodes* is the cluster's live node count. The anonymous public limits are
    cluster-wide: each node allows its share (:func:`~.public.node_share`).
    """

    def __init__(self, nodes: Callable[[], int]) -> None:
        def per_client(limit: int, refusal=_refuse) -> web.RateLimit:
            return web.RateLimit(
                limit,
                public.RATE_LIMIT_WINDOW_SECONDS,
                key=web.RateLimitKey.CLIENT,
                refusal=refusal,
                max_keys=public.RATE_LIMIT_MAX_TRACKED_IPS,
            )

        def per_client_in_cluster(limit: int, refusal=_refuse) -> web.RateLimit:
            return web.RateLimit(
                lambda: public.node_share(limit, nodes()),
                public.RATE_LIMIT_WINDOW_SECONDS,
                key=web.RateLimitKey.CLIENT,
                refusal=refusal,
                max_keys=public.RATE_LIMIT_MAX_TRACKED_IPS,
            )

        # The public HTML pages. ``/join/`` is one of them: the page an
        # attacker would hammer to walk the token space. It writes nothing,
        # so the client address is all there is to count by.
        self.pages = per_client_in_cluster(public.LISTING_MAX_PER_MINUTE, _refuse_page)
        # The pages' JSON for the pinned viewer, in a window of its own: a
        # page opened through the viewer is the hand-off page plus this JSON,
        # and sharing one budget made each visitor cost two — a room of 40
        # phones behind one address ran out after about 15.
        self.viewer_pages = per_client_in_cluster(
            public.LISTING_MAX_PER_MINUTE, _refuse_viewer
        )
        # The anonymous RTC entry points (an offer, a relay stream): each
        # pushes a WS frame to the author. Not the signed author uploads,
        # not the high-frequency session and ICE polls.
        self.public_rtc = per_client_in_cluster(public.PUBLIC_RTC_MAX_PER_MINUTE)
        self.ice_servers = per_client_in_cluster(public.ICE_SERVERS_MAX_PER_MINUTE)
        # Per client AND across all of them, whether or not open sign-up is
        # on, so the answer never depends on the setting.
        self.signup = (
            per_client(public.SIGNUP_MAX_PER_MINUTE),
            web.RateLimit(
                public.SIGNUP_MAX_PER_MINUTE_GLOBAL,
                public.RATE_LIMIT_WINDOW_SECONDS,
                key=_everyone,
                refusal=_refuse,
            ),
        )
        self.register = per_client(public.REGISTER_MAX_PER_MINUTE)
        self.proof = per_client(public.PROOF_MAX_PER_MINUTE)
        # The relay is anonymous by design: the client address is the only
        # handle for shedding a flood. Per node.
        self.envelope = per_client(envelope_relay.ENVELOPE_MAX_PER_MINUTE)
        self.envelope_multi = per_client(envelope_relay.ENVELOPE_MULTI_MAX_PER_MINUTE)
        self.mailbox_register = per_client_in_cluster(
            envelope_relay.MAILBOX_REGISTER_MAX_PER_MINUTE
        )
        self.mailbox_unregister = per_client_in_cluster(
            envelope_relay.MAILBOX_UNREGISTER_MAX_PER_MINUTE
        )
        self.mailbox_claim = per_client_in_cluster(
            envelope_relay.MAILBOX_CLAIM_MAX_PER_MINUTE
        )
        self.mailbox_tickets = per_client_in_cluster(
            envelope_relay.MAILBOX_TICKETS_MAX_PER_MINUTE
        )
        # One window for every ``/gfs/channels/*`` route.
        self.channels = per_client_in_cluster(CHANNEL_ROUTE_MAX_PER_MINUTE_PER_IP)
        # Space media uploads and deletes, not the public ``GET`` (a CDN
        # serves most of those).
        self.space_media_writes = per_client_in_cluster(
            SPACE_MEDIA_MAX_PER_MINUTE_PER_IP
        )
        self.space_media_wanted = per_client_in_cluster(WANTED_MAX_PER_MINUTE_PER_IP)
