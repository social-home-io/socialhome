"""Tests for BackupService — export + restore + safety guards."""

from __future__ import annotations

import io
import json
import sqlite3
import tarfile

import pytest

from socialhome.crypto import (
    derive_instance_id,
    generate_identity_keypair,
)
from socialhome.db.database import AsyncDatabase
from socialhome.db.migrations import run_migrations
from socialhome.security import SENSITIVE_FIELDS
from socialhome.services import backup_service
from socialhome.services.backup_service import (
    EXPORTABLE_TABLES,
    NEVER_EXPORT,
    SKIPPED_TABLES,
    BackupError,
    BackupRestoreNotEmpty,
    BackupService,
)
from socialhome.services.recovery_kit_service import TRUST_TABLES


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
    await db.enqueue(
        "INSERT INTO users(username, user_id, display_name) VALUES('alice', 'alice-id', 'Alice')",
    )
    await db.enqueue(
        "INSERT INTO feed_posts(id, author, type, content) VALUES('p1', 'alice-id', 'text', 'hello')",
    )
    media = tmp_dir / "media"
    media.mkdir()
    (media / "img.png").write_bytes(b"\x89PNG\r\n\x1a\n")
    yield db, BackupService(db, media), media
    await db.shutdown()


# ─── Allowlist invariants ────────────────────────────────────────────────


def test_secret_tables_in_never_export():
    """Identity / KEK material must never be in the export."""
    assert "instance_identity" in NEVER_EXPORT
    assert "space_keys" in NEVER_EXPORT
    assert "remote_instances" in NEVER_EXPORT
    assert "api_tokens" in NEVER_EXPORT
    assert "push_subscriptions" in NEVER_EXPORT


def test_user_data_tables_in_exportable():
    """Common user-content tables must be in the export."""
    assert "users" in EXPORTABLE_TABLES
    assert "feed_posts" in EXPORTABLE_TABLES


def test_moment_keys_are_never_exported():
    """v_62: public-moment content keys stay on the household."""
    assert "moment_public_keys" in NEVER_EXPORT
    assert "moment_public_keys" not in EXPORTABLE_TABLES
    assert "spaces" in EXPORTABLE_TABLES
    assert "conversations" in EXPORTABLE_TABLES
    assert "timetables" in EXPORTABLE_TABLES
    assert "space_timetables" in EXPORTABLE_TABLES
    assert "household_zones" in EXPORTABLE_TABLES
    assert "bazaar_listing_faq" in EXPORTABLE_TABLES


def test_moment_share_keys_are_never_exported():
    """A public moment's item key (its share link's key) stays here."""
    assert "moment_public_shares" in NEVER_EXPORT
    assert "moment_public_shares" not in EXPORTABLE_TABLES


def test_no_table_in_both_lists():
    """No table is ever both exportable and forbidden."""
    overlap = set(EXPORTABLE_TABLES) & NEVER_EXPORT
    assert overlap == set()


# ─── Export ──────────────────────────────────────────────────────────────


async def test_export_produces_tar_gz(env):
    _, svc, _ = env
    blob = await svc.export_to_bytes()
    assert blob.startswith(b"\x1f\x8b")  # gzip magic
    with tarfile.open(fileobj=io.BytesIO(blob), mode="r:gz") as tar:
        names = tar.getnames()
    assert "manifest.json" in names
    assert "tables/users.json" in names
    assert "tables/feed_posts.json" in names


async def test_export_excludes_secret_tables(env):
    _, svc, _ = env
    blob = await svc.export_to_bytes()
    with tarfile.open(fileobj=io.BytesIO(blob), mode="r:gz") as tar:
        names = tar.getnames()
    for forbidden in NEVER_EXPORT:
        assert f"tables/{forbidden}.json" not in names, (
            f"forbidden table {forbidden} should NOT be in backup"
        )


async def test_export_includes_media_files(env):
    _, svc, _ = env
    blob = await svc.export_to_bytes()
    with tarfile.open(fileobj=io.BytesIO(blob), mode="r:gz") as tar:
        names = tar.getnames()
    assert "media/img.png" in names


async def test_export_manifest_carries_metadata(env):
    _, svc, _ = env
    blob = await svc.export_to_bytes()
    with tarfile.open(fileobj=io.BytesIO(blob), mode="r:gz") as tar:
        f = tar.extractfile("manifest.json")
        assert f is not None
        manifest = json.loads(f.read().decode("utf-8"))
    assert manifest["schema_version"] == 1
    assert manifest["instance_id"]
    assert "exported_at" in manifest


async def test_export_to_path_writes_file(env, tmp_dir):
    _, svc, _ = env
    target = tmp_dir / "backup" / "out.tar.gz"
    out = await svc.export_to_path(target)
    assert out.exists()
    assert out.read_bytes()[:2] == b"\x1f\x8b"


# ─── Restore guard ───────────────────────────────────────────────────────


async def test_restore_refuses_non_empty_db(env):
    _, svc, _ = env
    blob = await svc.export_to_bytes()
    with pytest.raises(BackupRestoreNotEmpty):
        await svc.restore_from_bytes(blob)


async def test_restore_into_empty_db_works(tmp_dir):
    """Source DB → export → fresh DB → restore round-trips data."""
    # Populate source.
    src = AsyncDatabase(tmp_dir / "src.db", batch_timeout_ms=10)
    await src.startup()
    kp = generate_identity_keypair()
    iid = derive_instance_id(kp.public_key)
    await src.enqueue(
        "INSERT INTO instance_identity(instance_id, identity_private_key,"
        " identity_public_key, routing_secret) VALUES(?,?,?,?)",
        (iid, kp.private_key.hex(), kp.public_key.hex(), "aa" * 32),
    )
    await src.enqueue(
        "INSERT INTO users(username, user_id, display_name) VALUES('alice', 'a', 'Alice')",
    )
    await src.enqueue(
        "INSERT INTO feed_posts(id, author, type, content) VALUES('p1', 'a', 'text', 'hi')",
    )
    media_src = tmp_dir / "media-src"
    media_src.mkdir()
    blob = await BackupService(src, media_src).export_to_bytes()
    await src.shutdown()

    # Fresh target.
    media_tgt = tmp_dir / "media-tgt"
    tgt = AsyncDatabase(tmp_dir / "tgt.db", batch_timeout_ms=10)
    await tgt.startup()
    await BackupService(tgt, media_tgt).restore_from_bytes(blob)
    rows = await tgt.fetchall("SELECT username, display_name FROM users")
    assert any(r["username"] == "alice" for r in rows)
    posts = await tgt.fetchall("SELECT id, content FROM feed_posts")
    assert any(p["id"] == "p1" and p["content"] == "hi" for p in posts)
    # v_44 — the restore is recorded so the next boot rotates every hosted
    # space's authority key (the restored rows may be behind the members).
    from socialhome.services.backup_service import BACKUP_RESTORED_AT_KEY

    marker = await tgt.fetchone(
        "SELECT value FROM instance_config WHERE key=?", (BACKUP_RESTORED_AT_KEY,)
    )
    assert marker is not None and marker["value"]
    await tgt.shutdown()


async def test_restore_rejects_missing_manifest(tmp_dir):
    db = AsyncDatabase(tmp_dir / "t.db", batch_timeout_ms=10)
    await db.startup()
    blob = io.BytesIO()
    with tarfile.open(fileobj=blob, mode="w:gz") as tar:
        info = tarfile.TarInfo(name="some.txt")
        info.size = 3
        tar.addfile(info, io.BytesIO(b"abc"))
    with pytest.raises(BackupError):
        await BackupService(db, tmp_dir).restore_from_bytes(blob.getvalue())
    await db.shutdown()


async def test_restore_rejects_schema_mismatch(tmp_dir):
    db = AsyncDatabase(tmp_dir / "t.db", batch_timeout_ms=10)
    await db.startup()
    blob = io.BytesIO()
    with tarfile.open(fileobj=blob, mode="w:gz") as tar:
        manifest = json.dumps(
            {
                "schema_version": 999,
                "instance_id": "x",
                "exported_at": "now",
                "table_names": [],
            }
        ).encode()
        info = tarfile.TarInfo(name="manifest.json")
        info.size = len(manifest)
        tar.addfile(info, io.BytesIO(manifest))
    with pytest.raises(BackupError):
        await BackupService(db, tmp_dir, schema_version=1).restore_from_bytes(
            blob.getvalue()
        )
    await db.shutdown()


# ─── Shopping store catalogue (trip order) ───────────────────────────────


async def test_restore_round_trips_shopping_store_order(tmp_dir):
    """A backup/restore keeps the household's drag-defined trip order."""
    src = AsyncDatabase(tmp_dir / "src.db", batch_timeout_ms=10)
    await src.startup()
    kp = generate_identity_keypair()
    iid = derive_instance_id(kp.public_key)
    await src.enqueue(
        "INSERT INTO instance_identity(instance_id, identity_private_key,"
        " identity_public_key, routing_secret) VALUES(?,?,?,?)",
        (iid, kp.private_key.hex(), kp.public_key.hex(), "aa" * 32),
    )
    await src.enqueue(
        "INSERT INTO users(username, user_id, display_name) VALUES('alice', 'a', 'Alice')",
    )
    for name, order in (("Bakery", 30), ("Aldi", 10), ("Pharmacy", 20)):
        await src.enqueue(
            "INSERT INTO shopping_stores(name, sort_order) VALUES(?,?)",
            (name, order),
        )
    await src.enqueue(
        "INSERT INTO shopping_list_items(id, text, created_by, store)"
        " VALUES('i1', 'bread', 'a', 'Bakery')",
    )
    media_src = tmp_dir / "media-src2"
    media_src.mkdir()
    blob = await BackupService(src, media_src).export_to_bytes()
    await src.shutdown()

    with tarfile.open(fileobj=io.BytesIO(blob), mode="r:gz") as tar:
        assert "tables/shopping_stores.json" in tar.getnames()

    tgt = AsyncDatabase(tmp_dir / "tgt2.db", batch_timeout_ms=10)
    await tgt.startup()
    await BackupService(tgt, tmp_dir / "media-tgt2").restore_from_bytes(blob)
    rows = await tgt.fetchall(
        "SELECT name, sort_order FROM shopping_stores ORDER BY sort_order"
    )
    assert [r["name"] for r in rows] == ["Aldi", "Pharmacy", "Bakery"]
    assert [r["sort_order"] for r in rows] == [10, 20, 30]
    items = await tgt.fetchall("SELECT id, store FROM shopping_list_items")
    assert [(i["id"], i["store"]) for i in items] == [("i1", "Bakery")]
    await tgt.shutdown()


# ─── Picture hashes from before the 0098 check ───────────────────────────


async def test_restore_keeps_a_user_whose_old_backup_has_a_bad_picture_hash(tmp_dir):
    """A backup taken before migration 0098 can hold a picture hash the DB
    now refuses. Restore cleans it to NULL instead of skipping the row —
    the user must never be dropped for a cache-busting suffix."""
    src = AsyncDatabase(tmp_dir / "src3.db", batch_timeout_ms=10)
    await src.startup()
    kp = generate_identity_keypair()
    iid = derive_instance_id(kp.public_key)
    await src.enqueue(
        "INSERT INTO instance_identity(instance_id, identity_private_key,"
        " identity_public_key, routing_secret) VALUES(?,?,?,?)",
        (iid, kp.private_key.hex(), kp.public_key.hex(), "aa" * 32),
    )
    # The pre-0098 world: no trigger guards the column yet.
    await src.enqueue("DROP TRIGGER users_picture_hash_insert_check")
    await src.enqueue(
        "INSERT INTO users(username, user_id, display_name, picture_hash)"
        " VALUES('alice', 'a', 'Alice', 'ab&sig=evil')",
    )
    await src.enqueue(
        "INSERT INTO users(username, user_id, display_name, picture_hash)"
        " VALUES('bob', 'b', 'Bob', '0123456789abcdef')",
    )
    media_src = tmp_dir / "media-src3"
    media_src.mkdir()
    blob = await BackupService(src, media_src).export_to_bytes()
    await src.shutdown()

    tgt = AsyncDatabase(tmp_dir / "tgt3.db", batch_timeout_ms=10)
    await tgt.startup()
    await BackupService(tgt, tmp_dir / "media-tgt3").restore_from_bytes(blob)
    rows = {
        r["username"]: r["picture_hash"]
        for r in await tgt.fetchall("SELECT username, picture_hash FROM users")
    }
    assert rows == {"alice": None, "bob": "0123456789abcdef"}
    await tgt.shutdown()


async def test_restore_brings_an_old_backups_offsetless_calendar_bounds_in_shape(
    tmp_dir,
):
    """A backup taken before migration 0100 can hold a date-only or
    offset-less event bound the DB's trigger now refuses. Restore rewrites
    it with the migration's rules (date-only = the day in the row's tz,
    offset-less = UTC) instead of dropping the event."""
    src = AsyncDatabase(tmp_dir / "src4.db", batch_timeout_ms=10)
    await src.startup()
    kp = generate_identity_keypair()
    iid = derive_instance_id(kp.public_key)
    await src.enqueue(
        "INSERT INTO instance_identity(instance_id, identity_private_key,"
        " identity_public_key, routing_secret) VALUES(?,?,?,?)",
        (iid, kp.private_key.hex(), kp.public_key.hex(), "aa" * 32),
    )
    # The pre-0100 world: no trigger guards the columns yet.
    await src.enqueue("DROP TRIGGER calendar_events_bounds_tz_insert_check")
    await src.enqueue(
        "INSERT INTO users(username, user_id, display_name) VALUES('alice', 'a', 'A')"
    )
    await src.enqueue(
        "INSERT INTO calendars(id, name, color, owner_username)"
        " VALUES('cal', 'C', '#000', 'alice')"
    )
    for eid, start, end, tz in (
        ("day", "2026-10-20", "2026-10-20", "Europe/Zurich"),
        ("naive", "2026-10-21T08:00:00", "2026-10-21T09:00:00", "UTC"),
        ("aware", "2026-10-22T08:00:00+02:00", "2026-10-22T09:00:00+02:00", "UTC"),
    ):
        await src.enqueue(
            "INSERT INTO calendar_events(id, calendar_id, summary, start_dt,"
            " end_dt, created_by, tz) VALUES(?,?,?,?,?,?,?)",
            (eid, "cal", eid, start, end, "a", tz),
        )
    media_src = tmp_dir / "media-src4"
    media_src.mkdir()
    blob = await BackupService(src, media_src).export_to_bytes()
    await src.shutdown()

    tgt = AsyncDatabase(tmp_dir / "tgt4.db", batch_timeout_ms=10)
    await tgt.startup()
    await BackupService(tgt, tmp_dir / "media-tgt4").restore_from_bytes(blob)
    rows = {
        r["id"]: (r["start_dt"], r["end_dt"])
        for r in await tgt.fetchall("SELECT id, start_dt, end_dt FROM calendar_events")
    }
    assert rows == {
        "day": ("2026-10-19T22:00:00+00:00", "2026-10-20T22:00:00+00:00"),
        "naive": ("2026-10-21T08:00:00+00:00", "2026-10-21T09:00:00+00:00"),
        "aware": ("2026-10-22T08:00:00+02:00", "2026-10-22T09:00:00+02:00"),
    }
    await tgt.shutdown()


async def test_restore_of_a_backup_naming_contact_requests_still_works(tmp_dir):
    """Migration 0132 dropped ``dm_contact_requests``. A backup carrying a
    ``tables/dm_contact_requests.json`` member (no build ever listed it in
    ``EXPORTABLE_TABLES``, but a hand-made archive might) still restores: the
    member is skipped as an unknown table and every other table comes back."""
    members = {
        "manifest.json": {
            "schema_version": 1,
            "instance_id": "x",
            "exported_at": "2026-10-01T00:00:00+00:00",
            "table_names": ["users", "dm_contact_requests"],
        },
        "tables/users.json": [
            {"username": "alice", "user_id": "a", "display_name": "Alice"}
        ],
        "tables/dm_contact_requests.json": [
            {"id": "r1", "from_user_id": "ru-ben", "to_user_id": "a"}
        ],
    }
    blob = io.BytesIO()
    with tarfile.open(fileobj=blob, mode="w:gz") as tar:
        for name, body in members.items():
            data = json.dumps(body).encode()
            info = tarfile.TarInfo(name=name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))

    db = AsyncDatabase(tmp_dir / "old.db", batch_timeout_ms=10)
    await db.startup()
    await BackupService(db, tmp_dir / "media-old").restore_from_bytes(blob.getvalue())
    users = await db.fetchall("SELECT user_id FROM users")
    assert [u["user_id"] for u in users] == ["a"]
    gone = await db.fetchone(
        "SELECT name FROM sqlite_master"
        " WHERE type='table' AND name='dm_contact_requests'"
    )
    assert gone is None
    await db.shutdown()


# ─── Schema guards: the lists can't drift from the schema ────────────────


@pytest.fixture(scope="module")
def schema():
    conn = sqlite3.connect(":memory:")
    run_migrations(conn)
    yield conn
    conn.close()


def _schema_tables(conn: sqlite3.Connection) -> set[str]:
    return {
        r[0]
        for r in conn.execute(
            "SELECT name FROM sqlite_master"
            " WHERE type='table' AND name NOT LIKE 'sqlite_%'"
        )
    }


def test_every_listed_table_exists_in_the_schema(schema):
    """A listed name the schema doesn't have (``feed_comments``,
    ``calendar_rsvps``) dumped nothing — every feed comment and every RSVP
    was missing from every backup."""
    tables = _schema_tables(schema)
    listed = set(EXPORTABLE_TABLES) | NEVER_EXPORT | SKIPPED_TABLES
    assert listed - tables == set()


def test_every_schema_table_is_backed_up_or_left_out_on_purpose(schema):
    """A new table goes in ``EXPORTABLE_TABLES``, ``NEVER_EXPORT`` or
    ``SKIPPED_TABLES`` — never left out of the backup by accident."""
    tables = _schema_tables(schema)
    listed = set(EXPORTABLE_TABLES) | NEVER_EXPORT | SKIPPED_TABLES
    assert tables - listed == set()


def test_the_three_lists_do_not_overlap():
    exp = set(EXPORTABLE_TABLES)
    assert exp & NEVER_EXPORT == set()
    assert exp & SKIPPED_TABLES == set()
    assert NEVER_EXPORT & SKIPPED_TABLES == set()
    assert len(EXPORTABLE_TABLES) == len(exp)


def test_backed_up_tables_carry_no_secret_columns(schema):
    """No crypto / auth column of ``SENSITIVE_FIELDS`` (nor a bearer
    ``token``) enters a backup. A person's own e-mail, phone, birthday and
    child-protection flags are household data a restore needs, and stay.
    ``spaces.identity_private_key`` is the KEK-wrapped seed of an owned space
    — useless without the KEK, which never leaves the data directory."""
    conn = schema
    personal = {
        "email",
        "phone",
        "date_of_birth",
        "declared_age",
        "is_minor",
        "child_protection_enabled",
    }
    secret = SENSITIVE_FIELDS - personal
    found = {
        (t, r[1])
        for t in EXPORTABLE_TABLES
        for r in conn.execute(f"PRAGMA table_info({t})")
        if r[1] in secret
        or any(word in r[1] for word in ("private_key", "secret", "token", "join_code"))
    }
    # KEK-wrapped seeds (useless without the KEK, which stays in the data
    # directory) a restore onto the same data directory needs, and the
    # code people share to join a space.
    assert (
        found
        - {
            ("spaces", "identity_private_key"),
            ("users", "user_identity_private_key"),
            ("users", "user_pq_private_key"),
            ("spaces", "join_code"),
        }
        == set()
    )


def test_restore_order_puts_every_parent_first(schema):
    """Restore inserts in ``EXPORTABLE_TABLES`` order with foreign keys on.
    Each parent comes first (or is restored by the Recovery Kit before the
    backup), or the reference is a ``SET NULL`` one the restore clears."""
    conn = schema
    pos = {t: i for i, t in enumerate(EXPORTABLE_TABLES)}
    bad = []
    for t in EXPORTABLE_TABLES:
        for fk in conn.execute(f"PRAGMA foreign_key_list({t})"):
            target, on_delete = fk[2], fk[6]
            if target == t or target in TRUST_TABLES:
                continue
            if target in pos and pos[target] < pos[t]:
                continue
            if target not in pos and on_delete == "SET NULL":
                continue
            bad.append((t, fk[3], target))
    assert bad == []


async def test_restore_brings_back_rsvps_comments_and_space_events(tmp_dir):
    """Every RSVP table, feed comments and space events come back, and a
    reference to a table the backup leaves out (a space bot) is cleared
    instead of losing the row."""
    src = AsyncDatabase(tmp_dir / "src.db", batch_timeout_ms=10)
    await src.startup()
    seed = [
        (
            "INSERT INTO users(username, user_id, display_name)"
            " VALUES('alice', 'a', 'Alice')"
        ),
        (
            "INSERT INTO user_profile_pictures(user_id, bytes_webp, hash, width,"
            " height) VALUES('a', X'52494646', 'h1', 1, 1)"
        ),
        (
            "INSERT INTO feed_posts(id, author, type, content)"
            " VALUES('p1', 'a', 'text', 'hi')"
        ),
        (
            "INSERT INTO post_comments(id, post_id, author, type, content)"
            " VALUES('c1', 'p1', 'a', 'text', 'nice')"
        ),
        (
            "INSERT INTO calendars(id, name, owner_username)"
            " VALUES('cal1', 'Home', 'alice')"
        ),
        (
            "INSERT INTO calendar_events(id, calendar_id, summary, start_dt,"
            " end_dt, created_by) VALUES('e1', 'cal1', 'Dinner',"
            " '2026-12-01T18:00:00+00:00', '2026-12-01T19:00:00+00:00', 'a')"
        ),
        (
            "INSERT INTO calendar_event_rsvps(event_id, user_id, occurrence_at,"
            " status) VALUES('e1', 'a', '2026-12-01T18:00:00+00:00', 'accepted')"
        ),
        (
            "INSERT INTO spaces(id, name, owner_instance_id, owner_username,"
            " identity_public_key) VALUES('s1', 'Club', 'iid', 'alice', 'pk')"
        ),
        "INSERT INTO space_members(space_id, user_id, role) VALUES('s1', 'a', 'owner')",
        (
            "INSERT INTO space_bots(bot_id, space_id, scope, slug, name,"
            " icon, created_by, token_hash) VALUES('b1', 's1', 'space', 'bot', 'Bot', 'x',"
            " 'a', 'th')"
        ),
        (
            "INSERT INTO space_posts(id, space_id, author, bot_id, type, content)"
            " VALUES('sp1', 's1', 'a', 'b1', 'text', 'from a bot')"
        ),
        (
            "INSERT INTO space_calendar_events(id, space_id, summary, start_dt,"
            " end_dt, created_by) VALUES('se1', 's1', 'Match',"
            " '2026-12-02T18:00:00+00:00', '2026-12-02T19:00:00+00:00', 'a')"
        ),
        (
            "INSERT INTO space_calendar_rsvps(event_id, user_id, occurrence_at,"
            " status) VALUES('se1', 'a', '2026-12-02T18:00:00+00:00', 'going')"
        ),
        (
            "INSERT INTO space_calendar_rsvp_reminders(event_id, user_id,"
            " occurrence_at, minutes_before, fire_at) VALUES('se1', 'a',"
            " '2026-12-02T18:00:00+00:00', 30, '2026-12-02T17:30:00+00:00')"
        ),
    ]
    for sql in seed:
        await src.enqueue(sql)
    blob = await BackupService(src, tmp_dir / "m-src").export_to_bytes()
    await src.shutdown()

    tgt = AsyncDatabase(tmp_dir / "tgt.db", batch_timeout_ms=10)
    await tgt.startup()
    await BackupService(tgt, tmp_dir / "m-tgt").restore_from_bytes(blob)
    for table in (
        "post_comments",
        "calendar_event_rsvps",
        "space_calendar_events",
        "space_calendar_rsvps",
        "space_calendar_rsvp_reminders",
    ):
        row = await tgt.fetchone(f"SELECT COUNT(*) AS n FROM {table}")
        assert row["n"] == 1, table
    pic = await tgt.fetchone("SELECT bytes_webp FROM user_profile_pictures")
    assert bytes(pic["bytes_webp"]) == b"RIFF"
    post = await tgt.fetchone("SELECT bot_id, content FROM space_posts")
    assert post["content"] == "from a bot" and post["bot_id"] is None
    assert await tgt.fetchone("SELECT 1 FROM space_bots") is None
    await tgt.shutdown()


# ─── A crafted archive restores what it can and nothing else ─────────────


def _archive(tables: dict[str, object], media: dict[str, bytes] | None = None):
    blob = io.BytesIO()
    members: dict[str, bytes] = {
        "manifest.json": json.dumps(
            {"schema_version": 1, "instance_id": "x", "table_names": list(tables)}
        ).encode(),
    }
    for name, rows in tables.items():
        members[f"tables/{name}.json"] = json.dumps(rows).encode()
    for name, data in (media or {}).items():
        members[f"media/{name}"] = data
    with tarfile.open(fileobj=blob, mode="w:gz") as tar:
        for name, data in members.items():
            info = tarfile.TarInfo(name=name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    return blob.getvalue()


@pytest.fixture
async def empty(tmp_dir):
    db = AsyncDatabase(tmp_dir / "e.db", batch_timeout_ms=10)
    await db.startup()
    yield db, BackupService(db, tmp_dir / "media")
    await db.shutdown()


_ALICE = {"username": "alice", "user_id": "a", "display_name": "Alice"}


async def test_a_column_name_from_the_archive_is_never_sql(empty):
    """An archive key is not a column: it is dropped, not spliced into the
    INSERT (it used to copy the identity seed into a bio)."""
    db, svc = empty
    evil = (
        "username, user_id, display_name, bio) SELECT 'm','m-id','M',"
        " routing_secret || ? FROM instance_identity --"
    )
    await svc.restore_from_bytes(_archive({"users": [{**_ALICE, evil: "x"}]}))
    rows = await db.fetchall("SELECT user_id, bio FROM users")
    assert [(r["user_id"], r["bio"]) for r in rows] == [("a", None)]


async def test_media_outside_the_media_dir_is_never_written(empty, tmp_dir):
    _db, svc = empty
    blob = _archive(
        {"users": [_ALICE]},
        media={"../escaped.txt": b"x", "ok/pic.webp": b"RIFF"},
    )
    await svc.restore_from_bytes(blob)
    assert not (tmp_dir / "escaped.txt").exists()
    assert (tmp_dir / "media" / "ok" / "pic.webp").read_bytes() == b"RIFF"


async def test_a_malformed_table_is_refused_before_any_row_goes_in(empty):
    db, svc = empty
    with pytest.raises(BackupError):
        await svc.restore_from_bytes(
            _archive({"users": [_ALICE], "feed_posts": ["not a row"]})
        )
    assert await db.fetchone("SELECT 1 FROM users") is None


async def test_a_bad_blob_cell_loses_its_row_only(empty):
    """A cell that isn't base64, or a ``$b64`` cell in a text column, is
    that row's problem — the rest of the archive restores."""
    db, svc = empty
    await svc.restore_from_bytes(
        _archive(
            {
                "users": [
                    _ALICE,
                    {
                        **_ALICE,
                        "username": "bob",
                        "user_id": "b",
                        "display_name": {"$b64": "UklGRg=="},
                    },
                ],
                "user_profile_pictures": [
                    {
                        "user_id": "a",
                        "bytes_webp": {"$b64": "!!"},
                        "hash": "h",
                        "width": 1,
                        "height": 1,
                    },
                ],
            }
        )
    )
    assert [r["user_id"] for r in await db.fetchall("SELECT user_id FROM users")] == [
        "a"
    ]
    assert await db.fetchone("SELECT 1 FROM user_profile_pictures") is None
    marker = await db.fetchone(
        "SELECT value FROM instance_config WHERE key='backup.restored_at'"
    )
    assert marker is not None


async def test_a_reply_listed_before_its_comment_still_comes_back(empty):
    db, svc = empty
    comment = {
        "id": "c1",
        "post_id": "p1",
        "author": "a",
        "type": "text",
        "content": "hi",
    }
    reply = {**comment, "id": "c2", "parent_id": "c1", "content": "re"}
    await svc.restore_from_bytes(
        _archive(
            {
                "users": [_ALICE],
                "feed_posts": [
                    {"id": "p1", "author": "a", "type": "text", "content": "x"}
                ],
                "post_comments": [reply, {**comment, "parent_id": None}],
            }
        )
    )
    rows = await db.fetchall("SELECT id FROM post_comments ORDER BY id")
    assert [r["id"] for r in rows] == ["c1", "c2"]


async def test_restore_marks_past_reminders_sent_and_rounds_coordinates(empty):
    """A reminder whose time passed while the household was down must not
    fire on restore; a zone's coordinates are 4 dp like everywhere."""
    db, svc = empty
    reminder = {
        "event_id": "e",
        "user_id": "a",
        "occurrence_at": "2020-01-01T10:00:00+00:00",
        "minutes_before": 30,
        "fire_at": "2020-01-01T09:30:00+00:00",
        "sent_at": None,
    }
    future = {
        **reminder,
        "occurrence_at": "2999-01-01T10:00:00+00:00",
        "fire_at": "2999-01-01T09:30:00+00:00",
    }
    zone = {
        "id": "z",
        "name": "Home",
        "latitude": 47.123456789,
        "longitude": 8.987654321,
        "radius_m": 100,
        "created_at": "t",
        "updated_at": "t",
    }
    await svc.restore_from_bytes(
        _archive(
            {
                "users": [_ALICE],
                "household_zones": [zone],
                "space_calendar_rsvp_reminders": [reminder, future],
            }
        )
    )
    rows = await db.fetchall(
        "SELECT fire_at, sent_at FROM space_calendar_rsvp_reminders ORDER BY fire_at"
    )
    assert rows[0]["sent_at"] is not None and rows[1]["sent_at"] is None
    z = await db.fetchone("SELECT latitude, longitude FROM household_zones")
    assert (z["latitude"], z["longitude"]) == (47.1235, 8.9877)


def _fail_on(monkeypatch, table: str, exc: Exception | None = None) -> None:
    """Make the import of *table* stop with an error no row check expects."""
    real = backup_service._restored_row

    def boom(name, *args):
        if name == table:
            raise exc or RuntimeError("unexpected")
        return real(name, *args)

    monkeypatch.setattr(backup_service, "_restored_row", boom)


async def _restored_marker(db):
    return await db.fetchone(
        "SELECT value FROM instance_config WHERE key='backup.restored_at'"
    )


_POST = {"id": "p1", "author": "a", "type": "text", "content": "x"}


async def test_an_unexpected_error_part_way_leaves_nothing_and_can_be_retried(
    empty, monkeypatch
):
    """The rows and the v_44 marker go in as one transaction: a restore that
    stops after its first rows leaves the household empty and unmarked (so a
    Recovery Kit household isn't judged on half its rows), and the same
    archive restores on a retry."""
    db, svc = empty
    archive = _archive({"users": [_ALICE], "feed_posts": [_POST]})
    _fail_on(monkeypatch, "feed_posts")
    with pytest.raises(RuntimeError):
        await svc.restore_from_bytes(archive)
    assert await db.fetchone("SELECT 1 FROM users") is None
    assert await _restored_marker(db) is None
    monkeypatch.undo()
    await svc.restore_from_bytes(archive)
    assert await db.fetchone("SELECT 1 FROM feed_posts WHERE id='p1'") is not None
    assert await _restored_marker(db) is not None


async def test_a_database_error_part_way_rolls_the_whole_import_back(
    empty, monkeypatch
):
    """Only a refused row (IntegrityError) is skipped on its own; any other
    SQLite error (I/O, disk full) stops the restore and rolls it back, never
    a "successful" restore with rows silently missing."""
    db, svc = empty
    archive = _archive({"users": [_ALICE], "feed_posts": [_POST]})
    _fail_on(monkeypatch, "feed_posts", sqlite3.OperationalError("disk I/O error"))
    with pytest.raises(sqlite3.OperationalError):
        await svc.restore_from_bytes(archive)
    assert await db.fetchone("SELECT 1 FROM users") is None
    assert await _restored_marker(db) is None
    monkeypatch.undo()
    await svc.restore_from_bytes(archive)
    assert await db.fetchone("SELECT 1 FROM feed_posts WHERE id='p1'") is not None
    assert await _restored_marker(db) is not None


async def test_the_empty_check_holds_inside_the_restore_transaction(empty, monkeypatch):
    """A second import that passed the first check while another one ran
    is refused inside the transaction, never merged into it."""
    db, svc = empty

    async def passes(_self) -> None:
        return None

    await svc.restore_from_bytes(_archive({"users": [_ALICE]}))
    monkeypatch.setattr(BackupService, "_guard_db_is_empty", passes)
    other = {**_ALICE, "username": "bob", "user_id": "b"}
    with pytest.raises(BackupRestoreNotEmpty):
        await svc.restore_from_bytes(_archive({"users": [other]}))
    rows = await db.fetchall("SELECT user_id FROM users")
    assert [r["user_id"] for r in rows] == ["a"]


@pytest.mark.parametrize(
    "users",
    [
        [],  # an archive with no person
        [{**_ALICE, "state": "bogus"}],  # its one person refused by CHECK
    ],
)
async def test_a_restore_that_brings_back_no_person_is_refused(empty, users, caplog):
    """Fable: the household would stay empty yet marked restored — setup
    then creates a person and the next boot judges seats as if a backup had
    brought the rosters back."""
    db, svc = empty
    with caplog.at_level("WARNING"), pytest.raises(BackupError, match="no person"):
        await svc.restore_from_bytes(_archive({"users": users, "feed_posts": [_POST]}))
    assert await db.fetchone("SELECT 1 FROM feed_posts") is None
    assert await _restored_marker(db) is None
    if users:
        assert "users row" in caplog.text


_KID = {
    "username": "kid",
    "user_id": "k",
    "display_name": "Kid",
    "is_admin": 1,
    "child_protection_enabled": 1,
    "is_minor": 1,
    "declared_age": 15,
}


_ALICE_ROW = {
    **_ALICE,
    "is_admin": 0,
    "child_protection_enabled": 0,
    "is_minor": 0,
    "declared_age": None,
}


async def _flags(db, uid: str) -> tuple:
    r = await db.fetchone(
        "SELECT is_admin, child_protection_enabled, is_minor, declared_age"
        " FROM users WHERE user_id=?",
        (uid,),
    )
    return tuple(r)


async def test_a_restored_protected_admin_is_demoted_beside_another_admin(empty):
    """A pre-0167 archive can't bring back a protected admin (the rule
    migration 0167 repairs, applied to the restored rows)."""
    db, svc = empty
    await svc.restore_from_bytes(
        # A real archive row carries every column (``SELECT *``).
        _archive({"users": [{**_ALICE_ROW, "is_admin": 1}, _KID]})
    )
    assert await _flags(db, "k") == (0, 1, 1, 15)
    assert (await _flags(db, "a"))[0] == 1


async def test_a_restored_households_only_admin_loses_the_protection(empty):
    db, svc = empty
    await svc.restore_from_bytes(_archive({"users": [_ALICE_ROW, _KID]}))
    assert await _flags(db, "k") == (1, 0, 0, None)
    assert (await _flags(db, "a"))[0] == 0


async def test_a_restore_whose_media_fails_imports_no_row(empty, monkeypatch):
    """Media goes first: a file without its row is harmless and a retry
    rewrites it; rows without their media would be a half restore."""
    db, svc = empty

    def boom(_self, _files):
        raise RuntimeError("disk gone")

    monkeypatch.setattr(BackupService, "_write_restore_media", boom)
    with pytest.raises(RuntimeError):
        await svc.restore_from_bytes(
            _archive({"users": [_ALICE]}, media={"a.webp": b"RIFF"})
        )
    assert await db.fetchone("SELECT 1 FROM users") is None
    assert await _restored_marker(db) is None


async def test_rows_with_other_keys_than_the_first_still_restore(empty):
    db, svc = empty
    await svc.restore_from_bytes(_archive({"users": [{}, {**_ALICE, "bio": "hi"}]}))
    row = await db.fetchone("SELECT user_id, bio FROM users")
    assert (row["user_id"], row["bio"]) == ("a", "hi")


async def test_an_out_of_range_coordinate_drops_its_row(empty):
    db, svc = empty
    zone = {
        "id": "z",
        "name": "Home",
        "latitude": 500,
        "longitude": 8.0,
        "radius_m": 100,
        "created_at": "t",
        "updated_at": "t",
    }
    await svc.restore_from_bytes(
        _archive({"users": [_ALICE], "household_zones": [zone]})
    )
    assert await db.fetchone("SELECT 1 FROM household_zones") is None


async def test_a_restore_names_whom_it_demoted_or_lifted(empty, caplog):
    """Fable 4: the admin rule applied to restored people says whom it
    changed, and warns when the household is left with no usable admin."""
    _db, svc = empty
    with caplog.at_level("WARNING"):
        await svc.restore_from_bytes(_archive({"users": [_ALICE_ROW, _KID]}))
    assert "kid" in caplog.text and "lifted" in caplog.text


async def test_a_restore_with_no_usable_admin_warns(empty, caplog):
    _db, svc = empty
    with caplog.at_level("WARNING"):
        await svc.restore_from_bytes(_archive({"users": [_ALICE_ROW]}))
    assert "no usable admin" in caplog.text
