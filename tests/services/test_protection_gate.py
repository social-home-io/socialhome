"""Tests for ProtectionGateMixin — the §CP.R protected-account guard."""

from __future__ import annotations

import pytest

from socialhome.domain.child_protection import (
    AccountProtectedError,
    ProtectedCapability,
)
from socialhome.services.protection_gate import ProtectionGateMixin


class _FakeCp:
    def __init__(self, protected: set[str]):
        self._protected = protected
        self.calls: list[tuple[str, ProtectedCapability]] = []
        self.gates: list = []

    def register_gate(self, gate):
        self.gates.append(gate)

    async def is_restricted(self, user_id, capability):
        return user_id in self._protected

    async def require_unrestricted(self, user_id, capability):
        self.calls.append((user_id, capability))
        if user_id in self._protected:
            raise AccountProtectedError(capability)


class _Svc(ProtectionGateMixin):
    __slots__ = ("_child_protection",)

    def __init__(self):
        self._child_protection = None


async def test_gate_raises_for_protected_user():
    svc = _Svc()
    cp = _FakeCp({"kid"})
    svc.attach_child_protection(cp)
    with pytest.raises(AccountProtectedError) as exc_info:
        await svc._require_unrestricted("kid", ProtectedCapability.BAZAAR)
    assert exc_info.value.capability is ProtectedCapability.BAZAAR
    assert cp.calls == [("kid", ProtectedCapability.BAZAAR)]


async def test_gate_passes_for_unprotected_user():
    svc = _Svc()
    svc.attach_child_protection(_FakeCp({"kid"}))
    await svc._require_unrestricted("adult", ProtectedCapability.API_TOKENS)


async def test_gate_is_noop_when_child_protection_is_not_wired():
    # Unit-test construction path — production always wires it in app.py.
    svc = _Svc()
    await svc._require_unrestricted("kid", ProtectedCapability.BAZAAR)
    assert await svc._is_restricted("kid", ProtectedCapability.BAZAAR) is False


async def test_is_restricted_reports_without_raising():
    svc = _Svc()
    svc.attach_child_protection(_FakeCp({"kid"}))
    assert await svc._is_restricted("kid", ProtectedCapability.PUBLIC_MOMENTS)
    assert not await svc._is_restricted("adult", ProtectedCapability.PUBLIC_MOMENTS)


def test_mixin_owns_no_slots_so_it_composes():
    assert ProtectionGateMixin.__slots__ == ()

    class _OtherSlotted:
        __slots__ = ("_other",)

    class _Both(_OtherSlotted, ProtectionGateMixin):
        __slots__ = ("_child_protection",)

    _Both()


class _BlockCp(_FakeCp):
    """Also answers the guardian-block reads: kid ↔ bob."""

    async def is_protected(self, user_id):
        return user_id in self._protected

    async def is_guardian_blocked(self, a, b):
        return {a, b} == {"kid", "bob"}

    async def guardian_block_counterparts(self, user_id):
        return {"kid": frozenset({"bob"}), "bob": frozenset({"kid"})}.get(
            user_id, frozenset()
        )


def test_attach_registers_the_service_as_a_gate():
    svc = _Svc()
    cp = _FakeCp(set())
    svc.attach_child_protection(cp)
    assert cp.gates == [svc]


def test_detaching_registers_nothing():
    svc = _Svc()
    svc.attach_child_protection(None)
    assert svc._child_protection is None


async def test_hooks_default_to_no_ops():
    svc = _Svc()
    assert await svc.on_account_protected("kid") is None
    assert await svc.on_guardian_block("kid", "bob") is None


async def test_block_lifted_hook_defaults_to_a_no_op():
    svc = _Svc()
    assert await svc.on_guardian_block_lifted("kid", frozenset({"peer-x"})) is None


async def test_households_refused_hook_defaults_to_a_no_op():
    svc = _Svc()
    assert await svc.on_households_refused("kid") is None


async def test_guardian_block_reads_delegate_to_the_service():
    svc = _Svc()
    svc.attach_child_protection(_BlockCp({"kid"}))
    assert await svc._guardian_blocked("bob", "kid")
    assert not await svc._guardian_blocked("bob", "amy")
    assert await svc._guardian_block_counterparts("kid") == frozenset({"bob"})
    assert await svc._is_protected("kid")
    assert not await svc._is_protected("bob")


async def test_guardian_block_reads_are_empty_when_not_wired():
    svc = _Svc()
    assert not await svc._guardian_blocked("bob", "kid")
    assert await svc._guardian_block_counterparts("kid") == frozenset()
    assert not await svc._is_protected("kid")


class _HouseholdCp(_FakeCp):
    async def guardian_blocks_household(self, user_id, instance_id):
        return (user_id in (None, "kid")) and instance_id == "peer-x"


async def test_household_block_read_delegates_and_is_empty_unwired():
    svc = _Svc()
    assert not await svc._guardian_blocks_household("kid", "peer-x")
    svc.attach_child_protection(_HouseholdCp(set()))
    assert await svc._guardian_blocks_household("kid", "peer-x")
    assert await svc._guardian_blocks_household(None, "peer-x")
    assert not await svc._guardian_blocks_household("bob", "peer-x")


class _DmCp(_FakeCp):
    async def is_dm_allowed(self, *, sender_user_id, target_instance_id):
        return not (sender_user_id == "kid" and target_instance_id == "far")


async def test_may_message_household_is_the_dm_rule_and_open_unwired():
    """Apps reuse the DM rule (§CP.F3) for a protected account's games."""
    svc = _Svc()
    assert await svc._may_message_household("kid", "far")
    svc.attach_child_protection(_DmCp(set()))
    assert not await svc._may_message_household("kid", "far")
    assert await svc._may_message_household("kid", "near")
    assert await svc._may_message_household("adult", "far")


class _ExchangeCp(_DmCp, _BlockCp):
    pass


async def test_may_exchange_is_the_dm_rule_plus_the_guardian_block():
    """Personal-calendar invites and answers ask one rule both ways."""
    svc = _Svc()
    assert await svc._may_exchange("kid", "bob", "far")
    svc.attach_child_protection(_ExchangeCp({"kid"}))
    assert not await svc._may_exchange("kid", "ann", "far")  # DM rule
    assert not await svc._may_exchange("kid", "bob", "near")  # guardian block
    assert await svc._may_exchange("kid", "ann", "near")


class _UnreadCp:
    """``kid`` is protected; the DM rule refuses it ``u-anna``."""

    def register_gate(self, gate):
        pass

    async def is_protected(self, user_id):
        return user_id == "kid"

    async def dm_refused_senders(self, reader_user_id, senders):
        return (
            frozenset(senders) & {"u-anna"} if reader_user_id == "kid" else frozenset()
        )


class _UnreadConvos:
    def __init__(self, *, system: bool = False):
        self.system = system
        self.excluded: list[frozenset[str]] = []

    async def get(self, conversation_id):
        return type("C", (), {"is_system": self.system})()

    async def list_unread_sender_ids(self, conversation_id, username):
        return frozenset({"u-anna", "u-ben"})

    async def count_unread(self, conversation_id, username, *, exclude_senders):
        self.excluded.append(exclude_senders)
        return 2 - len(exclude_senders)


async def test_dm_unread_leaves_out_what_the_dm_rule_hides_from_a_protected_reader():
    svc = _Svc()
    svc.attach_child_protection(_UnreadCp())
    convos = _UnreadConvos()
    assert await svc._dm_unread(convos, "c1", username="kid", user_id="kid") == 1
    assert convos.excluded == [frozenset({"u-anna"})]


async def test_dm_unread_counts_everything_for_an_adult_and_in_a_system_chat():
    svc = _Svc()
    svc.attach_child_protection(_UnreadCp())
    convos = _UnreadConvos()
    assert await svc._dm_unread(convos, "c1", username="mum", user_id="mum") == 2
    system = _UnreadConvos(system=True)
    assert await svc._dm_unread(system, "c1", username="kid", user_id="kid") == 2
    assert convos.excluded == system.excluded == [frozenset()]


async def test_dm_unread_without_child_protection_wired_counts_everything():
    convos = _UnreadConvos()
    assert await _Svc()._dm_unread(convos, "c1", username="kid", user_id="kid") == 2


async def test_dm_unread_takes_the_protection_the_caller_already_read():
    """A listing reads protection once and hands it down: no read per row."""

    class _CountingCp(_UnreadCp):
        reads = 0

        async def is_protected(self, user_id):
            type(self).reads += 1
            return await super().is_protected(user_id)

    cp = _CountingCp()
    svc = _Svc()
    svc.attach_child_protection(cp)
    convos = _UnreadConvos()
    assert (
        await svc._dm_unread(
            convos, "c1", username="mum", user_id="mum", protected=False
        )
        == 2
    )
    assert _CountingCp.reads == 0
