"""Mesh seats (v_98): two member households of a space that reach each
other only over the mesh seat each other on demand — ``SPACE_SEAT_CARD`` as
a ``SPACE_ROUTED`` inner, the member card inside."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from types import SimpleNamespace

import pytest

from socialhome.crypto import (
    b64url_encode,
    derive_instance_id,
    generate_identity_keypair,
    generate_x25519_keypair,
    sign_ed25519,
)
from socialhome.domain.federation import (
    DeliveryResult,
    FederationEvent,
    FederationEventType,
    InstanceSource,
    PairingStatus,
)
from socialhome.domain.federation_capabilities import FederationCapability
from socialhome.domain.member_card import MemberCard
from socialhome.federation import mesh_seat as ms
from socialhome.federation.member_card import build_card
from socialhome.federation.mesh_seat import MeshSeats, seated_together

SPACE = "space-1"


def _household() -> SimpleNamespace:
    ident = generate_identity_keypair()
    kw = generate_x25519_keypair()
    return SimpleNamespace(
        seed=ident.private_key,
        pk=ident.public_key,
        id=derive_instance_id(ident.public_key),
        kw_pub=kw.public_key,
        kw_sig=b64url_encode(sign_ed25519(ident.private_key, kw.public_key)),
    )


def _card(h: SimpleNamespace) -> MemberCard:
    return build_card(
        instance_id=h.id,
        identity_seed=h.seed,
        identity_pk=h.pk,
        keywrap_pk=h.kw_pub,
        keywrap_sig=h.kw_sig,
        proto_version=FederationCapability.MIN_FOR_MESH_SEAT,
        rev=1,
        mailbox=None,
    )


class _Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


@dataclass
class _Side:
    """One household: its fakes and its :class:`MeshSeats`."""

    me: SimpleNamespace
    clock: _Clock
    rows: dict = field(default_factory=dict)
    claims: dict = field(default_factory=dict)
    together: set = field(default_factory=set)
    direct: bool = True
    seated: list = field(default_factory=list)
    sent: list = field(default_factory=list)
    replies: list = field(default_factory=list)
    send_ok: bool = True
    seats: MeshSeats | None = None
    #: The other side's handler (the mesh between them), or ``None``.
    peer: _Side | None = None

    # ── the federation surface MeshSeats reads ──
    @property
    def own_instance_id(self) -> str:
        return self.me.id

    async def space_member_supports(self, iid: str, *, min_version: int) -> bool:
        return self.claims.get(iid, 0) >= min_version

    async def direct_reachable(self) -> bool:
        return self.direct

    async def send_with_mesh_fallback(self, **kw) -> DeliveryResult:
        self.sent.append(kw)
        if self.send_ok and self.peer is not None:
            await self.peer.seats.on_seat_card(
                FederationEvent(
                    msg_id="m",
                    event_type=kw["event_type"],
                    from_instance=self.me.id,
                    to_instance=self.peer.me.id,
                    timestamp="t",
                    payload=kw["payload"],
                    routed_path=[self.me.id, "relay", self.peer.me.id],
                    routed_route_id="route-1",
                )
            )
        return DeliveryResult(instance_id=kw["to_instance_id"], ok=self.send_ok)

    async def get_instance(self, iid: str, *, include_unpairing: bool = False):
        return self.rows.get(iid)


def _side(me=None, clock=None) -> _Side:
    side = _Side(me=me or _household(), clock=clock or _Clock())

    async def _together(space_id: str, iid: str) -> bool:
        return (space_id, iid) in side.together

    async def _own_card(space_id: str) -> MemberCard:
        return _card(side.me)

    async def _seat(card: MemberCard) -> None:
        side.seated.append(card)
        side.rows[card.instance_id] = SimpleNamespace(
            id=card.instance_id,
            status=PairingStatus.CONFIRMED,
            source=InstanceSource.SPACE_SESSION,
            seat_via_mesh=True,
        )

    async def _reply(route_id: str, payload: dict) -> None:
        side.replies.append((route_id, payload))
        if side.peer is not None:
            await side.peer.seats.on_seat_card(
                FederationEvent(
                    msg_id="r",
                    event_type=FederationEventType.SPACE_SEAT_CARD,
                    from_instance=side.me.id,
                    to_instance=side.peer.me.id,
                    timestamp="t",
                    payload=payload,
                    routed_path=[side.me.id, "relay", side.peer.me.id],
                )
            )

    side.seats = MeshSeats(
        federation=side,
        instances=side,
        seated_together=_together,
        own_card=_own_card,
        seat=_seat,
        reply=_reply,
        clock=side.clock,
    )
    return side


def _pair() -> tuple[_Side, _Side]:
    """A reader and a holder, seated together in SPACE, each knowing the
    other's v_98 claim and nothing more."""
    clock = _Clock()
    reader, holder = _side(clock=clock), _side(clock=clock)
    reader.peer, holder.peer = holder, reader
    reader.claims[holder.me.id] = FederationCapability.MIN_FOR_MESH_SEAT
    holder.claims[reader.me.id] = FederationCapability.MIN_FOR_MESH_SEAT
    reader.together.add((SPACE, holder.me.id))
    holder.together.add((SPACE, reader.me.id))
    return reader, holder


# ── the happy path ────────────────────────────────────────────────────────


async def test_both_households_seat_each_other_from_the_cards():
    reader, holder = _pair()
    assert await reader.seats.ensure(holder.me.id, SPACE) is True
    assert [c.instance_id for c in holder.seated] == [reader.me.id]
    assert [c.instance_id for c in reader.seated] == [holder.me.id]
    (sent,) = reader.sent
    assert sent["event_type"] is FederationEventType.SPACE_SEAT_CARD
    assert sent["space_id"] == SPACE
    assert set(sent["payload"]) == {"space_id", "card", "nonce"}
    (route_id, answer) = holder.replies[0]
    assert route_id == "route-1"
    assert answer["answer"] is True
    assert answer["nonce"] == sent["payload"]["nonce"]


async def test_a_row_already_there_is_never_asked_again():
    reader, holder = _pair()
    reader.rows[holder.me.id] = SimpleNamespace(status=PairingStatus.CONFIRMED)
    assert await reader.seats.ensure(holder.me.id, SPACE) is True
    assert reader.sent == []


async def test_a_pending_pairing_row_is_no_seat_and_never_asked():
    reader, holder = _pair()
    reader.rows[holder.me.id] = SimpleNamespace(status=PairingStatus.PENDING_SENT)
    assert await reader.seats.ensure(holder.me.id, SPACE) is False
    assert reader.sent == []


# ── reader refusals (nothing is sent) ─────────────────────────────────────


@pytest.mark.parametrize(
    "spoil",
    [
        lambda r, h: r.claims.__setitem__(
            h.me.id, FederationCapability.MIN_FOR_MESH_SEAT - 1
        ),
        lambda r, h: setattr(r, "direct", False),
        lambda r, h: r.together.clear(),
    ],
    ids=["holder-below-v98", "no-direct-path", "not-seated-together"],
)
async def test_the_reader_asks_nobody_it_may_not_seat(spoil):
    reader, holder = _pair()
    spoil(reader, holder)
    assert await reader.seats.ensure(holder.me.id, SPACE) is False
    assert reader.sent == [] and reader.seated == []


async def test_never_ourselves():
    reader, _holder = _pair()
    assert await reader.seats.ensure(reader.me.id, SPACE) is False
    assert reader.sent == []


# ── holder refusals (nothing seated, nothing answered) ────────────────────


async def test_the_holder_refuses_a_household_not_seated_with_it():
    reader, holder = _pair()
    holder.together.clear()
    assert await _ensure_quick(reader, holder) is False
    assert holder.seated == [] and holder.replies == []
    assert reader.seated == []


async def test_the_holder_refuses_a_request_that_did_not_come_over_the_mesh():
    reader, holder = _pair()
    await holder.seats.on_seat_card(
        FederationEvent(
            msg_id="m",
            event_type=FederationEventType.SPACE_SEAT_CARD,
            from_instance=reader.me.id,
            to_instance=holder.me.id,
            timestamp="t",
            payload={
                "space_id": SPACE,
                "card": _card(reader.me).to_wire(),
                "nonce": "n",
            },
        )
    )
    assert holder.seated == [] and holder.replies == []


async def test_the_holder_refuses_a_card_of_another_household():
    reader, holder = _pair()
    stranger = _household()
    await holder.seats.on_seat_card(
        _request(reader, holder, card=_card(stranger).to_wire())
    )
    assert holder.seated == [] and holder.replies == []


async def test_the_holder_refuses_a_forged_card():
    reader, holder = _pair()
    wire = _card(reader.me).to_wire()
    wire["rev"] = 99  # no longer what the household signed
    await holder.seats.on_seat_card(_request(reader, holder, card=wire))
    assert holder.seated == [] and holder.replies == []


async def test_the_holder_never_replaces_a_pairing_or_another_seat():
    reader, holder = _pair()
    for row in (
        SimpleNamespace(
            status=PairingStatus.CONFIRMED,
            source=InstanceSource.MANUAL,
            seat_via_mesh=False,
        ),
        SimpleNamespace(
            status=PairingStatus.CONFIRMED,
            source=InstanceSource.SPACE_SESSION,
            seat_via_mesh=False,
        ),
        SimpleNamespace(
            status=PairingStatus.PENDING_RECEIVED,
            source=InstanceSource.MANUAL,
            seat_via_mesh=False,
        ),
    ):
        holder.rows[reader.me.id] = row
        await holder.seats.on_seat_card(_request(reader, holder))
    assert holder.seated == [] and holder.replies == []


async def test_a_repeat_from_a_mesh_seat_gets_the_card_and_no_new_seat():
    reader, holder = _pair()
    assert await reader.seats.ensure(holder.me.id, SPACE) is True
    holder.clock.now += ms.ANSWER_GAP_S + 1
    reader.rows.clear()  # the reader lost its row (a restore)
    reader.clock.now += ms.READER_BACKOFF_S + 1
    assert await reader.seats.ensure(holder.me.id, SPACE) is True
    assert len(holder.seated) == 1  # no second seat
    assert len(holder.replies) == 2


# ── the answer ────────────────────────────────────────────────────────────


async def test_an_answer_for_no_request_in_flight_is_ignored():
    reader, holder = _pair()
    await reader.seats.on_seat_card(_answer(holder, reader, nonce="never-asked"))
    assert reader.seated == []


async def test_an_answer_with_another_nonce_is_ignored(monkeypatch):
    reader, holder = _pair()
    monkeypatch.setattr(ms, "ANSWER_WAIT_S", 0.05)
    holder.peer = None  # the holder's own answer never arrives
    task = asyncio.create_task(reader.seats.ensure(holder.me.id, SPACE))
    await asyncio.sleep(0)
    await reader.seats.on_seat_card(_answer(holder, reader, nonce="wrong"))
    assert await task is False
    assert reader.seated == []


async def test_an_answer_on_a_forward_leg_is_ignored(monkeypatch):
    """An answer is the reply leg of the reader's own route — never a fresh
    routed request someone else sent with ``answer: true``."""
    reader, holder = _pair()
    monkeypatch.setattr(ms, "ANSWER_WAIT_S", 0.05)
    holder.peer = None
    task = asyncio.create_task(reader.seats.ensure(holder.me.id, SPACE))
    await asyncio.sleep(0)
    nonce = reader.sent[0]["payload"]["nonce"]
    event = _answer(holder, reader, nonce=nonce)
    await reader.seats.on_seat_card(
        FederationEvent(**{**_event_fields(event), "routed_route_id": "r2"})
    )
    assert await task is False
    assert reader.seated == []


async def test_the_reader_checks_the_shared_space_again_before_seating(monkeypatch):
    reader, holder = _pair()

    async def _seat_then_leave(card):
        reader.together.clear()

    orig = holder.seats._seat
    holder.seats._seat = lambda card: _both(orig(card), _seat_then_leave(card))
    assert await reader.seats.ensure(holder.me.id, SPACE) is False
    assert reader.seated == []


# ── abuse bounds ──────────────────────────────────────────────────────────


async def test_one_handshake_in_flight_per_holder(monkeypatch):
    reader, holder = _pair()
    monkeypatch.setattr(ms, "ANSWER_WAIT_S", 0.05)
    holder.peer = None
    first = asyncio.create_task(reader.seats.ensure(holder.me.id, SPACE))
    await asyncio.sleep(0)
    assert await reader.seats.ensure(holder.me.id, SPACE) is False
    await first
    assert len(reader.sent) == 1


async def test_an_unanswered_holder_is_not_asked_again_for_an_hour(monkeypatch):
    reader, holder = _pair()
    monkeypatch.setattr(ms, "ANSWER_WAIT_S", 0.01)
    holder.together.clear()  # it refuses, silently
    assert await reader.seats.ensure(holder.me.id, SPACE) is False
    reader.clock.now += ms.READER_BACKOFF_S - 1
    assert await reader.seats.ensure(holder.me.id, SPACE) is False
    assert len(reader.sent) == 1
    reader.clock.now += 2
    holder.together.add((SPACE, reader.me.id))
    assert await reader.seats.ensure(holder.me.id, SPACE) is True
    assert len(reader.sent) == 2


async def test_a_send_that_failed_backs_off_too():
    reader, holder = _pair()
    reader.send_ok = False
    assert await reader.seats.ensure(holder.me.id, SPACE) is False
    assert await reader.seats.ensure(holder.me.id, SPACE) is False
    assert len(reader.sent) == 1


async def test_at_most_ten_handshakes_a_minute():
    reader = _side()
    holders = []
    for _ in range(ms.READER_PER_MINUTE + 1):
        h = _side(clock=reader.clock)
        h.peer, h.together = reader, {(SPACE, reader.me.id)}
        reader.claims[h.me.id] = FederationCapability.MIN_FOR_MESH_SEAT
        reader.together.add((SPACE, h.me.id))
        holders.append(h)
    results = []
    for h in holders:
        reader.peer = h
        results.append(await reader.seats.ensure(h.me.id, SPACE))
    assert results == [True] * ms.READER_PER_MINUTE + [False]
    reader.clock.now += 61
    reader.peer = holders[-1]
    assert await reader.seats.ensure(holders[-1].me.id, SPACE) is True


async def test_the_holder_answers_a_requester_once_per_ten_minutes():
    reader, holder = _pair()
    await holder.seats.on_seat_card(_request(reader, holder, nonce="a"))
    await holder.seats.on_seat_card(_request(reader, holder, nonce="b"))
    assert len(holder.replies) == 1
    holder.clock.now += ms.ANSWER_GAP_S + 1
    await holder.seats.on_seat_card(_request(reader, holder, nonce="c"))
    assert len(holder.replies) == 2
    assert len(holder.seated) == 1


async def test_the_holder_makes_at_most_sixty_new_seats_an_hour():
    holder = _side()
    made = 0
    for _ in range(ms.HOLDER_NEW_SEATS_PER_HOUR + 1):
        r = _side(clock=holder.clock)
        holder.together.add((SPACE, r.me.id))
        await holder.seats.on_seat_card(_request(r, holder))
    made = len(holder.seated)
    assert made == ms.HOLDER_NEW_SEATS_PER_HOUR
    holder.clock.now += 3601
    r = _side(clock=holder.clock)
    holder.together.add((SPACE, r.me.id))
    await holder.seats.on_seat_card(_request(r, holder))
    assert len(holder.seated) == made + 1


# ── seated_together (both sides' trust check) ─────────────────────────────


class _Spaces:
    def __init__(self, locals_: dict[str, list[str]]) -> None:
        self.locals = locals_

    async def list_local_member_user_ids(self, space_id: str) -> list[str]:
        return self.locals.get(space_id, [])


class _Seats:
    def __init__(self, live: set[tuple[str, str]]) -> None:
        self.live = live

    async def list_for_instance(self, space_id, instance_id, *, include_tombstoned):
        assert include_tombstoned is False
        return ["seat"] if (space_id, instance_id) in self.live else []


async def test_seated_together_needs_their_live_seat_and_one_of_ours():
    spaces = _Spaces({SPACE: ["u-local"]})
    assert await seated_together(spaces, _Seats({(SPACE, "x")}), SPACE, "x")
    assert not await seated_together(spaces, _Seats(set()), SPACE, "x")
    assert not await seated_together(_Spaces({}), _Seats({(SPACE, "x")}), SPACE, "x")
    assert not await seated_together(spaces, _Seats({(SPACE, "x")}), "", "x")


async def test_seated_together_fails_closed():
    class _Broken(_Seats):
        async def list_for_instance(self, *a, **kw):
            raise RuntimeError("db")

    assert not await seated_together(
        _Spaces({SPACE: ["u"]}), _Broken(set()), SPACE, "x"
    )


# ── helpers ───────────────────────────────────────────────────────────────


async def _both(a, b):
    await a
    await b


async def _ensure_quick(reader: _Side, holder: _Side) -> bool:
    ms_wait = ms.ANSWER_WAIT_S
    ms.ANSWER_WAIT_S = 0.01
    try:
        return await reader.seats.ensure(holder.me.id, SPACE)
    finally:
        ms.ANSWER_WAIT_S = ms_wait


def _request(frm: _Side, to: _Side, *, card=None, nonce: str = "n") -> FederationEvent:
    return FederationEvent(
        msg_id="m",
        event_type=FederationEventType.SPACE_SEAT_CARD,
        from_instance=frm.me.id,
        to_instance=to.me.id,
        timestamp="t",
        payload={
            "space_id": SPACE,
            "card": card if card is not None else _card(frm.me).to_wire(),
            "nonce": nonce,
        },
        routed_path=[frm.me.id, "relay", to.me.id],
        routed_route_id=f"route-{nonce}",
    )


def _answer(frm: _Side, to: _Side, *, nonce: str) -> FederationEvent:
    return FederationEvent(
        msg_id="r",
        event_type=FederationEventType.SPACE_SEAT_CARD,
        from_instance=frm.me.id,
        to_instance=to.me.id,
        timestamp="t",
        payload={
            "space_id": SPACE,
            "card": _card(frm.me).to_wire(),
            "nonce": nonce,
            "answer": True,
        },
        routed_path=[frm.me.id, "relay", to.me.id],
    )


def _event_fields(event: FederationEvent) -> dict:
    return {
        "msg_id": event.msg_id,
        "event_type": event.event_type,
        "from_instance": event.from_instance,
        "to_instance": event.to_instance,
        "timestamp": event.timestamp,
        "payload": event.payload,
        "routed_path": event.routed_path,
    }


# ── review regressions (Fable round 1) ────────────────────────────────────


async def test_parallel_fetches_from_one_holder_share_one_handshake():
    """I1: twelve files from one holder start ONE handshake; every caller
    gets its outcome (no overwritten nonce, no back-off)."""
    reader, holder = _pair()
    results = await asyncio.gather(
        *(reader.seats.ensure(holder.me.id, SPACE) for _ in range(12))
    )
    assert results == [True] * 12
    assert len(reader.sent) == 1
    assert len(holder.seated) == 1


async def test_parallel_requests_from_one_household_get_one_answer():
    """I2: the answer gap is taken before any await."""
    reader, holder = _pair()
    await asyncio.gather(
        *(
            holder.seats.on_seat_card(_request(reader, holder, nonce=f"n{i}"))
            for i in range(20)
        )
    )
    assert len(holder.replies) == 1
    assert len(holder.seated) == 1


async def test_a_failed_seat_spends_no_new_seat_budget():
    holder = _side()
    r = _side(clock=holder.clock)
    holder.together.add((SPACE, r.me.id))

    async def _boom(card):
        raise RuntimeError("db")

    holder.seats._seat = _boom
    await holder.seats.on_seat_card(_request(r, holder))  # never raises
    assert holder.replies == []
    assert len(holder.seats._new_seats) == 0


async def test_a_card_below_v98_is_refused():
    reader, holder = _pair()
    h = reader.me
    old = build_card(
        instance_id=h.id,
        identity_seed=h.seed,
        identity_pk=h.pk,
        keywrap_pk=h.kw_pub,
        keywrap_sig=h.kw_sig,
        proto_version=FederationCapability.MIN_FOR_MESH_SEAT - 1,
        rev=1,
        mailbox=None,
    )
    await holder.seats.on_seat_card(_request(reader, holder, card=old.to_wire()))
    assert holder.seated == [] and holder.replies == []
