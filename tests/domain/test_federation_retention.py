"""Tests for socialhome.domain.federation_retention — §4.4.7 outbox TTL policy."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from socialhome.domain.federation import FederationEventType
from socialhome.domain.federation_retention import (
    BEST_EFFORT,
    CAPPED_DELETE_KEY_PREFIX,
    EVICT_FIRST_KEY_PREFIXES,
    LONG_LIVED,
    LONG_LIVED_TTL,
    NEVER_DROP,
    OWN_DELETE_KEY_PREFIX,
    RELAYED_DELETE_KEY_PREFIX,
    RELAYED_MOMENT_KEY_PREFIX,
    RELAYED_ROUTE_KEY_PREFIX,
    RETENTION_DAYS,
    SHORT_LIVED,
    SHORT_LIVED_TTL,
    TERMINAL_GRACE,
    admin_seed_key_prefix,
    capped_delete_key,
    is_long_lived,
    moment_delete_key,
    relayed_delete_prefix,
    relayed_moment_key,
    relayed_route_key,
    retention_expires_at,
    roster_snapshot_key_prefix,
    supersede_key,
)
from socialhome.domain.moment import MOMENT_MAX_LIFETIME_DAYS


def test_never_drop_event_has_no_expiry():
    """A NEVER_DROP event retries indefinitely — no expires_at."""
    assert retention_expires_at(FederationEventType.SPACE_DISSOLVED) is None
    assert retention_expires_at(FederationEventType.SPACE_MEMBER_BANNED) is None
    assert retention_expires_at(FederationEventType.UNPAIR) is None


def test_ordinary_event_expires_in_seven_days():
    """An ordinary event gets a ~7-day TTL from now (parses, in window)."""
    now = datetime.now(UTC)
    iso = retention_expires_at(FederationEventType.SPACE_POST_CREATED)
    assert iso is not None
    parsed = datetime.fromisoformat(iso)
    assert parsed > now + timedelta(days=6)
    assert parsed < now + timedelta(days=8)


def test_retention_days_constant():
    """RETENTION_DAYS is 7 (§4.4.7)."""
    assert RETENTION_DAYS == 7


def test_terminal_grace_is_positive_timedelta():
    """TERMINAL_GRACE is a positive timedelta of a sane minimum (≥1h)."""
    assert isinstance(TERMINAL_GRACE, timedelta)
    assert TERMINAL_GRACE > timedelta(0)
    assert TERMINAL_GRACE >= timedelta(hours=1)


def test_retention_expires_at_honours_injected_now():
    """The ``now`` kwarg anchors the expiry deterministically."""
    base = datetime(2026, 1, 1, tzinfo=UTC)
    iso = retention_expires_at(FederationEventType.DM_MESSAGE, now=base)
    assert iso is not None
    assert datetime.fromisoformat(iso) == base + timedelta(days=RETENTION_DAYS)


def test_never_drop_membership():
    """NEVER_DROP carries the expected security / structural members."""
    expected = {
        FederationEventType.SPACE_DISSOLVED,
        FederationEventType.SPACE_MEMBER_BANNED,
        FederationEventType.SPACE_MEMBER_UNBANNED,
        FederationEventType.SPACE_MEMBER_ROLE_CHANGED,
        FederationEventType.SPACE_REMOTE_ADMIN_KICK,
        FederationEventType.SPACE_KEY_EXCHANGE,
        FederationEventType.SPACE_KEY_EXCHANGE_REKEY,
        FederationEventType.SPACE_ADMIN_KEY_SHARE,
        # v_44 — a lost rotation bundle leaves a member pinned to a key the
        # revoked household still holds.
        FederationEventType.SPACE_AUTHORITY_ROTATED,
        FederationEventType.UNPAIR,
    }
    # Exact equality — catches an accidentally dropped OR added member, so the
    # set stays the deliberate §4.4.7 security/structural list.
    assert expected == NEVER_DROP


# ── Ephemeral state: latest-only and short-lived (§4.4.7) ──────────────────


def test_online_status_supersedes_per_user_across_the_three_types():
    """ONLINE / IDLE / OFFLINE for one person share one key — only the
    latest of them is worth delivering — and another person has another."""
    keys = {
        supersede_key(t, space_id=None, payload={"user_id": "u1"})
        for t in (
            FederationEventType.USER_ONLINE,
            FederationEventType.USER_IDLE,
            FederationEventType.USER_OFFLINE,
        )
    }
    assert len(keys) == 1
    (key,) = keys
    assert key is not None
    other = supersede_key(
        FederationEventType.USER_ONLINE, space_id=None, payload={"user_id": "u2"}
    )
    assert other != key


def test_location_supersedes_per_user_and_space():
    a = supersede_key(
        FederationEventType.SPACE_LOCATION_UPDATED,
        space_id="s1",
        payload={"user_id": "u1", "lat": 1.0},
    )
    assert a is not None
    assert a == supersede_key(
        FederationEventType.SPACE_LOCATION_UPDATED,
        space_id="s1",
        payload={"user_id": "u1", "lat": 2.0},
    )
    assert a != supersede_key(
        FederationEventType.SPACE_LOCATION_UPDATED,
        space_id="s2",
        payload={"user_id": "u1"},
    )
    assert a != supersede_key(
        FederationEventType.SPACE_LOCATION_UPDATED,
        space_id="s1",
        payload={"user_id": "u2"},
    )


def test_location_and_online_keys_never_collide():
    assert supersede_key(
        FederationEventType.USER_ONLINE, space_id="s1", payload={"user_id": "u1"}
    ) != supersede_key(
        FederationEventType.SPACE_LOCATION_UPDATED,
        space_id="s1",
        payload={"user_id": "u1"},
    )


def test_a_poll_vote_supersedes_per_space_poll_and_voter():
    """A vote is the voter's whole selection — state, not history: an older
    one delivered after a newer one would roll it back."""

    def key(space="s1", post="p1", voter="u1", **over):
        return supersede_key(
            FederationEventType.SPACE_POLL_VOTE_CAST,
            space_id=space,
            payload={
                "post_id": post,
                "voter_user_id": voter,
                "option_ids": ["a"],
                **over,
            },
        )

    assert key() == "poll-vote:s1:p1:u1"
    assert key() == key(option_ids=[])
    assert len({key(), key(space="s2"), key(post="p2"), key(voter="u2")}) == 4
    for broken in (key(space=None), key(post=""), key(voter=""), key(post=5)):
        assert broken is None
    # A poll's definition and its close are not latest-only state.
    for t in (
        FederationEventType.SPACE_POLL_CREATED,
        FederationEventType.SPACE_POLL_CLOSED,
    ):
        assert (
            supersede_key(
                t, space_id="s1", payload={"post_id": "p1", "voter_user_id": "u1"}
            )
            is None
        )


def test_ordinary_events_never_supersede():
    """A DM or a post is never replaced by a later one."""
    for t in (
        FederationEventType.DM_MESSAGE,
        FederationEventType.SPACE_POST_CREATED,
        FederationEventType.CALL_ICE_CANDIDATE,
    ):
        assert supersede_key(t, space_id="s1", payload={"user_id": "u1"}) is None


def test_a_keyed_type_without_its_fields_does_not_supersede():
    """No user or no space → no key: never collapse distinct rows by guess."""
    assert (
        supersede_key(FederationEventType.USER_ONLINE, space_id=None, payload={})
        is None
    )
    assert (
        supersede_key(
            FederationEventType.SPACE_LOCATION_UPDATED,
            space_id=None,
            payload={"user_id": "u1"},
        )
        is None
    )


def test_call_negotiation_lives_two_minutes():
    """A call rings for 90 s; an offer / answer / candidate queued longer
    than that is noise."""
    base = datetime(2026, 1, 1, tzinfo=UTC)
    for t in SHORT_LIVED:
        iso = retention_expires_at(t, now=base)
        assert iso is not None
        assert datetime.fromisoformat(iso) == base + SHORT_LIVED_TTL
    assert SHORT_LIVED_TTL == timedelta(minutes=2)
    assert not SHORT_LIVED & NEVER_DROP


def test_every_call_signal_but_the_terminal_ones_is_short_lived():
    """HANGUP / END close a call record on the far side — one per call,
    worth delivering late; everything else is negotiation."""
    calls = {t for t in FederationEventType if t.value.startswith("call_")}
    terminal = {FederationEventType.CALL_HANGUP, FederationEventType.CALL_END}
    links = {
        FederationEventType.FEDERATION_RTC_OFFER,
        FederationEventType.FEDERATION_RTC_ANSWER,
    }
    assert calls - terminal == set(SHORT_LIVED) - links
    base = datetime(2026, 1, 1, tzinfo=UTC)
    for t in terminal:
        iso = retention_expires_at(t, now=base)
        assert iso is not None
        assert datetime.fromisoformat(iso) == base + timedelta(days=RETENTION_DAYS)


def test_a_moment_delete_lives_thirty_days():
    """v_66: a moment's delete must still arrive after a long absence — as
    long as a moment can live — but not forever, and stays evictable."""
    base = datetime(2026, 10, 25, tzinfo=UTC)
    assert LONG_LIVED == {FederationEventType.MOMENT_DELETED}
    iso = retention_expires_at(FederationEventType.MOMENT_DELETED, now=base)
    assert datetime.fromisoformat(iso) == base + LONG_LIVED_TTL
    assert (
        LONG_LIVED_TTL == timedelta(days=MOMENT_MAX_LIFETIME_DAYS) == timedelta(days=30)
    )
    assert not LONG_LIVED & NEVER_DROP
    assert not LONG_LIVED & SHORT_LIVED
    # A moment's create keeps the ordinary week.
    created = retention_expires_at(FederationEventType.MOMENT_CREATED, now=base)
    assert datetime.fromisoformat(created) == base + timedelta(days=7)


def test_a_moment_delete_is_keyed_by_who_signed_it():
    """Adversarial review F2: our own delete and a relayed one are told apart
    (and a relayed one per origin), so the outbox can cap the relayed ones."""
    MD = FederationEventType.MOMENT_DELETED
    own = {"moment_id": "m1", "origin_instance_id": "me"}
    relayed = {"moment_id": "m1", "origin_instance_id": "them"}
    assert moment_delete_key(MD, own, own_instance_id="me") == (
        f"{OWN_DELETE_KEY_PREFIX}m1"
    )
    key = moment_delete_key(MD, relayed, own_instance_id="me")
    assert key == f"{RELAYED_DELETE_KEY_PREFIX}them:m1"
    assert key.startswith(relayed_delete_prefix("them"))
    assert not key.startswith(relayed_delete_prefix("the"))
    assert capped_delete_key("them", "m1").startswith(CAPPED_DELETE_KEY_PREFIX)
    # Anything else, or a delete missing its ids, has no such key.
    assert (
        moment_delete_key(FederationEventType.MOMENT_CREATED, own, own_instance_id="me")
        is None
    )
    assert moment_delete_key(MD, {"moment_id": "m1"}, own_instance_id="me") is None


def test_only_an_uncapped_moment_delete_is_long_lived():
    MD = FederationEventType.MOMENT_DELETED
    assert is_long_lived(MD, None)  # queued before keys existed
    assert is_long_lived(MD, f"{OWN_DELETE_KEY_PREFIX}m1")
    assert is_long_lived(MD, f"{RELAYED_DELETE_KEY_PREFIX}them:m1")
    assert not is_long_lived(MD, capped_delete_key("them", "m1"))
    assert not is_long_lived(FederationEventType.MOMENT_CREATED, None)


def test_relayed_moment_rows_have_their_own_key():
    """v_96 (F5): a relayed create or totals update is keyed per (kind,
    origin, moment) under one prefix — latest-only per peer and moment, and
    evicted first; never the delete class (not long-lived)."""
    create = relayed_moment_key("create", "them", "m1")
    counts = relayed_moment_key("counts", "them", "m1")
    assert create == f"{RELAYED_MOMENT_KEY_PREFIX}create:them:m1"
    assert counts == f"{RELAYED_MOMENT_KEY_PREFIX}counts:them:m1"
    assert create != counts
    assert RELAYED_MOMENT_KEY_PREFIX == "moment-relay:"
    assert not create.startswith(RELAYED_DELETE_KEY_PREFIX)
    assert not is_long_lived(FederationEventType.MOMENT_CREATED, create)
    assert set(EVICT_FIRST_KEY_PREFIXES) == {
        "moment-delete:relay",
        RELAYED_MOMENT_KEY_PREFIX,
        RELAYED_ROUTE_KEY_PREFIX,
    }


def test_a_relayed_route_leg_has_its_own_evict_first_key():
    """A route leg relayed for another origin: one key per leg (never the
    latest-only collapse of two legs), evicted first, not long-lived, and
    no other prefix's (a moment or delete key never matches it)."""
    key = relayed_route_key("leg-1")
    assert key == "routed-relay:leg-1" and key.startswith(RELAYED_ROUTE_KEY_PREFIX)
    assert relayed_route_key("leg-2") != key
    assert key.startswith(EVICT_FIRST_KEY_PREFIXES)
    assert not is_long_lived(FederationEventType.SPACE_ROUTED, key)
    for other in (RELAYED_MOMENT_KEY_PREFIX, RELAYED_DELETE_KEY_PREFIX):
        assert not key.startswith(other)


def test_a_space_post_reaction_keeps_only_its_latest_toggle_queued():
    """v_93 — a reaction is state per (space, post, user, emoji): a newer
    toggle replaces the queued one, so a flood of toggles holds one outbox
    slot per reaction, not one per click."""
    from socialhome.domain.federation import FederationEventType as FET
    from socialhome.domain.federation_retention import supersede_key

    payload = {"post_id": "p1", "user_id": "u1", "emoji": "👍", "action": "add"}
    key = supersede_key(FET.SPACE_POST_REACTION, space_id="sp", payload=payload)
    assert key == "reaction:sp:p1:u1:👍"
    assert key == supersede_key(
        FET.SPACE_POST_REACTION, space_id="sp", payload={**payload, "action": "remove"}
    )
    assert key != supersede_key(
        FET.SPACE_POST_REACTION, space_id="sp", payload={**payload, "emoji": "🎉"}
    )
    for broken in ({**payload, "post_id": ""}, {**payload, "emoji": None}):
        assert (
            supersede_key(FET.SPACE_POST_REACTION, space_id="sp", payload=broken)
            is None
        )
    assert (
        supersede_key(FET.SPACE_POST_REACTION, space_id=None, payload=payload) is None
    )


def test_a_seed_share_supersedes_per_space_and_names_its_space():
    """A household needs only the newest seed share of a space: a queued
    older one would carry the seed of a retired key. One slot per (peer,
    space) — and the key starts with ``admin_seed_key_prefix`` so a rotation
    drops every queued share for that space (a stale one must never land
    after a revocation)."""
    t = FederationEventType.SPACE_ADMIN_KEY_SHARE
    a = supersede_key(t, space_id="s1", payload={"space_seed": "x"})
    assert a is not None
    assert a == supersede_key(t, space_id="s1", payload={"space_seed": "y"})
    assert a != supersede_key(t, space_id="s2", payload={"space_seed": "x"})
    assert a.startswith(admin_seed_key_prefix("s1"))
    assert not a.startswith(admin_seed_key_prefix("s"))
    assert supersede_key(t, space_id=None, payload={}) is None


def test_a_roster_snapshot_supersedes_per_space_and_part():
    """Should-fix 5: a newer roster snapshot to a household replaces the
    queued older one (per peer — the outbox key is per recipient — space
    and part), so a household away for a while holds one snapshot, not
    one per repair."""

    def key(space="s1", **payload):
        return supersede_key(
            FederationEventType.SPACE_ROSTER_SNAPSHOT,
            space_id=space,
            payload={"space_id": space, "entries": [{"seat": 1}], **payload},
        )

    assert key() == "roster-snapshot:s1:0"
    assert key(snapshot_id="a", part=0, parts=2) == key()
    assert key(snapshot_id="a", part=1, parts=2) == "roster-snapshot:s1:1"
    assert key(space="s2") != key()
    assert key(space=None) is None
    assert key(part="x") is None
    assert key().startswith(roster_snapshot_key_prefix("s1"))
    assert not key(space="s10").startswith(roster_snapshot_key_prefix("s1"))


def test_a_credentials_only_snapshot_has_its_own_key():
    """#1375 adversarial review: a credentials-only snapshot (``entries:
    []``) shared part 0's key with a full roster snapshot and replaced it in
    the outbox. It has its own latest-only key, outside the roster prefix."""
    key = supersede_key(
        FederationEventType.SPACE_ROSTER_SNAPSHOT,
        space_id="s1",
        payload={"space_id": "s1", "entries": [], "writer_cert": {}},
    )
    assert key == "roster-credentials:s1"
    assert not key.startswith(roster_snapshot_key_prefix("s1"))
    assert (
        supersede_key(
            FederationEventType.SPACE_ROSTER_SNAPSHOT,
            space_id=None,
            payload={"entries": []},
        )
        is None
    )


def test_a_queued_sync_page_is_replaced_by_a_newer_one():
    """Sync pages push: an offline member household gets only the newest
    page of a space — every page for it supersedes the queued older one
    (one outbox slot per space and peer)."""
    key = supersede_key(
        FederationEventType.SPACE_SYNC_PAGE, space_id="sp-1", payload={}
    )
    assert key == "sync-page:sp-1"
    assert (
        supersede_key(FederationEventType.SPACE_SYNC_PAGE, space_id=None, payload={})
        is None
    )


def test_a_direct_links_signals_are_best_effort_never_queued():
    """N2 + Fable round 3, I7: a link's OFFER / ANSWER / candidates go live
    or not at all — an OFFER queued while its candidates were dropped
    would arrive without them. The side that sent it aborts the handshake
    and the next send dials again."""
    assert BEST_EFFORT == frozenset(
        {
            FederationEventType.FEDERATION_RTC_ICE,
            FederationEventType.FEDERATION_RTC_OFFER,
            FederationEventType.FEDERATION_RTC_ANSWER,
        }
    )
    assert not BEST_EFFORT & NEVER_DROP
    assert not BEST_EFFORT & SHORT_LIVED
