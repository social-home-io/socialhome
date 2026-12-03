"""Zero-leak cross-household invites for private spaces (§D1b).

Three inbound event types + one outbound:

* ``SPACE_PRIVATE_INVITE`` — host → invitee's household. The plaintext
  envelope carries ONLY routing fields; space metadata (space_id,
  display hint, inviter, invite_token) lives entirely in the encrypted
  payload. §25.8.21 compliant.
* ``SPACE_PRIVATE_INVITE_ACCEPT`` — invitee → host.
* ``SPACE_PRIVATE_INVITE_DECLINE`` — invitee → host.
* ``SPACE_REMOTE_MEMBER_REMOVED`` — host → former invitee's household
  when a remote member is removed from the space.

The handler persists the invitation on receive so the UI can surface
accept / decline buttons, and on accept wires the invitee as a
:class:`SpaceRemoteMember` so the host's subsequent
``SPACE_POST_CREATED`` fan-outs include them in the recipient list.
"""

from __future__ import annotations

import asyncio
import base64
import logging
import time
from collections import OrderedDict
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

from ..crypto import ed25519_public_key
from ..domain.events import (
    RemoteSpaceInviteAccepted,
    RemoteSpaceInviteDeclined,
    RemoteSpaceInviteReceived,
    RemoteSpaceLocationRemoved,
    RemoteSpaceLocationUpdated,
    RemoteSpaceMemberRemoved,
    SpaceAdminAuthorityRevoked,
    SpaceAdminSeedStored,
    SpaceRemoteSeatEnded,
    SpaceRemoteSeatLive,
)
from ..domain.federation import (
    DELIVERY_ERROR_QUEUED,
    FederationEvent,
    FederationEventType,
)
from ..domain.local_community import Eligibility, parse_join_location
from ..domain.space import (
    WRITER_ROLES,
    RemoteAdminOutcome,
    Space,
    SpacePermissionError,
    SpaceRole,
    cap_remote_role,
    mirrorable_remote_role,
    owner_seat_from_roster,
)
from ..infrastructure.event_bus import EventBus
from ..repositories.space_remote_location_repo import SpaceRemoteLocation
from ..services.local_community import (
    APPROVAL_HONOURED_DAYS,
    LocalAreaBudget,
    file_remote_join_request,
    hosted_local_area,
    pending_join_request_id,
    require_local_eligibility,
)
from ..services.protection_gate import ProtectionGateMixin
from ..services.space_authority_pin import (
    AuthorityCertOutcome,
    apply_authority_cert,
)
from ..services.space_crypto_service import (
    UnsupportedAuthoritySuite,
    UnsupportedKeySuite,
    strip_authority_sig_fields,
    verify_authority_event,
)
from ..services.space_member_guard import banned_from_space, user_id_proven
from ..services.space_service import (
    SUPPORTED_SEED_SUITES,
    admit_join,
    apply_space_content_key_from_metadata,
    seal_join_snapshot,
    signed_roster_event,
)
from ..services.space_writer_households import holds_seat
from .host_equivalence import (
    acts_as_host,
    holds_local_admin_seat,
    member_household_here,
)
from .invite_link_forward import FORWARDED_INVITE_LINK_ACTIONS
from .mesh_member_claim import sender_identity_pk
from .sync.space.scheduler import PERIODIC_INTERVAL_SECONDS

if TYPE_CHECKING:
    from ..repositories.space_cover_repo import AbstractSpaceCoverRepo
    from ..repositories.space_remote_member_repo import (
        AbstractSpaceRemoteMemberRepo,
        SpaceRemoteMember,
    )
    from ..repositories.space_repo import AbstractSpaceRepo
    from ..services.space_writer_cert_service import SpaceWriterCertService
    from .federation_service import FederationService
    from .sync.space.resume import SpaceSyncResumeProvider

log = logging.getLogger(__name__)

#: How far above our own ``roster_sequence`` a roster entry's
#: ``member_version`` may be. Versions are counters (one per roster change);
#: a household that was away for years of changes is still far inside this.
MAX_ROSTER_VERSION_LEAD: int = 2**32

#: How far back a household the host's roster snapshot adds gets our rows
#: (:meth:`PrivateSpaceInviteHandler._push_to_gained`): the §25.6 periodic
#: catch-up tick — anything older reached the host a full tick ago, so the
#: added household's own catch-up from the host carries it.
GAINED_PUSH_WINDOW_S: float = PERIODIC_INTERVAL_SECONDS

#: Households one snapshot pushes our rows to; any more catch up from the
#: host (a repair to a mirror that was far off).
MAX_GAINED_PUSHES: int = 64

#: Longest ``join_request_id`` a host's ``SPACE_REMOTE_MEMBER_REMOVED`` may
#: name (it is ``uuid4().hex`` on the host).
_MAX_JOIN_REQUEST_ID_LEN = 128

#: Upper bound on the entries one ``SPACE_ROSTER_SNAPSHOT`` is allowed to
#: make us verify — a space roster is far smaller; this only caps the work
#: a malformed or hostile snapshot can cause.
_MAX_ROSTER_SNAPSHOT_ENTRIES = 5000

#: Most parts one roster send may have, and the longest ``snapshot_id`` —
#: what the receiver tracks of a send in progress (one per space and host).
_MAX_ROSTER_SNAPSHOT_PARTS = 512
_MAX_SNAPSHOT_ID_LEN = 64

#: Most removals one host snapshot makes a seed holder re-state to the host
#: (``PrivateSpaceInviteHandler._restate_removals``). A removal the host has
#: not seen is one seat, rarely a handful; the cap bounds what one snapshot
#: — each part of a large one — can make us sign and send. The rest go with
#: the next snapshot.
ROSTER_REMOVAL_RESTATE_MAX = 16

#: The same removal (seat and version) is re-stated to the host at most once
#: in this many seconds: a send that is queued for an unreachable host, or
#: one the host refuses, is not repeated on every snapshot.
ROSTER_REMOVAL_RESTATE_INTERVAL_S = 3600

#: Past this many remembered re-statements the expired ones are dropped
#: (and, still over it, the oldest).
_MAX_REMEMBERED_RESTATEMENTS = 512

#: Receive-side caps on pending private invitations holding a join snapshot
#: (migration 0093 stores each one until the user answers): per issuing
#: household, and per (space id, issuing household) — the latter sized for
#: one household's users. Counted per issuer, so one household's flood can
#: never crowd out another household's invitation for the same space id. A
#: re-invite of the same user supersedes the older one, so duplicates hold
#: no slot, and a row pending for 90 days stops counting. Over a cap the new
#: invitation is refused (logged). Snapshot-less invitations count too.
MAX_PENDING_INVITATIONS_PER_ISSUER = 50
MAX_PENDING_INVITATIONS_PER_SPACE_AND_ISSUER = 20

#: Why a roster-gossip authority signature was refused (``None`` = verified).
_SIG_MISSING = "missing"
_SIG_SUITE = "suite"
_SIG_KEY = "key"
_SIG_FORGED = "forged"


def _check_roster_sig(
    event_type: str,
    space_id: str,
    p: dict,
    space_public_key_hex: str,
) -> str | None:
    """Verify one roster-gossip payload's authority signature (sync, CPU).

    Returns ``None`` when it verifies against the space key, else one of
    the ``_SIG_*`` reasons. The signature covers the payload with the two
    signature fields stripped, using the SAME
    :func:`strip_authority_sig_fields` helper the signer used.
    """
    authority_sig = str(p.get("authority_sig") or "")
    authority_sig_suite = str(p.get("authority_sig_suite") or "")
    if not authority_sig or not authority_sig_suite:
        return _SIG_MISSING
    try:
        verified = verify_authority_event(
            event_type=event_type,
            space_id=space_id,
            payload=strip_authority_sig_fields(p),
            authority_sig=authority_sig,
            authority_sig_suite=authority_sig_suite,
            space_public_key=bytes.fromhex(space_public_key_hex),
        )
    except UnsupportedAuthoritySuite:
        return _SIG_SUITE
    except Exception:
        log.debug("_check_roster_sig: fail-soft error ignored", exc_info=True)
        return _SIG_KEY
    return None if verified else _SIG_FORGED


def _log_roster_sig_refusal(
    reason: str,
    event_type: object,
    space_id: str,
    from_instance: str,
    p: dict,
) -> None:
    if reason == _SIG_MISSING:
        log.warning(
            "roster-gossip %s for %s from %s missing authority signature — dropping",
            event_type,
            space_id,
            from_instance,
        )
    elif reason == _SIG_SUITE:
        log.warning(
            "roster-gossip %s for %s: unknown authority_sig_suite %r — dropping",
            event_type,
            space_id,
            str(p.get("authority_sig_suite") or ""),
        )
    elif reason == _SIG_KEY:
        log.warning(
            "roster-gossip %s for %s: malformed space public key — dropping",
            event_type,
            space_id,
        )
    else:
        log.warning(
            "roster-gossip %s for %s from %s: authority signature did not "
            "verify against the space key — dropping",
            event_type,
            space_id,
            from_instance,
        )


#: Most "stopped sharing" stamps a household remembers (see
#: ``PrivateSpaceInviteHandler._location_removed``).
_MAX_LOCATION_REMOVALS: int = 10_000

#: How far ahead of our clock a pin's "here since" may be before it is read
#: as now — a receiver that keeps the newer pin must not be lockable by a
#: far-future stamp.
_LOCATION_FUTURE_SKEW = timedelta(minutes=5)


def _monotonic() -> float:
    return time.monotonic()


def _utc_now_iso() -> str:
    return datetime.now(UTC).isoformat()


def _location_stamp(raw: object) -> str | None:
    """A pin's ``updated_at`` as a UTC ISO 8601 string — what the stored
    row orders on (newer wins). ``None`` when absent or unreadable (the row
    then takes the database's now); a stamp more than
    :data:`_LOCATION_FUTURE_SKEW` ahead of our clock reads as now."""
    if not isinstance(raw, str) or not raw:
        return None
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    now = datetime.now(UTC)
    if parsed > now + _LOCATION_FUTURE_SKEW:
        parsed = now
    return parsed.astimezone(UTC).isoformat()


class PrivateSpaceInviteHandler(ProtectionGateMixin):
    """Inbound dispatcher for the :data:`SPACE_PRIVATE_INVITE*` family."""

    __slots__ = (
        "_approval_service",
        "_bus",
        "_child_protection",
        "_cover_repo",
        "_federation",
        "_icon_repo",
        "_local_area_budget",
        "_location_removed",
        "_member_household_added",
        "_own_instance_id",
        "_pushes",
        "_remote_locations",
        "_remote_members",
        "_removal_restated",
        "_snapshot_parts",
        "_space_crypto",
        "_space_repo",
        "_space_resume",
        "_space_service",
        "_writer_certs",
    )

    def __init__(
        self,
        *,
        bus: EventBus,
        space_repo: AbstractSpaceRepo,
        remote_member_repo: AbstractSpaceRemoteMemberRepo,
        cover_repo: AbstractSpaceCoverRepo | None = None,
        icon_repo=None,
        space_crypto_service=None,
        space_service=None,
        remote_location_repo=None,
        local_area_budget: LocalAreaBudget | None = None,
    ) -> None:
        self._bus = bus
        self._space_repo = space_repo
        #: The local-community daily check budget an accepting person
        #: spends (``None`` → an accept into a local community is refused).
        self._local_area_budget = local_area_budget
        self._remote_members = remote_member_repo
        #: Optional — when wired, the joiner persists the host's
        #: cover bytes from ``space_meta.cover_webp_base64`` (§D1b
        #: #116) so the stub's card renders the real image.
        self._cover_repo = cover_repo
        #: Optional — same for the space icon (avatar) bytes from
        #: ``space_meta.icon_webp_base64`` so the stub shows the real icon
        #: rather than falling back to the emoji.
        self._icon_repo = icon_repo
        #: Optional — when wired, the joiner imports the host's
        #: space content key from ``space_meta.space_content_key``
        #: so subsequent SPACE_POST_CREATED decrypts succeed
        #: (§D1b #117).
        self._space_crypto = space_crypto_service
        #: Optional — when wired, used to dispatch validated
        #: ``SPACE_REMOTE_ADMIN_KICK`` events through the full kick
        #: path (rotation, role-check, broadcast). Tests that don't
        #: exercise admin actions can omit it.
        self._space_service = space_service
        #: A roster send in parts still arriving, per (space, host): its
        #: ``(snapshot_id, parts, roster_version)``, the parts applied and
        #: the host's own live seats (user ids) they named.
        self._snapshot_parts: dict[
            tuple[str, str], tuple[tuple[str, int, int], set[int], set[str]]
        ] = {}
        #: When each removal was last re-stated to its space's host, per
        #: ``(space, household, user, member_version)`` (monotonic seconds),
        #: see :data:`ROSTER_REMOVAL_RESTATE_INTERVAL_S`. In memory: after a
        #: restart a removal is re-stated once more, nothing else.
        self._removal_restated: dict[tuple[str, str, str, int], float] = {}
        #: Optional — multi-admin approval workflow (v_16). Dispatches the
        #: ``propose`` / ``vote`` verbs and the ``SPACE_ADMIN_PROPOSAL_UPDATED``
        #: mirror. Wired post-construction like ``_space_service``.
        self._approval_service = None
        #: Optional — when wired, inbound ``SPACE_LOCATION_UPDATED``
        #: events from member households are persisted here so the
        #: space map endpoint surfaces remote members' pins alongside
        #: local presence.
        self._remote_locations = remote_location_repo
        #: ``(space, household, user)`` → when that person stopped sharing
        #: (the removal's own stamp). A pin from before it — one that took
        #: a slower path — must not put them back on the map. In memory,
        #: bounded: after a restart the deleted row is the guard there is.
        self._location_removed: OrderedDict[tuple[str, str, str], str] = OrderedDict()
        #: This household's instance id — set in :meth:`attach_to`. Lets the
        #: roster merge tell "a space we host" from a mirror (v_44).
        self._own_instance_id = ""
        #: v_49 — stores the writer cert a seed holder delivered to us on a
        #: rekey / roster snapshot. ``None`` → certs are ignored.
        self._writer_certs: SpaceWriterCertService | None = None
        #: Set by :meth:`attach_to` — records a mesh-only accepting
        #: household's version + identity-key claim (migration 0078).
        self._federation: FederationService | None = None
        #: Replays our recent rows to a household a roster snapshot adds
        #: (:meth:`attach_space_resume`). ``None`` → no replay.
        self._space_resume: SpaceSyncResumeProvider | None = None
        #: Pushes under way (:meth:`_push_to_gained`), held so none is
        #: collected mid-flight.
        self._pushes: set[asyncio.Task[None]] = set()
        #: See :meth:`attach_member_household_added`. ``None`` → nothing.
        self._member_household_added: Callable[[str], None] | None = None
        #: §CP.F3 — :meth:`attach_child_protection`; ``None`` → no rule.
        self._child_protection = None

    def attach_space_service(self, space_service) -> None:
        """Wire :class:`SpaceService` post-construction (#114 phase 2).

        :class:`SpaceService` is built downstream of this handler, so
        the kick dispatch path needs an after-the-fact handle. Without
        it the inbound ``SPACE_REMOTE_ADMIN_KICK`` is logged + dropped
        — degrading to a no-op rather than crashing the receiver.
        """
        self._space_service = space_service

    def attach_space_resume(self, space_resume: SpaceSyncResumeProvider) -> None:
        """Wire the §4.4 replay (built after this handler) that brings a
        household the host's roster snapshot adds our recent rows."""
        self._space_resume = space_resume

    def attach_member_household_added(self, added: Callable[[str], None]) -> None:
        """Wire ``added(household)`` (``SpaceSyncScheduler
        .nudge_mesh_announce``): called when a seat gives a household its
        FIRST ``space_instances`` row here — a household new to us, or back
        after it shared no space with us for a while. Only from then can
        that household take our mesh version claim, so the scheduler's
        announcement pass runs now instead of at its next 30-minute sweep.
        Sync and cheap: it only starts that pass."""
        self._member_household_added = added

    def attach_writer_certs(self, writer_certs: SpaceWriterCertService) -> None:
        """Wire the v_49 writer-cert holder (built after this handler)."""
        self._writer_certs = writer_certs

    def attach_approval_service(self, approval_service) -> None:
        """Wire :class:`SpaceApprovalService` post-construction (v_16) so the
        host can dispatch validated ``propose`` / ``vote`` verbs and mirror
        ``SPACE_ADMIN_PROPOSAL_UPDATED`` onto member households."""
        self._approval_service = approval_service

    def attach_to(self, federation_service: FederationService) -> None:
        self._own_instance_id = str(
            getattr(federation_service, "own_instance_id", "") or ""
        )
        self._federation = federation_service
        registry = federation_service._event_registry
        registry.register(
            FederationEventType.SPACE_PRIVATE_INVITE,
            self._on_invite,
        )
        registry.register(
            FederationEventType.SPACE_PRIVATE_INVITE_ACCEPT,
            self._on_accept,
        )
        registry.register(
            FederationEventType.SPACE_PRIVATE_INVITE_DECLINE,
            self._on_decline,
        )
        registry.register(
            FederationEventType.SPACE_REMOTE_MEMBER_REMOVED,
            self._on_member_removed,
        )
        registry.register(
            FederationEventType.SPACE_KEY_EXCHANGE_REKEY,
            self._on_key_exchange_rekey,
        )
        # NOTE — ``SPACE_MEMBER_ROLE_CHANGED`` is deliberately absent.
        # ``EventDispatchRegistry.dispatch`` runs EVERY handler bound to an
        # event type, so the unguarded duplicate this family used to
        # register did not sit behind
        # ``FederationInboundService._on_space_member_role_changed``'s
        # host-authority check — it ran alongside it and applied the role
        # the guarded one had just refused. The guarded handler covers
        # both sides (our own user's ``space_members`` row and the
        # ``space_remote_members`` mirror); this one added nothing.
        registry.register(
            FederationEventType.SPACE_REMOTE_ADMIN_KICK,
            self._on_remote_admin_kick,
        )
        registry.register(
            FederationEventType.SPACE_REMOTE_ADMIN_ACTION,
            self._on_remote_admin_action,
        )
        registry.register(
            FederationEventType.SPACE_ADMIN_PROPOSAL_UPDATED,
            self._on_proposal_mirror,
        )
        registry.register(
            FederationEventType.SPACE_LOCATION_UPDATED,
            self._on_space_location_updated,
        )
        registry.register(
            FederationEventType.SPACE_ADMIN_KEY_SHARE,
            self._on_admin_key_share,
        )
        registry.register(
            FederationEventType.SPACE_MEMBER_JOINED,
            self._on_space_member_joined,
        )
        registry.register(
            FederationEventType.SPACE_MEMBER_LEFT,
            self._on_space_member_left,
        )
        registry.register(
            FederationEventType.SPACE_ROSTER_SNAPSHOT,
            self._on_space_roster_snapshot,
        )
        registry.register(
            FederationEventType.SPACE_SESSION_CLEANUP,
            self._on_space_session_cleanup,
        )

    # ── Receive ─────────────────────────────────────────────────────────

    async def _on_space_session_cleanup(self, event: FederationEvent) -> None:
        """§D2b — the peer dropped its space-scoped seat for us; drop ours.

        Sent when the sender's last shared membership with us ended (kick,
        ban, leave, dissolve). We re-derive the same answer from our own
        rows rather than taking the sender's word: a household that shares
        two spaces with us and leaves one must not be able to tear down
        the seat the other still needs.
        """
        if self._space_service is None:
            log.debug(
                "SPACE_SESSION_CLEANUP from %s: space service not attached",
                event.from_instance,
            )
            return
        dropped = await self._space_service.apply_space_session_cleanup(
            event.from_instance,
        )
        if not dropped:
            log.info(
                "SPACE_SESSION_CLEANUP from %s ignored — we still share a "
                "space with them, or they were never a space-scoped seat",
                event.from_instance,
            )

    async def _on_invite(self, event: FederationEvent) -> None:
        """A peer invited one of our users to its private space.

        Migration 0093 (owner decision 2026-10-10): **an invitation never
        seats anything until the user accepts it.** Receipt stores only the
        invitation row, with the issuer's snapshot (``space_meta``, its
        content key KEK-wrapped for this invitation —
        :func:`seal_join_snapshot`); the accept seats the stub from THAT
        snapshot (:meth:`SpaceService.accept_remote_invite`). So several
        pending invitations for one space id from different households
        coexist, each shown to the user, and none can block or alter
        another's — a stranger's invitation naming the real owner's space
        plants nothing.

        For a space this household already holds the same rules as at
        accept apply now (:func:`admit_join`): only its owner, or our
        trusted inviting admin, may invite into it — the row is a bearer
        ticket :meth:`_on_accept` would honour on the host, so a household
        that could write one for a space it does not host could write
        itself a ticket for OUR space.
        """
        p = event.payload
        # All fields are in the encrypted payload — envelope plaintext
        # is strictly routing metadata. §25.8.21.
        space_id = str(p.get("space_id") or "")
        invite_token = str(p.get("invite_token") or "")
        invitee_user_id = str(p.get("invitee_user_id") or "")
        if not space_id or not invite_token or not invitee_user_id:
            log.debug(
                "SPACE_PRIVATE_INVITE from %s missing required fields",
                event.from_instance,
            )
            return
        inviter_user_id = str(p.get("inviter_user_id") or "")
        if not await self._may_exchange(
            invitee_user_id, inviter_user_id, event.from_instance
        ):
            # §CP.F3 (review C1): an invitation is personal, like a DM — a
            # protected invitee gets none from a household she may not
            # exchange with. Dropped silently, as such a DM is.
            log.debug(
                "SPACE_PRIVATE_INVITE from %s for a protected account it may "
                "not reach — dropped",
                event.from_instance,
            )
            return
        meta = p.get("space_meta")
        snapshot: str | None = None
        if isinstance(meta, dict):
            received_at_ms = int(time.time() * 1000)
            join = await admit_join(
                self._space_repo,
                self._remote_members,
                space_id,
                meta,
                event.from_instance,
                own_instance_id=self._own_instance_id,
                now_ms=received_at_ms,
            )
            if join is None:
                log.warning(
                    "SPACE_PRIVATE_INVITE for %s from %s refused — this "
                    "household holds that space under another owner (or the "
                    "sender is neither its owner nor our trusted inviting "
                    "admin); dropping",
                    space_id,
                    event.from_instance,
                )
                return
            try:
                snapshot = seal_join_snapshot(
                    meta,
                    space_id=space_id,
                    invite_token=invite_token,
                    host_identity_pk=p.get("host_identity_pk"),
                    space_crypto_service=self._space_crypto,
                    received_at_ms=received_at_ms,
                    owner_instance_id=join.owner_instance_id,
                )
            except UnsupportedKeySuite as exc:
                log.warning(
                    "SPACE_PRIVATE_INVITE for %s from %s refused — %s",
                    space_id,
                    event.from_instance,
                    exc,
                )
                return
        else:
            known = await self._space_repo.get(space_id)
            if known is not None and known.owner_instance_id != event.from_instance:
                log.warning(
                    "SPACE_PRIVATE_INVITE for %s from %s — only the space's "
                    "host (%s) may invite into it; dropping",
                    space_id,
                    event.from_instance,
                    known.owner_instance_id,
                )
                return
        issuer = event.from_instance
        # A re-invite of the same user supersedes the older invitation (its
        # slot is freed before the caps are counted).
        await self._space_repo.supersede_pending_remote_invitations(
            space_id, issuer, invitee_user_id
        )
        if (
            await self._space_repo.count_pending_remote_invitations(issuer)
            >= MAX_PENDING_INVITATIONS_PER_ISSUER
            or await self._space_repo.count_pending_remote_invitations(
                issuer, space_id=space_id
            )
            >= MAX_PENDING_INVITATIONS_PER_SPACE_AND_ISSUER
        ):
            log.warning(
                "SPACE_PRIVATE_INVITE for %s from %s refused — too many "
                "pending invitations from that household",
                space_id,
                issuer,
            )
            return
        display_hint = p.get("space_display_hint")
        await self._space_repo.save_remote_invitation(
            space_id=space_id,
            invited_by=inviter_user_id,
            remote_instance_id=event.from_instance,
            remote_user_id=invitee_user_id,
            invite_token=invite_token,
            space_display_hint=(str(display_hint) if display_hint else None),
            join_snapshot=snapshot,
        )
        await self._bus.publish(
            RemoteSpaceInviteReceived(
                space_id=space_id,
                inviter_user_id=inviter_user_id,
                invitee_user_id=invitee_user_id,
                inviter_instance_id=issuer,
                space_name=str(display_hint) if display_hint else None,
            )
        )

    def _accept_matches_invitation(
        self,
        event: FederationEvent,
        *,
        invite: dict,
        invitee_user_id: str,
    ) -> bool:
        """Is this envelope the answer to THIS invitation?

        Shared by accept and decline: a token is not a capability, so the
        household and user that answer must be the ones the invitation
        was addressed to, and the invitation must still be open. Every
        refusal logs at WARNING — a legitimate invitee never hits one.
        """
        space_id = invite.get("space_id")
        if invite.get("remote_instance_id") != event.from_instance:
            log.warning(
                "%s for %s: token was issued to %s, not to %s — dropping",
                event.event_type,
                space_id,
                invite.get("remote_instance_id"),
                event.from_instance,
            )
            return False
        if invitee_user_id != str(invite.get("remote_user_id") or ""):
            log.warning(
                "%s for %s from %s: answers for %r, invitation names %r — dropping",
                event.event_type,
                space_id,
                event.from_instance,
                invitee_user_id,
                invite.get("remote_user_id"),
            )
            return False
        status = str(invite.get("status") or "pending")
        if status != "pending":
            log.warning(
                "%s for %s from %s: invitation is already %r — dropping",
                event.event_type,
                space_id,
                event.from_instance,
                status,
            )
            return False
        # ``expires_at`` is deliberately NOT enforced here. The column is
        # a 15-minute TTL inherited from the invite TOKEN, while
        # ``list_pending_remote_invites_for`` surfaces a pending invite to
        # the invitee with no expiry filter at all — so every real invite
        # outlives it, and refusing on it would silently drop the
        # legitimate accept of an invitation the UI is still offering.
        # The bindings above are the ones that matter: the right
        # household, the right user, and one seat per invitation.
        return True

    async def _on_accept(self, event: FederationEvent) -> None:
        """Our peer accepted the invite we sent — seat them as a
        :class:`SpaceRemoteMember`.

        Every field of the invitation is bound to the envelope here.
        :meth:`AbstractSpaceRepo.get_invitation_by_token` matches on the
        token ALONE, so on its own it is a bearer credential: whoever
        presents it gets the seat, for whichever user they name, as often
        as they like. Three bindings turn it back into a one-shot
        invitation addressed to one household — the signed
        ``from_instance`` is the household we invited, the accepted
        ``invitee_user_id`` is the user we invited, and the invitation is
        still ``pending``.

        The fourth guard is about the seat rather than the ticket:
        :meth:`AbstractSpaceRemoteMemberRepo.add` upserts with
        ``role=excluded.role``, so an accept landing on an existing seat
        REWRITES its role. A household holding a live read-only
        ``subscriber`` seat must not climb out of it through this door —
        promotion is the host's decision and rides
        ``SPACE_MEMBER_ROLE_CHANGED``. The role is passed explicitly for
        the same reason: so a future change to ``add``'s default cannot
        quietly promote through here.

        First of all (P5 person-ID anchor) the accept must prove its
        ``invitee_user_id``: ``derive_user_id(the sender's pinned key — or a
        mesh-only sender's routed claim —, invitee_anchor)`` must be it
        (:func:`~socialhome.services.space_member_guard.user_id_proven`).
        Checked before the invitation or any seat is read, and dropped the
        same silent way as every other refusal here.
        """
        p = event.payload
        token = str(p.get("invite_token") or "")
        if not token:
            return
        invitee_user_id = str(p.get("invitee_user_id") or "")
        if not user_id_proven(
            await sender_identity_pk(self._federation, event),
            p.get("invitee_anchor"),
            invitee_user_id,
        ):
            log.warning(
                "SPACE_PRIVATE_INVITE_ACCEPT from %s: user id %s is not proven "
                "by the household's identity key — dropping",
                event.from_instance,
                invitee_user_id,
            )
            return
        invite = await self._space_repo.get_invitation_by_token(token)
        if invite is None:
            log.debug(
                "SPACE_PRIVATE_INVITE_ACCEPT: unknown token from %s",
                event.from_instance,
            )
            return
        if not self._accept_matches_invitation(
            event,
            invite=invite,
            invitee_user_id=invitee_user_id,
        ):
            return
        if await banned_from_space(
            self._space_repo,
            invite["space_id"],
            user_id=invitee_user_id,
            instance_id=event.from_instance,
        ):
            # P7b — an invitation sent before its person (or household) was
            # banned is not a way back in.
            log.info(
                "SPACE_PRIVATE_INVITE_ACCEPT for %s from %s: banned — dropping",
                invite["space_id"],
                event.from_instance,
            )
            return
        live_seat = await self._remote_members.get(
            invite["space_id"],
            event.from_instance,
            invitee_user_id,
        )
        if live_seat is not None and live_seat.role != SpaceRole.MEMBER.value:
            log.warning(
                "SPACE_PRIVATE_INVITE_ACCEPT for %s from %s: %s already holds "
                "a live %r seat — refusing to re-seat them as a member",
                invite["space_id"],
                event.from_instance,
                invitee_user_id,
                live_seat.role,
            )
            return
        if not await self._local_area_admits(invite, event, invitee_user_id):
            return
        invitee_pk = p.get("invitee_public_key")
        invitee_display = p.get("invitee_display_name")
        await self._remote_members.add(
            space_id=invite["space_id"],
            instance_id=event.from_instance,
            user_id=invitee_user_id,
            user_pk=str(invitee_pk) if invitee_pk else None,
            display_name=str(invitee_display) if invitee_display else None,
            role=SpaceRole.MEMBER.value,
        )
        await self._bus.publish(
            SpaceRemoteSeatLive(
                space_id=invite["space_id"],
                instance_id=event.from_instance,
                user_id=invitee_user_id,
            )
        )
        # Register the accepting peer as a space *instance* member too —
        # ``broadcast_to_space_members`` queries ``space_instances``, so
        # without this row the peer's household never receives the
        # space's federation events (calendar events, posts, etc.).
        # The accepting host is the source-of-truth for membership, so
        # add the row on their side; the inviter learns about new peer
        # households via the existing ``SpaceMemberJoined`` channel.
        await self._space_repo.add_space_instance(
            invite["space_id"],
            event.from_instance,
        )
        # A household that reached us over the mesh (no ``remote_instances``
        # row) carries its version + identity-key claim in the accept.
        # Recorded now that its ``space_instances`` row exists, and before
        # the seat's roster snapshot below, so that snapshot already carries
        # its writer cert / key / channel grant. The method owns every check
        # (routed + origin-authenticated, no row, key derives to the sender).
        if self._federation is not None:
            await self._federation.record_mesh_member_claim(event, notify=False)
        await self._space_repo.update_invitation_status(
            invite["id"],
            "accepted",
        )
        # v_23 — peer-replicate the new seat to every member household so
        # their rosters converge (not just the host's). Delegated to
        # SpaceService (the seed-holder) when wired; skipped gracefully on a
        # stack that didn't attach it.
        if self._space_service is not None:
            await self._space_service.broadcast_remote_member_joined(
                invite["space_id"],
                instance_id=event.from_instance,
                user_id=invitee_user_id,
                user_pk=str(invitee_pk) if invitee_pk else None,
                display_name=str(invitee_display) if invitee_display else None,
            )
        await self._bus.publish(
            RemoteSpaceInviteAccepted(
                space_id=invite["space_id"],
                instance_id=event.from_instance,
                invitee_user_id=invitee_user_id,
                inviter_user_id=str(invite["invited_by"] or ""),
                invitee_display_name=(
                    str(invitee_display) if invitee_display else None
                ),
            )
        )

    async def _local_area_admits(
        self,
        invite: dict,
        event: FederationEvent,
        invitee_user_id: str,
    ) -> bool:
        """A local community we host decides the accept on the ~1 km home
        it carries (``join_location``, sent with the person's consent, sealed
        to us; never stored). Clearly inside → seat. Refused (no location,
        outside, too many tries today) → the invitation is declined and the
        household is told it is not in the space
        (``SPACE_REMOTE_MEMBER_REMOVED``), so its accepted stub goes away.
        Near the edge → a join request for the admins instead, and the same
        REMOVED names it (``join_request_id``) so the household keeps its
        side of the request and the admins' answer finds the person. An
        admin's earlier approval of this person is the decision."""
        space = await self._space_repo.get(invite["space_id"])
        if space is None or hosted_local_area(space, self._own_instance_id) is None:
            # No area here to gate on: the accept goes on as it always did.
            return True
        if await self._space_repo.has_approved_join_request(
            space.id,
            invitee_user_id,
            remote_applicant_instance_id=event.from_instance,
            within_days=APPROVAL_HONOURED_DAYS,
        ):
            return True
        join_request_id = await pending_join_request_id(
            self._space_repo,
            space.id,
            invitee_user_id,
            household_instance_id=event.from_instance,
        )
        if join_request_id is None:
            try:
                verdict = await require_local_eligibility(
                    space,
                    household_instance_id=event.from_instance,
                    own_instance_id=self._own_instance_id,
                    join_point=parse_join_location(event.payload.get("join_location")),
                    budget=self._local_area_budget,
                    seeker_user_id=invitee_user_id,
                )
            except (SpacePermissionError, RuntimeError) as exc:
                log.warning(
                    "SPACE_PRIVATE_INVITE_ACCEPT for %s from %s refused: %s",
                    invite["space_id"],
                    event.from_instance,
                    getattr(exc, "code", "not eligible"),
                )
                verdict = None
            else:
                if verdict is not Eligibility.EDGE:
                    return True
                pk = event.payload.get("invitee_public_key")
                join_request_id = await file_remote_join_request(
                    self._space_repo,
                    self._bus,
                    space_id=space.id,
                    household_instance_id=event.from_instance,
                    user_id=invitee_user_id,
                    area_verdict=verdict,
                    applicant_pk=str(pk) if pk else None,
                )
        await self._space_repo.update_invitation_status(invite["id"], "declined")
        if self._federation is not None:
            payload: dict[str, str] = {
                "space_id": invite["space_id"],
                "user_id": invitee_user_id,
            }
            if join_request_id is not None:
                payload["join_request_id"] = join_request_id
            await self._federation.send_with_mesh_fallback(
                to_instance_id=event.from_instance,
                event_type=FederationEventType.SPACE_REMOTE_MEMBER_REMOVED,
                payload=payload,
            )
        return False

    async def _on_decline(self, event: FederationEvent) -> None:
        """The invitee turned the invitation down.

        Bound to the envelope exactly like :meth:`_on_accept`: a token is
        not a capability, so a third party that learns one must not be
        able to cancel somebody else's pending invitation.
        """
        p = event.payload
        token = str(p.get("invite_token") or "")
        if not token:
            return
        invite = await self._space_repo.get_invitation_by_token(token)
        if invite is None:
            return
        invitee_user_id = str(p.get("invitee_user_id") or "")
        if not self._accept_matches_invitation(
            event,
            invite=invite,
            invitee_user_id=invitee_user_id,
        ):
            return
        await self._space_repo.update_invitation_status(
            invite["id"],
            "declined",
        )
        await self._bus.publish(
            RemoteSpaceInviteDeclined(
                space_id=invite["space_id"],
                instance_id=event.from_instance,
                invitee_user_id=invitee_user_id,
                inviter_user_id=str(invite["invited_by"] or ""),
            )
        )

    async def _on_member_removed(self, event: FederationEvent) -> None:
        """The host removed us (or one of our users) from a private
        space. Cleans up both possible local representations: the
        host-side ``space_remote_members`` row (no-op on the kicked
        user's own instance) AND the local stub ``spaces`` row + the
        kicked user's ``space_members`` row (no-op on the host's
        instance). One handler does both because the same event lands
        on both sides; each side recognises only its own data."""
        p = event.payload
        space_id = str(p.get("space_id") or "")
        user_id = str(p.get("user_id") or "")
        if not space_id or not user_id:
            return
        prior = await self._remote_members.get(space_id, event.from_instance, user_id)
        await self._remote_members.remove(
            space_id,
            event.from_instance,
            user_id,
        )
        hosted = await self._space_repo.get(space_id)
        if (
            prior is not None
            and prior.role == SpaceRole.ADMIN
            and hosted is not None
            and self._own_instance_id
            and hosted.owner_instance_id == self._own_instance_id
        ):
            # v_44 — a household dropped its own ADMIN seat on the space we
            # host. That ends an admin seat like any demotion or kick: it may
            # still hold the signing seed, so the key must rotate.
            await self._bus.publish(
                SpaceAdminAuthorityRevoked(
                    space_id=space_id, instance_id=event.from_instance
                )
            )
        # Drop any stored location pin too — without this, the kicked
        # member's last pin stays on the map until next reload OR a
        # future SPACE_LOCATION_UPDATED arrives (which the kick should
        # have already prevented at the sender side).
        if self._remote_locations is not None:
            await self._remote_locations.delete_for_member(
                space_id,
                event.from_instance,
                user_id,
            )
        # §D1b — clean up the joiner-side stub. If we have a local
        # ``space_members`` row for the kicked user, drop it. If the
        # stub's only member was that user, mark the stub dissolved
        # so the space stops appearing in surfaces that join on
        # ``space_members`` AND filter on ``dissolved=0`` (which is
        # every list-for-user query in the repo). Mark-dissolved
        # mirrors what happens to locally-owned spaces when their
        # last member leaves — the row stays as audit trail; the UI
        # treats it as gone.
        #
        # SECURITY — scoped to the SENDER's own space. The
        # ``space_remote_members`` half above is keyed on
        # ``event.from_instance`` and so was always self-scoped; this half
        # deletes by ``(space_id, user_id)`` alone, which let any peer
        # remove any of OUR users from a space WE host (or from another
        # household's space we merely mirror). Only the household that
        # hosts the space can say who is in it.
        local_space = await self._space_repo.get(space_id)
        # The host — or the delegated admin household that invited us,
        # while delegation is on (``host_equivalence``).
        if not await acts_as_host(
            self._space_repo, self._remote_members, local_space, event.from_instance
        ):
            log.debug(
                "SPACE_REMOTE_MEMBER_REMOVED for %s from %s — not the host of "
                "this space; the sender's own seat was dropped, local members "
                "left alone",
                space_id,
                event.from_instance,
            )
        else:
            was_member = (
                await self._space_repo.get_member(space_id, user_id) is not None
            )
            await self._space_repo.delete_member(space_id, user_id)
            # Only our own people: ``space_members`` also mirrors the host's
            # (the §25.6 ``members`` resource), who never leave with ours.
            remaining = await self._space_repo.list_local_member_user_ids(space_id)
            if not remaining:
                await self._space_repo.mark_dissolved(space_id)
                if self._space_service is not None:
                    # We are no member household of it any more: every row
                    # of the space goes — otherwise later fan-outs and the
                    # sync sweep still target its households, and (§D2b) the
                    # seats we hold for them never look orphaned. The stub
                    # ended (dissolved above), so the host's seat goes too,
                    # without a CLEANUP: the host initiated this and has
                    # already dropped its own row.
                    await self._space_service.release_unjoined_space(space_id)
            # A local community's host turned our accept into a join request
            # for its admins (the home near the edge of its area): keep our
            # side of it, like an "Ask to join", so their answer
            # (``SPACE_JOIN_REQUEST_APPROVED``) finds the person.
            review_id = p.get("join_request_id")
            if (
                isinstance(review_id, str)
                and 0 < len(review_id) <= _MAX_JOIN_REQUEST_ID_LEN
                and was_member
            ):
                await self._space_repo.save_join_request(
                    space_id,
                    user_id,
                    ttl_days=7,
                    remote_applicant_instance_id=event.from_instance,
                    request_id=review_id,
                )
        await self._bus.publish(
            RemoteSpaceMemberRemoved(
                space_id=space_id,
                instance_id=event.from_instance,
                user_id=user_id,
            )
        )

    async def _on_location_removed(self, event, space_id: str, user_id: str) -> None:
        """``mode: "off"``: the person stopped sharing their location in
        this space — take their pin off our map. Only from the household
        that holds their seat (any role: stopping is always theirs to do)."""
        assert self._remote_locations is not None
        seat = await self._remote_members.get(space_id, event.from_instance, user_id)
        if seat is None:
            return
        stamp = _location_stamp(event.payload.get("updated_at")) or _utc_now_iso()
        key = (space_id, event.from_instance, user_id)
        self._location_removed[key] = stamp
        self._location_removed.move_to_end(key)
        while len(self._location_removed) > _MAX_LOCATION_REMOVALS:
            self._location_removed.popitem(last=False)
        try:
            await self._remote_locations.delete_for_member(
                space_id, event.from_instance, user_id
            )
        except Exception:
            log.exception(
                "SPACE_LOCATION_UPDATED: removing %s@%s's pin in %s failed",
                user_id,
                event.from_instance,
                space_id,
            )
            return
        log.info(
            "SPACE_LOCATION_UPDATED: %s@%s stopped sharing in %s — pin removed",
            user_id,
            event.from_instance,
            space_id,
        )
        # Open Map tabs drop the pin now, not on their 30 s poll.
        await self._bus.publish(
            RemoteSpaceLocationRemoved(
                space_id=space_id, instance_id=event.from_instance, user_id=user_id
            )
        )

    async def _on_space_location_updated(
        self,
        event: FederationEvent,
    ) -> None:
        """Remote member's pin for the space map.

        The remote household's :class:`SpaceLocationOutbound` already
        applied the privacy-tier (gps vs zone_only) on the sender
        side; we just persist what we're told. The
        :class:`SpacePresenceView` route merges this with local
        presence so the map renders both. Without this handler the
        envelope arrived, the dispatch registry had no handler, and
        the pin silently dropped — Pascal's symptom of "space map
        only says 1 user, that's me".

        ``space_id`` must reference an existing space row (FK on
        :data:`space_remote_member_locations`); we skip silently if
        the space is unknown locally (a remote household racing the
        invite cleanup).
        """
        if self._remote_locations is None:
            log.debug(
                "SPACE_LOCATION_UPDATED: no remote_location_repo wired",
            )
            return
        p = event.payload
        # Routing field FIRST, and a present-but-different payload copy is
        # a refusal. The §24.11 writer gate resolves ``event.space_id or
        # payload["space_id"]``; this handler resolved the inverse, so an
        # envelope routed for space A carrying a payload for space B was
        # judged against the space the sender may write and landed its row
        # in the space it may not.
        routing_space_id = str(getattr(event, "space_id", "") or "")
        payload_space_id = str(p.get("space_id") or "")
        if (
            routing_space_id
            and payload_space_id
            and routing_space_id != payload_space_id
        ):
            log.warning(
                "SPACE_LOCATION_UPDATED from %s: routing space %s does not "
                "match payload space %s — dropping",
                event.from_instance,
                routing_space_id,
                payload_space_id,
            )
            return
        space_id = routing_space_id or payload_space_id
        user_id = str(p.get("user_id") or "")
        mode = str(p.get("mode") or "")
        if mode == "off" and space_id and user_id:
            await self._on_location_removed(event, space_id, user_id)
            return
        if not space_id or not user_id or mode not in ("gps", "zone_only"):
            log.debug(
                "SPACE_LOCATION_UPDATED from %s missing required fields",
                event.from_instance,
            )
            return
        # Only persist if the sender is in fact a WRITING remote member of
        # this space — drop spoofed events from non-members, and from a
        # read-only Follower household, whose seat is a live row like any
        # other and so passed a bare presence check.
        match = await self._remote_members.get(
            space_id,
            event.from_instance,
            user_id,
        )
        if match is None or match.role not in WRITER_ROLES:
            log.debug(
                "SPACE_LOCATION_UPDATED: %s@%s holds no writing seat in %s",
                user_id,
                event.from_instance,
                space_id,
            )
            return
        if not await holds_seat(self._space_repo, space_id):
            # Nobody here holds a seat (a follower's counts, P10): the
            # space's whereabouts are not ours to keep, whoever sent them.
            log.info(
                "SPACE_LOCATION_UPDATED from %s for %s dropped: this "
                "household holds no seat there",
                event.from_instance,
                space_id,
            )
            return
        # GPS rule (§25): 4 decimals before storage, whatever precision
        # the peer sent. A zone_only pin carries no coordinates at all,
        # even if the sender put some in.
        lat: float | None
        lon: float | None
        accuracy_m: float | None
        zone_id: str | None
        zone_name: str | None
        if mode == "gps":
            try:
                lat = round(float(p["lat"]), 4)
                lon = round(float(p["lon"]), 4)
                acc_raw = p.get("accuracy_m")
                accuracy_m = float(acc_raw) if acc_raw is not None else None
            except KeyError, TypeError, ValueError:
                log.debug(
                    "SPACE_LOCATION_UPDATED from %s: unusable coordinates",
                    event.from_instance,
                )
                return
            zone_id = zone_name = None
        else:
            lat = lon = accuracy_m = None
            zone_id = str(p["zone_id"]) if p.get("zone_id") else None
            zone_name = str(p["zone_name"]) if p.get("zone_name") else None
        updated_at = _location_stamp(p.get("updated_at"))
        removed = self._location_removed.get((space_id, event.from_instance, user_id))
        if removed is not None and updated_at is not None and updated_at < removed:
            log.info(
                "SPACE_LOCATION_UPDATED for %s@%s in %s is from before they "
                "stopped sharing — dropped",
                user_id,
                event.from_instance,
                space_id,
            )
            return
        try:
            await self._remote_locations.upsert(
                SpaceRemoteLocation(
                    space_id=space_id,
                    instance_id=event.from_instance,
                    user_id=user_id,
                    mode=mode,
                    latitude=lat,
                    longitude=lon,
                    accuracy_m=accuracy_m,
                    zone_id=zone_id,
                    zone_name=zone_name,
                    updated_at=updated_at,
                )
            )
        except Exception:
            log.exception(
                "SPACE_LOCATION_UPDATED: upsert failed for %s@%s in %s",
                user_id,
                event.from_instance,
                space_id,
            )
            return
        # Live pin: SpaceLocationOutbound turns this into the local
        # ``space_location_updated`` frame (never re-federated).
        await self._bus.publish(
            RemoteSpaceLocationUpdated(
                space_id=space_id,
                instance_id=event.from_instance,
                user_id=user_id,
                mode=mode,
                latitude=lat,
                longitude=lon,
                accuracy_m=accuracy_m,
                zone_id=zone_id,
                zone_name=zone_name,
                updated_at=updated_at,
            )
        )

    async def _on_remote_admin_kick(self, event: FederationEvent) -> None:
        """Cross-household admin kick command (#114 phase 2).

        Receiver is the host of the space; sender is the household
        of a remote admin who wants someone removed. The handler
        delegates to :meth:`SpaceService.apply_remote_admin_kick`
        which validates the actor's role from
        ``space_remote_members.role`` before dispatching the actual
        kick. The §24.11 pipeline has already verified the
        envelope's signature; the role-check is the second gate.
        """
        if self._space_service is None:
            log.warning(
                "SPACE_REMOTE_ADMIN_KICK: no space_service wired — dropping",
            )
            return
        p = event.payload
        space_id = str(p.get("space_id") or "") or (event.space_id or "")
        actor_user_id = str(p.get("actor_user_id") or "")
        # SECURITY: bind the actor's household to the *signed* envelope —
        # never trust a payload-supplied actor_instance_id. ``from_instance``
        # is cryptographically bound to the signer (inbound_validator); a
        # payload claim is authored by that signer, so honouring it would
        # let a confirmed peer forge an action attributed to another
        # household's admin (the role lookup would match the impersonated
        # admin's row). An admin's action MUST originate from the admin's
        # own household.
        actor_instance_id = event.from_instance
        target_user_id = str(p.get("target_user_id") or "")
        if not space_id or not actor_user_id or not target_user_id:
            log.debug(
                "SPACE_REMOTE_ADMIN_KICK from %s missing required fields",
                event.from_instance,
            )
            return
        await self._space_service.apply_remote_admin_kick(
            space_id,
            actor_instance_id=actor_instance_id,
            actor_user_id=actor_user_id,
            target_user_id=target_user_id,
        )

    async def _on_remote_admin_action(self, event: FederationEvent) -> None:
        """Generic cross-household admin action (v_15+).

        Receiver is the host of the space; sender is the household of a
        remote admin who wants to run an admin-level mutation (config
        edit, ban / unban, archive / unarchive) — or, for the ``propose`` /
        ``vote`` verbs (v_16), a quorum-gated critical action. The §24.11
        pipeline has already verified the envelope signature; the role
        re-check happens inside the target service. Generalises
        :meth:`_on_remote_admin_kick`.
        """
        p = event.payload
        space_id = str(p.get("space_id") or "") or (event.space_id or "")
        actor_user_id = str(p.get("actor_user_id") or "")
        # SECURITY: bind the actor's household to the *signed* envelope —
        # never trust a payload-supplied actor_instance_id (see
        # ``_on_remote_admin_kick``). Honouring it would let a confirmed
        # peer impersonate another household's admin.
        actor_instance_id = event.from_instance
        action = str(p.get("action") or "")
        raw_params = p.get("params")
        params = raw_params if isinstance(raw_params, dict) else {}
        if not space_id or not actor_user_id or not action:
            log.debug(
                "SPACE_REMOTE_ADMIN_ACTION from %s missing required fields",
                event.from_instance,
            )
            return
        if action in FORWARDED_INVITE_LINK_ACTIONS:
            # v_52 — answered by ``InviteLinkForwardCoordinator``, bound to
            # this same event type: never held for owner approval.
            return
        # Quorum-approval verbs route to the approval service; everything
        # else is a direct admin mutation on SpaceService.
        if action in ("propose", "vote"):
            if self._approval_service is None:
                log.warning(
                    "SPACE_REMOTE_ADMIN_ACTION %s: no approval_service — dropping",
                    action,
                )
                return
            if action == "propose":
                await self._approval_service.apply_remote_propose(
                    space_id,
                    proposer_instance=actor_instance_id,
                    proposer_user=actor_user_id,
                    action=str(params.get("action") or ""),
                    params=params.get("params")
                    if isinstance(params.get("params"), dict)
                    else {},
                )
            else:
                await self._approval_service.apply_remote_vote(
                    space_id,
                    voter_instance=actor_instance_id,
                    voter_user=actor_user_id,
                    proposal_id=str(params.get("proposal_id") or ""),
                    approve=str(params.get("vote") or "") == "approve",
                )
            return
        if self._space_service is None:
            log.warning(
                "SPACE_REMOTE_ADMIN_ACTION: no space_service wired — dropping",
            )
            return
        outcome = await self._space_service.apply_remote_admin_action(
            space_id,
            actor_instance_id=actor_instance_id,
            actor_user_id=actor_user_id,
            action=action,
            params=params,
        )
        if outcome is RemoteAdminOutcome.NEEDS_OWNER_APPROVAL:
            # delegation OFF: the host doesn't auto-execute — record a pending
            # owner-approval (the owner approves via the normal proposal/vote
            # flow, then the host executes it as owner). actor_instance_id is
            # the signed envelope's from_instance (already bound to the
            # verified signer above), so the enqueue inherits that authority.
            if self._approval_service is None:
                log.warning(
                    "SPACE_REMOTE_ADMIN_ACTION needs owner approval but no "
                    "approval_service wired — dropping",
                )
                return
            await self._approval_service.enqueue_owner_approval(
                space_id,
                actor_instance=actor_instance_id,
                actor_user=actor_user_id,
                fwd_action=action,
                fwd_params=params,
            )

    async def _on_proposal_mirror(self, event: FederationEvent) -> None:
        """Member-household side of ``SPACE_ADMIN_PROPOSAL_UPDATED`` (v_16).

        The host broadcasts the current proposal view; we mirror it so
        local admins can render the pending dissolve / publication-tier
        change and vote. Host-authoritative: we only accept a mirror for a
        space whose owner is the signer.
        """
        if self._approval_service is None:
            return
        space_id = str(event.payload.get("space_id") or "") or (event.space_id or "")
        view = event.payload.get("view")
        if not space_id or not isinstance(view, dict):
            return
        space = await self._space_repo.get(space_id)
        if not await acts_as_host(
            self._space_repo, self._remote_members, space, event.from_instance
        ):
            return  # only the host (or our trusted inviter) mirrors proposals
        if not await holds_seat(self._space_repo, space_id):
            return  # nobody seated here (a follower counts, P10): keep none
        await self._approval_service.apply_mirror_update(space_id, view)

    async def _on_key_exchange_rekey(self, event: FederationEvent) -> None:
        """Forward-secrecy rekey from the host or a delegated admin (#121).

        Triggered every time a member is removed (local kick, ban, or §D1b
        cross-household kick) — the rotator mints a fresh epoch + ships the
        new AES-256 content key to every remaining member household. We
        persist via :func:`apply_space_content_key_from_metadata`, which
        re-wraps the bytes under our own KEK so the new ``space_keys`` row
        matches the at-rest invariant.

        SECURITY — fail-closed (mirrors the Phase-4a ``SPACE_CONFIG_CHANGED``
        authority gate). A rekey PINS the current epoch onto whatever key it
        carries (Phase-4b smallest-``rotated_by`` wins). Importing one from
        ANY confirmed peer would let a routing relay or a removed-but-meshed
        ex-member force every member household onto an attacker-chosen key
        (a persistent content-key hijack + DoS). So before importing we
        AUTHENTICATE the rotator two ways — exactly like config:

          (a) Owner back-compat — the §24.11-authenticated ``from_instance``
              is the space's ``owner_instance_id``. The host pushing its own
              rekey; unsigned accepted (pre-authority owners).
          (b) Authority-signed — the inner ``space_content_key`` meta carries
              an ``authority_sig`` produced with the space's Ed25519 seed
              (held by the owner AND delegated admins). The trust root is the
              SIGNATURE verified against ``spaces.identity_public_key``, NOT
              ``from_instance``, so a delegated admin can rotate while the
              owner is offline and any member (incl. the offline owner on
              reconnect) accepts it regardless of relay.

        A present-but-invalid / unknown-suite / wrong-key signature DROPS
        (never falls through to the owner gate). A non-owner rekey with NO
        signature DROPS. A non-owner authority-signed rekey with a blank
        ``rotated_by`` DROPS (a legit rotator always stamps its real id; this
        keeps the smallest-wins tiebreak comparing only authenticated
        non-empty ids — defence-in-depth against a ``rotated_by=""`` pin).

        Idempotent. A repeated REKEY for the same epoch upserts.

        NOTE: this gate is scoped to the REKEY path only. The §D1b INITIAL
        key handoff (``SPACE_PRIVATE_INVITE`` snapshot →
        :func:`apply_space_content_key_from_metadata`) is authenticated by
        the invite envelope/flow and is unaffected — the gate lives here at
        the rekey call site, not inside the shared import helper.
        """
        space_id = str(event.payload.get("space_id") or "") or (event.space_id or "")
        if not space_id:
            return
        meta = event.payload.get("space_content_key")
        if not isinstance(meta, dict):
            return
        space = await self._space_repo.get(space_id)
        if space is None:
            # No local row → no public key to verify against and no owner to
            # back-compat against. Drop (the import would be a no-op anyway).
            log.warning(
                "SPACE_KEY_EXCHANGE_REKEY for unknown space %s from %s — dropping",
                space_id,
                event.from_instance,
            )
            return
        # ── Authorization (mirrors Phase-4a config gate) ─────────────────────
        is_owner = space.owner_instance_id == event.from_instance
        authority_sig = str(meta.get("authority_sig") or "")
        authority_sig_suite = str(meta.get("authority_sig_suite") or "")
        authority_verified = False
        if authority_sig or authority_sig_suite:
            if not (authority_sig and authority_sig_suite):
                log.warning(
                    "SPACE_KEY_EXCHANGE_REKEY for %s from %s: partial "
                    "authority signature — dropping",
                    space_id,
                    event.from_instance,
                )
                return
            try:
                authority_verified = verify_authority_event(
                    event_type="space_key_exchange_rekey",
                    space_id=space_id,
                    payload=strip_authority_sig_fields(meta),
                    authority_sig=authority_sig,
                    authority_sig_suite=authority_sig_suite,
                    space_public_key=bytes.fromhex(space.identity_public_key),
                )
            except UnsupportedAuthoritySuite:
                log.warning(
                    "SPACE_KEY_EXCHANGE_REKEY for %s: unknown "
                    "authority_sig_suite %r — dropping",
                    space_id,
                    authority_sig_suite,
                )
                return
            except Exception:
                log.warning(
                    "SPACE_KEY_EXCHANGE_REKEY for %s: malformed space public "
                    "key / signature — dropping",
                    space_id,
                    exc_info=True,
                )
                return
            if not authority_verified:
                log.warning(
                    "SPACE_KEY_EXCHANGE_REKEY for %s from %s: authority "
                    "signature did not verify against the space key — dropping",
                    space_id,
                    event.from_instance,
                )
                return
        if not (is_owner or authority_verified):
            # Non-owner, no valid signature → not authorised.
            log.warning(
                "SPACE_KEY_EXCHANGE_REKEY for %s from %s: non-owner rekey "
                "with no authority signature — dropping",
                space_id,
                event.from_instance,
            )
            return
        # Defence-in-depth on the smallest-wins tiebreak: an authority-signed
        # (non-owner) rekey MUST stamp a non-empty minter id. A blank
        # ``rotated_by`` on the authenticated path is a degenerate pin attempt
        # — drop it. NULL/absent is tolerated ONLY on the owner back-compat
        # path (older owners ship no minter).
        rotated_by = meta.get("rotated_by")
        if authority_verified and (
            not isinstance(rotated_by, str) or not rotated_by.strip()
        ):
            log.warning(
                "SPACE_KEY_EXCHANGE_REKEY for %s from %s: authority-signed "
                "rekey with blank rotated_by — dropping",
                space_id,
                event.from_instance,
            )
            return
        await apply_space_content_key_from_metadata(
            space_id,
            meta=event.payload,
            space_crypto_service=self._space_crypto,
            verified_pin=(
                (space.authority_key_epoch, space.identity_public_key)
                if authority_verified
                else None
            ),
        )
        # v_49 — the rotator's per-peer copy carries our writer cert for the
        # new epoch, right after its key (which the cert needs to be kept).
        # Reached only from the owner or a proven seed holder (the
        # authority-signed rekey above), never from an arbitrary peer.
        if (
            event.payload.get("writer_cert") is not None
            and self._writer_certs is not None
        ):
            await self._writer_certs.accept(space_id, event.payload.get("writer_cert"))
        # v_51 — and, in a private space using a channel, our channel grant
        # for the new epoch (bound to the pinned space key). No grant for the
        # new epoch while an earlier one seated us: drop that seat.
        if self._writer_certs is not None:
            if event.payload.get("gfs_channel") is not None:
                await self._writer_certs.accept_channel_grant(
                    space_id, event.payload.get("gfs_channel")
                )
            else:
                await self._writer_certs.drop_stale_channel(space_id)
        # v_96 — a seed-holding delegated admin's rotation cannot reach a
        # follower that came through a GFS; the owner, which holds its
        # space-session row, passes the same signed rekey on (a no-op on
        # any other household).
        if authority_verified and not is_owner and self._space_service is not None:
            await self._space_service.relay_admin_rekey_to_followers(space_id, meta)

    async def _on_admin_key_share(self, event: FederationEvent) -> None:
        """Delegated-admin signing-seed share from the space owner (v_22).

        Receiver is a remote admin household; sender is the space's owner.
        The seed is the space's PRIVATE Ed25519 signing key, so this handler
        is SECURITY-SENSITIVE and fails closed — it stores the seed ONLY
        when every check passes, and drops (log + return) otherwise:

        * The local copy of the space must exist AND the §24.11-verified
          ``from_instance`` must be the space's ``owner_instance_id`` — only
          the authentic owner may hand out the signing key. A confirmed peer
          that isn't the owner is rejected even though its envelope signature
          is valid.
        * The local copy must have ``features.delegated_admin_authority``
          enabled — the seed is only accepted into a space whose owner-policy
          (as we know it) authorises delegation. This second gate means a
          stale/forged ON flag on the *wire* can't force acceptance: we
          consult our own persisted space row, not the payload.
        * ``seed_suite`` must be a recognised suite (crypto-suite rule — no
          default fallback for an unknown scheme).
        * The seed must b64url-decode to exactly 32 bytes; the decode is
          wrapped so a malformed string drops rather than raises.

        On success the seed is persisted via
        :meth:`AbstractSpaceRepo.set_space_seed` and the receipt logged at
        INFO — this is the key-blast-radius audit event.
        """
        p = event.payload
        space_id = str(p.get("space_id") or "") or (event.space_id or "")
        if not space_id:
            log.warning(
                "SPACE_ADMIN_KEY_SHARE from %s missing space_id — dropping",
                event.from_instance,
            )
            return
        if event.space_id != space_id:
            # The pipeline's gates (mailbox sender, ban) judged the envelope's
            # signed ``space_id``; the payload must name the same space — and
            # a share without one on its envelope skipped those gates.
            log.warning(
                "SPACE_ADMIN_KEY_SHARE from %s names space %s in its payload "
                "but %s on its envelope — dropping",
                event.from_instance,
                space_id,
                event.space_id,
            )
            return
        space = await self._space_repo.get(space_id)
        if space is None:
            log.warning(
                "SPACE_ADMIN_KEY_SHARE: no local space %s — dropping share from %s",
                space_id,
                event.from_instance,
            )
            return
        # SECURITY: only the authentic owner — or the delegated admin
        # household that invited us, while delegation is on
        # (``host_equivalence``) — may distribute the signing seed. The seed
        # must still be the private half of the key we pin (below).
        if not await acts_as_host(
            self._space_repo, self._remote_members, space, event.from_instance
        ):
            log.warning(
                "SPACE_ADMIN_KEY_SHARE: %s is not the owner of %s (owner=%s) "
                "— refusing signing-seed share",
                event.from_instance,
                space_id,
                space.owner_instance_id,
            )
            return
        # SECURITY: only accept when our own copy authorises delegation.
        if not space.features.delegated_admin_authority:
            log.warning(
                "SPACE_ADMIN_KEY_SHARE: delegated_admin_authority is OFF "
                "locally for %s — refusing signing-seed share from %s",
                space_id,
                event.from_instance,
            )
            return
        # SECURITY: only a household one of whose people holds a live ADMIN
        # seat takes the seed — never a plain member's household (a share
        # that outlived a demotion or kick, queued in an outbox or a GFS; an
        # inviting admin pushing it at an invitee). A share that beat the
        # promotion here is re-sent through the admin's authority epoch echo.
        if not await holds_local_admin_seat(self._space_repo, space_id):
            log.warning(
                "SPACE_ADMIN_KEY_SHARE: none of our people holds an admin seat "
                "in %s — refusing signing-seed share from %s",
                space_id,
                event.from_instance,
            )
            return
        suite = str(p.get("seed_suite") or "")
        if suite not in SUPPORTED_SEED_SUITES:
            log.warning(
                "SPACE_ADMIN_KEY_SHARE: unknown seed_suite %r for %s — dropping",
                suite,
                space_id,
            )
            return
        seed_b64 = str(p.get("space_seed") or "")
        try:
            seed = base64.urlsafe_b64decode(seed_b64)
        except Exception:
            log.warning(
                "SPACE_ADMIN_KEY_SHARE: malformed seed for %s — dropping",
                space_id,
                exc_info=True,
            )
            return
        if len(seed) != 32:
            log.warning(
                "SPACE_ADMIN_KEY_SHARE: seed for %s is %d bytes (want 32) — dropping",
                space_id,
                len(seed),
            )
            return
        # v_44 — a share after a rotation carries the owner's cert for the
        # new key: apply it FIRST, so the pin names the key this seed is for.
        if p.get("authority_cert") is not None:
            outcome = await apply_authority_cert(
                self._space_repo,
                space,
                p.get("authority_cert"),
                own_instance_id=self._own_instance_id,
            )
            if outcome is AuthorityCertOutcome.APPLIED:
                space = await self._space_repo.get(space_id) or space
        # SECURITY (v_44): the seed must be the private half of the key we
        # pin. Any other seed signs nothing our own verifiers — or anybody
        # else's — would accept; storing it would only let a stale or
        # replayed share stand in for the real one.
        if ed25519_public_key(seed).hex() != (space.identity_public_key or "").lower():
            log.warning(
                "SPACE_ADMIN_KEY_SHARE: seed for %s does not match the pinned "
                "authority key (epoch %d) — dropping",
                space_id,
                space.authority_key_epoch,
            )
            return
        if not await self._space_repo.set_space_seed_if_pin(
            space_id, seed, expected_pk=space.identity_public_key
        ):
            log.warning(
                "SPACE_ADMIN_KEY_SHARE: the pin for %s moved before the seed "
                "was stored — dropped",
                space_id,
            )
            return
        log.info(
            "SPACE_ADMIN_KEY_SHARE: stored delegated-admin signing seed for "
            "%s (from owner %s) — this household can now sign space-authority "
            "events offline",
            space_id,
            event.from_instance,
        )
        # Local only: the household's admins hear if it isn't on every GFS
        # of the space it now stands in for (the GFS-needed bell).
        await self._bus.publish(SpaceAdminSeedStored(space_id=space_id))

    # ── Space roster gossip (v_23) ──────────────────────────────────────

    async def _verify_roster_gossip(
        self,
        event: FederationEvent,
    ) -> tuple[str, dict, int] | None:
        """Authenticate an inbound roster-gossip event. Returns
        ``(space_id, payload, verified_epoch)`` on success — the last being
        the authority-key epoch whose key the signature verified against, or ``None`` (logged at WARNING)
        when the event must be dropped.

        SECURITY: trust is in the SIGNATURE, not the sender — any seed-holder
        may emit (the owner today, delegated admins in later phases), so we do
        NOT gate on ``from_instance == owner`` here. The space's PUBLIC key
        (``spaces.identity_public_key``) is the trust root. We drop when:

        * the space is unknown locally (no public key to verify against);
        * ``authority_sig`` is absent / forged / signed by a key other than
          the space seed;
        * ``authority_sig_suite`` is unknown (crypto-suite rule — no default
          fallback).

        CRITICAL: the signature is verified over the payload with the two
        signature fields stripped, using the SAME
        :func:`strip_authority_sig_fields` helper the signer used, so the
        canonical bytes match.
        """
        p = event.payload
        space_id = str(p.get("space_id") or "") or (event.space_id or "")
        if not space_id:
            log.warning(
                "roster-gossip %s from %s missing space_id — dropping",
                event.event_type,
                event.from_instance,
            )
            return None
        space = await self._space_repo.get(space_id)
        if space is None:
            log.warning(
                "roster-gossip %s for unknown space %s from %s — dropping",
                event.event_type,
                space_id,
                event.from_instance,
            )
            return None
        reason = _check_roster_sig(
            (
                event.event_type.value
                if hasattr(event.event_type, "value")
                else str(event.event_type)
            ),
            space_id,
            p,
            space.identity_public_key,
        )
        if reason is not None:
            _log_roster_sig_refusal(
                reason, event.event_type, space_id, event.from_instance, p
            )
            return None
        return space_id, p, space.authority_key_epoch

    async def _apply_roster_gossip(
        self,
        event: FederationEvent,
        *,
        tombstoned: bool,
    ) -> None:
        """Verify then version-guard-merge an inbound roster-gossip event.

        On a verified event, hand off to
        :meth:`AbstractSpaceRemoteMemberRepo.apply_member_event` — the CRDT
        merge that converges concurrent/out-of-order join/leave decisions
        (strictly-greater version wins; removal wins an equal-version tie; a
        stale event is dropped). Idempotent + order-insensitive.
        """
        result = await self._verify_roster_gossip(event)
        if result is None:
            return
        space_id, p, verified_epoch = result
        await self._merge_roster_entry(
            event.event_type,
            space_id,
            p,
            tombstoned=tombstoned,
            verified_epoch=verified_epoch,
            sender=event.from_instance,
        )

    async def _tell_removed_household(
        self, space_id: str, instance_id: str, user_id: str
    ) -> None:
        """The host's ``SPACE_REMOTE_MEMBER_REMOVED`` for a seat that ended
        through a delegated admin's gossip — one frame to the one household,
        what the host's own ``remove_remote_member`` sends. Best effort: a
        household it does not reach now is told by the reconnect backstop
        (``SPACE_SYNC_REJECTED`` on its next sync BEGIN to the owner)."""
        if self._federation is None:
            return
        try:
            result = await self._federation.send_with_mesh_fallback(
                to_instance_id=instance_id,
                event_type=FederationEventType.SPACE_REMOTE_MEMBER_REMOVED,
                payload={"space_id": space_id, "user_id": user_id},
                space_id=space_id,
            )
        except Exception:
            log.info(
                "roster-gossip: telling %s that %s left space %s failed — its "
                "next sync is answered instead",
                instance_id,
                user_id,
                space_id,
                exc_info=True,
            )
            return
        if not result.ok:
            log.info(
                "roster-gossip: %s could not be told that %s left space %s (%s) "
                "— its next sync is answered instead",
                instance_id,
                user_id,
                space_id,
                getattr(result, "error", None),
            )

    async def _merge_roster_entry(
        self,
        event_type: object,
        space_id: str,
        p: dict,
        *,
        tombstoned: bool,
        verified_epoch: int,
        sender: str | None = None,
    ) -> None:
        """Merge one already-verified roster entry into the mirror.

        ``verified_epoch`` is the authority-key epoch the entry's signature
        verified against; the write lands only while that key is still
        pinned (v_44), so a rotation between the verify and the write drops
        the old-key entry rather than stamping it as a new-key row.

        ``sender`` is the household whose envelope carried the entry as
        live gossip; ``None`` for an entry of the host's snapshot."""
        user_id = str(p.get("user_id") or "")
        instance_id = str(p.get("instance_id") or "")
        if not user_id or not instance_id:
            log.warning(
                "roster-gossip %s for %s missing user_id/instance_id — dropping",
                event_type,
                space_id,
            )
            return
        try:
            member_version = int(p.get("member_version") or 0)
        except TypeError, ValueError:
            log.warning(
                "roster-gossip %s for %s: non-integer member_version — dropping",
                event_type,
                space_id,
            )
            return
        space = await self._space_repo.get(space_id)
        held_sequence = getattr(space, "roster_sequence", None)
        if (
            isinstance(held_sequence, int)
            and member_version > held_sequence + MAX_ROSTER_VERSION_LEAD
        ):
            # A version is a small counter the signer takes just above what
            # it holds. One far ahead of ours is forged — and once stored it
            # would outrank every honest event for that seat for good, and
            # drag the counter of whoever next signs for the space up to it.
            log.warning(
                "roster-gossip %s for %s: member_version %d is far ahead of "
                "ours (%d) — dropping",
                event_type,
                space_id,
                member_version,
                held_sequence,
            )
            return
        raw_role = str(p.get("role") or SpaceRole.MEMBER.value)
        role = mirrorable_remote_role(raw_role)
        # ``owner`` is expected (the host names its owner seat, migration
        # 0070) and needs no log line on every snapshot.
        if role != raw_role and raw_role != SpaceRole.OWNER.value:
            log.info(
                "roster-gossip %s for %s: unknown role %r — mirroring as %r",
                event_type,
                space_id,
                raw_role,
                role,
            )
        display_name = p.get("display_name")
        user_pk = p.get("user_pk")
        hosted = (
            space is not None
            and bool(self._own_instance_id)
            and space.owner_instance_id == self._own_instance_id
        )
        # Live gossip that seats somebody, from any household but the host
        # (the authority on its own space). (No space row: the versioned
        # write below stores nothing either way.)
        seats_by_gossip = (
            sender is not None
            and not tombstoned
            and space is not None
            and sender != space.owner_instance_id
        )
        prior = (
            await self._remote_members.get_including_tombstones(
                space_id, instance_id, user_id
            )
            if hosted
            else None
        )
        if (
            seats_by_gossip
            and sender is not None
            and await self._removed_without_admin_seat(space_id, sender)
        ):
            # SECURITY: a removed household that still holds the seed (the
            # key is rotated only once the owner hears of the removal) could
            # sign a JOINED for its own seat at a higher version — or for a
            # user id nobody ever removed — and the version guard alone
            # would take it. Or it seats a SECOND household it controls. So a
            # household we hold a removal for, with no live admin seat,
            # seats nobody by gossip — not itself, not anyone else: only a
            # seed holder by right sends a JOINED at all, and people come
            # (back) through the host (its gossip or its snapshot) or an
            # admin household in good standing.
            # (The sender is all this can judge: the same signed entry
            # carried by an accomplice household that was never removed
            # still lands. What ends that is the rotation, once the owner
            # hears of the removal.)
            log.warning(
                "roster-gossip %s for %s: %s seats %s@%s — refused (%s)",
                event_type,
                space_id,
                sender,
                user_id,
                instance_id,
                "a removed household cannot re-seat itself"
                if sender == instance_id
                else "a removed household seats nobody",
            )
            return
        if hosted and not tombstoned:
            # SECURITY (v_44): on the household that HOSTS the space, gossip
            # may lower a seat but never raise it. Promotion is the owner's
            # own ``set_remote_member_role`` (roles change only on the host
            # since #788); any seed holder can sign a JOINED, and a demoted
            # one would otherwise gossip itself back to admin here and be
            # handed the rotated signing seed. A raise is refused OUTRIGHT —
            # nothing of the event is stored, so the host's row never drifts
            # from what the members hold. A seat we never made (or one we
            # removed) may come back as a member at most.
            ceiling = (
                prior.role
                if prior is not None and not prior.tombstoned
                else SpaceRole.MEMBER.value
            )
            if cap_remote_role(role, ceiling) != role:
                log.warning(
                    "roster-gossip %s for %s would raise %s@%s from %r to %r "
                    "on the space we host — refused (promotion is the owner's)",
                    event_type,
                    space_id,
                    user_id,
                    instance_id,
                    ceiling,
                    role,
                )
                return
            if role == SpaceRole.ADMIN.value:
                # SECURITY (D5, owner decision 2026-11-15): only the owner
                # makes admins, so on the space we host no seed-signed gossip
                # keeps or sets an ADMIN seat either. Otherwise an admin a
                # delegated admin kicked while we were offline could re-assert
                # its own seat at a higher version, turn the kick stale here,
                # and never be rotated out. A JOINED for an admin seat changes
                # nothing we need (the owner's own writes are the truth).
                log.warning(
                    "roster-gossip %s for %s would keep %s@%s an admin on the "
                    "space we host — refused (only the owner grants admin)",
                    event_type,
                    space_id,
                    user_id,
                    instance_id,
                )
                return
        if not tombstoned and await banned_from_space(
            self._space_repo, space_id, user_id=user_id, instance_id=instance_id
        ):
            # P7b — a seat for a banned person, or anyone of a banned
            # household, is never taken from gossip or a snapshot: a seed
            # holder that has not heard of the ban yet must not seat them
            # here. A removal (LEFT) still applies.
            log.warning(
                "roster-gossip %s for %s would seat a banned person or "
                "household (%s) — refused",
                event_type,
                space_id,
                instance_id,
            )
            return
        applied = await self._remote_members.apply_member_event(
            space_id=space_id,
            user_id=user_id,
            instance_id=instance_id,
            display_name=str(display_name) if display_name else None,
            user_pk=str(user_pk) if user_pk else None,
            role=role,
            member_version=member_version,
            tombstoned=tombstoned,
            verified_epoch=verified_epoch,
        )
        if not applied:
            fresh = await self._space_repo.get(space_id)
            if fresh is not None and fresh.authority_key_epoch != verified_epoch:
                log.warning(
                    "roster-gossip %s for %s: verified against authority epoch %d "
                    "but the space now pins %d — dropped",
                    event_type,
                    space_id,
                    verified_epoch,
                    fresh.authority_key_epoch,
                )
        if applied and not tombstoned:
            await self._bus.publish(
                SpaceRemoteSeatLive(
                    space_id=space_id, instance_id=instance_id, user_id=user_id
                )
            )
        if (
            applied
            and tombstoned
            and hosted
            and sender is not None
            and sender != instance_id
            and prior is not None
            and not prior.tombstoned
        ):
            # On the space we host, another household's gossip just ended
            # this seat: a delegated admin removed the member while we were
            # offline. A household drops its copy of a space only on its
            # HOST's word, so say it — before its ``space_instances`` row
            # goes below. (Its own LEFT needs no answer.) Only for a seat
            # WE held live: a signed LEFT can name any household — one that
            # was never in the space, or one already removed — and the
            # notice carries the space id.
            await self._tell_removed_household(space_id, instance_id, user_id)
        if (
            applied
            and tombstoned
            and space is not None
            and instance_id != space.owner_instance_id
            and not await self._remote_members.list_for_instance(
                space_id, instance_id, include_tombstoned=False
            )
        ):
            # The household's LAST seat just went: stop treating it as a
            # member household, exactly as the host's own
            # ``remove_remote_member`` does — otherwise every later fan-out
            # (posts, rekeys, a rotation bundle) still reaches it (v_44: a
            # lingering target would receive the next rekey or rotation
            # bundle). Before the seat is announced as ended: a listener
            # that asks "do we still share a space with that household?"
            # (the member directory ending its lazy seat) must not see the
            # row.
            await self._space_repo.remove_space_instance(space_id, instance_id)
        if applied and tombstoned:
            await self._bus.publish(
                SpaceRemoteSeatEnded(
                    space_id=space_id, instance_id=instance_id, user_id=user_id
                )
            )
        if (
            applied
            and prior is not None
            and not prior.tombstoned
            and prior.role == SpaceRole.ADMIN
            and (tombstoned or role != SpaceRole.ADMIN)
        ):
            # v_44 — an admin seat on the space we host just ended through
            # gossip (a delegated admin removed / demoted it, or the admin
            # left, while we were offline). The rotation service retires the
            # authority key if that household holds no admin seat any more.
            await self._bus.publish(
                SpaceAdminAuthorityRevoked(space_id=space_id, instance_id=instance_id)
            )
        # Register the member's household as a broadcast target. Without this a
        # member learned ONLY via roster gossip (not a direct invite/accept) is
        # absent from ``space_instances`` — so this household's
        # ``broadcast_to_space_members`` (config edits, posts, rekeys) would
        # never reach them. This is exactly the offline-of-owner case: a
        # delegated admin must be able to fan a change out to every member it
        # knows, not just the host it accepted from. (On a LEFT tombstone
        # the household stays a target only while it still holds another
        # live seat — its row went above, before the seat was announced.)
        # ``add_space_instance`` is an idempotent upsert and
        # ``broadcast_to_space_members`` already excludes our own household, so
        # a gossip row naming our instance is harmless.
        # SECURITY: only for a household that holds a live seat now. A stale
        # JOINED the version guard refused (one at or below a removal we
        # hold) must not make a removed household a broadcast target again;
        # an equal-version repeat still restores a missing row.
        # Only while we are a member household of the space ourselves: a
        # space we left (or that ended for us) keeps its mirror, but a late
        # or replayed entry must not make its rows again — they would pin
        # the households' seats and suppress a rejoin's first-row nudge.
        if (
            not tombstoned
            and space is not None
            and await member_household_here(
                self._space_repo, space, own_instance_id=self._own_instance_id
            )
            and await self._remote_members.list_for_instance(
                space_id, instance_id, include_tombstoned=False
            )
        ):
            # A household new to every space here (a co-member we may reach
            # only over the mesh) can take our version claim only once this
            # row exists: the scheduler's announcement pass runs now, not at
            # its next 30-minute sweep.
            new_household = not await self._space_repo.instance_in_any_space(
                instance_id
            )
            await self._space_repo.add_space_instance(space_id, instance_id)
            if (
                new_household
                and self._member_household_added is not None
                and not (
                    self._federation is not None
                    and await self._federation.is_confirmed_peer(instance_id)
                )
            ):
                # A paired household gets our version from the confirmed-peer
                # fan-out: only one we may reach over the mesh needs the pass.
                self._member_household_added(instance_id)

    async def _removed_without_admin_seat(
        self, space_id: str, instance_id: str
    ) -> bool:
        """Whether our mirror holds a removal (a tombstoned seat) of that
        household and no live admin seat of it."""
        seats = await self._remote_members.list_for_instance(
            space_id, instance_id, include_tombstoned=True
        )
        return any(seat.tombstoned for seat in seats) and not any(
            seat.role == SpaceRole.ADMIN and not seat.tombstoned for seat in seats
        )

    async def _on_space_member_joined(self, event: FederationEvent) -> None:
        """Authority-signed roster JOINED (v_23) — apply (upsert) the member."""
        await self._apply_roster_gossip(event, tombstoned=False)

    async def _on_space_member_left(self, event: FederationEvent) -> None:
        """Authority-signed roster LEFT (v_23) — tombstone the member."""
        await self._apply_roster_gossip(event, tombstoned=True)

    async def _on_space_roster_snapshot(self, event: FederationEvent) -> None:
        """The host's whole roster for one space (v_32).

        Each entry is an individually authority-signed ``SPACE_MEMBER_JOINED``
        / ``SPACE_MEMBER_LEFT`` payload; it is verified and merged exactly as
        if it had arrived as live gossip (:meth:`_apply_roster_gossip`), so
        trust rests on the space key, never on the sender, and the CRDT
        version guard makes a stale or repeated entry a no-op. An entry for
        another space, or of any other type, is skipped.
        """
        p = event.payload if isinstance(event.payload, dict) else {}
        space_id = event.space_id or str(p.get("space_id") or "")
        entries = p.get("entries")
        if not space_id or not isinstance(entries, list):
            return
        candidates: list[tuple[FederationEventType, dict, bool]] = []
        for entry in entries[:_MAX_ROSTER_SNAPSHOT_ENTRIES]:
            if not isinstance(entry, dict):
                continue
            payload = entry.get("payload")
            raw_type = str(entry.get("event_type") or "")
            if not isinstance(payload, dict) or payload.get("space_id") != space_id:
                continue
            if raw_type == FederationEventType.SPACE_MEMBER_JOINED.value:
                tombstoned = False
            elif raw_type == FederationEventType.SPACE_MEMBER_LEFT.value:
                tombstoned = True
            else:
                continue
            candidates.append((FederationEventType(raw_type), payload, tombstoned))
        if (
            not candidates
            and p.get("writer_cert") is None
            and p.get("gfs_channel") is None
        ):
            return
        space = await self._space_repo.get(space_id)
        if space is None:
            log.warning(
                "roster-gossip %s for unknown space %s from %s — dropping",
                event.event_type,
                space_id,
                event.from_instance,
            )
            return
        # v_44 — the host's periodic snapshot carries its cert for the
        # current authority key: re-pin first, so entries signed with a key
        # this household never heard about verify.
        if p.get("authority_cert") is not None:
            outcome = await apply_authority_cert(
                self._space_repo,
                space,
                p.get("authority_cert"),
                own_instance_id=self._own_instance_id,
            )
            if outcome is AuthorityCertOutcome.APPLIED:
                space = await self._space_repo.get(space_id) or space
        # v_49 — our own writer cert for the current epoch, from the HOST
        # only (snapshots are the owner's; any other sender could replay a
        # cert it saw). Verified against the (just re-pinned) space key and
        # our own identity key.
        if (
            p.get("writer_cert") is not None
            and self._writer_certs is not None
            and space.owner_instance_id
            and event.from_instance == space.owner_instance_id
        ):
            await self._writer_certs.accept(space_id, p.get("writer_cert"))
        # v_51 — our private-space channel grant, from the host only (a
        # reader household gets one without a writer cert).
        if (
            p.get("gfs_channel") is not None
            and self._writer_certs is not None
            and space.owner_instance_id
            and event.from_instance == space.owner_instance_id
        ):
            await self._writer_certs.accept_channel_grant(
                space_id, p.get("gfs_channel")
            )
        if not candidates:
            return
        # Thousands of signature checks are CPU work: batch them off the
        # event loop, then merge the verified entries in order.
        reasons = await asyncio.to_thread(
            self._check_snapshot_sigs_sync,
            space_id,
            space.identity_public_key,
            candidates,
        )
        from_host = bool(space.owner_instance_id) and (
            event.from_instance == space.owner_instance_id
        )
        # Removals we hold that the host may not have seen (see
        # :meth:`_restatable_removals`); a live entry at or below one of
        # them is dropped by the version guard below and answered after.
        restatable = await self._restatable_removals(space) if from_host else None
        listed = (
            set(await self._space_repo.list_member_instances(space_id))
            if from_host
            else set()
        )
        unseen: dict[tuple[str, str], SpaceRemoteMember] = {}
        for (entry_type, payload, tombstoned), reason in zip(
            candidates, reasons, strict=True
        ):
            if reason is not None:
                _log_roster_sig_refusal(
                    reason, entry_type, space_id, event.from_instance, payload
                )
                continue
            if restatable is not None and not tombstoned:
                seat = (
                    str(payload.get("instance_id") or ""),
                    str(payload.get("user_id") or ""),
                )
                removal = restatable[1].get(seat)
                version = payload.get("member_version")
                if (
                    removal is not None
                    and type(version) is int
                    and removal.member_version >= version
                ):
                    unseen[seat] = removal
            if (
                from_host
                and not tombstoned
                and space.owner_instance_id != self._own_instance_id
                and owner_seat_from_roster([payload], space.owner_instance_id)
            ):
                # The host's own snapshot names its owner seat (migration
                # 0070) — trusted from the HOST only, like the invite roster;
                # a seed-holding admin's signature alone can't name an owner.
                await self._space_repo.set_owner_user_id(
                    space_id, str(payload["user_id"])
                )
            await self._merge_roster_entry(
                entry_type,
                space_id,
                payload,
                tombstoned=tombstoned,
                verified_epoch=space.authority_key_epoch,
            )
        if restatable is not None and unseen:
            await self._restate_removals(space, restatable[0], list(unseen.values()))
        if from_host:
            await self._push_to_gained(space_id, listed)
        # The host's snapshot names the roster version it is complete up to;
        # echoed on our next BEGIN to the host, it spares us the periodic
        # resend of what we hold. Only a snapshot from the host, every entry
        # of which verified — anything less, and the host keeps sending.
        # A large roster comes in parts (``roster_snapshot_parts``): the
        # version is noted only once EVERY part of one send was applied
        # this way — a lost part, or one we could not verify, leaves nothing
        # noted, and the host's next send heals it.
        roster_version = p.get("roster_version")
        if (
            not from_host
            or not isinstance(roster_version, int)
            or isinstance(roster_version, bool)
            or not all(reason is None for reason in reasons)
        ):
            return
        host = space.owner_instance_id
        named = self._snapshot_complete(
            space_id,
            event.from_instance,
            p,
            {
                str(payload.get("user_id") or "")
                for _type, payload, tombstoned in candidates
                if not tombstoned and payload.get("instance_id") == host
            },
        )
        if named is None:
            return
        if host and host != self._own_instance_id:
            await self._end_unnamed_host_seats(
                space, named, roster_version=roster_version
            )
        if self._space_service is not None:
            self._space_service.note_roster_snapshot_applied(
                space_id, event.from_instance, roster_version
            )

    async def _push_to_gained(self, space_id: str, listed: set[str]) -> None:
        """Bring each household the host's snapshot just added to our roster
        (``listed``: the member households before it) our people's rows of
        the last :data:`GAINED_PUSH_WINDOW_S`. Our live fan-out reached only
        the households our roster listed: a household that accepts an
        invitation is seated from the roster the invitation carried — with
        several invitations sent at once, the host alone — so its first
        post, made before this snapshot landed, reached the other members
        only at their next §25.6 catch-up (up to the 30-minute tick).

        Reuses the §4.4 replay (``push_own_rows_to``; the receiver upserts
        by id). Only the host's snapshot does this — sent to one household,
        as it is seated or as a repair — so one join never makes every
        member push. In a background task: the snapshot's own bookkeeping
        never waits for it."""
        if self._space_resume is None:
            return
        gained = sorted(
            set(await self._space_repo.list_member_instances(space_id))
            - listed
            - {self._own_instance_id}
        )
        if not gained:
            return
        if len(gained) > MAX_GAINED_PUSHES:
            log.info(
                "space %s: roster snapshot added %d households — pushing our "
                "recent rows to the first %d, the rest catch up from the host",
                space_id,
                len(gained),
                MAX_GAINED_PUSHES,
            )
        since = (
            datetime.now(UTC) - timedelta(seconds=GAINED_PUSH_WINDOW_S)
        ).isoformat()
        task = asyncio.create_task(
            self._push_rows(
                self._space_resume, space_id, gained[:MAX_GAINED_PUSHES], since
            ),
            name="roster-gained-push",
        )
        self._pushes.add(task)
        task.add_done_callback(self._pushes.discard)

    @staticmethod
    async def _push_rows(
        resume: SpaceSyncResumeProvider,
        space_id: str,
        households: list[str],
        since: str,
    ) -> None:
        for instance_id in households:
            sent = await resume.push_own_rows_to(
                space_id=space_id, instance_id=instance_id, since=since
            )
            if sent:
                log.info(
                    "space %s: roster snapshot added %s — pushed %d recent row(s)",
                    space_id,
                    instance_id,
                    sent,
                )

    async def drain_pushes(self) -> None:
        """Wait for the pushes under way (tests)."""
        while self._pushes:
            await asyncio.gather(*self._pushes, return_exceptions=True)

    async def stop(self) -> None:
        """App cleanup: end the pushes under way (the next snapshot, or the
        catch-up, brings what they did not send)."""
        tasks = list(self._pushes)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    async def _restatable_removals(
        self, space: Space
    ) -> tuple[bytes, dict[tuple[str, str], SpaceRemoteMember]] | None:
        """The space seed we hold and the removals we may re-state to the
        host, by ``(instance_id, user_id)`` — ``None`` when we may re-state
        nothing (never raises).

        Only a household that can sign for the space does this: the space
        is another household's, delegated admin authority is on, and the
        seed we hold is the private half of the key we pin (none, or a
        stale one: nothing is sent, and the first snapshot after the seed
        arrived repairs it). Left out: the host's own seats (only the host
        seats or removes its own people), our own, and a removal written
        under an older authority key — it may be a since-revoked seed
        holder's, and signing it again with the current key would hand that
        household a removal the rotation took from it."""
        own = self._own_instance_id
        host = space.owner_instance_id
        if (
            not own
            or not host
            or host == own
            or self._federation is None
            or not space.features.delegated_admin_authority
        ):
            return None
        try:
            seed = await self._space_repo.get_space_seed(space.id)
            if (
                seed is None
                or ed25519_public_key(seed).hex()
                != (space.identity_public_key or "").lower()
            ):
                return None
            rows = await self._remote_members.list_for_space_including_tombstones(
                space.id
            )
        except Exception:
            log.warning(
                "roster-snapshot for %s: reading the removals we hold failed",
                space.id,
                exc_info=True,
            )
            return None
        return seed, {
            (row.instance_id, row.user_id): row
            for row in rows
            if row.tombstoned
            and row.instance_id not in (host, own)
            and row.authority_epoch == space.authority_key_epoch
        }

    async def _restate_removals(
        self, space: Space, seed: bytes, removals: list[SpaceRemoteMember]
    ) -> None:
        """Tell the host of *space* about removals its snapshot shows it has
        not seen: one ``SPACE_MEMBER_LEFT`` per seat, signed with the space
        seed, to the host alone.

        A delegated admin's removal reaches the host only as droppable
        gossip, and the host asks nobody for roster state — so one lost
        while it was unreachable would leave the seat live there for good
        (an admin seat: every later rotation would hand that household the
        new seed). The removal is the one we hold, at its own version: no
        row changes and no roster sequence moves here; on the host it wins
        the equal-version tie as a removal. Bounded by
        :data:`ROSTER_REMOVAL_RESTATE_MAX` per snapshot and once per
        :data:`ROSTER_REMOVAL_RESTATE_INTERVAL_S` per removal. Never raises:
        a failed send is logged and tried again with the next snapshot."""
        federation = self._federation
        if federation is None:
            return
        now = _monotonic()
        told = self._removal_restated
        if len(told) > _MAX_REMEMBERED_RESTATEMENTS:
            for key in [
                key
                for key, at in told.items()
                if now - at >= ROSTER_REMOVAL_RESTATE_INTERVAL_S
            ]:
                del told[key]
            # Still over: drop the oldest (insertion order), never all of
            # them — clearing would let every recent removal be re-stated
            # again at once.
            for key in list(told)[: len(told) - _MAX_REMEMBERED_RESTATEMENTS]:
                del told[key]
        attempts = 0
        for seat in removals:
            key = (space.id, seat.instance_id, seat.user_id, seat.member_version)
            last = told.get(key)
            if last is not None and now - last < ROSTER_REMOVAL_RESTATE_INTERVAL_S:
                continue
            if attempts >= ROSTER_REMOVAL_RESTATE_MAX:
                break
            attempts += 1
            log.info(
                "roster-snapshot: re-stating the removal of %s@%s (version %d) "
                "to the host of space %s",
                seat.user_id,
                seat.instance_id,
                seat.member_version,
                space.id,
            )
            try:
                event_type, payload = signed_roster_event(
                    space.id,
                    user_id=seat.user_id,
                    instance_id=seat.instance_id,
                    display_name=seat.display_name,
                    user_pk=seat.user_pk,
                    role=seat.role,
                    member_version=seat.member_version,
                    tombstoned=True,
                    seed=seed,
                )
                # To the host alone — it is the one household that lacks
                # the removal — over whichever path reaches it (paired,
                # mesh or its GFS mailbox), like every single-recipient
                # space event.
                result = await federation.send_with_mesh_fallback(
                    to_instance_id=space.owner_instance_id,
                    event_type=event_type,
                    payload=payload,
                    space_id=space.id,
                )
            except Exception:
                log.warning(
                    "roster-snapshot: re-stating the removal of %s@%s to the "
                    "host of space %s failed",
                    seat.user_id,
                    seat.instance_id,
                    space.id,
                    exc_info=True,
                )
                continue
            if result.ok or result.error == DELIVERY_ERROR_QUEUED:
                told[key] = now
            else:
                log.warning(
                    "roster-snapshot: re-stating the removal of %s@%s to the "
                    "host of space %s was not sent (%s)",
                    seat.user_id,
                    seat.instance_id,
                    space.id,
                    result.error,
                )

    async def _end_unnamed_host_seats(
        self, space: Space, named: set[str], *, roster_version: int
    ) -> None:
        """A complete, fully verified snapshot from the host names every one
        of the HOST'S OWN live seats: only the host seats its own people (no
        delegated admin can seat a user of the owner's household). A
        mirrored host seat it does not name — a departure or ban whose LEFT
        gossip we missed — ends here, as a LEFT at the snapshot's version,
        only where our seat is at or below it (a newer one is gossip that
        overtook the snapshot). Seats of every other household are never
        inferred from absence: a seat the host has not heard of yet stays."""
        host = space.owner_instance_id
        for seat in await self._remote_members.list_for_instance(
            space.id, host, include_tombstoned=False
        ):
            if seat.user_id in named or seat.member_version > roster_version:
                continue
            await self._merge_roster_entry(
                FederationEventType.SPACE_MEMBER_LEFT,
                space.id,
                {
                    "space_id": space.id,
                    "user_id": seat.user_id,
                    "instance_id": host,
                    "display_name": seat.display_name,
                    "user_pk": seat.user_pk,
                    "role": SpaceRole.MEMBER.value,
                    "member_version": roster_version,
                },
                tombstoned=True,
                verified_epoch=space.authority_key_epoch,
            )

    def _snapshot_complete(
        self, space_id: str, host: str, p: dict, named: set[str]
    ) -> set[str] | None:
        """The host's own live seats (user ids) its roster names, once the
        fully verified snapshot event *p* (naming *named*) completes it —
        else ``None``: a single event completes it; a part (``snapshot_id``
        / ``part`` / ``parts``) only when it is the last missing one of its
        send. One send is tracked per (space, host); a part of another send
        starts over. A malformed part completes nothing."""
        if "parts" not in p and "part" not in p and "snapshot_id" not in p:
            return named
        snapshot_id, part, parts = p.get("snapshot_id"), p.get("part"), p.get("parts")
        if (
            not isinstance(snapshot_id, str)
            or not 0 < len(snapshot_id) <= _MAX_SNAPSHOT_ID_LEN
            or type(part) is not int
            or type(parts) is not int
            or not 0 <= part < parts <= _MAX_ROSTER_SNAPSHOT_PARTS
            or type(p.get("roster_version")) is not int
        ):
            return None
        key = (space_id, host)
        tracked = self._snapshot_parts.get(key)
        stamp = (snapshot_id, parts, p["roster_version"])
        if tracked is None or tracked[0] != stamp:
            tracked = (stamp, set(), set())
            self._snapshot_parts[key] = tracked
        tracked[1].add(part)
        tracked[2].update(named)
        if len(tracked[1]) < parts:
            return None
        del self._snapshot_parts[key]
        return tracked[2]

    @staticmethod
    def _check_snapshot_sigs_sync(
        space_id: str,
        space_public_key_hex: str,
        candidates: list[tuple[FederationEventType, dict, bool]],
    ) -> list[str | None]:
        """Sync body of the snapshot's batch signature check (worker thread)."""
        return [
            _check_roster_sig(entry_type.value, space_id, payload, space_public_key_hex)
            for entry_type, payload, _tombstoned in candidates
        ]
