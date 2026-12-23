"""HAOS / Supervisor add-on platform adapter (§platform/haos).

Social Home running as a Home Assistant add-on. Talks to HA Core
through the Supervisor proxy at ``http://supervisor/core/api`` and
trusts the Supervisor-injected ``X-Remote-User-Name`` header for inbound
auth (no separate password — the proxy already authenticated the
HA user before forwarding).

The adapter shares its REST-talking providers (HaUserDirectory /
HaPushProvider / HaSTTProvider / HaAIProvider / HaEventSink) with
:class:`socialhome.platform.ha.HaAdapter`. Two pieces differ:

* **Auth** — :class:`HaIngressAuthProvider` instead of
  :class:`HaAuthProvider`. The Supervisor proxy guarantees the
  header is set; we never accept a bearer fallback because that
  would let an attacker inside the addon container authenticate
  bypassing ingress.
* **First-boot** — :class:`HaBootstrap` reads the HA owner from
  ``http://supervisor/auth/list``, provisions them as the SH admin,
  and pushes a discovery payload so the HA integration finds us.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Mapping
from types import MappingProxyType
from typing import TYPE_CHECKING, Any
from urllib.parse import quote

from ... import app_keys as K
from ...domain.household_dashboard import DEFAULT_DASHBOARD_PORT
from ...services.ha_bridge_service import HaBridgeService
from ..adapter import (
    Capability,
    DashboardHostPort,
    ExternalUser,
    InstanceConfig,
    PlatformAdapter,
)
from ..ha.client import HaClient, build_ha_client
from ..ha.displays import HaDisplayDirectory
from ..ha.ice_servers_sync import HaIceServerSync
from ..ha.providers import (
    HaAIProvider,
    HaEventSink,
    HaPushProvider,
    HaSTTProvider,
    HaUserDirectory,
)
from ..ha.zones import HaZoneSource
from ..ha_home_location import HaHomeLocationSource, persist_home_location_from_ha
from .bootstrap import HaBootstrap
from .supervisor import SupervisorClient, primary_lan_ipv4

if TYPE_CHECKING:
    from wirehawk import web

    from ...repositories.instance_config_repo import AbstractInstanceConfigRepo


log = logging.getLogger(__name__)

#: How long the App's HA panel path (``/<slug>`` or none) is reused for
#: push tap URLs before Supervisor is asked again.
_PANEL_PATH_TTL_S = 300.0


class HaIngressAuthProvider:
    """Trust the Supervisor-injected ``X-Remote-User-Name`` header.

    HAOS routes every web request through the Supervisor's ingress
    proxy, which authenticates the HA user via Home Assistant's own
    auth pipeline before forwarding. By the time the request reaches
    the addon the principal is already established — we read the
    header and look up the matching ``person.*`` entity.

    Unlike :class:`HaAuthProvider`, we do NOT fall back to a bearer
    token from the request. A bearer would let a process inside the
    addon container authenticate bypassing ingress; the haos invariant
    is that ingress is the only entry point.
    """

    __slots__ = ("_adapter",)

    def __init__(self, adapter: HaosAdapter) -> None:
        self._adapter = adapter

    async def authenticate(
        self,
        request: web.AsyncRequest,
    ) -> ExternalUser | None:
        # Gate on the canonical "came through HA Core's ingress proxy"
        # marker first. HA Core sets ``X-Hass-Source: core.ingress`` by
        # direct assignment on every ingress hop
        # (``homeassistant/components/hassio/ingress.py``), overwriting
        # any browser-supplied value — so its presence on the request
        # proves the user already passed through Core's authentication
        # and Supervisor's session check. Without it we have no business
        # trusting ``X-Remote-User-Name``.
        if request.headers.get("X-Hass-Source") != "core.ingress":
            return None
        ingress_user = request.headers.get("X-Remote-User-Name")
        if not ingress_user:
            return None
        return await self._adapter.users.get(ingress_user)


class HaosAdapter(PlatformAdapter):
    # ``users`` is narrowed to ``HaUserDirectory`` here (vs the
    # platform-agnostic ``UserDirectory`` protocol the base class
    # exposes) so mypy lets us call ``get_owner`` / ``fetch_picture_bytes``
    # — both HA-only concepts that don't belong on the shared
    # protocol. Identical instance assigned at runtime.
    users: HaUserDirectory

    """Platform adapter for HA add-on (Supervisor + Ingress).

    Constructed upfront in the app factory; the actual :class:`HaClient`
    and :class:`SupervisorClient` are built in :meth:`on_startup` once
    the shared HTTP client is available. Tests can inject pre-built
    clients via the ``ha_client`` / ``supervisor_client`` kwargs.
    """

    __slots__ = (
        "_dashboard_host_port",
        "_data_dir",
        "_db",
        "_ha_bridge",
        "_ha_client",
        "_ice_sync",
        "_instance_config",
        "_options",
        "_panel_path",
        "_supervisor_client",
        "_supervisor_token",
        "_supervisor_url",
        "ai",
        "auth",
        "displays",
        "events",
        "home_location",
        "push",
        "stt",
        "users",
        "zones",
    )

    def __init__(
        self,
        *,
        supervisor_url: str,
        supervisor_token: str,
        data_dir: str,
        options: Mapping[str, Any] | None = None,
        ha_client: HaClient | None = None,
        supervisor_client: SupervisorClient | None = None,
    ) -> None:
        self._supervisor_url = supervisor_url
        self._supervisor_token = supervisor_token
        self._data_dir = data_dir
        self._options: Mapping[str, Any] = options or MappingProxyType({})
        self._ha_client: HaClient | None = ha_client
        self._supervisor_client: SupervisorClient | None = supervisor_client
        self._ha_bridge: HaBridgeService | None = None
        self._ice_sync: HaIceServerSync | None = None
        self._db: Any | None = None
        self._instance_config: AbstractInstanceConfigRepo | None = None
        self._dashboard_host_port: DashboardHostPort | None = None
        # (monotonic read time, HA frontend panel path or None)
        self._panel_path: tuple[float, str | None] | None = None

        # HAOS-specific auth — ingress header trust, no bearer fallback.
        self.auth = HaIngressAuthProvider(self)
        # Shared HA providers; they take an adapter ref and read
        # ``self._client`` / ``self._options`` lazily.
        self.users = HaUserDirectory(self)
        self.push = HaPushProvider(self)
        self.stt = HaSTTProvider(self)
        self.ai = HaAIProvider(self)
        self.events = HaEventSink(self)
        # HA ``zone.*`` entities → the household-zone sync.
        self.zones = HaZoneSource(self)
        # HA's core-config location → the household's home (read-only here).
        self.home_location = HaHomeLocationSource(self)
        # ESPHome wall panels in HA's device registry → Admin › Dashboard.
        self.displays = HaDisplayDirectory(self)

    @property
    def capabilities(self) -> frozenset[Capability]:
        caps = {
            Capability.PUSH,
            Capability.AI,
            Capability.HA_PERSON_DIRECTORY,
            Capability.ZONE_SYNC,  # ``self.zones`` reads HA's zones
            Capability.HOME_LOCATION_SYNC,  # ``self.home_location`` reads HA's home
            Capability.HA_DISPLAY_DISCOVERY,  # ``self.displays`` lists HA's panels
            Capability.INGRESS,  # always — that's the haos invariant
            Capability.AUTOMATION_EVENTS,  # HaBridgeService → HA's event bus
            # No MDNS_ADVERTISE: the App container sits on the Supervisor's
            # bridge network (no ``host_network``), so an mDNS announcement
            # would never reach the LAN. Panels find the App through Home
            # Assistant or a typed address instead.
        }
        if self._options.get("stt_entity_id"):
            caps.add(Capability.STT)
        return frozenset(caps)

    @property
    def provides_ice_servers(self) -> bool:
        """``True`` — :class:`HaIceServerSync` pulls HA Core's
        ``web_rtc/ice_servers`` (Nabu Casa Cloud TURN credentials
        included) shortly after startup, so the federation transport
        holds its first handshake until that list lands rather than
        building a STUN-only peer that can never relay."""
        return True

    @property
    def honours_manual_federation_base(self) -> bool:
        """``False`` — the App sits behind ingress, so peers reach it only
        through the integration's inbox forwarder and the integration owns
        the federation base (:meth:`get_federation_base` ignores any
        admin-set value)."""
        return False

    @property
    def fixed_dashboard_port(self) -> int | None:
        """The container port — HA Supervisor maps the host port, so the
        dashboard port is not the admin's to change here."""
        return DEFAULT_DASHBOARD_PORT

    async def dashboard_host_port(self) -> DashboardHostPort | None:
        """The host port HA Supervisor publishes the dashboard on.

        Read from ``GET /addons/self/info`` → ``network["8100/tcp"]`` (see
        :class:`~socialhome.platform.haos.supervisor.AddonInfo` for the
        verified Supervisor contract): an int is the mapped host port,
        ``null`` means the App declares the port but the user hasn't turned
        it on, and a missing key / no ``network`` map means this App
        release doesn't declare it at all (``declared=False``).

        Cached after the first successful read: Supervisor only applies a
        changed mapping when it next starts the App (``APIApps.options``
        persists it without restarting), and a restart gives us a fresh
        process — so the first answer stays the live mapping for this
        process's lifetime. A failed read isn't cached (the next admin
        page load asks again) and degrades to ``None`` — "unknown", the
        URL falls back to the container port — logged at WARNING.
        """
        if self._dashboard_host_port is not None:
            return self._dashboard_host_port
        if self._supervisor_client is None:
            log.warning(
                "haos_adapter: dashboard host port asked before on_startup"
                " — no Supervisor client",
            )
            return None
        try:
            info = await self._supervisor_client.get_self_info()
        except Exception as exc:  # defensive — never break the admin page
            log.warning(
                "haos_adapter: dashboard host port lookup failed: %s",
                exc,
                exc_info=True,
            )
            return None
        if info is None:
            log.warning(
                "haos_adapter: no App info from Supervisor — dashboard URL"
                " falls back to the container port %d",
                DEFAULT_DASHBOARD_PORT,
            )
            return None
        container_port = f"{DEFAULT_DASHBOARD_PORT}/tcp"
        if not info.declares(container_port):
            # Expected for App releases whose manifest predates the
            # dashboard port — INFO, and only once (the result is cached).
            log.info(
                "haos_adapter: the App does not declare %s — the dashboard"
                " URL uses the container port",
                container_port,
            )
            self._dashboard_host_port = DashboardHostPort(None, declared=False)
        else:
            self._dashboard_host_port = DashboardHostPort(
                info.host_port(container_port)
            )
        return self._dashboard_host_port

    async def companion_click_url(self, path: str) -> str | None:
        """Where a tap on a Companion push opens: *path* inside the App's
        sidebar panel, ``/<slug><percent-encoded path>``.

        Companion contract (companion.home-assistant.io/docs/notifications/
        notifications-basic, "Opening a URL"): a relative ``url`` /
        ``clickAction`` opens on the Home Assistant server that sent the
        push, inside HA's own frontend — so the SPA path *path* alone would
        hit a route HA doesn't have. Home Assistant registers the App's
        ingress panel at ``frontend_url_path=<app slug>`` with
        ``config={"addon": <slug>}`` (home-assistant/core
        ``components/hassio/addon_panel.py`` ``_register_panel`` @ 4f89e04f)
        only while the panel is enabled (``HassIOAddonPanel.post`` refuses a
        disabled one), and its ``IndexView.resolve`` serves the frontend for
        any tail under a registered panel (``components/frontend/
        __init__.py`` @ 4f89e04f).

        The panel's iframe always loads the App's ``ingress_url`` root
        (home-assistant/frontend ``src/panels/app/ha-panel-app.ts`` @
        53dc14f4, L146), but HA posts the route after ``/<slug>`` into it:
        an iframe that sends ``home-assistant/subscribe-properties`` gets
        ``home-assistant/properties`` with ``route = {prefix: "/<slug>",
        path: <tail>}`` at once and on every route change (L74-83,
        L431-441, L462-496). ``Route.path`` is ``location.pathname`` only
        (``src/layouts/home-assistant.ts`` ``updateRoute``), so a query or
        hash after the slug would be lost: *path* is percent-encoded into
        the tail (``?`` → ``%3F``, ``#`` → ``%23``, ``%`` → ``%25``; ``/``
        kept) and the SPA (``client/src/router/haPanelRoute.ts``) decodes it
        once. The Companion apps re-encode the path when they open it
        (Android ``UrlUtil.buildRelativeUrl`` @ a538288e, iOS
        ``ConnectionInfo.webviewURL(from:)`` @ dffd2224) — a single decode
        still yields *path*.

        ``None`` when the panel is off (no URL — the tap opens the Companion
        app). The panel lookup is cached for :data:`_PANEL_PATH_TTL_S` — an
        admin can toggle the sidebar panel without restarting the App. A
        failed Supervisor read is not cached and answers ``None``.
        """
        panel = await self._panel_url_path()
        if panel is None or path in ("", "/"):
            return panel
        return panel + quote(path, safe="/")

    async def _panel_url_path(self) -> str | None:
        """``/<slug>`` while the App's sidebar panel is on, else ``None``."""
        now = time.monotonic()
        if self._panel_path is not None and now - self._panel_path[0] < (
            _PANEL_PATH_TTL_S
        ):
            return self._panel_path[1]
        if self._supervisor_client is None:
            return None
        try:
            info = await self._supervisor_client.get_self_info()
        except Exception as exc:  # defensive — a push must still go out
            log.warning(
                "haos_adapter: App info for the push tap URL failed: %s",
                exc,
                exc_info=True,
            )
            return None
        if info is None:
            return None  # get_self_info already logged at WARNING
        panel = f"/{info.slug}" if info.slug and info.ingress_panel else None
        self._panel_path = (now, panel)
        return panel

    async def dashboard_lan_host(self) -> str | None:
        """The Home Assistant host's primary LAN IPv4, read from
        Supervisor's ``GET /network/info`` (contract:
        :func:`~socialhome.platform.haos.supervisor.primary_lan_ipv4`).

        Not cached: a DHCP lease can move the host, and only the admin
        dashboard page asks. Any failure — Supervisor unreachable, no
        private address on a connected interface — logs a WARNING and
        answers ``None`` (the admin page then guesses from the browser's
        host, and the admin can set the address by hand).
        """
        if self._supervisor_client is None:
            log.warning(
                "haos_adapter: dashboard LAN host asked before on_startup"
                " — no Supervisor client",
            )
            return None
        try:
            data = await self._supervisor_client.get_network_info()
        except Exception as exc:  # defensive — never break the admin page
            log.warning(
                "haos_adapter: dashboard LAN host lookup failed: %s",
                exc,
                exc_info=True,
            )
            return None
        if data is None:
            # ``get_network_info`` already logged why Supervisor gave no answer.
            return None
        address = primary_lan_ipv4(data)
        if address is None:
            log.warning(
                "haos_adapter: Supervisor reported no private LAN IPv4 on a"
                " connected interface — the dashboard URL falls back to the"
                " admin's browser host",
            )
        return address

    @property
    def _client(self) -> HaClient:
        if self._ha_client is None:
            raise RuntimeError(
                "HaosAdapter used before on_startup — no HaClient wired",
            )
        return self._ha_client

    async def get_instance_config(self) -> InstanceConfig:
        cfg = await self._client.get_config()
        if cfg is None:
            return InstanceConfig(
                location_name="Home",
                latitude=0.0,
                longitude=0.0,
                time_zone="UTC",
                currency="USD",
            )
        return InstanceConfig(
            location_name=cfg.get("location_name", "Home"),
            latitude=float(cfg.get("latitude", 0.0)),
            longitude=float(cfg.get("longitude", 0.0)),
            time_zone=cfg.get("time_zone", "UTC"),
            currency=cfg.get("currency", "USD"),
        )

    async def get_federation_base(self) -> str | None:
        """Return the externally-reachable federation inbox base URL.

        The HA integration pushes the bare external URL (Nabu Casa
        Remote UI or admin-set ``external_url``) and registers an HA
        Core HTTP view at ``/api/socialhome/inbox/{inbox_id}`` that
        forwards into the addon. Peers therefore POST to
        ``{pushed_url}/api/socialhome/inbox/{inbox_id}``, so the
        adapter has to splice that path onto the pushed base before
        the pairing coordinator appends a per-peer secret. Idempotent
        against an integration that ever pushes the full path so we
        don't double-append.
        """
        if self._instance_config is None:
            return None
        raw = (await self._instance_config.get("ha_federation_base") or "").strip()
        if not raw:
            return None
        base = raw.rstrip("/")
        if base.endswith("/api/socialhome/inbox"):
            return base
        return f"{base}/api/socialhome/inbox"

    async def update_location(
        self,
        latitude: float,
        longitude: float,
        location_name: str,
    ) -> InstanceConfig:
        """Return a fresh :class:`InstanceConfig` with the override
        applied. HAOS doesn't persist; HA's own config is the source
        of truth for time_zone / currency."""
        base = await self.get_instance_config()
        return InstanceConfig(
            location_name=location_name,
            latitude=round(float(latitude), 4),
            longitude=round(float(longitude), 4),
            time_zone=base.time_zone,
            currency=base.currency,
        )

    async def on_startup(self, app: web.Application) -> None:
        """Wire HaClient + SupervisorClient + HaBridge; run the one-time
        :class:`HaBootstrap` so the HA owner becomes the SH admin and
        the integration discovery record is published."""
        session = app[K.http_session_key]
        self._db = app[K.db_key]
        instance_config = app[K.instance_config_repo_key]
        self._instance_config = instance_config
        if self._ha_client is None:
            self._ha_client = build_ha_client(
                session,
                supervisor_token=self._supervisor_token,
                ha_url="",  # supervisor proxy handles routing
                ha_token="",
            )
        # WebRTC ICE-server sync — pull HA's ``web_rtc/ice_servers`` list
        # over the HA Core WS and push to FederationService. Replaces
        # the old HA-integration push endpoint (which only fired on
        # ``EVENT_CORE_CONFIG_UPDATE``, missing Nabu Casa Cloud's
        # runtime registrations). One initial fetch + daily refresh —
        # cadence matches the Nabu Casa Cloud TURN credential TTL.
        #
        # Started FIRST, before HaBootstrap / avatar / timezone /
        # home-location work below: it needs nothing but the HaClient just
        # built and the federation service already in ``app``, and the
        # federation transport holds its first handshake until this pull
        # reports in. Every await it sat behind was pure added latency
        # before the Cloudflare TURN credentials could reach a boot-time
        # outbox drain — the outage this ordering fixes.
        federation_service = app.state.get(K.federation_service_key)
        if federation_service is not None:

            async def _apply(servers: list[dict]) -> None:
                # ``set_ice_servers`` is sync (just rebinds an attribute
                # + clears suppression); wrap in an async shim so
                # HaIceServerSync's apply_callback contract holds.
                federation_service.set_ice_servers(servers)

            async def _first_attempt() -> None:
                # Release the federation transport's first-handshake ICE
                # gate once we know the outcome — including the two that
                # never call ``set_ice_servers`` (HA returned nothing
                # usable — no cloud subscription, an ordinary install;
                # or the fetch failed outright).
                federation_service.mark_ice_primed()

            self._ice_sync = HaIceServerSync(
                client=self._ha_client,
                apply_callback=_apply,
                on_first_attempt=_first_attempt,
            )
            await self._ice_sync.start()
        if self._supervisor_client is None:
            self._supervisor_client = SupervisorClient(
                session,
                self._supervisor_url,
                self._supervisor_token,
            )
        await HaBootstrap(
            db=self._db,
            instance_config=instance_config,
            users=self.users,
            supervisor=self._supervisor_client,
            data_dir=self._data_dir,
            user_service=app[K.user_service_key],
        ).run()
        # Best-effort: pull the newly-provisioned admin's HA avatar
        # into the profile picture cache. Failures only log.
        try:
            await self._sync_admin_picture_from_ha(app)
        except Exception as exc:  # pragma: no cover — defensive
            log.warning(
                "haos_adapter: admin picture sync failed: %s",
                exc,
                exc_info=True,
            )
        self._ha_bridge = HaBridgeService(
            app[K.event_bus_key],
            self,
            users=app.state.get(K.user_repo_key),
            child_protection=app.state.get(K.child_protection_service_key),
        )
        self._ha_bridge.wire()
        # Read HA Core's time_zone once at startup and mirror it into
        # preferences.tz so calendar events created without an
        # explicit tz inherit HA's wall clock. Operator-side changes
        # in HA propagate to SH on the next add-on restart — household
        # timezones change rarely enough that this is the right
        # cadence. A failed initial fetch leaves the previous value
        # in place (defaults to ``'UTC'`` at install).
        household_svc = app.state.get(K.preferences_service_key)
        if household_svc is not None:
            try:
                cfg = await self._ha_client.get_config()
            except Exception as exc:  # pragma: no cover
                log.warning(
                    "haos_adapter: initial tz fetch failed: %s", exc, exc_info=True
                )
            else:
                tz = (cfg or {}).get("time_zone")
                if isinstance(tz, str) and tz.strip():
                    await household_svc.set_tz_from_ha(tz.strip())
        # §25 — read HA's home coordinates from /api/config and persist them
        # to instance_identity. Publishes LocalHomeLocationUpdated on change
        # so the federation service can broadcast to confirmed peers.
        instance_cfg = await self.get_instance_config()
        await persist_home_location_from_ha(
            db=self._db,
            bus=app[K.event_bus_key],
            latitude=instance_cfg.latitude,
            longitude=instance_cfg.longitude,
        )

    async def _sync_admin_picture_from_ha(
        self,
        app: web.Application,
    ) -> None:
        user_service = app.state.get(K.user_service_key)
        user_repo = app.state.get(K.user_repo_key)
        if user_service is None or user_repo is None:
            return
        owner = await self.users.get_owner()
        if owner is None:
            return
        local = await user_repo.get(owner.username)
        if local is None:
            return
        # Prefer the id stored on the SH row (set at provisioning time
        # by ``HaBootstrap`` / the wizard) so this sync doesn't repeat
        # the username → id WS lookup. Fall back to the ExternalUser
        # if a legacy row predates ``external_id`` — the directory
        # still resolves by username in that case.
        ha_user_id = local.external_id or owner.external_id
        if ha_user_id:
            bytes_ = await self.users.fetch_picture_bytes_by_id(ha_user_id)
        else:
            bytes_ = await self.users.fetch_picture_bytes(owner.username)
        if not bytes_:
            return
        await user_service.set_picture(local.user_id, bytes_)

    async def on_cleanup(self, app: web.Application) -> None:
        """Stop the daily ICE-server sync. The HaClient session is
        owned by the app's shared HTTP client and torn
        down by its own cleanup hook."""
        if self._ice_sync is not None:
            await self._ice_sync.stop()
            self._ice_sync = None

    def get_extra_services(self) -> dict:
        if self._ha_bridge is not None:
            return {K.ha_bridge_service_key: self._ha_bridge}
        return {}

    async def fetch_entity_picture_bytes(
        self,
        username: str,
    ) -> bytes | None:
        """Delegate to :meth:`HaUserDirectory.fetch_picture_bytes`.

        The auth-user → user_id → ``person.*`` join lives on the
        directory so both HA-flavoured adapters share one
        implementation.
        """
        return await self.users.fetch_picture_bytes(username)
