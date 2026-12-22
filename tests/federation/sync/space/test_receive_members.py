"""``receive_members``: roster, member pictures and bans by §25.6 sync.

The member-picture tests use real SQLite repos: the bugs pinned there live
in the interplay between the ``members`` resource's roster upsert,
``space_members.picture_hash`` and the ``member_pictures`` blob table.
"""

from __future__ import annotations

import base64
import io
import json
from dataclasses import asdict
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from PIL import Image

from socialhome.db.database import AsyncDatabase
from socialhome.domain.events import RemoteSpaceMemberBanned, SpaceMemberProfileUpdated
from socialhome.domain.federation_capabilities import FederationCapability
from socialhome.domain.picture_hash import compute_picture_hash
from socialhome.domain.space import (
    JoinMode,
    Space,
    SpaceFeatures,
    SpaceMember,
    SpaceRole,
    SpaceType,
)
from socialhome.federation.space_authorship import SpaceAuthorship
from socialhome.federation.sync.space.receiver import SpaceSyncReceiver
from socialhome.federation.sync.space.stream_health import HeldBack
from socialhome.infrastructure.event_bus import EventBus
from socialhome.infrastructure.ws_manager import WebSocketManager
from socialhome.media.profile_picture import PROFILE_PICTURE_MAX_DIMENSION
from socialhome.repositories.profile_picture_repo import SqliteProfilePictureRepo
from socialhome.repositories.space_remote_member_repo import SqliteSpaceRemoteMemberRepo
from socialhome.repositories.space_repo import SqliteSpaceRepo
from socialhome.repositories.user_repo import SqliteUserRepo
from socialhome.services.realtime_service import RealtimeService
from socialhome.services.space_member_profile_federation_outbound import (
    SpaceMemberProfileFederationOutbound,
)
from tests.federation.sync.space.receiver_fakes import _send, _send_sentinel


async def test_bans(setup):
    r, c, kp = setup
    await _send(
        r,
        kp,
        "bans",
        [
            {"user_id": "u-x", "banned_by": "admin-a", "reason": "spam"},
        ],
    )
    assert c.bans == [("sp-1", "u-x", "admin-a", "spam")]


async def test_the_owners_synced_ban_takes_over_the_banner(setup):
    """Final review I2: the host's catch-up stream marks the OWNER's own
    bans (banner = the owner person) so they take over an earlier admin's;
    an admin's ban in the same stream keeps the first banner."""
    r, c, kp = setup
    await _send(
        r,
        kp,
        "bans",
        [
            {"user_id": "u-x", "banned_by": "u-owner"},
            {"user_id": "u-y", "banned_by": "admin-a"},
            {"instance_id": "peer-bad", "banned_by": "u-owner"},
        ],
    )
    assert c.owner_bans == [True, False, True]


async def test_a_synced_ban_of_a_seated_member_is_published(setup, bus):
    """Like the live ban: the seat's dependents (space chat, GFS seats)
    hear of it. A ban of someone not seated here publishes nothing."""
    r, _c, kp = setup
    got: list = []

    async def _rec(event):
        got.append((event.space_id, event.user_id, event.banned_by))

    bus.subscribe(RemoteSpaceMemberBanned, _rec)
    await _send(
        r,
        kp,
        "bans",
        [
            {"user_id": "u-seated", "banned_by": "admin-a"},
            {"user_id": "u-x", "banned_by": "admin-a"},
        ],
    )
    assert got == [("sp-1", "u-seated", "admin-a")]


async def test_member_without_user_id_records_nothing(setup):
    """SpaceMember requires user_id; a record without one still
    constructs with user_id='' — not crashing is enough here."""
    r, c, kp = setup
    await _send(
        r,
        kp,
        "members",
        [
            {"role": "member", "joined_at": "2026-04-18T00:00:00+00:00"},
        ],
    )
    # member row is saved with empty user_id — receiver doesn't filter,
    # the DB FK would catch it in production. Here we just confirm the
    # branch ran without raising.
    assert len(c.members) == 1


async def test_household_bans(setup):
    """P7b — the catch-up ``bans`` stream also carries household bans: a
    record naming an ``instance_id`` and no ``user_id``."""
    r, c, kp = setup
    await _send(
        r,
        kp,
        "bans",
        [
            {
                "space_id": "sp-1",
                "instance_id": "peer-bad",
                "reason": "spam",
                "banned_by": "u-owner",
            }
        ],
    )
    assert c.household_bans == [("sp-1", "peer-bad", "spam")]
    assert c.household_banners == ["u-owner"]
    assert c.bans == []


async def test_a_household_ban_naming_the_owner_household_is_dropped(setup):
    """Nobody bans the owner household (here ``peer-a`` owns ``sp-1``)."""
    r, c, kp = setup
    await _send(r, kp, "bans", [{"space_id": "sp-1", "instance_id": "peer-a"}])
    assert c.household_bans == []


async def test_ban_missing_user_id_drops(setup):
    r, c, kp = setup
    await _send(r, kp, "bans", [{"banned_by": "admin"}])
    assert c.bans == []


HOST = "host-household"


SPACE_ID = "sp-sync-pic"


MEMBER = "u-remote"


MEMBER_HOME = "member-household"


LOCAL = "u-local"


def _png(width: int = 500, height: int = 500, color: str = "red") -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (width, height), color=color).save(buf, format="PNG")
    return buf.getvalue()


@pytest.fixture
async def stack(tmp_dir):
    db = AsyncDatabase(tmp_dir / "syncpic.db", batch_timeout_ms=10)
    await db.startup()
    spaces = SqliteSpaceRepo(db)
    pictures = SqliteProfilePictureRepo(db)
    await db.enqueue(
        "INSERT INTO users(username, user_id, display_name) VALUES(?,?,?)",
        ("local", LOCAL, "Local"),
    )
    await spaces.save(
        Space(
            id=SPACE_ID,
            name="Shared",
            owner_instance_id=HOST,
            owner_username="anna",
            identity_public_key="00" * 32,
            config_sequence=0,
            features=SpaceFeatures(),
            space_type=SpaceType.PRIVATE,
            join_mode=JoinMode.INVITE_ONLY,
        )
    )
    for uid in (MEMBER, LOCAL):
        await spaces.save_member(
            SpaceMember(
                space_id=SPACE_ID,
                user_id=uid,
                role=SpaceRole.MEMBER.value,
                joined_at="2026-01-01T00:00:00+00:00",
            )
        )
    remote_members = SqliteSpaceRemoteMemberRepo(db)
    # MEMBER's own household (MEMBER_HOME) holds their seat; the host
    # household holds none for them.
    await remote_members.add(
        space_id=SPACE_ID,
        instance_id=MEMBER_HOME,
        user_id=MEMBER,
        user_pk=None,
        display_name=None,
    )
    authorship = SpaceAuthorship(
        space_repo=spaces,
        remote_member_repo=remote_members,
        user_repo=SqliteUserRepo(db),
    )
    # Every provider is at the current protocol version unless a test says
    # not (``FederationService.space_member_version`` in production).
    peer_version = AsyncMock(
        return_value=FederationCapability.MIN_FOR_MEMBER_PICTURE_RESET_SYNC
    )
    bus = EventBus()
    receiver = SpaceSyncReceiver(
        bus=bus,
        encoder=MagicMock(),
        crypto=MagicMock(),
        federation_repo=AsyncMock(),
        space_repo=spaces,
        space_post_repo=AsyncMock(),
        space_task_repo=AsyncMock(),
        page_repo=AsyncMock(),
        sticky_repo=AsyncMock(),
        space_calendar_repo=AsyncMock(),
        gallery_repo=AsyncMock(),
        profile_picture_repo=pictures,
        authorship=authorship,
        peer_version=peer_version,
    )
    yield SimpleNamespace(
        bus=bus,
        db=db,
        spaces=spaces,
        pictures=pictures,
        receiver=receiver,
        remote_members=remote_members,
        peer_version=peer_version,
    )
    await db.shutdown()


async def _persist(stack, resource: str, records: list[dict]) -> None:
    await stack.receiver._persist(
        resource, SPACE_ID, records, provider=HOST, held_back=HeldBack()
    )


def _picture_record(raw: bytes, user_id: str = MEMBER) -> dict:
    return {
        "space_id": SPACE_ID,
        "user_id": user_id,
        "picture_hash": "ffffffffffffffff",
        "picture_webp_base64": base64.b64encode(raw).decode("ascii"),
    }


async def test_members_catch_up_keeps_an_existing_per_space_picture(stack):
    await stack.spaces.set_member_profile(
        SPACE_ID, MEMBER, space_display_name="Remy", picture_hash="0123456789abcdef"
    )
    # The provider's record exactly as ``MembersExporter`` ships it.
    record = asdict(
        SpaceMember(
            space_id=SPACE_ID,
            user_id=MEMBER,
            role=SpaceRole.ADMIN.value,
            joined_at="2026-01-01T00:00:00+00:00",
            space_display_name="Remy R.",
            picture_hash="fedcba9876543210",
        )
    )
    await _persist(stack, "members", [record])
    member = await stack.spaces.get_member(SPACE_ID, MEMBER)
    assert member is not None
    assert member.role == SpaceRole.ADMIN.value
    # The record carries the display name: it converges.
    assert member.space_display_name == "Remy R."
    # The picture hash is ours (the provider's is untrusted): untouched.
    assert member.picture_hash == "0123456789abcdef"


async def test_members_catch_up_seats_a_new_member_without_a_picture(stack):
    record = {
        "user_id": "u-new",
        "role": "member",
        "joined_at": "2026-01-01T00:00:00+00:00",
        "picture_hash": "ab&sig=evil",
    }
    await _persist(stack, "members", [record])
    member = await stack.spaces.get_member(SPACE_ID, "u-new")
    assert member is not None
    assert member.picture_hash is None


async def test_member_picture_is_reencoded_and_its_hash_is_ours(stack):
    raw = _png()
    await _persist(stack, "member_pictures", [_picture_record(raw)])
    got = await stack.pictures.get_member_picture(SPACE_ID, MEMBER)
    assert got is not None
    stored, stored_hash = got
    assert stored != raw
    img = Image.open(io.BytesIO(stored))
    assert img.format == "WEBP"
    assert img.size == (PROFILE_PICTURE_MAX_DIMENSION, PROFILE_PICTURE_MAX_DIMENSION)
    assert stored_hash == compute_picture_hash(stored)
    # ``space_members`` points at the blob we hold, so the picture renders
    # for a fresh joiner too.
    member = await stack.spaces.get_member(SPACE_ID, MEMBER)
    assert member is not None
    assert member.picture_hash == stored_hash


async def test_members_then_member_pictures_catch_up_round_trip(stack):
    """The whole catch-up in exporter order keeps a working avatar."""
    await stack.spaces.set_member_profile(
        SPACE_ID, MEMBER, picture_hash="0123456789abcdef"
    )
    await _persist(
        stack,
        "members",
        [{"user_id": MEMBER, "role": "member", "joined_at": "2026-01-01"}],
    )
    await _persist(stack, "member_pictures", [_picture_record(_png(color="blue"))])
    member = await stack.spaces.get_member(SPACE_ID, MEMBER)
    got = await stack.pictures.get_member_picture(SPACE_ID, MEMBER)
    assert member is not None and got is not None
    assert member.picture_hash == got[1]


async def test_member_picture_of_our_own_person_is_never_taken(stack):
    """Our people's per-space pictures are authored here — a provider's
    (re-encoded) copy never replaces them."""
    await stack.spaces.set_member_profile(
        SPACE_ID, LOCAL, picture_hash="0123456789abcdef"
    )
    await _persist(stack, "member_pictures", [_picture_record(_png(), LOCAL)])
    assert await stack.pictures.get_member_picture(SPACE_ID, LOCAL) is None
    member = await stack.spaces.get_member(SPACE_ID, LOCAL)
    assert member is not None
    assert member.picture_hash == "0123456789abcdef"


async def test_a_truncated_picture_is_dropped_and_the_rest_of_the_chunk_lands(
    stack, caplog
):
    """A corrupt record (here: a truncated PNG — Pillow opens the header,
    the decode fails later with ``OSError``) is dropped with a WARNING; the
    next record in the same chunk is still stored and the stream stays
    clean — so the catch-up does not fail on it forever."""
    other = "u-other"
    await stack.spaces.save_member(
        SpaceMember(
            space_id=SPACE_ID,
            user_id=other,
            role=SpaceRole.MEMBER.value,
            joined_at="2026-01-01T00:00:00+00:00",
        )
    )
    truncated = _png()[:200]
    clean = await stack.receiver._dispatch(
        "member_pictures",
        SPACE_ID,
        [_picture_record(truncated), _picture_record(_png(color="blue"), other)],
        provider=HOST,
    )
    assert clean is True
    assert await stack.pictures.get_member_picture(SPACE_ID, MEMBER) is None
    assert await stack.pictures.get_member_picture(SPACE_ID, other) is not None
    warnings = [r for r in caplog.records if r.levelname == "WARNING"]
    assert any(MEMBER in r.getMessage() for r in warnings)
    b64 = _picture_record(truncated)["picture_webp_base64"]
    for r in caplog.records:
        assert b64[:40] not in r.getMessage()


async def _stale_picture(stack, user_id: str = MEMBER) -> str:
    """Seat ``user_id`` with a per-space picture we hold (hash + blob), as
    a live ``SPACE_MEMBER_PROFILE_UPDATED`` left it before we went offline."""
    webp = b"RIFF-stale-webp"
    hash_ = compute_picture_hash(webp)
    await stack.pictures.set_member_picture(
        SPACE_ID, user_id, bytes_webp=webp, hash=hash_, width=1, height=1
    )
    await stack.spaces.set_member_profile(
        SPACE_ID, user_id, space_display_name="Remy", picture_hash=hash_
    )
    return hash_


def _members_record(user_id: str = MEMBER, **extra) -> dict:
    record = asdict(
        SpaceMember(
            space_id=SPACE_ID,
            user_id=user_id,
            role=SpaceRole.MEMBER.value,
            joined_at="2026-01-01T00:00:00+00:00",
            space_display_name="Remy",
        )
    )
    record.update(extra)
    return record


async def _members_from(stack, provider: str, records: list[dict]) -> None:
    """A ``members`` chunk through admission and persistence, as streamed."""
    await stack.receiver._apply("members", SPACE_ID, records, provider=provider)


async def _still_stale(stack, hash_: str, user_id: str = MEMBER) -> None:
    member = await stack.spaces.get_member(SPACE_ID, user_id)
    assert member is not None
    assert member.picture_hash == hash_
    assert await stack.pictures.get_member_picture(SPACE_ID, user_id) is not None


async def _cleared(stack, user_id: str = MEMBER) -> None:
    member = await stack.spaces.get_member(SPACE_ID, user_id)
    assert member is not None
    assert member.picture_hash is None
    # The display name is not part of the reset.
    assert member.space_display_name == "Remy"
    assert await stack.pictures.get_member_picture(SPACE_ID, user_id) is None


async def test_the_members_own_household_resets_a_stale_picture(stack):
    """The member reset their per-space picture while we were offline: a
    ``members`` record from their own household says ``picture_hash: null``
    (and ``member_pictures`` ships nothing for them) — our copy goes."""
    await _stale_picture(stack)
    await _members_from(stack, MEMBER_HOME, [_members_record(picture_hash=None)])
    await _cleared(stack)
    stack.peer_version.assert_awaited_with(MEMBER_HOME)


async def test_a_member_households_roster_is_still_refused(stack):
    """The member's own household is not the roster authority: its
    ``members`` chunk seats nobody and changes no role — only the picture
    reset of a member it holds the seat of is taken from it."""
    await _stale_picture(stack)
    await _members_from(
        stack,
        MEMBER_HOME,
        [
            _members_record(picture_hash=None, role=SpaceRole.ADMIN.value),
            _members_record("u-stranger", picture_hash=None),
        ],
    )
    await _cleared(stack)
    member = await stack.spaces.get_member(SPACE_ID, MEMBER)
    assert member is not None and member.role == SpaceRole.MEMBER.value
    assert await stack.spaces.get_member(SPACE_ID, "u-stranger") is None


async def test_another_co_member_household_does_not_reset_the_member(stack):
    """Household K is a co-member (it seats its own person) but not the
    member's home: its ``null`` for household L's member is no reset."""
    hash_ = await _stale_picture(stack)
    await stack.remote_members.add(
        space_id=SPACE_ID,
        instance_id="k-household",
        user_id="u-k",
        user_pk=None,
        display_name=None,
    )
    await _members_from(stack, "k-household", [_members_record(picture_hash=None)])
    await _still_stale(stack, hash_)


async def test_a_provider_with_no_seat_at_all_does_not_reset(stack):
    hash_ = await _stale_picture(stack)
    await _members_from(stack, "stranger", [_members_record(picture_hash=None)])
    await _still_stale(stack, hash_)


async def test_the_owner_does_not_reset_another_households_member(stack):
    """The owner's knowledge of another household's member picture is
    second-hand (a missed fan-out leaves it NULL) — like the live
    ``SPACE_MEMBER_PROFILE_UPDATED`` rule, only the member's own household
    resets it."""
    hash_ = await _stale_picture(stack)
    await _members_from(stack, HOST, [_members_record(picture_hash=None)])
    await _still_stale(stack, hash_)


async def test_the_owner_resets_its_own_household_member(stack):
    """The owner household's own people are seated on it in our mirror:
    the owner speaks for them."""
    await stack.remote_members.add(
        space_id=SPACE_ID,
        instance_id=HOST,
        user_id="u-host-kid",
        user_pk=None,
        display_name=None,
    )
    await stack.spaces.save_member(
        SpaceMember(
            space_id=SPACE_ID,
            user_id="u-host-kid",
            role=SpaceRole.MEMBER.value,
            joined_at="2026-01-01T00:00:00+00:00",
        )
    )
    await _stale_picture(stack, "u-host-kid")
    await _members_from(stack, HOST, [_members_record("u-host-kid", picture_hash=None)])
    await _cleared(stack, "u-host-kid")


async def test_reset_from_a_provider_below_the_capability_is_not_trusted(stack):
    """Before v_58 a provider's roster upsert could wipe a seat's hash
    (#910), so its ``null`` may be damage, not a reset: keep ours (degraded
    fallback — a live event still converges it)."""
    hash_ = await _stale_picture(stack)
    stack.peer_version.return_value = (
        FederationCapability.MIN_FOR_MEMBER_PICTURE_RESET_SYNC - 1
    )
    await _members_from(stack, MEMBER_HOME, [_members_record(picture_hash=None)])
    await _still_stale(stack, hash_)


async def test_reset_without_a_version_source_is_not_trusted(stack):
    hash_ = await _stale_picture(stack)
    stack.receiver._peer_version = None
    await _members_from(stack, MEMBER_HOME, [_members_record(picture_hash=None)])
    await _still_stale(stack, hash_)


async def test_reset_without_an_authorship_binder_is_not_trusted(stack):
    hash_ = await _stale_picture(stack)
    stack.receiver._authorship = None
    await _members_from(stack, MEMBER_HOME, [_members_record(picture_hash=None)])
    await _still_stale(stack, hash_)


async def test_reset_never_touches_our_own_people(stack):
    hash_ = await _stale_picture(stack, LOCAL)
    await stack.remote_members.add(
        space_id=SPACE_ID,
        instance_id=MEMBER_HOME,
        user_id=LOCAL,
        user_pk=None,
        display_name=None,
    )
    await _members_from(stack, MEMBER_HOME, [_members_record(LOCAL, picture_hash=None)])
    await _still_stale(stack, hash_, LOCAL)


async def test_members_record_without_a_picture_key_changes_nothing(stack):
    """A provider shape with no ``picture_hash`` key (older, or a seat the
    provider holds bytes for but no hash) says nothing about the picture."""
    hash_ = await _stale_picture(stack)
    record = _members_record()
    del record["picture_hash"]
    await _members_from(stack, MEMBER_HOME, [record])
    await _still_stale(stack, hash_)


async def test_a_non_null_provider_hash_is_never_taken(stack):
    """A provider's hash is untrusted: non-null is a no-op here (the
    ``member_pictures`` resource ships and re-hashes the bytes)."""
    hash_ = await _stale_picture(stack)
    await _members_from(
        stack, MEMBER_HOME, [_members_record(picture_hash="fedcba9876543210")]
    )
    await _still_stale(stack, hash_)


async def test_a_changed_picture_still_lands_through_member_pictures(stack):
    """The picture changed (not cleared) while we were offline: ``members``
    carries the provider's non-null hash (no-op), then ``member_pictures``
    in the same session replaces the blob and points the seat at it."""
    stale = await _stale_picture(stack)
    await _members_from(
        stack, MEMBER_HOME, [_members_record(picture_hash="fedcba9876543210")]
    )
    await _persist(stack, "member_pictures", [_picture_record(_png(color="blue"))])
    member = await stack.spaces.get_member(SPACE_ID, MEMBER)
    got = await stack.pictures.get_member_picture(SPACE_ID, MEMBER)
    assert member is not None and got is not None
    assert member.picture_hash == got[1] != stale


async def test_reset_of_a_member_without_a_picture_is_a_no_op(stack):
    await _members_from(stack, MEMBER_HOME, [_members_record(picture_hash=None)])
    member = await stack.spaces.get_member(SPACE_ID, MEMBER)
    assert member is not None and member.picture_hash is None
    assert await stack.pictures.get_member_picture(SPACE_ID, MEMBER) is None


class _Socket:
    closed = False

    def __init__(self) -> None:
        self.sent: list[dict] = []

    async def send_text(self, msg: str) -> None:
        self.sent.append(json.loads(msg))


class _Federation:
    _own_instance_id = "this-household"

    def __init__(self) -> None:
        self.sent: list[dict] = []

    async def send_event(self, **kwargs) -> None:
        self.sent.append(kwargs)


async def _listen(stack) -> SimpleNamespace:
    """The production subscribers on the receiver's bus: the realtime frame
    to local space members, and the per-space profile federation outbound
    (which must stay silent — a catch-up is never re-broadcast)."""
    events: list[SpaceMemberProfileUpdated] = []

    async def _capture(event: SpaceMemberProfileUpdated) -> None:
        events.append(event)

    stack.bus.subscribe(SpaceMemberProfileUpdated, _capture)
    ws = WebSocketManager()
    socket = _Socket()
    await ws.register(LOCAL, socket)  # type: ignore[arg-type]
    RealtimeService(
        stack.bus, ws, user_repo=SqliteUserRepo(stack.db), space_repo=stack.spaces
    ).wire()
    federation = _Federation()
    SpaceMemberProfileFederationOutbound(
        bus=stack.bus,
        federation_service=federation,  # type: ignore[arg-type]
        space_repo=stack.spaces,
    ).wire()
    return SimpleNamespace(events=events, socket=socket, federation=federation)


def _frames(heard) -> list[dict]:
    return [f for f in heard.socket.sent if f["type"] == "space.member.profile_updated"]


async def test_a_caught_up_picture_is_told_to_local_clients_without_an_echo(stack):
    await stack.spaces.set_member_profile(SPACE_ID, MEMBER, space_display_name="Remy")
    heard = await _listen(stack)
    await _persist(stack, "member_pictures", [_picture_record(_png())])
    member = await stack.spaces.get_member(SPACE_ID, MEMBER)
    assert member is not None and member.picture_hash is not None
    assert len(heard.events) == 1
    event = heard.events[0]
    assert event.user_id == MEMBER
    assert event.picture_hash == member.picture_hash
    # The display name rides along unchanged (the frame overwrites it).
    assert event.space_display_name == "Remy"
    assert event.origin_instance_id == HOST
    [frame] = _frames(heard)
    assert frame["user_id"] == MEMBER
    assert frame["picture_hash"] == member.picture_hash
    assert frame["picture_url"].endswith(f"?v={member.picture_hash}")
    assert heard.federation.sent == []


async def test_an_unchanged_caught_up_picture_is_not_told_again(stack):
    """A catch-up re-ships every picture: one we already hold (same bytes →
    same hash) is no change, so no frame."""
    await _persist(stack, "member_pictures", [_picture_record(_png())])
    heard = await _listen(stack)
    await _persist(stack, "member_pictures", [_picture_record(_png())])
    assert heard.events == []
    assert _frames(heard) == []


async def test_one_nudge_per_changed_member_not_per_record(stack):
    """A chunk naming the same member twice with the same picture, plus a
    record for someone not seated here, tells clients once."""
    heard = await _listen(stack)
    await _persist(
        stack,
        "member_pictures",
        [
            _picture_record(_png()),
            _picture_record(_png()),
            _picture_record(_png(), "u-not-seated"),
        ],
    )
    assert [e.user_id for e in heard.events] == [MEMBER]


async def test_a_caught_up_reset_is_told_to_local_clients_without_an_echo(stack):
    await _stale_picture(stack)
    heard = await _listen(stack)
    await _members_from(stack, MEMBER_HOME, [_members_record(picture_hash=None)])
    await _cleared(stack)
    assert len(heard.events) == 1
    event = heard.events[0]
    assert event.user_id == MEMBER
    assert event.picture_hash is None
    assert event.space_display_name == "Remy"
    assert event.origin_instance_id == MEMBER_HOME
    [frame] = _frames(heard)
    assert frame["picture_hash"] is None
    assert frame["picture_url"] is None
    assert heard.federation.sent == []


async def test_a_reset_that_was_not_taken_is_not_told(stack):
    await _stale_picture(stack)
    heard = await _listen(stack)
    await _members_from(stack, HOST, [_members_record(picture_hash=None)])
    assert heard.events == []


async def test_a_reset_of_a_member_already_without_a_picture_is_not_told(stack):
    heard = await _listen(stack)
    await _members_from(stack, MEMBER_HOME, [_members_record(picture_hash=None)])
    assert heard.events == []


async def test_a_members_record_never_reseats_a_banned_person(stack):
    """P9 (P7b Fable M3): the ``members`` catch-up saved every record, so a
    provider that missed a ban (or replayed an old roster) put a banned
    person back on this household's roster. The seat is skipped, like the
    live JOINED gossip of a banned person."""
    await stack.spaces.ban_member(
        space_id=SPACE_ID, user_id="u-banned", banned_by="u-admin", reason=None
    )
    record = {
        "user_id": "u-banned",
        "role": "member",
        "joined_at": "2026-01-01T00:00:00+00:00",
    }
    await _persist(stack, "members", [record])
    assert await stack.spaces.get_member(SPACE_ID, "u-banned") is None


async def test_a_members_record_never_reseats_a_banned_households_person(stack):
    """The same for a person of a banned household (its seat names it)."""
    await stack.spaces.ban_household(SPACE_ID, MEMBER_HOME)
    await stack.spaces.delete_member(SPACE_ID, MEMBER)
    record = {
        "user_id": MEMBER,
        "role": "member",
        "joined_at": "2026-01-01T00:00:00+00:00",
    }
    await _persist(stack, "members", [record])
    assert await stack.spaces.get_member(SPACE_ID, MEMBER) is None


async def test_a_person_of_no_known_household_waits_while_a_household_is_banned(
    stack,
):
    """P9 review F7: a members record carries no household. While the space
    bans a household, a person of another household with no seat row here
    can't be placed, so the record is skipped (the roster gossip seats them
    first). Our own people are never skipped for it."""
    await stack.spaces.ban_household(SPACE_ID, "hh-banned")
    for uid in ("u-unknown", LOCAL):
        await _persist(
            stack,
            "members",
            [
                {
                    "user_id": uid,
                    "role": "member",
                    "joined_at": "2026-01-01T00:00:00+00:00",
                    "space_display_name": "Synced",
                }
            ],
        )
    assert await stack.spaces.get_member(SPACE_ID, "u-unknown") is None
    ours = await stack.spaces.get_member(SPACE_ID, LOCAL)
    assert ours is not None and ours.space_display_name == "Synced"


async def test_a_user_id_seated_under_two_households_is_judged_on_both(stack):
    """P9 review F8: a legacy user id may hold rows under two households;
    one of them banned refuses the record, whichever row a lookup hits."""
    await stack.remote_members.add(
        space_id=SPACE_ID,
        instance_id="hh-banned",
        user_id=MEMBER,
        user_pk=None,
        display_name=None,
    )
    await stack.spaces.ban_household(SPACE_ID, "hh-banned")
    await stack.spaces.delete_member(SPACE_ID, MEMBER)
    await _persist(
        stack,
        "members",
        [
            {
                "user_id": MEMBER,
                "role": "member",
                "joined_at": "2026-01-01T00:00:00+00:00",
            }
        ],
    )
    assert await stack.spaces.get_member(SPACE_ID, MEMBER) is None


# ── Owner decision A (2026-11-26): the owner's bans list is authoritative ──


async def test_the_owners_list_lifts_a_ban_this_household_missed_the_unban_of(
    setup,
):
    """Sync used to only add bans: a household that missed an unban kept
    refusing the person for good. After a clean stream from the OWNER
    (``peer-a`` owns ``sp-1`` here), every ban its list lacks is lifted."""
    r, c, kp = setup
    r._peer_version = AsyncMock(return_value=96)
    c.bans.append(("sp-1", "u-lifted", "u-owner", None))
    c.household_bans.append(("sp-1", "hh-lifted", None))
    await _send(
        r,
        kp,
        "bans",
        [{"space_id": "sp-1", "user_id": "u-kept", "banned_by": "u-owner"}],
    )
    await _send_sentinel(r, kp)
    assert [b[1] for b in c.bans] == ["u-kept"]
    assert c.household_bans == []


async def test_an_empty_owner_list_lifts_every_ban(setup):
    """ "No bans" is a statement: the owner streams an empty ``bans`` chunk."""
    r, c, kp = setup
    r._peer_version = AsyncMock(return_value=96)
    c.bans.append(("sp-1", "u-lifted", "u-owner", None))
    await _send(r, kp, "bans", [])
    await _send_sentinel(r, kp)
    assert c.bans == []


async def test_no_lift_without_the_list_or_a_clean_stream(setup):
    """A stream that never carried ``bans`` (unchanged) lifts nothing, and
    neither does an unclean one."""
    r, c, kp = setup
    r._peer_version = AsyncMock(return_value=96)
    c.bans.append(("sp-1", "u-banned", "u-owner", None))
    await _send_sentinel(r, kp, chunk_count=0)
    assert [b[1] for b in c.bans] == ["u-banned"]
    await _send(r, kp, "bans", [], sync_id="sync-2")
    r._health.failed("sync-2")
    await _send_sentinel(r, kp, sync_id="sync-2")
    assert [b[1] for b in c.bans] == ["u-banned"]


async def test_a_delegated_admins_list_never_lifts_a_ban(setup, monkeypatch):
    """A delegated admin acting as host may miss the owner's latest ban: its
    stream adds bans, never lifts one."""
    r, c, _kp = setup
    r._peer_version = AsyncMock(return_value=96)
    c.bans.append(("sp-1", "u-banned", "u-owner", None))
    real_get = r._space_repo.get

    async def owned_elsewhere(space_id):
        space = await real_get(space_id)
        return SimpleNamespace(**{**space.__dict__, "owner_instance_id": "the-owner"})

    monkeypatch.setattr(r._space_repo, "get", owned_elsewhere)
    await r._note_owner_bans("sync-9", "sp-1", "peer-a", [])
    assert "sync-9" not in r._owner_bans_seen


async def test_an_older_owners_list_never_lifts_a_ban(setup):
    """Final review I2: an owner below v_96 never took a delegated admin's
    ban (live ban gossip goes to v_96 households only) and streams no
    household bans — its list must not lift those on a v_96 member."""
    r, c, kp = setup
    r._peer_version = AsyncMock(return_value=95)
    c.bans.append(("sp-1", "u-admins-ban", "u-admin", None))
    await _send(r, kp, "bans", [])
    await _send_sentinel(r, kp)
    assert [b[1] for b in c.bans] == ["u-admins-ban"]
