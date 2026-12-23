"""Global Federation Server (GFS) entry point (§24).

wirehawk application factory for the GFS relay process. Wires together:

* Config loader (:mod:`.config`) — TOML + env fallback.
* Data layer — :class:`SqliteGfsFederationRepo` + :class:`SqliteGfsAdminRepo` +
  :class:`SqliteClusterRepo`.
* Federation service — instance registration, publish, subscribe.
* Admin service — accept / reject / ban clients + spaces, policy,
  branding, fraud reports, audit log.
* Admin auth — bcrypt password + session cookie + middleware
  (gates every ``/admin/api/*`` route).
* Public HTTP routes — mounted via :func:`.routes.register_routes`.

Console-script entry point: ``socialhome-global-server``. Sub-commands:

* ``--init [--config PATH]`` — write a fresh ``global_server.toml``.
* ``--set-password [--config PATH]`` — bcrypt-hash stdin + persist.
* ``--config PATH`` — explicit config path to load.
"""

from __future__ import annotations

import getpass
import hashlib
import logging
import os
import secrets
import sys
import time
from pathlib import Path
from types import SimpleNamespace

from cryptography.hazmat.primitives import serialization as _ser
from cryptography.hazmat.primitives.asymmetric import ed25519
from wirehawk import web
from wirehawk.tls import TLSConfig, TLSVersion

from ..access_log import SECRETS_LOG_FILTER, redacting_access_log_formatter
from ..db import AsyncDatabase
from ..hardening import (
    DEFAULT_JSON_MAX_BYTES,
    SECURITY_HEADERS,
    install_security_headers,
)
from ..http_client import JSON_CODEC, new_client
from ..pinned_viewer import load_pinned_viewer
from . import app_keys as K
from .addressee import GfsAddressee
from .admin import AdminAuth, build_admin_middleware, hash_password
from .admin_service import GfsAdminService
from .blob_store import FsBlobFiles
from .channel_ring import GfsChannelRing
from .channels import GfsChannelService, build_channel_rate_limit
from .client_spread import build_client_spread_watch
from .cluster import ClusterService
from .cluster_relay import (
    AUDIENCE_CHANNEL,
    AUDIENCE_COUNT_FOLLOWERS,
    AUDIENCE_FOLLOWERS,
    ClusterRelayFanOut,
)
from .config import (
    DEFAULT_CONFIG_FILENAME,
    GfsConfig,
    TlsConfig,
    set_password_in_toml,
    write_example_config,
)
from .envelope_relay import (
    GfsEnvelopeRelay,
    build_envelope_multi_rate_limit,
    build_envelope_rate_limit,
    build_mailbox_rate_limits,
)
from .fan_out_workers import GfsFanOutWorkers
from .federation import GfsFederationService
from .highlight_publications import HighlightPublicationRegistry
from .invites import INVITE_MINT_MAX_PER_MINUTE, GfsInviteService
from .mailbox_tickets import MailboxTicketService
from .mailboxes import GfsMailboxService
from .maintenance import GfsMaintenanceScheduler
from .moment_delete_log import MomentDeleteLog
from .moment_media import GfsMomentMediaStore
from .moment_public_registry import MomentPublicRegistry
from .node_route import MisrouteWarning
from .public import (
    ClientIpResolver,
    PairingTokenService,
    SlidingWindowCounter,
    build_ice_servers_rate_limit,
    build_listing_rate_limit,
    build_proof_rate_limit,
    build_public_rtc_rate_limit,
    build_register_rate_limit,
    build_signup_rate_limit,
    build_viewer_pages_rate_limit,
)
from .public_viewer import build_public_viewer_links
from .relay_bridge import RelayBridge
from .repositories import (
    SqliteClusterRepo,
    SqliteGfsAdminRepo,
    SqliteGfsChannelRepo,
    SqliteGfsChannelRingRepo,
    SqliteGfsEnvelopeQueueRepo,
    SqliteGfsFederationRepo,
    SqliteGfsHighlightPublicationRepo,
    SqliteGfsHighlightTokenRepo,
    SqliteGfsInviteRepo,
    SqliteGfsMailboxRepo,
    SqliteGfsMailboxTicketRepo,
    SqliteGfsMomentDeleteLogRepo,
    SqliteGfsMomentFollowRepo,
    SqliteGfsMomentKeyMailboxRepo,
    SqliteGfsMomentMediaRepo,
    SqliteGfsSpaceMediaDemandRepo,
    SqliteGfsSpaceMediaRepo,
    SqliteGfsUserPictureRepo,
    SqliteGfsUserRegistrationRepo,
)
from .routes import register_routes
from .rtc_transport import GfsRtcSession
from .space_media import GfsSpaceMediaStore, SpaceMediaLimits
from .space_media_auth import GfsSpaceMediaAuth, build_space_media_rate_limit
from .space_media_on_demand import (
    GfsSpaceMediaOnDemand,
    build_space_media_wanted_rate_limit,
)
from .viewer_cors import install_viewer_cors
from .ws_registry import GfsWebSocketRegistry

log = logging.getLogger(__name__)

#: Filename of the persisted Ed25519 identity seed, kept in the GFS data dir
#: next to ``gfs.db``. This 32-byte file IS the server's private identity: it
#: signs cluster gossip and the ``/gfs/info`` capability block, and its public
#: half is what every paired household pins. It used to be DERIVED from
#: ``sha256("gfs-cluster-" + instance_id)`` — and ``instance_id`` is served in
#: the clear by ``/gfs/info``, so anyone could recompute the private key and
#: forge a capability block. It is now random per deployment and persisted
#: here, mode 0600. Back it up with the database; losing it means every paired
#: household must re-pair.
SIGNING_SEED_FILENAME = "gfs_identity.seed"

#: Length of the identity seed in bytes (Ed25519 private keys are 32 bytes).
SIGNING_SEED_BYTES = 32

_MIGRATIONS_DIR = Path(__file__).resolve().parent / "migrations"
_ADMIN_UI_DIR = Path(__file__).resolve().parent / "admin_ui"
_PUBLIC_STATIC_DIR = Path(__file__).resolve().parent / "static"


def load_or_create_signing_seed(
    data_dir: str | Path,
    *,
    override_hex: str = "",
) -> bytes:
    """Return this GFS's Ed25519 identity seed, minting it on first boot.

    Resolution order:

    1. *override_hex* (``[server] signing_seed_hex`` / ``GFS_SIGNING_SEED``) for
       operators who inject secrets from a vault. Must be exactly
       ``SIGNING_SEED_BYTES`` bytes of hex; anything else raises
       :class:`ValueError` rather than falling back — a typo'd secret must stop
       the boot, not silently mint a different identity. The value never
       reaches a log line or an exception message.
    2. ``<data_dir>/gfs_identity.seed`` when it exists (the normal restart
       path). A file of the wrong size raises — it is not this server's key,
       and guessing would break every pinned household.
    3. Otherwise a fresh :func:`secrets.token_bytes` seed, written 0600 and
       returned, with ONE warning: a deployment upgrading from the derived-seed
       build changes identity here, so previously paired households must
       re-pair before they can verify its signed capability block (until then
       they fall back to the identified legacy publish body, which is safe —
       just less private — and warn on their own side).

    Synchronous on purpose: this runs once, during ``GfsApp`` construction,
    before the event loop is serving — plain :mod:`pathlib` I/O is correct here
    (the ``aiofiles`` rule governs ``async def``).
    """
    if override_hex:
        cleaned = override_hex.strip()
        try:
            seed = bytes.fromhex(cleaned)
        except ValueError:
            raise ValueError(
                "GFS signing seed override is not valid hex — expected "
                f"{SIGNING_SEED_BYTES * 2} hex characters "
                "([server] signing_seed_hex / GFS_SIGNING_SEED)",
            ) from None
        if len(seed) != SIGNING_SEED_BYTES:
            raise ValueError(
                "GFS signing seed override has the wrong length — expected "
                f"{SIGNING_SEED_BYTES * 2} hex characters "
                "([server] signing_seed_hex / GFS_SIGNING_SEED)",
            )
        return seed

    path = Path(data_dir) / SIGNING_SEED_FILENAME
    if path.is_file():
        seed = path.read_bytes()
        if len(seed) != SIGNING_SEED_BYTES:
            raise ValueError(
                f"GFS identity seed at {path} is {len(seed)} bytes, expected "
                f"{SIGNING_SEED_BYTES} — refusing to start with an identity "
                "this server cannot prove. Restore the file from backup, or "
                "delete it to mint a new identity (every paired household "
                "then has to re-pair).",
            )
        return seed

    seed = secrets.token_bytes(SIGNING_SEED_BYTES)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        # O_EXCL: if another process won the race to mint the identity, take
        # THEIR seed rather than overwriting it — two halves of one deployment
        # must not end up with different identities.
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            os.write(fd, seed)
        finally:
            os.close(fd)
    except FileExistsError:
        return load_or_create_signing_seed(data_dir)
    except OSError as exc:
        log.warning(
            "GFS: could not persist the identity seed at %s (%s) — this boot "
            "uses an EPHEMERAL identity key, so every restart changes the key "
            "households pin and they all have to re-pair. Make the data dir "
            "writable, or set [server] signing_seed_hex / GFS_SIGNING_SEED.",
            path,
            exc,
        )
        return seed
    log.warning(
        "GFS: minted a new random identity key and stored it at %s (mode "
        "0600). If this server was previously running a build that DERIVED "
        "its key from the instance id, the identity just changed: already "
        "paired households must re-pair before they can verify this server's "
        "signed capability block, and until then they use none of its "
        "signed capabilities. Back this file up with the "
        "database — losing it forces a re-pair of every household.",
        path,
    )
    return seed


# ─── Server configuration ──────────────────────────────────────────────


def gfs_server_config(config: GfsConfig) -> web.ServerConfig:
    """The wirehawk server settings the GFS runs with (production and the
    test servers alike — they start from ``app.config``).

    * ``max_body_size`` — 1 MiB (:data:`DEFAULT_JSON_MAX_BYTES`) for every
      body read, streamed or whole, so each route that takes more sets its
      own cap on the request before it reads
      (``GfsBaseView.bounded_raw``, the space media upload, the highlight
      relay upload, the branding image).
    * ``inline_body_limit`` — 0: every request reaches its handler on its
      headers. wirehawk would otherwise read a body of up
      to 256 KiB before the handler runs, so an unauthenticated client could
      make it buffer that much per connection, and the checks made before a
      body is read (authorization, the body-read gates, the progress window)
      would not see a stalled body at all.
    * ``json`` — nbjson with non-``str`` keys allowed (an ``int`` size
      bucket in the admin stats).
    * the redacting access log (:mod:`socialhome.access_log`): invite,
      share and revoke tokens never reach an operator's log verbatim.
    * ``error_headers`` — the security headers on the errors the server
      answers itself (400 / 413 / 431 …), which skip
      ``on_response_prepare``.

    * ``[http]`` (:class:`~.config.HttpServerConfig`) — the connection caps,
      listen backlog, threads, timeouts, HTTP/2 and the access-log switch;
      its defaults are wirehawk's. The body-read and write timeouts are idle
      timeouts (no byte for that long), so a long highlight relay stream
      that keeps moving is never cut. The per-client cap spares loopback and
      ``[server] trusted_proxies``, from whose address every visitor arrives.

    * ``[tls]`` (:class:`~.config.TlsConfig`) — the listener's certificate,
      minimum TLS version and HTTP/3 (same port number, UDP) with the port it
      is advertised on. Absent: plain HTTP behind a reverse proxy. ``main()``
      serves with ``run_app``, which reads the certificate files again on
      SIGHUP.

    Fixed here, never from the config: one worker process (the in-memory
    registries), the body cap, no compression (BREACH), no debug
    tracebacks, the error headers and the JSON codec.
    """
    http = config.http
    tls = config.tls
    return web.ServerConfig(
        listen=(
            web.ListenConfig(
                host=config.host,
                port=config.port,
                backlog=http.backlog,
                tls=_listener_tls(tls) if tls is not None else None,
                http3=tls is not None and tls.http3,
            ),
        ),
        limits=web.ServerLimits(
            max_body_size=DEFAULT_JSON_MAX_BYTES,
            inline_body_limit=0,
            max_connections=http.max_connections,
            max_connections_per_client=http.max_connections_per_client,
            exempt_clients=(
                *_LOOPBACK,
                *(net for _entry, net in config.trusted_proxy_networks()),
            ),
        ),
        timeouts=web.ServerTimeouts(
            keepalive=http.keepalive_timeout,
            request_header=http.request_header_timeout,
            body_read=http.body_read_timeout,
            write=http.write_timeout,
            shutdown_grace=http.shutdown_grace,
        ),
        http2=web.HTTP2Config(
            enabled=http.http2,
            max_concurrent_streams=http.http2_max_concurrent_streams,
        ),
        http3=web.HTTP3Config(alt_svc_port=tls.alt_svc_port if tls else None),
        execution=web.ExecutionConfig(
            io_threads=http.io_threads, file_threads=http.file_threads
        ),
        # No household or viewer builds a path with an encoded ``/`` or
        # ``\\``, an empty or a dot segment (ids are hex, tokens url-safe). So
        # whatever reads the path instead of the route (a proxy rule, a log
        # redaction, a prefix test) sees the segments the router sees.
        strict_paths=True,
        json=JSON_CODEC,
        access_log=web.AccessLogConfig(
            enabled=http.access_log, formatter=redacting_access_log_formatter
        ),
        error_headers=SECURITY_HEADERS,
    )


#: Never limited per client, whatever ``trusted_proxies`` says: a proxy or
#: tunnel on this machine, and the health checks.
_LOOPBACK: tuple[str, ...] = ("127.0.0.0/8", "::1/128")

_TLS_VERSIONS: dict[str, TLSVersion] = {
    "1.2": TLSVersion.TLSv1_2,
    "1.3": TLSVersion.TLSv1_3,
}


def _listener_tls(tls: TlsConfig) -> TLSConfig:
    """The server certificate of ``[tls]`` (checked at config load)."""
    return TLSConfig(
        cert_file=tls.cert_file,
        key_file=tls.key_file,
        minimum_version=_TLS_VERSIONS[tls.min_version],
    )


# ─── Application factory ───────────────────────────────────────────────


class GfsApp:
    """Owns the GFS runtime — repos, services, middleware, and the
    :class:`wirehawk.web.Application`.

    Mirrors the structure of :func:`socialhome.app.create_app` but in
    class form: each ``_build_*`` method lives as a method on the class
    so tests can subclass + override one piece without reimplementing
    the whole factory. The public entry point stays
    :func:`create_gfs_app` — a thin wrapper that instantiates
    :class:`GfsApp` and returns its wirehawk application.
    """

    __slots__ = (
        "app",
        "client_ip",
        "config",
        "data_dir",
        "db",
        "repos",
        "services",
        "signing_seed",
    )

    def __init__(
        self,
        config: GfsConfig,
        *,
        db_path_override: str | Path | None = None,
    ) -> None:
        # A cluster node whose node_id falls back to the shared instance_id
        # is logged at ERROR (not refused — that would break existing
        # deployments).
        config.check_cluster_identity()
        config.check_cluster_routing()
        config.check_turn()
        config.check_alt_svc()
        config.check_tls_trusted_proxies()
        self.config = config
        # The data dir is wherever the SQLite DB lives — the identity seed is
        # stored beside it, so a test/override db path keeps both together.
        self.data_dir = (
            Path(db_path_override) if db_path_override else Path(config.db_path)
        ).parent
        self.db = self._build_db(db_path_override)
        self.signing_seed = load_or_create_signing_seed(
            self.data_dir,
            override_hex=config.signing_seed_hex,
        )
        self.repos = self._build_repos(self.db)
        self.services = self._build_services(config, self.repos)
        # ONE resolver for the whole server: the trusted-proxy CIDRs are parsed
        # here, never per request, and every limiter plus every handler agrees
        # on what "the client" is.
        self.client_ip = ClientIpResolver(config.trusted_proxies)
        self.app = self._build_app()
        self._wire_app_keys()
        self._register_routes()
        self._register_lifecycle()

    # ─── Factories (overridable) ────────────────────────────────────

    def _build_db(self, db_path_override: str | Path | None) -> AsyncDatabase:
        """Prepare data_dir + return an :class:`AsyncDatabase`."""
        resolved_db = (
            Path(db_path_override) if db_path_override else Path(self.config.db_path)
        )
        try:
            resolved_db.parent.mkdir(parents=True, exist_ok=True)
        except PermissionError:
            pass
        if db_path_override is None:
            try:
                Path(self.config.media_dir).mkdir(parents=True, exist_ok=True)
            except PermissionError:
                pass
        return AsyncDatabase(
            resolved_db,
            batch_timeout_ms=self.config.write_batch_window_ms,
            migrations_dir=_MIGRATIONS_DIR,
        )

    def _build_repos(self, db: AsyncDatabase) -> SimpleNamespace:
        """Instantiate the GFS repositories."""
        return SimpleNamespace(
            federation=SqliteGfsFederationRepo(db),
            admin=SqliteGfsAdminRepo(db),
            cluster=SqliteClusterRepo(db),
            highlight_pubs=SqliteGfsHighlightPublicationRepo(db),
            highlight_tokens=SqliteGfsHighlightTokenRepo(db),
            moment_public_users=SqliteGfsUserRegistrationRepo(db),
            moment_public_follows=SqliteGfsMomentFollowRepo(db),
            moment_key_mailbox=SqliteGfsMomentKeyMailboxRepo(db),
            moment_media=SqliteGfsMomentMediaRepo(db),
            space_media=SqliteGfsSpaceMediaRepo(db),
            space_media_demand=SqliteGfsSpaceMediaDemandRepo(db),
            moment_delete_log=SqliteGfsMomentDeleteLogRepo(db),
            moment_public_pictures=SqliteGfsUserPictureRepo(db),
            envelope_queue=SqliteGfsEnvelopeQueueRepo(db),
            mailboxes=SqliteGfsMailboxRepo(db),
            mailbox_tickets=SqliteGfsMailboxTicketRepo(db),
            channels=SqliteGfsChannelRepo(db),
            channel_ring=SqliteGfsChannelRingRepo(db),
            invites=SqliteGfsInviteRepo(db),
        )

    def _build_services(
        self,
        config: GfsConfig,
        repos: SimpleNamespace,
    ) -> SimpleNamespace:
        """Instantiate federation / admin / cluster services + auth + tokens."""
        ws_registry = GfsWebSocketRegistry()
        federation = GfsFederationService(
            repos.federation,
            # So withdrawing a listing takes its public invite pages down with
            # it rather than leaving a working side door.
            invite_repo=repos.invites,
        )
        # Owner-minted invite links (§24.8.5): a bulletin board holding an
        # opaque blob this server never parses and never counts fetches of.
        invites = GfsInviteService(
            federation=federation,
            invite_repo=repos.invites,
            mint_limiter=SlidingWindowCounter(INVITE_MINT_MAX_PER_MINUTE),
        )
        # The encrypted, short-lived space media cache: files under the
        # SHARED data dir (``space_media/`` — beside, never under, the public
        # ``media/`` branding dir), rows in the shared DB — any node serves
        # what another took.
        space_media = GfsSpaceMediaStore(
            repos.space_media,
            FsBlobFiles(Path(config.data_dir) / "space_media"),
            SpaceMediaLimits.from_config(config),
            node_id=config.cluster_node_id or config.instance_id,
            # Keys the per-address byte budget's hash: the cluster shares the
            # signing seed, so every node hashes an address alike — and the
            # database never holds one.
            ip_key_secret=hashlib.blake2b(
                self.signing_seed, person=b"gfs-sm-ip-key", digest_size=32
            ).digest(),
            # v_83 — what leaves the cache is remembered for the on-demand
            # cache-vs-stream decision.
            demand=repos.space_media_demand,
        )
        admin = GfsAdminService(
            fed_repo=repos.federation,
            admin_repo=repos.admin,
            federation=federation,
            fraud_threshold=config.fraud_threshold,
            ws_registry=ws_registry,
            space_media=space_media,
        )
        # This node's Ed25519 identity key (spec §24.10): signs cluster gossip
        # AND the ``/gfs/info`` capability block, and its public half is what
        # households pin at pair time. The seed is random per deployment and
        # persisted in the data dir (see ``load_or_create_signing_seed``) —
        # never derived from public config, which would let anyone who read
        # ``/gfs/info`` recompute it.
        signing_key = self.signing_seed  # Ed25519 private key is 32 bytes
        pk_obj = ed25519.Ed25519PrivateKey.from_private_bytes(signing_key).public_key()
        own_pk_hex = pk_obj.public_bytes(
            encoding=_ser.Encoding.Raw,
            format=_ser.PublicFormat.Raw,
        ).hex()
        cluster = ClusterService(
            repos.cluster,
            admin_repo=repos.admin,
            fed_repo=repos.federation,
            # Unique per node. An empty node_id falls back to instance_id —
            # fine for a single node, an ERROR in a cluster whose nodes share
            # one public id (``check_cluster_identity``; the duplicate-node_id
            # guard flags it at runtime). ``instance_id`` (+ aliases) is the
            # public id every node shares, carried for the identity guard.
            node_id=config.cluster_node_id or config.instance_id,
            instance_id=config.instance_id,
            instance_id_aliases=config.instance_id_aliases,
            self_url=config.cluster_self_url,
            peers=config.cluster_peers,
            signing_key=signing_key,
            own_public_key_hex=own_pk_hex,
            enabled=config.cluster_enabled,
            ws_registry=ws_registry,
        )
        admin.attach_cluster(cluster)
        highlight_pubs = HighlightPublicationRegistry(
            repos.highlight_pubs,
            repos.highlight_tokens,
            base_url=config.base_url,
        )
        # Anonymous per-space mailboxes (GFS redesign PR 1): their claim
        # sockets live in a registry of their own that never logs the id.
        mailbox_ws_registry = GfsWebSocketRegistry(log_ids=False)
        # Every NEW mailbox spends one anonymous Privacy Pass ticket, issued
        # to registered households in daily batches (keys in the shared DB).
        mailbox_tickets = MailboxTicketService(
            repo=repos.mailbox_tickets,
            config=config.envelope_mailbox,
            federation=federation,
        )
        mailboxes = GfsMailboxService(
            repo=repos.mailboxes,
            gfs_instance_id=config.instance_id,
            config=config.envelope_mailbox,
            tickets=mailbox_tickets,
            aliases=config.instance_id_aliases,
            sibling_ids=cluster.sibling_instance_ids,
            nodes=cluster.live_node_count,
        )
        # Opaque household-to-household envelope relay (§D2b): pushes a
        # sealed blob to the addressed household's (or mailbox's) live
        # socket, or queues it until its next hello / claim. Content-blind —
        # it never opens the box.
        envelope_relay = GfsEnvelopeRelay(
            fed_repo=repos.federation,
            queue_repo=repos.envelope_queue,
            ws_registry=ws_registry,
            # v_87 — binary relay media frames and their own budgets.
            media=config.envelope_media,
            mailbox_repo=repos.mailboxes,
            mailbox_ws_registry=mailbox_ws_registry,
            mailbox_config=config.envelope_mailbox,
        )
        # Broadcast items (channel items, public moments) ride the coalesced drain hint ONCE per peer node;
        # each node pushes them to the sockets it holds (``cluster_relay``).
        cluster_fan_out = ClusterRelayFanOut(
            ws_registry=ws_registry, relay=envelope_relay
        )
        moment_public = MomentPublicRegistry(
            repos.moment_public_users,
            repos.moment_public_follows,
            ws_registry,
            instances=repos.federation,
            mailbox=repos.moment_key_mailbox,
            relay=envelope_relay,
            fan_out=cluster_fan_out,
            cluster=cluster,
        )

        async def _drain_hinted(instance_id: str) -> int:
            # What a NODE_DRAIN_HINT runs for a household whose socket is
            # HERE: its queued rows, then the sealed moment keys another node
            # kept for it in the shared mailbox. A mailbox's claim socket
            # takes only its queued rows.
            drained = await envelope_relay.drain(instance_id)
            if mailbox_ws_registry.is_connected(instance_id):
                return drained
            return drained + await moment_public.on_follower_connected(instance_id)

        # Cross-node drain: after an enqueue the relay hints the cluster, and
        # an inbound NODE_DRAIN_HINT drains through the relay. Wired by
        # setters because each needs the other.
        envelope_relay.attach_cluster(cluster)
        cluster.attach_drain(_drain_hinted, holds=envelope_relay.holds)
        cluster_fan_out.attach_cluster(cluster)
        cluster.attach_forwarded_relays(cluster_fan_out.apply)
        envelope_relay.attach_fan_out(cluster_fan_out)
        admin.attach_fan_out(cluster_fan_out)
        cluster_fan_out.register_audience(
            AUDIENCE_FOLLOWERS,
            moment_public.audience_targets,
            seen=moment_public.seen_cache,
        )
        # v_69 — an author's reaction totals: live to connected followers
        # that declared ``ops: ["counts"]``; every node charges the
        # per-moment budget for the ones it is forwarded.
        cluster_fan_out.register_audience(
            AUDIENCE_COUNT_FOLLOWERS,
            moment_public.counts_audience_targets,
            seen=moment_public.counts_seen_cache,
            observe=moment_public.note_forwarded_counts,
        )
        # What households pin from ``/gfs/info`` and sign into each request
        # as the addressee — plus the transitional aliases (accepted, never
        # served). One instance, so alias use is counted in one place.
        addressee = GfsAddressee(
            config.instance_id,
            config.instance_id_aliases,
            public_key_hex=own_pk_hex,
            node_id=config.cluster_node_id or config.instance_id,
        )
        # Listing requests that name their server are checked against it.
        federation.attach_addressee(addressee)
        # Accepted channel items go out on background workers, through the
        # same push-or-queue path as envelopes.
        fan_out = GfsFanOutWorkers(relay=envelope_relay)
        # Opaque channels (v_51 private, v_96 global), keyed by a random
        # channel id.
        channels = GfsChannelService(
            federation=federation,
            channel_repo=repos.channels,
            fan_out=fan_out,
            gfs_instance_id=config.instance_id,
            addressee=addressee,
            nodes=cluster.live_node_count,
        )
        cluster_fan_out.register_audience(AUDIENCE_CHANNEL, channels.audience_targets)
        # v_97 — one ring of recent items per channel: watchers get items
        # live, every other ring socket a heads ping and a fetch.
        channel_ring = GfsChannelRing(
            ring_repo=repos.channel_ring,
            channel_repo=repos.channels,
            ws_registry=ws_registry,
            limits=config.channel_ring,
        )
        channels.attach_ring(channel_ring)
        # Periodic retention sweep — purges expired admin sessions, expired
        # highlight publications, aged pair tokens, and envelopes whose TTL
        # ran out (the GFS otherwise has no recurring cleanup loop; these
        # tables would grow without bound).
        moment_media = GfsMomentMediaStore(repos.moment_media, config.media_dir)
        # v_66 — signed delete certificates, pushed to a follower household
        # that reconnects after missing a delete (shared database: whichever
        # node takes the hello reads the same rows).
        moment_delete_log = MomentDeleteLog(
            repos.moment_delete_log,
            repos.moment_public_follows,
            ws_registry,
            cluster=cluster,
        )
        # Uploads to the space media cache are authorized by the same checks
        # as the channel requests — no new key.
        space_media_auth = GfsSpaceMediaAuth(channels=channels)
        # v_83 — a blob that left the cache comes back on demand: re-uploaded
        # or streamed by a holder asked over its socket (on any node).
        space_media_on_demand = GfsSpaceMediaOnDemand(
            store=space_media,
            demand=repos.space_media_demand,
            channels=channels,
            config=config.space_media_on_demand,
            fan_out=cluster_fan_out,
            ws_registry=ws_registry,
            route_tag=config.cluster_route_tag,
        )
        admin.attach_space_media_on_demand(space_media_on_demand)
        maintenance = GfsMaintenanceScheduler(
            space_media=space_media,
            moment_media=moment_media,
            moment_delete_log=moment_delete_log,
            admin_repo=repos.admin,
            highlight_repo=repos.highlight_pubs,
            envelope_queue_repo=repos.envelope_queue,
            mailboxes=mailboxes,
            mailbox_tickets=mailbox_tickets,
            invite_repo=repos.invites,
            channel_repo=repos.channels,
        )
        return SimpleNamespace(
            federation=federation,
            cluster=cluster,
            maintenance=maintenance,
            channel_ring=channel_ring,
            moment_media=moment_media,
            space_media=space_media,
            space_media_auth=space_media_auth,
            space_media_on_demand=space_media_on_demand,
            moment_delete_log=moment_delete_log,
            admin_auth=AdminAuth(repos.admin),
            admin=admin,
            tokens=PairingTokenService(repos.admin),
            # Both mint ids naming this node, so the balancer can route the
            # rest of a session here (session-sticky routing, ``node_route``).
            rtc=GfsRtcSession(route_tag=config.cluster_route_tag),
            relay_bridge=RelayBridge(route_tag=config.cluster_route_tag),
            misroutes=MisrouteWarning(config.cluster_route_tag),
            ws_registry=ws_registry,
            highlight_pubs=highlight_pubs,
            moment_public=moment_public,
            envelope_relay=envelope_relay,
            mailboxes=mailboxes,
            mailbox_tickets=mailbox_tickets,
            mailbox_ws_registry=mailbox_ws_registry,
            cluster_fan_out=cluster_fan_out,
            fan_out=fan_out,
            channels=channels,
            addressee=addressee,
            invites=invites,
        )

    def _build_app(self) -> web.Application:
        cluster = self.services.cluster

        def live_nodes() -> int:
            return cluster.live_node_count()

        middlewares = [
            # Outermost, so it sees every request ``strict_paths`` lets
            # through, those refused further in included: a WARNING when one
            # client bucket takes most of the traffic (a CDN / proxy the
            # resolver can't see through).
            build_client_spread_watch(self.client_ip),
            build_admin_middleware(self.services.admin_auth),
            # The anonymous public limits are cluster-wide: each node allows
            # its share of the budget over the live nodes (``node_share``).
            build_listing_rate_limit(self.client_ip, nodes=live_nodes),
            build_viewer_pages_rate_limit(self.client_ip, nodes=live_nodes),
            build_public_rtc_rate_limit(self.client_ip, nodes=live_nodes),
            build_ice_servers_rate_limit(self.client_ip, nodes=live_nodes),
            build_signup_rate_limit(self.client_ip),
            build_register_rate_limit(self.client_ip),
            build_proof_rate_limit(self.client_ip),
            build_envelope_rate_limit(self.client_ip),
            build_envelope_multi_rate_limit(self.client_ip),
            *build_mailbox_rate_limits(self.client_ip, nodes=live_nodes),
            build_channel_rate_limit(self.client_ip, nodes=live_nodes),
            build_space_media_rate_limit(self.client_ip, nodes=live_nodes),
            build_space_media_wanted_rate_limit(self.client_ip, nodes=live_nodes),
        ]
        app = web.Application(
            config=gfs_server_config(self.config), middlewares=middlewares
        )
        # ``nosniff``, ``X-Frame-Options: SAMEORIGIN``, ``Referrer-Policy``
        # and ``Permissions-Policy`` on every response — the same hook as
        # the household app. It sets no Content-Security-Policy itself:
        # the public HTML pages carry the strict public-page policy
        # (``html_page.html_response``) and the picture proxy the media
        # one (``csp.media_response_headers``); ``setdefault`` keeps both.
        install_security_headers(app)
        # ``Access-Control-Allow-Origin: *`` + preflight on the anonymous
        # public-highlight viewer routes only: the pinned viewer page lives
        # on another origin (``viewer_cors``).
        install_viewer_cors(app)
        # The traceback of a failed request may hold a token from its path.
        logging.getLogger("wirehawk.web").addFilter(SECRETS_LOG_FILTER)
        return app

    # ─── Wiring ────────────────────────────────────────────────────

    def _wire_app_keys(self) -> None:
        a = self.app
        a[K.gfs_db_key] = self.db
        a[K.gfs_config_key] = self.config
        a[K.gfs_client_ip_key] = self.client_ip
        a[K.gfs_fed_repo_key] = self.repos.federation
        a[K.gfs_admin_repo_key] = self.repos.admin
        a[K.gfs_cluster_repo_key] = self.repos.cluster
        a[K.gfs_federation_key] = self.services.federation
        a[K.gfs_cluster_key] = self.services.cluster
        a[K.gfs_admin_auth_key] = self.services.admin_auth
        a[K.gfs_admin_service_key] = self.services.admin
        a[K.gfs_rtc_key] = self.services.rtc
        a[K.gfs_relay_bridge_key] = self.services.relay_bridge
        a[K.gfs_misroute_key] = self.services.misroutes
        a[K.gfs_cluster_fan_out_key] = self.services.cluster_fan_out
        a[K.gfs_ws_registry_key] = self.services.ws_registry
        a[K.gfs_highlight_pub_repo_key] = self.repos.highlight_pubs
        a[K.gfs_highlight_token_repo_key] = self.repos.highlight_tokens
        a[K.gfs_highlight_pub_service_key] = self.services.highlight_pubs
        a[K.gfs_moment_public_user_repo_key] = self.repos.moment_public_users
        a[K.gfs_moment_public_follow_repo_key] = self.repos.moment_public_follows
        a[K.gfs_moment_public_registry_key] = self.services.moment_public
        a[K.gfs_user_picture_repo_key] = self.repos.moment_public_pictures
        a[K.gfs_moment_media_store_key] = self.services.moment_media
        a[K.gfs_moment_delete_log_key] = self.services.moment_delete_log
        a[K.gfs_space_media_store_key] = self.services.space_media
        a[K.gfs_space_media_auth_key] = self.services.space_media_auth
        a[K.gfs_space_media_on_demand_key] = self.services.space_media_on_demand
        a[K.gfs_envelope_queue_repo_key] = self.repos.envelope_queue
        a[K.gfs_envelope_relay_key] = self.services.envelope_relay
        a[K.gfs_mailbox_repo_key] = self.repos.mailboxes
        a[K.gfs_mailbox_service_key] = self.services.mailboxes
        a[K.gfs_mailbox_tickets_key] = self.services.mailbox_tickets
        a[K.gfs_mailbox_ws_registry_key] = self.services.mailbox_ws_registry
        a[K.gfs_fan_out_key] = self.services.fan_out
        a[K.gfs_channel_repo_key] = self.repos.channels
        a[K.gfs_channel_service_key] = self.services.channels
        a[K.gfs_channel_ring_key] = self.services.channel_ring
        a[K.gfs_channel_ring_repo_key] = self.repos.channel_ring
        a[K.gfs_invite_repo_key] = self.repos.invites
        a[K.gfs_invite_service_key] = self.services.invites
        a[K.gfs_token_service_key] = self.services.tokens
        # The public pages hand off to the pinned viewer when one is set.
        a[K.gfs_public_viewer_key] = build_public_viewer_links(
            self.config,
            load_pinned_viewer() if self.config.public_viewer_base_url else None,
        )

    def _register_routes(self) -> None:
        """Mount relay / cluster / rtc / admin / public / static routes."""
        register_routes(
            self.app,
            admin_ui_dir=_ADMIN_UI_DIR,
            public_static_dir=_PUBLIC_STATIC_DIR,
        )

    def _register_lifecycle(self) -> None:
        self.app.on_startup.append(self._on_startup)
        self.app.on_cleanup.append(self._on_cleanup)

    # ─── Lifecycle hooks ────────────────────────────────────────────

    async def _on_startup(self, app: web.Application) -> None:
        log.info(
            "GFS: starting up (db=%s, base_url=%s)",
            self.db._path if hasattr(self.db, "_path") else "—",
            self.config.base_url,
        )
        await self.db.startup()
        http_session = new_client()
        app[K.gfs_http_session_key] = http_session

        # Mirror TOML's admin_password_hash into the DB on first run.
        if self.config.admin_password_hash:
            existing = await self.repos.admin.get_config("admin_password_hash")
            if not existing:
                await self.repos.admin.set_config(
                    "admin_password_hash",
                    self.config.admin_password_hash,
                )

        await self.repos.admin.purge_expired_sessions(int(time.time()))
        await self.services.cluster.start()
        # Recurring retention sweep — runs the purge again on its first tick
        # then hourly (the boot purge above stays for an immediate clean).
        await self.services.maintenance.start()
        await self.services.fan_out.start()
        await self.services.channel_ring.start()
        # Logs the alias stragglers on a timer (and the last ones at stop).
        await self.services.addressee.start()

    async def _on_cleanup(self, app: web.Application) -> None:
        log.info("GFS: shutting down")
        # Background envelope accepts write to the DB — settle them first.
        await self.services.envelope_relay.close()
        # Delete-certificate drains move cursors in the DB (v_66).
        await self.services.moment_delete_log.close()
        await self.services.maintenance.stop()
        await self.services.channel_ring.stop()
        await self.services.fan_out.stop()
        await self.services.addressee.stop()
        await self.services.cluster.stop()
        # After the cluster settled its unsent items (their offline copies),
        # before the database goes.
        await self.services.cluster_fan_out.close()
        await self.services.space_media_on_demand.close()
        await self.services.ws_registry.close_all()
        await self.services.mailbox_ws_registry.close_all()
        session = app.state.get(K.gfs_http_session_key)
        if session is not None:
            await session.close()
        await self.db.shutdown()


def create_gfs_app(
    config: GfsConfig | None = None,
    *,
    db_path: str | Path | None = None,
) -> web.Application:
    """Build and return the configured GFS :class:`wirehawk.web.Application`.

    Thin wrapper over :class:`GfsApp` for compatibility with every
    existing caller + ``wirehawk.web.run_app``. ``db_path`` is a legacy
    test knob; new code should pass a fully-populated :class:`GfsConfig`.
    """
    if config is None:
        config = GfsConfig.load()
    return GfsApp(config, db_path_override=db_path).app


# ─── Console-script CLI ─────────────────────────────────────────────────


def _cli_init(config_path: Path | None) -> int:
    target = config_path or Path(DEFAULT_CONFIG_FILENAME)
    try:
        write_example_config(target)
    except FileExistsError:
        print(f"{target} already exists — refusing to overwrite.", file=sys.stderr)
        return 2
    print(f"Wrote example config to {target}")
    print("Edit [server] base_url + [admin] password_hash before starting the GFS.")
    return 0


def _cli_set_password(config_path: Path | None) -> int:
    target = config_path or Path(DEFAULT_CONFIG_FILENAME)
    if not target.is_file():
        print(f"No config at {target}; run --init first.", file=sys.stderr)
        return 2
    pw = getpass.getpass("New GFS admin password: ")
    confirm = getpass.getpass("Confirm: ")
    if pw != confirm or len(pw) < 8:
        print("Passwords do not match or too short (min 8 chars).", file=sys.stderr)
        return 2
    hashed = hash_password(pw)
    set_password_in_toml(target, hashed)
    print(f"Admin password hash written to {target}")
    return 0


def main() -> None:
    """Entry point for the ``socialhome-global-server`` console script."""
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)-8s %(name)s: %(message)s",
    )
    args = sys.argv[1:]
    config_path: Path | None = None
    i = 0
    while i < len(args):
        arg = args[i]
        if arg == "--config" and i + 1 < len(args):
            config_path = Path(args[i + 1])
            i += 2
            continue
        if arg == "--init":
            sys.exit(_cli_init(config_path))
        if arg == "--set-password":
            sys.exit(_cli_set_password(config_path))
        i += 1

    # ``load`` already layers GFS_* env vars over the file (env > file >
    # defaults), so the bind address comes straight from the resolved
    # config — no second env lookup here (that asymmetry was issue #563:
    # a baked-in GFS_HOST/GFS_PORT shadowed the --config file's values).
    config = GfsConfig.load(config_path)
    log.info(
        "Starting GFS on %s:%s (base_url=%s)",
        config.host,
        config.port,
        config.base_url,
    )
    # The app's own ``ServerConfig`` (:func:`gfs_server_config`) drives the
    # whole server, its listener included: ``run_app(host=, port=)`` would
    # rebuild the listener and drop the rest of it (``backlog``).
    app = create_gfs_app(config)
    web.run_app(app, config=app.config)
