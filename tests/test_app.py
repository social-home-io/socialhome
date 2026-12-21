"""Tests for socialhome.app — create_app() factory and startup hook."""

from __future__ import annotations

import asyncio
import json
import logging
import socket
import tempfile
from dataclasses import replace
from pathlib import Path
from unittest.mock import AsyncMock, patch

import aiohttp
import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer, make_mocked_request

from socialhome import __version__
from socialhome import app_keys as K
from socialhome.app import (
    GFS_CHANNEL_BUDGET_SWEEP_AT,
    GFS_CHANNEL_FRAMES_PER_MINUTE,
    GFS_CHANNEL_FRAMES_PER_MINUTE_ALL,
    MAP_TILE_USER_AGENT,
    SIGNED_MEDIA_GET_LIMIT,
    SIGNED_MEDIA_GET_RULES,
    _build_app_catalog,
    _build_gfs_relay_inbound,
    _build_gfs_route_discovery,
    _build_gfs_route_resolver,
    _build_link_previews,
    _build_middleware,
    _build_outbox_processor,
    _build_page_files_reach_host,
    create_app,
    dispatch_gfs_relay_frame,
)
from socialhome.app_keys import (
    gfs_connection_service_key,
    http_session_key,
    startup_announcer_key,
)
from socialhome.auth import SIGNED_URL_PRINCIPAL, USER_KEY
from socialhome.config import Config
from socialhome.crypto import ed25519_public_key
from socialhome.dashboard.advertiser import DisplayAdvertiser, display_short_id
from socialhome.db.database import AsyncDatabase
from socialhome.domain.federation import (
    DeliveryResult,
    FederationEvent,
    FederationEventType,
    GfsConnection,
    InstanceSource,
    RemoteInstance,
)
from socialhome.domain.file_hashes import space_content_media_name
from socialhome.domain.space import (
    JoinMode,
    Space,
    SpaceFeatures,
    SpaceMember,
    SpaceRole,
    SpaceType,
)
from socialhome.federation.event_dispatch_registry import EventDispatchRegistry
from socialhome.federation.federation_service import FederationService
from socialhome.federation.pairing_gfs_reach import PairingGfsReach
from socialhome.federation.sync.space.pages import PAGE_KEY_WAIT_MAX, SyncPageService
from socialhome.federation.transport import FederationTransport
from socialhome.hardening import DEFAULT_JSON_MAX_BYTES
from socialhome.infrastructure.gfs_route_discovery_scheduler import (
    GfsRouteDiscoveryScheduler,
)
from socialhome.outbound_fetch import OutboundFetcher, open_pinned_session
from socialhome.platform.adapter import Capability
from socialhome.platform.local_credentials import hash_password
from socialhome.platform.standalone.adapter import StandaloneAdapter
from socialhome.rate_limiter import RateLimiter
from socialhome.repositories.federation_repo import SqliteFederationRepo
from socialhome.repositories.gfs_connection_repo import SqliteGfsConnectionRepo
from socialhome.repositories.instance_config_repo import SqliteInstanceConfigRepo
from socialhome.services.app_federation_service import AppFederationService
from socialhome.services.app_group_service import AppGroupService
from socialhome.services.call_service import CallSignalingService
from socialhome.services.child_protection_service import ChildProtectionService
from socialhome.services.dm_service import DmService
from socialhome.services.gfs_relay_inbound import GfsRelayInbound
from socialhome.services.gfs_route_discovery_service import GfsRouteDiscoveryService
from socialhome.services.space_media_wanted import SpaceMediaWanted


@pytest.fixture
async def cfg(tmp_dir):
    """Return a minimal standalone Config backed by tmp_dir."""
    return Config(
        data_dir=str(tmp_dir),
        db_path=str(tmp_dir / "test.db"),
        media_path=str(tmp_dir / "media"),
        mode="standalone",
        log_level="WARNING",
    )


async def test_create_app_returns_application(cfg):
    """create_app() returns an aiohttp.web.Application instance."""
    app = create_app(cfg)
    assert isinstance(app, web.Application)


async def test_create_app_has_routes(cfg):
    """create_app() registers at least the /healthz and /api/* routes."""
    app = create_app(cfg)
    resource_names = [r.canonical for r in app.router.resources()]
    assert "/healthz" in resource_names


async def test_create_app_stores_config(cfg):
    """create_app() stores the Config in the app dict under config_key."""
    from socialhome.app_keys import config_key

    app = create_app(cfg)
    assert app[config_key] is cfg


async def test_person_summaries_name_authors_from_the_public_follows(cfg):
    """``_build_person_summary`` (#1079) hands the person summaries the
    same public-follow repo the public Momentum service uses."""
    app = create_app(cfg)
    people = app[K.person_summary_service_key]
    follows = app[K.moment_public_follow_repo_key]
    assert people._public_follows is follows
    assert app[K.moment_public_service_key]._follows is follows


async def test_create_app_pins_client_max_size_to_the_json_cap(cfg):
    """``client_max_size`` is the ceiling for every whole-body read
    (``request.read()/json()/post()`` and, since aiohttp 3.13.3,
    ``BodyPartReader.read()``). It is pinned explicitly so nobody widens it
    for one route — routes taking larger bodies stream through
    ``read_body_capped`` / ``read_part_capped`` instead."""
    app = create_app(cfg)
    assert app._client_max_size == DEFAULT_JSON_MAX_BYTES == 1 * 1024 * 1024


async def test_a_held_seed_alone_is_no_roster_authority(tmp_dir):
    """The roster authority every §25.6 provider, file gate and sync
    scheduler asks is ``serves_as_host``: the owner, or a delegated admin
    household (delegation on, a live local admin seat, the seed of the
    pinned key). A held seed alone — a demoted admin's, a retired key's,
    one the owner's delegation-off has not cleared yet — is host to no
    receiver (``acts_as_host``), so it streams like any member household:
    its own people's rows and files only (the provider, the file gate and
    the scheduler's helper fallback all read this one predicate)."""
    cfg = Config(
        data_dir=str(tmp_dir),
        db_path=str(tmp_dir / "test.db"),
        media_path=str(tmp_dir / "media"),
        mode="standalone",
        log_level="WARNING",
    )
    app = create_app(cfg)
    seed = b"\x51" * 32
    async with TestClient(TestServer(app)):
        spaces = app[K.space_repo_key]
        await app[K.db_key].enqueue(
            "INSERT INTO users(username, user_id, display_name)"
            " VALUES('ada', 'u-ada', 'Ada')"
        )
        space = Space(
            id="sp-seed",
            name="S",
            owner_instance_id="owner-hh",
            owner_username="owner",
            identity_public_key=ed25519_public_key(seed).hex(),
            config_sequence=1,
            features=SpaceFeatures(delegated_admin_authority=True),
            space_type=SpaceType.PRIVATE,
            join_mode=JoinMode.INVITE_ONLY,
        )
        await spaces.save(space)
        await spaces.save_member(
            SpaceMember(
                space_id="sp-seed",
                user_id="u-ada",
                role=SpaceRole.ADMIN.value,
                joined_at="2026-11-29T00:00:00+00:00",
            )
        )
        await spaces.set_space_seed("sp-seed", seed)
        authority = app[K.space_sync_service_key]._roster_authority
        assert await authority("sp-seed") is True
        gate = await app[K.space_sync_service_key]._file_gates.for_space("sp-seed")
        assert gate.ship("u-other", ["api/media/a.webp"]) == ["api/media/a.webp"]
        # Demoted: the seed stays until the owner rotates the key.
        await spaces.set_role("sp-seed", "u-ada", SpaceRole.MEMBER.value)
        assert await authority("sp-seed") is False
        gate = await app[K.space_sync_service_key]._file_gates.for_space(
            "sp-seed", fills=True
        )
        assert gate.ship("u-other", ["api/media/a.webp"]) == []
        assert gate.ship("u-ada", ["api/media/a.webp"]) == ["api/media/a.webp"]
        # An admin again, but the seed is a retired key's.
        await spaces.set_role("sp-seed", "u-ada", SpaceRole.ADMIN.value)
        await spaces.set_space_seed("sp-seed", b"\x09" * 32)
        assert await authority("sp-seed") is False
        # The pinned key's seed, but the owner turned delegation off.
        await spaces.set_space_seed("sp-seed", seed)
        await spaces.save(replace(space, features=SpaceFeatures()))
        assert await authority("sp-seed") is False
        assert await authority("sp-unknown") is False


async def test_startup_hook_runs_without_error(tmp_dir):
    """Starting the app via TestClient triggers on_startup; identity auto-bootstraps."""
    cfg = Config(
        data_dir=str(tmp_dir),
        db_path=str(tmp_dir / "test.db"),
        media_path=str(tmp_dir / "media"),
        mode="standalone",
        log_level="WARNING",
    )
    app = create_app(cfg)
    async with TestClient(TestServer(app)) as tc:
        resp = await tc.get("/healthz")
        assert resp.status == 200
        # ensure_instance_identity ran — row exists, instance_id is in app dict.
        from socialhome.app_keys import instance_id_key

        assert app[instance_id_key] != "unknown"
        assert len(app[instance_id_key]) > 0


async def test_startup_steps_protected_accounts_out_after_every_gate(
    tmp_dir, monkeypatch
):
    """Review A1: the §CP.F3 standing reconcile runs at startup, once the
    gates that step an account out (groups, calls, game tables) are
    attached."""
    gates_seen: list[set[type]] = []

    async def _reconcile(self):
        gates_seen.append(set(self._gates))

    monkeypatch.setattr(ChildProtectionService, "reconcile_on_startup", _reconcile)
    cfg = Config(
        data_dir=str(tmp_dir),
        db_path=str(tmp_dir / "test.db"),
        media_path=str(tmp_dir / "media"),
        mode="standalone",
        log_level="WARNING",
    )
    app = create_app(cfg)
    async with TestClient(TestServer(app)):
        # It runs among the background startup steps (final review N4).
        await app[startup_announcer_key].wait()
    assert len(gates_seen) == 1
    assert {DmService, CallSignalingService, AppGroupService} <= gates_seen[0]


async def test_shared_http_session_lifecycle(tmp_dir):
    """A single shared HTTP client is created at startup and closed on cleanup."""
    from socialhome.app_keys import http_session_key

    cfg = Config(
        data_dir=str(tmp_dir),
        db_path=str(tmp_dir / "test.db"),
        media_path=str(tmp_dir / "media"),
        mode="standalone",
        log_level="WARNING",
    )
    app = create_app(cfg)
    async with TestClient(TestServer(app)) as tc:
        await tc.get("/healthz")
        session = app[http_session_key]
        assert session is not None
        assert session.is_closed is False
        assert session.config.trust_env is False

    # After the TestClient context exits, cleanup hooks have run.
    assert session.is_closed is True


async def test_cleanup_stops_the_routed_handler(tmp_dir):
    """``_on_cleanup`` awaits ``SpaceRoutedHandler.stop()`` so a deferred
    mesh retransmit parked across shutdown is cancelled rather than left to
    die with the loop (or wake after the transport is gone)."""
    import asyncio

    from socialhome.app_keys import federation_service_key

    cfg = Config(
        data_dir=str(tmp_dir),
        db_path=str(tmp_dir / "test.db"),
        media_path=str(tmp_dir / "media"),
        mode="standalone",
        log_level="WARNING",
    )
    app = create_app(cfg)
    async with TestClient(TestServer(app)) as tc:
        await tc.get("/healthz")
        handler = app[federation_service_key]._routed_handler
        assert handler is not None
        # Park a stand-in for a deferred retransmit sleeping out its delay.
        parked = asyncio.create_task(asyncio.sleep(3600))
        handler._deferred_retransmits["route-under-test"] = parked

    # After the TestClient context exits, cleanup hooks have run.
    assert parked.cancelled(), "cleanup did not stop the routed handler"
    assert handler._deferred_retransmits == {}


async def test_cleanup_stops_the_sync_status_while_the_database_is_up(
    tmp_dir, monkeypatch
):
    """``_on_cleanup`` stops the sync status (its outcomes still being
    recorded finish, its rechecks end) before the database shuts down."""
    from socialhome.app_keys import db_key
    from socialhome.services.space_sync_status import SpaceSyncStatusService

    stopped: list[int] = []
    app_ref: list[web.Application] = []

    async def _stop(self, timeout: float = 5.0) -> None:
        # The database still answers: the outcomes can still be written.
        row = await app_ref[0][db_key].fetchone("SELECT 1 AS one")
        stopped.append(row["one"])

    monkeypatch.setattr(SpaceSyncStatusService, "stop", _stop)
    cfg = Config(
        data_dir=str(tmp_dir),
        db_path=str(tmp_dir / "test.db"),
        media_path=str(tmp_dir / "media"),
        mode="standalone",
        log_level="WARNING",
    )
    app = create_app(cfg)
    app_ref.append(app)
    async with TestClient(TestServer(app)) as tc:
        await tc.get("/healthz")
        assert stopped == []
    assert stopped == [1]


async def test_cleanup_ends_sync_work_before_the_database_closes(tmp_dir, monkeypatch):
    """F8: the federation service (the sync streams it serves, the chunk
    drains of the ones it receives) stops first, then the sync page service
    — which those streams and inbound events feed — and both while the
    database still answers."""
    order: list[tuple[str, int]] = []
    app_ref: list[web.Application] = []
    fed_stop = FederationService.stop
    pages_close = SyncPageService.close

    async def _fed_stop(self) -> None:
        await fed_stop(self)
        row = await app_ref[0][K.db_key].fetchone("SELECT 1 AS one")
        order.append(("federation", row["one"]))

    async def _pages_close(self) -> None:
        await pages_close(self)
        row = await app_ref[0][K.db_key].fetchone("SELECT 1 AS one")
        order.append(("pages", row["one"]))

    close_all = FederationTransport.close_all

    async def _close_all(self) -> None:
        await close_all(self)
        order.append(("transport", 1))

    monkeypatch.setattr(FederationService, "stop", _fed_stop)
    monkeypatch.setattr(SyncPageService, "close", _pages_close)
    monkeypatch.setattr(FederationTransport, "close_all", _close_all)
    cfg = Config(
        data_dir=str(tmp_dir),
        db_path=str(tmp_dir / "test.db"),
        media_path=str(tmp_dir / "media"),
        mode="standalone",
        log_level="WARNING",
    )
    app = create_app(cfg)
    app_ref.append(app)
    async with TestClient(TestServer(app)) as tc:
        await tc.get("/healthz")
    # Pages close while the federation stack they send over is up (closed,
    # they start nothing more); then the federation service and the
    # transport — all while the database answers.
    assert order == [("pages", 1), ("federation", 1), ("transport", 1)]


async def test_sync_pages_wire_the_verified_member_fetch(tmp_dir):
    """Sync pages Phase 3: the scheduler's silent-host round reaches the
    page service, which asks member households through the federation
    service and applies verified rows through the sync receiver."""
    cfg = Config(
        data_dir=str(tmp_dir),
        db_path=str(tmp_dir / "test.db"),
        media_path=str(tmp_dir / "media"),
        mode="standalone",
        log_level="WARNING",
    )
    app = create_app(cfg)
    async with TestClient(TestServer(app)):
        pages = app[K.sync_page_service_key]
        scheduler = app[K.space_sync_scheduler_key]
        assert scheduler._host_silent == pages.host_silent
        assert pages._request_round.__name__ == "sync_with"
        assert scheduler._sync_page_have == pages.have_for
        assert pages._apply_verified.__name__ == "apply_verified"
        assert pages._silent.__name__ == "is_silent"
        # A page ahead of its key waits in a hold of its own (never the
        # shared cache the §25.6 chunks park in).
        hold = pages._pending_decrypts
        assert hold is not None and hold is not app[K.pending_decrypts_cache_key]
        assert hold._max == PAGE_KEY_WAIT_MAX


async def test_cleanup_publishes_queued_highlight_events(tmp_dir, monkeypatch):
    """``_on_cleanup`` lets the highlight service publish what it already
    queued (published off the author's lock) before the federation client
    and the database go away."""
    from socialhome.services.highlight_service import HighlightService

    stopped: list[float] = []

    async def _stop(self, timeout: float = 15.0) -> None:
        stopped.append(timeout)

    monkeypatch.setattr(HighlightService, "stop", _stop)
    cfg = Config(
        data_dir=str(tmp_dir),
        db_path=str(tmp_dir / "test.db"),
        media_path=str(tmp_dir / "media"),
        mode="standalone",
        log_level="WARNING",
    )
    app = create_app(cfg)
    async with TestClient(TestServer(app)) as tc:
        await tc.get("/healthz")
        assert stopped == []
    assert stopped == [15.0]


async def test_create_app_without_config_uses_env_defaults():
    """create_app(None) falls back to Config.from_env() — doesn't raise."""
    import os

    with tempfile.TemporaryDirectory() as d:
        os.environ["SH_DATA_DIR"] = d
        os.environ["SH_DB_PATH"] = str(Path(d) / "test.db")
        try:
            app = create_app()
            assert isinstance(app, web.Application)
        finally:
            os.environ.pop("SH_DATA_DIR", None)
            os.environ.pop("SH_DB_PATH", None)


async def test_app_federation_service_wired_into_app(tmp_dir):
    """AppFederationService is registered in the app dict and handlers are live.

    After startup:
    - ``app[app_federation_service_key]`` is an ``AppFederationService``.
    - The federation event registry has handlers for APP_SESSION and APP_MESSAGE
      (registered by ``federation_service.attach_apps(...)``).
    - The FederationTransport was constructed with a non-None app_inbound_handler
      (federation_service._app_inbound_handler bound method).
    """
    from socialhome.app_keys import (
        app_federation_service_key,
        federation_service_key,
        federation_transport_key,
    )
    from socialhome.domain.federation import FederationEventType

    cfg = Config(
        data_dir=str(tmp_dir),
        db_path=str(tmp_dir / "test.db"),
        media_path=str(tmp_dir / "media"),
        mode="standalone",
        log_level="WARNING",
    )
    app = create_app(cfg)
    async with TestClient(TestServer(app)):
        # 1. Service is registered under its key.
        app_fed = app[app_federation_service_key]
        assert isinstance(app_fed, AppFederationService)

        # 2. federation_service event registry has handlers for both event types.
        fed_svc = app[federation_service_key]
        registry = fed_svc._event_registry
        assert registry.handler_count(FederationEventType.APP_SESSION) >= 1, (
            "APP_SESSION handler not registered — attach_apps() not called"
        )
        assert registry.handler_count(FederationEventType.APP_MESSAGE) >= 1, (
            "APP_MESSAGE handler not registered — attach_apps() not called"
        )

        # 3. The transport was built with the binary inbound handler threaded in.
        fed_transport = app[federation_transport_key]
        assert fed_transport._app_inbound_handler is not None, (
            "FederationTransport._app_inbound_handler is None — "
            "app_inbound_handler= kwarg missing from FederationTransport()"
        )


async def test_federation_service_ice_servers_carry_hmac_credentials(tmp_dir):
    """The FederationService's ICE list must be HMAC-credentialled.

    It is not an idle copy: space sync reads it and ships it to the remote
    peer inside ``SPACE_SYNC_OFFER``. Built without ``hmac_user_id`` it
    yields a TURN entry with no username/credential, so we advertise an
    entry coturn will reject and the session quietly drops to HTTPS —
    permanently in standalone, where no HA pull ever replaces the list.

    Pinned against the real ``create_app`` wiring rather than
    ``_default_ice_servers`` directly, because the bug was precisely that
    the call site omitted the argument while the helper was fine.
    """
    from socialhome.app_keys import federation_service_key

    cfg = Config(
        data_dir=str(tmp_dir),
        db_path=str(tmp_dir / "test.db"),
        media_path=str(tmp_dir / "media"),
        mode="standalone",
        log_level="WARNING",
        webrtc_turn_url="turn:turn.example.com:3478",
        webrtc_turn_secret="s3cr3t",
    )
    app = create_app(cfg)
    # ``_wire_federation_stack`` runs from the startup hook, not
    # ``create_app``, so the service only exists once the app is started.
    async with TestClient(TestServer(app)) as tc:
        resp = await tc.get("/healthz")
        assert resp.status == 200
        fed = app[federation_service_key]

    turn = [
        s
        for s in fed._ice_servers
        if any(u.startswith(("turn:", "turns:")) for u in s.get("urls", []))
    ]
    assert turn, "no TURN entry in the federation service's ICE list"
    assert turn[0].get("username"), "TURN entry has no HMAC username"
    assert turn[0].get("credential"), "TURN entry has no HMAC credential"


async def test_standalone_boot_releases_the_ice_prime_gate(tmp_dir):
    """Standalone never pushes an ICE-server list, so ``create_app`` must
    release the transport's first-handshake gate at wiring time. Left closed,
    the first outbound federation send waits out the full prime timeout for
    a list that is never coming.
    """
    from socialhome.app_keys import federation_transport_key

    cfg = Config(
        data_dir=str(tmp_dir),
        db_path=str(tmp_dir / "test.db"),
        media_path=str(tmp_dir / "media"),
        mode="standalone",
        log_level="WARNING",
    )
    app = create_app(cfg)
    async with TestClient(TestServer(app)) as tc:
        resp = await tc.get("/healthz")
        assert resp.status == 200
        transport = app[federation_transport_key]
        assert transport._ice_primed.is_set(), (
            "standalone boot left the ICE-prime gate closed"
        )


async def test_a_peer_that_never_answers_does_not_delay_listening(tmp_dir, monkeypatch):
    """Regression: startup awaited the capabilities announcement (one
    federation send per confirmed peer, RTC offer + inbox POST at 10 s
    each) before aiohttp opened the listen port, so a restarted household
    stayed unreachable for tens of seconds while a paired home was slow.
    The announcement now runs in the background; the site starts at once.
    """
    from socialhome.infrastructure import startup_announcer
    from socialhome.services.capabilities_outbound import CapabilitiesOutbound

    monkeypatch.setattr(startup_announcer, "STOP_TIMEOUT_S", 0.05)
    announcing = asyncio.Event()

    async def _silent_peer(self):
        announcing.set()
        await asyncio.Event().wait()  # the peer never answers

    monkeypatch.setattr(CapabilitiesOutbound, "publish", _silent_peer)
    cfg = Config(
        data_dir=str(tmp_dir),
        db_path=str(tmp_dir / "test.db"),
        media_path=str(tmp_dir / "media"),
        mode="standalone",
        log_level="WARNING",
    )
    app = create_app(cfg)
    client = TestClient(TestServer(app))
    await asyncio.wait_for(client.start_server(), timeout=10.0)
    try:
        resp = await client.get("/healthz")
        assert resp.status == 200
        await asyncio.wait_for(announcing.wait(), timeout=5.0)
    finally:
        await asyncio.wait_for(client.close(), timeout=10.0)


async def test_the_protection_reconcile_does_not_delay_listening(tmp_dir, monkeypatch):
    """Final review N4: the §CP.F3 step-out at startup leaves groups and
    hangs up calls, each a live federation send per household (RTC offer +
    inbox POST, 10 s each). It runs among the background startup steps, so
    a silent peer does not hold the listen port shut."""
    from socialhome.infrastructure import startup_announcer

    monkeypatch.setattr(startup_announcer, "STOP_TIMEOUT_S", 0.05)
    reconciling = asyncio.Event()

    async def _silent_peer(self):
        reconciling.set()
        await asyncio.Event().wait()  # the peer never answers

    monkeypatch.setattr(ChildProtectionService, "reconcile_on_startup", _silent_peer)
    cfg = Config(
        data_dir=str(tmp_dir),
        db_path=str(tmp_dir / "test.db"),
        media_path=str(tmp_dir / "media"),
        mode="standalone",
        log_level="WARNING",
    )
    client = TestClient(TestServer(create_app(cfg)))
    await asyncio.wait_for(client.start_server(), timeout=10.0)
    try:
        resp = await client.get("/healthz")
        assert resp.status == 200
        await asyncio.wait_for(reconciling.wait(), timeout=5.0)
    finally:
        await asyncio.wait_for(client.close(), timeout=10.0)


def test_map_tile_user_agent_identifies_the_app_and_a_contact():
    """The tile ``User-Agent`` must name the app AND a reachable contact.

    This string is the entire reason the tile proxy exists: the OSMF
    policy blocks requests that don't identify themselves, and a browser
    cannot send the header at all. Strip the contact and OSM can start
    403ing us again — which looks like "every map went grey", the bug
    this whole path was built to fix. So it is pinned here rather than
    left as an incidental f-string.
    """
    assert MAP_TILE_USER_AGENT.startswith(f"SocialHome/{__version__} ")
    assert "@social-home.io" in MAP_TILE_USER_AGENT


async def test_gfs_connect_hook_heals_the_space_pins(tmp_dir):
    """F4b: the GFS-WS (re)connect hook runs the bulk reconcile — the
    space-pin heal among it. No space-keyed seat is taken there any more."""
    from unittest.mock import AsyncMock, patch

    from socialhome.app_keys import gfs_ws_supervisor_key
    from socialhome.services.gfs_connection_service import GfsConnectionService

    cfg = Config(
        data_dir=str(tmp_dir),
        db_path=str(tmp_dir / "test.db"),
        media_path=str(tmp_dir / "media"),
        mode="standalone",
        log_level="WARNING",
    )
    app = create_app(cfg)
    async with TestClient(TestServer(app)):
        on_connected = app[gfs_ws_supervisor_key]._on_connected
        assert on_connected is not None
        with patch.object(
            GfsConnectionService, "heal_space_pins", new_callable=AsyncMock
        ) as heal:
            await on_connected("gfs-1")
        heal.assert_awaited_once_with("gfs-1")


# ── GFS relay fan-out dispatch (identity-free frame) ──────────────────────


def _relay_frame(event_type: str) -> dict:
    """A legacy space-keyed relay frame (names a space, no channel)."""
    return {
        "type": "relay",
        "space_id": "sp-1",
        "event_type": event_type,
        "payload": {"space_id": "sp-1"},
    }


@pytest.mark.parametrize(
    "event_type",
    [
        "space_post_public",
        "space_item",
        "space_subscriber_key_handoff",
        "space_author_profiles_bundle",
        "some_other_event",
    ],
)
async def test_gfs_relay_drops_every_space_keyed_frame(event_type, caplog):
    """v_96 — the only GFS-borne space content is the opaque channel. A
    space-keyed frame from a GFS still running the legacy code (a post, a
    member item, a key handoff, a profiles bundle, anything else) reaches no
    consumer, is logged at DEBUG only, and never names its space."""
    caplog.set_level(logging.DEBUG, logger="socialhome")
    channels = _RecordingChannels()
    await dispatch_gfs_relay_frame(
        _relay_frame(event_type),
        gfs_channels=channels,  # type: ignore[arg-type]
    )
    assert channels.frames == []
    assert not [r for r in caplog.records if r.levelno > logging.DEBUG]
    assert not [r for r in caplog.records if "sp-1" in r.getMessage()]


class _RecordingChannels:
    def __init__(self) -> None:
        self.frames: list[dict] = []

    async def handle_frame(self, frame: dict) -> None:
        self.frames.append(frame)


async def test_gfs_relay_routes_a_private_channel_frame_to_the_channel_service():
    """v_51: a channel frame names no space — only the channel service
    (which maps it) takes it."""
    channels = _RecordingChannels()
    frame = {
        "type": "relay",
        "channel_id": "a" * 32,
        "event_type": "space_item",
        "epoch": 3,
        "payload": "ct",
    }
    await dispatch_gfs_relay_frame(
        frame,
        gfs_channels=channels,  # type: ignore[arg-type]
    )
    assert channels.frames == [frame]
    # Without a channel service it is dropped.
    await dispatch_gfs_relay_frame(frame)


def _channel_frame(channel_id: str = "a" * 32) -> dict:
    return {
        "type": "relay",
        "channel_id": channel_id,
        "event_type": "space_item",
        "epoch": 3,
        "payload": "ct",
    }


async def test_gfs_channel_frames_over_the_per_channel_budget_are_dropped(caplog):
    """F5-c: before any decrypt / verify, a channel spends a budget on the
    federation inbound limiter keyed by its id — past it the frame is
    dropped (one WARNING a minute) and other channels are unaffected."""
    caplog.set_level(logging.WARNING, logger="socialhome")
    channels, limiter = _RecordingChannels(), RateLimiter()
    for _ in range(GFS_CHANNEL_FRAMES_PER_MINUTE + 5):
        await dispatch_gfs_relay_frame(
            _channel_frame(),
            gfs_channels=channels,  # type: ignore[arg-type]
            inbound_limiter=limiter,
        )
    assert len(channels.frames) == GFS_CHANNEL_FRAMES_PER_MINUTE
    # v_97 — a GFS admits 1 200 a minute into a channel; a ring fetch
    # pages 1 500 a minute.
    assert GFS_CHANNEL_FRAMES_PER_MINUTE == 3_000
    warned = [r for r in caplog.records if "over budget" in r.getMessage()]
    assert len(warned) == 1 and warned[0].levelno == logging.WARNING
    await dispatch_gfs_relay_frame(
        _channel_frame("b" * 32),
        gfs_channels=channels,  # type: ignore[arg-type]
        inbound_limiter=limiter,
    )
    assert channels.frames[-1]["channel_id"] == "b" * 32


async def test_gfs_channel_frames_share_a_household_wide_budget():
    """Invented channel ids each get a fresh per-channel budget, so the
    household-wide one bounds them all — and the per-channel keys they mint."""
    channels, limiter = _RecordingChannels(), RateLimiter()
    for i in range(GFS_CHANNEL_FRAMES_PER_MINUTE_ALL + 10):
        await dispatch_gfs_relay_frame(
            _channel_frame(f"{i:032x}"),
            gfs_channels=channels,  # type: ignore[arg-type]
            inbound_limiter=limiter,
        )
    assert len(channels.frames) == GFS_CHANNEL_FRAMES_PER_MINUTE_ALL
    assert limiter.key_count <= GFS_CHANNEL_FRAMES_PER_MINUTE_ALL + 2


async def test_a_malformed_channel_id_makes_no_budget_key():
    """A channel id that is not 32 lowercase hex never becomes a limiter key
    (a hostile GFS could otherwise pin arbitrarily large keys) and is not
    handed on."""
    channels, limiter = _RecordingChannels(), RateLimiter()
    for bad in ("*", "x" * 100_000, "A" * 32):
        await dispatch_gfs_relay_frame(
            _channel_frame(bad),
            gfs_channels=channels,  # type: ignore[arg-type]
            inbound_limiter=limiter,
        )
    assert channels.frames == []
    assert limiter.key_count == 0


async def test_gfs_channel_budget_sweeps_idle_channel_keys():
    clock = [0.0]
    limiter = RateLimiter(monotonic=lambda: clock[0])
    channels = _RecordingChannels()
    for i in range(GFS_CHANNEL_BUDGET_SWEEP_AT + 1):
        limiter.is_allowed(f"gfs_channel:{i:032x}", limit=1, window_s=60)
    limiter.is_allowed("peer:keep", limit=1, window_s=3600)
    clock[0] = 120.0
    await dispatch_gfs_relay_frame(
        _channel_frame(),
        gfs_channels=channels,  # type: ignore[arg-type]
        inbound_limiter=limiter,
    )
    assert len(channels.frames) == 1
    # Only the idle channel keys went; the fresh ones and other keys stay.
    assert limiter.key_count <= 4


async def test_gfs_relay_never_logs_an_outer_from_instance(caplog):
    """A legacy GFS may still ship ``from_instance``. It is a household
    identity the GFS is not supposed to know — it must reach no log line,
    on a channel frame or a dropped space-keyed one."""
    caplog.set_level(logging.DEBUG, logger="socialhome")
    channels = _RecordingChannels()
    for frame in (_relay_frame("space_post_public"), _channel_frame()):
        frame["from_instance"] = "victim.home"
        await dispatch_gfs_relay_frame(
            frame,
            gfs_channels=channels,  # type: ignore[arg-type]
        )
    assert len(channels.frames) == 1
    leaked = [
        r.getMessage()
        for r in caplog.records
        if r.name.startswith("socialhome") and "victim.home" in r.getMessage()
    ]
    assert leaked == []


async def test_gfs_relay_is_a_noop_without_consumers():
    """Before the crypto-dependent consumers are built they are ``None`` —
    a frame arriving then must not raise."""
    await dispatch_gfs_relay_frame(_relay_frame("space_post_public"))
    await dispatch_gfs_relay_frame(_channel_frame())


@pytest.mark.parametrize("url", ["", "   "])
def test_empty_apps_catalog_url_turns_the_catalog_off(tmp_path, url):
    """``apps_catalog_url = ""`` is documented as "disables catalog" — no
    catalog service, rather than one that fetches an empty URL (a 500)."""
    cfg = Config(data_dir=str(tmp_path), apps_catalog_url=url)
    assert _build_app_catalog(cfg) is None


def test_apps_catalog_url_builds_the_catalog(tmp_path):
    cfg = Config(data_dir=str(tmp_path), apps_catalog_url=" https://x.test/c.json ")
    catalog = _build_app_catalog(cfg)
    assert catalog is not None
    assert catalog._catalog_url == "https://x.test/c.json"


def test_build_link_previews_wires_the_guarded_fetcher(tmp_path):
    """The link preview builder uses the SSRF-guarded fetcher, the household
    preferences (admin switch) and the configured media dir."""
    cfg = Config(data_dir=str(tmp_path), media_path=str(tmp_path / "media"))
    prefs = object()
    svc = _build_link_previews(cfg, prefs)  # type: ignore[arg-type]
    assert isinstance(svc._fetcher, OutboundFetcher)
    assert svc._preferences is prefs
    assert svc._media_dir == tmp_path / "media"


async def test_gfs_publishes_ride_a_cookie_less_session(tmp_dir):
    """Anonymous publishes and their retries use their own session with no cookie
    jar, so a sticky load-balancer cookie set on the household's
    authenticated GFS calls can never link an anonymous publish back to it."""
    cfg = Config(
        data_dir=str(tmp_dir),
        db_path=str(tmp_dir / "test.db"),
        media_path=str(tmp_dir / "media"),
        mode="standalone",
        log_level="WARNING",
    )
    app = create_app(cfg)
    async with TestClient(TestServer(app)) as tc:
        await tc.get("/healthz")
        publish = app[gfs_connection_service_key].publish_client()
        assert publish is not None
        assert publish is not app[http_session_key]
        assert publish.config.cookie_jar is False
        assert publish.is_closed is False
    assert publish.is_closed is True


async def test_gfs_sends_reach_every_server_on_the_owners_list(tmp_dir):
    """v_57: the connection service resolves send targets from the owner's
    signed GFS list (the selection service's member read side), and a server
    on it we never joined is reached through the address-pinned session."""
    cfg = Config(
        data_dir=str(tmp_dir),
        db_path=str(tmp_dir / "test.db"),
        media_path=str(tmp_dir / "media"),
        mode="standalone",
        log_level="WARNING",
    )
    app = create_app(cfg)
    svc = app[gfs_connection_service_key]
    assert svc._member_servers is not None
    assert svc._member_servers.__name__ == "member_servers"
    assert svc._listing_sessions is open_pinned_session


# ─── GFS relay tier wiring ───────────────────────────────────────────────


async def test_gfs_route_resolver_maps_routes_to_active_connection_urls(tmp_dir):
    db = AsyncDatabase(tmp_dir / "routes.db", batch_timeout_ms=10)
    await db.startup()
    try:
        fed_repo = SqliteFederationRepo(db)
        gfs_repo = SqliteGfsConnectionRepo(db)
        await fed_repo.save_instance(
            RemoteInstance(
                id="peer-1",
                display_name="Peer",
                remote_identity_pk="aa" * 32,
                key_self_to_remote="k1",
                key_remote_to_self="k2",
                remote_inbox_url="",
                local_inbox_id="inbox-peer-1",
                source=InstanceSource.MANUAL,
            ),
        )
        for gfs_id, status in (
            ("gfs-a", "active"),
            ("gfs-b", "suspended"),
            ("gfs-c", "active"),
        ):
            await gfs_repo.save(
                GfsConnection(
                    id=gfs_id,
                    gfs_instance_id=f"gi-{gfs_id}",
                    display_name=gfs_id,
                    public_key="pk",
                    inbox_url=f"https://{gfs_id}.example.org",
                    status=status,
                    paired_at="2026-01-01T00:00:00+00:00",
                ),
            )
        await fed_repo.upsert_gfs_route("peer-1", "gfs-c", now="2026-01-01")
        await fed_repo.upsert_gfs_route("peer-1", "gfs-b", now="2026-01-02")
        await fed_repo.upsert_gfs_route("peer-1", "gfs-a", now="2026-01-03")

        resolve = _build_gfs_route_resolver(
            federation_repo=fed_repo,
            gfs_connection_repo=gfs_repo,
        )

        # Route order kept; the suspended connection dropped.
        assert await resolve("peer-1") == [
            "https://gfs-c.example.org",
            "https://gfs-a.example.org",
        ]
        assert await resolve("nobody") == []
    finally:
        await db.shutdown()


def test_build_outbox_processor_hands_its_wake_to_the_federation_service():
    """v_91: the outbox is the only multi sender — a broadcast that queued
    a multi payload wakes it — and it groups rows with the moderation
    check (unwired here: ``None``)."""

    class _Fed:
        wake = None
        still_wanted = None

        def attach_outbox_wake(self, wake, *, still_wanted=None, space_changed=None):
            self.wake = wake
            self.still_wanted = still_wanted
            self.space_changed = space_changed

    class _Unpair:
        async def sweep_tombstones(self):
            return 0

    fed = _Fed()
    app = web.Application()
    processor = _build_outbox_processor(
        app,
        object(),
        fed,  # type: ignore[arg-type]
        object(),
        _Unpair(),  # type: ignore[arg-type]
    )
    assert fed.wake == processor.wake
    assert processor._multi is fed
    assert fed.still_wanted is not None and fed.still_wanted() is None
    # The sync status hears of each queued / delivered space row once it
    # is wired; before that (or without it) the hook does nothing.
    assert fed.space_changed is processor._space_changed
    fed.space_changed("sp")

    class _Status:
        def __init__(self) -> None:
            self.changed: list[str] = []

        def outbox_changed(self, space_id: str) -> None:
            self.changed.append(space_id)

    status = _Status()
    app[K.space_sync_status_key] = status
    fed.space_changed("sp")
    assert status.changed == ["sp"]


def test_build_gfs_relay_inbound_returns_the_service():
    svc = _build_gfs_relay_inbound(
        federation_service=object(),  # type: ignore[arg-type]
        keywrap_private_key=b"k" * 32,
        invite_coordinator=object(),  # type: ignore[arg-type]
        gfs_connection_repo=object(),  # type: ignore[arg-type]
        rate_limiter=None,  # type: ignore[arg-type]
    )
    assert isinstance(svc, GfsRelayInbound)


def test_build_gfs_route_discovery_registers_the_handlers_and_a_scheduler():
    class _Fed:
        _event_registry = EventDispatchRegistry()

    class _GfsService:
        async def envelope_relay_supported(self, conn) -> bool:
            return True

    fed = _Fed()
    svc, sched = _build_gfs_route_discovery(
        federation_service=fed,  # type: ignore[arg-type]
        federation_repo=object(),  # type: ignore[arg-type]
        gfs_connection_repo=object(),  # type: ignore[arg-type]
        gfs_connection_service=_GfsService(),  # type: ignore[arg-type]
    )
    assert isinstance(svc, GfsRouteDiscoveryService)
    assert isinstance(sched, GfsRouteDiscoveryScheduler)
    for et in (
        FederationEventType.GFS_RELAY_PROBE,
        FederationEventType.GFS_RELAY_PROBE_ACK,
    ):
        assert fed._event_registry.handler_count(et) == 1


async def test_a_gfs_connect_triggers_a_route_discovery_round(cfg, monkeypatch):
    """The supervisor's ``on_connected`` hook asks the route-discovery
    scheduler for an early (coalesced) round, before the slower self-heals,
    so a failing heal never swallows it."""
    from socialhome.app_keys import (
        gfs_route_discovery_scheduler_key,
        gfs_ws_supervisor_key,
    )

    app = create_app(cfg)
    async with TestClient(TestServer(app)):
        sched = app[gfs_route_discovery_scheduler_key]
        assert isinstance(sched, GfsRouteDiscoveryScheduler)
        calls: list[None] = []
        monkeypatch.setattr(
            GfsRouteDiscoveryScheduler, "trigger", lambda _self: calls.append(None)
        )
        on_connected = app[gfs_ws_supervisor_key]._on_connected
        await on_connected("no-such-gfs")
        assert calls == [None]


async def test_pairing_gfs_reach_is_wired_with_our_keywrap_key(cfg):
    """Pairing codes with a GFS reach need the coordinator to know our own
    key-wrap key + binding signature (never a fresh key) and to hand a
    freshly confirmed pair to route discovery."""
    app = create_app(cfg)
    async with TestClient(TestServer(app)):
        reach = app[K.federation_service_key]._pairing._gfs_reach
        assert isinstance(reach, PairingGfsReach)
        fields = reach.own_keywrap_fields()
        assert fields["keywrap_pk"] == app[K.instance_keywrap_public_key_key].hex()
        assert fields["keywrap_sig"] == app[K.instance_keywrap_sig_key]
        assert reach._probe_peer == app[K.gfs_route_discovery_key].probe_peer


# ── Household dashboard listener (own port) ─────────────────────────────


def _free_dashboard_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


async def _seed_enabled_dashboard(db_path: str, port: int) -> None:
    """Store dashboard settings as enabled (password set) before startup."""
    db = AsyncDatabase(db_path)
    await db.startup()
    try:
        repo = SqliteInstanceConfigRepo(db)
        await repo.set("dashboard.password_hash", hash_password("correct horse"))
        await repo.set(
            "dashboard.settings", json.dumps({"enabled": True, "port": port})
        )
    finally:
        await db.shutdown()


def _dashboard_cfg(tmp_dir) -> Config:
    return Config(
        data_dir=str(tmp_dir),
        db_path=str(tmp_dir / "test.db"),
        media_path=str(tmp_dir / "media"),
        mode="standalone",
        log_level="WARNING",
        listen_host="127.0.0.1",
    )


async def test_enabled_dashboard_listens_after_startup_and_stops_on_cleanup(
    tmp_dir,
):
    port = _free_dashboard_port()
    cfg = _dashboard_cfg(tmp_dir)
    await _seed_enabled_dashboard(cfg.db_path, port)
    app = create_app(cfg)
    async with TestClient(TestServer(app)):
        assert app[K.dashboard_server_key].running_port == port
        async with (
            aiohttp.ClientSession() as session,
            session.get(f"http://127.0.0.1:{port}/healthz") as resp,
        ):
            assert resp.status == 200
            assert await resp.text() == "ok"
    assert app[K.dashboard_server_key].running_port is None
    async with aiohttp.ClientSession() as session:
        with pytest.raises(aiohttp.ClientConnectionError):
            await session.get(f"http://127.0.0.1:{port}/healthz")


async def test_enabled_dashboard_is_announced_and_withdrawn(tmp_dir):
    """Standalone has ``MDNS_ADVERTISE``: the listener announces its port
    under an id from the identity seed (attached at identity bootstrap) and withdraws
    the announcement on cleanup."""
    port = _free_dashboard_port()
    cfg = _dashboard_cfg(tmp_dir)
    await _seed_enabled_dashboard(cfg.db_path, port)
    with (
        patch.object(DisplayAdvertiser, "advertise", AsyncMock()) as advertise,
        patch.object(DisplayAdvertiser, "withdraw", AsyncMock()) as withdraw,
    ):
        app = create_app(cfg)
        async with TestClient(TestServer(app)):
            advertiser = app[K.dashboard_server_key]._advertiser
            assert isinstance(advertiser, DisplayAdvertiser)
            # Derived from the secret seed, never from the public instance id.
            assert advertiser._short_id == display_short_id(
                app[K.instance_signing_key_key]
            )
            advertise.assert_awaited_once_with(port)
            withdraw.assert_not_awaited()
        withdraw.assert_awaited_once_with()


async def test_dashboard_without_mdns_capability_has_no_advertiser(tmp_dir):
    caps = frozenset({Capability.PASSWORD_AUTH})
    with patch.object(StandaloneAdapter, "capabilities", property(lambda _s: caps)):
        app = create_app(_dashboard_cfg(tmp_dir))
    assert app[K.dashboard_server_key]._advertiser is None


async def test_disabled_dashboard_does_not_listen(tmp_dir):
    app = create_app(_dashboard_cfg(tmp_dir))
    async with TestClient(TestServer(app)):
        assert app[K.dashboard_server_key].running_port is None


async def test_busy_dashboard_port_does_not_stop_the_main_app(tmp_dir, caplog):
    cfg = _dashboard_cfg(tmp_dir)
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as blocker:
        blocker.bind(("127.0.0.1", 0))
        blocker.listen()
        port = blocker.getsockname()[1]
        await _seed_enabled_dashboard(cfg.db_path, port)
        app = create_app(cfg)
        with caplog.at_level(logging.WARNING):
            async with TestClient(TestServer(app)) as tc:
                resp = await tc.get("/healthz")
                assert resp.status == 200
                assert app[K.dashboard_server_key].running_port is None
    assert "household dashboard" in caplog.text


class _PeerTransport:
    def __init__(self, ip: str) -> None:
        self._ip = ip

    def get_extra_info(self, name: str, default=None):
        return (self._ip, 1234) if name == "peername" else default

    def is_closing(self) -> bool:
        return False


async def _signed_get(mw, path: str, ip: str) -> int:
    request = make_mocked_request("GET", path, transport=_PeerTransport(ip))
    request[USER_KEY] = type("Ctx", (), {"user_id": SIGNED_URL_PRINCIPAL})()

    async def handler(_req):
        return web.Response(status=200)

    return (await mw(request, handler)).status


@pytest.mark.parametrize(
    "path",
    [
        "/api/users/u1/picture",
        "/api/media/abc.webp",
        "/api/spaces/s1/members/u1/picture",
        "/api/spaces/s1/authors/u1/picture",
        "/api/spaces/s1/cover",
        "/api/spaces/s1/icon",
    ],
)
async def test_signed_media_gets_have_their_own_per_client_limit(path, tmp_path):
    """Regression (F2): signed ``<img>`` fetches shared one household-wide
    60/min bucket per path family. Each signed media family now has its
    own looser rule, per client address."""
    assert SIGNED_MEDIA_GET_LIMIT == (600, 60)
    assert len(SIGNED_MEDIA_GET_RULES) == 6
    _, _, rate_mw, _ = _build_middleware(
        Config(data_dir=str(tmp_path), db_path=str(tmp_path / "x.db")), RateLimiter()
    )
    for _ in range(600):
        assert await _signed_get(rate_mw, path, "10.0.0.1") == 200
    assert await _signed_get(rate_mw, path, "10.0.0.1") == 429
    # Another device in the house is unaffected.
    assert await _signed_get(rate_mw, path, "10.0.0.2") == 200


async def _admin_call(mw, method: str, path: str) -> int:
    request = make_mocked_request(method, path)
    request[USER_KEY] = type("Ctx", (), {"user_id": "admin-1"})()

    async def handler(_req):
        return web.Response(status=200)

    return (await mw(request, handler)).status


async def test_pairing_handshakes_allow_a_room_of_households(tmp_path):
    """Regression (community event): every pairing handshake shared 5 / min
    per admin, so pairing a third household in a row 429'd mid-handshake.
    The admin-only, authenticated handshakes now get 30 / min."""
    _, _, rate_mw, _ = _build_middleware(
        Config(data_dir=str(tmp_path), db_path=str(tmp_path / "x.db")), RateLimiter()
    )
    steps = ["/api/pairing/initiate", "/api/pairing/accept", "/api/pairing/confirm"]
    for i in range(30):
        assert await _admin_call(rate_mw, "POST", steps[i % 3]) == 200
    assert await _admin_call(rate_mw, "POST", "/api/pairing/confirm") == 429


async def test_pairing_inbox_reads_have_their_own_bucket(tmp_path):
    """The read-only inbox lists (auto-pair and relay requests) refetch on
    WS events; they must neither spend nor be starved by the handshakes."""
    _, _, rate_mw, _ = _build_middleware(
        Config(data_dir=str(tmp_path), db_path=str(tmp_path / "x.db")), RateLimiter()
    )
    for _ in range(30):
        assert await _admin_call(rate_mw, "POST", "/api/pairing/initiate") == 200
    assert await _admin_call(rate_mw, "POST", "/api/pairing/initiate") == 429
    lists = ["/api/pairing/auto-pair-requests", "/api/pairing/relay-requests"]
    for i in range(30):
        assert await _admin_call(rate_mw, "GET", lists[i % 2]) == 200
    assert await _admin_call(rate_mw, "GET", lists[0]) == 429
    # Approving from the inbox is a handshake step, not a read.
    assert (
        await _admin_call(rate_mw, "POST", "/api/pairing/auto-pair-requests/r1/approve")
        == 429
    )
    # Connection management keeps its own bucket too.
    assert await _admin_call(rate_mw, "GET", "/api/pairing/connections") == 200


async def test_gfs_picture_proxy_limit_stays_household_wide(tmp_path):
    """Every GFS-proxied avatar is an upstream fetch, so its signed-URL
    bucket is shared across clients — a leaked URL can't multiply it."""
    _, _, rate_mw, _ = _build_middleware(
        Config(data_dir=str(tmp_path), db_path=str(tmp_path / "x.db")), RateLimiter()
    )
    path = "/api/gfs/g1/moments/users/u1/picture"
    for i in range(300):
        assert await _signed_get(rate_mw, path, f"10.0.{i // 250}.{i % 250}") == 200
    assert await _signed_get(rate_mw, path, "10.9.9.9") == 429


async def test_page_files_reach_the_host_unless_a_link_seat_lacks_upload_rights():
    """v_82: only a household seated from an invite link (the host is a GFS
    relay reader to it) needs a GFS upload authorization to hand a page's
    new files over; the host itself and paired / mesh members always can."""
    from socialhome.services.page_conflict_service import PageMode

    class _Conflicts:
        def __init__(self, mode):
            self.mode_ = mode

        async def mode(self, space_id):
            return self.mode_, "host"

    class _Uploader:
        def __init__(self, reader, can, frames, cache_only=False):
            self.reader, self.can, self.frames = reader, can, frames
            self.only = cache_only

        async def cache_only(self, space_id, iid):
            return self.only

        async def is_relay_reader(self, iid):
            return self.reader

        async def takes_relay_frames(self, iid):
            return self.frames

        async def can_upload(self, space_id):
            return self.can

    async def _check(mode, reader, can, frames=False, cache_only=False):
        reach = _build_page_files_reach_host(
            _Conflicts(mode), _Uploader(reader, can, frames, cache_only)
        )
        return await reach("sp")

    # v_97 — a cache-only host: described and queued (waits for a grant).
    assert await _check(PageMode.MEMBER, True, False, cache_only=True)

    assert await _check(PageMode.HOST, True, False)
    assert await _check(PageMode.MEMBER, False, False)
    assert await _check(PageMode.MEMBER, True, True)
    # A host behind a GFS that takes binary relay frames (v_87) gets the
    # files pushed, like from any member: no upload authorization needed.
    assert await _check(PageMode.MEMBER, True, False, frames=True)
    # Only a host that cannot take the push (v_80 seat, a GFS without
    # ``envelope_media``) still needs the GFS cache.
    assert not await _check(PageMode.MEMBER, True, False)


async def test_space_media_wanted_is_wired_both_ways(cfg):
    """v_92: the media route's requester sits under its key, the provider
    answers ``SPACE_MEDIA_WANTED``, and the v_87 refill bridge is gone."""
    app = create_app(cfg)
    async with TestClient(TestServer(app)):
        assert isinstance(app[K.space_media_wanted_key], SpaceMediaWanted)
        registry = app[K.federation_service_key]._event_registry
        assert registry.handler_count(FederationEventType.SPACE_MEDIA_WANTED) == 1
    assert not hasattr(K, "relay_media_refill_key")


async def test_a_host_that_missed_a_members_picture_asks_for_it_without_a_view(
    cfg,
):
    """The whole household, real repositories: d posted a picture while this
    host was down for longer than the mesh keeps a chunk — the push is gone,
    nobody was told. The host is back; a verified space event arrives (the
    sync that brings d's row) and the federation dispatch marks the space.
    The file check finds the row's picture missing and sends d's household
    one ``SPACE_MEDIA_WANTED`` — no view involved."""
    app = create_app(cfg)
    async with TestClient(TestServer(app)):
        db = app[K.db_key]
        fed = app[K.federation_service_key]
        own = fed._own_instance_id
        spaces = app[K.space_repo_key]
        seats = app[K.space_remote_member_repo_key]
        await db.enqueue(
            "INSERT INTO users(username, user_id, display_name) VALUES('me','u-me','M')"
        )
        await spaces.save(
            Space(
                id="sp-h",
                name="S",
                owner_instance_id=own,
                owner_username="me",
                identity_public_key="aa" * 32,
                config_sequence=1,
                features=SpaceFeatures(),
                space_type=SpaceType.PRIVATE,
                join_mode=JoinMode.INVITE_ONLY,
            )
        )
        await spaces.save_member(
            SpaceMember(space_id="sp-h", user_id="u-me", role="owner", joined_at="t")
        )
        await seats.add(
            space_id="sp-h",
            instance_id="hh-d",
            user_id="u-d",
            user_pk=None,
            display_name="D",
            role="member",
        )
        name = space_content_media_name("sp-h", "ab" * 32, "p.webp")
        await db.enqueue(
            "INSERT INTO space_posts(id, space_id, author, type, media_url) "
            "VALUES('p1', 'sp-h', 'u-d', 'image', ?)",
            (f"api/media/{name}",),
        )
        sent: list[tuple[str, FederationEventType, dict]] = []

        reply_keys: list[dict] = []

        async def _send(*, to_instance_id, event_type, payload, space_id=None):
            if event_type is not FederationEventType.SPACE_MEDIA_WANTED:
                # v_98 — the dial to a member we hold no row for (its RTC
                # signalling) rides the same mesh path; not asserted here.
                return DeliveryResult(instance_id=to_instance_id, ok=True)
            payload = dict(payload)
            # v_98 — a holder we hold no row for answers under the reply
            # key the request carries.
            reply_keys.append(payload.pop("reply_key", None))
            sent.append((to_instance_id, event_type, payload))
            return DeliveryResult(instance_id=to_instance_id, ok=True)

        wanted = app[K.space_media_wanted_key]
        wanted._apply_grace_s = 0.0
        with (
            # Slotted: patched on the class (an unbound mock, kwargs only).
            patch.object(
                type(fed), "send_with_mesh_fallback", AsyncMock(side_effect=_send)
            ),
            patch.object(
                type(fed), "space_member_supports", AsyncMock(return_value=True)
            ),
        ):
            await fed._dispatch_event(
                FederationEvent(
                    msg_id="m1",
                    event_type=FederationEventType.SPACE_SYNC_COMPLETE,
                    from_instance="hh-d",
                    to_instance=own,
                    timestamp="2026-11-12T00:00:00+00:00",
                    payload={},
                    space_id="sp-h",
                )
            )
            await wanted.drain()
        assert sent == [
            (
                "hh-d",
                FederationEventType.SPACE_MEDIA_WANTED,
                {"space_id": "sp-h", "files": [{"item": "p1", "name": name}]},
            )
        ]
        assert [k and k["suite"] for k in reply_keys] == ["x25519-hkdf-sha256-v1"]


async def test_the_boot_row_marks_are_taken_before_any_inbound_starts(
    tmp_dir, monkeypatch
):
    """v_92 — a helper resume counts only rows stored before this process
    started: the marks are read before the GFS mailboxes or the GFS
    websockets can store anything queued while we were down."""
    from socialhome.federation.sync.space.scheduler import SpaceSyncScheduler
    from socialhome.infrastructure.gfs_ws_supervisor import GfsWebSocketSupervisor
    from socialhome.repositories.space_post_repo import SqliteSpacePostRepo
    from socialhome.services.gfs_mailbox_service import GfsMailboxService

    order: list[str] = []
    set_marks: list[tuple[int, int]] = []
    real_marks = SqliteSpacePostRepo.row_marks
    real_set = SpaceSyncScheduler.set_row_marks
    real_mailboxes = GfsMailboxService.start
    real_ws = GfsWebSocketSupervisor.start

    async def _marks(self):
        order.append("marks")
        return await real_marks(self)

    def _set(self, marks):
        set_marks.append(marks)
        real_set(self, marks)

    async def _mailboxes(self):
        order.append("mailboxes")
        await real_mailboxes(self)

    async def _ws(self):
        order.append("gfs-ws")
        await real_ws(self)

    monkeypatch.setattr(SqliteSpacePostRepo, "row_marks", _marks)
    monkeypatch.setattr(SpaceSyncScheduler, "set_row_marks", _set)
    monkeypatch.setattr(GfsMailboxService, "start", _mailboxes)
    monkeypatch.setattr(GfsWebSocketSupervisor, "start", _ws)
    cfg = Config(
        data_dir=str(tmp_dir),
        db_path=str(tmp_dir / "test.db"),
        media_path=str(tmp_dir / "media"),
        mode="standalone",
        log_level="WARNING",
    )
    app = create_app(cfg)
    async with TestClient(TestServer(app)):
        pass
    assert order[0] == "marks"
    assert {"mailboxes", "gfs-ws"} <= set(order)
    assert set_marks == [(0, 0)]  # a fresh database: nothing stored yet


async def test_a_failed_boot_marks_read_sets_none(tmp_dir, monkeypatch):
    """The read failing at startup leaves the scheduler without marks, so
    it asks no helper (it never runs a resume with no cut)."""
    from socialhome.app_keys import space_sync_scheduler_key
    from socialhome.repositories.space_post_repo import SqliteSpacePostRepo

    async def _broken(self):
        raise RuntimeError("db gone")

    monkeypatch.setattr(SqliteSpacePostRepo, "row_marks", _broken)
    cfg = Config(
        data_dir=str(tmp_dir),
        db_path=str(tmp_dir / "test.db"),
        media_path=str(tmp_dir / "media"),
        mode="standalone",
        log_level="WARNING",
    )
    app = create_app(cfg)
    async with TestClient(TestServer(app)):
        assert app[space_sync_scheduler_key]._row_marks is None


# ─── Community-scale SPA traffic (Bazaar, home corner, posts, ingress) ──


def _mw(tmp_path, capabilities=frozenset()):
    _, _, rate_mw, _ = _build_middleware(
        Config(data_dir=str(tmp_path), db_path=str(tmp_path / "x.db")),
        RateLimiter(),
        capabilities=capabilities,
    )
    return rate_mw


async def _user_req(mw, method: str, path: str, user_id: str = "u1") -> int:
    request = make_mocked_request(method, path, transport=_PeerTransport("10.0.0.1"))
    request[USER_KEY] = type("Ctx", (), {"user_id": user_id})()

    async def handler(_req):
        return web.Response(status=200)

    return (await mw(request, handler)).status


async def test_bazaar_reads_get_300_a_minute_and_writes_stay_at_60(tmp_path):
    """A feed of listings reads each one; the 60/min default 429'd at 20
    cards. Reads get 300/min per person; bids, offers, saves stay at 60."""
    mw = _mw(tmp_path)
    paths = ["/api/bazaar", "/api/bazaar/p1", "/api/bazaar/p1/bids"]
    for i in range(300):
        assert await _user_req(mw, "GET", paths[i % 3]) == 200
    assert await _user_req(mw, "GET", "/api/bazaar/p2") == 429
    for _ in range(60):
        assert await _user_req(mw, "POST", "/api/bazaar/p1/bids") == 200
    assert await _user_req(mw, "POST", "/api/bazaar/p1/offers") == 429


async def test_home_corner_gets_its_own_120_bucket(tmp_path):
    """The home page refreshes ``/api/me/corner`` on live frames: it gets
    its own 120/min and never spends the ``/api/me`` writes' 60."""
    mw = _mw(tmp_path)
    for _ in range(120):
        assert await _user_req(mw, "GET", "/api/me/corner") == 200
    assert await _user_req(mw, "GET", "/api/me/corner") == 429
    assert await _user_req(mw, "PATCH", "/api/me") == 200


async def test_post_limit_is_for_creating_posts_only(tmp_path):
    """``/api/feed/posts`` (30/min) was a prefix and also limited reading
    comments, reactions and permalinks. Only creating a post is 30/min."""
    mw = _mw(tmp_path)
    for _ in range(30):
        assert await _user_req(mw, "POST", "/api/feed/posts") == 200
    assert await _user_req(mw, "POST", "/api/feed/posts") == 429
    for _ in range(40):
        assert await _user_req(mw, "GET", "/api/feed/posts/p1/comments") == 200


async def test_space_author_pictures_are_per_client_signed_media(tmp_path):
    """``/api/spaces/*/authors/*/picture`` is a signed path (``auth.py``)
    but fell into the household-wide ``/api/spaces`` bucket."""
    assert "GET /api/spaces/*/authors/*/picture" in SIGNED_MEDIA_GET_RULES
    mw = _mw(tmp_path)
    path = "/api/spaces/s1/authors/u1/picture"
    for _ in range(600):
        assert await _signed_get(mw, path, "10.0.0.1") == 200
    assert await _signed_get(mw, path, "10.0.0.1") == 429
    assert await _signed_get(mw, path, "10.0.0.2") == 200


async def _ingress_signed_get(mw, path: str, ip: str, user_id: str | None) -> int:
    headers = {"X-Hass-Source": "core.ingress"}
    if user_id is not None:
        headers["X-Remote-User-Id"] = user_id
    request = make_mocked_request(
        "GET", path, headers=headers, transport=_PeerTransport(ip)
    )
    request[USER_KEY] = type("Ctx", (), {"user_id": SIGNED_URL_PRINCIPAL})()

    async def handler(_req):
        return web.Response(status=200)

    return (await mw(request, handler)).status


async def test_ingress_signed_media_is_bucketed_per_ha_user(tmp_path):
    """Under HA ingress every browser arrives from the Supervisor's address,
    so per-address signed-media buckets were one household-wide bucket.
    With ``Capability.INGRESS`` the Supervisor-stamped user id keys it."""
    mw = _mw(tmp_path, frozenset({Capability.INGRESS}))
    path = "/api/users/u1/picture"
    for _ in range(600):
        assert await _ingress_signed_get(mw, path, "172.30.32.2", "ha-a") == 200
    assert await _ingress_signed_get(mw, path, "172.30.32.2", "ha-a") == 429
    assert await _ingress_signed_get(mw, path, "172.30.32.2", "ha-b") == 200
    # No user stamped (no session user): back to the address.
    for _ in range(600):
        assert await _ingress_signed_get(mw, path, "172.30.32.2", None) == 200
    assert await _ingress_signed_get(mw, path, "172.30.32.2", None) == 429


async def test_ingress_user_header_is_ignored_without_the_capability(tmp_path):
    """Outside ingress nothing strips ``X-Remote-User-*``: a client must not
    pick its own bucket by sending one."""
    mw = _mw(tmp_path)
    path = "/api/users/u1/picture"
    for i in range(600):
        assert await _ingress_signed_get(mw, path, "10.0.0.1", f"x{i}") == 200
    assert await _ingress_signed_get(mw, path, "10.0.0.1", "fresh") == 429
