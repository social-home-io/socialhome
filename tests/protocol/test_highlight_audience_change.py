"""Release-blocker protocol tests: changing today's highlight audience.

Marked ``@pytest.mark.security``.

"Change for all of today" (``PATCH /api/highlights/{id}/audience``,
owner decision 1) reuses the events every receiver already applies —
no new event type, no protocol version. Against the real application
wiring of an author household and two receiving households, the rules:

* **Narrowing**: a household that drops out gets ``HIGHLIGHT_DELETED``,
  deletes the highlight and its frames, and is never sent a later frame.
  A household that stays gets ``HIGHLIGHT_CREATED`` re-sent with its own
  (trimmed) slice and re-gates its users — someone no longer picked can't
  read the highlight through any API path.
* **Widening**: only a newly added household gets the day — today's
  frames, nobody else's, no earlier day — and a household already in it
  gets no frame twice.
* Only the author changes the audience, and only today's; a refused
  change sends nothing.
* The per-household trim (#1173) holds after a change, for the re-sent
  envelope and every later frame.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from types import MappingProxyType

import pytest

from socialhome.app import create_app
from socialhome.app_keys import (
    db_key,
    federation_service_key,
    highlight_service_key,
)
from socialhome.auth import sha256_token_hash
from socialhome.config import Config
from socialhome.domain.federation import FederationEvent, FederationEventType
from socialhome.domain.highlight import (
    HighlightAudiencePeerTooOldError,
    HighlightNotTodayError,
)
from socialhome.federation.federation_service import FederationService
from socialhome.repositories.highlight_repo import SqliteHighlightRepo
from socialhome.services.highlight_service import (
    HighlightForbiddenError,
    HighlightNotFoundError,
)

pytestmark = pytest.mark.security

FET = FederationEventType

BOB_HOME = "peer-bob"  # Bob + Bea live here
DORA_HOME = "peer-dora"  # Dora lives here
PEOPLE = {BOB_HOME: ("u-bob", "u-bea"), DORA_HOME: ("u-dora",)}


def _config(tmp_dir, name: str) -> Config:
    root = tmp_dir / name
    root.mkdir()
    return Config(
        data_dir=str(root),
        db_path=str(root / "sh.db"),
        media_path=str(root / "media"),
        apps_path=str(root / "apps"),
        mode="standalone",
        log_level="ERROR",
        db_write_batch_timeout_ms=10,
        platform_options=MappingProxyType(
            {"standalone": MappingProxyType({"external_url": "https://test.example"})},
        ),
    )


async def _seed_peer(
    db, instance_id: str, user_ids: tuple[str, ...], proto_version: int = 70
) -> None:
    await db.enqueue(
        "INSERT INTO remote_instances(id, display_name, remote_identity_pk,"
        " key_self_to_remote, key_remote_to_self, remote_inbox_url,"
        " local_inbox_id, status, source, proto_version)"
        " VALUES(?,?,?,?,?,?,?,?,?,?)",
        (
            instance_id,
            instance_id,
            "00" * 32,
            "k1",
            "k2",
            f"https://{instance_id}/wh",
            f"wh-{instance_id}",
            "confirmed",
            "manual",
            proto_version,
        ),
    )
    for user_id in user_ids:
        await db.enqueue(
            "INSERT INTO remote_users(user_id, instance_id, remote_username,"
            " display_name) VALUES(?,?,?,?)",
            (user_id, instance_id, user_id, user_id),
        )


async def _local_user(db, user_id: str) -> dict:
    """A member of this household with their own API token."""
    await db.enqueue(
        "INSERT INTO users(username, user_id, display_name, state)"
        " VALUES(?,?,?,'active')",
        (user_id, user_id, user_id),
    )
    await db.enqueue(
        "INSERT INTO api_tokens(token_id, user_id, label, token_hash)"
        " VALUES(?,?,'t',?)",
        (f"t-{user_id}", user_id, sha256_token_hash(f"tok-{user_id}")),
    )
    return {"Authorization": f"Bearer tok-{user_id}"}


class _Net:
    """The author household plus two receivers, wired by hand: what the
    author's outbound sends is captured and handed to the receiver's real
    inbound registry, as the §24.11 pipeline would after verify/decrypt."""

    def __init__(self, author, receivers, sent, author_instance) -> None:
        self.author = author
        self.receivers = receivers  # instance id → (app, client, {uid: headers})
        self.sent = sent
        self.author_instance = author_instance

    async def deliver(self) -> list[tuple[str, FederationEventType, dict]]:
        # Events are published in order, off the author's lock: what was
        # decided goes out before the batch is taken.
        await self.author[highlight_service_key].flush_published()
        batch, self.sent[:] = list(self.sent), []
        for to, event_type, payload in batch:
            app = self.receivers[to][0]
            registry = app[federation_service_key]._event_registry
            for handler in registry.handlers_for(event_type):
                await handler(
                    FederationEvent(
                        msg_id="m",
                        event_type=event_type,
                        from_instance=self.author_instance,
                        to_instance=to,
                        timestamp=datetime.now(UTC).isoformat(),
                        payload=payload,
                    )
                )
        return batch

    async def post_frame(self, n: int, kind: str, audience: list[str]):
        return await self.author[highlight_service_key].create_or_append_frame(
            author_user_id="u-anna",
            frame_type="image",
            media_url=f"/api/media/frame-{n}.webp",
            caption_text=f"frame {n}",
            audience_kind=kind,
            audience=audience,
        )

    async def change(self, highlight_id: str, kind: str, audience: list[str]):
        return await self.author[highlight_service_key].change_audience(
            highlight_id=highlight_id,
            actor_user_id="u-anna",
            audience_kind=kind,
            audience=audience,
        )

    async def held(self, home: str, highlight_id: str) -> tuple[int, int]:
        """``(highlight rows, frame rows)`` the receiver stores for it."""
        db = self.receivers[home][0][db_key]
        h = await db.fetchone(
            "SELECT COUNT(*) AS n FROM highlights WHERE id=?", (highlight_id,)
        )
        f = await db.fetchone(
            "SELECT COUNT(*) AS n FROM highlight_frames WHERE highlight_id=?",
            (highlight_id,),
        )
        return int(h["n"]), int(f["n"])


@pytest.fixture
async def net(app_client, tmp_dir, monkeypatch):
    author = create_app(_config(tmp_dir, "anna"))
    await app_client(author)
    adb = author[db_key]
    for user_id in ("u-anna", "u-carl"):
        await _local_user(adb, user_id)
    for instance_id, user_ids in PEOPLE.items():
        await _seed_peer(adb, instance_id, user_ids)
    author_instance = author[federation_service_key].own_instance_id

    receivers = {}
    for home, user_ids in PEOPLE.items():
        app = create_app(_config(tmp_dir, home))
        client = await app_client(app)
        rdb = app[db_key]
        await _seed_peer(rdb, author_instance, ("u-anna",))
        headers = {uid: await _local_user(rdb, uid) for uid in user_ids}
        receivers[home] = (app, client, headers)

    sent: list[tuple[str, FederationEventType, dict]] = []

    async def _capture(self, *, to_instance_id, event_type, payload, **_kw) -> None:
        # Only the author household's sends travel; a receiver's
        # back-channel (views, reactions) is not part of these tests.
        if self is author[federation_service_key]:
            sent.append((to_instance_id, event_type, payload))

    # Slotted service: patch the class (restored after the test).
    monkeypatch.setattr(FederationService, "send_event", _capture)
    return _Net(author, receivers, sent, author_instance)


async def _cannot_read(client, headers: dict, highlight_id: str, frame_id: str) -> None:
    """Every read and frame action answers the unknown-id 404 (the list
    omits it) — the receiver holds nothing this user may see."""
    listed = await client.get("/api/highlights", headers=headers)
    assert listed.status_code == 200
    assert highlight_id not in {r["highlight"]["id"] for r in listed.json()}
    calls = [
        ("get", f"/api/highlights/{highlight_id}", None),
        ("post", f"/api/highlights/frames/{frame_id}/view", {}),
        ("put", f"/api/highlights/frames/{frame_id}/reaction", {"emoji": "🔥"}),
        ("delete", f"/api/highlights/frames/{frame_id}/reaction", None),
        (
            "post",
            f"/api/highlights/frames/{frame_id}/dm-reply",
            {"conversation_id": "c-1", "content": "hi"},
        ),
        ("post", f"/api/highlights/{highlight_id}/share", {"scope": "household"}),
        ("delete", f"/api/highlights/frames/{frame_id}", None),
        ("delete", f"/api/highlights/{highlight_id}", None),
        (
            "patch",
            f"/api/highlights/{highlight_id}/audience",
            {"audience_kind": "all_paired"},
        ),
    ]
    for method, url, body in calls:
        r = await getattr(client, method)(url, json=body, headers=headers)
        assert r.status_code == 404, (method, url, r.status_code)


async def test_narrowing_removes_it_where_households_drop_out(net):
    """All paired → Bob's household: Dora's household deletes the highlight
    and its frames, Dora can't read it anywhere, and frames posted later
    never reach her household."""
    highlight, f1 = await net.post_frame(1, "all_paired", [])
    await net.post_frame(2, "all_paired", [])
    await net.deliver()
    assert await net.held(DORA_HOME, highlight.id) == (1, 2)

    await net.change(highlight.id, "households", [BOB_HOME])
    batch = await net.deliver()
    to_dora = [(ev, p) for to, ev, p in batch if to == DORA_HOME]
    assert [ev for ev, _ in to_dora] == [FET.HIGHLIGHT_DELETED]
    assert "audience" not in to_dora[0][1]
    assert await net.held(DORA_HOME, highlight.id) == (0, 0)
    _, dora_client, dora = net.receivers[DORA_HOME]
    await _cannot_read(dora_client, dora["u-dora"], highlight.id, f1.id)

    # Bob's household keeps the day and reads it.
    assert await net.held(BOB_HOME, highlight.id) == (1, 2)
    _, bob_client, bob = net.receivers[BOB_HOME]
    r = await bob_client.get(f"/api/highlights/{highlight.id}", headers=bob["u-bob"])
    assert r.status_code == 200

    # A later frame goes to Bob's household only.
    await net.post_frame(3, "households", [BOB_HOME])
    later = await net.deliver()
    assert {to for to, _, _ in later} == {BOB_HOME}
    assert await net.held(DORA_HOME, highlight.id) == (0, 0)
    assert await net.held(BOB_HOME, highlight.id) == (1, 3)


async def test_narrowing_people_regates_a_household_that_stays(net):
    """Bob + Bea + Dora → Bea: Bob's household stays (Bea) and learns only
    Bea; Bob loses it on every API path; Dora's household drops out."""
    highlight, f1 = await net.post_frame(1, "users", ["u-bob", "u-bea", "u-dora"])
    await net.deliver()
    await net.change(highlight.id, "users", ["u-bea", "u-carl"])
    batch = await net.deliver()
    assert {(to, ev) for to, ev, _ in batch} == {
        (BOB_HOME, FET.HIGHLIGHT_CREATED),
        (DORA_HOME, FET.HIGHLIGHT_DELETED),
    }
    resent = next(p for to, _, p in batch if to == BOB_HOME)
    assert resent["audience"] == ["u-bea"]

    _, bob_client, headers = net.receivers[BOB_HOME]
    r = await bob_client.get(
        f"/api/highlights/{highlight.id}", headers=headers["u-bea"]
    )
    assert r.status_code == 200
    await _cannot_read(bob_client, headers["u-bob"], highlight.id, f1.id)
    _, dora_client, dora = net.receivers[DORA_HOME]
    await _cannot_read(dora_client, dora["u-dora"], highlight.id, f1.id)


async def test_widening_sends_todays_frames_only_to_new_households(net):
    """Bob's household → all paired: Dora's household gets today's frames
    (nothing from yesterday) and Bob's household gets no frame twice."""
    old, _ = await net.post_frame(0, "households", [BOB_HOME])
    await net.deliver()
    yesterday = (datetime.now(UTC) - timedelta(days=1)).strftime("%Y-%m-%d")
    for db in (net.author[db_key], net.receivers[BOB_HOME][0][db_key]):
        await db.enqueue(
            "UPDATE highlights SET highlight_date=? WHERE id=?", (yesterday, old.id)
        )

    highlight, _ = await net.post_frame(1, "households", [BOB_HOME])
    await net.post_frame(2, "households", [BOB_HOME])
    await net.post_frame(3, "households", [BOB_HOME])
    await net.deliver()
    assert await net.held(DORA_HOME, highlight.id) == (0, 0)

    await net.change(highlight.id, "all_paired", [])
    batch = await net.deliver()
    assert all(p["highlight_id"] == highlight.id for _, _, p in batch)
    to_dora = [(ev, p) for to, ev, p in batch if to == DORA_HOME]
    assert [ev for ev, _ in to_dora] == [
        FET.HIGHLIGHT_CREATED,
        FET.HIGHLIGHT_FRAME_APPENDED,
        FET.HIGHLIGHT_FRAME_APPENDED,
    ]
    assert [p["caption_text"] for _, p in to_dora] == ["frame 1", "frame 2", "frame 3"]
    to_bob = [ev for to, ev, _ in batch if to == BOB_HOME]
    assert to_bob == [FET.HIGHLIGHT_CREATED]  # the row again, not the day
    assert await net.held(DORA_HOME, highlight.id) == (1, 3)
    assert await net.held(DORA_HOME, old.id) == (0, 0)
    _, dora_client, dora = net.receivers[DORA_HOME]
    r = await dora_client.get(f"/api/highlights/{highlight.id}", headers=dora["u-dora"])
    assert r.status_code == 200
    assert [f["sequence"] for f in r.json()["frames"]] == [1, 2, 3]


async def test_a_refused_change_sends_nothing(net):
    """A housemate who reads it can't change it; an earlier day can't be
    changed — and neither attempt sends anything."""
    highlight, _ = await net.post_frame(1, "users", ["u-carl", "u-bob"])
    await net.deliver()
    with pytest.raises(HighlightForbiddenError):
        await net.author[highlight_service_key].change_audience(
            highlight_id=highlight.id,
            actor_user_id="u-carl",
            audience_kind="all_paired",
            audience=[],
        )
    with pytest.raises(HighlightNotFoundError):
        await net.author[highlight_service_key].change_audience(
            highlight_id=highlight.id,
            actor_user_id="u-dora",
            audience_kind="all_paired",
            audience=[],
        )
    yesterday = (datetime.now(UTC) - timedelta(days=1)).strftime("%Y-%m-%d")
    await net.author[db_key].enqueue(
        "UPDATE highlights SET highlight_date=? WHERE id=?", (yesterday, highlight.id)
    )
    with pytest.raises(HighlightNotTodayError):
        await net.change(highlight.id, "all_paired", [])
    assert net.sent == []
    assert await net.held(DORA_HOME, highlight.id) == (0, 0)


async def test_the_per_household_trim_holds_after_a_change(net):
    """After a change, each household still learns only its own picks —
    in the re-sent envelope, the day sent to a new household and every
    later frame."""
    highlight, _ = await net.post_frame(1, "users", ["u-bob", "u-carl"])
    await net.deliver()
    await net.change(highlight.id, "users", ["u-bea", "u-bob", "u-dora", "u-carl"])
    await net.post_frame(2, "users", ["u-bea", "u-bob", "u-dora", "u-carl"])
    sent = list(net.sent)
    await net.deliver()
    frame_events = (FET.HIGHLIGHT_CREATED, FET.HIGHLIGHT_FRAME_APPENDED)
    seen = {to for to, ev, _ in sent if ev in frame_events}
    assert seen == {BOB_HOME, DORA_HOME}
    for to, ev, payload in sent:
        if ev in frame_events:
            assert sorted(payload["audience"]) == sorted(PEOPLE[to]), (to, payload)
    assert "u-carl" not in str([p for _, _, p in sent])


# ── Adversarial review of #1191: races and stale envelopes ──────────────


async def test_a_stale_frame_after_narrowing_does_not_resurrect_it(net):
    """A frame envelope sent before the change — held in the outbox while
    Dora's household was offline — lands after ``HIGHLIGHT_DELETED``: the
    receiver remembers the removal and refuses it."""
    highlight, _ = await net.post_frame(1, "all_paired", [])
    await net.deliver()
    await net.post_frame(2, "all_paired", [])
    stale = [s for s in net.sent if s[0] == DORA_HOME]  # queued, not delivered
    net.sent[:] = [s for s in net.sent if s[0] != DORA_HOME]
    await net.deliver()
    await net.change(highlight.id, "households", [BOB_HOME])
    await net.deliver()
    assert await net.held(DORA_HOME, highlight.id) == (0, 0)
    net.sent.extend(stale)  # an outbox retry, ordered by next_attempt_at only
    await net.deliver()
    assert await net.held(DORA_HOME, highlight.id) == (0, 0)
    _, dora_client, dora = net.receivers[DORA_HOME]
    r = await dora_client.get(f"/api/highlights/{highlight.id}", headers=dora["u-dora"])
    assert r.status_code == 404


async def test_a_stale_first_frame_after_narrowing_does_not_resurrect_it(net):
    """The same for a ``HIGHLIGHT_CREATED`` that never left the outbox."""
    highlight, _ = await net.post_frame(1, "all_paired", [])
    stale = [s for s in net.sent if s[0] == DORA_HOME]
    net.sent[:] = [s for s in net.sent if s[0] != DORA_HOME]
    await net.deliver()
    await net.change(highlight.id, "households", [BOB_HOME])
    await net.deliver()
    net.sent.extend(stale)
    await net.deliver()
    assert await net.held(DORA_HOME, highlight.id) == (0, 0)


async def test_widening_again_after_a_removal_reaches_the_household(net):
    """A removal is remembered only against older envelopes: widening
    again later gives Dora's household the day once more."""
    highlight, _ = await net.post_frame(1, "all_paired", [])
    await net.deliver()
    await net.change(highlight.id, "households", [BOB_HOME])
    await net.deliver()
    await net.change(highlight.id, "all_paired", [])
    await net.deliver()
    assert await net.held(DORA_HOME, highlight.id) == (1, 1)
    await net.post_frame(2, "all_paired", [])
    await net.deliver()
    assert await net.held(DORA_HOME, highlight.id) == (1, 2)


async def test_a_stale_resent_slice_does_not_roll_the_audience_back(net):
    """Bob + Bea → Bea → Bob + Bea → Bea: the second re-sent envelope is
    delivered before the first; the older slice must not win."""
    highlight, _ = await net.post_frame(1, "users", ["u-bob", "u-bea"])
    await net.deliver()
    await net.change(highlight.id, "users", ["u-bea"])
    older = list(net.sent)
    net.sent.clear()
    await net.change(highlight.id, "users", ["u-bob", "u-bea"])
    await net.change(highlight.id, "users", ["u-bea"])
    await net.deliver()
    net.sent.extend(older)  # an older re-send, delivered last
    await net.change(highlight.id, "users", ["u-bea"])  # no-op, sends nothing
    await net.deliver()
    _, bob_client, headers = net.receivers[BOB_HOME]
    r = await bob_client.get(
        f"/api/highlights/{highlight.id}", headers=headers["u-bob"]
    )
    assert r.status_code == 404
    net.sent.clear()
    # Same with the newest slice delivered first and an older, wider one after.
    await net.change(highlight.id, "users", ["u-bob", "u-bea"])
    wider = list(net.sent)
    net.sent.clear()
    await net.change(highlight.id, "users", ["u-bea"])
    await net.deliver()
    net.sent.extend(wider)
    await net.deliver()
    r = await bob_client.get(
        f"/api/highlights/{highlight.id}", headers=headers["u-bob"]
    )
    assert r.status_code == 404


async def test_a_frame_racing_a_narrowing_skips_the_dropped_household(net, monkeypatch):
    """The audience changes while a frame is being appended: the frame is
    addressed with the audience it is stored under, never a stale one."""
    highlight, _ = await net.post_frame(1, "all_paired", [])
    await net.deliver()
    orig = SqliteHighlightRepo.append_frame
    fired: dict[str, asyncio.Task] = {}

    async def racing(self, **kw):
        if not fired:
            fired["x"] = asyncio.create_task(
                net.change(highlight.id, "households", [BOB_HOME])
            )
            await asyncio.sleep(0.05)
        return await orig(self, **kw)

    monkeypatch.setattr(SqliteHighlightRepo, "append_frame", racing)
    await net.post_frame(2, "all_paired", [])
    await fired["x"]
    await net.deliver()
    assert await net.held(DORA_HOME, highlight.id) == (0, 0)
    assert await net.held(BOB_HOME, highlight.id) == (1, 2)


async def test_a_frame_racing_a_widening_reaches_the_new_household(net, monkeypatch):
    highlight, _ = await net.post_frame(1, "households", [BOB_HOME])
    await net.deliver()
    orig = SqliteHighlightRepo.append_frame
    fired: dict[str, asyncio.Task] = {}

    async def racing(self, **kw):
        if not fired:
            fired["x"] = asyncio.create_task(net.change(highlight.id, "all_paired", []))
            await asyncio.sleep(0.05)
        return await orig(self, **kw)

    monkeypatch.setattr(SqliteHighlightRepo, "append_frame", racing)
    await net.post_frame(2, "households", [BOB_HOME])
    await fired["x"]
    await net.deliver()
    assert await net.held(DORA_HOME, highlight.id) == (1, 2)


async def test_a_narrowing_waits_for_a_household_below_v70(net):
    """Dora's household is on v_69: it would apply a removal but keep no
    record of it, so a frame still on its way would bring the highlight
    back. Widening to it is sent as to anyone; taking it away again is
    refused (nothing stored, nothing sent)."""
    await net.author[db_key].enqueue(
        "UPDATE remote_instances SET proto_version=69 WHERE id=?", (DORA_HOME,)
    )
    highlight, _ = await net.post_frame(1, "households", [BOB_HOME])
    await net.deliver()
    await net.change(highlight.id, "all_paired", [])
    await net.deliver()
    assert await net.held(DORA_HOME, highlight.id) == (1, 1)

    with pytest.raises(HighlightAudiencePeerTooOldError):
        await net.change(highlight.id, "households", [BOB_HOME])
    assert net.sent == []
    stored = await net.author[highlight_service_key]._highlights.get_highlight(
        highlight.id
    )
    assert stored.audience_kind.value == "all_paired"

    # A change that takes nobody from Dora's household still goes ahead.
    await net.change(highlight.id, "households", [BOB_HOME, DORA_HOME])
    await net.deliver()
    assert await net.held(DORA_HOME, highlight.id) == (1, 1)


async def test_an_id_stamped_for_another_author_is_refused(net):
    """A stamp outlives the highlight row, so it binds the id to its author
    like the row did: an envelope naming that id for anyone else lands
    nothing."""
    dora_db = net.receivers[DORA_HOME][0][db_key]
    highlight, _ = await net.post_frame(1, "all_paired", [])
    await dora_db.enqueue(
        "INSERT INTO highlight_stamps(highlight_id, author_user_id, removed_at,"
        " expires_at) VALUES(?, 'u-someone-else', '2000-01-01T00:00:00+00:00',"
        " '2999-01-01T00:00:00+00:00')",
        (highlight.id,),
    )
    await net.deliver()
    assert await net.held(DORA_HOME, highlight.id) == (0, 0)
    assert await net.held(BOB_HOME, highlight.id) == (1, 1)


# ── F15: a slow household never holds up the author ──────────────────────


async def test_a_slow_household_does_not_hold_up_the_next_frame_or_change(
    net, monkeypatch
):
    """Dora's household doesn't answer: the direct send of frame 1 to it
    hangs (as before the outbox fallback, ~10 s per household). The
    author's next frame and an audience change are stored and return at
    once; the envelopes still go out in order — Dora's household gets the
    frames, then the removal, and holds nothing."""
    dora_answers = asyncio.Event()
    sent = net.sent

    async def _slow(self, *, to_instance_id, event_type, payload, **_kw) -> None:
        if self is not net.author[federation_service_key]:
            return
        if to_instance_id == DORA_HOME:
            await dora_answers.wait()
        sent.append((to_instance_id, event_type, payload))

    monkeypatch.setattr(FederationService, "send_event", _slow)
    first = asyncio.create_task(net.post_frame(1, "all_paired", []))
    await asyncio.sleep(0.05)
    highlight, _ = await asyncio.wait_for(net.post_frame(2, "all_paired", []), 2)
    await asyncio.wait_for(net.change(highlight.id, "households", [BOB_HOME]), 2)
    assert [ev for to, ev, _ in sent if to == DORA_HOME] == []

    dora_answers.set()
    await first
    batch = await net.deliver()
    assert [ev for to, ev, _ in batch if to == DORA_HOME] == [
        FET.HIGHLIGHT_CREATED,
        FET.HIGHLIGHT_FRAME_APPENDED,
        FET.HIGHLIGHT_DELETED,
    ]
    assert await net.held(DORA_HOME, highlight.id) == (0, 0)
    assert await net.held(BOB_HOME, highlight.id) == (1, 2)
