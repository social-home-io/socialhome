"""Typed ``app`` / ``request`` keys shared by the dashboard app and views."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from datetime import datetime
from typing import Protocol

from wirehawk import web

from ..domain.household_dashboard import (
    DashboardDisplay,
    DashboardPhoto,
    HomeSnapshot,
    PersonSnapshot,
)
from ..domain.theme import HouseholdTheme
from ..services.dashboard_display_service import DashboardDisplayService
from ..services.dashboard_settings_service import DashboardSettingsService
from ..services.map_tile_service import Tile
from .auth import DashboardAuth, SessionClaims
from .avatars import AvatarImages
from .emoji import EmojiImages
from .map_png import MapPictures
from .photo_png import PhotoPictures
from .render import DashboardRenderer

__all__ = [
    "AUTH_KEY",
    "AVATARS_KEY",
    "CLAIMS_KEY",
    "DISPLAYS_KEY",
    "DISPLAY_KEY",
    "EMOJI_KEY",
    "HOUSEHOLD_NAME_KEY",
    "HOUSEHOLD_THEME_KEY",
    "HOUSEHOLD_TZ_KEY",
    "MAP_PICTURES_KEY",
    "PHOTOS_KEY",
    "PHOTO_PICTURES_KEY",
    "RENDERER_KEY",
    "SETTINGS_KEY",
    "SNAPSHOTS_KEY",
    "TILES_KEY",
    "UNLOCKED",
    "DashboardPhotos",
    "DashboardSnapshots",
    "DashboardTiles",
    "HouseholdNameFn",
    "HouseholdThemeFn",
    "HouseholdTzFn",
]

#: Returns the household's display name (``HouseholdPreferences``).
HouseholdNameFn = Callable[[], Awaitable[str]]
#: Returns the household's IANA time zone (``HouseholdPreferences.tz``).
HouseholdTzFn = Callable[[], Awaitable[str]]
#: Returns the household theme (``ThemeService.get_household_theme``).
HouseholdThemeFn = Callable[[], Awaitable[HouseholdTheme]]


class DashboardSnapshots(Protocol):
    """The read model the pages render — and its one write, a "Got it" on a
    mention
    (:class:`~socialhome.services.household_dashboard_service.HouseholdDashboardService`)."""

    async def home(self, *, now: datetime | None = None) -> HomeSnapshot: ...

    async def person(
        self, user_id: str, *, now: datetime | None = None
    ) -> PersonSnapshot | None: ...

    async def avatar(self, user_id: str) -> tuple[bytes, str] | None: ...

    async def acknowledge(
        self,
        message_id: str,
        *,
        person_id: str | None = None,
        now: datetime | None = None,
    ) -> bool: ...


class DashboardPhotos(Protocol):
    """The photo screensaver's read model
    (:class:`~socialhome.services.dashboard_photo_frame_service.DashboardPhotoFrameService`)."""

    async def photos(
        self, day: str, *, album_names: dict[str, str] | None = None
    ) -> tuple[DashboardPhoto, ...]: ...

    async def photo(self, item_id: str) -> DashboardPhoto | None: ...

    async def read(self, photo: DashboardPhoto) -> bytes | None: ...


class DashboardTiles(Protocol):
    """Map tiles for Home's Map tab — the main app's shared tile proxy
    (:class:`~socialhome.services.map_tile_service.MapTileService`): one
    upstream template, one LRU, one polite ``User-Agent``."""

    async def fetch(self, z: int, x: int, y: int) -> Tile: ...

    @property
    def source_tag(self) -> str:
        """Names the upstream (never the template — it may carry a key)."""
        ...


AUTH_KEY: web.AppKey[DashboardAuth] = web.AppKey("dashboard_auth")
SETTINGS_KEY: web.AppKey[DashboardSettingsService] = web.AppKey("dashboard_settings")
RENDERER_KEY: web.AppKey[DashboardRenderer] = web.AppKey("dashboard_renderer")
HOUSEHOLD_NAME_KEY: web.AppKey[HouseholdNameFn] = web.AppKey("dashboard_household_name")
HOUSEHOLD_TZ_KEY: web.AppKey[HouseholdTzFn] = web.AppKey("dashboard_household_tz")
HOUSEHOLD_THEME_KEY: web.AppKey[HouseholdThemeFn] = web.AppKey(
    "dashboard_household_theme"
)
SNAPSHOTS_KEY: web.AppKey[DashboardSnapshots] = web.AppKey("dashboard_snapshots")
#: The tile source; absent (``/tiles/…`` is 404) when none is wired.
TILES_KEY: web.AppKey[DashboardTiles] = web.AppKey("dashboard_tiles")
#: The verified session of the current request (set by the server
#: from its cookie, :data:`~.app.SESSION_AUTH`).
CLAIMS_KEY: web.RequestKey[SessionClaims] = web.RequestKey("dashboard_claims")
#: Wall-panel pairing and device tokens (``/api/display/v1/…``).
DISPLAYS_KEY: web.AppKey[DashboardDisplayService] = web.AppKey("dashboard_displays")
#: The paired panel of the current ``/api/display/v1/`` request (set by
#: the server from its bearer token, :data:`~.display_api.PANEL_AUTH`).
DISPLAY_KEY: web.RequestKey[DashboardDisplay] = web.RequestKey("dashboard_display")
#: The permission of every route a privacy-locked tablet or panel must not
#: reach: whatever shows or changes something of the household.
UNLOCKED = "dashboard:unlocked"
#: Transcoded avatars for wall panels (``/api/display/v1/avatar/…``).
AVATARS_KEY: web.AppKey[AvatarImages] = web.AppKey("dashboard_display_avatars")
#: The bundled emoji, as PNGs for wall panels (``/api/display/v1/emoji/…``).
EMOJI_KEY: web.AppKey[EmojiImages] = web.AppKey("dashboard_display_emoji")
#: The wall-panel map pictures (``/api/display/v1/map.png``); absent when
#: no tile source is wired.
MAP_PICTURES_KEY: web.AppKey[MapPictures] = web.AppKey("dashboard_display_map")
#: The photo screensaver's photos; absent (the screensaver never shows)
#: when no gallery is wired.
PHOTOS_KEY: web.AppKey[DashboardPhotos] = web.AppKey("dashboard_photos")
#: Panel-sized screensaver PNGs (``/api/display/v1/photo/{id}.png``).
PHOTO_PICTURES_KEY: web.AppKey[PhotoPictures] = web.AppKey("dashboard_display_photos")
