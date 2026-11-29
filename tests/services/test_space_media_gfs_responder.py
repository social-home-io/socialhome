"""The holder side of space media on demand (v_83): a GFS asks this
household for a blob a reader missed
(:mod:`socialhome.services.space_media_gfs_responder`)."""

from __future__ import annotations

import hashlib
import os
import pathlib
from dataclasses import dataclass
from types import SimpleNamespace

import pytest

from socialhome import space_media_hint as hint_mod
from socialhome.domain.file_hashes import space_content_media_name
from socialhome.domain.gfs_space_media import (
    AUTH_CHANNEL,
    PIECE_BYTES,
    PieceProof,
    SpaceMediaUploadAuth,
    check_piece,
    piece_address,
    space_media_address,
)
from socialhome.domain.gfs_space_media_on_demand import (
    MODE_CACHE,
    MODE_STREAM,
    MediaRequestFrame,
)
from socialhome.domain.space_media_ref import space_page_media_name
from socialhome.repositories.media_reference_repo import SqliteMediaReferenceRepo
from socialhome.services import space_media_gfs_responder as mod
from socialhome.services.inbound_media_store import (
    gfs_space_media_name,
    space_direct_media_name,
)
from socialhome.services.space_media_gfs_responder import SpaceMediaGfsResponder
from socialhome.services.space_media_gfs_uploader import (
    describe_pieced_sync,
    seal_and_address_sync,
    seal_piece_sync,
)
from socialhome.space_media_hint import (
    SpaceMediaLocator,
    parse_hint_wire,
    seal_space_media_hint,
)
from socialhome.space_media_seal import derive_space_media_key

SPACE = "sp-1"
CHANNEL = "ab" * 16
OWN = "own-inst"
AUTHOR = "author-inst"
ITEM = "post-1"
KEY = derive_space_media_key(bytes(range(32)))


@dataclass
class _Conn:
    id: str
    inbox_url: str = "https://g1.example"
    status: str = "active"
    registered: bool = True


class _GfsRepo:
    def __init__(self, conns, *, listed=None):
        self.conns = {c.id: c for c in conns}
        #: space → the connections it is listed on (published).
        self.listed = {SPACE: {"g1", "g2"}} if listed is None else listed

    async def get(self, gfs_id):
        return self.conns.get(gfs_id)

    async def list_publications_for_space(self, space_id):
        return [
            SimpleNamespace(space_id=space_id, gfs_connection_id=g, status="active")
            for g in self.listed.get(space_id, ())
        ]


class _Gfs:
    def __init__(self, status=200):
        self.status = status
        self.serves: list[tuple[str, str, bytes | None, str | None]] = []
        self.reasons: list[str] = []
        self.proofs: list[str | None] = []

    def known_instance_ids(self, conn):
        return frozenset({"inst-" + conn.id})

    async def serve_space_media(
        self,
        conn,
        ticket,
        blob,
        *,
        upload_auth=None,
        decline_reason="not_held",
        piece_proof=None,
    ):
        self.proofs.append(piece_proof)
        self.serves.append((conn.id, ticket, blob, upload_auth))
        if blob is None:
            self.reasons.append(decline_reason)
        return self.status


class _Crypto:
    async def media_key(self, space_id, *, epoch=None):
        if space_id != SPACE or epoch != 4:
            return None
        return 4, KEY


class _Spaces:
    def __init__(self, *, channel=CHANNEL, owner=OWN):
        self.channel = channel
        self.owner = owner

    async def get(self, space_id):
        if space_id != SPACE:
            return None
        return SimpleNamespace(id=space_id, owner_instance_id=self.owner)

    async def spaces_for_gfs_channel(self, channel_id):
        return [SPACE] if channel_id == self.channel else []


class _MediaRefs:
    def __init__(self, foreign=(), gone=(), content=None):
        self.content = dict(content or {})
        self.foreign = set(foreign)
        #: Files only a deleted (or held) row shows.
        self.gone = set(gone)

    async def confined_to_space(self, basename, space_id):
        return space_id == SPACE and basename not in self.foreign

    async def live_in_space(self, basename, space_id):
        return space_id == SPACE and basename not in self.gone

    async def content_names_of_item(self, item_id):
        #: v_85 — the item's content-addressed files (none by default).
        return list(self.content.get(item_id, ()))


class _Uploader:
    def __init__(self, *, authorized=True):
        self.authorized = authorized
        self.remembered: list[tuple[str, str]] = []
        self.claims: list = []

    async def authorize(self, claim, space_id):
        self.claims.append((claim, space_id))
        if not self.authorized:
            return None
        return SpaceMediaUploadAuth(
            claim=claim, kind=AUTH_CHANNEL, sig="c2ln", sig_suite="ed25519"
        )

    async def remember_stored(self, conn, blob_id):
        self.remembered.append((conn.id, blob_id))

    # v_97 — pieces, as the real uploader computes them (the sync bodies).
    media_dir: pathlib.Path | None = None

    async def manifest_of(
        self, space_id, name, *, epoch, item_id, origin, scope, scope_id, filename=None
    ):
        if not (self.media_dir / name).is_file():
            return None
        return describe_pieced_sync(
            KEY,
            space_id,
            epoch,
            item_id,
            origin,
            filename or name,
            str(self.media_dir / name),
            scope,
            scope_id,
        )

    async def seal_piece(
        self, space_id, name, *, epoch, item_id, origin, index, count, filename=None
    ):
        return seal_piece_sync(
            KEY,
            space_id,
            epoch,
            item_id,
            origin,
            filename or name,
            str(self.media_dir / name),
            index,
            count,
        )


class _Channels:
    """This household's channel grant: seated on GFS g1 only."""

    def __init__(self, gfs_ids=("inst-g1",)):
        self.gfs_ids = gfs_ids

    async def current_grant(self, space_id):
        # The owner stores no grant (v_97: its seat grant derives from its
        # seed) — the responder must never rely on a stored one.
        return None

    async def seat_grant(self, space_id):
        if space_id != SPACE:
            return None
        return SimpleNamespace(channel_id=CHANNEL, gfs_ids=self.gfs_ids)


def _responder(
    tmp_path, *, gfs=None, spaces=None, refs=None, uploader=None, gfs_repo=None
):
    r = SpaceMediaGfsResponder(
        gfs_repo=gfs_repo or _GfsRepo([_Conn("g1")]),
        gfs_service=gfs or _Gfs(),
        space_repo=spaces or _Spaces(),
        space_crypto=_Crypto(),
        media_refs=refs or _MediaRefs(),
        uploader=uploader or _Uploader(),
        media_dir=tmp_path,
    )
    r.attach_federation(SimpleNamespace(own_instance_id=OWN))
    r.attach_channels(_Channels())
    return r


def _file(tmp_path: pathlib.Path, name: str, size: int = 5000) -> bytes:
    data = os.urandom(size)
    (tmp_path / name).write_bytes(data)
    return data


def _blob(data, *, origin=OWN, filename="a.webp", scope="channel", scope_id=CHANNEL):
    return seal_and_address_sync(
        KEY, SPACE, 4, ITEM, origin, filename, data, scope, scope_id
    )


def _frame(
    blob_id,
    *,
    origin=OWN,
    filename="a.webp",
    mode=MODE_STREAM,
    scope="channel",
    scope_id=CHANNEL,
    key=KEY,
    ticket=None,
) -> dict:
    hint = seal_space_media_hint(
        media_key=key,
        scope=scope,
        scope_id=scope_id,
        blob_id=blob_id,
        epoch=4,
        locator=SpaceMediaLocator(item_id=ITEM, origin=origin, filename=filename),
    )
    return MediaRequestFrame(
        ticket=ticket or os.urandom(16).hex(),
        scope=scope,
        scope_id=scope_id,
        blob_id=blob_id,
        mode=mode,
        hint=parse_hint_wire(hint),
    ).to_push()


async def _ask(r, frame) -> None:
    await r.handle(frame, gfs_id="g1")
    await r.drain()


async def test_its_own_file_is_streamed_byte_identical(tmp_path):
    data = _file(tmp_path, "a.webp")
    blob, bid = _blob(data)
    gfs = _Gfs()
    r = _responder(tmp_path, gfs=gfs)
    await _ask(r, _frame(bid))
    assert gfs.serves == [("g1", gfs.serves[0][1], blob, None)]


async def test_a_cache_request_attaches_the_upload_authorization_once(tmp_path):
    data = _file(tmp_path, "a.webp")
    blob, bid = _blob(data)
    gfs, up = _Gfs(), _Uploader()
    r = _responder(tmp_path, gfs=gfs, uploader=up)
    await _ask(r, _frame(bid, mode=MODE_CACHE))
    auth = SpaceMediaUploadAuth.from_header(gfs.serves[0][3])
    assert (auth.claim.blob_id, auth.claim.size, auth.claim.scope) == (
        bid,
        len(blob),
        "channel",
    )
    assert up.remembered == [("g1", bid)]
    # Coalesced at the holder: a second cache request for the same blob in
    # the window streams only — one re-upload per blob.
    await _ask(r, _frame(bid, mode=MODE_CACHE))
    assert gfs.serves[1][3] is None
    assert len(up.claims) == 1


async def test_a_file_another_household_delivered_is_found_under_its_name(tmp_path):
    """The host holds a member's picture under the name it received it
    as (``sd-`` direct, ``sg-`` via a GFS) and re-seals it byte-identical."""
    for name in (
        space_direct_media_name(SPACE, AUTHOR, "m.webp"),
        gfs_space_media_name(SPACE, AUTHOR, ITEM, "m.webp"),
    ):
        data = _file(tmp_path, name)
        blob, bid = _blob(data, origin=AUTHOR, filename="m.webp")
        gfs = _Gfs()
        r = _responder(tmp_path, gfs=gfs)
        await _ask(r, _frame(bid, origin=AUTHOR, filename="m.webp"))
        assert gfs.serves[0][2] == blob
        (tmp_path / name).unlink()


async def test_a_file_held_under_its_content_name_is_found(tmp_path):
    """v_85 — the host stores a member's hashed picture content-addressed
    (``sc-``); the item's content files are candidates, and the sealed
    address picks the one the GFS asked for (a decoy file of the same
    item never matches)."""
    data = os.urandom(5000)
    other = os.urandom(5000)
    name = space_content_media_name(SPACE, hashlib.sha256(data).hexdigest(), "m.webp")
    decoy = space_content_media_name(SPACE, hashlib.sha256(other).hexdigest(), "x.webp")
    (tmp_path / name).write_bytes(data)
    (tmp_path / decoy).write_bytes(other)
    blob, bid = _blob(data, origin=AUTHOR, filename="m.webp")
    gfs = _Gfs()
    r = _responder(tmp_path, gfs=gfs, refs=_MediaRefs(content={ITEM: [decoy, name]}))
    await _ask(r, _frame(bid, origin=AUTHOR, filename="m.webp"))
    assert gfs.serves[0][2] == blob


async def test_a_private_channel_blob_is_served_under_the_channel_scope(tmp_path):
    data = _file(tmp_path, "a.webp")
    blob, bid = _blob(data, scope="channel", scope_id=CHANNEL)
    gfs = _Gfs()
    r = _responder(tmp_path, gfs=gfs, spaces=_Spaces(channel=CHANNEL))
    await _ask(r, _frame(bid, scope="channel", scope_id=CHANNEL))
    assert gfs.serves[0][2] == blob
    assert space_media_address("channel", CHANNEL, blob) == bid


@pytest.mark.parametrize(
    "case",
    ["unreferenced", "reserved", "other_blob", "no_key", "not_member", "no_file"],
)
async def test_what_the_space_does_not_reference_is_declined(tmp_path, case):
    """Never a file the space doesn't reference (``confined_to_space``),
    never a DM / moment name, never bytes at another address."""
    data = _file(tmp_path, "a.webp")
    _blob_bytes, bid = _blob(data)
    refs, spaces = _MediaRefs(), _Spaces()
    frame = _frame(bid)
    if case == "unreferenced":
        refs = _MediaRefs(foreign={"a.webp"})
    elif case == "reserved":
        dm = "dm-" + "0" * 40 + ".webp"
        (tmp_path / dm).write_bytes(data)
        frame = _frame(_blob(data, filename=dm)[1], filename=dm)
    elif case == "other_blob":
        frame = _frame("c" * 64)
    elif case == "no_key":
        frame = _frame(bid, key=os.urandom(32))
    elif case == "not_member":
        frame = _frame(bid, scope_id="sp-other")
    elif case == "no_file":
        (tmp_path / "a.webp").unlink()
    gfs = _Gfs()
    r = _responder(tmp_path, gfs=gfs, refs=refs, spaces=spaces)
    await _ask(r, frame)
    assert [(s[2], s[3]) for s in gfs.serves] in ([(None, None)], [])
    assert all(s[2] is None for s in gfs.serves)


async def test_the_holder_byte_budget_declines_past_it(tmp_path, monkeypatch):
    data = _file(tmp_path, "a.webp", 70_000)
    blob, bid = _blob(data)
    monkeypatch.setattr(mod, "HOLDER_BYTES_PER_HOUR_PER_GFS", len(blob) + 1)
    gfs = _Gfs()
    r = _responder(tmp_path, gfs=gfs)
    await _ask(r, _frame(bid))
    await _ask(r, _frame(bid))
    assert gfs.serves[0][2] == blob
    assert gfs.serves[1][2] is None


async def test_requests_past_the_per_gfs_cap_are_dropped_before_any_work(
    tmp_path, monkeypatch
):
    """Review M5: a GFS flooding requests costs no task, no signature and no
    request past the cap — it asks the next holder in time."""
    monkeypatch.setattr(mod, "MAX_SERVES_PER_GFS", 0)
    data = _file(tmp_path, "a.webp")
    _b, bid = _blob(data)
    gfs = _Gfs()
    r = _responder(tmp_path, gfs=gfs)
    await _ask(r, _frame(bid))
    assert gfs.serves == []
    assert r._tasks == set()


async def test_a_malformed_frame_or_unknown_gfs_does_nothing(tmp_path):
    gfs = _Gfs()
    r = _responder(tmp_path, gfs=gfs)
    await r.handle({"type": "space_media_request", "ticket": "x"}, gfs_id="g1")
    data = _file(tmp_path, "a.webp")
    await r.handle(_frame(_blob(data)[1]), gfs_id="unknown")
    await r.drain()
    assert gfs.serves == []


# ── Review regressions (adversarial round 1) ─────────────────────────────


class _SpyCrypto(_Crypto):
    def __init__(self):
        self.asked = 0

    async def media_key(self, space_id, *, epoch=None):
        self.asked += 1
        return await super().media_key(space_id, epoch=epoch)


@pytest.mark.parametrize("owner", [OWN, "someone-else"])
async def test_a_household_holding_no_seat_declines(tmp_path, owner):
    """Review H2: a GFS replaying a reader's hint to other households must
    not learn who is a member — a household holding no channel seat (the
    owner of the space included: since v_96 there is no listed-space owner
    to ask) declines the same way, before opening anything."""
    data = _file(tmp_path, "a.webp")
    _b, bid = _blob(data)
    gfs, crypto = _Gfs(), _SpyCrypto()
    spaces = _Spaces(owner=owner)
    r = SpaceMediaGfsResponder(
        gfs_repo=_GfsRepo([_Conn("g1")]),
        gfs_service=gfs,
        space_repo=spaces,
        space_crypto=crypto,
        media_refs=_MediaRefs(),
        uploader=_Uploader(),
        media_dir=tmp_path,
    )
    r.attach_federation(SimpleNamespace(own_instance_id=OWN))
    await _ask(r, _frame(bid))
    assert [s[2] for s in gfs.serves] == [None]
    assert gfs.reasons == ["not_held"]
    assert crypto.asked == 0


async def test_a_stale_or_foreign_hint_is_a_bad_hint(tmp_path, monkeypatch):
    """A hint older than its window (a replay) or under another key is
    declined as ``bad_hint`` — the GFS then tries another reader's hint."""
    data = _file(tmp_path, "a.webp")
    _b, bid = _blob(data)
    gfs = _Gfs()
    r = _responder(tmp_path, gfs=gfs)
    await _ask(r, _frame(bid, key=os.urandom(32)))
    monkeypatch.setattr(hint_mod, "HINT_MAX_AGE_S", -1)
    await _ask(r, _frame(bid))
    assert gfs.reasons == ["bad_hint", "bad_hint"]


async def test_a_deleted_items_file_is_never_sent_again(tmp_path):
    """Review M6: only a file a LIVE row of the space shows is sent."""
    data = _file(tmp_path, "a.webp")
    _b, bid = _blob(data)
    gfs = _Gfs()
    r = _responder(tmp_path, gfs=gfs, refs=_MediaRefs(gone={"a.webp"}))
    await _ask(r, _frame(bid))
    assert [s[2] for s in gfs.serves] == [None]
    assert gfs.reasons == ["not_held"]


async def test_one_gfs_cannot_spend_the_budget_of_another(tmp_path, monkeypatch):
    """Review M2: the byte budget is per GFS too."""
    data = _file(tmp_path, "a.webp", 70_000)
    blob, bid = _blob(data)
    monkeypatch.setattr(mod, "HOLDER_BYTES_PER_HOUR_PER_GFS", len(blob) + 1)
    gfs = _Gfs()
    r = SpaceMediaGfsResponder(
        gfs_repo=_GfsRepo([_Conn("g1"), _Conn("g2", "https://g2.example")]),
        gfs_service=gfs,
        space_repo=_Spaces(),
        space_crypto=_Crypto(),
        media_refs=_MediaRefs(),
        uploader=_Uploader(),
        media_dir=tmp_path,
    )
    r.attach_federation(SimpleNamespace(own_instance_id=OWN))
    r.attach_channels(_Channels(gfs_ids=("inst-g1", "inst-g2")))
    for gfs_id in ("g1", "g1", "g2"):
        await r.handle(_frame(bid), gfs_id=gfs_id)
        await r.drain()
    assert [(s[0], s[2] is not None) for s in gfs.serves] == [
        ("g1", True),
        ("g1", False),
        ("g2", True),
    ]


async def test_bytes_sent_count_whatever_the_gfs_answers(tmp_path, monkeypatch):
    """#1317 review 3: the budget is charged BEFORE the bytes go — a GFS
    answering 409 / 422 / 429 after reading the body gets no more uploads
    than the budget; only a send that never left (no connection) is
    refunded."""
    data = _file(tmp_path, "a.webp", 70_000)
    blob, bid = _blob(data)
    monkeypatch.setattr(mod, "HOLDER_BYTES_PER_HOUR_PER_GFS", 2 * len(blob) + 1)
    for status in (409, 422, 429):
        gfs = _Gfs(status=status)
        r = _responder(tmp_path, gfs=gfs)
        for _ in range(3):
            await _ask(r, _frame(bid))
        assert [x[2] is not None for x in gfs.serves] == [True, True, False]
    # Nothing left this household (the connection failed): refunded.
    gfs = _Gfs(status=None)
    r = _responder(tmp_path, gfs=gfs)
    for _ in range(3):
        await _ask(r, _frame(bid))
    assert [x[2] is not None for x in gfs.serves] == [True, True, True]


class _CountingRefs(_MediaRefs):
    def __init__(self):
        super().__init__()
        self.asked = 0

    async def confined_to_space(self, basename, space_id):
        self.asked += 1
        return await super().confined_to_space(basename, space_id)


async def test_a_locator_naming_another_address_reseals_once(tmp_path):
    """Review N4: a key holder crafting hints that name a real file at the
    wrong address costs the holder one reseal, not one per request."""
    _file(tmp_path, "a.webp")
    refs = _CountingRefs()
    gfs = _Gfs()
    r = _responder(tmp_path, gfs=gfs, refs=refs)
    await _ask(r, _frame("c" * 64))
    asked = refs.asked
    await _ask(r, _frame("c" * 64))
    assert gfs.reasons == ["bad_hint", "bad_hint"]
    assert refs.asked == asked


# ── #1317 independent review ──────────────────────────────────────────────


@pytest.mark.parametrize(
    "case", ["unlisted", "listed_elsewhere", "private_unlisted", "no_seat_here"]
)
async def test_only_a_space_listed_on_that_gfs_is_answered(tmp_path, case):
    """#1317 review 5: a household answers for a listed space only when it
    owns it AND it is listed on the asking GFS (a channel: it holds a seat
    there). Everything else is ``not_held``, before any crypto — so a GFS
    can't probe which spaces (private ones included) a household owns."""
    data = _file(tmp_path, "a.webp")
    crypto = _SpyCrypto()
    gfs = _Gfs()
    listed = {
        "unlisted": {},
        "listed_elsewhere": {SPACE: {"g9"}},
        "private_unlisted": {},
        "no_seat_here": None,
    }[case]
    r = SpaceMediaGfsResponder(
        gfs_repo=_GfsRepo([_Conn("g1")], listed=listed),
        gfs_service=gfs,
        space_repo=_Spaces(channel=CHANNEL),
        space_crypto=crypto,
        media_refs=_MediaRefs(),
        uploader=_Uploader(),
        media_dir=tmp_path,
    )
    r.attach_federation(SimpleNamespace(own_instance_id=OWN))
    r.attach_channels(_Channels(gfs_ids=("inst-g9",)))
    if case == "no_seat_here":
        _b, bid = _blob(data, scope="channel", scope_id=CHANNEL)
        frame = _frame(bid, scope="channel", scope_id=CHANNEL)
    else:
        _b, bid = _blob(data)
        frame = _frame(bid)
    await _ask(r, frame)
    assert gfs.reasons == ["not_held"]
    assert crypto.asked == 0


async def test_one_locator_reseals_once_whatever_blob_ids_it_is_asked_for(tmp_path):
    """#1317 review 4: one valid locator sent with many made-up blob ids
    costs the holder ONE reseal, not one per id."""
    _file(tmp_path, "a.webp")
    refs = _CountingRefs()
    gfs = _Gfs()
    r = _responder(tmp_path, gfs=gfs, refs=refs)
    await _ask(r, _frame("c" * 64))
    asked = refs.asked
    for n in range(5):
        await _ask(r, _frame(f"{n}" * 64))
    assert gfs.reasons == ["bad_hint"] * 6
    assert refs.asked == asked


async def test_a_members_page_copy_is_served_for_a_channel(tmp_path):
    """v_83 × v_82 — a private space's seated member keeps a page's file
    under its page-scoped name (``sp-`` of space and the host's name); asked
    for it over the channel, it re-seals that copy byte-identical."""
    name = space_page_media_name(SPACE, "pagepic.webp")
    data = _file(tmp_path, name)
    blob, bid = _blob(
        data,
        origin=AUTHOR,
        filename="pagepic.webp",
        scope="channel",
        scope_id=CHANNEL,
    )
    gfs = _Gfs()
    r = _responder(tmp_path, gfs=gfs, spaces=_Spaces(channel=CHANNEL))
    await _ask(
        r,
        _frame(
            bid,
            origin=AUTHOR,
            filename="pagepic.webp",
            scope="channel",
            scope_id=CHANNEL,
        ),
    )
    assert gfs.serves[0][2] == blob


async def test_a_page_copy_the_live_page_no_longer_shows_is_declined(tmp_path):
    name = space_page_media_name(SPACE, "pagepic.webp")
    data = _file(tmp_path, name)
    _b, bid = _blob(
        data, origin=AUTHOR, filename="pagepic.webp", scope="channel", scope_id=CHANNEL
    )
    gfs = _Gfs()
    r = _responder(
        tmp_path,
        gfs=gfs,
        spaces=_Spaces(channel=CHANNEL),
        refs=_MediaRefs(gone={name}),
    )
    await _ask(
        r,
        _frame(
            bid,
            origin=AUTHOR,
            filename="pagepic.webp",
            scope="channel",
            scope_id=CHANNEL,
        ),
    )
    assert gfs.reasons == ["not_held"]


async def test_a_member_never_serves_its_own_file_a_hostile_page_names(db, tmp_path):
    """#1317 review 1: on a MEMBER household a page body naming one of our
    own raw files (an orphan, a deleted post's picture) makes it neither
    confined nor live — asked with a hint that names us as the sealer, we
    decline ``not_held`` and send nothing. Real repository, member DB."""
    await db.enqueue(
        "INSERT INTO users(user_id, username, display_name) VALUES('u1', 'u1', 'U1')"
    )
    await db.enqueue(
        "INSERT INTO spaces(id, name, owner_instance_id, owner_username,"
        " identity_public_key) VALUES(?, 'S', 'the-host', 'u1', 'k')",
        (SPACE,),
    )
    await db.enqueue(
        "INSERT INTO space_pages(id, space_id, title, content, created_by)"
        " VALUES('pg', ?, 'P', '![x](api/media/orphan.webp)', 'u1')",
        (SPACE,),
    )
    data = _file(tmp_path, "orphan.webp")
    _b, bid = _blob(data, filename="orphan.webp", scope="channel", scope_id=CHANNEL)
    gfs = _Gfs()
    r = _responder(
        tmp_path,
        gfs=gfs,
        spaces=_Spaces(channel=CHANNEL),
        refs=SqliteMediaReferenceRepo(db),
    )
    await _ask(
        r, _frame(bid, filename="orphan.webp", scope="channel", scope_id=CHANNEL)
    )
    assert [x[2] for x in gfs.serves] == [None]
    assert gfs.reasons == ["not_held"]


async def test_the_owner_over_its_budget_declines_busy(tmp_path, monkeypatch):
    """Busy (not "not held"): the GFS may then ask the space's members."""
    data = _file(tmp_path, "a.webp", 70_000)
    blob, bid = _blob(data)
    monkeypatch.setattr(mod, "HOLDER_BYTES_PER_HOUR_PER_GFS", len(blob) + 1)
    gfs = _Gfs()
    r = _responder(tmp_path, gfs=gfs)
    await _ask(r, _frame(bid))
    await _ask(r, _frame(bid))
    assert gfs.reasons == ["busy"]


# ── v_97: a piece of a larger file, on demand ────────────────────────────


async def test_a_piece_is_served_with_the_proof_the_gfs_checks(tmp_path):
    """A GFS asks for one piece of a file over 8 MiB: the holder reseals
    exactly that piece and sends the manifest proof the GFS verifies."""
    size = 2 * PIECE_BYTES + 99
    _file(tmp_path, "v.webm", size)
    up = _Uploader()
    up.media_dir = tmp_path
    pieced = describe_pieced_sync(
        KEY, SPACE, 4, ITEM, OWN, "v.webm", str(tmp_path / "v.webm"), "channel", CHANNEL
    )
    bid = piece_address(pieced.address, 1)
    gfs = _Gfs()
    r = _responder(tmp_path, gfs=gfs, uploader=up)
    await _ask(r, _frame(bid, filename="v.webm#1/3"))
    [(_g, _t, blob, _auth)] = gfs.serves
    assert blob is not None
    proof = PieceProof.from_header(gfs.proofs[0])
    assert check_piece("channel", CHANNEL, bid, blob, proof)


async def test_a_piece_of_another_index_is_declined(tmp_path):
    size = 2 * PIECE_BYTES + 99
    _file(tmp_path, "v.webm", size)
    up = _Uploader()
    up.media_dir = tmp_path
    pieced = describe_pieced_sync(
        KEY, SPACE, 4, ITEM, OWN, "v.webm", str(tmp_path / "v.webm"), "channel", CHANNEL
    )
    gfs = _Gfs()
    r = _responder(tmp_path, gfs=gfs, uploader=up)
    # The hint names piece 0, the address is piece 1's.
    await _ask(r, _frame(piece_address(pieced.address, 1), filename="v.webm#0/3"))
    assert gfs.serves[0][2] is None


async def test_a_holder_keeping_the_file_under_another_name_serves_its_piece(
    tmp_path,
):
    """Not only the author: a household holding the file under its content
    name reseals the piece under the AUTHOR's file name (the AAD's)."""
    size = 2 * PIECE_BYTES + 99
    _file(tmp_path, "sc-held.webm", size)
    up = _Uploader()
    up.media_dir = tmp_path
    pieced = describe_pieced_sync(
        KEY,
        SPACE,
        4,
        ITEM,
        "peer-a",
        "v.webm",
        str(tmp_path / "sc-held.webm"),
        "channel",
        CHANNEL,
    )
    bid = piece_address(pieced.address, 1)
    gfs = _Gfs()
    r = _responder(
        tmp_path,
        gfs=gfs,
        uploader=up,
        refs=_MediaRefs(content={ITEM: ["sc-held.webm"]}),
    )
    await _ask(r, _frame(bid, origin="peer-a", filename="v.webm#1/3"))
    [(_g, _t, blob, _auth)] = gfs.serves
    assert blob is not None
    assert check_piece(
        "channel", CHANNEL, bid, blob, PieceProof.from_header(gfs.proofs[0])
    )


async def test_made_up_piece_addresses_never_reseal_the_file_again(tmp_path):
    """A key holder sending one locator with many made-up addresses costs
    one description of the file, then declines from memory."""
    size = PIECE_BYTES + 99
    _file(tmp_path, "v.webm", size)
    up = _Uploader()
    up.media_dir = tmp_path
    calls = {"n": 0}
    real = up.manifest_of

    async def counting(*a, **k):
        got = await real(*a, **k)
        calls["n"] += got is not None  # a file actually described
        return got

    up.manifest_of = counting
    gfs = _Gfs()
    r = _responder(tmp_path, gfs=gfs, uploader=up)
    for _ in range(5):
        await _ask(r, _frame(os.urandom(32).hex(), filename="v.webm#0/2"))
    assert calls["n"] == 1
    assert all(s[2] is None for s in gfs.serves)


# ── v_97: a piece asked for by a member over a direct link ───────────────


def _hint_wire(blob_id, filename, *, scope_id=CHANNEL):
    return seal_space_media_hint(
        media_key=KEY,
        scope="channel",
        scope_id=scope_id,
        blob_id=blob_id,
        epoch=4,
        locator=SpaceMediaLocator(item_id=ITEM, origin=OWN, filename=filename),
    )


def _pieced_here(tmp_path):
    _file(tmp_path, "v.webm", 2 * PIECE_BYTES + 99)
    up = _Uploader()
    up.media_dir = tmp_path
    pieced = describe_pieced_sync(
        KEY, SPACE, 4, ITEM, OWN, "v.webm", str(tmp_path / "v.webm"), "channel", CHANNEL
    )
    return up, pieced


async def test_a_member_gets_a_piece_by_the_on_demand_rules(tmp_path):
    """A seated household asks for piece 1 over a direct link: the same
    finding rules as a GFS's ask, the same sealed bytes, and the proof the
    reader checks it by — no GFS involved."""
    up, pieced = _pieced_here(tmp_path)
    gfs = _Gfs()
    r = _responder(tmp_path, gfs=gfs, uploader=up)
    bid = piece_address(pieced.address, 1)
    found = await r.find_piece_for_member(
        SPACE, "channel", CHANNEL, bid, _hint_wire(bid, "v.webm#1/3")
    )
    assert found is not None
    blob, proof = found
    assert check_piece("channel", CHANNEL, bid, blob, PieceProof.from_header(proof))
    assert gfs.serves == []


@pytest.mark.security
async def test_a_members_piece_request_for_another_space_or_a_whole_file_finds_nothing(
    tmp_path,
):
    """The scope must be this space's channel; the hint must open; a whole
    file is never answered as a piece (it goes as a file)."""
    up, pieced = _pieced_here(tmp_path)
    r = _responder(tmp_path, uploader=up)
    bid = piece_address(pieced.address, 1)
    hint = _hint_wire(bid, "v.webm#1/3")
    assert await r.find_piece_for_member("other", "channel", CHANNEL, bid, hint) is None
    assert await r.find_piece_for_member(SPACE, "space", CHANNEL, bid, hint) is None
    assert await r.find_piece_for_member(SPACE, "channel", CHANNEL, bid, {}) is None
    data = _file(tmp_path, "a.webp")
    _blob_bytes, address = _blob(data)
    assert (
        await r.find_piece_for_member(
            SPACE, "channel", CHANNEL, address, _hint_wire(address, "a.webp")
        )
        is None
    )


@pytest.mark.security
async def test_a_members_whole_file_hint_reads_nothing(tmp_path, monkeypatch):
    """Fable I2: a direct piece request whose hint names a whole file is
    declined before any file is read or sealed (it used to read and reseal
    the whole file, then drop it for want of a proof)."""
    up, _pieced = _pieced_here(tmp_path)
    r = _responder(tmp_path, uploader=up)
    data = _file(tmp_path, "a.webp")
    _blob_bytes, address = _blob(data)

    async def _no_read(self, name):
        raise AssertionError("read")

    def _no_seal(*a):
        raise AssertionError("sealed")

    monkeypatch.setattr(mod.SpaceMediaGfsResponder, "_read", _no_read)
    monkeypatch.setattr(mod, "seal_and_address_sync", _no_seal)
    assert (
        await r.find_piece_for_member(
            SPACE, "channel", CHANNEL, address, _hint_wire(address, "a.webp")
        )
        is None
    )
