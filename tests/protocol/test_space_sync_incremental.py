"""Release-blocker protocol tests: a periodic §25.6 sync streams only what
changed since the stream the household last confirmed — and falls back to
the whole window whenever that watermark cannot be trusted.

Two real households, each a full app over its own SQLite file:

* **H** — the host; its :class:`SpaceSyncService` streams (the real
  ``stream_initial`` — planning, watermark, keyset paging, chunking), and
  its federation service takes the requester's ``SPACE_SYNC_COMPLETE``;
* **C** — a member household whose receiver applies every chunk.

Only the content crypto is swapped for a transparent codec (the space
content key is not what this tests) so the chunks can be counted.

* the first periodic session has no watermark → the whole window;
* after it is confirmed, a periodic session streams exactly the rows that
  changed — an edit, a reaction, a poll vote, a moderator removal, a
  comment delete, a new post — and C converges;
* a quiet space streams nothing in either direction (no echo);
* a row changed WHILE a stream runs is not lost: it streams next time;
* a chunk that failed to apply, or never arrived, makes the requester
  report the stream unclean (``SPACE_SYNC_COMPLETE {clean: false}``), so the
  next periodic session re-streams it;
* an unconfirmed stream advances nothing, and a ``SPACE_SYNC_COMPLETE``
  from any household but the requester is no confirmation;
* no watermark (a dropped seat), an older / upgraded requester, "Sync now"
  and a failed chunk each fall back to the whole window;
* the requester echoes the snapshot of the last stream it applied cleanly
  (``have_seq`` in the BEGIN, stored in its own database): a requester
  rolled back to an older file snapshot re-streams the gap on the next
  periodic session, an inflated ``have_seq`` is clamped to the provider's
  watermark, and a BEGIN without one streams the whole window.
"""

from __future__ import annotations

import base64
import uuid
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import MappingProxyType
from unittest.mock import AsyncMock, patch

import orjson
import pytest

from socialhome.app import create_app
from socialhome.app_keys import (
    db_key,
    event_bus_key,
    federation_service_key,
    space_sync_receiver_key,
    space_sync_scheduler_key,
    space_sync_service_key,
)
from socialhome.config import Config
from socialhome.domain.calendar import CalendarEvent
from socialhome.domain.events import SpaceSyncComplete, SpaceSyncDeferred
from socialhome.domain.federation import FederationEvent, FederationEventType
from socialhome.domain.gallery import GalleryAlbum, GalleryItem, SpaceItemInsert
from socialhome.domain.page import Page
from socialhome.domain.post import Comment, CommentType, Post, PostType
from socialhome.domain.task import Task, TaskList, TaskStatus
from socialhome.federation.owner_bound_id import (
    GALLERY_ALBUM_KIND,
    GALLERY_ITEM_KIND,
    SPACE_CALENDAR_EVENT_KIND,
    SPACE_COMMENT_KIND,
    SPACE_PAGE_KIND,
    SPACE_POST_KIND,
    SPACE_TASK_KIND,
    SPACE_TASK_LIST_KIND,
    mint_owner_bound_id,
)
from socialhome.federation.sync.space.exporter import (
    SENTINEL_RESOURCE,
    ChunkBuilder,
)
from socialhome.federation.sync.space.watermark import parse_have_seq
from socialhome.federation.sync_rtc import SyncSessionRecord
from socialhome.services.inbound_media_store import space_direct_media_name
from tests.poll_votes import cast

pytestmark = pytest.mark.security

SPACE = "sp-inc"
HOST = "the-host"
MEMBER = "the-member"
AUTHOR = "u-anna"  # the host's user
CORA = "u-cora"  # C's user
_NOW = datetime.now(UTC)

#: The roster resources (not stamped; `members` / `bans` go only when they
#: changed, #2(c); `member_pictures` follow migration 0122).
KEPT_FULL = {"bans", "members", "member_pictures"}


def _config(tmp_path, name: str) -> Config:
    d = tmp_path / name
    d.mkdir()
    return Config(
        data_dir=str(d),
        db_path=str(d / "sh.db"),
        media_path=str(d / "media"),
        apps_path=str(d / "apps"),
        mode="standalone",
        log_level="ERROR",
        db_write_batch_timeout_ms=1,
        platform_options=MappingProxyType(
            {"standalone": MappingProxyType({"external_url": "https://t.example"})},
        ),
    )


async def _seat(db, instance: str, user: str, *, version: int = 56) -> None:
    await db.enqueue(
        "INSERT INTO space_instances(space_id, instance_id) VALUES(?,?)",
        (SPACE, instance),
    )
    await db.enqueue(
        "INSERT INTO space_remote_members(space_id, instance_id, user_id, role)"
        " VALUES(?,?,?,'member')",
        (SPACE, instance, user),
    )
    await db.enqueue(
        "INSERT INTO remote_instances(id, display_name, remote_identity_pk,"
        " key_self_to_remote, key_remote_to_self, remote_inbox_url,"
        " local_inbox_id, status, source, proto_version, capabilities_seen_at)"
        " VALUES(?, ?, ?, '00', '00', ?, ?, 'confirmed', 'manual', ?, ?)",
        (
            instance,
            instance,
            "ab" * 32,
            f"https://{instance}/inbox/x",
            f"{instance}_local",
            version,
            _NOW.isoformat(),
        ),
    )


async def _seed(db, *, local: str, remote: tuple[str, str]) -> None:
    await db.enqueue(
        "INSERT INTO spaces(id, name, owner_instance_id, owner_username,"
        " identity_public_key) VALUES(?,?,?,?,?)",
        (SPACE, SPACE, HOST, "anna", "00" * 32),
    )
    await db.enqueue(
        "INSERT INTO users(username, user_id, display_name) VALUES(?,?,?)",
        (local, local, local),
    )
    await db.enqueue(
        "INSERT INTO space_members(space_id, user_id, role) VALUES(?,?,'member')",
        (SPACE, local),
    )
    await _seat(db, *remote)


class _PlainCrypto:
    """Transparent stand-in for the space content key (not under test)."""

    async def encrypt_chunk(self, *, space_id, sync_id, plaintext):
        return 0, base64.urlsafe_b64encode(plaintext).decode("ascii")

    async def decrypt_chunk(self, *, space_id, epoch, sync_id, ciphertext):
        return base64.urlsafe_b64decode(ciphertext)


class _Wire:
    """A DataChannel stand-in: collects the frames, runs ``during`` once
    after the first content chunk (a write racing the stream)."""

    def __init__(self, during=None) -> None:
        self.frames: list[dict] = []
        self._during = during

    async def send_chunk(self, data: bytes) -> None:
        self.frames.append(orjson.loads(data))
        if self._during is not None and self.frames[-1]["resource"] == "posts":
            during, self._during = self._during, None
            await during()

    def close(self) -> None:
        pass


@pytest.fixture
async def houses(aiohttp_client, tmp_path):
    h = create_app(_config(tmp_path, "h"))
    c = create_app(_config(tmp_path, "c"))
    for app in (h, c):
        await aiohttp_client(app)
    await _seed(h[db_key], local=AUTHOR, remote=(MEMBER, CORA))
    await _seed(c[db_key], local=CORA, remote=(HOST, AUTHOR))
    # H is the host: on its own database the space is owned by its own
    # instance (C knows it as ``HOST``). Only the roster authority streams
    # ``members`` / ``bans``.
    await h[db_key].enqueue(
        "UPDATE spaces SET owner_instance_id=? WHERE id=?",
        (h[federation_service_key].own_instance_id, SPACE),
    )
    for app in (h, c):
        svc = app[space_sync_service_key]
        svc._builder = ChunkBuilder(
            encoder=svc._builder._encoder, crypto=_PlainCrypto()
        )
        app[space_sync_receiver_key]._crypto = _PlainCrypto()
        # The completion is delivered by ``_stream``; no wire to send it on.
        fed = app[federation_service_key]
        app[event_bus_key].unsubscribe(SpaceSyncComplete, fed._on_space_sync_landed)
    # Each household pins the other's real identity key, so the chunks'
    # signatures verify on the receiver exactly as on the wire.
    for app, peer, other in ((h, MEMBER, c), (c, HOST, h)):
        row = await other[db_key].fetchone(
            "SELECT identity_public_key FROM instance_identity"
        )
        await app[db_key].enqueue(
            "UPDATE remote_instances SET remote_identity_pk=? WHERE id=?",
            (row["identity_public_key"], peer),
        )
    return h, c


def _posts(app):
    return app[space_sync_service_key]._exporters["posts"]._repo


def _polls(app):
    return app[space_sync_service_key]._exporters["polls"]._poll_repo


def _pid(owner: str) -> str:
    return mint_owner_bound_id(SPACE_POST_KIND, space_id=SPACE, owner_user_id=owner)


def _cid(owner: str) -> str:
    return mint_owner_bound_id(SPACE_COMMENT_KIND, space_id=SPACE, owner_user_id=owner)


async def _write_post(app, pid: str, author: str, text: str) -> None:
    post = Post(
        id=pid,
        author=author,
        type=PostType.TEXT,
        created_at=_NOW - timedelta(hours=1),
        content=text,
    )
    assert await _posts(app).save(SPACE, post) is not None


async def _stream(
    provider_app,
    to_app,
    *,
    provider: str,
    requester: str,
    mode: str = "incremental",
    complete: bool = True,
    during=None,
    confirm_from: str | None = None,
    drop: set[str] = frozenset(),  # type: ignore[assignment]
    have_seq: object = "from-requester",
    reorder=None,
) -> dict[str, list[dict]]:
    """One real provider session from ``provider_app`` to ``to_app``: every
    frame goes through ``to_app``'s receiver (signature, decode, persist) in
    wire order, the sentinel publishes ``SpaceSyncComplete`` with whether
    the stream applied cleanly, and — when ``complete`` — the requester's
    ``SPACE_SYNC_COMPLETE {clean}`` is delivered to the provider's federation
    handler. Returns the records per resource.

    ``have_seq`` — what the requester's BEGIN echoes: by default what its
    scheduler sends (the snapshot of the last stream it applied cleanly),
    else the given wire value (``None``: the field is absent).

    ``reorder`` — how the receiver gets the frames, given the wire order
    (relayed chunks are separate inbound events: nothing promises they are
    applied in the order they were sent)."""
    sync_id = uuid.uuid4().hex
    wire = _Wire(during)
    if have_seq == "from-requester":
        fields = await to_app[space_sync_scheduler_key].begin_fields(
            space_id=SPACE, peer_instance_id=provider, sync_mode=mode
        )
        have_seq = fields.get("have_seq")
    session = SyncSessionRecord(
        sync_id=sync_id,
        space_id=SPACE,
        requester_instance_id=requester,
        provider_instance_id=provider,
        sync_mode=mode,
        rtc=None,
        # What the provider's BEGIN handler makes of the wire value.
        have_seq=parse_have_seq(have_seq),
    )
    session.rtc = wire  # type: ignore[assignment]
    fed = provider_app[federation_service_key]
    fed._sync_manager._sessions[sync_id] = session
    await provider_app[space_sync_service_key].stream_initial(session)
    assert wire.frames and wire.frames[-1]["resource"] == SENTINEL_RESOURCE
    streamed: dict[str, list[dict]] = {}
    receiver = to_app[space_sync_receiver_key]
    landed: list[SpaceSyncComplete] = []

    async def _landed(event: SpaceSyncComplete) -> None:
        landed.append(event)

    to_app[event_bus_key].subscribe(SpaceSyncComplete, _landed)
    try:
        frames = reorder(list(wire.frames)) if reorder else wire.frames
        for frame in frames:
            if frame["resource"] in drop:
                continue  # lost on the way: the receiver never sees it
            if frame["resource"] != SENTINEL_RESOURCE:
                records = orjson.loads(
                    base64.urlsafe_b64decode(frame["encrypted_payload"])
                )["records"]
                streamed.setdefault(frame["resource"], []).extend(records)
            await receiver.on_chunk(
                orjson.dumps(frame), from_instance=provider, expected_space_id=SPACE
            )
    finally:
        to_app[event_bus_key].unsubscribe(SpaceSyncComplete, _landed)
    [done] = landed
    if complete:
        await fed._handle_space_sync_complete(
            FederationEvent(
                msg_id=uuid.uuid4().hex,
                event_type=FederationEventType.SPACE_SYNC_COMPLETE,
                from_instance=confirm_from or requester,
                to_instance=provider,
                timestamp=_NOW.isoformat(),
                payload={"sync_id": sync_id, "space_id": SPACE, "clean": done.clean},
                space_id=SPACE,
            )
        )
    fed._sync_manager.close_session(sync_id)
    return streamed


def _ids(streamed, resource: str, key: str = "id") -> set[str]:
    return {r[key] for r in streamed.get(resource, [])}


def _content(streamed) -> dict[str, list[dict]]:
    """The covered resources' records — everything but the roster."""
    return {k: v for k, v in streamed.items() if k not in KEPT_FULL}


async def _h_to_c(h, c, **kw):
    return await _stream(h, c, provider=HOST, requester=MEMBER, **kw)


async def _c_to_h(h, c, **kw):
    return await _stream(c, h, provider=MEMBER, requester=HOST, **kw)


async def _post_row(app, pid: str) -> dict | None:
    row = await app[db_key].fetchone(
        "SELECT deleted, content FROM space_posts WHERE id=?", (pid,)
    )
    return dict(row) if row is not None else None


async def _baseline(h, c):
    """Ten posts (one with a comment, one with a poll) on H, streamed to C
    by a first periodic session — which, with no watermark, is full."""
    pids = [_pid(AUTHOR) for _ in range(10)]
    for i, pid in enumerate(pids):
        await _write_post(h, pid, AUTHOR, f"post {i}")
    comment = Comment(
        id=_cid(AUTHOR),
        post_id=pids[0],
        author=AUTHOR,
        type=CommentType.TEXT,
        created_at=_NOW - timedelta(minutes=30),
        content="a reply",
    )
    assert await _posts(h).add_comment(comment, space_id=SPACE)
    await _polls(h).create_poll_if_absent(
        post_id=pids[1],
        question="Lunch?",
        closes_at=None,
        allow_multiple=False,
        options=[{"id": "opt-yes", "text": "yes"}],
    )
    first = await _h_to_c(h, c)
    assert _ids(first, "posts") == set(pids)
    assert _ids(first, "comments") == {comment.id}
    assert _ids(first, "polls", "post_id") == {pids[1]}
    return pids, comment


# ── Steady state follows the changes ──────────────────────────────────────


async def test_a_periodic_session_streams_only_what_changed_and_converges(houses):
    h, c = houses
    pids, comment = await _baseline(h, c)

    # Quiet: nothing covered streams, and the roster C confirmed is not
    # sent again either (#2(c)).
    quiet = await _h_to_c(h, c)
    assert not any(_content(quiet).values()), _content(quiet)
    assert not quiet.get("members"), quiet.get("members")
    # A roster change on H: the next session carries the roster again.
    await h[db_key].enqueue(
        "UPDATE space_members SET role='admin' WHERE space_id=? AND user_id=?",
        (SPACE, AUTHOR),
    )
    moved = await _h_to_c(h, c)
    assert any(
        r.get("user_id") == AUTHOR and r.get("role") == "admin"
        for r in moved.get("members") or ()
    ), moved.get("members")

    # Changes on H: an edit, a reaction, a poll vote, a moderator removal,
    # a comment delete, a new post.
    await _posts(h).edit(pids[2], "edited on H", space_id=SPACE)
    await _posts(h).add_reaction(pids[3], "🎉", CORA, space_id=SPACE)
    assert await cast(
        _polls(h),
        space_id=SPACE,
        post_id=pids[1],
        option_ids=["opt-yes"],
        voter_user_id=CORA,
    )
    assert await _posts(h).soft_delete(pids[4], space_id=SPACE, moderated_by=AUTHOR)
    assert await _posts(h).soft_delete_comment(comment.id, space_id=SPACE)
    new = _pid(AUTHOR)
    await _write_post(h, new, AUTHOR, "brand new")

    changed = await _h_to_c(h, c)
    assert _ids(changed, "posts") == {pids[1], pids[2], pids[3], new}
    assert _ids(changed, "posts_deleted") == {pids[4]}
    assert _ids(changed, "comments_deleted") == {comment.id}
    assert _ids(changed, "polls", "post_id") == {pids[1]}
    [poll] = changed["polls"]
    assert [o["count"] for o in poll["options"]] == [1]
    assert not changed.get("comments")
    # C converged.
    assert (await _post_row(c, pids[2]))["content"] == "edited on H"
    assert (await _post_row(c, pids[4]))["deleted"] == 1
    assert (await _post_row(c, new))["content"] == "brand new"
    gone = await c[db_key].fetchone(
        "SELECT deleted FROM space_post_comments WHERE id=?", (comment.id,)
    )
    assert gone["deleted"] == 1

    # And quiet again.
    assert not any(_content(await _h_to_c(h, c)).values())


async def test_a_quiet_space_streams_nothing_either_way(houses):
    """No echo: a household re-applying rows it already holds stamps
    nothing, so what H streamed to C does not bounce back for ever."""
    h, c = houses
    pids, _comment = await _baseline(h, c)
    # C's first stream to H: full (no watermark) — but a member household
    # streams only its own people's rows (step 16), so none of H's posts.
    assert _ids(await _c_to_h(h, c), "posts") == set()
    await _posts(h).edit(pids[0], "touched", space_id=SPACE)
    await _h_to_c(h, c)
    # C stored the edit after its last snapshot, so it relays it once …
    once = await _c_to_h(h, c)
    assert _ids(once, "posts") <= {pids[0]}
    # … H already holds it (no stamp), and from then on both are quiet.
    for _ in range(2):
        assert not any(_content(await _h_to_c(h, c)).values())
        assert not any(_content(await _c_to_h(h, c)).values())


async def test_a_full_restream_of_held_rows_stamps_nothing(houses):
    """The daily full pass (or "Sync now") re-applies every row C already
    holds. An upsert that changes nothing stamps nothing (migration 0086's
    ``IS NOT`` guard), so C's next periodic stream to H stays quiet instead
    of relaying the whole window back."""
    h, c = houses
    await _baseline(h, c)
    await _c_to_h(h, c)  # C's first stream to H (full): sets C's watermark
    assert not any(_content(await _c_to_h(h, c)).values())
    await _h_to_c(h, c, mode="initial")  # the whole window, re-applied on C
    assert not any(_content(await _c_to_h(h, c)).values())


async def test_a_row_changed_while_the_stream_runs_streams_next_time(houses):
    h, c = houses
    pids, _comment = await _baseline(h, c)
    await _posts(h).edit(pids[5], "before", space_id=SPACE)

    async def _race() -> None:
        # Lands after the snapshot, while ``posts`` pages are being read.
        await _posts(h).edit(pids[6], "during the stream", space_id=SPACE)

    await _h_to_c(h, c, during=_race)
    after = await _h_to_c(h, c)
    assert pids[6] in _ids(after, "posts")
    assert (await _post_row(c, pids[6]))["content"] == "during the stream"


async def test_an_unconfirmed_stream_advances_nothing(houses):
    h, c = houses
    pids, _comment = await _baseline(h, c)
    await _posts(h).edit(pids[7], "x", space_id=SPACE)
    lost = await _h_to_c(h, c, complete=False)
    assert _ids(lost, "posts") == {pids[7]}
    again = await _h_to_c(h, c)
    assert _ids(again, "posts") == {pids[7]}


class _FailOnce:
    """C's post repo, whose ``save`` of one post raises once (a persist that
    fails — an FK, a lock): the chunk carrying it does not apply."""

    def __init__(self, inner, post_id: str) -> None:
        self._inner = inner
        self._post_id = post_id

    def __getattr__(self, name):
        return getattr(self._inner, name)

    async def save(self, space_id, post):
        if post.id == self._post_id:
            self._post_id = ""
            raise RuntimeError("FOREIGN KEY constraint failed")
        return await self._inner.save(space_id, post)


async def test_a_chunk_that_failed_to_apply_streams_again_next_time(houses):
    """The requester reports the stream unclean, so the provider keeps its
    watermark and the next periodic session re-streams the row — within 30
    minutes, not at the next daily full pass."""
    h, c = houses
    pids, _comment = await _baseline(h, c)
    await _posts(h).edit(pids[9], "lost once", space_id=SPACE)
    receiver = c[space_sync_receiver_key]
    real = receiver._space_post_repo
    receiver._space_post_repo = _FailOnce(real, pids[9])
    try:
        first = await _h_to_c(h, c)
    finally:
        receiver._space_post_repo = real
    assert _ids(first, "posts") == {pids[9]}
    assert (await _post_row(c, pids[9]))["content"] != "lost once"
    again = await _h_to_c(h, c)
    assert _ids(again, "posts") == {pids[9]}
    assert (await _post_row(c, pids[9]))["content"] == "lost once"
    assert not any(_content(await _h_to_c(h, c)).values())


async def test_a_chunk_lost_on_the_way_streams_again_next_time(houses):
    """A chunk that never reaches the receiver (a relay that could not open
    it) — the sentinel's signed count tells the requester."""
    h, c = houses
    pids, _comment = await _baseline(h, c)
    await _posts(h).edit(pids[9], "dropped", space_id=SPACE)
    first = await _h_to_c(h, c, drop={"posts"})
    assert pids[9] not in _ids(first, "posts")
    again = await _h_to_c(h, c)
    assert _ids(again, "posts") == {pids[9]}
    assert (await _post_row(c, pids[9]))["content"] == "dropped"


async def test_only_the_requester_can_confirm_its_stream(houses):
    """A completion from another household (one that learned the sync id)
    never advances the requester's watermark — it could otherwise make the
    provider skip rows the requester never received."""
    h, c = houses
    pids, _comment = await _baseline(h, c)
    await _posts(h).edit(pids[8], "y", space_id=SPACE)
    await _h_to_c(h, c, confirm_from="some-other-house")
    assert _ids(await _h_to_c(h, c), "posts") == {pids[8]}


# ── Fail safe: the whole window ───────────────────────────────────────────


async def test_a_dropped_seat_loses_the_watermark(houses):
    h, c = houses
    pids, _comment = await _baseline(h, c)
    db = h[db_key]
    await db.enqueue(
        "DELETE FROM space_instances WHERE space_id=? AND instance_id=?",
        (SPACE, MEMBER),
    )
    await db.enqueue(
        "INSERT INTO space_instances(space_id, instance_id) VALUES(?,?)",
        (SPACE, MEMBER),
    )
    assert _ids(await _h_to_c(h, c), "posts") == set(pids)


async def test_an_upgraded_requester_gets_one_full_stream(houses):
    h, c = houses
    pids, _comment = await _baseline(h, c)
    await h[db_key].enqueue(
        "UPDATE remote_instances SET proto_version=57 WHERE id=?", (MEMBER,)
    )
    assert _ids(await _h_to_c(h, c), "posts") == set(pids)
    assert not any(_content(await _h_to_c(h, c)).values())


async def test_an_older_requester_that_never_confirms_always_gets_everything(
    houses,
):
    h, c = houses
    pids = [_pid(AUTHOR) for _ in range(3)]
    for i, pid in enumerate(pids):
        await _write_post(h, pid, AUTHOR, f"post {i}")
    for _ in range(2):
        streamed = await _h_to_c(h, c, complete=False)
        assert _ids(streamed, "posts") == set(pids)


async def test_sync_now_streams_the_whole_window(houses):
    h, c = houses
    pids, _comment = await _baseline(h, c)
    assert _ids(await _h_to_c(h, c, mode="initial"), "posts") == set(pids)


async def test_a_stale_full_stream_forces_the_daily_full_pass(houses):
    h, c = houses
    pids, _comment = await _baseline(h, c)
    await h[db_key].enqueue(
        "UPDATE space_instances SET synced_full_at=? WHERE instance_id=?",
        ((_NOW - timedelta(days=2)).isoformat(), MEMBER),
    )
    assert _ids(await _h_to_c(h, c), "posts") == set(pids)
    assert not any(_content(await _h_to_c(h, c)).values())


# ── The requester's echo: a rolled-back requester does not miss rows ─────


async def _applied_seq(app, provider: str) -> int | None:
    row = await app[db_key].fetchone(
        "SELECT applied_seq FROM space_instances WHERE space_id=? AND instance_id=?",
        (SPACE, provider),
    )
    return None if row is None else row["applied_seq"]


async def _watermark(app, requester: str) -> int | None:
    row = await app[db_key].fetchone(
        "SELECT synced_seq FROM space_instances WHERE space_id=? AND instance_id=?",
        (SPACE, requester),
    )
    return None if row is None else row["synced_seq"]


async def test_a_requester_rolled_back_to_an_older_snapshot_heals_next_session(
    houses,
):
    """C is restored from an older file snapshot under the same identity
    (e.g. a Home Assistant backup): the posts it applied after the backup
    are gone, and so is the ``applied_seq`` that recorded them — it rolled
    back with C's own database. H's watermark still claims C holds them, but
    the next periodic session streams since ``min(watermark, have_seq)``, so
    the gap re-streams without "Sync now" and without the daily full pass."""
    h, c = houses
    pids, _comment = await _baseline(h, c)
    before_backup = await _applied_seq(c, HOST)
    assert before_backup is not None
    assert before_backup == await _watermark(h, MEMBER)

    # After the "backup": two new posts and an edit reach C cleanly.
    late = [_pid(AUTHOR) for _ in range(2)]
    for i, pid in enumerate(late):
        await _write_post(h, pid, AUTHOR, f"late {i}")
    await _posts(h).edit(pids[3], "edited after the backup", space_id=SPACE)
    applied = await _h_to_c(h, c)
    assert _ids(applied, "posts") == {*late, pids[3]}
    assert await _applied_seq(c, HOST) == await _watermark(h, MEMBER)
    assert await _applied_seq(c, HOST) > before_backup

    # The restore: C's database is back at the backup — the late rows, the
    # edit and the applied stamp are gone; H's watermark is untouched.
    cdb = c[db_key]
    for pid in late:
        await cdb.enqueue("DELETE FROM space_posts WHERE id=?", (pid,))
    await cdb.enqueue("UPDATE space_posts SET content='post 3' WHERE id=?", (pids[3],))
    await cdb.enqueue(
        "UPDATE space_instances SET applied_seq=? WHERE space_id=? AND instance_id=?",
        (before_backup, SPACE, HOST),
    )

    # H is quiet — its watermark alone would stream nothing — yet the gap
    # re-streams on the very next periodic session.
    healed = await _h_to_c(h, c)
    assert _ids(healed, "posts") == {*late, pids[3]}
    for i, pid in enumerate(late):
        assert (await _post_row(c, pid))["content"] == f"late {i}"
    assert (await _post_row(c, pids[3]))["content"] == "edited after the backup"
    # Converged: quiet again, and the echo caught up with the watermark.
    assert not any(_content(await _h_to_c(h, c)).values())
    assert await _applied_seq(c, HOST) == await _watermark(h, MEMBER)


async def test_an_inflated_have_seq_is_clamped_to_the_watermark(houses):
    """A ``have_seq`` above what the provider confirmed (forged, or from a
    provider that was itself rolled back) never lets the provider skip rows
    its own watermark says the household has not confirmed."""
    h, c = houses
    pids, _comment = await _baseline(h, c)
    await _posts(h).edit(pids[5], "after the watermark", space_id=SPACE)
    forged = await _h_to_c(h, c, have_seq=10**12)
    assert _ids(forged, "posts") == {pids[5]}
    assert (await _post_row(c, pids[5]))["content"] == "after the watermark"
    # C records the provider's signed snapshot, never the forged value.
    assert await _applied_seq(c, HOST) == await _watermark(h, MEMBER)
    assert await _applied_seq(c, HOST) < 10**12


@pytest.mark.parametrize("wire", [None, -1, "7", True, 1.5, 2**63])
async def test_a_begin_without_a_valid_have_seq_streams_the_whole_window(houses, wire):
    h, c = houses
    pids, _comment = await _baseline(h, c)
    assert _ids(await _h_to_c(h, c, have_seq=wire), "posts") == set(pids)


async def test_an_unclean_stream_records_no_applied_seq(houses):
    """Only a stream the requester reports clean moves its echo."""
    h, c = houses
    pids, _comment = await _baseline(h, c)
    before = await _applied_seq(c, HOST)
    await _posts(h).edit(pids[9], "dropped", space_id=SPACE)
    await _h_to_c(h, c, drop={"posts"})
    assert await _applied_seq(c, HOST) == before


# ── The productivity resources follow the changes too (migration 0088) ───


def _bound(kind: str) -> str:
    return mint_owner_bound_id(kind, space_id=SPACE, owner_user_id=AUTHOR)


def _tasks(app):
    return app[space_sync_service_key]._exporters["tasks"]._repo


def _pages(app):
    return app[space_sync_service_key]._exporters["pages"]._repo


async def _task_row(app, tid: str) -> dict | None:
    row = await app[db_key].fetchone(
        "SELECT title, archived_at, deleted_at FROM space_tasks WHERE id=?", (tid,)
    )
    return dict(row) if row is not None else None


async def _page_row(app, pid: str) -> dict | None:
    row = await app[db_key].fetchone(
        "SELECT content, deleted_at FROM space_pages WHERE id=?", (pid,)
    )
    return dict(row) if row is not None else None


async def test_tasks_and_pages_stream_only_what_changed_and_converge(houses):
    h, c = houses
    tasks, pages = _tasks(h), _pages(h)
    lid = _bound(SPACE_TASK_LIST_KIND)
    assert await tasks.save_list(
        TaskList(id=lid, name="Chores", created_by=AUTHOR), space_id=SPACE
    )
    tids = [_bound(SPACE_TASK_KIND) for _ in range(3)]
    for i, tid in enumerate(tids):
        assert await tasks.save(
            Task(
                id=tid,
                list_id=lid,
                title=f"task {i}",
                status=TaskStatus.TODO,
                position=i,
                created_by=AUTHOR,
                created_at=_NOW,
                updated_at=_NOW,
            ),
            space_id=SPACE,
        )
    pgids = [_bound(SPACE_PAGE_KIND) for _ in range(3)]
    for i, pgid in enumerate(pgids):
        assert await pages.save(
            Page(
                id=pgid,
                title=f"page {i}",
                content=f"body {i}",
                created_by=AUTHOR,
                created_at=_NOW.isoformat(),
                updated_at=_NOW.isoformat(),
                space_id=SPACE,
                seq=1,
            ),
            space_id=SPACE,
        )
    first = await _h_to_c(h, c)
    assert _ids(first, "tasks") == set(tids)
    assert _ids(first, "pages") == set(pgids)
    for pgid in pgids:
        assert (await _page_row(c, pgid))["content"].startswith("body")

    # Quiet: none of them streams again.
    quiet = await _h_to_c(h, c)
    for resource in ("task_lists", "tasks", "tasks_archived", "pages"):
        assert not quiet.get(resource), resource

    # On H: an edited task, an archived task, an edited page, a deleted page.
    edited = (await tasks.get(tids[0]))[1]
    assert await tasks.save(replace(edited, title="edited on H"), space_id=SPACE)
    archived = (await tasks.get(tids[1]))[1]
    assert await tasks.save(replace(archived, archived_at=_NOW), space_id=SPACE)
    page = await pages.get_space_page(pgids[0], space_id=SPACE)
    assert await pages.save(replace(page, content="edited on H", seq=2), space_id=SPACE)
    assert await pages.delete(pgids[1], space_id=SPACE, deleted_by=AUTHOR)

    changed = await _h_to_c(h, c)
    assert _ids(changed, "tasks") == {tids[0]}
    assert _ids(changed, "tasks_archived") == {tids[1]}
    assert _ids(changed, "pages") == {pgids[0]}
    assert _ids(changed, "pages_deleted") == {pgids[1]}
    assert not changed.get("task_lists") and not changed.get("tasks_deleted")
    # C converged.
    assert (await _task_row(c, tids[0]))["title"] == "edited on H"
    assert (await _task_row(c, tids[1]))["archived_at"] is not None
    assert (await _task_row(c, tids[2]))["title"] == "task 2"
    assert (await _page_row(c, pgids[0]))["content"] == "edited on H"
    assert (await _page_row(c, pgids[1]))["deleted_at"] is not None
    assert (await _page_row(c, pgids[2]))["content"] == "body 2"

    # Quiet again — and no echo back from C.
    assert not any(_content(await _h_to_c(h, c)).values())
    await _c_to_h(h, c)  # C's first stream to H: full (no watermark)
    for _ in range(2):
        assert not any(_content(await _c_to_h(h, c)).values())


# ── Calendar: every stored event, as stored ───────────────────────────────


def _calendar(app):
    return app[space_sync_service_key]._exporters["calendar"]._repo


async def _save_event(app, *, start: datetime, rrule: str | None = None, **kw):
    eid = _bound(SPACE_CALENDAR_EVENT_KIND)
    event = CalendarEvent(
        id=eid,
        calendar_id=SPACE,
        summary=kw.pop("summary", "event"),
        start=start,
        end=start + timedelta(hours=1),
        created_by=AUTHOR,
        rrule=rrule,
        **kw,
    )
    assert await _calendar(app).save_event(event, space_id=SPACE)
    return eid


async def _event_rows(app) -> dict[str, dict]:
    rows = await app[db_key].fetchall(
        "SELECT id, summary, rrule, location, capacity, start_dt"
        " FROM space_calendar_events"
        " WHERE space_id=? AND deleted_at IS NULL",
        (SPACE,),
    )
    return {r["id"]: dict(r) for r in rows}


async def test_a_recurring_event_streams_as_one_row_with_its_rule(houses):
    """The stored row, not its occurrences: an expanded series reached the
    member as one one-off event per occurrence (``<id>@<start>``) and the
    series itself lost its rule."""
    h, c = houses
    eid = await _save_event(
        h,
        start=_NOW - timedelta(days=3),
        rrule="FREQ=WEEKLY;COUNT=5",
        location="Hall",
        summary="choir",
        capacity=20,
    )
    first = await _h_to_c(h, c)
    assert _ids(first, "calendar") == {eid}
    held = await _event_rows(c)
    assert set(held) == {eid}
    assert held[eid]["rrule"] == "FREQ=WEEKLY;COUNT=5"
    assert held[eid]["location"] == "Hall"
    assert held[eid]["capacity"] == 20


async def test_events_of_any_age_stream_and_so_do_their_edits(houses):
    """No window around "now": an event further than ten years either side
    streams on a full session and, once edited, on a periodic one — a full
    and an incremental session agree on what the calendar holds."""
    h, c = houses
    old = await _save_event(h, start=_NOW - timedelta(days=11 * 365), summary="old")
    far = await _save_event(h, start=_NOW + timedelta(days=11 * 365), summary="far")
    series = await _save_event(
        h, start=_NOW - timedelta(days=12 * 365), rrule="FREQ=YEARLY", summary="bday"
    )
    first = await _h_to_c(h, c)
    assert _ids(first, "calendar") == {old, far, series}
    held = await _event_rows(c)
    assert set(held) == {old, far, series}
    assert held[series]["rrule"] == "FREQ=YEARLY"

    _sid, event = await _calendar(h).get_event(old)
    assert await _calendar(h).save_event(
        replace(event, summary="old, edited"), space_id=SPACE
    )
    changed = await _h_to_c(h, c)
    assert _ids(changed, "calendar") == {old}
    assert (await _event_rows(c))[old]["summary"] == "old, edited"


async def test_a_virtual_occurrence_from_an_older_provider_is_not_stored(houses):
    """An older provider still streams a series expanded — the occurrence
    rows (``<id>@<start>``) are views of the series, never rows of their
    own: the receiver skips them."""
    _h, c = houses
    eid = _bound(SPACE_CALENDAR_EVENT_KIND)
    at = _NOW + timedelta(days=1)
    occurrence = {
        "id": f"{eid}@{at.isoformat()}",
        "calendar_id": SPACE,
        "summary": "event",
        "start": at.isoformat(),
        "end": (at + timedelta(hours=1)).isoformat(),
        "created_by": AUTHOR,
        "rrule": "FREQ=DAILY",
    }
    receiver = c[space_sync_receiver_key]
    assert await receiver._dispatch("calendar", SPACE, [occurrence], provider=HOST)
    assert await _event_rows(c) == {}
    # An id that merely contains ``@`` (a legacy peer's ``uid@host``) is a
    # row like any other.
    legacy = {**occurrence, "id": "meeting-42@calendar.example.org"}
    assert await receiver._dispatch("calendar", SPACE, [legacy], provider=HOST)
    assert set(await _event_rows(c)) == {"meeting-42@calendar.example.org"}


# ── Gallery: album state, and a tombstone that overtakes its album ────────


def _gallery(app):
    return app[space_sync_service_key]._exporters["gallery"]._repo


def _photo(album_id: str, n: int) -> GalleryItem:
    return GalleryItem(
        id=_bound(GALLERY_ITEM_KIND),
        album_id=album_id,
        uploaded_by=AUTHOR,
        item_type="photo",
        url=f"api/media/p{n}.webp",
        thumbnail_url=f"api/media/t{n}.webp",
        width=1,
        height=1,
    )


async def _new_album(app, name: str = "Trip") -> str:
    aid = _bound(GALLERY_ALBUM_KIND)
    assert await _gallery(app).create_album_in_space(
        GalleryAlbum(id=aid, space_id=SPACE, owner_user_id=AUTHOR, name=name),
        space_id=SPACE,
    )
    return aid


async def _album_row(app, aid: str) -> dict:
    row = await app[db_key].fetchone(
        "SELECT name, description, item_count FROM gallery_albums WHERE id=?",
        (aid,),
    )
    return dict(row)


def _tombstones_first(frames: list[dict]) -> list[dict]:
    """Apply ``gallery_items_deleted`` before ``gallery`` — what a relay that
    hands the chunks over as separate events may do."""
    first = [f for f in frames if f["resource"] == "gallery_items_deleted"]
    return first + [f for f in frames if f["resource"] != "gallery_items_deleted"]


async def test_a_held_album_follows_the_hosts_edits_and_item_count(houses):
    """A member that missed an upload and an album rename gets both from the
    next periodic session: the item lands AND counts, the album is renamed.
    The album record was insert-only, so neither ever converged — not even
    on the daily full pass."""
    h, c = houses
    aid = await _new_album(h)
    for n in range(2):
        assert (
            await _gallery(h).create_item_in_space(_photo(aid, n), space_id=SPACE)
            is SpaceItemInsert.INSERTED
        )
    await _h_to_c(h, c)
    assert (await _album_row(c, aid))["item_count"] == 2

    assert (
        await _gallery(h).create_item_in_space(_photo(aid, 9), space_id=SPACE)
        is SpaceItemInsert.INSERTED
    )
    assert await _gallery(h).update_album_in_space(
        aid, {"name": "Trip 2026", "description": "sun"}, space_id=SPACE
    )
    await _h_to_c(h, c)
    assert await _album_row(c, aid) == await _album_row(h, aid)
    assert (await _album_row(c, aid))["item_count"] == 3

    # An item delete lowers it once, whatever order the album record and the
    # tombstone are applied in.
    item = _photo(aid, 10)
    assert (
        await _gallery(h).create_item_in_space(item, space_id=SPACE)
        is SpaceItemInsert.INSERTED
    )
    await _h_to_c(h, c)
    assert await _gallery(h).delete_item_in_space(item.id, space_id=SPACE)
    await _h_to_c(h, c, reorder=_tombstones_first)
    assert (await _album_row(c, aid))["item_count"] == 3
    assert (await _album_row(h, aid))["item_count"] == 3
    # Quiet afterwards: re-applying the album record stamps nothing.
    assert not any(_content(await _h_to_c(h, c)).values())


async def test_an_item_tombstone_applied_before_its_album_streams_again(houses):
    """A tombstone for an item C never held needs its album held here (the
    stub's ``album_id`` is a foreign key). Applied before the album — the
    chunks taken out of order — it cannot land yet; the stream must not
    count as clean, or the provider's watermark skips the delete and a
    household that missed it can stream the photo back to C."""
    h, c = houses
    await _baseline(h, c)
    aid = await _new_album(h, "New")
    gone = _photo(aid, 1)
    assert (
        await _gallery(h).create_item_in_space(gone, space_id=SPACE)
        is SpaceItemInsert.INSERTED
    )
    assert await _gallery(h).delete_item_in_space(gone.id, space_id=SPACE)

    first = await _h_to_c(h, c, reorder=_tombstones_first)
    assert _ids(first, "gallery_items_deleted") == {gone.id}
    assert not await _gallery(c).is_item_deleted(gone.id, space_id=SPACE)

    again = await _h_to_c(h, c)
    assert _ids(again, "gallery_items_deleted") == {gone.id}
    assert await _gallery(c).is_item_deleted(gone.id, space_id=SPACE)
    assert not any(_content(await _h_to_c(h, c)).values())


# ── A record whose author's seat has not reached us yet ───────────────────


async def test_a_record_whose_author_is_not_seated_here_yet_streams_again(houses):
    """C (a member household) streams a post by its new member Dora to H
    before the roster gossip seating her reached H. H refuses it — but only
    for now: the stream is unclean, C keeps its watermark, and the next
    periodic session (Dora seated by then) delivers it. Counted clean, the
    post waited for the daily full pass."""
    h, c = houses
    await _c_to_h(h, c)  # C's first stream to H (full): sets C's watermark
    assert not any(_content(await _c_to_h(h, c)).values())
    dora = "u-dora"
    # Dora is C's own: a local user seated in the space there.
    await c[db_key].enqueue(
        "INSERT INTO users(username, user_id, display_name) VALUES(?,?,?)",
        (dora, dora, dora),
    )
    await c[db_key].enqueue(
        "INSERT INTO space_members(space_id, user_id, role) VALUES(?,?,'member')",
        (SPACE, dora),
    )
    pid = mint_owner_bound_id(SPACE_POST_KIND, space_id=SPACE, owner_user_id=dora)
    await _write_post(c, pid, dora, "hello from Dora")

    first = await _c_to_h(h, c)
    assert _ids(first, "posts") == {pid}
    assert await _post_row(h, pid) is None

    await h[db_key].enqueue(
        "INSERT INTO space_remote_members(space_id, instance_id, user_id, role)"
        " VALUES(?,?,?,'member')",
        (SPACE, MEMBER, dora),
    )
    again = await _c_to_h(h, c)
    assert _ids(again, "posts") == {pid}
    assert (await _post_row(h, pid))["content"] == "hello from Dora"


async def test_a_record_refused_by_rule_does_not_hold_the_stream(houses):
    """A user H knows — its own — is a refusal, not a race. Since step 16 the
    record does not even leave C: a member household streams only its own
    people's rows, so nothing is sent, refused, or held."""
    h, c = houses
    await _c_to_h(h, c)
    pid = _pid(AUTHOR)  # H's own user: C may not author for her
    await _write_post(c, pid, AUTHOR, "forged")
    first = await _c_to_h(h, c)
    assert _ids(first, "posts") == set()
    assert await _post_row(h, pid) is None
    assert not any(_content(await _c_to_h(h, c)).values())


# ── A member household's records refused while the space was archived ─────


async def test_records_refused_while_archived_stream_again_after_unarchive(houses):
    """While the space is archived on H (a read-only snapshot), a member
    household's records are refused by rule — the stream stays clean, so its
    watermark advances past them. Lifting the archive drops H's stored echo
    for the space (migration trigger), so C's next periodic stream to H is
    full and delivers them — not the next daily full pass."""
    h, c = houses
    await _c_to_h(h, c)  # C's first stream to H (full): sets C's watermark
    pid = _pid(CORA)
    await _write_post(c, pid, CORA, "written while H was archived")
    h_spaces = h[space_sync_receiver_key]._space_repo
    await h_spaces.set_archived(SPACE, True)
    refused = await _c_to_h(h, c)
    assert _ids(refused, "posts") == {pid}
    assert await _post_row(h, pid) is None
    assert not any(_content(await _c_to_h(h, c)).values())  # clean: skipped

    await h_spaces.set_archived(SPACE, False)
    after = await _c_to_h(h, c)
    assert pid in _ids(after, "posts")
    assert (await _post_row(h, pid))["content"] == "written while H was archived"


async def test_an_older_requester_gets_the_expanded_calendar_and_no_index(houses):
    """v_56 gate: a requester below it drops ``rrule`` from a record and its
    upsert would flatten a series into a one-off event, so it is streamed
    the old record set (occurrences, ±10 years) and unnumbered chunks; at
    v_56 it gets the series row and every chunk carries its index."""
    h, c = houses
    eid = await _save_event(
        h, start=_NOW - timedelta(days=3), rrule="FREQ=DAILY;COUNT=3"
    )
    await h[db_key].enqueue(
        "UPDATE remote_instances SET proto_version=55 WHERE id=?", (MEMBER,)
    )
    wire_frames: list[dict] = []
    old = await _h_to_c(h, c, reorder=lambda f: wire_frames.extend(f) or f)
    ids = _ids(old, "calendar")
    # Every occurrence, the first one included, as an occurrence record —
    # never a record carrying the series' own id, which an older receiver
    # would upsert without its rule.
    assert len(ids) == 3 and all(i.startswith(f"{eid}@") for i in ids)
    # The old record set never lands as rows of their own here (migration
    # 0089's guard / the receiver's skip), whatever an older provider sends.
    assert await _event_rows(c) == {}
    assert all(
        _index(f) is None for f in wire_frames if f["resource"] != SENTINEL_RESOURCE
    )

    await h[db_key].enqueue(
        "UPDATE remote_instances SET proto_version=56 WHERE id=?", (MEMBER,)
    )
    new_frames: list[dict] = []
    new = await _h_to_c(h, c, reorder=lambda f: new_frames.extend(f) or f)
    assert _ids(new, "calendar") == {eid}
    content = [f for f in new_frames if f["resource"] != SENTINEL_RESOURCE]
    assert [_index(f) for f in content] == list(range(len(content)))


def _index(frame: dict):
    return orjson.loads(base64.urlsafe_b64decode(frame["encrypted_payload"])).get(
        "chunk_index"
    )


# ── Held back only for a retry that can come — never for good ─────────────


async def test_the_hosts_system_album_items_are_refused_not_held(houses):
    """Every household mints its own system ("Posts") album, so the host's
    is never stored here and an item naming it can never land: a refusal by
    rule (what the live path does with an item of an album not held), not a
    hold that would keep every stream unclean. The provider no longer
    streams them (they are post mirrors each household rebuilds); this is
    what an older provider's stream gets."""
    h, c = houses
    gallery_c = _gallery(c)
    await gallery_c.create_album(
        GalleryAlbum(
            id="sys-c", space_id=SPACE, owner_user_id=None, name="Posts", is_system=True
        )
    )
    host_album = {
        "kind": "album",
        "id": "sys-h",
        "space_id": SPACE,
        "owner_user_id": None,
        "name": "Posts",
        "is_system": True,
        "item_count": 1,
    }
    item = {
        "kind": "item",
        "id": _bound(GALLERY_ITEM_KIND),
        "album_id": "sys-h",
        "uploaded_by": AUTHOR,
        "item_type": "photo",
        "url": "api/media/x.webp",
        "thumbnail_url": "api/media/tx.webp",
        "width": 1,
        "height": 1,
    }
    receiver = c[space_sync_receiver_key]
    assert await receiver._dispatch("gallery", SPACE, [host_album], provider=HOST)
    assert await receiver._dispatch("gallery", SPACE, [item], provider=HOST)
    tomb = {"id": _bound(GALLERY_ITEM_KIND), "album_id": "sys-h", "uploaded_by": AUTHOR}
    assert await receiver._dispatch(
        "gallery_items_deleted", SPACE, [tomb], provider=HOST
    )
    assert await gallery_c.get_item(item["id"]) is None

    # The provider streams neither the system album's items nor their
    # tombstones.
    gallery_h = _gallery(h)
    await gallery_h.create_album(
        GalleryAlbum(
            id="sys-h", space_id=SPACE, owner_user_id=None, name="Posts", is_system=True
        )
    )
    mirror = replace(_photo("sys-h", 3), id=_bound(GALLERY_ITEM_KIND))
    assert (
        await gallery_h.create_item_in_space(mirror, space_id=SPACE)
        is SpaceItemInsert.INSERTED
    )
    streamed = await _h_to_c(h, c)
    assert mirror.id not in _ids(streamed, "gallery")
    assert await gallery_h.delete_item_in_space(mirror.id, space_id=SPACE)
    assert mirror.id not in _ids(await _h_to_c(h, c), "gallery_items_deleted")


async def test_a_held_album_by_an_unknown_owner_is_refused_not_held(houses):
    """A member household streaming an album this household already holds
    is refused by rule (it only ever adds) — before the owner check, so an
    owner this space no longer knows (they left) cannot hold the stream."""
    h, _c = houses
    aid = mint_owner_bound_id(
        GALLERY_ALBUM_KIND, space_id=SPACE, owner_user_id="u-gone"
    )
    assert await _gallery(h).create_album_in_space(
        GalleryAlbum(id=aid, space_id=SPACE, owner_user_id="u-gone", name="Old"),
        space_id=SPACE,
    )
    record = {
        "kind": "album",
        "id": aid,
        "space_id": SPACE,
        "owner_user_id": "u-gone",
        "name": "Old",
    }
    receiver = h[space_sync_receiver_key]
    assert await receiver._dispatch("gallery", SPACE, [record], provider=MEMBER)


async def test_a_synced_photo_post_shows_in_the_members_posts_album(houses):
    """The system ("Posts") album mirrors every photo shared in the feed —
    a post that reached this household by sync too, not only one that came
    live: each household rebuilds its own from the posts (the provider's
    mirror rows never stream)."""
    h, c = houses
    pid = _pid(AUTHOR)
    post = Post(
        id=pid,
        author=AUTHOR,
        type=PostType.IMAGE,
        created_at=_NOW - timedelta(hours=1),
        content="look",
        image_urls=("api/media/pic.webp",),
    )
    assert await _posts(h).save(SPACE, post) is not None
    await _h_to_c(h, c)
    mirrored = await _gallery(c).list_items_by_source_post(pid)
    # The picture, by the name it takes on c as delivered by h.
    pic = space_direct_media_name(SPACE, HOST, "pic.webp")
    assert [i.url for i in mirrored] == [f"api/media/{pic}"]
    album = await _gallery(c).get_album(mirrored[0].album_id)
    assert album is not None and album.is_system and album.space_id == SPACE
    # Re-applying the post on the next full stream changes nothing.
    await _h_to_c(h, c, mode="initial")
    assert [i.id for i in await _gallery(c).list_items_by_source_post(pid)] == [
        mirrored[0].id
    ]


# ── A stream cut short (the host restarts mid-sync) ───────────────────────


class _CutChannel:
    """The requester's DataChannel: it hands over ``frames`` and then closes
    — the provider went away mid-stream (a restart), the sentinel never
    came."""

    def __init__(self, frames: list[dict]) -> None:
        self._frames = list(frames)

    async def wait_ready(self) -> bool:
        return True

    async def recv_chunk(self) -> bytes:
        if not self._frames:
            raise ConnectionError("DataChannel closed")
        return orjson.dumps(self._frames.pop(0))

    def close(self) -> None:
        pass


async def _has_album(app, aid: str) -> bool:
    row = await app[db_key].fetchone("SELECT 1 FROM gallery_albums WHERE id=?", (aid,))
    return row is not None


async def test_a_first_sync_cut_by_a_host_restart_is_asked_for_again(houses):
    """The share-sheet live test: the host restarted while its first full
    stream to a new member household was on the wire, and that household
    never held the space's album — a photo shared into it later was refused
    there ("album not in space"). The requester saw its DataChannel close
    before the sentinel, took it for the normal end of a stream and asked
    for nothing until its next 30-minute tick. Now a stream cut before its
    sentinel is asked for again within seconds (the deferred-sync retry),
    in the mode it asked for, and the album lands."""
    h, c = houses
    aid = await _new_album(h, "Großeltern")
    assert (
        await _gallery(h).create_item_in_space(_photo(aid, 1), space_id=SPACE)
        is SpaceItemInsert.INSERTED
    )

    # H streams the first (full) session to C …
    sync_id = uuid.uuid4().hex
    wire = _Wire()
    session = SyncSessionRecord(
        sync_id=sync_id,
        space_id=SPACE,
        requester_instance_id=MEMBER,
        provider_instance_id=HOST,
        sync_mode="initial",
        rtc=None,
    )
    session.rtc = wire  # type: ignore[assignment]
    h[federation_service_key]._sync_manager._sessions[sync_id] = session
    await h[space_sync_service_key].stream_initial(session)
    h[federation_service_key]._sync_manager.close_session(sync_id)
    # … and restarts before the gallery leaves: C's channel closes there.
    cut = next(
        i for i, f in enumerate(wire.frames) if f["resource"].startswith("gallery")
    )
    assert cut > 0
    fed = c[federation_service_key]
    fed.record_sync_request(
        sync_id=sync_id,
        space_id=SPACE,
        provider_instance_id=HOST,
        sync_mode="initial",
    )
    record = SyncSessionRecord(
        sync_id=sync_id,
        space_id=SPACE,
        requester_instance_id=fed.own_instance_id,
        provider_instance_id=HOST,
        sync_mode="initial",
        rtc=_CutChannel(wire.frames[:cut]),  # type: ignore[arg-type]
    )
    fed._sync_manager._sessions[sync_id] = record
    deferred: list[SpaceSyncDeferred] = []

    async def _deferred(event: SpaceSyncDeferred) -> None:
        deferred.append(event)

    c[event_bus_key].subscribe(SpaceSyncDeferred, _deferred)
    with patch.object(type(fed), "send_event", new_callable=AsyncMock):
        await fed._watch_requester_rtc(record, HOST)

    # Nothing of the gallery landed and nothing was confirmed either side.
    assert not await _has_album(c, aid)
    assert await _watermark(h, MEMBER) is None
    assert await _applied_seq(c, HOST) is None
    # The cut is noticed: the session is closed and the sync asked again,
    # in the mode the cut stream was asked for.
    assert [(e.space_id, e.provider_instance_id, e.sync_mode) for e in deferred] == [
        (SPACE, HOST, "initial")
    ]
    assert not fed._sync_manager.has_session(sync_id)
    assert c[space_sync_scheduler_key]._deferred_attempts[(SPACE, HOST)] == 1

    # The stream asked again (a fresh session on the restarted host) is full
    # and brings the album and its photo.
    again = await _h_to_c(h, c, mode="initial")
    assert aid in _ids(again, "gallery")
    assert await _has_album(c, aid)
    assert (await _album_row(c, aid))["item_count"] == 1
    assert await _applied_seq(c, HOST) is not None


async def test_a_stream_whose_sentinel_landed_is_not_asked_again(houses):
    """The channel closing after the sentinel is the normal end of a stream:
    nothing is asked again."""
    h, c = houses
    sync_id = uuid.uuid4().hex
    wire = _Wire()
    session = SyncSessionRecord(
        sync_id=sync_id,
        space_id=SPACE,
        requester_instance_id=MEMBER,
        provider_instance_id=HOST,
        sync_mode="initial",
        rtc=None,
    )
    session.rtc = wire  # type: ignore[assignment]
    h[federation_service_key]._sync_manager._sessions[sync_id] = session
    await h[space_sync_service_key].stream_initial(session)
    h[federation_service_key]._sync_manager.close_session(sync_id)
    fed = c[federation_service_key]
    fed.record_sync_request(sync_id=sync_id, space_id=SPACE, provider_instance_id=HOST)
    record = SyncSessionRecord(
        sync_id=sync_id,
        space_id=SPACE,
        requester_instance_id=fed.own_instance_id,
        provider_instance_id=HOST,
        sync_mode="initial",
        rtc=_CutChannel(wire.frames),  # type: ignore[arg-type]
    )
    fed._sync_manager._sessions[sync_id] = record
    deferred: list[SpaceSyncDeferred] = []

    async def _deferred(event: SpaceSyncDeferred) -> None:
        deferred.append(event)

    c[event_bus_key].subscribe(SpaceSyncDeferred, _deferred)
    # The real end-of-stream handler (the fixture delivers completions
    # itself): it answers SPACE_SYNC_COMPLETE and marks the stream ended.
    c[event_bus_key].subscribe(SpaceSyncComplete, fed._on_space_sync_landed)
    with (
        patch.object(type(fed), "send_event", new_callable=AsyncMock),
        patch.object(
            type(fed), "send_with_mesh_fallback", new_callable=AsyncMock
        ) as complete,
    ):
        await fed._watch_requester_rtc(record, HOST)
    assert record.sentinel_landed
    assert [call.kwargs["event_type"] for call in complete.await_args_list] == [
        FederationEventType.SPACE_SYNC_COMPLETE
    ]
    assert deferred == []
    assert await _applied_seq(c, HOST) is not None
