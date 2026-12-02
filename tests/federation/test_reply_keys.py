"""Tests for :mod:`socialhome.federation.reply_keys` (v_98): the per-request
reply key of a direct answer to a household we hold no row for."""

from __future__ import annotations

import os

import pytest

from socialhome.crypto import derive_instance_id, generate_identity_keypair
from socialhome.domain.federation import InstanceSource
from socialhome.federation import reply_keys as rk
from socialhome.federation import routed_crypto
from socialhome.infrastructure.key_manager import KeyManager

HOLDER_KP = generate_identity_keypair()
HOLDER = derive_instance_id(HOLDER_KP.public_key)


def _km() -> KeyManager:
    return KeyManager(os.urandom(KeyManager.KEK_BYTES))


def _answer_envelope(keys: rk.ReplyKeys, field: dict, **over) -> dict:
    """A holder's answer header for *field* (from the holder's own table)."""
    holder_side = rk.ReplyKeys(_km())
    answer = holder_side.note("reader", field)
    assert answer is not None
    env = {
        "from_instance": HOLDER,
        "event_type": "space_media_blob",
        **holder_side.routing_fields(answer, HOLDER_KP.public_key),
    }
    env.update(over)
    return env, answer


def test_the_suite_follows_the_crypto_rule():
    assert rk.REPLY_KEY_SUITE_X25519_HKDF in rk.SUPPORTED_REPLY_KEY_SUITES
    assert issubclass(rk.UnsupportedReplyKeySuite, ValueError)
    field = rk.ReplyKeys(_km()).mint(HOLDER)
    with pytest.raises(rk.UnsupportedReplyKeySuite):
        rk.parse_reply_key({**field, "suite": "x25519-hkdf-sha512-v2"})
    with pytest.raises(rk.UnsupportedReplyKeySuite):
        rk.parse_reply_key({k: v for k, v in field.items() if k != "suite"})


@pytest.mark.parametrize(
    "bad",
    [
        None,
        "x",
        {"suite": rk.REPLY_KEY_SUITE_X25519_HKDF, "pk": "AAAA", "inbox": "a" * 32},
        {"suite": rk.REPLY_KEY_SUITE_X25519_HKDF, "pk": None, "inbox": "a" * 32},
        {"suite": rk.REPLY_KEY_SUITE_X25519_HKDF, "pk": "A" * 43, "inbox": "../x"},
        {"suite": rk.REPLY_KEY_SUITE_X25519_HKDF, "pk": "A" * 43, "inbox": "A" * 32},
    ],
)
def test_a_malformed_reply_key_is_refused(bad):
    with pytest.raises((ValueError, TypeError)):
        rk.parse_reply_key(bad)


def test_both_sides_derive_the_same_key_and_the_reader_gets_a_transient_row():
    reader = rk.ReplyKeys(_km())
    field = reader.mint(HOLDER)
    env, answer = _answer_envelope(reader, field)
    inst = reader.instance_for(field["inbox"], env)
    assert inst is not None
    assert inst.id == HOLDER
    assert inst.source is InstanceSource.SPACE_SESSION
    assert inst.remote_identity_pk == HOLDER_KP.public_key.hex()
    assert reader._key_manager.decrypt(inst.key_remote_to_self) == answer.key
    assert reader.inbox_for_frame(HOLDER, env) == field["inbox"]
    assert reader.inbox_for_frame("someone-else", env) is None


@pytest.mark.parametrize(
    "over",
    [
        {"from_instance": "someone-else"},
        {"identity_pk": generate_identity_keypair().public_key.hex()},
        {"identity_pk": "zz"},
        {"event_type": "dm_message"},
        {"reply_to": "0" * 32},
        {"reply_eph_pk": "!!"},
    ],
    ids=[
        "other sender",
        "key of another",
        "bad key",
        "other type",
        "other request",
        "bad eph",
    ],
)
def test_an_answer_that_is_not_for_our_request_gets_no_row(over):
    reader = rk.ReplyKeys(_km())
    field = reader.mint(HOLDER)
    env, _ = _answer_envelope(reader, field, **over)
    assert reader.instance_for(field["inbox"], env) is None


def test_an_unknown_inbox_gets_no_row():
    reader = rk.ReplyKeys(_km())
    field = reader.mint(HOLDER)
    env, _ = _answer_envelope(reader, field)
    assert reader.instance_for("f" * 32, env) is None
    assert reader.instance_for("not-an-inbox", env) is None


def test_one_live_key_per_holder_renewed_by_each_request(monkeypatch):
    """Round 2 I1: one key and inbox per holder — its web address stays the
    same (the #1441 guards keep it proven), its lifetime renewed."""
    now = [1000.0]
    monkeypatch.setattr(rk.time, "monotonic", lambda: now[0])
    reader = rk.ReplyKeys(_km())
    first = reader.mint("h1")
    now[0] += rk.REPLY_KEY_TTL_S - 1
    assert reader.mint("h1") == first
    now[0] += rk.REPLY_KEY_TTL_S - 1
    assert reader.mint("h1") == first  # still live: renewed
    assert reader.mint("h2") != first


def test_the_reader_table_is_bounded_and_refuses_rather_than_evicts(monkeypatch):
    monkeypatch.setattr(rk, "MAX_PENDING", 2)
    reader = rk.ReplyKeys(_km())
    first = reader.mint("h1")
    assert reader.mint("h2") is not None
    assert reader.mint("h3") is None  # full: refused
    assert reader.mint("h1") == first  # a live one is never evicted


def test_keys_lapse_after_their_ttl(monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(rk.time, "monotonic", lambda: now[0])
    reader = rk.ReplyKeys(_km())
    field = reader.mint(HOLDER)
    env, _ = _answer_envelope(reader, field)
    holder = rk.ReplyKeys(_km())
    holder.note("reader", field)
    now[0] += rk.REPLY_KEY_TTL_S + 1
    # The holder's half lapses first; the reader keeps its own a grace
    # longer (final review I4), so a frame sealed late still opens.
    assert holder.answer_key("reader") is None
    assert reader.instance_for(field["inbox"], env) is not None
    now[0] += rk.REPLY_KEY_GRACE_S
    assert reader.instance_for(field["inbox"], env) is None


def test_the_holder_table_is_bounded(monkeypatch):
    monkeypatch.setattr(rk, "MAX_ANSWER_KEYS", 1)
    holder = rk.ReplyKeys(_km())
    field = rk.ReplyKeys(_km()).mint(HOLDER)
    assert holder.note("r1", field) is not None
    assert holder.note("r2", field) is None
    # The same requester's newer request replaces its own key.
    assert holder.note("r1", field) is not None


def test_a_malformed_renewal_never_costs_the_live_key():
    """Round 2 M1: the key is derived before the live one is replaced."""
    holder = rk.ReplyKeys(_km())
    field = rk.ReplyKeys(_km()).mint(HOLDER)
    live = holder.note("r1", field)
    with pytest.raises((ValueError, TypeError)):
        holder.note("r1", {**field, "pk": "AAAA"})
    assert holder.answer_key("r1") == live


def test_an_answer_names_its_suite_and_it_must_be_the_requests():
    reader = rk.ReplyKeys(_km())
    field = reader.mint(HOLDER)
    env, _ = _answer_envelope(reader, field)
    assert env[rk.REPLY_SUITE_FIELD] == rk.REPLY_KEY_SUITE_X25519_HKDF
    assert reader.instance_for(field["inbox"], env) is not None
    del env[rk.REPLY_SUITE_FIELD]
    assert reader.instance_for(field["inbox"], env) is None
    env[rk.REPLY_SUITE_FIELD] = "x25519-hkdf-sha512-v9"
    assert reader.instance_for(field["inbox"], env) is None


def test_each_answer_gets_its_own_key():
    """The holder's ephemeral is fresh per request: two answers to the same
    request key never share a key."""
    field = rk.ReplyKeys(_km()).mint(HOLDER)
    holder = rk.ReplyKeys(_km())
    k1 = holder.note("r", field).key
    k2 = holder.note("r", field).key
    assert k1 != k2 and len(k1) == 32
    priv, _pub = routed_crypto.generate_ephemeral_keypair()
    a = rk.derive_reply_key(my_priv_b64=priv, peer_pub_b64=field["pk"], inbox="a" * 32)
    b = rk.derive_reply_key(my_priv_b64=priv, peer_pub_b64=field["pk"], inbox="b" * 32)
    assert a != b


def test_the_reader_derives_once_per_holder_ephemeral_not_per_frame(monkeypatch):
    """The reader's X25519 + HKDF runs once per answer key (the holder's
    ``reply_eph_pk``), not once per incoming frame; a different ephemeral
    — the holder's next request answer — derives anew, never reusing."""
    reader = rk.ReplyKeys(_km())
    field = reader.mint(HOLDER)
    env1, a1 = _answer_envelope(reader, field)
    env2, a2 = _answer_envelope(reader, field)
    assert env1[rk.REPLY_EPH_FIELD] != env2[rk.REPLY_EPH_FIELD]
    calls: list[str] = []
    real = rk.derive_reply_key

    def spy(**kw):
        calls.append(kw["peer_pub_b64"])
        return real(**kw)

    monkeypatch.setattr(rk, "derive_reply_key", spy)
    km = reader._key_manager
    for _ in range(3):
        inst = reader.instance_for(field["inbox"], env1)
        assert km.decrypt(inst.key_remote_to_self) == a1.key
    assert calls == [env1[rk.REPLY_EPH_FIELD]]
    inst = reader.instance_for(field["inbox"], env2)
    assert km.decrypt(inst.key_remote_to_self) == a2.key
    assert calls == [env1[rk.REPLY_EPH_FIELD], env2[rk.REPLY_EPH_FIELD]]
    # One cached key per entry: the first ephemeral derives anew again.
    inst = reader.instance_for(field["inbox"], env1)
    assert km.decrypt(inst.key_remote_to_self) == a1.key
    assert len(calls) == 3
    # A bad ephemeral after a cached one never reuses the cached key.
    assert (
        reader.instance_for(field["inbox"], {**env1, rk.REPLY_EPH_FIELD: "!!"}) is None
    )
