"""Inbound federation handlers for space membership events (§13).

Covers seven event types that affect the ``spaces`` / ``space_members``
/ ``space_bans`` / ``space_instances`` rows locally when a paired peer
changes membership state. Each handler persists the effect and
publishes a local domain event so the admin UI sees the change.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import TYPE_CHECKING

import orjson

from ...authority_sig import authority_payload_verified
from ...domain.emoji import MAX_EMOJI_CODEPOINTS
from ...domain.events import (
    RemoteSpaceCreated,
    RemoteSpaceDissolved,
    RemoteSpaceMemberBanned,
)
from ...domain.federation import FederationEventType
from ...domain.relay_media_frame import bounded_counter, bounded_id
from ...domain.space import (
    SPACE_NAME_MAX_CHARS,
    JoinMode,
    Space,
    SpaceFeatures,
    SpaceType,
)
from ...federation.host_equivalence import (
    is_owner_ban,
    may_sign_pages,
    owner_user_id_here,
    touches_owner_household,
)
from ...federation.sync_manager import SYNC_REJECT_NOT_SEATED
from ...infrastructure.event_bus import EventBus
from ...space_owner_statement import verify_owner_statement
from ..child_protection_service import _VALID_MIN_AGES
from ..space_authority_pin import owner_authority_cert_via, owner_statement_via
from ..space_service import (
    can_seat_remote_stub,
    config_within_limit,
    space_metadata_for_federation,
    store_owner_statement,
)

if TYPE_CHECKING:
    from ...domain.federation import FederationEvent
    from ...federation.federation_service import FederationService
    from ...repositories.space_remote_member_repo import (
        AbstractSpaceRemoteMemberRepo,
    )
    from ...repositories.space_repo import AbstractSpaceRepo
    from ...repositories.user_repo import AbstractUserRepo
    from ..space_service import SpaceService

log = logging.getLogger(__name__)


def _text(raw: object) -> str | None:
    """A config's free text read from the wire: a string, else none."""
    return raw if isinstance(raw, str) else None


class SpaceMembershipInboundHandlers:
    """Register the membership-family inbound handlers on one service."""

    __slots__ = (
        "_bus",
        "_federation",
        "_seat_repo",
        "_space_repo",
        "_space_service",
        "_users",
    )

    def __init__(
        self,
        *,
        bus: EventBus,
        space_repo: AbstractSpaceRepo,
        seat_repo: AbstractSpaceRemoteMemberRepo | None = None,
        users: AbstractUserRepo | None = None,
    ) -> None:
        self._bus = bus
        self._space_repo = space_repo
        #: Our own people: on the owner household they are the owner
        #: household's people, which only the owner bans or unbans (P7b
        #: Fable review C1). ``None``: every person-ban from a non-owner is
        #: refused there (fail closed).
        self._users = users
        #: The roster mirror, so a ban from the delegated admin household
        #: that invited us counts like the host's while delegation is on
        #: (:mod:`socialhome.federation.host_equivalence`). ``None``: only
        #: the owner's bans apply.
        self._seat_repo = seat_repo
        self._federation: FederationService | None = None
        #: v_49 — the host side of a member household's leave, and the
        #: household leaving a space that ended for it. Built after these
        #: handlers, so wired late; absent → the old row-only drop.
        self._space_service: SpaceService | None = None

    def attach_space_service(self, space_service: SpaceService) -> None:
        """Wire :class:`SpaceService` (built downstream of this handler)."""
        self._space_service = space_service

    def attach_to(self, federation_service: FederationService) -> None:
        self._federation = federation_service
        registry = federation_service._event_registry
        registry.register(FederationEventType.SPACE_CREATED, self._on_created)
        registry.register(FederationEventType.SPACE_DISSOLVED, self._on_dissolved)
        registry.register(
            FederationEventType.SPACE_SYNC_REJECTED, self._on_sync_rejected
        )
        registry.register(
            FederationEventType.SPACE_INSTANCE_LEFT, self._on_instance_left
        )
        registry.register(FederationEventType.SPACE_MEMBER_BANNED, self._on_banned)
        registry.register(FederationEventType.SPACE_MEMBER_UNBANNED, self._on_unbanned)
        registry.register(FederationEventType.SPACE_AGE_GATE_UPDATED, self._on_age_gate)
        registry.register(FederationEventType.SPACE_CONFIG_CATCH_UP, self._on_catch_up)

    # ─── Handlers ────────────────────────────────────────────────────────

    async def _on_created(self, event: FederationEvent) -> None:
        """A paired peer created a new space — mirror the row locally."""
        space_id = event.space_id or str(event.payload.get("space_id") or "")
        if not space_id:
            return
        p = event.payload
        # Bounded where it is read, like every config (the size rule).
        name = (str(p.get("name") or "") or space_id[:8])[:SPACE_NAME_MAX_CHARS]
        identity_pk = bounded_id(p.get("identity_public_key"))
        if not identity_pk:
            log.debug("SPACE_CREATED missing identity_public_key")
            return
        try:
            space_type = SpaceType(str(p.get("space_type") or "private"))
        except ValueError:
            space_type = SpaceType.PRIVATE
        try:
            join_mode = JoinMode(str(p.get("join_mode") or "invite_only"))
        except ValueError:
            join_mode = JoinMode.INVITE_ONLY
        # §D1b anti-hijack — don't let a peer's SPACE_CREATED clobber the
        # config of a space we already hold under a DIFFERENT host (the
        # save() UPSERT would otherwise rewrite name/features/sequence).
        # Owner + identity_public_key columns are excluded from the UPSERT
        # SET, so this is a config-clobber guard, not an ownership change —
        # but refuse anyway for consistency with the other seating paths.
        if not await can_seat_remote_stub(
            self._space_repo, space_id, event.from_instance
        ):
            log.warning(
                "§D1b: dropping SPACE_CREATED for %s — already owned locally "
                "by another host, sender=%s",
                space_id,
                event.from_instance,
            )
            return
        space = Space(
            id=space_id,
            name=name,
            owner_instance_id=event.from_instance,
            owner_username=bounded_id(p.get("owner_username")),
            identity_public_key=identity_pk,
            config_sequence=bounded_counter(p.get("config_sequence")),
            features=SpaceFeatures(),
            space_type=space_type,
            join_mode=join_mode,
            description=_text(p.get("description")),
            emoji=(
                emoji
                if isinstance(emoji := p.get("emoji"), str)
                and len(emoji) <= MAX_EMOJI_CODEPOINTS
                else None
            ),
        )
        # The one receiver rule for a space's config: over the limit and
        # larger than what we hold → seated without that text.
        space = config_within_limit(
            space,
            held=await self._space_repo.get(space_id),
            source=f"SPACE_CREATED from {event.from_instance}",
        )
        await self._space_repo.save(space)
        await self._bus.publish(
            RemoteSpaceCreated(
                space_id=space_id,
                from_instance=event.from_instance,
            )
        )

    async def _on_dissolved(self, event: FederationEvent) -> None:
        """The owner host dissolved a space — ARCHIVE our local copy
        read-only; never hard-delete a member's local data.

        A remote dissolve must not destroy local data: instead of purging
        the content graph we flip the space to ``archived=True`` with
        ``archived_reason='dissolved'`` so the member keeps a read-only
        archive of everything they held. Only a *local* self-initiated
        :meth:`SpaceService.dissolve_space` hard-purges.

        Security: the dissolve is authoritative only from the space's
        OWNER instance. A non-owner paired peer must not be able to
        terminate your space, so we drop the event (with a warning) when
        the sender isn't ``space.owner_instance_id``. We still publish
        ``RemoteSpaceDissolved`` (drives the UI refresh + the one-time
        notification) once the archive is applied.
        """
        space_id = event.space_id or str(event.payload.get("space_id") or "")
        if not space_id:
            return
        space = await self._space_repo.get(space_id)
        if space is None:
            return  # already gone locally — nothing to archive
        if space.owner_instance_id != event.from_instance:
            log.warning(
                "SPACE_DISSOLVED for %s from non-owner %s (owner=%s) — dropping",
                space_id,
                event.from_instance,
                space.owner_instance_id,
            )
            return
        await self._space_repo.set_archived(space_id, True, reason="dissolved")
        await self._release(space_id)
        await self._bus.publish(RemoteSpaceDissolved(space_id=space_id))

    async def _on_sync_rejected(self, event: FederationEvent) -> None:
        """The host rejected our reconnect sync because we're no longer a
        member — ARCHIVE our local copy read-only (the §S-1 reconnect
        backstop). Same archive-not-delete treatment as a remote dissolve:
        an offline member that missed SPACE_DISSOLVED / a removal event
        still reconciles here instead of keeping an orphaned stub forever.

        Security: identical owner-instance guard to ``_on_dissolved`` — only
        the space's OWNER host may terminate our copy, so a non-owner peer's
        SPACE_SYNC_REJECTED is dropped with a warning. The ``reason`` must be
        a known terminal reason (``"dissolved"`` | ``"removed"``); anything
        else is dropped (don't archive on a garbage/forward-incompatible
        payload). Idempotent: a copy already in a terminal archive
        (``archived_reason`` set) is left untouched.
        """
        space_id = event.space_id or str(event.payload.get("space_id") or "")
        if not space_id:
            return
        reason = str(event.payload.get("reason") or "")
        if reason == SYNC_REJECT_NOT_SEATED:
            # Not terminal (migration 0093): the host never seated us. Keep
            # our copy; take the owner's statement it answered with.
            await self._apply_owner_statement_answer(event, space_id)
            return
        if reason not in ("dissolved", "removed"):
            log.warning(
                "SPACE_SYNC_REJECTED for %s with unknown reason %r — dropping",
                space_id,
                reason,
            )
            return
        space = await self._space_repo.get(space_id)
        if space is None:
            return  # nothing local to archive
        if reason == "removed" and await self._joined_after(
            space_id, event.payload.get("removed_at")
        ):
            # Migration 0093: we joined again AFTER the seat the host dropped
            # (a delegated admin re-invited us; the host has not learned the
            # re-join yet). Not terminal for us.
            log.info(
                "SPACE_SYNC_REJECTED removed for %s predates our current join — "
                "keeping our copy",
                space_id,
            )
            return
        if space.owner_instance_id != event.from_instance:
            log.warning(
                "SPACE_SYNC_REJECTED for %s from non-owner %s (owner=%s) — dropping",
                space_id,
                event.from_instance,
                space.owner_instance_id,
            )
            return
        if space.archived_reason:
            return  # already terminally archived — idempotent
        await self._space_repo.set_archived(space_id, True, reason=reason)
        await self._release(space_id)
        await self._bus.publish(RemoteSpaceDissolved(space_id=space_id))

    async def _release(self, space_id: str) -> None:
        """The space ended for us, or lost our last person: the household
        stops being a member household of it
        (:meth:`SpaceService.release_unjoined_space`, which decides)."""
        if self._space_service is not None:
            await self._space_service.release_unjoined_space(space_id)

    async def _joined_after(self, space_id: str, removed_at: object) -> bool:
        """Whether a local member of *space_id* joined after *removed_at*
        (the host's tombstone time, UTC).

        The two times come from different clocks (the owner's tombstone,
        our ``joined_at``), so skew can tip a near-simultaneous pair either
        way. That is benign — neither direction grants access: a removal
        wrongly taken as older only leaves our copy unarchived, while the
        owner still holds no live seat for us (it streams us nothing and
        refuses our writes); a re-join wrongly taken as older archives a
        copy that a fresh invitation re-seats."""
        removed = _utc(removed_at)
        if removed is None:
            return False
        # Our own people only: ``space_members`` also mirrors the host's
        # (the §25.6 ``members`` resource), whose joins say nothing of ours.
        ours = set(await self._space_repo.list_local_member_user_ids(space_id))
        joined = [
            _utc(m.joined_at)
            for m in await self._space_repo.list_members(space_id)
            if m.user_id in ours
        ]
        return any(j is not None and j > removed for j in joined)

    async def _apply_owner_statement_answer(
        self, event: FederationEvent, space_id: str
    ) -> None:
        """The OWNER answered our catch-up with its current ownership
        statement (it never seated us). When it names the key we pin, it is
        a refresh. When it names another key or epoch than the one we pinned
        through an inviter, the owner wins (migration 0093): the inviting
        admin stops being trusted, and a newer epoch is pinned — an admin
        revoked by a rotation that seated us on the OLD key loses us here."""
        space = await self._space_repo.get(space_id)
        if space is None:
            return
        if space.owner_instance_id != event.from_instance:
            log.warning(
                "owner statement for %s from non-owner %s — dropping",
                space_id,
                event.from_instance,
            )
            return
        statement = event.payload.get("owner_statement")
        if not isinstance(statement, dict):
            return
        try:
            verified = verify_owner_statement(
                statement,
                space_id=space_id,
                owner_instance_id=space.owner_instance_id,
                authority_pk_hex=str(statement.get("authority_pk") or ""),
            )
        except ValueError as exc:
            log.warning("owner statement for %s refused — %s", space_id, exc)
            return
        statement_json = orjson.dumps(statement, option=orjson.OPT_SORT_KEYS).decode()
        pinned = (
            str(space.identity_public_key or "").lower(),
            space.authority_key_epoch,
        )
        if (verified.authority_pk_hex, verified.authority_key_epoch) == pinned:
            await store_owner_statement(self._space_repo, space_id, statement_json)
            return
        log.warning(
            "space %s: the owner names authority key epoch %d, we pinned epoch "
            "%d through an inviter — the owner wins; ending the inviter's trust",
            space_id,
            verified.authority_key_epoch,
            space.authority_key_epoch,
        )
        await self._space_repo.set_invited_by(space_id, None)
        # The answer carries the owner's statement, not its authority cert:
        # the statement alone is owner-identity-signed for the new key and
        # epoch, so the pin moves on it; the cert (and the rest of the
        # owner's config) arrives with the owner's next config / snapshot.
        if verified.authority_key_epoch > space.authority_key_epoch and (
            await self._space_repo.adopt_authority_key(
                space_id, verified.authority_pk_hex, verified.authority_key_epoch
            )
        ):
            await store_owner_statement(self._space_repo, space_id, statement_json)

    async def _on_instance_left(self, event: FederationEvent) -> None:
        """A member household left (all its seats, or ``user_id``'s).

        On the space's host (v_49) the service ends that household's seat(s)
        — only ever the §24.11-authenticated sender's, whatever the payload
        names — drops its ``space_instances`` row with its last seat, gossips
        the change and rotates the content key. Anywhere else the old
        meaning stands: stop fanning out to that household.
        """
        space_id = event.space_id or str(event.payload.get("space_id") or "")
        if not space_id:
            return
        if self._space_service is not None:
            raw_user = event.payload.get("user_id")
            user_id = str(raw_user) if isinstance(raw_user, str) and raw_user else None
            if await self._space_service.on_remote_member_left(
                space_id, event.from_instance, user_id
            ):
                return
        await self._space_repo.remove_space_instance(space_id, event.from_instance)

    async def _ban_is_authoritative(
        self, event: FederationEvent, space_id: str
    ) -> bool:
        """Whether a ban / unban (P7b) speaks for ``space_id``'s authority.

        A ban is a statement about somebody else's standing in a space, and
        ``ban_member`` both inserts the ban row and deletes the member — so
        an unauthenticated one is a household evicting the space's own
        owner. Two things must hold, judged on THIS household's own rows:

        * the §24.11-authenticated sender is a seed holder here: the owner,
          or — delegation on — a household holding a live ``admin`` seat
          in our roster mirror (:func:`may_sign_pages`). So the OWNER takes
          a delegated admin's ban (leak L1: before, it refused it, and the
          banned person came back through the owner's link), and a plain
          member cannot replay a signed ban it saw (e.g. after an unban);
        * the payload carries a valid space-authority signature under the
          key we pin (``spaces.identity_public_key``) — proof the sender
          holds the seed, bound to the target it names.

        An unknown space is refused: no key to verify against."""
        space = await self._space_repo.get(space_id)
        if space is None:
            log.warning(
                "%s for unknown space %s from %s — dropping",
                event.event_type,
                space_id,
                event.from_instance,
            )
            return False
        if not await may_sign_pages(self._seat_repo, space, event.from_instance):
            log.warning(
                "%s for %s from %s — not a seed holder of the space here; dropping",
                event.event_type,
                space_id,
                event.from_instance,
            )
            return False
        if not authority_payload_verified(
            event_type=event.event_type.value,
            space_id=space_id,
            payload=event.payload,
            space_public_key_hex=str(space.identity_public_key or ""),
        ):
            log.warning(
                "%s for %s from %s — no valid space-authority signature; dropping",
                event.event_type,
                space_id,
                event.from_instance,
            )
            return False
        return True

    @staticmethod
    def _ban_target(event: FederationEvent) -> tuple[str, str]:
        """``(user_id, instance_id)`` of a ban: exactly one is non-empty, or
        both are empty (malformed)."""
        raw_user = event.payload.get("user_id")
        raw_inst = event.payload.get("instance_id")
        user_id = raw_user if isinstance(raw_user, str) else ""
        instance_id = raw_inst if isinstance(raw_inst, str) else ""
        if bool(user_id) == bool(instance_id):
            return "", ""
        return user_id, instance_id

    async def _refused_target(
        self, event: FederationEvent, space_id: str, user_id: str, instance_id: str
    ) -> bool:
        """A target only the owner may name (its own household's people) —
        or, for a household, the owner household itself, which nobody
        bans."""
        if user_id:
            return await self._names_the_owner_household(event, space_id, user_id)
        space = await self._space_repo.get(space_id)
        if space is None or await touches_owner_household(
            self._space_repo,
            self._seat_repo,
            space,
            user_id="",
            instance_id=instance_id,
        ):
            log.warning(
                "%s for %s names the owner household — dropping",
                event.event_type,
                space_id,
            )
            return True
        return False

    async def _names_the_owner_household(
        self, event: FederationEvent, space_id: str, user_id: str
    ) -> bool:
        """A ban / unban from anyone but the owner (a seed-holding admin)
        that names a person of the owner household: refused — only the
        owner decides about its own people.

        Three readings, one per place we can be: the owner's seat (any
        household; a stub may lack ``owner_user_id``); on the OWNER
        household itself, any of our own people (P7b Fable review C1 — the
        host keeps neither ``owner_user_id`` nor remote seat rows for its
        own people, so the roster-mirror check below missed there); and on
        a member household, the owner household's seats in our mirror
        (:func:`touches_owner_household`)."""
        space = await self._space_repo.get(space_id)
        if space is None or event.from_instance == space.owner_instance_id:
            return False
        if (
            user_id == await self._owner_user_id(space_id)
            or await self._our_person_on_the_owner(space, user_id)
            or await touches_owner_household(
                self._space_repo, self._seat_repo, space, user_id=user_id
            )
        ):
            log.warning(
                "%s for %s from %s names the owner household's user — dropping",
                event.event_type,
                space_id,
                event.from_instance,
            )
            return True
        return False

    async def _our_person_on_the_owner(self, space: Space, user_id: str) -> bool:
        """On the owner household: is ``user_id`` one of our people (seated
        or not)? Without the user directory every id counts (fail closed)."""
        own = self._federation.own_instance_id if self._federation else None
        if not own or space.owner_instance_id != own:
            return False
        if self._users is None:
            return True
        return await self._users.get_by_user_id(user_id) is not None

    async def _claims_the_owner_as_banner(
        self, event: FederationEvent, space_id: str, banned_by: str | None
    ) -> bool:
        """A ban from anyone but the owner household naming the OWNER as its
        banner (P7b Fable review M2): the sender's word, and it would make a
        ban no admin may lift, blamed on the owner. Refused."""
        if not banned_by:
            return False
        space = await self._space_repo.get(space_id)
        if space is None or event.from_instance == space.owner_instance_id:
            return False
        if banned_by != await self._owner_user_id(space_id):
            return False
        log.warning(
            "%s for %s from %s names the owner as its banner — dropping",
            event.event_type,
            space_id,
            event.from_instance,
        )
        return True

    async def _on_banned(self, event: FederationEvent) -> None:
        """A person or household ban (P7b) from a seed holder of the space:
        stored for every seating path and the §24.11 ban step here. The
        seats themselves end through the LEFT gossip the ban sent."""
        space_id = event.space_id or str(event.payload.get("space_id") or "")
        user_id, instance_id = self._ban_target(event)
        if not space_id or not (user_id or instance_id):
            return
        if not await self._ban_is_authoritative(event, space_id):
            return
        if await self._refused_target(event, space_id, user_id, instance_id):
            return
        reason = str(event.payload.get("reason") or "")[:500] or None
        banned_by = event.payload.get("banned_by")
        if await self._claims_the_owner_as_banner(
            event, space_id, str(banned_by) if banned_by else None
        ):
            return
        # The owner household's ban becomes the owner's even over an
        # earlier admin's (re-review I-B); anyone else's keeps the first.
        space = await self._space_repo.get(space_id)
        owner_ban = space is not None and await is_owner_ban(
            self._space_repo,
            space,
            event.from_instance,
            str(banned_by) if banned_by else None,
        )
        if instance_id:
            await self._space_repo.ban_household(
                space_id,
                instance_id,
                reason=reason,
                banned_by=str(banned_by) if banned_by else None,
                owner_ban=owner_ban,
            )
            return
        await self._space_repo.ban_member(
            space_id=space_id,
            user_id=user_id,
            banned_by=str(banned_by) if banned_by else event.from_instance,
            reason=reason,
            owner_ban=owner_ban,
        )
        # The ban dropped the person's seat: with our last person gone the
        # household leaves the space.
        await self._release(space_id)
        await self._bus.publish(
            RemoteSpaceMemberBanned(
                space_id=space_id,
                user_id=user_id,
                banned_by=str(banned_by) if banned_by else None,
            )
        )

    async def _on_unbanned(self, event: FederationEvent) -> None:
        """The unban of a person or household (P7b, leak L2: an unban used
        to stay on the household that made it, so members kept refusing
        the person's items)."""
        space_id = event.space_id or str(event.payload.get("space_id") or "")
        user_id, instance_id = self._ban_target(event)
        if not space_id or not (user_id or instance_id):
            return
        if not await self._ban_is_authoritative(event, space_id):
            return
        if await self._refused_target(event, space_id, user_id, instance_id):
            return
        if await self._lifts_the_owners_ban(event, space_id, user_id, instance_id):
            return
        if instance_id:
            await self._space_repo.unban_household(space_id, instance_id)
        else:
            await self._space_repo.unban_member(space_id, user_id)

    async def _lifts_the_owners_ban(
        self, event: FederationEvent, space_id: str, user_id: str, instance_id: str
    ) -> bool:
        """An unban from anyone but the owner household of a ban the OWNER
        made: refused (P7b review finding 5 — only the owner lifts the
        owner's ban; an admin lifts an admin's or an unknown banner's)."""
        space = await self._space_repo.get(space_id)
        if space is None or event.from_instance == space.owner_instance_id:
            return False
        banner = await self._space_repo.ban_banned_by(
            space_id, user_id=user_id or None, instance_id=instance_id or None
        )
        if not banner or banner != await self._owner_user_id(space_id):
            return False
        log.warning(
            "%s for %s from %s would lift the owner's ban — dropping",
            event.event_type,
            space_id,
            event.from_instance,
        )
        return True

    async def _owner_user_id(self, space_id: str) -> str | None:
        """The owner's user id here (:func:`owner_user_id_here`)."""
        return await owner_user_id_here(self._space_repo, space_id)

    async def _on_age_gate(self, event: FederationEvent) -> None:
        """§CP.F1 — the host set/changed the space's min_age.

        Older peers may still ship ``target_audience`` in the payload; we
        ignore it (the age gate is ``min_age``-only now).
        """
        space_id = event.space_id or str(event.payload.get("space_id") or "")
        if not space_id:
            return
        space = await self._space_repo.get(space_id)
        if space is None:
            return
        # Host authority: the age gate is only valid from the owning
        # instance. Without this a malicious paired peer could send
        # SPACE_AGE_GATE_UPDATED for a space WE host and lower our gate to
        # 0, disabling child-protection enforcement (mirrors the
        # SPACE_MEMBER_ROLE_CHANGED host-authority guard).
        if space.owner_instance_id != event.from_instance:
            log.debug(
                "SPACE_AGE_GATE_UPDATED for %s from non-host %s — dropping",
                space_id,
                event.from_instance,
            )
            return
        p = event.payload
        min_age = p.get("min_age")
        if min_age is None:
            return
        # Reject a min_age outside the allowed set before it hits the
        # schema CHECK (a non-conforming peer would otherwise abort the
        # update).
        try:
            coerced_min_age = int(min_age)
        except TypeError, ValueError:
            log.warning(
                "SPACE_AGE_GATE_UPDATED for %s: non-int min_age %r",
                space_id,
                min_age,
            )
            return
        if coerced_min_age not in _VALID_MIN_AGES:
            log.warning(
                "SPACE_AGE_GATE_UPDATED for %s: ignoring invalid min_age %r",
                space_id,
                min_age,
            )
            return
        await self._space_repo.update_age_gate(space_id, min_age=coerced_min_age)

    async def _on_catch_up(self, event: FederationEvent) -> None:
        """§13 ``SPACE_CONFIG_CATCH_UP`` — a peer announces the sequence
        number of the latest config it has.

        * ``remote_seq < local_seq`` → we're ahead: push our authoritative
          ``SPACE_CONFIG_CHANGED`` to the requester so they apply it.
        * ``remote_seq == local_seq`` → nothing to do (in sync).
        * ``remote_seq > local_seq`` → we're behind: we log; the peer
          that is ahead will push us their copy when *they* hit their
          own catch-up handler.
        """
        space_id = event.space_id or str(event.payload.get("space_id") or "")
        if not space_id:
            return
        remote_seq = int(event.payload.get("sequence") or 0)
        space = await self._space_repo.get(space_id)
        if space is None:
            log.debug(
                "SPACE_CONFIG_CATCH_UP for unknown space %s from %s",
                space_id,
                event.from_instance,
            )
            return
        local_seq = int(space.config_sequence or 0)
        if remote_seq > local_seq:
            log.info(
                "SPACE_CONFIG_CATCH_UP %s: we are behind peer %s (local=%d remote=%d)",
                space_id,
                event.from_instance,
                local_seq,
                remote_seq,
            )
        elif remote_seq < local_seq:
            log.debug(
                "SPACE_CONFIG_CATCH_UP %s: peer %s is behind us "
                "(local=%d remote=%d); replaying latest config",
                space_id,
                event.from_instance,
                local_seq,
                remote_seq,
            )
            await self._push_config_to(event.from_instance, space)

    async def _push_config_to(
        self,
        to_instance_id: str,
        space: Space,
    ) -> None:
        """Send ``SPACE_CONFIG_CHANGED`` to *to_instance_id* so they can
        catch their cached copy up to our sequence number."""
        if self._federation is None:
            log.debug("config catch-up requested but federation not wired")
            return
        # Ship both the flat fields (the existing catch-up shape, kept
        # for back-compat with peers that read them directly) AND a
        # ``space_meta`` blob — the same shape the §D1b inbound stub
        # writer consumes everywhere else. The latter is what lets
        # a remote-stub holder apply a rename without us having to
        # teach the consumer about the legacy flat layout.
        payload = {
            "space_id": space.id,
            "sequence": space.config_sequence,
            "event_type": "snapshot",
            "name": space.name,
            "description": space.description,
            "emoji": space.emoji,
            "join_mode": space.join_mode.value,
            "space_type": space.space_type.value,
            "features": space.features.to_wire_dict(),
            "retention_days": space.retention_days,
            # v_44 — the owner's catch-up carries its cert for the current
            # authority key, so a lagging member re-pins from it.
            "space_meta": space_metadata_for_federation(
                space,
                authority_cert=owner_authority_cert_via(self._federation, space),
                owner_statement=owner_statement_via(self._federation, space),
            ),
        }
        try:
            await self._federation.send_event(
                to_instance_id=to_instance_id,
                event_type=FederationEventType.SPACE_CONFIG_CHANGED,
                payload=payload,
                # The routing field too (v_88): a household reached only
                # through a GFS gets it on THIS space's mailbox.
                space_id=space.id,
            )
        except Exception as exc:  # pragma: no cover
            log.warning("SPACE_CONFIG_CATCH_UP push failed: %s", exc, exc_info=True)


def _utc(value: object) -> datetime | None:
    """An ISO-8601 / SQLite ``datetime('now')`` string as an aware UTC
    datetime (naive values are UTC); ``None`` when unreadable."""
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)
