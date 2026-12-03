"""Child Protection service (§CP).

Coordinates all minor-account features. Security invariants from the spec:

* **§CP.A1** — Only household admins can enable/disable protection or
  assign guardians.
* **§CP.A2** — Guardians can act only on their own assigned minors.
* **§CP.F1** — Minors cannot join spaces whose ``min_age`` exceeds the
  user's ``declared_age``.
* **§CP.F2** — Guardian-set user blocks auto-remove the minor from any
  spaces shared with the blocked user.
* **§CP.F3** — Protected minors may only DM users on confirmed paired
  households they are not hidden from (the per-pair visibility; owner
  rule 2026-12-02), never across DM_RELAY hops.
* **§CP.R** — Protected accounts may not use the surfaces in
  :data:`~socialhome.domain.child_protection.PROTECTED_ACCOUNT_RESTRICTIONS`
  (bazaar, public spaces, public moments / links, API tokens, calendar
  feeds). Services enforce it through :meth:`require_unrestricted` (via
  :class:`~socialhome.services.protection_gate.ProtectionGateMixin`); the
  account reads its own state from :meth:`protection_summary_for_self`.

V1 implements the public-facing surface — age gate updates, the
:meth:`check_space_age_gate` enforcement hook called by SpaceService.join,
and the :meth:`is_dm_allowed` enforcement hook called by DmService.
The full guardian flows (kick, block-on-behalf, etc.) sit on the same
shape and can be enabled when the matching UX lands.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable
from datetime import UTC, datetime
from datetime import date as _date
from typing import TYPE_CHECKING

from ..domain.child_protection import (
    PROTECTED_ACCOUNT_RESTRICTIONS,
    AccountProtectedError,
    ProtectedCapability,
)
from ..domain.errors import AdminCannotBeProtectedError, HaOwnerError, NotFoundError
from ..domain.events import (
    CpBlockAdded,
    CpBlockRemoved,
    CpGuardianAdded,
    CpGuardianRemoved,
    CpProtectionDisabled,
    CpProtectionEnabled,
    CpSpaceAgeGateChanged,
    PeerUnpaired,
)
from ..domain.space import AgeRestrictedError, SpacePermissionError
from ..domain.user import HA_INTEGRATION_TOKEN_LABEL
from ..infrastructure.event_bus import EventBus
from ..repositories.cp_repo import AbstractCpRepo
from ..repositories.user_repo import AbstractUserRepo
from ..utils.timezones import DEFAULT_TZ, local_date
from .space_member_guard import NOT_A_SPACE_MEMBER, require_seat

if TYPE_CHECKING:
    from .preferences_service import PreferencesService
    from .protection_gate import ProtectionGateMixin
    from .space_service import SpaceService

log = logging.getLogger(__name__)


_VALID_MIN_AGES: frozenset[int] = frozenset({0, 13, 16, 18})


# ─── Errors ──────────────────────────────────────────────────────────────


class ChildProtectionError(Exception):
    """Base error class."""


class GuardianRequiredError(ChildProtectionError):
    """Caller is not a guardian of the referenced minor."""


class ProtectionIncompleteError(ChildProtectionError):
    """Protection is on, but something the account shared earlier could not
    be closed yet (a retroactive hook failed). Idempotent to retry; mapped to
    422 by ``routes/base.py``."""


class UserNotFoundError(ChildProtectionError):
    """A username / user_id referenced by the request doesn't exist locally.

    Raised by ``add_guardian`` / ``enable_protection`` / ``disable_protection``
    before any DB write so a typo'd id doesn't surface as either an opaque
    ``sqlite3.IntegrityError`` (FK on ``cp_guardians.{minor,guardian}_user_id``)
    or a silent ``UPDATE … WHERE username='nope'`` no-op that still fires
    a bus event for a phantom subject. ``routes/base.py`` maps it to 404.
    """


# ─── Service ─────────────────────────────────────────────────────────────


def _age_on(dob: _date, today: _date) -> int:
    """Whole years from *dob* to *today* — ages up on the birthday.

    A 29 February birthday ages up on 1 March in non-leap years.
    """
    had_birthday = (today.month, today.day) >= (dob.month, dob.day)
    return today.year - dob.year - (0 if had_birthday else 1)


class ChildProtectionService:
    """V1 child-protection coordinator."""

    __slots__ = (
        "_bus",
        "_conv_repo",
        "_gates",
        "_household",
        "_repo",
        "_space_repo",
        "_space_service",
        "_users",
    )

    def __init__(
        self,
        repo: AbstractCpRepo,
        user_repo: AbstractUserRepo,
        bus: EventBus,
    ) -> None:
        self._repo = repo
        self._users = user_repo
        self._bus = bus
        self._space_repo = None
        self._space_service: SpaceService | None = None
        self._conv_repo = None
        #: The services that enforce §CP (one per class — a service rebuilt
        #: at startup replaces its create-time twin). They hear about a new
        #: protection or guardian block through the
        #: :class:`~socialhome.services.protection_gate.ProtectionGateMixin`
        #: hooks, so what was set up *before* reacts too (§CP.R retroactive).
        self._gates: dict[type, ProtectionGateMixin] = {}
        self._household: PreferencesService | None = None

    def register_gate(self, gate: ProtectionGateMixin) -> None:
        """Called by :meth:`ProtectionGateMixin.attach_child_protection`."""
        self._gates[type(gate)] = gate

    def attach_space_repo(self, space_repo) -> None:
        """Wire :class:`AbstractSpaceRepo` for the guardian's space views
        (``list_spaces_for_minor``) and the age-gate seat check."""
        self._space_repo = space_repo

    def attach_space_service(self, svc: SpaceService) -> None:
        """Wire :class:`SpaceService` so ``kick_from_space`` ends the
        minor's seat through the one leave path."""
        self._space_service = svc

    def attach_household_features(self, svc: PreferencesService) -> None:
        """Wire :class:`PreferencesService` so age-from-birthday checks
        count in the household's time zone (``HouseholdPreferences.tz``),
        not the server's clock.
        """
        self._household = svc

    async def _household_tz(self) -> str:
        """The household's IANA zone — UTC when it can't be read."""
        if self._household is None:
            return DEFAULT_TZ
        try:
            return (await self._household.get_household()).tz
        except Exception as exc:  # defensive — fall back to UTC
            log.warning("child protection: household tz failed: %s", exc, exc_info=True)
            return DEFAULT_TZ

    def attach_conversation_repo(self, conv_repo) -> None:
        """Wire :class:`AbstractConversationRepo` so the Parent Dashboard
        can enumerate a minor's active DM conversations + their peers.
        """
        self._conv_repo = conv_repo

    # ─── Admin ops: enable/disable protection ────────────────────────────

    async def enable_protection(
        self,
        *,
        minor_username: str,
        declared_age: int,
        actor_user_id: str,
        date_of_birth: str | None = None,
        now: datetime | None = None,
    ) -> None:
        """Mark *minor_username* as a protected minor.

        ``declared_age`` must be 0–17. When ``date_of_birth`` is supplied
        it must agree with ``declared_age`` within ±1 year, counting
        whole years up to the household-local date (``now`` in
        ``HouseholdPreferences.tz``) — a birthday arrives at the
        household's midnight, not the server's.
        """
        await self._require_admin(actor_user_id)
        subject = await self._users.get(minor_username)
        if subject is None:
            # ``cp_repo.enable_protection`` runs ``UPDATE users SET … WHERE
            # username=?`` — a typo'd username would silently affect 0 rows
            # but still emit ``CpProtectionEnabled``, telling subscribers a
            # phantom user is now a minor. Fail loudly instead.
            raise UserNotFoundError(minor_username)
        if subject.is_admin:
            # A protected account is not an admin (migration 0167): it could
            # lift its own protection. The last admin can't be demoted, so a
            # household never protects its way out of having one.
            raise AdminCannotBeProtectedError()
        if await self._users.holds_live_token(
            subject.user_id, HA_INTEGRATION_TOKEN_LABEL
        ):
            # The HA owner (even demoted): protection revokes personal API
            # tokens, and the HA integration's would be gone for good — the
            # one-off bootstrap never mints it again.
            raise HaOwnerError("The Home Assistant owner can't be protected.")
        if not (0 <= declared_age <= 17):
            raise ValueError("declared_age must be 0–17 for a minor account")
        if date_of_birth:
            try:
                dob = _date.fromisoformat(date_of_birth)
            except ValueError as exc:
                raise ValueError(f"Invalid date_of_birth format: {exc}") from exc
            instant = now or datetime.now(UTC)
            today = local_date(instant, await self._household_tz())
            age_from_dob = _age_on(dob, today)
            if abs(age_from_dob - declared_age) > 1:
                raise ValueError(
                    f"declared_age ({declared_age}) inconsistent with "
                    f"date_of_birth (computed {age_from_dob})"
                )

        # A protected account is nobody's guardian: the flag's trigger
        # (migration 0165) ends those links, and each child hears of it.
        looked_after = await self._repo.list_minors_for_guardian(subject.user_id)
        await self._repo.enable_protection(
            minor_username=minor_username,
            declared_age=declared_age,
            date_of_birth=date_of_birth,
        )
        await self._publish_guardians_removed(
            (child, subject.user_id) for child in looked_after
        )
        minor = await self._users.get(minor_username)
        failed: list[str] = []
        if minor is not None:
            minor_id = minor.user_id
            failed = await self._run_gates(
                "account_protected",
                lambda gate: gate.on_account_protected(minor_id),
            )
            # Existing pairs keep what they see (owner 2026-12-03): the repo
            # allowed her on every confirmed pair without a switch. Any
            # household the DM rule refuses her now (a hide an admin set, a
            # pair that isn't manual) is stepped out of — DM groups, app
            # tables, live calls — through the one refusal path a hide or an
            # unpair takes.
            failed += await self._refuse_for(minor_id)
        await self._bus.publish(
            CpProtectionEnabled(
                minor_username=minor_username,
                declared_age=declared_age,
            )
        )
        if failed:
            # Protection itself is on and every surface refuses new use, but
            # something set up earlier may still be live — the admin retries
            # (each hook is idempotent). Which ones failed is in the log.
            raise ProtectionIncompleteError(
                "Protection is on, but some earlier sharing could not be "
                "turned off yet. Try again."
            )

    async def disable_protection(
        self,
        *,
        minor_username: str,
        actor_user_id: str,
    ) -> None:
        await self._require_admin(actor_user_id)
        minor = await self._users.get(minor_username)
        if minor is None:
            raise UserNotFoundError(minor_username)
        # Every household a block covers now — none of them is once the
        # account is no longer protected.
        covered = await self._covered_households(minor.user_id)
        # Lifting protection ends every guardian's rights over the account
        # (the flag's trigger, migration 0165, drops the links): turning it
        # on again starts with no guardian until an admin picks them.
        guardians = await self._repo.list_guardians(minor.user_id)
        await self._repo.disable_protection(minor_username)
        await self._bus.publish(
            CpProtectionDisabled(
                minor_username=minor_username,
            )
        )
        await self._publish_guardians_removed(
            (minor.user_id, guardian) for guardian in guardians
        )
        await self._lift(minor.user_id, covered)

    # ─── Guardians ───────────────────────────────────────────────────────

    async def add_guardian(
        self,
        *,
        minor_user_id: str,
        guardian_user_id: str,
        actor_user_id: str,
    ) -> None:
        await self._require_admin(actor_user_id)
        if minor_user_id == guardian_user_id:
            raise ValueError("A user cannot be their own guardian")
        # ``cp_guardians.{minor,guardian}_user_id`` both REFERENCE
        # ``users(user_id)`` — without these prechecks a typo'd id from
        # the URL path would surface as a generic ``sqlite3.IntegrityError``
        # 500. ``INSERT OR IGNORE`` covers UNIQUE/CHECK/NOT NULL but not FK.
        if await self._users.get_by_user_id(minor_user_id) is None:
            raise UserNotFoundError(minor_user_id)
        guardian = await self._users.get_by_user_id(guardian_user_id)
        if guardian is None:
            raise UserNotFoundError(guardian_user_id)
        if not guardian.is_active():
            raise ValueError("Only an active person can be a guardian")
        # A guardian is an unprotected person of a protected account: a
        # link to an adult would hand its holder the adult's DM list, spaces
        # and audit log. Migration 0165 holds the same rule in the database.
        if not await self.is_protected(minor_user_id):
            raise ValueError("Only a protected account can have a guardian")
        if await self.is_protected(guardian_user_id):
            raise ValueError("A protected account cannot be a guardian")
        await self._repo.add_guardian(
            minor_user_id=minor_user_id,
            guardian_user_id=guardian_user_id,
            granted_by=actor_user_id,
        )
        await self._bus.publish(
            CpGuardianAdded(
                minor_user_id=minor_user_id,
                guardian_user_id=guardian_user_id,
            )
        )

    async def remove_guardian(
        self,
        *,
        minor_user_id: str,
        guardian_user_id: str,
        actor_user_id: str,
    ) -> None:
        await self._require_admin(actor_user_id)
        await self._repo.remove_guardian(
            minor_user_id=minor_user_id,
            guardian_user_id=guardian_user_id,
        )
        await self._bus.publish(
            CpGuardianRemoved(
                minor_user_id=minor_user_id,
                guardian_user_id=guardian_user_id,
            )
        )

    async def _publish_guardians_removed(
        self, links: Iterable[tuple[str, str]]
    ) -> None:
        """Tell each guardian whose link to a child ended without
        :meth:`remove_guardian` (their Parent Control list changes)."""
        for minor_user_id, guardian_user_id in links:
            await self._bus.publish(
                CpGuardianRemoved(
                    minor_user_id=minor_user_id,
                    guardian_user_id=guardian_user_id,
                )
            )

    async def list_guardians(self, minor_user_id: str) -> list[str]:
        return await self._repo.list_guardians(minor_user_id)

    async def list_minors_for_guardian(self, guardian_user_id: str) -> list[str]:
        return await self._repo.list_minors_for_guardian(guardian_user_id)

    async def list_guardians_for(
        self, minor_user_id: str, *, actor_user_id: str
    ) -> list[str]:
        """``GET /api/cp/users/{minor_id}/guardians``: the account itself,
        one of its guardians, or a household admin (the §CP admin rule)."""
        if not (
            actor_user_id == minor_user_id
            or await self._repo.is_guardian_of(actor_user_id, minor_user_id)
            or await self._is_household_admin(actor_user_id)
        ):
            raise GuardianRequiredError("forbidden")
        return await self._repo.list_guardians(minor_user_id)

    async def list_minors_for(
        self, guardian_user_id: str, *, actor_user_id: str
    ) -> list[str]:
        """``GET /api/cp/minors``: one's own list, or — for a household
        admin — another guardian's."""
        if actor_user_id != guardian_user_id and not await self._is_household_admin(
            actor_user_id
        ):
            raise GuardianRequiredError("admin required")
        return await self._repo.list_minors_for_guardian(guardian_user_id)

    async def is_guardian_of(
        self,
        guardian_user_id: str,
        minor_user_id: str,
    ) -> bool:
        return await self._repo.is_guardian_of(guardian_user_id, minor_user_id)

    # ─── Per-minor user blocks (§CP.F2) ──────────────────────────────────

    async def block_user_for_minor(
        self,
        *,
        minor_user_id: str,
        blocked_user_id: str,
        guardian_user_id: str,
    ) -> None:
        await self._require_guardian(guardian_user_id, minor_user_id)
        await self._repo.block_user(
            minor_user_id=minor_user_id,
            blocked_user_id=blocked_user_id,
            blocked_by=guardian_user_id,
        )
        await self.record_action(
            minor_id=minor_user_id,
            guardian_id=guardian_user_id,
            action="block_user",
            detail={"blocked_user_id": blocked_user_id},
        )
        await self._bus.publish(
            CpBlockAdded(
                minor_user_id=minor_user_id,
                blocked_user_id=blocked_user_id,
            )
        )
        await self._run_gates(
            "guardian_block",
            lambda gate: gate.on_guardian_block(minor_user_id, blocked_user_id),
        )
        # §CP.F2: the minor leaves every space the blocked person also sits
        # in — each through the one leave path (the host and every member
        # household learn of it). A failure is logged and never blocks the
        # block itself, nor the other spaces.
        # Only of a protected minor. Lifting protection ends the
        # guardianship (migration 0165), so this is belt and braces.
        if self._space_service is None or not await self._repo.is_minor(minor_user_id):
            return
        for space_id in await self._repo.list_spaces_shared_with(
            minor_user_id=minor_user_id, blocked_user_id=blocked_user_id
        ):
            try:
                await self._space_service.leave_for(
                    space_id, user_id=minor_user_id, actor_user_id=guardian_user_id
                )
            except SpacePermissionError:
                # The minor owns that space: ownership is transferred first.
                log.info("CP.F2: %s owns space %s; not left", minor_user_id, space_id)
            except Exception:
                log.exception(
                    "CP.F2: %s could not leave space %s", minor_user_id, space_id
                )

    async def list_blocks_for_minor(
        self,
        *,
        minor_user_id: str,
        actor_user_id: str,
    ) -> list[dict]:
        """Return the block list for *minor_user_id*.

        Callable by the assigned guardian or a household admin (§CP.A2).
        """
        await self._require_guardian_or_admin(actor_user_id, minor_user_id)
        return await self._repo.list_blocks_for_minor(minor_user_id)

    async def list_spaces_for_minor(
        self,
        *,
        minor_user_id: str,
        actor_user_id: str,
    ) -> list[dict]:
        """Return every space *minor_user_id* is currently a member of.

        Guardian-or-admin only. Powers the Parent Dashboard's per-minor
        "Joined spaces" list + the per-space kick action.
        """
        await self._require_guardian_or_admin(actor_user_id, minor_user_id)
        if self._space_repo is None:
            return []
        spaces = await self._space_repo.list_for_user(minor_user_id)
        return [
            {
                "id": s.id,
                "name": s.name,
                "emoji": s.emoji,
                "space_type": s.space_type.value,
            }
            for s in spaces
        ]

    async def list_conversations_for_minor(
        self,
        *,
        minor_user_id: str,
        actor_user_id: str,
    ) -> list[dict]:
        """Return every DM conversation the minor actively participates in.

        Guardian-or-admin only. Feeds the Parent Dashboard's "Active
        conversations" panel so a guardian can spot inappropriate threads
        at a glance. Returns conversation rows (not messages) — opening
        a thread is still an explicit guardian action.
        """
        await self._require_guardian_or_admin(actor_user_id, minor_user_id)
        user = await self._users.get_by_user_id(minor_user_id)
        if user is None or self._conv_repo is None:
            return []
        convs = await self._conv_repo.list_for_user(user.username)
        return [
            {
                "id": c.id,
                "type": c.type.value,
                "name": c.name,
                "last_message_at": c.last_message_at,
            }
            for c in convs
        ]

    async def list_dm_contacts_for_minor(
        self,
        *,
        minor_user_id: str,
        actor_user_id: str,
    ) -> list[dict]:
        """Return every distinct peer the minor is in a DM with.

        Guardian-or-admin only. Pulls the member list of each active
        conversation, deduplicates the minor out, and returns one row per
        peer username. Used by the Parent Dashboard's "Chats with" pane.
        """
        await self._require_guardian_or_admin(actor_user_id, minor_user_id)
        user = await self._users.get_by_user_id(minor_user_id)
        if user is None or self._conv_repo is None:
            return []
        convs = await self._conv_repo.list_for_user(user.username)
        seen: set[str] = set()
        contacts: list[dict] = []
        for c in convs:
            members = await self._conv_repo.list_members(c.id)
            for m in members:
                if m.username == user.username or m.username in seen:
                    continue
                seen.add(m.username)
                contacts.append(
                    {
                        "username": m.username,
                        "conversation_id": c.id,
                    }
                )
        return contacts

    async def _require_guardian_or_admin(
        self,
        actor_user_id: str,
        minor_user_id: str,
    ) -> None:
        """A guardian of *minor_user_id*, or a household admin — and only
        while the account is protected: an admin's reach over a person's
        DMs, spaces, blocks and audit trails ends with the protection, as
        a guardian's does (Fable review). The admin reach is an
        unprotected admin's: a protected admin has none over their own
        account or another child's (a guardian is never protected, 0165)."""
        if not await self.is_protected(minor_user_id):
            raise GuardianRequiredError("not a protected account")
        if await self._repo.is_guardian_of(actor_user_id, minor_user_id):
            return
        if await self._is_household_admin(actor_user_id):
            return
        raise GuardianRequiredError(
            "caller must be a guardian of this minor",
        )

    async def unblock_user_for_minor(
        self,
        *,
        minor_user_id: str,
        blocked_user_id: str,
        guardian_user_id: str,
    ) -> None:
        """Remove a guardian block. A guardian of the account, or an
        unprotected household admin while it is protected: a block outlives a lift and
        counts again on re-protection, but the lift ended every guardianship
        (migration 0165), so without the admin nobody could remove it until
        a guardian is assigned again. Adding a block stays guardian-only —
        it restricts the account. *guardian_user_id* is the actor, audited
        as such."""
        await self._require_guardian_or_admin(guardian_user_id, minor_user_id)
        home = await self._users.get_instance_for_user(blocked_user_id)
        covered = (
            frozenset({home})
            if home and await self.guardian_blocks_household(minor_user_id, home)
            else frozenset()
        )
        await self._repo.unblock_user(
            minor_user_id=minor_user_id,
            blocked_user_id=blocked_user_id,
        )
        await self.record_action(
            minor_id=minor_user_id,
            guardian_id=guardian_user_id,
            action="unblock_user",
            detail={"blocked_user_id": blocked_user_id},
        )
        await self._bus.publish(
            CpBlockRemoved(
                minor_user_id=minor_user_id,
                blocked_user_id=blocked_user_id,
            )
        )
        # Another block may still name someone homed there.
        lifted = frozenset(
            [
                h
                for h in covered
                if not await self.guardian_blocks_household(minor_user_id, h)
            ]
        )
        await self._lift(minor_user_id, lifted)

    # ─── Guardian-scoped space control (spec §CP) ────────────────────────

    async def kick_from_space(
        self,
        *,
        minor_user_id: str,
        space_id: str,
        guardian_user_id: str,
    ) -> bool:
        """Remove a minor from a specific space as the guardian.

        Only a guardian of THIS minor may (:class:`GuardianRequiredError`
        otherwise). The seat ends as the minor's own leave
        (:meth:`SpaceService.leave_for`): the host and every member
        household learn of it, and the household leaves the space when the
        minor was its last person there. Returns ``True`` when a seat
        ended, ``False`` when the minor held none.

        Only while the person IS a protected minor (lifting protection also
        ends the guardianship, migration 0165, so this is belt and braces).
        The guardian's action is audited even when a later step of the
        leave fails.
        """
        await self._require_guardian(guardian_user_id, minor_user_id)
        if not await self._repo.is_minor(minor_user_id):
            raise GuardianRequiredError(
                f"User {minor_user_id!r} is not a protected minor"
            )
        if self._space_service is None or self._space_repo is None:
            raise RuntimeError("space_service not attached")
        if await self._space_repo.get_member(space_id, minor_user_id) is None:
            return False
        try:
            ended = await self._space_service.leave_for(
                space_id, user_id=minor_user_id, actor_user_id=guardian_user_id
            )
        except SpacePermissionError, NotFoundError:
            raise  # refused before anything ended (an owner seat, no space)
        except Exception:
            await self._audit_kick(minor_user_id, guardian_user_id, space_id)
            raise
        await self._audit_kick(minor_user_id, guardian_user_id, space_id)
        return ended

    async def _audit_kick(
        self, minor_user_id: str, guardian_user_id: str, space_id: str
    ) -> None:
        await self.record_action(
            minor_id=minor_user_id,
            guardian_id=guardian_user_id,
            action="kick_from_space",
            detail={"space_id": space_id},
        )

    # ─── Guardian audit log (§CP, §25.8 business logic) ──────────────────

    async def record_action(
        self,
        *,
        minor_id: str,
        guardian_id: str,
        action: str,
        detail: dict | None = None,
    ) -> None:
        """Persist a guardian action to ``guardian_audit_log``.

        Used internally by guardian-privileged operations so a minor's
        admins can audit who did what.
        """
        await self._repo.append_audit(
            minor_id=minor_id,
            guardian_id=guardian_id,
            action=action,
            detail=detail,
        )

    async def list_audit_log(
        self,
        minor_user_id: str,
        *,
        limit: int = 50,
    ) -> list[dict]:
        """Recent guardian actions for a minor, newest first."""
        return await self._repo.list_audit_log(minor_user_id, limit=limit)

    async def get_audit_log(
        self,
        minor_user_id: str,
        requester_user_id: str,
        *,
        limit: int = 50,
    ) -> list[dict]:
        """Audit-log accessor with ACL — guardians or admins only."""
        await self._require_guardian_or_admin(requester_user_id, minor_user_id)
        return await self.list_audit_log(minor_user_id, limit=limit)

    # ── Membership audit ──────────────────────────────────────────────

    async def record_membership_change(
        self,
        *,
        user_id: str,
        space_id: str,
        action: str,
        actor_id: str,
    ) -> None:
        """Append to ``minor_space_memberships_audit`` iff ``user_id``
        is a minor.

        No-op when the user doesn't have child-protection enabled —
        the audit trail only needs to track CP-covered users. Silent
        return keeps the call site in :class:`SpaceService` simple
        (fire-and-forget).

        ``action`` must be one of ``"joined"``, ``"removed"``, or
        ``"blocked"`` — enforced by the table's CHECK constraint.
        """
        if action not in ("joined", "removed", "blocked"):
            raise ValueError(f"invalid membership action: {action!r}")
        if not await self._repo.is_minor(user_id):
            return
        await self._repo.append_membership_audit(
            minor_user_id=user_id,
            space_id=space_id,
            action=action,
            actor_id=actor_id,
        )

    async def get_membership_audit(
        self,
        minor_user_id: str,
        requester_user_id: str,
        *,
        limit: int = 50,
    ) -> list[dict]:
        """Guardian-or-admin-gated read of the membership audit trail.

        Raises :class:`GuardianRequiredError` for any other caller.
        """
        await self._require_guardian_or_admin(requester_user_id, minor_user_id)
        return await self._repo.list_membership_audit(minor_user_id, limit=limit)

    async def is_blocked_for_minor(
        self,
        minor_user_id: str,
        other_user_id: str,
    ) -> bool:
        return await self._repo.is_blocked_for_minor(
            minor_user_id,
            other_user_id,
        )

    async def is_guardian_blocked(self, user_a: str, user_b: str) -> bool:
        """§CP.F2 — whether a guardian block separates *user_a* and *user_b*.

        Symmetric, like a personal block: the protected account can't reach
        the blocked person and the blocked person can't reach it. Counts only
        while the account is protected. Local or remote ids alike.
        """
        if not user_a or not user_b or user_a == user_b:
            return False
        return await self._repo.is_blocked_pair(user_a, user_b)

    async def guardian_blocks_household(
        self, user_id: str | None, instance_id: str
    ) -> bool:
        """Whether a guardian block of *user_id* (protected) — or, with
        ``user_id=None``, of any protected account here — names someone
        homed on the household *instance_id*."""
        if not instance_id:
            return False
        return await self._repo.blocks_someone_homed_on(
            instance_id, minor_user_id=user_id
        )

    async def on_remote_user_placed(self, user_id: str) -> None:
        """A remote user just got a ``remote_users`` row (first seen, or
        again after a re-pair). A guardian block on them only covers their
        household from now on, so the blocks' hooks run as if just added —
        the household gets the protected account's name only, its status
        cleared and its online state offline (§CP.F2). Fail-soft."""
        if not user_id:
            return
        for minor_user_id in sorted(await self._repo.list_block_counterparts(user_id)):
            if not await self._repo.is_blocked_for_minor(minor_user_id, user_id):
                continue
            await self._run_gates(
                "guardian_block",
                lambda gate, m=minor_user_id: gate.on_guardian_block(m, user_id),
            )

    async def guardian_block_counterparts(self, user_id: str) -> frozenset[str]:
        """Everyone a guardian block separates from *user_id* (either way)."""
        if not user_id:
            return frozenset()
        return await self._repo.list_block_counterparts(user_id)

    # ─── Space age gate ──────────────────────────────────────────────────

    async def update_space_age_gate(
        self,
        space_id: str,
        *,
        min_age: int,
        actor_user_id: str,
    ) -> None:
        """Set a space's ``min_age``. Admin-only."""
        await self._require_admin(actor_user_id)
        if min_age not in _VALID_MIN_AGES:
            raise ValueError(f"min_age must be one of {sorted(_VALID_MIN_AGES)}")
        # Confirm the space exists so we don't silently swallow typos.
        if not await self._repo.space_exists(space_id):
            raise NotFoundError(f"space {space_id!r} not found")
        await self._repo.update_space_age_gate(space_id=space_id, min_age=min_age)
        await self._bus.publish(
            CpSpaceAgeGateChanged(space_id=space_id, min_age=min_age)
        )

    async def get_space_age_gate(self, space_id: str) -> dict:
        return await self._repo.get_space_age_gate(space_id)

    async def read_space_age_gate(self, space_id: str, *, actor_user_id: str) -> dict:
        """``GET /api/cp/spaces/{id}/age-gate``: a household admin (who
        sets it and lists every space anyway) or someone with a seat in the
        space reads its ``min_age``. Anyone else gets the space gate's 403
        ``Not a space member.`` — for a real id and an unknown one alike, so
        the route is no oracle for which spaces exist or how they are
        gated."""
        if not await self._is_household_admin(actor_user_id):
            if self._space_repo is None:
                raise SpacePermissionError(NOT_A_SPACE_MEMBER)
            await require_seat(self._space_repo, space_id, actor_user_id)
        return await self._repo.get_space_age_gate(space_id)

    async def list_protection_status(self, *, actor_user_id: str) -> list[dict]:
        """Admin-only: protection status for every household user.

        Powers the admin Child-Protection panel's "Protected" column.
        ``is_minor`` / ``declared_age`` are stripped from ``/api/users``
        (``SENSITIVE_FIELDS``), so the panel can't learn protection state
        there — this admin-gated endpoint is the dedicated source.
        """
        await self._require_admin(actor_user_id)
        return await self._repo.list_protection_status()

    async def is_age_allowed(self, user_id: str, min_age: int) -> bool:
        """§CP.F1 core check — may *user_id* access content gated at
        *min_age*?

        ``True`` for everyone when ``min_age <= 0``; ``True`` for any user
        without child-protection enabled; otherwise ``True`` iff their
        ``declared_age >= min_age``. Use this when the gate value is known
        directly (e.g. from a federated ``space_meta`` snapshot before the
        local stub row exists). :meth:`check_space_age_gate` is the
        space-row-backed variant that raises.
        """
        if min_age <= 0:
            return True
        protection = await self._repo.get_user_protection(user_id)
        if protection is None or not protection["child_protection_enabled"]:
            return True
        return int(protection["declared_age"] or 0) >= min_age

    async def check_space_age_gate(
        self,
        space_id: str,
        user_id: str,
    ) -> None:
        """§CP.F1 enforcement — call before adding a member to a space.

        Raises :class:`SpacePermissionError` when a protected minor's
        ``declared_age`` is below the space's ``min_age``. No-op for
        non-protected users.
        """
        gate = await self.get_space_age_gate(space_id)
        min_age = int(gate["min_age"] or 0)
        if not await self.is_age_allowed(user_id, min_age):
            raise AgeRestrictedError(min_age)

    # ─── Protected-account restrictions (§CP.R) ──────────────────────────

    async def is_protected(self, user_id: str) -> bool:
        """``True`` iff *user_id* is a local user under child protection."""
        protection = await self._repo.get_user_protection(user_id)
        return bool(protection and protection["child_protection_enabled"])

    async def restrictions_for(self, user_id: str) -> tuple[ProtectedCapability, ...]:
        """The surfaces *user_id* may not use — empty when unprotected."""
        if await self.is_protected(user_id):
            return PROTECTED_ACCOUNT_RESTRICTIONS
        return ()

    async def is_restricted(
        self,
        user_id: str,
        capability: ProtectedCapability,
    ) -> bool:
        """Whether *capability* is off-limits for *user_id* (§CP.R)."""
        return capability in await self.restrictions_for(user_id)

    async def require_unrestricted(
        self,
        user_id: str,
        capability: ProtectedCapability,
    ) -> None:
        """§CP.R enforcement hook — raise :class:`AccountProtectedError`
        when *user_id* is protected and *capability* is restricted."""
        if await self.is_restricted(user_id, capability):
            raise AccountProtectedError(capability)

    async def protection_summary_for_self(self, user_id: str) -> dict:
        """What a user may learn about their *own* protection.

        ``{protected, restrictions, guardians}`` — the restricted surfaces
        and who to ask. Deliberately omits ``is_minor`` / ``declared_age`` /
        ``date_of_birth`` (``SENSITIVE_FIELDS``): the account learns *what*
        is limited, never the age the household recorded.
        """
        restrictions = await self.restrictions_for(user_id)
        if not restrictions:
            return {"protected": False, "restrictions": [], "guardians": []}
        guardians: list[dict] = []
        for guardian_id in await self._repo.list_guardians(user_id):
            guardian = await self._users.get_by_user_id(guardian_id)
            if guardian is None:
                continue
            guardians.append(
                {
                    "user_id": guardian.user_id,
                    "username": guardian.username,
                    "display_name": guardian.display_name,
                }
            )
        return {
            "protected": True,
            "restrictions": [c.value for c in restrictions],
            "guardians": guardians,
        }

    # ─── DM enforcement (§CP.F3) ─────────────────────────────────────────

    async def is_dm_allowed(
        self,
        *,
        sender_user_id: str,
        target_instance_id: str | None,
    ) -> bool:
        """True iff a protected account may message people of the target
        household (and they it).

        Owner rule 2026-12-02: protected accounts can get DMs from
        connected households that are allowed to see them. So a
        cross-household DM needs a confirmed pair (``source='manual'``)
        that the account is not hidden from — the per-pair visibility
        (``peer_user_visibility``) the admin sets is the household's
        consent. How the pair came about (QR or the §11 trust relay) does
        not matter. Fails closed: an unknown household — an empty
        ``target_instance_id`` included (a relayed event naming none) — is
        refused. Only ``None`` means our own household (a local DM): that,
        and adults, are always allowed.

        The one rule for whether a protected account may send to a
        household: DMs, app invites and personal-calendar invite answers
        all ask it (through ``ProtectionGateMixin._may_message_household``).
        """
        protection = await self._repo.get_user_protection(sender_user_id)
        if protection is None or not protection["child_protection_enabled"]:
            return True
        if target_instance_id is None:
            return True
        if not target_instance_id:
            return False
        info = await self._repo.get_remote_instance_status(
            target_instance_id, user_id=sender_user_id
        )
        if info is None:
            return False
        return (
            info["status"] == "confirmed"
            and info["source"] == "manual"
            and bool(info["visible"])
        )

    async def dm_refused_senders(
        self, reader_user_id: str, sender_user_ids: Iterable[str]
    ) -> frozenset[str]:
        """Of *sender_user_ids*, the people of other households the DM rule
        (:meth:`is_dm_allowed`) refuses the protected *reader_user_id* — what
        a person-made conversation never shows her (their messages, their
        reactions, the unread count over them). None for anyone else and
        for the reader's own household. One rule read per household; a
        sender homed nowhere we know is refused (fail closed)."""
        if not await self.is_protected(reader_user_id):
            return frozenset()
        allowed: dict[str, bool] = {}
        refused: set[str] = set()
        for sender in sender_user_ids:
            if await self._users.get_by_user_id(sender) is not None:
                continue  # one of ours
            home = await self._users.get_instance_for_user(sender)
            if not home:
                refused.add(sender)
                continue
            if home not in allowed:
                allowed[home] = await self.is_dm_allowed(
                    sender_user_id=reader_user_id, target_instance_id=home
                )
            if not allowed[home]:
                refused.add(sender)
        return frozenset(refused)

    async def households_refused(self, user_ids: Iterable[str]) -> None:
        """A household may have just become one the DM rule refuses for
        *user_ids* (the admin hid them from it, or the pairing ended): every
        gate steps each protected account among them out of what still
        seats such a household (:meth:`ProtectionGateMixin.on_households_refused`).
        Adults are skipped.

        Every hook is idempotent, so running this again retries a step-out
        that failed — and heals a seat that escaped an earlier one (the
        admin re-sending a hide does exactly that). A failed gate is logged
        by :meth:`_run_gates` and raised as :class:`ProtectionIncompleteError`
        once every account was tried, as :meth:`enable_protection` does."""
        failed: list[str] = []
        for user_id in user_ids:
            if await self.is_protected(user_id):
                failed += await self._refuse_for(user_id)
        if failed:
            raise ProtectionIncompleteError(
                "Hidden, but some groups or calls could not be left yet. Try again."
            )

    async def _refuse_for(self, user_id: str) -> list[str]:
        return await self._run_gates(
            "households_refused",
            lambda gate: gate.on_households_refused(user_id),
        )

    def wire(self) -> None:
        """Subscribe to :class:`PeerUnpaired`: an ended pairing is a
        household the DM rule now refuses for every protected account."""
        self._bus.subscribe(PeerUnpaired, self._on_peer_unpaired)

    async def _on_peer_unpaired(self, event: PeerUnpaired) -> None:
        await self._refuse_for_every_protected(
            f"the unpaired household {event.instance_id}"
        )

    async def reconcile_on_startup(self) -> None:
        """At every start, step each protected account out of what seats a
        household the DM rule refuses it (review A1) — a hide an admin set
        before the update, or a pair that isn't manual, refused since the
        upgrade yet never stepped out of (existing pairs otherwise keep what
        they see: migration 0167 allowed her there). Idempotent, so it is a standing reconcile rather
        than a one-time heal — it also retries a step-out that failed."""
        await self._refuse_for_every_protected("a household it may not exchange with")

    async def _refuse_for_every_protected(self, what: str) -> None:
        # ``is_minor`` is ``child_protection_enabled`` — already the filter
        # :meth:`households_refused` would re-read per account.
        # Nobody to answer here: a failure is a WARNING; the next start,
        # unpair or hide retries (every hook is idempotent).
        for row in await self._repo.list_protection_status():
            if row["is_minor"] and await self._refuse_for(str(row["user_id"])):
                log.warning(
                    "§CP.F3: %s could not step out of everything seating %s",
                    row["user_id"],
                    what,
                )

    # ─── Internals ────────────────────────────────────────────────────────

    async def _covered_households(self, minor_user_id: str) -> frozenset[str]:
        """The households *minor_user_id*'s guardian blocks cover right now
        (someone blocked is homed there, and the account is protected)."""
        homes: set[str] = set()
        for row in await self._repo.list_blocks_for_minor(minor_user_id):
            home = await self._users.get_instance_for_user(str(row["blocked_user_id"]))
            if (
                home
                and home not in homes
                and await self.guardian_blocks_household(minor_user_id, home)
            ):
                homes.add(home)
        return frozenset(homes)

    async def _lift(self, minor_user_id: str, instance_ids: frozenset[str]) -> None:
        """Tell every gate the blocks no longer cover *instance_ids*, so they
        get back what was kept from them (§CP.F2). Failures are logged by
        :meth:`_run_gates`; the unblock itself already stands."""
        if not instance_ids:
            return
        await self._run_gates(
            "guardian_block_lifted",
            lambda gate: gate.on_guardian_block_lifted(minor_user_id, instance_ids),
        )

    async def _run_gates(self, hook: str, call) -> list[str]:
        """Run one hook on every registered gate. A failing gate is logged
        (ids only) and named in the result; the others still run."""
        failed: list[str] = []
        for gate in list(self._gates.values()):
            try:
                await call(gate)
            except Exception as exc:
                failed.append(type(gate).__name__)
                log.warning(
                    "§CP %s hook failed in %s: %s",
                    hook,
                    type(gate).__name__,
                    exc,
                    exc_info=True,
                )
        return failed

    async def _is_household_admin(self, user_id: str) -> bool:
        """The one admin rule of §CP: an active admin who is not a protected
        account. A protected admin can't lift their own protection (and with
        it the blocks their guardians set), pick their guardians or reach
        another child (Fable review)."""
        return await self._repo.is_admin(user_id) and not await self.is_protected(
            user_id
        )

    async def _require_admin(self, user_id: str) -> None:
        if not await self._is_household_admin(user_id):
            raise SpacePermissionError("Only household admins may perform this action")

    async def _require_guardian(
        self,
        guardian_user_id: str,
        minor_user_id: str,
    ) -> None:
        if not await self.is_guardian_of(guardian_user_id, minor_user_id):
            raise GuardianRequiredError(
                f"User {guardian_user_id!r} is not a guardian of {minor_user_id!r}"
            )
