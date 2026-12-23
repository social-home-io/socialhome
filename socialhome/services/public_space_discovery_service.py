"""Public-space discovery — poll of the household's GFS directories.

Each active GFS connection maintains a directory of public spaces that
have opted-in to discovery. This service polls every active connection
and mirrors the results into ``public_space_cache`` so the client can
browse without touching any GFS on every page load.

It polls once at startup, then hourly — and at once whenever a GFS
connection is added or removed (:meth:`on_connections_changed`, wired to
:class:`GfsConnectionService`'s connected / removed hooks), so a new
GFS's spaces show without a restart and a removed one's go with it.

A tick in which every active connection's directory answered is a full
snapshot: rows it didn't list are dropped. A tick in which one didn't
answer keeps the rows for :data:`DEFAULT_CACHE_TTL_HOURS` (fail-soft).

The poll is best-effort: errors are logged and the next tick retries.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import replace
from datetime import UTC, datetime, timedelta

from wirehawk import WirehawkError
from wirehawk.client import AsyncClient

from ..domain.federation import GfsConnection
from ..domain.space import (
    normalize_category,
    normalize_join_mode,
    normalize_min_age,
)
from ..domain.space_listing_counts import parse_listing_count
from ..domain.space_place import parse_place_pin_wire
from ..federation.join_contact_pin import candidate_from_listing, merge_pin
from ..http_client import total_timeout
from ..repositories.gfs_connection_repo import AbstractGfsConnectionRepo
from ..repositories.public_space_repo import (
    AbstractPublicSpaceRepo,
    PublicSpaceListing,
)
from .gfs_http import (
    MAX_GFS_DIRECTORY_BODY_BYTES,
    MAX_GFS_DIRECTORY_ITEMS,
    read_json_capped,
)

log = logging.getLogger(__name__)


#: Default poll interval — once an hour is plenty for discovery; we
#: don't need real-time accuracy for browse listings.
DEFAULT_POLL_INTERVAL_SECONDS: float = 3600

#: Cache TTL for stale public_space_cache rows. Anything older is
#: purged on the next poll so a removed public space disappears.
DEFAULT_CACHE_TTL_HOURS: int = 24


class PublicSpaceDiscoveryService:
    """Background poller for public-space discovery.

    Parameters
    ----------
    repo:
        Persistence target for cached listings.
    gfs_connection_repo:
        Repository for active GFS connections. The service polls each
        active connection on every tick.
    poll_interval_seconds:
        How often to poll. Default 1 hour.
    cache_ttl_hours:
        Discard cache entries older than this on each poll.
    http_client:
        Optional AsyncClient-like for tests. In production the
        shared app session is provided after construction via
        :meth:`attach_session`.
    """

    __slots__ = (
        "_cache_ttl",
        "_gfs_connection_repo",
        "_http_client",
        "_listed_on",
        "_poll_interval",
        "_refresh_event",
        "_repo",
        "_stop",
        "_task",
    )

    def __init__(
        self,
        repo: AbstractPublicSpaceRepo,
        *,
        gfs_connection_repo: AbstractGfsConnectionRepo | None = None,
        poll_interval_seconds: float = DEFAULT_POLL_INTERVAL_SECONDS,
        cache_ttl_hours: int = DEFAULT_CACHE_TTL_HOURS,
        http_client: AsyncClient | None = None,
    ) -> None:
        self._repo = repo
        self._gfs_connection_repo = gfs_connection_repo
        self._poll_interval = poll_interval_seconds
        self._cache_ttl = cache_ttl_hours
        self._http_client: AsyncClient | None = http_client
        self._task: asyncio.Task | None = None
        self._stop = asyncio.Event()
        self._refresh_event: asyncio.Event | None = None
        #: v_97 — GFS connection id → the space ids its directory listed at
        #: its last answer; ``None`` until the first poll. In memory: the
        #: poll at start fills it again (:meth:`listed_on`).
        self._listed_on: dict[str, frozenset[str]] | None = None

    def attach_session(self, session: AsyncClient) -> None:
        """Provide the shared HTTP client after construction."""
        if self._http_client is None:
            self._http_client = session

    @property
    def is_active(self) -> bool:
        """Whether the service has a GFS connection repo to poll against."""
        return self._gfs_connection_repo is not None

    # ─── Lifecycle ────────────────────────────────────────────────────────

    async def start(self) -> None:
        if self._gfs_connection_repo is None:
            return
        if self._task is not None and not self._task.done():
            return
        self._stop.clear()
        self._refresh_event = asyncio.Event()
        loop = asyncio.get_running_loop()
        self._task = loop.create_task(
            self._poll_loop(),
            name="PublicSpaceDiscoveryPoller",
        )

    async def stop(self) -> None:
        self._stop.set()
        if self._refresh_event is not None:
            # Unblock any pending wait inside the poll loop so it can exit.
            self._refresh_event.set()
        if self._task is not None:
            try:
                await asyncio.wait_for(self._task, timeout=5.0)
            except TimeoutError, asyncio.CancelledError:
                self._task.cancel()
            self._task = None

    async def refresh_now(self) -> None:
        """Trigger an out-of-cycle refresh. The next tick of the poll
        loop runs immediately instead of waiting for the scheduled
        interval. If the service isn't running (no GFS paired) this
        is a no-op.
        """
        if self._refresh_event is not None:
            self._refresh_event.set()

    async def on_connections_changed(self, conn: GfsConnection) -> None:
        """A GFS connection became active or was removed: refresh now, so
        Discover gains or loses its spaces without waiting for the hourly
        tick (or a restart). Only wakes the loop — never blocks the
        connect / disconnect request on a directory download.

        Until that poll answers, which GFS lists what is not known: a
        just-connected GFS may list a space no other did."""
        self._listed_on = None
        await self.refresh_now()

    def listed_on(self, space_id: str) -> frozenset[str] | None:
        """v_97 — the ids of our active GFS connections whose directory
        lists ``space_id`` (as of their last answer): the GFSs a join of
        that GFS space needs a ``channel_ring`` connection to
        (:meth:`SpaceService.gfs_join_readiness`). ``None`` before the first
        poll since the start — not known yet."""
        if self._listed_on is None:
            return None
        return frozenset(g for g, ids in self._listed_on.items() if space_id in ids)

    # ─── Public single-tick API (also drivable from tests) ───────────────

    async def poll_once(self) -> int:
        """Run one poll cycle. Returns total count of cached listings."""
        if self._gfs_connection_repo is None:
            return 0

        tick_started = datetime.now(UTC).isoformat()
        active_connections = await self._gfs_connection_repo.list_active()

        total = 0
        complete = True
        #: space id → the counts a directory declared for it this tick: a
        #: space several GFSs list keeps a number even when a later one (an
        #: older server) declares none — the row must not flap with the
        #: connection order.
        declared: dict[str, tuple[int | None, int | None]] = {}
        previous = self._listed_on or {}
        listed_on: dict[str, frozenset[str]] = {}
        unknown = False
        for conn in active_connections:
            listings = await self._fetch_directory(conn.inbox_url)
            if listings is None:
                complete = False
                # Silent this tick: it keeps what it listed (its rows stay).
                # Never heard from: unknown, not "lists nothing".
                if conn.id in previous:
                    listed_on[conn.id] = previous[conn.id]
                else:
                    unknown = True
                continue
            listed: set[str] = set()
            for listing in listings:
                if await self._repo.is_instance_blocked(listing.instance_id):
                    continue
                listed.add(listing.space_id)
                # v_84 — the host's join contact is pinned on first sight and
                # refused when a listing later shows another authority key
                # (``federation/join_contact_pin.py``).
                held = await self._repo.get_pin(listing.space_id)
                pin = merge_pin(held, listing.join_contact, space_id=listing.space_id)
                if pin is not None and pin != held:
                    await self._repo.set_pin(listing.space_id, pin)
                counts = (listing.member_count, listing.follower_count)
                if counts == (None, None):
                    counts = declared.get(listing.space_id, counts)
                else:
                    declared[listing.space_id] = counts
                # Stamped with the tick's start: exactly the snapshot cutoff
                # below (kept), whatever the wall clock does meanwhile.
                await self._repo.upsert(
                    replace(
                        listing,
                        join_contact=None,
                        cached_at=tick_started,
                        member_count=counts[0],
                        follower_count=counts[1],
                    )
                )
            listed_on[conn.id] = frozenset(listed)
            total += len(listings)

        # An active GFS whose directory we never read: what lists a space is
        # not known (any ``channel_ring`` connection counts meanwhile).
        self._listed_on = None if unknown else listed_on

        # Every directory answered (or there is no GFS left): this tick is the
        # whole picture, so a row it didn't write — a space a GFS dropped, or
        # one of a GFS no longer connected — goes now. Otherwise only rows
        # past the TTL go: a GFS that is briefly down keeps its spaces listed.
        if complete:
            cutoff = tick_started
        else:
            cutoff = (datetime.now(UTC) - timedelta(hours=self._cache_ttl)).isoformat()
        purged = await self._repo.purge_older_than(cutoff)
        if purged:
            log.debug("public_space_discovery: purged %d stale rows", purged)

        return total

    # ─── Internals ────────────────────────────────────────────────────────

    async def _poll_loop(self) -> None:
        while not self._stop.is_set():
            try:
                await self.poll_once()
            except Exception:
                log.exception("public_space_discovery: poll tick failed")
            if self._stop.is_set():
                return
            try:
                if self._refresh_event is not None:
                    try:
                        await asyncio.wait_for(
                            self._refresh_event.wait(),
                            timeout=self._poll_interval,
                        )
                    except TimeoutError:
                        pass
                    finally:
                        self._refresh_event.clear()
                else:
                    await asyncio.wait_for(
                        self._stop.wait(),
                        timeout=self._poll_interval,
                    )
            except TimeoutError:
                continue
            except asyncio.CancelledError:
                return

    async def _fetch_directory(self, gfs_url: str) -> list[PublicSpaceListing] | None:
        """The directory *gfs_url* serves, or ``None`` when it didn't answer
        with one (no session, network error, non-200, unreadable body) — so
        the tick knows it isn't a full snapshot."""
        client = self._http_client
        if client is None:
            log.debug(
                "public_space_discovery: no shared HTTP session wired — skipping %s",
                gfs_url,
            )
            return None
        # The GFS serves its public directory at ``/gfs/spaces``
        # (``global_server/routes/__init__.py``). ``/api/public_spaces`` is
        # *this household's own* API route — polling it 404'd forever.
        url = f"{gfs_url.rstrip('/')}/gfs/spaces"
        try:
            async with client.stream(
                "GET",
                url,
                follow_redirects=False,
                timeout=total_timeout(15),
            ) as resp:
                if resp.status_code != 200:
                    # INFO, not DEBUG: a directory that never answers means
                    # the Global tab stays permanently empty — that must be
                    # diagnosable from default logs.
                    log.info(
                        "public_space_discovery: GFS directory %s returned HTTP %d",
                        url,
                        resp.status_code,
                    )
                    return None
                # Bounded read: a paired GFS is still remote input, and
                # a buffered read holds up to 256 MiB — an unbounded body would
                # let a hostile directory OOM the household. Over the cap
                # reads as a failed poll (fail-soft: next tick retries).
                body = await read_json_capped(
                    resp,
                    url=url,
                    limit=MAX_GFS_DIRECTORY_BODY_BYTES,
                )
                if body is None:
                    return None
        except (WirehawkError, TimeoutError) as exc:
            # Fail-soft: a down or slow GFS is expected now and then. One
            # line naming the URL, no traceback; the next tick retries.
            log.info(
                "public_space_discovery: fetch failed for %s: %r",
                url,
                exc,
            )
            return None
        except Exception as exc:
            # Anything else is a bug: still fail-soft, but keep the
            # traceback visible.
            log.info(
                "public_space_discovery: fetch failed for %s: %s",
                url,
                exc,
                exc_info=True,
            )
            return None

        items = body.get("spaces") if isinstance(body, dict) else body
        if not isinstance(items, list):
            return None
        if len(items) > MAX_GFS_DIRECTORY_ITEMS:
            # Independent of the byte cap: a body well under the size limit
            # can still carry an enormous number of minimal rows, each of
            # which would become a ``public_space_cache`` write. Import the
            # first N and say so — truncating beats both OOM and a poll tick
            # that never finishes.
            log.warning(
                "public_space_discovery: %s returned %d listings — importing"
                " the first %d",
                url,
                len(items),
                MAX_GFS_DIRECTORY_ITEMS,
            )
            items = items[:MAX_GFS_DIRECTORY_ITEMS]
        out: list[PublicSpaceListing] = []
        for item in items:
            if not isinstance(item, dict):
                continue
            # A global space's optional place pin (the owner's choice, for
            # sorting by distance in the viewer's browser), re-validated to
            # 4 dp; a malformed one lists the space unpinned.
            pin = parse_place_pin_wire(item.get("place"))
            try:
                out.append(
                    PublicSpaceListing(
                        space_id=str(item["space_id"]),
                        instance_id=str(
                            item.get("instance_id") or item.get("owning_instance", ""),
                        ),
                        name=str(item.get("name", "")),
                        description=item.get("description"),
                        # The GFS directory carries no emoji and no area (a
                        # public local community is never on a GFS); on a
                        # global row ``radius_km`` is the owner's radius
                        # HINT beside the pin — never enforced anywhere.
                        emoji=None,
                        lat=pin.lat if pin is not None else None,
                        lon=pin.lon if pin is not None else None,
                        radius_km=pin.radius_km if pin is not None else None,
                        # The counts the host declared in its signed
                        # listing (re-validated). Never the GFS's own
                        # ``subscriber_count`` — its relay seats, not the
                        # space's members. Absent (an older host or GFS) ⇒
                        # no number, never 0. A space that takes no
                        # followers has no follower count, whatever the
                        # row says (a stale or older one): members only.
                        member_count=parse_listing_count(item.get("member_count")),
                        follower_count=(
                            parse_listing_count(item.get("follower_count"))
                            if item.get("allow_subscribers") is True
                            else None
                        ),
                        # Clamped: the GFS's ``min_age`` is an unconstrained
                        # int, and the ``public_space_cache`` CHECK would
                        # raise on e.g. 15 — aborting the whole poll tick.
                        min_age=normalize_min_age(item.get("min_age")),
                        category=normalize_category(item.get("category")),
                        # The host's MEMBERSHIP gate. Normalised, so an older
                        # GFS (which sends no join mode) or a hostile value
                        # fails closed to ``invite_only``.
                        join_mode=normalize_join_mode(item.get("join_mode")),
                        # …and the separate READABILITY opt-in. Strict
                        # ``is True``: absent (an older GFS), false, or any
                        # non-boolean a hostile directory made up ⇒ not
                        # publicly readable, so the SPA never offers a
                        # Subscribe button for a space nobody may read.
                        allow_subscribers=item.get("allow_subscribers") is True,
                        # Unmerged: ``poll_once`` folds it into the pin.
                        join_contact=candidate_from_listing(
                            item, gfs_url=gfs_url.rstrip("/")
                        ),
                    )
                )
            except KeyError, TypeError, ValueError:
                continue
        return out
