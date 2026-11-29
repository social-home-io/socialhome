"""Cross-instance redeem of a space invite token (§D2).

When a household pastes an invite code minted on a different household,
the SPA POSTs ``/api/spaces/join`` with ``{token, issuer_instance_id}``.
The receiving instance can't validate the token locally — the token row
lives in the *issuer's* ``space_invite_tokens`` table. This coordinator
runs the cross-instance handshake:

1. **Receiver → issuer:** :data:`SPACE_INVITE_TOKEN_REDEEM`
   carrying the token + the redeemer's identity (``user_id``,
   ``public_key``, ``display_name``) + a ``redeem_nonce`` that keys the
   in-flight Future on the receiver side.
2. **Issuer:** atomically consumes the token, seats the redeemer as a
   :class:`SpaceRemoteMember`, registers the receiver's
   ``space_instance``, and ships :data:`SPACE_INVITE_TOKEN_REDEEM_ACK`
   back with ``{redeem_nonce, space_id, role}``.
3. **Receiver:** resolves the Future on the ACK — the route handler
   wakes from its ``await``, persists ``add_space_instance(space_id,
   issuer_instance_id)`` locally, and returns ``{space_id, role}`` to
   the SPA.

On any issuer-side failure (token unknown / expired / exhausted, ban,
crypto error), the issuer sends
:data:`SPACE_INVITE_TOKEN_REDEEM_DENY` with a human-readable
``reason``; the receiver's Future raises
:class:`SpacePermissionError` carrying that reason. On no response
within ``REDEEM_TIMEOUT_SECONDS``, the receiver's Future raises
``TimeoutError`` and the route maps that to HTTP 504.

PR 2 layers federation-mesh routing on top: when the issuer is *not*
a direct CONFIRMED peer, the coordinator runs route discovery (via
:class:`RouteDiscoveryService`) and ships the REDEEM wrapped in
:data:`FederationEventType.SPACE_ROUTED` along the discovered chain.
The issuer's ACK / DENY follows the reverse path automatically —
``_on_redeem`` reads ``event.routed_path`` and ships the response
through the same :class:`SpaceRoutedHandler` when it was set.
"""

from __future__ import annotations

import asyncio
import logging
import secrets
import uuid
import weakref
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from ..domain.events import SpaceMemberJoined, SpaceRemoteSeatLive
from ..domain.federation import (
    PENDING_KIND_CODE,
    PENDING_KIND_REQUEST,
    FederationEventType,
    InstanceSource,
    PairingStatus,
    RemoteInstance,
    pending_kind,
)
from ..domain.federation_capabilities import OURS, FederationCapability
from ..domain.local_community import Eligibility, parse_join_location
from ..domain.member_card import MemberCard
from ..domain.space import (
    INVITE_VIA_GFS_LEGACY,
    INVITE_VIA_INTERNAL,
    PUBLIC_SPACE_TIERS,
    JoinOwner,
    JoinRequestSentError,
    LocalAreaRateLimitedError,
    LocationRequiredError,
    OutsideAreaError,
    Space,
    SpaceMember,
    SpacePermissionError,
    SpaceRole,
    SpaceType,
)
from ..services.auto_pair_inbox import AUTO_PAIR_REQUEST_TTL_SECONDS
from ..services.local_community import (
    APPROVAL_HONOURED_DAYS,
    LocalAreaBudget,
    file_remote_join_request,
    hosted_local_area,
    pending_join_request_id,
    require_local_eligibility,
)
from ..services.space_authority_pin import (
    owner_authority_cert_via,
    owner_statement_via,
)
from ..services.space_member_guard import banned_from_space, user_id_proven
from ..services.space_service import (
    UnfittableImages,
    _coerce_min_age,
    admit_join,
    build_space_snapshot_for_federation,
    can_seat_remote_stub,
    expire_superseded_invitations,
    seat_join_stub,
)
from .invite_bootstrap import (
    KIND_REDEEM,
    KIND_REDEEM_ACK,
    KIND_REDEEM_DENY,
    BootstrapEnvelopeTooLarge,
    InviteBootstrapHint,
    body_identity_pk,
    derive_space_session_keys,
    seal_bootstrap_envelope,
    validate_bootstrap_body,
    verify_peer_keywrap,
)
from .mesh_member_claim import (
    mesh_member_claim,
    parse_mesh_member_claim,
    sender_identity_pk,
)
from .pairing_coordinator import PAIRING_TTL_SECONDS

if TYPE_CHECKING:
    from ..domain.federation import FederationEvent
    from ..infrastructure.event_bus import EventBus
    from ..infrastructure.key_manager import KeyManager
    from ..rate_limiter import RateLimiter
    from ..repositories.federation_repo import AbstractFederationRepo
    from ..repositories.space_cover_repo import AbstractSpaceCoverRepo
    from ..repositories.space_remote_member_repo import (
        AbstractSpaceRemoteMemberRepo,
    )
    from ..repositories.space_repo import AbstractSpaceRepo
    from ..repositories.user_repo import AbstractUserRepo
    from ..services.gfs_mailbox_service import GfsMailboxService
    from ..services.space_member_directory import SpaceMemberDirectory
    from ..services.space_writer_cert_service import SpaceWriterCertService
    from .federation_service import FederationService
    from .invite_bootstrap import RelayEnvelopeSender
    from .route_discovery import RouteDiscoveryService
    from .routed_envelope import SpaceRoutedHandler

log = logging.getLogger(__name__)

#: The seats a redeem may install on a **remote** household, i.e. the
#: intersection of the ``space_invite_tokens.role`` CHECK (migrations 0053 +
#: 0080) and the ``space_remote_members.role`` CHECK (0054 + 0065).
#: ``owner`` is in neither: ownership moves only through
#: ``transfer_ownership`` and is a local-only privilege. A ``subscriber``
#: seat joined this set in v_30 — before that a Follower link was refused
#: across households outright, because there was no on-disk row shape for a
#: remote reader. A ``moderator`` seat (v_41) joined it with migration 0080;
#: a redeemer below v_41 is seated as ``member`` instead (see
#: :meth:`SpaceInviteTokenRedeemCoordinator._consume_seat_and_build_ack`).
SEATABLE_REMOTE_ROLES: frozenset[str] = frozenset(
    {
        SpaceRole.MEMBER.value,
        SpaceRole.ADMIN.value,
        SpaceRole.MODERATOR.value,
        SpaceRole.SUBSCRIBER.value,
    }
)

#: Seats an already-seated redeemer may be RE-ACKed with (a retry after a
#: lost ACK): exactly the seatable roles — a ``moderator`` seat reached by a
#: link or by a later promotion is kept on a re-redeem either way.
REACKABLE_REMOTE_ROLES: frozenset[str] = SEATABLE_REMOTE_ROLES


def _int_or_one(raw: object) -> int:
    """A claimed ``proto_version`` as an int — ``1`` (the most conservative
    wire) when absent or malformed, so a gate on it fails closed."""
    if isinstance(raw, bool):
        return 1
    try:
        return int(raw or 1)  # type: ignore[call-overload]
    except TypeError, ValueError:
        return 1


#: How long the receiver waits for an ACK / DENY before giving up.
#: Calibrated for a single hop over a healthy WebRTC DataChannel.
REDEEM_TIMEOUT_SECONDS: float = 10.0

#: v_89 — how long the host may spend minting its GFS mailbox before the
#: ACK goes without it: well inside the joiner's redeem timeout, so a slow
#: GFS never costs the join (a late mint reaches the joiner in the next
#: directory delta).
HOST_MINT_TIMEOUT_S: float = 3.0
#: v_89 — the joiner's bound on minting its GFS mailbox before the redeem.
JOINER_MINT_TIMEOUT_S: float = 20.0

#: The ONE reason string every issuer-side denial ships.
#:
#: A redeem can fail for a dozen reasons — unknown token, expired,
#: exhausted, banned, a storage fault at one of three stages — and the
#: differences are all facts about the ISSUER's private state. Reported
#: separately they let anybody holding a public invite link enumerate
#: them: whether a given user is banned, whether a link is spent, which
#: internal step broke. The issuer keeps the detail in its own log
#: (``log.exception``) and the wire carries this, always.
REDEEM_DENY_REASON: str = "invite redeem denied"

#: What the REDEEMER shows its own user, regardless of what the issuer
#: put in ``reason``. The issuer is a stranger on this leg — a household
#: we met through a public link — so rendering its text verbatim in the
#: SPA hands an unknown party a string in our UI.
BOOTSTRAP_DENY_CLIENT_MESSAGE: str = (
    "that invite link didn't work — ask whoever shared it for a fresh one"
)

#: The one DENY reason besides :data:`REDEEM_DENY_REASON` a §D2b issuer
#: ships: the token was good, but the space snapshot the ACK has to carry
#: does not fit the connection server's relay even with the cover and icon
#: left out (a very large member roster). It says nothing about the
#: issuer's private state that the blob size would not already show the
#: relay, and the redeemer maps this exact string to its OWN wording
#: (:data:`BOOTSTRAP_TOO_LARGE_CLIENT_MESSAGE`) — the issuer's text is
#: still never rendered.
REDEEM_DENY_REASON_TOO_LARGE: str = "space snapshot too large for the relay"

#: The DENY reasons of a LOCAL COMMUNITY (a public space bound to an
#: area). A redeem into one carries the redeeming household's home rounded
#: to ~1 km (``join_location``, inside the sealed redeem, only with the
#: person's consent) and the issuer decides on it: none was sent (the SPA
#: asks the person and redeems again), the home is outside the area, the
#: person already tried too often today, or — near the edge — the redeem
#: became a join request for the admins (the DENY then names the space and
#: the request, so the redeemer can match the admins' answer). Sent only
#: after the token was consumed and the ban check passed — so they tell a
#: holder of a live link nothing about the issuer's private state — and the
#: use is handed back. The redeemer maps them to its OWN coded errors; the
#: issuer's text is never rendered.
REDEEM_DENY_REASON_LOCATION_REQUIRED: str = "local area location required"
REDEEM_DENY_REASON_OUTSIDE_AREA: str = "home outside the local area"
REDEEM_DENY_REASON_AREA_RATE_LIMITED: str = "local area refusals rate-limited"
REDEEM_DENY_REASON_JOIN_REQUESTED: str = "join request sent to the admins"

#: Longest ``space_id`` / ``request_id`` a JOIN_REQUESTED DENY may name —
#: both are ``uuid4().hex`` on the issuer; anything else is refused.
_MAX_REVIEW_ID_LEN = 128


def _local_area_deny_error(
    reason: str, body: dict | None = None
) -> SpacePermissionError | None:
    """The redeemer-side error for a local-community DENY ``reason``, else
    ``None``. ``whose="host"``: the joiner's own home, as the HOST sees it.
    A JOIN_REQUESTED carries the issuer's ``space_id`` / ``request_id`` (as
    params, validated) so the redeemer can file its side of the request."""
    if reason == REDEEM_DENY_REASON_LOCATION_REQUIRED:
        return LocationRequiredError(params={"whose": "host"})
    if reason == REDEEM_DENY_REASON_OUTSIDE_AREA:
        return OutsideAreaError(params={"whose": "host"})
    if reason == REDEEM_DENY_REASON_AREA_RATE_LIMITED:
        return LocalAreaRateLimitedError(params={"whose": "host"})
    if reason == REDEEM_DENY_REASON_JOIN_REQUESTED:
        params: dict[str, str] = {}
        for key in ("space_id", "request_id"):
            value = (body or {}).get(key)
            if isinstance(value, str) and 0 < len(value) <= _MAX_REVIEW_ID_LEN:
                params[key] = value
        return JoinRequestSentError(params=params)
    return None


@dataclass(slots=True, frozen=True)
class _Deny:
    """A DENY that names a join request besides its reason (a local
    community's edge review: :data:`REDEEM_DENY_REASON_JOIN_REQUESTED`)."""

    reason: str
    space_id: str
    request_id: str


def _split_deny(deny: str | _Deny | None) -> tuple[str, dict | None]:
    """``(reason, extra DENY fields)`` for a denial of
    :meth:`SpaceInviteTokenRedeemCoordinator._consume_seat_and_build_ack`."""
    if isinstance(deny, _Deny):
        return deny.reason, {"space_id": deny.space_id, "request_id": deny.request_id}
    return deny or REDEEM_DENY_REASON, None


#: What the redeemer shows for :data:`REDEEM_DENY_REASON_TOO_LARGE`.
BOOTSTRAP_TOO_LARGE_CLIENT_MESSAGE: str = (
    "this space is too big to join through an invite link — pair with one "
    "of its members' households and ask them to invite you directly"
)

#: §D2b inbound throttles. This surface is unauthenticated by
#: construction — anybody who can reach the relay can address a blob at
#: us — so it is both a DoS and a token-guessing surface. Tokens are
#: ``uuid4().hex`` (122 bits), so guessing is not the threat; flooding
#: is. Two buckets on the same :class:`~socialhome.rate_limiter.
#: RateLimiter` the HTTP surface uses:
#:
#: * a **process-wide** bucket checked BEFORE the unseal, so a flood
#:   costs a list append rather than an AES-GCM open;
#: * a **per-family** bucket once the blob is open, because two unrelated
#:   traffic classes ride this one socket (see below);
#: * a **per-sender** bucket checked once the body's identity has been
#:   verified, so one household can't burn the global budget alone (for a
#:   relayed §24.11 envelope that is the pipeline's per-household budget,
#:   §24.11 step 5a, 600 / min).
#:
#: The process-wide ceiling is shared by EVERY household that reaches us
#: over a GFS — every member seated from an invite link or a directory, and
#: every paired peer on the relay fallback — so it is sized for a community
#: (3000 / min: five households at their full per-household budget at once),
#: not for one sender. Over it a frame is held and run once it frees, never
#: dropped (``services/gfs_relay_inbound.py``, "Held, not dropped").
BOOTSTRAP_INBOUND_LIMIT: int = 3000
BOOTSTRAP_INBOUND_WINDOW_S: int = 60
BOOTSTRAP_PER_SENDER_LIMIT: int = 30
BOOTSTRAP_PER_SENDER_WINDOW_S: int = 60

#: Per-family allowances, split out of the single pre-unseal bucket.
#:
#: The relay socket carries two things with wildly different cadences:
#: invite-bootstrap bodies (a handful a day — a redeem is two frames) and
#: full §24.11 envelopes for every household seated from an invite link
#: (every post, comment, roster change, rekey and sync chunk of every such
#: space). Sharing one allowance meant an active space could starve every
#: redeem attempt, and a redeem flood could stall a space's federation.
#: They now draw on separate buckets, both still under the process-wide
#: pre-unseal shed above. The envelope family is that ceiling's size: it is
#: nearly all of the traffic.
BOOTSTRAP_BODY_INBOUND_LIMIT: int = 60
RELAY_ENVELOPE_INBOUND_LIMIT: int = 3000


@dataclass(slots=True, frozen=True)
class _SeatReservation:
    """What one not-yet-committed redeem has written on the issuer.

    Module-local DTO (never escapes this coordinator). A redeem spends the
    token use and writes the remote seat up front — the use is the atomic
    single-use guard and the seat has to be in the roster the ACK's
    snapshot carries — but everything anyone ELSE can observe (the
    ``SpaceRemoteSeatLive`` event, the v_23 roster gossip, the
    ``space_instances`` fan-out target, a pending admin elevation) waits
    until the ACK has been handed to its transport:
    :meth:`SpaceInviteTokenRedeemCoordinator._commit_redeem` runs those,
    :meth:`SpaceInviteTokenRedeemCoordinator._rollback_redeem` undoes the
    up-front writes when the ACK cannot be delivered.
    """

    token: str
    space_id: str
    instance_id: str
    user_id: str
    user_pk: str | None
    display_name: str | None
    seat: str
    pending_admin: bool
    #: Owner 2026-11-26 (step up): the role of the live seat this redeem
    #: replaced — ``subscriber`` when a follower redeemed a writer token —
    #: so a rollback restores it instead of un-seating the household.
    prior_role: str | None = None
    #: A grandfathered (``gfs_legacy``) link seated this household over the
    #: relay into a private space whose ``private_gfs`` is OFF: the commit
    #: turns the option ON (the owner's normal ON path).
    unlock_private_gfs: bool = False
    #: The GFS connection the unlocking link was parked on (``None`` for an
    #: unpublished one) — preferred as the space's first channel server.
    via_gfs_id: str | None = None


class SpaceInviteTokenRedeemCoordinator:
    """Coordinator for the cross-instance ``SPACE_INVITE_TOKEN_REDEEM``
    round-trip.

    The same instance plays both roles in a deployment — receiver when a
    local user pastes a peer's token, issuer when a peer redeems one of
    our tokens. The coordinator hosts both inbound handlers and the
    outbound ``request_redeem`` driver.
    """

    __slots__ = (
        "_bootstrap_hints",
        "_bus",
        "_child_protection",
        "_cover_repo",
        "_directory",
        "_federation",
        "_federation_repo",
        "_icon_repo",
        "_key_manager",
        "_keywrap_private_key",
        "_keywrap_public_key",
        "_keywrap_sig",
        "_local_area_budget",
        "_mailboxes",
        "_pending",
        "_pending_issuer",
        "_rate_limiter",
        "_redeem_locks",
        "_relay_sender",
        "_remote_members",
        "_route_service",
        "_routed_handler",
        "_seat_locks",
        "_space_crypto",
        "_space_service",
        "_spaces",
        "_timeout",
        "_unfittable",
        "_users",
        "_writer_certs",
    )

    def __init__(
        self,
        *,
        bus: EventBus,
        federation_service: FederationService,
        space_repo: AbstractSpaceRepo,
        space_remote_member_repo: AbstractSpaceRemoteMemberRepo,
        user_repo: AbstractUserRepo,
        federation_repo: AbstractFederationRepo,
        timeout: float = REDEEM_TIMEOUT_SECONDS,
        route_service: RouteDiscoveryService | None = None,
        routed_handler: SpaceRoutedHandler | None = None,
        cover_repo: AbstractSpaceCoverRepo | None = None,
        icon_repo=None,
        space_crypto_service=None,
        child_protection_service=None,
        local_area_budget: LocalAreaBudget | None = None,
    ) -> None:
        self._bus = bus
        self._federation = federation_service
        self._spaces = space_repo
        #: The local-community daily check budget a redeeming person
        #: spends (``None`` → a redeem into a local community we host is
        #: refused: :func:`require_local_eligibility` fails closed).
        self._local_area_budget = local_area_budget
        self._remote_members = space_remote_member_repo
        self._users = user_repo
        self._federation_repo = federation_repo
        #: Optional — when wired, the issuer ships the host's WebP
        #: cover bytes alongside ``cover_hash`` in the ACK so the
        #: receiver's local stub doesn't fall back to the gradient
        #: placeholder (§D1b #116).
        self._cover_repo = cover_repo
        self._icon_repo = icon_repo
        #: Stored images that cannot fit the cap (not re-encoded each send).
        self._unfittable = UnfittableImages()
        #: Optional — when wired, the issuer ships the current
        #: epoch's space content key in the ACK and the receiver
        #: imports it into its local space_keys (#117).
        self._space_crypto = space_crypto_service
        #: Optional — when wired, §CP.F1 age-gates the redeemer before
        #: seating them locally, so a protected minor can't redeem an
        #: invite link into a remote-hosted age-restricted space. The
        #: host's ``min_age`` rides the ACK's ``space_meta``.
        self._child_protection = child_protection_service
        #: ``redeem_nonce`` → in-flight Future awaiting the ACK / DENY.
        self._pending: dict[str, asyncio.Future[dict]] = {}
        #: ``redeem_nonce`` → the household we addressed this redeem to.
        #: A nonce addresses an in-flight request, not an identity, so
        #: the ACK / DENY legs check the answer came from the household
        #: we asked — the same pin ``_handle_bootstrap_reply`` applies on
        #: the §D2b leg, where the invite blob names the issuer.
        self._pending_issuer: dict[str, str] = {}
        self._timeout = timeout
        #: Mesh-routing pair. Optional so legacy tests that exercise
        #: only the direct-pair path can construct the coordinator
        #: without the routing layer. When both are present, REDEEM
        #: requests against unpaired issuers run discovery + wrap
        #: rather than fail-fast with "pair first".
        self._route_service = route_service
        self._routed_handler = routed_handler
        #: §D2b bootstrap-redeem material, wired by
        #: :meth:`attach_bootstrap`. Absent → the bootstrap path is not
        #: offered and an unreachable issuer still fails with "pair
        #: first" / "no route to issuer".
        self._relay_sender: RelayEnvelopeSender | None = None
        self._keywrap_private_key: bytes = b""
        self._keywrap_public_key: bytes = b""
        self._keywrap_sig: str = ""
        self._key_manager: KeyManager | None = None
        #: ``redeem_nonce`` → the hint we sealed the request under, so
        #: the reply leg can be pinned to the issuer identity the invite
        #: blob advertised rather than trusting whatever comes back.
        self._bootstrap_hints: dict[str, InviteBootstrapHint] = {}
        self._rate_limiter: RateLimiter | None = None
        #: Set by :meth:`attach_space_service` — the seed-holder that
        #: signs roster gossip. Optional so legacy fixtures still build a
        #: coordinator; unset simply means today's host-only seating.
        self._space_service: Any = None
        #: One lock per redeeming household, held from the "already
        #: seated?" check to the commit / rollback, so two redeems from the
        #: SAME household cannot interleave (a rollback of one undoing the
        #: seat the other committed). Weak values: a lock lives only while
        #: a redeem holds or awaits it.
        self._redeem_locks: weakref.WeakValueDictionary[str, asyncio.Lock] = (
            weakref.WeakValueDictionary()
        )
        #: Per-space seating locks, used only when no space service (which
        #: owns the shared ones) is attached.
        self._seat_locks: weakref.WeakValueDictionary[str, asyncio.Lock] = (
            weakref.WeakValueDictionary()
        )
        #: v_49 writer certs: the issuer puts the redeemer's own cert in the
        #: ACK ``space_meta``; the redeemer stores it. ``None`` → no cert.
        self._writer_certs: SpaceWriterCertService | None = None
        #: v_89 — this household's GFS mailboxes and the member directory.
        #: ``None`` → a §D2b seat keeps the instance-addressed relay both
        #: ways and carries no card.
        self._mailboxes: GfsMailboxService | None = None
        self._directory: SpaceMemberDirectory | None = None

    def attach_mailboxes(
        self, mailboxes: GfsMailboxService, directory: SpaceMemberDirectory
    ) -> None:
        """Wire the v_89 GFS mailbox and member cards into the §D2b seat
        paths, and seat directory members through :meth:`seat_directory_member`."""
        self._mailboxes = mailboxes
        self._directory = directory
        directory.attach_seater(self.seat_directory_member, self.seat_redeemed_member)

    async def _ensure_mailbox(self, gfs_url: str, *, timeout: float) -> None:
        """Our ONE mailbox at *gfs_url*, minted if missing — bounded by
        *timeout*, never raises (a seat without one keeps the
        instance-addressed relay)."""
        if self._mailboxes is None or not gfs_url:
            return
        try:
            await self._mailboxes.ensure_within(gfs_url, timeout=timeout)
        except Exception:
            log.warning("invite bootstrap: minting a mailbox failed", exc_info=True)

    async def _own_card(self, space_id: str, gfs_url: str) -> MemberCard | None:
        if self._directory is None:
            return None
        try:
            return await self._directory.own_card(space_id, gfs_url=gfs_url)
        except Exception:
            log.warning("invite bootstrap: building our card failed", exc_info=True)
            return None

    async def seat_directory_member(
        self, card: MemberCard, *, via_mesh: bool = False
    ) -> None:
        """A lazy ``space_session`` seat for a household the space's host
        listed in its member directory (v_89): from its verified card's
        key-wrap key, static-static session keys, no round-trip and no
        address (``relay_via`` empty — it is reached at its mailbox or
        through the host, never instance-addressed). Both ends derive the
        same keys: the lower instance id takes the redeemer's side. Never
        replaces a confirmed row (:meth:`_seat_space_session_instance`).

        ``via_mesh`` (v_98): the card came in a ``SPACE_SEAT_CARD``
        handshake over the mesh (:mod:`~socialhome.federation.mesh_seat`) —
        the same seat, marked so it is sent to over the mesh while no
        direct link is up."""
        await self._seat_space_session_instance(
            instance_id=card.instance_id,
            display_name="",
            identity_pk=card.identity_pk,
            keywrap_pk=card.keywrap_pk,
            keywrap_sig=card.keywrap_sig,
            proto_version=card.proto_version,
            is_redeemer=self._federation.own_instance_id < card.instance_id,
            via_mesh=via_mesh,
        )

    async def seat_redeemed_member(
        self, card: MemberCard, gfs_url: str, is_redeemer: bool
    ) -> None:
        """Re-make the sealed-redeem seat with *card*'s household — the
        seat a link-joined household and its host held until they paired —
        after that pairing ended: the same static-static keys (each side's
        role in the redeem, *is_redeemer*) and the GFS of that redeem as
        the relay again. Never replaces a confirmed row."""
        await self._seat_space_session_instance(
            instance_id=card.instance_id,
            display_name="",
            identity_pk=card.identity_pk,
            keywrap_pk=card.keywrap_pk,
            keywrap_sig=card.keywrap_sig,
            proto_version=card.proto_version,
            is_redeemer=is_redeemer,
            gfs_url=gfs_url,
        )

    def _redeem_lock(self, instance_id: str) -> asyncio.Lock:
        lock = self._redeem_locks.get(instance_id)
        if lock is None:
            lock = asyncio.Lock()
            self._redeem_locks[instance_id] = lock
        return lock

    def attach_space_service(self, space_service: Any) -> None:
        """Wire the roster-gossip seam (v_23).

        A redeem seats a household on the HOST and nothing else, which
        left every other member household of the space holding no row for
        it at all. That matters now that a seat carries authority: the
        §24.11 space-writer gate is deliberately lenient about a
        household it has no row for (a roster that has not converged), so
        without the gossip a Follower's writes would sail past every
        peer-side gate — and peer-to-peer fan-out means the peers are
        where its writes actually land.
        """
        self._space_service = space_service

    def attach_writer_certs(self, writer_certs: SpaceWriterCertService) -> None:
        """Wire the v_49 writer-cert service (issuer and redeemer sides)."""
        self._writer_certs = writer_certs

    async def _add_writer_cert(self, ack_body: dict, redeemer_instance_id: str) -> None:
        """Put the redeeming household's OWN writer cert into the ACK's
        ``space_meta`` (v_49). Called once its instance row exists, so the
        v_49 gate reads the version it advertised. Fail-soft: a cert that
        can't be issued never costs the join."""
        meta = ack_body.get("space_meta")
        if self._writer_certs is None or not isinstance(meta, dict):
            return
        try:
            cert = await self._writer_certs.cert_for_peer(
                str(ack_body.get("space_id") or ""), redeemer_instance_id
            )
        except Exception:
            log.exception(
                "invite redeem: writer cert for %s could not be issued",
                redeemer_instance_id,
            )
            return
        # v_51 — the redeemer's private-space channel grant (when the
        # channel already exists; the first link-joined member's arrives in
        # the roster snapshot sent once the channel is created).
        grant = await self._writer_certs.channel_grant_for_peer(
            str(ack_body.get("space_id") or ""), redeemer_instance_id
        )
        if grant is not None:
            meta["gfs_channel"] = grant
        if cert is None:
            return
        meta["writer_cert"] = cert

    def attach_bootstrap(
        self,
        *,
        relay_sender: RelayEnvelopeSender,
        keywrap_private_key: bytes,
        keywrap_public_key: bytes,
        keywrap_sig: str,
        key_manager: KeyManager,
        rate_limiter: RateLimiter | None = None,
    ) -> None:
        """Enable the §D2b bootstrap path.

        ``relay_sender`` is the seam to whatever carries an opaque blob
        to a household we have no address for (production: the GFS
        socket). The key-wrap triple is this household's own published
        static X25519 key, its self-signature, and the private half —
        the redeemer ships the first two inside the sealed request so
        the issuer can seal the reply back, and both sides derive their
        space-scoped session keys from the pair.

        ``key_manager`` encrypts those session keys at rest, exactly as
        the pairing coordinator does for a QR-paired peer.
        """
        self._relay_sender = relay_sender
        self._keywrap_private_key = keywrap_private_key
        self._keywrap_public_key = keywrap_public_key
        self._keywrap_sig = keywrap_sig
        self._key_manager = key_manager
        self._rate_limiter = rate_limiter

    def _bootstrap_ready(self) -> bool:
        """True when every piece the bootstrap path needs is wired."""
        return (
            self._relay_sender is not None
            and self._key_manager is not None
            and bool(self._keywrap_private_key)
            and bool(self._keywrap_public_key)
            and bool(self._keywrap_sig)
        )

    def attach_to(self, federation_service: FederationService) -> None:
        """Wire the three inbound event-type handlers into the registry."""
        registry = federation_service._event_registry
        registry.register(
            FederationEventType.SPACE_INVITE_TOKEN_REDEEM,
            self._on_redeem,
        )
        registry.register(
            FederationEventType.SPACE_INVITE_TOKEN_REDEEM_ACK,
            self._on_redeem_ack,
        )
        registry.register(
            FederationEventType.SPACE_INVITE_TOKEN_REDEEM_DENY,
            self._on_redeem_deny,
        )

    # ── Sender side ────────────────────────────────────────────────────

    async def request_redeem(
        self,
        token: str,
        *,
        viewer_user_id: str,
        issuer_instance_id: str,
        bootstrap: InviteBootstrapHint | None = None,
        join_location: dict[str, float] | None = None,
    ) -> dict:
        """Drive the receiver-side handshake.

        ``join_location`` — this household's home rounded to ~1 km, only
        when the person agreed to send it to a local community's host
        (after a ``LOCATION_REQUIRED``). It rides inside the redeem — the
        pairwise envelope, the SPACE_ROUTED seal or the §D2b sealed body —
        so no relay ever reads it.

        If the issuer is a CONFIRMED direct peer, ships REDEEM via
        the regular ``send_event`` path. Otherwise tries
        :class:`RouteDiscoveryService` to find a chain of confirmed
        peers leading to the issuer, then wraps REDEEM in
        :data:`FederationEventType.SPACE_ROUTED` and ships along
        that path. The ACK / DENY arrives via the reverse path and
        resolves the same nonce-keyed Future.

        When neither holds and the caller supplies a ``bootstrap`` hint
        (the public invite blob the redeemer opened), falls through to
        the §D2b **bootstrap** path: a sealed, self-authenticating
        redeem envelope relayed to the issuer by instance id, with no
        pre-existing relationship and no network address on either side.
        Both existing paths are tried first and unchanged — they are
        strictly better (the direct one needs no new trust, the mesh one
        leaks nothing to a third party).

        Returns ``{space_id, role}`` on ACK. Raises
        :class:`SpacePermissionError` on DENY (or "no route to issuer"
        when discovery fails), ``TimeoutError`` on no response within
        ``self._timeout``.
        """
        instance = await self._federation_repo.get_instance(issuer_instance_id)
        direct_peer = (
            instance is not None and instance.status is PairingStatus.CONFIRMED
        )

        # Look up the local user so we can ship their identity to the
        # issuer; the issuer needs a public_key + display_name to seat
        # us as a SpaceRemoteMember on its side.
        user = await self._users.get_by_user_id(viewer_user_id)
        if user is None:
            # Surfaces as 403 — a missing local user record on a
            # supposedly-authenticated request is a permission-shape
            # error, not a client validation problem.
            raise SpacePermissionError("local user not found")

        # The mesh-routing path is opt-in (the bootstrap injects it);
        # without it, fall back to direct-only semantics.
        mesh_available = (
            self._route_service is not None and self._routed_handler is not None
        )
        # §D2b — the bootstrap path needs the blob's hint (it carries
        # the issuer's identity + key-wrap material, which is the only
        # thing we can address and seal to) and it must describe the
        # issuer we were actually asked to redeem against.
        bootstrap_available = (
            bootstrap is not None
            and bootstrap.instance_id == issuer_instance_id
            and self._bootstrap_ready()
        )

        if not direct_peer and not mesh_available and not bootstrap_available:
            raise SpacePermissionError(
                "issuer instance is not a confirmed peer — pair first",
            )

        # Direct-peer fast-path: we already have an envelope route to
        # the issuer and can gate on their announced proto_version.
        # Pre-v_6 issuers don't know SPACE_INVITE_TOKEN_REDEEM. Don't
        # ship the envelope into a 10 s timeout — fail fast with a
        # message naming the right next step.
        if direct_peer and not await self._federation.peer_supports(
            issuer_instance_id,
            min_version=FederationCapability.MIN_FOR_SPACE_INVITE_REDEEM,
        ):
            raise SpacePermissionError(
                "issuer instance is on an older protocol version — "
                "ask them to upgrade before redeeming this code",
            )

        route_path: list[str] | None = None
        target_eph_pk: str | None = None
        if not direct_peer and mesh_available:
            # Run mesh discovery. The discovery layer already gates
            # candidate hops on v_6 so we don't need to re-check
            # ``peer_supports`` here. The discovery returns the
            # target's ephemeral X25519 pub alongside the path — that
            # pub is what ``send_routed`` seals the inner payload
            # against, so relays never see the plaintext.
            assert self._route_service is not None
            discovery_result = await self._route_service.discover_route(
                issuer_instance_id,
            )
            if discovery_result is not None and len(discovery_result[0]) >= 2:
                route_path, target_eph_pk = discovery_result
            elif not bootstrap_available:
                raise SpacePermissionError(
                    "no route to issuer — pair with them, or with one of"
                    " their household's peers",
                )

        # §D2b bootstrap — no direct pair and no mesh chain, but we do
        # hold a valid invite blob. The token IS the authorization, so
        # ship a sealed redeem envelope through the relay.
        use_bootstrap = not direct_peer and route_path is None
        if use_bootstrap:
            assert bootstrap is not None
            # v_89 — our ONE mailbox at this GFS, registered and claimed
            # BEFORE the redeem leaves (so the host's first envelopes land),
            # and our signed card naming it, sealed to the host. A redeem
            # that fails leaves a fresh mailbox pending for a while
            # (``PENDING_TTL_S``): a retry reuses it.
            card: MemberCard | None = None
            if (
                bootstrap.proto_version
                >= FederationCapability.MIN_FOR_MAILBOX_MEMBER_MESH
            ):
                await self._ensure_mailbox(
                    bootstrap.gfs_url, timeout=JOINER_MINT_TIMEOUT_S
                )
                card = await self._own_card(bootstrap.space_id, bootstrap.gfs_url)
            try:
                result = await self._request_redeem_bootstrap(
                    token,
                    viewer_user_id=viewer_user_id,
                    user=user,
                    hint=bootstrap,
                    join_location=join_location,
                    card=card,
                )
            except JoinRequestSentError as exc:
                await self._record_review_request(
                    exc, viewer_user_id=viewer_user_id, issuer=issuer_instance_id
                )
                raise
            return await self._seat_local_after_ack(
                result,
                viewer_user_id=viewer_user_id,
                issuer_instance_id=issuer_instance_id,
                bootstrap=bootstrap,
            )

        nonce = uuid.uuid4().hex
        loop = asyncio.get_event_loop()
        fut: asyncio.Future[dict] = loop.create_future()
        self._pending[nonce] = fut
        self._pending_issuer[nonce] = issuer_instance_id
        payload = {
            "redeem_nonce": nonce,
            "invite_token": token,
            "redeemer_user_id": viewer_user_id,
            # P5 — the person's identity anchor: the host seats us only when
            # ``derive_user_id(our identity key, anchor) == redeemer_user_id``.
            # Inside the encrypted payload (SPACE_ROUTED: sealed end to end).
            "redeemer_anchor": user.person_anchor,
            "redeemer_display_name": (user.display_name or user.username),
            "redeemer_public_key": getattr(user, "public_key", None),
        }
        if join_location is not None:
            payload["join_location"] = join_location
        if self._directory is not None:
            # v_89 — our card rides every redeem, so the host holds it when
            # the seat commits (a card sent after the ACK could beat the
            # commit). Our mailbox only at the relay of an existing seat
            # with the issuer (a second space joined over it).
            issuer_row = await self._federation_repo.get_instance(issuer_instance_id)
            relay = (
                issuer_row.relay_via or ""
                if issuer_row is not None
                and issuer_row.source is InstanceSource.SPACE_SESSION
                else ""
            )
            own = await self._own_card("", relay)
            if own is not None:
                payload["card"] = own.to_wire()
        try:
            if direct_peer:
                await self._federation.send_event(
                    to_instance_id=issuer_instance_id,
                    event_type=FederationEventType.SPACE_INVITE_TOKEN_REDEEM,
                    payload=payload,
                )
            else:
                assert self._routed_handler is not None
                assert self._route_service is not None
                assert route_path is not None
                assert target_eph_pk is not None
                # The issuer holds no ``remote_instances`` row for us, so it
                # learns our version + identity key from this claim (inside
                # the seal, origin-signed) — and can deliver our writer cert.
                payload.update(mesh_member_claim(self._federation.own_identity_pk))
                # Pin the issuer identity pk discovery verified, so the
                # origin holds a SPACE_ROUTE_STALE nack for this send
                # against the key WE checked (same shape as
                # ``FederationService.send_with_mesh_fallback``).
                pinned_pk = (
                    self._route_service.cached_target_identity_pk(issuer_instance_id)
                    or ""
                )
                await self._routed_handler.send_routed(
                    path=route_path,
                    target_eph_pk_b64=target_eph_pk,
                    inner_event_type=(FederationEventType.SPACE_INVITE_TOKEN_REDEEM),
                    inner_payload=payload,
                    target_identity_pk=pinned_pk,
                )
            try:
                result = await asyncio.wait_for(fut, timeout=self._timeout)
            except TimeoutError as exc:
                raise TimeoutError(
                    "issuer did not respond to invite-token redeem",
                ) from exc
            except JoinRequestSentError as exc:
                await self._record_review_request(
                    exc, viewer_user_id=viewer_user_id, issuer=issuer_instance_id
                )
                raise
        finally:
            self._pending.pop(nonce, None)
            self._pending_issuer.pop(nonce, None)

        return await self._seat_local_after_ack(
            result,
            viewer_user_id=viewer_user_id,
            issuer_instance_id=issuer_instance_id,
        )

    async def _record_review_request(
        self, exc: JoinRequestSentError, *, viewer_user_id: str, issuer: str
    ) -> None:
        """The redeemer's side of a redeem the issuer turned into a join
        request (a local community, the home near the edge): keep a pending
        row under the issuer's request id, exactly like an "Ask to join"
        (:meth:`SpaceService.request_join_remote`), so the admins' approval
        (``SPACE_JOIN_REQUEST_APPROVED``) finds the person it seats."""
        space_id = exc.params.get("space_id")
        request_id = exc.params.get("request_id")
        if not isinstance(space_id, str) or not isinstance(request_id, str):
            log.warning(
                "invite redeem: %s filed a join request without naming it",
                issuer,
            )
            return
        await self._spaces.save_join_request(
            space_id,
            viewer_user_id,
            ttl_days=7,
            remote_applicant_instance_id=issuer,
            request_id=request_id,
        )

    def _seating_lock(self, space_id: str) -> asyncio.Lock:
        """The space service's per-space seating lock (shared with the
        private-invite accept, migration 0093), or our own when no space
        service is attached (unit fixtures)."""
        if self._space_service is not None:
            return self._space_service.seating_lock(space_id)
        lock = self._seat_locks.get(space_id)
        if lock is None:
            lock = asyncio.Lock()
            self._seat_locks[space_id] = lock
        return lock

    async def _seat_local_after_ack(
        self,
        result: dict,
        *,
        viewer_user_id: str,
        issuer_instance_id: str,
        bootstrap: InviteBootstrapHint | None = None,
    ) -> dict:
        """:meth:`_seat_local_after_ack_locked` under the space's seating
        lock, so a redeem and an accept (or two redeems) for one space id
        from different households never both seat."""
        async with self._seating_lock(str(result.get("space_id") or "")):
            out, joined = await self._seat_local_after_ack_locked(
                result,
                viewer_user_id=viewer_user_id,
                issuer_instance_id=issuer_instance_id,
                bootstrap=bootstrap,
            )
        if joined is not None:
            # Outside the seating lock (subscribers talk to a connection
            # server). The joiner side of every cross-household join ends
            # here or in ``SpaceService.accept_remote_invite``; both say so
            # with the event a host-side seat publishes, so whatever a new
            # local member needs at once — the fan-out seat on the space's
            # connection servers, above all — hangs off ONE event.
            await self._bus.publish(
                SpaceMemberJoined(
                    space_id=joined.space_id,
                    user_id=joined.user_id,
                    role=joined.role,
                )
            )
        return out

    async def _seat_local_after_ack_locked(
        self,
        result: dict,
        *,
        viewer_user_id: str,
        issuer_instance_id: str,
        bootstrap: InviteBootstrapHint | None = None,
    ) -> tuple[dict, SpaceMember | None]:
        """Receiver-side persistence for an accepted redeem. Returns the
        result for the caller and the membership row this redeem newly
        wrote (``None``: nothing seated, or the person was a member
        already), which :meth:`_seat_local_after_ack` announces.

        Shared by all three outbound paths (direct peer, mesh-routed,
        §D2b bootstrap) so the §CP.F1 age gate, the §D1b anti-hijack
        check and the stub / membership / roster seating can never drift
        between them. ``bootstrap`` is set only on the §D2b path, where
        it also seats the space-scoped
        :class:`~socialhome.domain.federation.RemoteInstance` row for
        the issuer — every gate above it has already passed at that
        point, so a refused redeem creates no instance record.
        """

        # Receiver-side post-condition: register the (space_id, issuer)
        # mapping locally so subsequent space-scoped fan-outs include
        # the issuer's household.
        space_id = str(result.get("space_id") or "")
        role_str = str(result.get("role") or SpaceRole.MEMBER.value)
        joined: SpaceMember | None = None
        if space_id:
            meta = result.get("space_meta")
            meta_dict = meta if isinstance(meta, dict) else None
            # §CP.F1 — refuse to seat an under-age protected minor in a
            # remote-hosted age-restricted space. Checked BEFORE any local
            # persistence (no space_instance mapping, no stub, no content
            # key, no membership) so a blocked minor gains nothing — not
            # even the ability to decrypt fan-out. The host's min_age rides
            # the ACK's space_meta; an older issuer that ships none → 0 →
            # allowed (the historical behaviour). The host may have seated
            # us as a remote member on the valid token; without our
            # space_instance + content key that residue is inert (it can
            # only ever receive undecryptable ciphertext).
            # Coerce defensively: a malicious issuer could ship a
            # non-conforming min_age; _coerce_min_age clamps to {0,13,16,18}
            # (out-of-set / garbage → 0) so int() can't raise here.
            min_age = _coerce_min_age(meta_dict.get("min_age")) if meta_dict else 0
            if self._child_protection is not None and not (
                await self._child_protection.is_age_allowed(viewer_user_id, min_age)
            ):
                log.warning(
                    "CP.F1: refusing invite-link redeem seat for under-age "
                    "user=%s in space=%s (min_age=%d)",
                    viewer_user_id,
                    space_id,
                    min_age,
                )
                raise SpacePermissionError(
                    f"This space is restricted to users aged {min_age}+."
                )
            # §D1b anti-hijack — refuse if a local space with this id is
            # already owned by a DIFFERENT host. Otherwise a malicious
            # issuer could ship an ACK whose space_id collides with a space
            # we hold under another host and clobber its config + content
            # key. Compared against issuer_instance_id (the authenticated
            # sender), never meta["owner_instance_id"] (issuer-controlled).
            # Checked before any persistence so a conflict seats nothing.
            # With a snapshot, ``admit_join`` decides (migration 0093): the
            # owner or our trusted inviting admin may refresh a row we hold;
            # a row under another owner is never taken over. A redeem IS the
            # user's accept, so it seats directly (no pending stage).
            join: JoinOwner | None = None
            if meta_dict is not None:
                join = await admit_join(
                    self._spaces,
                    self._remote_members,
                    space_id,
                    meta_dict,
                    issuer_instance_id,
                    own_instance_id=self._federation.own_instance_id,
                )
            if (meta_dict is not None and join is None) or (
                meta_dict is None
                and not await can_seat_remote_stub(
                    self._spaces, space_id, issuer_instance_id
                )
            ):
                log.warning(
                    "§D1b: refusing redeem seat — space=%s already owned "
                    "locally by another host, issuer=%s",
                    space_id,
                    issuer_instance_id,
                )
                raise SpacePermissionError(
                    "This invite points at a space that conflicts with one "
                    "you already belong to under a different host."
                )
            # §D2b — the issuer is not (and must not silently become)
            # a social peer, but the space still needs a keyed instance
            # row to federate against. Seated only after every gate
            # above has passed.
            # The host's CURRENT version comes from its identity-signed ACK,
            # not the link: an invite minted before the host upgraded still
            # carries the old one.
            host_proto = max(
                bootstrap.proto_version if bootstrap is not None else 1,
                _int_or_one(result.get("proto_version")),
            )
            made_seat = False
            if bootstrap is not None:
                made_seat = await self._seat_space_session_instance(
                    instance_id=issuer_instance_id,
                    display_name=(bootstrap.display_hint or issuer_instance_id[:8]),
                    identity_pk=bootstrap.identity_pk,
                    keywrap_pk=bootstrap.keywrap_pk,
                    keywrap_sig=bootstrap.keywrap_sig,
                    proto_version=host_proto,
                    is_redeemer=True,
                    # The server that served the invite blob — the issuer
                    # answered on it, so it reaches them.
                    gfs_url=bootstrap.gfs_url,
                )
            await self._spaces.add_space_instance(
                space_id,
                issuer_instance_id,
            )
            # §D1b — seat a local stub + membership so the redeemer's
            # /api/spaces actually shows the joined space. The ACK
            # carries the host's metadata snapshot; older issuers that
            # don't ship it fall through to today's mapping-only
            # behaviour. SpaceMember is keyed on (space_id, user_id)
            # so a repeat redeem is a no-op via INSERT OR REPLACE.
            if meta_dict is not None and join is not None:
                meta = meta_dict
                # Seated under the space's OWNER: the issuer, or — for a
                # delegated admin's link — the owner its signed statement
                # names, when the admin also proved it holds the seed. The
                # roster mirror skips the redeemer (its ``space_members`` row
                # is written below).
                await seat_join_stub(
                    space_repo=self._spaces,
                    remote_member_repo=self._remote_members,
                    bus=self._bus,
                    space_id=space_id,
                    meta=meta,
                    join=join,
                    issuer_instance_id=issuer_instance_id,
                    joining_user_id=viewer_user_id,
                    own_instance_id=self._federation.own_instance_id,
                    cover_repo=self._cover_repo,
                    icon_repo=self._icon_repo,
                    space_crypto_service=self._space_crypto,
                )
                # v_49 — our writer cert for that epoch (needs the key row
                # just written; verified against the stub's pinned key).
                if (
                    meta.get("writer_cert") is not None
                    and self._writer_certs is not None
                ):
                    await self._writer_certs.accept(space_id, meta.get("writer_cert"))
                held = await self._spaces.get_member(space_id, viewer_user_id)
                member = (
                    # A step up over our follower seat keeps its per-space
                    # name, picture, location opt-in and history window.
                    replace(held, role=role_str)
                    if held is not None
                    else SpaceMember(
                        space_id=space_id,
                        user_id=viewer_user_id,
                        role=role_str,
                        joined_at=datetime.now(UTC).isoformat(),
                    )
                )
                await self._spaces.save_member(member)
                if held is None or held.role != role_str:
                    # A new seat, or a follower stepping up: what a new
                    # member needs at once hangs off the joined event.
                    joined = member
                # v_51 — our private-space channel grant for that epoch, taken
                # only now that our person is seated: taking it subscribes at
                # once, and a household with no seat asks for none.
                if (
                    meta.get("gfs_channel") is not None
                    and self._writer_certs is not None
                ):
                    await self._writer_certs.accept_channel_grant(
                        space_id, meta.get("gfs_channel")
                    )
                # A pending private invitation from another household for
                # this space can no longer be joined (migration 0093).
                await expire_superseded_invitations(
                    self._spaces, space_id, join, issuer_instance_id
                )
            if (
                bootstrap is not None
                and self._directory is not None
                and host_proto >= FederationCapability.MIN_FOR_MAILBOX_MEMBER_MESH
            ):
                # v_89 — the host's card (its mailbox at this GFS, if it has
                # one), stored AFTER our person is seated (the row exists).
                host_card = self._directory.verify_seat_card(
                    result.get("card"),
                    instance_id=issuer_instance_id,
                    gfs_url=bootstrap.gfs_url,
                )
                if host_card is not None:
                    await self._directory.store_seat_card(
                        space_id,
                        host_card,
                        # This redeem made the seat: its GFS, our role.
                        redeem=(bootstrap.gfs_url, True) if made_seat else None,
                    )
        if self._directory is not None:
            # v_89 — every redeem path: our card to the host, which doubles
            # as "seated, send my directory" (a snapshot that raced the
            # seat is sent again). Skipped for a host below v_89.
            await self._directory.seated(
                space_id,
                issuer_instance_id,
                host_proto=max(
                    bootstrap.proto_version if bootstrap is not None else 1,
                    _int_or_one(result.get("proto_version")),
                ),
            )
        out: dict = {
            "space_id": space_id,
            "role": role_str,
        }
        pending = result.get("pending_role")
        if pending:
            # An admin/mod link seated a member; the admin role is pending
            # the owner's approval on the host. Surface it so the SPA can
            # say so rather than showing a bare member seat.
            out["pending_role"] = str(pending)
        return out, joined

    # ── Receiver side (the issuer in this exchange) ────────────────────

    async def _on_redeem(self, event: FederationEvent) -> None:
        """Issuer-side: validate the token, seat the remote redeemer,
        send ACK. On any failure ship a DENY with a ``reason``.
        """
        p = event.payload
        nonce = str(p.get("redeem_nonce") or "")
        token = str(p.get("invite_token") or "")
        if not nonce or not token:
            log.debug(
                "SPACE_INVITE_TOKEN_REDEEM from %s missing nonce/token",
                event.from_instance,
            )
            return  # cannot DENY without a nonce to key the reply

        redeemer_user_id = str(p.get("redeemer_user_id") or "")
        redeemer_pk_raw = p.get("redeemer_public_key")
        redeemer_pk = str(redeemer_pk_raw) if redeemer_pk_raw else None
        redeemer_display_raw = p.get("redeemer_display_name")
        redeemer_display = str(redeemer_display_raw) if redeemer_display_raw else None
        # A local community decides on it; never stored, never logged.
        join_location = parse_join_location(p.get("join_location"))

        # Routed redeem: when the inbound came via SPACE_ROUTED, the
        # synthesised event carries the forward-leg ``route_id``. The
        # ACK / DENY ships back via :meth:`send_routed_reply`, which
        # reuses the cached ephemeral keypair so the reply is sealed
        # under the target→origin key and travels the reverse of the
        # original path — a direct ship-back would fail (receiver
        # isn't a confirmed peer) and just leak a 10 s timeout to the
        # SPA.
        routed_route_id: str | None = None
        if (
            event.routed_path is not None
            and event.routed_route_id is not None
            and self._routed_handler is not None
        ):
            routed_route_id = event.routed_route_id

        if not redeemer_user_id:
            await self._send_deny(
                event.from_instance,
                nonce,
                REDEEM_DENY_REASON,
                routed_route_id=routed_route_id,
            )
            return

        # A household seated through an invite link (``space_session``) has
        # no other route to us than the connection-server relay, so its §D2
        # redeem rode the relay — exactly like a §D2b bootstrap redeem.
        sender = await self._federation_repo.get_instance(event.from_instance)
        over_gfs = sender is not None and sender.source is InstanceSource.SPACE_SESSION
        may_moderate = await self._redeemer_may_moderate(event, sender)
        # P5 — the key the person's id must derive from: the sender's pinned
        # key, or a mesh-only sender's routed claim (derives to the sender).
        redeemer_identity_pk = await sender_identity_pk(self._federation, event)
        async with self._redeem_lock(event.from_instance):
            (
                ack_payload,
                deny_reason,
                reservation,
            ) = await self._consume_seat_and_build_ack(
                token=token,
                redeemer_instance_id=event.from_instance,
                redeemer_user_id=redeemer_user_id,
                redeemer_identity_pk=redeemer_identity_pk,
                redeemer_anchor=p.get("redeemer_anchor"),
                redeemer_pk=redeemer_pk,
                redeemer_display=redeemer_display,
                over_gfs=over_gfs,
                redeemer_may_moderate=may_moderate,
                join_location=join_location,
            )
            if ack_payload is None:
                reason, extra = _split_deny(deny_reason)
                await self._send_deny(
                    event.from_instance,
                    nonce,
                    reason,
                    routed_route_id=routed_route_id,
                    extra=extra,
                )
                return
            await self._add_writer_cert(ack_payload, event.from_instance)
            # v_89 — our version: a mesh-only redeemer holds no row it could
            # read it from (it gives us its card only at v_89).
            ack_payload = {"redeem_nonce": nonce, "proto_version": OURS, **ack_payload}
            try:
                if routed_route_id is not None and self._routed_handler is not None:
                    await self._routed_handler.send_routed_reply(
                        route_id=routed_route_id,
                        inner_event_type=(
                            FederationEventType.SPACE_INVITE_TOKEN_REDEEM_ACK
                        ),
                        inner_payload=ack_payload,
                    )
                else:
                    # A direct send that misses the peer lands in the
                    # durable outbox and is retried, so it is committed
                    # like a delivered one: the ACK is on its way. If it
                    # arrives after the redeemer gave up, the redeemer's
                    # retry is answered again (see
                    # :meth:`_reack_seated_redeemer`).
                    await self._federation.send_event(
                        to_instance_id=event.from_instance,
                        event_type=FederationEventType.SPACE_INVITE_TOKEN_REDEEM_ACK,
                        payload=ack_payload,
                    )
            except Exception:
                log.exception(
                    "invite redeem: ACK to %s could not be sent — rolling the "
                    "redeem back",
                    event.from_instance,
                )
                if reservation is not None:
                    await self._rollback_redeem(reservation)
                return
            if reservation is not None:
                await self._commit_redeem(reservation)
            # A mesh redeemer (no ``remote_instances`` row) carried its
            # version + identity-key claim. Recorded now that its
            # ``space_instances`` row exists; the raise sends it the roster
            # snapshot with its writer cert / key / channel grant (the ACK
            # above could not carry them: its version was unknown then).
            # ``record_mesh_member_claim`` owns every check.
            await self._federation.record_mesh_member_claim(event)
            # v_89 — now that its version is known (its row, or the mesh
            # claim just recorded): its card (carried by the redeem) is
            # stored, and the newcomer gets the space's member directory if
            # the space has a member reached through a GFS.
            seated_space = ack_payload.get("space_id")
            if self._directory is not None and isinstance(seated_space, str):
                card = self._directory.verify_seat_card(
                    event.payload.get("card"),
                    instance_id=event.from_instance,
                    gfs_url=(
                        sender.relay_via or ""
                        if sender is not None
                        and sender.source is InstanceSource.SPACE_SESSION
                        else ""
                    ),
                )
                if card is not None:
                    await self._directory.store_seat_card(seated_space, card)
                try:
                    await self._directory.reconcile(seated_space)
                except Exception:
                    log.warning("invite redeem: directory update failed", exc_info=True)

    async def _redeemer_may_moderate(
        self,
        event: FederationEvent,
        sender: RemoteInstance | None,
    ) -> bool:
        """Whether the household behind a §D2 REDEEM can store a
        ``moderator`` seat (v_41). A household we hold a ``remote_instances``
        row for — paired, or link-joined (``space_session``) — by that row's
        advertised version (``peer_supports``). A mesh-only one (no row) by
        the version claim sealed inside its routed, origin-authenticated
        REDEEM (:mod:`~socialhome.federation.mesh_member_claim`) — recorded
        only after the seat commits, so it is read here off the event.
        Anything else is unknown → ``False`` (the seat falls back to
        ``member``)."""
        min_version = FederationCapability.MIN_FOR_SPACE_MODERATOR_ROLE
        if sender is None and event.routed_path is not None:
            claim = parse_mesh_member_claim(
                event.payload, instance_id=event.from_instance
            )
            if claim is not None:
                return claim.proto_version >= min_version
        return await self._federation.peer_supports(
            event.from_instance, min_version=min_version
        )

    async def _consume_seat_and_build_ack(
        self,
        *,
        token: str,
        redeemer_instance_id: str,
        redeemer_user_id: str,
        redeemer_identity_pk: bytes | None,
        redeemer_anchor: object,
        redeemer_pk: str | None,
        redeemer_display: str | None,
        bootstrap: bool = False,
        over_gfs: bool = False,
        redeemer_may_moderate: bool = False,
        join_location: tuple[float, float] | None = None,
    ) -> tuple[dict | None, str | _Deny | None, _SeatReservation | None]:
        """Issuer-side authorization + seating for one redeem.

        ``redeemer_identity_pk`` / ``redeemer_anchor`` — P5 person-ID
        anchor: the redeeming household's identity key as we hold it (the
        §D2 sender's pinned key or mesh claim, the §D2b body's key bound to
        its instance id) and the anchor the redeem carried. Checked FIRST
        (:func:`~socialhome.services.space_member_guard.user_id_proven`),
        before the re-ACK, the consume, the ban and every roster read, and
        refused with the same opaque :data:`REDEEM_DENY_REASON` and an
        untouched link — so the answer depends only on the requester's own
        anchor, never on whether the id is seated, was seated or is banned.
        A household can therefore only ever seat ids derived from its own
        key: an earlier squat by someone else no longer blocks the real
        person, and our own people (whose ids derive from OUR key) can never
        be claimed.

        ``redeemer_may_moderate`` is whether the redeeming household runs
        v_41+ and can store a ``moderator`` seat; the caller decides it (a
        §D2 redeem from the peer row or mesh claim, a §D2b one from the
        version in its signed request). A ``moderator`` link redeemed by an
        older household seats ``member`` — the link is honoured, never
        refused — and is logged.

        ``bootstrap`` marks the §D2b invite-link leg, whose ACK rides the
        connection server's size-capped relay. The snapshot's cover and
        icon are bounded by the one cap every path carries
        (``SPACE_COVER_MAX_BYTES`` / ``SPACE_ICON_MAX_BYTES``), which fits
        that relay too — the joiner sees the cover every member sees.

        ``over_gfs`` (implied by ``bootstrap``) marks a redeem that reached
        us over the connection-server relay. Such a redeem is refused — the
        use handed back — for an ``internal`` link (migration 0079), and for
        any link of a PRIVATE space whose owner has ``private_gfs`` OFF: an
        internal link, or a private space that does not use a connection
        server, never seats a household through one. Read from the consumed
        row and the stored space, never from the request.

        ``join_location`` — the redeeming household's home rounded to
        ~1 km, as the redeem carried it (a local community decides on it).

        Returns ``(ack_body, None, reservation)`` on success or
        ``(None, reason, None)`` on every denial (a :class:`_Deny` when the
        DENY names more than its reason). The redeem is NOT
        committed yet: the caller hands the ACK to its transport first and
        then calls :meth:`_commit_redeem` — or :meth:`_rollback_redeem`
        when the ACK cannot be delivered, so a reply the relay refused
        never leaves a phantom member behind or burns the link. A
        household that is already seated (its earlier ACK was lost after
        the issuer committed) gets the ACK again with ``reservation=None``
        — nothing is spent, written or gossiped twice, and there is
        nothing to commit or roll back. Shared verbatim by the §D2 event path
        (:meth:`_on_redeem`) and the §D2b bootstrap path so the atomic
        token consume, the §13.7 ban check and the remote-member seating
        can never diverge between them.

        ``consume_invite_token`` is a single atomic UPDATE guarded on
        ``uses_remaining > 0``, the expiry **and** the §13.7 ban, so an
        unknown, expired, exhausted or banned redeem returns ``None`` here
        without ever moving the counter.

        Every denial returns the same opaque
        :data:`REDEEM_DENY_REASON`. The three former "issuer storage error
        during …" strings named the stage that failed, and the ban check's
        own string told a stranger whether they were banned — an oracle on
        a surface anybody holding a link can reach. The detail lives in
        ``log.exception`` on the issuer, where it belongs.
        """
        if not user_id_proven(redeemer_identity_pk, redeemer_anchor, redeemer_user_id):
            log.warning(
                "invite redeem from %s refused: user id %s is not proven by "
                "the household's identity key",
                redeemer_instance_id,
                redeemer_user_id,
            )
            return None, REDEEM_DENY_REASON, None
        reack = await self._reack_seated_redeemer(
            token,
            redeemer_instance_id=redeemer_instance_id,
            redeemer_user_id=redeemer_user_id,
        )
        if reack is not None:
            ack, reason = reack
            return ack, reason, None
        try:
            row = await self._spaces.consume_invite_token(
                token,
                # Folds §13.7 into the same statement: a banned redeemer
                # never decrements the counter, so twenty requests can no
                # longer exhaust a twenty-use link (and the uniform reason
                # below means they learn nothing from trying).
                redeemer_user_id=redeemer_user_id,
                # A token an "Ask to join" approval minted (v_84) is bound to
                # the approved household and person: dead to anyone else.
                redeemer_instance_id=redeemer_instance_id,
            )
        except Exception:
            log.exception(
                "invite redeem: consume_invite_token raised for token from %s",
                redeemer_instance_id,
            )
            return None, REDEEM_DENY_REASON, None

        if row is None:
            return None, REDEEM_DENY_REASON, None

        space_id = str(row.get("space_id") or "")
        if not space_id:
            log.warning("invite redeem: consumed token row carried no space_id")
            return None, REDEEM_DENY_REASON, None

        relayed = bootstrap or over_gfs
        allowed, unlock = (
            await self._relay_redeem_allowed(row) if relayed else (True, False)
        )
        if not allowed:
            log.info(
                "invite redeem: refused a redeem over the connection-server "
                "relay for space %s — the link is internal, or the private "
                "space does not use a connection server",
                space_id,
            )
            await self._release_token_use(token, space_id)
            return None, REDEEM_DENY_REASON, None

        # A local community: decided on the ~1 km location the redeem
        # carried — an invite link is no override. Checked after the consume
        # and the ban (so the specific reason reaches only a holder of a live
        # link who is not banned), and the use is handed back on every
        # refusal: the person may agree to send the location, or be approved.
        space = await self._spaces.get(space_id)
        if space is not None:
            refusal = await self._local_area_refusal(
                space,
                redeemer_instance_id=redeemer_instance_id,
                redeemer_user_id=redeemer_user_id,
                redeemer_pk=redeemer_pk,
                join_location=join_location,
            )
            if refusal is not None:
                await self._release_token_use(token, space_id)
                return None, refusal, None

        # The seat the ISSUER decided at mint time (migration 0053). The
        # redeemer never gets to ask for a role, so this is read here and
        # nowhere else.
        seat = str(row.get("role") or SpaceRole.MEMBER.value)
        if seat not in SEATABLE_REMOTE_ROLES:
            # The ``space_invite_tokens.role`` CHECK (migrations 0053 + 0080)
            # and the ``space_remote_members.role`` CHECK (0054 + 0065) agree
            # on exactly these four values, so this is unreachable on a
            # healthy row — it is the tripwire for a new seat being minted
            # before this side knows how to sit in it. Refuse rather than
            # seat a role we cannot gate: an unrecognised seat that fell
            # through to ``set_role`` would hit the CHECK anyway, but only
            # AFTER the use was spent and the instance registered.
            log.warning(
                "invite redeem: token for space carries unseatable role %r "
                "— refusing (a use was spent)",
                seat,
            )
            return None, REDEEM_DENY_REASON, None
        if (
            seat == SpaceRole.SUBSCRIBER
            and row.get("bound_instance_id")
            and space is not None
            and space.space_type in PUBLIC_SPACE_TIERS
            and not space.features.allow_subscribers
        ):
            # A follow's seat (the approval's token, bound to the
            # household) of a public / global space is written only while
            # the space takes followers (v_96): the switch may have gone off
            # between the approval and this redeem. The use is handed back.
            # An explicit follower link (unbound) is the owner's own grant
            # and works whatever the switch (invites.md).
            log.info(
                "invite redeem: refused a follower seat for space %s — it "
                "takes no followers",
                space_id,
            )
            await self._release_token_use(token, space_id)
            return None, REDEEM_DENY_REASON, None

        # An admin/mod link does NOT grant admin straight through (owner
        # decision, 2026-09-19). The redeeming household is seated as a
        # MEMBER now and a pending elevation is filed on the HOST; the owner
        # approves it with a click (``set_remote_member_role``). Only then,
        # and only while the owner lets admins act for it, does that
        # household get the signing seed — like any admin, on any path
        # (owner decision 2026-11-15). A leaked admin link is therefore at
        # worst a member on the host.
        pending_admin = seat == SpaceRole.ADMIN.value
        if pending_admin:
            seat = SpaceRole.MEMBER.value
        # A moderator link seats a moderator straight through — on the
        # paired, mesh AND link-joined paths alike: a moderator holds no
        # settings authority and never the seed (``list_admin_instances`` is
        # role-exact ``admin``), a link-joined moderator acts through the
        # host like any link-joined seat, and promoting such a household to
        # moderator is equally unrestricted. Only the v_41 floor applies,
        # as on a promotion — but a link degrades to ``member`` rather than
        # failing the redeem (the promotion path raises instead).
        if seat == SpaceRole.MODERATOR.value and not redeemer_may_moderate:
            log.info(
                "invite redeem: %s runs below v_%d and cannot hold a moderator "
                "seat — seated as a member in space %s",
                redeemer_instance_id,
                FederationCapability.MIN_FOR_SPACE_MODERATOR_ROLE,
                space_id,
            )
            seat = SpaceRole.MEMBER.value

        # §13.7 needs no separate check here: the ban is folded into the
        # same atomic UPDATE as the consume above (``redeemer_user_id``),
        # so a banned redeemer never reaches this point and never moves
        # the counter.

        # Seat the remote redeemer + register their instance so the
        # issuer's outbound fan-outs reach them.
        held = await self._remote_members.get(
            space_id, redeemer_instance_id, redeemer_user_id
        )
        if held is not None and held.role != SpaceRole.SUBSCRIBER.value:
            # Seated another way between the re-ACK check and here (a
            # promotion): never overwrite it — hand the use back and answer
            # from the seat it holds.
            await self._release_token_use(token, space_id)
            reack = await self._reack_seated_redeemer(
                token,
                redeemer_instance_id=redeemer_instance_id,
                redeemer_user_id=redeemer_user_id,
            )
            ack, reason = reack if reack is not None else (None, REDEEM_DENY_REASON)
            return ack, reason, None
        prior_role = held.role if held is not None else None
        try:
            # The seat lands in the SAME write as the row. It used to be
            # an ``add`` (always ``member``) followed by a ``set_role``,
            # which on the Follower path was a durability hole: a crash
            # between the two left a household that paid for a read-only
            # seat sitting as a full ``member`` — and that row is exactly
            # what the §24.11 space-writer gate reads to refuse its
            # writes. Both directions ride the one INSERT: up to admin, or
            # down to a read-only follower.
            #
            # It is written BEFORE the ACK leaves because the ACK's roster
            # snapshot has to carry it; everything anyone else observes
            # waits for :meth:`_commit_redeem`.
            await self._remote_members.add(
                space_id=space_id,
                instance_id=redeemer_instance_id,
                user_id=redeemer_user_id,
                user_pk=redeemer_pk,
                display_name=redeemer_display,
                role=seat,
            )
        except Exception:
            log.exception(
                "invite redeem: seating remote member failed for"
                " space_id=%s instance=%s user_id=%s",
                space_id,
                redeemer_instance_id,
                redeemer_user_id,
            )
            await self._release_token_use(token, space_id)
            return None, REDEEM_DENY_REASON, None

        reservation = _SeatReservation(
            token=token,
            space_id=space_id,
            instance_id=redeemer_instance_id,
            user_id=redeemer_user_id,
            user_pk=redeemer_pk,
            display_name=redeemer_display,
            seat=seat,
            pending_admin=pending_admin,
            prior_role=prior_role,
            unlock_private_gfs=unlock,
            via_gfs_id=(str(row["gfs_id"]) if unlock and row.get("gfs_id") else None),
        )

        # An ADMIN seat gets the ROLE and nothing else. NO signing-seed
        # share happens here, on either leg, and none should be added:
        # the seed is the authority to act AS the space, retiring it again
        # (the v_44 owner-certified rotation) only reaches the households and
        # connection servers that support it — a mixed-version window keeps
        # the old key alive there — and a household met through a public
        # link is exactly the household we cannot make that bet on —
        # anyone who saw the URL could be holding it. The seat is a
        # delegated admin WITHOUT authority: its actions ride
        # SPACE_REMOTE_ADMIN_ACTION to the host, which signs them. The
        # seed still travels on an explicit promotion
        # (``set_remote_member_role``), which is a deliberate act about a
        # household the owner already knows. See "An admin met through a
        # link never holds the signing seed" in docs/protocol/invites.md.
        try:
            ack_body = await self._build_ack_body(
                space_id,
                seat=seat,
                pending_admin=pending_admin,
            )
        except Exception:
            log.exception(
                "invite redeem: building the ACK failed for space_id=%s",
                space_id,
            )
            await self._rollback_redeem(reservation)
            return None, REDEEM_DENY_REASON, None
        return ack_body, None, reservation

    async def _local_area_refusal(
        self,
        space: Space,
        *,
        redeemer_instance_id: str,
        redeemer_user_id: str,
        redeemer_pk: str | None,
        join_location: tuple[float, float] | None,
    ) -> str | _Deny | None:
        """``None`` — seat (not a local community we host, clearly inside,
        or an admin already approved this person); else the DENY.

        Near the edge the redeem becomes a join request for the admins
        (whatever the join mode), and the DENY names it so the redeemer can
        match the answer; a person whose request is already pending gets
        that one again, with no second check."""
        own = self._federation.own_instance_id
        if hosted_local_area(space, own) is None:
            return None
        if await self._spaces.has_approved_join_request(
            space.id,
            redeemer_user_id,
            remote_applicant_instance_id=redeemer_instance_id,
            within_days=APPROVAL_HONOURED_DAYS,
        ):
            # The admins approved this person: their decision, no check.
            return None
        pending = await pending_join_request_id(
            self._spaces,
            space.id,
            redeemer_user_id,
            household_instance_id=redeemer_instance_id,
        )
        if pending is not None:
            return _Deny(REDEEM_DENY_REASON_JOIN_REQUESTED, space.id, pending)
        try:
            verdict = await require_local_eligibility(
                space,
                household_instance_id=redeemer_instance_id,
                own_instance_id=own,
                join_point=join_location,
                budget=self._local_area_budget,
                seeker_user_id=redeemer_user_id,
            )
        except LocationRequiredError:
            return REDEEM_DENY_REASON_LOCATION_REQUIRED
        except OutsideAreaError:
            return REDEEM_DENY_REASON_OUTSIDE_AREA
        except LocalAreaRateLimitedError:
            return REDEEM_DENY_REASON_AREA_RATE_LIMITED
        except SpacePermissionError, RuntimeError:
            # No budget wired: refused (fail closed), never seated uncounted.
            log.exception("invite redeem: local-community check unavailable")
            return REDEEM_DENY_REASON
        if verdict is not Eligibility.EDGE:
            return None
        request_id = await file_remote_join_request(
            self._spaces,
            self._bus,
            space_id=space.id,
            household_instance_id=redeemer_instance_id,
            user_id=redeemer_user_id,
            area_verdict=verdict,
            applicant_pk=redeemer_pk,
        )
        return _Deny(REDEEM_DENY_REASON_JOIN_REQUESTED, space.id, request_id)

    async def _build_ack_body(
        self,
        space_id: str,
        *,
        seat: str,
        pending_admin: bool,
    ) -> dict:
        """``{space_id, role[, pending_role], space_meta}`` for an ACK.

        Pull the full space row so we can ship metadata + the member
        roster back to the receiver. Without the meta the receiver's stub
        card is blank; without the roster the receiver's Members tab shows
        only herself (#115).
        """
        space = await self._spaces.get(space_id)
        ack_body: dict = {
            "space_id": space_id,
            "role": seat,
        }
        if pending_admin:
            ack_body["pending_role"] = SpaceRole.ADMIN.value
        if space is not None:
            ack_body["space_meta"] = await build_space_snapshot_for_federation(
                space,
                space_repo=self._spaces,
                remote_member_repo=self._remote_members,
                user_repo=self._users,
                own_instance_id=self._federation.own_instance_id,
                cover_repo=self._cover_repo,
                icon_repo=self._icon_repo,
                space_crypto_service=self._space_crypto,
                # v_44 — the owner's cert for the current authority key, so
                # a redeemer whose old stub pins a retired key re-pins.
                authority_cert=owner_authority_cert_via(self._federation, space),
                owner_statement=owner_statement_via(self._federation, space),
                unfittable=self._unfittable,
            )
        return ack_body

    async def _reack_seated_redeemer(
        self,
        token: str,
        *,
        redeemer_instance_id: str,
        redeemer_user_id: str,
    ) -> tuple[dict | None, str | None] | None:
        """Answer the retry of a redeem the issuer already committed.

        The ACK can be lost AFTER the issuer committed (the relay accepted
        it, then the joiner's socket dropped; a direct send sat in the
        outbox past the joiner's timeout). The joiner saw a timeout and
        retries — and a single-use link is spent by then, so without this
        the retry was a DENY for a household the host already counts as a
        member. When the token (in any state — spent and expired included,
        but not revoked) names a space in which this exact
        ``(instance, user)`` already holds a live seat, the ACK is rebuilt
        from that seat and nothing is consumed, written or gossiped.

        Returns ``None`` when the redeemer is not seated there (the normal
        path runs), else ``(ack_body, None)`` or ``(None, reason)`` for a
        seated redeemer that is banned. The seat is keyed on the
        §24.11-authenticated instance id, so another household holding the
        same token string gets nothing from this; and an already-seated
        member learns nothing it does not already receive as a member.
        """
        try:
            space_id = await self._spaces.get_invite_token_space_id(token)
            if not space_id:
                return None
            seat = await self._remote_members.get(
                space_id,
                redeemer_instance_id,
                redeemer_user_id,
            )
            if seat is None:
                return None
            if await banned_from_space(
                self._spaces,
                space_id,
                user_id=redeemer_user_id,
                instance_id=redeemer_instance_id,
            ):
                return None, REDEEM_DENY_REASON
            role = str(seat.role or SpaceRole.MEMBER.value)
            if role not in REACKABLE_REMOTE_ROLES:
                return None, REDEEM_DENY_REASON
            if role == SpaceRole.SUBSCRIBER.value and (
                await self._spaces.get_invite_token_role(space_id, token)
            ) not in (None, SpaceRole.SUBSCRIBER.value):
                # Step up (owner 2026-11-26): a follower redeeming a writer
                # token — the bound member token an approval of its request
                # minted, or a member link — spends it like any redeem and
                # is seated with that role over its follower seat.
                return None
            ack_body = await self._build_ack_body(
                space_id,
                seat=role,
                pending_admin=False,
            )
        except Exception:
            log.exception(
                "invite redeem: re-ACK lookup failed for a redeem from %s",
                redeemer_instance_id,
            )
            return None, REDEEM_DENY_REASON
        log.info(
            "invite redeem: %s is already seated in space %s — answering its "
            "retry with the ACK again",
            redeemer_instance_id,
            space_id,
        )
        return ack_body, None

    async def _commit_redeem(self, res: _SeatReservation) -> None:
        """Publish a redeem whose ACK has been handed to its transport.

        Runs everything another household (or the local UI) can observe,
        in the order it always ran: the seat-live event, the v_23 roster
        gossip, the ``space_instances`` fan-out target, and — for an admin
        link — the pending elevation. Every step is fail-soft: the joiner
        may already hold the ACK, so nothing here can turn the redeem
        into a DENY any more; the next snapshot / §25.6 sync reconciles a
        step that raised.
        """
        try:
            await self._bus.publish(
                SpaceRemoteSeatLive(
                    space_id=res.space_id,
                    instance_id=res.instance_id,
                    user_id=res.user_id,
                )
            )
        except Exception:
            log.exception(
                "invite redeem: seat-live publish failed for space_id=%s",
                res.space_id,
            )
        # v_23 roster gossip, deliberately BEFORE the redeemer's own
        # ``space_instances`` row exists.
        #
        # ``broadcast_to_space_members`` targets ``space_instances``, so
        # running it here reaches exactly the households that were already
        # in the space — which is the whole point: they need a row for the
        # new household, or their §24.11 space-writer gate has nothing to
        # refuse a Follower on (it is deliberately lenient about a
        # household it holds no row for). The redeemer must NOT be among
        # them: its roster came in the ACK's snapshot.
        if self._space_service is not None:
            try:
                await self._space_service.broadcast_remote_member_joined(
                    res.space_id,
                    instance_id=res.instance_id,
                    user_id=res.user_id,
                    user_pk=res.user_pk,
                    display_name=res.display_name,
                    role=res.seat,
                    # The ACK's roster was taken at seat time.
                    send_snapshot=False,
                )
            except Exception:
                log.exception(
                    "invite redeem: roster gossip failed for space_id=%s instance=%s",
                    res.space_id,
                    res.instance_id,
                )
        try:
            await self._spaces.add_space_instance(res.space_id, res.instance_id)
        except Exception:
            log.exception(
                "invite redeem: registering space instance failed for "
                "space_id=%s instance=%s",
                res.space_id,
                res.instance_id,
            )
        await self._unlock_private_gfs(res)
        if res.pending_admin and self._space_service is not None:
            # Host-side pending elevation for the owner to approve. The
            # owner can still promote from the members list if it raises.
            try:
                await self._space_service.file_admin_elevation_request(
                    res.space_id,
                    res.user_id,
                    remote_instance_id=res.instance_id,
                    remote_pk=res.user_pk,
                )
            except Exception:
                log.exception(
                    "invite redeem: filing admin elevation failed for "
                    "space_id=%s instance=%s",
                    res.space_id,
                    res.instance_id,
                )

    async def _unlock_private_gfs(self, res: _SeatReservation) -> None:
        """A grandfathered link just seated a household over the relay into a
        private space whose ``private_gfs`` is OFF: turn it ON on the host
        through the owner's normal path (config federation, channel,
        grants). Runs after the seat and its ``space_instances`` row exist,
        so the new channel's grants reach the joiner too. Fail-soft."""
        if not res.unlock_private_gfs or self._space_service is None:
            return
        try:
            await self._space_service.enable_private_gfs_for_legacy_link(
                res.space_id, gfs_id=res.via_gfs_id
            )
        except Exception:
            log.exception(
                "invite redeem: turning private_gfs on after a grandfathered "
                "link failed for space_id=%s",
                res.space_id,
            )

    async def _rollback_redeem(
        self,
        res: _SeatReservation,
        *,
        space_session: bool = False,
    ) -> None:
        """Undo a redeem whose ACK never left: un-seat, hand the use back.

        Nothing observable ran yet (no seat-live event, no gossip, no
        fan-out target — :meth:`_commit_redeem` never did), so un-seating
        the one roster row and restoring the one token use is the whole
        undo. The seat is tombstoned rather than deleted, which is also
        exactly right for a household that had been kicked before and was
        re-seated by this redeem. ``space_session`` also drops the §D2b
        space-scoped instance row seated for the reply, once nothing else
        justifies it — silently, since that household never joined.
        """
        log.warning(
            "invite redeem: rolling back the seat of %s in space %s — the ACK "
            "could not be delivered, so the link keeps its use",
            res.instance_id,
            res.space_id,
        )
        try:
            if res.prior_role is not None:
                # A step up whose ACK never left: the follower seat it was.
                await self._remote_members.set_role(
                    res.space_id, res.instance_id, res.user_id, res.prior_role
                )
            else:
                await self._remote_members.remove(
                    res.space_id,
                    res.instance_id,
                    res.user_id,
                )
        except Exception:
            log.exception(
                "invite redeem: un-seating %s in space %s failed",
                res.instance_id,
                res.space_id,
            )
        await self._release_token_use(res.token, res.space_id)
        if space_session and self._space_service is not None:
            try:
                await self._space_service.revoke_space_session_if_orphaned(
                    res.instance_id,
                    notify=False,
                )
            except Exception:
                log.exception(
                    "invite redeem: dropping the space-session seat of %s failed",
                    res.instance_id,
                )

    async def _relay_redeem_allowed(self, row: dict) -> tuple[bool, bool]:
        """``(allowed, unlock)`` for a consumed token ``row`` redeemed through
        the connection-server relay. Never an ``internal`` link; never a link
        of a PRIVATE space whose owner has ``private_gfs`` OFF — except a
        grandfathered ``gfs_legacy`` link (minted before migration 0079),
        which still seats and then turns the option ON (``unlock``)."""
        via = str(row.get("via") or "")
        if via == INVITE_VIA_INTERNAL:
            return False, False
        space = await self._spaces.get(str(row.get("space_id") or ""))
        if space is None:
            return False, False
        if space.space_type is not SpaceType.PRIVATE or space.features.private_gfs:
            return True, False
        if via == INVITE_VIA_GFS_LEGACY:
            return True, True
        return False, False

    async def _release_token_use(self, token: str, space_id: str) -> None:
        try:
            await self._spaces.release_invite_token_use(token)
        except Exception:
            log.exception(
                "invite redeem: handing a token use back failed for space_id=%s",
                space_id,
            )

    async def _on_redeem_ack(self, event: FederationEvent) -> None:
        """Receiver-side: resolve the in-flight Future with the issuer's
        payload. No-op if the nonce isn't ours (late ACK after timeout)
        or if the answer came from a household we did not address.

        On a mesh-routed redeem ``from_instance`` is the *origin* of the
        inner event (``routed_envelope`` rebuilds it that way), so the
        pin reads the same on both the direct and the routed path.
        """
        p = event.payload
        nonce = str(p.get("redeem_nonce") or "")
        if not nonce:
            return
        fut = self._pending.get(nonce)
        if fut is None or fut.done():
            return
        if not self._is_addressed_issuer(nonce, event):
            return
        fut.set_result(
            {
                "space_id": str(p.get("space_id") or ""),
                "role": str(p.get("role") or SpaceRole.MEMBER.value),
                # An admin/mod link seats a member and leaves the admin role
                # pending the owner's approval; surface it so the SPA can say
                # so. Absent for member/subscriber links.
                "pending_role": p.get("pending_role"),
                # Forward the host's snapshot so request_redeem can seat the
                # local stub + membership + roster. Dropping it here was why
                # a cross-household invite-link redeem never surfaced the
                # space on the redeemer's side (the seating block keyed on
                # result["space_meta"] which was always absent).
                "space_meta": p.get("space_meta"),
                # v_89 — the issuer's version (a mesh-only host has no row).
                "proto_version": p.get("proto_version"),
            }
        )

    async def _on_redeem_deny(self, event: FederationEvent) -> None:
        """Receiver-side: resolve the in-flight Future with a
        :class:`SpacePermissionError` carrying the issuer's reason.
        """
        p = event.payload
        nonce = str(p.get("redeem_nonce") or "")
        if not nonce:
            return
        fut = self._pending.get(nonce)
        if fut is None or fut.done():
            return
        if not self._is_addressed_issuer(nonce, event):
            return
        reason = str(p.get("reason") or "invite redeem denied by issuer")
        fut.set_exception(
            _local_area_deny_error(reason, p) or SpacePermissionError(reason)
        )

    def _is_addressed_issuer(self, nonce: str, event: FederationEvent) -> bool:
        """True when ``event`` answers the household we sent ``nonce`` to.

        Without it, a ``redeem_nonce`` is an address anybody may answer:
        a confirmed peer that observes one can ACK somebody else's
        redeem, and the local seating writes ITS ``space_meta`` — a stub
        space, a membership row and a roster we never asked for — or
        DENY it, cancelling a legitimate join. The nonce identifies the
        request; this identifies the respondent.

        Fails **closed** on an unknown nonce: every path that creates one
        records its addressee in the same breath, so a live Future with
        no recorded issuer is a bug, not a legacy shape to tolerate.
        """
        expected = self._pending_issuer.get(nonce, "")
        if event.from_instance != expected:
            log.warning(
                "invite redeem: %s answered a redeem addressed to %s — ignoring",
                event.from_instance,
                expected,
            )
            return False
        return True

    # ── §D2b bootstrap redeem (no pre-existing relationship) ───────────

    async def _request_redeem_bootstrap(
        self,
        token: str,
        *,
        viewer_user_id: str,
        user: Any,
        hint: InviteBootstrapHint,
        join_location: dict[str, float] | None = None,
        card: MemberCard | None = None,
    ) -> dict:
        """Seal a redeem request to the issuer and await the sealed reply.

        The issuer is a stranger: no pairing, no mesh route, no address.
        What we do have is the invite blob, and **possession of a valid
        token is the authorization** — so the request authenticates
        itself (Ed25519 over canonical JSON with our own identity key,
        TOFU-verified by the issuer) and travels as an opaque blob the
        relay can only route, never read.

        Raises :class:`SpacePermissionError` on a refusal we can name
        locally (issuer too old, unsealed material, relay down, DENY
        from the issuer) and ``TimeoutError`` when no reply lands.
        """
        assert self._relay_sender is not None
        # Version gate. There is no peer row to run ``peer_supports``
        # against — which is exactly why the invite blob carries the
        # issuer's advertised proto_version. An older issuer has no
        # handler for this envelope and would simply drop it, so fail
        # with the unchanged "pair first" wording instead of burning a
        # timeout on it.
        if hint.proto_version < FederationCapability.MIN_FOR_INVITE_BOOTSTRAP_REDEEM:
            raise SpacePermissionError(
                "no route to issuer — pair with them, or with one of"
                " their household's peers",
            )

        local = await self._federation_repo.get_local_identity()
        own_display_name = str((local or {}).get("display_name") or "")
        nonce = uuid.uuid4().hex
        body = {
            "kind": KIND_REDEEM,
            "invite_token": token,
            "space_id": hint.space_id,
            "redeem_nonce": nonce,
            "ts": datetime.now(UTC).isoformat(),
            "instance_id": self._federation.own_instance_id,
            "identity_pk": self._federation.own_identity_pk.hex(),
            "keywrap_pk": self._keywrap_public_key.hex(),
            "keywrap_sig": self._keywrap_sig,
            "display_name": own_display_name,
            "proto_version": OURS,
            "redeemer_user_id": viewer_user_id,
            # P5 — proves ``redeemer_user_id`` against ``identity_pk``.
            "redeemer_anchor": user.person_anchor,
            "redeemer_display_name": (user.display_name or user.username),
            "redeemer_public_key": getattr(user, "public_key", None),
        }
        if join_location is not None:
            # Inside the sealed body: the relay routes it, never reads it.
            body["join_location"] = join_location
        if card is not None:
            # v_89 — our signed member card, sealed to the host.
            body["card"] = card.to_wire()
        try:
            envelope = seal_bootstrap_envelope(
                body=body,
                identity_seed=self._federation.own_identity_seed,
                recipient_instance_id=hint.instance_id,
                recipient_identity_pk=hint.identity_pk,
                recipient_keywrap_pk=hint.keywrap_pk,
                recipient_keywrap_sig=hint.keywrap_sig,
            )
        except ValueError as exc:
            log.warning("invite bootstrap: refusing to seal redeem: %s", exc)
            raise SpacePermissionError(
                "this invite link's keys don't check out — ask for a fresh one",
            ) from exc

        loop = asyncio.get_event_loop()
        fut: asyncio.Future[dict] = loop.create_future()
        self._pending[nonce] = fut
        self._bootstrap_hints[nonce] = hint
        # Also pinned on the §D2 event legs: a confirmed peer must not be
        # able to answer a BOOTSTRAP redeem by sending a plain
        # SPACE_INVITE_TOKEN_REDEEM_ACK carrying this nonce.
        self._pending_issuer[nonce] = hint.instance_id
        try:
            delivered = await self._relay_sender.send_sealed_envelope(
                to_instance_id=hint.instance_id,
                envelope=envelope,
                # The blob was minted on (and served by) this connection
                # server, so it is the one relay we know reaches the
                # issuer — never fan the request out to the others.
                gfs_url=hint.gfs_url,
            )
            if not delivered:
                raise SpacePermissionError(
                    "couldn't reach the issuing household through the "
                    "GFS — try again later",
                )
            try:
                return await asyncio.wait_for(fut, timeout=self._timeout)
            except TimeoutError as exc:
                raise TimeoutError(
                    "issuer did not respond to invite-token redeem",
                ) from exc
        finally:
            self._pending.pop(nonce, None)
            self._bootstrap_hints.pop(nonce, None)
            self._pending_issuer.pop(nonce, None)

    async def handle_bootstrap_body(
        self,
        body: dict,
        *,
        gfs_url: str = "",
    ) -> dict:
        """Handle one unsealed §D2b bootstrap body from the relay.

        :class:`~socialhome.services.gfs_relay_inbound.GfsRelayInbound`
        owns the relay frame: it applies the process-wide throttle,
        unseals the blob with this household's key-wrap key and routes on
        the inner ``kind`` — relayed §24.11 envelopes straight to the
        pipeline, bootstrap bodies (``space_invite_bootstrap_redeem`` and
        its ack / deny) here.

        ``gfs_url`` is the connection server the blob arrived on; the
        reply leg goes back out the same way, so a household paired with
        several servers answers on the one the requester can hear.

        The §24.11 pipeline is deliberately **not** used for these: it
        resolves signing keys from a CONFIRMED ``remote_instances`` row,
        which by definition does not exist for a stranger. §11 pairing has
        the identical problem and solves it the same way — a self-signed,
        TOFU-verified body dispatched ahead of the pipeline
        (``docs/protocol/pairing.md``).

        Raises :class:`ValueError` on any validation failure; the caller
        drops the blob.
        """
        if not self._bootstrap_ready():
            raise ValueError("invite bootstrap is not configured on this host")
        self._check_family_limit("bodies", limit=BOOTSTRAP_BODY_INBOUND_LIMIT)
        validate_bootstrap_body(
            body,
            expected_kinds=frozenset({KIND_REDEEM, KIND_REDEEM_ACK, KIND_REDEEM_DENY}),
        )
        # Per-sender throttle, once the signature has proven who the
        # sender is (an unverified id would let anyone burn somebody
        # else's budget).
        sender = str(body.get("instance_id") or "")
        if self._rate_limiter is not None and not self._rate_limiter.is_allowed(
            f"invite-bootstrap:sender:{sender}",
            limit=BOOTSTRAP_PER_SENDER_LIMIT,
            window_s=BOOTSTRAP_PER_SENDER_WINDOW_S,
        ):
            raise ValueError("invite bootstrap per-sender rate limit exceeded")

        # Replay guard on the nonce, on the same cache + durable table
        # the §24.11 pipeline uses for ``msg_id``. Namespaced so a
        # bootstrap nonce can never collide with an envelope msg_id.
        nonce = str(body.get("redeem_nonce") or "")
        if not nonce:
            raise ValueError("bootstrap body missing redeem_nonce")
        if await self._federation.note_replay_id(f"invite-bootstrap:{nonce}"):
            raise ValueError(f"Replay detected: bootstrap nonce={nonce!r}")

        if body["kind"] == KIND_REDEEM:
            return await self._handle_bootstrap_redeem(body, gfs_url=gfs_url)
        return await self._handle_bootstrap_reply(body)

    def _check_family_limit(self, family: str, *, limit: int) -> None:
        """Throttle one traffic family on the shared relay socket.

        ``family`` is ``"bodies"`` (invite-bootstrap). The ``"envelopes"``
        family (relayed §24.11) is throttled under the same key scheme by
        :class:`~socialhome.services.gfs_relay_inbound.GfsRelayInbound`.
        Separate keys mean separate budgets — see
        :data:`BOOTSTRAP_BODY_INBOUND_LIMIT`.
        """
        if self._rate_limiter is None:
            return
        if not self._rate_limiter.is_allowed(
            f"invite-bootstrap:{family}",
            limit=limit,
            window_s=BOOTSTRAP_INBOUND_WINDOW_S,
        ):
            raise ValueError(f"invite bootstrap {family} rate limit exceeded")

    async def _handle_bootstrap_redeem(self, body: dict, *, gfs_url: str = "") -> dict:
        """Issuer-side: authorize a stranger's sealed redeem, reply sealed.

        Every gate above this point (shape caps, ``derive_instance_id``
        anti-tamper, signature, timestamp, replay) already ran in
        :func:`~socialhome.federation.invite_bootstrap
        .open_bootstrap_envelope` / :meth:`handle_bootstrap_body`.
        What is left is the authorization itself: an atomic token
        consume, the ban check, and the seating — all shared with the
        §D2 path via :meth:`_consume_seat_and_build_ack`.
        """
        redeemer_instance_id = str(body["instance_id"])
        nonce = str(body["redeem_nonce"])
        # We can only answer a redeemer whose key-wrap key is genuinely
        # bound to the identity that signed the request. An unbound one
        # means either a corrupt blob or an attempt to have us seal the
        # space snapshot (content key included!) to somebody else's key.
        keywrap_pub = verify_peer_keywrap(
            instance_id=redeemer_instance_id,
            identity_pk=str(body.get("identity_pk") or ""),
            keywrap_pk=str(body.get("keywrap_pk") or ""),
            keywrap_sig=str(body.get("keywrap_sig") or ""),
        )
        if keywrap_pub is None:
            raise ValueError(
                "bootstrap redeem key-wrap key is not bound to its identity",
            )

        redeemer_user_id = str(body.get("redeemer_user_id") or "")
        if not redeemer_user_id:
            await self._send_bootstrap_deny(
                body,
                nonce,
                REDEEM_DENY_REASON,
            )
            return {"ok": True, "denied": True}

        # Held from the "already seated?" check to the commit / rollback:
        # two redeems from the same household must not interleave.
        async with self._redeem_lock(redeemer_instance_id):
            return await self._bootstrap_redeem_locked(
                body,
                nonce=nonce,
                redeemer_instance_id=redeemer_instance_id,
                redeemer_user_id=redeemer_user_id,
                gfs_url=gfs_url,
            )

    async def _bootstrap_redeem_locked(
        self,
        body: dict,
        *,
        nonce: str,
        redeemer_instance_id: str,
        redeemer_user_id: str,
        gfs_url: str,
    ) -> dict:
        """The §D2b redeem proper, under the per-household redeem lock.

        Reserve (spend the use, write the seat), seal + relay the ACK, and
        only then commit. The relay answering "no" — a 413, a network
        failure — or an ACK that cannot fit it at all rolls the
        reservation back: no phantom member on the host, and the link
        keeps its use so the joiner's retry works.
        """
        ack_body, deny_reason, reservation = await self._consume_seat_and_build_ack(
            token=str(body.get("invite_token") or ""),
            redeemer_instance_id=redeemer_instance_id,
            redeemer_user_id=redeemer_user_id,
            # The sealed body's key — ``open_bootstrap_envelope`` bound it
            # to ``instance_id`` (``derive_instance_id``) and verified the
            # body's signature under it.
            redeemer_identity_pk=body_identity_pk(body),
            redeemer_anchor=body.get("redeemer_anchor"),
            redeemer_pk=(
                str(body["redeemer_public_key"])
                if body.get("redeemer_public_key")
                else None
            ),
            redeemer_display=(
                str(body["redeemer_display_name"])
                if body.get("redeemer_display_name")
                else None
            ),
            bootstrap=True,
            # No peer row exists yet on this leg: the version the redeemer
            # put in its sealed, identity-signed request — the same value
            # its space-session row is seated with just below.
            redeemer_may_moderate=(
                _int_or_one(body.get("proto_version"))
                >= FederationCapability.MIN_FOR_SPACE_MODERATOR_ROLE
            ),
            # Sealed to us end to end; never stored, never logged.
            join_location=parse_join_location(body.get("join_location")),
        )
        if ack_body is None:
            reason, extra = _split_deny(deny_reason)
            await self._send_bootstrap_deny(body, nonce, reason, extra=extra)
            return {"ok": True, "denied": True}

        # Space-scoped instance row — NOT a social peer. Seated once the
        # token has been consumed and BEFORE the ACK leaves, so the
        # joiner's first envelopes after it applies the ACK find a row;
        # a rollback drops it again.
        try:
            made_seat = await self._seat_space_session_instance(
                instance_id=redeemer_instance_id,
                display_name=str(body.get("display_name") or redeemer_instance_id[:8]),
                identity_pk=str(body["identity_pk"]),
                keywrap_pk=str(body["keywrap_pk"]),
                keywrap_sig=str(body["keywrap_sig"]),
                proto_version=int(body.get("proto_version") or 1),
                is_redeemer=False,
                # The server the request arrived on: the one relay we know
                # reaches this redeemer, and the one they are listening on.
                gfs_url=gfs_url,
            )
        except Exception:
            if reservation is not None:
                await self._rollback_redeem(reservation, space_session=True)
            raise
        await self._add_writer_cert(ack_body, redeemer_instance_id)
        # v_89 — the joiner reaches this space only through the GFS: its
        # signed card (its mailbox there) is checked now and stored once the
        # seat is committed; we answer with ours, naming our ONE mailbox at
        # this GFS (registered and claimed BEFORE the ACK leaves, so the
        # joiner's first envelopes land). Paired / mesh joiners never get
        # here (they redeem over the direct or routed path).
        space_id = str(ack_body["space_id"])
        joiner_card = None
        if (
            self._directory is not None
            and _int_or_one(body.get("proto_version"))
            >= FederationCapability.MIN_FOR_MAILBOX_MEMBER_MESH
        ):
            joiner_card = self._directory.verify_seat_card(
                body.get("card"), instance_id=redeemer_instance_id, gfs_url=gfs_url
            )
            # Bounded well inside the joiner's redeem timeout: a slow GFS
            # costs the ACK our card's mailbox, never the join (a late mint
            # reaches the joiner in the next directory delta).
            await self._ensure_mailbox(gfs_url, timeout=HOST_MINT_TIMEOUT_S)
            card = await self._own_card(space_id, gfs_url)
            if card is not None:
                ack_body["card"] = card.to_wire()
        acked = await self._send_bootstrap_ack(
            body,
            nonce,
            ack_body,
            gfs_url=gfs_url,
        )
        if not acked:
            # A re-ACK to an already-seated household (no reservation)
            # has nothing to undo: that seat was committed earlier.
            if reservation is not None:
                await self._rollback_redeem(reservation, space_session=True)
            return {"ok": True, "denied": True}
        if reservation is not None:
            await self._commit_redeem(reservation)
        # After the commit: its ``space_instances`` row now exists.
        if joiner_card is not None and self._directory is not None:
            await self._directory.store_seat_card(
                space_id,
                joiner_card,
                redeem=(gfs_url, False) if made_seat else None,
            )
        if reservation is None:
            return {"ok": True, "space_id": ack_body["space_id"]}
        # The ONE operator-visible record that a stranger joined through a
        # public link. Every other outcome on this path is already
        # observable (a DENY, a rejected relay envelope, a failed seal),
        # so without this the SUCCESS was the only silent one — an
        # operator asking "did that link work?" had nothing to read. The
        # routing facts only: who was seated, where, in what seat. Never
        # the token (a live bearer credential) and never the space name.
        log.info(
            "invite bootstrap: seated %s in space %s as %s — the redeem "
            "arrived over the connection-server relay",
            redeemer_instance_id,
            ack_body["space_id"],
            ack_body.get("role") or SpaceRole.MEMBER.value,
        )
        return {"ok": True, "space_id": ack_body["space_id"]}

    async def _send_bootstrap_ack(
        self,
        request_body: dict,
        nonce: str,
        ack_body: dict,
        *,
        gfs_url: str = "",
    ) -> bool:
        """Seal + relay the ACK, degrading rather than overflowing the relay.

        The images are already bounded for this leg, so the full ACK fits
        in practice. If it still does not (a roster big enough to fill the
        blob on its own), the ACK goes out again without the cover and icon
        — the join matters more than the art. Only when even that does not
        fit is the redeem answered with :data:`REDEEM_DENY_REASON_TOO_LARGE`
        so the joiner is told why instead of timing out.

        Returns ``True`` only when the relay ACCEPTED an ACK. ``False`` —
        the relay refused it (413, network) or nothing fit — tells the
        caller to roll the redeem back. A refused ACK gets no DENY chaser:
        the relay that just refused one is not going to carry the next,
        and the joiner's own timeout says "try again", which is now true.
        """
        reply = {"kind": KIND_REDEEM_ACK, "redeem_nonce": nonce, **ack_body}
        try:
            return await self._send_bootstrap_reply(
                request_body,
                reply,
                gfs_url=gfs_url,
            )
        except BootstrapEnvelopeTooLarge as exc:
            log.warning(
                "invite bootstrap: ACK for space %s does not fit the relay "
                "(%s) — resending without the cover and icon",
                ack_body.get("space_id"),
                exc,
            )
        meta = reply.get("space_meta")
        if isinstance(meta, dict):
            reply["space_meta"] = {
                k: v
                for k, v in meta.items()
                if k not in ("cover_webp_base64", "icon_webp_base64")
            }
        try:
            return await self._send_bootstrap_reply(
                request_body,
                reply,
                gfs_url=gfs_url,
            )
        except BootstrapEnvelopeTooLarge as exc:
            # The caller rolls the seat back. Logged at ERROR because this
            # is a space the invite-link path cannot serve at all.
            log.error(
                "invite bootstrap: ACK for space %s does not fit the relay even "
                "without images (%s) — the joiner is told the space is too "
                "large",
                ack_body.get("space_id"),
                exc,
            )
        await self._send_bootstrap_deny(
            request_body,
            nonce,
            REDEEM_DENY_REASON_TOO_LARGE,
            gfs_url=gfs_url,
        )
        return False

    async def _handle_bootstrap_reply(self, body: dict) -> dict:
        """Redeemer-side: resolve the in-flight redeem on a sealed reply.

        The reply is pinned to the issuer identity the invite blob
        advertised — a body that opens, verifies and is in-window but
        comes from a *different* household than the one we addressed is
        dropped rather than resolving the Future.
        """
        nonce = str(body["redeem_nonce"])
        hint = self._bootstrap_hints.get(nonce)
        fut = self._pending.get(nonce)
        if hint is None or fut is None or fut.done():
            # Late reply after our timeout, or a nonce that was never
            # ours. Nothing to resolve.
            return {"ok": True, "stale": True}
        if str(body.get("instance_id") or "") != hint.instance_id:
            raise ValueError(
                "bootstrap reply came from a household we did not address",
            )
        if body["kind"] == KIND_REDEEM_DENY:
            # The issuer's own ``reason`` is logged, never surfaced. On this
            # leg the issuer is a household we met through a public link —
            # letting its string through would render attacker-authored text
            # in our SPA, and the wire reason is opaque by design anyway
            # (:data:`REDEEM_DENY_REASON`), so there is nothing to lose.
            log.info(
                "invite bootstrap: %s denied our redeem (%r)",
                hint.instance_id,
                str(body.get("reason") or "")[:200],
            )
            # One reason gets its own (locally-authored) wording: the
            # issuer could not fit the space into the relay at all, which
            # a fresh link would not fix either.
            too_large = str(body.get("reason") or "") == REDEEM_DENY_REASON_TOO_LARGE
            fut.set_exception(
                # A local community's refusal maps to our own coded error.
                _local_area_deny_error(str(body.get("reason") or ""), body)
                or SpacePermissionError(
                    BOOTSTRAP_TOO_LARGE_CLIENT_MESSAGE
                    if too_large
                    else BOOTSTRAP_DENY_CLIENT_MESSAGE,
                ),
            )
            return {"ok": True, "denied": True}
        space_id = str(body.get("space_id") or "")
        role = str(body.get("role") or SpaceRole.MEMBER.value)
        # The redeemer's half of the pair of records above: a DENY is
        # logged, so an ACK has to be too, or the only visible outcome of
        # a link redeem is the failing one. Logged before the Future
        # resolves so the line is ordered ahead of whatever the awaiting
        # handler goes on to do with the snapshot.
        log.info(
            "invite bootstrap: %s acked our redeem for space %s (seat %s) "
            "over the connection-server relay",
            hint.instance_id,
            space_id,
            role,
        )
        fut.set_result(
            {
                "space_id": space_id,
                "role": role,
                "pending_role": body.get("pending_role"),
                # The host's current version (the link's may be old).
                "proto_version": body.get("proto_version"),
                "space_meta": body.get("space_meta"),
                # v_89 — the host's member card (verified when the seat is
                # written, against the hint's instance id and GFS).
                "card": body.get("card"),
            }
        )
        return {"ok": True}

    async def _send_bootstrap_deny(
        self,
        request_body: dict,
        nonce: str,
        reason: str,
        *,
        gfs_url: str = "",
        extra: dict | None = None,
    ) -> None:
        """Best-effort sealed DENY back to the redeemer.

        Same contract as :meth:`_send_deny` on the §D2 path — logged,
        never raised: a failed DENY just leaves the redeemer waiting out
        its own timeout, which is what a dropped frame looks like too.
        """
        try:
            await self._send_bootstrap_reply(
                request_body,
                {
                    "kind": KIND_REDEEM_DENY,
                    "redeem_nonce": nonce,
                    "reason": reason,
                    **(extra or {}),
                },
                gfs_url=gfs_url,
            )
        except Exception:
            log.exception("invite bootstrap: DENY ship-back failed")

    async def _send_bootstrap_reply(
        self,
        request_body: dict,
        reply: dict,
        *,
        gfs_url: str = "",
    ) -> bool:
        """Seal ``reply`` to the requester's key-wrap key and relay it.

        Returns whether the relay accepted it. Raises
        :class:`BootstrapEnvelopeTooLarge` when it would not fit."""
        assert self._relay_sender is not None
        local = await self._federation_repo.get_local_identity()
        envelope = seal_bootstrap_envelope(
            body={
                **reply,
                "ts": datetime.now(UTC).isoformat(),
                "instance_id": self._federation.own_instance_id,
                "identity_pk": self._federation.own_identity_pk.hex(),
                "keywrap_pk": self._keywrap_public_key.hex(),
                "keywrap_sig": self._keywrap_sig,
                "display_name": str((local or {}).get("display_name") or ""),
                "proto_version": OURS,
            },
            identity_seed=self._federation.own_identity_seed,
            recipient_instance_id=str(request_body["instance_id"]),
            recipient_identity_pk=str(request_body["identity_pk"]),
            recipient_keywrap_pk=str(request_body["keywrap_pk"]),
            recipient_keywrap_sig=str(request_body["keywrap_sig"]),
        )
        delivered = await self._relay_sender.send_sealed_envelope(
            to_instance_id=str(request_body["instance_id"]),
            envelope=envelope,
            gfs_url=gfs_url,
        )
        if not delivered:
            # The redeemer will only see its own timeout, so this line is
            # the one place the refusal is visible at all.
            log.warning(
                "invite bootstrap: the connection server refused our %s to %s",
                reply.get("kind"),
                request_body["instance_id"],
            )
        return bool(delivered)

    async def _seat_space_session_instance(
        self,
        *,
        instance_id: str,
        display_name: str,
        identity_pk: str,
        keywrap_pk: str,
        keywrap_sig: str,
        proto_version: int,
        is_redeemer: bool,
        gfs_url: str = "",
        via_mesh: bool = False,
    ) -> bool:
        """Persist the counterpart as a **space-scoped** instance row.
        Returns whether a seat row was written (``False``: an existing
        relationship was kept).

        :data:`~socialhome.domain.federation.InstanceSource.SPACE_SESSION`
        is what makes this row space-scoped rather than a full social
        peer: DMs, the user roster, presence, the friends constellation,
        app / calendar peer pickers and the auto-pair vouching relay all
        read the *social* peer list, which excludes this source. Space
        federation — the space's own events, roster, content key, mesh
        relaying — reads the space's own instance list and works
        normally.

        Session keys come from a static-static X25519 exchange over the
        two households' published key-wrap keys (each already verified
        as bound to its identity), so the pair holds directional AES
        keys without a further round-trip. No ``PairingConfirmed`` is
        published — that event kicks off the user roster sync, DM
        history backfill and public-space snapshot, none of which a
        space-scoped relationship is entitled to.
        """
        assert self._key_manager is not None
        peer_keywrap_pub = verify_peer_keywrap(
            instance_id=instance_id,
            identity_pk=identity_pk,
            keywrap_pk=keywrap_pk,
            keywrap_sig=keywrap_sig,
        )
        if peer_keywrap_pub is None:
            raise ValueError(
                "refusing to seat a space-session instance whose key-wrap "
                "key is not bound to its identity",
            )
        key_self_to_remote, key_remote_to_self = derive_space_session_keys(
            own_keywrap_priv=self._keywrap_private_key,
            peer_keywrap_pub=peer_keywrap_pub,
            is_redeemer=is_redeemer,
        )
        # An unpair tombstone is hidden from this lookup (it is no
        # relationship); ``save_instance`` below replaces it outright.
        existing = await self._federation_repo.get_instance(instance_id)
        if (
            existing is not None
            and existing.status is PairingStatus.CONFIRMED
            and not (
                # v_89 — a seat made from a host's member directory (no relay
                # of its own) is replaced by a sealed-redeem seat: the other
                # side holds no row (it redeemed over the bootstrap leg), so
                # both must take the redeem's roles, or their static-static
                # keys would not match.
                gfs_url
                and existing.source is InstanceSource.SPACE_SESSION
                and not existing.relay_via
            )
        ):
            # Never downgrade or re-key an existing RELATIONSHIP (a real
            # pairing, or a second space joined with the same household)
            # off the back of an invite link.
            return False
        pending = (
            existing
            if existing is not None and existing.status is not PairingStatus.CONFIRMED
            else None
        )
        if pending is not None:
            # …but a pending row is not a relationship: it is a pairing
            # handshake in flight, and bailing out on it left this seat
            # with no session keys, no ``relay_via`` and no key-wrap key —
            # so the redeem ACKed, both households believed they were
            # seated, and then every envelope failed silently because the
            # relay transport had nothing to seal to. The seat takes the
            # row. The handshake is not thrown away for it: its half is
            # kept beside the new seat (below), exactly where it would be
            # had the seat been there first — a seat and a pending pairing
            # never overwrite each other, whichever comes first.
            log.info(
                "invite bootstrap: seating %s over its pending pairing (%s) "
                "— the handshake goes on beside the seat",
                instance_id,
                pending.status.value,
            )
        now = datetime.now(UTC).isoformat()
        await self._federation_repo.save_instance(
            RemoteInstance(
                id=instance_id,
                display_name=display_name,
                remote_identity_pk=identity_pk,
                key_self_to_remote=self._key_manager.encrypt(key_self_to_remote),
                key_remote_to_self=self._key_manager.encrypt(key_remote_to_self),
                # No address is exchanged on this path by design — the
                # invite blob is public, so neither household publishes
                # an inbox URL to the other. See the "reaching a
                # bootstrap member" note in docs/protocol/invites.md.
                remote_inbox_url="",
                # The two halves of "how do I reach this household": the
                # connection server that introduced the pair, and the
                # static key-wrap key every envelope for them is sealed
                # to before that server carries it. Both are read back by
                # :class:`~socialhome.federation.gfs_relay_transport
                # .GfsRelayTransport` on every send, so both have to
                # survive a restart — the key-wrap key cannot be
                # re-derived from anything else on the row.
                relay_via=gfs_url or None,
                remote_keywrap_pk=peer_keywrap_pub.hex(),
                local_inbox_id=(
                    existing.local_inbox_id
                    if existing is not None and existing.local_inbox_id
                    else secrets.token_urlsafe(24)
                ),
                status=PairingStatus.CONFIRMED,
                source=InstanceSource.SPACE_SESSION,
                # ``RemoteInstance.share_home`` defaults True — right for a
                # household you scanned a QR code with in your kitchen,
                # wrong for one that walked in off a public link. Our home
                # GPS is a social disclosure and this is not a social
                # relationship, so the seat starts closed; the owner can
                # open it per-peer from the SPA like any other.
                share_home=False,
                proto_version=proto_version,
                paired_at=now,
                seat_via_mesh=via_mesh,
            )
        )
        if pending is not None:
            await self._keep_pending_beside_seat(pending)
        return True

    async def _keep_pending_beside_seat(self, pending: RemoteInstance) -> None:
        """The seat just took the row of a pairing handshake in flight:
        keep that handshake's half beside the seat
        (:class:`~socialhome.federation.pending_pairing.PendingPairings`)
        for as long as it could still complete, and hand the seat row back
        the opt-ins the handshake had set on it. Fail-soft: the seat is
        what the space needs; a handshake that cannot be kept is started
        again by the people."""
        try:
            # A pairing code's half for the code's lifetime, a request for
            # the introduction's, an approval until it confirms.
            ttl_s: float | None = {
                PENDING_KIND_CODE: float(PAIRING_TTL_SECONDS),
                PENDING_KIND_REQUEST: float(AUTO_PAIR_REQUEST_TTL_SECONDS),
            }.get(pending_kind(pending) or "")
            if pending.gfs_relay:
                # The relay opt-in of a GFS-reach code is the pairing's,
                # not the seat's (the half carries it to the confirmation).
                await self._federation_repo.set_gfs_relay(pending.id, enabled=False)
            await self._federation.pending_pairings.save(
                pending,
                ttl_s=ttl_s,
                # Still the half of its pairing code: the peer's cancel
                # over the seat names that token.
                token=await self._federation_repo.pairing_token_for_inbox(
                    pending.local_inbox_id
                ),
            )
        except Exception:
            log.warning(
                "invite bootstrap: could not keep the pending pairing with "
                "%s beside its new seat",
                pending.id,
                exc_info=True,
            )

    # ── Internal helpers ───────────────────────────────────────────────

    async def _send_deny(
        self,
        to_instance_id: str,
        nonce: str,
        reason: str,
        *,
        routed_route_id: str | None = None,
        extra: dict | None = None,
    ) -> None:
        """Best-effort DENY ship-back. Logged but never raised — a
        failed DENY just leaves the receiver hanging until its timeout,
        which is the same outcome as the network dropping the frame.

        ``routed_route_id``, when set, ships the DENY back via
        :meth:`SpaceRoutedHandler.send_routed_reply` — required when
        the inbound came via SPACE_ROUTED because the receiver isn't
        a direct peer. The reply leg reuses the forward leg's
        ephemeral keypair so relays still see only ciphertext.
        """
        deny_payload = {
            "redeem_nonce": nonce,
            "reason": reason,
            **(extra or {}),
        }
        try:
            if routed_route_id is not None and self._routed_handler is not None:
                await self._routed_handler.send_routed_reply(
                    route_id=routed_route_id,
                    inner_event_type=(
                        FederationEventType.SPACE_INVITE_TOKEN_REDEEM_DENY
                    ),
                    inner_payload=deny_payload,
                )
            else:
                await self._federation.send_event(
                    to_instance_id=to_instance_id,
                    event_type=(FederationEventType.SPACE_INVITE_TOKEN_REDEEM_DENY),
                    payload=deny_payload,
                )
        except Exception:
            log.exception(
                "SPACE_INVITE_TOKEN_REDEEM_DENY ship-back to %s failed",
                to_instance_id,
            )
