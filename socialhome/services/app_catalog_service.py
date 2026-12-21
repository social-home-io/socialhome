"""Fetch + parse the remote app catalog published by ``socialhome-apps``.

The catalog is a JSON document ``{"apps": [<AppCatalogEntry>, ...]}``
served from a GitHub release asset. This service only *reads* it; install
(download + verify + unpack) lives in :class:`AppService`.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlsplit

import nbjson
from wirehawk import WirehawkError
from wirehawk.client import AsyncClient, HTTPStatusError, Limits

from ..domain.apps import (
    MAX_BUNDLE_DOWNLOAD_BYTES,
    MAX_CATALOG_BYTES,
    AppBundleTooLargeError,
    AppCatalogEntry,
    AppCatalogStatus,
    AppCatalogUnreachableError,
    AppDownloadError,
)
from ..http_client import new_client, total_timeout
from ..outbound_fetch import declared_length

log = logging.getLogger(__name__)

#: How long (seconds) a cached catalog result is considered fresh.
CATALOG_TTL_S: float = 24 * 60 * 60

#: After a failed fetch, how long (seconds) a non-forced read serves what
#: is held instead of trying the network again — so a page load while the
#: catalog host is down answers at once, not after a
#: :data:`RELEASE_TIMEOUT_S` wait each time. ``force`` always retries.
CATALOG_RETRY_S: float = 5 * 60

#: Largest response header block the catalog and bundle downloads read.
#: GitHub's release-download responses carry a Content-Security-Policy
#: header longer than 8 190 bytes (aiohttp's old per-field default; since
#: 2026-10-23 it failed every catalog fetch and bundle download). Still
#: bounded: headers past this are refused.
RELEASE_MAX_FIELD_SIZE: int = 64 * 1024


#: Whole-request timeout (seconds) for a catalog fetch or bundle download —
#: explicit, so Install / Update fail with a clear error instead of spinning
#: for the client's 5-minute default.
RELEASE_TIMEOUT_S: float = 60.0

#: Social Home's own app list (D6: "From Social Home"). A catalog URL
#: under this prefix is the project's; any other is an operator's choice
#: and the SPA names its host ("set by your server operator").
OFFICIAL_CATALOG_PREFIX: str = (
    "https://github.com/social-home-io/socialhome-apps/releases/"
)


def catalog_source_host(url: str) -> str | None:
    """``None`` when *url* is Social Home's own app list, else its host
    (``apps.example.org``) — what the SPA names as the source."""
    if url.startswith(OFFICIAL_CATALOG_PREFIX):
        return None
    return urlsplit(url).hostname or url


def _describe_fetch_error(exc: BaseException) -> str:
    """One short line for a failed catalog fetch: ``HTTP 504 Gateway
    Time-out`` for an HTTP status, else the exception's repr — never the
    full request/headers dump an ``HTTPStatusError`` repr carries."""
    if isinstance(exc, HTTPStatusError):
        status = exc.response.status_code
        return f"HTTP {status} {exc.response.reason_phrase}".rstrip()
    return repr(exc)


def release_session() -> AsyncClient:
    """A short-lived session for the app catalog and bundle downloads, with
    room for the release host's long response headers
    (:data:`RELEASE_MAX_FIELD_SIZE`) and a :data:`RELEASE_TIMEOUT_S` cap."""
    return new_client(
        limits=Limits(max_header_size=RELEASE_MAX_FIELD_SIZE),
        timeout=total_timeout(RELEASE_TIMEOUT_S),
    )


async def download_bundle(url: str) -> bytes:
    """GET an app bundle from the operator-configured catalog's *url*.

    Bounded: a declared ``Content-Length`` past
    :data:`~socialhome.domain.apps.MAX_BUNDLE_DOWNLOAD_BYTES` is refused
    before reading, and the body is streamed and abandoned the moment it
    passes the cap (a chunked answer declares nothing), so a hostile or
    broken host can't exhaust memory. The session's
    :data:`RELEASE_TIMEOUT_S` bounds the time.

    Redirects are followed: release assets redirect to the CDN.

    Raises :class:`AppBundleTooLargeError` past the cap and
    :class:`AppDownloadError` on a timeout, network or HTTP error.
    """
    cap = MAX_BUNDLE_DOWNLOAD_BYTES
    try:
        async with (
            release_session() as session,
            session.stream("GET", url) as resp,
        ):
            resp.raise_for_status()
            declared = declared_length(resp)
            if declared is not None and declared > cap:
                raise AppBundleTooLargeError(
                    f"The app bundle is larger than {cap // (1024 * 1024)} MiB."
                )
            buf = bytearray()
            async for chunk in resp.iter_bytes():
                buf += chunk
                if len(buf) > cap:
                    raise AppBundleTooLargeError(
                        f"The app bundle is larger than {cap // (1024 * 1024)} MiB."
                    )
            return bytes(buf)
    except (WirehawkError, TimeoutError) as exc:
        log.warning("app bundle download from %s failed: %r", url, exc)
        raise AppDownloadError() from exc


class AppCatalogService:
    """Fetch and parse the remote app catalog.

    Results are cached in memory for :data:`CATALOG_TTL_S` seconds.
    Pass ``force=True`` to :meth:`fetch_catalog` to bypass the cache.

    The last good answer is kept: when the catalog can't be reached (a
    network or HTTP error, a timeout, a body that isn't a catalog), the
    held entries are served and :attr:`status` says so (``stale``, with
    the time the catalog last answered), never an error. Only with nothing
    held yet does a failure raise :class:`AppCatalogUnreachableError`.
    """

    __slots__ = (
        "_cache",
        "_cache_ts",
        "_catalog_url",
        "_checked_at",
        "_failed_ts",
        "_session_factory",
    )

    def __init__(
        self,
        *,
        session_factory: Callable[[], Any],
        catalog_url: str,
    ) -> None:
        """Initialize the service.

        Args:
            session_factory: A callable that returns an AsyncClient.
            catalog_url: The URL of the catalog.json to fetch.
        """
        self._session_factory = session_factory
        self._catalog_url = catalog_url
        self._cache: list[AppCatalogEntry] | None = None
        self._cache_ts: float | None = None
        #: Wall-clock UTC time the catalog last answered.
        self._checked_at: str | None = None
        #: ``time.monotonic()`` of the latest failed fetch, cleared by a
        #: good one — set means "stale".
        self._failed_ts: float | None = None

    @property
    def source_host(self) -> str | None:
        """Where the catalog comes from: ``None`` for Social Home's own
        app list, else the host (:func:`catalog_source_host`)."""
        return catalog_source_host(self._catalog_url)

    @property
    def last_fetched_monotonic(self) -> float | None:
        """Return the ``time.monotonic()`` timestamp of the last fetch, or ``None``."""
        return self._cache_ts

    @property
    def status(self) -> AppCatalogStatus:
        """When the catalog last answered and whether the latest try failed."""
        return AppCatalogStatus(
            checked_at=self._checked_at, stale=self._failed_ts is not None
        )

    def cached_entry(self, app_id: str) -> AppCatalogEntry | None:
        """*app_id*'s entry in the copy already held (``None`` before the
        first answer, or when it isn't listed) — never a fetch: a
        notification names an app in the reader's language from it."""
        return next((e for e in self._cache or () if e.app_id == app_id), None)

    async def fetch_catalog(self, *, force: bool = False) -> list[AppCatalogEntry]:
        """GET the catalog and parse it.

        Malformed entries are skipped (logged at WARNING) so one bad entry
        can't break Browse.

        The result is cached for :data:`CATALOG_TTL_S` seconds.  Pass
        ``force=True`` to bypass the cache and re-fetch unconditionally.
        When the fetch fails, the last good answer is served (``stale``);
        for :data:`CATALOG_RETRY_S` after a failure a non-forced read
        doesn't try the network again.

        Args:
            force: If ``True``, ignore the in-memory cache and re-fetch.

        Returns:
            List of valid AppCatalogEntry objects.

        Raises:
            AppCatalogUnreachableError: The fetch failed and no earlier
                answer is held.
        """
        now = time.monotonic()
        if not force:
            if (
                self._cache is not None
                and self._cache_ts is not None
                and (now - self._cache_ts) < CATALOG_TTL_S
            ):
                return self._cache
            if (
                self._failed_ts is not None
                and (now - self._failed_ts) < CATALOG_RETRY_S
            ):
                if self._cache is not None:
                    return self._cache
                raise AppCatalogUnreachableError()

        try:
            async with (
                self._session_factory() as session,
                session.stream("GET", self._catalog_url) as resp,
            ):
                resp.raise_for_status()
                # Bounded (r2-proposal §7): a declared length past the cap
                # is refused before reading; the body is streamed and
                # abandoned the moment it passes the cap (a chunked answer
                # declares nothing), as for a bundle download.
                declared = declared_length(resp)
                if declared is not None and declared > MAX_CATALOG_BYTES:
                    raise ValueError(f"catalog is {declared} bytes")
                raw = bytearray()
                async for chunk in resp.iter_bytes():
                    raw += chunk
                    if len(raw) > MAX_CATALOG_BYTES:
                        raise ValueError(f"catalog is over {MAX_CATALOG_BYTES} bytes")
            doc = nbjson.loads(raw)
            if not isinstance(doc, dict):
                raise TypeError("catalog is not a JSON object")
        except (WirehawkError, TimeoutError, ValueError, TypeError) as exc:
            # nbjson.JSONDecodeError is a ValueError.
            self._failed_ts = time.monotonic()
            log.warning(
                "app catalog %s unreachable (%s); %s",
                self._catalog_url,
                _describe_fetch_error(exc),
                "serving the copy from " + self._checked_at
                if self._cache is not None and self._checked_at
                else "nothing held to serve",
            )
            if self._cache is not None:
                return self._cache
            raise AppCatalogUnreachableError() from exc

        out: list[AppCatalogEntry] = []
        for item in doc.get("apps", []):
            try:
                out.append(AppCatalogEntry.from_dict(item))
            except (ValueError, TypeError) as exc:
                log.warning("skipping malformed catalog entry %r: %s", item, exc)

        self._cache = out
        self._cache_ts = time.monotonic()
        self._checked_at = datetime.now(UTC).isoformat()
        self._failed_ts = None
        return out
