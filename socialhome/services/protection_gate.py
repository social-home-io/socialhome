"""Protected-account guard mixin (§CP.R).

Every service that owns a surface a protected account may not use
(bazaar, public spaces, public moments, public highlight links, API
tokens, calendar feeds) runs the same check before acting::

    await self._require_unrestricted(user_id, ProtectedCapability.BAZAAR)

The rule itself lives in
:meth:`ChildProtectionService.require_unrestricted`; this mixin owns the
shared wiring (``attach_child_protection``) and the call, so each
consumer is one line at the write path instead of a copy of the lookup.

Behaviour-only (``__slots__ = ()``): the consumer declares
``_child_protection`` in its own ``__slots__`` and sets it to ``None`` in
``__init__``, so the mixin composes with other slotted mixins
(``SpaceMemberGuardMixin``, ``BusPublisherMixin``). Production always
wires the service in ``app.py``; the ``None`` branch only serves unit
tests that construct a service in isolation, matching the long-standing
``SpaceService`` age-gate hook.

The same wiring carries the guardian-block reads (§CP.F2) —
:meth:`_guardian_blocked` / :meth:`_guardian_block_counterparts` — and two
hooks :class:`ChildProtectionService` calls on every attached service, so
what was set up *before* a change reacts too:

* :meth:`on_account_protected` — the account just became protected: revoke
  or close what it shared earlier (tokens, public links, listings…).
* :meth:`on_guardian_block` — a guardian just blocked someone for the
  account: step out of what the two still share.
* :meth:`on_guardian_block_lifted` — households a block kept things from
  are no longer covered (the block was removed, or protection turned off):
  send them what they were kept from.
* :meth:`on_households_refused` — a household the protected account could
  message is now one the DM rule (§CP.F3) refuses (the admin hid the
  account from it, the pairing ended, or protection was just turned on —
  which drops every allow): step out of what still seats it.

All default to no-ops; a service overrides the ones it owns.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from ..domain.child_protection import ProtectedCapability

if TYPE_CHECKING:
    from ..repositories.conversation_repo import AbstractConversationRepo
    from .child_protection_service import ChildProtectionService


class ProtectionGateMixin:
    """Mixin: refuse restricted surfaces for protected accounts."""

    __slots__ = ()

    _child_protection: ChildProtectionService | None

    def attach_child_protection(
        self, child_protection_service: ChildProtectionService
    ) -> None:
        """Wire :class:`ChildProtectionService` for the §CP hooks."""
        # The slot lives on the consumer (see module docstring); mypy only
        # sees this class's empty ``__slots__``.
        self._child_protection = child_protection_service  # type: ignore[misc]
        if child_protection_service is not None:
            child_protection_service.register_gate(self)

    async def on_account_protected(self, user_id: str) -> None:
        """Hook: *user_id* just became a protected account (no-op here)."""

    async def on_guardian_block(self, minor_user_id: str, blocked_user_id: str) -> None:
        """Hook: a guardian blocked *blocked_user_id* for *minor_user_id*."""

    async def on_guardian_block_lifted(
        self, minor_user_id: str, instance_ids: frozenset[str]
    ) -> None:
        """Hook: *minor_user_id*'s guardian blocks no longer cover the
        households *instance_ids* (no-op here)."""

    async def on_households_refused(self, user_id: str) -> None:
        """Hook: the DM rule (§CP.F3) may now refuse a household the
        protected *user_id* could message before (no-op here)."""

    async def _is_protected(self, user_id: str) -> bool:
        """Whether *user_id* is a protected account."""
        if self._child_protection is None:
            return False
        return await self._child_protection.is_protected(user_id)

    async def _guardian_blocked(self, user_a: str, user_b: str) -> bool:
        """Whether a guardian block separates the two users (§CP.F2)."""
        if self._child_protection is None:
            return False
        return await self._child_protection.is_guardian_blocked(user_a, user_b)

    async def _guardian_blocks_household(
        self, user_id: str | None, instance_id: str
    ) -> bool:
        """Whether a guardian block of *user_id* (``None``: of any protected
        account here) names someone homed on *instance_id*."""
        if self._child_protection is None:
            return False
        return await self._child_protection.guardian_blocks_household(
            user_id, instance_id
        )

    async def _may_message_household(
        self, user_id: str, instance_id: str | None
    ) -> bool:
        """Whether *user_id* may message people of *instance_id* — the DM
        rule (§CP.F3): a protected account only reaches confirmed paired
        households it is not hidden from (the per-pair visibility).
        Everyone else: always. ``None`` is our own household; an empty or
        unknown household is refused for a protected account (fail
        closed) — never pass ``""`` to mean a local person."""
        if self._child_protection is None:
            return True
        return await self._child_protection.is_dm_allowed(
            sender_user_id=user_id, target_instance_id=instance_id
        )

    async def _may_exchange(
        self, local_user_id: str, remote_user_id: str, household: str | None
    ) -> bool:
        """Whether something personal (a calendar invite, its answer) may
        pass between *local_user_id* and *remote_user_id* of *household*:
        the DM rule (§CP.F3, :meth:`_may_message_household`) for a protected
        local account, and no guardian block between the two (§CP.F2).
        Owner 2026-12-01: one rule for sending holds on the way in too.
        *household* follows :meth:`_may_message_household`: ``None`` is
        ours, ``""`` (a household nobody named) is refused for her."""
        return await self._may_message_household(
            local_user_id, household
        ) and not await self._guardian_blocked(local_user_id, remote_user_id)

    async def _dm_refused_senders(
        self, reader_user_id: str, senders: set[str] | frozenset[str]
    ) -> frozenset[str]:
        """Of *senders*, those of households the DM rule (§CP.F3) refuses
        the protected *reader_user_id*; none for anyone else."""
        if self._child_protection is None or not senders:
            return frozenset()
        return await self._child_protection.dm_refused_senders(reader_user_id, senders)

    async def _dm_hidden_senders(
        self,
        convos: AbstractConversationRepo,
        conversation_id: str,
        user_id: str,
        senders: set[str] | frozenset[str],
        *,
        protected: bool | None = None,
    ) -> frozenset[str]:
        """Of *senders*, those a protected reader *user_id* is never shown
        in *conversation_id*: people of a household the DM rule (§CP.F3)
        refuses her, in a person-made conversation (a system chat is
        exempt). ``protected``: the reader's protection, when the caller
        already read it (a listing reads it once, not per row)."""
        if protected is None:
            protected = await self._is_protected(user_id)
        if not protected or not senders:
            return frozenset()
        conv = await convos.get(conversation_id)
        if conv is None or conv.is_system:
            return frozenset()
        return await self._dm_refused_senders(user_id, senders)

    async def _dm_unread(
        self,
        convos: AbstractConversationRepo,
        conversation_id: str,
        *,
        username: str,
        user_id: str,
        protected: bool | None = None,
    ) -> int:
        """The reader's unread count in a conversation as its message list
        shows it: without the senders :meth:`_dm_hidden_senders` hides
        (guardian blocks the repo count already leaves out). Every unread
        count of a DM or group goes through here, so a badge never counts a
        hidden message. An adult pays one protection read (none with
        ``protected`` given)."""
        hidden: frozenset[str] = frozenset()
        if protected is None:
            protected = await self._is_protected(user_id)
        if protected:
            hidden = await self._dm_hidden_senders(
                convos,
                conversation_id,
                user_id,
                await convos.list_unread_sender_ids(conversation_id, username),
                protected=True,
            )
        return await convos.count_unread(
            conversation_id, username, exclude_senders=hidden
        )

    async def _guardian_block_counterparts(self, user_id: str) -> frozenset[str]:
        """Everyone a guardian block separates from *user_id*."""
        if self._child_protection is None:
            return frozenset()
        return await self._child_protection.guardian_block_counterparts(user_id)

    async def _is_restricted(
        self,
        user_id: str,
        capability: ProtectedCapability,
    ) -> bool:
        """Non-raising variant for background paths (fan-out, feed
        serving) that skip a protected account instead of erroring."""
        if self._child_protection is None:
            return False
        return await self._child_protection.is_restricted(user_id, capability)

    async def _require_unrestricted(
        self,
        user_id: str,
        capability: ProtectedCapability,
    ) -> None:
        """Raise :class:`AccountProtectedError` when *user_id* is a
        protected account and *capability* is restricted for it."""
        if self._child_protection is not None:
            await self._child_protection.require_unrestricted(user_id, capability)
