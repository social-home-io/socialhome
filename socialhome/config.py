"""Runtime configuration (§5.2).

:class:`Config` is loaded with layered precedence:

1. **Environment variables** (``SH_*``) — highest priority.
2. **TOML file** at ``$SH_CONFIG`` or
   ``~/.config/socialhome/socialhome.toml``.
3. **Dataclass defaults** — lowest priority.

The configuration object is frozen — the application never mutates it
at runtime.

Platform-specific sections (``[homeassistant]``, ``[standalone]``) are
passed through untouched in :attr:`Config.platform_options` so each
adapter can read its own settings without polluting the top-level config
namespace.
"""

from __future__ import annotations

import logging
import os
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from types import MappingProxyType
from typing import Any

from .db.database import DEFAULT_WRITE_BATCH_WINDOW_MS

log = logging.getLogger(__name__)


_VALID_MODES: frozenset[str] = frozenset({"standalone", "ha", "haos"})


def _resolve_mode(raw: str) -> str:
    """Validate ``SH_MODE`` and warn on legacy combinations.

    * ``haos`` requires ``SUPERVISOR_TOKEN`` in the environment — without
      it the Supervisor proxy isn't reachable, so the adapter would
      crash on the first HA call. We raise instead of silently falling
      back so misconfigured deployments fail loudly at startup.
    * ``ha`` + ``SUPERVISOR_TOKEN`` is the legacy combo (pre-platform-v2
      add-ons set ``SH_MODE=ha`` and relied on the supervisor branch
      inside the HA adapter). Now ``haos`` is its own adapter; warn the
      operator so they switch to ``SH_MODE=haos`` before the back-compat
      shim is removed.
    """
    if raw not in _VALID_MODES:
        raise ValueError(
            f"SH_MODE must be one of {sorted(_VALID_MODES)} (got {raw!r})",
        )
    has_supervisor = bool(os.environ.get("SUPERVISOR_TOKEN"))
    if raw == "haos" and not has_supervisor:
        raise ValueError(
            "SH_MODE=haos requires SUPERVISOR_TOKEN in the environment "
            "(injected by the Home Assistant Supervisor); did you mean "
            "SH_MODE=ha?",
        )
    if raw == "ha" and has_supervisor:
        log.warning(
            "SH_MODE=ha but SUPERVISOR_TOKEN is set — did you mean "
            "SH_MODE=haos? The Supervisor proxy will be ignored under "
            "the ha adapter.",
        )
    return raw


# ── XDG-compliant default paths ──────────────────────────────────────────

_XDG_DATA_HOME = os.environ.get(
    "XDG_DATA_HOME",
    os.path.expanduser("~/.local/share"),
)
_XDG_CONFIG_HOME = os.environ.get(
    "XDG_CONFIG_HOME",
    os.path.expanduser("~/.config"),
)

DEFAULT_DATA_DIR = f"{_XDG_DATA_HOME}/socialhome"
DEFAULT_CONFIG_DIR = f"{_XDG_CONFIG_HOME}/socialhome"
DEFAULT_DB_FILENAME = "socialhome.db"
DEFAULT_MEDIA_DIR = "media"
DEFAULT_TOML_FILE = f"{DEFAULT_CONFIG_DIR}/socialhome.toml"

# TOML sections whose keys belong to Config (flattened with optional prefix).
# Anything NOT listed here is treated as a platform section and passed
# through via Config.platform_options.
#: ``[federation] direct_upload_bytes_per_s`` by default: a real uplink.
DEFAULT_DIRECT_UPLOAD_BYTES_PER_S: int = 6 * 1024 * 1024
#: Its floor: below it a newcomer's catch-up would take hours again.
MIN_DIRECT_UPLOAD_BYTES_PER_S: int = 1024 * 1024

_PREFIXED_SECTIONS: dict[str, str] = {
    "webrtc": "webrtc_",
    "gfs": "gfs_",
    "highlights": "highlights_",
}
_CORE_SECTIONS: frozenset[str] = frozenset(
    {
        "server",
        "storage",
        "federation",
        "webrtc",
        "gfs",
        "highlights",
    }
)


#: The project's GFS — the shipped ``[gfs] default_url``.
PROJECT_GFS_URL = "https://gfs.social-home.io"

#: Where the project publishes the pinned public-highlight viewer (GitHub
#: Pages of the ``social-home-io/viewer`` repo, which rebuilds it from each
#: release) — the shipped
#: ``[highlights] public_viewer_base_url``.
PROJECT_PINNED_VIEWER_URL = "https://viewer.social-home.io"

#: The project GFS's identity, pinned before an open sign-up while the
#: household uses the shipped :data:`PROJECT_GFS_URL`. The PUBLIC KEY is the
#: pin (owner-confirmed, 2026-10-04): it changes only with an app update or
#: an operator override. The instance id is not pinned — on the project GFS
#: it is a label (``gfs-2``), not derived from the key. Empty means no pin.
PROJECT_GFS_INSTANCE_ID = ""
PROJECT_GFS_PUBLIC_KEY = (
    "33cf798c8c8a7ae04d06a5978242b189c421fb66b2faf61749154070aa12ab0e"
)


@dataclass(slots=True, frozen=True)
class Config:
    """Top-level runtime configuration."""

    # Storage paths
    data_dir: str = DEFAULT_DATA_DIR
    db_path: str = f"{DEFAULT_DATA_DIR}/{DEFAULT_DB_FILENAME}"
    media_path: str = f"{DEFAULT_DATA_DIR}/{DEFAULT_MEDIA_DIR}"
    # Dedicated directory for app bundles — separate from user media so
    # backups, quotas, and filesystem permissions can be scoped per concern.
    # Default: ``<data_dir>/apps``.  Override with ``SH_APPS_PATH`` or
    # ``apps_path`` in the TOML (same shape as ``media_path``).
    apps_path: str = f"{DEFAULT_DATA_DIR}/apps"

    # Display / identification
    instance_name: str = "My Home"

    # Server
    listen_host: str = "0.0.0.0"
    listen_port: int = 8099
    log_level: str = "INFO"

    # Write coalescing for the SQLite executor. The window is a floor on the
    # latency of every write that arrives alone (see
    # ``DEFAULT_WRITE_BATCH_WINDOW_MS``), so keep it to a few ms.
    db_write_batch_max: int = 50
    db_write_batch_timeout_ms: int = DEFAULT_WRITE_BATCH_WINDOW_MS

    # Storage quota — household-wide cap on file_meta byte total.
    # 0 disables the cap. Default matches spec §5.2
    # ``media_storage_max_gb: 5.0``.
    max_storage_bytes: int = 5 * 1024 * 1024 * 1024  # 5 GB

    # Storage for one GFS space's synced files (owner 2026-11-28): what a
    # household keeps without anyone opening it. 0 = only what it opens.
    space_sync_max_bytes: int = 2 * 1024 * 1024 * 1024  # 2 GB per space

    # CORS allowlist (§25.7). Empty tuple = deny every cross-origin
    # request. Set to ("https://example.com",) to allow that origin.
    cors_allowed_origins: tuple[str, ...] = ()

    # Deployment mode (affects PlatformAdapter selection)
    mode: str = "standalone"  # "standalone" | "ha" | "haos"

    # Standalone first-boot admin seed (mirrors [standalone] TOML section).
    # ``admin_password`` set → the admin is seeded headless on boot and the
    # setup wizard is skipped; empty → the ``/setup`` wizard collects it.
    admin_username: str = "admin"
    admin_password: str = ""

    # Home Assistant credentials (HA mode). The ``haos`` mode talks to HA via
    # the Supervisor proxy and does not consume these — it uses the
    # ``SUPERVISOR_TOKEN`` environment variable instead, which the Supervisor
    # injects at runtime.
    ha_url: str = "http://homeassistant.local:8123"
    ha_token: str = ""

    # WebRTC TURN / STUN config (§24.12, §26). Empty values disable TURN.
    webrtc_stun_url: str = "stun:stun.l.google.com:19302"
    webrtc_turn_url: str | None = None
    webrtc_turn_user: str | None = None
    webrtc_turn_cred: str | None = None
    webrtc_turn_secret: str = ""
    webrtc_turn_ttl_seconds: int = 3600

    #: Federation signature suite. ``"ed25519"`` (default) keeps the
    #: classical wire format; ``"ed25519+mldsa65"`` enables hybrid
    #: post-quantum signatures and requires the ``pq`` optional extra
    #: (``liboqs-python``) at runtime. See ``docs/crypto.md``.
    federation_sig_suite: str = "ed25519"

    #: Maximum hop budget for federation-mesh route discovery
    #: (:data:`FederationEventType.SPACE_FIND_ROUTE`). A probe is
    #: forwarded to each confirmed peer until ``len(hops_traversed)
    #: == max_route_hops``, at which point each receiving peer
    #: silently drops the probe rather than fan it out further.
    #: Default ``3`` matches the typical "friend-of-a-friend"
    #: federation graph (A — B — C — D); raising it allows deeper
    #: reachability at the cost of more discovery traffic.
    max_route_hops: int = 3

    #: ``[federation] webrtc`` (owner 2026-11-28): direct WebRTC links to
    #: other households. ``false`` for a network that blocks WebRTC — every
    #: envelope and file then goes over the other household's web address
    #: or the GFS relay / mesh route (``docs/protocol/media.md``).
    federation_webrtc: bool = True

    #: ``[federation] direct_upload_bytes_per_s`` (owner 2026-11-28): what
    #: this household ships to other households on request (a file or piece
    #: asked for directly, a catch-up's old files), in bytes per second —
    #: size it to the uplink. Never below :data:`MIN_DIRECT_UPLOAD_BYTES_PER_S`.
    direct_upload_bytes_per_s: int = DEFAULT_DIRECT_UPLOAD_BYTES_PER_S

    #: URL of the Social Home Apps catalog JSON.  Operators can point this at
    #: a self-hosted mirror; the empty string disables catalog fetches.
    apps_catalog_url: str = (
        "https://github.com/social-home-io/socialhome-apps"
        "/releases/latest/download/catalog.json"
    )

    #: Upstream template for the map tile proxy. Operators can point this
    #: at their own tile server (or a commercial provider) — the backend
    #: fetches tiles on the SPA's behalf with an identifying ``User-Agent``
    #: because a browser cannot send one. ``{z}``/``{x}``/``{y}`` are
    #: substituted per request.
    map_tile_url: str = "https://tile.openstreetmap.org/{z}/{x}/{y}.png"

    #: The GFS (Global Federation Server) household onboarding offers as a
    #: one-click, opt-in "Connect to the GFS" step (``[gfs] default_url`` /
    #: ``SH_GFS_DEFAULT_URL``). Nothing is sent to it unless an admin says
    #: yes. The empty string hides the step; operators may point it at their
    #: own GFS. The GFS must advertise ``open_signup`` in its signed
    #: ``/gfs/info`` capability block for the one-click path to work.
    gfs_default_url: str = PROJECT_GFS_URL

    #: Optional identity pin for the default GFS (``[gfs] default_instance_id``
    #: / ``SH_GFS_DEFAULT_INSTANCE_ID``, ``[gfs] default_public_key`` /
    #: ``SH_GFS_DEFAULT_PUBLIC_KEY``, hex Ed25519). When set, the one-click
    #: connect refuses a GFS whose ``/gfs/info`` names a different id / key.
    #: See :meth:`gfs_default_pin` for how the shipped pin applies.
    gfs_default_instance_id: str = ""
    gfs_default_public_key: str = ""

    #: Where public highlight links open the PINNED viewer — a static,
    #: content-addressed page no GFS serves (``[highlights]
    #: public_viewer_base_url`` / ``SH_HIGHLIGHTS_PUBLIC_VIEWER_BASE_URL``).
    #: A link is ``{this}/v/<hash>/#g=<gfs>&i=…&h=…&t=…&k=…``; self-hosters
    #: may host the published files anywhere. The empty string falls back
    #: to the GFS-served page (``{gfs}/highlight/…#k=…``) — less safe: that
    #: GFS then serves the script that reads the link secret.
    highlights_public_viewer_base_url: str = PROJECT_PINNED_VIEWER_URL

    #: Set ``True`` in TLS (HTTPS) deployments to mark session cookies
    #: and the app-bundle path-scoped cookie as ``Secure`` so they are
    #: never transmitted over plain HTTP.  Defaults to ``False`` so that
    #: local ``http://`` development works out of the box without any
    #: extra configuration.  Enable via ``SH_SECURE_COOKIES=true`` (or
    #: ``secure_cookies = true`` under ``[server]`` in the TOML file)
    #: whenever Social Home is reachable over HTTPS.
    secure_cookies: bool = False

    # Per-platform TOML sections — opaque to the core. Each adapter reads
    # its own section (e.g. config.platform_options["homeassistant"]).
    platform_options: Mapping[str, Mapping[str, Any]] = field(
        default_factory=lambda: MappingProxyType({}),
    )

    def gfs_default_pin(self) -> tuple[str, str]:
        """``(instance_id, public_key)`` the default GFS must present, ``""``
        meaning "not pinned".

        An operator-set value always applies. Otherwise the project's shipped
        values apply only while ``default_url`` is the shipped
        :data:`PROJECT_GFS_URL` — an operator who points the default at
        their own GFS without setting a key gets no pin, never the project's.
        """
        shipped = self.gfs_default_url.rstrip("/") == PROJECT_GFS_URL
        instance_id = self.gfs_default_instance_id or (
            PROJECT_GFS_INSTANCE_ID if shipped else ""
        )
        public_key = self.gfs_default_public_key or (
            PROJECT_GFS_PUBLIC_KEY if shipped else ""
        )
        return instance_id, public_key.lower()

    @classmethod
    def from_env(cls) -> Config:
        """Build a :class:`Config` from layered sources.

        Precedence (highest to lowest):

        1. Environment variables (``SH_*``).
        2. TOML file at ``$SH_CONFIG`` or the XDG default.
        3. Dataclass defaults.
        """
        # Layer 2: TOML file
        toml_options: dict[str, object] = {}
        platform_options: dict[str, Mapping[str, Any]] = {}
        toml_path_str = os.environ.get("SH_CONFIG")
        toml_path = Path(toml_path_str) if toml_path_str else Path(DEFAULT_TOML_FILE)
        # Cold path: load_config runs once at process start, before the event
        # loop is serving traffic — sync filesystem I/O is fine here.
        if toml_path.exists():
            try:
                raw_toml = tomllib.loads(toml_path.read_text(encoding="utf-8"))
                toml_options, platform_options = _split_toml(raw_toml)
            except OSError, ValueError, tomllib.TOMLDecodeError:
                toml_options = {}
                platform_options = {}

        # `url` / `token` inside [homeassistant] are HA *credentials*, not
        # adapter options — hoist them into the flat config scope and keep
        # the rest of the section as pure platform_options.
        ha_section = platform_options.get("homeassistant")
        if ha_section is not None and ("url" in ha_section or "token" in ha_section):
            remaining = {
                k: v for k, v in ha_section.items() if k not in ("url", "token")
            }
            platform_options["homeassistant"] = MappingProxyType(remaining)
            if "url" in ha_section:
                toml_options.setdefault("ha_url", ha_section["url"])
            if "token" in ha_section:
                toml_options.setdefault("ha_token", ha_section["token"])

        # `admin_username` / `admin_password` inside [standalone] mirror the
        # SH_ADMIN_USERNAME / SH_ADMIN_PASSWORD env vars (PR #35 introduced
        # the env path; this hoists the TOML form). Other keys in
        # [standalone] (e.g. external_url) stay in platform_options.
        sa_section = platform_options.get("standalone")
        if sa_section is not None and (
            "admin_username" in sa_section or "admin_password" in sa_section
        ):
            remaining = {
                k: v
                for k, v in sa_section.items()
                if k not in ("admin_username", "admin_password")
            }
            platform_options["standalone"] = MappingProxyType(remaining)
            if "admin_username" in sa_section:
                toml_options.setdefault(
                    "admin_username",
                    sa_section["admin_username"],
                )
            if "admin_password" in sa_section:
                toml_options.setdefault(
                    "admin_password",
                    sa_section["admin_password"],
                )

        def _opt(key: str, env: str, default: object) -> object:
            # Layer 1: environment (highest)
            if env in os.environ:
                return os.environ[env]
            # Layer 2: TOML
            if key in toml_options:
                return toml_options[key]
            # Layer 3: dataclass default
            return default

        def _int_opt(key: str, env: str, default: int) -> int:
            v = _opt(key, env, default)
            return int(v) if isinstance(v, (int, str)) else default

        def _bool_opt(key: str, env: str, default: bool) -> bool:
            v = _opt(key, env, default)
            if isinstance(v, bool):
                return v
            if isinstance(v, str):
                return v.lower() in ("1", "true", "yes")
            return bool(v)

        def _str_opt(key: str, env: str, default: str) -> str:
            v = _opt(key, env, default)
            return str(v) if v is not None else default

        data_dir = str(_opt("data_dir", "SH_DATA_DIR", DEFAULT_DATA_DIR))
        return cls(
            data_dir=data_dir,
            db_path=str(
                _opt(
                    "db_path",
                    "SH_DB_PATH",
                    f"{data_dir}/{DEFAULT_DB_FILENAME}",
                )
            ),
            media_path=str(
                _opt(
                    "media_path",
                    "SH_MEDIA_PATH",
                    f"{data_dir}/{DEFAULT_MEDIA_DIR}",
                )
            ),
            apps_path=str(
                _opt(
                    "apps_path",
                    "SH_APPS_PATH",
                    f"{data_dir}/apps",
                )
            ),
            instance_name=_str_opt("instance_name", "SH_INSTANCE_NAME", "My Home"),
            listen_host=_str_opt("listen_host", "SH_LISTEN_HOST", "0.0.0.0"),
            listen_port=_int_opt("listen_port", "SH_LISTEN_PORT", 8099),
            log_level=_str_opt("log_level", "SH_LOG_LEVEL", "INFO").upper(),
            max_storage_bytes=_int_opt(
                "max_storage_bytes",
                "SH_MAX_STORAGE_BYTES",
                10 * 1024 * 1024 * 1024,
            ),
            space_sync_max_bytes=_int_opt(
                "space_sync_max_bytes",
                "SH_SPACE_SYNC_MAX_BYTES",
                2 * 1024 * 1024 * 1024,
            ),
            cors_allowed_origins=tuple(
                v
                for v in str(
                    _opt("cors_allowed_origins", "SH_CORS_ALLOWED_ORIGINS", "")
                ).split(",")
                if v.strip()
            ),
            mode=_resolve_mode(_str_opt("mode", "SH_MODE", "standalone").lower()),
            admin_username=_str_opt(
                "admin_username",
                "SH_ADMIN_USERNAME",
                "admin",
            ),
            admin_password=_str_opt(
                "admin_password",
                "SH_ADMIN_PASSWORD",
                "",
            ),
            ha_url=_str_opt(
                "ha_url",
                "SH_HA_URL",
                "http://homeassistant.local:8123",
            ),
            ha_token=_str_opt("ha_token", "SH_HA_TOKEN", ""),
            webrtc_stun_url=_str_opt(
                "webrtc_stun_url",
                "SH_WEBRTC_STUN_URL",
                "stun:stun.l.google.com:19302",
            ),
            webrtc_turn_url=(
                str(v)
                if (v := _opt("webrtc_turn_url", "SH_WEBRTC_TURN_URL", None))
                else None
            ),
            webrtc_turn_user=(
                str(v)
                if (v := _opt("webrtc_turn_user", "SH_WEBRTC_TURN_USER", None))
                else None
            ),
            webrtc_turn_cred=(
                str(v)
                if (v := _opt("webrtc_turn_cred", "SH_WEBRTC_TURN_CRED", None))
                else None
            ),
            webrtc_turn_secret=_str_opt(
                "webrtc_turn_secret",
                "SH_WEBRTC_TURN_SECRET",
                "",
            ),
            webrtc_turn_ttl_seconds=_int_opt(
                "webrtc_turn_ttl_seconds",
                "SH_WEBRTC_TURN_TTL_SECONDS",
                3600,
            ),
            federation_sig_suite=_str_opt(
                "federation_sig_suite",
                "SH_FEDERATION_SIG_SUITE",
                "ed25519",
            ),
            max_route_hops=_int_opt(
                "max_route_hops",
                "SH_MAX_ROUTE_HOPS",
                3,
            ),
            federation_webrtc=_bool_opt("webrtc", "SH_FEDERATION_WEBRTC", True),
            direct_upload_bytes_per_s=max(
                MIN_DIRECT_UPLOAD_BYTES_PER_S,
                _int_opt(
                    "direct_upload_bytes_per_s",
                    "SH_DIRECT_UPLOAD_BYTES_PER_S",
                    DEFAULT_DIRECT_UPLOAD_BYTES_PER_S,
                ),
            ),
            apps_catalog_url=_str_opt(
                "apps_catalog_url",
                "SH_APPS_CATALOG_URL",
                (
                    "https://github.com/social-home-io/socialhome-apps"
                    "/releases/latest/download/catalog.json"
                ),
            ),
            map_tile_url=_str_opt(
                "map_tile_url",
                "SH_MAP_TILE_URL",
                "https://tile.openstreetmap.org/{z}/{x}/{y}.png",
            ),
            gfs_default_url=_str_opt(
                "gfs_default_url",
                "SH_GFS_DEFAULT_URL",
                PROJECT_GFS_URL,
            ).strip(),
            gfs_default_instance_id=_str_opt(
                "gfs_default_instance_id",
                "SH_GFS_DEFAULT_INSTANCE_ID",
                "",
            ).strip(),
            gfs_default_public_key=_str_opt(
                "gfs_default_public_key",
                "SH_GFS_DEFAULT_PUBLIC_KEY",
                "",
            )
            .strip()
            .lower(),
            highlights_public_viewer_base_url=_str_opt(
                "highlights_public_viewer_base_url",
                "SH_HIGHLIGHTS_PUBLIC_VIEWER_BASE_URL",
                PROJECT_PINNED_VIEWER_URL,
            ).strip(),
            db_write_batch_max=_int_opt(
                "db_write_batch_max",
                "SH_DB_WRITE_BATCH_MAX",
                50,
            ),
            db_write_batch_timeout_ms=_int_opt(
                "db_write_batch_timeout_ms",
                "SH_DB_WRITE_BATCH_TIMEOUT_MS",
                DEFAULT_WRITE_BATCH_WINDOW_MS,
            ),
            secure_cookies=_bool_opt(
                "secure_cookies",
                "SH_SECURE_COOKIES",
                False,
            ),
            platform_options=MappingProxyType(platform_options),
        )


# ── TOML flattening ──────────────────────────────────────────────────────


def _split_toml(
    raw: dict[str, object],
) -> tuple[dict[str, object], dict[str, Mapping[str, Any]]]:
    """Split a TOML dict into (flat core options, platform section map).

    Core sections listed in :data:`_CORE_SECTIONS` are flattened into
    keys on the returned core dict (with the optional ``webrtc_`` prefix
    applied via :data:`_PREFIXED_SECTIONS`). Any other top-level table is
    returned as a read-only platform section.
    """
    flat: dict[str, object] = {}
    platform: dict[str, Mapping[str, Any]] = {}
    for key, value in raw.items():
        if isinstance(value, dict):
            if key in _CORE_SECTIONS:
                prefix = _PREFIXED_SECTIONS.get(key, "")
                for sub_key, sub_value in value.items():
                    flat[f"{prefix}{sub_key}"] = sub_value
            else:
                platform[key] = MappingProxyType(dict(value))
        else:
            flat[key] = value
    return flat, platform
