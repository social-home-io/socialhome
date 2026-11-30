"""Tests for :mod:`socialhome.federation.host_equivalence` — who may act as
the host of a space on THIS household: the owner, and the delegated admin
household that invited us while delegation is on and its admin seat lives."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import UTC, datetime

import pytest

from socialhome.crypto import ed25519_public_key
from socialhome.domain.space import (
    JoinMode,
    Space,
    SpaceFeatures,
    SpaceMember,
    SpaceRole,
    SpaceType,
)
from socialhome.federation.host_equivalence import (
    acts_as_host,
    is_owner_ban,
    is_trusted_inviter,
    may_sign_pages,
    member_household_here,
    owner_user_id_here,
    serves_as_host,
    touches_owner_household,
)
from socialhome.infrastructure.key_manager import KeyManager
from socialhome.repositories.space_remote_member_repo import (
    SqliteSpaceRemoteMemberRepo,
)
from socialhome.repositories.space_repo import SqliteSpaceRepo
from socialhome.space_owner_statement import MAX_STATEMENT_AGE_MS

OWNER = "owner-hh"
ADMIN = "admin-hh"
OTHER_ADMIN = "other-admin-hh"


@pytest.fixture
async def env(db):
    spaces = SqliteSpaceRepo(db)
    seats = SqliteSpaceRemoteMemberRepo(db)
    space = Space(
        id="sp-1",
        name="S",
        owner_instance_id=OWNER,
        owner_username="owner",
        identity_public_key="aa" * 32,
        config_sequence=1,
        features=SpaceFeatures(delegated_admin_authority=True),
        space_type=SpaceType.PRIVATE,
        join_mode=JoinMode.INVITE_ONLY,
    )
    await spaces.save(space)
    for hh, uid in ((ADMIN, "u-admin"), (OTHER_ADMIN, "u-other")):
        await seats.add(
            space_id="sp-1",
            instance_id=hh,
            user_id=uid,
            user_pk=None,
            display_name=uid,
            role=SpaceRole.ADMIN.value,
        )
    await spaces.set_invited_by("sp-1", ADMIN, 0)
    await spaces.set_owner_statement("sp-1", _current_statement())
    return spaces, seats


def _current_statement(*, age_ms: int = 0, key: str = "aa" * 32, epoch: int = 0):
    """A stored (already verified) owner statement for the pinned key."""
    now = int(datetime.now(UTC).timestamp() * 1000)
    return json.dumps(
        {"authority_pk": key, "authority_key_epoch": epoch, "issued_at": now - age_ms}
    )


async def _check(env, sender: str) -> tuple[bool, bool]:
    spaces, seats = env
    space = await spaces.get("sp-1")
    return (
        await acts_as_host(spaces, seats, space, sender),
        await is_trusted_inviter(spaces, seats, space, sender),
    )


async def test_the_owner_always_acts_as_host(env):
    assert await _check(env, OWNER) == (True, False)


async def test_the_inviting_admin_acts_as_host(env):
    assert await _check(env, ADMIN) == (True, True)


async def test_another_admin_household_does_not(env):
    assert await _check(env, OTHER_ADMIN) == (False, False)


async def test_delegation_off_ends_the_trust(env):
    spaces, _ = env
    space = await spaces.get("sp-1")
    await spaces.save(replace(space, features=SpaceFeatures()))
    assert await _check(env, ADMIN) == (False, False)
    assert await _check(env, OWNER) == (True, False)


async def test_a_demoted_or_removed_admin_seat_ends_the_trust(env):
    _, seats = env
    await seats.set_role("sp-1", ADMIN, "u-admin", SpaceRole.MEMBER.value)
    assert await _check(env, ADMIN) == (False, False)


async def test_no_marker_no_trust(env, db):
    _spaces, _seats = env
    await db.enqueue(
        "UPDATE spaces SET invited_by_instance=NULL, invited_by_epoch=NULL"
        " WHERE id='sp-1'"
    )
    assert await _check(env, ADMIN) == (False, False)


async def test_none_space_or_sender(env):
    spaces, seats = env
    assert await acts_as_host(spaces, seats, None, OWNER) is False
    space = await spaces.get("sp-1")
    assert await acts_as_host(spaces, seats, space, "") is False
    # Without a seat repo only the owner counts.
    assert await acts_as_host(spaces, None, space, ADMIN) is False
    assert await acts_as_host(spaces, None, space, OWNER) is True


async def test_touches_owner_household(env):
    spaces, seats = env
    space = await spaces.get("sp-1")
    await seats.add(
        space_id="sp-1",
        instance_id=OWNER,
        user_id="u-o2",
        user_pk=None,
        display_name="o2",
        role=SpaceRole.MEMBER.value,
    )
    await spaces.set_owner_user_id("sp-1", "u-owner")
    for kwargs, expected in [
        ({"user_id": "u-o2"}, True),  # a seat of the owner household
        ({"user_id": "u-owner"}, True),  # the owner seat
        ({"user_id": "x", "instance_id": OWNER}, True),
        ({"user_id": "u-admin"}, False),
        ({"user_id": "u-admin", "instance_id": ADMIN}, False),
    ]:
        assert (
            await touches_owner_household(spaces, seats, space, **kwargs)
        ) is expected
    assert await touches_owner_household(spaces, None, space, user_id="u-o2") is False


@pytest.mark.parametrize(
    "statement",
    [
        None,
        "stale",
        "other_key",
        "other_epoch",
    ],
)
async def test_the_trust_needs_a_current_owner_statement(env, statement):
    """An admin revoked by a rotation still holds the owner's OLD statement:
    trust lapses when the statement held here is missing, stale, or names
    another key or epoch than the one we pin."""
    spaces, _ = env
    value = {
        None: None,
        "stale": _current_statement(age_ms=MAX_STATEMENT_AGE_MS + 1),
        "other_key": _current_statement(key="cd" * 32),
        "other_epoch": _current_statement(epoch=1),
    }[statement]
    await spaces.set_owner_statement("sp-1", value)
    assert await _check(env, ADMIN) == (False, False)
    assert await _check(env, OWNER) == (True, False)


async def test_the_trust_is_bound_to_the_proven_epoch(env):
    """A moved pin alone never resumes the trust: only a re-proof for the
    new epoch does (``set_invited_by_epoch``)."""
    spaces, _ = env
    await spaces.adopt_authority_key("sp-1", "aa" * 32, 1)
    await spaces.set_owner_statement("sp-1", _current_statement(epoch=1))
    assert await _check(env, ADMIN) == (False, False)
    await spaces.set_invited_by_epoch("sp-1", 1)
    assert await _check(env, ADMIN) == (True, True)


# ── serves_as_host: the sending side ─────────────────────────────────────

SEED = b"\x51" * 32


@pytest.fixture
async def admin_side(db):
    """A delegated admin household's copy: delegation on, a local admin,
    the seed of the pinned authority key."""
    spaces = SqliteSpaceRepo(db, key_manager=KeyManager(b"\x0c" * 32))
    await spaces.save(
        Space(
            id="sp-2",
            name="S",
            owner_instance_id=OWNER,
            owner_username="owner",
            identity_public_key=ed25519_public_key(SEED).hex(),
            config_sequence=1,
            features=SpaceFeatures(delegated_admin_authority=True),
            space_type=SpaceType.PRIVATE,
            join_mode=JoinMode.INVITE_ONLY,
        )
    )
    await db.enqueue(
        "INSERT INTO users(username, user_id, display_name) VALUES('u', 'u-1', 'U')"
    )
    await spaces.save_member(
        SpaceMember(
            space_id="sp-2",
            user_id="u-1",
            role=SpaceRole.ADMIN.value,
            joined_at="2026-11-13T00:00:00+00:00",
        )
    )
    await spaces.set_space_seed("sp-2", SEED)
    return spaces


async def _serves(spaces, own: str = ADMIN) -> bool:
    return await serves_as_host(spaces, await spaces.get("sp-2"), own_instance_id=own)


async def test_the_owner_and_a_delegated_admin_serve(admin_side):
    assert await _serves(admin_side, OWNER) is True
    assert await _serves(admin_side) is True
    assert await serves_as_host(admin_side, None, own_instance_id=ADMIN) is False
    assert await _serves(admin_side, "") is False


async def test_no_serving_without_delegation(admin_side):
    space = await admin_side.get("sp-2")
    await admin_side.save(replace(space, features=SpaceFeatures()))
    assert await _serves(admin_side) is False
    assert await _serves(admin_side, OWNER) is True


async def test_no_serving_without_a_local_admin_seat(admin_side):
    await admin_side.set_role("sp-2", "u-1", SpaceRole.MODERATOR.value)
    assert await _serves(admin_side) is False


async def test_no_serving_without_the_seed_of_the_pinned_key(admin_side, db):
    await admin_side.set_space_seed("sp-2", b"\x09" * 32)  # a retired key's
    assert await _serves(admin_side) is False
    await db.enqueue("UPDATE spaces SET identity_private_key=NULL WHERE id='sp-2'")
    assert await _serves(admin_side) is False


# ── may_sign_pages (sync pages, security re-check 3) ────────────────────


async def test_the_owner_and_every_live_admin_household_may_sign_pages(env):
    spaces, seats = env
    space = await spaces.get("sp-1")
    assert await may_sign_pages(seats, space, OWNER)
    assert await may_sign_pages(seats, space, ADMIN)
    assert await may_sign_pages(seats, space, OTHER_ADMIN)  # not only our inviter
    assert not await may_sign_pages(seats, space, "ghost-1")


async def test_page_signing_ends_with_the_admin_seat_or_delegation(env):
    spaces, seats = env
    await seats.set_role("sp-1", ADMIN, "u-admin", SpaceRole.MEMBER.value)
    space = await spaces.get("sp-1")
    assert not await may_sign_pages(seats, space, ADMIN)
    await spaces.save(replace(space, features=SpaceFeatures()))
    space = await spaces.get("sp-1")
    assert not await may_sign_pages(seats, space, OTHER_ADMIN)
    assert await may_sign_pages(seats, space, OWNER)


async def test_page_signing_without_a_roster_or_a_space(env):
    spaces, seats = env
    space = await spaces.get("sp-1")
    assert not await may_sign_pages(None, space, ADMIN)
    assert await may_sign_pages(None, space, OWNER)
    assert not await may_sign_pages(seats, None, OWNER)
    assert not await may_sign_pages(seats, space, "")


class _OwnerRepo:
    """``list_members`` / ``get_owner_user_id`` only."""

    def __init__(self, seats, recorded=None):
        self._seats = seats
        self._recorded = recorded

    async def list_members(self, space_id):
        return [
            SpaceMember(space_id=space_id, user_id=u, role=r, joined_at="2026")
            for u, r in self._seats
        ]

    async def get_owner_user_id(self, space_id):
        return self._recorded


async def test_owner_user_id_here_prefers_the_owner_seat():
    assert (
        await owner_user_id_here(_OwnerRepo([("u-o", "owner")], "u-rec"), "s") == "u-o"
    )
    assert (
        await owner_user_id_here(_OwnerRepo([("u-m", "member")], "u-rec"), "s")
        == "u-rec"
    )
    assert await owner_user_id_here(_OwnerRepo([]), "s") is None


async def test_is_owner_ban_needs_the_owner_household_and_the_owner_person():
    space = Space(
        id="s",
        name="S",
        owner_instance_id="h-owner",
        owner_username="o",
        identity_public_key="00" * 32,
        config_sequence=0,
        features=SpaceFeatures(),
        space_type=SpaceType.PRIVATE,
        join_mode=JoinMode.INVITE_ONLY,
    )
    repo = _OwnerRepo([("u-o", "owner")])
    assert await is_owner_ban(repo, space, "h-owner", "u-o") is True
    # An admin of the owner household, another household, no banner,
    # an unknown owner: not the owner's ban.
    assert await is_owner_ban(repo, space, "h-owner", "u-admin") is False
    assert await is_owner_ban(repo, space, "h-other", "u-o") is False
    assert await is_owner_ban(repo, space, "h-owner", None) is False
    assert await is_owner_ban(_OwnerRepo([]), space, "h-owner", "u-o") is False


class _LocalPeople:
    """``list_local_member_user_ids`` only: who of ours sits in the space."""

    def __init__(self, people: list[str]) -> None:
        self._people = people

    async def list_local_member_user_ids(self, space_id):
        return self._people


def _a_space(owner: str, **change) -> Space:
    return replace(
        Space(
            id="sp",
            name="S",
            owner_instance_id=owner,
            owner_username="o",
            identity_public_key="aa" * 32,
            config_sequence=0,
            features=SpaceFeatures(),
            space_type=SpaceType.PRIVATE,
            join_mode=JoinMode.INVITE_ONLY,
        ),
        **change,
    )


@pytest.mark.parametrize(
    ("owner", "people", "change", "member"),
    [
        ("me", [], {}, True),  # a space we own, always
        ("h", ["u"], {}, True),  # one of our people sits in it
        ("h", [], {}, False),  # our last person left
        ("h", ["u"], {"archived": True}, True),  # a reversible archive
        ("h", ["u"], {"archived": True, "archived_reason": "removed"}, False),
        ("h", ["u"], {"dissolved": True}, False),
    ],
)
async def test_member_household_here(owner, people, change, member):
    space = _a_space(owner, **change)
    got = await member_household_here(_LocalPeople(people), space, own_instance_id="me")
    assert got is member
