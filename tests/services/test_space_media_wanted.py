"""Tests for socialhome.services.space_media_wanted (v_92 SPACE_MEDIA_WANTED)."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from socialhome.domain.federation import (
    DeliveryResult,
    FederationEvent,
    FederationEventType,
)
from socialhome.domain.federation_capabilities import FederationCapability
from socialhome.domain.file_hashes import space_content_media_name
from socialhome.domain.gfs_space_media import PIECE_BYTES
from socialhome.domain.space import (
    JoinMode,
    Space,
    SpaceFeatures,
    SpaceMember,
    SpaceRole,
    SpaceType,
)
from socialhome.federation.reply_keys import (
    REPLY_KEY_FIELD,
    REPLY_KEY_SUITE_X25519_HKDF,
)
from socialhome.federation.sync.space import file_gate as file_gate_mod
from socialhome.federation.sync.space.file_gate import (
    BUDGET_WINDOW_S,
    MAX_ASKED_FILE_BYTES,
    DirectUploadBudget,
)
from socialhome.federation.sync.space.trusted_helpers import (
    HELPER_ROLES,
    helper_offset,
)
from socialhome.repositories.space_remote_member_repo import (
    SqliteSpaceRemoteMemberRepo,
)
from socialhome.repositories.space_repo import SqliteSpaceRepo
from socialhome.services import space_media_wanted as mod
from socialhome.services.inbound_media_store import space_direct_media_name
from socialhome.services.media_file_hasher import MediaFileHasher
from socialhome.services.space_media_direct import (
    MAX_PIECE_MISSES,
    PIECE_CHARGE_BYTES,
    SpaceMediaDirect,
)
from socialhome.services.space_media_wanted import (
    MAX_HELPERS,
    MAX_WANTED_FILES,
    NAME_COOLDOWN_S,
    SpaceMediaWanted,
    SpaceMediaWantedProvider,
)
from socialhome.services.space_writer_households import SpaceWriterHouseholds

V92 = FederationCapability.MIN_FOR_SPACE_MEDIA_WANTED
SPACE = "sp-1"
SELF = "me"
HOST = "host"


def _sc(tag: str, ext: str = ".webp") -> str:
    return space_content_media_name(SPACE, tag * 64, "x" + ext)


def _sc_n(i: int) -> str:
    return space_content_media_name(SPACE, f"{i:064x}", "x.webp")


# ── Requester stubs ──────────────────────────────────────────────────────


class _Refs:
    def __init__(self, rows=None):
        #: basename → [(space, item, created_at)]
        self.rows: dict[str, list[tuple[str, str, str]]] = rows or {}
        self.asked: list[str] = []
        #: item → owner (``live_item_files``' author of the item's files).
        self.owners: dict[str, str] = {}
        #: space → [(created_at, item, owner, [basenames])], newest first.
        self.recent: dict[str, list[tuple[str, str, str | None, list[str]]]] = {}
        self.recent_asked: list[tuple[str, str, int]] = []

    async def space_rows_of(self, basename):
        self.asked.append(basename)
        return sorted(self.rows.get(basename, []))

    async def live_item_files(self, space_id, item_id):
        owner = self.owners.get(item_id)
        return [] if owner is None else [("f.webp", owner)]

    async def recent_item_files(self, space_id, *, cutoff, limit):
        self.recent_asked.append((space_id, cutoff, limit))
        return list(self.recent.get(space_id, []))[:limit]


@dataclass
class _Seat:
    user_id: str
    role: SpaceRole


@dataclass
class _Space:
    id: str
    owner_instance_id: str
    space_type: SpaceType = SpaceType.PRIVATE
    features: SpaceFeatures = field(default_factory=SpaceFeatures)


class _Spaces:
    def __init__(self, *, role=SpaceRole.MEMBER, host=HOST, members=(), gfs=False):
        self.role = role
        self.host = host
        self.members = set(members)
        #: v_97 — a GFS space (global): its files come from the GFS cache.
        self.gfs = gfs

    async def get(self, space_id):
        if not space_id.startswith("sp-"):
            return None
        kind = SpaceType.GLOBAL if self.gfs else SpaceType.PRIVATE
        return _Space(space_id, self.host, space_type=kind)

    async def list_local_member_user_ids(self, space_id):
        return ["u-me"]

    async def list_members(self, space_id):
        return [_Seat("u-me", self.role)]

    async def list_member_instances(self, space_id):
        return sorted(self.members)

    async def get_invited_by(self, space_id):
        return None


class _Seats:
    def __init__(self, helpers=(), seats=()):
        self.helpers = list(helpers)
        self.asked: list[frozenset[str]] = []
        #: ``(instance_id, user_id)`` live seats of the space.
        self.seats = list(seats)

    async def list_for_space(self, space_id):
        return [
            SimpleNamespace(instance_id=i, user_id=u, space_id=space_id)
            for i, u in self.seats
        ]

    async def list_instances_with_roles(self, space_id, roles):
        self.asked.append(frozenset(roles))
        return list(self.helpers)


@dataclass
class _Fed:
    versions: dict[str, int] = field(default_factory=dict)
    fail: set[str] = field(default_factory=set)
    sent: list[tuple[str, FederationEventType, dict, str | None]] = field(
        default_factory=list
    )
    #: This household reaches the host other than through a GFS (P10).
    direct: bool = True

    #: Our web address as announced to a seat (decision C), or None.
    address: str | None = None

    async def reaches_host_directly(self, space_id):
        return self.direct

    #: Households we hold no row for (v_98: a reply key, a dial first).
    rowless: set[str] = field(default_factory=set)
    dialled: list[str] = field(default_factory=list)

    async def direct_request_fields(self, holder, *, dial_s=0.0):
        # Decision C (a seat): our web address; a rowless holder is dialled
        # (dial_s) and gets a reply key (FederationService's, tested there).
        if holder in self.rowless:
            if dial_s > 0:
                self.dialled.append(holder)
            return {REPLY_KEY_FIELD: {"suite": REPLY_KEY_SUITE_X25519_HKDF}}
        return {"web_address": self.address} if self.address else {}

    async def space_member_supports(self, instance_id, *, min_version):
        return self.versions.get(instance_id, 0) >= min_version

    async def send_with_mesh_fallback(
        self, *, to_instance_id, event_type, payload, space_id=None
    ):
        self.sent.append((to_instance_id, event_type, payload, space_id))
        ok = to_instance_id not in self.fail
        return DeliveryResult(
            instance_id=to_instance_id, ok=ok, error=None if ok else "no_route"
        )


class _Contact:
    def __init__(self, silent=()):
        self.silent = set(silent)

    def is_silent(self, space_id):
        return space_id in self.silent


def _wanted(
    *,
    refs=None,
    spaces=None,
    seats=None,
    fed=None,
    contact=None,
    coalesce_s=0.0,
    clock=None,
    media_dir=None,
    apply_grace_s=0.0,
    utcnow=None,
):
    kw = {} if clock is None else {"clock": clock}
    if utcnow is not None:
        kw["utcnow"] = utcnow
    if media_dir is not None:
        kw |= {"media_dir": media_dir, "apply_grace_s": apply_grace_s}
    return SpaceMediaWanted(
        media_refs=refs or _Refs(),
        space_repo=spaces or _Spaces(),
        remote_members=seats or _Seats(),
        federation=fed or _Fed({HOST: V92}),
        host_contact=contact or _Contact(),
        own_instance_id=SELF,
        coalesce_s=coalesce_s,
        **kw,
    )


def _names(sent) -> list[str]:
    return [f["name"] for f in sent[2]["files"]]


# ── Requester ────────────────────────────────────────────────────────────


async def test_a_view_asks_the_host_for_the_file_and_its_item():
    a = _sc("a")
    fed = _Fed({HOST: V92})
    w = _wanted(refs=_Refs({a: [(SPACE, "p1", "t")]}), fed=fed)
    w.schedule(a)
    await w.drain()
    assert len(fed.sent) == 1
    to, event_type, payload, space_id = fed.sent[0]
    assert (to, event_type, space_id) == (
        HOST,
        FederationEventType.SPACE_MEDIA_WANTED,
        SPACE,
    )
    assert payload == {"space_id": SPACE, "files": [{"item": "p1", "name": a}]}


async def test_names_of_one_space_are_coalesced_into_one_request():
    a, b = _sc("a"), _sc("b")
    refs = _Refs({a: [(SPACE, "p1", "t")], b: [(SPACE, "p2", "t")]})
    fed = _Fed({HOST: V92})
    w = _wanted(refs=refs, fed=fed, coalesce_s=0.2)
    w.schedule(a)
    w.schedule(a)  # already waiting: once only
    w.schedule(b)
    await w.drain()
    assert len(fed.sent) == 1
    assert sorted(_names(fed.sent[0])) == sorted([a, b])


async def test_a_burst_of_misses_goes_in_requests_of_at_most_50_names():
    """A gallery grid opening 60 missing pictures at once: every name is
    asked for, 50 per request."""
    names = [_sc_n(i) for i in range(MAX_WANTED_FILES + 10)]
    refs = _Refs({n: [(SPACE, f"p{i}", "t")] for i, n in enumerate(names)})
    fed = _Fed({HOST: V92})
    w = _wanted(refs=refs, fed=fed, coalesce_s=0.05)
    for n in names:
        w.schedule(n)
    await w.drain()
    assert [_names(s) for s in fed.sent] == [
        names[:MAX_WANTED_FILES],
        names[MAX_WANTED_FILES:],
    ]


async def test_names_of_two_spaces_go_to_each_space_in_its_own_request():
    a = _sc("a")
    b = space_content_media_name("sp-2", "b" * 64, "x.webp")
    refs = _Refs({a: [(SPACE, "p1", "t")], b: [("sp-2", "p2", "t")]})
    fed = _Fed({HOST: V92})
    w = _wanted(refs=refs, fed=fed)
    w.schedule(a)
    w.schedule(b)
    await w.drain()
    assert sorted((s[3], tuple(_names(s))) for s in fed.sent) == [
        (SPACE, (a,)),
        ("sp-2", (b,)),
    ]


async def test_names_past_the_pending_bound_are_dropped_without_cooldown(monkeypatch):
    monkeypatch.setattr(mod, "MAX_PENDING_NAMES", 2)
    names = [_sc_n(i) for i in range(3)]
    refs = _Refs({n: [(SPACE, f"p{i}", "t")] for i, n in enumerate(names)})
    fed = _Fed({HOST: V92})
    w = _wanted(refs=refs, fed=fed)
    for n in names:
        w.schedule(n)
    await w.drain()
    assert sorted(n for s in fed.sent for n in _names(s)) == sorted(names[:2])
    # The dropped one is asked on its next view, not 10 minutes later.
    w.schedule(names[2])
    await w.drain()
    assert _names(fed.sent[-1]) == [names[2]]


async def test_the_cooldown_map_stays_bounded(monkeypatch):
    monkeypatch.setattr(mod, "MAX_PENDING_NAMES", 2)
    names = [_sc_n(i) for i in range(3)]
    refs = _Refs({n: [(SPACE, f"p{i}", "t")] for i, n in enumerate(names)})
    w = _wanted(refs=refs)
    for n in names:
        w.schedule(n)
        await w.drain()
    assert len(w._asked) == 2


async def test_a_name_without_a_space_row_is_not_left_on_cooldown():
    """Not queued (no live row yet) → asked again on the next view, not
    10 minutes later."""
    a = _sc("a")
    refs = _Refs()
    fed = _Fed({HOST: V92})
    w = _wanted(refs=refs, fed=fed)
    w.schedule(a)
    await w.drain()
    assert fed.sent == []
    refs.rows[a] = [(SPACE, "p1", "t")]  # the item arrived since
    w.schedule(a)
    await w.drain()
    assert [_names(s) for s in fed.sent] == [[a]]


async def test_a_name_a_gfs_reached_household_skipped_is_not_left_on_cooldown():
    a = _sc("a")
    fed = _Fed({HOST: V92}, direct=False)
    w = _wanted(refs=_Refs({a: [(SPACE, "p1", "t")]}), fed=fed)
    w.schedule(a)
    await w.drain()
    assert fed.sent == []  # GFS-reached: its GFS on-demand path (v_83)
    fed.direct = True  # paired with the host since
    w.schedule(a)
    await w.drain()
    assert len(fed.sent) == 1


@pytest.mark.parametrize("role", [SpaceRole.MEMBER, SpaceRole.SUBSCRIBER])
@pytest.mark.parametrize("direct", [True, False])
async def test_the_ask_is_decided_by_path_never_by_role(role, direct):
    """P10 (coordinator 2026-11-27): a household with a paired / mesh path
    to the host asks it with SPACE_MEDIA_WANTED; one that reaches the space
    only through a GFS fetches there — member or follower alike."""
    a = _sc("a")
    fed = _Fed({HOST: V92}, direct=direct)
    w = _wanted(
        refs=_Refs({a: [(SPACE, "p1", "t")]}), spaces=_Spaces(role=role), fed=fed
    )
    w.schedule(a)
    await w.drain()
    assert len(fed.sent) == (1 if direct else 0)


async def test_a_name_whose_lookup_failed_is_not_left_on_cooldown():
    a = _sc("a")

    class _Flaky(_Refs):
        calls = 0

        async def space_rows_of(self, basename):
            self.calls += 1
            if self.calls == 1:
                raise RuntimeError("db busy")
            return await super().space_rows_of(basename)

    fed = _Fed({HOST: V92})
    w = _wanted(refs=_Flaky({a: [(SPACE, "p1", "t")]}), fed=fed)
    w.schedule(a)
    await w.drain()  # contained
    w.schedule(a)
    await w.drain()
    assert len(fed.sent) == 1


async def test_a_non_space_or_unsafe_name_is_never_looked_up():
    """Only space file names are asked for: a content name (``sc-``) or a
    sender-bound one (``sd-``, asked of its author's household)."""
    refs = _Refs()
    w = _wanted(refs=refs)
    for name in ("a.webp", "sg-abc.webp", "sc-../x", "sd-../x", ""):
        w.schedule(name)
    await w.drain()
    assert refs.asked == []


async def test_a_name_is_asked_again_only_after_its_cooldown():
    a = _sc("a")
    now = [1000.0]
    fed = _Fed({HOST: V92})
    w = _wanted(refs=_Refs({a: [(SPACE, "p1", "t")]}), fed=fed, clock=lambda: now[0])
    w.schedule(a)
    await w.drain()
    w.schedule(a)
    await w.drain()
    assert len(fed.sent) == 1
    now[0] += NAME_COOLDOWN_S
    w.schedule(a)
    await w.drain()
    assert len(fed.sent) == 2


def _helper_case(*, contact=None, fail=(), host_version=V92):
    a = _sc("a")
    helpers = ["h-z", "h-a", SELF, HOST, "h-m"]
    fed = _Fed({**{h: V92 for h in helpers}, HOST: host_version}, fail=set(fail))
    seats = _Seats(helpers)
    w = _wanted(
        refs=_Refs({a: [(SPACE, "p1", "t")]}), seats=seats, fed=fed, contact=contact
    )
    w.schedule(a)
    return w, fed, seats


def _rotated() -> list[str]:
    ordered = ["h-a", "h-m", "h-z"]
    start = helper_offset(SELF, SPACE) % len(ordered)
    return ordered[start:] + ordered[:start]


async def test_a_host_that_answers_is_the_only_one_asked():
    """The host online (however slow): a helper never learns what a member
    views."""
    w, fed, seats = _helper_case()
    await w.drain()
    assert [s[0] for s in fed.sent] == [HOST]
    assert seats.asked == []


async def test_an_unreachable_host_sends_the_names_to_one_helper():
    w, fed, seats = _helper_case(fail={HOST})
    await w.drain()
    assert [s[0] for s in fed.sent] == [HOST, _rotated()[0]]
    # Helpers are admin / moderator seats — the owner is the host.
    assert seats.asked == [HELPER_ROLES]


async def test_a_silent_hosts_batch_goes_to_one_helper_only():
    """The host left its last sync round unanswered: the batch goes to ONE
    helper and not also to the host — never both (a send to an offline
    host's GFS mailbox "succeeds" yet nothing would answer it)."""
    w, fed, _seats = _helper_case(contact=_Contact({SPACE}))
    await w.drain()
    assert [s[0] for s in fed.sent] == [_rotated()[0]]


async def test_a_silent_host_is_asked_when_no_helper_takes_the_batch():
    """No helper reachable: the host still gets it (its mailbox keeps it
    until it is back)."""
    w, fed, _seats = _helper_case(contact=_Contact({SPACE}), fail=set(_rotated()))
    await w.drain()
    assert [s[0] for s in fed.sent] == [*_rotated()[:MAX_HELPERS], HOST]


async def test_a_failed_helper_send_tries_the_next_up_to_the_cap():
    first, second, third = _rotated()
    w, fed, _seats = _helper_case(fail={HOST, first, second, third})
    await w.drain()
    assert [s[0] for s in fed.sent] == [HOST, first, second]
    assert MAX_HELPERS == 2


async def test_an_older_host_that_answers_is_left_to_its_catch_up():
    """A host below v_92 cannot answer; while it is not silent no helper is
    asked (its §25.6 catch-up heals the file). Silent: a helper is."""
    w, fed, _seats = _helper_case(host_version=V92 - 1)
    await w.drain()
    assert fed.sent == []
    w, fed, _seats = _helper_case(host_version=V92 - 1, contact=_Contact({SPACE}))
    await w.drain()
    assert [s[0] for s in fed.sent] == [_rotated()[0]]


async def test_a_helper_below_v92_is_never_asked():
    a = _sc("a")
    fed = _Fed({HOST: V92, "h-a": V92 - 1}, fail={HOST})
    w = _wanted(refs=_Refs({a: [(SPACE, "p1", "t")]}), seats=_Seats(["h-a"]), fed=fed)
    w.schedule(a)
    await w.drain()
    assert [s[0] for s in fed.sent] == [HOST]


async def test_we_never_ask_ourselves_as_the_host():
    a = _sc("a")
    fed = _Fed({SELF: V92})
    w = _wanted(
        refs=_Refs({a: [(SPACE, "p1", "t")]}), spaces=_Spaces(host=SELF), fed=fed
    )
    w.schedule(a)
    await w.drain()
    assert fed.sent == []


async def _delegated_space(db) -> tuple[SqliteSpaceRepo, SqliteSpaceRemoteMemberRepo]:
    """``SPACE`` owned by ``owner-hh``; we were invited by the delegated
    admin household ``admin-hh`` (host-equivalent here, like the scheduler's
    BEGIN target); ``mod-hh`` holds a moderator seat (a trusted helper)."""
    spaces = SqliteSpaceRepo(db)
    seats = SqliteSpaceRemoteMemberRepo(db)
    await db.enqueue(
        "INSERT INTO users(username, user_id, display_name) VALUES('me','u-me','M')"
    )
    await spaces.save(
        Space(
            id=SPACE,
            name="S",
            owner_instance_id="owner-hh",
            owner_username="o",
            identity_public_key="aa" * 32,
            config_sequence=1,
            features=SpaceFeatures(delegated_admin_authority=True),
            space_type=SpaceType.PRIVATE,
            join_mode=JoinMode.INVITE_ONLY,
        )
    )
    await spaces.save_member(
        SpaceMember(space_id=SPACE, user_id="u-me", role="member", joined_at="t")
    )
    for instance_id, role in (
        ("admin-hh", SpaceRole.ADMIN),
        ("mod-hh", SpaceRole.MODERATOR),
    ):
        await seats.add(
            space_id=SPACE,
            instance_id=instance_id,
            user_id=f"u-{instance_id}",
            user_pk=None,
            display_name="A",
            role=role.value,
        )
    await spaces.set_invited_by(SPACE, "admin-hh", 0)
    now_ms = int(datetime.now(UTC).timestamp() * 1000)
    await spaces.set_owner_statement(
        SPACE,
        json.dumps(
            {"authority_pk": "aa" * 32, "authority_key_epoch": 0, "issued_at": now_ms}
        ),
    )
    return spaces, seats


async def test_the_inviting_admin_acting_as_host_is_asked_as_the_host(db):
    """ "The host" is the household acting as host here — the owner, or the
    delegated admin that invited us (the scheduler BEGINs both): an owner
    below v_92 cannot answer, the inviting admin can, so it gets the
    request as the host and no helper learns what we view."""
    spaces, seats = await _delegated_space(db)
    a = _sc("a")
    fed = _Fed({"owner-hh": V92 - 1, "admin-hh": V92, "mod-hh": V92})
    w = SpaceMediaWanted(
        media_refs=_Refs({a: [(SPACE, "p1", "t")]}),
        space_repo=spaces,
        remote_members=seats,
        federation=fed,
        host_contact=_Contact(),
        own_instance_id=SELF,
        coalesce_s=0.0,
    )
    w.schedule(a)
    await w.drain()
    assert [s[0] for s in fed.sent] == ["admin-hh"]


async def test_hosts_are_asked_owner_first_and_never_again_as_helpers(db):
    """Owner first, then the inviting admin; both unreachable → a helper
    that is not one of them."""
    spaces, seats = await _delegated_space(db)
    a = _sc("a")
    fed = _Fed(
        {"owner-hh": V92, "admin-hh": V92, "mod-hh": V92},
        fail={"owner-hh", "admin-hh"},
    )
    w = SpaceMediaWanted(
        media_refs=_Refs({a: [(SPACE, "p1", "t")]}),
        space_repo=spaces,
        remote_members=seats,
        federation=fed,
        host_contact=_Contact(),
        own_instance_id=SELF,
        coalesce_s=0.0,
    )
    w.schedule(a)
    await w.drain()
    assert [s[0] for s in fed.sent] == ["owner-hh", "admin-hh", "mod-hh"]


async def test_stop_ends_a_drain_waiting_for_its_window():
    a = _sc("a")
    fed = _Fed({HOST: V92})
    w = _wanted(refs=_Refs({a: [(SPACE, "p1", "t")]}), fed=fed, coalesce_s=60.0)
    w.schedule(a)
    await asyncio.sleep(0.05)
    await asyncio.wait_for(w.stop(), timeout=2)
    assert fed.sent == []
    w.schedule(_sc("b"))  # after stop: nothing scheduled
    await w.drain()
    assert fed.sent == []


async def test_a_send_error_is_contained():
    a, b = _sc("a"), _sc("b")

    class _Boom(_Fed):
        async def send_with_mesh_fallback(self, **kw):
            raise RuntimeError("down")

    w = _wanted(refs=_Refs({a: [(SPACE, "p1", "t")]}), fed=_Boom({HOST: V92}))
    w.schedule(a)
    await w.drain()  # never raises
    w.schedule(b)
    await w.drain()


# ── Provider stubs ───────────────────────────────────────────────────────


class _ItemFiles:
    def __init__(self, items):
        #: (space, item) → [(basename, owner)]
        self.items = items

    async def live_item_files(self, space_id, item_id):
        return list(self.items.get((space_id, item_id), []))


class _Gate:
    def __init__(self, *, all_files=False, own=(), fills=False):
        self.all = all_files
        self.own = set(own)
        self.fills = fills

    def ship(self, owner, urls):
        if self.all or self.fills or owner in self.own:
            return list(urls)
        return []

    def own_only(self, owner, urls):
        return list(urls) if owner in self.own else []


class _Gates:
    def __init__(self, gate):
        self.gate = gate
        self.asked: list[tuple[str, bool]] = []

    async def for_space(self, space_id, *, fills=False):
        # SPACE_MEDIA_WANTED proved the bytes: it always asks with fills.
        self.asked.append((space_id, fills))
        return self.gate


class _Outbox:
    def __init__(self):
        self.queued: list[dict] = []

    async def enqueue_for_blob(self, **kw):
        self.queued.append(kw)


class _Roster:
    """The roster mirror: household → its seat roles in SPACE."""

    def __init__(self, seats):
        self.seats: dict[str, str] = dict(seats)

    async def list_instances_with_roles(self, space_id, roles):
        if space_id != SPACE:
            return []
        return [iid for iid, role in self.seats.items() if role in roles]


def _provider(tmp_path, items, *, gate=None, roster=None, clock=None, budget=None):
    outbox = _Outbox()
    roster = roster or _Roster({"req": "member"})
    p = SpaceMediaWantedProvider(
        member_gate=SpaceWriterHouseholds(roster, own_instance_id=SELF).may_receive,
        media_refs=_ItemFiles(items),
        file_gates=_Gates(gate or _Gate(all_files=True)),
        hasher=MediaFileHasher(tmp_path),
        media_sync=outbox,
        media_dir=tmp_path,
        budget=budget or DirectUploadBudget(clock=clock or (lambda: 0.0)),
        own_instance_id=SELF,
    )
    return p, outbox


def _event(files, *, space_id=SPACE, sender="req"):
    return FederationEvent(
        msg_id="m",
        event_type=FederationEventType.SPACE_MEDIA_WANTED,
        from_instance=sender,
        to_instance=SELF,
        timestamp="2026-11-10T00:00:00+00:00",
        payload={"space_id": space_id, "files": files},
        space_id=space_id,
    )


async def test_the_provider_ships_a_held_content_named_file(tmp_path):
    a = _sc("a")
    (tmp_path / a).write_bytes(b"x" * 10)
    p, outbox = _provider(tmp_path, {(SPACE, "p1"): [(a, "u1")]})
    assert await p.handle(_event([{"item": "p1", "name": a}])) == 1
    assert outbox.queued == [
        {
            "space_id": SPACE,
            "correlation_id": "p1",
            "target_instance_ids": ["req"],
            "media_urls": [a],
            "push": True,
            "asked": True,
            "wire_names": {a: a},
        }
    ]


async def test_an_unhashed_local_file_matches_by_its_computed_content_name(tmp_path):
    """The host stores its own upload under its original name: it hashes
    it (off-loop, cached) and compares the content name."""
    data = b"host's own picture"
    (tmp_path / "orig.webp").write_bytes(data)
    name = space_content_media_name(
        SPACE, hashlib.sha256(data).hexdigest(), "orig.webp"
    )
    p, outbox = _provider(
        tmp_path, {(SPACE, "p1"): [("other.webp", "u1"), ("orig.webp", "u1")]}
    )
    assert await p.handle(_event([{"item": "p1", "name": name}])) == 1
    assert outbox.queued[0]["media_urls"] == ["orig.webp"]
    assert outbox.queued[0]["wire_names"] == {"orig.webp": name}
    # A different file's content name matches nothing.
    assert await p.handle(_event([{"item": "p1", "name": _sc("f")}])) == 0


async def test_a_non_member_household_gets_nothing(tmp_path):
    a = _sc("a")
    (tmp_path / a).write_bytes(b"x")
    p, outbox = _provider(
        tmp_path, {(SPACE, "p1"): [(a, "u1")]}, roster=_Roster({"other": "member"})
    )
    assert await p.handle(_event([{"item": "p1", "name": a}])) == 0
    assert outbox.queued == []


async def test_a_follower_only_household_is_served_like_a_member(tmp_path):
    """P10: the provider answers any seated household — a follower's too
    (the seat gate); a follower household itself keeps fetching through its
    GFS's v_83 on-demand path (#1317, a transport choice)."""
    a = _sc("a")
    (tmp_path / a).write_bytes(b"x")
    roster = _Roster({"req": "subscriber"})
    p, outbox = _provider(tmp_path, {(SPACE, "p1"): [(a, "u1")]}, roster=roster)
    assert await p.handle(_event([{"item": "p1", "name": a}])) == 1
    assert outbox.queued != []
    for role in ("member", "moderator", "admin", "owner"):
        roster.seats["req"] = role
        p._budget = DirectUploadBudget()
        assert await p.handle(_event([{"item": "p1", "name": a}])) == 1, role


async def test_wrong_space_unshown_deleted_or_missing_entries_are_skipped(tmp_path):
    a, b, c = _sc("a"), _sc("b"), _sc("c")
    for n in (a, b):
        (tmp_path / n).write_bytes(b"x")
    # p1 shows a (and c, which is not stored here); the deleted p2 is not a
    # live item (the repo returns nothing for it); sp-2's item is elsewhere.
    items = {(SPACE, "p1"): [(a, "u1"), (c, "u1")], ("sp-2", "p3"): [(b, "u1")]}
    p, outbox = _provider(tmp_path, items)
    sent = await p.handle(
        _event(
            [
                {"item": "p1", "name": b},  # not shown by p1
                {"item": "p2", "name": a},  # deleted / unknown here
                {"item": "p3", "name": b},  # an item of another space
                {"item": "p1", "name": c},  # shown, but not stored here
                {"item": "p1", "name": a},  # the one good entry
            ]
        )
    )
    assert sent == 1
    assert [q["media_urls"] for q in outbox.queued] == [[a]]


async def test_malformed_entries_are_skipped_and_a_malformed_request_dropped(tmp_path):
    a = _sc("a")
    (tmp_path / a).write_bytes(b"x")
    p, outbox = _provider(tmp_path, {(SPACE, "p1"): [(a, "u1"), ("a.webp", "u1")]})
    sent = await p.handle(
        _event(
            [
                "nope",
                {"item": "p1"},
                {"item": "p1", "name": "a.webp"},  # not a content name
                {"item": "p1", "name": "sc-../../etc"},  # unsafe
                {"item": "x" * 300, "name": a},  # oversized id
                {"item": 7, "name": a},
                {"item": "p1", "name": a},
                {"item": "p1", "name": a},  # repeated: once
            ]
        )
    )
    assert sent == 1
    too_many = [{"item": "p1", "name": a}] * (MAX_WANTED_FILES + 1)
    assert await p.handle(_event(too_many)) == 0
    assert await p.handle(_event([])) == 0
    assert await p.handle(_event("x")) == 0
    assert await p.handle(_event([{"item": "p1", "name": a}], space_id="")) == 0
    assert len(outbox.queued) == 1


async def test_the_file_gate_decides_what_a_plain_member_ships(tmp_path):
    """A plain member household ships only its own people's files; a
    trusted one other people's hashed files too (the v_86 gate)."""
    a, b = _sc("a"), _sc("b")
    for n in (a, b):
        (tmp_path / n).write_bytes(b"x")
    items = {(SPACE, "p1"): [(a, "u-mine")], (SPACE, "p2"): [(b, "u-other")]}
    files = [{"item": "p1", "name": a}, {"item": "p2", "name": b}]
    plain, outbox = _provider(tmp_path, items, gate=_Gate(own={"u-mine"}))
    assert await plain.handle(_event(files)) == 1
    assert [q["media_urls"] for q in outbox.queued] == [[a]]
    trusted, outbox = _provider(tmp_path, items, gate=_Gate(own={"u-mine"}, fills=True))
    assert await trusted.handle(_event(files)) == 2


async def test_a_helper_ships_another_persons_file_it_holds_under_a_legacy_name(
    tmp_path,
):
    """A trusted helper that got the item first as the public GFS copy (no
    hash map) keeps the file under its own ``sg-`` name. The bytes hash to
    the asked-for content name, so it is a hashed file: the helper ships
    it (the receiver checks the bytes against its row's hash anyway)."""
    data = b"someone else's picture"
    legacy = "sg-0123456789abcdef0123456789abcdef01234567.webp"
    (tmp_path / legacy).write_bytes(data)
    name = space_content_media_name(SPACE, hashlib.sha256(data).hexdigest(), legacy)
    items = {(SPACE, "p1"): [(legacy, "u-other")]}
    helper, outbox = _provider(tmp_path, items, gate=_Gate(fills=True))
    assert await helper.handle(_event([{"item": "p1", "name": name}])) == 1
    assert outbox.queued[0]["media_urls"] == [legacy]
    # Sent under the content name: a receiver refuses a reserved ``sg-`` one.
    assert outbox.queued[0]["wire_names"] == {legacy: name}
    plain, outbox = _provider(tmp_path, items, gate=_Gate())
    assert await plain.handle(_event([{"item": "p1", "name": name}])) == 0


async def test_the_budget_bounds_files_per_requester_and_window(
    tmp_path, caplog, monkeypatch
):
    monkeypatch.setattr(file_gate_mod, "BUDGET_MAX_FILES", 50)
    BUDGET_MAX_FILES = 50
    now = [0.0]
    names = [_sc_n(i) for i in range(BUDGET_MAX_FILES + 1)]
    for n in names:
        (tmp_path / n).write_bytes(b"x")
    items = {(SPACE, f"p{i}"): [(n, "u1")] for i, n in enumerate(names)}
    roster = _Roster({"req": "member"})
    p, _outbox = _provider(tmp_path, items, roster=roster, clock=lambda: now[0])
    first = [
        {"item": f"p{i}", "name": n} for i, n in enumerate(names[:MAX_WANTED_FILES])
    ]
    assert await p.handle(_event(first)) == BUDGET_MAX_FILES
    with caplog.at_level(logging.INFO):
        assert await p.handle(_event([{"item": "p50", "name": names[50]}])) == 0
    assert "budget" in caplog.text
    # Another requester has its own budget; after the window, so does this one.
    roster.seats["req-2"] = "member"
    assert await p.handle(_event([{"item": "p50", "name": names[50]}], sender="req-2"))
    now[0] += BUDGET_WINDOW_S
    assert await p.handle(_event([{"item": "p50", "name": names[50]}])) == 1


async def test_an_exhausted_budget_drops_the_request_before_any_lookup(
    tmp_path, monkeypatch
):
    """Over the requester's window: the whole request is dropped before a
    single item query or hash."""
    monkeypatch.setattr(file_gate_mod, "BUDGET_MAX_FILES", 50)
    BUDGET_MAX_FILES = 50
    names = [_sc_n(i) for i in range(BUDGET_MAX_FILES + 1)]
    for n in names:
        (tmp_path / n).write_bytes(b"x")
    items = {(SPACE, f"p{i}"): [(n, "u1")] for i, n in enumerate(names)}
    p, _outbox = _provider(tmp_path, items)
    first = [
        {"item": f"p{i}", "name": n} for i, n in enumerate(names[:MAX_WANTED_FILES])
    ]
    assert await p.handle(_event(first)) == BUDGET_MAX_FILES
    looked: list[tuple[str, str]] = []
    real = p._refs.live_item_files

    async def _counting(space_id, item_id):
        looked.append((space_id, item_id))
        return await real(space_id, item_id)

    p._refs.live_item_files = _counting
    assert await p.handle(_event([{"item": "p50", "name": names[50]}])) == 0
    assert looked == []


async def test_the_byte_budget_skips_a_file_that_would_pass_it(tmp_path):
    a, b = _sc("a"), _sc("b")
    (tmp_path / a).write_bytes(b"x" * 10)
    (tmp_path / b).write_bytes(b"y" * 10)
    items = {(SPACE, "p1"): [(a, "u1")], (SPACE, "p2"): [(b, "u1")]}
    budget = DirectUploadBudget(clock=lambda: 0.0)
    budget.requester_bytes = 15
    p, _outbox = _provider(tmp_path, items, budget=budget)
    files = [{"item": "p1", "name": a}, {"item": "p2", "name": b}]
    assert await p.handle(_event(files)) == 1


def _sparse(path, size: int) -> None:
    """A file of *size* bytes that takes no disk (a sparse file)."""
    with open(path, "wb") as f:
        f.truncate(size)


async def test_a_file_too_big_to_ship_whole_is_declined_uncharged(tmp_path):
    """Fable round 3, I2: a 200 MiB file asked for whole is never read into
    memory — it is declined (the reader asks the next holder or the cache)
    and costs the requester nothing."""
    big, small = _sc("big"), _sc("small")
    _sparse(tmp_path / big, MAX_ASKED_FILE_BYTES + 1)
    (tmp_path / small).write_bytes(b"x" * 10)
    items = {(SPACE, "p1"): [(big, "u1")], (SPACE, "p2"): [(small, "u1")]}
    budget = DirectUploadBudget(clock=lambda: 0.0)
    p, outbox = _provider(tmp_path, items, budget=budget)
    d, fed, _finder = _holder(tmp_path)
    p.attach_pieces(d)
    files = [{"item": "p1", "name": big}, {"item": "p2", "name": small}]
    assert await p.handle(_event(files)) == 1
    await d.drain()
    assert [row["media_urls"] for row in outbox.queued] == [[small]]
    assert fed.declines == [("req", {"space_id": SPACE, "declined_files": [big]})]
    assert budget.take("req", budget.requester_bytes - 10)


@pytest.mark.security
async def test_made_up_file_entries_count_against_the_requesters_files(
    tmp_path, monkeypatch
):
    """Fable round 3, M2: an entry naming no live item (made up, stale) is
    looked up — so it counts as one of the requester's files for the
    window; past BUDGET_MAX_FILES nothing more is looked up."""
    monkeypatch.setattr(file_gate_mod, "BUDGET_MAX_FILES", 60)
    budget = DirectUploadBudget(clock=lambda: 0.0)
    p, outbox = _provider(tmp_path, {}, budget=budget)
    looked: list[str] = []
    real = p._refs.live_item_files

    async def _counting(space_id, item_id):
        looked.append(item_id)
        return await real(space_id, item_id)

    p._refs.live_item_files = _counting
    made_up = [{"item": f"p{i}", "name": _sc(f"n{i}")} for i in range(50)]
    assert await p.handle(_event(made_up)) == 0
    assert await p.handle(_event(made_up)) == 0
    assert len(looked) == 60
    assert budget.exhausted("req")
    assert outbox.queued == []


async def test_entries_past_a_spent_window_are_declined_by_name(tmp_path, monkeypatch):
    """Fable round 4, I3: once the requester's files are spent mid-request,
    the rest are declined (it asks the next holder at once), never left to
    a silent wait and a backoff of an honest holder."""
    monkeypatch.setattr(file_gate_mod, "BUDGET_MAX_FILES", 3)
    budget = DirectUploadBudget(clock=lambda: 0.0)
    p, _outbox = _provider(tmp_path, {}, budget=budget)
    d, fed, _finder = _holder(tmp_path)
    p.attach_pieces(d)
    names = [_sc(f"n{i}") for i in range(5)]
    assert (
        await p.handle(
            _event([{"item": f"p{i}", "name": n} for i, n in enumerate(names)])
        )
        == 0
    )
    await d.drain()
    assert fed.declines == [("req", {"space_id": SPACE, "declined_files": names[3:]})]


async def test_files_a_resume_already_sent_count_against_the_same_budget(tmp_path):
    """ONE direct upload budget across SPACE_MEDIA_WANTED and the resume's
    files: a window the resume spent drops the request."""
    a = _sc("a")
    (tmp_path / a).write_bytes(b"x")
    budget = DirectUploadBudget(clock=lambda: 0.0)
    assert budget.take("req", budget.requester_bytes)
    p, outbox = _provider(tmp_path, {(SPACE, "p1"): [(a, "u1")]}, budget=budget)
    assert await p.handle(_event([{"item": "p1", "name": a}])) == 0
    assert outbox.queued == []


@pytest.mark.parametrize("missing", ["items", "outbox"])
async def test_an_error_while_queueing_is_contained(tmp_path, missing):
    a = _sc("a")
    (tmp_path / a).write_bytes(b"x")
    p, outbox = _provider(tmp_path, {(SPACE, "p1"): [(a, "u1")]})

    async def _boom(*args, **kw):
        raise RuntimeError("down")

    if missing == "items":
        p._refs.live_item_files = _boom
    else:
        outbox.enqueue_for_blob = _boom
    assert await p.handle(_event([{"item": "p1", "name": a}])) == 0


async def test_the_host_that_misses_a_file_asks_the_items_author_household():
    """The host itself lacks a member's picture (its push was lost on a
    stale route): it asks the household of the item's author — which holds
    the file as its own people's — before any helper."""
    a = _sc("a")
    refs = _Refs({a: [(SPACE, "p1", "t")]})
    refs.owners = {"p1": "u-d"}
    fed = _Fed({"hh-d": V92, "h-a": V92})
    seats = _Seats(["h-a"], seats=[("hh-d", "u-d"), ("h-a", "u-a")])
    w = _wanted(refs=refs, spaces=_Spaces(host=SELF), seats=seats, fed=fed)
    w.schedule(a)
    await w.drain()
    assert [s[0] for s in fed.sent] == ["hh-d"]
    assert fed.sent[0][2]["files"] == [{"item": "p1", "name": a}]


async def test_with_the_host_away_and_no_helper_a_member_asks_the_author():
    """v_98 (owner 2026-11-28, A7, as a direct fetch in a GFS space): a
    member whose host is away and that no helper served asks the household
    of the item's author — one we hold no row for is dialled first and gets
    a reply key, so the answer may take a direct link."""
    a = _sc("a")
    refs = _Refs({a: [(SPACE, "p1", "t")]})
    refs.owners = {"p1": "u-d"}
    fed = _Fed({HOST: V92, "hh-d": V92}, fail={HOST}, rowless={"hh-d"})
    seats = _Seats([], seats=[("hh-d", "u-d")])
    w = _wanted(refs=refs, seats=seats, fed=fed)
    w.schedule(a)
    await w.drain()
    assert [s[0] for s in fed.sent] == [HOST, "hh-d"]
    assert fed.dialled == ["hh-d"]
    assert "reply_key" in fed.sent[1][2]


async def test_a_host_that_answers_keeps_the_author_out_of_it():
    a = _sc("a")
    refs = _Refs({a: [(SPACE, "p1", "t")]})
    refs.owners = {"p1": "u-d"}
    fed = _Fed({HOST: V92, "hh-d": V92})
    w = _wanted(refs=refs, seats=_Seats([], seats=[("hh-d", "u-d")]), fed=fed)
    w.schedule(a)
    await w.drain()
    assert [s[0] for s in fed.sent] == [HOST] and fed.dialled == []


async def test_a_sender_bound_name_is_asked_of_the_items_author_household_only():
    """A legacy (unhashed) file shows a sender-bound ``sd-`` name: only the
    household it is bound to — the item's author's, which delivered it —
    can match it, so neither the host nor a helper is asked."""
    sd = space_direct_media_name(SPACE, "hh-d", "orig.webp")
    refs = _Refs({sd: [(SPACE, "p1", "t")]})
    refs.owners = {"p1": "u-d"}
    for spaces in (_Spaces(), _Spaces(host=SELF)):
        fed = _Fed({"hh-d": V92, "h-a": V92, HOST: V92})
        seats = _Seats(["h-a"], seats=[("hh-d", "u-d"), ("h-a", "u-a")])
        w = _wanted(refs=refs, spaces=spaces, seats=seats, fed=fed)
        w.schedule(sd)
        await w.drain()
        assert [s[0] for s in fed.sent] == ["hh-d"]
        assert fed.sent[0][2]["files"] == [{"item": "p1", "name": sd}]


async def test_the_author_ships_a_file_under_its_own_sender_bound_name(tmp_path):
    """The author's household matches ``sd(S, us, basename)`` of its own
    file and sends it under the basename — the requester binds it to us
    again, so it lands under the very name its row shows."""
    (tmp_path / "orig.webp").write_bytes(b"d's picture")
    sd = space_direct_media_name(SPACE, SELF, "orig.webp")
    p, outbox = _provider(
        tmp_path,
        {(SPACE, "p1"): [("orig.webp", "u1")]},
        gate=_Gate(all_files=True, own={"u1"}),  # u1 is one of our people
    )
    assert await p.handle(_event([{"item": "p1", "name": sd}])) == 1
    assert outbox.queued[0]["media_urls"] == ["orig.webp"]
    assert outbox.queued[0].get("wire_names") is None
    # Bound to another household: not ours to deliver.
    other = space_direct_media_name(SPACE, "hh-x", "orig.webp")
    assert await p.handle(_event([{"item": "p1", "name": other}])) == 0


async def test_a_sender_bound_file_leaves_only_for_this_households_own_row(
    tmp_path,
):
    """A trusted household (``fills``) or the roster authority may fill
    other people's CONTENT names; a sender-bound name it delivered for
    someone else (a row it relayed) is not its file to vouch for: an
    ``sd-`` entry ships only when the row's owner is one of our people."""
    (tmp_path / "orig.webp").write_bytes(b"relayed picture")
    sd = space_direct_media_name(SPACE, SELF, "orig.webp")
    for owner, want in (("u-other", 0), ("u-me", 1)):
        p, _outbox = _provider(
            tmp_path,
            {(SPACE, "p1"): [("orig.webp", owner)]},
            gate=_Gate(all_files=True, fills=True, own={"u-me"}),
        )
        assert await p.handle(_event([{"item": "p1", "name": sd}])) == want, owner


# ── Without a view: a row applied without its file ────────────────────────


def _host_missing(tmp_path, names, **kw):
    """We are the host; d's household posted ``p1`` showing *names* while we
    were away — the row is here, the files are not."""
    refs = _Refs()
    refs.recent = {SPACE: [("2026-01-01 10:00:00", "p1", "u-d", list(names))]}
    refs.owners = {"p1": "u-d"}
    fed = _Fed({"hh-d": V92, "h-a": V92})
    seats = _Seats(["h-a"], seats=[("hh-d", "u-d"), ("h-a", "u-a")])
    w = _wanted(
        refs=refs,
        spaces=_Spaces(host=SELF),
        seats=seats,
        fed=fed,
        media_dir=tmp_path,
        **kw,
    )
    return w, fed, refs


async def test_a_row_applied_without_its_file_is_asked_for_without_a_view(tmp_path):
    """The host was down past the mesh's pending window while a member
    posted a picture: the relay took the push and dropped it, nobody was
    told. When the row reaches the host, the host asks the author's
    household for the file — nobody has to open the post first."""
    a = _sc("a")
    w, fed, refs = _host_missing(tmp_path, [a])
    w.applied(SPACE)
    await w.drain()
    assert [s[0] for s in fed.sent] == ["hh-d"]
    assert fed.sent[0][1] is FederationEventType.SPACE_MEDIA_WANTED
    assert fed.sent[0][2] == {"space_id": SPACE, "files": [{"item": "p1", "name": a}]}
    assert refs.asked == []  # the sweep knows the item: no per-name lookup
    assert refs.recent_asked[0][0] == SPACE
    assert refs.recent_asked[0][2] == MAX_WANTED_FILES


async def test_a_member_household_asks_its_host_for_a_row_without_its_file(tmp_path):
    a = _sc("a")
    refs = _Refs()
    refs.recent = {SPACE: [("2026-01-01 10:00:00", "p1", "u-x", [a])]}
    fed = _Fed({HOST: V92})
    w = _wanted(refs=refs, fed=fed, media_dir=tmp_path)
    w.applied(SPACE)
    await w.drain()
    assert [s[0] for s in fed.sent] == [HOST]
    assert _names(fed.sent[0]) == [a]


async def test_a_file_that_is_here_is_not_asked_for(tmp_path):
    a, b = _sc("a"), _sc("b")
    (tmp_path / a).write_bytes(b"here")
    w, fed, _ = _host_missing(tmp_path, [a, b])
    w.applied(SPACE)
    await w.drain()
    assert [_names(s) for s in fed.sent] == [[b]]


async def test_a_file_that_arrives_within_the_grace_is_not_asked_for(tmp_path):
    """A row's push normally follows it: the check waits, so a file still on
    its way is not sent a second time."""
    a = _sc("a")
    w, fed, _ = _host_missing(tmp_path, [a], apply_grace_s=0.2)
    w.applied(SPACE)
    await asyncio.sleep(0.02)
    assert fed.sent == []  # nothing before the grace is over
    (tmp_path / a).write_bytes(b"arrived")
    await w.drain()
    assert fed.sent == []


async def test_events_of_one_space_are_coalesced_into_one_check(tmp_path):
    a = _sc("a")
    w, fed, refs = _host_missing(tmp_path, [a])
    for _ in range(20):
        w.applied(SPACE)
    await w.drain()
    assert len(refs.recent_asked) == 1
    assert len(fed.sent) == 1


async def test_a_file_is_asked_for_once_without_a_view_however_often_its_row_comes(
    tmp_path,
):
    """A sync round re-applies the row every 30 minutes: a file its author
    cannot send is not asked for on every round. A view still asks."""
    a = _sc("a")
    now = [0.0]
    w, fed, refs = _host_missing(tmp_path, [a], clock=lambda: now[0])
    refs.rows = {a: [(SPACE, "p1", "t")]}
    w.applied(SPACE)
    await w.drain()
    now[0] += NAME_COOLDOWN_S + 1
    w.applied(SPACE)
    await w.drain()
    assert len(fed.sent) == 1
    w.schedule(a)
    await w.drain()
    assert len(fed.sent) == 2


async def test_a_check_right_after_a_view_asked_does_not_ask_again(tmp_path):
    a = _sc("a")
    w, fed, refs = _host_missing(tmp_path, [a])
    refs.rows = {a: [(SPACE, "p1", "t")]}
    w.schedule(a)
    await w.drain()
    w.applied(SPACE)
    await w.drain()
    assert len(fed.sent) == 1


async def test_a_check_asks_for_at_most_50_files(tmp_path):
    names = [_sc_n(i) for i in range(MAX_WANTED_FILES + 7)]
    w, fed, _ = _host_missing(tmp_path, names)
    w.applied(SPACE)
    await w.drain()
    # The rest follow with the space's next check, a grace later.
    assert [len(s[2]["files"]) for s in fed.sent] == [MAX_WANTED_FILES, 7]


async def test_a_file_read_from_a_gfs_media_cache_is_not_asked_for(tmp_path):
    a, b = _sc("a"), _sc("b")
    w, fed, _ = _host_missing(tmp_path, [a, b])

    async def _ref(name):
        return object() if name == a else None

    w.attach_gfs_refs(_ref)
    w.applied(SPACE)
    await w.drain()
    assert [_names(s) for s in fed.sent] == [[b]]


async def test_a_gfs_reached_household_checks_nothing(tmp_path):
    """P10: by path — a household reaching the space only through a GFS
    (member or follower) leaves missed files to its GFS on-demand path."""
    refs = _Refs()
    refs.recent = {SPACE: [("2026-01-01 10:00:00", "p1", "u-x", [_sc("a")])]}
    fed = _Fed({HOST: V92}, direct=False)
    w = _wanted(
        refs=refs,
        spaces=_Spaces(role=SpaceRole.SUBSCRIBER),
        fed=fed,
        media_dir=tmp_path,
    )
    w.applied(SPACE)
    await w.drain()
    assert fed.sent == [] and refs.recent_asked == []


async def test_a_name_no_request_can_carry_is_not_asked_for(tmp_path):
    w, fed, _ = _host_missing(tmp_path, ["plain.webp", "../x", ""])
    w.applied(SPACE)
    await w.drain()
    assert fed.sent == []


async def test_a_failed_check_is_contained_and_the_next_event_checks_again(tmp_path):
    a = _sc("a")
    w, fed, refs = _host_missing(tmp_path, [a])
    real = refs.recent_item_files

    async def _boom(space_id, *, cutoff, limit):
        raise RuntimeError("db")

    refs.recent_item_files = _boom
    w.applied(SPACE)
    await w.drain()
    assert fed.sent == []
    refs.recent_item_files = real
    w.applied(SPACE)
    await w.drain()
    assert len(fed.sent) == 1


async def test_without_a_media_dir_or_after_stop_nothing_is_checked(tmp_path):
    w = _wanted()
    w.applied(SPACE)
    await w.drain()
    w2, fed, _ = _host_missing(tmp_path, [_sc("a")], apply_grace_s=60.0)
    w2.applied(SPACE)
    w2.applied("")
    await w2.stop()
    w2.applied(SPACE)
    await w2.drain()
    assert fed.sent == []


async def test_the_host_back_after_ten_minutes_gets_the_picture_without_a_view(
    tmp_path,
):
    """End to end, requester and provider: d posts a picture while the host
    is down for ten minutes — longer than the mesh keeps a chunk. The push
    is gone and nobody is told. The host comes back, a sync brings the row,
    and the host's check asks d's household, whose provider queues the file
    for the host: the host holds it without anyone opening the post."""
    host_dir, d_dir = tmp_path / "host", tmp_path / "d"
    host_dir.mkdir()
    d_dir.mkdir()
    body = b"the picture d posted"
    name = space_content_media_name(SPACE, hashlib.sha256(body).hexdigest(), "p.webp")
    (d_dir / name).write_bytes(body)

    # d's household: the provider, and an outbox that "sends" to the host.
    class _DOutbox:
        async def enqueue_for_blob(
            self, *, target_instance_ids, media_urls, wire_names=None, **kw
        ):
            assert target_instance_ids == [SELF]
            for url in media_urls:
                wire = (wire_names or {}).get(url, url)
                (host_dir / wire).write_bytes((d_dir / url).read_bytes())

    provider = SpaceMediaWantedProvider(
        member_gate=SpaceWriterHouseholds(
            _Roster({SELF: "owner"}), own_instance_id="hh-d"
        ).may_receive,
        media_refs=_ItemFiles({(SPACE, "p1"): [(name, "u-d")]}),
        file_gates=_Gates(_Gate(own={"u-d"})),
        hasher=MediaFileHasher(d_dir),
        media_sync=_DOutbox(),
        media_dir=d_dir,
        budget=DirectUploadBudget(clock=lambda: 0.0),
        own_instance_id="hh-d",
    )

    class _Wire(_Fed):
        async def send_with_mesh_fallback(
            self, *, to_instance_id, event_type, payload, space_id=None
        ):
            result = await super().send_with_mesh_fallback(
                to_instance_id=to_instance_id,
                event_type=event_type,
                payload=payload,
                space_id=space_id,
            )
            if to_instance_id == "hh-d":
                await provider.handle(
                    FederationEvent(
                        msg_id="m",
                        event_type=event_type,
                        from_instance=SELF,
                        to_instance="hh-d",
                        timestamp="2026-11-12T00:00:00+00:00",
                        payload=payload,
                        space_id=space_id,
                    )
                )
            return result

    refs = _Refs()
    refs.recent = {SPACE: [("2026-01-01 10:00:00", "p1", "u-d", [name])]}
    refs.owners = {"p1": "u-d"}
    host = _wanted(
        refs=refs,
        spaces=_Spaces(host=SELF),
        seats=_Seats(seats=[("hh-d", "u-d")]),
        fed=_Wire({"hh-d": V92}),
        media_dir=host_dir,
    )
    assert not (host_dir / name).exists()
    host.applied(SPACE)  # the sync that brought the row
    await host.drain()
    assert (host_dir / name).read_bytes() == body


# ── The check: every author, only accepted requests, only settled rows ────


async def test_a_check_asks_each_author_household_for_its_own_files(tmp_path):
    """The host misses p1 (its author lives on d) and p2 (on e). One request
    to the first author household would get p1 only — d may ship only its
    own people's files — and p2 would never be asked for again. Each
    author household gets one request naming only its own file."""
    a, b = _sc("a"), _sc("b")
    refs = _Refs()
    refs.recent = {
        SPACE: [
            ("2026-01-01 10:00:00", "p1", "u-d", [a]),
            ("2026-01-01 09:00:00", "p2", "u-e", [b]),
        ]
    }
    refs.owners = {"p1": "u-d", "p2": "u-e"}
    fed = _Fed({"hh-d": V92, "hh-e": V92})
    w = _wanted(
        refs=refs,
        spaces=_Spaces(host=SELF),
        seats=_Seats(seats=[("hh-d", "u-d"), ("hh-e", "u-e")]),
        fed=fed,
        media_dir=tmp_path,
    )
    w.applied(SPACE)
    await w.drain()
    assert sorted((s[0], s[2]["files"]) for s in fed.sent) == [
        ("hh-d", [{"item": "p1", "name": a}]),
        ("hh-e", [{"item": "p2", "name": b}]),
    ]


async def test_a_view_too_asks_each_author_household_for_its_own_files():
    a, b = _sc("a"), _sc("b")
    refs = _Refs({a: [(SPACE, "p1", "t")], b: [(SPACE, "p2", "t")]})
    refs.owners = {"p1": "u-d", "p2": "u-e"}
    fed = _Fed({"hh-d": V92, "hh-e": V92})
    seats = _Seats(seats=[("hh-d", "u-d"), ("hh-e", "u-e")])
    w = _wanted(refs=refs, spaces=_Spaces(host=SELF), seats=seats, fed=fed)
    w.schedule(a)
    w.schedule(b)
    await w.drain()
    assert sorted((s[0], _names(s)) for s in fed.sent) == [
        ("hh-d", [a]),
        ("hh-e", [b]),
    ]


async def test_the_files_no_author_took_go_to_a_helper_the_others_do_not(tmp_path):
    a, b = _sc("a"), _sc("b")
    refs = _Refs()
    refs.recent = {
        SPACE: [
            ("2026-01-01 10:00:00", "p1", "u-d", [a]),
            ("2026-01-01 09:00:00", "p2", "u-e", [b]),
        ]
    }
    refs.owners = {"p1": "u-d", "p2": "u-e"}
    fed = _Fed({"hh-d": V92, "hh-e": V92, "h-a": V92}, fail={"hh-e"})
    w = _wanted(
        refs=refs,
        spaces=_Spaces(host=SELF),
        seats=_Seats(["h-a"], seats=[("hh-d", "u-d"), ("hh-e", "u-e")]),
        fed=fed,
        media_dir=tmp_path,
    )
    w.applied(SPACE)
    await w.drain()
    assert [(s[0], _names(s)) for s in fed.sent] == [
        ("hh-d", [a]),
        ("hh-e", [b]),
        ("h-a", [b]),
    ]


class _FailFirst(_Fed):
    """A federation whose first ``failures`` sends find no route."""

    failures = 0

    async def send_with_mesh_fallback(self, **kw):
        if self.failures > 0:
            self.failures -= 1
            self.sent.append(
                (kw["to_instance_id"], kw["event_type"], kw["payload"], None)
            )
            return DeliveryResult(
                instance_id=kw["to_instance_id"], ok=False, error="no_route"
            )
        return await super().send_with_mesh_fallback(**kw)


async def test_a_request_nobody_took_is_made_again_and_then_asked_once(tmp_path):
    """The name counted as asked before anything was sent: an author that
    could not be reached for a moment cost the picture for the life of the
    process. Only an accepted request settles a name; the space is checked
    again for the rest."""
    a = _sc("a")
    w, _, refs = _host_missing(tmp_path, [a])
    fed = _FailFirst({"hh-d": V92})
    fed.failures = 1
    w._federation = fed
    w._seats = _Seats(seats=[("hh-d", "u-d")])
    w.applied(SPACE)
    await w.drain()
    assert [s[0] for s in fed.sent] == ["hh-d", "hh-d"]
    assert len(refs.recent_asked) == 2
    w.applied(SPACE)
    await w.drain()
    assert len(fed.sent) == 2  # accepted: not asked again


async def test_an_author_nobody_reaches_is_asked_three_times_then_left_to_a_view(
    tmp_path,
):
    a = _sc("a")
    w, _, refs = _host_missing(tmp_path, [a])
    fed = _Fed({"hh-d": V92}, fail={"hh-d"})
    w._federation = fed
    w._seats = _Seats(seats=[("hh-d", "u-d")])
    refs.rows = {a: [(SPACE, "p1", "t")]}
    w.applied(SPACE)
    await w.drain()
    assert [s[0] for s in fed.sent] == ["hh-d"] * mod.MAX_CHECK_ATTEMPTS
    w.applied(SPACE)
    await w.drain()
    assert len(fed.sent) == mod.MAX_CHECK_ATTEMPTS
    # Never left on a cooldown by the failed checks: a view asks at once.
    w.schedule(a)
    await w.drain()
    assert len(fed.sent) == mod.MAX_CHECK_ATTEMPTS + 1


async def test_a_row_younger_than_the_grace_waits_for_the_next_check(
    tmp_path, monkeypatch
):
    """The grace ran from the space's FIRST event: a row that arrived
    seconds before the check was asked for while its push was still on its
    way. A row created less than the grace ago is left out, and the space
    is checked again a grace later."""
    monkeypatch.setattr(mod, "_CHECK_STEP_S", 0.01)
    old, young = _sc("a"), _sc("b")
    wall = [datetime(2026, 11, 12, 12, 0, 0, tzinfo=UTC)]
    now = [0.0]
    w, fed, refs = _host_missing(
        tmp_path,
        [],
        apply_grace_s=300.0,
        clock=lambda: now[0],
        utcnow=lambda: wall[0],
    )
    refs.recent = {
        SPACE: [
            ("2026-11-12 11:59:50", "p2", "u-d", [young]),  # 10 s old
            ("2026-11-12 11:00:00", "p1", "u-d", [old]),
        ]
    }
    refs.owners = {"p1": "u-d", "p2": "u-d"}
    w.applied(SPACE)
    now[0] = 300.0
    await asyncio.sleep(0.1)
    assert [_names(s) for s in fed.sent] == [[old]]
    # Its push never came: the next check, a grace later, asks.
    wall[0] = datetime(2026, 11, 12, 12, 5, 0, tzinfo=UTC)
    now[0] = 600.0
    await w.drain()
    assert [_names(s) for s in fed.sent] == [[old], [young]]


async def test_a_young_row_whose_file_arrived_ends_the_checks(tmp_path, monkeypatch):
    monkeypatch.setattr(mod, "_CHECK_STEP_S", 0.01)
    young = _sc("b")
    wall = [datetime(2026, 11, 12, 12, 0, 0, tzinfo=UTC)]
    now = [0.0]
    w, fed, refs = _host_missing(
        tmp_path,
        [],
        apply_grace_s=300.0,
        clock=lambda: now[0],
        utcnow=lambda: wall[0],
    )
    refs.recent = {SPACE: [("2026-11-12 11:59:50", "p2", "u-d", [young])]}
    w.applied(SPACE)
    now[0] = 300.0
    await asyncio.sleep(0.1)
    (tmp_path / young).write_bytes(b"arrived")
    wall[0] = datetime(2026, 11, 12, 12, 5, 0, tzinfo=UTC)
    now[0] = 600.0
    await w.drain()
    assert fed.sent == [] and len(refs.recent_asked) == 2


async def test_a_gfs_space_asks_only_for_a_file_without_a_descriptor(tmp_path):
    """v_97 (owner 2026-11-27): a GFS space's files come through the GFS
    cache (a miss there on demand) — a described file is never asked for,
    on a check or a view. Only a file it holds no descriptor for (an item
    from a v_96 author, which carries none) is asked for."""
    a, b = _sc("a"), _sc("b")
    refs = _Refs()
    refs.recent = {SPACE: [("2026-01-01 10:00:00", "p1", "u-x", [a, b])]}
    refs.rows = {a: [(SPACE, "p1", "2026-01-01 10:00:00")]}
    fed = _Fed({HOST: V92})
    w = _wanted(refs=refs, fed=fed, media_dir=tmp_path, spaces=_Spaces(gfs=True))

    async def _ref(name):
        return object() if name == a else None

    w.attach_gfs_refs(_ref)
    w.applied(SPACE)
    await w.drain()
    assert [_names(s) for s in fed.sent] == [[b]]
    # A view of the described file asks nothing either.
    fed.sent.clear()
    w.schedule(a)
    await w.drain()
    assert fed.sent == []


# ── v_97: a piece of a file over 8 MiB, over a direct link ─────────────


class _LinkFed:
    """The holder's federation: a direct link to the requester (or not)."""

    own_instance_id = SELF

    def __init__(self, *, up=True):
        self.up = up
        self.chunks: list[tuple[str, dict, bytes]] = []
        self.declines: list[tuple[str, dict]] = []
        self.addresses: list[tuple[str, object]] = []
        self.noted: list[tuple] = []
        self.addresses_at_key: list[tuple[str, object]] = []

    def media_chunk_bytes(self, instance_id, *, file_size_bytes):
        return 1 << 20

    async def peer_supports(self, instance_id, *, min_version):
        return True

    async def note_web_address(self, instance_id, url):
        self.addresses.append((instance_id, url))
        return True

    async def note_reply_key(self, requester, field):
        self.noted.append(("reply_key", requester, field))
        self.addresses_at_key = list(self.addresses)
        return True

    async def send_media_direct(
        self,
        *,
        to_instance_id,
        event_type,
        payload,
        raw_chunk,
        space_id=None,
        timeout_s,
        relay_wait_s=None,
    ):
        self.chunks.append((to_instance_id, payload, raw_chunk))
        return "rtc"

    async def send_with_mesh_fallback(
        self, *, to_instance_id, event_type, payload, space_id=None
    ):
        # v_98 — every request and decline is sent the one way a member
        # household is reached (direct with a row, routed without one).
        return await self.send_event(
            to_instance_id=to_instance_id,
            event_type=event_type,
            payload=payload,
            space_id=space_id,
        )

    async def space_member_supports(self, instance_id, *, min_version):
        return await self.peer_supports(instance_id, min_version=min_version)

    async def send_event(self, *, to_instance_id, event_type, payload, space_id=None):
        self.declines.append((to_instance_id, payload))
        return SimpleNamespace(ok=True)


class _Finder:
    def __init__(self, blob=b"x" * 100):
        self.blob = blob
        self.asked: list[str] = []

    async def find_piece_for_member(self, space_id, scope, scope_id, blob_id, hint):
        self.asked.append(blob_id)
        return (self.blob, "proof") if self.blob is not None else None


_PIECE = {"blob": "a" * 64, "scope": "channel", "scope_id": "ch", "hint": {}}


def _holder(tmp_path, *, up=True, blob=b"x" * 100):
    fed = _LinkFed(up=up)
    finder = _Finder(blob)
    d = SpaceMediaDirect(
        federation=fed, spaces=None, seats=None, media_dir=tmp_path / "held"
    )
    d.attach_finder(finder)
    return d, fed, finder


def _piece_event(*, sender="req"):
    return FederationEvent(
        msg_id="m",
        event_type=FederationEventType.SPACE_MEDIA_WANTED,
        from_instance=sender,
        to_instance=SELF,
        timestamp="2026-11-10T00:00:00+00:00",
        payload={"space_id": SPACE, "piece": _PIECE},
        space_id=SPACE,
    )


async def test_a_seated_households_piece_is_found_charged_and_sent(tmp_path):
    """v_97: a ``piece`` request (no ``files``) from a seated household: the
    piece is charged to the same direct upload budget as every file, found
    by the on-demand rules and sent back (link → web address → relay)."""
    budget = DirectUploadBudget(clock=lambda: 0.0)
    p, outbox = _provider(tmp_path, {}, budget=budget)
    d, fed, finder = _holder(tmp_path)
    p.attach_pieces(d)
    assert await p.handle(_piece_event()) == 1
    await d.drain()
    assert finder.asked == ["a" * 64]
    assert b"".join(raw for _to, _p, raw in fed.chunks) == b"x" * 100
    assert outbox.queued == []
    assert budget.take("req", budget.requester_bytes - PIECE_CHARGE_BYTES)
    assert not budget.take("req", 1)


async def test_a_200_mib_files_pieces_all_go_in_one_window(tmp_path):
    """Owner 2026-11-28 (decision A): the 25 pieces of a 200 MiB file fit
    one requester's window at the default rate — minutes, not hours (the
    old 32 MiB / 30 min sent 4 pieces per window)."""
    budget = DirectUploadBudget(clock=lambda: 0.0)
    p, _outbox = _provider(tmp_path, {}, budget=budget)
    d, fed, _finder = _holder(tmp_path, blob=b"x" * (PIECE_BYTES + 32))
    p.attach_pieces(d)
    for _ in range(25):
        assert await p.handle(_piece_event()) == 1
        await d.drain()
    assert sum(len(raw) for _t, _p, raw in fed.chunks) == 25 * (PIECE_BYTES + 32)
    assert fed.declines == []


@pytest.mark.security
async def test_made_up_piece_requests_are_paid_for_and_capped(tmp_path):
    """Fable I2 / decision A: a find that finds nothing is charged too, and
    a requester's misses are capped per window — a seated household naming
    made-up pieces gets a bounded number of finds."""
    budget = DirectUploadBudget(clock=lambda: 0.0)
    p, _outbox = _provider(tmp_path, {}, budget=budget)
    d, fed, finder = _holder(tmp_path, blob=None)
    p.attach_pieces(d)
    for _ in range(MAX_PIECE_MISSES + 10):
        await p.handle(_piece_event())
        await d.drain()
    assert len(finder.asked) == MAX_PIECE_MISSES
    assert fed.chunks == []
    assert budget.take(
        "req", budget.requester_bytes - MAX_PIECE_MISSES * PIECE_CHARGE_BYTES
    )
    assert not budget.take("req", 1)


@pytest.mark.security
async def test_a_piece_for_a_household_without_a_seat_is_never_looked_for(
    tmp_path,
):
    p, _outbox = _provider(tmp_path, {})
    d, fed, finder = _holder(tmp_path)
    p.attach_pieces(d)
    assert await p.handle(_piece_event(sender="stranger")) == 0
    await d.drain()
    assert finder.asked == [] and fed.chunks == [] and fed.declines == []


async def test_a_piece_is_served_without_a_direct_link(tmp_path):
    """Owner 2026-11-28 (decision B, replaces M4): no direct link is no
    reason to refuse — the chunks take the web address or the relay."""
    p, _outbox = _provider(tmp_path, {})
    d, fed, finder = _holder(tmp_path, up=False)
    p.attach_pieces(d)
    assert await p.handle(_piece_event()) == 1
    await d.drain()
    assert finder.asked == ["a" * 64] and fed.chunks


async def test_a_piece_over_the_budget_is_declined_unlooked(tmp_path):
    budget = DirectUploadBudget(clock=lambda: 0.0)
    assert budget.take("req", budget.requester_bytes - 10)
    p, _outbox = _provider(tmp_path, {}, budget=budget)
    d, fed, finder = _holder(tmp_path)
    p.attach_pieces(d)
    assert await p.handle(_piece_event()) == 0
    await d.drain()
    assert finder.asked == [] and fed.chunks == []
    assert [pl["piece"].get("declined") for _to, pl in fed.declines] == [True]


async def test_files_over_the_budget_are_declined_by_name(tmp_path):
    """Decision A: a v_97 requester is told at once which asked-for files
    are not coming now, so it asks the next holder instead of waiting."""
    a, b = _sc("a"), _sc("b")
    (tmp_path / a).write_bytes(b"x" * 10)
    (tmp_path / b).write_bytes(b"y" * 10)
    items = {(SPACE, "p1"): [(a, "u1")], (SPACE, "p2"): [(b, "u1")]}
    budget = DirectUploadBudget(clock=lambda: 0.0)
    budget.requester_bytes = 15
    p, _outbox = _provider(tmp_path, items, budget=budget)
    d, fed, _finder = _holder(tmp_path)
    p.attach_pieces(d)
    files = [{"item": "p1", "name": a}, {"item": "p2", "name": b}]
    assert await p.handle(_event(files)) == 1
    await d.drain()
    assert fed.declines == [("req", {"space_id": SPACE, "declined_files": [b]})]


async def test_a_spent_window_declines_every_asked_name(tmp_path):
    a = _sc("a")
    budget = DirectUploadBudget(clock=lambda: 0.0)
    assert budget.take("req", budget.requester_bytes)
    p, _outbox = _provider(tmp_path, {(SPACE, "p1"): [(a, "u1")]}, budget=budget)
    d, fed, _finder = _holder(tmp_path)
    p.attach_pieces(d)
    assert await p.handle(_event([{"item": "p1", "name": a}])) == 0
    await d.drain()
    assert fed.declines == [("req", {"space_id": SPACE, "declined_files": [a]})]


@pytest.mark.security
async def test_a_requesters_web_address_is_noted_only_once_its_seat_is_proven(
    tmp_path,
):
    """Decision C: the address rides the sealed request and is handed on
    (for the federation service's seat-only, guarded store) only after the
    seat gate — a household with nobody seated never gets it kept."""
    p, _outbox = _provider(tmp_path, {})
    d, fed, _finder = _holder(tmp_path)
    p.attach_pieces(d)
    url = "https://req.example.org/federation/inbox/x"
    event = _event([{"item": "p1", "name": _sc("a")}])
    event = replace(event, payload={**event.payload, "web_address": url})
    await p.handle(event)
    stranger = replace(event, from_instance="stranger")
    await p.handle(stranger)
    assert fed.addresses == [("req", url)]


@pytest.mark.security
async def test_a_requesters_reply_key_is_noted_after_the_seat_gate_before_its_address(
    tmp_path,
):
    """v_98 — the reply key of a household we hold no row for rides the
    sealed request; it is handed on only after the seat gate, and before
    the address (one is kept for such a household only beside its key)."""
    p, _outbox = _provider(tmp_path, {})
    d, fed, _finder = _holder(tmp_path)
    p.attach_pieces(d)
    key = {"suite": "x25519-hkdf-sha256-v1", "pk": "k", "inbox": "a" * 32}
    url = "https://req.example.org/federation/inbox/" + "a" * 32
    event = _event([{"item": "p1", "name": _sc("a")}])
    event = replace(
        event, payload={**event.payload, "reply_key": key, "web_address": url}
    )
    await p.handle(event)
    await p.handle(replace(event, from_instance="stranger"))
    assert [n for n in fed.noted if n[0] == "reply_key"] == [("reply_key", "req", key)]
    assert fed.addresses_at_key == []
    assert fed.addresses == [("req", url)]


async def test_the_requester_announces_its_web_address_to_a_seat(tmp_path):
    """Decision C: a request carries our web address when the federation
    service has one for that household (a seat, https, public)."""
    a = _sc("a")
    fed = _Fed({HOST: V92})
    fed.address = "https://me.example.org/federation/inbox/x"
    w = _wanted(refs=_Refs({a: [(SPACE, "p1", "t")]}), fed=fed)
    w.schedule(a)
    await w.drain()
    assert fed.sent and fed.sent[0][2]["web_address"] == fed.address


async def test_a_piece_without_a_server_answers_nothing(tmp_path):
    p, _outbox = _provider(tmp_path, {})
    assert await p.handle(_piece_event()) == 0  # no piece server attached
