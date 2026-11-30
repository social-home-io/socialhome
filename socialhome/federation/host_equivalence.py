"""Who may act as a space's HOST on this household (migration 0093).

The host is the space's owner household (``spaces.owner_instance_id``). One
more household is host-equivalent, on a MEMBER household only: the delegated
admin household that issued THIS household's invite
(``spaces.invited_by_instance``, written by the §D1b join paths) — owner
decision 2026-10-10, "trust the inviting admin for sync". A household an
admin invited may reach the space only through that admin while the owner is
offline; treating the admin as host there keeps its catch-up stream and its
admin actions working as they did when such a stub named the admin as owner.

The trust is narrow:

* only the household recorded as THIS household's inviter, only for that
  space — and the join paths record one ONLY when the owner's signed
  statement named the owner and the inviter proved it holds the space seed
  (:func:`socialhome.services.space_service.resolve_join_owner`);
* only while the space's ``delegated_admin_authority`` is ON (the owner's
  own opt-in to admins acting for it) — turning it off ends the trust;
* only while that household still holds a live ``admin`` seat here;
* only for the authority-key epoch the inviter PROVED it holds the seed of
  (``spaces.invited_by_epoch``): after a rotation, only a fresh inviter
  proof for the new epoch resumes it.

It covers CONTENT and admin actions — the full §25.6 stream (roster and bans
included), role changes, live bans / unbans, remote-member removals,
proposal mirrors, the
signing-seed share, the host writer exemption. It never covers owner-only
settings: the owner-signed GFS list, ``private_gfs``,
the authority cert / ``host_identity_pk``, the config, dissolve and the age
gate keep comparing against ``owner_instance_id`` alone, and even a trusted
inviter never acts on a user of the owner household
(:func:`touches_owner_household`). The inviter's admin seat came from its own
roster, so the trust truly ends when the owner's demotion or delegation-off
reaches this household. Nothing changes for the owner itself.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING

import orjson

from ..crypto import ed25519_public_key
from ..domain.space import SpaceRole, space_ended
from ..space_owner_statement import MAX_STATEMENT_AGE_MS

if TYPE_CHECKING:
    from ..domain.space import Space
    from ..repositories.space_remote_member_repo import (
        AbstractSpaceRemoteMemberRepo,
    )
    from ..repositories.space_repo import AbstractSpaceRepo


def owner_statement_current(space: Space, *, now_ms: int | None = None) -> bool:
    """Whether the owner statement this household holds for *space* (already
    verified when stored) names the authority key and epoch the space pins
    and is younger than :data:`MAX_STATEMENT_AGE_MS`."""
    if not space.owner_statement:
        return False
    try:
        held = orjson.loads(space.owner_statement)
        issued_at = int(held["issued_at"])
        same_key = (
            str(held["authority_pk"]).lower()
            == str(space.identity_public_key or "").lower()
        )
        same_epoch = int(held["authority_key_epoch"]) == space.authority_key_epoch
    except ValueError, TypeError, KeyError:
        return False
    now = int(datetime.now(UTC).timestamp() * 1000) if now_ms is None else now_ms
    return same_key and same_epoch and issued_at >= now - MAX_STATEMENT_AGE_MS


async def is_trusted_inviter(
    space_repo: AbstractSpaceRepo,
    seat_repo: AbstractSpaceRemoteMemberRepo | None,
    space: Space | None,
    sender: str,
) -> bool:
    """*sender* is the delegated admin household that invited this household
    into *space*, delegation is on, and it still holds a live admin seat."""
    if (
        space is None
        or not sender
        or seat_repo is None
        or sender == space.owner_instance_id
    ):
        return False
    # Fail closed on a row that carries no feature flags at all.
    features = getattr(space, "features", None)
    if not getattr(features, "delegated_admin_authority", False):
        return False
    if await space_repo.get_invited_by(space.id) != sender:
        return False
    if await space_repo.get_invited_by_epoch(space.id) != space.authority_key_epoch:
        # The inviter proved the seed of ANOTHER key epoch. After a rotation
        # the trust resumes only on a fresh proof for the new epoch (an
        # honest admin's §25.6 sentinel carries one) — never because the
        # pin moved: an admin the rotation revoked lacks the new seed.
        return False
    if not owner_statement_current(space):
        # The owner's word for the key we pin has lapsed (or the pin moved):
        # an admin revoked by a rotation must not stay trusted on the old
        # key. A refreshed statement from the owner restores it.
        return False
    seats = await seat_repo.list_for_instance(
        space.id, sender, include_tombstoned=False
    )
    return any(seat.role == SpaceRole.ADMIN.value for seat in seats)


async def acts_as_host(
    space_repo: AbstractSpaceRepo,
    seat_repo: AbstractSpaceRemoteMemberRepo | None,
    space: Space | None,
    sender: str,
) -> bool:
    """*sender* may act as the host of *space* here: its owner, or the
    trusted inviting admin (:func:`is_trusted_inviter`)."""
    if space is None or not sender:
        return False
    if space.owner_instance_id == sender:
        return True
    return await is_trusted_inviter(space_repo, seat_repo, space, sender)


async def acting_hosts(
    space_repo: AbstractSpaceRepo,
    seat_repo: AbstractSpaceRemoteMemberRepo | None,
    space: Space,
    *,
    own_instance_id: str,
) -> list[str]:
    """The households acting as *space*'s host HERE, owner first: its owner
    and — on a household a delegated admin invited — that inviting admin
    while it is host-equivalent (:func:`is_trusted_inviter`). One notion
    for everything that talks to "the host": the sync scheduler's BEGINs
    and its silent-host wait (v_92), and who a ``SPACE_MEDIA_WANTED`` asks
    before any helper. Without a roster mirror (*seat_repo*) only the
    owner."""
    targets = [space.owner_instance_id]
    if seat_repo is None:
        return targets
    inviter = await space_repo.get_invited_by(space.id)
    if (
        inviter
        and inviter not in targets
        and inviter != own_instance_id
        and await acts_as_host(space_repo, seat_repo, space, inviter)
    ):
        targets.append(inviter)
    return targets


async def serves_as_host(
    space_repo: AbstractSpaceRepo, space: Space | None, *, own_instance_id: str
) -> bool:
    """The other side of :func:`acts_as_host`: whether THIS household may
    act as *space*'s host toward other member households — it owns the
    space, or it is a delegated admin household: delegation is on, one of
    its people holds a live ``admin`` seat, and it holds the seed of the
    authority key the space pins (what its inviter proof is signed with).

    This grants nothing: every receiver still decides with
    :func:`acts_as_host` on its own rows. It only keeps a household nobody
    would listen to from sending."""
    if space is None or not own_instance_id:
        return False
    if space.owner_instance_id == own_instance_id:
        return True
    features = getattr(space, "features", None)
    if not getattr(features, "delegated_admin_authority", False):
        return False
    # The seed first: one column read, and most households hold none — the
    # roster authority is asked many times per §25.6 stream, and the seat
    # check scans the whole member list.
    seed = await space_repo.get_space_seed(space.id)
    if seed is None:
        return False
    if not await holds_local_admin_seat(space_repo, space.id):
        return False
    return (
        ed25519_public_key(seed).hex() == str(space.identity_public_key or "").lower()
    )


async def may_sign_pages(
    seat_repo: AbstractSpaceRemoteMemberRepo | None,
    space: Space | None,
    signer: str,
) -> bool:
    """Whether *signer* may sign *space*'s sync pages, judged on THIS
    household's own rows: its owner, or — ``delegated_admin_authority`` on —
    a household holding a live ``admin`` seat in our roster mirror, the
    only households the authority seed is shared with (the seed holders
    :func:`serves_as_host` lets act as host). Wider than
    :func:`acts_as_host` on purpose: the owner and every member judge every
    seed-holding admin's page, not only their own inviter's. It binds a
    page's ``signer`` label to a real household, so a seed holder cannot
    mint pages under made-up ids (sync pages, security re-check 3, M-1).
    Without a roster mirror (*seat_repo*) only the owner."""
    if space is None or not signer:
        return False
    if signer == space.owner_instance_id:
        return True
    features = getattr(space, "features", None)
    if seat_repo is None or not getattr(features, "delegated_admin_authority", False):
        return False
    admins = await seat_repo.list_instances_with_roles(
        space.id, frozenset({SpaceRole.ADMIN.value})
    )
    return signer in admins


async def holds_local_admin_seat(space_repo: AbstractSpaceRepo, space_id: str) -> bool:
    """Whether one of THIS household's people holds a live ``admin`` seat in
    *space_id* — what makes it a delegated admin household at all (the seed
    is taken, and host-equivalence served, only with one)."""
    local = set(await space_repo.list_local_member_user_ids(space_id))
    return any(
        m.user_id in local and m.role == SpaceRole.ADMIN
        for m in await space_repo.list_members(space_id)
    )


async def member_household_here(
    space_repo: AbstractSpaceRepo, space: Space, *, own_instance_id: str
) -> bool:
    """Is THIS household a member household of *space*? Always for a space
    we own; for one hosted elsewhere, while one of our people sits in it
    and it has not ended for us (:func:`space_ended`). The one rule behind
    keeping a space's ``space_instances`` rows (``SpaceService
    .release_unjoined_space``), making them from roster entries
    (``PrivateSpaceInviteHandler``) and syncing it (the sync scheduler)."""
    if space.owner_instance_id == own_instance_id:
        return True
    if space_ended(space):
        return False
    return bool(await space_repo.list_local_member_user_ids(space.id))


async def touches_owner_household(
    space_repo: AbstractSpaceRepo,
    seat_repo: AbstractSpaceRemoteMemberRepo | None,
    space: Space,
    *,
    user_id: str,
    instance_id: str | None = None,
) -> bool:
    """Whether an admin action names a user of the OWNER household — the
    space's owner seat, or any seat the owner's household holds. A trusted
    inviting admin is host-equivalent for admin actions, but never over the
    owner's own people: such an action from it is refused (only the owner
    decides about its household's seats)."""
    if instance_id and instance_id == space.owner_instance_id:
        return True
    if user_id and user_id == await space_repo.get_owner_user_id(space.id):
        return True
    if seat_repo is not None and user_id:
        seat = await seat_repo.get(space.id, space.owner_instance_id, user_id)
        if seat is not None:
            return True
    return False


async def owner_user_id_here(
    space_repo: AbstractSpaceRepo, space_id: str
) -> str | None:
    """The space owner's user id as this household knows it: the ``owner``
    seat in our roster (the host's own), else the one the host's roster
    recorded on a stub; ``None`` until known."""
    for member in await space_repo.list_members(space_id):
        if member.role == SpaceRole.OWNER:
            return str(member.user_id)
    return await space_repo.get_owner_user_id(space_id)


async def is_owner_ban(
    space_repo: AbstractSpaceRepo, space: Space, sender: str, banned_by: str | None
) -> bool:
    """Whether a ban arriving from ``sender`` (a signed event's sender or a
    sync stream's provider) is the OWNER's own: from the owner household
    AND naming the owner person as its banner. Only then does it take over
    an earlier banner (an admin of the owner household re-banning is still
    an admin's ban). Unknown owner → no."""
    if not banned_by or sender != space.owner_instance_id:
        return False
    owner = await owner_user_id_here(space_repo, space.id)
    return owner is not None and banned_by == owner


__all__ = [
    "acting_hosts",
    "acts_as_host",
    "holds_local_admin_seat",
    "is_owner_ban",
    "is_trusted_inviter",
    "may_sign_pages",
    "owner_statement_current",
    "owner_user_id_here",
    "serves_as_host",
    "touches_owner_household",
]
