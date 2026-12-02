"""Inbound federation handlers for space invitations + join requests (§11.2).

Covers the two workflow families:

* **Invitations** — a space admin invites a user on another instance.
  ``SPACE_INVITE`` / ``SPACE_INVITE_VIA`` / ``SPACE_ACCEPT``.
* **Join requests** — a user on another instance wants to join a
  local space. ``SPACE_JOIN_REQUEST`` + status events.

Each handler persists the invite/request row via the space repo so
the admin UI sees pending work. Also emits a local
:class:`DomainEvent` so notifications fire.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from ...domain.events import (
    RemoteJoinRequestApproved,
    RemoteJoinRequestDenied,
    RemoteSpaceInviteReceived,
)
from ...domain.federation import FederationEventType
from ...domain.local_community import Eligibility, parse_join_location
from ...domain.space import (
    PUBLIC_SPACE_TIERS,
    FollowApprover,
    JoinMode,
    SpacePermissionError,
    SpaceRole,
    takes_follows,
)
from ...federation.gfs_join_request import (
    PER_SENDER_LIMIT,
    PER_SENDER_WINDOW_S,
    PER_SPACE_LIMIT,
    PER_SPACE_WINDOW_S,
)
from ...federation.mesh_member_claim import sender_identity_pk
from ...infrastructure.event_bus import EventBus
from ..local_community import (
    LocalAreaBudget,
    file_remote_join_request,
    pending_join_request_id,
    require_local_eligibility,
)
from ..protection_gate import ProtectionGateMixin
from ..space_member_guard import banned_from_space, user_id_proven

if TYPE_CHECKING:
    from ...domain.federation import FederationEvent
    from ...domain.space import Space
    from ...federation.federation_service import FederationService
    from ...rate_limiter import RateLimiter
    from ...repositories.space_repo import AbstractSpaceRepo

log = logging.getLogger(__name__)

#: The states a join request leaves ``pending`` for.
_JOIN_REQUEST_ANSWERS = frozenset({"approved", "denied", "expired", "withdrawn"})
#: Answers only the household that HOSTS the space gives. They land on the
#: applicant household's own copy of the request (``request_join_remote``,
#: or a redeem / accept the host turned into a request).
_HOST_ANSWERS = frozenset({"approved", "denied", "expired"})
#: The answer only the APPLICANT household gives. It lands on the host's
#: copy of a request that household filed.
_APPLICANT_ANSWERS = frozenset({"withdrawn"})


class SpaceInviteInboundHandlers(ProtectionGateMixin):
    """Register invitation + join-request inbound handlers."""

    __slots__ = (
        "_bus",
        "_child_protection",
        "_federation",
        "_follow_approver",
        "_follow_limiter",
        "_local_area_budget",
        "_own_instance_id",
        "_space_repo",
    )

    def __init__(
        self,
        *,
        bus: EventBus,
        space_repo: AbstractSpaceRepo,
        local_area_budget: LocalAreaBudget | None = None,
    ) -> None:
        self._bus = bus
        self._space_repo = space_repo
        #: The local-community daily check budget an applicant spends
        #: (``None`` → a request to a local community is refused).
        self._local_area_budget = local_area_budget
        #: Set by :meth:`attach_to`; until then no space is "ours", so a
        #: join request is refused (fail closed).
        self._own_instance_id = ""
        #: Approves a follow (v_96) — :meth:`attach_follow_approver`; until
        #: then a follow is dropped (fail closed).
        self._follow_approver: FollowApprover | None = None
        #: Resolves a sender's pinned identity key for the P5 person-ID
        #: proof of a follow — set by :meth:`attach_to`; until then every
        #: follow fails that proof (fail closed).
        self._federation: FederationService | None = None
        self._follow_limiter: RateLimiter | None = None
        #: §CP.F3 — :meth:`attach_child_protection`; ``None`` → no rule.
        self._child_protection = None

    def attach_follow_approver(
        self, approver: FollowApprover, *, rate_limiter: RateLimiter
    ) -> None:
        """Wire the host's automatic approval of a follow
        (``SpaceService.approve_remote_follow``) and the limiter that bounds
        each sending household's follows. The service is built after these
        handlers, so both are attached once it exists."""
        self._follow_approver = approver
        self._follow_limiter = rate_limiter

    def attach_to(self, federation_service: FederationService) -> None:
        self._own_instance_id = federation_service.own_instance_id
        self._federation = federation_service
        registry = federation_service._event_registry
        registry.register(FederationEventType.SPACE_INVITE, self._on_invite)
        registry.register(FederationEventType.SPACE_INVITE_VIA, self._on_invite_via)

        registry.register(FederationEventType.SPACE_JOIN_REQUEST, self._on_join_request)
        registry.register(
            FederationEventType.SPACE_JOIN_REQUEST_VIA,
            self._on_join_request_via,
        )
        registry.register(
            FederationEventType.SPACE_JOIN_REQUEST_REPLY_VIA,
            self._on_join_request_status,
        )
        registry.register(
            FederationEventType.SPACE_JOIN_REQUEST_APPROVED,
            self._on_join_request_status,
        )
        registry.register(
            FederationEventType.SPACE_JOIN_REQUEST_DENIED,
            self._on_join_request_status,
        )
        registry.register(
            FederationEventType.SPACE_JOIN_REQUEST_EXPIRED,
            self._on_join_request_status,
        )
        registry.register(
            FederationEventType.SPACE_JOIN_REQUEST_WITHDRAWN,
            self._on_join_request_status,
        )

    # ─── Invitations ────────────────────────────────────────────────────

    async def _on_invite(
        self, event: FederationEvent, *, relayed: bool = False
    ) -> None:
        """A peer invited a local user to their space. A *relayed* invite
        came through an intermediary: its sender's household is not known
        to be paired with this one (its push never names the space)."""
        space_id = event.space_id or str(event.payload.get("space_id") or "")
        invitee = str(event.payload.get("invitee_user_id") or "")
        inviter = str(event.payload.get("inviter_user_id") or "")
        if not space_id or not invitee or not inviter:
            log.debug("SPACE_INVITE missing required field")
            return
        # §CP.F3 (review C1): an invitation is personal, like a DM — a
        # protected invitee gets none from a household she may not exchange
        # with. A relayed one names no household we know: ``""`` is refused
        # for her (fail closed; only ``None`` is our own household).
        # Dropped silently, as such a DM is.
        if not await self._may_exchange(
            invitee, inviter, "" if relayed else event.from_instance
        ):
            log.debug("SPACE_INVITE for a protected account it may not reach")
            return
        # Persist so the admin UI can accept or decline.
        await self._space_repo.save_invitation(
            space_id=space_id,
            invited_user_id=invitee,
            invited_by=inviter,
        )
        await self._bus.publish(
            RemoteSpaceInviteReceived(
                space_id=space_id,
                inviter_user_id=inviter,
                invitee_user_id=invitee,
                inviter_instance_id="" if relayed else event.from_instance,
            )
        )

    async def _on_invite_via(self, event: FederationEvent) -> None:
        """Relayed invite via an intermediary. Same persistence as _on_invite."""
        await self._on_invite(event, relayed=True)

    # ─── Join requests ──────────────────────────────────────────────────

    async def _on_join_request(self, event: FederationEvent) -> None:
        """A remote user wants to join a local space — or, with
        ``requested_role = subscriber`` (v_96), to follow it."""
        space_id = event.space_id or str(event.payload.get("space_id") or "")
        user_id = str(event.payload.get("user_id") or "")
        if not space_id or not user_id:
            log.debug("SPACE_JOIN_REQUEST missing required field")
            return
        requested_role = event.payload.get("requested_role")
        if requested_role:
            if requested_role != SpaceRole.SUBSCRIBER.value:
                log.warning(
                    "SPACE_JOIN_REQUEST from %s for space %s refused: "
                    "unknown requested role",
                    event.from_instance,
                    space_id,
                )
                return
            await self._on_follow_request(event, space_id=space_id, user_id=user_id)
            return
        space = await self._space_repo.get(space_id)
        if not self._takes_remote_join_requests(space):
            # A private space is joined by invite only, a household space
            # is for this household's people, and only the host files a
            # request — anything else would put a stranger's request (and
            # its notification) in front of the admins of a space the
            # stranger must not be able to reach.
            log.warning(
                "SPACE_JOIN_REQUEST from %s for space %s refused: not a "
                "public / global space this household hosts that takes "
                "requests",
                event.from_instance,
                space_id,
            )
            return
        if await banned_from_space(
            self._space_repo,
            space_id,
            user_id=user_id,
            instance_id=event.from_instance,
        ):
            log.info(
                "SPACE_JOIN_REQUEST from %s refused: applicant banned from %s",
                event.from_instance,
                space_id,
            )
            return
        assert space is not None
        if (
            await pending_join_request_id(
                self._space_repo,
                space_id,
                user_id,
                household_instance_id=event.from_instance,
            )
            is not None
        ):
            # Asked again while the first request waits (a retry): it is
            # already in front of the admins. No second row, and no second
            # local-community check.
            log.debug(
                "SPACE_JOIN_REQUEST from %s for %s: already pending",
                event.from_instance,
                space_id,
            )
            return
        # A local community: decided on the applicant household's home
        # rounded to ~1 km, which the request carries (``join_location``,
        # sent with the person's consent; never stored — only the verdict).
        # Never a request from outside (or one without the location) in
        # front of the admins; inside and near the edge are filed alike, and
        # the applicant hears nothing either way until an admin answers.
        try:
            verdict = await require_local_eligibility(
                space,
                household_instance_id=event.from_instance,
                own_instance_id=self._own_instance_id,
                join_point=parse_join_location(event.payload.get("join_location")),
                budget=self._local_area_budget,
                seeker_user_id=user_id,
            )
        except SpacePermissionError, RuntimeError:
            log.info(
                "SPACE_JOIN_REQUEST from %s refused: not eligible for the "
                "local community %s",
                event.from_instance,
                space_id,
            )
            return
        message = event.payload.get("message")
        applicant_pk = event.payload.get("applicant_pk")
        request_id = event.payload.get("request_id")
        await file_remote_join_request(
            self._space_repo,
            self._bus,
            space_id=space_id,
            household_instance_id=event.from_instance,
            user_id=user_id,
            area_verdict=verdict,
            applicant_pk=str(applicant_pk) if applicant_pk else None,
            message=str(message) if message else None,
            request_id=str(request_id) if request_id else None,
        )

    async def _on_follow_request(
        self, event: FederationEvent, *, space_id: str, user_id: str
    ) -> None:
        """A remote user wants to follow a local space (v_96): the join path
        with the read-only role, approved on its own while the space takes
        followers — whatever its join mode. Banned, already asked, or not
        inside a local community (outside, near the edge or without a
        location): dropped — following a local community is inside only
        (owner 2026-11-23), with no admin review. Everything else is
        re-checked by the approver.

        FIRST the person-ID anchor (P5): ``user_id`` must derive from the
        sender's pinned identity key with the ``user_anchor`` the request
        carries — before the ban, the pending request or the local-area
        budget is read, so an unproven follow is dropped the same silent way
        whatever that id holds, and never spends another person's budget."""
        applicant_identity_pk = await sender_identity_pk(self._federation, event)
        applicant_anchor = event.payload.get("user_anchor")
        if not user_id_proven(applicant_identity_pk, applicant_anchor, user_id):
            log.info(
                "follow from %s for space %s refused: user id %s is not proven "
                "by the household's identity key",
                event.from_instance,
                space_id,
                user_id,
            )
            return
        space = await self._space_repo.get(space_id)
        if not takes_follows(space, self._own_instance_id):
            log.info(
                "follow from %s for space %s refused: not a public / global "
                "space this household hosts that takes followers",
                event.from_instance,
                space_id,
            )
            return
        assert space is not None
        # Follows are bounded before anything is approved (a seat, a token,
        # a join-request row per follow) — the GFS bootstrap's numbers and
        # order: per household first, then a peek at the space's budget
        # (whoever sends them: a routed follow's origin is any
        # self-authenticating key, so a fresh origin gets a fresh household
        # budget), which is charged only right before the approval, so a
        # rate-limited, banned or repeated follow never spends it. Until the
        # limiter is wired with the approver, nothing is approved anyway.
        limiter = self._follow_limiter
        space_budget = f"follow:space:{space_id}"
        if limiter is not None and not (
            limiter.is_allowed(
                f"follow:sender:{event.from_instance}",
                limit=PER_SENDER_LIMIT,
                window_s=PER_SENDER_WINDOW_S,
            )
            and limiter.has_room(
                space_budget, limit=PER_SPACE_LIMIT, window_s=PER_SPACE_WINDOW_S
            )
        ):
            log.info(
                "follow from %s for space %s dropped: rate limit",
                event.from_instance,
                space_id,
            )
            return
        if await banned_from_space(
            self._space_repo,
            space_id,
            user_id=user_id,
            instance_id=event.from_instance,
        ):
            log.info(
                "follow from %s refused: applicant banned from %s",
                event.from_instance,
                space_id,
            )
            return
        if (
            await pending_join_request_id(
                self._space_repo,
                space_id,
                user_id,
                household_instance_id=event.from_instance,
            )
            is not None
        ):
            log.debug(
                "follow from %s for %s: already pending", event.from_instance, space_id
            )
            return
        try:
            verdict = await require_local_eligibility(
                space,
                household_instance_id=event.from_instance,
                own_instance_id=self._own_instance_id,
                join_point=parse_join_location(event.payload.get("join_location")),
                budget=self._local_area_budget,
                seeker_user_id=user_id,
            )
        except SpacePermissionError, RuntimeError:
            log.info(
                "follow from %s refused: not eligible for the local community %s",
                event.from_instance,
                space_id,
            )
            return
        applicant_pk = event.payload.get("applicant_pk")
        request_id = event.payload.get("request_id")
        if verdict is Eligibility.EDGE:
            # Following a local community is inside only (owner
            # 2026-11-23): near the edge is dropped like outside — no admin
            # review for a follow (a member's join request keeps it).
            log.info(
                "follow from %s refused: near the edge of the local community %s",
                event.from_instance,
                space_id,
            )
            return
        if not request_id:
            log.debug("follow from %s: no request id", event.from_instance)
            return
        if self._follow_approver is None:
            log.warning(
                "follow from %s for space %s dropped: no approver wired",
                event.from_instance,
                space_id,
            )
            return
        if limiter is not None and not limiter.is_allowed(
            space_budget, limit=PER_SPACE_LIMIT, window_s=PER_SPACE_WINDOW_S
        ):
            log.info(
                "follow from %s for space %s dropped: rate limit",
                event.from_instance,
                space_id,
            )
            return
        await self._follow_approver(
            space_id=space_id,
            instance_id=event.from_instance,
            user_id=user_id,
            request_id=str(request_id),
            applicant_identity_pk=applicant_identity_pk,
            applicant_anchor=applicant_anchor,
            applicant_pk=str(applicant_pk) if applicant_pk else None,
            area_verdict=verdict,
        )

    def _takes_remote_join_requests(self, space: Space | None) -> bool:
        """May another household's user ask to join ``space``? Only a live
        ``public`` / ``global`` space THIS household hosts, in a join mode
        that takes requests."""
        return (
            space is not None
            and not space.dissolved
            and bool(self._own_instance_id)
            and space.owner_instance_id == self._own_instance_id
            and space.space_type in PUBLIC_SPACE_TIERS
            and space.join_mode is not JoinMode.INVITE_ONLY
        )

    async def _on_join_request_via(self, event: FederationEvent) -> None:
        """Relayed join request via an intermediary."""
        await self._on_join_request(event)

    async def _on_join_request_status(self, event: FederationEvent) -> None:
        """SPACE_JOIN_REQUEST_APPROVED / DENIED / EXPIRED / WITHDRAWN /
        REPLY_VIA. For REPLY_VIA the body carries the final status as a
        payload field so the intermediary can forward.

        On APPROVED for cross-household (§D2) requests the payload
        carries an ``invite_token``; we dispatch a domain event so the
        applicant-side service can auto-consume + seat the user as a
        member without requiring the applicant to click anything.

        Only the household entitled to give the answer is heard
        (:meth:`_authorized_answer_space`).
        """
        request_id = str(event.payload.get("request_id") or "")
        if not request_id:
            return
        status_map = {
            FederationEventType.SPACE_JOIN_REQUEST_APPROVED: "approved",
            FederationEventType.SPACE_JOIN_REQUEST_DENIED: "denied",
            FederationEventType.SPACE_JOIN_REQUEST_EXPIRED: "expired",
            FederationEventType.SPACE_JOIN_REQUEST_WITHDRAWN: "withdrawn",
            FederationEventType.SPACE_JOIN_REQUEST_REPLY_VIA: str(
                event.payload.get("status") or "expired",
            ),
        }
        status = status_map.get(event.event_type, "expired")
        if status not in _JOIN_REQUEST_ANSWERS:
            log.debug("join request %s: ignoring status %r", request_id, status)
            return
        space_id = await self._authorized_answer_space(event, request_id, status)
        if space_id is None:
            return
        reviewed_by = event.payload.get("reviewed_by")
        # Only a pending request takes an answer — once. A second answer
        # for the same request (a replay through another route, or a
        # withdrawal racing the host's approval) changes nothing and is
        # not announced again.
        if not await self._space_repo.answer_join_request(
            request_id,
            status,
            reviewed_by=str(reviewed_by) if reviewed_by else None,
        ):
            return
        if (
            event.event_type == FederationEventType.SPACE_JOIN_REQUEST_APPROVED
            and event.payload.get("invite_token")
        ):
            await self._bus.publish(
                RemoteJoinRequestApproved(
                    request_id=request_id,
                    space_id=space_id,
                    invite_token=str(event.payload.get("invite_token")),
                )
            )
        elif event.event_type == FederationEventType.SPACE_JOIN_REQUEST_DENIED:
            await self._bus.publish(
                RemoteJoinRequestDenied(
                    request_id=request_id,
                    space_id=space_id,
                )
            )

    async def _authorized_answer_space(
        self,
        event: FederationEvent,
        request_id: str,
        status: str,
    ) -> str | None:
        """The space of the join request ``event`` may answer, or ``None``
        (logged at WARNING; nothing changes, nothing is announced) when the
        sender is not the one household entitled to give ``status`` on it.

        Each household's copy of a cross-household request records the
        OTHER party in ``remote_applicant_instance_id``: the host's copy
        names the applicant household (``file_remote_join_request``), the
        applicant's copy names the host it was sent to
        (``request_join_remote``, or a redeem / accept the host turned into
        a request). The envelope's ``from_instance`` is what the §24.11
        pipeline proved by signature — on a direct send, through the GFS
        relay (the whole signed envelope rides inside the seal) and over the
        mesh (the routed handler dispatches with the authenticated origin)
        alike. So:

        * approved / denied / expired come only from the host, onto the
          applicant's copy;
        * withdrawn comes only from the applicant household, onto the
          host's copy.

        The host's copy is told apart by where it is filed: a request for a
        space this household owns (every ``file_remote_join_request``
        caller hosts the space), or an admin elevation
        (``requested_role``, filed by the household that seated the
        redeemer — the applicant's side never records one).

        Anything else is refused: a third household that learnt the id, an
        applicant approving its own request on the host, an answer to a
        local user's request (there is no other party), an answer naming a
        different space."""
        row = await self._space_repo.get_join_request(request_id)
        if row is None:
            log.debug("join request %s answer: unknown request", request_id)
            return None
        space_id = str(row.get("space_id") or "")
        party = row.get("remote_applicant_instance_id")
        named = event.payload.get("space_id") or event.space_id
        space = await self._space_repo.get(space_id) if space_id else None
        host_copy = bool(row.get("requested_role")) or (
            space is not None and space.owner_instance_id == self._own_instance_id
        )
        if (
            self._own_instance_id
            and party
            and party == event.from_instance
            and (named is None or str(named) == space_id)
            and (
                (status in _HOST_ANSWERS and not host_copy)
                or (status in _APPLICANT_ANSWERS and host_copy)
            )
        ):
            return space_id
        log.warning(
            "join request %s: %s (%s) from %s refused: not the household "
            "entitled to give that answer",
            request_id,
            event.event_type.value,
            status,
            event.from_instance,
        )
        return None
