"""Mesh seats (v_98, owner-approved design 2026-11-29).

Two member households of a space that reach each other only over the mesh —
neither paired nor seated through a GFS — hold no ``remote_instances`` row
for each other, so a file one of them wants from the other could only crawl
through the households in between. When a direct fetch is about to ask such
a holder (``SpaceMediaWanted`` / ``SpaceMediaDirect``), the reader first asks
it for a seat: :meth:`MeshSeats.ensure`.

**The handshake.** One event, ``SPACE_SEAT_CARD``, that only ever travels as
a ``SPACE_ROUTED`` inner — sealed end to end to the target and signed by the
origin, so the households in between read nothing and forge nothing:

* request (reader → holder): ``{space_id, card, nonce}``;
* answer (holder → reader, the reply leg of that route): ``{space_id, card,
  nonce, answer: true}``.

``card`` is the household's own member card (v_89, :mod:`.member_card`) —
self-certifying, its key-wrap key bound to its identity; no new crypto shape.

**Trust** (each side, fail closed): the event arrived routed with a verified
origin signature (the routed handler) and passed the space's ban gate; the
card derives to that origin (:func:`~.member_card.verify_card` with the
expected id; the seat writer checks the key-wrap binding again); our own
roster mirror shows the other household with a live seat in ``space_id`` and
a local person holds a seat there (:func:`seated_together`); the reader takes
an answer only for its own request in flight (its nonce, on the reply leg).
Then each side seats the other from its card — the v_89 directory seat
(static-static keys from the two key-wrap keys, identical on both sides),
marked ``seat_via_mesh``.

**What the seat is for.** The two may open a direct WebRTC link (signalled
over the mesh) or use each other's web address for a file — the owner's
2026-11-29 extension of the 2026-11-28 rule: households seated together in a
shared space may connect directly, however they met. While no link is up,
:meth:`FederationService.send_event` sends to a mesh seat as
``SPACE_ROUTED``, exactly the route it took before.

**Lifetime.** The seat-ended path every seat has
(``SpaceService.end_space_session_if_unused`` →
``revoke_space_session_if_orphaned``): once the household holds no seat in a
space we share, the row goes. Idle links are reaped as for any seat.

**Abuse bounds.** Reader: one handshake in flight per holder, an unanswered
or refused holder not asked again for :data:`READER_BACKOFF_S`, at most
:data:`READER_PER_MINUTE` handshakes a minute. Holder: one answer per
requester per :data:`ANSWER_GAP_S` (a repeat from a household already seated
over the mesh re-sends the card and seats nothing new), at most
:data:`HOLDER_NEW_SEATS_PER_HOUR` new seats an hour.

**Cost.** Once per pair of households, on the first direct fetch between
them: one route discovery when none is cached, one sealed request and one
sealed answer of ~1.5 KiB each through the households in between. Nothing to
anyone else; nothing on a GFS.
"""

from __future__ import annotations

import asyncio
import logging
import secrets
import time
from collections import OrderedDict, deque
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Any, Protocol

from ..domain.federation import (
    DeliveryResult,
    FederationEvent,
    FederationEventType,
    InstanceSource,
    PairingStatus,
)
from ..domain.federation_capabilities import FederationCapability
from ..domain.member_card import InvalidMemberCard, MemberCard
from .member_card import verify_card

if TYPE_CHECKING:
    from ..repositories.space_remote_member_repo import AbstractSpaceRemoteMemberRepo
    from ..repositories.space_repo import AbstractSpaceRepo

log = logging.getLogger(__name__)

#: How long the reader waits for the holder's answer (a route discovery,
#: one sealed request through the mesh and its reply).
ANSWER_WAIT_S: float = 20.0
#: A holder that did not answer (refused, or unreachable) is not asked
#: again for this long.
READER_BACKOFF_S: float = 3600.0
#: Handshakes a reader starts per minute, all holders together.
READER_PER_MINUTE: int = 10
#: A holder answers one requester at most once per this many seconds.
ANSWER_GAP_S: float = 600.0
#: New seats a holder makes per hour, all requesters together.
HOLDER_NEW_SEATS_PER_HOUR: int = 60
#: Households remembered for back-off / answer gaps (oldest forgotten).
MAX_TRACKED: int = 4096
_MAX_NONCE_CHARS: int = 64


class _Federation(Protocol):
    @property
    def own_instance_id(self) -> str: ...

    async def space_member_supports(
        self, instance_id: str, *, min_version: int
    ) -> bool: ...

    async def direct_reachable(self) -> bool: ...

    async def send_with_mesh_fallback(
        self,
        *,
        to_instance_id: str,
        event_type: FederationEventType,
        payload: dict,
        space_id: str | None = None,
    ) -> DeliveryResult: ...


class _Instances(Protocol):
    async def get_instance(
        self, instance_id: str, *, include_unpairing: bool = False
    ) -> Any: ...


async def seated_together(
    spaces: AbstractSpaceRepo,
    seats: AbstractSpaceRemoteMemberRepo,
    space_id: str,
    instance_id: str,
) -> bool:
    """Whether household *instance_id* holds a live seat in *space_id* in our
    roster mirror and a local person holds a seat there too — the condition
    for two households to connect directly (owner 2026-11-28 / 2026-11-29).
    Fail closed."""
    if not space_id or not instance_id:
        return False
    try:
        if not await seats.list_for_instance(
            space_id, instance_id, include_tombstoned=False
        ):
            return False
        return bool(await spaces.list_local_member_user_ids(space_id))
    except Exception:
        log.warning(
            "mesh seat: seats of %s in %s not read",
            instance_id,
            space_id,
            exc_info=True,
        )
        return False


class _InFlight:
    """One handshake of ours with one holder: the nonce asked under, the
    holder's verified card once it answers, and the outcome every caller
    waiting on this holder reads."""

    __slots__ = ("answer", "nonce", "outcome", "space_id")

    def __init__(self, nonce: str, space_id: str) -> None:
        loop = asyncio.get_running_loop()
        self.nonce = nonce
        self.space_id = space_id
        self.answer: asyncio.Future[MemberCard] = loop.create_future()
        self.outcome: asyncio.Future[bool] = loop.create_future()


class MeshSeats:
    """The ``SPACE_SEAT_CARD`` handshake, both sides."""

    __slots__ = (
        "_answered",
        "_backoff",
        "_clock",
        "_fed",
        "_in_flight",
        "_instances",
        "_new_seats",
        "_own_card",
        "_reply",
        "_seat",
        "_started",
        "_together",
    )

    def __init__(
        self,
        *,
        federation: _Federation,
        instances: _Instances,
        seated_together: Callable[[str, str], Awaitable[bool]],
        own_card: Callable[[str], Awaitable[MemberCard]],
        seat: Callable[[MemberCard], Awaitable[None]],
        reply: Callable[[str, dict], Awaitable[None]],
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._fed = federation
        self._instances = instances
        self._together = seated_together
        self._own_card = own_card
        #: Seats a household from its verified card, marked as a mesh seat
        #: (``seat_directory_member(card, via_mesh=True)``).
        self._seat = seat
        #: Answers on the reply leg of a request's route
        #: (``SpaceRoutedHandler.send_routed_reply``).
        self._reply = reply
        self._clock = clock
        #: Reader: holder → the handshake in flight with it.
        self._in_flight: dict[str, _InFlight] = {}
        #: Reader: holder → monotonic time until which it is not asked.
        self._backoff: OrderedDict[str, float] = OrderedDict()
        #: Reader: when the handshakes of the last minute started.
        self._started: deque[float] = deque()
        #: Holder: requester → monotonic time of its last answer.
        self._answered: OrderedDict[str, float] = OrderedDict()
        #: Holder: when the new seats of the last hour were made.
        self._new_seats: deque[float] = deque()

    # ── Reader ──────────────────────────────────────────────────────────

    async def ensure(self, holder: str, space_id: str) -> bool:
        """Whether we hold a confirmed row for *holder* now — a mesh seat
        made just now if we held none and it may be made. A caller that
        finds a handshake with *holder* already in flight waits for it
        (several files from one holder start one handshake). Never
        raises."""
        try:
            return await self._ensure(holder, space_id)
        except Exception:
            log.warning("mesh seat with %s not made", holder, exc_info=True)
            return False

    async def _ensure(self, holder: str, space_id: str) -> bool:
        if not holder or not space_id or holder == self._fed.own_instance_id:
            return False
        running = self._in_flight.get(holder)
        if running is not None:
            return await asyncio.shield(running.outcome)
        row = await self._instances.get_instance(holder, include_unpairing=True)
        if row is not None:
            return row.status is PairingStatus.CONFIRMED
        running = self._in_flight.get(holder)
        if running is not None:  # started while we read the row
            return await asyncio.shield(running.outcome)
        # Reserved before any further await (Fable review I1): the bounds
        # are checked and taken in one step.
        if not self._reserve_slot(holder):
            return False
        flight = self._in_flight[holder] = _InFlight(
            secrets.token_urlsafe(16), space_id
        )
        ok = False
        try:
            ok = await self._handshake(holder, space_id, flight)
        finally:
            if self._in_flight.get(holder) is flight:
                del self._in_flight[holder]
            if not flight.outcome.done():
                flight.outcome.set_result(ok)
        return ok

    def _reserve_slot(self, holder: str) -> bool:
        """Synchronous: *holder* not backed off and a handshake left this
        minute — then one is counted."""
        now = self._clock()
        if self._backoff.get(holder, float("-inf")) > now:
            return False
        while self._started and self._started[0] <= now - 60.0:
            self._started.popleft()
        if len(self._started) >= READER_PER_MINUTE:
            log.info(
                "mesh seat: %s not asked — %d handshakes this minute",
                holder,
                READER_PER_MINUTE,
            )
            return False
        self._started.append(now)
        return True

    async def _handshake(self, holder: str, space_id: str, flight: _InFlight) -> bool:
        if not (
            await self._fed.space_member_supports(
                holder, min_version=FederationCapability.MIN_FOR_MESH_SEAT
            )
            and await self._fed.direct_reachable()
            and await self._together(space_id, holder)
        ):
            return False
        card = await self._own_card(space_id)
        result = await self._fed.send_with_mesh_fallback(
            to_instance_id=holder,
            event_type=FederationEventType.SPACE_SEAT_CARD,
            payload={
                "space_id": space_id,
                "card": card.to_wire(),
                "nonce": flight.nonce,
            },
            space_id=space_id,
        )
        if not result.ok:
            log.info("mesh seat: request to %s not sent (%s)", holder, result.error)
            self._back_off(holder)
            return False
        try:
            theirs = await asyncio.wait_for(
                asyncio.shield(flight.answer), ANSWER_WAIT_S
            )
        except TimeoutError:
            log.info("mesh seat: %s did not answer — backing off", holder)
            self._back_off(holder)
            return False
        # Seated together still (the wait may have outlived the seat), and
        # still no row of another kind.
        if not await self._together(space_id, holder):
            log.info("mesh seat: %s no longer seated with us in %s", holder, space_id)
            return False
        if await self._instances.get_instance(holder, include_unpairing=True) is None:
            await self._seat(theirs)
        log.info("mesh seat: seated %s over the mesh (space %s)", holder, space_id)
        row = await self._instances.get_instance(holder)
        return row is not None and row.status is PairingStatus.CONFIRMED

    def _back_off(self, holder: str) -> None:
        self._backoff[holder] = self._clock() + READER_BACKOFF_S
        self._backoff.move_to_end(holder)
        while len(self._backoff) > MAX_TRACKED:
            self._backoff.popitem(last=False)

    # ── Both: the inbound event ─────────────────────────────────────────

    async def on_seat_card(self, event: FederationEvent) -> None:
        """``SPACE_SEAT_CARD`` — a request (we hold the file) or the answer
        to our own request. Taken only as a ``SPACE_ROUTED`` inner. Never
        raises (a failure is logged, never re-run by the dispatcher)."""
        try:
            await self._on_seat_card(event)
        except Exception:
            log.warning(
                "mesh seat: card from %s not handled",
                event.from_instance,
                exc_info=True,
            )

    async def _on_seat_card(self, event: FederationEvent) -> None:
        if not event.routed_path:
            log.warning(
                "mesh seat: %s sent a seat card outside a routed envelope — dropped",
                event.from_instance,
            )
            return
        p = event.payload if isinstance(event.payload, dict) else {}
        space_id = str(p.get("space_id") or "")
        nonce = p.get("nonce")
        if (
            not space_id
            or not isinstance(nonce, str)
            or not 0 < len(nonce) <= _MAX_NONCE_CHARS
        ):
            return
        if p.get("answer") is True:
            self._on_answer(event, space_id, nonce, p.get("card"))
        else:
            await self._on_request(event, space_id, nonce, p.get("card"))

    @staticmethod
    def _card_of(raw: object, origin: str) -> MemberCard | None:
        """*raw* as *origin*'s own card at v_98 or above, else ``None``."""
        try:
            card = verify_card(raw, expected_instance_id=origin)
        except InvalidMemberCard as exc:
            log.warning("mesh seat: bad card from %s (%s)", origin, exc)
            return None
        if card.proto_version < FederationCapability.MIN_FOR_MESH_SEAT:
            # Fable M7: never a seat row below the version that made it.
            log.warning("mesh seat: %s sent a card below v_98", origin)
            return None
        return card

    def _on_answer(
        self, event: FederationEvent, space_id: str, nonce: str, raw: object
    ) -> None:
        flight = self._in_flight.get(event.from_instance)
        if (
            # The reply leg of our own route — never a forward leg.
            event.routed_route_id is not None
            or flight is None
            or flight.answer.done()
            or not secrets.compare_digest(flight.nonce, nonce)
            or flight.space_id != space_id
        ):
            log.info(
                "mesh seat: an answer from %s we did not ask for — dropped",
                event.from_instance,
            )
            return
        card = self._card_of(raw, event.from_instance)
        if card is not None:
            flight.answer.set_result(card)

    async def _on_request(
        self, event: FederationEvent, space_id: str, nonce: str, raw: object
    ) -> None:
        requester = event.from_instance
        route_id = event.routed_route_id
        if route_id is None:
            return  # a request opens a route; only its reply leg has none
        card = self._card_of(raw, requester)
        if card is None:
            return
        # Checked and taken in one step, before any await (Fable review I2):
        # parallel requests from one household get one answer at most.
        now = self._clock()
        if self._answered.get(requester, float("-inf")) > now - ANSWER_GAP_S:
            log.info(
                "mesh seat: %s answered within the last 10 min — dropped", requester
            )
            return
        self._answered[requester] = now
        self._answered.move_to_end(requester)
        while len(self._answered) > MAX_TRACKED:
            self._answered.popitem(last=False)
        row = await self._instances.get_instance(requester, include_unpairing=True)
        if row is not None and not (
            row.status is PairingStatus.CONFIRMED
            and row.source is InstanceSource.SPACE_SESSION
            and row.seat_via_mesh
        ):
            # A pairing, a seat of another kind, a handshake or an unpair in
            # progress: never replaced from here.
            log.info("mesh seat: %s already has another row here — refused", requester)
            return
        if not await self._together(space_id, requester):
            log.info(
                "mesh seat: %s is not seated with us in %s — refused",
                requester,
                space_id,
            )
            return
        if row is None:
            while self._new_seats and self._new_seats[0] <= now - 3600.0:
                self._new_seats.popleft()
            if len(self._new_seats) >= HOLDER_NEW_SEATS_PER_HOUR:
                log.warning(
                    "mesh seat: %d new seats this hour — %s refused",
                    HOLDER_NEW_SEATS_PER_HOUR,
                    requester,
                )
                return
            await self._seat(card)
            self._new_seats.append(now)
        ours = await self._own_card(space_id)
        await self._reply(
            route_id,
            {
                "space_id": space_id,
                "card": ours.to_wire(),
                "nonce": nonce,
                "answer": True,
            },
        )
        log.info(
            "mesh seat: seated %s over the mesh and answered (space %s)",
            requester,
            space_id,
        )


__all__ = ["MeshSeats", "seated_together"]
