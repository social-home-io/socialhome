"""Tests for DataExportService (§25.8.7)."""

from __future__ import annotations

import json
import re
import sqlite3

import pytest

from socialhome.crypto import (
    derive_instance_id,
    generate_identity_keypair,
)
from socialhome.db.database import AsyncDatabase
from socialhome.db.migrations import run_migrations
from socialhome.domain.errors import NotFoundError
from socialhome.services.data_export_service import (
    EXPORTABLE_QUERIES,
    NOT_IN_USER_EXPORT,
    DataExport,
    DataExportService,
)


@pytest.fixture
async def env(tmp_dir):
    kp = generate_identity_keypair()
    iid = derive_instance_id(kp.public_key)
    db = AsyncDatabase(tmp_dir / "t.db", batch_timeout_ms=10)
    await db.startup()
    await db.enqueue(
        "INSERT INTO instance_identity(instance_id, identity_private_key,"
        " identity_public_key, routing_secret) VALUES(?,?,?,?)",
        (iid, kp.private_key.hex(), kp.public_key.hex(), "aa" * 32),
    )
    for username, uid in [("alice", "alice-id"), ("bob", "bob-id")]:
        await db.enqueue(
            "INSERT INTO users(username, user_id, display_name) VALUES(?,?,?)",
            (username, uid, username.title()),
        )
    yield db, DataExportService(db)
    await db.shutdown()


# ─── Empty user export ───────────────────────────────────────────────────


async def test_export_only_returns_users_row_when_no_other_data(env):
    _, svc = env
    out = await svc.export_for_user("alice-id")
    assert isinstance(out, DataExport)
    assert out.user_id == "alice-id"
    assert "users" in out.tables
    assert len(out.tables["users"]) == 1


# ─── Includes authored content ──────────────────────────────────────────


async def test_export_includes_user_authored_posts(env):
    db, svc = env
    await db.enqueue(
        "INSERT INTO feed_posts(id, author, type, content) VALUES(?, ?, 'text', ?)",
        ("p1", "alice-id", "hello"),
    )
    await db.enqueue(
        "INSERT INTO feed_posts(id, author, type, content) VALUES(?, ?, 'text', ?)",
        ("p2", "bob-id", "bobs post"),
    )
    out = await svc.export_for_user("alice-id")
    assert "feed_posts" in out.tables
    posts = out.tables["feed_posts"]
    assert len(posts) == 1
    assert posts[0]["id"] == "p1"


async def test_export_excludes_other_users_data(env):
    db, svc = env
    await db.enqueue(
        "INSERT INTO feed_posts(id, author, type, content) VALUES(?, ?, 'text', ?)",
        ("p1", "bob-id", "not for alice"),
    )
    out = await svc.export_for_user("alice-id")
    assert "feed_posts" not in out.tables


# ─── Two-condition WHERE (e.g. call_sessions) ────────────────────────────


async def test_export_handles_two_param_clauses(env):
    db, svc = env
    await db.enqueue(
        "INSERT INTO call_sessions(id, initiator_user_id, callee_user_id, call_type)"
        " VALUES('c1', 'alice-id', 'bob-id', 'audio')",
    )
    await db.enqueue(
        "INSERT INTO call_sessions(id, initiator_user_id, callee_user_id, call_type)"
        " VALUES('c2', 'bob-id', 'alice-id', 'video')",
    )
    out = await svc.export_for_user("alice-id")
    assert "call_sessions" in out.tables
    assert len(out.tables["call_sessions"]) == 2


def test_dropped_contact_request_table_is_not_exported():
    """Migration 0132 dropped ``dm_contact_requests``; the export no longer
    names it, so no export queries a table that is gone."""
    assert "dm_contact_requests" not in {t for t, _ in EXPORTABLE_QUERIES}


# ─── A broken query fails loudly ────────────────────────────────────────


async def test_export_fails_loudly_on_a_table_that_doesnt_exist(env, monkeypatch):
    """A query the schema can't run is an error, never a silent gap: the
    old skip hid that ``feed_comments`` / ``calendar_rsvps`` don't exist and
    that ``pages`` / ``polls`` / ``poll_votes`` queried missing columns."""
    _, svc = env
    monkeypatch.setattr(
        "socialhome.services.data_export_service.EXPORTABLE_QUERIES",
        (("definitely_not_a_table", "WHERE x = ?"),) + EXPORTABLE_QUERIES,
    )
    with pytest.raises(sqlite3.OperationalError):
        await svc.export_for_user("alice-id")


# ─── Schema guards: the lists can't drift from the schema ───────────────


@pytest.fixture(scope="module")
def schema():
    conn = sqlite3.connect(":memory:")
    run_migrations(conn)
    yield conn
    conn.close()


def _tables(conn: sqlite3.Connection) -> set[str]:
    return {
        r[0]
        for r in conn.execute(
            "SELECT name FROM sqlite_master"
            " WHERE type='table' AND name NOT LIKE 'sqlite_%'"
        )
    }


def test_every_export_query_runs_against_the_schema(schema):
    for table, where in EXPORTABLE_QUERIES:
        schema.execute(f"SELECT * FROM {table} {where}", ("x",) * where.count("?"))


#: A column that names a person — the subject's rows are found through one.
_PERSON_COLUMN = re.compile(
    r"(^|_)(user_id|username|author|created_by|uploaded_by|submitted_by)$"
    r"|_user_id$|_user$|_by$"
)


def test_every_table_about_a_person_is_exported_or_left_out_on_purpose(schema):
    """A new table with a person column goes in ``EXPORTABLE_QUERIES`` or
    ``NOT_IN_USER_EXPORT`` (with its reason) — never left out by accident."""
    exported = {t for t, _ in EXPORTABLE_QUERIES}
    missing = (
        {
            t
            for t in _tables(schema)
            if any(
                _PERSON_COLUMN.search(r[1])
                for r in schema.execute(f"PRAGMA table_info({t})")
            )
        }
        - exported
        - set(NOT_IN_USER_EXPORT)
    )
    assert missing == set()


def test_left_out_tables_exist_and_are_not_exported(schema):
    assert set(NOT_IN_USER_EXPORT) - _tables(schema) == set()
    assert set(NOT_IN_USER_EXPORT) & {t for t, _ in EXPORTABLE_QUERIES} == set()
    assert all(reason.strip() for reason in NOT_IN_USER_EXPORT.values())


# ─── export_to_bytes ────────────────────────────────────────────────────


async def test_export_to_bytes_is_valid_json(env):
    _, svc = env
    blob = await svc.export_to_bytes("alice-id")
    parsed = json.loads(blob.decode("utf-8"))
    assert parsed["user_id"] == "alice-id"
    assert "exported_at" in parsed
    assert "tables" in parsed


# ─── Coverage of EXPORTABLE_QUERIES ─────────────────────────────────────


def test_exportable_queries_cover_user_facing_surfaces():
    """Smoke check: the allowlist mentions the major surfaces."""
    names = {t for t, _ in EXPORTABLE_QUERIES}
    for required in (
        "users",
        "feed_posts",
        "post_comments",
        "calendar_event_rsvps",
        "space_calendar_rsvps",
        "space_calendar_rsvp_reminders",
        "poll_votes",
        "space_poll_votes",
        "conversation_messages",
        "tasks",
        "timetables",
        "space_timetables",
        "calendar_events",
        "gallery_albums",
        "gallery_items",
        "notifications",
        "push_subscriptions",
    ):
        assert required in names


# ─── Shopping list items ────────────────────────────────────────────────


async def test_export_includes_shopping_items_created_by_user(env):
    """Shopping items are linked to a user by ``created_by`` (not added_by)."""
    db, svc = env
    await db.enqueue(
        "INSERT INTO shopping_list_items(id, text, created_by, store)"
        " VALUES('i1', 'bread', 'alice-id', 'Bakery')",
    )
    await db.enqueue(
        "INSERT INTO shopping_list_items(id, text, created_by)"
        " VALUES('i2', 'milk', 'bob-id')",
    )
    out = await svc.export_for_user("alice-id")
    assert "shopping_list_items" in out.tables
    items = out.tables["shopping_list_items"]
    assert [i["id"] for i in items] == ["i1"]


async def test_export_includes_timetables_created_by_user(env):
    db, svc = env
    for tid, owner in (("tt1", "alice-id"), ("tt2", "bob-id")):
        await db.enqueue(
            "INSERT INTO timetables(id, name, created_by) VALUES(?, ?, ?)",
            (tid, f"TT {tid}", owner),
        )
    out = await svc.export_for_user("alice-id")
    assert [t["id"] for t in out.tables["timetables"]] == ["tt1"]


# ─── Space moderation queue (§4.3) ─────────────────────────────────────


async def test_export_includes_own_moderation_submissions_only(env):
    """The subject's own queued items (any status) are theirs to export;
    another member's submissions in the same space are not."""
    db, svc = env
    await db.enqueue(
        "INSERT INTO spaces(id, name, owner_instance_id, owner_username,"
        " identity_public_key) VALUES('sp', 'S', 'i', 'alice', 'aa')"
    )
    for item_id, who, status in (
        ("m1", "alice-id", "pending"),
        ("m2", "alice-id", "rejected"),
        ("m3", "bob-id", "pending"),
    ):
        await db.enqueue(
            "INSERT INTO space_moderation_queue(id, space_id, feature, action,"
            " submitted_by, payload_json, current_snapshot, reviewed_by,"
            " expires_at, status)"
            " VALUES(?, 'sp', 'posts', 'create', ?, ?, '{\"content\": \"theirs\"}',"
            " 'uid-mod', '2099-01-01', ?)",
            (item_id, who, '{"content": "' + item_id + '"}', status),
        )
    out = await svc.export_for_user("alice-id")
    rows = out.tables["space_moderation_queue"]
    assert sorted(r["id"] for r in rows) == ["m1", "m2"]
    assert {r["status"] for r in rows} == {"pending", "rejected"}
    # Their own words stay; somebody else's (the edited item's snapshot)
    # and the moderator's id do not.
    assert all("payload_json" in r for r in rows)
    assert all("current_snapshot" not in r and "reviewed_by" not in r for r in rows)
    bob = await svc.export_for_user("bob-id")
    assert [r["id"] for r in bob.tables["space_moderation_queue"]] == ["m3"]


# ─── Tombstones (migration 0085) are not the subject's content ──────────


async def test_export_leaves_out_deleted_stickies_and_gallery_rows(env):
    db, svc = env
    await db.enqueue(
        "INSERT INTO spaces(id, name, owner_instance_id, owner_username,"
        " identity_public_key) VALUES('sp','S','h','alice','ab')"
    )
    for sid, deleted in (("st-live", None), ("st-gone", "2026-01-01 00:00:00")):
        await db.enqueue(
            "INSERT INTO stickies(id, space_id, author, content, deleted_at)"
            " VALUES(?, 'sp', 'alice-id', 'x', ?)",
            (sid, deleted),
        )
    for aid, deleted in (("al-live", None), ("al-gone", "2026-01-01 00:00:00")):
        await db.enqueue(
            "INSERT INTO gallery_albums(id, space_id, owner_user_id, name,"
            " deleted_at) VALUES(?, 'sp', 'alice-id', 'A', ?)",
            (aid, deleted),
        )
    for iid, deleted in (("it-live", None), ("it-gone", "2026-01-01 00:00:00")):
        await db.enqueue(
            "INSERT INTO gallery_items(id, album_id, uploaded_by, item_type,"
            " filename, thumbnail_filename, width, height, deleted_at)"
            " VALUES(?, 'al-live', 'alice-id', 'photo', 'f', 't', 1, 1, ?)",
            (iid, deleted),
        )
    out = await svc.export_for_user("alice-id")
    assert [r["id"] for r in out.tables["stickies"]] == ["st-live"]
    assert [r["id"] for r in out.tables["gallery_albums"]] == ["al-live"]
    assert [r["id"] for r in out.tables["gallery_items"]] == ["it-live"]


# ─── Saved moments (decision 6b) ───────────────────────────────────────


async def test_export_includes_the_users_moment_saves_only(env):
    """Which moments a person saved (ids + when) is theirs to export; the
    moments themselves are other people's and stay out."""
    db, svc = env
    await db.enqueue(
        "INSERT INTO moments(id, author_user_id, content, origin_instance_id,"
        " expires_at) VALUES('m1', 'u-peer', 'hi', 'peer', datetime('now', '+1 day'))"
    )
    for uid in ("alice-id", "bob-id"):
        await db.enqueue(
            "INSERT INTO moment_saves(user_id, moment_id, saved_at)"
            " VALUES(?, 'm1', '2026-10-25T10:00:00+00:00')",
            (uid,),
        )
    out = await svc.export_for_user("alice-id")
    assert out.tables["moment_saves"] == [
        {
            "user_id": "alice-id",
            "moment_id": "m1",
            "saved_at": "2026-10-25T10:00:00+00:00",
        }
    ]
    assert "moments" not in out.tables


async def test_export_includes_the_sellers_own_listing_faq_only(env):
    """A listing's questions and answers (v_75) are the seller's words;
    another seller's, and removal markers (no words), are left out."""
    db, svc = env
    await db.enqueue(
        "INSERT INTO spaces(id, name, owner_instance_id, owner_username,"
        " identity_public_key) VALUES('sp','S','host','alice','ab')"
    )
    for pid, seller in (("l-alice", "alice-id"), ("l-bob", "bob-id")):
        await db.enqueue(
            "INSERT INTO space_posts(id, space_id, author, type, content)"
            " VALUES(?, 'sp', ?, 'bazaar', 'x')",
            (pid, seller),
        )
        await db.enqueue(
            "INSERT INTO bazaar_listings(post_id, space_id, seller_user_id, mode,"
            " title, end_time, currency) VALUES(?, 'sp', ?, 'fixed', 'T',"
            " '2099-01-01T00:00:00+00:00', 'EUR')",
            (pid, seller),
        )
    for pid, eid, removed in (
        ("l-alice", "e1", 0),
        ("l-alice", "e2", 1),
        ("l-bob", "e3", 0),
    ):
        await db.enqueue(
            "INSERT INTO bazaar_listing_faq(listing_post_id, entry_id, question,"
            " answer, rev, removed) VALUES(?, ?, 'Q', 'A', 1, ?)",
            (pid, eid, removed),
        )
    out = await svc.export_for_user("alice-id")
    assert [r["entry_id"] for r in out.tables["bazaar_listing_faq"]] == ["e1"]


async def test_someone_elses_export_leaves_out_private_albums(env):
    """Gallery D7: an admin's export of Alice never carries her private
    album, its photos or the notification rows that name it; her own
    export (and an album open to everyone) keeps them."""
    db, svc = env
    await db.enqueue(
        "INSERT INTO gallery_albums(id, name, owner_user_id, audience)"
        " VALUES('priv', 'Gifts', 'alice-id', 'chosen'),"
        " ('open', 'Summer', 'alice-id', 'everyone')"
    )
    for iid, album in (("i1", "priv"), ("i2", "open")):
        await db.enqueue(
            "INSERT INTO gallery_items(id, album_id, uploaded_by, item_type,"
            " filename, thumbnail_filename, width, height)"
            " VALUES(?, ?, 'alice-id', 'photo', ?, ?, 1, 1)",
            (iid, album, f"{iid}.webp", f"{iid}t.webp"),
        )
    await db.enqueue(
        "INSERT INTO notifications(id, user_id, type, title, link_url, object_key)"
        " VALUES('n1', 'alice-id', 'gallery_album_trashed', 'x', '/gallery/trash',"
        " 'gallery_album_trashed:priv'),"
        " ('n2', 'alice-id', 'gallery_added', 'y', '/gallery/albums/open', NULL),"
        " ('n3', 'alice-id', 'post_created', 'priv', NULL, NULL)"
    )
    other = await svc.export_for_user("alice-id", viewer_user_id="bob-id")
    assert [a["id"] for a in other.tables["gallery_albums"]] == ["open"]
    assert [i["id"] for i in other.tables["gallery_items"]] == ["i2"]
    assert sorted(n["id"] for n in other.tables["notifications"]) == ["n2", "n3"]
    own = await svc.export_for_user("alice-id", viewer_user_id="alice-id")
    assert sorted(a["id"] for a in own.tables["gallery_albums"]) == ["open", "priv"]
    assert len(own.tables["notifications"]) == 3
    # Bob chosen for it: then he sees it in the export too.
    await db.enqueue(
        "INSERT INTO gallery_album_audience(album_id, user_id) VALUES('priv', 'bob-id')"
    )
    chosen = await svc.export_for_user("alice-id", viewer_user_id="bob-id")
    assert len(chosen.tables["gallery_albums"]) == 2


async def test_export_brings_the_subjects_rsvps_comments_polls_and_pages(env):
    """The tables the old list misnamed (``feed_comments``,
    ``calendar_rsvps``) or queried through missing columns (``pages.author``,
    ``polls.author``, ``poll_votes.user_id``) now come through — the
    subject's rows only."""
    db, svc = env
    seed = [
        (
            "INSERT INTO feed_posts(id, author, type, content)"
            " VALUES('p1', 'alice-id', 'poll', 'q'), ('p2', 'bob-id', 'poll', 'q')"
        ),
        (
            "INSERT INTO post_comments(id, post_id, author, type, content)"
            " VALUES('c1', 'p2', 'alice-id', 'text', 'mine'),"
            " ('c2', 'p1', 'bob-id', 'text', 'his')"
        ),
        "INSERT INTO polls(post_id, question) VALUES('p1', 'Pizza?'), ('p2', 'Pasta?')",
        (
            "INSERT INTO poll_options(id, post_id, text, position)"
            " VALUES('o1', 'p1', 'yes', 0), ('o2', 'p2', 'yes', 0)"
        ),
        (
            "INSERT INTO poll_votes(option_id, voter_user_id)"
            " VALUES('o2', 'alice-id'), ('o1', 'bob-id')"
        ),
        (
            "INSERT INTO pages(id, title, content, created_by)"
            " VALUES('pg1', 'Mine', 'x', 'alice-id'), ('pg2', 'His', 'y', 'bob-id')"
        ),
        (
            "INSERT INTO calendars(id, name, owner_username)"
            " VALUES('cal1', 'Home', 'alice')"
        ),
        (
            "INSERT INTO calendar_events(id, calendar_id, summary, start_dt,"
            " end_dt, created_by) VALUES('e1', 'cal1', 'Dinner',"
            " '2026-12-01T18:00:00+00:00', '2026-12-01T19:00:00+00:00', 'bob-id')"
        ),
        (
            "INSERT INTO calendar_event_rsvps(event_id, user_id, occurrence_at,"
            " status) VALUES('e1', 'alice-id', '2026-12-01T18:00:00+00:00',"
            " 'accepted'), ('e1', 'bob-id', '2026-12-01T18:00:00+00:00',"
            " 'declined')"
        ),
        (
            "INSERT INTO space_calendar_rsvps(event_id, user_id, occurrence_at,"
            " status) VALUES('se1', 'alice-id', '2026-12-02T18:00:00+00:00',"
            " 'going'), ('se1', 'bob-id', '2026-12-02T18:00:00+00:00', 'going')"
        ),
    ]
    for sql in seed:
        await db.enqueue(sql)
    out = await svc.export_for_user("alice-id")
    t = out.tables
    assert [r["id"] for r in t["post_comments"]] == ["c1"]
    assert [r["post_id"] for r in t["polls"]] == ["p1"]
    assert [r["option_id"] for r in t["poll_votes"]] == ["o2"]
    assert [r["id"] for r in t["pages"]] == ["pg1"]
    assert [r["id"] for r in t["calendars"]] == ["cal1"]
    assert [r["user_id"] for r in t["calendar_event_rsvps"]] == ["alice-id"]
    assert [r["user_id"] for r in t["space_calendar_rsvps"]] == ["alice-id"]


async def test_export_writes_a_profile_picture_as_base64(env):
    db, svc = env
    await db.enqueue(
        "INSERT INTO user_profile_pictures(user_id, bytes_webp, hash, width,"
        " height) VALUES('alice-id', X'52494646', 'h1', 1, 1)"
    )
    parsed = json.loads(await svc.export_to_bytes("alice-id"))
    pic = parsed["tables"]["user_profile_pictures"][0]
    assert pic["bytes_webp"] == "UklGRg=="


async def test_another_households_person_has_no_export(env):
    """Only a person of this household has an export — a remote author's id
    would hand an admin what that person sent to someone else here."""
    db, svc = env
    await db.enqueue(
        "INSERT INTO highlights(id, author_user_id, highlight_date,"
        " audience_kind, expires_at) VALUES('h1', 'remote-id', '2026-11-30', 'users',"
        " '2999-01-01')"
    )
    with pytest.raises(NotFoundError):
        await svc.export_for_user("remote-id", viewer_user_id="bob-id")


async def test_someone_elses_export_leaves_out_the_subjects_private_tables(env):
    """A household admin's export of a member carries no drafts, live
    location, nicknames or highlights (their audience is per person)."""
    db, svc = env
    seed = [
        (
            "INSERT INTO post_drafts(id, username, context, type, content)"
            " VALUES('d1', 'alice', 'feed', 'text', 'unsent')"
        ),
        (
            "INSERT INTO user_aliases(viewer_user_id, target_user_id, alias)"
            " VALUES('alice-id', 'bob-id', 'Bobby')"
        ),
        (
            "INSERT INTO highlights(id, author_user_id, highlight_date,"
            " audience_kind, expires_at) VALUES('h1', 'alice-id', '2026-11-30', 'users',"
            " '2999-01-01')"
        ),
    ]
    for sql in seed:
        await db.enqueue(sql)
    own = await svc.export_for_user("alice-id")
    admins = await svc.export_for_user("alice-id", viewer_user_id="bob-id")
    for table in ("post_drafts", "user_aliases", "highlights"):
        assert table in own.tables
        assert table not in admins.tables


async def test_wrapped_private_keys_never_leave_in_an_export(env):
    db, svc = env
    await db.enqueue(
        "UPDATE users SET user_identity_private_key='wrapped' WHERE user_id=?",
        ("alice-id",),
    )
    out = await svc.export_for_user("alice-id")
    assert not any(k.endswith("private_key") for k in out.tables["users"][0])


async def test_the_subjects_conversations_come_through_their_membership(env):
    db, svc = env
    for sql in (
        "INSERT INTO conversations(id, type) VALUES('cv1', 'dm'), ('cv2', 'dm')",
        (
            "INSERT INTO conversation_members(conversation_id, username)"
            " VALUES('cv1', 'alice'), ('cv2', 'bob')"
        ),
    ):
        await db.enqueue(sql)
    out = await svc.export_for_user("alice-id")
    assert [r["id"] for r in out.tables["conversations"]] == ["cv1"]
