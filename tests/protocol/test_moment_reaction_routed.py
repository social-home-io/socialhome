"""Release-blocker protocol tests: reactions reach authors further away (v_67).

Marked ``@pytest.mark.security``.

A reaction to a moment two or three hops from its author travels back along
the path the moment came, as ``MOMENT_REACTION_ROUTED``: sealed to the
origin household's key-wrap key, signed by the reactor's household, carried
hop by hop on return tokens only the relay that minted each can open. The
rules these tests encode, against the real application registry and SQLite:

* **Origin.** A routed reaction is applied only when the seal opens with this
  household's key-wrap key; the reactor's household key derives to its
  instance id (and equals the pinned key when paired); the household's
  signature verifies under a known suite; the reactor's user id derives from
  that key and its anchor; the moment is live, authored here and not
  ``no_relay`` (protected author); the reactor is neither one of ours,
  blocked by the author nor on a banned household; the reaction is under
  25 h old and not a replay. Adds and removals apply in ``occurred_at``
  order. Everything else is refused at WARNING and changes nothing.
* **Relay.** A relay forwards only when its own (last) return token opens —
  minted for this moment, handed back by the neighbour it was minted for,
  not expired — to a confirmed v_67 household, the next hop the token names,
  under its rate limits. It keeps no state.
* **Create.** A receiver keeps a reaction route only when the origin's
  key-wrap key is bound to the origin's identity key (no relay can
  substitute its own) and every relay added a token.
* **Reactor.** A reaction is routed only along a complete route through a
  v_67 neighbour; otherwise it stays in the household and the API says so.
"""

from __future__ import annotations

import asyncio
import os
import random
from datetime import UTC, datetime, timedelta
from types import MappingProxyType

import nbjson
import pytest
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from socialhome.app import create_app
from socialhome.app_keys import (
    db_key,
    federation_service_key,
    instance_keywrap_public_key_key,
    instance_public_key_key,
    moment_reaction_router_key,
    moment_service_key,
)
from socialhome.config import Config
from socialhome.crypto import (
    b64url_encode,
    derive_instance_id,
    derive_user_id,
    generate_identity_keypair,
    generate_x25519_keypair,
    sign_ed25519,
)
from socialhome.domain.federation import FederationEvent, FederationEventType
from socialhome.domain.federation_capabilities import FederationCapability
from socialhome.federation.federation_service import FederationService
from socialhome.federation.moment_reaction_route import (
    MAX_RETURN_TOKENS,
    RETURN_TOKEN_SUITE_AESGCM_256,
    build_reaction,
    open_reaction,
    origin_keywrap_fields,
    reaction_signing_bytes,
    seal_reaction,
    verify_reaction,
)
from socialhome.moment_origin import sign_moment_origin
from socialhome.services import moment_reaction_router as mrr
from socialhome.services.moment_reaction_router import (
    MAX_KEPT_ROUTES,
    MAX_ROUTES,
    ORIGIN_FAILURES_PER_NEIGHBOUR_PER_MIN,
    ORIGIN_PER_NEIGHBOUR_PER_MIN,
    PRE_V96_SOURCE_RETURN_TOKENS,
    RELAY_FAILURES_PER_NEIGHBOUR_PER_MIN,
    RELAY_PER_MOMENT_PER_MIN,
    RELAY_PER_NEIGHBOUR_PER_MIN,
    RELAY_SOURCE_PER_MIN,
    RELAY_SOURCE_PER_MOMENT_PER_MIN,
)

pytestmark = pytest.mark.security

FET = FederationEventType
V67 = FederationCapability.MIN_FOR_ROUTED_MOMENT_REACTIONS

REACTOR_KEY = generate_identity_keypair()  # a household two hops away
REACTOR = derive_instance_id(REACTOR_KEY.public_key)
RITA = derive_user_id(REACTOR_KEY.public_key, "rita-anchor")
ORIGIN_KEY = generate_identity_keypair()  # a far-away origin (reactor tests)
ORIGIN = derive_instance_id(ORIGIN_KEY.public_key)
ORIGIN_KW = generate_x25519_keypair()
NEIGHBOUR = "peer-neighbour"  # paired, v_67 — hands reactions to us
OTHER = "peer-other"  # paired, v_67 — another neighbour
OLD = "peer-old"  # paired, v_66
THIRD = "peer-third"  # paired, v_67 — a third neighbour
FOURTH = "peer-fourth"  # paired, v_67 — a fourth neighbour
EXPIRES = (datetime.now(UTC) + timedelta(days=5)).isoformat()


def _config(tmp_dir) -> Config:
    return Config(
        data_dir=str(tmp_dir),
        db_path=str(tmp_dir / "moments.db"),
        media_path=str(tmp_dir / "media"),
        apps_path=str(tmp_dir / "apps"),
        mode="standalone",
        log_level="ERROR",
        db_write_batch_timeout_ms=10,
        platform_options=MappingProxyType(
            {"standalone": MappingProxyType({"external_url": "https://test.example"})},
        ),
    )


async def _seed_peer(db, instance_id: str, pk: bytes, proto_version: int) -> None:
    await db.enqueue(
        "INSERT INTO remote_instances(id, display_name, remote_identity_pk,"
        " key_self_to_remote, key_remote_to_self, remote_inbox_url,"
        " local_inbox_id, status, source, proto_version)"
        " VALUES(?,?,?,?,?,?,?,?,?,?)",
        (
            instance_id,
            instance_id,
            pk.hex(),
            "k1",
            "k2",
            f"https://{instance_id}/wh",
            f"wh-{instance_id}",
            "confirmed",
            "manual",
            proto_version,
        ),
    )


@pytest.fixture
async def env(aiohttp_client, tmp_dir, monkeypatch):
    app = create_app(_config(tmp_dir))
    client = await aiohttp_client(app)
    db = app[db_key]
    own = app[federation_service_key].own_instance_id
    own_pk = app[instance_public_key_key]
    anna = derive_user_id(own_pk, "anna-anchor")
    await db.enqueue(
        "INSERT INTO users(username, user_id, display_name, identity_anchor)"
        " VALUES(?,?,?,?)",
        ("anna", anna, "Anna", "anna-anchor"),
    )
    await _seed_peer(db, NEIGHBOUR, generate_identity_keypair().public_key, V67)
    await _seed_peer(db, OTHER, generate_identity_keypair().public_key, V67)
    await _seed_peer(db, OLD, generate_identity_keypair().public_key, V67 - 1)
    await _seed_peer(db, THIRD, generate_identity_keypair().public_key, V67)
    await _seed_peer(db, FOURTH, generate_identity_keypair().public_key, V67)
    await db.enqueue(
        "INSERT INTO moments(id, author_user_id, content, origin_instance_id,"
        " expires_at, received_via) VALUES(?,?,?,?,?,'self')",
        ("m-anna", anna, "by anna", own, EXPIRES),
    )
    sent: list[tuple[str, FederationEventType, dict]] = []

    async def _record_send(_self, *, to_instance_id, event_type, payload, **_kw):
        sent.append((to_instance_id, event_type, payload))

    monkeypatch.setattr(FederationService, "send_event", _record_send)
    router = app[moment_reaction_router_key]
    router._debounce_s = 0  # no 3 s wait in tests
    return app, db, sent, own, anna, router, client


async def _dispatch(app, event_type, payload, *, from_instance=NEIGHBOUR) -> None:
    handlers = app[federation_service_key]._event_registry.handlers_for(event_type)
    assert handlers
    for handler in handlers:
        await handler(
            FederationEvent(
                msg_id="m",
                event_type=event_type,
                from_instance=from_instance,
                to_instance="us",
                timestamp=datetime.now(UTC).isoformat(),
                payload=payload,
            )
        )


def _now_ms(delta_s: float = 0) -> int:
    return int((datetime.now(UTC).timestamp() + delta_s) * 1000)


def _inner(
    own: str,
    anna: str,
    *,
    emoji: str | None = "👏",
    at_ms: int | None = None,
    key=REACTOR_KEY,
    anchor="rita-anchor",
    reactor_id: str | None = None,
    reactor_home: str | None = None,
    moment_id="m-anna",
) -> dict:
    inner = build_reaction(
        seed=key.private_key,
        identity_pk=key.public_key,
        reactor_instance_id=reactor_home or derive_instance_id(key.public_key),
        reactor_user_id=reactor_id or derive_user_id(key.public_key, anchor),
        reactor_anchor=anchor,
        moment_id=moment_id,
        author_user_id=anna,
        origin_instance_id=own,
        emoji=emoji,
        occurred_at_ms=at_ms if at_ms is not None else _now_ms(),
    )
    return inner


def _routed(app, own: str, inner: dict, *, moment_id="m-anna") -> dict:
    return {
        "moment_id": moment_id,
        "origin_instance_id": own,
        "rt": [],
        "rt_suite": RETURN_TOKEN_SUITE_AESGCM_256,
        "sealed": seal_reaction(
            origin_keywrap_pub=app[instance_keywrap_public_key_key], inner=inner
        ),
    }


def _resign(inner: dict, key=REACTOR_KEY) -> dict:
    inner = {k: v for k, v in inner.items() if k != "reaction_sig"}
    inner["reaction_sig"] = b64url_encode(
        sign_ed25519(key.private_key, reaction_signing_bytes(inner))
    )
    return inner


async def _reactions(db) -> list[tuple]:
    rows = await db.fetchall(
        "SELECT moment_id, reactor_user_id, emoji FROM moment_reactions"
        " ORDER BY reactor_user_id",
        (),
    )
    return [tuple(r) for r in rows]


# ── Origin: a well-formed reaction from two hops away lands ───────────────


async def test_origin_applies_a_routed_reaction_and_its_removal(env):
    app, db, sent, own, anna, _router, _c = env
    await _dispatch(
        app, FET.MOMENT_REACTION_ROUTED, _routed(app, own, _inner(own, anna))
    )
    assert await _reactions(db) == [("m-anna", RITA, "👏")]
    await _dispatch(
        app,
        FET.MOMENT_REACTION_ROUTED,
        _routed(app, own, _inner(own, anna, emoji=None, at_ms=_now_ms(1))),
    )
    assert await _reactions(db) == []
    assert sent == []  # the origin forwards nothing


# ── Origin: everything forged or out of bounds changes nothing ────────────


def _wrong_anchor(own, anna):
    # The user id is not the one the household key + anchor derive to.
    return _inner(own, anna, reactor_id=derive_user_id(REACTOR_KEY.public_key, "x"))


def _wrong_household(own, anna):
    # Claims another household id than its key derives to.
    return _inner(own, anna, reactor_home=ORIGIN)


def _tampered(own, anna):
    return {**_inner(own, anna), "emoji": "🔥"}


def _unknown_suite(own, anna):
    return {**_inner(own, anna), "reaction_sig_suite": "rot13"}


def _no_suite(own, anna):
    inner = _inner(own, anna)
    inner.pop("reaction_sig_suite")
    return inner


def _too_old(own, anna):
    return _inner(own, anna, at_ms=_now_ms(-26 * 3600))


def _future(own, anna):
    return _inner(own, anna, at_ms=_now_ms(3600))


def _other_moment(own, anna):
    return _inner(own, anna, moment_id="m-elsewhere")


def _long_emoji(own, anna):
    return _resign({**_inner(own, anna), "emoji": "x" * 40})


def _two_emoji(own, anna):
    return _resign({**_inner(own, anna), "emoji": "👏👏"})


@pytest.mark.parametrize(
    "make",
    [
        pytest.param(_wrong_anchor, id="user id does not derive from its anchor"),
        pytest.param(_wrong_household, id="household key does not derive"),
        pytest.param(_tampered, id="emoji changed after signing"),
        pytest.param(_unknown_suite, id="unknown reaction_sig_suite"),
        pytest.param(_no_suite, id="reaction_sig_suite stripped"),
        pytest.param(_too_old, id="older than 25 h"),
        pytest.param(_future, id="from the future"),
        pytest.param(_other_moment, id="sealed for another moment"),
        pytest.param(_long_emoji, id="emoji over 32 bytes"),
        pytest.param(_two_emoji, id="two emoji"),
    ],
)
async def test_origin_refuses_a_forged_reaction(env, make, caplog):
    app, db, _sent, own, anna, _router, _c = env
    with caplog.at_level("WARNING"):
        await _dispatch(
            app, FET.MOMENT_REACTION_ROUTED, _routed(app, own, make(own, anna))
        )
    assert await _reactions(db) == []
    assert "refusing" in caplog.text


async def test_origin_refuses_a_reactor_whose_key_differs_from_the_pinned_one(env):
    app, db, _sent, own, anna, _router, _c = env
    # The reactor's household is paired here under another key.
    await _seed_peer(db, REACTOR, generate_identity_keypair().public_key, V67)
    await _dispatch(
        app, FET.MOMENT_REACTION_ROUTED, _routed(app, own, _inner(own, anna))
    )
    assert await _reactions(db) == []


async def test_origin_refuses_a_seal_to_another_key(env):
    app, db, _sent, own, anna, _router, _c = env
    payload = _routed(app, own, _inner(own, anna))
    payload["sealed"] = seal_reaction(
        origin_keywrap_pub=generate_x25519_keypair().public_key,
        inner=_inner(own, anna),
    )
    await _dispatch(app, FET.MOMENT_REACTION_ROUTED, payload)
    assert await _reactions(db) == []


async def test_origin_refuses_an_unknown_kem_suite(env):
    app, db, _sent, own, anna, _router, _c = env
    payload = _routed(app, own, _inner(own, anna))
    payload["sealed"] = {**payload["sealed"], "kem_suite": "x448"}
    await _dispatch(app, FET.MOMENT_REACTION_ROUTED, payload)
    assert await _reactions(db) == []


async def test_origin_refuses_a_replay(env):
    app, db, _sent, own, anna, _router, _c = env
    payload = _routed(app, own, _inner(own, anna))
    await _dispatch(app, FET.MOMENT_REACTION_ROUTED, payload)
    await db.enqueue("DELETE FROM moment_reactions", ())
    await _dispatch(app, FET.MOMENT_REACTION_ROUTED, payload)
    assert await _reactions(db) == []


async def test_origin_refuses_return_tokens_left_over(env):
    app, db, _sent, own, anna, _router, _c = env
    payload = {**_routed(app, own, _inner(own, anna)), "rt": ["left-over"]}
    await _dispatch(app, FET.MOMENT_REACTION_ROUTED, payload)
    assert await _reactions(db) == []


@pytest.mark.parametrize(
    ("sql", "params"),
    [
        pytest.param(
            "INSERT INTO user_blocks(blocker_user_id, blocked_user_id) VALUES(?, ?)",
            ("anna", "rita"),
            id="author blocked the reactor",
        ),
        pytest.param(
            "INSERT INTO household_instance_bans(instance_id) VALUES(?)",
            ("reactor",),
            id="reactor household banned",
        ),
        pytest.param(
            "UPDATE users SET child_protection_enabled=1, declared_age=12"
            " WHERE user_id=?",
            ("anna",),
            id="protected author (no_relay)",
        ),
        pytest.param(
            "UPDATE moments SET expires_at='2000-01-01T00:00:00+00:00'",
            (),
            id="moment ended",
        ),
        pytest.param(
            "UPDATE moments SET content='', deleted_at=datetime('now')",
            (),
            id="moment deleted",
        ),
    ],
)
async def test_origin_refuses_by_local_policy(env, sql, params):
    app, db, _sent, own, anna, _router, _c = env
    values = {"anna": anna, "rita": RITA, "reactor": REACTOR}
    await db.enqueue(sql, tuple(values[p] for p in params))
    await _dispatch(
        app, FET.MOMENT_REACTION_ROUTED, _routed(app, own, _inner(own, anna))
    )
    assert await _reactions(db) == []


async def test_origin_refuses_a_moment_it_did_not_author(env):
    app, db, _sent, own, anna, _router, _c = env
    await db.enqueue(
        "INSERT INTO moments(id, author_user_id, content, origin_instance_id,"
        " expires_at) VALUES('m-far', 'u-far', 'x', ?, ?)",
        (NEIGHBOUR, EXPIRES),
    )
    inner = _inner(own, anna, moment_id="m-far")
    await _dispatch(
        app, FET.MOMENT_REACTION_ROUTED, _routed(app, own, inner, moment_id="m-far")
    )
    assert await _reactions(db) == []


async def test_origin_orders_adds_and_removals_by_when_they_were_made(env):
    app, db, _sent, own, anna, _router, _c = env

    async def _send(emoji, at):
        inner = _inner(own, anna, emoji=emoji, at_ms=_now_ms(at))
        await _dispatch(app, FET.MOMENT_REACTION_ROUTED, _routed(app, own, inner))

    await _send("👏", -60)
    await _send("🔥", -120)  # older than the stored one — loses
    assert await _reactions(db) == [("m-anna", RITA, "👏")]
    await _send(None, -30)  # removal
    await _send("😂", -45)  # older than the removal — loses
    assert await _reactions(db) == []
    await _send("😮", -10)  # newer — lands
    assert await _reactions(db) == [("m-anna", RITA, "😮")]


async def test_origin_rate_limits_one_reactor_household(env):
    app, _db, _sent, own, anna, router, _c = env
    for i in range(61):
        # Each one changes the reaction — only a change is charged (#1179 F3).
        emoji = "👏" if i % 2 else "🔥"
        inner = _inner(own, anna, emoji=emoji, at_ms=_now_ms(-100 + i))
        await _dispatch(
            app,
            FET.MOMENT_REACTION_ROUTED,
            _routed(app, own, inner),
            from_instance=NEIGHBOUR if i % 2 else OTHER,
        )
    assert not router._limiter.is_allowed(f"r:{REACTOR}", limit=60, window_s=60)


# ── Relay: forwards only its own, valid, unexpired token ──────────────────


def _token(
    router,
    *,
    to=NEIGHBOUR,
    prev=OTHER,
    moment_id="m-far",
    expires=EXPIRES,
    hop: int = 1,
    reach: int = 3,
):
    """Our return token on the copy we relayed (we had it at *hop*) to *to*
    of a moment going *reach* hops."""
    create = {
        "moment_id": moment_id,
        "occurred_at": datetime.now(UTC).isoformat(),
        "expires_at": expires,
        "origin_keywrap_pk": "00" * 32,
        "hop_count": hop + 1,
    }
    if hop > 1:
        create["rt"] = [f"up-{i}" for i in range(hop - 1)]
        create["rt_suite"] = RETURN_TOKEN_SUITE_AESGCM_256
    stamped = router.stamp_relayed_create(
        create, received_hop=hop, reach=reach, from_instance=prev, to_instance=to
    )
    return stamped["rt"][-1]


def _relay_payload(token, *, origin=OTHER, moment_id="m-far", suite=None) -> dict:
    return {
        "moment_id": moment_id,
        "origin_instance_id": origin,
        "rt": [token],
        "rt_suite": suite or RETURN_TOKEN_SUITE_AESGCM_256,
        "sealed": seal_reaction(
            origin_keywrap_pub=ORIGIN_KW.public_key,
            inner={"kind": "moment_reaction"},
        ),
    }


async def test_relay_forwards_one_hop_back_to_the_origin(env):
    app, _db, sent, _own, _anna, router, _c = env
    payload = _relay_payload(_token(router))
    await _dispatch(app, FET.MOMENT_REACTION_ROUTED, payload)
    assert len(sent) == 1
    to, event_type, forwarded = sent[0]
    assert (to, event_type) == (OTHER, FET.MOMENT_REACTION_ROUTED)
    assert forwarded["rt"] == []
    assert forwarded["sealed"] == payload["sealed"]  # opaque, untouched


@pytest.mark.parametrize(
    "make",
    [
        pytest.param(
            lambda r: (_relay_payload(_token(r)), OTHER),
            id="token handed back by another neighbour (AAD)",
        ),
        pytest.param(
            lambda r: (_relay_payload(_token(r), moment_id="m-other"), NEIGHBOUR),
            id="token for another moment",
        ),
        pytest.param(
            lambda r: (
                _relay_payload(
                    _token(
                        r,
                        expires=(datetime.now(UTC) - timedelta(minutes=1)).isoformat(),
                    )
                ),
                NEIGHBOUR,
            ),
            id="expired token",
        ),
        pytest.param(
            lambda r: (_relay_payload(_token(r), suite="chacha"), NEIGHBOUR),
            id="unknown rt_suite",
        ),
        pytest.param(
            lambda r: (_relay_payload("AAAA" + _token(r)[4:]), NEIGHBOUR),
            id="tampered token",
        ),
        pytest.param(
            lambda r: (_relay_payload(_token(r, prev=OLD), origin=OLD), NEIGHBOUR),
            id="previous hop older than v_67",
        ),
        pytest.param(
            lambda r: (_relay_payload(_token(r), origin="peer-elsewhere"), NEIGHBOUR),
            id="token does not lead to the origin",
        ),
    ],
)
async def test_relay_refuses_a_token_that_is_not_its_own(env, make, caplog):
    app, _db, sent, _own, _anna, router, _c = env
    payload, sender = make(router)
    with caplog.at_level("WARNING"):
        await _dispatch(app, FET.MOMENT_REACTION_ROUTED, payload, from_instance=sender)
    assert sent == []
    assert "refusing" in caplog.text


async def test_relay_rate_limits_a_neighbour_and_a_moment(env):
    """One token: the neighbour may be a relay — ≤ 30 a minute on one moment
    and ≤ 180 in all (#1178 F14: 3× one household's own rate)."""
    app, _db, sent, _own, _anna, router, _c = env
    token = _token(router)
    for _ in range(RELAY_PER_MOMENT_PER_MIN + 5):
        await _dispatch(app, FET.MOMENT_REACTION_ROUTED, _relay_payload(token))
    assert len(sent) == RELAY_PER_MOMENT_PER_MIN
    for i in range(RELAY_PER_NEIGHBOUR_PER_MIN):
        mid = f"m-{i}"
        await _dispatch(
            app,
            FET.MOMENT_REACTION_ROUTED,
            _relay_payload(_token(router, moment_id=mid), moment_id=mid),
        )
    # The 30 forwarded above counted towards the total; the 5 refused did not.
    assert len(sent) == RELAY_PER_NEIGHBOUR_PER_MIN


# ── Create: only a bound key-wrap key and a complete chain are kept ───────


def _far_create(
    moment_id: str, *, hop: int, kw_fields: dict, tokens: list[str]
) -> dict:
    created = sign_moment_origin(
        seed=ORIGIN_KEY.private_key,
        identity_pk=ORIGIN_KEY.public_key,
        event_type=FET.MOMENT_CREATED,
        payload={
            "moment_id": moment_id,
            "author_user_id": "u-olga",
            "origin_instance_id": ORIGIN,
            "content": "far away",
            "media_url": None,
            "media_type": None,
            "duration_ms": None,
            "parent_moment_id": None,
            "expires_at": EXPIRES,
            "occurred_at": datetime.now(UTC).isoformat(),
            "hop_count": 1,
        },
    )
    return {
        **created,
        **kw_fields,
        "hop_count": hop,
        "rt": tokens,
        "rt_suite": RETURN_TOKEN_SUITE_AESGCM_256,
    }


def _origin_kw_fields() -> dict:
    return origin_keywrap_fields(
        ORIGIN_KW.public_key,
        b64url_encode(sign_ed25519(ORIGIN_KEY.private_key, ORIGIN_KW.public_key)),
    )


async def _route_of(db, moment_id: str):
    row = await db.fetchone(
        "SELECT reaction_route FROM moments WHERE id=?", (moment_id,)
    )
    return None if row is None else row[0]


async def test_receiver_keeps_a_complete_bound_route(env):
    app, db, _sent, _own, _anna, _router, _c = env
    await _dispatch(
        app,
        FET.MOMENT_CREATED,
        _far_create("m-ok", hop=2, kw_fields=_origin_kw_fields(), tokens=["tok-1"]),
    )
    assert '"via":"peer-neighbour"' in (await _route_of(db, "m-ok") or "")


def _substituted_kw() -> dict:
    # A relay swaps in its own key-wrap key — it has no signature by the
    # origin's identity key over it.
    fields = _origin_kw_fields()
    fields["origin_keywrap_pk"] = generate_x25519_keypair().public_key.hex()
    return fields


def _relay_bound_kw() -> dict:
    # …or binds its key with its *own* identity key.
    relay = generate_identity_keypair()
    kw = generate_x25519_keypair()
    return origin_keywrap_fields(
        kw.public_key, b64url_encode(sign_ed25519(relay.private_key, kw.public_key))
    )


@pytest.mark.parametrize(
    ("kw_fields", "tokens", "hop"),
    [
        pytest.param(_substituted_kw(), ["tok-1"], 2, id="substituted key-wrap key"),
        pytest.param(_relay_bound_kw(), ["tok-1"], 2, id="key bound by the relay"),
        pytest.param(
            {**_origin_kw_fields(), "origin_keywrap_suite": "x448"},
            ["tok-1"],
            2,
            id="unknown key-wrap suite",
        ),
        pytest.param(_origin_kw_fields(), ["tok-1"], 3, id="a relay added no token"),
        pytest.param({}, ["tok-1"], 2, id="older origin shipped no key"),
    ],
)
async def test_receiver_keeps_no_route_it_cannot_trust(env, kw_fields, tokens, hop):
    app, db, _sent, _own, _anna, _router, _c = env
    await _dispatch(
        app,
        FET.MOMENT_CREATED,
        _far_create("m-x", hop=hop, kw_fields=kw_fields, tokens=tokens),
    )
    assert await db.fetchone("SELECT 1 FROM moments WHERE id='m-x'", ()) is not None
    assert await _route_of(db, "m-x") is None


# ── Reactor: routed only along a complete route through a v_67 neighbour ──


async def _held_far_moment(app, db, *, via: str) -> None:
    await _dispatch(
        app,
        FET.MOMENT_CREATED,
        _far_create("m-far", hop=2, kw_fields=_origin_kw_fields(), tokens=["tok-1"]),
        from_instance=via,
    )


async def test_reactor_seals_its_reaction_to_the_origin(env):
    app, db, sent, _own, anna, _router, _client = env
    await _held_far_moment(app, db, via=NEIGHBOUR)
    await app[moment_service_key].react("m-far", reactor_user_id=anna, emoji="👏")
    await asyncio.sleep(0.05)
    routed = [s for s in sent if s[1] is FET.MOMENT_REACTION_ROUTED]
    assert len(routed) == 1
    to, _et, payload = routed[0]
    assert to == NEIGHBOUR
    assert payload["rt"] == ["tok-1"] and payload["origin_instance_id"] == ORIGIN
    inner = open_reaction(sealed=payload["sealed"], keywrap_priv=ORIGIN_KW.private_key)
    assert verify_reaction(inner) is None
    assert (inner["reactor_user_id"], inner["emoji"]) == (anna, "👏")
    # Nothing a relay can read names the reactor or the emoji.
    assert anna not in str({k: v for k, v in payload.items() if k != "sealed"})


async def test_reactor_keeps_the_reaction_home_behind_an_older_neighbour(env):
    app, db, sent, _own, anna, _router, _client = env
    await _held_far_moment(app, db, via=OLD)
    await app[moment_service_key].react("m-far", reactor_user_id=anna, emoji="👏")
    await asyncio.sleep(0.05)
    assert [s for s in sent if s[1] is FET.MOMENT_REACTION_ROUTED] == []
    moment = await app[moment_service_key].get_moment("m-far")
    assert await app[moment_service_key].reaction_reach([moment]) == {
        "m-far": "household"
    }


async def test_existing_reaction_path_refuses_an_oversized_emoji(env):
    app, db, _sent, _own, anna, _router, _c = env
    await db.enqueue(
        "INSERT INTO remote_users(user_id, instance_id, remote_username,"
        " display_name) VALUES('u-nora', ?, 'nora', 'Nora')",
        (NEIGHBOUR,),
    )
    await _dispatch(
        app,
        FET.MOMENT_REACTED,
        {
            "moment_id": "m-anna",
            "reactor_user_id": "u-nora",
            "author_user_id": anna,
            "emoji": "x" * 40,
            "occurred_at": datetime.now(UTC).isoformat(),
        },
    )
    assert await _reactions(db) == []


# ── Review fixes (#1178): hide list, replays and restarts ─────────────────


async def test_reactor_uses_the_direct_path_to_a_paired_origin(env):
    """F1: the origin is paired but the author is not on our roster (it came
    in at hop 2) — the reaction goes straight to the origin, never routed."""
    app, db, sent, _own, anna, _router, _client = env
    await _seed_peer(db, ORIGIN, ORIGIN_KEY.public_key, V67)
    await _held_far_moment(app, db, via=NEIGHBOUR)
    await app[moment_service_key].react("m-far", reactor_user_id=anna, emoji="👏")
    await asyncio.sleep(0.05)
    assert [s for s in sent if s[1] is FET.MOMENT_REACTION_ROUTED] == []
    direct = [s for s in sent if s[1] is FET.MOMENT_REACTED]
    assert [(to, p["reactor_user_id"]) for to, _e, p in direct] == [(ORIGIN, anna)]


async def test_reactor_hidden_from_a_paired_origin_sends_nothing(env):
    """F1: a person hidden from the (paired) origin household reaches it
    neither directly nor along the route."""
    app, db, sent, _own, anna, _router, _client = env
    await _seed_peer(db, ORIGIN, ORIGIN_KEY.public_key, V67)
    await db.enqueue(
        "INSERT OR REPLACE INTO peer_user_visibility(instance_id, user_id, visible)"
        " VALUES(?, ?, 0)",
        (ORIGIN, anna),
    )
    await _held_far_moment(app, db, via=NEIGHBOUR)
    await app[moment_service_key].react("m-far", reactor_user_id=anna, emoji="👏")
    await asyncio.sleep(0.05)
    assert [s for s in sent if s[1] is FET.MOMENT_REACTION_ROUTED] == []
    assert [s for s in sent if s[0] == ORIGIN] == []


async def test_replays_do_not_drain_the_reactor_households_budget(env):
    """F2: a relay re-sending one genuine sealed reaction is refused as a
    replay and does not use up the reactor household's rate."""
    app, db, _sent, own, anna, _router, _c = env
    genuine = _routed(app, own, _inner(own, anna, emoji="👏", at_ms=_now_ms(-30)))
    for _ in range(60):
        await _dispatch(app, FET.MOMENT_REACTION_ROUTED, genuine)
    fresh = _inner(own, anna, emoji="🔥", at_ms=_now_ms(-1))
    await _dispatch(
        app, FET.MOMENT_REACTION_ROUTED, _routed(app, own, fresh), from_instance=OTHER
    )
    assert await _reactions(db) == [("m-anna", RITA, "🔥")]


def _restart(router) -> None:
    """What an origin restart forgets: every in-memory cache."""
    router._seen.clear()
    router._limiter.reset()
    removed = getattr(router, "_removed", None)
    if removed is not None:
        removed.clear()


async def test_replays_after_a_restart_do_not_drain_the_reactor_households_budget(
    env,
):
    """#1179 F3: the replay cache is in memory, so after a restart a relay's
    replays of a household's genuine reactions pass every check — but each
    is older than what is stored, changes nothing, and costs that household
    nothing: its next real reaction still lands."""
    app, db, _sent, own, anna, router, _c = env
    captured = [
        _routed(app, own, _inner(own, anna, emoji="👏", at_ms=_now_ms(-600 + i)))
        for i in range(60)
    ]
    for routed in captured:
        await _dispatch(app, FET.MOMENT_REACTION_ROUTED, routed)
    _restart(router)
    for routed in captured:  # identical bytes, replayed
        await _dispatch(app, FET.MOMENT_REACTION_ROUTED, routed)
    fresh = _inner(own, anna, emoji="🔥", at_ms=_now_ms(-1))
    await _dispatch(
        app, FET.MOMENT_REACTION_ROUTED, _routed(app, own, fresh), from_instance=OTHER
    )
    assert await _reactions(db) == [("m-anna", RITA, "🔥")]


async def test_a_replayed_add_does_not_bring_back_a_removal_after_a_restart(env):
    """F3: the removal is kept on disk, so an older add replayed after the
    origin restarted (its replay cache gone) stays removed."""
    app, db, _sent, own, anna, router, _c = env
    add = _routed(app, own, _inner(own, anna, emoji="👏", at_ms=_now_ms(-60)))
    await _dispatch(app, FET.MOMENT_REACTION_ROUTED, add)
    removal = _inner(own, anna, emoji=None, at_ms=_now_ms(-30))
    await _dispatch(app, FET.MOMENT_REACTION_ROUTED, _routed(app, own, removal))
    assert await _reactions(db) == []
    _restart(router)
    await _dispatch(app, FET.MOMENT_REACTION_ROUTED, add)  # identical bytes
    assert await _reactions(db) == []


async def test_reactions_in_the_same_second_keep_their_order_after_a_restart(env):
    """F3: ``reacted_at`` keeps milliseconds, so an add replayed after a
    restart does not tie with — and overwrite — a newer one that second."""
    app, db, _sent, own, anna, router, _c = env
    base = (_now_ms(-60) // 1000) * 1000
    first = _routed(app, own, _inner(own, anna, emoji="🔥", at_ms=base + 100))
    await _dispatch(app, FET.MOMENT_REACTION_ROUTED, first)
    second = _inner(own, anna, emoji="😂", at_ms=base + 700)
    await _dispatch(app, FET.MOMENT_REACTION_ROUTED, _routed(app, own, second))
    _restart(router)
    await _dispatch(app, FET.MOMENT_REACTION_ROUTED, first)  # identical bytes
    assert await _reactions(db) == [("m-anna", RITA, "😂")]


# ── F13 (#1178 review): a neighbour can't capture a moment's route ────────


async def _routed_targets(app, sent, anna) -> list[str]:
    await app[moment_service_key].react("m-far", reactor_user_id=anna, emoji="👏")
    await asyncio.sleep(0.05)
    return [to for to, et, _p in sent if et is FET.MOMENT_REACTION_ROUTED]


@pytest.mark.parametrize(
    "liar_first", [False, True], ids=["honest copy first", "liar's copy first"]
)
async def test_a_neighbour_claiming_a_shorter_hop_cannot_capture_the_route(
    env, liar_first
):
    """F13: ``hop_count`` is outside the origin signature, so a paired
    neighbour can hand over its copy claiming fewer hops than the real path.
    Its route no longer replaces — or keeps out — the honest one: the
    reaction goes along both and the origin dedupes, so a neighbour that
    drops everything it should carry back no longer silences the reactor."""
    app, _db, sent, _own, anna, _router, _c = env
    honest = _far_create(
        "m-far", hop=3, kw_fields=_origin_kw_fields(), tokens=["tok-1", "tok-2"]
    )
    liar = _far_create("m-far", hop=2, kw_fields=_origin_kw_fields(), tokens=["tok-x"])
    copies = [(liar, OTHER), (honest, NEIGHBOUR)]
    for payload, via in copies if liar_first else reversed(copies):
        await _dispatch(app, FET.MOMENT_CREATED, payload, from_instance=via)
    assert sorted(await _routed_targets(app, sent, anna)) == sorted([NEIGHBOUR, OTHER])
    by_via = {to: p for to, et, p in sent if et is FET.MOMENT_REACTION_ROUTED}
    assert by_via[NEIGHBOUR]["rt"] == ["tok-1", "tok-2"]
    assert by_via[OTHER]["rt"] == ["tok-x"]
    # One seal along both paths: the origin takes the first, dedupes the other.
    assert by_via[NEIGHBOUR]["sealed"] == by_via[OTHER]["sealed"]


async def test_the_second_copy_of_a_reaction_is_a_quiet_no_op_at_the_origin(
    env, caplog
):
    """F13: the same sealed reaction along two routes lands once; the second
    copy is expected, so it is neither a WARNING nor a failure charged to
    the neighbour that carried it (F14)."""
    app, db, _sent, own, anna, router, _c = env
    payload = _routed(app, own, _inner(own, anna))
    await _dispatch(app, FET.MOMENT_REACTION_ROUTED, payload, from_instance=NEIGHBOUR)
    with caplog.at_level("WARNING"):
        await _dispatch(app, FET.MOMENT_REACTION_ROUTED, payload, from_instance=OTHER)
    assert await _reactions(db) == [("m-anna", RITA, "👏")]
    assert "refusing" not in caplog.text
    assert router._limiter.has_room(f"f:{OTHER}", limit=1, window_s=60)


# ── F14 (#1178 review): junk through a relay doesn't starve its honest ────


def _junk(own: str) -> dict:
    """What a misbehaving household behind a relay sends: well formed, but a
    seal that doesn't open at the origin."""
    return {
        "moment_id": "m-anna",
        "origin_instance_id": own,
        "rt": [],
        "rt_suite": RETURN_TOKEN_SUITE_AESGCM_256,
        "sealed": seal_reaction(
            origin_keywrap_pub=generate_x25519_keypair().public_key,
            inner={"kind": "moment_reaction"},
        ),
    }


async def test_junk_through_a_relay_does_not_starve_its_honest_reactions(env):
    """F14: a relay forwards sealed reactions it can't open, at up to its
    per-neighbour rate. One household sending junk at that full rate through
    relay R no longer uses up R's budget at the origin: failures are charged
    to a bucket of their own, and an honest reaction R carries next lands."""
    app, db, _sent, own, anna, _router, _c = env
    for _ in range(RELAY_PER_NEIGHBOUR_PER_MIN):
        await _dispatch(app, FET.MOMENT_REACTION_ROUTED, _junk(own))
    await _dispatch(
        app, FET.MOMENT_REACTION_ROUTED, _routed(app, own, _inner(own, anna))
    )
    assert await _reactions(db) == [("m-anna", RITA, "👏")]


async def test_the_origin_still_bounds_junk_from_one_neighbour(env):
    """F14: failures have a ceiling per delivering neighbour, so a neighbour
    can't make the origin open seals without bound."""
    app, _db, _sent, own, _anna, router, _c = env
    for _ in range(ORIGIN_FAILURES_PER_NEIGHBOUR_PER_MIN + 1):
        await _dispatch(app, FET.MOMENT_REACTION_ROUTED, _junk(own))
    assert not router._limiter.has_room(
        f"f:{NEIGHBOUR}", limit=ORIGIN_FAILURES_PER_NEIGHBOUR_PER_MIN, window_s=60
    )


def _source_payload(
    router,
    moment_id: str = "m-far",
    tokens: int = MAX_RETURN_TOKENS,
    *,
    reach: int = 5,
    hop: int | None = None,
) -> dict:
    """An envelope of *tokens* tokens whose last is ours, minted when we had
    a *reach*-hop moment at hop *hop* (default: *tokens* — a complete
    chain). With :data:`MAX_RETURN_TOKENS` (4) and reach 5, what a reactor
    five hops from the origin hands its first relay."""
    return {
        **_relay_payload("x", origin="peer-elsewhere", moment_id=moment_id),
        "rt": [
            *(f"tok-{i}" for i in range(tokens - 1)),
            _token(
                router,
                moment_id=moment_id,
                hop=tokens if hop is None else hop,
                reach=reach,
            ),
        ],
    }


async def test_a_relay_holds_one_households_own_reactions_to_the_source_rate(env):
    """F14: an envelope with the most tokens a moment carries
    (:data:`MAX_RETURN_TOKENS`) can only come from the reactor's own
    household (nobody sits beyond the last hop to relay one), so a relay
    holds it to the source rate — ≤ 10 a minute on one moment, ≤ 60 in
    all."""
    app, _db, sent, _own, _anna, router, _c = env
    payload = _source_payload(router)
    for _ in range(RELAY_SOURCE_PER_MOMENT_PER_MIN + 5):
        await _dispatch(app, FET.MOMENT_REACTION_ROUTED, payload)
    assert len(sent) == RELAY_SOURCE_PER_MOMENT_PER_MIN
    for i in range(RELAY_SOURCE_PER_MIN):
        await _dispatch(
            app, FET.MOMENT_REACTION_ROUTED, _source_payload(router, f"m-{i}")
        )
    # The 10 forwarded on m-far counted towards the 60; the 5 refused did not.
    assert len(sent) == RELAY_SOURCE_PER_MIN


@pytest.mark.parametrize("tokens", range(2, MAX_RETURN_TOKENS))
async def test_fewer_tokens_may_be_relayed_from_further_out(env, tokens):
    """v_96: with five hops, an envelope with fewer than
    :data:`MAX_RETURN_TOKENS` tokens may carry several households' reactions
    from further out (a relay drops one token per hop, and the reactor's own
    count is its hop − 1, the same as what a relay one hop further passes
    on), so it takes the wider mixed budget — ≤ 30 a minute on one moment.
    Two tokens took the source rate while the cap was 3. (One token: the
    one-token tests above.)"""
    app, _db, sent, _own, _anna, router, _c = env
    payload = _source_payload(router, tokens=tokens)
    for _ in range(RELAY_PER_MOMENT_PER_MIN + 5):
        await _dispatch(app, FET.MOMENT_REACTION_ROUTED, payload)
    assert len(sent) == RELAY_PER_MOMENT_PER_MIN


async def test_a_truncated_chain_dies_at_the_first_relay(env):
    """Fable #2: a household five hops out that drops tokens can't send junk
    three relays deep — the relay's token says the hop it had the moment
    at, and an envelope must carry exactly that many tokens."""
    app, _db, sent, _own, _anna, router, _c = env
    for tokens, hop in ((3, 4), (2, 4), (4, 3)):
        await _dispatch(
            app,
            FET.MOMENT_REACTION_ROUTED,
            _source_payload(router, tokens=tokens, hop=hop),
        )
    assert sent == []


async def test_a_last_hop_reactor_on_a_reach_3_moment_takes_the_source_rate(env):
    """Fable #2: on a reach-3 moment a reactor at hop 3 hands its relay (at
    hop 2) two tokens — nobody beyond it relays, so the relay holds it to
    the source rate (≤ 10 a minute on one moment), not the mixed one."""
    app, _db, sent, _own, _anna, router, _c = env
    payload = _source_payload(router, tokens=2, reach=3)
    for _ in range(RELAY_PER_MOMENT_PER_MIN):
        await _dispatch(app, FET.MOMENT_REACTION_ROUTED, payload)
    assert len(sent) == RELAY_SOURCE_PER_MOMENT_PER_MIN


@pytest.mark.parametrize(
    ("tokens", "forwarded"),
    [
        (PRE_V96_SOURCE_RETURN_TOKENS, RELAY_SOURCE_PER_MOMENT_PER_MIN),
        (MAX_RETURN_TOKENS, RELAY_PER_MOMENT_PER_MIN),
    ],
)
async def test_a_token_minted_before_falls_back_to_counting_tokens(
    env, tokens, forwarded
):
    """A token minted before the hop was kept in it (it lives until the
    moment expires, ≤ 30 days) is still honoured with the rule it was minted
    under: the cap was 3, so two tokens were a last-hop household's own
    reactions — the source rate; anything else the mixed one."""
    app, _db, sent, _own, _anna, router, _c = env
    legacy = _legacy_token(router)
    payload = {
        **_relay_payload("x", origin="peer-elsewhere"),
        "rt": [*(f"tok-{i}" for i in range(tokens - 1)), legacy],
    }
    for _ in range(RELAY_PER_MOMENT_PER_MIN + 5):
        await _dispatch(app, FET.MOMENT_REACTION_ROUTED, payload)
    assert len(sent) == forwarded
    assert PRE_V96_SOURCE_RETURN_TOKENS == 2


async def test_bad_tokens_from_one_neighbour_warn_up_to_a_bucket(env, caplog):
    """A neighbour handing over envelopes whose token doesn't open here is
    charged to a failure bucket of its own: a WARNING each up to it, then
    DEBUG — one noisy neighbour can't flood the log."""
    app, _db, sent, _own, _anna, router, _c = env
    bad = _relay_payload("AAAA" + _token(router)[4:])
    with caplog.at_level("DEBUG", logger="socialhome.services.moment_reaction_router"):
        for _ in range(RELAY_FAILURES_PER_NEIGHBOUR_PER_MIN + 5):
            await _dispatch(app, FET.MOMENT_REACTION_ROUTED, bad)
    refusals = [r for r in caplog.records if "refusing" in r.getMessage()]
    assert [r.levelname for r in refusals].count(
        "WARNING"
    ) == RELAY_FAILURES_PER_NEIGHBOUR_PER_MIN
    assert [r.levelname for r in refusals].count("DEBUG") == 5
    assert sent == []


async def test_a_reaction_that_does_not_lead_back_is_not_charged(env):
    """A token that opens but doesn't lead to the origin is refused before
    the neighbour's budget is charged — its honest reactions keep their
    room."""
    app, _db, sent, _own, _anna, router, _c = env
    stray = _relay_payload(_token(router), origin="peer-elsewhere")
    for _ in range(RELAY_PER_MOMENT_PER_MIN + 5):
        await _dispatch(app, FET.MOMENT_REACTION_ROUTED, stray)
    assert sent == []
    await _dispatch(app, FET.MOMENT_REACTION_ROUTED, _relay_payload(_token(router)))
    assert len(sent) == 1


def _legacy_token(router, *, to=NEIGHBOUR, prev=OTHER, moment_id="m-far") -> str:
    """``exp ‖ prev_hop`` — the plaintext before v_96 P2."""
    nonce = os.urandom(12)
    expires = int(datetime.fromisoformat(EXPIRES).timestamp())
    plain = expires.to_bytes(8, "big") + prev.encode()
    aad = f"moment-return:v1|{moment_id}|{to}".encode()
    return b64url_encode(nonce + AESGCM(router._token_key).encrypt(nonce, plain, aad))


async def test_more_than_max_return_tokens_is_refused(env):
    app, _db, sent, _own, _anna, router, _c = env
    payload = _source_payload(router, tokens=MAX_RETURN_TOKENS + 1, hop=4)
    await _dispatch(app, FET.MOMENT_REACTION_ROUTED, payload)
    assert sent == []


async def test_junk_behind_a_downstream_relay_does_not_starve_it(env):
    """F14 one hop further out: downstream relay R2 hands us a far
    household's junk at the full source rate (≤ 10 a minute on a moment,
    ≤ 60 in all). R2's honest reactions after it — on the same moment and on
    another — still go through: an envelope with one token may come from a
    relay carrying several households, so it gets a wider budget."""
    app, _db, sent, _own, _anna, router, _c = env
    token = _token(router)
    for _ in range(RELAY_SOURCE_PER_MOMENT_PER_MIN):  # junk on m-far…
        await _dispatch(app, FET.MOMENT_REACTION_ROUTED, _relay_payload(token))
    for i in range(RELAY_SOURCE_PER_MIN - RELAY_SOURCE_PER_MOMENT_PER_MIN):
        mid = f"m-{i}"  # …and on others, up to the source rate in all
        await _dispatch(
            app,
            FET.MOMENT_REACTION_ROUTED,
            _relay_payload(_token(router, moment_id=mid), moment_id=mid),
        )
    sent.clear()
    await _dispatch(app, FET.MOMENT_REACTION_ROUTED, _relay_payload(token))
    await _dispatch(
        app,
        FET.MOMENT_REACTION_ROUTED,
        _relay_payload(_token(router, moment_id="m-new"), moment_id="m-new"),
    )
    assert len(sent) == 2


# ── #1197 review: a dropping relay, stale routes, tier sums, replays ──────


async def _kept_vias(db, moment_id: str = "m-far") -> list[str]:
    stored = await _route_of(db, moment_id)
    return [r["via"] for r in nbjson.loads(stored or "[]")]


async def _copy_from(app, via: str, tok: str) -> None:
    await _dispatch(
        app,
        FET.MOMENT_CREATED,
        _far_create("m-far", hop=2, kw_fields=_origin_kw_fields(), tokens=[tok]),
        from_instance=via,
    )


@pytest.mark.parametrize("gone", ["older than v_67", "unpaired"])
async def test_a_kept_route_its_neighbour_can_no_longer_carry_gives_way(env, gone):
    """A kept route whose neighbour is no longer a confirmed v_67 peer can't
    carry a reaction; it no longer holds its slot — the next copy of the
    moment from another neighbour takes it."""
    app, db, _sent, _own, _anna, _router, _c = env
    stale = OLD if gone == "older than v_67" else NEIGHBOUR
    for via, tok in ((stale, "tok-s"), (OTHER, "tok-o"), (THIRD, "tok-t")):
        await _copy_from(app, via, tok)
    if gone == "unpaired":
        await db.enqueue(
            "UPDATE remote_instances SET status='unpairing' WHERE id=?", (stale,)
        )
    await _copy_from(app, FOURTH, "tok-f")
    assert sorted(await _kept_vias(db)) == sorted([OTHER, THIRD, FOURTH])


async def test_one_dropping_relay_cannot_take_every_reaction(env):
    """Up to three routes are kept, from distinct neighbours, and each
    reaction goes along two of them picked afresh — so a relay that sits on
    two of the paths (and drops) can't block every reaction, and a reaction
    never costs more than two envelopes."""
    app, db, sent, _own, anna, router, _c = env
    for via, tok in ((NEIGHBOUR, "tok-1"), (OTHER, "tok-2"), (THIRD, "tok-3")):
        await _copy_from(app, via, tok)
    await _copy_from(app, FOURTH, "tok-4")  # all three slots are taken
    assert len(await _kept_vias(db)) == MAX_KEPT_ROUTES == 3
    router._rng = random.Random(1197)
    picks: list[frozenset[str]] = []
    for i in range(30):
        sent.clear()
        await router._send_routed("m-far", anna, "👏", _now_ms(i))
        targets = [to for to, et, _p in sent if et is FET.MOMENT_REACTION_ROUTED]
        assert len(targets) == len(set(targets)) == MAX_ROUTES
        picks.append(frozenset(targets))
    # Every pair of kept routes is skipped by some reaction: whichever two
    # paths one relay sits on, the third carried a reaction around it.
    assert len(set(picks)) == 3
    assert FOURTH not in set().union(*picks)


async def test_one_neighbour_is_held_to_one_relay_rate(env):
    """Two-token (source) and one-token envelopes from one neighbour share
    one budget — ≤ 180 a minute in all, the source traffic ≤ 60 of it."""
    app, _db, sent, _own, _anna, router, _c = env
    for i in range(RELAY_SOURCE_PER_MIN + 10):
        await _dispatch(
            app, FET.MOMENT_REACTION_ROUTED, _source_payload(router, f"s-{i}")
        )
    assert len(sent) == RELAY_SOURCE_PER_MIN
    for i in range(RELAY_PER_NEIGHBOUR_PER_MIN + 10):
        mid = f"x-{i}"
        await _dispatch(
            app,
            FET.MOMENT_REACTION_ROUTED,
            _relay_payload(_token(router, moment_id=mid), moment_id=mid),
        )
    assert len(sent) == RELAY_PER_NEIGHBOUR_PER_MIN


async def test_one_neighbour_is_held_to_one_rate_per_moment(env):
    """…and on one moment ≤ 30 a minute in all, the source traffic ≤ 10."""
    app, _db, sent, _own, _anna, router, _c = env
    for _ in range(RELAY_SOURCE_PER_MOMENT_PER_MIN + 5):
        await _dispatch(app, FET.MOMENT_REACTION_ROUTED, _source_payload(router))
    token = _token(router)
    for _ in range(RELAY_PER_MOMENT_PER_MIN + 5):
        await _dispatch(app, FET.MOMENT_REACTION_ROUTED, _relay_payload(token))
    assert len(sent) == RELAY_PER_MOMENT_PER_MIN


async def test_replays_do_not_fill_the_neighbour_backstop(env, monkeypatch):
    """A relay replaying one genuine sealed reaction is turned away on its
    digest before any crypto, in a bucket of its own: neither the seal
    backstop nor the failures fill, and its honest reaction still lands."""
    app, db, _s, own, anna, router, _c = env
    payload = _routed(app, own, _inner(own, anna))
    await _dispatch(app, FET.MOMENT_REACTION_ROUTED, payload)
    opened = 0
    real_open = mrr.open_reaction

    def _counting_open(**kw):
        nonlocal opened
        opened += 1
        return real_open(**kw)

    monkeypatch.setattr(mrr, "open_reaction", _counting_open)
    for _ in range(ORIGIN_PER_NEIGHBOUR_PER_MIN):
        await _dispatch(app, FET.MOMENT_REACTION_ROUTED, payload)
    assert opened == 0
    assert router._limiter.has_room(f"f:{NEIGHBOUR}", limit=1, window_s=60)
    honest = _routed(app, own, _inner(own, anna, emoji="🔥", at_ms=_now_ms(1)))
    await _dispatch(app, FET.MOMENT_REACTION_ROUTED, honest)
    assert await _reactions(db) == [("m-anna", RITA, "🔥")]
