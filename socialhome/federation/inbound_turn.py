"""A DataChannel's inbound turn, handed back by a handler whose remaining
work is a send over the mesh.

A peer's DataChannel frames are handled one at a time, in order
(:meth:`FederationTransport._inbound_factory`). Over a DataChannel that
serial loop is the only ordering a sender gets — its send returns at once,
unlike an HTTPS-inbox POST, which answers only after the event was handled
— so handlers keep it by default. It breaks when a handler waits for a
reply that comes back on the same channel: a route discovery, whose
SPACE_ROUTE_FOUND the neighbour returns over that very link. The reply sits
unread behind the handler waiting for it, and the discovery can only time
out (federation-demo ``mesh-direct``: d's ANSWER to c's OFFER, routed
through b, needed a fresh route; b's ROUTE_FOUND was read 90 ms after d
gave up).

So the turn is handed back explicitly (:func:`yield_inbound_turn`), only at
a call site whose remaining work does not depend on the frames behind it —
each one audited for that: the RTC signal to a household reached only
over the mesh (:meth:`FederationService.send_link_signal`), and the §25.6
sync replies to one — the ``SPACE_SYNC_COMPLETE`` after a stream's
sentinel and the relay BEGIN after ``SPACE_SYNC_DIRECT_FAILED`` (both only
toward a provider of a session we opened). Not the refusal of a
``SPACE_SYNC_BEGIN``: further handlers of that event run after it, and any
household can provoke one. The receive loop then reads
on while the handler finishes as its own (tracked) task. Never yield from a
shared helper such as route discovery: every handler below it would lose
its ordering without saying so. Outside a DataChannel handler (an
HTTPS-inbox request, a scheduler) the yield is a no-op.
"""

from __future__ import annotations

import asyncio
from contextvars import ContextVar, Token

#: Handlers of one DataChannel that may run on past their turn at once.
#: Past it the next handler that yields keeps the channel to its end — the
#: behaviour before turns could be handed back (its route discovery may
#: then time out). Small on purpose: each yielded handler may own a route
#: discovery flood.
MAX_YIELDED_INBOUND: int = 4

#: The current handler's turn and the task that holds it, in a one-slot
#: holder: emptied when the handler ends (:func:`release_turn`). Only that
#: task may yield it — a task the handler spawned inherits this context but
#: not the handler's remaining work, so its yield is a no-op (Fable round 2).
_turn: ContextVar[list[tuple[asyncio.Event, asyncio.Task | None]] | None] = ContextVar(
    "fed_inbound_turn",
    default=None,
)


def hold_turn(
    turn: asyncio.Event,
) -> Token[list[tuple[asyncio.Event, asyncio.Task | None]] | None]:
    """Make *turn* the current task's turn (the receive loop waits on it).
    Returns the token for :func:`release_turn`."""
    return _turn.set([(turn, asyncio.current_task())])


def release_turn(
    token: Token[list[tuple[asyncio.Event, asyncio.Task | None]] | None],
) -> None:
    """Undo :func:`hold_turn`; tasks spawned meanwhile lose the turn too."""
    holder = _turn.get()
    if holder is not None:
        holder.clear()
    _turn.reset(token)


def yield_inbound_turn() -> None:
    """Hand the current DataChannel turn back before waiting on the mesh,
    so the frames behind this handler — the reply among them — are read.
    No-op when the caller holds no turn: outside a handler, after its
    handler ended, or in a task the handler spawned."""
    holder = _turn.get()
    if holder and holder[0][1] is asyncio.current_task():
        holder[0][0].set()
