"""How often a person may call the household API (§25.7).

One :class:`web.RateLimit` per budget; :mod:`socialhome.routes` puts them on the
routes, and routes with the same one share its count. A route without one of
its own has the application's (:attr:`RouteLimits.default`): 60 a minute per
person and API area.

They count between the sign-in and the permissions of a route, so a refused
request (a space without a seat) uses up the budget too.
"""

from __future__ import annotations

from collections.abc import Callable

from wirehawk import web

from .auth import SIGNED_URL_PRINCIPAL, USER_KEY
from .rate_limiter import address_client_key
from .security import error_response

__all__ = ["RouteLimits"]


async def _refuse(_request: web.AsyncRequest, retry_after: int) -> web.Response:
    return error_response(
        429,
        "RATE_LIMITED",
        "Too many requests — wait a moment.",
        extra={"retry_after": retry_after},
    )


def _person(request: web.AsyncRequest) -> str:
    return request[USER_KEY].user_id


def _person_and_area(request: web.AsyncRequest) -> tuple[str, str]:
    """The person and the first two segments of the route (``api/feed``)."""
    route = request.match_info.route
    area = "" if route is None else "/".join(route.path.strip("/").split("/")[:2])
    return _person(request), area


def _limit(limit: int, window_s: int = 60) -> web.RateLimit:
    return web.RateLimit(limit, window_s, key=_person, refusal=_refuse)


class RouteLimits:
    """The limits of one application; each holds its counts.

    ``client_key`` names the client of a signed media URL: its address, or
    behind HA ingress, where every browser has the Supervisor's address, the
    Supervisor-stamped user (:func:`~.rate_limiter.ingress_client_key`).
    """

    def __init__(
        self, *, client_key: Callable[[web.AsyncRequest], str] = address_client_key
    ) -> None:
        def person_or_client(request: web.AsyncRequest) -> str | tuple[str, str]:
            person = _person(request)
            if person == SIGNED_URL_PRINCIPAL:
                return person, client_key(request)
            return person

        def media() -> web.RateLimit:
            return web.RateLimit(600, 60, key=person_or_client, refusal=_refuse)

        self.default = web.RateLimit(60, 60, key=_person_and_area, refusal=_refuse)

        # Browser-loaded media (``<img src>`` / ``<video src>``) served from this
        # household's own storage. These GETs authenticate with a signed URL, i.e.
        # as the constant ``SIGNED_URL_PRINCIPAL``, so counting per person would be
        # one budget for the household: one Friends page (22+ avatars) used it up.
        # They count per client (``client_key``), so one busy browser, or a leaked
        # URL, can't drain everyone's budget. 600/min still caps what a single
        # client can pull; the bytes are local, nothing goes upstream.
        self.media_files = media()
        self.user_pictures = media()
        self.space_member_pictures = media()
        # A space post's author picture (a remote author's, by space-scoped id).
        self.space_author_pictures = media()
        self.space_covers = media()
        self.space_icons = media()

        # Discover-tab avatars proxied from a GFS: every hit is an
        # upstream fetch, so — like map tiles — the bucket stays
        # household-wide (not per client, as the media above) to cap what a
        # leaked URL can drive at the GFS.
        self.gfs_pictures = _limit(300)
        # Moderation.
        self.space_ban = _limit(5)
        self.call_decline = _limit(10)
        self.call_hangup = _limit(30)
        # Trickle ICE: every leg of a group-call mesh posts its own
        # candidates within seconds (5 legs × several candidates).
        self.call_ice = _limit(300)
        # The rest of an in-call browser's traffic gets its own buckets
        # too: under the 10/min of ``calls`` a callee who had been in a call within the last minute (``quality`` is
        # sampled every 10 s) got 429 on ``POST /join`` and its
        # callee-to-callee leg was never offered. A group callee
        # answers the ring plus one leg per other callee (≤ 4) and
        # offers its own legs in one ``join``.
        self.call_answer = _limit(60)
        self.call_join = _limit(30)
        self.call_quality = _limit(30)
        self.call_ice_servers = _limit(30)
        # Map tiles — *looser* than the default. Leaflet's ``<img>`` loads all
        # authenticate as the constant ``SIGNED_URL_PRINCIPAL``, so
        # one bucket is shared by every member of the household and
        # every map on the page; a desktop viewport is ~20 tiles, so
        # the 60/min default turned the map grey after one pan.
        # 1200/min covers several members panning several maps while
        # still capping what a leaked signed URL can drive upstream —
        # unbounded traffic from the household IP risks an OSMF ban.
        self.map_tiles = _limit(1200)
        # Conversations — *looser* than the default. Every
        # ``/api/conversations/...`` path shares one bucket per user,
        # and opening a single thread costs about 8 requests (list,
        # item, members, messages, delivery states, gaps, read, …),
        # so the 60/min default 429'd the 8th thread opened in a
        # minute and the thread rendered empty. 600/min covers fast
        # switching between chats and the embedded household chat.
        self.conversations = _limit(600)
        # Spaces — *looser* than the default for the same reason:
        # opening one space costs ~10 requests (detail, members, feed,
        # theme, moderation, proposals, notif-prefs, compat, chat, …),
        # so the 60/min default 429'd the ~6th space opened in a minute.
        # The writes worth keeping tight have limits of their own.
        # Create a space.
        self.space_create = _limit(20)
        # Redeem an invite code.
        self.space_join = _limit(20)
        self.space_join_request = _limit(20)
        self.space_invite_token = _limit(30)
        self.space_remote_invite = _limit(30)
        self.space_subscribe = _limit(20)
        self.spaces = _limit(600)
        # Sensitive surfaces — tighter than the 60/min default.
        self.api_tokens = _limit(10)
        # Creating a household post. Reading its comments, reactions and
        # permalink, commenting and reacting use the 60/min default.
        self.feed_post = _limit(30)
        # The home page's corner bundle: refreshed (throttled, ≤ 1 per
        # 10 s per open page) on live frames, so it gets its own bucket
        # instead of sharing the 60/min ``api/me`` one with profile
        # writes. 120/min covers a few open tabs and devices.
        self.corner = _limit(120)
        # Bazaar reads: each listing card reads its listing (bids,
        # offers and saved flag ride along), so a feed of 20 listings
        # plus the Bazaar page 429'd under the 60/min default. Reads are
        # local and cheap: 300/min per person. Bids, offers, questions
        # and saves stay in the 60/min default ``api/bazaar`` bucket.
        # One bucket for the list and every read under it.
        self.bazaar_reads = _limit(300)
        # Changing who sees today's highlight: each change can send the
        # day's frames (≤ 30) to every household it adds, so at most 6
        # changes an hour per author — ≤ 6 × 30 envelopes per added
        # household an hour, one author's own action.
        self.highlight_audience = _limit(6, 3600)
        # Composer live link card — each call may make the household
        # fetch a page (the service adds its own per-member and
        # household fetch budget on top).
        self.link_preview = _limit(30)
        # Resolving a scanned / pasted GFS invite link: each call makes
        # the household ask that GFS once (an anonymous request).
        self.space_invite_link = _limit(10)
        # App messages (moves) get their own bucket (C#31): a game's
        # move is a store write plus a send, and every app call shared
        # the 60/min ``/api/apps`` default, so a quick game 429'd. Each
        # send is one envelope to one household (never a fan-out):
        # ≤ 300 a minute per person.
        # Messages at a group table (v_76) share this bucket;
        # the table's hub adds its own send budget (600 envelopes a
        # minute per table).
        self.app_messages = _limit(300)
        # An app's saved data (``store`` list / get / set / delete) gets
        # its own bucket too: a fast game saves around each move (a
        # Battleships shot, the board), so writes paired 1:1 with moves
        # hit the 60/min default. Sized like the moves it goes with: each
        # call touches one key of the caller's own data, at most
        # ``APP_KV_MAX_VALUE_BYTES`` (64 KiB) — ≤ 300 × 64 KiB ≈ 19 MiB a
        # minute per person at the worst, inside the 500-key quota, local
        # only (never federated).
        self.app_store = _limit(300)
        self.app_store_list = _limit(300)
        # Gallery uploads get their own bucket: picking a holiday's 80
        # photos sent 80 POSTs through the 60/min default, which the
        # album and item lists shared — 79 were refused and the album
        # read "empty". The SPA sends one file at a time, so a batch is
        # bounded by upload time anyway; each file is ≤ 100 MiB, checked
        # against the household storage quota, and stored here (a space
        # album's items federate per item to member households only).
        # Browsing (lists, album detail) gets a loose bucket of its own,
        # like Spaces, so a big upload never locks the gallery.
        self.gallery_upload = _limit(300)
        # One share copies up to 50 photos to a space's member
        # households (≈ 50 × 0.55 MB × households − 1): ten a minute
        # is plenty for a person and bounds what a script could send.
        self.gallery_share = _limit(10)
        self.gallery = _limit(600)
        # GPS pings: 10 a minute per PERSON is enforced by the view
        # (``routes/presence.py``) — Home Assistant posts the whole
        # household's with one token. This is only the ceiling for that
        # token: a household of 30 at the full rate.
        self.presence_location = _limit(300)
        # Start / signal a call.
        self.calls = _limit(10)
        # Connection management — per-peer reads (visible users,
        # transport detail), admin toggles (home sharing, GFS fallback)
        # and unpair. Opening one Manage panel spends two requests, so
        # the old 5/min handshake bucket 429'd after two opens and a
        # toggle.
        self.pairing_connections = _limit(30)
        # Cancelling pending pairings — an admin clearing a few stale
        # cards in a row; the same cadence as connection management.
        self.pairing_pending = _limit(30)
        # The read-only inboxes (auto-pair and relay requests), which the
        # Connections page refetches on WS events: one bucket of their
        # own, so neither they nor the handshakes starve the other.
        self.pairing_inboxes = _limit(30)
        # Pairing handshakes (initiate / accept / confirm / introduce,
        # auto-pair, inbox approve / decline). Admin-only and
        # authenticated; at 5/min an admin pairing a room of households
        # (a community event) 429'd mid-handshake from the third one.
        # One pairing spends 2–3 calls per side, so 30/min is ~10 a
        # minute; each pairing's federation cost is one handshake with
        # one peer, never a fan-out.
        self.pairing = _limit(30)
