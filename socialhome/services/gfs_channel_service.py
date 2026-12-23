"""Household side of opaque connection-server channels for PRIVATE spaces (v_51).

A private space whose members include households seated through an invite
link (``InstanceSource.SPACE_SESSION`` — they reach the host only over the
connection server's ``/gfs/envelope``) used to depend on the host for every
item: a link-joined member's post reached the other members only once the
host was online to relay it. This service gives those spaces member
publishing over the connection server through an **opaque channel** the
server knows only by a random id and a channel key — never the space id,
name or authority key (wire shapes: :mod:`socialhome.domain.gfs_channel`;
keys: :mod:`socialhome.gfs_channel`; server: ``global_server/channels.py``).

**Which spaces get one (the owner's explicit option).** A PRIVATE space this
household owns (seed matching the pin) whose owner turned
``SpaceFeatures.private_gfs`` ON ("use the connection server for this
space"), that has at least one live remote member household, while at least
one of the connection servers the OWNER CHOSE for it proves
``private_channels`` in its signed ``/gfs/info``
(:meth:`GfsChannelService.reconcile`).

**Where (the owner's choice, v_57).** The owner picks the channel servers
(at most eight) among its own active connections; the choice is the space's
owner-signed GFS list (``spaces.gfs_servers``,
:mod:`socialhome.services.gfs_server_selection_service`), which every member
household receives inside the encrypted config. The channel is registered
on exactly those servers — a server the owner did not choose never hears of
the channel. A change of the choice unregisters the channel where it was
dropped, registers it where it was added and re-grants every member
(:meth:`GfsChannelService.on_servers_changed`). Checked when the owner
turns the option on (:meth:`GfsChannelService.enable`), when a remote seat
goes live (:class:`SpaceRemoteSeatLive`), at every content-key rotation
(before the member rekey, so the rekey carries the grants) and on every GFS
(re)connect. A space that stops qualifying (the option turned off, its last
remote member left, it is no longer private) has its channel unregistered
and forgotten; its members simply get no grant for the next epoch, which
ends their use of it. A private space with the option OFF never gets channel
material, and never touches a connection server.

**The channel.** A random 128-bit id (``new_channel_id``) and a key
HKDF-derived from the space seed with its own domain separation, registered
ANONYMOUSLY over the cookie-less publish session (channel-key-signed — no
household identity). When the seed changes (a v_44 authority rotation) the
owner unregisters the old channel before the seed swap and starts a FRESH
one — there is no re-pin: a revoked seed holder still holds the old channel
key and could race any re-pin chained to it.

**Grants.** Every seed holder derives the channel key and issues, per member
household and epoch, a :class:`~socialhome.domain.gfs_channel.GfsChannelGrant`
(the channel writer key for a writer at v_90, and a seat pass for EVERY
member household — link-joined,
paired and mesh-only: the owner's ``private_gfs`` opt-in), bound to the
space by the space authority key. It rides INSIDE the per-peer encrypted payloads of
the four channels that already carry writer certs — never to a household
below v_51 (:data:`FederationCapability.MIN_FOR_PRIVATE_CHANNELS`), never to
ourselves. The owner itself holds no grant and never subscribes: it receives
everything over federation.

**Members** verify a grant against the pinned space key, keep it
KEK-wrapped on that epoch's key row, subscribe with its pass on every server
it names that they are connected to (identified, like a follower — the
accepted residual: the server learns the member households connected to
it), and publish items to it. A member holding the channel writer key (a
v_90 writer — there is one publish mode, always anonymous) sends each item
ANONYMOUSLY to EVERY channel server on the owner's list that the
grant names — including servers its own household never connected to,
reached over a cookie-less session pinned to the listed address after a
proof of possession of the listed key — so a member who uses only one of
them still gets everything while the host is offline. Such a server sees an
address and timing, never a household identity and never the space. Without
the key (an older member, or a reader) nothing goes to a server. A member
without a usable seat (not connected to the channel's server, or a v_51
owner's publish-only grant) catches the others' items up from the host by
§25.6 sync when the host is back (it re-advertises its capabilities on
startup). Without a grant
for the current epoch, nothing goes to any server — the host path always
carries the item.

**Self-heal.** The server answers the owner's notice with what it holds;
when another channel-key holder moved the channel past the owner's CURRENT
epoch (or pinned another writer key for it), the owner starts a fresh
channel and re-grants its members. The answer is untrusted: it counts only
after the owner has been online and connected to that server for
:data:`HEAL_GRACE_S` (a rotation missed while offline lands first), a
missing or malformed field is no information, and replacements are capped
at one per space per :data:`HEAL_COOLDOWN_S`, persisted.

**Epoch notices.** Every seed holder announces the content epoch to the
channel's servers at each rotation, before the member rekey (channel-key
signed, with the channel writer key pin).
The server bounds inflation by time (one epoch per minute); a notice that
comes too fast gets a ``429`` and lands from the retry queue.
"""

from __future__ import annotations

import asyncio
import logging
import secrets
import time
from collections.abc import Awaitable, Callable
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Protocol, TypeVar

import nbjson
from wirehawk import WirehawkError
from wirehawk.client import AsyncClient

from ..crypto import b64url_decode, b64url_encode, ed25519_public_key, sign_ed25519
from ..domain.events import (
    PeerCapabilitiesAdvertised,
    PeerTransportChanged,
    SpaceFeaturesApplied,
    SpaceRemoteSeatLive,
)
from ..domain.federation import GfsConnection, InstanceSource
from ..domain.federation_capabilities import FederationCapability
from ..domain.gfs_channel import (
    CHANNEL_EPOCH_ROUTE,
    CHANNEL_PUBLISH_ANON_ROUTE,
    CHANNEL_REGISTER_ROUTE,
    CHANNEL_SUBSCRIBE_ROUTE,
    CHANNEL_UNREGISTER_ROUTE,
    CHANNEL_UNSUBSCRIBE_ROUTE,
    MAX_GRANT_GFS_IDS,
    ChannelItemFrame,
    ChannelPublishAnonRequest,
    ChannelSubscribeRequest,
    ChannelUnsubscribeRequest,
    GfsChannelGrant,
    InvalidChannelWire,
    canonical,
)
from ..domain.space import SpaceType
from ..domain.space_item_outbox import QueuedSpaceItem
from ..domain.writer_key import WRITER_KEY_SUITE_ED25519
from ..gfs_channel import (
    bind_grant,
    channel_pk_of,
    derive_channel_epoch_offset,
    derive_channel_seed,
    issue_channel_pass,
    issue_channel_writer_key,
    new_channel_id,
    sign_notice,
    sign_publish_anon,
    sign_register,
    sign_unregister,
    verify_grant,
)
from ..http_client import UnexpectedContentType, response_json, total_timeout
from ..infrastructure.key_manager import KeyManagerError
from ..outbound_fetch import OutboundFetchRefused
from ..task_drain import wait_tasks_done
from .gfs_connection_service import GfsConnectionService
from .gfs_http import read_body_capped, refusal_detail, refused_gfs_key
from .gfs_publish_retry import (
    GfsPublish,
    GfsPublishRetryQueue,
    PublishOutcome,
    classify_publish_status,
)
from .gfs_server_targets import (
    connections_on_list,
    is_listing_target_id,
    refusal_outcome,
)
from .space_writer_households import SEAT_ROLES, holds_seat

if TYPE_CHECKING:
    from ..domain.space import Space
    from ..federation.federation_service import FederationService
    from ..infrastructure.event_bus import EventBus
    from ..infrastructure.key_manager import KeyManager
    from ..repositories.federation_repo import AbstractFederationRepo
    from ..repositories.gfs_connection_repo import AbstractGfsConnectionRepo
    from ..repositories.space_key_repo import AbstractSpaceKeyRepo
    from ..repositories.space_remote_member_repo import AbstractSpaceRemoteMemberRepo
    from ..repositories.space_repo import AbstractSpaceRepo
    from .space_crypto_service import SpaceContentEncryption
    from .space_public_inbound import SpacePublicInbound
    from .space_writer_cert_service import SpaceWriterCertService

log = logging.getLogger(__name__)

_T = TypeVar("_T")


class _SyncScheduler(Protocol):
    async def enqueue_sync_for_space(
        self, *, space_id: str, peer_instance_id: str
    ) -> None: ...


class _ItemQueue(Protocol):
    """The durable space item queue (:mod:`.space_item_outbox`), as far as
    the hold needs it."""

    async def expedite(self, gfs_id: str, *, space_id: str | None = None) -> None: ...


_HTTP_TIMEOUT = total_timeout(10)
#: The most of a GFS answer read for its JSON (a subscribe answer's ring head).
_ANSWER_MAX_BYTES: int = 4096

#: First wait before a pending unregister is sent again to a server that
#: just failed it — unreachable or refusing alike; doubles per failure up to
#: the ceiling (the re-pin's schedule, ``GFS_REPIN_RETRY_*``). A reconnect
#: of that server asks at once. There is NO give-up: a refusal is not a
#: confirmation (clock skew or a stale server key answers 403 and heals),
#: the channel may still be open there, and its row keeps blocking new
#: signing-key shares for the space until the server confirms or the owner
#: disconnects it — the owner is told through ``space_delegation_blocked``.
RETIRE_RETRY_MIN_S: float = 240.0
RETIRE_RETRY_MAX_S: float = 6 * 3600.0

#: Queue-item kinds of the channel retry queue.
_KIND_ANON = "channel_item_anon"
_KIND_NOTICE = "channel_epoch_notice"
#: Our seat for the current grant: a server that answers "not yet" (the
#: pass's epoch is ahead of the ones it has open — the owner's notice waits
#: out the step bound) gets it again from the retry queue.
_KIND_SUBSCRIBE = "channel_subscribe"

#: Random offset (seconds, either way) on an anonymous request's ``ts`` — the
#: same as the space member publish: whole seconds, so a sub-second clock offset
#: can't link a household's anonymous requests.
ANON_TS_JITTER_S: int = 60

#: How long a publish-only member waits after its host came back before it
#: asks for the catch-up sync (the host drains its relay queue first).
HOST_RETURN_SYNC_DELAY_S: float = 15.0

#: Tries of the background unregister on a GFS being disconnected, and the
#: wait between them (best effort: nothing is left to retry it afterwards).
DISCONNECT_UNREGISTER_ATTEMPTS: int = 3
DISCONNECT_RETRY_DELAY_S: float = 10.0

#: Background tasks (subscribe / unsubscribe / channel creation) in flight.
MAX_PENDING_TASKS: int = 64

#: At most one take-over replacement (self-heal or a squatted id) per space
#: per this window, persisted on the space row: the evidence is untrusted
#: server output, so a lying server can cost at most one fresh channel a day.
HEAL_COOLDOWN_S: int = 24 * 3600

#: How long the owner must have been online (and, per connection server,
#: connected) before a notice answer can count as a take-over: the rekeys
#: and the sync it missed while away (a delegated admin's rotation) land
#: first, so a server ahead of a stale epoch is catch-up, not a take-over.
HEAL_GRACE_S: float = 300.0

#: The largest epoch a server can hold (the GFS caps notices at 2^62).
_MAX_WIRE_EPOCH = 2**62


def _monotonic() -> float:
    return time.monotonic()


def _utcnow() -> datetime:
    return datetime.now(UTC)


def _anon_ts() -> str:
    now = int(time.time())
    jitter = secrets.randbelow(2 * ANON_TS_JITTER_S + 1) - ANON_TS_JITTER_S
    return datetime.fromtimestamp(now + jitter, tz=UTC).isoformat()


def _grant_aad(space_id: str, epoch: int) -> bytes:
    return f"socialhome-gfs-channel:{space_id}:{epoch}".encode()


#: The tiers whose content may ride an opaque channel: PRIVATE (with the
#: owner's ``private_gfs`` on) and, since v_96, GLOBAL — members and
#: followers alike.
CHANNEL_TIERS: frozenset[SpaceType] = frozenset({SpaceType.PRIVATE, SpaceType.GLOBAL})


def channel_on(space: Space) -> bool:
    """Whether *space*'s content may use a channel at all: a GLOBAL space
    (v_96), or a PRIVATE one whose owner turned ``private_gfs`` on. A
    public (not global) space never touches a GFS."""
    return space.space_type is SpaceType.GLOBAL or (
        space.space_type is SpaceType.PRIVATE and space.features.private_gfs
    )


class GfsChannelService:
    """Create, announce and use opaque private-space channels."""

    __slots__ = (
        "_capability_hook",
        "_catching_up",
        "_conn_repo",
        "_connected_at",
        "_crypto",
        "_federation",
        "_federation_repo",
        "_gfs",
        "_healing",
        "_inbound",
        "_item_queue",
        "_kek",
        "_keys",
        "_own_instance_id",
        "_own_pk",
        "_own_seed",
        "_registered",
        "_remote_members",
        "_retire_tried",
        "_retry",
        "_seat_listener",
        "_seated",
        "_space_service",
        "_spaces",
        "_started_at",
        "_stop",
        "_stopping",
        "_sync",
        "_tasks",
        "_writer_certs",
    )

    def __init__(
        self,
        *,
        gfs: GfsConnectionService,
        conn_repo: AbstractGfsConnectionRepo,
        space_repo: AbstractSpaceRepo,
        space_key_repo: AbstractSpaceKeyRepo,
        remote_member_repo: AbstractSpaceRemoteMemberRepo,
        federation_repo: AbstractFederationRepo | None,
        space_crypto: SpaceContentEncryption,
        writer_certs: SpaceWriterCertService,
        own_instance_id: str,
        own_identity_seed: bytes,
        key_manager: KeyManager | None,
    ) -> None:
        self._gfs = gfs
        self._conn_repo = conn_repo
        self._spaces = space_repo
        self._keys = space_key_repo
        self._remote_members = remote_member_repo
        self._federation_repo = federation_repo
        self._crypto = space_crypto
        self._writer_certs = writer_certs
        self._own_instance_id = own_instance_id
        self._own_seed = own_identity_seed
        self._own_pk = ed25519_public_key(own_identity_seed)
        self._kek = key_manager
        self._federation: FederationService | None = None
        self._space_service: object | None = None
        self._inbound: SpacePublicInbound | None = None
        self._sync: _SyncScheduler | None = None
        self._retry = GfsPublishRetryQueue(
            self._retry_send,
            solo_kinds=frozenset({_KIND_SUBSCRIBE}),
            on_drained=self._hold_released,
        )
        #: v_97 — the durable item queue, told when a space's hold on a
        #: server ends (F6).
        self._item_queue: _ItemQueue | None = None
        #: channel id → ``gfs_instance_id``s that confirmed our registration
        #: in this process (the owner's grants name only these).
        self._registered: dict[str, set[str]] = {}
        #: ``(space, connection, channel)`` → ``(not before, wait)`` of a
        #: pending unregister's last failed attempt (monotonic seconds) —
        #: see :data:`RETIRE_RETRY_MIN_S`. In memory: a restart asks again.
        self._retire_tried: dict[tuple[str, str, str], tuple[float, float]] = {}
        #: Spaces with a take-over replacement in flight (the persisted
        #: per-space cooldown bounds them across restarts).
        self._healing: set[str] = set()
        #: When this process started, and when each connection (by id) last
        #: (re)connected — the take-over grace runs from the later one.
        self._started_at = _monotonic()
        self._connected_at: dict[str, float] = {}
        #: Spaces with a host-return catch-up sync pending.
        self._catching_up: set[str] = set()
        #: ``(space, channel, epoch)`` seats this process already took — a
        #: config change of a GLOBAL space (thousands of follower households
        #: apply every one) re-subscribes only where we hold none yet.
        self._seated: set[tuple[str, str, int]] = set()
        self._tasks: set[asyncio.Task[None]] = set()
        #: Told each connection's capability once a reconnect read it
        #: (:meth:`GfsServerSelectionService.capability_known`).
        self._capability_hook: Callable[..., Awaitable[object]] | None = None
        #: v_97 — told the ring head a seat starts at (the ring client).
        self._seat_listener: Callable[[str, str, dict], Awaitable[None]] | None = None
        self._stopping = False
        self._stop = asyncio.Event()

    # ── Wiring + lifecycle ───────────────────────────────────────────────

    def attach_federation(self, federation: FederationService) -> None:
        """Peer versions (the v_51 gate on every grant)."""
        self._federation = federation

    def attach_space_service(self, space_service: object) -> None:
        """The roster-snapshot sender that distributes a new channel's
        grants (``send_roster_snapshot``)."""
        self._space_service = space_service

    def attach_seat_listener(
        self, listener: Callable[[str, str, dict], Awaitable[None]]
    ) -> None:
        """v_97 — ``(gfs_id, channel_id, subscribe answer)`` after every seat
        taken: the ring client starts the seat's cursor at the head the GFS
        names there (``ChannelRingClient.seated``)."""
        self._seat_listener = listener

    def attach_capability_hook(self, hook: Callable[..., Awaitable[object]]) -> None:
        """Wire the settling of provisionally adopted channel servers."""
        self._capability_hook = hook

    def attach_inbound(self, inbound: SpacePublicInbound) -> None:
        """Where a decrypted-later channel item goes (the same checks as a
        public ``space_item``)."""
        self._inbound = inbound

    def attach_item_outbox(self, queue: _ItemQueue) -> None:
        """v_97 — the durable item queue (:meth:`deliver_item` is its
        sender): made due on a server when a space's hold there ends."""
        self._item_queue = queue

    async def _hold_released(self, conn_id: str, space_id: str) -> None:
        """Nothing of *space_id* waits for *conn_id* in the retry queue any
        more (its epoch notice landed, or was given up): the items the hold
        kept back (:meth:`deliver_item`) go now, not at their backoff."""
        if self._item_queue is not None:
            await self._item_queue.expedite(conn_id, space_id=space_id)

    def attach_sync_scheduler(self, scheduler: _SyncScheduler) -> None:
        """The §25.6 scheduler a publish-only member asks for a catch-up
        from the host when the host comes back."""
        self._sync = scheduler

    def wire(self, bus: EventBus) -> None:
        bus.subscribe(SpaceRemoteSeatLive, self._on_seat_live)
        bus.subscribe(PeerTransportChanged, self._on_peer_transport)
        bus.subscribe(PeerCapabilitiesAdvertised, self._on_peer_advertised)
        # The owner's applied config (stored, validated, pinned): a member
        # drops its seat when ``private_gfs`` went off, takes it when on.
        bus.subscribe(SpaceFeaturesApplied, self._on_features_applied)

    async def start(self) -> None:
        self._stopping = False
        self._stop.clear()
        self._started_at = _monotonic()
        await self._retry.start()

    async def stop(self) -> None:
        self._stopping = True
        self._stop.set()
        await self.wait_idle()
        await self._retry.stop()

    async def wait_idle(self) -> None:
        await wait_tasks_done(lambda: self._tasks)

    def _spawn(self, coro, name: str) -> None:
        if self._stopping or len(self._tasks) >= MAX_PENDING_TASKS:
            coro.close()
            log.warning("gfs.channel: background %s skipped (busy / stopping)", name)
            return
        task = asyncio.create_task(coro, name=f"gfs-channel-{name}")
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    # ── Helpers ──────────────────────────────────────────────────────────

    async def _matching_seed(self, space: Space) -> bytes | None:
        try:
            seed = await self._spaces.get_space_seed(space.id)
        except RuntimeError:
            return None
        if seed is None or ed25519_public_key(seed).hex() != space.identity_public_key:
            return None
        return seed

    async def _capable(self) -> list[GfsConnection]:
        out: list[GfsConnection] = []
        for conn in await self._conn_repo.list_active():
            if conn.status != "active" or not conn.gfs_instance_id:
                continue
            if await self._gfs.private_channels_supported(conn):
                out.append(conn)
        return out

    async def _chosen_capable(self, space: Space) -> list[GfsConnection]:
        """The OWNER's capable connections among the channel servers it chose
        for *space* (its signed list). No list stored yet means NONE — never
        "every server": the turn-on default / the upgrade step records a
        choice first (:mod:`socialhome.services.gfs_server_selection_service`)."""
        if space.gfs_servers is None or space.gfs_servers.servers_json == "[]":
            # No server chosen: nothing to probe either.
            return []
        capable = await self._capable()
        chosen = {c.id for c in connections_on_list(space.gfs_servers, capable)}
        out = [c for c in capable if c.id in chosen]
        if space.space_type is SpaceType.GLOBAL:
            # v_96 — a global space's channel seats followers too: only a
            # server that also proves ``subscriber_seats``.
            out = [c for c in out if await self._gfs.subscriber_seats_supported(c)]
        return out

    @staticmethod
    def _chose_none(space: Space) -> bool:
        """The owner explicitly chose NO channel server."""
        return space.gfs_servers is not None and space.gfs_servers.servers_json == "[]"

    async def _capable_in(self, gfs_ids: tuple[str, ...]) -> list[GfsConnection]:
        """The capable connections a grant's *gfs_ids* name — matched on the
        server's current id or one it was pinned under before a rebind in
        this process (a grant issued before the rebind names the old id
        until the owner re-issues it)."""
        wanted = set(gfs_ids)
        out: list[GfsConnection] = []
        for c in await self._capable():
            if not self._gfs.known_instance_ids(c) & wanted:
                # The grant names an id this connection does not know (yet):
                # its server may have moved to a new public id we have not
                # read. Re-read /gfs/info now (debounced) before skipping it.
                fresh = await self._gfs.refresh_if_stale(c)
                if fresh is None or not self._gfs.known_instance_ids(fresh) & wanted:
                    continue
                c = fresh
            out.append(c)
        return out

    async def _live_seat(self, space_id: str, instance_id: str) -> bool:
        return bool(
            await self._remote_members.list_for_instance(
                space_id, instance_id, include_tombstoned=False
            )
        )

    async def _is_link_joined(self, space_id: str, instance_id: str) -> bool:
        if self._federation_repo is None:
            return False
        inst = await self._federation_repo.get_instance(instance_id)
        return (
            inst is not None
            and inst.source is InstanceSource.SPACE_SESSION
            and await self._live_seat(space_id, instance_id)
        )

    async def _channel_seed(self, space: Space) -> tuple[str, bytes] | None:
        """``(channel_id, channel_seed)`` when we hold the matching seed and
        the stored channel key is the one it derives; else ``None``."""
        seed = await self._matching_seed(space)
        stored = await self._spaces.get_gfs_channel(space.id)
        if seed is None or stored is None:
            return None
        channel_id, channel_pk = stored
        channel_seed = derive_channel_seed(seed, space.id, channel_id)
        if channel_pk_of(channel_seed) != channel_pk:
            return None
        return channel_id, channel_seed

    # ── Owner: create / keep / retire ────────────────────────────────────

    async def eligible(self, space: Space, *, joining: str | None = None) -> bool:
        """A space we own that may use a channel (:func:`channel_on`: GLOBAL,
        or PRIVATE with ``private_gfs`` ON), our seed matching the pin, with at least one live remote member household
        — link-joined, paired or mesh-only (``joining`` counts too: the
        seat-live event fires before its ``space_instances`` row lands). A
        space with the option OFF never gets a channel."""
        if (
            not channel_on(space)
            or space.owner_instance_id != self._own_instance_id
            or await self._matching_seed(space) is None
        ):
            return False
        candidates = set(await self._spaces.list_member_instances(space.id))
        if joining:
            candidates.add(joining)
        candidates.discard(self._own_instance_id)
        for inst in candidates:
            if await self._live_seat(space.id, inst):
                return True
        return False

    async def enable(self, space_id: str) -> str:
        """The owner just turned ``private_gfs`` ON: create the channel when
        the space now qualifies, announce it and hand every member household
        its grant (with a seat pass) in a roster snapshot. Returns the
        :meth:`reconcile` outcome."""
        result = await self.reconcile(space_id)
        if result in ("created", "kept"):
            await self.announce_epoch(space_id)
            await self.distribute(space_id)
        return result

    async def reconcile(
        self, space_id: str, *, joining: str | None = None, fresh: bool = False
    ) -> str:
        """Create, keep or retire this space's channel (owner only). Returns
        ``"created"``, ``"kept"``, ``"retired"`` or ``"none"``."""
        space = await self._spaces.get(space_id)
        if space is None or space.owner_instance_id != self._own_instance_id:
            return "none"
        stored = await self._spaces.get_gfs_channel(space_id)
        if not await self.eligible(space, joining=joining):
            if stored is not None:
                await self._retire(space, stored[0])
                return "retired"
            return "none"
        conns = await self._chosen_capable(space)
        if not conns:
            if stored is not None and self._chose_none(space):
                # The owner took every channel server away: no channel.
                await self._retire(space, stored[0])
                return "retired"
            # A blip (no chosen server answering right now) never retires.
            return "none"
        current = await self._channel_seed(space)
        if current is not None and not fresh:
            _done, squatted = await self._register_all(current[0], current[1], conns)
            if not squatted:
                return "kept"
            if not await self._claim_heal(space_id, current[0]):
                return "kept"
            # Another key holds our id on some server (a member pre-registered
            # it where our registration had not landed): never fight over it —
            # start a fresh channel, which the next grants carry.
            log.warning(
                "gfs.channel: channel %s is pinned to another key on a "
                "connection server — starting a fresh one",
                current[0],
            )
        seed = await self._matching_seed(space)
        if seed is None:
            return "none"
        # First channel, our seed changed (v_44), or the old id was squatted:
        # a fresh one. An old channel we can no longer sign for idles out.
        channel_id = new_channel_id()
        channel_seed = derive_channel_seed(seed, space_id, channel_id)
        done, _squatted = await self._register_all(channel_id, channel_seed, conns)
        if not done:
            log.info(
                "gfs.channel: no connection server took the channel for a "
                "private space — its items keep the host path"
            )
            return "none"
        if not await self._spaces.set_gfs_channel(
            space_id, channel_id, channel_pk_of(channel_seed)
        ):
            return "none"
        log.info("gfs.channel: started channel %s for space %s", channel_id, space_id)
        # What waits in the retry queue for the space names the old channel:
        # due now, so it resolves at once (a notice of a replaced channel has
        # nothing left to send) and the fresh channel's first notice — no
        # step bound — does not wait a minute (or a restart) behind it.
        self._retry.expedite(space_id)
        return "created"

    async def _register_all(
        self, channel_id: str, channel_seed: bytes, conns: list[GfsConnection]
    ) -> tuple[set[str], bool]:
        """Register (or refresh) the channel on every connection. Returns the
        ``gfs_instance_id``s that confirmed it — the only servers a grant
        names — and whether any server holds the id under ANOTHER key
        (``409``). Remembered in memory: a restart re-registers on the next
        connect before any grant names a server again."""
        client = self._gfs.publish_client()
        done: set[str] = set()
        squatted = False
        if client is None:
            return done, squatted
        for conn in conns:

            async def _register(conn: GfsConnection = conn) -> int | None:
                body = sign_register(
                    channel_seed=channel_seed,
                    channel_id=channel_id,
                    gfs_instance_id=conn.gfs_instance_id,
                    gfs_key=self._gfs.addressee_key_for(conn),
                    ts=_anon_ts(),
                ).to_wire()
                return await self._post_status(
                    client, f"{conn.inbox_url}{CHANNEL_REGISTER_ROUTE}", body, conn
                )

            status = await self._keyed(conn, _register)
            if status in (200, 201):
                done.add(conn.gfs_instance_id)
            elif status == 409:
                squatted = True
        registered = self._registered.setdefault(channel_id, set())
        registered.update(done)
        return done, squatted

    async def _post_status(
        self,
        client: AsyncClient,
        url: str,
        body: dict,
        conn: GfsConnection,
    ) -> int | None:
        try:
            resp = await client.post(
                url, json=body, follow_redirects=False, timeout=_HTTP_TIMEOUT
            )
            if refused_gfs_key(body, resp.status_code, await refusal_detail(resp)):
                self._gfs.forget_addressee_key(conn)
            if resp.status_code not in (200, 201):
                log.warning(
                    "gfs.channel: GFS %s answered HTTP %d on register",
                    conn.id,
                    resp.status_code,
                )
            return resp.status_code
        except (TimeoutError, WirehawkError) as exc:
            log.warning(
                "gfs.channel: GFS %s unreachable: %s",
                conn.id,
                exc or type(exc).__name__,
            )
            return None

    async def retire(self, space_id: str) -> bool:
        """Unregister and forget this space's channel now (owner, seed still
        matching) — before an authority rotation swaps the seed. ``True``
        when there was one."""
        space = await self._spaces.get(space_id)
        if space is None or space.owner_instance_id != self._own_instance_id:
            return False
        stored = await self._spaces.get_gfs_channel(space_id)
        if stored is None:
            return False
        await self._retire(space, stored[0])
        return True

    async def _retire(self, space: Space, channel_id: str) -> None:
        """Unregister the channel everywhere it lives, and forget it.
        Members get no grant for the next epoch.

        Durable (migration 0147, owner decision D4): every server the
        channel lives on is first RECORDED as owing the unregister, together
        with the channel's signing seed — then asked. A server that does not
        confirm (down, suspended, a 5xx) keeps its row and is asked again on
        its reconnect and by the periodic retry, even after the space key
        this channel derives from was rotated away. Without that a server
        that missed the one request kept the old channel open for whoever
        still holds the retired key."""
        # The seed is recorded only when it is THE channel's: it derives the
        # stored channel key (as every other signer checks). Anything else
        # would sign nothing there.
        found = await self._channel_seed(space)
        if found is not None and found[0] == channel_id:
            channel_seed = found[1]
            # Only where the channel lives: the chosen servers (reachable
            # right now or not), any it was registered on in this process,
            # and those a list change already dropped (their pending rows
            # gain the seed) — never a server the owner did not choose.
            registered = self._registered.get(channel_id, set())
            connections = await self._conn_repo.list_all()
            # A space that left the private tier keeps a listing list, not a
            # channel list: never read it as where the channel lives.
            chosen = (
                {
                    c.id
                    for c in connections_on_list(
                        space.gfs_servers, connections, include_inactive=True
                    )
                }
                if space.space_type in CHANNEL_TIERS and space.gfs_servers is not None
                else set()
            )
            pending = {
                conn_id
                for _s, conn_id, ch in await self._conn_repo.list_channel_withdrawals(
                    space_id=space.id
                )
                if ch == channel_id
            }
            owing = sorted(
                {
                    c.id
                    for c in connections
                    if c.id in chosen or c.gfs_instance_id in registered
                }
                | pending
            )
            try:
                await self._conn_repo.add_channel_withdrawals(
                    space.id, channel_id, owing, channel_seed=channel_seed
                )
            except Exception:
                # No KEK wired / a write failure: still try each once below
                # from the rows that exist (derived from the live seed).
                log.exception(
                    "gfs.channel: recording the retire of channel %s failed",
                    channel_id,
                )
                await self._conn_repo.add_channel_withdrawals(
                    space.id, channel_id, owing
                )
        # Every pending row of the space, the ones just recorded included.
        await self.withdraw_pending(space_id=space.id, force=True)
        self._registered.pop(channel_id, None)
        await self._spaces.set_gfs_channel(space.id, None, None)
        log.info(
            "gfs.channel: retired channel %s — space %s no longer uses "
            "the connection server",
            channel_id,
            space.id,
        )

    async def withdraw_pending(
        self,
        *,
        space_id: str | None = None,
        gfs_id: str | None = None,
        force: bool = False,
    ) -> int:
        """Send the pending channel withdrawals (migration 0095, recorded by
        the owner's list change BEFORE it was stored), optionally for one
        space / one connection: an anonymous, channel-key-signed unregister
        each. A row is forgotten once the server confirmed, or can never
        confirm (no seed was recorded with it and the space or its seed is
        gone — said at WARNING). Anything else keeps its row for good:
        unreachable or refused, the next attempt waits
        (:data:`RETIRE_RETRY_MIN_S`, doubling), unless *force* (a reconnect).
        A connection that is
        not active right now keeps its rows: retried when it reconnects
        (:meth:`heal`). Returns how many were confirmed. Never raises."""
        try:
            rows = await self._conn_repo.list_channel_withdrawals(
                space_id=space_id, gfs_id=gfs_id
            )
        except Exception:
            log.exception("gfs.channel: pending withdrawals unreadable")
            return 0
        done = 0
        now = _monotonic()
        for row_space, conn_id, channel_id in rows:
            row = (row_space, conn_id, channel_id)
            try:
                conn = await self._conn_repo.get(conn_id)
                if conn is not None and conn.status != "active":
                    continue
                tried = self._retire_tried.get(row)
                if not force and tried is not None and now < tried[0]:
                    continue  # its wait is not over
                outcome = (
                    await self._unregister_one(row_space, channel_id, conn)
                    if conn is not None
                    else None
                )
                if outcome is not None and outcome.kind != "delivered":
                    # Unreachable or refused — not confirmed either way:
                    # the channel may still be open there. The row stays
                    # (a retired channel's blocks new seed shares) and the
                    # next attempt waits, twice as long each time.
                    wait = (
                        min(tried[1] * 2, RETIRE_RETRY_MAX_S)
                        if tried is not None
                        else RETIRE_RETRY_MIN_S
                    )
                    self._retire_tried[row] = (now + wait, wait)
                    continue
                if outcome is None and conn is not None:
                    log.warning(
                        "gfs.channel: the unregister of channel %s on GFS %s "
                        "can never be signed (no seed was recorded with it and "
                        "the space key changed) — forgotten; it stays open "
                        "there until that server's idle sweep",
                        channel_id,
                        conn_id,
                    )
                self._retire_tried.pop(row, None)
                await self._conn_repo.delete_channel_withdrawal(
                    row_space, conn_id, channel_id
                )
                if outcome is not None and outcome.kind == "delivered":
                    done += 1
            except Exception:
                log.exception("gfs.channel: a pending withdrawal failed")
        return done

    async def _unregister_one(
        self, space_id: str, channel_id: str, conn: GfsConnection
    ) -> PublishOutcome | None:
        """One anonymous unregister of *channel_id* at *conn*; ``None`` when
        it can never be signed (no seed recorded with the row, and the space
        is gone or its seed is not ours or changed)."""
        # The seed recorded with the row (a retire, 0147) signs even after
        # the space key it derived from is gone; a row without one (a
        # dropped server) is derived from the live seed.
        try:
            channel_seed = await self._conn_repo.get_channel_withdrawal_seed(
                space_id, conn.id, channel_id
            )
        except KeyManagerError:
            # A seed WAS recorded and cannot be read (another KEK, a damaged
            # row). Not "can never confirm": the channel may still be open,
            # so the row stays owed.
            log.warning(
                "gfs.channel: the signing seed recorded for the unregister of "
                "channel %s on GFS %s cannot be read — kept, and it keeps "
                "blocking new signing-key shares for space %s",
                channel_id,
                conn.id,
                space_id,
            )
            return PublishOutcome.transient()
        if channel_seed is None:
            space = await self._spaces.get(space_id)
            if space is None:
                return None
            seed = await self._matching_seed(space)
            if seed is None:
                return None
            channel_seed = derive_channel_seed(seed, space_id, channel_id)
        client = self._gfs.publish_client()
        if client is None:
            return PublishOutcome.transient()

        async def _unregister() -> PublishOutcome:
            body = sign_unregister(
                channel_seed=channel_seed,
                channel_id=channel_id,
                gfs_instance_id=conn.gfs_instance_id,
                gfs_key=self._gfs.addressee_key_for(conn),
                ts=_anon_ts(),
            ).to_wire()
            return await self._post(
                client, f"{conn.inbox_url}{CHANNEL_UNREGISTER_ROUTE}", body, conn
            )

        outcome = await self._keyed(conn, _unregister)
        if outcome.kind == "delivered":
            self._registered.get(channel_id, set()).discard(conn.gfs_instance_id)
        return outcome

    async def on_gfs_disconnect(self, conn: GfsConnection) -> None:
        """The household is disconnecting *conn* (its row is about to go,
        and its pending withdrawals with it): unregister every channel of
        ours that may live there — its pending withdrawals, and each owned
        private space whose list names it and has a channel — from the
        connection object handed in, in the BACKGROUND (the DELETE route
        never waits on a server)."""
        try:
            targets = {
                (row_space, channel_id)
                for row_space, _c, channel_id in await self._conn_repo.list_channel_withdrawals(
                    gfs_id=conn.id
                )
            }
            key = conn.public_key.lower()
            for space in await self._spaces.list_all():
                if (
                    space.space_type not in CHANNEL_TIERS
                    or space.owner_instance_id != self._own_instance_id
                    or space.gfs_servers is None
                    or key not in space.gfs_servers.public_keys()
                ):
                    continue
                stored = await self._spaces.get_gfs_channel(space.id)
                if stored is not None:
                    targets.add((space.id, stored[0]))
        except Exception:
            log.exception("gfs.channel: reading channels on a disconnecting GFS failed")
            return
        if targets:
            self._spawn(self._withdraw_from(conn, sorted(targets)), "disconnect")

    async def _withdraw_from(
        self, conn: GfsConnection, targets: list[tuple[str, str]]
    ) -> None:
        """Best effort: up to :data:`DISCONNECT_UNREGISTER_ATTEMPTS` tries per
        channel (the connection row — and its pending rows — are gone, so
        nothing retries later; the server's idle sweep is the backstop)."""
        for space_id, channel_id in targets:
            for attempt in range(DISCONNECT_UNREGISTER_ATTEMPTS):
                try:
                    outcome = await self._unregister_one(space_id, channel_id, conn)
                except Exception:
                    log.exception(
                        "gfs.channel: unregister on a disconnecting GFS failed"
                    )
                    outcome = None
                if outcome is None or outcome.kind != "transient":
                    break
                if attempt + 1 < DISCONNECT_UNREGISTER_ATTEMPTS:
                    try:
                        await asyncio.wait_for(
                            self._stop.wait(), timeout=DISCONNECT_RETRY_DELAY_S
                        )
                        return  # stopping
                    except TimeoutError:
                        pass

    def follow_later(self, space_id: str) -> None:
        """:meth:`on_servers_changed` in the background (after a GFS
        disconnect re-signed the owner's list)."""
        self._spawn(self.on_servers_changed(space_id), "follow")

    async def on_servers_changed(self, space_id: str) -> set[str]:
        """The owner changed a private space's channel servers (its signed
        list — already stored and on its way to the members): withdraw the
        channel from every server no longer chosen, register it on the
        chosen ones, announce the epoch there and re-grant every member
        household (the grants name the servers). Returns the connection ids
        of chosen servers the channel could not be registered on (empty
        when the space needs no channel yet). Owner only; never raises."""
        try:
            space = await self._spaces.get(space_id)
            if space is None or space.owner_instance_id != self._own_instance_id:
                return set()
            if space.space_type not in CHANNEL_TIERS:
                # Left the private / global tiers: take the channel down
                # (pending withdrawals + this process's registrations, never
                # the new tier's list) and forget it.
                stored = await self._spaces.get_gfs_channel(space_id)
                if stored is not None:
                    await self._retire(space, stored[0])
                else:
                    await self.withdraw_pending(space_id=space_id)
                return set()
            chosen = await self._chosen_capable(space)
            # The servers the list dropped (recorded durably before it was
            # stored): withdrawn first.
            await self.withdraw_pending(space_id=space_id)
            result = await self.reconcile(space_id)
            if result not in ("created", "kept"):
                if result == "retired":
                    await self.distribute(space_id)
                return set()
            await self.announce_epoch(space_id)
            await self.distribute(space_id)
            current = await self._spaces.get_gfs_channel(space_id)
            confirmed = self._registered.get(current[0], set()) if current else set()
            return {c.id for c in chosen if c.gfs_instance_id not in confirmed}
        except Exception:
            log.exception("gfs.channel: following a channel server change failed")
            return set()

    async def distribute(self, space_id: str, *, also: str | None = None) -> int:
        """Send every member household a roster snapshot, which carries its
        grant (v_51 peers only) — after a channel was created outside a
        rotation. ``also`` names a household whose ``space_instances`` row
        may not have landed yet (the seat that triggered the creation)."""
        # v_97 (owner sign-off 3) — the owner reads its GFS space from the
        # channel like every member: its seat, right after the notice that
        # opened the channel (a rotation seats it in ``on_rotation``).
        space = await self._spaces.get(space_id)
        if space is not None and space.owner_instance_id == self._own_instance_id:
            try:
                await self.subscribe(space_id)
            except Exception:
                log.exception("gfs.channel: the owner's seat failed")
        sender = getattr(self._space_service, "send_roster_snapshot", None)
        if sender is None:
            return 0
        done = 0
        targets = list(await self._spaces.list_member_instances(space_id))
        if also is not None and also not in targets:
            targets.append(also)
        for inst in targets:
            if inst == self._own_instance_id:
                continue
            try:
                # Credentials only (the household's own grant, cert, key) —
                # never the whole roster again: a global space may hold
                # thousands of follower households (v_96).
                if await sender(space_id, to_instance_id=inst, credentials_only=True):
                    done += 1
            except Exception:
                log.exception("gfs.channel: snapshot to %s failed", inst)
        return done

    async def _on_features_applied(self, event: SpaceFeaturesApplied) -> None:
        """After an inbound ``SPACE_CONFIG_CHANGED`` was applied: re-read the
        STORED space (the inbound service already validated and pinned it)
        and follow the owner's ``private_gfs`` on a space we are a member
        of."""
        space_id = event.space_id
        space = await self._spaces.get(space_id)
        if space is None or space.owner_instance_id == self._own_instance_id:
            return
        if not channel_on(space):
            # The option went off, or the space left the global tier.
            await self.drop_stale(space_id)
        elif space.space_type is SpaceType.PRIVATE:
            self._spawn(self.subscribe(space_id), "subscribe")
        else:
            # GLOBAL — a grant that arrived before the config that made the
            # space global takes its seat now. Only when this process holds
            # no seat for the current grant yet: every applied config change
            # fires this on every follower household, and an unconditional
            # subscribe would be one signed POST per household per edit.
            grant = await self.current_grant(space_id)
            if grant is not None and (
                (space_id, grant.channel_id, grant.epoch) not in self._seated
            ):
                self._spawn(self.subscribe(space_id), "subscribe")

    async def drop_stale(self, space_id: str) -> bool:
        """Member side: leave a channel we may no longer use — the owner
        turned ``private_gfs`` off, or the current epoch came without a grant
        though an earlier one carried one (the owner retired the channel or
        removed us from it). Unsubscribes at the servers the last grant
        named and forgets the channel. ``True`` when a seat was dropped."""
        space = await self._spaces.get(space_id)
        if space is None or space.owner_instance_id == self._own_instance_id:
            return False
        stored = await self._spaces.get_gfs_channel(space_id)
        if stored is None:
            return False
        grant = await self.current_grant(space_id)
        if grant is not None and channel_on(space):
            return False  # still ours to use
        if grant is None:
            grant = await self._previous_grant(space_id)
        gfs_ids = grant.gfs_ids if grant is not None else ()
        await self._spaces.set_gfs_channel(space_id, None, None)
        if gfs_ids:
            await self._unsubscribe_all(stored[0], gfs_ids)
        log.info(
            "gfs.channel: left channel %s of private space %s (no grant for "
            "the current epoch, or the owner turned the connection server off)",
            stored[0],
            space_id,
        )
        return True

    async def _previous_grant(self, space_id: str) -> GfsChannelGrant | None:
        """The newest stored grant below the current epoch that still names
        the stored channel."""
        epoch = await self._crypto.get_current_epoch(space_id)
        if epoch is None:
            return None
        found = await self._keys.latest_gfs_channel_before(space_id, epoch)
        if found is None:
            return None
        return await self.own_grant(space_id, found[0])

    async def _on_seat_live(self, event: SpaceRemoteSeatLive) -> None:
        self._spawn(self._after_seat(event.space_id, event.instance_id), "seat")

    async def _on_peer_transport(self, event: PeerTransportChanged) -> None:
        """A peer's DataChannel just opened (a reconnect after a blip)."""
        if event.transport == "rtc":
            await self._host_back(event.instance_id)

    async def _on_peer_advertised(self, event: PeerCapabilitiesAdvertised) -> None:
        """A peer re-advertised its capabilities — it does on every startup:
        a host that was down is back."""
        await self._host_back(event.instance_id)

    async def _host_back(self, host: str) -> None:
        """When ``host`` is the host of a private space where we hold a grant
        but no usable seat (a publish-only grant, or a pass for servers we
        are not connected to), ask it for a catch-up sync shortly — that is
        how the other members' items, which only reached the host while it
        was away, reach us. One pending catch-up per space."""
        if self._sync is None:
            return
        for space in await self._spaces.list_all():
            if (
                space.space_type not in CHANNEL_TIERS
                or space.owner_instance_id != host
                or space.id in self._catching_up
            ):
                continue
            grant = await self.current_grant(space.id)
            if grant is None:
                continue
            if grant.channel_pass is not None and await self._capable_in(grant.gfs_ids):
                # We hold a seat on a server we are connected to: the
                # others' items reached us live.
                continue
            log.info(
                "gfs.channel: host of %s is back — catch-up sync in %.0f s",
                space.id,
                HOST_RETURN_SYNC_DELAY_S,
            )
            self._catching_up.add(space.id)
            self._spawn(self._catch_up_later(space.id, host), "catch-up")

    async def _catch_up_later(self, space_id: str, host: str) -> None:
        # Let the host drain its relay queue (the link-joined members' items)
        # before it serves the sync.
        try:
            try:
                await asyncio.wait_for(
                    self._stop.wait(), timeout=HOST_RETURN_SYNC_DELAY_S
                )
                return  # stopping
            except TimeoutError:
                pass
            if self._sync is not None:
                await self._sync.enqueue_sync_for_space(
                    space_id=space_id, peer_instance_id=host
                )
        finally:
            self._catching_up.discard(space_id)

    async def _after_seat(self, space_id: str, instance_id: str) -> None:
        """A remote seat went live: create the channel if this made the space
        qualify, announce it, then hand every member household its grant in
        a roster snapshot. A joiner of a space whose channel already exists
        got its grant in the redeem ACK (built once its seat exists), so a
        snapshot here would only race the ACK it follows."""
        try:
            if await self.reconcile(space_id, joining=instance_id) == "created":
                await self.announce_epoch(space_id)
                await self.distribute(space_id, also=instance_id)
        except Exception:
            log.exception("gfs.channel: reconcile after a seat failed")

    async def on_member_seated(self, space_id: str, instance_id: str) -> bool:
        """A member household of a space we own just said it is seated (its
        "seated" card, :meth:`SpaceMemberDirectory.attach_on_seated`): send
        its grant again in a roster snapshot. The one :meth:`distribute`
        sent when its seat went live can beat its own seat — a joiner over
        an existing seat is seated only after the ACK it awaits — and its
        mailbox gate refuses a frame for a space it is not seated in yet.
        Only where there is a grant for it. Returns whether one was sent."""
        space = await self._spaces.get(space_id)
        if space is None or space.owner_instance_id != self._own_instance_id:
            return False
        if await self.grant_for_peer(space_id, instance_id) is None:
            return False
        sender = getattr(self._space_service, "send_roster_snapshot", None)
        if sender is None:
            return False
        return bool(
            await sender(space_id, to_instance_id=instance_id, credentials_only=True)
        )

    async def on_rotation(self, space_id: str) -> int:
        """At every content-key rotation, BEFORE the member rekey: the owner
        reconciles (so a space that lost its last remote member, or whose
        owner turned ``private_gfs`` off, retires its channel, and a newly
        qualifying one gets it in this rekey), then any seed holder announces
        the new epoch. Never raises."""
        try:
            await self.reconcile(space_id)
            # A delegated admin does NOT renew its own seat here: right
            # after its own (anonymous) notice it would be the first
            # identified subscribe on the new epoch. It renews when the
            # members do — on the rekey (:meth:`on_rekey_sent`).
            announced = await self.announce_epoch(space_id)
            space = await self._spaces.get(space_id)
            if space is not None and space.owner_instance_id == self._own_instance_id:
                # v_97 — the owner's seat moves to the new epoch (a "not
                # yet" is retried from the queue until the notice landed).
                self._spawn(self.subscribe(space_id), "owner-seat")
            return announced
        except Exception:
            log.exception("gfs.channel: rotation hook failed")
            return 0

    async def on_rekey_sent(self, space_id: str) -> bool:
        """The member rekey of a content-key rotation WE ran just went out.
        Every member household renews its channel seat when that rekey
        reaches it (:meth:`accept_grant`); the household that rotated has
        no rekey to receive, so it takes its own copy of the grant here —
        the same trigger, and through the same :meth:`accept_grant`. A
        no-op for the owner and for a household without a seat to renew.
        ``True`` when a grant was stored. Never raises."""
        try:
            return await self._renew_own_grant(space_id)
        except Exception:
            log.exception("gfs.channel: renewing our own seat failed")
            return False

    async def _renew_own_grant(self, space_id: str) -> bool:
        """A delegated admin that rotated the content key issues its OWN
        grant for the new epoch, as its rekey carries every other member's:
        same channel and servers, a seat pass if it held one, the writer
        key if it held one — and applies it exactly as a member applies
        the one a rekey brings (:meth:`accept_grant`: store, then take the
        seat). ``True`` when a grant was stored.

        PRIVACY: nobody else can issue it — the rekey comes from us — and
        without it our seat was the one seat on the channel left on the old
        epoch's pass after that rotation: the connection server could tell
        which household holds the signing key. WHEN matters as much, so
        there is no moment of our own: it runs when our rekey went out
        (:meth:`on_rekey_sent` — the members renew on that same rekey), or,
        had we stopped before that, on our next reconnect to a channel
        server, when every household re-takes its seats (:meth:`heal`).
        Never on a timer and never with a random delay.

        Only a renewal: a seed holder that holds no grant (never seated)
        takes none, and the OWNER never holds one at all (it would
        subscribe and name itself)."""
        space = await self._spaces.get(space_id)
        if (
            space is None
            or space.space_type not in CHANNEL_TIERS
            or space.owner_instance_id == self._own_instance_id
        ):
            return False
        found = await self._channel_seed(space)
        seed = await self._matching_seed(space)
        epoch = await self._crypto.get_current_epoch(space_id)
        if found is None or seed is None or epoch is None:
            return False
        if await self.own_grant(space_id, epoch) is not None:
            return False
        held = await self._delegate_grant(space_id)
        if held is None or held.epoch >= epoch:
            return False
        channel_id, channel_seed = found
        offset = derive_channel_epoch_offset(seed, space_id, channel_id)
        wire_epoch = int(epoch) + offset
        grant = GfsChannelGrant(
            channel_suite="ed25519",
            space_id=space_id,
            channel_id=channel_id,
            channel_pk=channel_pk_of(channel_seed),
            epoch=int(epoch),
            epoch_offset=offset,
            gfs_ids=held.gfs_ids,
            binding_sig_suite="ed25519",
            binding_sig="",
            channel_pass=(
                issue_channel_pass(
                    channel_seed=channel_seed,
                    channel_id=channel_id,
                    epoch=wire_epoch,
                    instance_pk=self._own_pk,
                )
                if held.channel_pass is not None
                else None
            ),
            writer_key=(
                issue_channel_writer_key(
                    space_seed=seed,
                    space_id=space_id,
                    channel_id=channel_id,
                    epoch=wire_epoch,
                )
                if held.writer_key is not None
                else None
            ),
        )
        return await self.accept_grant(
            space_id, bind_grant(grant, space_seed=seed).to_wire()
        )

    async def heal(self, gfs_id: str) -> int:
        """On a GFS (re)connect: the owner reconciles every private space it
        owns (re-registering is idempotent; a newly capable server or an
        upgrade gets channels created and distributed) and re-announces;
        members re-subscribe. Fail-soft per space."""
        conn = await self._conn_repo.get(gfs_id)
        if conn is None or conn.status != "active":
            return 0
        # A (re)connect restarts this server's take-over grace: what it
        # answers before we caught up is never evidence.
        self._connected_at[conn.id] = _monotonic()
        # Withdrawals this server still owes us (it was down, or suspended).
        await self.withdraw_pending(gfs_id=conn.id, force=True)
        supported = await self._gfs.private_channels_supported(conn)
        if self._capability_hook is not None and (
            supported or not self._gfs.capability_unknown(conn)
        ):
            try:
                await self._capability_hook(conn, capable=supported)
            except Exception:
                log.exception("gfs.channel: capability follow-up failed")
        if not supported:
            return 0
        done = 0
        for space in await self._spaces.list_all():
            if space.space_type not in CHANNEL_TIERS:
                continue
            try:
                if space.owner_instance_id == self._own_instance_id:
                    result = await self.reconcile(space.id)
                    if result in ("created", "kept"):
                        # A fresh channel is new on EVERY server it was
                        # registered on, not only this one.
                        await self.announce_epoch(
                            space.id, only=None if result == "created" else gfs_id
                        )
                        done += 1
                    if result == "created":
                        await self.distribute(space.id)
                    if result in ("created", "kept"):
                        # v_97 — the owner reads its GFS space's channel
                        # like every member: its own seat.
                        await self.subscribe(space.id, only=gfs_id)
                else:
                    # A delegated admin that rotated and stopped before
                    # its rekey went out: its own seat is renewed with
                    # everyone's re-take (no-op otherwise).
                    await self._renew_own_grant(space.id)
                    if await self.subscribe(space.id, only=gfs_id):
                        done += 1
            except Exception:
                log.exception("gfs.channel: heal failed for a channel space")
        return done

    async def on_gfs_rebound(self, gfs_id: str) -> None:
        """A connection adopted its server's new public id (the GFS
        connection service's rebind hook). In the background, the owner
        re-registers each private space's channel there under the new id,
        re-announces, and re-issues every member's grant — grants name
        servers by id, so ones naming the old id would stop matching once
        the members rebind too."""
        self._spawn(self._after_rebind(gfs_id), "rebind")

    async def _after_rebind(self, gfs_id: str) -> None:
        conn = await self._conn_repo.get(gfs_id)
        if conn is None or conn.status != "active":
            return
        for space in await self._spaces.list_all():
            if (
                space.space_type not in CHANNEL_TIERS
                or space.owner_instance_id != self._own_instance_id
            ):
                continue
            try:
                result = await self.reconcile(space.id)
                if result in ("created", "kept"):
                    await self.announce_epoch(
                        space.id, only=None if result == "created" else gfs_id
                    )
                    await self.distribute(space.id)
            except Exception:
                log.exception("gfs.channel: re-issue after a rebind failed")

    # ── Epoch notices (any seed holder) ──────────────────────────────────

    async def _channel_gfs_ids(self, space: Space) -> tuple[str, ...]:
        """Where the channel lives: the capable servers the owner chose that
        confirmed its registration; a delegated admin reuses the servers its
        own grant names."""
        if space.owner_instance_id == self._own_instance_id:
            stored = await self._spaces.get_gfs_channel(space.id)
            if stored is None:
                return ()
            confirmed = self._registered.get(stored[0], set())
            return tuple(
                sorted(
                    c.gfs_instance_id
                    for c in await self._chosen_capable(space)
                    if c.gfs_instance_id in confirmed
                )
            )
        grant = await self._delegate_grant(space.id)
        return grant.gfs_ids if grant is not None else ()

    async def _grant_gfs_ids(self, space: Space) -> tuple[str, ...]:
        """The servers a grant we issue or publish with names (at most
        :data:`MAX_GRANT_GFS_IDS`): :meth:`_channel_gfs_ids`; on the OWNER,
        when this process has not re-registered the channel yet (a restart
        before the reconnect's heal, the GFS unreachable), the chosen
        capable servers — the channel lives there. A server that lost it
        refuses, and that subscribe / item is retried like any transient
        failure; without the fallback an owner rekey in that window issued
        no grant and every seat dropped (``drop_stale``)."""
        gfs_ids = await self._channel_gfs_ids(space)
        if not gfs_ids and space.owner_instance_id == self._own_instance_id:
            gfs_ids = tuple(
                sorted(c.gfs_instance_id for c in await self._chosen_capable(space))
            )
        return gfs_ids[:MAX_GRANT_GFS_IDS]

    async def _delegate_grant(self, space_id: str) -> GfsChannelGrant | None:
        """A delegated admin's newest grant for the space's channel: the one
        for our latest epoch, else the newest stored below it — right after
        its OWN rotation it holds no grant for the new epoch yet (it takes
        its own once its rekey went out, :meth:`on_rekey_sent`), and
        must still announce that epoch to the channel's servers."""
        latest = await self._keys.get_latest(space_id)
        if latest is None:
            return None
        grant = await self.own_grant(space_id, latest.epoch)
        if grant is not None:
            return grant
        found = await self._keys.latest_gfs_channel_before(space_id, latest.epoch)
        if found is None:
            return None
        return await self.own_grant(space_id, found[0])

    async def _notice_targets(self, space: Space) -> list[GfsConnection]:
        """Where an epoch notice goes. The OWNER: its own registered
        connections the channel lives on. A delegated admin (v_57): every
        chosen channel server its grant names, including ones it never
        connected to (a listing target, proof-checked) — the notice is
        channel-key signed and names no household, so it may go anywhere a
        member's anonymous item goes; otherwise, while the owner is offline,
        a server the admin never joined would refuse the new epoch."""
        if space.owner_instance_id == self._own_instance_id:
            return await self._capable_in(await self._channel_gfs_ids(space))
        grant = await self._delegate_grant(space.id)
        if grant is None:
            return []
        return await self._anon_targets(space.id, grant)

    async def announce_epoch(self, space_id: str, *, only: str | None = None) -> int:
        """Tell the channel's servers the current content epoch (and the
        channel writer key pin). Any seed holder whose seed matches
        the pin; no-op without a channel. Returns how many accepted on the
        first attempt (a 429 lands later from the retry queue)."""
        space = await self._spaces.get(space_id)
        if space is None or space.space_type not in CHANNEL_TIERS:
            return 0
        found = await self._channel_seed(space)
        if found is None:
            return 0
        epoch = await self._crypto.get_current_epoch(space_id)
        if epoch is None:
            return 0
        # The notice names its channel: replayed after that channel was
        # replaced it has nothing left to send (done). Notices of one channel
        # keep their order (each epoch pins its own writer key).
        item = GfsPublish(
            space_id=space_id,
            event_type=_KIND_NOTICE,
            payload={"channel_id": found[0], "epoch": epoch},
        )
        done = 0
        for conn in await self._notice_targets(space):
            if only is not None and conn.id != only:
                continue
            if await self._first_attempt(conn, item):
                done += 1
        return done

    async def _post_notice(
        self, conn: GfsConnection, space_id: str, data: dict
    ) -> PublishOutcome:
        space = await self._spaces.get(space_id)
        if space is None:
            return PublishOutcome.permanent()
        seed = await self._matching_seed(space)
        found = await self._channel_seed(space)
        if seed is None or found is None:
            return PublishOutcome.permanent()
        channel_id, channel_seed = found
        if data.get("channel_id") != channel_id:
            # Its channel was replaced (a fresh one after a rotation or a
            # heal): nothing left to send — the fresh channel is announced
            # on its own.
            return PublishOutcome.delivered()
        # The wire epoch: content epoch + the channel's secret offset.
        offset = derive_channel_epoch_offset(seed, space_id, channel_id)
        epoch = int(data["epoch"]) + offset
        # The channel writer key is pinned on every notice: members publish
        # with it (anonymously — the one publish mode).
        wkc = issue_channel_writer_key(
            space_seed=seed, space_id=space_id, channel_id=channel_id, epoch=epoch
        ).writer_key_cert
        body = sign_notice(
            channel_seed=channel_seed,
            channel_id=channel_id,
            gfs_instance_id=conn.gfs_instance_id,
            gfs_key=self._gfs.addressee_key_for(conn),
            # Exact, not jittered: only seed holders send notices.
            ts=datetime.now(UTC).isoformat(),
            epoch=epoch,
            writer_key_cert=wkc,
        ).to_wire()
        try:
            # Anonymous: the shared cookie-less session, or a listing
            # target's own pinned one (a delegated admin's notice, v_57).
            async with self._gfs.anon_session(conn) as client:
                if client is None:
                    return PublishOutcome.permanent()
                outcome, held = await self._post_reading(
                    client, f"{conn.inbox_url}{CHANNEL_EPOCH_ROUTE}", body, conn
                )
        except OutboundFetchRefused as exc:
            return refusal_outcome(exc)
        if outcome.kind == "transient":
            now = await self._channel_seed(space)
            if now is None or now[0] != channel_id:
                # Replaced while this one was in flight: nothing to retry.
                return PublishOutcome.delivered()
        if (
            held is None
            or space.owner_instance_id != self._own_instance_id
            or not self._caught_up(conn)
        ):
            return outcome
        # Compare against the CURRENT epoch, not the (possibly stale) one
        # this notice was queued with: a rotation that landed since moved us.
        current = await self._crypto.get_current_epoch(space_id)
        writer_pk: str | None = wkc.writer_pk
        if current is not None and current + offset > epoch:
            epoch = current + offset
            # The server's ``writer_pk`` answers for the epoch we SENT, not
            # this one: never compare a pin across epochs.
            writer_pk = None
        if self._channel_taken_over(held, epoch=epoch, writer_pk=writer_pk):
            # Another channel-key holder (a seed holder) moved the channel
            # past us — stepping its epoch, or pinning another writer key —
            # which locks our members out. Never fight: a fresh channel.
            log.warning(
                "gfs.channel: channel %s was moved past this owner's epoch on "
                "GFS %s — starting a fresh one",
                channel_id,
                conn.id,
            )
            self._spawn(self._self_heal(space_id, channel_id), "self-heal")
        return outcome

    def _caught_up(self, conn: GfsConnection) -> bool:
        """Whether this process has been running, and connected to ``conn``,
        for the take-over grace."""
        since = max(self._started_at, self._connected_at.get(conn.id, 0.0))
        return _monotonic() - since >= HEAL_GRACE_S

    @staticmethod
    def _channel_taken_over(held: dict, *, epoch: int, writer_pk: str | None) -> bool:
        """Whether the server's answer to our own notice shows another key
        holder got there first: an epoch above ours, or a writer key
        pin for exactly our epoch that is not ours. A missing or malformed
        field is no information — never a take-over."""
        server_epoch = held.get("epoch")
        if (
            not isinstance(server_epoch, int)
            or isinstance(server_epoch, bool)
            or not 0 <= server_epoch <= _MAX_WIRE_EPOCH
        ):
            return False
        if server_epoch > epoch:
            return True
        held_pk = held.get("writer_pk")
        return (
            writer_pk is not None
            and server_epoch == epoch
            and isinstance(held_pk, str)
            and held_pk != ""
            and held_pk != writer_pk
        )

    async def _claim_heal(self, space_id: str, channel_id: str) -> bool:
        """Take this space's take-over replacement slot: at most one per
        :data:`HEAL_COOLDOWN_S`, persisted on the space row so a restart
        does not reset it. ``False`` (with a WARNING) inside the cooldown."""
        now = _utcnow()
        last = await self._spaces.get_gfs_channel_healed_at(space_id)
        if last is not None:
            try:
                since = now - datetime.fromisoformat(last)
            except TypeError, ValueError:
                since = timedelta(0)
            if since < timedelta(seconds=HEAL_COOLDOWN_S):
                log.warning(
                    "gfs.channel: channel %s looks taken over or squatted, but "
                    "this space already replaced its channel %s ago — keeping "
                    "it (cooldown %d s)",
                    channel_id,
                    since,
                    HEAL_COOLDOWN_S,
                )
                return False
        await self._spaces.set_gfs_channel_healed_at(space_id, now.isoformat())
        return True

    async def _self_heal(self, space_id: str, channel_id: str) -> None:
        """Replace a channel another key holder took over (rate-limited per
        space by :meth:`_claim_heal`)."""
        if space_id in self._healing:
            return
        self._healing.add(space_id)
        try:
            stored = await self._spaces.get_gfs_channel(space_id)
            if stored is None or stored[0] != channel_id:
                return
            if not await self._claim_heal(space_id, channel_id):
                return
            if await self.reconcile(space_id, fresh=True) == "created":
                await self.announce_epoch(space_id)
                await self.distribute(space_id)
        except Exception:
            log.exception("gfs.channel: self-heal failed")
        finally:
            self._healing.discard(space_id)

    async def _post_reading(
        self,
        client: AsyncClient,
        url: str,
        body: dict,
        conn: GfsConnection,
    ) -> tuple[PublishOutcome, dict | None]:
        """:meth:`_post`, also returning a 200's JSON body."""
        try:
            resp = await client.post(
                url, json=body, follow_redirects=False, timeout=_HTTP_TIMEOUT
            )
            outcome = classify_publish_status(
                resp.status_code, resp.headers.get("Retry-After")
            )
            if refused_gfs_key(body, resp.status_code, await refusal_detail(resp)):
                self._gfs.forget_addressee_key(conn)
            held: dict | None = None
            if resp.status_code == 200:
                try:
                    parsed = response_json(resp)
                except UnexpectedContentType, ValueError:
                    parsed = None
                held = parsed if isinstance(parsed, dict) else None
            if outcome.kind != "delivered":
                # A 429 is the one-epoch-a-minute bound the retry queue
                # waits out (its give-up is the WARNING).
                (log.info if resp.status_code == 429 else log.warning)(
                    "gfs.channel: GFS %s answered HTTP %d (%s) on epoch",
                    conn.id,
                    resp.status_code,
                    outcome.kind,
                )
            return outcome, held
        except (TimeoutError, WirehawkError) as exc:
            log.warning(
                "gfs.channel: GFS %s unreachable: %s",
                conn.id,
                exc or type(exc).__name__,
            )
            return PublishOutcome.transient(), None

    # ── Grants (any seed holder) ─────────────────────────────────────────

    async def grant_for_peer(
        self, space_id: str, instance_id: str, *, epoch: int | None = None
    ) -> dict | None:
        """The channel grant to deliver to peer ``instance_id`` at ``epoch``
        (default: our current content epoch), or ``None`` — not v_51, not a
        private space with a channel we can sign for, no live seat, or no
        known identity key. Never to the space's OWNER household: it must not
        hold a grant, or it would subscribe (and publish) and name itself."""
        if self._federation is None or instance_id == self._own_instance_id:
            return None
        # A mesh-only member (no ``remote_instances`` row) is judged by the
        # version it claimed over the mesh; an unknown one gets nothing.
        if not await self._federation.space_member_supports(
            instance_id, min_version=FederationCapability.MIN_FOR_PRIVATE_CHANNELS
        ):
            return None
        space = await self._spaces.get(space_id)
        if (
            space is None
            or space.space_type not in CHANNEL_TIERS
            or instance_id == space.owner_instance_id
        ):
            return None
        # v_96 — a global space's channel: only to a household that maps a
        # channel frame to a global space and seats followers on it (an
        # older one keeps the federation path, the v_51 fallback).
        if (
            space.space_type is SpaceType.GLOBAL
            and not await self._federation.space_member_supports(
                instance_id,
                min_version=FederationCapability.MIN_FOR_SUBSCRIBER_SEATS,
            )
        ):
            return None
        found = await self._channel_seed(space)
        seed = await self._matching_seed(space)
        if found is None or seed is None:
            return None
        if not await self._live_seat(space_id, instance_id):
            return None
        if epoch is None:
            latest = await self._keys.get_latest(space_id)
            if latest is None:
                return None
            epoch = latest.epoch
        pk = await self._writer_certs.verified_instance_pk(instance_id)
        if pk is None or len(pk) != 32:
            return None
        gfs_ids = await self._grant_gfs_ids(space)
        if not gfs_ids:
            return None
        channel_id, channel_seed = found
        offset = derive_channel_epoch_offset(seed, space_id, channel_id)
        wire_epoch = int(epoch) + offset
        # The cert's issuance rules (a follower household below v_96 is
        # issued no cert, so no writer key either).
        scope = (
            await self._writer_certs.issuable_entitlement(space, instance_id)
        ).scope
        # The channel writer key, to a v_90 writer: the one way to publish —
        # ANONYMOUSLY, to every channel server, including the ones it never
        # connected to.
        anon_writer = scope is not None and (
            await self._federation.space_member_supports(
                instance_id,
                min_version=FederationCapability.MIN_FOR_ANON_MEMBER_PUBLISH_ONLY,
            )
        )
        writer_key = (
            issue_channel_writer_key(
                space_seed=seed,
                space_id=space_id,
                channel_id=channel_id,
                epoch=wire_epoch,
            )
            if anon_writer
            else None
        )
        # Who takes a seat: a link-joined household always (it reaches the
        # host only over the server anyway). With the owner's ``private_gfs``
        # ON, every member household too — paired and mesh-only — so all of
        # them receive each other's items while the host is offline: the
        # owner's explicit opt-in to the server learning those households.
        # Without the option a paired member's grant would be publish-only
        # (#815) — but a space with the option OFF has no channel at all.
        # A global space (v_96): every member AND follower household — the
        # channel is how the space's content reaches GFS-reached households.
        seated = (
            space.space_type is SpaceType.GLOBAL
            or space.features.private_gfs
            or await self._is_link_joined(space_id, instance_id)
        )
        if not seated and writer_key is None:
            return None
        grant = GfsChannelGrant(
            channel_suite="ed25519",
            space_id=space_id,
            channel_id=channel_id,
            channel_pk=channel_pk_of(channel_seed),
            epoch=int(epoch),
            epoch_offset=offset,
            gfs_ids=tuple(gfs_ids),
            binding_sig_suite="ed25519",
            binding_sig="",
            channel_pass=(
                issue_channel_pass(
                    channel_seed=channel_seed,
                    channel_id=channel_id,
                    epoch=wire_epoch,
                    instance_pk=pk,
                )
                if seated
                else None
            ),
            writer_key=writer_key,
        )
        return bind_grant(grant, space_seed=seed).to_wire()

    # ── Holding (member households) ──────────────────────────────────────

    async def accept_grant(self, space_id: str, raw: object) -> bool:
        """Verify + store a grant a seed holder delivered to us; switch to
        its channel (unsubscribing an old one) and subscribe when it is for
        the current epoch. ``True`` when stored. WARNING on a bad grant."""
        if raw is None or self._kek is None:
            return False
        space = await self._spaces.get(space_id)
        if (
            space is None
            or space.space_type not in CHANNEL_TIERS
            or space.owner_instance_id == self._own_instance_id
        ):
            # The owner never holds a grant (a delegated admin's rekey may
            # carry one for it): it would subscribe and name itself.
            return False
        try:
            grant = GfsChannelGrant.from_wire(raw)
            verify_grant(
                grant,
                space_pubkey=bytes.fromhex(space.identity_public_key),
                space_id=space_id,
                own_pk=self._own_pk,
            )
        except ValueError as exc:
            log.warning("gfs.channel: grant for space %s refused: %s", space_id, exc)
            return False
        # No first-come claim on the id: another space's owner could bind a
        # grant to our space's channel id and block the real one. Several
        # spaces may name an id; inbound frames try each (the content key
        # decides).
        # Store first, switch second: a grant that can't be kept (no key for
        # its epoch yet) must not move us off the channel we use.
        wrapped = self._kek.encrypt(
            canonical(grant.to_wire()),
            associated_data=_grant_aad(space_id, grant.epoch),
        )
        stored = await self._keys.set_gfs_channel(space_id, grant.epoch, wrapped)
        if not stored:
            log.info(
                "gfs.channel: grant for space %s epoch %d: no key for that epoch",
                space_id,
                grant.epoch,
            )
            return False
        previous = await self._spaces.get_gfs_channel(space_id)
        current_epoch = await self._crypto.get_current_epoch(space_id)
        if (
            previous is not None
            and previous[0] != grant.channel_id
            and current_epoch is not None
            and grant.epoch < current_epoch
        ):
            # A late grant for an older epoch never moves us back to a
            # channel the owner has since replaced; it is kept for its epoch.
            return True
        if (
            previous is None or previous[0] != grant.channel_id
        ) and not await self._spaces.set_gfs_channel(
            space_id, grant.channel_id, grant.channel_pk
        ):
            log.warning(
                "gfs.channel: switching space %s to its channel failed", space_id
            )
            return False
        if previous is not None and previous[0] != grant.channel_id:
            self._spawn(
                self._unsubscribe_all(previous[0], grant.gfs_ids), "unsubscribe"
            )
        if grant.epoch == current_epoch and grant.channel_pass is not None:
            self._spawn(self.subscribe(space_id), "subscribe")
        return True

    async def own_grant(self, space_id: str, epoch: int) -> GfsChannelGrant | None:
        """The stored grant for ``(space, epoch)`` while it still verifies
        against the CURRENT pin and names the space's current channel."""
        if self._kek is None:
            return None
        wrapped = await self._keys.get_gfs_channel(space_id, epoch)
        space = await self._spaces.get(space_id)
        current = await self._spaces.get_gfs_channel(space_id)
        if wrapped is None or space is None or current is None:
            return None
        try:
            raw = self._kek.decrypt(
                wrapped, associated_data=_grant_aad(space_id, epoch)
            )
            grant = GfsChannelGrant.from_wire(nbjson.loads(raw))
            verify_grant(
                grant,
                space_pubkey=bytes.fromhex(space.identity_public_key),
                space_id=space_id,
                own_pk=self._own_pk,
            )
        except Exception as exc:
            log.info(
                "gfs.channel: stored grant for space %s no longer holds: %s",
                space_id,
                exc,
                exc_info=True,
            )
            return None
        if grant.epoch != epoch or grant.channel_id != current[0]:
            return None
        return grant

    async def current_grant(self, space_id: str) -> GfsChannelGrant | None:
        epoch = await self._crypto.get_current_epoch(space_id)
        if epoch is None:
            return None
        return await self.own_grant(space_id, epoch)

    async def ring_connections(
        self, space_id: str
    ) -> tuple[str, list[GfsConnection]] | None:
        """v_97 — ``(channel_id, connections)`` this household reads the
        space's channel ring on: the channel's servers (the owner's chosen
        and confirmed ones, else our grant's) that we are connected to and
        that prove ``channel_ring``. ``None`` for a space with no channel
        here."""
        space = await self._spaces.get(space_id)
        stored = await self._spaces.get_gfs_channel(space_id)
        if space is None or stored is None or not channel_on(space):
            return None
        gfs_ids = await self._channel_gfs_ids(space)
        if not gfs_ids and space.owner_instance_id == self._own_instance_id:
            gfs_ids = await self._grant_gfs_ids(space)
        conns = [
            c
            for c in await self._capable_in(gfs_ids)
            if await self._gfs.channel_ring_supported(c)
        ]
        return stored[0], conns

    async def has_channel(self, space_id: str) -> bool:
        """Whether this private space currently uses a channel here (the
        owner's own, or a member's grant)."""
        return await self._spaces.get_gfs_channel(space_id) is not None

    # ── Seats (identified, like a follower) ──────────────────────────────

    async def seat_grant(self, space_id: str) -> GfsChannelGrant | None:
        """The grant we take our seat with: our stored one, or — the OWNER,
        which holds none (v_97, owner sign-off 3: the owner takes a seat in
        its own GFS space like every member) — the publisher grant it
        derives from its seed, with a pass for its own key."""
        grant = await self.current_grant(space_id)
        if grant is not None:
            return grant
        space = await self._spaces.get(space_id)
        if (
            space is None
            or space.owner_instance_id != self._own_instance_id
            # Fable M3: never a seat for a space gone or off the GFS.
            or space.dissolved
            or not channel_on(space)
        ):
            return None
        epoch = await self._crypto.get_current_epoch(space_id)
        found = await self._channel_seed(space)
        if epoch is None or found is None:
            return None
        published = await self._publisher_grant(space_id, epoch)
        if published is None:
            return None
        channel_id, channel_seed = found
        return replace(
            published,
            channel_pass=issue_channel_pass(
                channel_seed=channel_seed,
                channel_id=channel_id,
                epoch=published.channel_epoch,
                instance_pk=self._own_pk,
            ),
        )

    async def subscribe(self, space_id: str, *, only: str | None = None) -> int:
        """Take our fan-out seat on the channel's servers with the current
        grant's pass (the owner's: :meth:`seat_grant`). Fail-soft per
        server. Returns how many accepted."""
        space = await self._spaces.get(space_id)
        if space is None or not channel_on(space):
            # Defence in depth: never a seat for a space whose stored option
            # is OFF (or that is no longer global), whatever grant we hold.
            return 0
        grant = await self.seat_grant(space_id)
        if grant is None or grant.channel_pass is None:
            # A publish-only member never takes a seat.
            return 0
        if not await holds_seat(self._spaces, space_id, roles=SEAT_ROLES):
            # No person of ours holds a seat any more (removed at a
            # rotation: our last pass closed): no seat on the channel.
            return 0
        done = 0
        item = GfsPublish(
            space_id=space_id,
            event_type=_KIND_SUBSCRIBE,
            payload={"channel_id": grant.channel_id, "epoch": grant.epoch},
        )
        for conn in await self._capable_in(grant.gfs_ids):
            if only is not None and conn.id != only:
                continue
            # The one send path: a "not yet" (429) is retried from the queue.
            if await self._first_attempt(conn, item):
                done += 1
        return done

    async def _post_subscribe(
        self, conn: GfsConnection, space_id: str, data: dict
    ) -> PublishOutcome:
        """Take our seat with the pass of the grant *data* names — only while
        it is still the current one (a replay for an older grant is dropped:
        the newer grant subscribes itself)."""
        space = await self._spaces.get(space_id)
        grant = await self.seat_grant(space_id)
        if (
            space is None
            or not channel_on(space)
            or grant is None
            or grant.channel_pass is None
            or grant.channel_id != data.get("channel_id")
            or grant.epoch != data.get("epoch")
        ):
            # Superseded (a newer grant subscribes itself) or gone: nothing
            # is left to send — done, not a refusal.
            return PublishOutcome.delivered()
        req = ChannelSubscribeRequest(
            instance_id=self._own_instance_id,
            gfs_instance_id=conn.gfs_instance_id,
            gfs_key=self._gfs.addressee_key_for(conn),
            channel_id=grant.channel_id,
            ts=datetime.now(UTC).isoformat(),
            signature="",
            channel_pass=grant.channel_pass,
        )
        sig = sign_ed25519(self._own_seed, canonical(req.signing_payload()))
        answers: list[dict] = []
        outcome = await self._post(
            self._gfs.client(),
            f"{conn.inbox_url}{CHANNEL_SUBSCRIBE_ROUTE}",
            replace(req, signature=b64url_encode(sig)).to_wire(),
            conn,
            queued=True,
            log_refusal=False,  # judged below: superseded or a fault
            answer=answers,
        )
        if outcome.kind == "delivered":
            self._seated.add((space_id, grant.channel_id, grant.epoch))
            if self._seat_listener is not None and answers:
                try:
                    await self._seat_listener(conn.id, grant.channel_id, answers[0])
                except Exception:
                    log.warning("gfs.channel: seat listener failed", exc_info=True)
        elif outcome.kind == "permanent":
            now = await self.current_grant(space_id)
            if now is None or (now.channel_id, now.epoch) != (
                grant.channel_id,
                grant.epoch,
            ):
                # Refused (that epoch closed) and our grant moved on
                # meanwhile: nothing is wrong — the newer grant subscribes
                # itself. Done.
                log.info(
                    "gfs.channel: GFS %s refused the seat of a superseded "
                    "grant for space %s — the newer grant takes its own",
                    conn.id,
                    space_id,
                )
                return PublishOutcome.delivered()
            log.warning(
                "gfs.channel: GFS %s refused our seat for space %s with its "
                "current grant",
                conn.id,
                space_id,
            )
        return outcome

    async def _unsubscribe_all(self, channel_id: str, gfs_ids: tuple[str, ...]) -> None:
        for conn in await self._capable_in(gfs_ids):

            async def _unsubscribe(conn: GfsConnection = conn) -> PublishOutcome:
                req = ChannelUnsubscribeRequest(
                    instance_id=self._own_instance_id,
                    gfs_instance_id=conn.gfs_instance_id,
                    gfs_key=self._gfs.addressee_key_for(conn),
                    channel_id=channel_id,
                    ts=datetime.now(UTC).isoformat(),
                    signature="",
                )
                sig = sign_ed25519(self._own_seed, canonical(req.signing_payload()))
                return await self._post(
                    self._gfs.client(),
                    f"{conn.inbox_url}{CHANNEL_UNSUBSCRIBE_ROUTE}",
                    replace(req, signature=b64url_encode(sig)).to_wire(),
                    conn,
                )

            await self._keyed(conn, _unsubscribe)

    # ── Publishing an item (called by the member publisher) ──────────────

    def _named(self, conn: GfsConnection, grant: GfsChannelGrant) -> bool:
        """Whether *grant* names *conn*'s server (its id, or one it
        ``replaces``)."""
        return bool(self._gfs.known_instance_ids(conn) & set(grant.gfs_ids))

    async def _anon_candidates(
        self, space_id: str, grant: GfsChannelGrant
    ) -> list[GfsConnection] | None:
        """Every channel server on the owner's signed list that *grant*
        names — our own connections and the listing targets we never
        connected to alike, capability NOT yet checked for the latter.
        ``None`` when no list is known (an owner before v_57)."""
        listed = await self._gfs.server_targets(space_id)
        if listed is None:
            return None
        named = {c.id for c in await self._capable_in(grant.gfs_ids)}
        return [
            t
            for t in listed
            if (t.id in named if t.registered else self._named(t, grant))
        ]

    async def _anon_targets(
        self, space_id: str, grant: GfsChannelGrant
    ) -> list[GfsConnection]:
        """Where an ANONYMOUS channel item goes (v_57): every server on the
        owner's list the grant names whose signed block proves
        ``private_channels`` (a listing target only after a proof of
        possession of the listed key). Without a list: the grant's servers
        we are connected to."""
        candidates = await self._anon_candidates(space_id, grant)
        if candidates is None:
            return await self._capable_in(grant.gfs_ids)
        return [
            t
            for t in candidates
            if t.registered or await self._gfs.private_channels_supported(t)
        ]

    async def plan(self, space_id: str) -> list[GfsConnection]:
        """The servers our item in private ``space_id`` goes to, or ``[]``:
        no grant for the current epoch, or a grant without the channel
        writer key (an older member, or a reader seat). ``[]`` means the
        host path."""
        space = await self._spaces.get(space_id)
        if space is None or not channel_on(space):
            return []
        epoch = await self._crypto.get_current_epoch(space_id)
        if epoch is None:
            return []
        grant = await self._publisher_grant(space_id, epoch)
        if grant is None or grant.writer_key is None:
            return []
        return await self._anon_targets(space_id, grant)

    async def _publisher_grant(
        self, space_id: str, epoch: int
    ) -> GfsChannelGrant | None:
        """What we publish into the channel with at *epoch*: our stored
        grant (a member, a follower that may comment, a delegated admin);
        for the OWNER — which holds no grant and takes no seat, but
        publishes into its own channel (v_96, one rule for every channel) —
        a publish-only grant it derives from its seed: the channel writer
        key, the servers the channel is registered on, no pass."""
        grant = await self.own_grant(space_id, epoch)
        if grant is not None:
            return grant
        space = await self._spaces.get(space_id)
        if space is None or space.owner_instance_id != self._own_instance_id:
            return None
        found = await self._channel_seed(space)
        seed = await self._matching_seed(space)
        if found is None or seed is None:
            return None
        gfs_ids = await self._grant_gfs_ids(space)
        if not gfs_ids:
            return None
        channel_id, channel_seed = found
        offset = derive_channel_epoch_offset(seed, space_id, channel_id)
        return GfsChannelGrant(
            channel_suite="ed25519",
            space_id=space_id,
            channel_id=channel_id,
            channel_pk=channel_pk_of(channel_seed),
            epoch=int(epoch),
            epoch_offset=offset,
            gfs_ids=tuple(gfs_ids),
            binding_sig_suite="ed25519",
            binding_sig="",
            channel_pass=None,
            writer_key=issue_channel_writer_key(
                space_seed=seed,
                space_id=space_id,
                channel_id=channel_id,
                epoch=int(epoch) + offset,
            ),
        )

    async def publish_current(self, space_id: str, epoch: int, ciphertext: str) -> int:
        """Publish an item already sealed at *epoch* to every channel server
        our publisher grant reaches (:meth:`plan` + :meth:`publish_sealed`)
        — the seed holder's authority items (v_96). Returns how many
        servers took it on the first attempt."""
        targets = await self.plan(space_id)
        if not targets:
            log.info(
                "gfs.channel: no channel server to publish an authority item of "
                "space %s to right now — federation carries it",
                space_id,
            )
            return 0
        return len(await self.publish_sealed(space_id, epoch, ciphertext, targets))

    async def publish_sealed(
        self,
        space_id: str,
        epoch: int,
        ciphertext: str,
        targets: list[GfsConnection],
    ) -> list[GfsConnection]:
        """Publish an item already sealed at ``epoch`` (the member publisher
        sealed it with our space writer cert inside) to ``targets``,
        anonymously with the grant's channel writer key — nothing without
        one. Returns the servers that accepted on the first attempt."""
        grant = await self._publisher_grant(space_id, epoch)
        space = await self._spaces.get(space_id)
        if (
            grant is None
            or grant.writer_key is None
            or space is None
            or not channel_on(space)
        ):
            return []
        item = GfsPublish(
            space_id=space_id,
            event_type=_KIND_ANON,
            payload={"epoch": epoch, "payload": ciphertext},
        )
        accepted: list[GfsConnection] = []
        allowed = {t.id for t in await self._anon_targets(space_id, grant)}
        for conn in targets:
            if conn.id not in allowed:
                continue
            if await self._first_attempt(conn, item):
                accepted.append(conn)
        return accepted

    async def planned_gfs_ids(self, space_id: str) -> list[str] | None:
        """v_97 — the durable item queue's planner: the ids of the servers
        a content item of *space_id* goes to now (:meth:`plan`; ``[]`` —
        none yet, e.g. no grant), or ``None`` when the space no longer has
        a channel here."""
        space = await self._spaces.get(space_id)
        if space is None or not channel_on(space):
            return None
        return [t.id for t in await self.plan(space_id)]

    async def deliver_item(self, row: QueuedSpaceItem) -> PublishOutcome:
        """v_97 — ONE attempt to put a queued content item on ``row.gfs_id``
        (the durable queue, :mod:`.space_item_outbox`, owns every retry —
        never the in-memory one). ``gone`` when that server no longer
        serves the space's channel (not on the owner's list, not named by
        the grant, no ``private_channels``, the connection removed) or the
        space has no channel here any more; ``stale`` when we can't
        publish at the item's epoch any more (our grant for it is gone);
        ``permanent`` when the server refused it for good; ``transient`` while the server is
        down, busy (429, honoured — "not yet" too: the item's epoch is not
        keyed there yet), of unknown capability, or while the space holds
        that server (F6: something of the space — its epoch notice, which
        pins the epoch's writer key — waits in the retry queue there; the
        same hold every other publish of the space respects, released by
        :meth:`_hold_released`)."""
        space = await self._spaces.get(row.space_id)
        if space is None or not channel_on(space) or row.payload is None:
            return PublishOutcome.gone()
        grant = await self._publisher_grant(row.space_id, row.epoch)
        if grant is None or grant.writer_key is None:
            return PublishOutcome.stale()
        item = GfsPublish(
            space_id=row.space_id,
            event_type=_KIND_ANON,
            payload={
                "epoch": row.epoch,
                "payload": row.payload,
                "ring_class": row.ring_class,
            },
        )
        if is_listing_target_id(row.gfs_id):
            candidates = await self._anon_candidates(row.space_id, grant)
            if candidates is None:
                # The owner's list is not known right now: wait for it.
                return PublishOutcome.transient()
            conn = next((t for t in candidates if t.id == row.gfs_id), None)
            if conn is None:
                return PublishOutcome.gone()
            if not await self._gfs.private_channels_supported(conn):
                if self._gfs.capability_unknown(conn):
                    return PublishOutcome.transient()
                return PublishOutcome.gone()
            return await self._send_unless_held(conn, item)
        stored = await self._conn_repo.get(row.gfs_id)
        if stored is None:
            return PublishOutcome.gone()
        if stored.status != "active":
            return PublishOutcome.transient()
        if not await self._gfs.private_channels_supported(stored):
            # A cold capability cache (a restart while the GFS is down) is
            # no verdict: wait. Only a known "no" drops the copy.
            if self._gfs.capability_unknown(stored):
                return PublishOutcome.transient()
            return PublishOutcome.gone()
        if stored.id not in {
            t.id for t in await self._anon_targets(row.space_id, grant)
        }:
            return PublishOutcome.gone()
        return await self._send_unless_held(stored, item)

    async def _send_unless_held(
        self, conn: GfsConnection, item: GfsPublish
    ) -> PublishOutcome:
        """:meth:`_send`, unless the space holds *conn* (:meth:`holds`): then
        wait, nothing sent. A hold that drains between this check and the
        queue's backoff write only costs that row its backoff step."""
        if self.holds(conn.id, item.space_id):
            return PublishOutcome.transient()
        return await self._send(conn, item)

    def holds(self, gfs_id: str, space_id: str) -> bool:
        """Whether *space_id* holds GFS *gfs_id*: something of the space —
        its epoch notice, which pins the new epoch's writer key — waits in
        the retry queue there, and the space's later sends wait behind it
        (the hold of :meth:`_first_attempt`; the durable queue's items and
        file uploads respect it too, F6)."""
        return self._retry.pending(gfs_id, space_id)

    async def _post_item(
        self, conn: GfsConnection, space_id: str, data: dict
    ) -> PublishOutcome:
        """One attempt, re-read from the stored grant (an attempt after the
        grant is gone is dropped, never downgraded) and signed afresh."""
        epoch = int(data["epoch"])
        grant = await self._publisher_grant(space_id, epoch)
        space = await self._spaces.get(space_id)
        if (
            grant is None
            or grant.writer_key is None
            or space is None
            or not channel_on(space)
        ):
            return PublishOutcome.permanent()
        ring = await self._gfs.channel_ring_supported(conn)
        raw_class = data.get("ring_class")
        ring_class = raw_class if isinstance(raw_class, str) else None
        req = sign_publish_anon(
            ChannelPublishAnonRequest(
                gfs_instance_id=conn.gfs_instance_id,
                gfs_key=self._gfs.addressee_key_for(conn),
                channel_id=grant.channel_id,
                ts=_anon_ts(),
                nonce=b64url_encode(secrets.token_bytes(16)),
                epoch=grant.channel_epoch,
                payload=str(data["payload"]),
                writer_sig="",
                writer_sig_suite=WRITER_KEY_SUITE_ED25519,
                # v_97 — the ring fields, only to a server that proved
                # ``channel_ring`` (an older one refuses unknown keys).
                ring_class=ring_class if ring else None,
            ),
            writer_seed=b64url_decode(grant.writer_key.writer_seed),
        )
        return await self._post_anon(
            conn, f"{conn.inbox_url}{CHANNEL_PUBLISH_ANON_ROUTE}", req.to_wire()
        )

    # ── Inbound ──────────────────────────────────────────────────────────

    async def handle_frame(self, frame: dict) -> None:
        """A channel fan-out frame: route it to its space by the channel id
        and run the very checks a public ``space_item`` gets (decrypt, the
        real type, author signature, writer cert from inside the ciphertext
        against the pinned space key, epoch freshness, roster). A frame for
        an unknown channel is dropped."""
        try:
            item = ChannelItemFrame.from_wire(frame)
        except InvalidChannelWire:
            log.warning("gfs.channel: malformed channel frame — dropped")
            return
        if self._inbound is None:
            return
        candidates = await self._spaces.spaces_for_gfs_channel(item.channel_id)
        if not candidates:
            log.debug("gfs.channel: frame for an unknown channel — dropped")
            return
        # Normally exactly one. Should another space's owner have bound a
        # grant to this id, each candidate is tried: the item decrypts only
        # under the space it was sealed for, and its signed ``space_id``
        # must match — so it can never land in the wrong space.
        for space_id in candidates:
            space = await self._spaces.get(space_id)
            if space is None or not channel_on(space):
                continue
            # The frame carries the channel epoch: shift it back by this
            # space's channel offset — the same in every grant for one
            # channel, so the newest grant we hold reads it: the current
            # epoch's, or (a delegated admin whose own rekey is still going
            # out) the one before. Reading only: no seat is taken here.
            grant = await self._delegate_grant(space_id)
            if grant is None:
                # The OWNER holds no grant: it reads with the publish-only
                # one it derives from its seed (the same channel offset).
                # Without it, the owner never took an item from its own
                # channel — every other household's content reached it only
                # by the legacy event (v_97 review: posts after the window).
                epoch = await self._crypto.get_current_epoch(space_id)
                grant = (
                    await self._publisher_grant(space_id, epoch)
                    if epoch is not None
                    else None
                )
            if grant is None or grant.channel_id != item.channel_id:
                continue
            content_epoch = item.epoch - grant.epoch_offset
            if content_epoch < 0:
                continue
            await self._inbound.handle_channel_item(
                space_id, epoch=content_epoch, payload=item.payload
            )

    # ── Transport + retries ──────────────────────────────────────────────

    async def _post(
        self,
        client: AsyncClient,
        url: str,
        body: dict,
        conn: GfsConnection,
        *,
        queued: bool = False,
        log_refusal: bool = True,
        answer: list[dict] | None = None,
    ) -> PublishOutcome:
        """One POST. *queued*: the caller's retry queue honours a 429 (it is
        backpressure, logged at INFO; the queue's give-up is the WARNING) —
        every other failure, and any 429 nobody retries, is a WARNING.
        *answer*: a delivered POST's JSON object answer is appended to it
        (at most :data:`_ANSWER_MAX_BYTES` read)."""
        try:
            async with client.stream(
                "POST", url, json=body, follow_redirects=False, timeout=_HTTP_TIMEOUT
            ) as resp:
                outcome = classify_publish_status(
                    resp.status_code, resp.headers.get("Retry-After")
                )
                if refused_gfs_key(body, resp.status_code, await refusal_detail(resp)):
                    self._gfs.forget_addressee_key(conn)
                if outcome.kind != "delivered" and (
                    log_refusal or outcome.kind != "permanent"
                ):
                    # A 429 is backpressure the retry queue honours (its
                    # give-up is the WARNING); anything else is a fault.
                    (log.info if queued and resp.status_code == 429 else log.warning)(
                        "gfs.channel: GFS %s answered HTTP %d (%s) on %s",
                        conn.id,
                        resp.status_code,
                        outcome.kind,
                        url.rsplit("/", 1)[-1],
                    )
                if answer is not None and outcome.kind == "delivered":
                    raw = await read_body_capped(resp, url=url, limit=_ANSWER_MAX_BYTES)
                    try:
                        data = nbjson.loads(raw) if raw is not None else None
                    except nbjson.JSONDecodeError:
                        data = None
                    if isinstance(data, dict):
                        answer.append(data)
                return outcome
        except (TimeoutError, WirehawkError) as exc:
            log.warning(
                "gfs.channel: GFS %s unreachable: %s",
                conn.id,
                exc or type(exc).__name__,
            )
            return PublishOutcome.transient()

    async def _post_anon(
        self, conn: GfsConnection, url: str, body: dict
    ) -> PublishOutcome:
        """POST an ANONYMOUS body: over the shared cookie-less publish
        session to a server we are registered on; over a listing target's
        own cookie-less session pinned to its vetted public address
        otherwise (v_57). A refused address is never retried another way."""
        try:
            async with self._gfs.anon_session(conn) as client:
                if client is None:
                    return PublishOutcome.permanent()
                return await self._post(client, url, body, conn, queued=True)
        except OutboundFetchRefused as exc:
            return refusal_outcome(exc)

    async def _keyed(
        self, conn: GfsConnection, attempt: Callable[[], Awaitable[_T]]
    ) -> _T:
        """Run *attempt* — and, when it bound ``gfs_key`` and the node
        refused the field (an older node of a cluster mid-upgrade; the post
        helpers then drop the key for *conn*), once more without it."""
        bound = self._gfs.addressee_key_for(conn) is not None
        result = await attempt()
        if bound and self._gfs.addressee_key_for(conn) is None:
            result = await attempt()
        return result

    async def _send(self, conn: GfsConnection, item: GfsPublish) -> PublishOutcome:
        return await self._keyed(conn, lambda: self._send_once(conn, item))

    async def _send_once(self, conn: GfsConnection, item: GfsPublish) -> PublishOutcome:
        if item.event_type == _KIND_NOTICE:
            return await self._post_notice(conn, item.space_id, item.payload)
        if item.event_type == _KIND_SUBSCRIBE:
            return await self._post_subscribe(conn, item.space_id, item.payload)
        return await self._post_item(conn, item.space_id, item.payload)

    async def _first_attempt(self, conn: GfsConnection, item: GfsPublish) -> bool:
        if self._retry.pending(conn.id, item.space_id):
            self._retry.enqueue(conn.id, item)
            return False
        outcome = await self._send(conn, item)
        if outcome.kind == "transient" and not self._retry.enqueue(
            conn.id, item, retry_after_s=outcome.retry_after_s
        ):
            log.warning(
                "gfs.channel: %s to GFS %s is lost — the retry queue refused it",
                item.event_type,
                conn.id,
            )
        return outcome.kind == "delivered"

    async def _retry_send(self, conn_id: str, item: GfsPublish) -> PublishOutcome:
        if is_listing_target_id(conn_id):
            return await self._retry_listing(conn_id, item)
        conn = await self._conn_repo.get(conn_id)
        if conn is None or conn.status != "active":
            return PublishOutcome.permanent()
        if not await self._gfs.private_channels_supported(conn):
            return PublishOutcome.permanent()
        return await self._send(conn, item)

    async def _retry_listing(self, conn_id: str, item: GfsPublish) -> PublishOutcome:
        """One retry to a LISTING target (v_57): only an anonymous item or a
        delegated admin's notice, only while the owner's list still names
        that server and the grant still names it — re-resolved now, so a
        server the owner dropped gets nothing more. Capability unknown
        waits; a verdict of "no" drops."""
        if item.event_type == _KIND_NOTICE:
            space = await self._spaces.get(item.space_id)
            if space is None or space.owner_instance_id == self._own_instance_id:
                return PublishOutcome.permanent()
            grant = await self._delegate_grant(item.space_id)
        elif item.event_type == _KIND_ANON:
            grant = await self._publisher_grant(
                item.space_id, int(item.payload["epoch"])
            )
        else:
            return PublishOutcome.permanent()
        if grant is None:
            return PublishOutcome.permanent()
        candidates = await self._anon_candidates(item.space_id, grant) or []
        conn = next((t for t in candidates if t.id == conn_id), None)
        if conn is None:
            log.info(
                "gfs.channel: channel item for space %s — server no longer a "
                "channel server of it; dropped",
                item.space_id,
            )
            return PublishOutcome.permanent()
        if not await self._gfs.private_channels_supported(conn):
            if self._gfs.capability_unknown(conn):
                return PublishOutcome.transient()
            return PublishOutcome.permanent()
        return await self._send(conn, item)
